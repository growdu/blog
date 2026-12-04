---
title: "订阅端 apply 与 DDL 同步"
description: "订阅端 apply 与 DDL 同步：能说清订阅端怎么 apply 一条变更、冲突怎么检测、DDL 怎么同步。"
cascade:
  categories:
    - 订阅端 apply 与 DDL 同步
tags:
  - 订阅端 apply 与 DDL 同步
---

# 订阅端 apply 与 DDL 同步

能说清订阅端怎么 apply 一条变更、冲突怎么检测、DDL 怎么同步。

> **本阶段的目标**：能说清订阅端怎么 apply 一条变更、冲突怎么检测、DDL 怎么同步。

这一段对应 PostgreSQL 源码的 `replication/apply` 模块。

