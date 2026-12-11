---
title: "WAL 记录与恢复"
description: "WAL 记录与恢复：能说清一次提交落盘了什么、崩了以后靠什么爬起来。"
cascade:
  categories:
    - WAL 记录与恢复
tags:
  - WAL 记录与恢复
---

# WAL 记录与恢复

能说清一次提交落盘了什么、崩了以后靠什么爬起来。

> **本阶段的目标**：能说清一次提交落盘了什么、崩了以后靠什么爬起来。

这一段对应 PostgreSQL 源码的 `access/transam` 模块 —— WAL 的实现在 `src/backend/access/transam/xlog*.c`。

## 这一段分几块

- **L09.1 WAL 写入与记录**（6 篇）
- **L09.2 崩溃恢复与时间线**（2 篇）

## 主线章节

| 章 | 章节 | 回答什么问题 |
| --- | --- | --- |
| 09 | [WAL 与恢复](./learning-path/09-wal-and-recovery.md) | 一次提交落盘了什么？ |
| 11 | [崩溃恢复深入](./learning-path/11-crash-recovery.md) | 崩了以后是怎么爬起来的？ |

> 主线一共 25 章，顺序见[这条线的落地页](../_index.md)。
