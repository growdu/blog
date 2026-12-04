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

## 这一段分几块

- **L15.1 AI 驱动的 DDL 设计**（8 篇）
- **L15.2 发布端与并行 apply 设计**（6 篇）
- **L15.3 SQL Server 适配与需求**（10 篇）

