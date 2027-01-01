---
description: "HNSW 索引在 pgvector 里怎么长成一张图？本文拆开元素元组与邻接元组的磁盘布局、层级怎么随机分配（对数分布）、邻居怎么挑（论文的 Algorithm 4 与 closer 缓存）、插入时怎么用页锁挡住并发、以及元素元组与邻接元组分两个页存放的原因。"
---
# HNSW 的图结构与插入：一个元素怎么变成图上的一个点

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 深挖文。拆开 pgvector 的 HNSW 图：元素元组（`HnswElementTupleData`）与邻接元组（`HnswNeighborTupleData`）的磁盘布局与为什么分成两个元组；层级怎么按对数分布随机分配（`HnswInitElement` 里的 `pg_prng_double`）；邻居怎么挑（论文 Algorithm 4 的 `SelectNeighbors` 与 closer 缓存怎么省掉距离计算）；插入路径怎么走（`HnswInsertTupleOnDisk` → `HnswFindElementNeighbors` → `UpdateGraphOnDisk`）；以及 `HNSW_UPDATE_LOCK` 这个页锁怎么挡住并发插入。所有行号锚定 pgvector `v0.8.7-147-g11d2b80`（commit `11d2b80`）。 | 2026-12-04 |

> 本文是「pgvector 源码内核」合集 L3 系列的第一篇。同系列下一篇：
> [搜索、迭代扫描与 vacuum](./../search-and-maintenance/index.md)
>
> 同合集的 L2 系列：
> [类型适配表](../../L2-index-framework/type-adaptation-tables/index.md)、
> [索引访问方法](../../L2-index-framework/index-access-methods/index.md)
>
> 本文所有行号基于 `/Users/growduduan/cwork/pgvector`，
> `git describe` = `v0.8.7-147-g11d2b80`，HEAD = `11d2b80`。
>
> **本文不讨论**：查询怎么走图（下一篇）、IVFFlat（L4）、SQL 表面（L5）。
> 这里只回答：**一条向量怎么变成 HNSW 图上的一个点。**

## 5.1 一张图，两种元组

HNSW 的图有两类东西：**点**（元素）和**边**（邻接关系）。
pgvector 把它们存成**两种不同的元组**。

`src/hnsw.h:HnswElementTupleData`：

```c
typedef struct HnswElementTupleData
{
	uint8		type;
	uint8		level;
	uint8		deleted;
	uint8		version;
	ItemPointerData heaptids[HNSW_HEAPTIDS];
	ItemPointerData neighbortid;
	uint16		unused;
	Vector		data;
}			HnswElementTupleData;

typedef struct HnswNeighborTupleData
{
	uint8		type;
	uint8		version;
	uint16		count;
	ItemPointerData indextids[FLEXIBLE_ARRAY_MEMBER];
}			HnswNeighborTupleData;
```

**元素元组**存：

| 字段 | 干什么 |
| --- | --- |
| `type` | 1 = 元素元组，2 = 邻接元组（`HnswIsElementTuple` 靠它区分） |
| `level` | 这个点在图里的最高层 |
| `deleted` | 是否已被删除 |
| `version` | 版本号，用来检测并发修改 |
| `heaptids[10]` | **指向堆表的 10 个 TID** |
| `neighbortid` | 指向它的邻接元组 |
| `data` | **向量本体**（varlena） |

**邻接元组**存：

| 字段 | 干什么 |
| --- | --- |
| `type` | 2 |
| `version` | 版本号 |
| `count` | 一共多少个邻居 |
| `indextids[]` | 邻居的 **索引内 TID**（不是堆表 TID） |

### 5.1.1 为什么要分成两个元组

因为**长度差别巨大**：

- 元素元组：固定大小（元组头 + 10 个 heaptid + 向量），**向量多大它就多大**；
- 邻接元组：**随层数变化**。第 `lc` 层的连接数是 `HnswGetLayerM(m, lc)`：

  ```c
  /* 2 * M connections for ground layer */
  #define HnswGetLayerM(m, layer) (layer == 0 ? (m) * 2 : (m))
  ```

  L0 层有 `2m` 条边，上面的层有 `m` 条。一个 `level = 5` 的点，
  它的邻接元组要存 `(m + 5×m) = 6m` 个 TID。

**如果塞进同一个元组**：每次改一条边都要重写整个元组——
包括那个可能很大的向量。而**边和点是分开更新的**
（插入一个点会改很多点的邻接，但不改它们的向量）。

分开之后：改边只重写邻接元组（几十到几百字节），
点本身不动。

### 5.1.2 邻接元组的大小公式

`src/hnsw.h:HNSW_NEIGHBOR_TUPLE_SIZE`：

```c
#define HNSW_NEIGHBOR_TUPLE_SIZE(level, m)	MAXALIGN(add_size(offsetof(HnswNeighborTupleData, indextids), mul_size(sizeof(ItemPointerData), mul_size(add_size(level, 2), m))))
```

展开是：

```
头部（type + version + count） + (level + 2) × m × sizeof(ItemPointerData)
```

**`(level + 2)` 这个系数值得看**。

`HnswSetNeighborTuple` 实际写入的 TID 个数是
`Σ_{lc=0}^{level} HnswGetLayerM(m, lc)`：

- L0 层（`lc == 0`）：`HnswGetLayerM` 返回 `2m`；
- 第 1 层到第 `level` 层：各返回 `m`，共 `level` 层。

加起来是 `2m + level × m = (level + 2) × m` —— **正是公式里的系数**。

（容易算错的地方：层数是 `level + 1` 层，但 L0 的连接数是 `2m` 而不是 `m`，
所以系数是 `level + 2` 而不是 `level + 1`。）

这个一致性由 `HnswLoadNeighborTids` 的检查保证（`src/hnswutils.c:HnswLoadNeighborTids`）：

```c
if (ntup->version != element->version || ntup->count != (element->level + 2) * m)
{
    UnlockReleaseBuffer(buf);
    return false;
}
```

**`ntup->count` 必须精确等于 `(element->level + 2) * m`**，
否则认为邻接元组已经失效（被并发修改或替换），返回 false。

### 5.1.3 `heaptids[10]`：一个点对应多条堆记录

`src/hnsw.h:HNSW_HEAPTIDS`：

```c
/* Make graph robust against non-HOT updates */
#define HNSW_HEAPTIDS 10
```

**一个 HNSW 点可能对应多条堆表记录**。

原因：PostgreSQL 的 **HOT 更新**（Heap-Only Tuple）会在同一个页里
更新一行，产生新版本的堆元组。索引条目指向的是**特定的 TID**，
所以更新一行时，旧 TID 失效、新 TID 生效——
但**向量没变**（图的拓扑不需要改）。

pgvector 的做法：新 TID 加进 `heaptids[]` 数组，**旧 TID 保留**。
查询时逐个尝试，旧 TID 失效就试下一个。

**为什么是 10 个？**
这是经验值：连续 HOT 更新超过 10 次，就变成一次真正的
UPDATE（要改索引），此时会走 `HnswInsertTupleOnDisk` 的重复检测路径。

### 5.1.4 `version`：并发修改的检测位

元素元组和邻接元组**都有** `version` 字段。

`HnswSetElementTuple`（`src/hnswutils.c:HnswSetElementTuple`）写元素元组时
把 `element->version` 抄进去；`HnswSetNeighborTuple` 同理。

**它们的作用是「乐观并发控制」**：
读的时候先记下 version，写的时候检查 version 没变。
变了说明有人在我读之后改过这一项，**重做**。

`src/hnswinsert.c:AddElementOnDisk` 附近的代码就是在做这件事：

```c
/* Set tuple version */
```

配合 `HnswLoadNeighborTids` 里的那个检查，构成一个完整的
「读-改-写」保护环。

## 5.2 层级：一个点会被分到第几层

`src/hnswutils.c:HnswInitElement`：

```c
HnswElement
HnswInitElement(char *base, ItemPointer heaptid, int m, double ml, int maxLevel, HnswAllocator * allocator)
{
	HnswElement element = HnswAlloc(allocator, sizeof(HnswElementData));

	double		uniform = pg_prng_double(&pg_global_prng_state);
	int			level = uniform == 0.0 ? maxLevel : (int) (-log(uniform) * ml);

	/* Cap level */
	if (level > maxLevel)
		level = maxLevel;

	element->heaptidsLength = 0;
	HnswAddHeapTid(element, heaptid);

	element->level = level;
	element->deleted = 0;
	/* Start at one to make it easier to find issues */
	element->version = 1;

	HnswInitNeighbors(base, element, m, allocator);
	...
```

### 5.2.1 那个对数分布

```
level = ⌊ -log(uniform) × ml ⌋
```

`uniform` 是 `[0, 1)` 上的均匀随机数，`ml` 是 `HnswGetMl(m)`：

```c
/* Optimal ML from paper */
#define HnswGetMl(m) (1 / log(m))
```

**这是论文里的最优参数**：每个点以 `1/m` 的概率落在 L0，
以 `1/m²` 的概率落在 L1，依此类推。

**为什么是这个分布？**
HNSW 的核心假设是：**数据在空间中近似均匀分布**。
在这个假设下，第 `lc` 层的点数应该是 `N / m^lc`——
层越往上，点越稀疏。

如果用均匀随机分配层数，每层点数就差不多，
上层就没有存在的意义（上层的作用是**快速跳过**大范围的搜索）。

**层数上限 `maxLevel`** 来自 `HnswGetMaxLevel(m)`（`src/hnsw.h:HnswGetMaxLevel`）：

```c
/* Ensure fits on page and in uint8 */
#define HnswGetMaxLevel(m) Min(((BLCKSZ - MAXALIGN(SizeOfPageHeaderData) - MAXALIGN(sizeof(HnswPageOpaqueData)) - offsetof(HnswNeighborTupleData, indextids) - sizeof(ItemIdData)) / (sizeof(ItemPointerData)) / (m)) - 2, 63)
```

**两个约束取小**：

1. **页装得下**：最高层的邻接元组必须能放进一个页；
2. **塞得进 uint8**：`level` 字段是 `uint8`，最大 255，
   但留了余量取 63。

**为什么邻接元组的大小决定层数上限？**
因为**最高层的那个点**（entry point）的邻接元组
必须在**一页里放得下**（因为要原子地替换）。

### 5.2.2 `uniform == 0.0` 的特判

```c
int			level = uniform == 0.0 ? maxLevel : (int) (-log(uniform) * ml);
```

`log(0)` 是负无穷，`-log(0) * ml` 会溢出成天文数字。
虽然概率是零（浮点下 `pg_prng_double` 实际返回 0 的概率极小，
但不是绝对不可能），但**特判一下更稳**。

### 5.2.3 `version` 从 1 开始

```c
/* Start at one to make it easier to find issues */
element->version = 1;
```

`version` 是 `uint8`，从 1 开始而不是 0——
**0 意味着「未初始化」**，从 1 开始能让「读到 0」直接暴露成 bug。

### 5.2.4 邻接数组怎么分配

`src/hnswutils.c:HnswInitNeighbors`：

```c
void
HnswInitNeighbors(char *base, HnswElement element, int m, HnswAllocator * allocator)
{
	int			level = element->level;
	HnswNeighborArrayPtr *neighborList = (HnswNeighborArrayPtr *) HnswAlloc(allocator, mul_size(sizeof(HnswNeighborArrayPtr), add_size(level, 1)));

	HnswPtrStore(base, element->neighbors, neighborList);

	for (int lc = 0; lc <= level; lc++)
		HnswPtrStore(base, neighborList[lc], HnswInitNeighborArray(HnswGetLayerM(m, lc), allocator));
}
```

**每一层一个 `HnswNeighborArray`**（`src/hnsw.h:HnswNeighborArray`）：

```c
struct HnswNeighborArray
{
	int			length;
	bool		closerSet;
	HnswCandidate items[FLEXIBLE_ARRAY_MEMBER];
};
```

`length` 是已用的槽位数，`closerSet` 是 closer 缓存的有效标记
（下一节讲），`items[]` 是 `HnswCandidate` 数组：

```c
typedef struct HnswCandidate
{
	HnswElementPtr element;
	float		distance;
	bool		closer;
}			HnswCandidate;
```

**每个候选点缓存了它的距离**（`distance`）和
「是否比当前选中的所有邻居都近」（`closer`）。

## 5.3 邻居怎么挑：论文的 Algorithm 4

`src/hnswutils.c:CheckElementCloser`：

```c
static bool
CheckElementCloser(char *base, HnswCandidate * e, List *r, HnswSupport * support)
{
	HnswElement eElement = HnswPtrAccess(base, e->element);
	Datum		eValue = HnswGetValue(base, eElement);
	ListCell   *lc2;

	foreach(lc2, r)
	{
		HnswCandidate *ri = lfirst(lc2);
		HnswElement riElement = HnswPtrAccess(base, ri->element);
		Datum		riValue = HnswGetValue(base, riElement);
		float		distance = HnswGetDistance(eValue, riValue, support);

		if (float4_le(distance, e->distance))
			return false;
	}

	return true;
}
```

**语义**：候选 `e` 是否**比 `r` 里的每一个都近**。

**「closer」的启发式是这个算法的关键**：
邻居不是简单地取最近的 `m` 个，而是取那些「**在某个方向上特别近**」的点——
它们能把搜索引到还没探索过的区域。

一个离所有邻居都很近的点（closer）说明它在一个**新的、更靠近查询方向的区域**，
连上它能扩展搜索范围。反过来，一个跟已有邻居差不多近的点，
连上去没有新信息。

### 5.3.1 `SelectNeighbors` 的主循环

`src/hnswutils.c:SelectNeighbors`（论文的 Algorithm 4）：

```c
static List *
SelectNeighbors(char *base, List *c, int lm, HnswSupport * support, bool *closerSet, HnswCandidate * newCandidate, HnswCandidate **pruned, bool sortCandidates)
{
	List	   *r = NIL;
	List	   *w = list_copy(c);
	...
	bool		mustCalculate = !(*closerSet);
	List	   *added = NIL;
	bool		removedAny = false;

	if (list_length(w) <= lm)
		return w;
	...
	/* Ensure order of candidates is deterministic for closer caching */
	if (sortCandidates)
	{
		if (base == NULL)
			list_sort(w, CompareCandidateDistances);
		else
			list_sort(w, CompareCandidateDistancesOffset);
	}

	while (list_length(w) > 0 && list_length(r) < lm)
	{
		/* Assumes w is already ordered desc */
		HnswCandidate *e = llast(w);

		w = list_delete_last(w);
		...
```

**几个设计点**：

**第一，候选列表 `w` 是**距离降序**的**——
所以 `llast(w)` 取的是**最近**的候选。

**第二，`if (list_length(w) <= lm) return w;`——
候选不够就全要。**这是最快的路径。

**第三，`closerSet` 缓存**：
`mustCalculate = !(*closerSet)`——如果上一轮的 closer 结论还能用，
就不用重新算。

### 5.3.2 closer 缓存怎么省下距离计算

这是这段代码最精巧的部分。

`closer` 的定义是「`e` 比 `r` 里的每一个都近」。
而 `r` 是**逐步增长**的——每加一个候选进来，
之前算出的 `closer` 可能就不准了。

pgvector 的优化（`src/hnswutils.c:SelectNeighbors`）：

```c
/* Use previous state of r and wd to skip work when possible */
if (mustCalculate)
    e->closer = CheckElementCloser(base, e, r, support);
else if (list_length(added) > 0)
{
    ...
    /*
     * If the current candidate was closer, we only need to compare it
     * with the other candidates that we have added.
     */
    if (e->closer)
    {
        e->closer = CheckElementCloser(base, e, added, support);

        if (!e->closer)
            removedAny = true;
    }
    else
    {
        /*
         * If we have removed any candidates from closer, a candidate
         * that was not closer earlier might now be.
         */
        if (removedAny)
        {
            e->closer = CheckElementCloser(base, e, r, support);
            if (e->closer)
                added = lappend(added, e);
        }
    }
}
```

**逻辑分三种情况**：

1. **`mustCalculate`（缓存不可用）**：老老实实跟 `r` 里全部比较；
2. **之前是 closer**：只需要跟**这一轮新加进来的**（`added`）比较——
   因为跟 `r` 里老的那部分的关系没变；
3. **之前不是 closer，但这一轮有人被踢出去了**（`removedAny`）：
   老结论可能反悔了，重新跟整个 `r` 比。

**`added` 只装 closer 的候选**——所以情况 2 的比较范围很小。

**这是把 O(n²) 的距离计算压成接近 O(n) 的关键。**

### 5.3.3 缓存什么时候能失效

```c
/* Cached value can only be used in future if sorted deterministically */
*closerSet = sortCandidates;
```

**只有候选被确定性排序过，缓存才能用。**

`sortCandidates` 为 `true` 时用 `CompareCandidateDistances`
或 `CompareCandidateDistancesOffset` 排序——**距离相同时用指针/偏移做 tie-breaker**：

```c
static int
CompareCandidateDistances(const ListCell *a, const ListCell *b)
{
	HnswCandidate *hca = lfirst(a);
	HnswCandidate *hcb = lfirst(b);

	if (float4_lt(hca->distance, hcb->distance))
		return 1;

	if (float4_gt(hca->distance, hcb->distance))
		return -1;

	if ((uintptr_t) HnswPtrPointer(hca->element) < (uintptr_t) HnswPtrPointer(hcb->element))
		return 1;
	...
```

**为什么必须确定性排序？**
因为 `closer` 的结论依赖于**候选被处理的顺序**。
顺序不确定 → 同样的候选集，不同的顺序 → 不同的 `r` → 不同的 `closer`。

**内存构建 vs 磁盘构建的差别**：
内存构建（`base == NULL`）用指针地址做 tie-breaker，
磁盘构建（`base != NULL`）用文件偏移。

而 `HnswFindElementNeighbors` 里给 `SelectNeighbors` 传的
`sortCandidates` 是 `false`（`src/hnswutils.c:HnswFindElementNeighbors`），注释说明了原因：

```c
/*
 * Candidates are sorted, but not deterministically. Could set
 * sortCandidates to true for in-memory builds to enable closer
 * caching, but there does not seem to be a difference in performance.
 */
```

**磁盘上的构建不开缓存**——因为磁盘上候选来自不同的页，
排序代价（读页）比省下的距离计算还贵。

但 `HnswUpdateConnection` 里传的是 `true`（`src/hnswutils.c:HnswUpdateConnection`）——
那条路径的候选已经在内存里了，排序便宜。

## 5.4 插入：一条向量怎么进图

`src/hnswinsert.c:HnswInsertTupleOnDisk`：

```c
bool
HnswInsertTupleOnDisk(Relation index, const HnswTypeInfo * typeInfo, HnswSupport * support, Datum value, ItemPointer heaptid, bool building)
{
	HnswElement entryPoint;
	HnswElement element;
	int			m;
	int			efConstruction = HnswGetEfConstruction(index);
	int			dimensions;
	LOCKMODE	lockmode = ShareLock;
	char	   *base = NULL;

	/*
	 * Get a shared lock. This allows vacuum to ensure no in-flight inserts
	 * before repairing graph. Use a page lock so it does not interfere with
	 * buffer lock (or reads when vacuuming).
	 */
	LockPage(index, HNSW_UPDATE_LOCK, lockmode);

	/* Get m, dimensions, and entry point */
	HnswGetMetaPageInfo(index, &m, &dimensions, &entryPoint);

	/* Check dimensions match index */
	HnswCheckDim(dimensions, typeInfo, support->collation, value);

	/* Create an element */
	element = HnswInitElement(base, heaptid, m, HnswGetMl(m), HnswGetMaxLevel(m), NULL);
	HnswPtrStore(base, element->value, (char *) DatumGetPointer(value));

	/* Prevent concurrent inserts when likely updating entry point */
	if (entryPoint == NULL || element->level > entryPoint->level)
	{
		/* Release shared lock */
		UnlockPage(index, HNSW_UPDATE_LOCK, lockmode);

		/* Get exclusive lock */
		lockmode = ExclusiveLock;
		LockPage(index, HNSW_UPDATE_LOCK, lockmode);

		/* Get latest entry point after lock is acquired */
		entryPoint = HnswGetEntryPoint(index);
	}

	/* Find neighbors for element */
	HnswFindElementNeighbors(base, element, entryPoint, index, support, m, efConstruction, false, building);

	/* Update graph on disk */
	UpdateGraphOnDisk(index, support, element, m, entryPoint, building);

	/* Release lock */
	UnlockPage(index, HNSW_UPDATE_LOCK, lockmode);

	return true;
}
```

### 5.4.1 三步：造点 → 找邻居 → 落盘

| 步骤 | 函数 | 干什么 |
| --- | --- | --- |
| 1 | `HnswInitElement` | 分配层级、建邻接数组 |
| 2 | `HnswFindElementNeighbors` | **在图上找邻居**（纯计算，不改盘） |
| 3 | `UpdateGraphOnDisk` | 把新点写进磁盘，并更新别人的邻接 |

**第 2 步和第 3 步是分开的**——
先在内存里把「这个点该连谁」算清楚，再一次性落盘。

### 5.4.2 `HNSW_UPDATE_LOCK`：一个页锁

`src/hnsw.h:HNSW_UPDATE_LOCK`：

```c
/* Must correspond to page numbers since page lock is used */
#define HNSW_UPDATE_LOCK 	0
#define HNSW_SCAN_LOCK		1
```

**这两个常量是「保留的页号」**——注释说明了原因：
「Must correspond to page numbers since page lock is used」。

PostgreSQL 的 `LockPage(rel, blkno, mode)` 用**页号**做锁的粒度。
pgvector 需要一个「不是真实数据页」的页号来当锁用，
所以它**保留了两个页号**：

- `HNSW_UPDATE_LOCK` = 0：插入用的锁；
- `HNSW_SCAN_LOCK` = 1：扫描用的锁。

**注意 0 号页是元页**（`HNSW_METAPAGE_BLKNO` = 0）——
但元页的内容读写不靠页锁保护（靠元页自己的 LWLock），
所以这个页号只是「借用」来做锁的标识。

### 5.4.3 共享锁 → 独占锁的升级

插入一开始拿**共享锁**（`ShareLock`）：

```c
/*
 * Get a shared lock. This allows vacuum to ensure no in-flight inserts
 * before repairing graph. Use a page lock so it does not interfere with
 * buffer lock (or reads when vacuuming).
 */
LockPage(index, HNSW_UPDATE_LOCK, lockmode);
```

**共享锁让 vacuum 能等**：vacuum 修图之前要确保没有插入在进行，
所以它拿**排他锁**——那样所有共享锁都持有者必须先退出。

**只有可能要更新入口点时才升级成独占锁**：

```c
if (entryPoint == NULL || element->level > entryPoint->level)
{
    UnlockPage(index, HNSW_UPDATE_LOCK, lockmode);
    lockmode = ExclusiveLock;
    LockPage(index, HNSW_UPDATE_LOCK, lockmode);
    entryPoint = HnswGetEntryPoint(index);
}
```

**入口点只有一个**（图里层数最高的那个点）。
只有新点的层数比它高时，入口点才会变——**这是罕见事件**。

升级之后**重新读一次入口点**（`HnswGetEntryPoint(index)`），
因为在等锁的过程中可能已经有别的插入改了它。

**这个「升级前释放、升级后重读」的写法值得记**：
如果直接持有共享锁再升级（`LockPage` 同一个页从 ShareLock 升 ExclusiveLock），
会**死锁**——两个并发插入都可能持有共享锁然后都要升级，
谁也放不了谁。**先释放再取**是 PostgreSQL 里加锁的标准做法。

### 5.4.4 `HnswFindElementNeighbors`：两阶段搜索

`src/hnswutils.c:HnswFindElementNeighbors`（论文的 Algorithm 1）：

```c
	/* 1st phase: greedy search to insert level */
	for (int lc = entryLevel; lc >= level + 1; lc--)
	{
		w = HnswSearchLayer(base, &q, ep, 1, lc, index, support, m, true, skipElement, NULL, NULL, true, NULL, &searchState);
		ep = w;
	}

	if (level > entryLevel)
		level = entryLevel;

	/* Add one for existing element */
	if (existing)
		efConstruction++;

	/* 2nd phase */
	for (int lc = level; lc >= 0; lc--)
	{
		int			lm = HnswGetLayerM(m, lc);
		List	   *neighbors;
		...
		w = HnswSearchLayer(base, &q, ep, efConstruction, lc, index, support, m, true, skipElement, NULL, NULL, true, NULL, &searchState);
		...
		neighbors = SelectNeighbors(base, lw, lm, support, &HnswGetNeighbors(base, element, lc)->closerSet, NULL, NULL, false);

		AddConnections(base, element, neighbors, lc);

		ep = w;
	}
```

**第一阶段：`ef = 1` 的贪心下降。**
从入口点开始，逐层往下，每层只找**一个**最近点。
这一阶段的目的不是找邻居，是**找到第 `level` 层的入口**。

**第二阶段：`ef = efConstruction` 的宽搜索。**
从第一阶段找到的位置开始，在**每一层**（从 `level` 到 0）都做一次
宽搜索，拿到候选集，再用 `SelectNeighbors` 挑出该连的邻居。

**为什么第一阶段用 `ef=1`？**
上层的作用就是**快速定位**——不需要候选集，只需要「往哪走」。
用 `ef=1` 走完上层省下大量距离计算。

**为什么第二阶段用 `ef=efConstruction`？**
下层要连边，候选集越宽，选出来的邻居质量越高。
`efConstruction` 就是建图质量与速度的旋钮（L2 讲过它是 reloption）。

### 5.4.5 候选要先剔除「正在被删除的」

```c
/* Elements being deleted or skipped can help with search */
/* but should be removed before selecting neighbors */
if (!inMemory)
    lw = RemoveElements(base, lw, skipElement);
```

**正在被 vacuum 删除的点，仍然可以参与搜索**（它还在图上，还连着边），
但**不能被选为新邻居**（马上就要没了，连上去没意义）。

`RemoveElements`（`src/hnswutils.c:RemoveElements`）做两件事：

```c
		/* Skip self for vacuuming update */
		if (skipElement != NULL && hce->blkno == skipElement->blkno && hce->offno == skipElement->offno)
			continue;

		if (hce->heaptidsLength != 0)
			w2 = lappend(w2, hc);
```

`heaptidsLength == 0` 表示这个点**没有任何有效的堆 TID**——
它的所有堆记录都被删了，它本身已经是死点。

### 5.4.6 `AddConnections`：只加自己这一侧

```c
static void
AddConnections(char *base, HnswElement element, List *neighbors, int lc)
{
	ListCell   *lc2;
	HnswNeighborArray *a = HnswGetNeighbors(base, element, lc);

	foreach(lc2, neighbors)
		a->items[a->length++] = *((HnswCandidate *) lfirst(lc2));
}
```

**这一步只把新点连向它的邻居**（新点 → 邻居）。

**反向的边（邻居 → 新点）在 `UpdateGraphOnDisk` 里补**——
`HnswUpdateNeighborsOnDisk` 遍历新点的每个邻居，
给它们**也**加一条指向新点的边。

`src/hnswinsert.c:HnswUpdateNeighborsOnDisk`：

```c
for (int lc = e->level; lc >= 0; lc--)
{
    int			lm = HnswGetLayerM(m, lc);
    HnswNeighborArray *neighbors = HnswGetNeighbors(base, e, lc);

    for (int i = 0; i < neighbors->length; i++)
    {
        HnswCandidate *hc = &neighbors->items[i];
        HnswElement neighborElement = HnswPtrAccess(base, hc->element);
        int			idx;

        idx = GetUpdateIndex(neighborElement, e, hc->distance, m, lm, lc, index, support, updateCtx);

        /* New element was not selected as a neighbor */
        if (idx == -1)
            continue;

        UpdateNeighborOnDisk(neighborElement, e, idx, m, lm, lc, index, building);
    }
}
```

**`GetUpdateIndex` 有三种返回值**（`src/hnswinsert.c:GetUpdateIndex`）：

| 返回值 | 含义 | 后续动作 |
| --- | --- | --- |
| `idx >= 0` | 邻居有空位（或挤掉了别人），槽位下标是 `idx` | `UpdateNeighborOnDisk` 写进去 |
| `-1` | 新元素**没被选上**（邻居那边选了更近的） | `continue`，什么都不做 |
| `-2` | 邻居的邻接数组**还没满** | `UpdateNeighborOnDisk` 直接追加 |

「没被选上」这个分支很重要：
**HNSW 的边不是强制的双向对称**——
新点连了 A，但 A 可能因为有更近的候选而不连新点。
这种不对称是算法本身的行为，不是 bug。

**为什么重新加载邻居的邻接数组？**
`GetUpdateIndex` 里第一件事就是：

```c
/*
 * Get latest neighbors since they may have changed. Do not lock yet since
 * selecting neighbors can take time. Could use optimistic locking to
 * retry if another update occurs before getting exclusive lock.
 */
neighbors = HnswLoadNeighbors(element, index, m, lm, lc);
```

**「先读后锁」**——读的时候不拿锁（选邻居可能耗时很久），
拿锁是在真正写的时候。注释里明说了这是**乐观锁**，
并发冲突时靠 `version` 检查发现并重做。

**这就是 HNSW 的「双向连接」**：
图是无向的，但插入是分两步完成的。

## 5.5 落盘：两个元组分两页放

`src/hnswinsert.c:AddElementOnDisk`：

```c
	/* Calculate sizes */
	etupSize = HNSW_ELEMENT_TUPLE_SIZE(VARSIZE_ANY(HnswPtrAccess(base, e->value)));
	ntupSize = HNSW_NEIGHBOR_TUPLE_SIZE(e->level, m);
	combinedSize = etupSize + ntupSize + sizeof(ItemIdData);
	maxSize = HNSW_MAX_SIZE;
	minCombinedSize = etupSize + HNSW_NEIGHBOR_TUPLE_SIZE(0, m) + sizeof(ItemIdData);
```

**`minCombinedSize` 用的是 level 0 的邻接元组大小**——
因为**每个点都必须有 L0 层的邻接**（L0 是必有的层）。

### 5.5.1 找空间的四级降级

`src/hnswinsert.c:AddElementOnDisk` 的循环，按优先级：

1. **FSM**（如果 `useFsm`）：`GetPageWithFreeSpace(index, etupSize)`；
2. **当前插入页**：`GetInsertPage(index)`；
3. **快路径**：一页能同时装下两个元组（`combinedSize`）；
4. **复用已删除元素的空间**：`HnswFreeOffset`。

第 4 步是 `HnswFreeOffset`（`src/hnswinsert.c:HnswFreeOffset`）——
它扫页里的**已删除元素元组**，看能不能把空间回收利用。

**为什么元素元组和邻接元组可能在不同的页？**
因为一个元素元组（带向量）可能很大，一个邻接元组也可能很大，
但它们**不要求在同一页**。`HnswFreeOffset` 里明确处理了这种情况：

```c
if (neighborPage == elementPage)
{
    *nbuf = buf;
    *npage = page;
}
else
{
    *nbuf = ReadBuffer(index, neighborPage);
    LockBuffer(*nbuf, BUFFER_LOCK_EXCLUSIVE);
    ...
}
```

**空间也要分开算**：

```c
/*
 * Calculate free space individually since tuples are overwritten
 * individually (in separate calls to PageIndexTupleOverwrite)
 */
pageFree = ItemIdGetLength(eitemid) + PageGetExactFreeSpace(page);
npageFree = ItemIdGetLength(nitemid);
```

**为什么用 `PageGetExactFreeSpace` 而不是 `PageGetFreeSpace`？**
后者会把页尾的**行指针数组**也算进去，
但复用已删除元组时行指针是**原地覆盖**的，不需要额外的行指针槽位。

### 5.5.2 FSM 的尝试次数上限

```c
#define HNSW_MAX_FSM_TRIES 3
```

```c
if (tryFsm && fsmTries < HNSW_MAX_FSM_TRIES)
{
    currentPage = GetPageWithFreeSpace(index, etupSize);
    fsmHistory[fsmTries++] = currentPage;

    /*
     * Even if a page is returned, it may not be possible to add the
     * tuples (see HnswFreeOffset for details), so avoid trying the
     * same page again
     */
    if (BlockNumberIsValid(currentPage))
    {
        for (int i = 0; i < fsmTries - 1; i++)
        {
            if (fsmHistory[i] == currentPage)
            {
                currentPage = InvalidBlockNumber;
                break;
            }
        }
    }
    ...
```

**FSM 最多试 3 次，且不重复试同一个页**。

**为什么要去重？**
因为 FSM 只知道「这一页有多少空闲字节」，
**不知道「这一页能不能同时装下两个元组」**。
所以 FSM 可能反复返回同一个「空间够但装不下」的页。

**用 `fsmHistory` 记住试过的页**，重复就跳过。

## 5.6 边界与小结

本文只讲**图的构造与插入**。它没讲：

- 查询怎么走这张图 → [搜索、迭代扫描与 vacuum](./../search-and-maintenance/index.md)（同阶段下一篇）
- IVFFlat 的倒排怎么建 → L4
- SQL 表面 → L5

八条带走的：

1. **图用两种元组**：元素元组（向量 + 10 个堆 TID）与邻接元组（邻居 TID 数组）。
   分开是因为长度差别巨大且更新频率不同——改边不该重写向量。
2. **邻接元组的大小是 `(level + 2) × m` 个 TID**，
   因为 L0 有 `2m` 条边而上面每层 `m` 条。
3. **`heaptids[10]` 是为了扛住 HOT 更新**：
   向量没变时不必改索引，只是堆 TID 换了一个。
4. **`version` 字段是乐观并发控制**：
   读-改-写之间如果版本变了，判定为失效重做。
5. **层级按对数分布随机分配**（`-log(uniform) × ml`，`ml = 1/log(m)`），
   上层稀疏是为了「快速跳过」；上限由「页装得下」与「塞得进 uint8」共同决定。
6. **`SelectNeighbors` 靠 closer 启发式挑邻居**——
   不是取最近的 `m` 个，而是取「在某个方向上特别近」的点；
   closer 缓存把 O(n²) 的距离计算压到接近 O(n)，
   但**只有确定性排序时缓存才有效**。
7. **插入分三步**：造点 → 找邻居（纯计算）→ 落盘；
   两阶段搜索——上层用 `ef=1` 贪心下降定位，下层用 `ef=efConstruction` 宽搜索选邻居。
8. **`HNSW_UPDATE_LOCK` 是借用的页号**：
   插入用共享锁，只有可能要更新入口点时才升级成独占锁，
   **升级前必须先释放**（否则两个并发插入互相等死）。

## 引用

本文涉及的结构体、宏与函数，均取自 pgvector 源码
（`/Users/growduduan/cwork/pgvector`，`git describe` = `v0.8.7-147-g11d2b80`，
HEAD = `11d2b80`，核对时间：2026-12-04）：

| 事实 | 出处 |
| --- | --- |
| `HnswElementTupleData` 与 `HnswNeighborTupleData` 的字段 | `src/hnsw.h:HnswElementTupleData` |
| `HnswCandidate` / `HnswNeighborArray` | `src/hnsw.h:HnswCandidate` |
| `HNSW_HEAPTIDS` = 10 与 HOT 更新的关系 | `src/hnsw.h:HNSW_HEAPTIDS` |
| `HNSW_UPDATE_LOCK` / `HNSW_SCAN_LOCK` 是保留的页号 | `src/hnsw.h:HNSW_METAPAGE_BLKNO` |
| `HnswGetLayerM`（L0 是 2m）与 `HnswGetMl` | `src/hnsw.h:HnswGetLayerM` |
| `HnswGetMaxLevel` 的两个约束 | `src/hnsw.h:HnswGetMaxLevel` |
| `HNSW_NEIGHBOR_TUPLE_SIZE` 的 `(level + 2)` 系数 | `src/hnsw.h:HNSW_NEIGHBOR_TUPLE_SIZE` |
| `HnswInitElement` 的对数分布与 `version` 从 1 开始 | `src/hnswutils.c:HnswInitElement` |
| `HnswInitNeighbors` 逐层分配邻接数组 | `src/hnswutils.c:HnswInitNeighbors` |
| `HnswSetNeighborTuple` 实际写入的 TID 个数 | `src/hnswutils.c:HnswSetNeighborTuple` |
| `HnswLoadNeighborTids` 对 `ntup->count` 的校验 | `src/hnswutils.c:HnswLoadNeighborTids` |
| `CheckElementCloser` 的语义 | `src/hnswutils.c:CheckElementCloser` |
| `SelectNeighbors` 的 closer 缓存三分支 | `src/hnswutils.c:SelectNeighbors` |
| closer 缓存只在确定性排序时有效 | 同上 |
| `CompareCandidateDistances` 的 tie-breaker | `src/hnswutils.c:CompareCandidateDistances` |
| `HnswFindElementNeighbors` 的两阶段搜索 | `src/hnswutils.c:HnswFindElementNeighbors` |
| `RemoveElements` 剔除被删除的元素 | `src/hnswutils.c:RemoveElements` |
| `AddConnections` 只加自己这一侧 | `src/hnswutils.c:AddConnections` |
| `HnswInsertTupleOnDisk` 的三步与锁升级 | `src/hnswinsert.c:HnswInsertTupleOnDisk` |
| `HnswFreeOffset` 复用已删除元素的空间 | `src/hnswinsert.c:HnswFreeOffset` |
| `HNSW_MAX_FSM_TRIES` = 3 与 `fsmHistory` 去重 | `src/hnswinsert.c:HNSW_MAX_FSM_TRIES`、`src/hnswinsert.c:AddElementOnDisk` |
| `UpdateGraphOnDisk` 的四步 | `src/hnswinsert.c:UpdateGraphOnDisk` |
