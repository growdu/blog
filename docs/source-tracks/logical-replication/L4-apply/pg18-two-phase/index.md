---
date: 2026-12-29 10:04:00
author: growdu
categories:
  - PostgreSQL 逻辑复制
tags:
  - PostgreSQL
  - 逻辑复制
  - two-phase
description: "让同一笔门店写入分别提交和回滚，观察订阅状态、本地 GID、可见性和槽清理。"
---

# 两阶段提交：准备之后，报表库能看见什么

> PG18 双库实验 · 第 5 / 5 篇 · [从环境准备开始](../../L1-start/pg18-publication/index.md)

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | PostgreSQL 18.7 · 两阶段提交 | 2026-12-29 |

新门店 9 正在等待外部系统确认。业务库已经执行 PREPARE TRANSACTION，报表库能否提前做好提交准备，同时让查询仍然只看到门店 7 和 8？

本篇用相同的写入走两次。第一次提交，第二次回滚。每一步都从 S 用独立语句读取，避免旧快照干扰判断。

[交互实验 · 在准备完成后选择提交或回滚](/labs/logical-replication/#prepared)

## 一、先确认订阅具备两阶段能力

P 和 S 分别检查 `SHOW max_prepared_transactions;`。隔离实例都设为 10，并且当前没有未决的预备事务。两张表已经同步完成，订阅名为 lr_sub。

第一次实验直接对启用中的订阅修改 two_phase，PG18.7 返回了这个错误。

```text
ERROR:  cannot set option "two_phase" for enabled subscription
```

改为在 S 依次执行，使用 psql 自动提交。停用期间 P 仍有槽，注意 WAL 保留空间。

```sql
ALTER SUBSCRIPTION lr_sub DISABLE;
ALTER SUBSCRIPTION lr_sub SET (two_phase = true);
ALTER SUBSCRIPTION lr_sub ENABLE;
```

在 S 检查实际状态，等待 e 再继续。

```sql
SELECT subenabled, subtwophasestate
FROM pg_subscription WHERE subname = 'lr_sub';
```

| 值 | 含义 | 下一步 |
| --- | --- | --- |
| d | 功能关闭 | 核对订阅选项 |
| p | 已请求，尚未生效 | 检查有无订阅表、每张表是否就绪和进程状态 |
| e | 已生效 | 开始 PREPARE 对照实验 |

`src/include/catalog/pg_subscription.h:LOGICALREP_TWOPHASE_STATE_DISABLED` 附近定义了这三个值。`src/backend/replication/logical/worker.c:run_apply_worker` 附近可以看到更新为 ENABLED 的分支。状态切换可能很快，不一定能抓到 p。

在 P 查看槽的 two_phase 标志。不要仅凭参数修改成功就开始计时。

```sql
SELECT slot_name, active, two_phase
FROM pg_replication_slots WHERE slot_name = 'lr_sub';
```

## 二、停在 PREPARE 这一步

在 P 执行，先不要提交。

```sql
BEGIN;
INSERT INTO public.lr_shop VALUES (9);
PREPARE TRANSACTION 'lr_choice';
```

PREPARE 把事务转为等待最终决议的状态。此时会话已离开事务块。事务仍可能持有锁，需要及时收尾。

在两端各执行下面的查询。等 S 的预备事务出现，再查询业务表。

```sql
SELECT gid, transaction, prepared, owner, database
FROM pg_prepared_xacts
WHERE database = current_database();

SELECT * FROM public.lr_shop ORDER BY id;
```

实测 P 用的名字是 lr_choice，S 则为 `pg_gid_16391_758`。S 的查询只返回 7 和 8。目标端已经做了工作，普通会话仍看不见 9。

```mermaid
sequenceDiagram
  participant P as 业务库
  participant A as 订阅进程
  participant S as 报表库
  P->>A: BEGIN PREPARE 和行变化
  P->>A: PREPARE
  A->>S: 使用本地 GID 准备事务
  Note over S: 普通查询返回 7 和 8
  alt 外部决定提交
    P->>A: COMMIT PREPARED
    A->>S: 完成本地提交
  else 外部决定撤销
    P->>A: ROLLBACK PREPARED
    A->>S: 撤销本地预备事务
  end
```

## 三、第一次走提交路径

在 P 单独执行。确认 S 的预备事务消失，并用新的 SELECT 看到门店 9。

```sql
COMMIT PREPARED 'lr_choice';
```

为第二次实验复用同一个主键，在 P 清除刚才的测试行，等 S 恢复为 7、8。

```sql
DELETE FROM public.lr_shop WHERE id = 9;
```

## 四、第二次走回滚路径

在 P 重做相同的写入。只有第一次预备事务已经结束，才能复用同一个 GID。

```sql
BEGIN;
INSERT INTO public.lr_shop VALUES (9);
PREPARE TRANSACTION 'lr_choice';
```

先等 S 的预备事务再次出现。本次实测本地名称为 `pg_gid_16391_760`。再在 P 单独执行下列语句。

```sql
ROLLBACK PREPARED 'lr_choice';
```

回到 S。重新查询 pg_prepared_xacts 和门店表，核对完整的状态变化。

| 时刻 | S 上本实验的预备事务 | S 上新查询看到的门店 |
| --- | --- | --- |
| 第一次准备 | pg_gid_16391_758 | 7、8 |
| 提交处理完毕 | 无 | 7、8、9 |
| 清理并第二次准备 | pg_gid_16391_760 | 7、8 |
| 回滚处理完毕 | 无 | 7、8 |

两次结果都有一个共同点。单独观察“预备事务消失”无法判断最终决定，必须同时核对业务数据。

## 五、跟踪协议与本地事务

```mermaid
flowchart TD
  A{已启用两阶段解码吗} -->|否| B[等待最终提交再输出普通事务]
  A -->|是| C[向目标发送准备阶段]
  C --> D[根据订阅和远端 XID 生成本地 GID]
  D --> E{最终消息}
  E -->|提交| F[提交同一笔预备事务]
  E -->|回滚| G[撤销同一笔预备事务]
```

PG18 的逻辑复制协议从版本 3 起支持两阶段消息。本例关闭流式传输，只跟踪普通准备路径。对照 `src/include/replication/logicalproto.h:LogicalRepPreparedTxnData`，关注 xid 与 end_lsn。

在 `src/backend/replication/logical/worker.c` 中依次定位这些调用点。

| 行号 | 入口 | 为什么要看 |
| --- | --- | --- |
| 1053 | apply_handle_begin_prepare | 找到事务开始的处理位置 |
| 1092 | TwoPhaseTransactionGid | 用订阅 OID 和远端 XID 生成名称 |
| 1109 | 设置来源位置 | 对照上一篇的普通提交路径 |
| 1190 | apply_handle_commit_prepared | 根据同一映射找到要提交的本地事务 |
| 1239 | apply_handle_rollback_prepared | 跟踪撤销时的查找与进度处理 |
| 1297 | apply_handle_stream_prepare | 扩展阅读流式事务的另一条入口 |

若准备修改 GID 生成方式，必须同时考虑三个处理分支，还要考虑升级前已经留下的预备事务。只更新创建路径会使后续决议无法定位旧事务。

## 六、哪些结论不能从这个实验推出

两阶段复制让 S 能提前准备本地事务。它不会替应用决定最终提交，也不能靠这个选项保证两个实例在同一个时刻对查询可见。外部协调、网络延迟和同步复制等待是独立问题。

若 S 已准备但 P 的最终决定尚未传来，先核对协调者的决定、源端事务和复制链路。不要根据等待时长直接在 S 手工提交或回滚。长时间未决的事务可能继续持锁并影响清理。

PG18 已启用两阶段提交时，刷新发布列表受限制，要求 copy_data 为 false。前面把新增门店表的全量复制安排在启用 two_phase 之前，就是为了保留门店 7。

## 七、收尾并确认释放

确认两次事务都已处理完毕。在 S 执行，保持 P 可达。

```sql
DROP SUBSCRIPTION lr_sub;
```

在 P 确认主槽消失。本次实验最后返回 0。

```sql
SELECT count(*) FROM pg_replication_slots
WHERE slot_name = 'lr_sub';
```

若 P 无法连接，正常删除可能失败。确实需要先解除本地关联时，可以在停用后把 slot_name 设为 NONE，再删除本地订阅。必须记录原槽名，并在 P 恢复后核对和清理遗留槽。不要把这个例外流程当作正常下线步骤。

本例结束后若要复用同一个测试库，可以在 P 删除实验发布，再分别在两端删除这两张实验表。仅对自己创建的隔离测试对象执行。

```sql
-- 仅 P
DROP PUBLICATION lr_pub;
-- P 和 S 分别执行
DROP TABLE public.lr_shop, public.lr_sale;
```

## 实验验收清单

- 能解释订单 1 和 2 分别为什么进入和离开报表。
- 能区分刷新发布表清单与重新复制已有表。
- 能用门店 8 证明暂停期间的增量已补齐。
- 能分别计算两个实例各自的 WAL 增量。
- 能用预备事务和业务查询两份证据判断门店 9 的结局。

## 参考资料

对照 [PG18 订阅选项](https://www.postgresql.org/docs/18/sql-createsubscription.html)和[逻辑复制消息格式](https://www.postgresql.org/docs/18/protocol-logicalrep-message-formats.html)。

[逻辑复制合集](/learning/logical-replication/)　·　[上一篇 · Replication Origin：两套 WAL 如何记录同一次提交](../pg18-origin/index.md)
