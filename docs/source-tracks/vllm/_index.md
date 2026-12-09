---
title: "vLLM 源码内核"
description: "vLLM 源码内核：从把这棵树装起来，到一次请求怎么被调度进一个 batch、KV cache 怎么按 block 管、算子怎么落到 CUDA kernel，再到多卡并行与线上服务。"
cascade:
  categories:
    - vLLM 源码内核
tags:
  - vLLM 源码内核
---

# vLLM 源码内核

vLLM 源码内核：从把这棵树装起来，到一次请求怎么被调度进一个 batch、
KV cache 怎么按 block 管、算子怎么落到 CUDA kernel，再到多卡并行与线上服务。

这条线讲的是**源码**：vLLM 的每一层到底在做什么、为什么这么设计、性能损耗落在哪。

和站上另外两条线**分工不同**：

- [算力与系统 · GPU 编程](../gpu-systems/_index.md) 的 L5「推理优化与调度」讲的是
  **原理与取舍** —— KV cache 的账怎么算、PagedAttention 为什么省、连续批处理排的是什么；
- [大模型开发](../llm-dev/_index.md) 的 L2「模型运行时」讲的是**怎么用** ——
  起一个服务、选模型、调参数；
- 这条线是**源码内核** —— 按 vLLM 真实代码逐层拆，不讲怎么用工具，
  讲**它为什么长成这样**。

> **本线的版本坐标**：所有行号锚定 `/work/ai/cwork/vllm`，
> `git describe` = `v0.35.0rc0-219-ge9316b5bd7`，
> commit `e9316b5bd7`，2026-12-04。
>
> **这一版有个大变化**：vLLM 已经把老的 V0 引擎（`vllm/engine/llm_engine.py` +
> `vllm/core/scheduler.py` 那套）换成了 **V1 引擎** —— `vllm/v1/` 下的
> `engine/`、`core/`、`executor/`、`worker/` 才是当前的主路径。
> 网上大量文章（包括 2024 年前后写的）引的还是 V0 的类与行号，
> **在这棵树的 V1 路径里已经对不上了**。
> 这条线的所有锚点都以 `vllm/v1/` 的树为准，老路径只在讲「为什么换成 V1」时出现。

## 阶段

- [环境与起步](./L1-getting-started/_index.md) —— 先把这棵树装起来，把目录地图和 V1 架构搞清楚
- [引擎与调度](./L2-engine-scheduling/_index.md) —— 进程线程模型，以及调度器怎么把请求排进 batch
- [KV cache 与显存](./L3-kv-cache/_index.md) —— 显存账怎么算平：block 怎么管、前缀缓存与抢占怎么落
- [模型执行与算子](./L4-model-execution/_index.md) —— 权重怎么加载、attention 后端与 CUDA 算子怎么接上
- [分布式与并行](./L5-distributed/_index.md) —— 张量并行、流水线并行与多机怎么切、通信怎么省
- [服务化与调优](./L6-serving-tuning/_index.md) —— OpenAI 兼容服务怎么起，以及一次性能排查怎么分层走

每个阶段的章都是**策展章**：一条主线、一个真实问题，**每一段都给出 vLLM 源码里的
函数名与文件行号**，读完能直接跳到代码里对应的地方。

## 本系列文章

### L1 环境与起步

- [编译与代码地图](./L1-getting-started/learning-path/01-编译与代码地图.md) —— 起步文
- [一次请求的完整路径](./L1-getting-started/learning-path/02-一次请求的完整路径.md) —— 进阶文

### L2 引擎与调度

- [引擎与进程模型：LLMEngine 与 EngineCore](./L2-engine-scheduling/learning-path/03-引擎与进程模型.md) —— 起步文
- [调度器：连续批处理与分块 prefill](./L2-engine-scheduling/learning-path/04-调度器与连续批处理.md) —— 进阶文

### L3 KV cache 与显存

- [显存账与 PagedAttention：block 怎么管](./L3-kv-cache/learning-path/05-显存账与block管理.md) —— 起步文
- [前缀缓存、抢占与换出](./L3-kv-cache/learning-path/06-前缀缓存与抢占换出.md) —— 进阶文

### L4 模型执行与算子

- [模型加载与权重：loader、量化与显存映射](./L4-model-execution/learning-path/07-模型加载与权重.md) —— 起步文
- [Attention 后端与 CUDA 算子](./L4-model-execution/learning-path/08-attention后端与算子.md) —— 进阶文

### L5 分布式与并行

- [张量并行与自定义 all-reduce](./L5-distributed/learning-path/09-张量并行与通信.md) —— 起步文
- [流水线并行、多机与 KV 传输](./L5-distributed/learning-path/10-流水线并行与多机.md) —— 进阶文

### L6 服务化与调优

- [OpenAI 兼容服务：API server、tokenizer 与流式输出](./L6-serving-tuning/learning-path/11-服务化与流式输出.md) —— 起步文
- [性能调优：一次排查怎么分层走](./L6-serving-tuning/learning-path/12-性能调优与分层排查.md) —— 进阶文
