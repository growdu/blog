---
description: "apply worker 想执行自治事务(独立提交的审计、失败留痕、触发器自治写),五处要先适配:错误模型分层、借进程的路径、origin 进度与幂等键、退出清理、replica 角色语义。全部以 REL_18_7 源码为据。"
tldr: "apply worker 是错误即退出的 bg worker:自治失败变崩溃循环、重放重复写、借出的会话不继承 replica 角色。五处适配——错误分层、借进程、幂等键、退出清理、角色语义——逐处以 REL_18_7 源码为据拆开。"
difficulty: 4
---

# Apply Worker：自治事务五处适配

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,apply worker 事务骨架与自治事务适配点分析,结合 PostgreSQL 18.7(REL_18_7)源码 | 2026-12-10 |
| growdu | 2026-12-24 复查重写至深稿基准：补两阶段 prepared 与子事务错误域的源码走读，新增生命周期、prepared 状态机、错误路径三张图，借进程与退场两条链各补收尸协议，全部锚点按 REL_18_7 重核 | 2026-12-24 |

> 本文是「订阅端与并发 apply」分块的一篇,是[自治事务源码分析:为什么它只属于 backend](../../L05-access-transam/postgresql-autonomous-transaction/index.html) 的续篇——那篇回答「自治事务为什么只能是 backend 的」,这一篇回答「如果订阅端 apply worker 真要做,差在哪」。同分块相关前文:
>
> - [同一条 DML,订阅端 apply 和客户端执行差在哪](./postgresql-apply-vs-client-dml/index.html)——本文 §9 角色语义一节的前提
> - [Worker 模型](./postgresql-logical-replication-worker-model/index.html)——leader / tablesync / parallel 三种 worker 的分工
> - [并行 apply worker 代码分析](./postgresql-apply-parallel-worker-code-analysis/index.html)——本文 §4 提到的并行 apply 协议细节在那篇

## 1. 先把问题钉死：三句纪律对三句自治

apply worker 的事务纪律，源码里能读成三句话：一个远端事务对应一个本地事务；失败就弃掉事务退出进程；进度与本地提交绑在同一根 origin 指针上。

自治事务要的也是三句话：一段写操作独立提交，不影响外围事务；它的失败可以被调用方接住；重放时副作用不重复。

三句对三句，没有一句碰得上。上一篇（L05）已经证明「同进程并行第二个事务」在 PGPROC 的单槽位上放不下，自治必须借进程；这一篇沿着 worker 的源码把「借」的动作拆开，数出五处必须适配的地方——错误模型、借进程路径、origin 与幂等、退场清理、replica 角色。每一处都对应一段能当场核对的代码。

**一句话主旨**：apply worker 的纪律是「远端事务驱动本地状态机、失败即弃即退、进度系于 origin 单指针」，自治事务的三要素在这三句上每一条都有冲突。

**读者起点**：读过事务生命周期篇（两台状态机）、apply-vs-client-dml（worker 怎么执行一条 DML）、上一自治事务篇（PGPROC 单槽位论证）。读完拿到：apply 事务骨架的源码地图、worker 里唯一活过单次事务的事务态（两阶段 prepared）、五处适配点各自的「现状代码 → 差什么 → 怎么补」，以及一张分流表。

---

## 2. 现状骨架：apply 事务的一生

### 2.1 入口：一条命装满一生

worker 的入口是标准的 bg worker 形态——`ApplyWorkerMain` 跑完主函数就 `proc_exit(0)`(`src/backend/replication/logical/worker.c:ApplyWorkerMain`):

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

没有「回到空闲等下一条命令」的循环——`run_apply_worker` 返回即退场。

主循环是单 socket 事件循环:`walrcv_receive` 从 walsender 拉数据(`LogicalRepApplyLoop()`),拉空了就守着这一个 fd 等(`src/backend/replication/logical/worker.c:LogicalRepApplyLoop`):

```c
// src/backend/replication/logical/worker.c:3785-3788
		rc = WaitLatchOrSocket(MyLatch,
							   WL_SOCKET_READABLE | WL_LATCH_SET |
							   WL_TIMEOUT | WL_EXIT_ON_PM_DEATH,
							   fd, wait_time,
```

记住这个单 socket 形态,§6 借进程时它是第一个约束。

### 2.2 消息驱动的事务状态机

apply worker 不解析 SQL(DML 对照篇讲过),它的事务由 walsender 发来的 BEGIN/COMMIT 协议消息驱动。`apply_handle_begin` 只是记账(`src/backend/replication/logical/worker.c:apply_handle_begin`):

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

真正开事务在第一条变更落地前:`begin_replication_step` 看到「不在事务态」才调 `StartTransactionCommand`(`src/backend/replication/logical/worker.c:begin_replication_step`):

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

### 2.3 提交即进度

commit 侧是全文最该背下来的一段——origin 的推进与事务提交是同一个动作(`src/backend/replication/logical/worker.c:apply_handle_commit_internal`):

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

注释原文就说白了:「Update origin state so we can **restart streaming from correct position in case of crash**」。`replorigin_session_origin_lsn` 写进事务上下文,随 `CommitTransactionCommand` 的 WAL 一并落盘——origin 与本地提交原子绑定。

apply worker 的进度语义就是它的事务语义。这是 §7 幂等论证的地基。

### 2.4 失败三步哲学

worker 对 ERROR 的处理在 `start_apply`(`src/backend/replication/logical/worker.c:start_apply`):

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

它的 `PG_CATCH` 是整篇最重要的一段 catch(`src/backend/replication/logical/worker.c:start_apply`):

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

catch 里干三件事。`replorigin_reset` 把 origin 进度显式回退,保证这条事务下次重放;`AbortOutOfAnyTransaction` 清掉事务栈。

`PG_RE_THROW` 把错误交给 `BackgroundWorkerMain` 的 `sigsetjmp`,在 `proc_exit(1)` 处终结(`src/backend/postmaster/bgworker.c:BackgroundWorkerMain`)。

不吞、不修、不重试——弃掉事务、保住重放能力、退场交给 bg worker 的通用错误路径。§5 的错误模型适配,改的就是这三步的粒度。

### 2.5 生命周期

把 §2.1–§2.4 连起来,apply 事务的一生是一条直线:

```mermaid
flowchart LR
  subgraph MSG["远端消息(walsender)"]
    M1["BEGIN<br/>xid + final_lsn"]
    M2["INSERT / UPDATE / DELETE"]
    M3["COMMIT<br/>commit_lsn + end_lsn"]
  end
  subgraph AW["apply worker(单事务态)"]
    S0["空闲<br/>非事务态"]
    S1["apply_handle_begin<br/>记账 + 记下 final_lsn"]
    S2["首条变更前<br/>begin_replication_step<br/>StartTransactionCommand"]
    S3["apply 事务执行中<br/>session_replication_role=replica"]
    S4["apply_handle_commit_internal<br/>origin_lsn = end_lsn"]
    S5["CommitTransactionCommand<br/>origin 进度随 WAL 落盘"]
    S6["store_flush_position<br/>反馈 flush 位置"]
  end

  M1 --> S1 --> S2
  M2 --> S2 --> S3
  M3 --> S4 --> S5 --> S6
  S0 -.-> S1
```

---

## 3. 已经存在的第二个事务态：两阶段 prepared

「事务活不过一个协议事务」这个说法有一处例外:two_phase。订阅开了 `two_phase = on`,远端事务会在 PREPARE 消息处停在 prepared 态,等 COMMIT PREPARED / ROLLBACK PREPARED 到了才终结。这个态能活过任意多次事件循环,甚至活过 worker 重启。

开关本身是三态的:PENDING 到 ENABLED 要等所有 tablesync 就绪,worker 在主循环开跑前检测 `AllTablesyncsReady` 并调 `UpdateTwoPhaseState` 完成切换(`src/backend/replication/logical/worker.c:run_apply_worker`)。

PREPARE 到达时,worker 用 `PrepareTransactionBlock(gid)` 把本地事务留在 prepared 态(`src/backend/replication/logical/worker.c:apply_handle_prepare_internal`):

```c
// src/backend/replication/logical/worker.c:1095-1113
	/*
	 * BeginTransactionBlock is necessary to balance the EndTransactionBlock
	 * called within the PrepareTransactionBlock below.
	 */
	if (!IsTransactionBlock())
	{
		BeginTransactionBlock();
		CommitTransactionCommand(); /* Completes the preceding Begin command. */
	}

	/*
	 * Update origin state so we can restart streaming from correct position
	 * in case of crash.
	 */
	replorigin_session_origin_lsn = prepare_data->end_lsn;
	replorigin_session_origin_timestamp = prepare_data->prepare_time;

	PrepareTransactionBlock(gid);
}
```

两处细节值得读。其一,GID 不用发布端发来的那份——文件头注释(`src/backend/replication/logical/worker.c`)写明,多个订阅指向同一发布节点时共用 GID 会死锁,所以 worker 自己拼。

其二,空事务也照样 prepare(`src/backend/replication/logical/worker.c:apply_handle_prepare` 的注释),因为到了 COMMIT PREPARED 时刻已经说不清当初是否跳过过。

COMMIT PREPARED 到达时终结(`src/backend/replication/logical/worker.c:apply_handle_commit_prepared`):

```c
// src/backend/replication/logical/worker.c:1203-1218
	begin_replication_step();

	/*
	 * Update origin state so we can restart streaming from correct position
	 * in case of crash.
	 */
	replorigin_session_origin_lsn = prepare_data.end_lsn;
	replorigin_session_origin_timestamp = prepare_data.commit_time;

	FinishPreparedTransaction(gid, true);
	end_replication_step();
	CommitTransactionCommand();
	pgstat_report_stat(false);

	store_flush_position(prepare_data.end_lsn, XactLastCommitEnd);
	in_remote_transaction = false;
```

ROLLBACK PREPARED 带一步防御:本地根本没收到过 prepare 时直接跳过(`src/backend/replication/logical/worker.c:apply_handle_rollback_prepared`):

```c
// src/backend/replication/logical/worker.c:1257-1274
	if (LookupGXact(gid, rollback_data.prepare_end_lsn,
					rollback_data.prepare_time))
	{
		/*
		 * Update origin state so we can restart streaming from correct
		 * position in case of crash.
		 */
		replorigin_session_origin_lsn = rollback_data.rollback_end_lsn;
		replorigin_session_origin_timestamp = rollback_data.rollback_time;

		/* There is no transaction when ABORT/ROLLBACK PREPARED is called */
		begin_replication_step();
		FinishPreparedTransaction(gid, false);
		end_replication_step();
		CommitTransactionCommand();

		clear_subscription_skip_lsn(rollback_data.rollback_end_lsn);
	}
```

`LookupGXact` 查的是共享内存里的全局事务表,查不到就整段跳过(`src/backend/access/transam/twophase.c:LookupGXact`)。这个防御对应一个真实场景:prepare 发生在 walsender 一致点之前,或 two_phase 还没启用时。

prepared 态存在哪?在共享内存的 GlobalTransaction 结构里,checkpoint 后落盘到 pg_twophase 目录,字段 `ondisk` / `inredo` 标明状态体在哪(`src/backend/access/transam/twophase.c:GlobalTransactionData`)——worker 进程死了它也在。

终结时按 GID 锁定全局事务、读回状态数据再执行提交或回滚(`src/backend/access/transam/twophase.c:FinishPreparedTransaction`)。

prepared 态的身份就是那个 GID。拼装规则在(`src/backend/access/transam/twophase.c:TwoPhaseTransactionGid`):

```c
// src/backend/access/transam/twophase.c:2723-2734
void
TwoPhaseTransactionGid(Oid subid, TransactionId xid, char *gid_res, int szgid)
{
	Assert(OidIsValid(subid));

	if (!TransactionIdIsValid(xid))
		ereport(ERROR,
				(errcode(ERRCODE_PROTOCOL_VIOLATION),
				 errmsg_internal("invalid two-phase transaction ID")));

	snprintf(gid_res, szgid, "pg_gid_%u_%u", subid, xid);
}
```

对本文的意义:worker 里唯一活过单次 apply 事务的事务态,是内核自己造的——它不靠第二个会话,靠「把事务留在 prepared 态 + 全局身份 + 共享内存与落盘文件」。这个形态给后面的设计指了两条路:跨消息的状态可以放进 prepared 态那样的容器;自治写的幂等键可以直接借 GID 的拼装规则(§7)。

```mermaid
flowchart TB
  T0["普通路径<br/>BEGIN → 变更 → COMMIT<br/>origin 绑定提交"]
  T1["PREPARE 消息<br/>prepare_lsn 校验"]
  T2["本地事务置于 prepared<br/>PrepareTransactionBlock(gid)"]
  T3["prepared 态存活<br/>共享内存 + pg_twophase"]
  T4["COMMIT PREPARED<br/>FinishPreparedTransaction(gid, true)"]
  T5["ROLLBACK PREPARED<br/>FinishPreparedTransaction(gid, false)"]
  T6["LookupGXact 查无此 GID<br/>整段跳过 rollback"]
  CR["worker 崩溃重启<br/>从 origin 进度重放"]

  T0 --> T1 --> T2 --> T3
  T3 -->|"远端提交"| T4
  T3 -->|"远端中止"| T5
  T5 -.->|"GID 查不到"| T6
  T3 -.->|"进程死,态还在"| CR
  CR -.->|"两阶段消息继续到齐"| T3
```

---

## 4. 进程内自治仍然放不下：并行 apply 的钉子

L05 的铁律(单指针、单 ResourceOwner、单 PGPROC 槽位)对 worker 一字不差地成立——worker 也是进程,也一把 PGPROC。worker 还多一条自己的理由:并行 apply 的协议把事务钉死在协作对里。

并行 apply 时,leader 把流式事务发给 parallel apply worker(PAW)执行;远端子事务中止时,PAW 用保存点回放。

先按远端 subxid 生成保存点名,再 `RollbackToSavepoint` + `CommitTransactionCommand`(`src/backend/replication/logical/applyparallelworker.c:pa_stream_abort`):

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

而 leader 侧处理同一事件时根本不碰数据库事务——它截断的是溢出文件(`src/backend/replication/logical/worker.c:stream_abort_internal`):流式变更还没 apply,序列化在临时文件里,回滚 = 删文件。

这两段合起来读:apply 侧的「事务嵌套」已经精确到「远端一个 subxid ↔ 本地一个保存点」的映射,PAW 的事务栈与 leader 的锁协议(`pa_lock_stream`/`pa_unlock_stream`)交织成一张网。

在这张网里再塞一层独立提交的第二个事务,等于往锁协议里加一个所有参与者都不认识的第四方。所以任何自治方案都必须发生在 leader 的 apply 事务之外——这是 §6 两条借进程路的共同前提。

---

## 5. 适配点一：错误模型——自治失败必须与 apply 失败分家

现状是 §2.4 的三步哲学。自治事务的定义里恰恰包含「预期会失败、失败由调用方处理」——审计表满了、自治会话被死锁检测器选中、约束冲突,这些在 backend 里是 BEGIN...EXCEPTION 能接住的日常。

放到 worker 现状下,一次自治失败会连锁成这样:

1. 自治调用(比如触发器里的 dblink 同步写)抛 ERROR;
2. ERROR 在 apply 事务里冒泡,整个事务回滚——包括业务数据;自治的初衷是「业务失败不影响」,现在是「自治失败连累业务」;
3. `replorigin_reset` 把进度退回,worker 退出,重启后重放同一事务,自治调用再次失败——崩溃循环。

适配什么:给自治调用划出错误域。用户态今天就有现成机制——PL/pgSQL 的 `EXCEPTION` 块。它的底层不是新发明,就是内部子事务:进块先 `BeginInternalSubTransaction`(`exec_stmt_block()`),出错走 PG_CATCH(`src/pl/plpgsql/src/pl_exec.c:exec_stmt_block`):

```c
// src/pl/plpgsql/src/pl_exec.c:1842-1857
		PG_CATCH();
		{
			ErrorData  *edata;
			ListCell   *e;

			estate->err_text = gettext_noop("during exception cleanup");

			/* Save error info in our stmt_mcontext */
			MemoryContextSwitchTo(stmt_mcontext);
			edata = CopyErrorData();
			FlushErrorState();

			/* Abort the inner transaction */
			RollbackAndReleaseCurrentSubTransaction();
			MemoryContextSwitchTo(oldcontext);
			CurrentResourceOwner = oldowner;
```

`RollbackAndReleaseCurrentSubTransaction` 只回滚子事务这一层,apply 事务继续跑。这就是「触发器里包一层 EXCEPTION」能接住自治失败的全部原理——不需要动内核。

代价是每次自治调用一对子事务的固定开销。子事务不只是栈上多一个节点:`PushTransaction` 要从 TopTransactionContext 分配状态节点、递增全局子事务计数、开新的 GUC 嵌套层(`src/backend/access/transam/xact.c:PushTransaction`)。

计数上限 2^32-1,超限直接报错(`src/backend/access/transam/xact.c:PushTransaction`)。高频触发的审计场景要把这笔账算进容量规划。

还有一层要认清:worker 的兜底 catch 会把子事务栈整个清掉。`AbortOutOfAnyTransaction` 的契约注释(`src/backend/access/transam/xact.c:AbortOutOfAnyTransaction`):

```c
// src/backend/access/transam/xact.c:4875-4885
/*
 *	AbortOutOfAnyTransaction
 *
 *	This routine is provided for error recovery purposes.  It aborts any
 *	active transaction or transaction block, leaving the system in a known
 *	idle state.
 */
void
AbortOutOfAnyTransaction(void)
{
	TransactionState s = CurrentTransactionState;
```

「aborts any active transaction or transaction block」——它挨层弹栈,子事务的六种 blockState 各有分支,弹完一层继续弹父层(`src/backend/access/transam/xact.c:AbortOutOfAnyTransaction`)。

也就是说:只要 ERROR 逃出了自治的错误域,§2.4 的三步一步不少,子事务里留不住任何东西。错误域必须在 ERROR 到达 `start_apply` 之前关住它。

内核态方案是给 `start_apply` 的 PG_CATCH 按域分流:自治域错误记日志、继续循环;apply 域错误走原三步。这不动状态机,动的是错误分类——比如给自治调用约定独立的 errcode 段。

注意一个反方向的坑:自治失败被接住不等于自治成功——catch 之后审计行没写进去,得有降级路径(§11 清单里有)。

```mermaid
flowchart TB
  E0["apply 路径上的 ERROR<br/>触发器 / 约束 / 死锁"]
  E1{"错误域在哪"}
  E2["自治域:PL EXCEPTION 吸收<br/>RollbackAndReleaseCurrentSubTransaction"]
  E3["apply 域:start_apply PG_CATCH<br/>replorigin_reset(0, 0)<br/>进度显式回退"]
  E4{"disableonerr?"}
  E5["DisableSubscriptionAndExit<br/>弃事务 + 停订阅 + 退出"]
  E6["AbortOutOfAnyTransaction<br/>子事务栈一并清空"]
  E7["PG_RE_THROW → bgworker sigsetjmp<br/>proc_exit(1)"]
  E8["launcher 重拉<br/>限流 wal_retrieve_retry_interval"]
  E9["从 origin_startpos 重放<br/>同一事务再来一遍"]

  E0 --> E1
  E1 -->|"自治域"| E2 --> GO["apply 事务继续"]
  E1 -->|"apply 域"| E3 --> E4
  E4 -->|"on"| E5
  E4 -->|"off"| E6 --> E7 --> E8 -.-> E9
```

---

## 6. 适配点二：借进程的两条路，各自的工程账

自治必须借进程(上一篇的结论)。在 apply worker 里,「借」有两条现实路径,代价结构完全不同。

### 6.1 路线 A:libpq 回环(dblink 式)

一个容易被忽略的事实:apply worker 进程里本来就有 libpq。它与 walsender 的连接就是 libpq 实现的——worker 启动时动态加载 libpq 封装模块(`src/backend/replication/logical/worker.c:SetupApplyOrSyncWorker`):

```c
// src/backend/replication/logical/worker.c:4836-4839
	/* Load the libpq-specific functions */
	load_file("libpqwalreceiver", false);

	InitializeLogRepWorker();
```

`libpqwalreceiver`(`src/backend/replication/libpqwalreceiver/libpqwalreceiver.c`)就是包着 libpq 客户端库的扩展。

所以「apply worker 里开第二条到本机的 libpq 连接」不缺库、不缺能力——用户触发器里调 `dblink_exec` 今天就是这么跑的(`dblink_exec()` 定义,同步走 `contrib/dblink/dblink.c:dblink_exec` 的 `libpqsrv_exec`)。缺的是三件工程。

第一件:第二个 socket 进不了等待循环。§2.1 的 `WaitLatchOrSocket` 只守 walsender 一个 fd;自治连接若用同步调用,整个 apply 循环阻塞在它的 socket 上——walsender 的数据堆在内核缓冲区,feedback 停发,`wal_receiver_timeout` 一到,发布端判定接收端失联。

有意思的是,worker 自己的收数路径就示范了异步姿势:`libpqrcv_receive` 用 `PQgetCopyData` 的 async 形态拿数据。

拿空时先 `PQconsumeInput` 再试一次,还拿不到就把 `PQsocket` 交出去当 wait_fd(`src/backend/replication/libpqwalreceiver/libpqwalreceiver.c:libpqrcv_receive`)。

要工程化路线 A,就把自治连接的 fd 并进 §2.1 那个等待集合,照这段的模式轮询。

第二件:凭据。worker 连库走进程内直连(`src/backend/replication/logical/worker.c:InitializeLogRepWorker` 的 `BackgroundWorkerInitializeConnectionByOid`),不需要口令;回环 libpq 是真客户端认证,得配 trust/pg_hba 或口令文件——攻击面多一块。

第三件:锁的镜像。回环会话是另一把 PGPROC,apply 事务持有的行锁对它全可见,回环写审计撞上行锁等待就是日志里那句 `deadlock detected`;自治写只碰 apply 事务没碰过的表。

### 6.2 路线 B:动态 bg worker(pg_background 式)

另一条路是让 worker 临时再雇一个 worker:注册动态后台进程,把 SQL 塞给它执行、收结果。这套基础设施 apply 体系天天在用——PAW 自己就是这么拉起的。

leader 调 `pa_launch_parallel_worker`(`applyparallelworker.c:pa_launch_parallel_worker`),经 `logicalrep_worker_launch`(`src/backend/replication/logical/launcher.c:logicalrep_worker_launch`)拉起 PAW。

注册走的是动态 bg worker 原语(`src/backend/replication/logical/launcher.c:logicalrep_worker_launch`):

```c
// src/backend/replication/logical/launcher.c:509-513
	bgw.bgw_restart_time = BGW_NEVER_RESTART;
	bgw.bgw_notify_pid = MyProcPid;
	bgw.bgw_main_arg = Int32GetDatum(slot);

	if (!RegisterDynamicBackgroundWorker(&bgw, &bgw_handle))
```

顺带注意 `BGW_NEVER_RESTART`:apply 体系的 worker 都是「死了不自动重启」,重拉是 launcher 的显式决定——自治 worker 若走这条路,重启策略要自己定。一个 bg worker 注册另一个动态 worker,apply 体系天天在做,原语是现成的。工程账三笔:

1. **协议**:命令/结果的 DSM 队列往返要自己写(pg_background 的做法),worker 没有现成的 RPC;
2. **预算**:槽位从 `max_worker_processes` 扣(`src/backend/postmaster/bgworker.c:RegisterDynamicBackgroundWorker` 起的注册在满员时直接失败),启动期定死;
3. **收尸**:apply worker 自己一死——它是会被 SIGTERM 打死的(`src/backend/replication/logical/worker.c:SetupApplyOrSyncWorker` 的 `pqsignal(SIGTERM, die)`)——它雇的自治 worker 变成孤儿注册项,谁来清、什么时序,都要显式设计。

收尸有现成协议可以抄。worker 退场时怎么清 PAW,`logicalrep_worker_detach` 走的就是完整一遍:先 `pa_detach_all_error_mq` 断掉错误消息队列,再扫描本订阅的 PAW 逐个 SIGTERM,最后清自己的登记槽(`launcher.c:logicalrep_worker_detach`)。

自治 worker 若走路线 B,退场清算照这个形状写一份(§8 汇总到 onexit)。

### 6.3 走一遍路线 A:一条审计行的完整时序

把 §5 的错误域、§6.1 的连接、§7 的幂等键拼起来,「apply 时往本地审计表写一行」在路线 A 下是一条短线。

walsender 发来 INSERT,apply 事务内触发器开火,函数体经 `dblink_exec` 把审计 INSERT 递给回环会话,回环侧的内部子事务执行 `ON CONFLICT (subid, remote_lsn) DO NOTHING` 后应答 CommandOK。

审计写失败时,ERROR 被回环侧的子事务回滚吸收,apply 侧走 EXCEPTION 的降级分支,apply 事务照常提交;feedback 只推 apply 事务的 origin 进度,审计写不携带任何进度(§7)。

### 6.4 对比与取舍

|  | 路线 A(libpq 回环) | 路线 B(动态 worker) |
| --- | --- | --- |
| 代码可在哪层 | 用户态(触发器里 dblink)+ 内核态(改等待循环) | 只能内核态/扩展态 |
| 阻塞影响 | 同步会停 apply;异步要改事件循环(§6.1) | leader 不阻塞(等结果时才阻塞) |
| 进程预算 | `max_connections` | `max_worker_processes` |
| 失败传播 | ERROR 顺着调用栈回来,可 catch(§5) | 进程级,要靠队列回传错误 |
| 收尸 | 关连接即可,挂在 onexit(§8) | 要自己写 detach 协议(§6.2) |
| 适用场景 | 低频、可降级的审计类 | 高频、结构化的自治任务队列 |

对绝大多数「审计/留痕」需求,用户态路线 A 是唯一不需要动内核的完整方案;路线 B 更像为「订阅端执行用户自定义自治任务队列」这种产品级需求准备的。

---

## 7. 适配点三：origin 进度与幂等——自治提交绝不能携带进度

三条源码事实钉死这一节:origin 推进与 apply 提交原子绑定(§2.3);失败时进度显式回退(§2.4 的 `replorigin_reset`);重启从 origin 进度续流——worker 启动时建好 origin 后立刻取进度当起点(`src/backend/replication/logical/worker.c:replorigin_reset`):

```c
// src/backend/replication/logical/worker.c:4610-4617
	StartTransactionCommand();
	originid = replorigin_by_name(originname, true);
	if (!OidIsValid(originid))
		originid = replorigin_create(originname);
	replorigin_session_setup(originid, 0);
	replorigin_session_origin = originid;
	origin_startpos = replorigin_session_get_progress(false);
	CommitTransactionCommand();
```

合起来的推论:apply 事务一旦最终失败,同一批变更必然被重放。自治写若在这段窗口里提交过,副作用就会执行两次——没有幂等键的审计表,重放一次就翻倍。

适配两条铁律:

1. **自治提交不携带进度**。origin 只能随 apply 事务推进;自治会话里绝不碰 `replorigin_session_origin_lsn`,更不能在自治连接里执行任何推进 replication origin 的操作——否则订阅端会出现「进度走了、数据没落」的丢事务,比崩溃循环严重一个量级。worker 自己的失败路径对这一点的谨慎(`replorigin_reset` 的存在)就是这条铁律的注释。
2. **自治写必须带幂等键**。键就用「订阅身份 + 远端事务坐标」:远端 xid 与 final_lsn 在 begin 消息里就有(`src/backend/replication/logical/worker.c:apply_handle_begin` 的 `remote_final_lsn`),skip 功能已经证明远端事务坐标在 apply 侧稳定可用(`src/backend/replication/logical/worker.c:maybe_start_skipping_changes`):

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

审计表 `UNIQUE (subid, remote_lsn)` 加 `INSERT ... ON CONFLICT DO NOTHING`,重放自然去重。这个键形不是新发明——§3 的 GID 就是同款拼装(`twophase.c:TwoPhaseTransactionGid` 的 `pg_gid_%u_%u`):订阅 oid + 事务 id,全局唯一,崩溃后仍可复算。

---

## 8. 适配点四：三条退场路径都要清场

worker 的死法有三种:ERROR 走 proc_exit(1),SIGTERM 走 `die`(`src/backend/replication/logical/worker.c:SetupApplyOrSyncWorker`),正常收尾走 proc_exit(0)。三种都可能发生在「自治会话还开着」的时刻。

现状的清理清单里没有任何一处知道自治会话的存在。订阅要禁用时走 `DisableSubscriptionAndExit`,清的全是本地事务栈(`src/backend/replication/logical/worker.c:DisableSubscriptionAndExit`):

```c
// src/backend/replication/logical/worker.c:4872-4884
DisableSubscriptionAndExit(void)
{
	/*
	 * Emit the error message, and recover from the error state to an idle
	 * state
	 */
	HOLD_INTERRUPTS();

	EmitErrorReport();
	AbortOutOfAnyTransaction();
	FlushErrorState();

	RESUME_INTERRUPTS();
```

真正的全量清场挂在 onexit 回调上:断远端连接、清 PAW、删流式文件(`logicalrep_worker_onexit()`),再放掉并行模式里申请的会话级锁,最后 `ApplyLauncherWakeup` 叫醒 launcher(`src/backend/replication/logical/launcher.c:logicalrep_worker_onexit`)。

适配什么:把「自治会话清算」并进这份 onexit 清单——回环连接要关(未提交的自治事务随连接回滚),动态自治 worker 要终止并确认登记项回收(照 §6.2 的 detach 形状)。这不是锦上添花:路线 B 里忘了收尸的自治 worker 会占着 `max_worker_processes` 的槽位直到全库重启;路线 A 里挂着的连接让对端 backend 一直挂着 idle 会话。

---

## 9. 适配点五：replica 角色语义不会跟着借出去

这是最隐蔽的一处。worker 启动时把会话角色钉成 replica(`src/backend/replication/logical/worker.c:InitializeLogRepWorker`):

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

`session_replication_role = replica` 是会话 GUC——它随 apply 事务生效,但**不随借出去的进程生效**。回环会话、动态 worker 会话都是全新会话,GUC 回到默认 origin。

后果:订阅表上 `ENABLE REPLICA`/`ENABLE ALWAYS` 触发器在 apply 事务里开火(DML 对照篇讲过这道闸门),在自治会话里按普通会话点火——`ENABLE REPLICA` 触发器直接不跑,同一个业务动作在两条会话里触发器行为不一致。

还有一个现成的坑:worker 的 search_path 被钉成空串（`src/backend/replication/logical/worker.c:InitializeLogRepWorker`）,apply 执行 DML 不走解析所以无感;自治会话里跑 SQL 或函数就会撞上 DML 对照篇那个 `no schema has been selected` 现场。

适配什么:自治会话初始化时显式复刻 worker 的会话环境,至少三件:`session_replication_role = replica`(语义一致)、`search_path`(自治会话不继承 worker 的空搜索路径设定,要么显式 SET,要么 schema 限定所有表名)、身份(以订阅属主还是表属主连接,RLS 与权限面完全不同)。

---

## 10. 分流：哪些「看起来要自治」的需求其实不需要

写适配清单之前先分流——上一自治事务篇的判据在订阅端同样成立,而且 worker 语境下还能再砍掉一批:

| 需求 | 要不要自治 | 正解 |
| --- | --- | --- |
| apply 失败留痕 | ❌ 不需要 | worker 已有失败上报(`pgstat_report_subscription_error`)+ 日志;要落表的话在监控侧消费日志,别在 worker 里做 |
| 触发器想独立写审计 | ✅ 真自治 | §5-§9 全套:用户态 = 触发器内 dblink + EXCEPTION + 幂等键 |
| 冲突登记/人工介入队列 | ⚠️ 半自治 | 冲突本身会终止 apply 事务——登记表若在 apply 事务里写必被回滚;要么消费日志,要么走自治全套 |
| 订阅端反查/回写发布端 | ❌ 不是自治 | 这是「另一个连接干活」,worker 里任何 libpq 出连都不经过本地事务,与自治无关 |
| 想跳过某条毒事务 | ❌ 已有 | `ALTER SUBSCRIPTION ... SKIP (lsn ...)`(§7 的 skip 机制) |

---

## 11. 实践清单

**今天就想用(不动内核)**

1. 触发器函数体:`PERFORM dblink_exec('audit_conn', format(...))` 外包 `BEGIN...EXCEPTION WHEN OTHERS THEN NULL`(§5 错误域);
2. 审计表 `UNIQUE (subid, remote_lsn)`,写入带 `ON CONFLICT DO NOTHING`(§7 幂等键;键形照 §3 的 GID 拼);
3. 自治会话连接串:`connect_timeout` + 只碰 apply 事务不碰的表(§6.1 锁镜像);
4. 命名连接复用,别每行触发都建连(§6.1 预算);
5. 记住会话环境差异:自治会话里 `session_replication_role` 回到 origin,`ENABLE REPLICA` 触发器不再开火,需要的话显式 SET(§9)。

**要做内核级自治(设计稿)**

1. `start_apply` 的 PG_CATCH 按错误域分流(§5);
2. 自治通道选型:回环改等待循环 vs 动态 worker 协议(§6),槽位/连接预算进容量文档;
3. 自治提交不携带 origin 进度,写进设计约束第一条(§7);
4. 三条退场路径加自治会话清算,挂进 onexit 清单(§8);
5. 自治会话环境复刻:replica 角色、search_path、身份(§9)。

---

## 12. 速查表

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| worker 的事务边界谁驱动 | 远端 BEGIN/COMMIT 消息;首个变更前 `StartTransactionCommand` | `src/backend/replication/logical/worker.c:apply_handle_begin`、`src/backend/replication/logical/worker.c:begin_replication_step` |
| 进度怎么走 | origin 推进与 apply 提交原子绑定,重启从进度续流 | `src/backend/replication/logical/worker.c:apply_handle_commit_internal`、`src/backend/replication/logical/worker.c:run_apply_worker` |
| 失败哲学 | 不吞不修不重试:reset 进度、弃事务、退场重启 | `src/backend/replication/logical/worker.c:start_apply`、`src/backend/postmaster/bgworker.c:BackgroundWorkerMain` |
| worker 里有没有活过单次事务的态 | 有:two_phase 的 prepared 态,靠 GID + 共享内存/落盘存活 | `src/backend/replication/logical/worker.c:apply_handle_prepare_internal`、`src/backend/access/transam/twophase.c:TwoPhaseTransactionGid` |
| prepared 的 GID 长什么样 | `pg_gid_<订阅 oid>_<远端 xid>`,订阅端自己拼,防多订阅死锁 | `TwoPhaseTransactionGid`、`src/backend/replication/logical/worker.c` |
| 重放会不会重复自治写 | 会,除非幂等键;键形 = 订阅 oid + 远端事务坐标 | `start_apply`、`src/backend/replication/logical/worker.c:maybe_start_skipping_changes` |
| PL EXCEPTION 的底层是什么 | 内部子事务:进块开子事务,出错只回滚这一层 | `src/pl/plpgsql/src/pl_exec.c:exec_stmt_block`、`src/backend/access/transam/xact.c:PushTransaction` |
| ERROR 逃出错误域会怎样 | 兜底 catch 挨层弹栈,子事务留不住任何东西 | `src/backend/access/transam/xact.c:AbortOutOfAnyTransaction` |
| 进程里有 libpq 吗 | 有,动态加载 `libpqwalreceiver`;收数已在用 async 形态 | `src/backend/replication/logical/worker.c:SetupApplyOrSyncWorker`、`src/backend/replication/libpqwalreceiver/libpqwalreceiver.c:libpqrcv_receive` |
| 能再雇 worker 吗 | 能,PAW 就是这么拉起的 | `src/backend/replication/logical/applyparallelworker.c:pa_launch_parallel_worker`、`src/backend/replication/logical/launcher.c:logicalrep_worker_launch` |
| 退场清场挂在哪 | onexit 回调:断连、清 PAW、删流式文件、放会话锁 | `src/backend/replication/logical/launcher.c:logicalrep_worker_onexit`、`src/backend/replication/logical/launcher.c:logicalrep_worker_detach` |
| 自治会话继承 replica 角色吗 | 不继承——`session_replication_role` 是会话 GUC | `src/backend/replication/logical/worker.c:InitializeLogRepWorker` |
| 并行 apply 里能自治吗 | 不能:远端 subxid ↔ 本地保存点已成映射,协议不容第四方 | `src/backend/replication/logical/applyparallelworker.c:pa_stream_abort`、`src/backend/replication/logical/worker.c:stream_abort_internal` |

---

## 13. 结尾：速查表与下一篇

apply worker 的自治事务不是「在 worker 里调一个函数」,而是把 backend 会话的失败语义、身份语义、进度纪律,逐一移植到一条错误即退出的进程纪律旁边。五处适配做完之前,每一行「自治」代码都是未来的崩溃循环日志。

内核自己已经给过一次答案:跨协议消息活下来的事务态只有 prepared——它靠全局身份(GID)、共享内存与落盘文件存活,不靠第二个会话。自治设计照这个形状抄,比发明新形态便宜;也因此 §10 的分流表比适配清单更重要——大多数需求,在 worker 的既有纪律里本来就有答案。

下一篇顺着这条线走:[DDL 同步：apply worker 怎么跟上 DML](./postgresql-logical-replication-ddl-trigger-apply-worker/index.html)——订阅端除了 DML 还要接住 DDL,apply worker 为此做了哪些适配;自治事务那一节留下的「错误域必须关在事务开始前」的约束,在那篇的 DDL 事务路径里会再见到。

自治机制的架构面(为什么只能是借进程)回到[自治事务源码分析](../../L05-access-transam/postgresql-autonomous-transaction/index.html);同一条 DML 在两条会话里的行为对照在[apply 与客户端执行差在哪](./postgresql-apply-vs-client-dml/index.html)。
