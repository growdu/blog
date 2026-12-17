---
title: "订阅端 apply 与 DDL 同步"
description: "订阅端 apply 与 DDL 同步：能说清订阅端怎么 apply 一条变更、冲突怎么检测、DDL 怎么同步。"
cascade:
  categories:
    - 订阅端 apply 与 DDL 同步
tags:
  - 订阅端 apply 与 DDL 同步
---

# 订阅端 apply 与 DDL 同步

能说清订阅端怎么 apply 一条变更、冲突怎么检测、DDL 怎么同步。

> **本系列的目标**：能说清订阅端怎么 apply 一条变更、冲突怎么检测、DDL 怎么同步。

这一段对应 PostgreSQL 源码的 `replication/logical` 模块 —— 订阅端 apply 的实现在 `src/backend/replication/logical/`（`worker.c`、`conflict.c`、`applyparallelworker.c`）。

## 这一段分几块

### L15.1 AI 驱动的 DDL 设计（7 篇）

- [逻辑复制支持DDL概要设计](./ai_coding/逻辑复制支持DDL概要设计.md)
- [逻辑复制DDL支持详细设计方案](./ai_coding/ddl_design_improve.md)
- [PostgreSQL 逻辑复制支持系统表同步详细设计文档](./ai_coding/新增逻辑复制同步系统表.md)
- [逻辑复制支持同步系统表概要设计](./ai_coding/逻辑复制支持同步系统表概要设计.md)
- [逻辑复制支持DDLAI提示词](./ai_coding/逻辑复制支持DDLAI提示词.md)
- [ddl写入wal日志的影响](./ai_coding/ddl写入wal日志的影响.md)
- [ddl存储生命周期](./ai_coding/ddl存储生命周期.md)

### L15.2 发布端与并行 apply 设计（5 篇）

- [逻辑复制发布端现状](./pa_decode/逻辑复制发布端现状.md)
- [PostgreSQL 18 逻辑复制并行解码概要设计说明书](./pa_decode/概要设计说明书-v2.md)
- [事务窗口并行 Apply（TWPA）概要设计文档](./logical_parallel_apply/逻辑复制并行apply概要设计文档.md)
- [逻辑复制并行 Apply — 用户接口文档](./logical_parallel_apply/逻辑复制并行apply接口文档.md)
- [TWPA 依赖冲突检测设计文档](./logical_parallel_apply/逻辑复制并行apply依赖冲突检测设计文档.md)

### L15.3 SQL Server 适配与需求（5 篇）

- [sqlserver模式逻辑复制支持ddl](./sqlserver/sqlserver模式逻辑复制支持ddl.md)
- [支持逻辑复制同步 DDL 适配 SQL Server 方案](./sqlserver/支持逻辑复制同步ddl适配sqlserver方案.md)
- [逻辑复制适配sqlserver模式分区表问题分析](./sqlserver/bbf创建分区表.md)
- [Babelfish DDL 同步已知限制与客户使用建议](./sqlserver/babelfish ddl已知限制.md)
- [内核执行 Babelfish 上下文需要考虑的问题](./sqlserver/内核执行babelfish上下文需要考虑的问题.md)

> L15.3 目录下另有 4 份测试报告附件（pptx / html），与文章同目录存放，作参考材料。

### L15.4 订阅端 apply 与 DDL 同步（源码）

- [表同步：DDL 在哪一步执行](./postgresql-tablesync-ddl-timing/index.html)——tablesync worker 全流程,DDL 与同步在三个窗口的相遇
- [apply 冲突：七类遭遇与三层处置](./postgresql-apply-conflict-handling/index.html)——复制 DML 撞上本地 DML/DDL 的发现点与处置分层
- [逻辑复制：一条 UPDATE 的全库之旅](./postgresql-logical-replication-one-update-tour/index.html)——从执行到 WAL、解码、传输、apply 的七站地图,与六道一致性闸门
- 其余见下方主线章节

## 主线章节

| 序 | 章节 | 回答什么问题 |
| --- | --- | --- |
| 1 | [订阅端 apply 与 DDL 同步](./learning-path/23-subscription-apply-and-ddl-sync.md) | 订阅端怎么 apply 一条变更？冲突怎么检测？ |

> 主线一共 25 章，顺序见[这条线的落地页](../_index.md)。
