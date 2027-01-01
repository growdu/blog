---
description: "背熟三级锁栈与八级冲突矩阵,遇到数据一致性事故仍然使不上劲:矩阵管并发仲裁,不管终态正确。订阅端 apply 靠单通道顺序白得一致性;并行 apply 靠 LOCKTAG_APPLY_TRANSACTION 把不可见的等待翻译成可检测的死锁环。"
tldr: "八级矩阵管「谁能同时持有」,一致性管「数据最后长什么样」。apply 的数据对不对不靠锁靠顺序;并行之后才需要两把会话锁把等待变成可检测的边。接缝在 tag 与协议,不在 mode。"
difficulty: 3
---

# 锁与一致性：apply 端的接缝

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,诊断「锁理论为什么接不上一致性」,以订阅端 apply 为标本,对 REL_18_7 源码拆解单通道顺序、LOCKTAG_APPLY_TRANSACTION 与等待图翻译 | 2026-12-16 |
| growdu | 2026-12-23 复查重写至深稿基准:开头重立问题「apply 挂着长事务时谁在等谁」,全文改为六个判例逐个推演(谁持锁、谁等锁、哪个层级、源码证据、解开的手法),新增订阅端 DDL、发布端 copy 接力、槽坐标、two_phase 窗口、shm_mq 满五处判例与源码证据,补齐等待关系、时序推演、判定分支等五张 mermaid 与速查表 | 2026-12-23 |

> 本文回答一个很多人卡了很久的问题:三级锁、八级锁都学过了,也大致知道每档锁谁在用,为什么碰到数据一致性的事故还是无从下手?为什么锁知识和「数据对不对」连不起来,尤其到了订阅端 apply 的场景?前置阅读:
>
> - [锁层级：三级锁与八级锁全景](./postgresql-lock-levels/index.html)——三级锁栈与八级矩阵的坐标系,本文默认你已读过那篇
> - [MVCC：一条数据的分身术](./postgresql-mvcc/index.html)——快照规则,一致性的真正供给者之一
> - [行锁：4 种锁模式与 MultiXact](./postgresql-row-lock-deep-dive/index.html)——xmax 机制,写写冲突真正的仲裁点

## 0. 问题:apply 挂着长事务,谁在等谁

订阅端的 apply worker 卡在一个长事务上。这时候你先做哪件事?多半是打开 `pg_locks` 找锁。这个直觉对了一半:本文六个判例里有五个确实有锁在场,但**发布端被卡住的那一例连锁都不在场**——被顶住的是复制槽的两个坐标。

本文把 apply 场景里的每一次卡住,还原成一组坐标:**谁持锁、谁等锁、锁在哪个层级、源码证据在哪一行、怎么解开**。六个判例依次走——订阅端两侧(本地压 apply、apply 压本地)、发布端两侧(DDL 被 copy 顶住、清理被槽顶住)、apply 内部(并行死锁环、two_phase 窗口)——收尾落一张速查表。

主旨先立在这里:八级冲突矩阵回答「同一时刻谁可以持有」,不回答「谁必须停下来等谁」;后者由 tag 与协议决定。单通道 apply 的数据正确性靠顺序,不靠锁;并行之后,PG 造出 `LOCKTAG_APPLY_TRANSACTION` 这个新 tag,把原本睡在消息队列上的等待翻译进锁管理器的等待图。**接缝在 tag 与协议,不在 mode**,这句话会在判例里反复兑现。

起点与前置:读过导读里列的三篇;不要求读过并行 apply 的源码,本文自含,每段代码都从 REL_18_7 树里摘出并标注行号。

---

## 1. 判例一:本地长事务压住 apply

### 1.1 坐标

- 谁持锁:订阅端一个本地会话。它改了某一行,事务未提交。
- 谁等锁:apply worker。它按 replica identity 找到目标行,行上挂着未收尾的事务。
- 哪个层级:不在表上,在事务本身——等的是持行事务的 `LOCKTAG_TRANSACTION`,以 ShareLock 等它收尾。
- 源码证据:找行循环 `src/backend/executor/execReplication.c:RelationFindReplTupleByIndexExt`;等待原语 `src/backend/storage/lmgr/lmgr.c:XactLockTableWait`。
- 解开的手法:等本地事务提交或回滚;急了先 `pg_blocking_pids()` 找到持锁进程,再决定杀不杀。

### 1.2 源码现场

apply 找行的循环:索引扫到候选行后,先看行上有没有未收尾的事务(xmin 或 xmax 还在进行中),有就等它收尾,再从头扫一遍。

```c
// src/backend/executor/execReplication.c:242-256
		xwait = TransactionIdIsValid(snap.xmin) ?
			snap.xmin : snap.xmax;

		/*
		 * If the tuple is locked, wait for locking transaction to finish and
		 * retry.
		 */
		if (TransactionIdIsValid(xwait))
		{
			XactLockTableWait(xwait, NULL, NULL, XLTW_None);
			goto retry;
		}

		/* Found our tuple and it's not locked */
		found = true;
```

等待本身是一把重量级锁:给「持行事务的 xid」造一个 tag,以 ShareLock 挂进锁管理器,拿到立刻放掉,再回头确认对方是不是真的收尾了。

```c
// src/backend/storage/lmgr/lmgr.c:690-699
	for (;;)
	{
		Assert(TransactionIdIsValid(xid));
		Assert(!TransactionIdEquals(xid, GetTopTransactionIdIfAny()));

		SET_LOCKTAG_TRANSACTION(tag, xid);

		(void) LockAcquire(&tag, ShareLock, false, false);

		LockRelease(&tag, ShareLock, false);
```

### 1.3 等待看得见,后果在别处

这条等待挂在 `LOCKTAG_TRANSACTION` 上,`pg_locks` 的 transactionid 行谁都能查;死锁检测器也在等待图里走(`src/backend/storage/lmgr/proc.c:CheckDeadLock`)。

`deadlock_timeout` 默认 1 秒(`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`),到点就查环。判例一不是检测盲区——它的问题不在检测,在**排队**。

apply 是单循环单线程:worker 一个事务一个事务地重放(`src/backend/replication/logical/worker.c:LogicalRepApplyLoop` 是主循环,`apply_dispatch` 是分发器)。一个事务等住,后面全部排队;此刻发布端还在往 WAL 里写,落差从这里开始积累——积累成什么,判例四拆。

```c
// src/backend/replication/logical/worker.c:3608-3612
/*
 * Apply main loop.
 */
static void
LogicalRepApplyLoop(XLogRecPtr last_received)
```

```c
// src/backend/replication/logical/worker.c:3402-3406
/*
 * Logical replication protocol message dispatcher.
 */
void
apply_dispatch(StringInfo s)
```

这个等待还有一条容易被误读的属性:它不进冲突记账。`pg_stat_subscription_stats` 的七列 confl_* 只记「数据撞上」,行锁等待点一个计数都不加,日志也不出一行。看见 apply 迟滞而账是空的,就该往锁等待查。

等待关系收成一张图:

```mermaid
flowchart LR
    LOCAL["本地会话<br/>改行未提交"] -->|"对自己 xid<br/>持 Exclusive"| TX["LOCKTAG_TRANSACTION<br/>本地事务 xid"]
    APPLY["apply worker<br/>重放 UPDATE/DELETE"] -->|"XactLockTableWait<br/>ShareLock"| TX
    APPLY -.->|"等不到收尾,后续变更排队"| QUEUE["单通道队列<br/>N+1、N+2、N+3…"]
    QUEUE -.->|"flush 坐标停走"| SLOT["发布端复制槽<br/>confirmed_flush 不前进"]
```

---

## 2. 判例二:apply 的长事务压住订阅端的 DDL

### 2.1 坐标

- 谁持锁:apply worker。从远端事务的第一条变更起,它在每张目标表上持 `RowExclusiveLock`,直到本地提交;TRUNCATE 重放例外,直接 `AccessExclusiveLock`。
- 谁等锁:订阅端在这张表上排 DDL 的会话(AE 档)、建索引的会话(Share 档)、拿 Exclusive 档的操作。
- 哪个层级:`LOCKTAG_RELATION`,表级,八级矩阵的主场。
- 源码证据:事务窗口 `worker.c`;三条 DML 路径 `worker.c`、`worker.c`、`worker.c`;TRUNCATE `worker.c`;冲突表 `lock.c:LockConflicts`。
- 解开的手法:等 apply 提交;发布端把大事务拆小;订阅端排 DDL 前先看 `pg_stat_activity` 里有没有 apply 在跑。

### 2.2 事务窗口

apply 的本地事务不在 BEGIN 消息处开始,在第一条变更处开始——`begin_replication_step` 发现自己不在事务状态里,才调 `StartTransactionCommand`。所以持锁窗口是「第一条变更 → COMMIT」。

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

三条 DML 路径开表都是 `RowExclusiveLock`（INSERT 走 `src/backend/replication/logical/worker.c:apply_handle_insert`，UPDATE 与 DELETE 两路在 `apply_handle_update`、`apply_handle_delete`），和应用写同一张表拿的锁一样。唯一的例外是 TRUNCATE:

```c
// src/backend/replication/logical/worker.c:3289-3297
	LOCKMODE	lockmode = AccessExclusiveLock;

	/*
	 * Quick return if we are skipping data modification changes or handling
	 * streamed transactions.
	 */
	if (is_skipping_changes() ||
		handle_streamed_transaction(LOGICAL_REP_MSG_TRUNCATE, s))
		return;
```

### 2.3 RX 挡得住谁,挡不住谁

冲突表里,RX 一行只列了 Share、ShareRowExclusive、Exclusive、AccessExclusive 四个冲突档;ShareUpdateExclusive(vacuum 的档)不在其中:

```c
// src/backend/storage/lmgr/lock.c:74-81
	/* RowExclusiveLock */
	LOCKBIT_ON(ShareLock) | LOCKBIT_ON(ShareRowExclusiveLock) |
	LOCKBIT_ON(ExclusiveLock) | LOCKBIT_ON(AccessExclusiveLock),

	/* ShareUpdateExclusiveLock */
	LOCKBIT_ON(ShareUpdateExclusiveLock) |
	LOCKBIT_ON(ShareLock) | LOCKBIT_ON(ShareRowExclusiveLock) |
	LOCKBIT_ON(ExclusiveLock) | LOCKBIT_ON(AccessExclusiveLock),
```

读法:**apply 的长事务挡得住 DDL(AE)与非并发建索引(S),挡不住 VACUUM/ANALYZE/CIC(SUE)**。把订阅端 vacuum 卡住赖到 apply 头上,你查不出任何锁——负向边界同样值钱。

AE 一行则与全部八档为敌(`src/backend/storage/lmgr/lock.c:LockConflicts`),所以 TRUNCATE 重放的窗口里,连 `SELECT` 都要排队。

事务窗口收成时序图:

```mermaid
sequenceDiagram
    participant PUB as 发布端
    participant AP as apply worker
    participant T as 订阅端目标表
    PUB->>AP: BEGIN 加变更流
    AP->>T: 第一条变更:开本地事务,表上持 RowExclusiveLock
    Note over AP,T: 本地 DDL(AE)与 CREATE INDEX(S)在表队列里等
    PUB->>AP: TRUNCATE
    AP->>T: 改持 AccessExclusiveLock
    Note over T: 连 SELECT(AccessShare)也进队
    PUB->>AP: COMMIT
    AP->>T: 提交,锁随事务释放,队列放行
```

---

## 3. 判例三:发布端 DDL 被卡——跨节点的一次锁接力

### 3.1 坐标

- 谁持锁:发布端上的 COPY 进程。初值同步开始搬数时,订阅端向发布端发 `COPY 表 TO STDOUT`,发布端以 `AccessShareLock` 打开表,搬完才放。
- 谁等锁:发布端想对这张表做 DDL 的会话(AE 档)。
- 哪个层级:仍是 `LOCKTAG_RELATION` 表级——但这次发生在发布端,持锁的进程是被订阅端拉起的 COPY。
- 源码证据:命令构造 `src/backend/replication/logical/tablesync.c:copy_table`;锁档位 `src/backend/commands/copy.c:DoCopy`。
- 解开的手法:等初值完成再发 DDL;窗口内先看发布端 `pg_stat_activity` 有没有 COPY 在跑。

### 3.2 命令与锁

tablesync 侧只负责拼命令:无行过滤器、无发布生成列的普通表,直接 `COPY 表 TO STDOUT`;有行过滤的表退到 `COPY (SELECT …)`。

```c
// src/backend/replication/logical/tablesync.c:1171-1176
	/* Regular table with no row filter or generated columns */
	if (lrel.relkind == RELKIND_RELATION && qual == NIL && !gencol_published)
	{
		appendStringInfo(&cmd, "COPY %s",
						 quote_qualified_identifier(lrel.nspname, lrel.relname));
```

发布端执行这条命令的就是普通的 COPY,锁档位由方向决定:FROM 拿 RowExclusiveLock,TO STDOUT 拿 AccessShareLock。

```c
// src/backend/commands/copy.c:113-125
	if (stmt->relation)
	{
		LOCKMODE	lockmode = is_from ? RowExclusiveLock : AccessShareLock;
		ParseNamespaceItem *nsitem;
		RTEPermissionInfo *perminfo;
		TupleDesc	tupDesc;
		List	   *attnums;
		ListCell   *cur;

		Assert(!stmt->query);

		/* Open and lock the relation, using the appropriate lock type. */
		rel = table_openrv(stmt->relation, lockmode);
```

### 3.3 接力怎么闭合成卡

AS 与 AE 相冲,排队成立。接力链是三段:订阅端 sync worker 消费变慢(它本地也可能正陷在判例一的行等待里)→ 发布端 COPY 的输出没人取,COPY 事务拖长 → AS 不放,发布端 AE 排队。三段等待分布在两台机器上,每张等待图只看得见自己那一段。

```mermaid
flowchart LR
    SUB["订阅端 sync worker<br/>消费变慢或卡住"] -->|"COPY 输出没人取"| COPY["发布端 COPY 事务拖长<br/>表上持 AccessShareLock"]
    COPY -->|"AS 与 AE 相冲"| DDL["发布端 DDL<br/>AccessExclusiveLock 排队"]
    DDL -.->|"追根因要跨回订阅端"| SUB
```

边界一句话收束:**稳态 apply 不持发布端的表锁**——逻辑解码不锁表,发布端 DDL 被 apply 场景卡住,只在初值 copy 的窗口成立。把稳态的卡都赖在锁上,判例四会打脸。

---

## 4. 判例四:发布端清理被卡——这次没有锁在场

### 4.1 坐标

- 谁持锁:没有人。发布端被顶住的不是锁,是复制槽的坐标:`restart_lsn` 与 `catalog_xmin`。
- 谁等锁:没有。清理在等坐标前进,坐标由订阅端的确认推进。
- 哪个层级:无档位可查。`pg_locks` 里没有行,`pg_blocking_pids()` 返回空。
- 源码证据:确认只认「本地已落盘」`src/backend/replication/logical/worker.c:get_flush_position`;槽坐标并进清理判据 `src/backend/storage/ipc/procarray.c:ComputeXidHorizons`;WAL 回收以槽为下界 `src/backend/access/transam/xlog.c:KeepLogSeg`。
- 解开的手法:回到判例一至判例三找 apply 卡在哪;观察不看锁,看 `pg_replication_slots` 的 restart_lsn 与 confirmed_flush。

### 4.2 确认只认落盘

apply 每次反馈的 flush 坐标来自一张映射表:逐项检查远端事务的本地提交是否已落盘,没落盘的留在表里,坐标不前进。

```c
// src/backend/replication/logical/worker.c:3526-3547
get_flush_position(XLogRecPtr *write, XLogRecPtr *flush,
				   bool *have_pending_txes)
{
	dlist_mutable_iter iter;
	XLogRecPtr	local_flush = GetFlushRecPtr(NULL);

	*write = InvalidXLogRecPtr;
	*flush = InvalidXLogRecPtr;

	dlist_foreach_modify(iter, &lsn_mapping)
	{
		FlushPosition *pos =
			dlist_container(FlushPosition, node, iter.cur);

		*write = pos->remote_end;

		if (pos->local_end <= local_flush)
		{
			*flush = pos->remote_end;
			dlist_delete(iter.cur);
			pfree(pos);
		}
```

apply 卡住时,`have_pending_txes` 恒真,反馈里的 flush 停在原地(发送侧的组装在 `src/backend/replication/logical/worker.c:send_feedback`)。

### 4.3 坐标顶住的是什么

发布端算清理下界时,把槽的两条地平线一并取进来:

```c
// src/backend/storage/ipc/procarray.c:1784-1790
	/*
	 * Fetch slot horizons while ProcArrayLock is held - the
	 * LWLockAcquire/LWLockRelease are a barrier, ensuring this happens inside
	 * the lock.
	 */
	h->slot_xmin = procArray->replication_slot_xmin;
	h->slot_catalog_xmin = procArray->replication_slot_catalog_xmin;
```

`catalog_xmin` 顶住系统目录的清理,`slot_xmin` 顶住死元组的回收;WAL 回收另有一条线,保留段号取所有槽 restart_lsn 的最小值:

```c
// src/backend/access/transam/xlog.c:7991-8004
KeepLogSeg(XLogRecPtr recptr, XLogSegNo *logSegNo)
{
	XLogSegNo	currSegNo;
	XLogSegNo	segno;
	XLogRecPtr	keep;

	XLByteToSeg(recptr, currSegNo, wal_segment_size);
	segno = currSegNo;

	/* Calculate how many segments are kept by slots. */
	keep = XLogGetReplicationSlotMinimumLSN();
	if (keep != InvalidXLogRecPtr && keep < recptr)
	{
		XLByteToSeg(keep, segno, wal_segment_size);
```

apply 卡多久,这两条线就停多久。兜底是 `max_slot_wal_keep_size`:超过后槽先被标成 unreserved,下一次 checkpoint 把段删掉,槽变 removed(`src/backend/access/transam/xlog.c` 列出全部四个状态),复制断流,订阅要重建。

判例四的全部症状里没有一把锁——这就是开头说的「直觉对了一半」的那一半。

---

## 5. 判例五:并行 apply 的死锁环——缺边,补边

### 5.1 坐标

- 谁持锁:LA(leader apply worker)或 PA(并行 apply worker)之一,持两把会话锁之一,均以 AccessExclusive 档握住。
- 谁等锁:另一方以 AccessShare 档试锁;环上还串着普通的数据锁(订阅端唯一索引等)。
- 哪个层级:`LOCKTAG_APPLY_TRANSACTION`——新 tag,旧矩阵:tag 构成宏最后一行是 `DEFAULT_LOCKMETHOD`,与表锁共用同一张冲突表、同一个等待队列、同一个死锁检测。
- 源码证据:风险定义 `applyparallelworker.c`;两把锁的协议 `applyparallelworker.c`、`applyparallelworker.c`;tag 与构成 `lock.h:LockTagType`、`lock.h:SET_LOCKTAG_APPLY_TRANSACTION`;落锁点 `lmgr.c:LockApplyTransactionForSession`。
- 解开的手法:环闭合后,死锁检测器在 `deadlock_timeout` 到点时踢环上一员;观测走 `pg_locks` 的 applytransaction 行(§5.5)。

### 5.2 风险:发布端独立,订阅端依赖

风险定义写在头注释里:发布端串行执行、从不相遇的两个事务,到了订阅端可能并发——因为**两端的数据库结构可以不同**(订阅端多了唯一键、约束),发布端不存在的依赖,订阅端凭空长出来。注释还补了一句:就算不开并行,apply 与本地会话并发时,同样的依赖错位照样发生。

```c
// src/backend/replication/logical/applyparallelworker.c:60-67
 * Locking Considerations
 * ----------------------
 * We have a risk of deadlock due to concurrently applying the transactions in
 * parallel mode that were independent on the publisher side but became
 * dependent on the subscriber side due to the different database structures
 * (like schema of subscription tables, constraints, etc.) on each side. This
 * can happen even without parallel mode when there are concurrent operations
 * on the subscriber. In order to detect the deadlocks among leader (LA) and
```

### 5.3 两把锁,各补一条边

先看环缺在哪。场景一(LA 对 PA):PA 执行 TX-1,LA 执行 TX-2,LA 撞上订阅端唯一键等 PA 放行,PA 做完手头的变更块等 LA 发下一批。PA 的那个等待睡在共享内存的消息队列上,lmgr 的等待图里没有它,环闭不上,卡死无解。

流锁(stream,objid=0)补的正是这条边:LA 在发 STREAM_STOP 前以 AE 握住;PA 把手头变更块耗尽、没有下一块可处理时,以 AS 试锁——拿到立刻放。

```c
// src/backend/replication/logical/applyparallelworker.c:87-99
 * In order for lmgr to detect this, we have LA acquire a session lock on the
 * remote transaction (by pa_lock_stream()) and have PA wait on the lock before
 * trying to receive the next stream of changes. Specifically, LA will acquire
 * the lock in AccessExclusive mode before sending the STREAM_STOP and will
 * release it if already acquired after sending the STREAM_START, STREAM_ABORT
 * (for toplevel transaction), STREAM_PREPARE, and STREAM_COMMIT. The PA will
 * acquire the lock in AccessShare mode after processing STREAM_STOP and
 * STREAM_ABORT (for subtransaction) and then release the lock immediately
 * after acquiring it.
 *
 * The lock graph for the above example will look as follows:
 * LA (waiting to acquire the lock on the unique index) -> PA (waiting to
 * acquire the stream lock) -> LA
```

场景二是三方环:PA-1、PA-2 各执行一个事务,PA-2 撞唯一键等 PA-1,PA-1 等 LA 的后续消息,LA 为保提交序等 PA-2 收尾。事务锁(xact,objid=1)方向反过来:PA 从事务首条消息握到提交,LA 在收尾命令处以 AS 等 PA 放手。

```c
// src/backend/replication/logical/applyparallelworker.c:114-129
 * In order for lmgr to detect this, we have PA acquire a session lock (this is
 * a different lock than referred in the previous case, see
 * pa_lock_transaction()) on the transaction being applied and have LA wait on
 * the lock before proceeding in the transaction finish commands. Specifically,
 * PA will acquire this lock in AccessExclusive mode before executing the first
 * message of the transaction and release it at the xact end. LA will acquire
 * this lock in AccessShare mode at transaction finish commands and release it
 * immediately.
 *
 * The lock graph for the above example will look as follows:
 * LA (waiting to acquire the transaction lock) -> PA-2 (waiting to acquire the
 * lock due to unique index constraint) -> PA-1 (waiting to acquire the stream
 * lock) -> LA
 *
 * This way when LA is waiting to finish the transaction end command to preserve
 * the commit order, we will be able to detect deadlock, if any.
```

「拿到就立刻放」是这段协议最容易读反的地方:它不为互斥,只为制造一条等待——LA 正持 AE 时,PA 的 AS 请求真睡进锁队列,哪怕一瞬,「PA 等 LA」就进了等待图。两侧的落锁点:

```c
// src/backend/replication/logical/worker.c:1678-1687
		case TRANS_LEADER_SEND_TO_PARALLEL:
			Assert(winfo);

			/*
			 * Lock before sending the STREAM_STOP message so that the leader
			 * can hold the lock first and the parallel apply worker will wait
			 * for leader to release the lock. See Locking Considerations atop
			 * applyparallelworker.c.
			 */
			pa_lock_stream(winfo->shared->xid, AccessExclusiveLock);
```

```c
// src/backend/replication/logical/applyparallelworker.c:1623-1628
	if (pg_atomic_sub_fetch_u32(&MyParallelShared->pending_stream_count, 1) == 0)
	{
		pa_lock_stream(MyParallelShared->xid, AccessShareLock);
		pa_unlock_stream(MyParallelShared->xid, AccessShareLock);
	}
}
```

事务锁这一等,买回的正是单通道时代免费拿到的提交序:「LA 必须等 PA 先提交,轮到自己才能提交」,现在以锁等待的形式存在于等待图里。

```c
// src/backend/replication/logical/applyparallelworker.c:1285-1306
/*
 * Wait until the parallel apply worker's transaction finishes.
 */
static void
pa_wait_for_xact_finish(ParallelApplyWorkerInfo *winfo)
{
	/*
	 * Wait until the parallel apply worker set the state to
	 * PARALLEL_TRANS_STARTED which means it has acquired the transaction
	 * lock. This is to prevent leader apply worker from acquiring the
	 * transaction lock earlier than the parallel apply worker.
	 */
	pa_wait_for_xact_state(winfo, PARALLEL_TRANS_STARTED);

	/*
	 * Wait for the transaction lock to be released. This is required to
	 * detect deadlock among leader and parallel apply workers. Refer to the
	 * comments atop this file.
	 */
	pa_lock_transaction(winfo->shared->xid, AccessShareLock);
	pa_unlock_transaction(winfo->shared->xid, AccessShareLock);
```

收尾的握手顺序有个讲究:PA 先置 FINISHED 再放 AE 锁——顺序反过来,LA 的试锁成功后核对状态,会报「lost connection to the parallel apply worker」。

```c
// src/backend/replication/logical/worker.c:2246-2251
			/*
			 * It is important to set the transaction state as finished before
			 * releasing the lock. See pa_wait_for_xact_finish.
			 */
			pa_set_xact_state(MyParallelShared, PARALLEL_TRANS_FINISHED);
			pa_unlock_transaction(xid, AccessExclusiveLock);
```

LA 的收口:先放流锁,再等 PA 收尾,然后才记 flush 坐标——注释自己把目的说破了。

```c
// src/backend/replication/logical/applyparallelworker.c:1630-1655
/*
 * Finish processing the streaming transaction in the leader apply worker.
 */
void
pa_xact_finish(ParallelApplyWorkerInfo *winfo, XLogRecPtr remote_lsn)
{
	Assert(am_leader_apply_worker());

	/*
	 * Unlock the shared object lock so that parallel apply worker can
	 * continue to receive and apply changes.
	 */
	pa_unlock_stream(winfo->shared->xid, AccessExclusiveLock);

	/*
	 * Wait for that worker to finish. This is necessary to maintain commit
	 * order which avoids failures due to transaction dependencies and
	 * deadlocks.
	 */
	pa_wait_for_xact_finish(winfo);

	if (!XLogRecPtrIsInvalid(remote_lsn))
		store_flush_position(remote_lsn, winfo->shared->last_commit_end);

	pa_free_worker(winfo);
}
```

三方环与时序收成一张图:

```mermaid
sequenceDiagram
    participant LA as Leader Apply
    participant P1 as PA-1
    participant P2 as PA-2
    Note over P1,P2: PA-1 执行 TX-1,PA-2 执行 TX-2
    P2->>P1: TX-2 撞订阅端唯一键,等 TX-1 收尾
    P1->>LA: 流锁试锁,等下一批 stream 消息
    LA->>P2: 收尾命令处等 PA-2 的事务锁,保提交序
    Note over LA,P2: 三方环闭成,lmgr 全部看得见
    Note over LA: deadlock_timeout 到点,检测器踢环上一员
```

### 5.4 新 tag,借来的 mode

PG 16 没有发明新的锁级别、没有发明新模式,只加了一类 tag。头文件对 tag 的说明只有一句:tag 决定「锁什么」(`src/include/storage/lock.h:LockTagType`);枚举末尾就是为 apply 而生的那一个:

```c
// src/include/storage/lock.h:133-134
 * The LockTagType enum defines the different kinds of objects we can lock.
 * We can handle up to 256 different LockTagTypes.
```

```c
// src/include/storage/lock.h:145-151
	LOCKTAG_SPECULATIVE_TOKEN,	/* speculative insertion Xid and token */
	LOCKTAG_OBJECT,				/* non-relation database object */
	LOCKTAG_USERLOCK,			/* reserved for old contrib/userlock code */
	LOCKTAG_ADVISORY,			/* advisory user locks */
	LOCKTAG_APPLY_TRANSACTION,	/* transaction being applied on a logical
								 * replication subscriber */
} LockTagType;
```

tag 的构成:库 OID + 订阅 OID + 远端 xid + objid;最后一行的 `DEFAULT_LOCKMETHOD` 是关键——同一张八级冲突矩阵原样复用。

```c
// src/include/storage/lock.h:279-289
/*
 * ID info for a remote transaction on a logical replication subscriber is: DB
 * OID + SUBSCRIPTION OID + TRANSACTION ID + OBJID
 */
#define SET_LOCKTAG_APPLY_TRANSACTION(locktag,dboid,suboid,xid,objid) \
	((locktag).locktag_field1 = (dboid), \
	 (locktag).locktag_field2 = (suboid), \
	 (locktag).locktag_field3 = (xid), \
	 (locktag).locktag_field4 = (objid), \
	 (locktag).locktag_type = LOCKTAG_APPLY_TRANSACTION, \
	 (locktag).locktag_lockmethodid = DEFAULT_LOCKMETHOD)
```

同一类 tag 下,再拿 objid 区分两把语义不同的锁:

```c
// src/backend/replication/logical/applyparallelworker.c:205-210
/*
 * The type of session-level lock on a transaction being applied on a logical
 * replication subscriber.
 */
#define PARALLEL_APPLY_LOCK_STREAM	0
#define PARALLEL_APPLY_LOCK_XACT	1
```

mode 的语义跟着 tag 走,不跟着名字走:同一个 `AccessShareLock`,tag 是 relation 时是「我要读表」,tag 是 applytransaction 时只是「等它放手的信号」;`AccessExclusiveLock` 在这里也不是「DDL 大锁」,只是「独占占位」。真正落锁的入口在 lmgr,`LockAcquire` 的第三个参数 true 表示会话级:

```c
// src/backend/storage/lmgr/lmgr.c:1201-1221
/*
 *		LockApplyTransactionForSession
 *
 * Obtain a session-level lock on a transaction being applied on a logical
 * replication subscriber. See LockRelationIdForSession for notes about
 * session-level locks.
 */
void
LockApplyTransactionForSession(Oid suboid, TransactionId xid, uint16 objid,
							   LOCKMODE lockmode)
{
	LOCKTAG		tag;

	SET_LOCKTAG_APPLY_TRANSACTION(tag,
								  MyDatabaseId,
								  suboid,
								  xid,
								  objid);

	(void) LockAcquire(&tag, lockmode, true, false);
}
```

为什么是会话级?头注释单独开了一节作答:两把锁都可能在整个事务之外拿放,而且 leader 的流锁要跨事务边界、握到流式事务收尾为止。

```c
// src/backend/replication/logical/applyparallelworker.c:149-155
 * Lock types
 * ----------
 * Both the stream lock and the transaction lock mentioned above are
 * session-level locks because both locks could be acquired outside the
 * transaction, and the stream lock in the leader needs to persist across
 * transaction boundaries i.e. until the end of the streaming transaction.
 *-------------------------------------------------------------------------
```

还有一个「为什么不用现成原语」的答案在判例六拆:两阶段提交下 `XactLockTableWait` 等不到头,所以等「远端事务收尾」必须另造 tag。

### 5.5 观测:applytransaction 在 pg_locks 里的长相

`pg_locks` 的 locktype 列把十二类 tag 原样列出来;applytransaction 的列映射单独一个 case:

```c
// src/backend/utils/adt/lockfuncs.c:28-41
const char *const LockTagTypeNames[] = {
	"relation",
	"extend",
	"frozenid",
	"page",
	"tuple",
	"transactionid",
	"virtualxid",
	"spectoken",
	"object",
	"userlock",
	"advisory",
	"applytransaction"
};
```

```c
// src/backend/utils/adt/lockfuncs.c:328-338
			case LOCKTAG_APPLY_TRANSACTION:
				values[1] = ObjectIdGetDatum(instance->locktag.locktag_field1);
				values[8] = ObjectIdGetDatum(instance->locktag.locktag_field2);
				values[6] = ObjectIdGetDatum(instance->locktag.locktag_field3);
				values[9] = Int16GetDatum(instance->locktag.locktag_field4);
				nulls[2] = true;
				nulls[3] = true;
				nulls[4] = true;
				nulls[5] = true;
				nulls[7] = true;
				break;
```

对照 `pg_locks` 的列序读:database=库 OID,transactionid=远端 xid,objid=订阅 OID,objsubid=0 是流锁、1 是事务锁;relation/page/tuple/virtualxid 全空。

等待者的 wait_event 同名(`src/backend/utils/activity/wait_event_names.txt`)。「哪把锁、谁在等」一行 SQL 全齐:

```sql
# pg_locks 里一眼分出两把锁与等待者
SELECT pid, granted, mode, transactionid, objid, objsubid
FROM pg_locks WHERE locktype = 'applytransaction'
ORDER BY granted, objsubid;
```

---

## 6. 判例六:two_phase 的 prepared 窗口——锁留给不在跑的事务

### 6.1 坐标

- 谁持锁:订阅端一个已经 PREPARE 的事务。apply worker 收到 PREPARE 消息后把本地事务 `PrepareTransactionBlock`,行锁表锁移交 prepared 状态,直到 COMMIT PREPARED 到来才放。
- 谁等锁:等这些行、这张表的全部本地会话。窗口由发布端什么时候发 COMMIT PREPARED 决定,不再由 apply 循环的节奏决定——发布端预提交之后崩了,窗口以小时计。
- 哪个层级:与判例二同一套表级机械,窗口被拉长到跨消息边界。
- 源码证据:本地 PREPARE 在 `src/backend/replication/logical/worker.c:apply_handle_prepare_internal`;`XactLockTableWait` 为什么等不到,在 `src/backend/replication/logical/applyparallelworker.c`。
- 解开的手法:盯 `pg_prepared_xacts`;COMMIT PREPARED 到来前别在订阅端排 DDL。

### 6.2 源码现场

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

注释里的 GID 细节值得读:GID 由订阅 oid 与远端 xid 合成,**不用发布端发来的 GID**——同一个订阅端上多个订阅指向同一个发布端时,同名的 prepared 事务会互相等死。

为什么并行 apply 不借 `XactLockTableWait` 等收尾:prepared 之后它仍把事务当「进行中」,等不到头。

```c
// src/backend/replication/logical/applyparallelworker.c:131-134
 * One might think we can use XactLockTableWait(), but XactLockTableWait()
 * considers PREPARED TRANSACTION as still in progress which means the lock
 * won't be released even after the parallel apply worker has prepared the
 * transaction.
```

判例五的两把会话锁因此必须另造 tag:在 two_phase 下,「等远端事务收尾」不能用「等本地 xid」代替。观测位也换了一处:prepared 期间锁照样占着,但账不在 apply 循环里,`pg_prepared_xacts` 才是这个窗口的台账。

---

## 7. 兜底:等待进不了等待图时,退回顺序

判例五补了两条边,但缺边的形态不止两种。第三种:LA 与 PA 之间的共享内存队列写满(容量 16 MB,`src/backend/replication/logical/applyparallelworker.c:PARALLEL_APPLY_KEY_MQ`),LA 等着发消息——这条等待同样不在 lmgr 里。

```c
// src/backend/replication/logical/applyparallelworker.c:136-147
 * 3) Deadlock when the shm_mq buffer is full
 *
 * In the previous scenario (ie. PA-1 and PA-2 are executing transactions
 * concurrently), if the shm_mq buffer between LA and PA-2 is full, LA has to
 * wait to send messages, and this wait doesn't appear in lmgr.
 *
 * To avoid this wait, we use a non-blocking write and wait with a timeout. If
 * the timeout is exceeded, the LA will serialize all the pending messages to
 * a file and indicate PA-2 that it needs to read that file for the remaining
 * messages. Then LA will start waiting for commit as in the previous case
 * which will detect deadlock if any. See pa_send_data() and
 * enum TransApplyAction.
```

对策是先不硬塞:发送改非阻塞,按 1 秒间隔重试,9 秒还不行就放弃直发。

```c
// src/backend/replication/logical/applyparallelworker.c:1178-1189
/*
 * This timeout is a bit arbitrary but testing revealed that it is sufficient
 * to send the message unless the parallel apply worker is waiting on some
 * lock or there is a serious resource crunch. See the comments atop this file
 * to know why we are using a non-blocking way to send the message.
 */
#define SHM_SEND_RETRY_INTERVAL_MS 1000
#define SHM_SEND_TIMEOUT_MS		(10000 - SHM_SEND_RETRY_INTERVAL_MS)

	for (;;)
	{
		result = shm_mq_send(winfo->mq_handle, nbytes, data, true, true);
```

超时后 LA 把剩余变更落进文件,自己转去等提交——等待重新回到等待图里。切换的触发点有两个:发送侧每条消息发不进去就转,提交侧最后再转一次:

```c
// src/backend/replication/logical/worker.c:606-614
			if (pa_send_data(winfo, s->len, s->data))
				return (action != LOGICAL_REP_MSG_RELATION &&
						action != LOGICAL_REP_MSG_TYPE);

			/*
			 * Switch to serialize mode when we are not able to send the
			 * change to parallel apply worker.
			 */
			pa_switch_to_partial_serialize(winfo, false);
```

```c
// src/backend/replication/logical/applyparallelworker.c:1239-1252
	winfo->serialize_changes = true;

	/* Initialize the stream fileset. */
	stream_start_internal(winfo->shared->xid, true);

	/*
	 * Acquires the stream lock if not already to make sure that the parallel
	 * apply worker will wait for the leader to release the stream lock until
	 * the end of the transaction.
	 */
	if (!stream_locked)
		pa_lock_stream(winfo->shared->xid, AccessExclusiveLock);

	pa_set_fileset_state(winfo->shared, FS_SERIALIZE_IN_PROGRESS);
```

立场值得单独记:**一致性(提交序)是目的,并行度是可以随时牺牲的量**。锁把等待变得可检测,前提是环真的闭合;连检测都可能失效时,正确动作是退回单通道的顺序模式,用确定性换并行性。判例四的槽坐标与这里的消息队列,是「卡而不锁」的两个形态;把它们排进判定分支,排查才有完整地图。

```mermaid
flowchart TB
    ST["apply 迟滞,先问:等待在哪一层"] --> Q1{"pg_locks 里有<br/>等待行吗"}
    Q1 -- "有,locktype=applytransaction" --> A1["判例五<br/>objsubid 分流锁与事务锁<br/>pg_blocking_pids 画环"]
    Q1 -- "有,locktype=transactionid" --> A2["判例一<br/>apply 在等本地事务收尾"]
    Q1 -- "有,locktype=relation" --> A3["判例二/三<br/>按档位与哪台机器定位"]
    Q1 -- "没有" --> A4["判例四<br/>看 pg_replication_slots 的坐标"]
    A4 --> A5["prepared 未决<br/>判例六"]
```

---

## 8. 速查表:场景 × 持锁方 × 等待方 × 层级 × 解法

| 场景 | 持锁方 | 等待方 | 层级 | 解法 |
| --- | --- | --- | --- | --- |
| 本地长事务压 apply | 订阅端本地会话(持行,未提交) | apply 重放该行 | `LOCKTAG_TRANSACTION` · ShareLock | 等收尾,或杀本地事务;`pg_blocking_pids()` 定位 |
| apply 长事务压本地 DDL | apply(表 RX) | 本地 DDL(AE)、CREATE INDEX(S) | `LOCKTAG_RELATION` · RX | 等 apply 提交;发布端拆大事务;DDL 避开重放窗口 |
| TRUNCATE 重放压读者 | apply(表 AE) | 连 SELECT(AS)都在等 | `LOCKTAG_RELATION` · AE | 窗口短;高峰避开 |
| 本地 VACUUM 压 TRUNCATE | 本地 VACUUM(表 SUE) | apply 的 TRUNCATE(AE) | `LOCKTAG_RELATION` · SUE | 让 VACUUM 走完;单通道随之停摆 |
| copy 窗口压发布端 DDL | 发布端 COPY(表 AS) | 发布端 DDL(AE) | `LOCKTAG_RELATION` · AS | 初值完成再发 DDL;别在窗口发 AE |
| 发布端清理被顶 | 无锁——槽坐标 | WAL 回收、目录与死元组清理 | 无锁;restart_lsn / catalog_xmin | 修 apply 的卡点;盯 `pg_replication_slots` |
| 并行 apply 死锁环 | LA 或 PA(会话锁 AE) | 对方 AS 试锁 | `LOCKTAG_APPLY_TRANSACTION` | 检测器踢一员;查 pg_locks 的 applytransaction 行 |
| two_phase prepared 窗口 | prepared 事务(表 RX) | 本地 DDL 与行等待 | `LOCKTAG_RELATION` · RX | 盯 `pg_prepared_xacts`;COMMIT PREPARED 前别排 DDL |
| 检测失效(队列满) | — | LA 等 shm_mq | 不进等待图 | 9 秒超时转序列化,退回顺序 |

读表两条:层级列写的是 tag 不是 mode 名——同一档 mode 在不同 tag 上语义不同,判例五已演示过;「解法」列的第一步都是把卡点定位到具体判例,而不是调大某个超时。

---

## 9. 下一篇

本文拆到「为什么造这两把锁」为止。加放时序的完整表格、PA 调用流程、监控细节,在下一篇[并行 Apply：lock_stream 死锁防护](../../L14-replication-logical/postgresql-apply-parallel-lock-stream/index.html)——那篇把两把锁的每个消息边界摊开,与本文判例五一一对应。

按需展开:

- apply worker 执行环境为什么特殊(跳过 parse/plan、触发器语义):[Apply Worker：与客户端执行差在哪](../../L14-replication-logical/postgresql-apply-vs-client-dml/index.html)
- 发布端提交序的第一现场——为什么解码能按提交序吐事务:[ReorderBuffer：事务与变更流的绑定](../../L14-replication-logical/postgresql-logical-replication-reorderbuffer-transaction/index.html)
- 订阅端全景(进程模型、冲突记账、表同步):主线章[订阅端 apply 与 DDL 同步：远端事务怎么在本地重放](../../L15-replication-apply/learning-path/23-subscription-apply-and-ddl-sync.md)

回头看锁层级篇:三级八级回答「等待发生时,等的是哪种机械、多强」;本文补的是「这个等待代表什么语义」——速查表的层级列,两半合起来才读得全。
