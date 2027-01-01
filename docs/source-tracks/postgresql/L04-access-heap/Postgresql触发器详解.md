---
description: "从源码讲清 PostgreSQL 18 触发器：pg_trigger 与 pg_proc 的关系、行级与语句级的分发路径、AFTER 触发器的事件队列与延迟约束触发器的提交期触发，以及 INSTEAD OF 触发器在视图上的改写路径。"
---
# Postgresql 触发器详解

本文讲清 PostgreSQL 触发器在源码里的实现机制：数据模型上怎么存、运行时怎么分发、
AFTER 触发器为什么走队列、延迟约束触发器在什么时候真正触发，以及视图上的 INSTEAD OF 触发器如何改写。

读完可以直接查 `pg_trigger` 判断一个触发器为什么没生效，也能解释「延迟约束的错误为什么出现在 COMMIT 点」。

## 触发器简介

触发器（Trigger）是与表相关联的一种数据库对象，它可以在特定的表上定义，以在表上执行自定义的操作。
当指定的事件（如插入、更新或删除）发生时，触发器会自动触发，并执行预定义的操作。

触发器经常用于加强数据的完整性约束和业务规则上的约束等在数据库中，为了提高自动化效率，往往会配置一些触发器，由某一事件的发生而触发运行指定的函数，增加数据库运行的自动化效率。

触发器（Trigger）是一种特殊的存储过程，它与表紧密相连，可以是定义表的一部分。当预定义的事件（如用户修改指定表或者视图中的数据）发生时，触发器将会自动执行。

触发器基于一个表创建，但是可以针对多个表进行操作。所以触发器可以用来对表实施复杂的完整性约束，当触发器所保存的数据改变时，触发器被自动激活，从而防止对数据进行不正确的修改。触发器的优点如下：

1. 触发器自动执行，在表的数据做了任何修改（比如手工输入或者使用程序采集的操作）之后立即激活。

2. 触发器可以通过数据库中的相关表进行层叠更改。这比直接把代码写在前台的做法更安全合理。

3. 触发器可以强制限制，这些限制比用 CHECK 约束所定义的更复杂。与 CHECK 约束不同的是，触发器可以引用其他表中的列。

本文针对 **PostgreSQL 18.x**（源码 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`），
所有行号都基于该版本源码树。文末的验证脚本在 PG 18 的客户端与服务端上均可直接执行。

PG 13 起 `pg_trigger` 多了 `tgparentid` 列（分区父触发器）；
PG 16 起 `RelationData.rd_node` 改名为 `rd_locator`，PG 17 起 `rd_backend` 从
`BackendId` 换成 0 起始的 `ProcNumber`。照抄老文章的行号和成员名会指错地方。

## 触发器的分类

在Postgresql中，基于某个表或者视图数据变更的触发器被称为数据变更触发器（DML 触发器），
基于数据库事件的触发器被称为事件触发器（DDL 触发器）。
一般我们更多使用的是数据变更触发器。

对于数据变更触发器，PostgreSQL 支持两种级别的触发方式：行级（row-level）触发器和语句级（statement-level）触发器。
这两者的区别在于触发的时机和触发次数。
例如，对于一个影响 20 行数据的 UPDATE 语句，行级触发器将会触发器 20 次，而语句级触发器只会触发 1 次。

## 触发器在系统目录里长什么样：pg_trigger 与 pg_proc 的关系

一句话概括数据模型：**`pg_trigger` 是「挂在关系上的一个事件绑定」，`pg_proc` 是「被调用的函数本体」，两者靠 `pg_trigger.tgfoid` 这一列连接。**

```c
// src/include/catalog/pg_trigger.h:34-58
CATALOG(pg_trigger,2620,TriggerRelationId)
{
	Oid			oid;			/* oid */
	Oid			tgrelid BKI_LOOKUP(pg_class);	/* relation trigger is
												 * attached to */
	Oid			tgparentid BKI_LOOKUP_OPT(pg_trigger);	/* OID of parent
														 * trigger, if any */
	NameData	tgname;			/* trigger's name */
	Oid			tgfoid BKI_LOOKUP(pg_proc); /* OID of function to be called */
	int16		tgtype;			/* BEFORE/AFTER/INSTEAD, UPDATE/DELETE/INSERT,
								 * ROW/STATEMENT; see below */
	char		tgenabled;		/* trigger's firing configuration WRT
								 * session_replication_role */
	bool		tgisinternal;	/* trigger is system-generated */
	Oid			tgconstrrelid BKI_LOOKUP_OPT(pg_class); /* constraint's FROM
														 * table, if any */
	Oid			tgconstrindid BKI_LOOKUP_OPT(pg_class); /* constraint's
														 * supporting index, if
														 * any */
	Oid			tgconstraint BKI_LOOKUP_OPT(pg_constraint); /* associated
															 * pg_constraint entry,
															 * if any */
	bool		tgdeferrable;	/* constraint trigger is deferrable */
	bool		tginitdeferred; /* constraint trigger is deferred initially */
	int16		tgnargs;		/* # of extra arguments in tgargs */
```

这张表里值得注意的三个设计：

| 列 | 作用 | 运行时谁读它 |
| --- | --- | --- |
| `tgrelid` | 触发器挂在哪个关系上（指向 `pg_class.oid`） | relcache 构建 `TriggerDesc` 时 |
| `tgfoid` | 要调用的函数 OID（指向 `pg_proc.oid`） | `ExecCallTriggerFunc()` 里 `fmgr_info()` 缓存 |
| `tgtype` | 15 种「级别 × 时刻 × 事件」的位标志 | 每个 `Exec*Triggers()` 分发函数 |

`tgtype` 是整个触发器分发的核心。它用位标志把「BEFORE/AFTER/INSTEAD × ROW/STATEMENT ×
INSERT/UPDATE/DELETE/TRUNCATE」压进一个 `int16`：

```c
// src/include/catalog/pg_trigger.h:92-99
/* Bits within tgtype */
#define TRIGGER_TYPE_ROW				(1 << 0)
#define TRIGGER_TYPE_BEFORE				(1 << 1)
#define TRIGGER_TYPE_INSERT				(1 << 2)
#define TRIGGER_TYPE_DELETE				(1 << 3)
#define TRIGGER_TYPE_UPDATE				(1 << 4)
#define TRIGGER_TYPE_TRUNCATE			(1 << 5)
#define TRIGGER_TYPE_INSTEAD			(1 << 6)
```

注意 `AFTER` 没有对应的位 —— 它是「BEFORE 位为 0」的自然编码。这种「用缺省位表示默认值」
的设计省了一个 bit，代价是读代码时必须记住 `TRIGGER_TYPE_AFTER` 定义成 `0`。

分发时用 `TRIGGER_TYPE_MATCHES` 宏做一次按位比较，命中就跳到下一个触发器：

```c
// src/include/catalog/pg_trigger.h:141-142
#define TRIGGER_TYPE_MATCHES(type, level, timing, event) \
	(((type) & (TRIGGER_TYPE_LEVEL_MASK | TRIGGER_TYPE_TIMING_MASK | (event))) == ((level) | (timing) | (event)))
```

### pg_proc 那一侧：返回值必须是 trigger

`CREATE TRIGGER` 时会检查被引用函数的返回类型，必须是伪类型 `trigger`：

```c
// src/backend/commands/trigger.c:702-707
	funcrettype = get_func_rettype(funcoid);
	if (funcrettype != TRIGGEROID)
		ereport(ERROR,
				(errcode(ERRCODE_INVALID_OBJECT_DEFINITION),
				 errmsg("function %s must return type %s",
						NameListToString(stmt->funcname), "trigger")));
```

这就是为什么 PL/pgSQL 里触发器函数的返回值必须是 `trigger`，而普通函数的返回值可以是任何类型。
触发器函数不能有声明参数 —— 参数通过 `TG_ARGV[0]` 之类的伪变量读，来源是 `pg_trigger.tgargs`（一个 `bytea`）。
真正传给函数的「数据」是 `TriggerData` 结构，通过 fmgr 的 `context` 字段传下去：

```c
// src/include/commands/trigger.h:31-44
typedef struct TriggerData
{
	NodeTag		type;
	TriggerEvent tg_event;
	Relation	tg_relation;
	HeapTuple	tg_trigtuple;
	HeapTuple	tg_newtuple;
	Trigger    *tg_trigger;
	TupleTableSlot *tg_trigslot;
	TupleTableSlot *tg_newslot;
	Tuplestorestate *tg_oldtable;
	Tuplestorestate *tg_newtable;
	const Bitmapset *tg_updatedcols;
} TriggerData;
```

`tg_trigtuple` / `tg_newtuple` 就是 `OLD` 和 `NEW` 的物理载体；`tg_oldtable` / `tg_newtable`
是过渡表（transition table）的 tuplestore，`REFERENCING OLD TABLE AS ...` 才会非空。

## 创建路径：CreateTrigger 与它的类型校验

`CREATE TRIGGER` 的入口是 `CreateTrigger()`，它把「触发时机」固定成 `TRIGGER_FIRES_ON_ORIGIN`，
其余工作交给 `CreateTriggerFiringOn()`：

```c
// src/backend/commands/trigger.c:160-171
ObjectAddress
CreateTrigger(CreateTrigStmt *stmt, const char *queryString,
			  Oid relOid, Oid refRelOid, Oid constraintOid, Oid indexOid,
			  Oid funcoid, Oid parentTriggerOid, Node *whenClause,
			  bool isInternal, bool in_partition)
{
	return
		CreateTriggerFiringOn(stmt, queryString, relOid, refRelOid,
							  constraintOid, indexOid, funcoid,
							  parentTriggerOid, whenClause, isInternal,
							  in_partition, TRIGGER_FIRES_ON_ORIGIN);
}
```

`CreateTriggerFiringOn()` 里第一件事是按 `relkind` 做类型校验。表不允许 INSTEAD OF，
视图则必须 INSTEAD OF —— 这条分叉决定了后面完全不同的两条执行路径：

```c
// src/backend/commands/trigger.c:221-233
	if (rel->rd_rel->relkind == RELKIND_RELATION)
	{
		/* Tables can't have INSTEAD OF triggers */
		if (stmt->timing != TRIGGER_TYPE_BEFORE &&
			stmt->timing != TRIGGER_TYPE_AFTER)
			ereport(ERROR,
					(errcode(ERRCODE_WRONG_OBJECT_TYPE),
					 errmsg("\"%s\" is a table",
							RelationGetRelationName(rel)),
					 errdetail("Tables cannot have INSTEAD OF triggers.")));
	}
	else if (rel->rd_rel->relkind == RELKIND_PARTITIONED_TABLE)
	{
```

校验通过后，`CreateTriggerFiringOn()` 把 `tgtype` 各位置位、拼装 `tgargs`，
再通过 `CatalogTupleInsert` 写进 `pg_trigger`：

```c
// src/backend/commands/trigger.c:870-881
	values[Anum_pg_trigger_tgparentid - 1] = ObjectIdGetDatum(parentTriggerOid);
	values[Anum_pg_trigger_tgname - 1] = DirectFunctionCall1(namein,
															 CStringGetDatum(trigname));
	values[Anum_pg_trigger_tgfoid - 1] = ObjectIdGetDatum(funcoid);
	values[Anum_pg_trigger_tgtype - 1] = Int16GetDatum(tgtype);
	values[Anum_pg_trigger_tgenabled - 1] = trigger_fires_when;
	values[Anum_pg_trigger_tgisinternal - 1] = BoolGetDatum(isInternal);
	values[Anum_pg_trigger_tgconstrrelid - 1] = ObjectIdGetDatum(constrrelid);
	values[Anum_pg_trigger_tgconstrindid - 1] = ObjectIdGetDatum(indexOid);
	values[Anum_pg_trigger_tgconstraint - 1] = ObjectIdGetDatum(constraintOid);
	values[Anum_pg_trigger_tgdeferrable - 1] = BoolGetDatum(stmt->deferrable);
	values[Anum_pg_trigger_tginitdeferred - 1] = BoolGetDatum(stmt->initdeferred);
```

`tgdeferrable` / `tginitdeferred` 这两列是**延迟约束触发器**的全部依据。普通触发器永远不可延迟，
只有 `CREATE CONSTRAINT TRIGGER ... DEFERRABLE` 才会置位。

## 触发时刻的三条路：行级、语句级、AFTER 队列

关系缓存里缓存了一份 `TriggerDesc`，它把「本表上有没有某类触发器」预计算成布尔位，
执行器就不必每次都线性扫一遍触发器数组：

```c
// src/include/utils/reltrigger.h:47-60
typedef struct TriggerDesc
{
	Trigger    *triggers;		/* array of Trigger structs */
	int			numtriggers;	/* number of array entries */

	/*
	 * These flags indicate whether the array contains at least one of each
	 * type of trigger.  We use these to skip searching the array if not.
	 */
	bool		trig_insert_before_row;
	bool		trig_insert_after_row;
	bool		trig_insert_instead_row;
	bool		trig_insert_before_statement;
	bool		trig_insert_after_statement;
```

这些位由 `SetTriggerFlags()` 在 relcache 加载时算出来，是「短路器」：
`trig_insert_before_row` 为假时，`ExecBRInsertTriggers()` 直接跳过整个循环。

以 INSERT 事件为例，三条路径分别是：

| 路径 | 入口函数 | 触发次数 | 能否改写数据 |
| --- | --- | --- | --- |
| BEFORE ROW | `ExecBRInsertTriggers()` | 每行一次 | 能，返回 `NULL` 即跳过该行 |
| AFTER ROW | `ExecARInsertTriggers()` | 每行一次 | 不能，只能排队 |
| AFTER STATEMENT | `ExecASInsertTriggers()` | 每语句一次 | 不能 |

BEFORE ROW 的分发循环长这样 —— 注意它对返回值 `NULL` 的处理：

```c
// src/backend/commands/trigger.c:2504-2518
		if (!TriggerEnabled(estate, relinfo, trigger, LocTriggerData.tg_event,
							NULL, NULL, slot))
			continue;

		if (!newtuple)
			newtuple = ExecFetchSlotHeapTuple(slot, true, &should_free);

		LocTriggerData.tg_trigslot = slot;
		LocTriggerData.tg_trigtuple = oldtuple = newtuple;
		LocTriggerData.tg_trigger = trigger;
		newtuple = ExecCallTriggerFunc(&LocTriggerData,
									   i,
									   relinfo->ri_TrigFunctions,
									   relinfo->ri_TrigInstrument,
									   GetPerTupleMemoryContext(estate));
```

返回 `NULL` 意味着「这一行不要了」，函数直接 `return false`，上游 `ExecInsert()` 收到后
`return NULL`，整行被丢弃。反之返回一个新元组，则触发器改写了数据 —— 这也是
「BEFORE 触发器可以做默认值填充、审计字段回填」的原因。

### 真正的调用点：ExecCallTriggerFunc

所有 BEFORE / INSTEAD / AFTER 的触发函数，最终都收敛到同一个函数：

```c
// src/backend/commands/trigger.c:2323-2333
static HeapTuple
ExecCallTriggerFunc(TriggerData *trigdata,
					int tgindx,
					FmgrInfo *finfo,
					Instrumentation *instr,
					MemoryContext per_tuple_context)
{
	LOCAL_FCINFO(fcinfo, 0);
	PgStat_FunctionCallUsage fcusage;
	Datum		result;
	MemoryContext oldContext;
```

它做了四件事，每一件都有代价：

1. **缓存 fmgr 查找**：`finfo->fn_oid == InvalidOid` 时才 `fmgr_info()`，之后复用。
   这是「每行调用一次」的触发器不至于慢到不可用的关键。
2. **切到 per-tuple 内存上下文**：触发器函数泄漏的内存每行回收一次，而不是攒到语句结束。
3. **把 `TriggerData` 挂到 `fcinfo->context`**：PL/pgSQL 侧靠 `CALLED_AS_TRIGGER(fcinfo)` 识别自己是被触发器调用的。
4. **拒绝 NULL 返回值**：触发器函数可以返回 NULL 指针，但**不能**把 `isnull` 置真 ——
   两者在 SQL 语义上不是一回事。

```c
// src/backend/commands/trigger.c:2372-2388
	/*
	 * Call the function, passing no arguments but setting a context.
	 */
	InitFunctionCallInfoData(*fcinfo, finfo, 0,
							 InvalidOid, (Node *) trigdata, NULL);

	pgstat_init_function_usage(fcinfo, &fcusage);

	MyTriggerDepth++;
	PG_TRY();
	{
		result = FunctionCallInvoke(fcinfo);
	}
	PG_FINALLY();
	{
		MyTriggerDepth--;
	}
```

`PG_TRY/PG_FINALLY` 包住调用，是为了保证触发器函数报错时 `MyTriggerDepth` 一定被减回去 ——
这个计数器是触发器递归调用的深度保护。

## AFTER 触发器为什么走队列：AfterTriggerSaveEvent

AFTER 触发器和 BEFORE 触发器最大的区别是**执行时机**：AFTER 触发器在整条语句的所有行都处理完之后才跑。
这不是实现上的偷懒，而是 SQL 标准的要求 —— AFTER 触发器必须看到语句的最终结果。

实现方式是**事件队列**。`AfterTriggerSaveEvent()` 不直接调用触发器，而是把「要触发哪个触发器、
针对哪一行、哪些索引需要复查」打包成一个事件塞进队列：

```c
// src/backend/commands/trigger.c:6182-6190
static void
AfterTriggerSaveEvent(EState *estate, ResultRelInfo *relinfo,
					  ResultRelInfo *src_partinfo,
					  ResultRelInfo *dst_partinfo,
					  int event, bool row_trigger,
					  TupleTableSlot *oldslot, TupleTableSlot *newslot,
					  List *recheckIndexes, Bitmapset *modifiedCols,
					  TransitionCaptureState *transition_capture,
					  bool is_crosspart_update)
```

队列本身是 `afterTriggers` 这个静态结构体里的 `events` 链表，按 chunk 分块分配：

```c
// src/backend/commands/trigger.c:3894-3904
typedef struct AfterTriggersData
{
	CommandId	firing_counter; /* next firing ID to assign */
	SetConstraintState state;	/* the active S C state */
	AfterTriggerEventList events;	/* deferred-event list */
	MemoryContext event_cxt;	/* memory context for events, if any */

	/* per-query-level data: */
	AfterTriggersQueryData *query_stack;	/* array of structs shown below */
	int			query_depth;	/* current index in above array */
	int			maxquerydepth;	/* allocated len of above array */
```

`events` 是**延迟事件列表**（deferred-event list），`query_stack[query_depth].events` 是**当前查询级别的事件列表**。
两者分离，是延迟触发器机制的关键。

### 队列的驱动：BeginQuery / EndQuery

每条语句的执行前后，执行器负责开关这个队列：

```c
// src/backend/executor/execMain.c:251-256
	/*
	 * Set up an AFTER-trigger statement context, unless told not to, or
	 * unless it's EXPLAIN-only mode (when ExecutorFinish won't be called).
	 */
	if (!(eflags & (EXEC_FLAG_SKIP_TRIGGERS | EXEC_FLAG_EXPLAIN_ONLY)))
		AfterTriggerBeginQuery();
```

语句结束时，在 `ExecutorFinish()` 里收口：

```c
// src/backend/executor/execMain.c:441-443
	/* Execute queued AFTER triggers, unless told not to */
	if (!(estate->es_top_eflags & EXEC_FLAG_SKIP_TRIGGERS))
		AfterTriggerEndQuery(estate);
```

注意代码注释里的一个约束：**`AfterTriggerEndQuery()` 必须在 `ExecutorEnd` 之前调用**，
因为它要用 EState 里关于目标关系的信息。所以调用点在 `ExecutorFinish` 而不是 `ExecutorEnd`。

## 延迟约束触发器：提交期才真正触发

`AfterTriggerEndQuery()` 做两件事：触发 IMMEDIATE 事件，把 DEFERRED 事件搬到全局列表。

```c
// src/backend/commands/trigger.c:5149-5152
void
AfterTriggerEndQuery(EState *estate)
{
	AfterTriggersQueryData *qs;
```

核心循环在这里：

```c
// src/backend/commands/trigger.c:5187-5197
	qs = &afterTriggers.query_stack[afterTriggers.query_depth];

	for (;;)
	{
		if (afterTriggerMarkEvents(&qs->events, &afterTriggers.events, true))
		{
			CommandId	firing_id = afterTriggers.firing_counter++;
			AfterTriggerEventChunk *oldtail = qs->events.tail;

			if (afterTriggerInvokeEvents(&qs->events, firing_id, estate, false))
				break;			/* all fired */
```

`afterTriggerMarkEvents()` 第三个参数 `immediate_only = true`，含义是「本次只处理立即触发的事件」。
判定某个事件该不该延后，靠 `afterTriggerCheckState()`：

```c
// src/backend/commands/trigger.c:4021-4033
static bool
afterTriggerCheckState(AfterTriggerShared evtshared)
{
	Oid			tgoid = evtshared->ats_tgoid;
	SetConstraintState state = afterTriggers.state;
	int			i;

	/*
	 * For not-deferrable triggers (i.e. normal AFTER ROW triggers and
	 * constraints declared NOT DEFERRABLE), the state is always false.
	 */
	if ((evtshared->ats_event & AFTER_TRIGGER_DEFERRABLE) == 0)
		return false;
```

如果 `pg_trigger.tgdeferrable` 为假，状态永远是「立即触发」。为真则查 `SET CONSTRAINTS` 的当前设置，
查不到就回落到 `tginitdeferred`：

```c
// src/backend/commands/trigger.c:4053-4057
	/*
	 * Otherwise return the default state for the trigger.
	 */
	return ((evtshared->ats_event & AFTER_TRIGGER_INITDEFERRED) != 0);
}
```

这里有两级优先级：`SET CONSTRAINTS 名字` 优先于 `SET CONSTRAINTS ALL`，两者都优先于 `INITIALLY DEFERRED`。

### 提交期：AfterTriggerFireDeferred

延迟事件不会在语句结束时触发，而是攒到事务提交前。提交前的循环里会反复触发，
直到再没有新事件产生：

```c
// src/backend/access/transam/xact.c:2273-2278
	for (;;)
	{
		/*
		 * Fire all currently pending deferred triggers.
		 */
		AfterTriggerFireDeferred();
```

`AfterTriggerFireDeferred()` 内部是同样的「标记 → 触发 → 再标记」循环，
但 `immediate_only` 传的是 `false`，这次允许延迟事件真正落地：

```c
// src/backend/commands/trigger.c:5321-5331
	/*
	 * Run all the remaining triggers.  Loop until they are all gone, in case
	 * some trigger queues more for us to do.
	 */
	while (afterTriggerMarkEvents(events, NULL, false))
	{
		CommandId	firing_id = afterTriggers.firing_counter++;

		if (afterTriggerInvokeEvents(events, firing_id, NULL, true))
			break;				/* all fired */
	}
```

### 实际触发：AfterTriggerExecute

事件被取出后，真正执行落在 `AfterTriggerExecute()`：

```c
// src/backend/commands/trigger.c:4341-4351
static void
AfterTriggerExecute(EState *estate,
					AfterTriggerEvent event,
					ResultRelInfo *relInfo,
					ResultRelInfo *src_relInfo,
					ResultRelInfo *dst_relInfo,
					TriggerDesc *trigdesc,
					FmgrInfo *finfo, Instrumentation *instr,
					MemoryContext per_tuple_context,
					TupleTableSlot *trig_tuple_slot1,
					TupleTableSlot *trig_tuple_slot2)
```

它和 BEFORE 路径有个关键差别：**触发器可能在事件排队之后被 DROP 掉了**。
所以它要在 `trigdesc` 里重新按 OID 找一遍，找不到就静默返回：

```c
// src/backend/commands/trigger.c:4366-4382
	/*
	 * Locate trigger in trigdesc.  It might not be present, and in fact the
	 * trigdesc could be NULL, if the trigger was dropped since the event was
	 * queued.  In that case, silently do nothing.
	 */
	if (trigdesc == NULL)
		return;
	for (tgindx = 0; tgindx < trigdesc->numtriggers; tgindx++)
	{
		if (trigdesc->triggers[tgindx].tgoid == tgoid)
		{
			LocTriggerData.tg_trigger = &(trigdesc->triggers[tgindx]);
			break;
		}
	}
	if (LocTriggerData.tg_trigger == NULL)
		return;
```

调用触发器时还有一个容易被忽略的细节：**切换回触发器排队时的角色**。

```c
// src/backend/commands/trigger.c:4564-4581
	GetUserIdAndSecContext(&save_rolid, &save_sec_context);
	if (save_rolid != evtshared->ats_rolid)
		SetUserIdAndSecContext(evtshared->ats_rolid,
							   save_sec_context | SECURITY_LOCAL_USERID_CHANGE);

	/*
	 * Call the trigger and throw away any possibly returned updated tuple.
	 * (Don't let ExecCallTriggerFunc measure EXPLAIN time.)
	 */
	rettuple = ExecCallTriggerFunc(&LocTriggerData,
								   tgindx,
								   finfo,
								   NULL,
								   per_tuple_context);
	if (rettuple != NULL &&
		rettuple != LocTriggerData.tg_trigtuple &&
		rettuple != LocTriggerData.tg_newtuple)
		heap_freetuple(rettuple);
```

AFTER 触发器的返回值被**直接丢弃** —— 因为此时数据已经落盘了，再改没有意义。
这从代码上确认了「AFTER 触发器不能改写数据」这条规则。

## 约束触发器：外键是怎么实现的

延迟触发器最常见的实际来源是外键约束。PG 把外键的检查实现成一组内部触发器，
名字固定为 `RI_ConstraintTrigger_a_<oid>` / `RI_ConstraintTrigger_c_<oid>`：

```c
// src/backend/commands/tablecmds.c:14508-14529
static void
createForeignKeyActionTriggers(Oid myRelOid, Oid refRelOid, Constraint *fkconstraint,
							   Oid constraintOid, Oid indexOid,
							   Oid parentDelTrigger, Oid parentUpdTrigger,
							   Oid *deleteTrigOid, Oid *updateTrigOid)
{
	CreateTrigStmt *fk_trigger;
	ObjectAddress trigAddress;

	/*
	 * Build and execute a CREATE CONSTRAINT TRIGGER statement for the ON
	 * DELETE action on the referenced table.
	 */
	fk_trigger = makeNode(CreateTrigStmt);
	fk_trigger->replace = false;
	fk_trigger->isconstraint = true;
	fk_trigger->trigname = "RI_ConstraintTrigger_a";
	fk_trigger->relation = NULL;
	fk_trigger->args = NIL;
	fk_trigger->row = true;
	fk_trigger->timing = TRIGGER_TYPE_AFTER;
	fk_trigger->events = TRIGGER_TYPE_DELETE;
```

对应函数是 `RI_FKey_noaction_del`、`RI_FKey_cascade_del`、`RI_FKey_setnull_del` 等系统函数。
`DEFERRABLE` 的外键会在这里置 `fk_trigger->deferrable` / `initdeferred`，最终落到
`pg_trigger.tgdeferrable` / `tginitdeferred` 两列上。

在 `pg_trigger` 里可以直接看到它们：

```sql
SELECT t.tgname, t.tgdeferrable, t.tginitdeferred,
       p.proname
FROM pg_trigger t
JOIN pg_proc p ON p.oid = t.tgfoid
WHERE NOT t.tgisinternal AND t.tgconstraint <> 0;
```

## INSTEAD OF 触发器在视图上的特殊处理

视图默认不可写，但有两种例外：视图满足「自动可更新」条件，或者视图上挂了 INSTEAD OF 触发器。

改写器在决定「这个视图能不能直接改」时会查触发器标志位：

```c
// src/backend/rewrite/rewriteHandler.c:2587-2605
bool
view_has_instead_trigger(Relation view, CmdType event, List *mergeActionList)
{
	TriggerDesc *trigDesc = view->trigdesc;

	switch (event)
	{
		case CMD_INSERT:
			if (trigDesc && trigDesc->trig_insert_instead_row)
				return true;
			break;
		case CMD_UPDATE:
			if (trigDesc && trigDesc->trig_update_instead_row)
				return true;
			break;
		case CMD_DELETE:
			if (trigDesc && trigDesc->trig_delete_instead_row)
				return true;
			break;
```

注意函数注释里的一个非显然点：**这是「不是错误条件」的检查**，所以它返回 `false` 而不是报错。
报「视图不可更新」是别处的事。

真正执行 INSTEAD OF 触发器时，执行器走的是 `ExecIRInsertTriggers()` 这条独立路径。
`ExecInsert()` 里能看到分支：

```c
// src/backend/executor/nodeModifyTable.c:914-920
	/* INSTEAD OF ROW INSERT Triggers */
	if (resultRelInfo->ri_TrigDesc &&
		resultRelInfo->ri_TrigDesc->trig_insert_instead_row)
	{
		if (!ExecIRInsertTriggers(estate, resultRelInfo, slot))
			return NULL;		/* "do nothing" */
	}
```

`ExecIRInsertTriggers()` 内部和 BEFORE ROW 版本几乎一样，唯一的差别是 `tg_event` 里的
`TRIGGER_EVENT_INSTEAD` 而不是 `TRIGGER_EVENT_BEFORE`：

```c
// src/backend/commands/trigger.c:2594-2605
	LocTriggerData.tg_event = TRIGGER_EVENT_INSERT |
		TRIGGER_EVENT_ROW |
		TRIGGER_EVENT_INSTEAD;
	LocTriggerData.tg_relation = relinfo->ri_RelationDesc;
	for (i = 0; i < trigdesc->numtriggers; i++)
	{
		Trigger    *trigger = &trigdesc->triggers[i];
		HeapTuple	oldtuple;

		if (!TRIGGER_TYPE_MATCHES(trigger->tgtype,
								  TRIGGER_TYPE_ROW,
								  TRIGGER_TYPE_INSTEAD,
```

对于 UPDATE/DELETE 走视图的场景，改写器还要额外把视图展开成源表数据，
并塞一个 resjunk 的 whole-row Var 好让触发器拿到 OLD 值：

```c
// src/backend/rewrite/rewriteHandler.c:1818-1828
			/*
			 * To allow the executor to compute the original view row to pass
			 * to the INSTEAD OF trigger, we add a resjunk whole-row Var
			 * referencing the original RTE.  This will later get expanded
			 * into a RowExpr computing all the OLD values of the view row.
			 */
			var = makeWholeRowVar(rte, rt_index, 0, false);
			tle = makeTargetEntry((Expr *) var,
								 list_length(parsetree->targetList) + 1,
								 pstrdup("wholerow"),
								 true);
```

这就是为什么 INSTEAD OF 触发器**只支持 FOR EACH ROW**、**不能带 WHEN 条件**、
**不能限定列列表** —— 视图行在改写阶段就被打散了，没有「一行」的概念可以让语句级触发器去数。

## 取舍与代价：什么时候用触发器，什么时候别用

| 需求 | 推荐做法 | 代价对比 |
| --- | --- | --- |
| 单表列值约束 | `CHECK` 约束 | CHECK 由 PG 内核直接求值，无函数调用开销；触发器要走 fmgr 调用 |
| 跨表引用完整性 | 外键约束 | 外键是内部约束触发器，同样走 AFTER 队列，但由 C 函数实现，比 PL/pgSQL 触发器快得多 |
| 跨表业务规则、审计 | 触发器 | 通用但每行都有函数调用 + 内存上下文切换开销 |
| 批量写入时维护汇总值 | 不用触发器，改用语句级 AFTER 或物化视图 | 行级触发器在 `INSERT ... SELECT` 大批量场景下是 O(行数) 次 fmgr 调用 |

**相比之下**，用 PL/pgSQL 写行级 BEFORE 触发器来做「补默认值」是最常见的性能陷阱：
每行都要切换一次内存上下文、构造一次 `TriggerData`、调用一次 PL/pgSQL 解释器。
如果只是为了默认值，直接在 DDL 里写 `DEFAULT` 表达式，让 PG 在 `ExecComputeStoredGenerated`
那条路径上算，代价低得多。

另一个取舍是 **AFTER vs BEFORE**：
AFTER 触发器走队列，队列本身有内存开销（每个事件一个 chunk 里的 `AfterTriggerEventData`），
但 AFTER 触发器能看到语句的最终状态；BEFORE 触发器立即执行、开销小，但看不到最终状态。
如果逻辑既需要改数据又需要看到最终状态，只能拆成两个触发器。

## 坑与校验

**坑 1：BEFORE 触发器返回 NULL 是不报错，但行被静默丢弃。**
调试时容易误以为是数据没提交上来。验证方法是在触发器里 `RAISE NOTICE` 打出计数。

**坑 2：`tgtype` 的 AFTER 是「缺省位」。**
直接读 `tgtype` 数值判断时机时，`TRIGGER_FOR_AFTER()` 宏是必需的，别自己写位运算。

**坑 3：延迟触发器在提交时才触发，报错信息会指向 COMMIT 而不是原来的 INSERT。**
这是延迟约束的固有行为，不是 bug。

**坑 4：触发器函数的返回值必须是 `trigger` 类型，且不能有声明参数。**
参数走 `TG_ARGV`。返回值写成 `void` 或 `boolean` 会在 `CREATE TRIGGER` 时报
`function ... must return type trigger`。

**坑 5：`session_replication_role` 会改变触发器是否触发。**
`TriggerEnabled()` 里按 `SessionReplicationRole` 判断 `tgenabled`：

```c
// src/backend/commands/trigger.c:3502-3514
	/* Check replication-role-dependent enable state */
	if (SessionReplicationRole == SESSION_REPLICATION_ROLE_REPLICA)
	{
		if (trigger->tgenabled == TRIGGER_FIRES_ON_ORIGIN ||
			trigger->tgenabled == TRIGGER_DISABLED)
			return false;
	}
	else						/* ORIGIN or LOCAL role */
	{
		if (trigger->tgenabled == TRIGGER_FIRES_ON_REPLICA ||
			trigger->tgenabled == TRIGGER_DISABLED)
			return false;
	}
```

用 `session_replication_role = replica` 做数据导入时，普通的 ORIGIN 触发器不会执行 ——
这是特性不是 bug，但要知道。

### 怎么确认触发器真的生效了

**看系统目录。** 这条查询能同时看到「挂在哪个表」「调用哪个函数」「什么时机什么级别」：

```sql
SELECT c.relname AS table_name,
       t.tgname,
       p.proname AS func,
       t.tgtype,
       t.tgenabled,
       t.tgdeferrable,
       t.tginitdeferred
FROM pg_trigger t
JOIN pg_class c ON c.oid = t.tgrelid
JOIN pg_proc p ON p.oid = t.tgfoid
WHERE NOT t.tgisinternal
ORDER BY c.relname, t.tgname;
```

`tgtype` 的值可以手工解码：位 0 是 ROW，位 1 是 BEFORE，位 2/3/4 分别是 INSERT/DELETE/UPDATE，
位 6 是 INSTEAD。比如 `tgtype = 18` 是「BEFORE + INSERT + ROW」。

**看执行次数。** 语句级和行级的差别，直接用计数验证：

```sql
CREATE TABLE t_counter (id int, v text);
CREATE TABLE t_log (msg text);

CREATE FUNCTION log_ins() RETURNS trigger AS $$
BEGIN
  INSERT INTO t_log VALUES ('row ' || NEW.id);
  RETURN NEW;
END $$ LANGUAGE plpgsql;

CREATE TRIGGER trg_row BEFORE INSERT ON t_counter
  FOR EACH ROW EXECUTE FUNCTION log_ins();

CREATE TRIGGER trg_stmt AFTER INSERT ON t_counter
  FOR EACH STATEMENT EXECUTE FUNCTION log_ins();
```

不过 `t_log` 本身也会被 BEFORE/AFTER 触发器影响，验证时最好把日志表排除在触发器之外。
实际验证用下面这组更干净：

```sql
CREATE TABLE t_src (id serial PRIMARY KEY, v text);
CREATE TABLE t_dst (id int, v text);

CREATE FUNCTION copy_row() RETURNS trigger AS $$
BEGIN
  INSERT INTO t_dst VALUES (NEW.id, NEW.v);
  RETURN NULL;
END $$ LANGUAGE plpgsql;

CREATE TRIGGER trg_copy AFTER INSERT ON t_src
  FOR EACH ROW EXECUTE FUNCTION copy_row();

INSERT INTO t_src (v) SELECT 'x' FROM generate_series(1, 20);

SELECT count(*) FROM t_dst;   -- 期望 20
```

**看延迟触发器的实际触发点。** 延迟触发器在 COMMIT 时触发，所以要观察事务边界：

```sql
CREATE TABLE t_def (id int PRIMARY KEY);
CREATE TABLE t_ref (id int REFERENCES t_def(id) DEFERRABLE INITIALLY DEFERRED);

BEGIN;
INSERT INTO t_ref VALUES (1);   -- 此刻不报错，FK 检查还没做
INSERT INTO t_def VALUES (1);   -- 补上被引用行
COMMIT;                          -- 此刻才真正检查，通过
```

把上面的 `COMMIT` 换成 `ROLLBACK`，或者删掉 `INSERT INTO t_def` 那一行再 `COMMIT`，
就会在 COMMIT 处报外键违约错误 —— 错误出现在提交点，正是延迟约束的标志。

**用 `EXPLAIN ANALYZE` 看触发器耗时。**
触发器的开销会计入 `Trigger Timing` 节点：

```sql
EXPLAIN (ANALYZE, TIMING ON) INSERT INTO t_src (v) VALUES ('y');
```

## 小结

- 数据模型上，触发器是 `pg_trigger` 的一行，通过 `tgfoid` 指向 `pg_proc` 里的函数；
  `tgtype` 一个 `int16` 编码了级别、时刻、事件三类信息。
- 执行路径分三条：BEFORE ROW 立即执行且能改数据，AFTER ROW 立即排队但改不了数据，
  AFTER STATEMENT 每语句一次。INSTEAD OF 是视图专用的第四条路。
- AFTER 触发器的事件队列由 `AfterTriggerBeginQuery()` / `AfterTriggerEndQuery()` 驱动，
  延迟约束触发器的事件被转移到全局 `afterTriggers.events` 列表，在提交期由
  `AfterTriggerFireDeferred()` 触发。
- 真正的调用点是 `ExecCallTriggerFunc()`，它缓存 fmgr 查找、切 per-tuple 内存上下文、
  通过 `fcinfo->context` 传 `TriggerData`，并拒绝 `isnull` 返回。
- 取舍上，行级触发器是 O(行数) 次 fmgr 调用，能用 `CHECK`、外键或 `DEFAULT` 表达的就别写触发器。
- 验证上，`pg_trigger` join `pg_proc` 能看清触发器全貌，`EXPLAIN ANALYZE` 能看到实际耗时，
  延迟触发器是否生效看错误是否出现在 COMMIT 点。

### 源码入口

| 想看什么 | 文件与行号 |
| --- | --- |
| 触发器创建与类型校验 | `src/backend/commands/trigger.c:CreateTrigger` |
| 触发函数调用点 | `src/backend/commands/trigger.c:ExecCallTriggerFunc` |
| AFTER 事件队列执行 | `src/backend/commands/trigger.c:AfterTriggerExecute` |
| 查询级触发器收口 | `src/backend/commands/trigger.c:AfterTriggerEndQuery` |
| 提交期延迟触发 | `src/backend/commands/trigger.c:AfterTriggerFireDeferred` |
| `pg_trigger` 表定义 | `src/include/catalog/pg_trigger.h:CATALOG` |
| `TriggerData` 结构 | `src/include/commands/trigger.h:TriggerData` |
| `TriggerDesc` 标志位 | `src/include/utils/reltrigger.h:TriggerDesc` |
| 视图 INSTEAD OF 判定 | `src/backend/rewrite/rewriteHandler.c:view_has_instead_trigger` |
| 外键内部触发器 | `src/backend/commands/tablecmds.c:createForeignKeyActionTriggers` |
