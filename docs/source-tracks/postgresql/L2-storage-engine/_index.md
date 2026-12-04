---
title: "存储引擎：页、文件与内存"
description: "存储引擎：SMGR 抽象层、页与 fork、共享缓冲区与本地缓存 —— 数据落在哪、怎么被读进内存。"
cascade:
  categories:
    - 存储引擎：页、文件与内存
tags:
  - 存储引擎：页、文件与内存
---

# 存储引擎：页、文件与内存

存储引擎：SMGR 抽象层、页与 fork、共享缓冲区与本地缓存 —— 数据落在哪、怎么被读进内存。

> **本阶段的目标**：数据落在哪、怎么读进来、内存怎么分 —— 存储这一层的地基。

这一阶段是整条线的**地基**：上面的每一层最终都要落到「一个 8KB 的页」上。这一阶段把页、文件、内存三者的关系讲清楚，后面谈索引、谈 MVCC、谈 WAL 才有落点。

## 这一阶段的主线章节

| # | 章节 | 回答什么问题 |
| --- | --- | --- |
| 04 | [存储抽象层 SMGR](./learning-path/04-storage-abstraction.md) | 数据落在哪一层文件上？谁来 open 它？ |
| 05 | [缓冲区管理](./learning-path/05-buffer-manager.md) | 磁盘上的页是怎么被读进内存的？ |

每一段都是**两篇**：一篇起步文、一篇进阶文。先把起步文读完再动进阶文 —— 后者默认你已经知道前一章的落点。

## 延伸阅读

- [PostgreSQL 目录快照源码级深度拆解：系统表读取的 MVCC 真相与失效机制](./postgresql-catalog-snapshot-deep-dive/index.md) —— 系统表读取的 MVCC 真相与失效机制
- [PostgreSQL 元数据存储机制：从磁盘文件到内存缓存，`pg_class` 撑起的整个系统表体系](./postgresql-catalog-storage/index.md) —— 从磁盘文件到内存缓存
- [PostgreSQL TOAST 机制源码级深度拆解：从 8KB 页面限制到 chunked 分散对齐](./postgresql-toast-deep-dive/index.md) —— 8KB 页面限制 → chunked 分散存储
- [PostgreSQL 内存管理：一片共享内存，三座分配器，一座缓冲池](./postgresql-memory-management/index.md) —— 三座分配器与一座缓冲池
- [PostgreSQL 共享内存机制:原理、使用与开发](./postgresql-shared-memory/index.md) —— DSM / DSA / 固定 MemoryContext

## 其它材料

这一段里除主线与延伸阅读之外的 9 篇。它们各有各的用处（早期草稿、专题拆解、周边话题），但**不是这一段的读法** —— 要读就按上面那张表的两篇走。

- [PosgreSQL FSM文件解析 – 蛋挞](./PosgreSQL%20FSM文件解析%20–%20蛋挞.md)
- [pgsql之page](./file/pgsql_page.md)
- [Linux 共享内存机制:从内核到主流项目实践](./linux-shared-memory/index.md)
- [pg_page](./mm/pg_page.md)
- [pg内存管理](./mm/pgsql内存管理.md)
- [pgsql 存储管理](./pgsql_storage.md)
- [pg共享内存](./pg共享内存.md)
- [pg源码对象管理](./pg源码对象管理.md)
- [干货  PostgreSQL数据表文件底层结构布局分析 - 知乎](./干货%20%20PostgreSQL数据表文件底层结构布局分析%20-%20知乎.md)

## 下一阶段

L3「索引与查询管线」：一条 SQL 怎么从解析走到执行，以及索引为什么快。

[← 回到 PostgreSQL 源码内核](../_index.md)
