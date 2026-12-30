---
title: "块存储、管理面与纠删码"
description: "RBD 怎么把块写变成对象、它的元数据怎么工作；MGR 这个管理面跑着什么模块；纠删码怎么用更少的盘换更高的冗余。"
cascade:
  categories:
    - 块存储、管理面与纠删码
tags:
  - 块存储、管理面与纠删码
---

# 块存储、管理面与纠删码

前四个系列讲的是 **RADOS 本身**：一次读写怎么流转、MON 怎么产生状态、
PG 怎么恢复、CRUSH 怎么放置、BlueStore 怎么落盘。

这一系列讲 **RADOS 之上**的三件事：

- **RBD**（块存储）：把一次块写翻译成若干条 RADOS op；
- **MGR**（管理面）：集群的「大脑」，跑 Python 模块做 balancer、dashboard、告警；
- **纠删码**（EC）：不用三副本，用校验块换更高冗余。

## 本系列文章

- [13 RBD 写链路：一次块写是怎么变成一条 RADOS op 的](./learning-path/13-RBD写链路.md)
- [14 RBD 的元数据层：特性位、快照、journal 与镜像](./learning-path/14-RBD特性快照与镜像.md)
- [15 MGR 管理面：模块、balancer 与观测](./learning-path/15-MGR管理面.md)
- [16 纠删码：插件、编码分片与恢复](./learning-path/16-纠删码.md)
