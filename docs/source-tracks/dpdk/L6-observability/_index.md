---
title: "可观测与性能定位"
description: "PPS 上不去、延迟高、丢包 —— 怎么定位到是哪一层的问题：telemetry 与 xstats 怎么用，五层排查流程怎么走，一份能照着做的检查清单。"
cascade:
  categories:
    - 可观测与性能定位
tags:
  - 可观测与性能定位
---

# 可观测与性能定位

PPS 上不去、延迟高、丢包 —— 怎么定位到是哪一层的问题：telemetry 与 xstats 怎么用，五层排查流程怎么走，一份能照着做的检查清单。

这条赛道从第一天就写着 goal：**「说清楚每个性能瓶颈出在哪一层」**。
这一阶段是那句话的兑现 —— 前一章讲**怎么看**，这一章讲**怎么查**。

## 本系列文章

- [运行时可观测：telemetry、xstats 与 PMU](./learning-path/12-运行时可观测telemetry-xstats-PMU.md) —— 起步文
- [性能定位：从现象到根因的分层排查](./learning-path/13-性能定位分层排查.md) —— 进阶文
