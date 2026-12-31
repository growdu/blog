---
date: 2026-12-29 15:02:00
author: growdu
description: "让一个消费者暂停，检查其他链路能否推进，以及最慢链路会怎样影响整个集群。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# 一对多和多对一怎样分配槽

让一个消费者暂停，检查其他链路能否推进，以及最慢链路会怎样影响整个集群。

[交互推演](/labs/logical-replication/#fan) · PostgreSQL 18.7 · L10 第 3 讲

## 一对多先算保留区间

A 对 B、C 分别使用独立的槽。假定两个槽的 restart_lsn 分别为 0/100 和 0/280，A 的末端为 0/300。分别相差 512 和 128 字节。同一份 WAL 段可以同时服务两个槽，不能简单把两个距离相加。

```sql
SELECT slot_name,active,restart_lsn,
       pg_wal_lsn_diff(pg_current_wal_lsn(),restart_lsn) AS distance
FROM pg_replication_slots
ORDER BY restart_lsn NULLS LAST;
```

```mermaid
flowchart TD
 A -->|槽 B| B
 A -->|槽 C| C
 B -->|暂停影响| D[源端保留压力]
```

B 暂停时 C 通常还能继续消费。但两个发送进程共享源端的 CPU、存储和网络，磁盘耗尽会影响整个业务。还要把初始同步使用的额外槽和连接纳入预算。

## 多对一要换个问题

A 和 B 都写入 C 时，两份订阅有各自的事务顺序。若 A 提供商品主数据，B 提供销售流水，C 可能先看到流水。可先落入两个暂存模式，通过业务批次确定可发布范围。

做一次反例。让两端都写 id=1，若目标只有单列主键，第二次插入可能失败。把站点纳入身份后，仍要同步修改应用查询和外键。不能只给目标加一列，期待复制协议替你填站点值。

## 源码对照

- [src/backend/replication/slot.c:InvalidateObsoleteReplicationSlots](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/slot.c#L2069)
- [src/backend/replication/logical/logical.c:LogicalConfirmReceivedLocation](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/logical.c#L1917)

[A 到 B 再到 C，数据在哪里停下](../cascade/index.md)　·　[返回 L10](/learning/logical-replication/L10/)　·　[谁在读取源表，谁在写入目标表](../identity/index.md)
