---
date: 2026-12-29 18:55:01
author: growdu
categories:
  - 数据结构与算法
tags:
  - 数据结构与算法
  - 贪心、动态规划与滑动窗口
description: "用逐秒请求计数推导固定滑动窗口，并区分峰值统计和滚动限流。"
---

# 接口流量峰值，为什么只加一次再减一次

监控每秒给出一个请求数，依次为 3、1、5、6、2、4。要找最忙的连续三秒，直接挑出最大的三个数会得到 15，但它们中间隔着一秒只有 2 个请求。

## 一、把重复的求和划掉

打开[滑动窗口](/labs/algorithms/#window)，走到第四秒。第一个窗口是 3 + 1 + 5 = 9。窗口右移时，1 和 5 原封不动，只需加上新来的 6，减掉离开的 3，得到 12。下一步再加 2 减 1，得到峰值 13。

```python
from collections import deque

def peak(stream, k):
    if k <= 0:
        raise ValueError("窗口必须为正")
    q, total, best = deque(), 0, None
    for count in stream:
        q.append(count)
        total += count
        if len(q) > k:
            total -= q.popleft()
        if len(q) == k:
            best = total if best is None else max(best, total)
    return best
```

每个计数最多进出一次，时间 O(n)。流式输入保留最近 k 个计数，空间 O(k)。当数据还没凑满一个窗口时返回 None，表示样本不足。零请求和没有完整样本的含义不同。

## 二、上线前先决定时间精度

如果监控在某一秒没有上报，直接跳过这一秒会把两段原本不连续的时间拼在一起。确认是零请求才补零，采集故障应标成缺失。若要对任意毫秒起点执行过去三秒的精确限流，整秒桶可能无法判断边界上的请求归属。可以按时间顺序保存请求时间戳，移除不在窗口内的记录，再看剩余数量。

实验里维护的是窗口总和。若要查窗口内单秒最大值，移出旧最大值后还得知道次大值，单靠加减无法恢复，可以用单调队列维护候选。
