---
title: "PostgreSQL 源码内核"
description: "PostgreSQL 源码内核：从编译调试到存储引擎、查询执行、MVCC、WAL、复制与扩展，一条主线 25 章、分 22 个系列，每章都给出 PostgreSQL 18 真实源码里的文件、函数与行号。"
cascade:
  categories:
    - PostgreSQL 源码内核
tags:
  - PostgreSQL 源码内核
---

# PostgreSQL 源码内核

从编译调试到存储引擎、查询执行、MVCC、WAL、复制与扩展，一条主线 **25 章**、
分 **22 个系列**：每个系列先给一篇**主线章**把这一段的机制讲透，
主线章之外是延伸阅读与其它材料，按需查阅。

这条线讲的是**源码**：PostgreSQL 的每一层到底在做什么、为什么这么设计、
性能损耗落在哪。

和站上另一条 [pgvector 源码内核](../pgvector/_index.md) 合集**分工不同**：
那条线讲的是**一个扩展**（pgvector 自己的类型、距离算子与两种 ANN 索引）；
这条线讲的是**数据库内核**（存储引擎、MVCC、执行器、索引的通用框架）。

> **本线的版本坐标**：主线章节以 **PostgreSQL 18.x** 为准，源码树在
> `~/cwork/postgres-rel18_7`，章节里给出的是**文件、函数与行号**。
>
> 章节里出现的「PG 13+」「PG 16+」这类标注是**特性引入版本**，
> 不是行号锚点 —— 行号一律以 18.x 为准。
>
> 两条补写文（复制槽端到端、逻辑复制端到端）目前仍按各自写作时的版本标注，
> 统一校准排在下一轮。

## 系列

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
- [L16 通用工具与缓存](./L16-utils/_index.md) —— 内存上下文、注入点这些通用设施怎么被用起来
- [L17 扩展与插件机制](./L17-extensions/_index.md) —— 一个扩展怎么挂进 PG 的执行路径
- [L18 列存与外部表](./L18-foreign/_index.md) —— 查询怎么被推到别的引擎去执行
- [L19 性能剖析与基准](./L19-perf/_index.md) —— 把一条慢查询拆到函数一级
- [L20 竞品对比与选型（非源码）](./L20-ecosystem/_index.md) —— PostgreSQL 适合什么、不适合什么
- [L21 兼容性与迁移](./L21-compat/_index.md) —— Oracle、SQL Server、MySQL 怎么落到 PG：兼容层、机制改写、工具转换与零停机割接
- [L22 测试框架与回归验证](./L22-testing/_index.md) —— PostgreSQL 怎么测自己：pg_regress 的期望比对、isolationtester 的并发编排、TAP 的节点管理与 test modules 的钩子设施

每段的页面上是**这一系列的主线章节表**、延伸阅读与其它材料；
这里给的是整条线的总表。

## 主线章节

主线是一条**首尾相接的链** —— 读完一篇就知道下一篇读哪篇。
下面的顺序就是阅读顺序。

| 序 | 系列 | 章节 | 回答什么问题 |
| --- | --- | --- | --- |
| 01 | L01.1 编译与调试 | [编译调试与代码布局](./L01-main/learning-path/01-build-and-codebase.md) | 代码树怎么摆？编译出来的是什么？ |
| 02 | L01.2 进程启动与生命周期 | [进程架构与生命周期](./L01-main/learning-path/02-process-architecture.md) | 一个客户端连接进来，对应的是哪个进程？ |
| 03 | L02.1 后台进程家族 | [后台进程家族：postmaster 拉起的每一个进程](./L02-postmaster/learning-path/15-background-processes.md) | postmaster fork 了哪些进程？谁看管它们？ |
| 04 | L03.3 存储抽象与文件 | [存储抽象层 SMGR](./L03-storage/learning-path/04-storage-abstraction.md) | 数据落在哪一层文件上？谁来 open 它？ |
| 05 | L03.1 缓冲池与页 | [缓冲区管理](./L03-storage/learning-path/05-buffer-manager.md) | 磁盘上的页是怎么被读进内存的？ |
| 06 | L16.1 内存与对象管理 | [内存上下文：进程私有内存怎么被管理](./L16-utils/learning-path/24-memory-contexts.md) | 执行器的每一次 palloc 分配的内存谁来回收？ |
| 07 | L10 执行器 | [查询执行全景](./L10-executor/learning-path/03-query-pipeline.md) | 一条 SQL 从解析到执行，中间经过哪几层？ |
| 08 | L11 优化器 | [优化器：从 Query 到 Plan](./L11-optimizer/learning-path/18-optimizer-cost-model.md) | 代价是怎么估的？路径是怎么选出来的？ |
| 09 | L06 索引通用层 | [索引访问方法：AM 通用层与扫描接口](./L06-access-index/learning-path/20-index-am-framework.md) | 加一个索引方法，为什么实现十几个函数就够了？ |
| 10 | L06 索引通用层 | [B-Tree 索引](./L06-access-index/learning-path/07-btree-index.md) | 索引为什么快？它是怎么被访问的？ |
| 11 | L07 B-tree 与 Hash 索引 | [B-tree 的分裂与并发、Hash 索引的实现](./L07-access-nbtree/learning-path/16-btree-hash-internals.md) | 索引自己怎么维护？分裂与并发怎么控制？ |
| 12 | L04.1 堆表读写 | [堆表与 MVCC](./L04-access-heap/learning-path/06-heap-and-mvcc.md) | 隔离级别到底靠什么实现？ |
| 13 | L05.2 锁机制 | [事务与锁：PostgreSQL 怎么管并发](./L05-access-transam/learning-path/08-locks-and-concurrency.md) | 行锁加在哪一层？ |
| 14 | L08.2 缓存与搜索路径 | [系统目录：一切皆表与两套缓存](./L08-catalog/learning-path/17-catalog-caches.md) | 元数据存在哪、怎么被读进内存、失效怎么广播？ |
| 15 | L12 内置命令与 DDL | [DDL 的全链路：从命令分派到落盘](./L12-commands/learning-path/19-ddl-execution-path.md) | 一条 DDL 怎么从 SQL 文本走到磁盘上？ |
| 16 | L09.1 WAL 写入与记录 | [WAL 与恢复](./L09-xlog/learning-path/09-wal-and-recovery.md) | 一次提交落盘了什么？ |
| 17 | L09.2 崩溃恢复与时间线 | [崩溃恢复深入](./L09-xlog/learning-path/11-crash-recovery.md) | 崩了以后是怎么爬起来的？ |
| 18 | L13.1 复制原理与协议 | [物理复制深入](./L13-replication-physical/learning-path/12-physical-replication.md) | 备库是怎么追上主库的？ |
| 19 | L14.3 DDL 同步与流控 | [逻辑复制：为什么需要，怎么工作](./L14-replication-logical/learning-path/13-logical-replication.md) | 解码、重组、Apply 各落在哪一段代码里？ |
| 20 | L15.4 订阅端 apply 与 DDL 同步 | [订阅端 apply 与 DDL 同步](./L15-replication-apply/learning-path/23-subscription-apply-and-ddl-sync.md) | 订阅端怎么 apply 一条变更？冲突怎么检测？ |
| 21 | L06 索引通用层 | [进阶特性](./L06-access-index/learning-path/10-advanced-topics.md) | 扩展怎么写？新特性怎么进内核？ |
| 22 | L17.1 扩展机制 | [扩展机制：hook、类型系统与 CREATE EXTENSION](./L17-extensions/learning-path/21-extension-mechanism.md) | 一个扩展是怎么被 PostgreSQL 接进来的？ |
| 23 | L18 列存与外部表 | [列存与 cstore_fdw](./L18-foreign/learning-path/14-column-store.md) | 行存与列存的本质差异是什么？ |
| 24 | L16.2 注入点与调试工具 | [注入点与调试工具](./L16-utils/learning-path/25-injection-points-and-debugging.md) | 怎么在运行时主动打断代码、观察内部状态？ |
| 25 | L19 性能剖析与基准 | [性能剖析：把一条慢查询拆到函数一级](./L19-perf/learning-path/22-performance-profiling.md) | 一条慢查询，怎么定位到具体的源码函数？ |

链上有几处**顺序与系列号不一致**，是刻意排的：

- **24（内存上下文）** 排在 05（缓冲管理）之后、03（执行器）之前 —— 执行器
  每一次 `palloc` 都落在当前内存上下文上，先讲清「内存归谁管」，读执行器
  才不用反复回头查。
- **25（注入点与调试工具）** 压在 22（性能剖析）前面 —— 两者是同一件事的两头：
  一个主动打断代码，一个被动记录数据。
- **L16 的两篇不在一处**：系列号相邻，主线位置隔得远。这是刻意的。

另有**两篇补写的深挖文**不在主线链上，是查资料用的：

| 系列 | 章节 | 回答什么问题 |
| --- | --- | --- |
| L13 | [复制槽端到端源码分析](./L13-replication-physical/postgresql-create-replication-slot-deep-dive/index.md) | 复制槽挡住了什么？ |
| L14 | [逻辑复制端到端深度拆解](./L14-replication-logical/postgresql-logical-replication-end-to-end/index.md) | WAL 怎么变成一条可订阅的变更流？ |

## 这条线的读法

1. **主线是一条链，从 01 读到 25。** 每篇读完，页面上有「下一篇」的链接，
   顺着走就行。链的顺序按**依赖**排，不按系列号排 —— 所以 L11 优化器
   排在 L06 索引之前，尽管系列号更大。

2. **章号不是阅读顺序，是文章身份。** `01`–`25` 是**文章身份** ——
   这 25 章之间有几百处「见 12.11」「13.22」这样的节号互引，
   改号要连带改几百处引用。**阅读顺序由上面的表表达**。

3. **主线之外是材料，不是任务。** 每段的「延伸阅读」是行号引用达标
   （≥20 处 `path:line`）的深挖文，按子系统拆；再往下的「其它材料」
   是早期草稿、专题拆解与周边话题 —— **查阅用，不必顺着读**。

4. **每章的落点是源码，不是概念。** 读完一章，你应该能打开
   `~/cwork/postgres-rel18_7` 指出对应的文件、函数与行号。

5. **L20 不在这条线上。** 「竞品对比与选型」是横向对照，不是源码机制，
   放在链外当作选型参考。

站内还有一个按主题切的入口：[历史学习路径](/learning/history/) 里
`distributed` / `linux` / `dataplane` / `engineering` / `life` / `blogging`
六条老合集仍在（文章一篇没删，只是不再更新）。

## 参考

- PostgreSQL 官方文档：[postgresql.org/docs/18](https://www.postgresql.org/docs/18/)
- 源码树：`~/cwork/postgres-rel18_7`（PostgreSQL 18.7）
- 内核贡献指南：PostgreSQL CommitFest [commitfest.postgresql.org](https://commitfest.postgresql.org/)
- 这一线在站上的另一面：[pgvector 源码内核](../pgvector/_index.md)（扩展的源码怎么读）
