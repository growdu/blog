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

## 主线章节

| 章 | 章节 | 回答什么问题 |
| --- | --- | --- |
| 16 | [B-tree 的分裂与并发、Hash 索引的实现](./learning-path/16-btree-hash-internals.md) | 索引自己怎么维护？分裂与并发怎么控制？ |

> 主线一共 25 章，顺序见[这条线的落地页](../_index.md)。
