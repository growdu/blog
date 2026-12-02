---
title: "平台与扩展"
description: "两条把工作交出去的路：DPAA2 上硬件 mempool 与硬件解析的玩法，以及 cryptodev、ipsec、eBPF 这三条卸载路径各自的边界在哪。"
cascade:
  categories:
    - 平台与扩展
tags:
  - 平台与扩展
---

# 平台与扩展

两条把工作交出去的路：DPAA2 上硬件 mempool 与硬件解析的玩法，以及 cryptodev、ipsec、eBPF 这三条卸载路径各自的边界在哪。

前面四个阶段讲的是**通用 DPDK**。这一阶段讲两件更具体的事：

- **一个具体平台**（DPAA2）—— 它跟站上「数据面：DPDK · VPP」那条线里的
  NXP2160 项目直接相关
- **三条卸载路径** —— 加密、IPsec、自定义代码各自的边界在哪

## 本系列文章

- [DPAA2 上的 DPDK：硬件 mempool 与 DPNI](./learning-path/10-DPAA2上的DPDK.md) —— 起步文
- [数据面卸载：cryptodev、ipsec 与 eBPF](./learning-path/11-数据面卸载cryptodev-ipsec-bpf.md) —— 进阶文
