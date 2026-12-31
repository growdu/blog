---
date: 2026-12-29 11:01:00
author: growdu
categories:
  - PostgreSQL 逻辑复制
tags:
  - PostgreSQL
  - 逻辑复制
  - durability
description: "两次重启订阅端，沿提交 WAL、Origin 和反馈映射定位恢复起点。"
---

# 崩溃恢复：本地提交、刷盘和远端反馈

> PG18 故障恢复实验 · 第 2 / 3 篇 · [从环境准备开始](../pg18-atomicity/index.md)

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | PostgreSQL 18.7 · 崩溃恢复 | 2026-12-29 |

订单 41 已经在报表库可见。假设业务库还没收到最新反馈，报表库就崩溃了。重新连接时从哪里开始？为什么不能直接拿 pg_stat_subscription.received_lsn 当恢复起点？

## 一、把四个事件分开

在[恢复实验](/labs/logical-replication/#recovery)切换到“刷盘后中断”。这次不去争抢锁，停在本地提交和本地刷盘两步之间。

| 事件 | 证据 | 单独能否证明持久化 |
| --- | --- | --- |
| 收到消息 | received_lsn 推进 | 不能，事务可能还没结束 |
| 本地提交可见 | 新查询看到订单 | 异步提交时 WAL 可能尚未刷盘 |
| 本地提交 WAL 已刷盘 | 本地 flush 位置覆盖对应提交 | 在正常持久化配置下可以判断该提交已持久 |
| 发布端收到确认 | 槽 confirmed_flush_lsn 前进 | 还要区分槽内存状态和槽文件 |

实验显式使用 `synchronous_commit=on`，确保这次观察的是提交已持久的路径。默认异步路径可能存在更长的可见与持久之间的时间差。页面把事件拆开便于理解，真实进程的采样不一定能分别捕获它们。

```mermaid
sequenceDiagram
  participant P as 发布端
  participant A as Apply
  participant W as 本地 WAL
  participant O as Origin
  P->>A: 提交结束位置 R
  A->>W: 带来源信息的本地提交
  A->>O: 登记 R 与本地 L
  W-->>A: 刷盘覆盖 L
  A-->>P: 反馈远端进度
  Note over A,O: 实例异常退出和恢复
  W->>O: 重做需要恢复的提交
  O-->>A: 提供重连的远端位置
```

## 二、选对比较对象

在 S 的测试库运行。该查询面向普通 apply 已有本地提交的场景。先用 [Origin 入门](../pg18-origin/index.md) 确认来源名的构造方式。

```sql
SELECT s.subname, o.remote_lsn, o.local_lsn,
       pg_current_wal_flush_lsn() AS local_flush,
       o.local_lsn <= pg_current_wal_flush_lsn() AS covered
FROM pg_subscription s
JOIN pg_replication_origin_status o
  ON o.external_id = 'pg_' || s.oid::text
WHERE s.subname = 'crash_sub';
```

两个 local 值都来自 S。remote_lsn 属于 P，要和 P 的位置比较。先确认正在看的进度对应哪笔事务，还要保证没有其他写入把样本推进到下一笔。

这条查询在刷盘之后可以得到 true。若要证明反馈已到达，还需在 P 查另一份证据。

```sql
SELECT active, restart_lsn, confirmed_flush_lsn
FROM pg_replication_slots WHERE slot_name = 'crash_sub';
```

## 三、重启两次，观察三个检查点

这里的三个检查点是实验的观察时刻。使用第一篇的 `tools/pg18-logical-recovery.sh` 连续运行，脚本先制造提交前中断，恢复追平后再检查 WAL 刷盘，然后第二次异常停止 S。

```text
Blocked: 0|0
Recovered: 1|1 origin=0/1757550
After durable restart: 1|1 origin=0/1757550
```

第二次启动后，订单和回执都还在，Origin 的远端位置仍为 0/1757550。脚本随后在 P 写入订单 42，等 S 读到它才删除订阅。这样能排除旧数据恰好还在、后续复制已经停住的情况。

这组观测没有强行控制反馈包到达的时刻。它验证的是已持久提交和来源进度能跨实例恢复，不能据此断言第二次中断时发布端一定没收到反馈。

## 四、读懂两份进度记录

在 PG18 的 `src/backend/replication/logical/worker.c` 中，找到以下位置。

| 行号 | 工作 |
| --- | --- |
| 2301 | 把远端 end_lsn 交给本地提交路径 |
| 2314 | 用 store_flush_position 记录远端结束位置与本地提交结束位置 |
| 3530 | 读取本地 WAL 已刷盘位置 |
| 3901 | 计算发送反馈需要的位置 |
| 3939 | 写入反馈消息的 flush 字段 |
| 4616 | 启动时读取 Origin 进度 |
| 4482 | 把远端进度填入复制请求的 startpoint |

内存中的位置对应关系用于计算反馈。Origin 用于记录已回放的来源进度。待刷盘队列为空时，send_feedback 还可让反馈追到接收位置，例如收到的 WAL 并没有需要本地写入的变化。不能要求槽的确认点始终等于某一条 Origin 记录。

```mermaid
flowchart TD
  A[本地提交] --> B[记录远端和本地提交位置]
  B --> C[检查本地刷盘位置]
  C --> D[发送反馈]
  A --> E[带来源的提交记录]
  E --> F[崩溃重做时恢复来源进度]
  F --> G[启动时读取远端起点]
```

再读 `src/backend/access/transam/xact.c:RecordTransactionCommit` 和同文件的 `xact_redo_commit`。前者推进会话的复制来源进度，后者在重做携带来源信息的提交时调用 replorigin_advance。进程退出后可借助持久状态和 WAL 重做恢复，内存反馈队列无需原样保留。

## 五、重连时两个位置如何配合

在 `src/backend/replication/logical/logical.c:CreateDecodingContext`，发布端比较请求起点和槽确认位置。请求比槽确认位置更旧时，不能强迫该槽重新提供已确认的历史。若请求更靠后，则正常解码按请求过滤输出。解码器仍可能从更早的 restart_lsn 读 WAL 以重建上下文。

这条规则依赖双方正确维护进度。若人为推进槽、替换数据库、恢复了不同时间点的备份或切换到另一条历史，首先核验数据基线。不要把取较大位置当作修复任何不一致的通用操作。

## 复盘清单

1. received_lsn 前进但业务数据还没有变化，事务是否已提交，是否被过滤？
2. 数据可见以后，本地的 local_lsn 是否已被刷盘覆盖？
3. 重连以后，旧键是否保持唯一，新写入的键能否继续复制？

参考 [PG18 复制来源](https://www.postgresql.org/docs/18/replication-origins.html)。

[逻辑复制合集](/learning/logical-replication/)　·　[上一篇 · 回放原子性：第二张表被锁住，第一行可见吗](../pg18-atomicity/index.md)　·　[下一篇 · 消息重发：为什么同一条 INSERT 收到两次](../../L3-protocol/pg18-redelivery/index.md)
