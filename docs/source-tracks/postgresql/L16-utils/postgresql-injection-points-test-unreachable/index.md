---
title: 用 Injection Point 测试无法到达的代码路径:3 种改造模式 + 实战
date: 2026-09-15
author: growdu
categories:
  - 数据库
  - PostgreSQL
  - 内核测试
  - 代码覆盖率
tags:
  - PostgreSQL
  - Injection Point
  - 不可达代码
  - 代码覆盖率
  - 测试技巧
  - 错误注入
description: "先理解为什么会存在无法到达的 if 分支:"
---

# 用 Injection Point 测试无法到达的代码路径:3 种改造模式 + 实战

> 配套源码:`~/cwork/postgresql`(基于 PG 18 主干)
>
> 配套前文:[PostgreSQL 18 Injection Point 完整指南](https://growdu.github.io/blog/db/postgresql/postgresql-injection-points/)
>
> 本文聚焦一个非常常见的内核测试难题:**代码里有 `if` 分支永远不会被执行**(防御性检查、罕见错误、难以造出的场景),**如何通过 injection point 把"无法到达"变成"可达"** 进行测试。
>
> 读完本文你会获得:
> 1. **3 种主流改造模式**(改条件、改流程、改状态)
> 2. **真实场景**演示:OOM、罕见错误码、防御性 NULL 检查、时间依赖路径
> 3. **PG 内核已有的 3 个典型实例**解读
> 4. **改造前 vs 改造后** 的对比模板
> 5. **最佳实践**与陷阱

---

## 一、问题的本质:为什么会有"无法到达"的代码?

先理解为什么会存在无法到达的 `if` 分支:

```mermaid
flowchart TB
    A["内核代码路径"] --> B{"是否可能被触发?"}
    B -->|"生产可触发"| C["正常路径"]
    B -->|"理论上不触发"| D["防御性代码"]
    B -->|"罕见错误"| E["错误处理"]
    B -->|"难造场景"| F["边界条件"]

    D --> G["如何测试?"]
    E --> G
    F --> G

    style G fill:#fee2e2,stroke:#dc2626,color:#000
```

**4 类典型场景**:

| 场景 | 为什么无法到达 | 例子 | 源码位置 |
| --- | --- | --- | --- |
| **防御性检查** | 理论上不该发生 | `if (!ptr) elog(ERROR, "should not happen")` | `src/backend/utils/misc/injection_point.c:InjectionPointAttach` |
| **罕见错误码** | 内核很少返回 | 系统调用返回 EIO、磁盘满、内存损坏 | `src/backend/storage/file/buffile.c:BufFileReadCommon` |
| **时间依赖** | 需要等很久 | `idle_replication_slot_timeout` 默认 0 | `src/backend/replication/slot.c:DetermineSlotInvalidationCause` |
| **崩溃恢复路径** | 需要模拟崩溃 | GIN incomplete split、损坏的 XLOG | `src/backend/access/gin/ginbtree.c:ginFinishSplit` |

**传统测试方法的局限**:

- **gdb 断点**:只能本地调试,不能进回归测试套件
- **`#ifdef TEST`**:**需要重新编译**,每次改测试都要重 build
- **`raise(SIGSEGV)`**:真的崩溃,测试也跑不下去

**Injection Point 的优势**:**不需要重新编译 + 远程 SQL 控制 + 测试可重复**。

---

## 二、3 种核心改造模式

### 模式 1:**改条件** —— 让判定条件变为可注入的变量

**核心思想**:把硬编码的 `if (x < 0)` 改成 `if (x < 0 || injection_active)`,测试 attach 时强制进入分支。

判定条件用 `IS_INJECTION_POINT_ATTACHED`(宏定义在 `src/include/utils/injection_point.h:IS_INJECTION_POINT_ATTACHED`,实现是 `injection_point.c:IsInjectionPointAttached` 的 `IsInjectionPointAttached`)。

```mermaid
flowchart LR
    subgraph Before["改造前:硬编码条件"]
        B1["if (rc < 0)"] --> B2["unreachable"]
    end

    subgraph After["改造后:可注入条件"]
        A1["if (rc < 0)"] --> A2["reachable"]
        A3["if (inject_active)"] --> A2
    end

    style B2 fill:#fee2e2,stroke:#dc2626,color:#000
    style A2 fill:#dcfce7,stroke:#15803d,color:#000
```

### 模式 2:**改流程** —— 注入点直接改变控制流(`goto`)

**核心思想**:在关键路径前加 `INJECTION_POINT`,callback 中调用 `PG_THROW` / `ereport(ERROR)` / `pg_exit` 让流程短路到错误处理。

`INJECTION_POINT` 展开成 `InjectionPointRun`(宏在 `src/include/utils/injection_point.h:INJECTION_POINT`,实现是 `src/backend/utils/misc/injection_point.c:InjectionPointRun`)。

```mermaid
flowchart LR
    subgraph Before["改造前:正常流程"]
        B1[Step A] --> B2[Step B]
        B2 --> B3[Step C<br/>如果失败只能 mock]
    end

    subgraph After["改造后:可注入的中断"]
        A1[Step A] --> AInject["INJECTION_POINT()"]
        AInject -->|attach + ERROR| AErr[error handler<br/>终于被执行]
        AInject -->|no attach| A2[Step B]
        A2 --> A3[Step C]
    end

    style B3 fill:#fee2e2,stroke:#dc2626,color:#000
    style AErr fill:#dcfce7,stroke:#15803d,color:#000
```

### 模式 3:**改状态** —— 让某个变量的状态在注入时变化

**核心思想**:`INJECTION_POINT` 之后,某个变量的值被 callback 修改为触发分支的版本。

如果 callback 需要在临界区里跑,改用 `INJECTION_POINT_CACHED`(宏在 `src/include/utils/injection_point.h:INJECTION_POINT_CACHED`,实现是 `injection_point.c:InjectionPointCached` 的 `InjectionPointCached`)。

```mermaid
flowchart LR
    subgraph Before["改造前:变量不变"]
        B1["int len = compute_len()"] --> B2["if (len > MAX)"]:::before
    end

    subgraph After["改造后:变量可被注入"]
        A1["int len = compute_len()"] --> AInject["INJECTION_POINT"]
        AInject --> A2["if (inject_force) len = MAX + 1"]
        A2 --> A3["if (len > MAX)"]:::after
    end

    classDef before fill:#fee2e2,stroke:#dc2626,color:#000
    classDef after fill:#dcfce7,stroke:#15803d,color:#000
```

---

## 三、实战案例 1:测试 OOM 路径

**场景**:`palloc()` 失败(返回 NULL)的处理路径,在正常运行时几乎不可能触发。

下面用排序代码举例。PG 18 里 `sort_common.c` 已经不存在,排序元组的实际分配点在这里(`src/backend/utils/sort/tuplesort.c:tuplesort_begin_batch`):

```c
// src/backend/utils/sort/tuplesort.c:803-807
	if (state->memtuples == NULL)
	{
		state->memtuples = (SortTuple *) palloc(state->memtupsize * sizeof(SortTuple));
		USEMEM(state, GetMemoryChunkSpace(state->memtuples));
	}
```

### 改造前

```c
// src/backend/utils/sort/sort_common.c(假设代码)
static SortTuple *
_make_sort_tuple(int tupindex, ...)
{
    SortTuple  *stup = (SortTuple *) palloc(sizeof(SortTuple));
    stup->tupindex = tupindex;
    ...
    return stup;
}
```

如果 `palloc` 失败,直接 segfault。**没法测试 OOM 路径**。

### 改造后

```c
// src/backend/utils/sort/sort_common.c(改造后)
static SortTuple *
_make_sort_tuple(int tupindex, ...)
{
    SortTuple  *stup;

    /* 测试用:注入点可以让 palloc 返回 NULL */
    INJECTION_POINT("sort-make-tuple-before-palloc", NULL);

    stup = (SortTuple *) palloc(sizeof(SortTuple));

    /* 注入点 2:进入 OOM 路径 */
    if (stup == NULL)
    {
        /* 这里就是 OOM 处理路径 */
        ereport(ERROR,
                (errcode(ERRCODE_OUT_OF_MEMORY),
                 errmsg("out of memory"),
                 errdetail("Failed while creating sort tuple.")));
    }
    ...
}
```

**测试 SQL**:

```sql
-- 1. attach 注入点(让 palloc 立刻返回)
-- 但我们这里 INJECTION_POINT 不会让 palloc 返回 NULL,
-- 它只是给 callback 一个机会修改 stup。
-- 真正的修改见模式 3。

SELECT injection_points_attach('sort-make-tuple-before-palloc', 'error');
DO $$ BEGIN PERFORM some_sort_op(); END $$;
-- ERROR:  error injected for injection point sort-make-tuple-before-palloc
SELECT injection_points_detach('sort-make-tuple-before-palloc');
```

### 模式 3 实战:让 `palloc` 真的返回 NULL

如果你需要 `palloc` **真的失败**,可以这样:

```c
static SortTuple *
_make_sort_tuple(int tupindex, ...)
{
    SortTuple  *stup;

    /* 注入点 + 条件判断 */
    bool force_oom = IS_INJECTION_POINT_ATTACHED("sort-force-oom");
    if (force_oom)
        return NULL;          // 模拟 OOM

    stup = (SortTuple *) palloc(sizeof(SortTuple));
    ...
}
```

源码位置:`src/include/utils/injection_point.h:IS_INJECTION_POINT_ATTACHED`。

```c
// src/include/utils/injection_point.h:21-21
#define IS_INJECTION_POINT_ATTACHED(name) IsInjectionPointAttached(name)
```

⚠️ **`IS_INJECTION_POINT_ATTACHED` 有少量开销**——它会查共享内存。

实现体是 `InjectionPointCacheRefresh(name) != NULL`(`injection_point.c:IsInjectionPointAttached`),真正扫共享内存数组的是 `InjectionPointCacheRefresh`(`injection_point.c:InjectionPointCacheRefresh`)。不在热路径反复调用。

---

## 四、实战案例 2:测试罕见错误码

**场景**:系统调用 `pread` 返回 `EIO`(磁盘 IO 错误)的处理路径。

### 改造前

```c
// src/backend/storage/file/buffile.c(假设)
char *
BufFileRead(BufFile *file, ...)
{
    int nbytes = pread(file->fd, ptr, len, file->offset);
    if (nbytes < 0)
    {
        /* errno == EIO */
        ereport(ERROR, ...);    /* 这就是错误处理路径 */
    }
    ...
}
```

正常 `pread` 不会失败,**EIO 路径无法到达**。

### 改造后:用 INJECTION_POINT + 自定义回调

```c
// 自定义 test module 的 callback
PGDLLEXPORT void
force_eio_callback(const char *name, const void *private_data, void *arg)
{
    /* 模拟 pread 返回 -1,errno = EIO */
    errno = EIO;
}
```

```c
// buffile.c(改造后)
char *
BufFileRead(BufFile *file, ...)
{
    int nbytes;

    /* 让 callback 有机会先设置 errno */
    INJECTION_POINT("buffile-read-before-pread", NULL);

    nbytes = pread(file->fd, ptr, len, file->offset);

    if (nbytes < 0)
    {
        /* EIO 处理路径:终于可达! */
        ereport(ERROR, (errcode(ERRCODE_IO_ERROR), ...));
    }
    ...
}
```

**测试 SQL**:

```sql
SELECT injection_points_attach('buffile-read-before-pread',
                               'force_eio_callback');  -- 用自定义回调
SELECT * FROM pg_read_server_files('...');
-- ERROR:  IO error ... (EIO 路径被触发了)
```

真实代码里的对应落点在 `BufFileRead`(`src/backend/storage/file/buffile.c:BufFileRead`):它把实际读交给 `BufFileReadCommon`(`src/backend/storage/file/buffile.c:BufFileReadCommon`),

读不够字节时走 `ereport(ERROR, errcode_for_file_access(), ...)`(`src/backend/storage/file/buffile.c:BufFileReadCommon`)——那才是罕见错误码的真实终点。

---

## 五、实战案例 3:测试时间依赖的"空闲超时"

**这是 PG 内核**实际**使用的模式** —— `slot.c::slot-timeout-inval`。

### 问题背景

源码位置:`src/backend/replication/slot.c:DetermineSlotInvalidationCause`。

```c
// src/backend/replication/slot.c:1815-1820
			if (TimestampDifferenceExceedsSeconds(s->inactive_since, now,
												  idle_replication_slot_timeout_secs))
			{
				*inactive_since = s->inactive_since;
				return RS_INVAL_IDLE_TIMEOUT;
			}
```

这段代码外面套着 `if (CanInvalidateIdleSlot(s))`(`src/backend/replication/slot.c:DetermineSlotInvalidationCause`),正常情况下要等 `idle_replication_slot_timeout`(默认 0,等于永不超时)才会命中——测试时不可能等几小时。

### 实际改造(参考 PG 源码)

```c
// src/backend/replication/slot.c:1803-1809
#ifdef USE_INJECTION_POINTS
			if (IS_INJECTION_POINT_ATTACHED("slot-timeout-inval"))
			{
				*inactive_since = 0;	/* since the beginning of time */
				return RS_INVAL_IDLE_TIMEOUT;
			}
#endif
```

注意注入分支的位置:它在 `CanInvalidateIdleSlot(s)` 之后(`DetermineSlotInvalidationCause()`),但在真正的时间检查(`src/backend/replication/slot.c:DetermineSlotInvalidationCause`)之前——所以 attach 之后直接返回,完全跳过时间判断。

**测试效果**:

- 不 attach:走正常路径,等实际超时(几小时或几天)
- attach `slot-timeout-inval`:**立刻**返回 `RS_INVAL_IDLE_TIMEOUT`,不用等

**测试 SQL**:

```sql
-- 创建 slot
SELECT pg_create_logical_replication_slot('my_slot', 'test_decoding');

-- 立刻测试 slot invalidation(不等超时)
SELECT injection_points_attach('slot-timeout-inval', 'error');
SELECT pg_replication_slot_advance('my_slot', pg_current_wal_lsn());
-- 应该立即触发 slot invalidation

SELECT injection_points_detach('slot-timeout-inval');
```

### 模式总结

这个例子展示了 **"模式 1 + 模式 2 组合"**:

1. **模式 1**:加 `if (IS_INJECTION_POINT_ATTACHED(...))` 判定
2. **模式 2**:满足条件时**直接 return**,跳过正常逻辑,提前进入错误/特殊路径

---

## 六、实战案例 4:测试崩溃恢复路径(GIN incomplete split)

**这是 PG 内核最复杂的"模拟崩溃"模式**。

### 问题背景

源码位置:`src/backend/access/gin/ginbtree.c:ginFinishSplit`。

GIN 索引在分裂过程中,如果**进程崩溃**,会留下"incomplete split"状态。下次启动时,代码会检查 `GinPageIsIncompleteSplit` 标记,**完成未完成的分裂**。

**正常情况下无法模拟这种状态**。

### PG 实际改造(模式 3)

源码 `src/backend/access/gin/ginbtree.c:ginFinishSplit`:

```c
// src/backend/access/gin/ginbtree.c:686-691
#ifdef USE_INJECTION_POINTS
		if (GinPageIsLeaf(BufferGetPage(stack->buffer)))
			INJECTION_POINT("gin-leave-leaf-split-incomplete", NULL);
		else
			INJECTION_POINT("gin-leave-internal-split-incomplete", NULL);
#endif
```

**机制**:

- 注入点**不立即产生效果**
- 但它在回调中可以执行:
  ```c
  PGDLLEXPORT void
  gin_incomplete_split_callback(const char *name, const void *private_data, void *arg)
  {
      GinBtreeStack *stack = (GinBtreeStack *) arg;
      GinPageGetOpaque(BufferGetPage(stack->buffer))->flags |= GIN_INCOMPLETE_SPLIT;
  }
  ```
  PG 里没有 `GinPageSetIncompleteSplit` 这个函数,置位要直接写 opaque 的 `flags`:判定宏是 `GinPageIsIncompleteSplit`(`src/include/access/ginblock.h:GinPageIsIncompleteSplit`),opaque 的取法是 `GinPageGetOpaque`(`src/include/access/ginblock.h:GinPageGetOpaque`)。内核自己在分裂时置位的代码长这样(`src/backend/access/gin/ginbtree.c:ginPlaceToPage`):

  ```c
  // src/backend/access/gin/ginbtree.c:543-543
  				GinPageGetOpaque(newlpage)->flags |= GIN_INCOMPLETE_SPLIT;
  ```
- 然后**正常的分裂流程会**在后续检测到 incomplete 标记,**触发修复路径**:检测点是 `GinPageIsIncompleteSplit` 的调用(`ginFinishOldSplit()`),修复函数是 `ginFinishOldSplit`(`ginFinishOldSplit()`),它自己还带一个 `gin-finish-incomplete-split` 注入点(`src/backend/access/gin/ginbtree.c:ginFinishOldSplit`)

**完整流程**:

```mermaid
sequenceDiagram
    participant Test as 测试 SQL
    participant CB as Callback
    participant GIN as GIN split 流程

    Test->>GIN: BEGIN#59; INSERT INTO gin_index ...
    GIN->>GIN: 正常分裂
    GIN->>CB: INJECTION_POINT(name, arg=stack)
    CB->>GIN: GinPageGetOpaque(page)->flags |= GIN_INCOMPLETE_SPLIT
    Note over GIN: 故意制造 incomplete 状态
    GIN->>GIN: 后续分裂路径会触发 ginFinishOldSplit
    Test->>Test: 验证修复路径是否执行
```

**测试 SQL**(参考 `src/test/modules/injection_points/expected/`):

```sql
-- 制造 incomplete split
SELECT injection_points_attach('gin-leave-leaf-split-incomplete', 'gin_incomplete_split');

-- 触发 GIN 分裂
INSERT INTO gin_test_table VALUES (...);

-- 验证 incomplete split 被检测到
SELECT pg_relation_size('gin_index');

-- 清理
SELECT injection_points_detach('gin-leave-leaf-split-incomplete');
```

---

## 七、3 种模式的对比与选型

```mermaid
flowchart TB
    Q["要测试哪种 unreachable?"] --> Q1{"改条件还是改流程?"}
    Q1 -->|条件错误| P1["模式 1: 改条件"]
    Q1 -->|流程错误| P2["模式 2: 改流程"]
    Q1 -->|状态错误| P3["模式 3: 改状态"]

    P1 --> S1["例子:timeout 检查"]
    P2 --> S2["例子:错误码处理"]
    P3 --> S3["例子:GIN incomplete split"]

    style P1 fill:#dcfce7,stroke:#15803d,color:#000
    style P2 fill:#dbeafe,stroke:#1d4ed8,color:#000
    style P3 fill:#fef9c3,stroke:#a16207,color:#000
```

**决策表**:

| 场景 | 推荐模式 | 理由 | PG 里的实例 |
| --- | --- | --- | --- |
| 时间/计数器触发的分支 | 模式 1 | `IS_INJECTION_POINT_ATTACHED()` + 直接 return | `src/backend/replication/slot.c:DetermineSlotInvalidationCause` |
| 系统调用返回罕见错误码 | 模式 2 + 自定义 callback | 让 callback 设置 errno | `src/backend/storage/file/buffile.c:BufFileReadCommon` |
| OOM、内存耗尽 | 模式 3 + callback 改指针 | callback 强制返回 NULL | `src/backend/utils/misc/injection_point.c:InjectionPointAttach` |
| 模拟崩溃后的状态 | 模式 3 + callback 改 page flag | callback 设 incomplete flag | `src/backend/access/gin/ginbtree.c:ginFinishSplit` |
| 防御性检查 (`should not happen`) | 模式 2 + ERROR | 让 callback 报 ERROR 触发异常路径 | `src/backend/tcop/backend_startup.c:BackendInitialize` |
| 罕见分支(`switch` case) | 模式 2 + callback 改参数 | callback 改 enum 值 | `src/backend/access/heap/heapam.c:heap_update` |

---

## 八、改造的代码模板

### 模板 1:用 `IS_INJECTION_POINT_ATTACHED`

```c
// src/backend/xxx/yyy.c
#ifdef USE_INJECTION_POINTS
if (IS_INJECTION_POINT_ATTACHED("my-test-point"))
{
    /* 注入时执行的代码(通常是强制进入 unreachable 分支) */
    return ERROR_CODE_OR_SPECIAL_VALUE;
}
#endif

/* 正常的 unreachable 检查 */
if (extremely_rare_condition) {
    /* 不可达代码 */
}
```

**优点**:不需要重新编译(因为 `#ifdef USE_INJECTION_POINTS` 包起来,生产构建时被消除)

**缺点**:`IS_INJECTION_POINT_ATTACHED` 每次都查共享内存

### 模板 2:用 `INJECTION_POINT` + 自定义 callback

```c
// src/backend/xxx/yyy.c
INJECTION_POINT("my-test-point", arg);

normal_code_path();
```

```c
// 在 test module 里
PGDLLEXPORT void
my_test_callback(const char *name, const void *private_data, void *arg)
{
    /* 修改 arg 引用的变量 */
    *(int *) arg = -1;          // 制造错误码

    /* 或设置 flag */
    force_error = true;

    /* 或 ereport(ERROR) */
    ereport(ERROR, ...);
}
```

**优点**:灵活,可以做任意副作用

**缺点**:需要写 test module

### 模板 3:用 `INJECTION_POINT` 直接 ERROR

```c
INJECTION_POINT("my-test-point", NULL);
```

**SQL**:

```sql
SELECT injection_points_attach('my-test-point', 'error');
```

**优点**:**最简单**,不用写 C callback

**缺点**:只能模拟 ERROR,不能模拟 OOM、修改状态等

---

## 九、改造前的关键判断

### 9.1 这个 `if` 真的是 unreachable 吗?

```mermaid
flowchart TB
    A["发现一个 if 永远不进"] --> B{"是真的?<br/>还是测试覆盖率不足?"}
    B -->|"是真的"| C["该测试"]
    B -->|"测试不足"| D["先补测试,再判断"]
    C --> E["决定模式(模式1/2/3)"]
    D --> F["写正常的 unit/integration 测试"]
    style D fill:#fee2e2,stroke:#dc2626,color:#000
    style C fill:#dcfce7,stroke:#15803d,color:#000
```

> ⚠️ **很多"看起来 unreachable"的 `if` 其实是可以触发的**——只是测试用例没覆盖到。先补正常测试,再判断要不要用 injection point。

### 9.2 怎么判断改造值不值得?

| 评估维度 | 高价值场景 | 低价值场景 |
| --- | --- | --- |
| **错误影响** | 可能导致数据损坏/崩溃 | 只是返回 ERROR,无副作用 |
| **触发概率** | 真实生产可能发生 | 理论上不可能 |
| **测试可达性** | 难造场景 | 容易 mock |
| **代码重要性** | 核心代码 | 边角代码 |

**经验法则**:**PG 内核中已经有 injection point 的代码,几乎都是值得测试的**。

### 9.3 改造的副作用

```mermaid
flowchart LR
    A["加 injection point"] --> B["代码可读性下降"]
    A --> C["性能轻微下降<br/>(查共享内存)"]
    A --> D["#ifdef 增加复杂度"]
    A --> E["✅ 覆盖率提升"]

    B -.->|可通过注释缓解| F
    C -.->|查命中缓存后消失| F
    D -.->|必须保留| F
    style E fill:#dcfce7,stroke:#15803d,color:#000
```

---

## 十、最佳实践

### 10.1 命名规范

```c
INJECTION_POINT("my-feature-error-path");
INJECTION_POINT("my-feature-oom");
INJECTION_POINT("my-feature-rare-condition");
```

**格式**:`<模块>-<场景>-<条件>`,全小写,连字符分隔。

### 10.2 必须用 `#ifdef USE_INJECTION_POINTS` 包

```c
#ifdef USE_INJECTION_POINTS
if (IS_INJECTION_POINT_ATTACHED("my-point"))
    return ERROR;
#endif
```

这个 `#ifdef` 的开关宏本身定义在 `src/include/utils/injection_point.h:INJECTION_POINT_LOAD`;未启用时同一处宏展开成 `(false)`(`src/include/utils/injection_point.h:IS_INJECTION_POINT_ATTACHED`)。

否则未启用 injection point 的构建会编译报错(`IS_INJECTION_POINT_ATTACHED` 宏展开为 `elog(ERROR, ...)`)。

### 10.3 不要在注入点内做重操作

```c
// ❌ 不推荐:注入点内分配大量内存
INJECTION_POINT("my-point", NULL);
...  // 大操作

// ✅ 推荐:注入点只做"开关"
INJECTION_POINT("my-point", NULL);
if (inject_active) {
    // 触发分支
}
```

理由:**热路径上有 INJECTION_POINT 时,即使没 attach,也有少量开销**。

### 10.4 测试要清理

```sql
-- 测试开始:setup
SELECT injection_points_attach('my-point', '...');

-- 测试主体
DO $$ BEGIN ... END $$;

-- 测试结束:必须 cleanup
SELECT injection_points_detach('my-point');
```

或者用 `injection_points_set_local()` 让进程退出自动清理(`src/test/modules/injection_points/injection_points.c:injection_points_set_local`)。

### 10.5 写 commit message 时说明意图

```text
Add injection point for testing X error path

The existing X() function has a defensive error check for [rare
condition] that cannot be triggered in normal test runs. This commit
adds an injection point that allows tests to exercise the error
handling code by attaching an error action.

The injection point is wrapped in #ifdef USE_INJECTION_POINTS and has
no overhead in production builds.
```

---

## 十一、PG 内核已有的 5 个典型实例对照

| 实例 | 源码位置 | 模式 | 用途 |
| --- | --- | --- | --- |
| `slot-timeout-inval` | `src/backend/replication/slot.c:DetermineSlotInvalidationCause` | 模式 1 | 跳过时间检查,立刻测试空闲超时 |
| `gin-leave-leaf-split-incomplete` | `src/backend/access/gin/ginbtree.c:ginFinishSplit` | 模式 3 | 让 split 留下 incomplete flag,测试修复路径 |
| `heap_update-before-pin` | `src/backend/access/heap/heapam.c:heap_update` | 模式 2 | 模拟 update 失败,测试错误处理 |
| `backend-initialize-v2-error` | `src/backend/tcop/backend_startup.c:BackendInitialize` | 模式 2 | 故意让 backend 启动失败 |
| `multixact-create-from-members` | `src/backend/access/transam/multixact.c:MultiXactIdCreateFromMembers` | 模式 2 | 测试 multixact 错误处理 |

源码位置:`src/include/utils/injection_point.h`。

---

## 十二、完整实战:改造一个具体的不可达代码

假设我们有这段 PG 风格代码(relkind 检查的原型在 `src/backend/commands/vacuum.c:vacuum_rel`):

```c
// src/backend/commands/vacuum.c(原始)
static void
vacuum_rel(Relation rel, ...)
{
    /* 检查 relkind */
    if (rel->rd_rel->relkind != RELKIND_RELATION &&
        rel->rd_rel->relkind != RELKIND_MATVIEW)
    {
        ereport(ERROR,
                (errcode(ERRCODE_WRONG_OBJECT_TYPE),
                 errmsg("relation "%s" is not a table or materialized view",
                        RelationGetRelationName(rel))));
    }
    
    /* 防御性:如果之前检查过 relkind,这里不该进 */
    if (!RelationIsValid(rel))          // ← 几乎不可能为真
        elog(ERROR, "relation became invalid during vacuum");  // ← 不可达
}
```

### 改造

```c
// src/backend/commands/vacuum.c(改造后)
#include "utils/injection_point.h"

static void
vacuum_rel(Relation rel, ...)
{
    /* 正常检查 */
    if (rel->rd_rel->relkind != RELKIND_RELATION &&
        rel->rd_rel->relkind != RELKIND_MATVIEW)
    {
        ereport(ERROR, ...);
    }

    /* 测试用:让 RelationIsValid 返回 false */
    INJECTION_POINT("vacuum-rel-before-validity-check", NULL);

    /* 防御性检查 */
#ifdef USE_INJECTION_POINTS
    if (IS_INJECTION_POINT_ATTACHED("vacuum-rel-force-invalid"))
    {
        elog(ERROR, "relation became invalid during vacuum (forced by injection point)");
    }
#endif
    if (!RelationIsValid(rel))
        elog(ERROR, "relation became invalid during vacuum");
}
```

**测试 SQL**:

```sql
-- 准备
CREATE TABLE foo (id int);
SELECT injection_points_attach('vacuum-rel-force-invalid', 'error');

-- 触发
VACUUM foo;
-- ERROR:  relation became invalid during vacuum (forced by injection point)

-- 清理
SELECT injection_points_detach('vacuum-rel-force-invalid');
```

---

## 十三、源码速查

| 关注点 | 源码位置 |
| --- | --- |
| 头文件(宏与 API 声明) | `src/include/utils/injection_point.h` |
| 注入点实现 | `src/backend/utils/misc/injection_point.c` |
| `IS_INJECTION_POINT_ATTACHED` 宏 | `src/include/utils/injection_point.h:IS_INJECTION_POINT_ATTACHED` |
| `IsInjectionPointAttached` 实现 | `src/backend/utils/misc/injection_point.c:IsInjectionPointAttached` |
| 共享内存扫描入口 | `src/backend/utils/misc/injection_point.c:InjectionPointCacheRefresh` |
| 模式 1 实例:`slot-timeout-inval` | `src/backend/replication/slot.c:DetermineSlotInvalidationCause` |
| 模式 3 实例:`gin-leave-leaf-split-incomplete` | `src/backend/access/gin/ginbtree.c:ginFinishSplit` |
| GIN incomplete split 修复函数 | `src/backend/access/gin/ginbtree.c:ginFinishOldSplit` |
| GIN incomplete split 判定宏 | `src/include/access/ginblock.h:GinPageIsIncompleteSplit` |
| 模式 2 实例:`heap_update-before-pin` | `src/backend/access/heap/heapam.c:heap_update` |
| 模式 2 实例:`backend-initialize-v2-error` | `src/backend/tcop/backend_startup.c:BackendInitialize` |
| 临界区实例:`multixact-create-from-members` | `src/backend/access/transam/multixact.c:MultiXactIdCreateFromMembers` |
| 测试框架 | `src/test/modules/injection_points/` |
| `injection_points_set_local()` | `src/test/modules/injection_points/injection_points.c:injection_points_set_local` |

---

## 十四、参考

- 配套前文:[PostgreSQL 18 Injection Point 完整指南](https://growdu.github.io/blog/db/postgresql/postgresql-injection-points/)
- PG 源码:`~/cwork/postgres`
- 关键实例源码:
  - `src/backend/replication/slot.c:DetermineSlotInvalidationCause` —— 模式 1 经典
  - `src/backend/access/gin/ginbtree.c:ginFinishSplit` —— 模式 3 经典
  - `src/backend/access/transam/multixact.c:MultiXactIdCreateFromMembers` —— 临界区模式
