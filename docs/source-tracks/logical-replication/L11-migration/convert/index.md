---
date: 2026-12-29 16:03:00
author: growdu
description: "pg_createsubscriber 借用已有物理副本作为存量基线。转换之前，先确定失去一台物理备库的代价。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# 从物理备库转换到逻辑订阅的边界

pg_createsubscriber 借用已有物理副本作为存量基线。转换之前，先确定失去一台物理备库的代价。

[交互推演](/labs/logical-replication/#failover) · PostgreSQL 18.7 · L11 第 4 讲

## 选择候选副本

假设业务库有一台专用于迁移的 PG18 物理备库。它和发布端有共同的物理历史。不要把无关的独立集群目录传给工具，也不要占用唯一的容灾副本。

在副本机器上核对安装版本和选项。下面只展示 dry-run，路径指向专用的已停止候选副本，连接串使用事先配置的服务名。

```bash
pg_createsubscriber --help
pg_createsubscriber --dry-run -D /lab/standby -d sales -p 55482 \
  -P 'service=migration_source' -U migration_admin
```

```mermaid
flowchart LR
 A[检查两端身份和设置] --> B[安排发布与逻辑槽]
 B --> C[物理恢复到交接点]
 C --> D[提升并建立订阅]
 D --> E[核对后续变化]
```

## 读源码时跟踪什么

从 check_publisher 与 check_subscriber 看容量、数据库和身份检查。跟到 create_publication、create_subscription，思考为什么已有存量时需要避免再复制一遍。比较转换前后的系统标识、数据库范围、订阅连接和遗留物理槽。

本路径会改变候选副本的角色，不能用来直接做跨大版本升级。若要恢复原物理拓扑，应事先准备重新建立物理副本的资源和流程。

本篇只核对 PG18 源码与命令选项，没有实际转换副本。参阅 [pg_createsubscriber](https://www.postgresql.org/docs/18/app-pgcreatesubscriber.html)。

## 源码对照

- [src/bin/pg_basebackup/pg_createsubscriber.c:check_publisher](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/bin/pg_basebackup/pg_createsubscriber.c#L876)
- [src/bin/pg_basebackup/pg_createsubscriber.c:create_subscription](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/bin/pg_basebackup/pg_createsubscriber.c#L1810)

[用 pg_upgrade 前怎样核查逻辑槽和订阅](../upgrade/index.md)　·　[返回 L11](/learning/logical-replication/L11/)
