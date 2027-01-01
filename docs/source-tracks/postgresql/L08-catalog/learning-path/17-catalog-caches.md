---
description: "系统目录就是普通表，但读它们靠 relcache 与 syscache 两级缓存：目录表的物理形态、catcache 的哈希桶与负缓存、DDL 改动的失效广播，以及目录快照与 MVCC 数据快照的分工。"
tldr: "relcache 缓存已打开关系的描述符，syscache 缓存目录行的键值对；目录一改，改动方把失效消息塞进共享内存队列，别的 backend 作废自己的缓存条目。"
difficulty: 3
---

# 系统目录：一切皆表与两套缓存

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。系统目录表的物理形态、relcache 与 syscache 两级缓存、catcache 的哈希桶与负缓存、DDL 写路径与失效广播的跨进程时序、目录快照与 MVCC 数据快照的分工、目录竞争与膨胀的坑。源码锚定 REL_18_7（`/work/ai/cwork/postgres-rel18_7`） | 2026-12-11 |

> 这一章是「PostgreSQL 源码内核」L08 阶段的主线章。它把 L08 阶段那几篇深挖
> 材料（目录存储、syscache、目录快照、读目录表）串成一条线：**元数据存在哪、
> 怎么被读进内存、别的进程改了结构之后我怎么知道。**
>
> 一句话概括 PostgreSQL 的元数据观：**系统目录是普通表**。`pg_class` 就是一张
> 表，有自己的 OID（1259）、自己的堆文件、自己的一组 B-tree 索引。正因如此，
> 你可以用 `SELECT * FROM pg_class WHERE relname = 't'` 查它。但**读目录的
> 代码路径不是普通的 heap 扫描**——它有两级专门的缓存和一套跨进程的失效广播。
>
> 读完这一章，你应该能回答：为什么 `ALTER TABLE ADD COLUMN` 提交之后，别的
> 连接不需要重连就能看到新列？共享失效消息队列满了会发生什么？为什么查一个
> 不存在的表名会「缓存住不存在」？以及——目录快照和 MVCC 快照到底是什么关系。
>
> 配套源码：REL_18_7（`/work/ai/cwork/postgres-rel18_7`）。行号一律以这棵树为准。

## 1 目录表长什么样：pg_class 拆开看

先看最核心的一张目录表。`pg_class` 的定义在 `src/include/catalog/pg_class.h:CATALOG`，
一行代表一个关系（表、索引、视图、序列、物化视图、分区表……）：

```c
# src/include/catalog/pg_class.h:32-56
CATALOG(pg_class,1259,RelationRelationId) BKI_BOOTSTRAP BKI_ROWTYPE_OID(83,RelationRelation_Rowtype_Id) BKI_SCHEMA_MACRO
{
	/* oid */
	Oid			oid;

	/* class name */
	NameData	relname;

	/* OID of namespace containing this class */
	Oid			relnamespace BKI_DEFAULT(pg_catalog) BKI_LOOKUP(pg_namespace);

	/* OID of entry in pg_type for relation's implicit row type, if any */
	Oid			reltype BKI_LOOKUP_OPT(pg_type);

	/* OID of entry in pg_type for underlying composite type, if any */
	Oid			reloftype BKI_DEFAULT(0) BKI_LOOKUP_OPT(pg_type);

	/* class owner */
	Oid			relowner BKI_DEFAULT(POSTGRES) BKI_LOOKUP(pg_authid);

	/* access method; 0 if not a table / index */
	Oid			relam BKI_DEFAULT(heap) BKI_LOOKUP_OPT(pg_am);

	/* identifier of physical storage file */
	/* relfilenode == 0 means it is a "mapped" relation, see relmapper.c */
```

这几十个字段里，有几个是「关系描述符」的直接来源，也是后面 relcache 与
syscache 反复用到的：

| 字段 | 位置 | 含义 | 谁读它 |
| --- | --- | --- | --- |
| `relname` | `src/include/catalog/pg_class.h:relname` | 关系名（`NameData`，定长 64 字节） | syscache `RELNAMENSP` |
| `relnamespace` | `src/include/catalog/pg_class.h:relnamespace` | 所在 schema 的 OID | syscache `RELNAMENSP` |
| `reltype` | `src/include/catalog/pg_class.h:reltype` | 复合行类型的 OID | relcache → `rd_att->tdtypeid` |
| `relowner` | `src/include/catalog/pg_class.h:relowner` | 属主 | 权限检查 |
| `relam` | `src/include/catalog/pg_class.h:relam` | 表访问方法（默认 `heap`） | relcache → `rd_tableam` |
| `relfilenode` | `src/include/catalog/pg_class.h:relfilenode` | 物理文件标识，0 表示「映射关系」 | relcache → `rd_locator` |
| `relpages` / `reltuples` | `src/include/catalog/pg_class.h:relpages` | 估算的页数与行数 | 优化器定价 |
| `reltoastrelid` | `src/include/catalog/pg_class.h:reltoastrelid` | TOAST 表的 OID，没有则 0 | relcache 找 TOAST 关系 |
| `relhasindex` | `src/include/catalog/pg_class.h:relhasindex` | 是否（曾经）有索引 | 优化器与 `RelationGetIndexList` |
| `relisshared` | `src/include/catalog/pg_class.h:relisshared` | 是否跨数据库共享 | 决定失效消息的 `dbId` |
| `relkind` | `src/include/catalog/pg_class.h:relkind` | 关系类型（`'r'`/`'i'`/`'v'`/`'p'`…） | 全局 |
| `relnatts` | `src/include/catalog/pg_class.h:relnatts` | 用户属性个数 | relcache 决定建几个 `TupleDesc` 槽 |
| `relchecks` | `src/include/catalog/pg_class.h:relchecks` | CHECK 约束个数 | relcache 拉约束 |
| `relreplident` | `src/include/catalog/pg_class.h:relreplident` | 复制身份 | 逻辑复制 |

### 1 目录表自己也带索引

这是「一切皆表」最硬的一条证据。`pg_class` 自己有三个索引，
定义在 `src/include/catalog/pg_class.h:DECLARE_UNIQUE_INDEX_PKEY`：

```c
# src/include/catalog/pg_class.h:158-163
DECLARE_UNIQUE_INDEX_PKEY(pg_class_oid_index, 2662, ClassOidIndexId, pg_class, btree(oid oid_ops));
DECLARE_UNIQUE_INDEX(pg_class_relname_nsp_index, 2663, ClassNameNspIndexId, pg_class, btree(relname name_ops, relnamespace oid_ops));
DECLARE_INDEX(pg_class_tblspc_relfilenode_index, 3455, ClassTblspcRelfilenodeIndexId, pg_class, btree(reltablespace oid_ops, relfilenode oid_ops));

MAKE_SYSCACHE(RELOID, pg_class_oid_index, 128);
MAKE_SYSCACHE(RELNAMENSP, pg_class_relname_nsp_index, 128);
```

注意 `pg_class_oid_index` 的 OID 是 2662，`pg_class_relname_nsp_index` 是 2663。
**这些 OID 是写死在头文件里的常量**，运行时由 bootstrap 阶段建出来。

于是「查 `pg_class` 里 OID 为 12345 的那一行」这件事，走的是
**B-tree 索引扫描**，不是顺序扫描。syscache 的慢路径正是这么干的——下一节会
看到，`SearchCatCacheMiss` 直接拿 `cc_indexoid` 开一个索引扫描。

### 2 MAKE_SYSCACHE：目录表与缓存的绑定点

紧跟着索引定义的两行 `MAKE_SYSCACHE` 是整个 syscache 体系的入口：

```c
MAKE_SYSCACHE(RELOID, pg_class_oid_index, 128);
MAKE_SYSCACHE(RELNAMENSP, pg_class_relname_nsp_index, 128);
```

（`src/include/catalog/pg_class.h:MAKE_SYSCACHE`）

三个参数分别是：缓存枚举名、**作为键的索引**、初始哈希桶数（必须是 2 的幂）。
全树一共 85 条 `MAKE_SYSCACHE`（`src/include/catalog/*.h`），它们在
bootstrap 阶段被 `genbki.pl` 展开成两份生成文件：`src/include/catalog/syscache_ids.h`
里的枚举（`enum SysCacheIdentifier`）与 `src/include/catalog/syscache_info.h`
里的 `cacheinfo[]` 表——后者由 `src/backend/utils/cache/syscache.c:StaticAssertDecl` 包含进来。

**看到 `MAKE_SYSCACHE` 就该明白：这张目录表有一个专用的按键缓存。**

## 2 读目录的三条路

「读目录」不是一种操作，是三种。选哪条路，取决于你要的是**一个关系描述符**、
**一行目录元组**，还是**一批行**。

| 路径 | 入口 API | 缓存什么 | 失效粒度 | 典型调用点 |
| --- | --- | --- | --- | --- |
| relcache | `RelationIdGetRelation()` | 打开关系的 `Relation` 描述符 | 整个关系（按 relid） | `table_open()`、`heap_open()` |
| syscache | `SearchSysCache*()` | 目录行的整行元组（按键） | 单行（按哈希值） | `get_rel_name()`、`get_attnum()` |
| 裸扫描 | `systable_beginscan()` | 无缓存，直接扫堆或索引 | 不适用 | `RelationGetIndexList()`、VACUUM 遍历 |

三条路在**底层**是相通的：relcache 建描述符时要去读 `pg_class` 行，
syscache 未命中时要去读目录表的索引。这条「未命中就落到索引扫描」的边，
是理解后面所有内容的关键。

## 3 relcache：把关系「打开」成描述符

relcache 缓存的对象是 **`Relation`**——一个描述符结构体，定义在
`src/include/utils/rel.h:RelationData`。它里面最要紧的两块是：

- `rd_rel`（`src/include/utils/rel.h:rd_rel`）：一份 `pg_class` 行的**内存副本**
  （`Form_pg_class`），字段和 `pg_class` 一一对应；
- `rd_att`（`src/include/utils/rel.h:rd_att`）：由 `pg_attribute` 的行拼出来的
  `TupleDesc`——列的类型、typmod、collation、not-null 标记都在这。

另外 `rd_refcnt`（`rel.h:rd_refcnt`）是引用计数，`rd_isvalid`（`rel.h:rd_isvalid`）标记这条
描述符当前是否有效，`rd_isnailed`（`rel.h:rd_isnailed`）标记它是不是被「钉」在缓存里的
系统表。

### 3 取描述符的主入口

`RelationIdGetRelation()` 在 `src/backend/utils/cache/relcache.c:RelationIdGetRelation`。
它是「按 OID 打开一个关系」的入口，`table_open` 之类的宏最终都落到它：

```c
// src/backend/utils/cache/relcache.c:2153-2201
Relation
RelationIdGetRelation(Oid relationId)
{
	Relation	rd;

	AssertCouldGetRelation();

	/*
	 * first try to find reldesc in the cache
	 */
	RelationIdCacheLookup(relationId, rd);

	if (RelationIsValid(rd))
	{
		/* return NULL for dropped relations */
		if (rd->rd_droppedSubid != InvalidSubTransactionId)
		{
			Assert(!rd->rd_isvalid);
			return NULL;
		}

		RelationIncrementReferenceCount(rd);
		/* revalidate cache entry if necessary */
		if (!rd->rd_isvalid)
		{
			RelationRebuildRelation(rd);

			/*
			 * Normally entries need to be valid here, but before the relcache
			 * has been initialized, not enough infrastructure exists to
			 * perform pg_class lookups. The structure of such entries doesn't
			 * change, but we still want to update the rd_rel entry. So
			 * rd_isvalid = false is left in place for a later lookup.
			 */
			Assert(rd->rd_isvalid ||
				   (rd->rd_isnailed && !criticalRelcachesBuilt));
		}
		return rd;
	}

	/*
	 * no reldesc in the cache, so have RelationBuildDesc() build one and add
	 * it.
	 */
	rd = RelationBuildDesc(relationId, true);
	if (RelationIsValid(rd))
		RelationIncrementReferenceCount(rd);
	return rd;
}
```

三个细节值得逐字读：

1. **先查哈希表**（`RelationIdCacheLookup`）。relcache 本身是一张以 OID 为键的
   哈希表，由 `RelationCacheInitialize()`（`relcache.c:RelationCacheInitialize`）建出来。
2. **命中但 `rd_isvalid` 为假**时，走 `RelationRebuildRelation()`（`relcache.c:RelationRebuildRelation`）
   原地重建，而不是重新分配描述符——这样持有指针的代码（比如正在执行的
   executor 节点）不会踩到被 free 的内存。
3. **未命中**时走 `RelationBuildDesc()`（`relcache.c:RelationBuildDesc`）。它去 `pg_class`
   里捞那一行，顺带把 `pg_attribute` 的行拼成 `TupleDesc`。

### 4 建描述符：pg_class 行 + pg_attribute 行

`RelationBuildDesc()`（`src/backend/utils/cache/relcache.c:RelationBuildDesc`）的主干是：
`ScanPgRelation()` 拿到 `pg_class` 行 → `AllocateRelationDesc()` 分配描述符 →
`RelationBuildTupleDesc()` 拼 `TupleDesc` → `RelationInitPhysicalAddr()` 算物理
文件位置。

拼 `TupleDesc` 的那段在 `relcache.c:RelationBuildTupleDesc`，它显式地对 `pg_attribute` 开了一个
**两键索引扫描**（`attrelid = ? AND attnum > 0`）：

```c
// src/backend/utils/cache/relcache.c:546-570
	/*
	 * Form a scan key that selects only user attributes (attnum > 0).
	 * (Eliminating system attribute rows at the index level is lots faster
	 * than fetching them.)
	 */
	ScanKeyInit(&skey[0],
				Anum_pg_attribute_attrelid,
				BTEqualStrategyNumber, F_OIDEQ,
				ObjectIdGetDatum(RelationGetRelid(relation)));
	ScanKeyInit(&skey[1],
				Anum_pg_attribute_attnum,
				BTGreaterStrategyNumber, F_INT2GT,
				Int16GetDatum(0));

	/*
	 * Open pg_attribute and begin a scan.  Force heap scan if we haven't yet
	 * built the critical relcache entries (this includes initdb and startup
	 * without a pg_internal.init file).
	 */
	pg_attribute_desc = table_open(AttributeRelationId, AccessShareLock);
	pg_attribute_scan = systable_beginscan(pg_attribute_desc,
										   AttributeRelidNumIndexId,
										   criticalRelcachesBuilt,
										   NULL,
										   2, skey);
```

注意 `pg_attribute` 的 `attnum` 索引是 `pg_attribute_relid_attnum_index`
（`src/include/catalog/pg_attribute.h:MAKE_SYSCACHE`），对应 syscache `ATTNUM`。

**这就串起来了**：relcache 描述符里的列信息，来源正是 syscache 的近亲——
一次走索引的目录扫描。

### 5 nailed 条目与 relcache init file

有一批关系是「钉」在缓存里的（`rd_isnailed`）：`pg_class`、`pg_attribute`、
`pg_proc`、`pg_type`、`pg_database` 这些系统表本身。它们在 relcache 还没完全
初始化时就要能用，所以走的是 `formrdesc()`（`relcache.c:formrdesc`）——用编译期
生成的硬编码元组描述符先把坑位填上，真实数据等 `RelationCacheInitializePhase3()`
（`relcache.c:RelationCacheInitializePhase3`）再去读 `pg_class` 补齐。

再往上一层，PG 还会把「启动期最常用的那批 relcache 条目」序列化成一个磁盘文件
`pg_internal.init`（文件名常量 `RELCACHE_INIT_FILENAME`，定义在
`src/include/utils/relcache.h:RELCACHE_INIT_FILENAME`），下次启动直接加载，省掉重复读目录。
写与读分别在
`relcache.c:write_relcache_init_file`（`write_relcache_init_file`）与 `relcache.c:load_relcache_init_file`
（`load_relcache_init_file`）。这个文件本身也是需要失效的——
`RegisterRelcacheInvalidation()` 里有一段专门在提交时标记它要删
（`src/backend/utils/cache/inval.c:RegisterRelcacheInvalidation`）。

### 6 relcache 条目的生命周期

```mermaid
stateDiagram-v2
    [*] --> 未打开: RelationIdGetRelation 未命中
    未打开 --> 有效: RelationBuildDesc 读 pg_class + pg_attribute
    有效 --> 有效: 引用计数 +1（RelationIncrementReferenceCount）
    有效 --> 无效: 收到 relcache 失效消息（rd_isvalid = false）
    无效 --> 有效: RelationRebuildRelation 原地重建
    有效 --> 销毁: 引用计数归零 + 收到失效（RelationClearRelation）
    无效 --> 销毁: RelationClearRelation
    销毁 --> [*]
```

图里「无效」这个状态是 lazy rebuild 的关键：失效不是「立刻重读目录」，
而是「标记为脏，下次用到时再读」。DDL 风暴期间，这个 laziness 决定了成本
落在**下一次访问**上，而不是落在**失效消息处理**上。

## 4 syscache：目录行的键值缓存

relcache 缓存的是「打开的关系描述符」，syscache 缓存的是「目录行的键值对」。
两者的键不一样：relcache 的键是 OID，syscache 的键是**复合键**——
由 `MAKE_SYSCACHE` 指定的那条索引的前 N 列构成。

### 7 CatCache：一张哈希表加一堆链表

syscache 的底层结构是 `CatCache`，定义在 `src/include/utils/catcache.h:catcache`：

```c
# src/include/utils/catcache.h:44-71
typedef struct catcache
{
	int			id;				/* cache identifier --- see syscache.h */
	int			cc_nbuckets;	/* # of hash buckets in this cache */
	TupleDesc	cc_tupdesc;		/* tuple descriptor (copied from reldesc) */
	dlist_head *cc_bucket;		/* hash buckets */
	CCHashFN	cc_hashfunc[CATCACHE_MAXKEYS];	/* hash function for each key */
	CCFastEqualFN cc_fastequal[CATCACHE_MAXKEYS];	/* fast equal function for
													 * each key */
	int			cc_keyno[CATCACHE_MAXKEYS]; /* AttrNumber of each key */
	int			cc_nkeys;		/* # of keys (1..CATCACHE_MAXKEYS) */
	int			cc_ntup;		/* # of tuples currently in this cache */
	int			cc_nlist;		/* # of CatCLists currently in this cache */
	int			cc_nlbuckets;	/* # of CatCList hash buckets in this cache */
	dlist_head *cc_lbucket;		/* hash buckets for CatCLists */
	const char *cc_relname;		/* name of relation the tuples come from */
	Oid			cc_reloid;		/* OID of relation the tuples come from */
	Oid			cc_indexoid;	/* OID of index matching cache keys */
	bool		cc_relisshared; /* is relation shared across databases? */
	slist_node	cc_next;		/* list link */
	ScanKeyData cc_skey[CATCACHE_MAXKEYS];	/* precomputed key info for heap
											 * scans */

	/*
	 * Keep these at the end, so that compiling catcache.c with CATCACHE_STATS
	 * doesn't break ABI for other modules
	 */
#ifdef CATCACHE_STATS
```

逐字段读：

- `cc_reloid` / `cc_indexoid`：这张缓存背后是哪张目录表、用的是它的哪条索引；
- `cc_keyno[4]` / `cc_nkeys`：参与比较的列号（最多 4 个，`CATCACHE_MAXKEYS`）；
- `cc_bucket`：**元组**的哈希桶数组，每个桶是一个 dlist，按 LRU 排列；
- `cc_lbucket`：**CatCList**（部分键查找结果）的哈希桶；
- `cc_ntup` / `cc_nlist`：当前缓存了多少元组、多少链表。

缓存里的每个条目是 `CatCTup`（`catcache.h:catctup`），它持有**整行元组的副本**，
外加四个键值（`keys[4]`，正缓存时指向元组内部，负缓存时单独分配）：

```c
# src/include/utils/catcache.h:88-136
typedef struct catctup
{
	int			ct_magic;		/* for identifying CatCTup entries */
#define CT_MAGIC   0x57261502

	uint32		hash_value;		/* hash value for this tuple's keys */

	/*
	 * Lookup keys for the entry. By-reference datums point into the tuple for
	 * positive cache entries, and are separately allocated for negative ones.
	 */
	Datum		keys[CATCACHE_MAXKEYS];

	/*
	 * Each tuple in a cache is a member of a dlist that stores the elements
	 * of its hash bucket.  We keep each dlist in LRU order to speed repeated
	 * lookups.
	 */
	dlist_node	cache_elem;		/* list member of per-bucket list */

	/*
	 * A tuple marked "dead" must not be returned by subsequent searches.
	 * However, it won't be physically deleted from the cache until its
	 * refcount goes to zero.  (If it's a member of a CatCList, the list's
	 * refcount must go to zero, too; also, remember to mark the list dead at
	 * the same time the tuple is marked.)
	 *
	 * A negative cache entry is an assertion that there is no tuple matching
	 * a particular key.  This is just as useful as a normal entry so far as
	 * avoiding catalog searches is concerned.  Management of positive and
	 * negative entries is identical.
	 */
	int			refcount;		/* number of active references */
	bool		dead;			/* dead but not yet removed? */
	bool		negative;		/* negative cache entry? */
	HeapTupleData tuple;		/* tuple management header */

	/*
	 * The tuple may also be a member of at most one CatCList.  (If a single
	 * catcache is list-searched with varying numbers of keys, we may have to
	 * make multiple entries for the same tuple because of this restriction.
	 * Currently, that's not expected to be common, so we accept the potential
	 * inefficiency.)
	 */
	struct catclist *c_list;	/* containing CatCList, or NULL if none */

	CatCache   *my_cache;		/* link to owning catcache */
	/* properly aligned tuple data follows, unless a negative entry */
} CatCTup;
```

源码注释把负缓存的语义讲得很清楚：「A negative cache entry is an assertion
that there is no tuple matching a particular key. This is just as useful as a
normal entry so far as avoiding catalog searches is concerned.」
——「断言这个键没有对应的行」，在**避免目录搜索**这件事上，它和正条目一样有用。

`CatCList`（`catcache.h:catclist`）是「用前 K 个键查出来的所有行」的集合，
用来支持「按名字前缀列出所有候选」这类半键查询。

### 8 初始化：85 个缓存一次建好

`InitCatalogCache()` 在 `src/backend/utils/cache/syscache.c:InitCatalogCache`：

```c
// src/backend/utils/cache/syscache.c:109-136
void
InitCatalogCache(void)
{
	int			cacheId;

	Assert(!CacheInitialized);

	SysCacheRelationOidSize = SysCacheSupportingRelOidSize = 0;

	for (cacheId = 0; cacheId < SysCacheSize; cacheId++)
	{
		/*
		 * Assert that every enumeration value defined in syscache.h has been
		 * populated in the cacheinfo array.
		 */
		Assert(OidIsValid(cacheinfo[cacheId].reloid));
		Assert(OidIsValid(cacheinfo[cacheId].indoid));
		/* .nbuckets and .key[] are checked by InitCatCache() */

		SysCache[cacheId] = InitCatCache(cacheId,
										 cacheinfo[cacheId].reloid,
										 cacheinfo[cacheId].indoid,
										 cacheinfo[cacheId].nkeys,
										 cacheinfo[cacheId].key,
										 cacheinfo[cacheId].nbuckets);
		if (!PointerIsValid(SysCache[cacheId]))
			elog(ERROR, "could not initialize cache %u (%d)",
				 cacheinfo[cacheId].reloid, cacheId);
```

它遍历 `cacheinfo[]`（由 `genbki.pl` 从 `MAKE_SYSCACHE` 生成），对每一个调用
`InitCatCache()`（`src/backend/utils/cache/catcache.c:InitCatCache`）分配哈希桶。

注意这一句注释：「**Interrogation of the database to complete initialization
of a cache happens upon first use of that cache**」——初始化阶段**不碰数据库**，
真正的表描述符与索引元数据留到第一次使用时再补（`InitCatCachePhase2`，
`catcache.c:InitCatCachePhase2`）。这是 PG 启动路径能保持轻量的原因之一。

同时它把两张 OID 数组（`SysCacheRelationOid` 与 `SysCacheSupportingRelOid`）
排序去重，供 `RelationHasSysCache()`（`syscache.c:RelationHasSysCache`）做二分查找。

### 9 负缓存：「这个对象不存在」也是一条缓存

`SearchCatCacheInternal` 在哈希桶里找到 `ct->negative == true` 的条目时，
**直接返回 NULL**。也就是说，「查不到」这件事本身被缓存下来了。

负缓存条目在 `SearchCatCacheMiss()` 的末尾创建，
`src/backend/utils/cache/catcache.c:SearchCatCacheMiss`：

```c
// src/backend/utils/cache/catcache.c:1600-1624
	/*
	 * If tuple was not found, we need to build a negative cache entry
	 * containing a fake tuple.  The fake tuple has the correct key columns,
	 * but nulls everywhere else.
	 *
	 * In bootstrap mode, we don't build negative entries, because the cache
	 * invalidation mechanism isn't alive and can't clear them if the tuple
	 * gets created later.  (Bootstrap doesn't do UPDATEs, so it doesn't need
	 * cache inval for that.)
	 */
	if (ct == NULL)
	{
		if (IsBootstrapProcessingMode())
			return NULL;

		ct = CatalogCacheCreateEntry(cache, NULL, arguments,
									 hashValue, hashIndex);

		/* Creating a negative cache entry shouldn't fail */
		Assert(ct != NULL);

		CACHE_elog(DEBUG2, "SearchCatCache(%s): Contains %d/%d tuples",
				   cache->cc_relname, cache->cc_ntup, CacheHdr->ch_ntup);
		CACHE_elog(DEBUG2, "SearchCatCache(%s): put neg entry in bucket %d",
				   cache->cc_relname, hashIndex);

```

看 `CatalogCacheCreateEntry()`（`catcache.c:CatalogCacheCreateEntry`）怎么区分正负缓存：正缓存时
`ntp` 非空，条目里是元组的完整拷贝；负缓存时 `ntp` 为 NULL，只把**键**拷进去，
其余列全是 NULL（`ct->negative = (ntp == NULL)`）。

**负缓存多久失效？** 没有时间上限。它靠失效消息活着：

- 新建对象时，插入路径会为新元组算哈希值并发一条 catcache 失效消息
  （`src/backend/utils/cache/catcache.c:PrepareToInvalidateCacheTuple`），
  哈希值相同的负条目当场作废；
- 对象被删掉时，同样发消息作废对应的正条目；
- 整表失效（`SHAREDINVALCATALOG_ID`）或 SI 队列溢出触发的全量重置
  （`InvalidateSystemCaches`，`src/backend/utils/cache/inval.c:InvalidateSystemCaches`）会清空一切。

所以负缓存的生命周期由**目录改动**决定，不由时间决定。这也解释了它为什么
是安全的：只要「创建对象」这个动作总会发出失效消息，负缓存就不会过期。

一个例外：**bootstrap 模式不建负条目**（`catcache.c:SearchCatCacheMiss` 的
`IsBootstrapProcessingMode()` 判断），因为 bootstrap 阶段的失效机制还没起来，
建了就清不掉。

### 10 syscache 提供的具体查找接口

`syscache.c` 提供 `SearchSysCache` / `SearchSysCache1..4`
（`syscache.c:SearchSysCache`-`syscache.c:SearchSysCache4`）、`SearchSysCacheExists`
（`syscache.c:SearchSysCacheExists`）、`GetSysCacheOid`（`syscache.c:GetSysCacheOid`）、
`SearchSysCacheAttNum`（`syscache.c:SearchSysCacheAttNum`）等。宏 `SearchSysCacheExists1`
定义在 `src/include/utils/syscache.h:SearchSysCacheExists1`。

另外 `lsyscache.c` 是一层**语义化包装**：它不直接暴露 `SearchSysCache`，
而是给出 `get_rel_name()`、`get_attnum()`、`get_relnatts()` 这类
「拿到我要的那个字段」的函数。内核代码几乎都走 `lsyscache.c` 这一层。

## 5 查找路径：快路径与慢路径

一次 syscache 查找分两段。快路径是哈希表比对，慢路径是真的去扫目录表。

```mermaid
flowchart TD
    A["SearchSysCache1(RELOID, oid)"] --> B["SearchCatCache1"]
    B --> C["SearchCatCacheInternal"]
    C --> D{"缓存已初始化?"}
    D -- 否 --> E["ConditionalCatalogCacheInitializeCache<br/>读目录表元数据补齐"]
    E --> F
    D -- 是 --> F["CatalogCacheComputeHashValue<br/>按键算哈希"]
    F --> G["HASH_INDEX 定位桶"]
    G --> H{"桶里找到<br/>hash_value 相同且键相等?"}
    H -- 是且 positive --> I["refcount++<br/>返回元组"]
    H -- 是且 negative --> J["返回 NULL"]
    H -- 否 --> K["SearchCatCacheMiss"]
    K --> L["systable_beginscan<br/>走 cc_indexoid 索引扫描"]
    L --> M{"扫到行?"}
    M -- 是 --> N["CatalogCacheCreateEntry<br/>建正缓存条目"]
    M -- 否 --> O["建负缓存条目"]
    N --> I
    O --> J
```

快路径的核心在 `src/backend/utils/cache/catcache.c:SearchCatCacheInternal`：

```c
// src/backend/utils/cache/catcache.c:1433-1500
	/*
	 * find the hash bucket in which to look for the tuple
	 */
	hashValue = CatalogCacheComputeHashValue(cache, nkeys, v1, v2, v3, v4);
	hashIndex = HASH_INDEX(hashValue, cache->cc_nbuckets);

	/*
	 * scan the hash bucket until we find a match or exhaust our tuples
	 *
	 * Note: it's okay to use dlist_foreach here, even though we modify the
	 * dlist within the loop, because we don't continue the loop afterwards.
	 */
	bucket = &cache->cc_bucket[hashIndex];
	dlist_foreach(iter, bucket)
	{
		ct = dlist_container(CatCTup, cache_elem, iter.cur);

		if (ct->dead)
			continue;			/* ignore dead entries */

		if (ct->hash_value != hashValue)
			continue;			/* quickly skip entry if wrong hash val */

		if (!CatalogCacheCompareTuple(cache, nkeys, ct->keys, arguments))
			continue;

		/*
		 * We found a match in the cache.  Move it to the front of the list
		 * for its hashbucket, in order to speed subsequent searches.  (The
		 * most frequently accessed elements in any hashbucket will tend to be
		 * near the front of the hashbucket's list.)
		 */
		dlist_move_head(bucket, &ct->cache_elem);

		/*
		 * If it's a positive entry, bump its refcount and return it. If it's
		 * negative, we can report failure to the caller.
		 */
		if (!ct->negative)
		{
			ResourceOwnerEnlarge(CurrentResourceOwner);
			ct->refcount++;
			ResourceOwnerRememberCatCacheRef(CurrentResourceOwner, &ct->tuple);

			CACHE_elog(DEBUG2, "SearchCatCache(%s): found in bucket %d",
					   cache->cc_relname, hashIndex);

#ifdef CATCACHE_STATS
			cache->cc_hits++;
#endif

			return &ct->tuple;
		}
		else
		{
			CACHE_elog(DEBUG2, "SearchCatCache(%s): found neg entry in bucket %d",
					   cache->cc_relname, hashIndex);

#ifdef CATCACHE_STATS
			cache->cc_neg_hits++;
#endif

			return NULL;
		}
	}

	return SearchCatCacheMiss(cache, nkeys, hashValue, hashIndex, v1, v2, v3, v4);
}
```

三个设计点：

1. **桶内是 LRU**。命中之后 `dlist_move_head()` 把条目挪到桶头，
   热点条目自然浮到前面。
2. **先比哈希值再比键**。哈希值是 32 位，冲突概率不低，但绝大多数不匹配
   在这一层就被筛掉了。
3. **死条目跳过**。`ct->dead` 的条目还在桶里，但不会被返回。

慢路径 `SearchCatCacheMiss()`（`catcache.c:SearchCatCacheMiss`）是 `pg_noinline` 的——
源码注释明说是为了「让快路径尽量小，不被编译器好心内联回去」。它开的是
**索引扫描**：

```c
// src/backend/utils/cache/catcache.c:1566-1573
	do
	{
		scandesc = systable_beginscan(relation,
									  cache->cc_indexoid,
									  IndexScanOK(cache),
									  NULL,
									  nkeys,
									  cur_skey);
```

`IndexScanOK(cache)`（`catcache.c:IndexScanOK`）在 bootstrap 模式下返回 false，
强制走堆扫描——因为此时索引可能还没建好。

慢路径里还有一个容易被忽略的细节：扫描期间可能发生 TOAST 解压，
而 `AcceptInvalidationMessages` **可能在这期间被触发**（注释见 `catcache.c:SearchCatCacheMiss`）。
所以代码要检测「刚读到的行已经过期」，并重扫一遍：

```c
// src/backend/utils/cache/catcache.c:1575-1596
		ct = NULL;
		stale = false;

		while (HeapTupleIsValid(ntp = systable_getnext(scandesc)))
		{
			ct = CatalogCacheCreateEntry(cache, ntp, NULL,
										 hashValue, hashIndex);
			/* upon failure, we must start the scan over */
			if (ct == NULL)
			{
				stale = true;
				break;
			}
			/* immediately set the refcount to 1 */
			ResourceOwnerEnlarge(CurrentResourceOwner);
			ct->refcount++;
			ResourceOwnerRememberCatCacheRef(CurrentResourceOwner, &ct->tuple);
			break;				/* assume only one match */
		}

		systable_endscan(scandesc);
	} while (stale);
```

这就是 `stale` 变量的来处。它是 PG 里「缓存与失效互相踩」的典型补丁点。

### 11 哈希与等值：一批硬编码快路径

`GetCCHashEqFuncs()`（`src/backend/utils/cache/catcache.c:GetCCHashEqFuncs`）根据键列的类型
挑哈希函数与等值函数，并对常见类型做了**硬编码快路径**：`bool`/`char`、
`name`、int2、int4、text、`oid` 与全部 `REG*` 类型、以及 `oidvector`
（`GetCCHashEqFuncs()`-`catcache.c:GetCCHashEqFuncs`）。

举一个例子，`oid` 与所有 `REG*` 类型共用一组函数：哈希用 `int4hashfast`，
快速等值用 `int4eqfast`，精确等值用 `F_OIDEQ`（`int4eqfast()`-`catcache.c:int4eqfast`）。
也就是说，OID 的比较走的是**按 32 位整数比**，而不是走通用的类型分派函数。
这条快路径是 catcache 性能的一大来源：目录查找是 PG 最频繁的操作之一。

（注意别和 `oid_compare`（`src/backend/utils/cache/syscache.c:oid_compare`）搞混——
那是 `syscache.c` 里给 OID 数组做 `qsort` 用的比较器，跟 catcache 的键比较
不是一回事。）

## 6 写路径：目录被改了之后

缓存是「读」出来的，所以「失效」必须挂在「写」上。目录的写有两条入口。

### 12 目录专用的写接口

`src/backend/catalog/indexing.c` 提供了三个便利函数，把「改目录」这件事
和「改普通表」这件事区分开：

- `CatalogTupleInsert()`（`indexing.c:CatalogTupleInsert`）——插一行；
- `CatalogTupleUpdate()`（`indexing.c:CatalogTupleUpdate`）——改一行；
- `CatalogTupleDelete()`（`indexing.c:CatalogTupleDelete`）——删一行。

三者的共同点是：**都要同步维护该目录表的所有索引**。`CatalogTupleInsert`
内部先 `CatalogOpenIndexes()`（`indexing.c:CatalogOpenIndexes`）建索引描述信息，再
`CatalogIndexInsert()`（`indexing.c:CatalogIndexInsert`）逐个插。

### 13 真正的失效点在 heap 层

关键在于：**失效消息不是在 `CatalogTupleInsert` 里发的**，而是在更底层的
heap 操作里发的。`heap_insert()`（`src/backend/access/heap/heapam.c:heap_insert`）
在插入完成后调 `CacheInvalidateHeapTuple()`：

```c
// src/backend/access/heap/heapam.c:2271-2277
	/*
	 * If tuple is cachable, mark it for invalidation from the caches in case
	 * we abort.  Note it is OK to do this after releasing the buffer, because
	 * the heaptup data structure is all in local memory, not in the shared
	 * buffer.
	 */
	CacheInvalidateHeapTuple(relation, heaptup, NULL);
```

`heap_delete()` 在 `heapam.c:heap_delete` 同样调它；
`heap_update()` 在 `heapam.c:heap_update` 调它，**同时带上旧行和新行**。

这个设计的含义是：**任何对系统目录的写——不论是 DDL 命令还是扩展自己插的
目录行——都自动获得失效广播**。扩展作者不需要记得手动发消息。

### 14 失效不是立刻发生，而是推迟到命令边界

`CacheInvalidateHeapTuple()` 走 `CacheInvalidateHeapTupleCommon()`
（`src/backend/utils/cache/inval.c:CacheInvalidateHeapTupleCommon`）。这个函数的前置检查很关键：

```c
// src/backend/utils/cache/inval.c:1453-1466
	/*
	 * We only need to worry about invalidation for tuples that are in system
	 * catalogs; user-relation tuples are never in catcaches and can't affect
	 * the relcache either.
	 */
	if (!IsCatalogRelation(relation))
		return;

	/*
	 * IsCatalogRelation() will return true for TOAST tables of system
	 * catalogs, but we don't care about those, either.
	 */
	if (IsToastRelation(relation))
		return;
```

**只有系统目录的行才需要失效**。用户表的行永远不进 catcache，也影响不到
relcache，于是直接返回——这条判断让普通 DML 的开销保持在零附近。

消息的落地被 `PrepareToInvalidateCacheTuple()`（`src/backend/utils/cache/catcache.c:PrepareToInvalidateCacheTuple`）
接管：它遍历所有 catcache，对**键列取值相同**的每一个，算出哈希值并登记一条
失效消息。

```c
	hashvalue = CatalogCacheComputeTupleHashValue(ccp, ccp->cc_nkeys, tuple);
	dbid = ccp->cc_relisshared ? (Oid) 0 : MyDatabaseId;

	(*function) (ccp->id, hashvalue, dbid, context);
```

（`src/backend/utils/cache/catcache.c:PrepareToInvalidateCacheTuple`）

**登记 ≠ 立即生效**。登记的消息进的是 `CurrentCmdInvalidMsgs`，
真正被处理是在**命令边界**。`CommandCounterIncrement()`
（`src/backend/access/transam/xact.c:CommandCounterIncrement`）末尾调 `AtCCI_LocalCache()`
（`xact.c:AtCCI_LocalCache`），后者调 `CommandEndInvalidationMessages()`
（`src/backend/utils/cache/inval.c:CommandEndInvalidationMessages`）：

```c
// src/backend/utils/cache/inval.c:1409-1426
CommandEndInvalidationMessages(void)
{
	/*
	 * You might think this shouldn't be called outside any transaction, but
	 * bootstrap does it, and also ABORT issued when not in a transaction. So
	 * just quietly return if no state to work on.
	 */
	if (transInvalInfo == NULL)
		return;

	ProcessInvalidationMessages(&transInvalInfo->ii.CurrentCmdInvalidMsgs,
								LocalExecuteInvalidationMessage);

	/* WAL Log per-command invalidation messages for wal_level=logical */
	if (XLogLogicalInfoActive())
		LogLogicalInvalidations();

	AppendInvalidationMessages(&transInvalInfo->PriorCmdInvalidMsgs,
```

为什么推迟到命令边界？因为**在一条命令内部，被删除/更新的旧行仍然可见**
（可见性规则见 `src/backend/access/heap/heapam_visibility.c`）。如果在
`heap_delete()` 里就把缓存条目清掉，同一条命令后面的代码再查一次目录，
就会把刚删的行重新读回来——因为在当前命令的快照里它还是有效的。

`inval.c` 的文件头注释（`src/backend/utils/cache/inval.c`）把这段设计
讲得很清楚，值得完整读一遍。

## 7 失效广播：跨进程怎么传

到这一步为止，改动方的本地缓存已经安排好了。但**别的 backend** 不知道
你改了目录。这就是失效广播要解决的问题。

### 15 消息长什么样

共享失效消息是 `SharedInvalidationMessage` 联合体，
定义在 `src/include/storage/sinval.h:id`。最常用的是 catcache 那一支：

```c
# src/include/storage/sinval.h:61-66
typedef struct
{
	int8		id;				/* cache ID --- must be first */
	Oid			dbId;			/* database ID, or 0 if a shared relation */
	uint32		hashValue;		/* hash value of key for this catcache */
} SharedInvalCatcacheMsg;
```

第一段是消息类型：`id >= 0` 表示「作废某个 catcache 里哈希值为 hashValue 的
条目」，负数是别的类型：

| 常量 | 值 | 含义 | 定义位置 |
| --- | --- | --- | --- |
| `SHAREDINVALCATALOG_ID` | -1 | 作废整张目录表的 catcache 条目 | `sinval.h:SHAREDINVALCATALOG_ID` |
| `SHAREDINVALRELCACHE_ID` | -2 | 作废某个关系（relId=0 表示全部）的 relcache 条目 | `sinval.h:SHAREDINVALRELCACHE_ID` |
| `SHAREDINVALSMGR_ID` | -3 | 关闭某个物理关系的 smgr 缓存 | `sinval.h:SHAREDINVALSMGR_ID` |
| `SHAREDINVALRELMAP_ID` | -4 | 作废关系映射（relmapper） | `sinval.h:SHAREDINVALRELMAP_ID` |
| `SHAREDINVALSNAPSHOT_ID` | -5 | 作废目录快照 | `sinval.h:SHAREDINVALSNAPSHOT_ID` |
| `SHAREDINVALRELSYNC_ID` | -6 | 作废逻辑复制输出插件的缓存 | `sinval.h:SHAREDINVALRELSYNC_ID` |

注意 catcache 消息**只带哈希值，不带 TID**。`CatCacheInvalidate` 的注释
（`src/backend/utils/cache/catcache.c`）解释了原因：VACUUM FULL 会重写
系统目录的物理布局，按 TID 匹配会失效，所以只按哈希值比，接受少量误伤。

### 16 共享队列与它的锁

消息先进**进程本地**的 `InvalidationMsgsGroup`（在 `TopTransactionContext` 里），
提交时再进**共享内存**的 SI 队列。

共享队列在 `src/backend/storage/ipc/sinvaladt.c` 里实现。它是一个**环形缓冲区**
（`MAXNUMMESSAGES` = 4096 条，定义在 `sinvaladt.c:MAXNUMMESSAGES`），由两把轻量锁保护：

- `SInvalWriteLock`（排他）：写消息时持有；
- `SInvalReadLock`（共享）：读消息时持有，用于排除写者与队列清理。

写消息的入口是 `SIInsertDataEntries()`（`sinvaladt.c:SIInsertDataEntries`），它按
`WRITE_QUANTUM`（64 条，`sinvaladt.c:WRITE_QUANTUM`）分批，避免长时间持锁：

```c
// src/backend/storage/ipc/sinvaladt.c:392-409
		LWLockAcquire(SInvalWriteLock, LW_EXCLUSIVE);

		/*
		 * If the buffer is full, we *must* acquire some space.  Clean the
		 * queue and reset anyone who is preventing space from being freed.
		 * Otherwise, clean the queue only when it's exceeded the next
		 * fullness threshold.  We have to loop and recheck the buffer state
		 * after any call of SICleanupQueue.
		 */
		for (;;)
		{
			numMsgs = segP->maxMsgNum - segP->minMsgNum;
			if (numMsgs + nthistime > MAXNUMMESSAGES ||
				numMsgs >= segP->nextThreshold)
				SICleanupQueue(true, nthistime);
			else
				break;
		}
```

**锁的粒度与代价**是这一节最实际的内容：

| 动作 | 锁 | 模式 | 代价 |
| --- | --- | --- | --- |
| 提交时发一批失效消息 | `SInvalWriteLock` | 排他 | 与其它发消息者串行 |
| 取走自己的消息 | `SInvalReadLock` | 共享 | 多个读者可并行 |
| 队列快满时的清理 | 两个都拿 | 排他 | 短暂的全局停顿 |
| 落后太多时的兜底 | 无 | — | 该 backend 全量重置缓存 |

所以 **DDL 并发度高的场景，失效广播会在 `SInvalWriteLock` 上排队**。
一个提交了几百条目录改动的 DDL 事务，可能把别的提交事务堵在写锁上。

### 17 接收端：AcceptInvalidationMessages

接收侧的入口是 `AcceptInvalidationMessages()`，
`src/backend/utils/cache/inval.c:AcceptInvalidationMessages`。它调 `ReceiveSharedInvalidMessages()`
（`src/backend/storage/ipc/sinval.c:ReceiveSharedInvalidMessages`）把属于本进程的消息取走，
逐条交给 `LocalExecuteInvalidationMessage()`（`inval.c:LocalExecuteInvalidationMessage`）：

```c
// src/backend/utils/cache/inval.c:823-848
LocalExecuteInvalidationMessage(SharedInvalidationMessage *msg)
{
	if (msg->id >= 0)
	{
		if (msg->cc.dbId == MyDatabaseId || msg->cc.dbId == InvalidOid)
		{
			InvalidateCatalogSnapshot();

			SysCacheInvalidate(msg->cc.id, msg->cc.hashValue);

			CallSyscacheCallbacks(msg->cc.id, msg->cc.hashValue);
		}
	}
	else if (msg->id == SHAREDINVALCATALOG_ID)
	{
		if (msg->cat.dbId == MyDatabaseId || msg->cat.dbId == InvalidOid)
		{
			InvalidateCatalogSnapshot();

			CatalogCacheFlushCatalog(msg->cat.catId);

			/* CatalogCacheFlushCatalog calls CallSyscacheCallbacks as needed */
		}
	}
	else if (msg->id == SHAREDINVALRELCACHE_ID)
	{
```

这段代码是「消息类型 → 具体动作」的映射表：

- catcache 消息 → `InvalidateCatalogSnapshot()` + `SysCacheInvalidate()` +
  `CallSyscacheCallbacks()`；
- 整表消息 → `InvalidateCatalogSnapshot()` + `CatalogCacheFlushCatalog()`；
- relcache 消息 → `RelationCacheInvalidateEntry()` 或
  `RelationCacheInvalidate()`，再跑一遍 relcache 回调。

**注意每种消息都先 `InvalidateCatalogSnapshot()`**：目录快照和 catcache 是
绑在一起的，catcache 失效了，目录快照也就不能用了。

`AcceptInvalidationMessages` 的注释说它「should be called as the first step
in processing a transaction」（`src/backend/utils/cache/inval.c:AcceptInvalidationMessages`）。
实际调用点散布在各处，常见的几个：

| 调用点 | 位置 | 场景 |
| --- | --- | --- |
| `AtStart_Cache()` | `src/backend/access/transam/xact.c:AtStart_Cache` | 事务开始 |
| `LockRelationOid()` | `src/backend/storage/lmgr/lmgr.c:LockRelationOid` | 拿关系锁之前 |
| `relation_openrv()` | `src/backend/access/common/relation.c:relation_openrv` | 按名字打开关系之前 |
| `SearchSysCacheLocked*` | `src/backend/utils/cache/syscache.c:SearchSysCacheLocked1` | 要拿行锁时 |

所以「别的进程改的目录，你什么时候能看见」这个问题的答案不是「立刻」，
而是「**下一次碰目录的时候**」——可能是下一条语句，也可能是下一个事务。

### 18 完整时序

```mermaid
sequenceDiagram
    participant A as backend A（执行 ALTER TABLE）
    participant H as heap 层
    participant I as inval.c（A 的本地）
    participant S as 共享 SI 队列
    participant B as backend B

    A->>H: heap_update(pg_class)
    H->>I: CacheInvalidateHeapTuple(rel, oldtup, newtup)
    I->>I: PrepareToInvalidateCacheTuple<br/>算哈希值，登记消息
    Note over I: 消息进 CurrentCmdInvalidMsgs，尚未广播
    A->>I: CommandCounterIncrement()
    I->>I: CommandEndInvalidationMessages()<br/>本地处理，清自己的缓存
    A->>I: COMMIT
    I->>S: SendSharedInvalidMessages()（提交时发）
    Note over S: 环形缓冲区，SInvalWriteLock 保护
    B->>B: AcceptInvalidationMessages()（下条语句前）
    B->>S: SIGetDataEntries()（SInvalReadLock）
    S-->>B: 失效消息
    B->>B: LocalExecuteInvalidationMessage()<br/>作废 catcache / relcache 条目
```

这张图里有三个「延迟」，每一个都是刻意设计的：

1. **命令边界的延迟**（heap 层 → `CommandCounterIncrement`）：保证同一条命令
   内目录可见性自洽。
2. **提交的延迟**（本地处理 → 提交时广播）：保证别的 backend 看到新目录时，
   新行已经提交可见。`inval.c` 头注释里那句「we have to record the transaction
   commit before sending SI messages」讲的就是这个顺序要求。
3. **接收端的延迟**（消息进队列 → 对方取走）：对方在自己的语句边界取走。

## 8 失效的粒度与代价

失效的粒度决定了 DDL 的影响半径。三种粒度，从细到粗：

| 粒度 | 触发 | 影响范围 | 代价 |
| --- | --- | --- | --- |
| 单行（哈希值） | 目录行增删改 | 该 catcache 里哈希值相同的那几条 | 一次哈希桶遍历 |
| 整表 | `CacheInvalidateCatalog()` | 该目录表的所有 catcache 条目 | 该表全部缓存作废 |
| 全局 | `InvalidateSystemCaches()` | 全部 catcache + 全部 relcache + smgr | 全部缓存作废并重建 |

### 19 行级失效：按哈希值，不按行

`CatCacheInvalidate()`（`src/backend/utils/cache/catcache.c:CatCacheInvalidate`）：

```c
// src/backend/utils/cache/catcache.c:648-665

	/*
	 * Invalidate *all* CatCLists in this cache; it's too hard to tell which
	 * searches might still be correct, so just zap 'em all.
	 */
	for (int i = 0; i < cache->cc_nlbuckets; i++)
	{
		dlist_head *bucket = &cache->cc_lbucket[i];

		dlist_foreach_modify(iter, bucket)
		{
			CatCList   *cl = dlist_container(CatCList, cache_elem, iter.cur);

			if (cl->refcount > 0)
				cl->dead = true;
			else
				CatCacheRemoveCList(cache, cl);
		}
	}

```

两个细节：

1. **同一个 cache 里所有 CatCList 全部作废**（`catcache.c:CatCacheInvalidate`）。
   注释说得很直白：「it's too hard to tell which searches might still be
   correct, so just zap 'em all」。所以**任何一次目录行改动，都会让这个
   catcache 的所有「半键列表查询」结果作废**。
2. **被引用的条目只打 dead 标记，不立刻删**。
   要等 `refcount` 归零才真正移除——因为可能还有代码正拿着这个元组。

行级失效的**误伤**是设计的一部分：哈希值只有 32 位，两个不同的键撞上同一个
哈希值，就会连带作废一个无辜的条目。PG 接受这个代价，换来消息体积只有
16 字节（`src/include/storage/sinval.h:id` 的注释「field layout chosen to pack into 16 bytes」）。

### 20 整表失效：VACUUM FULL 与 CLUSTER

`CacheInvalidateCatalog()`（`src/backend/utils/cache/inval.c:CacheInvalidateCatalog`）把整张目录表
的缓存全部作废。它的注释说明了用途：VACUUM FULL / CLUSTER 会**重排**系统目录
的物理布局，某些 catcache 用途依赖元组的 TID 正确，所以必须整体清掉。

调用点在 `src/backend/commands/cluster.c:finish_heap_swap` —— `CLUSTER` 与 `VACUUM FULL`
对系统目录走的都是这条重写路径。

### 21 全局失效：SI 队列溢出

如果某个 backend 长时间不取消息（比如卡在一个长事务里），SI 环形缓冲区会被
填满。缓冲区是有限的（`MAXNUMMESSAGES`，见 `sinvaladt.c` 的配置注释段），
塞不下的时候，落后太多的 backend 会被标记为 **reset** 状态。

reset 意味着「我漏掉了消息，我不知道该作废什么」，于是只能全清：
`InvalidateSystemCaches()`（`src/backend/utils/cache/inval.c:InvalidateSystemCaches`）。

```c
// src/backend/utils/cache/inval.c:904-919
/*
 *		InvalidateSystemCaches
 *
 *		This blows away all tuples in the system catalog caches and
 *		all the cached relation descriptors and smgr cache entries.
 *		Relation descriptors that have positive refcounts are then rebuilt.
 *
 *		We call this when we see a shared-inval-queue overflow signal,
 *		since that tells us we've lost some shared-inval messages and hence
 *		don't know what needs to be invalidated.
 */
void
InvalidateSystemCaches(void)
{
	InvalidateSystemCachesExtended(false);
}
```

`RelationCacheInvalidate()`（`relcache.c:RelationCacheInvalidate`）分两趟走：
第一趟删掉引用计数为零的条目，第二趟重建引用计数大于零的条目。
源码注释解释了为什么要分两趟：哈希遍历期间如果再来一次溢出，
递归进来的调用会把外层正要访问的条目清掉，直接崩。

**这是 DDL 高并发场景里最容易被低估的代价**：一次队列溢出，
一个 backend 的全部目录缓存作废，接下来它做的每一件涉及目录的事
（打开表、查类型、规划查询）都要重新读目录。

## 9 relcache 的失效更重

relcache 的失效比 syscache 重，因为它作废的是**一个关系描述符**——
里面包含 `TupleDesc`、AM 初始化状态、索引列表、约束、规则、策略，
重建成本远高于重建一行元组。

### 22 三个入口

`src/backend/utils/cache/inval.c` 提供了三个粒度的 relcache 失效：

| 函数 | 位置 | 标识方式 |
| --- | --- | --- |
| `CacheInvalidateRelcache()` | `inval.c:CacheInvalidateRelcache` | 传 `Relation`（最省） |
| `CacheInvalidateRelcacheByTuple()` | `inval.c:CacheInvalidateRelcacheByTuple` | 传 `pg_class` 元组 |
| `CacheInvalidateRelcacheByRelid()` | `inval.c:CacheInvalidateRelcacheByRelid` | 只传 OID（最费） |
| `CacheInvalidateRelcacheAll()` | `inval.c:CacheInvalidateRelcacheAll` | 全部关系 |

最费的那个在 `inval.c:CacheInvalidateRelcacheByRelid`：

```c
// src/backend/utils/cache/inval.c:1691-1702
CacheInvalidateRelcacheByRelid(Oid relid)
{
	HeapTuple	tup;

	tup = SearchSysCache1(RELOID, ObjectIdGetDatum(relid));
	if (!HeapTupleIsValid(tup))
		elog(ERROR, "cache lookup failed for relation %u", relid);
	CacheInvalidateRelcacheByTuple(tup);
	ReleaseSysCache(tup);
}

/*
```

它得**先查一次 syscache** 拿到 `pg_class` 行，才能从行里读出
`relisshared` 与 `oid`，再决定消息的 `dbId`。所以它的注释说这是
「the least efficient of the three options」。调用点见
`src/backend/commands/indexcmds.c:DefineIndex`（`CREATE INDEX CONCURRENTLY` 收尾）
与 `src/backend/commands/tablecmds.c:ATExecAttachPartition`。

### 23 收到失效之后做什么

接收端走 `RelationCacheInvalidateEntry()`（`relcache.c:RelationCacheInvalidateEntry`）→
`RelationFlushRelation()`（`relcache.c:RelationFlushRelation`）。后者根据**引用计数**
决定是重建还是直接扔掉：

```c
// src/backend/utils/cache/relcache.c:2883-2943
RelationFlushRelation(Relation relation)
{
	if (relation->rd_createSubid != InvalidSubTransactionId ||
		relation->rd_firstRelfilelocatorSubid != InvalidSubTransactionId)
	{
		/*
		 * New relcache entries are always rebuilt, not flushed; else we'd
		 * forget the "new" status of the relation.  Ditto for the
		 * new-relfilenumber status.
		 */
		if (IsTransactionState() && relation->rd_droppedSubid == InvalidSubTransactionId)
		{
			/*
			 * The rel could have zero refcnt here, so temporarily increment
			 * the refcnt to ensure it's safe to rebuild it.  We can assume
			 * that the current transaction has some lock on the rel already.
			 */
			RelationIncrementReferenceCount(relation);
			RelationRebuildRelation(relation);
			RelationDecrementReferenceCount(relation);
		}
		else
			RelationInvalidateRelation(relation);
	}
	else
	{
		/*
		 * Pre-existing rels can be dropped from the relcache if not open.
		 *
		 * If the entry is in use, rebuild it if possible.  If we're not
		 * inside a valid transaction, we can't do any catalog access so it's
		 * not possible to rebuild yet.  Just mark it as invalid in that case,
		 * so that the rebuild will occur when the entry is next opened.
		 *
		 * Note: it's possible that we come here during subtransaction abort,
		 * and the reason for wanting to rebuild is that the rel is open in
		 * the outer transaction.  In that case it might seem unsafe to not
		 * rebuild immediately, since whatever code has the rel already open
		 * will keep on using the relcache entry as-is.  However, in such a
		 * case the outer transaction should be holding a lock that's
		 * sufficient to prevent any significant change in the rel's schema,
		 * so the existing entry contents should be good enough for its
		 * purposes; at worst we might be behind on statistics updates or the
		 * like.  (See also CheckTableNotInUse() and its callers.)
		 */
		if (RelationHasReferenceCountZero(relation))
			RelationClearRelation(relation);
		else if (!IsTransactionState())
			RelationInvalidateRelation(relation);
		else if (relation->rd_isnailed && relation->rd_refcnt == 1)
		{
			/*
			 * A nailed relation with refcnt == 1 is unused.  We cannot clear
			 * it, but there's also no need no need to rebuild it immediately.
			 */
			RelationInvalidateRelation(relation);
		}
		else
			RelationRebuildRelation(relation);
	}
}
```

- 引用计数为零 → `RelationClearRelation()`（`relcache.c:RelationClearRelation`），
  物理删除条目、释放内存；
- 引用计数大于零 → `RelationRebuildRelation()`（`relcache.c:RelationRebuildRelation`），
  **原地**重建，保持指针有效；
- nailed 条目且 `rd_refcnt == 1`（只剩自己这一份引用）→
  `RelationInvalidateRelation()`（`relcache.c:RelationInvalidateRelation`），只打「脏」标记不立刻重建；
- 不在事务状态里（无法访问目录）→ 同样只打标记，等下次用到时再重建。

「原地重建」是这里最漂亮的一处设计：`RelationData` 结构体本身不动，
只把里面的 `rd_rel`、`rd_att` 等字段换掉。所以正在跑的执行器节点手里的
`Relation *` 指针依然有效。

### 24 高层缓存的回调

relcache 与 syscache 之上还有若干「派生缓存」：类型缓存 `typcache.c`、
计划缓存 `plancache.c`、relfilenumber 映射 `relfilenumbermap.c`。
它们通过 `CacheRegisterRelcacheCallback()`（`src/backend/utils/cache/inval.c:CacheRegisterRelcacheCallback`）
和 `CacheRegisterSyscacheCallback()`（`inval.c:CacheRegisterSyscacheCallback`）注册回调，
在 relcache / syscache 失效时被一并通知。

回调的注册位置举例：`src/backend/utils/cache/typcache.c:lookup_type_cache`、
`src/backend/utils/cache/plancache.c:InitPlanCache`、
`src/backend/utils/cache/relfilenumbermap.c:InitializeRelfilenumberMap`。

## 10 目录快照：事务内的一份目录视图

前面提过一句：**catcache 失效时会连带作废目录快照**。这一节把这条线补完。

### 25 目录快照是什么

一条查询在开始时抓一份目录快照，整个事务内看的是同一份目录视图。
入口是 `GetCatalogSnapshot()`，`src/backend/utils/time/snapmgr.c:GetCatalogSnapshot`：

```c
// src/backend/utils/time/snapmgr.c:384-400
GetCatalogSnapshot(Oid relid)
{
	/*
	 * Return historic snapshot while we're doing logical decoding, so we can
	 * see the appropriate state of the catalog.
	 *
	 * This is the primary reason for needing to reset the system caches after
	 * finishing decoding.
	 */
	if (HistoricSnapshotActive())
		return HistoricSnapshot;

	return GetNonHistoricCatalogSnapshot(relid);
}

/*
 * GetNonHistoricCatalogSnapshot
```

它返回的是 `CatalogSnapshot`——一个**静态的、进程级的**快照，
存放在 `snapmgr.c` 的静态变量里，由 `RegisteredSnapshots` 配对堆管理。
它的生命周期覆盖整个事务，直到被 `InvalidateCatalogSnapshot()` 作废。

### 26 与 MVCC 快照的关系：两套东西

|  | MVCC 数据快照 | 目录快照 |
| --- | --- | --- |
| 决定什么 | 用户表的**行**对我可见吗 | **目录结构**对我可见吗 |
| 取法 | `GetTransactionSnapshot()` | `GetCatalogSnapshot()` |
| 入口 | `snapmgr.c:GetTransactionSnapshot` | `snapmgr.c:GetCatalogSnapshot` |
| 压栈方式 | `PushActiveSnapshot()` | 不压栈，独立变量 |
| 作废时机 | 事务结束 | 收到任何目录失效消息 |
| 作用范围 | 所有普通表扫描 | 扫系统目录的快照 |

两者**互不替代**。`GetTransactionSnapshot()` 的注释（`snapmgr.c:GetTransactionSnapshot`）说：
「Don't allow catalog snapshot to be older than xact snapshot」——
目录快照不得比事务快照旧。这是一条硬约束。

反过来则不成立：事务快照可以比目录快照旧。

### 27 目录快照与 ActiveSnapshot 的关系

`PushActiveSnapshot()`（`snapmgr.c:PushActiveSnapshot`）把一个快照压成「当前活跃快照」，
影响的是**普通表扫描**。目录快照不参与这个栈——它是独立的静态变量。

但两者在**同一处**会合：扫目录表的 API。
`table_beginscan_catalog()`（`src/backend/access/table/tableam.c:table_beginscan_catalog`）
内部是：

```c
	Snapshot	snapshot = RegisterSnapshot(GetCatalogSnapshot(relid));
```

（`src/backend/access/table/tableam.c:table_beginscan_catalog`）

也就是说，**凡是「以目录表身份」扫目录的代码，拿到的都是目录快照，
不是事务快照**。这是「系统目录一般用最新可见的快照扫描」这句老话的具体落点。

### 28 哪些表没有 catcache：快照失效消息

有一批目录表**没有** syscache（比如 `pg_depend`、`pg_db_role_setting`）。
对它们，catcache 失效消息发不出来，于是改发**快照失效消息**
（`SHAREDINVALSNAPSHOT_ID`）。

名单在 `RelationInvalidatesSnapshotsOnly()`，`src/backend/utils/cache/syscache.c:RelationInvalidatesSnapshotsOnly`：

```c
// src/backend/utils/cache/syscache.c:721-739
bool
RelationInvalidatesSnapshotsOnly(Oid relid)
{
	switch (relid)
	{
		case DbRoleSettingRelationId:
		case DependRelationId:
		case SharedDependRelationId:
		case DescriptionRelationId:
		case SharedDescriptionRelationId:
		case SecLabelRelationId:
		case SharedSecLabelRelationId:
			return true;
		default:
			break;
	}

	return false;
}
```

一共七张表。`GetNonHistoricCatalogSnapshot()`（`snapmgr.c:GetNonHistoricCatalogSnapshot`）据此决定：
如果这次要扫的表既没有 syscache、也不在快照失效名单里，
那就**每次都重建目录快照**：

```c
	if (CatalogSnapshot &&
		!RelationInvalidatesSnapshotsOnly(relid) &&
		!RelationHasSysCache(relid))
		InvalidateCatalogSnapshot();
```

（`src/backend/utils/time/snapmgr.c:GetNonHistoricCatalogSnapshot`）

这个三元判断把目录表分成了三类：

| 类别 | 处理 |
| --- | --- |
| 有 syscache | 靠 catcache 失效消息顺带作废快照 |
| 在快照失效名单里 | 靠快照失效消息作废 |
| 两者都不是 | 每次访问都重建快照（最贵） |

### 29 目录快照与全局 xmin

目录快照被直接塞进 `RegisteredSnapshots` 配对堆
（`snapmgr.c:GetNonHistoricCatalogSnapshot` 的 `pairingheap_add`）。源码注释说明了原因：
「Make sure the catalog snapshot will be accounted for in decisions about
advancing PGPROC->xmin」。

这条路径是：`SnapshotResetXmin()`（`snapmgr.c:SnapshotResetXmin`）从 `RegisteredSnapshots`
里取最老的那份快照，把它的 xmin 作为本 backend 的 `MyProc->xmin`。
**本 backend 的 xmin 会被算进全局 xmin 地平线**，所以一个长事务持有目录快照，
会间接拖住 `global_xmin`，进而拖住 vacuum 的回收进度。

空闲时丢弃目录快照的函数是 `InvalidateCatalogSnapshotConditionally()`
（`snapmgr.c:InvalidateCatalogSnapshotConditionally`），在 PG 主循环等客户端输入前被调用
（`src/backend/tcop/postgres.c:PostgresMain`）。它的注释说明了动机：
「we don't want to continue holding the catalog snapshot if it might mean that
the global xmin horizon can't advance」。

## 11 目录行的删除与 VACUUM

这一节回答一个具体问题：**删掉一行目录记录，磁盘上的东西什么时候真的没了？**

### 30 目录删除：物理清理延后

`CatalogTupleDelete()`（`src/backend/catalog/indexing.c:CatalogTupleDelete`）：

```c
// src/backend/catalog/indexing.c:349-368
/*
 * CatalogTupleDelete - do heap and indexing work for deleting a catalog tuple
 *
 * Delete the tuple identified by "tid" in the specified catalog.
 *
 * With Postgres heaps, there is no index work to do at deletion time;
 * cleanup will be done later by VACUUM.  However, callers of this function
 * shouldn't have to know that; we'd like a uniform abstraction for all
 * catalog tuple changes.  Hence, provide this currently-trivial wrapper.
 *
 * The abstraction is a bit leaky in that we don't provide an optimized
 * CatalogTupleDeleteWithInfo version, because there is currently nothing to
 * optimize.  If we ever need that, rather than touching a lot of call sites,
 * it might be better to do something about caching CatalogIndexState.
 */
void
CatalogTupleDelete(Relation heapRel, ItemPointer tid)
{
	simple_heap_delete(heapRel, tid);
}
```

注释说得很清楚：「With Postgres heaps, there is no index work to do at deletion
time; cleanup will be done later by VACUUM.」

所以删一行 `pg_class` 的实际效果是：

1. 堆元组被标记删除；
2. **索引条目不立刻清理**，留给 VACUUM；
3. 失效消息在提交时广播，别的 backend 作废缓存。

### 31 关于「等所有 backend 都失效过才真删」

一个流传很广的说法是：PG 在删目录行之前，要等所有 backend 都失效过自己的
缓存副本，才能真删。**在 REL_18_7 里，这个机制不存在。**

我核对了 `src/backend/commands/vacuum.c` 全文：`CatalogCleanupConcurrently`
这个函数没有；`InsufficientCacheInfo` 这个标志在整个源码树里也搜不到
（只在 `src/backend/optimizer/plan/planner.c:can_partial_agg` 有一句无关的英文注释
"Insufficient support for partial mode"）。

PG18 的现状是这样一套机制：

- 目录行在**本事务内**被标记删除（`simple_heap_delete`），但按 MVCC 规则，
  别的 backend 在本事务提交前看到的仍是旧行；
- **失效广播**在提交时发出，别的 backend 这才作废自己的缓存副本；
- **物理空间回收**由 VACUUM 负责（堆元组的 prune + 索引条目的清理）；
- 如果失效消息在队列里丢了（溢出），接收方走 `InvalidateSystemCaches()`
  全量重置来兜底。

也就是说，PG **没有「等所有 backend 确认失效」的同步点**。它靠的是
「失效消息总会送达 + 极端情况下全量重置」这套组合，而不是等待。

这个差别有实际后果：**一个 backend 只要还没取走失效消息，它手里的旧目录行
就还在缓存里**。PG 用锁把窗口关小——DDL 拿的是 `AccessExclusiveLock`，
持有期间不会有其它 backend 在读这张表，所以缓存里的旧行不会被读到。

### 32 物理文件删除也推迟到提交

删表时，**物理文件的删除**同样推迟到事务提交之后。
`smgrDoPendingDeletes()`（`src/backend/catalog/storage.c:smgrDoPendingDeletes`）在事务收尾时
统一执行。所以 `DROP TABLE` 之后、事务提交之前，文件还在磁盘上。

### 33 pg_class 膨胀

目录表是普通表，也就承受普通表的所有问题。**分区表是 pg_class 膨胀的
头号来源**：每个分区一行 `pg_class`、一行 `pg_attribute`（每个列一行）、
一行 `pg_index`（每个索引一行）。

一张 1000 分区的表，`pg_attribute` 会有 1000 × 列数 行。分区数量涨到几千，
`pg_attribute` 就会变成全库最大的表之一，而**每一次 DDL 都要扫它**。

## 12 坑点

### 34 DDL 期间的目录锁等待

`ALTER TABLE` 要拿目标表的 `AccessExclusiveLock`，同时要改 `pg_class` /
`pg_attribute` / `pg_index`——**改目录表本身也要拿目录表的锁**。
两个并发 DDL 因此会在目录上互撞。

更隐蔽的一种：长事务持有旧版本的行锁，DDL 去删那一行时会等在那里。
`heap_delete()` 在 `src/backend/access/heap/heapam.c:heap_delete` 用
`heap_acquire_tuplock()`（`heapam.c:heap_acquire_tuplock`）申请 `LockTupleExclusive`，
再 `MultiXactIdWait()` 等旧持有者的事务结束。表现是「DDL 卡住不返回」，
`pg_stat_activity` 里通常只看到 `wait_event_type = 'Lock'`，看不出在等谁。

（另一条容易搞混的路径是 `heap_lock_tuple()`（`heapam.c:heap_lock_tuple`）——
那是 `SELECT ... FOR UPDATE` 走 `table_tuple_lock()` 时的行锁，
和目录删除不是同一件事。）

### 35 大量分区表下的 CacheInvalidateRelcacheAll

`CacheInvalidateRelcacheAll()`（`inval.c:CacheInvalidateRelcacheAll`）会作废**所有**关系的
relcache 条目。调用点包括 `src/backend/commands/publicationcmds.c:InvalidatePublicationRels`
（`InvalidatePublicationRels()`，即 `ALTER PUBLICATION ... ADD/DROP TABLE`
的路径）、`publicationcmds.c:CreatePublication`（`CREATE PUBLICATION ... FOR ALL TABLES`）
与 `publicationcmds.c:RemovePublicationById`（`RemovePublicationById()`）。

一旦触发，所有 backend 的所有关系描述符都要重建。分区表越多，
每个 backend 手上的关系描述符越多，重建成本越大。

### 36 SI 队列溢出 → 全量重置

见 8.3。这是「DDL 高并发 + 有长事务」时最典型的雪崩点：
一个卡住的长事务让 SI 队列塞满，溢出后一堆 backend 同时全量重置缓存，
磁盘 IO 瞬间抬高。

### 37 负缓存与并发 CREATE 的竞态

负缓存不是问题，**负缓存 + 事务隔离**才是。backend A 查一个不存在的表，
记下负缓存；backend B 同时 `CREATE TABLE` 并提交；A 在**下一次取失效消息之前**
再查一次——如果 A 的事务还没到命令边界，它拿到的仍是 NULL。

这不是 bug，是 MVCC 的正常行为：A 的事务看不到 B 未提交的改动。
但如果你在**同一个事务里**先查后建，负缓存会在 `CommandCounterIncrement`
时被本地失效消息清掉（`inval.c:LocalExecuteInvalidationMessage` 的 `LocalExecuteInvalidationMessage`），
所以同事务内是能查到的。

### 38 别自己发失效消息

扩展如果绕过 `CatalogTupleInsert` 直接改目录表的堆，会**丢掉失效广播**——
因为失效消息挂在 heap 层（`heapam.c:heap_insert`），不在 `indexing.c` 里。
正确做法是用 `CatalogTupleInsert` / `CatalogTupleUpdate` / `CatalogTupleDelete`。

### 39 误伤：哈希碰撞导致的额外失效

行级失效只带 32 位哈希值。目录表行数多、缓存大的时候，碰撞带来的额外
失效会持续存在。它不影响正确性，只影响命中率。

## 13 怎么验证

| 手段 | 命令 / 断点 | 能看到什么 | 代价 |
| --- | --- | --- | --- |
| 看目录走索引 | `EXPLAIN SELECT * FROM pg_class WHERE oid = 1;` | `Index Scan using pg_class_oid_index` | 不执行 |
| 看目录表大小 | `SELECT relname, reltuples FROM pg_class WHERE relname LIKE 'pg_%';` | 目录表的膨胀 | 轻 |
| 看 catcache 命中 | 断点 `SearchCatCacheInternal` | 快路径 / 慢路径分流 | 需 gdb |
| 看失效广播 | 断点 `LocalExecuteInvalidationMessage` | 消息类型与哈希值 | 需 gdb |
| 看队列溢出 | 断点 `InvalidateSystemCaches` | 全量重置发生了 | 需 gdb |
| 看 DDL 锁等待 | `log_lock_waits = on` + `lock_timeout = '2s'` | 谁在等哪个锁 | 需开日志 |
| 强制全量清缓存 | `debug_discard_caches = 1` | 每次访问都重建缓存 | 需要 assert 构建（`pg_config_manual.h:DISCARD_CACHES_ENABLED`） |
| 看快照使用 | 断点 `GetCatalogSnapshot` | 目录快照的取用频率 | 需 gdb |

几个具体的验证动作：

**验证「查目录走索引」：**

```sql
EXPLAIN (COSTS OFF)
SELECT * FROM pg_class WHERE oid = 1;
```

期望看到 `Index Scan using pg_class_oid_index on pg_class`。
再对比 `SELECT * FROM pg_class` 的 `Seq Scan`——同一张表，两种路径。

**验证失效广播的跨进程性：**开两个 psql，A 执行
`ALTER TABLE t ADD COLUMN c int;`，B 立刻 `SELECT c FROM t LIMIT 0;`——
B 不需要重连，但需要 B 的下一条语句走到 `AcceptInvalidationMessages`。
在 B 侧下断点 `LocalExecuteInvalidationMessage` 就能看到那条 relcache 消息。

**验证全量重置：**在 `debug_discard_caches = 1` 的构建上跑回归测试，
所有「读了缓存又改了缓存」的隐患都会浮出来。代价是慢一到两个数量级——
`src/backend/utils/cache/inval.c:AcceptInvalidationMessages` 的注释说回归测试会「take about 100 times
longer than normal」。

这个 GUC 本身是有条件编译的：`src/include/pg_config_manual.h:DISCARD_CACHES_ENABLED` 规定
`USE_ASSERT_CHECKING` 构建默认打开 `DISCARD_CACHES_ENABLED`，
`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt` 的 GUC 表项也在同一个宏后面。

**验证 pg_class 膨胀：**分区表多的库上跑

```sql
SELECT relname, pg_size_pretty(pg_total_relation_size(oid))
FROM pg_class
WHERE relname IN ('pg_class', 'pg_attribute', 'pg_index')
ORDER BY pg_total_relation_size(oid) DESC;
```

## 14 坑点速查表

| 现象 | 根因 | 定位点 | 处理方向 |
| --- | --- | --- | --- |
| DDL 卡住不返回 | 目标表锁冲突，或目录行锁等待 | `pg_locks` + `log_lock_waits` | 查长事务；`lock_timeout` 设防线 |
| DDL 后 IO 飙升 | SI 队列溢出触发全量重置 | `InvalidateSystemCaches` 断点 | 消除长事务；错开 DDL |
| 目录表越来越大 | 分区表导致 pg_class / pg_attribute 膨胀 | `pg_total_relation_size` | 减少分区数；分区改造 |
| 一个 backend 内存暴涨 | 大量关系描述符重建 | `rd_refcnt` 与缓存条目数 | 查 DDL 频率 |
| 同事务里 CREATE 后查不到 | 负缓存 + 命令边界 | `catcache.c:SearchCatCacheMiss` 负条目创建 | 同事务内先 CCI；或用 `CommandCounterIncrement` |
| 扩展改了目录别人看不到 | 绕过 `CatalogTupleInsert` 直接改堆 | `heapam.c:heap_insert` 失效挂载点 | 改用目录写接口 |
| ALTER PUBLICATION 后全库抖动 | `CacheInvalidateRelcacheAll` | `inval.c:CacheInvalidateRelcacheAll` | 错开批量改发布 |
| 重启后 relcache 内容变了 | relcache init file 被作废重建 | `relcache.c:load_relcache_init_file` / `inval.c:RegisterRelcacheInvalidation` | 属正常行为 |

## 15 常见误区

**误区一：「系统目录是特殊的存储」。**
不是。`pg_class` 就在 `base/` 目录下，有堆文件有索引，可以用普通 SQL 查。
「特殊」的只是**读它的路径**。

**误区二：「syscache 是 relcache 的一部分」。**
两层缓存，键不同、生命周期不同、失效粒度不同。relcache 的键是 OID，
syscache 的键是复合键。relcache 条目有引用计数、可以「钉住」；
syscache 条目在 `CacheMemoryContext` 里分配（`catcache.c:InitCatCache`），
靠引用计数释放。

**误区三：「缓存命中就意味着读到最新目录」。**
不意味着。缓存命中只说明「本 backend 还没收到对应的失效消息」。
事务级可见性由 MVCC 决定，跨进程可见性由失效消息决定。

**误区四：「负缓存有过期时间」。**
没有。它由目录改动触发的失效消息清除，或者由全量重置清除。

**误区五：「目录快照就是 MVCC 快照」。**
两套。前者管目录结构可见性，后者管数据行可见性。
`table_beginscan_catalog` 用的是目录快照，普通表扫描用的是事务快照。

**误区六：「`pg_class` 里什么都有」。**
变长字段（`relacl`、`reloptions`、`relpartbound`）不在 `FormData_pg_class`
的定长部分里，`relcache.c` 的 `rd_rel` 只有定长部分——源码里专门注明了
「NOTE: These fields are not present in a relcache entry's rd_rel field」
（`src/include/catalog/pg_class.h:CATALOG`）。

## 16 反模式

- **在扩展里绕过目录写接口直接改堆**。省下几行代码，换来别人看不到你的改动。
- **在热路径上反复 `SearchSysCache` 而不 `ReleaseSysCache`**。
  条目引用计数不归零，会一直占着内存。`syscache.c` 的注释专门警告过这点。
- **把目录表当普通业务表用 `SELECT *` 扫**。走 syscache 或索引，
  不要裸扫——裸扫每次都要重建目录快照（`snapmgr.c:GetNonHistoricCatalogSnapshot` 的三元判断）。
- **在事务里攒一大堆 DDL**。每条 DDL 都会往 SI 队列塞消息，
  提交时一次性广播，容易把队列塞满。
- **用 `debug_discard_caches = 1` 做性能测试**。它慢一到两个数量级，
  测出来的数没有参考价值。

## 17 源码引用索引

| 主题 | 文件:行 | 说明 |
| --- | --- | --- |
| 目录表定义 | `src/include/catalog/pg_class.h:CATALOG` | `FormData_pg_class` |
| 目录表索引 | `src/include/catalog/pg_class.h:DECLARE_UNIQUE_INDEX_PKEY` | `pg_class_oid_index` 等 |
| 缓存绑定点 | `src/include/catalog/pg_class.h:MAKE_SYSCACHE` | `MAKE_SYSCACHE(RELOID, ...)` |
| relcache 初始化 | `src/backend/utils/cache/relcache.c:RelationCacheInitialize` | `RelationCacheInitialize()` |
| 描述符入口 | `src/backend/utils/cache/relcache.c:RelationIdGetRelation` | `RelationIdGetRelation()` |
| 描述符构建 | `src/backend/utils/cache/relcache.c:RelationBuildDesc` | `RelationBuildDesc()` |
| TupleDesc 构建 | `src/backend/utils/cache/relcache.c:RelationBuildTupleDesc` | `RelationBuildTupleDesc()` |
| nailed 条目 | `src/backend/utils/cache/relcache.c:formrdesc` | `formrdesc()` |
| relcache init 文件 | `src/backend/utils/cache/relcache.c:load_relcache_init_file` | `load_relcache_init_file()` |
| 索引列表 | `src/backend/utils/cache/relcache.c:RelationGetIndexList` | `RelationGetIndexList()` |
| relcache 失效入口 | `src/backend/utils/cache/relcache.c:RelationCacheInvalidateEntry` | `RelationCacheInvalidateEntry()` |
| relcache 作废 | `src/backend/utils/cache/relcache.c:RelationFlushRelation` | `RelationFlushRelation()` |
| relcache 重建 | `src/backend/utils/cache/relcache.c:RelationRebuildRelation` | `RelationRebuildRelation()` |
| relcache 删除 | `src/backend/utils/cache/relcache.c:RelationClearRelation` | `RelationClearRelation()` |
| syscache 初始化 | `src/backend/utils/cache/syscache.c:InitCatalogCache` | `InitCatalogCache()` |
| syscache 查找 | `src/backend/utils/cache/syscache.c:SearchSysCache` | `SearchSysCache()` |
| 按属性号查 | `src/backend/utils/cache/syscache.c:SearchSysCacheAttNum` | `SearchSysCacheAttNum()` |
| 快照失效名单 | `src/backend/utils/cache/syscache.c:RelationInvalidatesSnapshotsOnly` | `RelationInvalidatesSnapshotsOnly()` |
| 有无 syscache | `src/backend/utils/cache/syscache.c:RelationHasSysCache` | `RelationHasSysCache()` |
| CatCache 结构 | `src/include/utils/catcache.h:catcache` | 哈希桶与键定义 |
| CatCTup 结构 | `src/include/utils/catcache.h:catctup` | 正负缓存条目 |
| CatCList 结构 | `src/include/utils/catcache.h:catclist` | 半键查询结果集 |
| catcache 初始化 | `src/backend/utils/cache/catcache.c:InitCatCache` | `InitCatCache()` |
| catcache 快路径 | `src/backend/utils/cache/catcache.c:SearchCatCacheInternal` | `SearchCatCacheInternal()` |
| catcache 慢路径 | `src/backend/utils/cache/catcache.c:SearchCatCacheMiss` | `SearchCatCacheMiss()` |
| 负缓存创建 | `src/backend/utils/cache/catcache.c:CatalogCacheCreateEntry` | `CatalogCacheCreateEntry()` |
| catcache 失效 | `src/backend/utils/cache/catcache.c:CatCacheInvalidate` | `CatCacheInvalidate()` |
| 失效登记 | `src/backend/utils/cache/catcache.c:PrepareToInvalidateCacheTuple` | `PrepareToInvalidateCacheTuple()` |
| 哈希函数选择 | `src/backend/utils/cache/catcache.c:GetCCHashEqFuncs` | `GetCCHashEqFuncs()` |
| 失效头注释 | `src/backend/utils/cache/inval.c` | 三阶段失效的设计说明 |
| 失效登记 | `src/backend/utils/cache/inval.c:RegisterCatcacheInvalidation` | `RegisterCatcacheInvalidation()` |
| relcache 失效登记 | `src/backend/utils/cache/inval.c:RegisterRelcacheInvalidation` | `RegisterRelcacheInvalidation()` |
| 命令边界处理 | `src/backend/utils/cache/inval.c:CommandEndInvalidationMessages` | `CommandEndInvalidationMessages()` |
| 堆元组失效 | `src/backend/utils/cache/inval.c:CacheInvalidateHeapTupleCommon` | `CacheInvalidateHeapTupleCommon()` |
| 全量清缓存 | `src/backend/utils/cache/inval.c:InvalidateSystemCaches` | `InvalidateSystemCaches()` |
| 接收消息 | `src/backend/utils/cache/inval.c:AcceptInvalidationMessages` | `AcceptInvalidationMessages()` |
| 消息执行 | `src/backend/utils/cache/inval.c:LocalExecuteInvalidationMessage` | `LocalExecuteInvalidationMessage()` |
| 整表失效 | `src/backend/utils/cache/inval.c:CacheInvalidateCatalog` | `CacheInvalidateCatalog()` |
| relcache 全失效 | `src/backend/utils/cache/inval.c:CacheInvalidateRelcacheAll` | `CacheInvalidateRelcacheAll()` |
| relcache 按 OID | `src/backend/utils/cache/inval.c:CacheInvalidateRelcacheByRelid` | `CacheInvalidateRelcacheByRelid()` |
| 回调注册 | `src/backend/utils/cache/inval.c:CacheRegisterRelcacheCallback` | `CacheRegisterRelcacheCallback()` |
| 消息结构 | `src/include/storage/sinval.h:id` | `SharedInvalidationMessage` |
| 共享队列写入 | `src/backend/storage/ipc/sinvaladt.c:SIInsertDataEntries` | `SIInsertDataEntries()` |
| 共享队列读取 | `src/backend/storage/ipc/sinvaladt.c:SIGetDataEntries` | `SIGetDataEntries()` |
| 消息收发 | `src/backend/storage/ipc/sinval.c:SendSharedInvalidMessages` | `SendSharedInvalidMessages()` |
| 目录快照 | `src/backend/utils/time/snapmgr.c:GetCatalogSnapshot` | `GetCatalogSnapshot()` |
| 目录快照作废 | `src/backend/utils/time/snapmgr.c:InvalidateCatalogSnapshot` | `InvalidateCatalogSnapshot()` |
| 活跃快照压栈 | `src/backend/utils/time/snapmgr.c:PushActiveSnapshot` | `PushActiveSnapshot()` |
| 目录扫描取快照 | `src/backend/access/table/tableam.c:table_beginscan_catalog` | `table_beginscan_catalog()` |
| 目录写接口 | `src/backend/catalog/indexing.c:CatalogTupleInsert` | `CatalogTupleInsert()` |
| 目录行删除 | `src/backend/catalog/indexing.c:CatalogTupleDelete` | `CatalogTupleDelete()` |
| 堆插入触发失效 | `src/backend/access/heap/heapam.c:heap_insert` | `heap_insert()` 内 |
| 堆更新触发失效 | `src/backend/access/heap/heapam.c:heap_update` | `heap_update()` 内 |
| 命令计数递增 | `src/backend/access/transam/xact.c:CommandCounterIncrement` | `CommandCounterIncrement()` |
| 本地缓存刷新 | `src/backend/access/transam/xact.c:AtCCI_LocalCache` | `AtCCI_LocalCache()` |

## 18 核心机制总结

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| 元数据存在哪 | 普通表，`pg_class` 有自己的堆与索引 | `pg_class.h:CATALOG`、`pg_class.h:DECLARE_UNIQUE_INDEX_PKEY` |
| 查目录走什么路径 | 系统表自带的 B-tree 索引 | `DECLARE_UNIQUE_INDEX_PKEY` |
| 有几套缓存 | 两套：relcache 与 syscache | `relcache.c:RelationCacheInitialize`、`syscache.c:InitCatalogCache` |
| relcache 缓存什么 | 打开关系的描述符：`Relation` + `TupleDesc` | `rel.h:RelationData`、`relcache.c:RelationBuildDesc` |
| syscache 缓存什么 | 目录行的整行元组，按复合键哈希 | `catcache.h:catcache`、`catcache.h:catctup` |
| 有多少 syscache | 85 个，由 `MAKE_SYSCACHE` 声明 | `pg_class.h:MAKE_SYSCACHE` |
| 查找怎么走 | 哈希桶命中走快路径，未命中走索引扫描 | `catcache.c:SearchCatCacheInternal`、`catcache.c:SearchCatCacheMiss` |
| 负缓存是什么 | 「这个对象不存在」也是一条缓存条目 | `catcache.c:CatalogCacheCreateEntry` |
| 负缓存何时失效 | 由目录改动的失效消息清除，无时间上限 | `catcache.c:PrepareToInvalidateCacheTuple` |
| 失效从哪发起 | heap 层的 insert/delete/update | `heapam.c:heap_insert`、`heapam.c:heap_update` |
| 何时生效 | 命令边界（CCI）本地处理，提交时广播 | `inval.c:CommandEndInvalidationMessages` |
| 怎么跨进程传 | 共享内存环形缓冲区 + 两把轻量锁 | `sinvaladt.c:SIInsertDataEntries`、`sinvaladt.c:SIGetDataEntries` |
| 什么时候取 | 事务处理的第一步 | `inval.c:AcceptInvalidationMessages` |
| 失效粒度 | 哈希值（行）→ 整表 → 全局 | `catcache.c:CatCacheInvalidate`、`inval.c:CacheInvalidateCatalog`、`inval.c:InvalidateSystemCaches` |
| relcache 失效多重 | 描述符整体重建，且分两趟走 | `relcache.c:RelationFlushRelation`、`relcache.c:RelationCacheInvalidate` |
| 目录快照是什么 | 事务内一致的目录结构视图 | `snapmgr.c:GetCatalogSnapshot` |
| 与 MVCC 快照的关系 | 两套：目录结构可见性 vs 数据行可见性 | `snapmgr.c:GetTransactionSnapshot`、`GetCatalogSnapshot` |
| 目录行何时真删 | 逻辑立即、物理由 VACUUM 回收；无「等所有 backend 失效」的同步点 | `indexing.c:CatalogTupleDelete` |

## 19 同系列前后文

- 上一篇：[事务与锁：PostgreSQL 怎么管并发](../../L05-access-transam/learning-path/08-locks-and-concurrency.md)
  —— 行锁讲完，看元数据怎么被读进缓存、怎么失效。
- 下一篇：[DDL 的全链路：从命令分派到落盘](../../L12-commands/learning-path/19-ddl-execution-path.md)
  —— 元数据缓存讲完，看一条 DDL 怎么从命令分派走到磁盘。
- 延伸：[系统目录：从磁盘文件到内存缓存](../postgresql-catalog-storage/index.md)
  —— 目录表的物理布局、bootstrap、nailed 与 shared。
- 延伸：[syscache：CatCache 与失效广播](../postgresql-syscache-deep-dive/index.md)
  —— CatCache / CatCList / CatCTup 的数据结构与逐函数拆解。
- 延伸：[目录快照：MVCC 真相与失效机制](../postgresql-catalog-snapshot-deep-dive/index.md)
  —— 目录快照与事务快照的完整关系、四类快照的对照。
- 延伸：[系统目录：读一张表的 9 步流程](../postgresql-read-catalog-table/index.md)
  —— 从 `StartTransactionCommand` 到 `CommitTransactionCommand` 的完整读取流程。

## 20 参考资料

- PostgreSQL 官方文档：
  [Chapter 51. Overview of PostgreSQL Internals](https://www.postgresql.org/docs/18/catalogs.html)、
  [Chapter 73. Database Object Management](https://www.postgresql.org/docs/18/catalog-pg-class.html)、
  [Chapter 53. Vacuum](https://www.postgresql.org/docs/18/sql-vacuum.html)
- 源码树：REL_18_7（`/work/ai/cwork/postgres-rel18_7`）
- 关键目录：`src/backend/utils/cache/`（`relcache.c`、`syscache.c`、`catcache.c`、
  `inval.c`、`lsyscache.c`）、`src/backend/storage/ipc/sinvaladt.c`、
  `src/backend/catalog/indexing.c`、`src/backend/utils/time/snapmgr.c`
- 官方文档给的是**行为契约**。想知道「为什么这条消息只带一个哈希值」，
  得回到 `src/backend/utils/cache/catcache.c` 的注释里看。
