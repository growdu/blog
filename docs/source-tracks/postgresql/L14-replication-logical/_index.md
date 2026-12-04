---
title: "逻辑复制解码"
description: "逻辑复制解码：能说清 WAL 怎么被解码成变更流、事务怎么被重组。"
cascade:
  categories:
    - 逻辑复制解码
tags:
  - 逻辑复制解码
---

# 逻辑复制解码

能说清 WAL 怎么被解码成变更流、事务怎么被重组。

> **本阶段的目标**：能说清 WAL 怎么被解码成变更流、事务怎么被重组。

这一段对应 PostgreSQL 源码的 `replication/logical` 模块。

