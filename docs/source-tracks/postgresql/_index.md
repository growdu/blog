---
title: "PostgreSQL 源码内核"
description: "PostgreSQL 源码内核：从编译调试到存储引擎、查询管线、MVCC、WAL、复制与扩展，一条主线 14 章，每章都给出 PostgreSQL 18 真实源码里的文件、函数与行号。"
cascade:
  categories:
    - PostgreSQL 源码内核
tags:
  - PostgreSQL 源码内核
---

# PostgreSQL 源码内核

从编译调试到存储引擎、查询管线、MVCC、WAL、复制与扩展，一条主线 14 章，
每章都给出 PostgreSQL 18 真实源码里的文件、函数与行号。

这条线讲的是**源码**：PostgreSQL 的每一层到底在做什么、为什么这么设计、
性能损耗落在哪。

主线是 **14 章**，分 **8 个阶段**：每一段读两篇 —— 一篇起步文、一篇进阶文，
读完这一段你就多回答得出一个真问题。

和站上另一条 [pgvector 源码内核](../pgvector/_index.md) 赛道**分工不同**：
那条线讲的是**一个扩展**（pgvector 自己的类型、距离算子与两种 ANN 索引）；
这条线讲的是**数据库内核**（存储引擎、MVCC、执行器、索引的通用框架）。

> **本线的版本坐标**：主线章节以 **PostgreSQL 18.x** 为准，源码树在
> `~/cwork/postgresql`，章节里给出的是**文件、函数与行号**。
>
> 章节里出现的「PG 13+」「PG 16+」这类标注是**特性引入版本**，
> 不是行号锚点 —— 行号一律以 18.x 为准。
>
> 两条补写文（复制槽端到端、逻辑复制端到端）目前仍按各自写作时的版本标注，
> 统一校准排在下一轮。

## 阶段

- [L01 进程启动与代码布局](./L01-main/_index.md) —— 代码怎么摆、一个连接进来对应什么进程
- [L02 后台进程家族](./L02-postmaster/_index.md) —— postmaster 拉起的每个后台进程各干什么
- [L03 存储引擎与共享内存](./L03-storage/_index.md) —— 数据落在哪、怎么被读进内存
- [L04 堆表与元组](./L04-access-heap/_index.md) —— 一行数据在堆表里怎么存、怎么被找到
- [L05 MVCC 与事务](./L05-access-transam/_index.md) —— 隔离级别靠什么实现、行锁加在哪一层
- [L06 索引通用层](./L06-access-index/_index.md) —— 索引的通用层怎么把具体实现接进来
- [L07 B-tree 与 Hash 索引](./L07-access-nbtree/_index.md) —— B-tree 怎么分裂、怎么并发
- [L08 系统目录](./L08-catalog/_index.md) —— 系统表与它的索引怎么查、怎么缓存
- [L09 WAL 记录与恢复](./L09-xlog/_index.md) —— 一次提交落盘了什么、崩了怎么爬起来
- [L10 执行器](./L10-executor/_index.md) —— 一条 SQL 从 parse 到 execute 每一步落在哪个节点
- [L11 优化器](./L11-optimizer/_index.md) —— 查询树怎么变成执行计划、代价怎么估
- [L12 内置命令与 DDL](./L12-commands/_index.md) —— 一条 DDL 在命令层、catalog、磁盘之间怎么走完
- [L13 流复制与高可用](./L13-replication-physical/_index.md) —— 主备之间怎么流复制、复制槽挡住了什么
- [L14 逻辑复制解码](./L14-replication-logical/_index.md) —— WAL 怎么变成一条可订阅的变更流
- [L15 订阅端 apply 与 DDL 同步](./L15-replication-apply/_index.md) —— 订阅端怎么 apply、冲突怎么检测
- [L16 通用工具与缓存](./L16-utils/_index.md) —— 共享内存、锁、latch 这些通用设施怎么被用起来
- [L17 扩展与插件机制](./L17-extensions/_index.md) —— 一个扩展怎么挂进 PG 的执行路径
- [L18 列存与外部表](./L18-foreign/_index.md) —— 查询怎么被推到别的引擎去执行
- [L19 性能剖析与基准](./L19-perf/_index.md) —— 用 flame graph 与 pgbench 定位一个真实的瓶颈
- [L20 竞品对比与选型（非源码）](./L20-ecosystem/_index.md) —— PostgreSQL 适合什么、不适合什么

每段的页面上是**这一阶段的主线章节表**、延伸阅读与其它材料；
这里给的是整条线的总表。

## 主线章节

| 阶段 | # | 章节 | 回答什么问题 |
| --- | --- | --- | --- |
| L1 | 01 | [编译调试与代码布局](./L01-main/learning-path/01-build-and-codebase.md) | 代码树怎么摆？编译出来的是什么？ |
| L1 | 02 | [进程架构与生命周期](./L01-main/learning-path/02-process-architecture.md) | 一个客户端连接进来，对应的是哪个进程？ |
| L2 | 04 | [存储抽象层 SMGR](./L03-storage/learning-path/04-storage-abstraction.md) | 数据落在哪一层文件上？谁来 open 它？ |
| L2 | 05 | [缓冲区管理](./L03-storage/learning-path/05-buffer-manager.md) | 磁盘上的页是怎么被读进内存的？ |
| L3 | 03 | [查询管线全景](./L10-executor/learning-path/03-query-pipeline.md) | 一条 SQL 从解析到执行，中间经过哪几层？ |
| L3 | 07 | [B-Tree 索引](./L06-access-index/learning-path/07-btree-index.md) | 索引为什么快？它是怎么被访问的？ |
| L4 | 06 | [堆表与 MVCC](./L04-access-heap/learning-path/06-heap-and-mvcc.md) | 隔离级别到底靠什么实现？ |
| L4 | 08 | [事务、锁与并发](./L05-access-transam/learning-path/08-locks-and-concurrency.md) | 行锁加在哪一层？ |
| L5 | 09 | [WAL 与恢复](./L09-xlog/learning-path/09-wal-and-recovery.md) | 一次提交落盘了什么？ |
| L5 | 11 | [崩溃恢复深入](./L09-xlog/learning-path/11-crash-recovery.md) | 崩了以后是怎么爬起来的？ |
| L6 | 12 | [物理复制深入](./L13-replication-physical/learning-path/12-physical-replication.md) | 备库是怎么追上主库的？ |
| L6 | — | [复制槽端到端源码分析](./L13-replication-physical/postgresql-create-replication-slot-deep-dive/index.md) | 复制槽挡住了什么？ |
| L7 | — | [逻辑复制端到端深度拆解](./L14-replication-logical/postgresql-logical-replication-end-to-end/index.md) | WAL 怎么变成一条可订阅的变更流？ |
| L7 | 13 | [逻辑复制深入](./L14-replication-logical/learning-path/13-logical-replication.md) | 解码、重组、Apply 各落在哪一段代码里？ |
| L8 | 10 | [进阶特性](./L06-access-index/learning-path/10-advanced-topics.md) | 扩展怎么写？新特性怎么进内核？ |
| L8 | 14 | [列存与 cstore_fdw](./L18-foreign/learning-path/14-column-store.md) | 行存与列存的本质差异是什么？ |

两篇没有章号的（复制槽端到端、逻辑复制端到端）是**补写的两篇**：
它们补上 L6 与 L7 的起点，原料已经在这条线上，只是体例还没跟上。

## 这条线的读法

1. **每一段两篇，先起步后进阶。** 起步文先把这一段的**核心机制**讲清楚，
   进阶文把它拆到函数一级。先读起步文，别跳。

2. **章号不是阅读顺序。** `01`–`14` 是**文章身份** —— 这 14 章之间有几百处
   `见 12.11`、`13.22` 这样的节号互引，改号要连带改几百处引用。
   **阅读顺序由阶段表达**：所以 L3 排的是 `03` 与 `07` ——
   先走完一条 SQL 的全程，再回头看它怎么落到索引上。

3. **主线之外是材料，不是任务。** 每段的「延伸阅读」是行号引用达标
   （≥20 处 `path:line`）的深挖文，按子系统拆；再往下的「其它材料」
   是早期草稿、专题拆解与周边话题 —— **查阅用，不必顺着读**。

4. **每章的落点是源码，不是概念。** 读完一章，你应该能打开
   `~/cwork/postgresql` 指出对应的文件、函数与行号。

5. **六支视频挂在这一条线上。** 行锁、CSN 全序、WAL 交织、
   并行解码、并行 Apply、结构化 DDL —— 它们分别落在 L4、L5、L7，
   是主线章节的补充视角，不是另一条线。

站内还有一个按主题切的入口：[历史学习路径](/learning/history/) 里
`distributed` / `linux` / `dataplane` / `engineering` / `life` / `blogging`
六条老赛道仍在（文章一篇没删，只是不再更新）。

## 参考

- PostgreSQL 官方文档：[postgresql.org/docs/18](https://www.postgresql.org/docs/18/)
- 源码树：`~/cwork/postgresql`（PostgreSQL 18.x）
- 内核贡献指南：PostgreSQL CommitFest [commitfest.postgresql.org](https://commitfest.postgresql.org/)
- 这一线在站上的另一面：[pgvector 源码内核](../pgvector/_index.md)（扩展的源码怎么读）
