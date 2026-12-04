---
title: "事务、MVCC 与并发"
description: "事务、MVCC 与并发：快照怎么取、可见性怎么判、行锁与多版本链怎么维护。"
cascade:
  categories:
    - 事务、MVCC 与并发
tags:
  - 事务、MVCC 与并发
---

# 事务、MVCC 与并发

事务、MVCC 与并发：快照怎么取、可见性怎么判、行锁与多版本链怎么维护。

> **本阶段的目标**：隔离级别到底靠什么实现，行锁在哪一层加上去的。

这一阶段是 PostgreSQL 与其它数据库**分歧最大**的地方：同一份数据可以同时有多个版本，读不加锁，写靠多版本链把旧版本顶出去。隔离级别、行锁、死锁检测，都建立在这套机制上。

## 这一阶段的主线章节

| # | 章节 | 回答什么问题 |
| --- | --- | --- |
| 06 | [堆表与 MVCC](./learning-path/06-heap-and-mvcc.md) | 隔离级别到底靠什么实现？ |
| 08 | [事务、锁与并发](./learning-path/08-locks-and-concurrency.md) | 行锁加在哪一层？ |

每一段都是**两篇**：一篇起步文、一篇进阶文。先把起步文读完再动进阶文 —— 后者默认你已经知道前一章的落点。

## 延伸阅读

- [PostgreSQL 行锁机制源码级深度拆解：4 种锁模式 + xmax + MultiXact 的完整链路](./postgresql-row-lock-deep-dive/index.md) —— 4 种锁模式 + xmax + MultiXact
- [PostgreSQL Latch 机制详解：从一行 SetLatch 到 epoll 的内核之旅](./postgresql-latch-mechanism/index.md) —— 从 SetLatch 到 epoll
- [PostgreSQL 18 并行 Worker 机制全解：从 `ParallelContext` 到 `ParallelQueryMain` 的全链路](./postgresql-parallel-worker/index.md) —— 从 ParallelContext 到 ParallelQueryMain

## 其它材料

这一段里除主线与延伸阅读之外的 4 篇。它们各有各的用处（早期草稿、专题拆解、周边话题），但**不是这一段的读法** —— 要读就按上面那张表的两篇走。

- [PostgreSQL MVCC：一条数据是如何拥有"分身术"的](./postgresql-mvcc/index.md)
- [PostgreSQL 行锁机制深度解析:从 MVCC 到多级锁的完整链路](./postgresql-row-lock/index.md)
- [PostgreSQL 逻辑复制里 `RUNNING_XACTS` 写入机制与快照 `xmin / xmax / xip` 的演化：源码级深度拆解](./postgresql-running-xacts-snapshot/index.md)
- [PostgreSQL 事务：一次 BEGIN 与 COMMIT 背后的双层世界](./postgresql-transaction-lifecycle/index.md)

## 下一阶段

L5「WAL、checkpoint 与恢复」：一次提交落盘了什么，崩了以后靠什么爬起来。

[← 回到 PostgreSQL 源码内核](../_index.md)
