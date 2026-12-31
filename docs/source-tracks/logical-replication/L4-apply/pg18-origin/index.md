---
date: 2026-12-29 10:03:00
author: growdu
categories:
  - PostgreSQL 逻辑复制
tags:
  - PostgreSQL
  - 逻辑复制
  - origin
description: "用两次 PG18 实测采样区分远端进度与本地提交位置，追踪 apply 提交和重连源码。"
---

# Replication Origin：两套 WAL 如何记录同一次提交

> PG18 双库实验 · 第 4 / 5 篇 · [从环境准备开始](../../L1-start/pg18-publication/index.md)

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | PostgreSQL 18.7 · Replication Origin | 2026-12-29 |

报表库接收了门店 8，随后进程重启。新进程怎么知道自己已经处理过哪些远端事务？如果发布端和订阅端各自写 WAL，应该记住哪一端的位置？

[交互实验 · 对照本地与远端的提交映射](/labs/logical-replication/#flush)

## 一、同一笔工作，有两个坐标

P 是业务库，S 是报表库。前一篇在 P 的槽上检查消费确认。本篇在 S 看 S 已经应用到 P 的什么位置，以及这笔工作对应 S 自己的哪个 WAL 位置。

```mermaid
flowchart LR
  A[P 的事务结束位置] --> B[S 上的 apply]
  B --> C[S 的本地提交位置]
  A --> D[remote_lsn]
  C --> E[local_lsn]
  D --> F[同一来源的回放进度]
  E --> F
```

`pg_replication_origin` 记录来源标识，`pg_replication_origin_status` 展示进度。来源的数字 ID 属于本地实例。内置订阅的主应用进程用订阅 OID 构造来源名，表同步期间还可能出现带表标识的名字。

## 二、记录第一次采样

在 S 等门店 7 和 8 都可见，确认两张表都就绪。以有视图读取权限的测试账号执行。

```sql
SELECT s.oid AS subid, s.subname,
       o.local_id, o.external_id, o.remote_lsn, o.local_lsn
FROM pg_subscription s
LEFT JOIN pg_replication_origin_status o
  ON o.external_id = 'pg_' || s.oid::text
WHERE s.subname = 'lr_sub'
  AND s.subdbid = (SELECT oid FROM pg_database
                    WHERE datname = current_database());
```

用 LEFT JOIN 保留没有匹配进度的订阅。若右侧为空，先查订阅是否真的应用过变化，再核对实际的来源名。手工创建的来源没有义务遵循内置命名规则。

```sql
SELECT roident, roname FROM pg_replication_origin;
SELECT * FROM pg_replication_origin_status;
```

## 三、只改一次金额

在 P 执行。前两篇中，订单 1 已经从 80 变为 110，本次更新前后都满足过滤条件。

```sql
UPDATE public.lr_sale SET amount = 130 WHERE id = 1;
```

回到 S，等待 gross 变为 260，再执行第一条采样 SQL。

```sql
SELECT id, amount, gross FROM public.lr_sale WHERE id = 1;
```

以下是 PG18.7 两次采样的实际结果。表中的 16391 是本次订阅的 OID。

| 采样 | external_id | remote_lsn | local_lsn |
| --- | --- | --- | --- |
| 门店 8 可见 | pg_16391 | 0/1767858 | 0/1762B40 |
| 积分变成 260 | pg_16391 | 0/1767928 | 0/1762C60 |

先按列算差值。即使没有实验环境，也可以直接运行下面的 SQL。

```sql
SELECT pg_wal_lsn_diff('0/1767928','0/1767858') AS p_bytes,
       pg_wal_lsn_diff('0/1762C60','0/1762B40') AS s_bytes;
```

P 推进 208 字节，S 推进 288 字节。两端写入不同的表结构、索引和事务记录，采样之间还可能有其他 WAL。这个差异不能用来断言丢了或重复了多少行。

## 四、从提交路径读到重连

```mermaid
sequenceDiagram
  participant P as 发布端
  participant A as Apply
  participant X as 本地事务
  participant O as Origin
  P->>A: COMMIT 携带 end_lsn
  A->>X: 设置来源位置并提交
  X->>O: 推进远端和本地位置
  A->>A: 保存反馈所需的映射
  A->>O: 重新启动时读取进度
  O-->>A: 返回远端位置
```

跟踪本例有本地写入的普通事务。为避免混入表同步或并行进程，先通过 pg_stat_subscription 确认主 apply 的 PID。

1. `src/backend/replication/logical/worker.c:apply_handle_commit_internal` 把远端 end_lsn 赋给 replorigin_session_origin_lsn，随后提交本地事务。这里要区分提交记录的起点和结束位置。
2. `src/backend/access/transam/xact.c:RecordTransactionCommit` 在提交路径调用 replorigin_session_advance，把本地 WAL 位置一并传入。
3. `src/backend/replication/logical/origin.c:ReplicationState` 定义 ReplicationState。同文件 `src/backend/replication/logical/origin.c:replorigin_session_advance` 在锁内分别判断两个位置是否应前进。
4. 回到 `src/backend/replication/logical/worker.c:apply_handle_commit_internal` 附近，store_flush_position 记录反馈需要的位置关系。这个步骤和保存来源进度用途不同。
5. `src/backend/replication/logical/worker.c:run_apply_worker` 在启动路径读取来源进度，继续追踪它如何用于发起复制请求。

### 读到进度就意味着落盘了吗

看 `src/backend/replication/logical/origin.c:replorigin_session_get_progress`。读取函数在锁内取出两个位置，需要刷盘时用本地位置调用 XLogFlush，最后返回远端位置。仅凭状态行更新，无法证明发布端已经收到这次刷盘反馈。

若要修改反馈逻辑，至少区分本地提交、刷盘、返回消息到达三个时刻。进程退出和整个实例崩溃也应分开测试。本篇只验证正常提交期间的进度变化。

## 五、别把来源过滤和恢复进度混在一起

假设 A 把订单发往 B，B 又把表发布给 C。C 订阅 B 时使用 `origin = none`，会要求 B 只发没有复制来源标记的变化。来自 A 的回放事务可能因此不会继续传播。默认 any 允许各种来源。

初始 COPY 读取的是已有数据，单看现存行通常无法知道它最早从哪来。因此就算增量过滤可以抑制某些循环，初始数据仍需要独立规划。双向写入还要解决主键分配和并发修改冲突。

| 现象 | 先查什么 |
| --- | --- |
| 有接收位置，来源没变 | 是否有属于本订阅并在本地提交的变化 |
| 来源前进，发布端确认稍慢 | 本地刷盘与反馈周期 |
| 查不到预想的 pg_ 名称 | 是否重建过订阅，OID 是否变化 |
| 只在首次复制看到其他来源的数据 | 核对初始 COPY 与增量 origin 规则 |

不要手工推进内置订阅的来源进度来消除延迟告警。它会改变后续恢复的依据。下一篇先保持订阅运行，再按步骤切换 two_phase。

参考 [PG18 Origin 进度视图](https://www.postgresql.org/docs/18/view-pg-replication-origin-status.html)。

[逻辑复制合集](/learning/logical-replication/)　·　[上一篇 · 复制槽实操：暂停订阅后数据去哪了](../../L3-protocol/pg18-slot/index.md)　·　[下一篇 · 两阶段提交：准备之后，报表库能看见什么](../pg18-two-phase/index.md)
