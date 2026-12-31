---
date: 2026-12-29 16:00:00
author: growdu
description: "先搬一张有历史账单的表，再验证新写入，最后让目标端自己生成第一张账单号。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# PG14 到 PG18 的在线迁移演练

先搬一张有历史账单的表，再验证新写入，最后让目标端自己生成第一张账单号。

[交互推演](/labs/logical-replication/#cutover) · PostgreSQL 18.7 · L11 第 1 讲

## 复现 PG14.25 到 PG18.7

在仓库根目录把 PG18 安装的 bin 放在 PATH 最前面，指定旧版本绝对路径。脚本仅操作新建的临时集群。两端都使用 UTF8，主键为 serial，金额为整数。

```bash
PG14BIN=/absolute/path/to/pg14/bin bash tools/logical-replication/migrate.sh
```

源端创建第一张金额 100 的账单，目标端预建空表。订阅使用 streaming=off 和 binary=false，缩小协议差异。等单表就绪才追加第二张金额 120 的账单。目标端核验两行、总额 220。

```mermaid
flowchart LR
 A[预建兼容结构] --> B[初始 COPY]
 B --> C[新增账单 2]
 C --> D[停止源端写入并核对]
 D --> E[停订阅并设置序列]
 E --> F[新库生成 3]
```

## 为什么要先验证类型

文本协议仍依赖源端输出函数和目标端输入函数。扩展类型、排序规则和约束可能改变解析或唯一性判断。正式迁移前从每种业务表抽取边界值，在目标端做一次插入和读回对比。

本例只验证两个 PG 版本之间的普通表。PG14 源端不能因为订阅端变成 PG18 就自动获得新版本的生成列发布能力。DDL、角色、扩展和大对象单独清点。

## 回退分界

目标端第一次接受新写入之前，旧端仍是唯一写入源。若核验失败，先保持目标只读，恢复原写入入口。目标已接受写入后，需要捕获新增事务并回补旧端，单改连接地址会丢失这些写入。

## 源码对照

- [src/backend/commands/subscriptioncmds.c:CreateSubscription](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/commands/subscriptioncmds.c#L565)
- [src/backend/replication/logical/worker.c:apply_handle_insert_internal](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/worker.c#L2513)

[返回 L11](/learning/logical-replication/L11/)　·　[账单已经到 2，为什么下一次还会取到 1](../sequence/index.md)
