---
description: "PolarDB 共享存储下 DDL 靠 WAL 里的 DDL 锁做集群级同步，而原生逻辑解码不产出可解析的 DDL 记录。本文从 PostgreSQL 18.7 的输出插件接口面讲清这条链路该怎么接、怎么验证。"
---
# PolarDB：逻辑解码怎么接 DDL

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 扩写：结合 PostgreSQL 18（`REL_18_7`）源码，讲清 PolarDB 的 DDL 同步走的是物理复制而非逻辑复制，以及异构场景下怎么自己造 DDL 通道 | 2026-12-06 |

> 目标：讲清 PolarDB 的 DDL 同步到底走的是哪条路、它和 PostgreSQL 原生逻辑解码的边界在哪儿，以及异构复制时该怎么自己造一条 DDL 通道。

## 结论

1. 对于同构数据库，由于polardb采用共享存储实现，其会把DDL写入wal，因为只有一份物理数据，采用DDL锁同步DDL；
2. 对于异构数据库，polardb没有提供现成方案，仍需要借助事件触发器、自定义逻辑解码插件来实现，比如pglogical；

## 逻辑解码

在原生的pg中，逻辑复制只会解析wal日志，而DDL语句是不会生成可解析的逻辑WAL。

这就导致在使用逻辑复制时，用户需要手动同步DDL。

而在polardb中，DDL虽然会写入WAL，但主要用于共享存储架构下的节点同步（所有数据库节点仅有一份物理数据）。
且写入到WAL中的数据是DDL锁信息。

因而polardb逻辑复制支持DDL根据同构还是异构数据库同步有所区别。

## 先把边界说清楚：本文核到什么、没核到什么

本文针对 PostgreSQL 18.7（源码 `REL_18_7`，commit `f5c41f6`）的**逻辑解码接口面**来谈。PolarDB 是闭源分支，它的解码插件源码树不在手边，所以本文的做法是：

- **PostgreSQL 侧**给出真实 `src/...:行号` 锚点，说清「接口长什么样、谁在什么条件下调它」；
- **PolarDB 侧**只做功能性描述（它把 DDL 写进了 WAL、写的是什么、解决什么问题），不编造它内部的函数名与行号。

这个取舍很重要。一个不熟悉逻辑解码接口的人，凭「PolarDB 把 DDL 写进 WAL 了」这句话很容易推出错误的结论——**WAL 里写着 DDL，不等于逻辑复制流里就有一条 DDL 记录**。中间隔着一整套「WAL 记录类型 → rmgr 回调 → 输出插件回调」的筛选。

### 什么情况下本文的方法论不适用

如果你的目标是在异构库之间自动复制 DDL，那么 PolarDB 的同构方案帮不上忙，本文第六节给出的 `pg_logical_emit_message` 通道才是可以自己动手的地方。

反过来，如果你只是要在共享存储的 PolarDB 集群里确认「DDL 有没有同步到 RO 节点」，那么根本不需要逻辑解码——直接看 WAL 里有没有 DDL 锁记录就够了，那是第五节的内容。

## 逻辑解码的产出物到底是什么

逻辑解码不是「把 WAL 翻译成 SQL 文本」，而是「把 WAL 里**被选中的**那部分，变成一串插件自定义的字节流」。能产出什么，取决于三件事同时成立：

1. WAL 里存在对应类型的记录；
2. 该记录类型的 rmgr 有解码回调，且回调决定把它交给插件；
3. 输出插件自己决定要不要写出去。

三件事都在 PostgreSQL 这一侧有明确代码。逐层看。

### 第一层：WAL 记录类型与 rmgr 回调

WAL 记录的种类由 rmgr（resource manager）划分，每个 rmgr 在解码侧注册一个回调函数。逻辑解码入口在 `src/backend/replication/logical/decode.c:xlog_decode`：

```c
// src/backend/replication/logical/decode.c:129-135
xlog_decode(LogicalDecodingContext *ctx, XLogRecordBuffer *buf)
{
	SnapBuild  *builder = ctx->snapshot_builder;
	uint8		info = XLogRecGetInfo(buf->record) & ~XLR_INFO_MASK;

	ReorderBufferProcessXid(ctx->reorder, XLogRecGetXid(buf->record),
							buf->origptr);
```

每种 rmgr 的解码回调注册在 rmgr 列表里。`src/include/access/rmgrlist.h` 那一行就是 standby rmgr 的注册：

```c
// src/include/access/rmgrlist.h:36-36
PG_RMGR(RM_STANDBY_ID, "Standby", standby_redo, standby_desc, standby_identify, NULL, NULL, NULL, standby_decode)
```

这行的最后一个字段 `standby_decode` 正是 standby rmgr 在**逻辑解码**侧的回调。注意它跟前面三个（redo / desc / identify）不是一类东西——前三个服务于 WAL 回放和运维工具，最后一个专供逻辑解码。

### 第二层：standby_decode 明确忽略了 DDL 锁记录

DDL 锁在 WAL 里属于 standby rmgr。它的逻辑解码回调在 `src/backend/replication/logical/decode.c:standby_decode`：

```c
// src/backend/replication/logical/decode.c:359-363
standby_decode(LogicalDecodingContext *ctx, XLogRecordBuffer *buf)
{
	SnapBuild  *builder = ctx->snapshot_builder;
	XLogReaderState *r = buf->record;
	uint8		info = XLogRecGetInfo(r) & ~XLR_INFO_MASK;
```

而回调体内对 DDL 锁记录类型的处理是 `break`，也就是**什么都不做**：

```c
// src/backend/replication/logical/decode.c:387-389
		case XLOG_STANDBY_LOCK:
			break;
		case XLOG_INVALIDATIONS:
```

这一处是本文最关键的证据。它意味着：**PolarDB 往 WAL 里写的 DDL 锁信息，在 PostgreSQL 原生的逻辑解码框架里被显式丢弃了**。它不是「忘了支持」，而是「设计上不属于逻辑复制要传输的东西」——因为 DDL 锁是给热备节点做冲突规避用的，不是给逻辑订阅端用的。

DDL 锁记录的 `info` 码定义在 `src/include/storage/standbydefs.h:XLOG_STANDBY_LOCK`：

```c
// src/include/storage/standbydefs.h:34-36
#define XLOG_STANDBY_LOCK			0x00
#define XLOG_RUNNING_XACTS			0x10
#define XLOG_INVALIDATIONS			0x20
```

### 第三层：输出插件回调是唯一的出口

逻辑解码真正交给插件的东西，走的是 `OutputPluginCallbacks` 这张表，定义在 `src/include/replication/output_plugin.h:OutputPluginCallbacks`：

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

PG 18 的 `test_decoding` 是填这张表最直白的样例，`contrib/test_decoding/test_decoding.c:_PG_output_plugin_init`：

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

**PolarDB 的解码插件、以及后面要讲的 pglogical，填的都是这张表。** 它们之间没有「PolarDB 私有接口」这回事——只要它想从 PostgreSQL 的逻辑解码框架里取数据，就得从 `OutputPluginCallbacks` 这九个（加上 prepare / streaming 系列的十几个）回调里出。

框架侧对这张表有硬性要求，在 `src/backend/replication/logical/logical.c:LoadOutputPlugin`：

```c
// src/backend/replication/logical/logical.c:843-848
	if (callbacks->begin_cb == NULL)
		elog(ERROR, "output plugins have to register a begin callback");
	if (callbacks->change_cb == NULL)
		elog(ERROR, "output plugins have to register a change callback");
	if (callbacks->commit_cb == NULL)
		elog(ERROR, "output plugins have to register a commit callback");
```

begin / change / commit 三个是**必填**，缺一个直接 ERROR 拒绝启动。`startup_cb` 和 `shutdown_cb` 则可选。

插件加载的完整路径是 `src/backend/replication/logical/logical.c:LoadOutputPlugin` 开始的 `LoadOutputPlugin`：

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

`load_external_function` 去 `$libdir` 里找 `.so`，找出 `_PG_output_plugin_init` 这个符号并调用它。**插件的装载点是 `.so` 文件，不是 C 函数链**——这一点决定了 PolarDB 插件和 pglogical 插件在架构上的地位完全平等。

## 同构数据库逻辑同步支持DDL

在polardb的集群架构中，数据库节点之间使用共享存储保存数据（仅有一份物理数据）。

![alt text](./image-5.png)

在PolarDB一写多读共享存储架构中：
  
- 数据文件只有一份，RO节点共享同一存储
- MVCC机制保证元组级别读写隔离，但文件操作（创建、删除）立即可见
- DDL操作涉及文件变更，需要集群级同步

PolarDB采用AccessExclusiveLock（DDL锁） 实现RW/RO节点间的DDL操作同步：

```c
  /* src/backend/storage/ipc/standby.c:1431-1442（节选，PolarDB 在 vanilla PG 之上加了 polar_ddl_lock_lsn 与 legacy 等待两处） */
  void LogAccessExclusiveLock(Oid dbOid, Oid relOid)
  {
      xl_standby_lock xlrec;
      xlrec.xid = GetCurrentTransactionId();
      xlrec.dbOid = dbOid;
      xlrec.relOid = relOid;

      polar_ddl_lock_lsn = LogAccessExclusiveLocks(1, &xlrec);
      MyXactFlags |= XACT_FLAGS_ACQUIREDACCESSEXCLUSIVELOCK;

      if (polar_enable_sync_ddl_legacy)
          polar_wait_ddl_lock();
  }
```

同步流程：

1. RW获取本地DDL锁并写入WAL（polar_ddl_lock_lsn）
2. 等待所有RO回放到该LSN，在RO本地获取相同锁
3. RW获取全局DDL锁（所有RO都已获取）
4. 执行DDL文件操作（此时RW/RO均无查询访问）
5. 释放锁，WAL记录锁释放

这段代码的原型在 PostgreSQL 上游能找到。`src/backend/storage/ipc/standby.c:LogAccessExclusiveLock`：

```c
// src/backend/storage/ipc/standby.c:1431-1442
LogAccessExclusiveLock(Oid dbOid, Oid relOid)
{
	xl_standby_lock xlrec;

	xlrec.xid = GetCurrentTransactionId();

	xlrec.dbOid = dbOid;
	xlrec.relOid = relOid;

	LogAccessExclusiveLocks(1, &xlrec);
	MyXactFlags |= XACT_FLAGS_ACQUIREDACCESSEXCLUSIVELOCK;
}
```

PolarDB 的做法就是在这条上游路径上换掉了锁等待语义（`polar_wait_ddl_lock()`），并把写 WAL 的返回 LSN 记到 `polar_ddl_lock_lsn` 上，好让后续流程知道「所有 RO 都追到哪儿了」。

底层写入 WAL 的动作，上游是 `LogAccessExclusiveLocks`，在 `src/backend/storage/ipc/standby.c:LogAccessExclusiveLocks`：

```c
// src/backend/storage/ipc/standby.c:1413-1425
LogAccessExclusiveLocks(int nlocks, xl_standby_lock *locks)
{
	xl_standby_locks xlrec;

	xlrec.nlocks = nlocks;

	XLogBeginInsert();
	XLogRegisterData(&xlrec, offsetof(xl_standby_locks, locks));
	XLogRegisterData(locks, nlocks * sizeof(xl_standby_lock));
	XLogSetRecordFlags(XLOG_MARK_UNIMPORTANT);

	(void) XLogInsert(RM_STANDBY_ID, XLOG_STANDBY_LOCK);
}
```

`XLogSetRecordFlags(XLOG_MARK_UNIMPORTANT)` 是个值得注意的细节。框架对这个标志的说明在 `src/backend/access/transam/xloginsert.c`：

```c
// src/backend/access/transam/xloginsert.c:445-454
/*
 * Set insert status flags for the upcoming WAL record.
 *
 * The flags that can be used here are:
 * - XLOG_INCLUDE_ORIGIN, to determine if the replication origin should be
 *	 included in the record.
 * - XLOG_MARK_UNIMPORTANT, to signal that the record is not important for
 *	 durability, which allows to avoid triggering WAL archiving and other
 *	 background activity.
 */
```

标志位本身的定义在 `src/include/access/xlog.h:XLOG_MARK_UNIMPORTANT`：

```c
// src/include/access/xlog.h:157-157
#define XLOG_MARK_UNIMPORTANT	0x02	/* record not important for durability */
```

**「不重要」的具体含义是「不算 durability 意义上的重要活动」**——它不会更新插入锁里的 `lastImportantAt`。框架靠这个值判断「上次 checkpoint 之后有没有重要的 WAL 活动」，从而决定要不要重复做某些后台动作。

对热备冲突规避来说这是对的：漏掉一条锁记录，最坏结果是少一次冲突检测；反过来若它每次都算「重要活动」，就会白白触发归档和 checkpoint。

至此可以给出同构方案的完整因果链：**PolarDB 把 DDL 写进 WAL，写的是 DDL 锁记录；这条记录被 standby rmgr 承载，逻辑解码侧显式丢弃它**。所以 PolarDB 的 DDL 同步能力建立在**共享存储 + WAL 回放 + 集群级锁协调**这三件事上，与逻辑复制没有交集。

## 异构数据库逻辑同步

PolarDB 中 DDL 会写入 WAL，但主要用于共享存储架构下的节点同步，不会通过逻辑复制自动发送到异构数据库。

要实现到MySQL 的 DDL 同步需要借助事件触发器、自定义逻辑解码插件或第三方 CDC 工具。比如pglogical。

待处理问题：

1. DDL是如何保存的
2. polardb对DDL做了哪些特殊处理
3. 逻辑复制消息格式
4. walsender是如何发送逻辑复制的
5. walsender是如何发送DDL的（怎么区分DDL和WAL日志）

关键函数：

```c
```
执行流程
```shell
ProcessUtility()
   ↓
standard_ProcessUtility()
   ↓
EventTriggerDDLCommandStart
   ↓
执行DDL
   ↓
EventTriggerDDLCommandEnd
```
![alt text](./image-4.png)

上面那段执行流程，对应到 PostgreSQL 源码里有确切的落点。

### ProcessUtility 与 standard_ProcessUtility

`ProcessUtility` 是所有 utility 语句（DDL、VACUUM、CREATE 等）的总入口，在 `src/backend/tcop/utility.c:ProcessUtility`：

```c
// src/backend/tcop/utility.c:499-507
ProcessUtility(PlannedStmt *pstmt,
			   const char *queryString,
			   bool readOnlyTree,
			   ProcessUtilityContext context,
			   ParamListInfo params,
			   QueryEnvironment *queryEnv,
			   DestReceiver *dest,
			   QueryCompletion *qc)
{
```

而 `ProcessUtility_hook` 这个钩子点就在同一文件更早的位置，`src/backend/tcop/utility.c:ProcessUtility_hook`：

```c
// src/backend/tcop/utility.c:70-70
ProcessUtility_hook_type ProcessUtility_hook = NULL;
```

**pglogical 正是挂在这个钩子上的**（见姊妹篇《pglogical详解》）。PolarDB 在这一点上的选择是相同的：既然是 DDL，就得在语句执行的那一刻把信息截下来。

### 事件触发器的两个时机

事件触发器在 `src/backend/commands/event_trigger.c` 里实现。DDL 开始时触发 `EventTriggerDDLCommandStart`，在 `src/backend/commands/event_trigger.c:EventTriggerDDLCommandStart`：

```c
// src/backend/commands/event_trigger.c:724-728
void
EventTriggerDDLCommandStart(Node *parsetree)
{
	List	   *runlist;
	EventTriggerData trigdata;
```

DDL 结束时触发 `EventTriggerDDLCommandEnd`，在 `src/backend/commands/event_trigger.c:EventTriggerDDLCommandEnd`：

```c
// src/backend/commands/event_trigger.c:775-779
void
EventTriggerDDLCommandEnd(Node *parsetree)
{
	List	   *runlist;
	EventTriggerData trigdata;
```

两者的差别很关键：`ddl_command_start` 只能看到命令标签（tag），`ddl_command_end` 才能通过 `pg_event_trigger_ddl_commands()` 看到完整的对象变更列表。而**可执行 SQL 文本的重建（deparse），两个时机都拿不到**——PostgreSQL 只暴露命令身份，不给可重放的语句。

这就是原生逻辑复制至今不复制 DDL 的根本原因，也是所有第三方 DDL 复制方案（pglogical、pgl_ddl_deploy、logical_ddl）都要额外解决的那一个难题。

## 怎么验证：自己动手把 DDL 塞进逻辑流

如果目标是异构复制，那么正确做法不是等 PolarDB 提供现成方案，而是**自己造一条能穿过逻辑解码的通道**。PostgreSQL 提供了两条路。

### 路线 A：逻辑消息（logical message）

`pg_logical_emit_message` 能把任意字节串写进 WAL，并随事务一起送到解码插件。写入路径在 `src/backend/replication/logical/message.c:LogLogicalMessage`：

```c
// src/backend/replication/logical/message.c:43-56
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
```

函数头注释里那句「前缀用来避免不同解码插件之间冲突」很重要——`prefix` 是插件的命名空间，多个插件共存时靠它区分。

消息最终怎么到达插件，看 `src/backend/replication/logical/decode.c:logicalmsg_decode`：

```c
// src/backend/replication/logical/decode.c:586-597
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
```

`RM_LOGICALMSG_ID` 是**独立于 DML 的一个 rmgr**——它不写任何系统表，不改变任何关系，纯粹是给插件的旁路信道。

SQL 层入口在 `src/backend/replication/logical/logicalfuncs.c:pg_logical_emit_message_bytea`：

```c
// src/backend/replication/logical/logicalfuncs.c:368-379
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

可以照着跑一遍：

```sql
-- 会话里发一条事务性逻辑消息
SELECT pg_logical_emit_message(true, 'myplugin', 'hello ddl'::bytea, false);
```

然后用 `test_decoding` 插件看它是不是真的穿过了解码框架：

```sql
SELECT * FROM pg_logical_slot_get_changes('my_slot', NULL, NULL);
```

`test_decoding` 注册了 `message_cb`（`contrib/test_decoding/test_decoding.c:_PG_output_plugin_init`），所以它会把这条消息原样吐出来。**这就是「自己造一条 DDL 通道」最省事的验证方式**——不需要写一行 C 代码。

### 路线 B：把 DDL 记进一张表，让表的 DML 走复制

这是 pglogical 的实际做法，也是最省事、最不需要自己写插件的方案：

1. 事件触发器在 `ddl_command_end` 时把 DDL 文本写进一张普通表；
2. 把这张表加进 publication / replication set；
3. 订阅端收到这张表的 INSERT 后，执行其中的 DDL。

这条路能走通，是因为**表的行变更走的是完全标准的 DML 复制通道**，不需要任何新的解码能力。代价是：DDL 变成了一条 INSERT，订阅端的执行是异步的，顺序保证要靠复制集和事务边界来管。

### 怎么确认「DDL 锁记录确实在 WAL 里」

如果你在排查的是共享存储 PolarDB 集群的 DDL 同步问题，验证对象不是逻辑流，而是 WAL 本身：

```shell
# 用 pg_waldump 找 standby rmgr 的 DDL 锁记录
pg_waldump -p $PGDATA/pg_wal -s <起始LSN> -e <结束LSN> -r Standby
```

输出里会看到 `Standby LOCK` 类型的记录。注意这里查的是 **WAL 层**，不是逻辑解码层——如果拿 `pg_logical_slot_get_changes` 去查 DDL 锁，那是查不到的，原因就是第二节说的 `case XLOG_STANDBY_LOCK: break;`。

## 取舍：三条路，各付什么代价

| 方案 | DDL 怎么到达订阅端 | 代价 | 适用场景 |
| --- | --- | --- | --- |
| PolarDB 同构（共享存储） | WAL 里写 DDL 锁，RO 节点回放时各自持锁 | 只在共享存储的同构集群内有效，跨引擎无效 | 一写多读、同构 PolarDB 集群 |
| 逻辑消息旁路 | `pg_logical_emit_message` 带自定义 prefix | 需要自己写解码侧的处理逻辑 | 想在自研插件里塞 DDL |
| 记表 + DML 复制 | DDL 文本落表，表变更走标准复制 | 订阅端异步执行；DDL 与 DML 的相对顺序需另行保证 | 异构库、要快速落地 |

**相比之下**，为什么不用「让 PolarDB 把 DDL 文本直接写进 WAL 的 DML 记录里」这条路？因为 WAL 里的 DML 记录是 tuple 级的，对应的是「某张系统表的某一行变了」。DDL 不是某张表的行变更，它是**元数据的变更**。要把它变成一条可复制的行变更，就得有一张表承载它——这正是路线 B 的做法。绕不开这一步。

### 什么时候不该用逻辑解码做 DDL 同步

如果你的 DDL 频率低（每月几次迁移），最划算的方案往往是最笨的：一份 `.sql` 文件，脚本在两端各跑一次。搭一套自动 DDL 复制机制的成本（事件触发器、权限、副本、失败重试、deparse 精度），远高于手工同步两次。

反过来说，DDL 一旦频繁到「漏一次就停复制」的程度（几十张表 + 每周迁移），手工协调就成了可用性风险，这时候才值得上自动方案。

## 坑与校验

### 坑 1：以为 WAL 里有 DDL 就等于逻辑流里有 DDL

这是本文最想澄清的一点。WAL 有 DDL 锁记录 ≠ 逻辑流有 DDL 记录。验证方法见第五节：用 `pg_waldump` 看 WAL，用 `pg_logical_slot_get_changes` 看逻辑流，两者看到的不是一回事。

### 坑 2：logical message 必须和事务绑定才有意义

`pg_logical_emit_message` 的第一个参数 `transactional`：

- `true`：消息随当前事务提交或回滚，语义上等价于一次 DML；
- `false`：消息立即生效，即使事务后来回滚也会被发出去。

`LogLogicalMessage` 里对 `transactional` 的处理（`src/backend/replication/logical/message.c:LogLogicalMessage`）会强制分配 xid，因为消息要挂在事务上。非事务性消息则是另一套语义——源码注释里明确写了「非事务性消息即使事务回滚也一定会被投递」。

**做 DDL 复制时必须用 `transactional = true`**，否则 DDL 会在订阅端执行，而产生它的事务后来回滚了。

### 坑 3：origin 过滤会静默吃掉远程来的变更

当订阅端同时也是另一个发布端时（多主场景），来自远程的变更需要按 origin 过滤，否则会形成复制环路。原生 `pgoutput` 的过滤实现在 `src/backend/replication/pgoutput/pgoutput.c:pgoutput_origin_filter`：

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

框架侧的调用点在 `src/backend/replication/logical/decode.c:FilterByOrigin`：

```c
// src/backend/replication/logical/decode.c:574-580
FilterByOrigin(LogicalDecodingContext *ctx, RepOriginId origin_id)
{
	if (ctx->callbacks.filter_by_origin_cb == NULL)
		return false;

	return filter_by_origin_cb_wrapper(ctx, origin_id);
}
```

注意 `filter_by_origin_cb == NULL` 时返回 `false`——**不填这个回调，就等于不做 origin 过滤**。pglogical 就填了它，行为与 `pgoutput` 不同（见姊妹篇）。

### 坑 4：插件必须有 begin / change / commit 三个回调

`src/backend/replication/logical/logical.c:LoadOutputPlugin` 那三行 ERROR 是启动期就会炸的。自己写插件时，`_PG_output_plugin_init` 里先把这三个填上，其他随便。

### 校验清单

| 要确认的事 | 怎么看 |
| --- | --- |
| WAL 里有 DDL 锁记录 | `pg_waldump -r Standby` |
| 逻辑流里有 DML | `pg_logical_slot_get_changes('slot', NULL, NULL)` |
| 逻辑消息通道通不通 | `pg_logical_emit_message(true, 'pfx', 'x'::bytea, false)` 后用 `test_decoding` 读 |
| 事件触发器有没有触发 | `ddl_command_end` 里 `RAISE NOTICE` 或查 `pg_event_trigger_ddl_commands()` |
| 复制有没有形成环 | 查 `pg_replication_origin` 和插件的 origin 过滤实现 |

## 小结

PolarDB 的 DDL 同步是**共享存储架构的产物**，不是逻辑复制能力。它的因果链是：DDL 涉及文件变更 → 必须集群级同步 → 用 DDL 锁做栅栏 → 锁信息写进 WAL → RO 节点回放到该 LSN 后自己持锁。整条链路建立在物理复制之上。

逻辑复制这条路上，PostgreSQL 至今不产出可解析的 DDL 记录，原因是三层过滤叠加：DDL 不产生 DML 类 WAL 记录、standby rmgr 的 DDL 锁在 `decode.c:standby_decode` 被显式丢弃、输出插件的 `change_cb` 只处理关系变更。想要在逻辑流里带 DDL，只有两个入口：逻辑消息旁路，或者把 DDL 落表走 DML 复制。

读到这里，如果要动手，推荐顺序是：先用 `pg_logical_emit_message` + `test_decoding` 确认旁路通道通不通（不需要写 C 代码），再决定是走这条路还是走「记表 + 复制」。

## 参考资料

- PostgreSQL 18.7 源码树 `REL_18_7`（commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）
- PostgreSQL 文档：Logical Replication Restrictions（DDL 不被复制）
- 姊妹篇：《pglogical详解》——第三方插件如何填 `OutputPluginCallbacks` 并自带 DDL 通道
