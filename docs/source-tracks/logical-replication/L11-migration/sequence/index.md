---
date: 2026-12-29 16:01:00
author: growdu
description: "对照 setval 的第三个参数、序列缓存和旧写入者，设计可检查的切换边界。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# 账单已经到 2，为什么下一次还会取到 1

对照 setval 的第三个参数、序列缓存和旧写入者，设计可检查的切换边界。

[交互推演](/labs/logical-replication/#cutover) · PostgreSQL 18.7 · L11 第 2 讲

## 把行值和取号器分开

逻辑复制把显式 ID 写入目标表。PG14 到 PG18 的实验中，目标已经有 1 和 2，序列查询仍返回 1 和 false。此时调用 nextval 会给出 1。

```sql
SELECT pg_get_serial_sequence('public.bill','id');
SELECT last_value,is_called FROM public.bill_id_seq;
SELECT min(id),max(id),count(*) FROM public.bill;
```

在这个空环境里，只有两次默认取号，步长为正一且没有额外缓存。停止写入并确认账单 2 到达后，在 S 执行以下语句。

```sql
SELECT setval('public.bill_id_seq',2,true);
INSERT INTO public.bill(amount) VALUES (130) RETURNING id;
```

结果为 3。若第三个参数为 false，下次会返回 2。setval 的效果不会随普通事务回滚而撤销。不要在生产切换前使用随意取号来做无副作用检查。

```mermaid
flowchart TD
 A[隔离旧写入者] --> B[排空连接池与缓存]
 B --> C[比较两端序列和实际键值]
 C --> D[按步长与业务保留范围定起点]
 D --> E[目标端受控试写]
```

## 哪些表不能直接取 max

删除过大号记录、回滚过事务、号段已经外发时，max(id) 可能低于安全位置。负步长、循环序列和多个表共用同一序列也需要分别处理。记录旧端最后分配范围、目标保留号段和仍可写入的连接，按实际步长选择下一合法值。

## 源码对照

- [src/backend/replication/logical/worker.c:apply_handle_insert_internal](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/worker.c#L2513)
- [src/backend/commands/sequence.c:do_setval](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/commands/sequence.c#L957)

[PG14 到 PG18 的在线迁移演练](../cross-version/index.md)　·　[返回 L11](/learning/logical-replication/L11/)　·　[用 pg_upgrade 前怎样核查逻辑槽和订阅](../upgrade/index.md)
