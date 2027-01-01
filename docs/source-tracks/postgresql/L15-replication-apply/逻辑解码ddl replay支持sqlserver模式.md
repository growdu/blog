---
description: "用 DDL replay 框架支撑 SQL Server 模式的逻辑复制：捕获点、编码通道、订阅端执行路径，以及幂等、顺序、事务边界三条硬要求；重点说清原生 apply worker 为什么接不住 logical message。"
---
# 逻辑解码ddl replay支持sqlserver模式

这篇站在**中间层**：把 PostgreSQL 的 DDL replay 框架接到 SQL Server 模式的逻辑复制上，中间靠什么把 DDL 从源库送到订阅端并正确重放。

同合集已有两篇可以承接：《sqlserver模式逻辑复制支持ddl》讲 SQL Server 侧——CDC 只捕获 DML，DDL 靠独立的 DDL 触发器加 `EVENTDATA()` 机制补；《逻辑解码支持DDL》讲 PostgreSQL 侧——原生逻辑解码产不出可解析的 DDL 记录，可行入口只剩逻辑消息旁路或把 DDL 落表走 DML 复制。

这篇要把两端接起来，并钉死三件事：**框架长什么样**、**重放的三条硬要求怎么落地**、**为什么原生 apply worker 接不住**。

# 1. 边界：本文的适用范围

本文针对 PostgreSQL 18.x（源码 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）。

先说清哪些能核、哪些不能核，避免把设计设想当成既有实现。

`ReplayDialect`、`ReplayExecContext`、`DDLReplayAdapter` 这套接口是本项目的私有扩展，**不在 PostgreSQL 上游，也不在本机 openGauss 开源树里**——我核过 `openGauss-server` 整棵树，没有这些符号。所以这套接口本文只做功能性描述，**不给行号**。

框架搭在 PG 18 的哪几块积木上是可以逐行核的：捕获钩子、WAL 消息记录类型、解码回调、协议消息类型、apply 消息分派。**后面所有带行号的锚点都指这五处。**

适用规模：一个发布端、一个订阅端、DDL 量不大（迁移期、灰度期）。DDL 频率高到每秒几十条的在线系统，触发器方案的开销和队列表膨胀都要另算。

SQL Server 侧没有源码可核，本文只做功能性描述（对象名、表名、字段名、参数名都是产品公开概念），不写「某文件某行」。

# 2. 设计背景与目标

## 2.1 为什么需要它

当前 PostgreSQL Logical Replication 仅支持 DML 同步。

对于 Babelfish 场景：

```sql
CREATE TABLE dbo.t1
(
    id INT IDENTITY(1,1)
)
```

DDL 不仅修改 PostgreSQL Catalog：

```
pg_class
pg_attribute
pg_namespace
```

同时还维护：

```
sys.objects
sys.tables
sys.columns
object_id
schema mapping
```

等 SQL Server 兼容元数据。

如果订阅端直接执行 PostgreSQL DDL：

```c
ProcessUtility()
```

则无法保持 TSQL 语义。

因此需要在逻辑复制框架中引入：

```
Babelfish DDL Replay Adapter
```

实现 TSQL DDL 回放。

## 2.2 功能目标

支持：

```
CREATE TABLE
ALTER TABLE
DROP TABLE

CREATE INDEX
DROP INDEX

CREATE VIEW
DROP VIEW

CREATE FUNCTION
DROP FUNCTION

CREATE PROCEDURE
DROP PROCEDURE
```

同步。

## 2.3 非目标

不处理：

```
INSERT
UPDATE
DELETE
COPY
MERGE
```

DML继续使用 PostgreSQL Logical Replication。

## 2.4 核心目标

保证订阅端：

```
sys.objects
sys.tables
sys.columns
object_id
schema mapping
```

与发布端保持一致。

# 3. DDL replay 框架的形态

## 3.1 捕获点：源库后端的 utility 钩子

DDL 是在**源库执行 DDL 的那个后端进程**里被捕获的。PG 18 里最直接的挂钩点是 `ProcessUtility()`（`src/backend/tcop/utility.c:ProcessUtility`）留出来的扩展钩子：

```c
// src/backend/tcop/utility.c:69-70
/* Hook for plugins to get control in ProcessUtility() */
ProcessUtility_hook_type ProcessUtility_hook = NULL;
```

钩子的调用时机很关键：**它在 `standard_ProcessUtility()` 之前被调用**。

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

也就是说 DDL **还没执行**，捕获就已经发生了。这一点直接决定了正确性：捕获动作（往队列表写一行、或发一条事务性 logical message）发生在同一个事务里，那么 **DDL 失败 → 整个事务回滚 → 捕获记录一起消失**，订阅端永远不会看到一条「源端从未生效」的 DDL。

另一条捕获路是事件触发器 `EventTriggerDDLCommandEnd()`（`src/backend/commands/event_trigger.c:EventTriggerDDLCommandEnd`），拿到的是结构化的 `CollectedCommand` 列表。两条路的取舍：

| 捕获方式 | 拿到什么 | 优点 | 代价 |
| --- | --- | --- | --- |
| `ProcessUtility_hook` | 客户端原始 SQL 文本 | 订阅端直接 parse+execute，无需翻译 | 文本带方言，跨模式才需要 adapter |
| 事件触发器 | 结构化 `CollectedCommand` | 与方言无关 | 要把结构化事件翻译回 SQL |

SQL Server 模式选前者更合适：客户端从 TDS 端口发来的是 **TSQL 原文**，原文正是 Babelfish replay adapter 需要的输入。

## 3.2 编码：两条通道

捕获到的 DDL 文本要变成「可传输的东西」，有两条路。

**通道一：逻辑消息旁路。**

`pg_logical_emit_message()` → `LogLogicalMessage()`（`src/backend/replication/logical/message.c:LogLogicalMessage`）写一条独立的 WAL 记录：

```c
// src/backend/replication/logical/message.c:42-56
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
```

`transactional = true` 会强制分配 xid，消息因此**随事务一起提交或回滚**。这是「DDL 不能在事务中间被订阅端看到」的物理基础。

解码侧的完整链路：

```
LogLogicalMessage()            src/backend/replication/logical/message.c:43
  → XLogInsert(RM_LOGICALMSG_ID, XLOG_LOGICAL_MESSAGE)
  → logicalmsg_decode()        src/backend/replication/logical/decode.c:586
  → ReorderBufferQueueMessage() src/backend/replication/logical/reorderbuffer.c:874
  → change->action = REORDER_BUFFER_CHANGE_MESSAGE
  → pgoutput_message()          src/backend/replication/pgoutput/pgoutput.c:1722
  → logicalrep_write_message()  src/backend/replication/logical/proto.c:640
  → LOGICAL_REP_MSG_MESSAGE='M' src/include/replication/logicalproto.h:68
  → apply_dispatch() → break    src/backend/replication/logical/worker.c:3457  ← 断在这里
```

**通道二：落表成 DML。**

把捕获到的 DDL 文本 `INSERT` 进一张队列表（设计里叫 `pg_publication_sync`）。这一条 INSERT 是**普通 DML**，pgoutput 会照常把它发成 `LOGICAL_REP_MSG_INSERT`。

这条路的关键在于：**订阅端的原生 apply worker 就能处理它**，因为 INSERT 属于 apply worker 认识的四类消息之一。

DDL 的执行可以交给订阅端队列表上的一个 BEFORE ROW INSERT 触发器。这一点在源码里可核——apply 的插入路径确实会触发 BEFORE ROW 触发器：

```c
// src/backend/executor/execReplication.c:649-655
	/* BEFORE ROW INSERT Triggers */
	if (resultRelInfo->ri_TrigDesc &&
		resultRelInfo->ri_TrigDesc->trig_insert_before_row)
	{
		if (!ExecBRInsertTriggers(estate, resultRelInfo, slot))
			skip_tuple = true;	/* "do nothing" */
	}
```

`apply_handle_insert()`（`src/backend/replication/logical/worker.c:apply_handle_insert`）最终调用的就是 `ExecSimpleRelationInsert()`（`src/backend/executor/execReplication.c:ExecSimpleRelationInsert`）。

`InitResultRelInfo()` 则把关系上的触发器描述符复制进 `ri_TrigDesc`（`src/backend/executor/execMain.c:InitResultRelInfo`）。

触发器返回 NULL 时 `skip_tuple` 为真，**那一行不会被插入**——DDL 文本执行完就「消失」在队列表里，不会残留脏数据。

## 3.3 两条通道对比

| 维度 | 逻辑消息旁路 | 落表成 DML |
| --- | --- | --- |
| WAL 里的载体 | `XLOG_LOGICAL_MESSAGE` 独立记录 | 队列表上的 heap INSERT |
| 解码后的 change 类型 | `REORDER_BUFFER_CHANGE_MESSAGE` | `REORDER_BUFFER_CHANGE_INSERT` |
| 协议消息类型 | `LOGICAL_REP_MSG_MESSAGE`（`'M'`） | `LOGICAL_REP_MSG_INSERT`（`'I'`） |
| 原生 apply worker | **直接丢弃** | 正常 apply |
| 订阅端要改什么 | apply worker 分发表 + START_REPLICATION 参数 | 队列表上的触发器 |
| 队列是否可查 | 不可查（消息只在流里） | 可查（队列表里有行，可补、可审计） |
| 排障手段 | 只能看协议抓包 | 直接查队列表 |

**取舍很明确**：通道二对内核的侵入小得多，而且天然可观测、可补发。通道一更「干净」（不落表），但要把订阅端拆开来改。

## 3.4 解码与重放：订阅端

不管走哪条通道，订阅端最终都要做同一件事：**把 DDL 文本在正确的方言上下文里执行**。

执行路径必须走 dialect adapter，不能直接把 SQL 塞进 PG 的解析器。原因有三：

1. TSQL 语法 PG 解析不了（`IDENTITY(1,1)`、`[dbo].[t1]` 的方括号标识符）。
2. 订阅端要维护 SQL Server 兼容元数据（`sys.objects` / `sys.tables` / `sys.columns` / `object_id` / schema mapping），这一步是 Babelfish 内部做的。
3. apply worker 进程**没有客户端连接**，没有 TSQL 会话上下文。

因此设计上禁止直接调用 PG 的通用执行入口：

```c
// 禁止
SPI_execute(sql);
```

```c
// 禁止
ProcessUtility(sql);
```

```c
// 禁止
raw_parser(sql);
```

直接进入 PostgreSQL Parser。

正确路径是走 Babelfish 自己的 parse + utility 链路：

```
DDL SQL
      ↓
babelfishpg_tsql_raw_parser()
      ↓
tsql_parse_tree
      ↓
Babelfish Analyzer
      ↓
TSQL Utility Node
      ↓
Babelfish Utility Hook
      ↓
standard_ProcessUtility()
```

PG 方言的 replay 则简单得多，PG 的解析器天生就有对应上下文。

CREATE TABLE 的完整路径：

```
DDL Message
      ↓
Babelfish Adapter
      ↓
babelfishpg_tsql_raw_parser
      ↓
CreateStmt(TSQL)
      ↓
Babelfish Catalog Update
      ↓
PG Catalog Update
```

ALTER TABLE 与 DROP TABLE 同理，差别只在中间的语法树节点是 `AlterTableStmt` 还是 `DropStmt`。

## 3.5 框架接口

数据库模式定义：

```c
typedef enum ReplayDialect {
    REPLAY_DIALECT_PG = 0,
    REPLAY_DIALECT_TSQL,
    REPLAY_DIALECT_ORACLE,
    REPLAY_DIALECT_MYSQL,
    REPLAY_DIALECT_DB2,
    REPLAY_DIALECT_MAX
} ReplayDialect;
```

Adapter 接口：

```c
typedef struct DDLReplayAdapter
{
    const char *name;

    bool (*replay_ddl)
    (
        ReplayExecContext *ctx,
        LogicalRepDDL *ddlmsg
    );

} DDLReplayAdapter;
```

注册：

```c
RegisterDDLReplayAdapter(
        REPLAY_DIALECT_TSQL,
        &babelfish_adapter);
```

Replay 入口：

```c
bool
bbf_replay_ddl(
        ReplayExecContext *ctx,
        LogicalRepDDL *ddlmsg);
```

执行流程：

```
bbf_replay_ddl()
       ↓
bbf_context_init()
       ↓
bbf_context_activate()
       ↓
bbf_parse_and_replay()
       ↓
bbf_context_deactivate()
```

Context 结构：

```c
typedef struct BabelfishExecContext
{
    bool        is_bbf_context;

    char       *database_name;

    char       *schema_name;

    Oid         user_oid;

    bool        tsql_mode;
} BabelfishExecContext;
```

初始化时恢复：

```
Current Database
Current User
Search Path
Database Mapping
```

激活时进入：

```
TSQL Semantic Context
```

## 3.6 DDL 消息的设计

新增消息类型：

```c
LOGICAL_REP_MSG_DDL
```

消息结构：

```c
typedef struct LogicalRepDDL
{
    char       *ddl_sql;

    char       *dbname;

    char       *schema_name;

    char       *owner_name;

    XLogRecPtr commit_lsn;
} LogicalRepDDL;
```

DDL 分发：

```c
switch(msgtype)
{
    case LOGICAL_REP_MSG_DDL:

        ddl_adapter->replay_ddl(
                ctx,
                ddlmsg);

        break;
}
```

## 3.7 Catalog 一致性维护

Replay 过程中自动维护：

```
sys.objects
sys.tables
sys.columns
sys.indexes
```

以及：

```
object_id
database mapping
schema mapping
```

无需额外同步逻辑。

# 4. 重放的三条硬要求

DDL 不是 DML。重放 DDL 要同时满足三个条件，缺一个就会出事。

## 4.1 幂等：对象已存在怎么办

PG 自己在建表时**不幂等**。`heap_create_with_catalog()` 先查一遍，发现已存在就直接报错：

```sql
-- 订阅端
CREATE TABLE t(id int primary key);
CREATE TABLE t(id int primary key);
```

```
ERROR:  relation "t" already exists
```

对应的 SQLSTATE 是 `42P07`（`ERRCODE_DUPLICATE_TABLE`，源码在 `src/backend/catalog/heap.c:heap_create_with_catalog`）。

所以「已存在 → 跳过」这层判定**必须由 replay 框架自己做**。三条路：

- **路线 A：先查存在性。** 要为每种 DDL 写一遍存在性判定，漏一种就有洞。
- **路线 B：捕获错误码。** 把 PG 抛的 `42P07` 翻译成「已存在 → 跳过」。判定外包给 PG 自己，覆盖面最好。
- **路线 C：传目标状态。** 传「表长这样」而不是「建这张表」，订阅端做 schema diff。复杂度高一个数量级。

**推荐路线 B**，但有个前提：**整条 DDL 必须在订阅端的一个事务里执行**。逐语句提交的话，第 3 条语句失败时前 2 条已经生效，重试就会撞上「已存在」，跳过又可能留下不一致的结构。

还要注意：**「已存在 → 跳过」不等于幂等**。真正的幂等要求「执行两次的结果 = 执行一次的结果」。只要第一次执行中途失败、留下半成品，「跳过」就会把错误结构永久留下。

SQL Server 模式在这条上更难：TSQL 的 `CREATE TABLE` 与 PG 的 `CREATE TABLE` 语义不同（`IDENTITY(1,1)` 要落到序列上），对象名还带 `[dbo].[t1]` 这种方括号标识符。

订阅端「查存在性」查的是 PG catalog，而源端的语义对象在 Babelfish 的兼容层里——**两边「存在」的判定口径不一致，是幂等最容易漏的地方**。

## 4.2 顺序：建表必须在插数据之前

源端一个事务里：

```sql
BEGIN TRAN

CREATE TABLE t1

ALTER TABLE t1 ADD c1

COMMIT
```

订阅端必须先建表、再加列、再处理后续 DML。顺序错了，`INSERT` 会因为列不存在而失败。

PG 18 的 `ReorderBuffer` 负责这件事——它把所有 change 按 LSN 多路归并排序，遍历时用断言把顺序钉死：

```c
// src/backend/replication/logical/reorderbuffer.c:2291-2296
			/*
			 * Enforce correct ordering of changes, merged from multiple
			 * subtransactions. The changes may have the same LSN due to
			 * MULTI_INSERT xlog records.
			 */
			Assert(prev_lsn == InvalidXLogRecPtr || prev_lsn <= change->lsn);
```

**对框架的含义**：只要 DDL 消息以 `REORDER_BUFFER_CHANGE_MESSAGE` 的形式进 ReorderBuffer，它就自动获得和 DML 一样的 LSN 序保证。**框架不需要自己实现排序**——这是不要重复造轮子的关键收益。

跨事务的依赖顺序（`CREATE INDEX` 依赖表、`ADD CONSTRAINT` 依赖列）同理：源端按提交顺序产生，订阅端保序重放就自然满足。

**前提**：DDL 必须走 ReorderBuffer。如果绕开它自己搞一套队列，顺序保证就没了。

## 4.3 事务边界：DDL 不能在事务中间被看到

三条边界要同时成立。

**源端**：DDL 消息必须用**事务性**逻辑消息。`transactional = true` 时 `LogLogicalMessage()` 强制分配 xid（`src/backend/replication/logical/message.c:LogLogicalMessage`），消息随事务提交或回滚。

**非事务性消息是陷阱**。`pgoutput_message()` 对非事务性消息单独处理，它不带 BEGIN/COMMIT 包裹：

```c
// src/backend/replication/pgoutput/pgoutput.c:1739-1749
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

它在订阅端是「裸奔」的，apply worker 收到就执行，失败时连回滚的机会都没有。

**订阅端**：apply worker 在自己的事务里重放，整批 change 应用完才提交：

```c
// src/backend/replication/logical/worker.c:2301-2310
		replorigin_session_origin_lsn = commit_data->end_lsn;
		replorigin_session_origin_timestamp = commit_data->committime;

		CommitTransactionCommand();

		if (IsTransactionBlock())
		{
			EndTransactionBlock(false);
			CommitTransactionCommand();
		}
```

事务在 `apply_handle_commit_internal()`（`src/backend/replication/logical/worker.c:apply_handle_commit_internal`）里提交。所以 DDL 与同一事务里的 DML **一起提交、一起回滚**。

通道二在这条上天然占优：队列表的 INSERT 就是 apply 事务里的一条 DML，触发器里的 DDL 在同一个事务里，不存在「消息先到、事务后到」的问题。

# 5. 为什么原生 apply worker 不够用

这是整篇最关键的技术点。

## 5.1 apply worker 认识的消息就那几类

`apply_dispatch()`（`src/backend/replication/logical/worker.c:apply_dispatch`）是订阅端的消息分发表：

```c
// src/backend/replication/logical/worker.c:3429-3464
		case LOGICAL_REP_MSG_INSERT:
			apply_handle_insert(s);
			break;

		case LOGICAL_REP_MSG_UPDATE:
			apply_handle_update(s);
			break;

		case LOGICAL_REP_MSG_DELETE:
			apply_handle_delete(s);
			break;

		case LOGICAL_REP_MSG_TRUNCATE:
			apply_handle_truncate(s);
			break;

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

**看最后那个 case**：通用逻辑消息 `LOGICAL_REP_MSG_MESSAGE` 进来之后直接 `break`，什么都不做。

源码注释说得很清楚——「Logical replication does not use generic logical messages yet」。这是 PG 18 的现状，不是 bug。

所以：**就算有人把 DDL 塞进 logical message 让它走完「解码 → 输出 → 协议」这三段，标准订阅端也只会静静丢掉它。**

## 5.2 还有一道更早的关：消息根本没发出来

pgoutput 的消息回调开头就有一道门闸：

```c
// src/backend/replication/pgoutput/pgoutput.c:1726-1730
	PGOutputData *data = (PGOutputData *) ctx->output_plugin_private;
	TransactionId xid = InvalidTransactionId;

	if (!data->messages)
		return;
```

`data->messages` 默认是 false（`src/backend/replication/pgoutput/pgoutput.c:parse_output_parameters`），要靠插件参数打开。

关键问题：**`messages` 是客户端传的插件参数，不是 publication 选项**。

`parse_output_parameters()`（`src/backend/replication/pgoutput/pgoutput.c:parse_output_parameters`）从 `ctx->output_plugin_options` 里解析，而这份参数来自订阅端在 `START_REPLICATION` 里附带的选项串。

原生订阅端附带的选项只有这几样：

```c
// src/backend/replication/libpqwalreceiver/libpqwalreceiver.c:653-678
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
```

**没有 `messages`。** `WalRcvStreamOptions`（`src/include/replication/walreceiver.h:proto_version`）里也没有 `messages` 字段：

```c
// src/include/replication/walreceiver.h:189-196
			uint32		proto_version;	/* Logical protocol version */
			List	   *publication_names;	/* String list of publications */
			bool		binary; /* Ask publisher to use binary */
			char	   *streaming_str;	/* Streaming of large transactions */
			bool		twophase;	/* Streaming of two-phase transactions at
									 * prepare time */
			char	   *origin; /* Only publish data originating from the
								 * specified origin */
```

结论：**走逻辑消息旁路这条路，原生订阅端有**两道**断点，不是一道**：

| 断点 | 位置 | 后果 |
| --- | --- | --- |
| 发布端不发 | pgoutput 的 `messages` 默认关，订阅端不传这个参数 | DDL 消息根本不在复制流里 |
| 订阅端不收 | `apply_dispatch()` 对 `LOGICAL_REP_MSG_MESSAGE` 直接 `break` | 消息到了也被丢掉 |

这意味着**订阅端必须自己实现一条完整的执行路径**，不能指望原生 apply worker。

## 5.3 输出插件接口里本来就没有 DDL

就算把上面两处补上，还有一层更根本的限制。输出插件的回调表：

```c
// src/include/replication/output_plugin.h:216-225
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
```

**没有 `ddl_cb`。** 插件能收到的只有事务边界、行变更、表截断、通用消息四类。DDL 的语义在这个接口里根本没有入口——这就是为什么所有方案都是「把 DDL 塞进 message」而不是「给插件加个 DDL 回调」。

## 5.4 SQL Server 模式额外多一道

即使 apply 端有了执行路径，SQL Server 模式还多一道：**apply worker 进程没有客户端连接**。

客户端走 TDS 端口进来时，babelfish 建立的是一条完整的 TSQL 会话——有逻辑数据库、有当前用户、有 search path。apply worker 是后台进程，一条客户端连接都没有。

所以 worker 需要在进程内**构造**一个等价的 TSQL 执行上下文。这正是 `init_context` / `cleanup_context` 两个回调存在的理由。

simple 方式只改内核里的 `sql_dialect`；full 方式还需要在 babelfish 插件里注册回调，并在插件初始化时同步初始化 sqlserver 上下文。

# 6. 依赖顺序与失败处理

## 6.1 依赖顺序

DDL 之间有依赖：索引依赖表、约束依赖列、视图依赖被引用的表。保序重放就够，但有两个细节要注意。

**第一，跨事务的依赖靠提交顺序隐式保证。** 源端 `CREATE TABLE` 在事务 1、`CREATE INDEX` 在事务 2，订阅端只要按序应用就行。但如果源端把建表和建索引放同一个事务，订阅端这一整个事务要么全成功要么全回滚。

**第二，DDL 与 DML 的相对顺序不能被并行 apply 打乱。** PG 的并行 apply worker 会接管大事务里的行变更，但元数据类消息必须留在 leader 上：

```c
// src/backend/replication/logical/worker.c:546-548
 * Exception: If the message being processed is LOGICAL_REP_MSG_RELATION
 * or LOGICAL_REP_MSG_TYPE, return false even if the message needs to be sent
 * to a parallel apply worker.
```

DDL 消息在语义上和 `RELATION` / `TYPE` 是同一类的——都改元数据。**框架实现时必须把 DDL 排除在并行 apply 之外**，否则 leader 和并行 worker 同时改 schema，会出现竞态。

通道二在这个点上天然安全：队列表的 INSERT 走的是普通 DML 路径，但**队列表上挂的触发器要在 leader 上执行**，否则触发器里的 DDL 会在并行 worker 里改 schema。

## 6.2 失败分类

```
Context Error
Parse Error
Analyze Error
Utility Error
Catalog Error
```

返回：

```c
REPLAY_SUCCESS
REPLAY_RETRYABLE_ERROR
REPLAY_FATAL_ERROR
```

由 Replay Framework 统一处理。

## 6.3 跳过还是中断

**默认必须中断（停下），不能跳过。**

理由很直接：跳过意味着订阅端的 schema 已经和源端不一致了，后面所有 DML 都可能落到错的列上。这类错误往往在很久之后才暴露——等到某天数据对不上时，已经很难回溯是哪条 DDL 跳错了。

三类失败的处置：

| 失败类型 | 例子 | 处置 |
| --- | --- | --- |
| 可重试 | 对象冲突、锁等待超时 | 保留 LSN，apply worker 重启后从同一位置重来 |
| 不可重试 | 权限不足、版本不兼容、方言无法解析 | 必须人工介入；跳过要留审计记录 |
| 幂等冲突 | 重试时对象已存在 | 映射成「已存在 → 跳过」，但要核对结构 |

## 6.4 重试的语义

重试语义由 PG 的复制槽机制托底：apply worker 出错时不推进 flush 位置，`store_flush_position()`（`src/backend/replication/logical/worker.c:store_flush_position`）只在成功提交时调用。重启后 worker 从上次确认的位置重放。

**这让「重试」成为幂等的前提条件**：不幂等的重放会把「已存在」变成硬错误，重试多少次都过不去。

但要注意一个细节：PG 的重试粒度是**事务**，不是**单条 DDL**。一个事务里第 3 条 DDL 失败，前 2 条也一起回滚（因为它们在同一个 apply 事务里），所以重试是干净的。

**如果框架把每条 DDL 拆成独立事务，重试就不再干净**——前 2 条已经落地，重试时它们变成了「已存在」。这正是「整条 DDL 一个事务」这条约束的来源。

## 6.5 权限

apply worker 默认以表属主身份执行（`run_as_owner = MySubscription->runasowner`）。DDL 的权限要求比 DML 高得多——`CREATE TABLE` 需要 schema 上的 CREATE 权限，`ALTER TABLE` 需要属主身份。

通道二多一层：apply 的 INSERT 路径会做 `TargetPrivilegesCheck(relinfo->ri_RelationDesc, ACL_INSERT)`（`src/backend/replication/logical/worker.c:apply_handle_insert_internal`），订阅角色需要对队列表有 INSERT 权限；触发器函数的执行权限又是另一套。

**建议**：队列表和触发器都由超级用户或专用属主创建，把 DDL 执行权限显式授给订阅角色，不要依赖默认。

# 7. 与 SQL Server 模式的差异

同合集的《sqlserver模式逻辑复制支持ddl》讲的是 SQL Server 侧的 DDL 捕获。把它和 PostgreSQL 侧的捕获点放在一起对比，运维含义完全不同。

## 7.1 SQL Server 侧：DDL 触发器

SQL Server 的 CDC（变更数据捕获）**只捕获 DML**。DDL 靠独立的数据库级 DDL 触发器补：在数据库上创建 DDL 触发器，订阅 `CREATE_TABLE` / `ALTER_TABLE` / `DROP_TABLE` / `CREATE_INDEX` 这些事件类型，触发器里用 `EVENTDATA()` 取到事件信息。

`EVENTDATA()` 返回的是 XML，包含 `CommandText`（原始语句文本）、`ObjectType`、`SchemaName`、`ObjectName` 等字段。触发器把这些信息写进一张队列表，后续由采集作业搬走。

**这个方案在 SQL Server 侧是可行的**，因为 DDL 触发器天生就在事务里执行——DDL 回滚，触发器写的队列表行也一起回滚。

## 7.2 PostgreSQL 侧：WAL 事件

PostgreSQL 这边不往业务库里挂触发器。DDL 的痕迹本来就在 WAL 里（`pg_class` / `pg_attribute` 的行变更），框架只要在 utility 钩子上把**原始 SQL 文本**捞出来，用事务性 logical message 或队列表送出去。

**不侵入业务库**是 WAL 方案最大的运维优势：不需要在生产库上创建触发器对象，不需要担心触发器被误删、被 disable、或者在备份恢复后丢失。

## 7.3 两种捕获点的运维含义

| 维度 | SQL Server（DDL 触发器） | PostgreSQL（WAL 事件） |
| --- | --- | --- |
| 捕获点位置 | 数据库里的触发器对象 | WAL 记录，不进业务库 |
| 是否新增业务对象 | 是，多一个数据库级触发器 | 否 |
| 漏网风险 | 触发器被 disable/drop 就漏 | 输出插件没部署就漏 |
| 开销落点 | 每条 DDL 一次触发器执行 + 队列表写入 | 每条 DDL 一条 WAL 记录或一行队列表 |
| 覆盖范围 | 只覆盖注册过的事件类型 | utility 钩子看到**所有** utility 命令 |
| 顺序保证 | 触发器在事务内，按事务顺序 | ReorderBuffer 的 LSN 序 |
| 回滚语义 | 队列表行随事务回滚 | 事务性消息随事务回滚 |

**两个容易踩的差异**：

第一，**PostgreSQL 侧的覆盖范围更大，所以过滤反而成了业务决策**。utility 钩子会看到 `CREATE EXTENSION` 触发的系统对象变更、内部维护命令等等。必须按命令类型过滤，否则扩展安装会被当成用户 DDL 发到订阅端。

第二，**SQL Server 侧的漏网点在触发器本身**。触发器是数据库对象，可能被误操作、可能被 `ALTER TRIGGER ... DISABLE`、可能在只读副本或灾备重建后丢失。PostgreSQL 侧的漏网点则在部署——输出插件没装、订阅没建、或者订阅端的 adapter 没注册。

# 8. 怎么验证：可复现的实验

## 验证一：确认 DDL 不在原生解码流里

```sql
-- 发布端
SELECT plugin FROM pg_create_logical_replication_slot('ddl_probe', 'test_decoding');
```

另一个会话执行 DDL：

```sql
CREATE TABLE probe_t (id int, note text);
ALTER TABLE probe_t ADD COLUMN extra int;
```

回来查：

```sql
SELECT * FROM pg_logical_slot_peek_changes('ddl_probe', NULL, NULL);
```

**预期**：能看到 `pg_class` / `pg_attribute` 的行变更，看不到任何 DDL 语句文本。这验证了「原生解码产不出 DDL」。

## 验证二：确认消息通道是通的

```sql
-- 发布端
SELECT pg_logical_emit_message(true, 'ddl', 'CREATE TABLE probe_t (id int)');
SELECT * FROM pg_logical_slot_peek_changes('ddl_probe', NULL, NULL);
```

**预期**：能看到这条消息。对照验证一就说明：**通道是通的，缺的是 DDL 的语义化和 apply 端的支持。**

## 验证三：确认 apply 端确实丢弃 message

```sql
-- 发布端
SELECT pg_logical_emit_message(true, 'ddl', 'hello');
```

```sql
-- 订阅端
SELECT * FROM pg_stat_subscription;
```

**预期**：订阅端没有任何变化，消息被静静丢掉。

## 验证四：确认事务性消息的提交边界

```sql
-- 发布端
BEGIN;
SELECT pg_logical_emit_message(true, 'ddl', 'ALTER TABLE probe_t ADD COLUMN x int');
ROLLBACK;
```

```bash
pg_recvlogical -d pubsrc -S ddl_probe --start -f - --no-loop
```

**预期**：看不到这条消息——它随事务回滚从 WAL 里消失了。把 `ROLLBACK` 换成 `COMMIT`，消息就会出现，且带 BEGIN/COMMIT 包裹。

## 验证五：确认对象已存在的错误码

```sql
-- 订阅端
CREATE TABLE t(id int primary key);
CREATE TABLE t(id int primary key);
```

**预期报错**：

```
ERROR:  relation "t" already exists
```

SQLSTATE `42P07`。这验证了「捕获错误码做幂等」这条路依赖的契约存在。

## 验证六：确认 apply 路径确实会触发 BEFORE ROW INSERT 触发器

这是通道二能不能成立的关键，值得单独验：

```sql
-- 订阅端
CREATE TABLE ddl_probe_queue(id bigserial primary key, ddl_text text);

CREATE FUNCTION ddl_probe_exec() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    EXECUTE NEW.ddl_text;
    RETURN NULL;
END $$;

CREATE TRIGGER trg_ddl_probe
  BEFORE INSERT ON ddl_probe_queue
  FOR EACH ROW EXECUTE FUNCTION ddl_probe_exec();
```

```sql
-- 发布端
INSERT INTO ddl_probe_queue(ddl_text) VALUES ('CREATE TABLE t_probe(id int)');
```

**预期**：订阅端上 `t_probe` 被建出来，而 `ddl_probe_queue` 里**没有**留下那一行（触发器返回 NULL 抑制了插入）。

如果订阅端什么都没发生，说明队列表没进 publication、订阅角色没有 INSERT 权限，或者触发器没建在订阅端。

# 9. 取舍与代价

把两条路线摆在一起：

| 维度 | 通道一：逻辑消息旁路 | 通道二：落表成 DML |
| --- | --- | --- |
| 订阅端改动 | apply 分发表 + START_REPLICATION 参数 + 并行 apply 排除 | 队列表 + 触发器 |
| 协议改动 | 不改协议，改的是订阅端行为 | 不改 |
| 可观测性 | 弱，只能抓包 | 强，队列表可查可补 |
| 补发/重放 | 难 | 容易（队列表重放） |
| 队列表膨胀 | 无 | 有，需要清理策略 |
| 消息长度 | 受 logical message 帧限制 | 受队列表列宽限制 |
| 事务原子性 | 事务性消息保证 | 天然在同一 apply 事务 |
| DDL 与 DML 同事务 | 需要 LSN 序正确 | 需要 LSN 序正确 |

**更推荐通道二**，理由有三条：

**第一，对内核的侵入小得多。** 通道二不需要动 apply 分发表，也不需要动 `START_REPLICATION` 的选项拼装。

**第二，可观测性和可补发。** 队列表是一张普通的表——「这条 DDL 发出去了吗」「订阅端卡在哪一条」都是一条 SELECT 的事。消息旁路什么都查不到。

**第三，事务原子性是白送的。** 队列表的 INSERT 本身就是 apply 事务里的一条 DML，触发器里的 DDL 与它在同一个事务里。

通道一的代价集中在两点：订阅端必须自己实现完整的执行路径（apply 分发 + 参数 + 并行排除三处改动），而且出问题时没有抓手。

## 涉及模块

PostgreSQL Core 需要新增：

```
logicalddl.c
logicalddl.h
replay_framework.c
replay_framework.h
replay_adapter.c
replay_adapter.h
```

Babelfish 需要新增：

```
bbf_context.c
bbf_context.h
bbf_adapter.c
bbf_adapter.h
bbf_replay.c
bbf_replay.h
```

以及修改：

```
hooks.c
session.c
pl_handler.c
parser_entry.c
```

## 预期收益

1. 完整复用Babelfish Parser。
2. 完整保持TSQL语义。
3. 自动维护sys Catalog。
4. 不依赖TDS连接。
5. 不修改现有DML复制路径。
6. PostgreSQL Core不依赖Babelfish。
7. 为未来Oracle/MySQL Adapter提供统一Replay Framework。

# 10. 坑与校验清单

1. **别以为 `LOGICAL_REP_MSG_MESSAGE` 能直接用。** apply worker 直接 break（`src/backend/replication/logical/worker.c:apply_dispatch`）。

   **而且发布端默认也不发**（`messages` 默认关，`src/backend/replication/pgoutput/pgoutput.c:pgoutput_message`）。**两道断点都要补。**

2. **别用非事务性消息传 DDL。** 非事务性消息没有 BEGIN/COMMIT 包裹，在订阅端脱离事务上下文，失败时无法回滚。

3. **别把 DDL 交给并行 apply worker。** DDL 改元数据，必须和 `LOGICAL_REP_MSG_RELATION` 一样留在 leader 上。

4. **别逐语句提交。** 多条 DDL 里第 3 条失败时前 2 条已生效，重试会撞上「已存在」。整条 DDL 必须在一个事务里。

5. **别把「已存在 → 跳过」当成幂等。** 只有在「第一次一定成功」的前提下才成立。

6. **别忘了过滤。** utility 钩子看到的是**所有** utility 命令，包括 `CREATE EXTENSION` 触发的系统对象变更。必须按命令类型过滤。

7. **注意 origin 过滤。** pgoutput 的 origin 过滤会丢掉来自特定 origin 的变更（`src/backend/replication/pgoutput/pgoutput.c:pgoutput_origin_filter`）。如果 DDL 复制链路本身走 origin 机制，DDL 消息也可能被过滤掉。

8. **注意权限。** apply worker 默认以表的属主身份执行，DDL 需要的权限比 DML 高。队列表的 INSERT 权限、触发器函数的执行权限都要显式配。

9. **校验清单**：

```sql
-- 1. 确认槽在正常推进（源库）
SELECT slot_name, active, confirmed_flush_lsn FROM pg_replication_slots;

-- 2. 确认订阅端没有报错停住（订阅端）
SELECT s.subname, r.srsubstate, r.srsublsn FROM pg_subscription_rel r JOIN pg_subscription s ON s.oid=r.srsubid;
SELECT * FROM pg_stat_subscription;

-- 3. 确认队列里没有积压（订阅端，通道二）
SELECT count(*), min(id), max(id) FROM ddl_probe_queue;

-- 4. 确认两端 schema 一致（两端各跑）
SELECT column_name, data_type, is_nullable, column_default
FROM information_schema.columns
WHERE table_name = 't' ORDER BY ordinal_position;
```

**第 3 步最关键**：DDL replay 失败后的行为，决定了「不一致」是立刻暴露还是静默积累。静默积累的代价极高——表结构错位之后，所有后续 DML 都可能写进错的列，而且要等到某天数据对不上才发现。

# 11. 小结

中间层的三个关键结论：

**第一，DDL replay 框架的形态是「utility 钩子捕获 + 事务性传输 + 方言 adapter 重放」。** 捕获点在源库后端执行 DDL 的那一侧，传输靠事务性 logical message 或队列表，重放靠按方言分派的 adapter。

**第二，三条硬要求里，幂等最容易做错。** 「已存在 → 跳过」只是不报错；真正的幂等要求整条 DDL 在订阅端是一个事务，而且要求源端回滚时 DDL 记录一起消失。

**第三，原生 apply worker 接不住，原因有两层。**

表层是 `apply_dispatch()` 对 `LOGICAL_REP_MSG_MESSAGE` 直接 break（`src/backend/replication/logical/worker.c:apply_dispatch`），而且发布端默认压根不发（`messages` 默认关、`pgoutput.c:pgoutput_message`）。

深层是输出插件的回调表里没有 DDL 入口（`src/include/replication/output_plugin.h:OutputPluginCallbacks`）。

所以走逻辑消息旁路，订阅端必须自己实现一条执行路径；而走落表成 DML，原生 apply 的插入路径就能承接，DDL 由订阅端队列表上的 BEFORE ROW INSERT 触发器执行（`src/backend/executor/execReplication.c:ExecSimpleRelationInsert`）。

**最后一个容易被低估的点**：SQL Server 模式的额外困难不在 DDL 本身，而在**上下文**。apply worker 没有客户端连接，必须在进程内构造一个等价的 TSQL 会话上下文——这才是 `init_context` / `cleanup_context` 存在的理由，也是 simple 与 full 两种实现的分水岭。
