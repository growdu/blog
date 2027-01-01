---
description: "SQL Server 的 CDC 只捕获 DML，DDL 靠数据库级 DDL 触发器单独抓。这篇讲清两套机制的分工、DDL 事件的形态、PostgreSQL 侧 pgoutput 的缺口、绕过去的几条路、各自的漏网之鱼，以及 DDL 必须走评审的运维结论。"
---
# sqlserver模式逻辑复制支持ddl

SQL Server 的 CDC（Change Data Capture）只捕获 DML，DDL 不在它的射程内。要在 SQL Server 模式下把 DDL 也同步过去，就得再补一套机制。

本文讲清：两套机制怎么分工、DDL 事件的形态、PostgreSQL 侧对应的缺口在哪、以及两边各自漏掉什么。

**边界。** PostgreSQL 侧本文针对 PG 18.x（源码树 `REL_18_7`），所有 `path:line` 锚点都在这棵树上当场核过。

SQL Server 侧**没有源码可核**，只做功能性描述，用到的都是产品公开的对象名与字段名：`sys.fn_ddl_event_data`、`event_data`、`event_sequence_number`、`tsql`、`post_commit_event_data`。

适用规模是「PG 内核 + babelfish 双端口」这一种形态：逻辑复制语句走 PG 端口，TSQL 语句走 1433 端口。

## 背景现状

当前数据库使用babelfish插件（bbf）来支持sqlserver模式，bbf采用双端口的设计：
即数据库在启动时会监听多个端口，一般是pg原生的端口和tsql端口，比如5432和1433.

sqlserver模式的sql就走1433端口，pg模式的sql就走5432端口。

对于ddl、dml这样的语句比较容易区分，且sqlserver模式和pg模式都有对应的语法。

但是对于一些pg内核特有的语法，sqlserver没有对应的语法，比如postgresql的逻辑复制和物理复制。

对于逻辑复制来说，连接tsql端口无法创建逻辑复制，无法识别postgresql的逻辑复制语句或者无法使用等价的tsql语句来创建逻辑复制。

对于逻辑复制来说，sqlserver模式有两种解决方法：

1.创建逻辑复制连接pg端口，创建成功后再连接tsql端口执行tsql语句；（所有逻辑复制相关的语句都走pg端口）—— 2个端口 --》不需要开发
2. 所有操作都连接tsql端口执行；-- 1 个端口 --》需要开发，tsql端口需要适配识别postgresql逻辑复制语句

### postgresql逻辑复制语句

| 类型 | SQL |
| --- | --- |
| 发布 | CREATE PUBLICATION |
| 订阅 | CREATE SUBSCRIPTION |
| 修改发布 | ALTER PUBLICATION |
| 修改订阅 | ALTER SUBSCRIPTION |
| 删除发布 | DROP PUBLICATION |
| 删除订阅 | DROP SUBSCRIPTION |
| 复制槽 | pg_create_logical_replication_slot |
| 查看复制 | pg_stat_subscription |
| 查看slot | pg_replication_slots |

若选择只使用一个端口的方式，则上述的语句都需要适配到sqlserver模式。

**主要问题就是：如何定义用户的使用方式，是使用一个端口可以完成完整的逻辑复制功能，还是两个端口（一个用于执行逻辑复制语句，另外一个用于执行ddl、dml等）。**

## sqlserver模式下支持ddl自动同步

对于逻辑复制支持ddl来说，主要涉及如下四个问题：

1. 捕获ddl；
2. ddl 插入pg_publication_sync表；
3. ddl发送到订阅端；
4. 订阅端apply ddl；

由于bbf的实现机制，前三步与原生pg模式均一致，唯一的区别主要在第4步。

（原文写的是「三个问题」，列出来的其实是四条，这里按四条更正。）

需要补一句前提：**第 1 步「捕获 ddl」在原生 PG 里并不存在** —— 原生逻辑复制压根不捕获 DDL。它能成立，是因为按《逻辑复制支持DDL需求分析》的方案，PG 侧要先补上一套自定义的 DDL 捕获机制（`ProcessUtility()` 内拦截 → 写 LogicalMessage）。

订阅端如何apply ddl又会受到前面描述的使用一个端口还是两个端口来完成完整逻辑复制的功能。

1. 使用一个端口可以完成完整的逻辑复制功能，那创建逻辑复制使用的就是tsql的端口，订阅端的连接本身就在tsql的上下文里，直接就可以执行；（适配工作量较小，只需要区分数据库模式）
2. 当使用两个端口（一个用于执行逻辑复制语句，另外一个用于执行ddl、dml等）的时候，就需要订阅端在接收到ddl后，初始化一个tsql的上下文，在worker内部调用bbf来解析执行ddl；（适配工作量较大，需要适配ddl到tsql再到pg存储引擎的流程）；

因而ddl的实现也会受限于当前sqlserver模式下对用户使用逻辑复制的预期行为（ddl同步和当前逻辑复制共用同一套端口）。

## 核心机制：两套机制的分工

SQL Server 侧有两套并行的捕获机制，它们关注的根本不是一回事。

**CDC 管数据变更。** 它靠三样东西：捕获表（capture instance，指定要监控哪张表）、捕获实例的配置、以及事务日志读取器（log reader）。读取器从事务日志里把行级变更捞出来，写进变更表。这条路只处理 INSERT / UPDATE / DELETE。

**DDL 捕获管结构变更。** 它靠的是**数据库级 DDL 触发器** —— 建在 database 作用域上的触发器，监听 DDL 事件类别。触发器把事件写进一张事件表（`event_data`），每行是一条 DDL 事件。

两套机制**共用同一张表的变更历史**，但走完全不同的路径：CDC 是「日志读取器 → 变更表」，DDL 捕获是「触发器 → 事件表」。

| 维度 | CDC（数据变更） | DDL 捕获（结构变更） |
| --- | --- | --- |
| 捕获入口 | 事务日志读取器 | 数据库级 DDL 触发器 |
| 产出物 | 变更表里的行 | `event_data` 里的事件行 |
| 覆盖范围 | INSERT / UPDATE / DELETE | DDL 事件类别 |
| 原始 SQL | 不保留 | `tsql` 字段保留 |

## DDL 事件的形态

`event_data` 里每一行是一个 DDL 事件，关键字段有这么几个。

**`event_sequence_number`** —— 事件的单调序号，同一个数据库里 DDL 事件的先后顺序靠它对齐。注意它和 CDC 变更表里的序号**不是同一个序列**，两套机制各自计数。

**`event_type`** —— 事件类型。SQL Server 按「命令_对象类型」组织，比如建表是 `CREATE_TABLE`、改表是 `ALTER_TABLE`、删表是 `DROP_TABLE`。

**`tsql`** —— 触发这次事件的原始 SQL 文本。**这是 DDL 捕获最有价值的一个字段**：有了它，订阅端不必重新解析 SQL 语义，原样回放即可。

**`post_commit_event_data`** —— 提交之后才落地的结构变更。比如某些索引操作是在事务提交之后才真正启动的，这类变更落在 `post_commit_event_data` 里，不在主事件行里。

**`event_schema` / `event_object` / `event_object_type` / `event_date`** —— 对象定位与时间戳。

验证方式就是直接查（发布端）：

```sql
-- SQL Server：读 DDL 捕获事件表
SELECT event_sequence_number, event_type,
       event_schema, event_object, event_object_type,
       tsql
FROM sys.fn_ddl_event_data(NULL, NULL, NULL, NULL, NULL, NULL, NULL);
```

`sys.fn_ddl_event_data` 的参数依次是数据库名、架构名、对象名、对象类型、事件类型、起始时间、结束时间，传 `NULL` 表示不过滤。

## 为什么 SQL Server 要这么做

根因是：**日志读取器读的是事务日志，而 DDL 在日志里的表示和 DML 不是一回事。**

DML 在日志里是页级记录 —— 某个页的某个槽位发生了什么变化。日志读取器能把这类记录还原成「行」，所以 CDC 走通了。

DDL 在日志里不是行变更，而是目录（catalog）操作的重做记录：它记录的是「系统表被怎么改了」，而不是「用户表的第几行变成了什么」。日志读取器不做目录翻译，它把日志还原出来就停了。

所以要拿到 DDL 的**原始语句文本**，只能换一个捕获点：在语句执行的那一刻，用 DDL 触发器把语句原文截下来。

这就是「两套机制」的由来 —— 不是冗余，是两个捕获点覆盖两类完全不同的日志形态。

## PostgreSQL 侧：pgoutput 只处理 DML

PG 侧在机制上完全同构：WAL 里同样没有 DDL 的原文。

最直接的证据是逻辑解码的变更类型枚举 —— 里面只有 DML、TRUNCATE 和内部用的事件，**没有任何一项表示 DDL**：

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

输出插件注册的回调也是这个形状，`pgoutput` 把 `cb->change_cb` 填成了 `pgoutput_change()`（赋值在 `pgoutput_change()`，函数定义在同文件 `src/backend/replication/pgoutput/pgoutput.c:pgoutput_change`）：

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

`pgoutput_change()` 只处理行级变更：

```c
// src/backend/replication/pgoutput/pgoutput.c:1481-1492
static void
pgoutput_change(LogicalDecodingContext *ctx, ReorderBufferTXN *txn,
				Relation relation, ReorderBufferChange *change)
{
	PGOutputData *data = (PGOutputData *) ctx->output_plugin_private;
	PGOutputTxnData *txndata = (PGOutputTxnData *) txn->output_plugin_private;
	MemoryContext old;
	RelationSyncEntry *relentry;
	TransactionId xid = InvalidTransactionId;
	Relation	ancestor = NULL;
	Relation	targetrel = relation;
	ReorderBufferChangeType action = change->action;
```

调用链也很清楚。reorder buffer 遍历事务里的变更时走 `ReorderBufferApplyChange()`（`src/backend/replication/logical/reorderbuffer.c:ReorderBufferApplyChange`），按是否流式分发：

```c
// src/backend/replication/logical/reorderbuffer.c:2072-2081
static inline void
ReorderBufferApplyChange(ReorderBuffer *rb, ReorderBufferTXN *txn,
						 Relation relation, ReorderBufferChange *change,
						 bool streaming)
{
	if (streaming)
		rb->stream_change(rb, txn, relation, change);
	else
		rb->apply_change(rb, txn, relation, change);
}
```

`rb->apply_change` 在解码上下文创建时被接到包装函数上：

```c
// src/backend/replication/logical/logical.c:316-320
	ctx->reorder->begin = begin_cb_wrapper;
	ctx->reorder->apply_change = change_cb_wrapper;
	ctx->reorder->apply_truncate = truncate_cb_wrapper;
	ctx->reorder->commit = commit_cb_wrapper;
	ctx->reorder->message = message_cb_wrapper;
```

包装函数最后调 `ctx->callbacks.change_cb(ctx, txn, relation, change)`（同文件 `src/backend/replication/logical/reorderbuffer.c:ReorderBufferCommitChild`），也就是 `pgoutput_change()`。

**结论：整条 pgoutput 链路里，没有任何一处会看到 DDL。** 这不是配置问题，是链路本身没有承载 DDL 的消息类型。

协议层的消息类型枚举也印证了这点：

```c
// src/include/replication/logicalproto.h:57-78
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
	LOGICAL_REP_MSG_BEGIN_PREPARE = 'b',
	LOGICAL_REP_MSG_PREPARE = 'P',
	LOGICAL_REP_MSG_COMMIT_PREPARED = 'K',
	LOGICAL_REP_MSG_ROLLBACK_PREPARED = 'r',
	LOGICAL_REP_MSG_STREAM_START = 'S',
	LOGICAL_REP_MSG_STREAM_STOP = 'E',
	LOGICAL_REP_MSG_STREAM_COMMIT = 'c',
	LOGICAL_REP_MSG_STREAM_ABORT = 'A',
	LOGICAL_REP_MSG_STREAM_PREPARE = 'p',
} LogicalRepMsgType;
```

`RELATION` 消息传的是**结果结构**（列名、列类型、列映射），不是 DDL 语句本身。订阅端拿到它是为了知道「接下来的行该往哪些列上放」，而不是「表被改了」。

## PG 侧绕过去的几条路

既然原生通道不承载 DDL，就只能绕。

### 路线 A：逻辑消息

PG 提供 `pg_logical_emit_message()` 把一段文本写进 WAL，走 `RM_LOGICALMSG_ID` 这条记录类型：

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

SQL 层的入口在 `src/backend/replication/logical/logicalfuncs.c:pg_logical_emit_message_bytea`：

```c
// src/backend/replication/logical/logicalfuncs.c:367-379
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

**但这条路线有个必须知道的坑：原生 apply worker 会把逻辑消息直接丢掉。**

订阅端的消息分发在 `apply_dispatch()`（`src/backend/replication/logical/worker.c:apply_dispatch`），`LOGICAL_REP_MSG_MESSAGE` 分支是空的：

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

源码注释写得很直白：逻辑复制目前不使用通用逻辑消息。所以「写 LogicalMessage → 订阅端收到 → 回放 DDL」这条链路，**在原生订阅里是断的**。要走通，得自己写 apply 侧的解码 —— 改内核，或者用独立进程消费 slot 而不是用 `CREATE SUBSCRIPTION`。

### 路线 B：落表 + 走 DML 复制

把 DDL 文本写进一张普通的表，把这张表也发布出去。订阅端按普通 DML 收到这些行，再自己解析并执行。

这条路能直接复用现成的 apply 通道，不改 apply worker。代价是 DDL 被伪装成数据行，要多走一遍「行 → 解析 → 执行」的往返，而且事务边界会变别扭 —— DDL 往往跨事务。

### 路线 C：内核里直接捕获 DDL

openGauss 选了第三条路。它的逻辑解码层给 DDL 预留了一个变更结构：

```cpp
// src/include/replication/parallel_reorderbuffer.h:141-145
        struct {
            char* ddl_opt;
            char* ddl_type;
            char* ddl_name;
        } ddl_msg;
```

用户接口上体现为发布选项 `ddl='table'` / `ddl='all'`，openGauss 自己的测试用例就是这么写的（`src/test/subscription/testcase/bugs.sh`）。

这条路代价最大（要动解码层和协议），但**不需要在两边各维护一套旁路**。

## 取舍：三条路线怎么选

| 路线 | 发布端改动 | 订阅端改动 | 主要代价 |
| --- | --- | --- | --- |
| A 逻辑消息 | 写 WAL 一条消息 | 改 apply worker 或自建消费者 | 原生订阅直接丢弃消息，必须自己接 |
| B 落表走 DML | 维护一张 DDL 表 | 解析 + 执行 DDL | DDL 被伪装成数据，事务边界别扭 |
| C 内核捕获 DDL | 改解码层 + 协议 | 改 apply worker | 改动量最大，版本升级要跟 |

**SQL Server 的做法在结构上等价于路线 B 的变体**：它不用 WAL 承载，而是用 DDL 触发器把原文落成事件行。功能上是「落表 + 读原文」的形态，成本却远低于路线 C。

## 漏网之鱼：两套机制都抓不全

这是最需要提前知道的部分。

**SQL Server 侧。** DDL 触发器只覆盖 DDL 事件类别。`TRUNCATE TABLE` 属于数据操作，不产生 DDL 事件；重命名要走系统存储过程 `sp_rename`，同样不产生 DDL 事件；存储过程和函数体的修改虽然有 `ALTER_PROCEDURE` / `ALTER_FUNCTION` 事件，但事件里只有语句原文，没有结构化 diff。

还有一条更根本的：**捕获范围由触发器的作用域决定**。建在数据库作用域上的触发器只收到作用于该数据库的事件；想抓单张表上的 DDL，得在表上建触发器。这条容易在设计时忽略。

**PG 侧。** `pgoutput` 根本不承载 DDL，所以整类都漏。

`TRUNCATE` 反而**是**复制的：发布端有 `pubtruncate` 开关（`src/include/catalog/pg_publication.h:CATALOG`），解码侧对应 `REORDER_BUFFER_CHANGE_TRUNCATE`。

对应的输出插件函数是 `pgoutput_truncate()`（`src/backend/replication/pgoutput/pgoutput.c:pgoutput_truncate`）。

所以「TRUNCATE 不进逻辑复制」不是默认结论，那是 PG 10 及更早的情况，拿旧认知做设计会错。

扩展对象（`ALTER EXTENSION`）、事件触发器函数体、权限变更（`GRANT` / `REVOKE`）都不在复制范围内。

**共性。** 两边都靠「额外一套机制」补 DDL，那就意味着**这套机制的覆盖面决定了 DDL 同步的覆盖面**。不能靠「同步了 DDL」这句话来保证两端结构一致。

## 运维含义：DDL 必须走评审

既然两边都得靠额外机制补 DDL，而额外机制必然有漏网之鱼，那 DDL 变更就只能靠评审兜底。

同一合集的《支持ddl评审相关问题》已经把这套清单落到了 PG 源码上，本文直接引用它的结论。

**评审要卡住四点。** 一是锁级别 —— `AlterTableGetLockLevel()`（`src/backend/commands/tablecmds.c:AlterTableGetLockLevel`）是唯一真相来源，会重写堆的子命令一律 `AccessExclusiveLock`。

二是重写代价 —— event trigger 的 rewrite reason 非零就意味着整表重写，钩子是 `EventTriggerTableRewrite()`，调用点在 `src/backend/commands/tablecmds.c:ATRewriteTables`。

三是跨版本的对象兼容性。四是订阅端对象已存在怎么办。

**三层拦截。** 发布端 `ProcessUtility_hook` 拦截 → 发布端 event trigger 拦截 → 订阅端规则过滤。

```c
// src/backend/tcop/utility.c:513-526
	/*
	 * We provide a function hook variable that lets loadable plugins get
	 * control when ProcessUtility is called.  Such a plugin would normally
	 * call standard_ProcessUtility().
	 */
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

钩子变量声明在 `src/backend/tcop/utility.c:ProcessUtility_hook`，调用点在同文件 `src/backend/tcop/utility.c:ProcessUtility`。

PG 侧的 event trigger 就是 SQL Server 那个「数据库级 DDL 触发器」的对位物 —— 都是语句执行期的旁路钩子，都只对 DDL 生效：

```c
// src/backend/commands/event_trigger.c:721-728
/*
 * Fire ddl_command_start triggers.
 */
void
EventTriggerDDLCommandStart(Node *parsetree)
{
	List	   *runlist;
	EventTriggerData trigdata;
```

调用点在 `ProcessUtilitySlow()`（命令开始）和 `src/backend/tcop/utility.c:ProcessUtilitySlow`（命令结束）。

**在 SQL Server 模式下还要多一道。** DDL 同步的实现方式取决于「一个端口还是两个端口」这个产品决策（见上文「sqlserver模式下支持ddl自动同步」）。一个端口时，订阅端本来就在 TSQL 上下文里，DDL 可以直接执行；两个端口时，订阅端要自己初始化 TSQL 上下文、调 bbf 解析执行 —— 适配量和出错面都大得多。

**所以评审清单要多一条：这条 DDL 在两个端口的方案下，分别怎么落到订阅端。** 这一条不解决，DDL 同步就是「发布端看起来成功了，订阅端没动」。

## 怎么验证

**验证 PG 侧确实不复制 DDL。** 开一个 `test_decoding` 槽，看输出：

```sql
-- PG：建解码槽
SELECT pg_create_logical_replication_slot('ddl_check', 'test_decoding');

-- 制造一次 DDL + 一次 DML
CREATE TABLE t_probe (id int primary key);
INSERT INTO t_probe VALUES (1);
```

```sql
-- PG：读变更流
SELECT * FROM pg_logical_slot_get_changes('ddl_check', NULL, NULL);
```

输出里只有 `INSERT` 那条事务，**`CREATE TABLE` 完全不出现**。

`test_decoding` 的变更回调在 `contrib/test_decoding/test_decoding.c:pg_decode_change`（`pg_decode_change()`），与 `pgoutput_change()` 同源。

读变更流的函数是 `pg_logical_slot_get_changes()`（`src/backend/replication/logical/logicalfuncs.c:pg_logical_slot_get_changes`）。

**验证 SQL Server 侧的 DDL 捕获。** 在发布端建一张表，然后查事件表：

```sql
-- SQL Server：确认 DDL 事件被记下来了
SELECT event_sequence_number, event_type, tsql
FROM sys.fn_ddl_event_data(NULL, NULL, NULL, NULL, NULL, NULL, NULL)
ORDER BY event_sequence_number DESC;
```

能看到那条 `CREATE TABLE` 的原文。再执行一次 `TRUNCATE TABLE`，事件表里**不会有新行** —— 这就是漏网之鱼的具体表现。重命名也要单独验一次，因为 `sp_rename` 走的是另一条路。

**验证 PG 侧旁路的两个前提。** 一是 `pg_logical_emit_message()` 确实写进了 WAL：`SELECT pg_logical_emit_message(true, 'ddl', 'CREATE TABLE t_x (id int)')` 返回一个 LSN。

二是这条消息到了订阅端也不会被执行 —— 因为 `apply_dispatch()` 的 `LOGICAL_REP_MSG_MESSAGE` 分支是空的。

**验证 DDL 同步的端到端结果。** 别只看发布端成功。查订阅端：

```sql
-- 订阅端：看 worker 停在哪
SELECT subname, worker_type, received_lsn, latest_end_lsn
FROM pg_stat_subscription;
```

两端结构比对用 `information_schema` 对比列清单，是最省事的做法。

## 小结

SQL Server 的 DDL 同步靠的是**两套并行的捕获机制**：CDC 走事务日志读取器管 DML，DDL 捕获走数据库级 DDL 触发器管结构变更，两者共用变更历史但路径不同。

之所以要分两套，根因是**日志读取器读的是事务日志，而 DDL 在日志里的表示不是行变更**，还原不出原始语句，只能在语句执行期另开一个捕获点截原文。

PG 侧在结构上完全同构：`pgoutput` 的整条链路里没有任何一处承载 DDL —— `ReorderBufferChangeType` 枚举、协议消息类型枚举、`pgoutput_change()`、`apply_dispatch()` 四处互相印证。

绕过去的办法有三条：逻辑消息（原生订阅会丢弃）、落表走 DML、内核直接捕获（openGauss 的路子）。SQL Server 的做法在结构上属于第二种。

**运维上真正的结论只有一条：两套机制都有漏网之鱼，所以 DDL 变更必须走评审。** 评审清单用同合集《支持ddl评审相关问题》那套 —— 锁级别、重写代价、跨版本兼容、订阅端对象已存在 —— 再加一条 SQL Server 模式特有的：这条 DDL 在一个端口 / 两个端口的方案下分别怎么落到订阅端。
