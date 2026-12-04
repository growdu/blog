---
title: "起步与全景"
description: "起步与全景：把 PostgreSQL 18 的代码树编译起来、跑起一个 debug 实例，再看清 postmaster 与 backend 的进程家族。"
cascade:
  categories:
    - 起步与全景
tags:
  - 起步与全景
---

# 起步与全景

起步与全景：把 PostgreSQL 18 的代码树编译起来、跑起一个 debug 实例，再看清 postmaster 与 backend 的进程家族。

> **本阶段的目标**：先知道它是什么、怎么跑起来、整体长什么样 —— 这一阶段不碰源码细节。

这一阶段是整条线的**第 0 步**：后面七个阶段讲的都是内核里的某个子系统，而这一阶段先把「代码怎么摆、进程怎么起」这两件事钉死 —— 没有源码树和进程模型，后面每一章的图都挂不到实处。

## 这一阶段的主线章节

| # | 章节 | 回答什么问题 |
| --- | --- | --- |
| 01 | [编译调试与代码布局](./learning-path/01-build-and-codebase.md) | 代码树怎么摆？编译出来的是什么？ |
| 02 | [进程架构与生命周期](./learning-path/02-process-architecture.md) | 一个客户端连接进来，对应的是哪个进程？ |

每一段都是**两篇**：一篇起步文、一篇进阶文。先把起步文读完再动进阶文 —— 后者默认你已经知道前一章的落点。

## 延伸阅读

- [从 `postgres` 二进制到生产级守护 —— PostgreSQL 最外层模块与启动全流程拆解](./postgresql-module-architecture/index.md) —— 最外层模块与启动全流程
- [PostgreSQL Background Worker 全解：从 RegisterBackgroundWorker 到 4 类逻辑复制 worker](./postgresql-background-worker/index.md) —— 从注册到 4 类逻辑复制 worker
- [PostgreSQL libpq 机制与缓冲区详解](./postgresql-libpq-mechanism/index.md) —— 客户端库这一侧的协议与缓冲区

## 其它材料

这一段里除主线与延伸阅读之外的 22 篇。它们各有各的用处（早期草稿、专题拆解、周边话题），但**不是这一段的读法** —— 要读就按上面那张表的两篇走。

- [Postgres中postmaster代码解析(--boot和--single)](./Postgres中postmaster代码解析%28--boot和--single%29.md)
- [code-server调试postgresql](./code-server调试postgresql.md)
- [选数据库的时候，我们究竟在选什么 —— 当基础能力都满足时，哪些维度让数据库"脱颖而出"](./database-selection-dimensions/index.md)
- [为什么要对数据库进行细分：从 RDBMS 到 12 类专用数据库的全景图](./database-specialization-taxonomy/index.md)
- [initdb](./initdb.md)
- [用 Meson 编译 PostgreSQL：从配置到回归测试的完整命令清单](./meson-pg/index.md)
- [postgresql源码阅读（一）](./part1.md)
- [pg编译运行](./pg_complie_and_run.md)
- [pg_ctl](./pg_ctl.md)
- [pgsql架构](./pgsql_main_structure.md)
- [PostgreSQL 核心特性全景：12 大功能的设计动因、实现原理与版本演化](./postgresql-core-features/index.md)
- [PostgreSQL 万能论：为什么一家公司可以用它替代 Kafka、Redis、Elastic 与 ClickHouse](./postgresql-for-everything/index.md)
- [PostgreSQL 前世今生：从 1986 Berkeley 实验室到 2025 全球基础设施，一条开源数据库的 39 年演化史](./postgresql-history/index.md)
- [PostgreSQL Schema 与 search_path：从名称解析源码到 DDL 对象归属](./postgresql-schema-search-path/index.md)
- [如何成为资深的 PostgreSQL 内核开发者：从 0 到 Committer 的 18 个月路线 + 36 个内核主题地图 + 12 大子系统架构](./postgresql-senior-kernel-developer/index.md)
- [当我们在说"数据库"的时候，我们到底在说什么 —— 从用户的视角拆解 PostgreSQL 的能力与接口](./postgresql-user-capabilities/index.md)
- [postgresql 启动流程](./postgresql启动流程.md)
- [postgresql基本操作与基本对象](./postgresql基操.md)
- [postgresql 源码编译](./postgresql源码编译.md)
- [使用meson编译pg](./使用meson编译pg.md)
- [数据库命名空间机制对比](./命名空间.md)
- [多数据库模式命名空间问题](./多数据库模式命名空间问题.md)

## 下一阶段

L2「存储引擎：页、文件与内存」：数据落在哪一层文件上，谁来 open 它，磁盘上的页又是怎么被读进内存的。

[← 回到 PostgreSQL 源码内核](../_index.md)
