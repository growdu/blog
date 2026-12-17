---
description: "一条 UPDATE 从发布端到订阅端,要跨过执行器、堆、索引、WAL、快照、目录、锁、进程十来套既有机械。按 REL_18_7 把这条链拆成七个站,把一致性拆成六道闸:顺序、原子、进度原子固化、解码可见性、约束、初值——每道闸都是既有机械在复制语境下的用法,不是新发明。"
tldr: "逻辑复制自己几乎没有存储机械:发布端借 WAL,订阅端借执行器。一条 UPDATE 走七站,一致性靠六道闸;全部闸门的根是同一个设计——复制进度与数据提交绑定在同一个临界区里。"
difficulty: 3
---

# 逻辑复制：一条 UPDATE 的全库之旅

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,以一条 UPDATE 的完整旅程为线索,按 REL_18_7 拆逻辑复制对执行器、WAL、MVCC、目录、锁、进程的复用,与六道一致性闸门的源码落点 | 2026-12-16 |

> 发布端一句 `UPDATE accounts SET balance = balance - 100 WHERE id = 42`,订阅端毫秒后看到同一行变了。直觉说「复制就是转发」,但把这条链上动过的机械数一遍,比直觉多得多:执行器、堆、索引、WAL、事务、快照、目录、锁、进程、内存——数据库主干几乎全套出场。本文顺着这条 UPDATE 走完全程,回答两个问题:**逻辑复制到底把哪些机制串了起来,每一段的一致性靠什么保证**。前置:
>
> - [逻辑复制：为什么需要，怎么工作](../../L14-replication-logical/learning-path/13-logical-replication.md)——解码、重组、apply 的机制概览在那篇,本文不重复介绍,只讲机械之间的接缝
> - [订阅端 apply 与 DDL 同步：远端事务怎么在本地重放](./learning-path/23-subscription-apply-and-ddl-sync.md)——apply worker 的进程模型与执行细节在那篇,本文引用不展开
> - [逻辑复制：LSN 推进全景](../../L14-replication-logical/postgresql-logical-replication-lsn-flow/index.html)——LSN 的每一步推进在那篇拆过,本文只取与一致性直接相关的几个坐标

## 0. 钩子:复制没有自己的存储机械

想找「逻辑复制的存储引擎」会扑空。发布端不额外记第二种日志——逻辑解码读的就是 WAL 本身;订阅端也不直接改数据页——apply 的写入走的就是普通执行器。整个逻辑复制里,**发布端借 WAL 当唯一事实,订阅端借执行器当写入路径**,自己新增的只有三样东西:重组器(reorder buffer)、一套协议消息、一个进度坐标(replication origin)。其余全是既有机械的重新组合。

这不是偷懒,是设计。发布端只记一本账(WAL),崩溃恢复与逻辑解码共用同一条流,「两端对不上」这一类问题从根上不存在;订阅端走执行器,约束检查、生成列、行锁这些正确性保证就是免费的——代价是执行成本与冲突面(冲突处置见[apply 冲突：七类遭遇与三层处置](./postgresql-apply-conflict-handling/index.html))。物理复制是另一个极端:重放的是页镜像,订阅端是主库的物理复制品,没有自己的约束裁决权(两条路的分野见[物理复制深入](../../L13-replication-physical/learning-path/12-physical-replication.md))。

**一句话主旨**:逻辑复制是一条把数据库主干机械串起来的链——发布端执行器写 WAL(站 1-2),walsender 读 WAL、用 MVCC 的历史快照解码、按提交序重组(站 3-5),订阅端 apply worker 借执行器写回(站 6-7);一致性不靠新机械,靠**六道闸**,每道闸都是既有机械在复制语境下的用法,而全部闸门的根是同一个设计:**复制进度与数据提交绑定在同一个临界区里**。

**读者起点**:读过主线 13(逻辑复制概览)与主线 23(apply 概览),知道 LSN、WAL、MVCC 是什么。不需要读过 snapbuild.c 或 reorderbuffer.c,深挖文按文中链接展开。

---

## 1. 地图:一条 UPDATE 走过的七站

| 站 | 谁在做 | 发生什么 | 借用的既有机械 | 源码落点 |
| --- | --- | --- | --- | --- |
| 1 写 | 发布端执行器 | 改堆元组、维护索引,顺手把变更写成 WAL 记录,LSN 在这一刻诞生 | 执行器、堆、索引、WAL | `heapam.c:2250` |
| 2 提交 | 发布端事务 | commit 记录入 WAL;同一临界区里把复制的进度坐标推一格 | 事务、replication origin | `xact.c:1440-1457` |
| 3 读 | walsender | xlogreader 单循环逐条读 WAL,要读的页没落盘就等落盘 | 进程家族、WAL 落盘 | `walsender.c:3481-3498` |
| 4 判可见 | snapbuild | 从 WAL 里考古出历史快照,判「这条变更的目录当时长什么样」 | MVCC、系统目录 | `snapbuild.c:98-113` |
| 5 拼与滤 | reorder buffer + pgoutput | 按 xid 把零散变更拼回事务,超内存上限流式或溢盘;按 publication 过滤,replica identity 决定 UPDATE/DELETE 带不带旧行 | 内存上下文、目录 | `reorderbuffer.c:4047`、`pgoutput.c:1508-1538` |
| 6 写回 | apply worker | 懒开本地事务,按名开表、换列映射,走普通执行器插堆、维护索引、撞约束 | 执行器、索引、锁、relcache | `worker.c:2425-2438`、`execReplication.c:663-685` |
| 7 固化与确认 | 订阅端事务 + 槽 | 本地提交时原子推进 origin 进度;把「本地已落盘」换算回远端 LSN 反馈;槽据此放行 WAL 回收 | 事务、origin、槽、WAL 回收 | `worker.c:2289-2315`、`worker.c:3529-3547`、`xlog.c:8001` |

站的分布:1-5 在发布端,3-5 全在 walsender 一个进程里;6-7 在订阅端 apply worker 一个进程里。两端的相遇点只有一条 TCP 连接上的协议字节流——**除字节流外,两端没有任何共享状态**,这是理解六道闸的前提:所有一致性必须由「两端各自正确 + 交换的信息可信」拼出来。

---

## 2. 发布端:变更先变成 WAL,复制才有唯一事实

### 2.1 执行器顺手把变更写进 WAL

站 1 没有任何复制专属代码。`UPDATE` 的行变更由 `heap_update` 改写堆元组并调用 `XLogInsert`;INSERT 的落点在 `heap_insert`(`src/backend/access/heap/heapam.c:2250`),UPDATE/DELETE 以同样方式各写各的记录。堆、索引、WAL 三套机械在这里协同,复制只是一个「搭便车」的读者。

唯一值得单独看的两行是 origin 标志(`src/backend/access/heap/heapam.c:2244-2253`):

```c
// src/backend/access/heap/heapam.c:2244-2253
		/* filtering by origin on a row level is much more efficient */
		XLogSetRecordFlags(XLOG_INCLUDE_ORIGIN);

		if (vmbuffer_modified)
			XLogRegisterBuffer(HEAP_INSERT_BLKREF_VM, vmbuffer, 0);

		recptr = XLogInsert(RM_HEAP_ID, info);

		PageSetLSN(page, recptr);
```

`XLOG_INCLUDE_ORIGIN` 让每条记录里带上「这条 WAL 是谁的会话写的」——apply worker 写订阅端时设了自己的 origin,于是订阅端产生的 WAL 也带着 origin 信息;当订阅端同时是另一条复制链的发布端(级联、双向),解码端就能在行级认出「这条变更是我 apply 出去的」,origin 过滤因此能下推到每一行,而不是每个事务。注释原话 "filtering by origin on a row level is much more efficient"。双向复制能成立,根子在这一个标志位。

### 2.2 提交的临界区:数据与进度同生共死

站 2 是全篇最重要的一段代码。事务提交写 commit 记录时,如果本会话设置过 replication origin(apply worker 就是这样),**复制的进度推进被安排在同一个临界区里**(`src/backend/access/transam/xact.c:1440-1457`):

```c
// src/backend/access/transam/xact.c:1440-1457
		START_CRIT_SECTION();
		MyProc->delayChkptFlags |= DELAY_CHKPT_START;

		/*
		 * Insert the commit XLOG record.
		 */
		XactLogCommitRecord(GetCurrentTransactionStopTimestamp(),
							nchildren, children, nrels, rels,
							ndroppedstats, droppedstats,
							nmsgs, invalMessages,
							RelcacheInitFileInval,
							MyXactFlags,
							InvalidTransactionId, NULL /* plain commit */ );

		if (replorigin)
			/* Move LSNs forward for this replication origin */
			replorigin_session_advance(replorigin_session_origin_lsn,
									   XactLastRecEnd);
```

两个动作挨着发生:commit 记录进 WAL;`replorigin_session_advance` 把这个 origin 的进度推到本事务的终点。它们在同一个 `START_CRIT_SECTION()` 里,崩溃恢复时二者要么都在、要么都不在。**这一段是六道闸共同的根**——§6 闸 3 的「进度不丢不重」直接建立在这几行上;订阅端 apply worker 的本地提交走的就是这段代码(§5.4)。

### 2.3 取舍:为什么没有第二种日志

老一代复制方案(SLONY 时代)走触发器:每张表装触发器,变更写进中间表,再由独立进程搬走。它不依赖 WAL,但要为复制维护第二本账——中间表本身要占空间、要清理,触发器拖慢每条 DML,而且**崩溃后两本账对不对得上成了新问题**。PG 选了搭 WAL 的便车:WAL 本来就为崩溃恢复而生,承诺「写过的必然可重放」,逻辑解码直接继承这份承诺,复制的持久性保证不用重新发明。代价是解码必须处理 WAL 的物理形态(§3 的可见性问题),这笔账记在解码侧,而不是记在每条 DML 上。

---

## 3. 读取与解码:把物理日志读回「逻辑事实」

### 3.1 walsender 的单循环

walsender 是 postmaster fork 的专用 backend(L02 进程家族),`CREATE_REPLICATION SLOT ... LOGICAL` 之后进入发送循环。逻辑发送的每一步是:读一条记录 → 交给解码器 → 推进 sentPtr(`src/backend/replication/walsender.c:3481-3498`):

```c
// src/backend/replication/walsender.c:3481-3498
	record = XLogReadRecord(logical_decoding_ctx->reader, &errm);

	/* xlog record was invalid */
	if (errm != NULL)
		elog(ERROR, "could not find record while sending logically-decoded data: %s",
			 errm);

	if (record != NULL)
	{
		/*
		 * Note the lack of any call to LagTrackerWrite() which is handled by
		 * WalSndUpdateProgress which is called by output plugin through
		 * logical decoding write api.
		 */
		LogicalDecodingProcessRecord(logical_decoding_ctx, logical_decoding_ctx->reader);

		sentPtr = logical_decoding_ctx->reader->EndRecPtr;
	}
```

单循环意味着**读的顺序就是 WAL 的物理顺序**,这条顺序性是后面一切排序的地基。读不到时呢?读页回调 `logical_read_xlog_page` 里挂着 `WalSndWaitForWal`(`src/backend/replication/walsender.c:1047-1060`):要读的记录还没落盘,就等 WAL flush 再读——walsender 永远不会发出一段「数据库自己还没保证持久」的内容,发送进度天然被 WAL 的落盘进度背书。这里借的是 L09 的机械:WAL buffer 与 flush 进度,不是复制新造的。

### 3.2 解码也是 MVCC:snapbuild 从日志里重建快照

解码器面对一个尴尬处境:它要判「这条变更的目录当时长什么样」,但它是旁路读者——**没有 ProcArray、没有锁,拿不到普通 MVCC 的任何运行时信息**。PG 的答法是从 WAL 里考古:日志里唯一能看见「当时谁在跑」的记录是 standby 的 `xl_running_xacts`(L09 的 standby 站),snapbuild 就靠它补出历史快照(`src/backend/replication/logical/snapbuild.c:98-113`):

```c
// src/backend/replication/logical/snapbuild.c:98-113
	 * Initially the machinery is in the START stage. When an xl_running_xacts
	 * record is read that is sufficiently new (above the safe xmin horizon),
	 * there's a state transition. If there were no running xacts when the
	 * xl_running_xacts record was generated, we'll directly go into CONSISTENT
	 * state, otherwise we'll switch to the BUILDING_SNAPSHOT state. Having a full
	 * snapshot means that all transactions that start henceforth can be decoded
	 * in their entirety, but transactions that started previously can't. In
	 * FULL_SNAPSHOT we'll switch into CONSISTENT once all those previously
	 * running transactions have committed or aborted.
	 *
	 * Only transactions that commit after CONSISTENT state has been reached will
	 * be replayed, even though they might have started while still in
	 * FULL_SNAPSHOT. That ensures that we'll reach a point where no previous
	 * changes has been exported, but all the following ones will be. That point
	 * is a convenient point to initialize replication from, which is why we
	 * export a snapshot at that point, which *can* be used to read normal data.
```

四态状态机(START → BUILDING_SNAPSHOT → FULL_SNAPSHOT → CONSISTENT)的推进全由 `xl_running_xacts` 驱动,细节在[SnapBuild：目录快照子系统](../../L14-replication-logical/postgresql-snapbuild-deep-dive/index.html)。这段注释还交代了两件事的分界:**快照管目录,提交管数据**。解码期访问系统目录(查 pg_class、pg_attribute 的历史版本)用的是 snapbuild 补出的历史快照——`SetupHistoricSnapshot` 把普通 catalog 快照换掉(`reorderbuffer.c:2232`);而用户数据的可见性不走快照,靠重组器把变更扣到提交才放行(§3.3)。最后一句是初始同步的锚:CONSISTENT 点可以导出一个能读普通数据的快照——表同步的 copy 就站在这个点上(§6 闸 6)。

历史快照是普通 MVCC 的「历史版」:同一套可见性问题(HeapTupleSatisfies 的变体),换一套只能看日志的答法。这是逻辑复制对 L05 最深的一处借用——不是调用它,而是**为它造了一个考古场景**。

### 3.3 重组:出口顺序就是提交顺序

WAL 的到达顺序不等于提交顺序——长事务的变更先写、提交记录后写,如果把到达序当提交序发出去,订阅端会看到「A 事务的变更先到,A 还没提交 B 的变更就来了」。reorder buffer 按事务把变更扣住,等 commit 记录到达才放行:单条路径是 `DecodeCommit` 在 WAL 顺序上调 `ReorderBufferCommit`(`decode.c:242`、`decode.c:734`),后者把攒好的事务交给输出插件(`reorderbuffer.c:2887-2903`)。**放行的顺序就是 commit 记录的 LSN 序,即提交序**——闸 1 在发布端的根就在这个出口。

扣住变更要花内存,预算由 `logical_decoding_work_mem` 控制,超限的选择只有两个:流式提前发送(PG 14+,订阅端有 spool 兜底)或落盘溢出(`src/backend/replication/logical/reorderbuffer.c:4047-4068`):

```c
// src/backend/replication/logical/reorderbuffer.c:4047-4068
	while (rb->size >= logical_decoding_work_mem * (Size) 1024 ||
		   (debug_logical_replication_streaming == DEBUG_LOGICAL_REP_STREAMING_IMMEDIATE &&
			rb->size > 0))
	{
		/*
		 * Pick the largest non-aborted transaction and evict it from memory
		 * by streaming, if possible.  Otherwise, spill to disk.
		 */
		if (ReorderBufferCanStartStreaming(rb) &&
			(txn = ReorderBufferLargestStreamableTopTXN(rb)) != NULL)
		{
			/* we know there has to be one, because the size is not zero */
			Assert(txn && rbtxn_is_toptxn(txn));
			Assert(txn->total_size > 0);
			Assert(rb->size >= txn->total_size);

			/* skip the transaction if aborted */
			if (ReorderBufferCheckAndTruncateAbortedTXN(rb, txn))
				continue;

			ReorderBufferStreamTXN(rb, txn);
		}
```

注意被逐出的是**整个事务**(挑最大的),不是最旧的几条变更——半事务溢出会破坏事务完整送达的性质。溢盘的文件增长方程与流式的订阅端兜底,[逻辑解码：spill 文件的增长方程](../../L14-replication-logical/postgresql-logical-replication-spill-deep-dive/index.html)与[ReorderBuffer：事务重组引擎](../../L14-replication-logical/postgresql-reorder-buffer-code-analysis/index.html)拆过。

### 3.4 过滤与行身份

重组放行后,变更先过输出插件的 publication 过滤(`src/backend/replication/pgoutput/pgoutput.c:1508-1538`):

```c
// src/backend/replication/pgoutput/pgoutput.c:1508-1538
	relentry = get_rel_sync_entry(data, relation);

	/* First check the table filter */
	switch (action)
	{
		case REORDER_BUFFER_CHANGE_INSERT:
			if (!relentry->pubactions.pubinsert)
				return;
			break;
		case REORDER_BUFFER_CHANGE_UPDATE:
			if (!relentry->pubactions.pubupdate)
				return;
			break;
		case REORDER_BUFFER_CHANGE_DELETE:
			if (!relentry->pubactions.pubdelete)
				return;

			/*
			 * This is only possible if deletes are allowed even when replica
			 * identity is not defined for a table. Since the DELETE action
			 * can't be published, we simply return.
			 */
			if (!change->data.tp.oldtuple)
			{
				elog(DEBUG1, "didn't send DELETE change because of missing oldtuple");
				return;
			}
			break;
		default:
			Assert(false);
	}
```

DELETE 分支的 `oldtuple` 检查是发布端对订阅端的承诺:订阅端找行全靠旧行的键值,没有 replica identity 的表连旧行都拼不出来,这条 DELETE 就发不出去。行身份的取法与 REPLICA IDENTITY FULL 的代价,见[行身份：REPLICA IDENTITY FULL 与等值比较](../../L14-replication-logical/postgresql-replica-identity-full/index.html)。过滤本身(publish 一张表、WHERE 行过滤、列清单)查的全是系统目录——get_rel_sync_entry 每次变更都核对目录项,目录变更靠失效消息刷新条目:发布端这边也踩在 L08 的机械上。RELATION 消息的按需补发(两端 schema 版本不一致才发)在 `maybe_send_schema`(`pgoutput.c:725`),订阅端拿它更新自己的关系映射。

---

## 4. 传输:协议只搬字节,一致性责任在两端

传输层没有一致性机械——协议就是一个有序字节流。变更消息在事务内按 WAL 序排列,BEGIN/COMMIT 消息圈出事务边界,这保证**到达序已经是「事务内变更序 + 事务间提交序」**。真正的一致性动作只有一件:反馈。

订阅端 apply worker 周期性(或被要求时)发 `r` 消息报三个坐标:write/flush/apply(收到、写盘、apply 到哪)。walsender 收到后按槽类型分流(`src/backend/replication/walsender.c:2552-2557`):逻辑槽走 `LogicalConfirmReceivedLocation`。这个函数有条硬规矩——**确认坐标不许倒退**(`src/backend/replication/logical/logical.c:1929-1946`):

```c
// src/backend/replication/logical/logical.c:1929-1946
		SpinLockAcquire(&MyReplicationSlot->mutex);

		/* remember the old restart lsn */
		restart_lsn = MyReplicationSlot->data.restart_lsn;

		/*
		 * Prevent moving the confirmed_flush backwards, as this could lead to
		 * data duplication issues caused by replicating already replicated
		 * changes.
		 *
		 * This can happen when a client acknowledges an LSN it doesn't have
		 * to do anything for, and thus didn't store persistently. After a
		 * restart, the client can send the prior LSN that it stored
		 * persistently as an acknowledgement, but we need to ignore such an
		 * LSN. See similar case handling in CreateDecodingContext.
		 */
		if (lsn > MyReplicationSlot->data.confirmed_flush)
			MyReplicationSlot->data.confirmed_flush = lsn;
```

注释把场景说死了:订阅端崩溃后重启,可能拿一个**旧**的、持久化过的 LSN 来确认——放它倒退,发布端会重发已复制的数据(重复);硬顶住,最多浪费一点重传。这行 `if` 是「不重」在传输面的守门员。

反馈还有两笔**物理后果**的账,都记在发布端:

- **WAL 保留**:槽的 `restart_lsn`(解码起点)不前进,`RemoveOldXlogFiles` 就不能删段——回收下界取所有槽的最小值(`xlog.c:8001`),超过 `max_slot_wal_keep_size` 才强制失效槽。订阅端不反馈,发布端磁盘涨;这条链的堵塞从来不表现为「网络慢」,先表现为「WAL 目录满」。
- **vacuum 被顶住**:解码要读目录的历史版本,槽的 `catalog_xmin` 顶住 vacuum 的清理下界(`procarray.c:1790` 把它算进 horizon),长解码会让目录膨胀。`LogicalConfirmReceivedLocation` 推进 `catalog_xmin` 时先写盘再改内存(`logical.c:1953-1967`)——崩溃后不能出现「内存以为能清、盘上记录丢失」的窗口,顺序反了就是目录行被清、解码崩溃。

---

## 5. 订阅端:借执行器把变更写回去

### 5.1 启动:从上次进度续播

apply worker 由 launcher 拉起(L02 进程家族,`launcher.c:1132`),第一件事是挂 origin、取进度(`src/backend/replication/logical/worker.c:4607-4617`):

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

`origin_startpos` 就是上次成功 apply 到的远端 LSN。拿着它向发布端发 `START REPLICATION`,发布端从这个点续播——**订阅端的崩溃恢复 = 从进度坐标重放**,没有别的恢复机制,也不需要别的:进度可靠(§6 闸 3),续播就可靠。

### 5.2 DML:开表、换元组、交给执行器

一条 INSERT 消息的处理入口(`src/backend/replication/logical/worker.c:2425-2438`):

```c
// src/backend/replication/logical/worker.c:2425-2438
	begin_replication_step();

	relid = logicalrep_read_insert(s, &newtup);
	rel = logicalrep_rel_open(relid, RowExclusiveLock);
	if (!should_apply_changes_for_rel(rel))
	{
		/*
		 * The relation can't become interesting in the middle of the
		 * transaction so it's safe to unlock it.
		 */
		logicalrep_rel_close(rel, RowExclusiveLock);
		end_replication_step();
		return;
	}
```

三个接缝都在这几行里。`begin_replication_step`(`worker.c:500-513`)是**懒事务**:第一条变更才 `StartTransactionCommand` 并挂全局快照——空事务连本地事务都不开。`logicalrep_rel_open` 按**名字**开本地表拿 `RowExclusiveLock`,顺带探测本地 DDL 是否动过映射(失效重建的分叉逻辑在[apply 冲突](./postgresql-apply-conflict-handling/index.html) §6);`should_apply_changes_for_rel` 查的是 `pg_subscription_rel` 台账(目录!)——初始同步没就绪的表,增量先扣着。协议元组到本地元组的列映射与类型转换由 relmap 完成,之后进入执行器。

执行器这一步(`src/backend/executor/execReplication.c:663-685`):

```c
// src/backend/executor/execReplication.c:663-685
		/* Compute stored generated columns */
		if (rel->rd_att->constr &&
			rel->rd_att->constr->has_generated_stored)
			ExecComputeStoredGenerated(resultRelInfo, estate, slot,
									   CMD_INSERT);

		/* Check the constraints of the tuple */
		if (rel->rd_att->constr)
			ExecConstraints(resultRelInfo, slot, estate);
		if (rel->rd_rel->relispartition)
			ExecPartitionCheck(resultRelInfo, slot, estate, true);

		/* OK, store the tuple and create index entries for it */
		simple_table_tuple_insert(resultRelInfo->ri_RelationDesc, slot);

		conflictindexes = resultRelInfo->ri_onConflictArbiterIndexes;

		if (resultRelInfo->ri_NumIndices > 0)
			recheckIndexes = ExecInsertIndexTuples(resultRelInfo,
												   slot, estate, false,
												   conflictindexes ? true : false,
												   &conflict,
												   conflictindexes, false);
```

生成列、NOT NULL/CHECK 约束、分区路由、堆插入、索引维护——一个不缺。这正是「订阅端是普通库」的落实:**约束不是复制出来的,是执行器兜底的**。UPDATE/DELETE 先按 replica identity 索引找行(找行时的行锁等待语义见[锁与一致性：apply 端的接缝](../../L05-access-transam/postgresql-lock-consistency-apply/index.html)),撞上唯一键或找不到行的处置是冲突篇的主题,不展开。apply 与普通客户端 DML 的完整差量(执行环境、replica 闸门、行身份降级)见[Apply Worker：与客户端执行差在哪](../../L14-replication-logical/postgresql-apply-vs-client-dml/index.html)。

### 5.3 一条豁免:FK 与触发器为什么被关

apply worker 起来时把会话切到复制角色(`worker.c:4702` 设 `session_replication_role = replica`):外键触发器与普通触发器被关,只有 `ENABLE REPLICA/ALWAYS` 的触发器照跑。这不是漏掉一致性,是**一致性的责任划分**:发布端提交这条变更时,同样的约束已经验过一遍,订阅端再验 FK 只会多付一次成本、还可能因本地数据时序误报;而唯一键这类「结构内」约束执行器路径上躲不掉(§5.2),保留。代价要说清:**这套豁免只在「单写」前提下成立**——双写时发布端的验证管不到订阅端本地写入,唯一键冲突就是终局(§6 闸 5)。

### 5.4 提交:进度搭着数据一起落地

远端事务的收尾(`src/backend/replication/logical/worker.c:2289-2315`):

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

顺序是死的:先把 `replorigin_session_origin_lsn` 设成本事务终点,**再** `CommitTransactionCommand()`——于是 §2.2 那个 `if (replorigin)` 在订阅端被触发,origin 进度与本事务的数据**在同一个本地提交里原子落地**。apply 中途崩溃:事务回滚、进度没推,重连后从旧进度重放,整个事务重来一遍——不丢(进度没超前),不脏(半个事务不可能存在)。

提交之后 `store_flush_position` 把 (远端 LSN, 本地 `XactLastCommitEnd`) 记进 `lsn_mapping`。反馈时换算(`src/backend/replication/logical/worker.c:3529-3547`):

```c
// src/backend/replication/logical/worker.c:3529-3547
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

`pos->local_end <= local_flush` 这一行把「确认」定义死了:**远端 LSN 只有在对应本地提交已经落盘之后,才配进 flush 坐标**。换算完由 `send_feedback` 装进 `r` 消息发出(`worker.c:3937-3942`)。至此反馈闭环成立:订阅端的持久化状态 → 换算成远端 LSN → 发布端据此推进槽、放行 WAL 回收——链上没有任何一环的「确认」是凭空的。

---

## 6. 一致性:六道闸,每道都是既有机械的用法

先把总表立起来,再逐道说机制与失效面:

| 闸 | 不变式 | 靠什么机械 | 断了会怎样 |
| --- | --- | --- | --- |
| 1 顺序 | 订阅端提交序 = 发布端提交序 | WAL 单循环 + 重组器出口 + 单 worker 串行 | 乱序覆盖;唯一键撞出重启循环 |
| 2 原子 | 一远端事务 = 一本地事务 | 懒开事务 + 提交边界 + 失败回滚 | 半个事务落地,约束与一致性双破 |
| 3 进度 | 进度与数据同生共死,坐标单调 | origin advance 挂在本地提交临界区;confirmed_flush 不许倒退;失败不推进 | 提前推进 = 丢事务;坐标倒退 = 重放风暴 |
| 4 解码可见性 | 只吐已提交事务;目录访问用历史快照 | snapbuild 状态机 + HistoricSnapshot + 槽的 catalog_xmin | 目录行被清,解码崩溃或读错 |
| 5 约束 | 订阅端过全套执行器检查;FK/触发器豁免以单写为前提 | ExecConstraints + 索引唯一检查 + replica 角色 | 双写撞唯一键 = ERROR 循环,复制中断 |
| 6 初值 | 初始副本与增量无缝衔接 | tablesync 的快照合同 + 每表持久槽 | copy 起点与 catchup 错位 = 丢或重 |

**闸 1(顺序)**。发布端的顺序在 §3.3 钉死:出口序 = 提交序。订阅端 leader apply worker 单循环按到达序逐事务提交,顺序就保住了;PG 16+ 的并行 apply 只并行**执行**,事务的提交仍由 leader 按序把关,流式事务的锁面与死锁风险是另一条线([并行 Apply：lock_stream 死锁防护](../../L14-replication-logical/postgresql-apply-parallel-lock-stream/index.html))。顺序破坏不是静默的:UPDATE 撞上一个「本不该存在」的行,唯一键冲突直接 ERROR 进重启循环(冲突篇 §2.3)——**顺序错误的代价是可见的事故,不是悄悄错掉的数据**,这本身就是设计的一部分。

**闸 2(原子)**。远端事务在订阅端对应恰好一个本地事务:懒开(§5.2),COMMIT 消息一到就提交(§5.4),中途任何失败整事务回滚、worker 退出重启(`start_apply` 的 catch,`worker.c:4550-4575`)。回滚的本地事务不推进任何坐标,重连后原样重放。「远端事务」的完整性由发布端保证(重组器只放行完整事务,§3.3),「本地事务」的完整性由本地提交保证,两者对齐就是原子。

**闸 3(进度)**。三个坐标构成一条链:订阅端 origin 的 `remote_lsn`(内存单调推进,`origin.c:1250-1251`,checkpoint 时落盘 `origin.c:596`)→ 发布端槽的 `confirmed_flush`(反馈驱动,§4)→ 槽的 `restart_lsn`(解码起点)。单调性各有守门员:advance 只进不退(`origin.c:1248-1251` 的两个 `if`),confirmed_flush 硬顶倒退(§4),失败时**主动放弃推进**——`start_apply` catch 里的 `replorigin_reset`(冲突篇 §2.3)防止「失败的事务被记成已应用」。三个坐标合起来的性质:**进度只可能落后于事实,不可能超前**。落后 = 重放(幂等由闸 2 兜住),超前 = 丢数据——整个设计的全部注意力都在杜绝后者。

**闸 4(解码可见性)**。§3.2 的 snapbuild 管住「吐什么」:只有已提交事务被放行,目录访问用历史快照。剩下的洞是「目录行的存留」:解码可能要读很久之前的目录版本,vacuum 若把行清了,快照就是空中楼阁。兜底是槽的 `catalog_xmin` 顶住 vacuum 下界(§4),且其推进先落盘再改内存。失败面:catalog_xmin 长期不推进(槽闲置、解码卡死)→ 目录膨胀;强删槽 → 解码立即崩。

**闸 5(约束)**。订阅端的唯一键、非空、CHECK 是执行器路径上的硬检查(§5.2),不因「数据来自复制」而豁免;豁免的只有 FK 与普通触发器(§5.3),前提是发布端已验过同样内容且写入权单一。单写被破坏(双写、订阅端本地 DML)时,撞上的第一堵墙就是唯一键——ERROR、中断、重启循环,人工出口是 SKIP(冲突篇 §4.2)。**约束冲突是这条链暴露「前提被破坏」的报警器,不是要消音的噪音**。

**闸 6(初值)**。稳态链(闸 1-5)成立的前提是订阅端有了一份正确的初值。初始同步的合同:CREATE SUBSCRIPTION 时主槽走到 CONSISTENT 点(§3.2 注释最后一句),每张表的 tablesync worker 用**从主槽导出的快照** COPY 数据,再用每表自己的持久槽接增量、追到主槽位置后并入。快照与增量的衔接由握手状态机保证,DDL 在 copy 前/中/后三个窗口的相遇后果在[表同步：DDL 在哪一步执行](./postgresql-tablesync-ddl-timing/index.html)拆过——初值阶段的失效面比稳态大,因为 copy 期间的本地 DDL、约束冲突都会打断合同。

链的边界也要说清:序列(sequence)的变更不在 WAL 逻辑输出里、DDL 不在协议里(上游现状与出路见表同步篇 §1),大对象与逻辑复制槽自身的同步各有缺口。**这些是链没铺到的路段,不是闸的松动**——闸门守的是「链上每一段的一致性」,链外的对象要用链外的办法。

---

## 7. 子系统清单:这条链借了全库哪些机械

开头说「主干全套出场」,逐个对账:

| 机械 | 逻辑复制借它做什么 | 接缝落点 |
| --- | --- | --- |
| 执行器(L10) | 订阅端的写入路径就是普通执行器 | `execReplication.c:638` |
| 堆(L04) | 两端存取的都是堆元组,apply 不过页镜像 | `heapam.c:2250` |
| 索引(L06/L07) | 订阅端照常维护;唯一索引兼任冲突裁判 | `execReplication.c:680` |
| WAL(L09) | 唯一事实源;发送进度被落盘进度背书 | `heapam.c:2250`、`walsender.c:1060` |
| MVCC/事务(L05) | 解码可见性是它的历史版;两端的事务边界就是复制的事务边界 | `snapbuild.c:98-113`、`xact.c:1440-1457` |
| 锁(L05) | 订阅端行锁/表锁与本地负载照常互堵,apply 不是旁路 | `execReplication.c:242-256` |
| 系统目录(L08) | 发布过滤、关系映射、台账判定、失效广播全走目录 | `pgoutput.c:1508`、`worker.c:2428` |
| 内存管理(L16) | 重组器的预算与溢盘 | `reorderbuffer.c:4047` |
| 进程家族(L01/L02) | walsender、launcher、apply/tablesync worker 全是 postmaster 拉起的后代 | `launcher.c:1132` |
| 崩溃恢复(L09) | origin 进度挂在提交临界区,重启即恢复,无需复制专属恢复机制 | `xact.c:1456`、`origin.c:596` |
| 槽(L13) | 物理复制同款的保留坐标,逻辑化成 restart_lsn/confirmed_flush/catalog_xmin 三个 | `xlog.c:8001`、`logical.c:1929-1946` |

值得注意的反面:这十一行里,只有「解码的历史快照」「行级 origin」「六道闸的组合方式」是逻辑复制**新增**的;其余全部是既有机械被放到复制语境下重新使用。读懂这张表,读源码时就知道每个模块该带着什么问题进去。

---

## 8. 核心机制总结

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| 发布端为复制额外记了什么日志 | 什么都不记,逻辑解码读 WAL 本身;只加一个行级 origin 标志 | `heapam.c:2244-2245` |
| 复制进度在哪一刻固化 | 本地提交的临界区里,与 commit 记录同一原子窗口 | `xact.c:1454-1457` |
| walsender 怎么保证不发出未持久的内容 | 读页回调在 WAL 落盘前等待 | `walsender.c:1047-1060` |
| 解码怎么判目录的历史可见性 | snapbuild 从 xl_running_xacts 重建四态,历史快照替换 catalog 快照 | `snapbuild.c:98-113`、`reorderbuffer.c:2232` |
| 提交顺序从哪来 | WAL 单循环 + 重组器在 commit 记录处放行 | `decode.c:242`、`reorderbuffer.c:2887-2903` |
| 大事务超内存预算怎么办 | 整事务流式(PG 14+)或落盘溢出,不拆半个事务 | `reorderbuffer.c:4047-4068` |
| UPDATE/DELETE 靠什么拼旧行 | replica identity;拼不出则该变更发布不出去 | `pgoutput.c:1530-1534` |
| 订阅端崩溃后从哪续播 | origin 的 remote_lsn,即上次成功 apply 的远端终点 | `worker.c:4616` |
| apply 半途崩溃会脏吗 | 不会:懒事务 + 整事务提交,回滚不推进任何坐标 | `worker.c:500-513`、`2289-2315` |
| 「确认」在订阅端的定义 | 对应本地提交已落盘的远端 LSN 才进 flush 坐标 | `worker.c:3542-3544` |
| confirmed_flush 为什么不许倒退 | 倒退 = 重发已复制数据;旧坐标顶回去只多不少 | `logical.c:1945-1946` |
| 不反馈的物理后果 | WAL 不回收 + catalog_xmin 顶住 vacuum,先涨盘再失效槽 | `xlog.c:8001`、`procarray.c:1790` |
| FK/触发器豁免的前提 | 发布端已验过同样约束且写入权单一(单写) | `worker.c:4702` |

---

## 9. 结尾:带走的产物与延伸阅读

带走三样:**一张七站地图**(§1,排障时先定位是哪一站),**六道闸的口诀**——顺序看出口(重组器)、原子看边界(事务)、进度看提交(临界区)、可见性看快照(snapbuild)、约束看执行器、初值看快照合同(tablesync),**一句立场**——逻辑复制的一致性不是一套新机械,是既有机械在复制语境下的组合,而组合的锚点只有一个:进度与数据绑定在同一个提交里。

顺着读按链路走:解码内部往深去是[逻辑复制：从 WAL 到 apply 端到端](../../L14-replication-logical/postgresql-logical-replication-end-to-end/index.html)与[SnapBuild：目录快照子系统](../../L14-replication-logical/postgresql-snapbuild-deep-dive/index.html)、[ReorderBuffer：事务重组引擎](../../L14-replication-logical/postgresql-reorder-buffer-code-analysis/index.html);LSN 坐标的每一步推进见[逻辑复制：LSN 推进全景](../../L14-replication-logical/postgresql-logical-replication-lsn-flow/index.html);订阅端执行差量与进程模型见[Apply Worker：与客户端执行差在哪](../../L14-replication-logical/postgresql-apply-vs-client-dml/index.html)、[Apply Worker：进程模型三坐标](../../L14-replication-logical/postgresql-subscriber-process-model/index.html);初值与稳态的两个失效面见[表同步：DDL 在哪一步执行](./postgresql-tablesync-ddl-timing/index.html)与[apply 冲突：七类遭遇与三层处置](./postgresql-apply-conflict-handling/index.html)。跨系列的支撑:行锁与等待图在[行锁：4 种锁模式与 MultiXact](../../L05-access-transam/postgresql-row-lock-deep-dive/index.html),WAL 的写入与恢复在[WAL 与恢复](../../L09-xlog/learning-path/09-wal-and-recovery.md),目录缓存与失效广播在[系统目录：一切皆表与两套缓存](../../L08-catalog/learning-path/17-catalog-caches.md)。理解了这条链,再回头看主线章[订阅端 apply 与 DDL 同步：远端事务怎么在本地重放](./learning-path/23-subscription-apply-and-ddl-sync.md)的执行细节,每一节都能对上七站地图里的位置。
