---
date: 2026-12-29 14:02:00
author: growdu
description: "实际触发一次 wal_removed，验证槽名无法代替缺失历史，并设计可退回的重建步骤。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# 失效槽恢复：为什么不能只重建同名槽

实际触发一次 wal_removed，验证槽名无法代替缺失历史，并设计可退回的重建步骤。

[交互推演](/labs/logical-replication/#lost) · PostgreSQL 18.7 · L9 第 3 讲

## 复现实验

在 PG18 环境运行 `bash tools/logical-replication/lost.sh`。脚本启动全新实例，将槽保留限制设为零，创建未消费的逻辑槽，写入并切换两次 WAL 段，最后执行检查点。它会检查下列查询的两个返回值。

```sql
SELECT slot_name,wal_status,invalidation_reason
FROM pg_replication_slots WHERE slot_name='stale';
```

PG18.7 实测得到 lost 和 wal_removed。不要在现有业务库里仿照脚本调整保留限制。unreserved 意味着部分所需段不再有保留保证，与确认已经丢失要分开处理。

```mermaid
flowchart TD
 A[消费停滞] --> B{必要 WAL 还在吗}
 B -->|仍可用| C[恢复原槽并核对标记]
 B -->|已丢失| D[建立独立新基线]
 D --> E[追赶和全量核验]
 E --> F[切换读流量]
```

## 重建前先问三个问题

上次已验证的完整范围是什么？源端有没有仍然可用的一致副本？下游消费究竟只关心当前状态，还是依赖每次事件？

报表库可以在空的隔离目标重新创建表结构，使用新订阅和新槽执行初始复制。等全表达到 r，停止旧目标上的其他写入，选择一个可比较时点做完整核对，再切换查询。保留旧目标直到验收通过，避免两个订阅写入同一张表。

若下游是计费事件，当前行快照无法重现已经插入又删除的事件。需要独立事件账本或可恢复的备份链。无法还原时必须明确记录缺失区间，不能用推进位置消除告警。

## 源码对照

- [src/backend/replication/slot.c:InvalidatePossiblyObsoleteSlot](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/slot.c#L1841)
- [src/backend/replication/slot.c:InvalidateObsoleteReplicationSlots](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/slot.c#L2069)

[WAL 每秒增长 12 MiB，多久会追平](../budget/index.md)　·　[返回 L9](/learning/logical-replication/L9/)　·　[旧主突然退出，怎样证明新主能接管](../promotion/index.md)
