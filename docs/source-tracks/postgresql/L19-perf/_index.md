---
title: "性能剖析与基准"
description: "性能剖析与基准：会定位一个真实的性能瓶颈：EXPLAIN、等待事件、锁观测与 perf 各管一段。"
cascade:
  categories:
    - 性能剖析与基准
tags:
  - 性能剖析与基准
---

# 性能剖析与基准

会定位一个真实的性能瓶颈：EXPLAIN、等待事件、锁观测与 perf 各管一段。

> **本系列的目标**：会定位一个真实的性能瓶颈：EXPLAIN、等待事件、锁观测与 perf 各管一段。

这一段不落在某一个源码模块上 —— 性能剖析是对 executor、optimizer、storage 几层的横切观察。

## 主线章节

| 章 | 章节 | 回答什么问题 |
| --- | --- | --- |
| 22 | [性能剖析：把一条慢查询拆到函数一级](./learning-path/22-performance-profiling.md) | 一条慢查询，怎么定位到具体的源码函数？ |

> 主线一共 25 章，顺序见[这条线的落地页](../_index.md)。
