---
description: "沿着 PostgreSQL 18 的订阅端追踪事务回放，推演 COPY 与增量的交接，区分目标行缺失和唯一键冲突。"
tldr: "表同步 worker 负责 COPY 和追赶，主 apply 按同步位置接管。目标行缺失会跳过该行，唯一键冲突会让事务失败。"
difficulty: 3
---

# 订阅端 apply 与 DDL 同步：远端事务怎么在本地重放

> [打开 PG18 实验台 · 推演 COPY 与增量交接](/labs/logical-replication/#sync)

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。订阅端 apply 的执行路径、事务边界与 replication origin、表同步与槽位同步、PG 18 的冲突检测、并行 apply，以及 DDL 同步在上游的真实边界。源码锚定 REL_18_7（`/work/ai/cwork/postgres-rel18_7`） | 2026-12-11 |

> 上一章 [逻辑复制：为什么需要，怎么工作](../../L14-replication-logical/learning-path/13-logical-replication.md)
> 走的是发布端：从 WAL 里解码出变化、拼成逻辑复制协议的消息、推给订阅端。
> 这一章掉头看订阅端：**订阅端收到这些消息之后，究竟做了什么。**
>
> 这条路径的骨架是三件事：
>
> 1. **进程模型**——一个订阅会起哪几个 worker，各干什么；
> 2. **事务边界**——一条远端事务在本地对应哪一个本地事务，什么时候开、什么时候提交；
> 3. **记账**——怎么认出「这行是我自己 apply 进去的」，以及冲突时记哪笔账。
>
> 最后还有一节专门讲 DDL 同步。**这一节的结论要先说在前面：REL_18_7 的上游
> 没有 DDL 复制。** 本仓库 L15 目录下那批 DDL 文章是内部设计稿，不是已合入的
> 功能。第 13 节把「现状」和「设计稿的想法」的边界划清楚。
>
> 配套源码：REL_18_7（`/work/ai/cwork/postgres-rel18_7`）。原文行号沿用该标签。本轮表同步与冲突路径按 REL_18_STABLE 的 fc1dbe144d2 核对，以函数名定位。

**一句话主旨**：订阅端 apply 是一台「收协议消息 → 起本地事务 → 把远端行变成
本地 DML → 提交并推进 origin」的机器；遇到冲突时，先判断这次操作还能否执行。

**读者起点**：读过《逻辑复制：为什么需要，怎么工作》，知道逻辑复制协议有哪些消息；知道 `pg_subscription`
与 `publication` 的关系。没有读过也没关系，本章会重新把要用到的协议消息列一遍。

---

## 1 三种 apply worker：一个订阅会起哪些进程

订阅端不是单进程。`src/include/replication/worker_internal.h:LogicalRepWorkerType` 把
apply 侧的 worker 分成三类：

```c
// src/include/replication/worker_internal.h:29-35
typedef enum LogicalRepWorkerType
{
	WORKERTYPE_UNKNOWN = 0,
	WORKERTYPE_TABLESYNC,
	WORKERTYPE_APPLY,
	WORKERTYPE_PARALLEL_APPLY,
} LogicalRepWorkerType;
```

| 类型 | 枚举值 | 干什么 | 谁把它拉起来 |
| --- | --- | --- | --- |
| leader apply worker | `WORKERTYPE_APPLY` | 收协议消息、起本地事务、应用 DML、推进 origin | launcher 主循环 |
| tablesync worker | `WORKERTYPE_TABLESYNC` | 某一张表的初始 COPY，之后补增量 | leader apply worker |
| parallel apply worker | `WORKERTYPE_PARALLEL_APPLY` | 分担大流式事务里的 DML | leader apply worker |

三种 worker 共享同一块共享内存里的槽位表 `LogicalRepCtx->workers`，每个槽位
带一个 `generation` 计数器和一把自旋锁，用来判断「我看到的这个 worker 还是不是我
认识的那个」。槽位本身定义在 `src/include/replication/worker_internal.h:LogicalRepWorker`。

拉起它们的是 **apply launcher**。`src/backend/replication/logical/launcher.c:ApplyLauncherMain`
的 `ApplyLauncherMain` 是唯一注册的后台进程（`src/backend/replication/logical/launcher.c:ApplyLauncherRegister`
的 `ApplyLauncherRegister`）。

它的循环很短：拿到启用中的订阅列表，对每个订阅检查「有没有 worker 在跑」，
没有就起一个：

```c
// src/backend/replication/logical/launcher.c:1204-1213
			last_start = ApplyLauncherGetWorkerStartTime(sub->oid);
			now = GetCurrentTimestamp();
			if (last_start == 0 ||
				(elapsed = TimestampDifferenceMilliseconds(last_start, now)) >= wal_retrieve_retry_interval)
			{
				ApplyLauncherSetWorkerStartTime(sub->oid, now);
				if (!logicalrep_worker_launch(WORKERTYPE_APPLY,
											  sub->dbid, sub->oid, sub->name,
											  sub->owner, InvalidOid,
											  DSM_HANDLE_INVALID))
```

`wal_retrieve_retry_interval` 是重试节奏的闸门：订阅出错后，launcher 不会立刻
把它拉起来，而是等这段时间过去。设计意图是防止一个坏订阅把 launcher 变成
一个疯狂 fork 的进程。

真正「注册一个后台进程」的动作在 `src/backend/replication/logical/launcher.c:logicalrep_worker_launch`
的 `logicalrep_worker_launch`，三种 worker 类型在这里分叉成三个不同的入口函数：

```c
// src/backend/replication/logical/launcher.c:475-507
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
```

注意 parallel apply worker 的 `bgw_extra` 里塞的是 **DSM 句柄**——leader 与
parallel worker 之间靠动态共享内存通信，这段在 14 节展开。

三种 worker 的关系可以画成：

```mermaid
graph TD
    L["ApplyLauncherMain<br/>launcher.c:1131"]
    L -->|"logicalrep_worker_launch(WORKERTYPE_APPLY)"| A["ApplyWorkerMain<br/>leader apply worker"]
    A -->|"logicalrep_worker_launch(WORKERTYPE_TABLESYNC)"| T["TablesyncWorkerMain<br/>每表一个"]
    A -->|"pa_launch_parallel_worker<br/>applyparallelworker.c:403"| P["ParallelApplyWorkerMain<br/>大流式事务"]
    T -.->|"COPY + 追赶增量"| A
    P -.->|"共享内存队列传 DML"| A
```

图里两条虚线是**数据**流向，不是控制流向：tablesync worker 把表内容 COPY 进本地，
并行 worker 把远端行的 DML 塞回 leader 的队列。谁拉起谁，是实线那条控制线。

## 2 ApplyWorkerMain：apply worker 的四步

leader apply worker 的入口很短，`src/backend/replication/logical/worker.c:ApplyWorkerMain`：

```c
// src/backend/replication/logical/worker.c:4850-4865
/* Logical Replication Apply worker entry point */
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

`main_arg` 是共享内存里的槽位号。四步分别是：

1. **`SetupApplyOrSyncWorker`**（`src/backend/replication/logical/worker.c:SetupApplyOrSyncWorker`）：

   挂上槽位、装信号处理、把统计初值填成当前时间、加载 `libpqwalreceiver`、
   调 `InitializeLogRepWorker`，最后注册 `SUBSCRIPTIONRELMAP` 的 syscache 回调。

   订阅里的表状态变了要能第一时间知道。

2. **`InitializeLogRepWorker`**（`src/backend/replication/logical/worker.c:InitializeLogRepWorker` 起）：
   连上本地库、把 `session_replication_role` 设成 `replica`。

3. **`run_apply_worker`**（`src/backend/replication/logical/worker.c:run_apply_worker`）：
   建 origin、连发布端、`startstreaming`、按需开启 two_phase，然后进主循环。

4. **`start_apply`**（`src/backend/replication/logical/worker.c:start_apply`）：
   调主循环，并用 `PG_TRY/PG_CATCH` 包住——出错时先把 origin 状态回滚，
   再决定是禁用订阅还是抛出去。

第 4 步里的 origin 回滚很关键，注释写得很直白：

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

`replorigin_reset` 在 `src/backend/replication/logical/worker.c:replorigin_reset`，它把
三个全局变量清零：`replorigin_session_origin`、`replorigin_session_origin_lsn`、
`replorigin_session_origin_timestamp`。

如果不清，origin 的进度会停在「已经提交了一半」的位置，
那半个事务发布端不会重发，就丢了。

`run_apply_worker` 里 origin 的建立过程，是这一章后面所有「怎么认出自家写入」
的地基：

```c
// src/backend/replication/logical/worker.c:4607-4617
	/* Setup replication origin tracking. */
	ReplicationOriginNameForLogicalRep(MySubscription->oid, InvalidOid,
									   originname, sizeof(originname));
	StartTransactionCommand();
	originid = replorigin_by_name(originname, true);
	if (!OidIsValid(originid))
		originid = replorigin_create(originname);
	replorigin_session_setup(originid, 0);
	replorigin_session_origin = originid;
	origin_startpos = replorigin_session_get_progress(false);
	CommitTransactionCommand();
```

origin 的名字由 `src/backend/replication/logical/worker.c:ReplicationOriginNameForLogicalRep` 生成：
leader apply worker 用 `pg_<订阅 OID>`，tablesync worker 用 `pg_<订阅 OID>_<表 OID>`。

所以每个订阅在本地对应一个 origin，每个「订阅+表」的初始同步又对应一个独立的
origin——这两类 origin 后面会分别被清理。

## 3 LogicalRepApplyLoop：收包与分发

主循环在 `src/backend/replication/logical/worker.c:LogicalRepApplyLoop` 起的 `LogicalRepApplyLoop`。
它做三件事：等数据、认协议帧、交给分发器。

等数据用 `walrcv_receive`；拿到一段字节后，先看第一个字节：

- `'w'`（XLogData）：**数据帧**。前面带 `start_lsn / end_lsn / send_time`，
  后面是协议消息体，交给 `apply_dispatch`（`src/backend/replication/logical/worker.c:LogicalRepApplyLoop`）。
- `'k'`（CopyData）：**心跳/状态帧**，只更新收到的位置，不含协议消息。

主循环还建了两个内存上下文（`src/backend/replication/logical/worker.c:LogicalRepApplyLoop`）：
`ApplyMessageContext` 每处理完一条协议消息就重置，`LogicalStreamingContext`
保存流式事务期间的数据。两者都挂在 `ApplyContext` 底下。

真正的「协议消息 → 处理函数」映射表是 `src/backend/replication/logical/worker.c:apply_dispatch`
的 `apply_dispatch`。这是整个订阅端最该背下来的一个 switch：

| 协议消息 | 字节 | 处理函数 | 位置 |
| --- | --- | --- | --- |
| BEGIN | `'B'` | `apply_handle_begin` | `worker.c` |
| COMMIT | `'C'` | `apply_handle_commit` | `worker.c` |
| INSERT | `'I'` | `apply_handle_insert` | `worker.c` |
| UPDATE | `'U'` | `apply_handle_update` | `worker.c` |
| DELETE | `'D'` | `apply_handle_delete` | `worker.c` |
| TRUNCATE | `'T'` | `apply_handle_truncate` | `worker.c` |
| RELATION | `'R'` | `apply_handle_relation` | `worker.c` |
| TYPE | `'Y'` | `apply_handle_type` | `worker.c` |
| ORIGIN | `'O'` | `apply_handle_origin` | `worker.c` |
| MESSAGE | `'M'` | **空分支** | `worker.c` |
| STREAM_START | `'S'` | `apply_handle_stream_start` | `worker.c` |
| STREAM_STOP | `'E'` | `apply_handle_stream_stop` | `worker.c` |
| STREAM_ABORT | `'A'` | `apply_handle_stream_abort` | `worker.c` |
| STREAM_COMMIT | `'c'` | `apply_handle_stream_commit` | `worker.c` |
| BEGIN_PREPARE | `'b'` | `apply_handle_begin_prepare` | `worker.c` |
| PREPARE | `'P'` | `apply_handle_prepare` | `worker.c` |
| COMMIT_PREPARED | `'K'` | `apply_handle_commit_prepared` | `worker.c` |
| ROLLBACK_PREPARED | `'r'` | `apply_handle_rollback_prepared` | `worker.c` |
| STREAM_PREPARE | `'p'` | `apply_handle_stream_prepare` | `worker.c` |

这张表的字节值来自 `src/include/replication/logicalproto.h:LogicalRepMsgType`：

```c
// src/include/replication/logicalproto.h:57-78
typedef enum LogicalRepMsgType
{
	LOGICAL_REP_MSG_BEGIN = 'B',
	LOGICAL_REP_MSG_COMMIT = 'C',
	LOGICAL_REP_MSG_ORIGIN = 'O',
	LOGICAL_REP_MSG_INSERT = 'I',
	LOGICAL_REP_MSG_UPDATE = 'U',
	LOGICAL_REP_MSG_DELETE = 'D',
	LOGICAL_REP_MSG_TRUNCATE = 'T',
	LOGICAL_REP_MSG_RELATION = 'R',
	LOGICAL_REP_MSG_TYPE = 'Y',
	LOGICAL_REP_MSG_MESSAGE = 'M',
	LOGICAL_REP_MSG_BEGIN_PREPARE = 'b',
	LOGICAL_REP_MSG_PREPARE = 'P',
	LOGICAL_REP_MSG_COMMIT_PREPARED = 'K',
	LOGICAL_REP_MSG_ROLLBACK_PREPARED = 'r',
	LOGICAL_REP_MSG_STREAM_START = 'S',
	LOGICAL_REP_MSG_STREAM_STOP = 'E',
	LOGICAL_REP_MSG_STREAM_COMMIT = 'c',
	LOGICAL_REP_MSG_STREAM_ABORT = 'A',
	LOGICAL_REP_MSG_STREAM_PREPARE = 'p',
} LogicalRepMsgType;
```

**把这张表再数一遍**：B、C、O、I、U、D、T、R、Y、M、b、P、K、r、S、E、c、A、p——
十九种，没有 DDL 消息。15 节会拿这一点展开。

还有一点值得注意：`MESSAGE`（`'M'`）这个分支在 `apply_dispatch` 里是**空的**：

```c
// src/backend/replication/logical/worker.c:3457-3465
		case LOGICAL_REP_MSG_MESSAGE:

			/*
			 * Logical replication does not use generic logical messages yet.
			 * Although, it could be used by other applications that use this
			 * output plugin.
			 */
			break;
```

发布端的 `pgoutput` 插件是**会**发 generic message 的
（`src/backend/replication/pgoutput/pgoutput.c:pgoutput_message` 的 `pgoutput_message`），
但订阅端收到就丢。这一行是 15 节的引子。

整个分发过程可以画成：

```mermaid
graph TD
    S["walsender 字节流"] --> R["walrcv_receive<br/>worker.c:3661"]
    R --> K{"首字节"}
    K -->|"'w'"| X["解出 XLogData 头<br/>start_lsn/end_lsn/send_time"]
    X --> D["apply_dispatch<br/>worker.c:3405"]
    K -->|"'k'"| H["只更新已收位置"]
    D --> M["按 LogicalRepMsgType 分发"]
    M --> B["BEGIN → apply_handle_begin"]
    M --> I["INSERT/UPDATE/DELETE"]
    M --> C["COMMIT → apply_handle_commit_internal"]
    M --> S2["STREAM_* → 流式事务处理"]
```

## 4 事务边界：一条远端事务在本地对应什么

这一节是整章的骨头。答案是：**一条远端事务对应本地的一个事务，但这个本地事务
不是收到 BEGIN 就开的**。

`apply_handle_begin`（`src/backend/replication/logical/worker.c:apply_handle_begin`）只记了几个
标志位，**没有** `StartTransactionCommand`：

```c
// src/backend/replication/logical/worker.c:1001-1019
static void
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

真正开事务的是 `begin_replication_step`，`src/backend/replication/logical/worker.c:begin_replication_step`：

```c
// src/backend/replication/logical/worker.c:499-513
static void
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

三个要点：

1. **`if (!IsTransactionState())`**——只有当前没有事务时才开。一条远端事务里的
   第二条、第三条 DML 复用同一个本地事务。

2. **`PushActiveSnapshot(GetTransactionSnapshot())`**——每一步都压一个快照。

   对应地 `end_replication_step`（`src/backend/replication/logical/worker.c:end_replication_step`）
   会 `PopActiveSnapshot()` 并 `CommandCounterIncrement()`，
   让上一步的写入对下一步可见。

3. **事务是懒开的**：如果一条远端事务里没有任何一条要落地的 DML（比如全部被
   `should_apply_changes_for_rel` 挡掉，或者全部被 skip），本地就**没有事务**。

提交在 `apply_handle_commit_internal`（`src/backend/replication/logical/worker.c:apply_handle_commit_internal`）：

```c
// src/backend/replication/logical/worker.c:2274-2324
static void
apply_handle_commit_internal(LogicalRepCommitData *commit_data)
{
	if (is_skipping_changes())
	{
		stop_skipping_changes();

		/*
		 * Start a new transaction to clear the subskiplsn, if not started
		 * yet.
		 */
		if (!IsTransactionState())
			StartTransactionCommand();
	}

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
	else
	{
		/* Process any invalidation messages that might have accumulated. */
		AcceptInvalidationMessages();
		maybe_reread_subscription();
	}

	in_remote_transaction = false;
}
```

注意这里的两处 origin 记账：`replorigin_session_origin_lsn` 与
`replorigin_session_origin_timestamp` 在**提交之前**被写成远端的 `end_lsn` 与提交
时间。提交时 `xact.c` 会拿这两个值写进本地提交记录（5 节展开），
所以本地这一行才能被认出「来自远端 xid，发生在远端的那个 LSN」。

还有 `store_flush_position(commit_data->end_lsn, XactLastCommitEnd)`：
这建立的是**远端 LSN → 本地 LSN** 的映射。

回给发布端的确认位置不是「远端发到哪了」，
而是「远端发到的那部分，本地已经落盘到哪了」。映射表的实现是
`src/backend/replication/logical/worker.c:get_flush_position` 的 `get_flush_position` 与
`src/backend/replication/logical/worker.c:store_flush_position` 的 `store_flush_position`。

### 1 ApplyExecutionData：一次 DML 需要的执行器上下文

每条 DML 都要一个执行器上下文来放 slot、索引、`ResultRelInfo`。
这个结构定义在 `src/backend/replication/logical/worker.c:ApplyExecutionData`：

```c
// src/backend/replication/logical/worker.c:201-211
typedef struct ApplyExecutionData
{
	EState	   *estate;			/* executor state, used to track resources */

	LogicalRepRelMapEntry *targetRel;	/* replication target rel */
	ResultRelInfo *targetRelInfo;	/* ResultRelInfo for same */

	/* These fields are used when the target relation is partitioned: */
	ModifyTableState *mtstate;	/* dummy ModifyTable state */
	PartitionTupleRouting *proute;	/* partition routing info */
} ApplyExecutionData;
```

它由 `create_edata_for_relation`（`src/backend/replication/logical/worker.c:create_edata_for_relation`）
按需创建，由 `finish_edata`（`src/backend/replication/logical/worker.c:finish_edata`）销毁。

注意它**不是**跨消息复用的——每条 DML 重新建一个 `EState`。原因在字段注释里写着
「used to track resources」：每条消息用完就要把执行器资源放掉，不能攒着。

`targetRel` 是远端关系映射到本地关系后的条目（`LogicalRepRelMapEntry`，
定义在 `src/include/replication/logicalrelation.h`），`targetRelInfo` 是
`ResultRelInfo`，也就是执行器里「往这张表写」的句柄。

### 2 should_apply_changes_for_rel：哪些变化要落地

不是所有收到的变化都要落地。`src/backend/replication/logical/worker.c:should_apply_changes_for_rel`
按 worker 类型给出三种判断：

```c
// src/backend/replication/logical/worker.c:459-490
static bool
should_apply_changes_for_rel(LogicalRepRelMapEntry *rel)
{
	switch (MyLogicalRepWorker->type)
	{
		case WORKERTYPE_TABLESYNC:
			return MyLogicalRepWorker->relid == rel->localreloid;

		case WORKERTYPE_PARALLEL_APPLY:
			/* We don't synchronize rel's that are in unknown state. */
			if (rel->state != SUBREL_STATE_READY &&
				rel->state != SUBREL_STATE_UNKNOWN)
				ereport(ERROR,
						(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
						 errmsg("logical replication parallel apply worker for subscription \"%s\" will stop",
								MySubscription->name),
						 errdetail("Cannot handle streamed replication transactions using parallel apply workers until all tables have been synchronized.")));

			return rel->state == SUBREL_STATE_READY;

		case WORKERTYPE_APPLY:
			return (rel->state == SUBREL_STATE_READY ||
					(rel->state == SUBREL_STATE_SYNCDONE &&
					 rel->statelsn <= remote_final_lsn));

		case WORKERTYPE_UNKNOWN:
			/* Should never happen. */
			elog(ERROR, "Unknown worker type");
	}

	return false;				/* dummy for compiler */
}
```

三种语义完全不同：

- **tablesync worker**：只管自己那一张表。它在补这段表的增量，别的表的变化不看。
- **parallel apply worker**：只处理 `SUBREL_STATE_READY` 的表。而且如果碰到一张
  既不是 READY 也不是 UNKNOWN 的表，**直接报错停掉**——因为并行 worker 在
  流式事务中途拿不到 `remote_final_lsn`，没法判断该不该应用。
- **leader apply worker**：READY 的表照收；SYNCDONE 的表要比较
  `rel->statelsn <= remote_final_lsn`——意思是「apply 已经追过了表同步完成的位置，
  这条变化可以落地」。

这三段判断连在一起，就是表同步与增量 apply 交接的全部机制。11 节展开细节。

## 5 replication origin：怎么认出「这行是我自己 apply 的」

冲突检测要回答的问题是：**本地这一行，是谁写的？**
如果这一行是本地用户写的、或者是另一个订阅 apply 进去的，那远端这条 UPDATE
撞上来就是冲突。判断依据是 replication origin——一套「给行打来源标记」的机制。

### 3 三个全局变量

`src/include/replication/origin.h:replorigin_session_origin`：

```c
// src/include/replication/origin.h:43-45
extern PGDLLIMPORT RepOriginId replorigin_session_origin;
extern PGDLLIMPORT XLogRecPtr replorigin_session_origin_lsn;
extern PGDLLIMPORT TimestampTz replorigin_session_origin_timestamp;
```

- `replorigin_session_origin`：本会话的 origin ID。
- `replorigin_session_origin_lsn`：远端事务结束的位置。
- `replorigin_session_origin_timestamp`：远端事务的提交时间。

这三个变量是**进程级**的。apply worker 进程在 `run_apply_worker` 里把
`replorigin_session_origin` 设成订阅对应的 origin
（`src/backend/replication/logical/worker.c:run_apply_worker`），然后在每条消息处理时更新后两个。

更新点一共四处。

prepare（`src/backend/replication/logical/worker.c:apply_handle_prepare_internal`）、
commit prepared（`src/backend/replication/logical/worker.c:apply_handle_commit_prepared`）。

rollback prepared（`src/backend/replication/logical/worker.c:apply_handle_rollback_prepared`）、
普通 commit（`src/backend/replication/logical/worker.c:apply_handle_commit_internal`）。

这四个点之外，origin 的进度就靠 `replorigin_session_advance` 随本地提交推进
（`src/backend/replication/logical/origin.c:replorigin_session_advance`）。

### 4 origin 怎么被写进本地行

关键是本地提交记录里带了 origin。`src/backend/access/transam/xact.c:RecordTransactionCommit`
先判断本会话是否在用 origin：

```c
// src/backend/access/transam/xact.c:1419-1420
		replorigin = (replorigin_session_origin != InvalidRepOriginId &&
					  replorigin_session_origin != DoNotReplicateId);
```

然后在提交时做两件事：

1. `src/backend/access/transam/xact.c:RecordTransactionCommit` 调 `replorigin_session_advance`，
   把 origin 的进度推到本地提交点；
2. `RecordTransactionCommit()` 把提交时间戳与 origin 一起写进
   commit timestamp：

```c
// src/backend/access/transam/xact.c:1469-1474
		if (!replorigin || replorigin_session_origin_timestamp == 0)
			replorigin_session_origin_timestamp = GetCurrentTransactionStopTimestamp();

		TransactionTreeSetCommitTsData(xid, nchildren, children,
									   replorigin_session_origin_timestamp,
									   replorigin_session_origin);
```

于是「这一行是谁写的」这个信息落在 `pg_commit_ts` 里，而不是落在行本身。
读回来的路径是 `src/backend/replication/logical/conflict.c:GetTupleTransactionInfo` 的
`GetTupleTransactionInfo`：

```c
// src/backend/replication/logical/conflict.c:61-85
bool
GetTupleTransactionInfo(TupleTableSlot *localslot, TransactionId *xmin,
						RepOriginId *localorigin, TimestampTz *localts)
{
	Datum		xminDatum;
	bool		isnull;

	xminDatum = slot_getsysattr(localslot, MinTransactionIdAttributeNumber,
								&isnull);
	*xmin = DatumGetTransactionId(xminDatum);
	Assert(!isnull);

	/*
	 * The commit timestamp data is not available if track_commit_timestamp is
	 * disabled.
	 */
	if (!track_commit_timestamp)
	{
		*localorigin = InvalidRepOriginId;
		*localts = 0;
		return false;
	}

	return TransactionIdGetCommitTsData(*xmin, localts, localorigin);
}
```

**这里有一个必须说清楚的限制**：`track_commit_timestamp` 关闭时，
`GetTupleTransactionInfo` 直接返回 false，origin 也拿不到。

而冲突检测里的「origin 不同」判断（`src/backend/replication/logical/worker.c:apply_handle_update_internal`）
是 `GetTupleTransactionInfo(...) && conflicttuple.origin != replorigin_session_origin`
——前者为假，后者就不判。

**也就是说，不开 commit timestamp tracking，
「被别的 origin 改过」这一类冲突查不出来。**

### 5 origin 槽位的分配

`replorigin_session_setup` 在 `src/backend/replication/logical/origin.c:replorigin_session_setup`。
它从共享内存的 origin 槽位表里找一个空位或者同名槽位，绑到本会话上。

值得注意的是它支持**多个进程共享同一个 origin**：第一个进程传 `acquired_by = 0`，
后来的进程传第一个进程的 PID。

parallel apply worker 就是这么干的
（`src/backend/replication/logical/applyparallelworker.c:ParallelApplyWorkerMain`）：

```c
// src/backend/replication/logical/applyparallelworker.c:968-973
	/*
	 * The parallel apply worker doesn't need to monopolize this replication
	 * origin which was already acquired by its leader process.
	 */
	replorigin_session_setup(originid, MyLogicalRepWorker->leader_pid);
	replorigin_session_origin = originid;
```

注释在 `src/backend/replication/logical/origin.c` 说明了理由：
多个并行 apply 进程可以安全地共用一个 origin，前提是它们**靠锁把提交顺序排好**，
同一时刻只允许一个进程提交。

完整的往返：

```mermaid
graph LR
    A["远端事务 xid=1234<br/>提交于远端 LSN L"] --> B["apply_handle_commit<br/>worker.c:1026"]
    B --> C["replorigin_session_origin_lsn = L<br/>replorigin_session_origin_timestamp = T"]
    C --> D["本地事务提交<br/>xact.c:1454 replorigin_session_advance"]
    D --> E["pg_commit_ts 里记下<br/>xmin + origin + 时间戳"]
    E --> F["后来者读这一行<br/>conflict.c:62 GetTupleTransactionInfo"]
    F --> G["拿到 origin<br/>与 replorigin_session_origin 比对"]
```

## 6 DML 三件套：insert / update / delete

三个处理函数的骨架高度相似，差别在「怎么找到要改的那一行」。

### 6 INSERT

`apply_handle_insert`（`src/backend/replication/logical/worker.c:apply_handle_insert`）的流程：

1. `is_skipping_changes()` 或 `handle_streamed_transaction(...)` 命中就早退
   （`src/backend/replication/logical/worker.c:apply_handle_insert`）——前者是「这个事务被
   skip 掉了」，后者是「这条消息属于流式事务，交给流式路径」。

2. `begin_replication_step()`——开事务、压快照。

3. `logicalrep_read_insert` 解出远端 OID 与新行，`logicalrep_rel_open` 把远端
   OID 映射成本地关系（`src/backend/replication/logical/relation.c:logicalrep_rel_open`）。

4. `should_apply_changes_for_rel` 判断要不要落地。

5. `runasowner` 决定要不要切到表 owner 身份执行。

6. `create_edata_for_relation` 建执行器上下文，`slot_store_data` 把远端行
   塞进 slot，`slot_fill_defaults` 填默认值。

7. 分区表走 `apply_handle_tuple_routing`，普通表走 `ExecSimpleRelationInsert`。

真正的插入在 `apply_handle_insert_internal`（`src/backend/replication/logical/worker.c:apply_handle_insert_internal`）：

```c
// src/backend/replication/logical/worker.c:2495-2514
static void
apply_handle_insert_internal(ApplyExecutionData *edata,
							 ResultRelInfo *relinfo,
							 TupleTableSlot *remoteslot)
{
	EState	   *estate = edata->estate;

	/* Caller should have opened indexes already. */
	Assert(relinfo->ri_IndexRelationDescs != NULL ||
		   !relinfo->ri_RelationDesc->rd_rel->relhasindex ||
		   RelationGetIndexList(relinfo->ri_RelationDesc) == NIL);

	/* Caller will not have done this bit. */
	Assert(relinfo->ri_onConflictArbiterIndexes == NIL);
	InitConflictIndexes(relinfo);

	/* Do the insert. */
	TargetPrivilegesCheck(relinfo->ri_RelationDesc, ACL_INSERT);
	ExecSimpleRelationInsert(relinfo, estate, remoteslot);
}
```

`InitConflictIndexes(relinfo)` 这一句是 PG 18 唯一键冲突检测的入口：它把表上的唯一索引
装进 `ri_onConflictArbiterIndexes`，于是唯一约束冲突能被识别成
`CT_INSERT_EXISTS` 而不是一句干巴巴的 unique violation。

### 7 找行：FindReplTupleInLocalRel

UPDATE 和 DELETE 都要先找到本地对应的那一行。`src/backend/replication/logical/worker.c:FindReplTupleInLocalRel`：

```c
// src/backend/replication/logical/worker.c:2938-2998
static bool
FindReplTupleInLocalRel(ApplyExecutionData *edata, Relation localrel,
						LogicalRepRelMapEntry *relmapentry,
						TupleTableSlot *remoteslot,
						TupleTableSlot **localslot)
{
	EState	   *estate = edata->estate;
	Oid			localidxoid = relmapentry->localindexoid;
	bool		found;

	/*
	 * Regardless of the top-level operation, we're performing a read here, so
	 * check for SELECT privileges.
	 */
	TargetPrivilegesCheck(localrel, ACL_SELECT);

	*localslot = table_slot_create(localrel, &estate->es_tupleTable);

	Assert(OidIsValid(localidxoid) ||
		   (relmapentry->remoterel.replident == REPLICA_IDENTITY_FULL));

	if (OidIsValid(localidxoid))
	{
#ifdef USE_ASSERT_CHECKING
		Relation	idxrel = index_open(localidxoid, AccessShareLock);

		if (relmapentry->idxisreplident)
		{
			/*
			 * We cannot assert this is still the replica identity or primary
			 * key. DROP INDEX CONCURRENTLY and REINDEX CONCURRENTLY clear
			 * indisvalid and indisreplident without conflicting with our
			 * RowExclusiveLock, so GetRelationIdentityOrPK() may no longer
			 * return it. Unique and non-partial is what the scan actually
			 * relies on, and no DDL can take those away.
			 */
			Assert(idxrel->rd_index->indisunique);
			Assert(heap_attisnull(idxrel->rd_indextuple,
								  Anum_pg_index_indpred, NULL));
		}
		else
		{
			/* Otherwise every match is compared, so we need a whole row. */
			Assert(relmapentry->remoterel.replident == REPLICA_IDENTITY_FULL);
			Assert(IsIndexUsableForReplicaIdentityFull(idxrel,
													   relmapentry->attrmap));
		}
		index_close(idxrel, AccessShareLock);
#endif

		found = RelationFindReplTupleByIndexExt(localrel, localidxoid,
												relmapentry->idxisreplident,
												LockTupleExclusive,
												remoteslot, *localslot);
	}
	else
		found = RelationFindReplTupleSeq(localrel, LockTupleExclusive,
										 remoteslot, *localslot);

	return found;
}
```

三条要点：

1. **永远要 SELECT 权限**。哪怕最终是 DELETE，也要能读——因为要按 replica identity
   找到那行。

2. **有索引走索引，没索引走顺序扫描**。`localindexoid` 无效意味着
   远端用的是 `REPLICA IDENTITY FULL`，此时只能全表扫。

3. **锁是 `LockTupleExclusive`**——比 `RowExclusiveLock` 强，但比 `ExclusiveLock`
   弱，它不阻塞普通读写。

### 8 UPDATE 与冲突报告

`apply_handle_update_internal`（`src/backend/replication/logical/worker.c:apply_handle_update_internal`）
是冲突检测的主要现场：

```c
// src/backend/replication/logical/worker.c:2682-2766
static void
apply_handle_update_internal(ApplyExecutionData *edata,
							 ResultRelInfo *relinfo,
							 TupleTableSlot *remoteslot,
							 LogicalRepTupleData *newtup)
{
	EState	   *estate = edata->estate;
	LogicalRepRelMapEntry *relmapentry = edata->targetRel;
	Relation	localrel = relinfo->ri_RelationDesc;
	EPQState	epqstate;
	TupleTableSlot *localslot = NULL;
	ConflictTupleInfo conflicttuple = {0};
	bool		found;
	MemoryContext oldctx;

	EvalPlanQualInit(&epqstate, estate, NULL, NIL, -1, NIL);

	INJECTION_POINT("apply-update-before-open-indices", NULL);

	ExecOpenIndices(relinfo, false);

	found = FindReplTupleInLocalRel(edata, localrel, relmapentry,
									remoteslot, &localslot);

	/*
	 * Tuple found.
	 *
	 * Note this will fail if there are other conflicting unique indexes.
	 */
	if (found)
	{
		/*
		 * Report the conflict if the tuple was modified by a different
		 * origin.
		 */
		if (GetTupleTransactionInfo(localslot, &conflicttuple.xmin,
									&conflicttuple.origin, &conflicttuple.ts) &&
			conflicttuple.origin != replorigin_session_origin)
		{
			TupleTableSlot *newslot;

			/* Store the new tuple for conflict reporting */
			newslot = table_slot_create(localrel, &estate->es_tupleTable);
			slot_store_data(newslot, relmapentry, newtup);

			conflicttuple.slot = localslot;

			ReportApplyConflict(estate, relinfo, LOG, CT_UPDATE_ORIGIN_DIFFERS,
								remoteslot, newslot,
								list_make1(&conflicttuple));
		}

		/* Process and store remote tuple in the slot */
		oldctx = MemoryContextSwitchTo(GetPerTupleMemoryContext(estate));
		slot_modify_data(remoteslot, localslot, relmapentry, newtup);
		MemoryContextSwitchTo(oldctx);

		EvalPlanQualSetSlot(&epqstate, remoteslot);

		InitConflictIndexes(relinfo);

		/* Do the actual update. */
		TargetPrivilegesCheck(relinfo->ri_RelationDesc, ACL_UPDATE);
		ExecSimpleRelationUpdate(relinfo, estate, &epqstate, localslot,
								 remoteslot);
	}
	else
	{
		TupleTableSlot *newslot = localslot;

		/* Store the new tuple for conflict reporting */
		slot_store_data(newslot, relmapentry, newtup);

		/*
		 * The tuple to be updated could not be found.  Do nothing except for
		 * emitting a log message.
		 */
		ReportApplyConflict(estate, relinfo, LOG, CT_UPDATE_MISSING,
							remoteslot, newslot, list_make1(&conflicttuple));
	}

	/* Cleanup. */
	ExecCloseIndices(relinfo);
	EvalPlanQualEnd(&epqstate);
}
```

读法：

- **找到了行**：先查这行的 origin。如果 origin 不是本会话的 origin，说明这行是
  别人（本地用户或另一个订阅）改的 → 报 `CT_UPDATE_ORIGIN_DIFFERS`。
  **然后照样更新**。这个分支只报告来源差异，后续更新仍可能违反唯一约束。
- **没找到行**：报 `CT_UPDATE_MISSING`，**什么都不做**——没有 INSERT，也没有报错。

`INJECTION_POINT("apply-update-before-open-indices", NULL)` 是给测试用的注入点，
位置在 `ExecOpenIndices` 之前，可以用来构造「索引打开就失败」这类场景。

DELETE 的对应逻辑在 `src/backend/replication/logical/worker.c:apply_handle_delete_internal`：
找到行且 origin 不同 → `CT_DELETE_ORIGIN_DIFFERS`；找不到行 →
`CT_DELETE_MISSING`，不做事。

### 9 分区表：apply_handle_tuple_routing

分区表不能直接往父表写。

`apply_handle_tuple_routing`（`src/backend/replication/logical/worker.c:apply_handle_tuple_routing` 起）
用一个「假」的 `ModifyTableState`（就是 `ApplyExecutionData` 里的 `mtstate` 字段）
驱动 `ExecFindPartition`，把行路由到具体分区，
再对分区调用同一套 insert/update/delete 内部函数。

字段注释写得很清楚：`/* dummy ModifyTable state */`
（`src/backend/replication/logical/worker.c:mtstate`）。

## 7 流式事务：spool 文件与回放

大事务不能一直占着一个本地事务等它发完——发布端会把大事务切成一段段
「流」发过来。订阅端的处理方式是：**先把流存到本地文件，等事务结束再回放。**

### 10 五种事务处理动作

`src/backend/replication/logical/worker.c:TRANS_LEADER_APPLY` 定义了五种 `TransApplyAction`：

```c
// src/backend/replication/logical/worker.c:260-270
typedef enum
{
	/* The action for non-streaming transactions. */
	TRANS_LEADER_APPLY,

	/* Actions for streaming transactions. */
	TRANS_LEADER_SERIALIZE,
	TRANS_LEADER_SEND_TO_PARALLEL,
	TRANS_LEADER_PARTIAL_SERIALIZE,
	TRANS_PARALLEL_APPLY,
} TransApplyAction;
```

| 动作 | 谁在用 | 语义 |
| --- | --- | --- |
| `TRANS_LEADER_APPLY` | leader，非流式 | 直接落地 |
| `TRANS_LEADER_SERIALIZE` | leader，流式 | 写进 spool 文件，等结束时回放 |
| `TRANS_LEADER_SEND_TO_PARALLEL` | leader，流式 | 交给并行 worker 落地 |
| `TRANS_LEADER_PARTIAL_SERIALIZE` | leader，流式 | 前半段送并行 worker，后半段写文件 |
| `TRANS_PARALLEL_APPLY` | 并行 worker | 直接落地 |

判定入口是 `src/backend/replication/logical/worker.c:get_transaction_apply_action`：

```c
// src/backend/replication/logical/worker.c:5232-5273
static TransApplyAction
get_transaction_apply_action(TransactionId xid, ParallelApplyWorkerInfo **winfo)
{
	*winfo = NULL;

	if (am_parallel_apply_worker())
	{
		return TRANS_PARALLEL_APPLY;
	}

	/*
	 * If we are processing this transaction using a parallel apply worker
	 * then either we send the changes to the parallel worker or if the worker
	 * is busy then serialize the changes to the file which will later be
	 * processed by the parallel worker.
	 */
	*winfo = pa_find_worker(xid);

	if (*winfo && (*winfo)->serialize_changes)
	{
		return TRANS_LEADER_PARTIAL_SERIALIZE;
	}
	else if (*winfo)
	{
		return TRANS_LEADER_SEND_TO_PARALLEL;
	}

	/*
	 * If there is no parallel worker involved to process this transaction
	 * then we either directly apply the change or serialize it to a file
	 * which will later be applied when the transaction finish message is
	 * processed.
	 */
	else if (in_streamed_transaction)
	{
		return TRANS_LEADER_SERIALIZE;
	}
	else
	{
		return TRANS_LEADER_APPLY;
	}
}
```

### 11 spool 文件与回放

消息落盘由 `stream_write_change`（`src/backend/replication/logical/worker.c:stream_write_change`）
完成，文件放在 worker 自己的 `FileSet` 里（`MyLogicalRepWorker->stream_fileset`，
字段定义在 `src/include/replication/worker_internal.h:stream_fileset`）。

子事务的信息另写一份文件，`SubXactInfo` 结构在
`src/backend/replication/logical/worker.c:SubXactInfo`。

回放在 `apply_spooled_messages`（`src/backend/replication/logical/worker.c:apply_spooled_messages`），
核心是把文件里的记录一条一条再喂给 `apply_dispatch`：

```c
// src/backend/replication/logical/worker.c:2093-2134
	nchanges = 0;
	while (true)
	{
		StringInfoData s2;
		size_t		nbytes;
		int			len;

		CHECK_FOR_INTERRUPTS();

		/* read length of the on-disk record */
		nbytes = BufFileReadMaybeEOF(stream_fd, &len, sizeof(len), true);

		/* have we reached end of the file? */
		if (nbytes == 0)
			break;

		/* do we have a correct length? */
		if (len <= 0)
			elog(ERROR, "incorrect length %d in streaming transaction's changes file \"%s\"",
				 len, path);

		/* make sure we have sufficiently large buffer */
		buffer = repalloc(buffer, len);

		/* and finally read the data into the buffer */
		BufFileReadExact(stream_fd, buffer, len);

		BufFileTell(stream_fd, &fileno, &offset);

		/* init a stringinfo using the buffer and call apply_dispatch */
		initReadOnlyStringInfo(&s2, buffer, len);

		/* Ensure we are reading the data into our memory context. */
		oldcxt = MemoryContextSwitchTo(ApplyMessageContext);

		apply_dispatch(&s2);

		MemoryContextReset(ApplyMessageContext);

		MemoryContextSwitchTo(oldcxt);

		nchanges++;
```

注意 `apply_dispatch` 被复用了——流式事务回放走的是**和实时消息完全相同**的
处理路径。

这也解释了为什么流式事务里 `RELATION`、`TYPE` 消息会被特殊对待
（`handle_streamed_transaction` 的注释说：publisher 未必在流式事务后补发
relation/type 消息，所以 leader 与 parallel worker 都得自己处理）。

事务结束时，`apply_handle_stream_commit`（`src/backend/replication/logical/worker.c:apply_handle_stream_commit`）
在 `TRANS_LEADER_APPLY` 分支里先 `apply_spooled_messages` 回放，再
`apply_handle_commit_internal` 提交：

```c
// src/backend/replication/logical/worker.c:2187-2202
		case TRANS_LEADER_APPLY:

			/*
			 * The transaction has been serialized to file, so replay all the
			 * spooled operations.
			 */
			apply_spooled_messages(MyLogicalRepWorker->stream_fileset, xid,
								   commit_data.commit_lsn);

			apply_handle_commit_internal(&commit_data);

			/* Unlink the files with serialized changes and subxact info. */
			stream_cleanup_files(MyLogicalRepWorker->subid, xid);

			elog(DEBUG1, "finished processing the STREAM COMMIT command");
			break;
```

`stream_cleanup_files` 把 spool 文件删掉。文件放在 `FileSet` 里而不是裸路径，
是为了让并行 worker 也能通过 DSM 找到同一份文件。

### 12 流式事务与 skip 的关系

`src/backend/replication/logical/worker.c:skip_xact_finish_lsn` 有一段长注释讲清楚了限制：

> 一旦开始 skip 某个远端事务，就一直 skip 到它结束，即使 `pg_subscription`
> 被改、`skiplsn` 被重置也一样。而且在 streaming 模式下（streaming = on），
> **接收与落盘阶段不跳过**，只在开始 apply 时才决定跳不跳。
> …**并行 apply worker 用不了 skip**，因为拿不到事务的结束 LSN 就没法判断。

这就是为什么 `pa_can_start` 里有一条 `if (!XLogRecPtrIsInvalid(MySubscription->skiplsn)) return false;`
（`src/backend/replication/logical/applyparallelworker.c:pa_can_start`）。

## 8 两阶段提交

发布端开启 `two_phase` 后，事务会先 PREPARE 再 COMMIT。订阅端要复现这个语义，
否则本地和远端的提交顺序就没法对齐。

四个处理函数：

| 消息 | 函数 | 位置 |
| --- | --- | --- |
| BEGIN PREPARE (`'b'`) | `apply_handle_begin_prepare` | `worker.c` |
| PREPARE (`'P'`) | `apply_handle_prepare` | `worker.c` |
| COMMIT PREPARED (`'K'`) | `apply_handle_commit_prepared` | `worker.c` |
| ROLLBACK PREPARED (`'r'`) | `apply_handle_rollback_prepared` | `worker.c` |
| STREAM PREPARE (`'p'`) | `apply_handle_stream_prepare` | `worker.c` |

`apply_handle_prepare` 的核心在 `apply_handle_prepare_internal`
（`src/backend/replication/logical/worker.c:apply_handle_prepare_internal`）：

```c
// src/backend/replication/logical/worker.c:1081-1113
static void
apply_handle_prepare_internal(LogicalRepPreparedTxnData *prepare_data)
{
	char		gid[GIDSIZE];

	/*
	 * Compute unique GID for two_phase transactions. We don't use GID of
	 * prepared transaction sent by server as that can lead to deadlock when
	 * we have multiple subscriptions from same node point to publications on
	 * the same node. See comments atop worker.c
	 */
	TwoPhaseTransactionGid(MySubscription->oid, prepare_data->xid,
						   gid, sizeof(gid));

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

两处设计值得记：

1. **GID 不是远端发来的那个**。本地用 `TwoPhaseTransactionGid(订阅 OID, 远端 xid)`
   重新算一个。注释说了原因：多个订阅从同一个节点指向同一个节点上的不同
   publication 时，用远端 GID 会死锁。

2. **prepare 也要写 origin**。origin 的进度要在 prepare 点就推进，
   否则崩溃重启后会重复 prepare。

`apply_handle_commit_prepared`（`src/backend/replication/logical/worker.c:apply_handle_commit_prepared`）
调 `FinishPreparedTransaction(gid, true)` 真正把本地 prepared xact 提交掉。

然后 `store_flush_position(prepare_data.end_lsn, XactLastCommitEnd)`。

提交之前，origin 的 LSN 与时间戳也被推到 prepare 点
（`src/backend/replication/logical/worker.c:apply_handle_commit_prepared`）。

`apply_handle_rollback_prepared`（`src/backend/replication/logical/worker.c:apply_handle_rollback_prepared`）
有一处容错：它先 `LookupGXact` 查本地有没有这个 prepared xact，
**查不到就整段跳过**。

理由是 prepare 可能发生在 walsender 还没到一致点之前，
订阅端压根没收到过 PREPARE。

two_phase 不是一上来就生效的。`src/backend/replication/logical/worker.c:run_apply_worker`
写得很清楚：即使用户设了 two_phase，它先停在 `PENDING` 状态，
**等所有表的同步都到了 READY** 才切到 `ENABLED` 并重启 apply worker：

```c
// src/backend/replication/logical/worker.c:4652-4671
	if (MySubscription->twophasestate == LOGICALREP_TWOPHASE_STATE_PENDING &&
		AllTablesyncsReady())
	{
		/* Start streaming with two_phase enabled */
		options.proto.logical.twophase = true;
		walrcv_startstreaming(LogRepWorkerWalRcvConn, &options);

		StartTransactionCommand();

		/*
		 * Updating pg_subscription might involve TOAST table access, so
		 * ensure we have a valid snapshot.
		 */
		PushActiveSnapshot(GetTransactionSnapshot());

		UpdateTwoPhaseState(MySubscription->oid, LOGICALREP_TWOPHASE_STATE_ENABLED);
		MySubscription->twophasestate = LOGICALREP_TWOPHASE_STATE_ENABLED;
		PopActiveSnapshot();
		CommitTransactionCommand();
	}
```

## 9 表同步的两阶段：copy data → 增量

**COPY 正在读订单 1，发布端把金额从 100 改成了 120。谁来补这 20 元？**

先假设开启了 `copy_data`，目标表为空。下面的 8、10、11 表示发布端 WAL 中的相对位置，便于比较先后。第 ⑤ 步给出另一种起点。

<style>
.pg-handoff {border:1px solid #94a3b8;border-radius:14px;padding:16px;margin:20px 0;overflow-wrap:anywhere}
.pg-handoff label {display:inline-block;color:inherit;font-size:inherit;border:1px solid #94a3b8;border-radius:8px;padding:6px 10px;margin:4px;cursor:pointer}
.pg-handoff label:has(:checked) {background:#0f766e;color:white}
.pg-handoff label:focus-within {outline:3px solid #d97706}
.pg-handoff input[type=radio] {position:absolute;opacity:0;width:1px;height:1px}
.pg-handoff section {padding:12px;border-left:3px solid #0d9488;margin-top:10px}
@supports selector(:has(*)) {
.pg-handoff section {display:none}
.pg-handoff:has(#pg-handoff-0:checked) section:nth-child(1) {display:block}
.pg-handoff:has(#pg-handoff-1:checked) section:nth-child(2) {display:block}
.pg-handoff:has(#pg-handoff-2:checked) section:nth-child(3) {display:block}
.pg-handoff:has(#pg-handoff-3:checked) section:nth-child(4) {display:block}
.pg-handoff:has(#pg-handoff-4:checked) section:nth-child(5) {display:block}
}
@media (prefers-reduced-motion:no-preference) { .pg-handoff section {animation:pgStep .25s ease-out} }
@keyframes pgStep {from {opacity:.4;transform:translateY(5px)} to {opacity:1;transform:translateY(0)}}
</style>
<div class="pg-handoff" role="group" aria-label="表同步 · 谁负责 orders？">
<strong>表同步 · 谁负责 orders？</strong><div>
<label><input type="radio" name="pg-handoff" id="pg-handoff-0" checked>① 快照</label>
<label><input type="radio" name="pg-handoff" id="pg-handoff-1">② 并发更新</label>
<label><input type="radio" name="pg-handoff" id="pg-handoff-2">③ 追赶</label>
<label><input type="radio" name="pg-handoff" id="pg-handoff-3">④ 接管</label>
<label><input type="radio" name="pg-handoff" id="pg-handoff-4">⑤ 换个起点</label>
</div><div aria-live="polite">
<section><strong>d · 发布端 100　｜　COPY 读取 100</strong><p>表同步 worker 用自己的逻辑槽建立一致性快照，快照与解码起点配套。假设起点是 8。</p></section>
<section><strong>d · 发布端 120　｜　COPY 仍读取 100</strong><p>位置 10 提交更新。快照固定，COPY 不会中途改读 120。主 apply 即使读到这次更新，也先过滤掉这张表。</p></section>
<section><strong>f · 已复制 100　｜　表同步 worker 补到 120</strong><p>主 apply 已到 10，表同步还在 8。双方取较大的 10 作目标，表同步 worker 从独立槽读出更新。等待与追赶只在共享内存中表示。</p></section>
<section><strong>s → r · 订阅端 120　｜　主 apply 接手</strong><p>表同步 worker 达到目标，记录实际完成位置并退出。主 apply 达到该位置后将表设为 READY。位置 11 的后续事务交给主 apply。</p></section>
<section><strong>表同步从 10 起步　｜　主 apply 还在 8</strong><p>如果 120 已在快照中，COPY 直接带来 120。追赶目标仍是 10，表同步可能一行都不用补。主 apply 会过滤已经覆盖的旧变化。</p></section>
</div></div>

在订阅端执行下列查询。小表可能第一次就看到 `r`。查不到 `SYNCWAIT` 和 `CATCHUP` 很正常，它们没有写入[系统目录](https://www.postgresql.org/docs/18/catalog-pg-subscription-rel.html)。

```sql
SELECT r.srrelid::regclass AS table_name, r.srsubstate, r.srsublsn,
       w.pid AS sync_pid, w.received_lsn
FROM pg_subscription s
JOIN pg_subscription_rel r ON r.srsubid = s.oid
LEFT JOIN pg_stat_subscription w ON w.subid = s.oid AND w.relid = r.srrelid
WHERE s.subname = 'orders_sub';
```

`received_lsn` 来自该表的同步进程。进程退出后，左连接保留表状态，进程字段为空。若长时间停在 `d`，查看订阅端日志和 `sync_error_count`，检查发布端的 SELECT 权限以及目标表是否已有冲突行。

一张新表加入订阅后，要经历「先搬存量、再补增量」两个阶段。状态机定义在
`src/include/catalog/pg_subscription_rel.h:SUBREL_STATE_INIT`：

```c
// src/include/catalog/pg_subscription_rel.h:62-74
#define SUBREL_STATE_INIT		'i' /* initializing (sublsn NULL) */
#define SUBREL_STATE_DATASYNC	'd' /* data is being synchronized (sublsn
									 * NULL) */
#define SUBREL_STATE_FINISHEDCOPY 'f'	/* tablesync copy phase is completed
										 * (sublsn NULL) */
#define SUBREL_STATE_SYNCDONE	's' /* synchronization finished in front of
									 * apply (sublsn set) */
#define SUBREL_STATE_READY		'r' /* ready (sublsn set) */

/* These are never stored in the catalog, we only use them for IPC. */
#define SUBREL_STATE_UNKNOWN	'\0'	/* unknown state */
#define SUBREL_STATE_SYNCWAIT	'w' /* waiting for sync */
#define SUBREL_STATE_CATCHUP	'c' /* catching up with apply */
```

前五个会存进 `pg_subscription_rel`；后三个（`UNKNOWN` / `SYNCWAIT` / `CATCHUP`）
只在进程间通信时用，不落盘。

### 13 COPY 阶段

tablesync worker 的入口是 `LogicalRepSyncTableStart`
（`src/backend/replication/logical/tablesync.c:LogicalRepSyncTableStart`）。它做的事情按顺序是：

1. 读当前状态，已经是 `SYNCDONE` / `READY` / `UNKNOWN` 就直接退出。

2. 算 tablesync 自己的 slot 名（`ReplicationSlotNameForTablesync`，
   `src/backend/replication/logical/tablesync.c:ReplicationSlotNameForTablesync`，格式
   `pg_<subid>_sync_<relid>_<system_identifier>`）。

3. 连发布端，用 **slot 名**当 application_name，这样同步复制能区分
   tablesync worker 和 leader apply worker。

4. 把状态置成 `DATASYNC`，在发布端开一个
   `BEGIN READ ONLY ISOLATION LEVEL REPEATABLE READ` 事务。

5. 在发布端建一个**持久逻辑槽**（`walrcv_create_slot` 的 temporary 参数传
   `false`，用于支持同步中断后恢复），用
   `CRS_USE_SNAPSHOT`——让槽的快照与 COPY 看到的数据一致
   （`src/backend/replication/logical/tablesync.c:LogicalRepSyncTableStart`）。

6. 把 origin 推进到槽的位置，并 `replorigin_session_setup`。

7. `copy_table(rel)` 拉数据。

8. 把状态置成 `FINISHEDCOPY`，等 leader 说「可以追了」。

`copy_table`（`src/backend/replication/logical/tablesync.c:copy_table`）会根据情况拼
不同的 COPY 命令。

普通表且无行过滤 → `COPY tbl (cols) TO STDOUT`；
有行过滤或是分区父表 → `COPY (SELECT ... WHERE ...) TO STDOUT`；
PG 16 以上且订阅开了 binary → 加 `WITH (FORMAT binary)`。

### 14 增量阶段：SYNCDONE → READY

COPY 做完不等于可以收增量了。COPY 只覆盖了「快照那一时刻」的数据，
快照之后发布端发生的变化还在 WAL 里。tablesync worker 要把这些变化补齐，
补到 apply 已经追上的位置，才算完。

这部分在 `process_syncing_tables_for_apply`
（`src/backend/replication/logical/tablesync.c:process_syncing_tables_for_apply`）。

它由 leader apply worker 在每次提交后调用（`process_syncing_tables`，
`src/backend/replication/logical/tablesync.c:process_syncing_tables`）。

状态流转：

```mermaid
stateDiagram-v2
    [*] --> INIT
    INIT --> DATASYNC: "tablesync worker 起来<br/>建槽、COPY"
    DATASYNC --> FINISHEDCOPY: "COPY 结束"
    FINISHEDCOPY --> SYNCWAIT: "等 leader 说可以追"
    SYNCWAIT --> CATCHUP: "leader 取两方位置的较大值"
    CATCHUP --> SYNCDONE: "表同步进程已达到目标"
    SYNCDONE --> READY: "leader 到达完成位置并清理 origin"
    READY --> [*]: "正常增量复制"
```

`SYNCDONE → READY` 这一步在 `src/backend/replication/logical/tablesync.c:process_syncing_tables_for_apply`：

```c
// src/backend/replication/logical/tablesync.c:468-480
		if (rstate->state == SUBREL_STATE_SYNCDONE)
		{
			/*
			 * Apply has caught up to the position where the table sync has
			 * finished.  Mark the table as ready so that the apply will just
			 * continue to replicate it normally.
			 */
			if (current_lsn >= rstate->lsn)
			{
				char		originname[NAMEDATALEN];

				rstate->state = SUBREL_STATE_READY;
				rstate->lsn = current_lsn;
```

同一步里还有一件重要的事：**删掉 tablesync 的 origin**。

tablesync worker 用的是独立 origin（`pg_<subid>_<relid>`），
它记录这张表独立的同步进度，涵盖 COPY 起点和随后的追赶。主 apply 接管后，才清理这个 origin。可以在 `process_syncing_tables_for_apply` 中找 `Max(syncworker->relstate_lsn, current_lsn)`，再到 `process_syncing_tables_for_sync` 看实际完成位置怎样写入目录。

### 15 两阶段怎么衔接

衔接点是 `should_apply_changes_for_rel` 里那三行：

```c
// src/backend/replication/logical/worker.c:479-482
		case WORKERTYPE_APPLY:
			return (rel->state == SUBREL_STATE_READY ||
					(rel->state == SUBREL_STATE_SYNCDONE &&
					 rel->statelsn <= remote_final_lsn));
```

`rel->statelsn` 是表同步完成位置。普通事务中，`remote_final_lsn` 来自 BEGIN 消息，指向提交记录的起点。这里为什么允许相等？一致性点可能正好指向下一条记录的开头，而下一条恰好就是当前事务的提交记录。写成严格小于会漏掉边界上的事务。此处判断单条变化能否应用，转成 READY 则由表同步管理逻辑负责。

## 10 槽位同步：slotsync.c

槽位同步（slot sync）解决的是另一个问题：**备库上的 failover 逻辑槽，
主库挂了之后要能接管**。PG 17 加进来的机制，实现在
`src/backend/replication/logical/slotsync.c`。

它做的事：备库上的 slot sync worker 定期去主库查
`pg_replication_slots` 里带 `failover` 标记的槽，把这些槽的信息（LSN、catalog_xmin、
two_phase、失效原因）同步到本地；如果本地没有这个槽，就建一个。

查询语句在 `src/backend/replication/logical/slotsync.c:synchronize_slots`：

```c
// src/backend/replication/logical/slotsync.c:836-852
static bool
synchronize_slots(WalReceiverConn *wrconn)
{
#define SLOTSYNC_COLUMN_COUNT 10
	Oid			slotRow[SLOTSYNC_COLUMN_COUNT] = {TEXTOID, TEXTOID, LSNOID,
	LSNOID, XIDOID, BOOLOID, LSNOID, BOOLOID, TEXTOID, TEXTOID};

	WalRcvExecResult *res;
	TupleTableSlot *tupslot;
	List	   *remote_slot_list = NIL;
	bool		some_slot_updated = false;
	bool		started_tx = false;
	const char *query = "SELECT slot_name, plugin, confirmed_flush_lsn,"
		" restart_lsn, catalog_xmin, two_phase, two_phase_at, failover,"
		" database, invalidation_reason"
		" FROM pg_catalog.pg_replication_slots"
		" WHERE failover and NOT temporary";
```

注意 `WHERE failover and NOT temporary`——同步的是**永久的 failover 槽**。

逐槽同步在 `synchronize_one_slot`（`src/backend/replication/logical/slotsync.c:synchronize_one_slot`）。
它有一段安全检查：

```c
// src/backend/replication/logical/slotsync.c:659-679
	/*
	 * Make sure that concerned WAL is received and flushed before syncing
	 * slot to target lsn received from the primary server.
	 */
	latestFlushPtr = GetStandbyFlushRecPtr(NULL);
	if (remote_slot->confirmed_lsn > latestFlushPtr)
	{
		/*
		 * Can get here only if GUC 'synchronized_standby_slots' on the
		 * primary server was not configured correctly.
		 */
		ereport(AmLogicalSlotSyncWorkerProcess() ? LOG : ERROR,
				errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
				errmsg("skipping slot synchronization because the received slot sync"
					   " LSN %X/%X for slot \"%s\" is ahead of the standby position %X/%X",
					   LSN_FORMAT_ARGS(remote_slot->confirmed_lsn),
					   remote_slot->name,
					   LSN_FORMAT_ARGS(latestFlushPtr)));

		return false;
	}
```

**本地 WAL 没收到那个位置，就不能同步槽**——否则槽的 LSN 会指向本地还没有的 WAL。
`slot sync` 的 worker 入口是 `ReplSlotSyncWorkerMain`
（`src/backend/replication/logical/slotsync.c:ReplSlotSyncWorkerMain`）。

槽位同步与表同步是**两回事**，别混：

|  | 表同步（tablesync） | 槽位同步（slotsync） |
| --- | --- | --- |
| 解决什么 | 新表加进订阅后搬存量数据 | 备库接管 failover 逻辑槽 |
| 在哪 | `tablesync.c` | `slotsync.c` |
| 谁做 | tablesync worker | slot sync worker |
| 跟 apply 的关系 | 交接点是 `SUBREL_STATE_READY` | 交接点是槽的 LSN 与本地 WAL 位置 |

## 11 冲突检测与回放结果

同样是订单 1 在订阅端被人改过，结果取决于本次操作。先根据[PG18 冲突说明](https://www.postgresql.org/docs/18/logical-replication-conflicts.html)判断，再看源码。

<style>
.pg-conflict {border:1px solid #94a3b8;border-radius:14px;padding:16px;margin:20px 0;overflow-wrap:anywhere}
.pg-conflict label {display:inline-block;color:inherit;font-size:inherit;border:1px solid #94a3b8;border-radius:8px;padding:6px 10px;margin:4px;cursor:pointer}
.pg-conflict label:has(:checked) {background:#0f766e;color:white}
.pg-conflict label:focus-within {outline:3px solid #d97706}
.pg-conflict input[type=radio] {position:absolute;opacity:0;width:1px;height:1px}
.pg-conflict section {padding:12px;border-left:3px solid #0d9488;margin-top:10px}
@supports selector(:has(*)) {
.pg-conflict section {display:none}
.pg-conflict:has(#pg-conflict-0:checked) section:nth-child(1) {display:block}
.pg-conflict:has(#pg-conflict-1:checked) section:nth-child(2) {display:block}
.pg-conflict:has(#pg-conflict-2:checked) section:nth-child(3) {display:block}
}
@media (prefers-reduced-motion:no-preference) { .pg-conflict section {animation:pgStep .25s ease-out} }
@keyframes pgStep {from {opacity:.4;transform:translateY(5px)} to {opacity:1;transform:translateY(0)}}
</style>
<div class="pg-conflict" role="group" aria-label="假设发布端提交一笔事务">
<strong>假设发布端提交一笔事务</strong><div>
<label><input type="radio" name="pg-conflict" id="pg-conflict-0" checked>目标行消失</label>
<label><input type="radio" name="pg-conflict" id="pg-conflict-1">来源不同</label>
<label><input type="radio" name="pg-conflict" id="pg-conflict-2">主键重复</label>
</div><div aria-live="polite">
<section><strong>UPDATE 找不到 id = 1 → 跳过这一行</strong><p>记录 update_missing。订阅端不会自动补 INSERT，同一事务的其他变化仍可执行。即使复制进度前进，两端也可能少一行。</p></section>
<section><strong>UPDATE 找到行 → 继续更新</strong><p>开启 track_commit_timestamp 且能查到不同来源时，记录 update_origin_differs。若没有其他错误，发布端传来的值会写入。</p></section>
<section><strong>INSERT 再写 id = 1 → 事务失败</strong><p>记录 insert_exists。主键冲突会使本次事务回滚，后续事务无法越过故障点。先核对两端数据和写入来源，修复冲突后再确认回放恢复。</p></section>
</div></div>

### 16 冲突类型

`src/include/replication/conflict.h:CT_INSERT_EXISTS`：

```c
// src/include/replication/conflict.h:31-59
typedef enum
{
	/* The row to be inserted violates unique constraint */
	CT_INSERT_EXISTS,

	/* The row to be updated was modified by a different origin */
	CT_UPDATE_ORIGIN_DIFFERS,

	/* The updated row value violates unique constraint */
	CT_UPDATE_EXISTS,

	/* The row to be updated is missing */
	CT_UPDATE_MISSING,

	/* The row to be deleted was modified by a different origin */
	CT_DELETE_ORIGIN_DIFFERS,

	/* The row to be deleted is missing */
	CT_DELETE_MISSING,

	/* The row to be inserted/updated violates multiple unique constraint */
	CT_MULTIPLE_UNIQUE_CONFLICTS,

	/*
	 * Other conflicts, such as exclusion constraint violations, involve more
	 * complex rules than simple equality checks. These conflicts are left for
	 * future improvements.
	 */
} ConflictType;
```

七种类型，两两对应「insert / update / delete」三种操作：

| 冲突类型 | 触发条件 | 报在哪 |
| --- | --- | --- |
| `CT_INSERT_EXISTS` | 插入的行撞上本地已有行的唯一键 | `apply_handle_insert_internal` 走 `ExecSimpleRelationInsert`，由唯一约束触发 |
| `CT_UPDATE_ORIGIN_DIFFERS` | 要更新的行被**别的 origin** 改过 | `worker.c` |
| `CT_UPDATE_EXISTS` | 更新后的值撞上唯一键 | `ExecSimpleRelationUpdate` 触发 |
| `CT_UPDATE_MISSING` | 要更新的行不存在 | `worker.c` |
| `CT_DELETE_ORIGIN_DIFFERS` | 要删的行被**别的 origin** 改过 | `worker.c` |
| `CT_DELETE_MISSING` | 要删的行不存在 | `worker.c` |
| `CT_MULTIPLE_UNIQUE_CONFLICTS` | 同时撞上多个唯一索引 | `InitConflictIndexes` 收集多个 arbiter 时 |

类型到名字的映射在 `src/backend/replication/logical/conflict.c:ConflictTypeNames`：

```c
// src/backend/replication/logical/conflict.c:26-34
static const char *const ConflictTypeNames[] = {
	[CT_INSERT_EXISTS] = "insert_exists",
	[CT_UPDATE_ORIGIN_DIFFERS] = "update_origin_differs",
	[CT_UPDATE_EXISTS] = "update_exists",
	[CT_UPDATE_MISSING] = "update_missing",
	[CT_DELETE_ORIGIN_DIFFERS] = "delete_origin_differs",
	[CT_DELETE_MISSING] = "delete_missing",
	[CT_MULTIPLE_UNIQUE_CONFLICTS] = "multiple_unique_conflicts"
};
```

**枚举顺序不能随便改**。`src/include/replication/conflict.h` 的注释说明了：
这个枚举的顺序直接对应统计项的下标。

### 17 报冲突

`ReportApplyConflict`（`src/backend/replication/logical/conflict.c:ReportApplyConflict`）：

```c
// src/backend/replication/logical/conflict.c:102-131
void
ReportApplyConflict(EState *estate, ResultRelInfo *relinfo, int elevel,
					ConflictType type, TupleTableSlot *searchslot,
					TupleTableSlot *remoteslot, List *conflicttuples)
{
	Relation	localrel = relinfo->ri_RelationDesc;
	StringInfoData err_detail;

	initStringInfo(&err_detail);

	/* Form errdetail message by combining conflicting tuples information. */
	foreach_ptr(ConflictTupleInfo, conflicttuple, conflicttuples)
		errdetail_apply_conflict(estate, relinfo, type, searchslot,
								 conflicttuple->slot, remoteslot,
								 conflicttuple->indexoid,
								 conflicttuple->xmin,
								 conflicttuple->origin,
								 conflicttuple->ts,
								 &err_detail);

	pgstat_report_subscription_conflict(MySubscription->oid, type);

	ereport(elevel,
			errcode_apply_conflict(type),
			errmsg("conflict detected on relation \"%s.%s\": conflict=%s",
				   get_namespace_name(RelationGetNamespace(localrel)),
				   RelationGetRelationName(localrel),
				   ConflictTypeNames[type]),
			errdetail_internal("%s", err_detail.data));
}
```

`elevel` 由调用方传入。只搜 `worker.c` 会漏掉执行器的 `ERROR` 分支。可从源码根目录运行 `git grep -n -A2 'ReportApplyConflict(' -- src/backend` 对照。

错误码的选择在 `src/backend/replication/logical/conflict.c:errcode_apply_conflict`：
唯一键冲突用 `ERRCODE_UNIQUE_VIOLATION`，其余用
`ERRCODE_T_R_SERIALIZATION_FAILURE`。

详情文本由 `errdetail_apply_conflict`
（`src/backend/replication/logical/conflict.c:errdetail_apply_conflict`）拼装，分两部分：
冲突类型说明（含本地行的 xmin、origin 名字、提交时间），以及
冲突键值、本地行、远端行、replica identity 的展示。

### 18 统计记账

冲突计数落在 `pg_stat_subscription_stats`。上报入口是
`src/backend/utils/activity/pgstat_subscription.c:pgstat_report_subscription_conflict`：

```c
// src/backend/utils/activity/pgstat_subscription.c:45-55
void
pgstat_report_subscription_conflict(Oid subid, ConflictType type)
{
	PgStat_EntryRef *entry_ref;
	PgStat_BackendSubEntry *pending;

	entry_ref = pgstat_prep_pending_entry(PGSTAT_KIND_SUBSCRIPTION,
										  InvalidOid, subid, NULL);
	pending = entry_ref->pending;
	pending->conflict_count[type]++;
}
```

数组定义在 `src/include/pgstat.h:conflict_count`：
`PgStat_Counter conflict_count[CONFLICT_NUM_TYPES];`

视图定义在 `src/backend/catalog/system_views.sql:pg_stat_get_subscription_stats`：

```sql
-- src/backend/catalog/system_views.sql:1384-1399
CREATE VIEW pg_stat_subscription_stats AS
    SELECT
        ss.subid,
        s.subname,
        ss.apply_error_count,
        ss.sync_error_count,
        ss.confl_insert_exists,
        ss.confl_update_origin_differs,
        ss.confl_update_exists,
        ss.confl_update_missing,
        ss.confl_delete_origin_differs,
        ss.confl_delete_missing,
        ss.confl_multiple_unique_conflicts,
        ss.stats_reset
    FROM pg_subscription as s,
         pg_stat_get_subscription_stats(s.oid) as ss;
```

七种冲突各一列，加上 `apply_error_count`（apply 侧报错次数）与
`sync_error_count`（表同步侧报错次数）。

### 19 从日志追到执行器

`worker.c` 在目标行缺失或来源不同时用 `LOG` 报告。唯一索引检查走 `src/backend/executor/execReplication.c`，其中 `ReportApplyConflict` 收到 `ERROR`，当前事务失败。默认会重试，若设置 `disable_on_error = true`，错误会禁用订阅。

```sql
SELECT subname, apply_error_count, confl_insert_exists, confl_update_exists,
       confl_update_missing, confl_update_origin_differs, stats_reset
FROM pg_stat_subscription_stats WHERE subname = 'orders_sub';
```

计数增长时，按日志里的关系名、键值和事务位置核对两端。反复重试同一事务可能增加多次计数。修复数据后检查订阅是否启用、进度是否恢复、同一事务的其他行是否完整。`ALTER SUBSCRIPTION ... SKIP` 会跳过整个远端事务，先评估并准备补齐其中的全部变更。

## 12 并行 apply

并行 apply 的目标：把一个**大**流式事务里的多条 DML 分给多个进程同时落地，
但**提交顺序**仍然与发布端一致。

### 20 三块共享内存

`src/include/replication/worker_internal.h:ParallelApplyWorkerShared` 的 `ParallelApplyWorkerShared`
是 leader 与并行 worker 之间共享的段：

```c
// src/include/replication/worker_internal.h:138-183
typedef struct ParallelApplyWorkerShared
{
	slock_t		mutex;

	TransactionId xid;

	/*
	 * State used to ensure commit ordering.
	 *
	 * The parallel apply worker will set it to PARALLEL_TRANS_FINISHED after
	 * handling the transaction finish commands while the apply leader will
	 * wait for it to become PARALLEL_TRANS_FINISHED before proceeding in
	 * transaction finish commands (e.g. STREAM_COMMIT/STREAM_PREPARE/
	 * STREAM_ABORT).
	 */
	ParallelTransState xact_state;

	/* Information from the corresponding LogicalRepWorker slot. */
	uint16		logicalrep_worker_generation;
	int			logicalrep_worker_slot_no;

	/*
	 * Indicates whether there are pending streaming blocks in the queue. The
	 * parallel apply worker will check it before starting to wait.
	 */
	pg_atomic_uint32 pending_stream_count;

	/*
	 * XactLastCommitEnd from the parallel apply worker. This is required by
	 * the leader worker so it can update the lsn_mappings.
	 */
	XLogRecPtr	last_commit_end;

	/*
	 * After entering PARTIAL_SERIALIZE mode, the leader apply worker will
	 * serialize changes to the file, and share the fileset with the parallel
	 * apply worker when processing the transaction finish command. Then the
	 * parallel apply worker will apply all the spooled messages.
	 *
	 * FileSet is used here instead of SharedFileSet because we need it to
	 * survive after releasing the shared memory so that the leader apply
	 * worker can re-use the same fileset for the next streaming transaction.
	 */
	PartialFileSetState fileset_state;
	FileSet		fileset;
} ParallelApplyWorkerShared;
```

三段状态：

- `xact_state`（`PARALLEL_TRANS_UNKNOWN` / `STARTED` / `FINISHED`，
  枚举在 `src/include/replication/worker_internal.h:ParallelTransState`）——**提交顺序的闸门**。
  并行 worker 处理完事务收尾命令后置 `FINISHED`，leader 在处理
  STREAM_COMMIT / STREAM_PREPARE / STREAM_ABORT 之前要等它。
- `pending_stream_count`——还有几段流没被并行 worker 取走。
- `fileset_state`（`FS_EMPTY` / `FS_SERIALIZE_IN_PROGRESS` / `FS_SERIALIZE_DONE` /
  `FS_READY`，枚举在 `src/include/replication/worker_internal.h:PartialFileSetState`）——
  文件集在 leader 与并行 worker 之间的交接状态。

除了这段共享结构，还有两个共享内存队列：一个传数据（leader → worker），
一个传错误（worker → leader）。它们在 `pa_setup_dsm`
（`src/backend/replication/logical/applyparallelworker.c:pa_setup_dsm`）里创建：

```c
// src/backend/replication/logical/applyparallelworker.c:375-390
	/* Set up message queue for the worker. */
	mq = shm_mq_create(shm_toc_allocate(toc, queue_size), queue_size);
	shm_toc_insert(toc, PARALLEL_APPLY_KEY_MQ, mq);
	shm_mq_set_sender(mq, MyProc);

	/* Attach the queue. */
	winfo->mq_handle = shm_mq_attach(mq, seg, NULL);

	/* Set up error queue for the worker. */
	mq = shm_mq_create(shm_toc_allocate(toc, error_queue_size),
					   error_queue_size);
	shm_toc_insert(toc, PARALLEL_APPLY_KEY_ERROR_QUEUE, mq);
	shm_mq_set_receiver(mq, MyProc);

	/* Attach the queue. */
	winfo->error_mq_handle = shm_mq_attach(mq, seg, NULL);
```

### 21 什么时候能起并行 worker

`pa_can_start`（`src/backend/replication/logical/applyparallelworker.c:pa_can_start`）
有五道闸门：

```c
// src/backend/replication/logical/applyparallelworker.c:264-316
static bool
pa_can_start(void)
{
	/* Only leader apply workers can start parallel apply workers. */
	if (!am_leader_apply_worker())
		return false;

	/*
	 * It is good to check for any change in the subscription parameter to
	 * avoid the case where for a very long time the change doesn't get
	 * reflected. This can happen when there is a constant flow of streaming
	 * transactions that are handled by parallel apply workers.
	 *
	 * It is better to do it before the below checks so that the latest values
	 * of subscription can be used for the checks.
	 */
	maybe_reread_subscription();

	/*
	 * Don't start a new parallel apply worker if the subscription is not
	 * using parallel streaming mode, or if the publisher does not support
	 * parallel apply.
	 */
	if (!MyLogicalRepWorker->parallel_apply)
		return false;

	/*
	 * Don't start a new parallel worker if user has set skiplsn as it's
	 * possible that they want to skip the streaming transaction. For
	 * streaming transactions, we need to serialize the transaction to a file
	 * so that we can get the last LSN of the transaction to judge whether to
	 * skip before starting to apply the change.
	 *
	 * One might think that we could allow parallelism if the first lsn of the
	 * transaction is greater than skiplsn, but we don't send it with the
	 * STREAM START message, and it doesn't seem worth sending the extra eight
	 * bytes with the STREAM START to enable parallelism for this case.
	 */
	if (!XLogRecPtrIsInvalid(MySubscription->skiplsn))
		return false;

	/*
	 * For streaming transactions that are being applied using a parallel
	 * apply worker, we cannot decide whether to apply the change for a
	 * relation that is not in the READY state (see
	 * should_apply_changes_for_rel) as we won't know remote_final_lsn by that
	 * time. So, we don't start the new parallel apply worker in this case.
	 */
	if (!AllTablesyncsReady())
		return false;

	return true;
}
```

归纳成一张表：

| 闸门 | 原因 |
| --- | --- |
| 必须是 leader apply worker | 并行 worker 不能再拉并行 worker |
| 订阅开了 parallel apply | 协议要 PG 16+ 才支持（`LOGICALREP_PROTO_STREAM_PARALLEL_VERSION_NUM`，`logicalproto.h:LOGICALREP_PROTO_STREAM_PARALLEL_VERSION_NUM`） |
| 没有设 `skiplsn` | skip 需要事务结束 LSN，并行路径拿不到 |
| 所有表都 READY | 并行路径拿不到 `remote_final_lsn` |

### 22 数据流

```mermaid
graph TD
    P["publisher 流式事务"] --> L["leader apply worker<br/>apply_handle_stream_start"]
    L -->|"pa_allocate_worker"| A["分配并行 worker<br/>applyparallelworker.c:469"]
    A --> D["pa_setup_dsm<br/>建共享内存 + 两条队列"]
    D --> W["ParallelApplyWorkerMain<br/>applyparallelworker.c:865"]
    L -->|"pa_send_data<br/>DML 消息"| Q["共享内存队列"]
    Q --> W
    W -->|"apply_dispatch"| T["本地事务落地"]
    W -->|"xact_state = FINISHED"| S["ParallelApplyWorkerShared"]
    S -->|"leader 等待"| L
    L -->|"STREAM_COMMIT"| C["提交，顺序与 publisher 一致"]
```

「顺序一致」是靠锁做出来的，不是靠消息队列的 FIFO 保证的。

leader 用 `pa_lock_transaction` / `pa_unlock_transaction`
（`src/include/replication/worker_internal.h:pa_lock_transaction`）把同一时刻只放行一个
并行 worker 提交。

`src/backend/replication/logical/worker.c:apply_handle_stream_commit` 的注释点明了顺序要求：

```c
// src/backend/replication/logical/worker.c:2244-2251
			MyParallelShared->last_commit_end = XactLastCommitEnd;

			/*
			 * It is important to set the transaction state as finished before
			 * releasing the lock. See pa_wait_for_xact_finish.
			 */
			pa_set_xact_state(MyParallelShared, PARALLEL_TRANS_FINISHED);
			pa_unlock_transaction(xid, AccessExclusiveLock);
```

## 13 DDL 同步：现状与设计稿的边界

这一节是全章最需要小心的一节。结论先摆出来：

> **REL_18_7 的上游 PostgreSQL 没有 DDL 复制。**
> 内建逻辑复制只复制 DML（以及 TRUNCATE）。发布端改了表结构，订阅端不会跟着改，
> 需要人工在两边保持一致。

下面分三段讲：**上游现状**（可核实）、**仓库里的设计稿讲了什么**（不可核实为已实现）、
**两者的关系**。

### 23 上游现状：协议里没有 DDL 消息

第一节已经列过 `src/include/replication/logicalproto.h:LogicalRepMsgType` 的
`LogicalRepMsgType` 全表：十九个值，**没有一个是 DDL**。

再看解码侧。`src/backend/replication/logical/proto.c` 提供了一整套
`logicalrep_read_*` 函数。

`logicalrep_read_begin`（`src/backend/replication/logical/proto.c:logicalrep_read_begin`）、`logicalrep_read_commit`（`src/backend/replication/logical/proto.c:logicalrep_read_commit`）、
`logicalrep_read_insert`（`src/backend/replication/logical/proto.c:logicalrep_read_insert`）、`logicalrep_read_update`（`src/backend/replication/logical/proto.c:logicalrep_read_update`）、
`logicalrep_read_delete`（`src/backend/replication/logical/proto.c:logicalrep_read_delete`）、`logicalrep_read_truncate`（`src/backend/replication/logical/proto.c:logicalrep_read_truncate`）。

还有 `logicalrep_read_rel`（`src/backend/replication/logical/proto.c:logicalrep_read_rel`）、`logicalrep_read_stream_start`（`src/backend/replication/logical/proto.c:logicalrep_read_stream_start`）……

**没有一个是 DDL。**

`src/backend/replication/logical/message.c` 整个文件只有两个函数：
`LogLogicalMessage`（`src/backend/replication/logical/message.c:LogLogicalMessage`）与 `logicalmsg_redo`（`src/backend/replication/logical/message.c:logicalmsg_redo`）。前者把一段二进制
payload 写成 **generic logical message** 记录进 WAL：

```c
// src/backend/replication/logical/message.c:42-70
XLogRecPtr
LogLogicalMessage(const char *prefix, const char *message, size_t size,
				  bool transactional, bool flush)
{
	xl_logical_message xlrec;
	XLogRecPtr	lsn;

	/*
	 * Force xid to be allocated if we're emitting a transactional message.
	 */
	if (transactional)
	{
		Assert(IsTransactionState());
		GetCurrentTransactionId();
	}

	xlrec.dbId = MyDatabaseId;
	xlrec.transactional = transactional;
	/* trailing zero is critical; see logicalmsg_desc */
	xlrec.prefix_size = strlen(prefix) + 1;
	xlrec.message_size = size;

	XLogBeginInsert();
	XLogRegisterData(&xlrec, SizeOfLogicalMessage);
	XLogRegisterData(prefix, xlrec.prefix_size);
	XLogRegisterData(message, size);

	/* allow origin filtering */
	XLogSetRecordFlags(XLOG_INCLUDE_ORIGIN);
```

它写的是 `RM_LOGICALMSG_ID / XLOG_LOGICAL_MESSAGE`——一条**通用消息**，
不是 DDL。`logicalmsg_redo` 是 no-op，因为这类记录只给 logical decoding 看。

发布端确实能把 generic message 发到线上：`pgoutput` 插件的
`pgoutput_message`（`src/backend/replication/pgoutput/pgoutput.c:pgoutput_message`）
调 `logicalrep_write_message`（`src/backend/replication/logical/proto.c:logicalrep_write_message`）：

```c
// src/backend/replication/logical/proto.c:639-661
void
logicalrep_write_message(StringInfo out, TransactionId xid, XLogRecPtr lsn,
						 bool transactional, const char *prefix, Size sz,
						 const char *message)
{
	uint8		flags = 0;

	pq_sendbyte(out, LOGICAL_REP_MSG_MESSAGE);

	/* encode and send message flags */
	if (transactional)
		flags |= MESSAGE_TRANSACTIONAL;

	/* transaction ID (if not valid, we're not streaming) */
	if (TransactionIdIsValid(xid))
		pq_sendint32(out, xid);

	pq_sendint8(out, flags);
	pq_sendint64(out, lsn);
	pq_sendstring(out, prefix);
	pq_sendint32(out, sz);
	pq_sendbytes(out, message, sz);
}
```

但订阅端收到 `'M'` 消息**直接丢掉**——就是 3 节引的那段空分支
（`src/backend/replication/logical/worker.c:apply_dispatch`）。

所以上游的现状可以列成一张确凿的表：

| 能力 | 上游 REL_18_7 | 证据 |
| --- | --- | --- |
| 复制 INSERT/UPDATE/DELETE | 有 | `logicalproto.h:LogicalRepMsgType`、`worker.c` |
| 复制 TRUNCATE | 有 | `logicalproto.h:LOGICAL_REP_MSG_TRUNCATE`、`worker.c` |
| 复制关系/类型元数据 | 有 | `LogicalRepMsgType`、`worker.c` |
| 传输 generic message | 发布端会发 | `pgoutput.c:pgoutput_message`、`proto.c:logicalrep_write_message` |
| 订阅端执行 generic message | **没有** | `worker.c` 是空分支 |
| 复制 DDL（CREATE TABLE 等） | **没有** | `LogicalRepMsgType` 无 DDL 消息类型 |
| DDL 的 WAL 记录编码 | **没有专用格式** | `message.c:LogLogicalMessage` 只有通用消息格式 |
| DDL 的解码器 | **没有** | `proto.c` 无 `logicalrep_read_ddl` |
| DDL 的 apply 处理函数 | **没有** | `worker.c` 的 switch 无 DDL 分支 |

### 24 仓库里的设计稿讲了什么

本仓库的 L15 阶段目录下确实有一批 DDL 相关的文档：

- `逻辑复制支持DDL需求分析.md` —— 需求分析，结论是「需要在捕获 DDL、写 WAL、
  DDL 解码、apply worker 四处补齐」。
- `逻辑解码ddl replay支持sqlserver模式.md` —— 面向 SQL Server 兼容模式的
  DDL 重放方案。
- `ai_coding/逻辑复制支持DDL概要设计.md` —— 概要设计，主张「不引入辅助系统表，
  把 DDL 作为逻辑复制流中的一等消息」。
- `ai_coding/新增逻辑复制同步系统表.md` —— 设计一张新 catalog
  `pg_publication_sync`，专门存 publication 维度的 DDL 同步控制信息。
- `ai_coding/ddl存储生命周期.md` —— DDL 消息的存储与生命周期草稿，
  核心手法是复用 `LogLogicalMessage()` 写一条 transactional message。
- `ai_coding/ddl写入wal日志的影响.md`、`ai_coding/ddl_design_improve.md`
  —— 代价分析与方案调整。
- `sqlserver/*` —— SQL Server 模式下的 DDL 同步适配。
- `logical_parallel_apply/*` —— 并行 apply 的内部设计文档（并行 apply 本身
  **已经**在 PG 16+ 上游实现，REL_18_7 里有 `applyparallelworker.c`；
  这批文档是当时的设计稿，不是实现）。

这些文档里的思路，可以归成三派：

**派 A：把 DDL 做成协议里的一等消息。**

新增一个 `LOGICAL_REP_MSG_DDL` 之类的字节值，在 `proto.c` 里加
`logicalrep_write_ddl` / `logicalrep_read_ddl`，在 `apply_dispatch` 的 switch
里加一个 `apply_handle_ddl` 分支。

好处是 DDL 与 DML 共享同一套事务边界，顺序由协议层天然保证。

**派 B：复用 generic logical message 通道。**

不新增协议字节值，而是用 `LOGICAL_REP_MSG_MESSAGE` 携带一个带前缀的
payload（设计稿里前缀写成 `"pg_ddl"`），订阅端在 `apply_dispatch` 的 `'M'`
分支里按前缀分派。

好处是**不用改协议版本协商**（`logicalproto.h:LOGICALREP_PROTO_MIN_VERSION_NUM`），
也不用给第三方 output plugin 加新回调。

缺点是 `'M'` 分支现在是空的，要动它就得改上游行为。

**派 C：把 DDL 记进系统表，用普通表复制带过去。**
这就是 `新增逻辑复制同步系统表.md` 里的 `pg_publication_sync` 那一派。
`ai_coding/逻辑复制支持DDL概要设计.md` 明确反对这一派，理由是
「DDL/DML 顺序就变成旁路约束，而不是由逻辑解码器和输出插件天然保证」。

**记账那一块**（派 A / 派 B 都绕不开）：
DDL 在 WAL 里要落到哪张表、存多久、崩溃后怎么恢复。
`ai_coding/ddl存储生命周期.md` 讨论的正是这件事——把 DDL 当成一条
transactional logical message 写进 WAL，WAL 就是它的账本，
生命周期跟着 WAL 走，不需要额外的表。

### 25 现状与设计稿的关系

把两边的机制摆在一起对照：

| 关注点 | 上游 REL_18_7 现有机制 | 设计稿里的对应想法 |
| --- | --- | --- |
| DDL 从哪来 | 没有捕获点 | 在 `ProcessUtility` 里捕获 |
| DDL 怎么进 WAL | 只有 generic message（`message.c:LogLogicalMessage`） | 复用 `LogLogicalMessage()` 写 transactional message |
| DDL 怎么上线 | 没有 DDL 消息类型 | 派 A 加协议字节值 / 派 B 复用 `'M'` 加前缀 |
| DDL 怎么解码 | `proto.c` 无 DDL 解码函数 | 新增 `logicalrep_read_ddl` |
| DDL 怎么执行 | `apply_dispatch` 无 DDL 分支 | 新增 `apply_handle_ddl` |
| DDL 顺序怎么保证 | DML 之间靠 `BEGIN`/`COMMIT` 消息 | DDL 走同一条消息流，共享事务边界 |
| DDL 的账记在哪 | 没有 | 派 B：记在 WAL 里；派 C：记在 `pg_publication_sync` |
| 谁来开关 | `pg_subscription` / `pg_publication` 没有 DDL 相关列 | 扩 `CREATE PUBLICATION ... WITH (ddl = ...)` / `CREATE SUBSCRIPTION ... WITH (ddl = ...)` |

**必须强调的三件事**：

1. **设计稿不是实现。** 上面这张表右列全部是「打算怎么做」，
   没有任何一行能在 REL_18_7 的源码里找到对应实现。

2. **设计稿里的机制与上游现有机制的关系是「复用」而不是「替换」。**

   派 B 的核心就是把 DDL 塞进 `LOGICAL_REP_MSG_MESSAGE` 这条**已经存在**的通道；
   `pgoutput` 已经会发这类消息（`pgoutput.c:pgoutput_message`），
   `pgoutput` 的 `message_cb` 回调已经接好了（`pgoutput.c:_PG_output_plugin_init`）。

   `pg_subscription` / `pg_publication` 的 `WITH (...)` 参数模型也已经是现成的
   扩展位——`ai_coding/逻辑复制支持DDL概要设计.md` 说的「与现有
   `CREATE PUBLICATION` / `CREATE SUBSCRIPTION` 扩展参数模型保持一致」
   就是这个意思。

3. **订阅端的缺口是实打实的。** 哪怕发布端用某种方式把 DDL 塞进了 `'M'` 消息，
   订阅端也会在 `worker.c` 把它丢掉。要让 DDL 落地，
   `apply_dispatch` 必须改。

所以正确的说法是：

> **上游 18.7 的逻辑复制不支持 DDL 复制。**
> 仓库里那批 DDL 文档是在探索「怎么做」，其中被反复讨论的一条技术路线是
> 复用现有的 generic logical message 通道（`LOGICAL_REP_MSG_MESSAGE`），
> 在订阅端的 `apply_dispatch` 里按前缀分派执行。
> **这些都还没有落地。**

## 14 怎么验证

### 26 看统计

```sql
-- 每个订阅的冲突计数
SELECT subname, confl_insert_exists, confl_update_origin_differs,
       confl_update_exists, confl_update_missing,
       confl_delete_origin_differs, confl_delete_missing,
       confl_multiple_unique_conflicts
FROM pg_stat_subscription_stats
ORDER BY subname;

-- origin 进度
SELECT external_id, local_id, remote_lsn, local_lsn FROM pg_replication_origin_status;
```

`pg_stat_subscription_stats` 的定义在
`src/backend/catalog/system_views.sql`，数据来自
`pgstat_get_subscription_stats()`（`src/backend/utils/adt/pgstatfuncs.c:pg_stat_get_subscription_stats`）。

### 27 看 origin

`pg_replication_origin_status` 会列出本地的 origin 及其远端位置。
正常情况下应该看到 `pg_<订阅 OID>` 这一个（tablesync 的 `pg_<subid>_<relid>`
在表转 READY 时会被删掉）。

### 28 看协议

在订阅端开 `log_min_messages = debug1` 与
`log_statement = 'all'`，可以看到 apply 的处理轨迹。
更直接的办法是 gdb 打断点：

```gdb
break apply_dispatch
break apply_handle_commit_internal
break ReportApplyConflict
break GetTupleTransactionInfo
```

`apply_dispatch` 是所有协议消息的总入口，打在这里能看到每一条消息的字节值，
跟 3 节那张表对照即可。

`apply_handle_update_internal` 里有个注入点
`INJECTION_POINT("apply-update-before-open-indices", NULL)`
（`src/backend/replication/logical/worker.c:apply_handle_update_internal`），可以在打开索引之前注入错误，
用来测 apply 失败后的 origin 回滚与订阅禁用路径。

### 29 手工核对一条事务

想确认「一条远端事务在本地对应一个事务」，可以在订阅端查
`pg_stat_activity` 里 apply worker 的状态，或者更简单地：
在发布端造一条含多行的 UPDATE，在订阅端看它的 `xmin` 是不是同一个值——
同一批 DML 落在同一个本地事务里，它们的 `xmin` 就是同一个 xid。

## 15 坑点速查表

| 现象 | 根因 | 定位点 | 处理方向 |
| --- | --- | --- | --- |
| 订阅端表结构没跟上发布端 | 上游不支持 DDL 复制 | `logicalproto.h:LogicalRepMsgType` 无 DDL 消息 | 手工在订阅端执行 DDL；或按 13 的设计自行实现 |
| `update_origin_differs` 从不出现 | 未记录提交时间或记录已不可用 | `worker.c` 的 `&&` 短路 | 检查 track_commit_timestamp |
| apply 卡在「并行 worker 会 stop」 | 有表还没到 READY | `worker.c` | 等表同步完成，或先手工同步 schema |
| two_phase 一直是 pending | 仍有表没 READY | `worker.c` | 同上；表全 READY 后 apply 会重启 |
| 大事务迟迟不落地 | 流式事务先落 spool 文件，提交时才回放 | `worker.c` | 正常行为；看 `pg_stat_activity` 与磁盘 |
| spool 文件占满磁盘 | 大流式事务 × 事务数 | `worker.c` 的 `stream_write_change` | 限制并发流式事务；监控 `pg_wal` 目录所在分区 |
| 订阅反复重启 | worker 挂了 launcher 按间隔重拉 | `launcher.c:ApplyLauncherMain` | 看 `pg_stat_subscription_stats.apply_error_count` 与日志 |
| 唯一键冲突反复重试 | 本地已有相同键 | `execReplication.c` 的 ERROR 分支 | 核对数据归属，修复冲突并验证回放 |
| `pg_stat_subscription_stats` 整行为空 | 统计还没被刷出去 | `pgstat_subscription.c:pgstat_subscription_flush_cb` 的 flush 回调 | `pg_stat_force_next_flush()` |

## 16 常见误区

**误区一：「apply worker 把远端 SQL 拿来执行」。**
不是。逻辑复制传的是**行**（tuple），不是语句。订阅端执行的是本地构造的
INSERT/UPDATE/DELETE，靠 replica identity 或主键找行。发布端的触发器、
函数、规则都不会跟着过去。

**误区二：「BEGIN 消息一到，本地事务就开了」。**
本地事务是**懒开**的：`apply_handle_begin` 只设标志位，
真正 `StartTransactionCommand` 的是第一条要落地的 DML
（`worker.c`）。一条全被跳过的远端事务在本地不产生任何事务。

**误区三：「冲突会被解决」。**
唯一键冲突使事务失败，行缺失跳过该行，来源不同仍尝试更新。三者都可能需要业务对账。

**误区四：「replication origin 存在行里」。**
不在。origin 存在**提交时间戳**里（`pg_commit_ts`），行的 `xmin` 指向那个事务，
`TransactionIdGetCommitTsData` 再把 origin 取出来（`conflict.c:GetTupleTransactionInfo`）。
所以不开 `track_commit_timestamp` 就查不出 origin。

**误区五：「表同步完了就等于能收增量」。**
COPY 结束后表同步 worker 还可能追赶增量。主 apply 在 `SYNCDONE` 时按位置判断，在 `READY` 后正常接管。

**误区六：「slot sync 和 tablesync 是一回事」。**
两码事。slot sync 同步的是**复制槽**（failover 槽），
tablesync 同步的是**表数据**。前者在 `slotsync.c`，后者在 `tablesync.c`，
连 worker 都是不同的进程。

**误区七：「并行 apply 会打乱提交顺序」。**
不会。顺序由 `ParallelApplyWorkerShared.xact_state` 加
`pa_lock_transaction` / `pa_unlock_transaction` 这把锁保证
（`worker_internal.h:ParallelApplyWorkerShared`）。并行 worker 只能并行**做 DML**，
提交还是一个一个来。

**误区八：「generic message 通道可以拿来传 DDL，所以上游已经支持 DDL 复制了」。**
发布端会发 generic message，订阅端**收到就丢**
（`worker.c` 是空分支）。通道存在不等于功能存在。

## 17 反模式

- **把 DDL 复制当成上游已有功能来规划**。方案要落在「自己实现」的成本上，
  不是「打开一个参数」的成本上。
- **照抄 `worker.c` 的代码到自己的分支，却改了 `apply_dispatch` 的行为却没想清楚
  `'M'` 消息的兼容性**。`LOGICAL_REP_MSG_MESSAGE` 是公开协议，
  别的 output plugin 也可能发它。
- **在订阅端开本地写、指望 origin 帮忙仲裁**。origin 只提供「这行是谁写的」，
  不提供仲裁规则。18.7 里没有仲裁规则可借。
- **不开 `track_commit_timestamp` 就指望有冲突可见性**。
  少一个 GUC，冲突检测少一半。
- **把 `pg_stat_subscription_stats` 的冲突计数当成「冲突已处理」**。
  计数只说明「发生过」，不代表「处理对了」。

## 18 源码引用索引

| 主题 | 文件:行 | 说明 |
| --- | --- | --- |
| worker 类型枚举 | `src/include/replication/worker_internal.h:LogicalRepWorkerType` | `LogicalRepWorkerType` |
| worker 槽位结构 | `src/include/replication/worker_internal.h:LogicalRepWorker` | `LogicalRepWorker` |
| 并行共享结构 | `src/include/replication/worker_internal.h:ParallelApplyWorkerShared` | `ParallelApplyWorkerShared` |
| 事务状态枚举 | `src/include/replication/worker_internal.h:ParallelTransState` | `ParallelTransState` |
| 文件集状态枚举 | `src/include/replication/worker_internal.h:PartialFileSetState` | `PartialFileSetState` |
| worker 类型判定 | `src/include/replication/worker_internal.h:am_tablesync_worker` | `am_tablesync_worker` 等 |
| apply worker 入口 | `src/backend/replication/logical/worker.c:ApplyWorkerMain` | `ApplyWorkerMain` |
| worker 公共初始化 | `src/backend/replication/logical/worker.c:SetupApplyOrSyncWorker` | `SetupApplyOrSyncWorker` |
| worker 库初始化 | `src/backend/replication/logical/worker.c:InitializeLogRepWorker` | `InitializeLogRepWorker` |
| leader 主流程 | `src/backend/replication/logical/worker.c:run_apply_worker` | `run_apply_worker` |
| 错误处理与 origin 回滚 | `src/backend/replication/logical/worker.c:start_apply` | `start_apply` |
| origin 名字生成 | `src/backend/replication/logical/worker.c:ReplicationOriginNameForLogicalRep` | `ReplicationOriginNameForLogicalRep` |
| origin 重置 | `src/backend/replication/logical/worker.c:replorigin_reset` | `replorigin_reset` |
| 收包主循环 | `src/backend/replication/logical/worker.c:LogicalRepApplyLoop` | `LogicalRepApplyLoop` |
| 协议分发 | `src/backend/replication/logical/worker.c:apply_dispatch` | `apply_dispatch` |
| 执行器上下文 | `src/backend/replication/logical/worker.c:ApplyExecutionData` | `ApplyExecutionData` |
| 事务步进 | `src/backend/replication/logical/worker.c:begin_replication_step` | `begin/end_replication_step` |
| BEGIN 处理 | `src/backend/replication/logical/worker.c:apply_handle_begin` | `apply_handle_begin` |
| COMMIT 处理 | `src/backend/replication/logical/worker.c:apply_handle_commit` | `apply_handle_commit` |
| 提交与 origin 记账 | `src/backend/replication/logical/worker.c:apply_handle_commit_internal` | `apply_handle_commit_internal` |
| 哪些关系要落地 | `src/backend/replication/logical/worker.c:should_apply_changes_for_rel` | `should_apply_changes_for_rel` |
| INSERT 处理 | `src/backend/replication/logical/worker.c:apply_handle_insert` | `apply_handle_insert` |
| INSERT 落地 | `src/backend/replication/logical/worker.c:apply_handle_insert_internal` | `apply_handle_insert_internal` |
| UPDATE 处理 | `src/backend/replication/logical/worker.c:apply_handle_update` | `apply_handle_update` |
| UPDATE 落地与冲突 | `src/backend/replication/logical/worker.c:apply_handle_update_internal` | `apply_handle_update_internal` |
| DELETE 处理 | `src/backend/replication/logical/worker.c:apply_handle_delete` | `apply_handle_delete` |
| DELETE 落地与冲突 | `src/backend/replication/logical/worker.c:apply_handle_delete_internal` | `apply_handle_delete_internal` |
| 找本地对应行 | `src/backend/replication/logical/worker.c:FindReplTupleInLocalRel` | `FindReplTupleInLocalRel` |
| 分区路由 | `src/backend/replication/logical/worker.c:apply_handle_tuple_routing` | `apply_handle_tuple_routing` |
| TRUNCATE 处理 | `src/backend/replication/logical/worker.c:apply_handle_truncate` | `apply_handle_truncate` |
| 流式事务分发 | `src/backend/replication/logical/worker.c:handle_streamed_transaction` | `handle_streamed_transaction` |
| 流式事务动作枚举 | `src/backend/replication/logical/worker.c:TRANS_LEADER_APPLY` | `TransApplyAction` |
| 动作判定 | `src/backend/replication/logical/worker.c:get_transaction_apply_action` | `get_transaction_apply_action` |
| STREAM START | `src/backend/replication/logical/worker.c:apply_handle_stream_start` | `apply_handle_stream_start` |
| STREAM COMMIT | `src/backend/replication/logical/worker.c:apply_handle_stream_commit` | `apply_handle_stream_commit` |
| spool 回放 | `src/backend/replication/logical/worker.c:apply_spooled_messages` | `apply_spooled_messages` |
| 两阶段 BEGIN | `src/backend/replication/logical/worker.c:apply_handle_begin_prepare` | `apply_handle_begin_prepare` |
| 两阶段 PREPARE | `src/backend/replication/logical/worker.c:apply_handle_prepare` | `apply_handle_prepare` |
| 两阶段 GID 与 origin | `src/backend/replication/logical/worker.c:apply_handle_prepare_internal` | `apply_handle_prepare_internal` |
| 两阶段 COMMIT | `src/backend/replication/logical/worker.c:apply_handle_commit_prepared` | `apply_handle_commit_prepared` |
| 两阶段 ROLLBACK | `src/backend/replication/logical/worker.c:apply_handle_rollback_prepared` | `apply_handle_rollback_prepared` |
| 流式两阶段 | `src/backend/replication/logical/worker.c:apply_handle_stream_prepare` | `apply_handle_stream_prepare` |
| ORIGIN 消息 | `src/backend/replication/logical/worker.c:apply_handle_origin` | `apply_handle_origin` |
| RELATION 消息 | `src/backend/replication/logical/worker.c:apply_handle_relation` | `apply_handle_relation` |
| 远端→本地映射 | `src/backend/replication/logical/relation.c:logicalrep_rel_open` | `logicalrep_rel_open` |
| origin 会话变量 | `src/include/replication/origin.h:replorigin_session_origin` | 三个全局变量 |
| origin 槽位分配 | `src/backend/replication/logical/origin.c:replorigin_session_setup` | `replorigin_session_setup` |
| origin 进度推进 | `src/backend/replication/logical/origin.c:replorigin_session_advance` | `replorigin_session_advance` |
| 提交时写 origin | `src/backend/access/transam/xact.c:RecordTransactionCommit` | `replorigin` 判定 |
| 提交时写 origin | 同上 | `TransactionTreeSetCommitTsData` |
| origin 写进 WAL 记录 | `src/backend/access/transam/xloginsert.c:XLogRecordAssemble` | `XLR_BLOCK_ID_ORIGIN` |
| 冲突类型枚举 | `src/include/replication/conflict.h:CT_INSERT_EXISTS` | `ConflictType` |
| 冲突类型计数 | `src/include/replication/conflict.h:CONFLICT_NUM_TYPES` | `CONFLICT_NUM_TYPES` |
| 冲突元信息结构 | `src/include/replication/conflict.h:ConflictTupleInfo` | `ConflictTupleInfo` |
| 冲突类型名 | `src/backend/replication/logical/conflict.c:ConflictTypeNames` | `ConflictTypeNames` |
| 读 origin 与提交时间 | `src/backend/replication/logical/conflict.c:GetTupleTransactionInfo` | `GetTupleTransactionInfo` |
| 上报冲突 | `src/backend/replication/logical/conflict.c:ReportApplyConflict` | `ReportApplyConflict` |
| 收集唯一索引 | `src/backend/replication/logical/conflict.c:InitConflictIndexes` | `InitConflictIndexes` |
| 冲突错误码 | `src/backend/replication/logical/conflict.c:errcode_apply_conflict` | `errcode_apply_conflict` |
| 冲突详情拼装 | `src/backend/replication/logical/conflict.c:errdetail_apply_conflict` | `errdetail_apply_conflict` |
| 冲突计数上报 | `src/backend/utils/activity/pgstat_subscription.c:pgstat_report_subscription_conflict` | `pgstat_report_subscription_conflict` |
| 冲突统计刷新 | `src/backend/utils/activity/pgstat_subscription.c:pgstat_subscription_flush_cb` | flush 回调 |
| 冲突统计列 | `src/backend/utils/adt/pgstatfuncs.c:pg_stat_get_subscription_stats` | `confl_insert_exists` 等 |
| 冲突统计视图 | `src/backend/catalog/system_views.sql` | `pg_stat_subscription_stats` |
| 表同步状态常量 | `src/include/catalog/pg_subscription_rel.h:SUBREL_STATE_INIT` | `SUBREL_STATE_*` |
| 表 COPY | `src/backend/replication/logical/tablesync.c:copy_table` | `copy_table` |
| 表同步主流程 | `src/backend/replication/logical/tablesync.c:LogicalRepSyncTableStart` | `LogicalRepSyncTableStart` |
| 表同步 slot 名 | `src/backend/replication/logical/tablesync.c:ReplicationSlotNameForTablesync` | `ReplicationSlotNameForTablesync` |
| 同步状态推进 | `src/backend/replication/logical/tablesync.c:process_syncing_tables_for_apply` | `process_syncing_tables_for_apply` |
| SYNCDONE → READY | 同上 | 状态切换与 origin 清理 |
| 同步入口分发 | `src/backend/replication/logical/tablesync.c:process_syncing_tables` | `process_syncing_tables` |
| 槽位同步查询 | `src/backend/replication/logical/slotsync.c:synchronize_slots` | `synchronize_slots` |
| 槽位同步单槽 | `src/backend/replication/logical/slotsync.c:synchronize_one_slot` | `synchronize_one_slot` |
| 槽位同步 worker | `src/backend/replication/logical/slotsync.c:ReplSlotSyncWorkerMain` | `ReplSlotSyncWorkerMain` |
| launcher 主循环 | `src/backend/replication/logical/launcher.c:ApplyLauncherMain` | `ApplyLauncherMain` |
| worker 注册 | `src/backend/replication/logical/launcher.c:logicalrep_worker_launch` | `logicalrep_worker_launch` |
| 三种 worker 入口名 | 同上 | bgw 函数名分叉 |
| launcher 注册 | `src/backend/replication/logical/launcher.c:ApplyLauncherRegister` | `ApplyLauncherRegister` |
| 并行启动条件 | `src/backend/replication/logical/applyparallelworker.c:pa_can_start` | `pa_can_start` |
| 并行共享内存 | `src/backend/replication/logical/applyparallelworker.c:pa_setup_dsm` | `pa_setup_dsm` |
| 并行 worker 拉起 | `src/backend/replication/logical/applyparallelworker.c:pa_launch_parallel_worker` | `pa_launch_parallel_worker` |
| 并行 worker 分配 | `src/backend/replication/logical/applyparallelworker.c:pa_allocate_worker` | `pa_allocate_worker` |
| 并行 worker 入口 | `src/backend/replication/logical/applyparallelworker.c:ParallelApplyWorkerMain` | `ParallelApplyWorkerMain` |
| 协议消息枚举 | `src/include/replication/logicalproto.h:LogicalRepMsgType` | `LogicalRepMsgType` |
| 协议版本 | `src/include/replication/logicalproto.h:LOGICALREP_PROTO_MIN_VERSION_NUM` | 版本号常量 |
| generic message 写 WAL | `src/backend/replication/logical/message.c:LogLogicalMessage` | `LogLogicalMessage` |
| generic message 编解码 | `src/backend/replication/logical/proto.c:logicalrep_write_message` | `logicalrep_write_message` |
| 发布端发 message | `src/backend/replication/pgoutput/pgoutput.c:pgoutput_message` | `pgoutput_message` |
| 订阅创建/刷新 | `src/backend/commands/subscriptioncmds.c:CreateSubscription`、`src/backend/commands/subscriptioncmds.c:AlterSubscription_refresh` | `CreateSubscription`、`AlterSubscription_refresh` |
| 复制 worker 相关 GUC | `src/backend/utils/misc/guc_tables.c:ConfigureNamesInt` | `max_logical_replication_workers` 等 |

## 19 核心机制总结

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| 订阅端有几个进程 | launcher 一个 + leader 一个 + tablesync 每表一个 + parallel 按需 | `launcher.c:ApplyLauncherMain`、`worker.c` |
| 协议消息怎么分发 | `apply_dispatch` 按 `LogicalRepMsgType` 的字节值 switch | `worker.c` |
| 一条远端事务对应几个本地事务 | 一个；且本地事务是懒开的 | `worker.c`、`worker.c` |
| 执行器上下文是什么 | `ApplyExecutionData`，每条 DML 重建 | `worker.c` |
| 怎么认出自家写入 | origin 写进 commit timestamp，读回靠 `GetTupleTransactionInfo` | `origin.h:replorigin_session_origin`、`conflict.c:GetTupleTransactionInfo` |
| origin 在哪落账 | `pg_commit_ts`，不是行里 | `xact.c:RecordTransactionCommit` |
| UPDATE/DELETE 怎么找行 | replica identity / 主键索引，没有则顺序扫描 | `worker.c` |
| 流式事务怎么办 | 先落 spool 文件，事务结束时回放 | `worker.c` |
| 两阶段怎么办 | 本地重算 GID，PREPARE + COMMIT PREPARED | `worker.c` |
| 表同步怎么交接 | `DATASYNC → FINISHEDCOPY → SYNCWAIT → CATCHUP → SYNCDONE → READY` | `tablesync.c:process_syncing_tables_for_apply` |
| 冲突有哪些类型 | 七种，顺序对应统计下标 | `conflict.h:CT_INSERT_EXISTS` |
| 冲突怎么处理 | 来源差异仍尝试更新，缺行跳过，唯一键冲突使事务失败 | `worker.c`、`execReplication.c` |
| 并行 apply 靠什么保序 | `xact_state` + `pa_lock_transaction` | `worker_internal.h:ParallelApplyWorkerShared` |
| 上游支持 DDL 复制吗 | **不支持**；协议里没有 DDL 消息 | `logicalproto.h:LogicalRepMsgType` |
| 订阅端怎么处理 `'M'` 消息 | 收到就丢 | `worker.c` |
| 仓库里那批 DDL 文档是什么 | 内部设计稿，不是已实现功能 | L15 目录下的设计文档 |

## 20 同系列前后文

- [返回逻辑复制合集](/learning/logical-replication/)
- 上一篇：[LSN 推进全景](../../L14-replication-logical/postgresql-logical-replication-lsn-flow/index.md)
- 下一篇：[一条 UPDATE 的全库之旅](../postgresql-logical-replication-one-update-tour/index.md)
- 延伸：[物理复制与流复制](../../L13-replication-physical/learning-path/12-physical-replication.md)
  —— slot、LSN、walsender 这些概念在物理复制里是什么样子。
- 延伸：[系统目录：两套缓存与失效广播](../../L08-catalog/learning-path/17-catalog-caches.md)
  —— apply worker 依赖的 `pg_subscription`、`pg_subscription_rel` 与 syscache 回调。
- 延伸：[WAL 与崩溃恢复](../../L09-xlog/learning-path/11-crash-recovery.md)
  —— origin 写进 WAL 记录、提交时间戳在恢复时怎么处理。

## 21 参考资料

- 源码树：REL_18_7（`/work/ai/cwork/postgres-rel18_7`）
- PostgreSQL 官方文档：
  [Chapter 48. Logical Replication](https://www.postgresql.org/docs/18/logical-replication.html)、
  [Chapter 49. Logical Replication Slots](https://www.postgresql.org/docs/18/logical-replication-slots.html)、
  [Chapter 50. Logical Decoding](https://www.postgresql.org/docs/18/logicaldecoding.html)
- 本仓库 L15 阶段的设计稿（**注意：设计稿，不是已实现功能**）：
  [逻辑复制支持DDL需求分析](../../L15-replication-apply/逻辑复制支持DDL需求分析.md)、
  [逻辑复制支持DDL概要设计](../../L15-replication-apply/ai_coding/逻辑复制支持DDL概要设计.md)、
  [新增逻辑复制同步系统表](../../L15-replication-apply/ai_coding/新增逻辑复制同步系统表.md)
- 关于 DDL 复制，社区的讨论材料（PostgreSQL 邮件列表与 wiki）里可以找到
  `CREATE PUBLICATION ... WITH (ddl = 'table')` 这类接口提案的方向；
  但**截至 REL_18_7，上游没有合入任何 DDL 复制实现**。
