---
title: "eBPF 源码内核"
description: "eBPF 源码内核：从 bpf() 系统调用、verifier 与 JIT 的加载三道闸，到 DeepFlow 探针的真实钩子与数据通路。"
cascade:
  categories:
    - eBPF 源码内核
tags:
  - eBPF 源码内核
---

# eBPF 源码内核

eBPF 源码内核：从 bpf() 系统调用、verifier 与 JIT 的加载三道闸，到 DeepFlow 探针的真实钩子与数据通路。

这条线讲的是**源码**：一段 BPF 字节码凭什么能被内核放进去执行、
一个工业级探针在内核里挂了哪些钩子、数据怎么从内核送到用户态。

内核机制侧的锚点在 [Linux 源码](../linux-kernel/_index.md) 合集的
[第 30 篇](../linux-kernel/L13-network-datapath/learning-path/30-eBPF与XDP-内核可编程数据面.md)。

`bpf()` 系统调用、verifier、JIT、maps、XDP/tc/kprobe 挂载点都在内核树上讲过。

这条线站在它的肩膀上，按 **DeepFlow 的探针实现**逐层拆——不讲怎么用工具，
讲**它为什么长成这样**。

> **本线的版本坐标**：所有行号锚定 `/work/ai/cwork/deepflow`，
> `git describe` = `v7.2.4-7-gaaa3feb8c`。DeepFlow 更新很快，
> 行号漂移了以对应符号的搜索结果为准。

## 系列

- [环境与起步](./L1-getting-started/_index.md) —— 先把这棵子树编译起来，把 kernel 与 user 两层的代码地图画清楚
- [用户态运行时](./L2-runtime/_index.md) —— tracer 的装载-挂载-读取生命周期与控制通道

每个系列的章都是**策展章**：一条主线、一个真实问题，**每一段都给出
DeepFlow 源码里的函数名与文件行号**，读完能直接跳到代码里对应的地方。

## 本系列文章

- [eBPF 与 XDP：内核可编程数据面](../linux-kernel/L13-network-datapath/learning-path/30-eBPF与XDP-内核可编程数据面.md) —— 内核机制锚点，收在 Linux 源码合集
- [编译与代码地图](./L1-getting-started/learning-path/01-编译与代码地图.md) —— 起步文
