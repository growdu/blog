---
description: "pgvector 的四种距离算子是怎么算出来的？本文拆开 L2、负内积、余弦与 L1 的数学定义，稠密 float4 与稀疏两套实现，target_clones 与函数指针两套 SIMD 分派，以及 AVX-512 怎么手工查 CPUID 判断 OSXSAVE 与 XCR0。"
---
# 距离算子与 SIMD 分派：L2、内积、余弦与 L1 是怎么算出来的

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 深挖文。拆开 pgvector 的四组距离代码：`vecutils.c` 稠密 float4 版、 `halfutils.c` 半精度版（默认实现 + F16C 指令路径 + SVE2 路径）、`bitutils.c` 位版（AVX-512 VPOPCNTDQ 路径 + SVE 路径）、`sparseutils.c` 稀疏版；讲清四种度量的数学定义与「余弦距离被夹在 [0,2]」的实现细节、`target_clones` 编译期分派与函数指针运行时分派这两套机制的差别与各自代价、为什么 AVX-512 路径必须手工查 CPUID 而不能靠 `target_clones`、以及稀疏向量那个把复杂度从 O(nnz_a × nnz_b) 降到 O(nnz_a + nnz_b) 的双指针归并。所有行号锚定 pgvector `v0.8.7-147-g11d2b80`（commit `11d2b80`）。 | 2026-12-04 |

> 本文是「pgvector 源码内核」合集 L1 系列的第二篇。同系列上一篇：
> [四种向量类型的内存布局：vector、halfvec、bit 与 sparsevec](./../vector-type-memory-layout/index.md)
>
> 本文所有行号基于 `/Users/growduduan/cwork/pgvector`，
> `git describe` = `v0.8.7-147-g11d2b80`，HEAD = `11d2b80`。
>
> **本文不讨论**：索引怎么用这些距离函数（HNSW 在 L3、IVFFlat 在 L4）、
> SQL 表面与运维（L5）。
> 这里只回答：**给定两个向量，pgvector 怎么算出它们的距离，
> 以及它怎么在一条代码里同时支持好几种 CPU。**

## 2.1 为什么距离算子值得单独一章

向量检索的性能，90% 花在**比较**上，不在 I/O 上。
HNSW 每插一个点要比较几十次、每查一次要比较几百次；
IVFFlat 每查一次要比较几千次。

所以「距离算子怎么实现」直接决定了：
- 你的 QPS 上限；
- 你能不能用 `halfvec` 把内存砍一半（同时不牺牲太多召回）；
- 你的 CPU 换代时能不能自动吃到新指令集。

pgvector 在这上面用了三层功夫：

1. **数学层**：四种度量的定义，以及余弦距离为什么不是「1 - cos」而是
   要夹在 `[0, 2]`；
2. **分派层**：`target_clones`（编译期，让编译器生成多个版本）
   与函数指针（运行期，pgvector 手工写 CPUID 检测）；
3. **算法层**：稠密向量的连续扫描、稀疏向量的双指针归并、
   位向量的 popcount。

读完这一章，你应该能回答：

1. 为什么 `vector_l2_squared_distance` 存在，而 `l2_distance` 要对它做 `sqrt`？
2. `target_clones` 和函数指针这两种 SIMD 分派，分别在什么时候做决定？
3. 为什么 AVX-512 的 popcount 路径必须手工查 CPUID，而 L2 距离可以交给
   `target_clones`？
4. 稀疏向量的距离怎么做到 O(nnz_a + nnz_b) 而不是 O(nnz_a × nnz_b)？
5. 为什么 `cosine_distance` 的结果要夹在 `[0, 2]`，而不是 `[-1, 1]`？

## 2.2 数学层：四种度量

### 2.2.1 定义

| 度量 | 公式 | pgvector 的函数 | SQL 操作符 |
| --- | --- | --- | --- |
| L2 距离 | `‖a - b‖₂` | `l2_distance` | `<->` |
| L2 平方距离 | `‖a - b‖₂²` | `vector_l2_squared_distance` | **无独立操作符** |
| 内积 | `a · b` | `inner_product` | **无独立操作符** |
| 负内积 | `-a · b` | `vector_negative_inner_product` | `<#>` |
| 余弦距离 | `1 - cos(a, b)` | `cosine_distance` | `<=>` |
| L1 距离 | `Σ|aᵢ - bᵢ|` | `l1_distance` | `<+>` |

**SQL 层的操作符比 C 层的函数少**：`inner_product` 与
`vector_l2_squared_distance` 有函数但**没有操作符**——
它们只作为 opclass 的 support function 内部使用。

对外暴露的是**负内积**（`<#>`）而不是内积——
因为索引要的是「越小越近」，负内积正好满足
（内积越大越近，取负就变成越小越近）。

对照 `sql/vector.sql` 的定义：

```sql
CREATE OPERATOR <-> (
	LEFTARG = vector, RIGHTARG = vector, PROCEDURE = l2_distance,
	COMMUTATOR = '<->'
);

CREATE OPERATOR <#> (
	LEFTARG = vector, RIGHTARG = vector, PROCEDURE = vector_negative_inner_product,
	COMMUTATOR = '<#>'
);

CREATE OPERATOR <=> (
	LEFTARG = vector, RIGHTARG = vector, PROCEDURE = cosine_distance,
	COMMUTATOR = '<=>'
);

CREATE OPERATOR <+> (
	LEFTARG = vector, RIGHTARG = vector, PROCEDURE = l1_distance,
	COMMUTATOR = '<+>'
);
```

### 2.2.2 为什么要有「L2 平方距离」

`src/vector.c:l2_distance`：

```c
Datum
l2_distance(PG_FUNCTION_ARGS)
{
	Vector	   *a = PG_GETARG_VECTOR_P(0);
	Vector	   *b = PG_GETARG_VECTOR_P(1);

	CheckDims(a, b);

	PG_RETURN_FLOAT8(sqrt((double) VectorL2SquaredDistance(a->dim, a->x, b->x)));
}

Datum
vector_l2_squared_distance(PG_FUNCTION_ARGS)
{
	Vector	   *a = PG_GETARG_VECTOR_P(0);
	Vector	   *b = PG_GETARG_VECTOR_P(1);

	CheckDims(a, b);

	PG_RETURN_FLOAT8((double) VectorL2SquaredDistance(a->dim, a->x, b->x));
}
```

**数学上，平方距离和距离的大小顺序完全一致**（`sqrt` 单调递增）。
所以在「找出最近的 k 个」这个任务里，平方距离给出的**排序结果完全相同**，
但省掉了每次比较后的 `sqrt`。

`sqrt` 一次大约 15–20 周期。HNSW 一次查询比较几百次、一次插入比较几十次，
省下来的就是几万到几百万周期。

这解释了一件实际的事：**HNSW 索引内部用的是 L2 平方距离**
（`<#>` 对应的 distance function），不是 `<->`。
L3 会看到具体代码。

反过来，**如果你只要最终的距离值**（比如 `ORDER BY embedding <-> query LIMIT 10`
然后把距离显示出来），那用 `<->` 是对的——用户要看的是真实的欧氏距离。

### 2.2.3 余弦距离为什么夹在 `[0, 2]`

`src/vector.c:cosine_distance`：

```c
Datum
cosine_distance(PG_FUNCTION_ARGS)
{
	Vector	   *a = PG_GETARG_VECTOR_P(0);
	Vector	   *b = PG_GETARG_VECTOR_P(1);
	double		similarity;

	CheckDims(a, b);

	similarity = VectorCosineSimilarity(a->dim, a->x, b->x);

#ifdef _MSC_VER
	/* /fp:fast may not propagate NaN */
	if (isnan(similarity))
		PG_RETURN_FLOAT8(NAN);
#endif

	/* Keep in range */
	if (similarity > 1)
		similarity = 1.0;
	else if (similarity < -1)
		similarity = -1.0;

	PG_RETURN_FLOAT8(1.0 - similarity);
}
```

相似度 `cos(a,b)` 的理论范围是 `[-1, 1]`，所以
`1 - cos` 的范围是 `[0, 2]`：

- `cos = 1`（完全同向）→ 距离 `0`；
- `cos = 0`（正交）→ 距离 `1`；
- `cos = -1`（完全反向）→ 距离 `2`。

**为什么必须夹？** 因为浮点误差会让 `cos` 算出 `1.0000000001` 或
`-1.0000000001`。不夹的话，距离就会变成 `-1e-10` 或 `2.0000000001`——
后者会让某些距离函数的**三角不等式**假设被破坏（见 2.3.3）。

**注意 MSVC 的特殊分支**：`/fp:fast` 模式下 MSVC 不会传播 NaN，
所以显式检查并返回 NaN。这是个平台兼容补丁，
在 GCC/Clang 下 `#ifdef` 整段不存在。

### 2.2.4 球面距离：给 k-means 用的第五种度量

`src/vector.c:vector_spherical_distance`：

```c
/*
 * Get the distance for spherical k-means
 * Currently uses angular distance since needs to satisfy triangle inequality
 * Assumes inputs are unit vectors (skips norm)
 */
Datum
vector_spherical_distance(PG_FUNCTION_ARGS)
{
	Vector	   *a = PG_GETARG_VECTOR_P(0);
	Vector	   *b = PG_GETARG_VECTOR_P(1);
	double		distance;

	CheckDims(a, b);

	distance = (double) VectorInnerProduct(a->dim, a->x, b->x);

	/* Prevent NaN with acos with loss of precision */
	if (distance > 1)
		distance = 1;
	else if (distance < -1)
		distance = -1;

	PG_RETURN_FLOAT8(acos(distance) / M_PI);
}
```

这是**余弦距离的替代品**。注释说明了原因：

> Currently uses angular distance since needs to satisfy triangle inequality

余弦距离 `1 - cos(θ)` **不满足三角不等式**。
三角不等式是 k-means 这类算法的前提——它用「距离」来分组，
如果距离本身不是一个合法的度量，分组结果就没有意义。

角度距离 `θ/π`（`acos(cosθ) / π`，值域 `[0, 1]`）满足三角不等式，
因为球面上的大圆弧度就是最短路径。

**但它假设输入是单位向量**（"skips norm"）——所以 `cos θ = a·b`
只有在 `‖a‖ = ‖b‖ = 1` 时才等于 `cos θ`。
这就是为什么 IVFFlat 建索引时会先把向量归一化（L4 会讲）。

`acos` 的参数也要夹：`acos(1.0000001)` 会返回 NaN，
所以先夹到 `[-1, 1]`。

查询 `[1,0]`，候选是 `[1,1]` 和 `[3,0]`。[切换四种距离算子](/labs/pgvector/#distance)，再把第二个候选缩短一半以上，看看哪种排序只看方向。

## 2.3 实现层：稠密 float4 版

### 2.3.1 四个函数的核心都是朴素循环

`src/vecutils.c` 全文只有 76 行。四个函数：

```c
VECTOR_TARGET_CLONES float
VectorL2SquaredDistance(int dim, float *ax, float *bx)
{
	float		distance = 0.0;

	/* Auto-vectorized */
	for (int i = 0; i < dim; i++)
	{
		float		diff = ax[i] - bx[i];

		distance += diff * diff;
	}

	return distance;
}
```

```c
VECTOR_TARGET_CLONES float
VectorInnerProduct(int dim, float *ax, float *bx)
{
	float		distance = 0.0;

	/* Auto-vectorized */
	for (int i = 0; i < dim; i++)
		distance += ax[i] * bx[i];

	return distance;
}
```

```c
VECTOR_TARGET_CLONES double
VectorCosineSimilarity(int dim, float *ax, float *bx)
{
	float		similarity = 0.0;
	float		norma = 0.0;
	float		normb = 0.0;

	/* Auto-vectorized */
	for (int i = 0; i < dim; i++)
	{
		similarity += ax[i] * bx[i];
		norma += ax[i] * ax[i];
		normb += bx[i] * bx[i];
	}

	/* Use sqrt(a * b) over sqrt(a) * sqrt(b) */
	return (double) similarity / sqrt((double) norma * (double) normb);
}
```

```c
/* Does not require FMA, but keep logic simple */
VECTOR_TARGET_CLONES float
VectorL1Distance(int dim, float *ax, float *bx)
{
	float		distance = 0.0;

	/* Auto-vectorized */
	for (int i = 0; i < dim; i++)
		distance += fabsf(ax[i] - bx[i]);

	return distance;
}
```

源码里那句 `/* Auto-vectorized */` 是**给编译器看的**：
它不是断言，而是「这段循环可以被自动向量化」的提示。
GCC / Clang 在 `-O2` 及以上会自动把这些循环转成 SIMD。

### 2.3.2 三个精度细节

**第一，余弦用 `sqrt(a·b)` 而不是 `sqrt(a)·sqrt(b)`。**

```c
/* Use sqrt(a * b) over sqrt(a) * sqrt(b) */
return (double) similarity / sqrt((double) norma * (double) normb);
```

`√(a·b)` 只做**一次**开方，`√a · √b` 做两次。两次开方会引入两次舍入，
而且在 `a`、`b` 都很大或都很小时，`a·b` 可能溢出或下溢。
一次开方既快又准。

**第二，累加用 `float` 而不是 `double`。**

四个函数里累加变量都是 `float`（32 位），只有返回值类型和
中间的乘法表达式提升到 `double`。这是**刻意的性能取舍**：
累加器保持在寄存器里、保持 32 位宽度，SIMD 一次能处理 8 个 float。

代价是精度：16000 维累加 `float`，误差会累积。
pgvector 选了这个取舍，因为它换来的是 8 倍的向量化吞吐。

（对比：`vector_norm`（`src/vector.c:vector_norm`）的累加用的是 `double`——
`norm += (double) ax[i] * (double) ax[i];`。
范数只算一次，精度更重要。）

**第三，L1 距离的注释。**

```c
/* Does not require FMA, but keep logic simple */
```

FMA（fused multiply-add，乘加合一）是 AVX2/FMA 指令集的特性。
L1 距离只有加减乘，没有「先乘后加」的累加模式，
所以不需要 FMA。注释说明为什么它仍然被放进 `target_clones`
的名单里——**保持四个函数的对称性**，改一处不改另一处会少心。

### 2.3.3 `target_clones`：编译期分派

`src/vecutils.c:VECTOR_TARGET_CLONES`：

```c
#if defined(USE_TARGET_CLONES) && defined(__x86_64__)
#if defined(USE_ARCH_TARGETS)
#define VECTOR_TARGET_CLONES __attribute__((target_clones("default", "arch=x86-64-v3", "arch=x86-64-v4")))
#else
#define VECTOR_TARGET_CLONES __attribute__((target_clones("default", "fma", "avx512f")))
#endif
#else
#define VECTOR_TARGET_CLONES
#endif
```

`__attribute__((target_clones(...)))` 是 GCC 11+ / Clang 的扩展：
编译器会为这个函数生成**多个副本**，每个副本针对一种指令集，
并在函数入口加一段**运行时的 CPU 检测跳转**。

三档的来源（`src/halfvec.h:USE_ARCH_TARGETS`）：

```c
#if (defined(__GNUC__) && __GNUC__ >= 12) || (defined(__clang_major__) && __clang_major__ >= 18)
#define USE_ARCH_TARGETS
#endif
```

- **新编译器**（GCC 12+ / Clang 18+）：用 `arch=x86-64-v3` / `arch=x86-64-v4`
  这类**架构级别**的名字。v3 = AVX2 + FMA + BMI 等，v4 = AVX-512。
  好处是编译器自动知道这一档能用哪些指令；
- **老编译器**：退到具体指令名 `"fma"` / `"avx512f"`；
- **其它平台**（ARM、MSVC 之外）：整个宏展开为空，函数就是普通的 C 函数。

`USE_TARGET_CLONES` 的定义在 `src/halfvec.h:USE_TARGET_CLONES`：

```c
/* target_clones requires glibc */
#if defined(USE_DISPATCH) && defined(__gnu_linux__) && defined(__has_attribute)
#if __has_attribute(target_clones)
#define USE_TARGET_CLONES
#endif
#endif
```

三个条件缺一不可：`USE_DISPATCH`（编译器够新）、
`__gnu_linux__`（**target_clones 依赖 glibc**）、以及
`__has_attribute(target_clones)`（编译器确实支持这个属性）。

**`target_clones` 的代价**：每个函数会生成 3 份机器码。
`vecutils.c` 有 4 个函数 → 12 份。加上 `halfutils.c` 的 4 个 →
更多。这会**增大 .so 文件体积**。

### 2.3.4 为什么 `target_clones` 在 ARM 上不可用

`USE_TARGET_CLONES` 要求 `__gnu_linux__`。
ARM64 上 pgvector 走的是**另一条路**：SVE2 指令（见 2.5.3）。
Linux on ARM64 的 SVE 向量长度是**运行期可变的**（128 到 2048 位），
编译期不知道实际长度，无法生成固定宽度的代码。
所以必须写成运行时分派 + 循环里问 `svcntb()`。

**这是一个重要的架构分界**：

| 架构 | 分派方式 | 原因 |
| --- | --- | --- |
| x86-64 | `target_clones`（编译期） | 指令集宽度固定，编译器能生成多版本 |
| ARM64（SVE2） | 函数指针（运行期） | 向量长度运行期才知道 |
| ARM64（无 SVE） | 纯 C + 自动向量化 | 退路 |
| 其它 | 纯 C + 自动向量化 | 退路 |

## 2.4 分派层：函数指针（运行时分派）

### 2.4.1 bitutils 的三段式结构

`src/bitutils.c` 是最清楚的分派范例。三个部分：

**第一段：函数指针声明**（`src/bitutils.c:BitHammingDistance`）：

```c
uint64		(*BitHammingDistance) (uint32 bytes, unsigned char *ax, unsigned char *bx, uint64 distance);
double		(*BitJaccardDistance) (uint32 bytes, unsigned char *ax, unsigned char *bx, uint64 ab, uint64 aa, uint64 bb);
```

**第二段：默认实现**（`src/bitutils.c:BitHammingDistanceDefault`）：

```c
BIT_TARGET_CLONES static uint64
BitHammingDistanceDefault(uint32 bytes, unsigned char *ax, unsigned char *bx, uint64 distance)
{
#ifdef popcount64
	for (; bytes >= sizeof(uint64); bytes -= sizeof(uint64))
	{
		uint64		axs;
		uint64		bxs;

		/* Ensure aligned */
		memcpy(&axs, ax, sizeof(uint64));
		memcpy(&bxs, bx, sizeof(uint64));

		distance += popcount64(axs ^ bxs);

		ax += sizeof(uint64);
		bx += sizeof(uint64);
	}
#endif

	for (uint32 i = 0; i < bytes; i++)
		distance += pg_number_of_ones[ax[i] ^ bx[i]];

	return distance;
}
```

**第三段：CPU 检测与绑定**（`src/bitutils.c:BitvecInit`）：

```c
void
BitvecInit(void)
{
	/*
	 * Could skip pointer when single function, but no difference in
	 * performance
	 */
	BitHammingDistance = BitHammingDistanceDefault;
	BitJaccardDistance = BitJaccardDistanceDefault;

#ifdef BIT_DISPATCH
	if (SupportsAvx512Popcount())
	{
		BitHammingDistance = BitHammingDistanceAvx512Popcount;
		BitJaccardDistance = BitJaccardDistanceAvx512Popcount;
	}
#elif defined(BIT_SVE_DISPATCH)
	if (SupportsSve())
	{
		BitHammingDistance = BitHammingDistanceSve;
		BitJaccardDistance = BitJaccardDistanceSve;
	}
#endif
}
```

`BitvecInit` 在扩展加载时调用一次（`src/vector.c:_PG_init`）：

```c
void
_PG_init(void)
{
	BitvecInit();
	HalfvecInit();
	HnswInit();
	IvfflatInit();
}
```

**四个模块都在这里初始化**：bitutils、halfutils、hnsw、ivfflat。

### 2.4.2 那个 `distance` 参数是干什么的

看默认实现的签名：

```c
uint64 BitHammingDistance(uint32 bytes, unsigned char *ax, unsigned char *bx, uint64 distance);
```

最后一个参数 `distance` 是**累加器的初值**，默认传 0。
但它不只是为了「累加」——**AVX-512 版本靠它接住尾部**：

```c
TARGET_AVX512_POPCOUNT static uint64
BitHammingDistanceAvx512Popcount(uint32 bytes, unsigned char *ax, unsigned char *bx, uint64 distance)
{
	__m512i		dist = _mm512_setzero_si512();

	for (; bytes >= sizeof(__m512i); bytes -= sizeof(__m512i))
	{
		__m512i		axs = _mm512_loadu_si512((const __m512i *) ax);
		__m512i		bxs = _mm512_loadu_si512((const __m512i *) bx);

		dist = _mm512_add_epi64(dist, _mm512_popcnt_epi64(_mm512_xor_si512(axs, bxs)));

		ax += sizeof(__m512i);
		bx += sizeof(__m512i);
	}

	distance += _mm512_reduce_add_epi64(dist);

	return BitHammingDistanceDefault(bytes, ax, bx, distance);
}
```

**这是整套实现里最关键的一个设计**：

1. 主循环按 64 字节（一个 `__m512i`）步进；
2. 循环结束后 `bytes` 是**剩余的尾巴**（0 到 63 字节）；
3. `ax` / `bx` 已经**指向尾巴的起点**；
4. 把累加结果交给 `BitHammingDistanceDefault` 的**尾部处理**，
   并把已累加的 `distance` 传进去。

**注意它调用的是 `Default` 版本，而不是自己再写一遍尾部逻辑。**
默认版本是 `static` 的，在同一个文件里，所以可以这么调。
这避免了「两条路径的尾部处理不一致」这种经典 bug。

**尾部必须用默认版本**，因为默认版本是按 8 字节（`uint64`）处理的，
而 AVX-512 版本处理完 64 字节的整块后，剩余可能是任意字节数（0–63）。
默认版本能处理任意尾巴。

### 2.4.3 `memcpy` 对齐：为什么不用指针强转

默认实现里有个容易被忽略的写法：

```c
/* Ensure aligned */
memcpy(&axs, ax, sizeof(uint64));
memcpy(&bxs, bx, sizeof(uint64));
```

这里**没有**写成 `axs = *(uint64 *) ax;`。

原因是**对齐**：`VarBit` 的数据起始位置由 PostgreSQL 的 varlena 头长度决定，
**不保证 8 字节对齐**。在 x86-64 上未对齐访问不会崩（只是慢一点），
但在其它架构上可能直接 SIGBUS。ARM64 上未对齐访问通常也行，
但某些嵌入式配置会严格对齐。

用 `memcpy` 的话，编译器会把它优化成一条 `mov` 指令（因为是常量大小），
**既没有对齐问题，也没有性能损失**。

这是 C 里的标准惯用法：**永远不要为了省一次 memcpy 而强转指针**。

### 2.4.4 popcount64 的三档宏

`src/bitutils.c:popcount64`：

```c
/* Use built-ins when possible for Postgres < 19 for inlining */
#if PG_VERSION_NUM >= 190000
#define popcount64(x) pg_popcount64(x)
#elif defined(HAVE__BUILTIN_POPCOUNT) && (defined(HAVE_LONG_INT_64) || SIZEOF_LONG == 8)
#define popcount64(x) __builtin_popcountl(x)
#elif defined(HAVE__BUILTIN_POPCOUNT) && (defined(HAVE_LONG_LONG_INT_64) || SIZEOF_LONG_LONG == 8)
#define popcount64(x) __builtin_popcountll(x)
#elif !defined(_MSC_VER)
/* Fails to resolve with MSVC */
#define popcount64(x) pg_popcount64(x)
#endif
```

四档，按优先级：

1. **PG 19+**：`pg_popcount64`——PostgreSQL 19 把 popcount 变成了
   可以在事务内内联的函数（用 `pg_attribute_...` 之类的机制），
   所以优先用它；
2. **`__builtin_popcountl`**：GCC/Clang 内建，要求 `long` 是 64 位；
3. **`__builtin_popcountll`**：同上，但用 `long long`；
4. **MSVC**：**没有 fallback**——`#elif !defined(_MSC_VER)` 把它排除了，
   因为 MSVC 里 `pg_popcount64` 解析不了（会编译失败）。

结果：**MSVC 编译时 `popcount64` 这个宏根本没定义**，
于是 `#ifdef popcount64` 那整块（8 字节快路径）**被跳过**，
只走字节级的 `pg_number_of_ones[ax[i] ^ bx[i]]` 查表。

MSVC 上 bit 距离慢，原因是**代码里明写的**。

### 2.4.5 为什么 AVX-512 必须手工查 CPUID

`src/bitutils.c:SupportsAvx512Popcount`：

```c
#define CPU_FEATURE_OSXSAVE         (1 << 27)	/* F1 ECX */
#define CPU_FEATURE_AVX512F         (1 << 16)	/* F7,0 EBX */
#define CPU_FEATURE_AVX512VPOPCNTDQ (1 << 14)	/* F7,0 ECX */

#ifdef _MSC_VER
#define TARGET_XSAVE
#else
#define TARGET_XSAVE __attribute__((target("xsave")))
#endif

TARGET_XSAVE static bool
SupportsAvx512Popcount(void)
{
	unsigned int exx[4] = {0, 0, 0, 0};

#if defined(USE__GET_CPUID)
	__get_cpuid(1, &exx[0], &exx[1], &exx[2], &exx[3]);
#else
	__cpuid(exx, 1);
#endif

	/* Check OS supports XSAVE */
	if ((exx[2] & CPU_FEATURE_OSXSAVE) != CPU_FEATURE_OSXSAVE)
		return false;

	/* Check XMM, YMM, and ZMM registers are enabled */
	if ((_xgetbv(0) & 0xe6) != 0xe6)
		return false;

#if defined(USE__GET_CPUID)
	__get_cpuid_count(7, 0, &exx[0], &exx[1], &exx[2], &exx[3]);
#else
	__cpuidex(exx, 7, 0);
#endif

	/* Check AVX512F */
	if ((exx[1] & CPU_FEATURE_AVX512F) != CPU_FEATURE_AVX512F)
		return false;

	/* Check AVX512VPOPCNTDQ */
	return (exx[2] & CPU_FEATURE_AVX512VPOPCNTDQ) == CPU_FEATURE_AVX512VPOPCNTDQ;
}
```

**为什么 `target_clones` 在这里用不了？**

`target_clones` 的候选是 `"default"` 和 `"popcnt"`（`src/bitutils.c:BIT_TARGET_CLONES`）——
**没有 AVX-512 选项**。原因是：

`target_clones` 生成的多个版本，编译器会在入口用 CPUID 挑一个。
但 **`vpopcntdq` 这条指令还需要 OS 配合**——
它依赖 AVX-512 的**向量寄存器状态**被 OS 启用。

**OSXSAVE + XCR0 检查就是这件事**：

- `CPU_FEATURE_OSXSAVE`（CPUID leaf 1, ECX bit 27）——CPU 告诉 OS
  「我支持 `XSAVE`/`XCR0` 状态保存」；
- `_xgetbv(0) & 0xe6`——读**操作系统**保存的 XCR0 寄存器，
  检查 XMM（bit 1）、YMM（bit 2）、ZMM（bit 5）这些状态位是否都已启用。

**如果 OS 没启用 ZMM 状态，执行 AVX-512 指令会触发 #UD 异常（非法指令）**，
进程直接崩。Linux 从 4.x 开始会默认启用；
但 hypervisor、老内核、某些容器运行时不一定。

所以这段代码**必须手工做**：编译器不替你检查 OS 状态。

**第三步是 `target("xsave")` 而不是 `target("avx512f,avx512vpopcntdq")`**——
检测函数本身**只允许用 XSAVE 指令**，不能用 AVX-512 指令。
否则在不支持 AVX-512 的机器上，检测函数自己就崩了。

### 2.4.6 AVX-512 的 popcount 指令

```c
dist = _mm512_add_epi64(dist, _mm512_popcnt_epi64(_mm512_xor_si512(axs, bxs)));
```

一行做三件事：

1. `_mm512_xor_si512(axs, bxs)`——逐位异或，**不同的位变成 1**；
2. `_mm512_popcnt_epi64(...)`——对每个 64 位通道做 popcount，
   得到「这一组 64 位里有多少位不同」；
3. `_mm512_add_epi64(dist, ...)`——累加 8 个 64 位通道。

这就是 Hamming 距离的定义：**两个位串中不同位的个数**。

Jaccard 距离需要三个 popcount：

```c
abx = _mm512_add_epi64(abx, _mm512_popcnt_epi64(_mm512_and_si512(axs, bxs)));
aax = _mm512_add_epi64(aax, _mm512_popcnt_epi64(axs));
bbx = _mm512_add_epi64(bbx, _mm512_popcnt_epi64(bxs));
```

- `ab` = popcount(a AND b)——**共有 1 的个数**；
- `aa` = popcount(a)——a 的 1 的个数；
- `bb` = popcount(b)。

最后（`src/bitutils.c:BitJaccardDistanceDefault`）：

```c
if (ab == 0)
    return 1;
else
    return 1 - (ab / ((double) (aa + bb - ab)));
```

Jaccard 距离 = `1 - |A∩B| / |A∪B|`，其中 `|A∪B| = aa + bb - ab`。
**`ab == 0` 时直接返回 1**（完全不相交，距离最大）——
这个特判避开了 `0/0`，也让「两个空集合」的距离定义为 1 而不是 NaN。

### 2.4.7 SVE 路径

`src/bitutils.c:BitHammingDistanceSve`：

```c
#elif defined(BIT_SVE_DISPATCH)
#define TARGET_SVE __attribute__((target("+sve")))

TARGET_SVE static uint64
BitHammingDistanceSve(uint32 bytes, unsigned char *ax, unsigned char *bx, uint64 distance)
{
	uint32		width = svcntb();
	svbool_t	pt64 = svptrue_b64();
	svuint64_t	dist = svdup_n_u64(0);

	for (; bytes >= width; bytes -= width)
	{
		svuint64_t	axs = svld1_u64(pt64, (const uint64_t *) ax);
		svuint64_t	bxs = svld1_u64(pt64, (const uint64_t *) bx);

		dist = svadd_u64_x(pt64, dist, svcnt_u64_x(pt64, sveor_u64_x(pt64, axs, bxs)));

		ax += width;
		bx += width;
	}

	distance += svaddv_u64(pt64, dist);

	return BitHammingDistanceDefault(bytes, ax, bx, distance);
}
```

和 AVX-512 版本结构完全一样，但有两个 SVE 特有的点：

1. **`uint32 width = svcntb();`**——**每向量字节数**。
   SVE 的向量长度是**运行期**的（`svcntb()` 读硬件寄存器），
   所以主循环长度 `count = (bytes / width) * width` 不能像 x86 那样写死；
2. **`svbool_t pt64 = svptrue_b64();`**——**谓词寄存器**。
   SVE 的每个操作都要带一个「哪些 lane 有效」的掩码。

SVE 的 popcount 用 `svcnt_u64_x`（SVE2 才有 `svcnt` 指令），
`svaddv_u64` 做**水平归约**（把向量里的 8 个（或更多）lane 加成一个标量）。

**检测方式也不同**（`src/bitutils.c:SupportsSve`）：

```c
static bool
SupportsSve(void)
{
#if defined(USE_GETAUXVAL)
	return (getauxval(AT_HWCAP) & HWCAP_SVE) != 0;
#else
	unsigned long hwcap;

	if (elf_aux_info(AT_HWCAP, &hwcap, sizeof(hwcap)) != 0)
		return false;

	return (hwcap & HWCAP_SVE) != 0;
#endif
}
```

x86 用 `cpuid` 指令，ARM 用 **`getauxval(AT_HWCAP)`** 读 ELF auxiliary vector。
这是 Linux 提供的标准接口——比手工读 `/proc/cpuinfo` 可靠得多。

## 2.5 半精度版：F16C 与 SVE2

### 2.5.1 默认实现：逐元素转换

`src/halfutils.c:HalfvecL2SquaredDistanceDefault`：

```c
static float
HalfvecL2SquaredDistanceDefault(int dim, half * ax, half * bx)
{
	float		distance = 0.0;

	/* Auto-vectorized */
	for (int i = 0; i < dim; i++)
	{
		float		diff = HalfToFloat4(ax[i]) - HalfToFloat4(bx[i]);

		distance += diff * diff;
	}

	return distance;
}
```

和稠密版的**唯一区别**是每个元素要先 `HalfToFloat4` 转换。
这意味着即使开了自动向量化，转换本身也是逐元素的——
这正是需要 F16C 硬件路径的原因。

### 2.5.2 F16C 路径：一次转 8 个

`src/halfutils.c:HalfvecL2SquaredDistanceF16c`：

```c
TARGET_F16C static float
HalfvecL2SquaredDistanceF16c(int dim, half * ax, half * bx)
{
	float		distance;
	int			i;
	float		s[8];
	int			count = (dim / 32) * 32;
	int			count8 = (dim / 8) * 8;
	__m256		dist0 = _mm256_setzero_ps();
	__m256		dist1 = _mm256_setzero_ps();
	__m256		dist2 = _mm256_setzero_ps();
	__m256		dist3 = _mm256_setzero_ps();

	for (i = 0; i < count; i += 32)
	{
		__m128i		axi0 = _mm_loadu_si128((__m128i *) (ax + i));
		__m128i		axi1 = _mm_loadu_si128((__m128i *) (ax + i + 8));
		__m128i		axi2 = _mm_loadu_si128((__m128i *) (ax + i + 16));
		__m128i		axi3 = _mm_loadu_si128((__m128i *) (ax + i + 24));
		__m128i		bxi0 = _mm_loadu_si128((__m128i *) (bx + i));
		__m128i		bxi1 = _mm_loadu_si128((__m128i *) (bx + i + 8));
		__m128i		bxi2 = _mm_loadu_si128((__m128i *) (bx + i + 16));
		__m128i		bxi3 = _mm_loadu_si128((__m128i *) (bx + i + 24));

		__m256		diff0 = _mm256_sub_ps(_mm256_cvtph_ps(axi0), _mm256_cvtph_ps(bxi0));
		__m256		diff1 = _mm256_sub_ps(_mm256_cvtph_ps(axi1), _mm256_cvtph_ps(bxi1));
		__m256		diff2 = _mm256_sub_ps(_mm256_cvtph_ps(axi2), _mm256_cvtph_ps(bxi2));
		__m256		diff3 = _mm256_sub_ps(_mm256_cvtph_ps(axi3), _mm256_cvtph_ps(bxi3));

		dist0 = _mm256_fmadd_ps(diff0, diff0, dist0);
		dist1 = _mm256_fmadd_ps(diff1, diff1, dist1);
		dist2 = _mm256_fmadd_ps(diff2, diff2, dist2);
		dist3 = _mm256_fmadd_ps(diff3, diff3, dist3);
	}
	...
```

**关键指令是 `_mm256_cvtph_ps`**：把 8 个 half（128 位）转成 8 个 float（256 位）。
一条指令完成 8 个转换。

**结构上分两个层次**：

- `count = (dim / 32) * 32`——主循环每次处理 **32 个维度**，
  用 **4 个累加器**（`dist0`–`dist3`）并行；
- `count8 = (dim / 8) * 8`——次级循环每次处理 8 个，用 1 个累加器。

**为什么要 4 个累加器？** 典型的**指令级并行**手法：
`fmadd` 有固定的延迟（大约 4–5 周期），一条 `fmadd` 依赖前一条的结果。
如果只有 1 个累加器，累加链就是串行的，延迟无法被隐藏。
4 个独立的累加器让 CPU 可以同时发射 4 条 `fmadd`，
最后再加起来：

```c
_mm256_storeu_ps(s, _mm256_add_ps(_mm256_add_ps(dist0, dist1), _mm256_add_ps(dist2, dist3)));

distance = s[0] + s[1] + s[2] + s[3] + s[4] + s[5] + s[6] + s[7];
```

**注意累加器是 `__m256`（8 个 float）**——32 个维度的结果分在
4 个向量 × 8 个 lane 里。

**注意 `_mm_loadu_si128`**——`u` 表示 **unaligned**（不对齐）。
half 数组来自 varlena，同样不保证 16 字节对齐。

**注意 `_mm256_fmadd_ps`**——这是 FMA（融合乘加）：
`dist = diff*diff + dist`，一条指令完成乘和加，中间结果不落寄存器。
精度比分开算更好（只舍入一次），也更快。

### 2.5.3 SVE2 路径：处理变长向量

`src/halfutils.c:HalfvecL1DistanceSve2` 的 `HalfvecL1DistanceSve2`：

```c
TARGET_SVE2 static float
HalfvecL1DistanceSve2(int dim, half * ax, half * bx)
{
	int			width = svcnth();
	int			width2 = width * 2;
	int			i;
	int			count = (dim / width2) * width2;
	svfloat32_t dist0 = svdup_n_f32(0.0);
	svfloat32_t dist1 = svdup_n_f32(0.0);
	svfloat32_t dist2 = svdup_n_f32(0.0);
	svfloat32_t dist3 = svdup_n_f32(0.0);
	svfloat32_t zero = svdup_n_f32(0.0);
	svfloat16_t one = svdup_n_f16(1.0);
	svbool_t	pt16 = svptrue_b16();
	svbool_t	pt32 = svptrue_b32();

	for (i = 0; i < count; i += width2)
	{
		svfloat16_t axi0 = svld1_f16(pt16, (float16_t *) (ax + i));
		svfloat16_t axi1 = svld1_f16(pt16, (float16_t *) (ax + i + width));
		svfloat16_t bxi0 = svld1_f16(pt16, (float16_t *) (bx + i));
		svfloat16_t bxi1 = svld1_f16(pt16, (float16_t *) (bx + i + width));

		svfloat32_t diff0 = svmlslb_f32(svmlalb_f32(zero, axi0, one), bxi0, one);
		svfloat32_t diff1 = svmlslt_f32(svmlalt_f32(zero, axi0, one), bxi0, one);
		svfloat32_t diff2 = svmlslb_f32(svmlalb_f32(zero, axi1, one), bxi1, one);
		svfloat32_t diff3 = svmlslt_f32(svmlalt_f32(zero, axi1, one), bxi1, one);

		dist0 = svadd_f32_x(pt32, dist0, svabs_f32_x(pt32, diff0));
		...
	}

	for (; i < dim; i += width)
	{
		svbool_t	pg = svwhilelt_b16_s32(i, dim);
		svfloat16_t axi0 = svld1_f16(pg, (float16_t *) (ax + i));
		svfloat16_t bxi0 = svld1_f16(pg, (float16_t *) (bx + i));

		svfloat32_t diff0 = svmlslb_f32(svmlalb_f32(zero, axi0, one), bxi0, one);
		svfloat32_t diff1 = svmlslt_f32(svmlalt_f32(zero, axi0, one), bxi0, one);

		dist0 = svadd_f32_x(pt32, dist0, svabs_f32_x(pt32, diff0));
		dist1 = svadd_f32_x(pt32, dist1, svabs_f32_x(pt32, diff1));
	}

	return SVE_SUM(dist0, dist1, dist2, dist3, pt32);
}
```

SVE2 特有的三件事：

1. **`svmlalb_f32` / `svmlalt_f32`**——**half 精度的乘加指令**。
   SVE2 新增了直接对 `float16` 做乘加的指令。
   `svmlalb_f32(acc, a, b)` 是「用 a 的低半部分乘 b，加到 acc」，
   `svmlalt_f32` 是高半部分。两条指令合起来处理一整个向量。
   L1 距离用它们算 `a - b`：

   ```c
   svfloat32_t diff0 = svmlslb_f32(svmlalb_f32(zero, axi0, one), bxi0, one);
   ```

   读作「`0 + axi0×1`，然后减去 `bxi0×1`」，即 `a - b`。
   用乘法代替减法是因为 SVE2 **没有 half 精度的减法指令**——
   但有 half 精度的乘加，`a×1 - b×1` 等价。

2. **`svwhilelt_b16_s32(i, dim)`**——生成尾部谓词。
   循环末尾的 `i` 不再对齐到向量宽度，
   这个谓词告诉硬件「只处理 `dim - i` 个元素」。

3. **`width = svcnth()`**——**每向量的 half 元素数**。
   `svcntb()` 是字节数，`svcnth()` 是 half（2 字节）数。
   因为这里的 `count` 按 half 元素算。

### 2.5.4 检测：`SupportsCpuFeature`

`src/halfutils.c:HalfvecInit`：

```c
#ifdef HALFVEC_DISPATCH
	if (SupportsCpuFeature(CPU_FEATURE_AVX | CPU_FEATURE_F16C | CPU_FEATURE_FMA))
	{
		HalfvecL2SquaredDistance = HalfvecL2SquaredDistanceF16c;
		HalfvecInnerProduct = HalfvecInnerProductF16c;
		HalfvecCosineSimilarity = HalfvecCosineSimilarityF16c;
		/* Does not require FMA, but keep logic simple */
		HalfvecL1Distance = HalfvecL1DistanceF16c;
	}
#elif defined(HALFVEC_SVE_DISPATCH)
	if (SupportsSve2())
	{
		...
	}
#endif
```

**F16C 路径需要三个特性同时具备**：AVX、F16C、FMA。
（虽然 L1 距离用不到 FMA，但注释说了 "keep logic simple"——
四个函数统一走同一条路径，不做精细区分。）

**F16C 路径的 CPUID 检查比 AVX-512 那条简单**：
F16C 不需要检查 OS 的 XCR0 状态吗？需要——
但 F16C 用的 YMM 状态，Linux 从很早就默认启用了，
而且 `SupportsCpuFeature`（PG 自带的辅助函数）已经处理了这部分。

## 2.6 稀疏版：双指针归并

### 2.6.1 最朴素的做法

两个稀疏向量的 L2 平方距离，数学定义和稠密版一样：

```
Σ (aᵢ - bᵢ)²  （对所有维度 i）
```

稠密版直接扫全部维度。稀疏版如果也这么做，就要遍历 10 亿个维度——
即使实际只有 100 个非零项。

**关键洞察**：非零项才可能产生差异。
对于维度 i，如果 `aᵢ = 0` 且 `bᵢ = 0`，那么 `(aᵢ - bᵢ)² = 0`。
所以只需要遍历**至少一方非零**的维度。

### 2.6.2 `SparsevecL2SquaredDistance` 的双指针

`src/sparseutils.c:SparsevecL2SquaredDistance`：

```c
float
SparsevecL2SquaredDistance(SparseVector * a, SparseVector * b)
{
	float	   *ax = SPARSEVEC_VALUES(a);
	float	   *bx = SPARSEVEC_VALUES(b);
	float		distance = 0.0;
	int			bpos = 0;

	for (int i = 0; i < a->nnz; i++)
	{
		int32		ai = a->indices[i];
		int32		bi = -1;

		for (int j = bpos; j < b->nnz; j++)
		{
			bi = b->indices[j];

			if (ai == bi)
			{
				float		diff = ax[i] - bx[j];

				distance += diff * diff;
			}
			else if (ai > bi)
				distance += bx[j] * bx[j];

			/* Update start for next iteration */
			if (ai >= bi)
				bpos = j + 1;

			/* Found or passed it */
			if (bi >= ai)
				break;
		}

		if (ai != bi)
			distance += ax[i] * ax[i];
	}

	for (int j = bpos; j < b->nnz; j++)
		distance += bx[j] * bx[j];

	return distance;
}
```

**核心是 `bpos` 这个游标。** 外层循环走 `a` 的非零项，
内层循环走 `b` 的非零项，但内层**不从 0 开始**，而是从 `bpos` 开始。

**内层的四种情况**：

| 条件 | 含义 | 累加 | `bpos` 推进 |
| --- | --- | --- | --- |
| `ai == bi` | 两边都有，**都非零** | `(ax[i] - bx[j])²` | `bpos = j+1`（因为 `ai >= bi`） |
| `ai > bi` | b 的这一项在 a 里**不存在**（a 的这一维是 0） | `bx[j]²` | `bpos = j+1` |
| `ai < bi` | a 的这一项在 b 里**不存在**（b 的这一维是 0） | 什么都不加（内层 break） | 不推进 |
| 内层走完 | a 的这一项在 b 里**不存在** | `ax[i]²`（外层 `if`） | — |

**外层循环末尾的 `if (ai != bi)`** 处理最后一种情况：
`bi` 停在 `b->indices[bpos-1]`（最后比较过的那个），
如果它不等于 `ai`，说明 `a` 的这一维在 `b` 里没有对应项，
贡献就是 `ax[i]²`。

**内层的 `break` 条件 `if (bi >= ai) break;`**：
一旦 `b` 的当前索引已经**大于等于** `a` 的当前索引，
就不必继续往右走了——`b` 后面的索引只会更大，
不可能再等于 `ai`。**这是归并的关键**。

**最后的收尾**：

```c
for (int j = bpos; j < b->nnz; j++)
    distance += bx[j] * bx[j];
```

`b` 里剩下的项（`bpos` 之后）在 `a` 里全都不存在，
各自贡献 `bx[j]²`。

### 2.6.3 复杂度

外层跑 `nnz_a` 次，**内层的 `j` 游标只增不减**（`bpos` 单调递增），
所以内层总共跑 `nnz_b` 次。

**总复杂度 O(nnz_a + nnz_b)**，不是 O(nnz_a × nnz_b)。

这就是 1.6.3 那条「严格升序」不变量的价值——
**没有它，这个归并就不成立**。

### 2.6.4 内积：更简单

`src/sparseutils.c:SparsevecInnerProduct`：

```c
float
SparsevecInnerProduct(SparseVector * a, SparseVector * b)
{
	float	   *ax = SPARSEVEC_VALUES(a);
	float	   *bx = SPARSEVEC_VALUES(b);
	float		distance = 0.0;
	int			bpos = 0;

	for (int i = 0; i < a->nnz; i++)
	{
		int32		ai = a->indices[i];

		for (int j = bpos; j < b->nnz; j++)
		{
			int32		bi = b->indices[j];

			/* Only update when the same index */
			if (ai == bi)
				distance += ax[i] * bx[j];

			/* Update start for next iteration */
			if (ai >= bi)
				bpos = j + 1;

			/* Found or passed it */
			if (bi >= ai)
				break;
		}
	}

	return distance;
}
```

**比 L2 简单得多**：只有 `ai == bi` 时才有贡献。
「只有一边有」的维度，内积贡献是 `0 × x = 0`。

所以内积**没有** `else if (ai > bi)` 分支，也没有收尾循环。

### 2.6.5 L1 距离：结构和 L2 一样

`src/sparseutils.c:SparsevecL1Distance` 的 `SparsevecL1Distance` 与 L2 的结构完全对应，
只是把 `diff * diff` 换成 `fabsf(diff)`，把 `bx[j] * bx[j]` 换成 `fabsf(bx[j])`。

**但有个数值差异值得注意**：L1 距离里「只有一边有」的维度贡献的是
`|0 - x| = |x|`，而 L2 里贡献 `x²`。

### 2.6.6 余弦相似度：稀疏版反而更「准」

`src/sparseutils.c:SparsevecCosineSimilarity`：

```c
double
SparsevecCosineSimilarity(SparseVector * a, SparseVector * b)
{
	float	   *ax = SPARSEVEC_VALUES(a);
	float	   *bx = SPARSEVEC_VALUES(b);
	float		norma = 0.0;
	float		normb = 0.0;
	float		similarity;

	similarity = SparsevecInnerProduct(a, b);

	/* Auto-vectorized */
	for (int i = 0; i < a->nnz; i++)
		norma += ax[i] * ax[i];

	/* Auto-vectorized */
	for (int i = 0; i < b->nnz; i++)
		normb += bx[i] * bx[i];

	/* Use sqrt(a * b) over sqrt(a) * sqrt(b) */
	return (double) similarity / sqrt((double) norma * (double) normb);
}
```

范数只累加**非零项**——这是对的，因为零项的平方是 0。
**稀疏版的范数计算比稠密版精确**：稠密版要累加 16000 项（其中大量是 0），
稀疏版只累加 `nnz` 项。

内积直接复用 `SparsevecInnerProduct`——**不重复实现归并**。

## 2.7 三层分派的总图

```text
                    ┌─────────────────────────────────────┐
   调用方            │  l2_distance / inner_product / ...  │   ← SQL 层函数
   （index AM）      └──────────────┬──────────────────────┘
                                   │
              ┌────────────────────┼────────────────────┐
              │                    │                    │
       ┌──────▼──────┐      ┌──────▼──────┐      ┌──────▼──────┐
       │  vecutils.c │      │ halfutils.c │      │  bitutils.c │
       │  稠密 float4 │      │  半精度      │      │  位向量     │
       └──────┬──────┘      └──────┬──────┘      └──────┬──────┘
              │                    │                    │
     target_clones          函数指针（运行期）      函数指针（运行期）
     （编译期多版本）        F16C / SVE2            AVX-512 / SVE
              │                    │                    │
       ┌──────▼────────────────────▼────────────────────▼──────┐
       │              sparseutils.c：双指针归并                 │
       │                  （纯 C，无 SIMD 分派）                │
       └────────────────────────────────────────────────────────┘
```

**注意稀疏版不在分派体系里**——它没有 SIMD 版本，
因为归并算法本身就是瓶颈，省下 SIMD 的收益不大，
而维护 SIMD 版本的复杂度不小。

## 2.8 四种度量在索引里的选择

这张表是本文的落点，也是 L3 / L4 的引子。
「可用」一列的依据是 `sql/vector.sql` 里的 **operator class 定义**——
不是「距离函数存不存在」：

| 度量 | SQL 操作符 | 满足三角不等式 | HNSW | IVFFlat | 说明 |
| --- | --- | --- | --- | --- | --- |
| L2 距离 | `<->` | ✅ | ✅ | ✅ | 默认选择 |
| L2 平方距离 | 无 | ✅ | ✅ | ✅ | 内部用，省 `sqrt` |
| 负内积 | `<#>` | ❌ | ✅ | ✅ | 需要归一化 |
| 余弦距离 | `<=>` | ❌ | ✅ | ✅ | 需要归一化 |
| 球面距离 | 无 | ✅ | ❌ | ✅ | 只给 k-means 用 |
| L1 距离 | `<+>` | ✅ | ✅ | ❌ | 有 `vector_l1_ops` 等 opclass |
| Hamming | `<~>` | ✅ | ✅ | ✅ | 只对 `bit` |
| Jaccard | `<%>` | ✅ | ✅ | ❌ | 只对 `bit` |

**「L2 距离」与「L2 平方距离」两行都可用，但它们的 opclass 只有一个**：
`vector_l2_ops` 的 FUNCTION 1 是 `vector_l2_squared_distance`——
对外的 `<->` 算子返回的是 `l2_distance`（带 `sqrt`），
而索引内部用平方距离（排序结果相同，省掉 `sqrt`）。

**「余弦距离」这一行的两个 ✅ 有前提**：
HNSW 的 `vector_cosine_ops` 有 FUNCTION 2（`vector_norm`），
所以会归一化；IVFFlat 的版本也有。
**没有 FUNCTION 2 的 opclass 不做归一化**——
比如 `vector_ip_ops` 的 HNSW 版本就没有，它假定向量已经是单位向量。

**「HNSW 可用」的真正含义**：HNSW 的图结构依赖距离的**相似性**——
不需要三角不等式，但需要距离能比较大小。
余弦距离虽然不是真度量，但能用（代价是召回率略低）。

**「IVFFlat 可用」的真正含义**：IVFFlat 用 k-means 聚类，
**必须是真度量**——所以 IVFFlat 的余弦版本要先归一化向量，
然后用**内积**（在单位向量上，内积 = 余弦相似度）。

这解释了为什么 `vector_ip_ops` 与 `vector_cosine_ops` 的
FUNCTION 1 都是 `vector_negative_inner_product`——
两者在归一化之后是同一个距离。

**L1 距离为什么只有 HNSW？**
`sql/vector.sql` 里 `vector_l1_ops` / `halfvec_l1_ops` /
`sparsevec_l1_ops` 三份**都只 `USING hnsw`**。

原因是 IVFFlat 的 k-means 要算「向量到中心点」的距离，
而 L1 距离在**未归一化**的空间里没有可用的中心点更新方式
（`IvfflatTypeInfo` 的 `updateCenter` / `sumCenter` 那两个回调
在 L2 会讲）。HNSW 不需要中心点，所以 L1 能用。

L5 会把 SQL 表面完整摊开。

## 2.9 边界与小结

本文只讲**距离算子的实现与分派**。它没讲：

- HNSW 怎么用这些距离函数建图和查询 → L3「HNSW 分层图」
- IVFFlat 的 k-means 怎么用距离 → L4「IVFFlat 倒排」
- SQL 表面与运维 → L5「SQL 表面与运维」

七条带走的：

1. **L2 平方距离是「为了排序」准备的**：与 L2 距离排序完全相同，
   但省掉每次比较后的 `sqrt`；HNSW 内部用的是它。
2. **余弦距离夹在 `[0, 2]`**：浮点误差会让 `cos` 越界，
   而越界会破坏三角不等式假设；球面距离（`acos/π`）才是满足三角不等式的版本，
   但它假设输入是单位向量。
3. **两套 SIMD 分派**：x86 用 `target_clones`（编译期，编译器生成多版本 +
   入口跳转），ARM SVE 用函数指针（运行期，因为向量长度运行期才知道）。
4. **AVX-512 的 popcount 必须手工查 CPUID**：它不只依赖 CPU，还依赖
   OS 是否启用了 ZMM 状态（`OSXSAVE` + `_xgetbv(0) & 0xe6`）——
   这件事编译器不替你做。
5. **SIMD 主循环的尾巴交给默认实现**：AVX-512 / SVE 版本算完整块后
   把剩余字节数和已累加值传给 `Default` 版本，两条路径共用一套尾部逻辑。
6. **稠密版用 `float` 累加、`sqrt(a·b)` 一次开方**：都是刻意的性能取舍。
7. **稀疏版靠「严格升序」不变量把归并做到 O(nnz_a + nnz_b)**：
   `bpos` 游标单调递增，内层 `break` 条件 `bi >= ai` 是关键；
   内积版本更简单（只有 `ai == bi` 有贡献）。

## 引用

本文涉及的函数、宏与指令，均取自 pgvector 源码
（`/Users/growduduan/cwork/pgvector`，`git describe` = `v0.8.7-147-g11d2b80`，
HEAD = `11d2b80`，核对时间：2026-12-04）：

| 事实 | 出处 |
| --- | --- |
| 稠密版四个距离函数、`sqrt(a·b)` 的写法、`float` 累加 | `src/vecutils.c:VectorL2SquaredDistance` |
| `VECTOR_TARGET_CLONES` 的三档定义 | `src/vecutils.c:VECTOR_TARGET_CLONES` |
| `USE_TARGET_CLONES` 需要 glibc、`USE_ARCH_TARGETS` 需要 GCC 12+/Clang 18+ | `src/halfvec.h:USE_TARGET_CLONES` |
| `l2_distance` 对平方距离做 `sqrt` | `src/vector.c:l2_distance` |
| `cosine_distance` 夹到 `[-1,1]` 与 MSVC 的 NaN 特判 | `src/vector.c:cosine_distance` |
| `vector_spherical_distance` 的三角不等式理由与单位向量假设 | `src/vector.c:vector_spherical_distance` |
| `vector_norm` 用 `double` 累加 | `src/vector.c:vector_norm` |
| bitutils 的函数指针声明、默认实现、CPU 检测绑定 | `src/bitutils.c:BitHammingDistance`、`src/bitutils.c:BitHammingDistanceDefault`、`src/bitutils.c:BitvecInit` |
| AVX-512 路径把尾巴交给 `Default` 并传入已累加值 | `src/bitutils.c:BitHammingDistanceAvx512Popcount` |
| `memcpy` 对齐而非指针强转 | `BitHammingDistanceDefault` |
| `popcount64` 的四档宏与 MSVC 无 fallback | `src/bitutils.c:popcount64` |
| `SupportsAvx512Popcount` 的 OSXSAVE / XCR0 / AVX512F / VPOPCNTDQ 四步检查 | `src/bitutils.c:SupportsAvx512Popcount` |
| Jaccard 的 `ab == 0` 特判与 `aa + bb - ab` | `src/bitutils.c:BitJaccardDistanceDefault` |
| SVE 路径的 `svcntb()`、`svptrue_b64`、`svaddv_u64` | `src/bitutils.c:BitHammingDistanceSve` |
| SVE 检测用 `getauxval(AT_HWCAP)` / `elf_aux_info` | `src/bitutils.c:SupportsSve` |
| halfutils 的默认实现逐元素 `HalfToFloat4` | `src/halfutils.c:HalfvecL2SquaredDistanceDefault` |
| F16C 路径的 32 元素主循环、4 个累加器、`_mm256_cvtph_ps` | `src/halfutils.c:HalfvecL2SquaredDistanceF16c` |
| SVE2 路径的 `svmlalb_f32` / `svmlalt_f32` / `svwhilelt_b16_s32` / `svcnth()` | `src/halfutils.c:HalfvecL1DistanceSve2` |
| `HalfvecInit` 的绑定逻辑与 FMA 简化说明 | `src/halfutils.c:HalfvecInit` |
| 稀疏 L2 的 `bpos` 双指针归并与 `bi >= ai` 的 break | `src/sparseutils.c:SparsevecL2SquaredDistance` |
| 稀疏内积只有 `ai == bi` 有贡献 | `src/sparseutils.c:SparsevecInnerProduct` |
| 稀疏余弦复用内积、范数只累加非零项 | `src/sparseutils.c:SparsevecCosineSimilarity` |
| 稀疏 L1 与 L2 的结构对应 | `src/sparseutils.c:SparsevecL1Distance` |
| 四个模块在 `_PG_init` 里初始化 | `src/vector.c:_PG_init` |
