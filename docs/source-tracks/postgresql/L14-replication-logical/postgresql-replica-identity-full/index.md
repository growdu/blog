---
description: "没有主键的表怎么被逻辑复制?本文按 REL_18_7 源码走完行身份的完整链路:REPLICA IDENTITY FULL 把整行旧值打平进 WAL,订阅端拿类型缓存的等值操作符逐列比对找行,再对照 Oracle 的 supplemental logging 与 LOB 回源抓取,看两条产线对同一问题给出的不同答案。"
tldr: "行身份 = 发布端记全旧值 + 订阅端做对等值。RI FULL 用 toast_flatten_tuple 把整行旧值内联进 WAL,协议 'O' 发全行;订阅端 PK/RI 索引、PG 16 起普通索引、否则全表扫,逐列调类型缓存里的 eq_opr_finfo 比对。Oracle redo 只记 LOB 碎片,工具靠 supplemental logging 定位、回源抓取。"
difficulty: 3
---

# 行身份：REPLICA IDENTITY FULL 与等值比较

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,按 REL_18_7 源码拆解行身份的完整链路:发布端旧值记录与 TOAST 打平、协议编码、订阅端找行的三条路、逐列等值比较,并对照 Oracle CLOB/BLOB 在逻辑复制场景的适配 | 2026-12-14 |
| growdu | 2026-12-23 复查重写至深稿基准:补 DDL 落库两笔写与 INDEX 档资格、WAL flag 与 prefix/suffix 优化在 logical 档关闭、行过滤器与列清单对 FULL 的约束、relation 消息的身份字节、订阅端 updatable 闸门、pg_dump 迁移顺序;散文里的 48 个锚点转成源码块证据,配三张图,结尾落四档速查表 | 2026-12-23 |

> 本文是「PostgreSQL 逻辑复制系列」的行身份专题。配套源码版本:PostgreSQL 18.7(REL_18_7,本机 `/work/ai/cwork/postgres-rel18_7`,commit `f5c41f6681c`)。同系列相关前文:
>
> - [逻辑复制：一个事务的完整旅程](./postgresql-logical-replication-end-to-end-flow/index.html)——解码、重组、apply 的全景;本文只取其中「UPDATE/DELETE 怎么认出行」一格做纵深
> - [Apply Worker：与客户端执行差在哪](./postgresql-apply-vs-client-dml/index.html)——apply 执行模型的全景,本文补它第 4.4 节一句带过的「按 replica identity 找行」
> - [TOAST 与内核模块](../../L04-access-heap/postgresql-toast-wal-logical-replication/index.html)——TOAST 在写入侧的行为;本文从逻辑复制的视角再看一次

## 0. 无主键表的删除,订阅端拿什么定位

一张没有主键的日志表,几百 GB,业务不想加主键。它被逻辑复制到订阅端,发布端执行了一条 `DELETE`。订阅端 apply worker 收到删除消息——它拿什么知道该删哪一行?

订阅端没有 SQL,没有 `WHERE id = ...`,协议里只有按列排的值。行定位的全部依据,是发布端在 WAL 里多记的那份「旧行」。这件事归 REPLICA IDENTITY(行身份)管,它是表级属性,落库在 `pg_class.relreplident` 一个字节上。

这一个字节牵动两端。发布端按它决定 WAL 记什么旧值,订阅端按它决定拿什么函数比对、走索引还是全表扫。选 `FULL` 档,发布端把整行旧值(含 TOAST 大字段)打平进 WAL,订阅端逐列调该类型的等值操作符比对。

全文沿两端各走一遍:发布端的 DDL 落库与 WAL 编码,协议字节,订阅端的找行与逐列比较,找不到行时的处理,再对照 Oracle 的 supplemental logging 与 LOB 回源抓取。读完能拿到:四档各自的事件构成、`tuples_equal` 的完整走读、FULL 档配索引的五条判据、大字段表选档的代价清单。

## 1. 身份住在一个字节里:从 DDL 到 pg_class

行身份是表级属性,住在 `pg_class.relreplident`,一个 char(`src/include/catalog/pg_class.h:CATALOG`)。有个容易看错的细节:目录声明里它的默认值是 `'n'`,而普通表实际拿到的是 `'d'`。

`relcache` 在建缓存项时按 relkind 重新分派——普通表、物化视图、分区表给 DEFAULT,系统目录与其他类型给 NOTHING:

```c
// src/backend/utils/cache/relcache.c:3732-3738
	if (!IsCatalogNamespace(relnamespace) &&
		(relkind == RELKIND_RELATION ||
		 relkind == RELKIND_MATVIEW ||
		 relkind == RELKIND_PARTITIONED_TABLE))
		rel->rd_rel->relreplident = REPLICA_IDENTITY_DEFAULT;
	else
		rel->rd_rel->relreplident = REPLICA_IDENTITY_NOTHING;
```

四个取值的定义与注释都在 `pg_class.h` 里。`INDEX` 档的注释里藏着一个边界:索引被删掉之后,这个字符仍然留在 relreplident 里,但语义等同于 `'n'`——身份指向的对象不在了,旧值就什么都不记:

```c
// src/include/catalog/pg_class.h:183-193
#define		  REPLICA_IDENTITY_DEFAULT	'd'
/* no replica identity is logged for this relation */
#define		  REPLICA_IDENTITY_NOTHING	'n'
/* all columns are logged as replica identity */
#define		  REPLICA_IDENTITY_FULL		'f'
/*
 * an explicitly chosen candidate key's columns are used as replica identity.
 * Note this will still be set if the index has been dropped; in that case it
 * has the same meaning as 'n'.
 */
#define		  REPLICA_IDENTITY_INDEX	'i'
```

| 档 | 字符 | 记什么 |
| --- | --- | --- |
| DEFAULT | `'d'` | 主键列(无主键则无旧值) |
| NOTHING | `'n'` | 什么都不记 |
| FULL | `'f'` | 整行 |
| INDEX | `'i'` | 指定唯一索引的列 |

### 1.1 DDL 怎么落库

`ALTER TABLE ... REPLICA IDENTITY` 从语法进 `ATExecReplicaIdentity()`,四种档位在这里分岔(`src/backend/commands/tablecmds.c:ATExecReplicaIdentity`)。

DEFAULT/FULL/NOTHING 三档不做任何检查,各自带 `InvalidOid` 直接调 `relation_mark_replica_identity()` 返回;INDEX 档 fallthrough 去验索引。

INDEX 档的资格检查比 FULL 档(第 5.3 节)严得多,每条资格一个 ereport(`src/backend/commands/tablecmds.c:ATExecReplicaIdentity`)。

必须唯一(AM 支持 `amcanunique` 且 `indisunique`,或 uniqueness + exclusion 的 WITHOUT OVERLAPS 约束);必须 immediate——注释说「Deferred indexes are not guaranteed to be always unique」。剩下两条:不许表达式索引,不许谓词(部分)索引。

键列还必须逐列 NOT NULL,而且 not-null 约束要是已验证的——NOT VALID 的约束过不去,错误里会提示先 `VALIDATE CONSTRAINT`(`src/backend/commands/tablecmds.c:ATExecReplicaIdentity`)。

这组要求与后面 FULL 档的索引资格(不要求唯一、不要求 NOT NULL)形成对照:INDEX 档的身份要凭唯一性担保「索引键相等即同一行」,FULL 档的辅助索引只当缩小候选集的过滤器。两套资格清单是两种语义的直接产物。

真正的落库动作在 `relation_mark_replica_identity()`:`pg_class` 的 relreplident 改一次,`pg_index` 的 indisreplident 翻一遍——指定的那把索引置 true,其余全清(`src/backend/commands/tablecmds.c:relation_mark_replica_identity`):

```c
// src/backend/commands/tablecmds.c:19144-19156
	pg_class = table_open(RelationRelationId, RowExclusiveLock);
	pg_class_tuple = SearchSysCacheCopy1(RELOID,
										 ObjectIdGetDatum(RelationGetRelid(rel)));
	if (!HeapTupleIsValid(pg_class_tuple))
		elog(ERROR, "cache lookup failed for relation \"%s\"",
			 RelationGetRelationName(rel));
	pg_class_form = (Form_pg_class) GETSTRUCT(pg_class_tuple);
	if (pg_class_form->relreplident != ri_type)
	{
		pg_class_form->relreplident = ri_type;
		CatalogTupleUpdate(pg_class, &pg_class_tuple->t_self, pg_class_tuple);
	}
	table_close(pg_class, RowExclusiveLock);
```

indisreplident 有变化时还要 `CacheInvalidateRelcache(rel)` 广播失效——注释写明目的:提交之后所有会话都要在任何 UPDATE/DELETE 前刷新这把身份索引。也就是说,「改身份」不是改一行目录就完事,它要让每条后续写入路径都看到新的身份。

### 1.2 四档从 DDL 到生效的全路径

四档身份的取值、落库与生效分支见下图。INDEX 档多一道索引资格检查,其余三档直达 `relation_mark_replica_identity`;生效侧的三个分支在 `ExtractReplicaIdentity`(第 2 节展开):

```mermaid
flowchart TB
  DDL["ALTER TABLE ... REPLICA IDENTITY ..."] --> EXEC["ATExecReplicaIdentity<br/>tablecmds.c:19218"]
  EXEC -->|"DEFAULT / FULL / NOTHING"| MARK["relation_mark_replica_identity<br/>tablecmds.c:19130"]
  EXEC -->|"INDEX"| V["验索引: 唯一, immediate,<br/>无表达式, 无谓词, 列全 NOT NULL"]
  V --> MARK
  MARK --> PC["pg_class.relreplident<br/>改一个 char"]
  MARK --> PI["pg_index.indisreplident<br/>指定的置 true, 其余清 false"]
  MARK --> INV["CacheInvalidateRelcache<br/>广播 relcache 失效"]
  PC --> HEAP["ExtractReplicaIdentity<br/>heapam.c:9440"]
  HEAP -->|"NOTHING"| N0["旧值 NULL<br/>DELETE 不发布"]
  HEAP -->|"FULL"| F0["整行旧值<br/>TOAST 先打平"]
  HEAP -->|"DEFAULT / INDEX"| K0["键投影<br/>其余列置 NULL"]
  N0 --> P0["协议无旧值段"]
  F0 --> P1["协议 'O' + 全行"]
  K0 --> P2["协议 'K' + 键投影"]
```

## 2. 发布端:ExtractReplicaIdentity 的三个分支

四种取值最终都汇进同一个函数——`ExtractReplicaIdentity()`(`src/backend/access/heap/heapam.c:ExtractReplicaIdentity`)。

它的注释把契约说得很直白:「Build a heap tuple representing the configured REPLICA IDENTITY to represent the old tuple in an UPDATE or DELETE」。

入口先过一道 `RelationIsLogicallyLogged` 闸:unlogged 表、foreign 表、系统目录直接返回 NULL,连身份检查都不做(`src/include/utils/rel.h:RelationIsLogicallyLogged`)。

```c
// src/backend/access/heap/heapam.c:9455-9477
	if (replident == REPLICA_IDENTITY_NOTHING)
		return NULL;

	if (replident == REPLICA_IDENTITY_FULL)
	{
		/*
		 * When logging the entire old tuple, it very well could contain
		 * toasted columns. If so, force them to be inlined.
		 */
		if (HeapTupleHasExternal(tp))
		{
			*copy = true;
			tp = toast_flatten_tuple(tp, desc);

			/* see below */
			Assert(!HeapTupleHeaderIsDatum(tp->t_data));
		}
		return tp;
	}

	/* if the key isn't required and we're only logging the key, we're done */
	if (!key_required)
		return NULL;
```

三个分支三种行为:

- **NOTHING**:直接 `NULL`,旧值根本不进 WAL——DELETE 因此发不出去(第 3.3 节的闸门);
- **FULL**:整行照记,唯一的前置工序是 TOAST 打平(第 4 节);
- **DEFAULT/INDEX**:只记键。要记的话把整行 deform 一遍,键列以外的列全置 NULL,重新 form 出投影元组。

DEFAULT/INDEX 的投影代码里还有一道保险:身份列位图为空时按「不记」处理,注释点明这个场景只可能出现在 DELETE——heap_update 会把 key_required 算准,heap_delete 却恒传 true(`src/backend/access/heap/heapam.c:ExtractReplicaIdentity`):

```c
// src/backend/access/heap/heapam.c:9483-9490
	/*
	 * If there's no defined replica identity columns, treat as !key_required.
	 * (This case should not be reachable from heap_update, since that should
	 * calculate key_required accurately.  But heap_delete just passes
	 * constant true for key_required, so we can hit this case in deletes.)
	 */
	if (bms_is_empty(idattrs))
		return NULL;
```

要记的话,投影是三步:`heap_deform_tuple` 拆开整行,身份位图之外的列全置 NULL(身份列顺手断言非空),再 `heap_form_tuple` 重组(`src/backend/access/heap/heapam.c:ExtractReplicaIdentity`)。

投影完成后还有一次收尾:键列自己若带外部 TOAST 引用,照样打平——注释说这不太常见,因为索引列的尺寸有上限(`src/backend/access/heap/heapam.c:ExtractReplicaIdentity`)。

### 2.1 key_required 的两处取法

`key_required` 在两个调用点的取法不同。DELETE 恒传 true,因为删除必须带定位依据(`src/backend/access/heap/heapam.c:heap_delete`)。UPDATE 传的是精确计算——键列被改了,或键列里有外部存储,才记旧键(`src/backend/access/heap/heapam.c:heap_update`):

```c
// src/backend/access/heap/heapam.c:4161-4171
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

注意 **FULL 档完全无视 `key_required`**——FULL 分支在它之前就 `return` 了。哪怕一条 UPDATE 只改了个备注字段、键一个字节没动,`REPLICA IDENTITY FULL` 表也照样把整行旧值写进 WAL。这是第 8 节对比 Oracle 时「代价」一侧的根源。

顺带一层执行语义:「键列有没有被改」还决定行锁的强度。没动键列拿 `LockTupleNoKeyExclusive`(允许外键检查并发),动了才升 `LockTupleExclusive`(`src/backend/access/heap/heapam.c:heap_update`)。同一个问题在写入路径上就要回答,不只是复制的事。

## 3. WAL 与协议:旧值的编码与传送

### 3.1 WAL flag:全行与键是两种记录

旧值以 `old_key_tuple` 的身份注册进 WAL 记录。DELETE 的 flag 按档位二选一(`src/backend/access/heap/heapam.c:heap_delete`):

```c
// src/backend/access/heap/heapam.c:3173-3179
		if (old_key_tuple != NULL)
		{
			if (relation->rd_rel->relreplident == REPLICA_IDENTITY_FULL)
				xlrec.flags |= XLH_DELETE_CONTAINS_OLD_TUPLE;
			else
				xlrec.flags |= XLH_DELETE_CONTAINS_OLD_KEY;
		}
```

`CONTAINS_OLD_TUPLE`(整行)与 `CONTAINS_OLD_KEY`(键投影)是两种不同的 flag,UPDATE 侧同构(`src/include/access/heapam_xlog.h:XLH_UPDATE_CONTAINS_OLD_TUPLE`,UPDATE 置位在 `src/backend/access/heap/heapam.c:log_heap_update`)。

flag 之后跟着元组本体——去掉元组头的其余字节原样注册(`src/backend/access/heap/heapam.c:heap_delete`)。

UPDATE 还有一笔容易被忽略的账:同页更新的 WAL 本可以只记新旧元组的公共前缀与后缀,把没变的字节省掉。但 `wal_level = logical` 时这个优化被强制关闭,因为逻辑解码要从 WAL 记录里完整读出新元组(`src/backend/access/heap/heapam.c:log_heap_update`):

```c
// src/backend/access/heap/heapam.c:9162-9168
	 * Skip this if we're taking a full-page image of the new page, as we
	 * don't include the new tuple in the WAL record in that case.  Also
	 * disable if wal_level='logical', as logical decoding needs to be able to
	 * read the new tuple in whole from the WAL record alone.
	 */
	if (oldbuf == newbuf && !need_tuple_data &&
		!XLogCheckBufferNeedsBackup(newbuf))
```

所以 FULL 档 UPDATE 的 WAL 放大要从两侧合计:旧值整行(含打平的 TOAST)是身份档带来的;新值整行不做前缀/后缀压缩,是 `wal_level = logical` 带来的。前者由 `relreplident` 决定,后者只要是逻辑复制就有——两笔账常被混为一谈,实际是两个开关。

### 3.2 解码层:FULL 不需要任何特殊处理

`DecodeUpdate()` 按两个 flag 分别取新元组与旧元组(`src/backend/replication/logical/decode.c:DecodeUpdate`)。旧元组从记录数据里解出,「caution, remaining data in record is not aligned」这行注释提醒数据不是对齐的:

```c
// src/backend/replication/logical/decode.c:999-1013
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

DELETE 同构:`XLH_DELETE_CONTAINS_OLD` 命中就解出旧元组(`decode.c:DecodeDelete`)。解码层对 FULL 档没有任何特殊处理——不需要:发布端已经打平,旧元组里没有悬空的 TOAST 指针,不像新元组还要靠 `ReorderBufferToastReplace` 重组 TOAST 分块。

### 3.3 输出插件层:DELETE 的前置闸门

`pgoutput_change()` 里旧元组存在就装进 `old_slot`(`pgoutput_change()`)。DELETE 通道有个前置闸门——旧元组不存在就直接不发(`src/backend/replication/pgoutput/pgoutput.c:pgoutput_change`):

```c
// src/backend/replication/pgoutput/pgoutput.c:1525-1535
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

注释点明这只在「无 replica identity 也允许发 DELETE」时可能。这就是 NOTHING 档(和无主键的 DEFAULT 档)DELETE「静默消失」的代码出处:订阅端连消息都收不到,滞后与对账都无从谈起。

发布端的执行层还有一道更早的闸:`CheckCmdReplicaIdentity()` 在 executor 里拦 UPDATE/DELETE——表发布了这个动作却没有身份,SQL 直接报错。

错误提示 `set REPLICA IDENTITY using ALTER TABLE`(`execReplication.c:CheckCmdReplicaIdentity`,调用点在 `src/backend/executor/execMain.c:CheckValidResultRel`)。发布端「写不进去」与订阅端「收不到消息」是同一件事的两道闸门。

### 3.4 协议字节:'K' 与 'O' 与身份字节

UPDATE/DELETE 消息用单字节区分旧值形态,FULL 档发 `'O'`(old tuple),其余发 `'K'`(old key),新值恒为 `'N'`(`src/backend/replication/logical/proto.c:logicalrep_write_update`):

```c
// src/backend/replication/logical/proto.c:457-478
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
```

协议文档对 `'O'` 的措辞是「仅在表设置了 REPLICA IDENTITY FULL 时出现」(`doc/src/sgml/protocol.sgml`)。DELETE 同构,只发 `'O'` 或 `'K'` 一种旧值(`src/backend/replication/logical/proto.c:logicalrep_write_delete`)。

身份本身也过协议:relation 消息里带一个 relreplident 字节,订阅端由此知道远端是什么档(`src/backend/replication/logical/proto.c:logicalrep_read_rel`)。FULL 档还有个专门的副作用——属性描述里**所有列都打上 replica identity 标记**:

```c
// src/backend/replication/logical/proto.c:945-964
	/* fetch bitmap of REPLICATION IDENTITY attributes */
	replidentfull = (rel->rd_rel->relreplident == REPLICA_IDENTITY_FULL);
	if (!replidentfull)
		idattrs = RelationGetIdentityKeyBitmap(rel);

	/* send the attributes */
	for (i = 0; i < desc->natts; i++)
	{
		Form_pg_attribute att = TupleDescAttr(desc, i);
		uint8		flags = 0;

		if (!logicalrep_should_publish_column(att, columns,
											  include_gencols_type))
			continue;

		/* REPLICA IDENTITY FULL means all columns are sent as part of key. */
		if (replidentfull ||
			bms_is_member(att->attnum - FirstLowInvalidHeapAttributeNumber,
						  idattrs))
			flags |= LOGICALREP_IS_REPLICA_IDENTITY;
```

注释一句话说透:「REPLICA IDENTITY FULL means all columns are sent as part of key」。这些标记汇进订阅端远端关系的 `attkeys` 位图,第 5.1 节的 updatable 判定拿它对账。

三层连起来,FULL 档 UPDATE 的载荷是:`'O'` + 整行旧值(大字段已内联)+ `'N'` + 新值(未变更大列是 `'u'` 标记,第 4.2 节)。FULL 档一条 UPDATE 从写入到送达的完整构成如下:

```mermaid
sequenceDiagram
    participant App as 应用事务
    participant Heap as heap_update
    participant WAL as WAL 记录
    participant Dec as DecodeUpdate
    participant Pg as pgoutput_change
    participant Sub as apply worker

    App->>Heap: UPDATE 改了备注列
    Heap->>Heap: ExtractReplicaIdentity 走 FULL 分支, 无视 key_required
    Heap->>Heap: HeapTupleHasExternal? 调 toast_flatten_tuple
    Heap->>WAL: NEW_TUPLE 整行新值 + OLD_TUPLE 整行旧值
    WAL->>Dec: 解出新元组与旧元组
    Dec->>Pg: REORDER_BUFFER_CHANGE_UPDATE, 两个元组齐备
    Pg->>Pg: 行过滤器: 对旧值与新值各求值一次
    Pg->>Sub: 'O' + 整行旧值 + 'N' + 新值
    Sub->>Sub: slot_store_data 存旧值为搜索元组
    Sub->>Sub: FindReplTupleInLocalRel 找行
```

## 4. TOAST:FULL 档把旧值补成自足的载荷

`REPLICA IDENTITY FULL` 最容易被误解的地方:「旧值进 WAL」听起来只是多写几百字节。真正的代价在 TOAST。FULL 分支调用的 `toast_flatten_tuple()`(`src/backend/access/heap/heaptoast.c:toast_flatten_tuple`)的注释第一句就是定义:

```c
// src/backend/access/heap/heaptoast.c:343-352
/* ----------
 * toast_flatten_tuple -
 *
 *	"Flatten" a tuple to contain no out-of-line toasted fields.
 *	(This does not eliminate compressed or short-header datums.)
 *
 *	Note: we expect the caller already checked HeapTupleHasExternal(tup),
 *	so there is no need for a short-circuit path.
 * ----------
 */
```

「打平」的三个动作:deform 全行,对每个 `VARATT_IS_EXTERNAL` 的 varlena 列调 `detoast_external_attr` 把 TOAST 表里的分块读回来,再 `heap_form_tuple` 重组。压缩与短头不动,只动外部引用。

旧元组的 `t_self`、事务信息、可见性位都原样搬到新元组上(`src/backend/access/heap/heaptoast.c:toast_flatten_tuple`):

```c
// src/backend/access/heap/heaptoast.c:371-393
	for (i = 0; i < numAttrs; i++)
	{
		/*
		 * Look at non-null varlena attributes
		 */
		if (!toast_isnull[i] && TupleDescCompactAttr(tupleDesc, i)->attlen == -1)
		{
			struct varlena *new_value;

			new_value = (struct varlena *) DatumGetPointer(toast_values[i]);
			if (VARATT_IS_EXTERNAL(new_value))
			{
				new_value = detoast_external_attr(new_value);
				toast_values[i] = PointerGetDatum(new_value);
				toast_free[i] = true;
			}
		}
	}

	/*
	 * Form the reconfigured tuple.
	 */
	new_tuple = heap_form_tuple(tupleDesc, toast_values, toast_isnull);
```

这意味着:一张 RI FULL 表,某行有个 10 MB 的 `text` 字段躺在 TOAST 表里,`DELETE` 这一行——这 10 MB 会被整个读出来、内联进旧元组、写进 WAL。PG 单字段上限 1 GB,这是 FULL 档 WAL 放大的理论上限。换来的东西也明确:进 WAL 的旧元组是**自足的**,不需要任何「事后补值」。

### 4.1 新元组一侧:'u' 传语义

对照组是新元组。UPDATE 不碰某个 TOAST 大列时,新元组里保留的是指向旧 TOAST 块的指针——本次事务没有写它的分块,WAL 里自然没有它的内容。输出插件对此发一个「未变更」标记,而不是发一个订阅端解不开的指针(`src/backend/replication/logical/proto.c:logicalrep_write_tuple`):

```c
// src/backend/replication/logical/proto.c:812-821
		if (att->attlen == -1 && VARATT_IS_EXTERNAL_ONDISK(values[i]))
		{
			/*
			 * Unchanged toasted datum.  (Note that we don't promise to detect
			 * unchanged data in general; this is just a cheap check to avoid
			 * sending large values unnecessarily.)
			 */
			pq_sendbyte(out, LOGICALREP_COLUMN_UNCHANGED);
			continue;
		}
```

标记 `'u'` 的定义在 `src/include/replication/logicalproto.h:LOGICALREP_COLUMN_UNCHANGED`,与 `'t'`(text)、`'b'`(binary)并列。

订阅端两处消化它。改元组的 `slot_modify_data()` 遇到 `'u'` 跳过远程值、保留本地(`src/backend/replication/logical/worker.c:slot_modify_data`)。

存元组的 `slot_store_data()` 压根不期望见到 `'u'`,见到了按 NULL 处理并留了注释(`src/backend/replication/logical/worker.c:slot_store_data`)。

注释里那句「we don't promise to detect unchanged data in general」值得记住:这是一个便宜的检查(指针在不在磁盘上),不是值比较。

把两边合起来看,FULL 档的完整性是两侧合力的结果:旧元组在 WAL 侧被强制打平,所以订阅端手里的旧行永远不缺列;新元组的未变更大列以 `'u'` 传语义,所以带宽不为它们付费。缺列导致的「匹配不上」在 FULL 档不会出现。

### 4.2 行过滤器与列清单:FULL 的两个发布侧约束

FULL 档还有一组和发布选项的交互约束:列清单被直接拒绝。

`pub_contains_invalid_column()` 见到 relreplident 为 FULL 且配了 column list 就判非法,同时 stored 生成列还要求 `publish_generated_columns = stored`(`src/backend/commands/publicationcmds.c:pub_contains_invalid_column`)。

原因在协议层的旧值写出:`logicalrep_write_tuple` 按 column list 过滤列,FULL 档的旧行要是被滤掉几列,订阅端拿到的「全行旧值」就名不副实了。

行过滤器倒是放宽了:`pub_rf_contains_invalid_column()` 对 FULL 直接跳过校验(`src/backend/commands/publicationcmds.c:pub_rf_contains_invalid_column`)。

注释说:「FULL means all columns are in the REPLICA IDENTITY, so all columns are allowed in the row filter」。

行过滤器求值时新旧元组都要过一遍表达式,UPDATE 可能被改写成 INSERT(旧值不满足、新值满足)或 DELETE(旧值满足、新值不满足)——FULL 档保证旧元组永远在,这套四象限判定才对每张表成立。

旧元组的 TOAST 值在这里还有一次复用:新元组里未变更的大列是外部指针,过滤器表达式若引用它,pgoutput 会把旧元组里的完整值拷进新元组副本再求值(`pgoutput.c:pgoutput_row_filter`)。注释点明出处:变更过的 TOAST 值由 `ReorderBufferToastReplace` 在内存里组装。

## 5. 订阅端:找行的三条路

### 5.1 订阅端怎么知道自己面对的是 FULL

订阅端从两处得知远端身份:apply 主路径从 relation 消息的身份字节读入(第 3.4 节),表同步路径直接查发布端目录(`src/backend/replication/logical/tablesync.c:fetch_remote_table_info`):

```sql
# src/backend/replication/logical/tablesync.c:845-852
	appendStringInfo(&cmd, "SELECT c.oid, c.relreplident, c.relkind"
					 "  FROM pg_catalog.pg_class c"
					 "  INNER JOIN pg_catalog.pg_namespace n"
					 "        ON (c.relnamespace = n.oid)"
					 " WHERE n.nspname = %s"
					 "   AND c.relname = %s",
					 quote_literal_cstr(nspname),
					 quote_literal_cstr(relname));
```

拿到身份后先判能不能改。`src/backend/replication/logical/relation.c:logicalrep_rel_mark_updatable` 的注释说清尺度:订阅端允许比发布端**更严**的身份(列更少),反向不行。本地既无 replica identity 索引也无 PK,而远端不是 FULL,关系就标成不可改:

```c
// src/backend/replication/logical/relation.c:304-318
	idkey = RelationGetIndexAttrBitmap(entry->localrel,
									   INDEX_ATTR_BITMAP_IDENTITY_KEY);
	/* fallback to PK if no replica identity */
	if (idkey == NULL)
	{
		idkey = RelationGetIndexAttrBitmap(entry->localrel,
										   INDEX_ATTR_BITMAP_PRIMARY_KEY);

		/*
		 * If no replica identity index and no PK, the published table must
		 * have replica identity FULL.
		 */
		if (idkey == NULL && remoterel->replident != REPLICA_IDENTITY_FULL)
			entry->updatable = false;
	}
```

不可改的关系在收到第一条 UPDATE/DELETE 时才报错(`src/backend/replication/logical/worker.c:check_relation_updatable`),错误文本把条件完整复述了一遍:

「logical replication target relation ... has neither REPLICA IDENTITY index nor PRIMARY KEY and published relation does not have REPLICA IDENTITY FULL」。订阅端补一把索引就能消除这个错误,不必两端同时改。

### 5.2 搜索元组与 updatedCols

apply worker 收到 UPDATE,第一件事是把搜索元组装出来——`slot_store_data()` 装载 `has_oldtup ? &oldtup : &newtup`,有旧值用旧值,没有旧值就拿新值凑(`src/backend/replication/logical/worker.c:apply_handle_update`)。

「拿新值凑」是无旧值档位(DEFAULT 无主键、NOTHING 的 UPDATE)的尽力而为:按新值碰运气匹配,匹配不上按 miss 处理(第 7 节)。

FULL 档永远有完整旧值,不走这条凑合的路径。

同一个函数里还有一段容易被忽略的活:逐列填 `updatedCols` 时,`'u'`(UNCHANGED)列被排除(`src/backend/replication/logical/worker.c:apply_handle_update`)。协议本来就不携带「发布端到底改了哪几列」,apply 把「发来了的列」都当改过,只有 `'u'` 标记的列不算改过。

这直接影响订阅端 `UPDATE OF col` 触发器的判定粒度,系列前文[与客户端执行差在哪](./postgresql-apply-vs-client-dml/index.html)第 4.6 节有完整分析。

### 5.3 找行入口与索引的三档优先级

真正的找行入口是 `FindReplTupleInLocalRel()`(`src/backend/replication/logical/worker.c:FindReplTupleInLocalRel`):有关系映射缓存里选好的索引就走 `RelationFindReplTupleByIndexExt()`,否则退化到 `RelationFindReplTupleSeq()` 全表扫。

索引的挑选在关系映射缓存建立时做一次(`FindLogicalRepLocalIndex()`,`src/backend/replication/logical/relation.c:FindLogicalRepLocalIndex`),三档优先级:

1. **replica identity 索引或主键**(`GetRelationIdentityOrPK()`),最优先,后面会看到它享有「信任唯一性」的快车道;
2. **FULL 档的普通索引**——`FindUsableIndexForReplicaIdentityFull()` 遍历本地索引挑第一把合格的;
3. **都没有**——全表扫。

选中结果连同一个布尔一起缓存:`idxisreplident` 标记这把索引是不是身份索引或 PK(`src/backend/replication/logical/relation.c:logicalrep_rel_open`)。这个标记决定后面比不比对,所以映射缓存重建(索引增删、ANALYZE 失效)时重新算一遍。

第 2 条是 PG 16 加的能力(commit `89e46da5e51`,2023-03,Amit Kapila):在此之前 RI FULL 表的 UPDATE/DELETE 一律全表扫,几百 GB 的表在订阅端 apply 一行删除就是一次全表扫——很多「FULL 档不可用」的实测结论来自这个时代。

提交说明第一段就是动机:「Using REPLICA IDENTITY FULL on the publisher can lead to a full table scan per tuple change on the subscription」。

什么索引才「合格」?`IsIndexUsableForReplicaIdentityFull()` 列了五条,外加调用方另验的 indisvalid(`src/backend/replication/logical/relation.c:IsIndexUsableForReplicaIdentityFull`):

- **不能是部分索引**(没有 `indpred`)——谓词过滤会让「行在索引里查不到」与「行不在表里」无法区分;
- **每列都要有等值策略**——索引的 opfamily 得能回答 `COMPARE_EQ`;
- **索引涉及的每个类型,类型缓存必须能提供等值操作符**;
- **最左列必须是普通列且映射到远端列**——表达式列没法从远端元组取值,映射不上的列同样如此;
- **索引 AM 必须实现 `amgettuple`**。

第三条正是为第 6 节的比对铺路的,注释直接点名 `tuples_equal()`:

```c
// src/backend/replication/logical/relation.c:862-875
	/*
	 * For indexes other than PK and REPLICA IDENTITY, we need to match the
	 * local and remote tuples.  The equality routine tuples_equal() cannot
	 * accept a data type where the type cache cannot provide an equality
	 * operator.
	 */
	for (int i = 0; i < idxrel->rd_att->natts; i++)
	{
		TypeCacheEntry *typentry;

		typentry = lookup_type_cache(TupleDescAttr(idxrel->rd_att, i)->atttypid, TYPECACHE_EQ_OPR_FINFO);
		if (!OidIsValid(typentry->eq_opr_finfo.fn_oid))
			return false;
	}
```

indisvalid 检查被刻意放在调用方而不是这条函数里,原因:另一个调用方(断言)必须容忍被并发 `DROP INDEX CONCURRENTLY` 弄成暂时无效,而这里选中的索引要长期用,建索引失败留下的永久无效残留不能选(`src/backend/replication/logical/relation.c:FindUsableIndexForReplicaIdentityFull`)。

这五条加起来是同一个立场的五面:索引在这里只当「缩小候选集」的过滤器,真正的判定权在后面的全行比对——所以它不需要唯一性、不需要 NOT NULL,只需要「别把候选漏掉、别让比对报错」。和第 1.1 节 INDEX 档的资格清单(唯一性即身份)是两种哲学,两套代码离得很远,立场却对得上。

### 5.4 找行流程图

搜索元组、索引分派与比对路径汇总如下。`idxisreplident` 与远端身份共同决定要不要逐候选比对:

```mermaid
flowchart TB
  MSG["UPDATE/DELETE 消息"] --> ST["构造搜索元组<br/>has_oldtup ? 旧值 : 新值"]
  ST --> FR["FindReplTupleInLocalRel<br/>worker.c:2940"]
  FR -->|"localidxoid 且 idxisreplident"| IDX1["索引扫描 skipduplicates=true<br/>命中即取, 不做全行比对"]
  FR -->|"localidxoid 非 RI/PK"| IDX2["索引扫描 skipduplicates=false<br/>每个候选过 tuples_equal"]
  FR -->|"无可用索引"| SEQ["全表扫<br/>RelationFindReplTupleSeq"]
  IDX2 --> EQ["tuples_equal<br/>逐列调类型等值操作符"]
  SEQ --> EQ
  IDX1 -->|"xs_recheck"| RIK["repl_index_key_equal<br/>只比索引键列"]
  EQ -->|"全部列等"| HIT["锁定该行<br/>执行 UPDATE/DELETE"]
  RIK --> HIT
  EQ -->|"任一列不等"| MISS["候选不作数, 继续下一个"]
  MISS --> EMPTY["无候选: LOG missing<br/>复制继续推进"]
```

## 6. 等值比较:tuples_equal 逐列调类型等值

现在到了本文的核心问题:两条路找到候选行之后,「这两行是同一行」由谁判定、怎么判定。

### 6.1 快车道与慢车道

索引扫描入口 `RelationFindReplTupleByIndexExt()`(`src/backend/executor/execReplication.c:RelationFindReplTupleByIndexExt`)有一个关键参数 `skipduplicates`:PK/RI 索引扫描时为 true,**命中即取,不再比对**——唯一性约束已经担保了「索引键相等 ⇔ 同一行」。

FULL 档的普通索引为 false,**每个索引命中都要过一遍全行比对**(`src/backend/executor/execReplication.c:RelationFindReplTupleByIndexExt`):

```c
// src/backend/executor/execReplication.c:223-238
		/*
		 * Avoid expensive equality check if the index is primary key or
		 * replica identity index, unless the index scan indicates that a
		 * recheck is needed.
		 */
		if (!skipduplicates)
		{
			if (eq == NULL)
				eq = palloc0(sizeof(*eq) * outslot->tts_tupleDescriptor->natts);

			if (!tuples_equal(outslot, searchslot, eq))
				continue;
		}
		else if (scan->xs_recheck &&
				 !repl_index_key_equal(idxrel, outslot, searchslot, skey))
			continue;
```

快车道上还有一个补偿分支:索引报告 `xs_recheck`(有损索引,如 WITHOUT OVERLAPS 的 GiST)时,退回只比索引键列(`repl_index_key_equal()`,`src/backend/executor/execReplication.c:repl_index_key_equal`)。

全表扫那条路没有快车道,每一行都要比:`RelationFindReplTupleSeq()`(`src/backend/executor/execReplication.c:RelationFindReplTupleSeq`)逐行调同一个比对函数。

`skipduplicates` 的取值如今由映射缓存里的 `idxisreplident` 直接给出,传进 `RelationFindReplTupleByIndexExt()`(`src/backend/replication/logical/worker.c:FindReplTupleInLocalRel`)。

老包装函数 `RelationFindReplTupleByIndex()` 还在,注释已标为 ABI 兼容的模拟层,「Do not call this version in new code」(`src/backend/executor/execReplication.c:RelationFindReplTupleByIndex`)——路径的新旧在这里看得见。

### 6.2 比对本体:四条规则

比对本体是 `tuples_equal()`(`src/backend/executor/execReplication.c:tuples_equal`),值得整段读:

```c
// src/backend/executor/execReplication.c:325-370
	for (attrnum = 0; attrnum < slot1->tts_tupleDescriptor->natts; attrnum++)
	{
		Form_pg_attribute att;
		TypeCacheEntry *typentry;

		att = TupleDescAttr(slot1->tts_tupleDescriptor, attrnum);

		/*
		 * Ignore dropped and generated columns as the publisher doesn't send
		 * those
		 */
		if (att->attisdropped || att->attgenerated)
			continue;

		/*
		 * If one value is NULL and other is not, then they are certainly not
		 * equal
		 */
		if (slot1->tts_isnull[attrnum] != slot2->tts_isnull[attrnum])
			return false;

		/*
		 * If both are NULL, they can be considered equal.
		 */
		if (slot1->tts_isnull[attrnum] || slot2->tts_isnull[attrnum])
			continue;

		typentry = eq[attrnum];
		if (typentry == NULL)
		{
			typentry = lookup_type_cache(att->atttypid,
										 TYPECACHE_EQ_OPR_FINFO);
			if (!OidIsValid(typentry->eq_opr_finfo.fn_oid))
				ereport(ERROR,
						(errcode(ERRCODE_UNDEFINED_FUNCTION),
						 errmsg("could not identify an equality operator for type %s",
								format_type_be(att->atttypid))));
			eq[attrnum] = typentry;
		}

		if (!DatumGetBool(FunctionCall2Coll(&typentry->eq_opr_finfo,
											att->attcollation,
											slot1->tts_values[attrnum],
											slot2->tts_values[attrnum])))
			return false;
	}
```

四条规则,每条都有一句话的后果:

1. **删列与生成列跳过**——发布端不发它们,比了必然不等;
2. **NULL 三态**——一边 NULL 一边非 NULL 判不等,两边都 NULL 判相等。这是「标识相等」语义,不是 SQL 的 `NULL = NULL`(那返回 NULL):行身份把 NULL 当一个普通的值;
3. **每列的等值函数从类型缓存取**(`lookup_type_cache`,`TYPECACHE_EQ_OPR_FINFO`)——不是字节比较,不是哈希,是该类型的等值操作符(即 SQL 里 `=` 背后那个函数)经 `FunctionCall2Coll` 以**列的排序规则**调用;
4. **任何一列不等即假**——全行 `AND`。

第 3 条是「对象的 eq 操作」的准确含义:列只负责把自己的 Datum 交给类型的等值函数,判断权在类型手里。`text` 走 `texteq`(排序规则感知,ICU 非确定性排序规则也能给正确答案),几何类型走自己的等值,自定义类型走你注册的 `=`。类型缓存按列缓存(`eq[attrnum]`),一行内只查一次系统表。

类型没有等值操作符时这里会直接 ERROR——错误文本与第 5.3 节索引资格检查拒绝的类型是同一批:FULL 档敢把任何列比进身份,前提就是它的类型答得出「相等」。

### 6.3 历史:这里曾经真的是字节比较

PG 10 之前,订阅端的行比对用的是 `datumIsEqual()`。`src/backend/utils/adt/datum.c` 的注释今天还留着那个时代的警告:

```c
// src/backend/utils/adt/datum.c:206-216
 * datumIsEqual
 *
 * Return true if two datums are equal, false otherwise
 *
 * NOTE: XXX!
 * We just compare the bytes of the two values, one by one.
 * This routine will return false if there are 2 different
 * representations of the same value (something along the lines
 * of say the representation of zero in one's complement arithmetic).
 * Also, it will probably not give the answer you want if either
 * datum has been "toasted".
```

逐字节 `memcmp` 对 `text` 这类变长类型会给出假阴性:同一个字符串,两边内存表示不同(压缩与否、对齐差异),字节比就不等——明明是同一行,订阅端判定「找不到」。2017-06 的 commit `08859bb5c2c`(PG 10,Peter Eisentraut)把比较换成类型缓存的等值操作符,提交信息第一句就说中了原因。

「The comparison with the target rows on the subscriber side was done with datumIsEqual(), which can have false negatives. For instance, it didn't work reliably for text columns.」

所以「FULL 档的等值比较靠得住」不是一个从来成立的命题,是 PG 10 之后才成立的。更老的线上经验(9.x 时代的 RI FULL 消息丢行、误报 missing)要用这条时间线校准。

### 6.4 扫描键:同一套判等的另一张脸

建索引扫描键时,等值操作符不是从类型缓存拿,而是从**索引的 opfamily** 拿(`build_replindex_scan_key()`,`src/backend/executor/execReplication.c:build_replindex_scan_key`):

```c
// src/backend/executor/execReplication.c:95-106
		optype = get_opclass_input_type(opclass->values[index_attoff]);
		opfamily = get_opclass_family(opclass->values[index_attoff]);
		eq_strategy = IndexAmTranslateCompareType(COMPARE_EQ, idxrel->rd_rel->relam, opfamily, false);
		operator = get_opfamily_member(opfamily, optype,
									   optype,
									   eq_strategy);

		if (!OidIsValid(operator))
			elog(ERROR, "missing operator %d(%u,%u) in opfamily %u",
				 eq_strategy, optype, optype, opfamily);

		regop = get_opcode(operator);
```

两处取等值的差别有实际后果:opfamily 的等值(索引语义)与类型默认等值(比对语义)在自定义 opclass 下可能不同。索引用 `varchar_pattern_ops` 时,扫描键的「等值」还是按值等,但排序不同;真正的判等始终由 `tuples_equal` 的类型缓存等值兜底。这也是第 5.3 节那五条资格的深层原因:索引只管找候选,等值只认类型。

## 7. 找不到行:LOG 一条,数据继续分叉

比对失败的终点值得单独一节。UPDATE 的目标行在订阅端找不到时,apply **不报错、不重试、不停止**,只记一条 LOG 然后继续处理下一行(`src/backend/replication/logical/worker.c:apply_handle_update_internal`):

```c
// src/backend/replication/logical/worker.c:2748-2761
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

客户端 UPDATE 匹配 0 行是「0 rows affected」的正常;订阅端同一件事是 `update_missing` 日志外加**数据面分叉**:发布端改了,订阅端没改,且复制照常推进。七种冲突类型的可读名集中在 `ConflictTypeNames` 一张表里(`conflict.c:ConflictTypeNames`)。

`update_missing` 与 `delete_missing` 是本节的主角;`update_origin_differs` 与 `delete_origin_differs` 表示「行在但别人改过」;剩下三种(`insert_exists`、`update_exists`、`multiple_unique_conflicts`)是唯一冲突族。

missing 的 DETAIL 文本只有一句:「Could not find the row to be updated.」/「Could not find the row to be deleted.」(`errdetail_apply_conflict()`、`conflict.c:errdetail_apply_conflict`)。

错误码归到 `ERRCODE_T_R_SERIALIZATION_FAILURE`,与唯一冲突的 `ERRCODE_UNIQUE_VIOLATION` 分属两族(`src/backend/replication/logical/conflict.c:errcode_apply_conflict`)——前者按可恢复对待,后者才中断 apply。

与之对照,另一类冲突「行在但改它的人 origin 不同」(`update_origin_differs`)也是 LOG(`src/backend/replication/logical/worker.c:apply_handle_update_internal`)。真正 ERROR 中断 apply 的只有唯一索引冲突这类「写不进去」。

FULL 档在这里的现实意义:全行比对把「把 A 行误认成 B 行」的概率压到最低(四档里只有它逐列验过整行),`update_missing` 大多是真的「订阅端少了一行」。但「找不到只记日志」意味着双向对账要靠外部建设,复制本身不会替你停下来。

## 8. 迁移与对照:pg_dump 怎么搬、Oracle 怎么做

### 8.1 pg_dump:身份跟着表走,INDEX 档跟着索引走

pg_dump 对四档的迁移分两类。DEFAULT 不输出(它就是默认);NOTHING 与 FULL 跟在表的 CREATE 后面,用 `ALTER TABLE ONLY ... REPLICA IDENTITY FULL` 表达(`src/bin/pg_dump/pg_dump.c:dumpTableSchema`):

```c
// src/bin/pg_dump/pg_dump.c:17888-17904
		tbinfo->relreplident != REPLICA_IDENTITY_DEFAULT)
	{
		if (tbinfo->relreplident == REPLICA_IDENTITY_INDEX)
		{
			/* nothing to do, will be set when the index is dumped */
		}
		else if (tbinfo->relreplident == REPLICA_IDENTITY_NOTHING)
		{
			appendPQExpBuffer(q, "\nALTER TABLE ONLY %s REPLICA IDENTITY NOTHING;\n",
							  qualrelname);
		}
		else if (tbinfo->relreplident == REPLICA_IDENTITY_FULL)
		{
			appendPQExpBuffer(q, "\nALTER TABLE ONLY %s REPLICA IDENTITY FULL;\n",
							  qualrelname);
		}
	}
```

INDEX 档被推迟到索引导出处,注释写明「If the index defines identity, we need to record that」——因为身份依赖的那把索引要先建出来(`src/bin/pg_dump/pg_dump.c:dumpIndex`):

```c
// src/bin/pg_dump/pg_dump.c:18301-18309
		/* If the index defines identity, we need to record that. */
		if (indxinfo->indisreplident)
		{
			appendPQExpBuffer(q, "\nALTER TABLE ONLY %s REPLICA IDENTITY USING",
							  fmtQualifiedDumpable(tbinfo));
			/* index name is not qualified in this syntax */
			appendPQExpBuffer(q, " INDEX %s;\n",
							  qindxname);
		}
```

恢复顺序因此有讲究:表 → 身份(FULL/NOTHING)→ 索引 → INDEX 档身份。逻辑复制的另一条迁移路(先在订阅端建表再建 subscription)要自己保证同样的顺序,尤其 INDEX 档:订阅端没建那把索引之前,身份语句会报「index ... does not exist」。

订阅端身份允许比发布端严(第 5.1 节),所以迁移时把 FULL 档发布端的表在订阅端建成带 PK 的表也合法——订阅端会用 PK 找行,反而更快。

### 8.2 对照 Oracle:身份与内容拆开,还是合并

把 PG 的答案放回更大的坐标系。Oracle 的逻辑复制生态(LogMiner 消费者、GoldenGate 及其衍生)面对同一个问题——「UPDATE/DELETE 怎么认出行」——给的是一套结构不同的答案。以 19c 数据库 + GoldenGate 12c+ 的典型组合为参照,分三层比。

**身份层**。Oracle redo 默认按「停电恢复够用」记录,变更向量里不带能唯一定位行的列值。逻辑复制工具要求打开 supplemental logging:`ADD SUPPLEMENTAL LOG DATA (PRIMARY KEY) COLUMNS` 让每条 UPDATE/DELETE 的 redo 携带主键旧值,`(ALL) COLUMNS` 携带全行旧值。

这和 `relreplident` 四档是同一个问题的同构解:PK 档对 DEFAULT 档,ALL COLUMNS 对 FULL,什么都不开对 NOTHING。

第一个分歧出现在「没有主键」时。Oracle 工具的降级链是:主键 → `KEYCOLS` 指定列 → 唯一索引 → 全列作键(all-columns key),而 LOB 列被排除在键之外——GoldenGate 用全列作键时明确不把 CLOB/BLOB 算进去,因为 LOB 值不适合当键。也就是说,Oracle 生态里 LOB 永远不进行身份。

PG 的 FULL 档走了另一条路:整行进 WAL(第 2 节),TOAST 打平(第 4 节),订阅端真的逐列比大字段。PG 敢这么做的前提在第 5.3 节那道闸门里写着:`IsIndexUsableForReplicaIdentityFull()` 拒绝「类型缓存给不出等值操作符」的列。

PG 的行身份可以包含任何「有等值操作符」的类型;Oracle 的行身份从机制上就容不下 LOB——CLOB/BLOB 在 SQL 层连等值操作符都不存在(`clob1 = clob2` 直接报 ORA-00932,内容比较要走 `DBMS_LOB.COMPARE`,而复制工具不做逐行 LOB 比对)。等值操作符的有无,决定了两边行身份的边界。

**数据层**。存储形态先对齐:PG 的 TOAST 把超行值切分块存 TOAST 表,行里留指针;Oracle 的 LOB 行内放 locator,值按 chunk 存 LOB segment——`ENABLE STORAGE IN ROW`(默认)下约 4 KB 以内的小 LOB 留在行内,更大的移出去。形态相似,redo 的记录方式完全不同:

- **PG**:FULL 档旧值经 `toast_flatten_tuple` 整个进 WAL;新值未变更的大列以 `'u'` 标记传语义。订阅端手里的信息自足,不需要回头找发布端要任何东西。
- **Oracle**:UPDATE 一行且不动 LOB 时,redo 里只有行变更,LOB 一个字节都没有;动了 LOB,redo 里是独立的 LOB 写入/擦除记录,带变更的 chunk,但不带完整旧值,也不和行的更新记录拼成一份完整行像。即便开了 `(ALL) COLUMNS` supplemental logging,行像里的 LOB 列也只是 locator 层面的存在。

于是订阅侧想拿到「变更时刻的完整旧行」,LOB 列缺值。工具的补救是**回源抓取**:对缺的 LOB 值向源库发 SELECT 补齐。这引出 PG 方案里根本不存在的第二个问题——抓到的不一定是变更时刻的值:回源读的是「抓取那一刻」的数据,若源库在变更事务之后又改了这行,抓来的就是更新的值。

GoldenGate 用 `FETCHOPTIONS` 的 `USESNAPSHOT`/`NOUSESNAPSHOT` 二选一:前者按 SCN 闪回一致性读(依赖 undo 保留,undo 不够就是 ORA-01555,抓取失败),后者接受读到新值的风险。

这是一笔 PG 不用付的差别:PG 把一致性提前在 WAL 侧买断,FULL 档的 WAL 放大就是全部代价;Oracle 把一致性风险留给抓取时刻,undo 保留与抓取窗口是持续运营的成本。

DELETE 的对照更尖锐:PG FULL 档删一行,旧行(含打平的 10 MB 大字段)整个进 WAL;Oracle 删一行,redo 里是行删除加 LOB 段的清理操作,那 10 MB 内容一个字节都不进 redo——工具若要「删了什么」的完整旧值,同样只能回源,而源里那行已经没了,抓的是 undo/闪回窗口里的残影。

**等值层**。订阅端匹配的语义两边也不同:

|  | PostgreSQL(FULL 档) | Oracle 生态(GoldenGate 类) |
| --- | --- | --- |
| 定位依据 | 旧元组,PK/RI 索引 → PG 16 起合格普通索引 → 全表扫 | 键值(redo 携带),PK/唯一索引/`KEYCOLS` 直查,否则全列键 |
| 判等方式 | 候选行与旧元组逐列调等值操作符(第 6 节) | 键列相等即认定;全列键也只比键,不比 LOB |
| LOB 的角色 | TOAST 打平后作为普通列参与逐列比对 | 不进行身份,值靠回源抓取 |
| 值缺失的后果 | 设计上不存在(旧元组自足) | 抓取失败/读到新值,一致性问题后置 |
| 无标识列的表 | FULL 档:带宽换确定性 | all-columns key:LOB 排除,风险敞口留在 LOB 列 |

一句话收拢:Oracle 方案把「行身份」和「行内容」拆开,身份走键,内容走抓取,LOB 永远属于后者;PG 的 FULL 档把两者合并——旧行本身就是身份,比对本身就是定位。前者对带宽友好、对一致性敏感;后者反过来。

### 8.3 迁移启示

Oracle→PG 迁移时,三类表对应三个选型:

1. **有健壮主键的业务表**——PG 侧 DEFAULT 档,两边机制同构,零额外成本;
2. **无主键 + 无大字段的表**(代码表、关联表)——FULL 档,代价是每次 UPDATE/DELETE 多写整行,行窄时几乎无感;
3. **无主键 + 大字段表**(Oracle 里的 CLOB/BLOB 日志表、报文表)——这是唯一要坐下来算的:FULL 档把每次 DML 的旧值整行塞进 WAL,大字段行意味着 WAL 量与 TOAST 读放大的双重代价;Oracle 侧同样的表靠回源抓取,代价在源库 IO 与一致性窗口。没有免费的档位,只有把代价放在哪一层的区别。实务上常见的是给这类表补一个业务键(哪怕复合的)转 INDEX 档,或者接受 FULL 档时确认订阅端给它配一把「untoastable 最左列」的普通索引(第 5.3 节五条资格),让 apply 至少别全表扫。

## 9. 速查表:四种身份 × 事件构成 × 找行方式

第 1 节到第 7 节的结论收进一张表,选型时对着查:

| 档 | UPDATE 事件构成 | DELETE 事件构成 | 订阅端找行 | 等值比较 | 适用场景 |
| --- | --- | --- | --- | --- | --- |
| DEFAULT(有主键) | 键未动无旧值段 + `'N'` 新值;键动了加 `'K'` 键投影 | `'K'` 主键投影 | PK 索引,命中即取 | 不比(唯一性担保) | 有健壮主键的业务表 |
| INDEX | 同上,键换指定唯一索引的列 | `'K'` 索引键投影 | 身份索引,命中即取 | 不比 | 主键不可用但唯一键能定 |
| FULL | `'O'` 整行旧值(含 TOAST 内联)+ `'N'` 新值 | `'O'` 整行旧值 | 身份/PK 索引 → PG 16 起合格普通索引 → 全表扫 | 每个候选逐列调类型等值 | 无法定键的表 |
| NOTHING | 只有 `'N'` 新值,按新值碰运气 | 不发布(发布端闸门直接不发) | 拿新值当搜索元组 | 全行比对新值 | 明确不在乎订阅端改不到的表 |

三条使用判据:

- 能定唯一键就用 DEFAULT/INDEX——FULL 是给「真的无法定键」的表的,不是「怕麻烦」的借口。FULL 档每次 UPDATE/DELETE 的 WAL 增量 ≈ 整行大小(含 TOAST 内联),写入密集加宽表,优先修键;
- 用 FULL 时给订阅端配索引:最左列选非 TOASTable 的普通列(int/bigint/定长类型),别建部分索引,每列的类型要有等值操作符;五条资格的完整清单见第 5.3 节,索引只过滤候选,唯一性不要求;
- `update_missing`/`delete_missing` 只出 LOG——订阅端日志要真的有人看,或外接对账。NOTHING 档的 DELETE 连消息都不发,分叉是静默的。

## 10. 下一篇

往下读的路,按系列的读序:[Apply Worker：自治事务五处适配](./postgresql-apply-worker-autonomous-transaction/index.html)紧接本文——本文讲 apply worker 脚下的定位与比对,下一篇讲它想执行自治事务(独立提交的审计、失败留痕)时要适配的五处,两篇合起来是订阅端写路径的两层。

想看本文这条链在整个复制流程里的位置,回到[逻辑复制：一个事务的完整旅程](./postgresql-logical-replication-end-to-end-flow/index.html)。

TOAST 在写入侧的完整行为(共享语义、MVCC 耦合)在[TOAST 与内核模块](../../L04-access-heap/postgresql-toast-wal-logical-replication/index.html),那篇从表存储角度讲,本文从复制角度讲,互为补集。

理解了「找行靠全行比对」这条底线,下一篇开头那个问题——「apply worker 为什么不能随手起一个事务写审计」——就有了第一个参照:连普通 DML 的落库路径都被身份与约束盯着,自治事务要越过的东西更多。
