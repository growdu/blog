---
date: 2026-12-29 11:00:00
author: growdu
categories:
  - PostgreSQL 逻辑复制
tags:
  - PostgreSQL
  - 逻辑复制
  - atomicity
description: "用两张表、一次锁等待和订阅端异常停止，验证同一订阅的事务边界。"
---

# 回放原子性：第二张表被锁住，第一行可见吗

> PG18 故障恢复实验 · 第 1 / 3 篇 · 发布端 P 与订阅端 S

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | PostgreSQL 18.7 · 回放原子性 | 2026-12-29 |

订单 41 和它的回执在业务库一起提交。报表库先写订单，写回执时却被锁挡住。此刻断开回放进程，明天会不会看到一张没有回执的订单？

先做[崩溃恢复实验](/labs/logical-replication/#recovery)，选“提交前中断”。把进度停在等待锁，分别回答两个问题。进程做过哪些写入？旁观者能查到几行？

## 一、怎样证明原子性

只在复制结束后查两张表，无法排除中间短暂出现半笔事务的可能。我们需要把 apply 停在两次写入之间，再从另一个会话检查。

本组实验用 PG18.7，源码基线为 `fc1dbe144d2`。两张表都是普通持久表，属于同一发布和同一订阅，均已进入 r 状态。关闭 streaming，排除并行回放分支。

在博客仓库根目录，用非 root 账号执行[配套脚本](https://github.com/growdu/blog/blob/master/tools/pg18-logical-recovery.sh)。确保 PATH 中 postgres、initdb、pg_ctl 和 psql 来自同一套 PG18 安装。

```bash
postgres --version
bash tools/pg18-logical-recovery.sh
```

脚本为每次运行创建私有临时目录，在其中初始化两个实例，关闭 TCP 监听。它会异常停止这些临时实例，退出时关闭仍在运行的数据库，保留目录和日志供核对。不要把异常停止步骤移到现有数据库上。

## 二、让第二次写入等待

P 表示发布端，S 表示订阅端。下面把脚本拆开讲，SQL 用于理解各会话的职责。两端各有这两张空表。

```sql
CREATE TABLE sale(id int PRIMARY KEY);
CREATE TABLE receipt(id int PRIMARY KEY);
```

先在 S 的独立会话持有表锁。SHARE 和写入需要的 RowExclusiveLock 冲突，普通 SELECT 仍可通过。脚本用休眠保持会话，最多等 60 秒。

```sql
BEGIN;
LOCK TABLE receipt IN SHARE MODE;
SELECT pg_sleep(60);
```

在 P 只提交一笔事务。两条语句若分别自动提交，就会改变问题本身。

```sql
BEGIN;
INSERT INTO sale VALUES (41);
INSERT INTO receipt VALUES (41);
COMMIT;
```

```mermaid
sequenceDiagram
  participant P as 发布端
  participant A as Apply
  participant L as 持锁会话
  participant Q as 旁观者
  L->>L: 锁住 receipt
  P->>A: 事务 41 的两条 INSERT
  A->>A: 写 sale
  A->>L: 等待 receipt 写锁
  Q->>Q: 同一快照查到 0 和 0
  Note over A,L: 订阅端实例异常退出
  A->>A: 恢复后重新处理完整事务
  Q->>Q: 新快照查到 1 和 1
```

## 三、用锁和查询两份证据定位

在 S 的观察会话里查询等待者。脚本轮询直到发现 apply 正在等待指定关系的锁，避免凭固定延时猜测进度。

```sql
SELECT s.pid, l.mode, l.granted, pg_blocking_pids(s.pid)
FROM pg_stat_subscription s JOIN pg_locks l USING (pid)
WHERE s.subname = 'crash_sub'
  AND l.relation = 'receipt'::regclass
  AND NOT l.granted;
```

再用一条查询读两张表。两个子查询共享语句快照，避免刚好在两次 SELECT 之间发生提交。

```sql
SELECT (SELECT count(*) FROM sale WHERE id=41) AS orders,
       (SELECT count(*) FROM receipt WHERE id=41) AS receipts;
```

PG18.7 实测等待期间返回 0 和 0。脚本此时用 immediate 模式停止 S，重新启动后等到同一键能在两表联结，结果为 1 和 1。原持锁会话也随实例退出，重试时阻塞条件已经消失。

## 四、为什么第一行没有单独生效

INSERT 处理在 `src/backend/replication/logical/worker.c:apply_handle_insert` 里请求目标关系的写锁，普通表写入交给 `src/backend/replication/logical/worker.c:ExecSimpleRelationInsert`。第一次执行能通过，第二次在打开回执表时等待。

真正决定事务可见性的是后面的 `apply_handle_commit_internal`。沿 `src/backend/replication/logical/worker.c:apply_handle_commit_internal` 读到 CommitTransactionCommand。即使第一行的修改已经产生本地 WAL，缺少有效提交的事务也不会因为数据页写盘而变成已提交。

```mermaid
flowchart TD
  A[收到一笔远端事务] --> B[本地事务处理多条变化]
  B --> C{提交结果是否持久}
  C -->|提交前退出| D[旧来源进度重新获取]
  C -->|已持久| E[恢复本地提交和来源进度]
```

## 五、换个条件，结论还成立吗

| 改动 | 对实验结论的影响 |
| --- | --- |
| 两张表分属两个订阅 | 存在两个独立提交边界，可能先看见一边 |
| 一张表还在初始复制 | 每张表有自己的同步阶段，先等全部就绪 |
| 过滤掉回执 | 发布的事务本来就没有这条回执 |
| 修改缺失的目标行 | 某些冲突可以跳过，要查冲突类型 |
| 触发器调用外部接口 | 远端服务的副作用不受本地 MVCC 回滚保护 |

同一订阅保证已纳入回放的本地修改按事务提交。它不能代替源表和目标表之间的业务核对。

自测时把两条 INSERT 的顺序交换，预言等待时哪一次写入已执行。两表依然都读到 0，但这次会先卡在回执表。相同查询结果不一定对应相同的执行位置。

## 参考资料

[PG18 逻辑复制架构](https://www.postgresql.org/docs/18/logical-replication-architecture.html)介绍了初始同步和后续 apply 的分工。进一步对照[冲突实验](/labs/logical-replication/#conflict)，比较可跳过的缺行和导致事务失败的唯一键冲突。

[逻辑复制合集](/learning/logical-replication/)　·　[下一篇 · 崩溃恢复：本地提交、刷盘和远端反馈](../pg18-durability/index.md)
