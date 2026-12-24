---
description: "PostgreSQL 原生 logical decoding 解不出 DDL，因为 output plugin 回调里没有 DDL 这一类；本文讲清底层能力为什么够不着 DDL，以及 pglogical、PolarDB、openGauss 各自怎么绕过去、代价是什么。"
---

# 逻辑解码：输出插件够不着 DDL

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。逻辑解码为什么解不出 DDL：output plugin 回调集合、ReorderBuffer change 类型、订阅端 apply 分派三层证据；logical message 通道的完整走法；pglogical、PolarDB、openGauss 三种绕法的取舍 | 2026-03-06 |
| growdu | 2026-12-24 复查升级至深稿基准：三层证据与 message 全链逐函数贴源码原文（回调结构体、change 枚举、is_publishable_class、DecodeInsert、logicalmsg_decode、pgoutput_message、logicalrep_write_message、apply 分派），新增解码输出路径图、DDL-Replay 框架结构图、gaussdb 中间件一节说明与函数索引表；合并开头重复提问，openGauss 树路径改成本机核验路径 | 2026-12-24 |

> 本文是 L14.3「DDL 同步链路」的第 2 篇。上一篇[《DDL 同步：协议里为什么没有 DDL》](../DDL.md)讲协议层为什么没有 DDL 的位置；本篇钉「原生解码侧为什么够不着」；下一篇[《DDL 同步：一条最小侵入的实现链路》](../pg15逻辑复制支持DDL.md)讲接口层到 apply worker 的完整设计。锚点句法 `src/...:行号` 以 REL_18_7（commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`，树内已核）为准；openGauss 一节锚的是 openGauss-server 树，另行标注。

一条 `ALTER TABLE` 在发布端执行成功，订阅端的同名表纹丝不动——DML 早就复制过去了，DDL 却没有任何效果。这是逻辑复制最常被问到的第一个问题。

先说清问题的形状：源端要把 DDL 转换成一种可存储的格式（SQL 文本或 JSON 这类结构化记录），目标端要把收到的内容翻译成自己认识的 SQL 再执行，中间还需要一条能承载它的通道。

本文针对 PostgreSQL 18.x（源码 `REL_18_7`）回答：**logical decoding 到底能不能把 DDL 解出来？** 结论先给：不能。原生 pgoutput 的解码输出里没有 DDL 这一类 change。但底层能力是有的，问题出在「解码器的 change 类型集合」和「订阅端的 apply 路径」这两处，不是出在 WAL 上。

## 原生 PG：三层证据

原生逻辑复制的流程只有一条主干：

```shell
WAL → logical decoding → output plugin → subscriber
```

WAL 记录的是存储操作，不是原始 SQL。`INSERT INTO t ...` 和 `ALTER TABLE ...` 落到 WAL 里都是 heap 记录：

```shell
heap_insert
heap_update
heap_delete

→ 解码器能看到的只有：
Relation OID
tuple data
```

表结构本身要靠系统 catalog 还原。也就是说 publisher 和 subscriber 必须 schema 完全一致——DDL 不在复制流里，这个前提就得靠人工维护。pglogical 这类方案的主要目标就是补这一块。

「原生不行」不是一句文档结论，源码里有三层可以核。

**第一层：change 的类型集合里没有 DDL。** output plugin 的回调结构体 `OutputPluginCallbacks` 定义在 `src/include/replication/output_plugin.h:216`，全部回调就这些：

```c
// src/include/replication/output_plugin.h:216-243
typedef struct OutputPluginCallbacks
{
	LogicalDecodeStartupCB startup_cb;
	LogicalDecodeBeginCB begin_cb;
	LogicalDecodeChangeCB change_cb;
	LogicalDecodeTruncateCB truncate_cb;
	LogicalDecodeCommitCB commit_cb;
	LogicalDecodeMessageCB message_cb;
	LogicalDecodeFilterByOriginCB filter_by_origin_cb;
	LogicalDecodeShutdownCB shutdown_cb;

	/* streaming of changes at prepare time */
	LogicalDecodeFilterPrepareCB filter_prepare_cb;
	LogicalDecodeBeginPrepareCB begin_prepare_cb;
	LogicalDecodePrepareCB prepare_cb;
	LogicalDecodeCommitPreparedCB commit_prepared_cb;
	LogicalDecodeRollbackPreparedCB rollback_prepared_cb;

	/* streaming of changes */
	LogicalDecodeStreamStartCB stream_start_cb;
	LogicalDecodeStreamStopCB stream_stop_cb;
	LogicalDecodeStreamAbortCB stream_abort_cb;
	LogicalDecodeStreamPrepareCB stream_prepare_cb;
	LogicalDecodeStreamCommitCB stream_commit_cb;
	LogicalDecodeStreamChangeCB stream_change_cb;
	LogicalDecodeStreamMessageCB stream_message_cb;
	LogicalDecodeStreamTruncateCB stream_truncate_cb;
} OutputPluginCallbacks;
```

看清楚：没有 `ddl_cb`。插件能收到的东西只有事务边界（begin/commit）、行变更（change）、表截断（truncate）、通用消息（message）。DDL 在这个接口里没有对应的入口。

**第二层：change 的 action 枚举里也没有 DDL。** ReorderBuffer 里排队的 change 用 `ReorderBufferChangeType` 标注类型，定义在 `src/include/replication/reorderbuffer.h:50`：

```c
// src/include/replication/reorderbuffer.h:50-64
typedef enum ReorderBufferChangeType
{
	REORDER_BUFFER_CHANGE_INSERT,
	REORDER_BUFFER_CHANGE_UPDATE,
	REORDER_BUFFER_CHANGE_DELETE,
	REORDER_BUFFER_CHANGE_MESSAGE,
	REORDER_BUFFER_CHANGE_INVALIDATION,
	REORDER_BUFFER_CHANGE_INTERNAL_SNAPSHOT,
	REORDER_BUFFER_CHANGE_INTERNAL_COMMAND_ID,
	REORDER_BUFFER_CHANGE_INTERNAL_TUPLECID,
	REORDER_BUFFER_CHANGE_INTERNAL_SPEC_INSERT,
	REORDER_BUFFER_CHANGE_INTERNAL_SPEC_CONFIRM,
	REORDER_BUFFER_CHANGE_INTERNAL_SPEC_ABORT,
	REORDER_BUFFER_CHANGE_TRUNCATE,
} ReorderBufferChangeType;
```

十二个成员里跟「内容」沾边的只有行变更和 message。整个枚举里没有任何一项表示「DDL」；message 那一位（`REORDER_BUFFER_CHANGE_MESSAGE`，`reorderbuffer.h:55`）后面会反复用到，它是第三方方案唯一的现成通道。

**第三层：订阅端 apply worker 会把 message 丢掉。** 这是最容易被忽略、也最决定性的一层。`apply_dispatch()`（`src/backend/replication/logical/worker.c:3406`）按消息类型分派，遇到 `LOGICAL_REP_MSG_MESSAGE` 时：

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

直接 break，不执行任何东西。所以就算有人把 DDL 塞进 logical message 让它走完「解码 → 输出 → 协议」这三段，标准订阅端也只会静静丢掉它。

三条证据合起来落在同一张图上。一条 `ALTER TABLE` 在原生解码链路上每过一层就被改写一次形态，最终什么都没剩下：

```mermaid
flowchart LR
    A["ALTER TABLE t ADD COLUMN c int"] --> B["WAL<br/>只有 pg_class / pg_attribute 的 heap 变更<br/>没有 DDL 记录类型"]
    B --> C["decode.c<br/>heap 记录照常解<br/>不分用户表和系统表"]
    C --> D["ReorderBuffer<br/>记成行变更<br/>目标对象是 pg_attribute"]
    D --> E["pgoutput_change<br/>is_publishable_relation = false<br/>直接 return"]
    E --> F["复制流里什么都没有"]
```

**DDL 既没有 change 类型、也没有插件回调、也没有 apply 分支。** 三层证据说的是同一件事的三个侧面。

## 底层能力其实有三层

「不能解出 DDL」不等于「什么都没发生」。搞清底层已有的三层能力，就知道各种第三方方案是从哪一层下手的。

**第一层：WAL 里其实有 DDL 的痕迹。** 一条 `ALTER TABLE t ADD COLUMN c int` 在 WAL 里表现为：对 `pg_class`、`pg_attribute` 等系统表的 heap 变更多条记录，加上事务提交记录。

这意味着解码器其实「看到了」这次 DDL——它看到的是「系统表的行被改了」，而不是「一条 ALTER TABLE」。DDL 在 WAL 里没有独立的记录类型，只有它造成的后果。

**第二层：解码器确实会把系统表的变更解出来。** `DecodeInsert()`（`src/backend/replication/logical/decode.c:901`）这类函数对所有 heap 记录一视同仁。整个函数里只过滤两样东西——别的数据库和别的 origin：

```c
// src/backend/replication/logical/decode.c:901-927
DecodeInsert(LogicalDecodingContext *ctx, XLogRecordBuffer *buf)
{
	Size		datalen;
	char	   *tupledata;
	Size		tuplelen;
	XLogReaderState *r = buf->record;
	xl_heap_insert *xlrec;
	ReorderBufferChange *change;
	RelFileLocator target_locator;

	xlrec = (xl_heap_insert *) XLogRecGetData(r);

	/*
	 * Ignore insert records without new tuples (this does happen when
	 * raw_heap_insert marks the TOAST record as HEAP_INSERT_NO_LOGICAL).
	 */
	if (!(xlrec->flags & XLH_INSERT_CONTAINS_NEW_TUPLE))
		return;

	/* only interested in our database */
	XLogRecGetBlockTag(r, 0, &target_locator, NULL, NULL);
	if (target_locator.dbOid != ctx->slot->data.database)
		return;

	/* output plugin doesn't look for this origin, no need to queue */
	if (FilterByOrigin(ctx, XLogRecGetOrigin(r)))
		return;
```

没有「这是系统表就跳过」的判断。系统表的行变更照常进 ReorderBuffer，和用户表的行变更一起排队。

**第三层：pgoutput 在输出时把系统表过滤掉了。** `pgoutput_change()`（`src/backend/replication/pgoutput/pgoutput.c:1482`）第一件事就是：

```c
// src/backend/replication/pgoutput/pgoutput.c:1496-1497
	if (!is_publishable_relation(relation))
		return;
```

`is_publishable_relation()` 在 `src/backend/catalog/pg_publication.c:148`，真正的判定在它调用的 `is_publishable_class()` 里：

```c
// src/backend/catalog/pg_publication.c:137-141
	return (reltuple->relkind == RELKIND_RELATION ||
			reltuple->relkind == RELKIND_PARTITIONED_TABLE) &&
		!IsCatalogRelationOid(relid) &&
		reltuple->relpersistence == RELPERSISTENCE_PERMANENT &&
		relid >= FirstNormalObjectId;
```

四个条件：普通表或分区表、非 catalog 关系、持久化、`relid >= FirstNormalObjectId`（不是 initdb 建出来的对象）。系统表死在第二个和第四个条件上。

所以「DDL 不在复制流里」这件事有两层不同的原因，必须分开讲：

| 现象 | 真正的原因 | 层次 |
| --- | --- | --- |
| 系统表的行变更被丢弃 | pgoutput 按 `is_publishable_relation` 过滤 | 输出插件的**策略**选择 |
| DDL 的**语义**（这条语句干了什么）从未出现 | change 类型里没有 DDL，插件回调里没有 `ddl_cb` | 解码器的**接口**限制 |

第一层是可以改的（自己写插件不过滤就完了），第二层是改不动的（要改核心接口）。所有第三方方案本质上都是在绕开第二层。

绕法有三条：

1. **把 DDL 变成 catalog 变更的语义化重放**：订阅端收到「pg_attribute 变了」，反推出「加了列 c int」，自己拼出 DDL 执行。难点在从 catalog 差异反推原始 DDL 语义（默认值、约束、索引、函数体……），几乎不可能做全。
2. **把 DDL 编成 logical message 传过去**：解码侧主动把 DDL 文本塞进 message。难点在 apply 端——`LOGICAL_REP_MSG_MESSAGE` 被 break 掉了，得改订阅端或换插件。
3. **在源端就用 event trigger 把 DDL 捕获下来，走另一条通道**：不依赖 logical decoding 的 DML 能力，另建一条「DDL 队列」。

## logical message：唯一现成的任意文本通道

PG 18 里有一条现成的机制可以把任意文本塞进 WAL 并解码出来：`pg_logical_emit_message()`。

底层是 `LogLogicalMessage()`（`src/backend/replication/logical/message.c:43`）：

```c
// src/backend/replication/logical/message.c:42-81
XLogRecPtr
LogLogicalMessage(const char *prefix, const char *message, size_t size,
				  bool transactional, bool flush)
{
	xl_logical_message xlrec;
	XLogRecPtr	lsn;

	/*
	 * Force xid to be allocated if we're emitting a transactional message.
	 */
	if (transactional)
	{
		Assert(IsTransactionState());
		GetCurrentTransactionId();
	}

	xlrec.dbId = MyDatabaseId;
	xlrec.transactional = transactional;
	/* trailing zero is critical; see logicalmsg_desc */
	xlrec.prefix_size = strlen(prefix) + 1;
	xlrec.message_size = size;

	XLogBeginInsert();
	XLogRegisterData(&xlrec, SizeOfLogicalMessage);
	XLogRegisterData(prefix, xlrec.prefix_size);
	XLogRegisterData(message, size);

	/* allow origin filtering */
	XLogSetRecordFlags(XLOG_INCLUDE_ORIGIN);

	lsn = XLogInsert(RM_LOGICALMSG_ID, XLOG_LOGICAL_MESSAGE);

	/*
	 * Make sure that the message hits disk before leaving if emitting a
	 * non-transactional message when flush is requested.
	 */
	if (!transactional && flush)
		XLogFlush(lsn);
	return lsn;
}
```

三个关键点：

- **它有独立的 WAL 记录类型**。`RM_LOGICALMSG_ID` 在 rmgr 列表里排最后一位，定义在 `src/include/access/rmgrlist.h:49`。这跟前面说的「DDL 在 WAL 里没有独立记录类型」形成对照：message 有，DDL 没有。
- **`transactional` 参数决定它跟不跟事务绑定**。`true` 表示这条 message 属于当前事务，会随事务一起提交/回滚——这正是 DDL 需要的语义（DDL 失败要能回滚）。
- **它带 origin 标记**（`XLogSetRecordFlags(XLOG_INCLUDE_ORIGIN)`），能被 origin 过滤正确处理，避免双向复制时把对端发来的 DDL 再发回去。

解码侧接住这条记录的是 `logicalmsg_decode()`（`src/backend/replication/logical/decode.c:586`）。函数头两段就定了两条硬规则：记录类型不对直接报错，快照没建够直接不接：

```c
// src/backend/replication/logical/decode.c:585-603
void
logicalmsg_decode(LogicalDecodingContext *ctx, XLogRecordBuffer *buf)
{
	SnapBuild  *builder = ctx->snapshot_builder;
	XLogReaderState *r = buf->record;
	TransactionId xid = XLogRecGetXid(r);
	uint8		info = XLogRecGetInfo(r) & ~XLR_INFO_MASK;
	RepOriginId origin_id = XLogRecGetOrigin(r);
	Snapshot	snapshot = NULL;
	xl_logical_message *message;

	if (info != XLOG_LOGICAL_MESSAGE)
		elog(ERROR, "unexpected RM_LOGICALMSG_ID record type: %u", info);

	ReorderBufferProcessXid(ctx->reorder, XLogRecGetXid(r), buf->origptr);

	/* If we don't have snapshot, there is no point in decoding messages */
	if (SnapBuildCurrentState(builder) < SNAPBUILD_FULL_SNAPSHOT)
		return;
```

过了校验，message 被装进 ReorderBuffer 的队列（`src/backend/replication/logical/reorderbuffer.c:874`）。事务型 message 走普通 change 的入队路径，action 就是上一节枚举里的 `REORDER_BUFFER_CHANGE_MESSAGE`，原文与元数据被拷进 `change->data.msg`。

非事务型则立即带着快照回调插件，不等事务边界。

输出插件侧，`pgoutput_message()`（`src/backend/replication/pgoutput/pgoutput.c:1722`）是 message 的出口。它开头有一道默认关着的门：

```c
// src/backend/replication/pgoutput/pgoutput.c:1721-1730
static void
pgoutput_message(LogicalDecodingContext *ctx, ReorderBufferTXN *txn,
				 XLogRecPtr message_lsn, bool transactional, const char *prefix, Size sz,
				 const char *message)
{
	PGOutputData *data = (PGOutputData *) ctx->output_plugin_private;
	TransactionId xid = InvalidTransactionId;

	if (!data->messages)
		return;
```

`messages` 是 pgoutput 的选项，默认 false，在 `parse_output_parameters()`（`src/backend/replication/pgoutput/pgoutput.c:290`）里初始化。用 `pgoutput` 插件做 DDL 通道时，必须在订阅参数里显式传 `messages`，否则插件根本不会把 message 发出去。

门开了之后，message 被写成协议字节流：

```c
// src/backend/replication/logical/proto.c:636-657
/*
 * Write MESSAGE to stream
 */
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

	/* transaction ID (if not valid, we're not streaming) */
	if (TransactionIdIsValid(xid))
		pq_sendint32(out, xid);

	pq_sendint8(out, flags);
	pq_sendint64(out, lsn);
```

协议里 message 的类型字节是 `'M'`，跟 begin/commit/insert/update/delete 并排排在一个枚举里（`src/include/replication/logicalproto.h:57`）：

```c
// src/include/replication/logicalproto.h:57-68
typedef enum LogicalRepMsgType
{
	LOGICAL_REP_MSG_BEGIN = 'B',
	LOGICAL_REP_MSG_COMMIT = 'C',
	LOGICAL_REP_MSG_ORIGIN = 'O',
	LOGICAL_REP_MSG_INSERT = 'I',
	LOGICAL_REP_MSG_UPDATE = 'U',
	LOGICAL_REP_MSG_DELETE = 'D',
	LOGICAL_REP_MSG_TRUNCATE = 'T',
	LOGICAL_REP_MSG_RELATION = 'R',
	LOGICAL_REP_MSG_TYPE = 'Y',
	LOGICAL_REP_MSG_MESSAGE = 'M',
```

到这里整条链路可以画成一张图。每一格都有函数名可以对照源码，只有最后一格是空的：

```mermaid
flowchart LR
    subgraph PUB["发布端"]
        A["pg_logical_emit_message<br/>LogLogicalMessage 写 WAL"] --> B["logicalmsg_decode<br/>decode.c:586"]
        B --> C["ReorderBufferQueueMessage<br/>action = REORDER_BUFFER_CHANGE_MESSAGE"]
        C --> D["pgoutput_message<br/>messages 选项开了才发"]
        D --> E["logicalrep_write_message<br/>协议字节 'M'"]
    end
    E --> F["apply_dispatch<br/>case 'M': break"]
    F -.-> G["订阅端什么都没执行<br/>断点在这一格"]
```

用文字把同一件事再走一遍：

```shell
LogLogicalMessage()  →  XLogInsert(RM_LOGICALMSG_ID, XLOG_LOGICAL_MESSAGE)
  →  logicalmsg_decode()            (src/backend/replication/logical/decode.c:586)
  →  ReorderBufferQueueMessage()    (src/backend/replication/logical/reorderbuffer.c:874)
  →  change->action = REORDER_BUFFER_CHANGE_MESSAGE
  →  pgoutput_message()             (src/backend/replication/pgoutput/pgoutput.c:1722)
  →  logicalrep_write_message()     (src/backend/replication/logical/proto.c:640)
  →  LOGICAL_REP_MSG_MESSAGE = 'M'  (src/include/replication/logicalproto.h:68)
  →  apply_dispatch() → break       (src/backend/replication/logical/worker.c:3457) ← 断在这里
```

链路上只有最后一环是断的。这是理解所有第三方方案的最短路径。

## 校验：把「没进流」亲手验一遍

最直接的验证方式——用 test_decoding 插件看解码器眼里的东西：

```sql
-- 发布端
SELECT plugin FROM pg_create_logical_replication_slot('ddl_probe', 'test_decoding');
```

然后在另一个会话执行 DDL：

```sql
CREATE TABLE probe_t (id int, note text);
ALTER TABLE probe_t ADD COLUMN extra int;
```

再回来查：

```sql
SELECT * FROM pg_logical_slot_peek_changes('ddl_probe', NULL, NULL);
```

你会看到 `pg_attribute` / `pg_class` 的行变更，但看不到任何 DDL 语句文本。这正是前面「第一层过滤 / 第二层接口限制」两种原因同时显形的样子。

对照实验：显式发一条 logical message，同样能在这个 slot 里看到：

```sql
SELECT pg_logical_emit_message(true, 'my_prefix', 'CREATE TABLE probe_t (...)');
SELECT * FROM pg_logical_slot_peek_changes('ddl_probe', NULL, NULL);
```

这一对比能让你亲手确认：通道是通的，缺的是 DDL 的语义化和 apply 端的支持。

再往下一层验证 apply 端确实丢弃 message：

```sql
-- 订阅端
SELECT * FROM pg_stat_subscription;
```

建一个订阅，用 `pgoutput` 插件并带上 `messages` 选项，然后跑一次 `pg_logical_emit_message`。发布端的 slot 能 peek 到，订阅端的 `pg_stat_subscription` 不会有任何变化。

## 函数索引

把链路上每个环节的函数与落点汇总成一张表，方便对照源码定位。

| 环节 | 函数 | 落点 |
| --- | --- | --- |
| 捕获 DDL（执行入口） | ProcessUtilitySlow | `src/backend/tcop/utility.c` |
| 捕获 DDL（事件触发） | EventTriggerDDLCommandEnd | `src/backend/commands/event_trigger.c:776` |
| 取 DDL 结构化信息 | pg_event_trigger_ddl_commands | 同上文件，SQL 接口 |
| 发 message（SQL 层） | pg_logical_emit_message_* | `src/backend/replication/logical/logicalfuncs.c` |
| 写 WAL | LogLogicalMessage | `src/backend/replication/logical/message.c:43` |
| WAL 记录分派 | LogicalDecodingProcessRecord | `src/backend/replication/logical/decode.c:88` |
| 解析 message 记录 | logicalmsg_decode | `src/backend/replication/logical/decode.c:586` |
| 入队 | ReorderBufferQueueMessage | `src/backend/replication/logical/reorderbuffer.c:874` |
| 行变更输出 | pgoutput_change | `src/backend/replication/pgoutput/pgoutput.c:1482` |
| 消息输出 | pgoutput_message | `src/backend/replication/pgoutput/pgoutput.c:1722` |
| 协议序列化 | logicalrep_write_message | `src/backend/replication/logical/proto.c:640` |
| 协议消息类型 | LOGICAL_REP_MSG_MESSAGE = 'M' | `src/include/replication/logicalproto.h:68` |
| apply 分派 | apply_dispatch | `src/backend/replication/logical/worker.c:3406` |

两个版本细节顺带钉一下。`LogLogicalMessage` 相比 PG 15 多了一个 `flush` 参数（非事务 message 要求立即落盘），`XLogRegisterData()` 的参数类型改成了 `const void *`。

DDL 的类型标记 `XLOG_LOGICAL_MESSAGE` 定义在 `src/include/replication/message.h:37`；rmgr 那一行可以核：

```c
// src/include/access/rmgrlist.h:49
PG_RMGR(RM_LOGICALMSG_ID, "LogicalMessage", logicalmsg_redo, logicalmsg_desc, logicalmsg_identify, NULL, NULL, NULL, logicalmsg_decode)
```

PG 18 的 `PG_RMGR` 宏是 9 个参数位，`logicalmsg_decode` 排最后一个。

## gaussdb：把逻辑日志交给中间件重放

华为 GaussDB 系给出的是另一种形态：解码出逻辑日志，但不在数据库内核里翻译，而是交给云上的中间件 DRS 完成 SQL 重放：

![alt text](./image.png)

源端 GaussDB 把 WAL 日志逻辑解码成逻辑日志；中间件 DRS 把逻辑日志解析成 SQL 语句并驱动目标端执行；目标数据库对 SQL 语句做语法执行落成数据。DDL 和 DML 在这条路里都走「翻译成 SQL 再执行」，数据库内核只负责把变更解出来。

这条路的关键取舍：重放语义全部压在中间件上，内核保持不动；代价是部署里多了一个必须高可用的外部执行单元。

## 社区与商业版怎么做的

下面三种方案里，pglogical 和 PolarDB 没有可核的源码树（不在本机，也不在公开的 PostgreSQL 源码树里），所以这里只做功能性描述；接口侧的锚点全部指向 PostgreSQL 自身，让「接口长什么样」是可核的。

### pglogical：把 DDL 编成 WAL message，订阅端再回放

pglogical 的做法是最直白的：把 DDL 捕获后编码成消息，随复制流发给订阅端，订阅端解码后执行。

- **捕获**：靠 event trigger（`EventTriggerDDLCommandEnd()`，`src/backend/commands/event_trigger.c:776`）拿到 DDL 的命令文本与对象信息。`pg_event_trigger_ddl_commands()` 提供结构化的命令信息（`classid` / `objid` / `command_type` / `schema_name` / `object_identity` / `command_tag`）。这个入口的守卫条件值得看一眼：

```c
// src/backend/commands/event_trigger.c:775-786
void
EventTriggerDDLCommandEnd(Node *parsetree)
{
	List	   *runlist;
	EventTriggerData trigdata;

	/*
	 * See EventTriggerDDLCommandStart for a discussion about why event
	 * triggers are disabled in single user mode or via GUC.
	 */
	if (!IsUnderPostmaster || !event_triggers)
		return;
```

单用户模式和 GUC 关掉 event trigger 时这里直接不触发；会话状态没建起来（开头没有相关触发器）时也不触发，第二道守卫在 `event_trigger.c:798`。

- **传输**：编成 logical message，走上面那条 `LogLogicalMessage()` → `logicalmsg_decode()` → `pgoutput_message()` 的链路，用的是 PG 原生的 message 通道，没有改核心代码。订阅端拿到消息后反序列化，再执行。

**取舍**：这条路优点是几乎不动 PG 核心，缺点是 DDL 的「回放语义」很难做对。具体难点有三个：

1. **DDL 不是幂等的**。`CREATE TABLE t` 在订阅端已经存在时会失败，重放一次就报错。必须有幂等处理——要么先检查存在性，要么用 `IF NOT EXISTS` 改写，要么捕获异常忽略特定错误码。
2. **DDL 的依赖顺序**。`CREATE INDEX` 依赖表，`ALTER TABLE ADD CONSTRAINT` 依赖列，顺序错了就失败。跨多个事务的 DDL 序列必须保序重放。
3. **DDL 与 DML 的相对顺序**。源端 `ALTER TABLE` 和随后的 `INSERT` 在同一个事务里，重放时必须先 ALTER 后 INSERT，否则 INSERT 报错。

第 3 点最容易出事：pglogical 系列的方案普遍要在订阅端引入一个 DDL replay 队列，把 DDL 和 DML 分开处理，DDL 队列串行执行、DML 走正常 apply。

### PolarDB：扩展 logical decoding 本身

PolarDB for PostgreSQL 的做法是扩展 PG 的 logical decoding，让 DDL 能进入复制流，并通过 `pubddl` 参数控制复制范围：

```sql
CREATE PUBLICATION pub1
FOR ALL TABLES
WITH (pubddl='all');
```

todo：在源码中无法搜索到 pubddl。

支持如下操作：

```shell
CREATE
ALTER
DROP
TRUNCATE
```

todo：是否还支持其他操作。

（原文这两处 todo 保留：PolarDB 的闭源扩展不在可核的源码树里，`pubddl` 的具体取值范围和操作覆盖范围无法在源码层确认。）

PolarDB 的实现流程：DDL 在 ProcessUtility 被捕获 → `LogLogicalMessage` 写 WAL → 解码出 message → pgoutput 输出 → 订阅端 apply worker 执行 SQL。源码模块分布（引自原文，非本机可核）：

```shell
src/backend/tcop/utility.c             ← 捕获DDL
src/backend/polar/polar_logical_ddl.c  ← DDL记录核心实现
src/backend/replication/logical/
    decode.c / reorderbuffer.c / worker.c
src/backend/replication/pgoutput/pgoutput.c ← 输出DDL
```

这里要做一个**订正**：上面这份模块表把 PolarDB 的实现描述成了「改 PG 原生 logical decoding」。但从模块和流程看，它走的其实是和 pglogical 同一条路子：`LogLogicalMessage` → `XLOG_LOGICAL_MESSAGE` → decode → pgoutput → subscriber。

PolarDB 这条路的两个关键点：一是它改了订阅端的 apply worker——最后一步是 `SPI_execute(DDL)`，而不是原生 apply worker 那个 break；二是加了 `pubddl` 这个 publication 级开关——原生 PG 没有这个开关。改 apply worker 意味着不再是纯 PG 逻辑复制协议，订阅端必须装 PolarDB 的扩展才能工作。

### openGauss：把 DDL 当作 catalog 变更来跟踪

openGauss 的内核树在本机（`/work/ai/cwork/openGauss-server`，内核是 C++，路径形如 `src/gausskernel/.../xxx.cpp`），所以这一节可以给真实行号。

树里没有一套独立的「DDL replay 框架」用于逻辑复制——搜遍 `src/gausskernel/` 也没有 `ReplayDialect`、`ddl_replay` 这类符号。

但它确实做了一件跟 DDL 相关、且可核的事：在 ReorderBuffer 里跟踪「这个事务改了 catalog」。

```c
// src/gausskernel/storage/replication/logical/reorderbuffer.cpp:2072-2080
void ReorderBufferXidSetCatalogChanges(ReorderBuffer *rb, TransactionId xid, XLogRecPtr lsn)
{
    ReorderBufferTXN *txn = NULL;

    /* When the thirdly parameter 'create' is true, the ret value must not be NULL. */
    txn = ReorderBufferTXNByXid(rb, xid, true, NULL, lsn, true);
    Assert(txn != NULL);
    txn->has_catalog_changes = true;
}
```

配套的查询函数是 `ReorderBufferXidHasCatalogChanges()`（`src/gausskernel/storage/replication/logical/reorderbuffer.cpp:1984`）。

**注意：这不是 openGauss 独有的机制，PG 18 也有。** PG 侧把标志塞进 `txn_flags` 位掩码（定义见下），查询函数是 `ReorderBufferXidHasCatalogChanges()`（`src/backend/replication/logical/reorderbuffer.c:3854`）：

```c
// src/include/replication/reorderbuffer.h:171-184
/* ReorderBufferTXN txn_flags */
#define RBTXN_HAS_CATALOG_CHANGES 	0x0001
#define RBTXN_IS_SUBXACT          	0x0002
#define RBTXN_IS_SERIALIZED       	0x0004
#define RBTXN_IS_SERIALIZED_CLEAR 	0x0008
#define RBTXN_IS_STREAMED         	0x0010
#define RBTXN_HAS_PARTIAL_CHANGE  	0x0020
#define RBTXN_IS_PREPARED 			0x0040
#define RBTXN_SKIPPED_PREPARE	  	0x0080
#define RBTXN_HAS_STREAMABLE_CHANGE	0x0100
#define RBTXN_SENT_PREPARE			0x0200
#define RBTXN_IS_COMMITTED			0x0400
#define RBTXN_IS_ABORTED			0x0800
#define RBTXN_DISTR_INVAL_OVERFLOWED	0x1000
```

查询宏 `rbtxn_has_catalog_changes()` 就是查这个位（`src/include/replication/reorderbuffer.h:189`）。

两边只是实现形式不同：PG 18 用 `txn_flags` 位掩码，openGauss 用独立的 `bool has_catalog_changes` 字段（openGauss 自己的 `src/include/replication/reorderbuffer.h`）。语义完全一样。

openGauss 侧谁会设置这个标志？两处，都在解码侧。`src/gausskernel/storage/replication/logical/decode.cpp:828` 在处理 `XLOG_HEAP_LOCK` 时——就地更新（in-place update）会改 tuple 可见性，说明事务动了 catalog。

`src/gausskernel/storage/replication/logical/decode.cpp:1063` 是另一处：事务提交且带了 invalidation 消息——invalidations 是 catalog 变更的信号。

PG 18 的对应位置在提交处理里：事务带了 invalidation，就把 invalidations 存进 ReorderBuffer 并调 `ReorderBufferXidSetCatalogChanges()` 把事务标成 catalog 变更（`src/backend/replication/logical/decode.c:294-303`），和 openGauss 的语义对齐。

**这个标志的用途是快照可见性，不是 DDL 复制。** 提交记录里带 invalidation 说明 catalog 变了，订阅端要按「当时的 catalog 中间状态」来解 tuple，不能用最终状态的 catalog。

这在 `src/gausskernel/storage/replication/logical/snapbuild.cpp:936` 用得很直接：

```c
// src/gausskernel/storage/replication/logical/snapbuild.cpp:935-945
        } else if (ReorderBufferXidHasCatalogChanges(builder->reorder, subxid)) {
            // Add sub-transaction to base snapshot if it DDL, we don't distinguish
            // to top-level transactions there.
            sub_needs_timetravel = true;
            ereport(DEBUG2, (errmodule(MOD_LOGICAL_DECODE),
                errmsg("found subtransaction %lu:%lu with catalog changes.", xid, subxid)));
            SnapBuildAddCommittedTxn(builder, subxid);
            if (NormalTransactionIdFollows(subxid, xmax)) {
                xmax = subxid;
            }
        }
```

源码注释直接写着 "if it DDL"——openGauss 确实知道「catalog 变更 ≈ DDL」这件事，并且为它做了 time-travel 快照支持。

具体是 `ReorderBufferBuildTupleCidHash()` 建 (relfilenode, ctid) → (cmin, cmax) 映射，见 `src/gausskernel/storage/replication/logical/reorderbuffer.cpp:1208`。

**但这是「支持 DML 与 DDL 混合事务的正确解码」，不是「把 DDL 复制过去」。** 这个区别必须说清楚，否则容易误以为 openGauss 原生支持 DDL 复制。

而且 openGauss 对「DDL 与 DML 同事务」的代价是明写在代码里的警告：

```c
// src/gausskernel/storage/replication/logical/logical.cpp:1846-1848
    ereport(WARNING, (errmodule(MOD_LOGICAL_DECODE),
        errmsg("Due to DDL in the same top transaction, partial modification may be lost for "
               "<XID, FIRST_LSN, FINAL_LSN, SKIP_START_LSN> = {%s }", xidLostStartLSN.data)));
```

「Due to DDL in the same top transaction, partial modification may be lost」——DDL 和 DML 在同一个顶层事务里时，部分行修改可能丢失。

这条警告来自 `LogicalDecodeReportLostChanges()`（`src/gausskernel/storage/replication/logical/logical.cpp:1757`）。它的存在说明 openGauss 在 DDL 场景下的解码会丢数据——这是 catalog 跟踪方案处理 DDL 的真实代价，不是 openGauss 特有的缺陷。

openGauss 的解码器分派表也一样：`LogicalDecodingProcessRecord()`（`src/gausskernel/storage/replication/logical/decode.cpp:214`）和 PG 一样只处理 XLOG / XACT / STANDBY / HEAP2 / HEAP / HEAP3 / UHEAP，没有 DDL 那一项。

这印证了「DDL 不在解码器的 change 类型里」是 PG 系内核的共同事实，不是 PostgreSQL 独有。

不过 openGauss 的并行解码路径里留了一个有意思的痕迹：并行 ReorderBuffer 的 change 结构体里预留了一个 `ddl_msg` 联合成员，含 `ddl_opt` / `ddl_type` / `ddl_name` 三个字段，见 `src/include/replication/parallel_reorderbuffer.h:142`。

但在本机这棵 openGauss-server 树里，全树搜不到任何一处写这个成员的代码——结构体留了位置，实现没有落在这个仓库里。所以这里不给它编行号，只如实记录「结构体有预留字段、实现不在此树」。

### 设计侧的回应：DDL-Replay 框架

第三方产品各补各的缺口，把它们的共同难题抽象出来，就是一个通用回放框架要回答的问题。本仓库另有一篇《[DDL 同步：Replay 框架设计](../逻辑解码DDL-Replay框架设计/index.md)》，讲适配多数据库模式（PG / TSQL / ORACLE / MYSQL / DB2）的通用框架。

先声明边界：`ReplayDialect` / `ReplayExecContext` / `ReplayDialectAdapter` 这套接口是那个项目的私有扩展，不在 PostgreSQL 上游，也不在 openGauss 开源树里，这里只画结构不给行号。它搭在 PG 18 的哪几块积木上，倒是都能对回本文的链路：

```mermaid
flowchart TB
    subgraph SRC["源端"]
        C1["后端进程捕获原始 DDL<br/>event trigger / ProcessUtility"] --> Q["系统表队列<br/>按事务顺序保存 DDL"]
    end
    Q --> M["逻辑复制协议<br/>DDL 编进 logical message"]
    M --> A["订阅端 apply worker<br/>识别到 DDL"]
    A --> R["ReplayExecContext<br/>按目标方言建执行上下文"]
    R --> G{"GetReplayAdapter<br/>按 dialect 分发"}
    G -->|"REPLAY_DIALECT_PG"| P["pg_adapter<br/>pg_parse_query 直接执行"]
    G -->|"REPLAY_DIALECT_TSQL"| T["tsql adapter<br/>simple：改 sql_dialect<br/>full：bbf 插件内建上下文"]
    P --> X["execute_ddl 重放原文"]
    T --> X
```

框架的三个接口件：`ReplayDialect` 枚举（PG/TSQL/ORACLE/MYSQL/DB2）、`ReplayExecContext`（方言、库名、search_path、用户）、`ReplayDialectAdapter`（init/execute/cleanup 三个回调）。

对比本文钉过的证据，这个框架的设计决策都能落位：顺序保证直接借 ReorderBuffer 的事务内排序（走 message 通道免费拿），事务边界交给 `transactional=true` 的 message 语义。

幂等与方言分发则全压在订阅端 adapter 上——那正是原生 apply worker break 掉之后空出来的位置。

再用一张表把这几条路的取舍钉齐，差异全在「谁在哪一层动手」：

| 维度 | 原生 PG | pglogical 类 | PolarDB 类 | openGauss（现状） |
| --- | --- | --- | --- | --- |
| DDL 语义来源 | 无 | 源端 event trigger 捕获原文 | 源端捕获 + 参数控制范围 | 无（只跟踪 catalog 变更） |
| 传输通道 | — | logical message | logical message + 扩展 | — |
| 订阅端执行 | — | 插件侧回放 | apply worker 执行 SQL | — |
| 是否改 PG 核心 | — | 否 | 是（扩展解码 + 改 apply） | 否 |
| 订阅端需扩展 | — | 是 | 是 | — |
| DDL 幂等性 | — | 需自行处理 | 由产品处理 | — |
| 代价 | 只能手工同步 schema | 非标准协议，两端都要装东西 | 非标准协议，版本耦合 | DDL 与 DML 同事务时会丢修改 |

**共同的问题**：所有方案都要自己解决 DDL 的幂等性、依赖顺序、以及 DDL 与 DML 的相对顺序这三个坑。没有任何一个方案能「零成本」地把 DDL 复制过去。

## 坑与校验清单

1. **先确认你的需求是不是真的需要 DDL 复制**。很多场景下，schema 由迁移工具（Flyway / Liquibase / Alembic）在两端各跑一遍就够了，比引入一套 DDL 复制机制便宜得多。DDL 复制的复杂度主要在幂等和顺序，不在传输。

2. **schema 手工同步时怎么校验两端一致**。PG 提供了现成的函数：

   ```sql
   -- 两端各跑一遍，比较结果
   SELECT * FROM pg_relation_is_publishable('t'::regclass);
   ```

   更实用的是直接比列定义：

   ```sql
   SELECT attname, atttypid::regtype, attnotnull
   FROM pg_attribute
   WHERE attrelid = 't'::regclass AND attnum > 0 AND NOT attisdropped
   ORDER BY attnum;
   ```

   两端输出必须逐行一致。注意顺序也重要——复制协议按位置传列值。

3. **DDL 与 DML 混在一个事务里，是最容易出事的地方**。openGauss 的代码里直接为这种情况打了丢数据警告（`src/gausskernel/storage/replication/logical/logical.cpp:1757`）。PG 这边虽然不报这个警告，但同样场景下会出现「解码时看到的 catalog 中间状态和订阅端不一致」的问题。

   **实践建议**：把 DDL 和 DML 分成不同的事务提交。DDL 单独一个事务，commit 后确认订阅端已同步，再做 DML。

4. **event trigger 的捕获范围要控制**。`EventTriggerDDLCommandEnd()`（`src/backend/commands/event_trigger.c:776`）会在每条 DDL 后触发。如果对全库挂 event trigger 捕获 DDL，注意它也会捕获扩展内部的 DDL、`CREATE EXTENSION` 触发的系统对象变更。要用 `tag` 过滤。

   ```sql
   CREATE EVENT TRIGGER capture_ddl ON ddl_command_end
     EXECUTE FUNCTION capture_ddl_fn();
   ```

   `pg_event_trigger_ddl_commands()` 提供的 `command_tag` 可以用来过滤，比如只关心 `CREATE TABLE` / `ALTER TABLE` / `DROP TABLE`。

5. **用 `pg_logical_emit_message` 做 DDL 通道时，`transactional` 一定要设 true**。设 false 的话 message 立即生效、不随事务提交，DDL 失败时消息已经发出去了，订阅端会执行一个没成功的 DDL。

6. **pgoutput 的 `messages` 选项默认是关的**。用 `pgoutput` 插件做 DDL 通道时，subscription 的 `origin` / `messages` 等插件参数要显式配好，否则 message 根本不会发出去（`src/backend/replication/pgoutput/pgoutput.c:290`）。

7. **DDL 重放要处理「已存在」错误**。订阅端重放 `CREATE TABLE` 时表已存在会报错并中断 apply worker。检查方式：看订阅端日志里的 apply error，以及 `pg_stat_subscription` 的 `latest_end_lsn` 是否停止推进。

8. **别指望 `pg_logical_slot_peek_changes()` 里出现 DDL**。它只会给你 catalog 的行变更。想看 DDL 原文，用 test_decoding 也不行——DDL 原文在原生 PG 里根本不在复制流里，只能从 `pg_event_trigger_ddl_commands()` 或服务端日志里拿。

## 小结

「PostgreSQL logical decoding 能不能解出 DDL」这个问题，答案取决于你问的是哪一层：

- **WAL 层**：DDL 的痕迹在（系统表的行变更），但没有独立的 DDL 记录类型。
- **解码层**：能解出系统表的行变更，但 change 类型集合里没有 DDL，插件回调里没有 `ddl_cb`。
- **输出层**：pgoutput 按 `is_publishable_relation` 把系统表过滤掉。
- **协议层**：logical message 通道完整可用（`LogLogicalMessage()` → `logicalmsg_decode()` → `pgoutput_message()` → `LOGICAL_REP_MSG_MESSAGE`），但默认关闭，且不承载 DDL 语义。
- **apply 层**：原生订阅端把 `LOGICAL_REP_MSG_MESSAGE` 直接 break 掉，这是链路断点所在。

对照本文钉过的源码，自检走三步：跑一遍「校验」一节的 peek 对照，确认通道与断点的位置；按「函数索引」表逐格核对要动的版本，行号以实际树为准；再对照上面这张取舍表选型。

所有第三方方案（pglogical、PolarDB）都在绕开「解码层的接口限制 + apply 层的断点」这一对问题，代价都是订阅端必须装对应扩展、协议不再是标准 PG 逻辑复制。

openGauss 的做法不同：它不复制 DDL，而是在解码侧跟踪 catalog 变更并支持 time-travel 快照，保证 DDL 与 DML 混合事务的解码正确性；代价是同事务内 DDL 会导致部分行修改丢失（源码里有明确警告）。

核心机制一句话：**DDL 的传输不难，难的是 DDL 的语义化与幂等重放。** 想清楚这一点，就知道该自研、该用第三方、还是干脆用迁移工具两端各跑一遍。

顺着 L14.3 的组内位次，本篇钉完了「原生为什么够不着」；下一篇把镜头转到设计侧——接口层 → catalog → WAL → decoding → apply worker → 执行 DDL 的完整链路怎么搭，看[《DDL 同步：一条最小侵入的实现链路》](../pg15逻辑复制支持DDL.md)。
