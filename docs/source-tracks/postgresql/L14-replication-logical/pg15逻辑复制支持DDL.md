---
description: "在 PG15 原生逻辑复制框架上扩展 DDL 复制的最小侵入设计：接口层、catalog、捕获、WAL、解码、协议、订阅端重放七段怎么接，哪些是 REL_18_7 树里可核的现成积木、哪些是待实现的设计，以及 schema 一致性约束怎么定。"
---
# DDL 同步：一条最小侵入的实现链路

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。在 PG15 原生逻辑复制框架上扩展 DDL 复制的最小侵入设计：SQL 接口扩展、catalog 加字段、DDL 捕获、WAL 写入、解码输出、协议扩展、订阅端重放的完整链路，以及 schema 不一致与 DDL 冲突的处理策略 | 2026-03-11 |
| growdu | 2026-12-24 复查升级至深稿基准：七段链路逐段贴 REL_18_7 源码原文（publish 参数解析、catalog 结构、ProcessUtility hook、LogLogicalMessage、logicalmsg_decode、ReorderBufferQueueMessage、pgoutput_message、apply_dispatch、列名映射、replica identity 双侧校验），新增总架构图、捕获回放时序图、传输通道决策图与改动清单表；把「树里已有的积木」与「设计新增的零件」逐段分开，砍掉示意代码改贴树内原文；修掉初稿三处硬伤——`LOGICAL_REP_MSG_DDL='D'` 与 DELETE 字节冲突、订阅端拼不出 messages 选项、apply_handle_ddl 的调用签名过期 | 2026-12-24 |

> 本文是 L14.3「DDL 同步链路」的第 3 篇。上一篇[《逻辑解码：输出插件够不着 DDL》](逻辑解码支持DDL/index.md)钉「原生解码侧为什么够不着」；下一篇[《DDL 同步：列清单与列映射的边界》](指定列同步对逻辑复制支持DDL的影响.md)讲列级复制与 DDL 叠加时的边界。锚点句法 `src/...:行号` 以 REL_18_7（commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`，树内已核）为准。

原生逻辑复制不复制 DDL：一条 `ALTER TABLE` 走完解码、输出、协议三段之后，在订阅端 `apply_dispatch()` 的空分支里被静默丢弃（上一篇钉过那个 `case LOGICAL_REP_MSG_MESSAGE: break`）。链路只有最后一环是断的——所以「让逻辑复制带上 DDL」看起来只差一步。

这一篇把这一步铺开成一份完整设计：接口层加选项，catalog 加字段，捕获后编进逻辑消息，订阅端识别并重放。目标是把 DDL 从「两端各自手工跑迁移脚本」变成「跟着事务走、保序、可回滚」的复制内容。

先立边界。这套设计是提案，不是已落地的实现：`pubddl`、`publish_ddl`、`enable_ddl`、`LOGICAL_REP_MSG_DDL`、`apply_handle_ddl()` 这些符号在 REL_18_7 树里搜不到，全部搜过。树里能核的是设计要搭的积木——publish 参数怎么解析、DDL 在哪执行、逻辑消息通道怎么走、订阅端在哪分派。

逐段把「已有的」和「要造的」分开，是这篇与初稿最大的不同。

## 一、总架构：七段里三段完全复用

设计的链路形状是：接口层 → catalog → 捕获 → WAL → 解码 → 协议 → 订阅端重放。下图把每一段的来源标出来——实线框是 REL_18_7 树里已有的积木，标「设计」的节点是要造的零件：

```mermaid
flowchart TB
    subgraph PUB["发布端"]
        A1["SQL 接口<br/>CREATE PUBLICATION / CREATE SUBSCRIPTION"] -->|"设计：加 publish_ddl / enable_ddl 选项"| A2["catalog 加字段<br/>pg_publication.h:29-63"]
        A3["DDL 执行入口 ProcessUtility<br/>utility.c:499"] -->|"设计：hook 里判 DDL 语句"| A4["设计新增 LogDDLLogicalMessage()<br/>拼出可重放的 DDL 文本"]
    end
    A4 --> B["写 WAL：LogLogicalMessage()<br/>message.c:43"]
    B -->|"RM_LOGICALMSG_ID<br/>rmgrlist.h:49"| C["解码 logicalmsg_decode()<br/>decode.c:586"]
    C --> D["入队 ReorderBufferQueueMessage()<br/>reorderbuffer.c:874"]
    D --> E["输出 pgoutput_message()<br/>pgoutput.c:1722"]
    E -->|"协议字节 'M' 复用 message 通道<br/>设计另议新增类型"| F["订阅端 apply_dispatch<br/>worker.c:3406"]
    F -->|"设计：补 case 分支执行 DDL"| G["重放 ProcessUtility<br/>订阅端执行 SQL"]
```

「最小侵入」三个字在这张图里有具体含义：不动存储格式、不改协议版本号、不新增解码 change 类型。DDL 从头到尾只是一条逻辑消息的载荷，能借的通道全借现成的。

代价也在这张图里：借来的通道每一道闸门都按 DML 的前提设计。publish 参数解析不认识 ddl 值，pgoutput 的 messages 选项默认关着且订阅端拼不出这个选项，apply 分派表里的 message 分支是空的。下面逐段过。

## 二、接口层：publish 列表不动，另加开关

PG 的 publication 只有一组动作参数。`parse_publication_options()` 认识三个选项：`publish`、`publish_via_partition_root`、`publish_generated_columns`。`publish` 的值解析是这样的：

```c
// src/backend/commands/publicationcmds.c:143-156
				if (strcmp(publish_opt, "insert") == 0)
					pubactions->pubinsert = true;
				else if (strcmp(publish_opt, "update") == 0)
					pubactions->pubupdate = true;
				else if (strcmp(publish_opt, "delete") == 0)
					pubactions->pubdelete = true;
				else if (strcmp(publish_opt, "truncate") == 0)
					pubactions->pubtruncate = true;
				else
					ereport(ERROR,
							(errcode(ERRCODE_SYNTAX_ERROR),
							 errmsg("unrecognized value for publication option \"%s\": \"%s\"",
									"publish", publish_opt)));
			}
```

写 `WITH (publish = 'insert, update, delete, ddl')` 走不通——这里直接报错。而且就算把分支补上，`pubactions` 是 `PublicationActions` 结构（`pg_publication.h:PublicationActions`），四个 bool 对应四种行变更，DDL 塞进去要动这个所有人共用的结构。

设计因此走另一条路：publish 列表保持四种 DML 不变，另加一个独立开关。落点在选项解析的末尾——不认识的选项在这里报错：

```c
// src/backend/commands/publicationcmds.c:172-176
		else
			ereport(ERROR,
					(errcode(ERRCODE_SYNTAX_ERROR),
					 errmsg("unrecognized publication parameter: \"%s\"", defel->defname)));
	}
```

设计示意（REL_18_7 树中无此分支）：

```sql
# 设计示意：publish_ddl 选项解析，不在 REL_18_7 树中
else if (strcmp(defel->defname, "publish_ddl") == 0)
{
    if (*publish_ddl_given)
        errorConflictingDefElem(defel, pstate);
    *publish_ddl_given = true;
    *pubddl = defGetBoolean(defel);
}
```

选独立开关而不是扩 publish 列表，有两个可核的理由。其一，publish 列表是「给定了就只发列出的动作」的语义（解析前先把四个 action 全置 false，`publicationcmds.c:parse_publication_options`），往里加非动作值会搅浑这层语义；其二，独立开关只加一个 bool，catalog 和内存结构各动一处。

订阅端同理。`parse_subscription_options()`（`src/backend/commands/subscriptioncmds.c:parse_subscription_options`）的选项集是这十六个：

```c
// src/backend/commands/subscriptioncmds.c:60-75
#define SUBOPT_CONNECT				0x00000001
#define SUBOPT_ENABLED				0x00000002
#define SUBOPT_CREATE_SLOT			0x00000004
#define SUBOPT_SLOT_NAME			0x00000008
#define SUBOPT_COPY_DATA			0x00000010
#define SUBOPT_SYNCHRONOUS_COMMIT	0x00000020
#define SUBOPT_REFRESH				0x00000040
#define SUBOPT_BINARY				0x00000080
#define SUBOPT_STREAMING			0x00000100
#define SUBOPT_TWOPHASE_COMMIT		0x00000200
#define SUBOPT_DISABLE_ON_ERR		0x00000400
#define SUBOPT_PASSWORD_REQUIRED	0x00000800
#define SUBOPT_RUN_AS_OWNER			0x00001000
#define SUBOPT_FAILOVER				0x00002000
#define SUBOPT_LSN					0x00004000
#define SUBOPT_ORIGIN				0x00008000
```

`enable_ddl` 不在其中，未识别的参数走到 `subscriptioncmds.c:parse_subscription_options` 的 `unrecognized subscription parameter`。设计加 `SUBOPT_ENABLE_DDL`，同样是一个位 + 一个 bool。

## 三、catalog：一个字段，两处结构

接口解析完要落库。`pg_publication` 的元组结构在 `src/include/catalog/pg_publication.h:CATALOG`，现有字段就这些：

```c
// src/include/catalog/pg_publication.h:29-63
CATALOG(pg_publication,6104,PublicationRelationId)
{
	Oid			oid;			/* oid */

	NameData	pubname;		/* name of the publication */

	Oid			pubowner BKI_LOOKUP(pg_authid); /* publication owner */

	/*
	 * indicates that this is special publication which should encompass all
	 * tables in the database (except for the unlogged and temp ones)
	 */
	bool		puballtables;

	/* true if inserts are published */
	bool		pubinsert;

	/* true if updates are published */
	bool		pubupdate;

	/* true if deletes are published */
	bool		pubdelete;

	/* true if truncates are published */
	bool		pubtruncate;

	/* true if partition changes are published using root schema */
	bool		pubviaroot;

	/*
	 * 'n'(none) if generated column data should not be published. 's'(stored)
	 * if stored generated column data should be published.
	 */
	char		pubgencols;
} FormData_pg_publication;
```

设计在 `pubgencols` 后加一行 `bool pubddl;`。改动本身一行，连带成本三点：catalog 列变更要 bump CATVERSION；`pg_dump` 的 publication 导出要跟上；系统表里多个 bool 列对所有 publication 各占一个字节，存储代价可以忽略。

读侧要把这个字段带出来，位置在 `GetPublication()`（`src/backend/catalog/pg_publication.c:GetPublication`）。

它把元组逐字段拷进内存结构 `Publication`（`pg_publication.h:Publication`）——这个内存结构今天只有 oid、name、alltables、pubviaroot、pubgencols_type 和 pubactions 六样：

```c
// src/backend/catalog/pg_publication.c:1086-1095
	pub = (Publication *) palloc(sizeof(Publication));
	pub->oid = pubid;
	pub->name = pstrdup(NameStr(pubform->pubname));
	pub->alltables = pubform->puballtables;
	pub->pubactions.pubinsert = pubform->pubinsert;
	pub->pubactions.pubupdate = pubform->pubupdate;
	pub->pubactions.pubdelete = pubform->pubdelete;
	pub->pubactions.pubtruncate = pubform->pubtruncate;
	pub->pubviaroot = pubform->pubviaroot;
	pub->pubgencols_type = pubform->pubgencols;
```

设计要跟着补 `pub->pubddl = pubform->pubddl;`，并且内存结构 `Publication`（`src/include/catalog/pg_publication.h:Publication`）也加一个 bool。捕获逻辑后面判断「这个 publication 带不带 DDL」靠的就是它——这里漏了，捕获侧永远拿不到开关。

## 四、捕获：ProcessUtility 的两个下手点

DDL 的总入口是 `ProcessUtility()`（`src/backend/tcop/utility.c:ProcessUtility`）。它提供一个钩子变量，让可加载扩展在标准处理之前拿到控制权：

```c
// src/backend/tcop/utility.c:518-526
	if (ProcessUtility_hook)
		(*ProcessUtility_hook) (pstmt, queryString, readOnlyTree,
								context, params, queryEnv,
								dest, qc);
	else
		standard_ProcessUtility(pstmt, queryString, readOnlyTree,
								context, params, queryEnv,
								dest, qc);
}
```

standard 路径里，带事件触发器支持的 DDL 走 `ProcessUtilitySlow()`，每条完整 DDL 执行前挂 `EventTriggerDDLCommandStart()`（`utility.c:ProcessUtilitySlow`）。设计的捕获点因此有两个候选：上面的 hook 层，或 ProcessUtilitySlow 内部。

hook 层的好处是 queryString 直接在手、不碰内核文件就能写（扩展形式）；坏处在头注释里写得明明白白：

```c
// src/backend/tcop/utility.c:489-496
 * Note for users of ProcessUtility_hook: the same queryString may be passed
 * to multiple invocations of ProcessUtility when processing a query string
 * containing multiple semicolon-separated statements.  One should use
 * pstmt->stmt_location and pstmt->stmt_len to identify the substring
 * containing the current statement.  Keep in mind also that some utility
 * statements (e.g., CREATE SCHEMA) will recurse to ProcessUtility to process
 * sub-statements, often passing down the same queryString, stmt_location,
 * and stmt_len that were given for the whole statement.
```

两件事：同一个 queryString 会因为多条语句多次进入；`CREATE SCHEMA` 这类语句会递归回 ProcessUtility 处理子语句，且子语句继承外层的 stmt_location。捕获不做去重，一条 CREATE SCHEMA 里五张表就记五遍、或者把整段文本记五遍。

设计采用 hook 层 + 去重：按 `pstmt->stmt_location` 记录本事务已捕获的位置，DDL 语句类型的判定集合是 `CreateStmt` / `AlterTableStmt` / `DropStmt` / `IndexStmt`。

初稿的伪代码就是这一段（`LogDDLLogicalMessage(queryString)` 之类），这个函数名是设计提案，树里没有；真正写 WAL 的是下面这节。

## 五、写 WAL：通道是现成的，语义要对齐

不用发明任何 WAL 记录类型。PG 有一条把任意文本写进 WAL 并能解出来的机制：`LogLogicalMessage()`（`src/backend/replication/logical/message.c:LogLogicalMessage`）。设计在捕获点之后直接调它：

```c
// src/backend/replication/logical/message.c:49-79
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
```

三个语义点决定了它适不适合装 DDL。

其一，`transactional=true` 时强制分配事务 id（`message.c:LogLogicalMessage`），消息挂进当前事务：DDL 提交则消息生效，DDL 回滚则消息作废。装 DDL 必须传 true——传 false 的话 DDL 失败了消息也已经出去，订阅端会执行一条源端根本没成功的 DDL。

其二，消息有独立的资源管理器。`RM_LOGICALMSG_ID` 在 rmgr 清单里占一位（`src/include/access/rmgrlist.h`）：

```c
// src/include/access/rmgrlist.h:49
PG_RMGR(RM_LOGICALMSG_ID, "LogicalMessage", logicalmsg_redo, logicalmsg_desc, logicalmsg_identify, NULL, NULL, NULL, logicalmsg_decode)
```

DDL 本身没有 WAL 记录类型，但 message 有。这条通道不是借道别的记录格式硬挤，是内核预留的通用出口。

其三，`XLOG_INCLUDE_ORIGIN`（`message.c:LogLogicalMessage`）让消息带上 origin 标记，双向复制时对端发来的 DDL 不会被再发回去。

三个点合起来：设计的调用形状是 `LogLogicalMessage("pg_ddl_replication", queryString, strlen(queryString), true, false)`——prefix 标来源，transactional 钉死 true。

SQL 层还有一个现成入口可以拿来做对照实验：`pg_logical_emit_message_bytea()`（`src/backend/replication/logical/logicalfuncs.c:pg_logical_emit_message_bytea`）把同样的函数包成 SQL 函数，参数 transactional、prefix、data、flush 逐一对应：

```c
// src/backend/replication/logical/logicalfuncs.c:364-379
/*
 * SQL function for writing logical decoding message into WAL.
 */
Datum
pg_logical_emit_message_bytea(PG_FUNCTION_ARGS)
{
	bool		transactional = PG_GETARG_BOOL(0);
	char	   *prefix = text_to_cstring(PG_GETARG_TEXT_PP(1));
	bytea	   *data = PG_GETARG_BYTEA_PP(2);
	bool		flush = PG_GETARG_BOOL(3);
	XLogRecPtr	lsn;

	lsn = LogLogicalMessage(prefix, VARDATA_ANY(data), VARSIZE_ANY_EXHDR(data),
							transactional, flush);
	PG_RETURN_LSN(lsn);
}
```

验证通道时不用改一行内核，`SELECT pg_logical_emit_message(true, 'pg_ddl_replication', 'CREATE TABLE t1(...)', false)` 就能在解码输出里看到这条消息——上一篇的 peek 对照用的正是这条路。

## 六、解码与输出：闸门有三道，都要开

WAL 里的消息记录到订阅端之前要过三道闸门，每一道默认状态都不是为 DDL 开的。

第一道，解码侧接住记录的是 `logicalmsg_decode()`（`src/backend/replication/logical/decode.c:logicalmsg_decode`）。函数头两段先立规矩：记录类型不对直接报错，快照没建够直接不接：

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

过了校验，事务型消息进 `ReorderBufferQueueMessage()`（`src/backend/replication/logical/reorderbuffer.c:ReorderBufferQueueMessage`）排队。原文一目了然：消息被拷进 change，按事务入队——这个入队动作正是「DDL 与 DML 保序」的来源：

```c
// src/backend/replication/logical/reorderbuffer.c:874-905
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

`change->action = REORDER_BUFFER_CHANGE_MESSAGE`——消息在 ReorderBuffer 里就是一种 change，和行变更排在同一个事务队列里，按 LSN 定序。DDL 在事务里先于哪条 INSERT，重放时就先于它。

第二道，输出插件侧的 `pgoutput_message()`（`src/backend/replication/pgoutput/pgoutput.c:pgoutput_message`）开头有一道默认关着的门：

```c
// src/backend/replication/pgoutput/pgoutput.c:1722-1749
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
```

`messages` 选项默认 false，开关的解析分支在 `pgoutput.c:parse_output_parameters`。注意事务型消息会自动补发 BEGIN——message 自己不破坏协议的事务边界。

第三道闸门最难绕，也是初稿完全没看见的：**原生订阅端拼不出 messages 选项**。apply worker 启动复制流时组装的选项来自 `set_stream_options()`（`src/backend/replication/logical/worker.c:set_stream_options`），那里只有五个字段：

```c
// src/backend/replication/logical/worker.c:4485-4493
	server_version = walrcv_server_version(LogRepWorkerWalRcvConn);
	options->proto.logical.proto_version =
		server_version >= 160000 ? LOGICALREP_PROTO_STREAM_PARALLEL_VERSION_NUM :
		server_version >= 150000 ? LOGICALREP_PROTO_TWOPHASE_VERSION_NUM :
		server_version >= 140000 ? LOGICALREP_PROTO_STREAM_VERSION_NUM :
		LOGICALREP_PROTO_VERSION_NUM;

	options->proto.logical.publication_names = MySubscription->publications;
	options->proto.logical.binary = MySubscription->binary;
```

这五个字段经 `libpqrcv_startstreaming()`（`src/backend/replication/libpqwalreceiver/libpqwalreceiver.c:libpqrcv_startstreaming`）拼成 START_REPLICATION 命令的选项列表：

```c
// src/backend/replication/libpqwalreceiver/libpqwalreceiver.c:648-680
		appendStringInfoString(&cmd, " (");

		appendStringInfo(&cmd, "proto_version '%u'",
						 options->proto.logical.proto_version);

		if (options->proto.logical.streaming_str)
		{
			appendStringInfoString(&cmd, ", streaming ");
			appendQuotedLiteral(&cmd, options->proto.logical.streaming_str);
		}

		if (options->proto.logical.twophase &&
			PQserverVersion(conn->streamConn) >= 150000)
			appendStringInfoString(&cmd, ", two_phase 'on'");

		if (options->proto.logical.origin &&
			PQserverVersion(conn->streamConn) >= 160000)
		{
			appendStringInfoString(&cmd, ", origin ");
			appendQuotedLiteral(&cmd, options->proto.logical.origin);
		}

		pubnames = options->proto.logical.publication_names;
		pubnames_str = stringlist_to_identifierstr(pubnames);
		appendStringInfoString(&cmd, ", publication_names ");
		appendQuotedLiteral(&cmd, pubnames_str);
		pfree(pubnames_str);

		if (options->proto.logical.binary &&
			PQserverVersion(conn->streamConn) >= 140000)
			appendStringInfoString(&cmd, ", binary 'true'");

		appendStringInfoChar(&cmd, ')');
```

proto_version、streaming、two_phase、origin、publication_names、binary——没有 messages。所以「pgoutput 插件 + 原生订阅」这条路，设计必须改三处：`WalRcvStreamOptions` 加字段、`set_stream_options()` 传值、`libpqrcv_startstreaming()` 拼参数。

改不动这三处就得换自定义输出插件，代价是订阅端不再是标准 pgoutput。初稿把这条写成了「必须显式传 messages=true」一句话，实际是一段要落代码的工作。

## 七、协议：新增 'D' 还是复用 'M'

初稿的设计是新增消息类型 `#define LOGICAL_REP_MSG_DDL 'D'`。逐字节核一遍协议枚举，这个字节已经被占了：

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

`LOGICAL_REP_MSG_DELETE = 'D'`（`logicalproto.h:LOGICAL_REP_MSG_DELETE`）。设计要换字节（比如 'L'），而换字节只是小事——真正要动的是协议版本。逻辑复制协议按版本协商能力，每个新能力都对应一个最小版本号：

```c
// src/include/replication/logicalproto.h:40-45
#define LOGICALREP_PROTO_MIN_VERSION_NUM 1
#define LOGICALREP_PROTO_VERSION_NUM 1
#define LOGICALREP_PROTO_STREAM_VERSION_NUM 2
#define LOGICALREP_PROTO_TWOPHASE_VERSION_NUM 3
#define LOGICALREP_PROTO_STREAM_PARALLEL_VERSION_NUM 4
#define LOGICALREP_PROTO_MAX_VERSION_NUM LOGICALREP_PROTO_STREAM_PARALLEL_VERSION_NUM
```

新增 DDL 消息类型意味着 v5：发布端按版本决定发不发，订阅端按版本决定收不收，两端必须成对升级——一套混跑的集群里，旧订阅端对未知消息字节的处理是报错退出，不是忽略（`apply_dispatch` 的 default 分支，`worker.c`）。

复用 message 通道（字节 `'M'`）则完全不碰版本。消息载荷本身就够装 DDL：

```c
// src/backend/replication/logical/proto.c:640-661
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

xid、lsn、transactional 标志、prefix、载荷，一样不缺。prefix 就是「消息是谁发的」的命名空间——设计里 DDL 消息统一用 `pg_ddl_replication`，订阅端按 prefix 识别。两条路的对照：

```mermaid
flowchart LR
    Q["DDL 已捕获成文本<br/>怎么送进复制流"] --> P1["方案 A 新增消息类型<br/>如 'L'，初稿用的 'D' 已被 DELETE 占用"]
    Q --> P2["方案 B 复用 message 通道 'M'<br/>prefix 区分来源"]
    P1 --> C1["改 LogicalRepMsgType 枚举"]
    P1 --> C2["协议版本升到 5<br/>两端成对升级"]
    P1 --> C3["旧订阅端遇未知字节报错<br/>混版本集群不可用"]
    P2 --> C4["协议不动<br/>老订阅端行为不变"]
    P2 --> C5["要开 pgoutput 的 messages 选项<br/>补 set_stream_options 三个文件"]
    C2 --> Z["共同点：apply_dispatch<br/>case 分支都得补"]
    C5 --> Z
```

设计选 B。理由是改动面：A 要动协议版本协商、walsender 能力宣告、订阅端兼容逻辑，外加 apply 分派；B 只动第六节那三处选项组装（`WalRcvStreamOptions`、`set_stream_options()`、`libpqrcv_startstreaming()`），加 apply 分派。共享的分派改动两边一样，不构成选 A 的理由。

## 八、订阅端：空分支补上，事务边界不能破

订阅端 apply worker 的主循环 `LogicalRepApplyLoop()`（`src/backend/replication/logical/worker.c:LogicalRepApplyLoop`）收到字节流后，按消息首字节分派。`apply_dispatch()`（`worker.c`）的 switch 就是上一篇说的那个断点：

```c
// src/backend/replication/logical/worker.c:3445-3464
		case LOGICAL_REP_MSG_RELATION:
			apply_handle_relation(s);
			break;

		case LOGICAL_REP_MSG_TYPE:
			apply_handle_type(s);
			break;

		case LOGICAL_REP_MSG_ORIGIN:
			apply_handle_origin(s);
			break;

		case LOGICAL_REP_MSG_MESSAGE:

			/*
			 * Logical replication does not use generic logical messages yet.
			 * Although, it could be used by other applications that use this
			 * output plugin.
			 */
			break;
```

`case LOGICAL_REP_MSG_MESSAGE: break`（`worker.c`）——无论传输通道选 'M' 还是新增 'D'，这里都要补一个 case。设计按方案 B 写：进这个 case，读 prefix，是 `pg_ddl_replication` 就交 `apply_handle_ddl()`，不是就维持 break。

事务边界是执行侧的硬约束。事务型消息一定夹在这条事务的 BEGIN 和 COMMIT 之间到达，apply worker 对事务内每个步骤用统一的事务纪律：

```c
// src/backend/replication/logical/worker.c:500-513
begin_replication_step(void)
{
	SetCurrentStatementStartTimestamp();

	if (!IsTransactionState())
	{
		StartTransactionCommand();
		maybe_reread_subscription();
	}

	PushActiveSnapshot(GetTransactionSnapshot());

	MemoryContextSwitchTo(ApplyMessageContext);
}
```

`apply_handle_ddl()` 的设计就搭在这个纪律上：消息到达时事务已由 `apply_handle_begin` 打开，DDL 在这个事务里执行，到 `apply_handle_commit` 时一起提交——DDL 与它前面的 DML 天然同事务、保序。

初稿的 `apply_handle_ddl` 伪代码里，`ProcessUtility` 的调用签名已经过期：PG 18 的 `ProcessUtility()`（`utility.c:ProcessUtility`）收八个参数，初稿那六参数调用是旧版本的形状。设计示意（调用形状按 PG 18 对齐，符号不在树中）：

```sql
# 设计示意：apply_handle_ddl，REL_18_7 树中无此函数
static void
apply_handle_ddl(StringInfo s)
{
    /* 按 logicalrep_write_message 的字节序读回载荷 */
    XLogRecPtr  lsn       = pq_getmsgint64(s);
    char       *prefix    = pq_getmsgstring(s);
    Size        sz        = pq_getmsgint(s, 4);
    const char *ddl_sql   = pq_getmsgbytes(s, sz);

    begin_replication_step();
    /* 查询树造句、执行、登记 command id，错误按订阅的冲突策略处理 */
    ProcessUtility(...);   /* 8 参数签名，utility.c:499 */
    end_replication_step();
}
```

执行失败的后果要按订阅行为算清楚。apply worker 的错误出口在 `start_apply()`（`worker.c`）的 PG_CATCH 里：

```c
// src/backend/replication/logical/worker.c:4544-4576
start_apply(XLogRecPtr origin_startpos)
{
	PG_TRY();
	{
		LogicalRepApplyLoop(origin_startpos);
	}
	PG_CATCH();
	{
		/*
		 * Reset the origin state to prevent the advancement of origin
		 * progress if we fail to apply. Otherwise, this will result in
		 * transaction loss as that transaction won't be sent again by the
		 * server.
		 */
		replorigin_reset(0, (Datum) 0);

		if (MySubscription->disableonerr)
			DisableSubscriptionAndExit();
		else
		{
			/*
			 * Report the worker failed while applying changes. Abort the
			 * current transaction so that the stats message is sent in an
			 * idle state.
			 */
			AbortOutOfAnyTransaction();
			pgstat_report_subscription_error(MySubscription->oid, !am_tablesync_worker());

			PG_RE_THROW();
		}
	}
	PG_END_TRY();
}
```

默认行为是 `PG_RE_THROW`——worker 进程退出，launcher 拉起重启，从上次位点重放（origin 先被 reset，见 `worker.c`）。

DDL 重放不是幂等的：`CREATE TABLE` 第二次执行报 `already exists`，错误 → 重启 → 重放 → 再错，订阅卡死在循环里，直到 `disable_on_error` 触发把订阅禁掉。所以冲突策略不是可选项，是这条设计的生存条件——第九节展开。

## 九、整条时序：一条 DDL 从执行到重放

把前七节收进一张时序图。发布端一个事务里 DDL 和 DML 混跑，是这条链路最常见的形态：

```mermaid
sequenceDiagram
    participant Sess as 发布端会话
    participant PU as ProcessUtility
    participant WAL as WAL
    participant Dec as 解码器
    participant Out as pgoutput
    participant Sub as apply worker

    Sess->>PU: BEGIN#59; CREATE TABLE t1(...)#59; INSERT INTO t1 ...#59; COMMIT
    Note over PU: 设计：hook 判定 DDL 语句<br/>调 LogDDLLogicalMessage()
    PU->>WAL: LogLogicalMessage(transactional=true)<br/>RM_LOGICALMSG_ID 记录
    Note over WAL: 消息带 xid 随事务生效<br/>DDL 回滚则消息作废
    WAL->>Dec: COMMIT 记录到达，事务入队完毕
    Dec->>Dec: logicalmsg_decode 解出消息<br/>ReorderBufferQueueMessage 按事务排队
    Dec->>Out: 事务提交后按 LSN 顺序回调插件
    Out->>Sub: 'B' → 'M'（prefix=pg_ddl_replication）→ 'I' → 'C'
    Note over Sub: apply_dispatch 逐条分派<br/>case 'M' 交 apply_handle_ddl
    Sub->>Sub: apply_handle_ddl 在同一事务重放 SQL<br/>先建表再插行，与源端保序
```

时序里有一个容易漏掉的环节：RELATION 消息。订阅端对行变更的处理要先知道表结构——`pgoutput` 发数据前会先发 schema（`maybe_send_schema`，`pgoutput.c:maybe_send_schema`，经 `logicalrep_write_rel()` 序列化，`proto.c:logicalrep_write_rel`）。

DDL 消息不承担这个职责：建表的消息到订阅端执行完，表结构自然就在了；但 DDL 之外，RELATION 机制照旧工作，两者不冲突。

## 十、schema 一致性：为什么必须配 strict 模式

「逻辑复制不要求两端表结构一致」是真的，但它的成立方式有精确边界，初稿的表述「必须要有主键」不准确。逐条对着源码钉。

订阅端建映射靠列名。RELATION 消息把列名逐个送过来（写入侧 `logicalrep_write_attrs`，`proto.c:logicalrep_write_attrs`；读侧还原成 attnames 与 attkeys，`proto.c:logicalrep_read_attrs`），订阅端拿远端列名对本地表逐列匹配：

```c
// src/backend/replication/logical/relation.c:442-465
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
			if (attnum >= 0)
			{
				/* Remember which subscriber columns are generated. */
				if (attr->attgenerated)
					generatedattrs = bms_add_member(generatedattrs, attnum);

				missingatts = bms_del_member(missingatts, attnum);
			}
		}
```

远端有而本地没有的列，进 `missingatts` 报错；本地多出的列不影响（按名匹配，多余列不参与）。这就是「结构可以不一致」的确切含义——差异限定在「订阅端比发布端多列」的方向上。

RELATION 消息里还带一个 flag 位标出哪些列属于 replica identity（`proto.c:logicalrep_write_attrs`），订阅端把它还原成 `attkeys`——下一节键列校验用的就是它。

主键也不是必须的，必须的是 replica identity，而且检查在两端各有一次。发布端在执行 UPDATE/DELETE 时查（`CheckCmdReplicaIdentity`，`src/backend/executor/execReplication.c:CheckCmdReplicaIdentity`）：

```c
// src/backend/executor/execReplication.c:919-943
	/* If relation has replica identity we are always good. */
	if (OidIsValid(RelationGetReplicaIndex(rel)))
		return;

	/* REPLICA IDENTITY FULL is also good for UPDATE/DELETE. */
	if (rel->rd_rel->relreplident == REPLICA_IDENTITY_FULL)
		return;

	/*
	 * This is UPDATE/DELETE and there is no replica identity.
	 *
	 * Check if the table publishes UPDATES or DELETES.
	 */
	if (cmd == CMD_UPDATE && pubdesc.pubactions.pubupdate)
		ereport(ERROR,
				(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
				 errmsg("cannot update table \"%s\" because it does not have a replica identity and publishes updates",
						RelationGetRelationName(rel)),
				 errhint("To enable updating the table, set REPLICA IDENTITY using ALTER TABLE.")));
	else if (cmd == CMD_DELETE && pubdesc.pubactions.pubdelete)
		ereport(ERROR,
				(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
				 errmsg("cannot delete from table \"%s\" because it does not have a replica identity and publishes deletes",
						RelationGetRelationName(rel)),
				 errhint("To enable deleting from the table, set REPLICA IDENTITY using ALTER TABLE.")));
```

订阅端在建映射时另查一次，判的是「远端发来的键列我这边能不能定位」：

```c
// src/backend/replication/logical/relation.c:304-318
	idkey = RelationGetIndexAttrBitmap(entry->localrel,
									   INDEX_ATTR_BITMAP_IDENTITY_KEY);
	/* fallback to PK if no replica identity */
	if (idkey == NULL)
	{
		idkey = RelationGetIndexAttrBitmap(entry->localrel,
										   INDEX_ATTR_BITMAP_PRIMARY_KEY);

		/*
		 * If no replica identity index and no PK, the published table must
		 * have replica identity FULL.
		 */
		if (idkey == NULL && remoterel->replident != REPLICA_IDENTITY_FULL)
			entry->updatable = false;
	}
```

`updatable=false` 的表收到 UPDATE/DELETE 时，`check_relation_updatable()`（`worker.c`）报 `publisher did not send replica identity column` 或 `neither REPLICA IDENTITY index nor PRIMARY KEY`。

现在把 DDL 复制叠上去，初稿列的四类冲突全部能落到上面两个检查点上：

| DDL 场景 | 两端状态 | 命中的检查 | 结果 |
| --- | --- | --- | --- |
| 发布端加 PRIMARY KEY | 订阅端有重复数据 | 建索引唯一性冲突 | apply 报错，worker 重启循环 |
| 发布端加 PRIMARY KEY | 订阅端无此列或键列不一致 | `relation.c` updatable=false | 后续 UPDATE 报错 |
| 发布端 DROP COLUMN | 订阅端该列还在且被 RI 引用 | `worker.c` 键列映射失败 | 后续 UPDATE/DELETE 报错 |
| 发布端 ADD COLUMN | 订阅端已有同名列 | 列名匹配成功 | 不报错但语义错位：同名列类型可能不同 |
| 发布端 DROP TABLE | 订阅端还有依赖 | 无对应重放检查 | 重放报错，worker 循环 |

最后一行暴露的是这条设计的边界：DDL 重放端没有「这条 DDL 我该不该执行」的判定逻辑，任何冲突都以 SQL 错误的形态爆出来。所以初稿的 strict 模式设计是对的方向，落点可以更准。

订阅端建映射的位置（`logicalrep_rel_open()`，`relation.c`）就是现成的校验点：strict 模式下在这里比两端列清单与键列，不一致直接报错，把「行变更到达时才发现」提前到「映射建立时」。

配套的三个设计件按初稿保留，都归到同一个原则上——把冲突从运行时挪到建立时。

`schema_mode = strict | relaxed | disabled` 是订阅端选项，默认 disabled。`ddl_conflict = error | skip` 管重放时对 `already exists` / `duplicate_object` 类错误码的处理，skip 分支必须按错误码白名单走，不能吞所有错误。

捕获侧再限一层 DDL 白名单：CREATE TABLE / ADD COLUMN / CREATE INDEX / DROP INDEX 这类「订阅端天然可重放」的子集放行，DROP COLUMN 与改类型这种会撕开两端差异的不放行。

## 十一、各家做法与改动清单

不同数据库对 DDL 复制的立场差别很大。MySQL 默认复制 DDL（binlog 里有 DDL 事件），Oracle 的 logical standby 复制 DDL，PostgreSQL 原生完全不复制，PolarDB 用 WAL 逻辑消息通道补（`pubddl` 参数控范围，闭源不可核），pglogical 用 event trigger 捕获加 message 通道传（订阅端装扩展）。

PG 保守的根源上一篇钉过：解码器的 change 类型集合里没有 DDL，逻辑复制的列名映射机制又允许两端存在差异——DDL 复制天然和后者顶牛，所以任何方案都要先回答「两端不一致时听谁的」。

本篇设计的答案收进一张改动清单，按链路位次排列，「可核」列标每一项在树里的证据落点：

| 段 | 模块 | 动作 | 树内证据 |
| --- | --- | --- | --- |
| 接口层 | publicationcmds.c / subscriptioncmds.c | 加 `publish_ddl` / `enable_ddl` 选项解析 | 解析函数 `publicationcmds.c:parse_publication_options`、`subscriptioncmds.c:parse_subscription_options` |
| catalog | pg_publication.h / pg_publication.c | `pubddl bool` + CATVERSION + pg_dump | 结构 `pg_publication.h:CATALOG`，读侧 `pg_publication.c:GetPublication` |
| 捕获 | hook 扩展或 utility.c | 判 DDL 语句类型，去重，调 LogLogicalMessage | 入口 `utility.c:ProcessUtility`，递归警告 `utility.c` |
| WAL | 复用 | `LogLogicalMessage(prefix, sql, len, true, false)` | `message.c:LogLogicalMessage` |
| 解码 | 复用 | 无改动，消息按事务入队 | `decode.c:logicalmsg_decode`、`reorderbuffer.c:ReorderBufferQueueMessage` |
| 选项组装 | worker.c / libpqwalreceiver.c | 选项结构加 messages 透传 | `worker.c`、`libpqwalreceiver.c:libpqrcv_startstreaming` |
| 协议 | 复用 'M' | 不新增类型，不动版本 | 枚举 `logicalproto.h:LogicalRepMsgType`，版本 `logicalproto.h:LOGICALREP_PROTO_MIN_VERSION_NUM` |
| apply | worker.c | `case 'M'` 读 prefix，分发 `apply_handle_ddl` | 断点 `worker.c`，事务纪律 `worker.c` |
| 重放 | worker.c | 8 参数 ProcessUtility + 冲突策略 | 错误出口 `worker.c` |
| schema | relation.c | strict 模式校验挂在映射建立处 | 列名映射 `relation.c`，键列判定 `relation.c` |

自检三步照上一篇的路子走：建 slot 用 pgoutput 并想办法开 messages（或用 test_decoding 直接验解码），`pg_logical_emit_message` 发一条 prefix 为 `pg_ddl_replication` 的伪 DDL，确认解码与输出两段通。

再在订阅端确认 `'M'` 消息到达时 `apply_dispatch` 走的分支；最后拿真实 DDL 走一遍，验证错误出口与重放循环的行为符合第九节的预期。

整条设计的重心一句话说得完：传输与定序全是现成的，真正的新代码集中在「捕获判定、选项组装、订阅端分派」三处，而这三处全都先于复制功能本身被一个问题卡住——两端 schema 不一致时听谁的。strict 模式不是锦上添花，是这个方案能活着跑的前提。

顺着 L14.3 的组内位次，本篇钉完了「设计怎么搭」；下一篇把镜头压到列级——发布端按列列表记列清单、订阅端按列名映射，这两个方向相反的键空间怎么和 DDL 复制叠加出新的边界，看[《DDL 同步：列清单与列映射的边界》](指定列同步对逻辑复制支持DDL的影响.md)。
