---
description: "一条 UPDATE 从发布端到订阅端,要跨过执行器、堆、索引、WAL、快照、目录、锁、进程十来套既有机械。按 REL_18_7 把这条链拆成七个站,把一致性拆成六道闸:顺序、原子、进度原子固化、解码可见性、约束、初值——每道闸都是既有机械在复制语境下的用法,不是新发明。"
tldr: "逻辑复制自己几乎没有存储机械:发布端借 WAL,订阅端借执行器。一条 UPDATE 走七站,一致性靠六道闸;全部闸门的根是同一个设计——复制进度与数据提交绑定在同一个临界区里。"
difficulty: 3
---

# 逻辑复制：一条 UPDATE 的全库之旅

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,以一条 UPDATE 的完整旅程为线索,按 REL_18_7 拆逻辑复制对执行器、WAL、MVCC、目录、锁、进程的复用,与六道一致性闸门的源码落点 | 2026-12-16 |
| growdu | 2026-12-23 复查重写至深稿基准:改成「跟一行走」逐站贴源码的形状,补 log_heap_update、DecodeUpdate、apply_handle_update、StartLogicalReplication 等 11 处新锚,加 4 张图与站点时刻表,清掉超长段落与模板件 | 2026-12-23 |

> 发布端一句 `UPDATE accounts SET balance = balance - 100 WHERE id = 42`,订阅端毫秒后看到同一行变了。直觉说「复制就是转发」,但把这条链上动过的机械数一遍,比直觉多得多:执行器、堆、索引、WAL、事务、快照、目录、锁、进程、内存——数据库主干几乎全套出场。本文顺着这条 UPDATE 走完全程,回答两个问题:**逻辑复制到底把哪些机制串了起来,每一段的一致性靠什么保证**。前置:
>
> - [逻辑复制：为什么需要，怎么工作](../../L14-replication-logical/learning-path/13-logical-replication.md)——解码、重组、apply 的机制概览在那篇,本文不重复介绍,只讲机械之间的接缝
> - [订阅端 apply 与 DDL 同步：远端事务怎么在本地重放](./learning-path/23-subscription-apply-and-ddl-sync.md)——apply worker 的进程模型与执行细节在那篇,本文引用不展开
> - [逻辑复制：LSN 推进全景](../../L14-replication-logical/postgresql-logical-replication-lsn-flow/index.html)——LSN 的每一步推进在那篇拆过,本文只取与一致性直接相关的几个坐标

一条 UPDATE 在发布端提交之后,到订阅端可见,中间隔了哪些站?这条链上没有「逻辑复制引擎」这个东西:发布端不记第二种日志,订阅端也不绕开普通写入路径。全程借的是执行器、堆、索引、WAL、快照、目录、锁、进程这些既有机械,新增的只有重组器、一套协议消息和一个进度坐标。本文按 REL_18_7 把它拆成七个站,逐站贴源码,每站回答同一件事:这一刻谁在动、什么被写下来。

七个站的分布:1-5 在发布端,其中 3-5 全在 walsender 一个进程里;6-7 在订阅端 apply worker 一个进程里。两端只隔着一条 TCP 连接上的协议字节流,除字节流外没有任何共享状态——所以每一站的正确性都得由那一站自己的机械给出,这是全文的观察位置。

```mermaid
flowchart LR
    S1["站 1 写<br/>发布端执行器<br/>heap_update 改堆写 WAL"] --> S2["站 2 提交<br/>commit 记录与 origin 进度<br/>同一临界区"]
    S2 --> S3["站 3 读<br/>walsender 单循环<br/>没落盘就等"]
    S3 --> S4["站 4 判可见<br/>snapbuild 补历史快照"]
    S4 --> S5["站 5 拼与滤<br/>reorder buffer 重组<br/>pgoutput 过滤编码"]
    S5 --> S6["站 6 写回<br/>apply worker<br/>借执行器写本地表"]
    S6 --> S7["站 7 固化与确认<br/>本地提交推进进度<br/>反馈换算远端 LSN"]
    S7 -.->|"反馈 r 消息"| S3
```

---

[逐步回放这条 UPDATE](/labs/logical-replication/#update)，停在订阅端已经写入、尚未提交的那一步。另一个会话现在能读到新金额吗？读到第六站再核对。

## 1. 站 1 · 写:一行 UPDATE 变成两条元组与一条 WAL 记录

### 1.1 旧键先于临界区备好

站 1 没有复制专属代码。`heap_update`(`src/backend/access/heap/heapam.c:heap_update`)在堆里留下旧元组(标 xmax)与新元组,索引照常维护;复制唯一的介入点,是这条 UPDATE 终究要写的那条 WAL 记录——它就是逻辑解码的全部输入。

有一个细节要单独看:replica identity 要的旧行键,不是拼 WAL 时才取的。`heap_update` 在进入临界区之前就调 `ExtractReplicaIdentity`,注释把原因说得很直白——临界区里 PANIC 一次内存分配失败是不能接受的:

```c
/* src/backend/access/heap/heapam.c:4161-4171 */
	/*
	 * Compute replica identity tuple before entering the critical section so
	 * we don't PANIC upon a memory allocation failure.
	 * ExtractReplicaIdentity() will return NULL if nothing needs to be
	 * logged.  Pass old key required as true only if the replica identity key
	 * columns are modified or it has external data.
	 */
	old_key_tuple = ExtractReplicaIdentity(relation, &oldtup,
										   bms_overlap(modified_attrs, id_attrs) ||
										   id_has_external,
										   &old_key_copied);
```

`ExtractReplicaIdentity`(`src/backend/access/heap/heapam.c:ExtractReplicaIdentity`)按表的 replident 分三路:FULL 返回整个旧元组(带 toast 的先拍平),NOTHING 返回 NULL,默认只挑键列、且键没变时也返回 NULL。

返回 NULL 的含义是:这条 UPDATE 的 WAL 记录里没有旧行——发布端在这一刻就决定了订阅端能不能找到行。

### 1.2 UPDATE 的 WAL 记录里装了什么

`log_heap_update`(`src/backend/access/heap/heapam.c:log_heap_update`)先决定记录类型:新元组与旧元组同页且是 heap-only,记 `XLOG_HEAP_HOT_UPDATE`,否则记 `XLOG_HEAP_UPDATE`。HOT 更新照样进逻辑复制——解码端两种类型按同一布局拆(站 5)。

```c
/* src/backend/access/heap/heapam.c:9133-9145 */
	bool		need_tuple_data = RelationIsLogicallyLogged(reln);
	bool		init;
	int			bufflags;

	/* Caller should not call me on a non-WAL-logged relation */
	Assert(RelationNeedsWAL(reln));

	XLogBeginInsert();

	if (HeapTupleIsHeapOnly(newtup))
		info = XLOG_HEAP_HOT_UPDATE;
	else
		info = XLOG_HEAP_UPDATE;
```

`need_tuple_data` 由 `RelationIsLogicallyLogged` 决定,wal_level=logical 时为真。此时前缀/后缀压缩被关掉,注释原话是:逻辑解码需要能从 WAL 记录里读到完整新元组(`heapam.c:log_heap_update`)。这是一笔只在复制语境下出现的开销——崩溃恢复用页镜像就够,逻辑复制要的是行。

标志位一页看完(`src/backend/access/heap/heapam.c:log_heap_update`):新元组必然带上(`XLH_UPDATE_CONTAINS_NEW_TUPLE`);旧的部分按 replident 二选一,FULL 记整个旧元组,其余记旧键。

键没变的普通 UPDATE 两边都可以不带;位的定义在 `src/include/access/heapam_xlog.h:XLH_UPDATE_CONTAINS_OLD_TUPLE`。

### 1.3 行级 origin:每条记录自带身份

插入路径的出口有两行值得单独记(`src/backend/access/heap/heapam.c:heap_insert`),UPDATE 的记录在 `src/backend/access/heap/heapam.c:log_heap_update` 有同款:

```c
// src/backend/access/heap/heapam.c:2244-2253
		/* filtering by origin on a row level is much more efficient */
		XLogSetRecordFlags(XLOG_INCLUDE_ORIGIN);

		if (vmbuffer_modified)
			XLogRegisterBuffer(HEAP_INSERT_BLKREF_VM, vmbuffer, 0);

		recptr = XLogInsert(RM_HEAP_ID, info);

		PageSetLSN(page, recptr);
```

`XLOG_INCLUDE_ORIGIN` 让每条记录带上写入者的 origin。apply worker 在订阅端写 WAL 时设了自己的 origin,于是订阅端产生的 WAL 也带着身份。

当订阅端同时是另一条复制链的发布端(级联、双向),解码端就能逐行认出「这条变更是我 apply 出去的」。注释原话 "filtering by origin on a row level is much more efficient"——origin 过滤因此能下推到每一行,双向复制能成立,根子在这个标志位。

### 1.4 取舍:为什么没有第二种日志

老一代复制方案(SLONY 时代)走触发器:每张表装触发器,变更写进中间表,再由独立进程搬走。它不依赖 WAL,但要为复制维护第二本账——中间表要占空间、要清理,触发器拖慢每条 DML,崩溃后两本账对不对得上成了新问题。

PG 复用了 WAL:它本来就为崩溃恢复而生,承诺「写过的必然可重放」,逻辑解码直接继承这份承诺,复制的持久性保证不用重新发明。代价是解码必须处理 WAL 的物理形态(站 4 的可见性问题)——这笔账记在解码侧,而不是记在每条 DML 上。

---

## 2. 站 2 · 提交:commit 记录与进度同一个临界区

站 2 是全篇最重要的一段代码。事务提交写 commit 记录时,如果本会话设置过 replication origin(apply worker 就是这样),复制的进度推进被安排在同一个临界区里(`src/backend/access/transam/xact.c:RecordTransactionCommit`):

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

两个动作挨着发生:commit 记录进 WAL;`replorigin_session_advance` 把这个 origin 的进度推到本事务的终点。同一个 `START_CRIT_SECTION()` 里,崩溃恢复时二者要么都在、要么都不在。订阅端 apply worker 的本地提交走的就是这段代码(站 7)。

advance 的本体只有两个 if(`src/backend/replication/logical/origin.c:replorigin_session_advance`):

```c
/* src/backend/replication/logical/origin.c:1241-1253 */
void
replorigin_session_advance(XLogRecPtr remote_commit, XLogRecPtr local_commit)
{
	Assert(session_replication_state != NULL);
	Assert(session_replication_state->roident != InvalidRepOriginId);

	LWLockAcquire(&session_replication_state->lock, LW_EXCLUSIVE);
	if (session_replication_state->local_lsn < local_commit)
		session_replication_state->local_lsn = local_commit;
	if (session_replication_state->remote_lsn < remote_commit)
		session_replication_state->remote_lsn = remote_commit;
	LWLockRelease(&session_replication_state->lock);
}
```

`remote_lsn` 与 `local_lsn` 都只进不退:内存里的进度由 checkpoint 落盘(`src/backend/replication/logical/origin.c:CheckPointReplicationOrigin`),重启后从文件恢复。订阅端崩溃恢复的全部机制就是「从进度重放」,没有第二种恢复路径,也不需要——站 7 会看到进度为什么不丢。

六道闸共同的根就在站 2:复制进度与数据提交绑定在同一个临界区里。后面每一道闸回头看,守的都是这一个性质。

---

## 3. 站 3 · 读:walsender 的单循环与续播点

apply worker 启动的第一件事是挂 origin、取进度(`src/backend/replication/logical/worker.c:run_apply_worker`):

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

`origin_startpos` 就是上次成功 apply 到的远端 LSN,worker 拿着它向发布端发 `START REPLICATION`。

发布端这一侧,`StartLogicalReplication` 创建解码上下文,从槽里记录的位置接着读:起点是 `restart_lsn`,`sentPtr` 先钉在 `confirmed_flush`(`src/backend/replication/walsender.c:StartLogicalReplication`)——订阅端的进度坐标与发布端的解码起点在这里接上头。

```c
/* src/backend/replication/walsender.c:1524-1532 */
	/* Start reading WAL from the oldest required WAL. */
	XLogBeginRead(logical_decoding_ctx->reader,
				  MyReplicationSlot->data.restart_lsn);

	/*
	 * Report the location after which we'll send out further commits as the
	 * current sentPtr.
	 */
	sentPtr = MyReplicationSlot->data.confirmed_flush;
```

进入发送循环后,逻辑发送每一步是:读一条记录、交给解码器、推进 sentPtr(`src/backend/replication/walsender.c:XLogSendLogical`):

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

单循环意味着读的顺序就是 WAL 的物理顺序,这条顺序性是后面一切排序的地基。读不到时呢?读页回调里挂着 `WalSndWaitForWal`(`src/backend/replication/walsender.c:logical_read_xlog_page`):要读的记录还没落盘,就等 WAL flush 再读。

walsender 不会发出一段「数据库自己还没保证持久」的内容,发送进度天然被落盘进度约束。这里借的是 L09 的机械:WAL buffer 与 flush 进度,不是复制新造的。

---

## 4. 站 4 · 判可见:从 WAL 里补出历史快照

解码器是旁路读者:没有 ProcArray、没有锁,拿不到普通 MVCC 的任何运行时信息,却要判「这条变更的目录当时长什么样」。

PG 的答法是从 WAL 里考古:日志里唯一能看见「当时谁在跑」的记录是 standby 的 `xl_running_xacts`,snapbuild 靠它补出历史快照(`src/backend/replication/logical/snapbuild.c`):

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

四态的推进由 `SnapBuildFindSnapshot` 实现。最直接的一条路:running xacts 记录里没有任何运行中事务,直接跳进 CONSISTENT,并把解码起点钉在这一条之后(`src/backend/replication/logical/snapbuild.c:SnapBuildFindSnapshot`):

```c
/* src/backend/replication/logical/snapbuild.c:1334-1358 */
	if (running->oldestRunningXid == running->nextXid)
	{
		if (builder->start_decoding_at == InvalidXLogRecPtr ||
			builder->start_decoding_at <= lsn)
			/* can decode everything after this */
			builder->start_decoding_at = lsn + 1;

		/* As no transactions were running xmin/xmax can be trivially set. */
		builder->xmin = running->nextXid;	/* < are finished */
		builder->xmax = running->nextXid;	/* >= are running */

		/* so we can safely use the faster comparisons */
		Assert(TransactionIdIsNormal(builder->xmin));
		Assert(TransactionIdIsNormal(builder->xmax));

		builder->state = SNAPBUILD_CONSISTENT;
		builder->next_phase_at = InvalidTransactionId;

		ereport(LOG,
				(errmsg("logical decoding found consistent point at %X/%X",
						LSN_FORMAT_ARGS(lsn)),
				 errdetail("There are no running transactions.")));

		return false;
	}
```

```mermaid
flowchart TB
    A["SNAPBUILD_START<br/>还没见过 running xacts"] -->|"xl_running_xacts<br/>无运行中事务"| D["SNAPBUILD_CONSISTENT<br/>此后提交的事务全部放行"]
    A -->|"有运行中事务<br/>且高于 xmin horizon"| B["SNAPBUILD_BUILDING_SNAPSHOT<br/>增量补目录快照"]
    B -->|"记录里的最老事务已结束<br/>新开的事务可完整解码"| C["SNAPBUILD_FULL_SNAPSHOT<br/>等更早的事务收尾"]
    C -->|"老事务全部提交或中止"| D
```

状态机管的是「吐什么」,还有两件配套的事。其一,解码期访问系统目录(查 pg_class、pg_attribute 的历史版本)用 `SetupHistoricSnapshot` 换上历史快照(`reorderbuffer.c:ReorderBufferProcessTXN`)。

其二,DDL 事务攒下的失效消息跟着事务一起放行、在本地执行(`src/backend/replication/logical/reorderbuffer.c:ReorderBufferProcessTXN`)——解码进程里的目录缓存也按提交序失效,不会抢跑到事务前面。

快照管目录,提交管数据:用户数据的可见性不走快照,靠重组器把变更扣到 commit 记录才放行(站 5)。注释的最后一句是初始同步的锚:CONSISTENT 点可以导出一个能读普通数据的快照——表同步的 copy 就站在这个点上。

---

## 5. 站 5 · 拼与滤:按事务重组,按 publication 过滤

WAL 的到达顺序不等于提交顺序——长事务的变更先写、提交记录后写。reorder buffer 按 xid 把变更扣住,等 commit 记录才放行。

`DecodeCommit` 在 commit 记录处调 `ReorderBufferCommit`(`src/backend/replication/logical/decode.c:xact_decode`、`decode.c:DecodeCommit`),放行顺序就是 commit 记录的 LSN 序,即提交序。

放行之前先拆记录。一条 UPDATE 的 WAL 记录在 `DecodeUpdate` 里拆成两半:新元组在块数据里,旧元组(如果有)在记录主数据里,各 decode 一次(`src/backend/replication/logical/decode.c:DecodeUpdate`):

```c
/* src/backend/replication/logical/decode.c:984-1013 */
	if (xlrec->flags & XLH_UPDATE_CONTAINS_NEW_TUPLE)
	{
		Size		datalen;
		Size		tuplelen;

		data = XLogRecGetBlockData(r, 0, &datalen);

		tuplelen = datalen - SizeOfHeapHeader;

		change->data.tp.newtuple =
			ReorderBufferAllocTupleBuf(ctx->reorder, tuplelen);

		DecodeXLogTuple(data, datalen, change->data.tp.newtuple);
	}

	if (xlrec->flags & XLH_UPDATE_CONTAINS_OLD)
	{
		Size		datalen;
		Size		tuplelen;

		/* caution, remaining data in record is not aligned */
		data = XLogRecGetData(r) + SizeOfHeapUpdate;
		datalen = XLogRecGetDataLen(r) - SizeOfHeapUpdate;
		tuplelen = datalen - SizeOfHeapHeader;

		change->data.tp.oldtuple =
			ReorderBufferAllocTupleBuf(ctx->reorder, tuplelen);

		DecodeXLogTuple(data, datalen, change->data.tp.oldtuple);
	}
```

拆出的 change 进重组器攒着,攒够一个事务、内存超过 `logical_decoding_work_mem` 就流式或溢盘(`src/backend/replication/logical/reorderbuffer.c:ReorderBufferCheckMemoryLimit`):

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

注意被逐出的是整个事务(挑最大的),不是最旧的几条变更——半事务溢出会破坏「事务完整送达」。

溢盘的文件增长方程与流式的订阅端兜底,[逻辑解码：spill 文件的增长方程](../../L14-replication-logical/postgresql-logical-replication-spill-deep-dive/index.html)拆过。

重组器的入口与回放路径,[ReorderBuffer：事务重组引擎](../../L14-replication-logical/postgresql-reorder-buffer-code-analysis/index.html)拆过。

重组放行后,变更先过输出插件的 publication 过滤(`src/backend/replication/pgoutput/pgoutput.c:pgoutput_change`):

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

DELETE 分支的 `oldtuple` 检查是发布端对订阅端的承诺:订阅端找行全靠旧行的键值,没有 replica identity 的表连旧行都拼不出,这条 DELETE 就发不出去。UPDATE 的旧行是可选项,拼不出也照发——订阅端退而拿新元组去搜,后果在站 6 展开。

过滤本身(publish 一张表、WHERE 行过滤、列清单)查的全是系统目录,目录变更靠失效消息刷新条目;RELATION 消息的按需补发在 `maybe_send_schema`(`src/backend/replication/pgoutput/pgoutput.c:maybe_send_schema`)。

协议编码在 `logicalrep_write_update`(`src/backend/replication/logical/proto.c:logicalrep_write_update`):旧元组存在时按 replident 选字节,FULL 发 `'O'`(整行),其余发 `'K'`(旧键),新元组固定发 `'N'`。订阅端拿这三个字节知道要不要、用什么去搜本地行。

过滤还有一层会改写动作:行过滤对旧/新元组分别判定,UPDATE 可能被变形成 INSERT 或 DELETE(`src/backend/replication/pgoutput/pgoutput.c:pgoutput_change` 的注释)。

另外空事务不产生 BEGIN/COMMIT 对——BEGIN 推迟到确认要发变更之后(`pgoutput.c:pgoutput_change`),这与订阅端的懒事务(站 6)是一对。

---

## 6. 站 6 · 写回:apply worker 把变更交给执行器

订阅端不把协议字节解释成页,而是重新走一遍普通写入。DML 消息的入口同一副骨架:开本地事务(懒)、按名开表、查台账。INSERT 的入口(`src/backend/replication/logical/worker.c:apply_handle_insert`):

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

`begin_replication_step`(`worker.c`)是懒事务:第一条变更才 `StartTransactionCommand` 并挂全局快照,空事务连本地事务都不开。

`logicalrep_rel_open` 按 Oid 开本地表拿 `RowExclusiveLock`,顺带探测本地 DDL 是否动过映射(失效重建的分叉逻辑见[apply 冲突](./postgresql-apply-conflict-handling/index.html) §6)。

`should_apply_changes_for_rel` 查的是 `pg_subscription_rel` 台账——初始同步没就绪的表,增量先扣着。

UPDATE 消息的入口多一步资格检查(`src/backend/replication/logical/worker.c:apply_handle_update`):

```c
/* src/backend/replication/logical/worker.c:2582-2602 */
	begin_replication_step();

	relid = logicalrep_read_update(s, &has_oldtup, &oldtup,
								   &newtup);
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

	/* Set relation for error callback */
	apply_error_callback_arg.rel = rel;

	/* Check if we can do the update. */
	check_relation_updatable(rel);
```

`check_relation_updatable`(`worker.c`)看本地表的 replident 还撑不撑得住 UPDATE——发布端拼出旧行只是前提,订阅端自己没配好 replica identity,这条 UPDATE 到了也执行不了,直接报错。

执行前先拼搜索元组:有旧行就用旧行,没有就用新行;分区表先做 tuple routing(`src/backend/replication/logical/worker.c:apply_handle_update`):

```c
/* src/backend/replication/logical/worker.c:2650-2662 */
	/* Build the search tuple. */
	oldctx = MemoryContextSwitchTo(GetPerTupleMemoryContext(estate));
	slot_store_data(remoteslot, rel,
					has_oldtup ? &oldtup : &newtup);
	MemoryContextSwitchTo(oldctx);

	/* For a partitioned table, apply update to correct partition. */
	if (rel->localrel->rd_rel->relkind == RELKIND_PARTITIONED_TABLE)
		apply_handle_tuple_routing(edata,
								   remoteslot, &newtup, CMD_UPDATE);
	else
		apply_handle_update_internal(edata, edata->targetRelInfo,
									 remoteslot, &newtup);
```

这一步把协议元组换成搜索条件,列映射由 relmap 完成。找行在 `FindReplTupleInLocalRel`(`src/backend/replication/logical/worker.c:FindReplTupleInLocalRel`):有 identity 索引走索引扫描,REPLICA IDENTITY FULL 且没有可用索引时退化为顺扫。

两种走法都以 `LockTupleExclusive` 锁住候选行——apply 与本地负载在行锁上照常互堵,apply 不是旁路(行锁语义见[行锁：4 种锁模式与 MultiXact](../../L05-access-transam/postgresql-row-lock-deep-dive/index.html))。

找到了,先把本地行的事务信息取出来对一下 origin,不同来源只记一条 LOG(分型见[apply 冲突：七类遭遇与三层处置](./postgresql-apply-conflict-handling/index.html) §3);然后把新元组合进槽,交给执行器(`execReplication.c:ExecSimpleRelationUpdate`):

```c
/* src/backend/executor/execReplication.c:760-782 */
		/* Compute stored generated columns */
		if (rel->rd_att->constr &&
			rel->rd_att->constr->has_generated_stored)
			ExecComputeStoredGenerated(resultRelInfo, estate, slot,
									   CMD_UPDATE);

		/* Check the constraints of the tuple */
		if (rel->rd_att->constr)
			ExecConstraints(resultRelInfo, slot, estate);
		if (rel->rd_rel->relispartition)
			ExecPartitionCheck(resultRelInfo, slot, estate, true);

		simple_table_tuple_update(rel, tid, slot, estate->es_snapshot,
								  &update_indexes);

		conflictindexes = resultRelInfo->ri_onConflictArbiterIndexes;

		if (resultRelInfo->ri_NumIndices > 0 && (update_indexes != TU_None))
			recheckIndexes = ExecInsertIndexTuples(resultRelInfo,
												   slot, estate, true,
												   conflictindexes ? true : false,
												   &conflict, conflictindexes,
												   (update_indexes == TU_Summarizing));
```

生成列重算、非空/CHECK 约束、分区检查、堆更新、索引维护,一个不缺。索引还有个 UPDATE 特有的分支:`simple_table_tuple_update` 返回 `TU_None`(索引列没变)时索引不重建。这正是「订阅端是普通库」的落实——**约束不是复制出来的,是执行器兜住的**。

INSERT 路径的同款检查在 `ExecSimpleRelationInsert`(`src/backend/executor/execReplication.c:ExecSimpleRelationInsert`):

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

找不到行不是错误。`apply_handle_update_internal` 只记一条 LOG,不抛错、不重试(`src/backend/replication/logical/worker.c:apply_handle_update_internal`):

```c
/* src/backend/replication/logical/worker.c:2748-2761 */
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
```

「订阅端少了一行」在稳态复制里被当成正常事件放行——这与 INSERT 撞唯一键的 ERROR 形成对照,七类分型与处置分层是 conflict 篇的主题,不展开。

apply 与普通客户端 DML 的完整差量(执行环境、replica 闸门、行身份降级)见[Apply Worker：与客户端执行差在哪](../../L14-replication-logical/postgresql-apply-vs-client-dml/index.html)。

角色豁免在这之前就设好了:worker 起来时把会话切到 replica(`worker.c` 设 `session_replication_role`),FK 与普通触发器关闭,只有 `ENABLE REPLICA/ALWAYS` 的照跑。

责任划分是:发布端提交这条变更时同样的约束已验过一遍,订阅端再验 FK 只多付一次成本;唯一键这类结构内约束执行器路径躲不掉,保留。前提是单写——双写时发布端的验证管不到订阅端本地写入,唯一键冲突就是终局(§9 闸 5)。

---

## 7. 站 7 · 固化与确认:进度、反馈与 WAL 回收

远端事务的收尾(`src/backend/replication/logical/worker.c:apply_handle_commit_internal`):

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

顺序是死的:先把 `replorigin_session_origin_lsn` 设成本事务终点,**再** `CommitTransactionCommand()`——于是站 2 的 `if (replorigin)` 在订阅端被触发,origin 进度与本事务的数据在同一个本地提交里原子落地。

apply 中途崩溃:事务回滚、进度没推,重连后从旧进度重放,整个事务重来一遍——不丢(进度没超前),不脏(半个事务不可能存在)。apply 失败时还有一道保险:`start_apply` 的 catch 里 `replorigin_reset` 主动放弃推进(`worker.c`),失败的事务不会被记成已应用。

提交之后 `store_flush_position` 把(远端 LSN, 本地 `XactLastCommitEnd`)记进 `lsn_mapping`。反馈时换算(`src/backend/replication/logical/worker.c:store_flush_position`):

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

`pos->local_end <= local_flush` 把「确认」定义死了:远端 LSN 只有在对应本地提交已经落盘之后,才配进 flush 坐标。换算完由 `send_feedback` 装进 `'r'` 消息(`worker.c`),write/flush/apply 三个坐标一次带齐。

`send_feedback` 自己还有一道单调检查(`src/backend/replication/logical/worker.c:send_feedback`):

```c
/* src/backend/replication/logical/worker.c:3897-3914 */
	/* It's legal to not pass a recvpos */
	if (recvpos < last_recvpos)
		recvpos = last_recvpos;

	get_flush_position(&writepos, &flushpos, &have_pending_txes);

	/*
	 * No outstanding transactions to flush, we can report the latest received
	 * position. This is important for synchronous replication.
	 */
	if (!have_pending_txes)
		flushpos = writepos = recvpos;

	if (writepos < last_writepos)
		writepos = last_writepos;

	if (flushpos < last_flushpos)
		flushpos = last_flushpos;
```

writepos、flushpos 各自不许小于上次发出的值——订阅端在发送侧先挡一道,不让抖动产生倒退坐标。没有待 flush 的事务时,直接上报「收到到哪」(`recvpos`),这对同步复制有意义:收到了但没 apply,也算进度。

发布端收到反馈,按槽类型分流(`src/backend/replication/walsender.c:ProcessStandbyReplyMessage`),逻辑槽走 `LogicalConfirmReceivedLocation`。这个函数有条硬规矩——确认坐标不许倒退(`logical.c:LogicalConfirmReceivedLocation`):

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

注释把场景说死了:订阅端崩溃后重启,可能拿一个旧的、持久化过的 LSN 来确认——放它倒退,发布端会重发已复制的数据;拒绝倒退,最多浪费一点重传。这行 `if` 是「不重」在传输面的检查。

`catalog_xmin` 的推进还有顺序要求:先写盘再改内存(`src/backend/replication/logical/logical.c:LogicalConfirmReceivedLocation`),反了就是「内存以为能清、盘上没记录」,崩溃后目录行被清、解码出错。

反馈的两笔物理后果都记在发布端:槽的 `restart_lsn`(解码起点)不前进,`RemoveOldXlogFiles` 就不能删段,回收下界取所有槽的最小值(`src/backend/access/transam/xlog.c:RemoveOldXlogFiles`),超过 `max_slot_wal_keep_size` 才强制失效槽。

`catalog_xmin` 算进 vacuum 的清理下界(`src/backend/storage/ipc/procarray.c:ComputeXidHorizons`)。订阅端不反馈,发布端先涨盘、再失效槽——这条链的堵塞从来不表现为「网络慢」,先表现为「WAL 目录满」。

三个坐标最后收成一张链,每一环的单调检查都在上文给过落点:

```mermaid
flowchart LR
    O["origin.remote_lsn<br/>订阅端,本地提交临界区推进"] -->|"r 消息反馈"| CF["confirmed_flush<br/>发布端槽,只进不退"]
    CF --> RL["restart_lsn<br/>解码起点与回收下界"]
    RL --> WX["WAL 段回收<br/>取所有槽的最小值"]
    WX -.->|"盘满反压订阅端"| O
```

---

## 8. 全程时序:七个站排成一条时间线

```mermaid
sequenceDiagram
    autonumber
    participant EX as 发布端 backend
    participant WAL as WAL
    participant WS as walsender
    participant DEC as snapbuild+reorder
    participant PG as pgoutput
    participant AW as apply worker
    participant SUB as 订阅端表
    EX->>WAL: heap_update 写 UPDATE 记录<br/>(新元组必带,旧行按 replident)
    EX->>WAL: commit 记录<br/>同临界区推进 origin 进度
    WS->>WAL: XLogReadRecord 逐条读<br/>(没落盘就等 flush)
    WAL-->>WS: 记录按物理序返回
    WS->>DEC: LogicalDecodingProcessRecord
    DEC->>DEC: snapbuild 判目录可见性<br/>reorder buffer 扣到 commit
    Note over DEC: commit 记录到达才按提交序放行
    DEC->>PG: ReorderBufferCommit 逐变更回调
    PG->>WS: UPDATE 消息('O'/'K' 旧行 + 'N' 新行)
    WS->>AW: CopyData 字节流
    AW->>SUB: 按旧行键找行(LockTupleExclusive)
    AW->>SUB: ExecSimpleRelationUpdate 走执行器
    Note over AW: 本地提交:进度与数据同一临界区
    AW->>WS: 反馈 r(write/flush/apply)
    WS->>WS: confirmed_flush 推进<br/>放行 WAL 回收
```

图上有一处值得停一下:变更从读进 walsender 到发出去,中间可能被扣住任意久——重组器只在 commit 记录处放行,大事务还可能先流式或溢盘。所以「毫秒后可见」的真实含义是六步串行:WAL 落盘、读到、放行、apply、本地提交、反馈,任何一步卡住都表现为延迟,而不是丢数据。

---

## 9. 六道闸:每道守什么,断了会怎样

七个站串起来之后,一致性可以收成六道闸。先立总表,再逐道说机制与失效面:

| 闸 | 不变式 | 靠什么机械 | 断了会怎样 |
| --- | --- | --- | --- |
| 1 顺序 | 订阅端提交序 = 发布端提交序 | WAL 单循环 + 重组器出口 + 单 worker 串行 | 乱序覆盖;唯一键撞出重启循环 |
| 2 原子 | 一远端事务 = 一本地事务 | 懒开事务 + 提交边界 + 失败回滚 | 半个事务落地,约束与一致性双破 |
| 3 进度 | 进度与数据同生共死,坐标单调 | origin advance 挂在本地提交临界区;confirmed_flush 不许倒退;失败不推进 | 提前推进 = 丢事务;坐标倒退 = 重放风暴 |
| 4 解码可见性 | 只吐已提交事务;目录访问用历史快照 | snapbuild 状态机 + HistoricSnapshot + 槽的 catalog_xmin | 目录行被清,解码崩溃或读错 |
| 5 约束 | 订阅端过全套执行器检查;FK/触发器豁免以单写为前提 | ExecConstraints + 索引唯一检查 + replica 角色 | 双写撞唯一键 = ERROR 循环,复制中断 |
| 6 初值 | 初始副本与增量无缝衔接 | tablesync 的快照合同 + 每表持久槽 | copy 起点与 catchup 错位 = 丢或重 |

**闸 1(顺序)**。出口序在站 5 钉死:放行序 = commit 记录的 LSN 序。订阅端 leader 单循环按到达序逐事务提交。

PG 16+ 的并行 apply 只并行执行,提交仍由 leader 按序把关,锁面与死锁风险见[并行 Apply：lock_stream 死锁防护](../../L14-replication-logical/postgresql-apply-parallel-lock-stream/index.html)。

乱序不是静默的:UPDATE 撞上「本不该存在」的行,唯一键冲突直接 ERROR 进重启循环。

**闸 2(原子)**。远端事务对应恰好一个本地事务:懒开(站 6),COMMIT 消息一到就提交(站 7),中途任何失败整事务回滚、worker 退出重启(`src/backend/replication/logical/worker.c:start_apply`)。回滚的本地事务不推进任何坐标,重连后原样重放。

远端事务的完整性由重组器保证(只放行完整事务),本地事务的完整性由本地提交保证,两者对齐就是原子。

**闸 3(进度)**。三个坐标:origin 的 `remote_lsn`(内存单调推进,checkpoint 落盘 `origin.c:CheckPointReplicationOrigin`)→ 槽的 `confirmed_flush`(反馈驱动)→ `restart_lsn`(解码起点)。单调性各有检查:advance 只进不退,confirmed_flush 拒绝倒退,失败就放弃推进。

合起来一句:进度只可能落后于事实,不可能超前——落后 = 重放(幂等由闸 2 兜住),超前 = 丢数据,整个设计的注意力都在杜绝后者。

**闸 4(解码可见性)**。站 4 管住「吐什么」:只放行已提交事务,目录访问用历史快照。剩下的洞是目录行的存留——解码可能要读很久之前的目录版本,vacuum 若把行清了,快照就没了根基。兜底是槽的 `catalog_xmin` 顶住 vacuum 下界(§7),且推进先落盘再改内存。失效面:catalog_xmin 长期不推进(槽闲置、解码卡死)→ 目录膨胀;强删槽 → 解码立即崩。

**闸 5(约束)**。订阅端的唯一键、非空、CHECK 是执行器路径上的硬检查(站 6),不因「数据来自复制」而豁免;豁免的只有 FK 与普通触发器,前提是发布端已验过同样内容且写入权单一。单写被破坏(双写、订阅端本地 DML)时,撞上的第一面墙就是唯一键——ERROR、中断、重启循环,人工出口是 SKIP(conflict 篇 §4.2)。

**闸 6(初值)**。稳态成立的前提是订阅端有了一份正确的初值:CREATE SUBSCRIPTION 时主槽走到 CONSISTENT 点(§4 注释最后一句),每张表的 tablesync worker 用主槽导出的快照 COPY 数据,再用每表自己的持久槽接增量。

快照与增量的衔接由握手状态机保证,DDL 在 copy 前/中/后三个窗口的相遇在[表同步：DDL 在哪一步执行](./postgresql-tablesync-ddl-timing/index.html)拆过——初值阶段的失效面比稳态大。

链的边界也要说清:序列的变更不在 WAL 逻辑输出里,DDL 不在协议里(上游现状与出路见表同步篇 §1),大对象与逻辑复制槽自身的同步各有缺口。这些是链没铺到的路段,不是闸的松动——闸守的是链上每一段的一致性,链外的对象要用链外的办法。

---

## 10. 子系统清单:这条链借了全库哪些机械

开头说「主干全套出场」,逐个对账:

| 机械 | 逻辑复制借它做什么 | 接缝落点 |
| --- | --- | --- |
| 执行器(L10) | 订阅端的写入路径就是普通执行器 | `execReplication.c:ExecSimpleRelationInsert` |
| 堆(L04) | 两端存取的都是堆元组,apply 不过页镜像 | `heapam.c:heap_update` |
| 索引(L06/L07) | 订阅端照常维护;唯一索引兼任冲突裁判;TU_None 跳过重建 | `execReplication.c:ExecSimpleRelationUpdate` |
| WAL(L09) | 唯一事实源;发送进度被落盘进度约束 | `heapam.c:heap_insert`、`walsender.c:logical_read_xlog_page` |
| MVCC/事务(L05) | 解码可见性是它的历史版;两端的事务边界就是复制的事务边界 | `snapbuild.c`、`xact.c:RecordTransactionCommit` |
| 锁(L05) | 订阅端行锁/表锁与本地负载照常互堵,apply 不是旁路 | `execReplication.c:RelationFindReplTupleByIndexExt` |
| 系统目录(L08) | 发布过滤、关系映射、台账判定、失效广播全走目录 | `pgoutput.c:pgoutput_change`、`worker.c` |
| 内存管理(L16) | 重组器的预算与溢盘 | `reorderbuffer.c:ReorderBufferCheckMemoryLimit` |
| 进程家族(L01/L02) | walsender、launcher、apply/tablesync worker 全是 postmaster 拉起的后代 | `launcher.c:ApplyLauncherMain` |
| 崩溃恢复(L09) | origin 进度挂在提交临界区,重启即恢复,无需复制专属恢复机制 | `RecordTransactionCommit`、`origin.c:CheckPointReplicationOrigin` |
| 槽(L13) | 物理复制同款的保留坐标,逻辑化成 restart_lsn/confirmed_flush/catalog_xmin 三个 | `xlog.c:KeepLogSeg`、`logical.c:LogicalConfirmReceivedLocation` |

值得注意的反面:这十一行里,只有「解码的历史快照」「行级 origin」「六道闸的组合方式」是逻辑复制新增的;其余全部是既有机械被放进复制语境重新使用。读懂这张表,读源码时就知道每个模块该带着什么问题进去。

---

## 11. 核心机制总结

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| 发布端为复制额外记了什么日志 | 什么都不记,逻辑解码读 WAL 本身;只加一个行级 origin 标志 | `heapam.c:heap_insert`、`heapam.c:log_heap_update` |
| 一条 UPDATE 的 WAL 记录里有什么 | 新元组必带;旧行按 replident 二选一(FULL 整行/其余旧键);logical 下禁前后缀压缩 | `log_heap_update` |
| 复制进度在哪一刻固化 | 本地提交的临界区里,与 commit 记录同一原子窗口 | `xact.c:RecordTransactionCommit` |
| walsender 怎么保证不发出未持久的内容 | 读页回调在 WAL 落盘前等待 | `walsender.c:logical_read_xlog_page` |
| 解码怎么判目录的历史可见性 | snapbuild 从 xl_running_xacts 重建四态,历史快照替换 catalog 快照 | `snapbuild.c`、`reorderbuffer.c:ReorderBufferProcessTXN` |
| 提交顺序从哪来 | WAL 单循环 + 重组器在 commit 记录处放行 | `decode.c:xact_decode`、`reorderbuffer.c:ReorderBufferCommit` |
| 大事务超内存预算怎么办 | 整事务流式(PG 14+)或落盘溢出,不拆半个事务 | `reorderbuffer.c:ReorderBufferCheckMemoryLimit` |
| UPDATE/DELETE 靠什么拼旧行 | replica identity;协议里旧行是 'O' 或 'K',拼不出则发不出去 | `proto.c:logicalrep_write_update`、`pgoutput.c:pgoutput_change` |
| 订阅端崩溃后从哪续播 | origin 的 remote_lsn;发布端从 restart_lsn 起读 | `worker.c`、`walsender.c:StartLogicalReplication` |
| apply 半途崩溃会脏吗 | 不会:懒事务 + 整事务提交,回滚不推进任何坐标 | `worker.c`、`worker.c` |
| 「确认」在订阅端的定义 | 对应本地提交已落盘的远端 LSN 才进 flush 坐标 | `worker.c` |
| confirmed_flush 为什么不许倒退 | 倒退 = 重发已复制数据;旧坐标顶回去只多不少 | `logical.c:LogicalConfirmReceivedLocation` |
| UPDATE 在订阅端找不到行怎么办 | 只记 LOG 跳过,不报错,复制继续 | `worker.c` |
| 不反馈的物理后果 | WAL 不回收 + catalog_xmin 顶住 vacuum,先涨盘再失效槽 | `xlog.c:KeepLogSeg`、`procarray.c:ComputeXidHorizons` |
| FK/触发器豁免的前提 | 发布端已验过同样约束且写入权单一(单写) | `worker.c` |

---

## 12. 站点时刻表

把七个站收成一张时刻表:每站三个坐标——这一刻什么被写下来、谁在动、排障时先看哪里。

| 站 | 被写下来的东西 | 谁在动 | 观察点 |
| --- | --- | --- | --- |
| 1 写 | WAL 里的 UPDATE 记录,LSN 在此诞生 | 发布端 backend | `pg_current_wal_lsn()` |
| 2 提交 | commit 记录;origin 进度同临界区推进 | 发布端事务 | origin 的 checkpoint 文件 |
| 3 读 | 从 restart_lsn 起逐条读,sentPtr 跟进 | walsender | `pg_stat_replication.sent_lsn` |
| 4 判可见 | 历史快照建立,catalog_xmin 定下界 | walsender | 槽的 `catalog_xmin` |
| 5 拼与滤 | commit 处放行;BEGIN/变更/COMMIT 消息 | walsender | `pg_stat_replication` 流量 |
| 6 写回 | 本地行被改;候选行持 LockTupleExclusive | apply worker | `pg_stat_subscription` |
| 7 固化与确认 | 本地提交;flush 坐标换算;回收下界推进 | apply worker + 槽 | `pg_replication_slots.confirmed_flush` |

七个站走完,这条链只剩一句根:复制进度与数据提交绑定在同一个临界区——站 2 那几行代码给全部「确认」供了分量。

理解了七个站,下一篇看主线章[订阅端 apply 与 DDL 同步：远端事务怎么在本地重放](./learning-path/23-subscription-apply-and-ddl-sync.md)就顺下来了:那篇按订阅端的执行细节展开,与本篇的站 6、站 7 一一对得上。

冲突的分型处置见[apply 冲突：七类遭遇与三层处置](./postgresql-apply-conflict-handling/index.html),初值阶段的相遇见[表同步：DDL 在哪一步执行](./postgresql-tablesync-ddl-timing/index.html)。
