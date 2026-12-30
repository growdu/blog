---
title: "CUDA 后端与显存"
description: "GPU 侧的执行与显存管理：缓存分配器的块池与 best-fit、跨流安全的 recordStream 事件、OOM 报错的口径解剖、kernel 投递与 CUDA Graph——训练显存问题的源码答案。"
cascade:
  categories:
    - CUDA 后端与显存
tags:
  - CUDA 后端与显存
---

# CUDA 后端与显存

GPU 侧的执行与显存管理：缓存分配器的块池与 best-fit、跨流安全的
recordStream 事件、OOM 报错的口径解剖、kernel 投递与 CUDA Graph。

这一系列是架构地图⑥设备后端层的展开。训练代码里的显存问题
——只涨不跌、明明有空闲却 OOM、跨流使用怎么保证安全——答案
都在 CUDACachingAllocator 的记账逻辑里；执行侧的问题（发射、
同步、图捕获）在同层的 stream 与 graph 模块里。

## 本系列文章

- [CUDACachingAllocator：一张卡的显存账](./allocator-memory-ledger/index.md) —— 起步文：cudaMalloc 为什么不能直用、块池怎么记账、跨流怎么保安全、OOM 每个数字的口径
