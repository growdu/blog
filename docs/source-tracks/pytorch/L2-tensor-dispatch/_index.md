---
title: "张量与分发"
description: "分发层与它脚下的张量底座：一次 x + 1 怎么按能力标签找到 kernel、DispatchKeySet 的位算术、TensorIterator 怎么把广播与类型提升办完、Storage 与 TensorImpl 的分工——每个函数给行号，逐字核过。"
cascade:
  categories:
    - 张量与分发
tags:
  - 张量与分发
---

# 张量与分发

分发层与它脚下的张量底座：一次 `x + 1` 怎么按能力标签找到 kernel、
DispatchKeySet 的位算术、TensorIterator 怎么把广播与类型提升办完、
Storage 与 TensorImpl 的分工。

这一系列是架构地图的④分发层与其地基（③张量本体）的展开。
PyTorch 的「同一行代码在不同设备上都能跑」不是口号，是
一张 64 位能力标签加一张定长函数表在每一次调用里兑现的承诺；
「你在树里找不到 add 的 CPU kernel」也不是遗漏，是代码生成的产物。
把这些接缝拆开，后面 autograd、CUDA、compile 各系列的机制
才能挂得上话。

## 本系列文章

- [Dispatcher：一次 add 怎么找到它的 kernel](./dispatcher-add-journey/index.md) —— 起步文：从 `__add__` 的生成绑定到 ufunc codegen 生成的 kernel，分发全链每一跳的函数与行号
- [TensorIterator：把不对齐的张量对齐](./tensoriterator-alignment/index.md) —— 进阶文：广播形状与 stride 0、类型提升、维度重排与合并，SIMD 循环的三条路
