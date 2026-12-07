---
title: "SPDK 源码内核"
description: "SPDK 源码内核：从把一棵 SPDK 树编译起来，到一次读请求从 bdev 走进 NVMe 控制器再走回来，再到把一块盘变成一个 NVMe-oF 服务。"
cascade:
  categories:
    - SPDK 源码内核
tags:
  - SPDK 源码内核
---

# SPDK 源码内核

SPDK 源码内核：从把一棵 SPDK 树编译起来，到一次读请求从 bdev 走进 NVMe 控制器再走回来，
再到把一块盘变成一个 NVMe-oF 服务。

这条线讲的是**源码**：SPDK 的每一层到底在做什么、为什么这么设计、性能损耗落在哪。

和站上另一条 [数据面：DPDK · VPP](../dataplane/_index.md) 赛道**分工不同**：
那条线是**环境与项目实践**（怎么搭环境、怎么用 VPP、fastgtpu 怎么落地）；
这条线是**源码内核**——按 SPDK 27.01 的真实代码逐层拆，不讲怎么用工具，
讲**它为什么长成这样**。

> **本线的版本坐标**：所有行号锚定 `/work/ai/cwork/spdk`，
> `VERSION` = `27.01.0-pre`（`git describe` = `v27.01-pre-214-g5e718baec`，
> commit `5e718baec`，2026-12-02）。
>
> **这一版有个大变化**：SPDK 正在把老教程里那套 `spdk_module_register`
> 的「模块框架」换成新的**子系统（subsystem）框架** ——
> `SPDK_SUBSYSTEM_REGISTER` 宏 + 依赖声明 + 拓扑排序初始化。
> 网上大量文章（包括本站在 2024 年前后写的）引的还是老 API，
> **在 27.01 的树里已经找不到 `spdk_module_register` 这个符号了**。
> 这条线的所有锚点都以 27.01 的树为准。

## 阶段

- [环境与起步](./L1-getting-started/_index.md) —— 先把这棵树编译起来，把目录地图和初始化机制搞清楚
- [运行时地基](./L2-runtime/_index.md) —— 线程、事件循环、无锁队列与对象池
- [NVMe 协议栈](./L3-nvme/_index.md) —— 控制器与队列对，doorbell 与一次读请求的全程
- [块设备抽象层](./L4-bdev/_index.md) —— bdev 怎么把异构存储统一成一个接口
- [网络与 NVMe-oF](./L5-network/_index.md) —— socket 抽象层，以及把盘变成服务
- [落地与调优](./L6-production/_index.md) —— 应用与控制面，以及一次性能排查怎么分层走

每个阶段的章都是**策展章**：一条主线、一个真实问题，**每一段都给出 SPDK 27.01 源码里的
函数名与文件行号**，读完能直接跳到代码里对应的地方。

## 本系列文章

### L1 环境与起步

- [编译与代码地图](./L1-getting-started/learning-path/01-编译与代码地图.md) —— 起步文
- [初始化全流程：没有 EAL 的 SPDK 怎么接管机器](./L1-getting-started/learning-path/02-初始化全流程.md) —— 进阶文

### L2 运行时地基

- [线程与事件循环：谁在跑这个回调](./L2-runtime/learning-path/03-线程与事件循环.md) —— 起步文
- [无锁底座：ring 与 mempool](./L2-runtime/learning-path/04-ring与mempool.md) —— 进阶文

### L3 NVMe 协议栈

- [NVMe 控制器与队列对](./L3-nvme/learning-path/05-NVMe控制器与队列对.md) —— 起步文
- [一次 NVMe 读请求的完整路径](./L3-nvme/learning-path/06-一次NVMe读请求的完整路径.md) —— 进阶文

### L4 块设备抽象层

- [bdev：把异构存储统一成一个接口](./L4-bdev/learning-path/07-bdev块设备抽象层.md) —— 起步文
- [虚拟块设备：blob、lvol 与 raid](./L4-bdev/learning-path/08-虚拟块设备blob-lvol-raid.md) —— 进阶文

### L5 网络与 NVMe-oF

- [socket 抽象层：SPDK 的网络出口](./L5-network/learning-path/09-socket抽象层与网络出口.md) —— 起步文
- [NVMe-oF：把一块盘变成一个服务](./L5-network/learning-path/10-NVMe-oF与nvmf目标端.md) —— 进阶文

### L6 落地与调优

- [应用层与 JSON-RPC 控制面](./L6-production/learning-path/11-应用层与JSON-RPC控制面.md) —— 起步文
- [性能调优：一次排查怎么分层走](./L6-production/learning-path/12-性能调优与分层排查.md) —— 进阶文
