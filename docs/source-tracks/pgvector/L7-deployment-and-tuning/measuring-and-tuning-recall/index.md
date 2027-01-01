---
description: "召回率怎么量、延迟怎么量、参数怎么调？本文定义 recall@k 并给出两种拿到精确答案的办法，再讲 ef_search、ef_construction、m、lists、probes 各自的调参因果链与 ef_construction ≥ 2 × m 的硬约束，最后给出量化取舍与一条能跑的调参循环。"
---

# 召回率与延迟怎么量怎么调

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 深挖文。讲向量检索最实在的两件事怎么落地：**召回率怎么量**——recall@k 的定义、两种拿到「精确答案」的办法（`enable_indexscan = off` 与 IVFFlat `probes = lists`）、一条能直接跑的对比 SQL；**参数怎么调**——HNSW 的 `ef_search`（查询期）与 `ef_construction` / `m`（建索引期）、IVFFlat 的 `lists`（建索引期）与 `probes`（查询期），以及 `ivfflatcostestimate` 里的 `ratio = probes / lists` 怎么把参数变成规划器眼里的代价；再加二进制量化的取舍（`binary_quantize` 的 32 倍压缩与重排）、五个常见错误与一条可复跑的调参循环。pgvector 侧行号锚定 `v0.8.7-147-g11d2b80`（`11d2b80`）。 | 2026-12-04 |

> 本文是「pgvector 源码内核」合集 L7 系列的第二篇。同系列上一篇：
> [从建表到监控：一条向量检索链路的落地](./../pipeline-from-table-to-monitor/index.md)
>
> 读完之后你应该能回答：
> 1. 召回率里的「标准答案」从哪来？为什么不能拿「ANN 再跑一次」当标准？
> 2. `ef_search` 与 `ef_construction` 分别在什么时候生效？动一个会牵动什么？
> 3. `lists` 与 `probes` 的关系是什么？为什么 README 建议从 `sqrt(lists)` 起步？
> 4. 规划器是**怎么**知道 `probes` 调大有多贵的？

本文所有 pgvector 侧行号基于 `/Users/growduduan/cwork/pgvector`，
`git describe` = `v0.8.7-147-g11d2b80`，HEAD = `11d2b80`。

> **本文不讨论**：两种索引的内部算法（L3 / L4）、SQL 表面与升级（L5）、
> 为什么 PostgreSQL 原生接不住向量检索（L6）、
> 建表灌数据与过滤条件的放置（L7 第一篇）。
> 这里只回答一件事：**怎么知道现在好不好，以及怎么把它调好。**

## 14.1 先把「召回率」定义清楚

不定义清楚，调参就没有目标。

向量检索的召回率是这么定义的：

> **recall@k** = ANN 检索返回的前 k 条里，有多少条与**精确**检索的前 k 条重合。

分母是 k，分子是两个集合的交集大小。

### 14.1.1 「精确答案」必须是真答案

这里的「精确」指的是**全表扫描 + 完整排序**的结果。
不是「ANN 再跑一次」——那只是另一个近似值，拿它当标准，
量出来的就不是召回率，是两次近似之间的偏差。

pgvector 的 README 给了取得精确答案的办法（README 的 Monitoring 一节）：

```sql
BEGIN;
SET LOCAL enable_indexscan = off; -- use exact search
SELECT ...
COMMIT;
```

`enable_indexscan = off` 让规划器不能走索引扫描，
于是只能顺序扫描加完整排序——那就是精确答案。

`SET LOCAL` 把这个设置限制在当前事务里，事务一结束就恢复，
不会污染别的连接。**这是量召回率时必须用 `LOCAL` 的原因。**

### 14.1.2 另一个办法：IVFFlat 把 `probes` 拉满

IVFFlat 有一个特殊性质：把 `probes` 设成 `lists`，就等于扫全部列表。

README 写得很直接：

> A higher value provides better recall at the cost of speed, and it can be set
> to the number of lists for exact nearest neighbor search (at which point the
> planner won't use the index)

括号里那句是关键。**`probes = lists` 时规划器干脆不用索引了。**

为什么？`src/ivfflat.c:ivfflatcostestimate`：

```c
	/* Get the ratio of lists that we need to visit */
	ratio = ((double) ivfflat_probes) / lists;
	if (ratio > 1.0)
		ratio = 1.0;
```

`ratio` 封顶在 1.0，接着 `src/ivfflat.c:ivfflatcostestimate`：

```c
	/* Startup cost is cost before returning the first row */
	costs.indexStartupCost += (costs.indexTotalCost - costs.indexStartupCost) * ratio;
```

`ratio = 1.0` 时，启动成本等于整个索引扫完的成本——
比顺序扫描贵，规划器自然改用顺序扫描。

**换句话说：`probes = lists` 不是「用索引算出精确答案」，
而是「规划器算出用索引不划算，改用精确扫描」。**

两种办法都能拿到标准答案，`enable_indexscan = off` 更通用
（HNSW 没有 `probes` 这种参数）。

[过滤与召回率实验](/labs/pgvector/#recall)里，近似搜索漏掉了 D，却能补回 G。把两份前三名的 ID 对齐，看看结果凑够三行时还差几次命中。

## 14.2 怎么量：一条能直接跑的对比

有了标准答案，接下来的事就是把它和 ANN 结果比。

```sql
WITH approx AS MATERIALIZED (
    SELECT id, embedding <-> '[1,2,3]' AS distance
    FROM items
    ORDER BY distance
    LIMIT 10
),
exact AS MATERIALIZED (
    SELECT id
    FROM items
    ORDER BY embedding <-> '[1,2,3]'
    LIMIT 10
)
SELECT
    (SELECT count(*) FROM approx) AS approx_rows,
    (SELECT count(*) FROM approx JOIN exact USING (id)) AS hits;
```

`hits / 10` 就是 recall@10。

### 14.2.1 两个 MATERIALIZED 是必须的

`MATERIALIZED` 强制 PostgreSQL **真的把 CTE 的结果算出来并存下来**，
而不是把它当成一个可以拉进外层查询的子查询。

不写 `MATERIALIZED`，PostgreSQL 12 以后默认会把没有副作用的 CTE
**就地展开**（inlining）——那样 `approx` 和 `exact` 会被揉进同一个查询计划，
`hits` 的含义就变了。

### 14.2.2 精确答案那一侧要关掉索引

```sql
BEGIN;
SET LOCAL enable_indexscan = off;

WITH approx AS MATERIALIZED (
    SELECT id, embedding <-> '[1,2,3]' AS distance
    FROM items ORDER BY distance LIMIT 10
),
exact AS MATERIALIZED (
    SELECT id FROM items ORDER BY embedding <-> '[1,2,3]' LIMIT 10
)
SELECT
    (SELECT count(*) FROM approx) AS approx_rows,
    (SELECT count(*) FROM approx JOIN exact USING (id)) AS hits;

COMMIT;
```

注意：**只有 `exact` 那一侧需要关索引。**
`approx` 那一侧必须用索引，否则测的就不是 ANN 了。

### 14.2.3 一次要量多个查询

单条查询的 recall 波动很大。要下结论，得跑一批：

```sql
WITH queries AS (
    SELECT id AS qid, embedding AS q FROM queries_table
),
...
```

实际做法通常是：抽 100~1000 条库里的向量当查询，
每条都跑一遍近似与精确，然后算平均 recall。
量完之后把参数改一档，再跑一遍——这就是调参循环（14.7）。

## 14.3 延迟怎么量

### 14.3.1 `EXPLAIN (ANALYZE, BUFFERS)`

```sql
EXPLAIN (ANALYZE, BUFFERS)
SELECT * FROM items ORDER BY embedding <-> '[3,1,2]' LIMIT 5;
```

三个要盯的数：

| 输出 | 看什么 |
| --- | --- |
| `Index Scan` vs `Seq Scan` | 索引有没有被用上 |
| `Rows Removed by Filter` | post-filtering 丢了多少行 |
| `Buffers: shared hit` | 索引在不在内存里 |

`hit` 与 `read` 的比例是索引能否常驻内存的直接指标。
`read` 占比高说明索引正在被换出到磁盘。

### 14.3.2 `pg_stat_statements`

单条查询的 `EXPLAIN` 看不出「这个 SQL 被调了多少次、总共花了多久」。
`pg_stat_statements` 给的是聚合视角：

```sql
SELECT calls, mean_exec_time, query
FROM pg_stat_statements
WHERE query LIKE '%embedding <->%'
ORDER BY mean_exec_time DESC;
```

调参之后要**回到这张表再看一次**——参数改了，
但如果规划器改主意换了计划，效果会被抵消。

### 14.3.3 注意缓存状态

第一次执行和热缓存下执行的延迟不是一回事。
`EXPLAIN ANALYZE` 第一次跑会把页读进来，后面就不读了。

**量延迟要预热。** 至少连跑三遍，取第三遍之后的数。

## 14.4 调参的因果链

参数分两类，**分界线是「什么时候生效」**：

| 参数 | 什么时候生效 | 改了要做什么 |
| --- | --- | --- |
| `hnsw.ef_search` | 查询期 | 改完直接生效 |
| `hnsw.iterative_scan` | 查询期 | 改完直接生效 |
| `hnsw.max_scan_tuples` | 查询期 | 改完直接生效 |
| `ivfflat.probes` | 查询期 | 改完直接生效 |
| `hnsw.ef_construction` | **建索引期** | **必须重建索引** |
| `hnsw.m` | **建索引期** | **必须重建索引** |
| `ivfflat.lists` | **建索引期** | **必须重建索引** |

**把建索引期的参数当查询期参数来调，是最常见的错误。**
调 `ef_construction` 发现召回没变——因为旧索引还在用。

### 14.4.1 HNSW 的 `ef_search`：查询期唯一的旋钮

`hnsw.ef_search` 决定候选队列的大小，默认 40
（`src/hnsw.h:HNSW_DEFAULT_EF_SEARCH`：`HNSW_DEFAULT_EF_SEARCH 40`）。

| 调大 | 调小 |
| --- | --- |
| 召回率上升 | 召回率下降 |
| 延迟上升 | 延迟下降 |
| 内存占用上升 | 内存占用下降 |

它只影响**这一次查询**，改完立刻生效：

```sql
SET hnsw.ef_search = 100;
```

取值范围 1~1000（`src/hnsw.h:HNSW_MIN_EF_SEARCH`）。

### 14.4.2 HNSW 的 `ef_construction` 与 `m`：图的形状

这两个参数决定**索引长什么样**，只在建索引时生效。

`hnsw.ef_construction`（默认 64，`src/hnsw.h:HNSW_DEFAULT_EF_CONSTRUCTION`）是建图时候选队列的大小。
调大 → 插入时考虑更多邻居 → 图的连通性更好 → 召回更高，
但构建更慢、索引更大。

`hnsw.m`（默认 16，`src/hnsw.h:HNSW_DEFAULT_M`）是每个节点的邻居数上限。
调大 → 图更密 → 召回更高，但索引更大、插入更慢。

```sql
CREATE INDEX ON items USING hnsw (embedding vector_l2_ops)
WITH (m = 16, ef_construction = 64);
```

**这两个参数的效果要重建索引才能看到。**
而且重建索引的时间以分钟计——所以要一次调到位，别来回试。

### 14.4.3 一条硬约束：`ef_construction ≥ 2 × m`

改 `m` 的时候必须一起看 `ef_construction`。
`src/hnswbuild.c:InitBuildState`：

```c
	if (buildstate->efConstruction / 2 < buildstate->m)
		ereport(ERROR,
				(errcode(ERRCODE_INVALID_PARAMETER_VALUE),
				 errmsg("ef_construction must be greater than or equal to 2 * m")));
```

默认值 `m = 16`、`ef_construction = 64` 正好卡在边界上
（64 / 2 = 16 ≥ 16）。

**所以想把 `m` 调到 24，就必须把 `ef_construction` 提到至少 48。**
只改 `m` 不改 `ef_construction`，索引直接建不出来。

### 14.4.4 IVFFlat 的 `lists`：分桶的粒度

`lists` 决定把向量分成多少个桶。默认 100
（`src/ivfflat.h:IVFFLAT_DEFAULT_LISTS`：`IVFFLAT_DEFAULT_LISTS 100`）。

| 调大 | 调小 |
| --- | --- |
| 每个列表更小 | 每个列表更大 |
| 扫同样数量的列表，覆盖更少的数据 | 覆盖更多数据 |
| 查询时需要更多 `probes` | 需要的 `probes` 更少 |
| 构建更慢 | 构建更快 |

**`lists` 和 `probes` 是一对。** 真正决定「看了多少数据」的是它们的比值：

```
覆盖比例 ≈ probes / lists
```

README 给的起步值是 `sqrt(lists)`：

> When querying, specify an appropriate number of probes (higher is better for
> recall, lower is better for speed) - a good place to start is `sqrt(lists)`

按 `lists = 100` 算，`sqrt(100) = 10`，所以起步就是 `probes = 10`。

### 14.4.5 IVFFlat 的 `probes`：查询期扫几个列表

默认 1（`src/ivfflat.h:IVFFLAT_DEFAULT_PROBES`：`IVFFLAT_DEFAULT_PROBES 1`）。

```sql
SET ivfflat.probes = 10;
```

它直接决定扫几个列表，也就直接决定了扫多少数据。
调大 → 召回上升、延迟上升。

上限是 `lists`；再大规划器就不用了（14.1.2 讲过）。

### 14.4.6 参数怎么变成规划器眼里的代价

`src/ivfflat.c:ivfflatcostestimate` 那一段是整条链路的枢纽：

```c
	/* Get the ratio of lists that we need to visit */
	ratio = ((double) ivfflat_probes) / lists;
	if (ratio > 1.0)
		ratio = 1.0;
```

`probes` 不是直接进成本的，中间过了这个 `ratio`。

然后 `src/ivfflat.c:ivfflatcostestimate`：

```c
	/* Startup cost is cost before returning the first row */
	costs.indexStartupCost += (costs.indexTotalCost - costs.indexStartupCost) * ratio;
```

**启动成本被按比例放大。** 这解释了两件事：

1. `probes` 调大，规划器眼中的索引越贵，越可能改用顺序扫描——
   于是「调大 probes」有时候表现为「EXPLAIN 里 Seq Scan 了」，
   而不是「慢了」；
2. `ratio = 1.0`（`probes = lists`）时启动成本等于全扫成本，
   规划器必然放弃索引。

**所以调 `probes` 时要同时看 `EXPLAIN`。**
如果规划器换了计划，你量到的就不是 ANN 的延迟了。

## 14.5 量化的取舍

数据量大到索引装不进内存时，量化比调参数管用。

### 14.5.1 二进制量化：32 倍

`binary_quantize` 把每个维度压成一个 bit（`src/vector.c:binary_quantize`）：

```c
		for (int j = 0; j < 8; j++)
			result_byte |= (ax[i + j] > 0) << (7 - j);
```

**符号位**——正数是 1，负数是 0。

1536 维的 `float4` 是 6144 字节，压成 bit 是 192 字节。**32 倍。**

### 14.5.2 用表达式索引

```sql
CREATE INDEX ON items USING hnsw ((binary_quantize(embedding)::bit(3)) bit_hamming_ops);
```

这是**表达式索引**——索引的不是列，是列的表达式。
查询时也必须写同一个表达式，否则用不上：

```sql
SELECT * FROM items
ORDER BY binary_quantize(embedding)::bit(3) <~> binary_quantize('[1,-2,3]')
LIMIT 5;
```

### 14.5.3 重排：用原始向量算最终距离

二进制的距离只是近似。标准做法是**多取一些，再用原始向量重排**：

```sql
SELECT * FROM (
    SELECT * FROM items
    ORDER BY binary_quantize(embedding)::bit(3) <~> binary_quantize('[1,-2,3]')
    LIMIT 20
) ORDER BY embedding <=> '[1,-2,3]' LIMIT 5;
```

内层用量化后的汉明距离粗筛 20 条，外层用原始向量的余弦距离精排取 5 条。

**代价是内层要多吐 4 倍的候选。** 这是召回与延迟之间的一次交换——
通常这笔交易划算，因为量化索引小得多，扫起来更快。

## 14.6 五个常见错误

**错误一：拿 ANN 结果当标准答案。**
量出来的是两次近似之间的偏差，不是召回率。

**错误二：调建索引期的参数却不重建索引。**
`ef_construction` / `m` / `lists` 改了，索引还是老的。

**错误二之二：只调 `m` 不动 `ef_construction`。**
`ef_construction` 必须 ≥ `2 × m`（`src/hnswbuild.c:InitBuildState`），
不然索引根本建不出来，报错是 "ef_construction must be greater than or equal to 2 * m"。

**错误三：只调 `ef_search`，不管过滤条件。**
上一章那个算术：10% 过滤配 `ef_search = 40`，平均只命中 4 行。
召回上不去的原因是过滤，不是候选队列不够大。

**错误四：忘了迭代扫描。**
结果不够时，索引不会自动多扫——得显式开 `hnsw.iterative_scan`。

**错误五：不看 `EXPLAIN` 就下结论。**
`probes` 调大可能让规划器改用顺序扫描；opclass 配错会直接不用索引。
这两种情况下你量到的延迟都不是 ANN 的延迟。

## 14.7 一条能跑的调参循环

把这一章的东西串起来：

```
1. 定标准：固定一批查询（100~1000 条），每条都要有精确答案
2. 量基线：当前的 recall@k 与 p95 延迟
3. 找一个瓶颈：
   - 召回不够 → 先看过滤条件（该开迭代扫描？该用部分索引？）
   - 延迟太高 → 看 EXPLAIN 里是不是 Seq Scan 了
4. 调一个参数，再量一遍
   - 查询期参数：直接 SET，改完就量
   - 建索引期参数：重建索引，一次调到位
5. 记录：参数、recall、延迟三列一起记
6. 收敛：召回达标就停，剩下的余量用来降延迟
```

**第 3 步是关键的。** 大多数人直接跳到调 `ef_search`，
但如果真正的问题是「过滤在扫描之后施加」，那调 `ef_search` 是白费力气。

### 14.7.1 记一张表

| 参数 | recall@10 | p95 延迟 | 索引大小 | 备注 |
| --- | --- | --- | --- | --- |
| 默认 | 0.82 | 18 ms | 1.2 GB | 基线 |
| `ef_search = 100` | 0.94 | 31 ms | 1.2 GB | 查询期 |
| `ef_search = 100` + 迭代扫描 | 0.97 | 44 ms | 1.2 GB | 查询期 |
| `m = 24`, `ef_construction = 128` | 0.96 | 22 ms | 1.9 GB | 需重建 |

**最后一行是重点**：把参数固化到索引里，
查询期就不用每次调 `ef_search` 了，延迟也降回来了。

## 14.8 小结

1. **召回率要有标准答案**，标准答案是全表扫描加完整排序，
   用 `SET LOCAL enable_indexscan = off` 取；
2. **对比 SQL 里两个 CTE 都要 `MATERIALIZED`**，否则计划会被展平；
3. **延迟要预热后再量**，并且要看 `EXPLAIN (ANALYZE, BUFFERS)` 与
   `pg_stat_statements`；
4. **参数分两类**：查询期（`ef_search` / `probes` / `iterative_scan`）
   与建索引期（`ef_construction` / `m` / `lists`），
   后者改了必须重建索引；
5. **HNSW 有一条硬约束**：`ef_construction ≥ 2 × m`；
6. **HNSW 的旋钮是 `ef_search`，IVFFlat 的是 `probes`，
   而 `probes` 的实际效果由 `probes / lists` 决定**；
7. **成本模型里 `ratio = probes / lists` 封顶 1.0**，
   `probes` 拉到 `lists` 时规划器会放弃索引；
8. **量化（32 倍）与重排**是索引装不下内存时的正解；
9. **调参之前先定位瓶颈**——过滤条件的问题，调 `ef_search` 解决不了。

到这里，pgvector 这条线从「为什么需要它」到「怎么把它用好」就闭环了。
