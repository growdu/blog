---
title: "现代编程模型"
description: "DPDK 的三种数据面编程方式：rte_flow 把规则下到网卡硬件，rte_graph 把软件逻辑组织成图，rte_eventdev 让包按订阅关系分发。"
cascade:
  categories:
    - 现代编程模型
tags:
  - 现代编程模型
---

# 现代编程模型

DPDK 的三种数据面编程方式：rte_flow 把规则下到网卡硬件，rte_graph 把软件逻辑组织成图，rte_eventdev 让包按订阅关系分发。

前面三个阶段讲的是**收包**。这一阶段讲**转发逻辑怎么写**——
DPDK 在这里给了三条路，各有各的适用场景。

| 模型 | 一句话 |
| --- | --- |
| **rte_flow** | 规则下到网卡，CPU 不碰大部分包 |
| **rte_graph** | 逻辑拆成节点连成图，DPDK 负责调度 |
| **rte_eventdev** | 包按订阅关系投递，队列与包解绑 |

## 本系列文章

- [rte_flow：把转发逻辑交给网卡](./learning-path/07-rte-flow硬件卸载.md) —— 起步文
- [rte_graph 与 rte_node：把转发逻辑组织成图](./learning-path/08-rte-graph与rte-node.md) —— 进阶文
- [rte_eventdev 与 dispatcher：事件驱动的数据面](./learning-path/09-rte-eventdev与dispatcher.md) —— 深挖文
