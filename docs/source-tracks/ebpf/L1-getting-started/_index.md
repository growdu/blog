---
title: "环境与起步"
description: "先把 DeepFlow 的 eBPF 子系统编译起来，把代码地图画清楚：kernel 与 user 两层怎么分工、七个 BPF 程序各自追踪什么、加载器怎么把字节码送进内核。"
cascade:
  categories:
    - 环境与起步
tags:
  - 环境与起步
---

# 环境与起步

先把 DeepFlow 的 eBPF 子系统编译起来，把代码地图画清楚：kernel 与 user 两层怎么分工、七个 BPF 程序各自追踪什么、加载器怎么把字节码送进内核。

这一系列是整条线的**第 0 步**。eBPF 的复杂度不在写程序，而在**两边的关系**：
内核态那几个刻意写小的程序（过 verifier、少用 helper、省周期），
和用户态那一大坨加载、符号解析、缓存、分发——分清这两层，
后面每一章才能指得准。

内核机制的前置（`bpf()` 系统调用、verifier、JIT、maps、挂载点）在
[Linux 源码合集的第 30 篇](../../linux-kernel/L13-network-datapath/learning-path/30-eBPF与XDP-内核可编程数据面.md)，
这一系列默认你已经读过它。

## 本系列文章

- [编译与代码地图](./learning-path/01-编译与代码地图.md) —— 起步文
- [Socket 追踪：从系统调用到环形缓冲](./learning-path/02-Socket追踪-从系统调用到环形缓冲.md) —— 进阶文，主程序逐钩子拆
- [语言级追踪：uprobe 与 TLS 明文](./learning-path/03-语言级追踪-uprobe与TLS明文.md) —— 进阶文，加密层之下的明文旁路
- [持续采样：火焰图数据从哪来](./learning-path/04-持续采样-火焰图数据从哪来.md) —— 进阶文，perf_event 时间驱动的第三种探针
- [文件读写追踪：I/O 事件的另一半](./learning-path/05-文件读写追踪-IO事件的另一半.md) —— 进阶文，02 章伏笔的兑现与单对象编译结构
