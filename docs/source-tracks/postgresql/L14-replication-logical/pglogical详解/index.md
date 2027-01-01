---
description: "pglogical 是挂在 PostgreSQL 逻辑解码框架上的第三方插件。本文从 OutputPluginCallbacks 接口面讲清它怎么填回调、怎么自带 DDL 通道、origin 过滤与冲突处理怎么落地，以及 PG 18 上怎么验证。"
---
# pglogical：回调接口与 DDL 通道

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 扩写：结合 PostgreSQL 18（`REL_18_7`）源码，讲清 pglogical 怎么挂在逻辑解码框架上、DDL 通道怎么走、origin 过滤与冲突处理怎么落地 | 2026-12-06 |
| growdu | 2026-12-24 复查升级至深稿基准：补 3 张机制图；修正 PG 18 的 TRUNCATE 与行过滤事实；pglogical 2.0 行为按公开源码逐条核准 | 2026-12-24 |

> 目标：讲清 pglogical 这个第三方插件是怎么挂在 PostgreSQL 逻辑解码框架上的、它补齐了原生逻辑复制的哪几项能力，以及 PG 18 上怎么验证。

## 原生逻辑复制缺哪几件事

先把问题立起来。原生逻辑复制在 PG 18 上覆盖面已经不小：表级 DML、行过滤（PG 15 起）、列清单、TRUNCATE（PG 11 起）、流式大事务（PG 14 起）都有。但有四类需求它接不住：DDL 不跟着走——协议里没有模式变更；序列值不同步——`nextval` 不产生行变更；冲突只有报错一条路；源端要 PG 10 起，更老的库接不上。

pglogical（2ndQuadrant 出品）就是围着这几类需求做的第三方扩展。它补能力的方式很克制：数据面完全不改框架，控制面自己管——`pglogical.*` 模式的一组 SQL、一张队列表、几个自己的后台进程。

所以本篇要回答的问题可以收成一句：pglogical 补齐的每项能力，分别落在框架的哪个接缝上？下面按回调表、过滤、origin、冲突、DDL 五个机制逐个拆，每个机制都给 PG 18（`REL_18_7`）的源码锚点。

逻辑复制的底座，是把数据变更在订阅端重新执行一遍——insert、update、delete 重放，pglogical 是这个思路的一种实现。官方 README 的能力清单——表/行/列级过滤、多主、9.4 起跨大版本升级、可选的 DDL 复制、冲突检测——与上面的问题一一对应。

![原理图](./image-6.png)

![组件关系图](./image-7.png)

把上面两张图的骨架重画成拓扑与进程图，后面五个机制都会反复用到它：

```mermaid
flowchart TB
  subgraph PROVIDER["provider 节点（发布端）"]
    CL["客户端会话<br/>执行 DML 与 DDL"]
    WAL["WAL"]
    W["walsender<br/>装载 pglogical_output 插件"]
    CL --> WAL --> W
  end
  subgraph SUBSCRIBER["subscriber 节点（订阅端）"]
    SUP["pglogical supervisor<br/>postmaster 启动时拉起"]
    MGR["pglogical manager<br/>每库一个"]
    AW["pglogical apply worker<br/>每订阅一个"]
    SUP --> MGR --> AW
  end
  AW -->|"复制协议 CopyBoth"| W
```

图上有一处和原生不同的地方：apply worker 不是内核的 `logical replication worker`，而是 pglogical 自己注册的 background worker；supervisor 与 manager 两级管理进程也是扩展自带的。

## 本文针对什么版本、什么边界

本文针对 **PostgreSQL 18.7**（源码树 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）的逻辑解码框架来谈。

关于 pglogical 本身：它是 2ndQuadrant 的第三方扩展，源码树不在本地核验树里。所以本文的写法是：

- **PostgreSQL 一侧**给出真实 `src/...:行号` 锚点，说明「框架提供了什么接口、插件接在哪个点上」；
- **pglogical 一侧**只做**功能性描述**，不标行号锚点。

这个边界很重要。pglogical 看起来像是「另一套逻辑复制」，但它的**数据面**完全寄生在 PostgreSQL 原生逻辑解码框架上：它没有自己的 WAL 解析器，没有自己的复制协议实现，它做的事情是「填一张回调表 + 在事务里往一张表写 DDL」。

本次升级（2026-12-24）把 pglogical 公开仓库的 `REL2_0_0` 分支源码读了一遍，下文对 pglogical 侧行为的描述（队列消息类型、origin 全有或全无、序列的 cache 机制等）都以那棵树为准，只给文件与函数名，不给行号。

**版本说明**：1.x 时代 pglogical_output 是独立的输出插件仓库；2.0 起真正的输出插件实现并进了 `pglogical.so`，`pglogical_output.so` 只剩一个向后兼容的入口。具体差异以你手上那份源码为准。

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

pglogical_output.so 是 pglogical 的 Logical Decoding Output Plugin 入口库，运行在 provider（主库）侧，负责把 WAL 中解码出来的逻辑变更转换成可发送给订阅端的复制协议数据流。

它在 provider 侧的流动路径是固定的：客户端 SQL → 执行器 → WAL → 逻辑解码 → 输出插件 → walsender → 网络 → 订阅端 apply worker。

插件处在「逻辑解码」和「walsender」之间——walsender 收到 `START_REPLICATION` 后建解码上下文（`src/backend/replication/walsender.c:StartLogicalReplication`），构造过程里去 `$libdir` 装载插件，机制一展开。

### pglogical.so

pglogical.so 是 pglogical 的数据库扩展（extension），负责管理复制拓扑、节点、replication set、apply worker 等控制逻辑。

| 组件 | 作用 |
| --- | --- |
| pglogical.so | 复制管理 |
| pglogical_output.so | WAL 解码 |
| PostgreSQL walsender | 发送数据 |
| apply worker | 应用数据 |

执行如下sql语句将会加载：

```sql
CREATE EXTENSION pglogical;
```
### pglogical_create_subscriber

pglogical_create_subscriber 用于在订阅端初始化并建立复制关系：把当前数据库注册为 subscriber，再与 provider 建立逻辑复制连接。

主要流程：subscriber DB → pglogical_create_subscriber → create local node → connect provider → create replication slot → create subscription metadata → 启动 apply worker。

## 核心机制一：pglogical_output 是怎么挂到逻辑解码框架上的

拓扑图里「逻辑解码」和「pglogical_output」画成两个框。实际上后者是前者的**插件实现**——两者之间只有一张回调表。先看两家插件在同一张表上填了什么：

```mermaid
flowchart LR
  F["逻辑解码框架<br/>ReorderBuffer + 回调表"]
  subgraph NAT["原生 pgoutput（PG 18）"]
    N1["publication 过滤"]
    N2["truncate_cb / message_cb<br/>都已注册"]
  end
  subgraph PGL["pglogical（2.0 树）"]
    P1["replication set 过滤"]
    P2["行/列过滤在插件内"]
    P3["TRUNCATE 与 DDL 走队列表"]
  end
  F -->|"change_cb"| N1
  F -->|"truncate_cb + message_cb"| N2
  F -->|"change_cb"| P1
  P1 -->|"执行器求值"| P2
  P1 -->|"queue 表 INSERT 特判"| P3
```

### OutputPluginCallbacks：插件与框架之间唯一的契约

这张表定义在 `src/include/replication/output_plugin.h:OutputPluginCallbacks`：

```c
/* src/include/replication/output_plugin.h:216-225 */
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

PG 自带的 `test_decoding` 是填这张表最直白的样例，`contrib/test_decoding/test_decoding.c:_PG_output_plugin_init`：

```c
/* contrib/test_decoding/test_decoding.c:130-140 */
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

原生 `pgoutput` 的注册表项更全——`truncate_cb` 与 `message_cb` 都填了，`src/backend/replication/pgoutput/pgoutput.c:_PG_output_plugin_init`：

```c
/* src/backend/replication/pgoutput/pgoutput.c:260-275 */
void
_PG_output_plugin_init(OutputPluginCallbacks *cb)
{
	cb->startup_cb = pgoutput_startup;
	cb->begin_cb = pgoutput_begin_txn;
	cb->change_cb = pgoutput_change;
	cb->truncate_cb = pgoutput_truncate;
	cb->message_cb = pgoutput_message;
	cb->commit_cb = pgoutput_commit_txn;

	cb->begin_prepare_cb = pgoutput_begin_prepare_txn;
	cb->prepare_cb = pgoutput_prepare_txn;
	cb->commit_prepared_cb = pgoutput_commit_prepared_txn;
	cb->rollback_prepared_cb = pgoutput_rollback_prepared_txn;
	cb->filter_by_origin_cb = pgoutput_origin_filter;
	cb->shutdown_cb = pgoutput_shutdown;
```

**pglogical 的 `pglogical_output.so` 填的也是这张表**，只是函数名换成它自己的一套。对照 2.0 树的输出插件实现，它填了 startup / begin / change / commit / filter_by_origin / shutdown 六个槽位——`truncate_cb` 和 `message_cb` 都缺席。

这个缺席不是疏忽，是机制五那条通道的直接证据：TRUNCATE 与 DDL 都不经过框架的专用回调，而是绕行队列表。

### 框架怎么找到并调用插件

框架侧的入口是 `src/backend/replication/logical/logical.c:LoadOutputPlugin`：

```c
/* src/backend/replication/logical/logical.c:830-841 */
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

关键点：`load_external_function` 去 `$libdir` 找 `.so`，找 `_PG_output_plugin_init` 这个符号——**插件的装载点是动态库文件，不是 C 函数链**。这也解释了 `shared_preload_libraries = 'pglogical'` 为什么必需：扩展要在后端进程启动时就把自己装载进去。

2.0 树里还有个细节：`pglogical_output.so` 本身只是个兼容壳，它的 `_PG_output_plugin_init` 用 `load_external_function("pglogical", ...)` 再转发给 `pglogical.so` 里的真身。所以两个 `.so` 缺一不可。

框架对这张表有硬性校验，`src/backend/replication/logical/logical.c:LoadOutputPlugin`：

```c
/* src/backend/replication/logical/logical.c:843-848 */
	if (callbacks->begin_cb == NULL)
		elog(ERROR, "output plugins have to register a begin callback");
	if (callbacks->change_cb == NULL)
		elog(ERROR, "output plugins have to register a change callback");
	if (callbacks->commit_cb == NULL)
		elog(ERROR, "output plugins have to register a commit callback");
```

begin / change / commit 三个必填，缺一个启动就 ERROR。其余槽位全是可选的——pglogical 正是利用这一点，把用不到的回调留空。

### 一次 change 是怎么走到插件里的

框架收到 WAL 记录后，按 rmgr 分派到对应的解码回调。逻辑解码的总入口是 `src/backend/replication/logical/decode.c:xlog_decode`：

```c
/* src/backend/replication/logical/decode.c:129-135 */
xlog_decode(LogicalDecodingContext *ctx, XLogRecordBuffer *buf)
{
	SnapBuild  *builder = ctx->snapshot_builder;
	uint8		info = XLogRecGetInfo(buf->record) & ~XLR_INFO_MASK;

	ReorderBufferProcessXid(ctx->reorder, XLogRecGetXid(buf->record),
							buf->origptr);
```

`ReorderBufferProcessXid` 把事务挂进 reorder buffer。事务提交时，reorder buffer 才把整笔事务的变化一次性交给插件——这就是逻辑复制「事务级原子性」的来源。

具体到 change 回调的调用点在 `src/backend/replication/logical/logical.c:change_cb_wrapper`：

```c
/* src/backend/replication/logical/logical.c:1183-1199 */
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

**这段代码解释了插件能做什么、不能做什么**：插件在回调里往 `ctx->out` 写字节，框架在回调返回时刷出去；回调之外不能写——所以状态都得存在 `ctx->output_plugin_private` 里（`test_decoding` 和 `pglogical_output` 都是这么干的）。

框架还把事务号一并准备——订阅端据此判断「这条变更属于哪个事务」，事务级原子性由此而来。

## 核心机制二：复制集（replication set）过滤在哪一步发生

pglogical 相对原生逻辑复制的一个关键差异，是它**不按 publication 组织订阅关系，而是按 replication set**。

一个 replication set 除了「哪些表在里面」，还带四个开关：这个集合要不要复制 insert / update / delete / truncate，`create_replication_set` 的四个布尔参数就是它们。

节点创建时预置三个集合：`default` 四态全开；`default_insert_only` 只开 insert，给没主键的表；`ddl_sql` 只开 insert，专走 DDL 队列消息。

原生 `pgoutput` 的过滤发生在 `change_cb` 里：框架把每一条 change 都递给插件，插件自己判断「这张表在不在 publication 里、这次操作类型允不允许」。`src/backend/replication/pgoutput/pgoutput.c:pgoutput_change`：

```c
/* src/backend/replication/pgoutput/pgoutput.c:1482-1497 */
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

`is_publishable_relation` 的实现在 `src/backend/catalog/pg_publication.c:is_publishable_relation`：

```c
/* src/backend/catalog/pg_publication.c:147-151 */
bool
is_publishable_relation(Relation rel)
{
	return is_publishable_class(RelationGetRelid(rel), rel->rd_rel);
}
```

它挡掉的是系统表、临时表、未通过 `pg_class` 基本校验的关系——**这一步是「哪些关系有资格被发布」，不是「哪些关系在本次订阅里」**。真正的「在不在 publication 里」判断在后面几行，通过 `get_rel_sync_entry` 拿到的 `relentry->pubactions` 决定。

pglogical 的过滤同样在自己的 `change_cb` 里做，但判断依据换成 replication set。2.0 树的过滤函数按顺序过四道关：按 change 类型过滤（查所在集合的 `replicate_insert` / `update` / `delete`）；执行行级过滤器（row filter，布尔表达式）；提取列级过滤器（att list）；决定要不要转发。

行过滤器的求值方式值得单独说：**建一个执行器状态、跑表达式**。2.0 树里先 `coerce_to_target_type` 把表达式强转成 boolean（转不过去直接报错），再 `ExecInitExpr` 编译、`ExecEvalExpr` 求值——它复用了 PostgreSQL 的表达式执行器，而不是自己写一个解释器，NULL 求值结果按 false 处理。

这里要修正一个流传很广的说法（本篇旧稿也在其中）：原生 publication 从 PG 15 起就有行过滤（`CREATE PUBLICATION ... WHERE (...)`）和列清单。pglogical 的差异不在「有没有」，而在三点：过滤表达式挂在复制集上随订阅配置、四态开关比 publication 的 `publish` 选项细、以及它支持 9.4 这些还没有该能力的版本。

初次数据同步也吃同一套过滤：2.0 树提供 `pglogical_table_data_filtered` 函数，同步 worker 从 provider 拉 COPY 数据时走的就是带 row filter 的顺序扫描。

## 核心机制三：origin 过滤与多主复制

### 框架侧的 origin 机制

复制来源（origin）是 PostgreSQL 内建的机制，用来标记「这条变更是从哪台机器来的」。它的作用是**防止复制环路**：A 改的行传到 B，B 再传回 A 就成环了。

框架侧判定「这个事务要不要过滤掉」的入口是 `src/backend/replication/logical/decode.c:FilterByOrigin`：

```c
/* src/backend/replication/logical/decode.c:574-580 */
FilterByOrigin(LogicalDecodingContext *ctx, RepOriginId origin_id)
{
	if (ctx->callbacks.filter_by_origin_cb == NULL)
		return false;

	return filter_by_origin_cb_wrapper(ctx, origin_id);
}
```

注意第一行：`filter_by_origin_cb == NULL` 时**返回 false，也就是不过滤**。不填这个回调的插件，等于放弃了环路的防护。

原生 `pgoutput` 的实现很直白，`src/backend/replication/pgoutput/pgoutput.c:pgoutput_origin_filter`：

```c
/* src/backend/replication/pgoutput/pgoutput.c:1767-1776 */
pgoutput_origin_filter(LogicalDecodingContext *ctx,
					   RepOriginId origin_id)
{
	PGOutputData *data = (PGOutputData *) ctx->output_plugin_private;

	if (data->publish_no_origin && origin_id != InvalidRepOriginId)
		return true;

	return false;
}
```

语义是：`publish_no_origin` 为真（即 `origin = 'none'` 选项）时，带 origin 的事务被丢弃。该开关由输出插件参数解析设置——传 `none` 置真、传 `any` 置假（`src/backend/replication/pgoutput/pgoutput.c:parse_output_parameters`）。

### pglogical 的做法不一样

pglogical 的 origin 过滤策略与 `pgoutput` 相反。对照 2.0 树的 `pg_decode_origin_filter`：

- 本地事务（`origin_id` 为无效值）**永不过滤**，这是硬规则；
- 带 origin 的事务是**全有或全无**：订阅的 `forward_origins` 数组为空，全部丢弃；数组非空，全部放行。

官方文档把 `forward_origins` 归纳成两档用法：空数组（`{}`）不转发任何「不是 provider 自己产生的」变更，用于双向复制防环；`{all}` 全放行，也是 `create_subscription` 的默认值。

这个差别直接对应两种不同的目标场景：

|  | 原生 `pgoutput` | pglogical |
| --- | --- | --- |
| 默认行为 | 转发带 origin 的事务（`origin = 'any'`） | `forward_origins` 默认 `{all}`，全放行 |
| 防环手段 | `origin = 'none'` 反向丢弃 | 订阅时配空数组，丢弃全部带 origin 的事务 |
| 过滤粒度 | `publish_no_origin` 一个开关 | 同样一个开关（全有或全无），不按 origin 名逐个匹配 |

pglogical 需要这个「空数组即丢弃」的策略，是因为它主打**多主复制**（多个上游节点写同一批表）。在多主场景下，只要有一处双向配置，默认转发带 origin 的事务就会立刻成环。

**这一点对使用者的意义**：pglogical 的多主复制是「多个节点各写一部分数据，互相同步对方写的部分」，而不是「同一个表两边都写然后合并」。同一张表在两个节点上都写，是冲突场景，不是常规用法。

### origin 的注册与查询

origin 在集群内是全局对象，通过 `src/backend/replication/logical/origin.c` 管理。注册一个新 origin 在 `src/backend/replication/logical/origin.c:replorigin_create`：

```c
/* src/backend/replication/logical/origin.c:256-257 */
RepOriginId
replorigin_create(const char *roname)
```

而 apply worker 在应用变更前会把自己的 session origin 设成订阅对应的 origin，`src/backend/replication/logical/origin.c:replorigin_session_setup`：

```c
/* src/backend/replication/logical/origin.c:1119-1121 */
void
replorigin_session_setup(RepOriginId node, int acquired_by)
{
```

这个 `replorigin_session_setup` 有个重要约束，看它的实现：

```c
/* src/backend/replication/logical/origin.c:1134-1137 */
	if (session_replication_state != NULL)
		ereport(ERROR,
				(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
				 errmsg("cannot setup replication origin when one is already setup")));
```

**一个 session 只能设置一个 origin**。这就是为什么 apply worker 必须把整个订阅的变更都归到同一个 origin 名下——它没法给每个上游节点在同一个 session 里分别设 origin。

一个常见困惑：为什么 apply worker 写的数据不会触发上游捕获？答案是 apply worker 把 `session_replication_role` 设为 `replica`，触发器就不执行。这条保护原生逻辑复制里就有，pglogical 也依赖它——`src/backend/replication/logical/worker.c:InitializeLogRepWorker`：

```c
/* src/backend/replication/logical/worker.c:4701-4703 */
	/* Run as replica session replication role. */
	SetConfigOption("session_replication_role", "replica",
					PGC_SUSET, PGC_S_OVERRIDE);
```

## 核心机制四：冲突检测与解决

### 原生提供的冲突报告

PG 树把订阅端冲突的报告集中在一个专门模块 `src/backend/replication/logical/conflict.c`（文件版权头 2024 年起，更早版本里这套逻辑在 apply worker 中），冲突类型是显式枚举，`src/backend/replication/logical/conflict.c:ConflictTypeNames`：

```c
/* src/backend/replication/logical/conflict.c:26-34 */
static const char *const ConflictTypeNames[] = {
	[CT_INSERT_EXISTS] = "insert_exists",
	[CT_UPDATE_ORIGIN_DIFFERS] = "update_origin_differs",
	[CT_UPDATE_EXISTS] = "update_exists",
	[CT_UPDATE_MISSING] = "update_missing",
	[CT_DELETE_ORIGIN_DIFFERS] = "delete_origin_differs",
	[CT_DELETE_MISSING] = "delete_missing",
	[CT_MULTIPLE_UNIQUE_CONFLICTS] = "multiple_unique_conflicts"
};
```

报告入口是 `src/backend/replication/logical/conflict.c:ReportApplyConflict`：

```c
/* src/backend/replication/logical/conflict.c:102-106 */
void
ReportApplyConflict(EState *estate, ResultRelInfo *relinfo, int elevel,
					ConflictType type, TupleTableSlot *searchslot,
					TupleTableSlot *remoteslot, List *conflicttuples)
{
```

这个函数**只负责报告**——把冲突拼成带 `errdetail` 的错误消息抛出来（消息里带 `conflict=<类型名>`），同时 `pgstat_report_subscription_conflict` 记入统计视图。怎么处理，是订阅端配置与 DBA 的事。硬性前提是**表必须有主键或唯一索引**，否则无法定位冲突行。

### pglogical 的冲突解决：策略在插件里

pglogical 走的是另一条路——**冲突解决策略做在插件内部**，而不是靠订阅端的 SQL 配置。前提是它的 apply 侧是**自己的 worker**（`pglogical apply` 进程），不是 PG 原生 apply worker，所以「拿到远端行 → 比对本地行 → 决定用哪边」这段逻辑完全在它掌控里。

pglogical 支持的冲突解决策略（对照 2.0 树里的 `PGLogicalConflictResolvers` 枚举）：

| 策略 | 行为 |
| --- | --- |
| `error` | 冲突时直接报错，停止应用 |
| `apply_remote` | 用远端行覆盖本地行（默认值） |
| `keep_local` | 保留本地行，丢弃远端行 |
| `last_update_wins` | 按提交时间戳比较，晚的赢 |
| `first_update_wins` | 按提交时间戳比较，早的赢 |

配套 GUC 是 `pglogical.conflict_resolution`（superuser 可设）与 `pglogical.conflict_log_level`（默认 `LOG`）。

两个前提要记牢：`keep_local` / `last_update_wins` / `first_update_wins` 依赖 `track_commit_timestamp = on`，没开就只能用 `error` 或 `apply_remote`；批量插入模式也只在 `error` 策略下生效。

对比原生侧的七类冲突枚举，pglogical 认的是三类：`INSERT` vs `INSERT`（两边都插了同一个主键）、`UPDATE` vs `UPDATE`（两边都改了同一行）、`UPDATE` vs `DELETE`（这边删了、那边改了）。

**取舍很明确**：想要**可观测的冲突** → 用原生逻辑复制，冲突类型进错误日志和统计视图，DBA 自己决定怎么办；想要**自动化的冲突收敛** → 用 pglogical，但策略是全局配的，出问题时你拿到的是一个「已经按策略处理完」的结果，得靠 pglogical 自己的监控接口回溯。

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

pglogical 的解法绕开了 deparse 问题——**它不重建 SQL 文本，而是要求用户自己提供 SQL 文本**。一条 DDL 命令的完整旅程：

```mermaid
sequenceDiagram
  participant C as 客户端
  participant P as provider 本地事务
  participant WS as walsender 解码
  participant AW as subscriber apply worker
  C->>P: BEGIN + replicate_ddl_command(SQL)
  P->>P: 校验复制集存在、search_path 清空
  P->>P: queue 表插入一条 SQL 消息
  P->>P: 本地执行该 SQL
  C->>P: COMMIT
  WS->>WS: 解码 queue 表的 INSERT
  WS->>AW: 复制协议发送该 INSERT
  AW->>AW: 识别队列表消息类型 SQL 并执行
```

对照 2.0 树的 `pglogical_replicate_ddl_command`，它做三件事：先校验目标复制集存在（默认集合是 `ddl_sql`）；再把 `search_path` 清空，强制所有对象名完全限定，避免订阅端因为 `search_path` 不同而解析到别的对象；最后把这条 SQL **先写进队列表**、再在本地执行。

关键在第三步的顺序与载体。2.0 树里是 `queue_message(...)` 先入队、`pglogical_execute_sql_command` 后本地执行，两者都在调用者的事务里。队列表是一张普通的用户表，它的 INSERT 走的是**标准 DML 复制通道**，不需要任何新的解码能力。

订阅端收到这条 INSERT 后，识别出「这是队列消息」，把里面的 SQL 执行掉。消息类型有 `SQL`、`TRUNCATE`、`TABLE_SYNC`、`SEQUENCE` 四种，各自对应不同的处理分支。

这个设计的性质：**DDL 的复制延迟和可靠性，跟普通 DML 完全一致**——队列表行没复制过去，DDL 就没执行；复制顺序由事务保证。还有一个不对称要注意：输出插件侧对队列表 INSERT 做了特判，把行解码成队列消息、按消息所属的复制集过滤（`TRUNCATE` 消息还要求该集合开了 `replicate_truncate`），消息不作为普通行数据发给 apply worker。

### 为什么必须在事务里执行

这是 pglogical DDL 复制最容易被忽略、也最容易踩坑的一点。

队列表的 INSERT 是一条**普通的 DML**，它必须和其他 DML 处在同一个事务语义里，才能保证「DDL 和它依赖的 DML」的相对顺序。拆开跑的话，订阅端就可能先插数据、后建表，甚至先执行依赖一张尚不存在表的后续 DDL——apply 时报「relation does not exist」。

所以 `pglogical.replicate_ddl_command` 的正确用法是：**把 DDL 和它相关的数据操作放在同一个事务里**（该函数自己不开事务，事务边界完全由调用者给）。

```sql
BEGIN;
SELECT pglogical.replicate_ddl_command($$
  SET search_path = public;
  create table test_lo(id int primary key, name text, reg_time timestamp);
$$);
INSERT INTO test_lo VALUES (1001, 'check', now());
COMMIT;
```

### 订阅端怎么识别队列消息

订阅端收到变更后，apply worker 按动作字节分派。原生 PG 的 apply 侧实现在 `src/backend/replication/logical/worker.c`，比如 `apply_handle_insert` 在 `src/backend/replication/logical/worker.c:apply_handle_insert`。

`apply_handle_origin` 在 `src/backend/replication/logical/worker.c:apply_handle_origin`——它处理的就是协议里的 origin 消息，也就是机制三讲的那个防环机制在订阅端的落地。

pglogical 的 apply worker 是**自己写的**，不共用原生这套。它的分派函数按消息类型分四种分支：`SQL` 执行 SQL；`TRUNCATE` 执行 truncate；`TABLE_SYNC` 触发一次表同步；`SEQUENCE` 同步序列状态。

**队列表的行内容就是协议**——这是 pglogical 与原生逻辑复制最大的结构差异：原生是在复制协议里扩展消息类型，pglogical 是**用一张表当协议**。表本身就是可复制对象，不需要扩展任何协议；代价是这条通道只能走 DML，享受不了流式复制（streaming）。

### TRUNCATE：原生早有通道，pglogical 为什么还绕行

旧稿在这里有个事实错误，这次修正：**TRUNCATE 不是框架的空白**。它是 utility 语句没错，但 PG 11 起它有自己的 WAL 记录类型，逻辑解码也解码它。`src/backend/replication/logical/decode.c:heap_decode`：

```c
/* src/backend/replication/logical/decode.c:514-518 */
		case XLOG_HEAP_TRUNCATE:
			if (SnapBuildProcessChange(builder, xid, buf->origptr) &&
				!ctx->fast_forward)
				DecodeTruncate(ctx, buf);
			break;
```

`DecodeTruncate` 把它组装成 `REORDER_BUFFER_CHANGE_TRUNCATE`，连 CASCADE、RESTART IDENTITY 标志都带着，`src/backend/replication/logical/decode.c:DecodeTruncate`：

```c
/* src/backend/replication/logical/decode.c:1089-1103 */
	/* only interested in our database */
	if (xlrec->dbId != ctx->slot->data.database)
		return;

	/* output plugin doesn't look for this origin, no need to queue */
	if (FilterByOrigin(ctx, XLogRecGetOrigin(r)))
		return;

	change = ReorderBufferAllocChange(ctx->reorder);
	change->action = REORDER_BUFFER_CHANGE_TRUNCATE;
	change->origin_id = XLogRecGetOrigin(r);
	if (xlrec->flags & XLH_TRUNCATE_CASCADE)
		change->data.truncate.cascade = true;
	if (xlrec->flags & XLH_TRUNCATE_RESTART_SEQS)
		change->data.truncate.restart_seqs = true;
```

机制一的注册表也证实了：pgoutput 填了 `truncate_cb`。所以在 PG 18 上，原生逻辑复制本来就复制 TRUNCATE。

那 pglogical 为什么还要挂 `ProcessUtility` 钩子？两个理由：它要支持到 PG 9.4——`truncate_cb` 是 PG 11 才进框架的，钩子在哪个版本都能用；队列消息还能带上复制集归属，在 provider 端按订阅过滤。

`ProcessUtility` 钩子点本身在 `src/backend/tcop/utility.c:ProcessUtility_hook`：

```c
/* src/backend/tcop/utility.c:70-70 */
ProcessUtility_hook_type ProcessUtility_hook = NULL;
```

框架在 `src/backend/tcop/utility.c:ProcessUtility` 的 `ProcessUtility` 里调用它：

```c
/* src/backend/tcop/utility.c:498-508 */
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

而实际调用钩子的判断在 `src/backend/tcop/utility.c:ProcessUtility`：

```c
/* src/backend/tcop/utility.c:518-525 */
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

pglogical 2.0 树里的钩子实现正是照这个纪律写的：看见 `TRUNCATE` 语句先记下、转发给下一层钩子或 `standard_ProcessUtility`、执行完再逐表写队列。消息载荷是 `{"schema_name": ..., "table_name": ...}` 这样的 JSON 文本。

代价随之而来：`TRUNCATE ... CASCADE` 的级联只在 provider 生效，`RESTART IDENTITY` 不复制——官方 README 明说了这两条。

### DROP 的依赖检查

DROP 比 TRUNCATE 危险得多——它可能删掉下游还在用的对象。pglogical 挂了另一个钩子来防这个：`object_access_hook`，定义在 `src/backend/catalog/objectaccess.c:object_access_hook`：

```c
/* src/backend/catalog/objectaccess.c:22-23 */
object_access_hook_type object_access_hook = NULL;
object_access_hook_type_str object_access_hook_str = NULL;
```

2.0 树里这个钩子的行为有几个值得记的细节：只处理 `OAT_DROP` 访问类型；内部删除（`PERFORM_DELETION_INTERNAL`）直接放行，不然系统自己的目录维护都会被拦；正在卸载 pglogical 自身时也不拦。删除行为取自「最近一条 DROP 语句」的 CASCADE/RESTRICT 设置；而 apply 会话处于 replica 角色时强制 CASCADE。

框架侧提供的是「在对象被 drop 时通知你」这个能力，**判断逻辑完全在插件里**。pglogical 把它做成了「DROP 前检查下游依赖」。

### 序列同步

序列是逻辑复制里一个容易被忽略的坑。序列的 `nextval` **不产生行变更**，所以原生逻辑复制不同步序列——订阅端的序列会独立增长，和主库完全脱节。

pglogical 的解法分两层。记账层：每条加入复制集的序列在 `pglogical.sequence_state` 里有一行，三个字段——序列 OID、`cache_size`、上次推过的 `last_value`，初始 `cache_size` 是 1000。

推送层（按 2.0 树的实现）：管理进程周期扫描状态表，消耗不足「上次记录值 + 半个 cache」就跳过；推送时写入 `last_value + cache_size`，即给订阅端一个**预支的未来值**；序列消耗太快（连一个 cache 都没撑住）就把 `cache_size` 翻倍，上限 100 万。

触发时机值得记一下：不是每次 `nextval` 都同步，而是**消耗过半才同步**。理由是减少队列表的写入频率——序列通常一次取走一批（cache）值，缓存没消耗完就同步是浪费。

同步本身也走队列：载荷是 `{"schema_name": ..., "sequence_name": ..., "last_value": ...}` 的 JSON，消息类型 `SEQUENCE`。订阅端拿到的序列值因此可能比主库当前值多出最多一个 cache_size——不会落后，代价是本地用这个序列写数据时会有一段跳号。

## 取舍：pglogical 补了什么、代价是什么

| 能力 | 原生逻辑复制 | pglogical | 代价 |
| --- | --- | --- | --- |
| 行级过滤 | PG 15 起有（publish 的 WHERE 子句） | 有（布尔表达式，挂在复制集上） | 表达式在解码端求值，有开销 |
| 复制粒度开关 | `publish` 选项级（insert/update/delete/truncate） | 每个复制集四个布尔 | 需要自己规划复制集 |
| 多上游 | 一订阅一 publisher，冲突即停 | 多 provider 聚合 + 冲突策略 + origin 防环 | 拓扑与元数据自管 |
| DDL 复制 | 无 | 有（`replicate_ddl_command`） | 用户要自己提供 SQL 文本；不能自动 deparse |
| TRUNCATE 复制 | PG 11 起有（truncate_cb） | 有（队列消息，9.4 即可用） | CASCADE/RESTART IDENTITY 语义不跟过去 |
| 序列同步 | 无 | 有（cache 预支机制） | 订阅端有一段跳号 |
| 冲突处理 | 报告（七类枚举 + 统计视图） | 插件内策略化解决 | 策略全局配置；观察靠 pglogical 自己的接口 |
| 流式大事务 | PG 14 起支持 | 不支持（实现早于 streaming） | 大事务内存占用更高；每换 PG 大版本要重新编译 |

**最值得强调的一条取舍**：pglogical 的 DDL 复制要求用户自己提供可执行的 SQL 文本，这意味着**它绕过了 deparse 问题，但也把 deparse 问题留给了用户**。

`pglogical.replicate_ddl_command($$ create table ... $$)` 里那段 SQL，是你手写的。PG 的 `pg_event_trigger_ddl_commands()` 只能告诉你「改了哪些对象」，给不出可重放的语句。所以：

- 用 `pglogical.replicate_ddl_command` 时，你要保证写出来的 SQL 在两端语义一致；
- 想自动捕获 DDL，就得自己写事件触发器 + deparse 逻辑（这也是 `pgl_ddl_deploy`、`logical_ddl` 这些扩展在做的事）。

pglogical 不是「自动 DDL 复制方案」，它是「DDL 复制通道」。通道给你了，往里填什么是你自己的事。

## 什么时候选 pglogical，什么时候用原生

把前文的机制差异折算成选型判断：

| 场景 | 选什么 | 依据 |
| --- | --- | --- |
| 同版本单向 DML | 原生 | 零外部依赖，跟随 PG 版本升级 |
| DDL 要跟着数据走 | pglogical 或外置工具 | 原生没有 DDL 通道 |
| TRUNCATE / 行过滤 / 列清单 | 原生（PG 11+ / 15+）即可 | `truncate_cb` 与 publication WHERE 已覆盖 |
| 源端是 PG 9.4 / 9.5 老库 | pglogical | 原生逻辑复制 PG 10 才有 |
| 多上游汇聚且冲突要自动收敛 | pglogical | 五档冲突策略 + origin 防环 |
| 序列值同步 | pglogical | 原生不同步序列 |
| 超大事务不想全内存缓存 | 原生（PG 14+） | 原生有 streaming，pglogical 没有 |

一句话判断：**缺的是「通道」（DDL、序列），找 pglogical；缺的是「策略」（过滤、流式、冲突报告），先看原生版本够不够新**。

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

注意 `synchronize_data := true`——它会触发一次初始数据同步（队列里写入一条 `TABLE_SYNC` 消息，apply 侧拉起同步流程）。漏掉这个参数，订阅端会一直等初始同步。

### 坑 2：DDL 与依赖它的 DML 不在同一事务

机制五讲过。症状是订阅端报「relation does not exist」或者数据错位。解法：把 DDL 和相关 DML 放进同一个显式事务。

### 坑 3：apply worker 用的是 `session_replication_role = replica`

这意味着**订阅端的普通触发器不会执行**。如果你在订阅端有个触发器做审计、算派生列，它不会被触发；需要的话得显式用 `ALTER TABLE ... ENABLE ALWAYS TRIGGER`。顺带一提，这也是为什么「订阅端自己的写入不会反馈回上游」——保护是双向的。

### 坑 4：复制槽是单点

pglogical 依赖复制槽记录每个订阅者的位置。订阅者节点挂了、槽没了，那个位置就丢了——重新初始化需要重新做一次数据同步。

槽的名字有规律可循：2.0 树的 `gen_slot_name` 生成 `pgl_<库名>_<provider>_<订阅名>`，三段各自哈希截短到 16 字符以内——排查时按 `pgl_` 前缀过滤即可。监控复制槽是日常运维的必做项：

```sql
SELECT slot_name, plugin, active, restart_lsn, confirmed_flush_lsn
FROM pg_replication_slots;
```

`plugin` 那一列会显示 `pglogical_output`——这同时也是「pglogical_output 确实被装载了」的直接证据。

### 坑 5：不要把 pglogical 当成双向复制用

pglogical 支持多主，但**同一张表在两个节点都写**是冲突场景，不是常规用法。pglogical 的 origin 过滤在订阅配了空 `forward_origins` 时丢弃全部带 origin 的事务，正是为了让常规多上游场景不形成环路。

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

pglogical 相对原生逻辑复制补齐的核心是两件事：**DDL 与序列的复制通道**（行级过滤、TRUNCATE、流式这些原生如今也有各自的答案，见上面的决策表）。代价是它有自己的 apply worker、不支持流式传输、跨大版本要重新编译。

但把这些补齐放在 PG 的逻辑解码框架下看，会发现一件更值得记住的事：**pglogical 真正补的是一条复制通道**——用一张队列表当协议，让 DDL、TRUNCATE、序列搭 DML 通道的便车。它没有扩展解码框架，没有增加新的 rmgr，也没有扩展复制协议，用的全是框架已有的钩子。

这个思路值得借鉴：**当底层框架缺一条通道时，先找一条已经通的通道，把新语义编码进去。**

读到这里，下一步建议按两条走。动手前先看同系列的下一篇——[pglogical.so：加载机制拆解](../pglogical.so.md)，它把 `shared_preload_libraries` 的 dlopen、`CREATE EXTENSION` 的 SQL 装载和 `MODULE_PATHNAME` 替换逐个拆开，正好补上本文没展开的「扩展怎么被装进进程」这一段。

动手时按顺序来：先用 `test_decoding` 确认框架侧的逻辑流是通的，再装 pglogical 验证 DML，最后才试 DDL——DDL 那一步依赖复制集配置和事务边界，是最容易出问题的地方。

# reference

1. https://www.modb.pro/db/11333
2. PostgreSQL 18.7 源码树 `REL_18_7`（commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）
3. pglogical 源码树：https://github.com/2ndQuadrant/pglogical （本文 pglogical 侧行为按 `REL2_0_0` 分支核准）
