---
date: 2026-12-29 16:02:00
author: growdu
description: "旧版本决定哪些状态可以迁移。先检查源集群版本、槽健康、目标容量和订阅状态。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# 用 pg_upgrade 前怎样核查逻辑槽和订阅

旧版本决定哪些状态可以迁移。先检查源集群版本、槽健康、目标容量和订阅状态。

[交互推演](/labs/logical-replication/#slot) · PostgreSQL 18.7 · L11 第 3 讲

## 按版本分路

PG18 的 pg_upgrade 在旧集群主版本至少为 17 时才进入逻辑槽与订阅依赖迁移相关检查。PG14 到 PG18 的双库复制练习不依赖这项功能。不能直接套用旧库槽自动迁移的预期。

```sql
SHOW server_version_num;
SELECT slot_name,plugin,database,active,confirmed_flush_lsn
FROM pg_replication_slots WHERE slot_type='logical';
SELECT subname,subenabled,subslotname FROM pg_subscription;
SELECT srsubstate,count(*) FROM pg_subscription_rel GROUP BY 1;
```

在每个订阅数据库核实表状态，处理正在同步的表和失效槽。发布端必须让消费者追完旧库的变更，避免停止后仍有未消费数据。终止业务写入后再做最后一次确认。

```mermaid
flowchart LR
 A[盘点发布与订阅] --> B[冻结变更并追平]
 B --> C[目标插件和容量检查]
 C --> D[新版本 pg_upgrade --check]
 D --> E[隔离副本演练]
```

## 目标端验收

逐个确认输出插件能在新版本加载，wal_level 与槽容量足够，新集群不存在妨碍迁移的逻辑槽。还要检查订阅进程额度、Origin 及数据目录路径。使用新版本的 pg_upgrade 对匹配的目录和二进制做 --check。它不能替代升级后的业务验收。

为每个发布和订阅保存升级前后的槽、表状态和标记行样本。不要在旧新两套订阅上同时消费同一条槽。本篇为检查流程，未对业务集群执行原地升级。参阅 [PG18 逻辑复制升级](https://www.postgresql.org/docs/18/logical-replication-upgrade.html)。

## 源码对照

- [src/bin/pg_upgrade/check.c:check_and_dump_old_cluster](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/bin/pg_upgrade/check.c#L619)
- [src/bin/pg_upgrade/check.c:check_new_cluster_logical_replication_slots](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/bin/pg_upgrade/check.c#L2054)

[账单已经到 2，为什么下一次还会取到 1](../sequence/index.md)　·　[返回 L11](/learning/logical-replication/L11/)　·　[从物理备库转换到逻辑订阅的边界](../convert/index.md)
