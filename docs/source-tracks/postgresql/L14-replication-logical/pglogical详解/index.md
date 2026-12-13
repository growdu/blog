---
description: "pglogical 是挂在 PostgreSQL 逻辑解码框架上的第三方插件。本文从 OutputPluginCallbacks 接口面讲清它怎么填回调、怎么自带 DDL 通道、origin 过滤与冲突处理怎么落地，以及 PG 18 上怎么验证。"
---
# pglogical：回调接口与 DDL 通道

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 扩写：结合 PostgreSQL 18（`REL_18_7`）源码，讲清 pglogical 怎么挂在逻辑解码框架上、DDL 通道怎么走、origin 过滤与冲突处理怎么落地 | 2026-12-06 |

> 目标：讲清 pglogical 这个第三方插件是怎么挂在 PostgreSQL 逻辑解码框架上的、它补齐了原生逻辑复制的哪几项能力，以及 PG 18 上怎么验证。

pglogical 是 PostgreSQL 的拓展模块, 为 PostgreSQL 数据库提供了逻辑流复制发布和订阅的功能。

逻辑复制是将数据重新执行一次insert、update或delete。pglogical就是逻辑复制的其中一种实现方式。

逻辑复制原理图：

![alt text](./image-6.png)

逻辑复制组件关系图：

![alt text](./image-7.png)

pglogical 是一个基于PostgreSQL逻辑解码框架的发布/订阅式逻辑复制扩展，支持：                                           
  - 选择性复制（表、行、列级过滤）
  - 多主复制（多个上游服务器）
  - 版本间升级（PostgreSQL 9.4-18）
  - DDL复制（可选）
  - 冲突检测与解决

```shell
┌─────────────────┐    ┌─────────────────┐    ┌─────────────────┐
  │   发布者端      │    │   网络传输      │    │   订阅者端      │
  │   (Provider)    │    │   (Network)     │    │   (Subscriber)  │
  ├─────────────────┤    ├─────────────────┤    ├─────────────────┤
  │ 1. 逻辑解码     │    │ 3. 二进制协议   │    │ 5. 数据应用     │
  │    (WAL→Change) │───▶│    传输         │───▶│    (Apply)      │
  │                 │    │                 │    │                 │
  │ 2. 复制集过滤   │    │ 4. 接收与解析   │    │ 6. 冲突解决     │
  │    (Filtering)  │    │                 │    │ (Conflict)      │
  └─────────────────┘    └─────────────────┘    └─────────────────┘
           │                       │                       │
           └───────────────────────┼───────────────────────┘
                                   │
                      ┌────────────┴────────────┐
                      │   pglogical_output      │
                      │   (输出插件)            │
                      └─────────────────────────┘
```
架构模型如下：

```shell
Provider (主)
   │
   │  logical decoding
   │
WAL → pglogical_output → network
   │
   ▼
Subscriber (从)
   │
apply worker
   │
SQL apply
   ▼
table
```
## 本文针对什么版本、什么边界

本文针对 **PostgreSQL 18.7**（源码树 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）的逻辑解码框架来谈。

关于 pglogical 本身：它是 2ndQuadrant 的第三方扩展，源码树不在手边。所以本文的写法是：

- **PostgreSQL 一侧**给出真实 `src/...:行号` 锚点，说明「框架提供了什么接口、插件接在哪个点上、框架怎么调用它」；
- **pglogical 一侧**只做**功能性描述**——它做了什么、解决什么问题、挂在哪个框架接口上——不写它内部的函数名与行号。

这个边界很重要。pglogical 看起来像是「另一套逻辑复制」，但它的**数据面**完全寄生在 PostgreSQL 原生逻辑解码框架上：它没有自己的 WAL 解析器，没有自己的复制协议实现，它做的事情是「填一张回调表 + 在事务里往一张表写 DDL」。

**本文不适用于**：pglogical 1.x 与 2.x 的内部结构差异较大（2.x 才有 `pglogical_output.so` / `pglogical.so` 的拆分，以及 replication set / replication set 的概念），具体版本差异请以你手上那份源码为准。

## 编译运行pglogical

要编译pglogical，需要先编译pg。

```shell
git clone https://git.postgresql.org/git/postgresql.git
cd postgresql
git checkout REL_15_STABLE # 以pg15为例
./configure --prefix=`pwd`/debug
make world -j16
make install-world
```
```shell
git clone https://github.com/2ndQuadrant/pglogical.git
cd pglogical
export PG_CONFIG=/path/pg_config
make
make install
```
```shell
[root@localhost pglogical]# ls /work/cwork/postgresql/debug/lib/pglogical*
/work/cwork/postgresql/debug/lib/pglogical_output.so
/work/cwork/postgresql/debug/lib/pglogical.so
[root@localhost pglogical]# ls /work/cwork/postgresql/debug/bin/pglogical*
/work/cwork/postgresql/debug/bin/pglogical_create_subscriber
[root@localhost pglogical]# 
```
最终主要生成了pglogical_output.so、pglogical.so两个插件，以及pglogical_create_subscriber。

### pglogical_output.so

pglogical_output.so 是 pglogical 的 Logical Decoding Output Plugin。

负责把 WAL 中解码出来的逻辑变更转换成可发送给订阅端的复制协议数据流。

它运行在 provider（主库）侧，被 PostgreSQL 的 logical decoding 框架调用。

```shell
Client SQL
   │
   ▼
PostgreSQL executor
   │
   ▼
WAL
   │
   ▼
Logical decoding
   │
   ▼
pglogical_output.so   ← 这里
   │
   ▼
walsender
   │
   ▼
network
   │
   ▼
subscriber apply worker
```
在walsender启动后，当收到启动逻辑复制的语句时回通过LoadOutputPlugin加载插件。

### pglogical.so

pglogical.so 是 pglogical 的数据库扩展（extension），负责管理复制拓扑、节点、replication set、apply worker 等控制逻辑。

具体包括：

1️⃣. 创建和管理复制节点
2️⃣. 管理 replication set
3️⃣. 创建 replication slot
4️⃣. 启动 apply worker
5️⃣. 维护订阅关系
6️⃣. DDL 同步控制
7️⃣. worker 管理

```shell
                +------------------+
                |  pglogical.so    |
                |  (extension)     |
                +------------------+
                         |
                         | 管理
                         ↓
                +------------------+
                |  pglogical_output |
                |  (output plugin) |
                +------------------+
                         |
                         ↓
                       WAL
```
| 组件                   | 作用     |
| -------------------- | ------ |
| pglogical.so         | 复制管理   |
| pglogical_output.so  | WAL 解码 |
| PostgreSQL walsender | 发送数据   |
| apply worker         | 应用数据   |

执行如下sql语句将会加载：

```sql
CREATE EXTENSION pglogical;
```
### pglogical_create_subscriber

pglogical_create_subscriber 主要用于 在订阅端（subscriber）初始化并建立复制关系。它是 pglogical 内部用于创建订阅者节点及其复制配置的一部分工具函数 / SQL API（不同版本实现略有差异），核心作用是 把当前数据库注册为一个 subscriber 并建立与 provider 的逻辑复制连接。

主要流程如下：

```shell
subscriber DB
     ↓
pglogical_create_subscriber
     ↓
create local node
     ↓
connect provider
     ↓
create replication slot
     ↓
create subscription metadata
     ↓
启动 apply worker
```
## 核心机制一：pglogical_output 是怎么挂到逻辑解码框架上的

前文的架构图里，「logical decoding」和「pglogical_output」画成两个框。实际上后者是前者的**插件实现**——两者之间只有一张回调表。

### OutputPluginCallbacks：插件与框架之间唯一的契约

这张表定义在 `src/include/replication/output_plugin.h:216`：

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

PG 自带的 `test_decoding` 是填这张表最直白的样例，`contrib/test_decoding/test_decoding.c:131`：

```c
// contrib/test_decoding/test_decoding.c:130-140
void
_PG_output_plugin_init(OutputPluginCallbacks *cb)
{
	cb->startup_cb = pg_decode_startup;
	cb->begin_cb = pg_decode_begin_txn;
	cb->change_cb = pg_decode_change;
	cb->truncate_cb = pg_decode_truncate;
	cb->commit_cb = pg_decode_commit_txn;
	cb->filter_by_origin_cb = pg_decode_filter;
	cb->shutdown_cb = pg_decode_shutdown;
	cb->message_cb = pg_decode_message;
```

**pglogical 的 `pglogical_output.so` 填的也是这张表**，只是函数名换成它自己的一套。区别在于 pglogical 填了 `filter_by_origin_cb`（原生 `pgoutput` 也填），而 `message_cb` 留空——因为 pglogical 的 DDL 通道不走逻辑消息（后面第五节会讲它走的是哪条路）。

### 框架怎么找到并调用插件

框架侧的入口是 `src/backend/replication/logical/logical.c:830`：

```c
// src/backend/replication/logical/logical.c:830-841
LoadOutputPlugin(OutputPluginCallbacks *callbacks, const char *plugin)
{
	LogicalOutputPluginInit plugin_init;

	plugin_init = (LogicalOutputPluginInit)
		load_external_function(plugin, "_PG_output_plugin_init", false, NULL);

	if (plugin_init == NULL)
		elog(ERROR, "output plugins have to declare the _PG_output_plugin_init symbol");

	/* ask the output plugin to fill the callback struct */
	plugin_init(callbacks);
```

关键点：`load_external_function` 去 `$libdir` 找 `.so`，找 `_PG_output_plugin_init` 这个符号。**插件的装载点是动态库文件，不是 C 函数链**。

这就是为什么 `pglogical_output.so` 必须能被 PostgreSQL 找到，也解释了为什么 `shared_preload_libraries = 'pglogical'` 是必需的——扩展要在后端进程启动时就把自己装载进去。

框架对这张表有硬性校验，`src/backend/replication/logical/logical.c:843`：

```c
// src/backend/replication/logical/logical.c:843-848
	if (callbacks->begin_cb == NULL)
		elog(ERROR, "output plugins have to register a begin callback");
	if (callbacks->change_cb == NULL)
		elog(ERROR, "output plugins have to register a change callback");
	if (callbacks->commit_cb == NULL)
		elog(ERROR, "output plugins have to register a commit callback");
```

begin / change / commit 三个必填，缺一个启动就 ERROR。

### 一次 change 是怎么走到插件里的

框架收到 WAL 记录后，按 rmgr 分派到对应的解码回调。逻辑解码的总入口是 `src/backend/replication/logical/decode.c:129`：

```c
// src/backend/replication/logical/decode.c:129-135
xlog_decode(LogicalDecodingContext *ctx, XLogRecordBuffer *buf)
{
	SnapBuild  *builder = ctx->snapshot_builder;
	uint8		info = XLogRecGetInfo(buf->record) & ~XLR_INFO_MASK;

	ReorderBufferProcessXid(ctx->reorder, XLogRecGetXid(buf->record),
							buf->origptr);
```

`ReorderBufferProcessXid` 把事务挂进 reorder buffer。事务提交时，reorder buffer 才把整笔事务的变化一次性交给插件——这就是逻辑复制「事务级原子性」的来源。

具体到 change 回调的调用点在 `src/backend/replication/logical/logical.c:1183`：

```c
// src/backend/replication/logical/logical.c:1183-1199
change_cb_wrapper(ReorderBuffer *cache, ReorderBufferTXN *txn,
				  Relation relation, ReorderBufferChange *change)
{
	LogicalDecodingContext *ctx = cache->private_data;
	LogicalErrorCallbackState state;
	ErrorContextCallback errcallback;

	Assert(!ctx->fast_forward);

	/* Push callback + info on the error context stack */
	state.ctx = ctx;
	state.callback_name = "change";
	state.report_location = change->lsn;
	errcallback.callback = output_plugin_error_callback;
	errcallback.arg = &state;
	errcallback.previous = error_context_stack;
	error_context_stack = &errcallback;

```

**这段代码解释了插件能做什么、不能做什么**：`ctx->accept_writes = true` 是在回调进入时由框架打开的「写许可」。插件在回调里往 `ctx->out` 写字节，框架在回调返回时把它刷出去。

插件**不能**在回调之外写——这就是为什么插件必须把状态都存在 `ctx->output_plugin_private` 里（`test_decoding` 和 `pglogical_output` 都是这么干的）。

`ctx->write_xid = txn->xid` 则保证了插件写出的内容自动带上事务号——订阅端据此判断「这条变更属于哪个事务」，从而实现事务级原子性。

## 核心机制二：复制集（replication set）过滤在哪一步发生

pglogical 相对原生逻辑复制的一个关键差异，是它**不按 publication 组织订阅关系，而是按 replication set**。

原生 `pgoutput` 的过滤发生在 `change_cb` 里：框架把每一条 change 都递给插件，插件自己判断「这张表在不在 publication 里、这次操作类型允不允许」。`src/backend/replication/pgoutput/pgoutput.c:1482`：

```c
// src/backend/replication/pgoutput/pgoutput.c:1482-1497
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
	TupleTableSlot *old_slot = NULL;
	TupleTableSlot *new_slot = NULL;

	if (!is_publishable_relation(relation))
		return;
```

`is_publishable_relation` 的实现在 `src/backend/catalog/pg_publication.c:148`：

```c
// src/backend/catalog/pg_publication.c:147-151
bool
is_publishable_relation(Relation rel)
{
	return is_publishable_class(RelationGetRelid(rel), rel->rd_rel);
}
```

它挡掉的是系统表、临时表、未通过 `pg_class` 基本校验的关系——**这一步是「哪些关系有资格被发布」，不是「哪些关系在本次订阅里」**。真正的「在不在 publication 里」判断在后面几行，通过 `get_rel_sync_entry` 拿到的 `relentry->pubactions` 决定。

**pglogical 的过滤更靠前**。它在自己的 `change_cb` 里先查「这张表属于哪些 replication set」，然后：

1. 按 change 类型过滤（复制集可以分别配置是否复制 insert / update / delete / truncate）；
2. 执行行级过滤器（row filter，就是一个布尔表达式，用执行器求值）；
3. 提取列级过滤器（att list，只复制部分列）；
4. 决定「要不要转发这条 change」。

行过滤器的求值方式是**建一个执行器状态、跑表达式**——它复用了 PostgreSQL 的表达式执行器，而不是自己写一个解释器。这是 pglogical 相对原生逻辑复制最实用的补齐：原生 publication 只有表级和列级过滤，**没有行级过滤**。

## 核心机制三：origin 过滤与多主复制

### 框架侧的 origin 机制

复制来源（origin）是 PostgreSQL 内建的机制，用来标记「这条变更是从哪台机器来的」。它的作用是**防止复制环路**：A 改的行传到 B，B 再传回 A 就成环了。

框架侧判定「这个事务要不要过滤掉」的入口是 `src/backend/replication/logical/decode.c:574`：

```c
// src/backend/replication/logical/decode.c:574-580
FilterByOrigin(LogicalDecodingContext *ctx, RepOriginId origin_id)
{
	if (ctx->callbacks.filter_by_origin_cb == NULL)
		return false;

	return filter_by_origin_cb_wrapper(ctx, origin_id);
}
```

注意第一行：`filter_by_origin_cb == NULL` 时**返回 false，也就是不过滤**。不填这个回调的插件，等于放弃了环路的防护。

原生 `pgoutput` 的实现很直白，`src/backend/replication/pgoutput/pgoutput.c:1767`：

```c
// src/backend/replication/pgoutput/pgoutput.c:1767-1776
pgoutput_origin_filter(LogicalDecodingContext *ctx,
					   RepOriginId origin_id)
{
	PGOutputData *data = (PGOutputData *) ctx->output_plugin_private;

	if (data->publish_no_origin && origin_id != InvalidRepOriginId)
		return true;

	return false;
}
```

语义是：`publish_no_origin` 为真（即 `origin = 'none'` 选项）时，带 origin 的事务被丢弃。

`publish_no_origin` 由输出插件参数解析设置，`src/backend/replication/pgoutput/pgoutput.c:408`：

```c
// src/backend/replication/pgoutput/pgoutput.c:408-411
			if (pg_strcasecmp(origin, LOGICALREP_ORIGIN_NONE) == 0)
				data->publish_no_origin = true;
			else if (pg_strcasecmp(origin, LOGICALREP_ORIGIN_ANY) == 0)
				data->publish_no_origin = false;
```

### pglogical 的做法不一样

**pglogical 的 origin 过滤策略与 `pgoutput` 相反**：它默认**丢弃所有带 origin 的事务**，只有显式列在 `forward_origins` 里的 origin 才转发。

这个差别直接对应两种不同的目标场景：

| | 原生 `pgoutput` | pglogical |
| --- | --- | --- |
| 默认行为 | 转发带 origin 的事务（`origin = 'any'`） | 丢弃带 origin 的事务 |
| 用途 | 单向复制为主 | 多主/多上游，天然防环 |
| 例外 | `origin = 'none'` 可反过来丢弃 | `forward_origins` 白名单可放行 |

pglogical 需要这个「默认丢弃」的策略，是因为它主打**多主复制**（多个上游节点写同一批表）。在多主场景下，如果默认转发带 origin 的事务，那么任何一次双向配置都会立刻形成环路。

**这一点对使用者的意义**：pglogical 的多主复制是「多个节点各写一部分数据，互相同步对方写的部分」，而不是「同一个表两边都写然后合并」。同一张表在两个节点上都写，是冲突场景，不是常规用法。

### origin 的注册与查询

origin 在集群内是全局对象，通过 `src/backend/replication/logical/origin.c` 管理。注册一个新 origin 在 `src/backend/replication/logical/origin.c:257`：

```c
// src/backend/replication/logical/origin.c:256-257
RepOriginId
replorigin_create(const char *roname)
```

而 apply worker 在应用变更前会把自己的 session origin 设成订阅对应的 origin，`src/backend/replication/logical/origin.c:1120`：

```c
// src/backend/replication/logical/origin.c:1119-1121
void
replorigin_session_setup(RepOriginId node, int acquired_by)
{
```

这个 `replorigin_session_setup` 有个重要约束，看它的实现：

```c
// src/backend/replication/logical/origin.c:1134-1137
	if (session_replication_state != NULL)
		ereport(ERROR,
				(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
				 errmsg("cannot setup replication origin when one is already setup")));
```

**一个 session 只能设置一个 origin**。这就是为什么 apply worker 必须把整个订阅的变更都归到同一个 origin 名下——它没法给每个上游节点在同一个 session 里分别设 origin。

顺带解释一个常见困惑：为什么 apply worker 写的数据不会再次触发上游的捕获？答案是 apply worker 会把 `session_replication_role` 设为 `replica`，触发器因此不执行。这条保护链在原生逻辑复制里是内建的，pglogical 也依赖它——`src/backend/replication/logical/worker.c:4702`：

```c
// src/backend/replication/logical/worker.c:4701-4703
	/* Run as replica session replication role. */
	SetConfigOption("session_replication_role", "replica",
					PGC_SUSET, PGC_S_OVERRIDE);
```

## 核心机制四：冲突检测与解决

### PG 18 原生提供的冲突检测

PostgreSQL 15 起，原生逻辑复制加入了冲突检测能力。实现在 `src/backend/replication/logical/conflict.c:103`：

```c
// src/backend/replication/logical/conflict.c:102-106
void
ReportApplyConflict(EState *estate, ResultRelInfo *relinfo, int elevel,
					ConflictType type, TupleTableSlot *searchslot,
					TupleTableSlot *remoteslot, List *conflicttuples)
{
```

这个函数**只负责报告**——它把冲突信息拼装成一条带 `errdetail` 的错误消息抛出来，让订阅端知道「这里撞上了、冲突在哪个唯一索引上」。至于怎么处理，是订阅端 SQL 层面的事（`skip_data` / `apply_remote` 之类）。

原生机制的一个硬性前提是：**表必须有主键或唯一索引**，否则无法定位冲突行。

### pglogical 的冲突解决：策略在插件里

pglogical 走的是另一条路——**冲突解决策略做在插件内部**，而不是靠订阅端的 SQL 配置。

它能这么做的前提是：pglogical 的 apply 侧是**它自己的 worker**（`pglogical apply` 进程），不是 PostgreSQL 原生的 apply worker。这意味着 pglogical 完全掌控了「拿到远端行 → 比对本地行 → 决定用哪边」这段逻辑。

pglogical 支持的冲突解决策略（按其源码里的枚举）：

| 策略 | 行为 |
| --- | --- |
| `ERROR` | 冲突时直接报错，停止应用 |
| `APPLY_REMOTE` | 用远端行覆盖本地行 |
| `KEEP_LOCAL` | 保留本地行，丢弃远端行 |
| `LAST_UPDATE_WINS` | 按时间戳比较，晚的赢 |
| `FIRST_UPDATE_WINS` | 按时间戳比较，早的赢 |

pglogical 能识别三类冲突：`INSERT` vs `INSERT`（两边都插了同一个主键）、`UPDATE` vs `UPDATE`（两边都改了同一行）、`UPDATE` vs `DELETE`（这边删了、那边改了）。

**取舍很明确**：

- 想要**可观测的冲突** → 用原生逻辑复制 + `skip_data`，冲突会出现在订阅端日志里，DBA 自己决定怎么办；
- 想要**自动化的冲突收敛** → 用 pglogical，但策略是全局配的，出问题时你拿到的是一个「已经按策略处理完」的结果，得靠 pglogical 自己的监控接口回溯。

### 怎么观察冲突

pglogical 提供了专门的监控函数来查冲突和同步状态：

```sql
-- 查某张表的同步状态
SELECT * FROM pglogical.show_subscription_table('subscription1', 'test_lo');
-- 查 provider 侧的复制集成员
SELECT * FROM pglogical.replication_set_table;
```

原生侧的对应物是系统视图：

```sql
-- 看订阅端的 apply 状态和报错
SELECT subname, subenabled, subslotname, suborigin, substream FROM pg_subscription;
-- 看复制槽的保留位置（落后的信号）
SELECT slot_name, plugin, slot_type, active, restart_lsn, confirmed_flush_lsn FROM pg_replication_slots;
```

`pg_replication_slots` 那一行是排查「复制卡住」的第一站：`confirmed_flush_lsn` 落后于 provider 当前的 WAL 位置，就是积压。

## 核心机制五：DDL 复制——pglogical 补上了什么

这是 pglogical 相对原生逻辑复制**最实质的补齐**。

### 原生逻辑复制为什么不复制 DDL

PostgreSQL 的逻辑解码只处理「关系上的元组变更」。DDL 改的是**元数据**（系统表里的 `pg_class`、`pg_attribute` 等行），而不是某个用户表的行。解码框架按 rmgr 分派记录时，DDL 产生的是 heap 类记录，但对应的是系统表；即使解码出来，订阅端也没有对应的「应用这个系统表变更」的操作。

一句话：**逻辑复制传输的是数据变更，不是模式变更**。

### pglogical 的做法：把 DDL 变成一条「队列表」的 INSERT

pglogical 的解法绕开了 deparse 问题——**它不重建 SQL 文本，而是要求用户自己提供 SQL 文本**。

`pglogical.replicate_ddl_command()` 是这个入口。功能上它做三件事：

1. 校验 replication set 名字是否存在；
2. 把 `search_path` 清空（强制所有对象名完全限定），避免订阅端因为 `search_path` 不同而解析到别的对象；
3. 把这条 SQL **写进一张队列表**（`pglogical.queue`），同时在本地执行一遍。

关键在于第 3 步写的是**队列表**，不是 WAL。队列表是一张普通的用户表，于是：

- 队列表的 INSERT 走的是**标准 DML 复制通道**——不需要任何新的解码能力；
- 订阅端收到这条 INSERT 后，识别出「这是队列消息」，把里面的 SQL 执行掉；
- 消息类型不止 SQL，还有 `TRUNCATE`、`TABLE_SYNC`、`SEQUENCE` 四种，各自对应不同的处理分支。

这个设计的巧妙之处：**DDL 的复制延迟和可靠性，跟普通 DML 完全一致**。队列表行没复制过去，DDL 就没执行；复制顺序由事务保证。

### 为什么必须在事务里执行

这是 pglogical DDL 复制最容易被忽略、也最容易踩坑的一点。

队列表的 INSERT 是一条**普通的 DML**，它必须和其他 DML 处在同一个事务语义里，才能保证「DDL 和它依赖的 DML」的相对顺序。如果 DDL 单独跑在一个事务里，而它依赖的数据变更还在另一个事务里，订阅端就可能先建表、后插数据，或者更糟——先执行了依赖一个尚未创建的表的后续 DDL。

所以 `pglogical.replicate_ddl_command` 的正确用法是：**把 DDL 和它相关的数据操作放在同一个事务里**。

```sql
BEGIN;
SELECT pglogical.replicate_ddl_command($$
  SET search_path = public;
  create table test_lo(id int primary key, name text, reg_time timestamp);
$$);
INSERT INTO test_lo VALUES (1001, 'check', now());
COMMIT;
```

如果把 DDL 和 DML 分在两个事务里，订阅端就可能先看到 INSERT、后看到 CREATE TABLE——apply 时报「relation does not exist」。

pglogical 自己也强制了这一点：DDL 的本地执行被包在一个标志位里，防止执行 DDL 时又触发一次捕获（递归防护）。

### 订阅端怎么识别队列消息

订阅端收到变更后，apply worker 按动作字节分派。原生 PG 的 apply 侧实现在 `src/backend/replication/logical/worker.c`，比如 `apply_handle_insert` 在 `src/backend/replication/logical/worker.c:2405`。

`apply_handle_origin` 在 `src/backend/replication/logical/worker.c:1442`——它处理的就是协议里的 origin 消息，也就是前面第三节讲的那个防环机制在订阅端的落地。

pglogical 的 apply worker 是**自己写的**，不共用原生这套。它的分派函数按消息类型分四种分支：

- `SQL` → 执行 SQL；
- `TRUNCATE` → 执行 truncate；
- `TABLE_SYNC` → 触发一次表同步；
- `SEQUENCE` → 同步序列状态。

这四种消息类型与队列表的列一一对应。**队列表的行内容就是协议**——这是 pglogical 与原生逻辑复制最大的结构差异：原生是在复制协议里扩展消息类型，pglogical 是**用一张表当协议**。

用表当协议的好处是：表本身就是可复制对象，不需要扩展任何协议；坏处是：这条通道只能走 DML 通道，无法享受流式复制（streaming）协议。

### TRUNCATE 的特殊处理

TRUNCATE 值得单独说，因为它**不是 DML，也不是 DDL**——它是 utility 语句，不会产生 tuple 级别的 WAL 记录。逻辑解码框架根本没有对应的 rmgr 回调。

pglogical 的做法是：挂一个 `ProcessUtility` 钩子，在语句执行前记下被 truncate 的表，执行完后再把这些表**写进队列表**（消息类型 `TRUNCATE`）。

`ProcessUtility` 钩子点本身在 `src/backend/tcop/utility.c:70`：

```c
// src/backend/tcop/utility.c:70-70
ProcessUtility_hook_type ProcessUtility_hook = NULL;
```

框架在 `src/backend/tcop/utility.c:499` 的 `ProcessUtility` 里调用它：

```c
// src/backend/tcop/utility.c:498-508
void
ProcessUtility(PlannedStmt *pstmt,
			   const char *queryString,
			   bool readOnlyTree,
			   ProcessUtilityContext context,
			   ParamListInfo params,
			   QueryEnvironment *queryEnv,
			   DestReceiver *dest,
			   QueryCompletion *qc)
{
	Assert(IsA(pstmt, PlannedStmt));
```

而实际调用钩子的判断在 `src/backend/tcop/utility.c:518`：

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

注意这个结构：**钩子存在时，插件负责调用 `standard_ProcessUtility`**。框架不替你转发——插件必须自己转发，否则 utility 语句就完全不执行了。这是写 `ProcessUtility` 钩子时最容易出的 bug。

### DROP 的依赖检查

DROP 比 TRUNCATE 危险得多——它可能删掉下游还在用的对象。pglogical 挂了另一个钩子来防这个：`object_access_hook`，定义在 `src/backend/catalog/objectaccess.c:22`：

```c
// src/backend/catalog/objectaccess.c:22-23
object_access_hook_type object_access_hook = NULL;
object_access_hook_type_str object_access_hook_str = NULL;
```

这个钩子在对象被删除时触发，pglogical 在里面做**依赖检查**：如果这个对象在别的节点上还被引用，就拒绝删除或者按 CASCADE 处理。

框架侧提供的是「在对象被 drop 时通知你」这个能力，**判断逻辑完全在插件里**。pglogical 把它做成了「DROP 前检查下游依赖」。

### 序列同步

序列是逻辑复制里一个容易被忽略的坑。序列的 `nextval` **不产生行变更**，所以原生逻辑复制不同步序列——订阅端的序列会独立增长，和主库完全脱节。

pglogical 的解法是：把序列的当前值和 cache 大小**记在一张状态表里**，序列被订阅端消费到一定程度时，把状态写进队列表（消息类型 `SEQUENCE`），订阅端收到后设置自己的序列。

触发时机值得记一下：不是每次 `nextval` 都同步，而是**当缓存被消耗过半时才同步**。这个设计的理由是减少队列表的写入频率——序列通常一次取走一批（cache）值，缓存没消耗完就同步是浪费。

代价是：**订阅端的序列值可能落后于主库最多 cache_size 个**。如果订阅端有自己的写入需要用到序列，值就会冲突。主库 `cache_size` 配得越大，这个差距越大。

## 取舍：pglogical 补了什么、代价是什么

| 能力 | 原生逻辑复制 | pglogical | 代价 |
| --- | --- | --- | --- |
| 行级过滤 | 无（只有表级、列级） | 有（布尔表达式） | 过滤在 apply 端求值，有开销 |
| 多上游 | 一个 publication 对多个订阅 | 多 provider 聚合到一个 subscriber | 需要自己规划 replication set |
| DDL 复制 | 无 | 有（`replicate_ddl_command`） | 用户要自己提供 SQL 文本；不能自动 deparse |
| TRUNCATE 复制 | 无 | 有 | 依赖 `ProcessUtility` 钩子 |
| 序列同步 | 无 | 有 | 落后最多 cache_size |
| 冲突处理 | 只报告，不自动解决 | 插件内策略化解决 | 策略全局配置；观察靠 pglogical 自己的接口 |
| 版本兼容 | 跟随 PG 主版本 | 9.4 – 18（跨大版本） | 每个 PG 大版本要重新编译 |
| 流式复制 | 支持 | 不支持（DDL 走表通道） | 大事务内存占用更高 |

**最值得强调的一条取舍**：pglogical 的 DDL 复制要求用户自己提供可执行的 SQL 文本，这意味着**它绕过了 deparse 问题，但也把 deparse 问题留给了用户**。

`pglogical.replicate_ddl_command($$ create table ... $$)` 里那段 SQL，是你手写的。PG 的 `pg_event_trigger_ddl_commands()` 只能告诉你「改了哪些对象」，给不出可重放的语句。所以：

- 用 `pglogical.replicate_ddl_command` 时，你要保证写出来的 SQL 在两端语义一致；
- 想自动捕获 DDL，就得自己写事件触发器 + deparse 逻辑（这也是 `pgl_ddl_deploy`、`logical_ddl` 这些扩展在做的事）。

**pglogical 不是「自动 DDL 复制方案」，它是「DDL 复制通道」。** 通道给你了，往里填什么是你自己的事。

## 坑与校验

### 坑 1：忘了把表加进 replication set

最常见的现象：**DML 没复制过去**。原因往往不是配置错，而是新表压根没进 replication set。

```sql
-- 查当前复制集的成员
SELECT * FROM pglogical.replication_set_table;
-- 加表
SELECT pglogical.replication_set_add_table(
    set_name := 'default',
    relation := 'test_lo',
    synchronize_data := true);
```

注意 `synchronize_data := true`——它会触发一次初始数据同步（类似原生逻辑复制的 `COPY DATA`）。漏掉这个参数，订阅端会一直等初始同步。

### 坑 2：DDL 与依赖它的 DML 不在同一事务

前面第五节讲过。症状是订阅端报「relation does not exist」或者数据错位。解法：把 DDL 和相关 DML 放进同一个显式事务。

### 坑 3：apply worker 用的是 `session_replication_role = replica`

这意味着**订阅端的普通触发器不会执行**。如果你在订阅端有个触发器做审计、算派生列，它不会被触发。需要的话得显式用 `ALTER TABLE ... ENABLE ALWAYS TRIGGER`。

顺带一提，这也是为什么「订阅端自己的写入不会反馈回上游」——保护是双向的。

### 坑 4：复制槽是单点

pglogical 依赖复制槽记录每个订阅者的位置。订阅者节点挂了、槽没了，那个位置就丢了——重新初始化需要重新做一次数据同步。

监控复制槽是日常运维的必做项：

```sql
SELECT slot_name, plugin, active, restart_lsn, confirmed_flush_lsn
FROM pg_replication_slots;
```

`plugin` 那一列会显示 `pglogical_output`——这同时也是「pglogical_output 确实被装载了」的直接证据。

### 坑 5：不要把 pglogical 当成双向复制用

pglogical 支持多主，但**同一张表在两个节点都写**是冲突场景，不是常规用法。pglogical 的 origin 过滤默认丢弃带 origin 的事务，正是为了让常规多上游场景不形成环路。

如果你真的需要同一张表两边都写，那是 BDR 这类产品的设计目标，不是 pglogical 的。

### 校验清单

| 要确认的事 | 怎么看 |
| --- | --- |
| 插件真的被装载了 | `SELECT * FROM pg_replication_slots;` 看 `plugin` 列 |
| 扩展装上了 | `\dx` 或 `SELECT extname FROM pg_extension WHERE extname='pglogical';` |
| 节点注册成功 | `SELECT * FROM pglogical.node;` |
| 复制集里有这张表 | `SELECT * FROM pglogical.replication_set_table;` |
| 订阅关系建好了 | `SELECT * FROM pglogical.subscription;` |
| 复制有没有积压 | `pg_replication_slots` 的 `confirmed_flush_lsn` 对比 provider 的 `pg_current_wal_lsn()` |
| 冲突有没有发生 | pglogical 的冲突监控接口 + 订阅端日志 |
| DDL 有没有过去 | 订阅端 `\d` 看表结构；provider 端查队列表 |

### 一个最小验证流程

```sql
-- provider 端
SELECT pglogical.create_node(node_name := 'provider1',
    dsn := 'host=127.0.0.1 port=5432 dbname=postgres');
SELECT pglogical.replication_set_add_all_tables('default', ARRAY['public']);
SELECT pglogical.replicate_ddl_command($$
  SET search_path = public;
  create table test_lo(id int primary key, name text, reg_time timestamp);
$$);

-- subscriber 端
SELECT pglogical.create_node(node_name := 'subscriber1',
    dsn := 'host=127.0.0.1 port=5433 dbname=postgres');
SELECT pglogical.create_subscription(
    subscription_name := 'subscription1',
    provider_dsn := 'host=127.0.0.1 port=5432 dbname=postgres');
```

建完订阅后，provider 端：

```sql
SELECT pglogical.replication_set_add_table(
    set_name := 'default', relation := 'test_lo', synchronize_data := true);
INSERT INTO test_lo VALUES (1001, 'check', now());
```

subscriber 端验证：

```sql
\d test_lo          -- 表结构在，说明 DDL 复制过来了
SELECT * FROM test_lo;  -- 数据在，说明 DML 复制过来了
```

进程列表里应该能看到 `pglogical supervisor` 和 `pglogical apply`：

```shell
ps -ef | grep postgres
postgres: pglogical supervisor
postgres: pglogical manager 5
postgres: pglogical apply 5:1763399739
postgres: walsender ... START_REPLICATION
```

## 小结

pglogical 相对原生逻辑复制补齐了五件事：行级过滤、多上游聚合、DDL 复制、TRUNCATE 复制、序列同步。代价是它有自己的 apply worker、不支持流式复制、跨大版本要重新编译。

但把这些补齐放在 PG 的逻辑解码框架下看，会发现一件更值得记住的事：**pglogical 真正补的其实是「DDL 和 TRUNCATE 这两类非元组变更的复制通道」**。

它没有扩展 PostgreSQL 的解码框架，没有增加新的 rmgr，也没有扩展复制协议——它是用一张队列表当协议，用 `ProcessUtility` 和 `object_access_hook` 两个已有钩子截获信息，然后让这些信息搭 DML 通道的便车。

这个思路值得借鉴：**当底层框架缺一条通道时，先找一条已经通的通道，把新语义编码进去。**

读到这里，如果你要动手，顺序建议是：先用 `test_decoding` 确认框架侧的逻辑流是通的（不需要装 pglogical），再装 pglogical 验证 DML，最后才试 DDL——DDL 那一步依赖复制集配置和事务边界，是最容易出问题的地方。

# reference

1. https://www.modb.pro/db/11333
2. PostgreSQL 18.7 源码树 `REL_18_7`（commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）
3. pglogical 源码树：https://github.com/2ndQuadrant/pglogical
