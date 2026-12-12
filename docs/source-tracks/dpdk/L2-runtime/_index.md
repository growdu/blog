---
title: "运行时地基"
description: "进程怎么起来、线程怎么拉起、对象池和无锁队列怎么工作：rte_eal_init 的十五步、EAL 参数体系、mempool 的 per-lcore cache，以及 26.11 那次 mempool 驱动化重构。"
cascade:
  categories:
    - 运行时地基
tags:
  - 运行时地基
---

# 运行时地基

进程怎么起来、线程怎么拉起、对象池和无锁队列怎么工作：rte_eal_init 的十五步、EAL 参数体系、mempool 的 per-lcore cache，以及 26.11 那次 mempool 驱动化重构。

这一系列是**从「能编译」到「能读懂」**的分水岭。前一章把树摊开了，
这一章把**运行时**拆开：进程入口做了什么、参数怎么变成配置、网卡怎么被找到、
线程怎么拉起来、热路径上的内存从哪来。

 DPDK 的复杂度不在协议实现，而在**怎么在用户态接管一台机器**。
这一章讲的就是「接管」这件事本身。

## 本系列文章

- [EAL 启动全流程](./learning-path/03-EAL启动全流程.md) —— 起步文
- [mempool 与无锁队列](./learning-path/04-mempool与无锁队列.md) —— 进阶文
