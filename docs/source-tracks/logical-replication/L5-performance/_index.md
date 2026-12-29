---
title: "大事务、并行与监控"
cascade:
  categories:
    - 大事务、并行与监控
tags:
  - 大事务、并行与监控
---

# 大事务、并行与监控

结合复制槽统计和 worker 状态，判断大事务落盘、并行回放和延迟。

[返回逻辑复制合集](/learning/logical-replication/)

- 主线 · [逻辑解码：streaming 与 spill 的分界](../../postgresql/L14-replication-logical/postgresql-logical-replication-streaming-spill/index.md)
- [逻辑解码：流式发布的完整链路](../../postgresql/L14-replication-logical/postgresql-logical-replication-stream-publisher/index.md)
- [逻辑解码：spill 文件的增长方程](../../postgresql/L14-replication-logical/postgresql-logical-replication-spill-deep-dive/index.md)
- [并行 Apply：解码与回放的全景](../../postgresql/L14-replication-logical/postgresql-logical-replication-parallel-worker/index.md)
- 主线 · [并行 Apply：运行机制](../../postgresql/L14-replication-logical/postgresql-apply-parallel-worker/index.md)
- [并行 Apply：Leader 的指挥中枢](../../postgresql/L14-replication-logical/postgresql-apply-leader-worker-code-analysis/index.md)
- [并行 Apply：lock_stream 死锁防护](../../postgresql/L14-replication-logical/postgresql-apply-parallel-lock-stream/index.md)
- [并行 Apply：参数调优](../../postgresql/L14-replication-logical/postgresql-logical-replication-apply-parallel-tuning/index.md)
- 主线 · [逻辑复制：监控视图与诊断 SQL](../../postgresql/L14-replication-logical/postgresql-logical-replication-monitoring/index.md)
- 主线 · [主备切换：逻辑订阅怎样跟上新主库](pg18-failover/index.md)
- 主线 · [故障转移槽排障：WAL 位置相同为什么还不能切换](pg18-slotsync/index.md)
- [逻辑复制：性能与速率基准](../../postgresql/L14-replication-logical/postgresql-logical-replication-throughput-benchmark/index.md)
- [PostgreSQL Logical Replication Benchmark Suite](../../postgresql/L15-replication-apply/逻辑复制性能测试.md)
