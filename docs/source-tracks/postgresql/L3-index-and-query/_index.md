---
title: "索引与查询管线"
description: "查询管线与索引：解析、分析、重写、执行器各走哪一层，以及 B-Tree 索引为什么快。"
cascade:
  categories:
    - 索引与查询管线
tags:
  - 索引与查询管线
---

# 索引与查询管线

查询管线与索引：解析、分析、重写、执行器各走哪一层，以及 B-Tree 索引为什么快。

> **本阶段的目标**：一条 SQL 从解析到执行，中间经过哪些层；索引为什么快。

这一阶段把「一条 SQL 的旅程」和「索引为什么快」放在一起讲 —— 两件事其实是同一件事的两头：查询管线决定索引在哪一层被用上，索引结构决定这一层要花多少代价。

## 这一阶段的主线章节

| # | 章节 | 回答什么问题 |
| --- | --- | --- |
| 03 | [查询管线全景](./learning-path/03-query-pipeline.md) | 一条 SQL 从解析到执行，中间经过哪几层？ |
| 07 | [B-Tree 索引](./learning-path/07-btree-index.md) | 索引为什么快？它是怎么被访问的？ |

每一段都是**两篇**：一篇起步文、一篇进阶文。先把起步文读完再动进阶文 —— 后者默认你已经知道前一章的落点。

## 延伸阅读

- [PostgreSQL syscache 模块源码深度拆解:CatCache 数据结构、LRU 哈希表、cache invalidation 全链路](./postgresql-syscache-deep-dive/index.md) —— CatCache / LRU / cache invalidation
- [PostgreSQL 读一行数据源码级深度拆解：MVCC 在每个环节的落点](./postgresql-read-a-row-deep-dive/index.md) —— MVCC 在每个环节的落点 + 目录快照 vs 事务快照
- [PostgreSQL 内核开发：读取一张表的 9 步标准流程与缓存全景](./postgresql-read-catalog-table/index.md) —— 9 步标准流程与缓存全景
- [PostgreSQL 18 内核数据结构全景：RangeVar 与 20+ 个核心数据结构源码级拆解](./postgresql-rangevar-and-data-structures/index.md) —— RangeVar 与 20+ 个核心数据结构

## 其它材料

这一段里除主线与延伸阅读之外的 8 篇。它们各有各的用处（早期草稿、专题拆解、周边话题），但**不是这一段的读法** —— 要读就按上面那张表的两篇走。

- [PostgreSQL的insert语句执行过程分析 - 墨天轮](./PostgreSQL的insert语句执行过程分析%20-%20墨天轮.md)
- [Postgresql 触发器详解](./Postgresql触发器详解.md)
- [insert data](./insert_data.md)
- [pg常用函数](./pg常用函数.md)
- [PostgreSQL 分区表：从一行 `PARTITION BY` 到路由热路径的全链路拆解](./postgresql-partition-handling/index.md)
- [PostgreSQL 逻辑复制 Stream 执行逻辑源码级拆解：从 reorderbuffer 触发到订阅端落盘回放](./postgresql-stream-execution-logic/index.md)
- [PostgreSQL vs SQL Server 分区表实战：步骤、场景与差异对比](./postgresql-vs-sqlserver-partitioning/index.md)
- [stats](./stats.md)

## 下一阶段

L4「事务、MVCC 与并发」：隔离级别到底靠什么实现，行锁加在哪一层。

[← 回到 PostgreSQL 源码内核](../_index.md)
