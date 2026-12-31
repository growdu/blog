---
date: 2026-12-29 11:02:00
author: growdu
categories:
  - PostgreSQL 逻辑复制
tags:
  - PostgreSQL
  - 逻辑复制
  - redelivery
description: "对比槽确认位置回退和已保存的两次实验，验证重复消息与幂等消费。"
---

# 消息重发：为什么同一条 INSERT 收到两次

> PG18 故障恢复实验 · 第 3 / 3 篇 · [从环境准备开始](../../L4-apply/pg18-atomicity/index.md)

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | PostgreSQL 18.7 · 消息重发 | 2026-12-29 |

业务库只插入一次订单 43，SQL 消费者已经取到了 INSERT。发布端异常重启后，消费者再次读到相同的字节。到底是写了两次，还是读了两次？

打开[崩溃恢复实验](/labs/logical-replication/#recovery)，对比“槽位置回退”和“槽已保存”。这两个分支是独立的 SQL 解码实验，不再使用前两篇的内置订阅。

## 一、让两次读取可以比较

运行第一篇的 `tools/pg18-logical-recovery.sh`。脚本等订单 42 到达后删除原订阅，单独在 P 新建逻辑槽，插件仍用 pgoutput。保留发布 crash_pub。

```sql
SELECT * FROM pg_create_logical_replication_slot('crash_sql','pgoutput');
CHECKPOINT;
```

脚本先执行一次下面的消费查询，处理检查点附近的运行事务记录。然后插入 43 并再次执行该查询。异常重启后第三次执行，对比后两次结果。

```sql
SELECT xid, lsn, encode(data,'hex')
FROM pg_logical_slot_get_binary_changes(
  'crash_sql', NULL, NULL,
  'proto_version','1',
  'publication_names','crash_pub'
)
WHERE get_byte(data,0) = 73;
```

73 是大写 I 的编码。外层 WHERE 只筛选展示的结果，函数仍会消费其他消息。不要对正在使用的业务槽做这种实验。peek 不会像 get 一样推进消费位置，用 peek 反复看见同一条记录也就无法证明发生了崩溃重发。

```sql
INSERT INTO sale VALUES (43);
-- 执行上面的消费查询后，核对确认位置
SELECT confirmed_flush_lsn FROM pg_replication_slots
WHERE slot_name = 'crash_sql';
```

## 二、同一条消息出现两次

PG18.7 的一次运行如下。原始脚本每次使用不同的新实例，事务号、关系 OID 和位置可能改变。

```text
Baseline: 0/1757708
First: 755|0/1757708|49000040004e000174000000023433 confirmed=0/17578A0
After publisher restart: 0/1757708
Second: 755|0/1757708|49000040004e000174000000023433
```

先看中间两行，确认位置从 0/17578A0 回到了 0/1757708。再看两条 INSERT，事务号、消息位置和载荷都相同。末尾 34 33 是文本数字 4 和 3。消息所在位置和消费后确认位置表示不同事件。

```mermaid
sequenceDiagram
  participant C as SQL 消费者
  participant M as 槽的内存状态
  participant D as 槽文件
  D-->>M: 已保存位置 A
  C->>M: 读取订单 43
  M-->>C: 返回 INSERT 并推进到 B
  Note over M,D: B 还没有保存，实例异常退出
  D-->>M: 恢复 A
  C->>M: 再次从槽读
  M-->>C: 同一条 INSERT
```

## 三、为什么另一次没重发

第一次运行直接在 CHECKPOINT 后插入，再消费，没有预先做那次读取。重启前后确认位置都是 0/17578A0，第二次没有 INSERT。调整读取时点后才得到上面的回退记录。仅凭这两个样本不能确定具体是哪一次磁盘保存生效。

从 `src/backend/replication/logical/logicalfuncs.c:pg_logical_slot_get_changes_guts` 跟到 `src/backend/replication/logical/logical.c:LogicalConfirmReceivedLocation`。

确认位置可以先在内存中更新。若同时更新了目录保留下限或重启位置，它还会调用 ReplicationSlotSave。

`src/backend/replication/slot.c:CheckPointReplicationSlots` 附近解释了为什么每一次消费确认不必同步写槽文件。普通运行中的确认单调前进，与崩溃时重新装入旧的持久状态并不矛盾。

```mermaid
flowchart TD
  A[消费者收到一笔事务] --> B{新确认是否保存}
  B -->|已经保存| C[重启后从新位置继续]
  B -->|还没保存| D[可能重读旧区间]
  D --> E{消费者是否记录业务事件}
  E -->|已记录| F[跳过重复副作用]
  E -->|未记录| G[可能再次计费]
```

脚本若提示未观察到重发窗口，先对照启动日志、检查点和确认位置。即使配置相同，运行时点也会影响结果。

## 四、把重复读取变成可验证的业务结果

假设每张订单只赠送一次积分。为每次赠送生成稳定事件 ID，并把去重记录和加积分的动作放入同一个目标数据库事务。下列独立练习可在空测试库里执行。

```sql
CREATE TEMP TABLE applied_event(event_id text PRIMARY KEY);
CREATE TEMP TABLE points(account_id int PRIMARY KEY, total int NOT NULL);
INSERT INTO points VALUES (7,0);

WITH accepted AS (
  INSERT INTO applied_event VALUES ('store-A/order-43/grant-1')
  ON CONFLICT DO NOTHING
  RETURNING event_id
)
UPDATE points SET total = total + 10
WHERE account_id = 7 AND EXISTS (SELECT FROM accepted);

TABLE points;
```

保持同一会话，只重复 WITH 到 UPDATE 这一条语句。第一次更新一行，第二次更新零行，积分仍为 10。这里预先保证账户 7 存在。真实消费者还要在账户不存在或写入失败时回滚去重记录。

若相同订单还能再次合法赠送，事件 ID 必须能区分两次赠送。仅靠主键会误删合法变化。XID 会回卷，一条事务内也可能有多条变化，不能把 XID 当全局事件 ID。

## 五、重发和丢失要分别防

上面的练习只解决重复执行的问题。SQL get 消费完成后，外部程序若尚未写入目标库就退出，仍可能丢失结果。需要严格控制确认顺序的消费者应使用能自主发送反馈的复制协议客户端，在目标事务和进度持久化后再确认。

发邮件、支付等外部动作还需要接收方支持幂等键，或先在目标事务内持久化待投递事件。数据库中的去重表本身无法撤销已经发送的请求。

## 复盘清单

- 哪次调用推进了消费进度？能否区分 get 与 peek？
- 观察到重复时，能否同时拿出槽确认变化、原始消息和目标状态？
- 在提交目标事务以后、确认以前退出，重启后会重复产生业务副作用吗？

参考 [PG18 逻辑解码与复制槽](https://www.postgresql.org/docs/18/logicaldecoding-explanation.html)。

[逻辑复制合集](/learning/logical-replication/)　·　[上一篇 · 崩溃恢复：本地提交、刷盘和远端反馈](../../L4-apply/pg18-durability/index.md)
