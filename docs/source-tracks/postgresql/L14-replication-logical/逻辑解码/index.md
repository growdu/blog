---
description: "逻辑解码把 WAL 还原成行级变更事件。本文从 PostgreSQL 18.7 源码讲透其核心机制：输出插件接口、pg_logical_slot_get_changes 的两条读路径、快照与 xmin 冻结、reorder buffer 的内存上限与落盘，以及各插件的取舍。"
---
# 逻辑解码：从 WAL 到行级变更

> 目标：读完这篇，你能说清逻辑解码的每个方块在 PostgreSQL 18.7 源码里对应哪个函数、为什么 `pg_logical_slot_get_changes` 和 `peek_changes` 只能二选一、以及逻辑槽是怎么把 `xmin` 冻住的。

## 逻辑解码是什么

逻辑解码（Logical Decoding）是 PostgreSQL（及其扩展版本）提供的一套机制，用来将 WAL（物理日志）中的数据修改恢复成“逻辑级别”的变更事件：

- INSERT → 行数据

- UPDATE → old/new tuple

- DELETE → old tuple key

- TRUNCATE → 表名

-（扩展）DDL → SQL 语句或结构变化

最终将这些变更输出给消费端：

- 订阅者（logical replication）

- Kafka / Flink / CDC / DataHub

- 自定义插件（wal2json、decoderbufs 等）

逻辑解码的核心原理如下：

```shell
           ┌──────────────┐
WAL 日志 → │ WAL Reader   │
           └───────┬──────┘
                   ↓
           ┌──────────────┐
           │ Decode WAL    │  ← 解码成逻辑记录（LR）
           └───────┬──────┘
                   ↓
           ┌──────────────┐
           │ ReorderBuffer │ ← 重组事务（排序、缓存、合并）
           └───────┬──────┘
                   ↓
           ┌──────────────┐
           │ OutputPlugin  │ ← test_decoding / wal2json 等
           └──────────────┘
```

下面按这个框图的顺序，把每个方块在 PostgreSQL 18.7 里的对应实现讲一遍。

## 边界：版本、前置条件与适用范围

本文源码坐标全部对着 **PostgreSQL 18.7**（`REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）。

前置条件有三条，缺一不可：

- `wal_level >= logical`。这是硬门槛，检查代码在 `CheckLogicalDecodingRequirements()`（`src/backend/replication/logical/logical.c:150`）：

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

- 必须有一个逻辑复制槽（logical slot）。物理槽不行，`CreateDecodingContext()` 里会明确拒绝：`cannot use physical replication slot for logical decoding`（`src/backend/replication/logical/logical.c:616`）。
- 槽和消费端必须在**同一个数据库**里，否则报 `replication slot "%s" was not created in this database`（`src/backend/replication/logical/logical.c:626`）。

适用与不适用：

- 适用：CDC 管道、跨库数据交换、跨版本迁移的 DML 抽取、需要精确控制表级/列级过滤的场景。
- 不适用：需要 DDL 自动同步的场景（原生 `pgoutput` 不传 DDL，见下文），以及要求毫秒级延迟但数据量大的场景——逻辑解码要等事务提交才输出，这是它的本质约束。

## 逻辑解码和物理复制的区别

| 对比点   | 物理复制（Physical Replication） | 逻辑解码（Logical Decoding） |
| ----- | -------------------------- | ---------------------- |
| 实体级别  | WAL block（数据页）             | 行级、表级、DDL              |
| 关注点   | page 物理格式                  | 用户级变更                  |
| 适用    | 流复制、备库                     | CDC、跨版本、跨存储、数据交换       |
| 能否过滤表 | ❌ 不行                       | ✔️ 可以                  |
| 可否跨版本 | ❌                          | ✔️ 一般可以                |

## 异构数据库同步

异构数据库同步，即将不同类型、不同结构的数据库之间的数据进行同步处理，以确保数据在不同数据库之间的一致性。比如，将当前数据库的数据迁移到其他类型的数据库中，或者将当前数据库中的数据实时备份到另一个数据库，从而提升数据的安全性和可靠性。 比如从oracle数据库迁移到postgresql。

以GaussDB作为源数据库的DRS数据同步的原理如下图所示。

![alt text](./image.png)

DRS驱动源端数据库GaussDB实时解析WAL日志，生成逻辑日志，随后DRS服务接收并解析逻辑日志，将其转换为目标数据库的SQL语句，并驱动目标数据库执行SQL语句，该过程被称为逻辑复制。

对于源端数据库来说，核心要解决的问题是如何将WAL日志转换成逻辑日志，该过程叫**逻辑解码**。

## guassdb逻辑解码

WAL日志包含数据库中发生的所有数据变更，包括插入、更新和删除等操作，同时还包含了诸多数据库内部细节和特有实现。

逻辑解码用于将WAL日志解析为易于理解和处理的逻辑日志格式，包括**JSON、二进制或者固定的text格式**。

用户和逻辑复制工具（如DRS）可以根据自身需求来解析和处理这些逻辑日志。

当启用逻辑解码时，GaussDB除了将每个事务的基本操作写入WAL日志，还会将少量的解码辅助信息（例如csn快照，用于解码阶段的可见性判断）记录到WAL日志中，以支持逻辑解码过程。同时还需要创建一个逻辑复制槽。逻辑复制槽的作用是阻止数据库将已落盘的WAL日志删除，并防止解码所需的系统表记录被清理。

![alt text](./image-1.png)

如上图所示，逻辑解码主要包括**数据来源、读取/加载、解码、重排/发送**几个模块。

WAL日志和系统表中存储的表的元数据是逻辑解码的内容来源。

逻辑解码从WAL日志捕获用户表DML的变更记录，依据其中的物理存储标识（block number和offset等）和提交序列号（csn），加载系统表对应时刻的表的元数据，再将物理变更记录中强耦合的内部信息转换为用户可理解的表内容，生成和数据库实现无关的逻辑变更记录，最后重排和发送逻辑变更记录。

GaussDB逻辑解码有两种方式，分别为串行解码和并行解码。

- 串行解码流程分为读取、解码、发送三个步骤，整个串行解码流程均在同一个线程内完成，其中解码的耗时占据全流程的70%以上。串行解码性能约3-5M/s。

- 并行解码是通过多线程并行执行的方式，极大压缩了解码过程耗时。

### 并行解码

并行解码是通过多线程并发执行来提升逻辑解码性能。

![alt text](./image-2.png)

### DDL解码

GaussDB逻辑解码支持DDL解码。如果GaussDB开启了逻辑解码，则会在DDL SQL执行阶段对DDL语句的解析树进行解析，解析的结果组装为Json格式的字符串（示例），并新增一种WAL日志类型，用于将该Json字符串写入WAL日志。

逻辑解码线程解析到该WAL日志类型时，按照原Json格式输出DDL的解码逻辑日志。

DDL语句alter table t1 add column col3 varchar(64)的Json格式解码结果如下图所示：

![alt text](./image-3.png)

## polardb逻辑解码

PolarDB-PG 增强了 ProcessUtility_hook，并在执行 DDL 时：

1.捕获 AST（parse tree）

2.通过 deparse 还原 SQL

3. 使用 logical message WAL record 写入 WAL

4. 所有 subscriber 读到 WAL 后可得到 DDL

核心设计与 enhanced decoding（如 pglogical）类似，但做了更底层的优化。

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

`begin_cb` / `change_cb` / `commit_cb` 三件套是硬性要求。`truncate_cb`、`message_cb`、`filter_by_origin_cb` 是可选的，但缺了会直接影响功能——比如没有 `filter_by_origin_cb` 就做不了复制环路防护。

PG 自带的 `pgoutput` 就是这么实现的：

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

`test_decoding` 是另一个例子（`contrib/test_decoding/test_decoding.c:131`），它多了一个 `filter_by_origin_cb`：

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

**插件能看到的数据**都在 `LogicalDecodingContext` 里（`src/include/replication/logical.h:33`），核心字段是这几个：

| 字段 | 类型 | 作用 |
| --- | --- | --- |
| `context` | `MemoryContext` | 解码上下文的内存上下文，插件该在里面分配 |
| `slot` | `ReplicationSlot *` | 关联的复制槽，`slot->data.plugin` 是插件名 |
| `reader` | `XLogReaderState *` | WAL 读取器 |
| `reorder` | `struct ReorderBuffer *` | 事务重排缓冲区 |
| `snapshot_builder` | `struct SnapBuild *` | 快照构建器 |
| `output_plugin_private` | `void *` | 插件自己的状态，PG 不碰 |
| `accept_writes` | `bool` | PG 告诉插件「现在可以写了」的闸门 |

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

**调试时务必用 `peek_changes`。** `get_changes` 会推进 `confirmed_flush`，一旦调过就回不去了，数据就漏了。

第四个参数是 `options` 数组，格式是**扁平的 name/value 对**，元素个数必须是偶数：

```sql
SELECT * FROM pg_logical_slot_peek_changes(
  'my_slot', NULL, NULL, ARRAY['proto_version', '1']);
```

PG 侧的解析代码对应这段：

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

参数解析在 `parse_output_parameters()`（`src/backend/replication/pgoutput/pgoutput.c:290`）；传错名字会报 `unrecognized parameter` 一类的错。

## PG 侧：reorder buffer 存了什么

Reorder buffer 是框图里那个「重组事务」的方框。它的核心是一个事务表 + 一个变更链表。

变更的类型是一个枚举（`src/include/replication/reorderbuffer.h:50`）：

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

每条变更的实际内容由一个 union 承载（`src/include/replication/reorderbuffer.h:76`）：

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

- `base_snapshot` —— 这个事务用的基快照（`src/include/replication/reorderbuffer.h:374`）
- `changes` —— 变更链表
- `tuplecids` —— `(relation, ctid) => (cmin, cmax)` 映射，用来还原 catalog tuple 的可见性
- `invalidations` —— 缓存失效消息
- `size` / `total_size` —— 内存占用统计

### 内存上限与落盘

内存上限由 GUC `logical_decoding_work_mem` 控制（`src/backend/utils/misc/guc_tables.c:2613`），默认 65536 KB（64 MB），最小 64 KB。

超限了怎么办？`ReorderBufferCheckMemoryLimit()`（`src/backend/replication/logical/reorderbuffer.c:4025`）会**优先把最大的可流式事务直接 stream 出去**，流不了才落盘：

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

落盘的实现是 `ReorderBufferSerializeTXN()`（`src/backend/replication/logical/reorderbuffer.c:4105`），把事务的变更序列化到临时文件，之后需要时再反序列化回来。日志级别 `DEBUG2` 能看到 `spill %u changes in XID %u to disk`。

**一个容易忽略的细节**：只有**已解码的变更**会被落盘，事务记录本身不落盘（reorderbuffer.c 顶部的注释写明了这一点，`src/backend/replication/logical/reorderbuffer.c:58`）。所以一个带大量子事务的事务，事务记录本身仍可能吃掉不少内存。

排查内存问题时，`logical_decoding_work_mem` 调大是最直接的手段；但要注意它和 `wal_keep_size`、复制槽的 `max_slot_wal_keep_size` 是三件不同的事，别混。

## PG 侧：快照与 xmin 冻结

这是逻辑解码里最反直觉的一块：**逻辑解码读的是历史 WAL，但系统表读的是当前状态**，两者对不上就会解码出错。

PG 的解法是维护一个「历史快照」（historic snapshot），并用 replication slot 把 `xmin` 冻结住，让系统表的老版本不被 vacuum 掉。

快照有三种状态（`snapbuild.c` 里的状态机）：`BUILDING_SNAPSHOT` → `FULL_SNAPSHOT` → `CONSISTENT`。

`SnapBuildFindSnapshot()`（`src/backend/replication/logical/snapbuild.c:1278`）里那段注释把策略讲得很清楚：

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

**实践含义**：一个逻辑槽只要不删，它就会一直挡住 vacuum 回收该 xmin 之前的数据。生产环境里如果复制槽堆积或者槽建了不用，`pg_stat_activity` 之外的 `pg_replication_slots` 就能看到 `active` 状态，但更该关注的是 `wal_status` 和 `restart_lsn` 离当前 WAL 有多远。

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

注意「overflowed」那条分支：失效消息太多装不下时，直接整体 `InvalidateSystemCaches()` 清空所有缓存——这是正确性兜底，代价是性能。

## 第三方插件：pglogical、wal2json、decoderbufs

PG 自带的两个插件之外，社区还有一批第三方输出插件：

| 插件 | 输出格式 | 主要用途 |
| --- | --- | --- |
| `pgoutput` | PG 原生二进制协议 | PG 到 PG 的逻辑复制（publication/subscription） |
| `test_decoding` | 纯文本 | 调试、教学，看清楚底层到底出了什么 |
| `wal2json` | JSON | Kafka Connect / Debezium 这类 CDC 管道 |
| `decoderbufs` | Protobuf | 高吞吐场景，比 JSON 省带宽 |
| `pglogical` | 插件自定义 | 多主双向复制 + DDL 同步 |

`test_decoding` 是入门首选，因为它的输出直白：

```sql
CREATE LOGICAL REPLICATION SLOT demo FOR LOGICAL test_decoding;
SELECT lsn, xid, data FROM pg_logical_slot_peek_changes('demo', NULL, NULL, NULL);
```

会看到类似 `table public.t1: INSERT: id[integer]:1 s[text]:'hello'` 的文本。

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

**选 `wal2json`**：CDC 管道。JSON 通用，但带宽和 CPU 开销大，大表上解码能占到整条链路的七成以上（这和前面 GaussDB 串行解码「解码耗时占 70% 以上」的量级观察是一致的）。

**选 `decoderbufs`**：同样是 CDC 管道但对吞吐敏感。Protobuf 编码省带宽，代价是消费端必须用 Protobuf 解析。

**选 `pglogical`**：需要多主双向、需要 DDL 跟着走、需要序列同步。代价是引入了一个必须和 PG 大版本同步升级的外部依赖。

**一个通用的取舍**：所有插件都跑在**提交时**输出这件事上。延迟要求高（亚秒级）且写入频繁的场景，逻辑解码不是好选择——CDC 场景通常接受「延迟等于事务提交频率」的量级。

## 校验：怎么确认逻辑解码真的工作

**一、先确认前置条件。**

```sql
SHOW wal_level;
SELECT slot_name, plugin, slot_type, active, restart_lsn FROM pg_replication_slots;
```

`wal_level` 不是 `logical` 就什么都做不了；`plugin` 列是空或者槽在别的库里，读取会直接报错。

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

**三、确认过滤生效。** `pgoutput` 下建 publication 时指定列和操作：

```sql
CREATE PUBLICATION p1 FOR TABLE t1 (id) WITH (publish = 'insert');
```

然后看输出里只有指定的列和指定的动作。

**四、观察内存和落盘。** 调大 `logical_decoding_work_mem` 前后对比：

```sql
SELECT * FROM pg_stat_replication;
SHOW logical_decoding_work_mem;
```

日志级别 `DEBUG2` 能看到 `spill ... to disk`（`src/backend/replication/logical/reorderbuffer.c:4114`），看到这条就说明内存上限确实被打到了。

**五、确认槽没有拖住 vacuum。** 看槽的 `restart_lsn` 和当前 WAL 位置的差距：

```sql
SELECT slot_name,
       pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)) AS wal_behind
  FROM pg_replication_slots
 WHERE slot_type = 'logical';
```

差距很大说明消费端跟不上，槽在挡着 WAL 回收。

## 坑清单

- **`wal_level` 不是 `logical`。** 最常见的错误，报错信息直白（`src/backend/replication/logical/logical.c:162`）。
- **`get_changes` 误用。** 调试阶段推进了 confirmed_flush，数据回不来。
- **复制槽不释放。** 槽在就挡着 xmin，vacuum 回收不掉，长表会越涨越大。
- **`options` 数组元素个数必须是偶数。** 奇数个直接报错 `array must have even number of elements`（`src/backend/replication/logical/logicalfuncs.c:177`）。
- **`logical_decoding_work_mem` 太小。** 大事务频繁落盘，吞吐掉得厉害；日志里 `spill` 变多就是信号。
- **以为原生逻辑复制会传 DDL。** `pgoutput` 的协议里没有 DDL。需要 DDL 就得自己写插件，或者用 pglogical 这类带 DDL 旁路的方案。
- **在 standby 上解码。** standby 上要解码，primary 的 `wal_level` 也得是 `logical`（`src/backend/replication/logical/logical.c:182`）。

## 小结

逻辑解码在 PostgreSQL 里的实现是一条清晰的流水线：`WAL Reader` 读原始记录 → 解码成 `ReorderBufferChange`（已经拼好的 HeapTuple）→ `ReorderBuffer` 按事务攒起来、按内存上限流式或落盘 → 输出插件的回调把变更吐给消费端。

三个真正需要理解的内核机制是：**输出插件的回调表**（`OutputPluginCallbacks`，三个必备回调）、**快照与 xmin 冻结**（逻辑槽挡住 vacuum，解码器用历史快照 + invalidation 保持系统表一致）、以及 **reorder buffer 的内存管理**（`logical_decoding_work_mem` 触发的 stream 或落盘）。

而选哪个插件，是在「PG 原生语义」与「CDC 管道便利」与「DDL 支持」三者之间取舍：PG 到 PG 用 `pgoutput`，调试用 `test_decoding`，CDC 用 `wal2json` 或 `decoderbufs`，需要 DDL 和多主双向用 `pglogical`。

# reference

1.https://www.cnblogs.com/huaweiyun/p/18510534
