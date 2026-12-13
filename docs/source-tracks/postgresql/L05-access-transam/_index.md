---
title: "MVCC 与事务"
description: "MVCC 与事务：能说清隔离级别到底靠什么实现、行锁加在哪一层、死锁怎么检测。"
cascade:
  categories:
    - MVCC 与事务
tags:
  - MVCC 与事务
---

# MVCC 与事务

能说清隔离级别到底靠什么实现、行锁加在哪一层、死锁怎么检测。

> **本系列的目标**：能说清隔离级别到底靠什么实现、行锁加在哪一层、死锁怎么检测。

这一段对应 PostgreSQL 源码的 `access/transam` 模块。

## 这一段分几块

- **L05.1 MVCC 与可见性**（2 篇）
- **L05.2 锁机制**（4 篇）
- **L05.3 事务生命周期**（3 篇）

## 主线章节

| 章 | 章节 | 回答什么问题 |
| --- | --- | --- |
| 08 | [事务与锁：PostgreSQL 怎么管并发](./learning-path/08-locks-and-concurrency.md) | 行锁加在哪一层？ |

> 主线一共 25 章，顺序见[这条线的落地页](../_index.md)。
