---
title: "执行器"
description: "执行器：能说清一条 SQL 从 parse 到 plan 到 execute 的每一步落在哪个节点。"
cascade:
  categories:
    - 执行器
tags:
  - 执行器
---

# 执行器

能说清一条 SQL 从 parse 到 plan 到 execute 的每一步落在哪个节点。

> **本系列的目标**：能说清一条 SQL 从 parse 到 plan 到 execute 的每一步落在哪个节点。

这一段对应 PostgreSQL 源码的 `executor` 模块。

## 主线章节

| 章 | 章节 | 回答什么问题 |
| --- | --- | --- |
| 03 | [查询执行全景](./learning-path/03-query-pipeline.md) | 一条 SQL 从解析到执行，中间经过哪几层？ |

> 主线一共 25 章，顺序见[这条线的落地页](../_index.md)。
