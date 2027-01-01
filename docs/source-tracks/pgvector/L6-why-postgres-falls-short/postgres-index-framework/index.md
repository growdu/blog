---
description: "PostgreSQL 内置六种索引访问方法，没有一种是为近似最近邻设计的。本文逐条核对 pg_am.dat、各 AM 的能力位、GiST 的 KNN 协议与 contrib/cube 的实现，说明 PostgreSQL 给出的是框架而不是算法。"
---

# PostgreSQL 的索引框架为什么接不住向量检索

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 深挖文。逐条核对 PostgreSQL 自身的索引能力边界：`pg_am.dat` 里六种内置索引访问方法与它们的能力位；GiST 的 KNN 协议（`OPERATOR ... FOR ORDER BY float_ops`）从规划器匹配（`match_pathkeys_to_index`）到执行器求值（`ExecIndexBuildScanKeys`）再到 `gistget.c` 的距离计算与最佳优先遍历的完整链路；`contrib/cube` 作为 PostgreSQL 自带向量类型的三道天花板（`CUBE_MAX_DIM = 100`、`cube_coord_llur` 只能按单坐标取值、算子符号被 pgvector 借走）；`contrib/earthdistance` 与 `contrib/pg_trgm` 这两条走不通的路。PostgreSQL 侧行号锚定 `/Users/growduduan/cwork/postgres` 分支 `pa_decode`（`a67dadcc661`）。 | 2026-12-04 |

> 本文是「pgvector 源码内核」合集 L6 系列的第一篇。同系列下一篇：
> [pgvector 为什么必须自己写一个索引访问方法](./../the-price-of-a-new-am/index.md)
>
> 读完之后你应该能回答：
> 1. PostgreSQL 内置的六种索引访问方法，为什么没有一种能做近似最近邻？
> 2. GiST 的 KNN 到底做了什么？它为什么必然是精确的？
> 3. `cube` 作为 PostgreSQL 自带的向量类型，卡在哪三道天花板上？
> 4. 「PostgreSQL 给了框架、没给算法」这句话，在源码里对应哪几行？

本文所有 PostgreSQL 侧行号基于 `/Users/growduduan/cwork/postgres`，
分支 `pa_decode`，`git log -1` = `a67dadcc661`（REL_17_4 之后 118 个提交）。
查证别的版本用 `git show <tag>:<path>`；本文引用的行号一律取自上述工作区。

> **本文不讨论**：pgvector 自己怎么写了一个索引访问方法（L6 第二篇）；
> pgvector 的四种向量类型与距离算子（L1）、两张类型适配表（L2）、
> HNSW 与 IVFFlat 的内部算法（L3 / L4）、SQL 表面与运维（L5）；
> 扩展怎么用才划算（L7）。
> 这里只回答一件事：**在 pgvector 出现之前，PostgreSQL 自己能做什么、不能做什么。**

## 11.1 六种索引访问方法，没有一个是为近似最近邻设计的

### 11.1.1 `pg_am.dat` 里的六行

`src/include/catalog/pg_am.dat` 把 PostgreSQL 的索引访问方法（access method，
下面简称 AM）钉死在系统目录里，一共六行：

```c
{ oid => '403', oid_symbol => 'BTREE_AM_OID',
  descr => 'b-tree index access method',
  amname => 'btree', amhandler => 'bthandler', amtype => 'i' },
{ oid => '405', oid_symbol => 'HASH_AM_OID',
  descr => 'hash index access method',
  amname => 'hash', amhandler => 'hashhandler', amtype => 'i' },
{ oid => '783', oid_symbol => 'GIST_AM_OID',
  descr => 'GiST index access method',
  amname => 'gist', amhandler => 'gisthandler', amtype => 'i' },
{ oid => '2742', oid_symbol => 'GIN_AM_OID',
  descr => 'GIN index access method',
  amname => 'gin', amhandler => 'ginhandler', amtype => 'i' },
{ oid => '4000', oid_symbol => 'SPGIST_AM_OID',
  descr => 'SP-GiST index access method',
  amname => 'spgist', amhandler => 'spghandler', amtype => 'i' },
{ oid => '3580', oid_symbol => 'BRIN_AM_OID',
  descr => 'block range index (BRIN) access method',
  amname => 'brin', amhandler => 'brinhandler', amtype => 'i' },
```

每一行的结构都一样：OID、`amname`（SQL 里 `CREATE INDEX ... USING <amname>` 用的名字）、
`amhandler`（一个 C 函数的 OID，这个函数负责交出这个 AM 的行为表）、`amtype`（`'i'` 表示是索引）。

**`amhandler` 那一列是本文的线索。** PostgreSQL 把「索引怎么做」完全交给 AM handler，
每个 handler 交出一张 `IndexAmRoutine` 结构体，声明自己的能力和回调。

### 11.1.2 能力位：谁支持「按距离排序」

跟本文最相关的是 `IndexAmRoutine` 里两个位：

- `amcanorder` —— 这个 AM 能不能按索引自己的顺序扫描；
- `amcanorderbyop` —— 这个 AM 能不能用 opclass 登记的 ORDER BY 算子做有序扫描。

前者是「索引有序」，后者是「**按某个算子算出来的值**有序」——后者才是 KNN 的入口。

逐个 handler 去核对：

| AM | handler 所在文件 | `amcanorder` | `amcanorderbyop` |
| --- | --- | --- | --- |
| btree | `src/backend/access/nbtree/nbtree.c:bthandler` | true | false |
| hash | `src/backend/access/hash/hash.c:hashhandler` | false | false |
| GiST | `src/backend/access/gist/gist.c:gisthandler` | false | **true** |
| GIN | `src/backend/access/gin/ginutil.c:ginhandler` | false | false |
| SP-GiST | `src/backend/access/spgist/spgutils.c:spghandler` | false | **true** |
| BRIN | `src/backend/access/brin/brin.c:brinhandler` | false | false |

六个 AM 里，**只有 GiST 和 SP-GiST 把 `amcanorderbyop` 置成了 true**。

这和 PostgreSQL 自己的规划器源码一致。`src/backend/optimizer/path/indxpath.c:get_index_clause_from_support`
有一段注释，直接把话说死了：

```c
			 * We allow any column of the index to match each pathkey; they
			 * don't have to match left-to-right as you might expect.  This is
			 * correct for GiST, and it doesn't matter for SP-GiST because
			 * that doesn't handle multiple columns anyway, and no other
			 * existing AMs support amcanorderbyop.  We might need different
			 * logic in future for other implementations.
```

「no other existing AMs support amcanorderbyop」——写这句话的时候，
PostgreSQL 的六种内置索引里，能按距离排序的入口就那两个。

### 11.1.3 系统目录里登记的 ORDER BY 算子，一共八条

`amcanorderbyop = true` 只是「我支持」，具体哪些算子能用，要在 `pg_amop.dat` 里登记。
登记的方式是 `amoppurpose => 'o'`——`o` 就是 order by。

把内置部分全部提取出来，一共八条：

| AM | opfamily | 策略号 | 算子 |
| --- | --- | --- | --- |
| GiST | `gist/box_ops` | 15 | `<->(box,point)` |
| GiST | `gist/point_ops` | 15 | `<->(point,point)` |
| GiST | `gist/poly_ops` | 15 | `<->(polygon,point)` |
| GiST | `gist/circle_ops` | 15 | `<->(circle,point)` |
| SP-GiST | `spgist/quad_point_ops` | 15 | `<->(point,point)` |
| SP-GiST | `spgist/kd_point_ops` | 15 | `<->(point,point)` |
| SP-GiST | `spgist/box_ops` | 15 | `<->(box,point)` |
| SP-GiST | `spgist/poly_ops` | 15 | `<->(polygon,point)` |

三个共同点：

1. **策略号全是 15**——同一个策略号意味着这些算子在 opclass 里是同一类；
2. **符号全是 `<->`**——和 pgvector 的 L2 距离算子同名，但语义完全不同（见 11.3.4）；
3. **全部涉及 `point`**。

第三点是要害。`point` 是 PostgreSQL 内置的二维点，`src/include/catalog/pg_type.dat`：

```c
  typname => 'point', typlen => '16', typbyval => 'f', typcategory => 'G',
```

`typlen => '16'` 就是两个 `float8`，x 和 y，没有第三个坐标。

**所以 PostgreSQL 自带的近邻检索能力，只覆盖二维几何。**

## 11.2 GiST 提供了 KNN 协议——但它是精确排序

### 11.2.1 协议长什么样：`OPERATOR ... FOR ORDER BY float_ops`

`contrib/cube/cube--1.2.sql:gist_cube_ops` 是一份完整的 KNN opclass 定义：

```sql
CREATE OPERATOR CLASS gist_cube_ops
    DEFAULT FOR TYPE cube USING gist AS
	OPERATOR	3	&& ,
	OPERATOR	6	= ,
	OPERATOR	7	@> ,
	OPERATOR	8	<@ ,
	OPERATOR	13	@ ,
	OPERATOR	14	~ ,
	OPERATOR	15	~> (cube, int) FOR ORDER BY float_ops,
	OPERATOR	16	<#> (cube, cube) FOR ORDER BY float_ops,
	OPERATOR	17	<-> (cube, cube) FOR ORDER BY float_ops,
	OPERATOR	18	<=> (cube, cube) FOR ORDER BY float_ops,

	FUNCTION	1	g_cube_consistent (internal, cube, smallint, oid, internal),
	FUNCTION	2	g_cube_union (internal, internal),
	FUNCTION	3	g_cube_compress (internal),
	FUNCTION	4	g_cube_decompress (internal),
	FUNCTION	5	g_cube_penalty (internal, internal, internal),
	FUNCTION	6	g_cube_picksplit (internal, internal, internal),
	FUNCTION	7	g_cube_same (cube, cube, internal),
	FUNCTION	8	g_cube_distance (internal, cube, smallint, oid, internal);
```

两处要盯住：

- `FOR ORDER BY float_ops`——这几个算子除了当普通比较算子，还可以被 `ORDER BY` 引用；
  `float_ops` 是浮点数的排序算子族（`btree/float_ops`，OID 1970，
  `float4` 与 `float8` 各有一个 opclass 挂在里面，见 `pg_opclass.dat`）。
- `FUNCTION 8 g_cube_distance`——opclass **必须**提供距离函数。索引在扫描过程中
  要靠它给每一条候选算距离，这是 KNN 能成立的前提。

pgvector 走的是同一条路。`sql/vector.sql:vector_l2_ops`：

```sql
CREATE OPERATOR CLASS vector_l2_ops
    DEFAULT FOR TYPE vector USING hnsw AS
	OPERATOR 1 <-> (vector, vector) FOR ORDER BY float_ops,
	...
CREATE OPERATOR CLASS vector_ip_ops
    DEFAULT FOR TYPE vector USING hnsw AS
	OPERATOR 1 <#> (vector, vector) FOR ORDER BY float_ops,
```

同一个 `FOR ORDER BY float_ops`。**协议是 PostgreSQL 给的，pgvector 填的是自己的算子。**

### 11.2.2 规划器：谁能把 `ORDER BY` 变成一次索引扫描

`src/backend/optimizer/path/indxpath.c:match_pathkeys_to_index` 的 `match_pathkeys_to_index`
是这条链路的入口：

```c
	/* Only indexes with the amcanorderbyop property are interesting here */
	if (!index->amcanorderbyop)
		return;
```

`amcanorderbyop` 是 false 的索引直接出局。剩下的用
`match_clause_to_ordering_op`（声明在 `indxpath.c:match_clause_to_ordering_op`，定义在 `indxpath.c:match_pathkeys_to_index` 之后）
去 opfamily 里找匹配的 ORDER BY 算子。

### 11.2.3 执行器：ORDER BY 算子被塞进 ScanKey

到了执行器，`src/backend/executor/nodeIndexscan.c:ExecIndexBuildScanKeys` 的 `ExecIndexBuildScanKeys`
同时干两件事：处理 `indexquals`（索引条件）和 `indexorderbys`（ORDER BY 算子）。
函数注释把这件事写得很清楚：

```c
 * This code is also used to prepare ORDER BY expressions for amcanorderbyop
 * indexes.  The behavior is exactly the same, except that we have to look up
 * the operator differently.  Note that only cases 1 and 2 are currently
 * possible for ORDER BY.
```

两种情况只差在「查算子的时候查哪个目录」。查到的结果是一个 `ScanKey`，
和普通索引条件一样交给索引 AM。

也就是说：**从 SQL 的角度看，`ORDER BY embedding <-> '[1,2,3]'` 里的距离算子，
和一个 `WHERE id = 42` 的等值条件，在索引内部是同一种东西——都是一个待求值的表达式。**

### 11.2.4 GiST 里：距离是怎么算出来的

`src/backend/access/gist/gistget.c:gistindex_keytest` 的 `gistindex_keytest`，
头注释里有一句：

```c
 * If we are doing an ordered scan, so->distances[] is filled with distance
 * data from the distance() functions before returning success.
```

真正的计算在 `gistget.c:gistindex_keytest`：

```c
	/* OK, it passes --- now let's compute the distances */
	key = scan->orderByData;
	distance_p = so->distances;
	keySize = scan->numberOfOrderBys;
	while (keySize > 0)
	{
		Datum		datum;
		bool		isNull;

		datum = index_getattr(tuple,
							  key->sk_attno,
							  giststate->leafTupdesc,
							  &isNull);
		...
			distance_p->value = DatumGetFloat8(dist);
```

三个变量要认出来：

- `scan->orderByData` —— 执行器传下来的 ORDER BY 算子表；
- `scan->numberOfOrderBys` —— 有几个 ORDER BY 算子（支持多列排序）；
- `so->distances[]` —— 每个算子一个距离槽。

### 11.2.5 遍历方式：最佳优先，但逐条真算

`gistgettuple`（`gistget.c:gistgettuple`）在 `scan->numberOfOrderBys > 0` 时走另一条路：

```c
	if (scan->numberOfOrderBys > 0)
	{
		/* Must fetch tuples in strict distance order */
		return getNextNearest(scan);
	}
```

`getNextNearest`（`gistget.c:getNextNearest`）的循环体很短：

```c
		GISTSearchItem *item = getNextGISTSearchItem(so);

		if (!item)
			break;

		if (GISTSearchItemIsHeap(*item))
		{
			/* found a heap item at currently minimal distance */
			scan->xs_heaptid = item->data.heap.heapPtr;
			...
		}
		else
		{
			/* visit an index page, extract its items into queue */
			CHECK_FOR_INTERRUPTS();

			gistScanPage(scan, item, item->distances, NULL, NULL);
		}
```

`so->queue` 是一个 pairingheap（`gistget.c` 引入了 `lib/pairingheap.h`），
里面装的是「下界距离最小的项」。弹出之后：

- 弹出的是**页** → 展开这一页，把页里的条目全部塞进队列；
- 弹出的是**堆元组** → 它就是下一个最近邻，返回。

这是标准的**最佳优先搜索**：任何时候队列头部的下界最小，弹出来必然正确。

但代价在两个地方：

1. **距离是逐条真算的。** 对叶子条目，`g_cube_distance` 拿到的是原始值，算的是精确距离；
   对内部节点，算的是到包围盒的下界——只是用来排序，不是最终答案。
2. **没有「够了就停」的判断。** 代码里没有「已经有 k 条、队列头比第 k 条还远就收工」这类检查。

要把第 k 个最近邻**精确**地给出来，就必须把所有下界不超过它的页都展开。
数据分布越均匀，需要展开的部分就越大。极端情况下整棵索引都要走一遍。

**这就是这套机制在向量场景下不可用的根本原因：它是精确 KNN，
复杂度与暴力扫描同阶，只是省掉了对无关数据的堆表访问。**

### 11.2.6 一句话总结 GiST 的 KNN

> GiST 给了你一个**协议**（按距离有序地吐结果），
> 但没有给你任何**近似**（愿意牺牲一点召回换取速度）的余地。
> 想要近似，算法必须由 AM 自己实现。

这句话直接决定了 pgvector 的形态：它不能只写一个 opclass，
必须自己写一个完整的索引访问方法。下一篇讲这件事。

## 11.3 cube：PostgreSQL 自带的向量类型，和它的三道天花板

### 11.3.1 cube 是什么

`contrib/cube` 是 PostgreSQL 官方 contrib 里的一个扩展，提供 `cube` 类型：
一个 n 维的轴对齐长方体（由 n 组上下界组成），可以是点，也可以是有体积的盒子。

它的 `NDBOX` 结构体在 `contrib/cube/cubedata.h:NDBOX` 起：

```c
#define CUBE_MAX_DIM (100)

typedef struct NDBOX
{
	/* varlena header (do not touch directly!) */
	int32		vl_len_;
	...
```

它同时支持 GiST（`gist_cube_ops`）和 btree（`cube_ops`）两套 opclass。
从「PostgreSQL 自带向量类型」这个角度，它是 pgvector 之前最接近答案的东西。

### 11.3.2 第一道天花板：维度上限 100

`CUBE_MAX_DIM` 就是 100，定义在 `contrib/cube/cubedata.h:CUBE_MAX_DIM`：

```c
/* contrib/cube/cubedata.h */

/*
 * This limit is pretty arbitrary, but don't make it so large that you
 * risk overflow in sizing calculations.
 */
#define CUBE_MAX_DIM (100)
```

注释自己承认这个数是随便定的，但定下来的理由是「别让尺寸计算溢出」。

对照 pgvector：`VECTOR_MAX_DIM` 是 16000。差了 160 倍。

现在的嵌入模型动辄 768 维、1536 维，cube 连存都存不下。
更别提 `cube` 用的是 `float8`（8 字节），pgvector 的 `vector` 用 `float4`（4 字节）——
同样维度下 cube 的存储是 pgvector 的两倍。

### 11.3.3 第二道天花板：KNN 只能按单个坐标取值

cube 的 `gist_cube_ops` 登记了四个 ORDER BY 算子（策略号 15 到 18）。
其中策略 15 那个特别值得看：

```sql
	OPERATOR	15	~> (cube, int) FOR ORDER BY float_ops,
```

它的右操作数是 **int**，不是 cube。`~>` 的实现是 `cube_coord_llur`
（`contrib/cube/cube--1.2.sql:cube_coord_llur`）：

```sql
CREATE OPERATOR ~> (
	LEFTARG = cube, RIGHTARG = int, PROCEDURE = cube_coord_llur
);
```

`cube_coord_llur` 在 `contrib/cube/cube.c:cube_coord_llur`：

```c
cube_coord_llur(PG_FUNCTION_ARGS)
{
	NDBOX	   *cube = PG_GETARG_NDBOX_P(0);
	int			coord = PG_GETARG_INT32(1);
	bool		inverse = false;
	float8		result;

	/* 0 is the only unsupported coordinate value */
	if (coord == 0)
		ereport(ERROR,
				(errcode(ERRCODE_ARRAY_ELEMENT_ERROR),
				 errmsg("zero cube index is not defined")));
	...
	if (coord <= 2 * DIM(cube))
	{
		/* dimension index */
		int			index = (coord - 1) / 2;

		/* whether is upper bound (lower bound otherwise) */
		bool		upper = ((coord - 1) % 2 == 1);

		if (IS_POINT(cube))
		{
			result = cube->x[index];
		}
		else
		{
			if (upper)
				result = Max(cube->x[index], cube->x[index + DIM(cube)]);
			else
				result = Min(cube->x[index], cube->x[index + DIM(cube)]);
		}
	}
```

**它取的是某一个坐标轴上的值。** `coord` 是几，就取第几维；
偶数坐标取下界，奇数坐标取上界，负数坐标表示取反向（`inverse = true`）。

也就是说，`cube` 的 KNN 能力是「**在一维坐标轴上找最近的**」，
不是「在高维空间里找最近的」。多维空间的最近邻对它来说是
「先按你指定的那一维排序」，而这显然不是向量检索要的东西。

cube.c 里 `g_cube_distance` 处理 `~>` 的那段代码，注释也直说了这一点
（`contrib/cube/cube.c:g_cube_distance`）：

```c
		 * Handle ordering by ~> operator.  See comments of cube_coord_llur()
		 * for details
```

真正能做多维近邻的是策略 16/17/18 那三个（`<#>` 曼哈顿、`<->` 欧氏、`<=>` 切比雪夫），
它们要求 GiST 按**包围盒到查询点的距离**做树下降。但那又回到了 11.2 讲的问题：
精确、逐条真算、维度受限于 100。

### 11.3.4 第三道天花板：算子符号被借走，语义换掉了

cube 的三个距离算子（`contrib/cube/cube--1.2.sql:distance_taxicab`）：

| 符号 | 实现 | 含义 |
| --- | --- | --- |
| `<#>` | `distance_taxicab` | 曼哈顿距离（L1） |
| `<->` | `cube_distance` | 欧氏距离（L2） |
| `<=>` | `distance_chebyshev` | 切比雪夫距离（L∞） |

pgvector 的四个距离算子（`sql/vector.sql:l2_distance`）：

| 符号 | 实现 | 含义 |
| --- | --- | --- |
| `<->` | `l2_distance` | L2 距离 |
| `<#>` | `vector_negative_inner_product` | 负内积 |
| `<=>` | `cosine_distance` | 余弦距离 |
| `<+>` | `l1_distance` | L1 距离 |

对照两张表：

- `<->` 两边都是 L2，**碰巧一致**；
- `<#>` 在 cube 里是 L1，在 pgvector 里是负内积——**同一个符号，不同的语义**；
- `<=>` 在 cube 里是 L∞，在 pgvector 里是余弦距离——**同一个符号，不同的语义**；
- pgvector 的 L1 换了个没被占用的符号 `<+>`。

为什么符号会被借走？因为它们都指向 `float_ops` 这个排序算子族，
而 `float_ops` 里只占着 `<`、`<=`、`=`、`>=`、`>`、`~` 几个位置（cube 的 btree opclass
用了策略 1 到 5），剩下的位置正好可以用。

**结果是一个容易踩的坑**：在 PostgreSQL 里看到 `<->`，
你没法从符号本身判断它是欧氏距离还是别的什么——
得先确认当前 schema 里 `cube` 扩展装了没有。

### 11.3.5 小结

cube 的三条天花板，每一条都足以单独否定它：

| 天花板 | 具体限制 | 出处 |
| --- | --- | --- |
| 维度 | `CUBE_MAX_DIM = 100` | `contrib/cube/cubedata.h:CUBE_MAX_DIM` |
| KNN 语义 | `~>` 只能按单坐标取值 | `contrib/cube/cube.c:cube_coord_llur` |
| 精度 | 精确 KNN，无近似 | `src/backend/access/gist/gistget.c:getNextNearest` |

## 11.4 earthdistance 与 pg_trgm：另外两条路

### 11.4.1 earthdistance：把地球当成一个点

`contrib/earthdistance` 提供了一套「经纬度距离」的工具。它是 2001 年前后
PostgreSQL 社区里做位置检索的经典方案。

关键函数（`contrib/earthdistance/earthdistance--1.1.sql`）：

| 名字 | 做什么 |
| --- | --- |
| `ll_to_earth(float8, float8)` | 经纬度 → 一个 `earth` 值（内部是 cube） |
| `earth_distance(earth, earth)` | 两个点之间的距离 |
| `earth_box(earth, float8)` | 以某点为中心、半径 R 的包围盒 |
| `<@>` 算子 | 两个 `point` 之间的地理距离 |

注意 `earth_distance` 的实现（`earthdistance--1.1.sql:earth_distance`）：

```sql
CREATE FUNCTION earth_distance(earth, earth)
RETURNS float8
LANGUAGE SQL
IMMUTABLE STRICT
PARALLEL SAFE
AS 'SELECT sec_to_gc(cube_distance($1, $2))';
```

**它就是 cube 的欧氏距离。** `earth` 类型内部是个 cube，`earth_box` 也是
（`earthdistance--1.1.sql:earth_box`）：

```sql
CREATE FUNCTION earth_box(earth, float8)
RETURNS cube
LANGUAGE SQL
IMMUTABLE STRICT
PARALLEL SAFE
AS 'SELECT cube_enlarge($1, gc_to_sec($2), 3)';
```

所以 earthdistance 这条路的问题，和 cube 是同一个问题的两个说法：
它是一个**二维**的、**精确**的、**基于 cube** 的方案。

它唯一比 cube 强的地方是：给了你一个「按半径圈出候选集」的现成算子
（`earth_box` + cube 的 `<@>` 包含判断），可以先粗筛再精算。
但那是 R-tree 式的思路，召回率依赖包围盒的质量，在高维向量上没有对应物。

### 11.4.2 pg_trgm：符号像，语义完全不同

`contrib/pg_trgm` 是三元组（trigram）全文模糊匹配扩展。它也提供 KNN 算子，
而且符号更「像」向量距离：

- `pg_trgm--1.1--1.2.sql:word_similarity_dist_op` 登记了 `<->`（`word_similarity_dist_op`）；
- `pg_trgm--1.3--1.4.sql:strict_word_similarity_dist_op` 登记了 `<->>`（`strict_word_similarity_dist_op`）。

但这两个算子算的是**词相似度**，不是几何距离：

- `word_similarity_dist_op` —— 目标词与查询串之间的词相似度；
- `strict_word_similarity_dist_op` —— 严格版本，要求词边界对齐。

它们的值域是 `[0, 1]`。**方向上确实是「越小越像」**——
`contrib/pg_trgm/trgm_op.c:word_similarity_dist_op` 的实现最后一行是：

```c
	PG_RETURN_FLOAT4(1.0 - res);
```

`res` 是词相似度（越大越像），返回的是 `1.0 - res`，
所以 **0 表示完全一样，1 表示完全不像**。

**这恰恰是最容易踩坑的地方**：方向对了，语义却完全不是几何距离。
一个「两段文字有多不像」的分数，被写成了看起来像向量距离的符号。

**所以 `<->` 这个符号在 PostgreSQL 生态里至少有两种完全不同的含义**：
cube 里是欧氏距离，pg_trgm 里是词相似度，pgvector 里又是欧氏距离。
任何时候看到 `<->`，都得先确认它是哪个扩展注册的。

### 11.4.3 pg_trgm 也走了同一套 KNN 协议

值得补一句：pg_trgm 的 GiST opclass 走的正是 11.2 讲的那套协议。

`contrib/pg_trgm/pg_trgm--1.3.sql:gist_trgm_ops`：

```sql
        OPERATOR        2       <-> (text, text) FOR ORDER BY pg_catalog.float_ops,
```

`pg_trgm--1.3.sql:gist_trgm_ops` 与 `pg_trgm--1.3--1.4.sql:gist_trgm_ops` 里还有 `<->>` 与 `<->>>`。

**同一个 `FOR ORDER BY float_ops` 机制，同一个 GiST 的最佳优先遍历，
被三个扩展各填了一套自己的算子进去**：cube 填几何距离，
pg_trgm 填词相似度，pgvector 填向量距离。

这印证了 L6 第二篇那句话——**PostgreSQL 给的是协议，不是算法**。
协议可以复用，算法必须自己写。

## 11.5 小结：PostgreSQL 给的是协议，不是算法

把这一章的结论收拢成一张表：

| 需求 | PostgreSQL 自带的能力 | 缺口 |
| --- | --- | --- |
| 存 n 维浮点向量 | `cube`（≤ 100 维，`float8`） | 维度、精度 |
| 按距离排序检索 | GiST / SP-GiST 的 KNN 协议（8 条 ORDER BY 算子） | 只有二维几何 |
| 精确近邻 | GiST 最佳优先遍历 | 与暴力同阶 |
| 近似近邻 | 无 | **完全没有** |
| 加新的索引算法 | `CREATE ACCESS METHOD` + `IndexAmRoutine` | 要从零实现一整套回调 |

最后一行是关键。PostgreSQL 提供的扩展点非常彻底——
你能写出自己的类型、自己的算子、自己的 opclass、自己的索引访问方法。
但**它不提供任何一种 ANN 数据结构**。

图索引（GraphANN）、分块倒排（IVF）、乘积量化（PQ）、
以及它们的各种变体，一个都不在内核里。

于是有了 pgvector：它把算法自己写出来，再把算法的行为塞进 PostgreSQL 的
索引框架。下一篇讲这个「塞」的过程——为什么复用 GiST 走不通，
以及一个完整的 AM 要写多少东西。
