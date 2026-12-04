---
title: "系统目录"
description: "系统目录：能查清一个系统表与它的索引，并说清 syscache 与 relcache 怎么缓存它们。"
cascade:
  categories:
    - 系统目录
tags:
  - 系统目录
---

# 系统目录

能查清一个系统表与它的索引，并说清 syscache 与 relcache 怎么缓存它们。

> **本阶段的目标**：能查清一个系统表与它的索引，并说清 syscache 与 relcache 怎么缓存它们。

这一段对应 PostgreSQL 源码的 `catalog` 模块。

## 这一段分几块

- **L08.1 系统目录与存储**（3 篇）
- **L08.2 缓存与搜索路径**（4 篇）
- **L08.3 复制与分区目录**（2 篇）

