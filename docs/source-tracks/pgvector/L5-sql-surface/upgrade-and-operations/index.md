---
description: "pgvector 的扩展怎么升级、什么时候要重建索引、reloption 和 GUC 怎么分工？本文拆开 43 个升级脚本构成的升级链、sql/vector.sql 在开发期其实是「下一个发布版」的脚本这个容易踩的版本号陷阱、0.8.7 到 0.9.0 的升级脚本为什么只有 7 行但 SQL 表面其实变了、索引磁盘格式版本号没变所以不需要 REINDEX，以及生产环境该做哪些动作。"
---

# 升级与运维：43 个脚本、版本号陷阱与重建索引

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 深挖文。拆开 pgvector 的版本与运维面：43 个升级脚本怎么构成一条升级链；**`sql/vector.sql` 在开发期其实是「下一个发布版」的脚本**，`default_version` 要等发布提交才改——由此产生的「版本号说 0.8.7、内容却是 0.9.0」的错位，以及它会让 `ALTER EXTENSION ... UPDATE TO '0.9.0'` 撞上「function already exists」；`vector--0.8.7--0.9.0.sql` 为什么只有 7 行；但 0.9.0 的 SQL 表面其实变了（`EXPLAIN (SETTINGS)` 能看到搜索参数、错误信息带类型名与 hint、启动成本估算修正、`amvalidate` 加强、异步 I/O 与 vacuum 进度、NaN 排序修复）；`HNSW_VERSION` / `IVFFLAT_VERSION` 一直是 1 所以**跨版本不需要重建索引**，真正需要重建的是改 `lists` / `m` / `ef_construction` 的时候；reloption 与 GUC 的分工；生产环境该做的动作清单。所有行号锚定 pgvector `v0.8.7-147-g11d2b80`（commit `11d2b80`）。 | 2026-12-04 |

> 本文是「pgvector 源码内核」赛道 L5 阶段的第二篇。同阶段上一篇：
> [SQL 表面：pgvector 往数据库里注册了什么](./../sql-registration/index.md)
>
> 同赛道的 L4 阶段：
> [IVFFlat 的构建](../../L4-ivfflat/kmeans-and-list-layout/index.md)、
> [扫描、插入与 vacuum](../../L4-ivfflat/scan-and-maintenance/index.md)
>
> 本文所有行号基于 `/Users/growduduan/cwork/pgvector`，
> `git describe` = `v0.8.7-147-g11d2b80`，HEAD = `11d2b80`。
>
> **本文不讨论**：SQL 对象本身是什么（上一篇）、两种索引的内部算法（L3 / L4）。
> 这里只回答：**扩展怎么升级、索引什么时候要重建、生产上该做什么。**

## 10.1 升级链：43 个脚本

`sql/` 目录下除了 `vector.sql`，还有 43 个升级脚本：

```
0.1.0--0.1.1   0.1.1--0.1.3   0.1.3--0.1.4   ...   0.8.5--0.8.6
0.8.6--0.8.7   0.8.7--0.9.0
```

**每一对相邻版本之间一个脚本，没有跳版本**。
PostgreSQL 的 `ALTER EXTENSION ... UPDATE` 会自动在链上找路径——
从 0.6.2 升到 0.8.7，它会依次执行 0.6.2→0.6.3、0.6.3→0.7.0、
0.7.0→0.7.1 …… 直到 0.8.7，**用户不用管中间版本**。

每个脚本开头都有同一句防误用的护栏（`sql/vector--0.8.7--0.9.0.sql:2`）：

```sql
-- complain if script is sourced in psql, rather than via CREATE EXTENSION
\echo Use "ALTER EXTENSION vector UPDATE TO '0.9.0'" to load this file. \quit
```

**直接 `psql -f` 这个文件会被拒绝**——扩展脚本必须在
`CREATE EXTENSION` / `ALTER EXTENSION` 的事务上下文里跑。

## 10.2 `sql/vector.sql` 是「下一个发布版」的脚本

这是整个版本管理里最容易被误解的一点。

`vector.control`（HEAD 版本）：

```
comment = 'vector data type and ivfflat and hnsw access methods'
default_version = '0.8.7'
module_pathname = '$libdir/vector'
relocatable = true
```

`Makefile` 里也是 `EXTVERSION = 0.8.7`。

**但 `sql/vector.sql` 里已经有 0.9.0 的内容了**——
`vector_dims(sparsevec)` 就在里面（`sql/vector.sql:975-977`），
那是 0.9.0 才加的函数。

这不是笔误，是上游的开发流程。看 0.8.7 的开发期提交顺序就明白了：

| 时间 | 提交 | 做了什么 |
| --- | --- | --- |
| 2026-08-07 | `29af652` | 新建 `sql/vector--0.8.6--0.8.7.sql`，同时给 `sql/vector.sql` 加注释 |
| … | … | 继续往两个文件里同步加东西 |
| 2026-10-01 | `f37c13f` | **Version bump to 0.8.7**——改 `vector.control` 与 `Makefile` |

**base 脚本和升级脚本在开发期同步累积，`default_version` 只在发布提交里改。**

所以 HEAD 上是这个状态：

```
default_version = 0.8.7      ← 还没改
sql/vector.sql   = 0.9.0 的内容  ← 已经在累积
```

### 这个错位会咬人

**从 git HEAD 装出来的扩展，`pg_extension.extversion` 记的是 `0.8.7`，
但库里已经有 0.9.0 的函数。**

这时候执行：

```sql
ALTER EXTENSION vector UPDATE TO '0.9.0';
```

PostgreSQL 会找到 `vector--0.8.7--0.9.0.sql` 并执行它，
而那个脚本第一件事就是（`sql/vector--0.8.7--0.9.0.sql:4-5`）：

```sql
CREATE FUNCTION vector_dims(sparsevec) RETURNS integer
    AS 'MODULE_PATHNAME', 'sparsevec_vector_dims' LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;
```

**函数已经存在 → `ERROR: function "vector_dims" already exists`，
整个升级事务回滚。**

**这不是 pgvector 的 bug，是开发期的正常状态在提醒你「这个版本还没发布」。**
0.9.0 正式发布时，`f37c13f` 那样的版本提升提交会把 `default_version`
改成 `0.9.0`，那时候这个错位就消失了。

**运维上怎么躲开**：升级前先查版本号。

```sql
SELECT extversion FROM pg_extension WHERE extname = 'vector';
```

如果这个值和你手上的包对不上，**先别跑 `ALTER EXTENSION UPDATE`**——
大概率你装的是开发版。

## 10.3 0.8.7 → 0.9.0 的升级脚本只有 7 行

整个升级脚本（`sql/vector--0.8.7--0.9.0.sql`）：

```sql
-- complain if script is sourced in psql, rather than via CREATE EXTENSION
\echo Use "ALTER EXTENSION vector UPDATE TO '0.9.0'" to load this file. \quit

CREATE FUNCTION vector_dims(sparsevec) RETURNS integer
    AS 'MODULE_PATHNAME', 'sparsevec_vector_dims' LANGUAGE C IMMUTABLE STRICT PARALLEL SAFE;

COMMENT ON FUNCTION vector_dims(sparsevec) IS 'number of dimensions';
```

**7 行，只加一个函数。**

这说明 **0.8.7 → 0.9.0 的 SQL 表面变化只有这一处**。
其余 146 个提交全是 C 代码、测试和文档。

### 对比 0.8.6 → 0.8.7

那个脚本是 296 行，**但全是 `COMMENT ON`**：

```sql
COMMENT ON FUNCTION vector_in(cstring, oid, integer) IS 'I/O';
COMMENT ON FUNCTION vector_out(vector) IS 'I/O';
...
COMMENT ON OPERATOR < (vector, vector) IS 'less than';
...
```

原因在 0.8.7 的开发期提交 `29af652` / `c5eee38` / `34b831e` / `5db88ca`
——分别是「给类型加注释」「给函数加注释」「给聚合加注释」「给算子加注释」。

**0.8.7 之前，pgvector 的 SQL 对象全都没有 `COMMENT`。**
0.8.7 一次性补齐了，所以升级脚本里要把这些注释重新打一遍
（否则老库升上来还是没有注释）。

**这就是升级脚本的两种典型内容**：

| 类型 | 例子 |
| --- | --- |
| 新增对象 | `CREATE FUNCTION vector_dims(sparsevec)` |
| 补注释 | `COMMENT ON FUNCTION vector_in(...) IS 'I/O'` |

**前者会改结构，后者只改元数据。**
后者不涉及磁盘上的索引，所以**不会让索引失效**。

## 10.4 但 0.9.0 的 SQL 表面变了不止这些

升级脚本只有 7 行，**不等于**「0.9.0 对使用者没有可见变化」。
C 代码那 146 个提交里，有几个直接改变了 SQL 层的观感。

### `EXPLAIN (SETTINGS)` 能看到搜索参数了

提交 `ee1466a`（*Added search parameters to EXPLAIN*）给六个 GUC 加了
`GUC_EXPLAIN` 标志：

```c
	DefineCustomIntVariable("ivfflat.probes", "Sets the number of probes",
							"Valid range is 1..lists.", &ivfflat_probes,
							IVFFLAT_DEFAULT_PROBES, IVFFLAT_MIN_LISTS, IVFFLAT_MAX_LISTS, PGC_USERSET, GUC_EXPLAIN, NULL, NULL, NULL);
```

改之前那一列是 `0`，改之后是 `GUC_EXPLAIN`（`src/ivfflat.c:54-56`）。

**`GUC_EXPLAIN` 的作用**：让这个参数出现在 `EXPLAIN (SETTINGS)` 的输出里。
PG 14 加的 `EXPLAIN (SETTINGS)` 之前不会显示 pgvector 的任何参数。

**运维价值很高**：以前要确认「这次查询到底用的什么 `ef_search`」，
只能去翻 `pg_settings`；现在 `EXPLAIN (SETTINGS)` 直接列出来。

HNSW 侧同样改了四个（`src/hnsw.c:101-120`）：
`hnsw.ef_search`、`hnsw.iterative_scan`、`hnsw.max_scan_tuples`、
`hnsw.scan_mem_multiplier`。

### 错误信息带上了类型名和提示

两个提交把建索引时报的错变得可操作。

提交 `3d4967a`（*Added type name to error message*）——
错误里现在有类型名（`src/ivfbuild.c:363-367`）：

```c
		ereport(ERROR,
				(errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
				 errmsg("%s column cannot have more than %d dimensions for ivfflat index", buildstate->typeInfo->typeName, buildstate->typeInfo->maxDimensions),
				 (hint != NULL ? errhint("%s", hint) : 0)));
```

报出来是 `vector column cannot have more than 2000 dimensions for ivfflat index`，
而不是一句没头没尾的「column cannot have more than 2000 dimensions」。

提交 `bbf91bf`（*Added hint to max dimensions error*）加了提示（`src/ivfbuild.c:354-361`）：

```c
		if (buildstate->dimensions <= IVFFLAT_MAX_DIM * 2)
			hint = "Use halfvec or binary quantization.";
		else if (buildstate->dimensions <= IVFFLAT_MAX_DIM * 32)
			hint = "Use binary quantization if possible.";
```

**报错直接告诉你下一步该干什么**：维度超了 2000 但没超 4000 就建议用
`halfvec`，超了 4000 但没超 64000 就建议用二值量化。

### 启动成本估算修正

提交 `3f4f1be`（*Preserve query vector evaluation cost in index startup estimates*，
issue #1080）改了一行：

```c
-	costs.indexStartupCost = costs.indexTotalCost * ratio;
+	costs.indexStartupCost += (costs.indexTotalCost - costs.indexStartupCost) * ratio;
```

**改之前**启动成本被**整个替换**成 `indexTotalCost × ratio`，
计算查询向量的代价被丢掉了。
**改之后**是在原有启动成本上按比例放大，把求值成本保住了。

影响：**查询向量很贵的时候（比如子查询、函数计算出来的向量），
改之前规划器会低估索引扫描的启动成本**，可能选错计划。
这个改动让 IVFFlat 和 HNSW 在这类查询上更保守。

### `amvalidate` 加强

0.9.0 有一串提交在加强 `amvalidate`（`30ba0cf`、`1daf049`、`6a0bcc3`、
`cbcf355`、`f0252a0`）——**建索引时对 opclass 的合法性检查更严了**。

`amvalidate` 是 PostgreSQL 在创建索引时调用的钩子，
用来确认「这个 opclass 配这个访问方法是不是合法」
（L2 拆过它的签名）。

**加强的结果**：以前能建出来、后来发现不对的索引，现在建的时候就报错。

### 异步 I/O 与 vacuum 进度

| 提交 | 内容 |
| --- | --- |
| `ddcee82` | HNSW 索引的异步 I/O（解决 issue #906、#1020） |
| `d34e9d1` / `e962acc` | IVFFlat 索引的异步 I/O（后者限 PG 17） |
| `59962f9` / `cfbc0e4` | HNSW / IVFFlat 的 vacuum 进度上报 |

**PG 17+ 有 `io_method = 'io_uring'`**——异步 I/O 能让随机读走 io_uring，
而不是每个 buffer 一次 `pread`。对 HNSW 这种随机访问多的索引收益明显。

**vacuum 进度**让 `pg_stat_progress_vacuum` 能显示索引回收的进度
（HNSW 的 vacuum  notoriously 慢，之前是黑盒）。

### NaN 排序修复

`c38f1ce`（*Fixed NaN ordering for HNSW index scans*）和
`a6b4762`（*Fixed NaN ordering for IVFFlat index scans*）
修了 NaN 参与距离比较时的排序问题。

**NaN 在 C 里跟任何数比较都返回 false**，所以排序行为是未定义的。
向量里出现 NaN（上游数据脏了）会让结果顺序错乱。
修完之后 NaN 被排到一端，行为可预期。

## 10.5 什么时候需要重建索引

### 跨版本升级：不需要

**pgvector 从未改变过索引的磁盘格式版本号。**

`src/hnsw.h:52`：

```c
#define HNSW_VERSION	1
```

`src/ivfflat.h:52`：

```c
#define IVFFLAT_VERSION	1
```

从 HNSW 诞生的 0.5.0 到现在，这两个常量一直是 1：

| 版本 | `HNSW_VERSION` |
| --- | --- |
| v0.5.0 | 1 |
| v0.6.0 | 1 |
| v0.7.0 | 1 |
| v0.8.0 | 1 |
| v0.8.7 | 1 |
| HEAD（0.9.0-dev） | 1 |

**结论：升级 pgvector 不需要 `REINDEX`。**
0.8.7 → 0.9.0 只有 C 代码变化，磁盘上的索引照样能用。

**唯一的例外**是那些改了**索引内容语义**的提交——
比如 `255bbf7`（*Fixed insert page logic for IVFFlat vacuuming*）
改了 `insertPage` 的维护逻辑。这种修复**不需要重建**，
因为老索引的 `insertPage` 指向的页仍然有效，修复只是让后续的更新不再出错。

### 改建索引参数：需要

**reloption 是建索引时定死的**：

| 索引 | reloption | 源码 |
| --- | --- | --- |
| IVFFlat | `lists` | `src/ivfflat.c:51-52` |
| HNSW | `m`、`ef_construction` | `src/hnsw.c:97-100` |

```c
	add_int_reloption(ivfflat_relopt_kind, "lists", "Number of inverted lists",
					  IVFFLAT_DEFAULT_LISTS, IVFFLAT_MIN_LISTS, IVFFLAT_MAX_LISTS, AccessExclusiveLock);
```

**改 `lists` 不是改个配置那么简单**——列表数写在元页里
（`IvfflatMetaPageData.lists`，L4 讲过），数据是按当时的列表数分桶的。
把 `lists` 从 100 改成 200，**已有的分桶全都不对了**。

**HNSW 的 `m` 同理**——邻接元组的大小是 `(level + 2) × m` 个 TID，
`m` 变了元组大小就变了。

**正确做法是重建**：

```sql
REINDEX INDEX CONCURRENTLY my_index;
```

**`ALTER INDEX ... SET (lists = 200)` 这条路走不通**——
`ALTER INDEX SET` 只改 `pg_index.reloptions`，
不会重排磁盘上的数据，索引会静默损坏。

**`REINDEX INDEX CONCURRENTLY` 的代价**：它等价于
`CREATE INDEX` + 原子替换，**要重新扫全表**。
大表上这是一次完整的建索引开销。

### `REINDEX` 还能加速 vacuum

pgvector 的 README 给了一条实用建议（`README.md:748-755`）：

> Vacuuming can take a while for HNSW indexes. Speed it up by reindexing first.

```sql
REINDEX INDEX CONCURRENTLY index_name;
VACUUM table_name;
```

**为什么重建能让 vacuum 变快**：HNSW 的 vacuum 要逐层修复图，
图里死链越多修得越慢。重建出来的图是干净的，vacuum 几乎无事可做。

## 10.6 reloption 与 GUC 的分工

两类参数，**生效时机完全不同**：

| | reloption | GUC |
| --- | --- | --- |
| 写在哪 | `CREATE INDEX ... WITH (...)` | `SET` / `postgresql.conf` |
| 例子 | `lists`、`m`、`ef_construction` | `ivfflat.probes`、`hnsw.ef_search` |
| 什么时候定 | **建索引时** | **查询时** |
| 改了要重建吗 | **要** | 不用，立即生效 |
| 影响什么 | 索引的**物理结构** | 查询的**搜索行为** |

**这条分界线很重要**：

- `lists` 决定向量被分成多少桶 → 桶的边界写死在磁盘上 → 改它要重建；
- `probes` 决定这次查询去看几个桶 → 每次查询现算 → 改它立即生效。

同理：

- `m` 决定每个点连几条边 → 邻接元组的大小 → 改它要重建；
- `ef_search` 决定搜索时的候选集大小 → 每次查询现算 → 改它立即生效。

**运维上的常见误用**是把 `ef_search` 当成索引参数去 `ALTER INDEX`——
它是 GUC，该用 `SET`。

## 10.7 生产环境的动作清单

### 安装

```sql
CREATE EXTENSION vector;
```

**先确认版本**：

```sql
SELECT extversion FROM pg_extension WHERE extname = 'vector';
```

### 升级

```sql
-- 先装新版本的 .so 和 .sql 文件，再在每个数据库里跑
ALTER EXTENSION vector UPDATE;
```

**顺序不能反**：先跑 `ALTER EXTENSION UPDATE` 再换 `.so`，
升级脚本里 `CREATE FUNCTION` 会去连**新函数符号**（比如
`sparsevec_vector_dims`），旧 `.so` 里没有这个符号 → 加载失败。

**升级后不需要 `REINDEX`**（格式版本号没变）。

### 重建索引

**只在两种情况下重建**：

1. 改了 `lists` / `m` / `ef_construction`；
2. vacuum 太慢，先重建再 vacuum。

```sql
REINDEX INDEX CONCURRENTLY my_index;
```

**用 `CONCURRENTLY`**——它不阻塞写入，代价是不能在事务里跑。

### 清理

```sql
VACUUM my_table;
```

HNSW 的 vacuum 可能很慢，IVFFlat 的快得多——
因为 IVFFlat 没有图要修（L4 讲过：它只删条目、回收空洞）。

### 监控

```sql
EXPLAIN (ANALYZE, BUFFERS) SELECT * FROM items ORDER BY embedding <-> '[3,1,2]' LIMIT 5;
```

**0.9.0 起还能直接看搜索参数**：

```sql
EXPLAIN (SETTINGS) SELECT * FROM items ORDER BY embedding <-> '[3,1,2]' LIMIT 5;
```

输出里会列出 `ivfflat.probes`、`hnsw.ef_search` 等当前值。

## 10.8 升级前后该查什么

**升级前**：

```sql
-- 1. 现在的版本
SELECT extversion FROM pg_extension WHERE extname = 'vector';

-- 2. 有哪些索引，用的什么 opclass 和参数
SELECT indexrelid::regclass, reloptions FROM pg_index WHERE ...;

-- 3. 有没有非默认的搜索参数
SELECT name, setting FROM pg_settings WHERE name LIKE 'hnsw.%' OR name LIKE 'ivfflat.%';
```

**升级后**：

```sql
-- 1. 版本对上了吗
SELECT extversion FROM pg_extension WHERE extname = 'vector';

-- 2. 索引还能用吗（跑一次典型的 ANN 查询，看 EXPLAIN 里有没有走索引）
-- 3. 结果对吗（升级前后各跑一次同样的查询，比对结果集）
```

**第 3 条尤其重要**：0.9.0 修了 NaN 排序——
**如果你的向量里有 NaN，升级前后的结果顺序可能不一样**（升级后的更正确）。
这不是回归，是修复。

## 10.9 本文回答了什么

- 43 个升级脚本构成一条**相邻版本**的链，PostgreSQL 自动找路径；
- 每个脚本开头都有 `\echo ... \quit` 护栏，**不能直接 `psql -f`**；
- **`sql/vector.sql` 在开发期是「下一个发布版」的脚本**，
  `default_version` 只在发布提交里改；
- 因此 HEAD 上存在**版本号说 0.8.7、内容却是 0.9.0** 的错位，
  此时 `ALTER EXTENSION ... UPDATE TO '0.9.0'` 会因「function already exists」失败；
- `vector--0.8.7--0.9.0.sql` 只有 7 行，因为 0.9.0 的 SQL 变化只有一个函数；
- `vector--0.8.6--0.8.7.sql` 有 296 行但全是 `COMMENT ON`——
  0.8.7 一次性给所有 SQL 对象补了注释；
- 但 0.9.0 的**可见**变化不止升级脚本：`EXPLAIN (SETTINGS)` 能看到搜索参数、
  错误信息带类型名与提示、启动成本估算保留查询向量求值代价、
  `amvalidate` 更严、异步 I/O、vacuum 进度、NaN 排序修复；
- **`HNSW_VERSION` / `IVFFLAT_VERSION` 一直是 1**，
  所以**升级不需要 `REINDEX`**；
- 需要重建的是**改了 `lists` / `m` / `ef_construction`** 的时候，
  而且 `ALTER INDEX ... SET` 那条路会静默损坏索引；
- reloption 改**物理结构**（要重建），GUC 改**搜索行为**（立即生效）；
- 升级顺序是**先换 `.so`，再跑 `ALTER EXTENSION UPDATE`**。

## 引用

本文涉及的脚本、提交与常量，均取自 pgvector 源码
（`/Users/growduduan/cwork/pgvector`，`git describe` = `v0.8.7-147-g11d2b80`，
HEAD = `11d2b80`，核对时间：2026-12-04）：

| 事实 | 出处 |
| --- | --- |
| 43 个升级脚本构成相邻版本的链 | `sql/vector--*.sql` |
| 升级脚本的 `\echo` 护栏 | `sql/vector--0.8.7--0.9.0.sql:1-2` |
| 0.9.0 升级脚本只有 7 行 | `sql/vector--0.8.7--0.9.0.sql` |
| `default_version = '0.8.7'` | `vector.control` |
| `EXTVERSION = 0.8.7` | `Makefile:2` |
| `sql/vector.sql` 已有 0.9.0 的 `vector_dims(sparsevec)` | `sql/vector.sql:975-977` |
| base 脚本与升级脚本同步累积、版本号到发布才改 | 提交 `29af652`（2026-08-07）与 `f37c13f`（2026-10-01） |
| 0.8.6→0.8.7 的升级脚本全是 `COMMENT ON` | `sql/vector--0.8.6--0.8.7.sql` |
| `GUC_EXPLAIN` 加在六个搜索参数上 | 提交 `ee1466a`；`src/ivfflat.c:54-65`、`src/hnsw.c:101-120` |
| 错误信息带类型名 | 提交 `3d4967a`；`src/ivfbuild.c:363-367` |
| 超维度的提示文案 | 提交 `bbf91bf`；`src/ivfbuild.c:354-361` |
| 启动成本保留查询向量求值代价 | 提交 `3f4f1be`；`src/ivfflat.c:148` |
| `amvalidate` 加强 | 提交 `30ba0cf`、`1daf049`、`6a0bcc3`、`cbcf355`、`f0252a0` |
| 异步 I/O 与 vacuum 进度 | 提交 `ddcee82`、`d34e9d1`、`e962acc`、`59962f9`、`cfbc0e4` |
| NaN 排序修复 | 提交 `c38f1ce`、`a6b4762` |
| `HNSW_VERSION` / `IVFFLAT_VERSION` 一直是 1 | `src/hnsw.h:52`、`src/ivfflat.h:52` |
| reloption 的定义 | `src/ivfflat.c:51-52`、`src/hnsw.c:97-100` |
| `README` 建议先重建再 vacuum | `README.md:748-755` |
| `README` 的升级说明 | `README.md:1276-1288` |
