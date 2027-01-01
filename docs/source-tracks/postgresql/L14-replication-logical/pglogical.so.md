---
description: "pglogical 是 PostgreSQL 上常用的第三方逻辑复制扩展。本文从 PostgreSQL 18.7 源码讲清它怎么被加载：dlopen 与 magic block、CREATE EXTENSION 的 SQL 层、输出插件回调表，以及 DDL 走的队列表通道。"
---
# pglogical.so：加载机制拆解

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：pglogical.so 加载机制笔记 | 2026-03-11 |
| growdu | 扩写：结合 PostgreSQL 18.7（`REL_18_7`）源码拆 dlopen、CREATE EXTENSION 与输出插件回调表 | 2026-12-06 |
| growdu | 2026-12-24 复查重写至深稿基准：补 3 张机制图；订正 DDL 通道结论——replicate_ddl_command 走队列表 INSERT→change_cb，不走 message_cb 消息旁路（按 pglogical REL2_0_0 分支核准） | 2026-12-24 |

> 目标：讲清 pglogical 是怎么被装进 PostgreSQL 进程的。三条装载路径各发生在什么时刻、同一份 `.so` 会不会被装三遍、扩展的 SQL 面和 C 面各从哪里来；最后回到 DDL 复制走哪条通道——这一条本文按 pglogical `REL2_0_0` 分支源码订正了一处旧结论。

## 先把问题立起来

装 pglogical，配置与 SQL 只有两步：`shared_preload_libraries` 里加一个名字，会话里敲一个 `CREATE EXTENSION`。但背后至少有三次不同的动态库装载，发生在三个不同时刻、三个不同进程里。

- postmaster 启动：preload 把 pglogical.so 拉进进程，当场跑 `_PG_init`，注册 supervisor 后台 worker；
- 后端会话：`CREATE EXTENSION` 只执行一段 SQL 脚本，C 函数要等第一次被调用才 dlopen；
- walsender：建逻辑复制槽那一刻，去 `$libdir` 找输出插件的 `_PG_output_plugin_init` 符号。

于是有三个问题要答：同一份文件会不会被装三遍？SQL 函数里写的 `'$libdir/pglogical'` 和 preload 装的是不是同一个文件？输出插件为什么和扩展本体共用一条库文件？答案都落在 `dfmgr.c` 的一个已加载文件链表上。

还有一条线收尾要说：上一篇《pglogical：回调接口与 DDL 通道》拆了它的数据面，本篇拆完装载面之后回到那条线上，回答一个旧稿答错了的问题——`replicate_ddl_command` 送出去的 DDL，到底走 `message_cb` 还是 `change_cb`。

## 边界：版本与源码

本文针对 **PostgreSQL 18.7**（源码树 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）。

pglogical 一侧：2ndQuadrant 的第三方扩展，本机没有它的源码树。2026-12-24 复查时把公开仓库的 `REL2_0_0` 分支输出插件源码读了一遍（与上一篇同批核准），下文对 pglogical 侧行为的描述以那棵树为准，只给文件与函数名，不给行号。

- 前置条件：pglogical 已 `make install` 进 `$libdir`，且 `shared_preload_libraries` 带上了它。
- 本文不展开 pglogical 内部的复制集过滤、冲突策略、序列 cache——那些在上一篇已经拆过。

## 三条装载路径一张图

先把全景画出来，后面按图上的编号逐条拆：

```mermaid
flowchart TB
  subgraph BOOT["postmaster 启动（PostmasterMain）"]
    PL["shared_preload_libraries = 'pglogical'<br/>process_shared_preload_libraries<br/>load_libraries 逐个 load_file"]
    SH["process_shmem_requests<br/>跑 shmem_request_hook"]
    PL --> SH
  end
  subgraph SQLF["后端会话：CREATE EXTENSION"]
    EX["CreateExtension → execute_extension_script<br/>执行扩展自带 SQL 脚本"]
    MP["MODULE_PATHNAME 替换成 $libdir/pglogical"]
    EX --> MP
  end
  subgraph SLOT["walsender：建逻辑复制槽"]
    LO["CREATE REPLICATION SLOT ... LOGICAL<br/>LoadOutputPlugin 找 _PG_output_plugin_init"]
  end
  IL[("internal_load_library<br/>file_list 去重后 dlopen")]
  INIT["Pg_magic_func：ABI 校验<br/>→ _PG_init：挂 hook、注册 worker"]
  PL --> IL
  MP -.->|"SQL 函数首次调用时惰性 dlopen"| IL
  LO --> IL
  IL --> INIT
```

三路并到同一个 `internal_load_library`。只有第一路发生在 postmaster 里；后两路发生在后端与 walsender 进程——每个进程都要各自走一遍完整流程，进程之间的 dlopen 结果互不相通。

虚线那一条最容易被误解：`CREATE EXTENSION` 本身**不加载** C 库，它只把 SQL 脚本跑一遍；preload 那一路存在的意义，就是让 supervisor worker 和共享内存在实例起来之前就位。

## 动手装一遍

编译安装后初始化一个 data，改配置，启动，建扩展：

```shell
./initdb -D data -A trust
# postgresql.conf 追加一行
shared_preload_libraries = 'pglogical'
./pg_ctl -D data -l logfile start
```

```sql
postgres=# CREATE EXTENSION pglogical;
CREATE EXTENSION
```

两个观察点，每一个都对应下文的一段机制：

```sql
-- 1. 扩展对象建出来了吗
SELECT extname, extversion, extnamespace::regnamespace
  FROM pg_extension WHERE extname = 'pglogical';

-- 2. supervisor worker 起来了吗（preload 的直接后果）
SELECT pid, backend_type FROM pg_stat_activity
 WHERE backend_type LIKE 'pglogical%';
```

`shared_preload_libraries` 这个参数本身是 `PGC_POSTMASTER` 级别的：

```c
/* src/backend/utils/misc/guc_tables.c:4494-4499（节选） */
	{
		{"shared_preload_libraries", PGC_POSTMASTER, CLIENT_CONN_PRELOAD,
			gettext_noop("Lists shared libraries to preload into server."),
```

`PGC_POSTMASTER` 意味着只能在启动时定值，`pg_ctl reload` 改不动它，改了必须重启。漏了这步，扩展的 worker 与共享内存都不会就位。

## 第一路：postmaster 启动时 dlopen

启动时 postmaster 调 `process_shared_preload_libraries()`，它把配置串切成列表，逐个交给 `load_libraries()`：

```c
/* src/backend/utils/init/miscinit.c:1902-1911 */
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

`load_libraries()` 内部对每个名字调 `load_file()` 并打一条 DEBUG1 日志。`restricted` 传 `false`：`shared_preload_libraries` 不受 `$libdir/plugins/` 目录限制，能改它的人本来就有超级用户权限。

`load_file()` 做路径展开，再交给 `internal_load_library()`：

```c
/* src/backend/utils/fmgr/dfmgr.c:148-164 */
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

路径展开在 `expand_dynamic_library_name()`：先用原名去 `dynamic_library_path` 列出的目录里找，找不到才补上 `DLSUFFIX`（Linux 上是 `.so`）再找一遍。配置串里的 `pglogical` 最终落到 `$libdir/pglogical.so`。

### 关卡一：file_list 去重

`internal_load_library()`（`src/backend/utils/fmgr/dfmgr.c:internal_load_library`）开头先扫已加载文件链表。这就是「同一份 .so 不会被装三遍」的答案：

```c
/* src/backend/utils/fmgr/dfmgr.c:197-215（节选） */
	/*
	 * Scan the list of loaded FILES to see if the file has been loaded.
	 */
	for (file_scanner = file_list;
		 file_scanner != NULL &&
		 strcmp(libname, file_scanner->filename) != 0;
		 file_scanner = file_scanner->next)
		;

	if (file_scanner == NULL)
	{
		/*
		 * Check for same files - different paths (ie, symlink or link)
		 */
		if (stat(libname, &stat_buf) == -1)
			ereport(ERROR,
					(errcode_for_file_access(),
					 errmsg("could not access file \"%s\": %m",
							libname)));
```

节选后面还有一个循环：名字没对上的，再按 device/inode 对一遍——防的是同一个文件经符号链接换了路径名再次入表。

`file_list` 是**进程级**的：postmaster 装过 pglogical.so，不代表后端进程就不用再装，第一次 dlopen 还是会发生。但同一进程内只装一次——后端里首次调用 pglogical 的 SQL 函数时 dlopen，之后 `file_list` 直接命中返回句柄。

### 关卡二：magic block

新文件的 dlopen 成功之后，PG 要求每个扩展库导出 `Pg_magic_func`。找不到就报 `incompatible library "...": missing magic block`：

```c
/* src/backend/utils/fmgr/dfmgr.c:260-281 */
		{
			const Pg_magic_struct *magic_data_ptr = (*magic_func) ();

			/* Check ABI compatibility fields */
			if (magic_data_ptr->len != sizeof(Pg_magic_struct) ||
				memcmp(&magic_data_ptr->abi_fields, &magic_data,
					   sizeof(Pg_abi_values)) != 0)
			{
				/* copy data block before unlinking library */
				Pg_magic_struct module_magic_data = *magic_data_ptr;

				/* try to close library */
				dlclose(file_scanner->handle);
				free(file_scanner);

				/* issue suitable complaint */
				incompatible_module_error(libname, &module_magic_data.abi_fields);
			}

			/* Remember the magic block's location for future use */
			file_scanner->magic = magic_data_ptr;
		}
```

magic block 里带一组 ABI 字段，`memcmp` 不等就走 `incompatible_module_error()` 报差异；连 magic 函数都找不到的，是 `missing magic block` 报错（`src/backend/utils/fmgr/dfmgr.c:internal_load_library`）。

「pglogical 是给 PG 15 编译的，装到 PG 18 上起不来」的根因在这里——不是符号找不到，是 ABI 判定不过。`PG_MODULE_MAGIC` 宏把编译时的版本号写进 magic block，新 PG 一比就拒了。

### 关卡三：_PG_init

magic block 过了，PG 才找 `_PG_init` 符号，找到就调：

```c
/* src/backend/utils/fmgr/dfmgr.c:294-299 */
	/*
	 * If the library has a _PG_init() function, call it.
	 */
	PG_init = (PG_init_t) dlsym(file_scanner->handle, "_PG_init");
	if (PG_init)
		(*PG_init) ();
```

pglogical 的 `_PG_init` 只在库第一次被载入时跑一次，而且对 preload 场景来说是在 postmaster 早期。它做两件事：挂 `shmem_request_hook` 申请共享内存，注册 supervisor background worker。按 `REL2_0_0` 分支整理的骨架：

```c
/* pglogical.c 的 _PG_init（pglogical 侧，不给行号） */
void
_PG_init(void)
{
	prev_shmem_request_hook = shmem_request_hook;
	shmem_request_hook = pglogical_worker_shmem_init;	/* PG 15 起的申请姿势 */
	pglogical_executor_init();	/* 执行器初始化，后文 DDL 通道要用它跑 SQL */
	...	/* 填 bgw：SHMEM_ACCESS | 数据库连接，崩溃 5 秒拉起 */
	RegisterBackgroundWorker(&bgw);
}
```

骨架里多出的 `pglogical_executor_init` 是执行器模块初始化，后文 DDL 通道会用到。两件事都发生在**库载入时刻**，而不是第一次调用 SQL 函数时——这正是「必须 preload」的技术含义：不 preload 的话，第一个普通后端也要等到有人建订阅了才有 supervisor。

### 共享内存请求为什么在库载入之后

共享内存段的大小在 postmaster 早期就要定下来。PG 的安排是：先载入所有 preload 库（让 hook 挂上），再统一处理共享内存请求——两个调用点都在 `PostmasterMain` 里（`PostmasterMain()` 与 `postmaster.c:PostmasterMain`），中间隔着 SSL 初始化与 MaxBackends 计算。请求处理本身很短：

```c
/* src/backend/utils/init/miscinit.c:1930-1937 */
void
process_shmem_requests(void)
{
	process_shmem_requests_in_progress = true;
	if (shmem_request_hook)
		shmem_request_hook();
	process_shmem_requests_in_progress = false;
}
```

顺序不能反：hook 还没挂上就处理请求，pglogical 的 worker 槽位和锁区就没人申请。`RequestAddinShmemSpace()` 本身有护栏（`src/backend/storage/ipc/ipci.c:RequestAddinShmemSpace`）：不在 `shmem_request_hook` 里调它直接 FATAL，正好当核对时机的探针。

## 第二路：CREATE EXTENSION 只装 SQL 层

`CREATE EXTENSION pglogical` 和「把 C 库装进进程」是两码事。`CreateExtension()`（`src/backend/commands/extension.c:CreateExtension`）干两件事：读扩展的 control 文件，执行扩展自带的 SQL 脚本。

两个入口分别是 `read_extension_control_file()`（`src/backend/commands/extension.c:read_extension_control_file`）与 `execute_extension_script()`（`src/backend/commands/extension.c:execute_extension_script`）。

SQL 脚本通过 `MODULE_PATHNAME` 占位符引用共享库，执行前 PG 把它替换成 control 文件里 `module_pathname` 的值：

```c
/* src/backend/commands/extension.c:1535-1546 */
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

替换完的脚本里就是 `CREATE FUNCTION ... AS '$libdir/pglogical', '<C 符号名>'` 这种形式。库名与符号名分别存进 `pg_proc.probin` 与 `pg_proc.prosrc` 两列，下面验证一步会用到。

真正调用某个 SQL 包装函数时，`fmgr.c` 从这两列取值、装库、找符号：

```c
/* src/backend/utils/fmgr/fmgr.c:385-387 */
		/* Look up the function itself */
		user_fn = load_external_function(probinstring, prosrcstring, true,
										 &libraryhandle);
```

`load_external_function()`（`src/backend/utils/fmgr/dfmgr.c:load_external_function`）会把 `$libdir/` 前缀剥掉再展开（只剥简单名字，嵌套路径不剥），dlopen 之后 `dlsym` 找 `prosrc` 指的符号。

所以 `pglogical.create_node`、`pglogical.replicate_ddl_command`、`pglogical.create_subscription` 这类 SQL 函数是**惰性加载**的：实例启动后没人调用它们，pglogical.so 的 C 代码在这个后端进程里就还没进来。

## 第三路：建复制槽那一刻装输出插件

前两路装的是同一个 pglogical.so。第三路装的是**同一个文件里的另一个入口**：输出插件。

walsender 收到 `START_REPLICATION` 后建解码上下文（`src/backend/replication/walsender.c:StartLogicalReplication` 附近），构造过程里按槽指定的插件名装载：

```c
/* src/backend/replication/logical/logical.c:829-842（节选） */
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
```

紧随其后的三行校验（`logical.c:LoadOutputPlugin`）查 begin / change / commit 三个必填项，缺一就 ERROR——排查第三方插件的第一个线索。这一步同样走 `load_external_function`，`pglogical_output` 最终也落到 `$libdir` 下的某条 `.so`。

版本说明：1.x 时代 pglogical 的输出插件是独立仓库 `pglogical_output.so`；2.0 起真正的实现并进了 `pglogical.so`，`pglogical_output.so` 只剩一个向后兼容的壳——它的 `_PG_output_plugin_init` 用 `load_external_function("pglogical", ...)` 转发给扩展本体。

所以两个 `.so` 文件都得在 `$libdir` 里，而真正填回调表的代码在 pglogical.so。

## 输出插件接口：回调表上填了什么

接口的核心是一张回调表（`src/include/replication/output_plugin.h:OutputPluginCallbacks`）：

```c
/* src/include/replication/output_plugin.h:216-230（节选） */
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
```

（表里还有两段流式与两阶段回调，PG 14/15 加入；本文只用到前八个槽位。）

插件库导出一个名为 `_PG_output_plugin_init` 的符号，签名是 `void (*)(struct OutputPluginCallbacks *)`（`src/include/replication/output_plugin.h:LogicalOutputPluginInit`）。

`test_decoding` 的同名函数（`contrib/test_decoding/test_decoding.c:_PG_output_plugin_init`）把 startup 到 message 八个槽位一路填下来，是这张表最直白的用法。`pgoutput` 的注册项更全——`truncate_cb` 与 `message_cb` 都填了：

```c
/* src/backend/replication/pgoutput/pgoutput.c:260-268 */
void
_PG_output_plugin_init(OutputPluginCallbacks *cb)
{
	cb->startup_cb = pgoutput_startup;
	cb->begin_cb = pgoutput_begin_txn;
	cb->change_cb = pgoutput_change;
	cb->truncate_cb = pgoutput_truncate;
	cb->message_cb = pgoutput_message;
	cb->commit_cb = pgoutput_commit_txn;
```

（`pgoutput` 后面还填了两阶段与流式的全部槽位，`src/backend/replication/pgoutput/pgoutput.c:_PG_output_plugin_init`。）

pglogical 2.0 的同名函数只填六个槽位：startup、begin、change、commit、filter_by_origin、shutdown，`truncate_cb` 和 `message_cb` 都缺席。三家放在一起看：

```mermaid
flowchart LR
  F["逻辑解码框架<br/>begin / change / commit 三个必填"]
  subgraph OUT["pgoutput（内置）"]
    O1["truncate_cb 已填"]
    O2["message_cb 已填"]
    O3["流式与两阶段全填"]
  end
  subgraph TD1["test_decoding（contrib）"]
    T1["message_cb 已填<br/>调试用"]
  end
  subgraph PGL["pglogical 2.0"]
    P1["change_cb：唯一的数据出口"]
    P2["message_cb 不填"]
    P3["truncate_cb 不填"]
    P4["队列表 INSERT 特判<br/>做在 change_cb 内"]
  end
  F -->|"校验必填三项"| OUT
  F -->|"校验必填三项"| TD1
  F -->|"校验必填三项"| PGL
  P1 --> P4
```

pglogical 不填 `message_cb`，意味着**逻辑消息通道对它整个是关闭的**：就算有人往 WAL 里写 logical message，框架也没有可以交付的回调。这个缺席不是疏忽，而是下一节 DDL 通道结论的直接证据。

## 插件看到的数据：LogicalDecodingContext

回调的第二个参数是 `LogicalDecodingContext *`。结构比想象中短，插件能拿到的状态都在这（`src/include/replication/logical.h:LogicalDecodingContext`）：

```c
/* src/include/replication/logical.h:33-44（节选） */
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
```

三个字段值得盯。`reorder` 是事务重排缓冲区，`change_cb` 拿到的变更都从它流出；`callbacks`（节选未列）就是上一节那张回调表，装好之后挂在上下文上随槽走；`output_plugin_options` 装的是 `START_REPLICATION` 时客户端传的插件参数，pglogical 用它传 `proto_version` 这类配置。

变更送到插件回调的调用点是这一行：

```c
/* src/backend/replication/logical/logical.c:1211-1215 */
	ctx->write_location = change->lsn;

	ctx->end_xact = false;

	ctx->callbacks.change_cb(ctx, txn, relation, change);
```

框架对回调的调用全是走 wrapper（`change_cb_wrapper`，`src/backend/replication/logical/logical.c:change_cb_wrapper`）：先压错误上下文栈、设置 `accept_writes` 闸门，再调插件。插件抛错的报错里因此带着 `change` 这个回调名，好定位。

## DDL 从执行到回放：队列表通道

这是 pglogical 相对原生逻辑复制最值钱的能力，也是旧稿答错的地方。先把正确的机制立起来，再说订正。

pglogical 的解法绕开了 deparse 问题：不重建 SQL 文本，要求用户自己提供 SQL 文本。对照 `REL2_0_0` 分支，`pglogical_replicate_ddl_command` 做三件事——校验目标复制集存在（默认集合是 `ddl_sql`）；清空 `search_path`，强制对象名完全限定；把这条 SQL 先写进队列表、再在本地执行。

入队用 `queue_message`，本地执行走 `pglogical_execute_sql_command`，两者都在调用者的事务里。

关键在载体：**队列表是一张普通的用户表**。写进它的那条 SQL 文本，就是一行普通的 INSERT——WAL 记录类型是 `XLOG_HEAP_INSERT`，解码走 heap2 分支：

```c
/* src/backend/replication/logical/decode.c:490-494 */
		case XLOG_HEAP_INSERT:
			if (SnapBuildProcessChange(builder, xid, buf->origptr) &&
				!ctx->fast_forward)
				DecodeInsert(ctx, buf);
			break;
```

也就是说，DDL 的复制**不依赖任何新的解码能力**：框架按普通行变更走 `change_cb` 交给插件。pglogical 的输出插件在 `change_cb` 里对队列表的 INSERT 做特判——识别出这是队列消息后，不把它当普通行数据发，而是转成队列消息进复制协议。完整时序：

```mermaid
sequenceDiagram
  participant C as 客户端会话
  participant E as provider 本地事务
  participant Q as queue 表
  participant W as walsender + pglogical 输出插件
  participant A as subscriber apply worker
  C->>E: BEGIN + replicate_ddl_command(SQL)
  E->>E: 校验复制集存在、清空 search_path
  E->>Q: queue_message 写入一条普通 INSERT
  E->>E: pglogical_execute_sql_command 本地执行 SQL
  C->>E: COMMIT（队列行与 DDL 同事务）
  W->>W: heap2_decode 解出 XLOG_HEAP_INSERT
  W->>W: change_cb 特判队列表，转成队列消息
  W->>A: 复制协议发送（含复制集归属）
  A->>A: 按消息类型 SQL 执行文本
```

队列消息有四种类型：`SQL`（执行 SQL 文本）、`TRUNCATE`（按表截断，要求所在复制集开了 `replicate_truncate`）、`TABLE_SYNC`（触发一次表级初始同步）、`SEQUENCE`（同步序列状态）。订阅端 apply worker 是 pglogical 自己写的，分派函数按这四类走不同分支。

这个设计的性质：DDL 的复制延迟、可见性、回滚语义与普通 DML 完全一致——队列表行没复制过去，DDL 就没执行；事务回滚，队列行和本地已执行的 DDL 一起消失（本地 DDL 在 PG 里本身是事务性的）。代价是这条通道只能走 DML，享受不了流式复制。

### 订正：旧稿说它走 message 旁路，错了

本篇 2026-12-06 版（含更早的初稿）在这里写的是：pglogical 借用 `pg_logical_emit_message` 这条 logical message 旁路，把 DDL 文本编码成 transactional message，随事务提交、走 `message_cb` 交付。旧版《pglogical详解》当时也是这个说法，两篇互相印证——**但都错了，而且错得一致**。

2026-12-24 复查时按 pglogical 仓库 `REL2_0_0` 分支核准：输出插件的 `_PG_output_plugin_init` 只填六个槽位，`message_cb` 没有注册。回调表里没有这个槽位，框架就无从把消息递给它——上一节的注册对照图就是证据链。DDL 的真实载体是队列表的普通 INSERT，走 `change_cb`，即上一节拆的那条链。

两个旁路的差别在这里值得说透：logical message 是框架为「任意二进制负载」准备的官方旁路（下节展开）；队列表是 pglogical 自造的通道，用一张表当协议。pglogical 选了后者，因为它要的不只是「把字节送过去」，还有复制集归属、消息类型分派、订阅端按类型处理——这些塞进 prefix 编码会很别扭，落成表字段就自然了。

## message 旁路：PG 提供了，pglogical 没走

为了把这个订正落到实处，把 PG 自己的 logical message 通道拆开看——它是框架提供的通用能力，你自己的插件也能用。写入侧的 C 实现是 `LogLogicalMessage()`，SQL 入口 `pg_logical_emit_message()`（`logicalfuncs.c:pg_logical_emit_message_bytea`）最终调它：

```c
/* src/backend/replication/logical/message.c:42-72（节选） */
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
```

节选略去了收尾的 `XLogFlush`：`transactional = false` 且调用方要求 flush 时，消息落盘才返回。三个细节值得记。

`prefix_size = strlen(prefix) + 1` 的 +1 是关键——prefix 结尾必须带零字节，否则和后面的负载粘在一起分不开，注释原话 `trailing zero is critical`。

`transactional = true` 时强制分配 xid，消息因此属于当前事务，回滚跟着消失。`XLOG_INCLUDE_ORIGIN` 让记录带上 replication origin，环路防护才有依据。

WAL 记录类型是 `RM_LOGICALMSG_ID`（`src/include/access/rmgrlist.h`），info 字节为 `XLOG_LOGICAL_MESSAGE`（`src/include/replication/message.h:XLOG_LOGICAL_MESSAGE`）。解码侧入口：

```c
/* src/backend/replication/logical/decode.c:585-609（节选） */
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
```

`message->dbId != ctx->slot->data.database` 说明消息按数据库隔离：A 库写的 message，不会出现在 B 库复制槽的流里。节选后还有按 `transactional` 区分的检查：事务内消息要确认会被解码，非事务消息要求快照已到 CONSISTENT。通过过滤的消息进 reorder buffer：

```c
/* src/backend/replication/logical/decode.c:647-655 */
	if (!message->transactional)
		snapshot = SnapBuildGetOrBuildSnapshot(builder);

	ReorderBufferQueueMessage(ctx->reorder, xid, snapshot, buf->endptr,
							  message->transactional,
							  message->message, /* first part of message is
												 * prefix */
							  message->message_size,
							  message->message + message->prefix_size);
```

`ReorderBufferQueueMessage` 分两路：transactional 的排进事务、提交时交付；non-transactional 的当场就调 `rb->message`（`reorderbuffer.c:ReorderBufferQueueMessage`）。

交付调的就是 `message_cb`——回调没注册的插件，消息到这里就没有下文了。

`pgoutput` 的 `message_cb`（`src/backend/replication/pgoutput/pgoutput.c:pgoutput_message`）值得看一眼它的过滤条件：

```c
/* src/backend/replication/pgoutput/pgoutput.c:1722-1730（节选） */
pgoutput_message(LogicalDecodingContext *ctx, ReorderBufferTXN *txn,
				 XLogRecPtr message_lsn, bool transactional, const char *prefix, Size sz,
				 const char *message)
{
	PGOutputData *data = (PGOutputData *) ctx->output_plugin_private;
	TransactionId xid = InvalidTransactionId;

	if (!data->messages)
		return;
```

它不看 prefix，只看 `messages` 选项开关：订阅命令传 `messages 'on'` 才转发，prefix 随载荷原样送进协议，由订阅端自己解读——prefix 是各家自留的名牌。

这套机制在 PG 侧是完整的。pglogical 2.0 没用它复制 DDL，不代表通道本身没价值：跨节点自造消息、监控探针、自己写的输出插件都靠它——前提是你的插件注册了 `message_cb`。

## 怎么验证它真的接上了

别只看 `CREATE EXTENSION` 成功就宣布装好了。按这个顺序查。

**一、库文件在 $libdir 里。**

```shell
ls -l "$(pg_config --pkglibdir)"/pglogical.so
```

文件不在，`shared_preload_libraries` 那一行就会让 postmaster 起不来，日志里是 `could not load library "pglogical": ...`——正是 `dfmgr.c` dlopen 失败分支的报错原文。

**二、probin 列非空。** 查 `pg_proc.probin`：应为 `$libdir/pglogical`，说明 `MODULE_PATHNAME` 替换对了（机制见 `extension.c:execute_extension_script`）。这一列全是空，说明 control 文件里 `module_pathname` 没设或设错，SQL 函数全是空壳。

**三、输出插件符号找得到，槽能出数据。**

```sql
CREATE LOGICAL REPLICATION SLOT pglogical_demo LOGICAL test_decoding;

SELECT lsn, xid, data FROM pg_logical_slot_peek_changes(
  'pglogical_demo', NULL, NULL, NULL);
```

先用 `test_decoding` 验证框架侧，因为它必在。换成 pglogical 自己的插件名时，如果报 `output plugins have to declare the _PG_output_plugin_init symbol`（`src/backend/replication/logical/logical.c:LoadOutputPlugin`），说明符号名不对或库没找到。

`peek` 与 `get` 共用一个 guts 函数（`src/backend/replication/logical/logicalfuncs.c:pg_logical_slot_get_changes_guts`），只差 `confirm` 参数：

```c
/* src/backend/replication/logical/logicalfuncs.c:339-343 */
Datum
pg_logical_slot_peek_changes(PG_FUNCTION_ARGS)
{
	return pg_logical_slot_get_changes_guts(fcinfo, false, false);
}
```

`get_changes`（`src/backend/replication/logical/logicalfuncs.c:pg_logical_slot_get_changes`）传的 `confirm = true`，会推进槽的 confirmed_flush。调试期间一律用 `peek_changes`，不小心确认了没消费的 LSN 就是漏数据。

**四、看日志里的加载错误。** 启动期报 `incompatible library` 或 `missing magic block`，是 ABI 不匹配，重新用当前 PG 版本编译 pglogical 即可。

## 取舍：pglogical 换来了什么，代价是什么

| 对比点 | 原生逻辑复制（pgoutput） | pglogical |
| --- | --- | --- |
| DML 复制 | 支持 | 支持 |
| DDL 复制 | 不支持（至今没有 DDL 通道） | 支持（队列表 INSERT 走 DML 通道） |
| TRUNCATE 复制 | PG 11 起有（truncate_cb） | 队列消息，9.4 即可用 |
| logical message | 内置 message_cb，`messages` 选项开关 | 2.0 未注册 message_cb，通道关闭 |
| 序列值同步 | 无 | 队列消息 `SEQUENCE`，cache 预支机制 |
| 复制拓扑 | publication/subscription，内建 | provider/subscriber/node，自管元数据 |
| 部署复杂度 | 低 | 高：多一个 preload 库、一套元数据表、一组 worker |
| 依赖外部代码 | 无 | 每换 PG 大版本要等适配版重新编译 |

**选 pglogical 的场景**：需要 DDL 跟着走，或需要序列同步，或要做多主双向。原生复制做不到前两项。

**不选的场景**：只要单向 DML。原生复制不需要 preload、不需要额外的库，升级时跟着 PG 走。

**一个隐性代价**：pglogical 的 apply worker 逐个 provider 消费，不同 provider 之间没有全局事务顺序。下游若依赖「跨 provider 的变更按同一时间线排列」，得自己解决。

## 坑清单

- **`shared_preload_libraries` 改完要重启。** `PGC_POSTMASTER` 参数，`pg_ctl reload` 不生效。
- **`CREATE EXTENSION` 不等于加载了 C 库。** 前者只装 SQL 定义；C 库要么被 preload，要么首次调用 SQL 函数时惰性 dlopen。
- **`probin` 为空 = 扩展没接上。** 查 `pg_proc.probin`，别只看 `CREATE EXTENSION` 有没有报错。
- **自己写插件用 `pg_logical_emit_message` 时，prefix 必须带结尾零字节。** `LogLogicalMessage` 里的 +1 不是随手的防御式编程，是解码的依赖。
- **logical message 按数据库隔离。** 在别的库里 `peek_changes` 看不到。
- **调试用 `peek_changes` 不用 `get_changes`。** 后者推进 confirmed_flush。
- **`replicate_ddl_command` 走的是 DML 通道，不是消息旁路。**（旧稿写反了，2026-12-24 按 `REL2_0_0` 订正。）DDL 的载体是队列表一条普通 INSERT，走 `change_cb`；输出插件 2.0 没注册 `message_cb`。它的可见性因此与普通 DML 完全一致——同事务、同回滚、同复制集过滤。

## 速查表

| 要确认的事 | 去哪看 |
| --- | --- |
| preload 库装没装上 | postmaster 启动日志 `loaded library "pglogical"`；或 `pg_config --pkglibdir` 下有没有 `.so` |
| ABI 兼不兼容 | 启动日志 `incompatible library` / `missing magic block` |
| SQL 面装没装上 | `pg_extension` 里有没有 pglogical；`pg_proc.probin` 是不是 `$libdir/pglogical` |
| C 函数惰性加载在哪个时刻 | 首次调用该 SQL 函数；此前 `pg_stat_activity` 里看不到 |
| 输出插件装没装上 | 建槽命令是否通过三必填校验；`pg_replication_slots` 的 `plugin` 列 |
| supervisor 在不在 | `pg_stat_activity` 的 `backend_type`；进程列表 `pglogical supervisor` |
| DDL 有没有过去 | provider 端查队列表有没有新行；subscriber 端 `\d` 看结构 |
| 消息通道通不通 | `pg_logical_emit_message(...)` 后用 `test_decoding` 的槽 `peek_changes` |

## 小结

pglogical 之于 PostgreSQL，装载面上其实就三处：`shared_preload_libraries` 的 dlopen（含 magic block 校验与 `_PG_init`）、`CREATE EXTENSION` 的 `MODULE_PATHNAME` 替换（装 SQL 面）、复制槽建立时的 `_PG_output_plugin_init` 回调表。

三条路在 `dfmgr.c` 的 `file_list` 汇合并去重，同一条库文件进程内只 dlopen 一次。

DDL 复制的通道结论订正为：队列表普通 INSERT，走 `change_cb`，与 DML 同一条链路、同一套事务语义。PG 提供的 logical message 旁路是另一条官方通道，pglogical 2.0 的输出插件没注册 `message_cb`，因此用不上它——旧稿把这两条通道混为一谈，这次按 `REL2_0_0` 分支源码改齐。

读到这里的下一步，本系列这一组的第三篇是 [PolarDB：逻辑解码怎么接 DDL](./polardb逻辑解码源码解读/index.md)。它走的是另一条路——共享存储架构下 DDL 靠 WAL 里的锁记录做集群级同步，与本篇的「表当协议」形成对照；它的内核树不在本地，读的时候以文中给到的仓库为准。

动手顺序照旧：先 `test_decoding` 通框架，再 pglogical 验 DML，最后试 DDL——坑清单第七条先看一遍。

# reference

1. PostgreSQL 18.7 源码树 `REL_18_7`
2. pglogical 源码树：https://github.com/2ndQuadrant/pglogical （按 `REL2_0_0` 分支核准）
3. 上一篇：[pglogical：回调接口与 DDL 通道](./pglogical详解/index.md)
