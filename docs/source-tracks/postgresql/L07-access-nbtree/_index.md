---
title: "B-tree 与 Hash 索引"
description: "B-tree 与 Hash 索引：能说清 B-tree 怎么分裂、怎么并发、可见性怎么参与。"
cascade:
  categories:
    - B-tree 与 Hash 索引
tags:
  - B-tree 与 Hash 索引
---

# B-tree 与 Hash 索引

能说清 B-tree 怎么分裂、怎么并发、可见性怎么参与。

> **本阶段的目标**：能说清 B-tree 怎么分裂、怎么并发、可见性怎么参与。

这一段对应 PostgreSQL 源码的 `access/nbtree` 模块。

