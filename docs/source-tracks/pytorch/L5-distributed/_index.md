---
title: "分布式 c10d"
description: "多卡协作的组织层：init_process_group 的 rendezvous 会合、Store 公告板、ProcessGroup 的翻译层、NCCL 调用边界与 async_op 的流语义、DDP 的桶化接入——训练多卡问题的源码答案。"
cascade:
  categories:
    - 分布式 c10d
tags:
  - 分布式 c10d
---

# 分布式 c10d

多卡协作的组织层：init_process_group 的 rendezvous 会合、Store
公告板、ProcessGroup 的翻译层、NCCL 调用边界与 async_op 的流
语义、DDP 的桶化接入。

这一系列是架构地图横切面「distributed」的展开。PyTorch 的源码
树管「组织与调度」——会合、分组、异步句柄、与计算流的交叉；
归约算法本身在 NCCL 库里，有它自己的另一棵树。两边的边界在哪、
各管什么，是这个系列开篇就要立清的事。

## 本系列文章

- [all_reduce：一次集合通信的完整旅程](./all-reduce-journey/index.md) —— 起步文：从 rendezvous 会合到 ncclAllReduce 边界，async_op 与流的汇合
- [DDP：桶、钩子与重叠](./ddp-buckets-hooks-overlay/index.md) —— 进阶文：AccumulateGrad 的 post hook、桶级 pending 计数、通信与反向的重叠与判据
- [张量并行与流水线并行：两种切法](./tp-pp-sharding/index.md) —— 进阶文：Colwise/Rowwise 的通信时机、stage 与 1F1B 调度、两把刀的代价表
- [FSDP：参数的三次全卡旅程](./fsdp-param-journeys/index.md) —— 进阶文：三样全切的显存账、unshard/reshard 生命周期、预取与独立通信流
