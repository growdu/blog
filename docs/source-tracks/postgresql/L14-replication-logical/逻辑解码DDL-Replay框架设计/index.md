---
description: "逻辑解码的 DDL 回放框架设计：一条 DDL 从源库执行到订阅端重放，ReorderBuffer 如何保证事务内 DDL 与 DML 的顺序、事务提交边界、对象已存在的幂等处理，以及失败重试的语义。"
---
# 逻辑解码DDL Replay框架设计

本文拆解的是这个 DDL 回放框架的**核心机制**：一条 DDL 从源库执行到订阅端重放，中间要跨过三道坎 —— **顺序**、**事务边界**、**幂等**。本文针对 PostgreSQL 18.x（源码树 `REL_18_7`）。

## 1. 背景

当前逻辑复制支持DDL同步功能已适配PG模式，其整体流程如下：

1. 后端进程捕获客户端的原始ddl存入系统表（相当于队列）；
2. 通过逻辑复制协议将ddl同步到订阅端；
3. 订阅端识别到ddl后，对ddl进行replay（使用原始的ddl sql走parse再execute执行）；

这里面的replay最重要的就是apply worker需要有对应数据库模式的上下文。

对于PG模式来说，由于sql解析引擎是PG，天生就具有对应的ddl执行上下文，可以直接调用pg_parse_query执行。

但对于sqlserver模式来说，由于sqlserver模式使用bbf插件实现，并采用tcp端口来进行区分，
这对于replay的apply worker来说，worker进程没有数据库连接，当前机制无法构造完整的sqlserver执行上下文，因而需要进行单独适配。

同时考虑到后续可能会有其他数据库模式需要进行适配，比如mysql、oracle、db2等，因而需要考虑一种通用的replay 框架，方便后续扩展和完善。

**先说清边界，避免误解**：`ReplayDialect` / `ReplayExecContext` / `ReplayDialectAdapter` 这套接口是本文所属项目的私有扩展，它的源码**不在 PostgreSQL 上游，也不在 openGauss 开源树里**。

我在本机核过 `openGauss-server` 整棵树，没有 `ReplayDialect` / `ReplayFrameworkInit` 这些符号。所以下面讲这套接口时，**只做功能性描述，不给行号**。

但框架**搭在 PG 18 的哪几块积木上**，是可以逐行核的。本文就把这几块积木钉死 —— 因为框架设计的每一个约束，最终都落在 PG 的某个具体函数上。

## 整体架构

![alt text](./image-13.png)

### replay 架构

![alt text](./image-14.png)

### 接口定义

- 数据库模式定义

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
- replay上下文定义

```c
typedef struct ReplayExecContext
{
    ReplayDialect dialect; // 数据库模式
    char *dbname; // 逻辑数据库名称
    char *search_path;
    oid user_oid;
    bool switched_user;
    UserContext ucxt;
    void *adpater_private; // 扩展数据
} ReplayExecContext;
```
- replay回调函数接口

```c
typedef struct ReplayDialectAdapter {
    const char *name;
    bool (*init_context)(ReplayExecContext *ctx);
    bool (*execute_ddl)(ReplayExecContext *ctx,const char *sql);
    void (*cleanup_context)(ReplayExecContext *ctx);
} ReplayDialectAdapter;
```
- replay框架注册初始化

```c
void ReplayFrameworkInit(void);

bool RegisterReplayDialectAdapter(ReplayDialect dialect,ReplayDialectAdapter *adapter);

ReplayDialectAdapter *GetReplayAdapter(ReplayDialect dialect);
```
### replay 

## pg replay

对于pg repaly来说，只是封装一下replay ddl函数即可，不需要初始化和清理上下文。

```c
static ReplayDialectAdapter pg_adapter = {
        .name = "postgres",
        .init_context = pg_replay_init_context,
        .execute_ddl = pg_replay_execute_ddl,
        .cleanup_context = pg_replay_cleanup_context,
};
```
## sqlserver replay

对于sqlserver来说，由于worker没有和后端进程的TDS端口建立连接，因而需要在worker进程启动的时候构建一个sqlserver parse的上下文。
而这个构建上下文又分为两种情况：
1. 简单上下文，仅修改worker进程内的sql_dialect，让捕获到tsql可以走bbf的parse；
2. 完整上下文，完整上下文需要在bbf内部设置逻辑数据库；

sqlserver replay同样需要实现接口定义中的如下三个函数：

- init_context
- execute_ddl
- cleanup_context

对于构建上下文的两种情况，共有两种replay实现方式：

1. simple方式，支持的ddl有限，但仅仅需要修改内核，不需要修改bbf插件
2. full方式，支持的ddl种类更多，但需要更改bbf的代码，实现上面提到的接口，并在bbf插件初始化时同步初始化sqlserver上下文；

### sqlserver simple replay

```c
static ReplayDialectAdapter tsql_simple_adapter =
{
        .name = "tsql-simple",
        .init_context = tsql_simple_init_context,
        .execute_ddl = tsql_simple_execute_ddl,
        .cleanup_context = tsql_simple_cleanup_context,
}
```
simple方式实现基本和PG的实现一致，区别主要在init_context,sqlserver模式需要显示设置sql_dialect,

```c
(void) set_config_option("babelfishpg_tsql.sql_dialect","tsql",
                        PGC_USERSET, PGC_S_SESSION,
                        GUC_ACTION_SET, true, 0, false);
```
### sqlserver custom replay

完整的sqlserver上下文构建需要在bbf插件内部注册对应的回调函数，并在bbf插件初始化时注册到replay 框架中。

在babelfishpg_tsql插件注册的_PG_init_函数中注册tsql replay的回调。

bbf插件源码需要引入replay的头文件，并实现对应的回调函数。

```c
void
bbf_register_tsql_replay_adapter(void)
{
        RegisterReplayDialectAdapter(REPLAY_DIALECT_TSQL, &bbf_tsql_adapter);
        get_current_dbname_hook = bbf_get_current_dbname;
}
```
```c
static ReplayDialectAdapter pbf_tsql_adapter =
{
        .name = "tsql",
        .init_context = bbf_replay_init_context, 
        .execute_ddl = bbf_replay_execute_ddl,
        .cleanup_context = bbf_replay_cleanup_context,
};
```
最终目标为：通过注册回调函数需要内核的worker进程能够拥有完整的sqlserver上下文，使worker进程执行ddl sql和客户端连接到TDS端口执行一致。

### 运行机制

simple replay因为只需要修改内核源码，因而默认在内核里实现。
如果bbf插件没有实现对应的replay回调函数，就会注册simple replay，采用simple replay的方式来回放执行ddl。
如果bbf插件实现了对应的回调函数并注册到replay框架，将不会注册simple replay。

## 框架落在 PG 18 的哪几块积木上

上面三节讲的是框架**自己的**接口。这一节反过来：**PG 18 已经提供了哪些积木，框架的每个约束是怎么落在这些积木上的**。

整个 DDL 回放链路在 PG 18 里要经过四个环节：

```
捕获（源库后端）→ 编码进 WAL → 逻辑解码（输出插件）→ 订阅端重放
```

### 积木一：捕获 —— 客户端 SQL 从哪拿

原文说「后端进程捕获客户端的原始ddl存入系统表」。PG 18 里最直接的挂钩点是 `ProcessUtility()`：

```c
// src/backend/tcop/utility.c:498-499
void
ProcessUtility(PlannedStmt *pstmt,
```

（`src/backend/tcop/utility.c:499`）

`ProcessUtility()` 的第一个动作就是给扩展留钩子：

```c
// src/backend/tcop/utility.c:69-70
/* Hook for plugins to get control in ProcessUtility() */
ProcessUtility_hook_type ProcessUtility_hook = NULL;
```

（`src/backend/tcop/utility.c:69-70`）

**这就是「捕获原始 DDL」最省事的落点** —— 钩子拿到的是 `queryString`，也就是客户端发过来的**原始 SQL 文本**，不是解析后的语法树。这正好对上原文说的「使用原始的ddl sql走parse再execute执行」。

另一条路是事件触发器。`EventTriggerInvoke()`（`src/backend/commands/event_trigger.c:1076`）在 DDL 结束时触发，拿到的是 `CollectedCommand` 列表（`src/backend/commands/event_trigger.c:1728` 处构造），里面是**结构化**的 DDL 信息。

**两条路的取舍很实际**：

| 捕获方式 | 拿到什么 | 优点 | 代价 |
| --- | --- | --- | --- |
| `ProcessUtility_hook` | 原始 SQL 文本 | 订阅端直接 parse+execute，无需翻译 | 文本可能有方言差异，PG 模式下没问题 |
| 事件触发器 | 结构化 `CollectedCommand` | 与方言无关 | 需要把结构化事件翻译回 SQL |

原文的 PG 模式选的是前者 —— 因为「pg_parse_query 执行」这句话本身就说明走的是原始 SQL 路线。

### 积木二：编码进 WAL —— 事务性消息是现成的载体

PG 18 内置逻辑复制**不发送 DDL**。但它有一个现成机制可以把任意字节塞进 WAL，而且带事务性标记：`pg_logical_emit_message()`。

它的 WAL 记录是 `xl_logical_message`（`src/backend/replication/logical/message.c:43`）：

```c
// src/backend/replication/logical/message.c:42-47
XLogRecPtr
LogLogicalMessage(const char *prefix, const char *message, size_t size,
				  bool transactional, bool flush)
{
	xl_logical_message xlrec;
	XLogRecPtr	lsn;
```

（`src/backend/replication/logical/message.c:43-46`）

关键在 `transactional` 这个标志：

```c
// src/backend/replication/logical/message.c:52-56
	if (transactional)
	{
		Assert(IsTransactionState());
		GetCurrentTransactionId();
	}
```

（`src/backend/replication/logical/message.c:54-59`）

`transactional = true` 意味着这条消息**属于当前事务**，会随事务一起提交或回滚。这正是「DDL 消息不能在事务中间被订阅端看到」这条要求的物理基础。

DDL 复制要用它，需要**自己写输出插件**（pgoutput 不发 DDL）。pgoutput 侧确实有消息回调：

```c
// src/backend/replication/pgoutput/pgoutput.c:1721-1725
static void
pgoutput_message(LogicalDecodingContext *ctx, ReorderBufferTXN *txn,
				 XLogRecPtr message_lsn, bool transactional, const char *prefix, Size sz,
				 const char *message)
{
```

（`src/backend/replication/pgoutput/pgoutput.c:1722`）

它把消息写进复制协议：

```c
// src/backend/replication/logical/proto.c:639-646
void
logicalrep_write_message(StringInfo out, TransactionId xid, XLogRecPtr lsn,
						 bool transactional, const char *prefix, Size sz,
						 const char *message)
{
	uint8		flags = 0;

	pq_sendbyte(out, LOGICAL_REP_MSG_MESSAGE);
```

（`src/backend/replication/logical/proto.c:640-646`）

**注意一个坑**：PG 18 内置的 apply worker 收到 `LOGICAL_REP_MSG_MESSAGE` 是**直接忽略**的：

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

（`src/backend/replication/logical/worker.c:3457-3465`）

所以「用逻辑消息承载 DDL」这条路，**必须自己实现订阅端的 apply 逻辑**，不能指望内置 apply worker。

### 积木三：解码 —— ReorderBuffer 怎么保证事务内的顺序

这是整个框架**最硬的一条约束**：DDL 消息和 DML 消息在同一个事务里，谁先谁后。

PG 18 的答案是 `ReorderBuffer`。它把所有 change 按 LSN 排好序，然后在事务提交时一次性吐给输出插件。

排序的实现是**多路归并**。事务状态里存了一个二叉堆：

```c
// src/backend/replication/logical/reorderbuffer.c:168-174
typedef struct ReorderBufferIterTXNState
{
	binaryheap *heap;
	Size		nr_txns;
	dlist_head	old_change;
	ReorderBufferIterTXNEntry entries[FLEXIBLE_ARRAY_MEMBER];
} ReorderBufferIterTXNState;
```

（`src/backend/replication/logical/reorderbuffer.c:168-174`）

归并的入口是 `ReorderBufferIterTXNInit()`（`src/backend/replication/logical/reorderbuffer.c:1285`），取数是 `ReorderBufferIterTXNNext()`（`src/backend/replication/logical/reorderbuffer.c:1413`）。

真正吐数据的是 `ReorderBufferProcessTXN()`（`src/backend/replication/logical/reorderbuffer.c:2214`），它的注释说得很清楚：

```c
// src/backend/replication/logical/reorderbuffer.c:2201-2212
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

（`src/backend/replication/logical/reorderbuffer.c:2201-2212`）

顺序保证在遍历时用断言钉死：

```c
// src/backend/replication/logical/reorderbuffer.c:2291-2296
			/*
			 * Enforce correct ordering of changes, merged from multiple
			 * subtransactions. The changes may have the same LSN due to
			 * MULTI_INSERT xlog records.
			 */
			Assert(prev_lsn == InvalidXLogRecPtr || prev_lsn <= change->lsn);
```

（`src/backend/replication/logical/reorderbuffer.c:2291-2296`）

**对 DDL 回放框架的含义**：只要 DDL 消息以 `REORDER_BUFFER_CHANGE_MESSAGE` 的形式进 ReorderBuffer，它就自动获得和 DML 一样的 LSN 序保证。框架**不需要自己实现排序** —— 这是「不要重复造轮子」的关键收益。

`REORDER_BUFFER_CHANGE_MESSAGE` 是内置的 change 类型：

```c
// src/include/replication/reorderbuffer.h:50-55
typedef enum ReorderBufferChangeType
{
	REORDER_BUFFER_CHANGE_INSERT,
	REORDER_BUFFER_CHANGE_UPDATE,
	REORDER_BUFFER_CHANGE_DELETE,
	REORDER_BUFFER_CHANGE_MESSAGE,
```

（`src/include/replication/reorderbuffer.h:50-56`）

### 积木四：事务边界 —— DDL 消息不能被提前看到

`ReorderBufferProcessTXN()` 的结构是「先 begin，再逐条 change，最后 commit」：

```c
// src/backend/replication/logical/reorderbuffer.c:2261-2269
		if (!streaming)
		{
			if (rbtxn_is_prepared(txn))
				rb->begin_prepare(rb, txn);
			else
				rb->begin(rb, txn);
		}

		ReorderBufferIterTXNInit(rb, txn, &iterstate);
```

（`src/backend/replication/logical/reorderbuffer.c:2261-2269`）

commit 在所有 change 发完之后：

```c
// src/backend/replication/logical/reorderbuffer.c:2659-2660
			else
				rb->commit(rb, txn, commit_lsn);
```

（`src/backend/replication/logical/reorderbuffer.c:2660`）

**这里有个关键点：`rb->begin` / `rb->commit` 是输出插件的回调，由插件自己决定发什么。**

输出插件回调表 `OutputPluginCallbacks` 定义在 `src/include/replication/output_plugin.h:216`，`LogicalDecodingContext` 本身定义在 `src/include/replication/logical.h:33`。

也就是说：**「事务边界」不是 ReorderBuffer 强加的，是输出插件通过 begin/commit 回调自己表达的。** 框架要保证「DDL 不在事务中间被看到」，就得让 DDL 消息走 `rb->message` 回调（事务性消息），而不是走非事务性消息路径。

非事务性消息在 `pgoutput_message()` 里是单独处理的：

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

（`src/backend/replication/pgoutput/pgoutput.c:1743-1752`）

**非事务性消息根本不带 BEGIN/COMMIT 包裹** —— 它在订阅端是「裸奔」的，apply worker 收到就执行。所以 DDL 复制**必须用事务性消息**，否则一条 `ALTER TABLE` 会在订阅端脱离事务上下文落地，失败时连回滚的机会都没有。

解码侧的对应入口是 `logicalmsg_decode()`（`src/backend/replication/logical/decode.c:585`）：

```c
// src/backend/replication/logical/decode.c:611-617
	if (message->transactional &&
		!SnapBuildProcessChange(builder, xid, buf->origptr))
		return;
	else if (!message->transactional &&
			 (SnapBuildCurrentState(builder) != SNAPBUILD_CONSISTENT ||
			  SnapBuildXactNeedsSkip(builder, buf->origptr)))
		return;
```

（`src/backend/replication/logical/decode.c:610-616`）

事务性消息要参与快照构建，非事务性消息要求解码器已经到达 `SNAPBUILD_CONSISTENT` 状态。

## 幂等：对象已存在怎么办

订阅端重放 DDL，最常见的失败是「对象已经存在」。原文没有展开这一层，但它是框架必须处理的。

先看 PG 18 自己在建表时的处理。`heap_create_with_catalog()`（`src/backend/catalog/heap.c:1432`）在真正建表之前会先查一遍：

```c
// src/backend/catalog/heap.c:1486-1490
	existing_relid = get_relname_relid(relname, relnamespace);
	if (existing_relid != InvalidOid)
		ereport(ERROR,
				(errcode(ERRCODE_DUPLICATE_TABLE),
				 errmsg("relation \"%s\" already exists", relname)));
```

（`src/backend/catalog/heap.c:1486-1490`）

**PG 自己不会「幂等地跳过」一个已存在的表** —— 它直接报错。`CREATE TABLE` 用的是 `ERRCODE_DUPLICATE_TABLE`（SQLSTATE 42P07），`CREATE TYPE` 用的则是 `ERRCODE_DUPLICATE_OBJECT`（`src/backend/catalog/heap.c:1504-1506`）。

这意味着**幂等必须由 DDL 回放框架自己实现**，有三条路：

### 路线 A：先查存在性，再决定跳过还是执行

订阅端在 replay 前先查 catalog，判断对象是否已存在。代价是**要写一套「对象存在性判定」逻辑**，而 DDL 的种类很多（表、索引、序列、函数、类型……），每种都要判。

**这条路最难**：判定逻辑写漏一种，幂等性就有洞。

### 路线 B：捕获错误码，映射成「已存在」

执行 DDL，捕获 PG 抛出的错误码，把它翻译成「对象已存在 → 跳过」。

这条路比路线 A 健壮得多 —— **错误码是 PG 自己维护的语义契约**，比自己重写一遍存在性判定可靠。

但它有个前提：**这个判定只能在 SQL 层做**。`pg_parse_query()`（`src/backend/tcop/postgres.c:604`）+ 执行是 PG 原生的执行路径，错误码是标准的 SQLSTATE，跨方言也还好映射。

### 路线 C：用事务性消息 + 提交边界做幂等

这是最优雅但要求最高的：**把「目标状态」而不是「动作」传过去**。DDL 消息携带的是「我要建这张表，表结构长这样」，订阅端比对现状，差异部分才动手。

代价是**要实现一套 schema diff**。表少列、多列、类型不同、默认值不同、约束不同……这个 diff 比存在性判定难一个数量级。

### 三条路的取舍

| 路线 | 实现难度 | 覆盖 DDL 种类 | 失败信息 |
| --- | --- | --- | --- |
| A：先查存在性 | 中 | 差（漏一种就有洞） | 自己编的 |
| B：捕获错误码 | 低 | 好（PG 的语义契约） | 保留 PG 原文 |
| C：schema diff | 高 | 好 | 差异描述 |

**推荐 B**。理由是它把「判断」这件事外包给了 PG 自己 —— PG 知道 `CREATE TABLE` 和 `CREATE TYPE` 的「已存在」是不同的错误码、不同的细节，而自定义判定逻辑很难覆盖得这么全。

**B 路线有个前提条件**：replay 必须在**独立的语句级事务**里跑。`pg_parse_query()` 返回的是语法树列表，执行时如果用 `exec_simple_query()`（`src/backend/tcop/postgres.c:1012`）那样的流程，每条语句有自己的隐式事务，捕获错误码才有意义。

### 「重放后对象已存在」的正确语义

这里有个容易想错的地方：**「已存在 → 跳过」不等于「幂等」。**

真正的幂等要求「执行两次的结果 = 执行一次的结果」。但 `CREATE TABLE` 的「已存在 → 跳过」只保证了**不报错**，不保证**结构一致**。

如果第一次 replay 成功建了表，但事务后来回滚了，第二次 replay 时表不存在，会正常执行 —— 这没问题。
如果第一次 replay 建了表**但结构是错的**（比如源端中途改过列），第二次 replay 时「已存在 → 跳过」，错误的结构就**永久留下了**。

**所以「已存在 → 跳过」的幂等只在「第一次一定成功」的前提下成立。** 而这个前提正是路线 B 最脆弱的地方：DDL 执行到一半失败（比如第 3 条语句报错），前两条已经生效了。

**补救办法是让整条 DDL 在订阅端处于同一个事务里。** PG 的 `exec_simple_query()` 对多语句查询是逐条执行的，每条一个事务；而 `pg_parse_query()` 拿回的是**语法树列表**，框架完全可以自己控制事务边界，把整批语句包在一个事务里。

**这个取舍值得强调：事务边界的粒度直接决定了幂等的强度。**

## 失败重试的语义

DDL replay 失败了怎么办？这涉及三个层面。

### 第一层：WAL 层面的原子性

事务性 DDL 消息随源库事务一起提交或回滚。`LogLogicalMessage()` 在 `transactional = true` 时会强制分配 xid：

```c
// src/backend/replication/logical/message.c:52-56
	if (transactional)
	{
		Assert(IsTransactionState());
		GetCurrentTransactionId();
	}
```

（`src/backend/replication/logical/message.c:54-59`）

**这保证了源端回滚时，DDL 消息也从 WAL 里消失** —— 订阅端永远不会看到一条「源端已回滚」的 DDL。

### 第二层：订阅端事务层面的原子性

订阅端 apply worker 收到 DDL 后，在**它自己的事务**里重放。这一层的原子性完全由框架实现决定：

- 整条 DDL 一个事务 → 失败全回滚，重试是干净的
- 每条语句一个事务 → 部分生效，重试会遇到「已存在」

**这就是路线 B 的幂等必须配合「整条 DDL 一个事务」的原因。** 如果拆成逐语句事务，部分生效后重试就会撞上「已存在」，而跳过又可能留下不一致。

### 第三层：复制槽层面的重放

最外层是逻辑复制槽的机制。DDL replay 失败后，订阅端的 apply worker 会停在那里等人工处理，而不是跳过去。

PG 18 的 apply worker 对消息的处理是同步的 —— `LOGICAL_REP_MSG_MESSAGE` 那个 `case` 里直接 `break`，什么都不做（`src/backend/replication/logical/worker.c:3457-3465`）。但如果框架自己实现了 DDL replay 的错误处理，**失败后必须显式决定：停下还是跳过**。

**「停下」是正确的默认选择。** 跳过意味着订阅端的 schema 已经和源端不一致，后续所有 DML 都可能落到错的列上 —— 而这种错误往往在很久之后才暴露，排查成本极高。

PG 18 内置 apply worker 里有一个现成的模式可以参考 —— 消息分发的骨架：

```c
// src/backend/replication/logical/worker.c:3445-3447
		case LOGICAL_REP_MSG_RELATION:
			apply_handle_relation(s);
			break;
```

（`src/backend/replication/logical/worker.c:3445-3447`）

以及流式事务的分发逻辑里对 `LOGICAL_REP_MSG_RELATION` / `LOGICAL_REP_MSG_TYPE` 的特殊处理 —— 这两类消息**必须由 leader apply worker 和 parallel apply worker 都处理**，因为它们改的是元数据：

```c
// src/backend/replication/logical/worker.c:546-549
 * Exception: If the message being processed is LOGICAL_REP_MSG_RELATION
 * or LOGICAL_REP_MSG_TYPE, return false even if the message needs to be sent
 * to a parallel apply worker.
 */
```

（`src/backend/replication/logical/worker.c:546-549`）

**DDL 消息在语义上和 RELATION / TYPE 消息是同一类的** —— 都改元数据，都必须在 leader 上处理，都不能交给并行 worker。所以框架实现 DDL replay 时，**必须把 DDL 消息排除在并行 apply 之外**，否则会出现 leader 和 worker 同时改 schema 的竞态。

## 怎么验证：三条链路的可复现实验

这一节是能照着跑的命令，用来验证上面每一条推论。

### 验证一：事务性消息的提交边界

```bash
# 源库：建一个逻辑槽
psql -c "SELECT pg_create_logical_replication_slot('ddl_slot','pgoutput');"
```

```sql
-- 源库：在事务里发一条消息，然后回滚
BEGIN;
SELECT pg_logical_emit_message(true, 'ddl', 'ALTER TABLE t ADD COLUMN x int');
ROLLBACK;
```

```bash
# 读槽：回滚的消息不会出现
pg_recvlogical -d pubsrc -S ddl_slot --start -f - --no-loop
```

**预期**：看不到任何消息。因为事务性消息随事务回滚从 WAL 里消失了。这验证了「源端回滚 → 订阅端看不到」这条保证。

把 `ROLLBACK` 换成 `COMMIT`，消息就会出现，且带 BEGIN/COMMIT 包裹。

### 验证二：对象已存在的错误码

```sql
-- 订阅端
CREATE TABLE t(id int primary key);
CREATE TABLE t(id int primary key);
```

**预期报错**：

```
ERROR:  relation "t" already exists
```

对应的 SQLSTATE 是 `42P07`（`ERRCODE_DUPLICATE_TABLE`，源码在 `src/backend/catalog/heap.c:1489`）。这验证了路线 B 依赖的「PG 自己会抛可识别的错误码」。

### 验证三：事务内 DDL 与 DML 的顺序

```sql
-- 源库
BEGIN;
CREATE TABLE t(id int primary key, v text);
INSERT INTO t VALUES (1, 'a');
COMMIT;
```

用 `pg_recvlogical` 读 pgoutput 槽，**观察输出的顺序**：

```
BEGIN 712 3/4 ... lsn: 0/16B3748
table public.t: ... id: v:
BEGIN ... (INSERT)
table public.t: id: v:
INSERT 0 1
COMMIT
```

关键在于 **RELATION 消息（描述表结构）一定在 INSERT 之前**。这就是 `ReorderBufferProcessTXN()` 里那圈归并排序在起作用。

### 验证四：非事务性消息没有 BEGIN 包裹

```sql
-- 源库
SELECT pg_logical_emit_message(false, 'ddl', 'ALTER TABLE t ADD COLUMN y int');
```

**预期**：pgoutput 输出里这条消息**前面没有 BEGIN、后面没有 COMMIT**。它是一条裸消息。

这就是为什么 DDL 复制**必须用事务性消息** —— 非事务性消息在订阅端脱离事务上下文，失败时无法回滚。

## 取舍：三条设计路线的对比

把上面的分析收拢成三条完整的设计路线：

| 路线 | DDL 怎么传 | 幂等怎么做 | 顺序保证 | 复杂度 |
| --- | --- | --- | --- | --- |
| ① 原始 SQL + 事务性消息 + 错误码映射 | 原始 SQL 文本 | 捕获 `duplicate_table` 跳过 | ReorderBuffer LSN 序，白送 | 中 |
| ② 结构化 DDL 事件 | `CollectedCommand` 结构 | schema diff 后执行 | 需要自己保证 | 高 |
| ③ 捕获 DDL 但不落 WAL，走旁路队列 | 系统表队列 | 同上 | 需要自己保证 | 中高 |

**路线 ① 是推荐方案**，理由有三：

**第一，顺序保证是白送的。** 只要走 ReorderBuffer，DDL 与 DML 的相对顺序就由 LSN 序决定，不需要框架自己实现排序。路线 ② 和 ③ 都要自己解决「DDL 和 DML 谁先谁后」，而这个问题的正确答案是「和源端一致」—— 也就是 LSN 序。

**第二，幂等可以外包给 PG 的错误码。** 路线 ② 的 schema diff 复杂度极高，且要覆盖所有 DDL 种类。

**第三，跨方言扩展的代价最低。** 原文框架的核心动机是「后续可能会有其他数据库模式需要进行适配」。路线 ① 里，「原始 SQL 文本」这个中间表示是**方言中立的** —— PG 方言直接 `pg_parse_query`，TSQL 方言走 bbf 的 parse，两边共用同一个「传原始 SQL」的通道。

**路线 ① 的代价**是跨方言时原始 SQL 不一定能在另一端解析成功。但这个代价是可以接受的 —— 因为框架已经为每个方言准备了独立的 adapter，`execute_ddl` 本来就是按方言分派的。

### 路线 ① 的实现清单

按 PG 18 的积木，一个最小可用的实现需要：

1. **捕获端**：`ProcessUtility_hook`（`src/backend/tcop/utility.c:70`）拿原始 SQL；
2. **编码端**：自写输出插件，把 DDL 文本包成 `REORDER_BUFFER_CHANGE_MESSAGE`（`src/include/replication/reorderbuffer.h:55`）类型的 change，`transactional = true`；
3. **解码端**：`rb->message` 回调里收到 DDL 文本；
4. **传输端**：`logicalrep_write_message()`（`src/backend/replication/logical/proto.c:640`）的协议格式 —— 但**必须自己实现订阅端的 apply**，因为内置 apply worker 忽略 `LOGICAL_REP_MSG_MESSAGE`（`src/backend/replication/logical/worker.c:3457-3465`）；
5. **重放端**：`pg_parse_query()`（`src/backend/tcop/postgres.c:604`）+ 执行，整条 DDL 包在一个事务里；
6. **幂等**：捕获 `ERRCODE_DUPLICATE_TABLE` 映射为「已存在 → 跳过」；
7. **顺序约束**：DDL 消息必须走 leader apply worker，不能交给并行 worker（参照 `LOGICAL_REP_MSG_RELATION` 的处理，`src/backend/replication/logical/worker.c:546-549`）。

## 坑与校验清单

**坑一：以为 `LOGICAL_REP_MSG_MESSAGE` 能直接用。** PG 18 内置 apply worker 明确忽略它（`src/backend/replication/logical/worker.c:3461-3464`）。要用它承载 DDL，**订阅端必须自己写 apply 逻辑**。

**坑二：用非事务性消息传 DDL。** 非事务性消息没有 BEGIN/COMMIT 包裹（`src/backend/replication/pgoutput/pgoutput.c:1743-1752`），在订阅端脱离事务上下文。DDL 必须用事务性消息。

**坑三：把 DDL 消息交给并行 apply worker。** DDL 改的是元数据，必须和 `LOGICAL_REP_MSG_RELATION` 一样只在 leader 上处理，否则 leader 和 worker 抢同一张表的 schema。

**坑四：逐语句提交破坏幂等。** 多条 DDL 里第 3 条失败时，前 2 条已经生效。整条 DDL 必须在**一个事务**里，否则「已存在 → 跳过」的幂等只是「不报错」，不是「结果一致」。

**坑五：以为「已存在 → 跳过」等于幂等。** 只有在「第一次一定成功」的前提下才成立 —— 参见上面「重放后对象已存在」一节。

**坑六：忘了 origin 过滤。** pgoutput 的 origin 过滤会丢掉来自特定 origin 的变更：

```c
// src/backend/replication/pgoutput/pgoutput.c:1772-1772
	if (data->publish_no_origin && origin_id != InvalidRepOriginId)
```

（`src/backend/replication/pgoutput/pgoutput.c:1772`）

如果 DDL 复制链路本身走 origin 机制，**DDL 消息也可能被过滤掉**。校验时记得检查 `publish_no_origin` 的取值。

**校验清单**：

```sql
-- 1. 确认槽在正常推进（源库）
SELECT slot_name, active, confirmed_flush_lsn FROM pg_replication_slots;

-- 2. 确认消息是事务性的（源库）—— 观察 BEGIN/COMMIT 是否包裹
--    pg_recvlogical -d pubsrc -S ddl_slot --start -f -

-- 3. 确认订阅端没有报错停住（订阅端）
SELECT subname, srsubstate, srsublsn FROM pg_subscription_rel;
SELECT * FROM pg_stat_subscription;

-- 4. 确认两端 schema 一致（两端各跑）
SELECT column_name, data_type, is_nullable, column_default
FROM information_schema.columns
WHERE table_name = 't' ORDER BY ordinal_position;

-- 5. 确认 DDL 失败时是「停住」而不是「跳过」
--    看订阅端日志里的 ERROR，以及 pg_stat_subscription 的状态
```

**第 5 步最关键**：DDL replay 失败后的行为，决定了「不一致」是**立刻暴露**还是**静默积累**。静默积累的代价极高 —— 表结构错位之后，所有后续 DML 都可能写进错的列，而且要等到某天数据对不上才发现。

## 小结

这个 DDL 回放框架的设计约束，最终都可以落到 PG 18 的具体位置上：

| 框架约束 | PG 18 的落点 |
| --- | --- |
| 捕获原始 DDL | `ProcessUtility_hook`（`src/backend/tcop/utility.c:70`） |
| DDL 随事务提交/回滚 | `LogLogicalMessage()` 的 `transactional` 标志（`src/backend/replication/logical/message.c:54-59`） |
| 事务内 DDL 与 DML 的顺序 | `ReorderBufferProcessTXN()` 的 k 路归并（`src/backend/replication/logical/reorderbuffer.c:2214`） |
| DDL 不在事务中间被看到 | 输出插件的 begin/commit 回调边界（`src/backend/replication/logical/reorderbuffer.c:2261-2269`、`:2660`） |
| 对象已存在的幂等 | PG 自己的 `ERRCODE_DUPLICATE_TABLE`（`src/backend/catalog/heap.c:1489`） |
| DDL 失败时的行为 | 参照 `LOGICAL_REP_MSG_RELATION` 的 leader-only 处理（`src/backend/replication/logical/worker.c:546-549`） |

**三个最容易被低估的设计点**：

**第一，顺序保证是免费的，但只在走 ReorderBuffer 时免费。** 框架不需要自己排序 —— 但也意味着**不能绕开 ReorderBuffer 自己搞一套队列**，否则顺序保证就没了。

**第二，幂等强度取决于事务边界的粒度。** 「已存在 → 跳过」只是不报错；真正的幂等要求整条 DDL 在订阅端是一个事务。

**第三，DDL 消息必须走 leader apply worker。** 这是 DDL 与 `RELATION`/`TYPE` 消息的共同约束，漏了会导致 leader 和并行 worker 抢 schema。
