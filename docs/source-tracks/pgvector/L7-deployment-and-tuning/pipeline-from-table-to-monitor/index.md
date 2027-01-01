---
description: "一条向量检索链路怎么落地？本文讲清建表与灌数据的顺序、索引什么时候建、过滤为什么只能放在扫描之后、迭代扫描的两个终止条件、分区与多租户隔离、vacuum 的代价，以及监控要看哪几个数。"
---

# 从建表到监控：一条向量检索链路的落地

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 深挖文。讲一条向量检索链路从建表到监控的完整落地：距离算子与 opclass 的配对、维度写在 typmod 里、`STORAGE PLAIN` 的取舍、为什么先灌数据后建索引、IVFFlat 在数据不足时建的 NOTICE 警告（`ivfbuild.c` 的采样数公式）；查询形态上重点讲**过滤为什么只能放在扫描之后**（`ExecScan` 在索引 AM 返回元组之后才施加 qual）、10% 过滤配 `ef_search = 40` 的算术、迭代扫描的两个终止条件（`hnswscan.c`）、`relaxed_order` 配 materialized CTE、距离过滤为什么放 CTE 外、部分索引、多租户隔离与 vacuum 代价。pgvector 侧行号锚定 `v0.8.7-147-g11d2b80`（`11d2b80`），PostgreSQL 侧锚定 `pa_decode`（`a67dadcc661`）。 | 2026-12-04 |

> 本文是「pgvector 源码内核」合集 L7 系列的第一篇。同系列下一篇：
> [召回率与延迟怎么量怎么调](./../measuring-and-tuning-recall/index.md)
>
> 读完之后你应该能回答：
> 1. 为什么 `WHERE category_id = 123` 只能等索引扫完再过滤？代价有多大？
> 2. 迭代扫描在什么条件下会停？两个终止条件分别管什么？
> 3. 什么时候该建 IVFFlat、什么时候该建 HNSW？建索引的时机为什么重要？
> 4. 多租户场景下，共用一个 ANN 索引会发生什么？

本文所有 pgvector 侧行号基于 `/Users/growduduan/cwork/pgvector`，
`git describe` = `v0.8.7-147-g11d2b80`，HEAD = `11d2b80`。
PostgreSQL 侧行号基于 `/Users/growduduan/cwork/postgres`，分支 `pa_decode`。

> **本文不讨论**：HNSW 与 IVFFlat 的内部算法（L3 / L4）、
> 扩展怎么升级与运维细节（L5）、为什么 PostgreSQL 原生接不住向量检索（L6）；
> 召回率怎么算、参数怎么调（L7 第二篇）。
> 这里只回答一件事：**一条链路怎么搭起来，每个决定背后是什么。**

## 13.1 三个必须先定下来的事

### 13.1.1 距离算子决定 opclass，两者是配对的

`CREATE INDEX` 时写的 opclass 名字，绑死了这个索引按**哪种距离**排序。

| 距离 | opclass（`vector`） | 算子 |
| --- | --- | --- |
| L2 | `vector_l2_ops` | `<->` |
| 负内积 | `vector_ip_ops` | `<#>` |
| 余弦 | `vector_cosine_ops` | `<=>` |
| L1 | `vector_l1_ops` | `<+>` |

配错了会怎样？规划器**不会报错**——它只是发现 `ORDER BY` 里用的算子
和索引 opclass 里登记的算子不是一个，就不用这个索引。

源码里的证据在 `src/ivfflat.c:ivfflatcostestimate`：

```c
	/* Never use index without order */
	if (path->indexorderbys == NIL)
	{
		*indexStartupCost = get_float8_infinity();
		*indexTotalCost = get_float8_infinity();
```

HNSW 那边是一模一样的写法（`src/hnsw.c:hnswcostestimate`）。

注意 `path->indexorderbys` —— **索引只服务于 ORDER BY**。
没有 ORDER BY 的相似度查询，它一律不参与。

所以「距离算子」和「opclass」必须成对出现在同一个查询里：

```sql
SELECT id FROM items
ORDER BY embedding <-> '[1,2,3]'
LIMIT 10;
```

这里 `<->` 和 `vector_l2_ops` 是一对。如果你把索引建成了
`vector_cosine_ops`，却写 `ORDER BY embedding <-> ...`，
规划器会退回顺序扫描——`EXPLAIN` 里一眼能看出来。

### 13.1.2 维度写在 typmod 里

```sql
CREATE TABLE items (
  id bigserial PRIMARY KEY,
  embedding vector(3) NOT NULL
);
```

`vector(3)` 里的 3 是**类型修饰符**，不是约束。它决定了两件事：

1. 输入时维度不对就报错，而不是悄悄存进去；
2. 索引里每个元素的维度是固定的，扫描时可以直接按固定步长走。

`vector`（不带维度）是另一种类型修饰符：接受任意维度，
但**建不了索引**——索引要求固定维度。

这条约束写在 pgvector 的索引构建里（`src/hnswbuild.c:InitBuildState`）：

```c
	/* Require column to have dimensions to be indexed */
	if (buildstate->dimensions < 1)
		ereport(ERROR,
				(errcode(ERRCODE_INVALID_PARAMETER_VALUE),
				 errmsg("column does not have dimensions")));
```

`buildstate->dimensions` 直接取自索引列的 `atttypmod`
（`src/hnswbuild.c:InitBuildState`），而索引列的 typmod 是建索引时从表列抄来的。
没有 `(3)`，typmod 就是 -1，这里直接报错。

IVFFlat 那边有一句一模一样的话（`src/ivfbuild.c:InitBuildState`）。

L1 那篇讲过 `Vector` 结构体里 `dim` 是 `int16`（`src/vector.h:Vector`），
16000 维的上限就是 `int16` 装得下的。

### 13.1.3 类型选 `vector` 还是 `halfvec`

| 类型 | 元素 | 1536 维大小 |
| --- | --- | --- |
| `vector` | float4 | 6 KB |
| `halfvec` | float16 | 3 KB |

`halfvec` 省一半内存，代价是精度——L1 讲过它有三条编译期路径
（`_Float16` / `uint16` / F16C 硬件转换）。

**决策点在于「索引要常驻内存吗」**：数据量大到索引放不下内存时，
`halfvec` 减半往往比调参数管用。量化那一章在 L7 第二篇展开。

## 13.2 建表：`STORAGE PLAIN` 换来的东西

```sql
CREATE TABLE items (embedding halfvec(3) STORAGE PLAIN);
```

PostgreSQL 的列存储有四种：`PLAIN` / `EXTENDED` / `EXTERNAL` / `MAIN`。
默认的 `EXTENDED` 允许压缩、也允许把值挪到 TOAST 表里。

`PLAIN` 的意思是：**不许压缩，不许外置**。

对向量列来说，这一步换来三样：

1. **值永远在主表的行里**，读的时候不用去 TOAST 表再取一次；
2. **不会被压缩**——浮点数组压缩率低，压缩只白花 CPU；
3. **行大小可预测**，页内能放多少条心里有数。

代价是大向量会撑爆页：1536 维的 `float4` 是 6 KB，
一个 8 KB 的页最多放一条。这也是为什么大表要分区（13.6）。

## 13.3 灌数据：先灌，后建索引

顺序反了会差出好几倍。原因是索引构建是**随机写**：
HNSW 插入一条要往多个图节点的邻居列表里插反向指针，
IVFFlat 插入一条要算它属于哪个列表。

### 13.3.1 用 COPY，不用 INSERT

```sql
COPY items (embedding) FROM STDIN WITH (FORMAT BINARY);
```

逐条 INSERT 的开销在于每条都要走一遍完整的 WAL 记录与索引维护逻辑。
批量 COPY 把这个开销摊薄了。

### 13.3.2 索引建在数据之后

如果索引已经存在，每插一条都要维护它。把索引建在数据灌完之后，
构建是一次性的批量工作，比边插边维护便宜。

**但 IVFFlat 有一个例外：它必须有数据才能建。**

## 13.4 建索引：两种索引，两种时机

### 13.4.1 IVFFlat 的采样与「数据太少」的警告

IVFFlat 建索引时先做 k-means，而 k-means 需要样本。
`src/ivfbuild.c:ComputeCenters`：

```c
		/* Target 50 samples per list, with at least 10000 samples */
		/* The number of samples has a large effect on index build time */
		numSamples = buildstate->lists * 50;
		if (numSamples < 10000)
			numSamples = 10000;

		/* Save memory since will not have more than max tuples */
		numSamples = Max(Min(numSamples, maxTuples), 1);
```

采样数是 `lists × 50`，下限 10000，上限是表里最多能有多少条。

采样数不够时，pgvector 会**主动发一条 NOTICE**（`src/ivfbuild.c:ComputeCenters`）：

```c
		if (buildstate->samples->length < buildstate->lists)
		{
			ereport(NOTICE,
					(errmsg("ivfflat index created with little data"),
					 errdetail("This will cause low recall."),
					 errhint("Drop the index until the table has more data.")));
```

三个层次的信息：说了发生了什么、说了后果（召回率低）、
给了动作（把索引删掉，等表里有数据再建）。

**这就是「建索引时机」的第一条硬规则：IVFFlat 等表里有数据了再建。**

HNSW 没有这个问题——它不需要训练，空表也能建。
README 里那句「an index can be created without any data in the table
since there isn't a training step like IVFFlat」说的就是这件事。

### 13.4.2 生产环境用 CONCURRENTLY

```sql
CREATE INDEX CONCURRENTLY ON items USING hnsw (embedding vector_l2_ops);
```

`CONCURRENTLY` 不锁表写入，代价是它**不能在事务块里跑**，
而且失败会留下一个 INVALID 的索引需要手工清理。

### 13.4.3 建哪种

| | HNSW | IVFFlat |
| --- | --- | --- |
| 索引体积 | 大 | 小 |
| 构建时间 | 慢 | 快 |
| 查询速度 | 快 | 慢 |
| 需要预热数据 | 否 | **是** |
| 参数 | `ef_search`（查询期）、`ef_construction` / `m`（建索引期） | `probes`（查询期）、`lists`（建索引期） |

数据量小、或者数据是持续流式进来的，选 HNSW——
它不需要训练，插入即用。

数据量大且稳定，先灌数据再建 IVFFlat——
构建快、内存小，查询时用 `probes` 换召回。

## 13.5 查询形态：过滤只能放在扫描之后

这是整条链路里最容易踩的坑，也是这一章最该记住的一段。

### 13.5.1 为什么是「之后」

考虑这条查询：

```sql
SELECT * FROM items
WHERE category_id = 123
ORDER BY embedding <-> '[3,1,2]'
LIMIT 5;
```

`category_id = 123` 能进索引吗？进不了——pgvector 的索引里只存了向量，
没有 `category_id`。

那它去哪了？成了**堆层过滤条件（heap qual）**。

执行器的分工是这样的。`src/backend/executor/nodeIndexscan.c:IndexNext`
从索引 AM 取一条元组：

```c
	while (index_getnext_slot(scandesc, direction, slot))
	{
		CHECK_FOR_INTERRUPTS();

		/*
		 * If the index was lossy, we have to recheck the index quals using
		 * the fetched tuple.
		 */
		if (scandesc->xs_recheck)
		{
			econtext->ecxt_scantuple = slot;
			if (!ExecQualAndReset(node->indexqualorig, econtext))
			{
				/* Fails recheck, so drop it and loop back for another */
				InstrCountFiltered2(node, 1);
				continue;
			}
		}

		return slot;
	}
```

注意这里重检的只有 `indexqualorig`——**索引条件**。
`category_id = 123` 不在里面。

真正的过滤在上一层。`src/backend/executor/execScan.c:ExecScan` 里，
注释写得很清楚：

```c
 * The access method returns the next tuple and ExecScan() is
 * responsible for checking the tuple returned against the qual-clause.
```

代码在 `execScan.c:ExecScan`：

```c
		if (qual == NULL || ExecQual(qual, econtext))
```

**顺序是：索引 AM 吐一条 → 执行器检查它满不满足 WHERE → 不满足就丢掉，
再向索引要下一条。**

所以索引扫描会一直跑，直到攒够 5 条**满足条件**的行。

### 13.5.2 那个算术

HNSW 的 `ef_search` 决定候选队列的大小。默认值是 40
（`src/hnsw.h:HNSW_DEFAULT_EF_SEARCH`：`HNSW_DEFAULT_EF_SEARCH 40`）。

pgvector 的 README 把这件事说得最直接：

> With approximate indexes, filtering is applied *after* the index is scanned.
> If a condition matches 10% of rows, with HNSW and the default `hnsw.ef_search`
> of 40, only 4 rows will match on average.

**10% 的过滤条件 + `ef_search = 40` → 平均只命中 4 行。**

要 10 行，就得扫到约 100 条候选。而 `ef_search = 40` 的队列
在很多情况下根本给不出 100 条候选——**结果条数会少于 LIMIT 的值**。

### 13.5.3 迭代扫描：自动多扫一点

0.8.0 之后 pgvector 有了解法：迭代扫描（iterative scan）。
它让索引在结果不够时**自动多扫**，直到凑够行数或撞上终止条件。

```sql
SET hnsw.iterative_scan = strict_order;
```

两个终止条件在 `src/hnswscan.c:hnswgettuple`：

```c
			if (so->tuples >= hnsw_max_scan_tuples || MemoryContextMemAllocated(so->tmpCtx, false) > so->maxMemory)
```

- `so->tuples >= hnsw_max_scan_tuples` —— 访问的元组数上限，默认 20000
  （`src/hnsw.c:HnswInit`）；
- 内存上限 `so->maxMemory`，在 `src/hnswscan.c:hnswbeginscan` 算出来：

```c
	maxMemory = (double) work_mem * hnsw_scan_mem_multiplier * 1024.0 + 256;
```

默认 `hnsw.scan_mem_multiplier = 1`，所以就是 `work_mem` 的大小再加 256 KB。

**两个条件是「够了就停」与「不能撑爆内存」的平衡。**
`hnsw.max_scan_tuples` 调不大的时候，可以调 `hnsw.scan_mem_multiplier`。

IVFFlat 那边只有一个终止条件：`ivfflat.max_probes`，
默认是 `IVFFLAT_MAX_LISTS`（32768，`src/ivfflat.h:IVFFLAT_MAX_LISTS`）。

### 13.5.4 `relaxed_order` 与 materialized CTE

两种迭代扫描模式的区别在 L3 讲过：

- `strict_order` —— 保证严格按距离排序；
- `relaxed_order` —— 批次之间不保证顺序，但召回更好。

用 `relaxed_order` 时，如果下游需要严格有序，pgvector 的 README 给了写法：

```sql
WITH relaxed_results AS MATERIALIZED (
    SELECT id, embedding <-> '[1,2,3]' AS distance
    FROM items WHERE category_id = 123
    ORDER BY distance LIMIT 5
)
SELECT * FROM relaxed_results ORDER BY distance + 0;
```

**`+ 0` 是 PostgreSQL 17+ 才需要的。** 它是个障眼法：
给排序列加一个常量运算，让规划器不再认得它原来的表达式，
从而强制走一次显式排序。

### 13.5.5 距离过滤为什么放 CTE 外

```sql
WITH nearest_results AS MATERIALIZED (
    SELECT id, embedding <-> '[1,2,3]' AS distance FROM items ORDER BY distance LIMIT 5
) SELECT * FROM nearest_results WHERE distance < 5 ORDER BY distance;
```

README 特别注明：**其它过滤条件要放在 CTE 里面，只有距离过滤放外面。**

原因是执行器的一个已知行为：`ORDER BY` 上带了距离算子时，
规划器可能把 `WHERE distance < 5` 也当成「索引条件」推给索引，
而 ANN 索引没法在扫描过程中高效地判断距离阈值——
于是这个条件要么被忽略，要么让索引扫描提前终止。

**把距离过滤放在 CTE 外，它就变成一次普通的堆层过滤，
在 5 条结果上判断，成本可以忽略。**

### 13.5.6 部分索引：把过滤条件下推到索引里

如果过滤条件只有少数几个取值，可以直接建部分索引：

```sql
CREATE INDEX ON items USING hnsw (embedding vector_l2_ops) WHERE (category_id = 123);
```

这时 `category_id = 123` 就是索引条件而不是堆层过滤，
扫描出来的每一行都满足条件，post-filtering 的问题从根上消失。

代价是每个取值要一个索引。

## 13.6 分区与多租户

### 13.6.1 过滤列先建普通索引

如果过滤条件命中比例很低（百分之一以下），
**精确索引往往比 ANN 索引更快**——扫几十行比走图便宜。

```sql
CREATE INDEX ON items (category_id);
```

README 说的就是这个意思：「Exact indexes work well for conditions that
match a low percentage of rows. Otherwise, approximate indexes can work better.」

### 13.6.2 多租户：共用索引会互相影响

README 有一段专门讲这个：

> For applications with multiple tenants, sharing an approximate index between
> tenants means vectors from one tenant can affect recall (and speed) for other tenants.

原因是 HNSW 的图是**全体数据一起建的**。
租户 A 的数据多了，图的形状就变了，租户 B 的查询就得穿过更多不属于它的节点。

两种隔离办法：

```sql
-- 办法一：列表分区
CREATE TABLE items (customer_id int, embedding vector(3)) PARTITION BY LIST(customer_id);

-- 办法二：分表
```

分区还有一层好处：每个租户一个分区，可以对单个分区做
`REINDEX` 或 `VACUUM`，不用动整张表。

### 13.6.3 按取值数量选策略

| 过滤条件的取值个数 | 建议 |
| --- | --- |
| 1~几个 | 部分索引 |
| 几个到几十 | 部分索引或分区 |
| 很多 | 分区 |

## 13.7 vacuum 的代价

HNSW 索引的 vacuum 比普通索引贵。pgvector 的 README 给了加速办法：

```sql
REINDEX INDEX CONCURRENTLY index_name;
VACUUM table_name;
```

**先重建索引再 vacuum。** 原因是 HNSW 的 vacuum 要逐点修图
（L3 讲过那五遍流程：RemoveHeapTids / RepairGraph / RepairDeleting /
ConfirmRepaired / MarkDeleted），死点越多，修图越慢。

重建一遍索引等于把死点一次性清空，后面的 vacuum 就没活可干了。

## 13.8 监控看哪几个数

| 看什么 | 用什么 |
| --- | --- |
| 慢查询 | `pg_stat_statements` |
| 索引扫描次数与耗时 | `pg_stat_user_indexes` |
| 过滤掉了多少行 | `EXPLAIN (ANALYZE, BUFFERS)` |
| 召回率 | 见 L7 第二篇 |

`EXPLAIN (ANALYZE, BUFFERS)` 是最直接的一件工具：

```sql
EXPLAIN (ANALYZE, BUFFERS) SELECT * FROM items ORDER BY embedding <-> '[3,1,2]' LIMIT 5;
```

要盯三个数：

1. **有没有用上索引**——`Index Scan` 还是 `Seq Scan`；
2. **`Rows Removed by Filter`**——这就是 post-filtering 丢掉的行数，
   它直接告诉你过滤有多贵；
3. **`Buffers: shared hit/read`**——索引有没有真的在内存里。

## 13.9 小结

这一章的决策清单：

1. **距离算子与 opclass 必须成对**，配错了规划器会退回顺序扫描；
2. **没有 ORDER BY 就不会用 ANN 索引**（`src/hnsw.c:hnswcostestimate`、`src/ivfflat.c:ivfflatcostestimate`）；
3. **`STORAGE PLAIN`** 换掉 TOAST 与压缩的开销；
4. **先灌数据，后建索引**；IVFFlat 尤其如此，数据不足时它会发 NOTICE 警告；
5. **过滤在扫描之后施加**（`execScan.c:ExecScan`），10% 过滤配 `ef_search = 40`
   平均只命中 4 行；
6. **迭代扫描**能在结果不够时自动多扫，受 `hnsw.max_scan_tuples` 与
   `work_mem × hnsw.scan_mem_multiplier` 两个条件约束；
7. **距离过滤放 CTE 外**，其它过滤放 CTE 里；
8. **过滤取值少用部分索引**，取值多用分区；多租户场景务必隔离；
9. **HNSW 的 vacuum 先 REINDEX 再 VACUUM**。

召回率怎么量、参数怎么调，是 L7 第二篇的事。
