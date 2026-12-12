---
title: "类型与距离"
description: "pgvector 的四种向量类型各自长什么样：vector、halfvec、bit、sparsevec 的内存布局与类型契约；四种距离算子怎么算出来的，以及 target_clones 与函数指针两套 SIMD 分派机制。"
cascade:
  categories:
    - 类型与距离
tags:
  - 类型与距离
---

# 类型与距离

pgvector 的四种向量类型各自长什么样：vector、halfvec、bit、sparsevec 的内存布局与类型契约；
四种距离算子怎么算出来的，以及 target_clones 与函数指针两套 SIMD 分派机制。

这一系列是整条线的**第 0 步**：后面三个系列讲的都是索引——HNSW 的图、IVFFlat 的倒排——
而索引要读写的正是这一系列讲的那几个字节。

## 本系列文章

- [四种向量类型的内存布局：vector、halfvec、bit 与 sparsevec](./vector-type-memory-layout/index.md) —— 起步文
- [距离算子与 SIMD 分派：L2、内积、余弦与 L1 是怎么算出来的](./distance-operators-and-simd/index.md) —— 进阶文

## 这一系列覆盖的源码

| 文件 | 行数 | 讲什么 |
| --- | --- | --- |
| `src/vector.h` | 35 | `Vector` 结构体、`VECTOR_SIZE`、维度上限 |
| `src/vector.c` | 1272 | 入参校验、文本/二进制编解码、稠密距离的 SQL 入口 |
| `src/halfvec.h` | 107 | `HalfVector` 结构体、`half` 的三种实现路径 |
| `src/halfutils.h` | 263 | IEEE 754 半精度转换的位级实现 |
| `src/halfutils.c` | 605 | 半精度距离的默认实现、F16C 与 SVE2 路径 |
| `src/bitvec.h` | 8 | 复用 PostgreSQL 原生 `VarBit` |
| `src/bitvec.c` | 70 | 位向量初始化、Hamming 与 Jaccard 的 SQL 入口 |
| `src/bitutils.c` | 306 | popcount 的分派、AVX-512 与 SVE 路径 |
| `src/sparsevec.h` | 51 | `SparseVector` 结构体、两段式布局 |
| `src/sparsevec.c` | 1154 | 稀疏向量的入参路径与三条不变量 |
| `src/sparseutils.c` | 147 | 双指针归并的距离计算 |

**版本锚点**：`/Users/growduduan/cwork/pgvector`，
`git describe` = `v0.8.7-147-g11d2b80`，HEAD = `11d2b80`。
`vector.control` 的 `default_version` 是 `0.8.7`，0.9.0 处于 unreleased 状态。

## 三个贯穿全文的约定

这一系列的源码里反复出现同样三条约定，读的时候留意：

1. **检查发生在最靠近输入的地方。** `CheckDim` / `CheckExpectedDim` /
   `CheckElement` 都在入参路径上跑，不在计算路径上跑。
2. **尺寸算术用 `add_size` / `mul_size`。** 挡住来自用户输入的整数溢出。
3. **SQLSTATE 分得细。** 数据不对是 `DATA_EXCEPTION`，
   超出资源限制是 `PROGRAM_LIMIT_EXCEEDED`——
   前者该改数据，后者该改查询。

## 下一系列

L2「索引骨架与类型适配」：这四种类型怎么被 HNSW 和 IVFFlat 两个索引访问方法接受——
`HnswTypeInfo` / `IvfflatTypeInfo` 这两张表，以及归一化标志的来龙去脉。
