---
date: 2026-12-29 12:01:00
author: growdu
categories:
  - PostgreSQL 逻辑复制
tags:
  - PostgreSQL
  - 逻辑复制
  - slotsync
description: "从目录保留边界不匹配的实测日志追踪槽同步进程，检查接管前提与物理链路等待。"
---

# 故障转移槽排障：WAL 位置相同为什么还不能切换

> PG18 高可用实验 · 第 2 / 2 篇 · [从环境准备开始](../pg18-failover/index.md)

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | PostgreSQL 18.7 · 故障转移槽排障 | 2026-12-29 |

备库 B 已经重放订单 101，报表库 S 也能查到 101。为什么备库日志还在报告逻辑槽同步失败？

## 一、先看实际日志

在[三节点演练](../pg18-failover/index.md)中，PG18.7 一度拒绝持久化同步槽。把日志里的数字拆成两列，问题就清楚了。

| 保留条件 | 旧主 P 的逻辑槽需要 | 备库 B 当时能保证 |
| --- | --- | --- |
| WAL 起点 | 0/3002C00 | 0/3002C00 |
| catalog xmin | 753 | 754 |

两边 WAL 地址一样，备库能保证的目录历史却晚了一步。这里的事务号没有跨回卷。753 和 754 的差距不能换算成丢了一行数据，只说明旧主需要的历史范围没有得到保证。

为什么解码还要看目录？一条行记录本身无法解释当时所有列的定义。解码器要能访问正确版本的目录元组。若所需历史已经被清理，仅拿到同一段 WAL 也不够。

## 二、先查哪个节点

```mermaid
flowchart TD
  A[订阅端列出应接管的槽] --> B{备库有对应槽吗}
  B -->|没有| C[查连接、物理槽、后台进程]
  B -->|有| D{已持久且有效吗}
  D -->|否| E[查 WAL、目录边界和一致快照]
  D -->|是| F[核实备库进度和旧主隔离方案]
```

在 S 找订阅真正使用的槽。若自定义 slot_name，不能用订阅名代替。先明确本次切换涉及哪些发布端，避免混入其他集群的订阅。

```sql
SELECT subname, subslotname, subfailover
FROM pg_subscription
WHERE subname = 'ha_sub'
  AND subdbid = (SELECT oid FROM pg_database
                  WHERE datname = current_database());
```

在 P 和 B 分别执行下面这条查询。P 看远端要求，B 看槽是否已同步、是否仍是临时状态、有没有失效原因。

```sql
SELECT slot_name, slot_type, database, plugin,
       active, failover, synced, temporary,
       restart_lsn, confirmed_flush_lsn,
       catalog_xmin, invalidation_reason
FROM pg_replication_slots
WHERE slot_name IN ('ha_physical','ha_sub');
```

物理槽 ha_physical 属于 P。B 通过它接收物理流，B 上并不要求也有同名物理槽。B 上的同步逻辑槽在提升前没有普通订阅连接，不能用 active 一项判断接管能力。

在 B 核实以下参数和接收进度。另行确认上游连接配置包含有效 dbname，分享排障记录时不要输出完整连接串。

```sql
SHOW primary_slot_name;
SHOW hot_standby_feedback;
SHOW sync_replication_slots;
SELECT status, slot_name, flushed_lsn, latest_end_lsn
FROM pg_stat_wal_receiver;
SELECT pg_last_wal_replay_lsn();
```

## 三、为什么再等一次有时就好了

第一次同步失败后，脚本没有删除槽或重设进度。后台进程继续尝试。17:46:55 仍在报告目录边界不足，17:47:08 找到一致点，随后实测 synced 为真、temporary 为假、失效原因为空。这个时间间隔只属于这次运行。

在[互动实验](/labs/logical-replication/#failover)选择“目录版本不足”，再选“缺少一致快照”。第一种来自实测，第二种是依据源码构造的分支。两者都应暂停计划切换。

以 PG18 提交 `fc1dbe144d2` 为基准，在 `src/backend/replication/logical/slotsync.c` 中依次查看以下位置。

| 行号 | 要找的决定 |
| --- | --- |
| 1088 | ValidateSlotSyncParams 核对同步前提 |
| 837 | synchronize_slots 处理远端槽集合 |
| 653 | synchronize_one_slot 处理一个槽 |
| 589 | 更新本地同步槽并判断是否可持久化 |
| 605 附近 | 上游还需要更早历史时留下本地槽，等待再次尝试 |
| 620 附近 | 无法建立一致快照时给出日志 |
| 630 | 检查通过后调用 ReplicationSlotPersist |

```mermaid
sequenceDiagram
  participant B as 槽同步进程
  participant P as 发布端
  participant L as 备库本地槽
  B->>P: 读取需要同步的槽
  B->>L: 检查本地可保留范围
  L-->>B: 暂时不能保证目录历史
  B->>P: 下一轮重新读取
  B->>L: 检查一致快照并持久化
```

如果长期没有进展，应对照两端变化趋势。上游长期空闲时可由受控测试事务或逻辑消息产生新的 WAL，再观察消费确认与槽同步。物理流断开、连接配置错误或槽失效，需要先处理对应原因。手动调用 pg_sync_replication_slots() 适用于手动同步模式，不能和自动同步进程同时使用。

## 四、为什么物理备库慢，报表库也慢

到 P 的 `src/backend/replication/walsender.c:NeedToWaitForStandbys` 查看 NeedToWaitForStandbys。对于 failover 槽，发送端检查指定物理槽是否已经跟上。这有助于避免订阅端跑到候选主库前面，也会把物理链路的延迟带给逻辑链路。

```sql
SHOW synchronized_standby_slots;
SELECT r.application_name, r.state, r.flush_lsn, r.replay_lsn,
       s.slot_name, r.wait_event_type, r.wait_event
FROM (
  SELECT p.*, a.wait_event_type, a.wait_event
  FROM pg_stat_replication p JOIN pg_stat_activity a USING (pid)
) r
LEFT JOIN pg_replication_slots s ON s.active_pid = r.pid;
```

如果列表里有断连的物理槽，上面的活动连接查询可能根本看不到它。再单独查 pg_replication_slots 的 active。直接清空等待列表会改变故障转移保护，不能当成普通调优。

## 五、初始同步尚未完成怎么办

上一实验只在所有表为 r 后切换。若碰到部分表仍在初始同步，要按数据库检查 pg_subscription_rel，特别关注 f，即表数据已复制完成、后续同步还在交接的阶段。相应的表同步槽也可能需要接管。

```sql
SELECT s.subname, r.srrelid::regclass, r.srsubstate
FROM pg_subscription_rel r JOIN pg_subscription s ON s.oid=r.srsubid
WHERE s.subfailover AND r.srsubstate <> 'r';
```

若无法证明这些表的同步槽已就绪，计划切换应等到表同步结束再复核。多订阅场景必须对每个预期槽检查，不能只过滤已有的正常槽再统计数量。

## 验收清单

- 预期的主槽和必要的表同步槽全部能在目标备库找到。
- 切换前核对 synced、temporary、invalidation_reason 以及业务停止写入后的重放位置。
- 明确谁负责隔离旧主、切换连接和恢复后续物理保护。
- 切换后用一笔未消费的旧数据和一笔新写入分别验证。

对照 [PG18 槽同步条件](https://www.postgresql.org/docs/18/logicaldecoding-explanation.html)和[官方切换检查 SQL](https://www.postgresql.org/docs/18/logical-replication-failover.html)。

[逻辑复制合集](/learning/logical-replication/)　·　[上一篇 · 主备切换：逻辑订阅怎样跟上新主库](../pg18-failover/index.md)
