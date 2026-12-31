---
description: "HNSW 怎么把一次 ORDER BY 查询变成近似最近邻？本文拆开论文 Algorithm 5 的搜索流程、ef_search 怎么决定候选队列大小、迭代扫描（strict / relaxed）怎么在过滤掉太多行后继续凑数、以及 vacuum 的五遍修复流程怎么把图里的死点与断边修好。"
---
# 搜索、迭代扫描与 vacuum：一次 ORDER BY 查询怎么走完这张图

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 深挖文。拆开 pgvector 的 HNSW 查询路径：论文 Algorithm 5 的两段式搜索（上层 `ef=1` 贪心下降 + L0 层 `ef=ef_search` 宽搜索）、`HnswSearchLayer` 里 C/W 两个 pairingheap 的分工与 `ef` 截断、迭代扫描的三种模式（off / relaxed_order / strict_order）与 `discarded` 堆怎么接续、`hnsw.max_scan_tuples` 与 `work_mem` 两条终止条件；以及 vacuum 的五遍流程（RemoveHeapTids / RepairGraph / RepairDeleting / ConfirmRepaired / MarkDeleted）怎么把死点与断边修好。所有行号锚定 pgvector `v0.8.7-147-g11d2b80`（commit `11d2b80`）。 | 2026-12-04 |

> 本文是「pgvector 源码内核」合集 L3 系列的第二篇。同系列上一篇：
> [HNSW 的图结构与插入](./../graph-structure-and-insert/index.md)
>
> 同合集的 L2 系列：
> [类型适配表](../../L2-index-framework/type-adaptation-tables/index.md)、
> [索引访问方法](../../L2-index-framework/index-access-methods/index.md)
>
> 本文所有行号基于 `/Users/growduduan/cwork/pgvector`，
> `git describe` = `v0.8.7-147-g11d2b80`，HEAD = `11d2b80`。
>
> **本文不讨论**：图怎么长出来（上一篇）、IVFFlat（L4）、SQL 表面（L5）。
> 这里只回答：**一次 `ORDER BY embedding <-> $1 LIMIT 10` 怎么走完这张图。**

## 6.1 查询分两段

`src/hnswscan.c:GetScanItems`（论文的 Algorithm 5）：

```c
/*
 * Algorithm 5 from paper
 */
static List *
GetScanItems(IndexScanDesc scan, Datum value)
{
	...
	ep = list_make1(HnswEntryCandidate(base, entryPoint, q, index, support, false));

	for (int lc = entryPoint->level; lc >= 1; lc--)
	{
		w = HnswSearchLayer(base, q, ep, 1, lc, index, support, m, false, NULL, NULL, NULL, true, NULL, &so->searchState);
		ep = w;
	}

	return HnswSearchLayer(base, q, ep, hnsw_ef_search, 0, index, support, m, false, NULL, &so->v, hnsw_iterative_scan != HNSW_ITERATIVE_SCAN_OFF ? &so->discarded : NULL, true, &so->tuples, &so->searchState);
}
```

**两段，一目了然**：

| 段 | 层 | `ef` | 目的 |
| --- | --- | --- | --- |
| 上层 | `entryPoint->level` → 1 | **1** | 贪心下降，找到 L0 的入口 |
| L0 | 0 | **`hnsw_ef_search`** | 宽搜索，收集候选 |

**上层用 `ef=1`**——每层只保留一个最近点。
上层的作用是「快速跳过」，不需要候选集。

**L0 用 `ef=ef_search`**——这才是真正决定召回率的地方。
`ef_search` 越大，候选越多，召回越高，延迟也越高。

**注意入口点是 `entryPoint`**（图里层数最高的那个点），
从它开始往下走。

## 6.2 `HnswSearchLayer`：论文的 Algorithm 2

`src/hnswutils.c:HnswSearchLayer` 是整个 HNSW 的核心。

```c
/*
 * Algorithm 2 from paper
 */
List *
HnswSearchLayer(char *base, HnswQuery * q, List *ep, int ef, int lc, Relation index, HnswSupport * support, int m, bool inserting, HnswElement skipElement, visited_hash * v, pairingheap **discarded, bool initVisited, int64 *tuples, HnswSearchState * searchState)
{
	List	   *w = NIL;
	pairingheap *C = pairingheap_allocate(CompareNearestCandidates, NULL);
	pairingheap *W = pairingheap_allocate(CompareFurthestCandidates, NULL);
	int			wlen = 0;
	...
```

### 6.2.1 两个堆的分工

| 堆 | 比较函数 | 装的什么 |
| --- | --- | --- |
| `C` | `CompareNearestCandidates` | **候选**（最近的在前） |
| `W` | `CompareFurthestCandidates` | **结果**（最远的在前） |

**论文里的两个集合**：
- `C` = 候选集合（还没展开的）
- `W` = 已找到的结果集合

**`W` 用「最远在前」**——这样 `pairingheap_first(W)` 立刻就是
「当前结果里最差的那个」，
而 `ef` 的截断就是「当结果超过 `ef` 个，踢掉最差的那个」。

### 6.2.2 主循环的两个终止条件

```c
while (!pairingheap_is_empty(C))
{
    HnswSearchCandidate *c = HnswGetSearchCandidate(c_node, pairingheap_remove_first(C));
    HnswSearchCandidate *f = HnswGetSearchCandidate(w_node, pairingheap_first(W));
    HnswElement cElement;

    if (float8_gt(c->distance, f->distance))
        break;
    ...
```

**外层终止条件**：`c->distance > f->distance`——
**候选里最近的都比结果里最差的还远，就停。**

这是贪心的核心不变式：**一旦「最近的候选」都追不上「最差的结果」，
再往下走也不可能找到更好的。**

**内层终止条件**（`src/hnswutils.c:HnswSearchLayer`）：

```c
if (inMemory)
{
    if (searchState->visited >= searchState->unvisitedLength)
        break;

    eElement = searchState->unvisited[searchState->visited++].element;
    eDistance = GetElementDistance(base, eElement, q, support);
}
```

**内存构建**：遍历完这个点的邻居就停。
**磁盘构建**：`HnswSearchNextBuffer` 返回无效 buffer 就停。

### 6.2.3 `alwaysAdd`：`ef` 没满时的特例

```c
bool		alwaysAdd = wlen < ef;
```

```c
if (!(float8_lt(eDistance, f->distance) || alwaysAdd))
{
    ...
    continue;
}
```

**结果集还没满 `ef` 个时，一律收下**——
哪怕这个候选比结果里最差的还远。

**为什么？** 因为结果集不满的时候，「最差的那个」没有意义
（队列还没满，谈不上淘汰）。等满了之后才开始比较。

**`ef` 满了之后的截断**（`src/hnswutils.c:HnswSearchLayer`）：

```c
if (CountElement(skipElement, eElement))
{
    wlen++;

    /* No need to decrement wlen */
    if (wlen > ef)
    {
        HnswSearchCandidate *d = HnswGetSearchCandidate(w_node, pairingheap_remove_first(W));

        if (discarded != NULL)
            pairingheap_add(*discarded, &d->w_node);
    }
}
```

**被踢掉的那个候选进了 `discarded` 堆**——
**这正是迭代扫描的原料**（6.4 节讲）。

**`CountElement` 这个包装**（`src/hnswutils.c:CountElement`）：

```c
static inline bool
CountElement(HnswElement skipElement, HnswElement e)
{
	if (skipElement == NULL)
		return true;

	/* Ensure does not access heaptidsLength during in-memory build */
	pg_memory_barrier();

	/* Keep scan-build happy on Mac x86-64 */
	Assert(e);

	return e->heaptidsLength != 0;
}
```

**正在被删除的点不计入 `ef`**。
注释说明了原因：

> Do not count elements being deleted towards ef when vacuuming. It would be ideal to do this for inserts as well, but this could affect insert performance.

`pg_memory_barrier()` 是**内存屏障**——
确保并发写入的 `heaptidsLength` 可见。
这是并行构建时的正确性保证。

假设从 E 进图，A 比 B 近，但通向最近点 C 的边在 B 上。把[底层搜索](/labs/pgvector/#hnsw)的 `ef_search` 从 1 调到 2，看看 B 什么时候进了待扩展队列。

### 6.2.4 内存构建 vs 磁盘构建

`src/hnswutils.c:HnswSearchLayer`：

```c
if (inMemory)
    HnswLoadUnvisitedFromMemory(base, cElement, searchState->unvisited, &searchState->unvisitedLength, v, lc, localNeighborhood, neighborhoodSize);
else
    HnswLoadUnvisitedFromDisk(cElement, searchState->unvisited, &searchState->unvisitedLength, v, index, m, lm, lc, searchState);
```

**内存构建**（`index == NULL`，建索引时）：
邻接数组在内存里，直接 `memcpy` 一份到本地缓冲区。

`src/hnswutils.c:HnswLoadUnvisitedFromMemory`：

```c
	/* Get the neighborhood at layer lc */
	HnswNeighborArray *neighborhood = HnswGetNeighbors(base, element, lc);

	/* Copy neighborhood to local memory */
	LWLockAcquire(&element->lock, LW_SHARED);
	memcpy(localNeighborhood, neighborhood, neighborhoodSize);
	LWLockRelease(&element->lock);
```

**持共享锁拷一份**——因为并行构建时别的 worker 可能正在改它。
拷出来之后立刻放锁，后面遍历的是本地副本。

**磁盘构建**（查索引时）：
邻接数据在页里，要读页。

`src/hnswutils.c:HnswLoadUnvisitedFromDisk` 的 `HnswLoadUnvisitedFromDisk` 里有一处关键：

```c
	if (HnswLoadNeighborTids(element, indextids, index, m, lm, lc))
    {
        for (int i = 0; i < lm; i++)
        {
            ItemPointer indextid = &indextids[i];
            bool		found;

            if (!ItemPointerIsValid(indextid))
                break;

            tidhash_insert(v->tids, *indextid, &found);
            ...
```

**遇到无效 TID 就 `break`**——
因为邻接元组里的无效 TID 是**连续排在末尾**的
（`HnswSetNeighborTuple` 里没填满的槽位都设成 invalid）。

### 6.2.5 `visited_hash`：三种实现对应三种场景

`src/hnswutils.c:AddToVisited`：

```c
static inline void
AddToVisited(char *base, visited_hash * v, HnswElementPtr elementPtr, bool inMemory, bool *found)
{
	if (!inMemory)
	{
		HnswElement element = HnswPtrAccess(base, elementPtr);
		ItemPointerData indextid;

		ItemPointerSet(&indextid, element->blkno, element->offno);
		tidhash_insert(v->tids, indextid, found);
	}
	else if (base != NULL)
	{
		HnswElement element = HnswPtrAccess(base, elementPtr);

		offsethash_insert_hash(v->offsets, HnswPtrOffset(elementPtr), element->hash, found);
	}
	else
	{
		HnswElement element = HnswPtrAccess(base, elementPtr);

		pointerhash_insert_hash(v->pointers, (uintptr_t) HnswPtrPointer(elementPtr), element->hash, found);
	}
}
```

**三种哈希表**（`src/hnsw.h:pointers`）：

| 场景 | 表 | 键 |
| --- | --- | --- |
| 磁盘查询 | `tidhash` | 索引内 TID（块号 + 偏移） |
| 磁盘并行构建 | `offsethash` | 文件偏移 |
| 内存构建 | `pointerhash` | 内存指针 |

**为什么磁盘查询用 TID 而不是偏移？**
因为 TID 在并行构建时可以**跨 worker 通用**——
两个 worker 看到同一个点，算出来的 TID 是一样的。

**`element->hash` 是预计算的**（`PrecomputeHash`，`src/hnswutils.c:PrecomputeHash`）——
哈希表要比较键的哈希值，预先算好省一次寻址。

### 6.2.6 读流与预取

`src/hnsw.h:HNSW_USE_READ_STREAM`：

```c
#if PG_VERSION_NUM >= 190000
#define HNSW_USE_READ_STREAM
#elif defined(USE_PREFETCH)
#define HNSW_USE_PREFETCH
#endif
```

**PG 19+ 用 `ReadStream`（顺序读优化）**，
更早的版本用 `PrefetchBuffer`（预取）。

PG 19 之前，`HnswSearchNextBuffer`（`src/hnswutils.c:HnswSearchNextBuffer`）
自己维护一个预取列表：

```c
searchState->maxPrefetch = Min(ioConcurrency, HNSW_MAX_M * 2);
searchState->prefetched = palloc_array_checked(ItemPointerData, HNSW_MAX_M * 2);
```

**预取深度上限是 `2 × HNSW_MAX_M`**（= 200），
且不超过当前 IO 并发度。

**为什么要预取？**
HNSW 的访问模式是「随机读一堆页」——
磁盘上是完全随机的 I/O。预取能把这些读**并行发起**，
隐藏延迟。

### 6.2.7 扫描时的 MVCC 要求

`src/hnswscan.c:hnswgettuple`：

```c
/* Safety check */
if (scan->orderByData == NULL)
    elog(ERROR, "cannot scan hnsw index without order");

/* Requires MVCC-compliant snapshot as not able to maintain a pin */
/* https://www.postgresql.org/docs/current/index-locking.html */
if (!IsMVCCSnapshot(scan->xs_snapshot))
    elog(ERROR, "non-MVCC snapshots are not supported with hnsw");
```

**两个硬性要求**：

1. **必须有 ORDER BY**（L2 讲过 `amcanorderbyop`）；
2. **必须是 MVCC 快照**。

**为什么第二种？**
HNSW 的查询**要读很多页**，而且读的顺序是「先上层后下层」——
没法在整个查询期间持有页锁（pin）。
PostgreSQL 的规则是：**不能保持 pin 的索引扫描必须用 MVCC 快照**
（否则需要 `SnapshotDirty` 之类的特殊快照，可能返回不一致的结果）。

**`REPEATABLE READ` 下的快照是 MVCC 的，没问题；
`READ COMMITTED` 下每条语句一个快照，也是 MVCC 的。**
真正不支持的是 `SnapshotAny` 之类的场景。

## 6.3 查询值的归一化

`src/hnswscan.c:GetScanValue`：

```c
static Datum
GetScanValue(IndexScanDesc scan)
{
	HnswScanOpaque so = (HnswScanOpaque) scan->opaque;
	Datum		value;

	if (scan->orderByData->sk_flags & SK_ISNULL)
		value = PointerGetDatum(NULL);
	else
	{
		value = scan->orderByData->sk_argument;

		/* Value should not be compressed or toasted */
		Assert(!VARATT_IS_COMPRESSED(DatumGetPointer(value)));
		Assert(!VARATT_IS_EXTENDED(DatumGetPointer(value)));

		/* Normalize if needed */
		if (so->support.normprocinfo != NULL)
			value = HnswNormValue(so->typeInfo, so->support.collation, value);
	}

	return value;
}
```

**查询值也要归一化**——与插入时一样（`HnswFormIndexValue`）。

**这正是 L2 那条结论的兑现**：
索引里存的是归一化后的值，查询时也必须归一化，
两边才在同一个空间里。

**两个 Assert**：查询值不能是压缩的或 TOAST 过的
（`VARATT_IS_COMPRESSED` / `VARATT_IS_EXTENDED`）。
因为归一化要直接访问它的元素。

## 6.4 迭代扫描：过滤掉太多行怎么办

### 6.4.1 问题

`SELECT * FROM items WHERE category = 'x' ORDER BY embedding <-> $1 LIMIT 10`

**索引返回 10 条最近的，其中只有 2 条 `category = 'x'`**——
结果只有 2 行，不是 10 行。

因为**过滤发生在索引扫描之后**：索引不知道 `category` 的存在。

### 6.4.2 三个模式

`src/hnsw.h:HnswIterativeScanMode`：

```c
typedef enum HnswIterativeScanMode
{
	HNSW_ITERATIVE_SCAN_OFF,
	HNSW_ITERATIVE_SCAN_RELAXED,
	HNSW_ITERATIVE_SCAN_STRICT
}			HnswIterativeScanMode;
```

| 模式 | 行为 | 代价 |
| --- | --- | --- |
| `off` | 只扫一轮，返回的就是索引给的 | 最快，召回可能不满 |
| `relaxed_order` | 继续扫，凑够行数，**顺序可能不准** | 中等 |
| `strict_order` | 继续扫，**保证是真正的 top-k** | 最贵 |

### 6.4.3 `discarded` 堆：被踢掉的候选

上一节说过，搜索时超过 `ef` 会被踢掉最差的候选。
迭代扫描把这些**踢掉的候选存起来**（`pairingheap_add(*discarded, &d->w_node)`），
下次扫描从它们接着往下走。

`src/hnswscan.c:ResumeScanItems`：

```c
static List *
ResumeScanItems(IndexScanDesc scan)
{
	HnswScanOpaque so = (HnswScanOpaque) scan->opaque;
	Relation	index = scan->indexRelation;
	List	   *ep = NIL;
	char	   *base = NULL;
	int			batch_size = hnsw_ef_search;

	if (pairingheap_is_empty(so->discarded))
		return NIL;

	/* Get next batch of candidates */
	for (int i = 0; i < batch_size; i++)
	{
		HnswSearchCandidate *sc;

		if (pairingheap_is_empty(so->discarded))
			break;

		sc = HnswGetSearchCandidate(w_node, pairingheap_remove_first(so->discarded));

		ep = lappend(ep, sc);
	}

	return HnswSearchLayer(base, &so->q, ep, batch_size, 0, index, &so->support, so->m, false, NULL, &so->v, &so->discarded, false, &so->tuples, &so->searchState);
}
```

**每次续扫取 `ef_search` 个候选**当新的入口点，
再跑一遍 `HnswSearchLayer`——**这次 `initVisited` 是 `false`**，
因为 `visited` 集合要**跨轮保留**（`&so->v`）。

**这就让搜索能继续往图深处走**，而不只是重复第一轮。

### 6.4.4 两条终止条件

`src/hnswscan.c:hnswgettuple`：

```c
if (list_length(so->w) == 0)
{
    if (hnsw_iterative_scan == HNSW_ITERATIVE_SCAN_OFF)
        break;

    /* Empty index */
    if (so->discarded == NULL)
        break;

    /* Reached max number of tuples or memory limit */
    if (so->tuples >= hnsw_max_scan_tuples || MemoryContextMemAllocated(so->tmpCtx, false) > so->maxMemory)
    {
        if (pairingheap_is_empty(so->discarded))
            break;

        /* Return remaining tuples */
        so->w = lappend(so->w, HnswGetSearchCandidate(w_node, pairingheap_remove_first(so->discarded)));
    }
    else
    {
        ...
        so->w = ResumeScanItems(scan);
        ...
    }

    if (list_length(so->w) == 0)
        break;
}
```

**终止条件一：扫够了行数**
`so->w` 非空就继续返回，不需要再扫。

**终止条件二：触到上限**
- `so->tuples >= hnsw_max_scan_tuples`（默认 20000）；
- 或者内存超了 `so->maxMemory`。

**触到上限时，把 `discarded` 里剩下的全部返回**——
宁可多给一些（顺序可能不准），也不能给不满。

### 6.4.5 内存上限怎么算

`src/hnswscan.c:hnswbeginscan`：

```c
	/* Calculate max memory */
	/* Add 256 extra bytes to fill last block when close */
	maxMemory = (double) work_mem * hnsw_scan_mem_multiplier * 1024.0 + 256;
	so->maxMemory = Min(maxMemory, (double) (SIZE_MAX / 2));
```

**是 `work_mem` 的倍数**（`hnsw.scan_mem_multiplier` 默认 1）。

**那个 `+ 256`** 的注释说得很清楚：
「Add 256 extra bytes to fill last block when close」——
填充最后一个内存块时会有一点额外开销，所以预留一点余量。

**临时内存上下文故意开得很小**（`src/hnswscan.c:hnswbeginscan`）：

```c
	/*
	 * Use a lower max allocation size than default to allow scanning more
	 * tuples for iterative search before exceeding work_mem
	 */
	so->tmpCtx = AllocSetContextCreate(CurrentMemoryContext,
									   "Hnsw scan temporary context",
									   0, 8 * 1024, 256 * 1024);
```

**`minBlockSize = 0`**——每次分配都单独占一块，
不会因为「凑不够一个块」而浪费空间。

### 6.4.6 strict_order 怎么保证顺序

`src/hnswscan.c:hnswgettuple`：

```c
if (hnsw_iterative_scan == HNSW_ITERATIVE_SCAN_STRICT)
{
    if (float8_lt(sc->distance, so->previousDistance))
        continue;

    so->previousDistance = sc->distance;
}
```

**记住上一个返回的距离**。
如果当前候选比上一个**更近**，就跳过它。

**为什么？**
因为迭代扫描是**分批**返回的——第一批返回的是第 1–10 名，
第二批可能包含第 5 名（第一批时被 `ef` 截断踢掉了）。

**strict 模式保证「返回的距离单调不减」**——
但它会**跳过**那些距离更近的候选，所以可能漏掉真正的 top-k 里的某些项。

`so->previousDistance` 在 `hnswrescan` 里初始化为
`-get_float8_infinity()`（`src/hnswscan.c:hnswrescan`）——负无穷，
保证第一个候选不会被跳过。

## 6.5 vacuum：五遍修复

`src/hnswvacuum.c:hnswbulkdelete`：

```c
IndexBulkDeleteResult *
hnswbulkdelete(IndexBulkDeleteResult *info, ...)
{
	...
	/* Pass 1: Remove heap TIDs */
	HnswBench("RemoveHeapTids", RemoveHeapTids(&vacuumstate));

	/* Pass 2: Repair graph */
	HnswBench("RepairGraph", RepairGraph(&vacuumstate));

	/* Pass 3: Repair deleting */
	HnswBench("RepairDeleting", RepairDeleting(&vacuumstate));

	/* Pass 4: Confirm repaired */
	HnswBench("ConfirmRepaired", ConfirmRepaired(&vacuumstate));

	/* Pass 5: Mark as deleted */
	HnswBench("MarkDeleted", MarkDeleted(&vacuumstate));
	...
}
```

**五遍，每遍一个职责**：

| 遍 | 干什么 |
| --- | --- |
| 1 | 把失效的堆 TID 从 `heaptids[]` 里摘掉 |
| 2 | 修图：给死点重连边，给活点补边 |
| 3 | 处理「正在删除」的元素 |
| 4 | 确认修好了（自检） |
| 5 | 把彻底死掉的元素标记为 `deleted` |

### 6.5.1 第一遍：摘掉失效的堆 TID

`RemoveHeapTids`（`src/hnswvacuum.c:RemoveHeapTids`）扫全索引，
对每个元素检查它的 `heaptids[]`：
**用 `callback` 问 PostgreSQL「这个 TID 还活着吗」**，
死的就摘掉。

**摘完如果 `heaptidsLength` 变成 0，这个点就是死点**。

**入口点要特殊处理**——注释说：

> OK to remove for entry point, since always considered for searches and inserts

**入口点即使死透了也可以摘**，
因为它是「总是被搜索和插入考虑」的特殊角色，
后面会有专门的 `RepairGraphEntryPoint` 处理它。

### 6.5.2 第二遍：修图

`RepairGraph`（`src/hnswvacuum.c:RepairGraph`）的第一件事是**等插入停下来**：

```c
	/*
	 * Wait for inserts to complete. Inserts before this point may have
	 * neighbors about to be deleted. Inserts after this point will not.
	 */
	LockPage(index, HNSW_UPDATE_LOCK, ExclusiveLock);
	UnlockPage(index, HNSW_UPDATE_LOCK, lockmode);
```

**拿排他锁再立刻放掉**——这就是一个**屏障**：
它要等到所有持有共享锁的插入都退出，
从而保证「从这一刻起，不会再有新的插入产生指向待删元素的边」。

**这正是 L3 第一篇讲的 `HNSW_UPDATE_LOCK` 的用途**：
插入持共享锁，vacuum 用排他锁等它们全部退出。

**然后 `RepairGraphEntryPoint` 先修入口点**，
再逐页扫过去修普通元素。

**每个元素的修复逻辑**（`src/hnswvacuum.c:RepairGraphElement` 的 `RepairGraphElement`）：
如果这个元素「缺邻居」（`NeedsUpdated`），
就用 `HnswFindElementNeighbors` 重新找一批邻居连上。

### 6.5.3 第四遍：确认修好了

`ConfirmRepaired`（`src/hnswvacuum.c:ConfirmRepaired`）是**自检**——
再扫一遍，确认没有元素还指着已删除的元素。

**为什么需要？**
因为修图过程中可能有并发修改（虽然插入被挡住了，
但读还在进行）。这一遍是「修完再确认」。

## 6.6 两种索引的对比

这一篇看到的东西，正好能对照 L4 要讲的 IVFFlat：

| | HNSW | IVFFlat |
| --- | --- | --- |
| 结构 | 分层图 | 倒排 list |
| 查询代价随什么变 | `ef_search`（候选队列大小） | `probes`（探几个桶） |
| 内存占用 | 大（图 + 向量副本） | 小（只有中心点） |
| 建索引耗时 | 长 | 短 |
| 增量插入 | 慢（要重连边） | 快（找一个桶追加） |
| 删除 | 需要 vacuum 修图 | 需要 vacuum 清理 list |
| 召回率调优 | `ef_search` | `probes` + `lists` |
| 能否并行扫描 | ❌ | ❌ |
| 能否并行构建 | ✅ | ✅ |

**「增量插入慢」是 HNSW 的主要代价**：
每插一个点，要在图上找邻居、改别人的邻接数组、写盘。

**IVFFlat 的增量插入几乎免费**：算到哪个中心最近，追加到那个 list 就行。

## 6.7 边界与小结

本文只讲**查询与维护**。它没讲：

- 图怎么长出来 → [HNSW 的图结构与插入](./../graph-structure-and-insert/index.md)
- IVFFlat → L4
- SQL 表面 → L5

九条带走的：

1. **查询分两段**：上层 `ef=1` 贪心下降定位，L0 层 `ef=ef_search` 宽搜索。
2. **两个 pairingheap**：`C` 是候选（最近在前），`W` 是结果（最远在前）——
   `pairingheap_first(W)` 就是「最差的结果」，`ef` 截断就踢它。
3. **外层终止条件**：`c->distance > f->distance`——
   最近的候选都追不上最差的结果，就停。
4. **`alwaysAdd`**：结果集没满 `ef` 时一律收下。
5. **三种 visited 哈希表**：磁盘查询用 TID、磁盘并行构建用偏移、内存构建用指针。
6. **磁盘查询必须是 MVCC 快照**——因为读太多页、没法全程 pin。
7. **迭代扫描把被踢掉的候选存进 `discarded` 堆**，
   下一轮从它们继续；两条终止条件是 `hnsw.max_scan_tuples` 与内存上限。
8. **`strict_order` 靠记住上一个距离**保证单调不减（代价是跳过更近的候选）。
9. **vacuum 五遍**：摘 TID → 修图 → 修 deleting → 确认 → 标记删除；
   修图前用 `HNSW_UPDATE_LOCK` 的排他锁**等所有插入退出**（一个屏障）。

## 引用

本文涉及的函数、宏与常量，均取自 pgvector 源码
（`/Users/growduduan/cwork/pgvector`，`git describe` = `v0.8.7-147-g11d2b80`，
HEAD = `11d2b80`，核对时间：2026-12-04）：

| 事实 | 出处 |
| --- | --- |
| `GetScanItems` 的两段式搜索（论文 Algorithm 5） | `src/hnswscan.c:GetScanItems` |
| `HnswSearchLayer` 的 C/W 双堆与主循环 | `src/hnswutils.c:HnswSearchLayer` |
| 外层终止条件 `c->distance > f->distance` | 同上 |
| `alwaysAdd` 与 `ef` 截断、被踢候选进 `discarded` | 同上 |
| `CountElement` 与 `pg_memory_barrier()` | `src/hnswutils.c:CountElement` |
| 内存构建 vs 磁盘构建的邻居加载 | `src/hnswutils.c:HnswLoadUnvisitedFromMemory`、`src/hnswutils.c:HnswLoadUnvisitedFromDisk` |
| `AddToVisited` 的三种哈希表 | `src/hnswutils.c:AddToVisited` |
| `HnswLoadNeighborTids` 对 version 与 count 的校验 | `src/hnswutils.c:HnswLoadNeighborTids` |
| `PrecomputeHash` | `src/hnswutils.c:PrecomputeHash` |
| `HNSW_USE_READ_STREAM` 与预取深度 | `src/hnsw.h:HNSW_USE_READ_STREAM`、`src/hnswutils.c:HnswSearchNextBuffer` |
| 扫描的 MVCC 要求与 ORDER BY 要求 | `src/hnswscan.c:hnswgettuple` |
| `GetScanValue` 的归一化与两个 Assert | `src/hnswscan.c:GetScanValue` |
| `ResumeScanItems` 从 `discarded` 续扫 | `src/hnswscan.c:ResumeScanItems` |
| 迭代扫描的两条终止条件 | `hnswgettuple` |
| `maxMemory` 的计算与 `+ 256` | `src/hnswscan.c:hnswbeginscan` |
| 临时内存上下文的 `minBlockSize = 0` | 同上 |
| `strict_order` 用 `previousDistance` 保序 | `hnswgettuple` |
| `previousDistance` 的初始化 | `src/hnswscan.c:hnswrescan` |
| vacuum 的五遍流程 | `src/hnswvacuum.c:hnswbulkdelete` |
| `RepairGraph` 用排他锁等插入退出 | `src/hnswvacuum.c:RepairGraph` |
| `RemoveHeapTids` 对入口点的特殊处理 | `src/hnswvacuum.c:RemoveHeapTids` |
| `HnswIterativeScanMode` 的三个取值 | `src/hnsw.h:HnswIterativeScanMode` |
