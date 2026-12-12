---
title: "SQL 表面与运维"
description: "pgvector 在 SQL 层暴露了什么，以及扩展怎么升级：三个新类型、40 个算子、24 个 operator class、两句 CREATE ACCESS METHOD；43 个升级脚本构成的升级链、开发期版本号与内容错位的陷阱、跨版本升级为什么不需要 REINDEX。"
cascade:
  categories:
    - SQL 表面与运维
tags:
  - SQL 表面与运维
---

# SQL 表面与运维

pgvector 在 SQL 层暴露了什么，以及扩展怎么升级：三个新类型、40 个算子、
24 个 operator class、两句 `CREATE ACCESS METHOD`；43 个升级脚本构成的升级链、
开发期版本号与内容错位的陷阱、跨版本升级为什么不需要 `REINDEX`。

L1 到 L4 讲的都是**里面**——类型怎么存、距离怎么算、索引怎么建、怎么扫。
这一系列站在**外面**，看 pgvector 作为一个 PostgreSQL 扩展的公开表面。

## 本系列文章

- [SQL 表面：pgvector 往数据库里注册了什么](./sql-registration/index.md) —— 起步文
- [升级与运维：43 个脚本、版本号陷阱与重建索引](./upgrade-and-operations/index.md) —— 进阶文

## 这一系列覆盖的源码

| 文件 | 行数 | 讲什么 |
| --- | --- | --- |
| `sql/vector.sql` | 1217 | 全部 SQL 表面：类型、函数、算子、opclass、access method、cast、聚合 |
| `sql/vector--0.8.7--0.9.0.sql` | 7 | 0.9.0 的升级脚本 |
| `vector.control` | 5 | `default_version` 与 `relocatable` |
| `Makefile` | 2 | `EXTVERSION` 与 base 脚本的生成规则 |

**版本锚点**：`/Users/growduduan/cwork/pgvector`，
`git describe` = `v0.8.7-147-g11d2b80`，HEAD = `11d2b80`。

## SQL 表面一张表

| 类别 | 数量 |
| --- | --- |
| 新类型 | 3（`vector` / `halfvec` / `sparsevec`，外加借用的内置 `bit`） |
| 函数 | 115 |
| 算子 | 40（`vector` 14 / `halfvec` 14 / `bit` 2 / `sparsevec` 10） |
| operator class | 24（21 个 ANN + 3 个 btree） |
| access method | 2（`ivfflat` / `hnsw`） |
| cast | 23 |
| 聚合 | 4（`avg` / `sum` × `vector` / `halfvec`） |

## 一个必须知道的运维事实

`sql/vector.sql` 在**开发期**是「下一个发布版」的脚本，
`vector.control` 的 `default_version` 只在发布提交里改。

所以在 0.9.0 发布之前，从 git 装出来的扩展**版本号是 0.8.7、
内容却是 0.9.0 的**——此时跑 `ALTER EXTENSION vector UPDATE TO '0.9.0'`
会因为函数已存在而失败。详见
[第二章 10.2](./upgrade-and-operations/index.md)。

## 这条线的完整读法

| 系列 | 主题 |
| --- | --- |
| L1 | 四种类型的内存布局与距离算子 |
| L2 | 两张类型适配表与索引访问方法 |
| L3 | HNSW 的分层图 |
| L4 | IVFFlat 的倒排 |
| L5 | SQL 表面与运维 |

**先字节、再算子、再骨架、再算法、最后表面。**
读完 L5，「pgvector 是什么」这个问题就有了完整的答案：
它是一个往 PostgreSQL 里注册了 3 个类型、2 种索引访问方法、
24 个 operator class 的扩展。

## 下一系列之后

往后还有两个系列：

- [L6 为什么 PostgreSQL 不够](../L6-why-postgres-falls-short/_index.md) ——
  退回去讲「在 pgvector 之前，PostgreSQL 自己站在哪里」；
- [L7 落地与调优](../L7-deployment-and-tuning/_index.md) ——
  站到外面，看一条真实的链路怎么搭起来、怎么调好。

再往后是 [PostgreSQL 源码内核](../../postgresql/_index.md) 合集——
那里讲的是 pgvector 挂靠的那个索引框架本身。
