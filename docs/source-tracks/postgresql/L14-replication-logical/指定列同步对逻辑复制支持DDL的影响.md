---
description: "列级复制与 DDL 复制叠加时的边界问题：只同步部分列时，加列、删列、改类型如何破坏两端 schema 一致性，以及 PG 18 里列映射的真实机制与两种设计取舍。"
---
# DDL 同步：列清单与列映射的边界

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。在逻辑复制支持 DDL 的需求背景下分析列级同步的边界：指定列在发布端怎么存、订阅端怎么映射、加列删列怎么影响 DDL 复制，以及两条方案的取舍 | 2026-04-14 |
| growdu | 2026-12-24 复查升级至深稿基准：逐段贴 REL_18_7 原文（列清单解析校验、int2vector 存储、pgoutput 列位图合并、发送侧逐列裁决、按名映射、缺列报错、默认值填补、删列标记、改名路径、RELATION 重发链、REPLICA IDENTITY 与列清单的两处校验），新增发布端过滤路径图、订阅端映射分支图、DDL 与 DML 保序时序图与结尾速查表；修正初稿两处被源码打脸的断言——删列不会让后续列的 attnum 上移，发布端 DDL 后 RELATION 消息由 relcache 失效自动重发，不是设计约束 | 2026-12-24 |

> 本文是 L14.3「DDL 同步链路」的第 4 篇。上一篇[《DDL 同步：一条最小侵入的实现链路》](pg15逻辑复制支持DDL.md)铺完了七段设计；本篇把镜头压到列级——发布端按列列表记列清单，订阅端按列名映射，两个方向相反的键空间怎么和 DDL 复制叠加出新的边界；下一篇[《DDL 同步：从系统表到逻辑消息》](逻辑复制支持ddl问题.md)回到捕获通道本身——新增系统表的方案为什么被换成 LogLogicalMessage。锚点句法 `src/...:行号` 以 REL_18_7（commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`，树内已核）为准。

上一篇收尾留了一个问题：发布端按列列表记列清单、订阅端按列名映射，这两个方向相反的键空间怎么和 DDL 复制叠加出新的边界。这一篇就回答它。

本文要回答的问题是：**当一张表只同步部分列时，DDL 复制还能不能正常工作？** 一句话答案：纯列级复制对列变更自带防御——attnum 不回收、dropped 列有标记、按名映射容忍两端差异；但 DDL 复制一旦把 ALTER TABLE 带到订阅端真的执行，「列消失」的方式分成了两种，防御逐条失效。方案选择收窄成二选一：完整 DDL 加部分 DML，或者重写 DDL 只同步指定列。

先立证据边界。PG 18 内置逻辑复制只同步 DML，`WITH (ddl='table,others')` 是待实现的设计语法，REL_18_7 树里搜不到（上一篇逐个搜过）。能被源码验证的是三段：发布端怎么记住「要同步哪些列」，订阅端怎么把远端列映射到本地列，DDL 动列之后两端的缓存怎么重建。凡讲「DDL 怎么落 WAL、怎么重放」的小节都是设计推演，行文里会明确标出。

读这篇的台阶：假设你已读过本系列主链路那几篇（解码、重组、apply 各落在哪段代码），至少跑过一次 CREATE PUBLICATION 加 CREATE SUBSCRIPTION。列级同步是 PG 15 引入的能力，本篇全部行号都在 REL_18_7 上核对过。

---

## 一、发布端：列清单从语法到 attnum 位图

### 1.1 列清单只占一个 int2vector 字段

语法先立在前面：`CREATE PUBLICATION pub FOR TABLE my_table (col1, col2)`——一条命令把 my_table 的同步范围钉在 col1、col2 两列。发布端的效果有三条：发出的数据里只有 col1、col2；订阅端表不需要包含发布端的全部列；列清单和行过滤是两个独立的存储字段。

先看存储。pg_publication 的表结构里没有列清单的位置，七个动作字段之外就没了：

```c
/* src/include/catalog/pg_publication.h:37-63 */
	/*
	 * indicates that this is special publication which should encompass all
	 * tables in the database (except for the unlogged and temp ones)
	 */
	bool		puballtables;

	/* true if inserts are published */
	bool		pubinsert;

	/* true if updates are published */
	bool		pubupdate;

	/* true if deletes are published */
	bool		pubdelete;

	/* true if truncates are published */
	bool		pubtruncate;

	/* true if partition changes are published using root schema */
	bool		pubviaroot;

	/*
	 * 'n'(none) if generated column data should not be published. 's'(stored)
	 * if stored generated column data should be published.
	 */
	char		pubgencols;
} FormData_pg_publication;
```

真正的容器是 pg_publication_rel，一行对应一对（发布、表）。五个字段里三个是 Oid，变长部分只有行过滤 prqual 和列清单 prattrs：

```c
/* src/include/catalog/pg_publication_rel.h:29-38 */
CATALOG(pg_publication_rel,6106,PublicationRelRelationId)
{
	Oid			oid;			/* oid */
	Oid			prpubid BKI_LOOKUP(pg_publication); /* Oid of the publication */
	Oid			prrelid BKI_LOOKUP(pg_class);	/* Oid of the relation */

#ifdef	CATALOG_VARLEN			/* variable-length fields start here */
	pg_node_tree prqual;		/* qualifications */
	int2vector	prattrs;		/* columns to replicate */
#endif
```

prattrs 的类型是 int2vector，装的是 attnum——列在 pg_attribute 里的编号，不是列名。这个存储决定是本篇所有推演的地基：发布端记编号，订阅端认名字（第二节），任何让编号和名字不再一一对应的 DDL，都会先碰上其中一端。

### 1.2 建发布时翻译一次，之后没人再翻

CREATE PUBLICATION 落进 publication_add_relation()（`src/backend/catalog/pg_publication.c:publication_add_relation`），用户写的列名列表在这里被翻译成位图，顺带挡掉四类非法输入：列不存在、系统列、虚拟生成列、重复列：

```c
/* src/backend/catalog/pg_publication.c:566-598 */
	foreach(lc, columns)
	{
		char	   *colname = strVal(lfirst(lc));
		AttrNumber	attnum = get_attnum(RelationGetRelid(targetrel), colname);

		if (attnum == InvalidAttrNumber)
			ereport(ERROR,
					errcode(ERRCODE_UNDEFINED_COLUMN),
					errmsg("column \"%s\" of relation \"%s\" does not exist",
						   colname, RelationGetRelationName(targetrel)));

		if (!AttrNumberIsForUserDefinedAttr(attnum))
			ereport(ERROR,
					errcode(ERRCODE_INVALID_COLUMN_REFERENCE),
					errmsg("cannot use system column \"%s\" in publication column list",
						   colname));

		if (TupleDescAttr(tupdesc, attnum - 1)->attgenerated == ATTRIBUTE_GENERATED_VIRTUAL)
			ereport(ERROR,
					errcode(ERRCODE_INVALID_COLUMN_REFERENCE),
					errmsg("cannot use virtual generated column \"%s\" in publication column list",
						   colname));

		if (bms_is_member(attnum, set))
			ereport(ERROR,
					errcode(ERRCODE_DUPLICATE_OBJECT),
					errmsg("duplicate column \"%s\" in publication column list",
						   colname));

		set = bms_add_member(set, attnum);
	}

	return set;
```

存储型生成列不在拒绝名单里，能不能发出去由 publish_generated_columns 参数另管（`src/backend/replication/logical/proto.c:logicalrep_should_publish_column`）。

位图存进系统表之前还要转成 int16 数组，转换函数是 attnumstoint2vector()（`src/backend/catalog/pg_publication.c:attnumstoint2vector`），调用点就在同一函数里 prattrs 赋值的那一行（`publication_add_relation`）。从这一刻起，列清单在磁盘上就是一组编号。

把「建发布」到「发数据」的完整路径画出来，一共四个函数：

```mermaid
flowchart LR
    A["CREATE PUBLICATION ... FOR TABLE t (col1, col2)"] -->|"pub_collist_validate<br/>pg_publication.c:560"| B["attnum 位图<br/>bms_add_member"]
    B -->|"attnumstoint2vector<br/>pg_publication.c:405"| C["pg_publication_rel.prattrs<br/>int2vector，例如 {2,3}"]
    C -->|"check_and_fetch_column_list<br/>pg_publication.c:268"| D["RelationSyncEntry.columns<br/>pgoutput.c:1122"]
    D -->|"maybe_send_schema<br/>pgoutput.c:725"| E["RELATION 消息<br/>只带通过裁决的属性"]
    D -->|"pgoutput_change<br/>pgoutput.c:1613"| F["INSERT / UPDATE / DELETE<br/>元组按列清单裁剪"]
    E --> G["logicalrep_should_publish_column<br/>proto.c:1279"]
    F --> G
```

### 1.3 解码侧：位图怎么进输出插件的缓存

解码会话里，pgoutput 给每张表算一次列位图，缓存进 RelationSyncEntry.columns（入口是 `src/backend/replication/pgoutput/pgoutput.c:pgoutput_column_list_init` 的 pgoutput_column_list_init()）。

取数的函数是 check_and_fetch_column_list()（`src/backend/catalog/pg_publication.c:check_and_fetch_column_list`），它的第一行分支值得记住：FOR ALL TABLES 的发布直接返回 false——这类发布天然没有列清单。

多个发布盖同一张表时，合并规则是「不许有分歧」——位图不相等就报错，不取交集也不合并：

```c
/* src/backend/replication/pgoutput/pgoutput.c:1181-1191 */
		if (first)
		{
			entry->columns = cols;
			first = false;
		}
		else if (!bms_equal(entry->columns, cols))
			ereport(ERROR,
					errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
					errmsg("cannot use different column lists for table \"%s.%s\" in different publications",
						   get_namespace_name(RelationGetNamespace(relation)),
						   RelationGetRelationName(relation)));
```

不带列清单的发布等价于「全部列」（`pgoutput.c:pgoutput_column_list_init` 起），它与带清单的发布并存同样算分歧。同一约束在初始表同步侧还有一份拷贝：tablesync 的查询把列清单从发布端查回来，查出多行不一致同样报错（`tablesync.c:fetch_remote_table_info`）。

### 1.4 发送侧唯一的裁决点

无论 RELATION 消息还是数据元组，逐列裁决最后都落到同一个函数。它是发送侧的唯一关口：

```c
/* src/backend/replication/logical/proto.c:1279-1301 */
logicalrep_should_publish_column(Form_pg_attribute att, Bitmapset *columns,
								 PublishGencolsType include_gencols_type)
{
	if (att->attisdropped)
		return false;

	/* If a column list is provided, publish only the cols in that list. */
	if (columns)
		return bms_is_member(att->attnum, columns);

	/* All non-generated columns are always published. */
	if (!att->attgenerated)
		return true;

	/*
	 * Stored generated columns are only published when the user sets
	 * publish_generated_columns as stored.
	 */
	if (att->attgenerated == ATTRIBUTE_GENERATED_STORED)
		return include_gencols_type == PUBLISH_GENCOLS_STORED;

	return false;
}
```

裁决顺序值得读两遍：先看 attisdropped，再看列清单位图，最后才轮到生成列。第一行是第三节「删列」推演能成立的全部原因——dropped 列即使编号还留在 prattrs 里，也在这里被拦下。

RELATION 消息的属性段用同一个裁决函数数出 nliveatts（要发的属性个数），再逐个写列名和类型（`src/backend/replication/logical/proto.c:logicalrep_write_attrs`）。没通过裁决的列根本不会出现在消息里——订阅端拿到的 remoterel，列清单之外的列不存在，第二节的按名映射只能在剩下的列里找。

UPDATE 的发送范围顺带钉死：新旧两个元组都按列清单裁剪，旧元组只含键列（pgoutput_change 把 relentry->columns 传给 logicalrep_write_update，`src/backend/replication/pgoutput/pgoutput.c:pgoutput_change`）。流传很广的「UPDATE 只发送涉及的列」，在源码里没有对应物。

## 二、订阅端：attrmap 按列名建映射

### 2.1 两个键空间的方向相反

订阅端的核心结构是 LogicalRepRelMapEntry，attrmap 字段就是映射表：本地第 i 列对到远端第几项，答案存在 attrmap->attnums[i] 里（`src/include/replication/logicalrelation.h:attrmap`）。

映射在 logicalrep_rel_open() 里构建（`src/backend/replication/logical/relation.c:logicalrep_rel_open`）。本地表每一列拿列名去远端列名数组里找，本地 dropped 列记 -1：

```c
/* src/backend/replication/logical/relation.c:441-465 */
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
```

按名查找的实现朴素到只有一个 strcmp：

```c
/* src/backend/replication/logical/relation.c:209-220 */
logicalrep_rel_att_by_name(LogicalRepRelation *remoterel, const char *attname)
{
	int			i;

	for (i = 0; i < remoterel->natts; i++)
	{
		if (strcmp(remoterel->attnames[i], attname) == 0)
			return i;
	}

	return -1;
}
```

至此两个键空间摆在同一张图上：发布端 prattrs 存 attnum，订阅端 attrmap 按 attname 匹配。发布端全程不看列名，订阅端全程不看编号。上面代码里的两处兜底要认清：attisdropped 分支管「本地列已删」，bms_del_member 管「远端确实发了这列」。

把订阅端开表建映射的分支画全：

```mermaid
flowchart TB
    A["apply worker 收到数据"] --> B["logicalrep_rel_open<br/>relation.c:349"]
    B --> C{"entry.localrelvalid？"}
    C -->|"有效"| D["直接用缓存 attrmap，继续 apply"]
    C -->|"无效：本地 DDL 或首次"| E["按名重建 attrmap<br/>relation.c:441-468"]
    E -->|"本地列已 dropped"| G["attrmap 槽位记 -1"]
    E -->|"att_by_name 命中"| H["记远端序号<br/>missingatts 划掉该列"]
    E -->|"att_by_name 返回 -1"| I["该列留在 missingatts"]
    I --> J{"missingatts 为空？"}
    J -->|"否"| K["报错 is missing replicated column<br/>relation.c:259"]
    J -->|"是"| L["多余本地列走 slot_fill_defaults<br/>worker.c:737"]
```

### 2.2 缺列报错，多列填默认

两端列集合不对称时，行为分两条路，不对称得很彻底。缺列先看报错：

```c
/* src/backend/replication/logical/relation.c:259-268 */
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

报错文案说得很直白：远端发来的列，本地一张都找不到。这个错误在 apply worker 里抛出，复制停在出错的那条消息上等人工介入，不会跳过继续跑。

多出来的列是另一条路：填默认值。slot_fill_defaults()（`src/backend/replication/logical/worker.c:slot_fill_defaults`）只处理映射不上、且本地有默认值表达式的列：

```c
/* src/backend/replication/logical/worker.c:759-769 */
	for (attnum = 0; attnum < num_phys_attrs; attnum++)
	{
		Expr	   *defexpr;

		if (TupleDescAttr(desc, attnum)->attisdropped || TupleDescAttr(desc, attnum)->attgenerated)
			continue;

		if (rel->attrmap->attnums[attnum] >= 0)
			continue;

		defexpr = (Expr *) build_column_default(rel->localrel, attnum + 1);
```

两行 continue 划定了填默认值的边界：dropped 列与生成列跳过，映射成功的列跳过。剩下的列若没有默认值表达式，就保持 NULL。「订阅端多列有默认值能跑、缺列直接报错」这条不对称，出处就在这两块代码。

### 2.3 键列的另一半校验

UPDATE 和 DELETE 还有一层与列清单纠缠的约束：replica identity。订阅端要靠键列定位行，本地键列必须逐个映射回远端键列：

```c
/* src/backend/replication/logical/relation.c:321-339 */
	while ((i = bms_next_member(idkey, i)) >= 0)
	{
		int			attnum = i + FirstLowInvalidHeapAttributeNumber;

		if (!AttrNumberIsForUserDefinedAttr(attnum))
			ereport(ERROR,
					(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
					 errmsg("logical replication target relation \"%s.%s\" uses "
							"system columns in REPLICA IDENTITY index",
							remoterel->nspname, remoterel->relname)));

		attnum = AttrNumberGetAttrOffset(attnum);

		if (entry->attrmap->attnums[attnum] < 0 ||
			!bms_is_member(entry->attrmap->attnums[attnum], remoterel->attkeys))
		{
			entry->updatable = false;
			break;
		}
```

键列映射不上就 updatable=false，后续 UPDATE/DELETE 在 apply 时报 publisher did not send replica identity column 类错误（`src/backend/replication/logical/worker.c:check_relation_updatable`）。这是订阅端的收紧。

发布端也有收紧，两处。第一处在 relcache 构建时：REPLICA IDENTITY FULL 与列清单互斥，pub_contains_invalid_column() 把这个组合直接判无效（调用点在 `src/backend/utils/cache/relcache.c:RelationBuildPublicationDesc`）：

```c
/* src/backend/commands/publicationcmds.c:396-401 */
	check_and_fetch_column_list(pub, publish_as_relid, NULL, &columns);

	if (relation->rd_rel->relreplident == REPLICA_IDENTITY_FULL)
	{
		/* With REPLICA IDENTITY FULL, no column list is allowed. */
		*invalid_column_list = (columns != NULL);
```

第二处在发布端执行 UPDATE/DELETE 的时刻。键列被列清单漏掉的表，自己的 UPDATE 都跑不过去，错误文案直接说人话：

```c
/* src/backend/executor/execReplication.c:888-893 */
	else if (cmd == CMD_UPDATE && !pubdesc.cols_valid_for_update)
		ereport(ERROR,
				(errcode(ERRCODE_INVALID_COLUMN_REFERENCE),
				 errmsg("cannot update table \"%s\"",
						RelationGetRelationName(rel)),
				 errdetail("Column list used by the publication does not cover the replica identity.")));
```

所以「先改列清单还是先改 replica identity」是顺序敏感的操作。列清单先动、键列暴露在外的那段时间里，发布端自己的 UPDATE/DELETE 都会失败——这与订阅端无关，纯粹是发布端 DML 的门槛。

## 三、DDL 动列之后：两套缓存怎么重建

### 3.1 发布端：relcache 失效自动重发 RELATION

DDL 动列之后，两端的缓存各有一条重建路径，而且都是自动的。先看发布端：任何改 pg_class / pg_attribute 的 DDL 都触发 relcache 失效，pgoutput 注册的回调把对应表的同步条目标成待重建：

```c
/* src/backend/replication/pgoutput/pgoutput.c:2405-2415 */
	if (OidIsValid(relid))
	{
		/*
		 * Getting invalidations for relations that aren't in the table is
		 * entirely normal.  So we don't care if it's found or not.
		 */
		entry = (RelationSyncEntry *) hash_search(RelationSyncCache, &relid,
												  HASH_FIND, NULL);
		if (entry != NULL)
			entry->replicate_valid = false;
	}
```

replicate_valid 置假之后，下一次 get_rel_sync_entry() 会把 schema_sent 与 columns 全部重置（`src/backend/replication/pgoutput/pgoutput.c:get_rel_sync_entry` 起），列位图按新表结构重算。

于是下一条变更到达时，maybe_send_schema() 重发 RELATION（`src/backend/replication/pgoutput/pgoutput.c:maybe_send_schema`）。

订阅端收到 RELATION，映射缓存整个释放重建。apply_handle_relation() 只有两步——读消息、更新映射：

```c
/* src/backend/replication/logical/worker.c:2335-2347 */
apply_handle_relation(StringInfo s)
{
	LogicalRepRelation *rel;

	if (handle_streamed_transaction(LOGICAL_REP_MSG_RELATION, s))
		return;

	rel = logicalrep_read_rel(s);
	logicalrep_relmap_update(rel);

	/* Also reset all entries in the partition map that refer to remoterel. */
	logicalrep_partmap_reset_relmap(rel);
}
```

更新映射的动作是把旧条目整个清掉再填新的：

```c
/* src/backend/replication/logical/relation.c:177-183 */
	entry = hash_search(LogicalRepRelMap, &remoterel->remoteid,
						HASH_ENTER, &found);

	if (found)
		logicalrep_relmap_free_entry(entry);

	memset(entry, 0, sizeof(LogicalRepRelMapEntry));
```

这两条链合起来，修正初稿的一个判断：初稿把「DDL 之后必须重发 RELATION」当成设计约束，方向反了——REL_18_7 里这件事由 relcache 失效自动完成。设计真正要保的是顺序：DDL 重放与后续 DML 必须按提交序到达订阅端，否则订阅端可能在旧结构上应用新结构的变更。上一篇钉过的 ReorderBufferQueueMessage 按事务入队，正是这条顺序约束的现成实现。

### 3.2 订阅端：本地 DDL 同样会失效映射

订阅端自己跑 DDL（不管是不是复制来的）也会失效映射。logicalrep_relmap_invalidate_cb() 监听本地 relcache 失效，把对应表标成待重建：

```c
/* src/backend/replication/logical/relation.c:72-84 */
	if (reloid != InvalidOid)
	{
		HASH_SEQ_STATUS status;

		hash_seq_init(&status, LogicalRepRelMap);

		/* TODO, use inverse lookup hashtable? */
		while ((entry = (LogicalRepRelMapEntry *) hash_seq_search(&status)) != NULL)
		{
			if (entry->localreloid == reloid)
			{
				entry->localrelvalid = false;
				hash_seq_term(&status);
```

下次 logicalrep_rel_open() 发现 localrelvalid 为假，就重开本地表、按新结构重建 attrmap（入口在 `src/backend/replication/logical/relation.c:logicalrep_rel_open`）。这条本地路径是 DDL 重放方案能自洽的前提：订阅端执行完 ALTER TABLE 之后，不需要任何人通知，映射自己会跟上。

### 3.3 加列：attnum 递增，位图不破

三种列变更逐个推演。加列最温和——新列追加到 pg_attribute 末尾，拿一个全新的编号：

```c
/* src/backend/commands/tablecmds.c:7945-7960 */
	newattnum = relform->relnatts + 1;
	if (newattnum > MaxHeapAttributeNumber)
		ereport(ERROR,
				(errcode(ERRCODE_TOO_MANY_COLUMNS),
				 errmsg("tables can have at most %d columns",
						MaxHeapAttributeNumber)));

	/*
	 * Construct new attribute's pg_attribute entry.
	 */
	tupdesc = BuildDescForRelation(list_make1(colDef));

	attribute = TupleDescAttr(tupdesc, 0);

	/* Fix up attribute number */
	attribute->attnum = newattnum;
```

已有列的 attnum 一个都不会动，prattrs 位图原样有效，加列本身不破坏列清单。变化在发送范围上：新列不在位图里，逻辑复制不发送它；DDL 复制一旦叠加，订阅端却会真长出这一列。方案 A（完整 DDL）下，订阅端从此多出一列永远填 NULL 或默认值的字段——结构追上了，数据范围没跟上。这个空列第四节还会用到，它是未来扩列的预留位。

### 3.4 删列：attnum 不回收，靠标记排除

删列在 PG 里不是物理删除，是打标记。RemoveAttributeById() 把 attisdropped 置真，顺手把列名改成不可能冲突的占位名：

```c
/* src/backend/catalog/heap.c:2037-2061 */
	/* Mark the attribute as dropped */
	attStruct->attisdropped = true;

	/*
	 * Set the type OID to invalid.  A dropped attribute's type link cannot be
	 * relied on (once the attribute is dropped, the type might be too).
	 * Fortunately we do not need the type row --- the only really essential
	 * information is the type's typlen and typalign, which are preserved in
	 * the attribute's attlen and attalign.  We set atttypid to zero here as a
	 * means of catching code that incorrectly expects it to be valid.
	 */
	attStruct->atttypid = InvalidOid;

	/* Remove any not-null constraint the column may have */
	attStruct->attnotnull = false;

	/* Unset this so no one tries to look up the generation expression */
	attStruct->attgenerated = '\0';

	/*
	 * Change the column name to something that isn't likely to conflict
	 */
	snprintf(newattname, sizeof(newattname),
			 "........pg.dropped.%d........", attnum);
	namestrcpy(&(attStruct->attname), newattname);
```

attnum 不回收，后面列的编号也不动。这一点和初稿的说法相反——初稿写「列一删，后面所有列的 attnum 都会往上挪」，源码不支持：prattrs 里存的编号不会因为删列而失效，指向被删列的那个编号靠 should_publish_column 的第一行排除（`proto.c:logicalrep_should_publish_column`）。

纯逻辑复制的删列因此是安全的：发布端停止发送该列，订阅端不感知，本地列保留。DDL 复制叠加后行为分叉——订阅端重放 DROP COLUMN，本地列真没了，本地 relcache 失效触发 attrmap 重建，重建时按新列名匹配。发布端列清单里若还留着指向已删列的编号，发送侧照样能正确排除，两端对齐只是时间问题。真正的险境在改名。

### 3.5 改名：attnum 存活，名字死亡

改列名动的是 attname，attnum 不动：

```c
/* src/backend/commands/tablecmds.c:3988-3994 */
	/* new name should not already exist */
	(void) check_for_column_name_collision(targetrelation, newattname, false);

	/* apply the update */
	namestrcpy(&(attform->attname), newattname);

	CatalogTupleUpdate(attrelation, &atttup->t_self, atttup);
```

发布端这边位图依然有效——编号没变。变的是 RELATION 消息：relcache 失效后重发，属性段带的是新列名。订阅端按名匹配，本地列还叫旧名，att_by_name 返回 -1，这一列掉进 missingatts；若它是 UPDATE/DELETE 的键列，updatable 也在重建时置假。窗口期的长短取决于 DDL 重放什么时候到位——这正是保序约束要吃掉的时序。

改名的教训收成一句：发布端什么都不用改，位图按编号存，编号没动；要等的只有订阅端把本地列名改过来，DDL 重放慢一步，按名映射就断一步。把三种变更在两端的重建链画成一张时序图，中间那道协议就是时序窗口所在：

```mermaid
sequenceDiagram
    autonumber
    participant P as 发布端会话
    participant W as walsender / pgoutput
    participant S as 订阅端 apply worker
    P->>W: DDL 落库（加列 / 删列 / 改名）
    Note over W: relcache 失效<br/>rel_sync_cache_relation_cb 置 replicate_valid=false
    W->>S: 下一条变更重发 RELATION：新属性列表、新列名
    S->>S: apply_handle_relation<br/>logicalrep_relmap_update 释放旧映射
    Note over S: 设计部分：订阅端重放 DDL<br/>本地 relcache 失效，logicalrep_relmap_invalidate_cb 置 localrelvalid=false
    S->>S: 下一条 DML 到达<br/>logicalrep_rel_open 按新列名重建 attrmap
```

### 3.6 改类型：两个键空间都不动

改类型是三种变更里最安静的：attnum 不动、列名不动，编号位图与按名映射都感知不到。RELATION 重发时属性段带新类型 id，映射照常建立。风险不在映射，在值：窗口期内两端类型不一致，文本协议靠输入函数转换兜底，二进制协议（publish_binary）下类型不匹配直接出错。DDL 重放方案里 ALTER COLUMN TYPE 是否放进白名单，要按这个窗口评估。

## 四、设计取舍：两条路线的代价（设计推演）

从这一节起是设计推演，不是 REL_18_7 里已有的实现。前提沿用上一篇的七段链路：DDL 从发布端捕获、编进逻辑消息、按事务保序送达订阅端重放。

表级自动 DDL 分两种情况。订阅端表已存在时，DML 靠按名映射消化两端差异，DDL 原样重放；订阅端表不存在时，靠重放捕获的建表语句把结构补出来，两端的表结构最终一致。列级同步再叠加上去，问题变成：DDL 同步完整的表结构，还是只同步列清单里的列？

| 方案 | DDL 同步范围 | DML 同步范围 | 订阅端结构 | 代价 |
| --- | --- | --- | --- | --- |
| A：完整 DDL + 部分 DML | 整张表 | 只发列清单内的列 | 与发布端一致 | 多出永远为空的列 |
| B：只同步指定列的 DDL | 需重写用户 SQL | 只发列清单内的列 | 与发布端的列清单一致 | 重写器的覆盖面决定正确性 |

方案 A 不碰用户的 SQL，重放不会有语义歧义。空列是代价也是预留位：发布端哪天把这列加进列清单，订阅端不需要任何结构变更就能开始收数据——结构变化和数据范围变化被彻底解耦。

方案 B 要求实现方正确重写任意 DDL：加列要判断这列在不在列清单里，删列要判断删的是不是清单里的列，改类型要处理默认值、索引、生成列。ALTER TABLE 是容器命令，一个语句里可以混着 add、type、constraint、rename 好几种子动作。重写器漏一种形态，订阅端就进入结构错位状态，而这种错位往往要等到下一次 DML 应用才暴露。

从工程代价看，方案 A 明显划算：它把复杂度从「重写任意 DDL」降到「不重写任何 DDL」，后者在 PG 18 里本来就有现成路径——捕获原始 SQL 存队列，订阅端重新执行。当前设计走的正是这条：把客户端 SQL 存下来传到订阅端重放，订阅端得到完整表结构，DML 按指定列同步。

方案 A 还让第 3.5 节的不对称失去威胁：订阅端结构始终等于发布端结构，按名匹配总有名字可对。方案 B 下两端列集合不同，改列名时订阅端可能既没有旧名也没有新名——按名映射的设计前提（两端名字能对上）被方案 B 自己削弱。

## 五、怎么验证：把每个推演跑出来

这一节是可复现的证据，准备两台 PG 18。发布端先搭起来，建好后第一条要验的是列清单存成了什么：

```bash
# 发布端
createdb pubsrc
psql pubsrc -c "CREATE TABLE t(id int primary key, col1 text, col2 text);"
psql pubsrc -c "INSERT INTO t VALUES (1,'a1','a2'),(2,'b1','b2');"
psql pubsrc -c "CREATE PUBLICATION pub FOR TABLE t (col1, col2);"
```

```sql
-- 列清单以 attnum 数组存进 pg_publication_rel
SELECT (SELECT pubname FROM pg_publication WHERE oid=prpubid) AS pubname, prrelid::regclass, prattrs
FROM pg_publication_rel;
```

输出是一串 int2vector，比如 {2,3}：id 编号 1 不在清单里，col1 是 2，col2 是 3。编号到名字的翻译由系统视图代劳，翻译动作就写在视图定义里：

```sql
# src/backend/catalog/system_views.sql:381-394
CREATE VIEW pg_publication_tables AS
    SELECT
        P.pubname AS pubname,
        N.nspname AS schemaname,
        C.relname AS tablename,
        ( SELECT array_agg(a.attname ORDER BY a.attnum)
          FROM pg_attribute a
          WHERE a.attrelid = GPT.relid AND
                a.attnum = ANY(GPT.attrs)
        ) AS attnames,
        pg_get_expr(GPT.qual, GPT.relid) AS rowfilter
    FROM pg_publication P,
         LATERAL pg_get_publication_tables(P.pubname) GPT,
         pg_class C JOIN pg_namespace N ON (N.oid = C.relnamespace)
```

视图的 attnames 列就是人类可读的翻译结果。订阅端故意少建一列，看缺列报错：

```bash
# 订阅端：只有 id, col1，比发布端的列清单少 col2
createdb pubdst
psql pubdst -c "CREATE TABLE t(id int primary key, col1 text);"
psql pubdst -c "CREATE SUBSCRIPTION sub CONNECTION 'host=127.0.0.1 dbname=pubsrc user=repl' PUBLICATION pub;"
```

订阅端报出这段错误（文案出自 `src/backend/replication/logical/relation.c:logicalrep_report_missing_or_gen_attrs`）：

```text
ERROR:  logical replication target relation "public.t" is missing replicated column: "col2"
```

再验证「订阅端多列能跑」：给订阅端加一列带默认值，初始同步与后续 DML 都走 slot_fill_defaults 那条路，d 全部填 42：

```sql
-- 订阅端
ALTER TABLE t ADD COLUMN d int DEFAULT 42;
```

删列在纯逻辑复制下安全：发布端删掉 col2，prattrs 仍是 {2,3}，发送侧靠 attisdropped 排除；订阅端不会收到删列，表结构保持原样，数据继续复制：

```sql
-- 发布端
ALTER TABLE t DROP COLUMN col2;
```

最后直接看输出插件发出的关系描述，确认列清单的真实生效范围：

```bash
pg_recvlogical -d pubsrc -S democol --start -f /dev/stdout \
  -P pgoutput -o proto_version=1 -o publication_names=pub
```

流里的 RELATION 描述只出现 col1、col2 两列，id 不在其中。把某列改名后再看，新名字立刻出现在属性段——RELATION 重发的直接证据。

## 六、坑与校验清单

坑一：列清单存的是编号，别手改系统表。改列清单走 ALTER PUBLICATION pub SET TABLE t (col1, col2)，让校验与失效链都走正规入口。

坑二：同一张表被多个发布覆盖时，列清单必须逐位相等，报错原文见 `src/backend/replication/pgoutput/pgoutput.c:pgoutput_column_list_init`。一个带清单、一个不带也算不相等——不带清单等价于全部列。

坑三：REPLICA IDENTITY FULL 与列清单互斥（`src/backend/commands/publicationcmds.c:pub_contains_invalid_column`）。FULL 表要发布，就不要挂列清单。

坑四：键列必须落在列清单里，否则发布端自己的 UPDATE/DELETE 直接失败，文案是 Column list used by the publication does not cover the replica identity（`execReplication.c:CheckCmdReplicaIdentity`）。改 replica identity 之前先核列清单。

坑五：虚拟生成列进不了列清单（校验在 pub_collist_validate，见 1.2 节代码块），存储型生成列可以进，是否发布由 publish_generated_columns 管。改列名后发布端不用改清单，订阅端要等 DDL 到位——窗口期里 UPDATE/DELETE 的键列若受影响，apply 会停在 missing replicated column 上。

校验清单，发布端和订阅端各跑一遍：

```sql
-- 1. 列清单到底是什么（attnum 数组）
SELECT (SELECT pubname FROM pg_publication WHERE oid=prpubid) AS pubname, prrelid::regclass, prattrs
FROM pg_publication_rel;

-- 2. 两端各自的列编号与状态（对得上才有映射）
SELECT c.relname, a.attnum, a.attname, a.attisdropped, a.attgenerated
FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
WHERE c.relname = 't' AND a.attnum > 0
ORDER BY a.attnum;

-- 3. 订阅端每张表的同步状态与进度
SELECT (SELECT subname FROM pg_subscription WHERE oid=srsubid) AS subname, srrelid::regclass, srsubstate, srsublsn
FROM pg_subscription_rel;

-- 4. apply worker 日志里有没有 missing replicated column
--    （把 log_min_messages 调到 debug2 再复现一次）
```

第 4 步最容易被跳过。missing replicated column 在 apply worker 里抛出后，复制停在出错消息上等人工介入，而不是跳过继续跑——不看日志的话，表结构看着没问题，数据已经悄悄停了。

## 七、结论：一张速查表

把全部推演收进一张表，行是列操作，列是两端各自的行为与叠加影响：

| 列操作 | 发布端行为 | 订阅端行为（纯逻辑复制） | 叠加 DDL 同步后的影响 |
| --- | --- | --- | --- |
| ADD COLUMN | 新编号追加，位图不含新列，不发送 | 收不到该列的任何消息 | 重放后订阅端长出该列；方案 A 下它永远填默认值或 NULL |
| DROP COLUMN | attisdropped 置真，编号不回收，发送侧排除 | 不感知，本地列保留 | 重放 DROP 后本地列真没了；attrmap 经本地失效重建 |
| RENAME COLUMN | 编号不变，位图仍有效；RELATION 重发带新名 | att_by_name 匹配失败，缺列报错 | 重放到位前映射断；重放完成后两端列名一致 |
| ALTER COLUMN TYPE | 编号、列名都不动；RELATION 重发带新类型 | 映射不受影响 | 重放改类型；窗口期内两端类型不一致，值解析可能失败 |
| 列清单加列（ALTER PUBLICATION） | prattrs 重算，新列开始发送 | 多出的列按名映射成功 | 无需 DDL；方案 A 的空列从这一刻起有了数据 |
| REPLICA IDENTITY 改动 | relcache 重算校验；键列不在列清单则发布端 UPDATE/DELETE 报错 | updatable 在下次 open 时重算 | 先改列清单还是先改 RI，顺序敏感 |

表里每一行都指向同一个结论：列级复制与 DDL 复制叠加，本质是在回答「两端表结构允不允许不一致」。允许不一致（方案 B），就得把 DDL 重写进列清单的语义；要求一致（方案 A），就接受空列、让 DML 按列清单裁剪。当前设计选了后者——存原始 SQL 到订阅端重放，重写这条路根本不开启。

方案 A 能跑通，还因为 PG 18 把两端各自的缓存重建都做成了自动动作——发布端 relcache 失效重发 RELATION，订阅端本地失效重建 attrmap。设计要补的只有一条：DDL 与 DML 按提交序重放。

理解了这条边界，下一篇把镜头转回捕获通道本身：为什么「新增一张系统表存 DDL」的方案被换成 LogLogicalMessage 直写 WAL，结构化 DDL 在社区讨论里走到了哪一步，看[《DDL 同步：从系统表到逻辑消息》](逻辑复制支持ddl问题.md)。
