---
description: "pgvector 往 PostgreSQL 里到底注册了什么？本文按 sql/vector.sql 逐层拆开：三个新类型与 I/O 五件套、typmod 怎么承载 vector(3)、40 个算子的命名约定、24 个 operator class 与 FUNCTION 编号。"
---

# SQL 表面：pgvector 往数据库里注册了什么

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 深挖文。逐层拆开 pgvector 的 SQL 表面（`sql/vector.sql`，1217 行）：三个新类型（`vector` / `halfvec` / `sparsevec`）外加借用的内置 `bit`；I/O 五件套（in / out / typmod_in / recv / send）与 `CREATE TYPE ... (INPUT = ..., TYPMOD_IN = ...)` 的类型定义块；`vector(3)` 的维度怎么走 typmod；115 个函数里「公共函数用度量名、私有实现用 `vector_` 前缀」的命名约定；40 个算子与比较算子上挂的 `scalarltsel`；24 个 operator class（21 个 ANN + 3 个 btree）与它们的 `FUNCTION 1/2/3/4/5` 编号；两句 `CREATE ACCESS METHOD`；23 个 cast 的 IMPLICIT / ASSIGNMENT 分工；`avg` / `sum` 为什么都带 `COMBINEFUNC`。所有行号锚定 pgvector `v0.8.7-147-g11d2b80`（commit `11d2b80`）。 | 2026-12-04 |

> 本文是「pgvector 源码内核」合集 L5 系列的第一篇。同系列下一篇：
> [升级与运维：43 个脚本、版本号陷阱与重建索引](./../upgrade-and-operations/index.md)
>
> 同合集的 L4 系列：
> [IVFFlat 的构建](../../L4-ivfflat/kmeans-and-list-layout/index.md)、
> [扫描、插入与 vacuum](../../L4-ivfflat/scan-and-maintenance/index.md)
>
> 本文所有行号基于 `/Users/growduduan/cwork/pgvector`，
> `git describe` = `v0.8.7-147-g11d2b80`，HEAD = `11d2b80`。
>
> **本文不讨论**：升级脚本怎么走（下一篇）、两种索引的内部算法（L3 / L4）。
> 这里只回答：**`CREATE EXTENSION vector` 到底往数据库里塞了什么。**

## 9.1 一张总表

`sql/vector.sql` 1217 行，注册的东西可以数清楚：

| 类别 | 数量 | 说明 |
| --- | --- | --- |
| 新类型 | 3 | `vector` / `halfvec` / `sparsevec` |
| 借用的内置类型 | 1 | `bit`（PostgreSQL 自带，pgvector 只注册算子） |
| 函数 | 115 | 含 I/O、距离、算子实现、聚合、support function |
| 算子 | 40 | `vector` 14 / `halfvec` 14 / `bit` 2 / `sparsevec` 10 |
| operator class | 24 | 21 个 ANN + 3 个 btree |
| access method | 2 | `ivfflat` / `hnsw` |
| cast | 23 | 类型之间与数组之间的转换 |
| 聚合 | 4 | `avg` / `sum` × `vector` / `halfvec` |

**`bit` 不是 pgvector 定义的**。它是 PostgreSQL 内置的定长位串类型
（OID 1560），pgvector 只在它上面挂了两个距离算子和三个 opclass。
这也解释了 L1 那条边界：变长的 `varbit`（OID 1562）建不了索引——
索引需要固定维度。

## 9.2 类型：I/O 五件套

每种类型都要注册五个 I/O 函数（`sql/vector.sql:vector_in`）：

```sql
CREATE FUNCTION vector_in(cstring, oid, integer) RETURNS vector
	AS 'MODULE_PATHNAME' LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;

CREATE FUNCTION vector_out(vector) RETURNS cstring
	AS 'MODULE_PATHNAME' LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;

CREATE FUNCTION vector_typmod_in(cstring[]) RETURNS integer
	AS 'MODULE_PATHNAME' LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;

CREATE FUNCTION vector_recv(internal, oid, integer) RETURNS vector
	AS 'MODULE_PATHNAME' LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;

CREATE FUNCTION vector_send(vector) RETURNS bytea
	AS 'MODULE_PATHNAME' LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;
```

| 函数 | 干什么 | 谁调用 |
| --- | --- | --- |
| `_in` | 文本 → 类型 | `INSERT` 的字面量、COPY 的文本格式 |
| `_out` | 类型 → 文本 | 查询输出、COPY 的文本格式 |
| `_typmod_in` | `vector(3)` 的修饰符 → 一个整数 | DDL 解析 |
| `_recv` | 二进制 → 类型 | COPY 的二进制格式、逻辑复制 |
| `_send` | 类型 → 二进制 | COPY 的二进制格式、逻辑复制 |

**逻辑复制靠 `_recv` / `_send`**。这两个函数在扩展升级时**不需要重写**——
它们只依赖 C 代码，不依赖类型定义。所以二进制格式的兼容性由
`HNSW_VERSION` / `IVFFLAT_VERSION` 之外的东西保证——具体说，
向量类型的二进制布局从 0.1.0 起就没变过。

### 类型定义块

`sql/vector.sql:vector`：

```sql
CREATE TYPE vector (
	INPUT     = vector_in,
	OUTPUT    = vector_out,
	TYPMOD_IN = vector_typmod_in,
	RECEIVE   = vector_recv,
	SEND      = vector_send,
	STORAGE   = external
);
```

**`STORAGE = external`** 是关键：值按原样存，不做压缩也不做 TOAST 压缩。
`halfvec` 和 `sparsevec` 也是 `external`（`sql/vector.sql:halfvec`、`sql/vector.sql:sparsevec`）。

## 9.3 typmod：`vector(3)` 的维度怎么走

`vector(3)` 里的 3 不在类型里，在 **typmod**（type modifier）里。

链路是这样的：

1. **DDL 解析**：`vector_typmod_in` 收到 `cstring[]`，取出那个整数
   （`src/vector.c:vector_typmod_in`）：

   ```c
   	tl = ArrayGetIntegerTypmods(ta, &n);

   	if (n != 1)
   		ereport(ERROR,
   				(errcode(ERRCODE_INVALID_PARAMETER_VALUE),
   				 errmsg("invalid type modifier")));

   	if (*tl < 1)
   		ereport(ERROR,
   				(errcode(ERRCODE_INVALID_PARAMETER_VALUE),
   				 errmsg("dimensions for type vector must be at least 1")));
   ```

2. **写入时校验**：另一个函数 `vector(vector, integer, boolean)`
   是 `vector → vector` 的 cast（`sql/vector.sql:vector`），
   也是 `CREATE TYPE` 里 `STORAGE = external` 之后**自动施加**的那道闸。
   它的第三个参数 `boolean` 是 PostgreSQL 约定的「是否显式」标志。

3. **cast 注册为 IMPLICIT**（`sql/vector.sql:vector`）：

   ```sql
   CREATE CAST (vector AS vector)
   	WITH FUNCTION vector(vector, integer, boolean) AS IMPLICIT;
   ```

   **一个类型到自己的 cast**，就是 PostgreSQL 里实现 typmod 校验的标准做法。

维度上限是 `VECTOR_MAX_DIM` = 16000（`src/vector.h:VECTOR_MAX_DIM`），
和索引的 `IVFFLAT_MAX_DIM` = 2000 是两回事——**类型能存 16000 维，
但 IVFFlat 索引只支持 2000 维**。

## 9.4 算子：公共函数与私有实现

40 个算子。但**函数比算子多**——每个算子背后有两个函数。

看 `<->` 的定义（`sql/vector.sql:l2_distance`）：

```sql
CREATE OPERATOR <-> (
	LEFTARG = vector, RIGHTARG = vector, PROCEDURE = l2_distance,
	COMMUTATOR = '<->'
);
```

`PROCEDURE = l2_distance`——**没有 `vector_` 前缀**。

再看他要用的索引距离函数（`sql/vector.sql:vector_l2_squared_distance`）：

```sql
CREATE FUNCTION vector_l2_squared_distance(vector, vector) RETURNS float8
	AS 'MODULE_PATHNAME' LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;
```

**有 `vector_` 前缀**。

这条命名约定把两类函数分开：

| 命名 | 例子 | 谁能调 |
| --- | --- | --- |
| 无前缀 | `l2_distance`、`cosine_distance`、`inner_product`、`l1_distance` | 用户在 SQL 里直接调 |
| `vector_` 前缀 | `vector_l2_squared_distance`、`vector_spherical_distance`、`vector_negative_inner_product` | 内部用（算子实现、support function） |

**`vector_spherical_distance` 是「内部用」，但它出现在 opclass 里当 FUNCTION 3**——
L4 讲的那个「k-means 与查询用不同距离函数」，在 SQL 层的体现就是这个。

### 比较算子挂的选择性函数

比较算子比距离算子多两行（`sql/vector.sql:vector_lt`）：

```sql
CREATE OPERATOR < (
	LEFTARG = vector, RIGHTARG = vector, PROCEDURE = vector_lt,
	COMMUTATOR = > , NEGATOR = >= ,
	RESTRICT = scalarltsel, JOIN = scalarltjoinsel
);
```

| 字段 | 干什么 |
| --- | --- |
| `COMMUTATOR` | 交换两个参数的算子（`<` 的交换是 `>`） |
| `NEGATOR` | 取反（`<` 的否定是 `>=`） |
| `RESTRICT` | `WHERE` 子句里的选择性估计函数 |
| `JOIN` | `JOIN` 条件里的选择性估计函数 |

**`RESTRICT` / `JOIN` 这两行是必需的**——不写的话，
PostgreSQL 只能用默认的 `restriction_is_record_equal` 之类，
对向量的比较会给出离谱的选择性估计。

`vector_lt` 这些「私有函数」在 SQL 里的注释统一是
`'implementation of < operator'`（`sql/vector.sql:vector_lt`）。

## 9.5 operator class：FUNCTION 编号就是接口

24 个 operator class。其中 btree 的三个是「默认 opclass」
（`sql/vector.sql:vector_ops`）：

```sql
CREATE OPERATOR CLASS vector_ops
	DEFAULT FOR TYPE vector USING btree AS
	OPERATOR 1 < ,
	OPERATOR 2 <= ,
	OPERATOR 3 = ,
	OPERATOR 4 >= ,
	OPERATOR 5 > ,
	FUNCTION 1 vector_cmp(vector, vector);
```

**`DEFAULT FOR TYPE vector USING btree`** 意味着
`CREATE INDEX ON t (embedding)` 不写 opclass 时走这个。

ANN 的那些（`sql/vector.sql:vector_l2_ops`）：

```sql
CREATE OPERATOR CLASS vector_l2_ops
	DEFAULT FOR TYPE vector USING ivfflat AS
	OPERATOR 1 <-> (vector, vector) FOR ORDER BY float_ops,
	FUNCTION 1 vector_l2_squared_distance(vector, vector),
	FUNCTION 3 l2_distance(vector, vector);

CREATE OPERATOR CLASS vector_ip_ops
	FOR TYPE vector USING ivfflat AS
	OPERATOR 1 <#> (vector, vector) FOR ORDER BY float_ops,
	FUNCTION 1 vector_negative_inner_product(vector, vector),
	FUNCTION 3 vector_spherical_distance(vector, vector),
	FUNCTION 4 vector_norm(vector);

CREATE OPERATOR CLASS vector_cosine_ops
	FOR TYPE vector USING ivfflat AS
	OPERATOR 1 <=> (vector, vector) FOR ORDER BY float_ops,
	FUNCTION 1 vector_negative_inner_product(vector, vector),
	FUNCTION 2 vector_norm(vector),
	FUNCTION 3 vector_spherical_distance(vector, vector),
	FUNCTION 4 vector_norm(vector);
```

**`OPERATOR 1 ... FOR ORDER BY float_ops`** 是 ANN 索引的必需项——
它告诉规划器「这个算子可以走 ORDER BY 加速」。

**`FUNCTION 1` 到 `FUNCTION 5` 就是索引的接口**（编号定义在 `src/ivfflat.h:IVFFLAT_DISTANCE_PROC`）：

| 编号 | 名字 | 谁在用 |
| --- | --- | --- |
| 1 | `DISTANCE_PROC` | 查询、插入定位 |
| 2 | `NORM_PROC` | 插入与查询的归一化 |
| 3 | `KMEANS_DISTANCE_PROC` | k-means 训练 |
| 4 | `KMEANS_NORM_PROC` | k-means 训练期的归一化 |
| 5 | `TYPE_INFO_PROC` | 类型适配表 |

**看 `vector_ip_ops` 和 `vector_cosine_ops` 的差别**：
前者没有 FUNCTION 2，后者有。而 `vector_l2_ops` 两个都没有。
这就是 L4 讲的「归一化分两条路」在 SQL 层的写法——
**少写一个 FUNCTION 编号，就少一条归一化路径**。

**`vector_l2_ops` 的 FUNCTION 1 是 `vector_l2_squared_distance`**，
但算子 `<->` 的 `PROCEDURE` 是 `l2_distance`（非平方）。
两者排序结果相同（L1 讲过：`sqrt` 单调），索引用平方版省掉一次开方。

### 支持函数（support function）

`FUNCTION 5` 的返回值是 `internal`——它返回的是一张**类型适配表**
（L2 拆过的那张 `IvfflatTypeInfo` / `HnswTypeInfo`）：

```sql
CREATE FUNCTION ivfflat_halfvec_support(internal) RETURNS internal
	AS 'MODULE_PATHNAME' LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;
```

五个（`sql/vector.sql:ivfflat_bit_support`）：
`ivfflat_halfvec_support`、`ivfflat_bit_support`、
`hnsw_halfvec_support`、`hnsw_bit_support`、`hnsw_sparsevec_support`。

**`vector` 类型没有对应的 support function**——
`IvfflatGetTypeInfo` 里为它准备了默认的静态表（`src/ivfutils.c:IvfflatGetTypeInfo`）。
**`sparsevec` 只有 hnsw 版**，因为 IVFFlat 不支持稀疏向量。

## 9.6 access method：两句 DDL

`sql/vector.sql:ivfflathandler`：

```sql
CREATE FUNCTION ivfflathandler(internal) RETURNS index_am_handler
	AS 'MODULE_PATHNAME' LANGUAGE C;

CREATE ACCESS METHOD ivfflat TYPE INDEX HANDLER ivfflathandler;

CREATE FUNCTION hnswhandler(internal) RETURNS index_am_handler
	AS 'MODULE_PATHNAME' LANGUAGE C;

CREATE ACCESS METHOD hnsw TYPE INDEX HANDLER hnswhandler;
```

**整个 pgvector 在 PostgreSQL 的索引框架里只占两个入口**——
`ivfflathandler` 与 `hnswhandler`。它们返回 `IndexAmRoutine`
（L2 拆过那个结构体）。

**`CREATE ACCESS METHOD` 是 PG 13 引入的语法**。
在 PG 13 之前，扩展必须往 `pg_am` 系统表里直接插一行。
pgvector 现在最低支持 PG 15，所以可以放心用新语法。

## 9.7 cast：方向不对称是刻意的

23 个 cast。它们的 IMPLICIT / ASSIGNMENT 分工**不是随意的**：

| 方向 | cast | 上下文 |
| --- | --- | --- |
| `vector` → `halfvec` | `vector_to_halfvec` | **IMPLICIT** |
| `halfvec` → `vector` | `halfvec_to_vector` | ASSIGNMENT |
| `vector` → `sparsevec` | `vector_to_sparsevec` | **IMPLICIT** |
| `sparsevec` → `vector` | `sparsevec_to_vector` | ASSIGNMENT |
| `halfvec` → `sparsevec` | `halfvec_to_sparsevec` | **IMPLICIT** |
| `sparsevec` → `halfvec` | `sparsevec_to_halfvec` | ASSIGNMENT |

**规律：往「更省、更粗」的方向是 IMPLICIT，往「更精确」的方向是 ASSIGNMENT。**

- **IMPLICIT**：PostgreSQL 在任何需要 `vector` 的地方都可以自动用 `halfvec`。
  实际影响：`halfvec` 列和 `vector` 字面量比较时，
  字面量会被自动转成 `halfvec`，走 `halfvec` 的算子。
- **ASSIGNMENT**：只在显式写 `::` 时才转。
  实际影响：`halfvec` 列要拿回 `vector` 精度，得写 `embedding::vector`。

数组到向量的 cast 全是 ASSIGNMENT（`sql/vector.sql:array_to_vector`）：

```sql
CREATE CAST (integer[] AS vector)
	WITH FUNCTION array_to_vector(integer[], integer, boolean) AS ASSIGNMENT;
```

**数组转向量必须显式写**——否则 `'{1,2,3}'` 会被 PostgreSQL 猜成 `int[]`
还是 `vector[]`，这正是隐式转换最该避免的场景。

## 9.8 聚合：COMBINEFUNC 是为并行准备的

四个聚合：`avg` / `sum` × `vector` / `halfvec`。

`avg(vector)` 的定义（`sql/vector.sql:avg`）：

```sql
CREATE AGGREGATE avg(vector) (
	SFUNC = vector_accum,
	STYPE = double precision[],
	FINALFUNC = vector_avg,
	COMBINEFUNC = vector_combine,
	INITCOND = '{0}',
	PARALLEL = SAFE
);
```

| 字段 | 干什么 |
| --- | --- |
| `SFUNC` | 转移函数：把一个 `vector` 加进累加状态 |
| `STYPE` | 累加状态类型——这里是 `double precision[]`（每个维度一个累加值） |
| `FINALFUNC` | 终结函数：把累加值除以行数，变成一个 `vector` |
| `COMBINEFUNC` | 合并函数：把两个并行 worker 的累加状态加起来 |
| `INITCOND` | 初始状态 |
| `PARALLEL = SAFE` | 允许并行聚合 |

**`COMBINEFUNC` 是 `PARALLEL = SAFE` 的前提**。
没有它，PostgreSQL 只能单 worker 聚合——因为它没法把多个 worker 的
部分结果合并起来。

**累加状态是 `double precision[]` 而不是 `vector`**——
这个设计避免了累加过程中的精度损失，而且天然是「逐维度」的，
合并两个状态就是逐元素相加。

`sum(vector)` 更简单（`sql/vector.sql:sum`）：

```sql
CREATE AGGREGATE sum(vector) (
	SFUNC = vector_add,
	STYPE = vector,
	COMBINEFUNC = vector_add,
	PARALLEL = SAFE
);
```

**状态类型就是 `vector` 本身**，转移函数直接用 `vector_add`——
那个本来是 `+` 算子的实现。**`COMBINEFUNC` 也是 `vector_add`**，
因为「合并两个和」和「加两个向量」是同一件事。

一个 worker 拿到一行，另一个拿到两行。[合并两个向量平均状态](/labs/pgvector/#average)，再和直接平均两个局部均值的结果对照。

## 9.9 私有函数：给 opclass 用的那些

有一类函数既不是 I/O、也不是用户 API，
它们存在的唯一目的是**给 opclass 当 support function**：

| 函数 | 用途 |
| --- | --- |
| `vector_l2_squared_distance` | ivfflat / hnsw 的 FUNCTION 1 |
| `vector_negative_inner_product` | ip / cosine opclass 的 FUNCTION 1 |
| `vector_spherical_distance` | ivfflat 的 FUNCTION 3（k-means） |
| `vector_norm` / `l2_norm` | FUNCTION 2 / 4 |
| `halfvec_*` / `sparsevec_*` 同名系列 | 各类型对应的版本 |

**同名函数、不同参数类型**是 PostgreSQL 的标准做法——
`l2_distance(vector, vector)`、`l2_distance(halfvec, halfvec)`、
`l2_distance(sparsevec, sparsevec)` 是三个不同的函数
（三处 `CREATE FUNCTION`，锚都是 `sql/vector.sql:l2_distance`）。

**注意 `l2_distance` 对 `sparsevec` 指向的是 `sparsevec_l2_distance`**
（`sql/vector.sql:l2_distance`）：

```sql
CREATE FUNCTION l2_distance(sparsevec, sparsevec) RETURNS float8
	AS 'MODULE_PATHNAME', 'sparsevec_l2_distance' LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;
```

**公共名字 + C 符号名分离**——用户看到的永远是 `l2_distance`，
底层换成哪个实现由 SQL 层决定。

## 9.10 一句话总结这张表面

`CREATE EXTENSION vector` 做完的事，可以概括成三句：

1. **造了三种类型**（`vector` / `halfvec` / `sparsevec`），
   外加在内置的 `bit` 上挂算子；
2. **注册了两套索引入口**（`CREATE ACCESS METHOD`），
   21 个 ANN opclass 把「哪种类型 + 哪种度量」映射到具体函数；
3. **把度量的多个实现都注册成了函数**，
   按「公共 / 私有」「建索引用 / 查询用」两条轴分开命名。

**L2 讲的那两张适配表，就是第 2 条里的 FUNCTION 5。**

## 引用

本文涉及的 DDL 与函数，均取自 pgvector 源码
（`/Users/growduduan/cwork/pgvector`，`git describe` = `v0.8.7-147-g11d2b80`，
HEAD = `11d2b80`，核对时间：2026-12-04）：

| 事实 | 出处 |
| --- | --- |
| `vector` 的 I/O 五件套 | `sql/vector.sql:vector_in` |
| `CREATE TYPE vector (...)` 与 `STORAGE = external` | `sql/vector.sql:vector` |
| `halfvec` / `sparsevec` 的类型定义块 | `sql/vector.sql:halfvec`、`sql/vector.sql:sparsevec` |
| `vector_typmod_in` 的维度校验 | `src/vector.c:vector_typmod_in` |
| `VECTOR_MAX_DIM` = 16000 | `src/vector.h:VECTOR_MAX_DIM` |
| `vector → vector` 的 IMPLICIT cast | `vector` |
| 公共距离函数与 `vector_` 前缀私有函数 | `sql/vector.sql:l2_distance`、`sql/vector.sql:vector_l2_squared_distance` |
| 比较算子的 `COMMUTATOR` / `NEGATOR` / `RESTRICT` / `JOIN` | `sql/vector.sql:vector_lt` |
| `vector_ops` 是 btree 的默认 opclass | `sql/vector.sql:vector_ops` |
| `vector_l2_ops` / `vector_ip_ops` / `vector_cosine_ops`（ivfflat） | `sql/vector.sql:vector_l2_ops` |
| support function 的编号含义 | `src/ivfflat.h:IVFFLAT_DISTANCE_PROC` |
| `vector` 没有 support function，用默认静态表 | `src/ivfutils.c:IvfflatGetTypeInfo` |
| 五个 support function | `sql/vector.sql:ivfflat_bit_support` |
| `CREATE ACCESS METHOD` 两句 | `sql/vector.sql:ivfflathandler` |
| cast 的 IMPLICIT / ASSIGNMENT 分工 | `halfvec`、`sparsevec` |
| `avg(vector)` 的聚合定义 | `sql/vector.sql:avg` |
| `sum(vector)` 的聚合定义 | `sql/vector.sql:sum` |
| `l2_distance(sparsevec, ...)` 指向 `sparsevec_l2_distance` | `l2_distance` |
| `bit` 是内置类型（OID 1560），`varbit` 是 1562 | PostgreSQL `src/include/catalog/pg_type.dat` |
