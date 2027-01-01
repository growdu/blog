---
description: "postmaster fork 了哪些进程、每个进程活多久怎么退出、谁在看管它们：一张进程全景表，加上 PG 18 的 fork 骨架、信号回收链、有序停机与 bgworker 自启动机制。"
tldr: "postmaster 只直接 fork 一部分进程，其余由别的进程申请、postmaster 代劳；每类进程有类型位、有槽位、有回收信号，停机按 PMState 有序收。"
difficulty: 3
---

# 后台进程家族：postmaster 拉起的每一个进程

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 铺开 postmaster 的进程全景：谁直接 fork、谁由别的进程申请；`child_process_kinds[]` 类型表、`postmaster_child_launch()` 的 fork 骨架、`PMChild` 槽位池；`SIGCHLD` 回收链与 `PMState` 有序停机；每类进程一行档案；`RegisterBackgroundWorker` / `RegisterDynamicBackgroundWorker` 的自启动机制；额度关系与四个高频坑点 | 2026-12-11 |

> 本文是 L02 阶段的主线章，回答一个问题：**postmaster 到底 fork 了哪些进程？每个进程活多久、怎么退出、被谁看管？**
>
> 配套源码版本：PostgreSQL 18.7（REL_18_7，源码树 `/work/ai/cwork/postgres-rel18_7`）。
> L02 阶段已有的四篇材料——[BgWriter](../BgWriter.md)、[WalWriter](../WalWriter.md)、
> [checkpoint 机制浅析](../checkpoint机制浅析.md)、
> [Background Worker 全解](../postgresql-background-worker/index.md)——
> 各自讲深了一个点，本章把它们放回同一张图上。
>
> 前提与边界：下面所有行号对着 REL_18_7 核过。**PG 18 改过一轮进程框架**，
> 老文章里读到的 `start_bgwriter()`、`start_checkpointer()`、`AuxProcessMain()`、
> `sigchld_handler()` 这些名字在 REL_18_7 里已经不存在了，照着旧名字找会扑空。
> 本章只讲 PG 18 的形态，老版本差异在 9 节单独交代。

## 1 进程全景：谁 fork 了谁

先把最容易记错的那件事说清楚：**postmaster 不是唯一的进程制造者**。
它只直接 fork 一部分进程；另一些进程是「别的进程提出申请，postmaster 代为 fork」。

这个设计在 `src/backend/postmaster/autovacuum.c` 讲得最直白：

```c
// src/backend/postmaster/autovacuum.c:15-27
 * The autovacuum launcher cannot start the worker processes by itself,
 * because doing so would cause robustness issues (namely, failure to shut
 * them down on exceptional conditions, and also, since the launcher is
 * connected to shared memory and is thus subject to corruption there, it is
 * not as robust as the postmaster).  So it leaves that task to the postmaster.
 *
 * There is an autovacuum shared memory area, where the launcher stores
 * information about the database it wants vacuumed.  When it wants a new
 * worker to start, it sets a flag in shared memory and sends a signal to the
 * postmaster.  Then postmaster knows nothing more than it must start a worker;
 * so it forks a new child, which turns into a worker.  This new process
 * connects to shared memory, and there it can inspect the information that the
 * launcher has set up.
```

理由很实在：launcher 连着共享内存，共享内存一旦损坏，launcher 自己也不可信。
于是把「真正 fork」这件事留给最不容易被带崩的 postmaster。

```mermaid
graph LR
  PM["postmaster<br/>postmaster.c"]
  CLIENT["客户端 backend<br/>B_BACKEND"]
  WALSND["wal sender<br/>B_WAL_SENDER"]
  AUX["辅助进程群<br/>checkpointer/bgwriter/walwriter/archiver/walreceiver/walsummarizer/io_worker"]
  AVL["autovacuum launcher<br/>B_AUTOVAC_LAUNCHER"]
  AVW["autovacuum worker<br/>B_AUTOVAC_WORKER"]
  BGW["bgworker<br/>B_BG_WORKER"]
  SLOTSYNC["slot sync worker<br/>B_SLOTSYNC_WORKER"]
  LGL["逻辑复制 launcher"]
  APPLY["apply/tablesync/并行 apply"]
  PARW["并行查询 worker"]

  PM --> CLIENT
  PM --> WALSND
  PM --> AUX
  PM --> AVL
  PM --> BGW
  PM --> SLOTSYNC
  AVL --> AVW
  BGW --> PARW
  BGW --> LGL
  LGL --> APPLY
```

图里三种连线含义不同，混在一起看是最容易出错的地方：

| 连线 | 含义 | 机制 | 例子 |
| --- | --- | --- | --- |
| 实线（postmaster → 子） | postmaster 直接 fork | `StartChildProcess()` → `postmaster_child_launch()` | checkpointer、bgwriter、walwriter、archiver、startup、walreceiver、wal_summarizer、io_worker、syslogger、autovacuum launcher、slot sync worker、bgworker |
| 实线（AVL → AVW） | 上游进程**申请**，postmaster 代 fork | 共享内存标志 + `PMSIGNAL_START_AUTOVAC_WORKER` | autovacuum worker |
| 实线（BGW → PARW/LGL/APPLY） | 上游进程**动态注册** bgworker，postmaster 代 fork | `RegisterDynamicBackgroundWorker()` → `PMSIGNAL_BACKGROUND_WORKER_CHANGE` | 并行查询 worker、逻辑复制 launcher/apply/tablesync/并行 apply |

第三条线还有一个特例：**wal sender 不是 postmaster 直接 fork 出来的**。
它以普通 backend 的身份被 fork 进来，认证通过之后才把类型改成 `B_WAL_SENDER`。
`src/backend/tcop/backend_startup.c:ProcessStartupPacket` 就是这个改名动作：

```c
// src/backend/tcop/backend_startup.c:894-897
	if (am_walsender)
		MyBackendType = B_WAL_SENDER;
	else
		MyBackendType = B_BACKEND;
```

为什么这么绕？因为流复制连接和普通连接走同一条接入路径，先当 backend 起、
再按协议升级成 walsender，postmaster 侧的连接数控制才不需要写两套。

## 2 类型表：BackendType 与 child_process_kinds[]

每个子进程在代码里有一个类型标识，`BackendType` 枚举定义在
`src/include/miscadmin.h:BackendType`，共 17 种有效取值加一个 `B_INVALID`，
`BACKEND_NUM_TYPES`（`src/include/miscadmin.h:BACKEND_NUM_TYPES`）是数组长度。

枚举后面的宏是「我现在是不是 X 进程」的谓词，写在
`src/include/miscadmin.h:AmRegularBackendProcess`，全局到处在用：

```c
#define AmRegularBackendProcess()	(MyBackendType == B_BACKEND)
#define AmAutoVacuumLauncherProcess() (MyBackendType == B_AUTOVAC_LAUNCHER)
#define AmAutoVacuumWorkerProcess()	(MyBackendType == B_AUTOVAC_WORKER)
#define AmBackgroundWorkerProcess() (MyBackendType == B_BG_WORKER)
#define AmWalSenderProcess()        (MyBackendType == B_WAL_SENDER)
#define AmLogicalSlotSyncWorkerProcess() (MyBackendType == B_SLOTSYNC_WORKER)
#define AmArchiverProcess()			(MyBackendType == B_ARCHIVER)
#define AmBackgroundWriterProcess() (MyBackendType == B_BG_WRITER)
#define AmCheckpointerProcess()		(MyBackendType == B_CHECKPOINTER)
#define AmStartupProcess()			(MyBackendType == B_STARTUP)
#define AmWalReceiverProcess()		(MyBackendType == B_WAL_RECEIVER)
#define AmWalSummarizerProcess()	(MyBackendType == B_WAL_SUMMARIZER)
#define AmWalWriterProcess()		(MyBackendType == B_WAL_WRITER)
#define AmIoWorkerProcess()			(MyBackendType == B_IO_WORKER)
```

枚举本身只是标签，真正把「类型」映射到「入口函数」的是
`src/backend/postmaster/launch_backend.c:child_process_kinds` 这张表。
PG 18 的核心改动就在这里：以前每种进程各有一个 `start_xxx()`，
现在统一成一张 `child_process_kinds[]` 分派表。

```c
// src/backend/postmaster/launch_backend.c:179-208
static child_process_kind child_process_kinds[] = {
	[B_INVALID] = {"invalid", NULL, false},

	[B_BACKEND] = {"backend", BackendMain, true},
	[B_DEAD_END_BACKEND] = {"dead-end backend", BackendMain, true},
	[B_AUTOVAC_LAUNCHER] = {"autovacuum launcher", AutoVacLauncherMain, true},
	[B_AUTOVAC_WORKER] = {"autovacuum worker", AutoVacWorkerMain, true},
	[B_BG_WORKER] = {"bgworker", BackgroundWorkerMain, true},

	/*
	 * WAL senders start their life as regular backend processes, and change
	 * their type after authenticating the client for replication.  We list it
	 * here for PostmasterChildName() but cannot launch them directly.
	 */
	[B_WAL_SENDER] = {"wal sender", NULL, true},
	[B_SLOTSYNC_WORKER] = {"slot sync worker", ReplSlotSyncWorkerMain, true},

	[B_STANDALONE_BACKEND] = {"standalone backend", NULL, false},

	[B_ARCHIVER] = {"archiver", PgArchiverMain, true},
	[B_BG_WRITER] = {"bgwriter", BackgroundWriterMain, true},
	[B_CHECKPOINTER] = {"checkpointer", CheckpointerMain, true},
	[B_IO_WORKER] = {"io_worker", IoWorkerMain, true},
	[B_STARTUP] = {"startup", StartupProcessMain, true},
	[B_WAL_RECEIVER] = {"wal_receiver", WalReceiverMain, true},
	[B_WAL_SUMMARIZER] = {"wal_summarizer", WalSummarizerMain, true},
	[B_WAL_WRITER] = {"wal_writer", WalWriterMain, true},

	[B_LOGGER] = {"syslogger", SysLoggerMain, false},
};
```

表里三个字段各有讲究：

- `name` 用来打日志（`PostmasterChildName()`，`src/backend/postmaster/launch_backend.c:PostmasterChildName`）；
- `main_fn` 是入口函数，**为 NULL 表示这个类型不能被 postmaster 直接拉起来**
  （wal sender、standalone backend 就是这一类）；
- `shmem_attach` 决定子进程要不要接着共享内存，`B_LOGGER` 不接——
  它连共享内存都不进，是个纯日志收集器。

## 3 fork 骨架：从 StartChildProcess 到 fork_process

分派表解决「拉谁」，剩下的链路是「怎么拉」。PG 18 把它压成四步：

1. `StartChildProcess(type)`（`src/backend/postmaster/postmaster.c:StartChildProcess`）
   先领一个进程槽位，再 fork；
2. `postmaster_child_launch()`（`src/backend/postmaster/launch_backend.c:postmaster_child_launch`）
   真正执行 fork，并完成子进程侧的收尾；
3. `fork_process()`（`src/backend/postmaster/fork_process.c:fork_process`）
   只管 `fork()` 这件事本身；
4. 子进程进入 `child_process_kinds[child_type].main_fn`，
   辅助进程走 `AuxiliaryProcessMainCommon()`，bgworker 走 `BackgroundWorkerMain()`。

第一步，先领槽位：

```c
// src/backend/postmaster/postmaster.c:3954-3995
static PMChild *
StartChildProcess(BackendType type)
{
	PMChild    *pmchild;
	pid_t		pid;

	pmchild = AssignPostmasterChildSlot(type);
	if (!pmchild)
	{
		if (type == B_AUTOVAC_WORKER)
			ereport(LOG,
					(errcode(ERRCODE_CONFIGURATION_LIMIT_EXCEEDED),
					 errmsg("no slot available for new autovacuum worker process")));
		else
		{
			/* shouldn't happen because we allocate enough slots */
			elog(LOG, "no postmaster child slot available for aux process");
		}
		return NULL;
	}

	pid = postmaster_child_launch(type, pmchild->child_slot, NULL, 0, NULL);
	if (pid < 0)
	{
		/* in parent, fork failed */
		ReleasePostmasterChildSlot(pmchild);
		ereport(LOG,
				(errmsg("could not fork \"%s\" process: %m", PostmasterChildName(type))));

		/*
		 * fork failure is fatal during startup, but there's no need to choke
		 * immediately if starting other child types fails.
		 */
		if (type == B_STARTUP)
			ExitPostmaster(1);
		return NULL;
	}

	/* in parent, successful fork */
	pmchild->pid = pid;
	return pmchild;
}
```

注意最后那个分支：**startup 进程 fork 失败是致命的**（`ExitPostmaster(1)`），
别的类型失败只打日志、返回 NULL，主循环下一轮再试。
因为没有 startup 进程，恢复就无从谈起；别的进程晚起几秒不致命。

第二步，fork 本体在 `postmaster_child_launch()` 里：

```c
// src/backend/postmaster/launch_backend.c:228-295
pid_t
postmaster_child_launch(BackendType child_type, int child_slot,
						void *startup_data, size_t startup_data_len,
						ClientSocket *client_sock)
{
	pid_t		pid;

	Assert(IsPostmasterEnvironment && !IsUnderPostmaster);

	/* Capture time Postmaster initiates process creation for logging */
	if (IsExternalConnectionBackend(child_type))
		((BackendStartupData *) startup_data)->fork_started = GetCurrentTimestamp();

#ifdef EXEC_BACKEND
	pid = internal_forkexec(child_process_kinds[child_type].name, child_slot,
							startup_data, startup_data_len, client_sock);
	/* the child process will arrive in SubPostmasterMain */
#else							/* !EXEC_BACKEND */
	pid = fork_process();
	if (pid == 0)				/* child */
	{
		/* Capture and transfer timings that may be needed for logging */
		if (IsExternalConnectionBackend(child_type))
		{
			conn_timing.socket_create =
				((BackendStartupData *) startup_data)->socket_created;
			conn_timing.fork_start =
				((BackendStartupData *) startup_data)->fork_started;
			conn_timing.fork_end = GetCurrentTimestamp();
		}

		/* Close the postmaster's sockets */
		ClosePostmasterPorts(child_type == B_LOGGER);

		/* Detangle from postmaster */
		InitPostmasterChild();

		/* Detach shared memory if not needed. */
		if (!child_process_kinds[child_type].shmem_attach)
		{
			dsm_detach_all();
			PGSharedMemoryDetach();
		}

		/*
		 * Enter the Main function with TopMemoryContext.  The startup data is
		 * allocated in PostmasterContext, so we cannot release it here yet.
		 * The Main function will do it after it's done handling the startup
		 * data.
		 */
		MemoryContextSwitchTo(TopMemoryContext);

		MyPMChildSlot = child_slot;
		if (client_sock)
		{
			MyClientSocket = palloc(sizeof(ClientSocket));
			memcpy(MyClientSocket, client_sock, sizeof(ClientSocket));
		}

		/*
		 * Run the appropriate Main function
		 */
		child_process_kinds[child_type].main_fn(startup_data, startup_data_len);
		pg_unreachable();		/* main_fn never returns */
	}
#endif							/* EXEC_BACKEND */
	return pid;
}
```

子进程侧的收尾顺序有讲究：**关监听口 → 与 postmaster 脱钩 → 按需脱共享内存 →
切内存上下文 → 跳进入口函数**。
`InitPostmasterChild()`（`src/backend/utils/init/miscinit.c:InitPostmasterChild`）做的是「脱钩」：

```c
// src/backend/utils/init/miscinit.c:134-155
	/*
	 * If possible, make this process a group leader, so that the postmaster
	 * can signal any child processes too. Not all processes will have
	 * children, but for consistency we make all postmaster child processes do
	 * this.
	 */
#ifdef HAVE_SETSID
	if (setsid() < 0)
		elog(FATAL, "setsid() failed: %m");
#endif

	/*
	 * Every postmaster child process is expected to respond promptly to
	 * SIGQUIT at all times.  Therefore we centrally remove SIGQUIT from
	 * BlockSig and install a suitable signal handler.  (Client-facing
	 * processes may choose to replace this default choice of handler with
	 * quickdie().)  All other blockable signals remain blocked for now.
	 */
	pqsignal(SIGQUIT, SignalHandlerForCrashExit);

	sigdelset(&BlockSig, SIGQUIT);
	sigprocmask(SIG_SETMASK, &BlockSig, NULL);
```

`setsid()` 让子进程自成会话组，postmaster 之后可以用 `kill(-pgid)` 整组喊话；
`SIGQUIT` 被单独从阻塞集里摘出来，是因为它是「立刻死」的紧急信号，
其余信号要让子进程自己装好 handler 再放开。

第三步，`fork_process()` 里最该记住的是**信号在 fork 期间保持阻塞**：

```c
// src/backend/postmaster/fork_process.c:59-70
	/*
	 * We start postmaster children with signals blocked.  This allows them to
	 * install their own handlers before unblocking, to avoid races where they
	 * might run the postmaster's handler and miss an important control
	 * signal. With more analysis this could potentially be relaxed.
	 */
	sigprocmask(SIG_SETMASK, &BlockSig, &save_mask);
	result = fork();
	if (result == 0)
	{
		/* fork succeeded, in child */
		MyProcPid = getpid();
```

这段解决的是一个真实竞态：若 fork 后立刻放开信号，信号可能在子进程
装好自己的 handler 之前就到达，子进程会执行父进程的 handler，漏掉控制信号。
代价是父进程要在 fork 返回后把信号掩码恢复原状（`fork_process.c:fork_process`）。

fork 之后还有两件小事：`PG_OOM_ADJUST_FILE` 环境变量让子进程改写自己的
OOM 分值（`fork_process.c:fork_process`），`pg_strong_random_init()` 重置随机数状态
——父子共用同一份随机数种子是个安全问题。

## 4 辅助进程的公共引导：AuxiliaryProcessMainCommon

辅助进程（checkpointer、bgwriter、walwriter、archiver、walreceiver、
wal_summarizer、startup）共享一段引导代码，在
`src/backend/postmaster/auxprocess.c:AuxiliaryProcessMainCommon`：

```c
// src/backend/postmaster/auxprocess.c:38-88
void
AuxiliaryProcessMainCommon(void)
{
	Assert(IsUnderPostmaster);

	/* Release postmaster's working memory context */
	if (PostmasterContext)
	{
		MemoryContextDelete(PostmasterContext);
		PostmasterContext = NULL;
	}

	init_ps_display(NULL);

	Assert(GetProcessingMode() == InitProcessing);

	IgnoreSystemIndexes = true;

	/*
	 * As an auxiliary process, we aren't going to do the full InitPostgres
	 * pushups, but there are a couple of things that need to get lit up even
	 * in an auxiliary process.
	 */

	/*
	 * Create a PGPROC so we can use LWLocks and access shared memory.
	 */
	InitAuxiliaryProcess();

	BaseInit();

	ProcSignalInit(NULL, 0);

	/*
	 * Auxiliary processes don't run transactions, but they may need a
	 * resource owner anyway to manage buffer pins acquired outside
	 * transactions (and, perhaps, other things in future).
	 */
	CreateAuxProcessResourceOwner();


	/* Initialize backend status information */
	pgstat_beinit();
	pgstat_bestart_initial();
	pgstat_bestart_final();

	/* register a before-shutdown callback for LWLock cleanup */
	before_shmem_exit(ShutdownAuxiliaryProcess, 0);

	SetProcessingMode(NormalProcessing);
}
```

和普通 backend 相比，辅助进程**不做完整的 `InitPostgres()`**：
没有数据库连接、不能跑事务、连系统表都绕开（`IgnoreSystemIndexes = true`）。

但它有 PGPROC 条目，能用 LWLock、能访问共享内存。
这是 `src/include/miscadmin.h:BackendType` 那段注释说的意思：
辅助进程「有 PGPROC，但不挂在任何数据库上」。

顺带说一句 `pgstat_beinit()` 这三连：PG 18 把 pgstat 从
`src/backend/postmaster/pgstat.c` 搬到了 `src/backend/utils/activity/pgstat.c`，
按「固定编号 + 可变编号」两类统计拆开管理。
如果你在旧资料里找 `postmaster/pgstat.c`，在 REL_18_7 里是找不到的。

## 5 进程槽位：PMChild 池与额度

postmaster 要知道自己有几个孩子、每个孩子是哪一类、pid 是多少，
靠的是 `PMChild` 结构体（`src/include/postmaster/postmaster.h:pid`）：

```c
typedef struct
{
	pid_t		pid;			/* process id of backend */
	int			child_slot;		/* PMChildSlot for this backend, if any */
	BackendType bkend_type;		/* child process flavor, see above */
	struct RegisteredBgWorker *rw;	/* bgworker info, if this is a bgworker */
	bool		bgworker_notify;	/* gets bgworker start/stop notifications */
	dlist_node	elem;			/* list link in ActiveChildList */
} PMChild;
```

`PMChild` 条目按类型分池存放，池的大小在 postmaster 启动时一次算好，
见 `src/backend/postmaster/pmchild.c:InitPostmasterChildSlots`：

```c
// src/backend/postmaster/pmchild.c:85-119
void
InitPostmasterChildSlots(void)
{
	int			slotno;
	PMChild    *slots;

	/*
	 * We allow more connections here than we can have backends because some
	 * might still be authenticating; they might fail auth, or some existing
	 * backend might exit before the auth cycle is completed.  The exact
	 * MaxConnections limit is enforced when a new backend tries to join the
	 * PGPROC array.
	 *
	 * WAL senders start out as regular backends, so they share the same pool.
	 */
	pmchild_pools[B_BACKEND].size = 2 * (MaxConnections + max_wal_senders);

	pmchild_pools[B_AUTOVAC_WORKER].size = autovacuum_worker_slots;
	pmchild_pools[B_BG_WORKER].size = max_worker_processes;
	pmchild_pools[B_IO_WORKER].size = MAX_IO_WORKERS;

	/*
	 * There can be only one of each of these running at a time.  They each
	 * get their own pool of just one entry.
	 */
	pmchild_pools[B_AUTOVAC_LAUNCHER].size = 1;
	pmchild_pools[B_SLOTSYNC_WORKER].size = 1;
	pmchild_pools[B_ARCHIVER].size = 1;
	pmchild_pools[B_BG_WRITER].size = 1;
	pmchild_pools[B_CHECKPOINTER].size = 1;
	pmchild_pools[B_STARTUP].size = 1;
	pmchild_pools[B_WAL_RECEIVER].size = 1;
	pmchild_pools[B_WAL_SUMMARIZER].size = 1;
	pmchild_pools[B_WAL_WRITER].size = 1;
	pmchild_pools[B_LOGGER].size = 1;
```

三条读法：

- **backend 池是 `2 * (MaxConnections + max_wal_senders)`**，系数 2 是给认证中途
  的连接留余量；wal sender 先占 backend 的池子，认证后再改标签——
  `src/include/postmaster/postmaster.h` 那段注释专门解释了这件事；
- **每个「只能有一个」的辅助进程各占一个独立池**，所以 `pmchild_pools[]`
  是按类型切开的数组（`pmchild.c:PMChildPool`），不是一张全局表；
- **`B_BG_WORKER` 池的大小就是 `max_worker_processes`**，
  这是 10 节要展开的额度关系的第一根线。

槽位用完时的报错有两种说法，取决于类型：

- autovacuum worker 是 `no slot available for new autovacuum worker process`
  （`postmaster.c:StartChildProcess`）；
- bgworker 是 `no slot available for new background worker process`
  （`postmaster.c:StartBackgroundWorker`）。

这两种日志对应两套不同的额度，见 10 节。

## 6 信号与看管：SIGCHLD 回收链

postmaster 看管孩子靠的是 `SIGCHLD`。信号处理函数在
`src/backend/postmaster/postmaster.c:PostmasterMain` 一次性装好：

```c
// src/backend/postmaster/postmaster.c:547-558
	pqinitmask();
	sigprocmask(SIG_SETMASK, &BlockSig, NULL);

	pqsignal(SIGHUP, handle_pm_reload_request_signal);
	pqsignal(SIGINT, handle_pm_shutdown_request_signal);
	pqsignal(SIGQUIT, handle_pm_shutdown_request_signal);
	pqsignal(SIGTERM, handle_pm_shutdown_request_signal);
	pqsignal(SIGALRM, SIG_IGN); /* ignored */
	pqsignal(SIGPIPE, SIG_IGN); /* ignored */
	pqsignal(SIGUSR1, handle_pm_pmsignal_signal);
	pqsignal(SIGUSR2, dummy_handler);	/* unused, reserve for children */
	pqsignal(SIGCHLD, handle_pm_child_exit_signal);
```

注意 `SIGUSR1` 与 `SIGUSR2` 的分工：`SIGUSR1` 是「postmaster 内部信号」的载体
（共享内存里那组 `PMSIGNAL_*` 标志，定义在
`pmsignal.h:PMSIGNAL_RECOVERY_STARTED`），`SIGUSR2` 明确注释为
「留给子进程用」，postmaster 自己挂的是 `dummy_handler`。

`SIGCHLD` 的处理函数只做两件事——置标志、叫醒 latch：

```c
// src/backend/postmaster/postmaster.c:2221-2226
static void
handle_pm_child_exit_signal(SIGNAL_ARGS)
{
	pending_pm_child_exit = true;
	SetLatch(MyLatch);
}
```

真正的回收在主循环里做，`process_pm_child_exit()`
（`src/backend/postmaster/postmaster.c:process_pm_child_exit`）用一个 `waitpid` 循环把
所有已退出的孩子一次收干净，然后按类型分派：

```c
//  src/backend/postmaster/postmaster.c:2529-2556
		/*
		 * Was it a backend or a background worker?
		 */
		pmchild = FindPostmasterChildByPid(pid);
		if (pmchild)
		{
			CleanupBackend(pmchild, exitstatus);
		}

		/*
		 * We don't know anything about this child process.  That's highly
		 * unexpected, as we do track all the child processes that we fork.
		 */
		else
		{
			if (!EXIT_STATUS_0(exitstatus) && !EXIT_STATUS_1(exitstatus))
				HandleChildCrash(pid, exitstatus, _("untracked child process"));
			else
				LogChildExit(LOG, _("untracked child process"), pid, exitstatus);
		}
	}							/* loop over pending child-death reports */

	/*
	 * After cleaning out the SIGCHLD queue, see if we have any state changes
	 * or actions to make.
	 */
	PostmasterStateMachine();
}
```

这段的三个要点：

- **回收是批量的**：`waitpid(-1, &exitstatus, WNOHANG)` 循环把所有僵尸一次领走；
- **找不到记录的孩子算异常**：`untracked child process` 意味着有进程
  不是 postmaster fork 的，或者槽位记账漏了；
- **回收完立刻推状态机**：`PostmasterStateMachine()` 决定要不要补起新进程、
  要不要往下走停机流程。

崩溃判定在 `CleanupBackend()`（`postmaster.c:CleanupBackend` 起）里：
退出码既不是 0 也不是 1 的，按崩溃处理，
走 `HandleChildCrash()`（`postmaster.c:HandleChildCrash`）——共享内存可能已损坏，
postmaster 会把其他进程 SIGQUIT 掉再进入恢复循环。

```mermaid
sequenceDiagram
    participant C as 子进程
    participant OS as 内核
    participant PM as postmaster
    C->>OS: exit()
    OS->>PM: SIGCHLD
    PM->>PM: handle_pm_child_exit_signal()
    Note over PM: 置 pending_pm_child_exit，SetLatch(MyLatch)
    PM->>PM: ServerLoop 被唤醒 → process_pm_child_exit()
    PM->>OS: waitpid(-1, WNOHANG)
    OS-->>PM: 退出孩子的 pid
    PM->>PM: FindPostmasterChildByPid(pid)
    PM->>PM: CleanupBackend(pmchild, exitstatus)
    PM->>PM: PostmasterStateMachine()
```

## 7 有序停机：PMState 状态机与三段升级

停机不是「一锅端」。postmaster 有一个显式的状态机，`PMState`
定义在 `src/backend/postmaster/postmaster.c:PM_INIT`：

```c
// src/backend/postmaster/postmaster.c:335-352
typedef enum
{
	PM_INIT,					/* postmaster starting */
	PM_STARTUP,					/* waiting for startup subprocess */
	PM_RECOVERY,				/* in archive recovery mode */
	PM_HOT_STANDBY,				/* in hot standby mode */
	PM_RUN,						/* normal "database is alive" state */
	PM_STOP_BACKENDS,			/* need to stop remaining backends */
	PM_WAIT_BACKENDS,			/* waiting for live backends to exit */
	PM_WAIT_XLOG_SHUTDOWN,		/* waiting for checkpointer to do shutdown
								 * ckpt */
	PM_WAIT_XLOG_ARCHIVAL,		/* waiting for archiver and walsenders to
								 * finish */
	PM_WAIT_IO_WORKERS,			/* waiting for io workers to exit */
	PM_WAIT_CHECKPOINTER,		/* waiting for checkpointer to shut down */
	PM_WAIT_DEAD_END,			/* waiting for dead-end children to exit */
	PM_NO_CHILDREN,				/* all important children have exited */
} PMState;
```

停机主线是这样走的：

1. **PM_STOP_BACKENDS → PM_WAIT_BACKENDS**：所有普通 backend 收到 SIGTERM；
2. **PM_WAIT_XLOG_SHUTDOWN**：给 checkpointer 发 **SIGINT**，让它做一次停机检查点；
3. **PM_WAIT_XLOG_ARCHIVAL**：等 wal sender 和 archiver 把剩下的 WAL 送完、归档完；
4. **PM_WAIT_IO_WORKERS**：给 io worker 发 SIGUSR2 让它们收尾；
5. **PM_WAIT_CHECKPOINTER**：给 checkpointer 发 **SIGUSR2**，它退出；
6. **PM_WAIT_DEAD_END**：处理「礼貌拒绝」用的 dead-end 子进程；
7. **PM_NO_CHILDREN**：全走完，postmaster 退出。

代码落在 `PostmasterStateMachine()`（`src/backend/postmaster/postmaster.c:PostmasterStateMachine`）里。
第一步的 SIGTERM 广播和第二步的 SIGINT 挨在一起：

```c
// src/backend/postmaster/postmaster.c:2985-3035
		{
			/*
			 * Forget any pending requests for background workers, since we're
			 * no longer willing to launch any new workers.  (If additional
			 * requests arrive, BackgroundWorkerStateChange will reject them.)
			 */
			ForgetUnstartedBackgroundWorkers();

			SignalChildren(SIGTERM, targetMask);

			UpdatePMState(PM_WAIT_BACKENDS);
		}

		/* Are any of the target processes still running? */
		if (CountChildren(targetMask) == 0)
		{
			if (Shutdown >= ImmediateShutdown || FatalError)
			{
				/*
				 * Stop any dead-end children and stop creating new ones.
				 *
				 * NB: Similar code exists in HandleFatalError(), when the
				 * error happens in pmState > PM_WAIT_BACKENDS.
				 */
				UpdatePMState(PM_WAIT_DEAD_END);
				ConfigurePostmasterWaitSet(false);
				SignalChildren(SIGQUIT, btmask(B_DEAD_END_BACKEND));

				/*
				 * We already SIGQUIT'd auxiliary processes (other than
				 * logger), if any, when we started immediate shutdown or
				 * entered FatalError state.
				 */
			}
			else
			{
				/*
				 * If we get here, we are proceeding with normal shutdown. All
				 * the regular children are gone, and it's time to tell the
				 * checkpointer to do a shutdown checkpoint.
				 */
				Assert(Shutdown > NoShutdown);
				/* Start the checkpointer if not running */
				if (CheckpointerPMChild == NULL)
					CheckpointerPMChild = StartChildProcess(B_CHECKPOINTER);
				/* And tell it to write the shutdown checkpoint */
				if (CheckpointerPMChild != NULL)
				{
					signal_child(CheckpointerPMChild, SIGINT);
					UpdatePMState(PM_WAIT_XLOG_SHUTDOWN);
				}
```

`targetMask` 是按目标进程类型拼出来的位掩码，
构建过程在 `postmaster.c:PostmasterStateMachine`。分组逻辑值得记一下：

- backend / autovacuum / bgworker 属于「先停业务」那组；
- walwriter、bgwriter、slot sync worker、wal summarizer 属于「先收 WAL」那组；
- startup、wal receiver 属于「先停复制」那组；
- 崩溃或立即停机时，checkpointer、archiver、io worker、wal sender 会被额外加进去。

第四步和第五步的信号：

```c
// src/backend/postmaster/postmaster.c:3067-3102
	if (pmState == PM_WAIT_XLOG_ARCHIVAL)
	{
		/*
		 * PM_WAIT_XLOG_ARCHIVAL state ends when there are no children other
		 * than checkpointer, io workers and dead-end children left. There
		 * shouldn't be any regular backends left by now anyway; what we're
		 * really waiting for is for walsenders and archiver to exit.
		 */
		if (CountChildren(btmask_all_except(B_CHECKPOINTER, B_IO_WORKER,
											B_LOGGER, B_DEAD_END_BACKEND)) == 0)
		{
			UpdatePMState(PM_WAIT_IO_WORKERS);
			SignalChildren(SIGUSR2, btmask(B_IO_WORKER));
		}
	}

	if (pmState == PM_WAIT_IO_WORKERS)
	{
		/*
		 * PM_WAIT_IO_WORKERS state ends when there's only checkpointer and
		 * dead-end children left.
		 */
		if (io_worker_count == 0)
		{
			UpdatePMState(PM_WAIT_CHECKPOINTER);

			/*
			 * Now that the processes mentioned above are gone, tell
			 * checkpointer to shut down too. That allows checkpointer to
			 * perform some last bits of cleanup without other processes
			 * interfering.
			 */
			if (CheckpointerPMChild != NULL)
				signal_child(CheckpointerPMChild, SIGUSR2);
		}
	}
```

wal sender 之所以排在归档之后才停，是因为它要把停机检查点之后的 WAL 也送出去。
`src/backend/replication/walsender.c:InitWalSender` 写得很清楚：
一旦声明自己是 wal sender，postmaster 就会让它比 bgwriter 活得更久、
在停机序列里最后才被杀。

三段升级则是应对「孩子不听话」：

| 阶段 | 触发 | 信号 | 源码落点 |
| --- | --- | --- | --- |
| 优雅 | `SIGTERM` / `SIGINT` / `SIGQUIT` 打给 postmaster | postmaster 按 `PMState` 顺序逐级转译 | `postmaster.c:PostmasterMain`、`postmaster.c:PostmasterStateMachine` |
| 强制 | 立即停机（`SIGQUIT`）或子进程崩溃 | postmaster 给所有孩子发 **SIGQUIT** | `HandleFatalError()`，`postmaster.c:HandleFatalError` |
| 兜底 | 上一段过了 `SIGKILL_CHILDREN_AFTER_SECS`（5 秒）还没退出 | **SIGKILL**（或 `send_abort_for_kill` 时 SIGABRT） | `postmaster.c:ServerLoop` |

兜底那段代码：

```c
// src/backend/postmaster/postmaster.c:1755-1767
		if ((Shutdown >= ImmediateShutdown || FatalError) &&
			AbortStartTime != 0 &&
			(now - AbortStartTime) >= SIGKILL_CHILDREN_AFTER_SECS)
		{
			/* We were gentle with them before. Not anymore */
			ereport(LOG,
			/* translator: %s is SIGKILL or SIGABRT */
					(errmsg("issuing %s to recalcitrant children",
							send_abort_for_kill ? "SIGABRT" : "SIGKILL")));
			TerminateChildren(send_abort_for_kill ? SIGABRT : SIGKILL);
			/* reset flag so we don't SIGKILL again */
			AbortStartTime = 0;
		}
```

`SIGKILL_CHILDREN_AFTER_SECS` 定义在 `postmaster.c:SIGKILL_CHILDREN_AFTER_SECS`，值是 5。
这 5 秒是「给数据库留最后一次写 WAL 的机会」，超时才动粗。

```mermaid
sequenceDiagram
    participant PM as postmaster
    participant BE as 普通 backend
    participant CP as checkpointer
    participant WS as wal sender
    participant AR as archiver
    participant IO as io worker
    PM->>BE: SIGTERM
    BE-->>PM: 退出，SIGCHLD
    PM->>CP: SIGINT（做停机检查点）
    CP-->>PM: PMSIGNAL_XLOG_IS_SHUTDOWN
    PM->>WS: SIGTERM（把剩余 WAL 送完）
    PM->>AR: SIGTERM（归档收尾）
    WS-->>PM: 退出
    AR-->>PM: 退出
    PM->>IO: SIGUSR2（io worker 收尾）
    IO-->>PM: 退出
    PM->>CP: SIGUSR2（checkpointer 退出）
    CP-->>PM: 退出
```

## 8 每类进程一行档案

这一节是本章最实用的一张表：**干什么 / 什么时候起 / 什么时候退 / 哪些 GUC 管着它**。
行号一栏是入口函数所在位置。

| 进程 | 类型 | 干什么 | 什么时候起 | 什么时候退 | 相关 GUC | 入口 |
| --- | --- | --- | --- | --- | --- | --- |
| backend | `B_BACKEND` | 服务一个客户端连接，跑完一条 SQL | 客户端连接到达，postmaster accept 后 fork | 连接断开、报错，或被 SIGTERM | `max_connections`、`superuser_reserved_connections` | `src/backend/tcop/postgres.c:PostgresMain` |
| wal sender | `B_WAL_SENDER` | 推 WAL、做 basebackup | 以 backend 身份起，认证后改标签 | 客户端断开、复制模式结束、停机时最后被杀 | `max_wal_senders`、`max_replication_slots`、`wal_sender_timeout` | `src/backend/replication/walsender.c:InitWalSender` |
| startup | `B_STARTUP` | 回放 WAL；热备时维持回放 | postmaster 启动即 fork | 恢复完成（发 `PMSIGNAL_RECOVERY_STARTED`）；热备下常驻 | `hot_standby`、`primary_conninfo`、`restore_command` | `src/backend/postmaster/startup.c:StartupProcessMain` |
| checkpointer | `B_CHECKPOINTER` | 做 checkpoint | postmaster 启动即 fork | SIGINT（写停机检查点）/ SIGUSR2（退出）/ SIGQUIT（崩溃） | `checkpoint_timeout`、`max_wal_size`、`checkpoint_completion_target` | `src/backend/postmaster/checkpointer.c:CheckpointerMain` |
| bgwriter | `B_BG_WRITER` | 把共享缓冲区里的脏页刷出去 | postmaster 启动即 fork | SIGTERM 退出；SIGQUIT 紧急退出 | `bgwriter_delay`、`bgwriter_lru_maxpages`、`bgwriter_flush_after` | `src/backend/postmaster/bgwriter.c:BackgroundWriterMain` |
| walwriter | `B_WAL_WRITER` | 把 WAL 写进磁盘 | 进入 `PM_RUN` 后 fork | SIGTERM | `wal_writer_delay`、`wal_writer_flush_after` | `src/backend/postmaster/walwriter.c:WalWriterMain` |
| archiver | `B_ARCHIVER` | 归档 WAL 段到备份目录 | `archive_mode` 打开时 | 归档完暂无事做就 sleep；SIGTERM / SIGUSR2 | `archive_mode`、`archive_command`、`archive_timeout` | `src/backend/postmaster/pgarch.c:PgArchiverMain` |
| wal receiver | `B_WAL_RECEIVER` | 从主库拉 WAL | startup 进程申请（`PMSIGNAL_START_WALRECEIVER`）后 postmaster fork | 主库断连或停机 | `primary_conninfo`、`wal_receiver_timeout`、`wal_receiver_status_interval` | `src/backend/replication/walreceiver.c:WalReceiverMain` |
| wal summarizer | `B_WAL_SUMMARIZER` | 写 `.summary` 供增量备份用 | `summarize_wal = on` | SIGTERM | `summarize_wal` | `src/backend/postmaster/walsummarizer.c:WalSummarizerMain` |
| autovacuum launcher | `B_AUTOVAC_LAUNCHER` | 调度 autovacuum worker | `autovacuum = on` 且进入 `PM_RUN` | SIGTERM | `autovacuum`、`autovacuum_naptime` | `src/backend/postmaster/autovacuum.c:AutoVacLauncherMain` |
| autovacuum worker | `B_AUTOVAC_WORKER` | 真跑 VACUUM / ANALYZE | launcher 通过 `PMSIGNAL_START_AUTOVAC_WORKER` 申请，postmaster fork | 干完活就退出；SIGTERM | `autovacuum_max_workers`、`autovacuum_worker_slots`、`autovacuum_vacuum_cost_limit` | `src/backend/postmaster/autovacuum.c:AutoVacWorkerMain` |
| bgworker | `B_BG_WORKER` | 扩展或内置的自启动常驻进程 | 静态注册或动态注册后被 postmaster fork | 入口函数返回就退出；SIGTERM；崩溃后按 `bgw_restart_time` 重启 | `max_worker_processes`、`max_parallel_workers` | `src/backend/postmaster/bgworker.c:BackgroundWorkerMain` |
| 逻辑复制 launcher | `B_BG_WORKER` | 调度 apply / tablesync worker | 静态注册，`BgWorkerStart_RecoveryFinished` 时启动 | SIGTERM；崩溃后 5 秒重启 | `max_logical_replication_workers` | `src/backend/replication/logical/launcher.c:ApplyLauncherMain` |
| apply / tablesync / 并行 apply | `B_BG_WORKER` | 逻辑复制的接收端 | launcher 动态注册 | 干完退出；`bgw_restart_time = BGW_NEVER_RESTART` | `max_sync_workers_per_subscription`、`max_parallel_apply_workers_per_subscription` | `src/backend/replication/logical/launcher.c:logicalrep_worker_launch` |
| slot sync worker | `B_SLOTSYNC_WORKER` | PG 18 新增：把复制槽同步到热备 | `sync_replication_slots = on` 且处于热备 | SIGTERM；异常退出按崩溃处理 | `sync_replication_slots` | `src/backend/replication/logical/slotsync.c:ReplSlotSyncWorkerMain` |
| io worker | `B_IO_WORKER` | 异步 I/O | `io_method = worker` | SIGUSR2 | `io_workers`、`io_method` | `src/backend/storage/aio/method_worker.c:IoWorkerMain` |
| syslogger | `B_LOGGER` | 收集日志并写文件 | `logging_collector = on` | SIGTERM | `logging_collector`、`log_destination` | `src/backend/postmaster/syslogger.c:SysLoggerMain` |

「什么时候起」这一列有两个常见误解要拆掉：

- **archiver 在恢复期间也可能起**。`archive_mode = always` 时，
  归档进程在 `PM_RECOVERY` / `PM_HOT_STANDBY` 状态也会被拉起来
  （`postmaster.c:LaunchMissingBackgroundProcesses`）；
- **wal receiver 不是 postmaster 主动起的**。是 startup 进程需要时才发
  `PMSIGNAL_START_WALRECEIVER`（`postmaster.c:process_pm_pmsignal`），
  postmaster 置一个 `WalReceiverRequested` 标志，下一轮主循环才 fork。

## 9 自启动后台进程：bgworker 机制

「后台进程」在 PG 里是个统一抽象。扩展想常驻一个进程，不用改 postmaster，
注册一个 `BackgroundWorker` 就行。结构体定义在
`src/include/postmaster/bgworker.h:BackgroundWorker`，三个启动时机在
`BgWorkerStart_PostmasterStart`：

| `bgw_start_time` | 何时启动 | 典型用途 |
| --- | --- | --- |
| `BgWorkerStart_PostmasterStart` | postmaster 一起来就起 | 监控、指标采集 |
| `BgWorkerStart_ConsistentState` | 数据库达到一致性状态后 | 并行查询 worker |
| `BgWorkerStart_RecoveryFinished` | 恢复结束后 | 逻辑复制 launcher |

注册分两条路，差别很大：

|  | `RegisterBackgroundWorker()` | `RegisterDynamicBackgroundWorker()` |
| --- | --- | --- |
| 调用者 | 只能是 postmaster 进程 | 任意 backend（postmaster 里不行） |
| 时机 | 只能在 `shared_preload_libraries` 加载时 | 运行时随时 |
| 触发方式 | postmaster 主动扫描并 fork | 注册后发 `PMSIGNAL_BACKGROUND_WORKER_CHANGE` 通知 postmaster |
| 重启 | 支持（`bgw_restart_time`） | 由注册者自己决定 |
| 典型使用者 | `pg_stat_statements`、逻辑复制 launcher、autovacuum launcher | 并行查询 worker、逻辑复制 apply worker |

静态注册这条路有一道硬门槛，`src/backend/postmaster/bgworker.c:RegisterBackgroundWorker`：

```c
// src/backend/postmaster/bgworker.c:945-969
	/*
	 * Static background workers can only be registered in the postmaster
	 * process.
	 */
	if (IsUnderPostmaster || !IsPostmasterEnvironment)
	{
		/*
		 * In EXEC_BACKEND or single-user mode, we process
		 * shared_preload_libraries in backend processes too.  We cannot
		 * register static background workers at that stage, but many
		 * libraries' _PG_init() functions don't distinguish whether they're
		 * being loaded in the postmaster or in a backend, they just check
		 * process_shared_preload_libraries_in_progress.  It's a bit sloppy,
		 * but for historical reasons we tolerate it.  In EXEC_BACKEND mode,
		 * the background workers should already have been registered when the
		 * library was loaded in postmaster.
		 */
		if (process_shared_preload_libraries_in_progress)
			return;
		ereport(LOG,
				(errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
				 errmsg("background worker \"%s\": must be registered in \"shared_preload_libraries\"",
						worker->bgw_name)));
		return;
	}
```

这条报错是坑点一（11 节）的核心来源：扩展的 `_PG_init()` 在
`shared_preload_libraries` 之外被加载时，静态注册会失败，
日志里留下一句 `must be registered in "shared_preload_libraries"`，
但进程**不会**起来，而且没有任何 FATAL——注册函数只是 `return`。

静态注册还要受 `max_worker_processes` 约束：

```c
// src/backend/postmaster/bgworker.c:1000-1011
	if (++numworkers > max_worker_processes)
	{
		ereport(LOG,
				(errcode(ERRCODE_CONFIGURATION_LIMIT_EXCEEDED),
				 errmsg("too many background workers"),
				 errdetail_plural("Up to %d background worker can be registered with the current settings.",
							  "Up to %d background workers can be registered with the current settings.",
							  max_worker_processes,
							  max_worker_processes),
				 errhint("Consider increasing the configuration parameter \"%s\".", "max_worker_processes")));
		return;
	}
```

**注册数超了也是静默失败**——只有一条 LOG。扩展作者通常不会去看这条日志，
于是表现为「我的 worker 一直没起来，但没有任何报错」。

动态注册这条路则由 backend 在运行时发起，`src/backend/postmaster/bgworker.c:RegisterDynamicBackgroundWorker`：

```c
// src/backend/postmaster/bgworker.c:1062-1090
	if (!IsUnderPostmaster)
		return false;

	if (!SanityCheckBackgroundWorker(worker, ERROR))
		return false;

	parallel = (worker->bgw_flags & BGWORKER_CLASS_PARALLEL) != 0;

	LWLockAcquire(BackgroundWorkerLock, LW_EXCLUSIVE);

	/*
	 * If this is a parallel worker, check whether there are already too many
	 * parallel workers; if so, don't register another one.  Our view of
	 * parallel_terminate_count may be slightly stale, but that doesn't really
	 * matter: we would have gotten the same result if we'd arrived here
	 * slightly earlier anyway.  There's no help for it, either, since the
	 * postmaster must not take locks; a memory barrier wouldn't guarantee
	 * anything useful.
	 */
	if (parallel && (BackgroundWorkerData->parallel_register_count -
					 BackgroundWorkerData->parallel_terminate_count) >=
		max_parallel_workers)
	{
		Assert(BackgroundWorkerData->parallel_register_count -
			   BackgroundWorkerData->parallel_terminate_count <=
			   MAX_PARALLEL_WORKER_LIMIT);
		LWLockRelease(BackgroundWorkerLock);
		return false;
	}
```

注册成功后往共享内存槽位里写一份 `BackgroundWorker`，
再发信号叫 postmaster 来看一眼（`bgworker.c:RegisterDynamicBackgroundWorker`）。

并行查询 worker 就是这条路：`src/backend/access/transam/parallel.c:LaunchParallelWorkers`
配置好 worker 的字段，然后调 `RegisterDynamicBackgroundWorker()`：

```c
// src/backend/access/transam/parallel.c:600-613
	/* Configure a worker. */
	memset(&worker, 0, sizeof(worker));
	snprintf(worker.bgw_name, BGW_MAXLEN, "parallel worker for PID %d",
			 MyProcPid);
	snprintf(worker.bgw_type, BGW_MAXLEN, "parallel worker");
	worker.bgw_flags =
		BGWORKER_SHMEM_ACCESS | BGWORKER_BACKEND_DATABASE_CONNECTION
		| BGWORKER_CLASS_PARALLEL;
	worker.bgw_start_time = BgWorkerStart_ConsistentState;
	worker.bgw_restart_time = BGW_NEVER_RESTART;
	sprintf(worker.bgw_library_name, "postgres");
	sprintf(worker.bgw_function_name, "ParallelWorkerMain");
	worker.bgw_main_arg = UInt32GetDatum(dsm_segment_handle(pcxt->seg));
	worker.bgw_notify_pid = MyProcPid;
```

注意 `BGWORKER_CLASS_PARALLEL` 这个标志——它就是 10 节那条额度检查的开关。

worker 进程本身的入口是 `BackgroundWorkerMain()`
（`src/backend/postmaster/bgworker.c:BackgroundWorkerMain`），开头做的事和辅助进程类似但更完整：

```c
// src/backend/postmaster/bgworker.c:740-778
	MyBgworkerEntry = worker;
	MyBackendType = B_BG_WORKER;
	init_ps_display(worker->bgw_name);

	Assert(GetProcessingMode() == InitProcessing);

	/* Apply PostAuthDelay */
	if (PostAuthDelay > 0)
		pg_usleep(PostAuthDelay * 1000000L);

	/*
	 * Set up signal handlers.
	 */
	if (worker->bgw_flags & BGWORKER_BACKEND_DATABASE_CONNECTION)
	{
		/*
		 * SIGINT is used to signal canceling the current action
		 */
		pqsignal(SIGINT, StatementCancelHandler);
		pqsignal(SIGUSR1, procsignal_sigusr1_handler);
		pqsignal(SIGFPE, FloatExceptionHandler);

		/* XXX Any other handlers needed here? */
	}
	else
	{
		pqsignal(SIGINT, SIG_IGN);
		pqsignal(SIGUSR1, SIG_IGN);
		pqsignal(SIGFPE, SIG_IGN);
	}
	pqsignal(SIGTERM, bgworker_die);
	/* SIGQUIT handler was already set up by InitPostmasterChild */
	pqsignal(SIGHUP, SIG_IGN);

	InitializeTimeouts();		/* establishes SIGALRM handler */

	pqsignal(SIGPIPE, SIG_IGN);
	pqsignal(SIGUSR2, SIG_IGN);
	pqsignal(SIGCHLD, SIG_DFL);
```

差别在 `BGWORKER_BACKEND_DATABASE_CONNECTION` 这个标志：
带这个标志的 worker 有完整的信号语义（SIGINT 取消当前动作、
SIGUSR1 是 procsignal 通道），不带的话 SIGINT/SIGUSR1/SIGFPE 全忽略。

worker 想连数据库，要自己调 `BackgroundWorkerInitializeConnection()`
（`bgworker.c:BackgroundWorkerInitializeConnection`），而且**必须**在注册时
带上 `BGWORKER_BACKEND_DATABASE_CONNECTION`，否则运行期会 FATAL：

```c
//  src/backend/postmaster/bgworker.c:866-880
	if (!(worker->bgw_flags & BGWORKER_BACKEND_DATABASE_CONNECTION))
		ereport(FATAL,
				(errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
				 errmsg("database connection requirement not indicated during registration")));

	InitPostgres(dbname, InvalidOid,	/* database to connect to */
				 username, InvalidOid,	/* role to connect as */
				 init_flags,
				 NULL);			/* no out_dbname */

	/* it had better not gotten out of "init" mode yet */
	if (!IsInitProcessingMode())
		ereport(ERROR,
				(errmsg("invalid processing mode in background worker")));
	SetProcessingMode(NormalProcessing);
```

SIGTERM 的处理很干脆——`bgworker_die()`（`src/backend/postmaster/bgworker.c:bgworker_die`）
直接 FATAL：

```c
// src/backend/postmaster/bgworker.c:703-712
static void
bgworker_die(SIGNAL_ARGS)
{
	sigprocmask(SIG_SETMASK, &BlockSig, NULL);

	ereport(FATAL,
			(errcode(ERRCODE_ADMIN_SHUTDOWN),
			 errmsg("terminating background worker \"%s\" due to administrator command",
					MyBgworkerEntry->bgw_type)));
}
```

逻辑复制用的是同一套机制。launcher 是静态注册
（`src/backend/replication/logical/launcher.c:ApplyLauncherRegister`）：

```c
// src/backend/replication/logical/launcher.c:939-956
	if (max_logical_replication_workers == 0 || IsBinaryUpgrade)
		return;

	memset(&bgw, 0, sizeof(bgw));
	bgw.bgw_flags = BGWORKER_SHMEM_ACCESS |
		BGWORKER_BACKEND_DATABASE_CONNECTION;
	bgw.bgw_start_time = BgWorkerStart_RecoveryFinished;
	snprintf(bgw.bgw_library_name, MAXPGPATH, "postgres");
	snprintf(bgw.bgw_function_name, BGW_MAXLEN, "ApplyLauncherMain");
	snprintf(bgw.bgw_name, BGW_MAXLEN,
			 "logical replication launcher");
	snprintf(bgw.bgw_type, BGW_MAXLEN,
			 "logical replication launcher");
	bgw.bgw_restart_time = 5;
	bgw.bgw_notify_pid = 0;
	bgw.bgw_main_arg = (Datum) 0;

	RegisterBackgroundWorker(&bgw);
```

apply / tablesync / 并行 apply 则是 launcher 动态注册的
（`launcher.c:logicalrep_worker_launch`），
`bgw_restart_time = BGW_NEVER_RESTART` 意味着**不自动重启**——
逻辑复制的 worker 死了就死了，由 launcher 下一轮重新调度。

```mermaid
graph LR
    SPL["shared_preload_libraries<br/>扩展 _PG_init"]
    REGA["RegisterBackgroundWorker<br/>bgworker.c:939"]
    REGD["RegisterDynamicBackgroundWorker<br/>bgworker.c:1045"]
    SLOT["BackgroundWorkerSlot<br/>共享内存槽位"]
    PMSIG["PMSIGNAL_BACKGROUND_WORKER_CHANGE"]
    PMP["postmaster 主循环<br/>maybe_start_bgworkers"]
    FORK["postmaster_child_launch<br/>B_BG_WORKER"]
    MAIN["BackgroundWorkerMain<br/>bgworker.c:718"]

    SPL --> REGA
    REGA --> SLOT
    REGD --> SLOT
    REGD --> PMSIG
    SLOT --> PMP
    PMSIG --> PMP
    PMP --> FORK
    FORK --> MAIN
```

### 1 PG 18 的框架重构

如果你手上的资料是 PG 16/17 时代的，有一批名字要换：

| 老名字（≤ PG 17） | PG 18 名字 | 落点 |
| --- | --- | --- |
| `start_bgwriter()` 等一族 | `StartChildProcess(BackendType)` + `child_process_kinds[]` | `src/backend/postmaster/launch_backend.c:child_process_kinds` |
| `AuxProcessMain()` | `AuxiliaryProcessMainCommon()` | `src/backend/postmaster/auxprocess.c:AuxiliaryProcessMainCommon` |
| `sigchld_handler()` | `handle_pm_child_exit_signal()` / `process_pm_child_exit()` | `src/backend/postmaster/postmaster.c:handle_pm_child_exit_signal`、`src/backend/postmaster/postmaster.c:process_pm_child_exit` |
| `CleanupBackgroundWorker()` | `CleanupBackend()` | `src/backend/postmaster/postmaster.c:CleanupBackend` |
| `src/backend/postmaster/postmaster.h` | `src/include/postmaster/postmaster.h` | 头文件搬进了 `src/include/` |
| `src/backend/postmaster/pgstat.c` | `src/backend/utils/activity/pgstat.c` | pgstat 挪了目录 |
| `src/backend/postmaster/walreceiver.c` | `src/backend/replication/walreceiver.c` | 复制相关挪了目录 |
| `src/backend/postmaster/walsender.c` | `src/backend/replication/walsender.c` | 同上 |
| `src/backend/postmaster/logical.c` | `src/backend/replication/logical/launcher.c` | 同上 |

好处是「拉起一个进程」只有一条路径，加新进程类型只需在 `BackendType`
枚举和 `child_process_kinds[]` 两处各加一行。代价是旧文章的路径与函数名会失效。

## 10 额度关系：max_worker_processes 与 max_parallel_workers

这两个参数名字接近，管的不是同一件事（都定义在 `src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`）：

| 参数 | 上下文 | 默认值 | 管什么 |
| --- | --- | --- | --- |
| `max_worker_processes` | `PGC_POSTMASTER` | 8 | bgworker 进程槽位总数：静态注册数上限、`B_BG_WORKER` 池大小、共享内存 `BackgroundWorkerData` 槽位数组长度 |
| `max_parallel_workers` | `PGC_USERSET` | 8 | **同时在跑**的并行 worker 数量上限，只对带 `BGWORKER_CLASS_PARALLEL` 标志的 worker 生效 |
| `max_logical_replication_workers` | `PGC_POSTMASTER` | 4 | 逻辑复制 worker 槽位（launcher + apply + tablesync + 并行 apply 共用） |
| `autovacuum_worker_slots` | `PGC_POSTMASTER` | 16 | autovacuum worker 的 `PMChild` 槽位数 |
| `autovacuum_max_workers` | `PGC_SIGHUP` | 3 | **同时在跑**的 autovacuum worker 数 |
| `io_workers` | `PGC_SIGHUP` | 3 | io worker 进程数，上限 `MAX_IO_WORKERS`（32，`src/include/storage/proc.h:MAX_IO_WORKERS`） |

两条额度线的区别，用一句话说清：

- **`max_worker_processes` 管「有多少个位置」**——它是池的大小、槽位数组的长度，
  进程启动又结束，这个位置可以反复用；
- **`max_parallel_workers` 管「同一时刻有多少个在跑」**——
  它在 `RegisterDynamicBackgroundWorker()` 里用
  `parallel_register_count - parallel_terminate_count` 判断
  （`src/backend/postmaster/bgworker.c:RegisterDynamicBackgroundWorker`）。

两个数的关系是**包含但不相等**：`max_parallel_workers` 必须在
`max_worker_processes` 之内才有意义——并行 worker 本身也要占 `B_BG_WORKER` 槽位。

所以 `max_worker_processes = 8`、`max_parallel_workers = 16` 这种配置，
实际并行度上限是 8（受池大小卡住），日志上却看不出问题。

反过来，`max_worker_processes` 也不只是给并行 worker 用的：
逻辑复制的 apply worker、`pg_stat_statements` 这类扩展注册的 worker、
autovacuum worker 占的都是别的池（`B_BG_WORKER` 之外的 `B_AUTOVAC_WORKER`）
或同一个 `B_BG_WORKER` 池。

`max_worker_processes` 是 `PGC_POSTMASTER`，改了要重启；
`max_parallel_workers` 是 `PGC_USERSET`，会话级就能调。
这是很多人「调了不生效」的来源：以为改了 `max_parallel_workers`
就能提高并行度，结果撞上的是需要重启的 `max_worker_processes`。

## 11 坑点一：GUC 配错导致进程起不来

这一类问题的共同特征是：**没有 FATAL，只有一条 LOG，然后进程就是不来**。

四种典型配法与症状：

| 配错 | 症状 | 日志关键字 | 修法 |
| --- | --- | --- | --- |
| 扩展没进 `shared_preload_libraries` | 静态注册的 worker 不出现 | `must be registered in "shared_preload_libraries"` | 加进 `shared_preload_libraries` 并重启 |
| 注册数超过 `max_worker_processes` | 部分 worker 不出现 | `too many background workers` | 调大 `max_worker_processes`（要重启） |
| 运行时 `max_parallel_workers` 太小 | 并行查询退化成单进程 | 无明显日志，`EXPLAIN` 里没有 Gather | 会话级 `SET max_parallel_workers` |
| `autovacuum_worker_slots` 太小 | worker 起不来 | `no slot available for new autovacuum worker process` | 调大 `autovacuum_worker_slots`（要重启） |
| `max_logical_replication_workers = 0` | 订阅不推进 | 无 | 该 GUC 为 0 时 `ApplyLauncherRegister()` 直接 return（`launcher.c:ApplyLauncherRegister`） |

排查顺序建议这样走，成本从低到高：

1. `SHOW max_worker_processes;` 看额度够不够；
2. `SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'background worker';`
   看现在有几个；
3. 翻日志找 `too many background workers` / `no slot available`；
4. 再看 `pg_stat_activity` 里的 `backend_type` 是不是压根没有你期望的那一类。

`backend_type` 这个字段是 PG 10 之后加的，对应 `BackendType` 枚举，
查的就是本节表格第二列那些值。

## 12 坑点二：autovacuum 与逻辑复制的相互影响

两者看起来不相干，实际在四个地方互相咬。

**第一处：都吃 `max_worker_processes` 之外的那点进程资源。**
autovacuum worker 占 `B_AUTOVAC_WORKER` 池（大小 `autovacuum_worker_slots`），
逻辑复制 worker 占 `B_BG_WORKER` 池（大小 `max_worker_processes`）。

池是分开的，但**进程数、文件描述符、共享内存段**是共享资源。

autovacuum 一次能并发几个 worker 由 `autovacuum_max_workers` 控制（默认 3）。

逻辑复制侧由 `max_logical_replication_workers`（默认 4）和
`max_sync_workers_per_subscription`（默认 2）、
`max_parallel_apply_workers_per_subscription`（默认 2）控制。

两边一起调高，进程数会叠加。

**第二处：autovacuum 制造大量 WAL，逻辑复制要重放。**
autovacuum 清理死元组会写 WAL；订阅端收到这些 WAL 之后，
apply worker 还得在订阅端对同样的表做一次清理。

结果是「主库 autovacuum 很忙 → 订阅端 apply worker 也很忙」，
两边互相拖慢。观察手段是 `pg_stat_progress_vacuum` 和
`pg_stat_subscription` 一起看。

**第三处：复制槽会挡住 autovacuum。**
这是最容易被忽略、后果也最重的一条。

主库上的逻辑复制槽如果长时间不消费，`xmin` 就一直卡着，
autovacuum **不敢**清理那些死元组——表会持续膨胀。
所以「autovacuum 不工作」的第一个排查方向不是 `autovacuum` 这几个 GUC，
而是复制槽的状态：

```sql
SELECT slot_name, active, restart_lsn,
       pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)) AS retained
FROM pg_replication_slots;
```

`restart_lsn` 离当前 WAL 位置越远，被挡住的垃圾越多。
`pg_replication_slots` 里的 `wal_status` 字段（PG 13 之后）
直接给出 `extended` / `unreserved` / `lost` 三种状态。

**第四处：二进制升级模式下两个都不许跑。**
`IsBinaryUpgrade` 为真时，`ApplyLauncherRegister()` 直接 return
逻辑复制 launcher 不启动；
postmaster 也不起 autovacuum launcher（`postmaster.c:LaunchMissingBackgroundProcesses`）。

那里的注释写明是防止 autovacuum 提前更新 `relfrozenxid`。
这一条是保护措施，不要当 bug 报。

## 13 坑点三：PG 18 的 slot sync worker

`sync_replication_slots` 是 PG 18 的新 GUC（`src/backend/utils/misc/guc_tables.c:ConfigureNamesBool`，
上下文 `PGC_SIGHUP`，默认 `false`）。它解决的问题是：
热备上的逻辑复制槽（failover slot）需要跟着主库一起推进，
否则主备切换后订阅会丢掉变更。

实现方式是新增一种进程类型 `B_SLOTSYNC_WORKER`
（`src/include/miscadmin.h:B_SLOTSYNC_WORKER`），入口在
`src/backend/replication/logical/slotsync.c:ReplSlotSyncWorkerMain`：

```c
// src/backend/replication/logical/slotsync.c:1456-1477
void
ReplSlotSyncWorkerMain(const void *startup_data, size_t startup_data_len)
{
	WalReceiverConn *wrconn = NULL;
	char	   *dbname;
	char	   *err;
	sigjmp_buf	local_sigjmp_buf;
	StringInfoData app_name;

	Assert(startup_data_len == 0);

	MyBackendType = B_SLOTSYNC_WORKER;

	init_ps_display(NULL);

	Assert(GetProcessingMode() == InitProcessing);

	/*
	 * Create a per-backend PGPROC struct in shared memory.  We must do this
	 * before we access any shared memory.
	 */
	InitProcess();
```

它的启动条件写在 `LaunchMissingBackgroundProcesses()`
（`src/backend/postmaster/postmaster.c:LaunchMissingBackgroundProcesses`）：

```c
// src/backend/postmaster/postmaster.c:3353-3356
	if (SlotSyncWorkerPMChild == NULL && pmState == PM_HOT_STANDBY &&
		Shutdown <= SmartShutdown && sync_replication_slots &&
		ValidateSlotSyncParams(LOG) && SlotSyncWorkerCanRestart())
		SlotSyncWorkerPMChild = StartChildProcess(B_SLOTSYNC_WORKER);
```

五个条件缺一不可：**热备状态** + **不是停机中** + **GUC 打开** +
**参数校验通过** + **距上次启动够久**（重启间隔 10 秒，
`SLOTSYNC_RESTART_INTERVAL_SEC`，`slotsync.c:SLOTSYNC_RESTART_INTERVAL_SEC`）。

两个容易踩的点：

- **`ValidateSlotSyncParams()` 会失败**。它检查的是复制槽命名约定和
  主库连接参数（`slotsync.c:ValidateSlotSyncParams`）。参数不合规时进程压根不启动，
  日志里只有一条校验失败消息，不是 FATAL；
- **异常退出被当作崩溃处理**。`src/backend/postmaster/postmaster.c:process_pm_child_exit`
  写得很清楚：正常退出（0）或 FATAL 退出（1）可以忽略——
  FATAL 常常是 libpqwalreceiver 在主库提升（promotion）时收到停机请求导致的；
  其它退出码按崩溃处理，会触发整个集群的恢复循环。

睡眠间隔是动态的：`MIN_SLOTSYNC_WORKER_NAPTIME_MS`（200 毫秒）到
`MAX_SLOTSYNC_WORKER_NAPTIME_MS`（30 秒），按槽位活跃度调整
（`slotsync.c:MIN_SLOTSYNC_WORKER_NAPTIME_MS`）。

## 14 坑点四：额度耗尽的三种不同报错

三种「额度用完」的错误来自三套不同的计数，症状相似，根因不同：

| 报错 | 来自 | 计数的是什么 | 修哪个参数 |
| --- | --- | --- | --- |
| `no slot available for new autovacuum worker process` | `postmaster.c:StartChildProcess` | `B_AUTOVAC_WORKER` 池空了 | `autovacuum_worker_slots`（要重启） |
| `no slot available for new background worker process` | `postmaster.c:StartBackgroundWorker` | `B_BG_WORKER` 池空了 | `max_worker_processes`（要重启） |
| `too many background workers` | `bgworker.c:RegisterBackgroundWorker` | 静态注册数超了 | `max_worker_processes`（要重启） |
| `out of logical replication worker slots` | `src/backend/replication/logical/launcher.c:logicalrep_worker_launch` | 逻辑复制自己的槽位表满了 | `max_logical_replication_workers`（要重启） |

注意 `autovacuum_worker_slots` 与 `autovacuum_max_workers` 是一对容易混的参数：
前者是**槽位数**（有多少个位置），后者是**同时在跑几个**。

把 `autovacuum_max_workers` 调到 10 而 `autovacuum_worker_slots` 还是默认 16，
跑不满 10 个并发是可能的——同一时刻能起的 worker 还受
`autovacuum_naptime` 调度节奏和单个库上正在 vacuum 的表数限制。

## 15 怎么验证：四种手段

**一、看清当下有哪些进程。**

```sql
SELECT pid, backend_type, application_name, state,
       query_start, backend_start
FROM pg_stat_activity
ORDER BY backend_type, pid;
```

`backend_type` 取值就是 8 那张表的第二列。
`pg_stat_activity` 里的行是**共享内存**里的快照，
它反映的是「进程活着」，不是「进程在干活」。

**二、看历史与当前活动。**

```sql
SELECT * FROM pg_stat_activity WHERE backend_type = 'autovacuum worker';
SELECT * FROM pg_stat_progress_vacuum;
SELECT slot_name, active, wal_status FROM pg_replication_slots;
```

**三、翻日志。** 把 `log_min_messages` 调到 `debug1`，
`log_min_messages` 本身就是 `PGC_USERSET`（`src/backend/utils/misc/guc_tables.c` 里
有它的定义），会话级就能改：

```sql
SET log_min_messages = 'debug1';
```

postmaster 的 `DEBUG1` 日志会打出 `registering background worker "..."`
（`bgworker.c:RegisterBackgroundWorker`）和 `starting background worker process "..."`
（`postmaster.c:StartBackgroundWorker`）。

这两行能直接确认注册与拉起分别发生在哪一步。
`DEBUG4` 级别还有 `reaping dead processes`（`postmaster.c:process_pm_child_exit`）。

**四、用 gdb 断点看 fork。**

```bash
gdb -p $(head -1 $PGDATA/postmaster.pid)
(gdb) break postmaster_child_launch
(gdb) continue
(gdb) print child_type
(gdb) print child_process_kinds[child_type].name
```

`child_type` 是一个 `BackendType` 枚举值，
`child_process_kinds[child_type].name` 直接给出进程名字符串。
在 `postmaster_child_launch` 上设断点，是看清「此刻到底在拉什么进程」最快的办法。

复现停机顺序的话，把 `log_min_messages` 提到 `debug1`，
然后 `pg_ctl stop -m fast`，日志里会按 `PMState` 的顺序
把 SIGTERM、SIGINT、SIGUSR2 依次打出来。

## 16 坑点速查表

| 现象 | 根因 | 定位点 | 处理方向 |
| --- | --- | --- | --- |
| 扩展的 worker 不出现，日志只有一条 LOG | 静态注册要求在 `shared_preload_libraries` 里 | `src/backend/postmaster/bgworker.c:RegisterBackgroundWorker` | 加进 `shared_preload_libraries` 并重启 |
| 部分 worker 不出现，`too many background workers` | 静态注册数超过 `max_worker_processes` | 同上 | 调大 `max_worker_processes`（`PGC_POSTMASTER`，要重启） |
| `no slot available for new background worker process` | `B_BG_WORKER` 池空 | `src/backend/postmaster/postmaster.c:StartBackgroundWorker` | 调大 `max_worker_processes`；或减少常驻 worker |
| `no slot available for new autovacuum worker process` | `B_AUTOVAC_WORKER` 池空 | `src/backend/postmaster/postmaster.c:StartChildProcess` | 调大 `autovacuum_worker_slots` |
| `out of logical replication worker slots` | 逻辑复制槽位表满 | `src/backend/replication/logical/launcher.c:logicalrep_worker_launch` | 调大 `max_logical_replication_workers`；检查是否有订阅卡住 |
| 并行查询不并行 | `max_parallel_workers` 太小，或撞上 `max_worker_processes` | `src/backend/postmaster/bgworker.c:RegisterDynamicBackgroundWorker` | 先会话级 `SET`，再检查池大小 |
| 表持续膨胀、autovacuum 像是没干活 | 复制槽卡住 `xmin`，死元组不敢清 | `pg_replication_slots.wal_status`、`pg_stat_progress_vacuum` | 排查消费端；必要时丢弃槽 |
| 主备切换后逻辑订阅丢变更 | 热备没开 `sync_replication_slots` | `src/backend/utils/misc/guc_tables.c:ConfigureNamesBool` | 热备上打开并 reload |
| slot sync worker 不启动 | 不在热备 / GUC 关 / `ValidateSlotSyncParams()` 失败 | `src/backend/postmaster/postmaster.c:LaunchMissingBackgroundProcesses` | 逐条核对五个启动条件 |
| slot sync worker 异常退出触发集群恢复 | 退出码既非 0 也非 1，按崩溃处理 | `src/backend/postmaster/postmaster.c:process_pm_child_exit` | 查崩溃前的日志；先看是否主库提升导致 |
| 停机卡住不动 | 子进程不响应 SIGTERM | `src/backend/postmaster/postmaster.c:ServerLoop` | 5 秒后自动 SIGKILL；查是哪个进程 |
| wal sender 没起来 | `max_wal_senders` 是 `PGC_POSTMASTER`，改了没重启 | `src/backend/utils/misc/guc_tables.c:ConfigureNamesInt` | 重启 |
| 找不到 `src/backend/postmaster/postmaster.h` | PG 18 头文件搬到了 `src/include/` | `src/include/postmaster/postmaster.h` | 按新路径找 |

## 17 常见误区

1. **「postmaster fork 了所有后台进程」**——不成立。autovacuum worker、
   并行查询 worker、逻辑复制 apply worker 都是上游进程申请、postmaster 代 fork。
2. **「wal sender 是 postmaster 直接起的」**——不成立。它先以 `B_BACKEND` 身份起，
   认证后才改标签（`src/backend/tcop/backend_startup.c:ProcessStartupPacket`）。
3. **「`max_worker_processes` 就是并行 worker 数」**——不成立。
   它管的是 bgworker 槽位总数，并行度另由 `max_parallel_workers` 管。
4. **「改了 GUC 不生效」通常不是 bug，而是上下文不对**——
   `PGC_POSTMASTER` 的参数要重启，`PGC_SIGHUP` 的要 reload，
   `PGC_USERSET` 的会话级就能改。
5. **「`autovacuum_max_workers` 决定同时能跑几个 vacuum」**——它决定同时在跑几个 worker，
   同一个库上正在 vacuum 的表仍然受 `autovacuum_vacuum_cost_limit` 等限速参数约束。
6. **「子进程崩了只是少一个进程」**——不成立。辅助进程崩溃会让 postmaster
   认为共享内存可能损坏，转入崩溃恢复循环。
7. **「辅助进程是普通 backend 的一种」**——不是。辅助进程有 PGPROC 但不连数据库、
   不跑事务、绕开系统表（`src/backend/postmaster/auxprocess.c:AuxiliaryProcessMainCommon`）。
8. **「`bgw_restart_time` 是超时时间」**——不是。它是崩溃后**隔多久重启**，
   `BGW_NEVER_RESTART`（-1）表示永不重启。
9. **「postmaster 会主动给 walsender 发 SIGTERM 收尾」**——它在停机序列里排得比较靠后，
   目的是把停机检查点之后的 WAL 也送出去（`src/backend/replication/walsender.c:InitWalSender`）。
10. **「syslogger 是普通辅助进程」**——它不进共享内存、没有 PGPROC，
    `child_process_kinds[]` 里它的 `shmem_attach` 是 `false`。

## 18 反模式

- **拿 `ps` 的进程名当真相**。`ps` 看到的是 OS 层面的进程，
  `pg_stat_activity.backend_type` 才是 PG 内部认的类型。两者未必对得上
  （比如 walsender 在 OS 层看仍是 `postgres`）。
- **靠 grep 老文章里的函数名找代码**。PG 18 改过一轮进程框架，
  `start_bgwriter()`、`AuxProcessMain()`、`sigchld_handler()` 都已不存在。
- **把 `max_parallel_workers` 调到比 `max_worker_processes` 还大**。
  并行 worker 也占 `B_BG_WORKER` 槽位，实际并行度会被池大小卡住，
  而日志上看不出任何异常。
- **在 `shared_preload_libraries` 之外指望静态 worker 起来**。
  注册会静默失败，只有日志。
- **用 `kill -9` 直接杀子进程**。这会走崩溃路径而不是正常停机路径，
  可能连带触发集群恢复。要停就停整个实例。
- **只看 `pg_stat_activity` 判断进程是否健康**。它是快照，不反映进程在做什么；
  看进度要配 `pg_stat_progress_*`。
- **在扩展代码里用 `RegisterBackgroundWorker()` 而不加
  `BGWORKER_BACKEND_DATABASE_CONNECTION`，却在运行期调
  `BackgroundWorkerInitializeConnection()`**——运行期 FATAL
  （`src/backend/postmaster/bgworker.c:BackgroundWorkerInitializeConnection`）。

## 19 源码引用索引

| 主题 | 文件:行号 | 说明 |
| --- | --- | --- |
| 进程类型枚举 | `src/include/miscadmin.h:BackendType` | `BackendType`，17 种有效类型 |
| 类型谓词宏 | `src/include/miscadmin.h:AmRegularBackendProcess` | `Am*Process()` 系列 |
| 子进程分派表 | `src/backend/postmaster/launch_backend.c:child_process_kinds` | `child_process_kinds[]` |
| fork 主干 | `src/backend/postmaster/launch_backend.c:postmaster_child_launch` | `postmaster_child_launch()` |
| fork 本体 | `src/backend/postmaster/fork_process.c:fork_process` | 信号阻塞、`PG_OOM_ADJUST_FILE`、随机数初始化 |
| 子进程脱钩 | `src/backend/utils/init/miscinit.c:InitPostmasterChild` | `InitPostmasterChild()`、`setsid()`、SIGQUIT |
| 辅助进程引导 | `src/backend/postmaster/auxprocess.c:AuxiliaryProcessMainCommon` | `AuxiliaryProcessMainCommon()` |
| 槽位池 | `src/backend/postmaster/pmchild.c:PMChildPool` | `PMChildPool` 与 `InitPostmasterChildSlots()` |
| `PMChild` 结构 | `src/include/postmaster/postmaster.h:pid` | pid / child_slot / bkend_type |
| walsender 改标签的说明 | `src/include/postmaster/postmaster.h` | 为什么 wal sender 先占 backend 池 |
| 状态机枚举 | `src/backend/postmaster/postmaster.c:PM_INIT` | `PMState` |
| postmaster 信号安装 | `src/backend/postmaster/postmaster.c:PostmasterMain` | SIGHUP/INT/QUIT/TERM/USR1/USR2/CHLD |
| `SIGCHLD` 处理 | `src/backend/postmaster/postmaster.c:handle_pm_child_exit_signal` | `handle_pm_child_exit_signal()` |
| 回收与分派 | `src/backend/postmaster/postmaster.c:process_pm_child_exit` | `process_pm_child_exit()` |
| 崩溃判定 | `src/backend/postmaster/postmaster.c:CleanupBackend` 起 | `CleanupBackend()` |
| 停机主线 | `src/backend/postmaster/postmaster.c:PostmasterStateMachine` 起 | `PostmasterStateMachine()` |
| SIGTERM 广播 + SIGINT 停机检查点 | 同上 | 状态机第一步与第二步 |
| 归档 / io worker / checkpointer 收尾 | 同上 | 状态机第四、五步 |
| SIGKILL 兜底 | `src/backend/postmaster/postmaster.c:ServerLoop` | `SIGKILL_CHILDREN_AFTER_SECS = 5` |
| 缺进程补拉 | `src/backend/postmaster/postmaster.c:LaunchMissingBackgroundProcesses` | `LaunchMissingBackgroundProcesses()` |
| 拉起入口 | `src/backend/postmaster/postmaster.c:StartChildProcess` | `StartChildProcess()` |
| autovacuum worker 补拉 | `src/backend/postmaster/postmaster.c:process_pm_pmsignal` | `PMSIGNAL_START_AUTOVAC_WORKER` |
| bgworker 拉起 | `src/backend/postmaster/postmaster.c:StartBackgroundWorker` | `StartBackgroundWorker()` |
| bgworker 入口 | `src/backend/postmaster/bgworker.c:BackgroundWorkerMain` | `BackgroundWorkerMain()` |
| worker 连数据库 | `src/backend/postmaster/bgworker.c:BackgroundWorkerInitializeConnection` | `BackgroundWorkerInitializeConnection()` |
| 静态注册限制 | `src/backend/postmaster/bgworker.c:RegisterBackgroundWorker` | 必须 `shared_preload_libraries` |
| 静态注册额度 | 同上 | `too many background workers` |
| 动态注册与并行上限 | `src/backend/postmaster/bgworker.c:RegisterDynamicBackgroundWorker` | `RegisterDynamicBackgroundWorker()` |
| `BackgroundWorker` 结构与标志 | `src/include/postmaster/bgworker.h:BGW_DEFAULT_RESTART_INTERVAL` | 启动时机、flags、restart 时间 |
| 并行 worker 配置 | `src/backend/access/transam/parallel.c:LaunchParallelWorkers` | `BGWORKER_CLASS_PARALLEL` 的用法 |
| 逻辑复制 launcher 注册 | `src/backend/replication/logical/launcher.c:ApplyLauncherRegister` | `ApplyLauncherRegister()` |
| 逻辑复制 worker 注册 | `src/backend/replication/logical/launcher.c:logicalrep_worker_launch` | apply / tablesync / 并行 apply |
| slot sync worker | `src/backend/replication/logical/slotsync.c:ReplSlotSyncWorkerMain` | `ReplSlotSyncWorkerMain()` |
| autovacuum 的两级结构 | `src/backend/postmaster/autovacuum.c` | launcher 不自己 fork 的理由 |
| walsender 声明 | `src/backend/replication/walsender.c:InitWalSender` | `InitWalSender()` |
| 共享内存信号枚举 | `src/include/storage/pmsignal.h:PMSIGNAL_RECOVERY_STARTED` | `PMSIGNAL_*` |
| 关键 GUC | `src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`、`src/backend/utils/misc/guc_tables.c:ConfigureNamesBool` | 额度与开关类参数 |

## 20 核心机制总结

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| postmaster fork 了哪些进程 | 直接 fork：startup、checkpointer、bgwriter、walwriter、archiver、walreceiver、wal_summarizer、io_worker、syslogger、autovacuum launcher、slot sync worker、bgworker | `postmaster.c:LaunchMissingBackgroundProcesses`、`launch_backend.c:child_process_kinds` |
| 谁不是 postmaster 直接 fork | autovacuum worker（launcher 申请）、并行 worker 与逻辑复制 worker（动态注册）、wal sender（先以 backend 身份起） | `postmaster.c:process_pm_pmsignal`、`bgworker.c:RegisterDynamicBackgroundWorker`、`backend_startup.c:ProcessStartupPacket` |
| 进程类型怎么分派 | `child_process_kinds[]` 把 `BackendType` 映射到入口函数 | `child_process_kinds` |
| fork 的骨架 | `StartChildProcess()` → `postmaster_child_launch()` → `fork_process()` → `main_fn` | `postmaster.c:StartChildProcess`、`launch_backend.c:postmaster_child_launch`、`fork_process.c:fork_process` |
| fork 时的信号处理 | 全程阻塞，子进程装好 handler 再放开；SIGQUIT 单独摘出 | `fork_process`、`miscinit.c:InitPostmasterChild` |
| 辅助进程与普通 backend 的差别 | 有 PGPROC，不连数据库，不跑事务，绕开系统表 | `auxprocess.c:AuxiliaryProcessMainCommon` |
| 进程记账在哪 | `PMChild` + 按类型切开的 `pmchild_pools[]` | `pmchild.c:PMChildPool` |
| 孩子死了谁收 | `SIGCHLD` → `handle_pm_child_exit_signal()` → `process_pm_child_exit()` → `waitpid` 循环 → `CleanupBackend()` | `postmaster.c:handle_pm_child_exit_signal`、`postmaster.c:process_pm_child_exit` |
| 停机顺序 | SIGTERM 业务 → SIGINT 停机检查点 → 等归档 → SIGUSR2 io worker → SIGUSR2 checkpointer | `postmaster.c:PostmasterStateMachine` |
| 停不下来怎么办 | 5 秒后 SIGKILL（或 `send_abort_for_kill` 时 SIGABRT） | `postmaster.c:SIGKILL_CHILDREN_AFTER_SECS`、`postmaster.c:ServerLoop` |
| 扩展怎么加常驻进程 | `RegisterBackgroundWorker()`（静态，须 `shared_preload_libraries`）或 `RegisterDynamicBackgroundWorker()`（运行时） | `bgworker.c:RegisterBackgroundWorker`、`RegisterDynamicBackgroundWorker` |
| worker 怎么连数据库 | `BackgroundWorkerInitializeConnection()`，且注册时必须带 `BGWORKER_BACKEND_DATABASE_CONNECTION` | `bgworker.c:BackgroundWorkerInitializeConnection` |
| 额度怎么算 | `max_worker_processes` 管槽位总数，`max_parallel_workers` 管同时在跑的并行 worker 数 | `guc_tables.c:ConfigureNamesInt`、`RegisterDynamicBackgroundWorker` |

## 21 同系列前后文

- 上一篇：[进程架构与生命周期](../../L01-main/learning-path/02-process-architecture.md)
  —— postmaster 拉起的每一个后台进程各干什么、谁看管它们。
- 下一篇：[存储抽象层 SMGR](../../L03-storage/learning-path/04-storage-abstraction.md)
  —— 进程看管讲完，数据落到哪一层文件上、由谁来 open 它。
- 同阶段：[Background Writer 全解](../BgWriter.md) —— 本章 8 表里
  bgwriter 那一行的展开。
- 同阶段：[WAL Writer 全解](../WalWriter.md) —— walwriter 的刷盘节奏与
  `wal_writer_delay` 的取舍。
- 同阶段：[checkpoint 机制浅析](../checkpoint机制浅析.md) ——
  checkpointer 与 stop/shutdown 两类检查点的区别。
- 延伸：[Background Worker 全解](../postgresql-background-worker/index.md)
  —— `BackgroundWorker` 子系统的完整展开：flags、启动时机、
  逻辑复制四类 worker 的协同。
- 延伸：[崩溃恢复](../../L09-xlog/learning-path/11-crash-recovery.md)
  —— 子进程崩溃后 postmaster 怎么进入恢复循环。
- 延伸：[逻辑复制](../../L14-replication-logical/learning-path/13-logical-replication.md)
  —— apply worker / tablesync worker 的业务侧细节。
- 延伸：[扩展机制](../../L17-extensions/learning-path/21-extension-mechanism.md)
  —— `_PG_init()` 与 `shared_preload_libraries` 的关系。

## 22 参考资料

- PostgreSQL 官方文档：
  [Chapter 9. Background Processes](https://www.postgresql.org/docs/18/runtime-config-resource.html)、
  [Chapter 28. Logical Replication](https://www.postgresql.org/docs/18/logical-replication-architecture.html)、
  [Chapter 50. Server Configuration](https://www.postgresql.org/docs/18/runtime-config.html)
- 源码树：REL_18_7（`/work/ai/cwork/postgres-rel18_7`），
  重点目录 `src/backend/postmaster/`、`src/backend/replication/`、
  `src/include/postmaster/`。
- 官方文档里的 background processes 章节是**行为契约**，
  只讲有哪些进程、干什么；「谁 fork 了谁」「信号怎么走」「槽位怎么算」
  这些只能回到 `postmaster.c` 与 `launch_backend.c` 里看。
