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

> **本阶段的目标**：能说清隔离级别到底靠什么实现、行锁加在哪一层、死锁怎么检测。

这一段对应 PostgreSQL 源码的 `access/transam` 模块。

