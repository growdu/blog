---
title: "DDL 同步与扩展设计"
cascade:
  categories:
    - DDL 同步与扩展设计
tags:
  - DDL 同步与扩展设计
---

# DDL 同步与扩展设计

区分 PG18 内置能力和扩展提案，分析 DDL 顺序、对象映射与生命周期。

[返回逻辑复制合集](/learning/logical-replication/)

- 主线 · [DDL 同步：协议里为什么没有 DDL](../../postgresql/L14-replication-logical/DDL.md)
- [逻辑解码：输出插件够不着 DDL](../../postgresql/L14-replication-logical/逻辑解码支持DDL/index.md)
- 主线 · [DDL 同步：与 DML 的时序难题](../../postgresql/L14-replication-logical/postgresql-logical-replication-ddl-dml-ordering/index.md)
- [表同步：DDL 在哪一步执行](../../postgresql/L15-replication-apply/postgresql-tablesync-ddl-timing/index.md)
- [DDL 同步：列清单与列映射的边界](../../postgresql/L14-replication-logical/指定列同步对逻辑复制支持DDL的影响.md)
- [DDL 的 WAL 开销与兼容性评估](../../postgresql/L15-replication-apply/ai_coding/ddl写入wal日志的影响.md)
- [DDL 同步：一条最小侵入的实现链路](../../postgresql/L14-replication-logical/pg15逻辑复制支持DDL.md)
- [DDL 同步：架构与顺序保证](../../postgresql/L14-replication-logical/ddl同步架构.md)
- [DDL 同步：架构与顺序保证（美化版）](../../postgresql/L14-replication-logical/ddl同步架构-html.html)
- [DDL 同步：从系统表到逻辑消息](../../postgresql/L14-replication-logical/逻辑复制支持ddl问题.md)
- [DDL 同步：Replay 框架设计](../../postgresql/L14-replication-logical/逻辑解码DDL-Replay框架设计/index.md)
- [DDL 同步：apply worker 怎么跟上 DML](../../postgresql/L14-replication-logical/postgresql-logical-replication-ddl-trigger-apply-worker/index.md)
- [设计草稿 · DDL 消息的存储与生命周期](../../postgresql/L15-replication-apply/ai_coding/ddl存储生命周期.md)
- [逻辑复制支持DDL需求分析](../../postgresql/L15-replication-apply/逻辑复制支持DDL需求分析.md)
- [逻辑复制支持DDL概要设计](../../postgresql/L15-replication-apply/ai_coding/逻辑复制支持DDL概要设计.md)
- [逻辑复制DDL支持详细设计方案](../../postgresql/L15-replication-apply/ai_coding/ddl_design_improve.md)
- [支持ddl评审相关问题](../../postgresql/L15-replication-apply/支持ddl评审相关问题.md)
- [逻辑复制支持同步系统表概要设计](../../postgresql/L15-replication-apply/ai_coding/逻辑复制支持同步系统表概要设计.md)
- [PostgreSQL 逻辑复制支持系统表同步详细设计文档](../../postgresql/L15-replication-apply/ai_coding/新增逻辑复制同步系统表.md)
- [逻辑复制支持DDLAI提示词](../../postgresql/L15-replication-apply/ai_coding/逻辑复制支持DDLAI提示词.md)
