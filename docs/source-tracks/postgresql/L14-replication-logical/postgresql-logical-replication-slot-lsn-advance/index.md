---
description: "restart_lsn 只走「候选→确认→提拔」三步，confirmed_flush_lsn 是所有确认路径的唯一汇聚点。本文按 REL_18_7 源码逐函数拆开这两条推进流程：谁在何时改写、何时落盘、卡住时症状是什么。"
tldr: "restart_lsn 由解码端从 RUNNING_XACTS 提候选、订阅端反馈触发提拔；confirmed_flush 在 LogicalConfirmReceivedLocation 单调前进，提拔即落盘，纯确认只攒内存。"
difficulty: 3
---

# PostgreSQL 18 逻辑复制：restart_lsn 与 confirmed_flush_lsn 的推进机制

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿，逐函数拆解两条推进流程，结合 PostgreSQL 18.7（REL_18_7）源码 | 2026-12-09 |

> 本文是「PostgreSQL 逻辑复制系列」的槽位 LSN 专题。配套源码版本：PostgreSQL 18.7（REL_18_7，本机 `/work/ai/cwork/postgres-rel18_7`）。同系列相关前文：
>
> - [PostgreSQL 逻辑复制 LSN 推进全景](./postgresql-logical-replication-lsn-flow/index.html)——全链路视角，本文是其中两个槽字段的纵深
> - [逻辑复制 spill 文件深度剖析](./postgresql-logical-replication-spill-deep-dive/index.html)——解码端内存换页机制
> - [snapbuild 深挖](./postgresql-snapbuild-deep-dive/index.html)——本文候选值的生产者之一

## 0. 从两个最常见的现象说起

接触逻辑复制槽的人几乎都会先撞上这两个现象：

1. `pg_replication_slots` 里 `confirmed_flush_lsn` 一直在走，`restart_lsn` 却**纹丝不动**，WAL 目录越堆越大，`wal_status` 从 reserved 变成 extended；
2. 反过来，`restart_lsn` 追上来了一大截，主库一崩、重启之后再看，`confirmed_flush_lsn` **退回**了一个 checkpoint 之前的旧位置，订阅端重推一堆已经收到过的变更。

这两个现象都不是 bug，而是同一个设计的两面：**这两个字段走的根本不是同一条推进流程，落盘节奏也完全不同**。`confirmed_flush_lsn` 的内存值可以随反馈随时前进，落盘是「攒着」的；`restart_lsn` 必须经过「候选→确认→提拔」三步，提拔瞬间就 fsync 到槽文件。理解了这两条流程的所有参与者和每一步的触发条件，上面两个现象、以及「为什么我的槽把 WAL 咬得这么死」，就都能自己从源码推出答案。

**一句话主旨**：`confirmed_flush_lsn` 是所有确认路径汇聚的**单调水床**——不管谁推进它，都汇入 `LogicalConfirmReceivedLocation` 一个函数；`restart_lsn` 是**两段式委托**——解码端只能写「候选」，订阅端确认到指定位置后才由同一个函数「提拔」转正。

**读者起点**：你知道逻辑复制槽是什么、LSN 怎么读（`0/16A0F80` 这种格式）、订阅端有 apply worker 在消费变更。不需要读过 snapbuild 或 reorderbuffer 的源码。**读完你能拿到**：两个字段各自的完整写入路径清单、落盘时机的精确规则、以及两套排查「槽不推进」的观测手段。

---

## 1. 先认识字段：两个持久字段，四个影子字段

两个字段都住在 `ReplicationSlotPersistentData` 里——这是会写进槽文件、崩溃后还在的部分：

```c
// src/include/replication/slot.h:99-111
	/* oldest LSN that might be required by this replication slot */
	XLogRecPtr	restart_lsn;

	/* RS_INVAL_NONE if valid, or the reason for having been invalidated */
	ReplicationSlotInvalidationCause invalidated;

	/*
	 * Oldest LSN that the client has acked receipt for.  This is used as the
	 * start_lsn point in case the client doesn't specify one, and also as a
	 * safety measure to jump forwards in case the client specifies a
	 * start_lsn that's further in the past than this value.
	 */
	XLogRecPtr	confirmed_flush;
```

语义上的分工一句话说清：

- **`confirmed_flush`**（视图列名 `confirmed_flush_lsn`，`src/backend/catalog/system_views.sql:1032`）：**客户端确认已收到的位置**。它是消费者下次重连时的默认起点，也是「数据消费进度」的真值。
- **`restart_lsn`**：**解码需要的最老 WAL 位置**。所有**还没提交**的事务，它们的记录都可能在它之后——所以它必须能覆盖每一个在途事务的第一条记录，同时也是 WAL 保留的下界和重连时实际读 WAL 的起点。

两个字段之外，真正的机制大部分发生在四个**非持久**的影子字段里（重启即消失，只在内存）：

```c
// src/include/replication/slot.h:195-203
	/*
	 * When the client has confirmed flushes >= candidate_xmin_lsn we can
	 * advance the catalog xmin.  When restart_valid has been passed,
	 * restart_lsn can be increased.
	 */
	TransactionId candidate_catalog_xmin;
	XLogRecPtr	candidate_xmin_lsn;
	XLogRecPtr	candidate_restart_valid;
	XLogRecPtr	candidate_restart_lsn;
```

这四个字段构成两对完全同构的「候选 + 生效条件」：`candidate_restart_lsn` 是提议的新值，`candidate_restart_valid` 是**允许它转正所需确认到的 LSN**。`xmin` 那对管的是目录表垃圾回收的水位（`catalog_xmin`），机制与 `restart_lsn` 这对一模一样，本文顺带提及、不展开。

另外还有两个「上次落盘值」字段（`src/include/replication/slot.h:205-210`、`slot.h:219-224`）：`last_saved_confirmed_flush` 与 `last_saved_restart_lsn`，记录**槽文件里**实际保存的值。它们是第 5 节「落盘节奏」的主角——WAL 保留算的正是 `last_saved_restart_lsn` 而不是内存里的 `restart_lsn`。

一个全文都成立的不变式先钉在这里：

> **`restart_lsn ≤ confirmed_flush`，且两者单调不减。**

读完第 4、5 节你会看到这个不变式不是约定出来的，而是每条写入路径共同保证出来的。

---

## 2. 初值：建槽时一次写死的 `restart_lsn`，追认出来的 `confirmed_flush`

建槽（`CREATE REPLICATION SLOT` / `pg_create_logical_replication_slot`）走 `CreateInitDecodingContext`（`src/backend/replication/logical/logical.c:425`）。此时 `restart_lsn` 还是无效值，处理就一行分支（`src/backend/replication/logical/logical.c:484-491`）：

```c
// src/backend/replication/logical/logical.c:484-491
	if (XLogRecPtrIsInvalid(restart_lsn))
		ReplicationSlotReserveWal();
	else
	{
		SpinLockAcquire(&slot->mutex);
		slot->data.restart_lsn = restart_lsn;
		SpinLockRelease(&slot->mutex);
	}
```

`else` 分支是给备库槽同步用的（远端已经算好了 `restart_lsn`，直接抄）。主库正常建槽走 `ReplicationSlotReserveWal`（`src/backend/replication/slot.c:1573`），它做两件事。第一件，选定起点——物理槽取 redo 点，主库上的逻辑槽取**当前 WAL 插入位置**：

```c
// src/backend/replication/slot.c:1614-1623
	if (SlotIsPhysical(slot))
		restart_lsn = GetRedoRecPtr();
	else if (RecoveryInProgress())
		restart_lsn = GetXLogReplayRecPtr(NULL);
	else
		restart_lsn = GetXLogInsertRecPtr();

	SpinLockAcquire(&slot->mutex);
	slot->data.restart_lsn = restart_lsn;
	SpinLockRelease(&slot->mutex);
```

第二件只属于主库上的逻辑槽，也是「建槽为什么偶尔会卡一下」的答案——**当场写一条 `RUNNING_XACTS` 快照并刷盘**，让解码端不用干等后台的下一条快照：

```c
// src/backend/replication/slot.c:1636-1645
	if (!RecoveryInProgress() && SlotIsLogical(slot))
	{
		XLogRecPtr	flushptr;

		/* make sure we have enough information to start */
		flushptr = LogStandbySnapshot();

		/* and make sure it's fsynced to disk */
		XLogFlush(flushptr);
	}
```

注意此时 **`confirmed_flush` 还是无效值**。把它填上的是 `DecodingContextFindStartpoint`（`src/backend/replication/logical/logical.c:728`）：从 `restart_lsn` 开始逐条读 WAL（`logical.c:732-733`），直到快照构建器到达 `SNAPBUILD_CONSISTENT`，然后把「读完的那条记录的结尾」追认为确认点：

```c
// src/backend/replication/logical/logical.c:760-765
	SpinLockAcquire(&slot->mutex);
	slot->data.confirmed_flush = ctx->reader->EndRecPtr;
	if (slot->data.two_phase)
		slot->data.two_phase_at = ctx->reader->EndRecPtr;
	SpinLockRelease(&slot->mutex);
}
```

于是建槽完成时两个初值的关系是：`restart_lsn` = 建槽瞬间的插入位置，`confirmed_flush` = 一致点所在记录的末尾——**后者天然 ≥ 前者**，不变式从出生就成立。还有一个容易忽略的细节：`restart_lsn` 这个初值在它第一次被「提拔」机制接管之前会**保持不动**，如果建完槽没人消费、主库也不写 WAL，`pg_replication_slots` 里你会看到两个值几乎重合、都停在建槽那一刻。

---

## 3. `confirmed_flush` 的推进：所有确认路径只有一个汇聚点

### 3.1 汇聚函数怎么写这个字段

`confirmed_flush` 在整个后端只有**一个**推进函数：`LogicalConfirmReceivedLocation`（`src/backend/replication/logical/logical.c:1917`）。不管确认来自网络反馈、SQL 消费还是槽推进 API，最后都汇进这里。它开头是一个「有没有候选在等」的无锁快判（`logical.c:1921-1923`），有候选才进入主分支：

```c
// src/backend/replication/logical/logical.c:1921-1946
	/* Do an unlocked check for candidate_lsn first. */
	if (MyReplicationSlot->candidate_xmin_lsn != InvalidXLogRecPtr ||
		MyReplicationSlot->candidate_restart_valid != InvalidXLogRecPtr)
	{
		bool		updated_xmin = false;
		bool		updated_restart = false;
		XLogRecPtr	restart_lsn pg_attribute_unused();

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

`if (lsn > ...)` 这一行就是**单调水床的闸门**：确认值只前进、不后退。注释里解释了为什么必须这样——客户端可能确认一个它「没活可干」所以没持久化记住的 LSN，重启后只能把旧位置再发一遍；发布端直接忽略，否则已复制过的变更会被再次发出。

### 3.2 确认从哪里来：订阅端反馈是主路径

流式复制的主路径是订阅端的 apply worker 周期性汇报。`send_feedback`（`src/backend/replication/logical/worker.c:3876`）按 `wal_receiver_status_interval`（默认 10 秒）节流，把当前消费位置打包成反馈消息：

```c
// src/backend/replication/logical/worker.c:3890-3925（节选，省略了取 flush 位置与防回退的细节）
	/*
	 * If the user doesn't want status to be reported to the publisher, be
	 * sure to exit before doing anything at all.
	 */
	if (!force && wal_receiver_status_interval <= 0)
		return;

	/* It's legal to not pass a recvpos */
	if (recvpos < last_recvpos)
		recvpos = last_recvpos;

	get_flush_position(&writepos, &flushpos, &have_pending_txes);
	……
	/* if we've already reported everything we're good */
	if (!force &&
		writepos == last_writepos &&
		flushpos == last_flushpos &&
		!TimestampDifferenceExceeds(send_time, now,
									wal_receiver_status_interval * 1000))
		return;
	send_time = now;
```

发布端 walsender 收到反馈消息后，在 `ProcessStandbyReplyMessage`（`src/backend/replication/walsender.c:2455`）末尾按槽类型分派：

```c
// src/backend/replication/walsender.c:2549-2558
	/*
	 * Advance our local xmin horizon when the client confirmed a flush.
	 */
	if (MyReplicationSlot && flushPtr != InvalidXLogRecPtr)
	{
		if (SlotIsLogical(MyReplicationSlot))
			LogicalConfirmReceivedLocation(flushPtr);
		else
			PhysicalConfirmReceivedLocation(flushPtr);
	}
```

这就是流式链路里 `confirmed_flush` 的全部来源：**订阅端的 flush 位置，经 walsender，进汇聚函数**。反馈节流直接决定了你观测到的 `confirmed_flush_lsn` 是「跳跃前进」的——每 10 秒跳一格，而不是平滑爬升。

### 3.3 另外三个写入口

流式之外还有三条路径，殊途同归：

1. **SQL 消费**：`pg_logical_slot_get_changes`（`confirm = true` 的那对函数）消费完直接确认（`src/backend/replication/logical/logicalfuncs.c:285-291`）：

   ```c
   // src/backend/replication/logical/logicalfuncs.c:285-291
   		/*
   		 * Next time, start where we left off. (Hunting things, the family
   		 * business..)
   		 */
   		if (ctx->reader->EndRecPtr != InvalidXLogRecPtr && confirm)
   		{
   			LogicalConfirmReceivedLocation(ctx->reader->EndRecPtr);
   ```

2. **槽推进 API**：`pg_replication_slot_advance` 对逻辑槽走 `LogicalSlotAdvanceAndCheckSnapState`（`src/backend/replication/logical/logical.c:2178`），解码到目标位置后确认 `moveto`（`logical.c:2256-2258`）。它头顶的注释把这个 API 和「直接改数字」划清了界限，这段注释同时也是 `restart_lsn` 为什么不能跳变的权威解释（`logical.c:2163-2172`）：

   ```c
   // src/backend/replication/logical/logical.c:2163-2172（节选）
   /*
    * Helper function for advancing our logical replication slot forward.
    *
    * The slot's restart_lsn is used as start point for reading records, while
    * confirmed_flush is used as base point for the decoding context.
    *
    * We cannot just do LogicalConfirmReceivedLocation to update confirmed_flush,
    * because we need to digest WAL to advance restart_lsn allowing to recycle
    * WAL and removal of old catalog tuples.  As decoding is done in fast_forward
    * mode, no changes are generated anyway.
    ```

3. **备库槽同步**：PG17 起的 failover 槽同步在备库上改写这两个字段，见第 6.3 节。

### 3.4 关键的不对称：纯确认不落盘

汇聚函数把「有候选」和「没候选」分成两个分支，代价结构完全不同。没候选时（`logical.c:2001-2013`）**只改内存，连 dirty 标记都不设**：

```c
// src/backend/replication/logical/logical.c:2020-2033
	else
	{
		SpinLockAcquire(&MyReplicationSlot->mutex);

		/*
		 * Prevent moving the confirmed_flush backwards. See comments above
		 * for the details.
		 */
		if (lsn > MyReplicationSlot->data.confirmed_flush)
			MyReplicationSlot->data.confirmed_flush = lsn;

		SpinLockRelease(&MyReplicationSlot->mutex);
	}
}
```

为什么敢这么省？因为 `confirmed_flush` 丢一步的代价只是**重发**：崩溃后槽文件里的旧值让发布端从旧位置重放，消费端按事务去重即可，不丢数据、不出错。反馈频率又高（每 10 秒/订阅者），每次都 fsync 槽文件就太贵了。这个「内存先行、落盘攒批」的设计与 `restart_lsn` 的「提拔即 fsync」形成全文最重要的对比——下一节先看候选怎么来，第 5 节看落盘。

（SQL 消费路径倒是不放心这套攒批：`logicalfuncs.c:293-302` 在确认之后特意 `ReplicationSlotMarkDirty()`，理由写在注释里——SQL 接口的用户没法自己记进度。）

---

## 4. `restart_lsn` 的推进：解码端只配「提候选」

### 4.1 候选生产的唯一触发器：`RUNNING_XACTS`

`restart_lsn` 的候选由**解码过程**产生，触发器只有一种 WAL 记录：`XLOG_RUNNING_XACTS`（后台每 15 秒左右写一条的全事务快照）。解码端在 `standby_decode`（`src/backend/replication/logical/decode.c:359`）里认领它：

```c
// src/backend/replication/logical/decode.c:369-373
		case XLOG_RUNNING_XACTS:
			{
				xl_running_xacts *running = (xl_running_xacts *) XLogRecGetData(r);

				SnapBuildProcessRunningXacts(builder, buf->origptr, running);
```

进入 `SnapBuildProcessRunningXacts`（`src/backend/replication/logical/snapbuild.c:1176`）后先处理快照构建，候选提议在函数尾部，且**只在已一致之后**才做（`snapbuild.c:1244-1245` 的卫兵语句）：

```c
// src/backend/replication/logical/snapbuild.c:1247-1264
	txn = ReorderBufferGetOldestTXN(builder->reorder);

	/*
	 * oldest ongoing txn might have started when we didn't yet serialize
	 * anything because we hadn't reached a consistent state yet.
	 */
	if (txn != NULL && txn->restart_decoding_lsn != InvalidXLogRecPtr)
		LogicalIncreaseRestartDecodingForSlot(lsn, txn->restart_decoding_lsn);

	/*
	 * No in-progress transaction, can reuse the last serialized snapshot if
	 * we have one.
	 */
	else if (txn == NULL &&
			 builder->reorder->current_restart_decoding_lsn != InvalidXLogRecPtr &&
			 builder->last_serialized_snapshot != InvalidXLogRecPtr)
		LogicalIncreaseRestartDecodingForSlot(lsn,
											  builder->last_serialized_snapshot);
```

候选值只有两个可能的来源，都带着「重启后能安全重来」的语义：

**来源一：最老在途事务的 `restart_decoding_lsn`**。每个新事务在 reorderbuffer 里建账时，都会记下「事务开始前最后一次把快照序列化到磁盘的位置」：

```c
// src/backend/replication/logical/reorderbuffer.c:707-711
		ent->txn = ReorderBufferAllocTXN(rb);
		ent->txn->xid = xid;
		txn = ent->txn;
		txn->first_lsn = lsn;
		txn->restart_decoding_lsn = rb->current_restart_decoding_lsn;
```

`current_restart_decoding_lsn` 由 `ReorderBufferSetRestartPoint`（`src/backend/replication/logical/reorderbuffer.c:1088-1091`）维护，赋值点在快照序列化收尾处——序列化完成后，这个位置就成了「从此处重放可以完整重建该快照」的锚点（`src/backend/replication/logical/snapbuild.c:1756-1766`）：

```c
// src/backend/replication/logical/snapbuild.c:1756-1766
	/*
	 * Now there's no way we can lose the dumped state anymore, remember this
	 * as a serialization point.
	 */
	builder->last_serialized_snapshot = lsn;

	MemoryContextSwitchTo(old_ctx);

out:
	ReorderBufferSetRestartPoint(builder->reorder,
								 builder->last_serialized_snapshot);
```

这条链解释了 `restart_lsn` 真正的物理含义：**它必须落在一个「磁盘上有完整序列化快照」的位置**——重启解码时从这里读 WAL、恢复这张快照，才能把在途事务的目录可见性判断做对。这也是为什么一个跑了几小时的长事务会一直咬住 `restart_lsn`：只要它还在途，`ReorderBufferGetOldestTXN` 返回的就是它，候选值就钉在它建账时的那个序列化点上。

**来源二：没有在途事务时，用最后一次快照序列化位置**。`snapbuild.c:1260-1264` 的 `else if` 分支。

同一个函数还顺带推进 `catalog_xmin` 的候选（`snapbuild.c:1221-1226`，取 reorderbuffer 里最老基础快照的 xmin，否则退到本条记录的 `oldestRunningXid`，调 `LogicalIncreaseXminForSlot`，`src/backend/replication/logical/logical.c:1773`）——两对候选总是在同一个触发器里成对提出。

### 4.2 候选怎么登记：四个分支

`LogicalIncreaseRestartDecodingForSlot`（`src/backend/replication/logical/logical.c:1841`）把候选登记进槽结构，逻辑是四分支：

```c
// src/backend/replication/logical/logical.c:1852-1872
	SpinLockAcquire(&slot->mutex);

	/* don't overwrite if have a newer restart lsn */
	if (restart_lsn <= slot->data.restart_lsn)
	{
		SpinLockRelease(&slot->mutex);
	}

	/*
	 * We might have already flushed far enough to directly accept this lsn,
	 * in this case there is no need to check for existing candidate LSNs
	 */
	else if (current_lsn <= slot->data.confirmed_flush)
	{
		slot->candidate_restart_valid = current_lsn;
		slot->candidate_restart_lsn = restart_lsn;
		SpinLockRelease(&slot->mutex);

		/* our candidate can directly be used */
		updated_lsn = true;
	}
```

分支一，提议值不比现值新，直接丢弃。分支二最有趣：这条 `RUNNING_XACTS` 记录的位置**已经被客户端确认过了**（典型于重连追赶场景），候选当场转正——函数末尾拿当前 `confirmed_flush` 回调一次汇聚函数（`logical.c:1908-1910`），`xmin` 侧的同构逻辑在 `logical.c:1828-1830`。这就是重连后 `restart_lsn` 能快速追上的机制，不用等下一次反馈。

分支三，候选位空闲，登记走人：

```c
// src/backend/replication/logical/logical.c:1874-1888
	/*
	 * Only increase if the previous values have been applied, otherwise we
	 * might never end up updating if the receiver acks too slowly. A missed
	 * value here will just cause some extra effort after reconnecting.
	 */
	else if (slot->candidate_restart_valid == InvalidXLogRecPtr)
	{
		slot->candidate_restart_valid = current_lsn;
		slot->candidate_restart_lsn = restart_lsn;
		SpinLockRelease(&slot->mutex);

		elog(DEBUG1, "got new restart lsn %X/%X at %X/%X",
			 LSN_FORMAT_ARGS(restart_lsn),
			 LSN_FORMAT_ARGS(current_lsn));
	}
```

分支四，候选位**已被占用**——上一次的提议还没等到确认，新提议直接丢弃（`logical.c:1889-1906`，只在 `DEBUG1` 级别留一条 `failed to increase restart lsn: proposed ...`）。注意这个丢弃不是异常：注释说得清楚，丢掉的提议只是让「下次重连多读一点 WAL」。但它是第 8 节那个经典症状（反馈慢导致 `restart_lsn` 追不上）在源码里的唯一痕迹。

生条件至此齐了：**每条 `RUNNING_XACTS` 最多提一次候选；候选位同一时刻只容一个提议。**

---

## 5. 提拔与落盘：`restart_lsn` 转正的瞬间发生了什么

### 5.1 双提拔

回到汇聚函数 `LogicalConfirmReceivedLocation`。确认值更新之后，两个候选分别检查生效条件——`candidate_restart_valid`（当初提议时那条 `RUNNING_XACTS` 的位置）**不大于本次确认值**即可转正：

```c
// src/backend/replication/logical/logical.c:1971-1980
		if (MyReplicationSlot->candidate_restart_valid != InvalidXLogRecPtr &&
			MyReplicationSlot->candidate_restart_valid <= lsn)
		{
			Assert(MyReplicationSlot->candidate_restart_lsn != InvalidXLogRecPtr);

			MyReplicationSlot->data.restart_lsn = MyReplicationSlot->candidate_restart_lsn;
			MyReplicationSlot->candidate_restart_lsn = InvalidXLogRecPtr;
			MyReplicationSlot->candidate_restart_valid = InvalidXLogRecPtr;
			updated_restart = true;
		}
```

`xmin` 对（`candidate_xmin_lsn` / `candidate_catalog_xmin`）在 `logical.c:1949-1969` 做完全同构的提拔。到这里，第 1 节的不变式可以验证了：转正条件是 `candidate_restart_valid ≤ lsn`，而 `candidate_restart_lsn`（某个序列化点）**必然小于**提议它的那条记录的位置 `candidate_restart_valid ≤ lsn`——所以每次提拔后 `restart_lsn ≤ confirmed_flush` 依然成立，且两者都只增不减。

### 5.2 提拔即落盘

`updated_xmin || updated_restart` 任一为真，立刻走**同步落盘**（`logical.c:1984-2032`，中间省略了注入点桩代码）：

```c
// src/backend/replication/logical/logical.c:1984-2032（节选，省略了注入点桩与 effective_catalog_xmin 的善后）
		/* first write new xmin to disk, so we know what's up after a crash */
		if (updated_xmin || updated_restart)
		{
			……
			ReplicationSlotMarkDirty();
			ReplicationSlotSave();
			elog(DEBUG1, "updated xmin: %u restart: %u", updated_xmin, updated_restart);
		}
		……
	else
	{
		SpinLockAcquire(&MyReplicationSlot->mutex);

		/*
		 * Prevent moving the confirmed_flush backwards. See comments above
		 * for the details.
		 */
		if (lsn > MyReplicationSlot->data.confirmed_flush)
			MyReplicationSlot->data.confirmed_flush = lsn;

		SpinLockRelease(&MyReplicationSlot->mutex);
	}
```

`ReplicationSlotSave`（`src/backend/replication/slot.c:1093`）→ `SaveSlotToPath`（`slot.c:2329`）：写 `state.tmp` → rename → 三连 fsync，一次完整的原子替换。顺序是硬约束：`xmin` 注释（`logical.c:1953-1959`）写明**必须先落盘、再放内存生效值**——崩溃后恢复时 `effective_*` 从落盘值重建，先落盘才能保证「提拔过的保护水位」不会因为崩溃而凭空消失，vacuum 才不会删掉槽还需要的目录行。

为什么 `restart_lsn` 的提拔必须捎带一次 fsync，而 `confirmed_flush` 单独前进不用？方向反了：`confirmed_flush` 丢了只是重发（安全方向），`restart_lsn` **提前**丢才是危险方向——内存里 `restart_lsn` 已前进、WAL 删除机制就可能按新值清理，而槽文件里还是旧值的话，崩溃重启后解码需要的 WAL 已经没了。所以「restart_lsn 前进」必须和「槽文件更新」捆绑成一个动作，做完才算数。

### 5.3 每次落盘都会记住「上次保存值」

`SaveSlotToPath`（`src/backend/replication/slot.c:2329`）写完在自旋锁里更新两个影子字段：

```c
// src/backend/replication/slot.c:2478-2483
	SpinLockAcquire(&slot->mutex);
	if (!slot->just_dirtied)
		slot->dirty = false;
	slot->last_saved_confirmed_flush = cp.slotdata.confirmed_flush;
	slot->last_saved_restart_lsn = cp.slotdata.restart_lsn;
	SpinLockRelease(&slot->mutex);
```

这两个值马上派上两个用场。

**用场一：WAL 保留按「已落盘」的保守值算。** checkpoint 计算 WAL 删除下界时，持久槽取的是 `min(restart_lsn, last_saved_restart_lsn)`（`src/backend/replication/slot.c:1265-1280`）：

```c
// src/backend/replication/slot.c:1265-1280
		/*
		 * For persistent slot use last_saved_restart_lsn to compute the
		 * oldest LSN for removal of WAL segments.  The segments between
		 * last_saved_restart_lsn and restart_lsn might be needed by a
		 * persistent slot in the case of database crash.  Non-persistent
		 * slots can't survive the database crash, so we don't care about
		 * last_saved_restart_lsn for them.
		 */
		if (persistency == RS_PERSISTENT)
		{
			if (last_saved_restart_lsn != InvalidXLogRecPtr &&
				restart_lsn > last_saved_restart_lsn)
			{
				restart_lsn = last_saved_restart_lsn;
			}
		}
```

道理和 5.2 节相同：内存里的新 `restart_lsn` 已经落盘才算数，否则崩溃后那两个值之间夹着的 WAL 段，正是重启后解码需要的——一刀删掉就是事故。

**用场二：关停 checkpoint 强制补写 `confirmed_flush`。** 平时的 checkpoint 只写带 dirty 标记的槽（`SaveSlotToPath` 开头的 `was_dirty` 判断，`slot.c:2355-2361`）。但第 3.4 节说过，纯确认推进不设 dirty——于是关停时专门补一刀（`src/backend/replication/slot.c:2162-2181`）：

```c
// src/backend/replication/slot.c:2162-2181
		/*
		 * Slot's data is not flushed each time the confirmed_flush LSN is
		 * updated as that could lead to frequent writes.  However, we decide
		 * to force a flush of all logical slot's data at the time of shutdown
		 * if the confirmed_flush LSN is changed since we last flushed it to
		 * disk.  This helps in avoiding an unnecessary retreat of the
		 * confirmed_flush LSN after restart.
		 */
		if (is_shutdown && SlotIsLogical(s))
		{
			SpinLockAcquire(&s->mutex);

			if (s->data.invalidated == RS_INVAL_NONE &&
				s->data.confirmed_flush > s->last_saved_confirmed_flush)
			{
				s->just_dirtied = true;
				s->dirty = true;
			}
			SpinLockRelease(&s->mutex);
		}
```

现在可以精确回答第 0 节的现象二了：**崩溃重启后 `confirmed_flush_lsn` 回退，回退到的是「最近一次落盘」的值**——可能是最近一次提拔（连带写入）、或上一个 checkpoint（若当时槽是 dirty 的）、或上一次优雅关停。干净关停几乎不退；崩溃最多退回最后一次提拔/checkpoint，退多少取决于攒批窗口里攒了多少确认。至于 `restart_lsn`，它只在提拔时前进、提拔即落盘，所以崩溃后**从不回退**。

把两条流程的完整时序串成一张表：

| 步骤 | 执行者 | 写的字段 | 落盘？ |
| --- | --- | --- | --- |
| 建槽 | `CreateInitDecodingContext` | `restart_lsn` = 插入位置 | 立即（建槽本身要写槽文件） |
| 建槽追认 | `DecodingContextFindStartpoint` | `confirmed_flush` = 一致点 | 立即（同上） |
| 每 15 秒左右 | `SnapBuildProcessRunningXacts` | 两个候选（内存） | 否 |
| 每个反馈周期 | `ProcessStandbyReplyMessage` → 汇聚函数 | `confirmed_flush`（内存）；若候选到期则提拔 | 仅提拔时 fsync |
| checkpoint | `CheckPointReplicationSlots` | 无（只把 dirty 槽写下去） | dirty 才写 |
| 优雅关停 | 同上 + 强制 dirty | 无 | `confirmed_flush` 有前进必写 |

---

## 6. 消费端语义：这两个字段被谁「读」

写字段讲完了，两个字段被**读**的地方同样定义了它们的语义，这里只列骨架。

### 6.1 `restart_lsn` 是重连时的 WAL 读取起点

walsender 开始流式输出时，读 WAL 的起点不是 `confirmed_flush` 而是 `restart_lsn`（`src/backend/replication/walsender.c:1524-1532`）：

```c
// src/backend/replication/walsender.c:1524-1532（节选）
	/* Start reading WAL from the oldest required WAL. */
	XLogBeginRead(logical_decoding_ctx->reader,
				  MyReplicationSlot->data.restart_lsn);

	/*
	 * Report the location after which we'll send out further commits as the
	 * current sentPtr.
	 */
	sentPtr = MyReplicationSlot->data.confirmed_flush;
```

起点和「输出起点」是分开的两个值：`sentPtr`（对订阅端宣称的进度）取 `confirmed_flush`，而 WAL 从 `restart_lsn` 读起。中间夹着的那段 WAL **一条不少地全部解码**，靠跳过规则丢弃：每个事务提交前检查 `SnapBuildXactNeedsSkip`（`src/backend/replication/logical/snapbuild.c:303-307`，`ptr < start_decoding_at` 即跳过），判定入口集中在 `DecodeTXNNeedSkip`（`src/backend/replication/logical/decode.c:1302-1309`）：

```c
// src/backend/replication/logical/decode.c:1302-1309
static bool
DecodeTXNNeedSkip(LogicalDecodingContext *ctx, XLogRecordBuffer *buf,
				  Oid txn_dbid, RepOriginId origin_id)
{
	if (SnapBuildXactNeedsSkip(ctx->snapshot_builder, buf->origptr) ||
		(txn_dbid != InvalidOid && txn_dbid != ctx->slot->data.database) ||
		FilterByOrigin(ctx, origin_id))
		return true;
```

`start_decoding_at` 就是 `CreateDecodingContext`（`src/backend/replication/logical/logical.c:593`）里定下的：调用方不给 `start_lsn` 就用 `confirmed_flush`，给了但比它老，会被**静默前推**并留一条 LOG（`logical.c:646-670`）：

```c
// src/backend/replication/logical/logical.c:646-670
	if (start_lsn == InvalidXLogRecPtr)
	{
		/* continue from last position */
		start_lsn = slot->data.confirmed_flush;
	}
	else if (start_lsn < slot->data.confirmed_flush)
	{
		/*
		 * It might seem like we should error out in this case, but it's
		 * pretty common for a client to acknowledge a LSN it doesn't have to
		 * do anything for, and thus didn't store persistently, because the
		 * xlog records didn't result in anything relevant for logical
		 * decoding. Clients have to be able to do that to support synchronous
		 * replication.
		 *
		 * Starting at a different LSN than requested might not catch certain
		 * kinds of client errors; so the client may wish to check that
		 * confirmed_flush_lsn matches its expectations.
		 */
		elog(LOG, "%X/%X has been already streamed, forwarding to %X/%X",
			 LSN_FORMAT_ARGS(start_lsn),
			 LSN_FORMAT_ARGS(slot->data.confirmed_flush));

		start_lsn = slot->data.confirmed_flush;
	}
```

每次重连日志里那对 `Streaming transactions committing after %X/%X, reading WAL from %X/%X`（`logical.c:705-710`）就是把这两个起点打印出来——前半句是 `confirmed_flush`，后半句是 `restart_lsn`，两者差多少，重连就要白读多少 WAL。SQL 消费（`logicalfuncs.c:241-246`）和槽推进（`logical.c:2207-2209`）同样从 `restart_lsn` 起读。

### 6.2 槽推进 API 为什么「必须消化 WAL」

3.3 节引用的那段注释值得单独展开：`pg_replication_slot_advance` 不能只把 `confirmed_flush` 拨到目标位置，因为 `restart_lsn` 的推进依赖解码过程跑完中间的 WAL——要经历「重放 `RUNNING_XACTS` → 提候选 → 确认 → 提拔」整条流程，新 `restart_lsn` 才会诞生。函数因此以 `fast_forward` 模式把中间的 WAL 真的读一遍（变更不产出，快照与候选照常更新），最后才确认 `moveto`（`logical.c:2256-2274`）：

```c
// src/backend/replication/logical/logical.c:2256-2274（节选，省略了注释细节）
		if (ctx->reader->EndRecPtr != InvalidXLogRecPtr)
		{
			LogicalConfirmReceivedLocation(moveto);

			/*
			 * If only the confirmed_flush LSN has changed the slot won't get
			 * marked as dirty by the above. Callers on the walsender
			 * interface are expected to keep track of their own progress and
			 * don't need it written out. But SQL-interface users cannot
			 * specify their own start positions and it's harder for them to
			 * keep track of their progress, so we should make more of an
			 * effort to save it for them.
			 *
			 * Dirty the slot so it is written out at the next checkpoint. The
			 * LSN position advanced to may still be lost on a crash but this
			 * makes the data consistent after a clean shutdown.
			 */
			ReplicationSlotMarkDirty();
		}
```

顺带一提对照面：物理槽的推进就真的只是改数字——`startlsn < moveto` 时直接 `data.restart_lsn = moveto` 加 MarkDirty（`src/backend/replication/slotfuncs.c:472-477`），因为物理槽的 `restart_lsn` 没有快照语义。

### 6.3 备库同步是第五个写手

PG17 起逻辑槽可以同步到备库（failover 槽），PG18 里这条链在 `src/backend/replication/logical/slotsync.c`。同步任务 `update_local_synced_slot` 改写备库槽的两个字段，两条路：本地已有对应位置的序列化快照就直接抄远端值；否则老实走一遍 `LogicalSlotAdvanceAndCheckSnapState`（在 `src/backend/replication/logical/slotsync.c:287` 被调用，本体是 `src/backend/replication/logical/logical.c:2178`）：

```c
// src/backend/replication/logical/slotsync.c:263-274
		if (SnapBuildSnapshotExists(remote_slot->restart_lsn))
		{
			/*
			 * Update the slot info directly if there is a serialized snapshot
			 * at the restart_lsn, as the slot can quickly reach consistency
			 * at restart_lsn by restoring the snapshot.
			 */
			SpinLockAcquire(&slot->mutex);
			slot->data.restart_lsn = remote_slot->restart_lsn;
			slot->data.confirmed_flush = remote_slot->confirmed_lsn;
			slot->data.catalog_xmin = remote_slot->catalog_xmin;
			SpinLockRelease(&slot->mutex);
```

「快照存在才允许直抄」这个前置条件再次呼应了第 4.1 节的结论：`restart_lsn` 的合法性锚在序列化快照上，没有快照就抄不得。另外注意第 2 节建槽代码里 `CreateInitDecodingContext` 的 `else` 分支（`logical.c:487-491`）——同步建槽时远端 `restart_lsn` 直接入槽，走的正是这条口子。

---

## 7. 一次完整的推进周期：把所有参与者排成时间线

假设订阅端正常、主库持续有写入，观察一个典型的推进周期（默认参数，`wal_receiver_status_interval = 10s`，后台 `RUNNING_XACTS` 约 15s 一条）：

1. **T0**：某长事务 X 开始，第一条变更入 reorderbuffer，建账时记下 `restart_decoding_lsn` = 当时的最后序列化点（`reorderbuffer.c:711`）。
2. **T1**：后台写一条 `RUNNING_XACTS`。解码端提议候选：`candidate_restart_lsn` = X 的 `restart_decoding_lsn`，`candidate_restart_valid` = T1 这条记录的位置（分支三登记）。
3. **T2**：订阅端 apply 完手头事务，下一个反馈周期发出 flush 位置（已含 T1 位置之后的数据）。walsender 进汇聚函数：`confirmed_flush` 前进（内存）；`candidate_restart_valid ≤ lsn` 成立 → `restart_lsn` 转正为 X 的序列化点，**同步 fsync 槽文件**，`last_saved_*` 同步刷新。
4. **T3**：下一个 checkpoint 看到 slot 无 dirty（若期间无提拔），跳过；WAL 删除按下界 `min(restart_lsn, last_saved_restart_lsn)` 执行——此刻两者相等。
5. **T4**：主库崩溃。重启后槽文件里的 `confirmed_flush` 是 T2 那次提拔连带写入的值——**若 T2 之后又有确认但没遇到提拔**，这部分确认就丢了，订阅端会收到一段重发（去重后无害）；`restart_lsn` 保持 T2 值，不回退。

把步骤 3 里的条件反过来看就是症状的来源：**若订阅端反馈慢**（网络差、interval 调大、apply 阻塞），T1 提的候选迟迟等不到 `candidate_restart_valid ≤ lsn`，下一个 15 秒的 `RUNNING_XACTS` 来时走进分支四被丢弃——`restart_lsn` 以两个周期的节奏原地踏步，而 `confirmed_flush` 照常前进，两者裂口拉开。**若长事务 X 一直不提交**，候选值本身就被钉在它建账的序列化点，`restart_lsn` 停得更久。两种情况的观测与判别见下一节。

---

## 8. 观测与排查：两个「卡住」模式的判别

```sql
-- 槽视角：两值裂口 + WAL 状态
SELECT slot_name, active, restart_lsn, confirmed_flush_lsn,
       pg_size_pretty(pg_wal_lsn_diff(confirmed_flush_lsn, restart_lsn)) AS lag_bytes,
       wal_status, safe_wal_size
FROM pg_replication_slots WHERE slot_type = 'logical';

-- 反馈链路视角：订阅端是否还在汇报
SELECT application_name, write_lag, flush_lag, replay_lag, reply_time
FROM pg_stat_replication;
```

**模式一：`restart_lsn` 不动，`confirmed_flush_lsn` 在走。** 裂口持续增大、`wal_status` 变 extended/keepalive。两类原因：长事务咬住候选值（查 `pg_stat_activity` 里 `xact_start` 最老的事务），或反馈跟不上提议节奏（查 `pg_stat_replication` 的 lag 列与 `wal_receiver_status_interval`）。源码侧分别是候选生产被钉死（4.1 节）与分支四丢弃（4.2 节）。临时手段是对该槽执行 `pg_replication_slot_advance`——但它要走完整个解码流程（6.2 节），长裂口时本身就慢。

**模式二：两个字段都不动。** 没人确认。`active = f`（消费者掉线）或订阅端停了。此时 `confirmed_flush` 停是显然的；`restart_lsn` 停是必然的——没有确认就永远没有提拔，两字段在语义上是一根绳上的（第 5.1 节的转正条件）。

**模式三（别误报）：`confirmed_flush_lsn` 在崩溃后「倒退」。** 这不是数据损坏，是 3.4/5.3 节的攒批窗口，属于设计行为；评估影响时算一下回退窗口里订阅端要重放多少事务即可。

---

## 9. 设计取舍：为什么长成这样

**为什么 `restart_lsn` 要两段式候选，而不是解码端直接改？** 因为「解码端觉得可以了」和「消费者已经安全越过那个点」是两件事。解码端只知道自己重放没问题，但消费者可能还没收到那个位置之后的变更；一旦直接改 `restart_lsn`，之后若发生重连，从新位置重建的解码会**漏掉**在途事务的更早记录，输出残缺的事务。候选 + 生效条件把「技术上可重启」和「业务上已安全」解耦，转正时机交给唯一知道后者的一方（确认方）。

**为什么每条 `RUNNING_XACTS` 只提一次候选、且候选位只有一个？** 提拔要 fsync 槽文件，这个成本必须限流。候选位单槽位还顺带实现了背压：确认跟不上提议，新提议直接丢弃（4.2 节分支四），把节流做成了结构性质而不是配置项。

**为什么 `confirmed_flush` 敢只改内存？** 方向安全性：它的回退只造成重发（幂等可去重），不造成丢失；而它前进的频率太高（每反馈周期一次），每次 fsync 会把 walsender 的确认路径拖进磁盘延迟。系统用 `last_saved_confirmed_flush` + 关停强制补写（5.3 节）把「攒批」的风险压缩到「崩溃时最多退一步」。

**为什么 WAL 保留用 `last_saved_restart_lsn`？** 与上一点同构：删除是危险方向的动作，必须按「崩溃后仍然成立」的值算。内存值和落盘值之间那段 WAL 留着不删，代价只是几 MB 磁盘，删错了是恢复不出来。

一句话收束：**这两个字段是同一个「安全前进」原则在危险程度不同的两个方向上的两种实现——危险方向（restart_lsn）层层设卡、落盘捆绑；安全方向（confirmed_flush）内存疾行、落盘攒批。**

---

## 10. 结尾：带走的产物与下一篇

带走的产物：第 8 节两条排查 SQL、第 5 节末尾的推进周期表（可当 checklist 用来对线上现象）、以及一条判别直觉——**看 `restart_lsn` 与 `confirmed_flush_lsn` 的裂口在谁身上，就知道该查长事务、查反馈链路还是查消费端**。

把这两个字段放回全链路——它们如何与 walsender 的 `sentPtr`、订阅端的 `last_received`、apply 的 origin 反馈联动——看[逻辑复制 LSN 推进全景](./postgresql-logical-replication-lsn-flow/index.html)；本文候选值的生产细节（快照序列化与恢复）在[snapbuild 深挖](./postgresql-snapbuild-deep-dive/index.html)里有完整展开。理解了「候选→确认→提拔」这条链，那两篇里所有涉及 `restart_lsn` 的段落就都顺下来了。
