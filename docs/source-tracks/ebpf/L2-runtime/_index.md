---
title: "用户态运行时"
description: "内核侧挂上的每根钩子都靠这一层活着：tracer 的装载-挂载-读取生命周期、Unix 套接字控制通道、数据出口的线程模型。"
cascade:
  categories:
    - 用户态运行时
tags:
  - 用户态运行时
---

# 用户态运行时

内核侧挂上的每根钩子都靠这一层活着：tracer 的装载-挂载-读取生命周期、Unix 套接字控制通道、数据出口的线程模型。

L1 读完的是「程序做什么」（[内核态](../L1-getting-started/_index.md) 的
socket 追踪、语言级追踪、持续采样、文件追踪）。这一系列读「**谁在管理
这些程序**」。

`user/` 的 74 个文件各有分工：`tracer.c` 管生命周期——
`setup_bpf_tracer()` 创建、`tracer_bpf_load()` 装载（装载前 map 还能按
机器规格重设）、`tracer_hooks_process()` 统一分派 probe/tracepoint/kfunc
三类钩子。

`ctrl.c` 的 Unix 套接字收指令；`symbol.c`/`elf.c`/`offset.c`
在不同内核与库版本上把偏移表填起来。每一站都给出函数名与行号，
读完能对着一个运行中的 agent 指认「这一步是谁做的」。

## 本系列文章

- [追踪器生命周期](./learning-path/06-追踪器生命周期.md) —— 起步文
