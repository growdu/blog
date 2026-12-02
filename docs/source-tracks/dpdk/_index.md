---
title: "DPDK 源码内核"
description: "DPDK 源码内核：从编译一棵 DPDK 树，到一次收包从描述符变成 mbuf，再到把转发规则交给网卡。"
cascade:
  categories:
    - DPDK 源码内核
tags:
  - DPDK 源码内核
---

# DPDK 源码内核

DPDK 源码内核：从编译一棵 DPDK 树，到一次收包从描述符变成 mbuf，再到把转发规则交给网卡。

这条线讲的是**源码**：DPDK 的每一层到底在做什么、为什么这么设计、性能损耗落在哪。

和站上另一条 [数据面：DPDK · VPP](../dataplane/_index.md) 赛道**分工不同**：
那条线是**环境与项目实践**（怎么搭环境、怎么用 VPP、fastgtpu 怎么落地）；
这条线是**源码内核**——按 DPDK 27.03 的真实代码逐层拆，不讲怎么用工具，
讲**它为什么长成这样**。

> **本线的版本坐标**：所有行号锚定 `/Users/growduduan/cwork/dpdk`，
> `VERSION` = `27.03.0-rc0`（`git describe` = `v26.11-1-gddb3b0c47d`）。
> 27.03 相对 26.11 没有任何代码变更，所以锚点同时适用于 26.11。
> **但不要拿它去对 18.11/19.11 的老文章** —— 那里面的 KNI、`rte_eal_args_parse`、
> `rte_mbuf_core` 在当前这棵树上都已经不存在了。

## 阶段

- [环境与起步](./L1-getting-started/_index.md) —— 先把这棵树编译起来，把内存模型搞清楚
- [运行时地基](./L2-runtime/_index.md) —— 进程怎么起来、线程怎么拉起、对象池怎么工作
- [数据面主链路](./L3-datapath/_index.md) —— 一个包怎么从网卡描述符变成 mbuf
- [现代编程模型](./L4-modern/_index.md) —— rte_flow、rte_graph、rte_eventdev 三条路
- [平台与扩展](./L5-platform/_index.md) —— DPAA2 的玩法，和三条卸载路径的边界
- [可观测与性能定位](./L6-observability/_index.md) —— 瓶颈出在哪一层，怎么查

每个阶段的章都是**策展章**：一条主线、一个真实问题，**每一段都给出 DPDK 27.03 源码里的
函数名与文件行号**，读完能直接跳到代码里对应的地方。

## 本系列文章

### L1 环境与起步

- [编译与代码地图](./L1-getting-started/learning-path/01-编译与代码地图.md) —— 起步文
- [巨页、memzone 与内存模型](./L1-getting-started/learning-path/02-巨页与内存模型.md) —— 进阶文

### L2 运行时地基

- [EAL 启动全流程](./L2-runtime/learning-path/03-EAL启动全流程.md) —— 起步文
- [mempool 与无锁队列](./L2-runtime/learning-path/04-mempool与无锁队列.md) —— 进阶文

### L3 数据面主链路

- [mbuf：布局与生命周期](./L3-datapath/learning-path/05-mbuf的布局与生命周期.md) —— 起步文
- [ethdev 与 PMD：一次收包的完整路径](./L3-datapath/learning-path/06-ethdev与PMD收包路径.md) —— 进阶文

### L4 现代编程模型

- [rte_flow：把转发逻辑交给网卡](./L4-modern/learning-path/07-rte-flow硬件卸载.md) —— 起步文
- [rte_graph 与 rte_node：把转发逻辑组织成图](./L4-modern/learning-path/08-rte-graph与rte-node.md) —— 进阶文
- [rte_eventdev 与 dispatcher：事件驱动的数据面](./L4-modern/learning-path/09-rte-eventdev与dispatcher.md) —— 深挖文

### L5 平台与扩展

- [DPAA2 上的 DPDK：硬件 mempool 与 DPNI](./L5-platform/learning-path/10-DPAA2上的DPDK.md) —— 起步文
- [数据面卸载：cryptodev、ipsec 与 eBPF](./L5-platform/learning-path/11-数据面卸载cryptodev-ipsec-bpf.md) —— 进阶文

### L6 可观测与性能定位

- [运行时可观测：telemetry、xstats 与 PMU](./L6-observability/learning-path/12-运行时可观测telemetry-xstats-PMU.md) —— 起步文
- [性能定位：从现象到根因的分层排查](./L6-observability/learning-path/13-性能定位分层排查.md) —— 进阶文
