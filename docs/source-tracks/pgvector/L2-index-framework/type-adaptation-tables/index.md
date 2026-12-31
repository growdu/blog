---
description: "两种 ANN 索引怎么接住四种向量类型？本文拆开 HnswTypeInfo 与 IvfflatTypeInfo 两张适配表的每个字段：maxDimensions 的字节预算、归一化路径、updateCenter 与 sumCenter 的互逆关系，以及默认 opclass 怎么选表。"
---
# 类型适配表：HnswTypeInfo 与 IvfflatTypeInfo 怎么把四种类型接进索引

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 深挖文。拆开 pgvector 两张类型适配表：`HnswTypeInfo`（typeName / maxDimensions / dimensions / normalize / checkValue / useFsm 六个字段）与 `IvfflatTypeInfo`（多出 itemSize / updateCenter / sumCenter 三个字段）；讲清这两张表怎么被 SQL 层的 support function（`hnsw_halfvec_support` 等）选中、为什么默认类型是 `vector`（opclass 里没写 FUNCTION 3 就走默认分支）、归一化标志如何决定余弦与内积距离能不能用、以及 `useFsm` 这个只有 `sparsevec` 才打开的字段意味着什么。所有行号锚定 pgvector `v0.8.7-147-g11d2b80`（commit `11d2b80`）。 | 2026-12-04 |

> 本文是「pgvector 源码内核」合集 L2 系列的第一篇。同系列下一篇：
> [索引访问方法：hnswhandler 与 ivfflathandler 怎么把索引接进 PostgreSQL](./../index-access-methods/index.md)
>
> 同合集的 L1 系列：
> [四种向量类型的内存布局](../../L1-types-and-distance/vector-type-memory-layout/index.md)、
> [距离算子与 SIMD 分派](../../L1-types-and-distance/distance-operators-and-simd/index.md)
>
> 本文所有行号基于 `/Users/growduduan/cwork/pgvector`，
> `git describe` = `v0.8.7-147-g11d2b80`，HEAD = `11d2b80`。
>
> **本文不讨论**：HNSW 图怎么建（L3）、IVFFlat 的 k-means 怎么跑（L4）、
> SQL 表面与运维（L5）。
> 这里只回答：**同一套索引算法，怎么服务于四种形状完全不同的向量类型。**

## 3.1 一个设计难题

pgvector 的两个索引（HNSW、IVFFlat）都是**通用算法**——
HNSW 是一张分层图，IVFFlat 是一组倒排 list，
两者都只关心「怎么比较两个点」。

但四种类型的形状完全不同：

| 类型 | 数据形状 | 怎么算距离 | 怎么算维度 |
| --- | --- | --- | --- |
| `vector` | float4 数组 | `VectorL2SquaredDistance` | `vector->dim` |
| `halfvec` | float16 数组 | `HalfvecL2SquaredDistance` | `vec->dim` |
| `bit` | 位串 | `BitHammingDistance` | `VARBITLEN` |
| `sparsevec` | 索引 + 值两段 | `SparsevecL2SquaredDistance` | `svec->dim` |

如果每种类型各写一套 HNSW，那四份代码要同步演进；
如果写成 `switch (type)`，那 `hnswinsert.c` 里会到处是类型分支。

pgvector 的答案是**两张函数指针表**——
把「跟类型有关的部分」抽出来，索引算法只面对一张表。

## 3.2 `HnswTypeInfo`：六个字段

`src/hnsw.h:HnswTypeInfo`：

```c
typedef struct HnswTypeInfo
{
	const char *typeName;
	int			maxDimensions;
	Datum		(*dimensions) (PG_FUNCTION_ARGS);
	Datum		(*normalize) (PG_FUNCTION_ARGS);
	void		(*checkValue) (Pointer v);
	bool		useFsm;
}			HnswTypeInfo;
```

逐字段看。

### 3.2.1 `typeName`：只用于报错

`const char *typeName` —— 类型名。代码里它只出现在错误信息里，
比如「halfvec cannot have more than 16000 dimensions for hnsw index」。

**它不参与任何逻辑判断。** 这一点值得记一下：
类型适配表里没有一个字段是「用来做类型分派」的——
所有分派都靠**函数指针本身**，不靠名字。

### 3.2.2 `maxDimensions`：索引允许的最大维度

这是**索引层面的限制**，与类型本身的限制不同。

对比一下：

| 类型 | 类型自身上限 | `maxDimensions` | 关系 |
| --- | --- | --- | --- |
| `vector` | 16000 | `HNSW_MAX_DIM` = 2000 | **索引更严** |
| `halfvec` | 16000 | `HNSW_MAX_DIM * 2` = 4000 | 索引更严 |
| `bit` | 无显式上限 | `HNSW_MAX_DIM * 32` = 64000 | 索引更松 |
| `sparsevec` | 10 亿 | `SPARSEVEC_MAX_DIM` = 10 亿 | 一样 |

`src/hnswutils.c:HnswGetTypeInfo` 的四张表：

```c
static const HnswTypeInfo typeInfo = {
    .typeName = "vector",
    .maxDimensions = HNSW_MAX_DIM,
    .dimensions = vector_dims,
    .normalize = l2_normalize,
    .checkValue = NULL,
    .useFsm = false
};
```

```c
static const HnswTypeInfo typeInfo = {
    .typeName = "halfvec",
    .maxDimensions = HNSW_MAX_DIM * 2,
    .dimensions = halfvec_vector_dims,
    .normalize = halfvec_l2_normalize,
    .checkValue = NULL,
    .useFsm = false
};
```

```c
static const HnswTypeInfo typeInfo = {
    .typeName = "bit",
    .maxDimensions = HNSW_MAX_DIM * 32,
    .dimensions = bitlength,
    .normalize = NULL,
    .checkValue = NULL,
    .useFsm = false
};
```

```c
static const HnswTypeInfo typeInfo = {
    .typeName = "sparsevec",
    .maxDimensions = SPARSEVEC_MAX_DIM,
    .dimensions = sparsevec_vector_dims,
    .normalize = sparsevec_l2_normalize,
    .checkValue = SparsevecCheckValue,
    .useFsm = true
};
```

**为什么 `vector` 的索引维度上限只有 2000，而类型本身允许 16000？**

HNSW 的元页要存维度数，元素元组要存向量本身。
2000 维 float4 = 8 KB，一个 8 KB 的元组在 8 KB 的页里放不下几个，
页内空间利用率会崩掉。

**`halfvec` 是 2000 × 2 = 4000**——因为 half 元素只有 2 字节，
4000 维 halfvec 的大小和 2000 维 vector 一样。

**`bit` 是 2000 × 32 = 64000**——一个 bit 只有 1/8 字节，
64000 位 = 8000 字节，和 2000 维 float4 一样。

**这三个数字是同一个约束的三种表达：元组必须放得进一页。**
`HNSW_MAX_DIM` 的单位其实是「字节预算 ÷ 每元素字节数」。

给 `vector` 和 `halfvec` 各建一个 3072 维的列。[HNSW 维度实验](/labs/pgvector/#dimensions)把列声明与索引检查拆开，哪一步才会出现不同结果？

### 3.2.3 `dimensions`：取维度数的函数

`Datum (*dimensions) (PG_FUNCTION_ARGS)` —— 传入一个值，返回它的维度数。

它是**通过 `DirectFunctionCall1Coll` 调用**的，不是直接调 C 函数指针。
看 `src/hnswutils.c:HnswCheckDim`：

```c
void
HnswCheckDim(int expected, const HnswTypeInfo * typeInfo, Oid collation, Datum value)
{
	int32		dim = DatumGetInt32(DirectFunctionCall1Coll(typeInfo->dimensions, collation, value));

	if (dim != expected)
		ereport(ERROR,
				(errcode(ERRCODE_DATA_EXCEPTION),
				 errmsg("expected %d dimensions, not %d", expected, dim)));
}
```

**为什么要走 fmgr 而不是直接调用？**

因为这些函数是**SQL 层可见的函数**（`vector_dims`、`halfvec_vector_dims`、
`sparsevec_vector_dims`、`bitlength`），它们注册在 `pg_proc` 里，
有自己的函数指针（`FmgrInfo`）、自己的 collation 处理。

走 `DirectFunctionCall1Coll` 意味着**collation 正确传递**。

对 `bit` 尤其重要——它的 `dimensions` 是 PostgreSQL 内置的 `bitlength`，
不可能直接拿 C 函数指针调。

### 3.2.4 `normalize`：归一化函数

`Datum (*normalize) (PG_FUNCTION_ARGS)` —— 把向量归一化成单位向量。

**这是整张表最关键的字段。** 它决定了：

1. 余弦距离和内积距离能不能用（两者都需要单位向量）；
2. 索引里存的是**原始值**还是**归一化后的值**。

注意 `bit` 的 `normalize` 是 `NULL`——
位向量没有「长度」的概念（不是欧氏空间），
Hamming / Jaccard 距离也不需要归一化。

### 3.2.5 `checkValue`：类型特定的额外检查

`void (*checkValue) (Pointer v)` —— 只 `sparsevec` 有：

```c
static void
SparsevecCheckValue(Pointer v)
{
	SparseVector *vec = (SparseVector *) v;

	if (vec->nnz > HNSW_MAX_NNZ)
		ereport(ERROR,
				(errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
				 errmsg("sparsevec cannot have more than %d non-zero elements for hnsw index", HNSW_MAX_NNZ)));
}
```

`HNSW_MAX_NNZ` = 1000（`src/hnsw.h:HNSW_MAX_NNZ`）。

**为什么 HNSW 对稀疏向量有额外的 nnz 上限，而类型本身允许 16000？**

因为 HNSW 的邻接表是**定长**的（`HnswGetLayerM(m, layer)` 个槽位）。
每个槽位存一个邻居指针，而邻居的**距离计算成本与 nnz 成正比**——
一个 nnz = 16000 的稀疏向量，每次距离比较要归并 32000 个元素。

`HNSW_MAX_NNZ = 1000` 是个性能上的护栏：
它保证单次距离比较的成本可控。

这个检查发生在**入索引**的时候（`src/hnswutils.c:HnswFormIndexValue`）：

```c
/* Check value */
if (typeInfo->checkValue != NULL)
    typeInfo->checkValue(DatumGetPointer(value));
```

注意它在**归一化之前**——先查原始值的 nnz。

### 3.2.6 `useFsm`：只有 sparsevec 打开

`bool useFsm` —— 是否使用 PostgreSQL 的 **FSM（Free Space Map，空闲空间图）**。

`src/hnswinsert.c:AddElementOnDisk`：

```c
bool		useFsm = !building && HnswGetTypeInfo(index)->useFsm;
```

**只有 `sparsevec` 是 `true`**。

FSM 的作用是：告诉索引「哪些页还有空位，可以往里插」，
避免每次插入都从头扫描所有页找空间。

**为什么只有稀疏向量需要？**

因为稀疏向量的元组大小**极不稳定**——nnz 从 1 到 1000，
元组大小从 24 字节到 8 KB 不等。

稠密向量的元组大小是**固定的**（维度定了，大小就定了），
插入位置可以用「每页塞 N 个」这种简单策略算出来；
而稀疏向量的大小差了两个数量级，必须靠 FSM 那种
「按空闲字节数记账」的机制，才能知道哪一页还塞得下一个大元组。

`src/hnswvacuum.c:MarkDeleted` 也用了同一个标志：

```c
bool		useFsm = HnswGetTypeInfo(index)->useFsm;
```

**注意 `!building`** —— 建索引时不走 FSM。
建索引是一次性全量写入，不需要「找空位」；
反而是 FSM 在建索引期间还没被正确维护。

## 3.3 `IvfflatTypeInfo`：多三个字段

`src/ivfflat.h:IvfflatTypeInfo`：

```c
typedef struct IvfflatTypeInfo
{
	const char *typeName;
	int			maxDimensions;
	Datum		(*dimensions) (PG_FUNCTION_ARGS);
	Datum		(*normalize) (PG_FUNCTION_ARGS);
	Size		(*itemSize) (int dimensions);
	void		(*updateCenter) (Pointer v, int dimensions, float *x);
	void		(*sumCenter) (Pointer v, int dimensions, float *x);
}			IvfflatTypeInfo;
```

前四个字段与 HNSW 一一对应。**多出来的三个，正是 IVFFlat 特有的需求**：

### 3.3.1 为什么多出这三个

IVFFlat 与 HNSW 的根本差别：

- **HNSW** 是图结构，每个点存自己的向量，**没有中心点**；
- **IVFFlat** 是倒排结构，每个 list 存一个**中心点**，
  插入时要算「向量到哪个中心最近」，k-means 时还要**更新中心**。

中心点是一个**通用表示**：IVFFlat 内部用 `float *x` 数组来算中心点
（L1 讲过 `IvfflatListData` 里那个 `Vector center`），
但**存进索引的中心点必须是原始类型的值**——
`vector` 的索引存 `vector` 格式的中心点，`halfvec` 存 `halfvec` 格式的。

这三个函数就是干这件事的：

| 函数 | 干什么 | 用在哪 |
| --- | --- | --- |
| `itemSize(dim)` | 这种类型在给定维度下占多少字节 | 分配中心点数组 |
| `updateCenter(v, dim, x)` | 把 `float` 数组 `x` **写回**类型 `v` 的表示 | k-means 迭代后更新中心点 |
| `sumCenter(v, dim, x)` | 把类型 `v` 的值**累加**到 `float` 数组 `x` | k-means 累加求和 |

**`updateCenter` 与 `sumCenter` 是一对逆运算**：
一个从 float 世界写回类型世界，一个从类型世界读回 float 世界。

### 3.3.2 `itemSize`

`src/ivfutils.c:VectorItemSize`：

```c
static Size
VectorItemSize(int dimensions)
{
	return VECTOR_SIZE(dimensions);
}

static Size
HalfvecItemSize(int dimensions)
{
	return HALFVEC_SIZE(dimensions);
}

static Size
BitItemSize(int dimensions)
{
	return VARBITTOTALLEN(dimensions);
}
```

这三个函数就是 L1 讲过的那三个尺寸宏的薄包装。

`itemSize` 的用途在 `src/ivfflat.h:VECTOR_ARRAY_SIZE`：

```c
#define VECTOR_ARRAY_SIZE(_length, _size) add_size(sizeof(VectorArrayData), mul_size(_length, MAXALIGN(_size)))
```

`VectorArray` 是一个**定长元素的数组**，每个元素占 `itemsize` 字节：

```c
typedef struct VectorArrayData
{
	int			length;
	int			maxlen;
	Size		itemsize;
	char	   *items;
}			VectorArrayData;
```

**为什么需要 `VectorArray` 而不是普通数组？**
因为不同类型的元素**大小不同**（`vector` 4 字节/维，`bit` 1/8 字节/维），
而 k-means 要在**同一批**样本上跑——样本和中心点必须同类型。

### 3.3.3 `updateCenter`：写回类型世界

`src/ivfutils.c:VectorUpdateCenter` 三个实现：

```c
static void
VectorUpdateCenter(Pointer v, int dimensions, float *x)
{
	Vector	   *vec = (Vector *) v;

	SET_VARSIZE(vec, VECTOR_SIZE(dimensions));
	vec->dim = dimensions;

	for (int i = 0; i < dimensions; i++)
		vec->x[i] = x[i];
}
```

```c
static void
HalfvecUpdateCenter(Pointer v, int dimensions, float *x)
{
	HalfVector *vec = (HalfVector *) v;

	SET_VARSIZE(vec, HALFVEC_SIZE(dimensions));
	vec->dim = dimensions;

	for (int i = 0; i < dimensions; i++)
	{
		float		value = x[i];

		if (value > HALF_MAX)
			value = HALF_MAX;
		else if (value < -HALF_MAX)
			value = -HALF_MAX;

		vec->x[i] = Float4ToHalfUnchecked(value);
	}
}
```

```c
static void
BitUpdateCenter(Pointer v, int dimensions, float *x)
{
	VarBit	   *vec = (VarBit *) v;
	unsigned char *nx = VARBITS(vec);

	SET_VARSIZE(vec, VARBITTOTALLEN(dimensions));
	VARBITLEN(vec) = dimensions;

	for (uint32 i = 0; i < VARBITBYTES(vec); i++)
		nx[i] = 0;

	for (int i = 0; i < dimensions; i++)
		nx[i / 8] |= (x[i] > 0.5 ? 1 : 0) << (7 - (i % 8));
}
```

三处差异都值得看：

**第一，`SET_VARSIZE` + 设置 `dim`。**
varlena 的大小和维度数要在写数据**之前**设好——
因为值是变长的，尺寸不对就写坏了。

**第二，`HalfvecUpdateCenter` 里的钳位。**
```c
if (value > HALF_MAX)
    value = HALF_MAX;
else if (value < -HALF_MAX)
    value = -HALF_MAX;
```
k-means 累加出来的平均值**可能超出 half 的表示范围**
（`HALF_MAX` = 65504）。不钳位的话 `Float4ToHalfUnchecked`
会把它变成 Inf，然后中心点就废了。

注意这里用的是 `Float4ToHalfUnchecked` 而不是带检查的 `Float4ToHalf`
——因为这里**主动钳位过**，值一定在范围内。

**第三，`BitUpdateCenter` 的阈值是 0.5 而不是 0。**
L1 讲 `binary_quantize` 时，规则是「正数记 1」；
但这里是「**大于 0.5** 记 1」。

**为什么不一样？**
因为这里的 `x` 不是原始向量，而是 **k-means 算出来的中心点**——
中心点的每个分量在 `[0, 1]` 之间（它是若干个 0/1 值的平均）。
「平均值 > 0.5」意味着「这一维超过半数是 1」，
这是把中心点重新量化回位串的合理规则。

而 `binary_quantize` 处理的是**原始向量**，分量可以是任意实数，
所以用「> 0 即为正」的符号规则。

**两处先清零再设置**：
```c
for (uint32 i = 0; i < VARBITBYTES(vec); i++)
    nx[i] = 0;
```
位串不能像 float 数组那样逐位覆盖——必须先清零，
否则上一轮的残留位会留在里面。

### 3.3.4 `sumCenter`：读回 float 世界

`src/ivfutils.c:VectorSumCenter`：

```c
static void
VectorSumCenter(Pointer v, int dimensions, float *x)
{
	Vector	   *vec = (Vector *) v;

	/* Safety check */
	IvfflatCheckExpectedDim(dimensions, vec->dim);

	/* Auto-vectorized */
	for (int i = 0; i < dimensions; i++)
		x[i] += vec->x[i];
}
```

```c
static void
HalfvecSumCenter(Pointer v, int dimensions, float *x)
{
	HalfVector *vec = (HalfVector *) v;

	/* Safety check */
	IvfflatCheckExpectedDim(dimensions, vec->dim);

	/* Auto-vectorized on aarch64 */
	for (int i = 0; i < dimensions; i++)
		x[i] += HalfToFloat4(vec->x[i]);
}
```

```c
static void
BitSumCenter(Pointer v, int dimensions, float *x)
{
	VarBit	   *vec = (VarBit *) v;

	/* Safety check */
	IvfflatCheckExpectedDim(dimensions, VARBITLEN(vec));

	for (int i = 0; i < dimensions; i++)
		x[i] += (float) (((VARBITS(vec)[i / 8]) >> (7 - (i % 8))) & 0x01);
}
```

**`HalfvecSumCenter` 里的 `HalfToFloat4` 是个性能问题**：
注释说 "Auto-vectorized on aarch64"——
在 ARM 上，编译器能识别 `HalfToFloat4` 这个模式并向量化；
在 x86 上它逐个转换。

**这正是 L1 讲过的那个问题**：halfvec 的距离计算有专门的 F16C 路径，
但 k-means 的中心点累加**没有**——它走的是这里的通用路径。

**`BitSumCenter` 逐位取出来加**——
`x[i]` 变成「这一维有多少个成员是 1」的浮点计数。

## 3.4 两张表怎么被选中

### 3.4.1 走 support function 还是走默认

`src/hnswutils.c:HnswGetTypeInfo`：

```c
const		HnswTypeInfo *
HnswGetTypeInfo(Relation index)
{
	FmgrInfo   *procinfo = HnswOptionalProcInfo(index, HNSW_TYPE_INFO_PROC);

	if (procinfo == NULL)
	{
		static const HnswTypeInfo typeInfo = {
			.typeName = "vector",
			.maxDimensions = HNSW_MAX_DIM,
			.dimensions = vector_dims,
			.normalize = l2_normalize,
			.checkValue = NULL,
			.useFsm = false
		};

		return (&typeInfo);
	}
	else
		return (const HnswTypeInfo *) DatumGetPointer(FunctionCall0Coll(procinfo, InvalidOid));
}
```

**逻辑很简单**：opclass 里**有没有** FUNCTION 3（HNSW_TYPE_INFO_PROC）？

- **没有** → 用默认的 `vector` 表；
- **有** → 调用那个 support function，让它返回自己的表。

对照 `sql/vector.sql` 的 opclass 定义：

```sql
CREATE OPERATOR CLASS vector_l2_ops
	FOR TYPE vector USING hnsw AS
	OPERATOR 1 <-> (vector, vector) FOR ORDER BY float_ops,
	FUNCTION 1 vector_l2_squared_distance(vector, vector);
```

**没有 FUNCTION 3** —— `vector` 走默认表。

```sql
CREATE OPERATOR CLASS halfvec_l2_ops
	FOR TYPE halfvec USING hnsw AS
	OPERATOR 1 <-> (halfvec, halfvec) FOR ORDER BY float_ops,
	FUNCTION 1 halfvec_l2_squared_distance(halfvec, halfvec),
	FUNCTION 3 hnsw_halfvec_support(internal);
```

**有 FUNCTION 3** —— `halfvec` 走 `hnsw_halfvec_support`。

所以那张默认表的 `typeName = "vector"` 不是巧合，
是**「opclass 没指定时按 vector 处理」这条约定的编码**。

### 3.4.2 support function 只是个返回指针的壳

`src/hnswutils.c:hnsw_halfvec_support`：

```c
FUNCTION_PREFIX PG_FUNCTION_INFO_V1(hnsw_halfvec_support);
Datum
hnsw_halfvec_support(PG_FUNCTION_ARGS)
{
	static const HnswTypeInfo typeInfo = {
		.typeName = "halfvec",
		.maxDimensions = HNSW_MAX_DIM * 2,
		.dimensions = halfvec_vector_dims,
		.normalize = halfvec_l2_normalize,
		.checkValue = NULL,
		.useFsm = false
	};

	PG_RETURN_POINTER(&typeInfo);
}
```

它**不接收任何参数**（`PG_FUNCTION_ARGS` 但一个都不用），
只是把一个静态结构体的指针返回去。

**为什么绕这一圈？**
因为 SQL 层的 opclass 只能引用**数据库里的函数**，
而结构体指针没法直接写进 SQL。所以要包一个 C 函数，
注册成 `hnsw_halfvec_support(internal)`，
opclass 才能引用它。

`static` 关键字保证这个结构体**只初始化一次**，
每次调用返回同一个指针——所以调用方可以安全地缓存它。

`PGDLLEXPORT Datum vector_dims(PG_FUNCTION_ARGS);` 这类前置声明
（`src/hnswutils.c:vector_dims`）就是为了让 `hnswutils.c` 能引用
定义在 `vector.c` 里的那些函数：

```c
PGDLLEXPORT Datum vector_dims(PG_FUNCTION_ARGS);
PGDLLEXPORT Datum halfvec_vector_dims(PG_FUNCTION_ARGS);
PGDLLEXPORT Datum sparsevec_vector_dims(PG_FUNCTION_ARGS);

PGDLLEXPORT Datum l2_normalize(PG_FUNCTION_ARGS);
PGDLLEXPORT Datum halfvec_l2_normalize(PG_FUNCTION_ARGS);
PGDLLEXPORT Datum sparsevec_l2_normalize(PG_FUNCTION_ARGS);
```

## 3.5 归一化：谁在什么时候被调用

### 3.5.1 归一化发生在入索引之前

`src/hnswutils.c:HnswFormIndexValue`：

```c
bool
HnswFormIndexValue(Datum *out, Datum *values, bool *isnull, const HnswTypeInfo * typeInfo, HnswSupport * support)
{
	/* Detoast once for all calls */
	Datum		value = PointerGetDatum(PG_DETOAST_DATUM(values[0]));

	/* Check value */
	if (typeInfo->checkValue != NULL)
		typeInfo->checkValue(DatumGetPointer(value));

	/* Normalize if needed */
	if (support->normprocinfo != NULL)
	{
		if (!HnswCheckNorm(support, value))
			return false;

		value = HnswNormValue(typeInfo, support->collation, value);
	}

	*out = value;

	return true;
}
```

四个要点：

1. **`PG_DETOAST_DATUM` 先做一次**——
   注释写明 "Detoast once for all calls"。
   值可能是压缩的、可能存在 TOAST 表里，
   归一化要访问它的元素，必须先解开。

2. **`checkValue` 在归一化之前**——
   查的是**原始值**的 nnz。归一化后的稀疏向量 nnz 可能变小
   （归一化会把极小值变成 0），所以必须先查。

3. **归一化只在 `normprocinfo != NULL` 时做**。
   `normprocinfo` 来自 opclass 的 FUNCTION 2：
   - `vector_cosine_ops` 有 `FUNCTION 2 vector_norm` → 要归一化；
   - `vector_l2_ops` 没有 → 不归一化。

4. **`HnswCheckNorm` 检查范数非零**：
   ```c
   bool
   HnswCheckNorm(HnswSupport * support, Datum value)
   {
       return DatumGetFloat8(FunctionCall1Coll(support->normprocinfo, support->collation, value)) > 0;
   }
   ```
   **零向量不能归一化**（0/0 = NaN）。
   零向量直接**跳过入索引**（`return false`）——
   不报错，只是不进索引。

### 3.5.2 归一化后的值才是索引里存的值

`HnswFormIndexValue` 的返回值 `*out` 就是要写进索引的值。
**它是归一化后的。**

所以：余弦 opclass 的 HNSW 索引里，存的是**单位向量**。
查询时算的是「查询向量（归一化后）到索引里的单位向量」的内积——
这正好是余弦相似度。

这也解释了一件事：**用余弦 opclass 建的索引，不能用 L2 距离查**。
索引里存的就是归一化后的值，用别的度量去查，语义就错了。

（`sql/vector.sql` 里 `vector_cosine_ops` 的 FUNCTION 1 是
`vector_negative_inner_product`，而不是 `vector_cosine_distance`——
归一化之后余弦距离和负内积是同一个东西。）

### 3.5.3 IVFFlat 的归一化：批量版本

IVFFlat 多了一个 `IvfflatNormVectors`（`src/ivfutils.c:IvfflatNormVectors`）：

```c
void
IvfflatNormVectors(const IvfflatTypeInfo * typeInfo, Oid collation, VectorArray arr, int dimensions, MemoryContext tmpCtx)
{
	MemoryContext oldCtx = MemoryContextSwitchTo(tmpCtx);

	for (int i = 0; i < arr->length; i++)
	{
		Datum		value = PointerGetDatum(VectorArrayGet(arr, i));
		Datum		newValue = IvfflatNormValue(typeInfo, collation, value);

		/* Safety check */
		IvfflatCheckDim(dimensions, typeInfo, collation, newValue);

		VectorArraySet(arr, i, DatumGetPointer(newValue));
		MemoryContextReset(tmpCtx);
	}

	MemoryContextSwitchTo(oldCtx);
}
```

**逐个归一化，但每次都重置内存上下文**：
`MemoryContextReset(tmpCtx)` 在循环**内部**——
每次归一化产生的临时内存立刻释放，不累积。

这是因为 k-means 的样本量可能很大（默认采样 10000 行 × 维度），
每个归一化结果都是一份新的 varlena 拷贝。

`MemoryContextSwitchTo(tmpCtx)` / `SwitchTo(oldCtx)` 这一对是
PostgreSQL 的标准做法：**在临时上下文里干活，干完切回去**。

## 3.6 两张表的并排对照

| 字段 | `HnswTypeInfo` | `IvfflatTypeInfo` | 为什么 IVFFlat 多要 |
| --- | --- | --- | --- |
| `typeName` | ✅ | ✅ | 报错用 |
| `maxDimensions` | ✅ | ✅ | 元组必须放得进一页 |
| `dimensions` | ✅ | ✅ | 取维度数 |
| `normalize` | ✅ | ✅ | 归一化成单位向量 |
| `checkValue` | ✅ | ❌ | 稀疏向量的 nnz 上限是 HNSW 特有的 |
| `useFsm` | ✅ | ❌ | FSM 是 HNSW 的插入策略 |
| `itemSize` | ❌ | ✅ | 中心点数组的元素大小 |
| `updateCenter` | ❌ | ✅ | 把 float 中心写回类型表示 |
| `sumCenter` | ❌ | ✅ | 把类型值累加到 float 中心 |

**IVFFlat 没有 `checkValue` 和 `useFsm`**：
- IVFFlat 不对稀疏向量做 nnz 检查——因为 `sparsevec` **根本没有 IVFFlat opclass**
  （`sql/vector.sql` 里 `sparsevec_*_ops` 全是 `USING hnsw`）。
  这是自洽的：没有 sparsevec 的 IVFFlat 索引，就没有 sparsevec 的值要检查。
- IVFFlat 不用 FSM：它的插入位置是「算到哪个 list 最近」决定的，
  不是「找空位」。

## 3.7 这两张表为什么能撑住四种类型

回到 3.1 的设计难题。现在可以回答了：

**HNSW 只需要知道三件事**：
1. 怎么取维度（`dimensions`）；
2. 怎么归一化（`normalize`）；
3. 额外要检查什么（`checkValue`）。

距离计算**不在表里** —— 它走 opclass 的 FUNCTION 1，
是另一条通道。表里没有距离函数，
是因为**距离函数由 opclass 决定，而类型表由 FUNCTION 3 决定**——
两件事，两个正交的维度。

**IVFFlat 额外要知道三件事**：
1. 这种类型占多少字节（`itemSize`）；
2. 怎么把 float 中心写回这种类型（`updateCenter`）；
3. 怎么把这种类型的值累加到 float 中心（`sumCenter`）。

这三件事的共同前提是：**IVFFlat 需要维护中心点**，
而中心点必须在「原始类型」与「float 数组」之间来回转换。

**四种类型的适配工作量**：
- `vector`：三个函数都是平凡的；
- `halfvec`：`updateCenter` 要钳位、`sumCenter` 要转换；
- `bit`：`updateCenter` 要清零 + 阈值量化、`sumCenter` 要逐位取；
- `sparsevec`：**没有 IVFFlat 适配** —— 因为它不需要。

## 3.8 边界与小结

本文只讲**两张类型适配表**。它没讲：

- 索引访问方法怎么注册 → [索引访问方法](./../index-access-methods/index.md)（同阶段下一篇）
- HNSW 图怎么建 → L3「HNSW 分层图」
- IVFFlat 的 k-means 怎么跑 → L4「IVFFlat 倒排」

七条带走的：

1. **`HnswTypeInfo` 六个字段**：`typeName` / `maxDimensions` /
   `dimensions` / `normalize` / `checkValue` / `useFsm`；
   `IvfflatTypeInfo` 多三个：`itemSize` / `updateCenter` / `sumCenter`。
2. **`maxDimensions` 的单位是「字节预算 ÷ 元素字节数」**：
   `vector` 2000、`halfvec` 4000、`bit` 64000——三个数字指向同一个约束。
3. **类型表里没有距离函数**：距离走 opclass 的 FUNCTION 1，
   类型走 FUNCTION 3——两条正交的通道。
4. **默认表是 `vector`**：opclass 里没写 FUNCTION 3 就走默认分支。
5. **`normalize` 决定了索引里存的是归一化后的值**：
   所以余弦 opclass 的索引不能用 L2 距离查。
6. **零向量不入索引**：`HnswCheckNorm` 判范数为 0 就跳过，不报错。
7. **`useFsm` 只有 sparsevec 打开**：因为只有稀疏向量的元组大小极不稳定，
   需要 FSM 那种按空闲字节记账的机制。
   `updateCenter` 与 `sumCenter` 是一对逆运算——
   一个写回类型世界，一个读回 float 世界。

## 引用

本文涉及的字段、常量与函数，均取自 pgvector 源码
（`/Users/growduduan/cwork/pgvector`，`git describe` = `v0.8.7-147-g11d2b80`，
HEAD = `11d2b80`，核对时间：2026-12-04）：

| 事实 | 出处 |
| --- | --- |
| `HnswTypeInfo` 的六个字段 | `src/hnsw.h:HnswTypeInfo` |
| `IvfflatTypeInfo` 的九个字段 | `src/ivfflat.h:IvfflatTypeInfo` |
| `HNSW_MAX_DIM` = 2000、`HNSW_MAX_NNZ` = 1000、`IVFFLAT_MAX_DIM` = 2000 | `src/hnsw.h:HNSW_MAX_DIM`、`src/ivfflat.h:IVFFLAT_MAX_DIM` |
| 四种类型的 `HnswTypeInfo` 实例 | `src/hnswutils.c:HnswGetTypeInfo` |
| `HnswGetTypeInfo` 的默认分支与 support function 分支 | 同上 |
| `hnsw_halfvec_support` / `hnsw_bit_support` / `hnsw_sparsevec_support` 的实现 | `src/hnswutils.c:hnsw_halfvec_support` |
| `SparsevecCheckValue` 的 nnz 上限检查 | `src/hnswutils.c:SparsevecCheckValue` |
| `HnswCheckDim` 用 `DirectFunctionCall1Coll` 取维度 | `src/hnswutils.c:HnswCheckDim` |
| `HnswFormIndexValue` 的四步：detoast → checkValue → 归一化 → 赋值 | `src/hnswutils.c:HnswFormIndexValue` |
| `HnswCheckNorm` 的零范数判断 | `src/hnswutils.c:HnswCheckNorm` |
| `useFsm` 的使用点（插入与 vacuum） | `src/hnswinsert.c:AddElementOnDisk`、`src/hnswvacuum.c:MarkDeleted` |
| `VectorItemSize` / `HalfvecItemSize` / `BitItemSize` | `src/ivfutils.c:VectorItemSize` |
| `VectorUpdateCenter` / `HalfvecUpdateCenter`（含钳位）/ `BitUpdateCenter`（含清零与 0.5 阈值） | `src/ivfutils.c:VectorUpdateCenter` |
| `VectorSumCenter` / `HalfvecSumCenter` / `BitSumCenter` | `src/ivfutils.c:VectorSumCenter` |
| `IvfflatNormVectors` 的逐个归一化 + 上下文重置 | `src/ivfutils.c:IvfflatNormVectors` |
| `VectorArray` 的结构与 `VECTOR_ARRAY_SIZE` | `src/ivfflat.h:VectorArrayData`、`src/ivfflat.h:VECTOR_ARRAY_SIZE` |
| opclass 里 FUNCTION 3 的有无决定走哪张表 | `sql/vector.sql` |
| `sparsevec` 只有 hnsw opclass、没有 ivfflat | `sql/vector.sql` |
