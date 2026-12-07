---
title: "网络与 NVMe-oF"
description: "SPDK 27.01 的树里没有网卡层，它的网络出口是一套可替换的 socket 抽象层。这一站讲这一层怎么工作，以及 NVMe-oF 怎么用它把一块盘变成一个网络服务。"
cascade:
  categories:
    - 网络与 NVMe-oF
tags:
  - 网络与 NVMe-oF
---

# 网络与 NVMe-oF

SPDK 27.01 的树里没有网卡层，它的网络出口是一套可替换的 socket 抽象层。这一站讲这一层怎么工作，以及 NVMe-oF 怎么用它把一块盘变成一个网络服务。

存储软件最终要通过网络交付。但 SPDK 做这件事的方式跟大多数人的预期不一样：**它不碰网卡**。

老文章里那句「SPDK 用用户态网卡收发包」，说的是 DPDK 的那一层，不在 SPDK 的源码树里。SPDK 自己的网络出口是 `lib/sock/` —— 一层把普通 socket 包装成「可以挂在 reactor 上被轮询的异步对象」的抽象。

理解了这一层，才看得懂 NVMe-oF：目标端看到的仍然是一块 NVMe控制器，只是它跑在了别人的机器上，中间夹着 TCP。

## 本系列文章

- [socket 抽象层：SPDK 的网络出口](./learning-path/09-socket抽象层与网络出口.md) —— 起步文
- [NVMe-oF：把一块盘变成一个服务](./learning-path/10-NVMe-oF与nvmf目标端.md) —— 进阶文
