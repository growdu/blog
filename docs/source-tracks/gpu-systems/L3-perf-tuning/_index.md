---
title: "性能分析与算子调优"
description: "用 ncu 说清一个 kernel 慢在哪：访存受限还是计算受限，占用率与瓶颈分析，然后按结论改。"
cascade:
  categories:
    - 性能分析与算子调优
tags:
  - 性能分析与算子调优
---

# 性能分析与算子调优

用 ncu 说清一个 kernel 慢在哪：访存受限还是计算受限，占用率与瓶颈分析，然后按结论改。


## 本系列文章

- [性能分析与算子调优：先说清慢在哪，再动手](./perf-analysis-and-kernel-tuning/index.md) —— 起步文
- [矩阵乘的三代优化：从一行代码到打满 Tensor Core](./matmul-optimization-tiles-and-tensor-cores/index.md) —— 深挖文
- [不写 CUDA 也能写 kernel：Triton、CuTe DSL 与库路线](dsl-and-library-kernels/index.md) —— 进阶文
