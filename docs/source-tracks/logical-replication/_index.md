---
title: "PostgreSQL 逻辑复制"
cascade:
  categories:
    - PostgreSQL 逻辑复制
tags:
  - PostgreSQL 逻辑复制
---

# PostgreSQL 逻辑复制

从一笔订单开始，跟踪 PostgreSQL 18 如何把 WAL 变成订阅端的行变化，再动手复现故障、迁移数据和编写输出插件。

## 第一次搭建

[动手验证 · 提交和回滚后各查一次订单](/labs/logical-replication/#update)

- [入门与搭建](./L1-start/_index.md) — 让订单表跑通初始同步和增量更新，验证两端结果。

## 追踪一次更新

[动手验证 · 在报文中找出事务提交的位置](/labs/logical-replication/#wire)

- [逻辑解码与事务重组](./L2-decoding/_index.md) — 跟踪 WAL 记录如何按事务重组，理解目录快照的作用。
- [发布、协议与复制槽](./L3-protocol/_index.md) — 追踪 pgoutput 发出的变更，区分发送、确认和保留位置。
- [协议与大字段](./L8-wire/_index.md) — 从一段十六进制载荷识别事务边界，追踪大字段的拆分与恢复。
- [表同步与订阅端回放](./L4-apply/_index.md) — 跟随一条 UPDATE 从表同步进入常规回放，定位缺行和唯一键冲突。

## 定位故障与迁移

[动手验证 · 判断能否把写入切到新库](/labs/logical-replication/#cutover)

- [大事务、并行与监控](./L5-performance/_index.md) — 结合复制槽统计和 worker 状态，判断大事务落盘、并行回放和延迟。
- [故障定位与恢复](./L9-incidents/_index.md) — 从接收中断、锁等待和 WAL 丢失中选择恢复方案，再逐键验收。
- [复制拓扑与权限](./L10-topology/_index.md) — 按数据归属设计双向和级联链路，核验源端读取与目标端回放身份。
- [在线迁移与升级](./L11-migration/_index.md) — 实测 PG14 到 PG18 的迁移，比较序列交接、集群升级与物理备库转换。

## 编写插件与测试

[动手验证 · 预测保存点回滚后的计数](/labs/logical-replication/#plugin)

- [输出插件和事务消费者](./L12-dev/_index.md) — 编译一个计数插件，再用真实 pgoutput 消息验证消费者的事务边界。
- [内核插桩与回归测试](./L13-debug/_index.md) — 从一次输出定位 C 调用点，用隔离构建和 TAP 断言验证改动。

## 比较扩展方案

[动手验证 · 交换两端加列的顺序](/labs/logical-replication/#schema)

- [DDL 同步与扩展设计](./L6-ddl/_index.md) — 区分 PG18 内置能力和扩展提案，分析 DDL 顺序、对象映射与生命周期。
- [第三方实现与内核方案](./L7-implementations/_index.md) — 对照不同实现，分析并行解码、DDL 传输和跨数据库适配的约束。
