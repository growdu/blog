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

> **本系列的目标**：能查清一个系统表与它的索引，并说清 syscache 与 relcache 怎么缓存它们。

这一段对应 PostgreSQL 源码的 `catalog` 模块。

## 这一段分几块

- **L08.1 系统目录与存储**（3 篇）
- **L08.2 缓存与搜索路径**（6 篇）
- **L08.3 复制与分区目录**（2 篇）

## 主线章节

| 章 | 章节 | 回答什么问题 |
| --- | --- | --- |
| 17 | [系统目录：一切皆表与两套缓存](./learning-path/17-catalog-caches.md) | 元数据存在哪、怎么被读进内存、失效怎么广播？ |

> 主线一共 25 章，顺序见[这条线的落地页](../_index.md)。
