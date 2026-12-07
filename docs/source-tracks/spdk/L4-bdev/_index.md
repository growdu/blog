---
title: "块设备抽象层"
description: "bdev 怎么把 NVMe、blob、lvol、raid 这些完全不同的东西统一成一个块设备接口：注册、claim、I/O 提交与完成。"
cascade:
  categories:
    - 块设备抽象层
tags:
  - 块设备抽象层
---

# 块设备抽象层

bdev 怎么把 NVMe、blob、lvol、raid 这些完全不同的东西统一成一个块设备接口：注册、claim、I/O 提交与完成。

NVMe 之上是 bdev，bdev 之上是 RAID、快照、精简池、NVMe-oF。bdev 是**存储软件真正的地基** —— 理解了它的接口约定，你就能自己写一个新的块设备后端。

## 本系列文章

- [bdev：把异构存储统一成一个接口](./learning-path/07-bdev块设备抽象层.md) —— 起步文
- [虚拟块设备：blob、lvol 与 raid](./learning-path/08-虚拟块设备blob-lvol-raid.md) —— 进阶文
