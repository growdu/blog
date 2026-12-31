---
date: 2026-12-29 14:03:00
author: growdu
description: "对照正常切换和 immediate 停止，检查物理重放、逻辑槽持久化与订阅重连的证据。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# 旧主突然退出，怎样证明新主能接管

对照正常切换和 immediate 停止，检查物理重放、逻辑槽持久化与订阅重连的证据。

[交互推演](/labs/logical-replication/#failover) · PostgreSQL 18.7 · L9 第 4 讲

## 只改变停止方式

仓库根目录执行下列两条命令，每次都创建独立三节点环境。停止动作只针对脚本自己的旧主。

```bash
bash tools/pg18-logical-failover.sh planned
bash tools/pg18-logical-failover.sh crash
```

两次均先确认订阅看到了 101，暂停订阅后写入 102。确认物理备库重放赶到测试位置、逻辑槽可用。第二次对旧主执行 immediate 停止，随后提升备库。

```text
Before promotion: standby={101,102} subscriber={101} fence=0/3004D90
Caught up: {101,102}
New primary: {101,102,103} subscriber={101,102,103}
```

上面是一次 PG18.7 异常退出实验的日志。第三行来自提升后新插入的 103。每次的 LSN 都可能变化。

```mermaid
sequenceDiagram
 participant P as 旧主
 participant B as 候选主
 participant S as 订阅
 P->>B: 已重放订单 102
 Note over P: immediate 停止
 B->>B: 提升并验证可写
 S->>B: 使用原槽重连
 B-->>S: 补齐 102 再接收 103
```

## 如果完全不知道旧主的最后位置

这次实验预先验证了 102 的持久性。意外断电时未必有这个条件。先隔离旧主，查候选库接收和重放的最后位置，再与客户端确认记录、外部订单日志和其他副本比对。无法证明已确认写入全部保留时，要列出需要业务对账的时间段。

synchronized_standby_slots 约束逻辑流发送，不能替业务事务选择同步提交策略。故障恢复后还要重建物理冗余并确认下一次可接管。

## 源码对照

- [src/backend/replication/logical/slotsync.c:update_and_persist_local_synced_slot](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/slotsync.c#L630)
- [src/backend/replication/walsender.c:NeedToWaitForStandbys](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/walsender.c#L1796)

[失效槽恢复：为什么不能只重建同名槽](../lost/index.md)　·　[返回 L9](/learning/logical-replication/L9/)　·　[同样三行订单，怎样查出错键和错值](../reconcile/index.md)
