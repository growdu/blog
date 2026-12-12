---
description: "订阅端进程模型源码拆解:postmaster 拉起 launcher 与 apply worker 的两条路径,apply worker 与普通 backend 在入口循环、认证、协议方向、信号、错误模型、PGPROC 标识上的逐项差异,以及进程预算池与重启语义。按 REL_18_7 逐处锚定。"
tldr: "backend 是连接触发的 fork;apply worker 是 launcher 注册的 bgworker fork(源码自注 matches BackendStartup)。身份位一真一假,预算两池,重启策略分属两侧。"
difficulty: 3
---

# 逻辑复制订阅端核心模型:apply worker、backend 与 postmaster 的三个坐标

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。订阅端进程模型:backend 与 apply worker 的两条出生路径、逐项差异、与 postmaster 的三层关系,结合 PostgreSQL 18.7(REL_18_7)源码 | 2026-12-11 |

> 本文是「订阅端与并发 apply」分块的地基层——先把进程模型钉死,再谈其上的行为差异。相关前文:
>
> - [Worker 模型](./postgresql-logical-replication-worker-model/index.html)——leader / tablesync / parallel 三种 worker 的**分工**;本文讲它们作为**进程**是什么
> - [apply worker 执行自治事务要适配哪五处](./postgresql-apply-worker-autonomous-transaction/index.html)——建立在本文错误模型差异之上
> - [同一条 DML,订阅端 apply 和客户端执行差在哪](./postgresql-apply-vs-client-dml/index.html)——两个进程里同一条 DML 的行为对照

## 0. 订阅端机器上,没有你想象的那种 backend

在订阅端机器上敲两行命令,第一印象往往就错了:

```sql
SELECT pid, backend_type, application_name FROM pg_stat_activity;
--     pid  | backend_type                   | application_name
--  --------+--------------------------------+----------------------------------
--   12345  | postmaster                     |
--   12346  | logical replication launcher   |
--   12347  | logical replication worker     | sub1
--   12348  | logical replication worker     | sub1
```

没有一个 `backend`。整个订阅端实例里跑着 SQL 的进程,全是**后台工作进程**(background worker)家族——没有一个是「接受客户端连接的 backend」。而很多误解正是从这里开始的:

- 「apply worker 就是一个 backend」——错,它的出生路径、身份标记、错误模型都和 backend 不同(§3-§4);
- 「logical replication launcher 是 postmaster 的一部分」——错,它是 postmaster 拉起的**第一个**后台进程,和 postmaster 是父子关系(§5);
- 「worker 是 postmaster 直接管理的」——对一半:postmaster 负责 fork 与善后,**要不要起、起几个、干什么活是 launcher 决定的**(§5.2)。

**一句话主旨**:订阅端的核心模型是一棵两层进程树——postmaster 只管「生与死」(fork、崩了怎么办),launcher 管「人事」(什么时候给哪个订阅开 worker);apply worker 与 backend 的全部差异都可以追到出生方式上:backend 是「连接进来 → fork → 认证 → 无限循环伺候协议」,apply worker 是「launcher 注册 → fork → 免认证连库 → 循环消费 WAL」,二者共享同一把 PGPROC,却连「我是不是普通 backend」这个标记都不同。

**读者起点**:读过事务生命周期篇(知道 backend 的主循环)、知道订阅端有 apply worker 这个东西。**读完你能拿到**:两条出生路径的源码走读、一张逐项差异表、与 postmaster 的三层关系(启动/预算/生命周期)、一张排查清单。

---

## 1. 全景:订阅端的进程家族树

```text
                    postmaster(第一个进程,不执行 SQL)
                    │
        ┌───────────┴────────────────┐
        │ 静态注册(服务器启动时就登记)  │
        ▼                             │
logical replication launcher          │ 动态注册(launcher 按需提交请求)
(launcher,崩溃 5 秒后重启)            ▼
        │                 ┌───────────────────────────────┐
        │ 按订阅开 worker   │ apply worker(每个启用的订阅一个)│
        └────────────────►│ tablesync worker(初次同步每表一个)│
                          │ parallel apply worker(流式大事务)│
                          └───────────────────────────────┘
```

三个名词先钉住:

- **postmaster**:实例的第一个进程,守着监听端口,**从不执行 SQL、从不碰共享内存里的业务数据**。它的全部工作是一台「进程管理器」:accept 连接 fork backend、按登记 fork 各类后台进程、孩子死了决定要不要再拉一个。它一死,全部孩子跟着死(全实例崩溃恢复)。
- **logical replication launcher**:一个常驻后台进程(不是 postmaster 的线程!),周期性扫描 `pg_subscription` 表:哪些订阅被启用了、哪些订阅还缺 worker,缺就注册一个。它崩了 postmaster 按 `bgw_restart_time = 5` 秒重拉。
- **apply worker**:真正干活的进程——连上发布端的 walsender,把流过来的变更在本地重放。数量受 `max_logical_replication_workers` 预算约束(默认 4,`src/backend/replication/logical/launcher.c:50`)。

发布端有一个漂亮的对偶:订阅端的 apply worker 连过去时,对面的进程是 **walsender**——它也不是普通 backend,而是 backend 在握手时**特化**出来的一个分支(§4 的坑位彩蛋)。

---

## 2. 先看参照系:一个 backend 的一生

要说明 apply worker 是什么,得先钉死 backend 是什么。普通客户端连接的一生,四步(`src/backend/postmaster/postmaster.c:3531-3553`):

```c
// src/backend/postmaster/postmaster.c:3530-3553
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

逐行读:postmaster `accept` 到一条连接 → `canAcceptConnections(B_BACKEND)` 查**backend 池**还有没有名额 → `AssignPostmasterChildSlot` 分配子进程槽位(注释里的「Can change later to B_WAL_SENDER」预告了 walsender 的出身,§4)→ fork,子进程接着走剩下的路:

1. **读启动包**:客户端发来的 startup message 里带用户名、数据库名、`replication` 参数;
2. **认证**:密码/GSSAPI/SCRAM,走完整鉴权流程(`src/backend/tcop/postgres.c:4297`,`InitPostgres(dbname, ...)`——数据库由**客户端**指定);
3. **进主循环** `PostgresMain`:无限循环读协议、执行、回结果,一个连接伺候到断开为止。

backend 的三个身份特征由此而来:**连接驱动**(有 client socket 才存在)、**经过认证**(trust 除外)、**协议是它的空气**(PostgresMain 的一切都是为响应客户端消息)。

---

## 3. apply worker 的一生:同一个人事系统,另一条产线

apply worker 的出生完全绕开了上面那条产线。它是**被注册出来的**,不是被连接出来的。

### 3.1 谁注册:launcher,不是 postmaster

launcher 扫描 `pg_subscription` 发现某订阅缺 worker 时,调用 `logicalrep_worker_launch` 注册一个**动态后台进程**(`src/backend/replication/logical/launcher.c:468-513`):

```c
// src/backend/replication/logical/launcher.c:468-511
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

		case WORKERTYPE_UNKNOWN:
			/* Should never happen. */
			elog(ERROR, "unknown worker type");
	}

	bgw.bgw_restart_time = BGW_NEVER_RESTART;
	bgw.bgw_notify_pid = MyProcPid;
	bgw.bgw_main_arg = Int32GetDatum(slot);
```

这段登记表把 worker 的「人事档案」填全了,四个字段值得逐个念:

- `bgw_function_name`:入口函数名——`ApplyWorkerMain` / `ParallelApplyWorkerMain` / `TablesyncWorkerMain`,三种 worker 三个人口;
- `bgw_flags`:`BGWORKER_SHMEM_ACCESS | BGWORKER_BACKEND_DATABASE_CONNECTION`——要共享内存,还要**连数据库**的能力(后者决定 postmaster 肯给它一个 PGPROC);
- `bgw_restart_time = BGW_NEVER_RESTART`:**崩了不许 postmaster 重启**——这是订阅端的重启哲学:重拉是 launcher 的显式决定(它要按订阅状态算),不是 postmaster 的自动反射;
- `bgw_main_arg = slot`:worker 在共享内存 worker 数组里的**槽位号**——launcher 先在数组里占坑,再把坑位号传给进程,进程与 launcher 通过这个坑位通信。

launcher 自己呢?它是**静态注册**的:服务器启动时就把登记表交上去(`src/backend/replication/logical/launcher.c:942-956`),`bgw_restart_time = 5`(崩了 5 秒重拉)——对比 worker 的 NEVER_RESTART,「常驻管家可以无脑重拉,干活worker 必须按状态有意识地重拉」。

### 3.2 谁 fork:postmaster,走的另一条产线

登记表提交后,postmaster 在自己的主循环里处理它(`src/backend/postmaster/postmaster.c:4117-4118`):

```c
// src/backend/postmaster/postmaster.c:4110-4118（节选）
/*
 * Starting time conditions must have been checked already.
 *
 * Returns true on success, false on failure.
 * In either case, update the RegisteredBgWorker's state appropriately.
 *
 * NB -- this code very roughly matches BackendStartup.
 */
static bool
StartBackgroundWorker(RegisteredBgWorker *rw)
```

源码注释自己承认了同构性:「**this code very roughly matches BackendStartup**」——postmaster 对两类孩子用同一套 fork/槽位/善后机制,只是入口参数不同。fork 之后,孩子从 `BackgroundWorkerMain` 进来(§4 的错误恢复点在那篇自治事务篇里引过:`sigsetjmp` → `proc_exit(1)`),发现**连哪个数据库还不知道**(`src/backend/postmaster/bgworker.c:834-837`):

```c
// src/backend/postmaster/bgworker.c:833-838
	/*
	 * Note that in normal processes, we would call InitPostgres here.  For a
	 * worker, however, we don't know what database to connect to, yet; so we
	 * need to wait until the user code does it via
	 * BackgroundWorkerInitializeConnection().
	 */
```

### 3.3 免认证连库,然后进入自己的循环

apply worker 的入口把剩下的路走完。先设信号、加载 libpq 封装(`src/backend/replication/logical/worker.c:4822-4825` 与 `4836-4839`):

```c
// src/backend/replication/logical/worker.c:4822-4825
	/* Setup signal handling */
	pqsignal(SIGHUP, SignalHandlerForConfigReload);
	pqsignal(SIGTERM, die);
	BackgroundWorkerUnblockSignals();
```

```c
// src/backend/replication/logical/worker.c:4836-4839
	/* Load the libpq-specific functions */
	load_file("libpqwalreceiver", false);

	InitializeLogRepWorker();
```

`InitializeLogRepWorker` 里是身份与连接的两件大事(`src/backend/replication/logical/worker.c:4696-4708`):

```c
// src/backend/replication/logical/worker.c:4696-4708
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
```

对照 backend 的三步,worker 这里发生的是:

1. **没有启动包**——数据库和用户 OID 来自订阅元数据(launcher 注册时已知),`BackgroundWorkerInitializeConnectionByOid` 直呼 `InitPostgres`,**不经过网络认证流程**(进程是 postmaster 的孩子,信任链在 fork 时刻就建立了);
2. **没有 client socket**——它的「客户端角色」反过来了:通过 `libpqwalreceiver` 作为 **libpq 客户端**主动连到**发布端**的 walsender;
3. **没有 PostgresMain**——主循环是 `LogicalRepApplyLoop`,伺候的是 WAL 协议不是 SQL 协议。

---

## 4. 逐项差异:同一把 PGPROC,不同的一生

先把最容易被误会的共享部分说清:apply worker **有**一把自己的 PGPROC——它出现在 `pg_stat_activity`、占 `max_worker_processes` 槽位、参与快照/锁的一切,「worker 不是进程」是错误的说法。差异全部在**身份标记**与**一生怎么过**:

| 维度 | backend | apply worker | 源码锚点 |
| --- | --- | --- | --- |
| 出生 | 客户端连接触发 fork | launcher 注册 → postmaster fork | `postmaster.c:3531` / `launcher.c:468` |
| 进程类型标记 | `B_BACKEND`(可能特化为 `B_WAL_SENDER`) | `B_BG_WORKER` | `src/include/miscadmin.h:342-347` |
| PGPROC 身份位 | `isRegularBackend = true` | `isRegularBackend = false` | `src/backend/storage/lmgr/proc.c:484`(`MyProc->isRegularBackend = AmRegularBackendProcess()`) |
| 客户端 | 有(协议对端) | 无;反向作为 libpq 客户端连发布端 | `worker.c:4836-4839` |
| 认证 | startup 包 + 完整鉴权 | 免认证(父进程信任链) | `postgres.c:4297` / `worker.c:4706-4708` |
| 主循环 | `PostgresMain`(SQL 协议) | `LogicalRepApplyLoop`(WAL 协议) | `postgres.c` / `worker.c:3612` |
| 信号 | SIGINT=查询取消,SIGTERM=结束 | SIGINT 不装,SIGTERM=`die` | `worker.c:4822-4825` |
| 错误模型 | ERROR → 断事务,会话继续 | ERROR → `PG_RE_THROW` → `proc_exit(1)` | `postgres.c:4454` / `bgworker.c:785-810` |
| 崩了之后 | 断开即消失,客户端重连 | postmaster 不重启(BGW_NEVER_RESTART),launcher 决定重拉 | `launcher.c:509` |
| 名字 | 匿名(`backend_type` = backend) | 进程名带订阅与槽位:`...apply worker for subscription %u` | `launcher.c:479-481` |

两个身份细节展开:

**`isRegularBackend` 这个标记是给内核内部用的**。字段在 PGPROC 上(`src/include/storage/proc.h:228`:`bool isRegularBackend; /* true if it's a regular backend. */`),赋值只有一行(`src/backend/storage/lmgr/proc.c:484`):

```c
// src/backend/storage/lmgr/proc.c:483-484
	MyProc->tempNamespaceId = InvalidOid;
	MyProc->isRegularBackend = AmRegularBackendProcess();
```

`AmRegularBackendProcess()` 就是 `MyBackendType == B_BACKEND`(`src/include/miscadmin.h:381-385`,枚举里 `B_BACKEND`/`B_BG_WORKER`/`B_WAL_SENDER` 同列)。内核里凡是「只有面向 SQL 客户端的进程才该做」的分支,都查这个位——worker 不因它是 worker 而缺什么资源,**但因身份不同而不走那些路径**。

**backend 的类型标记不是终身的**:fork 时按 `B_BACKEND` 分槽,启动包里带 `replication=1` 的连接会**特化成 walsender**(§2 引文的「Can change later to B_WAL_SENDER」)。也就是说发布端伺候 apply worker 的那个进程,出身和我们 §2 讲的普通 backend 一模一样,只是握手后走上了 WAL 协议分支——订阅端与发布端的「非典型进程」,一个是 worker 家族(生下来就是),一个是 backend 特化(半路改行),这是两个方向。

---

## 5. 与 postmaster 的三层关系

### 5.1 启动:登记表机制,不是调用

postmaster 与孩子之间**没有函数调用**——一切经「登记表 + 信号」:launcher 把填好的 `BackgroundWorker` 结构提交进共享内存的登记队列,然后给 postmaster 发信号;postmaster 主循环里看到新登记,在自己的下个循环里 fork。apply worker 的三条人事线都走这套:

- launcher 自己:postmaster 启动时按**静态登记**拉起(`ApplyLauncherRegister`,崩溃 5 秒重启);
- apply/tablesync/PAW:launcher 按**动态登记**逐个拉起;
- 一切动态 worker 的失败(名额满)也是走登记系统回报:注册失败 → launcher 清掉刚占的槽位(`launcher.c:513-519`)。

所以「postmaster 启动了 worker」这句话的准确含义是:**postmaster 执行了 fork,但决策完全在 launcher**——postmaster 从不读 `pg_subscription`,它甚至不知道「逻辑复制」是什么。

### 5.2 预算:两本账,互不挪用

backend 与 worker 的名额是**两个独立的池**(`src/backend/postmaster/pmchild.c:100-110`):

```c
// src/backend/postmaster/pmchild.c:91-100(节选,省略了中间几行)
	/*
	 * MaxConnections limit is enforced when a new backend tries to join the
	 * PGPROC array.
	 *
	 * WAL senders start out as regular backends, so they share the same pool.
	 */
	pmchild_pools[B_BACKEND].size = 2 * (MaxConnections + max_wal_senders);
```

```c
// src/backend/postmaster/pmchild.c:103-103
	pmchild_pools[B_BG_WORKER].size = max_worker_processes;
```

backend 池按 `MaxConnections`(+walsender 余量,注释明说「WAL senders start out as regular backends, so they share the same pool」——又一个 walsender 出身证据)配置;worker 池是 `max_worker_processes`。订阅端自己的第二本账在逻辑复制子系统里:worker 数组按 `max_logical_replication_workers`(默认 4)建(`src/backend/replication/logical/launcher.c:50`,数组遍历在 `255/290/354`)。

三本账依次卡:订阅的 worker 先过 `max_logical_replication_workers`(子系统预算),再过 `max_worker_processes`(实例级 bg worker 预算,和并行查询、pg_background 共享),谁满谁拒——排查「订阅起不来 worker」时按这个顺序查配额。

顺带把 §1 的总账闭合:这两池都在 postmaster 分配的子进程槽位系统里,backend 的池(`2 ×`)是配了冗余的——名额满时 postmaster 不拒绝连接,而是起一个「dead-end」进程把客户端礼貌地顶回去。

顺带把 §1 的总账闭合:这两池都在 postmaster 分配的子进程槽位系统里,分配动作发生在启动期(一次定死),运行期不做动态扩容——所以容量参数改动都要重启实例才生效。

### 5.3 生命周期:postmaster 管生死,launcher 管人事

孩子死了,postmaster 做三件事:回收子进程槽位、清理共享内存里该孩子的注册痕迹(防泄漏)、按登记表的重启策略决定要不要再拉。对 apply worker(`BGW_NEVER_RESTART`)postmaster **不再拉**——下一个决策者是 launcher:它周期扫描订阅与 worker 数组,发现「订阅启用但 worker 不在」就重新注册;发现订阅被禁用(`ALTER SUBSCRIPTION ... DISABLE`)则反过来把 worker 停掉。

这套分工的收益:崩溃重启的策略(要不要、隔多久、带什么参数)是**业务态**的,由读得懂订阅状态的 launcher 决定;机械性的善后是**进程态**的,由 postmaster 统一处理。

postmaster 自己死了呢?没有如果——所有孩子随它全灭,整个实例走崩溃恢复,launcher 重启后重新扫描订阅状态,apply worker 从 replication origin 的进度重新连上(进度语义在 apply worker 自治事务篇讲过:`replorigin_session_get_progress` 续流)。**postmaster 是单点,这是 PG 进程模型的设计前提,不是缺陷**。

---

## 6. 三个高频混淆,一次钉死

1. **「launcher 是 postmaster 的功能模块」**——launcher 是一个**独立进程**(`ApplyLauncherMain`,`src/backend/replication/logical/launcher.c:1132`,有自己的信号处理与 `launcher_pid`),pg_stat_activity 里能看到它(`backend_type = logical replication launcher`)。postmaster 不解析订阅表;launcher 不 fork 进程。
2. **「apply worker 监听端口、可以连上去」**——方向恰好相反:worker **不监听任何端口**,它是 libpq **客户端**;订阅端实例上唯一的监听者是 postmaster。想连 worker?没有这个入口。
3. **「tablesync 是 apply worker 的一个模式」**——不是。三种 worker(apply/tablesync/parallel)是**三个不同的入口函数**(`ApplyWorkerMain`/`TablesyncWorkerMain`/`ParallelApplyWorkerMain`,§3.1 的 switch),各自注册、各自的名字与预算;分工见 [Worker 模型](./postgresql-logical-replication-worker-model/index.html)。

---

## 7. 排查清单

- **看进程家族**:`SELECT pid, backend_type, application_name, backend_start FROM pg_stat_activity ORDER BY backend_type;`——launcher 一条、worker 每订阅一条;`application_name` 就是订阅名;
- **看进程树**:`ps -ef --forest | grep postgres`——postmaster 在顶,launcher/worker 是它的直接孩子(都是 fork 出来的,没有中间层);
- **worker 起不来,按三本账查**:`max_logical_replication_workers`(子系统)→ `max_worker_processes`(实例 bg worker 池)→ 日志里 `out of ... worker` 类字样;launcher 日志名是 `logical replication launcher`,worker 日志名带 `for subscription %u`(§3.1 的 snprintf 就是日志进程名的出处);
- **worker 反复重启**:postmaster 日志只会报 worker 退出(NEVER_RESTART 不重拉),**重拉行为与频率都在 launcher 的日志里**——两份日志对着看;
- **发布端对偶**:发布端 `pg_stat_replication` 里那条 walsender,与订阅端的 apply worker 是同一条 TCP 的两端;`pg_stat_activity` 里它的 `backend_type` 是 walsender 而非 backend(§2 的特化)。

---

## 8. 核心机制总结

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| backend 怎么出生 | 连接触发:`canAcceptConnections(B_BACKEND)` → 分槽 → fork → 认证 → `PostgresMain` | `src/backend/postmaster/postmaster.c:3531-3553` |
| worker 怎么出生 | launcher 动态注册 → postmaster 走 bgworker 路径 fork | `src/backend/replication/logical/launcher.c:468-513`、`src/backend/postmaster/postmaster.c:4117-4118` |
| 两条产线同构吗 | postmaster 源码自注:「very roughly matches BackendStartup」 | `postmaster.c:4115` |
| 身份差在哪一位 | PGPROC 的 `isRegularBackend`:backend true / worker false | `src/backend/storage/lmgr/proc.c:483-484`、`src/include/storage/proc.h:228` |
| 类型枚举 | `B_BACKEND` / `B_BG_WORKER` / `B_WAL_SENDER` 同列 | `src/include/miscadmin.h:342-347` |
| 谁决定起 worker | launcher(读 pg_subscription);postmaster 只 fork | `launcher.c:923-957`(launcher 注册)、`launcher.c:1132`(主循环) |
| 预算几本账 | 三本:子系统 `max_logical_replication_workers`(默认 4)→ `max_worker_processes` → backend 池 `2×(MaxConnections+max_wal_senders)` | `launcher.c:50`、`pmchild.c:100-104` |
| worker 崩了谁管 | postmaster 不重启(NEVER_RESTART),launcher 按订阅状态重拉 | `launcher.c:509` |
| walsender 是什么 | backend 在握手时特化的分支(与 apply worker 对偶) | `postmaster.c:3552`、`pmchild.c:98` |
| postmaster 死了怎样 | 全部孩子陪葬,实例崩溃恢复,launcher 重新扫描 | §5.3 |

---

## 9. 结尾:带走的产物与下一篇

带走三样:两条出生路径的源码走读(§2/§3,backend「连接进来」与 worker「注册出来」)、一张逐项差异表(§4,记 `isRegularBackend` 这一位就够了)、与 postmaster 的三层关系(§5:postmaster 管生死与预算,launcher 管人事)。

一句话收束:apply worker 和 backend 共享同一个「进程管理器」与同一把 PGPROC,**差异不在资源,在人生**——backend 的一生由一条连接定义,worker 的一生由一个订阅定义;所以前者的死亡语义是「断开」,后者的死亡语义是「换班」。

顺着读:三种 worker 的分工与协作(leader/tablesync/PAW)在[Worker 模型](./postgresql-logical-replication-worker-model/index.html);worker 的错误模型差异推到极限是什么样,在[apply worker 执行自治事务的五处适配](./postgresql-apply-worker-autonomous-transaction/index.html);worker 里跑的 DML 与客户端差在哪,在[apply 与客户端执行对照](./postgresql-apply-vs-client-dml/index.html)。
