---
date: 2026-12-29 10:00:00
author: growdu
categories:
  - PostgreSQL 逻辑复制
tags:
  - PostgreSQL
  - 逻辑复制
  - publication
description: "用 PG18 存储生成列、列清单和复合键，解释跨越过滤边界时 UPDATE 为什么变成 INSERT 或 DELETE。"
---

# 发布规则：订单如何进入报表库

> PG18 双库实验 · 第 1 / 5 篇 · 发布端 P 与订阅端 S

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | PostgreSQL 18.7 · 发布规则 | 2026-12-29 |

业务库有两张订单，金额分别为 80 和 120。报表库只收金额至少 100 的订单，还要一列双倍积分。订单备注不能出现在报表表中。

先猜一个问题。把金额从 80 改成 110，报表库根本没有这行，怎么执行 UPDATE？

## 一、用两套 PG18 实例做五个连续实验

准备两个独立的 PostgreSQL 18 实例，各用一个空测试库。下文把业务库叫作 P，报表库叫作 S。都使用 public 模式。所有写操作只在标出的那端执行。

| 关卡 | 改动 | 在另一端检查什么 |
| --- | --- | --- |
| 发布 | 限制行和列 | 初始只有订单 2 |
| 订阅 | 更新金额、新增门店表 | 进出范围、历史门店 |
| 槽 | 暂停订阅后写入 | 重连能否补齐 |
| Origin | 再改一次金额 | 远端和本地位置如何变化 |
| 两阶段提交 | 先准备再决定 | 何时能读到新门店 |

两端先查配置。最后一篇需要两边都允许预备事务，实验实例启动时各设为 10。生产环境按实际并发规划，部分参数修改后需要重启。

```sql
SELECT name, setting, context
FROM pg_settings
WHERE name IN ('wal_level','max_wal_senders',
               'max_replication_slots','max_worker_processes',
               'max_logical_replication_workers',
               'max_prepared_transactions');
```

P 的 `wal_level` 应为 logical。为主连接和初始表同步预留发送进程与槽，S 要有空闲后台进程。测试使用能管理发布和订阅的实验账号，复制连接还需要登录、复制、读取源表以及通过连接认证的权限。

## 二、先定义业务表，再定义复制范围

在 P 执行。把 amount 放进复合主键是为了让旧金额也进入行身份。真实订单系统通常仍希望 id 唯一，后面会讨论这种简化的代价。

```sql
CREATE TABLE public.lr_sale (
  id int NOT NULL,
  amount int NOT NULL,
  note text,
  gross int GENERATED ALWAYS AS (amount * 2) STORED,
  PRIMARY KEY (id, amount)
);

INSERT INTO public.lr_sale(id,amount,note)
VALUES (1,80,'x'), (2,120,'y');

CREATE PUBLICATION lr_pub
FOR TABLE public.lr_sale (id, amount, gross)
WHERE (amount >= 100);
```

这条语句做了三个选择。表成员决定从哪张表读，WHERE 决定哪行属于报表，列清单决定发送哪些字段。此时尚未创建订阅，创建发布本身不会启动一条持续发送的连接。

```sql
SELECT pubname, schemaname, tablename, attnames, rowfilter
FROM pg_publication_tables
WHERE pubname = 'lr_pub';

SELECT id,amount,gross FROM public.lr_sale
WHERE amount >= 100;
```

第一条查询核对实际成员、列名和表达式。第二条给出预期初始集合，只有 `(2,120,240)`。在 S 预建目标表，等下一篇订阅它。

```sql
CREATE TABLE public.lr_sale (
  id int, amount int, gross int,
  PRIMARY KEY (id, amount)
);
```

这里故意把目标 gross 定义为普通整数。PG18 可在显式列清单中包含存储生成列，接收端直接保存计算结果。没有显式列清单时，发布选项 `publish_generated_columns = stored` 可以纳入存储生成列。若目标端自己生成该值，就从发送清单中排除这列，避免两端同时承担计算职责。

## 三、同一个 UPDATE 有四种结果

```mermaid
flowchart TD
  A[更新前后各计算一次过滤条件] --> B{旧行满足吗}
  B -->|否| C{新行满足吗}
  B -->|是| D{新行满足吗}
  C -->|否| E[无行消息]
  C -->|是| F[INSERT]
  D -->|否| G[DELETE]
  D -->|是| H[UPDATE]
```

打开[行过滤实验](/labs/logical-replication/#filter)，先预测，再拖动金额。实验台用两列和 FULL 展示协议字节，本篇用复合键和三列验证相同的判定规则。两者的报文字节数会不同。

| 旧 → 新 | 目标集合发生的变化 | 输出 |
| --- | --- | --- |
| 80 → 110 | 新增一行 | I |
| 120 → 90 | 移出一行 | D |
| 110 → 130 | 保留并修改 | U |
| 80 → 90 | 仍在范围外 | 无 |

旧金额从哪里来？更新或删除时，解码器需要旧身份列来判断旧行是否满足过滤条件。若只有 id 是主键且沿用默认行身份，旧金额可能不可得。即使发布定义能够创建，后续写入也可能报错。

### 四种行身份怎么选

| 模式 | 定位旧行的依据 | 对本实验的影响 |
| --- | --- | --- |
| DEFAULT | 主键 | 复合键提供旧金额 |
| USING INDEX | 合格的唯一索引 | 可在保留 id 主键时，另建包含金额的非延迟、非部分、列均非空的唯一索引 |
| FULL | 完整旧行 | 本例列清单漏掉了 note，不能直接照搬 |
| NOTHING | 不提供旧身份 | 无法支持本例发布的 UPDATE 和 DELETE |

复合主键允许同一 id 配两个金额。实验始终只给每个 id 插入一行。若要求数据库强制 id 唯一，要另加约束，或保留原主键并选择合格的复制身份索引。

## 四、多条规则叠加时怎么算

假设同一订阅还订阅另一个发布，对同一张表、同一操作使用 `amount < 20`，列清单相同。10 和 120 都能通过，50 不能。多条适用的行过滤条件按 OR 合并。若有一个适用发布没有过滤条件，该操作就能覆盖全部行。

同表的列清单必须兼容。不要尝试用两个不同清单拼成一张宽表。TRUNCATE 也没有逐行判断步骤，行过滤无法限制它的作用范围。只想处理行级变化时，明确配置 publish 操作集合。

## 五、从目录到输出插件

以 PG18 提交 `fc1dbe144d2` 为准。先看配置在哪里存，再看运行时在哪里做决定。

| 入口 | 对照实验 |
| --- | --- |
| `src/backend/commands/publicationcmds.c:832` | CreatePublication 处理发布定义 |
| `src/include/catalog/pg_publication.h:127` | Publication 表示发布级配置 |
| `src/backend/replication/pgoutput/pgoutput.c:126` | RelationSyncEntry 缓存单表所需信息 |
| `src/backend/replication/pgoutput/pgoutput.c:916` | pgoutput_row_filter_init 汇总适用表达式 |
| `src/backend/replication/pgoutput/pgoutput.c:1301` | pgoutput_row_filter 比较新旧行 |

如果准备修改过滤规则，先区分语法检查和运行时判定。增加一种允许的表达式，需要验证建发布时的限制、旧行是否提供所需字段，以及初始复制与增量输出的结果能否一致。

自测一下。把 100 改成 101 时，两次都满足条件，为什么目标端仍需要旧金额？因为本例的复制身份本身也在改变，目标端需要用旧键找到更新前的行。

对照 [PG18 行过滤](https://www.postgresql.org/docs/18/logical-replication-row-filter.html)与[生成列复制](https://www.postgresql.org/docs/18/logical-replication-gencols.html)。

[逻辑复制合集](/learning/logical-replication/)　·　[下一篇 · 订阅生命周期：从首次复制到新增表](../pg18-subscription/index.md)
