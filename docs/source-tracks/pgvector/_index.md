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

每个阶段的章都是**源码深挖文**：一条主线、一个真实问题，**每一段都给出
pgvector 0.8.7 源码里的函数名与文件行号**，读完能直接跳到代码里对应的地方。

## 本系列文章

### L1 类型与距离

- [四种向量类型的内存布局：vector、halfvec、bit 与 sparsevec](./L1-types-and-distance/vector-type-memory-layout/index.md) —— 起步文
- [距离算子与 SIMD 分派：L2、内积、余弦与 L1 是怎么算出来的](./L1-types-and-distance/distance-operators-and-simd/index.md) —— 进阶文

## 这条线的读法

pgvector 的源码有两个特点，读者一开始容易不适应：

1. **类型系统与算法是分开的**。`vector.c` / `halfvec.c` / `sparsevec.c`
   负责「怎么存、怎么算」；`hnsw.c` / `ivfflat.c` 负责「怎么建索引」。
   中间靠 `HnswTypeInfo` / `IvfflatTypeInfo` 两张表对接——
   这两张表是整条线的枢纽，L2 会专门拆它。

2. **SIMD 分派比算法本身还复杂**。同一份距离算法有三套实现
   （纯 C、F16C/SVE、AVX-512），靠 `target_clones` 与函数指针两套机制切换。
   L1 会把这一层拆开——因为它决定了你的 CPU 换代时能不能自动吃到新指令集。

所以这条线的顺序是：**先字节、再算子、再骨架、再算法、最后表面**。
L1 把字节和算子讲完，L2 把两张适配表讲完，
L3 / L4 分别拆 HNSW 和 IVFFlat 的内部算法，L5 收在 SQL 表面与运维。
