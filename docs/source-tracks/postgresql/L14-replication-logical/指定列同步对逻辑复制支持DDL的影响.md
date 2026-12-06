---
description: "列级复制与 DDL 复制叠加时的边界问题：只同步部分列时，加列、删列、改类型如何破坏两端 schema 一致性，以及 PG 18 里列映射的真实机制与两种设计取舍。"
---
# 指定列同步对逻辑复制支持DDL的影响

本文要回答的问题是：**当一张表只同步部分列时，DDL 复制还能不能正常工作？** 答案取决于一个容易被忽略的机制 —— 发布端按 attnum 记列列表，订阅端却按列名做匹配。这两个方向相反的键空间，是所有 DDL 与列级复制叠加时故障的根源。

## 背景分析

在逻辑复制支持DDL的需求分析中，需要考虑如下场景：

逻辑复制支持同步指定列，当配置了同步指定列，又开启了 ddl=table 的时候，其行为预期可能有如下情况：

1. 订阅端的 ddl 是同步完整的表结构，还是只同步指定的列；
2. 订阅端的 ddl 如果同步完整的表结构，那么数据保持只同步指定列的数据，还是同步所有的列的数据；

> 参考mysql的实现，发布和订阅的表结构不用完全一致。当前的pg的逻辑复制也不要求表结构完全一致。

下面针对以上场景进行详细分析。

本文针对 PostgreSQL 18.x（源码树 `REL_18_7`）。**版本边界很重要**：原文用的 `ddl='table,others'` 并不是 PG 18 的内置参数，而是待实现的扩展语法。

（原文写的是 `WITH (ddl='table,others')`，PG 18 里其实没有这个参数。）

`FormData_pg_publication` 里只有 `puballtables`、`pubinsert`、`pubupdate`、`pubdelete`、`pubtruncate`、`pubviaroot`、`pubgencols` 七个字段，见 `src/include/catalog/pg_publication.h:30`。

本文的写作边界也要说清楚：**「逻辑复制支持 DDL」这个特性本身在 PG 18 上游并不存在**。

PG 18 内置的逻辑复制只能同步 DML，DDL 复制要靠 `pglogical`、PolarDB 这类第三方实现，或者自己写输出插件。

所以下面凡是讲「DDL 怎么落 WAL」「DDL 怎么在订阅端重放」的部分，都落到 PG 18 **已有的基础设施**上 —— 那些基础设施是第三方实现必然要搭积木的地方。

能被源码验证的只有三段：**发布端怎么记住「要同步哪些列」**、**订阅端怎么把远端列映射到本地列**、**DDL 动列之后映射怎么失效**。这三段决定了列级复制和 DDL 复制能不能共存。

## 逻辑复制支持指定列同步

当前的逻辑复制并不要求发布端和订阅端的表结构完全相同，而且对于一张表的逻辑同步，可以只指定某个列或者某几个列的同步，即支持列级同步。其语法如下所示：

```sql
CREATE PUBLICATION pub FOR TABLE my_table (col1, col2);
```
- 只有 `col1` 和 `col2` 的变更会被发送
- update 只会发送涉及的列
- INSERT 只发送指定列的值

列级复制有如下优势：

- 发布端表可以有额外列，订阅端未同步
- 只要订阅端有发布端发送的列，逻辑复制就能应用变更
- 使用列列表（`FOR TABLE (col1, col2)`）时：
    - 发布端 WAL 只发送这些列
    - 订阅端表无需额外列

### 发布端怎么记住「要同步哪些列」

这是一个容易被忽略、但直接决定 DDL 行为的细节：**列列表存的是 attnum（属性编号），不是列名**。

`pg_publication_rel` 的定义里，列清单字段是 `int2vector`：

```c
// src/include/catalog/pg_publication_rel.h:35-38
#ifdef	CATALOG_VARLEN			/* variable-length fields start here */
	pg_node_tree prqual;		/* qualifications */
	int2vector	prattrs;		/* columns to replicate */
#endif
```

（`src/include/catalog/pg_publication_rel.h:35-38`）

建发布时，PG 把列名翻译成 attnum 的位图存进去：

```c
// src/backend/catalog/pg_publication.c:469-470
	/* Validate and translate column names into a Bitmapset of attnums. */
	attnums = pub_collist_validate(pri->relation, pri->columns);
```

（`src/backend/catalog/pg_publication.c:470`）

翻译过程在 `pub_collist_validate()`（`src/backend/catalog/pg_publication.c:560`）里完成，它顺手挡掉三类非法输入：列不存在、系统列、以及虚拟生成列。

```c
// src/backend/catalog/pg_publication.c:583-587
		if (TupleDescAttr(tupdesc, attnum - 1)->attgenerated == ATTRIBUTE_GENERATED_VIRTUAL)
			ereport(ERROR,
					errcode(ERRCODE_INVALID_COLUMN_REFERENCE),
					errmsg("cannot use virtual generated column \"%s\" in publication column list",
						   colname));
```

（`src/backend/catalog/pg_publication.c:585-590`）

存进系统表时转成 int2vector（`src/backend/catalog/pg_publication.c:492-494`），读出来时再转回位图：

```c
// src/backend/catalog/pg_publication.c:625-626
	for (int i = 0; i < nelems; i++)
		result = bms_add_member(result, elems[i]);
```

（`src/backend/catalog/pg_publication.c:627-628`）

**这个设计决定了后面所有的坑。** attnum 是列在 `pg_attribute` 里的物理位置，列一删，后面所有列的 attnum 都会往上挪 —— 而 `pg_publication_rel.prattrs` 里存的是**旧的** attnum，没人去同步它。

### 发布端怎么把列列表变成过滤条件

解码时，pgoutput 插件要把「这张表要同步哪些列」算成一个位图，落在 `RelationSyncEntry.columns` 上。

入口是 `pgoutput_column_list_init()`（`src/backend/replication/pgoutput/pgoutput.c:1122`），它遍历所有发布，逐个把列列表取出来：

```c
// src/backend/replication/pgoutput/pgoutput.c:1151-1154
		/* Retrieve the bitmap of columns for a column list publication. */
		found_pub_collist |= check_and_fetch_column_list(pub,
														 entry->publish_as_relid,
														 entry->entry_cxt, &cols);
```

（`src/backend/replication/pgoutput/pgoutput.c:1150-1153`）

这里有个容易忽略的分支：**如果某个发布没有列列表，它等价于「全部列」**，会和别的发布的列列表做相等性比较：

```c
// src/backend/replication/pgoutput/pgoutput.c:1162-1169
		if (!cols)
		{
			/*
			 * Cache the table columns for the first publication with no
			 * specified column list to detect publication with a different
			 * column list.
			 */
			if (!relcols && (list_length(publications) > 1))
```

（`src/backend/replication/pgoutput/pgoutput.c:1157-1169`）

两个发布对同一张表给出不同列列表，PG 直接报错，不会合并：

```c
// src/backend/replication/pgoutput/pgoutput.c:1186-1189
		else if (!bms_equal(entry->columns, cols))
			ereport(ERROR,
					errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
					errmsg("cannot use different column lists for table \"%s.%s\" in different publications",
```

（`src/backend/replication/pgoutput/pgoutput.c:1185-1191`）

真正的过滤发生在 `logicalrep_should_publish_column()`（`src/backend/replication/logical/proto.c:1279`），这是发送侧的唯一裁决点：

```c
// src/backend/replication/logical/proto.c:1282-1287
	if (att->attisdropped)
		return false;

	/* If a column list is provided, publish only the cols in that list. */
	if (columns)
		return bms_is_member(att->attnum, columns);
```

（`src/backend/replication/logical/proto.c:1284-1288`）

注意 `att->attisdropped` 这个前置判断 —— 删掉的列即使 attnum 还留在位图里，也不会被发送。这条判断是后面「删列」场景能不出错的**唯一**原因。

### 订阅端怎么把远端列映射到本地列

订阅端的核心数据结构是 `LogicalRepRelMapEntry`，里面 `attrmap` 字段就是映射表：

```c
// src/include/replication/logicalrelation.h:30-33
	/* Mapping to local relation. */
	Oid			localreloid;	/* local relation id */
	Relation	localrel;		/* relcache entry (NULL when closed) */
	AttrMap    *attrmap;		/* map of local attributes to remote ones */
```

（`src/include/replication/logicalrelation.h:30-33`）

映射的构建过程在 `logicalrep_rel_open()`（`src/backend/replication/logical/relation.c:378` 起）里。关键代码是这一段：

```c
// src/backend/replication/logical/relation.c:441-456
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
```

（`src/backend/replication/logical/relation.c:441-457`）

**这里揭示了一个关键的不对称**：发布端按 attnum 存列表，订阅端却按**列名**匹配。`logicalrep_rel_att_by_name()`（`src/backend/replication/logical/relation.c:209`）就是个朴素的字符串比较：

```c
// src/backend/replication/logical/relation.c:213-219
	for (i = 0; i < remoterel->natts; i++)
	{
		if (strcmp(remoterel->attnames[i], attname) == 0)
			return i;
	}

	return -1;
```

（`src/backend/replication/logical/relation.c:213-219`）

两端都少了列，订阅端直接报错，不会静默跳过：

```c
// src/backend/replication/logical/relation.c:259-262
	if (!bms_is_empty(missingatts))
		ereport(ERROR,
				errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
				errmsg_plural("logical replication target relation \"%s.%s\" is missing replicated column: %s",
```

（`src/backend/replication/logical/relation.c:258-266`）

订阅端多出来的列则是另一回事 —— 它们走 `slot_fill_defaults()`（`src/backend/replication/logical/worker.c:736`）填默认值：

```c
// src/backend/replication/logical/worker.c:751-753
	/* We got all the data via replication, no need to evaluate anything. */
	if (num_phys_attrs == rel->remoterel.natts)
		return;
```

（`src/backend/replication/logical/worker.c:752-754`）

只有映射不上、且本地列有默认值表达式的列才会被填：

```c
// src/backend/replication/logical/worker.c:766-769
		if (rel->attrmap->attnums[attnum] >= 0)
			continue;

		defexpr = (Expr *) build_column_default(rel->localrel, attnum + 1);
```

（`src/backend/replication/logical/worker.c:766-771`）

**「订阅端多列」有默认值就能跑，「订阅端少列」直接报错** —— 这条不对称是理解后续所有 DDL 场景的钥匙。

## 逻辑复制支持DDL的实现

### 逻辑复制表级同步支持自动DDL

在逻辑复制支持DDL的需求实现中，指定的语法格式如下：

```sql
CREATE PUBLICATION pub FOR ALL TABLES WITH (ddl='table,others');
```
或者对于单表：

```sql
CREATE PUBLICATION pub FOR TABLE my_table WITH (ddl='table,others');
```
通过`ddl`参数来指定是否开启ddl自动同步。

表级同步支持自动DDL分为两种情况：
1. 订阅端表已经存在；
2. 订阅端表不存在；

#### 表级同步订阅端表已经存在

若发布端的表是订阅端的子集，且列名匹配，则可以正常复制。

比如发布端有a，b，c列，订阅端有a，b，c，d列(d列可以为空或者有默认值)。

且对于后续的列变更均可以自动同步，比如：

```sql
ALTER TABLE t ADD COLUMN c int;
ALTER TABLE t DROP COLUMN c;
```
若订阅端列少或者列名不匹配，则无法正常复制。

#### 表级同步订阅端表不存在

通过重新执行捕获的客户端sql语句，在订阅端创建表，两端的表结构最终一致。

### 逻辑复制列级同步支持自动DDL

如果订阅端表已经存在，将不同步第一次创建表的DDL，只同步后续DDL。如add/drop column。

结合上面的列级复制，可能会出现如下语法：

```sql
CREATE PUBLICATION pub FOR TABLE my_table (col1, col2) WITH (ddl='table,others');
```
按照上面的语法，创建了一个发布者，指定要同步my_table的列col1，col2，但因为开启了ddl自动同步的功能，所以就可能出现如下几种情况：

#### ddl同步完整的表结构

同步my_table的完整表结构到订阅端，这个时候订阅端的my_table的表结构和发布端完全一致。

 1. 方式一：由于有完整的表结构，可以选择同步所有的列数据，但此时订阅端存储空间会增长，且会对更改列级同步的语意；
 2. 方式二：虽然有完整的表结构，但只同步指定的列，此时没有改变列级同步的语意，但表结构里有多余的表字段；

同步完整的表结构时，当发布端表结构发生变更，比如新增列时会再次出发同步。

#### ddl仅同步指定的列

ddl同步的时候，仅同步my_table里的col1, col2列，dml同步的时候也仅同步对应列的数据。

需要对ddl同步做特殊处理，需要重写用户输入的ddl。

在后续发布端表结构发生表更时，比如新增列时，无需再同步DDL。

## DDL 与列级复制叠加的三个具体故障点

上面两节讲的是设计意图，这一节讲的是**按 PG 18 的真实机制去推演，哪一步会真的坏掉**。

### 故障点一：加列 —— attnum 位移让列列表指向错列

这是最容易踩的一个，因为它的表象是「数据串列了」，而不是「报错了」。

假设发布端表是 `t(id, col1, col2)`，发布 `FOR TABLE t (col1, col2)`。建发布时 `pub_collist_validate()` 把列名翻成 attnum 位图，`col1` 是 2、`col2` 是 3，位图 `{2, 3}` 存进 `pg_publication_rel.prattrs`。

现在发布端执行 `ALTER TABLE t ADD COLUMN c3 int DEFAULT 0`。`ATExecAddColumn()`（`src/backend/commands/tablecmds.c:7793`）会把新列追加到 `pg_attribute`。

**attnum 递增，列名不变** —— 所以 `col1` 还是 2、`col2` 还是 3，位图 `{2, 3}` 依然指向对的列。

**加列本身不破坏 attnum 位图。** 但如果加列之后又**删了一列**，问题就来了。

### 故障点二：删列 —— attnum 收缩让列列表整体错位

PG 的删列不是物理删除，是给 `pg_attribute` 打一个 `attisdropped` 标记。`RemoveAttributeById()`（`src/backend/catalog/heap.c:2008`）是干这事的：

```c
// src/backend/catalog/heap.c:1999-2008
/*
 *		RemoveAttributeById
 *
 * This is the guts of ALTER TABLE DROP COLUMN: actually mark the attribute
 * deleted in pg_attribute.  We also remove pg_statistic entries for it.
 * (Everything else needed, such as getting rid of any pg_attrdef entry,
 * is handled by dependency.c.)
 */
void
RemoveAttributeById(Oid relid, AttrNumber attnum)
```

（`src/backend/catalog/heap.c:2001-2008`）

标记成 dropped 的列，attnum **不回收**，后面的列 attnum 也**不变**。这一点很关键 —— 它意味着：

- `prattrs` 里存的 attnum **不会因为删列而失效**；
- 位图 `{2, 3}` 里的 2 如果是被删的那列，发送侧靠 `att->attisdropped` 把它排除掉（`src/backend/replication/logical/proto.c:1284`）；
- 订阅端 `logicalrep_rel_open()` 也靠 `attr->attisdropped` 把本地对应槽位置成 -1（`src/backend/replication/logical/relation.c:446-450`）。

所以**纯逻辑复制的删列，列级发布是安全的**。但这是 PG 内置逻辑复制的行为 —— 它**不删订阅端的列**。

### 故障点三：一旦 DDL 也同步了，两套机制开始打架

这才是本文的核心矛盾。DDL 复制一旦打开，订阅端会真的执行 `ALTER TABLE`，两套「列消失」的机制就会撞车：

| 场景 | 逻辑复制自身的处理 | DDL 复制叠加后 |
| --- | --- | --- |
| 发布端删列 | 停止发送该列；订阅端列保留 | 订阅端也执行 DROP COLUMN，本地列真没了 |
| 发布端加列 | 新列不在 `prattrs` 里，不发送 | 订阅端加出这列，但它不在列列表里，永远不会有数据 |

第二行是重点。**发布端加的列不在列列表里，所以它永远不会被发送；但 DDL 复制会让订阅端也长出这一列。** 结果是订阅端多了一列永远为 NULL（或默认值）的列 —— 这在功能上没错，但它让订阅端的表结构**永远追不上**发布端的「有效列集合」的语义。

反过来，删列那行才是真正会炸的：DDL 复制让订阅端执行了 DROP COLUMN，而逻辑复制侧对同一张表的 `attrmap` 是在 `logicalrep_rel_open()` 里缓存的。如果 DDL 在两条 DML 之间落地，订阅端的本地列已经没了，但 `attrmap` 缓存的映射还在指向旧位置。

`logicalrep_relmap_update()`（`src/backend/replication/logical/relation.c:164`）是这条缓存的刷新点，它在收到发布端新的 RELATION 消息时触发：

```c
// src/backend/replication/logical/relation.c:180-183
	if (found)
		logicalrep_relmap_free_entry(entry);

	memset(entry, 0, sizeof(LogicalRepRelMapEntry));
```

（`src/backend/replication/logical/relation.c:181-184`）

**结论：DDL 复制必须让发布端在 DDL 之后重新发一次 RELATION 消息，订阅端的映射才会重建。** 这是设计约束，不是可选优化。

## 怎么验证：把上面每个推演跑出来

这一节是可复现的证据。准备两台 PG 18：

```bash
# 发布端
createdb pubsrc
psql pubsrc -c "CREATE TABLE t(id int primary key, col1 text, col2 text);"
psql pubsrc -c "INSERT INTO t VALUES (1,'a1','a2'),(2,'b1','b2');"
psql pubsrc -c "CREATE PUBLICATION pub FOR TABLE t (col1, col2);"
```

```sql
-- 看列列表存成了什么（注意 prattrs 是 attnum，不是列名）
SELECT r.prpubid, r.prrelid, r.prattrs
FROM pg_publication_rel r
WHERE r.prpubid = 'pub'::regpublication;
```

输出会是一串 int2vector，比如 `{2,3}`。**这就是本文所有分析的起点** —— 列列表是以 attnum 存的。

订阅端建表时**故意少一列**，观察报错：

```sql
-- 订阅端：故意只有 id, col1
CREATE TABLE t(id int primary key, col1 text);
```

```bash
createdb pubdst
psql pubdst -c "CREATE SUBSCRIPTION sub CONNECTION 'host=127.0.0.1 dbname=pubdst user=repl' PUBLICATION pub WITH (copy_data = true);"
```

订阅端会报出这段错误（源码在 `src/backend/replication/logical/relation.c:258-266`）：

```
ERROR:  logical replication target relation "public.t" is missing replicated column: "col2"
```

这就是「订阅端少列直接报错」的实证。反过来验证「订阅端多列能跑」：

```sql
-- 订阅端：多一列 d，带默认值
ALTER TABLE t ADD COLUMN d int DEFAULT 42;
```

订阅恢复后，`d` 全部是 42 —— 走的是 `slot_fill_defaults()`（`src/backend/replication/logical/worker.c:736`）那条路。

再验证删列在**纯逻辑复制**下是安全的：

```sql
-- 发布端
ALTER TABLE t DROP COLUMN col2;
```

发布端 `prattrs` 仍然是 `{2,3}`（没人去改它），但 `col2` 已被标记 dropped，发送侧 `logicalrep_should_publish_column()` 把它排除。订阅端**不会**收到这个删列，`t` 表结构保持原样，数据继续复制。这验证了「attnum 不回收 + attisdropped 过滤」这条机制确实在起作用。

要确认列列表的实际生效范围，看输出插件发的关系描述：

```sql
-- 发布端
SELECT slot_name, plugin, slot_type FROM pg_replication_slots;
```

```bash
pg_recvlogical -d pubsrc -S pgoutput_slot --start -f /dev/stdout
```

关系描述里只会出现 `col1`、`col2` 两列，不会有 `id`。

## 取舍：两条路线的代价

把上面的故障点摊开，DDL 与列级复制的组合实际上只有两条路可走。

| 方案 | DDL 同步范围 | DML 同步范围 | 订阅端 schema | 代价 |
| --- | --- | --- | --- | --- |
| A：完整 DDL + 部分 DML | 整张表 | 只同步指定列 | 与发布端完全一致 | 订阅端多出永远为 NULL 的列 |
| B：只同步指定列的 DDL | 需重写用户 SQL | 只同步指定列 | 与发布端的「有效列子集」一致 | 必须实现 SQL 重写，语义风险高 |

**方案 A（完整 DDL + 部分 DML）** 的好处是不碰用户的 SQL 语句，重放时不会有语义歧义。代价是订阅端表里有一批「结构上有、但永远没数据」的列。

这批空列不是纯粹的浪费 —— 它们正好是**未来扩列的预留位**。发布端后续把这列加进列列表的那一刻，订阅端不需要任何结构变更就能立刻开始收数据。方案 A 把「结构变化」和「数据范围变化」彻底解耦了。

**方案 B（重写 SQL）** 能让两端结构严格对齐，但要求实现方能正确重写任意 DDL —— 加列要判断这列在不在列列表里，删列要判断删的是不是列表里的列，改类型还要处理默认值和索引。

方案 B 的麻烦在于 DDL 的形态远不止三种。`ALTER TABLE` 带子句、`CREATE TABLE ... LIKE`、分区表、带生成列的表 —— 每一种重写规则都不一样，而且用户可以写任意合法的 SQL。重写器一旦漏掉一种情况，订阅端就会进入「结构错位」状态，而这种错位往往要到下一次 DML 应用时才暴露。

**从工程代价看，方案 A 明显更划算。** 它把复杂度从「重写任意 DDL」降到「不重写任何 DDL」，而后者在 PG 18 里本来就有现成的路径 —— 捕获原始 SQL 存进系统表当队列，订阅端重新 parse 再 execute。

## 坑与校验清单

**坑一：列列表存 attnum，不存列名。** 任何直接改 `pg_publication_rel.prattrs` 的操作都是自找麻烦。要改列列表就用 `ALTER PUBLICATION pub SET TABLE t (col1, col2)`。

**坑二：同一张表被多个发布覆盖时，列列表必须完全一致。** 报错原文是 `cannot use different column lists for table "..." in different publications`（`src/backend/replication/pgoutput/pgoutput.c:1189`）。

一个发布带列列表、另一个不带，也算「不一致」—— 不带列列表等价于全部列。

**坑三：不要把列列表和虚拟生成列混用。** `pub_collist_validate()` 直接拒绝虚拟生成列（`src/backend/catalog/pg_publication.c:585-590`）。

但**存储型**生成列是可以进列列表的 —— 它靠 `publish_generated_columns` 控制（`src/backend/replication/logical/proto.c:1294-1296`）。

**坑四：列列表和 `REPLICA IDENTITY` 的关系容易被忽略。** 更新和删除要靠 replica identity 定位行，而 replica identity 的列必须**同时**在列列表里。

否则发布端发不出 key，订阅端 `entry->updatable` 会被置 false（`src/backend/replication/logical/relation.c:290` 起）。

**校验清单**（发布端和订阅端各跑一遍）：

```sql
-- 1. 列列表到底是什么（是 attnum）
SELECT prpubid::regpublication, prrelid::regclass, prattrs
FROM pg_publication_rel;

-- 2. 订阅端缺列 / 多列的实际状态
SELECT c.relname, a.attname, a.attnum, a.attisdropped
FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
WHERE c.relname = 't' AND a.attnum > 0
ORDER BY a.attnum;

-- 3. 复制进度与报错（订阅端）
SELECT subname, srsubstate, srsublsn FROM pg_subscription_rel;

-- 4. 订阅端 worker 的日志里有没有 missing replicated column
--    日志级别调到 log_min_messages = debug2 再看
```

**第 4 步是最容易被跳过、但最值得做的一步。** 「missing replicated column」这个错误在 apply worker 里抛出，会让整个复制连接停在那里等人工介入，而不是跳过那条消息继续跑。不看日志的话，表结构看起来「没问题」，数据却悄悄停住了。

## 结论

对于逻辑复制列级同步时的ddl如何同步的本质是：是否允许发布端和订阅端的表结构不一致。

- 如果要保持允许发布端和订阅端表结构可以不一致，那就需要保证ddl同步的时候构造新的指定列的sql同步；
- 如果要限制逻辑同步支持DDL的场景，发布端和订阅端表结构完全一致，那就需要ddl同步时同步完整的表结构；同时为了减少数据的存储，DML可以考虑只同步指定的列。

由于当前的逻辑复制支持ddl设计实现采用把客户端的sql保存下来传到订阅端重新执行，因而无法做到对sql重写，订阅端将会是完整的表结构。同步DML数据时还是按照指定的列来同步。

按 PG 18 的真实机制再补一句：**采用「完整 DDL + 部分 DML」这条路线，不只是因为重写 SQL 麻烦，还因为列列表存的是 attnum 而订阅端按列名匹配**（`src/backend/replication/logical/proto.c:1279` 与 `src/backend/replication/logical/relation.c:209` 方向相反）。

只要 DDL 动了列，两端的列集合就会以不同方式变化 —— 发布端靠 `attisdropped` 静默排除，订阅端靠报错或默认值填补。

方案 A 让订阅端结构始终等于发布端结构，反而让这个不对称失去意义。

配套的硬约束是：**DDL 之后必须让发布端重发 RELATION 消息**，否则订阅端 `attrmap` 里缓存的旧映射会让后续 DML 落到错误的列上。`logicalrep_relmap_update()`（`src/backend/replication/logical/relation.c:164`）就是这条刷新路径。
