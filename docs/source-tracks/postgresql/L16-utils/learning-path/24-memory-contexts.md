---
description: "PostgreSQL 的进程私有内存怎么被管：一棵内存上下文树、palloc 与 pfree 落在哪、MemoryContextSwitchTo 的语义、每事务上下文与错误恢复时的内存回收，锚定 REL_18_7 源码。"
tldr: "内存上下文是一棵树：palloc 落在 CurrentMemoryContext 上，SwitchTo 决定下一块内存在哪；事务结束与 ERROR 恢复靠 reset/delete 子树把内存一次性收回。"
difficulty: 3
---

# 内存上下文：进程私有内存怎么被管理

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。进程私有内存的主线：内存上下文树的形状、palloc/pfree/repalloc 的落点、MemoryContextSwitchTo 的语义、每事务上下文与错误恢复时的内存回收、私有堆与共享内存的分工、typcache/relcache 的内存归属。源码锚定 REL_18_7（`/work/ai/cwork/postgres-rel18_7`） | 2026-12-11 |

> 这一章是「PostgreSQL 源码内核」L16 阶段的主线章（L16.1「内存与对象管理」）。
> L16 阶段的其它材料讲注入点、IO 调优、脚本技巧；这一章讲的是**它们脚下那块地**——
> PG 进程里的每一块私有内存，究竟归谁管、什么时候被收走。
>
> 读完这一章，你应该能回答：
>
> 1. PG 为什么不直接用 `malloc`/`free`？替代品是什么？
> 2. `palloc` 出来的内存到底属于哪个上下文？这件事由谁决定？
> 3. 一条语句报 `ERROR` 之后，之前 `palloc` 出去的内存去哪了？
> 4. `ALTER TABLE` 之后，为什么一堆 backend 的内存副本会同时失效？
> 5. 进程私有内存和共享内存的边界划在哪？
>
> 配套源码：REL_18_7（`/work/ai/cwork/postgres-rel18_7`）。行号一律以这棵树为准。
>
> **版本边界**：本章的行号与结论针对 REL_18_7。事务内存那一组函数在
> 这棵树里叫 `AtStart_Memory` / `AtCommit_Memory` / `AtAbort_Memory` /
> `AtCleanup_Memory`（以及 `AtSub*` 变体），**没有** `AtEOXact_Memory` 这类名字；
> 写代码或查资料时按这棵树的名字来。

**一句话主旨**：PG 把「进程私有内存」做成一棵**可整体回收的树**，节点是内存
上下文；分配落在当前上下文，释放靠 reset/delete 整棵子树，于是「事务结束」
与「ERROR 恢复」都能一次性把内存收干净。

**读者起点**：读过 C 的 `malloc`/`free`，知道 `setjmp`/`longjmp` 的基本行为；
PG 内核其它模块没读过也不影响。

---

## 1 为什么 PG 不用 malloc/free

PG 的一台 backend 在一秒钟里能做出几百万次小分配：解析一棵树要分配几十万个
节点，执行一条 `SELECT` 要为每个元组算表达式、拼一份结果集。绝大多数这些
对象是**短命的**——语句结束就该消失。

用 `malloc`/`free` 逐块回收，有两个绕不开的问题：

**第一，记账成本。** `free` 一个指针必须精确知道它是谁分配的、谁负责释放。
PG 这种「谁分配谁释放」的代码里，指针在结构体之间来回传，静态分析很难做，
于是大量代码干脆不释放——泄漏。

**第二，长跳转把栈帧丢了。** PG 的错误处理是 `setjmp`/`longjmp`：`ERROR` 一抛，
C 栈直接跳回 `PG_CATCH`，中间那些栈帧里的 `free()` 根本没机会执行。
用 `malloc` 的话，一次报错就会把半条语句的中间结果全泄漏。

PG 的答案不是「更好地用 malloc」，而是**换一种释放的粒度**：
不逐块释放，而是**整块上下文一次性释放**。`src/backend/utils/mmgr/README`
把这件事讲得很直白：

> The main advantage of memory contexts over plain use of malloc/free is
> that the entire contents of a memory context can be freed easily, without
> having to request freeing of each individual chunk within it.

换句话说：PG 不问「这块内存该还给谁」，只问「**这一批内存该活多久**」。
活多久这件事由**上下文树**表达，由**事务边界**、**语句边界**、**元组边界**
这些天然的时间刻度来驱动。

这条设计的三个后果，本章后面都会落到源码上：

1. 分配走 `palloc`（当前上下文），释放走 `pfree`（按块自己所属的上下文）；
2. 一次事务结束、一次语句结束、一次错误恢复，对应的是一次上下文
   `reset` 或 `delete`，而不是成千上万次 `free`；
3. 「谁拥有这块内存」不再是一个需要逐个指针追踪的问题，而是**它在哪棵树上**。

还有一个容易被忽略的性质：`palloc` 失败时**不返回 NULL**，而是直接
`elog(ERROR)`。README 写得很清楚：

> If out of memory, palloc and repalloc exit via elog(ERROR).  They
> never return NULL, and it is not necessary or useful to test for such
> a result.

所以 PG 的代码里几乎看不到 `if (p == NULL)`。内存耗尽被归类成**普通错误**，
和语法错误一样走 `ERROR` 路径，而不是一个需要调用方分支处理的特殊返回值。

## 2 上下文是什么：一棵树

**内存上下文（memory context）** 是一次分配的「归属单位」。它不是一块内存，
而是一份**归属关系**：谁分配出来的，就归谁管。

上下文之间是**树**（严格说是森林，但实践里只有一棵，以 `TopMemoryContext`
为根）。每个上下文记住三件事：**父亲**、**兄弟**、**孩子**。
数据的形状在 `src/include/nodes/memnodes.h:MemoryContextData`：

```c
// src/include/nodes/memnodes.h:117-134
typedef struct MemoryContextData
{
	pg_node_attr(abstract)		/* there are no nodes of this type */

	NodeTag		type;			/* identifies exact kind of context */
	/* these two fields are placed here to minimize alignment wastage: */
	bool		isReset;		/* T = no space alloced since last reset */
	bool		allowInCritSection; /* allow palloc in critical section */
	Size		mem_allocated;	/* track memory allocated for this context */
	const MemoryContextMethods *methods;	/* virtual function table */
	MemoryContext parent;		/* NULL if no parent (toplevel context) */
	MemoryContext firstchild;	/* head of linked list of children */
	MemoryContext prevchild;	/* previous child of same parent */
	MemoryContext nextchild;	/* next child of same parent */
	const char *name;			/* context name */
	const char *ident;			/* context ID if any */
	MemoryContextCallback *reset_cbs;	/* list of reset/delete callbacks */
} MemoryContextData;
```

几个字段值得逐个说：

- `type` —— 上下文的具体实现种类。PG 有四种：`AllocSetContext`、
  `SlabContext`、`GenerationContext`、`BumpContext`（判定宏见
  `src/include/nodes/memnodes.h:MemoryContextIsValid`）。
- `methods` —— **虚函数表指针**。指向 `MemoryContextMethods`
  （`src/include/nodes/memnodes.h:alloc`），里面是一组函数指针：
  `alloc`、`free_p`、`realloc`、`reset`、`delete_context`、
  `get_chunk_context`、`get_chunk_space`、`is_empty`、`stats`。
  这就是 PG 在 C 里实现「多态」的方式：`MemoryContext` 是抽象基类，
  `MemoryContextData` 是它的公共头，四种实现各自带一块私有数据。
- `parent` / `firstchild` / `prevchild` / `nextchild` —— 构成树。
  兄弟之间是一条**双向链表**（`prevchild` + `nextchild`），
  父亲用 `firstchild` 指向长子。插入一个孩子是 O(1)：插到链表头。
- `isReset` —— 「自上次 reset 以来有没有分配过」。它是 `MemoryContextReset`
  的快路径开关：没分配过就不用真的去清。
- `reset_cbs` —— **reset/delete 回调链表**。这是 PG 9.5 加的能力：
  上下文被清掉之前，先回调一次，用来关文件、放引用计数。
  注册接口在 `src/backend/utils/mmgr/mcxt.c:MemoryContextRegisterResetCallback`。
- `mem_allocated` —— 记账用的字节数，统计时用（`mcxt.c:MemoryContextMemAllocated`）。

`MemoryContext` 这个名字有点误导：它是**指向结构的指针**，不是结构本身。
`src/include/nodes/memnodes.h` 那行注释专门提醒了这件事。

### 1 上下文树长什么样

```mermaid
flowchart TD
    Top["TopMemoryContext<br/>树根，永不 reset"]
    Top --> Err["ErrorContext<br/>常驻 8K 保留空间"]
    Top --> Cache["CacheMemoryContext<br/>relcache / typcache 副本"]
    Top --> Msg["MessageContext<br/>一条前端消息的生命期"]
    Top --> Txn["TopTransactionContext<br/>顶层事务"]
    Top --> Portal["TopPortalContext<br/>portal 管理"]
    Txn --> Cur["CurTransactionContext<br/>子事务另开一棵"]
    Portal --> PCtx["PortalContext<br/>当前 portal"]
    PCtx --> Exe["ExecutorState<br/>一次执行"]
    Exe --> Expr["ExprContext<br/>逐元组重置"]

    style Top fill:#f3f4f6,stroke:#6b7280,color:#000
    style Err fill:#fee2e2,stroke:#b91c1c,color:#000
    style Txn fill:#dbeafe,stroke:#1d4ed8,color:#000
    style Cur fill:#dbeafe,stroke:#1d4ed8,color:#000
    style Exe fill:#dcfce7,stroke:#16a34a,color:#000
    style Expr fill:#dcfce7,stroke:#16a34a,color:#000
```

这张图是本章后面所有内容的骨架：**树上的位置 = 内存的生命期**。
越靠近根，活得越久；越往叶子上，活得越短、越频繁地被回收。

## 3 创建上下文

最常用的创建接口是 `AllocSetContextCreate`，声明在
`src/include/utils/memutils.h:AllocSetContextCreate`。它其实是**一层包装宏**，真正的实现在
`src/backend/utils/mmgr/aset.c:AllocSetContextCreateInternal` 的 `AllocSetContextCreateInternal`：

```c
// src/backend/utils/mmgr/aset.c:390-430
MemoryContext
AllocSetContextCreateInternal(MemoryContext parent,
							  const char *name,
							  Size minContextSize,
							  Size initBlockSize,
							  Size maxBlockSize)
{
	int			freeListIndex;
	Size		firstBlockSize;
	AllocSet	set;
	AllocBlock	block;

	/* ensure MemoryChunk's size is properly maxaligned */
	StaticAssertDecl(ALLOC_CHUNKHDRSZ == MAXALIGN(ALLOC_CHUNKHDRSZ),
					 "sizeof(MemoryChunk) is not maxaligned");
	/* check we have enough space to store the freelist link */
	StaticAssertDecl(sizeof(AllocFreeListLink) <= (1 << ALLOC_MINBITS),
					 "sizeof(AllocFreeListLink) larger than minimum allocation size");

	/*
	 * First, validate allocation parameters.  Once these were regular runtime
	 * tests and elog's, but in practice Asserts seem sufficient because
	 * nobody varies their parameters at runtime.  We somewhat arbitrarily
	 * enforce a minimum 1K block size.  We restrict the maximum block size to
	 * MEMORYCHUNK_MAX_BLOCKOFFSET as MemoryChunks are limited to this in
	 * regards to addressing the offset between the chunk and the block that
	 * the chunk is stored on.  We would be unable to store the offset between
	 * the chunk and block for any chunks that were beyond
	 * MEMORYCHUNK_MAX_BLOCKOFFSET bytes into the block if the block was to be
	 * larger than this.
	 */
	Assert(initBlockSize == MAXALIGN(initBlockSize) &&
		   initBlockSize >= 1024);
	Assert(maxBlockSize == MAXALIGN(maxBlockSize) &&
		   maxBlockSize >= initBlockSize &&
		   AllocHugeSizeIsValid(maxBlockSize)); /* must be safe to double */
	Assert(minContextSize == 0 ||
		   (minContextSize == MAXALIGN(minContextSize) &&
			minContextSize >= 1024 &&
			minContextSize <= maxBlockSize));
	Assert(maxBlockSize <= MEMORYCHUNK_MAX_BLOCKOFFSET);
```

这个宏包装不是装饰。`memutils.h:AllocSetContextCreate` 那段 `StaticAssertExpr` 强制
**上下文名字必须是编译期常量字符串**：名字会被存进 `MemoryContextData.name`，
成为统计输出里的标识；如果名字是运行时拼出来的，生命周期就没法保证，
可能比上下文活得还久。

三个尺寸参数决定了这个上下文怎么向操作系统要内存：

| 参数 | 含义 | `ALLOCSET_DEFAULT_SIZES` | `ALLOCSET_SMALL_SIZES` |
| --- | --- | --- | --- |
| `minContextSize` | 上下文的最小容量 | 0 | 0 |
| `initBlockSize` | 第一块的大小 | 8 KB | 1 KB |
| `maxBlockSize` | 单块上限 | 8 MB | 8 KB |

两组预设定义在 `src/include/utils/memutils.h:ALLOCSET_DEFAULT_MINSIZE` 与 `memutils.h:ALLOCSET_SMALL_MINSIZE`。
「小」预设用于「预计装不下多少东西」的上下文，比如一个查询计划
（README 里点名了这个例子）。

`aset.c` 里还有一层**空闲链表复用**：如果新建上下文的尺寸参数正好匹配
某个预设，就去 `context_freelists` 里捞一个用过的 `AllocSet` 结构改改继续用
（`aset.c:AllocSetContextCreateInternal` 起）。上下文被 delete 之后，它的管理结构本身不必还给操作系统，
下次建同规格的上下文直接复用。这在短命上下文极多的执行器里省下不少
`malloc`/`free`。

### 2 四种上下文实现

`MemoryContextMethods` 是虚表，`mcxt.c:mcxt_methods` 的 `mcxt_methods[]` 数组把四种
实现挂上去：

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

四种实现的分工，`src/backend/utils/mmgr/README` 的
「Alternative Memory Context Implementations」一节说得很清楚：

| 实现 | 文件 | 适合什么 | 关键限制 |
| --- | --- | --- | --- |
| `AllocSetContext` | `src/backend/utils/mmgr/aset.c` | 通用默认 | 无 |
| `SlabContext` | `src/backend/utils/mmgr/slab.c` | 定长小块 | 块大小创建时定死 |
| `GenerationContext` | `src/backend/utils/mmgr/generation.c` | 分「代」批量分配、近似 FIFO | 不复用 `pfree` 掉的空间 |
| `BumpContext` | `src/backend/utils/mmgr/bump.c` | 只分配不释放的密集小对象 | 不支持 `pfree`/`repalloc` |

日常写扩展时几乎只用 `AllocSetContextCreate`。后三种是给「分配模式很特殊」
的场景准备的，比如 `BumpContext` 内部没有 chunk 头，因此分配更密集。

## 4 分配与释放

### 3 palloc：落在当前上下文

`palloc` 的定义在 `src/backend/utils/mmgr/mcxt.c:palloc`：

```c
// src/backend/utils/mmgr/mcxt.c:1345-1373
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
	 * be done to request more memory from the OS.  Additionally, not having
	 * to execute any instructions after this call allows the compiler to use
	 * the sibling call optimization.  If you're considering adding code after
	 * this call, consider making it the responsibility of the 'alloc'
	 * function instead.
	 */
	ret = context->methods->alloc(context, size, 0);
	/* We expect OOM to be handled by the alloc function */
	Assert(ret != NULL);
	VALGRIND_MEMPOOL_ALLOC(context, ret, size);

	return ret;
}
```

看第一行注释就明白了：`palloc` 是 `MemoryContextAlloc` 的**手工复制版**，
目的是省掉一次函数调用的开销（`MemoryContextAlloc` 在 `mcxt.c:MemoryContextAlloc`）。
两者的逻辑完全一样：**从 `CurrentMemoryContext` 拿当前上下文**，
把 `context->methods->alloc` 调下去。

`context->isReset = false` 这一行不能漏：它把上下文标记成「脏了」，
下一次 `MemoryContextReset` 才知道真的要清理。

`palloc0`（`mcxt.c:palloc0`）多一步 `MemSetAligned(ret, 0, size)`，
把内存清零；`palloc_extended`（`mcxt.c:palloc_extended`）接受三个标志位
（`src/include/utils/palloc.h:MCXT_ALLOC_HUGE`）：

- `MCXT_ALLOC_HUGE` —— 允许超过 1 GB 的分配。普通分配的硬上限是
  `MaxAllocSize = 0x3fffffff`（1 GB 减 1），定义在
  `src/include/utils/memutils.h:MaxAllocSize`。这个上限不是随手定的：
  它对应 varlena 在 TOAST 之前能表示的最大长度，很多数据类型假设
  「可分配的大小都能塞进 varlena 头」。
- `MCXT_ALLOC_NO_OOM` —— 允许返回 NULL 而不是报错。
- `MCXT_ALLOC_ZERO` —— 清零。

### 4 pfree：不需要知道当前上下文

`pfree` 在 `src/backend/utils/mmgr/mcxt.c:pfree`：

```c
// src/backend/utils/mmgr/mcxt.c:1559-1573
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

关键在 `MCXT_METHOD(pointer, free_p) (pointer)` 这一行。它怎么知道该调
哪套实现？靠**指针前面藏着一个 uint64 头**。

PG 要求所有上下文实现产出的 chunk 都**紧挨着**（不留空隙）地在指针前面
放一个 uint64，其中**低 4 位**存着这个 chunk 所属上下文的
`MemoryContextMethodID`。`GetMemoryChunkMethodID`（`mcxt.c:GetMemoryChunkHeader`）读这个头，
`mcxt_methods[]` 用它当下标找到对应实现。

于是 `pfree` 有了一个很舒服的性质：**它不依赖 `CurrentMemoryContext`**。
你可以在任何地方释放一块别处分配的内存。README 里专门有一节讲这个：
「pfree/repalloc Do Not Depend On CurrentMemoryContext」。

这也解释了为什么 `pfree` 不接受 NULL——它必须靠指针反查上下文，
NULL 没有可查的头。

### 5 repalloc 与字符串复制

`repalloc`（`mcxt.c:repalloc`）改一块已分配内存的大小。它的第一个参数是
**旧指针**，所以它同样不需要当前上下文；但这带来一个约束：
**第一次分配不能是 `repalloc`**，得先有块内存才知道往哪个上下文里搬。

`MemoryContextStrdup`（`mcxt.c:MemoryContextStrdup`）是 `strdup` 的上下文版本——
在指定上下文里复制一份字符串：

```c
// src/backend/utils/mmgr/mcxt.c:1847-1858
char *
MemoryContextStrdup(MemoryContext context, const char *string)
{
	char	   *nstr;
	Size		len = strlen(string) + 1;

	nstr = (char *) MemoryContextAlloc(context, len);

	memcpy(nstr, string, len);

	return nstr;
}
```

它的姊妹函数 `pstrdup`（`mcxt.c:pstrdup`）与 `pnstrdup`（`mcxt.c:pnstrdup`）
用当前上下文。PG 里凡是出现裸 `strdup`/`malloc` 的地方都要留心——
那些内存**不属于**任何上下文，进程退出前不会被回收，属于典型泄漏源。

## 5 当前上下文：MemoryContextSwitchTo

「下一块内存在哪」这件事，由一个全局变量决定：`CurrentMemoryContext`。
定义在 `src/backend/utils/mmgr/mcxt.c:CurrentMemoryContext`，声明在
`src/include/utils/palloc.h:CurrentMemoryContext`。

切换它的函数是一个**内联函数**，`src/include/utils/palloc.h:MemoryContextSwitchTo`：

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

它返回**旧上下文**，所以标准用法是成对出现：

```c
	oldcontext = MemoryContextSwitchTo(someContext);
	/* 这里的 palloc 都落在 someContext */
	MemoryContextSwitchTo(oldcontext);
```

这条纪律不是风格问题，而是**正确性问题**。README 里有一段专门警告：

> CurrentMemoryContext should generally point at a short-lifespan context
> if at all possible.  During query execution it usually points to a context
> that gets reset after each tuple.  Only in *very* circumscribed code should
> it ever point at a context having greater than transaction lifespan.

理由很直接：如果一个函数把当前上下文留在了一个长命的上下文上，
它返回之后调用方分配的临时内存就跟着长命了——本来该在语句结束就消失的
东西，活到了事务结束甚至更久。这类泄漏在 `pg_backend_memory_contexts`
里表现为某个上下文的占用莫名其妙地涨。

`MemoryContextSwitchTo` 是个 `static inline`，头文件里还专门用
`#ifndef FRONTEND` 包了一层——因为 `pg_controldata` 这类前端程序也会
包含 `postgres.h`，那里没有后端的内存子系统。

```mermaid
flowchart LR
    A["palloc(size)"] --> B["读 CurrentMemoryContext<br/>调 context.methods.alloc"]
    B --> D["aset.c: AllocSetAlloc"]
    D --> E["切出 chunk<br/>指针前面埋 uint64 头"]
    E --> F["返回指针"]
    F --> G["pfree(ptr)"]
    G --> H["从 chunk 头取 method ID"]
    H --> I["mcxt_methods[id].free_p"]

    style A fill:#dbeafe,stroke:#1d4ed8,color:#000
    style B fill:#fef9c3,stroke:#a16207,color:#000
    style G fill:#fef9c3,stroke:#a16207,color:#000
    style H fill:#fef9c3,stroke:#a16207,color:#000
```

这张图的重点是**两条路径不对称**：分配从全局变量取上下文，
释放从指针自身取上下文。所以「谁分配谁释放」这条纪律可以放松，
但「分配时当前上下文是谁」必须清楚。`repalloc`（`mcxt.c:repalloc`）走的是
同一条反查路径：它拿到旧指针，从 chunk 头找出所属上下文，再把内容搬过去。

每处理一行就重置，仍可能留下三份临时对象。把[上下文重置](/labs/postgresql/#context)里的分配位置从逐行改到查询，核对最后一次重置后的存量。

## 6 八个全局上下文

`src/include/utils/memutils.h:TopMemoryContext` 到 `memutils.h:PortalContext` 声明了这些全局变量。
它们的用途，README 的「Globally Known Contexts」一节讲得最全。整理成表：

| 上下文 | 父 | 谁创建 | 什么时候清 | 装什么 |
| --- | --- | --- | --- | --- |
| `TopMemoryContext` | 无 | `MemoryContextInit`（`mcxt.c:MemoryContextInit`） | 从不清 | 树根；整个 backend 生命周期 |
| `ErrorContext` | `Top` | `MemoryContextInit`（同上） | 错误处理收尾时 | 错误处理期间的临时数据；**常驻 8 KB** |
| `PostmasterContext` | `Top` | postmaster 启动 | backend 认证完成后 | postmaster 的配置副本 |
| `CacheMemoryContext` | `Top` | `CreateCacheMemoryContext`（`catcache.c:CreateCacheMemoryContext`） | 从不清 | relcache / typcache 的长期副本 |
| `MessageContext` | `Top` | `PostgresMain`（`postgres.c:PostgresMain` 附近） | 每轮主循环开头 reset | 当前这条前端消息及其派生数据 |
| `TopTransactionContext` | `Top` | `AtStart_Memory`（`xact.c:AtStart_Memory`） | 事务结束 reset | 顶层事务的数据 |
| `CurTransactionContext` | `Top` 或父 `Cur` | `AtStart_Memory` / `AtSubStart_Memory` | 子事务提交/回滚时视情况 | 当前事务（含子事务）要活到提交的数据 |
| `PortalContext` | `TopPortalContext` | `PortalContextSetup`（`portalmem.c:CreatePortal`） | portal 结束时 delete | 当前活跃 portal 的私有数据 |

`ErrorContext` 的特殊待遇值得单说。`mcxt.c:MemoryContextInit` 那段注释解释得很清楚：
错误处理本身要分配内存（拼错误消息、走回调、收集 backtrace），
如果这时候内存已经耗尽，就没地方分配了。所以 `ErrorContext` 被创建成
**固定 8 KB、永不增长**，并且被显式允许在临界区里分配：

```c
// src/backend/utils/mmgr/mcxt.c:344-381
void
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

	/*
	 * Initialize ErrorContext as an AllocSetContext with slow growth rate ---
	 * we don't really expect much to be allocated in it. More to the point,
	 * require it to contain at least 8K at all times. This is the only case
	 * where retained memory in a context is *essential* --- we want to be
	 * sure ErrorContext still has some memory even if we've run out
	 * elsewhere! Also, allow allocations in ErrorContext within a critical
	 * section. Otherwise a PANIC will cause an assertion failure in the error
	 * reporting code, before printing out the real cause of the failure.
	 *
	 * This should be the last step in this function, as elog.c assumes memory
	 * management works once ErrorContext is non-null.
	 */
	ErrorContext = AllocSetContextCreate(TopMemoryContext,
										 "ErrorContext",
										 8 * 1024,
										 8 * 1024,
										 8 * 1024);
	MemoryContextAllowInCriticalSection(ErrorContext, true);
}
```

`MemoryContextAllowInCriticalSection(ErrorContext, true)` 这一行是整套
错误处理能成立的前提。临界区（critical section）里禁止分配内存，
因为临界区里的 OOM 会被升级成 PANIC（见 `mcxt.c:AssertNotInCriticalSection` 的
`AssertNotInCriticalSection`）；而 PANIC 发生时错误处理代码自己还要分配内存——
那就死锁了。

## 7 每事务上下文

现在把树和时间轴对上。事务内存这一组函数，REL_18_7 里的名字是：

| 时刻 | 函数 | 源码位置 | 干什么 |
| --- | --- | --- | --- |
| 事务开始 | `AtStart_Memory` | `src/backend/access/transam/xact.c:AtStart_Memory` | 记下旧上下文，建 `TopTransactionContext`，切进去 |
| 子事务开始 | `AtSubStart_Memory` | `xact.c:AtSubStart_Memory` | 在父 `CurTransactionContext` 下再开一棵子树 |
| 事务提交 | `AtCommit_Memory` | `xact.c:AtCommit_Memory` | 切回旧上下文，reset 整棵事务树 |
| 子事务提交 | `AtSubCommit_Memory` | `xact.c:AtSubCommit_Memory` | 切回父上下文；子上下文为空就删掉 |
| 事务回滚 | `AtAbort_Memory` | `xact.c:AtAbort_Memory` | 切到 `TransactionAbortContext` 干活 |
| 事务收尾 | `AtCleanup_Memory` | `xact.c:AtCleanup_Memory` | 切回旧上下文，reset 事务树 |
| 子事务收尾 | `AtSubCleanup_Memory` | `xact.c:AtSubCleanup_Memory` | 切回旧上下文，**delete** 子事务的上下文 |

事务开始时干的事，`src/backend/access/transam/xact.c:AtStart_Memory`：

```c
// src/backend/access/transam/xact.c:1176-1221
static void
AtStart_Memory(void)
{
	TransactionState s = CurrentTransactionState;

	/*
	 * Remember the memory context that was active prior to transaction start.
	 */
	s->priorContext = CurrentMemoryContext;

	/*
	 * If this is the first time through, create a private context for
	 * AbortTransaction to work in.  By reserving some space now, we can
	 * insulate AbortTransaction from out-of-memory scenarios.  Like
	 * ErrorContext, we set it up with slow growth rate and a nonzero minimum
	 * size, so that space will be reserved immediately.
	 */
	if (TransactionAbortContext == NULL)
		TransactionAbortContext =
			AllocSetContextCreate(TopMemoryContext,
								  "TransactionAbortContext",
								  32 * 1024,
								  32 * 1024,
								  32 * 1024);

	/*
	 * Likewise, if this is the first time through, create a top-level context
	 * for transaction-local data.  This context will be reset at transaction
	 * end, and then re-used in later transactions.
	 */
	if (TopTransactionContext == NULL)
		TopTransactionContext =
			AllocSetContextCreate(TopMemoryContext,
								  "TopTransactionContext",
								  ALLOCSET_DEFAULT_SIZES);

	/*
	 * In a top-level transaction, CurTransactionContext is the same as
	 * TopTransactionContext.
	 */
	CurTransactionContext = TopTransactionContext;
	s->curTransactionContext = CurTransactionContext;

	/* Make the CurTransactionContext active. */
	MemoryContextSwitchTo(CurTransactionContext);
}
```

三个动作：

1. `s->priorContext = CurrentMemoryContext` —— 记住事务开始前谁在当前位置，
   提交/回滚时切回来；
2. 建 `TransactionAbortContext`（32 KB 保留空间）和 `TopTransactionContext`
   （普通分配集）。两者都**只在第一次需要时创建**，之后整个 backend 复用；
3. `MemoryContextSwitchTo(CurTransactionContext)` —— 从这一刻起，
   语句里所有的 `palloc` 都落在事务上下文上。

子事务开始时另开一棵子树，`src/backend/access/transam/xact.c:AtSubStart_Memory`：

```c
// src/backend/access/transam/xact.c:1254-1278
static void
AtSubStart_Memory(void)
{
	TransactionState s = CurrentTransactionState;

	Assert(CurTransactionContext != NULL);

	/*
	 * Remember the context that was active prior to subtransaction start.
	 */
	s->priorContext = CurrentMemoryContext;

	/*
	 * Create a CurTransactionContext, which will be used to hold data that
	 * survives subtransaction commit but disappears on subtransaction abort.
	 * We make it a child of the immediate parent's CurTransactionContext.
	 */
	CurTransactionContext = AllocSetContextCreate(CurTransactionContext,
												  "CurTransactionContext",
												  ALLOCSET_DEFAULT_SIZES);
	s->curTransactionContext = CurTransactionContext;

	/* Make the CurTransactionContext active. */
	MemoryContextSwitchTo(CurTransactionContext);
}
```

「在父上下文下面再建一个同名子上下文」这个手法，是**按时间分级回收**的关键：
子事务提交了，它的数据要活到顶层提交，所以子上下文不能马上删；
子事务回滚了，它的数据要立刻消失，所以子上下文整个删掉。
`AtSubCommit_Memory`（`xact.c:AtSubCommit_Memory`）在提交时做了个折中：
如果子上下文**是空的**，就删掉它（省掉一次泄漏），否则留着。

### 6 提交与回滚

提交时，`src/backend/access/transam/xact.c:AtCommit_Memory`：

```c
// src/backend/access/transam/xact.c:1607-1634
static void
AtCommit_Memory(void)
{
	TransactionState s = CurrentTransactionState;

	/*
	 * Return to the memory context that was current before we started the
	 * transaction.  (In principle, this could not be any of the contexts we
	 * are about to delete.  If it somehow is, assertions in mcxt.c will
	 * complain.)
	 */
	MemoryContextSwitchTo(s->priorContext);

	/*
	 * Release all transaction-local memory.  TopTransactionContext survives
	 * but becomes empty; any sub-contexts go away.
	 */
	Assert(TopTransactionContext != NULL);
	MemoryContextReset(TopTransactionContext);

	/*
	 * Clear these pointers as a pro-forma matter.  (Notionally, while
	 * TopTransactionContext still exists, it's currently not associated with
	 * this TransactionState struct.)
	 */
	CurTransactionContext = NULL;
	s->curTransactionContext = NULL;
}
```

`MemoryContextReset(TopTransactionContext)` 一次性回收整棵事务子树。
注意 `TopTransactionContext` **本身留着**（下次事务复用），
只是被清空；它的**子上下文**（包括 `CurTransactionContext`）全部消失。

回滚路径分两步。`AtAbort_Memory`（`xact.c:AtAbort_Memory`）先换到一个「安全的地方」：

```c
// src/backend/access/transam/xact.c:1899-1914
static void
AtAbort_Memory(void)
{
	/*
	 * Switch into TransactionAbortContext, which should have some free space
	 * even if nothing else does.  We'll work in this context until we've
	 * finished cleaning up.
	 *
	 * It is barely possible to get here when we've not been able to create
	 * TransactionAbortContext yet; if so use TopMemoryContext.
	 */
	if (TransactionAbortContext != NULL)
		MemoryContextSwitchTo(TransactionAbortContext);
	else
		MemoryContextSwitchTo(TopMemoryContext);
}
```

回滚清理要干很多活（释放锁、关文件、撤销缓冲区标记），
这些活本身也要分配内存。如果还留在事务上下文里分配，
而事务上下文正等着被清空，就会出现「清理时分配、分配后又被清掉」的抖动，
极端情况下还会撞上 OOM。所以 PG 专门留了 `TransactionAbortContext`
（32 KB）给这段路用。

真正的回收发生在 `AtCleanup_Memory`（`xact.c:AtCleanup_Memory`）：

```c
// src/backend/access/transam/xact.c:1989-2026
static void
AtCleanup_Memory(void)
{
	TransactionState s = CurrentTransactionState;

	/* Should be at top level */
	Assert(s->parent == NULL);

	/*
	 * Return to the memory context that was current before we started the
	 * transaction.  (In principle, this could not be any of the contexts we
	 * are about to delete.  If it somehow is, assertions in mcxt.c will
	 * complain.)
	 */
	MemoryContextSwitchTo(s->priorContext);

	/*
	 * Clear the special abort context for next time.
	 */
	if (TransactionAbortContext != NULL)
		MemoryContextReset(TransactionAbortContext);

	/*
	 * Release all transaction-local memory, the same as in AtCommit_Memory,
	 * except we must cope with the possibility that we didn't get as far as
	 * creating TopTransactionContext.
	 */
	if (TopTransactionContext != NULL)
		MemoryContextReset(TopTransactionContext);

	/*
	 * Clear these pointers as a pro-forma matter.  (Notionally, while
	 * TopTransactionContext still exists, it's currently not associated with
	 * this TransactionState struct.)
	 */
	CurTransactionContext = NULL;
	s->curTransactionContext = NULL;
}
```

子事务的回滚走 `AtSubCleanup_Memory`（`xact.c:AtSubCleanup_Memory`），用的是
`MemoryContextDelete` 而不是 `MemoryContextReset`——**连上下文本身一起删掉**：

```c
// src/backend/access/transam/xact.c:2037-2069
static void
AtSubCleanup_Memory(void)
{
	TransactionState s = CurrentTransactionState;

	Assert(s->parent != NULL);

	/*
	 * Return to the memory context that was current before we started the
	 * subtransaction.  (In principle, this could not be any of the contexts
	 * we are about to delete.  If it somehow is, assertions in mcxt.c will
	 * complain.)
	 */
	MemoryContextSwitchTo(s->priorContext);

	/* Update CurTransactionContext (might not be same as priorContext) */
	CurTransactionContext = s->parent->curTransactionContext;

	/*
	 * Clear the special abort context for next time.
	 */
	if (TransactionAbortContext != NULL)
		MemoryContextReset(TransactionAbortContext);

	/*
	 * Delete the subxact local memory contexts. Its CurTransactionContext can
	 * go too (note this also kills CurTransactionContexts from any children
	 * of the subxact).
	 */
	if (s->curTransactionContext)
		MemoryContextDelete(s->curTransactionContext);
	s->curTransactionContext = NULL;
}
```

```mermaid
flowchart TD
    S["StartTransaction<br/>AtStart_Memory"] --> A["切到 CurTransactionContext"]
    A --> W["语句执行<br/>palloc 落在当前上下文"]
    W --> Q{"结局"}
    Q -->|"COMMIT"| C1["AtCommit_Memory<br/>reset TopTransactionContext"]
    Q -->|"ERROR"| E1["AtAbort_Memory<br/>切到 TransactionAbortContext"]
    E1 --> E2["AtCleanup_Memory<br/>reset TopTransactionContext"]
    C1 --> R["回到 PostgresMain 主循环"]
    E2 --> R
    R -->|"会话仍在"| N["下一条命令<br/>从 MessageContext 开始"]

    style S fill:#dbeafe,stroke:#1d4ed8,color:#000
    style Q fill:#fef9c3,stroke:#a16207,color:#000
    style E1 fill:#fee2e2,stroke:#b91c1c,color:#000
    style E2 fill:#fee2e2,stroke:#b91c1c,color:#000
    style N fill:#dcfce7,stroke:#16a34a,color:#000
```

## 8 错误恢复：内存怎么被回收

这一节是 PG 错误模型在内存上的对应面，也是本章最值得读的部分。

### 7 PG_TRY / PG_CATCH 只是栈，不是内存

`PG_TRY` 展开来就是 `sigsetjmp`，`src/include/utils/elog.h:PG_TRY`：

```c
// src/include/utils/elog.h:388-419
#define PG_TRY(...)  \
	do { \
		sigjmp_buf *_save_exception_stack##__VA_ARGS__ = PG_exception_stack; \
		ErrorContextCallback *_save_context_stack##__VA_ARGS__ = error_context_stack; \
		sigjmp_buf _local_sigjmp_buf##__VA_ARGS__; \
		bool _do_rethrow##__VA_ARGS__ = false; \
		if (sigsetjmp(_local_sigjmp_buf##__VA_ARGS__, 0) == 0) \
		{ \
			PG_exception_stack = &_local_sigjmp_buf##__VA_ARGS__

#define PG_CATCH(...)	\
		} \
		else \
		{ \
			PG_exception_stack = _save_exception_stack##__VA_ARGS__; \
			error_context_stack = _save_context_stack##__VA_ARGS__

#define PG_FINALLY(...) \
		} \
		else \
			_do_rethrow##__VA_ARGS__ = true; \
		{ \
			PG_exception_stack = _save_exception_stack##__VA_ARGS__; \
			error_context_stack = _save_context_stack##__VA_ARGS__

#define PG_END_TRY(...)  \
		} \
		if (_do_rethrow##__VA_ARGS__) \
				PG_RE_THROW(); \
		PG_exception_stack = _save_exception_stack##__VA_ARGS__; \
		error_context_stack = _save_context_stack##__VA_ARGS__; \
	} while (0)
```

注意这里**没有任何内存上下文操作**。`PG_TRY`/`PG_CATCH` 只做两件事：
把异常处理栈压深、把 `error_context_stack` 保存起来。它**不负责回收内存**。

回收内存的责任在两个地方：一是**错误处理代码本身**把当前上下文切到
`ErrorContext`；二是**事务层**在错误之后 reset 事务上下文。

### 8 错误处理期间：切到 ErrorContext

`elog.c` 的错误上报流程，`src/backend/utils/error/elog.c:errfinish` 起：

```c
// src/backend/utils/error/elog.c:490-546
	elevel = edata->elevel;

	/*
	 * Do processing in ErrorContext, which we hope has enough reserved space
	 * to report an error.
	 */
	oldcontext = MemoryContextSwitchTo(ErrorContext);

	/* Collect backtrace, if enabled and we didn't already */
	if (!edata->backtrace &&
		edata->funcname &&
		backtrace_functions &&
		matches_backtrace_functions(edata->funcname))
		set_backtrace(edata, 2);

	/*
	 * Call any context callback functions.  Errors occurring in callback
	 * functions will be treated as recursive errors --- this ensures we will
	 * avoid infinite recursion (see errstart).
	 */
	for (econtext = error_context_stack;
		 econtext != NULL;
		 econtext = econtext->previous)
		econtext->callback(econtext->arg);

	/* The data about this error is now fully collected */
	errordata_complete[errordata_stack_depth] = true;

	/*
	 * If ERROR (not more nor less) we pass it off to the current handler.
	 * Printing it and popping the stack is the responsibility of the handler.
	 */
	if (elevel == ERROR)
	{
		/*
		 * We do some minimal cleanup before longjmp'ing so that handlers can
		 * execute in a reasonably sane state.
		 *
		 * Reset InterruptHoldoffCount in case we ereport'd from inside an
		 * interrupt holdoff section.  (We assume here that no handler will
		 * itself be inside a holdoff section.  If necessary, such a handler
		 * could save and restore InterruptHoldoffCount for itself, but this
		 * should make life easier for most.)
		 */
		InterruptHoldoffCount = 0;
		QueryCancelHoldoffCount = 0;

		CritSectionCount = 0;	/* should be unnecessary, but... */

		/*
		 * Note that we leave CurrentMemoryContext set to ErrorContext. The
		 * handler should reset it to something else soon.
		 */

		recursion_depth--;
		PG_RE_THROW();
	}
```

三处关键：

- `oldcontext = MemoryContextSwitchTo(ErrorContext);`（`elog.c:errfinish`）——
  错误处理期间的分配全部落在 `ErrorContext`，不会污染正在跑的语句的上下文；
- 注释「Note that we leave CurrentMemoryContext set to ErrorContext. The
  handler should reset it to something else soon.」——
  **`ERROR` 抛出时，当前上下文就留在 `ErrorContext` 上**，
  交给 handler 去处理；
- `PG_RE_THROW()`—— 跳到最近的一层 `PG_CATCH`。

「当前上下文留在 `ErrorContext` 上」这件事看起来像坑，其实是刻意的：
handler 要在**还能分配内存**的状态下跑。`ErrorContext` 是唯一保证
「即使全系统 OOM 也还有 8 KB 可用」的地方。

递归报错（错误处理里又出错）时，`errstart`（`elog.c:errstart`）会把
`ErrorContext` 整个 reset 掉，避免错误数据无限堆积。

### 9 ERROR 断事务，不断会话

PG 的错误模型常被概括成「ERROR 断事务不断会话」。在内存上这句话有精确的
对应：

| 层次 | 发生了什么 | 内存上做了什么 |
| --- | --- | --- |
| 语句 | `ERROR` 抛出，跳到最近的 `PG_CATCH` | 当前上下文被留在 `ErrorContext` |
| 事务 | 事务中止（`AbortTransaction`） | `AtAbort_Memory` 切到 `TransactionAbortContext` |
| 事务收尾 | `CleanupTransaction` | `AtCleanup_Memory` reset 掉整棵事务子树 |
| 会话 | 回到 `PostgresMain` 主循环 | `MemoryContextSwitchTo(MessageContext)`，会话还在 |

`PostgresMain` 的最外层错误处理在 `src/backend/tcop/postgres.c:PostgresMain`，
收尾时切回 `MessageContext`（`postgres.c:PostgresMain`）；主循环每轮开头
`MemoryContextReset(MessageContext)`。

**会话之所以还能继续跑**，靠的就是「事务级内存被整体清掉、而
`CacheMemoryContext` 那一层没被动过」这两件事同时成立：
语句级的临时数据被回收，缓存层的长期副本留着，所以下一条命令来的时候，
语法树、目录缓存都还在。

### 10 错误期间不能分配内存吗

能，但有条件。`MemoryContextAlloc`（`mcxt.c:MemoryContextAlloc`）里有一句
`AssertNotInCriticalSection(context)`：

```c
// src/backend/utils/mmgr/mcxt.c:1190-1215
void *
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

**临界区**（critical section）里禁止分配内存，因为临界区里的失败会被
升级成 PANIC 而不是 ERROR。`ErrorContext` 是被显式豁免的少数几个之一
（`mcxt.c:MemoryContextInit`）。

`AssertNotInCriticalSection` 的定义在 `mcxt.c:AssertNotInCriticalSection`，逻辑是：
「要么现在不在临界区，要么这个上下文被允许在临界区里分配」。

## 9 与共享内存的分工

一句话把边界讲清：**本章讲的是进程私有堆**。共享内存是另一套系统，
代码在 `src/backend/storage/ipc/shmem.c`，入口是 `ShmemInitHash`
（`shmem.c:ShmemInitHash`）和 `ShmemInitStruct`（`shmem.c:ShmemInitStruct`）：

```c
// src/backend/storage/ipc/shmem.c:331-368
HTAB *
ShmemInitHash(const char *name,		/* table string name for shmem index */
			  long init_size,	/* initial table size */
			  long max_size,	/* max size of the table */
			  HASHCTL *infoP,	/* info about key and bucket size */
			  int hash_flags)	/* info about infoP */
{
	bool		found;
	void	   *location;

	/*
	 * Hash tables allocated in shared memory have a fixed directory; it can't
	 * grow or other backends wouldn't be able to find it. So, make sure we
	 * make it big enough to start with.
	 *
	 * The shared memory allocator must be specified too.
	 */
	infoP->dsize = infoP->max_dsize = hash_select_dirsize(max_size);
	infoP->alloc = ShmemAllocNoError;
	hash_flags |= HASH_SHARED_MEM | HASH_ALLOC | HASH_DIRSIZE;

	/* look it up in the shmem index */
	location = ShmemInitStruct(name,
							   hash_get_shared_size(infoP, hash_flags),
							   &found);

	/*
	 * if it already exists, attach to it rather than allocate and initialize
	 * new space
	 */
	if (found)
		hash_flags |= HASH_ATTACH;

	/* Pass location of hashtable header to hash_create */
	infoP->hctl = (HASHHDR *) location;

	return hash_create(name, init_size, infoP, hash_flags);
}
```

两套的差别在**可见范围**与**分配方式**：

|  | 进程私有堆（本章） | 共享内存 |
| --- | --- | --- |
| 谁看得见 | 只有本进程 | 所有 backend 与辅助进程 |
| 怎么分配 | `AllocSetContextCreate` / `palloc` | `ShmemInitStruct` / `ShmemInitHash` |
| 怎么释放 | `reset` / `delete` 子树 | 没有「释放」，只有从共享索引里摘掉 |
| 谁负责同步 | 不需要（单进程） | 要靠 `LWLock` |

共享哈希表在创建时会强制带上 `HASH_SHARED_MEM | HASH_ALLOC | HASH_DIRSIZE`
三个标志（`shmem.c:ShmemInitHash`），并且**目录大小一次定死**——因为别的进程
要靠同一个位置找到它，它不能像私有哈希表那样增长。

`src/include/storage/shmem.h:ShmemInitHash` 到 `shmem.h:RequestAddinShmemSpace` 是这一侧的三个声明。
本章不展开共享内存，记住边界就够了：**凡是要跨进程共享的东西，
不进内存上下文，进共享内存**。

有一个细节值得点出来，因为它容易看错：私有哈希表（`dynahash`）**并不**
落在调用者的上下文里。`src/backend/utils/hash/dynahash.c:hash_create`：

```c
// src/backend/utils/hash/dynahash.c:375-394
	if (flags & HASH_SHARED_MEM)
	{
		/* Set up to allocate the hash header */
		CurrentDynaHashCxt = TopMemoryContext;
	}
	else
	{
		/* Create the hash table's private memory context */
		if (flags & HASH_CONTEXT)
			CurrentDynaHashCxt = info->hcxt;
		else
			CurrentDynaHashCxt = TopMemoryContext;
		CurrentDynaHashCxt = AllocSetContextCreate(CurrentDynaHashCxt,
												   "dynahash",
												   ALLOCSET_DEFAULT_SIZES);
	}

	/* Initialize the hash header, plus a copy of the table name */
	hashp = (HTAB *) MemoryContextAlloc(CurrentDynaHashCxt,
										sizeof(HTAB) + strlen(tabname) + 1);
```

默认情况下（没有 `HASH_CONTEXT` 标志），私有哈希表会自己建一个名叫
「dynahash」的子上下文，**挂在 `TopMemoryContext` 下面**。
所以 `TypeCacheHash` 这种全局哈希表的**表体**活在 `TopMemoryContext` 的
子树里，而不是 `CacheMemoryContext`——`CacheMemoryContext` 装的是
**条目**（缓存里的元数据副本）。

## 10 对象管理：typcache 与 relcache 的内存归属

「对象管理」在 PG 里有一层具体含义：**系统目录里的行，在每个 backend 里
都有一份本地副本**。这些副本存在哪、什么时候失效，是内存管理里最贴近
业务的一环。

### 11 relcache：副本住在 CacheMemoryContext

relcache 的条目在 `src/backend/utils/cache/relcache.c:AllocateRelationDesc` 建立：

```c
// src/backend/utils/cache/relcache.c:415-425
{
	Relation	relation;
	MemoryContext oldcxt;
	Form_pg_class relationForm;

	/* Relcache entries must live in CacheMemoryContext */
	oldcxt = MemoryContextSwitchTo(CacheMemoryContext);

	/*
	 * allocate and zero space for new relation descriptor
	 */
```

一句注释说明了理由：「Relcache entries must live in CacheMemoryContext」。
因为 relcache 条目要活得比事务长——它必须跨事务存活，所以不能挂在
`CurTransactionContext` 下面。

除了关系描述符本身，relcache 还给每个关系开好几个子上下文
（索引的元数据、触发器、规则、分区键……）。这些子上下文在关系被销毁时
逐个删掉，`src/backend/utils/cache/relcache.c:RelationDestroyRelation`：

```c
// src/backend/utils/cache/relcache.c:2544-2562
		pfree(relation->rd_options);
	if (relation->rd_indextuple)
		pfree(relation->rd_indextuple);
	if (relation->rd_amcache)
		pfree(relation->rd_amcache);
	if (relation->rd_fdwroutine)
		pfree(relation->rd_fdwroutine);
	if (relation->rd_indexcxt)
		MemoryContextDelete(relation->rd_indexcxt);
	if (relation->rd_rulescxt)
		MemoryContextDelete(relation->rd_rulescxt);
	if (relation->rd_rsdesc)
		MemoryContextDelete(relation->rd_rsdesc->rscxt);
	if (relation->rd_partkeycxt)
		MemoryContextDelete(relation->rd_partkeycxt);
	if (relation->rd_pdcxt)
		MemoryContextDelete(relation->rd_pdcxt);
	if (relation->rd_pddcxt)
		MemoryContextDelete(relation->rd_pddcxt);
```

### 12 catcache：先切到缓存上下文

syscache（catcache）的建表代码里有一段注释点破了归属规则，
`src/backend/utils/cache/catcache.c:InitCatCache`：

```c
// src/backend/utils/cache/catcache.c:913-921
	/*
	 * first switch to the cache context so our allocations do not vanish at
	 * the end of a transaction
	 */
	if (!CacheMemoryContext)
		CreateCacheMemoryContext();

	oldcxt = MemoryContextSwitchTo(CacheMemoryContext);

```

「first switch to the cache context so our allocations do not vanish at the
end of a transaction」——因为 catcache 要跨事务存活，它的分配必须落在
`CacheMemoryContext`，而不是当前上下文。

### 13 typcache：条目在哈希表里

typcache 的哈希表在 `src/backend/utils/cache/typcache.c:lookup_type_cache` 建，
条目是 `TypeCacheEntry`。按上一节的结论，**表体**在 `dynahash` 子上下文里，
**条目**也在那个上下文里（`hash_search` 分配的元素跟着表体走），
只有 `TypeCacheEntry` 里那些指向别处的结构（比如 `TupleDesc`）
另有归属。

### 14 改一次 DDL，为什么一堆 backend 的副本同时失效

这是本章最后一个大题目。链路是这样的：

```mermaid
flowchart LR
    D["ALTER TABLE"] --> W["改系统目录的行"]
    W --> G["CacheInvalidateHeapTuple<br/>inval.c:1571"]
    G --> R["登记成失效消息"]
    R --> Q["提交时写 WAL<br/>并发失效消息"]
    Q --> B["共享失效消息队列<br/>sinval.c:47"]

    style D fill:#f3f4f6,stroke:#6b7280,color:#000
    style G fill:#fef9c3,stroke:#a16207,color:#000
    style Q fill:#fef9c3,stroke:#a16207,color:#000
```

```mermaid
flowchart LR
    B["其它 backend<br/>收到消息"] --> I["AcceptInvalidationMessages<br/>inval.c:930"]
    I --> R["RelationCacheInvalidateEntry<br/>relcache.c:2994"]
    R --> F["RelationFlushRelation<br/>relcache.c:2883"]
    F --> C["RelationClearRelation<br/>relcache.c:2602"]
    C --> M["RelationDestroyRelation<br/>pfree + MemoryContextDelete"]
    M --> N["下次访问重新读目录<br/>重新建副本"]

    style M fill:#fee2e2,stroke:#b91c1c,color:#000
    style N fill:#dcfce7,stroke:#16a34a,color:#000
```

拆成四步：

**第一步，登记失效。** DDL 改了系统目录的行，`CacheInvalidateHeapTuple`
（`src/backend/utils/cache/inval.c:CacheInvalidateHeapTuple`）把这次改动登记成一条
「catcache 失效」或「relcache 失效」消息。

**第二步，广播。** 事务提交时，消息通过共享失效队列发给所有 backend
（`SendSharedInvalidMessages`，`src/backend/storage/ipc/sinval.c:SendSharedInvalidMessages`）。
这一步走的是**共享内存**，不是内存上下文——正好是上一节的边界。

**第三步，接收与作废。** 别的 backend 在事务开始时调用
`AcceptInvalidationMessages`（`inval.c:AcceptInvalidationMessages`）读队列，触发
`InvalidateSystemCaches`（`inval.c:InvalidateSystemCaches`），最终走到
`RelationCacheInvalidateEntry`（`relcache.c:RelationCacheInvalidateEntry`）。

**第四步，回收副本。** `RelationFlushRelation`（`relcache.c:RelationFlushRelation`）
按引用计数决定是删还是重建：引用计数为零的直接删
（`RelationClearRelation`，`relcache.c:RelationClearRelation`），还有人在用的标记为无效、
下次访问时重建。删除路径最终落到 `RelationDestroyRelation`，把
`pfree` 掉的字段和 `MemoryContextDelete` 掉的子上下文一并回收。

所以「改一次 DDL 让一堆 backend 的内存副本失效」这件事，在内存上的
准确表述是：**每个 backend 各自释放自己那份副本**。失效消息里传的不是
数据，只是一个「这份过期了」的信号；真正的数据每个进程都得自己重新从
共享缓冲区读。

typcache 也挂在这条链上：它注册了 relcache 回调
（`CacheRegisterRelcacheCallback(TypeCacheRelCallback, ...)`，
`typcache.c:lookup_type_cache`），relcache 一失效，typcache 里对应的
复合类型条目就跟着作废（`TypeCacheRelCallback`，`typcache.c:TypeCacheRelCallback`）。

## 11 怎么观测：pg_backend_memory_contexts

上面讲的所有结构，都有一个现成的观察窗口：

```sql
SELECT name, ident, parent, level, total_bytes, used_bytes, free_bytes
FROM pg_backend_memory_contexts
ORDER BY total_bytes DESC;
```

这个视图的定义在 `src/backend/catalog/system_views.sql`：

```sql
// src/backend/catalog/system_views.sql:669-675
CREATE VIEW pg_backend_memory_contexts AS
    SELECT * FROM pg_get_backend_memory_contexts();

REVOKE ALL ON pg_backend_memory_contexts FROM PUBLIC;
GRANT SELECT ON pg_backend_memory_contexts TO pg_read_all_stats;
REVOKE EXECUTE ON FUNCTION pg_get_backend_memory_contexts() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pg_get_backend_memory_contexts() TO pg_read_all_stats;
```

底层的 SRF 是 `pg_get_backend_memory_contexts`（`src/backend/utils/adt/mcxtfuncs.c:pg_get_backend_memory_contexts`），
它从 `TopMemoryContext` 开始做**广度优先**遍历，给每个上下文编号，
再逐个调 `MemoryContextStats`（`mcxt.c:MemoryContextStats`）把统计拉出来。

几个用法上的要点：

- 视图只给**当前 backend** 的数据。要看别的进程，用
  `pg_backend_memory_contexts` 配合 `pg_stat_activity` 的 `pid`，
  或者直接读 `/proc/<pid>/` 下的信息——视图本身不支持跨进程。
- `parent` 列给出父上下文的 `context_id`，`level` 是深度，
  拼起来就是那棵树的形状。
- `used_bytes` 才是「实际被占住」的数字；`total_bytes` 含空闲块。
  一个上下文 `total_bytes` 很大而 `used_bytes` 很小，说明块分配得太大
  （考虑用小一点的 `ALLOCSET_SMALL_SIZES`）。
- 权限：视图只授权给 `pg_read_all_stats`（`system_views.sql`）。

## 12 坑点速查表

| 现象 | 根因 | 定位点 | 处理方向 |
| --- | --- | --- | --- |
| backend 内存只涨不落 | 有东西分配在了长命上下文上（`TopMemoryContext` / `CacheMemoryContext`） | `pg_backend_memory_contexts` 看 `name` 与 `parent` | 找到分配点，改到短命上下文里 `MemoryContextSwitchTo` |
| 一次报错之后内存没降 | 分配在 `CacheMemoryContext` 或更上层，事务 reset 管不到 | `mcxt.c:repalloc_extended` 只 reset `TopTransactionContext` | 核对分配时切了上下文没有 |
| 分配的内存提前失效 | `MemoryContextReset` 把当前上下文清空了，但手里还拿着指针 | `mcxt.c:MemoryContextReset` | 把数据搬到更长寿的上下文，或改用 reset 之后重建 |
| `pfree` 崩在野指针 | 指针被 `repalloc` 之后又用旧值释放；或释放了不在任何上下文里的 `malloc` 块 | `mcxt.c:pfree` 的 `MCXT_METHOD` 反查 | 用 `repalloc` 的返回值，不要留旧指针 |
| `pfree(NULL)` 崩 | `pfree` 不接受 NULL（README 明写） | 同上 | 先判空 |
| 错误处理里又 OOM | `ErrorContext` 之外没有保留空间 | `mcxt.c:MemoryContextInit` 的注释 | 不要在错误路径上分配大块；先 `MemoryContextSwitchTo(ErrorContext)` |
| 内存涨得快但每个上下文都不大 | 上下文碎片化：大量短命上下文各占一块 | `aset.c:AllocSetContextCreateInternal` 的空闲链表 | 合并上下文；用 `ALLOCSET_SMALL_SIZES` |
| 子事务回滚后上层数据错乱 | 子事务的数据没从上层链表里摘干净 | `xact.c:AtSubCleanup_Memory` 的注释 | 事务 abort 时把子事务状态从上层结构里摘掉 |
| DDL 之后某个 backend 行为诡异 | 本地副本已作废但有人还握着旧指针 | `relcache.c:RelationClearRelation`、`relcache.c:RelationCacheInvalidateEntry` | 检查有没有绕过 `RelationFlushRelation` 缓存旧描述符 |

## 13 常见误区

**误区一：「内存上下文就是内存池」。**
它更接近「**归属标记**」。池子讲的是「从哪块内存里切」，
上下文讲的是「这块内存归谁管、什么时候被收走」。同一个池里的东西
可以有完全不同的归属。

**误区二：「`pfree` 会把这块内存还给操作系统」。**
不会。`pfree` 只是把 chunk 放回所属上下文内部的空闲链表（aset 的做法），
真正的 `free()` 发生在上下文被 reset 或 delete 时。一块被 `pfree` 的内存
仍然占着进程的地址空间。

**误区三：「`MemoryContextReset` 和 `MemoryContextDelete` 差不多」。**
差一个上下文对象本身。`Reset` 保留上下文、清空内容；
`Delete` 连上下文一起删掉，调用方手里的指针就全成野指针了。
README 里还提醒：想要「一树空上下文」得
`MemoryContextResetOnly` 加 `MemoryContextResetChildren` 两个一起调。

**误区四：「`palloc` 失败会返回 NULL」。**
不会，它直接 `elog(ERROR)`。只有 `palloc_extended` 带
`MCXT_ALLOC_NO_OOM` 时才可能返回 NULL。

**误区五：「`MemoryContextSwitchTo` 之后忘了切回来没关系」。**
关系很大。忘记切回意味着后续所有分配都落在临时上下文上，
一 reset 就全没了；或者反过来，落在长命上下文上，泄漏到事务结束之后。

**误区六：「共享内存也是一种内存上下文」。**
不是。共享内存由 `shmem.c` 管，它的生命周期与进程无关，
释放语义也不是「reset 子树」。

**误区七：「改了表结构，只有执行 DDL 的那个 backend 需要更新」。**
不是。每个 backend 都有一份自己的副本，都得各自作废、各自重建。

## 14 反模式

- **在 `TopMemoryContext` 里分配「临时」数据。**
  README 里点名了这个坑：「Avoid allocating stuff here unless really
  necessary, and especially avoid running with CurrentMemoryContext pointing
  here.」树根只放真正要活到进程结束的东西。
- **在 `CacheMemoryContext` 里放跟缓存无关的数据。**
  这个上下文从不清空，放进去就是永久占用。缓存副本归它，别的归别处。
- **绕过 `MemoryContextAlloc` 直接 `malloc`。**
  这块内存不属于任何上下文，进程退出前不会被回收，等于泄漏。
  PG 代码里出现裸 `malloc` 基本都是 bug。
- **用 `pfree` 当成「释放文件描述符」的手段。**
  文件、锁这类资源应该用 `ResourceOwner` 或上下文 reset 回调
  （`mcxt.c:MemoryContextRegisterResetCallback` 的 `MemoryContextRegisterResetCallback`）来管。
- **在函数里切了上下文却不恢复。**
  这是最难查的一类内存问题：现象是「别处的数据莫名消失」，
  现场还看不出跟这个函数有关。
- **把「释放内存」和「取消引用」混为一谈。**
  `pfree` 之后指针还在你手上，只是那块内存可以被复用了；
  要让「不可达」和「不可用」区分开，得靠上下文 reset。

## 15 源码引用索引

| 主题 | 文件:行 | 说明 |
| --- | --- | --- |
| 上下文结构定义 | `src/include/nodes/memnodes.h:MemoryContextData` | `MemoryContextData`，父/兄弟/孩子链 |
| 虚函数表 | `src/include/nodes/memnodes.h:alloc` | `MemoryContextMethods` |
| 上下文合法性判定 | `src/include/nodes/memnodes.h:MemoryContextIsValid` | `MemoryContextIsValid`，认四种实现 |
| 全局上下文声明 | `src/include/utils/memutils.h:TopMemoryContext` | 八个全局上下文变量 |
| 分配尺寸预设 | `src/include/utils/memutils.h:ALLOCSET_DEFAULT_MINSIZE` | `ALLOCSET_DEFAULT_SIZES` 等 |
| 单次分配上限 | `src/include/utils/memutils.h:MaxAllocSize` | `MaxAllocSize` = 1 GB − 1 |
| 分配标志位 | `src/include/utils/palloc.h:MCXT_ALLOC_HUGE` | `MCXT_ALLOC_HUGE` 等三个 |
| 当前上下文变量 | `src/include/utils/palloc.h:CurrentMemoryContext` | `CurrentMemoryContext` |
| 切换当前上下文 | `src/include/utils/palloc.h:MemoryContextSwitchTo` | `MemoryContextSwitchTo`（内联） |
| 方法分发表 | `src/backend/utils/mmgr/mcxt.c:mcxt_methods` | `mcxt_methods[]` |
| 当前上下文定义 | `src/backend/utils/mmgr/mcxt.c:CurrentMemoryContext` | `CurrentMemoryContext` |
| 子系统初始化 | `src/backend/utils/mmgr/mcxt.c:MemoryContextInit` | `MemoryContextInit`，建 Top 与 Error |
| ErrorContext 保留空间 | 同上 | 8 KB 固定 + 允许临界区分配 |
| 重置上下文 | `src/backend/utils/mmgr/mcxt.c:MemoryContextReset` | `MemoryContextReset` |
| 删除上下文 | `src/backend/utils/mmgr/mcxt.c:MemoryContextDelete` | `MemoryContextDelete` |
| 重设父上下文 | `src/backend/utils/mmgr/mcxt.c:MemoryContextSetParent` | `MemoryContextSetParent` |
| reset 回调注册 | `src/backend/utils/mmgr/mcxt.c:MemoryContextRegisterResetCallback` | `MemoryContextRegisterResetCallback` |
| 临界区断言 | `src/backend/utils/mmgr/mcxt.c:AssertNotInCriticalSection` | `AssertNotInCriticalSection` |
| 显式分配 | `src/backend/utils/mmgr/mcxt.c:MemoryContextAlloc` | `MemoryContextAlloc` |
| palloc | `src/backend/utils/mmgr/mcxt.c:palloc` | 落在当前上下文 |
| pfree | `src/backend/utils/mmgr/mcxt.c:pfree` | 从 chunk 头反查所属上下文 |
| repalloc | `src/backend/utils/mmgr/mcxt.c:repalloc` | 改大小 |
| 上下文版 strdup | `src/backend/utils/mmgr/mcxt.c:MemoryContextStrdup` | `MemoryContextStrdup` |
| AllocSet 创建 | `src/backend/utils/mmgr/aset.c:AllocSetContextCreateInternal` | `AllocSetContextCreateInternal` |
| 上下文空闲链表复用 | 同上 | 同规格上下文回收再用 |
| portal 上下文 | `src/backend/utils/mmgr/portalmem.c:CreatePortal` | `PortalContextSetup` |
| 事务开始 | `src/backend/access/transam/xact.c:AtStart_Memory` | `AtStart_Memory` |
| 子事务开始 | `src/backend/access/transam/xact.c:AtSubStart_Memory` | `AtSubStart_Memory` |
| 事务提交 | `src/backend/access/transam/xact.c:AtCommit_Memory` | `AtCommit_Memory` |
| 事务回滚 | `src/backend/access/transam/xact.c:AtAbort_Memory` | `AtAbort_Memory` |
| 事务收尾 | `src/backend/access/transam/xact.c:AtCleanup_Memory` | `AtCleanup_Memory` |
| 子事务收尾 | `src/backend/access/transam/xact.c:AtSubCleanup_Memory` | `AtSubCleanup_Memory` |
| PG_TRY 宏 | `src/include/utils/elog.h:PG_TRY` | `PG_TRY` / `PG_CATCH` |
| 错误上报切上下文 | `src/backend/utils/error/elog.c:errfinish` | `MemoryContextSwitchTo(ErrorContext)` |
| 递归报错清 ErrorContext | `src/backend/utils/error/elog.c:errstart` | `MemoryContextReset(ErrorContext)` |
| 主循环错误收尾 | `src/backend/tcop/postgres.c:PostgresMain` | 切回 `MessageContext` |
| 主循环清 MessageContext | 同上 | 每轮开头 reset |
| 执行器每查询上下文 | `src/backend/executor/execUtils.c:CreateExecutorState` | `CreateExecutorState` |
| 表达式上下文 | `src/backend/executor/execUtils.c:CreateExprContextInternal` | `ExecInitExprContext` |
| relcache 副本归属 | `src/backend/utils/cache/relcache.c:AllocateRelationDesc` | 副本进 `CacheMemoryContext` |
| relcache 释放 | `src/backend/utils/cache/relcache.c:RelationDestroyRelation` | `MemoryContextDelete` 各子上下文 |
| catcache 归属 | `src/backend/utils/cache/catcache.c:InitCatCache` | 先切到缓存上下文再分配 |
| typcache 哈希表 | `src/backend/utils/cache/typcache.c:lookup_type_cache` | `TypeCacheHash` 建立 |
| typcache relcache 回调 | `src/backend/utils/cache/typcache.c:TypeCacheRelCallback` | `TypeCacheRelCallback` |
| 失效消息接收 | `src/backend/utils/cache/inval.c:AcceptInvalidationMessages` | `AcceptInvalidationMessages` |
| 失效消息广播 | `src/backend/storage/ipc/sinval.c:SendSharedInvalidMessages` | `SendSharedInvalidMessages` |
| relcache 逐条作废 | `src/backend/utils/cache/relcache.c:RelationCacheInvalidateEntry` | `RelationCacheInvalidateEntry` |
| 私有哈希表归属 | `src/backend/utils/hash/dynahash.c:hash_create` | 自建 `dynahash` 子上下文 |
| 共享哈希表 | `src/backend/storage/ipc/shmem.c:ShmemInitHash` | `ShmemInitHash` |
| 共享内存接口 | `src/include/storage/shmem.h:ShmemInitHash` | `ShmemInitHash` / `ShmemInitStruct` |
| 内存上下文视图 | `src/backend/catalog/system_views.sql` | `pg_backend_memory_contexts` |
| 上下文统计 | `src/backend/utils/mmgr/mcxt.c:MemoryContextStats` | `MemoryContextStats` |
| 内存管理总述 | `src/backend/utils/mmgr/README` | 设计说明，四个全局上下文的权威描述 |

## 16 核心机制总结

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| 为什么不用 malloc/free | 整批释放比逐块释放便宜也可靠，且不怕 longjmp 丢栈帧 | `src/backend/utils/mmgr/README` |
| 上下文是什么 | 一棵树的节点，带虚表指针与父子兄弟链 | `memnodes.h:MemoryContextData` |
| 分配落在哪 | 当前上下文 `CurrentMemoryContext` | `mcxt.c:palloc` |
| 释放落在哪 | 从指针前面的 chunk 头反查所属上下文 | `mcxt.c:pfree` |
| 怎么切上下文 | `MemoryContextSwitchTo`，返回旧上下文供恢复 | `palloc.h:MemoryContextSwitchTo` |
| 上下文怎么被回收 | `Reset` 清内容留对象，`Delete` 连对象一起删 | `mcxt.c:MemoryContextReset`、`mcxt.c:MemoryContextDelete` |
| 谁触发回收 | 事务边界（`At*_Memory`）、语句边界（`MessageContext`）、错误路径 | `xact.c:AtStart_Memory`、`postgres.c:PostgresMain` |
| 错误时内存怎么收 | 错误处理切到 `ErrorContext`，事务层 reset 事务子树 | `elog.c:errfinish`、`xact.c:AtCleanup_Memory` |
| 为什么 ERROR 不杀会话 | 事务级内存被清掉，缓存级内存保留 | `xact.c:AtCommit_Memory` |
| 缓存副本归谁 | `CacheMemoryContext` | `relcache.c:AllocateRelationDesc`、`catcache.c:InitCatCache` |
| DDL 怎么让副本失效 | 共享失效消息广播，各 backend 各自释放自己的副本 | `inval.c:AcceptInvalidationMessages`、`relcache.c:RelationCacheInvalidateEntry` |
| 与共享内存的边界 | 私有堆归上下文管；跨进程共享的归 `shmem.c` 管 | `shmem.c:ShmemInitHash` |

## 17 同系列前后文

- 上一篇：[缓冲区管理](../../L03-storage/learning-path/05-buffer-manager.md)
  —— 页在内存里怎么管，接着讲进程私有内存归谁管 —— 执行器每一次 palloc 都落在那上面。
- 下一篇：[查询执行全景](../../L10-executor/learning-path/03-query-pipeline.md)
  —— 内存归谁管讲完，才好接着讲一条 SQL 从 parse 到 execute 的每一步。
- 延伸：[系统目录：两套缓存与失效广播](../../L08-catalog/learning-path/17-catalog-caches.md)
  —— relcache 与 syscache 的语义面，本章讲它们的内存归属面。
- 延伸：[优化器：从 Query 到 Plan](../../L11-optimizer/learning-path/18-optimizer-cost-model.md)
  —— 计划树在临时上下文里建好，再拷进预备语句的私有上下文。
- 延伸：[事务、锁与并发](../../L05-access-transam/learning-path/08-locks-and-concurrency.md)
  —— 事务状态的语义面；本章讲它的内存面。
- 延伸：[进程与后台工作进程模型](../../L01-main/learning-path/02-process-architecture.md)
  —— 每个 backend 是一份独立的私有内存，共享内存是另一份账。
- 延伸：[注入点](../../L16-utils/postgresql-injection-points/index.md)
  —— 同一阶段的另一篇：怎么在指定代码位置停下来。

## 18 参考资料

- PostgreSQL 官方文档：
  [Memory Contexts](https://www.postgresql.org/docs/18/memory-contexts.html)、
  [pg_backend_memory_contexts](https://www.postgresql.org/docs/18/view-pg-backend-memory-contexts.html)、
  [Resource Management](https://www.postgresql.org/docs/18/runtime-config-resource.html)
- 源码树：REL_18_7（`/work/ai/cwork/postgres-rel18_7`）
- 设计说明：`src/backend/utils/mmgr/README` —— 这棵树里关于内存上下文
  最完整的一份文档，比官方文档章节讲得更细（四个全局上下文的用途、
  reset 回调、chunk 头的编码规则都在里面）。
- 想快速看某个上下文的分配来源，用
  `SELECT name, ident, total_bytes, used_bytes FROM pg_backend_memory_contexts
  ORDER BY total_bytes DESC;` 定位到上下文，再回到对应源码找
  `AllocSetContextCreate` 的调用点。
