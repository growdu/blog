---
description: "PostgreSQL 18 逻辑复制的数据面全链路：INSERT、UPDATE、DELETE 三类语句在 WAL 记录、解码 change、pgoutput 协议消息、订阅端 apply 四段各自的走法与差异；并讲清事务原子性、顺序保证、快照阻塞与冲突检测四条一致性边界。"
---

# 逻辑复制：DML 数据面全链路

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。一条增量变更从源库 WAL 到订阅端落库的完整路径，以及事务原子性、顺序保证、快照阻塞、冲突检测四条一致性边界，按 PostgreSQL 18.7（REL_18_7）源码锚定 | 2026-12-06 |
| growdu | 2026-12-24 复查重写至深稿基准：按 INSERT/UPDATE/DELETE 三类语句重排证据链，补解码层两种元组的取值条件、pgoutput 动作过滤与行过滤改写、订阅端三条 apply 分支与冲突分级；新增四张图，源码证据扩成 16 个带锚块，全部锚点按 REL_18_7 重核，并修正「origin 冲突会停订阅」一处事实 | 2026-12-24 |

> 本文是「发布端与 walsender」分块的数据面正篇，回答一个问题：INSERT、UPDATE、DELETE 三条语句进了逻辑复制，各自走的是哪条路、差在哪。相关前文：
>
> - [逻辑复制：原理解惑](../逻辑复制解惑.md)——上一篇，「流里为什么没有 DDL」的第一层答案在那篇
> - [行身份：REPLICA IDENTITY FULL 与等值比较](./postgresql-replica-identity-full/index.html)——身份档位与等值比较的纵深在那篇，本文只取它影响三类语句输出形状的部分
> - L15 的[一条 UPDATE 的全库之旅](../../L15-replication-apply/postgresql-logical-replication-one-update-tour/index.html)按站走一条 UPDATE，[事务重组与 ReorderBuffer](./postgresql-logical-replication-reorderbuffer-transaction/index.html)拆事务怎么被拼回——本文不重复这两段，只比三类语句的输出与应用差异

逻辑复制把增量变更发给订阅端时，三类 DML 不是同一个句子的三种拼法。INSERT 在 WAL 里只有新值；UPDATE 是唯一一种新旧两值都可能出现、且两个值各自有独立记录条件的语句；DELETE 只有旧值，没有旧值它连消息都发不出去。到了订阅端，INSERT 不找行直接插，UPDATE 和 DELETE 都要先按行身份定位那一行——而定位失败的后果两类语句也不一样。

本文按 PostgreSQL 18.x（源码 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）讲这条路径，分三段：**解码层**怎么把三类语句拆成 change，**pgoutput** 怎么把它们变三种消息，**订阅端**怎么各走各的 apply 分支。所有 `路径:行号` 锚点都在该源码树里可核。

![](./logical_frame.svg)

边界先说清楚：本文只讲增量 DML。DDL 不在这条路径上；存量同步（COPY）只点到为止；一条语句从执行器到落库的逐站走时是 L15 那篇的领地。整条链先看一眼，三类语句每一段的形状都不同：

```mermaid
flowchart LR
    INS["INSERT<br/>XLOG_HEAP_INSERT<br/>只带新值"] --> DI["DecodeInsert<br/>change 只装 newtuple"]
    UPD["UPDATE<br/>XLOG_HEAP_UPDATE / HOT_UPDATE<br/>新值必带 旧值看身份"] --> DU["DecodeUpdate<br/>newtuple 与 oldtuple 各自独立装"]
    DEL["DELETE<br/>XLOG_HEAP_DELETE<br/>只带旧值"] --> DD["DecodeDelete<br/>change 只装 oldtuple"]
    DI --> WI["logicalrep_write_insert<br/>消息 I + 'N'"]
    DU --> WU["logicalrep_write_update<br/>消息 U + 'K'/'O' + 'N'"]
    DD --> WD["logicalrep_write_delete<br/>消息 D + 'K'/'O'"]
    WI --> AI["apply_handle_insert<br/>不找行 直接插"]
    WU --> AU["apply_handle_update<br/>按身份找行 再改"]
    WD --> AD["apply_handle_delete<br/>按身份找行 再删"]
```

## 发布与订阅：动作集在两端各闸一次

发布端创建 publication，指定发哪些表、发哪些动作：

```sql
CREATE PUBLICATION name
    [ FOR ALL TABLES
      | FOR publication_object [, ... ] ]
    [ WITH ( publication_parameter [= value] [, ... ] ) ]
```

要发的动作由 `PublicationActions` 承载，就四个布尔位 `pubinsert` / `pubupdate` / `pubdelete` / `pubtruncate`，定义在 `pg_publication.h:PublicationActions`。这四个位在 pgoutput 里各闸各的动作——后面会看到 UPDATE 被行过滤改写后，闸的开关跟着动作换位。

订阅端创建 subscription，指向一个或多个 publication，两者是多对多。每个订阅必须用一个逻辑槽记录复制进度（LSN），状态在 `pg_stat_subscription` 视图里。

PG18 创建订阅时 `streaming` 默认为 parallel（`src/backend/commands/subscriptioncmds.c:parse_subscription_options`）。目录中 p 表示允许分配并行进程，t 表示 on，f 表示 off。只有实际产生流式片段后，才会进入流式分派路径。

## 进程全景：链上只有三个常驻者

walsender 在发布端读 WAL、跑解码、调插件；apply worker 在订阅端收消息、落库。中间的调度者是发布端的 replication launcher，按订阅拉起 worker，入口是 `logicalrep_worker_launch()`。

apply worker 的主循环是 `LogicalRepApplyLoop()`（`src/backend/replication/logical/worker.c:LogicalRepApplyLoop`），进程入口是 `ApplyWorkerMain()`（`src/backend/replication/logical/worker.c:ApplyWorkerMain`）。

初次同步时每张表另有一个 tablesync worker，真正执行 COPY 的是 `copy_table()`（`src/backend/replication/logical/tablesync.c:copy_table`），存量数据与增量数据不是一套协议。进程怎么拉起、看管，系列里进程模型那两篇拆过，往下进数据面。

## WAL 与解码层：三类语句拆出三种 change

### WAL 里记的是存储操作，不是 SQL

WAL 里没有「一条 INSERT」这种东西，只有堆的存储操作。INSERT 落成 `XLOG_HEAP_INSERT`，UPDATE 落成 `XLOG_HEAP_UPDATE`（HOT 更新是 `XLOG_HEAP_HOT_UPDATE`，记录布局相同），DELETE 落成 `XLOG_HEAP_DELETE`，各带一个 8 位的 flags 字段说明有没有可解的元组数据。

`ALTER TABLE` 也一样——在 WAL 里是一串系统表的堆变更加一条提交记录，不存在「一条 DDL 记录」，这是原生逻辑复制带不了 DDL 的根。

`wal_level = logical` 下，堆写入把解码需要的元组写进记录：`XLogRegisterData()` 把元组串进 WAL（`xloginsert.c:XLogRegisterData`），开关是 `heap_insert()` 的 `need_tuple_data`（`src/backend/access/heap/heapam.c:heap_multi_insert`）。

变更之外还有一条事务提交记录，由 `RecordTransactionCommit()` 写出（`src/backend/access/transam/xact.c:RecordTransactionCommit`）——只有看到它，解码器才把这批 change 发给下游。

UPDATE 的 flags 定义值得整段看（`heapam_xlog.h:XLH_UPDATE_OLD_ALL_VISIBLE_CLEARED`）：新值一个位，旧值拆成「全行」与「仅键」两个位。`PREFIX/SUFFIX_FROM_OLD` 是同页更新的前缀后缀压缩优化，`need_tuple_data` 为真时它直接关闭，因为解码器要从记录里独自还原完整新元组：

```c
/* src/include/access/heapam_xlog.h:81-95 */
/*
 * xl_heap_update flag values, 8 bits are available.
 */
/* PD_ALL_VISIBLE was cleared */
#define XLH_UPDATE_OLD_ALL_VISIBLE_CLEARED		(1<<0)
/* PD_ALL_VISIBLE was cleared in the 2nd page */
#define XLH_UPDATE_NEW_ALL_VISIBLE_CLEARED		(1<<1)
#define XLH_UPDATE_CONTAINS_OLD_TUPLE			(1<<2)
#define XLH_UPDATE_CONTAINS_OLD_KEY				(1<<3)
#define XLH_UPDATE_CONTAINS_NEW_TUPLE			(1<<4)
#define XLH_UPDATE_PREFIX_FROM_OLD				(1<<5)
#define XLH_UPDATE_SUFFIX_FROM_OLD				(1<<6)

/* convenience macro for checking whether any form of old tuple was logged */
#define XLH_UPDATE_CONTAINS_OLD						\
```

DELETE 的 flags 同构（`src/include/access/heapam_xlog.h:XLH_DELETE_CONTAINS_OLD_TUPLE`）：旧值同样是「全行」与「仅键」两个位。INSERT 最简单，只有「含新元组」一个位（`src/include/access/heapam_xlog.h:XLH_INSERT_LAST_IN_MULTI`）。

### 解码层：flags 变成 change 里的两种元组

解码入口是 `LogicalDecodingProcessRecord()`；heap 记录在 `heap_decode()`（`src/backend/replication/logical/decode.c:heap_decode`）里分派到三个 Decode 函数。

分派前有一道统一的闸：快照还没到 `SNAPBUILD_FULL_SNAPSHOT`（`src/include/replication/snapbuild.h:SNAPBUILD_FULL_SNAPSHOT`）就直接返回，一条变更都不解。

`DecodeInsert()` 的动作很朴素——三道过滤、分配 change、装新元组、入队：

```c
/* src/backend/replication/logical/decode.c:900-951 */
static void
DecodeInsert(LogicalDecodingContext *ctx, XLogRecordBuffer *buf)
{
	Size		datalen;
	char	   *tupledata;
	Size		tuplelen;
	XLogReaderState *r = buf->record;
	xl_heap_insert *xlrec;
	ReorderBufferChange *change;
	RelFileLocator target_locator;

	xlrec = (xl_heap_insert *) XLogRecGetData(r);

	/*
	 * Ignore insert records without new tuples (this does happen when
	 * raw_heap_insert marks the TOAST record as HEAP_INSERT_NO_LOGICAL).
	 */
	if (!(xlrec->flags & XLH_INSERT_CONTAINS_NEW_TUPLE))
		return;

	/* only interested in our database */
	XLogRecGetBlockTag(r, 0, &target_locator, NULL, NULL);
	if (target_locator.dbOid != ctx->slot->data.database)
		return;

	/* output plugin doesn't look for this origin, no need to queue */
	if (FilterByOrigin(ctx, XLogRecGetOrigin(r)))
		return;

	change = ReorderBufferAllocChange(ctx->reorder);
	if (!(xlrec->flags & XLH_INSERT_IS_SPECULATIVE))
		change->action = REORDER_BUFFER_CHANGE_INSERT;
	else
		change->action = REORDER_BUFFER_CHANGE_INTERNAL_SPEC_INSERT;
	change->origin_id = XLogRecGetOrigin(r);

	memcpy(&change->data.tp.rlocator, &target_locator, sizeof(RelFileLocator));

	tupledata = XLogRecGetBlockData(r, 0, &datalen);
	tuplelen = datalen - SizeOfHeapHeader;

	change->data.tp.newtuple =
		ReorderBufferAllocTupleBuf(ctx->reorder, tuplelen);

	DecodeXLogTuple(tupledata, datalen, change->data.tp.newtuple);

	change->data.tp.clear_toast_afterwards = true;

	ReorderBufferQueueChange(ctx->reorder, XLogRecGetXid(r), buf->origptr,
							 change,
							 xlrec->flags & XLH_INSERT_ON_TOAST_RELATION);
}
```

三道过滤各管一件事：`XLH_INSERT_CONTAINS_NEW_TUPLE` 决定这条记录有没有可解码的新值（TOAST 中间态的记录没有）；`dbOid` 决定是不是本 slot 所属的库；`FilterByOrigin()` 决定这个 origin 的变更发不发——第三道是双向复制不成环的关键。

`DecodeUpdate()` 是三类里唯一装两种元组的。新值分支与 INSERT 同构，旧值分支单独一个 flag 判定：

```c
/* src/backend/replication/logical/decode.c:999-1019 */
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

	change->data.tp.clear_toast_afterwards = true;

	ReorderBufferQueueChange(ctx->reorder, XLogRecGetXid(r), buf->origptr,
							 change, false);
}
```

两个 flag 相互独立，所以 change 可能只有 newtuple（键列没动，旧值没记），可能两者都有（FULL 档，或键列被改），不可能只有 oldtuple——UPDATE 恒带新值。

`DecodeDelete()` 相反，新值分支根本不存在。注意那个 `XLH_DELETE_IS_SUPER`：超取删除转成 `REORDER_BUFFER_CHANGE_INTERNAL_SPEC_ABORT`，那是 speculative insertion 的取消信号，不是给下游的数据：

```c
/* src/backend/replication/logical/decode.c:1047-1075 */
	if (xlrec->flags & XLH_DELETE_IS_SUPER)
		change->action = REORDER_BUFFER_CHANGE_INTERNAL_SPEC_ABORT;
	else
		change->action = REORDER_BUFFER_CHANGE_DELETE;

	change->origin_id = XLogRecGetOrigin(r);

	memcpy(&change->data.tp.rlocator, &target_locator, sizeof(RelFileLocator));

	/* old primary key stored */
	if (xlrec->flags & XLH_DELETE_CONTAINS_OLD)
	{
		Size		datalen = XLogRecGetDataLen(r) - SizeOfHeapDelete;
		Size		tuplelen = datalen - SizeOfHeapHeader;

		Assert(XLogRecGetDataLen(r) > (SizeOfHeapDelete + SizeOfHeapHeader));

		change->data.tp.oldtuple =
			ReorderBufferAllocTupleBuf(ctx->reorder, tuplelen);

		DecodeXLogTuple((char *) xlrec + SizeOfHeapDelete,
						datalen, change->data.tp.oldtuple);
	}

	change->data.tp.clear_toast_afterwards = true;

	ReorderBufferQueueChange(ctx->reorder, XLogRecGetXid(r), buf->origptr,
							 change, false);
}
```

change 里没有列信息，只有元组字节与表的物理定位符。列名、类型、身份列全靠解码时读系统表还原——这是快照必须存在的理由。

快照怎么构建，SnapBuild 两篇深挖文拆过：`SnapBuildBuildSnapshot()`（`src/backend/replication/logical/snapbuild.c:SnapBuildBuildSnapshot`）拿 RUNNING_XACTS 拼 MVCC 快照。

驱动它的是 `SnapBuildProcessRunningXacts()`（`src/backend/replication/logical/snapbuild.c:SnapBuildProcessRunningXacts`），由 WAL 里的 RUNNING_XACTS 记录触发。

每个事务还会领一个 base 快照（`ReorderBufferSetBaseSnapshot()`，`src/backend/replication/logical/reorderbuffer.c:ReorderBufferSetBaseSnapshot`），同一事务内 DDL 与 DML 混排的可见性靠 combo CID 处理。

攒 change 的是 ReorderBuffer：同一事务的记录按 LSN 顺序拼成事务对象，commit 到了再经 `ReorderBufferProcessTXN()`（`src/backend/replication/logical/reorderbuffer.c:ReorderBufferProcessTXN`）整体吐给插件。它的内存配额与 spill 分界在系列专题里，本文不进。

### 旧值记多少：REPLICA IDENTITY 的档位

UPDATE 和 DELETE 的旧值记录收敛到同一个函数 `ExtractReplicaIdentity()`（`src/backend/access/heap/heapam.c:ExtractReplicaIdentity`）。它的接口注释把三类语句的差异说尽了：

```c
/* src/backend/access/heap/heapam.c:9426-9441 */
/*
 * Build a heap tuple representing the configured REPLICA IDENTITY to represent
 * the old tuple in an UPDATE or DELETE.
 *
 * Returns NULL if there's no need to log an identity or if there's no suitable
 * key defined.
 *
 * Pass key_required true if any replica identity columns changed value, or if
 * any of them have any external data.  Delete must always pass true.
 *
 * *copy is set to true if the returned tuple is a modified copy rather than
 * the same tuple that was passed in.
 */
static HeapTuple
ExtractReplicaIdentity(Relation relation, HeapTuple tp, bool key_required,
					   bool *copy)
```

三个要点：`NOTHING` 档直接返回 NULL，什么都不记；`FULL` 档返回整行，TOAST 大字段打平内联；`DEFAULT` 与 `INDEX` 档只投影身份列，但还要看 `key_required`——UPDATE 精确计算，DELETE 恒传 true。

UPDATE 侧的计算在 `heap_update()` 里：身份列被改了，或身份列里有外部存储，才记旧值：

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

这份精确有个直接后果：UPDATE 没动键列时 WAL 里没有旧值，change 里也就没有 oldtuple。订阅端收到这种 UPDATE 拿什么定位行？协议层与 apply 层各有一手，后面两节接住。旧值的「全行还是仅键」在写记录时定档：

```c
/* src/backend/access/heap/heapam.c:9209-9219 */
	if (need_tuple_data)
	{
		xlrec.flags |= XLH_UPDATE_CONTAINS_NEW_TUPLE;
		if (old_key_tuple)
		{
			if (reln->rd_rel->relreplident == REPLICA_IDENTITY_FULL)
				xlrec.flags |= XLH_UPDATE_CONTAINS_OLD_TUPLE;
			else
				xlrec.flags |= XLH_UPDATE_CONTAINS_OLD_KEY;
		}
	}
```

DELETE 侧没有计算：删除必须带定位依据，`heap_delete()` 恒传 `key_required = true`（`src/backend/access/heap/heapam.c:heap_delete`）。唯一让它返回 NULL 的路径是身份位图为空——表没主键也没身份索引。这样的 DELETE 在发布端就发不出去，下一节 pgoutput 的闸门会看到。

语句类型、档位、key_required 三个变量收拢成一张分支图：

```mermaid
flowchart TB
    RI{"ExtractReplicaIdentity<br/>按 relreplident 分档"} -->|"FULL 'f'"| FULL["整行旧值打平进 WAL<br/>UPDATE 与 DELETE 都记"]
    RI -->|"NOTHING 'n'"| NOTHING["返回 NULL<br/>UPDATE 无旧值 DELETE 发不出"]
    RI -->|"DEFAULT 'd' 或 INDEX 'i'"| KR{"key_required?"}
    KR -->|"DELETE：恒 true"| KEY["投影身份列<br/>其余列置 NULL"]
    KR -->|"UPDATE：键列被改或有外部存储"| KEY
    KR -->|"UPDATE：键列没动"| NONE["返回 NULL<br/>订阅端拿新元组当搜索元组"]
    KEY --> KEYMSG["协议带 'K'<br/>FULL 档带 'O'"]
    FULL --> FULLMSG["协议带 'O'"]
```

## pgoutput：动作过滤、行过滤改写与三种消息

change 攒够一个事务后，output plugin 才开始把它变字节。解码器不直接调插件回调，先过一层 wrapper 补齐 error context 与 write_location，再进 `ctx->callbacks.change_cb`（`src/backend/replication/logical/logical.c:change_cb_wrapper`）。

插件接口定义在 `src/include/replication/output_plugin.h:OutputPluginCallbacks`。逻辑复制用的是内置插件 pgoutput，它的 `pgoutput_change()`（`src/backend/replication/pgoutput/pgoutput.c:pgoutput_change`）对三类动作各有一道闸：

```c
/* src/backend/replication/pgoutput/pgoutput.c:1511-1535 */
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
```

INSERT 和 UPDATE 只看 publication 的动作开关；DELETE 多一条硬规则——没有旧元组就直接不发。这条规则接住了上一节留的尾巴：身份位图为空的表，DELETE 在这里静默丢弃，日志里只有 DEBUG1 一条。

真正让 UPDATE 特殊的是行过滤。publication 带 WHERE 子句时，INSERT 只看新元组，DELETE 只看旧元组，UPDATE 两个都看，而且可能被改写成别的动作：

```c
/* src/backend/replication/pgoutput/pgoutput.c:1441-1465 */
	/*
	 * Case 2: if the old tuple doesn't satisfy the row filter but the new
	 * tuple does, transform the UPDATE into INSERT.
	 *
	 * Use the newly transformed tuple that must contain the column values for
	 * all the replica identity columns. This is required to ensure that the
	 * while inserting the tuple in the downstream node, we have all the
	 * required column values.
	 */
	if (!old_matched && new_matched)
	{
		*action = REORDER_BUFFER_CHANGE_INSERT;

		if (tmp_new_slot)
			*new_slot_ptr = tmp_new_slot;
	}

	/*
	 * Case 3: if the old tuple satisfies the row filter but the new tuple
	 * doesn't, transform the UPDATE into DELETE.
	 *
	 * This transformation does not require another tuple. The Old tuple will
	 * be used for DELETE.
	 */
	else if (old_matched && !new_matched)
```

四种组合收拢成一条规则：行的进出穿过过滤边界时，UPDATE 被拆成 INSERT 或 DELETE，避免订阅端留下一行过滤器外状态的死数据——代码注释给的理由很实在：那行留在订阅端就没人再动它，下次同键插入会撞出约束冲突。

改写之后动作就换了名字：改写成 INSERT 的 UPDATE 按 INSERT 编码，闸的却是 `pubinsert` 位——这就是「动作集在两端各闸一次」的另一半。UPDATE 的消息构造在 `logicalrep_write_update()`（`src/backend/replication/logical/proto.c:logicalrep_write_update`）。

三种消息的字节构成是本篇的对照核心。INSERT 最短，一个 `'N'` 带新元组：

```c
/* src/backend/replication/logical/proto.c:402-420 */
void
logicalrep_write_insert(StringInfo out, TransactionId xid, Relation rel,
						TupleTableSlot *newslot, bool binary,
						Bitmapset *columns,
						PublishGencolsType include_gencols_type)
{
	pq_sendbyte(out, LOGICAL_REP_MSG_INSERT);

	/* transaction ID (if not valid, we're not streaming) */
	if (TransactionIdIsValid(xid))
		pq_sendint32(out, xid);

	/* use Oid as relation identifier */
	pq_sendint32(out, RelationGetRelid(rel));

	pq_sendbyte(out, 'N');		/* new tuple follows */
	logicalrep_write_tuple(out, rel, newslot, binary, columns,
						   include_gencols_type);
}
```

UPDATE 是唯一带可选旧元组的，`'O'` 与 `'K'` 的分岔直接对应上一节的档位分支：

```c
/* src/backend/replication/logical/proto.c:455-481 */
	pq_sendbyte(out, LOGICAL_REP_MSG_UPDATE);

	Assert(rel->rd_rel->relreplident == REPLICA_IDENTITY_DEFAULT ||
		   rel->rd_rel->relreplident == REPLICA_IDENTITY_FULL ||
		   rel->rd_rel->relreplident == REPLICA_IDENTITY_INDEX);

	/* transaction ID (if not valid, we're not streaming) */
	if (TransactionIdIsValid(xid))
		pq_sendint32(out, xid);

	/* use Oid as relation identifier */
	pq_sendint32(out, RelationGetRelid(rel));

	if (oldslot != NULL)
	{
		if (rel->rd_rel->relreplident == REPLICA_IDENTITY_FULL)
			pq_sendbyte(out, 'O');	/* old tuple follows */
		else
			pq_sendbyte(out, 'K');	/* old key follows */
		logicalrep_write_tuple(out, rel, oldslot, binary, columns,
							   include_gencols_type);
	}

	pq_sendbyte(out, 'N');		/* new tuple follows */
	logicalrep_write_tuple(out, rel, newslot, binary, columns,
						   include_gencols_type);
}
```

FULL 档发整行旧值（'O'），DEFAULT/INDEX 档只发身份列（'K'）。DELETE 同构——FULL 发 'O'，否则发 'K'，没有 'N' 段（`proto.c:logicalrep_write_delete`）。所以 **UPDATE 消息只有三种形状：K+N、O+N、只 N**；DELETE 只有 K、O 两种。

列还有「未变」标记：UPDATE 没动的大字段只留外部指针，发布端只发 `'u'`（`src/backend/replication/logical/proto.c:logicalrep_write_tuple`）。

INSERT 不会有 'u'，它的 TOAST 值由 `ReorderBufferToastReplace()`（`src/backend/replication/logical/reorderbuffer.c:ReorderBufferToastReplace`）重组完整。

协议里传的是关系 OID，不是表名；订阅端靠先到的 `LOGICAL_REP_MSG_RELATION` 消息建立「远端 OID → 列名/类型/身份列」的映射（`src/backend/replication/logical/relation.c:logicalrep_rel_open`）。schema 不一致不报错——订阅端按本地列序解码，解出来的是错位的列值。

## 订阅端：三条 apply 分支、三种失败面

订阅端按消息首字节分派，`apply_dispatch()`（`src/backend/replication/logical/worker.c:apply_dispatch`）把 I 交给 `apply_handle_insert()`，U 交给 `apply_handle_update()`，D 交给 `apply_handle_delete()`，T 交给 truncate，R 是关系映射。

通用逻辑消息（`pg_logical_emit_message` 发出的 `LOGICAL_REP_MSG_MESSAGE`）能走通解码和输出，但进分派后什么都不做——第三方方案想把 DDL 编进消息流，就得在订阅端另做一条执行路径，指望不上原生 apply worker。

### INSERT：不找行，撞上才算冲突

`apply_handle_insert()` 没有定位这一步：远端元组装进 slot、缺省列由 `slot_fill_defaults()` 补齐，直接进 `ExecSimpleRelationInsert()`；分区表改走 `apply_handle_tuple_routing()` 路由到叶子。

INSERT 的冲突是**事后检测**：先插，建索引时才发现唯一约束撞了。检测点在 `ExecSimpleRelationInsert()`（`src/backend/executor/execReplication.c:ExecSimpleRelationInsert`）里：

```c
/* src/backend/executor/execReplication.c:687-704 */
		/*
		 * Checks the conflict indexes to fetch the conflicting local row and
		 * reports the conflict. We perform this check here, instead of
		 * performing an additional index scan before the actual insertion and
		 * reporting the conflict if any conflicting rows are found. This is
		 * to avoid the overhead of executing the extra scan for each INSERT
		 * operation, even when no conflict arises, which could introduce
		 * significant overhead to replication, particularly in cases where
		 * conflicts are rare.
		 *
		 * XXX OTOH, this could lead to clean-up effort for dead tuples added
		 * in heap and index in case of conflicts. But as conflicts shouldn't
		 * be a frequent thing so we preferred to save the performance
		 * overhead of extra scan before each insertion.
		 */
		if (conflict)
			CheckAndReportConflict(resultRelInfo, estate, CT_INSERT_EXISTS,
								   recheckIndexes, NULL, slot);
```

注释把设计说得很直白：不为每次插入先做一遍索引扫描，冲突少的时候这笔开销不值得。撞上之后报 `insert_exists`，ERROR 级，apply worker 停止，等人工处理。

### UPDATE：先找行，找不到只记账

`apply_handle_update()`（`src/backend/replication/logical/worker.c:apply_handle_update`）先读消息、开本地表，然后处理一个 INSERT 没有的问题——搜索元组用哪个：

```c
/* src/backend/replication/logical/worker.c:2650-2654 */
	/* Build the search tuple. */
	oldctx = MemoryContextSwitchTo(GetPerTupleMemoryContext(estate));
	slot_store_data(remoteslot, rel,
					has_oldtup ? &oldtup : &newtup);
	MemoryContextSwitchTo(oldctx);
```

旧元组有就用旧的；没有就退而用新元组。能这么退，是因为「没记旧值」的唯一场景是键列没被改——新元组里身份列的值和旧值相同。FULL 档永远有旧元组，这条退化路径只在 DEFAULT/INDEX 档键列未动时发生。

执行前还有一道 UPDATE/DELETE 共用的闸 `check_relation_updatable()`（`src/backend/replication/logical/worker.c:check_relation_updatable`）：本地表既没有身份索引也没有主键、发布端又不是 FULL 档时直接报错。INSERT 不过这道闸。

找行走 `FindReplTupleInLocalRel()`（`src/backend/replication/logical/worker.c:FindReplTupleInLocalRel`）：有身份索引或主键走索引扫，否则顺序扫：

```c
/* src/backend/replication/logical/worker.c:2988-2997 */
		found = RelationFindReplTupleByIndexExt(localrel, localidxoid,
												relmapentry->idxisreplident,
												LockTupleExclusive,
												remoteslot, *localslot);
	}
	else
		found = RelationFindReplTupleSeq(localrel, LockTupleExclusive,
										 remoteslot, *localslot);

	return found;
```

找到之后的分支看 origin：本地那行的提交 origin 与本订阅不同，先报 `update_origin_differs`（LOG 级），然后照常更新——**判定依据是 origin 不同，不是值不同**，这是双向复制不自打架的机制。找不到则记 `update_missing` 后跳过：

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

两处都是 LOG 不是 ERROR：官方文档明确说 UPDATE/DELETE 的行缺失算冲突但不报错、直接跳过（`doc/src/sgml/logical-replication.sgml`）。订阅端与发布端就此分叉，靠行数比对才能发现。

### DELETE：只有找行，没有新值

`apply_handle_delete()` 与 UPDATE 骨架相同，两处差别：搜索元组只用旧元组（协议里 DELETE 只有 K/O 没有 N）；找到后执行 `ExecSimpleRelationDelete()`，找不到记 `delete_missing` 后跳过。

origin 差异的判定与 UPDATE 同一套：`GetTupleTransactionInfo()` 读本地行的提交 origin（`src/backend/replication/logical/worker.c:apply_handle_delete_internal`）。

三类语句的 apply 分支收拢成一张图：

```mermaid
flowchart TB
    MSG{"apply_dispatch<br/>按消息首字节分派"} -->|"I"| INS["apply_handle_insert<br/>补缺省列 直接插"]
    MSG -->|"U"| UPD["apply_handle_update<br/>搜索元组 = 旧元组 或 新元组"]
    MSG -->|"D"| DEL["apply_handle_delete<br/>搜索元组 = 旧元组"]
    UPD --> GATE["check_relation_updatable<br/>无身份且非 FULL 直接报错"]
    DEL --> GATE
    GATE --> FOUND{"FindReplTupleInLocalRel<br/>索引扫 或 顺序扫"}
    FOUND -->|"找到"| ORIG{"本地行 origin<br/>与本订阅相同?"}
    ORIG -->|"不同"| LOGC["LOG 一条 origin 差异<br/>照常执行"]
    ORIG -->|"相同"| DOU["ExecSimpleRelationUpdate<br/>或 ExecSimpleRelationDelete"]
    FOUND -->|"没找到"| MISS["LOG 一条 missing<br/>跳过 不中断"]
    INS --> CONFLICT{"唯一索引撞了?"}
    CONFLICT -->|"是"| STOP["insert_exists<br/>apply worker 报错停止"]
    CONFLICT -->|"否"| DONE["落库"]
```

### 分区表上多一层路由

分区父表上的三类语句先走 `apply_handle_tuple_routing()` 路由到叶子。差别又一次出现在 UPDATE：改完的元组若不再满足当前叶子约束，要从旧分区搬去新分区——发布端一次 UPDATE 在订阅端变成删一处、插一处的组合动作。分区时序是系列分区两篇的领地，本文不进。

### 冲突按类型分级

七种冲突类型收在 `src/include/replication/conflict.h` 的 `ConflictType` 枚举里（`src/include/replication/conflict.h:CT_INSERT_EXISTS`），三类 DML 各领两到三个。

级别两档：唯一约束类（insert_exists / update_exists / multiple_unique_conflicts）走 ERROR 停订阅，行缺失与 origin 差异类只记 LOG——撞约束是 UPDATE 更新后的新值才可能撞出来的失败面，INSERT/DELETE 没有。

| 类型 | 触发条件 | 级别与后果 |
| --- | --- | --- |
| insert_exists | 要插入的行撞上本地已有行 | ERROR，订阅停止 |
| update_exists | 更新后的新值违反本地唯一约束 | ERROR，订阅停止 |
| multiple_unique_conflicts | 一次变更同时撞多个唯一约束 | ERROR，订阅停止 |
| update_origin_differs | 要更新的行被别的 origin 改过 | LOG，照常更新 |
| update_missing | 要更新的行在本地不存在 | LOG，跳过 |
| delete_origin_differs | 要删的行被别的 origin 改过 | LOG，照常删除 |
| delete_missing | 要删的行在本地不存在 | LOG，跳过 |

上报统一走 `ReportApplyConflict()`（`src/backend/replication/logical/conflict.c:ReportApplyConflict`）：

```c
/* src/backend/replication/logical/conflict.c:102-131 */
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

PG 18 的现状：冲突被检测并计数（`pg_stat_subscription_stats` 的 `conflicts_detected`），没有自动跳过或覆盖的策略参数——`CREATE SUBSCRIPTION` 里没有 on_conflict 选项。撞 ERROR 的订阅要人工介入；LOG 级的冲突靠日志和计数发现。

常被误解的一点：origin 不同的冲突不停止订阅，只记一条日志就继续 apply。

## 四条一致性边界

链走完了，回到横跨三类语句的四条边界。它们都是这条链的推论，不是额外的保证；第四条（冲突）已经在 apply 一节按类型拆开，这里只收前三条。

### 原子性与顺序：三类语句共同的部分

订阅端**整事务 apply**：收到 BEGIN 开本地事务，收到 COMMIT 才提交。INSERT、UPDATE、DELETE 混在同一个源事务里，在订阅端同生共死——源端回滚，三类语句一起消失；源端提交，一批 change 要么全进要么全不进。

代价是可见性延迟：源端事务跑十分钟，订阅端就十分钟看不到这批数据。streaming 模式下原子性还在、实现变了——change 先落订阅端临时文件，COMMIT 才 apply，ABORT 就把文件扔掉。

解码内存超 `logical_decoding_work_mem`（默认 64MB，`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`）触发 spill 或 stream，检查点在 `ReorderBufferCheckMemoryLimit()`。

顺序按提交顺序保留，而且是**提交顺序不是语句顺序**：两个并发事务改同一行，谁后 commit 谁说了算，与谁先发出语句无关。

并行 apply 会打破跨表顺序——parallel apply worker 按流并行（`LogicalParallelApplyLoop()`，`src/backend/replication/logical/applyparallelworker.c:LogicalParallelApplyLoop`），同表内仍保序，跨表可能乱。

### 快照与长事务：与语句类型无关的卡点

slot 的 `catalog_xmin` 一旦顶到在跑事务的位置，vacuum 就不能回收那些事务改过的旧版本行。三类语句谁遇上都一样：一个忘提交的长事务让 slot 的 horizon 卡死，系统表和用户表的膨胀停不下来。这是逻辑复制最常见的事故形态：

```sql
-- 发布端：xmin/catalog_xmin 长期不动 + wal_status 告警 = 长事务卡住，去 pg_stat_activity 找 xact_start 最老的一条
SELECT slot_name, xmin, catalog_xmin, restart_lsn, confirmed_flush_lsn, wal_status
FROM pg_replication_slots WHERE slot_type = 'logical';
```

## 怎么观察三类语句

### 用 SQL 接口直接看解码结果

`pg_logical_slot_peek_changes()` 看不消费，`pg_logical_slot_get_changes()`（`src/backend/replication/logical/logicalfuncs.c:pg_logical_slot_get_changes`）看并消费。

两者共享实现 `pg_logical_slot_get_changes_guts()`（`src/backend/replication/logical/logicalfuncs.c:pg_logical_slot_get_changes_guts`），靠 confirm 参数区分：

```sql
-- 发布端：peek 反复看，get 会推进 slot
SELECT * FROM pg_logical_slot_peek_changes('my_slot', NULL, NULL);
```

排查时用 peek：同一 slot 反复查，输出应当完全一样；每查一次就变，说明误用了 get——slot 已被推进，订阅端要丢数据。这是排查「数据莫名少一段」的第一站。

WAL 层用 `pg_waldump -s <lsn> -n 20` 看：`rmgr: Heap` 的三类记录加 `rmgr: Transaction` 的 COMMIT 才是完整的一条变更，只有 Heap 没有 Transaction 说明事务没提交、下游收不到。

### 用 test_decoding 分层定位

test_decoding 输出的是解码器看到的 change，比 pgoutput 少一层协议封装（插件本体在 `contrib/test_decoding/test_decoding.c:pg_decode_change`）：

```sql
SELECT plugin FROM pg_create_logical_replication_slot('debug_slot', 'test_decoding');
SELECT * FROM pg_logical_slot_peek_changes('debug_slot', NULL, NULL);
```

test_decoding 能看到而 pgoutput 看不到，问题在 publication 过滤或动作配置，不在 WAL。

### apply 端两个视图

```sql
-- 订阅端。统计按订阅累计，多行 worker 可能重复显示同一计数。
SELECT w.subname, w.worker_type, w.pid, w.received_lsn,
       w.last_msg_receipt_time, e.apply_error_count, e.stats_reset
FROM pg_stat_subscription w
LEFT JOIN pg_stat_subscription_stats e USING (subid);
```

## 取舍与代价

三类语句的差异最终折算成两种代价。逻辑复制与物理复制之间：物理复制传页，DDL 自动跟随、延迟低，但不能按表按动作过滤；逻辑复制传行，三类动作可独立开关（`publish = 'insert'` 就只发 INSERT），代价是 UPDATE/DELETE 的行定位全押在身份档位上。

streaming 与非 streaming 之间：非 streaming 简单直观，大事务顶爆内存配额；streaming 解开瓶颈，订阅端多一层临时文件、abort 的事务白做。双向复制靠 origin 机制不成环，代价是冲突检测从异常变成日常。

## 坑与校验清单

1. UPDATE/DELETE 报「logical replication target relation ... has neither REPLICA IDENTITY index nor PRIMARY KEY」时，先查 `pg_class.relreplident`（`SELECT relname, relreplident FROM pg_class WHERE relname = 't';`，'d'=default 'f'=full 'i'=index 'n'=nothing）。

2. DELETE 无声消失，先查身份位图：没主键没身份索引的表，DELETE 在 pgoutput 的旧值闸门被静默丢弃，日志里只有 DEBUG1 一条。
3. 数据分叉但不报错，查 update_missing 与 delete_missing 的日志和冲突计数——行缺失是跳过，不是报错。
4. 订阅端别做本地写入。本地写的行 origin 与复制流不同，下一轮 UPDATE 就会报 origin 差异冲突。

## 速查表与下一篇

| 语句 | 发布端 WAL | change 内容 | 协议消息 | 订阅端动作 | 失败面 |
| --- | --- | --- | --- | --- | --- |
| INSERT | `XLOG_HEAP_INSERT`，恒带新值 | 只有 newtuple | I + 'N' | 不找行，补缺省列直接插 | 撞唯一约束：ERROR 停订阅 |
| UPDATE | `XLOG_HEAP_UPDATE` 或 HOT_UPDATE，新值恒带，旧值看档位与 key_required | newtuple 必有，oldtuple 可无 | U + 'K' 或 'O' + 'N'；键列未动时只有 'N' | updatable 闸 → 按身份找行 → 改 | 行缺失与 origin 差异：LOG 继续；撞唯一约束：ERROR 停订阅；无身份：发布端就报不出 |
| DELETE | `XLOG_HEAP_DELETE`，恒带旧值（键或全行） | 只有 oldtuple | D + 'K' 或 'O' | 按身份找行 → 删 | 行缺失与 origin 差异：LOG 继续；无身份：发布端静默丢弃 |
| TRUNCATE | `XLOG_HEAP_TRUNCATE`，不带行数据 | 只有 relid 列表 | T + relid 列表 | 整表截断 | 与行身份无关 |

一句话收拢：三类 DML 是三种不同的产物——**INSERT 自足，UPDATE 可退化，DELETE 依赖身份**。下一篇看分区表怎么在这条链上再叠一层：路由到哪个叶子、UPDATE 搬分区怎么变成删加插的组合——见[分区表：逻辑复制的全链路](./postgresql-logical-replication-with-partitioned-tables/index.html)。

# reference

1. http://mysql.taobao.org/monthly/2025/03/01/
2. PostgreSQL 18 源码 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`
3. PostgreSQL 官方文档 `logical-replication.sgml`、`logicaldecoding.sgml`（随源码 `doc/src/sgml/`）
