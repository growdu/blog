---
title: "autograd 引擎"
description: "反向执行器与它的记账本：前向记下的 Node 与 Edge、backward() 的参数翻译、GraphTask 的依赖计数、工作线程主循环、InputBuffer 的偷取与累加、AccumulateGrad 落到叶子上的判据——每个函数给行号。"
cascade:
  categories:
    - autograd 引擎
tags:
  - autograd 引擎
---

# autograd 引擎

反向执行器与它的记账本：前向记下的 Node 与 Edge、`backward()` 的
参数翻译、GraphTask 的依赖计数、工作线程主循环、InputBuffer 的
偷取与累加、AccumulateGrad 落到叶子上的判据。

这一系列是架构地图⑤自动微分层的展开。前向的「记账」在
[张量与分发](../L2-tensor-dispatch/_index.md)里露过一面——autograd
kernel 先记账再重新分发；这一系列回答的是账记在哪、反向怎么执行：
顺序不靠拓扑排序靠计数，并行不用设计——分支即并行。

## 本系列文章

- [Engine：一次 backward 的完整执行](./engine-backward-execution/index.md) —— 起步文：从 Python 入口到 `.grad` 落盘，执行器每一步的函数与行号
- [ViewInfo：梯度怎么穿过 view 与原地修改](./viewinfo-version-counter/index.md) —— 进阶文：共享版本计数器、正逆函数对、rebase 与那句经典报错的完整出处
