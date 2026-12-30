---
date: 2026-12-29 12:00:00
author: growdu
categories:
  - PostgreSQL 逻辑复制
tags:
  - PostgreSQL
  - 逻辑复制
  - failover
description: "在 PG18 三节点上保留一笔未消费订单，验证切换后的历史补发与新增数据。"
---

# 主备切换：逻辑订阅怎样跟上新主库

> PG18 高可用实验 · 第 1 / 2 篇 · 旧主 P、备库 B 与订阅端 S

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | PostgreSQL 18.7 · 主备切换 | 2026-12-29 |

业务库 P 要停机维护。物理备库 B 有完整的订单表，报表库 S 通过逻辑复制只收订阅的表。提升 B 之后，S 能否接着收订单，还是要重新拷贝全表？

先打开[主备切换实验](/labs/logical-replication/#failover)，选择计划切换。把时间轴停在“留一笔”。如果 S 已经收到了所有数据，你怎样证明新主真的能补发旧事务？

## 一、用三个订单区分三个结论

| 订单 | 写入时间 | 想证明的事 |
| --- | --- | --- |
| 101 | 旧主正常服务时 | 基本复制链路可用 |
| 102 | 暂停订阅后、切换前 | 新主能提供切换前未消费的变化 |
| 103 | 切换并补齐以后 | 新主继续向旧订阅提供增量 |

这是一场计划内切换。旧主可控，没有其他写入者。突发断电、网络分区和自动选主需要另行验证。

```mermaid
flowchart LR
  P[旧主 P] -->|物理 WAL · ha_physical| B[备库 B]
  P -->|逻辑变化 · ha_sub| S[报表库 S]
  B -.->|向主库查询逻辑槽状态| P
  B -->|提升后由同名槽接管| S
```

## 二、在本机复现

在仓库根目录使用普通账号，把同一套 PostgreSQL 18 安装的 bin 目录放在 PATH 最前面。脚本创建三个全新的数据目录，仅监听私有目录内的 Unix 套接字。运行结束后关闭实例，保留日志和数据目录供复查。

```bash
postgres --version
bash tools/pg18-logical-failover.sh
```

[查看完整脚本](https://github.com/growdu/blog/blob/master/tools/pg18-logical-failover.sh)。下面用变量 P、B、S 表示三个节点。脚本使用临时目录、专用实验账号和独立端口，文中的连接地址需要换成实际值。

## 三、先建立物理备库

P 使用 `wal_level=logical`。在 P 和 S 各自创建 `ha_order(id int primary key)`，在 P 创建发布 ha_pub。先做基准备份，脚本用 `pg_basebackup -X stream -C -S ha_physical` 创建并使用物理槽。

在备份目录放置 standby.signal。B 使用以下参数启动，连接中显式填写数据库名，供同步逻辑槽的进程使用。

```ini
primary_conninfo = 'host=/path/to/socket port=55481 dbname=postgres user=lr_admin'
primary_slot_name = 'ha_physical'
hot_standby_feedback = on
sync_replication_slots = on
```

在 P 检查 ha_physical 已经活跃，然后配置等待它追赶。脚本在完成基准备份之后才给 P 设置这个参数，以免新主继承一个不存在的下游槽名。

```sql
SELECT slot_name, slot_type, active, restart_lsn
FROM pg_replication_slots WHERE slot_name = 'ha_physical';

ALTER SYSTEM SET synchronized_standby_slots = 'ha_physical';
SELECT pg_reload_conf();
SHOW synchronized_standby_slots;
```

两个容易看错的参数位于不同节点。B 的 sync_replication_slots 开启后台同步。P 的 synchronized_standby_slots 列出需要等待的物理槽，约束 failover 逻辑流的发送进度。物理备库掉线时，逻辑消费也可能被拖住。

## 四、再创建逻辑订阅

在 S 单独执行。

```sql
CREATE SUBSCRIPTION ha_sub
CONNECTION 'host=/path/to/socket port=55481 user=lr_admin dbname=postgres'
PUBLICATION ha_pub WITH (failover=true);
```

等 pg_subscription_rel 中 ha_order 为 r 后，在 P 插入 101，等 S 查到 101。在 B 验证逻辑槽满足接管条件。这里只处理一张已经完成初始同步的表。

```sql
SELECT EXISTS (
  SELECT FROM pg_replication_slots
  WHERE slot_name='ha_sub' AND database=current_database()
    AND plugin='pgoutput' AND failover AND synced
    AND NOT temporary AND invalidation_reason IS NULL
) AS slot_ready;
```

用 EXISTS 可以让槽缺失时明确返回 false。脚本在产生切换前最后一笔写入之后还会再查一次。若长时间不通过，先读[同步槽排障](../pg18-slotsync/index.md)。

## 五、故意留下一笔没消费的事务

在 S 停用订阅，等 P 上 ha_sub 的 active 变成 false。继续在 P 提交订单 102，取提交之后的 WAL 刷盘位置。本例使用默认同步提交，随后不再接收业务写入。

```sql
-- S
ALTER SUBSCRIPTION ha_sub DISABLE;

-- P，自动提交后另起一条查询
INSERT INTO ha_order VALUES (102);
SELECT pg_current_wal_flush_lsn();
```

这次得到 0/3004D90。在 B 用本次采样的实际值检查，等结果为 true。物理接收、持久化、重放是三个时刻，这里额外要求重放追到选定位置。

```sql
SELECT pg_last_wal_replay_lsn() >= '0/3004D90'::pg_lsn AS replay_ready;
SELECT array_agg(id ORDER BY id) FROM ha_order;
```

此时 B 有 101 和 102，S 只有 101。先停止并隔离旧主，再提升 B，确认 `pg_is_in_recovery()` 返回 false。生产系统必须另行确保旧主不会被自动拉起并接受写入。

```mermaid
sequenceDiagram
  participant P as 旧主
  participant B as 备库
  participant S as 订阅端
  S->>S: 暂停订阅
  P->>B: 重放订单 102
  Note over P,B: 停旧主，提升备库
  S->>B: 原订阅连接新主
  B-->>S: 补齐 102
  B->>B: 新增 103
  B-->>S: 继续发送 103
```

## 六、保留订阅，修改连接

在 S 单独执行以下语句。端口从 55481 改为 55482，订阅名、槽名和本地 Origin 都保留。

```sql
ALTER SUBSCRIPTION ha_sub CONNECTION
  'host=/path/to/socket port=55482 user=lr_admin dbname=postgres';
ALTER SUBSCRIPTION ha_sub ENABLE;
```

等 S 查到 102 后，在 B 写入 103。PG18.7 本次运行记录如下。

```text
ha_sub|t|f|t|0/3004CE0
Before promotion: standby={101,102} subscriber={101} fence=0/3004D90
Caught up: {101,102}
New primary: {101,102,103} subscriber={101,102,103}
```

第一行依次是槽名、synced、temporary、failover 和确认位置。逻辑确认点落在切换位置之前，正好留有未消费的变化。不要手动把槽推进到切换位置。

脚本最后删除实验订阅并确认新主上的逻辑槽消失。真实切换时保留订阅，还应恢复后续备库和物理槽保护，检查新主的等待列表、连接路由、备份和告警。

## 参考资料

[PG18 逻辑复制故障转移](https://www.postgresql.org/docs/18/logical-replication-failover.html)列出了订阅槽与表同步槽的核验步骤。重连时的位置选择见[本地提交与恢复](../../L4-apply/pg18-durability/index.md)。

[逻辑复制合集](/learning/logical-replication/)　·　[下一篇 · 故障转移槽排障：WAL 位置相同为什么还不能切换](../pg18-slotsync/index.md)
