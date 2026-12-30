---
description: "逻辑复制里的 DDL 难题：PostgreSQL 原生逻辑复制只复制 DML 不复制 DDL。本文对照 PG 18 源码讲清协议为什么没有 DDL 消息、订阅端为什么必须先手工建 schema，以及 pglogical、PolarDB、openGauss 各方案怎么补这块。"
---
# DDL 同步：协议里为什么没有 DDL

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。逻辑复制为什么不带 DDL：协议消息枚举、输出插件回调、is_publishable_class、订阅端按名开表四层证据；pglogical、PolarDB、openGauss 三种补法；订阅端手工建 schema 与加列顺序的运维走法 | 2026-03-06 |
| growdu | 2026-12-24 复查重写至深稿基准：四层断点逐层贴源码原文（消息枚举、协议版本、RELATION 与 INSERT 消息写法、rmgr 清单、DecodeInsert、失效消息、catalog 快照边界、插件分派、按名开表、缺列报错、message 死路、openGauss 协议），新增协议谱系图、三层断点图、方案路线图与 message 时序图，收尾落断点速查表；修正消息类型计数（19 个）与 attrmap 按列名映射的旧说法 | 2026-12-24 |

> 本文是独立合集 L6「DDL 同步与扩展设计」的第 1 篇，钉「协议与发布端为什么没有 DDL 的位置」。下一篇[《逻辑解码：输出插件够不着 DDL》](逻辑解码支持DDL/index.md)钉「原生解码侧为什么够不着」；再往后[《DDL 同步：一条最小侵入的实现链路》](pg15逻辑复制支持DDL.md)讲接口层到 apply worker 的完整设计。锚点句法 `src/...:行号` 以 REL_18_7（commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`，树内已核）为准；openGauss 一节锚的是 openGauss-server 树，另行标注。

## 先辨认两种看起来很像的消息

[切换两端加列顺序](/labs/logical-replication/#schema)。在发布端给订单加一个可空的 note 列。假定发布所有列，订阅端的新列也能接受 NULL。

| 先做什么 | 接着观察什么 | 能得出什么结论 |
| --- | --- | --- |
| 只在发布端 ADD COLUMN | 在订阅端查看表结构 | 新列没有自动出现 |
| 发布端再写一行带 note 的数据 | 看订阅端日志中的 missing replicated column | 新的关系描述到达了，目标表还缺列 |
| 先在订阅端加兼容列，再改发布端并写入 | 在订阅端读回 note | 映射成功，应用进程可继续写行 |

在[协议实验](./逻辑复制源码分析.md)中，第一次收到的 R 消息告诉订阅端如何解释后面的 I。把报文里的表名、列名和类型列出来，再问一个问题，能据此还原列默认值、检查约束、索引和依赖对象吗？这些信息超出了关系描述的用途。源码可对读 `logicalrep_write_rel` 和 `logicalrep_report_missing_or_gen_attrs`。

本例只讨论新增可空列。修改类型、改名、删除列之前，要把尚未回放的旧格式消息也纳入迁移计划。扩展实现的评估方法见[第三方 DDL 实验](./pglogical支持DDL搭建教程.md)。

一条 `ALTER TABLE` 在发布端执行成功，订阅端的同名表纹丝不动——DML 早就复制过去了，DDL 却没有任何效果。这是逻辑复制最常被问到的第一个问题。

本文针对 PostgreSQL 18.x（源码 `REL_18_7`）回答：**原生逻辑复制为什么不传 DDL，断点在哪几层？** 结论先给：订阅端的 schema 必须由你自己保证。这不是某一行代码的疏漏，而是四层设计共同决定的——协议消息集合里没有 DDL、WAL 里没有「DDL 记录」这一类、DDL 的痕迹落在不可发布的系统目录上、订阅端按名字找本地表。

读者起点：你已经知道逻辑复制的两层结构（发布端 walsender 过输出插件出流，订阅端 apply worker 消费），现在要搞清 DDL 缺位的准确位置、每层的源码证据，以及外围方案各自从哪一层动手。本文只讲「为什么没有」；「怎么把 DDL 加回来」在组内后面的几篇里展开。

## 协议层：19 个消息类型里没有 DDL

逻辑复制的 wire protocol 把全部消息类型定义在 `src/include/replication/logicalproto.h:57` 的 `LogicalRepMsgType` 里，一字节一个类型，一共 19 个成员：

```c
/* src/include/replication/logicalproto.h:57-78 */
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

`INSERT` / `UPDATE` / `DELETE` / `TRUNCATE` 是数据变更，`RELATION` / `TYPE` 是随行元数据，`M` 是逻辑消息，剩下的是事务边界、两阶段与流式提交的框架消息。没有任何一个成员代表「建表」「加列」「改类型」。

### RELATION 消息不是 schema 同步

`LOGICAL_REP_MSG_RELATION` 常被误解成「表结构跟着 DML 走」。它只是给订阅端定位目标表用的描述，看 `logicalrep_write_rel`（`src/backend/replication/logical/proto.c:667`）往流里写了什么：

```c
/* src/backend/replication/logical/proto.c:667-692 */
logicalrep_write_rel(StringInfo out, TransactionId xid, Relation rel,
					 Bitmapset *columns,
					 PublishGencolsType include_gencols_type)
{
	char	   *relname;

	pq_sendbyte(out, LOGICAL_REP_MSG_RELATION);

	/* transaction ID (if not valid, we're not streaming) */
	if (TransactionIdIsValid(xid))
		pq_sendint32(out, xid);

	/* use Oid as relation identifier */
	pq_sendint32(out, RelationGetRelid(rel));

	/* send qualified relation name */
	logicalrep_write_namespace(out, RelationGetNamespace(rel));
	relname = RelationGetRelationName(rel);
	pq_sendstring(out, relname);

	/* send replica identity */
	pq_sendbyte(out, rel->rd_rel->relreplident);

	/* send the attribute info */
	logicalrep_write_attrs(out, rel, columns, include_gencols_type);
}
```

发出去的是 relation id、schema 名、表名、replica identity 和列清单。没有一条 SQL，没有一个类型定义语句——它是 DML 的随行件，不是 schema 变更。

而且它只在一条 DML 即将外发时才跟着发：`maybe_send_schema`（`src/backend/replication/pgoutput/pgoutput.c:725`）由 `pgoutput_change` 在确认这条 change 要发之后调用（`src/backend/replication/pgoutput/pgoutput.c:1604`）。

没有 DML，就没有 RELATION。

### 版本演进里也没有 DDL 的位置

协议升过四个版本，每次升版都是加特性。版本常量定在 `src/include/replication/logicalproto.h:40` 到 `src/include/replication/logicalproto.h:45`：v1 基础行复制，v2 加流式提交，v3 加两阶段事务，v4 加并行流式。四个版本没有一次给 DDL 加过消息类型，19 个成员就是这套协议对「什么能上线」的全部表达：

```mermaid
flowchart TB
    ROOT["LogicalRepMsgType：19 个成员，一字节一个类型"]
    ROOT --> G1["事务与行变更"]
    ROOT --> G2["元数据与逻辑消息"]
    ROOT --> G3["流式与两阶段，v2 v3 起出现"]
    G1 --> N1["B C O：事务边界"]
    G1 --> N2["I U D T：行变更"]
    G2 --> N3["R RELATION"]
    G2 --> N4["Y TYPE"]
    G2 --> N5["M MESSAGE"]
    G3 --> N6["S E c A：流式提交"]
    G3 --> N7["b P K r p：PREPARE 族"]
    ROOT -.-> AB["DDL 消息：集合里没有这个成员"]
```

对照地看一条 INSERT 消息：`logicalrep_write_insert`（`src/backend/replication/logical/proto.c:403`）写出去的就是「目标表 relation id + 一行数据的列值」。协议的全部表达能力止步于此——它能描述一行数据变成什么样，描述不了「表本身变成什么样」。

## 解码层：WAL 里没有「DDL 记录」这一类

协议没有 DDL 的位置，是因为解码器的输出里本来就没有 DDL。逻辑解码的入口按 WAL 记录的 resource manager 派发（`src/backend/replication/logical/decode.c:113`）：

```c
/* src/backend/replication/logical/decode.c:113-122 */
	rmgr = GetRmgr(XLogRecGetRmid(record));

	if (rmgr.rm_decode != NULL)
		rmgr.rm_decode(ctx, &buf);
	else
	{
		/* just deal with xid, and done */
		ReorderBufferProcessXid(ctx->reorder, XLogRecGetXid(record),
								buf.origptr);
	}
```

哪些 rmgr 实现了 `rm_decode`，清单写在 `src/include/access/rmgrlist.h:28` 起：

```c
/* src/include/access/rmgrlist.h:28-38 */
PG_RMGR(RM_XLOG_ID, "XLOG", xlog_redo, xlog_desc, xlog_identify, NULL, NULL, NULL, xlog_decode)
PG_RMGR(RM_XACT_ID, "Transaction", xact_redo, xact_desc, xact_identify, NULL, NULL, NULL, xact_decode)
PG_RMGR(RM_SMGR_ID, "Storage", smgr_redo, smgr_desc, smgr_identify, NULL, NULL, NULL, NULL)
PG_RMGR(RM_CLOG_ID, "CLOG", clog_redo, clog_desc, clog_identify, NULL, NULL, NULL, NULL)
PG_RMGR(RM_DBASE_ID, "Database", dbase_redo, dbase_desc, dbase_identify, NULL, NULL, NULL, NULL)
PG_RMGR(RM_TBLSPC_ID, "Tablespace", tblspc_redo, tblspc_desc, tblspc_identify, NULL, NULL, NULL, NULL)
PG_RMGR(RM_MULTIXACT_ID, "MultiXact", multixact_redo, multixact_desc, multixact_identify, NULL, NULL, NULL, NULL)
PG_RMGR(RM_RELMAP_ID, "RelMap", relmap_redo, relmap_desc, relmap_identify, NULL, NULL, NULL, NULL)
PG_RMGR(RM_STANDBY_ID, "Standby", standby_redo, standby_desc, standby_identify, NULL, NULL, NULL, standby_decode)
PG_RMGR(RM_HEAP2_ID, "Heap2", heap2_redo, heap2_desc, heap2_identify, NULL, NULL, heap_mask, heap2_decode)
PG_RMGR(RM_HEAP_ID, "Heap", heap_redo, heap_desc, heap_identify, NULL, NULL, heap_mask, heap_decode)
```

末列是 `rm_decode`。实现它的只有 XLOG、Transaction、Standby、Heap2、Heap 五个，外加 `src/include/access/rmgrlist.h:49` 的 LogicalMessage。

注意 Database、Tablespace、RelMap 这几个专管结构对象的 rmgr，decode 一栏全是 NULL——`CREATE DATABASE`、`CREATE TABLESPACE` 这类 DDL 在解码器眼里是不可见的。

### CREATE TABLE 落进 WAL 之后是什么

DDL 执行时确实写 WAL，但写的不是语句。`CREATE TABLE` 的 WAL 内容是：往 `pg_class` 插一行的 heap insert、往 `pg_attribute` 插若干行，外加一条提交记录。

解码侧把 heap insert 还原成 change 的代码在 `DecodeInsert`（`src/backend/replication/logical/decode.c:901`）：

```c
/* src/backend/replication/logical/decode.c:920-951 */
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

一条往 `pg_class` 插行的 WAL 记录，解出来就是一个 `action` 为 `REORDER_BUFFER_CHANGE_INSERT` 的普通 change，目标 locator 指向 `pg_class`。解码器不知道这条 insert 的「语义」是建表——它只看见一行数据进了某张表。

change 的类型全集定义在 `src/include/replication/reorderbuffer.h:51` 的 `ReorderBufferChangeType`：INSERT、UPDATE、DELETE、MESSAGE、INVALIDATION、TRUNCATE 加几个内部类型，没有 DDL 成员。

### 提交记录里带的是失效消息，不是语句

DDL 事务提交时，提交记录会携带共享失效消息（`src/backend/access/transam/xact.c:5887` 起：`nmsgs > 0` 或开了逻辑解码信息就写 dbinfo 与失效消息）。解码侧在 `xact_decode` 里认出 `XLOG_XACT_INVALIDATIONS`：

```c
/* src/backend/replication/logical/decode.c:281-309 */
		case XLOG_XACT_INVALIDATIONS:
			{
				TransactionId xid;
				xl_xact_invals *invals;

				xid = XLogRecGetXid(r);
				invals = (xl_xact_invals *) XLogRecGetData(r);

				/*
				 * Execute the invalidations for xid-less transactions,
				 * otherwise, accumulate them so that they can be processed at
				 * the commit time.
				 */
				if (TransactionIdIsValid(xid))
				{
					if (!ctx->fast_forward)
						ReorderBufferAddInvalidations(reorder, xid,
													  buf->origptr,
													  invals->nmsgs,
													  invals->msgs);
					ReorderBufferXidSetCatalogChanges(ctx->reorder, xid,
													  buf->origptr);
				}
				else if (!ctx->fast_forward)
					ReorderBufferImmediateInvalidation(ctx->reorder,
													   invals->nmsgs,
													   invals->msgs);

				break;
```

失效消息进 reorderbuffer，同时把这个事务标记成「动过 catalog」。注意这条通路传递的是「哪些缓存作废了」，不是「执行了什么语句」——订阅端拿不到任何可执行的 DDL。

### DDL 语句本体为什么不进 WAL

到这里自然有个问题：WAL 是物理日志，为什么不干脆把 SQL 文本记一笔？`snapbuild.c` 的头注释把这条边界说得很透（`src/backend/replication/logical/snapbuild.c:40`）：

```c
/* src/backend/replication/logical/snapbuild.c:40-53 */
 * One complexity of doing this is that to e.g. handle mixed DDL/DML
 * transactions we need Snapshots that see intermediate versions of the
 * catalog in a transaction. During normal operation this is achieved by using
 * CommandIds/cmin/cmax. The problem with that however is that for space
 * efficiency reasons, the cmin and cmax are not included in WAL records. We
 * cannot read the cmin/cmax from the tuple itself, either, because it is
 * reset on crash recovery. Even if we could, we could not decode combocids
 * which are only tracked in the original backend's memory. To work around
 * that, heapam writes an extra WAL record (XLOG_HEAP2_NEW_CID) every time a
 * catalog row is modified, which includes the cmin and cmax of the
 * tuple. During decoding, we insert the ctid->(cmin,cmax) mappings into the
 * reorder buffer, and use them at visibility checks instead of the cmin/cmax
 * on the tuple itself. Check the reorderbuffer.c's comment above
 * ResolveCminCmaxDuringDecoding() for details.
```

连 catalog 行的 cmin/cmax 都因为体积考虑不进 WAL，要靠 heapam 额外补一条 `XLOG_HEAP2_NEW_CID` 才能解码；语句文本更没有资格进这个记录模型。解码器重建的是「系统目录在那一刻的状态」，靠 catalog 行变更加历史快照拼出来——DDL 的语义只存在于目录的新状态里，WAL 里只有「把目录从旧状态推到新状态的那几行」。

所以「把语句放进复制流」从 WAL 的记录模型上就不成立。想传 DDL，得有人在语句层面重新捕获一次，再另找通道送出去——这正是组内后面几篇做的事。

## 发布层：目录行变更在插件入口被拦下

解码器其实会把 catalog 行变更当成普通 heap insert 解出来。把它们挡掉的是发布环节。`is_publishable_class`（`src/backend/catalog/pg_publication.c:134`）：

```c
/* src/backend/catalog/pg_publication.c:134-142 */
static bool
is_publishable_class(Oid relid, Form_pg_class reltuple)
{
	return (reltuple->relkind == RELKIND_RELATION ||
			reltuple->relkind == RELKIND_PARTITIONED_TABLE) &&
		!IsCatalogRelationOid(relid) &&
		reltuple->relpersistence == RELPERSISTENCE_PERMANENT &&
		relid >= FirstNormalObjectId;
}
```

`!IsCatalogRelationOid(relid)` 这一条把系统目录整个排除在外；`relkind` 只认普通表和分区表，视图、物化视图、索引也一起出局。

插件入口再补一道。`pgoutput_change`（`src/backend/replication/pgoutput/pgoutput.c:1482`）进来先调 `is_publishable_relation()`，过了这道再按 change 类型分派：

```c
/* src/backend/replication/pgoutput/pgoutput.c:1510-1538 */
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

switch 的 default 分支是 `Assert(false)`。插件作者写分派时能想到的 change 只有行级增删改——不是他们漏了 DDL，是 reorderbuffer 递过来的类型集合里本来就没有 DDL。四层至此闭合：DDL 写系统目录，目录不可发布，change 集合里没有别的形态，消息集合里没有位置。

## 订阅端：按名字找表，找不到就停

就算前三层都假设放开了，订阅端还有一道硬门槛。apply worker 拿到一条 DML 后，要靠远端名字开本地表——`logicalrep_rel_open`（`src/backend/replication/logical/relation.c:349`）在缓存失效后重建映射，走的是这一段：

```c
/* src/backend/replication/logical/relation.c:414-428 */
		/* Try to find and lock the relation by name. */
		relid = RangeVarGetRelid(makeRangeVar(remoterel->nspname,
											  remoterel->relname, -1),
								 lockmode, true);
		if (!OidIsValid(relid))
			ereport(ERROR,
					(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
					 errmsg("logical replication target relation \"%s.%s\" does not exist",
							remoterel->nspname, remoterel->relname)));
		entry->localrel = table_open(relid, NoLock);
		entry->localreloid = relid;

		/* Check that the relation can be replicated into. */
		CheckSubscriptionTargetRel(entry->localreloid,
								   remoterel->nspname, remoterel->relname);
```

`makeRangeVar(remoterel->nspname, remoterel->relname, -1)`——按 schema 名加表名找，不按 OID 找。跨库对不上 OID，按名字找是唯一可行的办法。

找不到就报 `logical replication target relation "public.t1" does not exist`，整条复制流停在这条 DML 上。这就是「订阅端必须先建好 schema」最直接的证据。

列的映射也在这条路径上完成。`src/backend/replication/logical/relation.c:209` 的 `logicalrep_rel_att_by_name` 按列名逐个对：

```c
/* src/backend/replication/logical/relation.c:440-468 */
		/* check and report missing attrs, if any */
		missingatts = bms_add_range(NULL, 0, remoterel->natts - 1);
		for (i = 0; i < desc->natts; i++)
		{
			int			attnum;
			Form_pg_attribute attr = TupleDescAttr(desc, i);

			if (attr->attisdropped)
			{
				entry->attrmap->attnums[i] = -1;
				continue;
			}

			attnum = logicalrep_rel_att_by_name(remoterel,
												NameStr(attr->attname));

			entry->attrmap->attnums[i] = attnum;
			if (attnum >= 0)
			{
				/* Remember which subscriber columns are generated. */
				if (attr->attgenerated)
					generatedattrs = bms_add_member(generatedattrs, attnum);

				missingatts = bms_del_member(missingatts, attnum);
			}
		}

		logicalrep_report_missing_or_gen_attrs(remoterel, missingatts,
											   generatedattrs);
```

映射建完立刻查缺列，缺了直接报错（`src/backend/replication/logical/relation.c:254`）：

```c
/* src/backend/replication/logical/relation.c:254-268 */
static void
logicalrep_report_missing_or_gen_attrs(LogicalRepRelation *remoterel,
									   Bitmapset *missingatts,
									   Bitmapset *generatedatts)
{
	if (!bms_is_empty(missingatts))
		ereport(ERROR,
				errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
				errmsg_plural("logical replication target relation \"%s.%s\" is missing replicated column: %s",
							  "logical replication target relation \"%s.%s\" is missing replicated columns: %s",
							  bms_num_members(missingatts),
							  remoterel->nspname,
							  remoterel->relname,
							  logicalrep_get_attrs_str(remoterel,
													   missingatts)));
```

这里修正初稿的一个说法：attrmap 不是按列序号建的，是按列名建的；订阅端缺列不会静默写错，而是报 `is missing replicated columns` 停下来。真正要人工盯的是类型漂移（两边同名列类型不同时 apply 的转换行为）和 generated column 不兼容——后者由同一个函数一并报错。

## 顺带一提：pg_logical_emit_message 在原生订阅端是死的

很多人第一反应是「用 `pg_logical_emit_message()` 把 DDL 文本塞进 WAL」。消息确实能进 WAL——`src/include/access/rmgrlist.h:49` 的 LogicalMessage 是唯一带 `logicalmsg_decode` 的非存储类 rmgr——也确实能顺着协议走到订阅端。

但 apply worker 收到 `LOGICAL_REP_MSG_MESSAGE` 时的处理是：

```c
/* src/backend/replication/logical/worker.c:3457-3464 */
		case LOGICAL_REP_MSG_MESSAGE:

			/*
			 * Logical replication does not use generic logical messages yet.
			 * Although, it could be used by other applications that use this
			 * output plugin.
			 */
			break;
```

直接 `break`，什么都不做。注释自己承认：原生逻辑复制还没用上通用逻辑消息，它只对 `pg_logical_slot_get_changes()` 这类外部消费者（Debezium、自研同步工具）有意义。整条 message 通路走一遍是这样：

```mermaid
sequenceDiagram
    participant S as 发布端会话
    participant W as WAL 与解码
    participant A as 订阅端 apply worker
    S->>S: pg_logical_emit_message 把文本写进 WAL
    S->>W: rmgr LogicalMessage，logicalmsg_decode 解出
    W->>A: LOGICAL_REP_MSG_MESSAGE，字节 M
    Note over A: worker.c 分派只接行变更与事务边界
    A->>A: case LOGICAL_REP_MSG_MESSAGE 后直接 break
```

## 断点全图

四层连起来看：

```mermaid
flowchart TB
    W["WAL：ALTER TABLE 变成 catalog 行变更加失效消息"]
    W --> D["解码：heap change 与 invalidation"]
    D --> RB["ReorderBufferChange：INSERT 目标 pg_class"]
    RB --> P{"is_publishable_relation"}
    P --> STOP["pg_class 是系统目录，入口直接 return"]
    STOP --> B1["断点一：目录行变更不出插件"]
    P --> OK["用户表行变更：走 INSERT 与 UPDATE 消息"]
    OK --> SUB["订阅端正常 apply"]
    B1 --> B2["断点二：19 个协议消息没有 DDL 的位置"]
    B2 --> B3["断点三：订阅端按名字找表，找不到就停"]
    SUB --> B3
```

每一层都「有理由」没有 DDL：WAL 的记录模型里没有语句，解码的 change 集合里没有类型，发布的白名单不含系统目录，协议的消息集合里没有成员，订阅端的执行入口按名字等一张已经存在的表。任何一层单独放开都传不过去——想在某一层动手加 DDL，必须同时处理相邻两层怎么接，这是组内后面几篇设计实现时的主要约束。

## 社区与下游方案怎么补

既然原生四层全断，外围方案就得挑一层动手。常见三条路线，动手位置各不相同：

```mermaid
flowchart LR
    SUB["原生：不动任何一层"] --> S1["DDL 走独立变更流程"]
    S1 --> S2["订阅端先手工执行，顺序人工保证"]
    POL["PolarDB：动解码层"] --> P1["解码器识别 DDL 并产出事件"]
    P1 --> P2["下游工具不改协议直接消费"]
    PGL["pglogical：动插件与协议"] --> G1["自有协议加 DDL 消息"]
    G1 --> G2["订阅端自建 apply 执行 DDL"]
    GAU["openGauss：协议不动"] --> U1["DDL replay 框架独立记录"]
    U1 --> U2["订阅端按序回放"]
```

### pglogical：换掉整个输出插件

pglogical 不复用 `pgoutput`，自带一套输出插件与订阅端实现，把 DDL 作为独立消息类型加进自己的协议。

代价是两端都得装 pglogical 扩展（发布端 `pglogical.create_node()`，订阅端 `pglogical.create_subscription()`），不能再用原生 `CREATE PUBLICATION` / `CREATE SUBSCRIPTION`。

好处是 DDL 跟着复制流走，DDL 与 DML 的先后顺序由它统一保证。坑在于两端版本必须严格对齐，且与原生订阅不能混用。

### PolarDB：在解码层加 DDL 解码

PolarDB 的思路是扩展逻辑解码本身——在解码器里识别 DDL 并额外产出 DDL 事件，而不是改复制协议。下游消费者（通常是同步工具）不用改协议就能拿到 DDL 事件。

坏处是它绑死在 PolarDB 自己的内核分支上，PG 社区版本没有对应能力，升版本时要带着这条补丁走。

### openGauss：协议外的 DDL replay 框架

openGauss 的核心解码协议同样没有 DDL 消息。看它 `logicalrep_write_begin` 的写法（`src/gausskernel/storage/replication/logical/proto.cpp:44`）：

```c
/* src/gausskernel/storage/replication/logical/proto.cpp:44-55 */
void logicalrep_write_begin(StringInfo out, ReorderBufferTXN *txn)
{
    pq_sendbyte(out, 'B'); /* BEGIN */

    /* fixed fields */
    pq_sendint64(out, txn->final_lsn);
    pq_sendint64(out, txn->commit_time);
    pq_sendint64(out, txn->xid);
    if (t_thrd.walsender_cxt.isUseSnapshot) {
        pq_sendint64(out, txn->csn);
    }
}
```

与上游逐字同构，多出来的只是 CSN 字段。整个 `proto.cpp` 里 `pq_sendbyte` 发出去的消息头字节，仍然是 B、C、O、I、U、D、T、R、Y、S 这一串，没有 DDL 的位置。它的 DDL 能力走的是协议之外的独立层：先从主库把 DDL 记下来，再在订阅端按序回放。

这类方案的共同难点是顺序。主库先 `ALTER TABLE ADD COLUMN` 再 `INSERT`，订阅端必须先加列再插数据，否则 apply 报列不存在。顺序由谁保证、断了怎么补，是 DDL replay 框架要回答的核心问题。

## 运维实践：订阅端先手工建 schema

原生方案下唯一稳妥的做法，是把 DDL 当成一条独立的变更流程来管。

### 步骤一：发布端建表，照抄一份到订阅端

```sql
-- 发布端
CREATE TABLE public.orders (
    id      bigserial PRIMARY KEY,
    amount numeric(12,2) NOT NULL,
    note   text
);
-- 订阅端：手工建一张结构完全一致的表
CREATE TABLE public.orders (
    id      bigserial PRIMARY KEY,
    amount numeric(12,2) NOT NULL,
    note   text
);
```

关键是列顺序、类型精度、NULL 约束都要一致。订阅端缺一列，apply worker 会报 `is missing replicated columns` 停下来；同名列类型不一致，转换行为靠不住。

### 步骤二：建发布与订阅

```sql
-- 发布端
CREATE PUBLICATION orders_pub FOR TABLE public.orders;
-- 订阅端（表已存在）
CREATE SUBSCRIPTION orders_sub
  CONNECTION 'host=primary port=5432 dbname=app user=repl'
  PUBLICATION orders_pub
  WITH (copy_data = true);
```

`copy_data = true` 会做一次初始全量拷贝，它要求本地表已经存在。选项解析在 `src/backend/commands/subscriptioncmds.c:216`，默认值 `true` 定义在 `src/backend/commands/subscriptioncmds.c:148`。

如果订阅端表已经有数据、只想接增量，用 `WITH (copy_data = false)`。

### 步骤三：加列时的顺序

生产上加列最常见。先在订阅端加列，再在发布端加列：

```sql
-- 订阅端先执行
ALTER TABLE public.orders ADD COLUMN note text;
-- 发布端再执行
ALTER TABLE public.orders ADD COLUMN note text;
```

反过来的话，发布端已经在写 `note` 列，订阅端 apply 时缺列直接报错停流。顺序只能反过来。

### 步骤四：校验

```sql
-- 订阅端：订阅状态与 apply 报错
SELECT subname, subenabled, subslotname FROM pg_subscription;
SELECT * FROM pg_stat_subscription;
SELECT * FROM pg_stat_subscription_stats;
-- 发布端：复制位置推进到哪了
SELECT application_name, state, sent_lsn, replay_lsn FROM pg_stat_replication;
```

`pg_stat_subscription` 的 `latest_end_lsn` 不推进、和发布端 `pg_stat_replication` 的 `replay_lsn` 对不上，就说明 apply 卡住了。

## DDL 分类速查

每类 DDL 都不会复制，差别在「不复制」之后订阅端会发生什么。先过写法，再对照含义。

### 表与模式

```sql
-- 建表：订阅端必须手工建同名表，否则 apply 报 does not exist
CREATE TABLE public.t1 (
    id    integer NOT NULL,
    label text
);
-- 建模式：订阅端必须先有同名 schema，否则按名字开表失败
CREATE SCHEMA app;
-- 改模式名：两边表名对不上，apply 直接停
ALTER SCHEMA app RENAME TO app_old;
-- 删模式：等价于订阅端把相关表全删，之后 DML 全失败
DROP SCHEMA app CASCADE;
```

### 加列、改列、删列

```sql
-- 加列：订阅端先加、发布端后加，反了发布端先写新列、订阅端缺列报错
ALTER TABLE public.t1 ADD COLUMN created_at timestamptz DEFAULT now();
-- 改类型：两边各做一次，apply 端的转换行为不可依赖
ALTER TABLE public.t1 ALTER COLUMN label TYPE varchar(200);
-- 删列：发布端先删、订阅端后删，中间的 DML 会因订阅端缺列停下
ALTER TABLE public.t1 DROP COLUMN note;
```

### 删表

```sql
DROP TABLE public.t1;
```

订阅端对象原样保留。要删得两边各删一次；「发布端删了重建」会让两边对象历史分叉，索引与约束的差异要人工核对。

### 索引与视图

```sql
-- 索引：只是查询加速，订阅端自己建一份即可，通常无影响
CREATE INDEX idx_t1_label ON public.t1 (label);
DROP INDEX public.idx_t1_label;
-- 视图：is_publishable_class 只认普通表与分区表，视图不参与发布
CREATE VIEW public.v1 AS SELECT id, label FROM public.t1;
DROP VIEW public.v1;
```

### 约束

```sql
ALTER TABLE public.t1 ADD CONSTRAINT t1_pkey PRIMARY KEY (id);
ALTER TABLE public.t1
  ADD CONSTRAINT t1_ord_fk FOREIGN KEY (order_id) REFERENCES public.orders(id);
ALTER TABLE public.t1 ADD CONSTRAINT t1_label_uniq UNIQUE (label);
ALTER TABLE public.t1
  ADD CONSTRAINT t1_amount_chk CHECK (amount >= 0);
```

约束本身不复制，但直接影响 DML 能不能落库：

| 约束 | 两边不一致时的表现 |
| --- | --- |
| 主键 | 旧行定位方式不同，UPDATE / DELETE 可能报错或行为不一致 |
| 外键 | 订阅端没有则脏数据不被拦；有则应用顺序可能触发冲突 |
| 唯一 | 出现「发布端成功、订阅端失败」的分裂 |
| 检查 | 订阅端可能把本来合法的 DML 拒掉 |

### DDL 与 DML 的区别

DML 的最小操作单位是行，操作的是数据内容；DDL 操作的是对象与属性，改的是表结构、类型、约束这些定义。放到逻辑复制里，差别变成一个工程问题：DML 有复制流，DDL 没有。所有涉及 DDL 的变更都得外挂一条「手工同步 schema」的流程。

## 取舍与代价

| 方案 | DDL 是否复制 | 代价 | 适用场景 |
| --- | --- | --- | --- |
| 原生逻辑复制 | 否 | 需要自己管 schema 同步 | DDL 极少、schema 稳定的库 |
| pglogical | 是 | 两端都得装扩展，不能混用原生订阅 | 需要 DDL 自动跟随 |
| PolarDB DDL 解码 | 是 | 绑定 PolarDB 内核 | 已在用 PolarDB 的场景 |
| openGauss DDL replay | 是 | 独立框架，要管 DDL/DML 顺序 | 已在用 openGauss 的场景 |
| 逻辑复制 + 手工 DDL | 否 | 流程繁琐，但可控、可审计 | 变更频率低、合规要求高 |

原生逻辑复制加手工 DDL 的最大优势是「没有隐藏行为」：复制流里只有 DML，出问题时的排查路径很短。代价是每次改表都要走两遍。

带 DDL 的方案省事，但把 DDL 的执行从「人看得见的 SQL」变成「复制流里的一条消息」，出错时的排查成本反而更高。选型时先确认三件事：两端版本是否必须对齐、DDL 与 DML 的顺序由谁保证、失败时能不能查到足够的信息。

## 坑与校验清单

1. 以为 `CREATE SUBSCRIPTION` 会把表建出来。不会。它只建 publication 映射和复制槽，不搬 schema。
2. 以为 `RELATION` 消息会同步表结构。不会。它只描述「当前这条 DML 属于哪张表」，见前文 `logicalrep_write_rel` 的消息体。
3. 先在发布端加列、再在订阅端加列。中间窗口里发布端已经在写新列，订阅端 apply 报缺列错误。顺序要反过来。
4. 订阅端缺列不会静默写错——`logicalrep_report_missing_or_gen_attrs` 直接 ERROR。真正难查的是同名列类型漂移与 generated column 不兼容。
5. 以为 `pg_logical_emit_message()` 能传 DDL。原生订阅端收到 `LOGICAL_REP_MSG_MESSAGE` 直接忽略，`worker.c` 的注释写得很清楚。
6. 视图、索引、约束不在发布范围内。`is_publishable_class` 只认普通表和分区表，等价对象得自己建。
7. 两边约束不一致。唯一约束、外键、检查约束直接决定 DML 能不能落库，不一致会出现「一边成功一边失败」。
8. 验证要落到 LSN 上。光看 `pg_stat_subscription` 的 `latest_end_lsn` 不够，要和发布端 `pg_stat_replication` 的 `replay_lsn` 对比，确认复制流在推进。

## 断点速查表：DDL 为什么断在每一层

| 层 | 断点什么 | 源码证据 | 直接后果 |
| --- | --- | --- | --- |
| WAL | 记录模型里没有语句，DDL 只是 catalog 行变更加失效消息 | `src/backend/access/transam/xact.c:5887`、`src/backend/replication/logical/snapbuild.c:40` | 解码侧永远看不到 SQL 文本 |
| 解码 | 实现 `rm_decode` 的 rmgr 不含结构对象类 | `src/include/access/rmgrlist.h:28` | DDL 以普通 heap change 的形态被看见 |
| 发布 | 白名单排除系统目录，插件分派只有行变更 | `src/backend/catalog/pg_publication.c:134`、`src/backend/replication/pgoutput/pgoutput.c:1510` | catalog 行变更在插件入口 return |
| 协议 | 19 个消息成员没有 DDL | `src/include/replication/logicalproto.h:57` | 就算解出来也没有位置放 |
| 订阅端 | 按名字找表，缺列报错 | `src/backend/replication/logical/relation.c:414`、`src/backend/replication/logical/relation.c:254` | schema 靠人工保证，找不到就停流 |

原生逻辑复制不传 DDL，不是没做完，而是五处一致的设计立场：复制流里只放数据，结构变更走变更管理。结论落到运维上就一句话：订阅端的 schema 由你自己负责，建表、加列、改类型、删表、schema 改名，全部两边各做一次，顺序订阅端先行。

理解了「断在哪一层」，下一篇[《逻辑解码：输出插件够不着 DDL》](逻辑解码支持DDL/index.md)就顺下来了：它钉住解码侧为什么够不着 DDL，把回调结构体、change 枚举、apply 分派贴到函数级证据，并逐个拆 pglogical、PolarDB、openGauss 三种绕法。

# reference

 1. https://cloud.tencent.com/developer/article/2339378
 2. https://developer.aliyun.com/article/533987

延伸阅读（本仓库同合集）：

- [ddl同步架构](ddl同步架构.md)
- [pg15逻辑复制支持DDL](pg15逻辑复制支持DDL.md)
- [逻辑解码支持DDL](逻辑解码支持DDL/index.md)
- [postgresql-logical-replication-end-to-end](postgresql-logical-replication-end-to-end/index.md)
- [postgresql-logical-replication-catalog-visibility](postgresql-logical-replication-catalog-visibility/index.md)
