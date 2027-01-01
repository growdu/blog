---
description: "在一个真跑的 PostgreSQL 18.7 上验证「一张主表只有一张 TOAST 表」:reltoastrelid 的关联与为 0 的反例、一行两个大字段在 TOAST 表里的真实行、chunk_id 是 OID、每块 1996 字节、先压缩再外置的决策、分区表的每分区一张——全部对着 REL_18_7 源码落点。"
tldr: "一张主表最多一张 TOAST 表(无可 TOAST 列的表一张也没有);多个大字段、多行数据共用它,靠 chunk_id(OID)区分值、chunk_seq 区分块;写入时先压缩后外置,目标是整条元组缩到 TOAST_TUPLE_TARGET,不是逐字段判断;分区表每个分区各有一张。"
difficulty: 3
---

# TOAST：多列共用一张 TOAST 表

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,在真机 PostgreSQL 18.7 上验证主表与 TOAST 表的一对一关联、chunk_id/chunk_seq 的组织方式与写入决策流,对照 REL_18_7 源码 | 2026-12-17 |
| growdu | 2026-12-23 复查重写至深稿基准:沿 INSERT 写入路径逐站补源码证据(heap_prepare_insert 的判定、toaster 四轮决策、toast_save_datum 切块、detoast 读回、删行与 UPDATE 的 chunk 去向),补写入流程图与读回时序图、收束成判定速查表 | 2026-12-23 |

> TOAST 的字节级机制——四种 varlena header、18 字节外部指针的
> 逐字段拆解——已有[TOAST 机制源码级深度拆解](../postgresql-toast-deep-dive/index.html)
> 一篇负责,1800 行,是本合集的机制正本。这篇回答一个更具体的问题:
> **一张表有多个大字段时,TOAST 表里到底是什么样子**。所有实验都在
> 一台真跑的 18.7 上做,输出原样照录。前置:
>
> - [TOAST 机制源码级深度拆解](../postgresql-toast-deep-dive/index.html)——TOAST 指针的字节布局在它 §三,本文不再拆字节
> - [TOAST 与内核模块](../postgresql-toast-wal-logical-replication/index.html)——TOAST 对 WAL 和逻辑复制的额外动作
> - [读一行数据源码级深度拆解](../postgresql-read-a-row-deep-dive/index.html)——主表元组怎么被读出来,外置字段在哪一步被还原

## 一条 200 KB 的 INSERT,一张 8 KB 的页

问题从一个具体数字开始:documents 表的一行,content 字段塞了 200 KB 随机文本。这个库的页是 8192 字节,而堆页有一条硬规矩——一条元组必须完整放进一页,不能拆到第二页。这行数据按理写不进去,实际却写进去了,还能原样读回来。中间那道工序就是 TOAST。

本文沿这条 INSERT 的写入路径回答一个问题:塞不进页的字节去了哪、谁替它们登记与切块、压缩和外置怎么决策、读的时候怎么原样还回来。路径上四站,每站对着 REL_18_7 的源码走。

先立三个数,它们从同一个公式倒推出来:

```c
/* src/include/access/heaptoast.h:23-26 */
#define MaximumBytesPerTuple(tuplesPerPage) \
	MAXALIGN_DOWN((BLCKSZ - \
				   MAXALIGN(SizeOfPageHeaderData + (tuplesPerPage) * sizeof(ItemIdData))) \
				  / (tuplesPerPage))
```

一页扣掉页头与行指针之后想放下 4 条元组,每条最多分到 2032 字节。TOAST 的阈值与外置目标都由这个数推出(常量定义在 `src/include/access/heaptoast.h:TOAST_TUPLES_PER_PAGE`):

- **TOAST_TUPLE_THRESHOLD ≈ 2032 字节**:超过它,这条元组要进 toaster——执行 TOAST 处理的那段代码——走一遍;
- **TOAST_TUPLE_TARGET ≈ 2032 字节**:压缩与外置要把整条元组缩回的目标;
- **TOAST_TUPLE_TARGET_MAIN ≈ 8160 字节**:MAIN 存储列的专用目标,放宽到「一页放得下的最大元组」,定义在 `src/include/access/heaptoast.h:TOAST_TUPLE_TARGET_MAIN`。

那条 INSERT 从执行器走到堆这一层,第一个判定在 heap_prepare_insert(`src/backend/access/heap/heapam.c:heap_prepare_insert`,heap_insert 的准备函数)末尾:

```c
/* src/backend/access/heap/heapam.c:2327-2341 */
	/*
	 * If the new tuple is too big for storage or contains already toasted
	 * out-of-line attributes from some other relation, invoke the toaster.
	 */
	if (relation->rd_rel->relkind != RELKIND_RELATION &&
		relation->rd_rel->relkind != RELKIND_MATVIEW)
	{
		/* toast table entries should never be recursively toasted */
		Assert(!HeapTupleHasExternal(tup));
		return tup;
	}
	else if (HeapTupleHasExternal(tup) || tup->t_len > TOAST_TUPLE_THRESHOLD)
		return heap_toast_insert_or_update(relation, tup, NULL, options);
	else
		return tup;
```

这 15 行给了两个信息。其一,进 toaster 的条件是「元组里已有外置字段,或 t_len 超过 2032 字节」——200 KB 远超,必进。其二,TOAST 表自己的行直接原样返回,注释一句 toast table entries should never be recursively toasted 点破原因:TOAST 表不设 TOAST,递归没有出路。

写入路径上的四站如下,后文逐站拆:

```mermaid
flowchart TB
    INS["一条 200 KB 的 INSERT<br/>t_len ≈ 200 KB"] --> GATE{"heap_prepare_insert 的判定<br/>heapam.c:2338"}
    GATE -->|"超过阈值"| TOASTER["heap_toast_insert_or_update<br/>heaptoast.c:96<br/>四轮压缩与外置"]
    GATE -->|"装得下"| PAGE["原样交给 heap_insert<br/>落主表页"]
    TOASTER --> SAVE["toast_save_datum<br/>toast_internals.c:120<br/>切块写入 TOAST 表"]
    SAVE --> HEAP["行内只留 18 字节指针<br/>改完的元组交给 heap_insert 落页"]
```

四站对应四个问题:那张表从哪来(下一节)、chunk 在表里长什么样(「现场」一节)、搬不搬怎么决策(「决策」一节)、读的时候怎么还原(「读回」一节)。

## 那张表从哪来:建表流程顺手办的

外置要去的那张表,不是写大字段时现找的,是 CREATE TABLE 的建表流程末尾顺手创建的。入口 NewRelationCreateToastTable(`toasting.c:NewRelationCreateToastTable`);ALTER TABLE 补建走同文件的 AlterTableCreateToastTable(`AlterTableCreateToastTable`)。

两者都汇入 create_toast_table,先过两道检查:主表的 reltoastrelid 已非 0 就直接返回;再由 needs_toast_table 判断这张表要不要。

TOAST 表的名字与三列,在同一段代码里出来:

```c
/* src/backend/catalog/toasting.c:198-216 */
	snprintf(toast_relname, sizeof(toast_relname),
			 "pg_toast_%u", relOid);
	snprintf(toast_idxname, sizeof(toast_idxname),
			 "pg_toast_%u_index", relOid);

	/* this is pretty painful...  need a tuple descriptor */
	tupdesc = CreateTemplateTupleDesc(3);
	TupleDescInitEntry(tupdesc, (AttrNumber) 1,
					   "chunk_id",
					   OIDOID,
					   -1, 0);
	TupleDescInitEntry(tupdesc, (AttrNumber) 2,
					   "chunk_seq",
					   INT4OID,
					   -1, 0);
	TupleDescInitEntry(tupdesc, (AttrNumber) 3,
					   "chunk_data",
					   BYTEAOID,
					   -1, 0);
```

名字是 `pg_toast_<主表oid>`,放在 pg_toast 命名空间;索引同名加 `_index` 后缀。三列逐个注册:chunk_id 是 OID、chunk_seq 是 int4、chunk_data 是 bytea。紧接着有一段著名的自我提醒:

```c
// src/backend/catalog/toasting.c:218-225
	/*
	 * Ensure that the toast table doesn't itself get toasted, or we'll be
	 * toast :-(.  This is essential for chunk_data because type bytea is
	 * toastable; hit the other two just to be sure.
	 */
	TupleDescAttr(tupdesc, 0)->attstorage = TYPSTORAGE_PLAIN;
	TupleDescAttr(tupdesc, 1)->attstorage = TYPSTORAGE_PLAIN;
	TupleDescAttr(tupdesc, 2)->attstorage = TYPSTORAGE_PLAIN;
```

TOAST 表绝不能被 TOAST,否则递归无解——三列全部强制 TYPSTORAGE_PLAIN,再补一行 attcompression 置为无效(`src/backend/catalog/toasting.c:create_toast_table`),压缩一并禁用。

索引只有一个,两列联合唯一,由 index_create 建出(`create_toast_table()`)。为什么 (chunk_id, chunk_seq) 两列都要进索引,`src/backend/catalog/toasting.c:create_toast_table` 的注释自己说了。

只按 chunk_id 建单列索引,常规读写照样能跑,但切片读取要靠 chunk_seq 才能直接定位到某一块;唯一性则挡住「chunk 的 OID 重复」这种不该发生的事。

现场核实第一件事:这个唯一索引在 pg_indexes 视图里看不到(TOAST 表在 pg_toast 命名空间,不是可见模式),要查得走 pg_index:

```sql
SELECT pg_get_indexdef(indexrelid) FROM pg_index
WHERE indrelid = 'pg_toast.pg_toast_65662'::regclass;
```

```text
CREATE UNIQUE INDEX pg_toast_65662_index
  ON pg_toast.pg_toast_65662 USING btree (chunk_id, chunk_seq)
```

第二件事:主表与 TOAST 表的关联,登记只有一处。建表末尾把 TOAST 表的 OID 写回主表的 pg_class 行:

```c
/* src/backend/catalog/toasting.c:332-347 */
	/*
	 * Store the toast table's OID in the parent relation's pg_class row
	 */
	class_rel = table_open(RelationRelationId, RowExclusiveLock);

	if (!IsBootstrapProcessingMode())
	{
		/* normal case, use a transactional update */
		reltup = SearchSysCacheCopy1(RELOID, ObjectIdGetDatum(relOid));
		if (!HeapTupleIsValid(reltup))
			elog(ERROR, "cache lookup failed for relation %u", relOid);

		((Form_pg_class) GETSTRUCT(reltup))->reltoastrelid = toast_relid;

		CatalogTupleUpdate(class_rel, &reltup->t_self, reltup);
	}
```

pg_class 里关联 TOAST 表的字段就这一个(`src/include/catalog/pg_class.h:CATALOG`,注释注明没有时取 0),没有别的登记。查出来就是这样:

```sql
SELECT c.oid, c.relname, c.reltoastrelid, t.relname AS toast_table
FROM pg_class c LEFT JOIN pg_class t ON t.oid = c.reltoastrelid
WHERE c.relname = 'documents';
```

```text
  oid  |  relname  | reltoastrelid |  toast_table
-------+-----------+---------------+----------------
 65662 | documents |         65666 | pg_toast_65662
```

TOAST 表的名字就是 `pg_toast_<主表oid>`,从查询输出对上了源码里的 snprintf。

「最多一张」的反例之一:没有任何可 TOAST 列的表,reltoastrelid 是 0。plain_ints 全是 int4,定长类型不可 TOAST。

判定在堆 AM 的回调 heapam_relation_needs_toast_table(`src/backend/access/heap/heapam_handler.c:heapam_relation_needs_toast_table`)里:attstorage 为 PLAIN 的列不算可 TOAST 列,一列都没有,直接返回 false,建表时连 TOAST 表都不建:

```c
/* src/backend/access/heap/heapam_handler.c:2067-2082 */
		if (maxlen < 0)
			maxlength_unknown = true;
		else
			data_length += maxlen;
		if (att->attstorage != TYPSTORAGE_PLAIN)
			has_toastable_attrs = true;
		}
	}
	if (!has_toastable_attrs)
		return false;			/* nothing to toast? */
	if (maxlength_unknown)
		return true;			/* any unlimited-length attrs? */
	tuple_length = MAXALIGN(SizeofHeapTupleHeader +
							BITMAPLEN(tupdesc->natts)) +
		MAXALIGN(data_length);
	return (tuple_length > TOAST_TUPLE_THRESHOLD);
```

```text
  relname   | reltoastrelid
------------+---------------
 documents  |         65666
 plain_ints |             0
```

这段判定还解释了一个细节:varchar(20) 这种定了上限的小列,最大元组算出来到不了阈值,同样一张 TOAST 表都没有——注释里那句「We don't want to create a toast table for something like f1 varchar(20)」(`heapam_handler.c:heapam_relation_needs_toast_table`)。

建表的最后一步为后面的删行与 DROP 清理做了准备:注册一条内部依赖,主表删除时 TOAST 表跟着删:

```c
/* src/backend/catalog/toasting.c:373-387 */
	/*
	 * Register dependency from the toast table to the main, so that the toast
	 * table will be deleted if the main is.  Skip this in bootstrap mode.
	 */
	if (!IsBootstrapProcessingMode())
	{
		baseobject.classId = RelationRelationId;
		baseobject.objectId = relOid;
		baseobject.objectSubId = 0;
		toastobject.classId = RelationRelationId;
		toastobject.objectId = toast_relid;
		toastobject.objectSubId = 0;

		recordDependencyOn(&toastobject, &baseobject, DEPENDENCY_INTERNAL);
	}
```

## 现场:一行两个大字段,TOAST 表里的行

机构就绪,回到那条 INSERT。建一张两个大字段列的表,插三行,每行故意用不同的「压缩友好度」——为什么这么插,「决策」一节细说,先看结果:

```sql
INSERT INTO documents VALUES
  (1, repeat('A', 100000), decode(repeat('DEADBEEF', 12000), 'hex')),
  (2, repeat('B', 100000),
      (SELECT decode(string_agg(md5(random()::text), ''), 'hex')
       FROM generate_series(1, 6250))),            -- 约 100KB 真随机
  (3, (SELECT string_agg(md5(random()::text), '')
       FROM generate_series(1, 6250)), NULL);      -- 约 200KB 随机文本
```

三行各字段的实际存储尺寸(pg_column_size,按落盘形态计):

```text
 id | content_stored | image_stored
----+----------------+--------------
  1 |           1156 |          563
  2 |           1156 |       100000
  3 |         200000 |
```

此刻 TOAST 表的全部行:

```text
 chunk_id | chunk_seq | data_bytes
----------+-----------+------------
    65673 |         0 |       1996
    65673 |         1 |       1996
    ...（中间省略）...
    65673 |        50 |       1996
    65674 |         0 |       1996
    ...（中间省略）...
    65674 |       100 |      <末块,不满>
```

按 chunk_id 分组:

```text
 chunk_id | chunks | total_bytes | last_seq
----------+--------+-------------+----------
    65673 |     51 |      100000 |       50
    65674 |    101 |      200000 |       100
```

这组输出落到实处的,逐条对应源码:

- **两个 chunk_id,来自两行数据的不同列**:65673 是行 2 的 image(bytea,100 KB),65674 是行 3 的 content(text,200 KB)。同一张 TOAST 表,列不同、行不同,互不干扰——区分它们的就是 (chunk_id, chunk_seq) 那个唯一索引。
- **chunk_id 是 OID,不是普通序号**:取值紧贴 documents 的 oid 65662,因为 chunk_id 与建表对象共用同一个全局 OID 计数器,分配动作在 toast_save_datum(`src/backend/access/common/toast_internals.c:toast_save_datum`)里:

```c
// src/backend/access/common/toast_internals.c:232-235
		toast_pointer.va_valueid =
			GetNewOidWithIndex(toastrel,
							   RelationGetRelid(toastidxs[validIndex]),
							   (AttrNumber) 1);
```

GetNewOidWithIndex 从全局 OID 计数器取值(`src/backend/catalog/catalog.c:GetNewOidWithIndex` 的 GetNewObjectId),再拿 TOAST 表自己的唯一索引查重。新值 OID 与同段创建的对象紧挨着——紧贴 documents 的 65662 是正常现象,不是撞号。

- **每块 1996 字节**:TOAST_MAX_CHUNK_SIZE 的公式在 `EXTERN_TUPLES_PER_PAGE`。思路是先算一页放下 4 条满尺寸 toast 元组(EXTERN_TUPLES_PER_PAGE = 4,`src/include/access/heaptoast.h:EXTERN_TUPLES_PER_PAGE`)时每条的字节,再减去堆元组头、OID、int32、varlena 头各自要占的份:

```c
/* src/include/access/heaptoast.h:80-89 */
#define EXTERN_TUPLES_PER_PAGE	4	/* tweak only this */

#define EXTERN_TUPLE_MAX_SIZE	MaximumBytesPerTuple(EXTERN_TUPLES_PER_PAGE)

#define TOAST_MAX_CHUNK_SIZE	\
	(EXTERN_TUPLE_MAX_SIZE -							\
	 MAXALIGN(SizeofHeapTupleHeader) -					\
	 sizeof(Oid) -										\
	 sizeof(int32) -									\
	 VARHDRSZ)
```

8 KB 页上算出来正好 1996:2032 减 24(对齐后的元组头)、再减 4、4、4。公式上方注释有一句 NB:Changing TOAST_MAX_CHUNK_SIZE requires an initdb——块尺寸变了,已有 TOAST 表里的行就对不上号。

值的分配与块的切分都在 toast_save_datum 一个函数里。切块循环每轮四步:取一块、记序号、装元组、写堆:

```c
/* src/backend/access/common/toast_internals.c:307-326 */
	while (data_todo > 0)
	{
		int			i;

		CHECK_FOR_INTERRUPTS();

		/*
		 * Calculate the size of this chunk
		 */
		chunk_size = Min(TOAST_MAX_CHUNK_SIZE, data_todo);

		/*
		 * Build a tuple and store it
		 */
		t_values[1] = Int32GetDatum(chunk_seq++);
		SET_VARSIZE(&chunk_data, chunk_size + VARHDRSZ);
		memcpy(VARDATA(&chunk_data), data_p, chunk_size);
		toasttup = heap_form_tuple(toasttupDesc, t_values, t_isnull);

		heap_insert(toastrel, toasttup, mycid, options, NULL);
```

chunk_size 取 TOAST_MAX_CHUNK_SIZE 与 data_todo 里小的那个,末块自然不满;chunk_seq 从 0 起每轮自增;每块走一次 heap_insert——TOAST 表里一条 chunk 就是一条堆元组。「200 KB 的字段在 TOAST 表里是 101 行」由此而来:200000 / 1996 = 100.2,向上取整。

循环结束后,函数把去向信息装进指针再返回。`src/backend/access/common/toast_internals.c:toast_save_datum` 把 va_toastrelid、va_valueid、原始长度与压缩标记装进 TOAST_POINTER_SIZE(18 字节)的结构——这就是主表行里留下的全部东西。

「同一行两个大字段」再补一帧:行 4 的 content 与 image 都填不可压缩数据:

```text
 chunk_id | chunks | total
----------+--------+--------
    65675 |    101 | 200000    -- 行4 的 content
    65676 |     51 | 100000    -- 行4 的 image
```

一行、两个外置字段,TOAST 表里就是两个独立 chunk_id、两组连续 chunk_seq。主表元组里两个字段各持一个 18 字节指针,互不相干——指针里带着 TOAST 表 OID、chunk_id、原始长度和存储方式,读的时候按指针逐个还原(字节布局见深度拆解篇 §三)。读取侧对使用者完全透明:

```sql
SELECT id, octet_length(content) AS content_logical,
       octet_length(image) AS image_logical
FROM documents WHERE id = 4;
-- 200000 | 100000   分毫不差地还原
```

## 决策:四轮,不是「超 2KB 就搬」

回到现场那三行——转折在第一行。repeat('A', 100000) 原始 100 KB,落盘只有 1156 字节:lz4 把重复字符压垮,压完塞得进一条堆元组,于是它**根本没进 TOAST 表**(全量行里没有它的 chunk_id)。100 KB 的字段留在主表行内,以压缩形态存储。

这个观察推翻了一个流传很广的简化:「字段超过 2 KB 就搬走」。TOAST 的决策对象是**整条元组的落盘尺寸**,流程的完整注释写在 heap_toast_insert_or_update(`src/backend/access/heap/heaptoast.c:heap_toast_insert_or_update`)入口处,四轮一目了然:

```c
/* src/backend/access/heap/heaptoast.c:159-177 */
	/* ----------
	 * Compress and/or save external until data fits into target length
	 *
	 *	1: Inline compress attributes with attstorage EXTENDED, and store very
	 *	   large attributes with attstorage EXTENDED or EXTERNAL external
	 *	   immediately
	 *	2: Store attributes with attstorage EXTENDED or EXTERNAL external
	 *	3: Inline compress attributes with attstorage MAIN
	 *	4: Store attributes with attstorage MAIN external
	 * ----------
	 */

	/* compute header overhead --- this should match heap_form_tuple() */
	hoff = SizeofHeapTupleHeader;
	if ((ttc.ttc_flags & TOAST_HAS_NULLS) != 0)
		hoff += BITMAPLEN(numAttrs);
	hoff = MAXALIGN(hoff);
	/* now convert to a limit on the tuple data size */
	maxDataLen = RelationGetToastTupleTarget(rel, TOAST_TUPLE_TARGET) - hoff;
```

第一轮之前先算 maxDataLen:目标 2032 减去元组头的实际开销。这个目标不是死的,表级 reloption toast_tuple_target 可以改(`src/include/utils/rel.h:RelationGetToastTupleTarget`,没设时才落到 TOAST_TUPLE_TARGET)——大字段多的表常把它调大,减少无谓外置:

```c
/* src/include/utils/rel.h:362-368 */
/*
 * RelationGetToastTupleTarget
 *		Returns the relation's toast_tuple_target.  Note multiple eval of argument!
 */
#define RelationGetToastTupleTarget(relation, defaulttarg) \
	((relation)->rd_options ? \
	 ((StdRdOptions *) (relation)->rd_options)->toast_tuple_target : (defaulttarg))
```

每轮的执行单元是同两个动作:找「最大的那一条字段」下手,然后压缩或外置。「找最大」在 toast_tuple_find_biggest_attribute(`toast_helper.c:toast_tuple_find_biggest_attribute`):挑出尺寸超过 MAXALIGN(TOAST_POINTER_SIZE) 的可处理列,返回最大的一个——不是逐列过阈值,是先处理最大的:

```c
/* src/backend/access/table/toast_helper.c:194-216 */
	for (i = 0; i < numAttrs; i++)
	{
		Form_pg_attribute att = TupleDescAttr(tupleDesc, i);

		if ((ttc->ttc_attr[i].tai_colflags & skip_colflags) != 0)
			continue;
		if (VARATT_IS_EXTERNAL(DatumGetPointer(ttc->ttc_values[i])))
			continue;			/* can't happen, toast_action would be PLAIN */
		if (for_compression &&
			VARATT_IS_COMPRESSED(DatumGetPointer(ttc->ttc_values[i])))
			continue;
		if (check_main && att->attstorage != TYPSTORAGE_MAIN)
			continue;
		if (!check_main && att->attstorage != TYPSTORAGE_EXTENDED &&
			att->attstorage != TYPSTORAGE_EXTERNAL)
			continue;

		if (ttc->ttc_attr[i].tai_size > biggest_size)
		{
			biggest_attno = i;
			biggest_size = ttc->ttc_attr[i].tai_size;
		}
	}
```

压缩在 toast_compress_datum(`toast_compress_datum()`)里做:按列的压缩方法分派给 pglz 或 lz4(`src/backend/access/common/toast_internals.c:toast_compress_datum`),压完还要复核——收益不足就当没压:

```c
/* src/backend/access/common/toast_internals.c:82-104 */
	/*
	 * We recheck the actual size even if compression reports success, because
	 * it might be satisfied with having saved as little as one byte in the
	 * compressed data --- which could turn into a net loss once you consider
	 * header and alignment padding.  Worst case, the compressed format might
	 * require three padding bytes (plus header, which is included in
	 * VARSIZE(tmp)), whereas the uncompressed format would take only one
	 * header byte and no padding if the value is short enough.  So we insist
	 * on a savings of more than 2 bytes to ensure we have a gain.
	 */
	if (VARSIZE(tmp) < valsize - 2)
	{
		/* successful compression */
		Assert(cmid != TOAST_INVALID_COMPRESSION_ID);
		TOAST_COMPRESS_SET_SIZE_AND_COMPRESS_METHOD(tmp, valsize, cmid);
		return PointerGetDatum(tmp);
	}
	else
	{
		/* incompressible data */
		pfree(tmp);
		return PointerGetDatum(NULL);
	}
```

判据是「省下要超过 2 字节」:压缩头部与对齐填充可能吃掉收益,不足就返回 NULL,调用方把这条列标记 INCOMPRESSIBLE(`toast_helper.c:toast_tuple_try_compression`),后续轮次不再碰它。repeat('A') 压到 1156 字节能内联,随机数据压不动只能外置——分野就在这一步。

外置换 toast_tuple_externalize(`src/backend/access/table/toast_helper.c:toast_tuple_externalize`)执行:把字段值替换成 toast_save_datum 的返回值,也就是那个 18 字节指针:

```c
/* src/backend/access/table/toast_helper.c:255-269 */
void
toast_tuple_externalize(ToastTupleContext *ttc, int attribute, int options)
{
	Datum	   *value = &ttc->ttc_values[attribute];
	Datum		old_value = *value;
	ToastAttrInfo *attr = &ttc->ttc_attr[attribute];

	attr->tai_colflags |= TOASTCOL_IGNORE;
	*value = toast_save_datum(ttc->ttc_rel, old_value, attr->tai_oldexternal,
							  options);
	if ((attr->tai_colflags & TOASTCOL_NEEDS_FREE) != 0)
		pfree(DatumGetPointer(old_value));
	attr->tai_colflags |= TOASTCOL_NEEDS_FREE;
	ttc->ttc_flags |= (TOAST_NEEDS_CHANGE | TOAST_NEEDS_FREE);
}
```

四轮的差异只在「轮到谁」与「目标多宽」。第一轮处理 EXTENDED 列:先压缩,若压缩后这个字段单独仍超过 maxDataLen,当场外置——注释说得直白,免得去压别的字段白费功夫。

第二轮把仍行内的 EXTENDED/EXTERNAL 列直接外置,直到数据区缩进目标。第三轮才轮到 MAIN 列压缩(`src/backend/access/heap/heaptoast.c:heap_toast_insert_or_update`,与第二轮同构,只是 find_biggest_attribute 的 check_main 参数换 true、动作换成压缩)。

第四轮外置 MAIN,目标放宽到 TOAST_TUPLE_TARGET_MAIN:

```c
/* src/backend/access/heap/heaptoast.c:184-219 */
	while (heap_compute_data_size_ext(tupleDesc,
									  toast_values, toast_isnull,
									  true) > maxDataLen)
	{
		int			biggest_attno;

		biggest_attno = toast_tuple_find_biggest_attribute(&ttc, true, false);
		if (biggest_attno < 0)
			break;

		/*
		 * Attempt to compress it inline, if it has attstorage EXTENDED
		 */
		if (TupleDescAttr(tupleDesc, biggest_attno)->attstorage == TYPSTORAGE_EXTENDED)
			toast_tuple_try_compression(&ttc, biggest_attno);
		else
		{
			/*
			 * has attstorage EXTERNAL, ignore on subsequent compression
			 * passes
			 */
			toast_attr[biggest_attno].tai_colflags |= TOASTCOL_INCOMPRESSIBLE;
		}

		/*
		 * If this value is by itself more than maxDataLen (after compression
		 * if any), push it out to the toast table immediately, if possible.
		 * This avoids uselessly compressing other fields in the common case
		 * where we have one long field and several short ones.
		 *
		 * XXX maybe the threshold should be less than maxDataLen?
		 */
		if (toast_attr[biggest_attno].tai_size > maxDataLen &&
			rel->rd_rel->reltoastrelid != InvalidOid)
			toast_tuple_externalize(&ttc, biggest_attno, options);
	}
```

```c
/* src/backend/access/heap/heaptoast.c:221-237 */
	/*
	 * Second we look for attributes of attstorage EXTENDED or EXTERNAL that
	 * are still inline, and make them external.  But skip this if there's no
	 * toast table to push them to.
	 */
	while (heap_compute_data_size_ext(tupleDesc,
									  toast_values, toast_isnull,
									  true) > maxDataLen &&
		   rel->rd_rel->reltoastrelid != InvalidOid)
	{
		int			biggest_attno;

		biggest_attno = toast_tuple_find_biggest_attribute(&ttc, false, false);
		if (biggest_attno < 0)
			break;
		toast_tuple_externalize(&ttc, biggest_attno, options);
	}
```

```c
/* src/backend/access/heap/heaptoast.c:256-275 */
	/*
	 * Finally we store attributes of type MAIN externally.  At this point we
	 * increase the target tuple size, so that MAIN attributes aren't stored
	 * externally unless really necessary.
	 */
	maxDataLen = TOAST_TUPLE_TARGET_MAIN - hoff;

	while (heap_compute_data_size_ext(tupleDesc,
									  toast_values, toast_isnull,
									  true) > maxDataLen &&
		   rel->rd_rel->reltoastrelid != InvalidOid)
	{
		int			biggest_attno;

		biggest_attno = toast_tuple_find_biggest_attribute(&ttc, false, true);
		if (biggest_attno < 0)
			break;

		toast_tuple_externalize(&ttc, biggest_attno, options);
	}
```

```mermaid
flowchart TB
    IN["进入 toaster<br/>maxDataLen ≈ 2032 - 24 = 2008"] --> R1{"Round 1<br/>数据区还大于 maxDataLen?"}
    R1 -->|"是"| A1["挑最大的 EXTENDED 字段压缩<br/>压缩后单字段仍超标就立即外置"]
    A1 --> R1
    R1 -->|"否"| R2{"Round 2<br/>还大于 maxDataLen?"}
    R2 -->|"是"| A2["把仍行内的 EXTENDED / EXTERNAL<br/>最大字段外置"]
    A2 --> R2
    R2 -->|"否"| R34["Round 3 / 4 只轮到 MAIN<br/>先压缩,目标放宽到 8160 再外置"]
    R34 --> OUT["TOAST_NEEDS_CHANGE 置位才重排元组<br/>否则原元组原样返回"]
```

四轮跑完,`src/backend/access/heap/heaptoast.c:heap_toast_insert_or_update` 只在 TOAST_NEEDS_CHANGE 置位时重建元组,否则原元组原样返回——多数小 INSERT 走完四轮,一行没动。

列能不能被这样处理,由列的存储策略决定,pg_attribute.attstorage 一个字母一列,四个取值的定义:

```c
/* src/include/catalog/pg_type.h:307-310 */
#define  TYPSTORAGE_PLAIN		'p' /* type not prepared for toasting */
#define  TYPSTORAGE_EXTERNAL	'e' /* toastable, don't try to compress */
#define  TYPSTORAGE_EXTENDED	'x' /* fully toastable */
#define  TYPSTORAGE_MAIN		'm' /* like 'x' but try to store inline */
```

默认建表的 content/image 都是 x(EXTENDED,压缩+允许外置)。想强制某列永不压缩用 EXTERNAL,永不外置用 PLAIN——塞不下时 heap_insert 在分页前就报 row is too big(`hio.c:RelationGetBufferForTuple`),上限是 MaxHeapTupleSize ≈ 8160。

想「尽量留行内」用 MAIN。四个档的完整行为表在深度拆解篇 §1.2。现场验证:

```text
 attname | attstorage
---------+------------
 id      | p
 content | x
 image   | x
```

## 读回:18 字节指针怎么变回 200 KB

还原的公共入口是 detoast_attr(`detoast_attr()`),它按指针形态分派:ONDISK 外部指针交给 toast_fetch_datum 取回,取回后若是压缩形态再解压(`src/backend/access/common/detoast.c:detoast_attr`)。

行内压缩值直接走 toast_decompress_datum(`detoast.c:detoast_attr`);短头部值转成 4 字节头。外部指针那支的完整函数:

```c
/* src/backend/access/common/detoast.c:351-385 */
static struct varlena *
toast_fetch_datum(struct varlena *attr)
{
	Relation	toastrel;
	struct varlena *result;
	struct varatt_external toast_pointer;
	int32		attrsize;

	if (!VARATT_IS_EXTERNAL_ONDISK(attr))
		elog(ERROR, "toast_fetch_datum shouldn't be called for non-ondisk datums");

	/* Must copy to access aligned fields */
	VARATT_EXTERNAL_GET_POINTER(toast_pointer, attr);

	attrsize = VARATT_EXTERNAL_GET_EXTSIZE(toast_pointer);

	result = (struct varlena *) palloc(attrsize + VARHDRSZ);

	if (VARATT_EXTERNAL_IS_COMPRESSED(toast_pointer))
		SET_VARSIZE_COMPRESSED(result, attrsize + VARHDRSZ);
	else
		SET_VARSIZE(result, attrsize + VARHDRSZ);

	if (attrsize == 0)
		return result;			/* Probably shouldn't happen, but just in
								 * case. */

	/*
	 * Open the toast relation and its indexes
	 */
	toastrel = table_open(toast_pointer.va_toastrelid, AccessShareLock);

	/* Fetch all chunks */
	table_relation_fetch_toast_slice(toastrel, toast_pointer.va_valueid,
									 attrsize, 0, attrsize, result);
```

两处细节值得停一下。一是打开 TOAST 表用的是指针里的 va_toastrelid——去向记在指针自己身上,不从主表反查;二是整段还原也是走切片读取的接口,只是 offset 0、length 全长。

真正的取块与拼装在 heap_fetch_toast_slice(`src/backend/access/heap/heaptoast.c:heap_fetch_toast_slice`)里。总块数由数据尺寸反推;切片读时起止块号也算得出来,只捞需要的块:

```c
/* src/backend/access/heap/heaptoast.c:649-664 */
	int32		expectedchunk;
	int32		totalchunks = ((attrsize - 1) / TOAST_MAX_CHUNK_SIZE) + 1;
	int			startchunk;
	int			endchunk;
	int			num_indexes;
	int			validIndex;

	/* Look for the valid index of toast relation */
	validIndex = toast_open_indexes(toastrel,
									AccessShareLock,
									&toastidxs,
									&num_indexes);

	startchunk = sliceoffset / TOAST_MAX_CHUNK_SIZE;
	endchunk = (sliceoffset + slicelength - 1) / TOAST_MAX_CHUNK_SIZE;
	Assert(endchunk <= totalchunks);
```

拼装时逐块校验:序号不连续、块尺寸不对、块缺失,一律报 DATA_CORRUPTED。chunk_seq 因此不只是排序键,还是完整性契约:

```c
/* src/backend/access/heap/heaptoast.c:750-771 */
		if (curchunk != expectedchunk)
			ereport(ERROR,
					(errcode(ERRCODE_DATA_CORRUPTED),
					 errmsg_internal("unexpected chunk number %d (expected %d) for toast value %u in %s",
									 curchunk, expectedchunk, valueid,
									 RelationGetRelationName(toastrel))));
		if (curchunk > endchunk)
			ereport(ERROR,
					(errcode(ERRCODE_DATA_CORRUPTED),
					 errmsg_internal("unexpected chunk number %d (out of range %d..%d) for toast value %u in %s",
									 curchunk,
									 startchunk, endchunk, valueid,
									 RelationGetRelationName(toastrel))));
		expected_size = curchunk < totalchunks - 1 ? TOAST_MAX_CHUNK_SIZE
			: attrsize - ((totalchunks - 1) * TOAST_MAX_CHUNK_SIZE);
		if (chunksize != expected_size)
			ereport(ERROR,
					(errcode(ERRCODE_DATA_CORRUPTED),
					 errmsg_internal("unexpected chunk size %d (expected %d) in chunk %d of %d for toast value %u in %s",
									 chunksize, expected_size,
									 curchunk, totalchunks, valueid,
									 RelationGetRelationName(toastrel))));
```

只取片段的读取(比如 substr)走切边路径 toast_fetch_datum_slice(`src/backend/access/common/detoast.c:toast_fetch_datum_slice`),按上面的 startchunk/endchunk 只读区间内的块,不必整段捞回。

压缩值是例外:压缩后的数据只能整段解压,片段请求只许取前缀,`src/backend/access/common/detoast.c:toast_fetch_datum_slice` 的 Assert 明确禁止其余情形。

整条读回路径串起来:

```mermaid
sequenceDiagram
    participant Q as 执行器 heap_getattr
    participant D as detoast_attr<br/>detoast.c:125
    participant F as toast_fetch_datum<br/>detoast.c:352
    participant IX as TOAST 唯一索引<br/>(chunk_id, chunk_seq)
    participant TT as TOAST 表堆页

    Q->>D: 18 字节外部指针
    D->>F: VARATT_IS_EXTERNAL_ONDISK 为真
    F->>IX: 按指针里的 va_valueid 等值扫描
    IX-->>F: chunk_seq 0..N-1 按序返回
    F->>TT: 取 chunk_data 拼进 result
    TT-->>F: 每块 1996 字节,末块不满
    F-->>D: 还原后的 varlena
    D->>D: va_extinfo 若标记压缩<br/>再走 toast_decompress_datum
    D-->>Q: 逻辑值原样交回
```

## 删行与更新:chunk 怎么处理

外置字段的生命周期挂在主行上。删掉行 4,它的两个 chunk_id 随之消失:

```sql
DELETE FROM documents WHERE id = 4;
SELECT count(*) FROM pg_toast.pg_toast_65662 WHERE chunk_id > 65674;
-- 0
```

删除的执行单元是 heap_toast_delete(`src/backend/access/heap/heaptoast.c:heap_toast_delete`):把主元组拆成字段,对每个外置值调 toast_delete_external——后者按指针找到 TOAST 表,等值扫描 chunk_id,逐条删除(`toast_internals.c:toast_delete_datum`):

```c
/* src/backend/access/common/toast_internals.c:417-441 */
	/*
	 * Setup a scan key to find chunks with matching va_valueid
	 */
	ScanKeyInit(&toastkey,
				(AttrNumber) 1,
				BTEqualStrategyNumber, F_OIDEQ,
				ObjectIdGetDatum(toast_pointer.va_valueid));

	/*
	 * Find all the chunks.  (We don't actually care whether we see them in
	 * sequence or not, but since we've already locked the index we might as
	 * well use systable_beginscan_ordered.)
	 */
	toastscan = systable_beginscan_ordered(toastrel, toastidxs[validIndex],
										   get_toast_snapshot(), 1, &toastkey);
	while ((toasttup = systable_getnext_ordered(toastscan, ForwardScanDirection)) != NULL)
	{
		/*
		 * Have a chunk, delete it
		 */
		if (is_speculative)
			heap_abort_speculative(toastrel, &toasttup->t_self);
		else
			simple_heap_delete(toastrel, &toasttup->t_self);
	}
```

「TOAST 表跟着主表走」还有一层:DROP 主表时,带走 TOAST 表的不是这段删除代码,而是建表时登记的内部依赖(`toasting.c:create_toast_table`,DEPENDENCY_INTERNAL)——依赖系统直接把 TOAST 表连同它的索引一起删掉。

UPDATE 的规则更细。toast_tuple_init 在进入四轮之前先比对新旧两版:旧值是 ONDISK 外部指针、且新值的指针与它逐字节相同(memcmp),就沿用旧指针,TOAST 侧什么都不做;变了(或置空)才标 NEEDS_DELETE_OLD,清理阶段删旧 chunk:

```c
/* src/backend/access/table/toast_helper.c:73-98 */
			if (att->attlen == -1 && !ttc->ttc_oldisnull[i] &&
				VARATT_IS_EXTERNAL_ONDISK(old_value))
			{
				if (ttc->ttc_isnull[i] ||
					!VARATT_IS_EXTERNAL_ONDISK(new_value) ||
					memcmp(old_value, new_value,
						   VARSIZE_EXTERNAL(old_value)) != 0)
				{
					/*
					 * The old external stored value isn't needed any more
					 * after the update
					 */
					ttc->ttc_attr[i].tai_colflags |= TOASTCOL_NEEDS_DELETE_OLD;
					ttc->ttc_flags |= TOAST_NEEDS_DELETE_OLD;
				}
				else
				{
					/*
					 * This attribute isn't changed by this update so we reuse
					 * the original reference to the old value in the new
					 * tuple.
					 */
					ttc->ttc_attr[i].tai_colflags |= TOASTCOL_IGNORE;
					continue;
				}
			}
```

「外置字段没变的行,TOAST 侧不动」由此是源码写明的行为。UPDATE 调用 toaster 的点在 heap_update 里,need_toast 置位时传入旧元组(`src/backend/access/heap/heapam.c:heap_update`),四轮与 INSERT 共用同一段代码。

膨胀的常见根源由此可推:大字段频繁小改,每改一次就是一轮「删旧 chunk、写新 chunk」,新的写进新页,旧的等 autovacuum 回收。TOAST 表的膨胀速度跟着这些字段的修改频率走,不跟主表的行数走。

## 分区表:一对一按分区算

「一张主表对应一张 TOAST 表」在分区表上要精确化:分区母表自己**没有** TOAST 表,每个分区各有一张——数据最终存在分区里,TOAST 表跟着数据走:

```text
 relname | relkind | reltoastrelid
---------+---------+---------------
 partd   | p       |             0
 partd_1 | r       |         65683
```

relkind = 'p'(分区母表)reltoastrelid 为 0,分区 partd_1 是普通表(r),有自己的 65683。判定写在 needs_toast_table 的第一道检查里:RELKIND_PARTITIONED_TABLE 直接 false,后面的检查连做都不做:

```c
/* src/backend/catalog/toasting.c:400-427 */
static bool
needs_toast_table(Relation rel)
{
	/*
	 * No need to create a TOAST table for partitioned tables.
	 */
	if (rel->rd_rel->relkind == RELKIND_PARTITIONED_TABLE)
		return false;

	/*
	 * We cannot allow toasting a shared relation after initdb (because
	 * there's no way to mark it toasted in other databases' pg_class).
	 */
	if (rel->rd_rel->relisshared && !IsBootstrapProcessingMode())
		return false;

	/*
	 * Ignore attempts to create toast tables on catalog tables after initdb.
	 * Which catalogs get toast tables is explicitly chosen in catalog/pg_*.h.
	 * (We could get here via some ALTER TABLE command if the catalog doesn't
	 * have a toast table.)
	 */
	if (IsCatalogRelation(rel) && !IsBootstrapProcessingMode())
		return false;

	/* Otherwise, let the AM decide. */
	return table_relation_needs_toast_table(rel);
}
```

排查分区表的大字段问题时,要去看每个分区的 TOAST 表,别在母表上找。至此「一张也没有」的两种情形也齐了:分区母表,与全 PLAIN 列的表(§「那张表从哪来」的 heapam_handler 判定)。

## 什么数据走哪条路:判定速查表

四站合到一张表上,按元组尺寸、列的存储策略与压缩结果查落点:

| 输入形态 | 判定点 | 落点 |
| --- | --- | --- |
| 元组 t_len ≤ 2032 | `heapam.c:heap_prepare_insert` 的判定 | 原样进主表页,toaster 一轮都不跑 |
| EXTENDED 字段压完整条 ≤ 目标 | `heaptoast.c:heap_toast_insert_or_update` 压缩成功 | 行内压缩存储,TOAST 表没有它的行 |
| 压缩后单字段仍 > maxDataLen(≈2008) | 同上 | 立即外置:切块进 TOAST 表,行内留 18 字节指针 |
| 压缩救不回、合计仍超标 | 同上 第二轮 | 最大的 EXTENDED/EXTERNAL 字段外置 |
| MAIN 字段 | 同上 目标放宽到 8160 | 先压缩,实在装不下才外置 |
| PLAIN 字段 | `toast_helper.c:toast_tuple_init` 标记忽略 | 不压缩不外置;装不下时 row is too big 报错 |
| 分区母表的大字段 | `toasting.c:needs_toast_table` | 母表无 TOAST 表,落在各分区的 TOAST 表里 |
| 读取片段(substr) | `detoast.c:toast_fetch_datum_slice` | 只捞 startchunk..endchunk 区间,不整段还原 |

一张 TOAST 表、三列、一个两列唯一索引,加上「值 = OID、块 = 序号」两个约定,装下了一张主表所有行、所有大列的外置需求。速查表上每一行的落点,都能回到四站的源码里当场核对;源码入口按文件归拢:

| 文件 | 入口 | 本文对应 |
| --- | --- | --- |
| `src/include/access/heaptoast.h` | 公式与常量 :23-89 | 判定阈值、块尺寸 |
| `src/backend/access/heap/heapam.c` | heap_prepare_insert :2327-2341 | 第一道判定 |
| `src/backend/catalog/toasting.c` | NewRelationCreateToastTable :71;create_toast_table :126 | 那张表的建立与登记 |
| `src/backend/access/heap/heapam_handler.c` | heapam_relation_needs_toast_table :2039 | 要不要建 TOAST 表 |
| `src/backend/access/heap/heaptoast.c` | heap_toast_insert_or_update :96;heap_fetch_toast_slice :639 | 四轮决策、取块拼装 |
| `src/backend/access/table/toast_helper.c` | find_biggest_attribute :181 | 每轮的两个执行单元 |
| `src/backend/access/common/toast_internals.c` | toast_save_datum :120;toast_compress_datum :47 | 切块写入、压缩 |
| `src/backend/access/common/detoast.c` | detoast_attr :125;toast_fetch_datum :352 | 读回 |

这篇讲的是 TOAST 表自己——它的机构、行与生命周期。它对 WAL 与逻辑复制的额外动作(外置字段让 WAL 放大多少、pgoutput 怎么标记、订阅端怎么取值)是同一块机制的另一半,下一篇[TOAST 与内核模块](../postgresql-toast-wal-logical-replication/index.html)拆这一段,顺着读就接上了。

## 相关阅读

- [TOAST 机制源码级深度拆解](../postgresql-toast-deep-dive/index.html)——机制正本:varlena 四种 header、18 字节指针的逐字段拆解、四种存储策略全表
- [TOAST 与内核模块](../postgresql-toast-wal-logical-replication/index.html)——TOAST 写入对 WAL 与逻辑复制的额外影响
- [读一行数据源码级深度拆解](../postgresql-read-a-row-deep-dive/index.html)——外置字段在读取路径的哪一步被还原
- [内存分配：六个现场与源码对照](../../L03-storage/postgresql-palloc-scenes/index.html)——TOAST 压缩与切块用的内存也走 palloc 那套上下文
