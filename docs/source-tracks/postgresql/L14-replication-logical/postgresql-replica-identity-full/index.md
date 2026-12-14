---
description: "没有主键的表怎么被逻辑复制?本文按 REL_18_7 源码走完行身份的完整链路:REPLICA IDENTITY FULL 把整行旧值打平进 WAL,订阅端拿类型缓存的等值操作符逐列比对找行,再对照 Oracle 的 supplemental logging 与 LOB 回源抓取,看两条产线对同一问题给出的不同答案。"
tldr: "行身份 = 发布端记全旧值 + 订阅端做对等值。RI FULL 用 toast_flatten_tuple 把整行旧值内联进 WAL,协议 'O' 发全行;订阅端 PK/RI 索引、PG 16 起普通索引、否则全表扫,逐列调类型缓存里的 eq_opr_finfo 比对。Oracle redo 只记 LOB 碎片,工具靠 supplemental logging 定位、回源抓取。"
difficulty: 3
---

# 行身份：REPLICA IDENTITY FULL 与等值比较

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,按 REL_18_7 源码拆解行身份的完整链路:发布端旧值记录与 TOAST 打平、协议编码、订阅端找行的三条路、逐列等值比较,并对照 Oracle CLOB/BLOB 在逻辑复制场景的适配 | 2026-12-14 |

> 本文是「PostgreSQL 逻辑复制系列」的行身份专题。配套源码版本:PostgreSQL 18.7(REL_18_7,本机 `/work/ai/cwork/postgres-rel18_7`,commit `f5c41f6681c`)。同系列相关前文:
>
> - [逻辑复制：一个事务的完整旅程](./postgresql-logical-replication-end-to-end-flow/index.html)——解码、重组、apply 的全景;本文只取其中「UPDATE/DELETE 怎么认出行」一格做纵深
> - [Apply Worker：与客户端执行差在哪](./postgresql-apply-vs-client-dml/index.html)——apply 执行模型的全景,本文补它第 4.5 节一句带过的「按 replica identity 找行」
> - [TOAST 与内核模块](../../L04-access-heap/postgresql-toast-wal-logical-replication/index.html)——TOAST 在写入侧的行为;本文从逻辑复制的视角再看一次

## 0. 从一个问题说起

一张没有主键的日志表,几百 GB,业务不想加主键(加唯一约束要全表锁与去重,代价太大)。它要被逻辑复制到订阅端。发布端执行了一条 `DELETE`,订阅端 apply worker 收到删除消息——**它拿什么知道该删哪一行?**

订阅端没有 SQL,没有 `WHERE id = ...`,协议里只有按列排的值。行定位的全部依据,是发布端在 WAL 里多记的那份「旧行」——这就是 REPLICA IDENTITY(行身份)管的事。选 `FULL` 档,发布端把整行旧值记进 WAL;订阅端拿它和本地表逐行比对。而「比对」这两个字,落下去是一整套机制:每列用什么函数判等、NULL 和 TOAST 怎么处理、没有索引时全表扫的代价由谁扛。

**一句话主旨**:行身份是「发布端记全旧值」加「订阅端做对等值」两件事——`REPLICA IDENTITY FULL` 在 WAL 侧用 `toast_flatten_tuple` 把整行旧值(含 TOAST 大字段)内联进日志,订阅端在 apply 侧按类型缓存里的**等值操作符**逐列调用比对。PG 用带宽买确定性;Oracle 的 redo 对 LOB 只记碎片,工具只能拿标识列定位、缺值回源抓取——两条产线对同一个问题给出了结构不同的答案。

**读者起点**:你知道逻辑复制的发布/订阅模型、apply worker 的存在、UPDATE/DELETE 消息里「有新值、可能有旧值」。不需要读过解码篇,本文涉及解码的地方只取需要的两段。**读完你能拿到**:四档行身份各自在 WAL 里记什么的精确答案、`tuples_equal` 逐列等值的完整走读、给 RI FULL 表配辅助索引的判据、以及 Oracle→PG 迁移时大字段表选档的对照表。

---

## 1. 四档行身份:发布端决定记什么

行身份是表级属性,住在 `pg_class.relreplident`,四个取值(`src/include/catalog/pg_class.h:183`、`:185`、`:187`、`:193`):

| 档 | 字符 | 记什么 |
| --- | --- | --- |
| DEFAULT | `'d'` | 主键列(无主键则无旧值) |
| NOTHING | `'n'` | 什么都不记 |
| FULL | `'f'` | 整行 |
| INDEX | `'i'` | 指定唯一索引的列 |

四种取值最终都汇进同一个函数——`ExtractReplicaIdentity()`(`src/backend/access/heap/heapam.c:9440`),它的注释把契约说得很直白:「Build a heap tuple representing the configured REPLICA IDENTITY to represent the old tuple in an UPDATE or DELETE」。FULL 档的分支:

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

三个分支三种态度:

- **NOTHING**:直接 `NULL`,旧值根本不进 WAL——DELETE 因此不会发布(第 3 节);
- **FULL**:整行照记,唯一的前置工序是 TOAST 处理(第 2 节);
- **DEFAULT/INDEX**:只记键。先判 `key_required`——UPDATE 没动键列就什么都不用记;要记的话,把整行 deform 一遍,**键列以外的列全置 NULL**,重新 form 出一个投影元组(`src/backend/access/heap/heapam.c:9497-9508`),键列自己若带外部 TOAST 引用也照打平(注释原话:「This is somewhat unlikely since there's limits on the size of indexed columns」)。

`key_required` 在两个调用点的取法不同。DELETE 恒传 true(删除必须带定位依据,`src/backend/access/heap/heapam.c:3082`);UPDATE 传的是精确计算——「键列被改了,或键列里有外部存储」才记(`src/backend/access/heap/heapam.c:4168-4170`):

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

注意 **FULL 档完全无视 `key_required`**——分支在它之前就 `return` 了。也就是说:哪怕一条 UPDATE 只改了个备注字段、键一个字节没动,`REPLICA IDENTITY FULL` 表也照样把整行旧值写进 WAL。这是第 7 节对比 Oracle 时「代价」一侧的根源。

顺带一层执行语义:键列有没有被改,还决定行锁的强度。没动键列拿 `LockTupleNoKeyExclusive`(允许外键检查并发),动了才升 `LockTupleExclusive`(`src/backend/access/heap/heapam.c:3524-3546`)。「改没改键」在 PG 里是写入路径就要回答的问题,不只是复制的事。

### 1.1 记下来的旧值怎么进 WAL

旧值以 `old_key_tuple` 的身份注册进 WAL 记录,DELETE 记录的 flag 按档位二选一(`src/backend/access/heap/heapam.c:3173-3179`):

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

`CONTAINS_OLD_TUPLE`(整行)与 `CONTAINS_OLD_KEY`(键投影)是两种不同的 flag,UPDATE 侧同构(`src/include/access/heapam_xlog.h:88-96`、`:103-110`;UPDATE 侧的置位在 `src/backend/access/heap/heapam.c:9215`)。flag 之后跟着元组本体——去掉元组头的其余字节原样注册(`src/backend/access/heap/heapam.c:3186-3199`)。解码侧靠 flag 区分「旧值在不在、是全行还是键」,协议侧再区分一次(第 3 节)。

---

## 2. TOAST:FULL 档用带宽买确定性

`REPLICA IDENTITY FULL` 最容易被误解的地方:「旧值进 WAL」听起来只是多写几百字节。真正的账单在 TOAST。FULL 分支调用的 `toast_flatten_tuple()`(`src/backend/access/heap/heaptoast.c:343-354`)的注释第一句就是答案:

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

「打平」= 把**所有指向 TOAST 表的外部引用就地解成完整值**,再重新 form 元组(`src/backend/access/heap/heaptoast.c:371-393`——对每个 `VARATT_IS_EXTERNAL` 的 varlena 列调 `detoast_external_attr`,`heap_form_tuple` 重组)。压缩与短头不动,只动外部引用。

这意味着:一张 RI FULL 表,某行有个 10 MB 的 `text` 字段躺在 TOAST 表里,`DELETE` 这一行——**这 10 MB 会被整个读出来、内联进旧元组、写进 WAL**。PG 单字段上限 1 GB,这就是 FULL 档 WAL 放大的理论上限。换来的东西也很明确:进 WAL 的旧元组是**自足的**,不需要任何「事后补值」。

对照组是新元组这边。UPDATE 不碰某个 TOAST 大列时,新元组里保留的是**指向旧 TOAST 块的指针**——本次事务没有写它的分块,WAL 里自然没有它的内容。输出插件对此的处置是发一个「未变更」标记,而不是发一个订阅端解不开的指针(`src/backend/replication/logical/proto.c:812-821`):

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

标记 `'u'` 的定义在 `src/include/replication/logicalproto.h:97`,订阅端 `slot_modify_data()`(`src/backend/replication/logical/worker.c:903`)遇到它就跳过远程值、保留本地(`src/backend/replication/logical/worker.c:940`)。注释里那句「we don't promise to detect unchanged data in general」值得记住:这是一个便宜的检查(指针在不在磁盘上),不是值比较。

把两边合起来看,FULL 档的完整性是设计出来的对称:**旧元组在 WAL 侧被强制打平,所以订阅端手里的旧行永远不缺列;新元组的未变更大列以 `'u'` 传语义,所以带宽不为它们付费**。缺列导致的「匹配不上」在 FULL 档没有生存空间——这正是它比 Oracle 方案(第 7 节)根本性的差异。

---

## 3. 解码与协议:'K' 与 'O'

旧元组穿过三层,每层有自己的标记。

**解码层**:`DecodeUpdate()` 按两个 flag 分别取新元组与旧元组(`src/backend/replication/logical/decode.c:984-1013`)——`XLH_UPDATE_CONTAINS_NEW_TUPLE` 从块数据里解出新行,`XLH_UPDATE_CONTAINS_OLD`(整行或键两种 flag 的合集,`src/include/access/heapam_xlog.h:95-96`)从记录数据里解出旧行:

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

DELETE 同构,`XLH_DELETE_CONTAINS_OLD` 命中就解出旧元组(`src/backend/replication/logical/decode.c:1057-1069`)。注意解码层对 FULL 档**没有任何特殊处理**——不需要:发布端已经打平,旧元组里没有悬空指针,不像新元组还要靠 `ReorderBufferToastReplace` 重组 TOAST 分块。

**输出插件层**:`pgoutput_change()` 里旧元组存在就装进 `old_slot`(`src/backend/replication/pgoutput/pgoutput.c:1551-1564`);DELETE 通道有个前置闸门——旧元组不存在就直接不发(`src/backend/replication/pgoutput/pgoutput.c:1525-1534`,注释说明了这只在无 replica identity 时可能)。这就是 NOTHING 档(和无主键的 DEFAULT 档)DELETE「静默消失」的代码出处。

**协议层**:UPDATE/DELETE 消息用单字节区分旧值形态,FULL 档发 `'O'`(old tuple),其余发 `'K'`(old key),新值恒为 `'N'`(`src/backend/replication/logical/proto.c:468-479`,DELETE 同构在 `:546-552`):

```c
// src/backend/replication/logical/proto.c:468-480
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
```

三层连起来,FULL 档 UPDATE 的载荷是:`'O'` + 整行旧值(大字段已内联)+ `'N'` + 新值(未变更大列是 `'u'` 标记)。订阅端从这里接手。

---

## 4. 订阅端:找行的三条路

apply worker 收到 UPDATE,第一件事是把**搜索元组**装出来——有旧值用旧值,没有旧值就拿新值凑(`src/backend/replication/logical/worker.c:2650-2654`):

```c
// src/backend/replication/logical/worker.c:2650-2654
	/* Build the search tuple. */
	oldctx = MemoryContextSwitchTo(GetPerTupleMemoryContext(estate));
	slot_store_data(remoteslot, rel,
					has_oldtup ? &oldtup : &newtup);
	MemoryContextSwitchTo(oldctx);
```

「拿新值凑」是无旧值档位(DEFAULT 无主键、NOTHING 的 UPDATE)的尽力而为:按新值碰运气匹配,匹配不上就当 miss 处理(第 6 节)。FULL 档永远有完整旧值,不进这条歧路。

同一个函数里还有一段容易被忽略的活:逐列填 `updatedCols` 时,**`'u'`(UNCHANGED)列被排除**(`src/backend/replication/logical/worker.c:2628-2647`)——协议本来就不携带「发布端到底改了哪几列」,apply 把「发来了的列」都当改过,只有 `'u'` 能洗清自己。这直接影响订阅端 `UPDATE OF col` 触发器的判定粒度,系列前文[与客户端执行差在哪](./postgresql-apply-vs-client-dml/index.html)第 4.6 节有完整分析。

真正的找行入口是 `FindReplTupleInLocalRel()`(`src/backend/replication/logical/worker.c:2938-2998`):有可用索引就 `RelationFindReplTupleByIndexExt()`,否则退化到 `RelationFindReplTupleSeq()` 全表扫。可用索引的挑选在关系映射缓存建立时做一次(`FindLogicalRepLocalIndex()`,`src/backend/replication/logical/relation.c:926-972`),三档优先级:

1. **replica identity 索引或主键**(`GetRelationIdentityOrPK()`,`src/backend/replication/logical/relation.c:906-917`)——最优先,后面会看到它享有「信任唯一性」的快车道;
2. **FULL 档的普通索引**——`FindUsableIndexForReplicaIdentityFull()`(`src/backend/replication/logical/relation.c:778-807`)遍历本地索引挑第一把合格的;
3. **都没有**——全表扫。

第 2 条是 PG 16 加的能力(commit `89e46da5e51`,2023-03):在此之前 RI FULL 表的 UPDATE/DELETE 一律全表扫,几百 GB 的表在订阅端 apply 一行删除就是一次全表扫——很多「FULL 档不可用」的实测结论来自这个时代。

什么索引才「合格」?`IsIndexUsableForReplicaIdentityFull()`(`src/backend/replication/logical/relation.c:837-899`)列了五条,每条都值得为它停一下:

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

- **不能是部分索引**(没有 `indpred`,`:843-844`)——谓词过滤会让「行在索引里查不到」与「行不在表里」无法区分;
- **每列都要有等值策略**(`:853-860`)——索引的 opfamily 得能回答 `COMPARE_EQ`;
- **索引涉及的每个类型,类型缓存必须能提供等值操作符**(`:862-875`,注释直接点名 `tuples_equal()`——没有等值操作符的类型后面没法做全行比对);
- **最左列必须是普通列且映射到远端列**(`:877-889`)——表达式列没法从远端元组取值,映射不上的列同样如此;
- **索引 AM 必须实现 `amgettuple`**(`:895-896`)。

这五条加起来其实是同一个立场的五面:**索引在这里只当「缩小候选集」的过滤器,真正的判定权在后面的全行比对**——所以它不需要唯一性、不需要 NOT NULL,只需要「别把候选漏掉、别在比对时摔跤」。和第 1 条的 PK/RI 索引(唯一性即正义)是两种哲学。

---

## 5. 对象的 eq 操作:逐列调的是谁

现在到了本文的题眼:两条路找到候选行之后,**「这两行是同一行」由谁判定、怎么判定**。

### 5.1 快车道与慢车道

索引扫描入口 `RelationFindReplTupleByIndexExt()`(`src/backend/executor/execReplication.c:189-288`)有一个关键参数 `skipduplicates`:PK/RI 索引扫描时为 true,**命中即取,不再比对**——唯一性约束已经担保了「索引键相等 ⇔ 同一行」;FULL 档的普通索引为 false,**每个索引命中都要过一遍全行比对**(`src/backend/executor/execReplication.c:228-235`)。包装函数里一句话点破(`src/backend/executor/execReplication.c:302`):

```c
// src/backend/executor/execReplication.c:294-307
bool
RelationFindReplTupleByIndex(Relation rel, Oid idxoid,
							 LockTupleMode lockmode,
							 TupleTableSlot *searchslot,
							 TupleTableSlot *outslot)
{
	bool		skipduplicates;

	skipduplicates = (GetRelationIdentityOrPK(rel) == idxoid);

	return RelationFindReplTupleByIndexExt(rel, idxoid,
										   skipduplicates,
										   lockmode, searchslot, outslot);
}
```

快车道还有个补偿分支:若索引报告 `xs_recheck`(有损索引,如 WITHOUT OVERLAPS 的 GiST),退回只比索引键列(`repl_index_key_equal()`,`src/backend/executor/execReplication.c:380-418`)。

全表扫那条路没有快车道,每一行都要比:`RelationFindReplTupleSeq()`(`src/backend/executor/execReplication.c:430-508`)逐行调同一个比对函数(`:459`)。

### 5.2 tuples_equal:等值操作符的逐列调用

比对本体是 `tuples_equal()`(`src/backend/executor/execReplication.c:312-373`),值得整段读:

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
2. **NULL 三态**——一边 NULL 一边非 NULL 判不等,**两边都 NULL 判相等**。这是「标识相等」语义,不是 SQL 的 `NULL = NULL`(那返回 NULL):行身份把 NULL 当成一个普通的值;
3. **每列的等值函数从类型缓存取**(`lookup_type_cache`,`TYPECACHE_EQ_OPR_FINFO`)——不是字节比较,不是哈希,是该类型的**等值操作符**(即 SQL 里 `=` 背后那个函数)经 `FunctionCall2Coll` 以**列的排序规则**调用;
4. **任何一列不等即假**——全行 `AND`。

第 3 条是「对象的 eq 操作」这五个字的准确含义:**列对象只负责把自己的 Datum 交给类型的等值函数,判断权在类型手里**。`text` 走 `texteq`(排序规则感知,ICU 非确定性排序规则也能给正确答案),几何类型走自己的等值,自定义类型走你注册的 `=`。类型缓存按列缓存(`eq[attrnum]`),一行内只查一次系统表。

### 5.3 历史:这里曾经真的是字节比较

PG 10 之前,订阅端的行比对用的是 `datumIsEqual()`——`src/backend/utils/adt/datum.c:206-217` 的注释今天还留着那个时代的警告:

```c
// src/backend/utils/adt/datum.c:210-216
 * NOTE: XXX!
 * We just compare the bytes of the two values, one by one.
 * This routine will return false if there are 2 different
 * representations of the same value (something along the lines
 * of say the representation of zero in one's complement arithmetic).
 * Also, it will probably not give the answer you want if either
 * datum has been "toasted".
```

逐字节 `memcmp`(`datumIsEqual` 本体在 `src/backend/utils/adt/datum.c:224-257`),对 `text` 这类变长类型会给出**假阴性**:同一个字符串,两边内存表示不同(压缩与否、对齐差异),字节比就不等——明明是同一行,订阅端判定「找不到」。2017-06 的 commit `08859bb5c2c`(PG 10,Peter Eisentraut)把比较换成类型缓存的等值操作符,提交信息第一句就是病灶:「The comparison with the target rows on the subscriber side was done with datumIsEqual(), which can have false negatives. For instance, it didn't work reliably for text columns.」

所以「FULL 档的等值比较靠得住」不是一个从来成立的命题,是 PG 10 之后才成立的。更老的线上经验(9.x 时代的 RI FULL 消息丢行、误报 missing)要用这条时间线校准。

### 5.4 索引扫描键:同一套 eq 的另一张脸

建索引扫描键时,等值操作符不是从类型缓存拿,而是从**索引的 opfamily** 拿(`build_replindex_scan_key()`,`src/backend/executor/execReplication.c:95-106`):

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

两处取等值的差别有实际后果:opfamily 的等值(索引语义)与类型默认等值(比对语义)在自定义 opclass 下可能不同——索引用 `varchar_pattern_ops` 时,扫描键的「等值」还是按值等,但排序不同;真正的判等始终由 `tuples_equal` 的类型缓存等值兜底。这也是第 4 节那五条资格的深层原因:**索引只管找候选,等值只认类型**。

---

## 6. 找不到行:LOG 一条,数据继续分叉

比对失败的终点值得单独一节。UPDATE 的目标行在订阅端找不到时,apply **不报错、不重试、不停止**,只记一条 LOG 然后继续处理下一行(`src/backend/replication/logical/worker.c:2748-2761`):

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

客户端 UPDATE 匹配 0 行是「0 rows affected」的正常;订阅端同一件事是 `update_missing` 日志外加**数据面分叉**:发布端改了,订阅端没改,且复制照常推进。DELETE 同样有 `CT_DELETE_MISSING`(`src/backend/replication/logical/worker.c:2919`)。与之对照,另一类冲突「行在但改它的人 origin 不同」(`update_origin_differs`)也是 LOG(`src/backend/replication/logical/worker.c:2711-2732`)——真正 ERROR 中断 apply 的只有唯一索引冲突这类「写不进去」。

FULL 档在这里的现实意义:全量旧值比对把「把 A 行误认成 B 行」的概率压到最低(四档里只有它逐列验过整行),`update_missing` 大多是真的「订阅端少了一行」;但「找不到只记日志」意味着**双向对账要靠外部建设**,复制本身不会替你停下来。

---

## 7. 对照 Oracle:CLOB/BLOB 在逻辑复制里的适配

把 PG 的答案放回更大的坐标系。Oracle 的逻辑复制生态(LogMiner 消费者、GoldenGate 及其衍生)面对同一个问题——「UPDATE/DELETE 怎么认出行」——给的是一套结构不同的答案。以 19c 数据库 + GoldenGate 12c+ 的典型组合为参照,分三层比。

### 7.1 身份层:supplemental logging 对 relreplident

Oracle redo 默认按「停电恢复够用」记录,变更向量里**不带能唯一定位行的列值**。逻辑复制工具要求打开 supplemental logging:`ADD SUPPLEMENTAL LOG DATA (PRIMARY KEY) COLUMNS` 让每条 UPDATE/DELETE 的 redo 携带主键旧值,`(ALL) COLUMNS` 携带全行旧值。这和 `relreplident` 四档是同一个问题的同构解:PK 档对 DEFAULT 档,ALL COLUMNS 对 FULL,什么都不开对 NOTHING。

第一个分歧出现在「没有主键」时。Oracle 工具的降级链是:主键 → `KEYCOLS` 指定列 → 唯一索引 → **全列作键(all-columns key),而 LOB 列被排除在键之外**——GoldenGate 用全列作键时明确不把 CLOB/BLOB 列算进去,因为 LOB 值不适合当键。也就是说:**Oracle 生态里,LOB 永远不进行身份**。

PG 的 FULL 档走了另一条路:整行进 WAL(第 1 节),TOAST 打平(第 2 节),订阅端**真的逐列比大字段**(第 5 节,类型有等值操作符就能比)。PG 敢这么做的前提在第 4 节那道闸门里写着:`IsIndexUsableForReplicaIdentityFull()` 拒绝「类型缓存给不出等值操作符」的列——**PG 的行身份可以包含任何「有等值操作符」的类型;Oracle 的行身份从机制上就容不下 LOB,因为 CLOB/BLOB 在 SQL 层连等值操作符都不存在**(`clob1 = clob2` 直接报 ORA-00932,内容比较要走 `DBMS_LOB.COMPARE`,而复制工具不做逐行 LOB 比对)。等值操作符的有无,决定了两边行身份的边界。

### 7.2 数据层:旧值到底在不在 redo 里

存储形态先对齐一下:PG 的 TOAST 把超行值切分块存 TOAST 表,行里留指针;Oracle 的 LOB 行内放 locator,值按 chunk 存 LOB segment——`ENABLE STORAGE IN ROW`(默认)下约 4 KB 以内的小 LOB 留在行内,更大的移出去。形态相似,redo 的记录方式完全不同:

- **PG**:FULL 档旧值经 `toast_flatten_tuple` **整个进 WAL**(第 2 节);新值未变更的大列以 `'u'` 标记传语义。订阅端手里的信息自足,不需要回头找发布端要任何东西。
- **Oracle**:UPDATE 一行且不动 LOB 时,redo 里只有行变更,LOB 一个字节都没有;动了 LOB,redo 里是独立的 LOB 写入/擦除记录,带变更的 chunk,但**不带完整旧值**,也不和行的更新记录拼成一份完整行像。即便开了 `(ALL) COLUMNS` supplemental logging,行像里的 LOB 列也只是 locator 层面的存在——旧 LOB 内容不因 supplemental logging 而变完整。

于是订阅侧(或 OGG 的 trail 文件之后)想拿到「变更时刻的完整旧行」,LOB 列**缺货**。工具的补救是**回源抓取**:对缺的 LOB 值向源库发 SELECT 补齐。这引出 PG 方案里根本不存在的第二个问题——**抓到的不一定是变更时刻的值**:回源读的是「抓取那一刻」的数据,若源库在变更事务之后又改了这行,抓来的就是更新的值。GoldenGate 用 `FETCHOPTIONS` 的 `USESNAPSHOT`/`NOUSESNAPSHOT` 二选一:前者按 SCN 闪回一致性读(依赖 undo 保留,undo 不够就是 ORA-01555,抓取失败),后者接受读到新值的风险。这是一笔 PG 不用付的账:**PG 把一致性提前在 WAL 侧买断,FULL 档的 WAL 放大就是全部代价;Oracle 把一致性风险留给抓取时刻,undo 保留与抓取窗口是持续运营的成本**。

DELETE 的对照更尖锐:PG FULL 档删一行,旧行(含打平的 10 MB 大字段)整个进 WAL;Oracle 删一行,redo 里是行删除加 LOB 段的清理操作,那 10 MB 内容一个字节都不进 redo——工具若要「删了什么」的完整旧值,同样只能回源(而源里那行已经没了,抓的是 undo/闪回窗口里的残影)。

### 7.3 等值层:一边逐列比,一边根本不比

订阅端匹配的语义两边也不同:

| | PostgreSQL(FULL 档) | Oracle 生态(GoldenGate 类) |
| --- | --- | --- |
| 定位依据 | 旧元组,PK/RI 索引 → PG 16 起合格普通索引 → 全表扫 | 键值(redo 携带),PK/唯一索引/`KEYCOLS` 直查,否则全列键 |
| 判等方式 | 候选行与旧元组**逐列调等值操作符**(第 5 节) | 键列相等即认定;全列键也只比键,**不比 LOB** |
| LOB 的角色 | TOAST 打平后作为普通列参与逐列比对 | 不进行身份,值靠回源抓取 |
| 值缺失的后果 | 设计上不存在(旧元组自足) | 抓取失败/读到新值,一致性问题后置 |
| 无标识列的表 | FULL 档:带宽换确定性 | all-columns key:LOB 排除,风险敞口留在 LOB 列 |

一句话收拢:**Oracle 方案把「行身份」和「行内容」拆开,身份走键,内容走抓取,LOB 永远属于后者;PG 的 FULL 档把两者合并——旧行本身就是身份,比对本身就是定位**。前者对带宽友好、对一致性敏感;后者反过来。

### 7.4 迁移启示

Oracle→PG 迁移时,三张表对应三个选型:

1. **有健壮主键的业务表**——PG 侧 DEFAULT 档,两边机制同构,零额外成本;
2. **无主键 + 无大字段的表**(代码表、关联表)——FULL 档,代价是每次 UPDATE/DELETE 多写整行,行窄时几乎无感;
3. **无主键 + 大字段表**(Oracle 里的 CLOB/BLOB 日志表、报文表)——这是唯一要坐下来算账的:FULL 档把每次 DML 的旧值整行塞进 WAL,大字段行意味着 WAL 量与 TOAST 读放大的双重账单;Oracle 侧同样的表靠回源抓取,账单在源库 IO 与一致性窗口。**没有免费的档位,只有把代价放在哪一层的区别**。实务上常见的是给这类表补一个业务键(哪怕复合的)转 INDEX 档,或者接受 FULL 档时确认订阅端给它配一把「untoastable 最左列」的普通索引(第 4 节五条资格),让 apply 至少别全表扫。

---

## 8. 实践清单

**选档**:

- 能定唯一键就用 DEFAULT/INDEX——FULL 是给「真的无法定键」的表的,不是「怕麻烦」的借口;
- 用 FULL 时心里放一张账:每次 UPDATE/DELETE 的 WAL 增量 ≈ 整行大小(含 TOAST 内联),写入密集 + 宽表 = 优先修键;
- NOTHING 只适合「这表我不在乎订阅读到不一致」的场景——它的 DELETE 不发布,UPDATE 按新值碰运气(第 4 节搜索元组那条)。

**给 FULL 档配索引**(PG 16+ 生效,commit `89e46da5e51`):

- 最左列选**非 TOASTable 的普通列**(int/bigint/定长类型),映射到远端列;
- 别建部分索引,每列的类型要有等值操作符(自定义类型先验 `=`);
- 五条资格的完整清单见 `IsIndexUsableForReplicaIdentityFull()`(第 4 节),索引只过滤候选,唯一性不要求。

**监控与运维**:

- `update_missing`/`delete_missing` 只出 LOG——订阅端日志要真的有人看,或外接对账;分叉不会拦住复制;
- FULL 档订阅端若在退化全表扫,先看 `pg_stat_subscription` 的滞后与 apply 进程的 I/O,再查关系映射缓存里选中的索引;
- 全行比对对行宽敏感:几百列的宽表 + FULL = 每行 DML 一次全列等值调用,写入高峰期这是 apply worker 的主要 CPU 去处。

---

## 9. 核心机制总结

1. **发布端记全**:`ExtractReplicaIdentity` 按 `relreplident` 四档决定旧值形态;FULL 档无视 `key_required` 恒记整行,且先用 `toast_flatten_tuple` 把外部 TOAST 引用全部内联——旧元组在 WAL 里自足(`src/backend/access/heap/heapam.c:9440`、`src/backend/access/heap/heaptoast.c:343`)。
2. **协议标记三分**:`'O'`(全行旧值)/`'K'`(键投影)/`'N'`(新值),新值里未变更的 TOAST 大列以 `'u'` 传「保留本地」语义——FULL 档的完整性由「旧值打平」与「新值免传」两边合力保证(`src/backend/replication/logical/proto.c:468`、`:812`)。
3. **订阅端三条路**:PK/RI 索引(信任唯一性,命中即取)→ FULL 档合格普通索引(PG 16+,逐候选全行比对)→ 全表扫;索引的每一条资格限制都在为「比对只认类型等值」让路(`src/backend/replication/logical/relation.c:926`、`src/backend/executor/execReplication.c:294`)。
4. **逐列等值操作符**:`tuples_equal` 对每列取类型缓存的 `eq_opr_finfo` 按 collation 调用,NULL 按标识语义处理;PG 10 之前这里曾是逐字节比较,text 假阴性真实存在过——今天的可靠性是 `08859bb5c2c` 修出来的(`src/backend/executor/execReplication.c:312`、`src/backend/utils/adt/datum.c:206`)。
5. **Oracle 把身份与内容拆开**:键定位、LOB 回源抓取,等值层从不碰 LOB(SQL 层 LOB 无等值操作符);PG 的 FULL 档把两者合并,用 WAL 带宽买断一致性。选型的本质是决定代价落在哪一层。

---

## 10. 结尾:带走的产物与下一篇

带走的产物:第 1 节的四档记账表、第 4 节的索引五条资格、第 7.3 节的两条产线对照表、第 8 节的选档与配索引清单。

往下读的路:本文是[Apply Worker：与客户端执行差在哪](./postgresql-apply-vs-client-dml/index.html)的前置——那篇讲 apply 的执行环境(身份、触发器、约束)怎么不同,本文讲它脚下的定位与比对机制,两篇合起来是订阅端 DML 的完整底座;想看本文这条链在整个复制流程里的位置,回到[逻辑复制：一个事务的完整旅程](./postgresql-logical-replication-end-to-end-flow/index.html);TOAST 在写入侧的完整行为(共享语义、MVCC 耦合)在[TOAST 与内核模块](../../L04-access-heap/postgresql-toast-wal-logical-replication/index.html),那篇从表存储角度讲,本文从复制角度讲,互为补集。若你的场景正卡在「Oracle 无主键大表迁 PG」,从第 7.4 节的三张表对照开始落笔。
