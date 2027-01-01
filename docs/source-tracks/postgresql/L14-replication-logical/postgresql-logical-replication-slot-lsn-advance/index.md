---
description: "restart_lsn 只走「候选→确认→提拔」三步，confirmed_flush_lsn 是所有确认路径的唯一汇聚点。本文按 REL_18_7 源码逐函数拆开这两条推进流程：谁在何时改写、何时落盘、卡住时症状是什么。"
tldr: "restart_lsn 由解码端从 RUNNING_XACTS 提候选、订阅端反馈触发提拔；confirmed_flush 在 LogicalConfirmReceivedLocation 单调前进，提拔即落盘，纯确认只攒内存。"
difficulty: 3
---

# 逻辑复制：restart_lsn 怎么推进

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿，逐函数拆解两条推进流程，结合 PostgreSQL 18.7（REL_18_7）源码 | 2026-12-09 |
| growdu | 2026-12-24 复查升级至深稿基准：补三张机制图与槽推进判定分支图，拆短超限段落，结尾接线到订阅端 | 2026-12-24 |

> 本文是「PostgreSQL 逻辑复制系列」的槽位 LSN 专题。配套源码版本：PostgreSQL 18.7（REL_18_7，本机 `/work/ai/cwork/postgres-rel18_7`）。同系列相关前文：
>
> - [PostgreSQL 逻辑复制 LSN 推进全景](./postgresql-logical-replication-lsn-flow/index.html)——全链路视角，本文是其中两个槽字段的纵深
> - [逻辑复制 spill 文件深度剖析](./postgresql-logical-replication-spill-deep-dive/index.html)——解码端内存换页机制
> - [snapbuild 深挖](./postgresql-snapbuild-deep-dive/index.html)——本文候选值的生产者之一

## 0. 从两个最常见的现象说起

接触逻辑复制槽的人几乎都会先撞上这两个现象：

1. `pg_replication_slots` 里 `confirmed_flush_lsn` 一直在走，`restart_lsn` 却**纹丝不动**，WAL 目录越堆越大，`wal_status` 从 reserved 变成 extended；
2. 反过来，`restart_lsn` 追上来了一大截，主库一崩、重启之后再看，`confirmed_flush_lsn` **退回**了一个 checkpoint 之前的旧位置，订阅端重推一堆已经收到过的变更。

这两个现象都不是 bug，而是同一个设计的两面：两个字段走的根本不是同一条推进流程，落盘节奏也完全不同。`confirmed_flush_lsn` 的内存值可以随反馈随时前进，落盘是「攒着」的；`restart_lsn` 必须经过「候选→确认→提拔」三步，提拔瞬间就 fsync 到槽文件。

理解了这两条流程的所有参与者和每一步的触发条件，上面两个现象、以及「为什么我的槽把 WAL 咬得这么死」，就都能自己从源码推出答案。

**一句话主旨**：`confirmed_flush_lsn` 是所有确认路径汇聚的**单调水床**——不管谁推进它，都汇入 `LogicalConfirmReceivedLocation` 一个函数；`restart_lsn` 是**两段式委托**——解码端只能写「候选」，订阅端确认到指定位置后才由同一个函数「提拔」转正。

**读者起点**：你知道逻辑复制槽是什么、LSN 怎么读（`0/16A0F80` 这种格式）、订阅端有 apply worker 在消费变更。不需要读过 snapbuild 或 reorderbuffer 的源码。**读完你能拿到**：两个字段各自的完整写入路径清单、落盘时机的精确规则、以及两套排查「槽不推进」的观测手段。

---

## 1. 先认识字段：两个持久字段，四个影子字段

两个字段都住在 `ReplicationSlotPersistentData` 里——这是会写进槽文件、崩溃后还在的部分：

```c
// src/include/replication/slot.h:99-111（节选，注释压成中文提示）
	/* oldest LSN that might be required by this replication slot */
	XLogRecPtr	restart_lsn;

	/* RS_INVAL_NONE if valid, or the reason for having been invalidated */
	ReplicationSlotInvalidationCause invalidated;

	/* 客户端确认已收到的位置：重连默认起点，消费进度真值 */
	XLogRecPtr	confirmed_flush;
```

语义上的分工一句话说清：

- **`confirmed_flush`**（视图列名 `confirmed_flush_lsn`，`src/backend/catalog/system_views.sql`）：**客户端确认已收到的位置**。它是消费者下次重连时的默认起点，也是「数据消费进度」的真值。
- **`restart_lsn`**：**解码需要的最老 WAL 位置**。所有还没提交的事务，它们的记录都可能在它之后——所以它必须能覆盖每一个在途事务的第一条记录，同时也是 WAL 保留的下界和重连时实际读 WAL 的起点。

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

这四个字段构成两对同构的「候选 + 生效条件」：`candidate_restart_lsn` 是提议的新值，`candidate_restart_valid` 是**允许它转正所需确认到的 LSN**。`xmin` 那对管目录表垃圾回收的水位，机制与 `restart_lsn` 这对一模一样，本文顺带提及、不展开。

还有两个「上次落盘值」字段：`last_saved_confirmed_flush` 与 `last_saved_restart_lsn`（`src/include/replication/slot.h:ReplicationSlot`、`slot.h:ReplicationSlot`），记录**槽文件里**实际保存的值——第 5 节的落盘节奏全靠它们。

一个全文都成立的不变式先钉在这里：

> **`restart_lsn ≤ confirmed_flush`，且两者单调不减。**

读完第 4、5 节你会看到这个不变式不是约定出来的，而是每条写入路径共同保证出来的。

---

## 2. 初值：建槽时一次写死的 `restart_lsn`，追认出来的 `confirmed_flush`

建槽（`CREATE REPLICATION SLOT` / `pg_create_logical_replication_slot`）走 `CreateInitDecodingContext`（`src/backend/replication/logical/logical.c:CreateInitDecodingContext`）。

此时 `restart_lsn` 还是无效值，处理就一行分支（`logical.c:CreateInitDecodingContext`）：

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

`else` 分支是给备库槽同步用的（远端已经算好了 `restart_lsn`，直接抄）。主库正常建槽走 `ReplicationSlotReserveWal`（`src/backend/replication/slot.c:ReplicationSlotReserveWal`），它做两件事。第一件，选定起点——物理槽取 redo 点，主库上的逻辑槽取**当前 WAL 插入位置**：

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
// src/backend/replication/slot.c:1636-1645（节选，注释压成中文提示）
	if (!RecoveryInProgress() && SlotIsLogical(slot))
	{
		XLogRecPtr	flushptr;

		/* 当场写一条 RUNNING_XACTS 并确保 fsync */
		flushptr = LogStandbySnapshot();
		XLogFlush(flushptr);
	}
```

注意此时 **`confirmed_flush` 还是无效值**。把它填上的是 `DecodingContextFindStartpoint`：从 `restart_lsn` 起逐条读 WAL（`logical.c:DecodingContextFindStartpoint`），直到快照构建器到达 `SNAPBUILD_CONSISTENT`。

然后把「读完的那条记录的结尾」追认为确认点：

```c
// src/backend/replication/logical/logical.c:760-765
	SpinLockAcquire(&slot->mutex);
	slot->data.confirmed_flush = ctx->reader->EndRecPtr;
	if (slot->data.two_phase)
		slot->data.two_phase_at = ctx->reader->EndRecPtr;
	SpinLockRelease(&slot->mutex);
}
```

建槽完成时两个初值的关系是：`restart_lsn` = 建槽瞬间的插入位置，`confirmed_flush` = 一致点所在记录的末尾——**后者天然 ≥ 前者**，不变式从出生就成立。还有一点：`restart_lsn` 初值在第一次被「提拔」接管前保持不动——建完槽没人消费、主库不写 WAL 时，两个值几乎重合、都停在建槽那一刻。

---

## 3. `confirmed_flush` 的推进：所有确认路径只有一个汇聚点

### 3.1 汇聚函数怎么写这个字段

`confirmed_flush` 在整个后端只有**一个**推进函数：`LogicalConfirmReceivedLocation`（`src/backend/replication/logical/logical.c:LogicalConfirmReceivedLocation`）。不管确认来自网络反馈、SQL 消费还是槽推进 API，最后都汇进这里。

它开头是一个「有没有候选在等」的无锁快判（`logical.c:LogicalConfirmReceivedLocation`），有候选才进入主分支。四条入口与两个出口先画成一张图，后文按顺序拆：

```mermaid
flowchart TB
    A["订阅端 apply worker<br/>send_feedback 定时汇报"] --> W["walsender<br/>ProcessStandbyReplyMessage"]
    B["SQL 消费<br/>pg_logical_slot_get_changes"] --> L["LogicalConfirmReceivedLocation<br/>唯一汇聚点"]
    C["槽推进 API<br/>pg_replication_slot_advance"] --> L
    D["备库槽同步<br/>slotsync 借道推进函数"] --> L
    W --> L
    L -->|"有候选且到期"| P["restart_lsn 提拔转正<br/>MarkDirty 加 Save 即 fsync"]
    L -->|"无候选"| M["confirmed_flush 只改内存 不设 dirty<br/>checkpoint 或优雅关停才落盘"]
```

主分支里先过防回退闸门：

```c
// src/backend/replication/logical/logical.c:1921-1946（节选，注释压成中文提示）
	/* Do an unlocked check for candidate_lsn first. */
	if (MyReplicationSlot->candidate_xmin_lsn != InvalidXLogRecPtr ||
		MyReplicationSlot->candidate_restart_valid != InvalidXLogRecPtr)
	{
		bool		updated_xmin = false;
		bool		updated_restart = false;

		SpinLockAcquire(&MyReplicationSlot->mutex);

		/* 防回退：确认值只前进，完整理由见散文与 CreateDecodingContext 的同款处理 */
		if (lsn > MyReplicationSlot->data.confirmed_flush)
			MyReplicationSlot->data.confirmed_flush = lsn;
```

`if (lsn > ...)` 这一行就是**单调水床的闸门**：确认值只前进、不后退。源码注释解释了为什么必须这样——客户端可能确认一个它「没活可干」所以没持久化记住的 LSN，重启后只能把旧位置再发一遍；发布端直接忽略，否则已复制过的变更会被再次发出。

### 3.2 确认从哪里来：订阅端反馈是主路径

流式复制的主路径是订阅端的 apply worker 周期性汇报。`send_feedback`（`src/backend/replication/logical/worker.c:send_feedback`）按 `wal_receiver_status_interval`（默认 10 秒）节流，把当前消费位置打包成反馈消息：

```c
// src/backend/replication/logical/worker.c:3890-3925（节选，省略了取 flush 位置与防回退的细节）
	if (!force && wal_receiver_status_interval <= 0)
		return;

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

发布端 walsender 收到反馈消息后，在 `ProcessStandbyReplyMessage`（`src/backend/replication/walsender.c:ProcessStandbyReplyMessage`）末尾按槽类型分派：

```c
// src/backend/replication/walsender.c:2549-2558（节选，注释压成中文提示）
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

1. **SQL 消费**：`pg_logical_slot_get_changes`（`confirm = true` 的那对函数）消费完直接确认（`src/backend/replication/logical/logicalfuncs.c:pg_logical_slot_get_changes`）：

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

2. **槽推进 API**：`pg_replication_slot_advance` 对逻辑槽走 `LogicalSlotAdvanceAndCheckSnapState`（`src/backend/replication/logical/logical.c:LogicalSlotAdvanceAndCheckSnapState`），解码到目标位置后确认 `moveto`（`logical.c:LogicalSlotAdvanceAndCheckSnapState`）。它头顶的注释把这个 API 和「直接改数字」划清了界限，也是 `restart_lsn` 为什么不能跳变的权威解释：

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

汇聚函数把「有候选」和「没候选」分成两个分支，代价结构完全不同。没候选时（`logical.c:LogicalConfirmReceivedLocation`）**只改内存，连 dirty 标记都不设**：

```c
// src/backend/replication/logical/logical.c:2020-2033（节选，注释压成中文提示）
	else
	{
		SpinLockAcquire(&MyReplicationSlot->mutex);

		/* 同一道防回退闸门：确认值只前进 */
		if (lsn > MyReplicationSlot->data.confirmed_flush)
			MyReplicationSlot->data.confirmed_flush = lsn;

		SpinLockRelease(&MyReplicationSlot->mutex);
	}
}
```

为什么敢这么省？因为 `confirmed_flush` 丢一步的代价只是**重发**：崩溃后槽文件里的旧值让发布端从旧位置重放，消费端按事务去重即可，不丢数据、不出错。反馈频率又高（每 10 秒/订阅者），每次都 fsync 槽文件就太贵了。这个「内存先行、落盘攒批」的设计与 `restart_lsn` 的「提拔即 fsync」形成全文最重要的对比——下一节先看候选怎么来，第 5 节看落盘。

（SQL 消费路径倒是不放心这套攒批：`logicalfuncs.c:pg_logical_slot_get_changes_guts` 在确认之后特意 `ReplicationSlotMarkDirty()`，理由写在注释里——SQL 接口的用户没法自己记进度。）

---

## 4. `restart_lsn` 的推进：解码端只配「提候选」

### 4.1 候选生产的唯一触发器：`RUNNING_XACTS`

`restart_lsn` 的候选由**解码过程**产生，触发器只有一种 WAL 记录：`XLOG_RUNNING_XACTS`（后台每 15 秒左右写一条的全事务快照）。解码端在 `standby_decode`（`src/backend/replication/logical/decode.c:standby_decode`）里认领它：

```c
// src/backend/replication/logical/decode.c:369-373
		case XLOG_RUNNING_XACTS:
			{
				xl_running_xacts *running = (xl_running_xacts *) XLogRecGetData(r);

				SnapBuildProcessRunningXacts(builder, buf->origptr, running);
```

进入 `SnapBuildProcessRunningXacts`（`src/backend/replication/logical/snapbuild.c:SnapBuildProcessRunningXacts`）后先处理快照构建，候选提议在函数尾部，且**只在已一致之后**才做（`snapbuild.c:SnapBuildProcessRunningXacts` 的卫兵语句）：

```c
// src/backend/replication/logical/snapbuild.c:1247-1264（节选，注释压成中文提示）
	txn = ReorderBufferGetOldestTXN(builder->reorder);

	if (txn != NULL && txn->restart_decoding_lsn != InvalidXLogRecPtr)
		LogicalIncreaseRestartDecodingForSlot(lsn, txn->restart_decoding_lsn);

	/* 没有在途事务时，退而复用最后一次序列化快照的位置 */
	else if (txn == NULL &&
			 builder->reorder->current_restart_decoding_lsn != InvalidXLogRecPtr &&
			 builder->last_serialized_snapshot != InvalidXLogRecPtr)
		LogicalIncreaseRestartDecodingForSlot(lsn,
											  builder->last_serialized_snapshot);
```

候选值只有两个可能的来源，都带着「重启后能安全重来」的语义。**来源一：最老在途事务的 `restart_decoding_lsn`**——每个新事务在 reorderbuffer 里建账时，都会记下「事务开始前最后一次把快照序列化到磁盘的位置」：

```c
// src/backend/replication/logical/reorderbuffer.c:707-711
		ent->txn = ReorderBufferAllocTXN(rb);
		ent->txn->xid = xid;
		txn = ent->txn;
		txn->first_lsn = lsn;
		txn->restart_decoding_lsn = rb->current_restart_decoding_lsn;
```

`current_restart_decoding_lsn` 由 `ReorderBufferSetRestartPoint`（`src/backend/replication/logical/reorderbuffer.c:ReorderBufferSetRestartPoint`）维护，赋值点在快照序列化收尾处。

序列化完成后，这个位置就成了「从此处重放可以完整重建该快照」的锚点（`src/backend/replication/logical/snapbuild.c:SnapBuildSerialize`）：

```c
// src/backend/replication/logical/snapbuild.c:1756-1766（节选，注释压成中文提示）
	/* 快照落盘后不再可能丢，记住这个序列化点 */
	builder->last_serialized_snapshot = lsn;

	MemoryContextSwitchTo(old_ctx);

out:
	ReorderBufferSetRestartPoint(builder->reorder,
								 builder->last_serialized_snapshot);
```

这条链解释了 `restart_lsn` 真正的物理含义：**它必须落在一个「磁盘上有完整序列化快照」的位置**——重启解码时从这里读 WAL、恢复这张快照，才能把在途事务的目录可见性判断做对。这也是长事务一直钉住 `restart_lsn` 的原因：只要它还在途，`ReorderBufferGetOldestTXN` 返回的就是它，候选值就停在它建账时的那个序列化点上。

**来源二：没有在途事务时，用最后一次快照序列化位置**（`snapbuild.c:SnapBuildProcessRunningXacts` 的 `else if` 分支）。

同一个函数还顺带推进 `catalog_xmin` 的候选（`snapbuild.c:SnapBuildProcessRunningXacts`，取 reorderbuffer 里最老基础快照的 xmin，否则退到本条记录的 `oldestRunningXid`，调 `logical.c:LogicalIncreaseXminForSlot`）——两对候选总是在同一个触发器里成对提出。

### 4.2 候选怎么登记：四个分支

`LogicalIncreaseRestartDecodingForSlot`（`src/backend/replication/logical/logical.c:LogicalIncreaseRestartDecodingForSlot`）把候选登记进槽结构，逻辑是四分支：

```c
// src/backend/replication/logical/logical.c:1852-1872（节选，注释压成中文提示）
	SpinLockAcquire(&slot->mutex);

	/* don't overwrite if have a newer restart lsn */
	if (restart_lsn <= slot->data.restart_lsn)
	{
		SpinLockRelease(&slot->mutex);
	}

	/* 已确认越过这条 RUNNING_XACTS 的位置，候选当场可用 */
	else if (current_lsn <= slot->data.confirmed_flush)
	{
		slot->candidate_restart_valid = current_lsn;
		slot->candidate_restart_lsn = restart_lsn;
		SpinLockRelease(&slot->mutex);
	}
```

分支一，提议值不比现值新，直接丢弃。分支二最有趣：这条 `RUNNING_XACTS` 记录的位置**已经被客户端确认过了**（典型于重连追赶场景），候选登记完当场转正——函数末尾拿当前 `confirmed_flush` 回调一次汇聚函数，`xmin` 侧的同构逻辑在 `logical.c:LogicalIncreaseXminForSlot`：

```c
// src/backend/replication/logical/logical.c:1908-1910
	/* candidates are already valid with the current flush position, apply */
	if (updated_lsn)
		LogicalConfirmReceivedLocation(slot->data.confirmed_flush);
```

分支三，候选位空闲，登记走人：

```c
// src/backend/replication/logical/logical.c:1874-1888（节选，注释压成中文提示）
	/* 上一次提议还没被应用就不再覆盖，丢掉的值重连后补得回来 */
	else if (slot->candidate_restart_valid == InvalidXLogRecPtr)
	{
		slot->candidate_restart_valid = current_lsn;
		slot->candidate_restart_lsn = restart_lsn;
		SpinLockRelease(&slot->mutex);
	}
```

分支四，候选位**已被占用**——上一次的提议还没等到确认，新提议直接丢弃（`logical.c:LogicalIncreaseRestartDecodingForSlot`，只在 `DEBUG1` 级别留一条 `failed to increase restart lsn: proposed ...`）。

注意这个丢弃不是异常：注释说得清楚，丢掉的提议只是让「下次重连多读一点 WAL」。但它是第 8 节那个经典症状（反馈慢导致 `restart_lsn` 追不上）在源码里的唯一痕迹。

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

`xmin` 对（`candidate_xmin_lsn` / `candidate_catalog_xmin`）在 `logical.c:LogicalConfirmReceivedLocation` 做完全同构的提拔。

到这里，第 1 节的不变式可以验证了：转正条件是 `candidate_restart_valid ≤ lsn`，而 `candidate_restart_lsn`（某个序列化点）**必然小于**提议它的那条记录的位置——所以每次提拔后 `restart_lsn ≤ confirmed_flush` 依然成立，且两者都只增不减。

### 5.2 提拔即落盘

`updated_xmin || updated_restart` 任一为真，立刻走**同步落盘**（`logical.c:LogicalConfirmReceivedLocation`，中间省略了注入点桩代码）：

```c
// src/backend/replication/logical/logical.c:1984-2032（节选，省略了注入点桩与善后，注释压成中文提示）
		/* first write new xmin to disk, so we know what's up after a crash */
		if (updated_xmin || updated_restart)
		{
			……
			ReplicationSlotMarkDirty();
			ReplicationSlotSave();
		}
		……
	else
	{
		SpinLockAcquire(&MyReplicationSlot->mutex);

		/* 同一道防回退闸门：确认值只前进 */
		if (lsn > MyReplicationSlot->data.confirmed_flush)
			MyReplicationSlot->data.confirmed_flush = lsn;

		SpinLockRelease(&MyReplicationSlot->mutex);
	}
```

`ReplicationSlotSave`（`src/backend/replication/slot.c:ReplicationSlotSave`）→ `SaveSlotToPath`（`slot.c:SaveSlotToPath`）：写 `state.tmp` → rename → 三连 fsync，一次完整的原子替换。

顺序是硬约束：`xmin` 注释（`logical.c:LogicalConfirmReceivedLocation`）写明**必须先落盘、再放内存生效值**——崩溃后恢复时 `effective_*` 从落盘值重建，先落盘才能保证「提拔过的保护水位」不会因为崩溃而凭空消失，vacuum 才不会删掉槽还需要的目录行。

提拔的完整时序，从确认进门到影子字段刷新：

```mermaid
sequenceDiagram
    autonumber
    participant C as 汇聚函数
    participant S as 槽内存
    participant F as 槽文件
    C->>S: 确认值过防回退闸门 写进 confirmed_flush
    C->>S: candidate_restart_valid 不大于确认值
    S->>S: restart_lsn 换成候选值 清空候选位
    C->>F: ReplicationSlotMarkDirty 加 ReplicationSlotSave
    F->>F: 写 state.tmp rename 三连 fsync
    F->>S: last_saved_restart_lsn 刷成落盘值
```

为什么 `restart_lsn` 的提拔必须捎带一次 fsync，而 `confirmed_flush` 单独前进不用？方向反了：`confirmed_flush` 丢了只是重发（安全方向），`restart_lsn` **提前**丢才是危险方向——内存新值已让 WAL 清理按新下界执行，槽文件还是旧值的话，崩溃后解码需要的 WAL 就没了。

### 5.3 每次落盘都会记住「上次保存值」

`SaveSlotToPath`（`src/backend/replication/slot.c:SaveSlotToPath`）写完在自旋锁里更新两个影子字段：

```c
// src/backend/replication/slot.c:2478-2483
	SpinLockAcquire(&slot->mutex);
	if (!slot->just_dirtied)
		slot->dirty = false;
	slot->last_saved_confirmed_flush = cp.slotdata.confirmed_flush;
	slot->last_saved_restart_lsn = cp.slotdata.restart_lsn;
	SpinLockRelease(&slot->mutex);
```

这两个值马上派上两个用场。**用场一：WAL 保留按「已落盘」的保守值算。**checkpoint 计算 WAL 删除下界时，持久槽取的是 `min(restart_lsn, last_saved_restart_lsn)`（`src/backend/replication/slot.c:ReplicationSlotsComputeRequiredLSN`）：

```c
// src/backend/replication/slot.c:1265-1280（节选，注释压成中文提示）
		/* 崩溃后 last_saved 与 restart_lsn 之间的段可能还要用，持久槽按下界删 */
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

**用场二：关停 checkpoint 强制补写 `confirmed_flush`。** 平时的 checkpoint 只写带 dirty 标记的槽（`SaveSlotToPath` 开头的 `was_dirty` 判断，`slot.c:SaveSlotToPath`）。

但第 3.4 节说过，纯确认推进不设 dirty——于是关停时专门补一刀（`src/backend/replication/slot.c:CheckPointReplicationSlots`）：

```c
// src/backend/replication/slot.c:2162-2181（节选，注释压成中文提示）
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

现在可以精确回答第 0 节的现象二了：**崩溃重启后 `confirmed_flush_lsn` 回退，回退到的是「最近一次落盘」的值**——可能是最近一次提拔（连带写入）、或上一个 checkpoint（若当时槽是 dirty 的）、或上一次优雅关停。

干净关停几乎不退；崩溃最多退回最后一次提拔/checkpoint，退多少取决于攒批窗口里攒了多少确认。至于 `restart_lsn`，它只在提拔时前进、提拔即落盘，所以崩溃后**从不回退**。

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

walsender 开始流式输出时，读 WAL 的起点不是 `confirmed_flush` 而是 `restart_lsn`（`src/backend/replication/walsender.c:StartLogicalReplication`）：

```c
// src/backend/replication/walsender.c:1524-1532（节选，注释压成中文提示）
	/* Start reading WAL from the oldest required WAL. */
	XLogBeginRead(logical_decoding_ctx->reader,
				  MyReplicationSlot->data.restart_lsn);

	sentPtr = MyReplicationSlot->data.confirmed_flush;
```

起点和「输出起点」是分开的两个值：`sentPtr`（对订阅端宣称的进度）取 `confirmed_flush`，而 WAL 从 `restart_lsn` 读起。

中间夹着的那段 WAL **一条不少地全部解码**，靠跳过规则丢弃，判定入口集中在 `DecodeTXNNeedSkip`，其中 `SnapBuildXactNeedsSkip`（`snapbuild.c:SnapBuildXactNeedsSkip`）按 `ptr < start_decoding_at` 跳过：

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

`start_decoding_at` 就是 `CreateDecodingContext` 里定下的：调用方不给 `start_lsn` 就用 `confirmed_flush`，给了但比它老，会被**静默前推**并留一条 LOG（`logical.c:CreateDecodingContext`）：

```c
// src/backend/replication/logical/logical.c:646-670（节选，注释压成中文提示）
	else if (start_lsn < slot->data.confirmed_flush)
	{
		/* 客户端重发旧确认是常态：静默前推并留一条 LOG，不报错 */
		elog(LOG, "%X/%X has been already streamed, forwarding to %X/%X",
			 LSN_FORMAT_ARGS(start_lsn),
			 LSN_FORMAT_ARGS(slot->data.confirmed_flush));

		start_lsn = slot->data.confirmed_flush;
	}
```

每次重连日志里那对 `Streaming transactions committing after %X/%X, reading WAL from %X/%X`（`logical.c:CreateDecodingContext`）就是把这两个起点打印出来——前半句是 `confirmed_flush`，后半句是 `restart_lsn`，两者差多少，重连就要白读多少 WAL。

SQL 消费（`logicalfuncs.c:pg_logical_slot_get_changes_guts`）和槽推进（`logical.c:LogicalSlotAdvanceAndCheckSnapState`）同样从 `restart_lsn` 起读。

### 6.2 槽推进 API 为什么「必须消化 WAL」

3.3 节引用的那段注释值得单独展开：`pg_replication_slot_advance` 不能只把 `confirmed_flush` 拨到目标位置，因为 `restart_lsn` 的推进依赖解码过程跑完中间的 WAL。

要经历「重放 `RUNNING_XACTS` → 提候选 → 确认 → 提拔」整条流程，新 `restart_lsn` 才会诞生。函数因此以 `fast_forward` 模式把中间的 WAL 真的读一遍（变更不产出，快照与候选照常更新），最后才确认 `moveto`：

```c
// src/backend/replication/logical/logical.c:2256-2274（节选，注释压成中文提示）
		if (ctx->reader->EndRecPtr != InvalidXLogRecPtr)
		{
			LogicalConfirmReceivedLocation(moveto);

			/* SQL 接口的用户没法自己记进度，补一个 dirty 让下次 checkpoint 带走 */
			ReplicationSlotMarkDirty();
		}
```

从参数校验到按槽类型分派，这个 API 的完整判定画成一张图：

```mermaid
flowchart TB
    S["pg_replication_slot_advance"] --> V{"moveto 是有效 LSN？"}
    V -->|否| X1["报错 invalid target WAL LSN"]
    V -->|是| C{"moveto 超过已刷盘位置？<br/>是则先钳位"}
    C -->|否| A["ReplicationSlotAcquire"]
    C -->|是| A
    A --> R{"restart_lsn 无效？"}
    R -->|是| X2["报错 cannot be advanced"]
    R -->|否| M{"moveto 小于本槽下界？"}
    M -->|是| X3["报错 minimum is"]
    M -->|否| T{"槽类型？"}
    T -->|逻辑槽| L["fast_forward 解码到 moveto<br/>确认后补 dirty"]
    T -->|物理槽| P["直接改 restart_lsn<br/>加 MarkDirty"]
```

判定图里的钳位与两道报错：`moveto` 会先被钳到已刷盘位置——主库取 `GetFlushRecPtr`，备库取 `GetXLogReplayRecPtr`；moveto 无效、restart_lsn 无效两道报错分别在其前后（`slotfuncs.c:pg_replication_slot_advance`）。

`minlsn` 的取法与按槽类型分派是判定图的核心——逻辑槽比 `confirmed_flush`，物理槽比 `restart_lsn`（`src/backend/replication/slotfuncs.c:pg_replication_slot_advance`）：

```c
// src/backend/replication/slotfuncs.c:555-576（节选，注释压成中文提示）
	/* 物理槽以 restart_lsn 为下界，逻辑槽以 confirmed_flush 为下界 */
	if (OidIsValid(MyReplicationSlot->data.database))
		minlsn = MyReplicationSlot->data.confirmed_flush;
	else
		minlsn = MyReplicationSlot->data.restart_lsn;

	if (moveto < minlsn)
		ereport(ERROR,
				(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
				 errmsg("cannot advance replication slot to %X/%X, minimum is %X/%X",
						LSN_FORMAT_ARGS(moveto), LSN_FORMAT_ARGS(minlsn))));

	/* Do the actual slot update, depending on the slot type */
	if (OidIsValid(MyReplicationSlot->data.database))
		endlsn = pg_logical_replication_slot_advance(moveto);
	else
		endlsn = pg_physical_replication_slot_advance(moveto);
```

顺带一提对照面：物理槽的推进就真的只是改数字——`startlsn < moveto` 时直接 `data.restart_lsn = moveto` 加 MarkDirty（`src/backend/replication/slotfuncs.c:pg_physical_replication_slot_advance`），因为物理槽的 `restart_lsn` 没有快照语义。

逻辑槽还有一道容易漏的前置：动手解码之前先过 `WaitForStandbyConfirmation`——failover 槽要等 `synchronized_standby_slots` 里的物理备库确认收到 WAL，槽推进与 SQL 消费（`logicalfuncs.c:pg_logical_slot_get_changes_guts`）都卡在这道闸上。

### 6.3 备库同步是第五个写手

PG17 起逻辑槽可以同步到备库（failover 槽），PG18 里这条链在 `src/backend/replication/logical/slotsync.c`。

同步任务 `update_local_synced_slot` 改写备库槽的两个字段，两条路：本地已有对应位置的序列化快照就直接抄远端值；否则走一遍 `LogicalSlotAdvanceAndCheckSnapState`（在 `src/backend/replication/logical/slotsync.c:update_local_synced_slot` 里调用）：

```c
// src/backend/replication/logical/slotsync.c:263-274（节选，注释压成中文提示）
		if (SnapBuildSnapshotExists(remote_slot->restart_lsn))
		{
			/* 本地已有该位置的序列化快照：直接抄远端值，重启可快速到达一致 */
			SpinLockAcquire(&slot->mutex);
			slot->data.restart_lsn = remote_slot->restart_lsn;
			slot->data.confirmed_flush = remote_slot->confirmed_lsn;
			slot->data.catalog_xmin = remote_slot->catalog_xmin;
			SpinLockRelease(&slot->mutex);
```

「快照存在才允许直抄」这个前置条件再次呼应了第 4.1 节的结论：`restart_lsn` 的合法性锚在序列化快照上，没有快照就抄不得。另外注意第 2 节建槽代码里 `CreateInitDecodingContext` 的 `else` 分支（`logical.c:CreateInitDecodingContext`）——同步建槽时远端 `restart_lsn` 直接入槽，走的正是这条口子。

---

## 7. 一次完整的推进周期：把所有参与者排成时间线

假设订阅端正常、主库持续有写入，观察一个典型的推进周期（默认参数，`wal_receiver_status_interval = 10s`，后台 `RUNNING_XACTS` 约 15s 一条）：

1. **T0**：某长事务 X 开始，第一条变更入 reorderbuffer，建账时记下 `restart_decoding_lsn` = 当时的最后序列化点（4.1 节来源一）。
2. **T1**：后台写一条 `RUNNING_XACTS`。解码端提议候选：`candidate_restart_lsn` = X 的序列化点，`candidate_restart_valid` = T1 这条记录的位置（分支三登记）。
3. **T2**：订阅端 apply 完手头事务，下一个反馈周期发出 flush 位置。汇聚函数里 `confirmed_flush` 内存前进；`candidate_restart_valid ≤ lsn` 成立 → `restart_lsn` 转正为 X 的序列化点，**同步 fsync 槽文件**，`last_saved_*` 同步刷新。
4. **T3**：下一个 checkpoint 看到 slot 无 dirty（若期间无提拔），跳过；WAL 删除按下界 `min(restart_lsn, last_saved_restart_lsn)` 执行——此刻两者相等。
5. **T4**：主库崩溃。重启后槽文件里的 `confirmed_flush` 是 T2 那次提拔连带写入的值——若 T2 之后又有确认但没遇到提拔，这部分确认就丢了，订阅端会收到一段重发（去重后无害）；`restart_lsn` 保持 T2 值，不回退。

把步骤 3 的条件反过来看就是症状的来源。若订阅端反馈慢（网络差、interval 调大、apply 阻塞），T1 提的候选迟迟等不到转正条件，下一个 15 秒的 `RUNNING_XACTS` 来时走进分支四被丢弃——`restart_lsn` 原地踏步，`confirmed_flush` 照常前进，裂口拉开。

若长事务 X 一直不提交，候选值本身就被钉在它建账的序列化点，`restart_lsn` 停得更久。两种情况的观测与判别见下一节。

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

**模式一：`restart_lsn` 不动，`confirmed_flush_lsn` 在走。** 裂口持续增大、`wal_status` 变 extended/keepalive。

两类原因：长事务钉住候选值（查 `pg_stat_activity` 里 `xact_start` 最老的事务），或反馈跟不上提议节奏（查 `pg_stat_replication` 的 lag 列与 `wal_receiver_status_interval`）。源码侧分别是候选生产被钉死（4.1 节）与分支四丢弃（4.2 节）。

临时手段是对该槽执行 `pg_replication_slot_advance`——但它要走完整个解码流程（6.2 节），长裂口时本身就慢。

**模式二：两个字段都不动。** 没人确认。`active = f`（消费者掉线）或订阅端停了。此时 `confirmed_flush` 停是显然的；`restart_lsn` 停是必然的——没有确认就永远没有提拔，两个字段被 5.1 节的转正条件绑在同一件事上。

**模式三（别误报）：`confirmed_flush_lsn` 在崩溃后「倒退」。** 这不是数据损坏，是 3.4/5.3 节的攒批窗口，属于设计行为；评估影响时算一下回退窗口里订阅端要重放多少事务即可。

---

## 9. 设计取舍：为什么长成这样

**为什么 `restart_lsn` 要两段式候选，而不是解码端直接改？**「解码端觉得可以重启」和「消费者已经安全越过那个点」是两件事。直接改的话，重连时从新位置重建的解码会漏掉在途事务的更早记录，输出残缺事务。候选加生效条件把两件事解耦，转正时机交给确认方。

**为什么每条 `RUNNING_XACTS` 只提一次候选、且候选位只有一个？** 提拔要 fsync 槽文件，这个成本必须限流。候选位单槽位还顺带实现了背压：确认跟不上提议，新提议直接丢弃（4.2 节分支四），节流做成了结构性质而不是配置项。

**为什么 `confirmed_flush` 敢只改内存？** 方向安全性：它的回退只造成重发（幂等可去重），而它前进频率太高（每反馈周期一次），每次 fsync 会把 walsender 的确认路径拖进磁盘延迟。系统用 `last_saved_confirmed_flush` 加关停强制补写（5.3 节）把风险压到「崩溃时最多退一步」。

**为什么 WAL 保留用 `last_saved_restart_lsn`？** 与上一点同构：删除是危险方向的动作，必须按「崩溃后仍然成立」的值算。内存值和落盘值之间那段 WAL 留着不删，代价只是几 MB 磁盘，删错了是恢复不出来。

一句话收束：**这两个字段是同一个「安全前进」原则在危险程度不同的两个方向上的两种实现——危险方向（restart_lsn）层层设卡、落盘捆绑；安全方向（confirmed_flush）内存疾行、落盘攒批。**

---

## 10. 结尾：带走的产物与下一篇

带走的产物：第 8 节两条排查 SQL、第 5.3 节末尾的推进周期表（可当 checklist 用来对线上现象）、以及一条判别直觉——看 `restart_lsn` 与 `confirmed_flush_lsn` 的裂口在谁身上，就知道该查长事务、查反馈链路还是查消费端。

把这两个字段放回全链路——它们如何与 walsender 的 `sentPtr`、订阅端的 `last_received`、apply 的 origin 反馈联动——看[逻辑复制 LSN 推进全景](./postgresql-logical-replication-lsn-flow/index.html)。

本文候选值的生产细节（快照序列化与恢复）在[snapbuild 深挖](./postgresql-snapbuild-deep-dive/index.html)里有完整展开。理解了「候选→确认→提拔」这条链，那两篇里涉及 `restart_lsn` 的段落就都顺下来了。

至此，L14.1「流式解码与 LSN」这一组走完：前一篇[流式解码](./postgresql-logical-replication-stream-publisher/index.html)讲大事务怎么不落盘直接流出，本文补齐了槽位两个坐标怎么前进。

解码与 LSN 这条线收束，下一组转到订阅端——[Apply Worker：一个进程撑全场](./postgresql-logical-replication-worker-model/index.html)看 launcher 与 apply worker 怎么拉起、看管这条消费链。
