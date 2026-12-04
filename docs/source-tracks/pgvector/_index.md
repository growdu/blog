---
title: "pgvector 源码内核"
description: "pgvector 源码内核：从四种向量类型的内存布局，到 HNSW 的分层图与 IVFFlat 的倒排，每一段都给出 pgvector 0.8.7 真实代码里的函数名与行号。"
cascade:
  categories:
    - pgvector 源码内核
tags:
  - pgvector 源码内核
---

# pgvector 源码内核

pgvector 源码内核：从四种向量类型的内存布局，到 HNSW 的分层图与 IVFFlat 的倒排，
每一段都给出 pgvector 0.8.7 真实代码里的函数名与行号。

这条线讲的是**源码**：pgvector 的每一层到底在做什么、为什么这么设计、性能损耗落在哪。

和站上另一条 [PostgreSQL 源码内核](../postgresql/_index.md) 赛道**分工不同**：
那条线讲的是**数据库内核**（存储引擎、MVCC、执行器、索引的通用框架）；
这条线讲的是**一个扩展**——它的类型怎么定义、距离怎么算、两种 ANN 索引怎么建。

也和自己那篇 [pgvector 深度解析：从 ANN 索引到 RAG 时代的向量数据库核心][pgvector-usage]
**分工不同**：那篇是**用法与选型**（怎么建表、怎么选 HNSW 还是 IVFFlat、
怎么接 LangChain），这篇是**源码内核**（那篇里「HNSW 是分层图」这句话，
在这篇里会变成具体的结构体、具体的插入算法、具体的搜索栈）。

[pgvector-usage]: ../postgresql/L8-extensions-perf/pgvector-deep-dive/index.md

> **背景篇在 L6**：这条线按「pgvector 内部怎么实现」组织，
> 但每个实现决定背后都有一个「为什么不复用现成的」的取舍。
> [PostgreSQL 的索引框架为什么接不住向量检索](./L6-why-postgres-falls-short/postgres-index-framework/index.md)
> 交代这个起点——读 L1 之前扫一遍，或者读完全线之后回头看，都有收获。

> **本线的版本坐标**：所有行号锚定 `/Users/growduduan/cwork/pgvector`，
> `git describe` = `v0.8.7-147-g11d2b80`，HEAD = `11d2b80`
> （"Switched to IvfflatCheckNorm"）。
> `vector.control` 的 `default_version` 是 `0.8.7`；0.9.0 处于 unreleased 状态，
> 它的改动（异步 I/O、索引 vacuum 进度、sparsevec 的 `vector_dims`、AVX-512F/F16C/SVE2 性能）
> 在 L5 会单独讲。
>
> **但不要拿它去对 0.8.x 之前的文章** —— 那时还没有 `sparsevec`，
> `halfvec` 的 SIMD 路径也是另一套。

## 阶段

- [类型与距离](./L1-types-and-distance/_index.md) —— 四种向量类型各自躺在什么字节上，四种距离算子怎么算
- [索引骨架与类型适配](./L2-index-framework/_index.md) —— 两张适配表怎么把四种类型接到两种索引上
- [HNSW 分层图](./L3-hnsw/_index.md) —— 怎么把向量连成图，怎么在图上找最近的邻居
- [IVFFlat 倒排](./L4-ivfflat/_index.md) —— 怎么把向量分桶存起来，怎么挑桶去扫
- [SQL 表面与运维](./L5-sql-surface/_index.md) —— 往数据库里注册了什么，扩展怎么升级
- [为什么 PostgreSQL 不够](./L6-why-postgres-falls-short/_index.md) —— 在 pgvector 之前，PostgreSQL 自己站在哪里
- [落地与调优](./L7-deployment-and-tuning/_index.md) —— 一条链路怎么搭起来，召回率与延迟怎么量怎么调

每个阶段的章都是**源码深挖文**：一条主线、一个真实问题，**每一段都给出
pgvector 0.8.7 源码里的函数名与文件行号**，读完能直接跳到代码里对应的地方。

## 本系列文章

### L1 类型与距离

- [四种向量类型的内存布局：vector、halfvec、bit 与 sparsevec](./L1-types-and-distance/vector-type-memory-layout/index.md) —— 起步文
- [距离算子与 SIMD 分派：L2、内积、余弦与 L1 是怎么算出来的](./L1-types-and-distance/distance-operators-and-simd/index.md) —— 进阶文

### L2 索引骨架与类型适配

- [类型适配表：HnswTypeInfo 与 IvfflatTypeInfo](./L2-index-framework/type-adaptation-tables/index.md) —— 起步文
- [索引访问方法：pgvector 怎么把自己挂进 PostgreSQL 的索引框架](./L2-index-framework/index-access-methods/index.md) —— 进阶文

### L3 HNSW 分层图

- [HNSW 的图结构与插入：一个元素怎么变成图上的一个点](./L3-hnsw/graph-structure-and-insert/index.md) —— 起步文
- [搜索、迭代扫描与 vacuum：一次 ORDER BY 查询怎么走完这张图](./L3-hnsw/search-and-maintenance/index.md) —— 进阶文

### L4 IVFFlat 倒排

- [IVFFlat 的构建：采样、k-means 选质心与列表分配](./L4-ivfflat/kmeans-and-list-layout/index.md) —— 起步文
- [扫描、插入与 vacuum：这些列表怎么被读和写](./L4-ivfflat/scan-and-maintenance/index.md) —— 进阶文

### L5 SQL 表面与运维

- [SQL 表面：pgvector 往数据库里注册了什么](./L5-sql-surface/sql-registration/index.md) —— 起步文
- [升级与运维：43 个脚本、版本号陷阱与重建索引](./L5-sql-surface/upgrade-and-operations/index.md) —— 进阶文

### L6 为什么 PostgreSQL 不够

- [PostgreSQL 的索引框架为什么接不住向量检索](./L6-why-postgres-falls-short/postgres-index-framework/index.md) —— 起步文
- [pgvector 为什么必须自己写一个索引访问方法](./L6-why-postgres-falls-short/the-price-of-a-new-am/index.md) —— 进阶文

### L7 落地与调优

- [从建表到监控：一条向量检索链路的落地](./L7-deployment-and-tuning/pipeline-from-table-to-monitor/index.md) —— 起步文
- [召回率与延迟怎么量怎么调](./L7-deployment-and-tuning/measuring-and-tuning-recall/index.md) —— 进阶文

## 这条线的读法

pgvector 的源码有两个特点，读者一开始容易不适应：

1. **类型系统与算法是分开的**。`vector.c` / `halfvec.c` / `sparsevec.c`
   负责「怎么存、怎么算」；`hnsw.c` / `ivfflat.c` 负责「怎么建索引」。
   中间靠 `HnswTypeInfo` / `IvfflatTypeInfo` 两张表对接——
   这两张表是整条线的枢纽，L2 会专门拆它。

2. **SIMD 分派比算法本身还复杂**。同一份距离算法有三套实现
   （纯 C、F16C/SVE、AVX-512），靠 `target_clones` 与函数指针两套机制切换。
   L1 会把这一层拆开——因为它决定了你的 CPU 换代时能不能自动吃到新指令集。

所以这条线的顺序是：**先字节、再算子、再骨架、再算法、再表面，回头看起点，最后落到地上**。
L1 把字节和算子讲完，L2 把两张适配表讲完，
L3 / L4 分别拆 HNSW 和 IVFFlat 的内部算法，L5 收在 SQL 表面与运维，
L6 退回去讲「在 pgvector 之前，PostgreSQL 自己站在哪里」，
L7 站到外面，看一条真实的链路怎么搭起来、怎么调好。
