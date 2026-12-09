---
title: "训练并行与显存优化"
description: "训练怎么切：数据并行、张量并行、流水线并行，以及 ZeRO / FSDP 怎么把显存账算平。"
cascade:
  categories:
    - 训练并行与显存优化
tags:
  - 训练并行与显存优化
---

# 训练并行与显存优化

训练怎么切：数据并行、张量并行、流水线并行，以及 ZeRO / FSDP 怎么把显存账算平。


## 本系列文章

- [训练并行与显存优化：把一张卡放不下的模型，切给多张卡](./training-parallelism-and-memory/index.md) —— 起步文
- [流水线并行的气泡账：从 1F1B 到零气泡与 DualPipe](./pipeline-bubble-and-scheduling/index.md) —— 深挖文
- [并行网格怎么排：TP / PP / DP / EP 四个度各占哪一维](./device-mesh-tp-pp-dp/index.md) —— 深挖文
