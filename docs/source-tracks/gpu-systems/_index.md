---
title: "算力与系统 · GPU 编程"
description: "从 CPU 编程转向 GPU 编程：并行思维的三次转向、写第一个 CUDA kernel、性能分析与算子调优、训练并行与显存优化、推理优化与调度、集群通信与算力调度。"
cascade:
  categories:
    - 算力与系统 · GPU 编程
tags:
  - 算力与系统 · GPU 编程
---

# 算力与系统 · GPU 编程

第一次写 CUDA，按 L1 → L2 → L3 学会拆循环、验结果、找瓶颈。已有项目可以直接看 L4 训练显存、L5 推理延迟或 L6 集群排障。

## 按问题选读

<!-- 这一段用引用块而不是列表：检查器把合集 _index.md 里的列表项 / 表格行当作
     跨系列阅读序的章节表（natural_successor 的第一层真相源，SEQ-01/02 据此
     判「下一篇」）。下面是按问题索引、不是阅读序——做成列表会把 L1 的进阶文
     排进 L3 文之间。阅读序在「全部文章」一节。 -->

> **第一次写 CUDA**　[CPU 循环怎么拆给线程？](L1-cpu-to-gpu/cpu-to-gpu-paradigm/index.md) → [怎样跑通向量加？](L2-cuda-kernel/first-cuda-kernel/index.md) → [结果偶尔算错怎么办？](L2-cuda-kernel/kernel-correctness-and-debugging/index.md)
>
> **程序跑得慢**　[怎么找到最耗时的算子？](L3-perf-tuning/perf-analysis-and-kernel-tuning/index.md) → [拷贝能和计算重叠吗？](L1-cpu-to-gpu/host-device-transfer-overlap/index.md) → [分块为什么能加速矩阵乘？](L3-perf-tuning/matmul-optimization-tiles-and-tensor-cores/index.md)
>
> **训练和推理**　[训练显存花在哪？](L4-training-parallel/training-parallelism-and-memory/index.md) → [首字慢还是逐字慢？](L5-inference-serving/inference-optimization-and-scheduling/index.md)
>
> **集群排障**　[训练卡住先查什么？](L6-cluster-scheduling/gpu-cluster-operations-runbook/index.md) → [GPU 在等哪一段数据？](L6-cluster-scheduling/gpudirect-rdma-and-data-pipeline/index.md)

## 全部文章

### L1 GPU 编程入门：从 CPU 到 GPU

循环里的每次迭代能独立执行吗？先拆分线程任务，再估算数据往返 GPU 的时间。

- [CPU 循环怎么拆给线程？](L1-cpu-to-gpu/cpu-to-gpu-paradigm/index.md)
- [拷贝能和计算重叠吗？](L1-cpu-to-gpu/host-device-transfer-overlap/index.md)

### L2 写你的第一个 CUDA kernel

跑通向量加，再写分块归约。用 CPU 结果做对照，排查越界、精度误差和竞态。

- [怎样跑通向量加？](L2-cuda-kernel/first-cuda-kernel/index.md)
- [结果偶尔算错怎么办？](L2-cuda-kernel/kernel-correctness-and-debugging/index.md)

### L3 性能分析与算子调优

先用时间线定位耗时，再用矩阵乘练习分块，最后比较手写算子、DSL 和现成库。

- [怎么找到最耗时的算子？](L3-perf-tuning/perf-analysis-and-kernel-tuning/index.md)
- [分块为什么能加速矩阵乘？](L3-perf-tuning/matmul-optimization-tiles-and-tensor-cores/index.md)
- [什么时候值得手写算子？](L3-perf-tuning/dsl-and-library-kernels/index.md)

### L4 训练并行与显存优化

单卡放不下模型时，先算各项显存，再决定切分什么、怎样安排流水线和跨卡通信。

- [训练显存花在哪？](L4-training-parallel/training-parallelism-and-memory/index.md)
- [流水线为什么会空等？](L4-training-parallel/pipeline-bubble-and-scheduling/index.md)
- [多张卡怎么分组？](L4-training-parallel/device-mesh-tp-pp-dp/index.md)

### L5 推理优化与调度

首字慢还是逐字输出慢？从延迟指标定位阶段，再看批处理、注意力计算和缓存管理。

- [首字慢还是逐字慢？](L5-inference-serving/inference-optimization-and-scheduling/index.md)
- [两种 Attention 分别省了什么？](L5-inference-serving/flashattention-and-pagedattention/index.md)

### L6 集群通信与算力调度

多卡扩展后吞吐没上去？沿着通信、调度和数据输入三条线排查。

- [多卡作业怎么跑起来？](L6-cluster-scheduling/cluster-communication-and-scheduling/index.md)
- [训练卡住先查什么？](L6-cluster-scheduling/gpu-cluster-operations-runbook/index.md)
- [GPU 在等哪一段数据？](L6-cluster-scheduling/gpudirect-rdma-and-data-pipeline/index.md)
