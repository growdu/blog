---
description: "EXPLAIN 的 instrument 计数、等待事件的两级分类、pg_locks 与 LWLock 的粒度差、perf/gdb/injection_point 的落点。锚定 REL_18_7。"
tldr: "EXPLAIN 的字段由执行器的 instrument 计数器与 pgBufferUsage 差值填出来；等待事件是 32 位整数，高字节是类别、低 16 位是事件名；锁分 pg_locks 与 LWLock 两套坐标。"
difficulty: 3
---

# 性能剖析：把一条慢查询拆到函数一级

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。四层观测手段的机制主线：EXPLAIN 的 instrument 采集路径、pgBufferUsage 差值账、等待事件的 classId 编码与两级分类、pg_locks 与 LWLock 的粒度差、perf/strace/gdb/injection_point 的落点与代价。源码锚定 REL_18_7（`/work/ai/cwork/postgres-rel18_7`） | 2026-12-11 |

> 这一章是「PostgreSQL 源码内核」L19 阶段的主线章。L19 阶段的其他材料
> （火焰图方法论、pgbench 内部机制、SQL 测试集）讲的是**怎么用工具**；
> 这一章讲**工具背后的内核实现**——每一个观测数字，是哪一行代码写进去的。
>
> 读完这一章，你应该能回答：
>
> 1. `EXPLAIN (ANALYZE, BUFFERS)` 输出里的每一个字段，是哪个函数填的？
> 2. `pg_stat_activity` 里 `wait_event_type='Lock'` 和 `wait_event='relation'`
>    这两列是怎么算出来的？为什么 PG 10 之后名字全变了？
> 3. 为什么 `pg_locks` 里看不到缓冲池的争用？LWLock 到底在什么粒度上？
> 4. 一条查询慢得离谱时，你按什么顺序从 SQL 层一路挖到 `perf` 和 `gdb`？
>
> 配套源码：REL_18_7（`/work/ai/cwork/postgres-rel18_7`）。行号一律以这棵树为准。
>
> **版本边界**：本章的行号与结论针对 REL_18_7。等待事件的分类体系在
> PG 10、PG 17 各有一次大改，本章会明确标出改在哪、哪些结论不能往回套。

## 1 四层观测：分工与边界

慢查询的定位不是「一把尺子量到底」，而是**四层仪器，各管一段**。
把它们摆在一起，先看清各自的分工与盲区：

| 层 | 工具 | 能回答 | 看不见 | 代价 |
| --- | --- | --- | --- | --- |
| SQL 层 | `EXPLAIN (ANALYZE, BUFFERS, VERBOSE)` | 慢在哪个计划节点？读了多少块？过滤掉了多少行？ | 看不见系统调用、看不见 CPU 热点、看不见等待 | 要真跑一遍；`TIMING` 有计时开销 |
| 等待事件层 | `pg_stat_activity` / `pg_wait_events` / `pg_locks` | 进程此刻卡在哪种等待上？等的是哪把锁？ | LWLock 不可见；只有「快照」，没有历史 | 采样式的快照，会漏掉瞬时等待 |
| 系统层 | `perf` / `strace` / `/proc/<pid>/{stack,wchan}` | CPU 花在哪个函数？卡在哪个系统调用？内核态栈是什么？ | 语义层丢失，看不出「这是哪条 SQL」 | `perf` 需要权限；`strace` 会显著拖慢 |
| 内核层 | `gdb` 附加 / `injection_point` / `debug_print_*` | 此刻 C 栈长什么样？在这个源码位置主动停一下会怎样？ | 只能看一个瞬间，且会暂停目标进程 | 附加即暂停；注入点需要专门编译 |

四层的关系是**自上而下收敛**的：SQL 层最便宜但最粗，系统层最细但最贵。
实践中的顺序通常是：先用 SQL 层把范围缩到一个计划节点，再用等待事件层
判断是「等锁」还是「等 IO」，最后才动用 `perf` 或 `gdb`。

```mermaid
flowchart TB
    A["发现一条慢查询"] --> B["第 1 层：SQL 层<br/>EXPLAIN (ANALYZE, BUFFERS)"]
    B --> C{"计划节点里<br/>哪个最可疑？"}
    C -->|"读块数高"| D["查缓冲池命中<br/>pgBufferUsage 差值"]
    C -->|"Rows Removed 巨大"| E["查过滤条件<br/>nfiltered1/nfiltered2"]
    C -->|"时间花在自己身上"| F["进第 2 层"]
    D --> F
    E --> F
    F["第 2 层：等待事件<br/>pg_stat_activity"] --> G{"wait_event_type 是什么？"}
    G -->|"Lock"| H["查 pg_locks<br/>重量级锁粒度"]
    G -->|"LWLock"| I["LWLock 是进程内锁<br/>pg_locks 看不到"]
    G -->|"IO / Timeout"| J["查 pg_stat_io<br/>系统层 I/O 账"]
    G -->|"Client"| K["等客户端<br/>不是服务器慢"]
    H --> L["第 3 层：系统层<br/>perf / strace / proc"]
    I --> L
    J --> L
    L --> M["第 4 层：内核层<br/>gdb / injection_point"]
    M --> N["定位到具体函数"]

    style A fill:#f3f4f6,stroke:#6b7280,color:#000
    style B fill:#dbeafe,stroke:#1d4ed8,color:#000
    style F fill:#dbeafe,stroke:#1d4ed8,color:#000
    style L fill:#dbeafe,stroke:#1d4ed8,color:#000
    style M fill:#dbeafe,stroke:#1d4ed8,color:#000
    style N fill:#dcfce7,stroke:#16a34a,color:#000
```

注意这张图里的分叉：**等待事件层的 `wait_event_type` 是分流器**。
它决定了后面该往哪个方向查——等锁就去翻 `pg_locks`，等 IO 就去翻
`pg_stat_io`，等客户端那就跟服务器无关了。

## 2 SQL 层：EXPLAIN ANALYZE 的采集路径

`EXPLAIN` 的入口在 `src/backend/commands/explain.c`。这一节按调用顺序
走一遍，重点是搞清楚：**每一个字段是在哪个函数里被填上去的**。

### 1 三段式入口

EXPLAIN 的调用链是三段：

1. `ExplainOneQuery`（`src/backend/commands/explain.c:ExplainOneQuery`）——
   分派口。工具类语句走 `ExplainOneUtility`（`explain.c:ExplainOneUtility`），
   其余走 `standard_ExplainOneQuery`（`explain.c:standard_ExplainOneQuery`）；
2. `standard_ExplainOneQuery` —— **规划阶段**，负责跑 `pg_plan_query`
   并掐出规划耗时；
3. `ExplainOnePlan`（`explain.c:ExplainOnePlan`）—— **执行阶段**，负责跑计划、
   采集 instrument、然后把树打印出来。

关键在于第 2 步和第 3 步的分工：**`Planning Time` 与 `Execution Time`
是两个独立的计时器**，前者只覆盖 `pg_plan_query`（`explain.c:standard_ExplainOneQuery`），
后者覆盖 `ExecutorRun` 及其收尾。

### 2 instrument 选项怎么定下来

`ExplainOnePlan` 里决定「这次要不要采集 instrument」的地方，
`src/backend/commands/explain.c:ExplainOnePlan`：

```c
// src/backend/commands/explain.c:510-518
	if (es->analyze && es->timing)
		instrument_option |= INSTRUMENT_TIMER;
	else if (es->analyze)
		instrument_option |= INSTRUMENT_ROWS;

	if (es->buffers)
		instrument_option |= INSTRUMENT_BUFFERS;
	if (es->wal)
		instrument_option |= INSTRUMENT_WAL;
```

这张表是理解 EXPLAIN 行为的钥匙：

| 选项组合 | instrument_option | 后果 |
| --- | --- | --- |
| `EXPLAIN`（无 ANALYZE） | 0 | 不建 instrument 结构，计划**不执行** |
| `EXPLAIN ANALYZE` | `INSTRUMENT_ROWS` | 有行数与 loops，无逐节点耗时 |
| `EXPLAIN ANALYZE, TIMING off` | `INSTRUMENT_ROWS` | 同上；`TIMING off` 只是不打印，采集仍按 analyze 分支走 |
| `EXPLAIN ANALYZE, TIMING on` | `INSTRUMENT_TIMER` | 逐节点耗时 + 行数 |
| `+ BUFFERS` | 加 `INSTRUMENT_BUFFERS` | 采集缓冲计数 |
| `+ WAL` | 加 `INSTRUMENT_WAL` | 采集 WAL 计数（PG 13 起） |

`INSTRUMENT_TIMER` / `INSTRUMENT_ROWS` / `INSTRUMENT_BUFFERS` /
`INSTRUMENT_WAL` 这四个位定义在
`src/include/executor/instrument.h:InstrumentOption`（`InstrumentOption` 枚举）。
注意 `INSTRUMENT_ROWS` 也带行数——**行数不是 TIMING 的附赠**，
`TIMING off` 时行数照样有。

这四个位最终决定 `InstrAlloc`（`src/backend/executor/instrument.c:InstrAlloc`）
给每个计划节点分配多少个 `Instrumentation` 结构、要不要真的读时钟。

### 3 instrument 计数在执行器里怎么被采

instrument 结构的定义在 `src/include/executor/instrument.h:Instrumentation`：

```c
// src/include/executor/instrument.h:69-94
typedef struct Instrumentation
{
	/* Parameters set at node creation: */
	bool		need_timer;		/* true if we need timer data */
	bool		need_bufusage;	/* true if we need buffer usage data */
	bool		need_walusage;	/* true if we need WAL usage data */
	bool		async_mode;		/* true if node is in async mode */
	/* Info about current plan cycle: */
	bool		running;		/* true if we've completed first tuple */
	instr_time	starttime;		/* start time of current iteration of node */
	instr_time	counter;		/* accumulated runtime for this node */
	double		firsttuple;		/* time for first tuple of this cycle */
	double		tuplecount;		/* # of tuples emitted so far this cycle */
	BufferUsage bufusage_start; /* buffer usage at start */
	WalUsage	walusage_start; /* WAL usage at start */
	/* Accumulated statistics across all completed cycles: */
	double		startup;		/* total startup time (in seconds) */
	double		total;			/* total time (in seconds) */
	double		ntuples;		/* total tuples produced */
	double		ntuples2;		/* secondary node-specific tuple counter */
	double		nloops;			/* # of run cycles for this node */
	double		nfiltered1;		/* # of tuples removed by scanqual or joinqual */
	double		nfiltered2;		/* # of tuples removed by "other" quals */
	BufferUsage bufusage;		/* total buffer usage */
	WalUsage	walusage;		/* total WAL usage */
} Instrumentation;
```

采集的时机由执行器的**取元组路径**决定。`ExecProcNode` 在第一次调用时
（`src/backend/executor/execProcnode.c:ExecProcNodeFirst`）判断要不要换包装器：

```c
// src/backend/executor/execProcnode.c:459-469
	/*
	 * If instrumentation is required, change the wrapper to one that just
	 * does instrumentation.  Otherwise we can dispense with all wrappers and
	 * have ExecProcNode() directly call the relevant function from now on.
	 */
	if (node->instrument)
		node->ExecProcNode = ExecProcNodeInstr;
	else
		node->ExecProcNode = node->ExecProcNodeReal;

	return node->ExecProcNode(node);
```

这段设计是为了**零开销**：不开 instrument 时，`ExecProcNode` 直接调
真实函数，连包装层都不存在。开了之后走 `ExecProcNodeInstr`
（`execProcnode.c:ExecProcNodeInstr`）：

```c
// src/backend/executor/execProcnode.c:479-490
ExecProcNodeInstr(PlanState *node)
{
	TupleTableSlot *result;

	InstrStartNode(node->instrument);

	result = node->ExecProcNodeReal(node);

	InstrStopNode(node->instrument, TupIsNull(result) ? 0.0 : 1.0);

	return result;
}
```

于是**每取一行元组，就打一对时钟**。`InstrStartNode`
（`src/backend/executor/instrument.c:InstrStartNode`）记下起点，
`InstrStopNode`（`instrument.c:InstrStopNode`）累加差值并加上缓冲计数：

```c
// src/backend/executor/instrument.c:66-80
/* Entry to a plan node */
void
InstrStartNode(Instrumentation *instr)
{
	if (instr->need_timer &&
		!INSTR_TIME_SET_CURRENT_LAZY(instr->starttime))
		elog(ERROR, "InstrStartNode called twice in a row");

	/* save buffer usage totals at node entry, if needed */
	if (instr->need_bufusage)
		instr->bufusage_start = pgBufferUsage;

	if (instr->need_walusage)
		instr->walusage_start = pgWalUsage;
}
```

注意 `INSTR_TIME_SET_CURRENT_LAZY`——**它不会重置已置位的时钟**。
如果 `InstrStartNode` 被连续调用两次，说明有节点在上一轮还没结束就
重新开始，代码直接 `elog(ERROR)`。这个断言是排查「节点被重入」的
现成探针。

### 4 loops 乘数：为什么必须乘上去

`InstrEndLoop`（`src/backend/executor/instrument.c:InstrEndLoop`）是**一轮循环
结束时**的汇总点：

```c
// src/backend/executor/instrument.c:138-165
/* Finish a run cycle for a plan node */
void
InstrEndLoop(Instrumentation *instr)
{
	double		totaltime;

	/* Skip if nothing has happened, or already shut down */
	if (!instr->running)
		return;

	if (!INSTR_TIME_IS_ZERO(instr->starttime))
		elog(ERROR, "InstrEndLoop called on running node");

	/* Accumulate per-cycle statistics into totals */
	totaltime = INSTR_TIME_GET_DOUBLE(instr->counter);

	instr->startup += instr->firsttuple;
	instr->total += totaltime;
	instr->ntuples += instr->tuplecount;
	instr->nloops += 1;

	/* Reset for next cycle (if any) */
	instr->running = false;
	INSTR_TIME_SET_ZERO(instr->starttime);
	INSTR_TIME_SET_ZERO(instr->counter);
	instr->firsttuple = 0;
	instr->tuplecount = 0;
}
```

它做的事是：**把这一轮（一个 loop）的统计累加到总量上，然后 `nloops += 1`**。

打印的时候，`ExplainNode` 里的 `src/backend/commands/explain.c:ExplainNode`：

```c
// src/backend/commands/explain.c:1829-1835
	if (es->analyze &&
		planstate->instrument && planstate->instrument->nloops > 0)
	{
		double		nloops = planstate->instrument->nloops;
		double		startup_ms = 1000.0 * planstate->instrument->startup / nloops;
		double		total_ms = 1000.0 * planstate->instrument->total / nloops;
		double		rows = planstate->instrument->ntuples / nloops;
```

**三个数字全都要除以 `nloops`**。为什么？

嵌套循环里，内层扫描节点会被调用 N 次（N = 外层行数）。
每一轮它都产出一个 tuple、耗掉一段时间。`instr->total` 是**所有轮次
的总和**，`instr->ntuples` 是**所有轮次产出的行数总和**。

于是：

- `total / nloops` = **每轮的平均耗时**——这是「这个节点单次干活多慢」；
- `ntuples / nloops` = **每轮平均产出行数**——这才是「这个节点返回了多少行」。

如果不乘这个除数，嵌套循环内层的 `rows` 会等于「总行数 × 循环次数」，
直接虚高一个数量级。同理，`Rows Removed by Filter` 也是**每轮的平均值**，
不是整条查询的过滤总数——这一点在诊断「为什么过滤了这么多行」时经常被
误读。

`nloops` 出现在 EXPLAIN 输出里的 `loops=1` 那一项。它告诉你**这个节点
被重跑了多少轮**。`loops=1` 说明是顺序执行；`loops=1000` 说明它在
嵌套循环里被重跑了 1000 次。

### 5 nfiltered1 与 nfiltered2：谁过滤的

两个「被过滤掉的行数」计数器由宏 `InstrCountFiltered1` /
`InstrCountFiltered2` 累加，定义在
`src/include/nodes/execnodes.h:InstrCountFiltered1`：

```c
// src/include/nodes/execnodes.h:1254-1269
/* Macros for inline access to certain instrumentation counters */
#define InstrCountTuples2(node, delta) \
	do { \
		if (((PlanState *)(node))->instrument) \
			((PlanState *)(node))->instrument->ntuples2 += (delta); \
	} while (0)
#define InstrCountFiltered1(node, delta) \
	do { \
		if (((PlanState *)(node))->instrument) \
			((PlanState *)(node))->instrument->nfiltered1 += (delta); \
	} while(0)
#define InstrCountFiltered2(node, delta) \
	do { \
		if (((PlanState *)(node))->instrument) \
			((PlanState *)(node))->instrument->nfiltered2 += (delta); \
	} while(0)
```

两者的语义差别在**过滤条件的位置**：

- **`nfiltered1`** —— 被「**主过滤条件**」滤掉的行。主过滤条件指的是
  计划节点上那个最核心的 `WHERE` 片段：`Seq Scan` 的 `Filter`、
  `Index Scan` 的 `Index Cond`（在部分节点里算 nfiltered2）、
  `Nested Loop` 的 `Join Filter`。
- **`nfiltered2`** —— 被「**其它条件**」滤掉的行，主要是
  **recheck 失败**：索引扫描取回的元组要回表再验一次条件，不通过就丢掉。

看索引扫描的代码就很清楚，`src/backend/executor/nodeIndexscan.c:IndexNextWithReorder`：

```c
// src/backend/executor/nodeIndexscan.c:278-288
		{
			econtext->ecxt_scantuple = slot;
			if (!ExecQualAndReset(node->indexqualorig, econtext))
			{
				/* Fails recheck, so drop it and loop back for another */
				InstrCountFiltered2(node, 1);
				/* allow this loop to be cancellable */
				CHECK_FOR_INTERRUPTS();
				goto next_indextuple;
			}
		}
```

位图堆扫描同理（`src/backend/executor/nodeBitmapHeapscan.c:BitmapHeapNext`）。
而**哈希连接**里两者都会用：`nfiltered2` 记 hash 表没匹配上的，
`nfiltered1` 记连接条件没通过的（`src/backend/executor/nodeHashjoin.c:ExecHashJoinImpl`）。

打印的入口是 `show_instrumentation_count`
（`src/backend/commands/explain.c:show_instrumentation_count`）：

```c
// src/backend/commands/explain.c:3964-3988
static void
show_instrumentation_count(const char *qlabel, int which,
						   PlanState *planstate, ExplainState *es)
{
	double		nfiltered;
	double		nloops;

	if (!es->analyze || !planstate->instrument)
		return;

	if (which == 2)
		nfiltered = planstate->instrument->nfiltered2;
	else
		nfiltered = planstate->instrument->nfiltered1;
	nloops = planstate->instrument->nloops;

	/* In text mode, suppress zero counts; they're not interesting enough */
	if (nfiltered > 0 || es->format != EXPLAIN_FORMAT_TEXT)
	{
		if (nloops > 0)
			ExplainPropertyFloat(qlabel, NULL, nfiltered / nloops, 0, es);
		else
			ExplainPropertyFloat(qlabel, NULL, 0.0, 0, es);
	}
}
```

`which` 参数就是 1 还是 2 的分流点。调用点决定了标签名，
`src/backend/commands/explain.c:ExplainNode` 附近能看到全套：

| 标签 | which | 出现在哪些节点 |
| --- | --- | --- |
| `Rows Removed by Index Recheck` | 2 | Index Scan / Index Only Scan / Bitmap Heap Scan |
| `Rows Removed by Filter` | 1 | 大部分扫描节点与聚合节点 |
| `Rows Removed by Join Filter` | 1 | Nested Loop / Hash Join / Merge Join |
| `Rows Removed by Conflict Filter` | 1 | ModifyTable（INSERT ON CONFLICT） |

### 6 Planning Time 与 Execution Time

两行代码，两个计时器：

- `Planning Time` 在 `src/backend/commands/explain.c:ExplainOnePlan`，
  值来自 `standard_ExplainOneQuery` 里对 `pg_plan_query` 的掐时
  （`standard_ExplainOneQuery()` 到 `explain.c:standard_ExplainOneQuery`）；
- `Execution Time` 在 `explain.c:ExplainOnePlan`，值来自 `ExplainOnePlan` 里
  `INSTR_TIME_SET_CURRENT(starttime)` 到
  `totaltime += elapsed_time(&starttime)` 之间的全部工作。

两者**不重叠**：规划在 `standard_ExplainOneQuery` 里完成，执行在
`ExplainOnePlan` 里完成。

有一件事要说清：**`Planning Time` 不是 GUC 控制的**。REL_18_7 的
`src/backend/utils/misc/guc_tables.c` 里没有 `track_planning` 这个参数
（我核对过整棵树，没有这个符号）。规划耗时是 `EXPLAIN` 自己无条件掐的，
`EXPLAIN`（不带 ANALYZE）也会打印 `Planning Time`。想单独优化规划耗时，
手段是减少优化器输入的规模（更准的统计信息、更小的 `search_path`），
而不是找一个开关把它关掉。

## 3 BUFFERS：pgBufferUsage 的差值账

`BUFFERS` 那一行数字不是「IO 次数」，而是**缓冲页访问的计数差值**。

### 7 计数从哪来

全局计数器 `pgBufferUsage` 定义在
`src/backend/executor/instrument.c:pgBufferUsage`，是一个进程级的全局结构。
缓冲管理器在每次命中或读取时累加它，
`src/backend/storage/buffer/bufmgr.c:AsyncReadBuffers` 是命中：

```c
// src/backend/storage/buffer/bufmgr.c:1899-1902
		if (persistence == RELPERSISTENCE_TEMP)
			pgBufferUsage.local_blks_hit += 1;
		else
			pgBufferUsage.shared_blks_hit += 1;
```

读取时（`bufmgr.c:AsyncReadBuffers`）：

```c
// src/backend/storage/buffer/bufmgr.c:1969-1972
		if (persistence == RELPERSISTENCE_TEMP)
			pgBufferUsage.local_blks_read += io_buffers_len;
		else
			pgBufferUsage.shared_blks_read += io_buffers_len;
```

注意 `persistence` 这个分岔：**临时表算 `local`，普通表算 `shared`**。
这就是 EXPLAIN 里 `shared` / `local` / `temp` 三组的来源。

`BufferUsage` 结构本身在 `src/include/executor/instrument.h:BufferUsage`，
十个计数器加六个耗时字段。

### 8 差值怎么算出来

`EXPLAIN` 的做法是：**规划前拍一张快照，执行后拍一张，相减**。
`src/backend/commands/explain.c:standard_ExplainOneQuery`：

```c
// src/backend/commands/explain.c:348-356
	if (es->buffers)
		bufusage_start = pgBufferUsage;
	INSTR_TIME_SET_CURRENT(planstart);

	/* plan the query */
	plan = pg_plan_query(query, queryString, cursorOptions, params);

	INSTR_TIME_SET_CURRENT(planduration);
	INSTR_TIME_SUBTRACT(planduration, planstart);
```

差值在 `explain.c:standard_ExplainOneQuery`：

```c
// src/backend/commands/explain.c:364-369
	/* calc differences of buffer counters. */
	if (es->buffers)
	{
		memset(&bufusage, 0, sizeof(BufferUsage));
		BufferUsageAccumDiff(&bufusage, &pgBufferUsage, &bufusage_start);
	}
```

**这里有一个容易被忽略的事实**：快照是在**规划之前**拍的，
所以 `BUFFERS` 那一行包含**规划阶段**的缓冲访问（读系统目录等），
而不只是执行阶段的。规划阶段的缓冲计数会出现在 EXPLAIN 输出末尾的
`Planning:` 那一节里（`explain.c:ExplainOnePlan` 附近的 `show_buffer_usage` 调用），
但两处会不会重复计算，取决于 `peek_buffer_usage`
（`src/backend/commands/explain.c:peek_buffer_usage`）的判断逻辑。

### 9 shared hit 与 shared read 的区别

| 计数 | 含义 | 判读 |
| --- | --- | --- |
| `shared hit` | 在**共享缓冲池**里找到了这一页 | 命中 OS 页缓存与 PG 缓冲池，**没有发生磁盘 IO** |
| `shared read` | 缓冲池里没有，**从操作系统读进来** | 发生了物理读（或至少是文件读系统调用） |
| `shared dirtied` | 这一页在内存里被改脏 | 需要写回（未必当场落盘） |
| `shared written` | 这一页被**写回磁盘** | 真正的物理写 |
| `local hit/read` | 临时表（临时缓冲池） | `local` 就是临时表的账 |
| `temp read/write` | 临时文件 | 排序、哈希表溢出到磁盘 |

**判读的关键**：`shared hit` 高说明数据在缓存里。
这时候把 `random_page_cost` 调高通常收益有限——缓存已经帮你把随机访问
变成了内存访问，代价模型里的「随机页要落盘」假设本来就已经偏保守了。
反过来，`shared read` 占比高，说明真的在吃 IO。

### 10 I/O timing 与 track_io_timing

EXPLAIN 里的 `I/O Timings:` 段（`src/backend/commands/explain.c:show_buffer_usage`
附近）报的是读写的毫秒数。它的数据来自 `BufferUsage` 里的
`shared_blk_read_time` 等字段。

**这些耗时只有在 `track_io_timing = on` 时才有值**。
GUC 定义在 `src/backend/utils/misc/guc_tables.c:ConfigureNamesBool`，默认 `false`。

为什么默认关？因为它有开销。计时由
`pgstat_prepare_io_time`（`src/backend/utils/activity/pgstat_io.c:pgstat_prepare_io_time`）
完成：

```c
// src/backend/utils/activity/pgstat_io.c:90-108
instr_time
pgstat_prepare_io_time(bool track_io_guc)
{
	instr_time	io_start;

	if (track_io_guc)
		INSTR_TIME_SET_CURRENT(io_start);
	else
	{
		/*
		 * There is no need to set io_start when an IO timing GUC is disabled.
		 * Initialize it to zero to avoid compiler warnings and to let
		 * pgstat_count_io_op_time() know that timings should be ignored.
		 */
		INSTR_TIME_SET_ZERO(io_start);
	}

	return io_start;
}
```

关掉的时候连时钟都不读，直接置零。**开着的代价是每次 IO 操作两次
读时钟**——在 IO 密集的负载上，这个开销可以到几个百分点。
这是一个「诊断时开、生产上关」的参数。

`track_io_timing` 同时也决定 `pg_stat_database` 里的
`blk_read_time` / `blk_write_time` 有没有数。开了它，
`pg_stat_io` 里的 `read_time` / `write_time` 才有值。

## 4 等待事件：一个 32 位整数，两级分类

### 11 编码方式

等待事件在共享内存里就是一个 32 位无符号整数，存放在 `PGPROC` 的
`wait_event_info` 字段（`src/include/storage/proc.h:wait_event_info`）。

编码规则写在 `src/include/utils/wait_event.h` 的注释里：
**第一个字节是 class（等待类型），后三个字节是具体事件**。
源码里对应两个掩码（`src/backend/utils/activity/wait_event.c:my_wait_event_info`）：

```c
// src/backend/utils/activity/wait_event.c:42-43
#define WAIT_EVENT_CLASS_MASK	0xFF000000
#define WAIT_EVENT_ID_MASK		0x0000FFFF
```

class 的取值来自 `src/include/utils/wait_classes.h:PG_WAIT_LWLOCK`：

```c
// src/include/utils/wait_classes.h:18-27
#define PG_WAIT_LWLOCK				0x01000000U
#define PG_WAIT_LOCK				0x03000000U
#define PG_WAIT_BUFFERPIN			0x04000000U
#define PG_WAIT_ACTIVITY			0x05000000U
#define PG_WAIT_CLIENT				0x06000000U
#define PG_WAIT_EXTENSION			0x07000000U
#define PG_WAIT_IPC					0x08000000U
#define PG_WAIT_TIMEOUT				0x09000000U
#define PG_WAIT_IO					0x0A000000U
#define PG_WAIT_INJECTIONPOINT		0x0B000000U
```

上报只有两条极简的路径，`src/include/utils/wait_event.h:pgstat_report_wait_start`：

```c
// src/include/utils/wait_event.h:68-89
static inline void
pgstat_report_wait_start(uint32 wait_event_info)
{
	/*
	 * Since this is a four-byte field which is always read and written as
	 * four-bytes, updates are atomic.
	 */
	*(volatile uint32 *) my_wait_event_info = wait_event_info;
}

/* ----------
 * pgstat_report_wait_end() -
 *
 *	Called to report end of a wait.
 * ----------
 */
static inline void
pgstat_report_wait_end(void)
{
	/* see pgstat_report_wait_start() */
	*(volatile uint32 *) my_wait_event_info = 0;
}
```

**一次赋值，一个 volatile 写**。这是刻意设计的：等待事件的上报发生在
关键路径上，不能有锁、不能有函数调用的额外开销。

### 12 两级结构的落地

`pg_stat_activity` 里的 `wait_event_type` 与 `wait_event` 两列，
由 `pg_stat_get_activity`（`src/backend/utils/adt/pgstatfuncs.c:pg_stat_get_activity`）
从同一个整数里解出来，`pgstatfuncs.c:pg_stat_get_activity` 附近：

```c
// src/backend/utils/adt/pgstatfuncs.c:451-453
				raw_wait_event = UINT32_ACCESS_ONCE(proc->wait_event_info);
				wait_event_type = pgstat_get_wait_event_type(raw_wait_event);
				wait_event = pgstat_get_wait_event(raw_wait_event);
```

两个函数是分开的：

- `pgstat_get_wait_event_type`（`src/backend/utils/activity/wait_event.c:pgstat_get_wait_event_type`）
  —— 取高字节，返回**类型名**；
- `pgstat_get_wait_event`（`wait_event.c:pgstat_get_wait_event`）—— 取低字节，返回
  **具体事件名**。

类型名的映射表就在 `wait_event.c:pgstat_get_wait_event_type` 那个 switch 里：

```c
// src/backend/utils/activity/wait_event.c:384-419
	switch (classId)
	{
		case PG_WAIT_LWLOCK:
			event_type = "LWLock";
			break;
		case PG_WAIT_LOCK:
			event_type = "Lock";
			break;
		case PG_WAIT_BUFFERPIN:
			event_type = "BufferPin";
			break;
		case PG_WAIT_ACTIVITY:
			event_type = "Activity";
			break;
		case PG_WAIT_CLIENT:
			event_type = "Client";
			break;
		case PG_WAIT_EXTENSION:
			event_type = "Extension";
			break;
		case PG_WAIT_IPC:
			event_type = "IPC";
			break;
		case PG_WAIT_TIMEOUT:
			event_type = "Timeout";
			break;
		case PG_WAIT_IO:
			event_type = "IO";
			break;
		case PG_WAIT_INJECTIONPOINT:
			event_type = "InjectionPoint";
			break;
		default:
			event_type = "???";
			break;
	}
```

### 13 三次改版：分类怎么变成今天这副样子

这一段历史值得单独讲，因为**老文章里的字段名在 PG 10 之后全部对不上了**。

**PG 9.6**（提交 `53be0b1add7`，2016-03）引入等待事件，
`pg_stat_activity` 加了两列 `wait_event_type` / `wait_event`。
那时 `wait_event_type` 只有四种取值：

```
LWLockNamed / LWLockTranche / Lock / BufferPin
```

含义分别是：

- `LWLockNamed` —— 具名 LWLock（如 `ShmemIndexLock`）；
- `LWLockTranche` —— 按 tranche 批量加锁的 LWLock（如 `BufferContent`）；
- `Lock` —— 重量级锁，粒度到标签类型（`relation`、`extend` …）；
- `BufferPin` —— 等某个缓冲页被 pin 住。

**PG 10** 把这套体系重做了一遍，跨了三个提交：

| 提交 | 日期 | 改了什么 |
| --- | --- | --- |
| `6f3bd98ebfc` | 2016-10-04 | 新增 Activity / Client / Extension / IPC / Timeout 五个 classId |
| `3761fe3c20b` | 2016-12-16 | `LWLockNamed` 与 `LWLockTranche` 合并成一个 `LWLock` |
| `249cf070e36` | 2017-03-18 | 新增 IO 这一类 |

PG 10 最终的类型集合是九个：

```
LWLock / Lock / BufferPin / Activity / Client / Extension / IPC / Timeout / IO
```

变化的实质有两处：

1. **锁粒度信息从类型列挪到了事件列** —— 以前要靠类型名区分
   「具名」和「tranche」，现在类型一律是 `LWLock`，
   具体锁名由 `wait_event` 给出；
2. **IO 独立成类** —— 之前「等磁盘」散落在 `IPC` 和 `Client` 里，
   PG 10 起有了独立的 `IO` 类型。

`Lock` 类的名字从第一天起就是小写（`relation`、`extend`），
因为它直接来自 `LockTagTypeNames[]`；其余类的事件名是驼峰
（`ClientRead`、`AutoVacuumMain`），PG 10 时这些字符串硬编码在
`src/backend/postmaster/pgstat.c` 的一长串 `switch` 里。

**PG 13 与 PG 17** 各有过一次调整，动的都是 LWLock 的事件名：

- `14a910109126`（2020-05-15，首见于 REL_13_0）去掉 LWLock 事件名
  末尾多余的 `Lock` 后缀：`ShmemIndexLock` → `ShmemIndex`；
- PG 17 分支上有人把这一步误回退，`5ffbbcfa160`（2024-12-03）又改回来，
  今天的 REL_18_7 里 LWLock 事件名不带 `Lock` 后缀。

**PG 17** 还换了事件名的来源：不再硬编码 `switch`，改成数据文件
`src/backend/utils/activity/wait_event_names.txt`，由
`generate-wait_event_types.pl` 生成 `wait_event_types.h`、
`pgstat_wait_event.c`、`wait_event_funcs_data.c`。
生成器顺手把事件名统一成「按下划线拆词、每段首字母大写」的形式，
于是几个老名字变了：

| PG 16 及更早 | PG 17 起 |
| --- | --- |
| `AutoVacuumMain` | `AutovacuumMain` |
| `BaseBackupRead` | `BasebackupRead` |
| `BufFileRead` | `BuffileRead` |
| `SLRURead` | `SlruRead` |
| `WALWrite` | `WalWrite` |

规则写在 `src/backend/utils/activity/generate-wait_event_types.pl:if`：

```perl
# src/backend/utils/activity/generate-wait_event_types.pl:110-126
	# Build the descriptions.  These are in camel-case.
	# LWLock and Lock classes do not need any modifications.
	my $waiteventdescription = '';
	if (   $waitclassname eq 'WaitEventLWLock'
		|| $waitclassname eq 'WaitEventLock')
	{
		$waiteventdescription = $waiteventname;
	}
	else
	{
		my @waiteventparts = split("_", $waiteventname);
		foreach my $waiteventpart (@waiteventparts)
		{
			$waiteventdescription .= substr($waiteventpart, 0, 1)
			  . lc(substr($waiteventpart, 1, length($waiteventpart)));
		}
	}
```

这也解释了 `Lock` 类事件名为什么保持小写 —— `WaitEventLock`
走的正是「不做修改」那条分支。

对监控脚本的含义：**跨版本读 `pg_stat_activity` 时，
先确认 `wait_event_type` 的取值集合，再确认 `wait_event` 的拼写**。
PG 16 的 `AutoVacuumMain` 在 PG 17+ 叫 `AutovacuumMain`，
一条按老拼写写的聚合会静悄悄地少掉一批行。

### 14 完整的等待事件类型表

下表是 REL_18_7 的 `src/backend/utils/activity/wait_event_names.txt`
里的全部分类，以及每一类的「典型场景」。事件名一列用的是
**`wait_event` 列里真正出现的字符串**：

| wait_event_type | classId | 典型事件 | 典型场景 | 该看什么 |
| --- | --- | --- | --- | --- |
| `LWLock` | 0x01 | `BufferContent`、`BufferMapping`、`WalWrite`、`XactBuffer` | 进程内轻量级锁争用 | 缓冲池热点、并行查询 |
| `Lock` | 0x03 | `relation`、`extend`、`frozenid`、`page`、`tuple`、`transactionid`、`virtualxid`、`spectoken`、`object`、`userlock`、`advisory`、`applytransaction` | 重量级锁等待 | `pg_locks` + `pg_blocking_pids` |
| `BufferPin` | 0x04 | `BufferPin` | 等待 pin 住一个缓冲页 | 大对象读、vacuum 冲突 |
| `Activity` | 0x05 | `CheckpointerMain`、`AutovacuumMain`、`WalWriterMain` | 后台进程没活干 | 不是瓶颈，是正常空闲 |
| `Client` | 0x06 | `ClientRead`、`ClientWrite` | 等客户端发数据 / 收数据 | **服务器不慢，是客户端慢** |
| `Extension` | 0x07 | 自定义 | 扩展自己上报的等待 | 看扩展文档 |
| `IPC` | 0x08 | `ParallelHashJoin`、`ParallelBitmapScan`、`SyncRep`、`CheckpointDone` | 进程间同步 | 并行查询协调 |
| `Timeout` | 0x09 | `PgSleep`、`CheckpointWriteDelay`、`VacuumDelay`、`SpinDelay` | 有意等待 | 通常不是瓶颈 |
| `IO` | 0x0A | `DataFileRead`、`DataFileWrite`、`DataFileSync`、`BuffileRead`、`ControlFileRead` | 真在等 IO | `pg_stat_io`、磁盘 |
| `InjectionPoint` | 0x0B | 自定义 | 注入点被触发 | 调试用 |

**Lock 那一行的 12 个事件**对应重量级锁的标签类型，定义在
`src/include/storage/lock.h:LOCKTAG_RELATION`：

```c
// src/include/storage/lock.h:138-150
	LOCKTAG_RELATION,			/* whole relation */
	LOCKTAG_RELATION_EXTEND,	/* the right to extend a relation */
	LOCKTAG_DATABASE_FROZEN_IDS,	/* pg_database.datfrozenxid */
	LOCKTAG_PAGE,				/* one page of a relation */
	LOCKTAG_TUPLE,				/* one physical tuple */
	LOCKTAG_TRANSACTION,		/* transaction (for waiting for xact done) */
	LOCKTAG_VIRTUALTRANSACTION, /* virtual transaction (ditto) */
	LOCKTAG_SPECULATIVE_TOKEN,	/* speculative insertion Xid and token */
	LOCKTAG_OBJECT,				/* non-relation database object */
	LOCKTAG_USERLOCK,			/* reserved for old contrib/userlock code */
	LOCKTAG_ADVISORY,			/* advisory user locks */
	LOCKTAG_APPLY_TRANSACTION,	/* transaction being applied on a logical
								 * replication subscriber */
```

`wait_event` 列返回的名字就是这些标签类型的小写形式，
由 `GetLockNameFromTagType`（`src/backend/storage/lmgr/lmgr.c:GetLockNameFromTagType`）
从 `LockTagTypeNames` 数组里查：

```c
// src/backend/utils/adt/lockfuncs.c:28-41
const char *const LockTagTypeNames[] = {
	"relation",
	"extend",
	"frozenid",
	"page",
	"tuple",
	"transactionid",
	"virtualxid",
	"spectoken",
	"object",
	"userlock",
	"advisory",
	"applytransaction"
};
```

**每一类有多少事件**同样值得记一下，因为它决定了你能把「等 IO」
问得多细：

| 分类 | REL_16_0 | REL_17_0 | REL_18_7 |
| --- | --- | --- | --- |
| `Activity` | 13 | 16 | 18 |
| `Client` | 8 | 9 | 9 |
| `IPC` | 53 | 57 | 58 |
| `IO` | 74 | 77 | 81 |
| `Timeout` | 9 | 10 | 10 |

`IO` 这一类从 PG 16 的 74 个长到 REL_18_7 的 81 个，
细分到 `DataFileRead` / `DataFileSync` 这一级，
意味着「等 IO」这个结论可以进一步问「等的是读还是 fsync」。
REL_18_7 新增的 7 个里，
`AioIoCompletion` / `AioIoUringExecution` / `AioIoUringSubmit`
对应新的异步 IO 路径，
`CheckpointerShutdown` / `IoWorkerMain` / `WalReceiverUpstreamCatchup`
则是新进程角色带来的空闲事件。

### 15 等待事件的采集路径

```mermaid
flowchart LR
    A["代码里要等<br/>LWLockAcquire / LockAcquire / 文件读"] --> B["pgstat_report_wait_start<br/>wait_event.h:68"]
    B --> C["写 my_wait_event_info<br/>PGPROC.wait_event_info<br/>proc.h:294"]
    C --> D["另一个会话查<br/>pg_stat_activity"]
    D --> E["pg_stat_get_activity<br/>pgstatfuncs.c:331"]
    E --> F["pgstat_get_wait_event_type<br/>wait_event.c:373<br/>取高字节"]
    E --> G["pgstat_get_wait_event<br/>wait_event.c:431<br/>取低字节"]
    F --> H["wait_event_type 列<br/>'Lock' / 'IO' / ..."]
    G --> I["wait_event 列<br/>'relation' / 'DataFileRead' / ..."]
    C -->|"等待结束"| J["pgstat_report_wait_end<br/>置 0"]

    style A fill:#f3f4f6,stroke:#6b7280,color:#000
    style C fill:#fef9c3,stroke:#a16207,color:#000
    style H fill:#dcfce7,stroke:#16a34a,color:#000
    style I fill:#dcfce7,stroke:#16a34a,color:#000
```

这条路径有一个关键性质：**它是「当前状态」，不是历史**。
`pg_stat_activity` 读的是 `PGPROC.wait_event_info` 的此刻值。
进程没在等的时候这个值是 0，函数返回 NULL。

**推论**：一条只在 1% 时间里等待的查询，你在 `pg_stat_activity` 里
反复轮询也大概率看不到它。要抓偶发的等待，需要采样足够密，
或者用 `log_lock_waits` / `deadlock_timeout` 这类主动记录机制。

## 5 锁的观测：两套坐标系

### 16 pg_locks：重量级锁的粒度

`pg_locks` 是一个视图，定义在
`src/backend/catalog/system_views.sql`：

```sql
-- src/backend/catalog/system_views.sql:397-398
CREATE VIEW pg_locks AS
    SELECT * FROM pg_lock_status() AS L;
```

底层的 `pg_lock_status` 在
`src/backend/utils/adt/lockfuncs.c:pg_lock_status`。它遍历共享内存里的
`LockData` 数组（`GetLockStatusData`，
`src/backend/storage/lmgr/lock.c:GetLockStatusData`），**每个锁模式一行**。

所以 `pg_locks` 的行粒度是「**一个进程持有或等待的一个锁模式**」。
它的列拆解成「锁在哪」：`locktype`（relation / page / tuple /
transactionid / ...）、`database`、`relation`、`page`、`tuple`、
`transactionid`、`classid`、`objid`、`objsubid`。
最后一组是「谁在等」：`pid`、`mode`、`granted`、`fastpath`、`waitstart`。

**同一把关系锁会被拆成多行**：一把 relation 锁同时有
`RowExclusiveLock` 和 `ShareUpdateExclusiveLock` 两种模式，就是两行。
`granted = false` 的行是**正在等待**的。

查「谁挡着我」，用 `pg_blocking_pids`
（`src/backend/utils/adt/lockfuncs.c:pg_blocking_pids`）。

### 17 LWLock：pg_locks 看不见的那一半

LWLock 是**进程内的轻量级锁**，它不进入 `LockData`，所以
**`pg_locks` 里永远看不到 LWLock**。

LWLock 的粒度是 **tranche（批次）**。PG 内置的 tranche 名字表在
`src/backend/storage/lmgr/lwlock.c:BuiltinTrancheNames` 的 `BuiltinTrancheNames[]`，
由 `src/include/storage/lwlocklist.h` 与一串 `LWTRANCHE_*` 枚举生成。
几个常见档位：

| tranche | 保护什么 | 争用时的表现 |
| --- | --- | --- |
| `BufferContent` | 缓冲页内容 | 两个进程要改同一页 |
| `BufferMapping` | 缓冲池的 hash 表 | 缓冲池太小、扫描太广 |
| `WALWrite` | WAL 写缓冲 | WAL 刷盘慢 |
| `XactBuffer` | 事务状态数组 | 事务 ID 分配热点 |
| `LockManager` | 重量级锁管理器自身 | 大量小锁操作 |
| `PredicateLockManager` | 可串行化谓词锁 | SSI 冲突多 |
| `WALSummarizer` / `ReplicationSlotIO` / `DSMRegistryDSA` | 后台与复制相关 | 复制槽或 DSM 压力大 |

上报等待事件的地方是 `LWLockReportWaitStart`
（`src/backend/storage/lmgr/lwlock.c:LWLockReportWaitStart`）：

```c
// src/backend/storage/lmgr/lwlock.c:736-740
static inline void
LWLockReportWaitStart(LWLock *lock)
{
	pgstat_report_wait_start(PG_WAIT_LWLOCK | lock->tranche);
}
```

**一行代码解释了 LWLock 等待事件的名字从哪来**：
`PG_WAIT_LWLOCK | lock->tranche` —— 高字节是 LWLock 类，
低字节是 **tranche 编号**。事件名由 `GetLWLockIdentifier`
（`lwlock.c:GetLWLockIdentifier`）反查 tranche 名字表得到。

```c
// src/backend/storage/lmgr/lwlock.c:778-784
const char *
GetLWLockIdentifier(uint32 classId, uint16 eventId)
{
	Assert(classId == PG_WAIT_LWLOCK);
	/* The event IDs are just tranche numbers. */
	return GetLWTrancheName(eventId);
}
```

### 18 LWLock 的统计：编译期开关

REL_18_7 里 LWLock **没有** `pg_stat_lwlock` 视图，也没有
`lwlock_stats` 系统视图。LWLock 的计数统计是**编译期开关**的
调试设施：`#ifdef LWLOCK_STATS` 里的 `lwlock_stats` 结构
（`src/backend/storage/lmgr/lwlock.c:lwlock_stats`）：

```c
// src/backend/storage/lmgr/lwlock.c:249-264
#ifdef LWLOCK_STATS
typedef struct lwlock_stats_key
{
	int			tranche;
	void	   *instance;
}			lwlock_stats_key;

typedef struct lwlock_stats
{
	lwlock_stats_key key;
	int			sh_acquire_count;
	int			ex_acquire_count;
	int			block_count;
	int			dequeue_self_count;
	int			spin_delay_count;
}			lwlock_stats;
```

五个计数器分别记：共享获取次数、排他获取次数、**阻塞次数**、
被同进程其它线程唤醒的次数、自旋延迟次数。

这个统计是**本地进程内**的哈希表（`init_lwlock_stats`，
`lwlock.c:init_lwlock_stats`），进程退出时由 `print_lwlock_stats`
（`lwlock.c:print_lwlock_stats`）打印到 stderr：

```c
// src/backend/storage/lmgr/lwlock.c:355-377
static void
print_lwlock_stats(int code, Datum arg)
{
	HASH_SEQ_STATUS scan;
	lwlock_stats *lwstats;

	hash_seq_init(&scan, lwlock_stats_htab);

	/* Grab an LWLock to keep different backends from mixing reports */
	LWLockAcquire(&MainLWLockArray[0].lock, LW_EXCLUSIVE);

	while ((lwstats = (lwlock_stats *) hash_seq_search(&scan)) != NULL)
	{
		fprintf(stderr,
				"PID %d lwlock %s %p: shacq %u exacq %u blk %u spindelay %u dequeue self %u\n",
				MyProcPid, GetLWTrancheName(lwstats->key.tranche),
				lwstats->key.instance, lwstats->sh_acquire_count,
				lwstats->ex_acquire_count, lwstats->block_count,
				lwstats->spin_delay_count, lwstats->dequeue_self_count);
	}

	LWLockRelease(&MainLWLockArray[0].lock);
}
```

**用法**：用 `-DLWLOCK_STATS` 重新编译（这是一个**独立**的编译宏，
`--enable-cassert` 并不会带上它），跑一遍负载，
看 stderr 里哪个 tranche 的 `blk`（阻塞次数）最高。
这是定位缓冲池争用的最直接手段。

### 19 两套坐标系的对照

| 维度 | 重量级锁（pg_locks） | LWLock |
| --- | --- | --- |
| 范围 | 跨进程 | 进程内 |
| 粒度 | relation / page / tuple / transactionid | tranche（批次） |
| 可观测入口 | `pg_locks` 视图，运行时可查 | `wait_event_type='LWLock'` 可见名字；计数需编译期开关 |
| 典型阻塞 | 写冲突、DDL 排队 | 缓冲页争用、WAL 写缓冲 |
| 谁在等 | `pg_blocking_pids` 精确到 PID | 只能到 tranche |

## 6 系统层：perf、strace、/proc

这一层的工具都在 PG 之外，但**观测的落点仍在 PG 的代码里**——
你得知道哪个 PG 函数对应哪个热点。

### 20 perf 与火焰图

基本流程：

```bash
# 找到目标 backend 的 PID
psql -c "SELECT pg_backend_pid()"

# 采样 30 秒，带调用栈
perf record -F 99 -g -p <PID> -- sleep 30

# 交互式查看
perf report

# 生成火焰图（需要 FlameGraph 工具集的 stackcollapse + flamegraph.pl）
perf script | stackcollapse-perf.pl | flamegraph.pl > pg.svg
```

`-g` 是关键：没有它，perf 只记录指令地址，火焰图会是一堆没有上下文的
方块。有了 `-g`（call graph），才有调用链。

**读火焰图的两个要点**（L19 阶段的
[火焰图怎么看](../flame-graph-analysis/index.md) 讲得更细，这里只强调
与源码对接的部分）：

1. **横轴是占比，不是时间轴**。一个宽方块表示「采样落在这里的比例高」；
2. **找到宽方块，往下追它的调用者**。PG 侧的入口通常是
   `ExecProcNode` / `ExecProcNodeReal` / `ExecutorRun`（`execMain.c:ExecutorRun`）
   / `ExecScanFetch`（`src/include/executor/execScan.h:ExecScanFetch`）——
   从这些入口往下追两三层，就是真正的瓶颈函数。

**PG 特有的坑**：`perf` 默认按 CPU 时间采样。一个纯 IO 等待的查询
在火焰图上几乎看不见（它不在 CPU 上跑）。这种情况下要看的是
**等待事件**，不是火焰图。

### 21 strace

```bash
strace -f -p <PID> -e trace=read,write,pread64,pwrite64,fsync,fdatasync
```

`-f` 跟随子进程（并行查询的 worker），`-p` 附加到已有进程。

**PG 特有的判读点**：

- `read()` 返回的字节数是 `BLCKSZ`（默认 8192）的倍数 —— 这是
  缓冲池在读页；不是这个倍数的是别的东西（比如读 WAL、读文件头）；
- `pread64` 带 offset 的读是关系文件访问；
- `fsync` / `fdatasync` 频繁出现 = 检查点或 WAL 刷盘压力；
- `openat` 出现大量 relation 文件 = 缓冲池命中率低。

**代价**：`strace` 每次系统调用都要 ptrace 一次，慢的时候能让进程
慢一个数量级。**只在小窗口内用**，别挂在生产连接上。

### 22 /proc

| 文件 | 内容 | 用途 |
| --- | --- | --- |
| `/proc/<pid>/stack` | 内核态调用栈 | 进程卡在内核里（IO、页回收） |
| `/proc/<pid>/wchan` | 内核里等待的函数名 | 一行看清卡在哪 |
| `/proc/<pid>/status` | 状态、上下文切换次数 | 是否在大量 voluntary context switch |
| `/proc/<pid>/stat` | utime/stime | CPU 时间分布 |
| `/proc/<pid>/io` | 实际 IO 字节数 | 交叉验证 `pg_stat_io` |

`wchan` 是最省事的那个：

```bash
cat /proc/$(head -1 /var/lib/pgsql/data/postmaster.pid)/wchan
```

`/proc/<pid>/stack` 需要 root 且内核编译时打开了 `CONFIG_STACKTRACE`。
在容器里通常拿不到。

### 23 iostat 与 vmstat

这两个不在 PG 源码里，但和 PG 的账对得上：

- `iostat -x 1` 的 `%util` 与 `await` —— 对应 `pg_stat_io` 的
  `read_time` / `write_time`；
- `vmstat 1` 的 `bi` / `bo`（块读/写）、`wa`（IO wait 占比）——
  对应 `wait_event_type='IO'` 的等待时长；
- `vmstat` 的 `cs`（上下文切换）—— 高上下文切换 + 低 CPU = 锁争用
  或 LWLock 争用。

## 7 内核层：gdb、injection_point、debug_print_*

### 24 gdb 附加

定位到具体函数的最直接手段：

```bash
# 1. 找到 backend PID
psql -c "SELECT pg_backend_pid()"

# 2. 附加并拿栈（不会真的停住进程，gdb 打印完就 detach）
gdb -p <PID> -batch -ex "bt"

# 3. 拿更多局部变量
gdb -p <PID> -batch -ex "bt full" -ex "info locals"
```

**代价与风险**：

1. **附加即暂停**。在 `bt` 打印期间，那个 backend 完全不响应。
   如果它正持有重量级锁，其它会话会连锁阻塞。生产环境要格外小心。
2. **必须有 ptrace 权限**。容器里通常没有 `CAP_SYS_PTRACE`。
3. **打开的二进制要有符号**。用发行版包（`postgresql-16-debug` 之类）
   或者自己带 `-g` 编译。

**PG 特有的注意事项**：backend 是**多进程**架构，一个连接对应一个
进程。`pg_backend_pid()` 给的就是要附加的那个进程，不是 postmaster。
并行查询会 fork 出 worker，它们是**独立的进程**，各有各的 PID，
`pg_stat_activity` 里能通过 `leader_pid` 认出来。

### 25 injection_point：PG 17+ 的主动停下机制

这是 PG 17 引入的机制（`src/backend/utils/misc/injection_point.c`，
PG 17 之前这个文件不存在）。它的用途是：**在源码的指定位置，
按条件主动停住、报错或等待**。

头文件 `src/include/utils/injection_point.h:INJECTION_POINT_LOAD`：

```c
// src/include/utils/injection_point.h:14-27
/*
 * Injection points require --enable-injection-points.
 */
#ifdef USE_INJECTION_POINTS
#define INJECTION_POINT_LOAD(name) InjectionPointLoad(name)
#define INJECTION_POINT(name, arg) InjectionPointRun(name, arg)
#define INJECTION_POINT_CACHED(name, arg) InjectionPointCached(name, arg)
#define IS_INJECTION_POINT_ATTACHED(name) IsInjectionPointAttached(name)
#else
#define INJECTION_POINT_LOAD(name) ((void) name)
#define INJECTION_POINT(name, arg) ((void) name)
#define INJECTION_POINT_CACHED(name, arg) ((void) name)
#define IS_INJECTION_POINT_ATTACHED(name) (false)
#endif
```

**关键事实（这一条必须说准）**：开关是 **`USE_INJECTION_POINTS`**，
由编译选项 `--enable-injection-points` 定义
（配置模板里的 `#undef USE_INJECTION_POINTS` 在
`src/include/pg_config.h.in`）——**不是 `USE_ASSERT_CHECKING`**。
两者是独立的编译宏，虽然你在 `--enable-cassert` 的构建里也会得到
`USE_ASSERT_CHECKING`，但真正让注入点生效的是前者。
实现文件本身也用同一个宏兜底
（`src/backend/utils/misc/injection_point.c`）。

未编译时，宏展开成空语句，**源码里不需要任何 `#ifdef` 保护**。
这是这个设计的好处：上游源码可以无条件地埋注入点，发行版构建自动
把它们抹掉。

实现侧，`InjectionPointRun`
（`src/backend/utils/misc/injection_point.c:InjectionPointRun`）：

```c
// src/backend/utils/misc/injection_point.c:544-556
void
InjectionPointRun(const char *name, void *arg)
{
#ifdef USE_INJECTION_POINTS
	InjectionPointCacheEntry *cache_entry;

	cache_entry = InjectionPointCacheRefresh(name);
	if (cache_entry)
		cache_entry->callback(name, cache_entry->private_data, arg);
#else
	elog(ERROR, "Injection points are not supported by this build");
#endif
}
```

三个要点：

1. **callback 是从共享内存里查出来的**，名字、库名、函数名由
   `InjectionPointAttach`（`injection_point.c:InjectionPointAttach`）写入；
2. **callback 通过 `dlsym` 从指定的 .so 里加载**——这就是为什么
   「注入点 + 一个测试模块」能触发任意行为；
3. `InjectionPointCached`（`injection_point.c:InjectionPointCached`）是已经缓存好的版本，
   用于**不能分配内存的路径**（比如临界区里）。
   `INJECTION_POINT_LOAD`（`injection_point.c:InjectionPointLoad`）是提前把点加载进缓存。

配套的测试模块在 `src/test/modules/injection_points/`，
它提供 `injection_points_attach()`（`injection_points.c:injection_points_attach`）、
`injection_points_load()`（`injection_points.c:injection_points_load`）等 SQL 函数。
attach 时可以指定动作：`error` / `notice` / `wait`。

**与性能剖析的关系**：注入点让你能**在精确的源码位置制造一个可观测的
停顿**。比如在某个 `LWLockAcquire` 之前插一个注入点，让它等 10 秒，
然后用 `gdb` 附加去看它到底卡在哪一步。这比「碰运气等一个真实慢查询」
要可控得多。

L16 阶段有专文讲这套机制：
[注入点](../../L16-utils/postgresql-injection-points/index.md)。

### 26 debug_print_* 系列 GUC

PG 有三个把内部数据结构打印到日志的 GUC，定义在
`src/backend/utils/misc/guc_tables.c:ConfigureNamesBool` 附近：

| GUC | 打印什么 | 使用点 |
| --- | --- | --- |
| `debug_print_parse` | 语法分析后的解析树 | `src/backend/tcop/postgres.c:pg_rewrite_query` |
| `debug_print_rewritten` | 重写后的解析树 | `postgres.c:pg_rewrite_query` |
| `debug_print_plan` | 优化器产出的计划树 | `postgres.c:pg_plan_query` |

三个都是 `PGC_USERSET`，可以会话级打开：

```sql
SET debug_print_plan = on;
```

也可用命令行 `-d` 开关批量打开，映射在
`set_debug_options`（`src/backend/tcop/postgres.c:set_debug_options`）：

```c
// src/backend/tcop/postgres.c:3704-3711
	if (debug_flag >= 2)
		SetConfigOption("log_statement", "all", context, source);
	if (debug_flag >= 3)
		SetConfigOption("debug_print_parse", "true", context, source);
	if (debug_flag >= 4)
		SetConfigOption("debug_print_plan", "true", context, source);
	if (debug_flag >= 5)
		SetConfigOption("debug_print_rewritten", "true", context, source);
```

`-d 4` 就能打开计划打印。

**注意**：`debug_print_parsed`、`debug_print_snapshot`、`debug_print_utility`、
`debug_print_xlog` 这几个名字在 REL_18_7 里**不存在**——那是
openGauss 的 GUC 命名习惯，不是上游 PG 的。上游只有上面三个
（外加 `debug_pretty_print` 控制缩进）。

**还有一个更精准的开关**：`backtrace_functions`
（`src/backend/utils/misc/guc_tables.c:ConfigureNamesString`）。它让你指定一个函数名
模式，**只在这些函数里报错时才打印 C 栈**：

```sql
SET backtrace_functions = 'ExecutorRun';
```

这解决了「gdb 附加会暂停进程」的痛点——你不用附加，只需要在
出错时自动拿到栈。实现见 `set_backtrace`
（`src/backend/utils/error/elog.c:set_backtrace`）。

## 8 观测手段选型流程

把四层手段排成一个可执行的决策流程：

```mermaid
flowchart TD
    Start["有一条慢查询"] --> Q1{"EXPLAIN ANALYZE<br/>能重现吗？"}
    Q1 -->|"不能"| Fix["先解决重现问题<br/>数据量、并发、参数"]
    Q1 -->|"能"| Q2{"哪个节点慢？"}
    Q2 -->|"读块数高"| B1{"shared hit<br/>还是 read？"}
    Q2 -->|"Rows Removed 大"| B2["查过滤条件与索引"]
    Q2 -->|"时间在节点自己身上"| Q3{"wait_event_type？"}
    B1 -->|"read 高"| IO["查 pg_stat_io + iostat"]
    B1 -->|"hit 高但仍慢"| CPU["进系统层"]
    B2 --> Fix2["改索引或改查询"]
    Q3 -->|"Lock"| L1["pg_locks<br/>+ pg_blocking_pids"]
    Q3 -->|"LWLock"| L2["看 tranche 名<br/>BufferContent? 调 shared_buffers"]
    Q3 -->|"IO"| IO
    Q3 -->|"Client"| C1["服务器不慢<br/>查客户端"]
    Q3 -->|"Timeout / Activity"| C2["不是瓶颈"]
    L1 --> Fix3["处理阻塞源"]

    style Start fill:#f3f4f6,stroke:#6b7280,color:#000
    style Q1 fill:#fef9c3,stroke:#a16207,color:#000
    style Q3 fill:#fef9c3,stroke:#a16207,color:#000
    style CPU fill:#dbeafe,stroke:#1d4ed8,color:#000
```

**这张图的前三个分叉各对应一个不同的结论**：
读块数高先分「缓存没命中」还是「命中了仍慢」；
`Rows Removed` 大说明问题在过滤而不是执行；
时间花在自己身上才轮到看 `wait_event_type`。

再往上就是系统层与内核层，这一层的手段开始**改变被观测对象**：

```mermaid
flowchart TD
    P["前两层没结论"] --> CPU["perf record -g<br/>采样 30 秒"]
    CPU --> F["perf report<br/>定位到函数"]
    F --> G{"还需要现场栈？"}
    G -->|"要"| GDB["gdb -p PID -batch -ex bt<br/>注意会暂停"]
    G -->|"要可复现"| INJ["injection_point<br/>需要专门编译"]
    G -->|"要出错时的栈"| BT["SET backtrace_functions"]
    IO["磁盘是瓶颈？"] -->|"是"| IO2["IO 优化"]
    IO -->|"否"| CPU

    style CPU fill:#dbeafe,stroke:#1d4ed8,color:#000
    style GDB fill:#fee2e2,stroke:#dc2626,color:#000
    style INJ fill:#fee2e2,stroke:#dc2626,color:#000
```

**第二张图里有两个「红色」节点**——`gdb` 与 `injection_point`。
它们都**会改变被观测对象的行为**（前者暂停进程，后者改变执行路径），
所以放在最后，只在其它手段都失效时才用。

## 9 观测的代价与边界

观测不是免费的。这张表是每种手段的账：

| 手段 | 代价 | 副作用 | 适用场景 |
| --- | --- | --- | --- |
| `EXPLAIN ANALYZE` | 跑完整查询 | **真的执行**，写操作会生效 | 复现问题、对比估算与实际 |
| `EXPLAIN ANALYZE` + TIMING | 每行元组两次读时钟 | 慢查询的耗时会被放大几个百分点 | 需要逐节点耗时 |
| `BUFFERS` | 每个节点进出各存一次快照 | 额外内存拷贝 | 判断是否 IO 瓶颈 |
| `track_io_timing = on` | 每次 IO 两次读时钟 | 生产负载上可到几个百分点 | 诊断期开，生产关 |
| `EXPLAIN`（不带 ANALYZE） | 只规划不执行 | 无 | 看计划形状、对比估算 |
| `pg_stat_activity` 轮询 | 每次查询要扫共享内存 | 采样会漏掉瞬时等待 | 「此刻」在等什么 |
| `perf record` | 采样开销，通常 < 5% | 需要 `perf_event_paranoid` 放开 | CPU 热点 |
| `strace` | 每次系统调用一次 ptrace | **可能慢一个数量级** | 短窗口内看系统调用 |
| `gdb -p` | 附加期间进程**完全暂停** | 持有的锁不释放，连锁阻塞 | 极短窗口 |
| `injection_point` | 需要专门编译 | 改变执行路径 | 需要可复现的特定位置 |

### 27 采样 vs 精确

三条界线：

1. **EXPLAIN ANALYZE 是精确的**（计数器是精确的，只是计时有开销）；
2. **等待事件是快照**（可能漏掉瞬时等待）；
3. **perf 是采样**（默认 99 Hz 的话，30 秒约 3000 个样本——
   一个只占 0.1% 的热点可能被采到 3 次，也可能一次都采不到）。

**精确的代价是开销，开销换来的信息可能失真**——这就是
`EXPLAIN ANALYZE` 测出的时间比你实际感受到的慢的原因。

### 28 per-session 的慢查询记录

`log_min_duration_statement`（`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`）
是**全局**参数，`PGC_SUSET`。判读逻辑在
`src/backend/tcop/postgres.c:check_log_duration` 的 `check_log_duration`：

```c
// src/backend/tcop/postgres.c:2450-2453
		exceeded_duration = (log_min_duration_statement == 0 ||
							 (log_min_duration_statement > 0 &&
							  (secs > log_min_duration_statement / 1000 ||
							   secs * 1000 + msecs >= log_min_duration_statement)));
```

PG 14 起还有一个采样版本 `log_min_duration_sample` +
`log_statement_sample_rate`（提交 `6e3e6cc0e884`，2019-11），
用来在大量短查询里按比例采样记录
（判读在 `src/backend/tcop/postgres.c:check_log_duration` 附近的
`exceeded_sample_duration`）。

**per-session 的做法**是 `auto_explain` 扩展
（`contrib/auto_explain/auto_explain.c`），它有两个关键参数：
`auto_explain.log_min_duration`（`auto_explain.c:_PG_init`）与
`auto_explain.sample_rate`。

```sql
LOAD 'auto_explain';
SET auto_explain.log_min_duration = '500ms';
SET auto_explain.sample_rate = 0.1;
```

采样率很重要：全量记录每条超过阈值的查询，会在日志里产生大量 I/O，
**观测手段本身成了负载源**。

## 10 坑点速查表

| 现象 | 根因 | 定位点 | 处理方向 |
| --- | --- | --- | --- |
| `Rows Removed by Filter` 比返回行数大几十倍 | `nfiltered1` 是**每轮平均**，嵌套循环里被乘了循环次数 | `explain.c:show_instrumentation_count` 的 `nfiltered / nloops` | 看 `loops` 值，判断是「过滤多」还是「循环多」 |
| `actual rows` 比 `rows`（估算）大一个数量级 | 优化器统计信息失真 | `explain.c:ExplainNode` 与估算行的对比 | `ANALYZE`；`CREATE STATISTICS` |
| `EXPLAIN ANALYZE` 显示 `loops=1` 但明明该循环 | 节点没被重跑 | 同上 的 `nloops` | 检查计划形状 |
| `I/O Timings` 全是 0 | `track_io_timing` 没开 | `guc_tables.c:ConfigureNamesBool` | `SET track_io_timing = on`（诊断后关掉） |
| `BUFFERS` 里 `shared hit` 极高但查询仍慢 | 缓存命中但 CPU 侧慢 | `bufmgr.c:AsyncReadBuffers` | 用 perf 看 CPU 热点 |
| `temp read` 很大 | 排序/哈希溢出到磁盘 | `explain.c:show_buffer_usage` 的 temp 分支 | 调 `work_mem`；改查询减少排序 |
| 查不到 `pg_stat_wait_events` 视图 | PG 18 里视图叫 `pg_wait_events` | `system_views.sql` | 用 `pg_wait_events`；或看 `pg_stat_get_backend_wait_event()`（`pgstatfuncs.c:pg_stat_get_backend_wait_event`） |
| `pg_locks` 里看不到缓冲池争用 | LWLock 不进 `LockData` | `lwlock.c:LWLockReportWaitStart` | 看 `wait_event_type='LWLock'` 的 `wait_event` |
| `wait_event_type` 老文章里的值全对不上 | PG 10 改了分类体系 | `wait_event.c:pgstat_get_wait_event_type` | 对照本章 4.4 的表 |
| `wait_event` 是 NULL | 进程没在等 | `wait_event.h:pgstat_report_wait_end`（等待结束置 0） | 采样要够密 |
| `wait_event_type='Client'` | 在等客户端读数据 | `wait_event.h:pgstat_report_wait_start` | 服务器不慢，查客户端 |
| 采样脚本全匹配不上 | `wait_event_type` 值变了 | `pgstat_get_wait_event_type` | 按版本写映射表 |
| `gdb` 附加后整库卡住 | 被附加的 backend 持有重量级锁 | `execMain.c:ExecutorRun` 执行中 | 只在极短窗口附加 |
| `perf` 报权限错误 | `perf_event_paranoid` 或缺 `CAP_PERFMON` | 内核参数 | 放开权限或用 `sysctl` 降级 |
| 容器里 `perf` 什么都没有 | seccomp 屏蔽了 `perf_event_open` | 容器 runtime 配置 | 换宿主机 profiling |
| 注入点没生效 | 编译时没开 `--enable-injection-points` | `src/include/pg_config.h.in` 的 `USE_INJECTION_POINTS` | 重新编译 |
| `INJECTION_POINT` 宏编译后消失 | 未开宏时展开为空语句 | `injection_point.h:INJECTION_POINT_LOAD` | 这是设计如此，不是 bug |
| 找不到 `debug_print_parsed` | 那是 openGauss 的名字 | 上游只有 `debug_print_parse` | 用 `debug_print_parse` |
| 火焰图上什么都看不到 | 查询在等 IO，不在 CPU 上 | perf 只采 CPU 时间 | 改看等待事件 |
| EXPLAIN 结果比生产慢很多 | instrument + timing 的开销 | `execProcnode.c:ExecProcNodeInstr` | 用 `TIMING off` 对比 |

## 11 常见误区

**误区一：「`EXPLAIN ANALYZE` 就是慢查询本身」。**
它多了一层 instrument 开销。逐节点计时意味着每行元组两次读时钟
（`ExecProcNodeInstr()` 与 `execProcnode.c:ExecProcNodeInstr`）。

**误区二：「`Rows Removed by Filter` 是整条查询过滤掉的行数」。**
它是**每轮平均值**（`explain.c:show_instrumentation_count` 除以 `nloops`）。
嵌套循环里内层节点跑 1000 轮，这个数字乘 1000 才是总数。

**误区三：「`shared hit` 高就说明没有 IO 问题」。**
`hit` 只说明**缓冲池**里有这一页。页被换出、checkpoint 写回、
WAL 刷盘都不体现在这个数字里。

**误区四：「`pg_locks` 能看到所有锁竞争」。**
它只看重量级锁。LWLock（缓冲页争用、WAL 写缓冲）完全不可见。

**误区五：「`wait_event_type` 的值是稳定的」。**
PG 9.6 只有四种类型，PG 10 扩到九种并把 IO 独立出来，
PG 17 换了事件名的生成方式（拼写也变了）。
跨版本的监控脚本要按版本维护映射。

**误区六：「`EXPLAIN` 和 `EXPLAIN ANALYZE` 只是差一个 `ANALYZE`」。**
差的是「计划是否被执行」以及「instrument 是否被建立」
（`explain.c:ExplainOnePlan` 的分支）。不带 ANALYZE 时，输出里的
`actual time=...` 全是 `0.00`，而且**不会**有任何 `actual rows`。

**误区七：「开着 `track_io_timing` 没什么代价」。**
每次 IO 两次读时钟。IO 密集的负载上，这个开销是可测量的。

**误区八：「`perf` 火焰图上宽的就是瓶颈」。**
宽只说明「采样落在这里多」。如果那个函数本身是在等 IO，
把它优化了也不会变快——**火焰图回答的是「CPU 花在哪」，
不是「时间花在哪」**。

**误区九：「`gdb` 附加是只读操作」。**
附加期间目标进程被暂停。如果它持有重量级锁，别人的查询会连锁阻塞。

**误区十：「注入点要开 `USE_ASSERT_CHECKING`」。**
开关是 `USE_INJECTION_POINTS`（`--enable-injection-points`），
与 assert 编译无关。

## 12 反模式

- **在生产连接上挂 `strace`**。ptrace 每次系统调用一次，慢的时候
  能让查询慢一个数量级。要用就短窗口，且要有心理准备：
  观测期间的耗时数据不可信。
- **无脑开 `track_io_timing = on` 当常态**。它是诊断开关，
  不是性能开关。
- **把 `EXPLAIN ANALYZE` 的耗时当生产耗时**。用 `TIMING off` 跑一次
  对比，差值就是 instrument 的开销量级。
- **用 `EXPLAIN ANALYZE` 跑写操作**。`UPDATE` / `DELETE` 会被真的执行。
  要在事务里跑并 `ROLLBACK`。
- **监控里写死 `wait_event_type` 的取值集合**。写版本分支，
  或者只依赖 `Lock` / `IO` / `Client` 这几个跨版本稳定的类型。
- **靠轮询 `pg_stat_activity` 抓偶发等待**。轮询间隔要小于等待时长，
  否则永远看不到。PG 14 起的 `log_min_duration_sample` +
  `log_statement_sample_rate` 是更合适的工具。
- **在容器里反复尝试 `perf` 然后放弃**。先确认 runtime 有没有
  放开 `perf_event_open` 与 ptrace 能力；不放开的容器里，
  这些手段从一开始就不成立。
- **给每个慢查询都手动 `gdb`**。应该先写一个能自动化的流程：
  `auto_explain` 记录计划 → `pg_stat_activity` 抓等待类型 →
  只有必要时才人工附加。

## 13 源码引用索引

| 主题 | 文件:行 | 说明 |
| --- | --- | --- |
| EXPLAIN 入口分派 | `src/backend/commands/explain.c:ExplainOneQuery` | `ExplainOneQuery()` |
| 规划阶段 | `src/backend/commands/explain.c:standard_ExplainOneQuery` | `standard_ExplainOneQuery()` |
| 规划缓冲快照 | 同上 | 规划前拍 `pgBufferUsage` |
| 缓冲差值 | 同上 | `BufferUsageAccumDiff()` |
| 执行阶段 | `src/backend/commands/explain.c:ExplainOnePlan` | `ExplainOnePlan()` |
| instrument 选项 | 同上 | TIMER / ROWS / BUFFERS / WAL |
| Planning Time | 同上 | 打印规划耗时 |
| Execution Time | 同上 | 打印执行耗时 |
| 计划树打印 | `src/backend/commands/explain.c:ExplainPrintPlan` | `ExplainPrintPlan()` |
| JIT 统计 | `src/backend/commands/explain.c:ExplainPrintJIT` | `ExplainPrintJIT()` |
| 节点打印 | `src/backend/commands/explain.c:ExplainNode` | `ExplainNode()` |
| actual time/rows | 同上 | 除以 `nloops` 的地方 |
| 过滤计数打印 | `src/backend/commands/explain.c:show_instrumentation_count` | `show_instrumentation_count()` |
| 缓冲用量打印 | `src/backend/commands/explain.c:show_buffer_usage` | `show_buffer_usage()` |
| EXPLAIN 选项解析 | `src/backend/commands/explain_state.c:ParseExplainOptionList` | `ParseExplainOptionList()` |
| ExplainState 结构 | `src/include/commands/explain_state.h:ExplainState` | 所有选项字段 |
| instrument 采集 | `src/backend/executor/instrument.c:InstrStartNode` | `InstrStartNode()` |
| 循环汇总 | `src/backend/executor/instrument.c:InstrEndLoop` | `InstrEndLoop()` |
| 全局缓冲计数 | `src/backend/executor/instrument.c:pgBufferUsage` | `pgBufferUsage` |
| BufferUsage 结构 | `src/include/executor/instrument.h:BufferUsage` | 十个计数 + 六个耗时 |
| instrument 选项位 | `src/include/executor/instrument.h:InstrumentOption` | `InstrumentOption` 枚举 |
| Instrumentation 结构 | `src/include/executor/instrument.h:Instrumentation` | 所有计数器字段 |
| 取元组包装器 | `src/backend/executor/execProcnode.c:ExecProcNodeInstr` | `ExecProcNodeInstr()` |
| 过滤计数宏 | `src/include/nodes/execnodes.h:InstrCountFiltered1` | `InstrCountFiltered1/2` |
| 索引回表过滤 | `src/backend/executor/nodeIndexscan.c:IndexNextWithReorder` | recheck 失败记 nfiltered2 |
| 等待类型映射 | `src/backend/utils/activity/wait_event.c:pgstat_get_wait_event_type` | `pgstat_get_wait_event_type()` |
| 等待事件名 | `src/backend/utils/activity/wait_event.c:pgstat_get_wait_event` | `pgstat_get_wait_event()` |
| 等待类掩码 | `src/backend/utils/activity/wait_event.c:WAIT_EVENT_CLASS_MASK` | `WAIT_EVENT_CLASS_MASK` / `WAIT_EVENT_ID_MASK` |
| 等待类定义 | `src/include/utils/wait_classes.h:PG_WAIT_LWLOCK` | 十个 `PG_WAIT_*` |
| 等待上报 | `src/include/utils/wait_event.h:pgstat_report_wait_start` | `pgstat_report_wait_start()` |
| 等待类清单源文件 | `src/backend/utils/activity/wait_event_names.txt` | Activity 类起点 |
| Timeout 段起点 | `src/backend/utils/activity/wait_event_names.txt` | `Section: ClassName - WaitEventTimeout` |
| IO 段起点 | `src/backend/utils/activity/wait_event_names.txt` | `Section: ClassName - WaitEventIO` |
| 事件名生成器 | `src/backend/utils/activity/generate-wait_event_types.pl` | 下划线拆词转驼峰 |
| 活动采样 | `src/backend/utils/adt/pgstatfuncs.c:pg_stat_get_activity` | `pg_stat_get_activity()` |
| 单进程等待事件 | `src/backend/utils/adt/pgstatfuncs.c:pg_stat_get_backend_wait_event` | `pg_stat_get_backend_wait_event()` |
| IO 统计 | `src/backend/utils/adt/pgstatfuncs.c:pg_stat_get_io` | `pg_stat_get_io()` |
| 锁视图 | `src/backend/catalog/system_views.sql` | `pg_locks` 定义 |
| 活动视图 | `src/backend/catalog/system_views.sql` | `pg_stat_activity` 定义 |
| IO 视图 | `src/backend/catalog/system_views.sql` | `pg_stat_io` 定义 |
| 检查点视图 | `src/backend/catalog/system_views.sql` | `pg_stat_checkpointer` 定义（PG 17 起从 `pg_stat_bgwriter` 拆出） |
| 等待事件视图 | `src/backend/catalog/system_views.sql` | `pg_wait_events` 定义 |
| 锁状态函数 | `src/backend/utils/adt/lockfuncs.c:pg_lock_status` | `pg_lock_status()` |
| 阻塞者查询 | `src/backend/utils/adt/lockfuncs.c:pg_blocking_pids` | `pg_blocking_pids()` |
| 锁标签类型 | `src/include/storage/lock.h:LOCKTAG_RELATION` | 十二种 `LOCKTAG_*` |
| 锁标签名数组 | `src/backend/utils/adt/lockfuncs.c:LockTagTypeNames` | `LockTagTypeNames[]` |
| 锁名反查 | `src/backend/storage/lmgr/lmgr.c:GetLockNameFromTagType` | `GetLockNameFromTagType()` |
| LWLock 等待上报 | `src/backend/storage/lmgr/lwlock.c:LWLockReportWaitStart` | `PG_WAIT_LWLOCK \| tranche` |
| LWLock 标识反查 | `src/backend/storage/lmgr/lwlock.c:GetLWLockIdentifier` | `GetLWLockIdentifier()` |
| LWLock 统计结构 | `src/backend/storage/lmgr/lwlock.c:lwlock_stats` | `#ifdef LWLOCK_STATS` |
| LWLock 统计打印 | `src/backend/storage/lmgr/lwlock.c:print_lwlock_stats` | 进程退出时输出 stderr |
| LWLock tranche 名 | `src/backend/storage/lmgr/lwlock.c:BuiltinTrancheNames` | `BuiltinTrancheNames[]` |
| 具名 LWLock 清单 | `src/include/storage/lwlocklist.h` | `PG_LWLOCK()` 宏清单 |
| 缓冲命中计数 | `src/backend/storage/buffer/bufmgr.c:AsyncReadBuffers` | `shared_blks_hit++` |
| 缓冲读取计数 | 同上 | `shared_blks_read +=` |
| IO 计时开关 | `src/backend/utils/misc/guc_tables.c:ConfigureNamesBool` | `track_io_timing` |
| IO 计时准备 | `src/backend/utils/activity/pgstat_io.c:pgstat_prepare_io_time` | `pgstat_prepare_io_time()` |
| 慢查询日志 | `src/backend/utils/misc/guc_tables.c:ConfigureNamesInt` | `log_min_duration_statement` |
| 时长判定 | `src/backend/tcop/postgres.c:check_log_duration` | `check_log_duration()` |
| 调试打印 GUC | `ConfigureNamesBool` | `debug_print_parse` 等 |
| 调试开关映射 | `src/backend/tcop/postgres.c:set_debug_options` | `set_debug_options()` |
| 错误时打栈 | `src/backend/utils/error/elog.c:set_backtrace` | `set_backtrace()` |
| backtrace GUC | `src/backend/utils/misc/guc_tables.c:ConfigureNamesString` | `backtrace_functions` |
| 注入点宏 | `src/include/utils/injection_point.h:INJECTION_POINT_LOAD` | `USE_INJECTION_POINTS` 分支 |
| 注入点运行 | `src/backend/utils/misc/injection_point.c:InjectionPointRun` | `InjectionPointRun()` |
| 注入点注册 | `src/backend/utils/misc/injection_point.c:InjectionPointAttach` | `InjectionPointAttach()` |
| 注入点编译开关 | `src/include/pg_config.h.in` | `--enable-injection-points` |
| 注入点测试模块 | `src/test/modules/injection_points/injection_points.c:injection_points_attach` | SQL 侧 attach |
| 异常栈 | `src/backend/utils/error/elog.c:PG_exception_stack` | `PG_exception_stack` |
| 后端主循环 | `src/backend/tcop/postgres.c:PostgresMain` | `PostgresMain()` |
| 错误恢复 | 同上 | `sigsetjmp` 外层兜底 |

## 14 核心机制总结

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| EXPLAIN 怎么跑起来 | `ExplainOneQuery` → `standard_ExplainOneQuery`（规划）→ `ExplainOnePlan`（执行） | `explain.c:ExplainOneQuery`、`explain.c:standard_ExplainOneQuery`、`explain.c:ExplainOnePlan` |
| 行数与耗时怎么采 | 每取一行元组打一对时钟，`InstrEndLoop` 按轮汇总 | `execProcnode.c:ExecProcNodeInstr`、`instrument.c:InstrEndLoop` |
| `loops` 为什么要乘 | 累计值是所有轮次之和，除以 `nloops` 才是单轮值 | `explain.c:ExplainNode` |
| 过滤掉的行记在哪 | `nfiltered1` 主条件、`nfiltered2` recheck | `execnodes.h:InstrCountFiltered1`、`nodeIndexscan.c:IndexNextWithReorder` |
| Planning vs Execution | 两个独立计时器，规划在 `pg_plan_query` 前后 | `standard_ExplainOneQuery`、`ExplainOnePlan` |
| BUFFERS 的数从哪来 | `pgBufferUsage` 的前后差值 | `standard_ExplainOneQuery` |
| I/O 耗时为什么可能是 0 | `track_io_timing` 默认关，关时不读时钟 | `guc_tables.c:ConfigureNamesBool`、`pgstat_io.c:pgstat_prepare_io_time` |
| 等待事件怎么编码 | 32 位整数：高字节 classId，低 16 位 eventId | `wait_event.c:WAIT_EVENT_CLASS_MASK`、`wait_classes.h:PG_WAIT_LWLOCK` |
| 两级分类怎么落地 | 类型查高字节，事件名查低字节 | `wait_event.c:pgstat_get_wait_event_type`、`wait_event.c:pgstat_get_wait_event` |
| PG 10 改了什么 | 类型从四种扩到九种，LWLockNamed/LWLockTranche 合并，IO 独立成类 | `pgstat_get_wait_event_type`、`PG_WAIT_LWLOCK` |
| 事件名清单在哪 | `wait_event_names.txt`，生成 `wait_event_types.h` | `wait_event_names.txt` |
| 为什么看不到 LWLock 争用 | LWLock 不进 `LockData`，`pg_locks` 查不到 | `lwlock.c:LWLockReportWaitStart` |
| LWLock 事件名叫什么 | tranche 名，如 `BufferContent` | `lwlock.c:GetLWLockIdentifier`、`lwlock.c:BuiltinTrancheNames` |
| LWLock 计数怎么拿 | `#ifdef LWLOCK_STATS`，进程退出时打 stderr | `lwlock.c:lwlock_stats`、`lwlock.c:print_lwlock_stats` |
| `pg_stat_io` 怎么看 | backend_type × object × context × op 四维 | `pgstatfuncs.c:pg_stat_get_io` |
| 注入点怎么编译 | `--enable-injection-points` 定义 `USE_INJECTION_POINTS` | `pg_config.h.in`、`injection_point.h:INJECTION_POINT_LOAD` |
| 不用 gdb 怎么拿栈 | `backtrace_functions` 指定函数，出错时自动打 | `guc_tables.c:ConfigureNamesString`、`elog.c:set_backtrace` |

## 15 同系列前后文

- 上一篇：[注入点与调试工具](../../L16-utils/learning-path/25-injection-points-and-debugging.md)
  —— 定点打断看状态讲完，看采样看耗时的那一半。
- 延伸：[查询执行全景](../../L10-executor/learning-path/03-query-pipeline.md)
  —— 执行器的四阶段骨架，本章的 instrument 采集就发生在其中。
- 延伸：[优化器：从 Query 到 Plan](../../L11-optimizer/learning-path/18-optimizer-cost-model.md)
  —— `EXPLAIN` 输出里那半边「估算」数据的来源。
- 延伸：[事务、锁与并发](../../L05-access-transam/learning-path/08-locks-and-concurrency.md)
  —— 重量级锁的语义，本章只讲怎么观测它。
- 延伸：[注入点](../../L16-utils/postgresql-injection-points/index.md)
  —— injection_point 的完整用法与测试框架。
- 延伸：[火焰图怎么看](../flame-graph-analysis/index.md)
  —— 系统层观测的方法论细节。

## 16 参考资料

- PostgreSQL 官方文档：
  [EXPLAIN](https://www.postgresql.org/docs/18/sql-explain.html)、
  [Monitoring Statistics](https://www.postgresql.org/docs/18/monitoring-stats.html)、
  [pg_stat_activity](https://www.postgresql.org/docs/18/view-pg-stat-activity.html)、
  [pg_locks](https://www.postgresql.org/docs/18/view-pg-locks.html)、
  [pg_stat_io](https://www.postgresql.org/docs/18/view-pg-stat-io.html)、
  [Wait Events](https://www.postgresql.org/docs/18/monitoring-wait-events.html)、
  [Trace Settings](https://www.postgresql.org/docs/18/runtime-config-logging.html)
- 源码树：REL_18_7（`/work/ai/cwork/postgres-rel18_7`）
- 扩展：[auto_explain](https://www.postgresql.org/docs/18/auto-explain.html)、
  [pg_stat_statements](https://www.postgresql.org/docs/18/pgstatstatements.html)
- 本章的等待事件分类表可以对着
  `src/backend/utils/activity/wait_event_names.txt` 逐行核；
  想知道某个等待事件在哪个版本出现的，`git log -S` 那个文件最快。
