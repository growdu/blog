---
description: "pgvector 的四种向量类型各自躺在什么字节上？本文拆开 vector / halfvec / bit / sparsevec 的内存布局：varlena 头怎么算、offsetof 与 add_size 的尺寸公式、half 的三条编译期路径、bit 复用 VarBit 的大端位序。"
---
# 四种向量类型的内存布局：vector、halfvec、bit 与 sparsevec

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 深挖文。逐字节拆开 pgvector 四种向量类型的内存布局：varlena 头部的构成与 `offsetof` 的用法、`vector` 的 float4 定长数组、`halfvec` 的 16 位元素与三种编译期表示（`_Float16` / `uint16` / F16C 硬件转换）、`bit` 直接复用 PostgreSQL 原生 `VarBit`、`sparsevec` 的「索引段 + 值段」两段式与 `SPARSEVEC_VALUES` 指针算术；再讲四种类型各自的维度上限、类型修饰符（typmod）、输入输出与二进制编解码路径，以及稀疏向量「排序、去重、丢弃零值」三条入参不变量。所有行号锚定 pgvector `v0.8.7-147-g11d2b80`（commit `11d2b80`）。 | 2026-12-04 |

> 本文是「pgvector 源码内核」合集 L1 系列的第一篇。同系列下一篇：
> [距离算子与 SIMD 分派：L2、内积、余弦与 L1 是怎么算出来的](./../distance-operators-and-simd/index.md)
>
> 本文所有行号基于 `/Users/growduduan/cwork/pgvector`，
> `git describe` = `v0.8.7-147-g11d2b80`，HEAD = `11d2b80`
> （"Switched to IvfflatCheckNorm"）。
> `vector.control` 里的 `default_version` 是 `0.8.7`，0.9.0 处于 unreleased 状态。
>
> **本文不讨论**：距离函数怎么算（下一篇）、HNSW 与 IVFFlat 两种索引怎么建
> （L2–L4）、SQL 表面与运维（L5）。
> 这里只回答一件事：**pgvector 往数据库里存向量时，内存里到底躺着什么字节。**

## 1.1 为什么这件事值得先讲

选 pgvector 的人，多半是从 `CREATE EXTENSION vector;` 开始，然后直接写
`CREATE INDEX ON items USING hnsw (embedding vector_l2_ops);`。

这条命令能跑通，说明不了任何事。要判断三件事，你必须先知道内存里躺着什么：

1. **一条记录占多大**——16000 维的 `float4` 向量是 64 KB，这个数直接决定
   TOAST 的行为、`INSERT` 的批次大小、以及一个 100 万行的表要不要拆表；
2. **索引里存的是什么**——`vector` 与 `halfvec` 的距离算子走的是**两套**
   SIMD 实现（前者是 float4 的 FMA，后者是 F16C 的 half 转换），
   索引里存的也是各自的原始类型，不是统一转成一种；
3. **稀疏向量为什么能存在**——一个 10 亿维、只有 100 个非零项的向量，
   怎么塞进 PostgreSQL 的 varlena 里。

这一篇把四种类型的布局逐字节拆开。读完之后，你应该能回答：

1. `Vector` 这个结构体在 64 位机器上占多少字节？为什么 `dim` 是 `int16`
   而不是 `int32`？
2. `halfvec` 的元素在磁盘上是 16 位，为什么 pgvector 要准备三套
   `_Float16` / `uint16` / 硬件指令的编译期分派？
3. `sparsevec` 的值为什么不跟在索引后面，而是放在索引段的**后面**？
   `SPARSEVEC_VALUES` 这个宏为什么不能写成普通的结构体成员？
4. `bit` 类型为什么完全没有自己的结构体，而是直接用 PostgreSQL 的 `VarBit`？
5. `vector(3)` 和 `vector` 在类型系统里是两种不同的类型吗？

## 1.2 四种类型，一张表先看清轮廓

| 类型 | 结构体 | 元素 | 单元素字节 | 维度上限 | 内部构造上限 |
| --- | --- | --- | --- | --- | --- |
| `vector` | `Vector` | `float`（float4） | 4 | 16000 | `VECTOR_MAX_DIM` = 16000 |
| `halfvec` | `HalfVector` | `half`（float16） | 2 | 16000 | `HALFVEC_MAX_DIM` = 16000 |
| `bit` | 无（复用 `VarBit`） | 1 bit | 0.125 | 无显式上限 | `VARBITTOTALLEN` 决定 |
| `sparsevec` | `SparseVector` | `int32` 索引 + `float` 值 | 8（每非零项） | 10 亿 | `SPARSEVEC_MAX_NNZ` = 16000 |

注意最后两行的「内部构造上限」这一列：

- `vector` / `halfvec` 的维度上限同时是**类型系统上限**和**内存构造上限**，
  两者是同一个数 16000；
- `sparsevec` 的维度上限是 **10 亿**（`SPARSEVEC_MAX_DIM`），但它一次最多只能
  装 **16000 个非零项**（`SPARSEVEC_MAX_NNZ`）。这两个数差了六个数量级，
  这正是稀疏向量的意义所在。

## 1.3 `vector`：varlena + 定长 float4 数组

### 1.3.1 结构体与它的 8 字节头

`src/vector.h:Vector`：

```c
typedef struct Vector
{
	int32		vl_len_;		/* varlena header (do not touch directly!) */
	int16		dim;			/* number of dimensions */
	int16		unused;			/* reserved for future use, always zero */
	float		x[FLEXIBLE_ARRAY_MEMBER];
}			Vector;
```

四个字段，8 字节头 + 4×dim 字节数据。

- `vl_len_` 是 PostgreSQL 的 varlena 头。**它必须放在最前面**，因为整个
  扩展的值都靠它被当作变长类型处理（TOAST、detoast、`pg_column_size`）。
  注释里那句 "do not touch directly!" 不是客套——varlena 还有压缩和
  短头（1 字节 / 4 字节）两种形态，直接改这个字段会读到错误的指针。
- `dim` 是 `int16`，因为维度上限 16000 用 16 位有符号整数装得下
  （32767 上限）。这一省直接省在**每一条记录**上。
- `unused` 是 `int16` 的保留位，永远是 0。它存在的意义在
  `src/vector.c:vector_recv`：二进制接收端会检查它：

  ```c
  if (unused != 0)
      ereport(ERROR,
              (errcode(ERRCODE_DATA_EXCEPTION),
               errmsg("expected unused to be 0, not %d", unused)));
  ```

  这是一个**向前兼容的钩子**：将来格式要变，可以启用这一位来区分新旧布局，
  而不必猜。但注意它是**单向的**——接收端只接受 `unused == 0`，
  所以 pgvector 自己写的格式永远不能变。

### 1.3.2 大小的计算：`offsetof` 而不是 `sizeof`

`src/vector.h:VECTOR_SIZE`：

```c
#define VECTOR_SIZE(_dim)		add_size(offsetof(Vector, x), mul_size(sizeof(float), _dim))
```

两个细节值得说：

**第一，用 `offsetof(Vector, x)` 而不是 `sizeof(Vector)`。**

`Vector` 里有一个 `FLEXIBLE_ARRAY_MEMBER`（C99 的零长数组扩展），
`sizeof(Vector)` 在 GCC/Clang 上等于 8（头部长度），但这是**实现细节**，
不是标准保证。`offsetof` 明确地问「`x` 这个 flexible array 从结构体
起始位置偏移了多少字节」——这才是稳定答案。

**第二，`add_size` 和 `mul_size` 是 PostgreSQL 的溢出安全算术。**
`add_size` / `mul_size` 在 `size_t` 溢出时直接 `ereport(ERROR)`，
而不是像 `+` 和 `*` 那样静默回绕。

这不是小题大做：`mul_size(sizeof(float), dim)` 里 `dim` 来自用户输入，
`vector_recv` 的 `dim` 也是从网络缓冲区里读出来的（`src/vector.c:vector_recv`）。
用普通乘法，一个恶意构造的 `dim` 就能让分配大小回绕成一个小数字，
后面再往里写 64 KB——典型的整数溢出漏洞。

### 1.3.3 一个具体的数：16000 维有多大

```
头 8 字节 + 16000 × 4 字节 = 8 + 64000 = 64008 字节 ≈ 62.5 KB
```

PostgreSQL 的 TOAST 阈值是约 2 KB，所以**满维度的向量一定会被 TOAST 出去**
（压不压得动另说——float4 的高熵数据通常压不动，会走外部 TOAST 表）。
这有个直接后果：满维度向量的 `INSERT` 会明显慢于小向量，
因为每次都要写 TOAST 表并做一次索引更新。

### 1.3.4 维度上限的三道闸门

`vector` 的维度检查散在三处，各管一段：

| 检查 | 位置 | 报什么错 |
| --- | --- | --- |
| `CheckDim(dim)` | `src/vector.c:CheckDim` | 少于 1 维 / 超过 16000 维 |
| `CheckExpectedDim(typmod, dim)` | `src/vector.c:CheckExpectedDim` | 与列的类型修饰符不符 |
| `CheckElement(value)` | `src/vector.c:CheckElement` | NaN / Inf |

`CheckDim` 的两段报的是**不同的 SQLSTATE**：

```c
if (dim < 1)
    ereport(ERROR,
            (errcode(ERRCODE_DATA_EXCEPTION),
             errmsg("vector must have at least 1 dimension")));

if (dim > VECTOR_MAX_DIM)
    ereport(ERROR,
            (errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
             errmsg("vector cannot have more than %d dimensions", VECTOR_MAX_DIM)));
```

少于 1 维是 `DATA_EXCEPTION`（数据本身不对），超过 16000 维是
`PROGRAM_LIMIT_EXCEEDED`（程序超出了资源限制）。这个区分对客户端有意义：
前者应该改数据，后者应该改查询。

### 1.3.5 `CheckElement`：为什么 NaN 和 Inf 都被拒

```c
static inline void
CheckElement(float value)
{
	if (isnan(value))
		ereport(ERROR,
				(errcode(ERRCODE_DATA_EXCEPTION),
				 errmsg("NaN not allowed in vector")));

	if (isinf(value))
		ereport(ERROR,
				(errcode(ERRCODE_DATA_EXCEPTION),
				 errmsg("infinite value not allowed in vector")));
}
```

这条限制的实际后果是：**`vector` 里不可能出现 NaN**，因此任何距离函数
返回的 NaN 只能来自算法本身（比如 0 向量的余弦相似度：0/0）。

这不是洁癖。HNSW 插入时会用距离比较候选节点的大小
（L3 会讲），NaN 的比较语义是「与任何值比较都返回 false」，
一个 NaN 混进图里会让某些邻居永远选不出来——图结构静默损坏。
在**写入**阶段就拒绝，是最省事的防线。

注意 `CheckElement` 只在**入参路径**被调用
（`vector_in`、`vector_recv`、`array_to_vector`），
不是每次距离计算都查——那会拖慢热路径。

### 1.3.6 类型修饰符：`vector(3)` 是一种新类型吗

不是。`vector(3)` 和 `vector` 是**同一个类型**（`vector`），
区别在**类型修饰符（typmod）**——一个附加在值上的 int32。

`src/vector.c:vector_typmod_in` 的 `vector_typmod_in` 把 typmod 数组解析成一个整数：

```c
tl = ArrayGetIntegerTypmods(ta, &n);

if (n != 1)
    ereport(ERROR, ... errmsg("invalid type modifier"));

if (*tl < 1)
    ereport(ERROR, ... errmsg("dimensions for type vector must be at least 1"));

if (*tl > VECTOR_MAX_DIM)
    ereport(ERROR, ... errmsg("dimensions for type vector cannot exceed %d", VECTOR_MAX_DIM));
```

校验 typmod 的路径有三条，作用相同：

1. `vector_in`（文本输入）末尾调 `CheckExpectedDim(typmod, dim)`；
2. `vector_recv`（二进制输入）同样调；
3. `vector(PG_FUNCTION_ARGS)`（`src/vector.c:vector`）——这是一个
   **cast 函数**，存在的唯一目的就是在 cast 时校验 typmod：

   ```c
   Datum
   vector(PG_FUNCTION_ARGS)
   {
       Vector	   *vec = PG_GETARG_VECTOR_P(0);
       int32		typmod = PG_GETARG_INT32(1);

       CheckExpectedDim(typmod, vec->dim);

       PG_RETURN_POINTER(vec);
   }
   ```

所以 `SELECT '[1,2,3]'::vector(3)::vector(5);` 会报错，
而 `SELECT '[1,2,3]'::vector(5);` 直接在输入阶段就报错。
**检查发生在最靠近输入的地方**，这是 pgvector 全篇的一贯风格。

### 1.3.7 文本表示与二进制表示

`vector` 的文本格式是 `[1,2,3]`。`src/vector.c:vector_in` 的 `vector_in`
逐字符解析。

有一个细节是**为了正确性专门写的**（`src/vector.c:vector_in`）：

```c
/* Use strtof like float4in to avoid a double-rounding problem */
/* Postgres sets LC_NUMERIC to C on startup */
val = strtof(pt, &stringEnd);
```

如果先用 `strtod` 解析成 double 再转 float，会发生**双重舍入**：
第一次舍入到 double 精度，第二次舍入到 float 精度。
有些十进制数在 double 里恰好落在两个 float 的中点上，
第一次舍入的偏差会让第二次舍入走到错误的一侧。

`strtof` 直接解析到 float 精度，只舍入一次。
PostgreSQL 的 `float4in` 用同样的做法，`vector` 跟着它对齐。

`vector_out`（`src/vector.c:vector_out`）反向输出，用的是
PostgreSQL 的 `float_to_shortest_decimal_bufn`——输出能**往返**的最短十进制表示。
这段代码还专门算了缓冲区大小：

```c
/*
 * Need:
 *
 * dim * (FLOAT_SHORTEST_DECIMAL_LEN - 1) bytes for
 * float_to_shortest_decimal_bufn
 *
 * max(dim - 1, 0) bytes for separator
 *
 * 3 bytes for [, ], and \0
 */
buf = (char *) palloc(add_size(mul_size(FLOAT_SHORTEST_DECIMAL_LEN, dim), 3));
```

实际分配用了 `FLOAT_SHORTEST_DECIMAL_LEN * dim + 3`，
比注释里算的最小值略大一点——这是安全的（每个元素按最坏情况留够），
而注释保留了推导过程。

二进制表示（`vector_send` / `vector_recv`）更简单：
`int16 dim` + `int16 unused` + dim 个 float4。
注意 `unused` 也进了 wire format 并被校验——这就是 1.3.1 里那个保留位的用途。

## 1.4 `halfvec`：把元素宽度砍一半

### 1.4.1 结构体：与 `vector` 一模一样，只换了元素类型

`src/halfvec.h:HalfVector`：

```c
typedef struct HalfVector
{
	int32		vl_len_;		/* varlena header (do not touch directly!) */
	int16		dim;			/* number of dimensions */
	int16		unused;			/* reserved for future use, always zero */
	half		x[FLEXIBLE_ARRAY_MEMBER];
}			HalfVector;
```

和 `Vector` **逐字段相同**，只有 `x[]` 的元素类型从 `float` 换成了 `half`。
这不是巧合——两种类型要能被同一个索引访问方法处理，
底层布局必须尽量对齐（`vector` 的头部 8 字节 + `halfvec` 的头部 8 字节，
只是 `dim` 之后的数据区宽度不同）。

16000 维的 `halfvec` 是 `8 + 16000×2 = 32008` 字节 ≈ 31.3 KB，
正好是 `vector` 的一半。

### 1.4.2 `half` 到底是什么：一个宏，三个实现

`src/halfvec.h:half`：

```c
#ifdef FLT16_SUPPORT
#define half _Float16
#define HALF_MAX FLT16_MAX
#else
#define half uint16
#define HALF_MAX 65504
#endif
```

`half` 不是一种类型，是**根据编译环境选出来的一个 typedef**。三种实现路径：

| 路径 | 触发条件 | `half` 是什么 | 转换代价 |
| --- | --- | --- | --- |
| **F16C 硬件指令** | 编译器支持 `__F16C__` | `_Float16`（编译器原生） | 一条指令 `_cvtsh_ss` |
| **编译器原生 `_Float16`** | 支持 `__FLT16_MAX__` 且非 x86 分派 | `_Float16` | 编译器生成转换 |
| **纯软件位运算** | 其它所有情况 | `uint16` | 手工搬位 |

选择逻辑在 `src/halfvec.h:F16C_SUPPORT`：

```c
/* F16C has better performance than _Float16 (on x86-64) */
#if defined(__F16C__)
#define F16C_SUPPORT
#elif defined(__FLT16_MAX__) && !defined(HALFVEC_DISPATCH) && !defined(__FreeBSD__) && (!defined(__i386__) || defined(__SSE2__))
#define FLT16_SUPPORT
#endif
```

第一行注释说明了为什么 F16C 排在 `_Float16` 前面：
**在 x86-64 上，F16C 硬件转换比编译器生成的 `_Float16` 转换更快**。

第二种路径有个额外条件 `!defined(HALFVEC_DISPATCH)`——
当启用了 x86 运行时分派时（即 `HALFVEC_DISPATCH` 被定义），
`half` 退回 `uint16`，因为分派路径要用**同一套类型**写默认实现和
硬件实现两份代码，类型必须一致。

### 1.4.3 纯软件位运算：手写 IEEE 754 半精度转换

`src/halfutils.h:HalfToFloat4` 的 `HalfToFloat4` 是最值得读的一段。
在既没有 F16C 也没有 `_Float16` 的编译器上（比如老 MSVC），
它手工把 16 位半精度扩展成 32 位单精度：

```c
swaphalf.h = num;
bin = swaphalf.i;
exponent = (bin & 0x7C00) >> 10;
mantissa = bin & 0x03FF;

/* Sign */
result = (bin & 0x8000) << 16;

if (unlikely(exponent == 31))
{
    if (mantissa == 0)
    {
        /* Infinite */
        result |= 0x7F800000;
    }
    else
    {
        /* NaN */
        result |= 0x7FC00000;
    }
}
else if (unlikely(exponent == 0))
{
    /* Subnormal */
    if (mantissa != 0)
    {
        exponent = -14;

        for (int i = 0; i < 10; i++)
        {
            mantissa <<= 1;
            exponent -= 1;

            if ((mantissa >> 10) % 2 == 1)
            {
                mantissa &= 0x03ff;
                break;
            }
        }

        result |= (exponent + 127) << 23;
    }
}
else
{
    /* Normal */
    result |= (exponent - 15 + 127) << 23;
}

result |= mantissa << 13;
```

三个分支对应 IEEE 754 半精度的三种情况：

1. **指数全 1**（`exponent == 31`）：尾数为 0 是 Inf，否则是 NaN；
2. **指数全 0**（`exponent == 0`）：**次正规数**（subnormal）。
   半精度的最小正规数是 2^-14，次正规数比它小。这个分支用**循环左移**
   10 次来把次正规尾数归一化，每次检查尾数最高位是否为 1——
   这是标准的「前导 1 隐含化」的位级实现；
3. **其它**：正规数，指数从 15 偏移到 127，尾数左移 13 位补进单精度的
   23 位尾数区。

反向的 `Float4ToHalfUnchecked`（`src/halfutils.h:Float4ToHalfUnchecked`）
更复杂，因为它要处理**舍入**——尾数 13 位被砍掉的那些位要参与
「逢入则舍」判断：

```c
/* Round */
gr = (mantissa >> 12) % 4;
if (gr == 3 || (gr == 1 && s != 0))
    m += 1;
```

这段是**单精度转半精度的正确舍入**（round-to-nearest-even 的变体）。
它还处理了溢出：舍入后如果指数超过 15，就变成 Inf
（`src/halfutils.h:Float4ToHalfUnchecked`）。

而带检查的 `Float4ToHalf`（`src/halfutils.h:Float4ToHalf`）多一步：

```c
half		result = Float4ToHalfUnchecked(num);

if (unlikely(HalfIsInf(result)) && !isinf(num))
{
    char	   *buf = palloc(FLOAT_SHORTEST_DECIMAL_LEN);

    float_to_shortest_decimal_buf(num, buf);

    ereport(ERROR,
            (errcode(ERRCODE_NUMERIC_VALUE_OUT_OF_RANGE),
             errmsg("\"%s\" is out of range for type halfvec", buf)));
}
```

**输入是有限值、转换后变成 Inf → 报越界错误**。
比如 `70000.0` 超出 half 的范围（最大 65504）。
这个错误消息做得很讲究：用 `float_to_shortest_decimal_buf`
把原始值格式化出来，用户看到的是「"70000" is out of range for type halfvec」，
而不是「inf is out of range」。

### 1.4.4 `halfvec` 的输入路径与 `vector` 的一处差别

`src/halfvec.c:halfvec_in`：

```c
x[dim] = Float4ToHalfUnchecked(val);

/* Check for range error like float4in */
if ((errno == ERANGE && isinf(val)) || (HalfIsInf(x[dim]) && !isinf(val)))
    ereport(ERROR,
            (errcode(ERRCODE_NUMERIC_VALUE_OUT_OF_RANGE),
             errmsg("\"%s\" is out of range for type halfvec", pnstrdup(pt, stringEnd - pt))));
```

条件里有两个分支：

- `errno == ERANGE && isinf(val)`——**输入本身就溢出了 float4**，
  比如 `1e999`；
- `HalfIsInf(x[dim]) && !isinf(val)`——**输入在 float4 范围内，但超出了 half 范围**，
  比如 `70000`。

第二个分支是 `halfvec` 特有的，`vector` 没有对应物。

注意这里用的是 `Float4ToHalfUnchecked`（不做范围检查的版本），
然后自己判断 `HalfIsInf`——因为带检查的 `Float4ToHalf` 会抛错，
拿不到原值来组装错误消息。这里是**先转换、后判断**，
而不是**先判断、后转换**。

### 1.4.5 `halfvec` 为什么能建 HNSW 索引

先给结论（下一篇会展开机制）：`halfvec` 可以建 HNSW 和 IVFFlat 索引，
因为 pgvector 为它提供了独立的 distance support 函数，
把 half 元素的距离算在**半精度域内**完成。

但有一件事是布局决定的：**`halfvec` 的 HNSW 索引里存的仍然是 half 数据**，
不是转换回 float4 的版本。存储省下来的空间，在索引里也省下来了。

这就是为什么 pgvector 值得为 halfvec 单独写一套 SIMD 实现——
下一篇讲的 F16C 指令路径，做的是「一条 `_mm256_cvtph_ps` 把 8 个 half
转成 8 个 float，转完立刻算距离」。

## 1.5 `bit`：不定义自己的结构体

`src/bitvec.h` 全文只有 8 行：

```c
#ifndef BITVEC_H
#define BITVEC_H

#include "utils/varbit.h"

VarBit	   *InitBitVector(int dim);

#endif
```

**pgvector 没有为 `bit` 定义任何结构体。**

原因是 `bit` 是 PostgreSQL 的**内置类型**——`bit varying(n)`。
它已经有完整的存储表示（`VarBit`）、完整的输入输出函数
（`bit_in` / `bit_out`）、完整的类型修饰符处理。
pgvector 只需要复用它。

`InitBitVector`（`src/bitvec.c:InitBitVector`）也简单：

```c
VarBit *
InitBitVector(int dim)
{
	VarBit	   *result;
	Size		size;

	size = VARBITTOTALLEN(dim);
	result = (VarBit *) palloc0(size);
	SET_VARSIZE(result, size);
	VARBITLEN(result) = dim;

	return result;
}
```

`VARBITTOTALLEN(dim)` 是 PostgreSQL 的宏，
算的是「varlena 头 + `ceil(dim/8)` 字节数据」。
注意 `bit` 的存储是**位压缩**的：16000 位只要 2000 字节，
而同样维数的 `vector` 要 64 KB。**32 倍差距**。

### 1.5.1 `vector` → `bit` 的量化：一位对应一个符号

`src/vector.c:binary_quantize` 的 `binary_quantize`：

```c
VarBit	   *result = InitBitVector(a->dim);
unsigned char *rx = VARBITS(result);
int			i = 0;
int			count = (a->dim / 8) * 8;

/* Auto-vectorized */
for (; i < count; i += 8)
{
    unsigned char result_byte = 0;

    for (int j = 0; j < 8; j++)
        result_byte |= (ax[i + j] > 0) << (7 - j);

    rx[i / 8] = result_byte;
}

for (; i < a->dim; i++)
    rx[i / 8] |= (ax[i] > 0) << (7 - (i % 8));
```

规则一句话：**正数记 1，非正记 0**。

前导循环处理 8 的整数倍（可以走「自动向量化」的路径），
剩下的尾巴逐位处理。两段合起来覆盖全部维度。

这里有个容易看漏的点：`result_byte |= (ax[i + j] > 0) << (7 - j);`
里的 `<< (7 - j)` 是**大端序**——`j=0` 对应字节的最高位。
这与 PostgreSQL 的 `VarBit` 位序约定一致（`bit` 类型的字符串表示
从左往右对应从高位到低位）。

`binary_quantize` 有自己的距离函数（Hamming 与 Jaccard），
在 `src/bitutils.c` 里实现——下一篇会讲。

**一句话记住 `bit`**：它是四种类型里唯一**没有自己的距离函数命名空间**的——
`hamming_distance` 与 `jaccard_distance` 是全局函数名，
而 `vector` / `halfvec` / `sparsevec` 各自的距离函数都带类型前缀。

`bit` 的两种索引都建得了（`bit_hamming_ops` 既有 ivfflat 也有 hnsw 版本），
但 Jaccard 只有 hnsw 版本。

## 1.6 `sparsevec`：索引段 + 值段的两段式布局

### 1.6.1 结构体

`src/sparsevec.h:SparseVector`：

```c
typedef struct SparseVector
{
	int32		vl_len_;		/* varlena header (do not touch directly!) */
	int32		dim;			/* number of dimensions */
	int32		nnz;			/* number of non-zero elements */
	int32		unused;			/* reserved for future use, always zero */
	int32		indices[FLEXIBLE_ARRAY_MEMBER];
}			SparseVector;
```

和 `vector` 相比有三处不同：

1. **`dim` 是 `int32` 不是 `int16`**——因为稀疏向量的维度上限是 10 亿，
   16 位装不下；
2. **多了 `nnz`**——非零元素个数；
3. **flexible array 是 `int32 indices[]` 而不是 `float x[]`**——
   值不在结构体里，在**更后面**。

`nnz` 也占了 4 字节，加上 `dim` 和 `unused`，
头部一共 `4 + 4 + 4 + 4 = 16` 字节，比 `vector` 的 8 字节多一倍。
但相比它可能省下的几十 MB，这 8 字节可以忽略。

### 1.6.2 `SPARSEVEC_SIZE` 与 `SPARSEVEC_VALUES`：为什么值不跟在结构体里

`src/sparsevec.h:SPARSEVEC_SIZE`：

```c
static inline Size
SPARSEVEC_SIZE(int nnz)
{
	Size		size = offsetof(SparseVector, indices);

	size = add_size(size, mul_size(sizeof(int32), nnz));
	size = add_size(size, mul_size(sizeof(float), nnz));
	return size;
}

static inline float *
SPARSEVEC_VALUES(SparseVector * x)
{
	return (float *) (((char *) x) + offsetof(SparseVector, indices) + (x->nnz * sizeof(int32)));
}
```

**布局长这样**：

```
偏移 0                    16                    16+4*nnz            16+8*nnz
  ├──── vl_len_/dim/nnz/unused ────┼──── indices[0..nnz-1] ────┼──── values[0..nnz-1] ────┤
                                    ↑                          ↑
                              索引段（int32 × nnz）        值段（float × nnz）
```

**为什么值不直接跟在结构体的 flexible array 后面？**
因为那样的话 `indices[]` 和 `values[]` 会交错，
索引 i 的值在 `indices[i+1]` 之前——数组交错访问。
现在的布局是**两段分离**：所有索引在一段，所有值在另一段。

这个布局的好处是**遍历效率**：
稀疏距离计算要同时走索引段和值段，两段分开意味着
两个循环各自连续访问，缓存友好。

**为什么 `SPARSEVEC_VALUES` 必须是函数而不是宏？**
文件里的注释说得很直接（`src/sparsevec.h:SPARSEVEC_SIZE`）：

```c
/* Use functions instead of macros to avoid double evaluation */
```

`x->nnz` 在宏里会被展开两次（一次算偏移，一次算长度），
如果 `x` 是个带副作用的表达式，就会出问题。
写成 `static inline` 函数，编译器在开启优化后生成的机器码与宏一样，
但语义安全。

`SPARSEVEC_VALUES` 里的算术也值得注意：
`offsetof(SparseVector, indices)` 是编译期常量，
`x->nnz * sizeof(int32)` 是运行期，但 `x` 是指针，
`x->nnz` 的偏移在编译期就是已知的（`indices` 在头部末尾），
所以整个表达式只是一次加法。

### 1.6.3 三条入参不变量：排序、去重、丢弃零值

`src/sparsevec.h:SparseVector` 的注释：

```c
/*
 * Indices use 0-based numbering for the on-disk (and binary) format (consistent with C)
 * and are always sorted. Values come after indices.
 */
```

「always sorted」是一条硬不变量。`src/sparsevec.c:CheckIndex` 的
`CheckIndex` 把它守住了：

```c
static inline void
CheckIndex(int32 *indices, int i, int dim)
{
	int32		index = indices[i];

	if (index < 0 || index >= dim)
		ereport(ERROR,
				(errcode(ERRCODE_DATA_EXCEPTION),
				 errmsg("sparsevec index out of bounds")));

	if (i > 0)
	{
		if (index < indices[i - 1])
			ereport(ERROR,
					(errcode(ERRCODE_DATA_EXCEPTION),
					 errmsg("sparsevec indices must be in ascending order")));

		if (index == indices[i - 1])
			ereport(ERROR,
					(errcode(ERRCODE_DATA_EXCEPTION),
					 errmsg("sparsevec indices must not contain duplicates")));
	}
}
```

三条检查：**不越界**、**严格升序**、**无重复**。

严格升序这条不变量不是洁癖，它直接决定了稀疏距离算法能不能用
**双指针归并**（下一篇会讲 `src/sparseutils.c` 里那个 `bpos` 游标）。
没有有序性，归并就退化成 O(nnz_a × nnz_b) 的双重扫描。

**索引从 1 开始还是从 0 开始？**
这里有一个**输入输出不对称**的设计，值得单独说：

- **SQL 文本输入**（`src/sparsevec.c:sparsevec_in`）用 **1-based**：

  ```c
  /* Convert 1-based numbering (SQL) to 0-based (C) */
  elements[elementsLength].index = index - 1;
  ```

- **内部表示与二进制格式**用 **0-based**：

  ```c
  /* Binary representation uses zero-based numbering for indices */
  ```

  （`src/sparsevec.c:sparsevec_recv` 与 `src/sparsevec.c:sparsevec_send`）

原因是 PostgreSQL 的**数组下标从 1 开始**，
`sparsevec` 的文本形态长得像数组（`{1:1,3:2}/10`），
所以对外用 1-based 符合 SQL 惯例；
而内部用 0-based 与 C 语言一致，省掉一层换算。
**转换只发生在输入路径**（`index - 1`），输出时再加回去。

### 1.6.4 输入路径的三步走：解析 → 排序 → 计数

`sparsevec_in`（`src/sparsevec.c:sparsevec_in`）是四种类型里最复杂的输入函数。
文本形态是 `{1:1,3:2}/10`——花括号里是「索引:值」对，斜杠后面是总维度。

流程分四步：

**第一步：解析成临时数组。**
`SparseInputElement` 是一个 `{index, value}` 对的临时结构，
用**倍增**的方式增长（`src/sparsevec.c:sparsevec_in`）：

```c
/* Resize if needed */
if (elementsLength == elementsCapacity)
{
    elementsCapacity = mul_size(elementsCapacity, 2);
    elements = repalloc_array_checked(elements, SparseInputElement, elementsCapacity);
}
```

注意 `mul_size(elementsCapacity, 2)` 也在做溢出检查。

**第二步：`qsort` 按索引排序**（`src/sparsevec.c:sparsevec_in`）：

```c
qsort(elements, elementsLength, sizeof(SparseInputElement), CompareIndices);
```

用户输入的 `{3:1,1:2}` 会被排成 `{1:2,3:1}`。
**这是稀疏格式「有序」不变量的来源**——输入乱序没关系，进来时排好。

**第三步：校验 + 数出 `nnz`**（`src/sparsevec.c:sparsevec_in`）：

```c
for (Size i = 0; i < elementsLength; i++)
{
    int32		index = elements[i].index;

    if (index < 0 || index >= dim)
        ereport(ERROR, ... errmsg("sparsevec index out of bounds"));

    if (i > 0 && index == elements[i - 1].index)
        ereport(ERROR, ... errmsg("sparsevec indices must not contain duplicates"));

    if (elements[i].value != 0)
        nnz++;
}
```

注意 `nnz` 只数**非零值**。
用户写 `{1:0}/10` 时，这个元素的 value 是 0，**不计入 nnz**。

**第四步：只把非零项写进结果**（`src/sparsevec.c:sparsevec_in`）：

```c
result = InitSparseVector(dim, nnz);
j = 0;
for (Size i = 0; i < elementsLength; i++)
{
    if (elements[i].value != 0)
    {
        AppendElement(result, j, elements[i].index, elements[i].value);
        j++;
    }
}

FinishAppend(result, j);
```

**零值元素被丢弃**。这是稀疏格式的第三层语义：
「稀疏」不只是「少存几个」，而是「**只存非零的**」。
所以 `sparsevec` 的实际占用是 `16 + 8 × nnz` 字节，
与总维度 `dim` **完全无关**。

这带来一个有意思的推论：`{1:0}/1000000000` 和 `{1:0}/10` 的
**内部表示完全相同**（`dim` 不同，但 `nnz=0`，数据段长度相同）——
不对，`dim` 存在头部里，所以还是不同的。但它们的**数据段**一样空。

### 1.6.5 `AppendElement` 与 `FinishAppend`：一道安全网

`src/sparsevec.c:AppendElement`：

```c
static inline void
AppendElement(SparseVector * vec, int i, int32 index, float value)
{
	float	   *values = SPARSEVEC_VALUES(vec);

	/* Safety check */
	if (i < 0 || i >= vec->nnz)
		elog(ERROR, "index out of bounds");

	CheckElement(value, true);

	vec->indices[i] = index;
	values[i] = value;
}

static inline void
FinishAppend(SparseVector * vec, int i)
{
	if (i != vec->nnz)
		elog(ERROR, "correctness check failed");
}
```

`AppendElement` 每次写都检查 `i` 没越界，并且调
`CheckElement(value, true)`——**这次的 `checkZero` 参数是 `true`**：

```c
if (checkZero && value == 0)
    ereport(ERROR,
            (errcode(ERRCODE_DATA_EXCEPTION),
             errmsg("binary representation of sparsevec cannot contain zero values")));
```

所以稀疏向量的元素**必须非零**。零值在进入 `AppendElement` 之前
就被过滤掉了（第四步的 `if (elements[i].value != 0)`），
`AppendElement` 里的检查是**第二道防线**。

`FinishAppend` 更像是一个**断言**：写完之后检查实际写入的项数
等于声明的 `nnz`。对不上就是 `elog(ERROR, "correctness check failed")`——
这是内部一致性检查，不是用户错误。

### 1.6.6 `CheckNnz`：三个上限

`src/sparsevec.c:CheckNnz`：

```c
static inline void
CheckNnz(int nnz, int dim)
{
	if (nnz < 0)
		ereport(ERROR, ... errmsg("sparsevec cannot have negative number of elements"));

	if (nnz > SPARSEVEC_MAX_NNZ)
		ereport(ERROR, ... errmsg("sparsevec cannot have more than %d non-zero elements", SPARSEVEC_MAX_NNZ));

	if (nnz > dim)
		ereport(ERROR, ... errmsg("sparsevec cannot have more elements than dimensions"));
}
```

第三条 `nnz > dim` 在数学上不可能（因为 `nnz` 数的是非零项，
而每项对应一个不同的维度）——但输入路径允许用户写出重复索引，
所以这条检查兜住了「重复索引导致 nnz 虚高」的情况。
不过重复索引在前面的检查里已经报错了，所以这条更像是**冗余防线**。

### 1.6.7 `sparsevec` 的距离函数是独立的一套

`src/sparseutils.c` 里四个函数与 `src/vecutils.c` 里的四个**同名但不同实现**：

| 稠密版（`vecutils.c`） | 稀疏版（`sparseutils.c`） |
| --- | --- |
| `VectorL2SquaredDistance(dim, ax, bx)` | `SparsevecL2SquaredDistance(a, b)` |
| `VectorInnerProduct(dim, ax, bx)` | `SparsevecInnerProduct(a, b)` |
| `VectorCosineSimilarity(dim, ax, bx)` | `SparsevecCosineSimilarity(a, b)` |
| `VectorL1Distance(dim, ax, bx)` | `SparsevecL1Distance(a, b)` |

**签名就不同**：稠密版收「维度 + 两个裸指针」，稀疏版收「两个
`SparseVector *`」。因为稀疏版需要读 `nnz` 和 `indices`，光给裸指针不够。

下一篇会展开这个双指针归并算法——它是整个 pgvector 里**最优雅的一段代码**。

## 1.7 四种类型横向对照

| 维度 | `vector` | `halfvec` | `bit` | `sparsevec` |
| --- | --- | --- | --- | --- |
| 结构体 | 自定义 | 自定义 | 复用 `VarBit` | 自定义 |
| 头部字节 | 8 | 8 | PostgreSQL 定义 | 16 |
| 元素类型 | `float4` | `float16` | 1 bit | `int32` + `float4` |
| 维度上限 | 16000 | 16000 | 无显式上限 | 10 亿 |
| 非零项上限 | — | — | — | 16000 |
| 存零值 | 允许 | 允许 | 不适用 | **禁止** |
| 索引有序 | 不适用 | 不适用 | 不适用 | **强制升序** |
| 索引基数 | 不适用 | 不适用 | 不适用 | **0-based** |
| 可建 HNSW | ✅ | ✅ | ✅ | ✅ |
| 可建 IVFFlat | ✅ | ✅ | ✅（仅 Hamming） | ❌ |

最后两行是本文留的扣子：**能不能建某种索引，不取决于「距离算子是否存在」**，
而取决于**索引算法需要什么数据形状**。

- `bit` 只能建 IVFFlat 的 Hamming 版本：`sql/vector.sql` 里
  `bit_hamming_ops` 有 ivfflat 与 hnsw 两份，但 `bit_jaccard_ops`
  只有 hnsw 一份。Jaccard 距离没有「中心点」的概念，
  k-means 那套聚不出来。
- `sparsevec` 建不了 IVFFlat：IVFFlat 的 k-means 需要稠密向量空间，
  稀疏向量没有中心点。

L5 会把 SQL 表面完整摊开，这里先把边界划出来。

## 1.8 边界与小结

本文只讲**四种类型的内存布局与类型契约**。它没讲：

- 距离函数怎么算、SIMD 怎么分派 → [距离算子与 SIMD 分派](./../distance-operators-and-simd/index.md)
- 索引怎么用这四种类型 → L2「索引骨架与类型适配」
- SQL 表面与运维 → L5「SQL 表面与运维」

六条带走的：

1. **`vector` 是 varlena + 定长 float4 数组**，8 字节头（`vl_len_` / `dim` /
   `unused`），16000 维 = 64008 字节；`dim` 用 `int16` 是因为 16000 装得下。
2. **大小算式用 `offsetof` + `add_size`/`mul_size`**：前者避开 flexible array
   的 `sizeof` 实现细节，后两者挡住来自用户输入的整数溢出。
3. **`halfvec` 与 `vector` 逐字段同构**，只换元素类型；`half` 是按编译环境
   选出来的 typedef，三条路径（F16C / `_Float16` / 手工位运算），
   手工那条要自己实现 IEEE 754 的正规数、次正规数与舍入。
4. **`bit` 没有自己的结构体**——它直接复用 PostgreSQL 的 `VarBit`，
   存储位压缩，16000 位只要 2000 字节；`binary_quantize` 的规则是
   「正数记 1，其余记 0」，字节内是大端位序。
5. **`sparsevec` 是两段式**：索引段（`int32 × nnz`）在前，值段（`float × nnz`）
   在后；`SPARSEVEC_VALUES` 必须是函数而不是宏（避免双重求值）；
   三条硬不变量是**严格升序、无重复、丢弃零值**。
6. **对外 1-based、内部 0-based**：文本输入时 `index - 1`，
   二进制格式直接用 0-based，输出再加回去。

## 引用

本文涉及的常量、结构体与函数，均取自 pgvector 源码
（`/Users/growduduan/cwork/pgvector`，`git describe` = `v0.8.7-147-g11d2b80`，
HEAD = `11d2b80`，核对时间：2026-12-04）：

| 事实 | 出处 |
| --- | --- |
| `Vector` / `HalfVector` / `SparseVector` 结构体布局，`dim` 的位宽，`unused` 保留位 | `src/vector.h:Vector`、`src/halfvec.h:HalfVector`、`src/sparsevec.h:SparseVector` |
| `VECTOR_MAX_DIM` = 16000、`HALFVEC_MAX_DIM` = 16000、`SPARSEVEC_MAX_DIM` = 1000000000、`SPARSEVEC_MAX_NNZ` = 16000 | `src/vector.h:VECTOR_MAX_DIM`、`src/halfvec.h:HALFVEC_MAX_DIM`、`src/sparsevec.h:SPARSEVEC_MAX_DIM` |
| `VECTOR_SIZE` 用 `offsetof` + `add_size`/`mul_size` | `src/vector.h:VECTOR_SIZE`、`src/sparsevec.h:SPARSEVEC_SIZE` |
| `half` 的三条实现路径与选择顺序（F16C 优先于 `_Float16`） | `src/halfvec.h:F16C_SUPPORT` |
| `HalfToFloat4` 的 IEEE 754 位级展开（正规数 / 次正规数 / Inf / NaN） | `src/halfutils.h:HalfToFloat4` |
| `Float4ToHalfUnchecked` 的舍入与溢出处理 | `src/halfutils.h:Float4ToHalfUnchecked` |
| `Float4ToHalf` 的越界错误消息（用最短十进制回显原值） | `src/halfutils.h:Float4ToHalf` |
| `CheckDim` / `CheckExpectedDim` / `CheckElement` 的报错与 SQLSTATE 区分 | `src/vector.c:CheckDim` |
| `vector_in` 用 `strtof` 避免双重舍入 | `src/vector.c:vector_in` |
| `vector_out` 的缓冲区大小推导 | `src/vector.c:vector_out` |
| `unused != 0` 的二进制接收端校验 | `src/vector.c:vector_recv` |
| `halfvec_in` 的两个越界分支（float4 溢出 / half 溢出） | `src/halfvec.c:halfvec_in` |
| `bit` 复用 `VarBit`，`InitBitVector` 用 `VARBITTOTALLEN` | `src/bitvec.h`、`src/bitvec.c:InitBitVector` |
| `binary_quantize` 的「正数记 1」规则与大端位序 | `src/vector.c:binary_quantize` |
| `SPARSEVEC_VALUES` 的指针算术与「用函数不用宏」的理由 | `SPARSEVEC_SIZE` |
| `CheckIndex` 的三条不变量（不越界 / 严格升序 / 无重复） | `src/sparsevec.c:CheckIndex` |
| `sparsevec_in` 的解析 → `qsort` → 数 `nnz` → 只写非零项四步 | `src/sparsevec.c:sparsevec_in` |
| SQL 文本 1-based 与内部 0-based 的转换点 | `sparsevec_in`、`src/sparsevec.c:sparsevec_recv`、`src/sparsevec.c:sparsevec_send` |
| `AppendElement` 的零值检查与 `FinishAppend` 的一致性断言 | `src/sparsevec.c:AppendElement` |
| `CheckNnz` 的三个上限 | `src/sparsevec.c:CheckNnz` |
| 稀疏距离函数的签名与稠密版不同（收 `SparseVector *` 而非裸指针） | `src/sparseutils.h`、`src/vecutils.h` |
