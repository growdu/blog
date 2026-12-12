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

> **本系列的目标**：能说清订阅端怎么 apply 一条变更、冲突怎么检测、DDL 怎么同步。

这一段对应 PostgreSQL 源码的 `replication/logical` 模块 —— 订阅端 apply 的实现在 `src/backend/replication/logical/`（`worker.c`、`conflict.c`、`applyparallelworker.c`）。

## 这一段分几块

- **L15.1 AI 驱动的 DDL 设计**（7 篇）
- **L15.2 发布端与并行 apply 设计**（5 篇）
- **L15.3 SQL Server 适配与需求**（9 篇）
- **L15.4 订阅端 apply 与 DDL 同步（源码）**（1 篇）

## 主线章节

| 章 | 章节 | 回答什么问题 |
| --- | --- | --- |
| 23 | [订阅端 apply 与 DDL 同步](./learning-path/23-subscription-apply-and-ddl-sync.md) | 订阅端怎么 apply 一条变更？冲突怎么检测？ |

> 主线一共 25 章，顺序见[这条线的落地页](../_index.md)。
