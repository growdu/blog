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

从 CPU 编程转向 GPU 编程：并行思维的三次转向、写第一个 CUDA kernel、性能分析与算子调优、训练并行与显存优化、推理优化与调度、集群通信与算力调度。

这条线讲的是**底层**：怎么让模型跑在 GPU 上、跑得快、跑得省、跑得稳。

「大模型开发」那条线讲的是**工程** —— 怎么把模型接进系统、做成能上线的服务。
这条线讲的是那条线的**地基**：vLLM 为什么快、SGLang 为什么快、
为什么一张 24 GB 卡能塞下 7B 模型 —— 这些问题的答案都在这儿。

**这条线对应四类 AI 岗位里的三类**：推理优化与算子、训练框架与分布式训练、
AI Infra 与平台。应用开发岗用不到这么深，但至少要懂第一阶段 ——
知道自己的代码跑在 GPU 上时，为什么会慢。

## 阶段

- [GPU 编程入门：从 CPU 到 GPU](./L1-cpu-to-gpu/_index.md) —— 执行模型、内存模型、编程模型的三次转向
- [写你的第一个 CUDA kernel](./L2-cuda-kernel/_index.md) —— 从向量加到分块归约
- [性能分析与算子调优](./L3-perf-tuning/_index.md) —— 用 ncu 说清「慢在哪」，然后改它
- [训练并行与显存优化](./L4-training-parallel/_index.md) —— DP/TP/PP、ZeRO/FSDP、显存账
- [推理优化与调度](./L5-inference-serving/_index.md) —— KV cache、连续批处理、量化、PD 分离
- [集群通信与算力调度](./L6-cluster-scheduling/_index.md) —— NCCL 集合通信、K8s 与 GPU Operator

## 本系列文章

每个阶段**至少两篇**：**起步文**讲清这一层是什么、怎么用；**进阶文**讲这一层在生产里会
遇到什么、以及拿什么抓手解决；**深挖文**钻进某一处最硬的骨头，把它拆到能自己动手写。

当前六个阶段都有**起步文**打底；L1 / L2 另有**进阶文**，L3 / L4 / L5 / L6 另有**深挖文**。
后面的**进阶文**与更多**深挖文**按同样的读法补齐。

### L1 GPU 编程入门：从 CPU 到 GPU

- [从 CPU 到 GPU：并行思维的三次转向](./L1-cpu-to-gpu/cpu-to-gpu-paradigm/index.md) —— 起步文
- [主机与设备之间的数据搬运：为什么你的 kernel 在等 PCIe](./L1-cpu-to-gpu/host-device-transfer-overlap/index.md) —— 进阶文

### L2 写你的第一个 CUDA kernel

- [写你的第一个 CUDA kernel：从向量加到分块归约](./L2-cuda-kernel/first-cuda-kernel/index.md) —— 起步文
- [把一个 kernel 写对：精度、竞态、占用率与调试清单](./L2-cuda-kernel/kernel-correctness-and-debugging/index.md) —— 进阶文

### L3 性能分析与算子调优

- [性能分析与算子调优：先说清慢在哪，再动手](./L3-perf-tuning/perf-analysis-and-kernel-tuning/index.md) —— 起步文
- [矩阵乘的三代优化：从一行代码到打满 Tensor Core](./L3-perf-tuning/matmul-optimization-tiles-and-tensor-cores/index.md) —— 深挖文

### L4 训练并行与显存优化

- [训练并行与显存优化：把一张卡放不下的模型，切给多张卡](./L4-training-parallel/training-parallelism-and-memory/index.md) —— 起步文
- [流水线并行的气泡账：从 1F1B 到零气泡与 DualPipe](./L4-training-parallel/pipeline-bubble-and-scheduling/index.md) —— 深挖文
- [并行网格怎么排：TP / PP / DP / EP 四个度各占哪一维](./L4-training-parallel/device-mesh-tp-pp-dp/index.md) —— 深挖文

### L5 推理优化与调度

- [推理优化与调度：让模型答得快、答得起](./L5-inference-serving/inference-optimization-and-scheduling/index.md) —— 起步文
- [FlashAttention 与 PagedAttention 深入：把显存账算平的两把刀](./L5-inference-serving/flashattention-and-pagedattention/index.md) —— 深挖文

### L6 集群通信与算力调度

- [集群通信与算力调度：多卡、多机、多集群](./L6-cluster-scheduling/cluster-communication-and-scheduling/index.md) —— 起步文
- [GPU 集群的落地手册：通信调优、故障排查与容量规划](./L6-cluster-scheduling/gpu-cluster-operations-runbook/index.md) —— 深挖文
