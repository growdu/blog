---
description: "IVFFlat 索引在 pgvector 里是怎么建出来的？本文拆开倒排文件的磁盘形状（元页 / 列表页 / 条目页链）、构建的三个阶段、ANALYZE 同款采样、k-means++ 初始化、Elkan 三角不等式加速，以及 k-means 用的距离函数与查询用的不是同一个。"
---

# IVFFlat 的构建：采样、k-means 选质心与列表分配

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 深挖文。拆开 pgvector 的 IVFFlat 构建：`IvfflatMetaPageData` / `IvfflatListData` / `IvfflatPageOpaqueData` 三块磁盘结构；构建的三个阶段（k-means → 分配 → 装载）与对应的 `pgstat_progress` 子阶段号；跟 ANALYZE 同一套的 `BlockSampler` + 蓄水池采样，样本量怎么定；k-means++ 的 `InitCenters` 怎么用 D² 加权抽样选初始质心；Elkan k-means 怎么用三角不等式把距离计算砍掉一大半；**k-means 用的距离函数（FUNCTION 3）与查询用的（FUNCTION 1）为什么不是同一个**；归一化为什么要分 FUNCTION 2 / FUNCTION 4 两条路；分配阶段怎么靠 tuplesort 把向量按列表聚成连续的页。所有行号锚定 pgvector `v0.8.7-147-g11d2b80`（commit `11d2b80`）。 | 2026-12-04 |

> 本文是「pgvector 源码内核」合集 L4 系列的第一篇。同系列下一篇：
> [扫描、插入与 vacuum](./../scan-and-maintenance/index.md)
>
> 同合集的 L3 系列：
> [HNSW 的图结构与插入](../../L3-hnsw/graph-structure-and-insert/index.md)、
> [搜索、迭代扫描与 vacuum](../../L3-hnsw/search-and-maintenance/index.md)
>
> 本文所有行号基于 `/Users/growduduan/cwork/pgvector`，
> `git describe` = `v0.8.7-147-g11d2b80`，HEAD = `11d2b80`。
>
> **本文不讨论**：查询怎么扫这些列表（下一篇）、SQL 表面（L5）。
> 这里只回答：**一堆向量怎么变成一个 IVFFlat 索引。**

## 7.1 倒排文件的形状

IVFFlat 解决的是同一个问题——「给一个查询向量，找出最近的 k 个」——
但它换了个思路：**不建图，改分桶**。

建索引时把向量空间聚成若干个**列表（list）**，每个列表挑一个**质心（center）**。
查询时算出查询向量离哪些质心近，只去那几个列表里找。

「倒排文件」这个名字就来自这里：索引存的不是「向量 → 位置」，
而是「列表 → 该列表里的所有条目」，从质心反查列表。

和 HNSW 摆在一起看，差别一眼就出来：

| | HNSW | IVFFlat |
| --- | --- | --- |
| 索引结构 | 多层图（邻接表） | 若干个线性列表 |
| 查询方式 | 从顶层贪心下降 | 挑 k 个最近的质心，去那 k 个列表扫 |
| 召回率旋钮 | `ef_search` | `ivfflat.probes` |
| 插入 | 改图，边会变 | 只往一个列表尾部追加 |
| 训练 | 无（不需要预训练） | 有（k-means，要先扫一遍表） |

**最后一行是最大的区别**：IVFFlat 必须先做一次 k-means，
所以建索引比 HNSW 慢，也必须等表里有一定数据量才有意义。

## 7.2 三块磁盘

一个 IVFFlat 索引由三种页组成。

### 元页（block 0）

`src/ivfflat.h:IvfflatMetaPageData`：

```c
typedef struct IvfflatMetaPageData
{
	uint32		magicNumber;
	uint32		version;
	uint16		dimensions;
	uint16		lists;
}			IvfflatMetaPageData;
```

四个字段，各 4 + 4 + 2 + 2 字节，正好 12 字节。

`magicNumber` 是 `0x14FF1A7`（`src/ivfflat.h:IVFFLAT_MAGIC_NUMBER`）。
每次读元页都会先校验它，对不上直接报 `ivfflat index is not valid`
（`src/ivfutils.c:IvfflatGetMetaPageInfo`）。

`dimensions` 和 `lists` 存的是**建索引时定下的**值。
维度和列表数后面都改不了——改了索引里存的数据就对不上了。

### 列表页（block 1 起）

`src/ivfflat.h:IvfflatListData`：

```c
typedef struct IvfflatListData
{
	BlockNumber startPage;
	BlockNumber insertPage;
	Vector		center;
}			IvfflatListData;
```

`center` 在结构体里是个**指针**，但磁盘上不是指针——
`CreateListPages` 用 `memcpy` 把质心的字节直接拷到 `&list->center` 指向的位置
（`src/ivfbuild.c:CreateListPages`）：

```c
memcpy(&list->center, VectorArrayGet(centers, i), VARSIZE_ANY(VectorArrayGet(centers, i)));
```

所以磁盘上每个列表项的真实布局是**扁平的**：

| 偏移 | 内容 |
| --- | --- |
| 0 | `uint32 startPage` —— 该列表的第一个条目页 |
| 4 | `uint32 insertPage` —— 该列表当前往哪一页追加 |
| 8 | 质心本体：varlena 头 + `int16 dim` + `float x[dim]` |

列表项的总长由 `IVFFLAT_LIST_SIZE` 算（`src/ivfflat.h:IVFFLAT_LIST_SIZE`）：

```c
#define IVFFLAT_LIST_SIZE(size)	add_size(offsetof(IvfflatListData, center), size)
```

`offsetof(IvfflatListData, center)` 是 8（两个 `BlockNumber`），
加上质心自身的字节数。以 `vector(3)` 为例：`8 + (8 + 4×3) = 28` 字节。

**为什么质心要存一份完整副本，而不是只存个偏移？**
因为质心是**查询时唯一要读的东西**——先算查询向量到每个质心的距离，
挑出最近的几个，再去读那些列表的条目页。
把质心内联进列表页，扫列表页时能一次读一批，不用来回跳。

### 条目页链

列表项里的 `startPage` 指向一个页，那个页的 `nextblkno` 再指向下一个页，
直到 `InvalidBlockNumber`。这是一条**单向链表**。

链表指针存在页的 opaque 区（`src/ivfflat.h:IvfflatPageOpaqueData`）：

```c
typedef struct IvfflatPageOpaqueData
{
	BlockNumber nextblkno;
	uint16		unused;
	uint16		page_id;		/* for identification of IVFFlat indexes */
}			IvfflatPageOpaqueData;
```

`page_id` 固定是 `IVFFLAT_PAGE_ID` = `0xFF84`（`src/ivfflat.h:IVFFLAT_PAGE_ID`）。

**列表页和条目页分开存**，是为了让「插入」变简单——
插入只要在某个列表的条目链尾部接一页，不用动列表页本身。
这条设计在下一篇展开。

## 7.3 构建的三个阶段

`BuildIndex` 是总入口（`src/ivfbuild.c:BuildIndex`）：

```c
static void
BuildIndex(Relation heap, Relation index, IndexInfo *indexInfo,
		   IvfflatBuildState *buildstate, ForkNumber forkNum)
{
	InitBuildState(buildstate, heap, index, indexInfo);

	ComputeCenters(buildstate);

	/* Create pages */
	CreateMetaPage(index, buildstate->dimensions, buildstate->lists, forkNum);
	CreateListPages(index, buildstate->centers, buildstate->lists, forkNum, &buildstate->listInfo);
	CreateEntryPages(buildstate, forkNum);
	...
}
```

四步：**初始化状态 → 算质心 → 建元页和列表页 → 装条目**。

这三个阶段在 `pg_stat_progress_create_index` 里有对应的子阶段号
（`src/ivfflat.h:PROGRESS_IVFFLAT_PHASE_KMEANS`）：

| 子阶段号 | 宏 | 对应 |
| --- | --- | --- |
| 2 | `PROGRESS_IVFFLAT_PHASE_KMEANS` | `ComputeCenters` |
| 3 | `PROGRESS_IVFFLAT_PHASE_ASSIGN` | `AssignTuples` |
| 4 | `PROGRESS_IVFFLAT_PHASE_LOAD` | `InsertTuples` |

建索引时另开一个索引时，`pg_stat_progress_create_index` 里就能看到卡在哪一段。

## 7.4 采样：跟 ANALYZE 同一套

`ComputeCenters` 先决定要采多少样本（`src/ivfbuild.c:ComputeCenters`）：

```c
		/* Target 50 samples per list, with at least 10000 samples */
		/* The number of samples has a large effect on index build time */
		numSamples = buildstate->lists * 50;
		if (numSamples < 10000)
			numSamples = 10000;

		/* Save memory since will not have more than max tuples */
		numSamples = Max(Min(numSamples, maxTuples), 1);
```

三条规则：

1. **每个列表 50 个样本**——列表越多，样本越多；
2. **至少 10000 个**——样本太少 k-means 聚不出东西；
3. **不超过表的行数上限**——`maxTuples = RelationGetNumberOfBlocks(heap) * MaxHeapTuplesPerPage`。
   PostgreSQL 17 里 `MaxHeapTuplesPerPage` 是 291
   （`(BLCKSZ - SizeOfPageHeaderData) / (MAXALIGN(SizeofHeapTupleHeader) + sizeof(ItemIdData))`）。

默认 `lists = 100`，所以默认要 100×50 = 5000 个样本，
被第 2 条抬到 10000。

采样本身用的是 `BlockSampler` + 蓄水池
（`SampleRows`，`src/ivfbuild.c:SampleRows`）：

```c
	BlockSampler_Init(&buildstate->bs, totalblocks, targsamples, pg_prng_uint32(&pg_global_prng_state));

	reservoir_init_selection_state(&buildstate->rstate, targsamples);
	while (BlockSampler_HasMore(&buildstate->bs))
	{
		BlockNumber targblock = BlockSampler_Next(&buildstate->bs);
		...
	}
```

注释写得很清楚：`/* Sample rows with same logic as ANALYZE */`。
先随机挑块，块内再按蓄水池算法抽行——这样每个块被抽中的概率一样，
不会因为堆表物理顺序倾斜而让样本偏斜。

**采到的样本会先被筛一遍**。`AddSample`（`src/ivfbuild.c:AddSample`）里有两道关：

```c
	/* Check dimensions match index */
	IvfflatCheckDim(buildstate->dimensions, buildstate->typeInfo, buildstate->collation, value);

	/*
	 * Check with KMEANS_NORM_PROC that the value can be normalized since
	 * spherical distance function expects unit vectors
	 */
	if (buildstate->kmeansnormprocinfo != NULL)
	{
		if (!IvfflatCheckNorm(buildstate->kmeansnormprocinfo, buildstate->collation, value))
			return;
	}
```

维度对不上的直接报错（`expected %d dimensions, not %d`）；
**零向量**在有归一化要求时会被**静默丢弃**——它没法归一化成单位向量，
留在样本里会污染 k-means。

## 7.5 k-means++ 初始化

`IvfflatKmeans` 是入口（`src/ivfkmeans.c:IvfflatKmeans`），只有两条路：

```c
	if (samples->length == 0)
		RandomCenters(index, centers, dimensions, typeInfo);
	else
		ElkanKmeans(index, samples, centers, dimensions, typeInfo, memoryUsed);
```

一条都没采到（比如表是空的）就走 `RandomCenters`，
用随机数直接填质心（`src/ivfkmeans.c:RandomCenters`）。

正常路径走 `ElkanKmeans`，它的第一步是 `InitCenters`——
**k-means++** 的初始化（`src/ivfkmeans.c:InitCenters`，
论文是 Arthur & Vassilvitskii, *k-means++: the advantages of careful seeding*, SODA 2007）。

第一个质心均匀随机选：

```c
	/* Choose an initial center uniformly at random */
	VectorArrayAdd(centers, VectorArrayGet(samples, pg_prng_uint32(&pg_global_prng_state) % samples->length));
```

之后每个新质心按 **D² 加权**抽：样本点离已有质心越远，被选中的概率越大。

```c
			/* Use distance squared for weighted probability distribution */
			distance *= distance;

			if (distance < weight[j])
				weight[j] = distance;

			sum += weight[j];
```

注意这里的距离是**平方**的——这正是 k-means++ 的定义（D² 抽样）。
平方不改变「谁更近」的判断，但让权重和距离的量纲对得上。

抽样的实现是「按权重累减」：

```c
		choice = sum * pg_prng_double(&pg_global_prng_state);
		for (j = 0; j < numSamples - 1; j++)
		{
			choice -= weight[j];
			if (choice <= 0)
				break;
		}
```

**为什么初始化值得花这么多功夫**：k-means 对初始质心敏感，
随机初始化容易让某些簇被吞掉。k-means++ 的 D² 抽样正是为了压住这种风险，
代价是初始化阶段多花 O(numCenters × numSamples) 次距离计算。

## 7.6 Elkan k-means：三角不等式怎么省距离计算

朴素 k-means 每轮要算 numSamples × numCenters 次距离。
Elkan 的办法（论文 *The use of triangle inequality for accelerating k-means*, ICML 2003）
是用三角不等式推出**下界**，提前排除掉不可能更近的组合。

`ElkanKmeans`（`src/ivfkmeans.c:ElkanKmeans`）维护四个数组：

| 数组 | 含义 |
| --- | --- |
| `lowerBound[j][k]` | 样本 j 到质心 k 的距离**下界** |
| `upperBound[j]` | 样本 j 到它当前最近质心的距离（上界） |
| `s[c]` | 质心 c 到其他质心的最小距离 |
| `halfcdist[c1][c2]` | 两质心距离的一半 |

`halfcdist` 是三角不等式的中枢。任取两点 x、y、c：

```
d(x, c) ≥ d(x, y) - d(y, c)
```

`halfcdist` 存的就是 `d(y, c) / 2`，因为 Elkan 用的是
「x 离 y 的中点更近还是离 c 的中点更近」这种对称写法。

每轮迭代的七个步骤（对应论文的 Step 1–7）：

**Step 1**：算所有质心两两之间的距离，存进 `halfcdist`：

```c
				float		distance = 0.5 * DatumGetFloat8(FunctionCall2Coll(procinfo, collation, vec, PointerGetDatum(VectorArrayGet(centers, k))));
```

注意这个 `0.5 *`——存的是**一半**。

**Step 2**：算每个质心到最近的其他质心的距离 `s[c]`：

```c
			for (int k = 0; k < numCenters; k++)
			{
				float		distance;

				if (j == k)
					continue;

				distance = halfcdist[(Size) j * numCenters + k];
				if (distance < minDistance)
					minDistance = distance;
			}

			s[j] = minDistance;
```

**Step 3**：逐样本判断还剩下哪些质心需要真算距离。
三道跳过条件（`src/ivfkmeans.c:ElkanKmeans`）：

```c
			/* Step 2: Identify all points x such that u(x) <= s(c(x)) */
			if (upperBound[j] <= s[closestCenters[j]])
				continue;
			...
				/* Step 3: For all remaining points x and centers c */
				if (k == closestCenters[j])
					continue;

				if (upperBound[j] <= lowerBound[(Size) j * numCenters + k])
					continue;

				if (upperBound[j] <= halfcdist[(Size) closestCenters[j] * numCenters + k])
					continue;
```

第一道：`u(x) ≤ s(c(x))` 说明 x 最近的质心已经够近了，
连最近的质心都不会被超过，直接跳过整个样本。

**Step 4**：用当前归属算新质心（`ComputeNewCenters`）。

**Step 5–6**：质心移动了，把下界和上界跟着调整：

```c
		/* Step 5 */
		for (int j = 0; j < numCenters; j++)
			newcdist[j] = DatumGetFloat8(FunctionCall2Coll(procinfo, collation, PointerGetDatum(VectorArrayGet(centers, j)), PointerGetDatum(VectorArrayGet(newCenters, j))));

		for (int j = 0; j < numSamples; j++)
		{
			for (int k = 0; k < numCenters; k++)
			{
				float		distance = lowerBound[(Size) j * numCenters + k] - newcdist[k];

				if (distance < 0)
					distance = 0;

				lowerBound[(Size) j * numCenters + k] = distance;
			}
		}
```

质心 k 移动了 `newcdist[k]`，那么到它的距离下界就要减掉这个位移。

**Step 7**：质心整体替换。

迭代上限 500 次，且有提前退出：

```c
		if (changes == 0 && iteration != 0)
			break;
```

注意 `iteration != 0` 这个附加条件——第一轮必须跑完，
因为第一轮的 `changes` 统计的是「相对初始质心」的变化，
不能作为收敛判据。

## 7.7 k-means 用的距离函数 ≠ 查询用的

这是 IVFFlat 里最容易看错的一处。

`sql/vector.sql:vector_l2_ops` 里 `vector_l2_ops` 的定义：

```sql
CREATE OPERATOR CLASS vector_l2_ops
	DEFAULT FOR TYPE vector USING ivfflat AS
	OPERATOR 1 <-> (vector, vector) FOR ORDER BY float_ops,
	FUNCTION 1 vector_l2_squared_distance(vector, vector),
	FUNCTION 3 l2_distance(vector, vector);
```

两个函数：

| 编号 | 宏 | 谁在用 | 函数 |
| --- | --- | --- | --- |
| 1 | `IVFFLAT_DISTANCE_PROC` | **查询**、插入定位 | `vector_l2_squared_distance` |
| 3 | `IVFFLAT_KMEANS_DISTANCE_PROC` | **k-means** | `l2_distance` |

**查询用平方距离，k-means 用非平方距离。** 差一个 `sqrt`。

原因在 `src/ivfkmeans.c:ElkanKmeans` 的注释里：

```c
/*
 * Use Elkan for performance. This requires distance function to satisfy triangle inequality.
 *
 * We use L2 distance for L2 (not L2 squared like index scan)
 * and angular distance for inner product and cosine distance
 */
```

**平方距离不满足三角不等式**——`(a+b)² ≥ a² + b²`，方向反了。
Elkan 的整套下界推导都建立在三角不等式上，用平方距离就全错了。

再看内积和余弦（`sql/vector.sql:vector_ip_ops`）：

```sql
CREATE OPERATOR CLASS vector_ip_ops
	FOR TYPE vector USING ivfflat AS
	OPERATOR 1 <#> (vector, vector) FOR ORDER BY float_ops,
	FUNCTION 1 vector_negative_inner_product(vector, vector),
	FUNCTION 3 vector_spherical_distance(vector, vector),
	FUNCTION 4 vector_norm(vector);
```

k-means 用的是 `vector_spherical_distance`（`src/vector.c:vector_spherical_distance`）：

```c
/*
 * Get the distance for spherical k-means
 * Currently uses angular distance since needs to satisfy triangle inequality
 * Assumes inputs are unit vectors (skips norm)
 */
...
	distance = (double) VectorInnerProduct(a->dim, a->x, b->x);

	/* Prevent NaN with acos with loss of precision */
	if (distance > 1)
		distance = 1;
	else if (distance < -1)
		distance = -1;

	PG_RETURN_FLOAT8(acos(distance) / M_PI);
```

**角距离 = acos(内积) / π**，单位是 π，取值 [0, 1]。
球面距离满足三角不等式，所以可以喂给 Elkan。

而**查询时用的是负内积**（`vector_negative_inner_product`，`src/vector.c:vector_negative_inner_product`），
返回 `-dot(a, b)`。两者完全不是一回事。

**这就解释了一个反直觉的现象**：同一个 `vector_ip_ops` 索引，
查询返回的 ORDER BY 值是负内积，但内部的聚类用的是角距离。
聚类是为了「把空间分成几个区域」，度量选角距离（几何上更合理），
而排序要的是「内积最大」，选负内积。

**同一套 opclass 里，度量在「建索引」和「查询」两个阶段是不同的。**

## 7.8 归一化的两条路径

support function 的编号体系（`src/ivfflat.h:IVFFLAT_DISTANCE_PROC`）：

```c
/* Support functions */
#define IVFFLAT_DISTANCE_PROC 1
#define IVFFLAT_NORM_PROC 2
#define IVFFLAT_KMEANS_DISTANCE_PROC 3
#define IVFFLAT_KMEANS_NORM_PROC 4
#define IVFFLAT_TYPE_INFO_PROC 5
#define IVFFLAT_NPROCS 5
```

**2 和 4 都是「归一化」，但用途不同**：

| 编号 | 宏 | 何时用 | 影响什么 |
| --- | --- | --- | --- |
| 2 | `IVFFLAT_NORM_PROC` | 插入、查询 | **索引里存的是归一化后的向量** |
| 4 | `IVFFLAT_KMEANS_NORM_PROC` | 仅 k-means | **只有样本和质心被归一化** |

看三个 opclass 的定义就明白了：

| opclass | FUNCTION 2 | FUNCTION 4 |
| --- | --- | --- |
| `vector_l2_ops` | 无 | 无 |
| `vector_ip_ops` | **无** | `vector_norm` |
| `vector_cosine_ops` | `vector_norm` | `vector_norm` |

**内积 opclass 没有 FUNCTION 2**——所以插入和查询时向量**不归一化**，
索引里存的是原始向量。但它有 FUNCTION 4，所以 k-means 期间样本和质心是归一化的。

**余弦 opclass 两个都有**——索引里存的就是单位向量，
查询时查询向量也会被归一化。

**L2 opclass 两个都没有**——完全不归一化。

归一化在哪儿发生：

- **插入**：`AddTupleToSort`（`src/ivfbuild.c:AddTupleToSort`）和
  `InsertTuple`（`src/ivfinsert.c:InsertTuple`）都用 `normprocinfo`（FUNCTION 2）；
- **查询**：`GetScanValue`（`src/ivfscan.c:GetScanValue`）也是 FUNCTION 2；
- **k-means**：`SampleRows` 末尾和 `NormCenters` 用的是 FUNCTION 4。

**用 FUNCTION 2 还是 4，决定了归一化是「全链路」还是「只在训练时」。**

## 7.9 分配：靠排序把向量聚成块

质心算完了，接下来要把每个向量指派给最近的质心。

`AddTupleToSort`（`src/ivfbuild.c:AddTupleToSort`）是分配的核心：

```c
	/* Find the list that minimizes the distance */
	for (int i = 0; i < centers->length; i++)
	{
		distance = DatumGetFloat8(FunctionCall2Coll(buildstate->procinfo, buildstate->collation, value, PointerGetDatum(VectorArrayGet(centers, i))));

		if (distance < minDistance)
		{
			minDistance = distance;
			closestCenter = i;
		}
	}
```

**注意这里用的是 `buildstate->procinfo`——FUNCTION 1，查询用的那个距离函数，
不是 k-means 的 FUNCTION 3。**

为什么？因为**分配决定的是「这条数据最终存在哪个列表里」**，
必须跟查询时的度量一致，否则查询算出的距离和列表归属对不上。
k-means 的角距离只用来训练质心的位置，不用来分配。

分配结果不是一个数，而是一个三元组：

```c
	/* Create a virtual tuple */
	ExecClearTuple(slot);
	slot->tts_values[0] = Int32GetDatum(closestCenter);
	slot->tts_isnull[0] = false;
	slot->tts_values[1] = PointerGetDatum(tid);
	slot->tts_isnull[1] = false;
	slot->tts_values[2] = value;
	slot->tts_isnull[2] = false;
	ExecStoreVirtualTuple(slot);
```

`(列表号, 堆 TID, 向量)`。排序键是第一列（`src/ivfbuild.c:InitBuildSortState`）：

```c
	AttrNumber	attNums[] = {1};
	Oid			sortOperators[] = {Int4LessOperator};
	...
	return tuplesort_begin_heap(tupdesc, 1, attNums, sortOperators, sortCollations, nullsFirstFlags, memory, coordinate, TUPLESORT_NONE);
```

**按列表号升序排**。排完之后，同一个列表的向量全都挨在一起。

这一步是整个 IVFFlat 构建里最漂亮的一步：
**它用一次外部排序，换来了「每个列表的条目连续存放在磁盘上」**。

`InsertTuples`（`src/ivfbuild.c:InsertTuples`）顺着排序结果写页：

```c
	for (int i = 0; i < buildstate->centers->length; i++)
	{
		...
		buf = IvfflatNewBuffer(index, forkNum);
		IvfflatInitRegisterPage(index, &buf, &page, &state);

		startPage = BufferGetBlockNumber(buf);

		/* Get all tuples for list */
		while (list == i)
		{
			/* Check for free space */
			Size		itemsz = MAXALIGN(IndexTupleSize(itup));

			if (PageGetFreeSpace(page) < itemsz)
				IvfflatAppendPage(index, &buf, &page, &state, forkNum);

			/* Add the item */
			if (PageAddItem(page, (Item) itup, itemsz, InvalidOffsetNumber, false, false) == InvalidOffsetNumber)
				elog(ERROR, "failed to add index item to \"%s\"", RelationGetRelationName(index));

			pfree(itup);
			...
			GetNextTuple(buildstate->sortstate, tupdesc, slot, &itup, &list);
		}

		insertPage = BufferGetBlockNumber(buf);

		IvfflatCommitBuffer(buf, state);

		/* Set the start and insert pages */
		IvfflatUpdateList(index, buildstate->listInfo[i], insertPage, InvalidBlockNumber, startPage, forkNum);
	}
```

**每个列表至少占一个页**——哪怕这个列表一条数据都没有，
也会分配一页（`while (list == i)` 一次都不进，但页已经建了）。
这个空页就是 `startPage`，`insertPage` 也指向它。

所以一个只有 3 条数据的表，建出来也是 1（列表页）+ 100（空列表页）+ 几个条目页。

## 7.10 并行构建

`AssignTuples`（`src/ivfbuild.c:AssignTuples`）会尝试起并行 worker：

```c
	/* Calculate parallel workers */
	if (buildstate->heap != NULL)
		parallel_workers = plan_create_index_workers(RelationGetRelid(buildstate->heap), RelationGetRelid(buildstate->index));

	/* Attempt to launch parallel worker scan when required */
	if (parallel_workers > 0)
		IvfflatBeginParallel(buildstate, buildstate->indexInfo->ii_Concurrent, parallel_workers);
```

**关键设计：质心只算一次，在 leader 里算完，然后共享给所有 worker。**

`IvfflatBeginParallel`（`src/ivfbuild.c:IvfflatBeginParallel`）把质心拷进共享内存：

```c
	estcenters = mul_size(buildstate->centers->itemsize, buildstate->centers->maxlen);
	shm_toc_estimate_chunk(&pcxt->estimator, estcenters);
	...
	ivfcenters = shm_toc_allocate(pcxt->toc, estcenters);
	memcpy(ivfcenters, buildstate->centers->items, estcenters);
```

worker 从共享内存读回来（`src/ivfbuild.c:IvfflatParallelScanAndSort`）：

```c
	memcpy(buildstate.centers->items, ivfcenters, mul_size(buildstate.centers->itemsize, buildstate.centers->maxlen));
	buildstate.centers->length = buildstate.centers->maxlen;
```

**每个 worker 各自扫各自负责的块，各自排序**——
`tuplesort` 的并行模式（`Sharedsort` + `SortCoordinate`）在最后合并。
所以并行加速的是「扫描 + 排序 + 分配」，k-means 那一段是串行的。

## 7.11 边界

几个建索引时会撞到的墙：

**不支持 `varbit`**（`src/ivfbuild.c:InitBuildState`）：

```c
	/* Disallow varbit since require fixed dimensions */
	if (TupleDescAttr(index->rd_att, 0)->atttypid == VARBITOID)
		ereport(ERROR,
				(errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
				 errmsg("type not supported for ivfflat index")));
```

固定长度的 `bit(3)` 可以（类型 OID 是 `BITOID`），
变长的 `varbit(3)` 不行（`VARBITOID`）——因为变长类型没有固定维度，
索引没法确定每个值占多少位。

**维度上限**（`src/ivfbuild.c:InitBuildState`）：上限来自类型本身，
`vector` 是 2000（`IVFFLAT_MAX_DIM`），`halfvec` 是 4000，`bit` 是 64000。

三个数分别由 `src/ivfutils.c:IvfflatGetTypeInfo` 及同文件的 `ivfflat_halfvec_support`、`ivfflat_bit_support` 给出。

超了会报错，并给一条提示：

```c
		if (buildstate->dimensions <= IVFFLAT_MAX_DIM * 2)
			hint = "Use halfvec or binary quantization.";
		else if (buildstate->dimensions <= IVFFLAT_MAX_DIM * 32)
			hint = "Use binary quantization if possible.";
```

**内存上限**（`IvfflatCheckMemoryUsage`，`src/ivfutils.c:IvfflatCheckMemoryUsage`）：

```c
	/* Add one to error message to ceil */
	if (totalSize / 1024 > (Size) maintenance_work_mem)
		ereport(ERROR,
				(errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
				 errmsg("memory required is %zu MB, maintenance_work_mem is %d MB", ...)));
```

k-means 的内存账在 `ElkanKmeans`（`src/ivfkmeans.c:ElkanKmeans`）里算，
最大的一块是 `lowerBound`：`numSamples × numCenters × sizeof(float)`。

样本 10000、列表 100，就是 10000 × 100 × 4 = 4 MB。
列表开到 1000，就是 40 MB——**`maintenance_work_mem` 不够就直接建不了索引**。

**数据太少会提醒你**（`src/ivfbuild.c:ComputeCenters`）：

```c
		if (buildstate->samples->length < buildstate->lists)
		{
			ereport(NOTICE,
					(errmsg("ivfflat index created with little data"),
					 errdetail("This will cause low recall."),
					 errhint("Drop the index until the table has more data.")));
		}
```

样本数比列表数还少，说明有些列表根本没被训练到，
召回率会低。pgvector 的建议是**先别建**。

## 7.12 边界与小结

本文只讲**索引是怎么建出来的**。它没讲：

- 这些列表怎么被扫、怎么被插进去 → [扫描、插入与 vacuum](./../scan-and-maintenance/index.md)（同阶段下一篇）
- HNSW 那一套怎么建图 → [HNSW 的图结构与插入](../../L3-hnsw/graph-structure-and-insert/index.md)
- SQL 表面 → L5

九条带走的：

1. **索引文件分三块**：元页（block 0）、列表页（block 1 起）、条目页链。
   元页里只有 4 个字段，`magicNumber` 是 `0x14FF1A7`，读的时候先校验它。
2. **质心内联在列表项里**：`IvfflatListData.center` 在结构体里是指针，
   磁盘上却是扁平的一段字节——`memcpy` 到 `&list->center` 的位置。
   这么存是为了扫列表页时能一次读一批质心。
3. **构建分四步**：初始化 → 算质心 → 建元页和列表页 → 装条目。
   后三步对应 `pg_stat_progress_create_index` 的子阶段 2/3/4。
4. **采样跟 ANALYZE 同一套**：BlockSampler 选块 + 蓄水池抽行，
   样本量是 `max(lists × 50, 10000)`，且不超过表的行数上限。
   零向量在需要归一化时会被**静默丢弃**。
5. **初始化用 k-means++ 的 D² 加权抽样**——离已有质心越远的点越可能被选为新质心，
   这比随机初始化更能避免簇被吞掉。
6. **迭代用 Elkan 的三角不等式**：`lowerBound` / `upperBound` / `s[]` / `halfcdist`
   四个数组做剪枝，上限 500 轮，`changes == 0` 且不是第一轮时提前退出。
7. **k-means 与查询用的是两个不同的距离函数**：
   k-means 用 FUNCTION 3（角距离 / 非平方 L2），查询用 FUNCTION 1（负内积 / 平方 L2）。
   原因是只有前者满足三角不等式，Elkan 的整套推导才成立。
8. **归一化分两条路**：FUNCTION 2 影响插入与查询（全链路），
   FUNCTION 4 只管 k-means 期间。
   `vector_ip_ops` 只有后者，`vector_cosine_ops` 两个都有。
9. **分配靠一次 tuplesort**：按列表号排序，同列表的向量就挨在一起，
   于是每个列表的条目能连续写进磁盘。
   分配用的是**查询那个距离函数**（FUNCTION 1），不是 k-means 那个。

## 引用

本文涉及的结构体、宏与函数，均取自 pgvector 源码
（`/Users/growduduan/cwork/pgvector`，`git describe` = `v0.8.7-147-g11d2b80`，
HEAD = `11d2b80`，核对时间：2026-12-04）：

| 事实 | 出处 |
| --- | --- |
| `IvfflatMetaPageData` 的四个字段 | `src/ivfflat.h:IvfflatMetaPageData` |
| `IvfflatListData` 的三个字段 | `src/ivfflat.h:IvfflatListData` |
| `IvfflatPageOpaqueData` 与 `IVFFLAT_PAGE_ID` | `src/ivfflat.h:IvfflatPageOpaqueData`、`src/ivfflat.h:IVFFLAT_PAGE_ID` |
| `IVFFLAT_LIST_SIZE` 的扁平布局算法 | `src/ivfflat.h:IVFFLAT_LIST_SIZE` |
| support function 编号 1–5 | `src/ivfflat.h:IVFFLAT_DISTANCE_PROC` |
| 构建子阶段号 2/3/4 | `src/ivfflat.h:PROGRESS_IVFFLAT_PHASE_KMEANS` |
| `BuildIndex` 的四步 | `src/ivfbuild.c:BuildIndex` |
| 质心内联存储的 `memcpy` | `src/ivfbuild.c:CreateListPages` |
| 样本量 `lists × 50` 与下限 10000 | `src/ivfbuild.c:ComputeCenters` |
| `BlockSampler` + 蓄水池采样 | `src/ivfbuild.c:SampleRows` |
| 零向量被丢弃 | `src/ivfbuild.c:AddSample` |
| k-means++ 的 D² 加权抽样 | `src/ivfkmeans.c:InitCenters` |
| Elkan 的七个步骤 | `src/ivfkmeans.c:ElkanKmeans` |
| 500 轮上限与提前退出 | 同上 |
| `l2_distance` 与平方距离的差别 | `src/vector.c:l2_distance` |
| `vector_spherical_distance` 是角距离 | `src/vector.c:vector_spherical_distance` |
| 各 opclass 的 support function 编号 | `sql/vector.sql:vector_l2_ops` |
| `updateCenter` / `sumCenter` 的类型适配 | `src/ivfutils.c:VectorUpdateCenter` |
| 空簇随机重置与 `isinf` 兜底 | `src/ivfkmeans.c:ComputeNewCenters` |
| 分配的 `tuplesort` 按列表号排序 | `src/ivfbuild.c:AddTupleToSort`、`src/ivfbuild.c:InitBuildSortState` |
| `InsertTuples` 逐列表写页 | `src/ivfbuild.c:InsertTuples` |
| 并行构建共享质心 | `src/ivfbuild.c:IvfflatBeginParallel`、`src/ivfbuild.c:IvfflatParallelScanAndSort` |
| `varbit` 不被支持 | `src/ivfbuild.c:InitBuildState` |
| 维度上限与提示 | `InitBuildState`、`src/ivfutils.c:IvfflatGetTypeInfo`、`src/ivfutils.c:ivfflat_halfvec_support`、`src/ivfutils.c:ivfflat_bit_support` |
| `IvfflatCheckMemoryUsage` | `src/ivfutils.c:IvfflatCheckMemoryUsage` |
| 「数据太少」的 NOTICE | `ComputeCenters` |
| `MaxHeapTuplesPerPage` = 291（PG17） | PostgreSQL `src/include/access/htup_details.h:MaxHeapTuplesPerPage` |
