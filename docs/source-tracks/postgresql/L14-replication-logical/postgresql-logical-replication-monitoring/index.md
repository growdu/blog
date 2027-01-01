---
description: "用三组只读查询区分表同步、进程等待、回放错误和发布端槽滞留，再做增量采样。"
---
# 逻辑复制：监控视图与诊断 SQL

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿，结合 PostgreSQL 18 dev 源码 + 6 张系统视图 + 8 个端到端可执行脚本 | 2026-08-27 |

> 开篇诊断按 PostgreSQL 18 整理。后面的历史脚本来自开发版本，跨实例时需要分开采样。可先补读以下专题。
>
> - [PostgreSQL 逻辑复制表的生命周期：从 `pg_replication_slots` 到 `pg_subscription_rel` 的全景图](../../L08-catalog/postgresql-logical-replication-tables-lifecycle/index.html)
> - [PostgreSQL 逻辑复制的 worker 模型：launcher、apply worker、tablesync worker 的进程拓扑](../postgresql-logical-replication-worker-model/index.html)
> - [PostgreSQL 逻辑复制 streaming 与 spill：从 reorderbuffer 到 `<subid>-<xid>.changes` 的全程真相](../postgresql-logical-replication-streaming-spill/index.html)
> - [PostgreSQL 逻辑复制订阅参数全解：从 run_as_owner 到 disable_on_error](../../L12-commands/postgresql-logical-replication-options/index.html)
> - [PostgreSQL 逻辑复制 spill 文件深度拆解：写-读-清 三阶段与 TPC-C 100WH 增长模型](../postgresql-logical-replication-spill-deep-dive/index.html)

## 订单仍是 100，先去哪里查？

沿用[双实例实验](../learning-path/13-logical-replication.md)。发布端已提交 120，报表库用新快照查询仍是 100。以下 SQL 均为只读。建议在自动提交模式下间隔几秒采样两次，对照同一订阅的进度和错误增量。

**第一站，确认订阅、表和进程。** 在订阅端目标数据库查询。即使进程未启动，也要保留订阅这一行。

```sql
SELECT s.subname, s.subenabled, s.subslotname, r.srsubstate,
       w.worker_type, w.pid, w.received_lsn, w.last_msg_receipt_time,
       a.wait_event_type, a.wait_event, pg_blocking_pids(w.pid) AS blockers
FROM pg_subscription s
LEFT JOIN pg_subscription_rel r ON r.srsubid = s.oid
  AND r.srrelid = to_regclass('public.orders')
LEFT JOIN pg_stat_subscription w ON w.subid = s.oid
LEFT JOIN pg_stat_activity a ON a.pid = w.pid
WHERE s.subdbid = (SELECT oid FROM pg_database WHERE datname = current_database())
  AND s.subname = 'orders_sub';
```

- 查不到订阅，先确认当前库和订阅名。表状态为空时核对目标表是否存在、是否加入订阅。
- 表还没到 r，结合表同步 worker、日志和下一条查询的同步错误计数定位。[推演 COPY 交接](/labs/logical-replication/#sync)。
- enabled 为真但没有主 apply PID，留意反复退出、连接异常和 worker 配额。若有多个 worker，分别查看，其他表的同步 worker 也可能出现在结果里。
- 有阻塞者时先查其事务和 SQL。等待某个锁与收到唯一键错误是两种不同情况。

**第二站，在订阅端区分反复失败与进度前进但数据缺失。**

```sql
SELECT subname, apply_error_count, sync_error_count, confl_insert_exists,
       confl_update_missing, confl_delete_missing, stats_reset
FROM pg_stat_subscription_stats WHERE subname = 'orders_sub';
```

同一事务反复失败会多次计数。若错误持续增长，按日志中的表、键、事务位置定位。若缺行计数增长，检查目标行和本地写入记录。即使所有位置都在前进，也要对照 publication 的过滤条件逐行核验。详见[冲突判例](../../L15-replication-apply/postgresql-apply-conflict-handling/index.md)。

**第三站，用第一站实际读到的 subslotname 回发布端找发送进程。** 示例使用默认槽名。订阅名称与槽名可以不同。

```sql
SELECT s.slot_name, s.active, s.wal_status, s.invalidation_reason,
       s.restart_lsn, s.confirmed_flush_lsn, p.state, p.sent_lsn, p.flush_lsn,
       pg_wal_lsn_diff(pg_current_wal_lsn(),s.restart_lsn) AS distance_bytes
FROM pg_replication_slots s
LEFT JOIN pg_stat_replication p ON p.pid = s.active_pid
WHERE s.slot_type = 'logical' AND s.slot_name = 'orders_sub';
```

该查询用于主库发布端。先看槽是否失效和是否活跃。若确认位置前进而 restart_lsn 落后，继续查长事务和解码重启点。[切换反馈中断](/labs/logical-replication/#slot)看看哪一条线会停下。distance_bytes 是发布端 WAL 地址距离，包含其他事务的 WAL，不能换算成剩余订单数、等待秒数或实际目录大小。

**恢复标准**。确认错误计数停止增长、目标表进入 r、同一事务涉及的行均符合预期。再提交一笔有唯一标识的新变化，验证它也能到达。此前缺失的历史行需要单独核对。

## 一、先看一张图：六视图 + 三表的总线

逻辑复制的监控数据源不是一张表，而是 publisher / subscriber 各自有 3 张视图 + 1 张目录表，**两条线在 `slot_name` 上握手**。把这条总线画清楚后，后面的 SQL 都是这条总线的不同视角。

```mermaid
flowchart TB
  subgraph PUB[Publisher 端]
    direction TB
    P_CAT["pg_replication_slots<br/>catalog: WAL 落点"]
    P_V1["pg_replication_slots (view)<br/>slot_name / restart_lsn /<br/>confirmed_flush_lsn / active / wal_status"]
    P_V2["pg_stat_replication<br/>walsender 实时 LSN + lag"]
    P_V3["pg_stat_replication_slots<br/>spill/stream/total 计数器"]

    P_CAT --> P_V1
  end

  subgraph SUB[Subscriber 端]
    direction TB
    S_CAT1["pg_subscription<br/>catalog: 一个订阅一行"]
    S_CAT2["pg_subscription_rel<br/>catalog: 一张表 state 一行"]
    S_V1["pg_stat_subscription<br/>worker 实时 LSN"]
    S_V2["pg_stat_subscription_stats<br/>apply/sync 错误 + 冲突计数"]

    S_CAT1 --> S_V1
    S_CAT1 --> S_V2
    S_CAT2 -.JOIN srrelid.-> S_V1
    S_CAT2 -.JOIN srsubid.-> S_V2
  end

  P_V1 -- "subslotname = slot_name<br/>(on sub side)" --> S_CAT1
  P_V3 -- "slot_name<br/>(on pub side)" --> P_CAT1["pg_replication_slots"]
  P_CAT1 -.-> P_V1

  classDef pub fill:#fce7f3,stroke:#be185d,color:#000
  classDef sub fill:#dcfce7,stroke:#15803d,color:#000
  classDef cat fill:#fef9c3,stroke:#a16207,color:#000

  class P_V1,P_V2,P_V3 pub
  class S_V1,S_V2 sub
  class P_CAT,S_CAT1,S_CAT2,P_CAT1 cat
```

> **这张图最重要的观察**：
>
> `pg_replication_slots` 是发布端视图。订阅端目录 `pg_subscription` 记录槽名和订阅配置。两个实例需要分别采样。
>
> 在订阅端，用 subid 对应 srsubid，表同步进程还可以用 relid 对应 srrelid。主 apply 没有专属的 relid。

---

## 二、Publisher 端：三视图逐字段精解

Publisher 端要回答的问题是 **"WAL 写到哪里、被谁消费、消费速度如何"**。三张视图分别答这三件事：

### 2.1 `pg_replication_slots` —— WAL 落点 + 保留位

`pg_replication_slots` 同时是 catalog 表和 view，**字段集合不同**。视图的字段如下，源码 `src/backend/catalog/system_views.sql`：

```sql
CREATE VIEW pg_replication_slots AS
    SELECT
        L.slot_name,
        L.plugin,
        L.slot_type,
        L.datoid,
        D.datname AS database,
        L.temporary,
        L.active,
        L.active_pid,
        L.xmin,
        L.catalog_xmin,
        L.restart_lsn,
        L.confirmed_flush_lsn,
        L.wal_status,
        L.safe_wal_size,
        L.two_phase,
        L.two_phase_at,
        L.inactive_since,
        L.conflicting,
        L.invalidation_reason,
        L.failover,
        L.synced
    FROM pg_get_replication_slots() AS L
            LEFT JOIN pg_database D ON (L.datoid = D.oid);
```

字段含义分四组：

| 分组 | 字段 | 监控意义 |
| --- | --- | --- |
| 身份 | `slot_name`, `plugin`, `slot_type`, `datoid`, `database` | 哪个 slot、output 插件、physical / logical |
| 实时 | `active`, `active_pid` | 是否在用、walsender PID |
| LSN | `restart_lsn`, `confirmed_flush_lsn` | 解码起点 / subscriber 已确认 flush |
| 健康 | `wal_status` (`reserved`/`extended`/`unreserved`/`lost`), `safe_wal_size`, `two_phase`, `inactive_since`, `conflicting`, `invalidation_reason`, `failover`, `synced` | WAL 是否会被回收、是否失效、是否备援 |

**监控必看三字段**：

- `restart_lsn` 与 `confirmed_flush_lsn` 之差 = **subscriber 没消费完的 WAL 字节数**。
- `wal_status = 'lost'` —— **致命**：subscriber 失联太久了，slot 对应的 WAL 已被回收，必须重建。
- `active = false` 且 `active_pid IS NULL` —— **无消费者**：WAL 在堆，但没人解码，最危险的隐性积压。

### 2.2 `pg_stat_replication` —— walsender 进程视角

`pg_stat_replication` 在逻辑复制场景下展示的是 publisher 端的 **walsender 后台进程**，4 个 LSN + 3 个 lag，源码 `src/backend/catalog/system_views.sql`：

```sql
CREATE VIEW pg_stat_replication AS
    SELECT
        S.pid, S.usesysid, U.rolname AS usename,
        S.application_name, S.client_addr, S.client_hostname, S.client_port,
        S.backend_start, S.backend_xmin,
        W.state, W.sent_lsn, W.write_lsn, W.flush_lsn, W.replay_lsn,
        W.write_lag, W.flush_lag, W.replay_lag,
        W.sync_priority, W.sync_state, W.reply_time
    FROM pg_stat_get_activity(NULL) AS S
        JOIN pg_stat_get_wal_senders() AS W ON (S.pid = W.pid)
        LEFT JOIN pg_authid AS U ON (S.usesysid = U.oid);
```

底层 SRF 在 `src/backend/replication/walsender.c:pg_stat_get_wal_senders` 的 `pg_stat_get_wal_senders()`，对每个 `WalSndCtl->walsnds[i]` 读 4 个共享内存 LSN：

| 字段 | 来源 | 含义 |
| --- | --- | --- |
| `sent_lsn` | `walsnd->sentPtr` (`walsender.c:WalSndGetStateString`) | publisher 已发到 TCP 缓冲的下一条 LSN |
| `write_lsn` | `walsnd->write` | subscriber 端 `walreceiver` 已写到本地 OS page cache |
| `flush_lsn` | `walsnd->flush` | subscriber 端已 fsync 到磁盘 |
| `replay_lsn` | `walsnd->apply` | 接收方反馈的 apply 位置，具体语义取决于客户端 |
| `write_lag`/`flush_lag`/`replay_lag` | `walsnd->writeLag` 等 | 时间维度滞后，pg 通过 `LagTrackerRead` 估算 |

内置订阅的 `worker.c` 在 `send_feedback` 中用 `writepos` 填写 apply 字段。反馈有时间差，想验证业务可见性，可以写入带唯一标识的测试行，在订阅端记录首次读到它的时刻。

### 2.3 `pg_stat_replication_slots` —— 出站插件的吞吐与 spill

这张视图是 2018 年 logical decoding streaming 引入后新增的，**只统计 logical slot**（`WHERE r.datoid IS NOT NULL` 过滤掉 physical slot），源码 `src/backend/catalog/system_views.sql`：

```sql
CREATE VIEW pg_stat_replication_slots AS
    SELECT
        s.slot_name, s.spill_txns, s.spill_count, s.spill_bytes,
        s.stream_txns, s.stream_count, s.stream_bytes,
        s.total_txns, s.total_bytes, s.stats_reset
    FROM pg_replication_slots as r,
        LATERAL pg_stat_get_replication_slot(slot_name) as s
    WHERE r.datoid IS NOT NULL; -- excluding physical slots
```

底层 SRF `pg_stat_get_replication_slot()` 在 `src/backend/utils/adt/pgstatfuncs.c:pg_stat_get_replication_slot`，从 `PgStat_StatReplSlotEntry` 拿数据。

字段含义：

| 字段 | 来源 | 含义 |
| --- | --- | --- |
| `spill_txns` / `spill_count` / `spill_bytes` | `reorderbuffer.c:ReorderBufferCheckMemoryLimit` | 触发过 spill 的事务数、spill 次数、spill 字节（写盘后的） |
| `stream_txns` / `stream_count` / `stream_bytes` | `reorderbuffer.c:ReorderBufferCanStream` | 走 streaming 协议直接发到 apply worker 的事务 / 次数 / 字节 |
| `total_txns` / `total_bytes` | `reorderbuffer.c:ReorderBufferIterTXNNext` / `reorderbuffer.c:ReorderBufferProcessTXN` | 解码事务数与字节数 |
| `stats_reset` | `pgstatfuncs.c:pg_stat_get_replication_slot` | 上次 `pg_stat_reset_replication_slot()` 时间 |

`spill_bytes + stream_bytes = total_bytes`。三者的**口径都在 publisher 端**，单位是**已解码且交付给 output 插件的字节**，不包含 publisher WAL 已生成但未解码部分（那部分用 `restart_lsn` 看）。

> **核心悖论**：这三组数字是**自上次 pgstat 报告以来的 delta**——`UpdateDecodingStats()` 上报完会立即清零（详见 §五）。所以"今天 spill 了多少"必须做**窗口差分**，不能直接读。
> 同系列 spill 专题：[streaming 与 spill](../postgresql-logical-replication-streaming-spill/index.html)、[spill 文件深度拆解](../postgresql-logical-replication-spill-deep-dive/index.html)。

---

## 三、Subscriber 端：四视图逐字段精解

Subscriber 端要回答 **"worker 在哪张表、跑到哪条 LSN、错了多少"**。三张视图 + 一张 catalog 共四份数据源。

### 3.1 `pg_subscription` —— 订阅元数据 catalog

`pg_subscription` 是 BKI catalog 表（共享），监控字段如 `subenabled`、`subslotname`、`subpublications` 等都在这。源码 `src/backend/catalog/system_views.sql`：

```sql
              subpasswordrequired, subrunasowner, subfailover,
              subslotname, subsynccommit, subpublications, suborigin)
    ON pg_subscription TO public;
```

订阅元数据不是监控主战场，但 **sub 是否 enabled、绑的是哪个 slot、订阅了哪些 publication**，是任何"为什么不动了"排查的入口。详见 [订阅参数全解](../../L12-commands/postgresql-logical-replication-options/index.html)。

### 3.2 `pg_subscription_rel` —— 每张表的状态机

这是 subscriber 端最重要的 catalog 表——**每一张订阅关系 = 一行**，存的是表的同步状态机 `srsubstate`。详见同系列 [表的生命周期](../../L08-catalog/postgresql-logical-replication-tables-lifecycle/index.html) §二。

目录里的五种状态如下。c 和 w 仅用于进程通信，见 `src/include/catalog/pg_subscription_rel.h:SUBREL_STATE_UNKNOWN`。

| 状态 | 含义 | 监控语义 |
| --- | --- | --- |
| `i` (INIT) | 已记录但未启动 | 排队中 |
| `d` (DATASYNC) | tablesync worker 正在 COPY | 初始同步进行中 |
| `f` (FINISHEDCOPY) | 初始 COPY 结束 | 可能仍在追赶 |
| `s` (SYNCDONE) | 表同步进程完成追赶 | 等主 apply 接管 |
| `r` (READY) | 同步完成，正常接收 | 健康 |


非 r 表需要结合持续时间、进程和日志判断。同步期间这些状态都是正常的。

### 3.3 `pg_stat_subscription` —— worker 实时水位

这是 **worker 视角**，不是表视角。一行 = 一个 logical replication worker 进程（launcher / apply / tablesync / parallel apply），源码 `src/backend/catalog/system_views.sql`：

```sql
CREATE VIEW pg_stat_subscription AS
    SELECT
        su.oid AS subid, su.subname,
        st.worker_type, st.pid, st.leader_pid, st.relid,
        st.received_lsn, st.last_msg_send_time, st.last_msg_receipt_time,
        st.latest_end_lsn, st.latest_end_time
    FROM pg_subscription su
            LEFT JOIN pg_stat_get_subscription(NULL) st
                      ON (st.subid = su.oid);
```

底层 SRF `pg_stat_get_subscription()` 在 `src/backend/replication/logical/launcher.c:pg_stat_get_subscription`，**不是扫 catalog，是扫 `LogicalRepCtx->workers[]` 共享内存数组**。

```mermaid
flowchart LR
  L["LogicalRepCtx->workers[]<br/>(共享内存柔性数组)"]:::mem --> SRF["pg_stat_get_subscription()<br/>launcher.c:1301"]
  SRF --> V["pg_stat_subscription view"]

  classDef mem fill:#fef9c3,stroke:#a16207,color:#000
```

字段映射（看底层 `LogicalRepWorker` struct 字段）：

| view 字段 | `LogicalRepWorker` 字段 | 文件:行 | 含义 |
| --- | --- | --- | --- |
| `subid` | `subid` | `worker_internal.h:relid` | 订阅 OID |
| `worker_type` | `type` | `worker_internal.h:LogicalRepWorker` | apply / parallel apply / table synchronization |
| `pid` | `proc->pid` | `launcher.c:pg_stat_get_subscription` | worker 后端 PID |
| `leader_pid` | `leader_pid` | `worker_internal.h:leader_pid` | 仅 parallel apply 有值，指向 leader |
| `relid` | `relid` | `worker_internal.h:relstate_lsn` | **仅 tablesync worker 有值**；apply worker 这列 NULL |
| `received_lsn` | `last_lsn` | `pg_stat_get_subscription` | worker 收到的最后一条 LSN，由 `UpdateWorkerStats()` 写 |
| last_msg_send_time | last_send_time | `worker.c` | 最近收到的消息在发送端的发送时间 |

| `last_msg_receipt_time` | `last_recv_time` | `launcher.c:pg_stat_get_subscription` | worker 上次收到消息时间 |
| latest_end_lsn | reply_lsn | `worker.c` | 处理 keepalive 时记录的接收位置 |
| latest_end_time | reply_time | `worker.c` | 对应消息的发送时间 |


对照 PG18 的 `src/backend/replication/logical/worker.c:UpdateWorkerStats` 和它在 `src/backend/replication/logical/worker.c:LogicalRepApplyLoop` 里的调用。处理 keepalive 时更新 reply_lsn 与 reply_time，不能据此还原每笔事务的本地提交时刻。


### 3.4 `pg_stat_subscription_stats` —— 错误 + 冲突

这张视图统计**每个订阅累计**的错误和冲突，**不按 worker 分**，源码 `src/backend/catalog/system_views.sql`：

```sql
CREATE VIEW pg_stat_subscription_stats AS
    SELECT
        ss.subid, s.subname,
        ss.apply_error_count, ss.sync_error_count,
        ss.confl_insert_exists, ss.confl_update_origin_differs,
        ss.confl_update_exists, ss.confl_update_missing,
        ss.confl_delete_origin_differs, ss.confl_delete_missing,
        ss.confl_multiple_unique_conflicts,
        ss.stats_reset
    FROM pg_subscription as s,
         pg_stat_get_subscription_stats(s.oid) as ss;
```

底层 SRF `pg_stat_get_subscription_stats()` 在 `src/backend/utils/adt/pgstatfuncs.c:pg_stat_get_subscription_stats`，从 `PgStat_StatSubEntry` 读计数。

字段映射（看 `src/include/pgstat.h:PgStat_StatSubEntry` 的 struct）：

```c
typedef struct PgStat_StatSubEntry
{
    PgStat_Counter apply_error_count;
    PgStat_Counter sync_error_count;
    PgStat_Counter conflict_count[CONFLICT_NUM_TYPES];
    TimestampTz    stat_reset_timestamp;
} PgStat_StatSubEntry;
```

`CONFLICT_NUM_TYPES = CT_MULTIPLE_UNIQUE_CONFLICTS + 1 = 7`，对应 `src/include/replication/conflict.h:CT_INSERT_EXISTS` 的 7 种冲突类型：

| 字段 | enum | 触发场景 |
| --- | --- | --- |
| `confl_insert_exists` | `CT_INSERT_EXISTS` | INSERT 时远端 PK 已存在 |
| `confl_update_origin_differs` | `CT_UPDATE_ORIGIN_DIFFERS` | UPDATE 时远端 origin 与本端不同 |
| `confl_update_exists` | `CT_UPDATE_EXISTS` | UPDATE 时新值 PK 撞已有 |
| `confl_update_missing` | `CT_UPDATE_MISSING` | UPDATE 时被更新行不存在 |
| `confl_delete_origin_differs` | `CT_DELETE_ORIGIN_DIFFERS` | DELETE 时远端 origin 与本端不同 |
| `confl_delete_missing` | `CT_DELETE_MISSING` | DELETE 时被删除行不存在 |
| `confl_multiple_unique_conflicts` | `CT_MULTIPLE_UNIQUE_CONFLICTS` | 单条变更撞多个唯一约束 |

错误 / 冲突上报路径：

- `apply_error_count` —— apply 错误，源码 `src/backend/replication/logical/worker.c:cleanup_subxact_info` 调 `pgstat_report_subscription_error(subid, true)`。
- `sync_error_count` —— tablesync 错误，源码 `src/backend/replication/logical/worker.c:ApplyWorkerMain` 调 `pgstat_report_subscription_error(subid, false)`。
- 冲突 —— `src/backend/replication/logical/conflict.c:ReportApplyConflict` 的 `ReportApplyConflict()` 内调 `pgstat_report_subscription_conflict(MySubscription->oid, type)`。

---

## 四、ReorderBuffer 清零后，为什么视图里的数字还在增加？

假设同一个槽先后落盘 8 MiB 和 4 MiB。上报两次后，本地计数器可以回到零，视图仍累计了 12 MiB。若从第一次上报后开始计时，300 秒内只增加了 4 MiB，窗口速率约为 13.65 KiB/s。

```mermaid
sequenceDiagram
    participant R as ReorderBuffer
    participant S as 槽统计
    participant Q as 监控查询
    R->>S: 上报 8 MiB
    Note over R: 清零本地计数
    S-->>Q: 第一次读取 8 MiB
    R->>S: 上报 4 MiB
    S-->>Q: 第二次读取 12 MiB
    Note over Q: 增量 4 MiB
```

按 PG18 源码跟踪一次统计更新。

1. 在 `src/backend/replication/logical/logical.c` 查 `UpdateDecodingStats`，看哪些计数从 ReorderBuffer 交给统计系统，以及何时清零。
2. 在 `src/backend/utils/activity/pgstat_replslot.c` 查 `pgstat_report_replslot`。重点读 `REPLSLOT_ACC(spill_bytes)` 的宏展开，统计层把收到的数字加到已有计数上。
3. 在 `src/backend/catalog/system_views.sql` 查 `pg_stat_replication_slots`。同一槽的两次采样要同时记录 `stats_reset`。跨重置或删槽重建的差值没有可比性。

`spill_bytes` 衡量解码过程中写到磁盘的数据量。`total_bytes` 统计解码处理的数据，不能简单用落盘字节加流式发送字节替代。参见 [PG18 统计视图](https://www.postgresql.org/docs/18/monitoring-stats.html#MONITORING-PG-STAT-REPLICATION-SLOTS-VIEW)。

## 五、速率计算的两个口径：byte 速率 vs transaction 速率

```mermaid
flowchart LR
  subgraph SRC[5 个 LSN 源 — 字节维度]
    P1[pg_replication_slots.restart_lsn]:::pub
    P2[pg_stat_replication.sent_lsn]:::pub
    P3[pg_stat_replication_slots.total_bytes<br/>累计值需差分]:::pub
    S1[pg_stat_subscription.received_lsn]:::sub
    S2[pg_stat_subscription.latest_end_lsn]:::sub
    CURR[pg_current_wal_lsn]:::now
  end

  subgraph FORMULA[速率公式]
    F1["pg_wal_lsn_diff(lsn_a, lsn_b)<br/>+ pg_size_pretty<br/>÷ EXTRACT(EPOCH)"]:::calc
  end

  subgraph OUT[输出 — 3 种业务视图]
    O1[lag 字节数<br/>pub→sub total]
    O2[5min 吞吐<br/>MB/s]
    O3[slot WAL retention<br/>pg_size 视图]
  end

  P1 --> F1
  P2 --> F1
  P3 --> F1
  S1 --> F1
  S2 --> F1
  CURR --> F1

  F1 --> O1
  F1 --> O2
  F1 --> O3

  classDef pub fill:#fce7f3,stroke:#be185d,color:#000
  classDef sub fill:#dcfce7,stroke:#15803d,color:#000
  classDef now fill:#fef9c3,stroke:#a16207,color:#000
  classDef calc fill:#dbeafe,stroke:#1d4ed8,color:#000
```

**监控逻辑复制速率有两个完全不同的口径**：

- **字节速率** —— WAL 生成速度、解码速度、传输速度。单位 MB/s。
- **事务速率** —— publisher commit 速度、apply worker 应用速度。单位 txn/s。

这两者**不是线性关系**：一个事务可能 100 字节也可能 100 MB，事务大 = 字节速率高但事务速率低；事务小 = 字节速率低但事务速率高。监控必须**两个口径都看**。

字节速率的可观测位：

| 字段 | 文件:行 | 粒度 | 含义 |
| --- | --- | --- | --- |
| `pg_replication_slots.restart_lsn` | `system_views.sql` | publisher 全部 WAL | 已生成 WAL 落点 |
| `pg_replication_slots.confirmed_flush_lsn` | `system_views.sql` | publisher 已被 subscriber flush | 已消费落点 |
| `pg_stat_replication.sent_lsn` | `system_views.sql` | walsender | publisher TCP 已发 |
| `pg_stat_subscription.received_lsn` | `system_views.sql` | apply worker | apply worker 已收 |
| `pg_stat_subscription.latest_end_lsn` | system_views.sql | apply worker | 最近报告给发送端的位置，不能单独证明业务行已可见 |

**速率公式**：`(LSN_after - LSN_before) / time_window_seconds`。`pg_wal_lsn_diff()` 在 `src/include/catalog/pg_proc.dat` 注册，返回 numeric；除法后用 `pg_size_pretty()` 人类友好显示。

事务速率的可观测位：

| 字段 | 来源 | 含义 |
| --- | --- | --- |
| `pg_stat_replication_slots.spill_txns` | `reorderbuffer.c:ReorderBufferCheckMemoryLimit` | publisher 触发 spill 的事务数 |
| `pg_stat_replication_slots.stream_txns` | `reorderbuffer.c:ReorderBufferSerializeChange` | publisher stream 的事务数 |
| `pg_stat_replication_slots.total_txns` | `reorderbuffer.c:ReorderBufferIterTXNNext` / `reorderbuffer.c:ReorderBufferProcessTXN` | publisher 解码的所有事务 |

`spill_txns + stream_txns ≠ total_txns`（某些事务可能两阶段混合或被双计数），所以**直接读 `total_txns` 做差分即可**。

---

## 六、8 个端到端可执行 SQL 脚本

8 个脚本按"日常体检 → 故障定位 → 性能调优"分组。下图给出"看哪个症状，跑哪个脚本"的快速索引：

```mermaid
flowchart TB
  subgraph DAILY[日常体检]
    A[症状：lag 数字多少？] --> A1[① 全链路一屏视图]
    B[症状：吞吐是否健康？] --> A2[② 5 分钟窗口吞吐]
    C[症状：slot 健康？] --> A3[⑧ slot 长跑体检]
  end

  subgraph TROUBLE[故障定位]
    F1[症状：某表卡 i/d/c/s？] --> B1[④ 同步状态机]
    F2[症状：apply 跑不动？] --> B2[⑤ worker 实时水位]
    F3[症状：出错 / 冲突？] --> B3[⑥ 错误冲突统计]
    F4[症状：spill 太多？] --> B4[⑦ spill / stream 健康]
  end

  subgraph PERF[性能调优]
    P1[症状：lag 大但不知哪段？] --> C1[③ 端到端 lag 4 段拼接]
  end

  classDef daily fill:#dcfce7,stroke:#15803d,color:#000
  classDef trouble fill:#fef9c3,stroke:#a16207,color:#000
  classDef perf fill:#dbeafe,stroke:#1d4ed8,color:#000

  class A1,A2,A3 daily
  class B1,B2,B3,B4 trouble
  class C1 perf
```

下面 8 个脚本按"日常体检 → 故障定位 → 性能调优"排列。**复制即可在 publisher 或 subscriber 端 psql 执行**——所有视图都要求 `pg_read_all_stats` 权限（默认 superuser）。
下面 8 个脚本按"日常体检 → 故障定位 → 性能调优"排列。**复制即可在 publisher 或 subscriber 端 psql 执行**——所有视图都要求 `pg_read_all_stats` 权限（默认 superuser）。

### 脚本 ① 按订阅定位进程和错误

在订阅端执行。无 PID 时先查是否停用。一个订阅的多行进程共享同一份订阅错误计数，汇总时不能重复累加。

```sql
SELECT s.subname, s.subenabled, s.subslotname, w.worker_type,
       w.pid, w.received_lsn, e.apply_error_count, e.sync_error_count
FROM pg_subscription s
LEFT JOIN pg_stat_subscription w ON w.subid=s.oid
LEFT JOIN pg_stat_subscription_stats e ON e.subid=s.oid
WHERE s.subdbid=(SELECT oid FROM pg_database WHERE datname=current_database());
```

拿到 subslotname 后再去发布端查脚本 ⑧。同名槽可能属于另一套集群，记录主机、数据库和采样时间。
### 脚本 ② 5 分钟窗口吞吐速率（字节 + 事务双口径）

在发布端同一个 psql 会话里执行，保持自动提交。先保存基线，五分钟后执行第二段。统计视图有刷新延迟，太短的采样窗口会放大波动。

```sql
CREATE TEMP TABLE lr_rate_t AS
SELECT statement_timestamp() AS sampled_at, slot_name, stats_reset,
       spill_bytes, stream_bytes, total_bytes, total_txns
FROM pg_stat_replication_slots;
```

```sql
WITH delta AS (
  SELECT n.slot_name,
         extract(epoch FROM statement_timestamp() - p.sampled_at) AS seconds,
         n.spill_bytes - p.spill_bytes AS spilled,
         n.stream_bytes - p.stream_bytes AS streamed,
         n.total_bytes - p.total_bytes AS decoded,
         n.total_txns - p.total_txns AS txns
  FROM pg_stat_replication_slots n JOIN lr_rate_t p USING (slot_name)
  WHERE n.stats_reset IS NOT DISTINCT FROM p.stats_reset
)
SELECT slot_name, seconds, pg_size_pretty(spilled) AS spill_in_window,
       pg_size_pretty(streamed) AS stream_in_window,
       round(decoded / seconds / 1048576, 3) AS decoded_mib_s,
       round(txns / seconds, 2) AS decoded_txn_s
FROM delta
WHERE seconds > 0 AND least(spilled, streamed, decoded, txns) >= 0
ORDER BY slot_name;
```

再次采样前删除本会话的 `pg_temp.lr_rate_t`，重新执行第一段。长期监控可将采样写入历史表，按实例、槽名和采样时间与上一条比较。已知发生过同名槽重建时重新取基线，即使重置时间和数值检查都通过也要丢弃跨重建窗口。

### 脚本 ③ 接收消息有多久没更新

订阅端执行。空闲时消息间隔也会增加，先确认源端有持续写入。要测端到端耗时，可用同一个客户端记录发布端提交返回到订阅端首次查询到唯一标记行的时间。轮询间隔会影响精度。

```sql
SELECT subname, pid, worker_type, received_lsn, latest_end_lsn,
       statement_timestamp()-last_msg_receipt_time AS since_message
FROM pg_stat_subscription WHERE worker_type='apply';
```

received_lsn 和 latest_end_lsn 描述复制通信进度。二者之差无法换算成尚未提交的业务数据量。用[刷盘映射实验](/labs/logical-replication/#flush)区分接收、本地提交与持久化反馈。
### 脚本 ④ 同步状态机分布（哪些表没准备好）

下图展示启用初始复制时的目录状态。

```mermaid
stateDiagram-v2
  [*] --> INIT : AddSubscriptionRelState / → srsubstate='i'
  INIT --> DATASYNC : tablesync worker 启动 / (max_logical_replication_workers 池)
  DATASYNC --> FINISHEDCOPY : COPY 完成 / UpdateSubscriptionRelState → 'f'
  FINISHEDCOPY --> SYNCDONE : 同步进程追赶完成 / tablesync finish lsn → 's'
  SYNCDONE --> READY : UpdateSubscriptionRelState → 'r'
  READY --> [*]

  INIT --> INIT : worker pool 满 / 等待 (queue)

```

每个订阅里有多少表处于 `i / d / f / s` 状态，是 tablesync worker 是否在工作的最直接信号：

```sql
SELECT
    s.subname,
    r.srsubstate,
    CASE r.srsubstate
        WHEN 'i' THEN 'INIT'
        WHEN 'd' THEN 'DATASYNC'
        WHEN 'f' THEN 'FINISHEDCOPY'
        WHEN 's' THEN 'SYNCDONE'
        WHEN 'r' THEN 'READY'
        ELSE 'UNKNOWN'
    END AS state_name,
    count(*) AS table_count,
    min(r.srsublsn) AS oldest_state_lsn,
    max(age(now(), xact_start)) AS oldest_txn_age
FROM pg_subscription s
JOIN pg_subscription_rel r ON r.srsubid = s.oid
LEFT JOIN pg_stat_activity act
       ON act.pid = (
           SELECT pid FROM pg_stat_subscription
           WHERE subid = s.oid AND relid = r.srrelid
       )
GROUP BY s.subname, r.srsubstate
ORDER BY s.subname, r.srsubstate;
```

连续采样检查表状态是否推进。大表在 d 状态可能停留很久，可结合 pg_stat_progress_copy 和进程等待进一步判断。

### 脚本 ⑤ 对照主进程与并行进程的等待

在订阅端按 leader_pid 找到关联进程。并行应用进程不直接从发布端接收消息，不能用它的 received_lsn 判断接收是否停滞。

```sql
SELECT w.subname, w.worker_type, w.pid, w.leader_pid,
       w.relid::regclass, a.state, a.wait_event_type, a.wait_event,
       pg_blocking_pids(w.pid) AS blockers
FROM pg_stat_subscription w
LEFT JOIN pg_stat_activity a ON a.pid=w.pid
WHERE w.pid IS NOT NULL;
```
### 脚本 ⑥ 错误 + 冲突统计全景

```sql
SELECT
    s.subname,
    ss.apply_error_count,
    ss.sync_error_count,
    ss.confl_insert_exists,
    ss.confl_update_origin_differs,
    ss.confl_update_exists,
    ss.confl_update_missing,
    ss.confl_delete_origin_differs,
    ss.confl_delete_missing,
    ss.confl_multiple_unique_conflicts,
    (ss.apply_error_count + ss.sync_error_count) AS total_errors,
    (ss.confl_insert_exists + ss.confl_update_exists +
     ss.confl_delete_missing + ss.confl_multiple_unique_conflicts)
        AS total_dml_conflicts,
    (ss.confl_update_origin_differs + ss.confl_delete_origin_differs)
        AS origin_differs_conflicts,
    extract(epoch from (now() - ss.stats_reset)) || ' s' AS stats_age,
    CASE
        WHEN ss.stats_reset IS NULL THEN 'NEVER_RESET'
        WHEN now() - ss.stats_reset > interval '30 days' THEN 'STALE_RESET'
        ELSE 'OK'
    END AS stats_reset_status
FROM pg_subscription s
JOIN pg_stat_subscription_stats ss ON ss.subid = s.oid
ORDER BY total_errors DESC, total_dml_conflicts DESC;
```

同一订阅比较两次采样，先核对 stats_reset。持续增加时按日志里的关系、键和事务结束位置排查。一次事务反复重试也能累计多次错误。
### 脚本 ⑦ spill / stream 健康度

`spill_*` 与 `stream_*` 两个字段的触发点：

```mermaid
flowchart TB
  subgraph PUB["Publisher 端 reorderbuffer.c"]
    RBS["ReorderBufferSerialize<br/>reorderbuffer.c:4036<br/>rb->spillBytes += size<br/>UpdateDecodingStats()"]:::spill
    STR["ReorderBufferStreamTXN<br/>reorderbuffer.c:4411<br/>rb->streamBytes += stream_bytes<br/>UpdateDecodingStats()"]:::stream
    RBT["rb->totalBytes += entry->txn->size<br/>reorderbuffer.c:1470, 2626"]:::total
  end

  Upd["UpdateDecodingStats<br/>logical.c:1954<br/>pgstat_report_replslot()"]:::upd

  PgStat[("pgstat 哈希表<br/>slot → PgStat_StatReplSlotEntry")]:::mem

  View["pg_stat_replication_slots<br/>spill_* / stream_* / total_*"]:::view

  RBS --> Upd
  STR --> Upd
  RBT --> Upd
  Upd -->|"清零 rb->spillBytes /<br/>rb->streamBytes /<br/>rb->totalBytes"| RBS
  Upd --> PgStat
  PgStat --> View

  classDef spill fill:#fce7f3,stroke:#be185d,color:#000
  classDef stream fill:#dcfce7,stroke:#15803d,color:#000
  classDef total fill:#fef9c3,stroke:#a16207,color:#000
  classDef upd fill:#dbeafe,stroke:#1d4ed8,color:#000
  classDef mem fill:#fef9c3,stroke:#a16207,color:#000
  classDef view fill:#dcfce7,stroke:#15803d,color:#000
```

```sql
SELECT
    slot_name,
    spill_txns, spill_count, spill_bytes,
    stream_txns, stream_count, stream_bytes,
    total_txns, total_bytes,
    CASE WHEN total_bytes > 0
         THEN round(100.0 * spill_bytes / total_bytes, 2)
         ELSE 0
    END AS spill_pct,
    CASE WHEN spill_count > 0
         THEN pg_size_pretty(spill_bytes::numeric / spill_count)
         ELSE '0 bytes'
    END AS avg_spill_size,
    CASE WHEN stream_count > 0
         THEN pg_size_pretty(stream_bytes::numeric / stream_count)
         ELSE '0 bytes'
    END AS avg_stream_size,
    extract(epoch from (now() - stats_reset)) || ' s' AS stats_age
FROM pg_stat_replication_slots
ORDER BY spill_bytes DESC;
```

**判断标准**：

- `spill_pct < 5%` —— 健康。
- `spill_pct > 30%` —— publisher 端大事务频繁，或 `logical_decoding_work_mem` 偏小。详见 [spill 文件深度拆解](../postgresql-logical-replication-spill-deep-dive/index.html)。
- `avg_spill_size > 1 GB` —— 单事务 spill 超大，**该事务就是 lag 飙升的元凶**，需要 `pg_stat_activity` 抓 publisher 端长事务。

### 脚本 ⑧ 发布端槽保留距离

```sql
SELECT slot_name, active, active_pid, inactive_since, wal_status,
       safe_wal_size, invalidation_reason,
       pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn) AS retained_distance,
       pg_wal_lsn_diff(pg_current_wal_lsn(), confirmed_flush_lsn) AS unconfirmed
FROM pg_replication_slots WHERE slot_type='logical';
```

inactive_since 记录最近变为非活动的时刻。safe_wal_size 为空时，先看 wal_status 和 max_slot_wal_keep_size。保留距离按 WAL 字节计，不等于目录里的文件大小。

## 七、持续采样

在两个 psql 会话分别执行脚本 ① 和 ⑧，使用 `\watch 5` 刷新。订阅未启用时，先了解维护计划。处于启用状态却没有 PID 时，查看进程额度与服务器日志。若进程正在等锁，按脚本 ⑤ 追踪阻塞者。
## 八、Prometheus + Grafana 接入

先核对采集器实际暴露的指标及标签。下面的名字用于示范，需要按采集规则替换。


```promql
# publisher 端单位时间字节速率（5min rate）
rate(pg_stat_replication_slots_total_bytes[5m])

# 端到端时延由外部探针测量，以下为自定义指标名
logical_replication_probe_seconds


# apply 错误累计（5min increase）
increase(pg_stat_subscription_stats_apply_error_count[5m])

# spill 占比
pg_stat_replication_slots_spill_bytes / pg_stat_replication_slots_total_bytes
```

Grafana 面板建议分组：

| Panel | 数据源 | 公式 |
| --- | --- | --- |
| 端到端延迟 | 标记行 | 同一观测端测量提交返回到目标可见的间隔 |
| Apply throughput | `pg_stat_replication_slots.total_bytes` | `rate(total_bytes[5m])` |
| Spill 占比 | `pg_stat_replication_slots.spill_bytes` | `spill_bytes / total_bytes` |
| Apply errors rate | `pg_stat_subscription_stats.apply_error_count` | `increase(apply_error_count[5m])` |
| Conflict rate | `pg_stat_subscription_stats.confl_*` | `increase(confl_*[5m])` |
| Sync state matrix | `pg_subscription_rel.srsubstate` | `count by (subname, srsubstate)` |

具体 dashboard JSON 见 Grafana 官方社区模板 `Logical Replication Dashboard for postgres_exporter`。

---

## 九、告警阈值推荐表

下面是 8 个核心指标的**生产推荐阈值**，按"健康 / 关注 / 告警 / 严重"四档。落地时直接抄：

| 指标 | 文件:行 | 健康 | 关注 | 告警 | 严重 | 排查方向 |
| --- | --- | --- | --- | --- | --- | --- |
| `total_lag` (字节) | script ① | < 100 MB | < 1 GB | < 10 GB | ≥ 10 GB | publisher 写入速度 / subscriber apply 性能 |
| `slot_wal_retention` | script ① | < 10 GB | < 50 GB | < `max_slot_wal_keep_size` | ≥ 阈值 | subscriber 是否停了 |
| `wal_status` | `system_views.sql` | `reserved` | `extended` | `unreserved` | `lost` | slot 失效，必须重建 |
| `apply_error_count` 5min | script ⑥ | 0 | < 5 | < 50 | ≥ 50 | 看 apply worker 日志 |
| `confl_*` 5min 任一 | script ⑥ | 0 | < 10 | < 100 | ≥ 100 | 双向写冲突 |
| `spill_pct` (窗口) | script ⑦ | < 5% | < 20% | < 50% | ≥ 50% | 大事务 / `logical_decoding_work_mem` 偏小 |
| `spill_count` 5min | script ⑦ | 0 | < 100 | < 10000 | ≥ 10000 | 同上 |
| `last_recv_age` (worker) | script ⑤ | < 60 s | < 5 min | < 30 min | ≥ 30 min | publisher 端是否在写 |

`wal_status = 'lost'` 是**唯一 P0**——其余 P1。

---

## 十、修改指南：在 `pg_stat_replication_slots` 加一列（如 `lag_spill_bytes`）

场景：你想给 pg_stat_replication_slots 加一列实时 lag-spill 字节数（`spill_bytes` / 距离上次 `stats_reset` 的时间）。本节给出完整 patch 路径。

### 10.1 改 catalog 头

修改 `src/include/catalog/pg_proc.dat`：

```text
# 没有现成 proc，新增
{ oid => '9999', descr => 'lag spill bytes',
  proname => 'pg_stat_get_slot_lag_spill', provolatile => 's',
  prorettype => 'int8',
  proargtypes => 'text',
  prosrc => 'pg_stat_get_slot_lag_spill' },
```

### 10.2 改 SRF 实现

修改 `src/backend/utils/adt/pgstatfuncs.c`，新增函数：

```c
Datum
pg_stat_get_slot_lag_spill(PG_FUNCTION_ARGS)
{
    text       *slotname_text = PG_GETARG_TEXT_P(0);
    NameData    slotname;
    PgStat_StatReplSlotEntry *slotent;
    TimestampTz now = GetCurrentTimestamp();

    namestrcpy(&slotname, text_to_cstring(slotname_text));
    slotent = pgstat_fetch_replslot(slotname);
    if (!slotent)
        PG_RETURN_NULL();

    /* pgstat 内部以 ms 累积；本字段示范用，仅取 spill_count */
    PG_RETURN_INT64(slotent->spill_count);
}
```

### 10.3 改 system_views.sql

修改 `src/backend/catalog/system_views.sql` 的视图：

```sql
CREATE VIEW pg_stat_replication_slots AS
    SELECT
        s.slot_name,
        s.spill_txns, s.spill_count, s.spill_bytes,
        s.stream_txns, s.stream_count, s.stream_bytes,
        s.total_txns, s.total_bytes, s.stats_reset,
        pg_stat_get_slot_lag_spill(s.slot_name) AS lag_spill_bytes  -- 新增
    FROM pg_replication_slots as r,
        LATERAL pg_stat_get_replication_slot(slot_name) as s
    WHERE r.datoid IS NOT NULL;
```

### 10.4 改 pg_proc.h

运行 `src/include/catalog/` 下的 `genbki.pl` 重新生成 `pg_proc.h`：

```bash
cd ~/cwork/postgresql/src/include/catalog/
perl genbki.pl --set-version=18 --output=pg_proc.h pg_proc.dat
```

### 10.5 编译并验证

```bash
cd ~/cwork/postgresql
make -j8
sudo make install
pg_ctl restart -D /var/lib/postgresql/data

psql -c "SELECT slot_name, lag_spill_bytes FROM pg_stat_replication_slots;"
```

完整 patch 涉及 4 个文件 + 重新生成头。**生产 fork 仓库**才会走这条路——社区用户用现成视图足矣。

---

## 十一、常见误区（5 个）

### 11.1 误区一：`pg_stat_replication_slots` 字段是"今天的累计"

统计值按槽累计，计算今天的增量需要保留零点基线，并处理期间的统计重置。

### 11.2 误区二：只看一个反馈位置就能知道延迟秒数

`replay_lsn` 可以反映内置逻辑订阅的反馈。`latest_end_lsn` 也是位置。两者都不能直接回答用户等了几秒，需结合业务探针、采样时间和 worker 状态。

### 11.3 误区三：`pg_stat_subscription` 一行 = 一张订阅表

**真相**：一行 = 一个 worker。apply worker / parallel apply worker / tablesync worker 各占一行，且每张表的 tablesync 是独立 worker。`pg_subscription_rel` 才是"一张表 = 一行"。

### 11.4 误区四：`spill_txns + stream_txns = total_txns`

**真相**：三者是不同口径的独立计数，存在重复计算（事务可同时 spill + stream）。想算真实事务速率，看 `total_txns` 差分即可，不要尝试反推。

### 11.5 误区五：`apply_error_count = sync_error_count` 等价于"出过错"

错误计数是历史值。启用 disable_on_error 后相关错误可停用整个订阅，否则失败进程通常退出并由后台重新启动。结合 subenabled、PID 和日志判断。

---

## 十二、监控场景案例：3 个真实场景的 SQL

### 场景 A："我现在 lag 是 5GB，是不是 publisher 端问题？"

```sql
-- publisher 端 → wire → subscriber 三段 lag，看哪段大
-- 跑脚本 ③
```

判定：
- `seg_pub_to_sent` 大 → publisher WAL 生成太快（CPU / 磁盘 / `wal_compression`）。
- `seg_sent_to_flush` 大 → 网络问题（带宽 / RTT）。
- `seg_flush_to_received` 大 → subscriber `wal_receiver_status_interval` 太大或 `max_wal_size` 触顶。
- `seg_received_to_applied` 大 → apply worker 性能 / 长事务。

### 场景 B："我表卡在 `srsubstate='i'` 了"

```sql
-- 1. 找到具体哪张表
SELECT r.srrelid::regclass, r.srsubstate, r.srsublsn
FROM pg_subscription_rel r WHERE r.srsubstate <> 'r';

-- 2. 看是否有对应 tablesync worker 在跑
SELECT pid, worker_type, relid::regclass, received_lsn
FROM pg_stat_subscription
WHERE worker_type = 'table synchronization';

-- 3. 看 tablesync worker 是否被 max_logical_replication_workers 限制
SHOW max_logical_replication_workers;
SELECT count(pid) AS active_workers FROM pg_stat_subscription;
```

本库进程数不能代表整个实例剩余名额。还要检查其他数据库、后台进程总量、每订阅同步上限和日志。

### 场景 C：唯一键冲突计数持续增加

```sql
SELECT subname, confl_insert_exists, stats_reset
FROM pg_stat_subscription_stats ORDER BY confl_insert_exists DESC LIMIT 5;
```

同一条冲突可能反复出现。按日志里的关系和键分别查两端业务数据。先弄清哪端拥有写入权，修复后再验证整笔事务。单看表的插入计数无法区分本地写入与复制回放。
## 十三、总结：一张图回忆全文

```mermaid
flowchart TB
  subgraph IN["输入信号"]
    I1[publisher WAL 生成]
    I2[subscriber apply]
  end

  subgraph P[Publisher 监控]
    P1[pg_replication_slots<br/>slot_wal_retention / wal_status]
    P2[pg_stat_replication<br/>sent_lsn / write/flush lag]
    P3[pg_stat_replication_slots<br/>spill_bytes / stream_bytes / total_bytes<br/>累计值需差分]
  end

  subgraph S[Subscriber 监控]
    S1[pg_subscription<br/>subenabled / subslotname]
    S2[pg_subscription_rel<br/>srsubstate]
    S3[pg_stat_subscription<br/>worker_type / received_lsn / latest_end_lsn]
    S4[pg_stat_subscription_stats<br/>apply_error / sync_error / 7 类冲突]
  end

  subgraph O[输出：脚本 8 件套]
    O1[① 一屏总览]
    O2[② 5min 吞吐]
    O3[③ 端到端 lag 拼接]
    O4[④ 同步状态机]
    O5[⑤ worker 水位]
    O6[⑥ 错误冲突]
    O7[⑦ spill 健康]
    O8[⑧ slot 体检]
  end

  I1 --> P
  I2 --> S
  P --> O
  S --> O
  O --> A[Prometheus + Grafana]
  O --> B[告警阈值表 8 指标]
  O --> C[bash watch 实时]
```

> **记住三件事**：
>
> 1. **`pg_stat_replication_slots` 的字段按槽累计**——做差分而不是直接读。
> 2. **4 段 lag 拼接**——`pub→sent→flush→received→applied`，每段对应不同调优方向。
> 3. **三视图分 publisher / subscriber**——监控必须两端都看。

---

## 十四、参考资料

### 源码引用（路径全部相对 `~/cwork/postgresql/`）

- `src/backend/catalog/system_views.sql` — `pg_stat_replication` 视图定义
- `src/backend/catalog/system_views.sql` — `pg_stat_subscription` 视图定义
- `src/backend/catalog/system_views.sql` — `pg_replication_slots` 视图定义
- `src/backend/catalog/system_views.sql` — `pg_stat_replication_slots` 视图定义
- `src/backend/catalog/system_views.sql` — `pg_subscription` catalog 列定义
- `src/backend/catalog/system_views.sql` — `pg_stat_subscription_stats` 视图定义
- `src/backend/replication/walsender.c:pg_stat_get_wal_senders` — `pg_stat_get_wal_senders()` SRF
- `src/backend/replication/walsender.c:WalSndGetStateString` — 读 `walsnd->sentPtr` 的位置
- `src/backend/replication/logical/launcher.c:pg_stat_get_subscription` — `pg_stat_get_subscription()` SRF
- `src/backend/replication/logical/logical.c:UpdateDecodingStats` — `UpdateDecodingStats()` 上报 + 清零
- `src/backend/replication/logical/reorderbuffer.c:ReorderBufferCheckMemoryLimit` — spill 路径上报
- `src/backend/replication/logical/reorderbuffer.c:ReorderBufferCanStream` — stream 路径上报
- `src/backend/replication/logical/worker.c:store_flush_position` — `store_flush_position()` 写 `lsn_mapping`
- `src/backend/replication/logical/worker.c:UpdateWorkerStats` — `UpdateWorkerStats()` 写 `last_lsn` / `reply_lsn`
- `src/backend/replication/logical/worker.c:LogicalRepApplyLoop` — `send_feedback()` 把 `reply_lsn` 发回 publisher
- `src/backend/replication/logical/worker.c:cleanup_subxact_info` — apply 错误上报
- `src/backend/replication/logical/worker.c:ApplyWorkerMain` — tablesync 错误上报
- `src/backend/replication/logical/conflict.c:ReportApplyConflict` — `ReportApplyConflict()` 冲突上报
- `src/backend/utils/adt/pgstatfuncs.c:pg_stat_get_replication_slot` — `pg_stat_get_replication_slot()` SRF
- `src/backend/utils/adt/pgstatfuncs.c:pg_stat_get_subscription_stats` — `pg_stat_get_subscription_stats()` SRF
- `src/backend/utils/activity/pgstat_subscription.c:pgstat_report_subscription_error` — `pgstat_report_subscription_error()`
- `src/backend/utils/activity/pgstat_subscription.c:pgstat_report_subscription_conflict` — `pgstat_report_subscription_conflict()`
- `src/include/catalog/pg_proc.dat` — `pg_current_wal_lsn()` 注册
- `src/include/catalog/pg_proc.dat` — `pg_wal_lsn_diff()` 注册
- `src/include/replication/worker_internal.h:LogicalRepWorker` — `LogicalRepWorker` 结构体
- `LogicalRepWorker` — `last_lsn` / `reply_lsn` / 时间字段
- `src/include/replication/conflict.h:CT_INSERT_EXISTS` — `ConflictType` enum
- `src/include/replication/conflict.h:CONFLICT_NUM_TYPES` — `CONFLICT_NUM_TYPES`
- `src/include/pgstat.h:PgStat_StatSubEntry` — `PgStat_StatSubEntry` 结构

### 同系列前文

- [PostgreSQL 逻辑复制表的生命周期：从 `pg_replication_slots` 到 `pg_subscription_rel` 的全景图](../../L08-catalog/postgresql-logical-replication-tables-lifecycle/index.html)
- [PostgreSQL 逻辑复制的 worker 模型：launcher、apply worker、tablesync worker 的进程拓扑](../postgresql-logical-replication-worker-model/index.html)
- [PostgreSQL 逻辑复制 streaming 与 spill：从 reorderbuffer 到 `<subid>-<xid>.changes` 的全程真相](../postgresql-logical-replication-streaming-spill/index.html)
- [PostgreSQL 逻辑复制订阅参数全解：从 run_as_owner 到 disable_on_error](../../L12-commands/postgresql-logical-replication-options/index.html)
- [PostgreSQL 逻辑复制 spill 文件深度拆解：写-读-清 三阶段与 TPC-C 100WH 增长模型](../postgresql-logical-replication-spill-deep-dive/index.html)
- [PostgreSQL 逻辑复制与分区表：DDL 同步与 apply worker 启动](../postgresql-logical-replication-with-partitioned-tables/index.html)
- [PostgreSQL 逻辑复制之 `publish_via_partition_root` 深度解析](../../L08-catalog/postgresql-logical-replication-publish-via-partition-root/index.html)
- [PostgreSQL 逻辑复制分区表 INSERT 流程：从 publisher 一行到 subscriber 叶分区的全程](../postgresql-logical-replication-partitioned-insert-flow/index.html)
- [PostgreSQL 逻辑复制 DDL 触发 apply worker：分区表同步全链路](../postgresql-logical-replication-ddl-trigger-apply-worker/index.html)
