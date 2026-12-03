---
title: "HNSW 分层图"
description: "pgvector 的 HNSW 怎么把向量变成图：两种元组的磁盘布局、对数分布的层级分配、closer 启发式的邻居选择、论文 Algorithm 2/4/5 的搜索与插入，以及迭代扫描与 vacuum 修图。"
cascade:
  categories:
    - HNSW 分层图
tags:
  - HNSW 分层图
---

# HNSW 分层图

pgvector 的 HNSW 怎么把向量变成图：两种元组的磁盘布局、对数分布的层级分配、
closer 启发式的邻居选择、论文 Algorithm 2/4/5 的搜索与插入，以及迭代扫描与 vacuum 修图。

L2 讲完了「类型怎么被接住」，这一阶段讲 **HNSW 这一种索引的内部**。
L4 会讲 IVFFlat —— 两者是同一道问题的两种解法，放在一起看最有味道。

## 本系列文章

- [HNSW 的图结构与插入：一个元素怎么变成图上的一个点](./graph-structure-and-insert/index.md) —— 起步文
- [搜索、迭代扫描与 vacuum：一次 ORDER BY 查询怎么走完这张图](./search-and-maintenance/index.md) —— 进阶文

## 这一阶段覆盖的源码

| 文件 | 行数 | 讲什么 |
| --- | --- | --- |
| `src/hnsw.h` | 584 | 元素元组与邻接元组、候选与邻接数组、图与共享状态 |
| `src/hnswutils.c` | 1710 | `HnswSearchLayer`（Algorithm 2）、`SelectNeighbors`（Algorithm 4）、`HnswFindElementNeighbors`（Algorithm 1） |
| `src/hnswinsert.c` | 857 | 插入路径：造点 → 找邻居 → 落盘，页锁与 FSM |
| `src/hnswscan.c` | 353 | `GetScanItems`（Algorithm 5）、迭代扫描三模式 |
| `src/hnswvacuum.c` | 965 | 五遍修复：摘 TID → 修图 → 确认 → 标记删除 |
| `src/hnswbuild.c` | 1241 | 并行构建与内存构建（本阶段未展开） |

**版本锚点**：`/Users/growduduan/cwork/pgvector`，
`git describe` = `v0.8.7-147-g11d2b80`，HEAD = `11d2b80`。

## 论文的四个算法在这套代码里的位置

HNSW 论文（Malkov & Yashunin, 2018）有四个算法，pgvector 逐个对应：

| 论文 | 代码 | 干什么 |
| --- | --- | --- |
| Algorithm 1 | `HnswFindElementNeighbors` | 插入：找到邻居 |
| Algorithm 2 | `HnswSearchLayer` | 单层搜索 |
| Algorithm 4 | `SelectNeighbors` | 挑邻居（closer 启发式） |
| Algorithm 5 | `GetScanItems` | 查询：多层下降 |

**Algorithm 3（k-NN 查询）没有单独的实现**——
它是 Algorithm 2 在多层上的组合，等于 `GetScanItems`。

## 下一阶段

L4「IVFFlat 倒排」：另一种解法 —— 不建图，而是把向量聚成若干桶，
查询时探几个桶。两个算法放一起，才看得清各自的取舍。
