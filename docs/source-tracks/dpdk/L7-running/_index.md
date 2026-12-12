---
title: "把 DPDK 跑起来"
description: "手上没有网卡怎么练：vdev 总线与软件网卡、lcore 线程模型与绑核握手、以及发送路径上 mbuf 所有权的交接。"
cascade:
  categories:
    - 把 DPDK 跑起来
tags:
  - 把 DPDK 跑起来
---

# 把 DPDK 跑起来

手上没有网卡怎么练：vdev 总线与软件网卡、lcore 线程模型与绑核握手、以及发送路径上 mbuf 所有权的交接。

前面六个系列讲的都是「DPDK 内部怎么工作」。
这一系列换一个问题：**你手上没有网卡，怎么练？**

| 问题 | 答案 |
| --- | --- |
| 没有真网卡 | vdev 总线 + 软件 PMD，语义完全一致 |
| 只有一个核 | lcore 线程模型，主线程派活，worker 绑核 |
| 发出去的包谁收 | 驱动按 `tx_free_thresh` 回收，mbuf 所有权三段交接 |

## 本系列文章

- [没有网卡怎么练：vdev 与软件 PMD](./learning-path/14-没有网卡怎么练vdev与软件PMD.md) —— 起步文
- [线程模型：lcore、绑核与远程启动](./learning-path/15-线程模型lcore绑核与远程启动.md) —— 进阶文
- [发送路径：tx 队列与 mbuf 所有权](./learning-path/16-发送路径tx队列与mbuf所有权.md) —— 深挖文
