---
description: "复用现成的索引行不行？本文拆解五条替代路线各自的断点，重点是 GiST 的 union 不变量与 HNSW、IVFFlat 的冲突；再算清自己写一个索引访问方法的代价：回调清单、跨 PostgreSQL 大版本的兼容分支，以及最难的那部分。"
---

# pgvector 为什么必须自己写一个索引访问方法

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 深挖文。逐条拆解「不写新索引、复用现成的」这五条路线：cube 直接用（承接上一篇的三道天花板）、给 GiST 写自定义 opclass（断在 GiST 的 `union` 不变量上）、GIN 位图（只能筛不能排）、BRIN（摘要是页级的）、索引只做过滤而 ANN 交给应用；再给出 GiST 那条不变量在源码里的位置（`gistindex_keytest` 的距离计算、`gistScanPage` 往队列里塞下界），以及 HNSW 元组（`HnswElementTupleData`）与 IVFFlat 列表结构为什么都违反它；最后算清写一个 AM 的账：`CREATE ACCESS METHOD` 两句话、`IndexAmRoutine` 的回调清单、PG 16–19 的条件编译分支，以及真正难的三件事。pgvector 侧行号锚定 `v0.8.7-147-g11d2b80`（`11d2b80`），PostgreSQL 侧锚定 `pa_decode`（`a67dadcc661`）。 | 2026-12-04 |

> 本文是「pgvector 源码内核」合集 L6 系列的第二篇。同系列上一篇：
> [PostgreSQL 的索引框架为什么接不住向量检索](./../postgres-index-framework/index.md)
>
> 读完之后你应该能回答：
> 1. 在 pgvector 之前，「不写新索引、复用现成的」有哪几条路？每条断在哪？
> 2. GiST 的 `union` 支持函数到底承诺了什么？为什么 HNSW 和 IVFFlat 都塞不进去？
> 3. 自己写一个索引访问方法，要实现多少个回调？
> 4. 写 AM 最难的部分，是回调多，还是别的什么？

本文所有 pgvector 侧行号基于 `/Users/growduduan/cwork/pgvector`，
`git describe` = `v0.8.7-147-g11d2b80`，HEAD = `11d2b80`。
PostgreSQL 侧行号基于 `/Users/growduduan/cwork/postgres`，分支 `pa_decode`。

> **本文不讨论**：pgvector 的 `IndexAmRoutine` 每个字段的细节（L2 拆过一遍）、
> HNSW 图的内部结构与插入算法（L3）、IVFFlat 的 k-means 与列表分配（L4）；
> 扩展怎么用、怎么调参（L7）。
> 这里只回答一件事：**为什么非得写一个新的索引访问方法，没有更省事的办法。**

## 12.1 先把「能复用的」清点一遍

在论证「必须自己写」之前，得先承认 PostgreSQL 给的东西其实很多。
`src/include/access/amapi.h` 里的 `IndexAmRoutine` 结构体有 40 多个字段，
`CREATE ACCESS METHOD` 让任何人都能注册一种新的索引。

逐项对向量检索的需求过一遍：

| 需求 | PostgreSQL 给不给 | 说明 |
| --- | --- | --- |
| 一个能存 n 维浮点的类型 | 给 | `CREATE TYPE` 加一段 C 代码 |
| 一个距离函数 | 给 | 普通函数，随便写 |
| 一个距离算子 | 给 | `CREATE OPERATOR` |
| 一个 opclass | 给 | `CREATE OPERATOR CLASS` |
| 一个「按这个算子有序」的索引 | 给 | `CREATE ACCESS METHOD` + `amcanorderbyop` |
| **一个近似最近邻的数据结构** | **不给** | 内核里没有任何 ANN 实现 |

最后一行是全部问题的根源。

### 12.1.1 类型：pgvector 没有借 cube

上一篇讲过 `cube` 的三道天花板。pgvector 的选择是**自己定义类型**：
`vector` / `halfvec` / `sparsevec` 三个新类型（`bit` 借用内置的 `VarBit`）。

这么做换来三样东西：

1. 维度上限从 100 提到 16000；
2. 元素从 `double` 换成 `float`，同维度存储减半；
3. 稀疏向量有了独立的「索引段 + 值段」两段式布局（内置类型里没有对应物）。

代价是类型系统的活儿全得自己干——但这部分是**写代码**，不是**发明算法**。

### 12.1.2 算子与 opclass：登记的是排序协议，不是算法

上一篇讲过 `OPERATOR ... FOR ORDER BY float_ops` 这个协议。
pgvector 登记自己的算子（`sql/vector.sql:254-271`）和 opclass
（`sql/vector.sql:406` 起），走的都是标准流程。

**但这里登记的只是「怎么算距离」和「按距离排」，没有登记「怎么少看几个」。**

省略掉的那部分，才是 ANN 索引的全部内容：
用图、用倒排、用量化，把「看全部」变成「看一小撮」。

### 12.1.3 索引框架：`CREATE ACCESS METHOD`

这是 PostgreSQL 留给扩展的关键扩展点。`src/include/catalog/pg_am.dat` 里那六行
AM，全都是通过同一套机制注册的：handler 函数交出一张 `IndexAmRoutine`。

pgvector 交了两张。`sql/vector.sql:355` 与 `sql/vector.sql:364`：

```sql
CREATE ACCESS METHOD ivfflat TYPE INDEX HANDLER ivfflathandler;

COMMENT ON ACCESS METHOD ivfflat IS 'ivfflat index access method';
```

```sql
CREATE ACCESS METHOD hnsw TYPE INDEX HANDLER hnswhandler;

COMMENT ON ACCESS METHOD hnsw IS 'hnsw index access method';
```

**两句话。** 剩下的事都在 C 代码里。

### 12.1.4 缺口清单

把上面的对账表反过来读，就是 pgvector 必须自己实现的部分：

| 缺口 | 谁来填 | 对应源码 |
| --- | --- | --- |
| ANN 数据结构 | pgvector | `src/hnsw.c` / `src/ivfflat.c` |
| 近似语义下的结果顺序 | pgvector | `src/hnswscan.c` / `src/ivfscan.c` |
| 索引的写放大与 vacuum 策略 | pgvector | `src/hnswinsert.c` / `src/hnswvacuum.c` |
| 成本的估算（决定规划器选不选它） | pgvector | `hnswcostestimate` / `ivfflatcostestimate` |

**这四行没有一行是 PostgreSQL 内核能替你写的。**

## 12.2 五条替代路线

「不写新索引」听起来更省事。具体一点，有这么五条路。

### 12.2.1 路线一：直接用 `cube`

上一篇 11.3 已经把结论摆在这儿了：`CUBE_MAX_DIM = 100`、`~>` 只能按单坐标取值、
而且 GiST 的 KNN 是精确的。

**断点**：维度不够、精度不对、算法不对。

### 12.2.2 路线二：给 GiST 写一个自己的 opclass

这是最有吸引力的一条——GiST 已经是通用的、可扩展的、支持 KNN 的框架，
而且 contrib 里已经有现成的例子（cube、earthdistance、point、box、polygon、circle）。

**如果这条走得通，pgvector 只需要写一个 opclass 和几个 support function，
不用碰 `IndexAmRoutine` 的任何一个回调。**

这条路的断点在下一节（12.3）单独讲，因为它值得展开。

### 12.2.3 路线三：GIN 与位图

GIN 的模型是「倒排表」：键 → 位置列表。它天然适合做**过滤**——
「找出所有含某个词的文档」。

但向量检索要的是**排序**：「找出最像的几个」。

用 GIN 硬凑的做法是：给每个向量算一个二进制编码（pgvector 后来真的提供了
`bit` 类型做这件事），用 GIN 索引找汉明距离小的候选，然后回表精算。

这条路的两道问题：

1. **GIN 的命中是「包含」，不是「接近」**。它能告诉你哪些向量编码里有某个 bit，
   告诉不了你哪些向量离查询向量近。
2. **候选集大小不可控**。汉明距离在几十分之一以下时，候选集可能覆盖大半个表，
   回表精算的代价退化成全表扫。

### 12.2.4 路线四：BRIN

BRIN 是**块级摘要索引**：每若干个页存一组 min/max 值，查询时先看摘要，
排除掉整块不可能匹配的页。

它对「时间序列 + 范围条件」是恰当的选择，对向量检索有三道坎：

1. BRIN 的摘要维度是**固定的标量**，而向量是高维的——没有「min/max」可存；
2. BRIN 的粒度是**页**（默认 128 页一起摘要），块内不区分，召回率天然粗糙；
3. BRIN 给不了「最近的 k 个」，只能给「哪些块可能有」。

### 12.2.5 路线五：索引只做过滤，ANN 交给应用

最后一条路最省事，也最容易被忽略：

> 用 PostgreSQL 的普通索引（B-tree / hash）处理过滤条件，
> 把候选集查出来，**在应用里算距离、排序、取 top-k**。

它确实能工作，而且是很多团队的第一版实现。断点在三处：

1. **候选集大小是个魔法数**。取 1000 条还是 10000 条？没有原则可依，
   而候选集一变，召回率和延迟就跟着变。
2. **距离计算跑在应用进程里**，向量要从数据库拉出来过网络——
   一次 top-10 查询要传 1000 × 1536 × 4 字节。
3. **没有并行、没有事务快照**。应用侧的多进程计算不受数据库的 MVCC 保护。

第三条最要命：**这一版没有 MVCC 保护**。
应用把候选集拉出来的那一刻，快照就结束了；这期间发生的删除看不到，
插入进来的又已经被算进去了。

## 12.3 路线二为什么走不通：GiST 的下界不变量

路线二值得单独一节，因为它是最接近成功的失败。

### 12.3.1 `union` 回调承诺了什么

GiST 是一棵平衡树，每个内部节点持有一个**键**，代表它下面所有的条目。
这个键怎么算出来？靠 opclass 的 `union` 支持函数。

PostgreSQL 文档对 `union` 的描述（`doc/src/sgml/gist.sgml:385-390`）：

```xml
     <term><function>union</function></term>
     <listitem>
      <para>
       This method consolidates information in the tree.  Given a set of
       entries, this function generates a new index entry that represents
       all the given entries.
      </para>
```

关键词是 "represents all the given entries"——**生成的键必须代表（覆盖）所有给定的条目**。

对 L2 距离来说，这意味着键是一个包围盒（bounding box），
而包围盒必须装得下子树里每一个点。

### 12.3.2 不变量一：内部节点的键覆盖整棵子树

`cube` 的 `g_cube_union`（`contrib/cube/cube.c:425`）就是这么做的：
它逐个调用 `g_cube_binary_union`，把两个包围盒逐维取并，得到一个更大的包围盒。

有了这个契约，GiST 的树才成立：

- 插入时，`picksplit` 决定怎么分组，`union` 算出这组的键；
- 查询时，`consistent` 判断「查询点是否可能落在键的范围内」，
  不可能就直接跳过整棵子树。

**这棵树的前提是：每个节点都有一个可以「圈住」下面所有东西的键。**

### 12.3.3 不变量二：到内部节点键的距离是下界

上一篇拆过 GiST 的 KNN 遍历，这里补上最关键的一环。

`src/backend/access/gist/gistget.c:480-523`，`gistScanPage` 处理完页上每个条目后：

```c
		else
		{
			/*
			 * Must push item into search queue.  We get here for any lower
			 * index page, and also for heap tuples if doing an ordered
			 * search.
			 */
			GISTSearchItem *item;
			...
			/* Insert it into the queue using new distance data */
			memcpy(item->distances, so->distances,
				   sizeof(item->distances[0]) * nOrderBys);

			pairingheap_add(so->queue, &item->phNode);
```

`so->distances[]` 里的值，来自 `gistindex_keytest` 里对 Distance 函数的调用
（`gistget.c:239-293`）。对**内部页**的条目，那个 Distance 函数拿到的是
**子树范围的键**（包围盒），算出来的是「查询点到这棵子树」的**下界**；
对**叶子页**的条目，拿到的是原始值，算出来的是**精确距离**。

于是整个遍历的正确性建立在一条不变量上：

> **到内部节点键的距离 ≤ 到它子树里任何条目的距离。**

队列按这个下界排序，弹出来的一定是「这一坨里最有可能近的」，
先弹近的就永远不会漏掉近的。

### 12.3.4 HNSW 为什么违反它

看 HNSW 的元组结构。`src/hnsw.h:377-387`：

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
```

一个元素在图上的邻居，是 `neighbortid` 指向的那些元组。
**这些邻居可能位于空间的任何方向。**

这不是「包围盒可以装下」的关系，是「随便连」的关系。
HNSW 的图结构里根本不存在「一个键代表下面所有东西」这回事——
它的每个节点就是它自己。

**所以 `union` 回调在 HNSW 上无解**：不存在一个键，
既能被算出来，又能代表 HNSW 的一组邻居。

退一步说，就算硬造一个（比如取这组邻居的包围盒），
HNSW 的图划分是按**图的连通性**做的，不是按**空间邻近性**做的——
一个节点在图上的邻居可能在空间上离得很远，包围盒会大到失去意义。

### 12.3.5 IVFFlat 为什么也违反它

IVFFlat 的组织单位是**列表**：建索引时用 k-means 把向量分成 `lists` 个桶，
查询时算查询向量到每个质心的距离，挑最近的几个列表去扫。

它的「内部结构」是一张质心表，不是一棵树。
质心到查询向量的距离**不是**下界——它只是个估计，
「离质心近」不等于「这个列表里的东西近」。

IVFFlat 之所以能用，正是因为它**放弃了 GiST 那套下界不变量**：
它不假装能剪枝，只老老实实把选中的列表整个扫一遍。

这就是为什么 IVFFlat 有一个 `probes` 参数而 GiST 的 cube 没有：
**扫几个列表，是它自己的决定，不是树下降的副产品。**

### 12.3.6 结论

| | 内部结构 | 有「代表子树范围的键」吗 | 能用 GiST 的 KNN 遍历吗 |
| --- | --- | --- | --- |
| btree | 有序树 | 有（排序键） | 不适用（`amcanorderbyop = false`） |
| GiST + cube | 包围盒树 | 有 | 能，但精确 |
| GiST + HNSW | 分层图 | **没有** | **不能** |
| GiST + IVFFlat | 质心表 + 列表 | **没有** | **不能** |

**路线二到此为止。** 想做近似，就必须自己实现遍历。

如果当前候选距离为 5，另一侧两个点的距离为 2 和 14，能否提前停止？用[下界反例](/labs/pgvector/#bound)把区间最近端点换成质心，核对被跳过的结果。

## 12.4 自己写一个 AM 的代价

### 12.4.1 两句话的代价：整个 `IndexAmRoutine`

`src/include/access/amapi.h:271-286` 列出了 `IndexAmRoutine` 里的回调：

```c
	ambuild_function ambuild;
	ambuildempty_function ambuildempty;
	aminsert_function aminsert;
	aminsertcleanup_function aminsertcleanup;
	ambulkdelete_function ambulkdelete;
	amvacuumcleanup_function amvacuumcleanup;
	amcanreturn_function amcanreturn;	/* can be NULL */
	amcostestimate_function amcostestimate;
	amoptions_function amoptions;
	amproperty_function amproperty; /* can be NULL */
	ambuildphasename_function ambuildphasename; /* can be NULL */
	amvalidate_function amvalidate;
	...
	amgettuple_function amgettuple; /* can be NULL */
```

pgvector 的 HNSW 填了其中十来个（`src/hnsw.c:498-514`）：

| 回调 | HNSW 的实现 | 干什么 |
| --- | --- | --- |
| `ambuild` | `hnswbuild` | 建索引 |
| `ambuildempty` | `hnswbuildempty` | 空表建索引 |
| `aminsert` | `hnswinsert` | 插入一条 |
| `ambulkdelete` | `hnswbulkdelete` | 批量删除 |
| `amvacuumcleanup` | `hnswvacuumcleanup` | vacuum 收尾 |
| `amcostestimate` | `hnswcostestimate` | 告诉规划器这个索引多贵 |
| `amoptions` | `hnswoptions` | 解析 `WITH (m = 16)` |
| `amproperty` | `hnswproperty` | 回答「这个索引支持什么」 |
| `ambuildphasename` | `hnswbuildphasename` | `CREATE INDEX` 的进度文案 |
| `amvalidate` | `hnswvalidate` | 校验 opclass 合法性 |

**十个回调，每个都是一段独立的逻辑。**
`ambuild` 和 `aminsert` 是算法主体，`amvacuumcleanup` 和 `ambulkdelete`
要处理死元组与图的一致性，`amcostestimate` 决定规划器会不会用它。

### 12.4.2 跨大版本的兼容分支

`IndexAmRoutine` 的字段集在 PostgreSQL 大版本之间会变。
pgvector 要同时支持 PG 16、17、18、19，办法是条件编译。

`src/hnsw.c` 里的 `#if` 分支：

| 行号 | 条件 | 作用 |
| --- | --- | --- |
| `33` | `PG_VERSION_NUM < 180000` | PG 18 前要自己声明 `pg_opfamily.h` |
| `72` | `PG_VERSION_NUM >= 190000` | PG 19 的 GUC 定义方式不同 |
| `165` | `PG_VERSION_NUM >= 180000` | PG 18 改了 `amoptsprocnum` |
| `453` | `PG_VERSION_NUM < 180000` | 同样的 opfamily 声明 |
| `470` | `PG_VERSION_NUM >= 190000` | `amroutine` 的字段差异 |
| `550` | `PG_VERSION_NUM >= 170000` | PG 17 的特性 |
| `555` | `PG_VERSION_NUM >= 160000` | PG 16 的特性 |

`src/ivfflat.c` 里也有一份几乎一样的清单（`29`、`116`、`210`、`231`、`375`、`392`…）。

**这是写 AM 的隐藏成本**：PostgreSQL 每两年发一个大版本，
你的扩展要跟着改，而且不能只改一版——用户手里的数据库版本是散的。

### 12.4.3 真正难的三件事

回调多、有版本分支，但这两条都不是最难的。真正难的是三件没有通用解法的事：

**第一件：近似语义与执行器排序语义对不上。**

PostgreSQL 的执行器相信 `amcanorderbyop = true` 的索引会**按距离顺序**返回结果。
但 ANN 索引只能保证「大概按距离顺序」。HNSW 靠 `strict_order` / `relaxed_order`
两种迭代扫描模式来对齐这件事（细节在 L3），IVFFlat 则干脆只有 `relaxed_order`——
因为它没有「记住上一个距离」这种机制可用。

**第二件：MVCC。**

ANN 索引的查询要读很多页，而且读的顺序不是页序，没法在整个查询期间 pin 住页面。
PostgreSQL 的规则是：**不能保持 pin 的索引扫描必须用 MVCC 快照**。
所以 `src/hnswscan.c` 里有一句硬检查：

```c
	/* Requires MVCC-compliant snapshot as not able to maintain a pin */
	/* https://www.postgresql.org/docs/current/index-locking.html */
	if (!IsMVCCSnapshot(scan->xs_snapshot))
		elog(ERROR, "non-MVCC snapshots are not supported with hnsw");
```

**第三件：写放大与 vacuum。**

HNSW 插入一条记录，要往多个层级的多个邻居那里塞反向指针。
被删的节点在图上留下断边，需要 vacuum 去修。
这不是「索引跟着表走」就完事——图结构有自己的垃圾回收问题。

### 12.4.4 那为什么还是值得

因为另外四条路的代价更高：

| 方案 | 索引侧投入 | 召回率 | 延迟 | MVCC | 运维 |
| --- | --- | --- | --- | --- | --- |
| cube | 零 | 精确 | 差 | 有 | 无 |
| GIN 位图 + 应用精算 | 零 | 靠魔法数 | 差 | 无 | 有 |
| BRIN | 零 | 粗糙 | 中 | 有 | 无 |
| 应用侧算距离 | 零 | 靠魔法数 | 差 | **无** | 有 |
| **自己写 AM** | **高** | **可调** | **好** | **有** | **有** |

前四行的问题不是「不够优雅」，是**在生产环境里不成立**：
要么慢到不能用，要么慢到不能用，要么结果不可信。

## 12.5 本阶段小结

这一阶段的两章，回答的是同一个问题的两半：

**上一篇（11 章）**：PostgreSQL 自己能做什么。
六个内置 AM、8 条 ORDER BY 算子、GiST 的精确 KNN 协议、cube 的三道天花板。

**这一篇（12 章）**：为什么不能靠复用解决。
五条替代路线各有断点；GiST 那条断在 `union` 不变量上——
HNSW 的图和 IVFFlat 的质心表都提供不了「代表子树范围的键」。

**结论**：PostgreSQL 提供的是**协议**（怎么把一个距离算子挂进索引、
怎么让索引按它排序）和**扩展点**（`CREATE ACCESS METHOD`），
不提供**算法**。pgvector 的全部工作量就在这条缝里。

到这里，源码这条线的骨架已经完整了：
类型（L1）→ 适配表与框架（L2）→ 两种算法（L3、L4）→ SQL 表面（L5）
→ 为什么需要它（L6）。

**剩下的最后一个问题是：知道这些之后，怎么把它用起来。**
建表怎么建、索引什么时候建、过滤条件放哪边、
召回率和延迟怎么量、怎么调——这是 L7 的两章要回答的。
