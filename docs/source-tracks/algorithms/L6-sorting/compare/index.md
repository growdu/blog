---
date: 2026-12-29 18:56:00
author: growdu
categories:
  - 数据结构与算法
tags:
  - 数据结构与算法
  - 常见排序算法
description: "对照有序、逆序和重复键，比较六种排序，再看 PostgreSQL 如何合并放不进内存的数据。"
---

# 同一批请求耗时，六种排序各花了什么代价

给五条请求按耗时排队。先拿已经排好的 1、2、3、4、5 试试。提前退出的冒泡排序只做 4 次比较，固定选末项的快速排序却做了 10 次。只看算法名字，很难猜到这个结果。

## 一、用同一组输入数比较

实验中的比较只算两个数据键之间的大小判断。交换计两次原数组写入，归并暂存区的写入单独排除。插入排序的早期实验单独统计右移次数。

| 实验 | 一轮结束后确定了什么 | 最坏时间 | 稳定性 |
| --- | --- | --- | --- |
| [插入](/labs/algorithms/#sort) | 左侧有序区长一格 | O(n²) | 稳定 |
| [冒泡](/labs/algorithms/#bubble) | 当前最大值到了右端 | O(n²) | 稳定 |
| [选择](/labs/algorithms/#selection) | 当前最小值到了左端 | O(n²) | 不稳定 |
| [快速](/labs/algorithms/#quick) | 基准到了最终位置 | O(n²) | 不稳定 |
| [归并](/labs/algorithms/#merge) | 相邻有序段合成一段 | O(n log n) | 稳定 |
| [堆](/labs/algorithms/#heap) | 最大值移出剩余堆 | O(n log n) | 不稳定 |

## 二、能不能保留同耗时请求的到达顺序

把两条耗时相同的请求写成 3甲、3乙。对 3甲、3乙、1 做选择排序，第一次交换把 1 放到最前，结果变成 1、3乙、3甲。相同键反了过来。稳定归并在相等时优先取左段，能保住原先顺序。数据库分页若需要确定顺序，应明确给出第二排序键，例如 ORDER BY latency, request_id。

快排的风险来自划分不均。每次取末项，升序数组只减少一个元素，比较总数是 4 + 3 + 2 + 1。堆排序把最大值放在根，交换到末尾后，只需沿一条路径下沉修复。切换到重复值，再观察基准相等的项被分到了哪边。

## 三、PostgreSQL 的 ORDER BY 放不进内存怎么办

设想一天的请求日志无法一次装入内存。先分批排成有序段，再从各段的头部反复选出最小值，就能按顺序输出。若先读完第一段再读第二段，第二段中较小的值就可能来不及插到前面。

[PostgreSQL 18 的 tuplesort.c](https://github.com/postgres/postgres/blob/REL_18_STABLE/src/backend/utils/sort/tuplesort.c) 介绍了内存排序、生成有序段和多路归并。实验演示两路归并，数据库可以同时归并多个段。可以在测试库中对照下面两次执行计划。

```sql
BEGIN;
SET LOCAL work_mem = '64kB';
EXPLAIN (ANALYZE, BUFFERS)
SELECT i FROM generate_series(1, 100000) g(i) ORDER BY i DESC;
SET LOCAL work_mem = '16MB';
EXPLAIN (ANALYZE, BUFFERS)
SELECT i FROM generate_series(1, 100000) g(i) ORDER BY i DESC;
ROLLBACK;
```

找到 Sort 节点的 Sort Method，比较 Memory 或 Disk。实际选择取决于数据规模和执行环境。这里给出可复核的步骤，不预设耗时和计划结果。
