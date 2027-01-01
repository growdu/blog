---
description: "注入点机制、共享内存数组与 generation 协议、三个调用宏的分工、内核里现存的 49 个注入点，以及 debug_print_* 与内存上下文转储这两类不打断进程的观测入口。锚定 REL_18_7。"
tldr: "注入点把回调挂进共享内存数组，用 generation 计数做无锁读；三个宏里只有 CACHED 版能在关键段用。debug_print_* 与内存上下文转储不改控制流，代价低但只能看。"
difficulty: 3
---

# 注入点与调试工具：在运行时主动打断代码

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。注入点的共享内存机制与 generation 协议、三个调用宏的分工、内核现存的 49 个注入点清单、debug_print_* 与内存上下文转储这两条「不打断」的观测路径，以及它们与性能剖析的分工。源码锚定 REL_18_7（`/work/ai/cwork/postgres-rel18_7`） | 2026-12-11 |

> 这一章是「PostgreSQL 源码内核」L16 阶段（L16 utils）的第二篇主线章。
> L16 讲的是内核里那些**不直接服务某条 SQL** 的基础设施：内存上下文、
> 注入点、后台进程管理。这一章讲的是**注入点与调试工具**——
> 内核开发者怎么在运行时主动打断代码，去观察那些「正常跑起来就看不到」的
> 中间状态。
>
> 读完这一章，你应该能回答：
>
> 1. 注入点的回调是怎么挂上去的？为什么它能在不加重量级锁的情况下被读取？
> 2. `INJECTION_POINT`、`INJECTION_POINT_CACHED`、`INJECTION_POINT_LOAD`
>    三个宏有什么区别？为什么关键段里只能用第二个？
> 3. REL_18_7 的内核里到底有多少个注入点？它们分别卡在什么位置？
> 4. 想看解析树、计划树、内存上下文，有没有**不改变控制流**的办法？
> 5. 注入点和 `perf`/`EXPLAIN` 这些 profiling 手段，分工在哪里？
>
> 配套源码：REL_18_7（`/work/ai/cwork/postgres-rel18_7`）。行号一律以这棵树为准。
>
> **版本边界**：本章的行号与结论针对 REL_18_7。这一版的注入点 API 是
> `InjectionPointAttach` / `InjectionPointDetach` 这一族，
> 而**不是** `InjectionPointRegister` / `InjectionPointAllocate` /
> `InjectionPointTrigger` / `InjectionPointSetFlag` 那一族——
> 后者在这棵树里**根本不存在**（`grep` 全树无命中）。同理，
> `INJECTION_POINT_IF_NOT_NULL` 宏也不存在，
> GUC `injection_points` 也不存在（真正存在的 GUC 是
> `injection_points.stats`，由测试模块自己定义）。
> 抄别处的资料时先核一遍，否则会把不存在的符号写进文章。

## 1 两种「打断」：改控制流的，和只读的

内核调试只有两大类手段，区别在于**要不要改变被观测程序的执行路径**。

**第一类：注入点（injection point）。** 在源码的指定位置留一个钩子，
运行时把一段自定义回调挂上去。代码执行到那里，就跳进你的回调——
报错、挂起等待、发一条 NOTICE，或者什么都不做。它**改变控制流**，
所以能构造出「正常路径上不会出现」的场景：让提交卡在 CLOG 更新之前、
让两个 backend 在索引分裂的中间会合。

**第二类：只读开关。** `debug_print_parse`、`debug_print_plan`、
`debug_print_rewritten` 把解析树和计划树抄一份到日志；
`pg_log_backend_memory_contexts()` 把某个进程的内存上下文树转储出来。
它们**只读状态**，不改控制流，所以可以挂在生产上（虽然不推荐），
也不会让被观测的行为变得不一样。

这两类的分工可以先摆一张表，后面每一节都是在填这张表的细节：

| 手段 | 回答的问题 | 改变控制流？ | 编译要求 | 主要代价 |
| --- | --- | --- | --- | --- |
| 注入点 `INJECTION_POINT` | 「在这个位置强行做一件事会怎样」 | 是 | `--enable-injection-points` | 改变被测行为；构造场景的成本高 |
| 注入点 `INJECTION_POINT_CACHED` | 同上，但用在关键段里 | 是 | 同上 | 同上，外加必须先 `LOAD` |
| `debug_print_parse` | 「这条 SQL 的解析树长什么样」 | 否 | 无（正式版就有） | 日志量；每个节点一次序列化 |
| `debug_print_plan` | 「优化器给出的计划长什么样」 | 否 | 无 | 同上 |
| `debug_print_rewritten` | 「重写之后的查询树长什么样」 | 否 | 无 | 同上 |
| `pg_get_backend_memory_contexts()` | 「我自己这个进程的内存上下文怎么分布」 | 否 | 无 | 需要在目标进程里执行 SQL |
| `pg_log_backend_memory_contexts(pid)` | 「那个吃内存的进程，内存上下文怎么分布」 | 否 | 无 | 需要超级用户；靠信号投递 |
| `MemoryContextStats()` | 同上，但直接打到 stderr | 否 | 无 | 只能在 C 代码里调 |
| `EXPLAIN (ANALYZE)` | 「执行计划每个节点花了多久」 | 部分（会真跑） | 无 | instrument 开销 |
| `perf` / `gdb` | 「CPU 花在哪 / C 栈长什么样」 | 是（gdb 会暂停进程） | 无 | 附加即暂停；权限要求 |

这张表的最后两行是**《性能剖析：把一条慢查询拆到函数一级》**（性能剖析）的主题。本章讲的是它前面的
那一格：先「打断看状态」，再「采样看耗时」。为什么是这个顺序、两类手段
各自会骗人到什么程度，见 12。

```mermaid
flowchart TB
    A["想看清内核某一步发生了什么"] --> B{"能接受被观测对象<br/>行为改变吗?"}
    B -->|"不能：要看真实的执行"| C["只读开关"]
    B -->|"能：要构造场景"| D["注入点"]

    C --> C1["debug_print_parse / plan / rewritten<br/>—— 抄一份树出来"]
    C --> C2["pg_get_backend_memory_contexts()<br/>pg_log_backend_memory_contexts(pid)<br/>—— 抄一份内存树出来"]

    D --> D1["INJECTION_POINT(name, arg)<br/>—— 跳进自定义回调"]
    D --> D2["INJECTION_POINT_CACHED(name, arg)<br/>—— 只查本地缓存，可在关键段用"]

    style A fill:#f3f4f6,stroke:#6b7280,color:#000
    style C fill:#dbeafe,stroke:#1d4ed8,color:#000
    style D fill:#fef9c3,stroke:#a16207,color:#000
    style C1 fill:#eff6ff,stroke:#1d4ed8,color:#000
    style C2 fill:#eff6ff,stroke:#1d4ed8,color:#000
    style D1 fill:#fffbeb,stroke:#a16207,color:#000
    style D2 fill:#fffbeb,stroke:#a16207,color:#000
```

## 2 注入点机制的骨架：共享内存数组 + 本地缓存

注入点的核心数据结构只有两块。

**第一块是共享内存里的一个定长数组。** 类型是 `InjectionPointsCtl`，
里面有 128 个 `InjectionPointEntry` 槽位。每个槽位记录一个注入点的
名字、要加载的共享库名、共享库里的函数名，以及一小块给模块自用的
私有数据。

```c
// src/backend/utils/misc/injection_point.c:41-72
typedef struct InjectionPointEntry
{
	/*
	 * Because injection points need to be usable without LWLocks, we use a
	 * generation counter on each entry to allow safe, lock-free reading.
	 *
	 * To read an entry, first read the current 'generation' value.  If it's
	 * even, then the slot is currently unused, and odd means it's in use.
	 * When reading the other fields, beware that they may change while
	 * reading them, if the entry is released and reused!  After reading the
	 * other fields, read 'generation' again: if its value hasn't changed, you
	 * can be certain that the other fields you read are valid.  Otherwise,
	 * the slot was concurrently recycled, and you should ignore it.
	 *
	 * When adding an entry, you must store all the other fields first, and
	 * then update the generation number, with an appropriate memory barrier
	 * in between. In addition to that protocol, you must also hold
	 * InjectionPointLock, to prevent two backends from modifying the array at
	 * the same time.
	 */
	pg_atomic_uint64 generation;

	char		name[INJ_NAME_MAXLEN];	/* point name */
	char		library[INJ_LIB_MAXLEN];	/* library */
	char		function[INJ_FUNC_MAXLEN];	/* function */

	/*
	 * Opaque data area that modules can use to pass some custom data to
	 * callbacks, registered when attached.
	 */
	char		private_data[INJ_PRIVATE_MAXLEN];
} InjectionPointEntry;
```

数组本身是这个样子：

```c
// src/backend/utils/misc/injection_point.c:74-89
#define MAX_INJECTION_POINTS	128

/*
 * Shared memory array of active injection points.
 *
 * 'max_inuse' is the highest index currently in use, plus one.  It's just an
 * optimization to avoid scanning through the whole entry, in the common case
 * that there are no injection points, or only a few.
 */
typedef struct InjectionPointsCtl
{
	pg_atomic_uint32 max_inuse;
	InjectionPointEntry entries[MAX_INJECTION_POINTS];
} InjectionPointsCtl;

NON_EXEC_STATIC InjectionPointsCtl *ActiveInjectionPoints;
```

`max_inuse` 是个优化：绝大多数时候没有注入点，或者只有一两个，
扫描整个 128 槽数组太浪费，所以只扫到「已用最高下标 + 1」为止。

共享内存本体在 postmaster 启动时创建，代码在
`src/backend/utils/misc/injection_point.c:InjectionPointShmemInit`：
`InjectionPointShmemInit()` 用 `ShmemInitStruct()` 建出
`"InjectionPoint hash"` 这块共享内存。共享内存大小由
`InjectionPointShmemSize()` 算（`injection_point.c:InjectionPointShmemSize`），
在 `src/backend/storage/ipc/ipci.c:CalculateShmemSize` 被并进总账，
在 `src/backend/storage/ipc/ipci.c:CreateOrAttachShmemStructs` 被初始化。

**第二块是每个 backend 各自的本地缓存。** 共享内存里存的是
「名字 → 库 / 函数 / 私有数据」，真正要执行的函数指针没法放进共享内存
（每个进程的地址空间不一样），所以每个进程第一次命中某个注入点时，
自己把共享库 `dlopen` 进来、把函数地址记在自己的哈希表里：

```c
// src/backend/utils/misc/injection_point.c:176-202
static InjectionPointCacheEntry *
injection_point_cache_load(InjectionPointEntry *entry, int slot_idx, uint64 generation)
{
	char		path[MAXPGPATH];
	void	   *injection_callback_local;

	snprintf(path, MAXPGPATH, "%s/%s%s", pkglib_path,
			 entry->library, DLSUFFIX);

	if (!pg_file_exists(path))
		elog(ERROR, "could not find library \"%s\" for injection point \"%s\"",
			 path, entry->name);

	injection_callback_local = (void *)
		load_external_function(path, entry->function, false, NULL);

	if (injection_callback_local == NULL)
		elog(ERROR, "could not find function \"%s\" in library \"%s\" for injection point \"%s\"",
			 entry->function, path, entry->name);

	/* add it to the local cache */
	return injection_point_cache_add(entry->name,
									 slot_idx,
									 generation,
									 injection_callback_local,
									 entry->private_data);
}
```

注意这里的两条错误路径：共享库文件不在 `pkglib_path` 下，或者库在
但里面没有那个符号，都是 `elog(ERROR)`。也就是说，**注入点挂上了但回调
加载不了，会在第一次命中时炸掉**，而不是静默跳过。

### 1 generation 协议：无锁读的正确性从哪来

注入点的读路径要能在**不加重量级锁**的情况下拿到一致的数据——
因为注入点可能被放进关键段（critical section），那里不能分配内存、
不能等锁。做法是每个槽位带一个 64 位 `generation` 计数器：

- **偶数**表示槽位空闲；
- **奇数**表示槽位在用。

写的时候（`InjectionPointAttach`）先填好名字、库名、函数名、私有数据，
然后**写屏障**，最后把 `generation` 加一。读的时候先读 `generation`，
读出其他字段之后**再读一次** `generation`：两次一样，说明中间没被
回收，读到的字段有效；不一样，说明槽位被并发复用了，这次读作废。

这个协议的完整描述就写在上面那段结构体注释里（`injection_point.c:InjectionPointEntry`），
它值得逐字读一遍——这是 PostgreSQL 里「共享内存里放可变结构」的
标准写法，后面 14 讲坑的时候会再回到它。

### 2 读路径：从共享内存到本地缓存

一次命中大致走这么几步：

```mermaid
flowchart TB
    A["代码走到 INJECTION_POINT(name, arg)"] --> B{"宏展开后是空语句?<br/>USE_INJECTION_POINTS 未开"}
    B -->|"是"| Z["什么都不做<br/>—— 该代码路径根本不在二进制里"]
    B -->|"否"| C["InjectionPointRun(name, arg)"]
    C --> D["InjectionPointCacheRefresh(name)"]
    D --> E{"本地缓存里有<br/>且 generation 没变?"}
    E -->|"是"| F["直接用缓存里的函数指针"]
    E -->|"否"| G["扫共享内存数组<br/>找同名槽位"]
    G --> H{"找到了?"}
    H -->|"没有"| I["返回 NULL<br/>—— 静默跳过"]
    H -->|"找到了"| J["再读一次 generation 校验"]
    J --> K{"generation 没变?"}
    K -->|"变了"| G
    K -->|"没变"| L["injection_point_cache_load()<br/>dlopen 共享库 + 找符号"]
    L --> F
    F --> M["cache_entry->callback(name, private_data, arg)"]

    style A fill:#f3f4f6,stroke:#6b7280,color:#000
    style B fill:#fef2f2,stroke:#dc2626,color:#000
    style Z fill:#fee2e2,stroke:#dc2626,color:#000
    style I fill:#fee2e2,stroke:#dc2626,color:#000
    style M fill:#dcfce7,stroke:#16a34a,color:#000
    style L fill:#fef9c3,stroke:#a16207,color:#000
```

图里最关键的两条分支：

1. **没开编译开关** —— 宏展开成空语句，命中点连字节码都不产生。
   这是 5 的主题。
2. **共享内存里没有这个名字** —— `InjectionPointRun` 拿到 NULL，
   **什么都不做，也不报错**。这是最常见的「我挂了注入点怎么没反应」的
   来源，见 13。

`InjectionPointCacheRefresh()` 的完整实现是
`src/backend/utils/misc/injection_point.c:InjectionPointCacheRefresh`。其中「本地缓存命中
且 generation 未变就直接返回」那段在 `injection_point.c:InjectionPointCacheRefresh`：

```c
// src/backend/utils/misc/injection_point.c:450-463
	cached = injection_point_cache_get(name);
	if (cached)
	{
		int			idx = cached->slot_idx;
		InjectionPointEntry *entry = &ActiveInjectionPoints->entries[idx];

		if (pg_atomic_read_u64(&entry->generation) == cached->generation)
		{
			/* still good */
			return cached;
		}
		injection_point_cache_remove(name);
		cached = NULL;
	}
```

## 3 名字空间：全局的，不分模块

注入点的名字是**集群级的全局名字**，没有按模块分层的命名空间。

`InjectionPointAttach()` 在 `src/backend/utils/misc/injection_point.c:InjectionPointAttach`
里做挂载。它拿 `InjectionPointLock`（`src/include/storage/lwlocklist.h`
定义的第 51 号 LWLock）排他锁，扫描已用槽位找重名：

```c
// src/backend/utils/misc/injection_point.c:302-321
	LWLockAcquire(InjectionPointLock, LW_EXCLUSIVE);
	max_inuse = pg_atomic_read_u32(&ActiveInjectionPoints->max_inuse);
	free_idx = -1;

	for (int idx = 0; idx < max_inuse; idx++)
	{
		entry = &ActiveInjectionPoints->entries[idx];
		generation = pg_atomic_read_u64(&entry->generation);
		if (generation % 2 == 0)
		{
			/*
			 * Found a free slot where we can add the new entry, but keep
			 * going so that we will find out if the entry already exists.
			 */
			if (free_idx == -1)
				free_idx = idx;
		}
		else if (strcmp(entry->name, name) == 0)
			elog(ERROR, "injection point \"%s\" already defined", name);
	}
```

几个直接的结论：

- **重名会报错**，不是覆盖。错误信息是
  `injection point "xxx" already defined`（`injection_point.c:InjectionPointAttach`）。
  集群里两个模块抢同一个名字，后挂的那个直接失败。
- **名字不是分层的**。`vacuum-index-cleanup-auto` 和
  `hash-aggregate-enter-spill-mode` 处在同一个平面上。
  实践中大家靠前缀约定（`vacuum-`、`hash-aggregate-`、`gin-`）来避免撞名，
  但这只是约定，代码里没有任何强制。
- **槽位是稀缺资源**：总共 128 个。挂满了再挂会得到
  `too many injection points`。

长度限制写在 `injection_point.c:INJ_NAME_MAXLEN` 的字段尺寸宏里，
并在 `InjectionPointAttach()` 开头逐条检查：

| 项 | 宏 | 上限 |
| --- | --- | --- |
| 注入点名字 | `INJ_NAME_MAXLEN` | 64 字节（实际可用 63 字符 + 结尾 NUL） |
| 共享库名 | `INJ_LIB_MAXLEN` | 128 字节（可用 127 字符） |
| 共享库里的函数名 | `INJ_FUNC_MAXLEN` | 128 字节（可用 127 字符） |
| 私有数据 | `INJ_PRIVATE_MAXLEN` | 1024 字节 |

私有数据这块值得多说一句：`private_data` 是**存进共享内存**的，
所以它必须能被所有进程按同一份内容解释。测试模块传的是一个
`InjectionPointCondition` 结构（`src/test/modules/injection_points/injection_points.h:InjectionPointCondition`），
里面记着「这个注入点允许在哪个 PID 上跑」。

### 3 「一个名字在一次运行里触发几次」

这是注入点最容易被误解的一点：**内核本身没有「一次性」开关**。

注入点的语义就是：代码路径每走到那个宏一次，就调用一次回调。
回调被调用几次，完全取决于**代码路径走了几次**，以及**回调自己做了什么**。

以测试模块提供的三种动作为例（`src/test/modules/injection_points/injection_points.c:injection_points_attach`）：

- `error` —— 抛一个 `elog(ERROR)`。第一次触发就终止当前事务，
  所以从效果上看「只触发一次」。
- `notice` —— 发一条 `NOTICE`，然后返回。**每一次命中都会发一条**，
  走十次就是十条。
- `wait` —— 挂在一个条件变量上等到被人唤醒。挂住期间代码停在那里。

所以「一次运行里触发几次」的答案要分三段说：

1. **命中次数 = 代码路径经过次数**。比如 `vacuum-index-cleanup-auto`
   挂在 `vacuum.c:vacuum_rel`，`VACUUM` 三个表就是三次。
2. **每次命中都真的进回调**，除非回调自己抛错终止了当前执行。
3. **回调抛错之后，后续命中还会不会发生**，取决于控制流是否回到那个点。
   `error` 动作抛的是 `ERROR`（事务级），会跳到错误恢复，
   正常不会回到原处，所以看起来像「一次」。

如果需要「只触发一次就停」，得自己在回调里维护状态。测试模块的
`injection_points_set_local()` 干的是另一件事——把注入点**限定在
创建它的那个 PID 上**，见 7.3。

### 4 触发范围：集群级，不是会话级

`InjectionPointAttach()` 写的是**共享内存**，所以挂载是**集群级**的。

后果很直接：你在会话 A 里挂了一个注入点，会话 B 的 backend 只要执行到
那段代码，同样会触发。内核里的注入点大多在「每条查询都会经过」的路径上
（比如 `bind-portal-created` 挂在 `postgres.c:exec_bind_message`，每条 SQL 绑定
portal 时都会走到），一旦挂上，整个集群都受影响。

这也是为什么测试模块要提供 `injection_points_set_local()`：
把注入点限制在创建它的进程里，并在那个进程退出时自动摘掉，
这样并发跑的测试之间才不会互相干扰。实现见 7.3。

## 4 三个宏：RUN、CACHED、LOAD

`src/include/utils/injection_point.h` 里定义了四个宏。它们的展开取决于
`USE_INJECTION_POINTS` 是否被定义：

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

三个宏对应三个 C 函数，语义差别全在**会不会分配内存**上：

| 宏 | 展开成的函数 | 会不会分配内存 | 能不能放关键段 | 语义 |
| --- | --- | --- | --- | --- |
| `INJECTION_POINT(name, arg)` | `InjectionPointRun` | 会（要建哈希表、要 dlopen） | 不能 | 命中就查共享内存，必要时加载回调 |
| `INJECTION_POINT_CACHED(name, arg)` | `InjectionPointCached` | 不会 | 能 | 只查本地缓存；没预载就什么都不做 |
| `INJECTION_POINT_LOAD(name)` | `InjectionPointLoad` | 会 | 不能 | 提前把回调加载进本地缓存 |

三个函数的实现放在一起看更清楚：

```c
// src/backend/utils/misc/injection_point.c:531-556
void
InjectionPointLoad(const char *name)
{
#ifdef USE_INJECTION_POINTS
	InjectionPointCacheRefresh(name);
#else
	elog(ERROR, "Injection points are not supported by this build");
#endif
}

/*
 * Execute an injection point, if defined.
 */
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

```c
// src/backend/utils/misc/injection_point.c:558-587
/*
 * Execute an injection point directly from the cache, if defined.
 */
void
InjectionPointCached(const char *name, void *arg)
{
#ifdef USE_INJECTION_POINTS
	InjectionPointCacheEntry *cache_entry;

	cache_entry = injection_point_cache_get(name);
	if (cache_entry)
		cache_entry->callback(name, cache_entry->private_data, arg);
#else
	elog(ERROR, "Injection points are not supported by this build");
#endif
}

/*
 * Test if an injection point is defined.
 */
bool
IsInjectionPointAttached(const char *name)
{
#ifdef USE_INJECTION_POINTS
	return InjectionPointCacheRefresh(name) != NULL;
#else
	elog(ERROR, "Injection points are not supported by this build");
	return false;				/* silence compiler */
#endif
}
```

`InjectionPointRun` 与 `InjectionPointCached` 的差别只有一行：
前者调 `InjectionPointCacheRefresh`（可能建哈希表、可能 dlopen），
后者调 `injection_point_cache_get`（纯查找）。但这一行的差别决定了
**能不能把注入点放进关键段**。

### 5 关键段里的注入点：先 LOAD，后 CACHED

关键段（critical section）里禁止分配内存。`INJECTION_POINT` 会去
`hash_create()` 建本地缓存（`injection_point.c:injection_point_cache_add`），
也会 `dlopen` 共享库——两样都在关键段里禁止。

所以内核的做法是：**在进入关键段之前先 LOAD，把回调准备好；
关键段内部只用 CACHED**。

提交路径就是标准例子。`src/backend/access/transam/xact.c:RecordTransactionCommit`
在进入关键段之前预载：

```c
// src/backend/access/transam/xact.c:1351-1352
	/* Load the injection point before entering the critical section */
	INJECTION_POINT_LOAD("commit-before-clog-update");
```

然后在「COMMIT 记录已经落盘、但 CLOG 还没更新」的位置触发：

```c
// src/backend/access/transam/xact.c:1508-1512
		/*
		 * The commit record is on disk, but not in CLOG yet.  A test can stop
		 * here to see what others make of the transaction meanwhile.
		 */
		INJECTION_POINT_CACHED("commit-before-clog-update", NULL);
```

这个注入点的价值在于它卡住的位置：事务在别的会话眼里已经「提交了」
（WAL 里有 COMMIT 记录），但系统目录里还查不到（`pg_xact` 没更新）。
挂一个 `wait` 动作上去，就能构造出「已提交但不可见」这个窗口，
用来测试并发可见性。

`multixact-create-from-members` 用的是同一套写法，
见 `src/backend/access/transam/multixact.c:MultiXactIdCreateFromMembers` 与
`MultiXactIdCreateFromMembers()`。

### 6 三个宏的判定语义差别

`IS_INJECTION_POINT_ATTACHED(name)` 常被拿来和 `INJECTION_POINT_CACHED`
配对使用。它的意义是：**先问「挂没挂」，再决定要不要做那件会改变行为的
事**。

`src/backend/executor/nodeAgg.c:build_hash_tables` 是典型：

```c
// src/backend/executor/nodeAgg.c:1491-1497
#ifdef USE_INJECTION_POINTS
		if (IS_INJECTION_POINT_ATTACHED("hash-aggregate-oversize-table"))
		{
			nbuckets = memory / TupleHashEntrySize();
			INJECTION_POINT_CACHED("hash-aggregate-oversize-table", NULL);
		}
#endif
```

这里先判断，是因为「把哈希表桶数改成理论上限」这个动作**本身会改变
查询结果或性能特征**。挂上注入点才改，不挂就保持原样。

注意这里用的是 `IS_INJECTION_POINT_ATTACHED` 而不是
`INJECTION_POINT_CACHED` 的返回值——`INJECTION_POINT_CACHED` 没有返回值，
它只是「执行回调」，没法告诉你「到底挂没挂」。

## 5 编译开关：`--enable-injection-points`

注入点**默认是关的**。开关在 `configure.ac`：

```
PGAC_ARG_BOOL(enable, injection-points, no, [enable injection points (for testing)],
              [AC_DEFINE([USE_INJECTION_POINTS], 1, [Define to 1 to build with injection points. (--enable-injection-points)])])
```

`AC_DEFINE` 会往 `src/include/pg_config.h` 里写 `#define USE_INJECTION_POINTS 1`，
模板位置在 `src/include/pg_config.h.in`。

打开它要付出两笔账：

1. **多一个共享内存段**。`InjectionPointsCtl` 有 128 个槽位，
   每个槽位是 8 字节 generation + 64 + 128 + 128 + 1024 字节。
   `InjectionPointShmemSize()`（`injection_point.c:InjectionPointShmemSize`）把它算进去，
   最终由 `src/backend/storage/ipc/ipci.c:CalculateShmemSize` 并进共享内存总账。
   约 169 KB 常驻共享内存。
2. **二进制里多了钩子**。每个 `INJECTION_POINT` 宏的展开都带一次
   哈希查找，在热路径上不是免费的。

没打开时，宏展开成 `((void) name)`——**连函数调用都没有**。
`INJECTION_POINT(name, arg)` 展开后 `arg` 也不会被求值。

这里有一个容易被忽略的差别：**有些注入点整段被 `#ifdef` 包起来了**，
比如 `vacuum.c:vacuum_rel`：

```c
// src/backend/commands/vacuum.c:2219-2226
#ifdef USE_INJECTION_POINTS
	if (params->index_cleanup == VACOPTVALUE_AUTO)
		INJECTION_POINT("vacuum-index-cleanup-auto", NULL);
	else if (params->index_cleanup == VACOPTVALUE_DISABLED)
		INJECTION_POINT("vacuum-index-cleanup-disabled", NULL);
	else if (params->index_cleanup == VACOPTVALUE_ENABLED)
		INJECTION_POINT("vacuum-index-cleanup-enabled", NULL);
#endif
```

没开开关时，这整段 `if/else` 链**根本不在源码里**。也就是说，
「开开关」不只是加几个调用，而是**在源码层面改变了控制流的形状**。
这既是它作为测试设施的价值（能构造出本来不存在的分支），
也是它作为生产开关的风险（同一份 SQL 在两种构建下的行为可能有细微差别）。

## 6 挂载与卸载的完整生命周期

### 7 挂载：InjectionPointAttach

`InjectionPointAttach(name, library, function, private_data, private_data_size)`
定义在 `src/backend/utils/misc/injection_point.c:InjectionPointAttach`。它做的检查有：

- 名字、库名、函数名长度（见 3 的表）；
- 私有数据长度不超过 1024 字节；
- **重名检查**（`injection_point.c:InjectionPointAttach`）；
- 槽位数量检查。

然后填字段、写屏障、递增 generation：

```c
// src/backend/utils/misc/injection_point.c:328-349
	entry = &ActiveInjectionPoints->entries[free_idx];
	generation = pg_atomic_read_u64(&entry->generation);
	Assert(generation % 2 == 0);

	/* Save the entry */
	strlcpy(entry->name, name, sizeof(entry->name));
	entry->name[INJ_NAME_MAXLEN - 1] = '\0';
	strlcpy(entry->library, library, sizeof(entry->library));
	entry->library[INJ_LIB_MAXLEN - 1] = '\0';
	strlcpy(entry->function, function, sizeof(entry->function));
	entry->function[INJ_FUNC_MAXLEN - 1] = '\0';
	memset(entry->private_data, 0, INJ_PRIVATE_MAXLEN);
	if (private_data != NULL)
		memcpy(entry->private_data, private_data, private_data_size);

	pg_write_barrier();
	pg_atomic_write_u64(&entry->generation, generation + 1);

	if (free_idx + 1 > max_inuse)
		pg_atomic_write_u32(&ActiveInjectionPoints->max_inuse, free_idx + 1);

	LWLockRelease(InjectionPointLock);
```

「先填字段、写屏障、最后改 generation」这个顺序就是 generation 协议的
写侧。读侧靠它来判断读到的是不是一份一致的数据。

### 8 卸载：InjectionPointDetach

`InjectionPointDetach(name)` 在 `src/backend/utils/misc/injection_point.c:InjectionPointDetach`。
它不真的清空字段，只是**把 generation 再加一**，让槽位变成「空闲」：

```c
// src/backend/utils/misc/injection_point.c:369-389
	LWLockAcquire(InjectionPointLock, LW_EXCLUSIVE);

	/* Find it in the shmem array, and mark the slot as unused */
	max_inuse = (int) pg_atomic_read_u32(&ActiveInjectionPoints->max_inuse);
	for (idx = max_inuse - 1; idx >= 0; --idx)
	{
		InjectionPointEntry *entry = &ActiveInjectionPoints->entries[idx];
		uint64		generation;

		generation = pg_atomic_read_u64(&entry->generation);
		if (generation % 2 == 0)
			continue;			/* empty slot */

		if (strcmp(entry->name, name) == 0)
		{
			Assert(!found);
			found = true;
			pg_atomic_write_u64(&entry->generation, generation + 1);
			break;
		}
	}
```

卸载之后，已经在别的进程里缓存了回调的那些 backend，
会在下次命中时发现 generation 对不上，把本地缓存条目清掉
（`injection_point.c:InjectionPointCacheRefresh`）。

`InjectionPointDetach` 的返回值是布尔：**找到并摘掉了返回 true，
没找到返回 false**。测试模块的 `injection_points_detach()` 会把
false 变成一个 ERROR（`injection_points.c:injection_points_detach`）。

## 7 触发入口：测试模块的 SQL 门面

内核本身**不提供 SQL 接口**——`InjectionPointAttach` 是 C 函数。
把注入点暴露给 SQL 的是测试模块
`src/test/modules/injection_points/`（这个目录在这棵树里确实存在）。

模块提供 10 个 SQL 函数，定义在
`src/test/modules/injection_points/injection_points--1.0.sql`：

| SQL 函数 | 底层调用 | 作用 |
| --- | --- | --- |
| `injection_points_attach(name, action)` | `InjectionPointAttach` | 挂一个回调；`action` 取 `error` / `notice` / `wait` |
| `injection_points_detach(name)` | `InjectionPointDetach` | 摘掉 |
| `injection_points_run(name [, arg])` | `INJECTION_POINT` | 触发一次 |
| `injection_points_cached(name [, arg])` | `INJECTION_POINT_CACHED` | 从本地缓存触发 |
| `injection_points_load(name)` | `INJECTION_POINT_LOAD` | 预载到本地缓存 |
| `injection_points_wakeup(name)` | 条件变量广播 | 唤醒一个正在 `wait` 的注入点 |
| `injection_points_set_local()` | — | 之后的挂载限定在本进程 |
| `injection_points_stats_numcalls(name)` / `..._fixed()` / `..._drop()` | 统计模块 | 查触发次数 |

### 9 attach 的实现

```c
// src/test/modules/injection_points/injection_points.c:342-383
Datum
injection_points_attach(PG_FUNCTION_ARGS)
{
	char	   *name = text_to_cstring(PG_GETARG_TEXT_PP(0));
	char	   *action = text_to_cstring(PG_GETARG_TEXT_PP(1));
	char	   *function;
	InjectionPointCondition condition = {0};

	if (strcmp(action, "error") == 0)
		function = "injection_error";
	else if (strcmp(action, "notice") == 0)
		function = "injection_notice";
	else if (strcmp(action, "wait") == 0)
		function = "injection_wait";
	else
		elog(ERROR, "incorrect action \"%s\" for injection point creation", action);

	if (injection_point_local)
	{
		condition.type = INJ_CONDITION_PID;
		condition.pid = MyProcPid;
	}

	pgstat_report_inj_fixed(1, 0, 0, 0, 0);
	InjectionPointAttach(name, "injection_points", function, &condition,
						 sizeof(InjectionPointCondition));

	if (injection_point_local)
	{
		MemoryContext oldctx;

		/* Local injection point, so track it for automated cleanup */
		oldctx = MemoryContextSwitchTo(TopMemoryContext);
		inj_list_local = lappend(inj_list_local, makeString(pstrdup(name)));
		MemoryContextSwitchTo(oldctx);
	}

	/* Add entry for stats */
	pgstat_create_inj(name);

	PG_RETURN_VOID();
}
```

三个动作对应模块里的三个回调函数：`injection_error`
（`injection_points.c:injection_notice`）、`injection_notice`
（`injection_points.c:injection_wait`）、`injection_wait`。


### 10 run：触发一次

```c
// src/test/modules/injection_points/injection_points.c:407-424
Datum
injection_points_run(PG_FUNCTION_ARGS)
{
	char	   *name;
	char	   *arg = NULL;

	if (PG_ARGISNULL(0))
		PG_RETURN_VOID();
	name = text_to_cstring(PG_GETARG_TEXT_PP(0));

	if (!PG_ARGISNULL(1))
		arg = text_to_cstring(PG_GETARG_TEXT_PP(1));

	pgstat_report_inj_fixed(0, 0, 1, 0, 0);
	INJECTION_POINT(name, arg);

	PG_RETURN_VOID();
}
```

注意 `arg` 的处理：它是**文本**，转成 C 字符串后传给回调的第三个参数。
回调拿到的是 `void *arg`，实际类型是 `char *`。测试模块的回调按
`char *argstr` 解释它（`injection_points.c:injection_error`）。

### 11 set_local：把注入点限定在一个进程里

并发跑的测试最怕的就是注入点互相干扰。`injection_points_set_local()`
解决这件事：

```c
// src/test/modules/injection_points/injection_points.c:493-509
Datum
injection_points_set_local(PG_FUNCTION_ARGS)
{
	/* Enable flag to add a runtime condition based on this process ID */
	injection_point_local = true;

	if (inj_state == NULL)
		injection_init_shmem();

	/*
	 * Register a before_shmem_exit callback to remove any injection points
	 * linked to this process.
	 */
	before_shmem_exit(injection_points_cleanup, (Datum) 0);

	PG_RETURN_VOID();
}
```

两件事同时发生：

1. **挂载时带上 PID 条件**。`injection_points_attach` 里看到
   `injection_point_local` 为真，就把 `condition.type` 设成
   `INJ_CONDITION_PID`、`condition.pid` 设成 `MyProcPid`，
   写进共享内存的 `private_data`。回调执行时先查这个条件
   （`injection_points.c:injection_point_allowed` 调 `injection_point_allowed`），
   PID 不匹配就直接返回。
2. **进程退出时自动摘掉**。`before_shmem_exit` 回调
   `injection_points_cleanup`（`injection_points.c:injection_points_cleanup`）遍历本进程
   挂上的名字，逐个 `InjectionPointDetach`，并删掉统计条目。

这就是「一个名字在集群里只对一个 backend 生效」的实现方式。

### 12 wait：把代码挂住，等人来放行

`wait` 动作的实现用了共享内存 + 条件变量：

```c
// src/test/modules/injection_points/injection_points.c:271-308
void
injection_wait(const char *name, const void *private_data, void *arg)
{
	uint32		old_wait_counts = 0;
	int			index = -1;
	uint32		injection_wait_event = 0;
	InjectionPointCondition *condition = (InjectionPointCondition *) private_data;

	if (inj_state == NULL)
		injection_init_shmem();

	if (!injection_point_allowed(condition))
		return;

	pgstat_report_inj(name);

	/*
	 * Use the injection point name for this custom wait event.  Note that
	 * this custom wait event name is not released, but we don't care much for
	 * testing as this should be short-lived.
	 */
	injection_wait_event = WaitEventInjectionPointNew(name);

	/*
	 * Find a free slot to wait for, and register this injection point's name.
	 */
	SpinLockAcquire(&inj_state->lock);
	for (int i = 0; i < INJ_MAX_WAIT; i++)
	{
		if (inj_state->name[i][0] == '\0')
		{
			index = i;
			strlcpy(inj_state->name[i], name, INJ_NAME_MAXLEN);
			old_wait_counts = inj_state->wait_counts[i];
			break;
		}
	}
	SpinLockRelease(&inj_state->lock);
```

等待期间进程停在 `ConditionVariableSleep` 上，并且**上报一个自定义等待
事件**（`WaitEventInjectionPointNew(name)`）。这意味着在
`pg_stat_activity` 里能直接看到这个 backend 卡在哪个注入点上——
这是注入点为数不多的「可观测」属性。

等待槽位是 `INJ_MAX_WAIT`（8）个（`injection_points.c:INJ_MAX_WAIT`），
满了会报 `could not find free slot for wait of injection point`。

## 8 测试框架怎么用注入点

注入点模块自带三套测试，分别对应 PG 的三种测试形态。

### 13 目录结构

`src/test/modules/injection_points/` 的布局：

| 文件 / 目录 | 作用 |
| --- | --- |
| `injection_points.c` | 主体：SQL 函数门面、三种回调动作、共享内存状态 |
| `injection_points.h` | 条件类型定义（`INJ_CONDITION_ALWAYS` / `INJ_CONDITION_PID`） |
| `injection_points--1.0.sql` | 扩展的 SQL 定义 |
| `injection_points.control` | 扩展控制文件 |
| `injection_stats.c` / `injection_stats.h` | 按名字统计每个注入点的触发次数 |
| `injection_stats_fixed.c` | 固定口径的统计：挂载数、卸载数、run 数、cached 数、load 数 |
| `regress_injection.c` | 供回归测试用的辅助函数（`removable_cutoff`） |
| `sql/` | 5 个 pg_regress 测试 |
| `specs/` | 9 个 isolation spec |
| `expected/` | 期望输出 |
| `t/001_stats.pl` | TAP 测试：统计信息的持久性 |

`Makefile` 里声明了这些（`src/test/modules/injection_points/Makefile`）：

```
# src/test/modules/injection_points/Makefile:14-15
REGRESS = injection_points hashagg portal_bind reindex_conc vacuum
REGRESS_OPTS = --dlpath=$(top_builddir)/src/test/regress
```

```
# src/test/modules/injection_points/Makefile:22-30
ISOLATION = basic \
	    inplace \
	    reindex_concurrently_deferred \
	    reindex_concurrently_toast \
	    syscache-update-pruned \
	    $(WAIT_CLEANUP_TST) \
	    heap_lock_update \
	    on_conflict_probe_window \
	    multixact-aborted-updater
```

注意 `Makefile` 里那句 `export enable_injection_points`——它把
`configure.ac` 里那个 `AC_SUBST` 出来的变量导出去，
让 TAP 测试能读到构建时有没有开这个开关。

还有一句值得留意：

```
# src/test/modules/injection_points/Makefile:34-35
# The injection points are cluster-wide, so disable installcheck
NO_INSTALLCHECK = 1
```

因为注入点是集群级的，`installcheck`（对着一个已经装好的实例跑）
会污染那个实例，所以直接禁掉。

### 14 回归测试：sql/ 目录

`sql/injection_points.sql` 是模块自己的「接口一致性测试」，
它把 attach / run / cached / load / detach 的各种组合都走了一遍，
包括 NULL 参数、重名、detach 一个不存在的点这些边界。

`sql/vacuum.sql` 是**用注入点测内核行为**的例子：
把 `vacuum-index-cleanup-auto` 等六个点全挂上，
然后对不同的表配置跑 `VACUUM`，看哪些点被命中：

```sql
-- src/test/modules/injection_points/sql/vacuum.sql:1-10
-- Tests for VACUUM

CREATE EXTENSION injection_points;

SELECT injection_points_set_local();
SELECT injection_points_attach('vacuum-index-cleanup-auto', 'notice');
SELECT injection_points_attach('vacuum-index-cleanup-disabled', 'notice');
SELECT injection_points_attach('vacuum-index-cleanup-enabled', 'notice');
SELECT injection_points_attach('vacuum-truncate-auto', 'notice');
SELECT injection_points_attach('vacuum-truncate-disabled', 'notice');
SELECT injection_points_attach('vacuum-truncate-enabled', 'notice');
```

这是注入点最典型的用法：**用 `notice` 动作当探针**，
看内核在 VACUUM 的不同配置下走到了哪个分支。

### 15 隔离测试：specs/ 目录

`specs/` 下 9 个 spec 描述并发场景。`specs/basic.spec` 是模板，
它演示了 wait / wakeup / detach 三者的交互：

```
# src/test/modules/injection_points/specs/basic.spec:16-27
# Wait happens in the first session, wakeup in the second session.
session s1
setup	{
	SELECT injection_points_set_local();
	SELECT injection_points_attach('injection-points-wait', 'wait');
}
step wait1	{ SELECT injection_points_run('injection-points-wait'); }
step noop1	{ }

session s2
step wakeup2	{ SELECT injection_points_wakeup('injection-points-wait'); }
step detach2	{ SELECT injection_points_detach('injection-points-wait'); }
```

`permutation` 那一行列出了要跑的排列组合。`basic.spec` 的三个排列
分别覆盖：detach 在 wait 之后、detach 在 wait 之前、detach 在 wait 之前
且 wakeup 找不到等待者（报错）。

`specs/syscache-update-pruned.spec` 是 9 个 spec 里最长的一个（197 行），
它用注入点制造系统缓存更新被剪枝的窗口。

### 16 TAP 测试：t/001_stats.pl

TAP 测试用 Perl 驱动，适合需要管理集群生命周期（重启、崩溃恢复）的场景。
`t/001_stats.pl` 测的是统计信息的持久性，脚本开头就检查构建开关：

```perl
# src/test/modules/injection_points/t/001_stats.pl:15-18
if ($ENV{enable_injection_points} ne 'yes')
{
	plan skip_all => 'Injection points not supported by this build';
}
```

然后它建集群、开 `injection_points.stats`、挂一个 `notice` 点、跑两次、
查统计、干净重启、再查——用来确认统计是持久化的，
崩溃重启则不保留。

### 17 src/test/regress/ 里用到注入点吗

**没有。** 在 REL_18_7 这棵树里，`src/test/regress/sql/` 与
`src/test/regress/expected/` 全树 grep `injection`，命中数为零。
核心回归测试不依赖注入点；用到注入点的测试全部集中在
`src/test/modules/injection_points/` 自己的目录里，
外加 `src/test/modules/test_aio/`。

这跟「`src/test/regress/` 是最容易被 CI 跑到的测试」有关：
注入点需要 `--enable-injection-points` 重新编译，
默认构建里它不存在，把核心回归测试挂到它上面会让 CI 变脆。

### 18 另一个消费者：test_aio

`src/test/modules/test_aio/test_aio.c` 直接用 C API 挂注入点，
展示了模块侧的标准写法：

```c
// src/test/modules/test_aio/test_aio.c:88-103
#ifdef USE_INJECTION_POINTS
		InjectionPointAttach("aio-process-completion-before-shared",
							 "test_aio",
							 "inj_io_short_read",
							 NULL,
							 0);
		InjectionPointLoad("aio-process-completion-before-shared");

		InjectionPointAttach("aio-worker-after-reopen",
							 "test_aio",
							 "inj_io_reopen",
							 NULL,
							 0);
		InjectionPointLoad("aio-worker-after-reopen");

#endif
```

注意这里的顺序：**Attach 之后立刻 Load**。因为这两个注入点要用在
关键段里（`src/backend/storage/aio/aio.c:pgaio_io_process_completion` 与 `src/backend/storage/aio/method_worker.c:IoWorkerMain` 传的是
`ioh` 指针，且在 I/O 完成的关键路径上），必须提前把回调准备好。

## 9 内核里现存的注入点

在 REL_18_7 这棵树里 grep `INJECTION_POINT` / `INJECTION_POINT_LOAD` /
`INJECTION_POINT_CACHED` / `IS_INJECTION_POINT_ATTACHED`，统计结果：

| 指标 | 数值 | 统计口径 |
| --- | --- | --- |
| 调用点总数 | 56 | `src/backend/` 下的宏调用处 |
| 涉及文件数 | 27 | `src/backend/` 下含调用点的 `.c` 文件 |
| 不同注入点名字数 | 49 | 去掉宏名前缀后的名字去重 |
| `src/test/` 里的引用 | 13 | 集中在 `injection_points` 与 `test_aio` 两个模块 |
| `src/test/regress/` 里的引用 | 0 | 核心回归测试完全不依赖注入点 |

49 个名字里，有几个是同一处的不同分支（比如 `vacuum-index-cleanup-auto` /
`-disabled` / `-enabled` 是同一个 `if/else` 链上的三个名字），
所以实际「埋点位置」比 49 少。

下面这张表挑的是有代表性的十来个，按内核子系统排：

| 注入点名字 | 位置 | 它卡在什么位置 | 典型用途 |
| --- | --- | --- | --- |
| `backend-initialize` | `src/backend/tcop/backend_startup.c:BackendInitialize` | backend 启动流程里，`InitPostgres` 之后 | 测启动早期的初始化顺序 |
| `backend-initialize-v2-error` | 同上 | 紧接上一行，用 `IS_INJECTION_POINT_ATTACHED` 判定 | 构造启动期报错 |
| `init-pre-auth` | `src/backend/utils/init/postinit.c:InitPostgres` | 认证之前的初始化 | 测「未认证时能做什么」 |
| `backend-ssl-startup` | `src/backend/libpq/be-secure.c:secure_open_server` | SSL 握手 | 构造 SSL 失败 |
| `backend-gssapi-startup` | `src/backend/libpq/be-secure-gssapi.c:secure_open_gssapi` | GSSAPI 握手 | 构造 GSSAPI 失败 |
| `bind-portal-created` | `src/backend/tcop/postgres.c:exec_bind_message` | portal 建好、查询内容还没拷进去 | 观察 portal 生命周期 |
| `bind-portal-defined` | 同上 | `PortalDefineQuery` 之后 | 观察已定义的 portal |
| `transaction-end-process-inval` | `src/backend/utils/cache/inval.c:AtEOXact_Inval` | 事务结束处理失效消息时 | 构造失效消息风暴 |
| `commit-before-clog-update` | `src/backend/access/transam/xact.c:RecordTransactionCommit` | COMMIT 记录已落盘、CLOG 还没更新 | 造出「已提交但不可见」的窗口 |
| `transaction-abort-after-clog` | `src/backend/access/transam/xact.c:RecordTransactionAbort` | 回滚路径上 CLOG 更新之后 | 观察回滚后的可见性 |
| `multixact-create-from-members` | `src/backend/access/transam/multixact.c:MultiXactIdCreateFromMembers` | 多成员 multixact 分配前后 | 造 multixact 相关竞争 |
| `checkpoint-before-old-wal-removal` | `src/backend/access/transam/xlog.c:CreateCheckPoint` | checkpoint 删旧 WAL 之前 | 卡住 checkpoint 观察复制槽影响 |
| `create-restart-point` | `src/backend/access/transam/xlog.c:CreateRestartPoint` | 创建 restart point 时 | 测 restart point 行为 |
| `vacuum-index-cleanup-auto` | `src/backend/commands/vacuum.c:vacuum` | VACUUM 判断 index_cleanup 取值时 | 观察 VACUUM 走哪个分支 |
| `vacuum-truncate-auto` | 同上 | VACUUM 判断 truncate 取值时 | 同上 |
| `heap-update-before-pin` | `src/backend/access/heap/heapam.c:heap_update` | UPDATE 钉住元组之前 | 制造行锁竞争窗口 |
| `heap-lock_updated_tuple` | `src/backend/access/heap/heapam.c:heap_lock_updated_tuple` | 加行锁时 | 同上 |
| `inplace-before-pin` | `src/backend/access/index/genam.c:systable_inplace_update_begin` | VACUUM 原地更新钉住元组之前 | 测 VACUUM 与并发的交互 |
| `hash-aggregate-enter-spill-mode` | `src/backend/executor/nodeAgg.c:hash_agg_enter_spill_mode` | 哈希聚合进入落盘模式时 | 构造哈希表溢出 |
| `hash-aggregate-oversize-table` | `src/backend/executor/nodeAgg.c:build_hash_tables` | 哈希表桶数决策处 | 强制构造超大哈希表 |
| `hash-aggregate-spill-1000` | `src/backend/executor/nodeAgg.c:hash_agg_check_limits` | 落盘批次计数到 1000 时 | 测批处理边界 |
| `gin-finish-incomplete-split` | `src/backend/access/gin/ginbtree.c:ginFinishOldSplit` | GIN 索引分裂中途 | 制造 GIN 损坏场景 |
| `hash-finish-incomplete-split` | `src/backend/access/hash/hashpage.c:_hash_finish_split` | 哈希索引分裂中途 | 同上 |
| `reindex-conc-index-built` | `src/backend/commands/indexcmds.c:ReindexRelationConcurrently` | 并发重建索引建完之后 | 测 REINDEX CONCURRENTLY 的窗口 |
| `apply-update-before-open-indices` | `src/backend/replication/logical/worker.c:apply_handle_update_internal` | 逻辑复制 apply 更新前 | 造 apply 与 DDL 的冲突 |
| `autovacuum-worker-start` | `src/backend/postmaster/autovacuum.c:do_autovacuum` | autovacuum worker 起来时 | 观察自动 vacuum 启动时机 |
| `skip-log-running-xacts` | `src/backend/storage/ipc/standby.c:LogStandbySnapshot` | 热备跳过 running-xacts 日志的判定处 | 控制热备日志行为 |
| `slot-timeout-inval` | `src/backend/replication/slot.c:DetermineSlotInvalidationCause` | 复制槽超时失效判定处 | 构造槽失效 |
| `idle-session-timeout` | `src/backend/tcop/postgres.c:ProcessInterrupts` | 会话空闲超时触发处 | 构造超时路径 |

从这张表能看出内核埋点的偏好：**埋点集中在「两方交汇」的边界上**——
提交与可见性、checkpoint 与 WAL 保留、VACUUM 与并发 DML、
并发重建索引与查询、逻辑复制 apply 与本地 DML。
这些位置在正常情况下要么跑得极快、要么几乎跑不到，
想覆盖它们只能靠注入点强行造场景。

## 10 只读这一侧：`debug_print_*`

`debug_print_parse` / `debug_print_plan` / `debug_print_rewritten`
这三个 GUC 的作用是把节点树抄一份到日志。

它们是**普通发行版就有的 GUC**，不是 debug 编译才有的。
定义在 `src/backend/utils/misc/guc_tables.c:ConfigureNamesBool`：

```c
// src/backend/utils/misc/guc_tables.c:1406-1414
	{
		{"debug_print_parse", PGC_USERSET, LOGGING_WHAT,
			gettext_noop("Logs each query's parse tree."),
			NULL
		},
		&Debug_print_parse,
		false,
		NULL, NULL, NULL
	},
```

三个 GUC 的上下文都是 `PGC_USERSET`——**任何用户都能在自己的会话里
打开**。变量声明在 `src/include/utils/guc.h:Debug_print_plan`。

真正打印的地方有三处，都在 `src/backend/tcop/postgres.c`：

```c
// src/backend/tcop/postgres.c:803-805
	if (Debug_print_parse)
		elog_node_display(LOG, "parse tree", query,
						  Debug_pretty_print);
```

```c
// src/backend/tcop/postgres.c:870-872
	if (Debug_print_rewritten)
		elog_node_display(LOG, "rewritten parse tree", querytree_list,
						  Debug_pretty_print);
```

```c
// src/backend/tcop/postgres.c:954-955
	if (Debug_print_plan)
		elog_node_display(LOG, "plan", plan, Debug_pretty_print);
```

三处的位置分别是：

- `pg_rewrite_query()` 入口（`postgres.c:pg_rewrite_query`）——**重写之前**的原始解析树；
- 同一个函数返回前——**重写之后**的查询树；
- `pg_plan_queries()` 里单条语句规划完（`postgres.c:pg_plan_queries`）——计划树。

打印的活儿由 `elog_node_display()` 干，实现在
`src/backend/nodes/print.c:elog_node_display`：

```c
// src/backend/nodes/print.c:67-87
/*
 * elog_node_display
 *	  send pretty-printed contents of Node to postmaster log
 */
void
elog_node_display(int lev, const char *title, const void *obj, bool pretty)
{
	char	   *s;
	char	   *f;

	s = nodeToStringWithLocations(obj);
	if (pretty)
		f = pretty_format_node_dump(s);
	else
		f = format_node_dump(s);
	pfree(s);
	ereport(lev,
			(errmsg_internal("%s:", title),
			 errdetail_internal("%s", f)));
	pfree(f);
}
```

注意 `nodeToStringWithLocations()`：它比普通的 `nodeToString()` 多带
**源码位置信息**（`Location` 字段）。所以打印出来的解析树里，
每个表达式都带着它在源文件里的行号——这对付「这个表达式是谁生成的」
特别有用。

`debug_pretty_print`（`guc_tables.c:ConfigureNamesBool`）控制要不要缩进美化，
默认是 `true`。

### 19 命令行开关 `-d N`

这三个 GUC 还能从命令行打开。`postgres -d N` 走
`set_debug_options()`（`src/backend/tcop/postgres.c:set_debug_options`）：

```c
// src/backend/tcop/postgres.c:3687-3712
set_debug_options(int debug_flag, GucContext context, GucSource source)
{
	if (debug_flag > 0)
	{
		char		debugstr[64];

		sprintf(debugstr, "debug%d", debug_flag);
		SetConfigOption("log_min_messages", debugstr, context, source);
	}
	else
		SetConfigOption("log_min_messages", "notice", context, source);

	if (debug_flag >= 1 && context == PGC_POSTMASTER)
	{
		SetConfigOption("log_connections", "all", context, source);
		SetConfigOption("log_disconnections", "true", context, source);
	}
	if (debug_flag >= 2)
		SetConfigOption("log_statement", "all", context, source);
	if (debug_flag >= 3)
		SetConfigOption("debug_print_parse", "true", context, source);
	if (debug_flag >= 4)
		SetConfigOption("debug_print_plan", "true", context, source);
	if (debug_flag >= 5)
		SetConfigOption("debug_print_rewritten", "true", context, source);
}
```

`-d 3` 开解析树，`-d 4` 再加计划，`-d 5` 再加重写后的树。
调这个函数的地方是 `src/backend/tcop/postgres.c:process_postgres_switches`。

### 20 哪些是 debug 编译才有的

要区分清楚两件事：

- `debug_print_parse` / `debug_print_plan` / `debug_print_rewritten`
  / `debug_pretty_print` —— **正式版就有**，不需要 `--enable-cassert`。
- `debug_copy_parse_plan_trees` —— 这个在
  `src/include/utils/guc.h` 的 `#ifdef DEBUG_NODE_TESTS_ENABLED`
  里面。`DEBUG_NODE_TESTS_ENABLED` 由
  `src/include/pg_config_manual.h:DEBUG_NODE_TESTS_ENABLED` 定义——只有在
  `USE_ASSERT_CHECKING`（也就是 `--enable-cassert`）打开时才自动启用。

所以「`debug_print_*` 只在 debug 编译下有效」这句话是错的。
它真正的代价是**日志量**：每条 SQL 都要序列化整棵树，
在高 QPS 场景下，日志 I/O 本身就会成为负载源。

### 21 别的「抄一份出来」开关

同一个位置上还有一组统计开关，同样是「只读 + 打日志」的路子：

- `log_parser_stats` —— 解析阶段结束时打一次 `ShowUsage("PARSER STATISTICS")`
  （`postgres.c:pg_parse_query`）；
- `log_planner_stats` —— 规划阶段打一次（`postgres.c:pg_plan_query`）；
- `log_statement_stats` —— 整条语句打一次（`postgres.c:exec_simple_query`）。

`ShowUsage()` 的实现就在 `src/backend/tcop/postgres.c:ShowUsage`，
它读的是进程自己的 `getrusage()` 计数——和《性能剖析：把一条慢查询拆到函数一级》讲的
`EXPLAIN ANALYZE` 计时器是两套东西。

## 11 内存上下文观测：不打断地看清内存分布

想搞清楚「这个进程的内存都花在哪儿了」，内核提供了三个入口，
粒度和触发方式各不相同。

### 22 pg_get_backend_memory_contexts()：自己查自己

这是一个集合返回函数（SRF），返回当前 backend 的**全部**内存上下文，
每个上下文一行：名字、标识、类型、层级、路径、总字节数、块数、空闲字节、
空闲块数、已用字节。

实现分成两半：

- `PutMemoryContextsStatsTupleStore()`（`src/backend/utils/adt/mcxtfuncs.c:PutMemoryContextsStatsTupleStore`）
  负责把一个上下文转成一行；
- `pg_get_backend_memory_contexts()`（`src/backend/utils/adt/mcxtfuncs.c:pg_get_backend_memory_contexts`）
  负责遍历整棵树。

遍历是**非递归**的，注释里写明了理由：

```c
// src/backend/utils/adt/mcxtfuncs.c:202-211
	/*
	 * Here we use a non-recursive algorithm to visit all MemoryContexts
	 * starting with TopMemoryContext.  The reason we avoid using a recursive
	 * algorithm is because we want to assign the context_id breadth-first.
	 * I.e. all contexts at level 1 are assigned IDs before contexts at level
	 * 2.  Because contexts closer to TopMemoryContext are less likely to
	 * change, this makes the assigned context_id more stable.  Otherwise, if
	 * the first child of TopMemoryContext obtained an additional grandchild,
	 * the context_id for the second child of TopMemoryContext would change.
	 */
```

非递归遍历的另一个理由是避免深树把 C 栈打爆——内存上下文的深度
在极端情况下可以相当可观。

它对外暴露成一个视图。`src/backend/catalog/system_views.sql:pg_get_backend_memory_contexts`：

```sql
-- src/backend/catalog/system_views.sql:669-675
CREATE VIEW pg_backend_memory_contexts AS
    SELECT * FROM pg_get_backend_memory_contexts();

REVOKE ALL ON pg_backend_memory_contexts FROM PUBLIC;
GRANT SELECT ON pg_backend_memory_contexts TO pg_read_all_stats;
REVOKE EXECUTE ON FUNCTION pg_get_backend_memory_contexts() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pg_get_backend_memory_contexts() TO pg_read_all_stats;
```

也就是说，**普通用户不能直接跑这个函数**，需要 `pg_read_all_stats` 角色。

### 23 pg_log_backend_memory_contexts(pid)：问另一个进程

「自己查自己」不够用——真正吃内存的那个进程，往往正卡在某个问题上，
不方便执行 SQL。这个函数给别的进程发一个信号，让它把内存上下文
打进日志。

```c
// src/backend/utils/adt/mcxtfuncs.c:263-268
Datum
pg_log_backend_memory_contexts(PG_FUNCTION_ARGS)
{
	int			pid = PG_GETARG_INT32(0);
	PGPROC	   *proc;
	ProcNumber	procNumber = INVALID_PROC_NUMBER;
```

```c
// src/backend/utils/adt/mcxtfuncs.c:297-307
	procNumber = GetNumberFromPGProc(proc);
	if (SendProcSignal(pid, PROCSIG_LOG_MEMORY_CONTEXT, procNumber) < 0)
	{
		/* Again, just a warning to allow loops */
		ereport(WARNING,
				(errmsg("could not send signal to process %d: %m", pid)));
		PG_RETURN_BOOL(false);
	}

	PG_RETURN_BOOL(true);
}
```

信号的处理分两跳：

1. `PROCSIG_LOG_MEMORY_CONTEXT` 这个原因码定义在
   `src/include/storage/procsignal.h:PROCSIG_LOG_MEMORY_CONTEXT`；
2. 目标进程在 `CHECK_FOR_INTERRUPTS()` 里检查到它，
   由 `src/backend/storage/ipc/procsignal.c:procsignal_sigusr1_handler` 转给
   `HandleLogMemoryContextInterrupt()`。

```c
// src/backend/storage/ipc/procsignal.c:700-701
	if (CheckProcSignal(PROCSIG_LOG_MEMORY_CONTEXT))
		HandleLogMemoryContextInterrupt();
```

`HandleLogMemoryContextInterrupt()` 在
`src/backend/utils/mmgr/mcxt.c:HandleLogMemoryContextInterrupt` 定义，它只是置一个标志位；
真正干活的是 `ProcessLogMemoryContextInterrupt()`
（`src/backend/utils/mmgr/mcxt.c:ProcessLogMemoryContextInterrupt`），后者做三件事：

- 检查 `LogMemoryContextInProgress`，防止递归（`mcxt.c:ProcessLogMemoryContextInterrupt`）；
- 用 `LOG_SERVER_ONLY` 报一条日志，避免把内容发给客户端；
- 调 `MemoryContextStatsDetail(TopMemoryContext, 100, 100, false)`。

最后那个 `100, 100` 是**深度限制和每个父节点的子节点数上限**。
理由写在 `mcxt.c:ProcessLogMemoryContextInterrupt`：

```c
// src/backend/utils/mmgr/mcxt.c:1324-1335
		/*
		 * When a backend process is consuming huge memory, logging all its
		 * memory contexts might overrun available disk space. To prevent
		 * this, we limit the depth of the hierarchy, as well as the number of
		 * child contexts to log per parent to 100.
		 *
		 * As with MemoryContextStats(), we suppose that practical cases where
		 * the dump gets long will typically be huge numbers of siblings under
		 * the same parent context; while the additional debugging value from
		 * seeing details about individual siblings beyond 100 will not be
		 * large.
		 */
```

这个函数是**超级用户专属**。理由写在 `mcxtfuncs.c`：
允许任何用户无限制地触发，会造成日志洪水，构成拒绝服务。

### 24 MemoryContextStats()：C 层的直接转储

`MemoryContextStats(context)` 在 `src/backend/utils/mmgr/mcxt.c:MemoryContextStats`：

```c
// src/backend/utils/mmgr/mcxt.c:819-824
void
MemoryContextStats(MemoryContext context)
{
	/* Hard-wired limits are usually good enough */
	MemoryContextStatsDetail(context, 100, 100, true);
}
```

最后一个参数 `true` 表示「打到 stderr 而不是走 ereport」。
所以这三个入口其实是同一个实现的三种触发方式：

| 入口 | 触发方式 | 输出去处 | 权限要求 |
| --- | --- | --- | --- |
| `pg_get_backend_memory_contexts()` | 在目标进程里执行 SQL | 返回结果集 | `pg_read_all_stats` |
| `pg_log_backend_memory_contexts(pid)` | 信号 → `CHECK_FOR_INTERRUPTS()` | 服务端日志 | 超级用户 |
| `MemoryContextStats(ctx)` | C 代码里直接调 | stderr | 无（C 层） |

### 25 内存分配失败时自动转储

还有一条自动路径：内存分配失败时，内核会先把内存上下文树打出来，
再报 OOM。`src/backend/utils/mmgr/mcxt.c:MemoryContextAllocationFailure`：

```c
// src/backend/utils/mmgr/mcxt.c:1156-1170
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

这是排查「某个操作把内存吃光了」的第一手证据：转储里通常能直接看出
是哪个上下文在膨胀。

## 12 与性能剖析的分工：先打断看状态，再采样看耗时

这一节把本章和《性能剖析：把一条慢查询拆到函数一级》接起来。

《性能剖析：把一条慢查询拆到函数一级》（[性能剖析](../../L19-perf/learning-path/22-performance-profiling.md)）
讲的是**怎么量时间**：EXPLAIN ANALYZE 的逐节点计时、等待事件的
classId 编码、LWLock 与 pg_locks 的粒度差、perf/strace/gdb 的落点。
本章讲的是**怎么在时间轴上挑一个点停下来，把那个点的状态看清楚**。

两者不是替代关系，而是**取证的两个阶段**：

| 阶段 | 手段 | 拿到什么 | 会失真吗 |
| --- | --- | --- | --- |
| 定位「哪一段可疑」 | 等待事件、EXPLAIN 的节点耗时 | 一个区间 | 不太会（instrument 有固定开销） |
| 定点「这段里发生了什么」 | 注入点 + `debug_print_*` | 一个瞬间的完整状态 | **会**——注入点改变了控制流 |

关键在于**失真发生在哪一层**。

`debug_print_*` 这一侧基本不失真：它只做一次序列化然后 `elog`，
控制流不变，测出来的耗时仍然代表被观测的行为。
唯一的代价是日志 I/O，在低 QPS 的排查场景里可以忽略。

注入点这一侧会失真，而且失真是**结构性的**：

1. **被观测的路径变了**。`INJECTION_POINT` 展开成一次哈希查找加一次
   可能的 `dlopen`。在热路径上（每行元组、每个 buffer），
   这点开销不算小。
2. **行为本身被改了**。像 `hash-aggregate-oversize-table` 那样，
   挂上之后内核会走一条**平时不会走的分支**。此时测出来的耗时
   描述的是「注入状态下的行为」，不是「生产行为」。
3. **必须重新编译**。`--enable-injection-points` 不是运行时开关，
   是构建期开关。生产二进制里根本没有这些钩子。

所以实践中的分工是：

- 想知道「**快慢**」→ 用《性能剖析：把一条慢查询拆到函数一级》的手段。注入点在这个问题上是错的工具：
  它既不给你时间，也不给你能代表生产的执行路径。
- 想知道「**这一步到底发生了什么**」→ 用注入点或 `debug_print_*`。
  这类问题的典型形态是「并发下偶发」「只有特定配置才出现」
  「出错时状态是乱的」，而这些恰恰是纯采样手段最难覆盖的。

一个实用的顺序：

```mermaid
flowchart LR
    A["现象：慢 / 挂住 / 结果不对"] --> B["第 1 步：SQL 层<br/>EXPLAIN (ANALYZE, BUFFERS)"]
    B --> C{"慢在哪个节点?"}
    C -->|"读块多"| D["查缓冲池命中率<br/>pg_stat_io"]
    C -->|"等待多"| E["查 pg_stat_activity<br/>wait_event_type"]
    C -->|"看不出所以然"| F["第 2 步：只读快照<br/>debug_print_plan<br/>pg_backend_memory_contexts"]
    F --> G{"快照能解释吗?"}
    G -->|"能"| H["结论"]
    G -->|"不能"| I["第 3 步：定点打断<br/>注入点 / gdb"]
    I --> J["构造出那个状态<br/>看清中间数据"]
    J --> H

    style A fill:#f3f4f6,stroke:#6b7280,color:#000
    style B fill:#dbeafe,stroke:#1d4ed8,color:#000
    style F fill:#dbeafe,stroke:#1d4ed8,color:#000
    style I fill:#fef9c3,stroke:#a16207,color:#000
    style H fill:#dcfce7,stroke:#16a34a,color:#000
```

注意第 3 步的位置：**它在最后**。因为前两步都不改变被观测对象，
结论可以外推；第 3 步的结论只能用来解释「那个被构造出来的状态」，
不能直接当成生产现象的原因。

## 13 坑点速查表

| 现象 | 根因 | 定位点 | 处理方向 |
| --- | --- | --- | --- |
| 挂了注入点，代码完全没反应 | 构建时没开 `--enable-injection-points` | `configure.ac`、`injection_point.h:INJECTION_POINT_LOAD` | 重新编译 |
| `INJECTION_POINT` 宏在二进制里消失了 | 未开宏时展开成 `((void) name)` | 同上 | 这是设计如此，不是 bug |
| 名字写错，注入点静默不触发 | `InjectionPointRun` 拿到 NULL 就直接返回，不报错 | `injection_point.c:InjectionPointRun` | 先用 `IS_INJECTION_POINT_ATTACHED` 验一次 |
| 名字拼错但 attach 成功 | 名字空间是自由的，拼错不会报错 | `injection_point.c:InjectionPointAttach` | 挂完立刻验证命中 |
| 挂载时报 `already defined` | 集群级全局名字空间，重名冲突 | 同上 | 换前缀，或先 detach |
| 挂载报 `too many injection points` | 共享内存只有 128 个槽位 | `injection_point.c:MAX_INJECTION_POINTS`、`InjectionPointAttach` | 清理不再用的注入点 |
| 首次命中报 `could not find library` | 库文件不在 `pkglib_path` 下 | `injection_point.c:injection_point_cache_load` | 确认 `shared_preload_libraries` 与安装路径 |
| 首次命中报 `could not find function` | 库在，但里面没有那个符号 | 同上 | 确认符号导出（`PGDLLEXPORT`） |
| 关键段里注入点不触发 | `INJECTION_POINT` 在关键段会分配内存 | `InjectionPointRun`、`injection_point.c:injection_point_cache_add` | 改用 `INJECTION_POINT_CACHED`，并提前 `LOAD` |
| `INJECTION_POINT_CACHED` 永远静默 | 本地缓存里没有，得先 `LOAD` | `injection_point.c:InjectionPointCached` | 关键段前调 `INJECTION_POINT_LOAD` |
| 挂上了但别的 backend 不触发 | 回调的 PID 条件不匹配 | `injection_points.c:injection_points_set_local` | 确认调用过 `injection_points_set_local()` |
| 别的 backend 也触发了 | 注入点是集群级的 | `injection_point.c:InjectionPointShmemInit` | 用 `set_local()` 限定到本进程 |
| `wait` 报 `could not find free slot` | 等待槽位只有 8 个 | `injection_points.c:INJ_MAX_WAIT`、`injection_points.c:injection_wait` | 减少并发等待的注入点 |
| `wakeup` 报 `could not find injection point` | 名字没在等待槽位里 | `injection_points.c:injection_points_wakeup` | 先确认对方进了 wait |
| 进程退出后注入点还在 | 非 local 挂载不会自动清理 | `injection_points.c:injection_points_cleanup` | 显式 detach，或改用 `set_local()` |
| 注入点改变执行路径，性能数据失真 | 挂上之后内核走了不同的分支 | `nodeAgg.c:build_hash_tables` | 性能测量不要带注入点 |
| 测并发时另一个会话被误伤 | 注入点是集群级的 | `InjectionPointAttach` | `set_local()` + `before_shmem_exit` 清理 |
| `debug_print_parse` 开关没效果 | 忘了它要 `PGC_USERSET` 级别或被 reset | `guc_tables.c:ConfigureNamesBool` | `SET debug_print_parse = on` |
| `debug_print_*` 打出来的树没有位置 | 打印走的是 `nodeToStringWithLocations` | `print.c` | 检查 `debug_pretty_print` 与输出版本 |
| 找不到 `debug_print_utility` | REL_18_7 没有这个 GUC | `ConfigureNamesBool` | 通用语句用 `log_statement` |
| 找不到 `pg_log_memory_contexts()` | 这个函数名不存在 | `pg_proc.dat` | 用 `pg_log_backend_memory_contexts(pid)` |
| 找不到 `pg_log_backend_memory_contexts` 在 pgstatfuncs.c | 它在 `mcxtfuncs.c` 里 | `mcxtfuncs.c:pg_log_backend_memory_contexts` | 路径是 `src/backend/utils/adt/mcxtfuncs.c` |
| `pg_backend_memory_contexts` 视图查不到 | 需要 `pg_read_all_stats` 角色 | `system_views.sql` | 授权或换超级用户 |
| 内存上下文日志里只有前 100 个子节点 | 转储有深度与宽度上限 | `mcxt.c:ProcessLogMemoryContextInterrupt` | 用 `MemoryContextStatsDetail` 自己控制参数 |
| 内存上下文日志把磁盘写满了 | 同上，限制就是为了防这个 | 同上 | 先确认没有失控的上下文 |
| `pg_stat_activity` 里看不到注入点等待 | 自定义等待事件名不常规 | `injection_wait` | 按注入点名字找 |

## 14 常见误区

**误区一：「注入点就是个 `if (debug) elog(...)`」。**
不是。注入点的回调是从**共享库里动态加载**的任意 C 函数，
由 `load_external_function()` 在运行时 `dlopen` 进来
（`injection_point.c:injection_point_cache_load`）。这意味着回调可以做任何事——
执行 SQL、抛错、挂住、甚至改内核状态。

**误区二：「`InjectionPointAllocate` 返回 NULL 就该跳过」。**
REL_18_7 里没有 `InjectionPointAllocate` 这个函数。
这一版的 API 是 `InjectionPointAttach` / `InjectionPointDetach`，
挂载失败会 `elog(ERROR)`，不会返回 NULL。
真正会「拿到 NULL 然后什么都不做」的是**读**路径：
`InjectionPointRun` 查不到名字就静默返回（`injection_point.c:InjectionPointRun`）。

**误区三：「`INJECTION_POINT` 和 `INJECTION_POINT_CACHED` 是一回事」。**
差别在**能不能分配内存**。`RUN` 可能建哈希表、可能 `dlopen`；
`CACHED` 只查本地哈希表。在关键段里只有 `CACHED` 是合法的。
内核里 `commit-before-clog-update` 的两处用法就是标准范式
（`RecordTransactionCommit()` + `xact.c:RecordTransactionCommit`）。

**误区四：「注入点只在我这个会话里有效」。**
共享内存挂载是集群级的。除非用了
`injection_points_set_local()`（`injection_points.c:injection_points_set_local`），
否则任何 backend 走到那段代码都会触发你的回调。

**误区五：「`IS_INJECTION_POINT_ATTACHED` 和 `INJECTION_POINT_CACHED` 差不多」。**
前者回答「挂没挂」，后者是「执行回调」。
`IS_INJECTION_POINT_ATTACHED` 内部也走 `InjectionPointCacheRefresh`，
所以它**会分配内存**（`injection_point.c:IsInjectionPointAttached`），
不能放在关键段里——关键段里只能用 `IS` 之外的东西做判断，
或者把判断提前到关键段之前。

**误区六：「触发次数可以用 GUC 控制」。**
内核里没有这样的 GUC。触发次数 = 代码路径经过次数 × 回调行为。
模块的 `injection_points.stats` GUC（`injection_points.c:_PG_init`）
控制的是**统计开关**，不是触发开关。

**误区七：「`debug_print_*` 是 debug 编译才有的」。**
不是。它们的上下文是 `PGC_USERSET`，正式发行版就能开
（`ConfigureNamesBool`、`ConfigureNamesBool`、`guc_tables.c:ConfigureNamesBool`）。
需要 `--enable-cassert` 的只有 `debug_copy_parse_plan_trees`
这一组（`guc.h`、`pg_config_manual.h:DEBUG_NODE_TESTS_ENABLED`）。

**误区八：「内存上下文转储能看清一切」。**
它有硬上限：深度 100、每个父节点 100 个子节点
（`mcxt.c:MemoryContextStats`、`mcxt.c:ProcessLogMemoryContextInterrupt`）。
在一个有上万个兄弟上下文的进程里，转储会漏掉大半。

**误区九：「用注入点测出来的性能可以代表生产」。**
不能。注入点改变了控制流，`nodeAgg.c:build_hash_tables` 那种用法甚至会
改变内核走哪条分支。带注入点的耗时数据只能用于**对比**
（有注入点 vs 无注入点的行为差异），不能当作生产基线。

**误区十：「`src/test/regress/` 里也有注入点测试」。**
没有。REL_18_7 的核心回归测试完全不依赖注入点，
用到注入点的都在 `src/test/modules/injection_points/` 和
`src/test/modules/test_aio/` 里。

## 15 反模式

- **在生产构建上开 `USE_INJECTION_POINTS`**。它多占约 169 KB 共享内存，
  在每个热路径上加一次哈希查找，而且**改变了源码的控制流形状**
  （`vacuum.c:vacuum_rel` 那类 `#ifdef` 整段消失或出现）。
  它的定位是测试设施，不是生产开关。
- **把注入点当 profiling 手段**。它回答不了「慢在哪」，
  只能回答「在这里强行做 X 会怎样」。要量时间用《性能剖析：把一条慢查询拆到函数一级》的手段。
- **用注入点测性能数字**。见误区九。
- **不用 `set_local()` 就挂集群级注入点**。并发测试之间会互相触发，
  表现为「测试偶发失败」且极难定位。
- **挂上之后不 detach**。非 local 挂载会一直留在共享内存里，
  直到 postmaster 重启。测试跑久了会撞上 128 槽的上限。
- **在关键段里用 `INJECTION_POINT`**。会分配内存，可能直接崩。
  先 `LOAD` 后 `CACHED`。
- **在热路径上开 `debug_print_plan`**。每个计划节点都要序列化，
  日志 I/O 会成为负载源。排查完记得关掉。
- **只盯着 `INJECTION_POINT` 忘了 `INJECTION_POINT_LOAD` 的存在**。
  需要在关键段里用的点，光写 `CACHED` 不会触发。
- **照抄别处的 API 名字**。`InjectionPointRegister`、
  `InjectionPointAllocate`、`InjectionPointTrigger`、
  `InjectionPointSetFlag`、`InjectionPointUnregister`、
  `INJECTION_POINT_IF_NOT_NULL`、GUC `injection_points`——
  这些在 REL_18_7 里全都不存在。写文章、做笔记、抄代码之前先 grep 一遍。
- **用 `pg_log_backend_memory_contexts()` 代替 `gdb` 查栈**。
  它给出的是内存分布，不是调用栈。要栈得用 `gdb` 或 `backtrace_functions`。

## 16 源码引用索引

| 主题 | 文件:行 | 说明 |
| --- | --- | --- |
| 宏定义 | `src/include/utils/injection_point.h:INJECTION_POINT_LOAD` | 四个宏的两套展开 |
| 回调函数类型 | `src/include/utils/injection_point.h:InjectionPointCallback` | `InjectionPointCallback` |
| 槽位结构 | `src/backend/utils/misc/injection_point.c:InjectionPointEntry` | `InjectionPointEntry` |
| generation 协议说明 | 同上 | 读写两侧的规则 |
| 数组上限 | `src/backend/utils/misc/injection_point.c:MAX_INJECTION_POINTS` | `MAX_INJECTION_POINTS 128` |
| 控制结构 | `src/backend/utils/misc/injection_point.c:InjectionPointsCtl` | `InjectionPointsCtl` |
| 字段尺寸宏 | `src/backend/utils/misc/injection_point.c:INJ_NAME_MAXLEN` | 名字/库/函数/私有数据上限 |
| 共享内存大小 | `src/backend/utils/misc/injection_point.c:InjectionPointShmemSize` | `InjectionPointShmemSize` |
| 共享内存初始化 | `src/backend/utils/misc/injection_point.c:InjectionPointShmemInit` | `InjectionPointShmemInit` |
| 共享内存并入总账 | `src/backend/storage/ipc/ipci.c:CalculateShmemSize` | `CreateShmemIntervals` 一侧 |
| 共享内存初始化调用点 | `src/backend/storage/ipc/ipci.c:CreateOrAttachShmemStructs` | postmaster 启动路径 |
| 挂载 | `src/backend/utils/misc/injection_point.c:InjectionPointAttach` | `InjectionPointAttach` |
| 重名检查 | 同上 | `already defined` |
| 槽位耗尽检查 | 同上 | `too many injection points` |
| 写屏障与 generation | 同上 | 写侧协议 |
| 卸载 | `src/backend/utils/misc/injection_point.c:InjectionPointDetach` | `InjectionPointDetach` |
| 卸载使槽位失效 | 同上 | generation 加一 |
| 缓存刷新 | `src/backend/utils/misc/injection_point.c:InjectionPointCacheRefresh` | `InjectionPointCacheRefresh` |
| 缓存命中判定 | 同上 | generation 比对 |
| 二次 generation 校验 | 同上 | 并发回收的检测 |
| 动态加载回调 | `src/backend/utils/misc/injection_point.c:injection_point_cache_load` | `injection_point_cache_load` |
| 库路径检查 | 同上 | `could not find library` |
| 符号查找失败 | 同上 | `could not find function` |
| 缓存哈希表创建 | `src/backend/utils/misc/injection_point.c:injection_point_cache_add` | 关键段里禁止的那次分配 |
| 预载 | `src/backend/utils/misc/injection_point.c:InjectionPointLoad` | `InjectionPointLoad` |
| 触发 | `src/backend/utils/misc/injection_point.c:InjectionPointRun` | `InjectionPointRun` |
| 静默跳过 | 同上 | 名字不存在时 |
| 缓存触发 | `src/backend/utils/misc/injection_point.c:InjectionPointCached` | `InjectionPointCached` |
| 挂没挂判定 | `src/backend/utils/misc/injection_point.c:IsInjectionPointAttached` | `IsInjectionPointAttached` |
| LWLock 定义 | `src/include/storage/lwlocklist.h` | `PG_LWLOCK(51, InjectionPoint)` |
| 编译开关 | `configure.ac` | `--enable-injection-points` |
| 开关模板 | `src/include/pg_config.h.in` | `USE_INJECTION_POINTS` |
| 提交前预载 | `src/backend/access/transam/xact.c:RecordTransactionCommit` | `INJECTION_POINT_LOAD` |
| 提交后触发 | 同上 | `INJECTION_POINT_CACHED` |
| multixact 预载 | `src/backend/access/transam/multixact.c:MultiXactIdCreateFromMembers` | 关键段前 |
| multixact 触发 | 同上 | 关键段内 |
| 哈希聚合判定 | `src/backend/executor/nodeAgg.c:build_hash_tables` | `IS` + `CACHED` 配对 |
| VACUUM 三分支 | `src/backend/commands/vacuum.c:vacuum_rel` | `#ifdef` 包住的一整段 |
| VACUUM truncate 分支 | 同上 | 同上 |
| 测试模块主体 | `src/test/modules/injection_points/injection_points.c:INJ_MAX_WAIT` | 门面与回调 |
| attach 动作分发 | `src/test/modules/injection_points/injection_points.c:injection_points_attach` | error/notice/wait |
| error 回调 | `src/test/modules/injection_points/injection_points.c:injection_error` | 抛错终止 |
| notice 回调 | `src/test/modules/injection_points/injection_points.c:injection_notice` | 发 NOTICE |
| wait 回调 | `src/test/modules/injection_points/injection_points.c:injection_wait` | 条件变量等待 |
| 等待槽位上限 | `INJ_MAX_WAIT` | `INJ_MAX_WAIT 8` |
| 自定义等待事件 | `injection_wait` | `WaitEventInjectionPointNew` |
| attach 的 SQL 实现 | `injection_points_attach` | 挂载 + PID 条件 |
| run 的 SQL 实现 | `src/test/modules/injection_points/injection_points.c:injection_points_run` | 触发一次 |
| set_local | `src/test/modules/injection_points/injection_points.c:injection_points_set_local` | 限定到本进程 |
| 退出清理 | `src/test/modules/injection_points/injection_points.c:injection_points_cleanup` | `before_shmem_exit` |
| 条件类型 | `src/test/modules/injection_points/injection_points.h:InjectionPointCondition` | `InjectionPointCondition` |
| SQL 定义 | `src/test/modules/injection_points/injection_points--1.0.sql:injection_points_attach` | 八个 SQL 函数 |
| 回归测试清单 | `src/test/modules/injection_points/Makefile:REGRESS` | `REGRESS` 五项 |
| 隔离测试清单 | `src/test/modules/injection_points/Makefile:ISOLATION` | `ISOLATION` 九项 |
| installcheck 禁用 | `src/test/modules/injection_points/Makefile:NO_INSTALLCHECK` | `NO_INSTALLCHECK` |
| VACUUM 注入点测试 | `src/test/modules/injection_points/sql/vacuum.sql:injection_points` | 六个点全挂 |
| 基础隔离测试 | `src/test/modules/injection_points/specs/basic.spec` | wait/wakeup/detach 排列 |
| TAP 测试 | `src/test/modules/injection_points/t/001_stats.pl` | 构建开关检查 |
| test_aio 挂载 | `src/test/modules/test_aio/test_aio.c:test_aio_shmem_startup` | Attach + Load 范式 |
| debug 打印 GUC | `src/backend/utils/misc/guc_tables.c:ConfigureNamesBool` | 三个 GUC + pretty |
| 变量声明 | `src/include/utils/guc.h:Debug_print_plan` | `Debug_print_*` |
| 解析树打印 | `src/backend/tcop/postgres.c:pg_rewrite_query` | `Debug_print_parse` |
| 重写后打印 | 同上 | `Debug_print_rewritten` |
| 计划树打印 | `src/backend/tcop/postgres.c:pg_plan_query` | `Debug_print_plan` |
| `-d N` 映射 | `src/backend/tcop/postgres.c:set_debug_options` | `set_debug_options` |
| `-d` 解析 | `src/backend/tcop/postgres.c:process_postgres_switches` | 命令行入口 |
| 节点序列化 | `src/backend/nodes/print.c:elog_node_display` | `elog_node_display` |
| 统计开关打印 | `src/backend/tcop/postgres.c:ShowUsage` | `ShowUsage` |
| debug-only 那组 GUC | `src/include/pg_config_manual.h:DEBUG_NODE_TESTS_ENABLED` | `DEBUG_NODE_TESTS_ENABLED` |
| 内存上下文查询 | `src/backend/utils/adt/mcxtfuncs.c:pg_get_backend_memory_contexts` | `pg_get_backend_memory_contexts` |
| 非递归遍历的理由 | 同上 | 稳定 context_id |
| 单上下文转储 | `src/backend/utils/adt/mcxtfuncs.c:PutMemoryContextsStatsTupleStore` | `PutMemoryContextsStatsTupleStore` |
| 跨进程转储 | `src/backend/utils/adt/mcxtfuncs.c:pg_log_backend_memory_contexts` | `pg_log_backend_memory_contexts` |
| 信号原因码 | `src/include/storage/procsignal.h:PROCSIG_LOG_MEMORY_CONTEXT` | `PROCSIG_LOG_MEMORY_CONTEXT` |
| 信号检查 | `src/backend/storage/ipc/procsignal.c:procsignal_sigusr1_handler` | `CheckProcSignal` |
| 中断处理入口 | `src/backend/utils/mmgr/mcxt.c:HandleLogMemoryContextInterrupt` | `HandleLogMemoryContextInterrupt` |
| 实际转储 | `src/backend/utils/mmgr/mcxt.c:ProcessLogMemoryContextInterrupt` | `ProcessLogMemoryContextInterrupt` |
| 转储上限 | 同上 | 深度与宽度限制 |
| C 层转储 | `src/backend/utils/mmgr/mcxt.c:MemoryContextStats` | `MemoryContextStats` |
| OOM 自动转储 | `src/backend/utils/mmgr/mcxt.c:MemoryContextAllocationFailure` | `MemoryContextAllocationFailure` |
| 视图定义 | `src/backend/catalog/system_views.sql` | `pg_backend_memory_contexts` |
| 函数目录项 | `src/include/catalog/pg_proc.dat` | 两个内存上下文函数 |

## 17 核心机制总结

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| 注入点挂在哪 | 共享内存里的 128 槽定长数组 | `injection_point.c:MAX_INJECTION_POINTS` |
| 槽位里存什么 | generation + 名字 + 库名 + 函数名 + 1KB 私有数据 | `injection_point.c:InjectionPointEntry` |
| 名字空间是什么 | 集群级全局，重名报错 | `injection_point.c:InjectionPointAttach` |
| 一个名字触发几次 | 代码路径经过几次就是几次；回调自己决定后续 | `injection_point.c:InjectionPointRun` |
| 触发范围 | 集群级，所有 backend 都触发 | `injection_point.c:InjectionPointShmemInit` |
| 怎么只在本进程触发 | `injection_points_set_local()` + PID 条件 | `injection_points.c:injection_points_set_local`、`injection_points.c:injection_point_allowed` |
| 怎么无锁读 | generation 奇偶 + 读两次校验 + 写屏障 | `InjectionPointEntry`、`InjectionPointAttach` |
| `RUN` 与 `CACHED` 的差别 | 前者会分配内存，后者只查缓存 | `InjectionPointRun`、`injection_point.c:InjectionPointCached` |
| 关键段怎么用 | 段前 `LOAD`，段内 `CACHED` | `xact.c:RecordTransactionCommit` |
| 回调从哪来 | 运行时 `dlopen` 共享库找符号 | `injection_point.c:injection_point_cache_load` |
| 库或符号找不到 | `elog(ERROR)`，在首次命中时炸 | 同上 |
| 名字写错会怎样 | 静默跳过，不报错 | `InjectionPointRun` |
| 编译开关 | `--enable-injection-points` → `USE_INJECTION_POINTS` | `configure.ac` |
| 没开开关时宏展开 | `((void) name)`，连调用都没有 | `injection_point.h:INJECTION_POINT_LOAD` |
| 内核里有多少个 | 56 处调用点、49 个名字、27 个文件 | `src/backend/` 全树 grep |
| 核心回归测试用注入点吗 | 不用，全在模块自己的目录里 | `src/test/modules/injection_points/` |
| 解析树怎么打出来 | `debug_print_parse` → `elog_node_display` | `postgres.c:pg_rewrite_query`、`print.c` |
| `debug_print_*` 要 debug 编译吗 | 不要，`PGC_USERSET` 正式版就有 | `guc_tables.c:ConfigureNamesBool` |
| 哪些要 debug 编译 | `debug_copy_parse_plan_trees` 等 | `guc.h`、`pg_config_manual.h:DEBUG_NODE_TESTS_ENABLED` |
| 怎么看别的进程的内存 | 信号 → `CHECK_FOR_INTERRUPTS` → 转储 | `mcxtfuncs.c:pg_log_backend_memory_contexts`、`procsignal.c:procsignal_sigusr1_handler` |
| 转储有多少上限 | 深度 100、每父 100 子 | `mcxt.c:MemoryContextStats`、`mcxt.c:ProcessLogMemoryContextInterrupt` |
| OOM 时会留下什么 | 先转储内存上下文，再报 OOM | `mcxt.c:MemoryContextAllocationFailure` |
| 和 profiling 怎么分工 | 打断看状态 vs 采样看耗时；后者才用来量时间 | 见 12 |

## 18 同系列前后文

- 上一篇：[列存与 cstore_fdw](../../L18-foreign/learning-path/14-column-store.md)
  —— 列存讲完，看怎么在运行时主动打断代码、观察内部状态。
- 下一篇：[性能剖析：把一条慢查询拆到函数一级](../../L19-perf/learning-path/22-performance-profiling.md)
  —— 定点打断看状态讲完，看采样看耗时的那一半。
- 延伸：[Injection Point 完整指南](../postgresql-injection-points/index.md)
  —— API 的整体用法与共享内存细节。
- 延伸：[Injection Point 与测试框架集成](../postgresql-injection-points-test-framework/index.md)
  —— regress / isolation / TAP 三套框架的接线细节。
- 延伸：[用注入点测试不可达代码路径](../postgresql-injection-points-test-unreachable/index.md)
  —— 怎么改造内核代码，让防御性分支变得可达。
- 延伸：[扩展机制](../../L17-extensions/learning-path/21-extension-mechanism.md)
  —— 注入点的回调本身就是一段扩展代码，它怎么加载、怎么导出符号。
- 延伸：[优化器：从 Query 到 Plan](../../L11-optimizer/learning-path/18-optimizer-cost-model.md)
  —— `debug_print_plan` 打出来的那棵树是怎么生成的。
- 延伸：[查询执行全景](../../L10-executor/learning-path/03-query-pipeline.md)
  —— 注入点密集分布的执行器阶段。

## 19 参考资料

- 源码树：REL_18_7（`/work/ai/cwork/postgres-rel18_7`），
  关键文件：
  - `src/backend/utils/misc/injection_point.c`（机制实现）
  - `src/include/utils/injection_point.h`（宏与 API 声明）
  - `src/test/modules/injection_points/`（测试模块与用法样例）
  - `src/backend/tcop/postgres.c`（`debug_print_*` 的使用点）
  - `src/backend/utils/adt/mcxtfuncs.c`（内存上下文观测）
  - `src/backend/utils/mmgr/mcxt.c`（转储实现）
- PostgreSQL 官方文档：
  [Server Configuration](https://www.postgresql.org/docs/18/runtime-config.html)、
  [Monitoring Statistics](https://www.postgresql.org/docs/18/monitoring-stats.html)、
  [pg_backend_memory_contexts](https://www.postgresql.org/docs/18/view-pg-backend-memory-contexts.html)、
  [EXPLAIN](https://www.postgresql.org/docs/18/sql-explain.html)
- 构建选项：`./configure --enable-injection-points`，或用 meson 的
  `-Dinjection_points=true`。对应的构建判断在
  `src/test/modules/injection_points/Makefile` 的 `enable_injection_points` 变量。
- 想确认某个符号在这一版里存在，最快的办法是直接 grep 源码树：
  `grep -rn "InjectionPointAllocate" src/` 这种命令，
  比翻文档可靠——文档描述的是某个版本的行为，
  源码树是这一版的事实。

