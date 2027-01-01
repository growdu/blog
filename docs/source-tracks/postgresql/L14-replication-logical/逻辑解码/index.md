---
description: "用两个会话观察先写后提交的事务，理解解码、重组、目录快照和旧 WAL 保留之间的关系。"
---
# 逻辑解码：从 WAL 到行级变更

> [打开 PG18 实验台 · 切换 A 事务提交或回滚](/labs/logical-replication/#decode)

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。逻辑解码全景：WAL 到行级变更的还原链路、输出插件回调表、`get_changes`/`peek_changes` 两条读路径、reorder buffer 内存上限与落盘、快照与 xmin 冻结、各输出插件取舍，结合 PostgreSQL 18.7（REL_18_7）源码 | 2026-03-03 |
| growdu | 2026-12-24 复查升级至深稿基准：补启动与上下文建立、WAL 记录到回调分派两节的 decode.c/logical.c/walsender.c 源码走读，新增全景、启动时序、分派路径、示例插件输出四张图与 decode.c 分派一个新锚源码块，锚点全部按 REL_18_7 重核，超长段拆分过 AIF-03，收尾补速查表并接到组内下一篇 LogLogicalMessage详解 | 2026-12-24 |

> 先用两笔订单验证事务的输出顺序，再跟着 DecodeUpdate、ReorderBuffer 和插件回调阅读。用 peek 可以反复查看同一批未消费的变化，get 会推进消费位置。

## 先猜结果，先写入的订单会先到吗？

沿用[入门实验](../learning-path/13-logical-replication.md)的 orders 表。先把订单 1 的金额设为 100，再增加一笔金额为 50 的订单 2，等订阅端追平。两个会话各改一行，避免行锁把并发变成排队。以下演示普通非流式事务，金额按订阅端每次新取的快照展示。

<style>
.pg-decode {border:1px solid #94a3b8;border-radius:14px;padding:16px;margin:20px 0;overflow-wrap:anywhere}
.pg-decode label {display:inline-block;color:inherit;font-size:inherit;border:1px solid #94a3b8;border-radius:8px;padding:6px 10px;margin:4px;cursor:pointer}
.pg-decode label:has(:checked) {background:#0f766e;color:white}
.pg-decode label:focus-within {outline:3px solid #d97706}
.pg-decode input[type=radio] {position:absolute;opacity:0;width:1px;height:1px}
.pg-decode section {padding:12px;border-left:3px solid #0d9488;margin-top:10px}
@supports selector(:has(*)) {
.pg-decode section {display:none}
.pg-decode:has(#pg-decode-0:checked) section:nth-child(1) {display:block}
.pg-decode:has(#pg-decode-1:checked) section:nth-child(2) {display:block}
.pg-decode:has(#pg-decode-2:checked) section:nth-child(3) {display:block}
.pg-decode:has(#pg-decode-3:checked) section:nth-child(4) {display:block}
.pg-decode:has(#pg-decode-4:checked) section:nth-child(5) {display:block}
}
@media (prefers-reduced-motion:no-preference) { .pg-decode section {animation:pgStep .25s ease-out} }
@keyframes pgStep {from {opacity:.4;transform:translateY(5px)} to {opacity:1;transform:translateY(0)}}
</style>
<div class="pg-decode" role="group" aria-label="订阅端金额 · 订单 1 / 订单 2">
<strong>订阅端金额 · 订单 1 / 订单 2</strong><div>
<label><input type="radio" name="pg-decode" id="pg-decode-0" checked>① A 写入</label>
<label><input type="radio" name="pg-decode" id="pg-decode-1">② B 写入</label>
<label><input type="radio" name="pg-decode" id="pg-decode-2">③ B 提交</label>
<label><input type="radio" name="pg-decode" id="pg-decode-3">④ A 提交</label>
<label><input type="radio" name="pg-decode" id="pg-decode-4">④ A 回滚</label>
</div><div aria-live="polite">
<section><strong>100 / 50　·　A 等待提交</strong><p>A 开始事务，把订单 1 改成 120。解码器读取到这条堆记录时，把变化挂到 A 的事务下。</p></section>
<section><strong>100 / 50　·　A、B 都未提交</strong><p>B 把订单 2 改为 70。WAL 中两笔事务的记录可以交错，ReorderBuffer 用事务 ID 区分它们。</p></section>
<section><strong>100 / 70　·　先输出 B</strong><p>B 的提交记录先出现。B 的变化经过 pgoutput 发出并在订阅端提交。A 还没有结果，不能排在 B 前面发出。</p></section>
<section><strong>120 / 70　·　输出顺序 B → A</strong><p>继续上一步，若 A 提交，解码器输出 A 的变更。订阅端应用完两笔事务后，两行都更新了。</p></section>
<section><strong>100 / 70　·　只输出 B</strong><p>回到第 ③ 步，改让 A 回滚。解码器丢弃 A 的待输出变化，B 已经提交的结果得以保留。</p></section>
</div></div>

在发布端打开两个 psql 会话，按注释切换。第 3 步后保持 A 打开，在订阅端用自动提交模式反复查询 `SELECT * FROM public.orders ORDER BY id;`，看见 100 和 70 后再选最后一步。

```sql
-- 准备，执行一次，确保订单 2 尚不存在
UPDATE public.orders SET amount = 100 WHERE id = 1;
INSERT INTO public.orders VALUES (2, 50);
-- 1 · 会话 A
BEGIN;
UPDATE public.orders SET amount = 120 WHERE id = 1;
-- 2、3 · 切换到会话 B
BEGIN;
UPDATE public.orders SET amount = 70 WHERE id = 2;
COMMIT;
-- 4 · 回到 A，二选一
ROLLBACK;
-- COMMIT;
```

在 PG18 的 `src/backend/replication/logical/decode.c` 中，沿 `DecodeUpdate` 找到 `ReorderBufferQueueChange`，再比较 `DecodeCommit` 与 `DecodeAbort`。大事务启用 streaming 时，部分变化能在提交前发出，其他会话看到的结果仍由事务结局决定。实验完成后可在发布端删除订单 2，将订单 1 恢复为 120。

### 为什么 B 先到了，WAL 却可能还不能回收？

让 A 先写、B 后写。此时有三种次序。WAL 先记 A 的修改。B 的提交记录先出现，所以普通解码路径先输出 B。消费者可以确认 B 的进度，但解码器重启时可能还需要从 A 的早期记录重新构建事务。

1. 在[交错事务实验](/labs/logical-replication/#decode)停在 B 提交，记录两端金额。
2. 切到[复制槽实验](/labs/logical-replication/#slot)，让反馈到达，观察哪一条线仍然落后。
3. 读[LSN 全景](../postgresql-logical-replication-lsn-flow/index.md)，找出能让 restart_lsn 前移的条件。A 结束只解除一种限制，解码器还需要提出安全候选位置并满足确认条件。

如果你关心一行最终变成了什么消息，直接做[行过滤实验](../逻辑复制源码分析.md)。如果你关心解码器为什么能读到当时的表定义，继续读下面的历史快照部分。

## 逻辑解码是什么：把 WAL 还原成行级事件

一条 UPDATE 落进 WAL 之后，只是一段二进制：页号、块内偏移、字节串，没有表名和列名。物理复制不需要这层语义——备库和主库页对页一样，字节原样搬过去就行。订阅端和外部系统要的是「表 t1 的 id 列从 1 变成 2」这样的行级事件。把页字节翻译回行级事件，就是逻辑解码要解决的问题。

这件事拆成四步，缺一步输出就不对：

- WAL 里怎么认出属于逻辑解码的记录（resource manager 分派）
- 乱序提交的事务怎么按提交序拼回去（reorder buffer）
- 读历史 WAL 时系统表已经变了，可见性按哪个快照算（historic snapshot）
- 拼好的变更按什么格式交给外部（输出插件回调表）

逻辑解码（Logical Decoding）是 PostgreSQL（及其扩展版本）提供的一套机制，用来将 WAL（物理日志）中的数据修改恢复成“逻辑级别”的变更事件：

- INSERT → 行数据
- UPDATE → old/new tuple
- DELETE → old tuple key
- TRUNCATE → 表名
-（扩展）DDL → SQL 语句或结构变化

最终将这些变更输出给消费端：订阅者（logical replication）、Kafka / Flink / CDC / DataHub、自定义插件（wal2json、decoderbufs 等）。核心链路如下，PostgreSQL 18.7 的实现按这条链展开：

```mermaid
flowchart TB
  W["WAL 日志<br/>页字节流"] --> R["WAL Reader<br/>XLogReadRecord"]
  R --> D["Decode WAL<br/>LogicalDecodingProcessRecord"]
  D --> RB["ReorderBuffer<br/>按事务攒 · 按内存上限流式或落盘"]
  RB --> OP["OutputPlugin<br/>test_decoding / wal2json / pgoutput"]
  OP --> OUT["消费端<br/>SQL 函数返回 / walsender 流出"]
```

## 边界：版本、前置条件与适用范围

本文源码坐标全部对着 **PostgreSQL 18.7**（`REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）。先把边界钉清楚——三个硬前置、一道 PG 18 新闸、适用与不适用：

- `wal_level >= logical`。这是硬门槛，检查代码在 `CheckLogicalDecodingRequirements()`（`src/backend/replication/logical/logical.c:CheckLogicalDecodingRequirements`）：

```c
// src/backend/replication/logical/logical.c:145-167
/*
 * Make sure the current settings & environment are capable of doing logical
 * decoding.
 */
void
CheckLogicalDecodingRequirements(void)
{
	CheckSlotRequirements();

	/*
	 * NB: Adding a new requirement likely means that RestoreSlotFromDisk()
	 * needs the same check.
	 */

	if (wal_level < WAL_LEVEL_LOGICAL)
		ereport(ERROR,
				(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
				 errmsg("logical decoding requires \"wal_level\" >= \"logical\"")));

	if (MyDatabaseId == InvalidOid)
		ereport(ERROR,
				(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
				 errmsg("logical decoding requires a database connection")));
```

- 必须有一个逻辑复制槽（logical slot）。物理槽不行，`CreateDecodingContext()` 里会明确拒绝：`cannot use physical replication slot for logical decoding`（`src/backend/replication/logical/logical.c:CreateDecodingContext`）。
- 槽和消费端必须在**同一个数据库**里，否则报 `replication slot "%s" was not created in this database`。
- PG 18 又加一道闸：输出插件库必须在 `output_plugin_libraries` 白名单里（`src/backend/utils/misc/guc_tables.c:ConfigureNamesString`），否则报 `library "%s" may not be used as an output plugin`。
- 适用：CDC 管道、跨库数据交换、跨版本迁移的 DML 抽取、需要精确控制表级/列级过滤的场景。
- 不适用：需要 DDL 自动同步的场景（原生 `pgoutput` 不传 DDL，见下文），以及要求毫秒级延迟但数据量大的场景——逻辑解码要等事务提交才输出，这是它的本质约束。

## 异构数据库同步：GaussDB 与 PolarDB 的两条改造路

异构数据库同步，即将不同类型、不同结构的数据库之间的数据进行同步处理，比如从 Oracle 迁到 PostgreSQL。以 GaussDB 作为源库的 DRS 同步原理如下。

![alt text](./image.png)

DRS 驱动源端数据库 GaussDB 实时解析 WAL 日志，生成逻辑日志，随后转换为目标数据库的 SQL 并驱动执行，该过程被称为逻辑复制。WAL 日志包含所有数据变更与诸多内部实现细节，逻辑解码将其解析为 **JSON、二进制或者固定的 text 格式**的逻辑日志，用户和同步工具按需解析。对源端来说，核心问题就是如何完成这一步转换，即**逻辑解码**。

启用逻辑解码时，GaussDB 除了写事务的基本操作，还会把少量解码辅助信息（例如 csn 快照，用于解码阶段的可见性判断）记进 WAL，并创建一个逻辑复制槽——阻止已落盘的 WAL 被删除，防止解码所需的系统表记录被清理。

![alt text](./image-1.png)

如上图所示，逻辑解码包括**数据来源、读取/加载、解码、重排/发送**几个模块：从 WAL 捕获用户表 DML 变更，依据物理存储标识和 csn 加载对应时刻的系统表元数据，把强耦合的内部信息转成与数据库实现无关的逻辑变更记录，最后重排和发送。

GaussDB 逻辑解码分两种方式：串行解码在同一个线程内完成读取、解码、发送，解码耗时占全流程 70% 以上，约 3-5M/s；并行解码通过多线程并发执行，压缩解码阶段的耗时。

### DDL 解码

GaussDB 支持在 DDL 的 SQL 执行阶段解析语句的解析树，把结果组装为 JSON 字符串，并新增一种 WAL 日志类型写入；解码线程读到该类型时按原 JSON 格式输出。`alter table t1 add column col3 varchar(64)` 的解码结果如下。

![alt text](./image-3.png)

PolarDB-PG 走的是另一条路：增强 `ProcessUtility_hook`，DDL 执行时捕获 AST（parse tree），通过 deparse 还原 SQL，再用 logical message WAL record 写进 WAL，subscriber 读到 WAL 后即可得到 DDL。原生 PostgreSQL 两条路都没有——后文「第三方插件」会回到这个对照。

## PG 侧：输出插件接口

前面框图最后那个方框 OutputPlugin，在 PostgreSQL 里是一张**回调表**。插件库导出一个 `_PG_output_plugin_init` 符号，签名如下：

```c
// src/include/replication/output_plugin.h:32-49
/*
 * Type of the shared library symbol _PG_output_plugin_init that is looked up
 * when loading an output plugin shared library.
 */
typedef void (*LogicalOutputPluginInit) (struct OutputPluginCallbacks *cb);

extern PGDLLEXPORT void _PG_output_plugin_init(struct OutputPluginCallbacks *cb);

/*
 * Callback that gets called in a user-defined plugin. ctx->private_data can
 * be set to some private data.
 *
 * "is_init" will be set to "true" if the decoding slot just got defined. When
 * the same slot is used from there one, it will be "false".
 */
typedef void (*LogicalDecodeStartupCB) (struct LogicalDecodingContext *ctx,
										OutputPluginOptions *options,
										bool is_init);
```

PG 侧加载它时会检查三个回调**必须**存在，缺一个就报错：

```c
// src/backend/replication/logical/logical.c:829-849
static void
LoadOutputPlugin(OutputPluginCallbacks *callbacks, const char *plugin)
{
	LogicalOutputPluginInit plugin_init;

	plugin_init = (LogicalOutputPluginInit)
		load_external_function(plugin, "_PG_output_plugin_init", false, NULL);

	if (plugin_init == NULL)
		elog(ERROR, "output plugins have to declare the _PG_output_plugin_init symbol");

	/* ask the output plugin to fill the callback struct */
	plugin_init(callbacks);

	if (callbacks->begin_cb == NULL)
		elog(ERROR, "output plugins have to register a begin callback");
	if (callbacks->change_cb == NULL)
		elog(ERROR, "output plugins have to register a change callback");
	if (callbacks->commit_cb == NULL)
		elog(ERROR, "output plugins have to register a commit callback");
}
```

`begin_cb` / `change_cb` / `commit_cb` 三件套是硬性要求。`truncate_cb`、`message_cb`、`filter_by_origin_cb` 是可选的，但缺了会直接影响功能——比如没有 `filter_by_origin_cb` 就做不了复制环路防护。PG 自带的 `pgoutput` 就是这么实现的：

```c
// src/backend/replication/pgoutput/pgoutput.c:260-284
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

	/* transaction streaming */
	cb->stream_start_cb = pgoutput_stream_start;
	cb->stream_stop_cb = pgoutput_stream_stop;
	cb->stream_abort_cb = pgoutput_stream_abort;
	cb->stream_commit_cb = pgoutput_stream_commit;
	cb->stream_change_cb = pgoutput_change;
	cb->stream_message_cb = pgoutput_message;
	cb->stream_truncate_cb = pgoutput_truncate;
```

`test_decoding` 是另一个例子（`contrib/test_decoding/test_decoding.c:_PG_output_plugin_init`），它多了一个 `filter_by_origin_cb`：

```c
// contrib/test_decoding/test_decoding.c:129-154
/* specify output plugin callbacks */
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
	cb->filter_prepare_cb = pg_decode_filter_prepare;
	cb->begin_prepare_cb = pg_decode_begin_prepare_txn;
	cb->prepare_cb = pg_decode_prepare_txn;
	cb->commit_prepared_cb = pg_decode_commit_prepared_txn;
	cb->rollback_prepared_cb = pg_decode_rollback_prepared_txn;
	cb->stream_start_cb = pg_decode_stream_start;
	cb->stream_stop_cb = pg_decode_stream_stop;
	cb->stream_abort_cb = pg_decode_stream_abort;
	cb->stream_prepare_cb = pg_decode_stream_prepare;
	cb->stream_commit_cb = pg_decode_stream_commit;
	cb->stream_change_cb = pg_decode_stream_change;
	cb->stream_message_cb = pg_decode_stream_message;
	cb->stream_truncate_cb = pg_decode_stream_truncate;
}
```

这张回调表不是被 reorder buffer 直接调用的——中间隔着一层 wrapper，装配点在 `StartupDecodingContext()`（`src/backend/replication/logical/logical.c:StartupDecodingContext`）。

`ctx->reorder->begin` / `apply_change` / `commit` 分别指向 `begin_cb_wrapper` / `change_cb_wrapper` / `commit_cb_wrapper`。

wrapper 做两件事：把插件回调挂上错误上下文，出错时报得出是哪个回调、哪个 LSN；再管理输出闸门——`accept_writes` 只在 begin/change/commit 回调期间为 true，插件在别的时机调 `OutputPluginPrepareWrite` 会直接报错。

**插件能看到的数据**都在 `LogicalDecodingContext` 里（`src/include/replication/logical.h:LogicalDecodingContext`），核心字段是这几个：

| 字段 | 类型 | 作用 |
| --- | --- | --- |
| `context` | `MemoryContext` | 解码上下文的内存上下文，插件该在里面分配 |
| `slot` | `ReplicationSlot *` | 关联的复制槽，`slot->data.plugin` 是插件名 |
| `reader` | `XLogReaderState *` | WAL 读取器 |
| `reorder` | `struct ReorderBuffer *` | 事务重排缓冲区 |
| `snapshot_builder` | `struct SnapBuild *` | 快照构建器 |
| `output_plugin_private` | `void *` | 插件自己的状态，PG 不碰 |
| `accept_writes` | `bool` | PG 告诉插件「现在可以写了」的闸门 |

## PG 侧：启动与上下文怎么建立

无论从 SQL 函数还是 walsender 进来，都要先建一个解码上下文：校验槽、定起点、装插件、建 reader / reorder / snapbuild 三个大件，等快照一致才真正开工。

```mermaid
sequenceDiagram
  participant C as 调用方(SQL 函数或 walsender)
  participant L as logical.c
  participant P as 输出插件
  participant SB as SnapBuild

  C->>L: ReplicationSlotAcquire(槽名)
  C->>L: CreateDecodingContext(start_lsn, options)
  L->>L: 校验槽、定起点、建三大件(608/665)
  L->>P: LoadOutputPlugin → startup_cb
  C->>L: DecodingContextFindStartpoint
  L->>SB: 从 restart_lsn 逐条读 WAL 喂快照
  SB->>L: 到达 SNAPBUILD_CONSISTENT
  L->>L: confirmed_flush = 一致点
```

start_lsn 有一条容易误判的规则：传比 `confirmed_flush` 更早的位置不报错，直接前推并打一条 LOG。源码注释的解释是：客户端为配合同步复制，确认一个「没什么可做」的 LSN 是常态，不该当错误处理（`src/backend/replication/logical/logical.c:CreateDecodingContext`）。

SQL 与 walsender 两个入口共用这套上下文，差别在 reader 的页读取回调：SQL 侧用 `read_local_xlog_page`，walsender 侧用 `logical_read_xlog_page`（能等新 WAL 到来再返回）。

walsender 的入口 `StartLogicalReplication()`（`src/backend/replication/walsender.c:StartLogicalReplication`）先过一遍前置检查，`ReplicationSlotAcquire()` 拿槽，`CreateDecodingContext()` 传入 `WalSndPrepareWrite` / `WalSndWriteData`。

流式路径的「写出去」落在 walsender 的复制协议发送上，与 SQL 函数路径共用同一套上下文和 wrapper。

上下文建好不等于能出变更——快照要先追上历史。`DecodingContextFindStartpoint()`（`src/backend/replication/logical/logical.c:DecodingContextFindStartpoint`）从 restart_lsn 逐条读 WAL 喂快照，到 CONSISTENT 才停，把一致点写进 `confirmed_flush`。

新建槽后的第一次读取因此有一段只推进快照、不输出的「热身」。

## PG 侧：两条读取路径

消费端通过两个 SQL 函数读变更，签名几乎一样，区别只有一个 `confirm` 布尔值：

| 函数 | confirm | 语义 |
| --- | --- | --- |
| `pg_logical_slot_get_changes` | true | 消费并推进槽的 confirmed_flush |
| `pg_logical_slot_peek_changes` | false | 只看不消费，不推进槽 |

它们共用同一个 guts 函数：

```c
// src/backend/replication/logical/logicalfuncs.c:327-343
/*
 * SQL function returning the changestream as text, consuming the data.
 */
Datum
pg_logical_slot_get_changes(PG_FUNCTION_ARGS)
{
	return pg_logical_slot_get_changes_guts(fcinfo, true, false);
}

/*
 * SQL function returning the changestream as text, only peeking ahead.
 */
Datum
pg_logical_slot_peek_changes(PG_FUNCTION_ARGS)
{
	return pg_logical_slot_get_changes_guts(fcinfo, false, false);
}
```

**调试时务必用 `peek_changes`。** `get_changes` 会推进 `confirmed_flush`，一旦调过就回不去了。第四个参数是 `options` 数组，格式是**扁平的 name/value 对**，元素个数必须是偶数，形如 `ARRAY['proto_version', '1']`，PG 侧的解析代码对应这段：

```c
// src/backend/replication/logical/logicalfuncs.c:150-186
	/* Deconstruct options array */
	ndim = ARR_NDIM(arr);
	if (ndim > 1)
	{
		ereport(ERROR,
				(errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
				 errmsg("array must be one-dimensional")));
	}
	else if (array_contains_nulls(arr))
	{
		ereport(ERROR,
				(errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
				 errmsg("array must not contain nulls")));
	}
	else if (ndim == 1)
	{
		int			nelems;
		Datum	   *datum_opts;
		int			i;

		Assert(ARR_ELEMTYPE(arr) == TEXTOID);

		deconstruct_array_builtin(arr, TEXTOID, &datum_opts, NULL, &nelems);

		if (nelems % 2 != 0)
			ereport(ERROR,
					(errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
					 errmsg("array must have even number of elements")));

		for (i = 0; i < nelems; i += 2)
		{
			char	   *optname = TextDatumGetCString(datum_opts[i]);
			char	   *opt = TextDatumGetCString(datum_opts[i + 1]);

			options = lappend(options, makeDefElem(optname, (Node *) makeString(opt), -1));
		}
	}
```

options 最终传到插件的 `startup_cb`。`pgoutput` 认得 `proto_version`、`publication_names`、`binary`、`messages`、`streaming`、`two_phase`、`origin` 这几个。

解析在 `parse_output_parameters()`（`src/backend/replication/pgoutput/pgoutput.c:parse_output_parameters`），传错名字报 `unrecognized parameter` 一类的错。

guts 函数拿到上下文后从 restart_lsn 逐条读；confirm 为 true 才调 `LogicalConfirmReceivedLocation()` 推进 `confirmed_flush` 并把槽标脏（`src/backend/replication/logical/logicalfuncs.c:pg_logical_slot_get_changes_guts`）。peek 路径什么都不动——「二选一」的实现就这一处 if。

## PG 侧：WAL 记录到回调的分派

每条 WAL 记录进入解码器的第一站是 `LogicalDecodingProcessRecord()`：先给子事务挂到顶层事务，再按 resource manager 找对应的 decode 函数（`src/backend/replication/logical/decode.c:LogicalDecodingProcessRecord`）：

```c
/* src/backend/replication/logical/decode.c:105-123 */
	if (TransactionIdIsValid(txid))
	{
		ReorderBufferAssignChild(ctx->reorder,
								 txid,
								 XLogRecGetXid(record),
								 buf.origptr);
	}

	rmgr = GetRmgr(XLogRecGetRmid(record));

	if (rmgr.rm_decode != NULL)
		rmgr.rm_decode(ctx, &buf);
	else
	{
		/* just deal with xid, and done */
		ReorderBufferProcessXid(ctx->reorder, XLogRecGetXid(record),
								buf.origptr);
	}
}
```

事务类记录（rmid 为 XACT）进 `xact_decode()`，按 `XLOG_XACT_OPMASK` 分给 COMMIT/ABORT/ASSIGNMENT/INVALIDATIONS 各自的分支；堆变更记录进 `heap2_decode()`，按动作拆成 INSERT/UPDATE/DELETE 交给 reorder buffer。完整分派路径如下：

```mermaid
flowchart TB
  PR["LogicalDecodingProcessRecord<br/>decode.c:88"] --> RM{"GetRmgr(rmid)<br/>rm_decode 是否注册"}
  RM -->|"XACT"| XD["xact_decode<br/>先查快照状态"]
  XD -->|"快照未到 FULL_SNAPSHOT"| SKIP["直接 return<br/>不产出任何变更(decode.c:212)"]
  XD -->|"COMMIT 记录"| DC["DecodeCommit"]
  DC -->|"别的库 / 别的 origin"| FG["ReorderBufferForget<br/>整条丢弃"]
  DC -->|"本库事务"| RC["ReorderBufferCommit"]
  RC --> RP["ReorderBufferReplay"]
  RP -->|"base_snapshot 为 NULL"| CLN["ReorderBufferCleanupTXN<br/>空事务不输出"]
  RP -->|"有基快照"| PT["ReorderBufferProcessTXN<br/>begin → change×N → commit"]
  PT --> CB["wrapper 层设闸门后<br/>转插件 begin/change/commit_cb"]
```

这条链上有三个值得驻留的判断。其一，`xact_decode()` 开头一道闸：快照没建到 FULL_SNAPSHOT，事务记录一律不处理（`src/backend/replication/logical/decode.c:xact_decode`），这就是启动「热身」阶段不出数据的原因。

其二，COMMIT 记录走 `DecodeCommit()`：先让 SnapBuild 判断事务能不能解码，不能就整条 `ReorderBufferForget`；能才登记子事务并触发 `ReorderBufferCommit()`（`src/backend/replication/logical/decode.c:DecodeCommit`）。

提交回放入口 `ReorderBufferReplay()` 还有一个反直觉分支：没有 base_snapshot 的事务直接清理、不回放（`src/backend/replication/logical/reorderbuffer.c:ReorderBufferReplay`）——没做过需要解码的改动，就没什么可输出。

其三，把变更送到插件的是 `ReorderBufferProcessTXN()`：begin 发一次、change 逐条、commit 收尾（`src/backend/replication/logical/reorderbuffer.c:ReorderBufferProcessTXN`）。这些 `rb->begin` / `rb->commit` 指向 wrapper 而非插件回调——上一节装配的正是这一层。

## PG 侧：reorder buffer 存了什么

Reorder buffer 是框图里那个「重组事务」的方框。它的核心是一个事务表 + 一个变更链表。变更的类型是一个枚举（`src/include/replication/reorderbuffer.h:ReorderBufferChangeType`）：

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

前四个是给插件看的，后面的 `INTERNAL_*` 是解码器内部用的元数据（快照、command id、tuple cid、乐观插入的确认与中止）。

每条变更的实际内容由一个 union 承载（`src/include/replication/reorderbuffer.h:ReorderBufferChange`）：

```c
// src/include/replication/reorderbuffer.h:76-107
typedef struct ReorderBufferChange
{
	XLogRecPtr	lsn;

	/* The type of change. */
	ReorderBufferChangeType action;

	/* Transaction this change belongs to. */
	struct ReorderBufferTXN *txn;

	RepOriginId origin_id;

	/*
	 * Context data for the change. Which part of the union is valid depends
	 * on action.
	 */
	union
	{
		/* Old, new tuples when action == *_INSERT|UPDATE|DELETE */
		struct
		{
			/* relation that has been changed */
			RelFileLocator rlocator;

			/* no previously reassembled toast chunks are necessary anymore */
			bool		clear_toast_afterwards;

			/* valid for DELETE || UPDATE */
			HeapTuple	oldtuple;
			/* valid for INSERT || UPDATE */
			HeapTuple	newtuple;
		}			tp;
```

所以「reorder buffer 存了什么」的答案是：**存的是已经组装好的 HeapTuple**（oldtuple / newtuple），不是原始的 WAL 字节。解码器在读 WAL 时就把 tuple 拼好了，重排缓冲只是按事务把它们攒起来。

事务本身（`ReorderBufferTXN`）还挂着这些东西：

- `base_snapshot` —— 这个事务用的基快照（`src/include/replication/reorderbuffer.h:base_snapshot`）
- `changes` —— 变更链表
- `tuplecids` —— `(relation, ctid) => (cmin, cmax)` 映射，用来还原 catalog tuple 的可见性
- `invalidations` —— 缓存失效消息
- `size` / `total_size` —— 内存占用统计

### 内存上限与落盘

内存上限 `logical_decoding_work_mem`（`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`）控制。超限后 `ReorderBufferCheckMemoryLimit()`（`src/backend/replication/logical/reorderbuffer.c:ReorderBufferCheckMemoryLimit`）**优先 stream 出去**，流不了才落盘：

```c
// src/backend/replication/logical/reorderbuffer.c:4050-4087
	{
		/*
		 * Pick the largest non-aborted transaction and evict it from memory
		 * by streaming, if possible.  Otherwise, spill to disk.
		 */
		if (ReorderBufferCanStartStreaming(rb) &&
			(txn = ReorderBufferLargestStreamableTopTXN(rb)) != NULL)
		{
			/* we know there has to be one, because the size is not zero */
			Assert(txn && rbtxn_is_toptxn(txn));
			Assert(txn->total_size > 0);
			Assert(rb->size >= txn->total_size);

			/* skip the transaction if aborted */
			if (ReorderBufferCheckAndTruncateAbortedTXN(rb, txn))
				continue;

			ReorderBufferStreamTXN(rb, txn);
		}
		else
		{
			/*
			 * Pick the largest transaction (or subtransaction) and evict it
			 * from memory by serializing it to disk.
			 */
			txn = ReorderBufferLargestTXN(rb);

			/* we know there has to be one, because the size is not zero */
			Assert(txn);
			Assert(txn->size > 0);
			Assert(rb->size >= txn->size);

			/* skip the transaction if aborted */
			if (ReorderBufferCheckAndTruncateAbortedTXN(rb, txn))
				continue;

			ReorderBufferSerializeTXN(rb, txn);
		}
```

落盘的实现是 `ReorderBufferSerializeTXN()`（`src/backend/replication/logical/reorderbuffer.c:ReorderBufferSerializeTXN`），把事务的变更序列化到临时文件，之后需要时再反序列化回来。日志级别 `DEBUG2` 能看到 `spill %u changes in XID %u to disk`。

**一个容易忽略的细节**：只有**已解码的变更**会被落盘，事务记录本身不落盘（reorderbuffer.c 顶部的注释写明了这一点，`src/backend/replication/logical/reorderbuffer.c`）。所以一个带大量子事务的事务，事务记录本身仍可能吃掉不少内存。

排查内存问题时，`logical_decoding_work_mem` 调大是最直接的手段；但要注意它和 `wal_keep_size`、复制槽的 `max_slot_wal_keep_size` 是三件不同的事，别混。

## PG 侧：快照与 xmin 冻结

这是逻辑解码里最反直觉的一块：**逻辑解码读的是历史 WAL，但系统表读的是当前状态**，两者对不上就会解码出错。PG 的解法是维护一个「历史快照」（historic snapshot），并用 replication slot 把 `xmin` 冻结住，让系统表的老版本不被 vacuum 回收。

快照状态机画在 snapbuild.c 顶部注释里：`BUILDING_SNAPSHOT` → `FULL_SNAPSHOT` → `CONSISTENT`。`SnapBuildFindSnapshot()`（`src/backend/replication/logical/snapbuild.c:SnapBuildFindSnapshot`）的注释把三条路线讲得很清楚：

```c
// src/backend/replication/logical/snapbuild.c:1278-1303
SnapBuildFindSnapshot(SnapBuild *builder, XLogRecPtr lsn, xl_running_xacts *running)
{
	/* ---
	 * Build catalog decoding snapshot incrementally using information about
	 * the currently running transactions. There are several ways to do that:
	 *
	 * a) There were no running transactions when the xl_running_xacts record
	 *	  was inserted, jump to CONSISTENT immediately. We might find such a
	 *	  state while waiting on c)'s sub-states.
	 *
	 * b) This (in a previous run) or another decoding slot serialized a
	 *	  snapshot to disk that we can use. Can't use this method while finding
	 *	  the start point for decoding changes as the restart LSN would be an
	 *	  arbitrary LSN but we need to find the start point to extract changes
	 *	  where we won't see the data for partial transactions. Also, we cannot
	 *	  use this method when a slot needs a full snapshot for export or direct
	 *	  use, as that snapshot will only contain catalog modifying transactions.
	 *
	 * c) First incrementally build a snapshot for catalog tuples
	 *	  (BUILDING_SNAPSHOT), that requires all, already in-progress,
	 *	  transactions to finish.  Every transaction starting after that
	 *	  (FULL_SNAPSHOT state), has enough information to be decoded.  But
	 *	  for older running transactions no viable snapshot exists yet, so
	 *	  CONSISTENT will only be reached once all of those have finished.
	 * ---
	 */
```

**xmin 冻结的落点**在复制槽。每个逻辑槽维护 `effective_xmin` 和 `effective_catalog_xmin` 两个值，PG 定期扫一遍所有槽，取最老的那个设到 procarray 里，从而阻止 vacuum 回收：

```c
// src/backend/replication/slot.c:1208-1221
		/* check the data xmin */
		if (TransactionIdIsValid(effective_xmin) &&
			(!TransactionIdIsValid(agg_xmin) ||
			 TransactionIdPrecedes(effective_xmin, agg_xmin)))
			agg_xmin = effective_xmin;

		/* check the catalog xmin */
		if (TransactionIdIsValid(effective_catalog_xmin) &&
			(!TransactionIdIsValid(agg_catalog_xmin) ||
			 TransactionIdPrecedes(effective_catalog_xmin, agg_catalog_xmin)))
			agg_catalog_xmin = effective_catalog_xmin;
	}

	ProcArraySetReplicationSlotXmin(agg_xmin, agg_catalog_xmin, already_locked);
```

**实践含义**：一个逻辑槽只要不删，就会一直阻止 vacuum 回收该 xmin 之前的数据。生产环境里槽堆积或建了不用，关注 `pg_replication_slots` 的 `wal_status` 和 `restart_lsn` 离当前 WAL 有多远。

系统表快照变了，缓存也得跟着失效，否则解出来的元数据是旧的。解码器把 catalog invalidation 消息收集起来，在应用事务时统一执行：

```c
// src/backend/replication/logical/reorderbuffer.c:2688-2699
		/* make sure there's no cache pollution */
		if (rbtxn_distr_inval_overflowed(txn))
		{
			Assert(txn->ninvalidations_distributed == 0);
			InvalidateSystemCaches();
		}
		else
		{
			ReorderBufferExecuteInvalidations(txn->ninvalidations, txn->invalidations);
			ReorderBufferExecuteInvalidations(txn->ninvalidations_distributed,
											  txn->invalidations_distributed);
		}
```

## 第三方插件：pglogical、wal2json、decoderbufs

PG 自带的两个插件之外，社区还有一批第三方输出插件：

| 插件 | 输出格式 | 主要用途 |
| --- | --- | --- |
| `pgoutput` | PG 原生二进制协议 | PG 到 PG 的逻辑复制（publication/subscription） |
| `test_decoding` | 纯文本 | 调试、教学，看清楚底层到底出了什么 |
| `wal2json` | JSON | Kafka Connect / Debezium 这类 CDC 管道 |
| `decoderbufs` | Protobuf | 高吞吐场景，比 JSON 省带宽 |
| `pglogical` | 插件自定义 | 多主双向复制 + DDL 同步 |

`test_decoding` 是入门首选，因为它的输出直白——建槽后查询会看到类似 `table public.t1: INSERT: id[integer]:1 s[text]:'hello'` 的文本：

```sql
CREATE LOGICAL REPLICATION SLOT demo FOR LOGICAL test_decoding;
SELECT lsn, xid, data FROM pg_logical_slot_peek_changes('demo', NULL, NULL, NULL);
```

`pgoutput` 的过滤能力最强，它在 `change_cb` 里按 publication 的动作位过滤：

```c
// src/backend/replication/pgoutput/pgoutput.c:1510-1538
	/* First check the table filter */
	switch (action)
	{
		case REORDER_BUFFER_CHANGE_INSERT:
			if (!relentry->pubactions.pubinsert)
				return;
			break;
		case REORDER_BUFFER_CHANGE_UPDATE:
			if (!relentry->pubactions.pubupdate)
				return;
			break;
		case REORDER_BUFFER_CHANGE_DELETE:
			if (!relentry->pubactions.pubdelete)
				return;

			/*
			 * This is only possible if deletes are allowed even when replica
			 * identity is not defined for a table. Since the DELETE action
			 * can't be published, we simply return.
			 */
			if (!change->data.tp.oldtuple)
			{
				elog(DEBUG1, "didn't send DELETE change because of missing oldtuple");
				return;
			}
			break;
		default:
			Assert(false);
	}
```

### 取舍

**选 `pgoutput`**：PG 到 PG 复制、需要 publication 级别的表/列/操作过滤、需要 two-phase commit 和 streaming 大事务支持。它是唯一被 PG 核心团队持续测试的插件。

**选 `test_decoding`**：调试。纯文本、无过滤、生产环境不能用（没有 replica identity 之外的完整语义）。

**选 `wal2json`**：CDC 管道。JSON 通用，但带宽和 CPU 开销大，大表上解码能占到整条链路的七成以上（这和前面 GaussDB 串行解码「解码耗时占 70% 以上」的量级观察是一致的）。Protobuf 路线的 `decoderbufs` 省带宽，代价是消费端要按 Protobuf 解析。

**选 `pglogical`**：需要多主双向、需要 DDL 跟着走、需要序列同步。代价是引入了一个必须和 PG 大版本同步升级的外部依赖。

**一个通用的取舍**：所有插件都跑在**提交时**输出这件事上。延迟要求高（亚秒级）且写入频繁的场景，逻辑解码不是好选择。

**一、先确认前置条件。** `SHOW wal_level;` 确认是 `logical`，再看 `pg_replication_slots` 的 `plugin`、`slot_type`、`active`、`restart_lsn`——`plugin` 为空或槽在别的库里，读取会直接报错。

**二、用 `test_decoding` 验证链路通不通。**

```sql
CREATE LOGICAL REPLICATION SLOT t_demo FOR LOGICAL test_decoding;

-- 在另一个会话里造数据
BEGIN;
INSERT INTO t1 VALUES (1, 'hello');
COMMIT;

-- 回到第一个会话
SELECT lsn, xid, data FROM pg_logical_slot_peek_changes('t_demo', NULL, NULL, NULL);
```

用 `peek_changes` 而不是 `get_changes`。前者不推进槽，可以反复查；后者推一次就少一份数据。

### 输出插件怎么拼出这一行文本

`data` 列里那行文本是 `pg_decode_change()` 拼出来的，流程如下（`contrib/test_decoding/test_decoding.c:pg_decode_change`）：

```mermaid
flowchart LR
  E{"skip_empty_xacts<br/>且还没输出过 BEGIN?"} -->|"是"| OB["pg_output_begin<br/>补一行 BEGIN"]
  E -->|"否"| W["OutputPluginPrepareWrite<br/>开一行输出缓冲"]
  OB --> W
  W --> T["写 table + schema 表名<br/>按 change 类型写动作"]
  T --> TT["tuple_to_stringinfo<br/>逐列拼 列名[类型]:值"]
  TT --> OW["OutputPluginWrite<br/>整行交给 wrapper 落 tuplestore"]
```

实现与图一一对应：`skip_empty_xacts` 打开时空事务连 BEGIN 都不出（`contrib/test_decoding/test_decoding.c:pg_decode_change`）；INSERT 分支里 `change->data.tp.newtuple == NULL` 时输出 `(no-tuple-data)`，否则交给 `tuple_to_stringinfo` 逐列拼。

COMMIT 行的拼法在 `pg_decode_commit_txn()`（`contrib/test_decoding/test_decoding.c:pg_decode_commit_txn`），`include-xids` 打开时输出 `COMMIT <xid>`。

**三、确认过滤生效。** `pgoutput` 下建 publication 时指定列和操作（如 `CREATE PUBLICATION p1 FOR TABLE t1 (id) WITH (publish = 'insert')`），然后看输出里只有指定的列和指定的动作。

**四、确认槽没有阻止 vacuum。** 看槽的 `restart_lsn` 和当前 WAL 位置的差距：

```sql
SELECT slot_name,
       pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)) AS wal_behind
  FROM pg_replication_slots
 WHERE slot_type = 'logical';
```

差距很大说明消费端跟不上，槽在阻止 WAL 回收。

## 坑清单

- **`wal_level` 不是 `logical`。** 最常见的错误，报错信息直白（`src/backend/replication/logical/logical.c:CheckLogicalDecodingRequirements`）。
- **`get_changes` 误用。** 调试阶段推进了 confirmed_flush，数据回不来。
- **复制槽不释放。** 槽在，xmin 就降不下去，vacuum 回收不掉，长表会越涨越大。
- **`options` 数组元素个数必须是偶数。** 奇数个直接报错 `array must have even number of elements`（`src/backend/replication/logical/logicalfuncs.c:pg_logical_slot_get_changes_guts`）。
- **`logical_decoding_work_mem` 太小。** 大事务频繁落盘，吞吐掉得厉害；日志里 `spill` 变多就是信号。
- **以为原生逻辑复制会传 DDL。** `pgoutput` 的协议里没有 DDL。需要 DDL 就得自己写插件，或者用 pglogical 这类带 DDL 旁路的方案。
- **在 standby 上解码。** standby 上要解码，primary 的 `wal_level` 也得是 `logical`。

## 小结

真正需要理解的三个内核机制：**输出插件的回调表**（三个必备回调，wrapper 层管错误上下文与 `accept_writes`）；**快照与 xmin 冻结**（逻辑槽阻止 vacuum 回收，SnapBuild 用历史快照保持系统表一致）；**reorder buffer 的内存管理**（`logical_decoding_work_mem` 触发 stream 或落盘）。

选型收在一句话：PG 到 PG 用 `pgoutput`，调试用 `test_decoding`，CDC 用 `wal2json` 或 `decoderbufs`，需要 DDL 与多主双向用 `pglogical`。取舍不是风格偏好——原生语义、通用格式、DDL 支持三者不可兼得。读完想顺着源码再走一遍，用这张速查表：

| 你想看什么 | 入口函数 |
| --- | --- |
| 上下文建立与槽校验 | `CreateDecodingContext()`（`src/backend/replication/logical/logical.c:CreateDecodingContext`） |
| 启动等待一致点 | `DecodingContextFindStartpoint()`（`src/backend/replication/logical/logical.c:DecodingContextFindStartpoint`） |
| WAL 记录分派 | `LogicalDecodingProcessRecord()`（`src/backend/replication/logical/decode.c:LogicalDecodingProcessRecord`） |
| 回放三连回调 | `ReorderBufferProcessTXN()`（`src/backend/replication/logical/reorderbuffer.c:ReorderBufferProcessTXN`） |
| SQL 读路径 | `pg_logical_slot_get_changes_guts()`（`src/backend/replication/logical/logicalfuncs.c:pg_logical_slot_get_changes_guts`） |
| 流式入口 | `StartLogicalReplication()`（`src/backend/replication/walsender.c:StartLogicalReplication`） |

顺着 L2「逻辑解码与事务重组」往下读，下一篇看[《逻辑解码：LogLogicalMessage 的定位与实现》](../LogLogicalMessage详解.md)：本文回调表里那个可选的 `message_cb`，下一篇专门讲给它送数据的 `LogLogicalMessage` 与 `pg_logical_emit_message`——一条不经过表数据的「通用消息通道」。

# reference

1.https://www.cnblogs.com/huaweiyun/p/18510534
