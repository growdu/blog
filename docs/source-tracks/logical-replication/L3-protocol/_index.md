---
title: "发布、协议与复制槽"
cascade:
  categories:
    - 发布、协议与复制槽
tags:
  - 发布、协议与复制槽
---

# 发布、协议与复制槽

追踪 pgoutput 发出的变更，区分发送、确认和保留位置。

[返回逻辑复制合集](/learning/logical-replication/)

- 主线 · [复制槽实操：暂停订阅后数据去哪了](pg18-slot/index.md)
- 主线 · [逻辑复制：walsender 主链路分析](../../postgresql/L14-replication-logical/逻辑复制源码分析.md)
- [pgoutput：变更可见性调用栈](../../postgresql/L14-replication-logical/pgoutput_change到HeapTupleSatisfiesVisibility调用栈分析/index.md)
- [pg_recvlogical：只读消费者](../../postgresql/L14-replication-logical/pg-recvlogical-deep-dive/index.md)
- [逻辑复制：一个事务的完整旅程](../../postgresql/L14-replication-logical/postgresql-logical-replication-end-to-end-flow/index.md)
- 主线 · [逻辑复制：LSN 推进全景](../../postgresql/L14-replication-logical/postgresql-logical-replication-lsn-flow/index.md)
- 主线 · [消息重发：为什么同一条 INSERT 收到两次](pg18-redelivery/index.md)
- [逻辑复制：restart_lsn 怎么推进](../../postgresql/L14-replication-logical/postgresql-logical-replication-slot-lsn-advance/index.md)
