---
title: "为什么 PostgreSQL 不够"
description: "pgvector 出现之前，PostgreSQL 自己能做到哪一步：六种内置索引访问方法的能力位、GiST 的 KNN 协议为什么必然是精确的、cube 的三道天花板，以及为什么 pgvector 必须自己写一个索引访问方法。"
cascade:
  categories:
    - 为什么 PostgreSQL 不够
tags:
  - 为什么 PostgreSQL 不够
---

# 为什么 PostgreSQL 不够

pgvector 出现之前，PostgreSQL 自己能做到哪一步：六种内置索引访问方法的能力位、
GiST 的 KNN 协议为什么必然是精确的、cube 的三道天花板，
以及为什么 pgvector 必须自己写一个索引访问方法。

L1 到 L5 讲的是**pgvector 做了什么**。这一阶段往回退一步，
讲**在它之前，PostgreSQL 自己站在哪里**。

两章，一章在 PostgreSQL 侧，一章在 pgvector 侧：

- **PostgreSQL 侧**——内核给了什么（`pg_am.dat`、能力位、ORDER BY 算子目录、
  GiST 的 KNN 协议），以及没给什么（没有任何 ANN 数据结构）。
- **pgvector 侧**——为什么不复用现成的（五条替代路线各自的断点），
  以及自己写一个索引访问方法的账（回调清单、跨大版本分支、真正难的三件事）。

## 本系列文章

- [PostgreSQL 的索引框架为什么接不住向量检索](./postgres-index-framework/index.md) —— 起步文
- [pgvector 为什么必须自己写一个索引访问方法](./the-price-of-a-new-am/index.md) —— 进阶文

## 这一阶段覆盖的源码

| 文件 | 讲什么 |
| --- | --- |
| `src/include/catalog/pg_am.dat` | 六种内置索引访问方法 |
| `src/backend/access/gist/gist.c` | GiST 的能力位 |
| `src/backend/access/gist/gistget.c` | GiST 的 KNN 遍历与距离计算 |
| `src/optimizer/path/indxpath.c` | 规划器怎么匹配 ORDER BY 算子 |
| `src/backend/executor/nodeIndexscan.c` | 执行器怎么求值 ORDER BY 算子 |
| `src/include/catalog/pg_amop.dat` | 内置的 8 条 ORDER BY 算子 |
| `contrib/cube/cube--1.2.sql` | cube 的 opclass 与四个距离算子 |
| `contrib/cube/cubedata.h` | `CUBE_MAX_DIM = 100` |
| `contrib/cube/cube.c` | `cube_coord_llur` 与 `g_cube_union` |
| `contrib/earthdistance/earthdistance--1.1.sql` | 经纬度距离那套函数 |
| `contrib/pg_trgm/pg_trgm--1.1--1.2.sql` | pg_trgm 的词相似度算子 |
| `src/hnsw.c` / `src/ivfflat.c` | pgvector 交出的两张 `IndexAmRoutine` |

**版本锚点**：PostgreSQL 侧 `/Users/growduduan/cwork/postgres`，分支 `pa_decode`，
`git log -1` = `a67dadcc661`；pgvector 侧 `/Users/growduduan/cwork/pgvector`，
`git describe` = `v0.8.7-147-g11d2b80`，HEAD = `11d2b80`。

## 三条必须记住的结论

**一、PostgreSQL 内置的近邻检索只覆盖二维几何。**
`pg_amop.dat` 里登记为 ORDER BY 用途的算子一共八条，
全部涉及 `point`——而 `point` 的 `typlen` 是 16，两个 float8，没有第三个坐标。

**二、GiST 的 KNN 是精确的。**
它是最佳优先遍历，距离逐条真算，没有「已有 k 条就收工」的判断。
要用近似，算法必须由索引访问方法自己实现。

**三、ANN 数据结构不在内核里。**
PostgreSQL 提供的是**协议**（怎么把距离算子挂进索引、怎么按它排序）
和**扩展点**（`CREATE ACCESS METHOD`），不提供**算法**。
pgvector 的全部工作量在这条缝里。

## 这条线的完整读法

| 阶段 | 主题 |
| --- | --- |
| L1 | 四种类型的内存布局与距离算子 |
| L2 | 两张类型适配表与索引访问方法 |
| L3 | HNSW 的分层图 |
| L4 | IVFFlat 的倒排 |
| L5 | SQL 表面与运维 |
| L6 | 为什么 PostgreSQL 不够 |

**先字节、再算子、再骨架、再算法、再表面，最后回头看起点。**
读到这里，你不只是知道 pgvector 做了什么，
也知道它为什么非得这么做。
