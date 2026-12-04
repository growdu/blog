---
title: "逻辑复制与流式"
description: "逻辑复制与流式：把 WAL 解码成变更流、重组事务、在订阅端并行 apply —— 站内最厚的一段。"
cascade:
  categories:
    - 逻辑复制与流式
tags:
  - 逻辑复制与流式
---

# 逻辑复制与流式

逻辑复制与流式：把 WAL 解码成变更流、重组事务、在订阅端并行 apply —— 站内最厚的一段。

> **本阶段的目标**：把 WAL 变成一条可订阅的变更流：解码、重组、Apply、并行。

这一阶段是整条线里**最厚的一块**：逻辑复制要把物理 WAL 变成一条「谁在什么时候改了哪一行」的变更流，中间要过解码、重组、流式传输、并行 apply 四道关口。主线的两篇把整条链路从头到尾走一遍，其余文章按子系统拆开。

## 这一阶段的主线章节

| # | 章节 | 回答什么问题 |
| --- | --- | --- |
| — | [逻辑复制端到端深度拆解](./postgresql-logical-replication-end-to-end/index.md) | WAL 怎么变成一条可订阅的变更流？ |
| 13 | [逻辑复制深入](./learning-path/13-logical-replication.md) | 解码、重组、Apply 各落在哪一段代码里？ |

每一段都是**两篇**：一篇起步文、一篇进阶文。先把起步文读完再动进阶文 —— 后者默认你已经知道前一章的落点。

## 延伸阅读

- [PostgreSQL reorderbuffer.c 函数级源码全集:5615 行 / 95 个函数的逐函数解析](./postgresql-reorderbuffer-c-function-reference/index.md) —— reorderbuffer.c 5615 行 / 95 个函数
- [PostgreSQL snapbuild.c 深度解析:逻辑复制"目录快照"子系统全栈拆解](./postgresql-snapbuild-deep-dive/index.md) —— 「目录快照」子系统的全栈拆解
- [applyparallelworker.c 源码深度解析:1646 行代码的完整结构与模块协作](./postgresql-apply-parallel-worker-code-analysis/index.md) —— applyparallelworker.c 1646 行的结构与模块协作
- [PostgreSQL 逻辑复制全链路：以一个真实事务为例，从 `INSERT` 到 `apply` 的源码级旅程](./postgresql-logical-replication-end-to-end-flow/index.md) —— 以一个真实事务为例的 9 段全链路
- [PostgreSQL 逻辑复制 LSN 推进全景:从 WAL 字节到订阅者 apply 的全链路 LSN 视角](./postgresql-logical-replication-lsn-flow/index.md) —— LSN 推进全景
- [PostgreSQL 逻辑复制:catalog 改动、可见性判定与 xmin/xmax 推进全景](./postgresql-logical-replication-catalog-visibility/index.md) —— catalog 改动与可见性判定
- [PostgreSQL 18 流式逻辑复制发布端深度解析:从 logical_decoding_work_mem 到 stream_commit 的完整链路](./postgresql-logical-replication-stream-publisher/index.md) —— 从 logical_decoding_work_mem 到 stream_commit
- [PostgreSQL 逻辑复制 streaming 与 spill：从 reorderbuffer 到 .changes 文件的全程真相](./postgresql-logical-replication-streaming-spill/index.md) —— streaming 与 spill 的全程真相

## 其它材料

这一段里除主线与延伸阅读之外的 69 篇。它们各有各的用处（早期草稿、专题拆解、周边话题），但**不是这一段的读法** —— 要读就按上面那张表的两篇走。

- [DDL](./DDL.md)
- [PostgreSQL `LogLogicalMessage`](./LogLogicalMessage详解.md)
- [逻辑复制DDL支持详细设计方案](./ai_coding/ddl_design_improve.md)
- [一、结论（先说清楚）](./ai_coding/ddl写入wal日志的影响.md)
- [1. 设计选择](./ai_coding/ddl存储生命周期.md)
- [PostgreSQL 逻辑复制支持系统表同步详细设计文档](./ai_coding/新增逻辑复制同步系统表.md)
- [逻辑复制支持DDLAI提示词](./ai_coding/逻辑复制支持DDLAI提示词.md)
- [逻辑复制支持DDL概要设计](./ai_coding/逻辑复制支持DDL概要设计.md)
- [逻辑复制支持ddl ai配置流程](./ai_coding/逻辑复制支持ddl%20ai配置流程.md)
- [逻辑复制支持同步系统表概要设计](./ai_coding/逻辑复制支持同步系统表概要设计.md)
- [ai逻辑解码](./ai逻辑解码.md)
- [ddl同步架构-html](./ddl同步架构-html.html)
- [ddl同步架构](./ddl同步架构.md)
- [TWPA 依赖冲突检测设计文档](./logical_parallel_apply/逻辑复制并行apply依赖冲突检测设计文档.md)
- [逻辑复制并行 Apply 用户接口文档](./logical_parallel_apply/逻辑复制并行apply接口文档.md)
- [TWPA 概要设计文档](./logical_parallel_apply/逻辑复制并行apply概要设计文档.md)
- [PostgreSQL 15 逻辑复制操作流程详解](./logical_use.md)
- [openGauss 通过 CSN 保证全序的源码级深度分析:从 nextCommitSeqNo 原子计数到订阅端 CSN 校验](./opengauss-csn-total-ordering/index.md)
- [openGauss 并行解码设计原理深度拆解:reader + 多 worker + CSN 三层架构的源码级剖析](./opengauss-parallel-decoding-design/index.md)
- [PostgreSQL 18 逻辑复制并行解码概要设计说明书](./pa_decode/概要设计说明书-v2.md)
- [概要设计说明书（逻辑复制并行解码）](./pa_decode/概要设计说明书.md)
- [逻辑复制发布端现状](./pa_decode/逻辑复制发布端现状.md)
- [pg_recvlogical 源码解析：逻辑解码的「只读消费者」](./pg-recvlogical-deep-dive/index.md)
- [pg15逻辑复制支持DDL](./pg15逻辑复制支持DDL.md)
- [pglogical.so详解](./pglogical.so.md)
- [pglogical支持DDL搭建](./pglogical支持DDL搭建教程.md)
- [pglogical详解](./pglogical详解/index.md)
- [pgoutput_change 到 HeapTupleSatisfiesVisibility 的函数调用栈分析](./pgoutput_change到HeapTupleSatisfiesVisibility调用栈分析/index.md)
- [polardb逻辑解码](./polardb逻辑解码源码解读/index.md)
- [applyparallelworker.c 之 LA 端源码深度解析:Leader Apply Worker 的指挥中枢](./postgresql-apply-leader-worker-code-analysis/index.md)
- [Apply Parallel Worker 的 lock_stream 与 unlock_stream:为什么"获得就释放"的死锁防护机制](./postgresql-apply-parallel-lock-stream/index.md)
- [PostgreSQL 逻辑复制 Apply Parallel Worker 运行机制深度解析](./postgresql-apply-parallel-worker/index.md)
- [从内核开发者视角,在 PostgreSQL 18 逻辑复制中新增一个 GUC 参数](./postgresql-logical-replication-add-guc/index.md)
- [PostgreSQL 逻辑复制 Apply Parallel Worker 参数调优实战](./postgresql-logical-replication-apply-parallel-tuning/index.md)
- [PostgreSQL 逻辑复制支持 DDL 之后：DDL 与 DML 的时序难题（重点：分区表）](./postgresql-logical-replication-ddl-dml-ordering/index.md)
- [PostgreSQL 逻辑复制：DDL 同步后如何启动 apply worker 同步 DML（分区表专题）](./postgresql-logical-replication-ddl-trigger-apply-worker/index.md)
- [PostgreSQL 逻辑复制集群搭建指北：基于 Docker 的 publisher + subscriber 一键拉起](./postgresql-logical-replication-docker-setup/index.md)
- [PostgreSQL 逻辑复制的监控：六张视图 + 一组可执行 SQL，把 publisher/subscriber 的速率与健康度彻底看透](./postgresql-logical-replication-monitoring/index.md)
- [PostgreSQL 逻辑复制订阅参数全解：从 run_as_owner 到 disable_on_error](./postgresql-logical-replication-options/index.md)
- [PostgreSQL 18 逻辑复制的并行解码与并行 Apply：源码全景](./postgresql-logical-replication-parallel-worker/index.md)
- [PostgreSQL 逻辑复制下分区表的 INSERT：从 publisher 到 leaf 的完整时序](./postgresql-logical-replication-partitioned-insert-flow/index.md)
- [PostgreSQL 逻辑复制：`publish_via_partition_root` 的完整行为分析](./postgresql-logical-replication-publish-via-partition-root/index.md)
- [PostgreSQL 逻辑复制的 ReorderBuffer 与事务机制：从一行 WAL 到一致性变更流的全链路绑定](./postgresql-logical-replication-reorderbuffer-transaction/index.md)
- [PostgreSQL 逻辑复制 spill 文件深度剖析：从 `xid-*.spill` 到 TPC-C 的增长方程](./postgresql-logical-replication-spill-deep-dive/index.md)
- [PostgreSQL 逻辑复制表的生命周期：从 `pg_replication_slots` 到 `pg_subscription_rel` 的全景图](./postgresql-logical-replication-tables-lifecycle/index.md)
- [PostgreSQL 逻辑复制性能与速率测试：从一个公开的"没有"讲起](./postgresql-logical-replication-throughput-benchmark/index.md)
- [PostgreSQL 逻辑复制与分区表：从 publisher 到 partition leaf 的全链路](./postgresql-logical-replication-with-partitioned-tables/index.md)
- [PostgreSQL 逻辑复制的 Worker 模型：一个 apply worker 撑全场，分区表也一样](./postgresql-logical-replication-worker-model/index.md)
- [reorderbuffer.c 源码深度解析:PostgreSQL 逻辑复制的"事务重组引擎](./postgresql-reorder-buffer-code-analysis/index.md)
- [PostgreSQL SnapBuildFindSnapshot 深度拆解:每条状态转换路径的具体 WAL 日志与前提条件](./postgresql-snapbuild-find-snapshot-deep-dive/index.md)
- [postgresql逻辑复制(DML)](./postgresql逻辑复制-DML/index.md)
- [Babelfish DDL 同步已知限制与客户使用建议](./sqlserver/babelfish%20ddl已知限制.md)
- [逻辑复制适配sqlserver模式分区表问题分析](./sqlserver/bbf创建分区表.md)
- [sqlserver模式逻辑复制支持ddl](./sqlserver/sqlserver模式逻辑复制支持ddl.md)
- [sqlserver逻辑复制ddl-html](./sqlserver/sqlserver逻辑复制ddl-html.html)
- [内核执行 Babelfish 上下文需要考虑的问题](./sqlserver/内核执行babelfish上下文需要考虑的问题.md)
- [支持逻辑复制同步 DDL 适配 SQL Server 方案](./sqlserver/支持逻辑复制同步ddl适配sqlserver方案.md)
- [逻辑复制同步ddl适配bbf面临的挑战](./sqlserver/逻辑复制同步ddl适配bbf面临的挑战.md)
- [指定列同步对逻辑复制支持DDL的影响](./指定列同步对逻辑复制支持DDL的影响.md)
- [支持ddl评审相关问题](./支持ddl评审相关问题.md)
- [PostgreSQL Logical Replication Benchmark Suite](./逻辑复制性能测试.md)
- [逻辑复制支持DDL需求分析](./逻辑复制支持DDL需求分析.md)
- [逻辑复制系统表支持DDL实现问题](./逻辑复制支持ddl问题.md)
- [逻辑复制源码分析](./逻辑复制源码分析.md)
- [逻辑复制解惑](./逻辑复制解惑.md)
- [逻辑解码](./逻辑解码/index.md)
- [逻辑解码DDL Replay框架设计](./逻辑解码DDL-Replay框架设计/index.md)
- [逻辑解码ddl replay支持sqlserver模式](./逻辑解码ddl%20replay支持sqlserver模式.md)
- [逻辑解码支持DDL](./逻辑解码支持DDL/index.md)

## 下一阶段

L8「扩展、性能与生态」：扩展怎么写，行存与列存的本质差异是什么。

[← 回到 PostgreSQL 源码内核](../_index.md)
