---
date: 2026-12-29 15:01:00
author: growdu
description: "用两笔不同来源的变化检查级联传播，解释为什么只看 B 上的行无法预测 C 的结果。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# A 到 B 再到 C，数据在哪里停下

用两笔不同来源的变化检查级联传播，解释为什么只看 B 上的行无法预测 C 的结果。

[交互推演](/labs/logical-replication/#origin) · PostgreSQL 18.7 · L10 第 2 讲

## 在中间节点做两组对照

B 既订阅 A，又为 C 发布。B 需要能逻辑解码并维护自己的逻辑槽。三端预建同名表，A 和 B 各有发布。C 每轮使用独立的空目标和槽，先完成建链再写新行。

```sql
-- 在 C 核对本轮请求
SELECT subname,suborigin,subslotname FROM pg_subscription;
-- 在 B 核对输出范围
SELECT pubname,tablename,rowfilter FROM pg_publication_tables;
```

```mermaid
flowchart LR
 A[A 本地写入] --> B[B 回放并记录来源]
 B --> D{C 请求来源}
 D -->|any| C[可转发]
 D -->|none| X[过滤]
 E[B 本地写入] --> C
```

保持发布规则允许两笔 INSERT。在 A 写 11，在 B 本地写 22。若 C 请求 any，预期可以收到 11 和 22。若 C 请求 none，预期只收到 22。切换选项不会自动撤销已经复制的旧行。

## 诊断顺序

先确认 A 的变化已经在 B 提交，随后检查 B 的发布成员、过滤谓词和 C 的来源选项。最后核对 C 的表同步状态和日志。两跳属于两条 WAL 历史，不能把 C 的 received_lsn 和 A 的当前地址直接相减。

当 A 同时直连 C 时，必须避免同一业务键沿两条允许传播的路径到达。不然一次合法插入也可能触发目标端重复键。

## 源码对照

- [src/backend/replication/pgoutput/pgoutput.c:pgoutput_origin_filter](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/pgoutput/pgoutput.c#L1772)
- [src/backend/replication/logical/worker.c:run_apply_worker](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/worker.c#L4616)

[两个站点都能写，如何避免循环](../bidirectional/index.md)　·　[返回 L10](/learning/logical-replication/L10/)　·　[一对多和多对一怎样分配槽](../fan/index.md)
