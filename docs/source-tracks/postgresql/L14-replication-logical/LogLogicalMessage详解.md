---
description: "本文面向需要理解 PostgreSQL 逻辑复制/逻辑解码链路的开发人员，解释 LogLogicalMessage 的定位、内部实现、设计初衷和工程使用方式。"
---

# 逻辑解码：LogLogicalMessage 的定位与实现

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。LogLogicalMessage 的定位、pg_logical_emit_message 的 SQL 接口、WAL 记录格式、解码路径与 pgoutput/订阅端的接线，依据 2016 年社区提案与官方文档写成 | 2026-04-14 |
| growdu | 2026-12-24 复查升级至深稿基准：按 REL_18_7 重走 pg_logical_emit_message 到订阅端的全链路，新增 message.c/decode.c/reorderbuffer.c/logical.c/pgoutput.c/proto.c/worker.c 十七个带锚源码块与发送路径、分叉判定、订阅端分发、两种语义四张图，补快照门槛与 fast_forward 分叉、流式回放路径、编写人表与导读，收尾补事务性对照速查表并接到组内下一篇 | 2026-12-24 |

> 目标：读完这篇，你能对着 REL_18_7 的源码说清一条 pg_logical_emit_message 发出的消息怎么进 WAL、解码时在哪个函数分岔、事务型与非事务型的分水岭落在哪几行、以及内建订阅端收到它之后为什么什么都不做。

## 先立住一个问题：表变更之外的事件怎么送出去

逻辑复制订阅端能跟着 WAL 拿到行级变更，但拿不到表之外的任何信息。业务想把「订单 1001 被风控拒绝」这类应用级事件跟那条变更一起、按同一个顺序送出去，或者想在 DDL 执行时给下游一个通知。自己开一条 socket 发事件，顺序马上就跟 WAL 里的变更对不上。

PostgreSQL 给的答案是 `LogLogicalMessage()`：把一段任意 payload 写进 WAL，物理恢复当它不存在，逻辑解码时专门识别并回调给输出插件。SQL 入口是 `pg_logical_emit_message()`，2016 年的提案里它叫 generic WAL logical messages（见文末参考 5）。

本文按一条消息的旅程展开：先看它怎么进 WAL，再看解码时怎么分岔，然后是 pgoutput 的发送开关与协议格式，最后是订阅端为什么收到之后不动。前一篇[《逻辑解码：从 WAL 到行级变更》](逻辑解码/index.md)已经把解码器的启动与分派骨架讲完，你只需要带着那个骨架来；message 这条线不需要预先了解。

## 设计初衷：只给逻辑解码看的 WAL 记录

### 提案定下的三句话

message.c 的文件头注释今天仍然写着提案最初的全部设计：

```c
/* src/backend/replication/logical/message.c:12-27 */
 *
 * Generic logical messages allow XLOG logging of arbitrary binary blobs that
 * get passed to the logical decoding plugin. In normal XLOG processing they
 * are same as NOOP.
 *
 * These messages can be either transactional or non-transactional.
 * Transactional messages are part of current transaction and will be sent to
 * decoding plugin using in a same way as DML operations.
 * Non-transactional messages are sent to the plugin at the time when the
 * logical decoding reads them from XLOG. This also means that transactional
 * messages won't be delivered if the transaction was rolled back but the
 * non-transactional one will always be delivered.
 *
 * Every message carries prefix to avoid conflicts between different decoding
 * plugins. The plugin authors must take extra care to use unique prefix,
 * good options seems to be for example to use the name of the extension.
```

三个设计点都在这段注释里：消息分事务型与非事务型；事务型跟 DML 走同一套事务语义，回滚就一起消失；prefix 用来避免不同插件互相踩。非事务型则在解码读到时立即输出，永远会被交付。

### 为什么不做成自定义 redo

社区讨论过更激进的方案：让扩展自定义 WAL 回放函数。提案讨论里被明确否掉——扩展的 bug 会破坏 recovery、archive 和物理复制，这个代价不可接受（见文末参考 6）。于是边界划成了两层：物理层只保证 WAL 兼容与恢复安全，语义消费全部留给逻辑解码侧，`logicalmsg_redo` 就是这条边界的代码形态。

## 发送端：从一条 SQL 到一条 WAL 记录

### SQL 入口与函数分派

`pg_logical_emit_message` 在目录里注册成两个重载，第四个参数 `flush` 默认 false：

```sql
# src/backend/catalog/system_functions.sql:449-467
CREATE OR REPLACE FUNCTION pg_logical_emit_message(
    transactional boolean,
    prefix text,
    message text,
    flush boolean DEFAULT false)
RETURNS pg_lsn
LANGUAGE INTERNAL
STRICT VOLATILE
AS 'pg_logical_emit_message_text';

CREATE OR REPLACE FUNCTION pg_logical_emit_message(
    transactional boolean,
    prefix text,
    message bytea,
    flush boolean DEFAULT false)
RETURNS pg_lsn
LANGUAGE INTERNAL
STRICT VOLATILE
AS 'pg_logical_emit_message_bytea';
```

`LANGUAGE INTERNAL` 说明它们直接映射内核 C 函数，落点在 logicalfuncs.c：bytea 版直接调 `LogLogicalMessage`（`pg_logical_emit_message_bytea`），text 版转手调用 bytea 版（`logicalfuncs.c:pg_logical_emit_message_text`），两个签名共用同一条写入路径。

### LogLogicalMessage 走读

整个函数四十行，做一件事：把消息变成一条标准 WAL 记录。

```c
/* src/backend/replication/logical/message.c:42-81 */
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

第一段是事务型消息的入场条件（`message.c:LogLogicalMessage`）：断言当前处于事务状态，然后调用 `GetCurrentTransactionId()`。这行不看返回值，目的只有一个——把 XID 分配出来，让消息挂到当前事务名下，这是解码端能按事务重组它的前提。

第二段组装头部（`message.c:LogLogicalMessage`）。`prefix_size = strlen(prefix) + 1` 旁边写着「trailing zero is critical」：前缀按 C 字符串存，解码端用 `message + prefix_size` 切出 payload，尾部零字节就是切分依据（`decode.c:logicalmsg_decode`）。

第三段是标准 XLog 插入三连（`message.c:LogLogicalMessage`）：`XLogRegisterData` 注册三次，头部、prefix、payload 按序拼进同一条记录；`XLogSetRecordFlags(XLOG_INCLUDE_ORIGIN)` 让记录带上 replication origin，解码时可以按 origin 过滤。

最后一段是 flush 的全部语义（`message.c:LogLogicalMessage`）：只有非事务型且调用方显式要求时才 `XLogFlush(lsn)`。事务型没有这个选项，它的落盘时机跟着事务提交走。

### WAL 记录里装了什么

```c
/* src/include/replication/message.h:17-28 */
/*
 * Generic logical decoding message wal record.
 */
typedef struct xl_logical_message
{
	Oid			dbId;			/* database Oid emitted from */
	bool		transactional;	/* is message transactional? */
	Size		prefix_size;	/* length of prefix */
	Size		message_size;	/* size of the message */
	/* payload, including null-terminated prefix of length prefix_size */
	char		message[FLEXIBLE_ARRAY_MEMBER];
} xl_logical_message;
```

WAL 里没有 SQL 文本也没有 tuple：四个字段的头部加一段柔性数组，prefix 连同零字节放在 `message[]` 开头，payload 紧跟其后。

`pg_waldump` 能直接看到这条记录，logicalmsg_desc 把 transactional 标记、prefix 与 payload 的 hex 逐字节打出来（`src/backend/access/rmgrdesc/logicalmsgdesc.c:logicalmsg_desc`）。

### 物理恢复为什么是 no-op

```c
/* src/backend/replication/logical/message.c:84-95 */
 * Redo is basically just noop for logical decoding messages.
 */
void
logicalmsg_redo(XLogReaderState *record)
{
	uint8		info = XLogRecGetInfo(record) & ~XLR_INFO_MASK;

	if (info != XLOG_LOGICAL_MESSAGE)
		elog(PANIC, "logicalmsg_redo: unknown op code %u", info);

	/* This is only interesting for logical decoding, see decode.c. */
}
```

redo 全文只做一件事：校验 op code，然后一行注释。崩溃恢复重放这条记录时不改页、不执行任何语义。提案敢把它放进 WAL 主链路，靠的就是这一点：对物理层它是空操作（见文末参考 5）。

### 发送路径全景

```mermaid
flowchart TB
  SQL["SQL: pg_logical_emit_message<br/>logicalfuncs.c:368"] --> L["LogLogicalMessage<br/>message.c:42"]
  L --> T{"transactional?"}
  T -->|"true"| X["GetCurrentTransactionId()<br/>补领 XID"]
  T -->|"false"| W["XLogInsert(RM_LOGICALMSG_ID)<br/>消息进 WAL"]
  X --> W
  W --> F{"!transactional && flush?"}
  F -->|"true"| FL["XLogFlush(lsn)<br/>等这段 WAL 落盘"]
  F -->|"false"| R["返回 LSN<br/>落盘时机跟着事务提交"]
  FL --> R
```

## 解码端：logicalmsg_decode 的分叉判定

### 从 rmgr 表到解码函数

LOGICALMSG_ID 这个资源管理器的解码职责注册在一行宏里：

```c
/* src/include/access/rmgrlist.h:49-49 */
PG_RMGR(RM_LOGICALMSG_ID, "LogicalMessage", logicalmsg_redo, logicalmsg_desc, logicalmsg_identify, NULL, NULL, NULL, logicalmsg_decode)
```

`LogicalDecodingProcessRecord` 按记录的 rmid 取 `RmgrData`，`rm_decode` 非空就直接调（`decode.c:LogicalDecodingProcessRecord`）。message 记录进了解码循环，第一站就是 `logicalmsg_decode`。

### 五道检查走读

```c
/* src/backend/replication/logical/decode.c:586-656 */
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

	message = (xl_logical_message *) XLogRecGetData(r);

	if (message->dbId != ctx->slot->data.database ||
		FilterByOrigin(ctx, origin_id))
		return;

	if (message->transactional &&
		!SnapBuildProcessChange(builder, xid, buf->origptr))
		return;
	else if (!message->transactional &&
			 (SnapBuildCurrentState(builder) != SNAPBUILD_CONSISTENT ||
			  SnapBuildXactNeedsSkip(builder, buf->origptr)))
		return;

	/*
	 * We also skip decoding in fast_forward mode. This check must be last
	 * because we don't want to set the processing_required flag unless we
	 * have a decodable message.
	 */
	if (ctx->fast_forward)
	{
		/*
		 * We need to set processing_required flag to notify the message's
		 * existence to the caller. Usually, the flag is set when either the
		 * COMMIT or ABORT records are decoded, but this must be turned on
		 * here because the non-transactional logical message is decoded
		 * without waiting for these records.
		 */
		if (!message->transactional)
			ctx->processing_required = true;

		return;
	}

	/*
	 * If this is a non-transactional change, get the snapshot we're expected
	 * to use. We only get here when the snapshot is consistent, and the
	 * change is not meant to be skipped.
	 *
	 * For transactional changes we don't need a snapshot, we'll use the
	 * regular snapshot maintained by ReorderBuffer. We just leave it NULL.
	 */
	if (!message->transactional)
		snapshot = SnapBuildGetOrBuildSnapshot(builder);

	ReorderBufferQueueMessage(ctx->reorder, xid, snapshot, buf->endptr,
							  message->transactional,
							  message->message, /* first part of message is
												 * prefix */
							  message->message_size,
							  message->message + message->prefix_size);
}
```

这段代码有五道检查，按顺序过：

1. op code 校验（`decode.c:logicalmsg_decode`）：不是 `XLOG_LOGICAL_MESSAGE` 直接 ERROR。
2. 快照门槛：`SnapBuildCurrentState` 没到 `SNAPBUILD_FULL_SNAPSHOT` 就返回，消息再急也得等解码上下文就绪。
3. 数据库与 origin 过滤：`dbId` 不匹配当前槽的数据库直接丢；插件注册了 `filter_by_origin_cb` 也在这里生效。
4. 事务性分支：事务型走 `SnapBuildProcessChange`，返回 false 说明事务不在输出范围，消息跟着丢；非事务型要求快照已到 `SNAPBUILD_CONSISTENT` 且 LSN 不在 skip 区间。
5. fast_forward：只推进槽位不解码的模式下提前返回，但非事务型消息要置 `processing_required`，让调用方知道槽上有东西可读。

走到末尾（`decode.c:logicalmsg_decode`）：非事务型补一份独立快照 `SnapBuildGetOrBuildSnapshot`，事务型保持 NULL——后者用 reorder buffer 维护的事务快照。两条路最后都汇进 `ReorderBufferQueueMessage`。

### 分叉判定图

```mermaid
flowchart TB
  IN["logicalmsg_decode<br/>decode.c:586"] --> P1["ReorderBufferProcessXid<br/>decode.c:599"]
  P1 --> G1{"快照到 FULL_SNAPSHOT?<br/>decode.c:602"}
  G1 -->|"否"| S1["返回<br/>这条消息不被解码"]
  G1 -->|"是"| G2{"dbId 匹配且 origin 通过?<br/>decode.c:607"}
  G2 -->|"否"| S2["过滤掉"]
  G2 -->|"是"| G3{"transactional?"}
  G3 -->|"true"| T1["SnapBuildProcessChange<br/>decode.c:611"]
  G3 -->|"false"| T2{"快照一致且不在 skip 区间?<br/>decode.c:614"}
  T1 --> FF{"fast_forward?"}
  T2 -->|"否"| S3["跳过"]
  T2 -->|"是"| FF
  FF -->|"true"| FF2["置 processing_required 后返回"]
  FF -->|"false"| Q["非事务型取快照<br/>ReorderBufferQueueMessage"]
```

### 入队还是立即回调

`ReorderBufferQueueMessage` 是两种语义真正分开的地方。前半段处理事务型：

```c
/* src/backend/replication/logical/reorderbuffer.c:869-905 */
/*
 * A transactional message is queued to be processed upon commit and a
 * non-transactional message gets processed immediately.
 */
void
ReorderBufferQueueMessage(ReorderBuffer *rb, TransactionId xid,
						  Snapshot snap, XLogRecPtr lsn,
						  bool transactional, const char *prefix,
						  Size message_size, const char *message)
{
	if (transactional)
	{
		MemoryContext oldcontext;
		ReorderBufferChange *change;

		Assert(xid != InvalidTransactionId);

		/*
		 * We don't expect snapshots for transactional changes - we'll use the
		 * snapshot derived later during apply (unless the change gets
		 * skipped).
		 */
		Assert(!snap);

		oldcontext = MemoryContextSwitchTo(rb->context);

		change = ReorderBufferAllocChange(rb);
		change->action = REORDER_BUFFER_CHANGE_MESSAGE;
		change->data.msg.prefix = pstrdup(prefix);
		change->data.msg.message_size = message_size;
		change->data.msg.message = palloc(message_size);
		memcpy(change->data.msg.message, message, message_size);

		ReorderBufferQueueChange(rb, xid, lsn, change, false);

		MemoryContextSwitchTo(oldcontext);
	}
```

消息被包成 `REORDER_BUFFER_CHANGE_MESSAGE` 类型的 change，内容拷进 reorder buffer 的内存上下文，再按普通 change 排进事务（`reorderbuffer.c:ReorderBufferQueueMessage`）。它从此跟 INSERT/UPDATE 一样等待提交。

后半段是非事务型，行为完全不同：

```c
/* src/backend/replication/logical/reorderbuffer.c:906-931 */
	else
	{
		ReorderBufferTXN *txn = NULL;
		volatile Snapshot snapshot_now = snap;

		/* Non-transactional changes require a valid snapshot. */
		Assert(snapshot_now);

		if (xid != InvalidTransactionId)
			txn = ReorderBufferTXNByXid(rb, xid, true, NULL, lsn, true);

		/* setup snapshot to allow catalog access */
		SetupHistoricSnapshot(snapshot_now, NULL);
		PG_TRY();
		{
			rb->message(rb, txn, lsn, false, prefix, message_size, message);

			TeardownHistoricSnapshot(false);
		}
		PG_CATCH();
		{
			TeardownHistoricSnapshot(true);
			PG_RE_THROW();
		}
		PG_END_TRY();
	}
```

没有排队这一步。`SetupHistoricSnapshot` 拉起快照后直接调 `rb->message`——解码读到这条记录的瞬间，回调就发生了。xid 有效才去查 txn（`reorderbuffer.c:ReorderBufferQueueMessage`），所以下游拿到的 `txn` 参数可能是 NULL。

### 提交时怎么回放

事务型消息攒在事务里，COMMIT 记录触发 `ReorderBufferProcessTXN` 回放全部 change，MESSAGE 类型分派给 `ReorderBufferApplyMessage`：

```c
/* src/backend/replication/logical/reorderbuffer.c:2526-2528 */
				case REORDER_BUFFER_CHANGE_MESSAGE:
					ReorderBufferApplyMessage(rb, txn, change, streaming);
					break;
```

```c
/* src/backend/replication/logical/reorderbuffer.c:2097-2114 */
/*
 * Helper function for ReorderBufferProcessTXN for applying the message.
 */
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

按是否处于流式回放，走 `rb->stream_message` 或 `rb->message`（`reorderbuffer.c:ReorderBufferApplyMessage`）。还有一处容易漏：能被流式输出的资格在这里登记（`ReorderBufferQueueChange`），MESSAGE 与 INSERT/UPDATE/DELETE 并列——流式路径从一开始就把消息当成普通变更。

### wrapper 层：错误上下文与输出状态

ReorderBuffer 不直接调插件。logical.c 把插件回调包了一层 wrapper 再注册到 reorder buffer 上，流式侧对应 `stream_message_cb_wrapper`（`logical.c:stream_message_cb_wrapper`）：

```c
/* src/backend/replication/logical/logical.c:1326-1361（节选） */
	LogicalDecodingContext *ctx = cache->private_data;
	/* …… 中间省略 …… */
	Assert(!ctx->fast_forward);
	/* …… 中间省略 …… */
	if (ctx->callbacks.message_cb == NULL)
		return;
	/* …… 中间省略 …… */
	/* set output state */
	ctx->accept_writes = true;
	ctx->write_xid = txn != NULL ? txn->xid : InvalidTransactionId;
	ctx->write_location = message_lsn;
	ctx->end_xact = false;
	/* …… 中间省略 …… */
	/* do the actual work: call callback */
	ctx->callbacks.message_cb(ctx, txn, message_lsn, transactional, prefix,
							  message_size, message);
```

wrapper 做三件事：插件没注册 `message_cb` 就直接返回；设置 `accept_writes`、`write_xid`、`write_location` 这组输出状态；最后才调真正的插件回调。错误发生时，报错信息里会带上 wrapper 挂的「message」回调名与出错 LSN。

## 输出插件：pgoutput 的 messages 开关

### 回调注册

```c
/* src/backend/replication/pgoutput/pgoutput.c:267-283（节选） */
	cb->message_cb = pgoutput_message;
	/* …… 中间省略 …… */
	cb->stream_message_cb = pgoutput_message;
```

pgoutput 把 `message_cb` 与 `stream_message_cb` 都指向 `pgoutput_message`，普通回放与大事务流式共用同一个实现。

### pgoutput_message 走读

```c
/* src/backend/replication/pgoutput/pgoutput.c:1721-1760 */
static void
pgoutput_message(LogicalDecodingContext *ctx, ReorderBufferTXN *txn,
				 XLogRecPtr message_lsn, bool transactional, const char *prefix, Size sz,
				 const char *message)
{
	PGOutputData *data = (PGOutputData *) ctx->output_plugin_private;
	TransactionId xid = InvalidTransactionId;

	if (!data->messages)
		return;

	/*
	 * Remember the xid for the message in streaming mode. See
	 * pgoutput_change.
	 */
	if (data->in_streaming)
		xid = txn->xid;

	/*
	 * Output BEGIN if we haven't yet. Avoid for non-transactional messages.
	 */
	if (transactional)
	{
		PGOutputTxnData *txndata = (PGOutputTxnData *) txn->output_plugin_private;

		/* Send BEGIN if we haven't yet */
		if (txndata && !txndata->sent_begin_txn)
			pgoutput_send_begin(ctx, txn);
	}

	OutputPluginPrepareWrite(ctx, true);
	logicalrep_write_message(ctx->out,
							 xid,
							 message_lsn,
							 transactional,
							 prefix,
							 sz,
							 message);
	OutputPluginWrite(ctx, true);
}
```

第一个条件（`pgoutput.c:pgoutput_message`）：`data->messages` 没开直接 return。这个开关默认 false，订阅端在 START_REPLICATION 的选项里显式给 `messages true` 才打开（`pgoutput.c:parse_output_parameters`）。**有能力发送，不等于默认发送。**

剩下的逻辑处理事务边界：流式模式下记下 xid；事务型消息若 BEGIN 还没发过，先补一条 BEGIN（`pgoutput.c:pgoutput_message`）；然后 PrepareWrite、`logicalrep_write_message`、Write 三连，把消息写进输出流。

### 线路协议里的 M 消息

```c
/* src/backend/replication/logical/proto.c:636-661 */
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
	pq_sendstring(out, prefix);
	pq_sendint32(out, sz);
	pq_sendbytes(out, message, sz);
}
```

```c
/* src/include/replication/logicalproto.h:57-68 */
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

线上格式与协议文档一一对应：`M` 开头（`logicalproto.h:LOGICAL_REP_MSG_MESSAGE`），流式时才带 xid；flags 用 `MESSAGE_TRANSACTIONAL`（`1<<0`）标记事务性，随后是 LSN、prefix、长度与 payload。逻辑消息是协议里的正式消息类型，不是私有扩展字段。

### 订阅端怎么收到

```mermaid
sequenceDiagram
  participant D as decode.c
  participant RB as ReorderBuffer
  participant W as message_cb_wrapper
  participant P as pgoutput_message
  participant A as 订阅端 apply_dispatch
  D->>RB: ReorderBufferQueueMessage
  RB->>RB: 事务型: 包成 change 等提交再回放
  RB->>RB: 非事务型: 读到立即回调并拉起快照
  RB->>W: rb->message(...)
  W->>P: 设好输出状态后调 message_cb
  P->>A: messages=true 时发 M 消息
  Note over A: case LOGICAL_REP_MSG_MESSAGE: break
```

## 订阅端：收到，然后什么都不做

```c
/* src/backend/replication/logical/worker.c:3457-3464 */
		case LOGICAL_REP_MSG_MESSAGE:

			/*
			 * Logical replication does not use generic logical messages yet.
			 * Although, it could be used by other applications that use this
			 * output plugin.
			 */
			break;
```

注释原文说得很清楚：内建逻辑复制还没有使用 generic logical messages，用这个输出插件的其他应用可以用（`worker.c`）。所以现状是四段通了、最后一段空着：写 WAL、解码、pgoutput 编码、协议传输都已实现，把 `M` 转成任何语义动作这一步不存在。

想做 DDL 复制或应用级事件落库，订阅端的 apply 逻辑要自己扩展：payload 格式、过滤与路由、执行器、幂等策略，都在 `apply_dispatch` 之外自己写。

## 事务型与非事务型：一个布尔参数的两条路

发送端只有一个布尔参数，解码端却被三层代码放大成两条完全不同的路径。

```mermaid
flowchart LR
  E["pg_logical_emit_message"] --> Q{"transactional?"}
  Q -->|"true"| TQ["进 reorder buffer 等提交"]
  TQ --> TC{"事务结果"}
  TC -->|"COMMIT"| TD["随 DML 按提交序输出"]
  TC -->|"ROLLBACK"| TX["随事务一起丢弃"]
  Q -->|"false"| NQ["不排队<br/>解码读到立即回调"]
  NQ --> NO["回滚拦不住<br/>flush=true 可等落盘"]
```

事务型随事务提交一起输出，随回滚一起消失（`message.c`）；非事务型不进 reorder buffer，解码读到就回调，回滚拦不住。选哪个，取决于你要的是「跟数据变更绑在一起」，还是「到了就发」。

## 使用边界与常见误区

### prefix 要唯一

prefix 是插件的寻址字段，文件头注释建议直接用扩展名（`message.c`）。多个模块往同一条解码流里发消息时靠 prefix 区分归属，撞了 prefix 的两个插件会互相收到对方的消息。

### WAL 成本

消息进 WAL 主链路，就占用 WAL 空间、slot 保留空间与复制带宽，社区讨论里有人直接说它会让 WAL 文件变大（见文末参考 8）。它适合承载关键控制消息与元信息，不适合替代大批量数据复制。

### 误区对照

| 常见说法 | 实际情况 |
| --- | --- |
| 它把一条 SQL 写进了 WAL | 写的是 xl_logical_message 结构，payload 是任意字节（`message.h:xl_logical_message`） |
| 发了消息订阅端就会执行 | 订阅端对 M 消息直接 break（`worker.c`） |
| 它会影响崩溃恢复 | redo 是 no-op，只校验 op code（`message.c:logicalmsg_redo`） |
| 非事务型消息也挂在事务上 | 非事务型可以没有 XID，回调时 txn 可为 NULL（`reorderbuffer.c:ReorderBufferQueueMessage`） |
| flush 对所有消息都生效 | 只对非事务型有效，事务型跟着事务提交落盘（`message.c:LogLogicalMessage`） |

## 总结

`LogLogicalMessage` 的全部工作是把一段任意 payload 变成一条标准 WAL 记录：物理恢复看不见它，逻辑解码专门识别它，pgoutput 在开关打开时把它转成协议里的 `M` 消息。发送端四行核心代码，接收端一条完整链路。一张表收拢两种语义的差别，发送前对照着选参数：

| 维度 | transactional=true | transactional=false |
| --- | --- | --- |
| XID | 发送时强制分配（`message.c:LogLogicalMessage`） | 可以没有，回调时 txn 可为 NULL |
| 是否进 reorder buffer | 进，作为 REORDER_BUFFER_CHANGE_MESSAGE 攒着 | 不进 |
| 输出时机 | 与同事务 DML 一起，按提交序在 COMMIT 时输出 | 解码读到该记录立即输出 |
| 使用的快照 | reorder buffer 维护的事务快照 | 解码时取一致快照（`decode.c:logicalmsg_decode`） |
| 事务回滚 | 消息随事务一起丢弃 | 照常输出 |
| flush 参数 | 无效果，落盘跟着事务提交 | flush=true 时立即 XLogFlush（`LogLogicalMessage`） |
| 典型用途 | DDL 事件、业务事件、outbox | 心跳、slot 推进、无事务即时报送 |

顺着 L14.1「解码与输出插件」这一组往下读，下一篇看[《pgoutput：变更可见性调用栈》](pgoutput_change到HeapTupleSatisfiesVisibility调用栈分析/index.md)：本文把消息送进协议流，下一篇顺着 pgoutput 处理 DML 的调用栈走到 HeapTupleSatisfiesVisibility，看变更发出前还要过哪道可见性判断。

# reference

1. pg_logical_emit_message 官方说明：https://www.postgresql.org/docs/current/functions-admin.html
2. Logical Decoding Output Plugins（message_cb / stream_message_cb）：https://www.postgresql.org/docs/current/logicaldecoding-output-plugin.html
3. Logical Streaming Replication Protocol（messages 选项）：https://www.postgresql.org/docs/current/protocol-logical-replication.html
4. Logical Replication Message Formats（M 消息格式）：https://www.postgresql.org/docs/current/protocol-logicalrep-message-formats.html
5. 最初设计提案 Generic WAL logical messages（2016，Petru-Florin Ionescu）：https://www.postgresql.org/message-id/5685F999.6010202%402ndquadrant.com
6. 为什么不开放自定义 WAL replay（提案讨论）：https://www.postgresql.org/message-id/CANP8%2BjLftMGHSMTTKsJBcXvR%3DZv7kNGaE0HVHcbJ-XzFaQs0Vw%40mail.gmail.com
7. pgoutput message 支持讨论：https://www.postgresql.org/message-id/CAOXUAcKDddXVVMqW%2BfQUCYoskS_LX14fdf7RvySw3f7bTTV6NQ%40mail.gmail.com
8. WAL 成本讨论：https://www.postgresql.org/message-id/CAGSzHa0BLiGQ_xb5en%2BSNJk4cV9DqUUY7VvK-Uef0QhC%3DZKcqQ%40mail.gmail.com
