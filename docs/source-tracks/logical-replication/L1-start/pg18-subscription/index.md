---
date: 2026-12-29 10:01:00
author: growdu
categories:
  - PostgreSQL 逻辑复制
tags:
  - PostgreSQL
  - 逻辑复制
  - subscription
description: "用两次跨界更新和一张新表，观察 COPY、表状态交接与 REFRESH PUBLICATION。"
---

# 订阅生命周期：从首次复制到新增表

> PG18 双库实验 · 第 2 / 5 篇 · [从环境准备开始](../pg18-publication/index.md)

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | PostgreSQL 18.7 · 订阅生命周期 | 2026-12-29 |

报表库接到了订单 2。第二天业务库把门店表也加入发布，报表库却没有门店 7。该等一等，还是需要执行一条命令？

## 一、在 S 建立订阅

沿用第一篇的 P 和 S。P 已有 `lr_pub`，S 已建空表 `public.lr_sale`。把下面的连接参数换成 S 可以访问的 P 实例地址和实验账号。实验用两个不同实例，使用 psql 自动提交，每条管理语句单独执行。

```sql
CREATE SUBSCRIPTION lr_sub
CONNECTION 'host=/path/to/socket port=55487 dbname=postgres user=lab_user'
PUBLICATION lr_pub
WITH (streaming = off);
```

这里关闭大事务流式传输，方便跟踪普通提交路径。初始复制仍启用。默认情况下，S 连接 P、请求创建同名逻辑槽并登记要同步的表。命令返回时，后台复制可能刚开始。

```mermaid
sequenceDiagram
  participant S as 订阅端
  participant P as 发布端
  participant T as 表同步进程
  S->>P: 获取发布表并建立主槽
  S->>T: 分派新表
  T->>P: 建立同步起点并读取快照
  P-->>T: COPY 初始集合
  T->>P: 追赶同步期间的变更
  T-->>S: 交接同步位置
  S->>S: 主进程负责后续增量
```

## 二、把订阅、表、进程分开看

在 S 执行。下面的查询可以重复运行。用 psql 的 `\watch 1` 每秒刷新最近一条查询，Ctrl+C 停止刷新。

```sql
SELECT oid, subenabled, subslotname, subpublications
FROM pg_subscription WHERE subname = 'lr_sub';

SELECT r.srrelid::regclass AS rel, r.srsubstate, r.srsublsn
FROM pg_subscription_rel r
JOIN pg_subscription s ON s.oid = r.srsubid
WHERE s.subname = 'lr_sub';

SELECT worker_type, pid, relid::regclass, received_lsn
FROM pg_stat_subscription WHERE subname = 'lr_sub';
```

| 表状态 | 含义 | 读者应检查什么 |
| --- | --- | --- |
| i | 已登记，等待初始化 | 是否有同步进程名额 |
| d | 正在复制数据 | 源表权限、数据量和锁 |
| f | 已完成初始复制 | 后续追赶是否继续 |
| s | 表同步完成，等待交接 | 主进程是否赶到交接位置 |
| r | 已就绪 | 用新的查询核对数据 |

小表转瞬就到 r，观察不到中间状态很正常。点开[初始同步时间轴](/labs/logical-replication/#sync)，把提交放在快照前后各看一次。发布参数 publish 中的操作类型限制只影响后续增量，初始复制仍可能带入存量数据。

在 S 等 lr_sale 为 r，执行 `TABLE public.lr_sale;`。PG18.7 实测只有以下一行。

```text
 id | amount | gross
  2 |    120 |   240
```

## 三、用两次更新验证跨界

在 P 执行第一条。在 S 用新查询确认行数变成 2 后，再在 P 执行第二条。

```sql
UPDATE public.lr_sale SET amount = 110 WHERE id = 1;
-- 等 S 有两行后再继续
UPDATE public.lr_sale SET amount = 90 WHERE id = 2;
```

S 最终只保留 `(1,110,220)`。第二次更新后如果报表库是空的，先确认第一次更新是否确实应用，再看目标表是否被其他会话修改。不要在长时间保持的可重复读快照里观察变化。

## 四、新表为什么没跟上

在 P 建一张已有一条数据的表，加入现有发布。

```sql
CREATE TABLE public.lr_shop(id int PRIMARY KEY);
INSERT INTO public.lr_shop VALUES (7);
ALTER PUBLICATION lr_pub ADD TABLE public.lr_shop;
```

此时重新查看 S 上的表状态。发布端已经有新成员，订阅端还没有为它建立同步任务。先在 S 预建同名表，然后主动刷新。

```sql
CREATE TABLE public.lr_shop(id int PRIMARY KEY);
ALTER SUBSCRIPTION lr_sub REFRESH PUBLICATION;
```

等 S 两张表都为 r，再执行 `TABLE public.lr_shop;`。实验读到了 7。已经同步过的订单表不会因为这次刷新重做全量复制。

```mermaid
flowchart LR
  A[发布端新增成员] --> B[订阅端预建表]
  B --> C[刷新发布列表]
  C --> D{新表需要存量吗}
  D -->|默认| E[COPY 后追赶]
  D -->|已自行对齐| F[跳过初始数据]
```

`WITH (copy_data = false)` 会跳过新增表的存量。若目标库没有预装门店 7，后续更新也未必能补回这行。已有表修改行过滤条件再刷新，同样不能指望系统自动清理旧行或补入全部历史行。

## 五、生命周期中的几个独立开关

| 目标 | 操作 | 后续责任 |
| --- | --- | --- |
| 暂停 | DISABLE | 观察槽保留量 |
| 恢复 | ENABLE | 核对进程与数据 |
| 预建槽 | 创建订阅时指定 create_slot=false 和 slot_name | 核实槽所在库、插件、消费起点 |
| 离线登记 | connect=false | 另行准备槽，启用后刷新表清单 |
| 下线 | DROP SUBSCRIPTION | 确认关联槽已清理 |

现在保留订阅，后面还有三次实验。DROP 的正常路径和发布端不可达的处理见最后一篇。

## 六、阅读 PG18 的控制流程

`src/include/catalog/pg_subscription.h:109` 的 Subscription 描述整个订阅。`src/include/catalog/pg_subscription_rel.h:69` 则定义了单表的 READY 状态。它们回答不同的问题。

从 `src/backend/commands/subscriptioncmds.c:565` 的 CreateSubscription 开始，和同文件 `:846` 的 AlterSubscription_refresh 对读。若要改变新增表的默认行为，先跟踪 copy_data 如何决定单表初态，再验证已有表刷新不会重复 COPY。

最后看 `src/backend/commands/subscriptioncmds.c:1658` 的 DropSubscription。删除本地目录项与清理远端槽涉及不同实例，远端连接异常时要单独处理。

参考 [CREATE SUBSCRIPTION](https://www.postgresql.org/docs/18/sql-createsubscription.html) 和 [ALTER SUBSCRIPTION](https://www.postgresql.org/docs/18/sql-altersubscription.html)。

[逻辑复制合集](/learning/logical-replication/)　·　[上一篇 · 发布规则：订单如何进入报表库](../pg18-publication/index.md)　·　[下一篇 · 复制槽实操：暂停订阅后数据去哪了](../../L3-protocol/pg18-slot/index.md)
