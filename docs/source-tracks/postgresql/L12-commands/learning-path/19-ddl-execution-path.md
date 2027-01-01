---
description: "一条 CREATE TABLE 从 SQL 文本到落盘的完整路径：命令怎么分派、目录怎么改、文件怎么改、事务与 WAL 怎么把三者绑在一起。锚定 REL_18_7 源码。"
tldr: "DDL 在源码里是查询的一个分支：解析树被一个 switch 按节点类型分派到各自的实现函数。系统目录的改动与数据文件的改动都发生在同一个事务里，由 WAL 与提交记录绑成一体。"
difficulty: 3
---

# DDL 的全链路：从命令分派到落盘

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。DDL 的命令分派链、PG 18 的 DDL 节点化、目录改动三原语、ALTER TABLE 三阶段与十三个 pass、缺失值优化、pg_depend 级联删除、WAL 与提交边界、扩展的两个挂钩。源码锚定 REL_18_7（`/work/ai/cwork/postgres-rel18_7`） | 2026-12-11 |

> 这一章是「PostgreSQL 源码内核」L12 阶段的主线章。前面的章讲的是数据怎么被读
> ——查询执行全景、优化器、系统目录的缓存；这一章讲的是**结构怎么被改**。
>
> 先把一个常见误解摆平：**DDL 在 PostgreSQL 里不是一条独立的执行路径**。
> 它的 SQL 文本照样走解析、照样走语法分析，只是分析结果不会被优化器接手，
> 而是被一个 `switch` 按节点类型分派到各自的实现函数。理解这一点，后面的
> 分派、目录、文件三层就都串得起来了。
>
> 读完这一章，你应该能回答：一条 `CREATE TABLE` 从 SQL 文本到磁盘文件，
> 中间经过了哪些函数？系统目录的改动与数据文件的改动谁先谁后？`DROP TABLE`
> 为什么会把索引和序列一并带走？`ADD COLUMN ... DEFAULT` 为什么从 PG 11 起
> 不再重写整张表？以及——为什么 `CREATE INDEX CONCURRENTLY` 不能写在事务块里。
>
> 配套源码：REL_18_7（`/work/ai/cwork/postgres-rel18_7`）。行号一律以这棵树为准。

## 1 一条 CREATE TABLE 的六站全景

把整条链先摊开，后面每节回头填细节。六个站点如下：

| 站点 | 干了什么 | 入口函数 | 源码位置 |
| --- | --- | --- | --- |
| 一 · 解析 | SQL 文本 → 语法树 → 语法分析后的 `Query` | `pg_analyze_and_rewrite_*` | `src/backend/parser/analyze.c` |
| 二 · 分派 | 按节点类型把命令送进实现函数 | `ProcessUtility` | `src/backend/tcop/utility.c:ProcessUtility` |
| 三 · 目录 | 写 `pg_class` / `pg_attribute` / `pg_type` | `DefineRelation` | `src/backend/commands/tablecmds.c:DefineRelation` |
| 四 · 文件 | 建关系文件、索引文件、TOAST 表 | `heap_create_with_catalog` | `src/backend/catalog/heap.c:heap_create_with_catalog` |
| 五 · 依赖 | 记 `pg_depend`、记归属、级联删除 | `recordDependencyOn` | `src/backend/catalog/pg_depend.c:recordDependencyOn` |
| 六 · 提交 | WAL、锁释放、失效广播、待删文件清理 | `CommitTransaction` | `src/backend/access/transam/xact.c:CommitTransaction` |

整体形状：

```mermaid
flowchart TD
    A["SQL 文本<br/>CREATE TABLE t (id int)"] --> B["语法分析<br/>Query.utilityStmt = CreateStmt"]
    B --> C["PortalRun<br/>src/backend/tcop/pquery.c:689"]
    C --> D["PortalRunUtility<br/>src/backend/tcop/pquery.c:1126"]
    D --> E["ProcessUtility<br/>src/backend/tcop/utility.c:499"]
    E --> F{"ProcessUtility_hook?"}
    F -- 装了 --> G["扩展先插手"]
    G --> H["standard_ProcessUtility"]
    F -- 没装 --> H
    H --> I["switch (nodeTag(parsetree))<br/>src/backend/tcop/utility.c:592"]
    I --> J["transformCreateStmt<br/>src/backend/tcop/utility.c:1143"]
    J --> K["DefineRelation<br/>src/backend/commands/tablecmds.c:778"]
    K --> L["heap_create_with_catalog<br/>src/backend/catalog/heap.c:1432"]
    L --> M["建文件 heap_create<br/>src/backend/catalog/heap.c:1624"]
    L --> N["写 pg_type / pg_class / pg_attribute"]
    L --> O["记 pg_depend 依赖"]
    K --> P["NewRelationCreateToastTable"]
    P --> Q["CommandCounterIncrement"]
    Q --> R["提交：CommitTransaction<br/>src/backend/access/transam/xact.c:2244"]
```

注意这条链上有**两个 CommandCounterIncrement 式的可见性推进点**：`transformCreateStmt`
之后目录行还没写，而 `DefineRelation` 内部每写一批目录行就要推进一次命令计数器，
否则同一个事务里的后续语句看不到刚写进去的行。目录快照与命令计数器的关系，
L08 那章讲得更细。

## 2 站点一：从 SQL 文本到解析树

`RawStmt` 是语法分析的产物外层包装，定义在
`src/include/nodes/parsenodes.h:RawStmt`：

```c
# src/include/nodes/parsenodes.h:2085-2093
typedef struct RawStmt
{
	pg_node_attr(no_query_jumble)

	NodeTag		type;
	Node	   *stmt;			/* raw parse tree */
	ParseLoc	stmt_location;	/* start location, or -1 if unknown */
	ParseLoc	stmt_len;		/* length in bytes; 0 means "rest of string" */
} RawStmt;
```

它里面那个 `stmt` 字段装的就是解析出来的节点。

**PG 18 有一个容易被旧资料带偏的变化：不再有 `UtilityStmt` 这个包装节点。**
在 REL_18_7 这棵树里，`grep -rn "UtilityStmt" src/ contrib/` 是空的，
`src/include/nodes/utility.h` 也不存在（`src/include/tcop/utility.h` 是另一回事，
它装的是 hook 与上下文枚举）。DDL 语句各自成为一个独立节点类型，直接住在
`src/include/nodes/parsenodes.h` 里：

| 语句 | 节点类型 | 位置 |
| --- | --- | --- |
| `CREATE TABLE` | `CreateStmt` | `src/include/nodes/parsenodes.h:CreateStmt` |
| `ALTER TABLE` | `AlterTableStmt` | `src/include/nodes/parsenodes.h:AlterTableStmt` |
| `CREATE FUNCTION` 等 | `DefineStmt` | `src/include/nodes/parsenodes.h:DefineStmt` |
| `DROP` | `DropStmt` | `src/include/nodes/parsenodes.h:DropStmt` |
| `CREATE INDEX` | `IndexStmt` | `src/include/nodes/parsenodes.h:IndexStmt` |
| `RENAME` | `RenameStmt` | `src/include/nodes/parsenodes.h:RenameStmt` |

`CreateStmt` 的结构本身：

```c
# src/include/nodes/parsenodes.h:2745-2762
typedef struct CreateStmt
{
	NodeTag		type;
	RangeVar   *relation;		/* relation to create */
	List	   *tableElts;		/* column definitions (list of ColumnDef) */
	List	   *inhRelations;	/* relations to inherit from (list of
								 * RangeVar) */
	PartitionBoundSpec *partbound;	/* FOR VALUES clause */
	PartitionSpec *partspec;	/* PARTITION BY clause */
	TypeName   *ofTypename;		/* OF typename */
	List	   *constraints;	/* constraints (list of Constraint nodes) */
	List	   *nnconstraints;	/* NOT NULL constraints (ditto) */
	List	   *options;		/* options from WITH clause */
	OnCommitAction oncommit;	/* what do we do at COMMIT? */
	char	   *tablespacename; /* table space to use, or NULL */
	char	   *accessMethod;	/* table access method */
	bool		if_not_exists;	/* just do nothing if it already exists? */
} CreateStmt;
```

而「这条语句是个 utility 命令」这个信息，落在两个普通 `Node *` 字段上：
`Query.utilityStmt`（`src/include/nodes/parsenodes.h:utilityStmt`，注释写着
「non-null if commandType == CMD_UTILITY」）与
`PlannedStmt.utilityStmt`（`src/include/nodes/plannodes.h:utilityStmt`）。

PG 17 及更早的版本里，这些字段装的是一个 `UtilityStmt` 包装节点，语句本体
藏在它的联合体成员里。PG 18 把这层壳拆掉了，于是分派代码从
「先剥壳、再看壳里的联合体标签」变成「直接看节点标签」——差别就在
`switch (nodeTag(parsetree))` 这一行上。

## 3 站点二：命令分派

分派从 Portal 开始。`PortalRun`（`src/backend/tcop/pquery.c:PortalRun`）按
`portal->strategy` 分流，utility 语句走 `PortalRunUtility`
（`src/backend/tcop/pquery.c:PortalRunUtility`），它最后调的就是 `ProcessUtility`：

```c
// src/backend/tcop/pquery.c:1157-1164
	ProcessUtility(pstmt,
				   portal->sourceText,
				   (portal->cplan != NULL), /* protect tree if in plancache */
				   isTopLevel ? PROCESS_UTILITY_TOPLEVEL : PROCESS_UTILITY_QUERY,
				   portal->portalParams,
				   portal->queryEnv,
				   dest,
				   qc);
```

注意第三个实参 `(portal->cplan != NULL)`——语句来自计划缓存时要保护解析树，
不被后续的改写破坏。

分派的入口是 `ProcessUtility`，`src/backend/tcop/utility.c:ProcessUtility`：

```c
// src/backend/tcop/utility.c:499-526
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
	Assert(pstmt->commandType == CMD_UTILITY);
	Assert(queryString != NULL);	/* required as of 8.4 */
	Assert(qc == NULL || qc->commandTag == CMDTAG_UNKNOWN);

	/*
	 * We provide a function hook variable that lets loadable plugins get
	 * control when ProcessUtility is called.  Such a plugin would normally
	 * call standard_ProcessUtility().
	 */
	if (ProcessUtility_hook)
		(*ProcessUtility_hook) (pstmt, queryString, readOnlyTree,
								context, params, queryEnv,
								dest, qc);
	else
		standard_ProcessUtility(pstmt, queryString, readOnlyTree,
								context, params, queryEnv,
								dest, qc);
}
```

第一件事是给扩展留一个口子：`ProcessUtility_hook` 是一个全局函数指针
（`src/include/tcop/utility.h:ProcessUtility_hook`），装了它的扩展会先拿到控制权，
通常再调 `standard_ProcessUtility`。

`standard_ProcessUtility` 在 `src/backend/tcop/utility.c:standard_ProcessUtility`。它的骨架是三步：

1. 需要时复制解析树（只读树场景），然后取出 `parsetree = pstmt->utilityStmt;`
   （`src/backend/tcop/utility.c:standard_ProcessUtility`）；
2. 用 `ClassifyUtilityCommandAsReadOnly` 判定这条命令在只读事务、并行模式、
   恢复模式下是否被允许；
3. `switch (nodeTag(parsetree))` 按节点类型分派。

第 2 步的代码值得单独看一眼：

```c
// src/backend/tcop/utility.c:569-586
	if (readOnlyTree)
		pstmt = copyObject(pstmt);
	parsetree = pstmt->utilityStmt;

	/* Prohibit read/write commands in read-only states. */
	readonly_flags = ClassifyUtilityCommandAsReadOnly(parsetree);
	if (readonly_flags != COMMAND_IS_STRICTLY_READ_ONLY &&
		(XactReadOnly || IsInParallelMode()))
	{
		CommandTag	commandtag = CreateCommandTag(parsetree);

		if ((readonly_flags & COMMAND_OK_IN_READ_ONLY_TXN) == 0)
			PreventCommandIfReadOnly(GetCommandTagName(commandtag));
		if ((readonly_flags & COMMAND_OK_IN_PARALLEL_MODE) == 0)
			PreventCommandIfParallelMode(GetCommandTagName(commandtag));
		if ((readonly_flags & COMMAND_OK_IN_RECOVERY) == 0)
			PreventCommandDuringRecovery(GetCommandTagName(commandtag));
	}
```

这三道闸门是 DDL 的第一层边界。DDL 全部被归类成读写命令
（`src/backend/tcop/utility.c:CommandIsReadOnly` 的注释写得很直白：
「For now, treat all utility commands as read/write」），所以
`PreventCommandIfParallelMode`（`src/backend/tcop/utility.c:PreventCommandIfParallelMode`）会拦住
并行模式下的 DDL。

### 1 快路径与慢路径

不是所有 utility 命令都走 `ProcessUtilitySlow`（`src/backend/tcop/utility.c:ProcessUtilitySlow`）。
慢路径的存在只为事件触发器（event trigger）——需要「DDL 命令开始」与
「DDL 命令结束」两个时刻的事件触发器才有快路径之外的那套基础设施。
`src/backend/tcop/utility.c:standard_ProcessUtility` 上方那段注释解释了为什么这个划分不只是性能问题：
`START TRANSACTION` 这类命令不能触发事件触发器代码，因为事件触发器缓存的刷新
要求处在一个有效事务里。

慢路径的入口长这样：

```c
// src/backend/tcop/utility.c:1110-1136
	needCleanup = isCompleteQuery && EventTriggerBeginCompleteQuery();

	/* PG_TRY block is to ensure we call EventTriggerEndCompleteQuery */
	PG_TRY();
	{
		if (isCompleteQuery)
			EventTriggerDDLCommandStart(parsetree);

		switch (nodeTag(parsetree))
		{
				/*
				 * relation and attribute manipulation
				 */
			case T_CreateSchemaStmt:
				CreateSchemaCommand((CreateSchemaStmt *) parsetree,
									queryString,
									pstmt->stmt_location,
									pstmt->stmt_len);

				/*
				 * EventTriggerCollectSimpleCommand called by
				 * CreateSchemaCommand
				 */
				commandCollected = true;
				break;

			case T_CreateStmt:
```

`EventTriggerDDLCommandStart(parsetree)` 在 `src/backend/tcop/utility.c:ProcessUtilitySlow`，
之后才是 `switch (nodeTag(parsetree))`。

快路径的例子是 `DROP` 与 `RENAME`：先问一句「这个对象类型支持事件触发器吗」，
不支持就直接做，支持才转慢路径（`src/backend/tcop/utility.c:standard_ProcessUtility`）。

### 2 几个分支长什么样

`CREATE TABLE` 落在慢路径的 `T_CreateStmt` 分支：

```c
// src/backend/tcop/utility.c:1136-1174
			case T_CreateStmt:
			case T_CreateForeignTableStmt:
				{
					List	   *stmts;
					RangeVar   *table_rv = NULL;

					/* Run parse analysis ... */
					stmts = transformCreateStmt((CreateStmt *) parsetree,
												queryString);

					/*
					 * ... and do it.  We can't use foreach() because we may
					 * modify the list midway through, so pick off the
					 * elements one at a time, the hard way.
					 */
					while (stmts != NIL)
					{
						Node	   *stmt = (Node *) linitial(stmts);

						stmts = list_delete_first(stmts);

						if (IsA(stmt, CreateStmt))
						{
							CreateStmt *cstmt = (CreateStmt *) stmt;
							Datum		toast_options;
							const char *const validnsps[] = HEAP_RELOPT_NAMESPACES;

							/* Remember transformed RangeVar for LIKE */
							table_rv = cstmt->relation;

							/* Create the table itself */
							address = DefineRelation(cstmt,
													 RELKIND_RELATION,
													 InvalidOid, NULL,
													 queryString);
							EventTriggerCollectSimpleCommand(address,
															 secondaryObject,
															 stmt);

```

注意它做的第一件事是 `transformCreateStmt`（`src/backend/tcop/utility.c:ProcessUtilitySlow`）——
语法分析在这一步才真正做（把 `ColumnDef` 里的裸字符串变成类型 OID、
把表达式变成 `Node` 树）。所以 DDL 的「解析」与普通查询的「解析」是同一套
分析器，只是分析完之后走向不同。

`ALTER TABLE` 的分支在 `src/backend/tcop/utility.c:ProcessUtilitySlow`：

```c
// src/backend/tcop/utility.c:1271-1303
			case T_AlterTableStmt:
				{
					AlterTableStmt *atstmt = (AlterTableStmt *) parsetree;
					Oid			relid;
					LOCKMODE	lockmode;
					ListCell   *cell;

					/*
					 * Disallow ALTER TABLE .. DETACH CONCURRENTLY in a
					 * transaction block or function.  (Perhaps it could be
					 * allowed in a procedure, but don't hold your breath.)
					 */
					foreach(cell, atstmt->cmds)
					{
						AlterTableCmd *cmd = (AlterTableCmd *) lfirst(cell);

						/* Disallow DETACH CONCURRENTLY in a transaction block */
						if (cmd->subtype == AT_DetachPartition)
						{
							if (((PartitionCmd *) cmd->def)->concurrent)
								PreventInTransactionBlock(isTopLevel,
														  "ALTER TABLE ... DETACH CONCURRENTLY");
						}
					}

					/*
					 * Figure out lock mode, and acquire lock.  This also does
					 * basic permissions checks, so that we won't wait for a
					 * lock on (for example) a relation on which we have no
					 * permissions.
					 */
					lockmode = AlterTableGetLockLevel(atstmt->cmds);
					relid = AlterTableLookupRelation(atstmt, lockmode);
```

这里有两行值得记：`lockmode = AlterTableGetLockLevel(atstmt->cmds);` 与
`relid = AlterTableLookupRelation(atstmt, lockmode);`。锁级别是在动手改之前
统一算出来的，锁也在那时就拿到了——不是改到哪儿才锁到哪儿。

`CREATE INDEX` 的分支在 `src/backend/tcop/utility.c:ProcessUtilitySlow`：

```c
// src/backend/tcop/utility.c:1456-1466
			case T_IndexStmt:	/* CREATE INDEX */
				{
					IndexStmt  *stmt = (IndexStmt *) parsetree;
					Oid			relid;
					LOCKMODE	lockmode;
					int			nparts = -1;
					bool		is_alter_table;

					if (stmt->concurrent)
						PreventInTransactionBlock(isTopLevel,
												  "CREATE INDEX CONCURRENTLY");
```

`CONCURRENTLY` 的守卫就写在这里。后面 10 节再展开。

`DROP` 与 `RENAME` 在慢路径的末尾：

```c
// src/backend/tcop/utility.c:1774-1782
			case T_DropStmt:
				ExecDropStmt((DropStmt *) parsetree, isTopLevel);
				/* no commands stashed for DROP */
				commandCollected = true;
				break;

			case T_RenameStmt:
				address = ExecRenameStmt((RenameStmt *) parsetree);
				break;
```

`ExecDropStmt`（`src/backend/tcop/utility.c:ExecDropStmt`）再按对象类型分流：
关系类走 `RemoveRelations`（`src/backend/commands/tablecmds.c:RemoveRelations`），
其它对象走 `RemoveObjects`。

### 3 ALTER TABLE 的子命令会绕回来

`ALTER TABLE ... ADD CONSTRAINT ... USING INDEX` 这类命令会在处理过程中
生成新的 utility 命令。PG 为此准备了一条回跳路径：
`ProcessUtilityForAlterTable`（`src/backend/tcop/utility.c:ProcessUtilityForAlterTable`）。

```c
// src/backend/tcop/utility.c:1974-2005
void
ProcessUtilityForAlterTable(Node *stmt, AlterTableUtilityContext *context)
{
	PlannedStmt *wrapper;

	/*
	 * For event triggers, we must "close" the current complex-command set,
	 * and start a new one afterwards; this is needed to ensure the ordering
	 * of command events is consistent with the way they were executed.
	 */
	EventTriggerAlterTableEnd();

	/* Create a suitable wrapper */
	wrapper = makeNode(PlannedStmt);
	wrapper->commandType = CMD_UTILITY;
	wrapper->canSetTag = false;
	wrapper->utilityStmt = stmt;
	wrapper->stmt_location = context->pstmt->stmt_location;
	wrapper->stmt_len = context->pstmt->stmt_len;

	ProcessUtility(wrapper,
				   context->queryString,
				   false,
				   PROCESS_UTILITY_SUBCOMMAND,
				   context->params,
				   context->queryEnv,
				   None_Receiver,
				   NULL);

	EventTriggerAlterTableStart(context->pstmt->utilityStmt);
	EventTriggerAlterTableRelid(context->relid);
}
```

它造了一个新的 `PlannedStmt` 包装，把上下文标成
`PROCESS_UTILITY_SUBCOMMAND`，再走一遍 `ProcessUtility`。

## 4 DDL 节点化与读写支持

旧资料里常说「utility 命令需要 `ReadFuncs`/`WriteFuncs`，因为它们要被序列化」。
这句话在 PG 18 需要重新校准。

**先看事实**：PG 18 的节点支持代码是**自动生成**的。生成器
`src/backend/nodes/gen_node_support.pl` 的输入文件表在
`src/backend/nodes/gen_node_support.pl`，其中就有 `nodes/parsenodes.h`；
而「只生成 nodetag、不生成读写函数」的白名单在
`src/backend/nodes/gen_node_support.pl`，里面没有 `parsenodes.h`。
所以住在 `parsenodes.h` 里的节点类型会拿到完整的拷贝、比较、读、写支持：

```perl
// src/backend/nodes/gen_node_support.pl:917-936
foreach my $n (@node_types)
{
	next if elem $n, @abstract_types;
	next if elem $n, @nodetag_only;
	next if elem $n, @no_read_write;
	next if elem $n, @special_read_write;

	my $no_read = (elem $n, @no_read);

	# output format starts with upper case node type name
	my $N = uc $n;

	print $ofs "\t\t\tcase T_${n}:\n"
	  . "\t\t\t\t_out${n}(str, obj);\n"
	  . "\t\t\t\tbreak;\n";

	print $rfs "\tif (MATCH(\"$N\", "
	  . length($N) . "))\n"
	  . "\t\treturn (Node *) _read${n}();\n"
	  unless $no_read;
```

生成结果直接接进 `src/backend/nodes/readfuncs.c`（`#include "readfuncs.funcs.c"`）
与 `src/backend/nodes/outfuncs.c`（`#include "outfuncs.funcs.c"`）。

**怎么自己验**：把生成器跑一遍看产物即可。REL_18_7 上跑完，
`readfuncs.funcs.c` 里出现了 `_readCreateStmt`、`_readAlterTableStmt`、
`_readIndexStmt`、`_readDefineStmt`、`_readDropStmt`、`_readRenameStmt`，
`outfuncs.funcs.c` 里出现了 `_outCreateStmt`、`_outAlterTableStmt`。
也就是说：**PG 18 的 DDL 解析树能被写成字符串再读回来**。

那谁真的用这份能力？看 `src/backend/nodes/README` 写下的规矩：

```text
// src/backend/nodes/README:20-32
Node types typically have support for being copied by copyObject(),
compared by equal(), serialized by outNode(), and deserialized by
nodeRead().  For some classes of Nodes, not all of these support
functions are required; for example, executor state nodes don't
presently need any of them.  So far as the system is concerned,
output and read functions are only needed for node types that can
appear in parse trees stored in the catalogs, and for plan tree
nodes because those are serialized to be passed to parallel workers.
However, we provide output functions for some other node types as well,
because they are very handy for debugging.  Currently, such coverage
exists for raw parsetrees and most planner data structures.  However,
output coverage of raw parsetrees is incomplete: in particular, utility
statements are almost entirely unsupported.
```

这段说明有两层意思。第一层是**用途**：读写函数只为两类节点准备——
「存进系统目录的解析树」与「传给并行 worker 的计划树」。第二层是一句提醒：
「utility statements are almost entirely unsupported」。这句话写的是另一种
代码形态：那时 utility 语句集中安放在一处专门的头文件里，生成器对那批节点
只产出 nodetag。PG 18 把这些语句拆成 `parsenodes.h` 里的独立节点类型之后，
它就**过时**了——生成器今天给它们都补上了读写函数。源码里的注释没跟上，
这是一个值得记住的「文档落后于实现」的例子。

**结论**：在 PG 18 的核心里，DDL 解析树的序列化能力有了，但**没有核心路径
需要它**。三条常被提起的理由，逐条核一遍：

| 理由 | PG 18 的实际情况 | 证据 |
| --- | --- | --- |
| 并行 DDL | 并行模式直接禁止 DDL，不需要序列化 | `src/backend/tcop/utility.c:standard_ProcessUtility` |
| 逻辑复制 DDL | `pgoutput` 不解码 DDL，只发变更与消息 | `src/backend/replication/pgoutput/pgoutput.c:pgoutput_change` |
| 两阶段提交 | 2PC 状态文件里**没有查询文本** | `src/backend/access/transam/twophase.c` |

两阶段提交那条尤其值得展开，因为很多人以为 `PREPARE TRANSACTION` 会把
语句存下来以便崩溃后重放。实际的状态文件格式是：

```c
// src/backend/access/transam/twophase.c:956-970
/*
 * 2PC state file format:
 *
 *	1. TwoPhaseFileHeader
 *	2. TransactionId[] (subtransactions)
 *	3. RelFileLocator[] (files to be deleted at commit)
 *	4. RelFileLocator[] (files to be deleted at abort)
 *	5. SharedInvalidationMessage[] (inval messages to be sent at commit)
 *	6. TwoPhaseRecordOnDisk
 *	7. ...
 *	8. TwoPhaseRecordOnDisk (end sentinel, rmid == TWOPHASE_RM_END_ID)
 *	9. checksum (CRC-32C)
 *
 * Each segment except the final checksum is MAXALIGN'd.
 */
```

存的是事务号、要删的文件清单、要广播的失效消息，外加一段带校验和的
资源管理器记录。**没有查询文本**——崩溃之后这个预备事务要么提交、要么回滚，
但不会重跑那条 DDL。

真正会用到 DDL 解析树序列化能力的，是扩展层与工具层：把一条 DDL 写进
字符串再读回来，用于语句重写、审计、schema 迁移、跨版本比对。PG 18 把这层
能力补齐，等于把这件事从「扩展自己写 `ReadFuncs`」变成「直接用生成的那套」。

顺带说一句 PG 18 节点化带来的另一个副产品：`UtilityContainsQuery`
（`src/backend/tcop/utility.c:UtilityContainsQuery`）用来从一条 utility 语句里**挖出**内嵌的
查询。

```c
// src/backend/tcop/utility.c:2194-2222
Query *
UtilityContainsQuery(Node *parsetree)
{
	Query	   *qry;

	switch (nodeTag(parsetree))
	{
		case T_DeclareCursorStmt:
			qry = castNode(Query, ((DeclareCursorStmt *) parsetree)->query);
			if (qry->commandType == CMD_UTILITY)
				return UtilityContainsQuery(qry->utilityStmt);
			return qry;

		case T_ExplainStmt:
			qry = castNode(Query, ((ExplainStmt *) parsetree)->query);
			if (qry->commandType == CMD_UTILITY)
				return UtilityContainsQuery(qry->utilityStmt);
			return qry;

		case T_CreateTableAsStmt:
			qry = castNode(Query, ((CreateTableAsStmt *) parsetree)->query);
			if (qry->commandType == CMD_UTILITY)
				return UtilityContainsQuery(qry->utilityStmt);
			return qry;

		default:
			return NULL;
	}
}
```

`CREATE TABLE AS`、`EXPLAIN`、`DECLARE CURSOR` 都会把一条 `Query` 藏在
utility 节点里，这段代码负责一路钻到非 utility 的那个 `Query`。

## 5 站点三：目录改动

系统目录不是特殊存储——`pg_class`、`pg_attribute`、`pg_type` 都是普通表，
有自己的堆文件与 B-tree 索引。改它们用的是三个原语，都在
`src/backend/catalog/indexing.c`：

| 原语 | 位置 | 干什么 |
| --- | --- | --- |
| `CatalogTupleInsert` | `src/backend/catalog/indexing.c:CatalogTupleInsert` | 插入一行并同步所有索引 |
| `CatalogTupleUpdate` | `src/backend/catalog/indexing.c:CatalogTupleUpdate` | 按 TID 更新一行并同步索引 |
| `CatalogTupleDelete` | `src/backend/catalog/indexing.c:CatalogTupleDelete` | 删一行 |

插入：

```c
// src/backend/catalog/indexing.c:233-245
CatalogTupleInsert(Relation heapRel, HeapTuple tup)
{
	CatalogIndexState indstate;

	CatalogTupleCheckConstraints(heapRel, tup);

	indstate = CatalogOpenIndexes(heapRel);

	simple_heap_insert(heapRel, tup);

	CatalogIndexInsert(indstate, tup, TU_All);
	CatalogCloseIndexes(indstate);
}
```

四行做完三件事：查约束（`CatalogTupleCheckConstraints`）、打开目录表的
全部索引（`CatalogOpenIndexes`）、把元组塞进堆（`simple_heap_insert`），
最后 `CatalogIndexInsert` 同步索引。

更新：

```c
// src/backend/catalog/indexing.c:313-326
CatalogTupleUpdate(Relation heapRel, ItemPointer otid, HeapTuple tup)
{
	CatalogIndexState indstate;
	TU_UpdateIndexes updateIndexes = TU_All;

	CatalogTupleCheckConstraints(heapRel, tup);

	indstate = CatalogOpenIndexes(heapRel);

	simple_heap_update(heapRel, otid, tup, &updateIndexes);

	CatalogIndexInsert(indstate, tup, updateIndexes);
	CatalogCloseIndexes(indstate);
}
```

删除：

```c
// src/backend/catalog/indexing.c:365-368
CatalogTupleDelete(Relation heapRel, ItemPointer tid)
{
	simple_heap_delete(heapRel, tid);
}
```

删除之所以这么短，是因为**堆删除不需要索引动作**。索引项由后续的
`VACUUM` 清理——索引里那条指向已删元组的条目，在 VACUUM 跑到之前还留在那儿，
但没人会去用它。

索引同步在 `CatalogIndexInsert`（`src/backend/catalog/indexing.c:CatalogIndexInsert`），
其中有一处 HOT 短路：

```c
// src/backend/catalog/indexing.c:88-100
	/*
	 * HOT update does not require index inserts. But with asserts enabled we
	 * want to check that it'd be legal to currently insert into the
	 * table/index.
	 */
#ifndef USE_ASSERT_CHECKING
	if (HeapTupleIsHeapOnly(heapTuple) && !onlySummarized)
		return;
#endif

	/* When only updating summarized indexes, the tuple has to be HOT. */
	Assert((!onlySummarized) || HeapTupleIsHeapOnly(heapTuple));

```

HOT（heap-only tuple）行的索引项在主索引里是多余的，所以直接跳过。
目录表上本来不会产生 HOT 行，但这个分支是共享代码路径的一部分。

**要点**：改系统目录和改用户表走的是**同一套原语**。区别只在锁与顺序：
目录表上的写会触发全局失效广播（见 L08 那章），代价比用户表高得多。

## 6 目录改动与文件改动：谁先谁后

这是本章最容易被含糊过去的一点。`heap_create_with_catalog`
（`src/backend/catalog/heap.c:heap_create_with_catalog`）的内部顺序是：

1. **先建文件**：`heap_create`（`src/backend/catalog/heap.c:heap_create_with_catalog`）；
2. 再写 `pg_type` 行：`AddNewRelationType`；
3. 再写 `pg_class` 行：`AddNewRelationTuple`；
4. 再写 `pg_attribute` 行：`AddNewAttributeTuples`；
5. 再记依赖：`heap_create_with_catalog()`；
6. 最后触发创建后钩子：`InvokeObjectPostCreateHookArg`。

第一步的注释把「先建文件」的理由写得很直白：

```c
// src/backend/catalog/heap.c:1615-1640
	/*
	 * Create the relcache entry (mostly dummy at this point) and the physical
	 * disk file.  (If we fail further down, it's the smgr's responsibility to
	 * remove the disk file again.)
	 *
	 * NB: Note that passing create_storage = true is correct even for binary
	 * upgrade.  The storage we create here will be replaced later, but we
	 * need to have something on disk in the meanwhile.
	 */
	new_rel_desc = heap_create(relname,
							   relnamespace,
							   reltablespace,
							   relid,
							   relfilenumber,
							   accessmtd,
							   tupdesc,
							   relkind,
							   relpersistence,
							   shared_relation,
							   mapped_relation,
							   allow_system_table_mods,
							   &relfrozenxid,
							   &relminmxid,
							   true);

	Assert(relid == RelationGetRelid(new_rel_desc));
```

注意那句「If we fail further down, it's the smgr's responsibility to remove the disk file again.」
——**回滚时文件由 smgr 负责清理**，不是由 `heap_create_with_catalog` 自己撤销。
smgr 维护一份「待删文件清单」，事务提交或回滚的收尾阶段才真正处理
（`smgrDoPendingDeletes`，`src/backend/access/transam/xact.c:CommitTransaction`）。

第三、四步则是目录行：

```c
// src/backend/catalog/heap.c:1731-1767
	/*
	 * now create an entry in pg_class for the relation.
	 *
	 * NOTE: we could get a unique-index failure here, in case someone else is
	 * creating the same relation name in parallel but hadn't committed yet
	 * when we checked for a duplicate name above.
	 */
	AddNewRelationTuple(pg_class_desc,
						new_rel_desc,
						relid,
						new_type_oid,
						reloftypeid,
						ownerid,
						relkind,
						relfrozenxid,
						relminmxid,
						PointerGetDatum(relacl),
						reloptions);

	/*
	 * If the relation has versioned attributes, determine that version.
	 * During binary upgrade the versions have to come from the old cluster,
	 * so pg_dump supplies them per attribute ahead of the CREATE; stamp them
	 * into the descriptor instead.
	 */
	if (HasVersionedAttributes(new_rel_desc))
	{
		if (IsBinaryUpgrade)
			SetBinaryUpgradeAttributeVersions(new_rel_desc->rd_att, relname);
		else
			attversion = GetNextAttributeVersion();
	}

	/*
	 * now add tuples to pg_attribute for the attributes in our new relation.
	 */
	AddNewAttributeTuples(relid, new_rel_desc->rd_att, relkind, attversion);
```

依赖记录在第 5 步：

```c
// src/backend/catalog/heap.c:1784-1836
	if (relkind != RELKIND_COMPOSITE_TYPE &&
		relkind != RELKIND_TOASTVALUE &&
		!IsBootstrapProcessingMode())
	{
		ObjectAddress myself,
					referenced;
		ObjectAddresses *addrs;

		ObjectAddressSet(myself, RelationRelationId, relid);

		recordDependencyOnOwner(RelationRelationId, relid, ownerid);

		recordDependencyOnNewAcl(RelationRelationId, relid, 0, ownerid, relacl);

		recordDependencyOnCurrentExtension(&myself, false);

		addrs = new_object_addresses();

		ObjectAddressSet(referenced, NamespaceRelationId, relnamespace);
		add_exact_object_address(&referenced, addrs);

		if (reloftypeid)
		{
			ObjectAddressSet(referenced, TypeRelationId, reloftypeid);
			add_exact_object_address(&referenced, addrs);
		}

		/*
		 * Make a dependency link to force the relation to be deleted if its
		 * access method is.
		 *
		 * No need to add an explicit dependency for the toast table, as the
		 * main table depends on it.  Partitioned tables may not have an
		 * access method set.
		 */
		if ((RELKIND_HAS_TABLE_AM(relkind) && relkind != RELKIND_TOASTVALUE) ||
			(relkind == RELKIND_PARTITIONED_TABLE && OidIsValid(accessmtd)))
		{
			ObjectAddressSet(referenced, AccessMethodRelationId, accessmtd);
			add_exact_object_address(&referenced, addrs);
		}

		record_object_address_dependencies(&myself, addrs, DEPENDENCY_NORMAL);
		free_object_addresses(addrs);
	}

	/* Post creation hook for new relation */
	InvokeObjectPostCreateHookArg(RelationRelationId, relid, 0, is_internal);

	/*
	 * Store any supplied CHECK constraints and defaults.
	 *
	 * NB: this may do a CommandCounterIncrement and rebuild the relcache
```

于是时序是这样的：

```mermaid
sequenceDiagram
    participant T as 事务
    participant S as smgr
    participant H as heap_create_with_catalog
    participant C as pg_class / pg_attribute / pg_type
    participant D as pg_depend
    T->>H: DefineRelation
    H->>S: heap_create 建关系文件
    S-->>H: 文件已建（relfilenode 拿到）
    H->>C: 写 pg_type 行
    H->>C: 写 pg_class 行
    H->>C: 写 pg_attribute 行
    H->>D: 记归属/命名空间/类型依赖
    H->>H: InvokeObjectPostCreateHookArg
    Note over T,S: 若中途失败：<br/>目录行随事务回滚<br/>文件由 smgr 待删清单清理
    Note over T,S: 若事务回滚：<br/>smgrDoPendingDeletes 删掉文件<br/>目录行由 MVCC 回滚
```

**为什么先建文件？** 两个理由。其一，文件的存在是后续一切的前提——`pg_class`
行里记着 `relfilenode`，没有文件这个行就是假的。其二，**建文件比写目录行更容易失败**
（磁盘满、权限不对、表空间不存在），先做难的那一步，早失败。

回滚时两边的清理机制是不同的，这点值得记牢：

| 改动 | 回滚时谁负责 |
| --- | --- |
| `pg_class` / `pg_attribute` / `pg_type` 行 | MVCC：事务回滚，这些行对别人不可见 |
| 关系文件、索引文件 | smgr：待删清单在事务收尾时删掉 |
| `pg_depend` 行 | MVCC，同目录行 |

所以「CREATE TABLE 回滚了，但磁盘上还留着文件」这种状态不会持久存在——
文件清理是事务收尾的一部分。前提是**事务正常收尾**：如果进程在事务中途
被 `SIGKILL`，文件会残留，这是崩溃恢复里 `smgr` 负责清理的场景。

## 7 ALTER TABLE 的三阶段

`ALTER TABLE` 比 `CREATE TABLE` 复杂得多，因为它要处理「一堆子命令可能互相
影响」的情况。PG 的做法是分成三个阶段，调度函数是 `ATController`
（`src/backend/commands/tablecmds.c:ATController`）：

```c
// src/backend/commands/tablecmds.c:4892-4915
ATController(AlterTableStmt *parsetree,
			 Relation rel, List *cmds, bool recurse, LOCKMODE lockmode,
			 AlterTableUtilityContext *context)
{
	List	   *wqueue = NIL;
	ListCell   *lcmd;

	/* Phase 1: preliminary examination of commands, create work queue */
	foreach(lcmd, cmds)
	{
		AlterTableCmd *cmd = (AlterTableCmd *) lfirst(lcmd);

		ATPrepCmd(&wqueue, rel, cmd, recurse, false, lockmode, context);
	}

	/* Close the relation, but keep lock until commit */
	relation_close(rel, NoLock);

	/* Phase 2: update system catalogs */
	ATRewriteCatalogs(&wqueue, lockmode, context);

	/* Phase 3: scan/rewrite tables as needed, and run afterStmts */
	ATRewriteTables(parsetree, &wqueue, lockmode, context);
}
```

三个阶段分别是：

| 阶段 | 函数 | 干什么 |
| --- | --- | --- |
| 一 · 考察 | `ATPrepCmd`（`src/backend/commands/tablecmds.c:ATPrepCmd`） | 检查命令、算锁级别、做权限检查、排工作队列 |
| 二 · 改目录 | `ATRewriteCatalogs`（`src/backend/commands/tablecmds.c:ATRewriteCatalogs`） | 分多趟改系统目录 |
| 三 · 改数据 | `ATRewriteTables`（`src/backend/commands/tablecmds.c:ATRewriteTables`） | 需要时重写整张表 |

阶段二为什么要分多趟？因为子命令之间有依赖：`ALTER COLUMN TYPE` 改了列类型，
那么引用该列的外键约束就得重建，而重建外键属于「加约束」那一趟。
`AlterTablePass` 枚举了这十三趟：

```c
// src/backend/commands/tablecmds.c:151-169
typedef enum AlterTablePass
{
	AT_PASS_UNSET = -1,			/* UNSET will cause ERROR */
	AT_PASS_DROP,				/* DROP (all flavors) */
	AT_PASS_ALTER_TYPE,			/* ALTER COLUMN TYPE */
	AT_PASS_ADD_COL,			/* ADD COLUMN */
	AT_PASS_SET_EXPRESSION,		/* ALTER SET EXPRESSION */
	AT_PASS_OLD_INDEX,			/* re-add existing indexes */
	AT_PASS_OLD_CONSTR,			/* re-add existing constraints */
	/* We could support a RENAME COLUMN pass here, but not currently used */
	AT_PASS_ADD_CONSTR,			/* ADD constraints (initial examination) */
	AT_PASS_COL_ATTRS,			/* set column attributes, eg NOT NULL */
	AT_PASS_ADD_INDEXCONSTR,	/* ADD index-based constraints */
	AT_PASS_ADD_INDEX,			/* ADD indexes */
	AT_PASS_ADD_OTHERCONSTR,	/* ADD other constraints, defaults */
	AT_PASS_MISC,				/* other stuff */
} AlterTablePass;

#define AT_NUM_PASSES			(AT_PASS_MISC + 1)
```

注意枚举里每一项后面那段注释——`AT_PASS_DROP` 在最前，`AT_PASS_MISC` 在最后。
**工作只能往后传播**，不能往前：`ATRewriteCatalogs` 的主循环
（`src/backend/commands/tablecmds.c:ATRewriteCatalogs`）就是一个从 0 到 `AT_NUM_PASSES` 的
for 循环，每一趟遍历所有待改的表。

阶段一排出来的队列存在 `AlteredTableInfo` 里（`src/backend/commands/tablecmds.c:AlteredTableInfo`）。
这个结构体是理解 ALTER TABLE 的钥匙：

| 字段 | 含义 |
| --- | --- |
| `subcmds[AT_NUM_PASSES]` | 每趟各有哪些子命令要执行 |
| `newvals` | 新列的默认值（`NewColumnValue` 列表） |
| `constraints` | 待验证的约束 |
| `afterStmts` | 阶段三结束时要执行的 utility 命令 |
| `verify_new_notnull` | 需要复核 NOT NULL 约束 |
| `rewrite` | 是否需要重写数据，以及为什么 |
| `changedConstraintOids` | 类型改了之后要重建的约束与索引 |

`rewrite` 这个字段是 9 节与 10 节的共同主角。

## 8 锁：ALTER TABLE 拿什么锁

锁级别在 `AlterTableGetLockLevel`（`src/backend/commands/tablecmds.c:AlterTableGetLockLevel`）里
统一算出：

```c
// src/backend/commands/tablecmds.c:4630-4654
AlterTableGetLockLevel(List *cmds)
{
	/*
	 * This only works if we read catalog tables using MVCC snapshots.
	 */
	ListCell   *lcmd;
	LOCKMODE	lockmode = ShareUpdateExclusiveLock;

	foreach(lcmd, cmds)
	{
		AlterTableCmd *cmd = (AlterTableCmd *) lfirst(lcmd);
		LOCKMODE	cmd_lockmode = AccessExclusiveLock; /* default for compiler */

		switch (cmd->subtype)
		{
				/*
				 * These subcommands rewrite the heap, so require full locks.
				 */
			case AT_AddColumn:	/* may rewrite heap, in some cases and visible
								 * to SELECT */
			case AT_SetAccessMethod:	/* must rewrite heap */
			case AT_SetTableSpace:	/* must rewrite heap */
			case AT_AlterColumnType:	/* must rewrite heap */
				cmd_lockmode = AccessExclusiveLock;
				break;
```

函数的初值是 `ShareUpdateExclusiveLock`（`src/backend/commands/tablecmds.c:AlterTableGetLockLevel`），
然后逐个子命令往上抬。抬到 `AccessExclusiveLock` 的有这几类：

| 子命令 | 锁 | 源码注释给的理由 |
| --- | --- | --- |
| `AT_AddColumn` | `AccessExclusiveLock` | 可能重写堆，且对 SELECT 可见 |
| `AT_SetAccessMethod` | `AccessExclusiveLock` | 必须重写堆 |
| `AT_SetTableSpace` | `AccessExclusiveLock` | 必须重写堆 |
| `AT_AlterColumnType` | `AccessExclusiveLock` | 必须重写堆 |
| `AT_SetStorage` | `AccessExclusiveLock` | 可能要加 TOAST 表 |
| `AT_DropConstraint` | `AccessExclusiveLock` | 会影响按约束优化过的 SELECT |
| `AT_DropColumn` | `AccessExclusiveLock` | 对 SELECT 可见 |
| `AT_AddColumnToView` | `AccessExclusiveLock` | 同上 |

**这里有一条容易被忽略的因果**：`AT_AddColumn` 也拿 `AccessExclusiveLock`，
不是因为它总要重写，而是因为「加列后重写」这个可能性存在，PG 选择按最坏
情况拿锁。表上注释写的是「may rewrite heap, in some cases and visible to SELECT」
——两个理由各占一半。

代价是实打实的：`ALTER TABLE ADD COLUMN` 会阻塞该表上的所有读。
PG 11 之后新增列常常不重写（9 节），但**锁还是要拿**。所以「加列不重写了」
不等于「加列变便宜了」。

锁的粒度提醒：`AccessExclusiveLock` 加在**关系**上，不是加在列上。
一张宽表加一列，锁的是整张表。

## 9 ADD COLUMN ... DEFAULT 为什么不再重写表

PG 11 之前，`ALTER TABLE ... ADD COLUMN ... DEFAULT` 会**重写整张表**，
把默认值一行行填进去。这在生产上是个大坑：一张一亿行的表加一列要重写一亿行。

PG 11 引入了**缺失值（missing value）** 机制。核心思路：默认值是一个**常量
表达式**，那就把它算出来存进系统目录，查询时在读元组的过程中「虚拟地」
补上，不碰数据文件。

`pg_attribute` 里为此加了两个字段：`atthasmissing`（`src/include/catalog/pg_attribute.h:CATALOG`）
与 `attmissingval`。

判定逻辑在 `ATExecAddColumn`（`src/backend/commands/tablecmds.c:ATExecAddColumn`）里：

```c
// src/backend/commands/tablecmds.c:8126-8170
			/*
			 * Attempt to skip a complete table rewrite by storing the
			 * specified DEFAULT value outside of the heap.  This is only
			 * allowed for plain relations and non-generated columns, and the
			 * default expression can't be volatile (stable is OK).  Note that
			 * contain_volatile_functions deems CoerceToDomain immutable, but
			 * here we consider that coercion to a domain with constraints is
			 * volatile; else it might fail even when the table is empty.
			 */
			if (rel->rd_rel->relkind == RELKIND_RELATION &&
				!colDef->generated &&
				!has_domain_constraints &&
				!contain_volatile_functions((Node *) defval))
			{
				EState	   *estate;
				ExprState  *exprState;
				Datum		missingval;
				bool		missingIsNull;

				/* Evaluate the default expression */
				estate = CreateExecutorState();
				exprState = ExecPrepareExpr(defval, estate);
				missingval = ExecEvalExpr(exprState,
										  GetPerTupleExprContext(estate),
										  &missingIsNull);
				/* If it turns out NULL, nothing to do; else store it */
				if (!missingIsNull)
				{
					StoreAttrMissingVal(rel, attribute->attnum, missingval);
					/* Make the additional catalog change visible */
					CommandCounterIncrement();
					has_missing = true;
				}
				FreeExecutorState(estate);
			}
			else
			{
				/*
				 * Failed to use missing mode.  We have to do a table rewrite
				 * to install the value --- unless it's a virtual generated
				 * column.
				 */
				if (colDef->generated != ATTRIBUTE_GENERATED_VIRTUAL)
					tab->rewrite |= AT_REWRITE_DEFAULT_VAL;
			}
```

读法如下：

- 只有**普通表**（`RELKIND_RELATION`）、**非生成列**、**没有域约束**、
  且默认值表达式**不含易变函数**，才走缺失值这条路；
- 否则落到 `else` 分支，`tab->rewrite |= AT_REWRITE_DEFAULT_VAL`，
  阶段三会去重写表。注释里那句「contain_volatile_functions deems CoerceToDomain
  immutable, but here we consider that coercion to a domain with constraints is
  volatile」是个细节：`now()` 这类易变默认值不能预计算，所以带这类默认值的
  加列**仍然重写**。

注意条件里的 `!contain_volatile_functions`——**默认值是 `now()` 时，
PG 依然重写整张表**。这是实践中容易踩的一脚。

缺失值写进目录的动作在 `StoreAttrMissingVal`
（`src/backend/catalog/heap.c:StoreAttrMissingVal`）：

```c
// src/backend/catalog/heap.c:2378-2424
StoreAttrMissingVal(Relation rel, AttrNumber attnum, Datum missingval)
{
	Datum		valuesAtt[Natts_pg_attribute] = {0};
	bool		nullsAtt[Natts_pg_attribute] = {0};
	bool		replacesAtt[Natts_pg_attribute] = {0};
	Relation	attrrel;
	Form_pg_attribute attStruct;
	HeapTuple	atttup,
				newtup;

	/* This is only supported for plain tables */
	Assert(rel->rd_rel->relkind == RELKIND_RELATION);

	/* Fetch the pg_attribute row */
	attrrel = table_open(AttributeRelationId, RowExclusiveLock);

	atttup = SearchSysCache2(ATTNUM,
							 ObjectIdGetDatum(RelationGetRelid(rel)),
							 Int16GetDatum(attnum));
	if (!HeapTupleIsValid(atttup))	/* shouldn't happen */
		elog(ERROR, "cache lookup failed for attribute %d of relation %u",
			 attnum, RelationGetRelid(rel));
	attStruct = (Form_pg_attribute) GETSTRUCT(atttup);

	/* Make a one-element array containing the value */
	missingval = PointerGetDatum(construct_array(&missingval,
												 1,
												 attStruct->atttypid,
												 attStruct->attlen,
												 attStruct->attbyval,
												 attStruct->attalign));

	/* Update the pg_attribute row */
	valuesAtt[Anum_pg_attribute_atthasmissing - 1] = BoolGetDatum(true);
	replacesAtt[Anum_pg_attribute_atthasmissing - 1] = true;

	valuesAtt[Anum_pg_attribute_attmissingval - 1] = missingval;
	replacesAtt[Anum_pg_attribute_attmissingval - 1] = true;

	newtup = heap_modify_tuple(atttup, RelationGetDescr(attrrel),
							   valuesAtt, nullsAtt, replacesAtt);
	CatalogTupleUpdate(attrrel, &newtup->t_self, newtup);

	/* clean up */
	ReleaseSysCache(atttup);
	table_close(attrrel, RowExclusiveLock);
}
```

它把缺失值打包成一个**一元素数组**存进 `attmissingval`，
同时把 `atthasmissing` 置真，最后用 `CatalogTupleUpdate` 写回 `pg_attribute`。

反过来，重写发生时要把缺失值清掉——否则新表里每行都真的有值，
缺失值机制就多余了。`RelationClearMissing`（`src/backend/catalog/heap.c:RelationClearMissing`）
做这件事：

```c
// src/backend/catalog/heap.c:2325-2334
	memset(repl_val, 0, sizeof(repl_val));
	memset(repl_null, false, sizeof(repl_null));
	memset(repl_repl, false, sizeof(repl_repl));

	repl_val[Anum_pg_attribute_atthasmissing - 1] = BoolGetDatum(false);
	repl_null[Anum_pg_attribute_attmissingval - 1] = true;

	repl_repl[Anum_pg_attribute_atthasmissing - 1] = true;
	repl_repl[Anum_pg_attribute_attmissingval - 1] = true;

```

`ATExecAlterColumnType`（`src/backend/commands/tablecmds.c:ATExecAlterColumnType`）在开始
改类型前，如果这一趟要重写，就先清一遍：

```c
// src/backend/commands/tablecmds.c:15402-15415
	/*
	 * Clear all the missing values if we're rewriting the table, since this
	 * renders them pointless.
	 */
	if (tab->rewrite)
	{
		Relation	newrel;

		newrel = table_open(RelationGetRelid(rel), NoLock);
		RelationClearMissing(newrel);
		relation_close(newrel, NoLock);
		/* make sure we don't conflict with later attribute modifications */
		CommandCounterIncrement();
	}
```

**PG 11 之前还有另一条路**：`ALTER COLUMN TYPE` 改类型时，新类型与旧类型
不兼容的话，PG 会把旧列的数据用转换函数填进新列。转换函数可能失败，
所以 PG 先扫一遍全表验证转换是否可行，再重写。两次全表扫描。
这个验证过程在 `ATPostAlterTypeCleanup`
（`src/backend/commands/tablecmds.c:ATPostAlterTypeCleanup`）的注释里能看出轮廓：

```c
// src/backend/commands/tablecmds.c:16160-16182
	/*
	 * Collect all the constraints and indexes to drop so we can process them
	 * in a single call.  That way we don't have to worry about dependencies
	 * among them.
	 */
	objects = new_object_addresses();

	/*
	 * Re-parse the index and constraint definitions, and attach them to the
	 * appropriate work queue entries.  We do this before dropping because in
	 * the case of a constraint on another table, we might not yet have
	 * exclusive lock on the table the constraint is attached to, and we need
	 * to get that before reparsing/dropping.  (That's possible at least for
	 * FOREIGN KEY, CHECK, and EXCLUSION constraints; in non-FK cases it
	 * requires a dependency on the target table's composite type in the other
	 * table's constraint expressions.)
	 *
	 * We can't rely on the output of deparsing to tell us which relation to
	 * operate on, because concurrent activity might have made the name
	 * resolve differently.  Instead, we've got to use the OID of the
	 * constraint or index we're processing to figure out which relation to
	 * operate on.
	 */
```

它把要重建的约束与索引**先收集起来一次处理**，理由写在注释里：那样就不用
操心它们彼此之间的依赖了。注释还说了为什么必须在删除**之前**重新解析
定义：并发活动可能让同一个名字解析到别的对象，所以要靠 OID 而不是名字来定位。

## 10 需要重写时：make_new_heap 到 finish_heap_swap

当 `tab->rewrite` 非零时，阶段三要做一次完整的表重写。判定在
`src/backend/commands/tablecmds.c:ATRewriteTables`：

```c
// src/backend/commands/tablecmds.c:5910-5922
		/*
		 * We only need to rewrite the table if at least one column needs to
		 * be recomputed, or we are changing its persistence or access method.
		 *
		 * There are two reasons for requiring a rewrite when changing
		 * persistence: on one hand, we need to ensure that the buffers
		 * belonging to each of the two relations are marked with or without
		 * BM_PERMANENT properly.  On the other hand, since rewriting creates
		 * and assigns a new relfilenumber, we automatically create or drop an
		 * init fork for the relation as appropriate.
		 */
		if (tab->rewrite > 0 && tab->relkind != RELKIND_SEQUENCE)
		{
```

重写分三步：

1. `make_new_heap`（`src/backend/commands/cluster.c:make_new_heap`）建一张**新表**；
2. `ATRewriteTable`（`src/backend/commands/tablecmds.c:ATRewriteTable`）把数据搬过去；
3. `finish_heap_swap`（`src/backend/commands/cluster.c:finish_heap_swap`）交换两个关系的
   物理文件，重建索引，丢掉旧表。

第一步建新表时用的名字很特别：

```c
// src/backend/commands/cluster.c:744-760
	/*
	 * Create the new heap, using a temporary name in the same namespace as
	 * the existing table.  NOTE: there is some risk of collision with user
	 * relnames.  Working around this seems more trouble than it's worth; in
	 * particular, we can't create the new heap in a different namespace from
	 * the old, or we will have problems with the TEMP status of temp tables.
	 *
	 * Note: the new heap is not a shared relation, even if we are rebuilding
	 * a shared rel.  However, we do make the new heap mapped if the source is
	 * mapped.  This simplifies swap_relation_files, and is absolutely
	 * necessary for rebuilding pg_class, for reasons explained there.
	 */
	snprintf(NewHeapName, sizeof(NewHeapName), "pg_temp_%u", OIDOldHeap);

	OIDNewHeap = heap_create_with_catalog(NewHeapName,
										  namespaceid,
										  NewTableSpace,
```

新表叫 `pg_temp_<旧表 OID>`，建在**同一个命名空间**里（临时表就建在
`pg_temp`）。注释解释了为什么不能建到别处：临时表的 TEMP 状态靠命名空间
表达。

第三步的交换：

```c
// src/backend/commands/cluster.c:1466-1476

	/*
	 * Swap the contents of the heap relations (including any toast tables).
	 * Also set old heap's relfrozenxid to frozenXid.
	 */
	swap_relation_files(OIDOldHeap, OIDNewHeap,
						(OIDOldHeap == RelationRelationId),
						swap_toast_by_content, is_internal,
						frozenXid, cutoffMulti, mapped_tables);

	/*
```

`swap_relation_files`（`src/backend/commands/cluster.c:swap_relation_files`）交换的是
**物理文件**，不是目录行——`pg_class` 里那两行的 `relfilenode` 字段被对调。
之后 `reindex_relation`（`src/backend/catalog/index.c:reindex_relation`）重建索引
（因为索引文件也换了位置）。

整个过程被 `src/backend/commands/tablecmds.c:ATRewriteTables` 这段 orchestrate：

```c
// src/backend/commands/tablecmds.c:6018-6041
			OIDNewHeap = make_new_heap(tab->relid, NewTableSpace, NewAccessMethod,
									   persistence, lockmode);

			/*
			 * Copy the heap data into the new table with the desired
			 * modifications, and test the current data within the table
			 * against new constraints generated by ALTER TABLE commands.
			 */
			ATRewriteTable(tab, OIDNewHeap);

			/*
			 * Swap the physical files of the old and new heaps, then rebuild
			 * indexes and discard the old heap.  We can use RecentXmin for
			 * the table's new relfrozenxid because we rewrote all the tuples
			 * in ATRewriteTable, so no older Xid remains in the table.  Also,
			 * we never try to swap toast tables by content, since we have no
			 * interest in letting this code work on system catalogs.
			 */
			finish_heap_swap(tab->relid, OIDNewHeap,
							 false, false, true,
							 !OidIsValid(tab->newTableSpace),
							 RecentXmin,
							 ReadNextMultiXactId(),
							 persistence);
```

**取舍**：重写方式的好处是**不需要在旧数据上做类型转换的兼容性处理**，
新表直接是新的物理布局；代价是「双倍空间 + 全量 IO + 长时间持锁」。
PG 12 之后 `ALTER TABLE ... SET LOGGED / UNLOGGED` 也走这条路。

替代方案是「就地改」：原地改元组、扩展关系文件。但那要处理变长列、
TOAST、索引重建等一堆麻烦，PG 选了更简单也更贵的那条路。

## 11 依赖管理：pg_depend

`DROP TABLE t` 会把 `t` 的索引、`t` 自增列的序列、依赖 `t` 的视图一起带走。
这些关系记在 `pg_depend` 表里。

表结构定义在 `src/include/catalog/pg_depend.h:CATALOG`：

```c
# src/include/catalog/pg_depend.h:42-65
CATALOG(pg_depend,2608,DependRelationId)
{
	/*
	 * Identification of the dependent (referencing) object.
	 */
	Oid			classid BKI_LOOKUP(pg_class);	/* OID of table containing
												 * object */
	Oid			objid;			/* OID of object itself */
	int32		objsubid;		/* column number, or 0 if not used */

	/*
	 * Identification of the independent (referenced) object.
	 */
	Oid			refclassid BKI_LOOKUP(pg_class);	/* OID of table containing
													 * object */
	Oid			refobjid;		/* OID of object itself */
	int32		refobjsubid;	/* column number, or 0 if not used */

	/*
	 * Precise semantics of the relationship are specified by the deptype
	 * field.  See DependencyType in catalog/dependency.h.
	 */
	char		deptype;		/* see codes in dependency.h */
} FormData_pg_depend;
```

七个字段分成两组：前三个（`classid`、`objid`、`objsubid`）标识**依赖者**，
后三个（`refclassid`、`refobjid`、`refobjsubid`）标识**被依赖者**，
`deptype` 说明关系的性质。

关系性质有七种，定义在 `src/include/catalog/dependency.h:DependencyType`：

```c
# src/include/catalog/dependency.h:31-40
typedef enum DependencyType
{
	DEPENDENCY_NORMAL = 'n',
	DEPENDENCY_AUTO = 'a',
	DEPENDENCY_INTERNAL = 'i',
	DEPENDENCY_PARTITION_PRI = 'P',
	DEPENDENCY_PARTITION_SEC = 'S',
	DEPENDENCY_EXTENSION = 'e',
	DEPENDENCY_AUTO_EXTENSION = 'x',
} DependencyType;
```

它们的语义差别很大：

| 类型 | 字符 | 语义 | 典型例子 |
| --- | --- | --- | --- |
| `DEPENDENCY_NORMAL` | `n` | 被依赖者没了，依赖者也不能活 | 视图依赖表 |
| `DEPENDENCY_AUTO` | `a` | 被依赖者没了，依赖者**自动**被删 | 索引依赖它所在的表 |
| `DEPENDENCY_INTERNAL` | `i` | 依赖者是被依赖者的**内部实现** | 索引与它的约束 |
| `DEPENDENCY_PARTITION_PRI` | `P` | 主分区依赖：被依赖对象有多个，主依赖用于错误信息 | 索引分区依赖父索引 |
| `DEPENDENCY_PARTITION_SEC` | `S` | 次分区依赖：与主依赖同作用，只是错误信息里让位 | 索引分区依赖所在表 |
| `DEPENDENCY_EXTENSION` | `e` | 依赖者是扩展的成员 | 扩展里的函数 |
| `DEPENDENCY_AUTO_EXTENSION` | `x` | 同上，但扩展里没有就自动删 | 同上 |

**`DEPENDENCY_AUTO` 是「DROP TABLE 自动删索引」的实现**。索引建在表上时，
会记一条 AUTO 依赖到表。索引自己记依赖的地方在
`src/backend/catalog/index.c:index_create`：

```c
// src/backend/catalog/index.c:1145-1160
			/*
			 * If there are no simply-referenced columns, give the index an
			 * auto dependency on the whole table.  In most cases, this will
			 * be redundant, but it might not be if the index expressions and
			 * predicate contain no Vars or only whole-row Vars.
			 */
			if (!have_simple_col)
			{
				ObjectAddressSet(referenced, RelationRelationId,
								 heapRelationId);
				add_exact_object_address(&referenced, addrs);
			}

			record_object_address_dependencies(&myself, addrs, DEPENDENCY_AUTO);
			free_object_addresses(addrs);
		}
```

这行 `recordDependencyOnSingleRelExpr`（`src/backend/catalog/dependency.c:recordDependencyOnSingleRelExpr`）
记的是「索引整体依赖这张表」——所以表没了，索引也就没了。

序列的归属同理：`CREATE SEQUENCE ... OWNED BY t.c` 记的是序列对**列**的依赖，
普通序列用 `DEPENDENCY_AUTO`、自增列的序列用 `DEPENDENCY_INTERNAL`
（`process_owned_by()`、`src/backend/commands/sequence.c:process_owned_by`）。列是表的一部分，
所以表被删时列也没了，序列跟着走。

而**角色的归属关系不在 `pg_depend` 里**——它在 `pg_shdepend`，
类型是 `SHARED_DEPENDENCY_OWNER`（`src/include/catalog/dependency.h:SHARED_DEPENDENCY_OWNER`）。
`pg_shdepend` 是共享对象的依赖表，与 `pg_depend` 是两套。

依赖关系图：

```mermaid
graph TD
    T["表 t<br/>pg_class 行"] -->|DEPENDENCY_NORMAL<br/>视图依赖表| V["视图 v"]
    T -->|DEPENDENCY_AUTO<br/>索引依赖表| I["索引 i"]
    T -->|列属于表| C["列 c"]
    T -->|SHARED_DEPENDENCY_OWNER<br/>归属关系在 pg_shdepend| U["角色 u"]
    T -->|DEPENDENCY_EXTENSION<br/>扩展成员| E["扩展 e"]
    I -->|DEPENDENCY_INTERNAL<br/>约束依附索引| C2["约束 c"]
    C -->|DEPENDENCY_AUTO<br/>序列依赖列| S["序列 s"]
    PI["索引分区 idx_p"] -->|DEPENDENCY_PARTITION_PRI<br/>父索引| PIDX["父索引 idx"]
    PI -->|DEPENDENCY_PARTITION_SEC<br/>所在表| T
```

写入依赖的入口是 `recordDependencyOn`
（`src/backend/catalog/pg_depend.c:recordDependencyOn`）与它的批量版本
`recordMultipleDependencies`（`src/backend/catalog/pg_depend.c:recordMultipleDependencies`）：

```c
// src/backend/catalog/pg_depend.c:51-96
recordDependencyOn(const ObjectAddress *depender,
				   const ObjectAddress *referenced,
				   DependencyType behavior)
{
	recordMultipleDependencies(depender, referenced, 1, behavior);
}

/*
 * Record multiple dependencies (of the same kind) for a single dependent
 * object.  This has a little less overhead than recording each separately.
 */
void
recordMultipleDependencies(const ObjectAddress *depender,
						   const ObjectAddress *referenced,
						   int nreferenced,
						   DependencyType behavior)
{
	Relation	dependDesc;
	CatalogIndexState indstate;
	TupleTableSlot **slot;
	int			i,
				max_slots,
				slot_init_count,
				slot_stored_count;

	if (nreferenced <= 0)
		return;					/* nothing to do */

	/*
	 * During bootstrap, do nothing since pg_depend may not exist yet.
	 *
	 * Objects created during bootstrap are most likely pinned, and the few
	 * that are not do not have dependencies on each other, so that there
	 * would be no need to make a pg_depend entry anyway.
	 */
	if (IsBootstrapProcessingMode())
		return;

	dependDesc = table_open(DependRelationId, RowExclusiveLock);

	/*
	 * Allocate the slots to use, but delay costly initialization until we
	 * know that they will be used.
	 */
	max_slots = Min(nreferenced,
					MAX_CATALOG_MULTI_INSERT_BYTES / sizeof(FormData_pg_depend));
```

批量版本的意义在于：一次事务里改一张表的十列，就要插十行 `pg_depend`；
批量插入省掉了反复开关目录表与建索引的开销。

## 12 级联删除：performDeletion

删除一个对象时，PG 要先算出「有哪些东西依赖它」，再决定能不能删、
要不要连带删。这套逻辑在 `performDeletion`
（`src/backend/catalog/dependency.c:performDeletion`）：

```c
// src/backend/catalog/dependency.c:273-320
performDeletion(const ObjectAddress *object,
				DropBehavior behavior, int flags)
{
	Relation	depRel;
	ObjectAddresses *targetObjects;

	/*
	 * We save some cycles by opening pg_depend just once and passing the
	 * Relation pointer down to all the recursive deletion steps.
	 */
	depRel = table_open(DependRelationId, RowExclusiveLock);

	/*
	 * Acquire deletion lock on the target object.  (Ideally the caller has
	 * done this already, but many places are sloppy about it.)
	 */
	AcquireDeletionLock(object, 0);

	/*
	 * Construct a list of objects to delete (ie, the given object plus
	 * everything directly or indirectly dependent on it).
	 */
	targetObjects = new_object_addresses();

	findDependentObjects(object,
						 DEPFLAG_ORIGINAL,
						 flags,
						 NULL,	/* empty stack */
						 targetObjects,
						 NULL,	/* no pendingObjects */
						 &depRel);

	/*
	 * Check if deletion is allowed, and report about cascaded deletes.
	 */
	reportDependentObjects(targetObjects,
						   behavior,
						   flags,
						   object);

	/* do the deed */
	deleteObjectsInList(targetObjects, &depRel, flags);

	/* And clean up */
	free_object_addresses(targetObjects);

	table_close(depRel, RowExclusiveLock);
}
```

四步：

1. 打开 `pg_depend`（`src/backend/catalog/dependency.c:performDeletion`）——整次操作只开一次，
   后面所有递归步骤共用这个 `Relation` 指针；
2. `AcquireDeletionLock`（`src/backend/catalog/dependency.c:AcquireDeletionLock`）拿删除锁；
3. `findDependentObjects`（`src/backend/catalog/dependency.c:findDependentObjects`）递归找出全部
   依赖者；
4. `reportDependentObjects` 检查 `RESTRICT` 还是 `CASCADE`，然后
   `deleteObjectsInList` 真正删。

第 3 步的注释解释了它产出的顺序：

```c
// src/backend/catalog/dependency.c:398-414
/*
 * findDependentObjects - find all objects that depend on 'object'
 *
 * For every object that depends on the starting object, acquire a deletion
 * lock on the object, add it to targetObjects (if not already there),
 * and recursively find objects that depend on it.  An object's dependencies
 * will be placed into targetObjects before the object itself; this means
 * that the finished list's order represents a safe deletion order.
 *
 * The caller must already have a deletion lock on 'object' itself,
 * but must not have added it to targetObjects.  (Note: there are corner
 * cases where we won't add the object either, and will also release the
 * caller-taken lock.  This is a bit ugly, but the API is set up this way
 * to allow easy rechecking of an object's liveness after we lock it.  See
 * notes within the function.)
 *
 * When dropping a whole object (subId = 0), we find dependencies for
```

关键一句：「An object's dependencies will be placed into targetObjects before
the object itself; this means that the finished list's order represents a safe
deletion order.」——**依赖者排在被依赖者前面**，所以删除顺序天然安全：
先删视图，再删表。

真正删除单个对象的是 `deleteOneObject`
（`src/backend/catalog/dependency.c:deleteOneObject`）：

```c
// src/backend/catalog/dependency.c:1246-1280
deleteOneObject(const ObjectAddress *object, Relation *depRel, int flags)
{
	ScanKeyData key[3];
	int			nkeys;
	SysScanDesc scan;
	HeapTuple	tup;

	/* DROP hook of the objects being removed */
	InvokeObjectDropHookArg(object->classId, object->objectId,
							object->objectSubId, flags);

	/*
	 * Close depRel if we are doing a drop concurrently.  The object deletion
	 * subroutine will commit the current transaction, so we can't keep the
	 * relation open across doDeletion().
	 */
	if (flags & PERFORM_DELETION_CONCURRENTLY)
		table_close(*depRel, RowExclusiveLock);

	/*
	 * Delete the object itself, in an object-type-dependent way.
	 *
	 * We used to do this after removing the outgoing dependency links, but it
	 * seems just as reasonable to do it beforehand.  In the concurrent case
	 * we *must* do it in this order, because we can't make any transactional
	 * updates before calling doDeletion() --- they'd get committed right
	 * away, which is not cool if the deletion then fails.
	 */
	doDeletion(object, flags);

	/*
	 * Reopen depRel if we closed it above
	 */
	if (flags & PERFORM_DELETION_CONCURRENTLY)
		*depRel = table_open(DependRelationId, RowExclusiveLock);
```

顺序也讲究：先调 `doDeletion` 把对象本身删掉，再删它在 `pg_depend` 里作为
依赖者的那些记录。注释解释了并发删除场景下为什么必须这个顺序
（`src/backend/catalog/dependency.c:deleteOneObject`）：并发删除会在内部提交事务，
放在 `doDeletion` 之前的改动会被提前提交，一旦删除失败就收不回来了。

若 v2 读 v1，v1 又读 t，删除 t 会影响谁？在[级联删除](/labs/postgresql/#drop)里先选 RESTRICT，看看失败后索引还在不在。

## 13 DROP TABLE 为什么自动删掉索引与序列

把 11 与 12 合起来看：

1. `DROP TABLE t` → `ExecDropStmt`（`src/backend/tcop/utility.c:ExecDropStmt`）
   → `RemoveRelations`（`src/backend/commands/tablecmds.c:RemoveRelations`）；
2. `RemoveRelations` 先把所有要删的关系**一次性收集起来**，
   然后在**一次** `performMultipleDeletions` 里删。源码注释写明了原因：

```c
// src/backend/commands/tablecmds.c:1588-1592
	/*
	 * First we identify all the relations, then we delete them in a single
	 * performMultipleDeletions() call.  This is to avoid unwanted DROP
	 * RESTRICT errors if one of the relations depends on another.
	 */
```

「This is to avoid unwanted DROP RESTRICT errors if one of the relations depends
on another.」——先收集再统一删，避免自己依赖自己导致 `RESTRICT` 报错。

3. `performDeletion` 顺着 `pg_depend` 找出所有依赖者：索引、序列、视图；
4. `reportDependentObjects` 看行为参数：`DROP ... CASCADE` 就全删，
   `DROP ... RESTRICT`（默认）遇到依赖者就报错。

所以 `DROP TABLE t` 会带走：

| 对象 | 靠什么带走 |
| --- | --- |
| t 的索引 | 索引对表记了 `DEPENDENCY_AUTO` |
| 自增列的序列 | 序列对列记了依赖（`OWNED BY`） |
| 依赖 t 的视图 | 视图对 t 记了 `DEPENDENCY_NORMAL` |
| t 的 TOAST 表 | TOAST 表通过父表间接依赖 |
| t 上的触发器、约束 | 内部依赖 |

**实践含义**：`DROP TABLE` 是一个范围很大的动作。在生产库上对一张被
十几个下游表外键引用的表执行 `DROP TABLE`，要么被 `RESTRICT` 挡住，
要么在 `CASCADE` 下把一大片下游结构一起带走。

## 14 WAL 与事务边界

DDL 也走 WAL，这一点常被忽略。

**写文件时**：新建关系文件的第一页要写 WAL，入口是 `log_newpage`
（`src/backend/access/transam/xloginsert.c:log_newpage`）：

```c
// src/backend/access/transam/xloginsert.c:1147-1172
XLogRecPtr
log_newpage(RelFileLocator *rlocator, ForkNumber forknum, BlockNumber blkno,
			Page page, bool page_std)
{
	int			flags;
	XLogRecPtr	recptr;

	flags = REGBUF_FORCE_IMAGE;
	if (page_std)
		flags |= REGBUF_STANDARD;

	XLogBeginInsert();
	XLogRegisterBlock(0, rlocator, forknum, blkno, page, flags);
	recptr = XLogInsert(RM_XLOG_ID, XLOG_FPI);

	/*
	 * The page may be uninitialized. If so, we can't set the LSN because that
	 * would corrupt the page.
	 */
	if (!PageIsNew(page))
	{
		PageSetLSN(page, recptr);
	}

	return recptr;
}
```

`REGBUF_FORCE_IMAGE` 表示这条记录带的是**整页镜像**——因为新文件的内容
不能靠增量重放推出来，只能整页写进 WAL。同一批页写进一条 WAL 记录用的是
`log_newpage_range`（`src/backend/access/transam/xloginsert.c:log_newpage_range`）。

**提交时**：`CommitTransaction`（`src/backend/access/transam/xact.c:CommitTransaction`）
的顺序把「目录改动」与「文件改动」绑成一体：

| 步骤 | 干什么 |
| --- | --- |
| 延迟触发器 | 跑 `ON DELETE` 之类的延迟约束 |
| `PreCommit_on_commit_actions` | 处理 `ON COMMIT` 动作 |
| `smgrDoPendingSyncs` | 把本次事务里**没写 WAL** 的文件同步落盘 |
| `RecordTransactionCommit` | 写提交记录，XID 在 `pg_xact` 里标为已提交 |
| `ProcArrayEndTransaction` | 从活动事务数组里摘掉 |
| `AtEOXact_Inval` | 广播目录失效消息 |
| 释放锁 | 释放本事务持有的所有锁 |
| `smgrDoPendingDeletes` | 真正删掉待删文件 |

其中第 3 步是 DDL 特有的关注点：

```c
// src/backend/access/transam/xact.c:2329-2345
	/*
	 * Synchronize files that are created and not WAL-logged during this
	 * transaction. This must happen before AtEOXact_RelationMap(), so that we
	 * don't see committed-but-broken files after a crash.
	 */
	smgrDoPendingSyncs(true, is_parallel_worker);

	/* close large objects before lower-level cleanup */
	AtEOXact_LargeObject(true);

	/*
	 * Insert notifications sent by NOTIFY commands into the queue.  This
	 * should be late in the pre-commit sequence to minimize time spent
	 * holding the notify-insertion lock.  However, this could result in
	 * creating a snapshot, so we must do it before serializable cleanup.
	 */
	PreCommit_Notify();
```

「Synchronize files that are created and not WAL-logged during this transaction.」
——本次事务里创建但**没写 WAL** 的文件（比如某些临时文件、`pg_temp` 里的东西）
要在提交前落盘，否则崩溃后会看到「已提交但文件残缺」的状态。

第 4 步是真正的持久化点：

```c
// src/backend/access/transam/xact.c:2375-2396
	if (!is_parallel_worker)
	{
		/*
		 * We need to mark our XIDs as committed in pg_xact.  This is where we
		 * durably commit.
		 */
		latestXid = RecordTransactionCommit();
	}
	else
	{
		/*
		 * We must not mark our XID committed; the parallel leader is
		 * responsible for that.
		 */
		latestXid = InvalidTransactionId;

		/*
		 * Make sure the leader will know about any WAL we wrote before it
		 * commits.
		 */
		ParallelWorkerReportLastRecEnd(XactLastRecEnd);
	}
```

「This is where we durably commit.」

第 6 步之后锁才释放，顺序也不能换：

```c
// src/backend/access/transam/xact.c:2442-2469
	/*
	 * Make catalog changes visible to all backends.  This has to happen after
	 * relcache references are dropped (see comments for
	 * AtEOXact_RelationCache), but before locks are released (if anyone is
	 * waiting for lock on a relation we've modified, we want them to know
	 * about the catalog change before they start using the relation).
	 */
	AtEOXact_Inval(true);

	AtEOXact_MultiXact();

	ResourceOwnerRelease(TopTransactionResourceOwner,
						 RESOURCE_RELEASE_LOCKS,
						 true, true);
	ResourceOwnerRelease(TopTransactionResourceOwner,
						 RESOURCE_RELEASE_AFTER_LOCKS,
						 true, true);

	/*
	 * Likewise, dropping of files deleted during the transaction is best done
	 * after releasing relcache and buffer pins.  (This is not strictly
	 * necessary during commit, since such pins should have been released
	 * already, but this ordering is definitely critical during abort.)  Since
	 * this may take many seconds, also delay until after releasing locks.
	 * Other backends will observe the attendant catalog changes and not
	 * attempt to access affected files.
	 */
	smgrDoPendingDeletes(true);
```

注释说得很清楚：失效广播要在释放 relcache 引用之后、释放锁之前，
这样「等着这把锁的会话」一醒来就知道目录变了。

整体时序：

```mermaid
sequenceDiagram
    participant B as backend
    participant W as WAL
    participant D as pg_class/pg_attribute
    participant F as 数据文件
    participant O as 其它 backend
    B->>F: 建文件、写页（log_newpage）
    F->>W: 整页镜像进 WAL
    B->>D: 写目录行
    D->>W: 目录页的 WAL
    B->>B: smgrDoPendingSyncs 同步未记 WAL 的文件
    B->>W: RecordTransactionCommit 写提交记录
    B->>O: AtEOXact_Inval 广播失效消息
    O->>O: 作废自己的 relcache / syscache 条目
    B->>B: 释放锁
    B->>B: smgrDoPendingDeletes 删待删文件
```

**目录改动与文件改动怎么保证一致？** 靠的是「同一个事务 + 同一个 WAL 序列」：
目录行与文件页的 WAL 记录按 LSN 先后排列，崩溃恢复时按 LSN 重放，
所以任何时刻看到的目录状态与文件状态都对应同一个提交点。**没有跨资源的
两阶段提交**，一致性来自「单一 WAL 序列」。

## 15 扩展的两个挂钩

扩展想在 DDL 上插手，有两个不同层级的口子。

| 钩子 | 声明位置 | 粒度 | 能看到什么 |
| --- | --- | --- | --- |
| `ProcessUtility_hook` | `src/include/tcop/utility.h:ProcessUtility_hook` | **每条命令** | 命令的完整解析树、执行结果 |
| `object_access_hook` | `src/include/catalog/objectaccess.h:object_access_hook` | **每个对象事件** | 对象 OID、对象类型、创建/删除/修改事件 |

`ProcessUtility_hook` 的签名是 `ProcessUtility_hook_type`
（`src/include/tcop/utility.h:ProcessUtility_hook_type`），它拿到的是 `PlannedStmt *`——也就是
整条命令。它能做的事包括：改写解析树（`readOnlyTree` 为假时可以直接改）、
拦下不允许的命令、记录审计日志。

顺带说一下「上下文」这个维度。`ProcessUtilityContext`
（`src/include/tcop/utility.h:PROCESS_UTILITY_TOPLEVEL`）告诉钩子这条命令是从哪儿来的：

```c
# src/include/tcop/utility.h:20-27
typedef enum
{
	PROCESS_UTILITY_TOPLEVEL,	/* toplevel interactive command */
	PROCESS_UTILITY_QUERY,		/* a complete query, but not toplevel */
	PROCESS_UTILITY_QUERY_NONATOMIC,	/* a complete query, nonatomic
										 * execution context */
	PROCESS_UTILITY_SUBCOMMAND, /* a portion of a query */
} ProcessUtilityContext;
```

`PROCESS_UTILITY_TOPLEVEL` 是交互式顶层命令，
`PROCESS_UTILITY_SUBCOMMAND` 是 ALTER TABLE 内部生成的子命令。
`isTopLevel` 这个布尔量一路传下去，最终决定
`PreventInTransactionBlock` 放不放行——在函数里执行的 DDL 不算顶层。

`object_access_hook` 走的是另一套：它按**对象**触发，事件类型由
`ObjectAccessType` 枚举（`src/include/catalog/objectaccess.h:ObjectAccessType`）给出：

```c
# src/include/catalog/objectaccess.h:48-56
typedef enum ObjectAccessType
{
	OAT_POST_CREATE,
	OAT_DROP,
	OAT_POST_ALTER,
	OAT_NAMESPACE_SEARCH,
	OAT_FUNCTION_EXECUTE,
	OAT_TRUNCATE,
} ObjectAccessType;
```

它还有一个带字符串的变体 `object_access_hook_str`
（`src/include/catalog/objectaccess.h:object_access_hook_str`），多传一个对象名。

**怎么分工**：`ProcessUtility_hook` 是「命令级」的，适合做语句审计、
SQL 拦截、语句改写；`object_access_hook` 是「对象级」的，适合做
「创建对象时自动建配套对象」这类事情。`object_access_hook` 的
`OAT_POST_CREATE` 事件在 `heap_create_with_catalog` 的末尾触发
（`src/backend/catalog/heap.c:heap_create_with_catalog`），所以它看到的是**已经落地的对象**。

事件触发器（event trigger）是第三套机制，粒度介于两者之间：它挂在
「DDL 命令开始/结束」这两个时刻上，由 `EventTriggerDDLCommandStart`
（`src/backend/tcop/utility.c:ProcessUtilitySlow`）触发。前面《查询执行全景》第 1 节说的快路径/慢路径
划分，正是为了决定要不要走这套机制。

## 16 三个必须知道的坑

### 4 CREATE INDEX CONCURRENTLY 不能在事务块里

`CREATE INDEX CONCURRENTLY` 需要多次事务边界，所以 PG 直接禁止它在
事务块、存根事务或函数里执行。守卫是 `PreventInTransactionBlock`
（`src/backend/access/transam/xact.c:PreventInTransactionBlock`）：

```c
// src/backend/access/transam/xact.c:3666-3705
void
PreventInTransactionBlock(bool isTopLevel, const char *stmtType)
{
	/*
	 * xact block already started?
	 */
	if (IsTransactionBlock())
		ereport(ERROR,
				(errcode(ERRCODE_ACTIVE_SQL_TRANSACTION),
		/* translator: %s represents an SQL statement name */
				 errmsg("%s cannot run inside a transaction block",
						stmtType)));

	/*
	 * subtransaction?
	 */
	if (IsSubTransaction())
		ereport(ERROR,
				(errcode(ERRCODE_ACTIVE_SQL_TRANSACTION),
		/* translator: %s represents an SQL statement name */
				 errmsg("%s cannot run inside a subtransaction",
						stmtType)));

	/*
	 * inside a function call?
	 */
	if (!isTopLevel)
		ereport(ERROR,
				(errcode(ERRCODE_ACTIVE_SQL_TRANSACTION),
		/* translator: %s represents an SQL statement name */
				 errmsg("%s cannot be executed from a function", stmtType)));

	/* If we got past IsTransactionBlock test, should be in default state */
	if (CurrentTransactionState->blockState != TBLOCK_DEFAULT &&
		CurrentTransactionState->blockState != TBLOCK_STARTED)
		elog(FATAL, "cannot prevent transaction chain");

	/* All okay.  Set the flag to make sure the right thing happens later. */
	MyXactFlags |= XACT_FLAGS_NEEDIMMEDIATECOMMIT;
}
```

三道检查：事务块、子事务、非顶层。放行之后还会设一个标志
`XACT_FLAGS_NEEDIMMEDIATECOMMIT`（`src/backend/access/transam/xact.c:PreventInTransactionBlock`），
要求这条语句之后立刻提交。

**为什么它需要多个事务？** `DefineIndex`（`src/backend/commands/indexcmds.c:DefineIndex`）
的并发构建分三段，每段之间要提交一次事务：

第一段——把索引的目录行写进去并提交，让别的会话看见这个索引
（但标记为 `indisready = false`、`indisvalid = false`）：

```c
// src/backend/commands/indexcmds.c:1642-1667
	/*
	 * For a concurrent build, it's important to make the catalog entries
	 * visible to other transactions before we start to build the index. That
	 * will prevent them from making incompatible HOT updates.  The new index
	 * will be marked not indisready and not indisvalid, so that no one else
	 * tries to either insert into it or use it for queries.
	 *
	 * We must commit our current transaction so that the index becomes
	 * visible; then start another.  Note that all the data structures we just
	 * built are lost in the commit.  The only data we keep past here are the
	 * relation IDs.
	 *
	 * Before committing, get a session-level lock on the table, to ensure
	 * that neither it nor the index can be dropped before we finish. This
	 * cannot block, even if someone else is waiting for access, because we
	 * already have the same lock within our transaction.
	 *
	 * Note: we don't currently bother with a session lock on the index,
	 * because there are no operations that could change its state while we
	 * hold lock on the parent table.  This might need to change later.
	 */
	LockRelationIdForSession(&heaprelid, ShareUpdateExclusiveLock);

	PopActiveSnapshot();
	CommitTransactionCommand();
	StartTransactionCommand();
```

第三段——等所有可能持有旧索引列表的事务退出，然后验证索引内容：

```c
// src/backend/commands/indexcmds.c:1745-1776
	/*
	 * Phase 3 of concurrent index build
	 *
	 * We once again wait until no transaction can have the table open with
	 * the index marked as read-only for updates.
	 */
	pgstat_progress_update_param(PROGRESS_CREATEIDX_PHASE,
								 PROGRESS_CREATEIDX_PHASE_WAIT_2);
	WaitForLockers(heaplocktag, ShareLock, true);

	/*
	 * Now take the "reference snapshot" that will be used by validate_index()
	 * to filter candidate tuples.  Beware!  There might still be snapshots in
	 * use that treat some transaction as in-progress that our reference
	 * snapshot treats as committed.  If such a recently-committed transaction
	 * deleted tuples in the table, we will not include them in the index; yet
	 * those transactions which see the deleting one as still-in-progress will
	 * expect such tuples to be there once we mark the index as valid.
	 *
	 * We solve this by waiting for all endangered transactions to exit before
	 * we mark the index as valid.
	 *
	 * We also set ActiveSnapshot to this snap, since functions in indexes may
	 * need a snapshot.
	 */
	snapshot = RegisterSnapshot(GetTransactionSnapshot());
	PushActiveSnapshot(snapshot);

	/*
	 * Scan the index and the heap, insert any missing index entries.
	 */
	validate_index(tableId, indexRelationId, snapshot);
```

三段之间各有一次 `CommitTransactionCommand()`（`src/backend/commands/indexcmds.c:DefineIndex`、
`DefineIndex()`、`DefineIndex()`）。这就是它不能在事务块里跑的原因：**事务块里的语句
不能中途提交**。

代价是：并发建索引期间，索引处于「存在但不可用」的状态；如果中途失败，
会留下一个 `indisvalid = false` 的废索引，需要手工 `DROP` 或 `REINDEX`。

### 5 ALTER TYPE 会给旧行填默认值

`ALTER COLUMN TYPE` 改类型时，如果新类型与旧类型不直接兼容，PG 用转换
函数把旧值转成新值。如果转换会失败（比如 `text` 转 `int` 而旧数据里有
`'abc'`），PG 先做一遍全表验证，验证不过就整条语句失败——**表不变**。
这就是 9 节提到的「两次全表扫描」。

### 6 DDL 持锁太久会堵住查询

`ALTER TABLE` 拿的是 `AccessExclusiveLock`（8 节）。在它持有锁期间，
该表上的所有 `SELECT` 都在排队。一张宽表上的 `ALTER TABLE ... ALTER COLUMN TYPE`
哪怕只是几秒钟，也可能把一批查询压成超时。

## 17 怎么验证

| 手段 | 命令 | 能看到什么 | 注意 |
| --- | --- | --- | --- |
| 看当前锁 | `SELECT * FROM pg_locks WHERE relation = 't'::regclass;` | 谁持有什么锁 | 看不到排队者 |
| 看目录改动 | `SELECT * FROM pg_attribute WHERE attrelid = 't'::regclass;` | `atthasmissing` / `attmissingval` | 目录快照，看不到未提交的 |
| 看依赖 | `SELECT * FROM pg_depend WHERE objid = 't'::regclass;` | 谁依赖这张表 | `deptype` 是关键列 |
| 看 WAL | `SELECT * FROM pg_stat_wal;` | WAL 写入量 | DDL 的 WAL 峰值很高 |
| 看阻塞 | `SELECT pg_blocking_pids(pid) FROM pg_stat_activity;` | 谁在挡谁 | 配套 `pg_stat_activity` |
| 追源码 | `gdb -p <pid>`，断在 `ProcessUtility` | 完整调用栈 | 慢，但最准 |

一个具体的例子：想知道某张表最近一次 `ADD COLUMN` 到底有没有重写，
看 `pg_attribute` 里那一列的 `atthasmissing`：

```sql
SELECT attname, atthasdef, atthasmissing
FROM pg_attribute
WHERE attrelid = 't'::regclass AND attnum > 0;
```

`atthasmissing` 为真，说明默认值走了缺失值机制，表数据没有被重写；
为假且 `atthasdef` 为真，说明当时重写了整张表。

## 18 坑点速查表

| 现象 | 根因 | 定位点 | 处理方向 |
| --- | --- | --- | --- |
| `ADD COLUMN ... DEFAULT` 仍然重写了整张表 | 默认值表达式含易变函数，或列是生成列，或有域约束 | `src/backend/commands/tablecmds.c:ATExecAddColumn` | 默认值改成常量；或拆成两步：先加空列再 `UPDATE` |
| `CREATE INDEX CONCURRENTLY` 报 "cannot run inside a transaction block" | 并发构建需要中途提交 | `src/backend/access/transam/xact.c:PreventInTransactionBlock` | 去掉显式事务块；确认不是在函数或 `DO` 块里 |
| 并发建索引失败后留下废索引 | 索引 `indisvalid = false` | `pg_index.indisvalid` | `DROP INDEX` 或 `REINDEX` |
| `DROP TABLE` 报 "cannot be dropped because some objects depend on it" | 有依赖者，`RESTRICT` 行为 | `src/backend/catalog/dependency.c:performDeletion` | 先处理依赖者；确认后再 `CASCADE` |
| `DROP TABLE ... CASCADE` 删掉了预期之外的东西 | `CASCADE` 会沿 `pg_depend` 全删 | 同上 | 先查 `pg_depend` 摸清范围 |
| `ALTER TABLE` 之后查询全堵住 | 持 `AccessExclusiveLock` | `src/backend/commands/tablecmds.c:AlterTableGetLockLevel` | 低峰期做；或用 `lock_timeout` 设个上限 |
| `ALTER TABLE ... ALTER COLUMN TYPE` 报转换失败 | 新旧类型不兼容，旧数据转不过去 | `src/backend/commands/tablecmds.c:ATPostAlterTypeCleanup` | 先加新列、`UPDATE`、再删旧列 |
| 目录越来越大、回目录越来越慢 | 目录行反复更新留下死元组 | `src/backend/catalog/indexing.c:CatalogTupleDelete` | 定期 `VACUUM` 系统目录 |
| 扩展的 DDL 钩子不触发 | 走了快路径，命令类型不支持事件触发器 | `src/backend/tcop/utility.c:standard_ProcessUtility` | 确认挂的是 `object_access_hook` 还是事件触发器 |
| 改完表结构，别的会话看不到新列 | 失效广播没到达 | `src/backend/access/transam/xact.c:CommitTransaction` | 检查是否有会话卡在长事务里 |

## 19 常见误区

**误区一：「DDL 不走 WAL」。**
走。建新关系的文件页要写整页镜像进 WAL（`src/backend/access/transam/xloginsert.c:log_newpage`），
目录行的改动更要写。DDL 的 WAL 量往往比同规模 DML 大得多。

**误区二：「`DROP TABLE` 只是删一张表」。**
它会沿 `pg_depend` 删掉一整片：索引、序列、视图、TOAST 表、触发器。

**误区三：「`ADD COLUMN` 会重写表」。**
PG 11 之后未必重写。默认值是常量且列不是生成列时，走缺失值机制，不碰数据文件。
但默认值含 `now()` 时仍然重写。

**误区四：「事务回滚了，磁盘文件就跟着没了」。**
文件清理由 smgr 的待删清单负责，在事务收尾阶段做。事务**正常回滚**时文件会被删；
进程被强杀时不会，要等崩溃恢复。

**误区五：「系统目录有专门的存储机制」。**
没有。`pg_class` 就是一张普通表，读它靠 relcache 与 syscache 两级缓存，
写它靠 `CatalogTupleInsert` 这套和用户表共用的原语。

**误区六：「`ALTER TABLE` 是原子的，中途失败表不会变」。**
目录改动是原子的（同一个事务），但**数据重写不是**。重写走的是
「建新表 → 拷数据 → 交换文件」，中途失败会留下 `pg_temp_<oid>` 之类的残留关系。

**误区七：「`CREATE INDEX CONCURRENTLY` 只是慢一点的建索引」。**
它是三种建索引方式里唯一不阻塞写入的，代价是要分三个事务、
要等所有可能持有旧索引列表的事务退出、失败时留下废索引。

## 20 反模式

- **在生产高峰期跑 `ALTER TABLE` 改类型**。它拿 `AccessExclusiveLock`，
  又要全表扫描加全表重写。改类型的安全做法是：加新列 → `UPDATE` →
  加触发器同步 → 切读 → 删旧列，每一步都可回退。
- **用 `DROP TABLE ... CASCADE` 图省事**。执行前先跑一遍
  `SELECT * FROM pg_depend WHERE refobjid = 't'::regclass;` 把范围看清楚。
- **把 DDL 放在长事务里**。事务越长，别人看到的目录状态越旧，
  失效广播堆积也越多。DML 批次可以攒着，DDL 不要。
- **用 `ALTER TABLE ... ALTER COLUMN TYPE` 做类型变更**。它不保证新类型
  能装下旧数据，转换失败时整条语句回滚，代价却已经付了（那次全表扫描）。
- **在扩展里用 `ProcessUtility_hook` 做对象级的事**。命令级钩子拿不到
  「对象刚被创建」这种精确事件，`object_access_hook` 才是干这个的。
- **在代码里假设「`ALTER TABLE ADD COLUMN` 很快」**。它不重写了，但锁照拿，
  `AccessExclusiveLock` 照挡。

## 21 源码引用索引

| 主题 | 文件:行 | 说明 |
| --- | --- | --- |
| 解析树外层 | `src/include/nodes/parsenodes.h:RawStmt` | `RawStmt` |
| `CREATE TABLE` 节点 | `src/include/nodes/parsenodes.h:CreateStmt` | `CreateStmt` |
| `ALTER TABLE` 节点 | `src/include/nodes/parsenodes.h:AlterTableStmt` | `AlterTableStmt` |
| `CREATE INDEX` 节点 | `src/include/nodes/parsenodes.h:IndexStmt` | `IndexStmt` |
| utility 字段 | `src/include/nodes/parsenodes.h:utilityStmt` | `Query.utilityStmt` |
| utility 字段 | `src/include/nodes/plannodes.h:utilityStmt` | `PlannedStmt.utilityStmt` |
| 分派入口 | `src/backend/tcop/utility.c:ProcessUtility` | `ProcessUtility` |
| 分派 hook | `src/include/tcop/utility.h:ProcessUtility_hook` | `ProcessUtility_hook` |
| 执行上下文 | `src/include/tcop/utility.h:PROCESS_UTILITY_TOPLEVEL` | `ProcessUtilityContext` |
| 分派主体 | `src/backend/tcop/utility.c:standard_ProcessUtility` | `standard_ProcessUtility` |
| 读写/并行守卫 | 同上 | `ClassifyUtilityCommandAsReadOnly` 调用点 |
| 并行禁令 | `src/backend/tcop/utility.c:PreventCommandIfParallelMode` | `PreventCommandIfParallelMode` |
| 慢路径 | `src/backend/tcop/utility.c:ProcessUtilitySlow` | `ProcessUtilitySlow` |
| 事件触发器 | 同上 | `EventTriggerDDLCommandStart` |
| `CREATE` 分支 | 同上 | `T_CreateStmt` |
| `ALTER` 分支 | 同上 | `T_AlterTableStmt` |
| `INDEX` 分支 | 同上 | `T_IndexStmt` |
| `DROP`/`RENAME` 分支 | 同上 | `T_DropStmt` / `T_RenameStmt` |
| Portal 执行 | `src/backend/tcop/pquery.c:PortalRunUtility` | `PortalRunUtility` |
| ALTER 子命令回跳 | `src/backend/tcop/utility.c:ProcessUtilityForAlterTable` | `ProcessUtilityForAlterTable` |
| 内嵌查询提取 | `src/backend/tcop/utility.c:UtilityContainsQuery` | `UtilityContainsQuery` |
| 节点支持生成 | `src/backend/nodes/gen_node_support.pl` | 输入文件表 |
| 只生成 nodetag 的白名单 | `src/backend/nodes/gen_node_support.pl` | `nodetag_only_files` |
| 读写函数生成 | `src/backend/nodes/gen_node_support.pl` | 生成循环 |
| 节点支持说明 | `src/backend/nodes/README` | 读写函数的用途与过时之处 |
| 两阶段提交文件格式 | `src/backend/access/transam/twophase.c` | 状态文件里没有查询文本 |
| 目录插入 | `src/backend/catalog/indexing.c:CatalogTupleInsert` | `CatalogTupleInsert` |
| 目录更新 | `src/backend/catalog/indexing.c:CatalogTupleUpdate` | `CatalogTupleUpdate` |
| 目录删除 | `src/backend/catalog/indexing.c:CatalogTupleDelete` | `CatalogTupleDelete` |
| 目录索引同步 | `src/backend/catalog/indexing.c:CatalogIndexInsert` | `CatalogIndexInsert` |
| 建表主流程 | `src/backend/catalog/heap.c:heap_create_with_catalog` | `heap_create_with_catalog` |
| 先建文件 | 同上 | `heap_create` 调用点 |
| 写 pg_class | 同上 | `AddNewRelationTuple` 调用点 |
| 写 pg_attribute | 同上 | `AddNewAttributeTuples` 调用点 |
| 记依赖 | 同上 | 依赖记录段落 |
| 创建后钩子 | 同上 | `InvokeObjectPostCreateHookArg` |
| 存缺失值 | `src/backend/catalog/heap.c:StoreAttrMissingVal` | `StoreAttrMissingVal` |
| 清缺失值 | `src/backend/catalog/heap.c:RelationClearMissing` | `RelationClearMissing` |
| ALTER 三阶段 | `src/backend/commands/tablecmds.c:ATController` | `ATController` |
| 十三趟 | `src/backend/commands/tablecmds.c:AlterTablePass` | `AlterTablePass` |
| 队列结构 | `src/backend/commands/tablecmds.c:AlteredTableInfo` | `AlteredTableInfo` |
| 锁级别 | `src/backend/commands/tablecmds.c:AlterTableGetLockLevel` | `AlterTableGetLockLevel` |
| 缺失值判定 | `src/backend/commands/tablecmds.c:ATExecAddColumn` | 易变函数等条件 |
| 重写判定 | `src/backend/commands/tablecmds.c:ATRewriteTables` | `tab->rewrite` |
| 新表创建 | `src/backend/commands/cluster.c:make_new_heap` | `make_new_heap` |
| 文件交换 | `src/backend/commands/cluster.c:finish_heap_swap` | `finish_heap_swap` |
| 依赖类型 | `src/include/catalog/dependency.h:DependencyType` | `DependencyType` |
| 依赖表结构 | `src/include/catalog/pg_depend.h:CATALOG` | `FormData_pg_depend` |
| 级联删除 | `src/backend/catalog/dependency.c:performDeletion` | `performDeletion` |
| 依赖查找 | `src/backend/catalog/dependency.c:findDependentObjects` | `findDependentObjects` |
| 删单个对象 | `src/backend/catalog/dependency.c:deleteOneObject` | `deleteOneObject` |
| 写依赖 | `src/backend/catalog/pg_depend.c:recordDependencyOn` | `recordDependencyOn` |
| 索引对表的依赖 | `src/backend/catalog/index.c:index_create` | `DEPENDENCY_AUTO` |
| 删关系 | `src/backend/commands/tablecmds.c:RemoveRelations` | `RemoveRelations` |
| WAL 整页镜像 | `src/backend/access/transam/xloginsert.c:log_newpage` | `log_newpage` |
| 提交主流程 | `src/backend/access/transam/xact.c:CommitTransaction` | `CommitTransaction` |
| 提交记录 | 同上 | `RecordTransactionCommit` |
| 失效广播 | 同上 | `AtEOXact_Inval` |
| 待删文件 | 同上 | `smgrDoPendingDeletes` |
| 事务块禁令 | `src/backend/access/transam/xact.c:PreventInTransactionBlock` | `PreventInTransactionBlock` |
| 并发建索引 | `src/backend/commands/indexcmds.c:DefineIndex` | `DefineIndex` |
| 并发建索引第一段 | 同上 | `CommitTransactionCommand` |
| 对象访问钩子 | `src/include/catalog/objectaccess.h:object_access_hook` | `object_access_hook` |
| 钩子事件类型 | `src/include/catalog/objectaccess.h:ObjectAccessType` | `ObjectAccessType` |

## 22 核心机制总结

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| DDL 走的是哪条路 | 查询的一个分支：解析树按节点类型分派，不进优化器 | `src/backend/tcop/utility.c:standard_ProcessUtility` |
| 分派入口 | `ProcessUtility` → hook → `standard_ProcessUtility` | `src/backend/tcop/utility.c:ProcessUtility` |
| 快慢路径 | 有事件触发器支持的命令才走 `ProcessUtilitySlow` | `src/backend/tcop/utility.c:ProcessUtilitySlow` |
| PG 18 的 DDL 节点 | 没有 `UtilityStmt` 包装，各语句是独立节点类型 | `src/include/nodes/parsenodes.h:CreateStmt` |
| DDL 能序列化吗 | 能，读写函数由 `gen_node_support.pl` 生成 | `src/backend/nodes/gen_node_support.pl` |
| 核心里谁用它 | 没有人。并行 DDL 被禁、逻辑复制不解码 DDL、2PC 不存查询文本 | `src/backend/access/transam/twophase.c` |
| 目录怎么改 | 三个原语 + 索引同步，和用户表共用一套 | `src/backend/catalog/indexing.c:CatalogTupleInsert` |
| 文件与目录谁先 | 先建文件，再写 `pg_type`/`pg_class`/`pg_attribute` | `src/backend/catalog/heap.c:heap_create_with_catalog` |
| 回滚时文件谁清 | smgr 的待删清单，事务收尾时处理 | `src/backend/access/transam/xact.c:CommitTransaction` |
| ALTER TABLE 几阶段 | 三阶段：考察、改目录、改数据 | `src/backend/commands/tablecmds.c:ATController` |
| 为什么分十三趟 | 约束与索引的重建要往后传播 | `src/backend/commands/tablecmds.c:AlterTablePass` |
| ALTER 拿什么锁 | 多数子命令 `AccessExclusiveLock`，按最坏情况取 | `src/backend/commands/tablecmds.c:AlterTableGetLockLevel` |
| 加列为什么不重写了 | 默认值常量时存进 `attmissingval`，查询时虚拟补上 | `src/backend/catalog/heap.c:StoreAttrMissingVal` |
| 什么情况下还是重写 | 默认值含易变函数、生成列、有域约束 | `src/backend/commands/tablecmds.c:ATExecAddColumn` |
| 重写怎么做 | 建 `pg_temp_<oid>` 新表、拷数据、交换文件、重建索引 | `src/backend/commands/cluster.c:make_new_heap` |
| DROP 为什么连带删 | 索引对表记了 `DEPENDENCY_AUTO`，级联沿 `pg_depend` 走 | `src/backend/catalog/index.c:index_create` |
| DDL 走 WAL 吗 | 走。新建文件的首页要写整页镜像 | `src/backend/access/transam/xloginsert.c:log_newpage` |
| 目录与文件怎么一致 | 同一个事务、同一条 WAL 序列，没有跨资源 2PC | `CommitTransaction` |
| 并发建索引为何禁事务块 | 三段构建要三次提交 | `src/backend/commands/indexcmds.c:DefineIndex` |
| 扩展怎么插手 | 命令级用 `ProcessUtility_hook`，对象级用 `object_access_hook` | `src/include/tcop/utility.h:ProcessUtility_hook` |

## 23 同系列前后文

- 上一篇：[系统目录：一切皆表的实现](../../L08-catalog/learning-path/17-catalog-caches.md)
  —— 元数据缓存讲完，看一条 DDL 怎么从命令分派走到磁盘。
- 下一篇：[WAL 与恢复](../../L09-xlog/learning-path/09-wal-and-recovery.md)
  —— DDL 落盘讲完，看一次提交到底往 WAL 里写了什么。
- 延伸：[查询执行全景](../../L10-executor/learning-path/03-query-pipeline.md)
  —— DDL 是查询链路的一个分支，这里讲的是主干。
- 延伸：[锁与并发](../../L05-access-transam/learning-path/08-locks-and-concurrency.md)
  —— `AccessExclusiveLock` 的语义与排队规则。
- 延伸：[堆与 MVCC](../../L04-access-heap/learning-path/06-heap-and-mvcc.md)
  —— 目录表也是堆，HOT 与可见性规则一样适用。
- 延伸：[存储抽象层](../../L03-storage/learning-path/04-storage-abstraction.md)
  —— smgr 的待删清单与文件生命周期。
- 延伸：[编译调试与代码布局](../../L01-main/learning-path/01-build-and-codebase.md)
  —— 想知道怎么把这棵树跑起来，从这里开始。

## 24 参考资料

- PostgreSQL 官方文档：[Chapter 12. SQL Commands](https://www.postgresql.org/docs/18/sql-commands.html)、
  [DDL 的行为说明](https://www.postgresql.org/docs/18/ddl.html)、
  [ALTER TABLE](https://www.postgresql.org/docs/18/sql-altertable.html)、
  [CREATE INDEX CONCURRENTLY](https://www.postgresql.org/docs/18/sql-createindex.html#SQL-CREATEINDEX-CONCURRENTLY)
- 源码树：REL_18_7（`/work/ai/cwork/postgres-rel18_7`）
- 事件触发器：[Event Triggers](https://www.postgresql.org/docs/18/event-trigger.html)
- 扩展钩子：[Writing Extensions](https://www.postgresql.org/docs/18/extension.html)
- 官方文档给的是**行为契约**——「`ADD COLUMN` 会不会重写表」这种问题，
  文档只给结论，答案在 `src/backend/commands/tablecmds.c:ATExecAddColumn` 那段条件判断里。
