---
description: "PostgreSQL 原生 logical decoding 解不出 DDL，因为 output plugin 回调里没有 DDL 这一类；本文讲清底层能力为什么够不着 DDL，以及 pglogical、PolarDB、openGauss 各自怎么绕过去、代价是什么。"
---

# 逻辑解码：输出插件够不着 DDL

逻辑解码需要源端数据库把DDL转换成某一种格式存储，可以是某种数据库语法格式的sql或者其他格式的文本文件，比如json。

而对于目标端数据库，不管是我们的数据库还是其他的数据库，我们都需要提供一种能把源端存储格式转换为标准sql的方式。

这个时候就需要将DDL转换为目标数据库的sql语法格式。

本文回答一个问题：**PostgreSQL 的 logical decoding 到底能不能把 DDL 解出来？** 并讲清底层能力为什么够不着 DDL、社区与商业方案各自怎么绕、代价分别是什么。

本文针对 PostgreSQL 18.x（源码 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）回答一个问题：**PostgreSQL 的 logical decoding 能不能把 DDL 解出来？**

结论先给：不能。原生 pgoutput 的解码输出里没有 DDL 这一类 change。但底层能力是有的，问题出在「解码器的 change 类型集合」和「订阅端的 apply 路径」这两处，不是出在 WAL 上。

## postgresql

postgresql逻辑复制原生不支持DDL，其逻辑复制流程如下：

```shell
WAL → logical decoding → output plugin → subscriber
```
WAL记录的是存储操作，并不是原始的SQL。

```shell
heap_insert
heap_update
heap_delete
```
```shell
INSERT INTO t ...
ALTER TABLE ...
```
逻辑解码的时候只会解析如下内容：

```shell
Relation OID
tuple data
```
最后通过系统 catalog 解析表结构。

在postgresql中，DDL 并不会进入 logical replication stream。postgreSQL 的逻辑复制要求：publisher 和 subscriber 必须 schema 完全一致。

postgresql的主要实现方式是pglogical。

### 为什么原生不行：三层证据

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

看清楚：**没有 `ddl_cb`**。插件能收到的东西只有事务边界（begin/commit）、行变更（change）、表截断（truncate）、通用消息（message）。DDL 在这个接口里根本没有对应的入口。

**第二层：change 的 action 枚举里也没有 DDL。** ReorderBuffer 里排队的 change 用 `ReorderBufferChangeType` 标注类型，枚举定义在 `src/include/replication/reorderbuffer.h:55`，其中 message 那一位是 `REORDER_BUFFER_CHANGE_MESSAGE`。

整个枚举里没有任何一项表示「DDL」。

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

**直接 break，不执行任何东西。** 所以就算有人把 DDL 塞进 logical message 让它走完「解码 → 输出 → 协议」这三段，标准订阅端也只会静静丢掉它。

这三条合起来解释了「为什么原生不行」的完整机制：**DDL 既没有 change 类型、也没有插件回调、也没有 apply 分支。**

### 那底层能力到底有没有

有，而且分三层。搞清这三层，就知道各种第三方方案是从哪一层下手的。

**第一层：WAL 里其实有 DDL 的痕迹。** 一条 `ALTER TABLE t ADD COLUMN c int` 在 WAL 里表现为：对 `pg_class`、`pg_attribute` 等系统表的 heap 变更多条记录，加上事务提交记录。

这意味着**解码器其实「看到了」这次 DDL**——它看到的是「系统表的行被改了」，而不是「一条 ALTER TABLE」。DDL 在 WAL 里没有独立的记录类型，只有它造成的后果。

**第二层：解码器确实会把系统表的变更解出来。** `DecodeInsert()`（`src/backend/replication/logical/decode.c:901`）这类函数对所有 heap 记录一视同仁，不区分用户表和系统表。系统表的行变更会照常进 ReorderBuffer。

**第三层：pgoutput 在输出时把系统表过滤掉了。** `pgoutput_change()`（`src/backend/replication/pgoutput/pgoutput.c:1482`）第一件事就是：

```c
// src/backend/replication/pgoutput/pgoutput.c:1496-1497
	if (!is_publishable_relation(relation))
		return;
```

`is_publishable_relation()`（`src/backend/catalog/pg_publication.c:148`）的判定条件是：必须是普通表（`relkind` 是普通关系或分区表）、持久化、且 `relid >= FirstNormalObjectId`（即不是系统表）。

**所以「DDL 不在复制流里」这件事有两层不同的原因**，必须分开讲：

| 现象 | 真正的原因 | 层次 |
| --- | --- | --- |
| 系统表的行变更被丢弃 | pgoutput 按 `is_publishable_relation` 过滤 | 输出插件的**策略**选择 |
| DDL 的**语义**（这条语句干了什么）从未出现 | change 类型里没有 DDL，插件回调里没有 `ddl_cb` | 解码器的**接口**限制 |

第一层是可以改的（自己写插件不过滤就完了），第二层是改不动的（要改核心接口）。**所有第三方方案本质上都是在绕开第二层。**

绕法有三条：

1. **把 DDL 变成 catalog 变更的语义化重放**：订阅端收到「pg_attribute 变了」，反推出「加了列 c int」，自己拼出 DDL 执行。难点在于从 catalog 差异反推原始 DDL 语义（默认值、约束、索引、函数体……），几乎不可能做全。
2. **把 DDL 编成 logical message 传过去**：解码侧主动把 DDL 文本塞进 message。难点在 apply 端——`LOGICAL_REP_MSG_MESSAGE` 被 break 掉了，得改订阅端或换插件。
3. **在源端就用 event trigger 把 DDL 捕获下来，走另一条通道**：不依赖 logical decoding 的 DML 能力，另建一条「DDL 队列」。

### logical message：唯一现成的「任意文本通道」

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

注意几个关键点：

- **它有独立的 WAL 记录类型**。`RM_LOGICALMSG_ID` 在 rmgr 列表里排最后一位，定义在 `src/include/access/rmgrlist.h:49`。这跟前面说的「DDL 在 WAL 里没有独立记录类型」形成对照：message 有，DDL 没有。
- **`transactional` 参数决定它跟不跟事务绑定**。`true` 表示这条 message 属于当前事务，会随事务一起提交/回滚——这正是 DDL 需要的语义（DDL 失败要能回滚）。
- **它带 origin 标记**（`XLogSetRecordFlags(XLOG_INCLUDE_ORIGIN)`），所以能被 origin 过滤正确处理，避免双向复制时把对端发来的 DDL 再发回去。

这条链路在 PG 18 里是完整通的：

```
LogLogicalMessage()  →  XLogInsert(RM_LOGICALMSG_ID, XLOG_LOGICAL_MESSAGE)
  →  logicalmsg_decode()            (src/backend/replication/logical/decode.c:586)
  →  ReorderBufferQueueMessage()    (src/backend/replication/logical/reorderbuffer.c:874)
  →  change->action = REORDER_BUFFER_CHANGE_MESSAGE
  →  pgoutput_message()             (src/backend/replication/pgoutput/pgoutput.c:1722)
  →  logicalrep_write_message()     (src/backend/replication/logical/proto.c:640)
  →  LOGICAL_REP_MSG_MESSAGE = 'M'  (src/include/replication/logicalproto.h:68)
  →  apply_dispatch() → break       (src/backend/replication/logical/worker.c:3457) ← 断在这里
```

**链路上只有最后一环是断的。** 这是理解所有第三方方案的最短路径。

还有一个细节：pgoutput 默认**不发** message。`pgoutput_message()` 开头就有 `if (!data->messages) return;`。

而 `messages` 是 pgoutput 的一个选项，默认 false，在 `parse_output_parameters()`（`src/backend/replication/pgoutput/pgoutput.c:290`）里解析。用 `pgoutput` 插件时需要显式传 `messages` 才会发。

### 校验：怎么确认 DDL 真的没进复制流

这是最直接的验证方式——用 test_decoding 插件看解码器眼里的东西：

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

**你会看到 `pg_attribute` / `pg_class` 的行变更，但看不到任何 DDL 语句文本。** 这正是前面「第一层过滤 / 第二层接口限制」两种原因同时显形的样子。

对照实验：显式发一条 logical message，同样能在这个 slot 里看到：

```sql
SELECT pg_logical_emit_message(true, 'my_prefix', 'CREATE TABLE probe_t (...)');
SELECT * FROM pg_logical_slot_peek_changes('ddl_probe', NULL, NULL);
```

这一对比能让你亲手确认：**通道是通的，缺的是 DDL 的语义化和 apply 端的支持。**

再往下一层验证 apply 端确实丢弃 message：

```sql
-- 订阅端
SELECT * FROM pg_stat_subscription;
```

建一个订阅，用 `pgoutput` 插件并带上 `messages` 选项，然后跑一次 `pg_logical_emit_message`。发布端的 slot 能 peek 到，订阅端的 `pg_stat_subscription` 不会有任何变化。

### 主要函数

把上面这条链路上每个环节的函数名汇总一遍，方便对照源码定位。

#### decode

```
ProcessUtilitySlow                        ← 捕获 DDL（执行入口）
EventTriggerDDLCommandEnd                 ← 捕获 DDL（事件触发）
pg_event_trigger_ddl_commands             ← 取 DDL 的结构化信息
pg_logical_emit_message_text(PG_FUNCTION_ARGS)
pg_logical_emit_message_bytea             ← 写 WAL
LogLogicalMessage                         ← 写 WAL（底层）
```

`LogLogicalMessage` 的 PG 18 实现已经在上面「logical message」一节完整贴过（`src/backend/replication/logical/message.c:42-81`）。

相比 PG 15 的写法，PG 18 多了一个 `flush` 参数（用于非事务 message 要求立即落盘），`XLogRegisterData()` 的参数也改成了 `const void *`。

rmgr 定义那一行同样可以核：

```c
// src/include/access/rmgrlist.h:49-49
PG_RMGR(RM_LOGICALMSG_ID, "LogicalMessage", logicalmsg_redo, logicalmsg_desc, logicalmsg_identify, NULL, NULL, NULL, logicalmsg_decode)
```

（原文写的是 `..., logicalmsg_decode, NULL, NULL, NULL)`，PG 18 的 `PG_RMGR` 宏只有 9 个参数位，`logicalmsg_decode` 是最后一个，见 `src/include/access/rmgrlist.h:49`。）

DDL 的类型标记是 `XLOG_LOGICAL_MESSAGE`，定义在 `src/include/replication/message.h:37`。

解码侧的函数链：

```
LogicalDecodingProcessRecord              ← WAL 记录分派
logicalmsg_decode                         ← 解析 XLOG_LOGICAL_MESSAGE
ReorderBufferQueueMessage                 ← 入队
action类型 REORDER_BUFFER_CHANGE_MESSAGE
pgoutput_change                           ← 行变更输出
pgoutput_message                          ← 消息输出
```

对应锚点：`src/backend/replication/logical/decode.c:88`、`src/backend/replication/logical/decode.c:586`、`src/backend/replication/logical/reorderbuffer.c:874`、`src/include/replication/reorderbuffer.h:55`。

另两个是 `src/backend/replication/pgoutput/pgoutput.c:1482` 和 `src/backend/replication/pgoutput/pgoutput.c:1722`。

#### subscriber

```
apply_dispatch                            ← 协议消息分派
LOGICAL_REP_MSG_MESSAGE = 'M'             ← 协议消息类型
```

对应锚点：`src/backend/replication/logical/worker.c:3406`、`src/include/replication/logicalproto.h:68`。

分派到 `LOGICAL_REP_MSG_MESSAGE` 之后的动作是 `break`（`src/backend/replication/logical/worker.c:3457`）——**这就是断点**。

## gaussdb

![alt text](./image.png)

## 社区与商业版怎么做的

下面三种方案里，**pglogical 和 PolarDB 没有可核的源码树**（不在本机，也不在公开的 PostgreSQL 源码树里），所以这里只做功能性描述；接口侧的锚点全部指向 PostgreSQL 自身，让「接口长什么样」是可核的。

### pglogical：把 DDL 编成 WAL message，订阅端再回放

pglogical 的做法是最直白的：把 DDL 捕获后编码成消息，随复制流发给订阅端，订阅端解码后执行。

- **捕获**：靠 event trigger（`EventTriggerDDLCommandEnd()`，`src/backend/commands/event_trigger.c:776`）拿到 DDL 的命令文本与对象信息。`pg_event_trigger_ddl_commands()` 提供结构化的命令信息（`classid` / `objid` / `command_type` / `schema_name` / `object_identity` / `command_tag`）。
- **传输**：编成 logical message，走上面那条 `LogLogicalMessage()` → `logicalmsg_decode()` → `pgoutput_message()` 的链路。也就是说，**pglogical 用的是 PG 原生的 message 通道，没有改核心代码**。
- **回放**：订阅端拿到消息后反序列化，再执行。

**取舍**：这条路优点是几乎不动 PG 核心，缺点是 DDL 的「回放语义」很难做对。

具体难点有三个：

1. **DDL 不是幂等的**。`CREATE TABLE t` 在订阅端已经存在时会失败，重放一次就报错。所以必须有幂等处理——要么先检查存在性，要么用 `IF NOT EXISTS` 改写，要么捕获异常忽略特定错误码。
2. **DDL 的依赖顺序**。`CREATE INDEX` 依赖表，`ALTER TABLE ADD CONSTRAINT` 依赖列，顺序错了就失败。跨多个事务的 DDL 序列必须保序重放。
3. **DDL 与 DML 的相对顺序**。源端 `ALTER TABLE` 和随后的 `INSERT` 在同一个事务里，重放时必须先 ALTER 后 INSERT，否则 INSERT 报错。

第 3 点是最容易出事的：pglogical 系列的方案普遍要在订阅端引入一个 **DDL replay 队列**，把 DDL 和 DML 分开处理，DDL 队列串行执行、DML 走正常 apply。

### PolarDB：扩展 logical decoding 本身

PolarDB for PostgreSQL 的做法是**扩展 PG 的 logical decoding**，让 DDL 能进入复制流，并通过 `pubddl` 参数控制复制范围。

```sql
CREATE PUBLICATION pub1
FOR ALL TABLES
WITH (pubddl='all');
```
todo：在源码中无法搜索到pubddl。

支持如下操作：

```shell
CREATE
ALTER
DROP
TRUNCATE
```
todo：是否还支持其他操作。

（原文这两处 `todo` 保留：PolarDB 的闭源扩展不在可核的源码树里，`pubddl` 的具体取值范围和操作覆盖范围无法在源码层确认。）

polardb实现流程如下：

```shell
DDL
 ↓
ProcessUtility 捕获
 ↓
LogLogicalMessage 写 WAL
 ↓
logical decoding decode message
 ↓
pgoutput 输出 message
 ↓
subscriber apply worker 执行 SQL
```

源码模块分布：

```shell
src/backend/tcop/
    utility.c                 ← 捕获DDL

src/backend/polar/
    polar_logical_ddl.c      ← DDL记录核心实现

src/backend/replication/logical/
    decode.c                 ← WAL decode
    reorderbuffer.c          ← change buffer

src/backend/replication/pgoutput/
    pgoutput.c               ← 输出DDL

src/backend/replication/logical/
    worker.c                 ← subscriber执行DDL
```
```shell
                PRIMARY

CREATE TABLE
     │
     ▼
event trigger
     │
     ▼
LogLogicalMessage
     │
     ▼
        WAL
   XLOG_LOGICAL_MESSAGE
     │
     ▼
logical decoding
     │
     ▼
pgoutput plugin
     │
     ▼
logical replication stream
     │
     ▼
           SUBSCRIBER
     │
     ▼
apply worker
     │
     ▼
SPI_execute(DDL)
```
```shell
src/backend/commands/event_trigger.c
src/backend/replication/logical/logical.c
src/backend/replication/logical/decode.c
src/backend/replication/logical/reorderbuffer.c
src/backend/replication/pgoutput/pgoutput.c
src/backend/replication/logical/worker.c
```

这里要做一个**订正**：上面这份「源码模块分布」和「实现流程」里，把 PolarDB 的实现描述成了「改 PG 原生 logical decoding」。

但从流程图和模块表能看出来，它走的其实是**和 pglogical 同一条路子**：`LogLogicalMessage` → `XLOG_LOGICAL_MESSAGE` → decode → pgoutput → subscriber apply worker 执行 SQL。

也就是说 PolarDB 这条路的关键点是**它改了订阅端的 apply worker**（最后一步是 `SPI_execute(DDL)`，而不是原生 apply worker 那个 `break`），以及**加了 `pubddl` 这个 publication 级开关**——原生 PG 没有这个开关。

**这正是取舍的关键**：改 apply worker 意味着**不再是纯 PG 逻辑复制协议**，订阅端必须装 PolarDB 的扩展才能工作。

对照一下三条路的差异：

| 方案 | 捕获方式 | 传输通道 | 订阅端 | 订阅端需装扩展 | 协议是否标准 |
| --- | --- | --- | --- | --- | --- |
| 原生 PG | — | — | 不支持 | — | — |
| pglogical | event trigger | logical message | 插件侧执行 | 是（订阅端插件） | 否 |
| PolarDB | ProcessUtility / event trigger | logical message + 扩展解码 | apply worker 执行 SQL | 是 | 否 |

**共同的代价**：都不是「纯 PostgreSQL 逻辑复制」。订阅端要么得有对应扩展，要么得用对应版本的发布端。

### openGauss：把 DDL 当作 catalog 变更来跟踪

openGauss 的内核树在本机（`/Users/growduduan/cwork/openGauss-server`，内核是 C++，路径形如 `src/gausskernel/.../xxx.cpp`），所以这一节可以给真实行号。

openGauss 的 openGauss-server 树里**没有**一套独立的「DDL replay 框架」用于逻辑复制——搜遍 `src/gausskernel/` 也没有 `ReplayDialect`、`ddl_replay` 这类符号。

但它确实做了一件跟 DDL 相关、且可核的事：**在 ReorderBuffer 里跟踪「这个事务改了 catalog」**。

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

**注意：这不是 openGauss 独有的机制，PG 18 也有。** PG 侧对应的是 `src/include/replication/reorderbuffer.h:189` 的 `rbtxn_has_catalog_changes(txn)` 宏。

PG 18 用 `txn_flags` 位 `RBTXN_HAS_CATALOG_CHANGES` 表示（见 `src/include/replication/reorderbuffer.h:172`），查询函数 `ReorderBufferXidHasCatalogChanges()` 同样在 `src/backend/replication/logical/reorderbuffer.c:3854`。

两边只是实现形式不同：PG 18 把标志塞进 `txn_flags` 位掩码，openGauss 用独立的 `bool has_catalog_changes` 字段（openGauss 自己的 `src/include/replication/reorderbuffer.h`）。**语义完全一样。**

openGauss 侧谁会设置这个标志？两处，都在解码侧：

- `src/gausskernel/storage/replication/logical/decode.cpp:828`：处理 `XLOG_HEAP_LOCK` 时——就地更新（in-place update）会改 tuple 可见性，说明事务动了 catalog。
- `src/gausskernel/storage/replication/logical/decode.cpp:1063`：事务提交时若带了 invalidation 消息——invalidations 是 catalog 变更的信号。

PG 18 的对应位置是 `src/backend/replication/logical/decode.c:301`（提交时带 invalidation）。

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

源码注释直接写着 "if it DDL"——**openGauss 确实知道「catalog 变更 ≈ DDL」这件事**，并且为它做了 time-travel 快照支持。

具体是 `ReorderBufferBuildTupleCidHash()` 建 (relfilenode, ctid) → (cmin, cmax) 映射，见 `src/gausskernel/storage/replication/logical/reorderbuffer.cpp:1208`。

**但这是「支持 DML 与 DDL 混合事务的正确解码」，不是「把 DDL 复制过去」。** 这个区别必须说清楚，否则容易误以为 openGauss 原生支持 DDL 复制。

而且 openGauss 对「DDL 与 DML 同事务」的代价是明写在代码里的警告：

```c
// src/gausskernel/storage/replication/logical/logical.cpp:1846-1848
    ereport(WARNING, (errmodule(MOD_LOGICAL_DECODE),
        errmsg("Due to DDL in the same top transaction, partial modification may be lost for "
               "<XID, FIRST_LSN, FINAL_LSN, SKIP_START_LSN> = {%s }", xidLostStartLSN.data)));
```

**「Due to DDL in the same top transaction, partial modification may be lost」**——DDL 和 DML 在同一个顶层事务里时，部分行修改可能丢失。

这条警告来自 `LogicalDecodeReportLostChanges()`（`src/gausskernel/storage/replication/logical/logical.cpp:1757`）。它的存在说明 openGauss 在 DDL 场景下的解码**是会丢数据的**——这是原生方案处理 DDL 的真实代价，不是 openGauss 特有的。

顺带说，openGauss 的解码器本身也是一样的：`LogicalDecodingProcessRecord()`（`src/gausskernel/storage/replication/logical/decode.cpp:214`）的 rmgr 分派表和 PG 一样，只处理 XLOG / XACT / STANDBY / HEAP2 / HEAP / HEAP3 / UHEAP。

**没有 DDL 那一项。** 这印证了「DDL 不在解码器的 change 类型里」是 PG 系内核的共同事实，不是 PostgreSQL 独有。

不过 openGauss 的并行解码路径里留了一个有意思的痕迹：并行 ReorderBuffer 的 change 结构体里预留了一个 `ddl_msg` 联合成员，含 `ddl_opt` / `ddl_type` / `ddl_name` 三个字段，见 `src/include/replication/parallel_reorderbuffer.h:142`。

**但在本机这棵 openGauss-server 树里，全树搜不到任何一处写这个成员的代码**——结构体留了坑，实现没有落在这个仓库里。这说明 openGauss 确实把 DDL 当成一个需要承载的概念规划进了并行解码的数据结构，只是这份实现不在这棵树中。所以这里**不给它编行号**，只如实记录「结构体有预留字段、实现不在此树」。

openGauss 侧的 DDL replay 框架设计，在本仓库另有一篇《逻辑解码DDL Replay框架设计》，讲的是适配多数据库模式（PG / TSQL / ORACLE / MYSQL / DB2）的通用 replay 框架。

用 `ReplayDialect` 枚举 + `ReplayDialectAdapter` 适配器表来做 dialect 分发。那是**设计文档**，不是本机 openGauss 源码树里能核的实现，所以这里不引行号。

### 三个方案的设计取舍汇总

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

6. **pgoutput 的 `messages` 选项默认是关的**。用 `pgoutput` 插件做 DDL 通道时，subscription 的 `origin` / `messages` 等插件参数要显式配好，否则 message 根本不会发出去（`parse_output_parameters()`，`src/backend/replication/pgoutput/pgoutput.c:290`）。

7. **DDL 重放要处理「已存在」错误**。订阅端重放 `CREATE TABLE` 时表已存在会报错并中断 apply worker。检查方式：看订阅端日志里的 apply error，以及 `pg_stat_subscription` 的 `latest_end_lsn` 是否停止推进。

8. **别指望 `pg_logical_slot_peek_changes()` 里出现 DDL**。它只会给你 catalog 的行变更。想看 DDL 原文，用 test_decoding 也不行——**DDL 原文在原生 PG 里根本不在复制流里**，只能从 `pg_event_trigger_ddl_commands()` 或服务端日志里拿。

## 小结

「PostgreSQL logical decoding 能不能解出 DDL」这个问题，答案取决于你问的是哪一层：

- **WAL 层**：DDL 的痕迹在（系统表的行变更），但没有独立的 DDL 记录类型。
- **解码层**：能解出系统表的行变更，但 change 类型集合里没有 DDL，插件回调里没有 `ddl_cb`。
- **输出层**：pgoutput 按 `is_publishable_relation` 把系统表过滤掉。
- **协议层**：logical message 通道完整可用（`LogLogicalMessage()` → `logicalmsg_decode()` → `pgoutput_message()` → `LOGICAL_REP_MSG_MESSAGE`），但默认关闭，且不承载 DDL 语义。
- **apply 层**：原生订阅端把 `LOGICAL_REP_MSG_MESSAGE` 直接 break 掉，**这是链路断点所在**。

所有第三方方案（pglogical、PolarDB）都在绕开「解码层的接口限制 + apply 层的断点」这一对问题，代价都是订阅端必须装对应扩展、协议不再是标准 PG 逻辑复制。

openGauss 的做法不同：它不复制 DDL，而是在解码侧**跟踪 catalog 变更并支持 time-travel 快照**，保证 DDL 与 DML 混合事务的解码正确性；代价是同事务内 DDL 会导致部分行修改丢失（源码里有明确警告）。

核心机制一句话：**DDL 的传输不难，难的是 DDL 的语义化与幂等重放。** 想清楚这一点，就知道该自研、该用第三方、还是干脆用迁移工具两端各跑一遍。
