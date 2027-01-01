---
description: "逻辑复制同步 DDL 的完整链路：发布端在 ProcessUtility 拦截、编码成逻辑消息进 WAL，订阅端解码并重放；讲清为什么不能直接传 SQL 文本，以及 DDL 与 DML 的顺序保证从哪来。"
---
# DDL 同步：架构与顺序保证

一条 DDL 要从源库走到订阅端，中间要穿过捕获、编码、传输、解码、重放五道关口。这篇按这五道关口拆开讲，每一关口都落到 PG 18 的真实源码位置上。

本文针对 PostgreSQL 18.x（源码树 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）。**版本边界要先说清楚**：PG 18 上游没有「DDL 同步」这个特性。

## 整体架构

```shell
┌──────────────────────────────────────────────────────────────┐
│                     Publisher Side                           │
├──────────────────────────────────────────────────────────────┤
│ ProcessUtility()                                             │
│         ↓                                                    │
│ CapturePublicationSyncDDL()                                  │
│         ↓                                                    │
│  DDL Rule Filter                                             │
│ (DDL Type / Schema / Regex / Plugin Rule)                    │
│         ↓                                                    │
│ pg_publication_sync                                          │
└───────────────────────┬──────────────────────────────────────┘
                        │
                        ▼

┌──────────────────────────────────────────────────────────────┐
│               Logical Replication Layer                      │
├──────────────────────────────────────────────────────────────┤
│ Logical Decoding → pgoutput → Replication Protocol           │
└───────────────────────┬──────────────────────────────────────┘
                        │
                        ▼

┌──────────────────────────────────────────────────────────────┐
│                     Subscriber Side                          │
├──────────────────────────────────────────────────────────────┤
│ apply_handle_ddl()                                           │
│         ↓                                                    │
│  DDL Rule Filter                                             │
│ (subddl / Security / Object Rule / Regex Rule)              │
│         ↓                                                    │
│ Replay Framework                                             │
│         ↓                                                    │
│ execute_publication_sync_sql_command()                       │
└───────────────┬───────────────┬───────────────┬──────────────┘
                │               │               │
                ▼               ▼               ▼
       ┌─────────────┐  ┌─────────────┐  ┌─────────────┐
       │ Babelfish   │  │ Oracle      │  │ MySQL       │
       │ Adapter     │  │ Adapter     │  │ Adapter     │
       └─────────────┘  └─────────────┘  └─────────────┘
```

## 分层架构

```shell
┌──────────────────────────────────────────────┐
│               DDL Producer                   │
├──────────────────────────────────────────────┤
│ Capture → Rule Filter → Message Store        │
│            (pg_publication_sync)             │
└──────────────────┬───────────────────────────┘
                   │
                   ▼

┌──────────────────────────────────────────────┐
│          Replication Transport               │
├──────────────────────────────────────────────┤
│ Logical Decoding → pgoutput → Protocol       │
└──────────────────┬───────────────────────────┘
                   │
                   ▼

┌──────────────────────────────────────────────┐
│            DDL Replay Framework              │
├──────────────────────────────────────────────┤
│ Apply → Rule Filter → Replay Engine          │
└──────────────────┬───────────────────────────┘
                   │
        ┌──────────┼──────────┐
        ▼          ▼          ▼
   Babelfish    Oracle      MySQL
    Adapter     Adapter     Adapter
```

上面两张图是**目标架构**，不是 PG 18 的现状。下面先把「现状与目标的差距」钉死，再逐道关口讲 PG 18 提供了哪些积木。

## 边界：PG 18 里这四个函数一个都没有

（原文写的是 `CapturePublicationSyncDDL()`、`pg_publication_sync`、`apply_handle_ddl()`、`execute_publication_sync_sql_command()`，PG 18 里其实一个都不存在。）

这不是笔误，是版本边界问题。`pg_publication` 的目录定义里只有七个布尔/字符字段，没有 `ddl` 这一项：

```c
// src/include/catalog/pg_publication.h:41-44
	bool		puballtables;

	/* true if inserts are published */
	bool		pubinsert;
```

（`src/include/catalog/pg_publication.h:CATALOG`）

`pubviaroot` 在 `CATALOG()`，`pubgencols` 在 `src/include/catalog/pg_publication.h:CATALOG`。所以「`CREATE PUBLICATION ... WITH (ddl='table,others')`」这种语法在内核里不存在。

订阅端也一样。`LOGICAL_REP_MSG_MESSAGE` 在协议里是 `'M'`（`src/include/replication/logicalproto.h:LOGICAL_REP_MSG_MESSAGE`），但 PG 18 的 apply worker 收到它之后**什么都不做**：

```c
// src/backend/replication/logical/worker.c:3457-3464
		case LOGICAL_REP_MSG_MESSAGE:

			/*
			 * Logical replication does not use generic logical messages yet.
			 * Although, it could be used by other applications that use this
			 * output plugin.
			 */
			break;
```

（`src/backend/replication/logical/worker.c:apply_dispatch`）

这段注释是「上游不做 DDL 复制」最硬的证据。所以任何 DDL 同步实现，要么自己写输出插件加自己的 apply handler，要么用 pglogical、PolarDB 这类第三方实现。

## 发布端：拦截点只有一个

PG 里所有 DDL 最终都从 `ProcessUtility()` 出去。它是 DDL 拦截的**唯一**稳定入口：

```c
// src/backend/tcop/utility.c:518-525
	if (ProcessUtility_hook)
		(*ProcessUtility_hook) (pstmt, queryString, readOnlyTree,
								context, params, queryEnv,
								dest, qc);
	else
		standard_ProcessUtility(pstmt, queryString, readOnlyTree,
								context, params, queryEnv,
								dest, qc);
```

（`src/backend/tcop/utility.c:ProcessUtility` 是 `ProcessUtility()` 的定义行，钩子变量 `ProcessUtility_hook` 在 `src/backend/tcop/utility.c:ProcessUtility_hook`）

为什么是这个点，而不是去解析 SQL 文本？因为 `ProcessUtility()` 拿到的 `PlannedStmt` **已经解析成语法树了**，同时 `stmt_location` / `stmt_len` 又指回原始查询文本里的那段子串。

也就是说，拦截点同时给得出两样东西：**结构化的语义**（这是一条 `AlterTableStmt`，不是一条 `CreateStmt`）和**原始文本**（要不要重写 SQL 由实现自己决定）。这两样正是 DDL 同步最需要的输入。

PG 自带的 event trigger 机制走的是同一条路，只是分叉在 `ProcessUtilitySlow()`（`src/backend/tcop/utility.c:ProcessUtilitySlow`）里 —— 那是带事件触发器支持的命令的分叉点。第三方 DDL 同步实现通常挂在 `ProcessUtility_hook` 上。

## 为什么不能直接把 SQL 文本传过去

「把源库的 SQL 原样发过去，订阅端执行一遍」是最直觉的方案，也是最难做对的方案。四条理由，每条都能在 PG 源码里找到对应的失败点。

**第一条，对象名冲突。** 订阅端的同名对象可能已经存在。PG 在建表时会显式检查并报 `ERRCODE_DUPLICATE_TABLE`：

```c
// src/backend/catalog/heap.c:1486-1489
	existing_relid = get_relname_relid(relname, relnamespace);
	if (existing_relid != InvalidOid)
		ereport(ERROR,
				(errcode(ERRCODE_DUPLICATE_TABLE),
```

（`src/backend/catalog/heap.c:heap_create_with_catalog`）

原样重放 `CREATE TABLE t (...)` 到一个已经有 `t` 的订阅端，会直接炸掉。传文本就必须定义「已存在怎么办」的语义，而这是对象级的事，不是文本级的事。

**第二条，依赖顺序。** `CREATE VIEW v` 依赖 `CREATE TABLE t`，`ALTER TABLE ... ADD CONSTRAINT` 依赖被引用的列。一串 DDL 文本本身没有依赖图，只能靠执行顺序维持，而跨事务执行时顺序会乱。

**第三条，权限。** 源库里执行 DDL 的角色在订阅端可能根本不存在。PG 的订阅表里留了 `subrunasowner` 这个开关：

```c
// src/include/catalog/pg_subscription.h:73-74
	bool		subrunasowner;	/* True if replication should execute as the
								 * subscription owner */
```

（`src/include/catalog/pg_subscription.h:CATALOG`）

它让 apply 以订阅所有者身份执行 DDL，绕开源库角色的问题。传文本时你得决定用哪个身份跑，身份不对就是一堆权限错误。

**第四条，目标方言。** 图里的 Babelfish / Oracle / MySQL 适配器说明目标端不一定是 PG。`ALTER TABLE ... SET ACCESS METHOD` 在 Oracle 上没有对应物，原样重放一定失败。

结论：真正能跨目标复用的载荷是**结构化的 DDL 事件**（对象类型 + 对象名 + 参数），不是文本。

## DDL 怎么变成一条可传输的消息

PG 18 里有一条现成的通道能把「非 DML 的载荷」塞进逻辑复制流：**逻辑消息**（logical message）。

写入端是 `LogLogicalMessage()`（`src/backend/replication/logical/message.c:LogLogicalMessage`），它把消息注册成一条 WAL 记录：

```c
// src/backend/replication/logical/message.c:64-72
	XLogBeginInsert();
	XLogRegisterData(&xlrec, SizeOfLogicalMessage);
	XLogRegisterData(prefix, xlrec.prefix_size);
	XLogRegisterData(message, size);

	/* allow origin filtering */
	XLogSetRecordFlags(XLOG_INCLUDE_ORIGIN);

	lsn = XLogInsert(RM_LOGICALMSG_ID, XLOG_LOGICAL_MESSAGE);
```

（`src/backend/replication/logical/message.c:LogLogicalMessage` 是 `XLogInsert` 那一行）

WAL 记录的结构是 `xl_logical_message`（`src/include/replication/message.h:xl_logical_message`），里面带 `dbId`、`transactional` 标志、prefix 长度和 payload 长度。注意 `transactional` 这个字段 —— 它决定后面所有的顺序行为。

解码端在 `logicalmsg_decode()`（`src/backend/replication/logical/decode.c:logicalmsg_decode`）。它做完 origin 过滤和快照检查后，把消息排进 reorder buffer：

```c
// src/backend/replication/logical/decode.c:650-655
	ReorderBufferQueueMessage(ctx->reorder, xid, snapshot, buf->endptr,
							  message->transactional,
							  message->message, /* first part of message is
												 * prefix */
							  message->message_size,
							  message->message + message->prefix_size);
```

（`src/backend/replication/logical/decode.c:logicalmsg_decode`）

排序发生在 `ReorderBufferProcessTXN()`（`src/backend/replication/logical/reorderbuffer.c:ReorderBufferProcessTXN`）里，消息和 DML 走同一个分派点：

```c
// src/backend/replication/logical/reorderbuffer.c:2100-2114
static inline void
ReorderBufferApplyMessage(ReorderBuffer *rb, ReorderBufferTXN *txn,
						  ReorderBufferChange *change, bool streaming)
{
	if (streaming)
		rb->stream_message(rb, txn, change->lsn, true,
						   change->data.msg.prefix,
						   change->data.msg.message_size,
						   change->data.msg.message);
	else
		rb->message(rb, txn, change->lsn, true,
					change->data.msg.prefix,
					change->data.msg.message_size,
					change->data.msg.message);
}
```

（`src/backend/replication/logical/reorderbuffer.c:ReorderBufferApplyMessage`）

最终写出到协议的是输出插件的 `message_cb`（`src/include/replication/output_plugin.h:LogicalDecodeMessageCB`）。内置的 pgoutput 实现在 `pgoutput_message()`，落到协议层是 `logicalrep_write_message()`：

```c
// src/backend/replication/logical/proto.c:639-650
void
logicalrep_write_message(StringInfo out, TransactionId xid, XLogRecPtr lsn,
						 bool transactional, const char *prefix, Size sz,
						 const char *message)
{
	uint8		flags = 0;

	pq_sendbyte(out, LOGICAL_REP_MSG_MESSAGE);

	/* encode and send message flags */
	if (transactional)
		flags |= MESSAGE_TRANSACTIONAL;
```

（`src/backend/replication/logical/proto.c:logicalrep_write_message`）

`MESSAGE_TRANSACTIONAL` 定义在 `src/backend/replication/logical/proto.c:MESSAGE_TRANSACTIONAL`。

## 顺序保证：DDL 消息和 DML 消息为什么必须同事务

这是整条链路最容易做错的一环，也是「为什么要区分 DDL 消息与 DML 消息」的答案。

**事务内消息（`transactional = true`）。** 消息进事务队列，和该事务的 DML 排在同一个 TXN 里。事务提交时由 `ReorderBufferProcessTXN()` 按 LSN 顺序一次性吐出，所以订阅端看到的顺序与源库一致。

而且 apply worker 把一个远端事务的全部消息放在**一个本地事务**里应用，提交点在 `apply_handle_commit_internal()`（`src/backend/replication/logical/worker.c:apply_handle_commit_internal`）。这意味着 DDL 和它依赖的 DML 要么一起生效，要么一起回滚。

**非事务消息（`transactional = false`）。** 这类消息不进事务队列，没有 XID，也没有 BEGIN/COMMIT 包裹。它与 DML 的相对顺序**没有任何保证** —— reorder buffer 只保证事务之间按提交 LSN 排序，事务内的消息和事务外的消息不在同一个排序域里。

所以 DDL 同步必须用事务内消息。用非事务消息的结果是：订阅端可能在某条 DML 之后、某条 DDL 之前插入数据，而 DDL 会把那张表改掉。

**跨事务的 DDL 与 DML。** 假设事务 T1 做 `ALTER TABLE t ADD COLUMN c int`，事务 T2 随后 `INSERT INTO t`。如果 T2 先提交，订阅端会先收到 INSERT —— 而订阅端此刻还没有 `c` 这一列，列映射建不起来。

reorder buffer 的排序依据是事务提交 LSN，入口是 `ReorderBufferCommit()`（`src/backend/replication/logical/reorderbuffer.c:ReorderBufferCommit`）。

快照基准点在 `ReorderBufferSetBaseSnapshot()`（`src/backend/replication/logical/reorderbuffer.c:ReorderBufferSetBaseSnapshot`）。

这给出两条硬约束：**DDL 与依赖它的 DML 必须在同一个事务里**；或者 DDL 落地后，发布端必须让订阅端重建一次关系映射。

## 订阅端：解码、分派、重放

订阅端收到的是一条条协议消息，分派入口是 `apply_dispatch()`（`src/backend/replication/logical/worker.c:apply_dispatch`），按消息类型字节 switch。

前面已经看到，`'M'`（逻辑消息）在 PG 18 里被直接忽略。要让 DDL 真正落地，第三方实现要做两件事。

**一，自己接消息。** 在 `apply_dispatch()` 的 switch 里加一个 `LOGICAL_REP_MSG_MESSAGE` 分支，把 payload 交给自己的 replay engine。

**二，重建列映射。** 订阅端的本地关系和远端列的映射是缓存的，缓存在 `LogicalRepRelMapEntry.attrmap` 里，构建入口是 `logicalrep_rel_open()`（`src/backend/replication/logical/relation.c:logicalrep_rel_open`）：

```c
// src/backend/replication/logical/relation.c:441-456
		missingatts = bms_add_range(NULL, 0, remoterel->natts - 1);
		for (i = 0; i < desc->natts; i++)
		{
			int			attnum;
			Form_pg_attribute attr = TupleDescAttr(desc, i);

			if (attr->attisdropped)
			{
				entry->attrmap->attnums[i] = -1;
				continue;
			}

			attnum = logicalrep_rel_att_by_name(remoterel,
												NameStr(attr->attname));

			entry->attrmap->attnums[i] = attnum;
```

（`src/backend/replication/logical/relation.c:logicalrep_rel_open`）

DDL 改列之后，这个映射就过期了。刷新点是 `logicalrep_relmap_update()`（`src/backend/replication/logical/relation.c:logicalrep_relmap_update`），它在收到发布端新的 RELATION 消息时触发。

**结论：DDL 复制必须让发布端在 DDL 之后重新发一次 RELATION 消息，订阅端的映射才会重建。** 这是设计约束，不是可选优化。

## 失败、重试与幂等

apply worker 执行 DDL 失败时，行为和 DML 失败一样：**整个订阅停在这个 LSN 上**，不会跳过、不会继续。订阅端的进度可以从 `pg_stat_subscription` 看：

```sql
-- 订阅端
SELECT subname, worker_type, received_lsn, latest_end_lsn, last_msg_receipt_time
FROM pg_stat_subscription;
```

视图定义在 `src/backend/catalog/system_views.sql`。

幂等要自己保证。DDL 重放最常见的两种场景：

- **对象已存在**（订阅端本来就有这张表）→ 按 `heap_create_with_catalog()` 的检查逻辑（`src/backend/catalog/heap.c:heap_create_with_catalog`）先查存在性，再决定跳过还是对齐后 ALTER。
- **对象不存在**（订阅端是空库）→ 直接创建。

这两种情况必须区分，否则要么重复创建报错，要么该建的没建。

DDL 本身的执行代价也要算进评审：`ALTER TABLE ... ALTER COLUMN TYPE` 必然重写整表。

判断入口是 `ATColumnChangeRequiresRewrite()`（`src/backend/commands/tablecmds.c:ATColumnChangeRequiresRewrite`），实际重写在 `ATRewriteTable()`（`src/backend/commands/tablecmds.c:ATRewriteTable`）。

锁级别由 `AlterTableGetLockLevel()`（`src/backend/commands/tablecmds.c:AlterTableGetLockLevel`）统一决定。

## 怎么验证：把这五道关口逐个跑一遍

发布端建槽、发一条带 DDL 的事务内消息：

```sql
-- 发布端
SELECT pg_logical_slot_get_changes('pgoutput_slot', NULL, NULL);
```

`pg_logical_slot_get_changes()` 的实现入口在 `src/backend/replication/logical/logicalfuncs.c:pg_logical_slot_get_changes`。要造一条 DDL 消息，用 `pg_logical_emit_message()`（`pg_logical_emit_message_bytea`）：

```sql
-- 发布端
BEGIN;
SELECT pg_logical_emit_message(true, 'ddl', 'ALTER TABLE t ADD COLUMN c int');
INSERT INTO t VALUES (1);
COMMIT;
```

注意第一个参数是 `transactional`，这里必须是 `true`，否则顺序保证不成立。

然后在订阅端或者用 `pg_recvlogical` 直接看协议字节：

```bash
pg_recvlogical -d pubsrc -S pgoutput_slot --start -f /dev/stdout
```

输出里会看到 `'M'` 类型的消息夹在 `'I'`（INSERT）前面或后面 —— **位置取决于事务内的写入顺序**，这正是要验证的点。

再验证跨事务的情况：把 `pg_logical_emit_message()` 单独放进一个事务，INSERT 放进另一个事务并先提交，观察订阅端是否在 DDL 之前就收到了数据。

最后验证订阅端的忽略行为：在 PG 18 上订阅端建普通逻辑复制订阅，发一条 `'M'` 消息过去，订阅端**什么都不会发生** —— 因为 `src/backend/replication/logical/worker.c:apply_dispatch` 那个分支是空的。

## 取舍：三条路线

| 路线 | 载荷 | 顺序保证 | 幂等 | 目标端适配 | 代价 |
| --- | --- | --- | --- | --- | --- |
| A：原样传 SQL 文本 | 文本 | 靠事务边界 | 靠 `IF NOT EXISTS` 之类 | 只适用同方言 | 依赖顺序、权限、冲突全要自己解 |
| B：结构化 DDL 事件 | 对象+参数 | 靠事务边界 | 自己定义 | 每个目标一个 adapter | 要写解析器、重写器、幂等层 |
| C：扩展 payload 进 WAL | 二进制 payload | 事务内消息即有 | 自己定义 | 每个目标一个 adapter | 要写输出插件 + apply handler |

PG 18 内核给的是路线 C 的**积木**：逻辑消息通道、事务内排序、协议字节。路线 C 的其余部分（输出插件、apply handler、幂等层）就是 pglogical / PolarDB 这类实现干的活。

路线 A 看着最省事，实际是把全部复杂度推到运行时；路线 B/C 把复杂度前置到编码期，换来运行时可控的失败模式。

## 后续几张图对应的分层

# DDL同步整体架构

```mermaid
flowchart TB

    subgraph PUB["Publisher Side"]
        PU["ProcessUtility()"]
        CAP["CapturePublicationSyncDDL()"]

        PF["DDL Rule Filter
Type / Schema / Regex / Plugin"]

        STORE["pg_publication_sync"]

        PU --> CAP
        CAP --> PF
        PF --> STORE
    end

    subgraph TRANS["Logical Replication Layer"]
        DEC["Logical Decoding"]
        OUT["pgoutput"]
        PROTO["Replication Protocol"]
        DEC --> OUT
        OUT --> PROTO
    end

    subgraph SUB["Subscriber Side"]

        APPLY["apply_handle_ddl()"]

        SF["DDL Rule Filter
subddl / Security / Object Rule"]

        REPLAY["DDL Replay Framework"]

        EXEC["execute_publication_sync_sql_command()"]

        APPLY --> SF
        SF --> REPLAY
        REPLAY --> EXEC
    end

    subgraph ADAPTER["Adapter Framework"]

        PG["PostgreSQL Adapter"]

        BABEL["Babelfish Adapter"]

        ORA["Oracle Adapter"]

        MYSQL["MySQL Adapter"]
    end

    STORE --> DEC

    PROTO --> APPLY

    EXEC --> PG
    EXEC --> BABEL
    EXEC --> ORA
    EXEC --> MYSQL
```

这张图里 `DEC` / `OUT` / `PROTO` 三层是 PG 18 现成的，`CAP` / `APPLY` / `EXEC` 三层要自己写。

# DDL Replication Platform 分层架构

```mermaid
flowchart TB

    subgraph L1["DDL Producer Layer"]

        C1["Capture Framework"]

        C2["Rule Filter Framework"]

        C3["Message Store
pg_publication_sync"]

        C1 --> C2
        C2 --> C3

    end

    subgraph L2["Replication Transport Layer"]

        T1["Logical Decoding"]

        T2["pgoutput"]

        T3["Replication Protocol"]

        T1 --> T2
        T2 --> T3

    end

    subgraph L3["DDL Replay Framework"]

        R1["Apply Worker"]

        R2["Rule Filter"]

        R3["Replay Engine"]

        R1 --> R2
        R2 --> R3

    end

    subgraph L4["Adapter Framework"]

        A1["PostgreSQL"]

        A2["Babelfish"]

        A3["Oracle"]

        A4["MySQL"]

    end

    L1 --> L2

    L2 --> L3

    R3 --> A1
    R3 --> A2
    R3 --> A3
    R3 --> A4
```

这张图强调的是**规则过滤有两道**：发布端一道决定「发不发」，订阅端一道决定「落不落」。两道过滤的规则集如果不一致，订阅端会出现「发布端认为该发、订阅端认为该拦」的空档。

# Replay Framework

```mermaid
flowchart LR

    MSG["DDL Message"]

    RF["Replay Framework"]

    RE["Replay Engine"]

    MSG --> RF

    RF --> RE

    RE --> PG["PostgreSQL Adapter"]

    RE --> BABEL["Babelfish Adapter"]

    RE --> ORA["Oracle Adapter"]

    RE --> MYSQL["MySQL Adapter"]
```

Replay Engine 是目标无关的：输入是结构化 DDL 事件，输出是目标端的操作。Adapter 负责把「加一列」翻译成 PG 的 `ALTER TABLE`、Oracle 的 `ALTER TABLE ADD`、MySQL 的 `ALTER TABLE ADD COLUMN`。

# Dual Rule Filter Framework

```mermaid
flowchart LR

    DDL["DDL SQL"]

    PF["Publisher Rule Filter"]

    MSG["DDL Message"]

    SF["Subscriber Rule Filter"]

    REP["Replay Engine"]

    DDL --> PF

    PF --> MSG

    MSG --> SF

    SF --> REP
```

两道过滤的位置决定了一件事：**发布端的过滤必须在捕获之后、编码之前；订阅端的过滤必须在解码之后、重放之前。** 前者决定载荷是否进 WAL，后者决定载荷是否改订阅端。

# DDL Replication Platform

```mermaid
flowchart TB

    DDL["DDL SQL"]

    CAP["Capture Framework"]

    FILTER["Rule Filter Framework"]

    MSG["DDL Message"]

    TRANS["Replication Transport"]

    REPLAY["Replay Framework"]

    ADAPTER["Adapter Framework"]

    TARGET["Target Database"]

    DDL --> CAP

    CAP --> FILTER

    FILTER --> MSG

    MSG --> TRANS

    TRANS --> REPLAY

    REPLAY --> ADAPTER

    ADAPTER --> TARGET
```

这张是端到端全景。左边三个盒子（捕获、过滤、消息）是发布端的，右边三个（重放、适配、目标库）是订阅端的，中间是 PG 18 已经铺好的传输层。

## 小结

DDL 同步的难点不在「把 DDL 发过去」，在**顺序**和**幂等**两件事上。

- 拦截点是 `ProcessUtility()`，它同时给得出语法树和原始文本。
- 传输通道用逻辑消息，事务内消息才有顺序保证。
- 事务内 DDL 与 DML 同事务，跨事务则必须补发 RELATION 消息。
- 订阅端在 PG 18 上不处理 `'M'` 消息，这是要自己写的部分。
- 幂等靠「对象已存在怎么办」的明确定义，不能靠重试碰运气。

按这五条对着源码位置核一遍，链路上每一环都有落点。
