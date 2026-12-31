---
date: 2026-12-29 17:01:00
author: growdu
description: "用同一笔混合事务对照 peek 与 get，区分输出选择和复制槽进度。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# 过滤掉一张表后还能重新消费吗

用同一笔混合事务对照 peek 与 get，区分输出选择和复制槽进度。

[交互推演](/labs/logical-replication/#oid) · PostgreSQL 18.7 · L12 第 2 讲

## 同一批变化，读两遍

接上节。在临时副本的 [count.t](https://github.com/growdu/blog/blob/master/tools/logical-replication/plugin/count.t) 中定位 `relation filter`。下面是对应的 psql 写法，只适用于已加载 lr_count、创建 lab 槽且没有积压的独立实验库。

```sql
SELECT 'foo'::regclass::oid AS target \gset
BEGIN;
INSERT INTO foo VALUES (4);
INSERT INTO bar VALUES (5);
COMMIT;
SELECT data FROM pg_logical_slot_peek_changes(
 'lab',NULL,NULL,'only_oid', :'target');
SELECT data FROM pg_logical_slot_get_changes('lab',NULL,NULL);
```

第一次的 I 是 1，第二次的 I 是 2。先读 startup 的选项解析，再读 change：表 OID 不等时返回，匹配的变化仍进入同一笔事务的计数器。两次调用分别建立解码上下文，第二次不会继承第一次传入的条件。

## 交换调用顺序

假设先调用带过滤的 get，再用不带过滤的 peek。没有其他写入时，第二次读不到 bar。即使整笔都写 bar，commit 主动省略零计数摘要，get 仍可能推进读取进度。可对照最后两项测试，在两次读取之间查询以下字段。

```sql
SELECT confirmed_flush_lsn, restart_lsn
FROM pg_replication_slots WHERE slot_name='lab';
```

前者用于观察确认，后者还受解码重启需求约束，不能要求两个值同步跳动。在线系统若希望独立回放两条数据流，应分别规划读取进度与滞留预算。

## 为什么不按名字比较

本例取当前数据库的关系标识，重命名不必更新规则。删表重建可能换 OID，分区实际写入的关系也可能与配置的父表不同。用 `tableoid::regclass` 核查实际行落在哪张表。这个条件只控制计数，不能代替访问权限。

## 源码对照

- [src/backend/replication/logical/logical.c:startup_cb_wrapper](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/logical.c#L892)
- [src/backend/replication/logical/logical.c:change_cb_wrapper](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/logical.c#L1215)
- [src/backend/replication/logical/logicalfuncs.c:pg_logical_slot_get_changes_guts](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/logicalfuncs.c#L291)

[一行写了三次，输出插件数几次](../callbacks/index.md)　·　[返回 L12](/learning/logical-replication/L12/)　·　[只收到 INSERT，能交给下游吗](../consumer/index.md)
