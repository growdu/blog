---
description: "订阅端进程模型源码拆解:postmaster 拉起 launcher 与 apply worker 的两条路径,apply worker 与普通 backend 在入口循环、认证、协议方向、信号、错误模型、PGPROC 标识上的逐项差异,以及进程预算池与重启语义。按 REL_18_7 逐处锚定。"
tldr: "backend 是连接触发的 fork;apply worker 是 launcher 注册的 bgworker fork(源码自注 matches BackendStartup)。身份位一真一假,预算两池,重启策略分属两侧。"
difficulty: 3
---

# Apply Worker：进程模型三坐标

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。订阅端进程模型:backend 与 apply worker 的两条出生路径、逐项差异、与 postmaster 的三层关系,结合 PostgreSQL 18.7(REL_18_7)源码 | 2026-12-11 |
| growdu | 2026-12-24 复查重写至深稿基准：补 launcher 配额与回收、worker 起停/退出的源码走读,新增四张图与一条变更的走时,全部锚点按 REL_18_7 重核,并修正订阅端 application_name 一处散文失真 | 2026-12-24 |

> 本文是「订阅端与并发 apply」分块的地基层——先把进程模型钉死,再谈其上的行为差异。相关前文:
>
> - [Worker 模型](./postgresql-logical-replication-worker-model/index.html)——leader / tablesync / parallel 三种 worker 的**分工**;本文讲它们作为**进程**是什么
> - [apply worker 执行自治事务要适配哪五处](./postgresql-apply-worker-autonomous-transaction/index.html)——建立在本文错误模型差异之上
> - [同一条 DML,订阅端 apply 和客户端执行差在哪](./postgresql-apply-vs-client-dml/index.html)——两个进程里同一条 DML 的行为对照

## 1. 先钉问题：三件人事，各归谁管

一个启用中的订阅常驻一个 apply worker;初次同步按表起 tablesync worker;流式大事务到了再按需拉 parallel apply worker。这些进程的机制问题收拢起来只有三件人事:出生——fork 由谁执行、什么时候执行;配额——占谁的池、满了谁拒;身后事——退出后谁清理、要不要重拉、隔多久。

先纠正一处常见误判:订阅端实例里没有一个「接受客户端连接的 backend」,但 apply worker 又确实开着事务、改着表。它不是 backend,也不是 postmaster 的功能模块——它是一个被登记出来的后台进程,而登记它的是另一个进程(launcher)。postmaster 只在最后一步动手 fork。

本文按 REL_18_7(本地树 `/work/ai/cwork/postgres-rel18_7`)逐处锚定。读完拿到:两条出生路径的逐行走读、一条变更从 walsender 到落库的走时、一张逐项差异表、worker 起停的完整决策链,以及末尾一张排查速查表。

## 2. 全景：订阅端只有一台进程管理器

订阅端实例里 `pg_stat_activity` 大致长这样:

```sql
SELECT pid, backend_type, application_name FROM pg_stat_activity;
--     pid  | backend_type                   | application_name
--  --------+--------------------------------+------------------
--   12345  | postmaster                     |
--   12346  | logical replication launcher   |
--   12347  | logical replication worker     |
```

注意 `application_name` 一栏是空的。后台进程不设这个 GUC,进程状态数组初始化时直接置空串(`src/backend/utils/activity/backend_status.c:pgstat_bestart_initial` 与 `pgstat_bestart_final`:st_appname 先置 `\0`,最后只按当前 GUC 值回填)。

「application_name 是订阅名」要在发布端看。apply worker 连过去时把订阅名作为 `fallback_application_name` 传进连接串(`libpqwalreceiver.c:libpqrcv_connect`),发布端的 `pg_stat_replication` 里才看得到它。

```mermaid
flowchart TB
  PM["postmaster<br/>只管 fork 与善后"]
  L["logical replication launcher<br/>静态登记 · 崩溃 5 秒重拉"]
  AW["apply worker<br/>每启用订阅 1 个"]
  TW["tablesync worker<br/>初次同步每表 1 个"]
  PAW["parallel apply worker<br/>流式大事务按需"]
  WS["walsender(发布端)<br/>backend 握手后特化"]

  PM -->|"静态登记"| L
  L -->|"动态登记 logicalrep_worker_launch"| AW
  L -.->|"max_sync_workers_per_subscription=2"| TW
  AW -.->|"每订阅 2 个上限"| PAW
  AW -->|"复制协议 CopyData"| WS
```

家族图上的每个名字,在内核里都是 `BackendType` 枚举的一个值(`src/include/miscadmin.h:BackendType`):

```c
/* src/include/miscadmin.h:337-348 */
typedef enum BackendType
{
	B_INVALID = 0,

	/* Backends and other backend-like processes */
	B_BACKEND,
	B_DEAD_END_BACKEND,
	B_AUTOVAC_LAUNCHER,
	B_AUTOVAC_WORKER,
	B_BG_WORKER,
	B_WAL_SENDER,
	B_SLOTSYNC_WORKER,
```

订阅端的 worker 全家落在 `B_BG_WORKER`(`miscadmin.h:B_BG_WORKER`)这一支。三种 worker 共用这一枚举,靠共享内存 worker 数组里的 type 字段区分(`worker_internal.h:isParallelApplyWorker` 的 `isParallelApplyWorker` / `isTablesyncWorker` 宏)。

进程内部的自我判断是三个内联函数(`worker_internal.h:am_leader_apply_worker`):`am_tablesync_worker()`、`am_leader_apply_worker()`、`am_parallel_apply_worker()`。

## 3. 参照系：backend 是「连接进来」的

普通 backend 的一生从 postmaster 的 `accept` 开始(`src/backend/postmaster/postmaster.c:BackendStartup`):

```c
/* src/backend/postmaster/postmaster.c:3530-3553 */
static int
BackendStartup(ClientSocket *client_sock)
{
	PMChild    *bn = NULL;
	pid_t		pid;
	BackendStartupData startup_data;
	CAC_state	cac;

	/*
	 * Capture time that Postmaster got a socket from accept (for logging
	 * connection establishment and setup total duration).
	 */
	startup_data.socket_created = GetCurrentTimestamp();

	/*
	 * Allocate and assign the child slot.  Note we must do this before
	 * forking, so that we can handle failures (out of memory or child-process
	 * slots) cleanly.
	 */
	cac = canAcceptConnections(B_BACKEND);
	if (cac == CAC_OK)
	{
		/* Can change later to B_WAL_SENDER */
		bn = AssignPostmasterChildSlot(B_BACKEND);
```

逐行读:查连接许可(`canAcceptConnections(B_BACKEND)`,`BackendStartup()`)→ 分子进程槽位(`postmaster.c:BackendStartup`)→ fork(`postmaster_child_launch`)。

两个细节都埋在后半段:槽位分不出去时走 CAC_TOOMANY,`AllocDeadEndChild`(`postmaster.c:BackendStartup`)起一个「死胡同」进程把客户端礼貌地顶回去——连接池满不等于连接失败。

fork 之后的三步:读启动包里的用户名、库名、`replication` 参数;鉴权后调 `InitPostgres`(库名由客户端指定,`src/backend/tcop/postgres.c:PostgresMain`);进 `PostgresMain` 无限循环伺服 SQL 协议。

启动包里带 `replication=1` 的连接会特化成 walsender——`postmaster.c:BackendStartup` 的注释「Can change later to B_WAL_SENDER」就是预告。walsender 与 backend 在内核眼里同属「外部发起的连接」（`miscadmin.h:IsExternalConnectionBackend` 宏）。

```mermaid
flowchart LR
  subgraph BJ["backend:连接驱动"]
    C1["客户端连接"] --> C2["BackendStartup<br/>canAcceptConnections"] --> C3["fork"] --> C4["认证 + InitPostgres"] --> C5["PostgresMain<br/>SQL 协议"]
  end
  subgraph WK["apply worker:登记驱动"]
    W1["launcher 扫 pg_subscription"] --> W2["logicalrep_worker_launch<br/>占 slot + 填登记表"] --> W3["postmaster fork<br/>StartBackgroundWorker"] --> W4["免认证连库<br/>InitializeConnectionByOid"] --> W5["LogicalRepApplyLoop<br/>复制协议"]
  end
```

## 4. apply worker 是「被登记出来」的：三道闸

apply worker 不走 §3 那条连接路径。它出生要过三道闸:子系统预算、实例预算、一张登记表。

### 4.1 第一道闸：子系统预算

三个配额 GUC 在 launcher.c 顶部(`src/backend/replication/logical/launcher.c:DEFAULT_NAPTIME_PER_CYCLE`):

```c
/* src/backend/replication/logical/launcher.c:46-52 */
/* max sleep time between cycles (3min) */
#define DEFAULT_NAPTIME_PER_CYCLE 180000L

/* GUC variables */
int			max_logical_replication_workers = 4;
int			max_sync_workers_per_subscription = 2;
int			max_parallel_apply_workers_per_subscription = 2;
```

launcher 收到「给订阅 X 开 worker」的请求后(`logicalrep_worker_launch`,`logicalrep_worker_launch()`),先在共享内存的 worker 数组里找空槽(`launcher.c:logicalrep_worker_launch` 加锁后扫一遍):

```c
/* src/backend/replication/logical/launcher.c:350-364 */
	LWLockAcquire(LogicalRepWorkerLock, LW_EXCLUSIVE);

retry:
	/* Find unused worker slot. */
	for (i = 0; i < max_logical_replication_workers; i++)
	{
		LogicalRepWorker *w = &LogicalRepCtx->workers[i];

		if (!w->in_use)
		{
			worker = w;
			slot = i;
			break;
		}
	}
```

找遍数组没有空槽时,launcher 先做一轮回收而不是直接放弃:登记后超过 `wal_receiver_timeout` 还没 attach 完成的槽位就清掉重来（`launcher.c:logicalrep_worker_launch` 的取消逻辑，日志字样「took too long to start; canceled」)。

之后是两个按 worker 类型分的限额:tablesync 不得超过每订阅的 `max_sync_workers_per_subscription`（`launcher.c:logicalrep_worker_launch`）；parallel apply 不得超过 `max_parallel_apply_workers_per_subscription`。

都不挡,才轮到「数组真满了」的最终报错(`launcher.c:logicalrep_worker_launch`):

```c
/* src/backend/replication/logical/launcher.c:428-440 */
	/*
	 * However if there are no more free worker slots, inform user about it
	 * before exiting.
	 */
	if (worker == NULL)
	{
		LWLockRelease(LogicalRepWorkerLock);
		ereport(WARNING,
				(errcode(ERRCODE_CONFIGURATION_LIMIT_EXCEEDED),
				 errmsg("out of logical replication worker slots"),
				 errhint("You might need to increase \"%s\".", "max_logical_replication_workers")));
		return false;
	}
```

### 4.2 第二道闸：实例预算

占好子系统槽位后,launcher 把填好的登记表交给 postmaster 的注册函数 `RegisterDynamicBackgroundWorker`(`src/backend/postmaster/bgworker.c:RegisterDynamicBackgroundWorker`)。这一步扣的是另一本账:`max_worker_processes`。

注册失败时 launcher 收回刚占的子系统槽位,并给出**第二条**报错(`launcher.c:logicalrep_worker_launch`):

```c
/* src/backend/replication/logical/launcher.c:513-526 */
	if (!RegisterDynamicBackgroundWorker(&bgw, &bgw_handle))
	{
		/* Failed to start worker, so clean up the worker slot. */
		LWLockAcquire(LogicalRepWorkerLock, LW_EXCLUSIVE);
		Assert(generation == worker->generation);
		logicalrep_worker_cleanup(worker);
		LWLockRelease(LogicalRepWorkerLock);

		ereport(WARNING,
				(errcode(ERRCODE_CONFIGURATION_LIMIT_EXCEEDED),
				 errmsg("out of background worker slots"),
				 errhint("You might need to increase \"%s\".", "max_worker_processes")));
		return false;
	}
```

两条报错字样对应两本账:「out of logical replication worker slots」调大 `max_logical_replication_workers`,「out of background worker slots」调大 `max_worker_processes`。排查时先看是哪一句,别一上来就调错参数。

### 4.3 一张登记表，三个入口

登记表本身是同一个 `BackgroundWorker` 结构,三种 worker 换三个入口函数与三份名字(`launcher.c:logicalrep_worker_launch`):

```c
/* src/backend/replication/logical/launcher.c:468-502 */
	/* Register the new dynamic worker. */
	memset(&bgw, 0, sizeof(bgw));
	bgw.bgw_flags = BGWORKER_SHMEM_ACCESS |
		BGWORKER_BACKEND_DATABASE_CONNECTION;
	bgw.bgw_start_time = BgWorkerStart_RecoveryFinished;
	snprintf(bgw.bgw_library_name, MAXPGPATH, "postgres");

	switch (worker->type)
	{
		case WORKERTYPE_APPLY:
			snprintf(bgw.bgw_function_name, BGW_MAXLEN, "ApplyWorkerMain");
			snprintf(bgw.bgw_name, BGW_MAXLEN,
					 "logical replication apply worker for subscription %u",
					 subid);
			snprintf(bgw.bgw_type, BGW_MAXLEN, "logical replication apply worker");
			break;

		case WORKERTYPE_PARALLEL_APPLY:
			snprintf(bgw.bgw_function_name, BGW_MAXLEN, "ParallelApplyWorkerMain");
			snprintf(bgw.bgw_name, BGW_MAXLEN,
					 "logical replication parallel apply worker for subscription %u",
					 subid);
			snprintf(bgw.bgw_type, BGW_MAXLEN, "logical replication parallel worker");

			memcpy(bgw.bgw_extra, &subworker_dsm, sizeof(dsm_handle));
			break;

		case WORKERTYPE_TABLESYNC:
			snprintf(bgw.bgw_function_name, BGW_MAXLEN, "TablesyncWorkerMain");
			snprintf(bgw.bgw_name, BGW_MAXLEN,
					 "logical replication tablesync worker for subscription %u sync %u",
					 subid,
					 relid);
			snprintf(bgw.bgw_type, BGW_MAXLEN, "logical replication tablesync worker");
			break;
```

(登记表最后还处理 `WORKERTYPE_UNKNOWN` 直接 elog 报错,`launcher.c:logicalrep_worker_launch`;三种类型之外没有第四种 worker。)

四个字段要念清楚:`bgw_flags` 的第二个位 `BGWORKER_BACKEND_DATABASE_CONNECTION` 是「要连库」的申请;`bgw_name` 里那串「for subscription %u」就是日志进程名的出处。

parallel apply 分支把 dsm 句柄塞进 `bgw_extra`(`logicalrep_worker_launch()`),孩子出生后靠它找到共享内存;`bgw_restart_time = BGW_NEVER_RESTART`(`launcher.c:logicalrep_worker_launch`)禁止 postmaster 自动重拉。

注册成功后 launcher 还等孩子 attach 完才返回(`WaitForReplicationWorkerAttach`,`launcher.c:WaitForReplicationWorkerAttach`)。

三个入口函数在源码里长这样。apply 的最短(launcher 注册表里的 `ApplyWorkerMain`,`src/backend/replication/logical/worker.c:ApplyWorkerMain`):

```c
/* src/backend/replication/logical/worker.c:4850-4863 */
/* Logical Replication Apply worker entry point */
void
ApplyWorkerMain(Datum main_arg)
{
	int			worker_slot = DatumGetInt32(main_arg);

	InitializingApplyWorker = true;

	SetupApplyOrSyncWorker(worker_slot);

	InitializingApplyWorker = false;

	run_apply_worker();
```

tablesync 只差最后一步——干完活不是回到循环,而是收尾退出(`TablesyncWorkerMain`,`src/backend/replication/logical/tablesync.c:TablesyncWorkerMain`):

```c
/* src/backend/replication/logical/tablesync.c:1747-1757 */
void
TablesyncWorkerMain(Datum main_arg)
{
	int			worker_slot = DatumGetInt32(main_arg);

	SetupApplyOrSyncWorker(worker_slot);

	run_tablesync_worker();

	finish_sync_worker();
}
```

parallel apply 的入口则是独立一套:不调 `SetupApplyOrSyncWorker`,自己装信号,而且多装一个 SIGUSR2(`src/backend/replication/logical/applyparallelworker.c:ParallelApplyWorkerMain`):

```c
/* src/backend/replication/logical/applyparallelworker.c:881-892 */
/*
 * Setup signal handling.
 *
 * Note: We intentionally used SIGUSR2 to trigger a graceful shutdown
 * initiated by the leader apply worker. This helps to differentiate it
 * from the case where we abort the current transaction and exit on
 * receiving SIGTERM.
 */
pqsignal(SIGHUP, SignalHandlerForConfigReload);
pqsignal(SIGTERM, die);
pqsignal(SIGUSR2, SignalHandlerForShutdownRequest);
BackgroundWorkerUnblockSignals();
```

SIGUSR2 是 leader 的「优雅停」通道,SIGTERM 才是「弃事务退场」——注释把两种停法的区分写得很直白。

拉 PAW 的是 leader 自己:先看池子里有没有闲置的(`pa_launch_parallel_worker`,`applyparallelworker.c:pa_launch_parallel_worker`)。

没有才走同一个 `logicalrep_worker_launch`,只是类型换 `WORKERTYPE_PARALLEL_APPLY` 并带上 dsm 句柄(`applyparallelworker.c:pa_launch_parallel_worker`)。

### 4.4 launcher 自己：静态登记

launcher 不是「postmaster 的模块」,它是 postmaster 按静态登记拉起的第一个常驻后台进程。函数头还有一道闸:二进制升级期间、或配额配成 0 时,launcher 干脆不注册(`ApplyLauncherRegister()`)。登记表本体(`launcher.c:ApplyLauncherRegister`):

```c
/* src/backend/replication/logical/launcher.c:942-957 */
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
}
```

静态登记发生在 postmaster 启动路径上、`shared_preload_libraries` 之前(`src/backend/postmaster/postmaster.c:PostmasterMain`,注释原话「before any modules had a chance to take the background worker slots」)。

对比两条登记线的重启字段:launcher 自己 `bgw_restart_time = 5`(`launcher.c:ApplyLauncherRegister`,崩了 5 秒重拉),worker 是 NEVER_RESTART(`logicalrep_worker_launch`)——launcher 崩了按固定间隔重拉即可,worker 必须按订阅状态有意识地重拉,这是 §8 的主线。

## 5. fork 之后：同一套机制，另一条接线

postmaster 处理登记表走的是 `StartBackgroundWorker`(`src/backend/postmaster/postmaster.c:StartBackgroundWorker`),源码注释自认同构:「NB -- this code very roughly matches BackendStartup」。

fork 后孩子从 `BackgroundWorkerMain` 进来,按登记表里的函数名找入口(`LookupBackgroundWorkerFunction`)。但有一个关键差别——连哪个库此刻还不知道(`src/backend/postmaster/bgworker.c:BackgroundWorkerMain`):

```c
/* src/backend/postmaster/bgworker.c:833-839 */
	/*
	 * Note that in normal processes, we would call InitPostgres here.  For a
	 * worker, however, we don't know what database to connect to, yet; so we
	 * need to wait until the user code does it via
	 * BackgroundWorkerInitializeConnection().
	 */
```

剩下的路由 apply worker 自己走完。REL_18_7 把 leader apply 与 tablesync 的公共初始化收成了一个函数(`SetupApplyOrSyncWorker`,`src/backend/replication/logical/worker.c:SetupApplyOrSyncWorker`):

```c
/* src/backend/replication/logical/worker.c:4813-4839 */
/* Common function to setup the leader apply or tablesync worker. */
void
SetupApplyOrSyncWorker(int worker_slot)
{
	/* Attach to slot */
	logicalrep_worker_attach(worker_slot);

	Assert(am_tablesync_worker() || am_leader_apply_worker());

	/* Setup signal handling */
	pqsignal(SIGHUP, SignalHandlerForConfigReload);
	pqsignal(SIGTERM, die);
	BackgroundWorkerUnblockSignals();

	/*
	 * We don't currently need any ResourceOwner in a walreceiver process, but
	 * if we did, we could call CreateAuxProcessResourceOwner here.
	 */

	/* Initialise stats to a sanish value */
	MyLogicalRepWorker->last_send_time = MyLogicalRepWorker->last_recv_time =
		MyLogicalRepWorker->reply_time = GetCurrentTimestamp();

	/* Load the libpq-specific functions */
	load_file("libpqwalreceiver", false);

	InitializeLogRepWorker();
```

(函数尾部还剩一个 syscache 回调,订阅关系状态一变就失效本地缓存,`worker.c`。)

第一件事是 attach:拿注册时传进来的槽位号,把自己的 PGPROC 填进共享内存 worker 数组(`logicalrep_worker_attach`,`launcher.c:logicalrep_worker_attach`,744 处登记退出回调)。

对照 backend,接下来这个函数里没有的东西一样不少:`BackgroundWorkerInitializeConnectionByOid` 直呼 `InitPostgres`,不经过网络鉴权(`InitializeLogRepWorker`,`worker.c`):

```c
/* src/backend/replication/logical/worker.c:4696-4713 */
void
InitializeLogRepWorker(void)
{
	MemoryContext oldctx;

	/* Run as replica session replication role. */
	SetConfigOption("session_replication_role", "replica",
					PGC_SUSET, PGC_S_OVERRIDE);

	/* Connect to our database. */
	BackgroundWorkerInitializeConnectionByOid(MyLogicalRepWorker->dbid,
											  MyLogicalRepWorker->userid,
											  0);

	/*
	 * Set always-secure search path, so malicious users can't redirect user
	 * code (e.g. pg_index.indexprs).
	 */
```

`session_replication_role = replica` 与 always-secure search_path(`worker.c` / 4710-4712)是这台进程的底色。

再往后是身份交接:锁住订阅对象防并发删除、读出订阅元数据(`worker.c` 的 `LockSharedObject` 与 `GetSubscription`);订阅在启动间隙被删直接退场(`worker.c`);被禁用也退场(`apply_worker_exit`)。

通过后记一条 LOG「has started」(`worker.c`),顺手把 `synchronous_commit` 按订阅设置覆写(`worker.c`)。

至此,worker 与 backend 的三个不同已经落定:数据库与用户来自订阅元数据而非启动包;没有 client socket——它的「客户端角色」反过来,通过 libpqwalreceiver 去连发布端。

主循环不是 `PostgresMain`,而是 `run_apply_worker`(`worker.c`)里接线、`start_apply`(`worker.c`)里跑的复制协议循环。

## 6. 一条变更的走时：从 walsender 到本地落库

发布端 walsender 的主循环是 `WalSndLoop`(`src/backend/replication/walsender.c:WalSndLoop`),逻辑解码在 `XLogSendLogical` 里逐条喂给解码器与输出插件(`walsender.c:XLogSendLogical` 的 `LogicalDecodingProcessRecord`),编码成复制协议消息。

订阅端这边,`LogicalRepApplyLoop`(`worker.c`)从 socket 收包:

```c
/* src/backend/replication/logical/worker.c:3701-3722 */
					c = pq_getmsgbyte(&s);

					if (c == 'w')
					{
						XLogRecPtr	start_lsn;
						XLogRecPtr	end_lsn;
						TimestampTz send_time;

						start_lsn = pq_getmsgint64(&s);
						end_lsn = pq_getmsgint64(&s);
						send_time = pq_getmsgint64(&s);

						if (last_received < start_lsn)
							last_received = start_lsn;

						if (last_received < end_lsn)
							last_received = end_lsn;

						UpdateWorkerStats(last_received, send_time, false);

						apply_dispatch(&s);
					}
```

`'w'` 是 WAL 数据消息:三个 int64 是 start_lsn、end_lsn、发送时间,推进 `last_received` 之后整包交给分发器。

`apply_dispatch`(`worker.c`)按消息类型派发到 `apply_handle_begin` / `apply_handle_insert` / `apply_handle_commit` 等,本地执行单元就是普通的表访问。

worker 里跑的 DML 与客户端执行差在哪,是下一篇的事。

回程是反馈:worker 把收到的 LSN 打包发回去(`send_feedback`,`worker.c`,底层 `walrcv_send` 在 `worker.c`),发布端收到才敢推进 slot 的 `confirmed_flush_lsn`。

```mermaid
sequenceDiagram
  participant WS as 发布端 walsender
  participant AW as 订阅端 apply worker
  participant DB as 订阅端本地库

  WS->>AW: CopyData 'w' BEGIN(start_lsn/end_lsn)
  AW->>AW: walrcv_receive → apply_dispatch
  AW->>DB: apply_handle_begin → BEGIN(session_replication_role=replica)
  WS->>AW: CopyData 'w' INSERT
  AW->>AW: apply_dispatch → apply_handle_insert
  AW->>DB: 改堆表 + 维护本地索引
  WS->>AW: CopyData 'w' COMMIT(commit_lsn)
  AW->>DB: apply_handle_commit → COMMIT
  AW->>WS: send_feedback(walrcv_send 回执 flush_lsn)
```

这条时序里没有任何 SQL 协议报文:worker 与本地库之间是进程内函数调用,worker 与发布端之间是复制协议。全文里 worker 唯一的「网络会话」就是对发布端这一条,方向是它做客户端。

## 7. 逐项差异：同一把 PGPROC，身份位不同

先把共享部分说清:apply worker 有自己的 PGPROC——出现在 `pg_stat_activity`、占 `max_worker_processes` 槽位、参与快照与锁。「worker 不是进程」是错误说法。差异全部在身份标记与一生怎么过:

| 维度 | backend | apply worker | 源码落点 |
| --- | --- | --- | --- |
| 出生 | 连接触发 fork | launcher 登记 → postmaster fork | `postmaster.c:BackendStartup` / `launcher.c:logicalrep_worker_launch` |
| 类型标记 | `B_BACKEND`(可特化 `B_WAL_SENDER`) | `B_BG_WORKER` | `miscadmin.h:B_BACKEND` / `miscadmin.h:B_BG_WORKER` |
| PGPROC 身份位 | `isRegularBackend = true` | `= false` | `proc.c` |
| 客户端 | 有(协议对端) | 无;反向作 libpq 客户端 | `worker.c` |
| 认证 | 启动包 + 完整鉴权 | 免认证,ByOid 直连 | `postgres.c:PostgresMain` / `worker.c` |
| 主循环 | `PostgresMain` | `LogicalRepApplyLoop` | `worker.c` |
| 信号 | SIGINT 取消查询 | SIGINT 不装;SIGTERM=die;PAW 多 SIGUSR2 | `worker.c` / `applyparallelworker.c:ParallelApplyWorkerMain` |
| 错误模型 | ERROR 断事务,会话继续 | `PG_RE_THROW` → `proc_exit(1)` | `bgworker.c:BackgroundWorkerMain` |
| 连接配额 | 计入连接数 | 不计入 | `procarray.c:CountDBConnections` |
| 崩了之后 | 断开即消失,客户端重连 | postmaster 不重启,launcher 重拉 | `postmaster.c:maybe_start_bgworkers` / `launcher.c:ApplyLauncherMain` |

身份位是这张差异表的主线。赋值只有一行(`src/backend/storage/lmgr/proc.c:InitProcess`):

```c
/* src/backend/storage/lmgr/proc.c:481-485 */
	MyProc->databaseId = InvalidOid;
	MyProc->roleId = InvalidOid;
	MyProc->tempNamespaceId = InvalidOid;
	MyProc->isRegularBackend = AmRegularBackendProcess();
	MyProc->delayChkptFlags = 0;
```

`AmRegularBackendProcess()` 就是 `MyBackendType == B_BACKEND`(`src/include/miscadmin.h:AmRegularBackendProcess`),字段本体在 PGPROC 上(`src/include/storage/proc.h:isRegularBackend`)。

这个位不是摆设:连接数统计只数「真 backend」(`src/backend/storage/ipc/procarray.c:CountDBConnections`):

```c
/* src/backend/storage/ipc/procarray.c:3641-3653 */
	for (index = 0; index < arrayP->numProcs; index++)
	{
		int			pgprocno = arrayP->pgprocnos[index];
		PGPROC	   *proc = &allProcs[pgprocno];

		if (proc->pid == 0)
			continue;			/* do not count prepared xacts */
		if (!proc->isRegularBackend)
			continue;			/* count only regular backend processes */
		if (!OidIsValid(databaseid) ||
			proc->databaseId == databaseid)
			count++;
	}
```

`CountDBConnections`(`procarray.c:CountDBConnections`)与按角色的统计(`procarray.c:CountUserBackends`)都跳过非 regular 进程——apply worker 一百个也不占 `MaxConnections`,这是「预算两池互不挪用」在内核侧的落实。

同一个位还把 prepared 2PC 事务(`src/backend/access/transam/twophase.c:MarkAsPreparingGuts`)与辅助进程(`src/backend/storage/lmgr/proc.c:InitAuxiliaryProcess`,`InitAuxiliaryProcess`)也钉成 false。

发布端的对偶照旧成立:walsender 与 backend 同属外部连接(`miscadmin.h:IsExternalConnectionBackend`),区别只在启动包后的分支(`postgres.c:PostgresMain` 的 `am_walsender` 判断连 `session_preload_libraries` 都要跳过)。

订阅端的「非典型进程」是 worker 家族(登记而来),发布端的是 backend 特化(连接后才走上复制协议分支),两个方向。

## 8. 起停与身后事：三段决策链，两个信号

```mermaid
flowchart TB
  IDLE["slot 空闲<br/>in_use=false"]
  REG["launcher 占槽 + 提交登记表<br/>RegisterDynamicBackgroundWorker"]
  FORK["postmaster fork → attach<br/>proc=MyProc(launcher.c:717)"]
  RUN["运行<br/>apply / tablesync / PAW"]
  EXIT["退出<br/>proc_exit(0/1)"]
  CLEAN["onexit 清理<br/>断连 + detach + 清槽"]
  RE["launcher 重扫<br/>ApplyLauncherWakeup"]

  IDLE -->|"三道闸全过"| REG --> FORK --> RUN
  REG -->|"bgworker 池满"| IDLE
  RUN -->|"SIGTERM/SIGUSR2 或报错"| EXIT --> CLEAN --> RE
  RE -.->|"限流 wal_retrieve_retry_interval"| IDLE
```

### 8.1 起：launcher 主循环，带限流

launcher 主循环（`ApplyLauncherMain`）周期扫 `pg_subscription`:启用的订阅没有活 worker 就注册一个。但重拉有节奏——每个订阅的 apply worker 一个扫描周期只允许启动一次,间隔取 `wal_retrieve_retry_interval`（`launcher.c:ApplyLauncherMain`，防止报错型崩溃被极速循环重拉）。

### 8.2 停：两个信号，两种语义

显式停 worker 走 `launcher.c:logicalrep_worker_stop`：对 apply/tablesync 发 SIGTERM。停 PAW 则是 `logicalrep_pa_worker_stop`，发 SIGUSR2——与 §4.3 信号装的顺序对上。

无论哪种,`logicalrep_worker_stop_internal`(`logicalrep_worker_stop_internal()`)都要先等孩子把 proc 挂上(启动中的 worker 会先等它完成 attach),再 `kill`(`launcher.c:logicalrep_worker_stop_internal`),然后等它死。

### 8.3 死：错误模型的终点是退出

apply 主循环整个包在 `start_apply` 里(`worker.c`):

```c
/* src/backend/replication/logical/worker.c:4543-4576 */
void
start_apply(XLogRecPtr origin_startpos)
{
	PG_TRY();
	{
		LogicalRepApplyLoop(origin_startpos);
	}
	PG_CATCH();
	{
		/*
		 * Reset the origin state to prevent the advancement of origin
		 * progress if we fail to apply. Otherwise, this will result in
		 * transaction loss as that transaction won't be sent again by the
		 * server.
		 */
		replorigin_reset(0, (Datum) 0);

		if (MySubscription->disableonerr)
			DisableSubscriptionAndExit();
		else
		{
			/*
			 * Report the worker failed while applying changes. Abort the
			 * current transaction so that the stats message is sent in an
			 * idle state.
			 */
			AbortOutOfAnyTransaction();
			pgstat_report_subscription_error(MySubscription->oid, !am_tablesync_worker());

			PG_RE_THROW();
		}
	}
	PG_END_TRY();
}
```

ERROR 到这里不是「回到会话继续」:先按 `disableonerr` 决定要不要顺手禁用订阅,否则上抛交给 bgworker 的错误恢复,终点是 `proc_exit(1)`(`bgworker.c:BackgroundWorkerMain` 的 sigsetjmp 块)。

进程死了,共享内存里的现场由退出回调收:`logicalrep_worker_onexit`(`launcher.c:logicalrep_worker_onexit`)按顺序做四件事——断开发布端连接、detach 并清 worker 槽位、删流式事务的 fileset、唤醒 launcher:

```c
/* src/backend/replication/logical/launcher.c:828-851 */
logicalrep_worker_onexit(int code, Datum arg)
{
	/* Disconnect gracefully from the remote side. */
	if (LogRepWorkerWalRcvConn)
		walrcv_disconnect(LogRepWorkerWalRcvConn);

	logicalrep_worker_detach();

	/* Cleanup fileset used for streaming transactions. */
	if (MyLogicalRepWorker->stream_fileset != NULL)
		FileSetDeleteAll(MyLogicalRepWorker->stream_fileset);

	/*
	 * Session level locks may be acquired outside of a transaction in
	 * parallel apply mode and will not be released when the worker
	 * terminates, so manually release all locks before the worker exits.
	 *
	 * The locks will be acquired once the worker is initialized.
	 */
	if (!InitializingApplyWorker)
		LockReleaseAll(DEFAULT_LOCKMETHOD, true);

	ApplyLauncherWakeup();
}
```

detach 内部(`logicalrep_worker_detach()`)还有一条易漏的线:leader 退场前会把它名下的 PAW 逐个 SIGTERM,再清自己的槽(`launcher.c:logicalrep_worker_detach`)。PAW 的寿命从属于 leader,这是「分工篇」锁机制的进程基础。

tablesync 的退场是唯一主动走完的优雅退出(`finish_sync_worker`,`tablesync.c:finish_sync_worker`):

```c
/* src/backend/replication/logical/tablesync.c:142-168 */
pg_noreturn static void
finish_sync_worker(void)
{
	/*
	 * Commit any outstanding transaction. This is the usual case, unless
	 * there was nothing to do for the table.
	 */
	if (IsTransactionState())
	{
		CommitTransactionCommand();
		pgstat_report_stat(true);
	}

	/* And flush all writes. */
	XLogFlush(GetXLogWriteRecPtr());

	StartTransactionCommand();
	ereport(LOG,
			(errmsg("logical replication table synchronization worker for subscription \"%s\", table \"%s\" has finished",
					MySubscription->name,
					get_rel_name(MyLogicalRepWorker->relid))));
	CommitTransactionCommand();

	/* Find the leader apply worker and signal it. */
	logicalrep_worker_wakeup(MyLogicalRepWorker->subid, InvalidOid);

	/* Stop gracefully */
```

提交、写日志、`proc_exit(0)`,退出前先叫醒 leader(引文里的 wakeup 调用)。移交的握手在更早一步:tablesync 把自己置为 SYNCWAIT 等 leader 放行(`tablesync.c:LogicalRepSyncTableStart`),leader 侧翻成 CATCHUP 并对齐 LSN。

### 8.4 重拉：postmaster 交给 launcher 的信号

postmaster 这边,NEVER_RESTART 的孩子死了只有一件事可做——把登记痕迹擦掉,然后给登记人发信号(`src/backend/postmaster/postmaster.c:maybe_start_bgworkers`):

```c
/* src/backend/postmaster/postmaster.c:4272-4287 */
		if (rw->rw_crashed_at != 0)
		{
			if (rw->rw_worker.bgw_restart_time == BGW_NEVER_RESTART)
			{
				int			notify_pid;

				notify_pid = rw->rw_worker.bgw_notify_pid;

				ForgetBackgroundWorker(rw);

				/* Report worker is gone now. */
				if (notify_pid != 0)
					kill(notify_pid, SIGUSR1);

				continue;
			}
```

`bgw_notify_pid` 在登记时填的就是 launcher 的 pid(`launcher.c:logicalrep_worker_launch`)——postmaster 不读订阅,它只是把「你的孩子没了」送回给能读懂这句话的人。launcher 收到唤醒重扫订阅状态,下一次重拉再受 §8.1 的限流约束。

重启策略是业务态的(launcher),机械善后是进程态的(postmaster),分界就在这个 SIGUSR1。

## 9. 排查速查表

| 症状 | 第一查 | 源码落点 | 日志字样 |
| --- | --- | --- | --- |
| worker 起不来 | 子系统配额 `max_logical_replication_workers` | `launcher.c:logicalrep_worker_launch` | out of logical replication worker slots |
| 调大后仍起不来 | 实例配额 `max_worker_processes`(与并行查询共享) | 同上 | out of background worker slots |
| 起一半被取消 | worker 未按时 attach,超时取 `wal_receiver_timeout` | 同上 | took too long to start; canceled |
| 订阅完全没动静 | launcher 是否存活(`backend_type = logical replication launcher`) | `launcher.c:ApplyLauncherMain` | launcher 无进程,postmaster 会 5 秒重拉 |
| worker 反复重启 | launcher 限流间隔 `wal_retrieve_retry_interval` | 同上 | 重拉频率对不上,先看两份日志 |
| worker 消失后查现场 | onexit 四步清理的顺序 | `launcher.c:logicalrep_worker_onexit` | 日志只有退出码,无重拉(NEVER_RESTART) |
| 连不上发布端 | conninfo/密码/网络 | `worker.c` | could not connect to the publisher |
| two_phase 卡 PENDING | 所有 tablesync 是否 READY | `worker.c` | two_phase is PENDING |
| tablesync 不退 | 移交握手是否完成(SYNCWAIT→CATCHUP→SYNCDONE) | `tablesync.c:LogicalRepSyncTableStart` | has finished |
| 发布端看不到订阅名 | 订阅名在发布端 `pg_stat_replication` 的 application_name;tablesync 用 slot 名 | `libpqwalreceiver.c:libpqrcv_connect` / `LogicalRepSyncTableStart` | — |

## 10. 收束

apply worker 与 backend 共享同一个进程管理器、同一把 PGPROC、同一套 fork 机制;差异不在资源,在于 backend 的一生由一条连接定义,worker 的一生由一个订阅定义——前者的死亡语义是断开,后者是换人。

三件人事各归其主:fork 归 postmaster,配额归两本账,身后事归 onexit 与 launcher,而「要不要再来一个」永远由读得懂订阅状态的那一方决定。

下一篇顺着走时往下挖:[同一条 DML,订阅端 apply 和客户端执行差在哪](./postgresql-apply-vs-client-dml/index.html)——worker 里跑的写入与客户端会话的逐项对照。

worker 的错误模型推到极限(自治事务五处适配)在[apply worker 执行自治事务](./postgresql-apply-worker-autonomous-transaction/index.html);三种 worker 的分工总览在[Worker 模型](./postgresql-logical-replication-worker-model/index.html)。
