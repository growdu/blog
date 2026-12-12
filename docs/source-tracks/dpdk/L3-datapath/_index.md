---
title: "数据面主链路"
description: "一个包怎么变成 mbuf：rte_mbuf 的扁平化布局、间接 mbuf 与分段链的区别、ethdev 的设备模型，以及 i40e 收包路径的逐行解读。"
cascade:
  categories:
    - 数据面主链路
tags:
  - 数据面主链路
---

# 数据面主链路

一个包怎么变成 mbuf：rte_mbuf 的扁平化布局、间接 mbuf 与分段链的区别、ethdev 的设备模型，以及 i40e 收包路径的逐行解读。

前面两系列讲的是**运行时**（进程怎么起来、内存从哪来）。
这一系列讲**数据面主链路**——一个包从网卡的接收描述符，变成应用手里的
`struct rte_mbuf *`，中间经过了哪些函数、哪些数据结构。

这是整条线上**最贴主干**的一段：读懂这两章，DPDK 的收包路径就通了。

## 本系列文章

- [mbuf：布局与生命周期](./learning-path/05-mbuf的布局与生命周期.md) —— 起步文
- [ethdev 与 PMD：一次收包的完整路径](./learning-path/06-ethdev与PMD收包路径.md) —— 进阶文
