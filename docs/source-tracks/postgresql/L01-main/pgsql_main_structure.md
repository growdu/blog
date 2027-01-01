---
description: "pgsql主程序结构深挖：postgres 入口的 dispatch 分支、postmaster 的 PMState 状态机与进程家族、backend 从 fork 到 PostgresMain 的完整启动链，每个结论都落到 PG 18.7 源码行号。"
---
# pgsql架构

## 整体模式

pgsql采用C/S架构（客户端/服务端）模式。应用层通过INET或者Unix Socket利用既定的协议与数据库服务器进行通信。

pgsql把客户端称为前端，把服务端称为后端。前端通过调用**libpq**来与后端通信。
后端由多个进程组成，前端发送网络数据报文（查询请求）到后端，后端解析请求后回复相应的报文。

本文针对 PostgreSQL 18.x（源码 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）。PG 18 的 postmaster 已经重构成一个显式的状态机（PG 17 之前是散落的 `if` 分支），所以本文讲的是**这一版**的结构，不是老文章的印象。

## 入口：一个二进制，五种模式

`postgres` 这个可执行文件不是只干一件事。`src/backend/main/main.c:main` 的 `main()` 读完 `argv[1]` 后，用 `parse_dispatch_option()`（`src/backend/main/main.c:parse_dispatch_option`）解析出一个 `DispatchOption` 枚举，然后分派：

```c
// src/backend/main/main.c:201-229
	if (argc > 1 && argv[1][0] == '-' && argv[1][1] == '-')
		dispatch_option = parse_dispatch_option(&argv[1][2]);

	switch (dispatch_option)
	{
		case DISPATCH_CHECK:
			BootstrapModeMain(argc, argv, true);
			break;
		case DISPATCH_BOOT:
			BootstrapModeMain(argc, argv, false);
			break;
		case DISPATCH_FORKCHILD:
#ifdef EXEC_BACKEND
			SubPostmasterMain(argc, argv);
#else
			Assert(false);		/* should never happen */
#endif
			break;
		case DISPATCH_DESCRIBE_CONFIG:
			GucInfoMain();
			break;
		case DISPATCH_SINGLE:
			PostgresSingleUserMain(argc, argv,
								   strdup(get_user_name_or_exit(progname)));
			break;
		case DISPATCH_POSTMASTER:
			PostmasterMain(argc, argv);
			break;
	}
```

选项名到枚举的映射表在 `src/backend/main/main.c:DispatchOptionNames` 的 `DispatchOptionNames[]`：

| `argv[1]` | 枚举 | 入口 | 用途 |
| --- | --- | --- | --- |
| （无） | `DISPATCH_POSTMASTER` | `PostmasterMain()` | 正常模式，启服务 |
| `--boot` | `DISPATCH_BOOT` | `BootstrapModeMain(argc, argv, false)` | initdb 期间的 bootstrap |
| `--check` | `DISPATCH_CHECK` | `BootstrapModeMain(argc, argv, true)` | 只校验数据目录，不写入 |
| `--single` | `DISPATCH_SINGLE` | `PostgresSingleUserMain()` | 单用户模式，不走 TCP |
| `--describe-config` | `DISPATCH_DESCRIBE_CONFIG` | `GucInfoMain()` | 打印配置项值，`pg_ctl -C` 用它 |
| `--forkchild` | `DISPATCH_FORKCHILD` | `SubPostmasterMain()` | 仅 EXEC_BACKEND（Windows）构建 |

`--check` 和 `--boot` 都落到 `BootstrapModeMain()`（`src/backend/bootstrap/bootstrap.c:BootstrapModeMain`），区别只是第三个参数 `check_only`。这个参数传 `true` 时 bootstrap 只做校验不做实际写入。

**坑**：这些 `--xxx` 必须是**第一个**参数。`src/backend/bootstrap/bootstrap.c:BootstrapModeMain` 有一处显式检查，误放位置会报 `%s must be first argument`。

`--single` 是排障时的救命通道：它不监听任何端口，直接以操作系统用户身份起一个 backend，绕过全部 HBA 与认证。误用有风险，PG 18 的 `main()` 里有 `check_root()`（`src/backend/main/main.c:check_root`）挡住 root 运行。

## pgsql后端进程

- postgres主进程（postmaster）

管理后端的常驻进程，也称为’postmaster’。
其默认监听UNIX Domain Socket和TCP/IP（Windows等，一部分的平台只监听tcp/ip）的5432端口，等待来自前端的的连接处理。
监听的端口号可以在PostgreSQL的设置文件postgresql.conf里面可以改。

当有前端连接过来的时候，postmaster会fork一个子进程来处理前端的连接请求。并通过共享内存进行进程间通信。

- postgres子进程

子进程根据pg_hba.conf定义的安全策略来判断是否允许进行连接，根据策略，会拒绝某些特定的IP及网络，或者也可以只允许某些特定的用户或者对某些数据库进行连接。

- 辅助进程
  
  - writer process
  - WAL wriiter process
  - archive process
  - stats collector process
  - logger process
  - autovacuum
  - wal sender/wal receiver

> 订正两处：
>
> 1. **stats collector process 在 PG 15 就被移除了**。统计信息现在走共享内存（`pgstat_initialize()` 在 `src/backend/utils/activity/pgstat.c:pgstat_initialize`），没有独立的收集器进程了。
> 2. PG 18 的辅助进程比这个列表更长，还多了 **io worker**（异步 I/O）、**wal summarizer**（WAL 摘要，给备库做增量抓取用）、**slot sync worker**。完整的进程类型枚举在 `src/include/miscadmin.h:BackendType` 的 `BackendType`，共 18 个成员（含 `B_INVALID` 占位）。

### 进程家族全景

postmaster fork 出来的子进程分两大类：**辅助进程**（auxiliary process，有 PGPROC，能用 LWLock，但不连数据库、不跑事务）和**backend**（连数据库、能跑事务）。完整的启动函数映射表在 `src/backend/postmaster/launch_backend.c:child_process_kinds`：

```c
// src/backend/postmaster/launch_backend.c:179-207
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
```

这张表是理解 PG 进程体系的钥匙。三列分别是：进程名（`ps` 里能看到的）、主函数、是否连共享内存。注意 `B_WAL_SENDER` 的 main_fn 是 `NULL` —— walsender 不是 postmaster 直接 fork 出来的，它是**普通 backend 在认证完之后改标签**变成的。

按职责分：

| 进程 | 主函数 | 干什么 |
| --- | --- | --- |
| checkpointer | `CheckpointerMain()`（`src/backend/postmaster/checkpointer.c:CheckpointerMain`） | 周期性写 checkpoint，响应 fsync 队列 |
| bgwriter | `BackgroundWriterMain()`（`src/backend/postmaster/bgwriter.c:BackgroundWriterMain`） | 脏页回写、检查点推进 |
| walwriter | `WalWriterMain()`（`src/backend/postmaster/walwriter.c:WalWriterMain`） | 把 WAL 缓冲刷到磁盘 |
| startup | `StartupProcessMain()`（`src/backend/postmaster/startup.c:StartupProcessMain`） | 启动时做 WAL 重放，做完就退出 |
| walreceiver | `WalReceiverMain()`（`src/backend/replication/walreceiver.c:WalReceiverMain`） | 备库侧拉 WAL |
| archiver | `PgArchiverMain()`（`src/backend/postmaster/pgarch.c:PgArchiverMain`） | 归档 WAL 到外部存储 |
| autovacuum launcher | `AutoVacLauncherMain()`（`src/backend/postmaster/autovacuum.c:AutoVacLauncherMain`） | 调度 autovacuum worker |
| syslogger | `SysLoggerMain()`（`src/backend/postmaster/syslogger.c:SysLoggerMain`） | 收集其它进程的 stderr |
| io worker | `IoWorkerMain()` | 异步 I/O |
| wal summarizer | `WalSummarizerMain()`（`src/backend/postmaster/walsummarizer.c:WalSummarizerMain`） | 生成 WAL 摘要 |
| backend | `BackendMain()`（`src/backend/tcop/backend_startup.c:BackendMain`） | 处理前端连接 |

### 启动流程

```mermaid
graph TB
main-->PostmasterMain-->SysLogger_Start-->fork_process-->InitPostmasterChild-->SysLoggerMain
PostmasterMain-->maybe_start_bgworkers-->ServerLoop-->StartAutoVacLauncher-->MaybeStartWalReceiver
PostmasterMain-->StartCheckpointer
PostmasterMain-->StartBackgroundWriter
```

> 订正：上面这张图是 **PG 16 及更早**的画法，PG 18 里 `StartCheckpointer`、`StartBackgroundWriter`、`StartAutoVacLauncher`、`MaybeStartWalReceiver` 这几个函数**都不存在了**。PG 18 统一走 `StartChildProcess(B_xxx)` 一个入口，进程类型用 `BackendType` 枚举表示。下面是按 PG 18 源码重画的。

PG 18 的实际启动顺序，源头是 `PostmasterMain()`（`src/backend/postmaster/postmaster.c:PostmasterMain`）的尾部：

```c
// src/backend/postmaster/postmaster.c:1379-1398
	UpdatePMState(PM_STARTUP);

	/* Make sure we can perform I/O while starting up. */
	maybe_adjust_io_workers();

	/* Start bgwriter and checkpointer so they can help with recovery */
	if (CheckpointerPMChild == NULL)
		CheckpointerPMChild = StartChildProcess(B_CHECKPOINTER);
	if (BgWriterPMChild == NULL)
		BgWriterPMChild = StartChildProcess(B_BG_WRITER);

	/*
	 * We're ready to rock and roll...
	 */
	StartupPMChild = StartChildProcess(B_STARTUP);
	Assert(StartupPMChild != NULL);
	StartupStatus = STARTUP_RUNNING;

	/* Some workers may be scheduled to start now */
	maybe_start_bgworkers();
```

顺序不是随意的：**先 checkpointer 和 bgwriter，再 startup**。因为启动进程要做 WAL 重放，重放过程需要往 buffer 里写页，这些页最终得有人刷出去 —— bgwriter 和 checkpointer 得先在位。

再往前的 `PostmasterMain()` 开头还做了几件关键事（`src/backend/postmaster/postmaster.c:PostmasterMain` 起）：

- `InitProcessGlobals()`，然后 `PostmasterContext = AllocSetContextCreate(...)` 建一个 postmaster 专属的内存上下文
- `getInstallationPaths(argv[0])` 定安装路径
- `pqsignal()` 装信号处理器：SIGHUP 是 reload，SIGINT/SIGQUIT/SIGTERM 是不同级别的关停，SIGCHLD 用来发现子进程退出
- 打开监听 socket、建共享内存（shmem）

### PMState：postmaster 的状态机

PG 18 的 postmaster 用一个显式状态机管理启动、关停和崩溃恢复。状态枚举在 `src/backend/postmaster/postmaster.c:PM_INIT`：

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

状态迁移由 `UpdatePMState()`（`src/backend/postmaster/postmaster.c:UpdatePMState`）执行，它只做一件事：记下新状态并打一条 DEBUG1 日志。

关键约束在 `canAcceptConnections()`（`src/backend/postmaster/postmaster.c:canAcceptConnections`）里 —— **只有 `PM_RUN` 和 `PM_HOT_STANDBY` 接受新连接**：

```c
// src/backend/postmaster/postmaster.c:1822-1832
	if (pmState != PM_RUN && pmState != PM_HOT_STANDBY)
	{
		if (Shutdown > NoShutdown)
			return CAC_SHUTDOWN;	/* shutdown is pending */
		else if (!FatalError && pmState == PM_STARTUP)
			return CAC_STARTUP; /* normal startup */
		else if (!FatalError && pmState == PM_RECOVERY)
			return CAC_NOTHOTSTANDBY;	/* not yet ready for hot standby */
		else
			return CAC_RECOVERY;	/* else must be crash recovery */
	}
```

四种拒绝原因对应四种客户端看到的错误：`CAC_SHUTDOWN` 是「正在关停」，`CAC_STARTUP` 是「还在启动」，`CAC_NOTHOTSTANDBY` 是「归档恢复中，尚未到一致性点」，`CAC_RECOVERY` 是「崩溃恢复中」。

**坑**：连接被拒时，postmaster 并不是简单关掉 socket —— 它 fork 一个 **dead-end backend**（`B_DEAD_END_BACKEND`），让这个短命进程把错误信息发给客户端再退出。
  
这样客户端能拿到「服务器正在恢复」而不是「connection refused」。`BackendStartup()`（`src/backend/postmaster/postmaster.c:BackendStartup`）里的 `AllocDeadEndChild()` 就是干这个的。

### 后端处理流程

1. 接收前端发送过来的请求报文
2. parse模块进行文本解析，得到查询树
3. analyze模块进行分析处理
4. 通过查询语句的重写实现视图和规则
5. 查询优化，优化查询树
6. executor执行处理
7. 返回执行结果给前端
8. 重复步骤1-7

这八步在源码里能精确定位。简单查询协议走 `exec_simple_query()`（`src/backend/tcop/postgres.c:exec_simple_query`），关键三行是：

```c
// src/backend/tcop/postgres.c:1190-1194
		querytree_list = pg_analyze_and_rewrite_fixedparams(parsetree, query_string,
															NULL, 0, NULL);

		plantree_list = pg_plan_queries(querytree_list, query_string,
										CURSOR_OPT_PARALLEL_OK, NULL);
```

- **parse** 在 `pg_parse_query()` 里，产出 `RawStmt`（原始语法树，还没查过系统目录）
- **analyze + rewrite** 合在 `pg_analyze_and_rewrite_fixedparams()`（`src/backend/tcop/postgres.c:pg_analyze_and_rewrite_fixedparams`）里 —— 这是 PostgreSQL 的特色：语义分析和重写绑在一起，因为视图/规则的展开需要知道目标列表的 OID
- **plan** 在 `pg_plan_queries()`（`src/backend/tcop/postgres.c:pg_plan_queries`）里，产出 `PlannedStmt`
- **execute** 走 portal 机制：`CreatePortal()` → `PortalStart()` → `PortalRun()`（`src/backend/tcop/pquery.c:PortalRun`）

对应的源码位置：

| 阶段 | 函数 | 位置 |
| --- | --- | --- |
| 语法解析 | `pg_parse_query()` | `src/backend/tcop/postgres.c:pg_parse_query` |
| 分析+重写 | `pg_analyze_and_rewrite_fixedparams()` | `src/backend/tcop/postgres.c:pg_analyze_and_rewrite_fixedparams` |
| 优化 | `pg_plan_queries()` | `src/backend/tcop/postgres.c:pg_plan_queries` |
| 执行 | `PortalRun()` | `src/backend/tcop/pquery.c:PortalRun` |

用扩展查询协议（`src/backend/tcop/postgres.c:exec_parse_message` / `src/backend/tcop/postgres.c:exec_bind_message` / `exec_execute_message`）时，parse 和 analyze+rewrite 会在 `Parse` 消息时做。
  
bind 时只做重写，计划则推迟到第一次 Execute（除非游标要求提前定计划）。

## backend 从 fork 到能干活

连接被 accept 之后，完整的链条是：

```
postmaster::ServerLoop()  →  发现新连接
  → BackendStartup()      →  分配 child slot，fork
    → launch_backend.c    →  fork_process()，子进程 InitPostmasterChild()
      → BackendMain()     →  读启动包、认证、InitProcess()
        → PostgresMain()  →  进消息循环
```

`BackendMain()`（`src/backend/tcop/backend_startup.c:BackendMain`）很短，因为重活都下沉了：

```c
// src/backend/tcop/backend_startup.c:126-138
	/*
	 * Create a per-backend PGPROC struct in shared memory.  We must do this
	 * before we can use LWLocks or access any shared memory.
	 */
	InitProcess();

	/*
	 * Make sure we aren't in PostmasterContext anymore.  (We can't delete it
	 * just yet, though, because InitPostgres will need the HBA data.)
	 */
	MemoryContextSwitchTo(TopMemoryContext);

	PostgresMain(MyProcPort->database_name, MyProcPort->user_name);
```

子进程里 `fork_process()`（`src/backend/postmaster/fork_process.c:fork_process`）之后第一件事是 `InitPostmasterChild()`（`src/backend/utils/init/miscinit.c:InitPostmasterChild`）。
  
它做进程级的「脱钩」：`IsUnderPostmaster = true`、重置退出处理器、初始化本地 latch、尽可能 `setsid()` 变成进程组长（这样 postmaster 能用 `kill(-pid)` 一次干掉整组）。

`InitProcess()` 建的是这个 backend 在共享内存里的 `PGPROC` —— 加锁、信号、事务状态都挂在这上面。

`PostgresMain()`（`src/backend/tcop/postgres.c:PostgresMain`）是 backend 的主循环，进去之后：

1. 按进程类型装信号处理器（backend 装自己的，walsender 装 `WalSndSignals()`）
2. `BaseInit()` 做早期初始化
3. `InitPostgres()`（`src/backend/utils/init/postinit.c:InitPostgres`）—— 打开数据库、加载系统目录、设用户身份、起事务管理器
4. `pgstat_report_activity()`（`src/backend/utils/activity/backend_status.c:pgstat_report_activity`）把自己标成 idle
5. 进消息循环，按消息类型分派到 `exec_simple_query()` / `exec_parse_message()` / `exec_bind_message()` / `exec_execute_message()`

第 4 步的 `pgstat_report_activity()` 就是 `pg_stat_activity` 里 `state` 字段的数据来源。

## 后端运行主要逻辑

1. initdb初始化一个数据库，创建data目录、模板数据库、默认用户、默认配置文件，主要涉及内容如下：
   
   - pg_wal:存放wal日志
   
   - base：存放表数据

2. postgresql采用先写wal日志，再写数据的方式；通过保证wal数据库写入的方式来保证数据写入，并通过wal日志可以进行数据redo和undo；

3. initdb初始化数据目录后，可以通过pg_ctl启动后端服务进程；

4. 后端服务进程首先是启动了一个postgres进程，该进程会fork出startup、logger、bgwriter、walwriter、walreceiver等子进程，并通过共享内存和信号进行通信，同时该进程还会监听配置的ip和端口；

5. postgres进程启动后会先启动startup进程，startup进程会读取control文件，确认是否需要恢复，即是否还有wal日志还没有转换为数据，若有或者配置recovery，则需要根据对应的control信息和检查点信息，找到离检查点或配置的最近的lsn，再根据lsn找到对应wal日志进程redo；

6. redo完成后，若开启了流复制，则startup进程将唤醒walreceiver进程，walreceiver获取到最新的lsn后，将和主库walsender进程进行wal同步；

7. postgres启动walreceiver进程时，walreceiver会和另外一个postgres服务端建立连接，另一端将会启动一个walsender进程来进行流复制同步；

> 订正第 6、7 条：PG 18 里 walreceiver **不是** startup 进程唤醒的。`LaunchMissingBackgroundProcesses()` 里有一段：只有当 `WalReceiverRequested` 为真、且状态处于 `PM_STARTUP`/`PM_RECOVERY`/`PM_HOT_STANDBY`、且没在关停时，postmaster 才 `StartChildProcess(B_WAL_RECEIVER)`（`src/backend/postmaster/postmaster.c:LaunchMissingBackgroundProcesses`）。发起请求的是 startup 进程（它读到 `standby.signal` 之类），但**拉起动作由 postmaster 做**，且有明确的竞态注释说明宁可多拉一个也不能漏拉。
>
> 另外 walsender 的启动方式和 walreceiver 不同：它**不是** postmaster fork 的。`src/backend/postmaster/launch_backend.c:child_process_kinds` 的注释写得很明白 —— walsender 以普通 backend 的身份出生，认证通过后才把 `MyBackendType` 改成 `B_WAL_SENDER`。

第 1 条里的 initdb，具体做了什么，可以对着源码看。`src/bin/initdb/initdb.c:main` 是 `main()`。
  
它依次调 `setup_data_file_paths()`、`create_data_directory()`、`bootstrap_template1()`（`src/bin/initdb/initdb.c:bootstrap_template1`）、`setup_privileges()`（`src/bin/initdb/initdb.c:setup_privileges`）。

第 3 条的 pg_ctl，`do_start()`（`src/bin/pg_ctl/pg_ctl.c:do_start`）并不自己实现启动逻辑。
  
它 `exec_path = find_other_exec_or_die(argv0, "postgres", ...)` 找到 postgres 可执行文件，然后 `start_postmaster()`（`src/bin/pg_ctl/pg_ctl.c:start_postmaster`）拉起来。也就是说 **pg_ctl 只是个启动器，真正的 daemon 是 postgres 自己**。

## 怎么验证这些说法成立

**验证一：看进程家族是否与源码一致。**

```shell
ps -ef | grep '[p]ostgres'
```
启动一个正常的 PG 18 实例，应该能看到 postmaster、checkpointer、background writer、walwriter、autovacuum launcher、logical replication launcher，以及若干 backend。

对照 `pg_stat_activity` 里 `backend_type` 字段（该字段来自 `src/backend/catalog/system_views.sql`）：

```sql
SELECT backend_type, count(*)
FROM pg_stat_activity
GROUP BY backend_type
ORDER BY 1;
```
每个 backend_type 的含义就是 `src/include/miscadmin.h:BackendType` 那个枚举。

**验证二：确认「先 bgwriter/checkpointer，后 startup」的顺序。**

看启动日志：

```shell
grep -E "starting|ready to accept" "$PGDATA"/log/*.log
```
PG 18 的日志里会有 `database system was interrupted` / `starting PostgreSQL ...` 这类行。
  
用 `log_min_messages=debug1` 还能看到 `UpdatePMState()` 打的状态迁移日志（`src/backend/postmaster/postmaster.c:UpdatePMState` 里的 `elog(DEBUG1, "updating PMState from %s to %s", ...)`）—— 这是观察状态机最直接的办法。

**验证三：确认 dead-end backend 的存在。**

在恢复期间（`pmState == PM_RECOVERY`）用 psql 连：

```shell
psql -h 127.0.0.1 -U postgres -c "select 1"
```
应该得到 "the database system is in recovery mode" 之类的错误，而不是 "connection refused"。这说明是 dead-end backend 在回话。

**验证四：确认 backend 的父子关系。**

```shell
ps -o pid,ppid,cmd -p $(head -1 $PGDATA/postmaster.pid)
```
`postmaster.pid` 第一行是 postmaster 的 PID，第二行是数据目录，第三行是启动时间，第四行是端口，第五行是 socket 目录，第六行是监听地址。子进程的 PPID 都指向 postmaster 的 PID。

**验证五：确认单用户模式绕过认证。**

```shell
postgres --single -D "$PGDATA" postgres
```
能直接进 psql 提示符，不需要密码。这验证了 `--single` 走 `PostgresSingleUserMain()` 这条 dispatch 分支。

**验证六：用 gdb 把调用链抓出来。**

这是最直接的验证方式 —— 上面那些结论都能在栈上看到。先拿到一个 backend 的 PID：

```shell
psql -h 127.0.0.1 -U postgres -c "SELECT pg_backend_pid()"
```
然后 attach 上去，在 `exec_simple_query()` 下断点：

```gdb
(gdb) attach 12345
(gdb) break exec_simple_query
(gdb) continue
```
执行一条查询后敲 `bt`，栈应该是这样（帧号会因版本而异，但函数名和源码行号对得上）：

```
#0  exec_simple_query (query_string=0x7f...) at src/backend/tcop/postgres.c:1012
#1  PostgresMain (...) at src/backend/tcop/postgres.c:4774
#2  BackendMain (...) at src/backend/tcop/backend_startup.c:138
```
`#2` 的 `BackendMain` 在 `src/backend/tcop/backend_startup.c:BackendMain`，正是 `PostgresMain()` 那一行的位置 —— 这一帧把「backend 由谁拉起」和「backend 干什么」两件事接上了。

再往后 `step` 进 `exec_simple_query()`，在 `exec_simple_query()` 和 `src/backend/tcop/postgres.c:exec_simple_query` 两行分别下断点，就能看到 analyze+rewrite 和 plan 的分界：

```
Breakpoint 1, pg_analyze_and_rewrite_fixedparams (...) at src/backend/tcop/postgres.c:666
Breakpoint 2, pg_plan_queries (...) at src/backend/tcop/postgres.c:971
```
两个断点都会命中，且顺序是先 1 后 2 —— 这就实证了「先分析重写、后优化」的流水线顺序。

**验证七：用 EXPLAIN 观察优化器产物。**

```sql
EXPLAIN (VERBOSE, COSTS OFF) SELECT * FROM student WHERE id = 1;
```
`EXPLAIN` 走的是同一条 `exec_simple_query()` 路径，输出的是 `pg_plan_queries()` 的产物 `PlannedStmt`。加 `VERBOSE` 能看到计划节点上的原始表达式，是排查「计划为什么变了」的第一手材料。

## 取舍与代价

**取舍一：多进程 vs 多线程。**

PG 选了「一个连接一个进程」。好处是隔离彻底 —— 一个 backend 崩了不影响别人，且天然规避了内存竞争，不需要用户态锁。代价是进程数多、fork 开销大、共享内存成为跨进程通信的唯一通道（这正是 `PGPROC`、`LWLock` 这套设施存在的原因）。

PG 18 用 `io worker`（`B_IO_WORKER`）把异步 I/O 挪到独立进程，正是为了缓解这个模型下 backend 被 I/O 阻塞的问题。备选方案是「一个进程多线程」（如 MySQL 的 NDB、SQL Server），隔离性差、崩溃粒度大。

**取舍二：`fork()` 还是 `fork+exec()`。**

PG 用裸 `fork()`（`src/backend/postmaster/fork_process.c:fork_process`）而不是 `fork+exec()`，因为要靠共享内存把 postmaster 的状态直接带进子进程 —— `fork()` 天然复制地址空间，比 exec 传参省掉了状态序列化。
  
代价是子进程继承了父进程的一堆内存，PG 用 `MemoryContextDelete(PostmasterContext)`（在 `AuxiliaryProcessMainCommon()` 里）来回收。

在 EXEC_BACKEND 构建（主要是 Windows）下没法用 `fork()`，改用 `internal_forkexec()`（`src/backend/postmaster/launch_backend.c:postmaster_child_launch`），这时就得靠 `read_backend_variables()` 从文件里把状态读回来。

**取舍三：状态机 vs 散落的 if。**

PG 17 之前，postmaster 的启动/关停逻辑是散落的一大堆 `if (pmState == ...)` 加全局变量。PG 18 收敛成显式 `PMState` 枚举 + `PostmasterStateMachine()`（`src/backend/postmaster/postmaster.c:PostmasterStateMachine`）。

好处是关停路径这种「平时不跑、出事才跑」的代码变得可推理。
  
PG 18 甚至专门加了断言，确保所有 BackendType 要么在 targetMask（要停）里，要么在 remainMask（允许继续跑）里（`postmaster.c:PostmasterStateMachine` 的 `Assert((remainMask.mask | targetMask.mask) == BTYPE_MASK_ALL.mask)`）。
  
代价是改动成本高：新增一种进程类型要同时动枚举、`child_process_kinds[]`、状态机三处。

## 坑与校验

- **别把 PG 16 的进程模型套到 PG 18 上**。`StartCheckpointer()`、`StartBackgroundWriter()` 这些函数已经不存在，统一成了 `StartChildProcess(B_CHECKPOINTER)`。同理 `stats collector` 进程在 PG 15 就没了。
- **`postgres` 不是 daemon**，它前台运行，终端关掉就死。要真正 daemonize 得靠 `pg_ctl start`，或者自己 `setsid`。
- **`--single` 绕过所有认证**。它以操作系统用户身份直连本地数据目录，等于把整个数据库的读权限给了能执行该命令的人。生产环境务必确认没有人在用。
- **`pmState` 是 postmaster 的私有状态**，外部看不到。能观察的替代品是日志（DEBUG1 级别的状态迁移行）和客户端收到的错误信息（对应 `canAcceptConnections()` 的四种返回码）。
- **walsender 不是独立进程类型启动的**。在 `ps` 里看到它是个 backend 改名而来的，所以 `ps` 输出里 walsender 的命令行看起来和普通 backend 一样。
- **`InitPostgres()` 里的顺序有严格依赖**（`src/backend/utils/init/postinit.c:InitPostgres` 的注释专门警告了这点）。自己扩展时不要随便调换初始化步骤的先后。

## 小结

- `postgres` 一个二进制五种模式，`src/backend/main/main.c:main` 的 switch 是全部入口；`--xxx` 必须是第一个参数。
- postmaster 用 `PMState` 状态机管生命周期，只有 `PM_RUN`/`PM_HOT_STANDBY` 接受连接，其余状态回错误而非断连。
- 进程家族共 16 种类型，映射表在 `src/backend/postmaster/launch_backend.c:child_process_kinds`；统计收集器已在 PG 15 移除，PG 18 新增 io worker 与 wal summarizer。
- 启动顺序是 checkpointer + bgwriter → startup → bgworkers，`src/backend/postmaster/postmaster.c:PostmasterMain` 有注释说明为什么。
- backend 的链条是 `BackendStartup()` → `fork_process()` → `InitPostmasterChild()` → `BackendMain()` → `PostgresMain()` → `exec_simple_query()`。
- 查询流水线：parse → analyze+rewrite → plan → execute，`src/backend/tcop/postgres.c:exec_simple_query` 那两行是 analyze+rewrite 和 plan 的分界。
