---
title: "全景与架构"
description: "先把地图立起来：PyTorch 是什么、在大模型栈里站在哪一层、仓库目录怎么对应架构分层、Python 与 C++ 的边界在哪、一次 nn.Linear 的调用怎么穿过六层落到 kernel——后面每个系列都从这张地图进具体子系统。"
cascade:
  categories:
    - 全景与架构
tags:
  - 全景与架构
---

# 全景与架构

先把地图立起来：PyTorch 是什么、在大模型栈里站在哪一层、
仓库目录怎么对应架构分层、Python 与 C++ 的边界在哪、
一次 `nn.Linear` 的调用怎么穿过六层落到 kernel。

这一系列是整条线的**入口**。PyTorch 的复杂度不在某个孤立的模块，
而在**层的接缝**：Python 壳与 C++ 本体之间、算子语义与设备实现之间、
前向记账与反向执行之间。把接缝的位置和走向搞清楚，
后面每个系列才能指得准、读得动。

## 本系列文章

- [PyTorch：用途、定位与架构分层](./pytorch-architecture-map/index.md) —— 起步文：一张架构地图，仓库六大层、三个横切面，与一条从 Python 到 CUDA kernel 的竖线
