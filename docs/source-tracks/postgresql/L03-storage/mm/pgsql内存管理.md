---
description: "PostgreSQL 18 内存管理源码深挖：palloc/pfree 与 MemoryContext 树的实现、上下文在查询与语句边界上的重置时机、CurrentMemoryContext 的作用，以及 PG 为什么不直接用 malloc。"
---
# pg内存管理

这篇讲 PostgreSQL 的**内存管理**。核心是两件事：`palloc()` / `pfree()` 这对分配器，以及它们背后的 **MemoryContext 上下文树**。

本文针对 **PostgreSQL 18.x**（源码树 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）。行号全部指向这棵树。

## 先看已有的两层：buffer 与 page

内存管理有两层容易混在一起的东西，先分清：

- **buffer**（缓冲块）：磁盘页读进内存后的载体，由缓冲管理器管理，是**共享**的。
- **page**（页）：8192 字节的页内容本身，磁盘上和内存里是同一种结构。

### buffer

- 全局变量

  ```x
  int			nbufs = num_temp_buffers;
  Block	   *LocalBufferBlockPointers = NULL;
  BufferDesc *LocalBufferDescriptors = NULL;
  ```

- 初始化

  ```c
  static void InitLocalBuffers(void){
      int			nbufs = num_temp_buffers;
      LocalBufferDescriptors = (BufferDesc *) calloc(nbufs, sizeof(BufferDesc));
      LocalBufferBlockPointers = (Block *) calloc(nbufs, sizeof(Block));
      ......
  }
  ```

- Block

  ```c
  typedef void *Block;
  ```

- BufferDesc

  ```c
  typedef struct BufferDesc
  {
  	BufferTag	tag;			/* ID of page contained in buffer */
  	int			buf_id;			/* buffer's index number (from 0) */

  	/* state of the tag, containing flags, refcount and usagecount */
  	pg_atomic_uint32 state;

  	int			wait_backend_pgprocno;	/* backend of pin-count waiter */
  	int			freeNext;		/* link in freelist chain */
  	LWLock		content_lock;	/* to lock access to buffer contents */
  } BufferDesc;

  typedef struct buftag
  {
  	RelFileNode rnode;			/* physical relation identifier */
  	ForkNumber	forkNum;
  	BlockNumber blockNum;		/* blknum relative to begin of reln */
  } BufferTag;
  ```

  PG 18 的 `BufferTag` 已经拆成 `spcOid` / `dbOid` / `relNumber` 三段（`src/include/storage/buf_internals.h:buftag`），`BufferDesc` 里也多了 `PgAioWaitRef io_wref` 一项（同文件 `src/include/storage/buf_internals.h:BufferDesc`）。上面贴的是老版本的形状。

### page

- 定义

  ```c
  typedef char *Pointer;
  typedef Pointer Page;
  ```

  PG 18 改成了 `typedef char PageData; typedef PageData *Page;`（`src/include/storage/bufpage.h:PageData`）。

- pageheader

  ```c
  typedef struct PageHeaderData
  {
  	/* XXX LSN is member of *any* block, not only page-organized ones */
  	PageXLogRecPtr pd_lsn;		/* LSN: next byte after last byte of xlog
  								 * record for last change to this page */
  	uint16		pd_checksum;	/* checksum */
  	uint16		pd_flags;		/* flag bits, see below */
  	LocationIndex pd_lower;		/* offset to start of free space */
  	LocationIndex pd_upper;		/* offset to end of free space */
  	LocationIndex pd_special;	/* offset to start of special space */
  	uint16		pd_pagesize_version;
  	TransactionId pd_prune_xid; /* oldest prunable XID, or zero if none */
  	ItemIdData	pd_linp[FLEXIBLE_ARRAY_MEMBER]; /* line pointer array */
  } PageHeaderData;

  typedef PageHeaderData *PageHeader;
  ```

  这行在 PG 18 前后没变（`src/include/storage/bufpage.h:PageHeader`）；变的是上面 `Page` 的定义。

- page与pageheader的关系

  page是一段内存的指针，pageheaderData是page内存最前面的数据,pageheader是指向pageheaderData的指针。

  ```c
  PageHeader	phdr = (PageHeader) page;
  ```

---

## 真正的主题：为什么 PG 不用 malloc

PG 完全可以让所有代码直接调 `malloc()` / `free()`。它没有，代价是多了一整套 `MemoryContext` 机制。这个取舍值得先讲清楚，后面看代码才有意义。

PG 自己的设计文档把理由写得很直白：

> The main advantage of memory contexts over plain use of malloc/free is that the entire contents of a memory context can be freed easily, without having to request freeing of each individual chunk within it. This is both faster and more reliable than per-chunk bookkeeping.

（`src/backend/utils/mmgr/README`）

翻译成工程语言，PG 换到 `malloc()` 会同时失去三样东西：

| 能力 | `malloc/free` | MemoryContext |
| --- | --- | --- |
| 批量释放 | 得挨个 free，漏一个就泄漏 | 一次 reset 整棵树 |
| 生命周期 | 谁分配谁负责，跨函数极难追踪 | 按树挂载，自动继承 |
| 错误路径 | 每个 `errcleanup` 分支都得手动 free | 上下文树整体被删 |

第三行是最关键的。PG 有 `ereport(ERROR)` 这种非局部跳转的错误机制——栈上分配的中间对象如果靠 `pfree()` 释放，错误发生时根本走不到释放语句。MemoryContext 把「释放」这件事从控制流里搬到了数据结构里：只要上下文被挂在树上，错误处理时把树根一删，底下所有内存自动回收。

这也解释了为什么 PG 的内存分配 API 和 C 库不一样（同样出自 `README`）：

- OOM 时 `palloc` 直接 `elog(ERROR)`，**永不返回 NULL**，不需要调用方判空；
- `palloc(0)` 是合法的，返回一个零长度的有效 chunk；
- `pfree` / `repalloc` **不接受 NULL**。

---

## MemoryContext 树

### 上下文是什么

一个 context 就是一块「有名字的内存池 + 一组子 context」。PG 18 有五种实现，通过方法表分派：

```c
// src/backend/utils/mmgr/mcxt.c:47-60
static const MemoryContextMethods mcxt_methods[] = {
	/* aset.c */
	[MCTX_ASET_ID].alloc = AllocSetAlloc,
	[MCTX_ASET_ID].free_p = AllocSetFree,
	[MCTX_ASET_ID].realloc = AllocSetRealloc,
	[MCTX_ASET_ID].reset = AllocSetReset,
	[MCTX_ASET_ID].delete_context = AllocSetDelete,
	[MCTX_ASET_ID].get_chunk_context = AllocSetGetChunkContext,
	[MCTX_ASET_ID].get_chunk_space = AllocSetGetChunkSpace,
	[MCTX_ASET_ID].is_empty = AllocSetIsEmpty,
	[MCTX_ASET_ID].stats = AllocSetStats,
#ifdef MEMORY_CONTEXT_CHECKING
	[MCTX_ASET_ID].check = AllocSetCheck,
#endif
```

`aset`（AllocSet）是默认实现，也是最常用的；`generation` 是为「只分配不释放」的场景优化的；`slab` 面向固定大小对象；`bump` 只前移指针。`MemoryContextMethodID` 这个枚举还特意留了几个空位给 glibc，避免把 libc 的 chunk 误认成 PG 的（`src/include/utils/memutils_internal.h:MemoryContextMethodID`）。

### 创建：MemoryContextCreate 与父子的链接

`MemoryContextCreate` 是所有 context 类型的公共入口，负责把节点挂到树上。它只填通用字段，不分配任何内存——所以它可以在临界区之外安全地被调用（但临界区内不允许创建 context）。

```c
// src/backend/utils/mmgr/mcxt.c:1106-1120
MemoryContextCreate(MemoryContext node,
					NodeTag tag,
					MemoryContextMethodID method_id,
					MemoryContext parent,
					const char *name)
{
	/* Creating new memory contexts is not allowed in a critical section */
	Assert(CritSectionCount == 0);

	/* Validate parent, to help prevent crazy context linkages */
	Assert(parent == NULL || MemoryContextIsValid(parent));
	Assert(node != parent);

	/* Initialize all standard fields of memory context header */
	node->type = tag;
```

挂树的逻辑是「插到父节点的孩子链表头部」：

```c
// src/backend/utils/mmgr/mcxt.c:1120-1148
	node->type = tag;
	node->isReset = true;
	node->methods = &mcxt_methods[method_id];
	node->parent = parent;
	node->firstchild = NULL;
	node->mem_allocated = 0;
	node->prevchild = NULL;
	node->name = name;
	node->ident = NULL;
	node->reset_cbs = NULL;

	/* OK to link node into context tree */
	if (parent)
	{
		node->nextchild = parent->firstchild;
		if (parent->firstchild != NULL)
			parent->firstchild->prevchild = node;
		parent->firstchild = node;
		/* inherit allowInCritSection flag from parent */
		node->allowInCritSection = parent->allowInCritSection;
	}
	else
	{
		node->nextchild = NULL;
		node->allowInCritSection = false;
	}

	VALGRIND_CREATE_MEMPOOL(node, 0, false);
}
```

三个细节值得注意：

1. **`node->isReset = true`** —— 新建的 context 初始是「干净的」，reset 它是空操作。
2. **孩子插在链表头** —— 频繁创建的短命 context 会排在前面，配合「从子到父删除」的策略能更快被回收。
3. **`allowInCritSection` 从父节点继承** —— 允许在临界区分配的能力是沿树向下传播的。

`AllocSetContextCreate` 是最常用的创建入口，它是个宏，额外检查名字必须是编译期常量字符串：

```c
// src/include/utils/memutils.h:111-131
/* aset.c */
extern MemoryContext AllocSetContextCreateInternal(MemoryContext parent,
												   const char *name,
												   Size minContextSize,
												   Size initBlockSize,
												   Size maxBlockSize);

/*
 * This wrapper macro exists to check for non-constant strings used as context
 * names; that's no longer supported.  (Use MemoryContextSetIdentifier if you
 * want to provide a variable identifier.)
 */
#ifdef HAVE__BUILTIN_CONSTANT_P
#define AllocSetContextCreate(parent, name, ...) \
	(StaticAssertExpr(__builtin_constant_p(name), \
					  "memory context names must be constant strings"), \
	 AllocSetContextCreateInternal(parent, name, __VA_ARGS__))
#else
#define AllocSetContextCreate \
	AllocSetContextCreateInternal
#endif
```

为什么要求常量字符串？因为 context 的 `name` 字段直接存指针，PG 不想为它单独分配内存。动态的标识（比如 SQL 语句文本）应该用 `MemoryContextSetIdentifier()`，它会自己 `pstrdup` 一份。

### 分配：palloc 落到哪里

`palloc` 是**当前上下文**的隐式分配。它刻意复制了 `MemoryContextAlloc` 的实现而不是直接调用——注释里写了原因：

```c
// src/backend/utils/mmgr/mcxt.c:1345-1360
void *
palloc(Size size)
{
	/* duplicates MemoryContextAlloc to avoid increased overhead */
	void	   *ret;
	MemoryContext context = CurrentMemoryContext;

	Assert(MemoryContextIsValid(context));
	AssertNotInCriticalSection(context);

	context->isReset = false;

	/*
	 * For efficiency reasons, we purposefully offload the handling of
	 * allocation failures to the MemoryContextMethods implementation as this
	 * allows these checks to be performed only when an actual malloc needs to
```

三个要点：

1. **分配目标是 `CurrentMemoryContext` 这个全局变量**，不需要调用方传参。
2. **`context->isReset = false`** —— 分配即把 context 标记为「脏」，这是后面 reset 能跳过空 context 的依据。
3. **失败检查被下推给 `methods->alloc`** —— 只有真正要向 OS 要内存时才可能失败，这个检查放在热路径上就是浪费。

### 显式分配：MemoryContextAlloc

`palloc` 的显式对应物是 `MemoryContextAlloc(context, size)`——目标 context 由参数给出，不动全局变量。声明在 `src/include/utils/palloc.h:MemoryContextAlloc`：

```c
// src/backend/utils/mmgr/mcxt.c:1191-1215
MemoryContextAlloc(MemoryContext context, Size size)
{
	void	   *ret;

	Assert(MemoryContextIsValid(context));
	AssertNotInCriticalSection(context);

	context->isReset = false;

	/*
	 * For efficiency reasons, we purposefully offload the handling of
	 * allocation failures to the MemoryContextMethods implementation as this
	 * allows these checks to be performed only when an actual malloc needs to
	 * be done to request more memory from the OS.  Additionally, not having
	 * to execute any instructions after this call allows the compiler to use
	 * the sibling call optimization.  If you're considering adding code after
	 * this call, consider making it the responsibility of the 'alloc'
	 * function instead.
	 */
	ret = context->methods->alloc(context, size, 0);

	VALGRIND_MEMPOOL_ALLOC(context, ret, size);

	return ret;
}
```

和 `palloc` 逐行对比，差别只有两处：目标 context 从全局变量换成了参数；其余（`isReset` 标记、失败检查下推、Valgrind 记账）完全一样。

什么时候用它？当代码要往一个**固定的**上下文分配、且不希望依赖调用者此刻处在哪个上下文时。

同一套语义还有几个变体，都是复制一份再各加点修饰：

| 变体 | 多了什么 | 源码位置 |
| --- | --- | --- |
| `MemoryContextAllocZero` | 分配后清零 | `src/backend/utils/mmgr/mcxt.c:MemoryContextAllocZero` |
| `MemoryContextAllocExtended` | 带 flags，支持 `MCXT_ALLOC_HUGE` | `src/backend/utils/mmgr/mcxt.c:MemoryContextAllocExtended` |
| `MemoryContextAllocAligned` | 保证对齐 | `src/backend/utils/mmgr/mcxt.c:MemoryContextAllocAligned` |
| `MemoryContextAllocHuge` | 走 `MCXT_ALLOC_HUGE`，处理超大块 | `src/backend/utils/mmgr/mcxt.c:MemoryContextAllocHuge` |

反过来，PG 内部更常见的写法是「建子 context → `MemoryContextSwitchTo` 进去 → `palloc`」三步走；只有当目标上下文是写死的某个具体对象时，才用得着 `MemoryContextAlloc`。

### CurrentMemoryContext 是什么，为什么要有它

`CurrentMemoryContext` 是一个全局变量，声明在 `palloc.h`：

```c
// src/include/utils/palloc.h:54-59
/*
 * CurrentMemoryContext is the default allocation context for palloc().
 * Avoid accessing it directly!  Instead, use MemoryContextSwitchTo()
 * to change the setting.
 */
extern PGDLLIMPORT MemoryContext CurrentMemoryContext;
```

切换靠一个 inline 函数：

```c
// src/include/utils/palloc.h:136-145
#ifndef FRONTEND
static inline MemoryContext
MemoryContextSwitchTo(MemoryContext context)
{
	MemoryContext old = CurrentMemoryContext;

	CurrentMemoryContext = context;
	return old;
}
#endif							/* FRONTEND */
```

它返回**旧上下文**，所以典型写法是「切进去，干活，切回来」：

```c
	oldcontext = MemoryContextSwitchTo(someContext);
	/* ... 在 someContext 里分配 ... */
	MemoryContextSwitchTo(oldcontext);
```

**为什么用全局变量而不是每个函数都收一个 context 参数？** PG 的 README 给了理由（`README`）：如果强制传参，`copyObject` 这类例程都得加一个 context 参数，函数执行例程返回 pass-by-reference 类型时也一样；更别说那些「内部临时分配、但不返回给调用方」的例程——到处塞「这里有个 context 可用」会淹没代码。

代价是这个设计有坑，README 明确警告（`README`）：

> Only in *very* circumscribed code should it ever point at a context having greater than transaction lifespan, since doing so risks permanent memory leaks.

也就是说，`CurrentMemoryContext` 应当指向**短命**的 context。指向长命的 context 等于制造永久泄漏。

### 释放：pfree 与整树 reset

`pfree` 释放单个 chunk。它通过 chunk 头里编码的 method id 反查出该 chunk 属于哪种 context 实现，然后调对应实现：

```c
// src/backend/utils/mmgr/mcxt.c:1556-1573
 * pfree
 *		Release an allocated chunk.
 */
void
pfree(void *pointer)
{
#ifdef USE_VALGRIND
	MemoryContextMethodID method = GetMemoryChunkMethodID(pointer);
	MemoryContext context = GetMemoryChunkContext(pointer);
#endif

	MCXT_METHOD(pointer, free_p) (pointer);

#ifdef USE_VALGRIND
	if (method != MCTX_ALIGNED_REDIRECT_ID)
		VALGRIND_MEMPOOL_FREE(context, pointer);
#endif
}
```

注意 `MCXT_METHOD(pointer, free_p)`：分派依据来自**指针本身**，不是 `CurrentMemoryContext`。所以 `pfree` 可以释放任何 context 分配的 chunk——这和 `malloc`/`free` 的直觉一致，也是 `README` 专门强调的一点。

而**整棵子树**的释放走 `MemoryContextReset`：

```c
// src/backend/utils/mmgr/mcxt.c:388-400
void
MemoryContextReset(MemoryContext context)
{
	Assert(MemoryContextIsValid(context));

	/* save a function call in common case where there are no children */
	if (context->firstchild != NULL)
		MemoryContextDeleteChildren(context);

	/* save a function call if no pallocs since startup or last reset */
	if (!context->isReset)
		MemoryContextResetOnly(context);
}
```

两个优化：

- **有孩子就先删孩子**（`MemoryContextDeleteChildren`）—— reset 意味着「这棵树里的东西都不要了」，包括子 context 本身。
- **没分配过就什么都不做** —— `isReset` 标志让 reset 一个干净 context 变成 O(1) 空操作。

对比 `MemoryContextDelete`，后者连 context 本身也删掉：

```c
// src/backend/utils/mmgr/mcxt.c:460-494
MemoryContextDelete(MemoryContext context)
{
	MemoryContext curr;

	Assert(MemoryContextIsValid(context));

	/*
	 * Delete subcontexts from the bottom up.
	 *
	 * Note: Do not use recursion here.  A "stack depth limit exceeded" error
	 * would be unpleasant if we're already in the process of cleaning up from
	 * transaction abort.  We also cannot use MemoryContextTraverseNext() here
	 * because we modify the tree as we go.
	 */
	curr = context;
	for (;;)
	{
		MemoryContext parent;

		/* Descend down until we find a leaf context with no children */
		while (curr->firstchild != NULL)
			curr = curr->firstchild;

		/*
		 * We're now at a leaf with no children. Free it and continue from the
		 * parent.  Or if this was the original node, we're all done.
		 */
		parent = curr->parent;
		MemoryContextDeleteOnly(curr);

		if (curr == context)
			break;
		curr = parent;
	}
}
```

这里有个刻意的设计：**不用递归**。注释说明了原因——如果正在处理事务中止，此时递归可能撞上栈深度上限。用循环往下走到叶子、删掉、再回到父亲，是 O(n) 且栈深度恒定的做法。

### AllocSet 的实际行为

`AllocSetReset` 是最常用的 reset 实现。它**保留 keeper block**（和 context 头部共享的那块内存），其余块全部 `free()` 掉：

```c
// src/backend/utils/mmgr/aset.c:562-580
void
AllocSetReset(MemoryContext context)
{
	AllocSet	set = (AllocSet) context;
	AllocBlock	block;
	Size		keepersize PG_USED_FOR_ASSERTS_ONLY;

	Assert(AllocSetIsValid(set));

#ifdef MEMORY_CONTEXT_CHECKING
	/* Check for corruption and leaks before freeing */
	AllocSetCheck(context);
#endif

	/* Remember keeper block size for Assert below */
	keepersize = KeeperBlock(set)->endptr - ((char *) set);

	/* Clear chunk freelists */
	MemSetAligned(set->freelist, 0, sizeof(set->freelist));
```

保留 keeper block 是为了**避免反复 malloc/free 抖动**：per-tuple context 每处理一行就 reset 一次，如果每次都把内存还回 libc 再要回来，就是纯粹的浪费。

对应的 `AllocSetFree`（单 chunk 释放）分两种情况：chunk 独占一整块（external）就直接 `free()` 掉那块；否则挂回 freelist。

```c
// src/backend/utils/mmgr/aset.c:1088-1099
AllocSetFree(void *pointer)
{
	AllocSet	set;
	MemoryChunk *chunk = PointerGetMemoryChunk(pointer);

	/* Allow access to the chunk header. */
	VALGRIND_MAKE_MEM_DEFINED(chunk, ALLOC_CHUNKHDRSZ);

	if (MemoryChunkIsExternal(chunk))
	{
		/* Release single-chunk block. */
		AllocBlock	block = ExternalChunkGetBlock(chunk);
```

---

## 上下文树怎么在查询/语句边界上被重置

这是本篇最实用的一段：**每条语句、每条查询、每个事务，各自有哪层 context 被清空**。

### 树根：TopMemoryContext

一切从根开始：

```c
// src/backend/utils/mmgr/mcxt.c:345-360
MemoryContextInit(void)
{
	Assert(TopMemoryContext == NULL);

	/*
	 * First, initialize TopMemoryContext, which is the parent of all others.
	 */
	TopMemoryContext = AllocSetContextCreate((MemoryContext) NULL,
											 "TopMemoryContext",
											 ALLOCSET_DEFAULT_SIZES);

	/*
	 * Not having any other place to point CurrentMemoryContext, make it point
	 * to TopMemoryContext.  Caller should change this soon!
	 */
	CurrentMemoryContext = TopMemoryContext;
```

`TopMemoryContext` 永远不会被 reset 或 delete——在它上面分配等于 `malloc`（`README`）。`ErrorContext` 是它的第一个孩子，专门给错误处理用。

### 事务边界：TopTransactionContext

事务提交时，`AtCommit_Memory` 把整棵事务 context 树清空：

```c
// src/backend/access/transam/xact.c:1618-1625
	MemoryContextSwitchTo(s->priorContext);

	/*
	 * Release all transaction-local memory.  TopTransactionContext survives
	 * but becomes empty; any sub-contexts go away.
	 */
	Assert(TopTransactionContext != NULL);
	MemoryContextReset(TopTransactionContext);
```

注意 `TopTransactionContext survives but becomes empty` —— **context 对象本身留着，只清内容**。这样下一条语句还能复用同一个 context，不必重新创建。事务中止时走的是同样的逻辑（`src/backend/access/transam/xact.c:AtCleanup_Memory`）。

### 查询边界：MessageContext

backend 主循环每读完一条查询消息，就清一次 `MessageContext`：

```c
// src/backend/tcop/postgres.c:4543-4549
		 * Release storage left over from prior query cycle, and create a new
		 * query input buffer in the cleared MessageContext.
		 */
		MemoryContextSwitchTo(MessageContext);
		MemoryContextReset(MessageContext);

		initStringInfo(&input_message);
```

这是**每条查询**（不是每条语句）的边界。

### 语句边界：per_parsetree_context

一条查询里可能有多条语句（分号分隔）。`exec_simple_query` 为每条语句建一个独立的 context，用完立刻删：

```c
// src/backend/tcop/postgres.c:1179-1188
		if (lnext(parsetree_list, parsetree_item) != NULL)
		{
			per_parsetree_context =
				AllocSetContextCreate(MessageContext,
									  "per-parsetree message context",
									  ALLOCSET_DEFAULT_SIZES);
			oldcontext = MemoryContextSwitchTo(per_parsetree_context);
		}
		else
			oldcontext = MemoryContextSwitchTo(MessageContext);
```

循环末尾删掉它（`src/backend/tcop/postgres.c:exec_simple_query`）。只有最后一条语句走 `MessageContext` 本身，因为 `MessageContext` 马上也要被 reset 了。

### 行边界：ExprContext 的 per-tuple memory

执行器里，表达式求值的临时内存挂在 `ecxt_per_tuple_memory` 上，每处理完一行就 reset：

```c
// src/backend/executor/execUtils.c:443-449
ReScanExprContext(ExprContext *econtext)
{
	/* Call any registered callbacks */
	ShutdownExprContext(econtext, true);

	/* And clean up the memory used */
	MemoryContextReset(econtext->ecxt_per_tuple_memory);
}
```

这是**性能上最关键的一层**：per-tuple context 每行都 reset，如果 reset 还要 malloc/free keeper block，代价就很高——所以 `AllocSetReset` 保留 keeper block 就是为这个场景准备的。

### 边界汇总

| 边界 | 被重置的 context | 源码位置 |
| --- | --- | --- |
| 每行（tuple） | `ecxt_per_tuple_memory` | `src/backend/executor/execUtils.c:ReScanExprContext` |
| 每条语句 | `per-parsetree message context` | `src/backend/tcop/postgres.c:exec_simple_query` |
| 每条查询 | `MessageContext` | `src/backend/tcop/postgres.c:PostgresMain` |
| 每个事务 | `TopTransactionContext` | `src/backend/access/transam/xact.c:AtCommit_Memory` |

层级从短到长，**内层的 context 是外层的子节点**——所以重置外层会连带清掉内层。这也是「错误时不需要逐个清理」的机制来源。

---

## 怎么观察：pg_backend_memory_contexts

PG 18 把内存上下文做成了可查询的视图。它的输出列定义在 `pg_proc.dat` 里：

```c
// src/include/catalog/pg_proc.dat:8561-8566
  proname => 'pg_get_backend_memory_contexts', prorows => '100',
  proretset => 't', provolatile => 'v', proparallel => 'r',
  prorettype => 'record', proargtypes => '',
  proallargtypes => '{text,text,text,int4,_int4,int8,int8,int8,int8,int8}',
  proargmodes => '{o,o,o,o,o,o,o,o,o,o}',
  proargnames => '{name, ident, type, level, path, total_bytes, total_nblocks, free_bytes, free_chunks, used_bytes}',
```

对应的视图：

```sql
-- 列出当前 backend 的上下文树
SELECT name, ident, type, level, total_bytes, used_bytes, free_bytes
FROM pg_backend_memory_contexts
ORDER BY level, name;
```

几个用法：

```sql
-- 找出最占内存的 10 个 context
SELECT name, ident, total_bytes, used_bytes
FROM pg_backend_memory_contexts
ORDER BY total_bytes DESC LIMIT 10;

-- 看 per-tuple 上下文的开销
SELECT name, total_bytes FROM pg_backend_memory_contexts WHERE name = 'ExprContext';
```

想看**别的** backend 的状态，就用信号让它自己打印出来：

```sql
SELECT pg_log_backend_memory_contexts(pid) FROM pg_stat_activity WHERE state = 'active';
```

这个函数发一个 `PROCSIG_LOG_MEMORY_CONTEXT` 信号，backend 收到后在下一个检查点把上下文树打到日志里（`src/backend/utils/adt/mcxtfuncs.c:pg_log_backend_memory_contexts`）。

**验证方法**：跑一条大查询，然后对比查询前后的 `used_bytes`：

```sql
SELECT sum(total_bytes) FROM pg_backend_memory_contexts;  -- 查询前
SELECT count(*) FROM big_table;                          -- 跑一条重查询
SELECT sum(total_bytes) FROM pg_backend_memory_contexts;  -- 查询后
```

如果查询结束后 `used_bytes` 没有回到原来的量级，说明有 context 挂错了位置——这是内存泄漏最常见的形态。

---

## 取舍与代价

### 上下文树 vs 直接 malloc

**取舍**：PG 用「树 + 全局当前上下文」换掉了「显式 free」。

**代价**：

- **每个 chunk 有额外开销**。`palloc` 分配的 chunk 前面有 8 字节头，里面编码了 method id 和 size。`palloc(1)` 实际占掉 16 字节以上。对海量小对象（比如几百万个 16 字节的 tuple），这个开销是实打实的。
- **不能把 palloc 的内存交给 libc**。chunk 头部不是 libc 的格式，`free()` 它会崩。所以任何和外部库交互的内存都只能走 `malloc`。
- **全局变量带来误用风险**。`MemoryContextSwitchTo` 之后忘记切回来，分配就落错地方了。
- **碎片化**。aset 的 freelist 按 size class 组织，小块在大块之间留下空洞。

**收益**：

- 错误路径零成本清理，这是压倒性的。
- 生命周期用树表达，per-tuple / per-statement / per-transaction 几层边界自动成立。
- `pfree` 语义和 `free` 一致，迁移旧代码时心智负担小。

### 为什么用 `MemoryContextSwitchTo` 而不是传参数

前面引了 README 的理由。补充一点：传参数在 C 里其实**更安全**（显式依赖），PG 选全局变量是为了**少写样板**。这是典型的「代码可读性 vs 可验证性」权衡，PG 选了前者，代价是必须靠规范（README:91 的警告）和 review 来兜底。

---

## 坑与校验

**坑 1：以为 `pfree` 只能释放 `CurrentMemoryContext` 里的内存。**
不是。`pfree` 通过 chunk 头反查归属（`MCXT_METHOD(pointer, free_p)`），可以释放任意 context 的 chunk。

**坑 2：以为 `palloc` 可能返回 NULL。**
不会。OOM 直接 `ereport(ERROR)`。判空是多余的——而且会掩盖 bug。

**坑 3：在 `MemoryContextSwitchTo` 之后忘了切回来。**
典型症状是「某个 context 的内存莫名其妙一直涨」。排查方法：

```sql
SELECT name, ident, total_bytes FROM pg_backend_memory_contexts ORDER BY total_bytes DESC LIMIT 10;
```

如果涨的是 `TopTransactionContext` 或某个长命 context，多半就是切回来漏了。

**坑 4：以为 `MemoryContextReset` 会把 context 对象也删掉。**
不会。reset 只清内容、删子 context；**删对象**要显式调 `MemoryContextDelete`。这个区别在长循环里很关键——reset 后 context 还能继续用。

**坑 5：往 `TopMemoryContext` 里分配。**
它永远不会被清，等于永久泄漏。README:185 明确说了这点。

**坑 6：以为 `palloc(0)` 返回 NULL。**
返回有效指针。

**校验清单**：

| 想确认的事 | 怎么做 |
| --- | --- |
| 当前上下文是谁 | `SELECT name FROM pg_backend_memory_contexts WHERE ...`，或 gdb 里 `p CurrentMemoryContext` |
| 内存涨在哪 | `ORDER BY total_bytes DESC` |
| 某个 context 的构成 | `SELECT name, total_bytes, used_bytes, free_bytes, free_chunks FROM pg_backend_memory_contexts WHERE name = '...'` |
| 别的 backend 的情况 | `SELECT pg_log_backend_memory_contexts(pid) FROM pg_stat_activity;` |

用 gdb 现场看也可以：

```bash
gdb -p $(head -1 $PGDATA/postmaster.pid)
(gdb) p CurrentMemoryContext
(gdb) p *CurrentMemoryContext
```

---

## 小结

PG 的内存分配不是 `malloc`，而是一棵**上下文树**。`MemoryContextCreate()` 建节点，`AllocSetContextCreate()` 指定用 aset 做分配器，`palloc()` 往 `CurrentMemoryContext` 里塞。

配套的四个动作是：`MemoryContextSwitchTo()` 换当前节点、`MemoryContextAlloc(context, size)` 显式指定目标节点、`pfree()` 释放单个 chunk、`MemoryContextReset()` 整树清空；连节点一起删是 `MemoryContextDelete()`。

树上的节点和业务边界是对齐的：`TopMemoryContext` 活到进程退出，`TopTransactionContext` 活到事务结束，`MessageContext` 活到一条查询结束，`per_parsetree_context` 活到一条语句结束，`ExprContext` 里的 per-tuple memory 活到一行算完。

内层 context 是外层的子节点，所以重置外层会连带清掉内层——这就是「出错时不必逐个清理」的机制来源。

三个最常踩的点：`MemoryContextSwitchTo()` 之后忘了切回来（内存越涨越快）、往 `TopMemoryContext` 里分配（等于永久泄漏）、以为 `MemoryContextReset()` 会把节点删掉（不会，删节点要显式调 `MemoryContextDelete()`）。

观测入口是 `pg_backend_memory_contexts`——按 `total_bytes` 排序找大头，按 `path` 看归属。

---

# reference

1. 本篇行号对应 PostgreSQL 源码树 `REL_18_7`（commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）里的 `src/backend/utils/mmgr/`（`mcxt.c` / `aset.c` / `portalmem.c`）、`src/include/utils/palloc.h`、`src/include/utils/memutils.h`。
2. PostgreSQL 官方文档 · Database Physical Storage：<https://www.postgresql.org/docs/18/storage.html>
3. PostgreSQL 官方文档 · Resource Consumption：<https://www.postgresql.org/docs/18/runtime-config-resource.html>
