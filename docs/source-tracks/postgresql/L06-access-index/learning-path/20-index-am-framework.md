---
description: "索引方法（AM）的通用层：IndexAmRoutine 这张 handler 表怎么把 nbtree、hash、gin、gist、brin、bloom 接进优化器与执行器——扫描生命周期、可见性判定归属、索引构建的两趟流程。锚定 REL_18_7 源码。"
tldr: "加一个索引方法只要实现十几个函数，因为通用层把「索引」抽象成一张 IndexAmRoutine 表：能力位声明形状，函数指针管生命周期、写入、扫描与规划。"
difficulty: 3
---

# 索引访问方法：AM 通用层与扫描接口

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。AM 通用层：pg_am 注册与发现、IndexAmRoutine 字段分组、扫描生命周期与 ScanKey 下推、index scan 与 bitmap scan 的分工、索引与 heap 的耦合点、支持函数目录、索引构建与并发构建两趟流程、扩展 AM 的坑点。源码锚定 REL_18_7（`/work/ai/cwork/postgres-rel18_7`） | 2026-12-11 |

> 这一章是「PostgreSQL 源码内核」L06 阶段的主线章，L06 已有
> `07-btree-index.md` 讲 B-tree 的**访问路径**（页面布局、搜索、插入、分裂），
> 也有几篇索引型文章讲具体方法。这一章讲的是它们共同的**骨架**——
> 那层让「索引」这件事可以被统一抽象的通用层。
>
> 读完这一章，你应该能回答：为什么加一个新的索引方法，实现十几个函数
> 就能被优化器挑、被执行器驱动？通用层到底替具体方法做了哪几件事？
> 为什么 GIN 索引不能用 Index Scan，而 B-tree 可以？以及——
> 索引扫描返回的行，可见性由谁说了算？
>
> 配套源码：REL_18_7（`/work/ai/cwork/postgres-rel18_7`）。行号一律以这棵树为准。

## 1 一个索引方法要做什么：通用层的分工

先给结论，再说细节。

PostgreSQL 把「索引」抽象成了一张**函数指针表**，叫 `IndexAmRoutine`
（`src/include/access/amapi.h:IndexAmRoutine`）。这张表由具体的索引方法自己填好，
交给通用层；通用层拿着它，负责所有「与索引结构无关」的事：

1. **与 heap 打交道**——把索引给出的 TID 换成堆里的行；
2. **驱动扫描**——beginscan / rescan / getnext / endscan 的骨架；
3. **生成计划节点**——优化器按 `amgettuple` / `amgetbitmap` 是否存在，
   决定能不能用 Index Scan、能不能用 Bitmap Index Scan；
4. **维护**——VACUUM 时的批量删除、构建索引时的全表扫描。

而具体方法（nbtree、hash、gin、gist、spgist、brin，加上 contrib 里的 bloom）
只实现**结构相关的原语**：怎么比较两个 key、怎么在结构里插一条记录、
怎么从结构里找出匹配 key 的记录、怎么估算自己的代价。

打个比方：通用层像快递公司的**分拣系统**——它知道车怎么开、包裹怎么
扫码、怎么送到哪个分拣中心；具体方法像**不同形状的货架**——长条货架、
格子货架、旋转货架。货架自己知道怎么放东西怎么找东西，但「车来了怎么办」
不用它管。

| 层 | 文件 | 职责 |
| --- | --- | --- |
| AM handler | `src/backend/access/nbtree/nbtree.c:bthandler` 等 | 填 `IndexAmRoutine`，交出结构原语 |
| AM 通用层 | `src/backend/access/index/indexam.c`、`src/backend/access/index/amapi.c`、`src/backend/access/index/genam.c` | 扫描驱动、heap 交互、注册发现 |
| 目录层 | `src/include/catalog/pg_am.h`、`src/include/catalog/pg_amproc.h` | `pg_am` / `pg_amproc` 系统表 |
| 缓存层 | `src/backend/utils/cache/relcache.c` | 把 handler 变成 `Relation` 上的 `rd_indam` |
| 优化器层 | `src/backend/optimizer/path/indxpath.c`、`src/backend/optimizer/path/costsize.c` | 读 AM 能力位，生成路径、算代价 |
| 执行器层 | `src/backend/executor/nodeIndexscan.c`、`src/backend/executor/nodeBitmapIndexscan.c` | 调通用层的扫描接口 |

这张表就是本章要拆的东西。下面按「注册 → 契约 → 扫描 → 耦合 → 构建」
的顺序走一遍。

## 2 AM 的注册与发现：pg_am、amhandler 与 relcache

### 1 pg_am 系统表

一个索引方法要在数据库里被认出来，需要在 `pg_am` 里占一行。这张表很短，
定义在 `src/include/catalog/pg_am.h:CATALOG`：

```c
// src/include/catalog/pg_am.h:29-41
CATALOG(pg_am,2601,AccessMethodRelationId)
{
	Oid			oid;			/* oid */

	/* access method name */
	NameData	amname;

	/* handler function */
	regproc		amhandler BKI_LOOKUP(pg_proc);

	/* see AMTYPE_xxx constants below */
	char		amtype;
} FormData_pg_am;
```

三个关键字段：

- **`amname`**——方法名，`btree` / `hash` / `gin` / `gist` / `spgist` / `brin`。
  `CREATE INDEX ... USING gin` 里的 `gin` 就是它。
- **`amhandler`**——一个 `regproc`，指向一个**返回 `IndexAmRoutine` 的函数**。
  这就是「handler」这个词的来源：PG 通过调用它来拿到整张接口表。
- **`amtype`**——区分这是索引方法还是表方法，取值只有两个
  （`src/include/catalog/pg_am.h:AMTYPE_INDEX`）：

```c
// src/include/catalog/pg_am.h:61-62
#define AMTYPE_INDEX					'i' /* index access method */
#define AMTYPE_TABLE					't' /* table access method */
```

注意 `pg_am` 同时装索引方法和**表访问方法**（table AM，即 heap 的那套
`TableAmRoutine`）。两者共用一张表，靠 `amtype` 区分。查的时候用 syscache
`AMOID`（`src/include/catalog/pg_am.h:MAKE_SYSCACHE`）。

### 2 CREATE ACCESS METHOD 的落地

注册一个方法，SQL 层面是 `CREATE ACCESS METHOD`，实现在
`src/backend/commands/amcmds.c:CreateAccessMethod`：

```c
//  src/backend/commands/amcmds.c:43-54
CreateAccessMethod(CreateAmStmt *stmt)
{
	Relation	rel;
	ObjectAddress myself;
	ObjectAddress referenced;
	Oid			amoid;
	Oid			amhandler;
	bool		nulls[Natts_pg_am];
	Datum		values[Natts_pg_am];
	HeapTuple	tup;

	rel = table_open(AccessMethodRelationId, RowExclusiveLock);
```

有三道关卡值得记住：

1. **必须是超级用户**——`src/backend/commands/amcmds.c:CreateAccessMethod` 直接 `ereport(ERROR)`。
   索引方法能定义任意 C 函数的行为，这不是一个能交给普通用户的能力。
2. **名字不能重**——先查 `AMNAME` syscache，重名直接报错。
3. **handler 的返回类型必须对得上 `amtype`**——`lookup_am_handler_func`
   会检查 handler 函数的返回类型是 `IndexAmRoutine` 还是 `TableAmRoutine`，
   跟 `amtype` 不一致就拒绝。

插行之后还会 `recordDependencyOn` 记一条对 handler 函数的普通依赖，
再 `recordDependencyOnCurrentExtension`——所以 handler 属于某个扩展时，
扩展被 DROP 会连带把这个 AM 带走。

### 3 relcache 里的 rd_indam：handler 怎么变成 rd_indam

`pg_am` 里存的只是 handler 的 OID。要真正用起来，还得把它变成
`IndexAmRoutine` 结构体。这一步发生在 relcache 里。

`RelationInitIndexAccessInfo`（`src/backend/utils/cache/relcache.c:RelationInitIndexAccessInfo`）
先从 `pg_am` 取出 handler OID 存进 `rd_amhandler`，
再建一个私有内存上下文
`rd_indexcxt`，最后调用 `InitIndexAmRoutine`
（`src/backend/utils/cache/relcache.c:InitIndexAmRoutine`）：

```c
// src/backend/utils/cache/relcache.c:1475-1494
static void
InitIndexAmRoutine(Relation relation)
{
	IndexAmRoutine *cached,
			   *tmp;

	/*
	 * Call the amhandler in current, short-lived memory context, just in case
	 * it leaks anything (it probably won't, but let's be paranoid).
	 */
	tmp = GetIndexAmRoutine(relation->rd_amhandler);

	/* OK, now transfer the data into relation's rd_indexcxt. */
	cached = (IndexAmRoutine *) MemoryContextAlloc(relation->rd_indexcxt,
												   sizeof(IndexAmRoutine));
	memcpy(cached, tmp, sizeof(IndexAmRoutine));
	relation->rd_indam = cached;

	pfree(tmp);
}
```

这里有两处设计值得看：

- **handler 在一个短命上下文里调用**，然后把结果 `memcpy` 进
  `rd_indexcxt`。这样即使 handler 泄漏了东西，也只泄漏在一个即将被
  回收的上下文里。
- **`rd_indam` 是 relcache 的一部分**，它的生命周期跟着 relcache 条目走。
  relcache 条目被失效重建时，`rd_indam` 会重新从 handler 生成一遍。

`GetIndexAmRoutine` 本体在 `src/backend/access/index/amapi.c:GetIndexAmRoutine`：

```c
// src/backend/access/index/amapi.c:32-46
IndexAmRoutine *
GetIndexAmRoutine(Oid amhandler)
{
	Datum		datum;
	IndexAmRoutine *routine;

	datum = OidFunctionCall0(amhandler);
	routine = (IndexAmRoutine *) DatumGetPointer(datum);

	if (routine == NULL || !IsA(routine, IndexAmRoutine))
		elog(ERROR, "index access method handler function %u did not return an IndexAmRoutine struct",
			 amhandler);

	return routine;
}
```

`IsA(routine, IndexAmRoutine)` 这个检查是**类型安全**的最后一道闸：
handler 返回的是裸指针，PG 用 `NodeTag` 字段确认它真的是
`IndexAmRoutine`，不是别的结构体被硬转过来。

最终 `RelationData` 上有这几个字段（`src/include/utils/rel.h:rd_indam` 附近）：

| 字段 | 含义 | 位置 |
| --- | --- | --- |
| `rd_amhandler` | handler 函数 OID | `src/include/utils/rel.h:rd_amhandler` |
| `rd_indam` | 摊平的 `IndexAmRoutine` 副本 | `src/include/utils/rel.h:rd_indam` |
| `rd_indexcxt` | 索引私有内存上下文 | `src/include/utils/rel.h:rd_indexcxt` |
| `rd_support` / `rd_supportinfo` | 支持函数 OID 与 fmgr 查找信息 | `src/include/utils/rel.h:RelationData` |
| `rd_amcache` | 给 AM 自己用的 per-relation 缓存 | `src/include/utils/rel.h:rd_amcache` |

```mermaid
flowchart TD
    subgraph CAT["系统目录层"]
        PGAM["pg_am<br/>amname / amhandler / amtype"]
    end
    subgraph CACHE["relcache 层"]
        RDH["rd_amhandler<br/>handler OID"]
        RDI["rd_indam<br/>IndexAmRoutine 副本"]
        RDX["rd_indexcxt<br/>索引私有上下文"]
    end
    subgraph GEN["AM 通用层"]
        GIAR["GetIndexAmRoutine<br/>amapi.c"]
        IASCAN["index_beginscan<br/>index_getnext_slot"]
        IOPEN["index_open / index_close"]
    end
    subgraph AM["具体索引方法"]
        BT["nbtree: bthandler"]
        GIN["gin: ginhandler"]
        BRIN["brin: brinhandler"]
        BLOOM["contrib/bloom: blhandler"]
    end
    subgraph PLAN["优化器 / 执行器"]
        PLANCAT["plancat.c<br/>读 amhasgettuple / amhasgetbitmap"]
        COST["costsize.c<br/>调 amcostestimate"]
        EXEC["nodeIndexscan.c<br/>调 index_getnext_slot"]
    end

    PGAM --> RDH
    RDH --> GIAR
    GIAR --> RDI
    RDI --> IASCAN
    RDI --> PLANCAT
    RDI --> COST
    IASCAN --> EXEC
    BT --> GIAR
    GIN --> GIAR
    BRIN --> GIAR
    BLOOM --> GIAR
    RDX -.托管.-> RDI
```

## 3 IndexAmRoutine：一张表管住所有索引方法

`IndexAmRoutine` 定义在 `src/include/access/amapi.h:IndexAmRoutine`。它分成两大块：
上面一段是**能力位**（`bool` 与 OID），下面一段是**函数指针**。

函数指针部分原文如下：

```c
// src/include/access/amapi.h:292-323
	/* interface functions */
	ambuild_function ambuild;
	ambuildempty_function ambuildempty;
	aminsert_function aminsert;
	aminsertcleanup_function aminsertcleanup;	/* can be NULL */
	ambulkdelete_function ambulkdelete;
	amvacuumcleanup_function amvacuumcleanup;
	amcanreturn_function amcanreturn;	/* can be NULL */
	amcostestimate_function amcostestimate;
	amgettreeheight_function amgettreeheight;	/* can be NULL */
	amoptions_function amoptions;
	amproperty_function amproperty; /* can be NULL */
	ambuildphasename_function ambuildphasename; /* can be NULL */
	amvalidate_function amvalidate;
	amadjustmembers_function amadjustmembers;	/* can be NULL */
	ambeginscan_function ambeginscan;
	amrescan_function amrescan;
	amgettuple_function amgettuple; /* can be NULL */
	amgetbitmap_function amgetbitmap;	/* can be NULL */
	amendscan_function amendscan;
	ammarkpos_function ammarkpos;	/* can be NULL */
	amrestrpos_function amrestrpos; /* can be NULL */

	/* interface functions to support parallel index scans */
	amestimateparallelscan_function amestimateparallelscan; /* can be NULL */
	aminitparallelscan_function aminitparallelscan; /* can be NULL */
	amparallelrescan_function amparallelrescan; /* can be NULL */

	/* interface functions to support planning */
	amtranslate_strategy_function amtranslatestrategy;	/* can be NULL */
	amtranslate_cmptype_function amtranslatecmptype;	/* can be NULL */
} IndexAmRoutine;
```

### 4 能力位：这张表声明「我是什么形状的索引」

| 字段 | 含义 | 谁读它 |
| --- | --- | --- |
| `amstrategies` | 本方法有多少个策略（操作符语义编号） | 优化器建索引路径时匹配算子 |
| `amsupport` | 本方法用几个支持函数 | relcache 分配 `rd_support` 数组 |
| `amoptsprocnum` | opclass 选项解析函数在支持函数里的编号（0 表示没有） | `index_opclass_options` |
| `amcanorder` | 能否按索引列的值排序输出 | 优化器判断能否省掉 Sort 节点 |
| `amcanorderbyop` | 能否按「索引列 op 常量」的距离排序 | KNN 索引路径 |
| `amcanbackward` | 能否反向扫描 | 优化器生成反向 IndexPath |
| `amcanunique` | 能否建唯一索引 | `CREATE UNIQUE INDEX` 校验 |
| `amcanmulticol` | 能否多列索引 | `DefineIndex` 校验 |
| `amoptionalkey` | 扫描是否允许「第一列没有约束」 | `indxpath.c` 的匹配逻辑 |
| `amsearcharray` | 是否支持 `ScalarArrayOpExpr`（`= ANY(...)`） | `indxpath.c:group_similar_or_args` |
| `amsearchnulls` | 是否支持 `IS NULL` / `IS NOT NULL` | `indxpath.c` |
| `amclusterable` | 能否被 `CLUSTER` 使用 | `CLUSTER` 命令 |
| `ampredlocks` | 是否自己处理谓词锁（SSI） | `index_beginscan_internal` |
| `amcanparallel` | 是否支持并行索引扫描 | 优化器并行方案判定 |
| `amcanbuildparallel` | 是否支持并行构建 | `index_build` |
| `amcaninclude` | 是否支持 `INCLUDE` 列 | `DefineIndex` |
| `amusemaintenanceworkmem` | 构建与清理是否吃 `maintenance_work_mem` | `ambuild` 内部 |
| `amsummarizing` | 是否只按**块粒度**存信息（BRIN 这类） | relcache 的 summarized 属性 |
| `amparallelvacuumoptions` | 并行 VACUUM 的位标志 | vacuum 调度 |
| `amkeytype` | 索引里存的固定数据类型（变长则 `InvalidOid`） | 存储层 |

这里有一条重要分界线：**能力位是「声明」，函数指针是「实现」**。
优化器大量依赖能力位做剪枝——比如 `amcanorder` 为假，索引就永远不可能
满足 `ORDER BY`，不用进候选集。

### 5 函数指针：按职责分成七组

| 组 | 字段 | 调用时机 | 通用层入口 |
| --- | --- | --- | --- |
| 生命周期 | `ambuild` / `ambuildempty` | 建索引、初始化 fork | `src/backend/catalog/index.c:index_build` |
| 写入与维护 | `aminsert` / `aminsertcleanup` / `ambulkdelete` / `amvacuumcleanup` | 插入、批量删除、VACUUM 收尾 | `indexam.c:index_insert` / `indexam.c:index_bulk_delete` / `indexam.c:index_vacuum_cleanup` |
| 扫描 | `ambeginscan` / `amrescan` / `amgettuple` / `amgetbitmap` / `amendscan` | 查询执行 | `indexam.c:index_beginscan_internal` / `indexam.c:index_rescan` / `indexam.c:index_getnext_tid` / `indexam.c:index_getbitmap` / `indexam.c:index_endscan` |
| 定位与规划 | `amcanreturn` / `amcostestimate` / `amgettreeheight` | 规划期 | `indexam.c:index_can_return`、`costsize.c:cost_index` |
| 选项与校验 | `amoptions` / `amvalidate` / `amadjustmembers` / `amproperty` / `ambuildphasename` | DDL 与运维 | `indexam.c:index_opclass_options`、`amapi.c:amvalidate` |
| 并行扫描 | `amestimateparallelscan` / `aminitparallelscan` / `amparallelrescan` | 并行查询 | `indexam.c:index_parallelscan_estimate` / `indexam.c:index_parallelscan_initialize` / `indexam.c:index_parallelrescan` |
| mark/restore | `ammarkpos` / `amrestrpos` | 归并连接的重新扫描 | `indexam.c:index_markpos` / `indexam.c:index_restrpos` |

有几处值得单独说：

- **`ambuildempty`** 只有一个用途：给 UNLOGGED 表的索引写 init fork。
  它在 `index_build` 里被单独调用（`src/backend/catalog/index.c:index_build` 附近）。
- **`amvalidate`** 走的是一条独立的路：`CREATE OPERATOR CLASS` 之后会调
  `amvalidate` 这个 SQL 函数（`src/backend/access/index/amapi.c:amvalidate`），
  它自己去查 `pg_opclass` 再回调 AM 的 `amvalidate` 回调。
- **`amproperty`** 是一条「属性查询」的通用出口。
  `src/backend/utils/adt/amutils.c:indexam_property` 会先问 AM 自己答不答，
  答不上再走核心代码里的通用判定。这条路支撑了
  `pg_indexam_has_property()` 这类 SQL 函数。

## 4 扫描的生命周期：从 beginscan 到 endscan

### 6 beginscan：谁分配 IndexScanDesc

`index_beginscan`（`src/backend/access/index/indexam.c:index_beginscan`）是执行器
（`src/backend/executor/nodeIndexscan.c:IndexNext`）调的入口。它转手调
`index_beginscan_internal`（`src/backend/access/index/indexam.c:index_beginscan_internal`）：

```c
// src/backend/access/index/indexam.c:313-341
static IndexScanDesc
index_beginscan_internal(Relation indexRelation,
						 int nkeys, int norderbys, Snapshot snapshot,
						 ParallelIndexScanDesc pscan, bool temp_snap)
{
	IndexScanDesc scan;

	RELATION_CHECKS;
	CHECK_REL_PROCEDURE(ambeginscan);

	if (!(indexRelation->rd_indam->ampredlocks))
		PredicateLockRelation(indexRelation, snapshot);

	/*
	 * We hold a reference count to the relcache entry throughout the scan.
	 */
	RelationIncrementReferenceCount(indexRelation);

	/*
	 * Tell the AM to open a scan.
	 */
	scan = indexRelation->rd_indam->ambeginscan(indexRelation, nkeys,
												norderbys);
	/* Initialize information for parallel scan. */
	scan->parallel_scan = pscan;
	scan->xs_temp_snap = temp_snap;

	return scan;
}
```

四个动作：

1. **`RELATION_CHECKS`**（`src/backend/access/index/indexam.c:RELATION_CHECKS`）——断言
   relation 有效、`rd_indam` 非空，并且检查这个索引是不是正在被 REINDEX。
   正在重建的索引被扫描会直接报错，防止扫到半成品。
2. **`CHECK_REL_PROCEDURE(ambeginscan)`**（`src/backend/access/index/indexam.c:CHECK_REL_PROCEDURE`）——
   如果 AM 没提供 `ambeginscan`，报「function "ambeginscan" is not defined
   for index ...」。**接口契约在这里被强制**。
3. **谓词锁**——AM 不支持谓词锁（`ampredlocks` 为假）时，通用层替它
   `PredicateLockRelation`。
4. **relcache 引用计数加一**——扫描期间 relcache 条目不能被回收。

`IndexScanDesc` 本体由 `RelationGetIndexScan` 分配
（`src/backend/access/index/genam.c:RelationGetIndexScan`），它 `palloc` 一个
`IndexScanDescData`，并按 `nkeys` / `norderbys` 分配 `ScanKey` 数组。
**注意此时 key 数组是空的**——真正的谓词要等 `amrescan` 才填进去。

`IndexScanDescData` 定义在 `src/include/access/relscan.h:IndexScanDescData`，
关键字段：

| 字段 | 含义 |
| --- | --- |
| `heapRelation` / `indexRelation` | 两端的 relation |
| `xs_snapshot` | 扫描用的快照 |
| `numberOfKeys` / `keyData` | 扫描键个数与数组 |
| `numberOfOrderBys` / `orderByData` | 排序键个数与数组 |
| `opaque` | **AM 自己的私有状态**（`relscan.h:opaque`） |
| `xs_heaptid` | 最近一次返回的堆 TID |
| `xs_recheck` | 谓词需要在 heap 侧复查（AM 说它只能给出近似答案） |
| `xs_itup` / `xs_hitup` | Index Only Scan 时 AM 交回的数据 |
| `kill_prior_tuple` | 上一个返回的条目已死，下一次要把它标记删除 |

`opaque` 是理解 AM 通用层的关键设计：**通用层不碰索引内部结构**，
结构相关的状态全在 `opaque` 里，由 AM 自己分配、自己释放。
所以 `IndexScanDesc` 里那些 `xs_` 字段都是**跨层契约**，
`opaque` 是**私有领地**。

### 7 ScanKey：谓词怎么下推给索引方法

谓词下推的载体是 `ScanKey`（`src/include/access/skey.h:ScanKeyData`）：

```c
//  src/include/access/skey.h:64-73
typedef struct ScanKeyData
{
	int			sk_flags;		/* flags, see below */
	AttrNumber	sk_attno;		/* table or index column number */
	StrategyNumber sk_strategy; /* operator strategy number */
	Oid			sk_subtype;		/* strategy subtype */
	Oid			sk_collation;	/* collation to use, if needed */
	FmgrInfo	sk_func;		/* lookup info for function to call */
	Datum		sk_argument;	/* data to compare */
} ScanKeyData;
```

`sk_flags` 的取值定义了「这个 key 到底是什么」：

| 标志 | 值 | 含义 |
| --- | --- | --- |
| `SK_ISNULL` | `0x0001` | `sk_argument` 是 NULL |
| `SK_ROW_HEADER` | `0x0004` | 行比较的头 |
| `SK_ROW_MEMBER` | `0x0008` | 行比较的成员 |
| `SK_ROW_END` | `0x0010` | 行比较的最后一个成员 |
| `SK_SEARCHARRAY` | `0x0020` | 表示 `col = ANY(array)` |
| `SK_SEARCHNULL` | `0x0040` | 表示 `col IS NULL` |
| `SK_SEARCHNOTNULL` | `0x0080` | 表示 `col IS NOT NULL` |
| `SK_ORDER_BY` | `0x0100` | 这是一个排序键而非扫描键 |

`sk_strategy` 是**策略号**——AM 自己定义的算子语义编号。btree 的策略号
就是 `CompareType`（`COMPARE_EQUAL` / `COMPARE_LESS` …），
GIN 的策略号是 `GIN_COMPARE_*`。`sk_func` 指向**支持函数**里的比较函数
（不是算子本身的实现），AM 用它来真正做比较。

于是下推的完整链条是：

```
WHERE 条件
  → 优化器匹配索引算子与 opclass 的策略号
  → 生成 ScanKey（sk_strategy + sk_func + sk_argument）
  → index_rescan → amrescan
  → AM 用 sk_func 比较自己的 key 与 sk_argument
```

**取舍点**：AM 只承诺「按这个 key 找出来的条目满足条件」，不承诺
「只有满足条件的条目会被返回」。所以 AM 可以返回一个**超集**，
由 `xs_recheck` 告诉通用层「这些条目需要在堆侧再查一遍」。
对 B-tree 来说，只有在用 lossy 的操作符（比如带 `COLLATE` 不确定的比较）
时才会置 `xs_recheck`。

### 8 getnext：AM 只交出 TID

这是整个通用层最核心的一段。`index_getnext_slot`
（`src/backend/access/index/indexam.c:index_getnext_slot`）：

```c
// src/backend/access/index/indexam.c:719-749
bool
index_getnext_slot(IndexScanDesc scan, ScanDirection direction, TupleTableSlot *slot)
{
	for (;;)
	{
		if (!scan->xs_heap_continue)
		{
			ItemPointer tid;

			/* Time to fetch the next TID from the index */
			tid = index_getnext_tid(scan, direction);

			/* If we're out of index entries, we're done */
			if (tid == NULL)
				break;

			Assert(ItemPointerEquals(tid, &scan->xs_heaptid));
		}

		/*
		 * Fetch the next (or only) visible heap tuple for this index entry.
		 * If we don't find anything, loop around and grab the next TID from
		 * the index.
		 */
		Assert(ItemPointerIsValid(&scan->xs_heaptid));
		if (index_fetch_heap(scan, slot))
			return true;
	}

	return false;
}
```

注意这个循环体里的 `xs_heap_continue` 分支：**同一个 TID 可能对应多个
可见的堆行**（HOT 链在非 MVCC 快照下）。AM 给出一个 TID，通用层沿着
这条链往下找可见版本，找到一个就返回；`xs_heap_continue` 为真时，
下一次调用**不向 AM 要新 TID**，继续在同一条链上找。

`index_getnext_tid`（`src/backend/access/index/indexam.c:index_getnext_tid`）是真正调
`amgettuple` 的地方，它还有一个额外职责：

```c
//  src/backend/access/index/indexam.c:631-654
	/*
	 * The AM's amgettuple proc finds the next index entry matching the scan
	 * keys, and puts the TID into scan->xs_heaptid.  It should also set
	 * scan->xs_recheck and possibly scan->xs_itup/scan->xs_hitup, though we
	 * pay no attention to those fields here.
	 */
	found = scan->indexRelation->rd_indam->amgettuple(scan, direction);

	/* Reset kill flag immediately for safety */
	scan->kill_prior_tuple = false;
	scan->xs_heap_continue = false;

	/* If we're out of index entries, we're done */
	if (!found)
	{
		/* release resources (like buffer pins) from table accesses */
		if (scan->xs_heapfetch)
			table_index_fetch_reset(scan->xs_heapfetch);

		return NULL;
	}
	Assert(ItemPointerIsValid(&scan->xs_heaptid));

	pgstat_count_index_tuples(scan->indexRelation, 1);
```

这段注释把 AM 与通用层的契约说得很清楚：**AM 负责填 `xs_heaptid`，
可选地填 `xs_recheck` 和 `xs_itup` / `xs_hitup`**。

把通用层与 AM 的交互画成时序图，边界就很清楚了：

```mermaid
sequenceDiagram
    participant EX as 执行器 nodeIndexscan.c
    participant GL as 通用层 indexam.c
    participant AM as 索引方法 btbeginscan / btgettuple
    participant TA as 表 AM heapam_index_fetch_tuple

    EX->>GL: index_beginscan(heap, index, snapshot, nkeys)
    GL->>AM: ambeginscan(index, nkeys, norderbys)
    AM-->>GL: IndexScanDesc（opaque 里是 AM 私有状态）
    GL->>TA: table_index_fetch_begin(heap)
    EX->>GL: index_rescan(scan, keys, nkeys)
    GL->>AM: amrescan(scan, keys, nkeys)
    loop 每一行
        EX->>GL: index_getnext_slot(scan, dir, slot)
        GL->>AM: amgettuple(scan, dir)
        AM-->>GL: true，填好 xs_heaptid
        GL->>TA: table_index_fetch_tuple(tid, snapshot)
        TA-->>GL: 可见行（或 all_dead 标志）
        GL-->>EX: true，元组在 slot 里
    end
    EX->>GL: index_endscan(scan)
    GL->>AM: amendscan(scan)
    GL->>TA: table_index_fetch_end(heap)
```

图里那条**虚线边界**就是整个设计的核心：AM 只出现在
`ambeginscan` / `amrescan` / `amgettuple` / `amendscan` 四个调用点上，
其余全是通用层的活。

### 9 rescan、endscan 与 mark/restore

`index_rescan`（`src/backend/access/index/indexam.c:index_rescan`）用于**重扫**——
嵌套循环的内层每轮都要重扫一次。它做三件事：释放上一轮的 buffer pin、
清掉 `kill_prior_tuple` / `xs_heap_continue`、把新的 `ScanKey` 交给
`amrescan`。注意它有条断言：`nkeys` 必须与 beginscan 时相同，
因为 AM 常常按
`scan->numberOfKeys` 预分配了工作区。

`index_endscan`（`src/backend/access/index/indexam.c:index_endscan`）是逆序拆解：
结束 AM 的扫描、减 relcache 引用计数、必要时注销快照、最后
`IndexScanEnd`（`src/backend/access/index/genam.c:IndexScanEnd`）释放结构体本身。

`markpos` / `restrpos` 是给归并连接用的。`index_restrpos`
（`src/backend/access/index/indexam.c:index_restrpos`）开头就有一条硬断言：

```c
//  src/backend/access/index/indexam.c:435-451
void
index_restrpos(IndexScanDesc scan)
{
	Assert(IsMVCCSnapshot(scan->xs_snapshot));

	SCAN_CHECKS;
	CHECK_SCAN_PROCEDURE(amrestrpos);

	/* release resources (like buffer pins) from table accesses */
	if (scan->xs_heapfetch)
		table_index_fetch_reset(scan->xs_heapfetch);

	scan->kill_prior_tuple = false; /* for safety */
	scan->xs_heap_continue = false;

	scan->indexRelation->rd_indam->amrestrpos(scan);
}
```

**为什么必须是 MVCC 快照**：在 HOT 链上，mark/restore 只在「一个 HOT 链里
最多有一个可见行」时才成立——否则 restore 回来的位置可能已经跨过了
另一个可见行。源码注释在 `src/backend/access/index/indexam.c`
把这条讲清楚了。这条断言的代价是：**用非 MVCC 快照（比如 `SnapshotAny`）
的归并连接会直接断言失败**。

## 5 index scan 与 bitmap heap scan：两种扫描形态的分工

AM 有两个取数入口：`amgettuple`（一次给一个 TID）与 `amgetbitmap`
（一次给一批 TID）。通用层分别是 `index_getnext_slot` 与
`index_getbitmap`（`src/backend/access/index/indexam.c:index_getbitmap`）。

`amgetbitmap` 的产出是一个 `TIDBitmap`——按页号排序的位图。通用层不解释
它，只是转交：

```c
// src/backend/access/index/indexam.c:764-783
int64
index_getbitmap(IndexScanDesc scan, TIDBitmap *bitmap)
{
	int64		ntids;

	SCAN_CHECKS;
	CHECK_SCAN_PROCEDURE(amgetbitmap);

	/* just make sure this is false... */
	scan->kill_prior_tuple = false;

	/*
	 * have the am's getbitmap proc do all the work.
	 */
	ntids = scan->indexRelation->rd_indam->amgetbitmap(scan, bitmap);

	pgstat_count_index_tuples(scan->indexRelation, ntids);

	return ntids;
}
```

两者的分工：

| 维度 | index scan（`amgettuple`） | bitmap heap scan（`amgetbitmap`） |
| --- | --- | --- |
| AM 返回什么 | 一次一个 TID | 一次一批 TID，写进位图 |
| 谁去取堆行 | 通用层 `index_fetch_heap`，一次一个 | 执行器按位图批量取 |
| 内存 | O(1)（外加 AM 自己的结构） | O(命中页数 / 8) |
| 能否给出有序输出 | 能（如果 AM 支持顺序扫描） | 不能，位图按页号排序 |
| 适合 | 少量命中、需要顺序或 LIMIT | 大量命中 |
| 典型 AM | btree、gist、spgist、hash | gin、brin、btree（也支持） |

关键问题：**为什么 GIN、BRIN 只能做 bitmap scan，而 B-tree 只能……不，
B-tree 两种都能做？**答案不在通用层，在 AM 自己填的函数指针里：

- GIN 的 handler 在 `src/backend/access/gin/ginutil.c:ginhandler` 把
  `amgettuple` 置成 `NULL`，在 `ginhandler()` 把 `amgetbitmap` 置成 `gingetbitmap`。
- B-tree 的 handler 在 `src/backend/access/nbtree/nbtree.c:bthandler` 填
  `btgettuple`，在 `bthandler()` 填 `btgetbitmap`——**两个都有**。

为什么 GIN 不实现 `amgettuple`？因为 GIN 的物理结构是**倒排表**
（posting list），拿到一个 key 之后要返回的是一串 TID。让 GIN 逐个 TID
吐出来，就得为每个 key 维护一个游标，代价高而收益为零——既然结果集通常
很大，批量给位图更划算。BRIN 更极端：它按块存摘要，扫描是「按块判断
摘要，再整块回表」，天然是批量的。

优化器怎么知道这件事？靠 relcache 填充的 `IndexOptInfo` 上的两个布尔位
（`src/backend/optimizer/util/plancat.c:get_relation_info`）：

```c
// src/backend/optimizer/util/plancat.c:322-335
				/* We copy just the fields we need, not all of rd_indam */
				amroutine = indexRelation->rd_indam;
				info->amcanorderbyop = amroutine->amcanorderbyop;
				info->amoptionalkey = amroutine->amoptionalkey;
				info->amsearcharray = amroutine->amsearcharray;
				info->amsearchnulls = amroutine->amsearchnulls;
				info->amcanparallel = amroutine->amcanparallel;
				info->amhasgettuple = (amroutine->amgettuple != NULL);
				info->amhasgetbitmap = amroutine->amgetbitmap != NULL &&
					relation->rd_tableam->scan_bitmap_next_tuple != NULL;
				info->amcanmarkpos = (amroutine->ammarkpos != NULL &&
									  amroutine->amrestrpos != NULL);
				info->amcostestimate = amroutine->amcostestimate;
				Assert(info->amcostestimate != NULL);
```

注意 `amhasgetbitmap` 多了一个条件：**表的 AM 也得支持位图扫描**
（`scan_bitmap_next_tuple` 非空）。这是因为位图扫描要由 table AM
按位图取行——表那侧不支持，索引侧支持也没用。

然后在 `get_index_paths`（`src/backend/optimizer/path/indxpath.c:get_index_paths`）
里，这两位直接决定路径往哪个池子里投：

```c
//  src/backend/optimizer/path/indxpath.c:746-757
	foreach(lc, indexpaths)
	{
		IndexPath  *ipath = (IndexPath *) lfirst(lc);

		if (index->amhasgettuple)
			add_path(rel, (Path *) ipath);

		if (index->amhasgetbitmap &&
			(ipath->path.pathkeys == NIL ||
			 ipath->indexselectivity < 1.0))
			*bitindexpaths = lappend(*bitindexpaths, ipath);
	}
```

**一个 AM 只填 `amgettuple` 却不填 `amgetbitmap`，它的索引就只能被
Index Scan 用上；只填 `amgetbitmap`，就只能被 Bitmap Index Scan 用上。
这就是「AM 能力决定计划形态」的确切落点。**

## 6 索引与 heap 的耦合点：可见性判定归谁

这是本章最容易被误解的地方，也是源码里最值得细读的一段。

### 10 index_fetch_heap 把活交给 table AM

`index_fetch_heap`（`src/backend/access/index/indexam.c:index_fetch_heap`）只做一件事：
调 `table_index_fetch_tuple`。注意参数里有 `scan->xs_snapshot`——快照
被传给了 **table AM**，不是留在索引层：

```c
// src/backend/access/index/indexam.c:678-702
bool
index_fetch_heap(IndexScanDesc scan, TupleTableSlot *slot)
{
	bool		all_dead = false;
	bool		found;

	found = table_index_fetch_tuple(scan->xs_heapfetch, &scan->xs_heaptid,
									scan->xs_snapshot, slot,
									&scan->xs_heap_continue, &all_dead);

	if (found)
		pgstat_count_heap_fetch(scan->indexRelation);

	/*
	 * If we scanned a whole HOT chain and found only dead tuples, tell index
	 * AM to kill its entry for that TID (this will take effect in the next
	 * amgettuple call, in index_getnext_tid).  We do not do this when in
	 * recovery because it may violate MVCC to do so.  See comments in
	 * RelationGetIndexScan().
	 */
	if (!scan->xactStartedInRecovery)
		scan->kill_prior_tuple = all_dead;

	return found;
}
```

落地实现在 `src/backend/access/heap/heapam_handler.c:heapam_index_fetch_tuple` 的
`heapam_index_fetch_tuple`。它拿 TID 定位到堆页，调用
`heap_hot_search_buffer`
沿 HOT 链往下找**在快照下可见**的那一个——真正的判定发生在
`HeapTupleSatisfiesVisibility`（`src/backend/access/heap/heapam.c:heap_hot_search_buffer`），
MVCC 快照下它再转给 `HeapTupleSatisfiesMVCC`
（`src/backend/access/heap/heapam_visibility.c:HeapTupleSatisfiesMVCC`）。

### 11 快照语义在哪一层

这里要纠正一个常见说法：**「PG 18 把快照可见性判定下沉到索引方法」
在本源码树里不成立**。REL_18_7 的 `IndexAmRoutine` 里没有
`amtuple_satisfies_snapshot` 这个字段（见 `src/include/access/amapi.h:IndexAmRoutine`
的完整结构体定义）。可见性判定落在 **table AM** 那侧：

- `TableAmRoutine` 里有 `tuple_satisfies_snapshot` 回调
  （`src/include/access/tableam.h:tuple_satisfies_snapshot`），heap 的实现是
  `heapam_tuple_satisfies_snapshot`（`src/backend/access/heap/heapam_handler.c:heapam_tuple_satisfies_snapshot`）；
- 索引扫描这条路走的是 `heapam_index_fetch_tuple` → `heap_hot_search_buffer`
  → `HeapTupleSatisfiesVisibility` → `HeapTupleSatisfiesMVCC`。

**为什么这个分工是对的**：索引方法知道自己的**结构**，但不知道 MVCC。
一条索引条目对应哪几个堆版本、这些版本在快照下可见与否，这是堆的
语义。把它放在 table AM，索引方法就完全不必理解事务可见性——
新写一个索引方法时，这一块活儿省掉了。

代价是：**索引方法无法自己做「快照内可见性」优化**。
比如假如有一个 AM 能在索引条目上直接记录「这条对应的事务是否可见」，
它就能跳过回表——但通用的 AM 框架没有给这个口子。

### 12 HOT 链与 kill_prior_tuple

`index_fetch_heap` 里的 `all_dead` 标志有额外含义：如果整条 HOT 链
扫下来全是死元组，通用层就置 `kill_prior_tuple`，告诉 AM
「你上次给的那个 TID，下次 `amgettuple` 时可以顺手标成删除」。
这是一个**反馈回路**——通用层把堆侧的信息回传给 AM。

注意 `if (!scan->xactStartedInRecovery)` 这个条件：备库在恢复期间
不做这件事，因为主库上被 kill 的元组在备库上未必同样不可见，
乱 kill 会破坏备库的 MVCC。

试着把四个堆页的可见性位都置上。在[索引与回表](/labs/postgresql/#visibility)里追加一个不在索引中的输出列，回表次数为何又变成了四次？

## 7 支持函数：pg_amproc 目录与 amsupport

有些函数不是任何 WHERE 条件的算子实现，没法放进 `pg_amop`。
它们是**支持函数**，住在 `pg_amproc`（`src/include/catalog/pg_amproc.h:CATALOG`）：

```c
// src/include/catalog/pg_amproc.h:43-61
CATALOG(pg_amproc,2603,AccessMethodProcedureRelationId)
{
	Oid			oid;			/* oid */

	/* the index opfamily this entry is for */
	Oid			amprocfamily BKI_LOOKUP(pg_opfamily);

	/* procedure's left input data type */
	Oid			amproclefttype BKI_LOOKUP(pg_type);

	/* procedure's right input data type */
	Oid			amprocrighttype BKI_LOOKUP(pg_type);

	/* support procedure index */
	int16		amprocnum;

	/* OID of the proc */
	regproc		amproc BKI_LOOKUP(pg_proc);
} FormData_pg_amproc;
```

主键是 `<amprocfamily, amproclefttype, amprocrighttype, amprocnum>`
（`src/include/catalog/pg_amproc.h:DECLARE_UNIQUE_INDEX` 的唯一索引定义）。**同一个支持
函数编号（`amprocnum`）在不同 opfamily 里含义不同**——所以「支持函数
第 3 号」这件事只在「某个 opfamily」的范围里有意义。

`amsupport`（`src/include/access/amapi.h:amsupport`）声明本 AM 用几个支持函数。
relcache 按 `indnatts × amsupport` 分配两个数组
（`src/backend/utils/cache/relcache.c:RelationInitIndexAccessInfo`）：`rd_support` 存 OID，
`rd_supportinfo` 存 `FmgrInfo`。

AM 怎么取？`index_getprocid`（`src/backend/access/index/indexam.c:index_getprocid`）
按「第几列、第几个支持函数」算出下标：

```c
// src/backend/access/index/indexam.c:872-892
RegProcedure
index_getprocid(Relation irel,
				AttrNumber attnum,
				uint16 procnum)
{
	RegProcedure *loc;
	int			nproc;
	int			procindex;

	nproc = irel->rd_indam->amsupport;

	Assert(procnum > 0 && procnum <= (uint16) nproc);

	procindex = (nproc * (attnum - 1)) + (procnum - 1);

	loc = irel->rd_support;

	Assert(loc != NULL);

	return loc[procindex];
}
```

下标公式是 `(nproc * (attnum - 1)) + (procnum - 1)`——**列优先**排布。
`index_getprocinfo`（`src/backend/access/index/indexam.c:index_getprocinfo`）是同一套
下标，但返回已经填好的 `FmgrInfo`，并在首次调用时做 `fmgr_info_cxt`
初始化。它有一段很重要的注释
：

> 返回值指向 relcache 里的缓存数据，**relcache 重建时就会失效**。
> 所以要么立刻用掉那个 callinfo，要么在持有索引锁之后才保存它。

这是写自定义 AM 时最容易踩的一类坑：把 `FmgrInfo` 存到自己的结构里
长期使用，relcache 一失效就变成悬垂指针。

**为什么代价估算要交给 AM 自己算**（`amcostestimate`）：

代价模型需要三个 AM 才知道的数：**读多少索引页、取多少行、索引与堆的
相关性**。B-tree 的相关性靠索引页与堆页的物理位置算；GIN 根本没有
有序的概念，相关性恒为零；BRIN 是块粒度的摘要，相关性又是另一套算法。
通用层算不出这些数，硬算只会得到一个对所有 AM 都错的估价。

于是 `cost_index`（`src/backend/optimizer/path/costsize.c:cost_index`）把定价
权交出去：

```c
// src/backend/optimizer/path/costsize.c:620-631
	/*
	 * Call index-access-method-specific code to estimate the processing cost
	 * for scanning the index, as well as the selectivity of the index (ie,
	 * the fraction of main-table tuples we will have to retrieve) and its
	 * correlation to the main-table tuple order.  We need a cast here because
	 * pathnodes.h uses a weak function type to avoid including amapi.h.
	 */
	amcostestimate = (amcostestimate_function) index->amcostestimate;
	amcostestimate(root, path, loop_count,
				   &indexStartupCost, &indexTotalCost,
				   &indexSelectivity, &indexCorrelation,
				   &index_pages);
```

AM 回给通用层五个数：索引启动代价、索引总代价、选择率、与堆的相关性、
索引页数。**通用层负责把「索引侧代价 + 回表代价 + 过滤代价」加起来，
AM 只负责「索引侧」那一块。** 这是一个清晰的取舍：结构相关的定价交给
结构的主人，跨结构的加法交给通用层。

## 8 索引构建：ambuild 与并发构建

### 13 index_build 与 table_index_build_scan

构建入口在 `src/backend/catalog/index.c:index_build` 的 `index_build`。
它做四件事：决定要不要并行构建、调 `ambuild`、处理 UNLOGGED 的 init fork、
处理 HOT 链断裂。

并行构建的判定在 `src/backend/catalog/index.c:index_build`：

```c
// src/backend/catalog/index.c:3050-3060
	/*
	 * Determine worker process details for parallel CREATE INDEX.  Currently,
	 * only btree, GIN, and BRIN have support for parallel builds.
	 *
	 * Note that planner considers parallel safety for us.
	 */
	if (parallel && IsNormalProcessingMode() &&
		indexRelation->rd_indam->amcanbuildparallel)
		indexInfo->ii_ParallelWorkers =
			plan_create_index_workers(RelationGetRelid(heapRelation),
									  RelationGetRelid(indexRelation));
```

注意这里**没有 `amparallelbuild` 这样的通用回调**。PG 18 的做法是：
`amcanbuildparallel` 只是个**开关**，真正的并行构建逻辑写在 AM 内部
（btree 在 `src/backend/access/nbtree/nbtsort.c:_bt_begin_parallel` 起，
`CreateParallelContext` 建自己的并行上下文）。通用层不参与调度，
只提供 worker 数量。

`ambuild` 被调用的地方（`src/backend/catalog/index.c:index_build`）：

```c
//  src/backend/catalog/index.c:3104-3109
	/*
	 * Call the access method's build procedure
	 */
	stats = indexRelation->rd_indam->ambuild(heapRelation, indexRelation,
											 indexInfo);
	Assert(PointerIsValid(stats));
```

`ambuild` 拿到 heap relation 之后，**自己决定怎么扫堆**。
PG 18 提供的通用入口是 `table_index_build_scan`
（`src/include/access/tableam.h:table_index_build_scan`），它转发给 table AM 的
`index_build_range_scan`，heap 的实现是
`heapam_index_build_range_scan`（`src/backend/access/heap/heapam_handler.c:heapam_index_build_range_scan`）。

这个函数里有一段决定构建语义的注释（`src/backend/access/heap/heapam_handler.c:heapam_index_build_range_scan`）：

> 普通构建用 `SnapshotAny`，因为必须取到所有元组并自己做时间可见性判定
> （得把 RECENTLY_DEAD 的元组也索引进去）；并发构建或 bootstrap 模式下
> 则拿一个普通 MVCC 快照，索引当时活着的行。

这解释了一个现象：`CREATE INDEX` 之后，表里明明已经删掉的行仍然可能
出现在索引里——索引是按「物理上还在」建的，清理要等 VACUUM。

### 14 CREATE INDEX CONCURRENTLY 的两趟流程

`CREATE INDEX CONCURRENTLY` 的骨架在 `src/backend/commands/indexcmds.c:DefineIndex`
的 `DefineIndex` 里，注释在 `src/backend/catalog/index.c` 的
`validate_index` 上方。整条流程拆成下面七步：

```mermaid
flowchart TD
    S1["阶段 0：DefineIndex<br/>indexcmds.c:545<br/>锁 ShareUpdateExclusiveLock<br/>建目录项，标 indisvalid=false indisready=false"]
    S2["阶段 1：COMMIT<br/>indexcmds.c:1666<br/>目录项对外可见，但索引还不可用"]
    S3["阶段 2：WaitForLockers<br/>indexcmds.c:1706<br/>等所有持有写锁的事务退出"]
    S4["阶段 3：index_concurrently_build<br/>indexcmds.c:1730<br/>第二趟：扫 heap 建索引内容<br/>用 MVCC 快照，只索引活着的行"]
    S5["阶段 4：COMMIT + WaitForLockers<br/>indexcmds.c:1753<br/>标 indisready=true"]
    S6["阶段 5：validate_index<br/>indexcmds.c:1776<br/>第三趟：收集索引里的 TID<br/>与 heap 做归并，找漏掉的行补进索引"]
    S7["阶段 6：标 indisvalid=true<br/>索引正式可用"]

    S1 --> S2 --> S3 --> S4 --> S5 --> S6 --> S7
```

拆开看，谁在扫、扫什么：

| 步骤 | 谁在扫 | 扫什么 | 目的 |
| --- | --- | --- | --- |
| 建内容 | `index_concurrently_build` | heap 全表（MVCC 快照） | 把当时活着的行灌进索引 |
| 收 TID | `validate_index` 调 `ambulkdelete` | 索引里的 TID 全集 | 用 bulkdelete 回调收集，**一个都不删** |
| 补漏 | `validate_index` | heap 全表，与 TID 列表归并 | 找出建内容那趟漏掉的行，补插进索引 |

于是**堆被扫了两遍**——这就是源码注释里说的「两次全表扫是个粗暴的策略」。

`validate_index` 的实现（`src/backend/catalog/index.c:validate_index`）用的办法很
巧：先用 `ambulkdelete` 的回调把索引里现有的 TID 全部收集出来
（回调永远说「别删」，见 `src/backend/catalog/index.c:validate_index_callback` 的
`validate_index_callback`），排序，然后扫 heap 做归并，找出「heap 里有
但索引里没有」的 TID，补插进去。

源码注释把这种「暴力两趟全表扫」的取舍讲得很坦白
（`src/backend/catalog/index.c:validate_index` 附近）：

> 做两次全表扫是个粗暴的策略。我们本可以聪明一点，比如把新元组存在表的
> 特殊区域里（甚至把表改成只追加的），但那会带来更多锁问题。

**边界**：`CREATE INDEX CONCURRENTLY` 不能在事务块里跑（它要自己提交
事务），不能对系统目录用（`src/backend/catalog/index.c:index_create` 附近有检查），
临时表上会被强制降级成非并发构建（`src/backend/commands/indexcmds.c:DefineIndex`）。

### 15 并行扫描：另一组回调

并行**查询**（不是并行构建）用的是另外三个回调
（`src/include/access/amapi.h:IndexAmRoutine`）：

- `amestimateparallelscan`——估算共享内存需要多少；
- `aminitparallelscan`——在 leader 进程里初始化 AM 私有的共享内存段；
- `amparallelrescan`——worker 重启扫描时调用。

通用层对应三个 `index_parallelscan_*` 函数
（`src/backend/access/index/indexam.c:index_parallelscan_estimate` / `src/backend/access/index/indexam.c:index_parallelscan_initialize` / `src/backend/access/index/indexam.c:index_parallelrescan`）。
注意这三个是**可选**的：`aminitparallelscan` 为 NULL 时，
`index_parallelscan_initialize()` 明确假设是空操作。
只有 B-tree 实现了它们（`src/backend/access/nbtree/nbtree.c:bthandler`）。

## 9 优化器怎么看到 AM

把前面几节串起来，优化器侧的接触面其实很窄：

1. **relcache 填充 `IndexOptInfo`**（`src/backend/optimizer/util/plancat.c:get_relation_info`）——
   把 `rd_indam` 里优化器关心的字段**拷贝**一份到 `IndexOptInfo`。
   注释说得很清楚：「We copy just the fields we need, not all of rd_indam」。
   优化器不直接碰 `rd_indam`，这是层与层之间的隔离。
2. **路径生成**（`src/backend/optimizer/path/indxpath.c:get_index_paths` 的 `get_index_paths`）——
   用 `amoptionalkey`、`amsearcharray`、`amsearchnulls` 等能力位决定
   索引能不能吃下某个条件。
3. **路径分池**——
   `amhasgettuple` 决定能不能做 Index Scan，`amhasgetbitmap` 决定能不能
   做 Bitmap Index Scan。
4. **定价**（`src/backend/optimizer/path/costsize.c:cost_index`）——
   调 `amcostestimate` 拿索引侧的账，再由通用层加总。

`build_index_paths`（`src/backend/optimizer/path/indxpath.c:build_index_paths`）里有一处
值得看的判断：

> 如果没有条件匹配到第一列，就看 `amoptionalkey`——除非至少有一个索引条件，
> 否则 `amoptionalkey` 为 false 的 AM 不接受这样的扫描。

这是 B-tree 与 GIN 的差别：B-tree 允许「不带条件的全索引扫描」
（`amoptionalkey = true`，`src/backend/access/nbtree/nbtree.c:bthandler`），
而有些 AM 不允许。

## 10 非 B-tree 方法怎么填同一套接口

拿 GIN 举例，对照着看一遍。GIN 的 handler 在
`src/backend/access/gin/ginutil.c:ginhandler`：

```c
// src/backend/access/gin/ginutil.c:68-90
	amroutine->ambuild = ginbuild;
	amroutine->ambuildempty = ginbuildempty;
	amroutine->aminsert = gininsert;
	amroutine->aminsertcleanup = NULL;
	amroutine->ambulkdelete = ginbulkdelete;
	amroutine->amvacuumcleanup = ginvacuumcleanup;
	amroutine->amcanreturn = NULL;
	amroutine->amcostestimate = gincostestimate;
	amroutine->amgettreeheight = NULL;
	amroutine->amoptions = ginoptions;
	amroutine->amproperty = NULL;
	amroutine->ambuildphasename = ginbuildphasename;
	amroutine->amvalidate = ginvalidate;
	amroutine->amadjustmembers = ginadjustmembers;
	amroutine->ambeginscan = ginbeginscan;
	amroutine->amrescan = ginrescan;
	amroutine->amgettuple = NULL;
	amroutine->amgetbitmap = gingetbitmap;
	amroutine->amendscan = ginendscan;
	amroutine->ammarkpos = NULL;
	amroutine->amrestrpos = NULL;
	amroutine->amestimateparallelscan = NULL;
	amroutine->aminitparallelscan = NULL;
```

对照 B-tree（`src/backend/access/nbtree/nbtree.c:bthandler`），差异集中在
几处，每一处都对应一个具体的技术原因：

| 字段 | btree | gin | 原因 |
| --- | --- | --- | --- |
| `amgettuple` | `btgettuple` | `NULL` | GIN 是倒排表，天然批量 |
| `amgetbitmap` | `btgetbitmap` | `gingetbitmap` | 两者都能给位图 |
| `ammarkpos` / `amrestrpos` | 有 | `NULL` | GIN 不支持归并连接 |
| `amcanreturn` | `btcanreturn` | `NULL` | GIN 不支持 Index Only Scan |
| `amcanorder` | `true` | `false` | GIN 无序 |
| `amcanbackward` | `true` | `false` | GIN 无序 |
| `amcanunique` | `true` | `false` | 倒排表做唯一约束代价高 |
| `amgettreeheight` | `btgettreeheight` | `NULL` | B-tree 有树高，GIN 没有 |
| `amestimateparallelscan` 等 | 有 | 全 `NULL` | GIN 不支持并行扫描 |

BRIN 更有代表性（`src/backend/access/brin/brin.c:brinhandler`）：
`amsummarizing = true`——
这条能力位告诉 relcache「这个索引只按块存摘要」，于是 relcache 会把
对应列标成 summarized 属性，PG 18 的「压缩与 summarized」优化就靠它。

GiST（`src/backend/access/gist/gist.c:gisthandler`）与 SP-GiST
（`src/backend/access/spgist/spgutils.c:spghandler`）各自填自己的那一套。
contrib 里的 bloom（`contrib/bloom/blutils.c:blhandler`）则是一个**最小实现**
的例子：`amcanorder`、`amcanbackward`、`amcanunique`、`amcanreturn`
全假，`amgettuple` 置 NULL，只有 `amgetbitmap`。

**自定义 AM 的最小工作量**：填一张 `IndexAmRoutine`，实现
`ambuild` / `ambuildempty` / `aminsert` / `ambulkdelete` / `amvacuumcleanup` /
`ambeginscan` / `amrescan` / `amgetbitmap` / `amendscan` / `amcostestimate` /
`amoptions` / `amvalidate` 这十来个函数，再写一个 handler 返回这张表，
然后 `CREATE ACCESS METHOD`。剩下的（与 heap 打交道、驱动扫描、
接进优化器）都是通用层的活。

## 11 坑点速查表

| 现象 | 根因 | 定位点 | 处理方向 |
| --- | --- | --- | --- |
| 新建的 AM 索引报 "function \"ambeginscan\" is not defined" | handler 表里有空指针 | `src/backend/access/index/indexam.c:CHECK_REL_PROCEDURE` 的 `CHECK_REL_PROCEDURE` | 把对应回调填上；只有 `amgettuple` / `amgetbitmap` / `amcanreturn` / `ammarkpos` 这些允许为空 |
| `CREATE ACCESS METHOD` 报类型不符 | handler 返回类型与 `amtype` 不一致 | `src/backend/commands/amcmds.c:CreateAccessMethod` | handler 的返回类型要与 `amtype` 匹配 |
| 索引扫描返回的行数不对，怀疑可见性 | 可见性判定在 table AM，不在索引 AM | `src/backend/access/heap/heapam_handler.c:heapam_index_fetch_tuple` | 不要在索引侧自己判可见性 |
| 归并连接在非 MVCC 快照下崩溃 | `index_restrpos` 断言要求 MVCC 快照 | `src/backend/access/index/indexam.c:index_restrpos` | 用 MVCC 快照；自定义 AM 也要正确实现 mark/restore |
| GIN 索引用不上 Index Scan | GIN 的 `amgettuple` 是 NULL | `src/backend/access/gin/ginutil.c:ginhandler` | 走 Bitmap Index Scan；这是设计不是 bug |
| 自定义 AM 存了 `FmgrInfo` 之后行为诡异 | relcache 重建后 `rd_supportinfo` 失效 | `src/backend/access/index/indexam.c:index_getprocinfo` | 立刻用掉，或在持有锁后保存 |
| `rd_amcache` 里的数据莫名消失 | relcache 失效会释放并置空 `rd_amcache` | `src/backend/utils/cache/relcache.c:RelationInvalidateRelation` | `rd_amcache` 只能是缓存，重建时要能恢复 |
| `CREATE INDEX` 后索引里有过期行 | 普通构建用 `SnapshotAny`，索引物理上还在的行 | `src/backend/access/heap/heapam_handler.c:heapam_index_build_range_scan` | 靠 VACUUM 清理；`CREATE INDEX CONCURRENTLY` 用 MVCC 快照则不同 |
| `CREATE INDEX CONCURRENTLY` 失败后索引残留在系统目录 | 并发构建失败会留下 `indisvalid=false` 的索引 | `src/backend/catalog/index.c:validate_index` | 手工 `DROP INDEX` |
| 扩展升级后索引行为变了 | handler 函数 OID 变了，`pg_am` 行随之变化 | `src/backend/utils/cache/relcache.c:RelationInitIndexAccessInfo` | handler 属于扩展时，升级会改 OID；relcache 会重建，但要确认扩展版本兼容 |
| 索引扫描计划不走位图 | `amhasgetbitmap` 还要求 table AM 支持位图扫描 | `src/backend/optimizer/util/plancat.c:get_relation_info` | 换 table AM 或接受现状 |

## 12 怎么验证

| 手段 | 命令 / 方法 | 能看到什么 |
| --- | --- | --- |
| 看系统里有哪些 AM | `SELECT amname, amtype, amhandler FROM pg_am ORDER BY 1;` | 注册了哪些方法、handler 是谁 |
| 看某个 AM 的能力 | `SELECT amname, amhandler::regproc FROM pg_am WHERE amname='gin';` | 找到 handler 源码入口 |
| 看某个索引支持哪些能力 | `SELECT pg_indexam_has_property('t_idx'::regclass, 'can_order');` | 走 `amproperty` 回调 |
| 看支持函数编号表 | `SELECT amprocnum, amproc::regproc FROM pg_amproc WHERE amprocfamily = (SELECT oid FROM pg_opfamily WHERE opfname = 'gin_opfamily');` | 支持函数目录 |
| 看扫描走哪种形态 | `EXPLAIN SELECT * FROM t WHERE a = 1;` | `Index Scan` 还是 `Bitmap Index Scan` |
| 观察构建阶段 | `SELECT phase, lockers_total, tuples_done FROM pg_stat_progress_create_index;` | 并发构建的阶段（`waiting for writers before build` / `building index` / `index validation: scanning index`，取值见 `src/backend/catalog/system_views.sql`） |
| 断点 | `gdb -ex 'b index_beginscan_internal' -ex run` | 通用层与 AM 的交界点 |

**复现一个最小的 AM 实验**（在扩展里实现一个最小 AM，然后看它的计划形态）：
拿 `bloom` 举例——`contrib/bloom/blutils.c:blhandler` 的 `blhandler` 里
`amgettuple = NULL`，所以 bloom 索引永远走 Bitmap Index Scan。
`EXPLAIN` 一下就能看到，跟 GIN 一个表现。

**注意**：`EXPLAIN` 里出现 `Index Scan` 还是 `Bitmap Index Scan`，
不只取决于 AM，还取决于**命中行数估计**——行数少走 Index Scan，
行数多走 Bitmap Heap Scan，同一个 B-tree 索引两种计划都可能出现。

## 13 常见误区

**误区一：「索引方法是插件，插进去就能用」。**
`CREATE ACCESS METHOD` 只登记了名字与 handler；真正的接入还需要 opclass
（算子类）、opfamily、访问方法需要的支持函数。一个没有 opclass 的 AM
连索引都建不出来。

**误区二：「`amgettuple` 和 `amgetbitmap` 二选一」。**
B-tree 两者都有，GIN 只有后者。通用层不要求二选一——`amgettuple` 与
`amgetbitmap` 都是可选的（`src/include/access/amapi.h:IndexAmRoutine` 明确写了
`can be NULL`），但至少要有一个，否则索引完全用不了。

**误区三：「索引扫描返回的行由索引方法判可见性」。**
不是。可见性在 table AM 一侧（`src/backend/access/heap/heapam_handler.c:heapam_index_fetch_tuple`）。
索引方法只负责找到「指向哪一行」，不负责「这一行现在看不看得见」。

**误区四：「`IndexAmRoutine` 就是一张普通的函数指针表」。**
它是 `NodeTag` 开头的一个节点结构（`src/include/access/amapi.h:type`），
被 `makeNode` 分配、被 `IsA` 检查、被 `memcpy` 进 relcache 上下文。
这些细节在写扩展时会咬人。

**误区五：「relcache 里的 `rd_indam` 永远有效」。**
它跟 relcache 条目同生共死。relcache 失效重建时 `rd_indam` 会重新生成，
指向旧副本的指针全部作废。

**误区六：「并行构建是通用层在管」。**
PG 18 里通用层只查 `amcanbuildparallel` 这个开关
（`src/backend/catalog/index.c:index_build`），真正的并行协调写在 AM 内部。
`amparallelbuild` 这样的通用回调在 REL_18_7 里并不存在。

**误区七：「代价估算是通用层算的」。**
通用层只加总；索引侧那笔账是 `amcostestimate` 自己算的
（`src/backend/optimizer/path/costsize.c:cost_index`）。

## 14 反模式

- **在索引方法里自己实现可见性判定**。既容易错，又和 table AM 的判定
  重复，结果是同一行在不同路径下可见性不一致。
- **在 AM 里长期持有 `FmgrInfo` 指针**。relcache 一重建就是悬垂指针。
- **把 `rd_amcache` 当成可靠的状态存储**。它是缓存，relcache 失效即清空，
  恢复逻辑必须幂等。
- **用 `Index Only Scan` 的假设去设计新 AM**。`amcanreturn` 为 NULL 时
  执行器会退化成普通 Index Scan，多一次回表。
- **以为填满 `IndexAmRoutine` 就万事大吉**。真正难的是 opclass 与支持函数
  ——`amvalidate`（`src/backend/access/index/amapi.c:amvalidate`）会检查 opclass
  的定义是否与 AM 的能力一致。

## 15 源码引用索引

| 主题 | 文件:行号 | 说明 |
| --- | --- | --- |
| AM 系统表 | `src/include/catalog/pg_am.h:CATALOG` | `pg_am` 定义 |
| AM 类型常量 | `src/include/catalog/pg_am.h:AMTYPE_INDEX` | `AMTYPE_INDEX` / `AMTYPE_TABLE` |
| 注册 AM | `src/backend/commands/amcmds.c:CreateAccessMethod` | `CreateAccessMethod()` |
| 取 handler | `src/backend/access/index/amapi.c:GetIndexAmRoutine` | `GetIndexAmRoutine()` |
| 按 AM OID 取 | `src/backend/access/index/amapi.c:GetIndexAmRoutineByAmId` | `GetIndexAmRoutineByAmId()` |
| opclass 校验 | `src/backend/access/index/amapi.c:amvalidate` | `amvalidate()` SQL 入口 |
| handler 结构体 | `src/include/access/amapi.h:IndexAmRoutine` | `IndexAmRoutine` |
| 回调字段表 | 同上 | 函数指针分组 |
| 能力位 | `src/include/access/amapi.h:amstrategies` | `amstrategies` 起的一组 |
| relcache 建表 | `src/backend/utils/cache/relcache.c:InitIndexAmRoutine` | `InitIndexAmRoutine()` |
| relcache 取 handler | `src/backend/utils/cache/relcache.c:RelationInitIndexAccessInfo` | `rd_amhandler` 赋值 |
| relcache 上下文 | 同上 | `rd_indexcxt` 创建 |
| 关系字段 | `src/include/utils/rel.h:rd_indam` | `rd_indam` |
| AM 私有缓存 | `src/include/utils/rel.h:rd_amcache` | `rd_amcache` |
| 打开索引 | `src/backend/access/index/indexam.c:index_open` | `index_open()` |
| 插入条目 | `src/backend/access/index/indexam.c:index_insert` | `index_insert()` |
| 扫描入口 | `src/backend/access/index/indexam.c:index_beginscan` | `index_beginscan()` |
| 扫描公共体 | `src/backend/access/index/indexam.c:index_beginscan_internal` | `index_beginscan_internal()` |
| 重扫 | `src/backend/access/index/indexam.c:index_rescan` | `index_rescan()` |
| 结束扫描 | `src/backend/access/index/indexam.c:index_endscan` | `index_endscan()` |
| 定位恢复 | `src/backend/access/index/indexam.c:index_restrpos` | `index_restrpos()`，MVCC 断言 |
| 取下一 TID | `src/backend/access/index/indexam.c:index_getnext_tid` | `index_getnext_tid()` |
| 回表取行 | `src/backend/access/index/indexam.c:index_fetch_heap` | `index_fetch_heap()` |
| 取下一行 | `src/backend/access/index/indexam.c:index_getnext_slot` | `index_getnext_slot()` |
| 取位图 | `src/backend/access/index/indexam.c:index_getbitmap` | `index_getbitmap()` |
| 批量删除 | `src/backend/access/index/indexam.c:index_bulk_delete` | `index_bulk_delete()` |
| 支持函数 OID | `src/backend/access/index/indexam.c:index_getprocid` | `index_getprocid()` |
| 支持函数 fmgr | `src/backend/access/index/indexam.c:index_getprocinfo` | `index_getprocinfo()` |
| opclass 选项 | `src/backend/access/index/indexam.c:index_opclass_options` | `index_opclass_options()` |
| 扫描描述符分配 | `src/backend/access/index/genam.c:RelationGetIndexScan` | `RelationGetIndexScan()` |
| 扫描描述符释放 | `src/backend/access/index/genam.c:IndexScanEnd` | `IndexScanEnd()` |
| 扫描描述结构 | `src/include/access/relscan.h:IndexScanDescData` | `IndexScanDescData` |
| AM 私有状态 | `src/include/access/relscan.h:opaque` | `opaque` |
| 扫描键结构 | `src/include/access/skey.h:ScanKeyData` | `ScanKeyData` |
| 扫描键标志 | `src/include/access/skey.h:SK_ISNULL` | `SK_ISNULL` 等 |
| 索引元组 | `src/include/access/itup.h:IndexTupleData` | `IndexTupleData` |
| 构建结果 | `src/include/access/genam.h:IndexBuildResult` | `IndexBuildResult` |
| VACUUM 输入 | `src/include/access/genam.h:IndexVacuumInfo` | `IndexVacuumInfo` |
| 唯一性检查模式 | `src/include/access/genam.h:IndexUniqueCheck` | `IndexUniqueCheck` |
| heap 侧取行 | `src/backend/access/heap/heapam_handler.c:heapam_index_fetch_tuple` | `heapam_index_fetch_tuple()` |
| 构建期扫表 | `src/backend/access/heap/heapam_handler.c:heapam_index_build_range_scan` | `heapam_index_build_range_scan()` |
| 表侧可见性回调 | `src/include/access/tableam.h:tuple_satisfies_snapshot` | `tuple_satisfies_snapshot` |
| 构建扫表入口 | `src/include/access/tableam.h:table_index_build_scan` | `table_index_build_scan()` |
| 建索引 | `src/backend/catalog/index.c:index_build` | `index_build()` |
| 并行构建开关 | 同上 | `amcanbuildparallel` |
| 调用 ambuild | 同上 | `rd_indam->ambuild()` |
| 并发构建 | `src/backend/catalog/index.c:index_concurrently_build` | `index_concurrently_build()` |
| 并发校验 | `src/backend/catalog/index.c:validate_index` | `validate_index()` |
| 定义索引 | `src/backend/commands/indexcmds.c:DefineIndex` | `DefineIndex()` |
| 并发建索引流程 | 同上 | `WaitForLockers()` |
| 优化器读能力 | `src/backend/optimizer/util/plancat.c:get_relation_info` | `amhasgettuple` / `amhasgetbitmap` |
| 索引路径 | `src/backend/optimizer/path/indxpath.c:get_index_paths` | `get_index_paths()` |
| 路径分池 | 同上 | 按能力位分流 |
| 代价委托 | `src/backend/optimizer/path/costsize.c:cost_index` | `amcostestimate` 调用 |
| btree handler | `src/backend/access/nbtree/nbtree.c:bthandler` | `bthandler()` |
| gin handler | `src/backend/access/gin/ginutil.c:ginhandler` | `ginhandler()` |
| brin handler | `src/backend/access/brin/brin.c:brinhandler` | `brinhandler()` |
| bloom handler | `contrib/bloom/blutils.c:blhandler` | `blhandler()` |
| 支持函数目录 | `src/include/catalog/pg_amproc.h:CATALOG` | `pg_amproc` 定义 |

## 16 核心机制总结

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| 索引方法怎么注册 | `pg_am` 一行：`amname` / `amhandler` / `amtype` | `pg_am.h:CATALOG`、`amcmds.c:CreateAccessMethod` |
| handler 是什么 | 一个返回 `IndexAmRoutine` 的 C 函数 | `amapi.c:GetIndexAmRoutine` |
| 通用层怎么拿到接口表 | relcache 调 handler，副本放进 `rd_indam` | `relcache.c:InitIndexAmRoutine`、`rel.h:rd_indam` |
| 接口表长什么样 | 能力位 + 函数指针，函数指针分四组 | `amapi.h:IndexAmRoutine` |
| 扫描怎么驱动 | beginscan → rescan → getnext → endscan | `indexam.c:index_beginscan` / `indexam.c:index_rescan` / `indexam.c:index_getnext_slot` / `indexam.c:index_endscan` |
| 谓词怎么下推 | `ScanKey`：策略号 + 比较函数 + 参数 | `skey.h:ScanKeyData` |
| AM 在扫描里负责什么 | 只交出 TID（以及可选的 `xs_recheck`） | `indexam.c:index_getnext_tid` |
| 通用层在扫描里负责什么 | 沿 HOT 链找可见行、更新统计、kill 死条目 | `indexam.c:index_fetch_heap` |
| 可见性归谁 | table AM（heap 的 `index_fetch_tuple`） | `heapam_handler.c:heapam_index_fetch_tuple` |
| 为什么 GIN 只能用位图 | 它的 `amgettuple` 是 NULL | `ginutil.c:ginhandler` |
| 优化器怎么知道 | `IndexOptInfo` 上的 `amhasgettuple` / `amhasgetbitmap` | `plancat.c:get_relation_info`、`indxpath.c:get_index_paths` |
| 代价归谁算 | 索引侧归 AM（`amcostestimate`），加总归通用层 | `costsize.c:cost_index` |
| 支持函数放哪 | `pg_amproc`，编号只在 opfamily 内有意义 | `pg_amproc.h:CATALOG` |
| 索引怎么建 | `index_build` → `ambuild` → AM 调 `table_index_build_scan` | `index.c:index_build`、`tableam.h:table_index_build_scan` |
| 并发建索引几趟 | 目录 → 建内容 → 校验补漏 → 标 valid | `indexcmds.c:DefineIndex`、`index.c:validate_index` |
| 并行构建谁调度 | 通用层只给 worker 数，AM 内部自己并行 | `index_build` |

## 17 同系列前后文

- 上一篇：[优化器：从 Query 到 Plan](../../L11-optimizer/learning-path/18-optimizer-cost-model.md)
  —— 计划里的索引路径怎么被生成 —— 索引通用层与扫描接口。
- 下一篇：[B-Tree 索引](../../L06-access-index/learning-path/07-btree-index.md)
  —— 通用层讲完，看 B-tree 自己怎么实现。
- 延伸：[PostgreSQL 核心特性全景](../../L06-access-index/postgresql-core-features/index.md)
  —— 12 大特性的设计动因与实现原理总览。

## 18 参考资料

- PostgreSQL 官方文档：
  [Chapter 11. Indexes](https://www.postgresql.org/docs/18/indexes.html)、
  [CREATE ACCESS METHOD](https://www.postgresql.org/docs/18/sql-createaccessmethod.html)、
  [CREATE OPERATOR CLASS](https://www.postgresql.org/docs/18/sql-createoperatorclass.html)
- 源码树：REL_18_7（`/work/ai/cwork/postgres-rel18_7`）
- 扩展 AM 的最小实现样例：`contrib/bloom/`
- 官方文档给的是**行为契约**；想知道「通用层到底替我做了什么」，
  得回到 `src/backend/access/index/indexam.c` 逐个 `index_` 开头的函数看一遍。
