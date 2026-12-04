---
title: "复制与高可用"
description: "物理复制与高可用：备库怎么追主库、复制槽挡住什么、切换前要确认哪几件事。"
cascade:
  categories:
    - 复制与高可用
tags:
  - 复制与高可用
---

# 复制与高可用

物理复制与高可用：备库怎么追主库、复制槽挡住什么、切换前要确认哪几件事。

> **本阶段的目标**：备库怎么追主库、怎么切、复制槽是干什么的。

这一阶段讲的是**数据怎么从一台机器搬到另一台机器**：流复制的进程拓扑、WAL 接收与回放、复制槽的推进与阻塞。高可用不是复制本身，而是「复制 + 切换」这一整套判断。

## 这一阶段的主线章节

| # | 章节 | 回答什么问题 |
| --- | --- | --- |
| 12 | [物理复制深入](./learning-path/12-physical-replication.md) | 备库是怎么追上主库的？ |
| — | [复制槽端到端源码分析](./postgresql-create-replication-slot-deep-dive/index.md) | 复制槽挡住了什么？ |

每一段都是**两篇**：一篇起步文、一篇进阶文。先把起步文读完再动进阶文 —— 后者默认你已经知道前一章的落点。

## 其它材料

这一段里除主线与延伸阅读之外的 19 篇。它们各有各的用处（早期草稿、专题拆解、周边话题），但**不是这一段的读法** —— 要读就按上面那张表的两篇走。

- [PostgreSQL 同步流复制原理和代码浅析-阿里云开发者社区](./PostgreSQL%20同步流复制原理和代码浅析-阿里云开发者社区.md)
- [PostgreSQL复制槽实操](./PostgreSQL复制槽实操.md)
- [PostgreSQL 流复制：WalReceiver 与 startup 进程的交互逻辑](./PostgreSQL数据库复制——后台一等公民进程WalReceiver&startup交互_postgressql%20walreceive线程_肥叔菌的博客-CSDN博客.md)
- [PostgreSQL的后台进程walsender分析 - 关系型数据库 - 亿速云](./PostgreSQL的后台进程walsender分析%20-%20关系型数据库%20-%20亿速云.md)
- [PostgreSQL存储、索引及系统优化、主备切换](./Postgresql存储、索引及系统优化、主备切换/index.md)
- [docker搭建Postgresql主备集群](./docker搭建Postgresql主备集群.md)
- [pg_logical_decode](./pg_logic_decode.md)
- [pg_replication](./pg_replication.md)
- [流复制心跳超时问题](./pg_replication_keepalive.md)
- [pg_slot](./pg_slot.md)
- [pg_walreceiver](./pg_walreceiver.md)
- [pg_walsender](./pg_walsender.md)
- [repmgr](./pgsql_repmgr/index.md)
- [tcpdump -i eth1 -s0 -nnX -w startup_trust.cap](./postgresql%20startup处理%20-%20postgresql内核分析%20-%20SegmentFault%20思否.md)
- [- 连接设置 Connection Settings -](./postgresql——流复制和wal日志（八）.md)
- [postgresql流复制同异步分析](./postgresql流复制同异步分析.md)
- [repmgr搭建集群](./repmgr_cluster.md)
- [repmgr实现原理](./repmgr实现原理.md)
- [详解完整恢复及基于时间点的恢复](./详解完整恢复及基于时间点的恢复.md)

## 下一阶段

L7「逻辑复制与流式」：把 WAL 解码成一条可订阅的变更流。

[← 回到 PostgreSQL 源码内核](../_index.md)
