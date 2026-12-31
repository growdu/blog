---
date: 2026-12-29 10:02:00
author: growdu
categories:
  - PostgreSQL 逻辑复制
tags:
  - PostgreSQL
  - 逻辑复制
  - slot
description: "暂停报表库并写入门店 8，核对重连、反馈、WAL 保留量和槽失效风险。"
---

# 复制槽实操：暂停订阅后数据去哪了

> PG18 双库实验 · 第 3 / 5 篇 · [从环境准备开始](../../L1-start/pg18-publication/index.md)

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | PostgreSQL 18.7 · 复制槽实操 | 2026-12-29 |

门店 7 已经同步。现在暂停报表库，在业务库插入门店 8。没有进程连接的这段时间，发布端靠什么保存恢复所需的信息？

## 一、先把连接和槽对上

在 S 查询订阅真正使用的槽名。默认同名，本例是 `lr_sub`。若配置过 slot_name，下面的查询也需要相应调整。

```sql
SELECT subname, subslotname, subenabled
FROM pg_subscription WHERE subname = 'lr_sub';
```

在 P 反复使用这条采样 SQL。每次执行都记录采样时间。示例针对可写主库。

```sql
WITH sample AS (
  SELECT clock_timestamp() AS sampled_at,
         pg_current_wal_lsn() AS tip
)
SELECT sampled_at, slot_name, database, plugin,
       active, active_pid, restart_lsn, confirmed_flush_lsn,
       wal_status, safe_wal_size, invalidation_reason,
       pg_wal_lsn_diff(tip, confirmed_flush_lsn) AS unconfirmed_bytes,
       pg_wal_lsn_diff(tip, restart_lsn) AS restart_distance
FROM pg_replication_slots CROSS JOIN sample
WHERE slot_name = 'lr_sub';
```

核对 database 和 plugin。本例应当看到源数据库和 pgoutput。逻辑槽与数据库关联，同一集群内槽名唯一。即使发布相同，两个独立消费者也应维护各自的进度。

## 二、暂停、写入、恢复

在 S 执行，等 P 上的 active 变成 false。

```sql
ALTER SUBSCRIPTION lr_sub DISABLE;
```

PG18.7 这次采样得到了下列值。LSN 是实例自己的 WAL 地址，复现实验时数字会变。

```text
active    confirmed_flush_lsn    restart_lsn
f         0/17677A8              0/1767770
```

在 P 提交门店 8，重复采样。观察订阅端断开时 WAL 末端可以继续向前。

```sql
INSERT INTO public.lr_shop VALUES (8);
```

在 S 执行。先查一次，再恢复，最后一条查询重复执行到出现 8。

```sql
SELECT * FROM public.lr_shop ORDER BY id;
ALTER SUBSCRIPTION lr_sub ENABLE;
SELECT * FROM public.lr_shop ORDER BY id;
```

应从一行变为两行。再次查询 P，等 active 恢复。反馈有自己的发送节奏，不能要求 SELECT 看见 8 的瞬间，P 就已收到新的刷盘位置。

```mermaid
sequenceDiagram
  participant P as 发布端
  participant R as 主槽
  participant S as 订阅端
  S->>R: 断开连接
  P->>P: 提交门店 8 的 WAL
  R->>R: 保留解码所需的起点
  S->>R: 重新请求逻辑流
  P-->>S: 解码并发送变化
  S->>P: 持久化进度反馈
```

## 三、两个位置之间差了什么

```sql
SELECT pg_wal_lsn_diff('0/17677A8','0/1767770') AS distance;
```

结果是 56 字节。这是确认位置领先重启位置的距离。它无法告诉你门店表还有多少行等待回放。

| 字段 | 谁在用 | 可以回答的问题 |
| --- | --- | --- |
| confirmed_flush_lsn | 逻辑消费者与发送端 | 消费者已确认到哪里 |
| restart_lsn | 解码器与 WAL 管理 | 恢复解码最早还需要哪里 |
| catalog_xmin | 目录清理 | 哪些历史目录版本可能仍被需要 |
| active_pid | 连接进程 | 当前是谁持有槽 |

解码器可能需要重读已确认位置之前的 WAL 来恢复长事务上下文。初始表同步还可能使用独立的同步槽。排查积压时先锁定正确的槽，避免把表同步进程当成主消费者。

## 四、动手找候选位置生效的瞬间

打开[复制槽实验](/labs/logical-replication/#slot)，选反馈到达，跳到末步。以下是教学地址，与前面的实测地址分开使用。

```mermaid
flowchart TD
  A[形成候选重启点] --> B{反馈达到候选门槛吗}
  B -->|否| C[保留原重启点]
  B -->|是| D[采用候选并清除候选字段]
  D --> E[结合其他保留条件决定文件回收]
```

依次拖到 0/27F、0/2FF、0/300。第一次确认点不会倒退，第二次确认点前进但重启点仍为 0/100，第三次才采用 0/240。

在 `src/include/replication/slot.h:ReplicationSlotPersistentData` 查看 ReplicationSlotPersistentData。

转到 `src/backend/replication/logical/logical.c:LogicalIncreaseRestartDecodingForSlot`，区分候选值和候选生效位置。再读同文件的 `LogicalConfirmReceivedLocation`，重点看 confirmed_flush 的推进条件和候选重启位置的生效判断。

若改变候选推进逻辑，至少测试过期反馈、门槛前一个字节、恰好到达和重启后重新解码。只观察最终能否追平，会漏掉提前释放 WAL 的错误。

## 五、暂停多久会有风险

在 P 先查实际保留策略。

```sql
SHOW max_slot_wal_keep_size;
SHOW idle_replication_slot_timeout;
```

若 safe_wal_size 有值，可用它除以近期整个集群的 WAL 生成速率粗估余量。若还有 6 GiB，速率为 12 MiB/s，约 512 秒。检查点、其他写入和负载变化都会影响结果，这个估算不能作为保证。

| 观察 | 下一步 |
| --- | --- |
| active 为 false | 判断是否计划暂停，确认订阅状态 |
| safe_wal_size 为空 | 结合上限和 wal_status 判断，不能当成零 |
| wal_status 为 unreserved | 尽快核查所需段是否仍存在 |
| wal_status 为 lost | 槽已不可用，规划一致性校验与重新同步 |
| 距离缩小但磁盘未释放 | 检查其他槽、归档、检查点和段文件回收条件 |

不要为了让曲线变好看手工推进正在使用的槽。越过尚未处理的位置会造成数据缺口。保持本例订阅运行，下一篇到 S 侧核对恢复进度。

参考 [PG18 复制槽视图](https://www.postgresql.org/docs/18/view-pg-replication-slots.html)。

[逻辑复制合集](/learning/logical-replication/)　·　[上一篇 · 订阅生命周期：从首次复制到新增表](../../L1-start/pg18-subscription/index.md)　·　[下一篇 · Replication Origin：两套 WAL 如何记录同一次提交](../../L4-apply/pg18-origin/index.md)
