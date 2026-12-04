---
title: "WAL、checkpoint 与恢复"
description: "WAL、checkpoint 与恢复：一次提交写了哪些 WAL 记录，崩溃恢复靠哪几个阶段把它重放回来。"
cascade:
  categories:
    - WAL、checkpoint 与恢复
tags:
  - WAL、checkpoint 与恢复
---

# WAL、checkpoint 与恢复

WAL、checkpoint 与恢复：一次提交写了哪些 WAL 记录，崩溃恢复靠哪几个阶段把它重放回来。

> **本阶段的目标**：一次提交落盘了什么，崩了以后怎么爬起来。

这一阶段回答两个问题：**提交那一刻到底往磁盘写了什么**，以及**进程被 kill 之后数据库怎么自己爬起来**。这两件事是同一套日志的两头 —— 写是为了能重放。

## 这一阶段的主线章节

| # | 章节 | 回答什么问题 |
| --- | --- | --- |
| 09 | [WAL 与恢复](./learning-path/09-wal-and-recovery.md) | 一次提交落盘了什么？ |
| 11 | [崩溃恢复深入](./learning-path/11-crash-recovery.md) | 崩了以后是怎么爬起来的？ |

每一段都是**两篇**：一篇起步文、一篇进阶文。先把起步文读完再动进阶文 —— 后者默认你已经知道前一章的落点。

## 延伸阅读

- [PostgreSQL WAL 记录类型完全指南：21 个 RMGR × 80+ 种记录的源码级拆解](./postgresql-wal-record-types/index.md) —— 21 个 RMGR × 80+ 种记录

## 其它材料

这一段里除主线与延伸阅读之外的 10 篇。它们各有各的用处（早期草稿、专题拆解、周边话题），但**不是这一段的读法** —— 要读就按上面那张表的两篇走。

- [BgWriter](./BgWriter.md)
- [checkpoint](./Checkpoint.md)
- [PostgreSQL 时间线解析](./PostgreSQL%20时间线解析.md)
- [WalWriter](./WalWriter.md)
- [PostgreSQL Checkpoint 机制浅析](./checkpoint机制浅析.md)
- [数据库数据完整性问题（块折断）](./full_page_writes/index.md)
- [pg_checksum](./pg_checksum.md)
- [wal机制浅析](./wal机制浅析.md)
- [xlog](./xlog.md)
- [数据库崩溃恢复](./数据库崩溃恢复.md)

## 下一阶段

L6「复制与高可用」：备库怎么追主库，复制槽挡住的是什么。

[← 回到 PostgreSQL 源码内核](../_index.md)
