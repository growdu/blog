---
description: "理解发布、订阅和复制槽的分工，了解逻辑复制的适用场景。"
---
# 逻辑复制基础

业务库里有订单、客户和库存三张表，报表库只需要订单，还想给它加一个专用索引。逻辑复制可以只同步订单表，让两边各自维护索引。

假设订单 1 的金额从 100 改成了 120。这次更新会经过三步。

1. 发布端用 **publication** 指定要共享的表和操作。逻辑解码从 WAL 中提取这笔事务的行变更。
2. 订阅端用 **subscription** 连接发布端。发布端的复制槽记录消费进度，保留仍需读取的 WAL。
3. 订阅端按主键找到订单 1，应用变更并提交。此后新查询就能读到 120。

默认情况下，订阅会先复制表中已有的数据，再追赶期间提交的变化。要提前准备兼容的目标表。PostgreSQL 18 的内置逻辑复制不会自动同步建表语句或序列状态。

**[进入 PostgreSQL 逻辑复制合集 →](/learning/logical-replication/)**

从双库实验开始，逐步观察事务解码、初始同步和冲突处理，再对照源码追踪一次 UPDATE。

在[一次更新（逻辑复制合集）](/labs/logical-replication/?from=postgresql/L14#update)里从 100 跟到 120，分别记录发布端提交和订阅端新查询可见的时刻。

## 1 同系列前后文

- 上一篇：[物理复制与流复制](../../L13-replication-physical/learning-path/12-physical-replication.md)
- 下一篇：[进阶特性](../../L06-access-index/learning-path/10-advanced-topics.md)
