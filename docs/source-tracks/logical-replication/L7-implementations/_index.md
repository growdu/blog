---
title: "第三方实现与内核方案"
cascade:
  categories:
    - 第三方实现与内核方案
tags:
  - 第三方实现与内核方案
---

# 第三方实现与内核方案

对照不同实现，分析并行解码、DDL 传输和跨数据库适配的约束。

[返回逻辑复制合集](/learning/logical-replication/)

- 主线 · [pglogical：DDL 复制搭建教程](../../postgresql/L14-replication-logical/pglogical支持DDL搭建教程.md)
- [pglogical.so：加载机制拆解](../../postgresql/L14-replication-logical/pglogical.so.md)
- [pglogical：回调接口与 DDL 通道](../../postgresql/L14-replication-logical/pglogical详解/index.md)
- [PolarDB：DDL 自动传输原理](../../postgresql/L14-replication-logical/ai逻辑解码.md)
- [PolarDB：逻辑解码怎么接 DDL](../../postgresql/L14-replication-logical/polardb逻辑解码源码解读/index.md)
- 主线 · [openGauss：并行解码三层架构](../../postgresql/L14-replication-logical/opengauss-parallel-decoding-design/index.md)
- [逻辑复制发布端现状](../../postgresql/L15-replication-apply/pa_decode/逻辑复制发布端现状.md)
- [PostgreSQL 18 逻辑复制并行解码概要设计说明书](../../postgresql/L15-replication-apply/pa_decode/概要设计说明书-v2.md)
- [TWPA 概要设计文档](../../postgresql/L15-replication-apply/logical_parallel_apply/逻辑复制并行apply概要设计文档.md)
- [逻辑复制并行 Apply 用户接口文档](../../postgresql/L15-replication-apply/logical_parallel_apply/逻辑复制并行apply接口文档.md)
- [TWPA 依赖冲突检测设计文档](../../postgresql/L15-replication-apply/logical_parallel_apply/逻辑复制并行apply依赖冲突检测设计文档.md)
- [Apply Worker：自治事务五处适配](../../postgresql/L14-replication-logical/postgresql-apply-worker-autonomous-transaction/index.md)
- [Babelfish DDL 同步已知限制与客户使用建议](../../postgresql/L15-replication-apply/sqlserver/babelfish ddl已知限制.md)
- [sqlserver模式逻辑复制支持ddl](../../postgresql/L15-replication-apply/sqlserver/sqlserver模式逻辑复制支持ddl.md)
- [SQLServer模式逻辑复制DDL支持 - 架构分析](../../postgresql/L15-replication-apply/sqlserver/sqlserver逻辑复制ddl-html.html)
- [支持逻辑复制同步 DDL 适配 SQL Server 方案](../../postgresql/L15-replication-apply/sqlserver/支持逻辑复制同步ddl适配sqlserver方案.md)
- [逻辑解码ddl replay支持sqlserver模式](../../postgresql/L15-replication-apply/逻辑解码ddl replay支持sqlserver模式.md)
- [内核执行 Babelfish 上下文需要考虑的问题](../../postgresql/L15-replication-apply/sqlserver/内核执行babelfish上下文需要考虑的问题.md)
- [逻辑复制适配sqlserver模式分区表问题分析](../../postgresql/L15-replication-apply/sqlserver/bbf创建分区表.md)
