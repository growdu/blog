---
description: "PostgreSQL 18 一条 INSERT 的完整源码路径：从 ExecutePlan 驱动执行器，到 ModifyTable 的 ExecInsert 分阶段处理，再到 table AM 抽象下的 heap_insert 落盘、索引插入与 TOAST 触发路径，含可见性检查与验证方法。"
---
# insert data

本文拆解 PostgreSQL 18 里一条 INSERT 的完整源码路径：从执行器怎么驱动 ModifyTable，
到 `ExecInsert()` 的九个阶段怎么排序，再到 table AM 抽象下 `heap_insert()` 怎么把行写进页里、
索引项怎么插、超长行怎么触发 TOAST。

读完能解释几个常见问题：为什么唯一约束冲突时堆里已经有一行了、
为什么 `t_len` 超过某个值就 TOAST、以及「INSERT 完了」和「落盘了」之间差着什么。

一条数据插入的流程如下：

```mermaid
graph TB
PostgresMain-->exec_simple_query-->PortalRun-->PortalRunMulti-->ProcessQuery-->
    	standard_ExecutorRun-->ExecutePlan-->ExecModifyTable-->ExecInsert-->
    	heapam_tuple_insert-->heap_insert
```

以上流程数据仅仅只是到了内存里面，还没有真正到达磁盘，什么时候进入磁盘还需要BgWriter进程来操作。下面采用自底向上的方式来分析数据的插入及其实现逻辑。

本文针对 **PostgreSQL 18.x**（源码 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）。

PG 18 里 `ExecInsert()` 已经不在 `execMain.c` 而在 `src/backend/executor/nodeModifyTable.c:847`
（`src/backend/executor/execMain.c:2244` 现在只是一句提到 `ExecInsert()` 的注释）。

`heapam_tuple_insert` 则搬到了 `src/backend/access/heap/heapam_handler.c:244`。
下面所有行号都以 PG 18 为准。

## 从一条 SQL 到 ExecInsert：执行器的驱动循环

顶层链路是 `exec_simple_query()` → `PortalRun()` → `PortalRunMulti()` → `ProcessQuery()` →
`standard_ExecutorRun()` → `ExecutePlan()`。落到 `ExecutePlan()` 之后，就是一个「取一行、改一行」的循环：

```c
// src/backend/executor/execMain.c:1719-1727
	for (;;)
	{
		/* Reset the per-output-tuple exprcontext */
		ResetPerTupleExprContext(estate);

		/*
		 * Execute the plan and obtain a tuple
		 */
		slot = ExecProcNode(planstate);
```

`ExecutePlan()` 每次调用 `ExecProcNode()` 只取**一行**。对 INSERT 来说，取到的这一行就是要插入的元组。
`ExecProcNode()` 本身是个宏，最终跳到计划节点自己的 `ExecProcNode` 方法：

```c
// src/include/executor/executor.h:309-316
static inline TupleTableSlot *
ExecProcNode(PlanState *node)
{
	if (node->chgParam != NULL) /* something changed? */
		ExecReScan(node);		/* let ReScan handle this */

	return node->ExecProcNode(node);
}
```

`node->ExecProcNode` 是函数指针，由 `ExecInitNode()` 按计划节点类型设置。
第一次调用时套一层 `ExecProcNodeFirst()`，做一次栈深度检查，之后换成直接调用，省掉一层间接开销：

```c
// src/backend/executor/execProcnode.c:447-457
static TupleTableSlot *
ExecProcNodeFirst(PlanState *node)
{
	/*
	 * Perform stack depth check during the first execution of the node.  We
	 * only do so the first time round because it turns out to not be cheap on
	 * some common architectures (eg. x86).  This relies on the assumption
	 * that ExecProcNode calls for a given plan node will always be made at
	 * roughly the same stack depth.
	 */
	check_stack_depth();
```

对 INSERT 来说，顶层计划节点是 `ModifyTable`，它的方法就是 `ExecModifyTable()`：

```c
// src/backend/executor/nodeModifyTable.c:4214-4221
ExecModifyTable(PlanState *pstate)
{
	ModifyTableState *node = castNode(ModifyTableState, pstate);
	ModifyTableContext context;
	EState	   *estate = node->ps.state;
	CmdType		operation = node->operation;
	ResultRelInfo *resultRelInfo;
	PlanState  *subplanstate;
```

`ExecModifyTable()` 内部是一个 `for (;;)` 循环，从子计划取行，交给 `ExecInsert()`，
再取下一行。**插入多少行，取决于 VALUES 列表或 SELECT 产出多少行** —— 这解释了
为什么 `INSERT ... SELECT` 在执行器看来就是「N 次单行插入」。

### ModifyTable 的 BEFORE STATEMENT 触发器

`ExecModifyTable()` 第一次被调用时，先发 BEFORE STATEMENT 触发器：

```c
// src/backend/executor/nodeModifyTable.c:4253-4260
	/*
	 * On first call, fire BEFORE STATEMENT triggers before proceeding.
	 */
	if (node->fireBSTriggers)
	{
		fireBSTriggers(node);
		node->fireBSTriggers = false;
	}
```

这个标志位只在第一次为真，所以语句级触发器**每条语句只发一次**，
哪怕语句插入了 100 万行。行级触发器则由 `ExecInsert()` 逐行触发。

## ExecInsert：一次插入的九个阶段

`ExecInsert()` 是 INSERT 的核心。它做的是**分阶段处理**，而不是「先插完再检查」：

```c
// src/backend/executor/nodeModifyTable.c:847-857
ExecInsert(ModifyTableContext *context,
		   ResultRelInfo *resultRelInfo,
		   TupleTableSlot *slot,
		   bool canSetTag,
		   TupleTableSlot **inserted_tuple,
		   ResultRelInfo **insert_destrel)
{
	ModifyTableState *mtstate = context->mtstate;
	EState	   *estate = context->estate;
	Relation	resultRelationDesc;
	List	   *recheckIndexes = NIL;
```

这些阶段按顺序是：

| 阶段 | 代码位置 | 做什么 | 失败后果 |
| --- | --- | --- | --- |
| 1. 分区路由 | `src/backend/executor/nodeModifyTable.c:869` | 分区表要先找到目标叶子分区 | 报错 |
| 2. BEFORE ROW 触发器 | `src/backend/executor/nodeModifyTable.c:910` | 触发器可改写这一行 | 返回 `NULL` 则跳过该行 |
| 3. INSTEAD OF 触发器 / 生成列 | `src/backend/executor/nodeModifyTable.c:914` | 视图走 INSTEAD OF；表走生成列计算 | 返回 `NULL` 则跳过 |
| 4. RLS WITH CHECK + 约束检查 | `src/backend/executor/nodeModifyTable.c:1089` | 行安全策略、NOT NULL、CHECK | 报错 |
| 5. 插入堆元组 | `src/backend/executor/nodeModifyTable.c:1233` | 真正写页 | 报错 |
| 6. 插入索引项 | `src/backend/executor/nodeModifyTable.c:1239` | 每个索引一条 | 唯一冲突报错 |
| 7. AFTER ROW 触发器 | `src/backend/executor/nodeModifyTable.c:1281` | 排队，不改数据 | 报错 |
| 8. WITH CHECK OPTION | `src/backend/executor/nodeModifyTable.c:1301` | 父视图的检查选项 | 报错 |
| 9. RETURNING | `src/backend/executor/nodeModifyTable.c:1338` | 计算返回列表 | 报错 |

**顺序很关键**：约束检查在插入**之前**，WITH CHECK OPTION 在插入**之后**。
后者是 SQL 标准的硬性要求 —— 带 `WITH CHECK OPTION` 的视图，行必须先真正写进去，
再检查它是否满足视图条件。PG 的注释直说了这点：

```c
// src/backend/executor/nodeModifyTable.c:1288-1299
	/*
	 * Check any WITH CHECK OPTION constraints from parent views.  We are
	 * required to do this after testing all constraints and uniqueness
	 * violations per the SQL spec, so we do it after actually inserting the
	 * record into the heap and all indexes.
	 *
	 * ExecWithCheckOptions will elog(ERROR) if a violation is found, so the
	 * tuple will never be seen, if it violates the WITH CHECK OPTION.
	 *
	 * ExecWithCheckOptions() will skip any WCOs which are not of the kind we
	 * are looking for at this point.
	 */
```

### 阶段 2：BEFORE ROW 触发器

```c
// src/backend/executor/nodeModifyTable.c:894-905
	/*
	 * BEFORE ROW INSERT Triggers.
	 *
	 * Note: We fire BEFORE ROW TRIGGERS for every attempted insertion in an
	 * INSERT ... ON CONFLICT statement.  We cannot check for constraint
	 * violations before firing these triggers, because they can change the
	 * values to insert.  Also, they can run arbitrary user-defined code with
	 * side-effects that we can't cancel by just not inserting the tuple.
	 */
	if (resultRelInfo->ri_TrigDesc &&
		resultRelInfo->ri_TrigDesc->trig_insert_before_row)
	{
```

注意注释里的两句话。第一句解释了为什么 BEFORE ROW 触发器在约束检查**之前**：
触发器可以改值，值变了约束结果就变了。第二句解释了为什么 `ON CONFLICT` 也会触发它：
即使最终冲突后走了 `DO NOTHING` 不插入，BEFORE 触发器的副作用已经产生了，无法回退。

### 阶段 5 与 6：堆元组与索引项

普通插入路径非常短：

```c
// src/backend/executor/nodeModifyTable.c:1230-1243
		else
		{
			/* insert the tuple normally */
			table_tuple_insert(resultRelationDesc, slot,
							   estate->es_output_cid,
							   0, NULL);

			/* insert index entries for tuple */
			if (resultRelInfo->ri_NumIndices > 0)
				recheckIndexes = ExecInsertIndexTuples(resultRelInfo,
													   slot, estate, false,
													   false, NULL, NIL,
													   false);
		}
```

**堆先插，索引后插**。这个顺序有个直接后果：唯一约束冲突报错时，
堆元组**已经写进页里了**（只不过事务回滚会把它标成死元组）。
这也意味着唯一索引的检查不是「插之前查一下」，而是「插的时候撞上了」。

`ON CONFLICT` 走的是另一条路 —— 猜测插入（speculative insertion）：

```c
// src/backend/executor/nodeModifyTable.c:1190-1202
			/* insert the tuple, with the speculative token */
			table_tuple_insert_speculative(resultRelationDesc, slot,
										   estate->es_output_cid,
										   0,
										   NULL,
										   specToken);

			/* insert index entries for tuple */
			recheckIndexes = ExecInsertIndexTuples(resultRelInfo,
												   slot, estate, false, true,
												   &specConflict,
												   arbiterIndexes,
												   false);
```

猜测插入的元组带一个「尚未决定」的标记，其他会话可以看到它但要等这个会话表态。
如果发现冲突，就回退重来；没冲突就转正成普通元组。
这个机制让 `INSERT ... ON CONFLICT DO NOTHING` 不用先做一次「查一下在不在」的全表扫描。

## 表 AM 抽象：table_tuple_insert 到 heap_insert

PG 12 以后，访问方法被抽象成了 **table AM**（access method）。执行器不再直接调用 `heap_insert`，
而是调用 `table_tuple_insert()`，后者通过 `rel->rd_tableam->tuple_insert` 跳到具体的实现。

```c
// src/include/access/tableam.h:1366-1372
static inline void
table_tuple_insert(Relation rel, TupleTableSlot *slot, CommandId cid,
				   int options, struct BulkInsertStateData *bistate)
{
	rel->rd_tableam->tuple_insert(rel, slot, cid, options,
								  bistate);
}
```

堆 AM 的实现是 `heapam_tuple_insert()`，它做一件 `heap_insert()` 不做的事 ——
把 slot 展开成堆元组，再把结果 TID 拷回 slot：

```c
// src/backend/access/heap/heapam_handler.c:244-256
heapam_tuple_insert(Relation relation, TupleTableSlot *slot, CommandId cid,
					int options, BulkInsertState bistate)
{
	bool		shouldFree = true;
	HeapTuple	tuple = ExecFetchSlotHeapTuple(slot, true, &shouldFree);

	/* Update the tuple with table oid */
	slot->tts_tableOid = RelationGetRelid(relation);
	tuple->t_tableOid = slot->tts_tableOid;

	/* Perform the insertion, and copy the resulting ItemPointer */
	heap_insert(relation, tuple, cid, options, bistate);
	ItemPointerCopy(&tuple->t_self, &slot->tts_tid);
```

注意 `ItemPointerCopy` 这一步：`heap_insert()` 会把元组落在哪个页哪个槽位写回 `tup->t_self`，
执行器需要靠它知道新行的物理位置（`ctid`）。

## heap_insert：真正把行写进页里

```c
// src/backend/access/heap/heapam.c:2082-2089
void
heap_insert(Relation relation, HeapTuple tup, CommandId cid,
			int options, BulkInsertState bistate)
{
	TransactionId xid = GetCurrentTransactionId();
	HeapTuple	heaptup;
	Buffer		buffer;
	Page		page;
```

插入需要提供五个参数，需重点关注以下四个，因为这四个是数据模型的重要数据结构。

- Relation

  ```c
  // src/include/utils/rel.h:55-66
  typedef struct RelationData
  {
  	RelFileLocator rd_locator;	/* relation physical identifier */
  	SMgrRelation rd_smgr;		/* cached file handle, or NULL */
  	int			rd_refcnt;		/* reference count */
  	ProcNumber	rd_backend;		/* owning backend's proc number, if temp rel */
  	bool		rd_islocaltemp; /* rel is a temp rel of this session */
  	bool		rd_isnailed;	/* rel is nailed in cache */
  	bool		rd_isvalid;		/* relcache entry is valid */
  	bool		rd_indexvalid;	/* is rd_indexlist valid? (also rd_pkindex and
  								 * rd_replidindex) */
  	bool		rd_statvalid;	/* is rd_statlist valid? */
  ```

  （原文写的是 `RelFileNode rd_node` 与 `BackendId rd_backend`，PG 18 里其实已经改成
  `RelFileLocator rd_locator` 与 `ProcNumber rd_backend` —— 前者是 PG 16 的改名，
  后者是 PG 17 把 `BackendId` 换成 0 起始的 `ProcNumber`。）

  可以看到，成员非常多，此处我们先暂时关心其内部细节。只要知道这是个关系上下文，
  里面存储了很多的上下文信息，数据插入到什么地方与 RelationData 紧密相关。

- HeapTuple

  ```c
  // src/include/access/htup.h:62-69
  typedef struct HeapTupleData
  {
  	uint32		t_len;			/* length of *t_data */
  	ItemPointerData t_self;		/* SelfItemPointer */
  	Oid			t_tableOid;		/* table the tuple came from */
  #define FIELDNO_HEAPTUPLEDATA_DATA 3
  	HeapTupleHeader t_data;		/* -> tuple header and data */
  } HeapTupleData;
  ```

- CommandId

- BulkInsertState

`heap_insert()` 的核心是五步：

1. **`heap_prepare_insert()`**：填元组头（xmin、cid），可能触发 TOAST。
2. **`RelationGetBufferForTuple()`**：找一个放得下这一行的页，必要时扩展关系。
3. **`CheckForSerializableConflictIn()`**：可串行化隔离级别下的冲突检查。
4. **`RelationPutHeapTuple()`**：真正写进页（临界区内）。
5. **WAL 记录**：如果关系需要 WAL，记一条 `XLOG_HEAP_INSERT`。

### 第 1 步：填元组头

```c
// src/backend/access/heap/heapam.c:2100-2106
	/*
	 * Fill in tuple header fields and toast the tuple if necessary.
	 *
	 * Note: below this point, heaptup is the data we actually intend to store
	 * into the relation; tup is the caller's original untoasted data.
	 */
	heaptup = heap_prepare_insert(relation, tup, xid, cid, options);
```

`heap_prepare_insert()` 里最关键的是把 xmin 设为当前事务 ID：

```c
// src/backend/access/heap/heapam.c:2314-2321
	/* don't need to unset HEAP_IS_DATUM, it's part of HEAP_XACT_MASK */

	tup->t_data->t_infomask &= ~(HEAP_XACT_MASK);
	tup->t_data->t_infomask2 &= ~(HEAP2_XACT_MASK);
	tup->t_data->t_infomask |= HEAP_XMAX_INVALID;
	HeapTupleHeaderSetXmin(tup->t_data, xid);
	if (options & HEAP_INSERT_FROZEN)
		HeapTupleHeaderSetXminFrozen(tup->t_data);
```

`HEAP_XMAX_INVALID` 表示这一行还没有被删改过。`HEAP_INSERT_FROZEN` 用于
`COPY FREEZE` 和表创建时的批量预填 —— 把 xmin 冻结成 FrozenTransactionId，
这样 vacuum 就不必再看这行的 xmin。

### TOAST 的触发点

TOAST 的判断就在 `heap_prepare_insert()` 里，条件很直白：

```c
// src/backend/access/heap/heapam.c:2327-2341
	/*
	 * If the new tuple is too big for storage or contains already toasted
	 * out-of-line attributes from some other relation, invoke the toaster.
	 */
	if (relation->rd_rel->relkind != RELKIND_RELATION &&
		relation->rd_rel->relkind != RELKIND_MATVIEW)
	{
		/* toast table entries should never be recursively toasted */
		Assert(!HeapTupleHasExternal(tup));
		return tup;
	}
	else if (HeapTupleHasExternal(tup) || tup->t_len > TOAST_TUPLE_THRESHOLD)
		return heap_toast_insert_or_update(relation, tup, NULL, options);
	else
		return tup;
```

两个要点：
- 只有普通表和物化视图会走 TOAST；TOAST 表自身**不会**递归 TOAST。
- 触发条件是 `t_len > TOAST_TUPLE_THRESHOLD` **或** 元组里已经有外部存储的属性。

`TOAST_TUPLE_THRESHOLD` 的定义是「一页能装下多少条 TOAST 元组」：

```c
// src/include/access/heaptoast.h:48-48
#define TOAST_TUPLE_THRESHOLD	MaximumBytesPerTuple(TOAST_TUPLES_PER_PAGE)
```

阈值不是 8KB 整。一个 8KB 的页要留给页头和行指针，实际能装的元组更小。
所以「一行 TEXT 超过 2KB 就可能 TOAST」这个说法是近似值，实际阈值取决于
`TOAST_TUPLES_PER_PAGE` 和元组自身的头部开销。

### 第 2 步：找页

```c
// src/backend/access/heap/heapam.c:2108-2116
	/*
	 * Find buffer to insert this tuple into.  If the page is all visible,
	 * this will also pin the requisite visibility map page.
	 */
	buffer = RelationGetBufferForTuple(relation, heaptup->t_len,
									   InvalidBuffer, options, bistate,
									   &vmbuffer, NULL,
									   0);
	page = BufferGetPage(buffer);
```

`RelationGetBufferForTuple()` 住在 `src/backend/access/heap/hio.c:505`（不在 heapam.c 里）。
它做三件事：算目标空闲空间（受 fillfactor 影响）、用 FSM 找候选页、装不下就扩展关系。

过大的行在这里就被挡掉了：

```c
// src/backend/access/heap/hio.c:532-539
	/*
	 * If we're gonna fail for oversize tuple, do it right away
	 */
	if (len > MaxHeapTupleSize)
		ereport(ERROR,
				(errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
				 errmsg("row is too big: size %zu, maximum size %zu",
						len, MaxHeapTupleSize)));
```

`MaxHeapTupleSize` 是页大小减去页头和一个行指针：

```c
// src/include/access/htup_details.h:769-769
#define MaxHeapTupleSize  (BLCKSZ - MAXALIGN(SizeOfPageHeaderData + sizeof(ItemIdData)))
```

**这一行是 TOAST 存在的原因**：单行无论如何塞不进一页，所以超长行必须拆开存到 TOAST 表里。

### 第 4 步：真正写页

```c
// src/backend/access/heap/heapam.c:2142-2146
	/* NO EREPORT(ERROR) from here till changes are logged */
	START_CRIT_SECTION();

	RelationPutHeapTuple(relation, buffer, heaptup,
						 (options & HEAP_INSERT_SPECULATIVE) != 0);
```

临界区（`START_CRIT_SECTION`）里的约束是：**不许抛 ERROR**。
因为此时页已经被改了一半，中途报错会留下一个不一致的页。
代码注释 `NO EREPORT(ERROR) from here till changes are logged` 就是这条铁律。

如果这一页之前是「全部可见」的（all-visible），插入会清掉这个标志：

```c
// src/backend/access/heap/heapam.c:2148-2157
	if (clear_all_visible)
	{
		/* It's possible the VM bits were already clear */
		if (visibilitymap_clear_locked(relation,
									   ItemPointerGetBlockNumber(&(heaptup->t_self)),
									   vmbuffer, VISIBILITYMAP_VALID_BITS))
			vmbuffer_modified = true;

		PageClearAllVisible(page);
	}
```

可见性映射（visibility map）的作用是让扫描能跳过「整页都可见」的页。
插入了新行，页就不再全部可见了 —— 这个标记必须清掉，否则后续扫描会漏掉新行。

### 第 5 步：WAL

```c
// src/backend/access/heap/heapam.c:2172-2186
	/* XLOG stuff */
	if (RelationNeedsWAL(relation))
	{
		xl_heap_insert xlrec;
		xl_heap_header xlhdr;
		XLogRecPtr	recptr;
		uint8		info = XLOG_HEAP_INSERT;
		int			bufflags = 0;

		/*
		 * If this is a catalog, we need to transmit combo CIDs to properly
		 * decode, so log that as well.
		 */
		if (RelationIsAccessibleInLogicalDecoding(relation))
			log_heap_new_cid(relation, heaptup);
```

`RelationNeedsWAL()` 为假的情况是：临时表、未初始化表（`UNLOGGED`）。
所以 `CREATE UNLOGGED TABLE` 少了一次 WAL 写，这是它的主要收益。

整条 WAL 记录的结构是「元组头 + 元组数据」，并带上页的 LSN：

```c
// src/backend/access/heap/heapam.c:2235-2242
		XLogRegisterBuffer(HEAP_INSERT_BLKREF_HEAP, buffer,
						   REGBUF_STANDARD | bufflags);
		XLogRegisterBufData(HEAP_INSERT_BLKREF_HEAP, &xlhdr,
							SizeOfHeapHeader);
		/* PG73FORMAT: write bitmap [+ padding] [+ oid] + data */
		XLogRegisterBufData(HEAP_INSERT_BLKREF_HEAP,
							(char *) heaptup->t_data + SizeofHeapTupleHeader,
							heaptup->t_len - SizeofHeapTupleHeader);
```

这里有个性能细节：WAL 里只记了**元组本身**，没记整个页。
页的其他部分由 WAL 重放时的页镜像（full page image）保证。
只有「这一页是该页的第一个元组」时才退化成记整页：

```c
// src/backend/access/heap/heapam.c:2188-2198
		/*
		 * If this is the single and first tuple on page, we can reinit the
		 * page instead of restoring the whole thing.  Set flag, and hide
		 * buffer references from XLogInsert.
		 */
		if (ItemPointerGetOffsetNumber(&(heaptup->t_self)) == FirstOffsetNumber &&
			PageGetMaxOffsetNumber(page) == FirstOffsetNumber)
		{
			info |= XLOG_HEAP_INIT_PAGE;
			bufflags |= REGBUF_WILL_INIT;
		}
```

### PageAddItemExtended：行是怎么放进页里的

题面里的 `PageAddItemExtended` 是页级操作。`RelationPutHeapTuple()` 最终调用它，
把元组数据塞到页的空闲空间里：

```c
// src/backend/storage/page/bufpage.c:193-202
PageAddItemExtended(Page page,
					Item item,
					Size size,
					OffsetNumber offsetNumber,
					int flags)
{
	PageHeader	phdr = (PageHeader) page;
	Size		alignedSize;
	int			lower;
	int			upper;
```

它一上来就检查页指针是否合法，坏了直接 PANIC：

```c
// src/backend/storage/page/bufpage.c:207-217
	/*
	 * Be wary about corrupted page pointers
	 */
	if (phdr->pd_lower < SizeOfPageHeaderData ||
		phdr->pd_lower > phdr->pd_upper ||
		phdr->pd_upper > phdr->pd_special ||
		phdr->pd_special > BLCKSZ)
		ereport(PANIC,
				(errcode(ERRCODE_DATA_CORRUPTED),
				 errmsg("corrupted page pointers: lower = %u, upper = %u, special = %u",
						phdr->pd_lower, phdr->pd_upper, phdr->pd_special)));
```

页的结构是四个指针把页分成几段：`pd_lower` 是行指针数组的末尾，
`pd_upper` 是数据区的起点，`pd_special` 是特殊空间（索引页的元页）的末尾。
插入一行要做两件事：在 `pd_lower` 之前加一个行指针，在 `pd_upper` 之前放数据，
然后把 `pd_lower` 往上推、`pd_upper` 往下压。

关于 `PageAddItem` 宏和 `PageAddItemExtended` 的区别：

```c
// src/include/storage/bufpage.h:473-476
#define PageAddItem(page, item, size, offsetNumber, overwrite, is_heap) \
	PageAddItemExtended(page, item, size, offsetNumber, \
						((overwrite) ? PAI_OVERWRITE : 0) | \
						((is_heap) ? PAI_IS_HEAP : 0))
```

`is_heap` 参数不是 PG 18 新增的（PG 10 就有），它的作用是限制堆页的行指针数量：

```c
// src/backend/storage/page/bufpage.c:296-301
	/* Reject placing items beyond heap boundary, if heap */
	if ((flags & PAI_IS_HEAP) != 0 && offsetNumber > MaxHeapTuplesPerPage)
	{
		elog(WARNING, "can't put more than MaxHeapTuplesPerPage items in a heap page");
		return InvalidOffsetNumber;
	}
```

`MaxHeapTuplesPerPage` 是按最小行尺寸算出来的上限，超过就发 WARNING 而不是 ERROR ——
所以堆页的行指针数组永远不会被撑破。

PG 18 真正改的是 `Page` 这个类型本身：从 `typedef Pointer Page` 变成
`typedef char PageData; typedef PageData *Page`，把「页数据」和「页指针」拆成两个类型，
同时 `PageIsVerified()` 的签名也变了。

## 索引插入：ExecInsertIndexTuples

堆元组写完后，索引项由 `ExecInsertIndexTuples()` 插入：

```c
// src/backend/executor/execIndexing.c:310-323
List *
ExecInsertIndexTuples(ResultRelInfo *resultRelInfo,
					  TupleTableSlot *slot,
					  EState *estate,
					  bool update,
					  bool noDupErr,
					  bool *specConflict,
					  List *arbiterIndexes,
					  bool onlySummarizing)
{
	ItemPointer tupleid = &slot->tts_tid;
	List	   *result = NIL;
	int			i;
	int			numIndices;
```

内部对每个索引循环，先算索引键值，再调索引 AM：

```c
// src/backend/executor/execIndexing.c:402-410
		/*
		 * FormIndexDatum fills in its values and isnull parameters with the
		 * appropriate values for the column(s) of the index.
		 */
		FormIndexDatum(indexInfo,
					   slot,
					   estate,
					   values,
					   isnull);
```

唯一性检查的策略分四档，取决于索引类型、是否立即检查、是否 `ON CONFLICT`：

```c
// src/backend/executor/execIndexing.c:431-438
		if (!indexRelation->rd_index->indisunique)
			checkUnique = UNIQUE_CHECK_NO;
		else if (applyNoDupErr)
			checkUnique = UNIQUE_CHECK_PARTIAL;
		else if (indexRelation->rd_index->indimmediate)
			checkUnique = UNIQUE_CHECK_YES;
		else
			checkUnique = UNIQUE_CHECK_PARTIAL;
```

- `UNIQUE_CHECK_NO`：不是唯一索引，不查。
- `UNIQUE_CHECK_YES`：普通唯一索引且立即检查 —— 冲突直接报错。
- `UNIQUE_CHECK_PARTIAL`：延迟唯一约束，或 `ON CONFLICT` 的仲裁索引 —— 只报「可能冲突」，最终判定推后。

`index_insert()` 把活交给索引 AM：

```c
// src/backend/access/index/indexam.c:212-234
bool
index_insert(Relation indexRelation,
			 Datum *values,
				bool *isnull,
			 ItemPointer heap_t_ctid,
			 Relation heapRelation,
			 IndexUniqueCheck checkUnique,
			 bool indexUnchanged,
			 IndexInfo *indexInfo)
{
	RELATION_CHECKS;
	CHECK_REL_PROCEDURE(aminsert);

	if (!(indexRelation->rd_indam->ampredlocks))
		CheckForSerializableConflictIn(indexRelation,
									   (ItemPointer) NULL,
									   InvalidBlockNumber);

	return indexRelation->rd_indam->aminsert(indexRelation, values, isnull,
											 heap_t_ctid, heapRelation,
											 checkUnique, indexUnchanged,
											 indexInfo);
}
```

索引 AM 与 table AM 是**两套独立抽象**。table AM 的入口是 `rel->rd_tableam->tuple_insert`，
索引 AM 的入口是 `rel->rd_indam->aminsert`。写文章时容易把这两层搞混。

`src/backend/catalog/indexing.c` 里的 `CatalogTupleInsert()` 是给**系统目录**用的
（插 `pg_class`、`pg_attribute` 这类元组），不是普通用户表的索引插入路径。

## 可见性检查：ExecCheckTupleVisible

`ON CONFLICT DO UPDATE` 路径上，PG 需要先锁定冲突行，再确认这行在自己的快照下可见：

```c
// src/backend/executor/nodeModifyTable.c:2865-2878
	/*
	 * Verify that the tuple is visible to our MVCC snapshot if the current
	 * isolation level mandates that.
	 *
	 * It's not sufficient to rely on the check within ExecUpdate() as e.g.
	 * CONFLICT ... WHERE clause may prevent us from reaching that.
	 *
	 * This means we only ever continue when a new command in the current
	 * transaction could see the row, even though in READ COMMITTED mode the
	 * tuple will not be visible according to the current statement's
	 * snapshot.  This is in line with the way UPDATE deals with newer tuple
	 * versions.
	 */
	ExecCheckTupleVisible(context->estate, relation, existing);
```

`ExecCheckTupleVisible()` 本身只做一件事：检查快照隔离下的可见性：

```c
// src/backend/executor/nodeModifyTable.c:363-375
static void
ExecCheckTupleVisible(EState *estate,
					  Relation rel,
					  TupleTableSlot *slot)
{
	if (!IsolationUsesXactSnapshot())
		return;

	if (!table_tuple_satisfies_snapshot(rel, slot, estate->es_snapshot))
	{
		Datum		xminDatum;
		TransactionId xmin;
		bool		isnull;
```

`IsolationUsesXactSnapshot()` 为假时直接返回 —— 也就是说 **READ COMMITTED 下这个检查根本不做**。
只有 REPEATABLE READ 和 SERIALIZABLE 才需要它，因为这两种级别下快照是事务级的。

冲突在自己事务内时不会报序列化失败：

```c
// src/backend/executor/nodeModifyTable.c:381-390
		/*
		 * We should not raise a serialization failure if the conflict is
		 * against a tuple inserted by our own transaction, even if it's not
		 * visible to our snapshot.  (This would happen, for example, if
		 * conflicting keys are proposed for insertion in a single command.)
		 */
		if (!TransactionIdIsCurrentTransactionId(xmin))
			ereport(ERROR,
					(errcode(ERRCODE_T_R_SERIALIZATION_FAILURE),
					 errmsg("could not serialize access due to concurrent update")));
```

同一句 SQL 里插两行相同主键，第二行不会报序列化失败，因为冲突行的 xmin
就是当前事务自己的 ID。

## 取舍与代价：插入路径上的几个选择

| 选择 | 做法 | 代价 |
| --- | --- | --- |
| 约束检查时机 | CHECK / NOT NULL 在插入前，WITH CHECK OPTION 在插入后 | 唯一约束冲突时堆元组已写入页，靠回滚清理 |
| 唯一约束检查 | 立即检查 vs 延迟检查（`DEFERRABLE`） | 立即检查能早报错；延迟检查必须等事务末尾 |
| 冲突处理 | 唯一索引直接报错 vs 猜测插入 | 猜测插入要拿 token、走回退路径，成本更高，但省掉一次扫描 |
| TOAST | 行内存储 vs 行外存储 | 行外存储多一次 TOAST 表写入和多一次读回 |
| 表类型 | 堆表 vs 索引-organized 表 | 索引-organized 表的插入要维护更多索引结构 |

**堆先插、索引后插**这个顺序有个实际后果值得记住：唯一约束冲突报错时，
堆里已经写进去了一行。它不是「脏数据」，事务回滚会把它标成死元组，
但它确实消耗了页空间 —— 一个反复冲突的批量插入会快速膨胀表。
`VACUUM` 才能回收。

**TOAST 的代价**常被低估。一行 1MB 的 TEXT 会变成：TOAST 表里的一条记录（可能还被压缩，
或者被切成多个 chunk），加上堆里一条只存 18 字节指针的元组。
读的时候要多一次 TOAST 表查找，解压还要 CPU。

**猜測插入 vs 先查后插**是另一个明显的取舍。`INSERT ... ON CONFLICT DO NOTHING`
如果用「先 SELECT 查一遍」实现，会有 TOCTOU 竞态 —— 两个并发事务可能都查不到，
然后都插入。PG 用唯一索引的索引插入本身来仲裁，避免了这个竞态。

## 坑与校验

**坑 1：「插进去了」不等于「落盘了」。**
`heap_insert()` 只是把数据写进了**共享缓冲区**。脏页什么时候写回操作系统文件，
由 checkpointer 进程按 checkpoint 间隔决定。事务提交时 WAL 已经落盘（`wal_sync_method`
决定具体同步强度），但数据页本身可能还在内存里。崩溃后靠 WAL 重放恢复。

**坑 2：以为 `t_len > 2000` 就会 TOAST。**
实际阈值是 `TOAST_TUPLE_THRESHOLD`，且判断的是**元组总长**（含头部），
不是单列长度。而且触发 TOAST 的不止超长 —— 已经有外部属性的元组也会走 toaster。

**坑 3：在 `ON CONFLICT` 的冲突分支里找错代码位置。**
`ExecInsert()` 里猜测插入路径（`table_tuple_insert_speculative`）和普通路径
（`table_tuple_insert`）是**两段独立的代码**，不是 if/else 共享尾部。
`goto vlock` 会跳回前面的加锁逻辑重做一遍。

**坑 4：以为 CHECK 约束在插入之后检查。**
CHECK 约束在插入**之前**检查，所以违反 CHECK 的行从来不会进页。
但 WITH CHECK OPTION 在插入之后 —— 这两类错误消息的来源不一样。

### 怎么验证一行真的插进去了

**看堆里的物理位置。** `ctid` 告诉你行在哪个页哪个槽位：

```sql
CREATE TABLE t_probe (id int, v text);
INSERT INTO t_probe VALUES (1, 'hello');

SELECT ctid, id, v FROM t_probe;
```

第一次插入通常落在 `(0,1)` —— 页 0 的第 1 个槽位。
如果表已经有很多行，新行的 `ctid` 页号会更大。

**看页里到底放了多少行。** `pageinspect` 扩展能直接看页结构：

```sql
CREATE EXTENSION IF NOT EXISTS pageinspect;

SELECT lp, lp_offlen, lp_flags, lp_len
FROM heap_page_items(get_raw_page('t_probe', 0))
ORDER BY lp;
```

`lp` 是行指针编号，`lp_offlen` 是行数据长度，`lp_flags` 里能看出这行是否被标记为死元组。
这个视图能直接验证「重复插入冲突后表膨胀」的现象 —— 死元组还在页里占着行指针。

**看 TOAST 有没有发生。** 超长行插入后，原表里只剩一个指针：

```sql
CREATE TABLE t_big (id int, v text);
INSERT INTO t_big VALUES (1, repeat('x', 100000));

SELECT id, length(v), pg_column_size(v) FROM t_big;

SELECT reltoastrelid::regclass FROM pg_class WHERE oid = 't_big'::regclass;
```

`pg_column_size(v)` 返回的是**压缩后**的大小，而 `length(v)` 是解压后的长度。
两个数差得远，说明 TOAST 生效了。

**看插入的实际执行计划。** `EXPLAIN` 能看出是不是走了 `ModifyTable`：

```sql
EXPLAIN (ANALYZE, BUFFERS) INSERT INTO t_probe VALUES (2, 'world');
```

输出里的 `Execution Time` 和 `Buffers` 告诉你这次插入碰了多少个页。

**用 `strace` 确认文件写回。** 想验证「数据什么时候进磁盘」，看 checkpointer 的写 syscall：

```shell
strace -f -e trace=pwrite64,write -p $(head -1 /var/run/postgresql/postmaster.pid) 2>&1 | head -40
```

在 checkpoint 到来之前，一般看不到对堆文件的 `pwrite`。这印证了
「INSERT 只改共享缓冲区，落盘靠 checkpointer」这个说法。

**用 `pg_stat_all_tables` 看累积插入量。**

```sql
SELECT relname, n_tup_ins, n_tup_upd, n_tup_del, n_dead_tup
FROM pg_stat_all_tables
WHERE relname IN ('t_probe', 't_big');
```

`n_tup_ins` 是插入行数，`n_dead_tup` 是死元组数 —— 后者能反映
「唯一冲突反复发生」造成的膨胀。

### 源码入口

| 想看什么 | 文件与行号 |
| --- | --- |
| 执行器主循环 | `src/backend/executor/execMain.c:1676` |
| `ExecProcNode` 宏 | `src/include/executor/executor.h:310` |
| `ExecModifyTable` | `src/backend/executor/nodeModifyTable.c:4214` |
| `ExecInsert` | `src/backend/executor/nodeModifyTable.c:847` |
| `ExecCheckTupleVisible` | `src/backend/executor/nodeModifyTable.c:364` |
| table AM 抽象 | `src/include/access/tableam.h:1367` |
| `heapam_tuple_insert` | `src/backend/access/heap/heapam_handler.c:244` |
| `heap_insert` | `src/backend/access/heap/heapam.c:2083` |
| `heap_prepare_insert` 与 TOAST 判断 | `src/backend/access/heap/heapam.c:2300` |
| `RelationGetBufferForTuple` | `src/backend/access/heap/hio.c:505` |
| `PageAddItemExtended` | `src/backend/storage/page/bufpage.c:193` |
| `ExecInsertIndexTuples` | `src/backend/executor/execIndexing.c:311` |
| `index_insert` | `src/backend/access/index/indexam.c:213` |
| `ExecConstraints` | `src/backend/executor/execMain.c:2000` |
