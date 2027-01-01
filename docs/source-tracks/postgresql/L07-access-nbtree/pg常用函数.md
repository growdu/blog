---
description: "PG 常用函数：DefineCustom*Variable、RegisterBackgroundWorker 的注册机制，nextval 系列、generate_series、date_trunc/to_char、string_agg、regexp_replace、jsonb 的实现与坑。"
---
# pg常用函数

这篇把两类「常用函数」摊开讲：一类是扩展开发时用来挂参数、挂后台进程的注册类函数；
另一类是日常 SQL 里天天用、但行为容易记错的内建函数。

每个函数都落到 PostgreSQL 18（源码 `REL_18_7`，commit `f5c41f6`）的具体位置上，行号逐个核过。

边界条件说在前面：本文只对 PG 18 成立。12、13、14 上函数名大体一致，但文件位置动过好几轮。

PG 18 里 `nextval()` 在 `src/backend/commands/sequence.c`（PG 12 及更早在 `src/backend/utils/adt/sequence.c`）。

`generate_series(int,int)` 在 `src/backend/utils/adt/int.c`，而 `src/backend/utils/adt/tablefunc.c` 这个文件在 PG 18 已经不存在了。

照老文章 grep 会扑空。

## DefineCustom*Variable

在 PostgreSQL 扩展开发中，DefineCustom*Variable 系列函数用于 注册自定义 GUC（Grand Unified Configuration）参数。

```c
DefineCustomBoolVariable(...)
DefineCustomIntVariable(...)
DefineCustomStringVariable(...)
DefineCustomEnumVariable(...)
DefineCustomRealVariable(...)
```
注册之后就可以像原生的guc参数一样修改。

```sql
ALTER SYSTEM
SET
SHOW
```
```c
DefineCustomEnumVariable("pglogical.conflict_log_level",
							 gettext_noop("Sets log level used for logging resolved conflicts."),
							 NULL,
							 &pglogical_conflict_log_level,
							 LOG,
							 server_message_level_options,
							 PGC_SUSET, 0,
							 NULL, NULL, NULL);
```
```sql
postgres=# show pglogical.conflict_log_level;
 pglogical.conflict_log_level 
------------------------------
 log
(1 row)
```
采用hook函数机制实现：

- check_hook 检查参数是否合法
- assign_hook 参数改变时执行
- show_hook 自定义show输出

### 这五个函数在源码里的位置

PG 18 里它们全在 `src/backend/utils/misc/guc.c`：

| 函数 | PG 18 位置 |
| --- | --- |
| `DefineCustomBoolVariable` | `src/backend/utils/misc/guc.c:DefineCustomBoolVariable` |
| `DefineCustomIntVariable` | `src/backend/utils/misc/guc.c:DefineCustomIntVariable` |
| `DefineCustomRealVariable` | `src/backend/utils/misc/guc.c:DefineCustomRealVariable` |
| `DefineCustomStringVariable` | `src/backend/utils/misc/guc.c:DefineCustomStringVariable` |
| `DefineCustomEnumVariable` | `src/backend/utils/misc/guc.c:DefineCustomEnumVariable` |

顺带一提，PG 18 把 GUC 的静态表拆了出去：原生参数清单在 `src/backend/utils/misc/guc_tables.c`，
`DateStyle` 就在 `src/backend/utils/misc/guc_tables.c:ConfigureNamesString`。
「去 guc.c 里找 DateStyle」这种老经验在 PG 18 已经不成立。

### 参数怎么读

`DefineCustomBoolVariable` 的完整签名：

```c
// src/backend/utils/misc/guc.c:5138-5147
DefineCustomBoolVariable(const char *name,
						 const char *short_desc,
						 const char *long_desc,
						 bool *valueAddr,
						 bool bootValue,
						 GucContext context,
						 int flags,
						 GucBoolCheckHook check_hook,
						 GucBoolAssignHook assign_hook,
						 GucShowHook show_hook)
```

`valueAddr` 是你进程里那个变量的地址，GUC 框架直接读写它，所以 hook 里能立刻拿到新值。
`context` 决定谁能改它：`PGC_USERSET` 谁都能改，`PGC_SUSET` 要 superuser，
`PGC_POSTMASTER` 只能在启动阶段改。

**坑**：`PGC_POSTMASTER` 的自定义变量如果不是在 `shared_preload_libraries` 加载阶段注册的，
会直接 `elog(FATAL)`，连接都来不及建立。检查在 `init_custom_variable()`（`src/backend/utils/misc/guc.c:init_custom_variable`）里：

```c
// src/backend/utils/misc/guc.c:4893-4895
	if (context == PGC_POSTMASTER &&
		!process_shared_preload_libraries_in_progress)
		elog(FATAL, "cannot create PGC_POSTMASTER variables after startup");
```

同一处还有一条：`GUC_LIST_QUOTE` 标志的自定义变量是被禁止的，
原因写在 `src/backend/utils/misc/guc.c:init_custom_variable`——扩展没加载时这类值没法安全地 dump 或还原。

### 怎么验证注册成功了

```sql
SELECT name, setting, context FROM pg_settings WHERE name LIKE 'pglogical.%';
```

坑：自定义 GUC 只存在于**加载了这个扩展的会话**里。
在没装扩展的连接上 `SHOW pglogical.conflict_log_level` 会报
`unrecognized configuration parameter`，不是「取不到值」，是「不认识这个名字」。

## RegisterBackgroundWorker

RegisterBackgroundWorker() 是 PostgreSQL Background Worker Framework 的核心注册函数，用来在 postmaster 启动阶段注册后台进程。很多扩展（例如 pglogical）都会使用它创建自己的 worker。

### 源码位置与调用时机

PG 18 里它在 `src/backend/postmaster/bgworker.c:RegisterBackgroundWorker`。
函数头的注释把约束写得很清楚：只能从 postmaster 进程本身，或者从
`shared_preload_libraries` 里模块的 `_PG_init` 中直接调用，否则不生效。

被 `RegisterBackgroundWorker()` 记下来的结构体是 `BackgroundWorker`
（定义在 `src/include/postmaster/bgworker.h:BackgroundWorker`），其中 `bgw_start_time`
决定 worker 什么时候被拉起来，取值见 `BgWorkerStart_PostmasterStart`：

| 枚举值 | 含义 |
| --- | --- |
| `BgWorkerStart_PostmasterStart` | postmaster 一启动就起 |
| `BgWorkerStart_ConsistentState` | 达到一致状态后起 |
| `BgWorkerStart_RecoveryFinished` | 回放结束后起（备库常用） |

**取舍**：静态注册（`RegisterBackgroundWorker`）和动态注册
（`RegisterDynamicBackgroundWorker`，在 `src/backend/postmaster/bgworker.c:RegisterDynamicBackgroundWorker`）只能选一个。

动态注册可以在普通 backend 里调用，代价是 worker 进程不随 postmaster 存活，
postmaster 重启后要自己再注册一遍。

静态注册省心，但要求扩展必须进 `shared_preload_libraries`。

### 坑与校验

坑一：忘了设 `bgw_library_name` 和 `bgw_function_name`。
这两个字段指明 worker 要加载哪个库、调哪个入口函数，缺一个 worker 起不来。

坑二：`bgw_notify_pid` 传 0 表示不通知。它填成某个 backend 的 pid 时，
那个 backend 会收到 SIGUSR1，用来感知 worker 启停。

校验方式：启动后看日志里有没有 `background worker "xxx" exited`，
再查 `pg_stat_activity` 里 `backend_type` 为 `client backend` 之外的行。

## nextval / currval / setval：序列的三个面

这三个是 PostgreSQL 里最常用、也最容易被误解的一组函数。它们在 PG 18 里住在
`src/backend/commands/sequence.c`——**不在** `src/backend/utils/adt/sequence.c`，
那个位置是 PG 12 及更早的。

| SQL 函数 | C 入口 | PG 18 位置 |
| --- | --- | --- |
| `nextval(regclass)` | `nextval_oid` | `src/backend/commands/sequence.c:nextval_oid` |
| `currval(regclass)` | `currval_oid` | `src/backend/commands/sequence.c:currval_oid` |
| `setval(regclass, bigint)` | `setval_oid` | `src/backend/commands/sequence.c:setval_oid` |
| `setval(regclass, bigint, boolean)` | `setval3_oid` | `src/backend/commands/sequence.c:setval3_oid` |

目录里的映射写在 `src/include/catalog/pg_proc.dat` 起。
注意 `provolatile => 'v'`：这三个函数是 VOLATILE 的，优化器不会把结果常量折叠掉，
所以 `DEFAULT nextval('s')` 每次插入都会真的取一个新值。

### nextval 与缓存：为什么会跳号

`nextval()` 的真正干活的地方是 `nextval_internal()`，在 `src/backend/commands/sequence.c:nextval_internal`。

关键在于它一次不是取一个数，而是按 `CACHE` 取一批：

```c
// src/backend/commands/sequence.c:705-706
	last = next = result = seq->last_value;
	fetch = cache;
```

`cache` 来自序列的 `CACHE` 选项（`src/backend/commands/sequence.c:nextval_internal`）。
一批号取走后缓存在 backend 本地内存里（`elm->last` / `elm->cached`），
后续调用直接从内存里发号，不再碰共享页。

```c
// src/backend/commands/sequence.c:680-688
	if (elm->last != elm->cached)	/* some numbers were cached */
	{
		Assert(elm->last_valid);
		Assert(elm->increment != 0);
		elm->last += elm->increment;
		sequence_close(seqrel, NoLock);
		last_used_seq = elm;
		return elm->last;
	}
```

**取舍**：`CACHE 1` 不跳号，但每个连接要各自拿页锁，并发高时是热点。
`CACHE 100`（PG 10 之前的默认值）吞吐高得多，代价是 backend 一旦崩溃，
那一批没发出去的号就永久丢了，表现为**序列跳号**。

用 `CACHE 100` 换来的是并发度，跳号是它的必要代价——
序列的契约本来就是「不重复」，不是「连续」。

### currval 的 session 语义

`currval()` 读的是**当前会话**里那个序列的 `last_value`，不是全局最新值。

如果当前会话从没调用过 `nextval()`，它会直接报错：

```c
// src/backend/commands/sequence.c:895-899
	if (!elm->last_valid)
		ereport(ERROR,
				(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
				 errmsg("currval of sequence \"%s\" is not yet defined in this session",
						RelationGetRelationName(seqrel))));
```

这行报错在 `src/backend/commands/sequence.c:currval_oid`。
错误码是 `ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE`，语义就是「前置条件没满足」。

**坑**：在连接池场景下，「上一个请求用过 `currval`」不代表「这个请求能用」。
连接是复用的，session 语义跟着连接走。稳妥的做法是用 `RETURNING`：

```sql
INSERT INTO t (id) VALUES (DEFAULT) RETURNING id;
```

这比 `currval()` 可靠，因为它和这次插入在同一个事务、同一条语句里。

### setval 的第三个参数

`setval(seq, n)` 把序列的下一个值设成 `n`，**并且**把 `is_called` 置为 true，
也就是下次 `nextval()` 直接返回 `n`。

`setval(seq, n, false)` 则把 `is_called` 置为 false，
下次 `nextval()` 返回 `n`、再下一次返回 `n+1`。

两者的差别就是「n 本身算不算已经发出去」。两参数版本等价于 `setval(seq, n, true)`。

源码里三参数版本是 `setval3_oid()`，
它和两参数版本共用同一个内部函数 `do_setval()`（`src/backend/commands/sequence.c:do_setval`）。
注释写得很清楚：这个三参数形式「只给 pg_dump 用」，
是数据恢复时唯一能把 `is_called` 标志清掉的途径。

**坑**：把 `setval(seq, 100)` 当成「序列当前值是 100」是错的。
它表达的是「下一个 `nextval()` 返回 100」。
想表达「当前值是 100、下一个是 101」，要写 `setval(seq, 100, false)`。

## generate_series：SRF 到底怎么跑的

`generate_series()` 是 set-returning function（SRF）的教科书例子。
在 PG 18 里它按类型拆开了：

| 重载 | PG 18 位置 |
| --- | --- |
| `generate_series(int, int[, int])` | `src/backend/utils/adt/int.c:generate_series_int4` |
| `generate_series(bigint, bigint[, bigint])` | `src/backend/utils/adt/int8.c:generate_series_int8` |
| `generate_series(numeric, numeric[, numeric])` | `src/backend/utils/adt/numeric.c:generate_series_numeric` |
| `generate_series(timestamp, timestamp[, interval])` | `src/backend/utils/adt/timestamp.c:generate_series_timestamp` |

`src/backend/utils/adt/tablefunc.c` 这个文件在 PG 18 已经不存在了。

### SRF 的执行方式

SRF 有两种形态：物化成 tuplestore，或者每次调用吐一行。
`generate_series` 用的是后者，代码里靠 `FuncCallContext` 保存跨调用的状态。

第一次调用时建上下文，之后每次调用从上下文里取状态：

```c
// src/include/funcapi.h:307-309
#define SRF_FIRSTCALL_INIT() init_MultiFuncCall(fcinfo)
#define SRF_PERCALL_SETUP() per_MultiFuncCall(fcinfo)
```

`generate_series_int4` 的实现见 `src/backend/utils/adt/int.c:generate_series_int4`，
它把 `current` / `finish` / `step` 三个值挂在 `user_fctx` 上，
每算出一个值就 `SRF_RETURN_NEXT()` 一次。

代价是：SRF 是在 `FROM` 里被拉起来的，代价不在函数本身，
而在执行器的 `FunctionScan` 节点（`src/backend/executor/nodeFunctionscan.c:ExecFunctionScan`）。
行数多的时候（比如 `generate_series(1, 100000000)`），它就是一个巨大的 Nested Loop。

### 坑

坑一：`step` 不能为 0，源码里直接报错
（`src/backend/utils/adt/int.c:generate_series_step_int4` 的 `step size cannot equal zero`）。

坑二：规划器其实知道这个函数会返回多少行。
`generate_series_int4_support()` 在 `int.c:generate_series_int4_support`，
它给常量参数算出精确行数，让优化器能选更合适的 join 策略。
所以 `generate_series(1, 10)` 和 `generate_series(1, 1000000)` 的执行计划可能完全不同。

## date_trunc 与 to_char：时区和 DateStyle

### date_trunc 按哪个时区截断

`date_trunc(text, timestamp)` 和 `date_trunc(text, timestamptz)` 是两个不同的函数：

| SQL | C 入口 | PG 18 位置 |
| --- | --- | --- |
| `date_trunc(text, timestamp)` | `timestamp_trunc` | `src/backend/utils/adt/timestamp.c:timestamp_trunc` |
| `date_trunc(text, timestamptz)` | `timestamptz_trunc` | `src/backend/utils/adt/timestamp.c:timestamptz_trunc` |
| `date_trunc(text, timestamptz, text)` | `timestamptz_trunc_zone` | `src/backend/utils/adt/timestamp.c:timestamptz_trunc_zone` |

带时区的版本用的是**会话时区**，不是 UTC：

```c
// src/backend/utils/adt/timestamp.c:5105-5114
timestamptz_trunc(PG_FUNCTION_ARGS)
{
	text	   *units = PG_GETARG_TEXT_PP(0);
	TimestampTz timestamp = PG_GETARG_TIMESTAMPTZ(1);
	TimestampTz result;

	result = timestamptz_trunc_internal(units, timestamp, session_timezone);

	PG_RETURN_TIMESTAMPTZ(result);
}
```

**坑**：`date_trunc('day', now()::timestamptz)` 的「一天」是**本地时区**的一天。

同一个 UTC 瞬间，在 `SET TimeZone='UTC'` 和 `SET TimeZone='Asia/Shanghai'` 下截断结果差 8 小时。

按自然日做报表时，要固定写 `date_trunc('day', ts AT TIME ZONE 'UTC')` 或者用三参数版本。

### to_char 走的是模板，不是 DateStyle

`to_char()` 的输出由模板串完全决定，和 `DateStyle` 无关。
模板关键字表 `DCH_keywords` 在 `src/backend/utils/adt/formatting.c:DCH_keywords`。

| SQL | C 入口 | PG 18 位置 |
| --- | --- | --- |
| `to_char(timestamp, text)` | `timestamp_to_char` | `src/backend/utils/adt/formatting.c:timestamp_to_char` |
| `to_char(timestamptz, text)` | `timestamptz_to_char` | `src/backend/utils/adt/formatting.c:timestamptz_to_char` |

带时区的版本先用 `timestamp2tm()` 把时间戳换算成会话时区的墙上时间，再套模板
（`src/backend/utils/adt/formatting.c:timestamptz_to_char`）。

`DateStyle` 影响的是日期时间**类型输出成文本**时的默认格式，
影响 `to_char()` 模板本身。两者别混。

但模板里写 `Month`（英文月份全称）就会牵扯到 locale：
`to_char` 用的是 `localized_full_months`，
这份表由 `cache_locale_time()`（`src/backend/utils/adt/pg_locale.c:cache_locale_time`）按 `lc_time` 缓存。

**坑**：`to_char(ts, 'Month')` 的输出随 `lc_time` 变。
要在报表里做字符串比对，用 `FMMonth` 之外更稳的做法是数字化的 `'MM'`。

## 聚合函数里的 ORDER BY：string_agg 与 array_agg

`string_agg()` 的转型函数是 `string_agg_transfn()`，在 `src/backend/utils/adt/varlena.c:string_agg_transfn`。
它的 transition type 被声明成 `internal`，源码里有解释：

```c
// src/backend/utils/adt/varlena.c:5495-5498
	/*
	 * The transition type for string_agg() is declared to be "internal",
	 * which is a pass-by-value type the same size as a pointer.
	 */
```

`array_agg()` 的对应实现是 `array_agg_transfn()`，在 `src/backend/utils/adt/array_userfuncs.c:array_agg_transfn`，
同样用 `internal`（注释在 `array_agg_transfn()`）。

### ORDER BY 写在哪一层

聚合里的 `ORDER BY` 不是聚合函数的参数，是**聚合节点**的一个子句。
执行器在 `build_pertrans_for_aggref()`（`src/backend/executor/nodeAgg.c:build_pertrans_for_aggref`）里决定要不要排序：

```c
// src/backend/executor/nodeAgg.c:4273-4279
	else
	{
		sortlist = aggref->aggorder;
		numSortCols = list_length(sortlist);
		numDistinctCols = 0;
		pertrans->aggsortrequired = (numSortCols > 0);
	}
```

也就是说：**聚合里写了 `ORDER BY`，执行器就得先给输入行排一次序**。
这是实打实的一次 sort，不是零成本的语法糖。

```sql
-- 对的写法
SELECT string_agg(name, ', ' ORDER BY created_at) FROM t;
-- 不写 ORDER BY，顺序未定义
SELECT string_agg(name, ', ') FROM t;
```

**坑**：`array_agg()` 同理。不写 `ORDER BY` 时，元素顺序取决于执行计划——
并行计划、分区表扫描、索引扫描走出来的顺序都不一样。
把 `array_agg` 的结果直接拿去算哈希或者做签名，就会得到不稳定的值。

**取舍**：聚合里的 `ORDER BY` 换来的是确定性，代价是一次额外的 sort。
数据量大时，把排序下推到索引（让扫描本身就是有序的）更划算，
执行器里 `aggpresorted` 这个标记就是干这个的。

## regexp_replace：四参数时的歧义

`regexp_replace()` 在目录里注册了五个重载（`src/include/catalog/pg_proc.dat` 起），
其中最容易踩的是四参数形式：

| 参数个数 | 含义 |
| --- | --- |
| `(text, text, text)` | 替换第一处，不带选项 |
| `(text, text, text, text)` | 第四个是**选项串**（如 `'g'`、`'i'`） |
| `(text, text, text, int4, int4)` | 第四个是**起始位置**，第五个是替换次数 |
| `(text, text, text, int4, int4, text)` | 再加选项串 |

问题是 `regexp_replace(s, p, r, '2')` 这种写法：第四个参数既可能是选项串，
也可能是起始位置。PG 的解法是看类型：第四个参数是 UNKNOWN 类型（字符串字面量）时，
优先按选项串解析；解析发现它长得像数字，就报一个带提示的错误。

```c
// src/backend/utils/adt/regexp.c:666-672
	/*
	 * regexp_replace() with four arguments will be preferentially resolved as
	 * this form when the fourth argument is of type UNKNOWN.  However, the
	 * user might have intended to call textregexreplace_extended_no_n.  If we
	 * see flags that look like an integer, emit the same error that
	 * parse_re_flags would, but add a HINT about how to fix it.
	 */
```

错误提示在 `src/backend/utils/adt/regexp.c:textregexreplace`，它明确告诉你把第四个参数显式 cast 成 integer。

**校验**：写四参数形式时，把选项串写成字面量（`'g'`）而不是变量。
写成变量就变成 UNKNOWN，歧义就回来了。

## jsonb：存储形态与 -> / ->>

### jsonb 存的是什么

`json` 存的是原始文本，`jsonb` 存的是解析后的二进制结构。
顶层结构定义在 `src/include/utils/jsonb.h:vl_len_`：

```c
// src/include/utils/jsonb.h:212-216
typedef struct
{
	int32		vl_len_;		/* varlena header (do not touch directly!) */
	JsonbContainer root;
} Jsonb;
```

`JsonbContainer`（`src/include/utils/jsonb.h:JsonbContainer`）的 header 里既有元素个数，也有
scalar / object / array 三个标志位，后面跟一个 `JEntry` 数组，子节点的数据排在数组之后。

因为是二进制结构，**对象的键是排序存放的**，
`getKeyJsonValueFromContainer()`（`src/backend/utils/adt/jsonb_util.c:getKeyJsonValueFromContainer`）用二分查找定位键：

```c
// src/backend/utils/adt/jsonb_util.c:421-427
	baseAddr = (char *) (children + count * 2);
	stopLow = 0;
	stopHigh = count;
	while (stopLow < stopHigh)
	{
		uint32		stopMiddle;
		int			difference;
```

代价是 `jsonb` 的键顺序**不保证**是你写进去的顺序。
需要保序就用 `json` 类型。

### -> 和 ->> 的区别

| 运算符 | C 入口 | PG 18 位置 | 返回 |
| --- | --- | --- | --- |
| `->` | `jsonb_object_field` | `src/backend/utils/adt/jsonfuncs.c:jsonb_object_field` | `jsonb` |
| `->>` | `jsonb_object_field_text` | `src/backend/utils/adt/jsonfuncs.c:jsonb_object_field_text` | `text` |

两个函数的差别只有一处，但是很要命：
`->>` 在取到的值是 JSON `null` 时返回 **SQL NULL**，`->` 则返回 jsonb 的 `null`。

```c
// src/backend/utils/adt/jsonfuncs.c:915-918
	if (v != NULL && v->type != jbvNull)
		PG_RETURN_TEXT_P(JsonbValueAsText(v));

	PG_RETURN_NULL();
```

这段判断在 `src/backend/utils/adt/jsonfuncs.c:jsonb_object_field_text`。
`->` 那边没有这个判断，所以 JSON `null` 和 SQL NULL 会被 `->` 混成同一个东西。

另外，两个函数在根节点不是对象时都返回 NULL 而不是报错
（`src/backend/utils/adt/jsonfuncs.c:jsonb_object_field` 的 `JB_ROOT_IS_OBJECT` 判断）。

### jsonb_build_object 怎么造对象

`jsonb_build_object()` 的入口在 `src/backend/utils/adt/jsonb.c:jsonb_build_object`，
真正干活的是 `jsonb_build_object_worker()`（`src/backend/utils/adt/jsonb.c:jsonb_build_object_worker`）。

参数必须**成对**：键和值交替，数量为奇数会报错
（检查在 `src/backend/utils/adt/jsonb.c:jsonb_build_object_worker`）。键不允许为 NULL，值允许。

```sql
SELECT jsonb_build_object('id', 1, 'name', 'x');
```

坑：不要用 `jsonb_build_object('id', 1, 'name')` 这种奇数个参数，
也不要把顺序写成值在前键在后——那会造出 `{"1": "id", "x": "name"}` 这种反过来的对象，
而且**不会报错**。这种错误在数据入库之后很难被发现。

## 小结

这批函数的共同点：名字简单，行为有边界。

- **注册类**（`DefineCustom*Variable`、`RegisterBackgroundWorker`）：
  价值在扩展侧，坑在调用时机——`PGC_POSTMASTER` 要 preload，静态 worker 要 postmaster 进程。
- **序列类**（`nextval`/`currval`/`setval`）：`currval` 是 session 语义，`setval` 第三个参数决定「发没发过」。
- **SRF**（`generate_series`）：行数是真实成本，规划器其实知道它有多少行。
- **时间类**（`date_trunc`/`to_char`）：截断按会话时区，`to_char` 不看 `DateStyle`，但看 `lc_time`。
- **聚合类**（`string_agg`/`array_agg`）：聚合里的 `ORDER BY` 会真的排一次序。
- **jsonb**：键有序存放所以 `->` 是二分查找，但 `->` 和 `->>` 对 JSON `null` 的处理不一样。

想确认某个行为到底是什么，去 `pg_proc.dat` 查它的 `prosrc`，
再去对应的 C 文件里看实现——这是最快的一条路。
