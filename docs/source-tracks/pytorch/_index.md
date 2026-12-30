---
title: "PyTorch 源码内核"
description: "PyTorch 源码内核：从架构地图开始，到张量与分发、autograd 引擎、CUDA 后端与显存、分布式通信、编译链路——按真实源码逐层拆，讲它为什么长成这样。"
cascade:
  categories:
    - PyTorch 源码内核
tags:
  - PyTorch 源码内核
---

# PyTorch 源码内核

PyTorch 源码内核：从架构地图开始，到张量与分发、autograd 引擎、
CUDA 后端与显存、分布式通信、编译链路——按真实源码逐层拆，
讲**它为什么长成这样**。

这条线讲的是**源码**。你在 Python 里写的每一行模型代码，
执行的都是 libtorch 的 C++：Python 只是壳，张量本体、算子分发、
反向引擎、显存分配全在壳的下面。这条线把这层打开。

和站上其他几条线**分工不同**：

- [算力与系统 · GPU 编程](../gpu-systems/_index.md) 讲它**下面**的一层：
  CUDA 怎么编程、kernel 怎么调优、显存账怎么算——原理与实践；
- [大模型开发](../llm-dev/_index.md) 讲它**上面**的工程：
  怎么把模型接进系统做成能上线的服务；
- [vLLM 源码内核](../vllm/_index.md) 讲**建在它之上的推理引擎**：
  一条请求怎么被调度进 batch；
- 这条线讲**PyTorch 本体**：同一行 `nn.Linear` 的调用，
  从 Python 到 CUDA kernel 中间每一跳发生了什么。

> **本线的版本坐标**：所有行号锚定 `/work/ai/cwork/pytorch`，
> `version.txt` = `2.17.0a0`（trunk），commit `6dfe25f39f8`，2026-12-04。
> 这是一棵活跃的开发树，行号会随上游漂移；核对引用请用同一棵树。

## 系列

- [全景与架构](./L1-overview/_index.md) —— PyTorch 是什么、站在大模型栈哪一层、仓库六大层怎么分
- [张量与分发](./L2-tensor-dispatch/_index.md) —— 一次 x + 1 怎么按能力标签找到 kernel；DispatchKeySet 的位算术与 TensorIterator
- [autograd 引擎](./L3-autograd-engine/_index.md) —— backward() 怎么执行一张计算图；依赖计数、工作线程与梯度落盘
- [CUDA 后端与显存](./L4-cuda-backend/_index.md) —— 显存只涨不跌的账本；CUDACachingAllocator 的块池、跨流事件与 OOM 口径
- [分布式 c10d](./L5-distributed/_index.md) —— 多卡怎么凑齐人；rendezvous、ProcessGroup 与 ncclAllReduce 的树内树外边界
- [torch.compile](./L6-compile/_index.md) —— 同一行 Python 的另一种调度时机；dynamo 捕获、AOTAutograd 切分与 Inductor 下沉

每个系列的章都是**策展章**：一条主线、一个真实问题，
**每一段都给出 PyTorch 源码里的函数名与文件行号**，
读完能直接跳到代码里对应的地方。

## 本系列文章

### L1 全景与架构

- [PyTorch：用途、定位与架构分层](./L1-overview/pytorch-architecture-map/index.md) —— 起步文

### L2 张量与分发

- [Dispatcher：一次 add 怎么找到它的 kernel](./L2-tensor-dispatch/dispatcher-add-journey/index.md) —— 起步文
- [TensorIterator：把不对齐的张量对齐](./L2-tensor-dispatch/tensoriterator-alignment/index.md) —— 进阶文

### L3 autograd 引擎

- [Engine：一次 backward 的完整执行](./L3-autograd-engine/engine-backward-execution/index.md) —— 起步文
- [ViewInfo：梯度怎么穿过 view 与原地修改](./L3-autograd-engine/viewinfo-version-counter/index.md) —— 进阶文

### L4 CUDA 后端与显存

- [CUDACachingAllocator：一张卡的显存账](./L4-cuda-backend/allocator-memory-ledger/index.md) —— 起步文
- [Stream：从 kernel 发射到结果就绪](./L4-cuda-backend/stream-launch-graph/index.md) —— 进阶文

### L5 分布式 c10d

- [all_reduce：一次集合通信的完整旅程](./L5-distributed/all-reduce-journey/index.md) —— 起步文
- [DDP：桶、钩子与重叠](./L5-distributed/ddp-buckets-hooks-overlay/index.md) —— 进阶文
- [张量并行与流水线并行：两种切法](./L5-distributed/tp-pp-sharding/index.md) —— 进阶文
- [FSDP：参数的三次全卡旅程](./L5-distributed/fsdp-param-journeys/index.md) —— 进阶文

### L6 torch.compile

- [torch.compile：一行装饰器的四段旅程](./L6-compile/compile-journey/index.md) —— 起步文
