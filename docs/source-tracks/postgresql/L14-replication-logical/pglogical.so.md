---
description: "pglogical 是 PostgreSQL 上常用的第三方逻辑复制扩展。本文从 PostgreSQL 18.7 源码讲清它怎么被加载：dlopen 与 magic block、CREATE EXTENSION 的 SQL 层、输出插件接口，以及 DDL 的 logical message 通道。"
---
# pglogical.so：加载机制拆解

pglogical.so 是 pglogical 扩展编译出来的共享库。扩展装好之后，PostgreSQL 侧的可见面有三块：一组 `pglogical.*` 模式的 SQL 函数、一条由扩展自己管理的控制面（元数据表 + provider/apply worker），以及一个实现逻辑解码输出插件接口的 C 库。

（原文写的是「pglogical.so 是 pglogical 中的数据库扩展（extension）」，其实 `.so` 是共享库本身，扩展是 `CREATE EXTENSION` 装出来的那组 SQL 对象；两者靠 `MODULE_PATHNAME` 关联，下面会讲。）

本文只讲 PostgreSQL 侧。**pglogical 是外部扩展，它的内部实现不在 PostgreSQL 源码树内**（本机 `~/cwork/` 下没有 pglogical 源码），所以下面所有 `path:line` 锚点都落在 PostgreSQL 自己的代码上——那些才是 pglogical 与 PostgreSQL 之间的接缝。

## 边界：版本与适用范围

本文针对 **PostgreSQL 18.7**（源码 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）。几个前提先说清楚：

- 前置条件是 `pglogical` 扩展已通过 `make install` 装进 `$libdir`，且 `shared_preload_libraries` 里带上了它。
- 适用场景是「PG 到 PG 的多主双向复制，且需要 DML 之外的 DDL 同步」或「需要在两个 PG 之间同步序列值」。纯单向 DML 复制用原生逻辑复制更省事。
- 不适用：跨大版本且不做兼容改造的异构场景、要求事务级全局顺序的场景。

## 加载插件

编译安装后初始化一个 data。

```shell
./initdb -D data -A trust
```

修改 postgres.conf，添加如下内容：

```shell
shared_preload_libraries = 'pglogical'
```

修改完配置后启动：

```shell
./pg_ctl -D data -l logfile start
```

启动后连接数据库加载插件：

```sql
./psql -d postgres
psql (15.12)
Type "help" for help.

postgres=# create extension pglogical;
CREATE EXTENSION
postgres=# \q
```

注意 `shared_preload_libraries` 是 `PGC_POSTMASTER` 级别的参数（`src/backend/utils/misc/guc_tables.c:4495`），只能在启动时定，改了必须重启，`pg_ctl reload` 不生效。

## 源码分析

核心代码如下：

```c
void
_PG_init(void)
{
    #if PG_VERSION_NUM >= 150000
	prev_shmem_request_hook = shmem_request_hook;
	shmem_request_hook = pglogical_worker_shmem_init;
#else
	pglogical_worker_shmem_init();
#endif

	/* Init executor module */
	pglogical_executor_init();

	/* Run the supervisor. */
	memset(&bgw, 0, sizeof(bgw));
	bgw.bgw_flags =	BGWORKER_SHMEM_ACCESS |
		BGWORKER_BACKEND_DATABASE_CONNECTION;
	bgw.bgw_start_time = BgWorkerStart_RecoveryFinished;
	snprintf(bgw.bgw_library_name, BGW_MAXLEN,
			 EXTENSION_NAME);
	snprintf(bgw.bgw_function_name, BGW_MAXLEN,
			 "pglogical_supervisor_main");
	snprintf(bgw.bgw_name, BGW_MAXLEN,
			 "pglogical supervisor");
	bgw.bgw_restart_time = 5;

	RegisterBackgroundWorker(&bgw);
}
```

主要作用：

1. 申请共享内存
2. 注册BackgroundWorker

这两件事都发生在**库的载入时刻**，而不是第一次调用 SQL 函数时。下面把这条链路拆开。

## dlopen 之后的三道关卡

启动时 postmaster 调 `process_shared_preload_libraries()`，它把配置串切成一个列表，逐个交给 `load_libraries()`：

```c
// src/backend/utils/init/miscinit.c:1902-1911
void
process_shared_preload_libraries(void)
{
	process_shared_preload_libraries_in_progress = true;
	load_libraries(shared_preload_libraries_string,
				   "shared_preload_libraries",
				   false);
	process_shared_preload_libraries_in_progress = false;
	process_shared_preload_libraries_done = true;
}
```

`load_libraries()` 内部对每个名字调 `load_file()`（`src/backend/utils/init/miscinit.c:1851`）。注意 `restricted` 参数传的是 `false`——`shared_preload_libraries` 不受 `$libdir/plugins/` 目录限制，因为能改它的人本来就有超级用户权限。

`load_file()` 做的是路径展开 + 交给 `internal_load_library()`：

```c
// src/backend/utils/fmgr/dfmgr.c:148-164
void
load_file(const char *filename, bool restricted)
{
	char	   *fullname;

	/* Apply security restriction if requested */
	if (restricted)
		check_restricted_library_name(filename);

	/* Expand the possibly-abbreviated filename to an exact path name */
	fullname = expand_dynamic_library_name(filename);

	/* Load the shared library, unless we already did */
	(void) internal_load_library(fullname);

	pfree(fullname);
}
```

路径展开在 `expand_dynamic_library_name()`（`src/backend/utils/fmgr/dfmgr.c:466`）。它先用原名去 `dynamic_library_path` / `$libdir` / `pkglib_path` 里找，找不到才补上 `DLSUFFIX`（Linux 上是 `.so`）再找一遍。

所以 `shared_preload_libraries = 'pglogical'` 最终落到的是 `$libdir/pglogical.so`。

`internal_load_library()`（`src/backend/utils/fmgr/dfmgr.c:189`）里藏着三道检查，pglogical 装不上或者启动崩掉，八成是其中一道没过。

**第一道：magic block。** PG 要求每个扩展库导出 `Pg_magic_func`。`dlsym` 找不到 magic block 就直接报错 `incompatible library "...": missing magic block`（`src/backend/utils/fmgr/dfmgr.c:289`）。

magic block 里带 ABI 字段，`memcmp` 不等就报 `incompatible library`（`src/backend/utils/fmgr/dfmgr.c:265`）。这就是「pglogical 是给 PG 15 编译的，装到 PG 18 上起不来」的根因——不是符号找不到，是 ABI 判定不通过。

**第二道：`_PG_init`。** 找到 magic block 后，PG 会去找 `_PG_init` 符号，找到就调：

```c
// src/backend/utils/fmgr/dfmgr.c:294-299
		/*
		 * If the library has a _PG_init() function, call it.
		 */
		PG_init = (PG_init_t) dlsym(file_scanner->handle, "_PG_init");
		if (PG_init)
			(*PG_init) ();
```

这一步是 preload 场景和普通 `LOAD` 场景的关键差别：`_PG_init` 只在库**第一次**被载入时跑一次，而且是在 postmaster 早期。上面那段 pglogical 的 `_PG_init` 就是在这一刻注册它的 supervisor background worker，同时挂上 `shmem_request_hook` 去申请共享内存。

**第三道：共享内存请求。** PG 在所有 preload 库都载入完之后，才统一处理共享内存请求：

```c
// src/backend/utils/init/miscinit.c:1930-1937
void
process_shmem_requests(void)
{
	process_shmem_requests_in_progress = true;
	if (shmem_request_hook)
		shmem_request_hook();
	process_shmem_requests_in_progress = false;
}
```

顺序不能反：共享内存段的大小在 postmaster 早期就要定下来，所以 hook 必须在库载入后、共享内存创建前挂好。这就是为什么 pglogical 的 `_PG_init` 里 `shmem_request_hook` 的赋值不能放到别的时机。

## CREATE EXTENSION 只装 SQL 层

`CREATE EXTENSION pglogical` 做的事和「把 C 库加载进进程」完全是两码事。

`CreateExtension()`（`src/backend/commands/extension.c:2224`）干两件事：

- 读扩展的 control 文件（`read_extension_control_file()`，`src/backend/commands/extension.c:831`）
- 执行扩展自带的 SQL 脚本（`execute_extension_script()`，`src/backend/commands/extension.c:1297`）

SQL 脚本里通过 `MODULE_PATHNAME` 占位符引用共享库，PG 在执行前把它替换成 control 文件里 `module_pathname` 的值：

```c
// src/backend/commands/extension.c:1535-1546
		/*
		 * If module_pathname was set in the control file, substitute its
		 * value for occurrences of MODULE_PATHNAME.
		 */
		if (control->module_pathname)
		{
			t_sql = DirectFunctionCall3Coll(replace_text,
											C_COLLATION_OID,
											t_sql,
											CStringGetTextDatum("MODULE_PATHNAME"),
											CStringGetTextDatum(control->module_pathname));
		}
```

替换完的 SQL 里就是 `AS '$libdir/pglogical', 'pglogical_create_replication_slot'` 这种形式。真正调用时，PG 从 `pg_proc.probin` 拿到库名、从 `pg_proc.prosrc` 拿到符号名，然后走 `load_external_function()`：

```c
// src/backend/utils/fmgr/fmgr.c:385-387
		/* Look up the function itself */
		user_fn = load_external_function(probinstring, prosrcstring, true,
										 &libraryhandle);
```

`load_external_function()`（`src/backend/utils/fmgr/dfmgr.c:95`）会剥掉 `$libdir/` 前缀（简单名字才剥，嵌套路径不剥），展开成绝对路径，`dlopen` 后 `dlsym` 找符号。

所以 `pglogical.create_replication_slot`、`pglogical.replicate_ddl_command`、`pglogical.synchronize_sequence`、`pglogical.add_message` 这类 SQL 函数是**惰性加载**的：调用时才第一次 dlopen 这条路径。

如果之前 `shared_preload_libraries` 已经载入过同一个文件，`internal_load_library` 的 `file_list` 链表会直接命中，不重复 dlopen。

## 输出插件接口：pglogical 是怎么接进来的

如果 pglogical 想复用 PostgreSQL 原生的复制通道（而不是自己从头实现一套 WAL 读取 + 事务重排），它就得实现逻辑解码的输出插件接口。

接口的核心是一张回调表：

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

插件库要导出一个名为 `_PG_output_plugin_init` 的符号，签名是 `void (*)(struct OutputPluginCallbacks *)`（`src/include/replication/output_plugin.h:36`）。PG 加载它时会检查三个回调**必须**存在：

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

`begin_cb` / `change_cb` / `commit_cb` 三缺一就报 `output plugins have to register a ... callback`。这条错误信息是排查第三方插件不工作时的第一条线索。

对照内置插件看接口长什么样。`pgoutput` 的 `_PG_output_plugin_init`（`src/backend/replication/pgoutput/pgoutput.c:261`）把回调一张张填进表里，`test_decoding` 的同名函数（`contrib/test_decoding/test_decoding.c:131`）也是。

第三方插件要做的事完全一样，只是把 `pgoutput_change` 换成自己的函数。

## 插件看到的数据：LogicalDecodingContext

回调的第二个参数是 `LogicalDecodingContext *`，插件能拿到的状态都在这结构里（`src/include/replication/logical.h:33`）：

```c
// src/include/replication/logical.h:33-115
typedef struct LogicalDecodingContext
{
	/* memory context this is all allocated in */
	MemoryContext context;

	/* The associated replication slot */
	ReplicationSlot *slot;

	/* infrastructure pieces for decoding */
	XLogReaderState *reader;
	struct ReorderBuffer *reorder;
	struct SnapBuild *snapshot_builder;

	/*
	 * Marks the logical decoding context as fast forward decoding one. Such a
	 * context does not have plugin loaded so most of the following properties
	 * are unused.
	 */
	bool		fast_forward;

	OutputPluginCallbacks callbacks;
	OutputPluginOptions options;

	/*
	 * User specified options
	 */
	List	   *output_plugin_options;

	/*
	 * User-Provided callback for writing/streaming out data.
	 */
	LogicalOutputPluginWriterPrepareWrite prepare_write;
	LogicalOutputPluginWriterWrite write;
	LogicalOutputPluginWriterUpdateProgress update_progress;

	/*
	 * Output buffer.
	 */
	StringInfo	out;

	/*
	 * Private data pointer of the output plugin.
	 */
	void	   *output_plugin_private;

	/*
	 * Private data pointer for the data writer.
	 */
	void	   *output_writer_private;

	/*
	 * Does the output plugin support streaming, and is it enabled?
	 */
	bool		streaming;

	/*
	 * Does the output plugin support two-phase decoding, and is it enabled?
	 */
	bool		twophase;

	/*
	 * Is two-phase option given by output plugin?
	 *
	 * This flag indicates that the plugin passed in the two-phase option as
	 * part of the START_STREAMING command. We can't rely solely on the
	 * twophase flag which only tells whether the plugin provided all the
	 * necessary two-phase callbacks.
	 */
	bool		twophase_opt_given;

	/*
	 * State for writing output.
	 */
	bool		accept_writes;
	bool		prepared_write;
	XLogRecPtr	write_location;
	TransactionId write_xid;
	/* Are we processing the end LSN of a transaction? */
	bool		end_xact;

	/* Do we need to process any change in fast_forward mode? */
	bool		processing_required;
} LogicalDecodingContext;
```

三个字段值得盯：`reorder` 是事务重排缓冲区，插件的 `change_cb` 拿到的变更就是从它流出来的；`output_plugin_private` 是插件自己的状态，PG 不碰；`accept_writes` 是 PG 用来告诉插件「现在可以写了」的闸门。

变更真正送到插件回调的点是这一行：

```c
// src/backend/replication/logical/logical.c:1211-1215
	ctx->write_location = change->lsn;

	ctx->end_xact = false;

	ctx->callbacks.change_cb(ctx, txn, relation, change);
```

## DDL 是怎么穿过去的：logical message 通道

这是 pglogical 相对原生逻辑复制最值钱的地方，也是最容易被误解的地方。

原生逻辑复制（`pgoutput`）只复制 DML——INSERT/UPDATE/DELETE/TRUNCATE，DDL 不在协议里。要把 DDL 也送过去，办法不是改 `pgoutput` 的协议，而是**借用一条通用的旁路：logical message**。

PG 提供 `pg_logical_emit_message()` 这个 SQL 函数往 WAL 里写一条「任意二进制负载」，带一个 prefix。pglogical 的 `pglogical.replicate_ddl_command` 走的是这条路——在事务里把 DDL 文本编码成一条 transactional logical message，随事务一起提交、一起回滚、一起被复制槽保留。

写入侧的 C 实现是 `LogLogicalMessage()`：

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

几个细节：

- `prefix_size = strlen(prefix) + 1`——**那个 +1 是关键**，prefix 结尾必须带一个零字节，否则和后面的 message 负载粘在一起分不开。注释直接写了 `trailing zero is critical`。
- `transactional = true` 时会强制分配 xid（`GetCurrentTransactionId()`）。这条 message 因此属于当前事务，事务回滚它也跟着没了。
- `XLogSetRecordFlags(XLOG_INCLUDE_ORIGIN)` 让这条记录带上 replication origin，环路防护才有依据。

对应的 WAL 记录类型是 `RM_LOGICALMSG_ID`（`src/include/access/rmgrlist.h:49`），info 字节为 `XLOG_LOGICAL_MESSAGE`（`src/include/replication/message.h:37`）。

解码侧收到它时走 `logicalmsg_decode()`（`src/backend/replication/logical/decode.c:585`），它做三件事：确认 info 对得上、确认数据库和 origin 过滤通过、然后把消息塞进 reorder buffer：

```c
// src/backend/replication/logical/decode.c:585-617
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

	message = (xl_logical_message *) XLogRecGetData(r);

	if (message->dbId != ctx->slot->data.database ||
		FilterByOrigin(ctx, origin_id))
		return;

	if (message->transactional &&
		!SnapBuildProcessChange(builder, xid, buf->origptr))
		return;
	else if (!message->transactional &&
			 (SnapBuildCurrentState(builder) != SNAPBUILD_CONSISTENT ||
			  SnapBuildXactNeedsSkip(builder, buf->origptr)))
		return;
```

注意 `message->dbId != ctx->slot->data.database` 这个判断——**logical message 是按数据库隔离的**。在 A 库写的 message，不会出现在 B 库的复制槽流里。

消息进 reorder buffer 后，最终由插件的 `message_cb` 拿到。插件通过 prefix 把自己的消息和别的插件的隔开。

message.c 顶部的注释说得很清楚：「Every message carries prefix to avoid conflicts between different decoding plugins. The plugin authors must take extra care to use unique prefix」。

对比一下：`pgoutput` 也有 `message_cb`（`src/backend/replication/pgoutput/pgoutput.c:1722`），它按 prefix 过滤，只认 `pgoutput` 前缀的。pglogical 认自己的前缀。这就是同一套通道上跑多个插件的办法。

## 怎么验证它真的接上了

别只看 `CREATE EXTENSION` 成功就宣布装好了。按这个顺序查。

**一、确认库文件在 $libdir 里。**

```shell
ls -l "$(pg_config --pkglibdir)"/pglogical.so
```

文件不在，`shared_preload_libraries` 那一行就会让 postmaster 起不来，日志里是 `could not load library "pglogical": ...`。

**二、确认 extension 建起来了、且模块路径对。**

```sql
SELECT extname, extversion, extnamespace::regnamespace
  FROM pg_extension WHERE extname = 'pglogical';

SELECT p.proname, p.probin, p.prosrc
  FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
 WHERE n.nspname = 'pglogical'
 ORDER BY p.proname;
```

`probin` 那一列要是 `$libdir/pglogical`，说明 `MODULE_PATHNAME` 替换对了（机制见 `src/backend/commands/extension.c:1539`）。这一列全是空的，说明 control 文件里 `module_pathname` 没设或设错了，SQL 函数全是空壳。

**三、确认输出插件的符号能被找到。**

```sql
CREATE LOGICAL REPLICATION SLOT pglogical_demo FOR LOGICAL pgoutput;
```

这里用 `pgoutput` 是因为它是 PG 自带的、肯定能加载。换成 pglogical 自己的插件名时，如果报 `output plugins have to declare the _PG_output_plugin_init symbol`（`src/backend/replication/logical/logical.c:838`），说明符号名不对或者库没被找到。

**四、确认复制槽真的能出数据。**

```sql
SELECT lsn, xid, data FROM pg_logical_slot_peek_changes(
  'pglogical_demo', NULL, NULL, NULL);
```

`peek_changes` 是「看一眼不消费」，底层和 `get_changes` 共用一个 guts 函数，只有 `confirm` 参数不同（`src/backend/replication/logical/logicalfuncs.c:99`）：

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

调试期间一律用 `peek_changes`，`get_changes` 会推进槽的 confirmed_flush，一不小心就漏数据了。

**五、看服务端日志里的加载错误。** 启动期报 `incompatible library` 或 `missing magic block`，就是上面说的 ABI 不匹配——重新用当前 PG 版本编译 pglogical。

## 取舍：pglogical 换来了什么，代价是什么

| 对比点 | 原生逻辑复制（pgoutput） | pglogical |
| --- | --- | --- |
| DML 复制 | 支持 | 支持 |
| DDL 复制 | 不支持（PG 18 前） | 支持（借 logical message 旁路） |
| 序列值同步 | 需手动干预 | 内置 `pglogical.synchronize_sequence` |
| 复制拓扑 | publication/subscription，PG 内建 | provider/subscriber/node，pglogical 自管元数据 |
| 冲突处理 | 靠 apply worker 的冲突解决 | 同样有，但语义不同 |
| 部署复杂度 | 低 | 高：多一个 preload 库、多一套元数据表、多一组 worker |
| 依赖外部代码 | 无 | 依赖 pglogical 插件与 PG 大版本兼容 |

**选 pglogical 的场景**：需要 DDL 跟着走，或者需要序列同步，或者要做多主双向。原生复制做不到前两项。

**不选的场景**：只要单向 DML。原生复制不需要 preload、不需要额外的库、升级时跟着 PG 走就行；pglogical 每换一个 PG 大版本都要等它出适配版本。

**一个隐性代价**：pglogical 的 apply worker 是逐个 provider 消费的，不同 provider 之间**没有全局事务顺序**。下游如果依赖「跨 provider 的变更按同一时间线排列」，这一点得自己解决。

## 坑清单

- **`shared_preload_libraries` 改完要重启。** 它是 `PGC_POSTMASTER` 参数，`pg_ctl reload` 不生效。
- **`CREATE EXTENSION` 不等于加载了 C 库。** 前者只装 SQL 定义；C 库要么被 preload，要么在首次调用 SQL 函数时惰性 dlopen。
- **`probin` 为空 = 扩展没接上。** 查 `pg_proc.probin`，别只看 `CREATE EXTENSION` 有没有报错。
- **prefix 必须带结尾零字节。** 自己写插件用 `pg_logical_emit_message` 时别手写 prefix。
- **logical message 按数据库隔离。** 在别的库里 `peek_changes` 看不到。
- **调试用 `peek_changes` 不用 `get_changes`。** 后者会推进 confirmed_flush。
- **`replicate_ddl_command` 走的是消息旁路，不是 DML 通道。** 所以 DDL 的可见性和 DML 不完全一致——它在事务内，但走的是 `message_cb` 而不是 `change_cb`。下游如果只实现了 `change_cb`，DDL 就丢了。

## 小结

pglogical 之于 PostgreSQL，接缝其实很窄，也就三处：`shared_preload_libraries` 里的 dlopen（含 magic block 与 `_PG_init`）、`CREATE EXTENSION` 里的 `MODULE_PATHNAME` 替换（装 SQL 函数）、以及输出插件的 `_PG_output_plugin_init` 回调表（接逻辑解码）。

DDL 复制不靠改协议，而是复用 `pg_logical_emit_message` 这条 logical message 旁路——这也是为什么它的 DDL 能随事务回滚，且能穿过复制槽的过滤。

要读 pglogical 自己的实现，得去它的独立仓库；本文给的是它与 PostgreSQL 之间的接口面，以及从 PG 侧观察它是否工作正常的方法。
