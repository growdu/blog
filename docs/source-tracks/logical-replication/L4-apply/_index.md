---
title: "表同步与订阅端回放"
cascade:
  categories:
    - 表同步与订阅端回放
tags:
  - 表同步与订阅端回放
---

# 表同步与订阅端回放

跟随一条 UPDATE 从表同步进入常规回放，定位缺行和唯一键冲突。

[返回逻辑复制合集](/learning/logical-replication/)

- 主线 · [Replication Origin：两套 WAL 如何记录同一次提交](pg18-origin/index.md)
- 主线 · [两阶段提交：准备之后，报表库能看见什么](pg18-two-phase/index.md)
- 主线 · [订阅端 apply 与 DDL 同步：远端事务怎么在本地重放](../../postgresql/L15-replication-apply/learning-path/23-subscription-apply-and-ddl-sync.md)
- [Apply Worker：进程模型三坐标](../../postgresql/L14-replication-logical/postgresql-subscriber-process-model/index.md)
- [Apply Worker：一个进程撑全场](../../postgresql/L14-replication-logical/postgresql-logical-replication-worker-model/index.md)
- [Apply Worker：1655 行源码解析](../../postgresql/L14-replication-logical/postgresql-apply-parallel-worker-code-analysis/index.md)
- [Apply Worker：与客户端执行差在哪](../../postgresql/L14-replication-logical/postgresql-apply-vs-client-dml/index.md)
- 主线 · [逻辑复制：一条 UPDATE 的全库之旅](../../postgresql/L15-replication-apply/postgresql-logical-replication-one-update-tour/index.md)
- [分区表：逻辑复制的全链路](../../postgresql/L14-replication-logical/postgresql-logical-replication-with-partitioned-tables/index.md)
- [分区表：INSERT 到 leaf 的完整时序](../../postgresql/L14-replication-logical/postgresql-logical-replication-partitioned-insert-flow/index.md)
- 主线 · [apply 冲突：七类遭遇与三层处置](../../postgresql/L15-replication-apply/postgresql-apply-conflict-handling/index.md)
- 主线 · [回放原子性：第二张表被锁住，第一行可见吗](pg18-atomicity/index.md)
- 主线 · [崩溃恢复：本地提交、刷盘和远端反馈](pg18-durability/index.md)
- [逻辑复制：always-secure search path](../../postgresql/L14-replication-logical/always-secure-search-path/index.md)
