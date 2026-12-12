---
title: "内置命令与 DDL"
description: "内置命令与 DDL：能说清一条 DDL 命令在命令层、catalog、磁盘之间怎么走完一圈。"
cascade:
  categories:
    - 内置命令与 DDL
tags:
  - 内置命令与 DDL
---

# 内置命令与 DDL

能说清一条 DDL 命令在命令层、catalog、磁盘之间怎么走完一圈。

> **本系列的目标**：能说清一条 DDL 命令在命令层、catalog、磁盘之间怎么走完一圈。

这一段对应 PostgreSQL 源码的 `commands` 模块。

## 主线章节

| 章 | 章节 | 回答什么问题 |
| --- | --- | --- |
| 19 | [DDL 的全链路：从命令分派到落盘](./learning-path/19-ddl-execution-path.md) | 一条 DDL 怎么从 SQL 文本走到磁盘上？ |

> 主线一共 25 章，顺序见[这条线的落地页](../_index.md)。
