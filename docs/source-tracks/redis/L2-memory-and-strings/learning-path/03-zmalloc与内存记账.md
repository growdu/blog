---
description: "Redis 不直接用 malloc：zmalloc 用 PREFIX_SIZE 手写内存头记住每块分配的真实大小，用 per-thread slot 累加出 used_memory，OOM 交给统一 handler。"
---

# zmalloc：Redis 怎么记自己的内存

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 从 zmalloc 的三个真实需求出发，逐行读懂 PREFIX_SIZE 手写内存头、HAVE_MALLOC_SIZE 的四套宏、per-thread slot 记账，以及 used_memory / used_memory_rss / used_memory_dataset 三个数字的确切算法。 | 2026-12-03 |

> 引言：
>
> 1. 读完这篇你能回答：**Redis 为什么不直接调 `malloc`？** `zmalloc` 多做了哪三件事？
> 2. **`PREFIX_SIZE` 是什么？** 没有 `malloc_usable_size()` 的时候，Redis 怎么知道一块内存有多大？
> 3. **`used_memory` 是怎么算出来的？** 为什么它是「每个线程一个槽位」而不是一把全局锁？
> 4. **`used_memory`、`used_memory_rss`、`used_memory_dataset` 三个数字分别怎么算出来的？**
> 5. **Redis 遇到 OOM 会干什么？** 为什么它宁可整个进程挂掉，也不肯写坏数据？
>
> 本文不讨论：字符串在内存里长什么样（那是同合集 04 章《sds：为什么 Redis 不用 `char*`》的内容），
> 也不讨论 `maxmemory` 与淘汰策略。这里只讲一件事：**Redis 的内存账本是怎么记的**。
>
> 本文所有行号基于 `/work/ai/cwork/redis`，分支 `unstable`，
> `git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55f`，
> 核对时间：2026-12-04。
>
> **版本号为什么是 `255.255.255`**：`src/version.h:REDIS_VERSION` 是 unstable 分支的占位符，
> 真实发布号在切稳定分支时人工改写。认准 `git describe --tags` 的结果，
> 别拿 `INFO` 里的 `redis_version` 当版本。

## 3.1 为什么 Redis 不直接用 malloc

这一节回答：Redis 明明有 `malloc`，为什么还要自己包一层 `zmalloc`？

不是「封装癖」，是三个具体需求逼出来的：

| 需求 | 直接用 malloc 会怎样 | zmalloc 的解法 | 代码位置 |
| --- | --- | --- | --- |
| **OOM 被统一接管** | `malloc` 失败返回 `NULL`，几百个分配点不可能各自处理一遍 | 失败时统一走函数指针 `zmalloc_oom_handler` | `src/zmalloc.c:zmalloc_oom_handler` |
| **每个线程都能记账** | Redis 是多线程的，一个全局计数器意味着每次分配都抢一把锁 | 每个线程一个 slot，各写各的，读时才求和 | `src/zmalloc.c:used_memory` |
| **知道分配器实际占了多少** | 标准 C 的 `malloc` 不告诉你块的大小，但账本要跟 RSS 对得上 | 能问就问，不能问就自己塞一个头 | `src/zmalloc.c:PREFIX_SIZE` |

第三个需求是这一章的主角：`malloc(100)` 实际可能占 112 字节（jemalloc 的 size class）。
Redis 的账本必须记**分配器真正占下的字节数**，否则 `INFO memory` 里的 `used_memory`
和 `used_memory_rss` 之间会差出一个无法解释的窟窿。

分工很干净：`src/zmalloc.h` 负责「选谁当分配器」（jemalloc / tcmalloc / macOS / libc）以及由此
决定 `HAVE_MALLOC_SIZE` 是否成立（`src/zmalloc.h:HAVE_MALLOC_SIZE`）；`src/zmalloc.c` 负责「怎么分配、
怎么记账、OOM 了怎么办」。

## 3.2 一层薄包装：zmalloc / ztrymalloc 与它们的 try 版本

这一节回答：`zmalloc` 和 `ztrymalloc` 差在哪？

差一行：**失败时是返回 `NULL`，还是直接触发 OOM handler**。

```c
// src/zmalloc.c:283-294
/* Allocate memory or panic */
void *zmalloc(size_t size) {
    void *ptr = ztrymalloc_usable_internal(size, NULL);
    if (!ptr) zmalloc_oom_handler(size);
    return ptr;
}

/* Try allocating memory, and return NULL if failed. */
void *ztrymalloc(size_t size) {
    void *ptr = ztrymalloc_usable_internal(size, NULL);
    return ptr;
}
```

`zmalloc` 简单到有点可笑：调一次内部函数，失败就调 handler。真正干活的是
`ztrymalloc_usable_internal`（下一节讲）。`ztrymalloc` 存在的意义是
**让调用方自己决定失败怎么办** —— 比如复制积压缓冲区要扩容，扩不出来就退回去、
报错给客户端，而不是把整个 Redis 干掉。`zrealloc` 是同一套模式：

```c
// src/zmalloc.c:544-555
/* Reallocate memory and zero it or panic */
void *zrealloc(void *ptr, size_t size) {
    ptr = ztryrealloc_usable_internal(ptr, size, NULL, NULL);
    if (!ptr && size != 0) zmalloc_oom_handler(size);
    return ptr;
}

/* Try Reallocating memory, and return NULL if failed. */
void *ztryrealloc(void *ptr, size_t size) {
    ptr = ztryrealloc_usable_internal(ptr, size, NULL, NULL);
    return ptr;
}
```

注意 `zrealloc` 的条件多了个 `size != 0`：`realloc(ptr, 0)` 语义上等价于 `free(ptr)`，
它返回 `NULL` 是**正常结果**，不是失败。

| 普通版（失败 → OOM handler） | try 版（失败 → 返回 `NULL`） | 出处 |
| --- | --- | --- |
| `zmalloc` | `ztrymalloc` | `src/zmalloc.c:zmalloc` |
| `zcalloc` | `ztrycalloc` | `src/zmalloc.c:zcalloc` |
| `zrealloc` | `ztryrealloc` | `src/zmalloc.c:zrealloc` |
| `zmalloc_usable` | `ztrymalloc_usable` | `src/zmalloc.c:ztrymalloc_usable` |

`zcalloc_num`（`src/zmalloc.c:zcalloc_num`）还额外做了一次乘法溢出检查：`num > SIZE_MAX/size`
时直接走 OOM handler —— 因为 `num*size` 回绕会得到一个「看起来很小」的数字。

## 3.3 PREFIX_SIZE：没有 malloc_usable_size 时，怎么记住这块内存多大

这一节回答：**分配器不告诉你块的大小，Redis 怎么自己记住？**

答案是：在每块分配的前面手写一个头，把大小存进去。这个头的长度就是 `PREFIX_SIZE`。

```c
// src/zmalloc.c:42-51
#ifdef HAVE_MALLOC_SIZE
#define PREFIX_SIZE (0)
#else
/* Use at least 8 bytes alignment on all systems. */
#if SIZE_MAX < 0xffffffffffffffffull
#define PREFIX_SIZE 8
#else
#define PREFIX_SIZE (sizeof(size_t))
#endif
#endif
```

逐行看：

- **`HAVE_MALLOC_SIZE` 成立的分支**：前缀长度为 **0** —— 能直接问分配器要真实大小。
- **否则的分支**：退回手工前缀。注释「Use at least 8 bytes alignment on all systems」
  说明为什么要留这 8 字节：既放得下一个 `size_t`，又保证数据区 8 字节对齐。两个分支里，
  32 位平台固定用 8 字节，64 位平台用 `sizeof(size_t)`，也是 8。

真正把前缀写进去的地方，是 `ztrymalloc_usable_internal`：

```c
// src/zmalloc.c:246-271
static inline void *ztrymalloc_usable_internal(size_t size, size_t *usable) {
    /* Possible overflow, return NULL, so that the caller can panic or handle a failed allocation. */
    if (size >= SIZE_MAX/2) return NULL;
#ifdef HAVE_ALLOC_WITH_USIZE
    void *ptr = malloc_with_usize(MALLOC_MIN_SIZE(size)+PREFIX_SIZE, &size);
#else
    void *ptr = malloc(MALLOC_MIN_SIZE(size)+PREFIX_SIZE);
#endif
    if (!ptr) return NULL;
#ifdef HAVE_ALLOC_WITH_USIZE
    update_zmalloc_stat_alloc(size);
    if (usable) *usable = size;
    return ptr;
#elif HAVE_MALLOC_SIZE
    size = zmalloc_size(ptr);
    update_zmalloc_stat_alloc(size);
    if (usable) *usable = size;
    return ptr;
#else
    size = MALLOC_MIN_SIZE(size);
    *((size_t*)ptr) = size;
    update_zmalloc_stat_alloc(size+PREFIX_SIZE);
    if (usable) *usable = size;
    return (char*)ptr+PREFIX_SIZE;
#endif
}
```

这个函数有**三条分支**，对应三种分配器能力：

| 分支 | 条件 | 指针原样返回？ | 记账用的数 | 前缀 |
| --- | --- | --- | --- | --- |
| A | `HAVE_ALLOC_WITH_USIZE` | 是 | 分配器直接返回的 usable size | 0 |
| B | `HAVE_MALLOC_SIZE` | 是 | `zmalloc_size(ptr)` = 分配器实际占用 | 0 |
| C | 都没有（libc 回退） | **否，右移 `PREFIX_SIZE`** | `size + PREFIX_SIZE` | 8 字节 |

**分支 C 是全文最值得逐行读懂的一段**（`src/zmalloc.c:ztrymalloc_usable_internal`）。假设
`PREFIX_SIZE = 8`，调用方要 100 字节：

```text
        偏移 -8        偏移 0                    偏移 100
            │            │                          │
            ▼            ▼                          ▼
malloc 返回 ──▶ [ size_t 长度=100 ][ 数据区 100 字节 ][ 越界 ]
                             ▲
                             └── zmalloc 返回的指针 = malloc 返回的指针 + 8
```

- **265 行** `size = MALLOC_MIN_SIZE(size);` —— 该宏定义在 `src/zmalloc.c:MALLOC_MIN_SIZE`，
  作用是「大小为 0 时按 `sizeof(long)` 申请」，对齐 jemalloc 的行为。
- **266 行** `*((size_t*)ptr) = size;` —— **把长度写在块的最前面 8 字节**，这是手写前缀机制的全部。
- **267 行** `update_zmalloc_stat_alloc(size+PREFIX_SIZE);` —— 记账时**把前缀也算进去**，
  这 8 字节是真实占用的内存。
- **268 行** `if (usable) *usable = size;` —— 这里给出去的是**请求量**（100），**不含**前缀；
  而 267 行记账用的是 **108**。`usable` 回答「要给调用者多少字节」，记账回答「分配器占了多少」。
- **269 行** `return (char*)ptr+PREFIX_SIZE;` —— **返回给调用者的指针比 `malloc` 返回的右移了
  `PREFIX_SIZE` 字节**，调用者拿到的是数据区起点，看不见那个头。

于是 `zfree` 必须把指针减回去再释放：

```c
// src/zmalloc.c:585-602
void zfree(void *ptr) {
    if (ptr == NULL) return;

#ifdef HAVE_ALLOC_WITH_USIZE
    size_t oldsize;
    free_with_usize(ptr, &oldsize);
    update_zmalloc_stat_free(oldsize);
#elif HAVE_MALLOC_SIZE
    update_zmalloc_stat_free(zmalloc_size(ptr));
    free(ptr);
#else
    size_t oldsize;
    void *realptr = (char*)ptr-PREFIX_SIZE;
    oldsize = *((size_t*)realptr);
    update_zmalloc_stat_free(oldsize+PREFIX_SIZE);
    free(realptr);
#endif
}
```

`src/zmalloc.c:zfree` 是 269 行的镜像：分配时右移，释放时左移，`update_zmalloc_stat_free`
与分配时的 `update_zmalloc_stat_alloc` 严格对账。没有 `HAVE_MALLOC_SIZE` 时，
`zmalloc_size`（`src/zmalloc.c:zmalloc_size`）也要靠这个头：退到 `ptr-PREFIX_SIZE` 读出长度，
再加回 `PREFIX_SIZE` 得到「含头」的总占用。

## 3.4 HAVE_MALLOC_SIZE：jemalloc / tcmalloc / glibc / macOS 的差别

这一节回答：**「能问分配器要真实大小」这件事，在哪些平台上成立？**

全在 `src/zmalloc.h` 里，用条件编译分成四套。jemalloc 与 macOS 两套长这样：

```c
// src/zmalloc.h:31-45
#elif defined(USE_JEMALLOC)
#define ZMALLOC_LIB ("jemalloc-" __xstr(JEMALLOC_VERSION_MAJOR) "." __xstr(JEMALLOC_VERSION_MINOR) "." __xstr(JEMALLOC_VERSION_BUGFIX))
#include <jemalloc/jemalloc.h>
#if (JEMALLOC_VERSION_MAJOR == 2 && JEMALLOC_VERSION_MINOR >= 1) || (JEMALLOC_VERSION_MAJOR > 2)
#define HAVE_MALLOC_SIZE 1
#define zmalloc_size(p) je_malloc_usable_size(p)
#else
#error "Newer version of jemalloc required"
#endif

#elif defined(__APPLE__)
#include <malloc/malloc.h>
#define HAVE_MALLOC_SIZE 1
#define zmalloc_size(p) malloc_size(p)
#endif
```

tcmalloc 分支（`src/zmalloc.h:ZMALLOC_LIB`）与 jemalloc 完全同构，只是 `zmalloc_size`
换成 `tc_malloc_size(p)`。没被这三个分支命中的，走 libc：

```c
// src/zmalloc.h:55-77
#ifndef ZMALLOC_LIB
#define ZMALLOC_LIB "libc"

#if !defined(NO_MALLOC_USABLE_SIZE) && \
    (defined(__GLIBC__) || defined(__FreeBSD__) || \
     defined(__DragonFly__) || defined(__HAIKU__) || \
     defined(USE_MALLOC_USABLE_SIZE))

/* Includes for malloc_usable_size() */
#ifdef __FreeBSD__
#include <malloc_np.h>
#else
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include <malloc.h>
#endif

#define HAVE_MALLOC_SIZE 1
#define zmalloc_size(p) malloc_usable_size(p)

#endif
#endif
```

`src/zmalloc.h:HAVE_MALLOC_SIZE` 的条件说明：glibc / FreeBSD / DragonFly / Haiku 这四种 libc
自带 `malloc_usable_size()`，直接用；`NO_MALLOC_USABLE_SIZE` 可强制关掉它，
`USE_MALLOC_USABLE_SIZE` 可强制打开它。

| 平台 / 分配器 | `HAVE_MALLOC_SIZE` | `zmalloc_size(p)` 等价于 | `PREFIX_SIZE` | 出处 |
| --- | --- | --- | --- | --- |
| tcmalloc | 1 | `tc_malloc_size(p)` | 0 | `src/zmalloc.h:ZMALLOC_LIB` |
| jemalloc | 1 | `je_malloc_usable_size(p)` | 0 | 同上 |
| macOS | 1 | `malloc_size(p)` | 0 | `src/zmalloc.h:HAVE_MALLOC_SIZE` |
| glibc / FreeBSD / DragonFly / Haiku | 1 | `malloc_usable_size(p)` | 0 | `src/zmalloc.h:zmalloc_size` |
| 其它 libc（无 `malloc_usable_size`） | 0 | 手工前缀兜底 | 8 | `src/zmalloc.c:zmalloc_size` |

**结论**：Linux 上用默认构建（`src/Makefile:MALLOC` 把 `MALLOC` 设成 `jemalloc`），
`HAVE_MALLOC_SIZE` 成立，`PREFIX_SIZE` 为 0，**没有手写内存头**。此时 `used_memory`
记的是**分配器实际占用的字节数**，不是调用方的请求量 —— 这直接解释了一个常见现象：
**你申请 1KB，`used_memory` 涨了 1.2KB**，因为 jemalloc 的 size class 把 1KB 请求
归到更大的桶里（如 1280 字节），`je_malloc_usable_size` 告诉 Redis 真实占用是 1280。

Linux 上还有一条更细的路径：`HAVE_ALLOC_WITH_USIZE`（`src/zmalloc.h:HAVE_ALLOC_WITH_USIZE`，需要 Redis 定制版
jemalloc 的 `JEMALLOC_ALLOC_WITH_USIZE` 编译开关）—— 开启后分配器在分配时就把 usable size
一起返回，比事后查询更快，见 `src/zmalloc.c:ztrymalloc_usable_internal` 的分支 A。

## 3.5 used_memory 是怎么记出来的

这一节回答：**`used_memory` 这个数字，是在哪一行被加上去的？**

Redis 维护了一张 **per-thread slot 表**：

```c
// src/zmalloc.c:100-116
#define DEDICATED_ENTRIES 8
#define SHARED_ENTRIES 8 /* Must be a power of 2 for modulo */
#define SHARED_ENTRIES_MASK (SHARED_ENTRIES - 1)
#define MAX_ENTRIES (DEDICATED_ENTRIES + SHARED_ENTRIES)
#define PEAK_CHECK_THRESHOLD (1024 * 100) /* 100KB */

typedef struct used_memory_entry {
    redisAtomic long long used_memory;
    redisAtomic long long last_peak_check;
    char padding[CACHE_LINE_SIZE - sizeof(long long) - sizeof(long long)];
} used_memory_entry;

static __attribute__((aligned(CACHE_LINE_SIZE))) used_memory_entry used_memory[MAX_ENTRIES];
static redisAtomic size_t num_active_threads = 0;
static redisAtomic size_t zmalloc_peak = 0;
static redisAtomic time_t zmalloc_peak_time = 0;
static __thread long my_thread_index = -1;
```

- **`DEDICATED_ENTRIES` / `SHARED_ENTRIES`**：前 8 个线程（主线程 + IO 线程）各占一个**独占** slot，超出的落到
  8 个**共享** slot 里按线程号取模复用；总共 16 格。
- **109 行** 的 `padding` 把每个 entry 撑到 `CACHE_LINE_SIZE`（`src/config.h:CACHE_LINE_SIZE`），
  **112 行** 又用 `aligned(CACHE_LINE_SIZE)` 保证整张表按缓存行对齐 —— 避免 false sharing。
- **116 行** `__thread long my_thread_index = -1;` —— 每个线程用 TLS 记住自己的槽位，
  `-1` 表示「还没分配过」。

每次分配走 `update_zmalloc_stat_alloc`：

```c
// src/zmalloc.c:181-192
static inline void update_zmalloc_stat_alloc(long long bytes_delta) {
    init_my_thread_index();

    used_memory_entry *entry = &used_memory[my_thread_index];
    long long thread_used = update_used_memory_entry(entry, bytes_delta);

    long long thread_last_peak_check_used;
    atomicGet(entry->last_peak_check, thread_last_peak_check_used);

    /* Only run the (expensive) global used/peak check after this thread's
     * allocation counter has advanced enough since the last check. */
    if (unlikely(thread_used - thread_last_peak_check_used > PEAK_CHECK_THRESHOLD)) {
```

三件事：**182 行** `init_my_thread_index()` 给线程领槽位（`src/zmalloc.c:init_my_thread_index`，
序号小于 8 进独占段，否则按 `idx & SHARED_ENTRIES_MASK` 进共享段）；
**185 行** 往自己那格加字节数；**192 行** 是**节流** —— 只有本线程的累计计数比上次检查时
涨过 `PEAK_CHECK_THRESHOLD`（100KB，`src/zmalloc.c:PEAK_CHECK_THRESHOLD`）才去做一次全局快照 + CAS
发布峰值（`src/zmalloc.c:update_zmalloc_stat_alloc`），否则每分配 1 字节就要遍历 16 个 slot 求和。

第 2 步的原子操作分两种（`src/zmalloc.c:update_used_memory_entry`）：

| slot 类型 | 原子操作 | 代价 |
| --- | --- | --- |
| 独占（`my_thread_index < 8`） | `atomicIncrGetSingleWriter` —— 普通 load + add + store，**没有 `lock` 前缀** | 约 20–40 周期降到约 2–3 周期（`src/atomicvar.h:atomicIncrGetSingleWriter`） |
| 共享（溢出线程） | `atomicIncrGet` —— 完整的 read-modify-write | 贵，但溢出线程是少数 |

**这就是「为什么要 per-thread slot」的答案**：分配是热路径上的高频操作，每次都去改一个
全局 `long long`，多线程下就是一把隐形的全局锁，把分配器本身的并行度吃干净了。
改成「各写各的一格，读的时候再求和」，写路径完全无竞争 —— 独占 slot 连原子 RMW 都不需要。

最后，读的时候求和：

```c
// src/zmalloc.c:658-671
size_t zmalloc_used_memory(void) {
    size_t local_num_active_threads;
    long long total_mem = 0;
    atomicGet(num_active_threads,local_num_active_threads);
    if (local_num_active_threads > MAX_ENTRIES) {
        local_num_active_threads = MAX_ENTRIES;
    }
    for (size_t i = 0; i < local_num_active_threads; ++i) {
        long long thread_used_mem;
        atomicGet(used_memory[i].used_memory, thread_used_mem);
        total_mem += thread_used_mem;
    }
    return total_mem;
}
```

读取的代价是 O(线程数)，最多 16 次原子读（`num_active_threads` 被 `MAX_ENTRIES` 夹住）。
这个值就是 `INFO memory` 里的 `used_memory`（`genRedisInfoString()` 取值，`src/server.c:genRedisInfoString` 输出）。

## 3.6 OOM 来了怎么办

这一节回答：**Redis 分配内存失败时，会发生什么？**

默认 handler 很暴力：

```c
// src/zmalloc.c:228-235
static void zmalloc_default_oom(size_t size) {
    fprintf(stderr, "zmalloc: Out of memory trying to allocate %zu bytes\n",
        size);
    fflush(stderr);
    abort();
}

static void (*zmalloc_oom_handler)(size_t) = zmalloc_default_oom;
```

打印一行到 stderr，然后 `abort()`。`zmalloc_oom_handler` 是一个**函数指针**，初值指向
这个默认实现；`zmalloc_set_oom_handler()`（`src/zmalloc.c:zmalloc_set_oom_handler`）可以换掉它。
Redis 启动时确实换掉了：

```c
// src/server.c:8249-8254
void redisOutOfMemoryHandler(size_t allocation_size) {
    serverLog(LL_WARNING,"Out Of Memory allocating %zu bytes!",
        allocation_size);
    serverPanic("Redis aborting for OUT OF MEMORY. Allocating %zu bytes!",
        allocation_size);
}
```

注册点在 `main()` 里很靠前的位置 —— `src/server.c:main`：
`zmalloc_set_oom_handler(redisOutOfMemoryHandler);`。这一行紧跟在 `tzset()` 后面，
比任何子系统初始化都早，所以**整个进程生命周期里发生的
第一次分配失败，都会被它接管**。

`serverPanic` 是个宏（`src/server.h:serverPanic`）：

```c
#define serverPanic(...) _serverPanic(__FILE__,__LINE__,__VA_ARGS__),redis_unreachable()
```

真正的实现是 `src/debug.c:_serverPanic` 的 `_serverPanic()`：打一条 `Guru Meditation` 日志，
然后（若 `server.crashlog_enabled`）打印栈回溯和 crash report，最后终止进程。

| | `zmalloc_default_oom` | `redisOutOfMemoryHandler` |
| --- | --- | --- |
| 走日志系统吗 | 否，直接 `fprintf(stderr, ...)` | 是，`serverLog(LL_WARNING, ...)` 进 Redis 日志文件 |
| 打栈回溯 / crash report 吗 | 否 | 是（`src/debug.c:_serverPanic`，受 `server.crashlog_enabled` 控制） |
| 怎么结束 | `abort()` | `serverPanic` → `bugReportEnd()` |
| 用在哪 | 单元测试、独立工具等没装 handler 的场合 | Redis 主进程 |

**这个取舍是有意的：Redis 宁可挂掉，也不写坏数据。** 内存耗尽往往意味着一批命令只执行了
一半：比如 `SET` 已经写进了 db 但回复缓冲还没分配出来。如果选择「返回错误继续跑」，
磁盘上的 RDB/AOF 就可能处于半写状态，重启后数据对不上。Redis 的选择是**立刻停机，
把内存里的状态留给运维去判断**（RDB 落盘是否完整、AOF 是否可恢复），
`serverPanic` 的存在就是为了让这一次停机留下足够的现场信息。

## 3.7 两个内存数字：used_memory 与 used_memory_rss

这一节回答：**为什么 `INFO memory` 里有两个内存数字，它们分别从哪来？**

| 字段 | 来源 | 含义 |
| --- | --- | --- |
| `used_memory` | `zmalloc_used_memory()`（`src/server.c:genRedisInfoString` → `src/zmalloc.c:zmalloc_used_memory`） | Redis **自己分配器账本**上的字节数 |
| `used_memory_rss` | `server.cron_malloc_stats.process_rss`（`genRedisInfoString`）← `zmalloc_get_rss()`（`src/zmalloc.c:zmalloc_get_rss`） | 操作系统看到的**进程常驻集**大小 |

Linux 上 RSS 的取法：

```c
// src/zmalloc.c:773-782
#if defined(HAVE_PROC_STAT)
size_t zmalloc_get_rss(void) {
    int page = sysconf(_SC_PAGESIZE);
    long long rss;

    /* RSS is the 24th field in /proc/<pid>/stat */
    if (!get_proc_stat_ll(24, &rss)) return 0;
    rss *= page;
    return rss;
}
```

`HAVE_PROC_STAT` 定义在 `src/config.h:HAVE_PROC_STAT`。`/proc/self/stat` 的第 24 个字段是 `rss`，
单位是**页**；778 行的注释写明了这一点，780 行乘上页大小换算成字节。macOS 走
`HAVE_TASKINFO` 分支（`src/zmalloc.c:zmalloc_get_rss`）。采样时机在 `cronUpdateMemoryStats()`：

```c
// src/server.c:1531-1540
/* Called from serverCron and cronUpdateMemoryStats to update cached memory metrics. */
void cronUpdateMemoryStats(void) {
    updatePeakMemory();

    run_with_period(100) {
        /* Sample the RSS and other metrics here since this is a relatively slow call.
         * We must sample the zmalloc_used at the same time we take the rss, otherwise
         * the frag ratio calculate may be off (ratio of two samples at different times) */
        server.cron_malloc_stats.process_rss = zmalloc_get_rss();
        server.cron_malloc_stats.zmalloc_used = zmalloc_used_memory();
```

`run_with_period(100)` 定义在 `src/server.h:run_with_period`，展开成 `_run_with_period`
（`src/server.h:_run_with_period`）：**每 100 毫秒采一次**（`server.hz` 默认 10，即每 10 个 cron tick）。
`cronUpdateMemoryStats()`（`src/server.c:cronUpdateMemoryStats`）里采两个数之前的注释点出了为什么要同时采两个数 —— 碎片率是两个数相除，取自不同时刻，
比值就没意义了。

**两个数字不等是正常的**，原因有好几个：

| 差异来源 | 说明 |
| --- | --- |
| 分配器 arenas / size class 碎片 | `used_memory` 记的已经是**含碎片的占用**，但 arenas 之间的空洞仍会让 RSS 更大 |
| 没归还给内核的页 | jemalloc 默认缓存脏页，不主动 `madvise` 归还；RSS 涨了，`used_memory` 不涨 |
| 非 zmalloc 的分配 | Lua 虚拟机、模块自己的内存、共享库代码段，都进 RSS 但不进 zmalloc 账本 |
| COW 与线程栈 | fork 出的子进程（BGSave / AOF rewrite）写时复制会让 RSS 上涨；线程栈和 `__thread` 变量同理 |

反过来也可能 `used_memory > used_memory_rss`：刚分配、还没碰过的页是惰性的，
还没被真正读入物理内存。这个差值就是 `mem_fragmentation_ratio`
（`src/object.c:getMemoryOverheadData`：`process_rss / cron_malloc_stats.zmalloc_used`）。

## 3.8 dataset 是怎么算出来的

这一节回答：**`used_memory_dataset` 到底减掉了哪些东西？**

`used_memory` 是「我一共分配了多少」，`used_memory_dataset` 是「其中有多少是**用户数据**」，
两者之差就是 Redis 自己的开销。算法在 `getMemoryOverheadData()`（`src/object.c:getMemoryOverheadData`）：
先把所有开销项累加进 `mem_total`，最后一步才算差。

```c
// src/object.c:1604-1617
    /* Hotkeys memory overhead */
    mem_total += hotkeysGetMemoryUsage(server.hotkeys);

    mh->overhead_total = mem_total;
    mh->dataset = (zmalloc_used > mem_total) ? (zmalloc_used - mem_total) : 0;
    mh->peak_perc = (float)zmalloc_used*100/mh->peak_allocated;

    /* Metrics computed after subtracting the startup memory from
     * the total memory. */
    size_t net_usage = 1;
    if (zmalloc_used > mh->startup_allocated)
        net_usage = zmalloc_used - mh->startup_allocated;
    mh->dataset_perc = (float)mh->dataset*100/net_usage;
    mh->bytes_per_key = mh->total_keys ? (mh->dataset / mh->total_keys) : 0;
```

**1608 行就是 `used_memory_dataset` 的确切算法**：`dataset = max(zmalloc_used − mem_total, 0)`。
`zmalloc_used` 取自 `src/object.c:getMemoryOverheadData`（`zmalloc_used_memory()`），
`mem_total` 是下面这张表里的总和。逐 db 的那部分是开销的大头：

```c
// src/object.c:1565-1582
    for (j = 0; j < server.dbnum; j++) {
        redisDb *db = server.db+j;
        if (!kvstoreNumAllocatedDicts(db->keys)) continue;

        unsigned long long keyscount = kvstoreSize(db->keys);

        mh->total_keys += keyscount;
        mh->db = zrealloc(mh->db,sizeof(mh->db[0])*(mh->num_dbs+1));
        mh->db[mh->num_dbs].dbid = j;

        mem = kvstoreMemUsage(db->keys) +
              keyscount * sizeof(robj);
        mh->db[mh->num_dbs].overhead_ht_main = mem;
        mem_total+=mem;

        mem = kvstoreMemUsage(db->expires);
        mh->db[mh->num_dbs].overhead_ht_expires = mem;
        mem_total+=mem;
```

注意 `getMemoryOverheadData()` 里这一行（`src/object.c:getMemoryOverheadData`）：`kvstoreMemUsage(db->keys) + keyscount * sizeof(robj)` ——
**键值对容器本身 + 每个键对应的 `robj` 对象头**都算开销，不算 dataset。只有 `robj` 里
`ptr` 指向的那个真正的值（sds、listpack、skiplist……）才是 dataset。哈希表自己的 LUT
与 rehash 开销另外累加，blessed 索引也算开销——下表是完整清单。


| 开销项 | 计入 `mem_total` 的位置 |
| --- | --- |
| 启动基线 `server.initial_memory_usage` | `src/object.c:getMemoryOverheadData` |
| 复制积压缓冲区（backlog + replica 各自的份额） | 同上 |
| 客户端内存（含共享/非共享修正） | 同上 |
| cluster link 内存 | 同上 |
| AOF 写缓冲 `server.aof_buf` | 同上 |
| Lua / Functions 的引擎与 VM | 同上 |
| 集群槽位迁移缓冲 | 同上 |
| 逐 db 的 kvstore + `robj` 头 + expires + blessed 索引 | 同上 |
| 哈希表 LUT 与 rehash 开销、hotkeys 统计结构 | 同上 |

对应的 INFO 字段：`used_memory_overhead` 是 `mh->overhead_total`，
`used_memory_dataset` 是 `mh->dataset`（都在 `genRedisInfoString()` 的 memory 段，`src/server.c:genRedisInfoString`）。同一处还有个细节：
`dataset_perc` 的分母是 `zmalloc_used − startup_allocated`（扣掉启动基线）——
启动时那堆固定结构不算用户数据，留着会稀释百分比。

## 3.9 结论与出处对照

| 结论 | 出处 |
| --- | --- |
| `zmalloc` = 一层薄包装 + 全局 OOM handler；try 版失败返回 `NULL` | `src/zmalloc.c:zmalloc` |
| 没有 `malloc_usable_size` 时，Redis 在每块分配前手写 8 字节长度头 | `src/zmalloc.c:PREFIX_SIZE` |
| 手写前缀路径下，返回给调用者的指针右移 `PREFIX_SIZE`，记账用 `size+PREFIX_SIZE` | `src/zmalloc.c:ztrymalloc_usable_internal` |
| 有 `HAVE_MALLOC_SIZE` 时前缀为 0，`used_memory` 记的是分配器实际占用 | `src/zmalloc.h:ZMALLOC_LIB` |
| `zmalloc_used_memory()` 遍历 slot 求和，最多 16 格 | `src/zmalloc.c:zmalloc_used_memory` |
| 记账用 per-thread slot：8 个独占 + 8 个共享，独占槽无锁写 | `src/zmalloc.c:used_memory` |
| OOM 由 `redisOutOfMemoryHandler` → `serverPanic` 接管，Redis 宁可停机也不写坏数据 | `src/server.c:redisOutOfMemoryHandler` |
| `used_memory_dataset` = 总分配量 − 各项 overhead 之和 | `src/object.c:getMemoryOverheadData` |

## 3.10 本章要点回顾

### 关键要点

1. **Redis 不直接用 `malloc`，是因为要统一接管 OOM、要多线程无锁记账、还要知道分配器的真实占用** —— 分别由 `zmalloc_oom_handler`、per-thread slot 表、`zmalloc_size` 提供。
2. **`PREFIX_SIZE` 是「每块分配前面手写的长度头」的大小**：有 `HAVE_MALLOC_SIZE` 时为 0，否则是 8 字节（`src/zmalloc.c:PREFIX_SIZE`）。
3. **手工前缀路径下，分配函数返回的指针比 `malloc` 返回的右移了 `PREFIX_SIZE`，记账时却把前缀算在内** —— 这是「申请 100 字节、账上加 108」的原因（`src/zmalloc.c:ztrymalloc_usable_internal`）。
4. **`HAVE_MALLOC_SIZE` 在 jemalloc / tcmalloc / macOS / glibc 上都成立**，此时 `used_memory` 记的是分配器实际占用而不是请求量，所以申请 1KB 涨 1.2KB 是正常现象（`src/zmalloc.h:ZMALLOC_LIB`）。
5. **记账是 per-thread slot 的**：前 8 个线程各占一格用无锁写，超出的落到 8 个共享格用原子 RMW，读的时候才遍历求和（`src/zmalloc.c:used_memory`、`src/zmalloc.c:zmalloc_used_memory`）。
6. **峰值检查是节流的**：本线程累计涨过 100KB 才做一次全局快照并用 CAS 发布峰值（`src/zmalloc.c:PEAK_CHECK_THRESHOLD`、`src/zmalloc.c:update_zmalloc_stat_alloc`）。
7. **OOM 时 Redis 调 `serverPanic` 而不是继续跑** —— 它宁可整个进程停机，也不肯在内存耗尽时写坏数据（`src/server.c:redisOutOfMemoryHandler`、`src/server.c:main`）。
8. **`used_memory` 与 `used_memory_rss` 本来就不该相等**：前者是分配器账本，后者是 `/proc/self/stat` 第 24 字段，碎片、arenas、Lua 内存、COW 都会造成差异（`src/zmalloc.c:zmalloc_get_rss`）。
9. **`used_memory_dataset` = 总分配量 − 各项 overhead 之和**（`src/object.c:getMemoryOverheadData`），overhead 包含客户端、复制积压、AOF 缓冲、Lua VM 以及逐 db 的 kvstore 与 `robj` 头。

## 3.11 接下来

- **04 章**：《sds：为什么 Redis 不用 `char*`》—— 字符串的头部布局、5 种长度类型怎么选、
  `sdsReqType` 的阈值，以及 SDS 底层为什么直接映射到 `zmalloc`（`src/sdsalloc.h:s_malloc`）。
- **05 章**：《kvstore 与 dict：键空间怎么组织》—— 上一章提到的 `kvstoreMemUsage` /
  `kvstoreOverheadHashtableLut` 到底在算什么，以及哈希表在 8.x 换成了 bucket 链之后的样子。

## 引用

本文涉及的结构体、宏与函数，均取自 Redis 源码
（`/work/ai/cwork/redis`，分支 `unstable`，
`git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55f`，
核对时间：2026-12-04）：

| 事实 | 出处 |
| --- | --- |
| `PREFIX_SIZE` 的条件编译定义（有 `HAVE_MALLOC_SIZE` 时为 0） | `src/zmalloc.c:PREFIX_SIZE` |
| `MALLOC_MIN_SIZE` 宏：大小为 0 时按 `sizeof(long)` 申请 | `src/zmalloc.c:MALLOC_MIN_SIZE` |
| per-thread slot 表：`DEDICATED_ENTRIES` 8、`SHARED_ENTRIES` 8、`MAX_ENTRIES` 16 | `src/zmalloc.c:DEDICATED_ENTRIES` |
| `used_memory_entry` 结构体、缓存行对齐与 `my_thread_index` | `src/zmalloc.c:used_memory_entry` |
| `update_used_memory_entry`：独占槽 single-writer vs 共享槽原子 RMW | `src/zmalloc.c:update_used_memory_entry` |
| `update_zmalloc_stat_alloc`：记账 + 节流的峰值检查与 CAS 发布 | `src/zmalloc.c:update_zmalloc_stat_alloc` |
| `atomicIncrGetSingleWriter` 的语义与代价说明 | `src/atomicvar.h:atomicIncrGetSingleWriter` |
| 默认 OOM handler `zmalloc_default_oom`（打印 + `abort`） | `src/zmalloc.c:zmalloc_default_oom` |
| 全局 handler 指针 `zmalloc_oom_handler` 与注册函数 | `src/zmalloc.c:zmalloc_oom_handler`、`src/zmalloc.c:zmalloc_set_oom_handler` |
| `ztrymalloc_usable_internal`：三条分配路径与前缀写入 | `src/zmalloc.c:ztrymalloc_usable_internal` |
| `zmalloc` / `ztrymalloc`：失败触发 handler vs 返回 `NULL` | `src/zmalloc.c:zmalloc` |
| `zcalloc` / `ztrycalloc` | `src/zmalloc.c:zcalloc` |
| `zrealloc` / `ztryrealloc` | `src/zmalloc.c:zrealloc` |
| `zfree`：把指针减回 `PREFIX_SIZE` 再释放 | `src/zmalloc.c:zfree` |
| `zmalloc_used_memory()`：遍历 slot 求和 | `src/zmalloc.c:zmalloc_used_memory` |
| `zmalloc_get_rss()`：读 `/proc/self/stat` 第 24 字段 | `src/zmalloc.c:zmalloc_get_rss` |
| tcmalloc / jemalloc / macOS 的 `HAVE_MALLOC_SIZE` 与 `zmalloc_size` | `src/zmalloc.h:ZMALLOC_LIB` |
| libc 走 `malloc_usable_size` 的条件 | `src/zmalloc.h:zmalloc_size` |
| `HAVE_PROC_STAT` 与 `CACHE_LINE_SIZE` 定义 | `src/config.h:HAVE_PROC_STAT`、`src/config.h:CACHE_LINE_SIZE` |
| `run_with_period` 与 `_run_with_period`（每 100ms 一次） | `src/server.h:_run_with_period` |
| `serverPanic` 宏与 `_serverPanic` 实现 | `src/server.h:serverPanic`、`src/debug.c:_serverPanic` |
| `redisOutOfMemoryHandler` 与它的注册点 | `src/server.c:redisOutOfMemoryHandler`、`src/server.c:main` |
| `cronUpdateMemoryStats()`：RSS 与 zmalloc_used 同刻采样 | `src/server.c:cronUpdateMemoryStats` |
| INFO memory 段的字段输出 | `src/server.c:genRedisInfoString` |
| `getMemoryOverheadData()` 与 `dataset` 的计算 | `src/object.c:getMemoryOverheadData` |
| 逐 db 的 kvstore / `robj` / expires 开销统计 | 同上 |
| 哈希表 LUT 与 rehash 开销统计 | 同上 |
| SDS 的分配器映射（`s_malloc` → `zmalloc`） | `src/sdsalloc.h:s_malloc` |
