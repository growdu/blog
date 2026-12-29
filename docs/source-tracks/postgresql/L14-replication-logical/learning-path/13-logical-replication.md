---
description: "从一条 UPDATE 出发，理解 PostgreSQL 18 逻辑复制的搭建、事务解码、协议传输与订阅端回放。"
---
# 逻辑复制：为什么需要，怎么工作

一张订单表从主库同步到分析库，分析库还需要保留自己的索引。物理复制重放 WAL 中的存储变化，逻辑复制则按表和行的逻辑变化传递数据。两端可以使用不同的大版本；表结构仍需事先准备。

本章以 PostgreSQL 18 上游为基准。先跑通一条 UPDATE，再沿同一条链路定位源码。表全部就绪后，同一订阅按发布端提交顺序应用事务；多个独立订阅之间没有统一提交顺序。

## 1. 先跑通：发布、订阅、验证

准备两个独立 PostgreSQL 18 实例，分别称为发布端和订阅端。发布端使用数据库 `app`，设置 `wal_level = logical`，重启后确认；为复制槽和 WAL sender 留出容量。订阅端也需要足够的后台 worker。以下管理命令用实验实例的超级用户执行；连接串应由订阅端访问，发布端的 `pg_hba.conf` 需允许该账号连接。

如果两个库共用一个实例，自动建槽会等待当前事务结束。请改用[同实例实验](../logical_use.md)，先单独建槽。以下 SQL 只用于两个独立实例。

发布端执行。

```sql
CREATE TABLE public.orders (id integer PRIMARY KEY, amount integer NOT NULL);
INSERT INTO public.orders VALUES (1, 100);
CREATE PUBLICATION orders_pub FOR TABLE public.orders;
CREATE ROLE replicator WITH LOGIN REPLICATION PASSWORD 'replace_me';
GRANT CONNECT ON DATABASE app TO replicator;
GRANT USAGE ON SCHEMA public TO replicator;
GRANT SELECT ON public.orders TO replicator;
```

订阅端执行，用实际地址和凭据替换示例值。请在自动提交模式下单独执行建订阅语句。

```sql
CREATE TABLE public.orders (id integer PRIMARY KEY, amount integer NOT NULL);
CREATE SUBSCRIPTION orders_sub
  CONNECTION 'host=publisher dbname=app user=replicator password=replace_me'
  PUBLICATION orders_pub;
```

默认会先复制已有行，再追赶增量。订阅创建后异步进行初始同步，先在订阅端执行下面两条查询。等状态为 `r`，并确认金额为 100，再做增量实验。

```sql
SELECT r.srsubstate, r.srsublsn
FROM pg_subscription_rel r JOIN pg_subscription s ON s.oid = r.srsubid
WHERE s.subname = 'orders_sub' AND r.srrelid = 'public.orders'::regclass;
SELECT amount FROM public.orders WHERE id = 1;
```

发布端执行并提交更新。

```sql
UPDATE public.orders SET amount = 120 WHERE id = 1;
```

订阅端查询 `SELECT * FROM public.orders;`，最终应看到金额 120。若未变化，先看订阅端 `pg_stat_subscription` 和服务日志，再看发布端 `pg_replication_slots` 是否活跃。实验结束后在订阅端执行 `DROP SUBSCRIPTION orders_sub;`，确认发布端对应槽已清理。

## 2. 点击观察一条 UPDATE 的旅程

选择任一步查看发生了什么。流程展示普通已提交事务的主路径；初始同步和大事务流式传输见后续专题。

<style>
.pg-orders {border:1px solid #94a3b8;border-radius:14px;padding:16px;margin:20px 0;overflow-wrap:anywhere}
.pg-orders label {display:inline-block;color:inherit;font-size:inherit;border:1px solid #94a3b8;border-radius:8px;padding:6px 10px;margin:4px;cursor:pointer}
.pg-orders label:has(:checked) {background:#0f766e;color:white}
.pg-orders label:focus-within {outline:3px solid #d97706}
.pg-orders input[type=radio] {position:absolute;opacity:0;width:1px;height:1px}
.pg-orders section {padding:12px;border-left:3px solid #0d9488;margin-top:10px}
@supports selector(:has(*)) {
.pg-orders section {display:none}
.pg-orders:has(#pg-orders-0:checked) section:nth-child(1) {display:block}
.pg-orders:has(#pg-orders-1:checked) section:nth-child(2) {display:block}
.pg-orders:has(#pg-orders-2:checked) section:nth-child(3) {display:block}
.pg-orders:has(#pg-orders-3:checked) section:nth-child(4) {display:block}
.pg-orders:has(#pg-orders-4:checked) section:nth-child(5) {display:block}
}
@media (prefers-reduced-motion:no-preference) { .pg-orders section {animation:pgStep .25s ease-out} }
@keyframes pgStep {from {opacity:.4;transform:translateY(5px)} to {opacity:1;transform:translateY(0)}}
</style>
<div class="pg-orders" role="group" aria-label="订单 1 · 发布端 → 协议 → 订阅端">
<strong>订单 1 · 发布端 → 协议 → 订阅端</strong><div>
<label><input type="radio" name="pg-orders" id="pg-orders-0" checked>① 写 WAL</label>
<label><input type="radio" name="pg-orders" id="pg-orders-1">② 解码</label>
<label><input type="radio" name="pg-orders" id="pg-orders-2">③ 发送</label>
<label><input type="radio" name="pg-orders" id="pg-orders-3">④ 找行</label>
<label><input type="radio" name="pg-orders" id="pg-orders-4">⑤ 提交</label>
</div><div aria-live="polite">
<section><strong>发布端 100 → 120　｜　订阅端 100</strong><p>更新产生 WAL。此时即使磁盘已有记录，事务仍可以回滚。</p></section>
<section><strong>事务提交　｜　订阅端 100</strong><p>解码器按事务归集行变化。普通非流式路径等到提交才输出。若改成回滚，这条更新就到此为止。</p></section>
<section><strong>BEGIN → RELATION → UPDATE → COMMIT</strong><p>pgoutput 按发布规则筛选。第一次发送该表时先给出列和键的描述，后续可以复用。这里传递新行 (1, 120)，不会重跑原 SQL。</p></section>
<section><strong>订阅端正在更新　｜　其他会话仍读到 100</strong><p>apply worker 将远端表映射到 public.orders。主键没变，从新行取 id = 1，找到目标行后在本地事务中写入 120。</p></section>
<section><strong>订阅端新快照读到 120</strong><p>本地事务提交后，新查询能看到结果。复制进度反馈还有自己的发送时机，发布端的槽可能稍后才显示新位置。</p></section>
</div></div>

## 3. 三个容易混淆的概念

- **publication** 决定发布哪些表和变更；**subscription** 管理连接、槽和订阅端 worker。
- **逻辑解码** 是把 WAL 转为应用可理解的变更；内置逻辑复制使用 pgoutput 和逻辑协议，不是发送原始 SQL。
- **复制槽** 保留消费所需的 WAL 等资源。confirmed_flush_lsn 是消费者确认的位置，restart_lsn 是仍可能需要的最早 WAL 位置；两者不必相等。槽长期不消费可能造成磁盘压力。

## 4. 初始数据为什么不会漏

每张表先由表同步 worker 在一致性快照下复制，再追赶复制期间产生的变更，与主 apply worker 协调交接。初始 COPY 与增量回放是不同阶段，表没有就绪前不要假定两端完全一致。

```sql
-- 订阅端：每张表的同步状态
SELECT srrelid::regclass, srsubstate FROM pg_subscription_rel;
-- 发布端：槽保留与确认位置
SELECT slot_name, active, restart_lsn, confirmed_flush_lsn
FROM pg_replication_slots WHERE slot_type = 'logical';
```

**试着改变一个条件**。如果 COPY 读到的是 100，读完前发布端就提交了 120，订阅端还会收到更新吗？打开[订阅端第 9 节](../../L15-replication-apply/learning-path/23-subscription-apply-and-ddl-sync.md)，逐步切换快照、追赶和接管。

## 5. 对照源码继续追踪

以下路径相对于 PostgreSQL 源码根目录，以符号为定位依据：

| 问题 | 源码入口 |
| --- | --- |
| 谁读取和分派 WAL？ | `src/backend/replication/walsender.c`；`logical/decode.c` 的 `LogicalDecodingProcessRecord` |
| 谁组织事务？ | `src/backend/replication/logical/reorderbuffer.c` 的 `ReorderBufferCommit` |
| 谁生成消息？ | `src/backend/replication/pgoutput/pgoutput.c` 的 `pgoutput_change`；`logical/proto.c` |
| 谁接收并执行？ | `src/backend/replication/logical/worker.c` 的 `ApplyWorkerMain`、`apply_handle_update` |
| 谁负责初始同步？ | `src/backend/replication/logical/tablesync.c` 的 `TablesyncWorkerMain` |

路径中的 `logical/…` 均相对 `src/backend/replication/`。读源码时先追一次提交，再分别进入历史目录快照、流式事务和并行 apply。

## 6. 边界与下一步

上游 PostgreSQL 18 不复制 DDL 和序列状态；行数据中的序列生成值仍会复制。订阅端表结构须兼容，新增列时可考虑先改订阅端。冲突可能停止回放，部分找不到目标行的更新或删除会被跳过。不要未经分析就跳过事务。

- [逻辑复制：一次完整实操](../logical_use.md)
- [逻辑解码：从 WAL 到行级变更](../逻辑解码/index.md)
- [监控与诊断 SQL](../postgresql-logical-replication-monitoring/index.md)
- [订阅端 apply 与 DDL 同步](../../L15-replication-apply/learning-path/23-subscription-apply-and-ddl-sync.md)

参考 [PostgreSQL 18 逻辑复制](https://www.postgresql.org/docs/18/logical-replication.html)与[上游限制](https://www.postgresql.org/docs/18/logical-replication-restrictions.html)。

主线衔接：[上一章：物理复制](../../L13-replication-physical/learning-path/12-physical-replication.md) · [下一章：订阅端 apply 与 DDL 同步](../../L15-replication-apply/learning-path/23-subscription-apply-and-ddl-sync.md)
