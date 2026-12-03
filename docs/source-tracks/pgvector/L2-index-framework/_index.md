---
title: "索引骨架与类型适配"
description: "pgvector 怎么把四种向量类型接进同一套索引算法：HnswTypeInfo 与 IvfflatTypeInfo 两张适配表，以及 hnswhandler / ivfflathandler 两个索引访问方法入口。"
cascade:
  categories:
    - 索引骨架与类型适配
tags:
  - 索引骨架与类型适配
---

# 索引骨架与类型适配

pgvector 怎么把四种向量类型接进同一套索引算法：HnswTypeInfo 与 IvfflatTypeInfo
两张适配表，以及 hnswhandler / ivfflathandler 两个索引访问方法入口。

L1 讲完了「字节长什么样」，这一阶段讲「**这些字节怎么被索引接住**」。
这一阶段是整条线的枢纽：L3 的 HNSW 与 L4 的 IVFFlat 都从这里分叉。

## 本系列文章

- [类型适配表：HnswTypeInfo 与 IvfflatTypeInfo 怎么把四种类型接进索引](./type-adaptation-tables/index.md) —— 起步文
- [索引访问方法：hnswhandler 与 ivfflathandler 怎么把 ANN 索引接进 PostgreSQL](./index-access-methods/index.md) —— 进阶文

## 这一阶段覆盖的源码

| 文件 | 行数 | 讲什么 |
| --- | --- | --- |
| `src/hnsw.h` | 584 | `HnswTypeInfo`、索引参数常量、元页与页结构 |
| `src/hnsw.c` | 600 | `hnswhandler`、`amvalidate`、reloption 与 GUC、成本估算 |
| `src/hnswutils.c` | 1710 | 四种类型的适配表、`HnswFormIndexValue` 的归一化路径 |
| `src/ivfflat.h` | 423 | `IvfflatTypeInfo`、五个 support function 槽位、元页结构 |
| `src/ivfflat.c` | 522 | `ivfflathandler`、IVFFlat 的参数与成本估算 |
| `src/ivfutils.c` | 475 | `itemSize` / `updateCenter` / `sumCenter` 三个回调的实现 |

**版本锚点**：`/Users/growduduan/cwork/pgvector`，
`git describe` = `v0.8.7-147-g11d2b80`，HEAD = `11d2b80`。

## 这一阶段的核心问题

两种索引算法，两张适配表，四种向量类型 —— 拼在一起是这样一个矩阵：

| | `vector` | `halfvec` | `bit` | `sparsevec` |
| --- | --- | --- | --- | --- |
| HNSW | ✅ | ✅ | ✅ | ✅ |
| IVFFlat | ✅ | ✅ | ✅（仅 Hamming） | ❌ |
| 需要中心点更新 | — | — | — | 不适用 |

**矩阵里的每个格子，都是一张适配表 + 一个 opclass 决定的**。
这一阶段把这两件事的机制讲清楚，后面两阶段就不再碰类型了。

## 下一阶段

L3「HNSW 分层图」：这四种类型怎么变成一张图 —— 建图、插入、搜索、维修四件事各自怎么做。
