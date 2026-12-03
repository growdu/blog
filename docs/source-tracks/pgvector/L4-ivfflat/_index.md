---
title: "IVFFlat 倒排"
description: "pgvector 的 IVFFlat 怎么把向量分桶存起来：元页 / 列表页 / 条目页链三块磁盘结构、k-means++ 初始化与 Elkan 三角不等式加速、k-means 与查询用的两个不同距离函数、probes 与迭代扫描、插入路径与 vacuum 回收。"
cascade:
  categories:
    - IVFFlat 倒排
tags:
  - IVFFlat 倒排
---

# IVFFlat 倒排

pgvector 的 IVFFlat 怎么把向量分桶存起来：元页 / 列表页 / 条目页链三块磁盘结构、
k-means++ 初始化与 Elkan 三角不等式加速、k-means 与查询用的两个不同距离函数、
probes 与迭代扫描、插入路径与 vacuum 回收。

L3 讲完了 **HNSW 怎么把向量连成图**，这一阶段讲 **IVFFlat 怎么把向量分桶存起来**。
两者是同一道问题的两种解法：HNSW 用图，IVFFlat 用倒排。

## 本系列文章

- [IVFFlat 的构建：采样、k-means 选质心与列表分配](./kmeans-and-list-layout/index.md) —— 起步文
- [扫描、插入与 vacuum：这些列表怎么被读和写](./scan-and-maintenance/index.md) —— 进阶文

## 这一阶段覆盖的源码

| 文件 | 行数 | 讲什么 |
| --- | --- | --- |
| `src/ivfflat.h` | 423 | 磁盘结构、support function 编号、扫描状态 |
| `src/ivfbuild.c` | 1134 | 构建主流程：采样 → 算质心 → 分配 → 装载；并行构建 |
| `src/ivfkmeans.c` | 535 | k-means++ 初始化、Elkan 迭代、质心校验 |
| `src/ivfutils.c` | 475 | 页与列表项的读写、`IvfflatUpdateList` 的并发保护 |
| `src/ivfscan.c` | 746 | 挑列表、扫条目、二叉堆与 tuplesort 的切换 |
| `src/ivfinsert.c` | 217 | 定位列表与链尾追加 |
| `src/ivfvacuum.c` | 202 | 两轮遍历回收条目空间 |

**版本锚点**：`/Users/growduduan/cwork/pgvector`，
`git describe` = `v0.8.7-147-g11d2b80`，HEAD = `11d2b80`。

## 一个容易被看反的地方

IVFFlat 的 support function 分两套：

| 编号 | 谁在用 | L2 | 内积 / 余弦 |
| --- | --- | --- | --- |
| 1 | 查询、插入定位 | 平方距离 | 负内积 |
| 3 | k-means | **非平方** L2 | **角距离** |

**k-means 用的是另一个距离函数**，因为 Elkan 的整套剪枝建立在三角不等式上，
而平方距离不满足它。详见 [第四章 7.7](./kmeans-and-list-layout/index.md)。

## 两种索引放在一起

| | HNSW | IVFFlat |
| --- | --- | --- |
| 结构 | 多层图 | 若干线性列表 |
| 召回率旋钮 | `ef_search` | `ivfflat.probes` |
| 需要预训练 | 否 | 是（k-means） |
| 插入 | 改图 | 追加到链尾 |

L3 与 L4 是同一个问题的两条路。读完之后，「该用哪个」的判断依据在
[PostgreSQL L8 的 pgvector 深度解析](../../postgresql/L8-extensions-perf/pgvector-deep-dive/index.md) 里。

## 下一阶段

L5「SQL 表面与运维」：从 `sql/vector.sql` 看 pgvector 暴露了什么——
四个距离算子、二十多个 operator class、四十几个升级脚本，
以及 `ALTER INDEX ... REINDEX`、扩展升级这类运维动作。
