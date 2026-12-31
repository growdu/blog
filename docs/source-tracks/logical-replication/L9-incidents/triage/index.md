---
date: 2026-12-29 14:00:00
author: growdu
description: "同一个查询结果可能来自没有新订单、连接中断或事务等待。以一条确定提交的业务键建立排查顺序。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# 报表停在昨天，先查网络还是锁

同一个查询结果可能来自没有新订单、连接中断或事务等待。以一条确定提交的业务键建立排查顺序。

[交互推演](/labs/logical-replication/#outage) · PostgreSQL 18.7 · L9 第 1 讲

## 在订阅端定位进程

假定发布端已提交符合过滤条件的订单，目标表完成初始同步。用自动提交模式在 S 间隔几秒观察同一订阅。

```sql
SELECT s.subname,s.subenabled,w.worker_type,w.pid,
       w.last_msg_receipt_time,a.wait_event_type,a.wait_event,
       pg_blocking_pids(w.pid) AS blockers
FROM pg_subscription s
LEFT JOIN pg_stat_subscription w ON w.subid=s.oid
LEFT JOIN pg_stat_activity a ON a.pid=w.pid
WHERE s.subdbid=(SELECT oid FROM pg_database WHERE datname=current_database());
```

```mermaid
flowchart TD
 A[唯一标记行缺失] --> B{主 apply 有 PID 吗}
 B -->|无| C[核对启用状态和启动日志]
 B -->|有| D{存在阻塞者吗}
 D -->|有| E[核对持锁事务]
 D -->|无| F[检查连接与过滤条件]
```

## 设计两个对照

先用隔离订阅的 DISABLE 和 ENABLE 模拟消费暂停。此时连接会主动关闭。真正的网络黑洞可能让双方仍保留 PID，直至超时。记录两端最后一次消息、连接错误和发送进程状态，不要把暂停实验称为网络分区实测。

再用仓库的 tools/pg18-logical-recovery.sh 持有第二张表的锁。此时 pg_blocking_pids 会指出等待关系。即使最后一次消息越来越旧，根因也可能在订阅端。先查持锁会话所属任务和事务年龄，避免盲目终止长事务。

## 验收

恢复后检查旧标记、新标记和同一事务中的关联行。只看到进程重新出现还无法证明数据已经追平。

## 源码对照

- [src/backend/replication/logical/worker.c:apply_handle_insert](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/worker.c#L2428)
- [src/backend/replication/logical/worker.c:LogicalRepApplyLoop](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/worker.c#L3737)

[返回 L9](/learning/logical-replication/L9/)　·　[WAL 每秒增长 12 MiB，多久会追平](../budget/index.md)
