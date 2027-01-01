---
description: "逻辑解码的 DDL 回放框架设计：一条 DDL 从源库执行到订阅端重放，ReorderBuffer 如何保证事务内 DDL 与 DML 的顺序、事务提交边界、对象已存在的幂等处理，以及失败重试的语义。"
---
# DDL 同步：Replay 框架设计

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：DDL 回放框架的接口划分（ReplayDialect / ReplayExecContext / ReplayDialectAdapter）、pg 与 sqlserver 两种 replay 上下文的实现取舍，以及框架对 PG 18 捕获、WAL 载体、解码排序、事务边界四块机制的依赖分析 | 2026-07-03 |
| growdu | 2026-12-24 复查升级至深稿基准：补框架分层、方言注册决策、解码到回放时序三张 mermaid；源码证据重排为十九处带锚代码块并全部复核——新增协议消息类型、`ReorderBufferQueueMessage` 事务分叉、`pg_parse_query` 与 `exec_simple_query` 事务粒度、leader 处理细节五处，四处次要块转为散文内联锚点（锚点保留），扩写 `messages` 选项闸门；修正 `exec_simple_query` 多语句事务粒度的错误表述；补编写人表与前后篇衔接 | 2026-12-24 |

> 本文是 L14.3「DDL 同步链路」组的设计篇：讲回放框架自己的接口怎么划，以及框架的每条设计约束落在 PG 18 的哪段源码上。组内上一篇[DDL 同步：与 DML 的时序难题](../postgresql-logical-replication-ddl-dml-ordering/index.md)分析了 feat(logical-ddl) 分支怎么把 DDL 编成事务性消息；本文往前走一步——消息到订阅端之后怎么重放。锚点句法：`src/...:行号` 均以 REL_18_7 为准。

## 1. 问题：协议里没有 DDL

PG 18 的复制协议消息类型全部列在 `LogicalRepMsgType` 里。逐个看过去：行级增删改、事务控制、流式与两阶段，没有任何一个 DDL 类型：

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

上游 pgoutput 里也没有发 DDL 的代码路径。要把一条 `CREATE TABLE` 从源库送到订阅端，框架自己得把三件事补齐：

- 顺序：同一事务里 DDL 消息和 DML 消息谁先谁后，必须与源端一致；
- 事务边界：DDL 消息不能在事务中间被订阅端看到，源端回滚了就当没发生过；
- 幂等：订阅端重放时对象可能已存在，「已存在 → 跳过」不等于「结果一致」。

本文拆解的是回放框架怎么在这三件事上落位：接口怎么划、每种方言的上下文怎么建，以及每条约束最终落在 PG 18 的哪个函数上。

**先说清边界**：`ReplayDialect` / `ReplayExecContext` / `ReplayDialectAdapter` 这套接口是本文所属项目的私有扩展，源码不在 PostgreSQL 上游，也不在 openGauss 开源树里。

我在本机核过 `openGauss-server` 整棵树，没有 `ReplayDialect` / `ReplayFrameworkInit` 这些符号，所以讲这套接口时只做功能性描述，不给行号。

框架搭在 PG 18 的哪几块积木上，可以逐行核。本文就把这几块积木钉死——框架设计的每一条约束，最终都落在 PG 的某个具体函数上。

## 2. 背景与适配动机

当前逻辑复制支持 DDL 同步功能已适配 PG 模式，整体流程如下：

1. 后端进程捕获客户端的原始 DDL 存入系统表（充当队列）；
2. 通过逻辑复制协议将 DDL 同步到订阅端；
3. 订阅端识别到 DDL 后进行 replay（用原始 DDL SQL 走 parse 再 execute 执行）。

replay 最要紧的是 apply worker 要有对应数据库模式的上下文。PG 模式的 SQL 解析引擎就是 PG，天生具有 DDL 执行上下文，直接调 `pg_parse_query` 执行即可。

sqlserver 模式不同：它用 bbf 插件实现，采用 tcp 端口区分。replay 的 apply worker 没有与后端进程的连接，当前机制构造不出完整的 sqlserver 执行上下文，需要单独适配。再往后还会有别的数据库模式要走这条路——mysql、oracle、db2 等，所以需要一个通用的 replay 框架：链路其余部分共用，「怎么建上下文、怎么执行」留给各方言实现。

## 3. 整体架构

整体分层与回放框架内部视角如下两图：源库侧捕获并编进 WAL；walsender 侧解码重组后经输出插件进复制协议；订阅端由自研 apply worker 接住，交给按方言分派的回放框架。

![整体架构](./image-13.png)

![replay 架构](./image-14.png)

```mermaid
flowchart TB
    subgraph SRC["源库 publisher"]
        HOOK["ProcessUtility_hook<br/>拿原始 DDL 文本"] --> MSG["LogLogicalMessage<br/>transactional = true 写 WAL"]
    end
    subgraph DEC["walsender 逻辑解码"]
        RB["ReorderBuffer<br/>LSN 序归并，commit 时吐出"] --> OUT["输出插件 message 回调<br/>包成 MESSAGE 协议消息"]
    end
    subgraph SUB["订阅端 subscriber"]
        AP["自研 apply worker<br/>内置 worker 忽略 MESSAGE"] --> FRAME["Replay 框架<br/>按方言取 adapter"] --> AD["init → execute → cleanup<br/>pg_parse_query 或 bbf parse"]
    end
    MSG -->|"WAL"| RB
    OUT -->|"复制协议"| AP
```

## 4. 接口定义

框架只有三个概念：数据库模式（方言）、执行上下文、方言适配器。数据库模式定义：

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

replay 上下文定义——一次回放需要的全部环境：

```c
typedef struct ReplayExecContext
{
    ReplayDialect dialect; // 数据库模式
    char *dbname; // 逻辑数据库名称
    char *search_path;
    oid user_oid;
    bool switched_user;
    UserContext ucxt;
    void *adapter_private; // 扩展数据
} ReplayExecContext;
```

replay 回调函数接口——每个方言实现这三个函数：

```c
typedef struct ReplayDialectAdapter {
    const char *name;
    bool (*init_context)(ReplayExecContext *ctx);
    bool (*execute_ddl)(ReplayExecContext *ctx,const char *sql);
    void (*cleanup_context)(ReplayExecContext *ctx);
} ReplayDialectAdapter;
```

replay 框架的注册与查询：

```c
void ReplayFrameworkInit(void);

bool RegisterReplayDialectAdapter(ReplayDialect dialect,ReplayDialectAdapter *adapter);

ReplayDialectAdapter *GetReplayAdapter(ReplayDialect dialect);
```

## 5. 两种方言的 replay

### 5.1 pg replay

对 pg replay 来说，只是封装一下 replay ddl 函数即可，不需要初始化和清理上下文——PG 进程里本来就有完整的执行环境：

```c
static ReplayDialectAdapter pg_adapter = {
        .name = "postgres",
        .init_context = pg_replay_init_context,
        .execute_ddl = pg_replay_execute_ddl,
        .cleanup_context = pg_replay_cleanup_context,
};
```

### 5.2 sqlserver replay：simple 与 full

sqlserver 的情况不同：worker 没有与后端进程 TDS 端口的连接，要在 worker 进程启动时构建一个 sqlserver parse 上下文。这个上下文分两种情况：

1. 简单上下文：仅修改 worker 进程内的 sql_dialect，让捕获到的 tsql 走 bbf 的 parse；
2. 完整上下文：需要在 bbf 内部设置逻辑数据库。

sqlserver replay 同样要实现接口定义中的三个函数：init_context、execute_ddl、cleanup_context。对应两种上下文，共有两种 replay 实现方式：

1. simple 方式：支持的 ddl 有限，但只需修改内核，不需要修改 bbf 插件；
2. full 方式：支持的 ddl 种类更多，但要更改 bbf 的代码，实现上面提到的接口，并在 bbf 插件初始化时同步初始化 sqlserver 上下文。

#### simple 方式

```c
static ReplayDialectAdapter tsql_simple_adapter =
{
        .name = "tsql-simple",
        .init_context = tsql_simple_init_context,
        .execute_ddl = tsql_simple_execute_ddl,
        .cleanup_context = tsql_simple_cleanup_context,
}
```

simple 方式的实现基本和 PG 一致，区别主要在 init_context：sqlserver 模式需要显式设置 sql_dialect，让后续 parse 落进 bbf：

```c
(void) set_config_option("babelfishpg_tsql.sql_dialect","tsql",
                        PGC_USERSET, PGC_S_SESSION,
                        GUC_ACTION_SET, true, 0, false);
```

#### full 方式

完整的 sqlserver 上下文构建需要在 bbf 插件内部注册对应的回调函数，并在 bbf 插件初始化时注册到 replay 框架中。注册点在 babelfishpg_tsql 插件的 `_PG_init` 里；bbf 插件源码引入 replay 的头文件，并实现对应的回调函数：

```c
void
bbf_register_tsql_replay_adapter(void)
{
        RegisterReplayDialectAdapter(REPLAY_DIALECT_TSQL, &bbf_tsql_adapter);
        get_current_dbname_hook = bbf_get_current_dbname;
}
```

```c
static ReplayDialectAdapter bbf_tsql_adapter =
{
        .name = "tsql",
        .init_context = bbf_replay_init_context,
        .execute_ddl = bbf_replay_execute_ddl,
        .cleanup_context = bbf_replay_cleanup_context,
};
```

最终目标：通过注册回调，内核的 worker 进程拥有完整的 sqlserver 上下文，使 worker 执行 ddl sql 与客户端连到 TDS 端口执行一致。

### 5.3 注册的运行时决策

simple replay 只改内核源码，默认在内核里实现。bbf 插件没有实现 replay 回调函数时，注册 simple replay；bbf 实现了回调并注册进 replay 框架，就不再注册 simple replay：

```mermaid
flowchart LR
    START["apply worker 启动<br/>ReplayFrameworkInit"] --> Q{"bbf 插件已注册<br/>REPLAY_DIALECT_TSQL 回调？"}
    Q -->|"是"| FULL["full 方式<br/>bbf 实现三个回调<br/>完整上下文：逻辑库 + sql_dialect"]
    Q -->|"否"| SIMPLE["simple 方式<br/>内核自注册 tsql-simple<br/>仅设 sql_dialect，支持面有限"]
```

## 6. 框架落在 PG 18 的哪几块积木上

上面三节讲的是框架自己的接口。这一节反过来：PG 18 已经提供了哪些积木，框架的每条约束是怎么落在这些积木上的。

整条 DDL 回放链路经过四个环节——捕获（源库后端）→ 编码进 WAL → 逻辑解码（输出插件）→ 订阅端重放。一条 DDL 从执行到重放沿这条链走一遍：

```mermaid
sequenceDiagram
    participant BE as 源库后端
    participant WAL as WAL
    participant WS as walsender 解码
    participant PG as pgoutput
    participant AW as 自研 apply worker
    participant RF as Replay 框架
    BE->>WAL: LogLogicalMessage(transactional=true)
    Note over WAL: 消息拿当前事务 xid，随事务提交或回滚
    WAL->>WS: XLOG_LOGICAL_MESSAGE
    WS->>WS: ReorderBuffer 攒消息，commit 时按 LSN 序吐出
    WS->>PG: message 回调
    PG->>AW: LOGICAL_REP_MSG_MESSAGE（夹在 BEGIN/COMMIT 之间）
    AW->>RF: 内置 worker 忽略 M 消息，框架自己 apply
    RF->>RF: init → execute → cleanup
```

### 6.1 捕获——原始 SQL 从哪拿

背景一节说「后端进程捕获客户端的原始 ddl」。PG 18 里最直接的挂钩点是 `ProcessUtility()`，每条 DDL 都要从这里过，参数里就带着原始文本：

```c
/* src/backend/tcop/utility.c:498-506 */
void
ProcessUtility(PlannedStmt *pstmt,
			   const char *queryString,
			   bool readOnlyTree,
			   ProcessUtilityContext context,
			   ParamListInfo params,
			   QueryEnvironment *queryEnv,
			   DestReceiver *dest,
			   QueryCompletion *qc)
```

它的第一个动作是给扩展留钩子：

```c
/* src/backend/tcop/utility.c:69-70 */
/* Hook for plugins to get control in ProcessUtility() */
ProcessUtility_hook_type ProcessUtility_hook = NULL;
```

钩子拿到的 `queryString` 是客户端发来的原始 SQL 文本，不是解析后的语法树，正好对上「使用原始的 ddl sql 走 parse 再 execute 执行」。分发点在函数体里（`src/backend/tcop/utility.c:ProcessUtility`）：装了钩子就走钩子，否则走 `standard_ProcessUtility()`。

另一条路是事件触发器：DDL 结束时触发 `EventTriggerInvoke()`（`src/backend/commands/event_trigger.c:EventTriggerInvoke`）。

结构化的 DDL 信息由 `EventTriggerCollectSimpleCommand()`（`src/backend/commands/event_trigger.c:EventTriggerCollectSimpleCommand`）收进 `CollectedCommand`，解析树原文挂在 `command->parsetree` 上——订阅端拿到的是结构，不是文本。

两条路的取舍很实际：

| 捕获方式 | 拿到什么 | 优点 | 代价 |
| --- | --- | --- | --- |
| `ProcessUtility_hook` | 原始 SQL 文本 | 订阅端直接 parse+execute，无需翻译 | 文本可能有方言差异，PG 模式下没问题 |
| 事件触发器 | 结构化 `CollectedCommand` | 与方言无关 | 需要把结构化事件翻译回 SQL |

背景里的 PG 模式选的是前者——「pg_parse_query 执行」这句话本身就说明走的是原始 SQL 路线。

### 6.2 编码进 WAL——事务性消息是现成的载体

捕获把 DDL 拿进了进程，下一步写进 WAL。内置逻辑复制不发送 DDL——第 1 节那张消息类型表就是证据；现成的机制是 `pg_logical_emit_message()`，WAL 记录构造在 `LogLogicalMessage()`（`src/backend/replication/logical/message.c:LogLogicalMessage`）。

关键在 `transactional` 标志——事务性消息先强制拿 xid：

```c
/* src/backend/replication/logical/message.c:49-56 */
	/*
	 * Force xid to be allocated if we're emitting a transactional message.
	 */
	if (transactional)
	{
		Assert(IsTransactionState());
		GetCurrentTransactionId();
	}
```

`transactional = true` 意味着这条消息属于当前事务，随事务一起提交或回滚。这正是「DDL 消息不能在事务中间被订阅端看到」的物理基础。DDL 复制要用它，需要自己写输出插件——pgoutput 不发 DDL，但它的消息回调展示了接入点：

```c
/* src/backend/replication/pgoutput/pgoutput.c:1721-1730 */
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

最后一行值得单独说：`data->messages` 默认是 false，要靠连接参数里的 `messages` 选项显式打开（解析在 `src/backend/replication/pgoutput/pgoutput.c:parse_output_parameters`）。用逻辑消息承载 DDL，订阅连接必须带这个选项，否则消息在输出插件这里就被丢了。

回调里把消息写进复制协议（`logicalrep_write_message()`，`src/backend/replication/logical/proto.c:logicalrep_write_message`）——协议里没有新的 DDL 类型，框架就是拿这个通用消息当载体，DDL 文本装在 message 字节里，prefix 标记「这是 DDL 通道」。

注意一个坑：PG 18 内置的 apply worker 收到 `LOGICAL_REP_MSG_MESSAGE` 是直接忽略的——所以「用逻辑消息承载 DDL」，订阅端的 apply 逻辑必须自己实现，不能指望内置 worker：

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

### 6.3 解码——ReorderBuffer 怎么保证事务内的顺序

这是框架最硬的一条约束：DDL 消息和 DML 消息在同一个事务里，谁先谁后。PG 18 的答案是 ReorderBuffer——把所有 change 按 LSN 排好序，事务提交时一次性吐给输出插件。

排序的实现是多路归并，事务状态里存了一个二叉堆：

```c
/* src/backend/replication/logical/reorderbuffer.c:168-174 */
typedef struct ReorderBufferIterTXNState
{
	binaryheap *heap;
	Size		nr_txns;
	dlist_head	old_change;
	ReorderBufferIterTXNEntry entries[FLEXIBLE_ARRAY_MEMBER];
} ReorderBufferIterTXNState;
```

归并的入口是 `ReorderBufferIterTXNInit()`，取数是 `ReorderBufferIterTXNNext()`（`src/backend/replication/logical/reorderbuffer.c:ReorderBufferIterTXNNext`）。

真正吐数据的是 `ReorderBufferProcessTXN()`（`src/backend/replication/logical/reorderbuffer.c:ReorderBufferProcessTXN`），头注释把职责说得很直白：

```c
/* src/backend/replication/logical/reorderbuffer.c:2201-2212 */
/*
 * Helper function for ReorderBufferReplay and ReorderBufferStreamTXN.
 *
 * Send data of a transaction (and its subtransactions) to the
 * output plugin. We iterate over the top and subtransactions (using a k-way
 * merge) and replay the changes in lsn order.
 *
 * If streaming is true then data will be sent using stream API.
 *
 * Note: "volatile" markers on some parameters are to avoid trouble with
 * PG_TRY inside the function.
 */
```

顺序保证在遍历时用断言钉死：

```c
/* src/backend/replication/logical/reorderbuffer.c:2291-2296 */
			/*
			 * Enforce correct ordering of changes, merged from multiple
			 * subtransactions. The changes may have the same LSN due to
			 * MULTI_INSERT xlog records.
			 */
			Assert(prev_lsn == InvalidXLogRecPtr || prev_lsn <= change->lsn);
```

对 DDL 回放框架的含义：只要 DDL 消息以 `REORDER_BUFFER_CHANGE_MESSAGE` 的形式进 ReorderBuffer，它就自动获得和 DML 一样的 LSN 序保证，框架不需要自己实现排序。这个 change 类型是内置的：

```c
/* src/include/replication/reorderbuffer.h:50-55 */
typedef enum ReorderBufferChangeType
{
	REORDER_BUFFER_CHANGE_INSERT,
	REORDER_BUFFER_CHANGE_UPDATE,
	REORDER_BUFFER_CHANGE_DELETE,
	REORDER_BUFFER_CHANGE_MESSAGE,
```

### 6.4 事务边界——消息什么时候对订阅端可见

事务边界问题的核心分叉在 `ReorderBufferQueueMessage()`，函数头一句话就是结论：「A transactional message is queued to be processed upon commit and a non-transactional message gets processed immediately.」

```c
/* src/backend/replication/logical/reorderbuffer.c:873-905 */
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

事务性消息打包成 change 进 `ReorderBufferQueueChange()`，排队等提交；非事务性消息走 else 分支，当场就调 `rb->message` 出去（`reorderbuffer.c:ReorderBufferQueueMessage`）。这一个 if/else，就是「DDL 消息不能在事务中间被订阅端看到」的机制本体。

`ReorderBufferProcessTXN()` 先 begin、再逐条 change、最后 commit：begin 在 `ReorderBufferProcessTXN()`，commit 在 `src/backend/replication/logical/reorderbuffer.c:ReorderBufferProcessTXN`。

关键点：`rb->begin` / `rb->commit` 是输出插件的回调，由插件自己决定发什么——回调表 `OutputPluginCallbacks` 定义在 `output_plugin.h:OutputPluginCallbacks`，`LogicalDecodingContext` 本身定义在 `logical.h:LogicalDecodingContext`。

也就是说，「事务边界」不是 ReorderBuffer 强加的，是输出插件通过 begin/commit 回调自己表达的。框架要保证「DDL 不在事务中间被看到」，就得让 DDL 消息走事务性路径，被这对回调裹在中间。

非事务性消息在 `pgoutput_message()` 里是单独处理的——根本没有 BEGIN/COMMIT 包裹：

```c
/* src/backend/replication/pgoutput/pgoutput.c:1739-1749 */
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

非事务性消息在订阅端落地时没有任何事务上下文，失败时连回滚的机会都没有，所以 DDL 复制必须用事务性消息。解码侧的对应入口是 `logicalmsg_decode()`（`src/backend/replication/logical/decode.c:logicalmsg_decode`）：

```c
/* src/backend/replication/logical/decode.c:611-617 */
	if (message->transactional &&
		!SnapBuildProcessChange(builder, xid, buf->origptr))
		return;
	else if (!message->transactional &&
			 (SnapBuildCurrentState(builder) != SNAPBUILD_CONSISTENT ||
			  SnapBuildXactNeedsSkip(builder, buf->origptr)))
		return;
```

事务性消息要参与快照构建，非事务性消息要求解码器已经到达 `SNAPBUILD_CONSISTENT` 状态。更早还有一道闸门：消息的 dbId 与槽的 database 不符、或 origin 被过滤时，在 `src/backend/replication/logical/decode.c:logicalmsg_decode` 就返回了。

### 6.5 重放——语法树列表与事务粒度

消息到了订阅端，重放走 PG 原生的解析入口。`pg_parse_query()` 只做一件事：把原始 SQL 文本交给 raw_parser，返回语法树列表：

```c
/* src/backend/tcop/postgres.c:603-613 */
List *
pg_parse_query(const char *query_string)
{
	List	   *raw_parsetree_list;

	TRACE_POSTGRESQL_QUERY_PARSE_START(query_string);

	if (log_parser_stats)
		ResetUsage();

	raw_parsetree_list = raw_parser(query_string, RAW_PARSE_DEFAULT);
```

返回类型是 `List` 而不是单棵树——一条多语句的 DDL 文本解析出来就是一组语法树，事务边界在哪划，框架自己定。参照对象是 `exec_simple_query()`（`src/backend/tcop/postgres.c:exec_simple_query`），它对多语句字符串的处理值得细看：

```c
/* src/backend/tcop/postgres.c:1082-1090 */
	/*
	 * For historical reasons, if multiple SQL statements are given in a
	 * single "simple Query" message, we execute them as a single transaction,
	 * unless explicit transaction control commands are included to make
	 * portions of the list be separate transactions.  To represent this
	 * behavior properly in the transaction machinery, we use an "implicit"
	 * transaction block.
	 */
	use_implicit_block = (list_length(parsetree_list) > 1);
```

一条 simple Query 消息里的多条语句默认共享一个隐式事务块，除非字符串里显式写了 BEGIN/COMMIT 把它们拆开。初稿在这里写的是「每条语句有自己的隐式事务」，这句不对：语句确实逐条执行，但事务块由 `use_implicit_block` 决定，多语句默认同块。

对照到框架设计上：重放引擎拿到语法树列表后，原子性有两个可选粒度——整条 DDL 一个事务，失败全回滚；或逐语句提交，失败部分生效。第 7 节会看到幂等的强度取决于这个选择。

## 7. 幂等：对象已存在怎么办

订阅端重放 DDL，最常见的失败是「对象已经存在」。初稿没有展开这一层，但它是框架必须处理的。先看 PG 18 自己在建表时的处理——`heap_create_with_catalog()`（`src/backend/catalog/heap.c:heap_create_with_catalog`）在真正建表之前会先查一遍：

```c
/* src/backend/catalog/heap.c:1486-1490 */
	existing_relid = get_relname_relid(relname, relnamespace);
	if (existing_relid != InvalidOid)
		ereport(ERROR,
				(errcode(ERRCODE_DUPLICATE_TABLE),
				 errmsg("relation \"%s\" already exists", relname)));
```

PG 自己不会「幂等地跳过」一个已存在的表——它直接报错。`CREATE TABLE` 用的是 `ERRCODE_DUPLICATE_TABLE`（SQLSTATE 42P07）；连带的类型名冲突走另一个分支，报 `ERRCODE_DUPLICATE_OBJECT`（`src/backend/catalog/heap.c:heap_create_with_catalog`）。

这意味着幂等必须由 DDL 回放框架自己实现。有三条路。

### 7.1 路线 A：先查存在性，再决定跳过还是执行

订阅端在 replay 前先查 catalog，判断对象是否已存在。代价是要写一套「对象存在性判定」逻辑，而 DDL 的种类很多——表、索引、序列、函数、类型……每种都要判。判定逻辑写漏一种，幂等性就有洞。

### 7.2 路线 B：捕获错误码，映射成「已存在」

执行 DDL，捕获 PG 抛出的错误码，把它翻译成「对象已存在 → 跳过」。这条路比路线 A 健壮得多——错误码是 PG 自己维护的语义契约，比自己重写一遍存在性判定可靠。

但它有个前提：这个判定只能在 SQL 层做。`pg_parse_query()`（`src/backend/tcop/postgres.c:pg_parse_query`）+ 执行是 PG 原生的执行路径，错误码是标准的 SQLSTATE，跨方言也还好映射。

### 7.3 路线 C：把目标状态而不是动作传过去

这是最优雅但要求最高的：DDL 消息携带的是「我要建这张表，表结构长这样」，订阅端比对现状，差异部分才动手。代价是要实现一套 schema diff——表少列、多列、类型不同、默认值不同、约束不同……这个 diff 比存在性判定难一个数量级。

### 7.4 三条路的取舍

| 路线 | 实现难度 | 覆盖 DDL 种类 | 失败信息 |
| --- | --- | --- | --- |
| A：先查存在性 | 中 | 差（漏一种就有洞） | 自己编的 |
| B：捕获错误码 | 低 | 好（PG 的语义契约） | 保留 PG 原文 |
| C：schema diff | 高 | 好 | 差异描述 |

推荐 B。理由是它把「判断」这件事外包给了 PG 自己——PG 知道 `CREATE TABLE` 和 `CREATE TYPE` 的「已存在」是不同的错误码、不同的细节，自定义判定逻辑很难覆盖得这么全。

### 7.5 「已存在 → 跳过」的正确语义

这里有个容易想错的地方：「已存在 → 跳过」不等于幂等。真正的幂等要求「执行两次的结果 = 执行一次的结果」，跳过只保证了不报错，不保证结构一致。

两种情形分开看。第一次 replay 成功建表、事务后来回滚，第二次 replay 时表不存在，正常执行——没问题。第一次 replay 建了表但结构是错的（源端中途改过列），第二次 replay「已存在 → 跳过」，错误的结构就永久留下了。

所以「已存在 → 跳过」的幂等只在「第一次一定成功」的前提下成立。这个前提正是路线 B 脆弱的地方：DDL 执行到一半失败，前面的语句已经生效。

补救办法是让整条 DDL 在订阅端处于同一个事务里。这里有一个粒度上的矛盾要摊开说：原子性要整条 DDL 一个事务，错误码捕获又要求失败的那条语句能单独回退、不拖垮整批。

SQL 层的标准解法是两级事务：整条 DDL 包一个 BEGIN/COMMIT，每条语句外包一个 SAVEPOINT；捕获到 42P07 就 ROLLBACK TO SAVEPOINT 后继续，其余错误照样让整个事务失败。`pg_parse_query()` 返回语法树列表，语句边界框架自己掌握，两级控制做得到。

这个取舍值得强调：事务边界的粒度直接决定幂等的强度。整条一个事务、语句级 SAVEPOINT，「跳过」的语义才立得住；逐语句提交，「跳过」只是不报错。

## 8. 失败重试的语义

DDL replay 失败了怎么办？涉及三个层面。

### 8.1 第一层：WAL 的原子性

事务性 DDL 消息随源库事务一起提交或回滚——`LogLogicalMessage()` 在 `transactional = true` 时强制分配 xid，6.2 节引过原文（`src/backend/replication/logical/message.c:LogLogicalMessage`）。源端回滚，DDL 消息也从 WAL 里消失，订阅端永远不会看到一条「源端已回滚」的 DDL。

### 8.2 第二层：订阅端事务的原子性

订阅端 apply worker 收到 DDL 后，在它自己的事务里重放。这一层的原子性完全由框架实现决定：

- 整条 DDL 一个事务 → 失败全回滚，重试是干净的；
- 每条语句一个事务 → 部分生效，重试会遇到「已存在」。

这就是 7.5 节的结论：路线 B 的幂等必须配合「整条 DDL 一个事务 + 语句级 SAVEPOINT」。拆成逐语句提交，部分生效后重试就会撞上「已存在」，而跳过又可能留下不一致。

### 8.3 第三层：复制槽的重放与 leader-only 约束

最外层是逻辑复制槽的机制。DDL replay 失败后，apply worker 停在那里等人工处理，而不是跳过去。内置 apply worker 对消息的处理是同步的——`LOGICAL_REP_MSG_MESSAGE` 那个 case 里直接 break（6.2 节引过），框架自己实现 DDL replay 的错误处理时，失败后必须显式决定：停下还是跳过。

「停下」是正确的默认选择。跳过意味着订阅端的 schema 已经和源端不一致，后续所有 DML 都可能落到错的列上——这种错误往往在很久之后才暴露，排查成本极高。

内置 apply worker 里有一个现成的参照——消息分发的骨架：

```c
/* src/backend/replication/logical/worker.c:3445-3447 */
		case LOGICAL_REP_MSG_RELATION:
			apply_handle_relation(s);
			break;
```

以及流式事务分发里对 RELATION / TYPE 的特殊处理。这两类改元数据的消息，发给并行 worker 的同时 leader 自己也要处理：

```c
/* src/backend/replication/logical/worker.c:600-608 */
			/*
			 * XXX The publisher side doesn't always send relation/type update
			 * messages after the streaming transaction, so also update the
			 * relation/type in leader apply worker. See function
			 * cleanup_rel_sync_cache.
			 */
			if (pa_send_data(winfo, s->len, s->data))
				return (action != LOGICAL_REP_MSG_RELATION &&
						action != LOGICAL_REP_MSG_TYPE);
```

`handle_streamed_transaction()` 的头注释（`src/backend/replication/logical/worker.c:handle_streamed_transaction`）说得更直接：RELATION / TYPE 由 leader apply worker 和 parallel apply worker 都处理。

DDL 消息在语义上和这两类是同一族——都改元数据，都不能只交给并行 worker。框架实现 DDL replay 时必须把 DDL 消息排除在并行 apply 之外，否则 leader 和并行 worker 同时改 schema，是竞态。

## 9. 怎么验证：三条可复现实验

这一节是能照着跑的命令，用来验证上面每一条推论。消息类实验用 test_decoding 插件读槽，输出是文本，事务边界看得见。

### 验证一：事务性消息的提交边界

```bash
# 源库：建一个 test_decoding 逻辑槽，再在事务里发一条消息然后回滚
psql -c "SELECT pg_create_logical_replication_slot('ddl_slot','test_decoding');"
psql -c "BEGIN; SELECT pg_logical_emit_message(true, 'ddl', 'ALTER TABLE t ADD COLUMN x int'); ROLLBACK;"
psql -c "SELECT pg_logical_slot_get_changes('ddl_slot', NULL, NULL);"
```

预期：读不到任何 message 行——事务性消息随事务回滚从 WAL 里消失了。把 `ROLLBACK` 换成 `COMMIT`，消息就会出现，且夹在 begin/commit 之间，这是 6.4 节那个分叉在起作用。对照组把 emit 的第一个参数换成 `false`、不进事务直接发：输出里这条 message 行前后没有 begin/commit，失败时无法回滚。

### 验证二：对象已存在的错误码

```sql
-- 订阅端：同一张表建两次
CREATE TABLE t(id int primary key);
CREATE TABLE t(id int primary key);
```

预期报错 `ERROR: relation "t" already exists`，SQLSTATE `42P07`（`ERRCODE_DUPLICATE_TABLE`，源码在 `src/backend/catalog/heap.c:heap_create_with_catalog`）。这验证了路线 B 依赖的「PG 自己会抛可识别的错误码」。

### 验证三：事务内 DDL 消息与 DML 的顺序

```sql
-- 前置：表 t 先真实建好（消息体里的 DDL 不会真的执行）
CREATE TABLE t(id int primary key);
-- 源库：消息（顶替 DDL 的位置）与 DML 同事务
BEGIN;
SELECT pg_logical_emit_message(true, 'ddl', 'CREATE TABLE t2(id int primary key)');
INSERT INTO t VALUES (1);
COMMIT;
```

用 `pg_logical_slot_get_changes` 读槽，输出按 LSN 序排列，示意如下：

```
begin 748
message: transactional: 1 prefix: ddl, sz: 34 content:CREATE TABLE t(id int primary key)
table public.t: INSERT: id[int4]:1
commit 748
```

关键在于 message 行与 INSERT 各在其位，谁先执行谁先出现——这就是 `ReorderBufferProcessTXN()` 那圈归并排序在起作用。框架把 DDL 文本作为事务性消息发出后，它与 DML 的相对顺序自动与源端一致。

## 10. 取舍：三条设计路线的对比

把上面的分析收拢成三条完整的设计路线：

| 路线 | DDL 怎么传 | 幂等怎么做 | 顺序保证 | 复杂度 |
| --- | --- | --- | --- | --- |
| ① 原始 SQL + 事务性消息 + 错误码映射 | 原始 SQL 文本 | 捕获 `duplicate_table` 跳过 | ReorderBuffer LSN 序，无成本 | 中 |
| ② 结构化 DDL 事件 | `CollectedCommand` 结构 | schema diff 后执行 | 需要自己保证 | 高 |
| ③ 捕获 DDL 但不落 WAL，走旁路队列 | 系统表队列 | 同上 | 需要自己保证 | 中高 |

路线 ① 是推荐方案。理由一：顺序保证不用另写——只要走 ReorderBuffer，DDL 与 DML 的相对顺序就由 LSN 序决定；路线 ② ③ 都要自己解决「谁先谁后」，而这个问题的正确答案是「和源端一致」，也就是 LSN 序。

理由二：幂等可以外包给 PG 的错误码，路线 ② 的 schema diff 复杂度极高，且要覆盖所有 DDL 种类。理由三：跨方言扩展的代价最低——「原始 SQL 文本」这个中间表示是方言中立的，PG 方言直接 `pg_parse_query`，TSQL 方言走 bbf 的 parse，两边共用同一个「传原始 SQL」的通道。

路线 ① 的代价是跨方言时原始 SQL 不一定能在另一端解析成功。但这个代价可以接受——框架已经为每个方言准备了独立的 adapter，`execute_ddl` 本来就是按方言分派的。

### 路线 ① 的实现清单

按 PG 18 的积木，一个最小可用的实现需要：

1. 捕获端：`ProcessUtility_hook`（`src/backend/tcop/utility.c:ProcessUtility_hook`）拿原始 SQL；
2. 编码端：自写输出插件，把 DDL 文本包成 `REORDER_BUFFER_CHANGE_MESSAGE`（`src/include/replication/reorderbuffer.h:REORDER_BUFFER_CHANGE_MESSAGE`）类型的 change，`transactional = true`；
3. 解码端：`rb->message` 回调里收到 DDL 文本；
4. 传输端：`logicalrep_write_message()`（`src/backend/replication/logical/proto.c:logicalrep_write_message`）的协议格式，订阅连接带 `messages` 选项——订阅端的 apply 必须自己实现，内置 worker 忽略 `LOGICAL_REP_MSG_MESSAGE`（`src/backend/replication/logical/worker.c:apply_dispatch`）；
5. 重放端：`pg_parse_query()`（`src/backend/tcop/postgres.c:pg_parse_query`）+ 执行，整条 DDL 包在一个事务里，语句级 SAVEPOINT；
6. 幂等：捕获 `ERRCODE_DUPLICATE_TABLE` 映射为「已存在 → 跳过」；
7. 顺序约束：DDL 消息必须走 leader apply worker，不能只交给并行 worker（参照 `LOGICAL_REP_MSG_RELATION` 的处理，`src/backend/replication/logical/worker.c:handle_streamed_transaction`）。

## 11. 坑与校验清单

坑一：以为 `LOGICAL_REP_MSG_MESSAGE` 能直接用。PG 18 内置 apply worker 明确忽略它（`src/backend/replication/logical/worker.c:apply_dispatch`）。要用它承载 DDL，订阅端必须自己写 apply 逻辑。

坑二：忘了打开 `messages` 选项。`data->messages` 默认 false（`src/backend/replication/pgoutput/pgoutput.c:pgoutput_message`），没打开的话消息在输出插件处就被丢掉，订阅端什么都收不到。

坑三：用非事务性消息传 DDL。非事务性消息没有 BEGIN/COMMIT 包裹（`src/backend/replication/pgoutput/pgoutput.c:pgoutput_message`），在订阅端脱离事务上下文。DDL 必须用事务性消息。

坑四：把 DDL 消息只交给并行 apply worker。DDL 改的是元数据，必须和 `LOGICAL_REP_MSG_RELATION` 一样由 leader 处理，否则 leader 和并行 worker 抢同一张表的 schema。

坑五：逐语句提交破坏幂等。多条 DDL 里第 3 条失败时，前 2 条已经生效。整条 DDL 必须在一个事务里（语句级 SAVEPOINT 处理可跳过的失败），否则「已存在 → 跳过」的幂等只是「不报错」，不是「结果一致」。

坑六：忘了 origin 过滤。pgoutput 的 origin 过滤会丢掉来自特定 origin 的变更：

```c
/* src/backend/replication/pgoutput/pgoutput.c:1772 */
	if (data->publish_no_origin && origin_id != InvalidRepOriginId)
```

如果 DDL 复制链路本身走 origin 机制，DDL 消息也可能被过滤掉，校验时记得检查 `publish_no_origin` 的取值。

校验清单：

```sql
-- 1. 确认槽在正常推进（源库）
SELECT slot_name, active, confirmed_flush_lsn FROM pg_replication_slots;
-- 2. 确认消息是事务性的（源库）——观察 begin/commit 是否包裹
SELECT pg_logical_slot_get_changes('ddl_slot', NULL, NULL);
-- 3. 确认订阅端没有报错停住（订阅端）
SELECT s.subname, r.srsubstate, r.srsublsn FROM pg_subscription_rel r JOIN pg_subscription s ON s.oid=r.srsubid;
SELECT * FROM pg_stat_subscription;
-- 4. 确认两端 schema 一致（两端各跑）
SELECT column_name, data_type, is_nullable, column_default
FROM information_schema.columns
WHERE table_name = 't' ORDER BY ordinal_position;
-- 5. 确认 DDL 失败时是「停住」而不是「跳过」——看订阅端日志与 pg_stat_subscription
```

第 5 步最关键：DDL replay 失败后的行为，决定了「不一致」是立刻暴露还是静默积累。表结构错位之后，后续 DML 可能写进错的列，要等到某天数据对不上才发现。

## 12. 小结与下一篇

这个 DDL 回放框架的设计约束，最终都可以落到 PG 18 的具体位置上：

| 框架约束 | PG 18 的落点 |
| --- | --- |
| 捕获原始 DDL | `ProcessUtility_hook`（`src/backend/tcop/utility.c:ProcessUtility_hook`） |
| DDL 随事务提交/回滚 | `LogLogicalMessage()` 的 `transactional` 标志（`src/backend/replication/logical/message.c:LogLogicalMessage`） |
| 事务内 DDL 与 DML 的顺序 | `ReorderBufferProcessTXN()` 的 k 路归并（`src/backend/replication/logical/reorderbuffer.c:ReorderBufferProcessTXN`） |
| DDL 不在事务中间被看到 | `ReorderBufferQueueMessage()` 的事务性分叉（`src/backend/replication/logical/reorderbuffer.c:ReorderBufferQueueMessage`） |
| 对象已存在的幂等 | PG 自己的 `ERRCODE_DUPLICATE_TABLE`（`src/backend/catalog/heap.c:heap_create_with_catalog`） |
| 重放的事务粒度 | `pg_parse_query` 的语法树列表 + 框架自控边界（`src/backend/tcop/postgres.c:pg_parse_query`） |
| DDL 失败时的行为 | 参照 `LOGICAL_REP_MSG_RELATION` 的 leader 处理（`src/backend/replication/logical/worker.c:handle_streamed_transaction`） |

三处最容易被低估的地方，正文都已展开：顺序保证免费的前提是走 ReorderBuffer，绕开它自建队列，顺序就得自己排；幂等强度取决于事务边界的粒度，「已存在 → 跳过」要配整条一个事务才成立；DDL 消息必须由 leader 处理，漏了会让 leader 与并行 worker 抢 schema。

到这里，「DDL 同步链路」组收尾：协议里为什么没有 DDL、发布端怎么编消息、订阅端怎么重放，三件事各有落点。下一篇换到「发布端与 walsender」组，从发送侧看同一条链——walsender 怎么读 WAL、怎么调输出插件、怎么把解码结果推给订阅端。理解了本文这些回调是被谁调起来的，读[逻辑复制：walsender 主链路分析](../逻辑复制源码分析.md)就顺下来了。
