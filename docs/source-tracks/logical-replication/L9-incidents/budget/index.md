---
date: 2026-12-29 14:01:00
author: growdu
description: "用两次采样分开计算生成速率、确认速率和空间余量，判断恢复连接之后是否真的在追赶。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# WAL 每秒增长 12 MiB，多久会追平

用两次采样分开计算生成速率、确认速率和空间余量，判断恢复连接之后是否真的在追赶。

[交互推演](/labs/logical-replication/#backlog) · PostgreSQL 18.7 · L9 第 2 讲

## 先统一单位

在发布端对同一个逻辑槽取两份样本。以同一集群内的 WAL 位置为准。切换主库或更换槽后重新取基线。

```sql
SELECT clock_timestamp(),slot_name,pg_current_wal_lsn() AS tip,
       confirmed_flush_lsn,restart_lsn,safe_wal_size,wal_status
FROM pg_replication_slots WHERE slot_type='logical';
```

把 tip 的差值除以时间得到产生速率 G，把 confirmed_flush_lsn 的差值除以时间得到确认速率 C。使用 pg_wal_lsn_diff 计算字节。假设 G 为 12 MiB/s，暂停 30 秒会积压 360 MiB。

| C | 每秒净变化 | 从恢复开始到追平 |
| --- | --- | --- |
| 18 MiB/s | 减少 6 MiB | 60 秒 |
| 12 MiB/s | 不变 | 仍积压 360 MiB |
| 6 MiB/s | 增加 6 MiB | 需要改变负载或能力 |

```mermaid
flowchart LR
 A[累计生成] --> C[未确认距离]
 B[累计确认] --> C
 C --> D{消费比生成快吗}
 D -->|是| E[距离除以净追赶速率]
 D -->|否| F[继续评估磁盘和负载]
```

## 哪条线决定风险

如果 safe_wal_size 为 600 MiB，重启点暂时不动，按当前产生速率只有约 50 秒的余量。即使预计 60 秒后追平，也要在那之前检查保留边界。这个估算没有考虑段粒度、其他槽、归档和检查点。

safe_wal_size 为空时核对上限与槽状态，同时独立监控文件系统余量。即使槽保留没有配置上限，实际磁盘仍有限。

## 源码对照

- [src/backend/replication/logical/logical.c:LogicalConfirmReceivedLocation](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/logical.c#L1946)
- [src/backend/replication/slot.c:InvalidateObsoleteReplicationSlots](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/slot.c#L2069)

[报表停在昨天，先查网络还是锁](../triage/index.md)　·　[返回 L9](/learning/logical-replication/L9/)　·　[失效槽恢复：为什么不能只重建同名槽](../lost/index.md)
