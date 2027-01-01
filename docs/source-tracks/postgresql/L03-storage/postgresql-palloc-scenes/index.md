---
description: "在一台跑着的 PostgreSQL 18.7 上查证内存分配的六个问题：pg_backend_memory_contexts 能看到什么、work_mem 两档排序差在哪、单次分配为何卡在 1GB、泄漏长什么样、每行重置的 ExprContext 如何兜底、四种分配器各自适合什么——每个实验配 REL_18_7 源码落点。"
tldr: "palloc 和 malloc 的关键差别是分配时带着上下文：上下文决定寿命，查询结束、每行结束、出错、断连各自触发不同范围的回收。work_mem 是每个排序/哈希节点一份的预算；单次分配上限 1GB-1，来自 varlena 头宽；aset/slab/bump/generation 四种分配器按内存形态选。"
difficulty: 3
---

# 内存分配：六个现场与源码对照

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,在一台真跑的 PostgreSQL 18.7 上以六个运行现场对照 REL_18_7 源码,拆 palloc/MemoryContext 的分配、限额、回收与分配器谱系 | 2026-12-16 |
| growdu | 2026-12-23 复查重写至深稿基准：开头改立 memory context 世界观；补 3 张 mermaid（上下文树/分配路径分支/回收阶梯）；修正 REL_18_7 下尺寸检查落点（MemoryContextCheckSize 在分配器 alloc 内，不在 palloc 本体）；新增 Caller tuples、HashAgg、TidStore 三处生产代码选型实证；11 处超长段全部拆短 | 2026-12-23 |

> 本文与[共享内存：六个现场与源码对照](../postgresql-shmem-scenes/index.html)
> 是姊妹篇：那篇讲所有 backend 共享的内存，这篇讲每个 backend 私有的
> 内存——你执行的每一条 SQL，它的中间结果都要从这套机制里过一遍。
> 写法还是那套：先在真机上跑出结果，再回 REL_18_7 源码找原因。前置：
>
> - [pg内存管理](../mm/pgsql内存管理.md)——MemoryContext 树与 palloc 实现的结构走查，本文不重复的细节以那篇为准
> - [PostgreSQL 内存管理：一片共享内存，三座分配器，一座缓冲池](../postgresql-memory-management/index.html)——共享与私有的全景分层
> - [缓冲区管理](../learning-path/05-buffer-manager.md)——共享侧最大的住户；本文的排序实验会把它牵出来

## 0. 世界观：palloc 不是 malloc

palloc 的签名长得像 malloc：给一个字节数，还一个指针，旁边配一个
pfree。真正下结论之前，先把三条它不像 malloc 的地方说清楚：

| 维度 | malloc | palloc |
| --- | --- | --- |
| 回收单位 | 一笔 free 对应一笔分配 | 一个上下文整体 reset/delete，单笔分配不用管 |
| 失败行为 | 返回 NULL | 直接 ERROR 中断当前事务，除非调用方声明可容忍 OOM |
| 单次上限 | 只受地址空间约束 | 1GB-1，写死在 MaxAllocSize |

三条背后是同一个设计：palloc 分配时必须带一个标签，标签就是
MemoryContext，它决定这笔内存跟谁同生共死。malloc 把回收留给程序员
逐笔对账，PG 把对账单位改成上下文——回收的单位是标签，不是单笔
分配。泄漏只能发生在贴错标签的分配上。

每个标签在内存里就是一个结构体，字段少到值得整段抄下来
（`src/include/nodes/memnodes.h:MemoryContextData`）：

```c
/* src/include/nodes/memnodes.h:117-134 (节选) */
typedef struct MemoryContextData
{
	NodeTag		type;			/* identifies exact kind of context */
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

四组字段撑起全部机制：`parent/firstchild/prevchild/nextchild` 是树；
`methods` 是虚函数表，四种分配器都藏在这一个指针后面（§6 展开）；
`name` 是 `pg_backend_memory_contexts` 里你看到的那一列。

palloc 干的事因此只有一件：拿当前上下文，调它的 alloc
（`src/backend/utils/mmgr/mcxt.c:palloc`）：

```c
/* src/backend/utils/mmgr/mcxt.c:1345-1365 (节选) */
void *
palloc(Size size)
{
	void	   *ret;
	MemoryContext context = CurrentMemoryContext;

	context->isReset = false;
	/*
	 * For efficiency reasons, we purposefully offload the handling of
	 * allocation failures to the MemoryContextMethods implementation as
	 * this allows these checks to be performed only when an actual malloc
	 * needs to be done to request more memory from the OS.
	 */
	ret = context->methods->alloc(context, size, 0);
```

「当前上下文」就是全局变量 `CurrentMemoryContext`（`mcxt.c:CurrentMemoryContext`），
代码用 `MemoryContextSwitchTo` 换它——换完之后所有 palloc 都落进新
节点。「分配落在哪」跟代码写在哪个文件无关，只跟切换点有关。

树是进程一启动就建好的。`MemoryContextInit` 建 `TopMemoryContext`
并把 `CurrentMemoryContext` 指过去（`src/backend/utils/mmgr/mcxt.c:MemoryContextInit`）。

函数头注释还交代了一个多进程架构的关键事实：这一步只在 postmaster
里做一次，backend 是 fork 出来的，整棵初始化好的树直接继承
（`mcxt.c:MemoryContextInit`）。fork 之后各长各的，互不可见——每个连接是一棵
独立的树，这句话的物理来源就在这。

一条查询跑起来后，这棵树会长成图 1 的形状。每个框是一个标签，框
与框的连线就是 parent/firstchild 指针：

```mermaid
flowchart TB
    TOP["TopMemoryContext<br/>进程私有内存的根"]
    CACHE["CacheMemoryContext<br/>relcache 等系统缓存"]
    ABORT["TransactionAbortContext<br/>32KB 常驻备用"]
    PORTAL["TopPortalContext"]
    PC["PortalContext<br/>每条 SQL 一个"]
    EXEC["ExecutorState<br/>per-query context"]
    EXPR["ExprContext<br/>按行重置"]
    MAIN["TupleSort main<br/>work_mem 预算记在这里"]
    SORT["TupleSort sort<br/>每批一死"]
    CALLER["Caller tuples<br/>Bump 或 AllocSet"]
    TOP --> CACHE
    TOP --> ABORT
    TOP --> PORTAL
    PORTAL --> PC
    PC --> EXEC
    EXEC --> EXPR
    EXEC --> MAIN
    MAIN --> SORT
    MAIN --> CALLER
    style TOP fill:#dcfce7,stroke:#15803d,color:#000
    style MAIN fill:#dbeafe,stroke:#1d4ed8,color:#000
    style EXPR fill:#fef9c3,stroke:#a16207,color:#000
```

后面六个现场全是这套机制的展开，先立三条要逐个验证的推论：分配只
落在 CurrentMemoryContext 指的节点；reset 一个节点连子孙一起删
（§5）；挂在根上的分配只有进程退出才回收（§4）。

## 1. 现场 1：pg_backend_memory_contexts，把树拍下来

### 1.1 基线

一个刚连上、什么都没做的会话：

```sql
SELECT name, type, level, total_bytes
FROM pg_backend_memory_contexts
WHERE level <= 2 ORDER BY level, total_bytes DESC LIMIT 10;
```

```text
          name           |   type   | level | total_bytes
-------------------------+----------+-------+-------------
 TopMemoryContext        | AllocSet |     1 |       99456
 CacheMemoryContext      | AllocSet |     2 |      524288
 Timezones               | AllocSet |     2 |      104112
 MessageContext          | AllocSet |     2 |       65536
 WAL record construction | AllocSet |     2 |       49760
 TransactionAbortContext | AllocSet |     2 |       32768
 smgr relation table     | AllocSet |     2 |       32768
 Type information cache  | AllocSet |     2 |      24624
 GUCMemoryContext        | AllocSet |     2 |      24576
 Operator lookup cache   | AllocSet |     2 |      24576
```

这就是进程私有内存的树状地图：`TopMemoryContext` 是根（level 1，
99 KB），level 2 各管一摊——缓存、时区表、消息缓冲、WAL 组装。
视图读的是当前后端自己
（`src/backend/utils/adt/mcxtfuncs.c:pg_get_backend_memory_contexts`），没有别的会话。

`type` 列不是字符串枚举，是节点 NodeTag 的翻译，视图里就是一段
switch，四种取值一一对应四个分配器实现
（`src/backend/utils/adt/mcxtfuncs.c:PutMemoryContextsStatsTupleStore`）。基线里只见
AllocSet，不是别的分配器不存在，是这个会话还没跑出用它们的东西
——§6.1 会把它们全部找出来。

### 1.2 看别的会话：pg_log_backend_memory_contexts

这张视图只看当前会话。要看别的后端，用
`pg_log_backend_memory_contexts(pid)` 把指定后端的整棵树倒进服务器
日志（`src/backend/utils/adt/mcxtfuncs.c:pg_log_backend_memory_contexts`）。合理用法是让目标
会话跑重查询，中途取一次快照，与跑完后的样子做对比。

后台会话 D 跑一个大排序（512 MB 预算），取到的半路快照：

```text
2026-12-16 22:19:46 EST LOG:  logging memory contexts of PID 98483
LOG:  level: 1; TopMemoryContext: 132224 total in 6 blocks; 32280 free (16 chunks); 99944 used
LOG:  level: 4; ExecutorState: 32768 total in 3 blocks; 11952 free (3 chunks); 20816 used
LOG:  level: 5; TupleSort main: 50339888 total in 2 blocks; 408 free (0 chunks); 50339480 used
LOG:  level: 6; TupleSort sort: 8192 total in 1 blocks; 7952 free (0 chunks); 240 used
```

查询执行到一半的树多出了整条查询枝：`ExecutorState` 挂在深处，它
下面的 `TupleSort main` 已经吃进 50 MB——还在长，目标是装下全部
待排元组。这 50 MB 不在 TopMemoryContext 里，是挂在刚建好的子树
自己的名下。排完再看，查询枝整棵消失，树回到 1.1 的基线，
level 4/5/6 那几行找不到了。

这个函数的防呆值得记一笔：对一个已退出的 PID 调用，返回的是
WARNING 而不是报错（`src/backend/utils/adt/mcxtfuncs.c:pg_log_backend_memory_contexts`，`PID
%d is not a PostgreSQL server process`）——方便上层拿结果集循环
逐个试。

### 1.3 树为什么长这样：寿命即标签

1.2 的快照给了个具体问题：排序为什么有两个自己的上下文？源码里
建它们的地方明写了分工（`src/backend/utils/sort/tuplesort.c:tuplesort_begin_common`）：

```c
/* src/backend/utils/sort/tuplesort.c:653-667 */
	/*
	 * Memory context surviving tuplesort_reset.  This memory context holds
	 * data which is useful to keep while sorting multiple similar batches.
	 */
	maincontext = AllocSetContextCreate(CurrentMemoryContext,
										"TupleSort main",
										ALLOCSET_DEFAULT_SIZES);

	/*
	 * Create a working memory context for one sort operation.  The content of
	 * this context is deleted by tuplesort_reset.
	 */
	sortcontext = AllocSetContextCreate(maincontext,
										"TupleSort sort",
										ALLOCSET_DEFAULT_SIZES);
```

两个上下文，两种寿命：`TupleSort main` 活过 `tuplesort_reset`，
批次间复用；`TupleSort sort` 每批一死，reset 时整体清空。日志里
那两行的名字就是这里的第二个实参。

## 2. 现场 2：work_mem——126 MB 的外溢与 260 MB 的内存

### 2.1 同一条 SQL，两种结局

`work_mem = '1MB'`，全量排序 300 万行：

```text
->  Sort (actual rows=3000000.00 loops=1)
      Sort Key: sortdemo.payload
      Sort Method: external merge  Disk: 126256kB
      Buffers: shared hit=2521 read=25578, temp read=63122 written=63367
Execution Time: 1954.091 ms
```

`work_mem = '512MB'`，同一条：

```text
->  Sort (actual rows=3000000.00 loops=1)
      Sort Key: sortdemo.payload
      Sort Method: quicksort  Memory: 262367kB
Execution Time: 1073.704 ms
```

外溢那档，`log_temp_files=0` 在日志里留了对应记录：

```text
LOG:  temporary file: path "base/pgsql_tmp/pgsql_tmp98414.0", size 129286144
```

126256 kB 与 129286144 字节，除以 1024 正好对上——EXPLAIN 里的
Disk 数就是这些临时文件的合计大小（日志出口
`src/backend/storage/file/fd.c:ReportTemporaryFileUsage`）。

### 2.2 预算怎么记

先纠正一个常见理解：work_mem 不是「这个会话能用多少内存」，而是
每个排序/哈希节点各领一份的预算，三个 Sort 节点就是三份。并行排序
也不是把一份预算切给多个 worker——每个 worker 各跑各的 Sort，各领
一份全额（`nodeSort.c:ExecSort` 两次 tuplesort_begin 都直接传
work_mem）。总占用是乘法，不是除法。

Sort 节点把预算记在 `state->allowedMem`，创建时就定死，还带一个
64 KB 下限——注释说是防并行排序把预算平分后每个 worker 所剩无几
（`src/backend/utils/sort/tuplesort.c:tuplesort_begin_common`）。

收支只有一对宏在记：`LACKMEM` 看 `availMem` 是否变负，`USEMEM`/
`FREEMEM` 扣账还账（`src/backend/utils/sort/tuplesort.c:LACKMEM`）。

`availMem` 变负就是 LACKMEM——预算花完，走外溢。预算够的时候，
memtuples 数组按「用量未过半就翻倍」就地倍增
（`src/backend/utils/sort/tuplesort.c:grow_memtuples`），用超一半后改成
按余量一次扩到位。

预算撑不到底的路径在 `inittapes`：建逻辑磁带，磁带的底层就是
`BufFileCreateTemp` 开出的临时文件（`src/backend/utils/sort/logtape.c:LogicalTapeSetCreate`）
——2.1 日志里那个 `base/pgsql_tmp/pgsql_tmp98414.0` 的写入方就是它。

之后已排好的段倒进磁带、多路归并，EXPLAIN 里显示 external merge
（字面来源 `src/backend/utils/sort/tuplesort.c:tuplesort_method_name`）。

顺带钉掉两个常见误解。其一，`LIMIT 5` 的排序走第三条路
top-N heapsort，只维护 5 个元素的堆，几乎不吃预算——「小 LIMIT
也会外溢」通常是错觉。

其二，哈希类算子的预算是 `work_mem × hash_mem_multiplier`，乘数
默认 2.0（`guc_tables.c:ConfigureNamesReal`）。换算
明码在 `src/backend/executor/nodeHash.c:get_hash_memory_limit` 的
`get_hash_memory_limit`：

```c
/* src/backend/executor/nodeHash.c:3621-3633 */
size_t
get_hash_memory_limit(void)
{
	double		mem_limit;

	/* Do initial calculation in double arithmetic */
	mem_limit = (double) work_mem * hash_mem_multiplier * 1024.0;

	/* Clamp in case it doesn't fit in size_t */
	mem_limit = Min(mem_limit, (double) SIZE_MAX);

	return (size_t) mem_limit;
}
```

调优时给排序和给哈希留余量，要按这两条线分别算。

## 3. 现场 3：单次分配的上限，1GB 少一字节

### 3.1 先把边界试出来

单次 palloc 有个硬上限。在 psql 里逼近它：

```sql
SELECT length(repeat('x', 1073741819));   -- 成功,返回 1073741819
SELECT repeat('x', 1073741820);           -- 失败
ERROR:  requested length too large
```

1073741819 = 2³⁰ − 5。加上 text 头部 4 字节，结果是
1073741823 = 2³⁰ − 1——正好是天花板本身。再多 1 字节，repeat 自己
的预检查先拦下，报错更客气（`src/backend/utils/adt/oracle_compat.c:lpad`）。

这个预检查在 SQL 函数层，判据就是 `AllocSizeIsValid(bytelen)`——
SQL 函数层和分配器层查的是同一个天花板，只是文案不同。

### 3.2 谁守着天花板

函数层的预检查可以绕开。本文带的演示扩展 `palloc_demo` 有个裸探针
`palloc_raw(bytes)`，里面就是一个不加检查的 palloc：

```text
SELECT palloc_raw(1073741824);
ERROR:  invalid memory alloc request size 1073741824
```

先修正一个流传很广的说法：这个检查不在 palloc 本体里。palloc 把
失败处理整体下放给上下文的方法表，换来热路径零开销（§0 引过的
`mcxt.c:palloc`）。真正的检查点是一个内联函数，每个分配器在
「真要去 malloc」的路径上调它
（`src/include/utils/memutils_internal.h:MemoryContextCheckSize`）：

```c
/* src/include/utils/memutils_internal.h:166-175 */
static inline void
MemoryContextCheckSize(MemoryContext context, Size size, int flags)
{
	if (unlikely(!AllocSizeIsValid(size)))
	{
		if (!(flags & MCXT_ALLOC_HUGE) || !AllocHugeSizeIsValid(size))
			MemoryContextSizeFailure(context, size, flags);
	}
}
```

超线后的报错全文只有一行（`src/backend/utils/mmgr/mcxt.c:MemoryContextSizeFailure`）：

```c
/* src/backend/utils/mmgr/mcxt.c:1177-1181 */
void
MemoryContextSizeFailure(MemoryContext context, Size size, int flags)
{
	elog(ERROR, "invalid memory alloc request size %zu", size);
}
```

四种分配器在哪一步调它，各不相同，这条链正好把 §6 要讲的差异提前
亮出来：aset 只在「真要去 malloc」的路径查——8 KB 以下先查空闲
链表，命中了根本到不了检查；超 8 KB 走 AllocSetAllocLarge，入口先
查（`src/backend/utils/mmgr/aset.c:AllocSetAllocLarge`）。

bump 与 generation 在各自 alloc 的开头查（`bump.c:BumpAllocLarge`、
`generation.c:GenerationAllocLarge`）。slab 最严：请求尺寸必须精确等于定死的
chunkSize，差一字节都不行（`src/backend/utils/mmgr/slab.c:SlabAlloc`）。

天花板的定义在 `src/include/utils/memutils.h:MaxAllocSize`，为什么偏偏是
1GB，注释里有正解：

```c
/* src/include/utils/memutils.h:31-40 (节选) */
 * palloc() enforces MaxAllocSize, chosen to correspond to the limiting size
 * of varlena objects under TOAST.  See VARSIZE_4B() and related macros in
 * postgres.h.  Many datatypes assume that any allocatable size can be
 * represented in a varlena header.  This limit also permits a caller to use
 * an "int" variable for an index into or length of an allocation.  Callers
 * careful to avoid these hazards can access the higher limit with
 * MemoryContextAllocHuge().  Both limits permit code to assume that it may
 * compute twice an allocation's size without overflow.
 */
#define MaxAllocSize	((Size) 0x3fffffff) /* 1 gigabyte - 1 */
```

上限不是拍脑袋：varlena（text/bytea 等变长类型）的 4 字节头里留给
长度的只有 30 个比特——头注释里四种布局全都标着「up to 1G」
（`src/include/varatt.h`）。数据类型们默认「可分配就能装进
变长头」，大量代码还靠这个上限保证 int 下标和乘 2 不溢出。

真要更大，走 `MemoryContextAllocHuge()`（`mcxt.c:MemoryContextAllocHuge` 起）那条放宽
通道，上限换成 `MaxAllocHugeSize` = SIZE_MAX/2
（`src/include/utils/memutils.h:MaxAllocHugeSize`）。

放宽通道有真实作用点：排序的元组数组倍增时用它封顶，防 32 位机器
上请求被拒（`src/backend/utils/sort/tuplesort.c:grow_memtuples`）。

生产上撞到这一层的样子是「字段太大导致查询炸」：string_agg、
数组、大 json 的累计值过了 1 GB 就是这条。它不看 work_mem，是写死
的类型边界，调参救不了。分配分支画进图 2：

```mermaid
flowchart TB
    P["palloc size"] -->|"CurrentMemoryContext.methods.alloc"| CHK{"MemoryContextCheckSize<br/>超过 MaxAllocSize?"}
    CHK -->|"是"| SF["MemoryContextSizeFailure<br/>invalid memory alloc request size"]
    CHK -->|"否"| DISP{"上下文类型"}
    DISP -->|"AllocSet"| BIG{"size 超过 8K?"}
    BIG -->|"是"| LARGE["AllocSetAllocLarge<br/>一个请求一块 malloc"]
    BIG -->|"否"| FL{"空闲链表命中?"}
    FL -->|"是"| HIT["摘下空闲块直接用"]
    FL -->|"否"| BLK{"当前块装得下?"}
    BLK -->|"是"| CF["AllocSetAllocChunkFromBlock"]
    BLK -->|"否"| FN["AllocSetAllocFromNewBlock"]
    DISP -->|"Bump"| BP["块尾指针前移<br/>无 chunk 头"]
    DISP -->|"Slab"| SL["size 必须等于 chunkSize"]
    DISP -->|"Generation"| GEN["块内顺序分配<br/>空块整块复用"]
    style SF fill:#fee2e2,stroke:#b91c1c,color:#000
```

## 4. 现场 4：泄漏长什么样——50 MB 住进 TopMemoryContext

「泄漏」在 PG 里不是抽象概念，它在 `pg_backend_memory_contexts`
里逐字节可见。还是那个演示扩展，两个探针函数：`palloc_top(bytes)`
把分配显式搬进 `TopMemoryContext`，`palloc_local(bytes)` 在当前
上下文里分配。

有个前提必须先说：以下实验必须在同一个会话里跑完整段——每个
psql 连接是棵独立的树（§0 说过 fork 的来源），跨会话对比没有意义。
第一版实验逐条语句单独开 psql，数字怎么都对不上才发现这点：

```sql
SELECT total_bytes FROM pg_backend_memory_contexts WHERE name='TopMemoryContext';
-- 99456
SELECT palloc_top(52428800);   -- 每次往根上挂 50MB
SELECT palloc_top(52428800);
SELECT total_bytes FROM pg_backend_memory_contexts WHERE name='TopMemoryContext';
-- 104957152   (99456 + 100MB,一分不差)
```

之后无论这条会话再跑多少条 SQL、报多少次错，这 100 MB 都不会变
——挂到根上下文上的内存，只有进程退出一条回收路径：

```text
\q 退出后重连
SELECT total_bytes FROM pg_backend_memory_contexts WHERE name='TopMemoryContext';
-- 99456   干干净净
```

这是内核开发里贴错标签的经典事故形态：本想在查询上下文里临时存个
结构，抄了别处 `MemoryContextSwitchTo(TopMemoryContext)` 的样板
忘了切回来——每个查询漏 50 MB，长会话半天就 OOM。
`shared_preload_libraries` 里的第三方扩展是最常见的来源。

生产上还有一个免费的定位器：真 OOM 时引擎自己会把整棵树拍进错误
报告，统一出口在
`MemoryContextAllocationFailure`（`src/backend/utils/mmgr/mcxt.c:MemoryContextAllocationFailure`）：

```c
/* src/backend/utils/mmgr/mcxt.c:1156-1170 */
void *
MemoryContextAllocationFailure(MemoryContext context, Size size, int flags)
{
	if ((flags & MCXT_ALLOC_NO_OOM) == 0)
	{
		if (TopMemoryContext)
			MemoryContextStats(TopMemoryContext);
		ereport(ERROR,
				(errcode(ERRCODE_OUT_OF_MEMORY),
				 errmsg("out of memory"),
				 errdetail("Failed on request of size %zu in memory context \"%s\".",
						   size, context->name)));
	}
	return NULL;
}
```

两样东西都给了：`MemoryContextStats(TopMemoryContext)` 把整棵树
dump 进日志；errdetail 带上「谁在哪个上下文要内存」。加上 §1 的
对比快照，多数泄漏不用重启就能圈出范围。

补一个对照细节：泄漏存在的前提下触发一次分配报错
（`palloc_raw(1073741824)` 的 ERROR），这 100 MB 分毫未动——错误
只清查询期上下文，够不着根上的存量。为什么不对称，§5 说完按行
回收就清楚了。

## 5. 现场 5：每行重置的 ExprContext

### 5.1 预想 750 MB，实测 50 MB

同一个 palloc，换个上下文，行为完全不同。这一节的实验原本这么
设计：让后台会话 D 跑「每行泄 50 MB、共 15 行」的查询，每行睡 1
秒留出观测窗口，预想执行期内存一路涨到 750 MB——

```sql
SELECT palloc_local(52428800), pg_sleep(1) FROM generate_series(1,15);
```

第一次快照拍出来，一度以为实验写错了。查询明明执行到第 7 行上下，
累计申请已约 350 MB，日志里却只有这么两行：

```text
LOG:  level: 4; ExecutorState: 32816 total in 3 blocks; 7352 free (7 chunks); 25464 used
LOG:  level: 4; ExprContext: 52437040 total in 2 blocks; 7744 free (0 chunks); 52429296 used
```

`ExecutorState` 总共 32 KB，多出来的内存全在一个 `ExprContext`
里，而且恰好是 50 MB——不是 350 MB。这不是实验失败，恰好是机制
本身：函数调用里的 palloc 落在执行器的按行上下文里，每行结束整体
重置，所以无论跑多少行，峰值就是单行的 50 MB。

### 5.2 按行上下文的创建与回收

执行器初始化时给每个 ExprContext 配一小块按行内存，名字就叫
"ExprContext"（`src/backend/executor/execUtils.c:CreateExprContextInternal`）。行边界
的重置是一个宏，展开只有一句
（`src/include/executor/executor.h:ResetExprContext`）：

```c
/* src/include/executor/executor.h:646-647 */
#define ResetExprContext(econtext) \
	MemoryContextReset((econtext)->ecxt_per_tuple_memory)
```

宏展开指向的 `MemoryContextReset`，语义要读准——它清自己名下的
分配，还把子孙节点整个删掉（`src/backend/utils/mmgr/mcxt.c:MemoryContextReset`）：

```c
/* src/backend/utils/mmgr/mcxt.c:388-400 */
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

执行器在行边界成规模地做这件事。聚合器每组结束清一次，注释连
「为什么不用 ReScanExprContext」都交代了
（`src/backend/executor/nodeAgg.c:agg_retrieve_hash_table_in_memory`）。全后端这样的调用点
有 47 处，几乎全部在 src/backend/executor 下。

这解释了 SQL 函数的一个日常体验：PL/pgSQL 里循环 `PERFORM`，每行
的中间结果从不需要你操心释放——它们住在按行上下文里，行结束就清
掉了。

实验日志里的「total in 2 blocks」也能对上机制：50 MB 的单笔分配
超过 8 KB 上限，走 AllocSetAllocLarge 独占一块 malloc（§6.2 展开）
——两块 = keeper + 50 MB 大块。

### 5.3 往上还有三层回收

查询本身的生命终点还有一层范围更大的回收。每条 SQL 开跑时建一个 portal，
portal 自带一个上下文，出栈时整棵删除
（`src/backend/utils/mmgr/portalmem.c:PortalDrop`，`MemoryContextDelete(portal->portalContext)`）。

`MemoryContextDelete` 的删法值得多看一眼：不用递归，先下探到
叶子再回溯父层——注释明说栈深超限的错误发生时也可能正在清理中，
递归在这里会二次崩溃（`src/backend/utils/mmgr/mcxt.c:MemoryContextDelete`）。
查询期间长出来的整棵子树，在 portal 出栈时一次走清。

出错走的是同一套清理，只是入口不同。事务回滚先把工作现场切到一
个专用的小上下文（`src/backend/access/transam/xact.c:AtAbort_Memory`）：

```c
/* src/backend/access/transam/xact.c:1899-1913 (节选) */
static void
AtAbort_Memory(void)
{
	/* ... Switch into TransactionAbortContext, which should have some
	 * free space even if nothing else does. ... */
	if (TransactionAbortContext != NULL)
		MemoryContextSwitchTo(TransactionAbortContext);
}
```

`TransactionAbortContext` 在启动时预留 32 KB
（`src/backend/access/transam/xact.c:AtStart_Memory`），1.1 基线里那个
常驻项就是它——为崩溃时刻预留的空间，连别处都 OOM 时这里还有余量
可用。

随后 `AtAbort_Portals` 对每个非活动 portal 调
`MemoryContextDeleteChildren(portal->portalContext)`（`portalmem.c:AtAbort_Portals`），
查询枝在 abort 期间就清掉，不等 portal 出栈。

§4 末尾的不对称现在能解释了：回收按上下文划界，各管各的标签。
ERROR 能清到 portal 子树这一层，够不着 TopMemoryContext 上的存量
——除非进程退出。图 3 把五级回收边界按范围从小到大排开：

```mermaid
flowchart TB
    L1["行结束<br/>ResetExprContext 清 ecxt_per_tuple_memory"]
    L2["聚合组结束<br/>nodeAgg 逐组清行上下文"]
    L3["查询结束<br/>PortalDrop 整棵删 portalContext"]
    L4["事务中止<br/>AtAbort_Memory 切进 TransactionAbortContext<br/>AtAbort_Portals DeleteChildren"]
    L5["断连<br/>进程退出 整棵树随地址空间消失"]
    L1 --> L2
    L2 --> L3
    L4 --> L3
    L3 --> L5
    LEAK["挂在 TopMemoryContext 的分配"] -->|"只有这一层够得着"| L5
    style L4 fill:#fef9c3,stroke:#a16207,color:#000
    style L5 fill:#dcfce7,stroke:#15803d,color:#000
```

## 6. 现场 6：type 列里的四种分配器

### 6.1 一个空闲会话里就住着三种

§1 的基线里 `type` 列只有 AllocSet，那是因为基线太安静。换个查询
把类型看全：

```sql
SELECT DISTINCT type FROM pg_backend_memory_contexts;
-- AllocSet / Bump / Generation
SELECT name, type, total_bytes FROM pg_backend_memory_contexts
WHERE type IN ('Bump','Generation','Slab');
```

```text
       name        |    type    | total_bytes
-------------------+------------+-------------
 Caller tuples     | Bump       |        8080
 tuplestore tuples | Generation |       32768
```

一个空闲会话里就有三种，`type` 列的取值是上下文创建时选的分配器
（§1.1 的 switch）。剩下的 Slab 也有，只是藏得深——§6.2 给它找
现场。

### 6.2 各自主张什么

四种分配器实现同一张方法表：alloc、free_p、realloc、reset、
delete_context……全在 `MemoryContextMethods` 里
（`src/include/nodes/memnodes.h:MemoryContextMethods`），差异全在记账方式上。

AllocSet 是默认项。8 KB 以下的请求按 2 的幂分 11 档建空闲链表，
头注释与三个常量写在一起（`src/backend/utils/mmgr/aset.c:ALLOC_MINBITS`）：

```c
/* src/backend/utils/mmgr/aset.c:55-85 (节选) */
/*--------------------
 * Chunk freelist k holds chunks of size 1 << (k + ALLOC_MINBITS),
 * for k = 0 .. ALLOCSET_NUM_FREELISTS-1.
 *
 * Note that all chunks in the freelists have power-of-2 sizes.  This
 * improves recyclability: we may waste some space, but the wasted space
 * should stay pretty constant as requests are made and released.
 *--------------------
 */

#define ALLOC_MINBITS		3	/* smallest chunk size is 8 bytes */
#define ALLOCSET_NUM_FREELISTS	11
#define ALLOC_CHUNK_LIMIT	(1 << (ALLOCSET_NUM_FREELISTS-1+ALLOC_MINBITS))
```

8 KB 以下的 pfree 不还给 OS，是把块头摘下来挂回空闲链表等复用
（`src/backend/utils/mmgr/aset.c:AllocSetFree`）；reset 则清空链表，
只留 keeper 块，其余整块 free（`src/backend/utils/mmgr/aset.c:AllocSetReset`）。

§5 里 ExprContext 每行重置后重新长出来，keeper 块常驻就是复用的
那一部分。

超过 `ALLOC_CHUNK_LIMIT` 的请求走独占路径：一个请求一块 malloc，
free 时整块归还（`src/backend/utils/mmgr/aset.c:AllocSetAllocLarge`）：

```c
/* src/backend/utils/mmgr/aset.c:716-731 (节选) */
 * Helper for AllocSetAlloc() that allocates an entire block for the chunk.
 *
 * AllocSetAlloc()'s comment explains why this is separate.
 */
pg_noinline
static void *
AllocSetAllocLarge(MemoryContext context, Size size, int flags)
{
	AllocSet	set = (AllocSet) context;

	/* validate 'size' is within the limits for the given 'flags' */
	MemoryContextCheckSize(context, size, flags);
```

这个函数就是 §3 里 aset 的天花板检查点，分配路径的完整分支看图 2。

Bump 最激进：块尾一个指针，分配即前移，没有 chunk 头。头注释把
适用面与代价一次说全（`src/backend/utils/mmgr/bump.c`）：

```c
/* src/backend/utils/mmgr/bump.c:6-13 (头注释) */
 * Bump is a MemoryContext implementation designed for memory usages which
 * require allocating a large number of chunks, none of which ever need to be
 * pfree'd or realloc'd.  Chunks allocated by this context have no chunk header
 * and operations which ordinarily require looking at the chunk header cannot
 * be performed.  For example, pfree, realloc, GetMemoryChunkSpace and
 * GetMemoryChunkContext are all not possible with bump allocated chunks.  The
 * only way to release memory allocated by this context type is to reset or
 * delete the context.
```

代价不是软提醒，是硬报错（`src/backend/utils/mmgr/bump.c:BumpFree`）：

```c
/* src/backend/utils/mmgr/bump.c:616-620 */
void
BumpFree(void *pointer)
{
	elog(ERROR, "%s is not supported by the bump memory allocator", "pfree");
}
```

Slab 专收等大对象：建上下文时定死 chunkSize，块按 chunk 数切开。
它对碎片化的对策写在头注释里——优先往「最满的块」里放新分配，让
用尽的块整块退役（`src/backend/utils/mmgr/slab.c`）。

尺寸契约在分配入口硬卡：请求必须精确等于 chunkSize，否则报
「unexpected alloc chunk size」（`src/backend/utils/mmgr/slab.c:SlabAlloc`）
——§3.2 的天花板检查在这里以尺寸相等的形式实现。

典型用户是逻辑解码：ReorderBuffer 一次建两个 Slab，装变更对象与
事务对象（`reorderbuffer.c:ReorderBufferAllocate`）；
radix 树给每个节点尺寸类配一个 Slab
（`src/include/lib/radixtree.h`）。空闲会话看不到它，因为
这两处都不在普通查询的路径上。

Generation 按代回收，头注释的假设很具体：释放顺序近似分配顺序
（FIFO）才合适（`src/backend/utils/mmgr/generation.c`）：

```c
/* src/backend/utils/mmgr/generation.c:15-19 (头注释) */
 *	This memory context is based on the assumption that the chunks are freed
 *	roughly in the same order as they were allocated (FIFO), or in groups with
 *	similar lifespan (generations - hence the name of the context). This is
 *	typical for various queue-like use cases, i.e. when tuples are constructed,
 *	processed and then thrown away.
```

块内全空时不急着 free，而是放进 freeblock 复用一次，省一对
malloc/free（`src/backend/utils/mmgr/generation.c`）。谁在
用：tuplestore 的注释一句话交代了选型理由
（`src/backend/utils/sort/tuplestore.c:tuplestore_begin_common`）：

```c
/* src/backend/utils/sort/tuplestore.c:272-278 */
	/*
	 * The palloc/pfree pattern for tuple memory is in a FIFO pattern.  A
	 * generation context is perfectly suited for this.
	 */
	state->context = GenerationContextCreate(CurrentMemoryContext,
											 "tuplestore tuples",
											 ALLOCSET_DEFAULT_SIZES);
```

四种的分工一句话收拢：要单笔回收找 AllocSet，等大批量找 Slab，
只增不清找 Bump，队列式 FIFO 找 Generation——§7 按场景再收一次。

### 6.3 选型不是靠嘴：三处生产代码的实证

「按寿命和形状选分配器」如果只是口号，读注释就够了；好在 REL_18_7
里有三处同一段代码里的真选型，值得逐个看。

第一处：同一个排序，开关一个选项就换分配器。tuplesort 给元组建
"Caller tuples" 上下文时二选一（`src/backend/utils/sort/tuplesort.c:tuplesort_begin_batch`）：

```c
/* src/backend/utils/sort/tuplesort.c:762-778 (节选) */
	 * ... Note that the memtuples array of SortTuples is allocated
	 * in the parent context, not this context, because there is no need to
	 * free memtuples early.  For bounded sorts, tuples may be pfreed in any
	 * order, so we use a regular aset.c context so that it can make use of
	 * free'd memory.  When the sort is not bounded, we make use of a bump.c
	 * context as this keeps allocations more compact with less wastage.
	 * Allocations are also slightly more CPU efficient.
	 */
	if (TupleSortUseBumpTupleCxt(state->base.sortopt))
		state->base.tuplecontext = BumpContextCreate(state->base.sortcontext,
													 "Caller tuples",
													 ALLOCSET_DEFAULT_SIZES);
	else
		state->base.tuplecontext = AllocSetContextCreate(state->base.sortcontext,
														 "Caller tuples",
														 ALLOCSET_DEFAULT_SIZES);
```

判据是一行宏：排序没开 `TUPLESORT_ALLOWBOUNDED` 就用 Bump
（`src/include/utils/tuplesort.h:TupleSortUseBumpTupleCxt`）。bounded 排序会乱序 pfree
元组，只有 AllocSet 的空闲链表接得住——§6.1 里那个 Bump 的
"Caller tuples" 就是这条开关的产物。

第二处：HashAgg 一次建三个上下文，三种各管一摊。桶数组要翻倍并
释放旧的，用 AllocSet；哈希条目整表 reset 才死，用 Bump
（`src/backend/executor/nodeAgg.c:hash_create_memory`）：

```c
/* src/backend/executor/nodeAgg.c:2008-2051 (节选) */
	/*
	 * The meta context will be used for the bucket array of
	 * TupleHashEntryData (or arrays, in the case of grouping sets). As the
	 * hash table grows, the bucket array will double in size and the old one
	 * will be freed, so an AllocSet is appropriate.
	 */
	aggstate->hash_metacxt = AllocSetContextCreate(aggstate->ss.ps.state->es_query_cxt,
												   "HashAgg meta context",
												   ALLOCSET_DEFAULT_SIZES);

	/* ... The bump allocator can be used because the entries are not freed
	 * until the entire hash table is reset. ... */
	aggstate->hash_tablecxt = BumpContextCreate(aggstate->ss.ps.state->es_query_cxt,
												"HashAgg table context",
												ALLOCSET_DEFAULT_MINSIZE,
												ALLOCSET_DEFAULT_INITSIZE,
												maxBlockSize);
```

还有第三个：`hashcontext` 是 `CreateWorkExprContext` 建的按行
上下文，给 byref 传递值用，块大小跟着 work_mem 走
（`nodeAgg.c:hash_create_memory`）。一个算子三份内存三种契约，谁要 pfree、谁
整表死、谁每行清，注释写得一清二楚。

第三处：TidStore——VACUUM 收集死元组 TID 的容器。同一个创建点，
一个运行时开关决定分配器（`src/backend/access/common/tidstore.c:TidStoreCreateLocal`）：

```c
/* src/backend/access/common/tidstore.c:178-183 (节选) */
	/* Create a memory context for the TID storage */
	if (insert_only)
	{
		ts->rt_context = BumpContextCreate(CurrentMemoryContext,
										   "TID storage",
										   minContextSize,
										   initBlockSize,
										   maxBlockSize);
	}
```

只插入不删除的用法选 Bump；要边删边插就用 AllocSet，同一处创建点
的 else 分支就是 `AllocSetContextCreate`（`tidstore.c:TidStoreCreateLocal`）。同一份
代码两种选型并存，判据只有一个：这块内存需不需要单笔释放。

### 6.4 对扩展作者的启示

「按寿命和形状选分配器」的思路在扩展开发里同样适用：批量等大用
Slab，只增不清的批次用 Bump，要 pfree 拿 AllocSet。选错的代价不是
崩，是碎——碎片化在视图里看不见，只有上下文合计与进程 RSS 对不上
号时才查得出来。

## 7. 收尾：什么场景用什么分配器

回到开头那句 palloc 不是 malloc。六个现场走完，它落在三处：分配
带着标签，标签决定寿命（§0、§1）；标签同时是预算与回收的边界
（§2、§3、§5）；选分配器就是给内存形状挑契约（§6）。

排查内存问题的顺序跟着定下来：先看 `pg_backend_memory_contexts`
里哪个上下文在涨——涨在查询枝上是正常的，涨在 TopMemoryContext 上
才有问题（§4）；再对齐 work_mem 的「每节点一份、哈希另乘系数」
口径（§2）；最后才怀疑泄漏。三个层次各有各的账，混着看容易误判。

选分配器的判断收在一张速查表里：

| 你手里的内存 | 该用哪个 | 一句话理由 | 源码锚点 |
| --- | --- | --- | --- |
| 通用对象，要 pfree/repalloc | AllocSet | 空闲链表按 2 的幂复用单块 | `aset.c:AllocSetAlloc` |
| 一大批等大对象 | Slab | chunkSize 定死零碎片，最满块优先 | `slab.c:SlabAlloc` |
| 只增不清，整批回收 | Bump | 无 chunk 头最省最快，pfree 直接 ERROR | `bump.c:BumpFree` |
| FIFO 队列式生命周期 | Generation | 空块整块退役复用 | `generation.c` |
| 寿命要跨语句跨查询 | 挂长命的父上下文或 Top | 按行按查询的 reset 够不着它 | `mcxt.c:MemoryContextInit` |
| 单笔超过 1GB | MemoryContextAllocHuge | MaxAllocSize 是 varlena 头的天花板，不是硬上限 | `mcxt.c:MemoryContextAllocHuge` |

理解了这套机制，下一篇看[堆表与 MVCC](../../L04-access-heap/learning-path/06-heap-and-mvcc.md)
就顺下来了——L03 讲清了页怎么进内存、分配出来的内存怎么管，L04
接着讲一行数据在堆表里怎么存、怎么被找到，palloc 出来的那笔内存
里装的就是它。

## 8. 相关阅读

- [共享内存：六个现场与源码对照](../postgresql-shmem-scenes/index.html)——姊妹篇：所有 backend 共享的那一半内存怎么管理
- [pg内存管理](../mm/pgsql内存管理.md)——MemoryContext 树与 palloc 的实现细节走查
- [PostgreSQL 内存管理：一片共享内存，三座分配器，一座缓冲池](../postgresql-memory-management/index.html)——共享与私有的全景分层
- [缓冲区管理](../learning-path/05-buffer-manager.md)——排序实验里 shared read 的那 25000 个 buffer 从哪来
