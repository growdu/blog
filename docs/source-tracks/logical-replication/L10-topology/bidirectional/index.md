---
date: 2026-12-29 15:00:00
author: growdu
description: "在两个 PG18 实例用站点分区键和 origin=none 同步库存，区分防止回传与解决冲突。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# 两个站点都能写，如何避免循环

在两个 PG18 实例用站点分区键和 origin=none 同步库存，区分防止回传与解决冲突。

[交互推演](/labs/logical-replication/#origin) · PostgreSQL 18.7 · L10 第 1 讲

## 先约定谁有权写哪一行

A 维护自己的库存，B 维护自己的库存。商品号都为 1，身份是二元组。两边分别执行以下定义。

```sql
CREATE TABLE stock(site text,item int,qty int,PRIMARY KEY(site,item));
CREATE PUBLICATION stock_pub FOR TABLE stock;
```

在仓库根目录运行 `bash tools/logical-replication/bidirectional.sh`。两个空库都从空表开始，订阅均指定 origin=none 和 copy_data=false。先建立两个方向再写入。初始值为 7 和 9，各站点只更新自己的行一次。

```mermaid
sequenceDiagram
 participant A
 participant B
 A->>B: A 商品 1 库存 8
 B->>A: B 商品 1 库存 10
 Note over A,B: 回放事务带来源，下一跳过滤
```

PG18.7 两边都查到 A、1、8 和 B、1、10，订阅错误计数为零。pgoutput_origin_filter 在要求只发布本地事务时检查来源标识。回放生成的事务带有来源，因而不会原路返回。

## 为什么还需要写入规则

把 A 的库存同时开放给 B 写，会出现两个独立的本地事务。它们都能通过来源检查，传播顺序还可能不同。站点键只提供标识，应用必须限制每个站点的写入范围。跨站点调拨可记录两个独立流水号，按业务规则核对。

已有数据的环境先建立一致基线。COPY 读的是现有行，无法只凭行内容判断最初来自哪个站点。

## 源码对照

- [src/backend/replication/pgoutput/pgoutput.c:pgoutput_origin_filter](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/pgoutput/pgoutput.c#L1767)
- [src/backend/replication/logical/worker.c:apply_handle_commit_internal](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/worker.c#L2301)

[返回 L10](/learning/logical-replication/L10/)　·　[A 到 B 再到 C，数据在哪里停下](../cascade/index.md)
