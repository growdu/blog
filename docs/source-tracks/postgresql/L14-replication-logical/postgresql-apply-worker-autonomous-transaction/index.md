---
description: "apply worker 想执行自治事务(独立提交的审计、失败留痕、触发器自治写),五处要先适配:错误模型分层、借进程的路径、origin 进度与幂等键、退出清理、replica 角色语义。全部以 REL_18_7 源码为据。"
tldr: "apply worker 是错误即退出的 bg worker:自治失败变崩溃循环、重放重复写、借出的会话不继承 replica 角色。五处适配——错误分层、借进程、幂等键、退出清理、角色语义——逐处以 REL_18_7 源码为据拆开。"
difficulty: 4
---

# PostgreSQL 逻辑复制:apply worker 执行自治事务,要适配哪五处

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,apply worker 事务骨架与自治事务适配点分析,结合 PostgreSQL 18.7(REL_18_7)源码 | 2026-12-10 |

> 本文是「订阅端与并发 apply」分块的一篇,是[自治事务源码分析:为什么它只属于 backend](../../L05-access-transam/postgresql-autonomous-transaction/index.html) 的续篇——那篇回答「自治事务为什么只能是 backend 的」,这一篇回答「如果订阅端 apply worker 真要做,差在哪」。同分块相关前文:
>
> - [同一条 DML,订阅端 apply 和客户端执行差在哪](./postgresql-apply-vs-client-dml/index.html)——本文 §8 角色语义一节的前提
> - [Worker 模型](./postgresql-logical-replication-worker-model/index.html)——leader / tablesync / parallel 三种 worker 的分工
> - [并行 apply worker 代码分析](./postgresql-apply-parallel-worker-code-analysis/index.html)——本文 §3 提到的并行 apply 协议细节在那篇

## 0. 被重启吞掉的审计行

先看这个需求的现场。订阅端有一张资金表,用户要求:每次 apply 都往本地 `apply_audit` 表写一行流水——**而且 apply 事务回滚时这行流水必须留下来**(这正是[自治事务](../../L05-access-transam/postgresql-autonomous-transaction/index.html)篇的定义场景)。于是给订阅表挂了个 `ENABLE ALWAYS` 触发器,函数体里往审计表 INSERT。

跑起来之后发现三件事:

1. **发布端事务正常提交时,一切正常**——触发器开火,审计行落了。
2. **发布端某条数据触发订阅端约束冲突,apply 事务回滚**——审计行跟着一起蒸发,而且 worker 报错退出、postmaster 重启、从旧 LSN 重放同一事务、再次失败……审计表里什么都没有,日志里只有同一行报错在滚屏。
3. 有人试着在触发器里用 dblink 回环写审计,**成功留住了审计行**——但 apply 吞吐掉了一半,而且偶尔冒出 `deadlock detected`,worker 又进了重启循环。

这三个现象合起来就是本文的全部问题域:**apply worker 今天没有自治事务,而强行塞进去的每一种土办法,都会撞上 worker 的底层假设**。上一篇已经证明「同进程并行第二个事务」在 PG 的数据结构上放不下,自治必须借进程;这一篇沿着 worker 的源码把「借」的动作拆开,数出**五处必须适配的地方**——每一处都对应 worker.c 里一段具体代码。

**一句话主旨**:apply worker 的事务纪律是「一个远端事务一个本地事务、失败即弃即退、进度系于 origin 单指针」,自治事务的三要素(独立提交、失败可捕获、重放不重复)在这三条纪律上各撞一堵墙——错误模型、借进程路径、origin/幂等语义,再加退出清理与 replica 角色两处隐性假设;不补齐这五处,自治就是崩溃循环加重复数据的别称。

**读者起点**:读过事务生命周期篇(两台状态机)、本分块的 apply-vs-client-dml(worker 怎么执行一条 DML)、以及上一自治事务篇(PGPROC 单槽位论证)。**读完你能拿到**:apply worker 事务骨架的源码地图、五处适配点各自的「现状代码 → 差什么 → 怎么补」、一张判定哪些需求根本不需要自治的分流表。

---

## 1. 现状:apply worker 的事务骨架

先画准地形。apply worker 的事务纪律由四段代码共同钉死,后面每一处适配都要回到这四段。

### 1.1 入口:一条命装满一生

worker 的入口是标准的 bg worker 形态——`ApplyWorkerMain` 跑完主函数就 `proc_exit(0)`(`src/backend/replication/logical/worker.c:4851-4865`):

```c
// src/backend/replication/logical/worker.c:4851-4865
void
ApplyWorkerMain(Datum main_arg)
{
	int			worker_slot = DatumGetInt32(main_arg);

	InitializingApplyWorker = true;

	SetupApplyOrSyncWorker(worker_slot);

	InitializingApplyWorker = false;

	run_apply_worker();

	proc_exit(0);
}
```

没有「回到空闲等下一条命令」的循环包裹——`run_apply_worker` 返回即退场。而 apply 主循环的驱动是一个**单 socket 事件循环**:`walrcv_receive` 从 walsender 拉数据(`src/backend/replication/logical/worker.c:3661`),拉空了就 `WaitLatchOrSocket` 等这一个 fd(`src/backend/replication/logical/worker.c:3785-3788`):

```c
// src/backend/replication/logical/worker.c:3785-3788
		rc = WaitLatchOrSocket(MyLatch,
							   WL_SOCKET_READABLE | WL_LATCH_SET |
							   WL_TIMEOUT | WL_EXIT_ON_PM_DEATH,
							   fd, wait_time,
```

记住这个单 socket 形态,§4 借进程时它是第一个约束。

### 1.2 事务边界:远端消息驱动本地状态机

apply worker 不解析 SQL(那篇 DML 对照讲过),它的事务由 walsender 发来的 BEGIN/COMMIT 协议消息驱动。`apply_handle_begin` 只是记账(`src/backend/replication/logical/worker.c:1002-1019`):

```c
// src/backend/replication/logical/worker.c:1002-1019
apply_handle_begin(StringInfo s)
{
	LogicalRepBeginData begin_data;

	/* There must not be an active streaming transaction. */
	Assert(!TransactionIdIsValid(stream_xid));

	logicalrep_read_begin(s, &begin_data);
	set_apply_error_context_xact(begin_data.xid, begin_data.final_lsn);

	remote_final_lsn = begin_data.final_lsn;

	maybe_start_skipping_changes(begin_data.final_lsn);

	in_remote_transaction = true;

	pgstat_report_activity(STATE_RUNNING, NULL);
}
```

真正开事务在第一个变更落地前:`begin_replication_step` 看到「不在事务态」才调 `StartTransactionCommand`(`src/backend/replication/logical/worker.c:500-513`):

```c
// src/backend/replication/logical/worker.c:500-513
begin_replication_step(void)
{
	SetCurrentStatementStartTimestamp();

	if (!IsTransactionState())
	{
		StartTransactionCommand();
		maybe_reread_subscription();
	}

	PushActiveSnapshot(GetTransactionSnapshot());

	MemoryContextSwitchTo(ApplyMessageContext);
}
```

commit 侧是一处**要背下来的代码**——origin 的推进与事务提交是同一件事(`src/backend/replication/logical/worker.c:2275-2315`):

```c
// src/backend/replication/logical/worker.c:2289-2315
	if (IsTransactionState())
	{
		/*
		 * The transaction is either non-empty or skipped, so we clear the
		 * subskiplsn.
		 */
		clear_subscription_skip_lsn(commit_data->commit_lsn);

		/*
		 * Update origin state so we can restart streaming from correct
		 * position in case of crash.
		 */
		replorigin_session_origin_lsn = commit_data->end_lsn;
		replorigin_session_origin_timestamp = commit_data->committime;

		CommitTransactionCommand();

		if (IsTransactionBlock())
		{
			EndTransactionBlock(false);
			CommitTransactionCommand();
		}

		pgstat_report_stat(false);

		store_flush_position(commit_data->end_lsn, XactLastCommitEnd);
	}
```

注释原文就说白了:「Update origin state so we can **restart streaming from correct position in case of crash**」——`replorigin_session_origin_lsn` 写进事务上下文,随 `CommitTransactionCommand` 的 WAL 一并落盘,origin 与本地事务提交原子地绑在一起。**apply worker 的进度语义 = 它的事务语义**,这是 §6 幂等论证的地基。

### 1.3 错误路径:失败 = 事务弃掉 + 进度不推 + 进程退场

worker 对 ERROR 的处理在 `start_apply`(`src/backend/replication/logical/worker.c:4536-4549`):

```c
// src/backend/replication/logical/worker.c:4536-4549
/*
 * Common function to run the apply loop with error handling. Disable the
 * subscription, if necessary.
 *
 * Note that we don't handle FATAL errors which are probably because
 * of system resource error and are not repeatable.
 */
void
start_apply(XLogRecPtr origin_startpos)
{
	PG_TRY();
	{
		LogicalRepApplyLoop(origin_startpos);
	}
```

它的 `PG_CATCH` 是全文最重要的一段 catch(`src/backend/replication/logical/worker.c:4550-4574`):

```c
// src/backend/replication/logical/worker.c:4550-4574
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
```

catch 里干三件事。第一件 `replorigin_reset(0, (Datum) 0)`,注释原文「**Reset the origin state to prevent the advancement of origin progress if we fail to apply**. Otherwise, this will result in transaction loss as that transaction won't be sent again by the server」——失败时把 origin 进度**显式回退**,确保这条事务下次重放。

第二件 `AbortOutOfAnyTransaction()` 清栈;第三件 `PG_RE_THROW()` 把错误抛给 `BackgroundWorkerMain` 的 `sigsetjmp`,在 `proc_exit(1)` 处终结(worker.c 自己不退,退场交给 bg worker 的通用错误路径)。

**这三步就是 worker 的全部失败哲学:不吞、不修、不重试——弃掉事务、保住重放能力、把命还给 postmaster。** §5 的错误模型适配,改的就是这三步的粒度。

### 1.4 一个现成的「事务内有目的的控制流」样本:skip

worker 并非只会线性提交——`skip_lsn` 功能(`ALTER SUBSCRIPTION ... SKIP (lsn = ...)`)展示了它如何在**不落地任何变更**的前提下推进进度:`apply_handle_begin` 里 `maybe_start_skipping_changes` 记下要跳的事务(`src/backend/replication/logical/worker.c:4938-4951`):

```c
// src/backend/replication/logical/worker.c:4938-4951
maybe_start_skipping_changes(XLogRecPtr finish_lsn)
{
	Assert(!is_skipping_changes());
	Assert(!in_remote_transaction);
	Assert(!in_streamed_transaction);

	/*
	 * Quick return if it's not requested to skip this transaction. This
	 * function is called for every remote transaction and we assume that
	 * skipping the transaction is not used often.
	 */
	if (likely(XLogRecPtrIsInvalid(MySubscription->skiplsn) ||
			   MySubscription->skiplsn != finish_lsn))
		return;
```

然后 `apply_handle_commit_internal` 在跳过路径上**专门开一个空事务**来承载 origin 推进(§1.2 引文的 2277-2287:`if (!IsTransactionState()) StartTransactionCommand();`)。这个样本说明:worker 完全有能力「为事务之外的目的动用事务」,但它的做法是**把目的塞进 apply 事务本身**(空事务),而不是造第二个并行事务——这个取向本身就是内核对「worker 里要不要自治」的隐性回答。

---

## 2. 为什么「进程内自治」在 worker 里同样放不下

上一篇的铁律(单指针、单 ResourceOwner、单 PGPROC 槽位)对 worker 一字不差地成立——worker 也是进程,也一把 PGPROC。worker 还多一条自己的理由:**并行 apply 的协议把事务钉死在协作对里**。

并行 apply 时,leader 把流式事务发给 parallel apply worker(PAW)执行;远端子事务中止时,PAW 用**保存点**回放:先按远端 subxid 生成保存点名,再 `RollbackToSavepoint` + `CommitTransactionCommand`(`src/backend/replication/logical/applyparallelworker.c:1493-1504`):

```c
// src/backend/replication/logical/applyparallelworker.c:1493-1504
		for (i = list_length(subxactlist) - 1; i >= 0; i--)
		{
			TransactionId xid_tmp = lfirst_xid(list_nth_cell(subxactlist, i));

			if (xid_tmp == subxid)
			{
				RollbackToSavepoint(spname);
				CommitTransactionCommand();
				subxactlist = list_truncate(subxactlist, i);
				break;
			}
		}
```

而 leader 侧处理同一事件时根本不碰数据库事务——它截断的是**溢出文件**(`stream_abort_internal`,`src/backend/replication/logical/worker.c:1763-1770`):流式变更还没 apply,序列化在临时文件里,回滚 = 删文件。

这两段合起来读:apply 侧的「事务嵌套」已经精确到「远端一个 subxid ↔ 本地一个保存点」的映射,PAW 的事务栈与 leader 的锁协议(`pa_lock_stream`/`pa_unlock_stream`,见 stream abort 处理里的注释)交织成一张网。在这张网里再塞一层「独立提交的第二个事务」,等于往锁协议里加一个所有参与者都不认识的第四方。所以即便只看并行 apply 这一个子系统,「worker 内自治」也不是「加个调用」的事——**任何自治方案都必须发生在 leader 的 apply 事务之外**,这是 §4 借进程两条路的共同前提。

---

## 3. 适配点一:错误模型——自治失败必须与 apply 失败分家

现状是 §1.3 的三步哲学:任何 ERROR 都走 `replorigin_reset → AbortOutOfAnyTransaction → PG_RE_THROW → proc_exit(1)`。自治事务的定义里恰恰包含「**预期会失败、失败由调用方处理**」——审计表满了、自治会话被死锁检测器选中、约束冲突,这些在 backend 里是 `BEGIN...EXCEPTION` 能接住的日常。

在 worker 现状下,这些失败会发生什么:

1. 自治调用(比如触发器里的 dblink 同步写)抛 ERROR;
2. ERROR 在 apply 事务里冒泡 → 整个 apply 事务回滚(**包括业务数据**——自治的初衷是「业务失败不影响」,现在是「自治失败连累业务」);
3. `replorigin_reset` 把进度退回 → worker 退出 → postmaster 重启 → **重放同一事务 → 自治调用再次失败** → 崩溃循环。

适配什么:**给自治调用划定错误域**。两条现成机制可选:

- **用户态(推荐)**:自治调用包在 PL/pgSQL 的 `BEGIN...EXCEPTION WHEN OTHERS THEN` 里——PL 的异常块底层是子事务,ERROR 被子事务回滚吸收,apply 事务继续。这条今天就能用,不需要动内核;代价是每次自治调用多一对子事务。
- **内核态**:如果做内核级自治,`start_apply` 的 PG_CATCH 必须能区分「自治域错误」与「apply 域错误」——比如错误上报时带独立 errcode 段,catch 里按域分流:自治域 → 记日志、继续循环;apply 域 → 走原三步。这一改动不动状态机,动的是错误分类。

注意一个反方向的坑:自治失败被接住**不等于**自治成功——catch 之后审计行没写进去,得有降级路径(§7 的清单里有)。

---

## 4. 适配点二:借进程的两条路,各自的工程账

自治必须借进程(上一篇的结论)。在 apply worker 里,「借」有两条现实路径,代价结构完全不同。

### 4.1 路线 A:libpq 回环(dblink 式)

有一个容易被忽略的事实:**apply worker 进程里本来就有 libpq**。它与 walsender 的连接就是 libpq 实现的——worker 启动时动态加载 libpq 封装模块(`src/backend/replication/logical/worker.c:4836-4839`):

```c
// src/backend/replication/logical/worker.c:4836-4839
	/* Load the libpq-specific functions */
	load_file("libpqwalreceiver", false);

	InitializeLogRepWorker();
```

`libpqwalreceiver`(`src/backend/replication/libpqwalreceiver/libpqwalreceiver.c`)就是包着 libpq 客户端库的扩展。所以「apply worker 里开一条到本机的第二条 libpq 连接」**不缺库、不缺能力**——用户触发器里调 `dblink_exec` 今天就是这么跑的。缺的是三件工程:

1. **第二个 socket 进不了等待循环**。§1.1 的 `WaitLatchOrSocket` 只等 walsender 一个 fd;自治连接若用同步 `dblink_exec`,整个 apply 循环阻塞在它的 socket 上——walsender 的数据堆在内核缓冲区,feedback 停发,`wal_receiver_timeout` 一到,walsender 判定接收端失联。要工程化,得把自治连接的 fd 并进 apply 循环的等待集合(异步 `PQconnectStart` + `PQsendQuery`,空闲片轮询)——这是对 §1.1 那段循环结构的实质改动。
2. **凭据**。worker 以订阅属主身份连库(`BackgroundWorkerInitializeConnectionByOid`,`src/backend/replication/logical/worker.c:4706-4708`),走的是进程内直连,不需要口令;回环 libpq 是真客户端认证,得配 trust/pg_hba 或口令文件——安全面多一块。
3. **锁的镜像**。回环会话是另一把 PGPROC,apply 事务持有的行锁对它全可见(§0 现场三的 `deadlock detected` 就是这么来的);自治写必须只碰 apply 事务没碰过的表。

### 4.2 路线 B:动态 bg worker(pg_background 式)

另一条路是让 worker 临时**再雇一个 worker**:注册动态后台进程,把 SQL 塞给它执行、收结果。这条路的基础设施 apply 体系全都在用——PAW 自己就是这么被拉起来的:leader 调 `pa_launch_parallel_worker`(`src/backend/replication/logical/applyparallelworker.c:438-444`),经 `logicalrep_worker_launch`(`src/backend/replication/logical/launcher.c:310`)走到注册原语(`src/backend/replication/logical/launcher.c:509-513`):

```c
// src/backend/replication/logical/launcher.c:509-513
	bgw.bgw_restart_time = BGW_NEVER_RESTART;
	bgw.bgw_notify_pid = MyProcPid;
	bgw.bgw_main_arg = Int32GetDatum(slot);

	if (!RegisterDynamicBackgroundWorker(&bgw, &bgw_handle))
```

顺带注意 `BGW_NEVER_RESTART`:apply 体系的 worker 都是「死了不自动重启」,重拉是上层逻辑的显式决定——自治 worker 若走这条路,重启策略要自己定。链路的终点是 `RegisterDynamicBackgroundWorker`(`src/backend/postmaster/bgworker.c:1046`),**一个 bg worker 注册另一个动态 worker,apply 体系天天在做**(PAW 就是这么来的),所以路线 B 的原语是现成的。**一个 bg worker 注册另一个动态 worker,apply 体系天天在做**(PAW 就是这么来的),所以路线 B 的原语是现成的。工程账:

1. **协议**:要自己实现命令/结果的 DSM 队列往返(pg_background 的做法),worker 没有现成的 RPC;
2. **预算**:动态 worker 从 `max_worker_processes` 扣槽位,订阅级自治频率高时槽位被吃穿,而 `max_worker_processes` 是启动期定死的;
3. **收尸**:apply worker 自己一死(它是会被 SIGTERM 打死的——信号处理 `pqsignal(SIGTERM, die)`,`src/backend/replication/logical/worker.c:4822-4825`),它雇的自治 worker 变成 postmaster 视角下的孤儿注册项,谁来清理、清理时序,都要显式设计——PAW 有完整的 `logicalrep_worker_detach` 协议可以参考,自治 worker 得自己写一份。

### 4.3 对比与取舍

| | 路线 A(libpq 回环) | 路线 B(动态 worker) |
| --- | --- | --- |
| 代码可在哪层 | 用户态(触发器里 dblink)+ 内核态(改等待循环) | 只能内核态/扩展态 |
| 阻塞影响 | 同步会停 apply;异步要改事件循环 | leader 不阻塞(等结果时才阻塞) |
| 进程预算 | `max_connections` | `max_worker_processes` |
| 失败传播 | ERROR 顺着调用栈回来,可 catch | 进程级,要靠队列回传错误 |
| 适用场景 | 低频、可降级的审计类 | 高频、结构化的自治任务队列 |

对绝大多数「审计/留痕」需求,用户态路线 A(触发器 + dblink + EXCEPTION + 幂等键)是唯一不需要动内核的完整方案;路线 B 更像为「订阅端执行用户自定义自治任务队列」这种产品级需求准备的。

---

## 5. 适配点三:origin 进度与幂等——自治提交绝不能携带进度,且必须可重放

这是五处里**语义最深**的一处,由三条源码事实共同钉死:

1. **origin 推进与 apply 提交原子绑定**(§1.2 的 2289-2315:`replorigin_session_origin_lsn = commit_data->end_lsn` 随 `CommitTransactionCommand` 落盘);
2. **失败时进度显式回退**(§1.3:`replorigin_reset`,注释「prevent the advancement of origin progress」);
3. **重启从 origin 进度重放**(worker 启动时 `origin_startpos = replorigin_session_get_progress(false)`,`src/backend/replication/logical/worker.c:4610-4617`,walsender 从这里续流)。

合起来的推论:**apply 事务一旦最终失败,同一批变更必然被重放**。自治事务若在这段窗口里提交过,它的副作用就会执行两次。假设「审计行」没有幂等键:第一次重放写一行,失败,worker 重启,重放又写一行——审计表翻倍。

适配两条铁律:

- **自治提交不携带进度**。origin 只能随 apply 事务推进;自治会话里绝不碰 `replorigin_session_origin_lsn`,更不能在自治连接里执行任何推进 replication origin 的操作——否则订阅端会出现「进度走了、数据没落」的丢事务,那比崩溃循环严重一个量级。worker 自己的失败路径对这一点的谨慎(`replorigin_reset` 的存在)就是这条铁律的注释。
- **自治写必须带幂等键**。键就用「订阅身份 + 远端事务坐标」:origin id + `remote_final_lsn`(begin 消息里就有,§1.2 的 1012 行)。审计表 `UNIQUE (subid, remote_lsn)` + `INSERT ... ON CONFLICT DO NOTHING`,重放自然去重。skip 功能(§1.4)已经证明了远端事务坐标(`final_lsn`)在 apply 侧是稳定可用的标识。

---

## 6. 适配点四:退出与重启路径要清场

worker 的死法有三种:ERROR(→ proc_exit(1))、SIGTERM(`die`)、正常收尾(proc_exit(0))。三种都发生在「自治会话可能还开着」的时刻。现状代码里**没有任何一处**知道自治会话的存在——`DisableSubscriptionAndExit` 的清理清单是:错误上报、`AbortOutOfAnyTransaction`、`FlushErrorState`(`src/backend/replication/logical/worker.c:4872-4884`),全是本地事务栈的清场。

适配什么:在 worker 的三条退场路径上都加「自治会话清算」——回环连接要关闭(未提交的自治事务回滚),动态自治 worker 要终止并确认注册项回收。这不是锦上添花:路线 B 里忘了收尸的自治 worker 会在 postmaster 的 worker 池里占着槽位,直到下次全库重启;路线 A 里挂着的连接会让对端 backend 一直挂着 idle 会话。对照 §4.2 的第 3 条,这份清算清单就是「收尸协议」。

---

## 7. 适配点五:replica 角色语义不会跟着借出去

这是最隐蔽的一处。apply worker 启动时把会话角色钉成 replica(`src/backend/replication/logical/worker.c:4696-4708`):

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

`session_replication_role = replica` 是**会话 GUC**——它随 apply 事务生效,但**不随借出去的进程生效**。回环会话、动态 worker 会话都是全新会话,GUC 回到默认 `origin`。后果:订阅表上那些 `ENABLE REPLICA`/`ENABLE ALWAYS` 触发器,在 apply 事务里开火(前文 DML 对照篇讲过这道闸门),在自治会话里**按普通会话点火**——`ENABLE REPLICA` 触发器直接不跑,同一个业务动作在两条会话里触发器行为不一致。

适配什么:自治会话初始化时**显式复刻 worker 的会话环境**,至少三件:`session_replication_role = replica`(语义一致)、`search_path`(自治会话默认空搜索路径——apply worker 自己执行 DML 不走解析所以没这问题,自治会话里跑 SQL/函数会撞上 DML 对照篇那个 `no schema has been selected` 现场)、以及身份(以订阅属主还是表属主连接,RLS 与权限面完全不同)。

---

## 8. 分流:哪些「看起来要自治」的需求其实不需要

写适配清单之前先分流——上一自治事务篇的判据在订阅端同样成立,而且 worker 语境下还能再砍掉一批:

| 需求 | 要不要自治 | 正解 |
| --- | --- | --- |
| apply 失败留痕 | ❌ 不需要 | worker 已有失败上报(`pgstat_report_subscription_error`)+ 日志;要落表的话在监控侧消费日志,别在 worker 里做 |
| 触发器想独立写审计 | ✅ 真自治 | §3-§7 全套:用户态 = 触发器内 dblink + EXCEPTION + 幂等键 |
| 冲突登记/人工介入队列 | ⚠️ 半自治 | 冲突本身会终止 apply 事务——登记表若在 apply 事务里写必被回滚;要么消费日志,要么走自治全套 |
| 订阅端反查/回写发布端 | ❌ 不是自治 | 这是「另一个连接干活」,worker 里任何 libpq 出连都不经过本地事务,与自治无关 |
| 想跳过某条毒事务 | ❌ 已有 | `ALTER SUBSCRIPTION ... SKIP (lsn ...)`(§1.4) |

---

## 9. 实践清单

**今天就想用(不动内核)**

1. 触发器函数体:`PERFORM dblink_exec('audit_conn', format(...))` 外包 `BEGIN...EXCEPTION WHEN OTHERS THEN NULL`(§3 错误域);
2. 审计表 `UNIQUE (subid, remote_lsn)`,写入带 `ON CONFLICT DO NOTHING`(§5 幂等键;`subid`/`remote_lsn` 从触发器里 `current_setting('...')` 或由 apply 侧传参获得);
3. 自治会话连接串:`connect_timeout` + 只碰 apply 事务不碰的表(§4.1 锁镜像);
4. 命名连接复用,别每行触发都建连(§4.1 预算);
5. 记住会话环境差异:自治会话里 `session_replication_role` 回到 origin,`ENABLE REPLICA` 触发器不再开火,需要的话显式 SET(§7)。

**要做内核级自治(设计稿)**

1. `start_apply` 的 PG_CATCH 按错误域分流(§3);
2. 自治通道选型:回环改等待循环 vs 动态 worker 协议(§4),槽位/连接预算进容量文档;
3. 自治提交不携带 origin 进度,写进设计约束第一条(§5);
4. 三条退场路径加自治会话清算(§6);
5. 自治会话环境复刻:replica 角色、search_path、身份(§7)。

---

## 10. 核心机制总结

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| worker 的事务边界谁驱动 | 远端 BEGIN/COMMIT 消息;首个变更前 `StartTransactionCommand` | `src/backend/replication/logical/worker.c:1002-1019`、`src/backend/replication/logical/worker.c:499-513` |
| 进度怎么走 | origin 推进与 apply 提交原子绑定 | `src/backend/replication/logical/worker.c:2289-2315` |
| 失败哲学 | 不吞不修不重试:reset 进度、弃事务、退场重启 | `src/backend/replication/logical/worker.c:4550-4574` |
| 进程里有 libpq 吗 | 有,动态加载 `libpqwalreceiver` | `src/backend/replication/logical/worker.c:4836-4839` |
| 能再雇 worker 吗 | PAW 就是这么拉起的:`RegisterDynamicBackgroundWorker` | `src/backend/replication/logical/applyparallelworker.c:438-443`、`src/backend/replication/logical/launcher.c:509-513` |
| 为什么自治失败会崩循环 | ERROR 一律 `PG_RE_THROW` → `proc_exit(1)` → 重启重放 | `src/backend/postmaster/bgworker.c:783-811` |
| 重放会不会重复自治写 | 会,除非幂等键 | 进度回退 `replorigin_reset`(worker.c:4558)+ 重启续流 `replorigin_session_get_progress`(worker.c:4616) |
| 自治会话继承 replica 角色吗 | 不继承——`session_replication_role` 是会话 GUC | `src/backend/replication/logical/worker.c:4696-4708` |
| 并行 apply 里能自治吗 | 不能:远端 subxid ↔ 本地保存点已成映射,协议不容第四方 | `src/backend/replication/logical/applyparallelworker.c:1493-1504` |

---

## 11. 结尾:带走的产物与下一篇

带走三样:worker 事务骨架的源码地图(§1,四段代码构成它全部纪律)、五处适配点各自的「现状 → 差什么 → 怎么补」(§3-§7)、一张分流表(§8,先确认你到底要不要自治)。

一句话收束:apply worker 的自治事务不是「在 worker 里调一个函数」,而是**把 backend 会话的那套失败语义、身份语义、进度纪律,逐一移植到一条错误即退出的进程纪律旁边**——五处适配做完之前,每一行「自治」代码都是未来的崩溃循环日志。也正因此,§8 的分流表比适配清单更重要:大多数需求,在 worker 的既有纪律里本来就有答案。

顺着读:[并行 apply worker 代码分析](./postgresql-apply-parallel-worker-code-analysis/index.html)展开本文 §2 提到的锁协议与保存点映射;[Worker 模型](./postgresql-logical-replication-worker-model/index.html)补齐 leader/tablesync/PAW 的完整分工;自治事务的架构面(为什么只能是借进程)回到[自治事务源码分析](../../L05-access-transam/postgresql-autonomous-transaction/index.html)。
