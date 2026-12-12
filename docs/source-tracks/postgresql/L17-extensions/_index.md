---
title: "扩展与插件机制"
description: "扩展与插件机制：能说清一个扩展怎么挂进 PG 的执行路径、钩子机制怎么工作。"
cascade:
  categories:
    - 扩展与插件机制
tags:
  - 扩展与插件机制
---

# 扩展与插件机制

能说清一个扩展怎么挂进 PG 的执行路径、钩子机制怎么工作。

> **本系列的目标**：能说清一个扩展怎么挂进 PG 的执行路径、钩子机制怎么工作。

这一段对应 PostgreSQL 源码的扩展子系统 —— `src/backend/commands/extension.c` 与 `src/include/commands/extension.h`。

## 这一段分几块

- **L17.1 扩展机制**（1 篇）
- **L17.2 扩展深潜**（9 篇）

## 主线章节

| 章 | 章节 | 回答什么问题 |
| --- | --- | --- |
| 21 | [扩展机制：hook、类型系统与 CREATE EXTENSION](./learning-path/21-extension-mechanism.md) | 一个扩展是怎么被 PostgreSQL 接进来的？ |

> 主线一共 25 章，顺序见[这条线的落地页](../_index.md)。
