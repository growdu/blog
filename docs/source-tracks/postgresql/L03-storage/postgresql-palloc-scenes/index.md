---
description: "把一台跑着的 PostgreSQL 18.7 当成账本：pg_backend_memory_contexts 的飞行中快照、work_mem 两档排序的真实差距、1GB 少一字节的分配天花板、50MB 泄漏与每行回收的对照人生、type 列里的四种分配器——六个现场对着 REL_18_7 源码逐一落地。"
tldr: "palloc 不是 malloc：分配时带着上下文标签，上下文决定寿命——查询结束、语句结束、每行结束、出错、断连各有一条回收线；work_mem 是每个排序/哈希节点的预算；单次分配上限 1GB-1；aset/slab/bump/generation 四种分配器各有主张。"
difficulty: 3
---

# 内存分配：六个现场与源码对照

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,在一台真跑的 PostgreSQL 18.7 上以六个运行现场对照 REL_18_7 源码,拆 palloc/MemoryContext 的分配、限额、回收与分配器谱系 | 2026-12-16 |

> 「内存分配机制」四个字，可以背十遍概念，也可以——把一台跑着的
> 数据库当账本，每一笔进出都拍下来。本文与[共享内存：六个现场与源码对照](../postgresql-shmem-scenes/index.html)
> 是姊妹篇：那篇讲所有 backend 共享的内存，这篇讲每个 backend 私有的
> 内存——你执行的每一条 SQL，它的中间结果都从这套机制里过。前置：
>
> - [pg内存管理](../mm/pgsql内存管理.md)——MemoryContext 树与 palloc 实现的结构走查，本文不重复的细节以那篇为准
> - [PostgreSQL 内存管理：一片共享内存，三座分配器，一座缓冲池](../postgresql-memory-management/index.html)——共享与私有的全景分层
> - [缓冲区管理](../learning-path/05-buffer-manager.md)——共享侧最大的住户；本文的排序实验会把它牵出来

## 0. 钩子：两行几乎一样的 EXPLAIN

同一条排序 SQL，同一个 220 MB 的表，只差一个参数：

```text
work_mem = '1MB'    →  Sort Method: external merge  Disk: 126256kB
work_mem = '512MB'  →  Sort Method: quicksort  Memory: 262367kB
```

前者往磁盘倒了一个 126 MB 的临时文件，慢了一倍；后者把 260 MB
数据全装在内存里。中间发生了什么、内存账本上各记了哪几笔、谁在
什么边界上清账——这就是「内存分配机制」的全部内容。以下六个现场，
逐笔对回 REL_18_7 源码。

## 1. 第一幕 账本：你的后端有一张随时可查的内存地图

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
 Type information cache  | AllocSet |     2 |       24624
 GUCMemoryContext        | AllocSet |     2 |       24576
 Operator lookup cache   | AllocSet |     2 |       24576
```

这就是进程私有内存的树状地图：`TopMemoryContext` 是根
（`level 1`，99 KB），往下的 `level 2` 各管一摊——缓存、时区表、
消息缓冲、WAL 组装。`type` 列的四种取值在第六幕展开。这张视图
看的是**当前后端自己**（`src/backend/utils/adt/mcxtfuncs.c:183`
的 `pg_get_backend_memory_contexts`），没有别的会话。

### 1.2 飞行中快照：隔壁会话的账本

看不到别的会话？有一扇窗：`pg_log_backend_memory_contexts(pid)`
把**指定后端**的整棵树倒进服务器日志
（`src/backend/utils/adt/mcxtfuncs.c:264`）。让它发挥的姿势是：
让目标会话跑一条重查询，观察者在半路按快门。

后台会话 D 跑一个大排序（512 MB 预算），我们掐着表拍：

```text
2026-12-16 22:19:46 EST LOG:  logging memory contexts of PID 98483
LOG:  level: 1; TopMemoryContext: 132224 total in 6 blocks; 32280 free (16 chunks); 99944 used
LOG:  level: 4; ExecutorState: 32768 total in 3 blocks; 11952 free (3 chunks); 20816 used
LOG:  level: 5; TupleSort main: 50339888 total in 2 blocks; 408 free (0 chunks); 50339480 used
LOG:  level: 6; TupleSort sort: 8192 total in 1 blocks; 7952 free (0 chunks); 240 used
```

查询执行到一半的树，多出了整条「查询枝」：`ExecutorState`（执行
器总管）挂在深处，它下面的 `TupleSort main` 已经吃进 50 MB——
还在长，目标是装下全部待排元组。**这 50 MB 不是从 TopMemoryContext
里抠的，是一棵刚出生的子树在自留地里长**。排完了再看：查询枝整棵
消失，树回到 1.1 的基线——`level 4/5/6` 那几行找不到了。

对照拍法还顺带验证了它的防呆：对着一个已经退出的 PID 调用，返回
的不是报错而是警告
（`src/backend/utils/adt/mcxtfuncs.c:293`，`PID %d is not a
PostgreSQL server process`）——方便上层用结果集循环逐个试。

### 1.3 这棵树为什么长这样

树状结构的全部意义在**寿命**：每个节点是一个 `MemoryContext`，
palloc 时显式指定（或继承当前）上下文，等于给这笔内存贴了标签——
「我跟我的上下文同生共死」。将来某天整个上下文一次性 `MemoryContextReset`
或 `MemoryContextDelete`，它名下的每一笔分配不分青红皂白全部回收，
**不需要逐个 free**。这就是 PG 内存管理的核心主张：泄漏只能发生在
「贴错标签」的分配上，而标签是一次性设定、结构上强制的。

至于排序为什么有独门院子：`tuplesort.c:658-661` 明写
了它要一个「活过多次复位」的专用上下文：

```c
// src/backend/utils/sort/tuplesort.c:653-659
	/*
	 * Memory context surviving tuplesort_reset.  This memory context holds
	 * data which is useful to keep while sorting multiple similar batches.
	 */
	maincontext = AllocSetContextCreate(CurrentMemoryContext,
										"TupleSort main",
										ALLOCSET_DEFAULT_SIZES);
```

日志里那个 `TupleSort main` 的名字，就是这里的第二个实参。

## 2. 第二幕 work_mem：126 MB 的外溢与 260 MB 的内存

### 2.1 两档现场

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

外溢那档，`log_temp_files=0` 在日志里留了铁证：

```text
LOG:  temporary file: path "base/pgsql_tmp/pgsql_tmp98414.0", size 129286144
```

**126256 kB 与 129286144 字节，两个数字除以 1024 严丝合缝**——
EXPLAIN 里的 Disk 数就是这些临时文件的总账。临时文件的记账出口
在 `src/backend/storage/file/fd.c:1543`。

### 2.2 源码里的预算线

`work_mem` 不是「这个会话能用多少内存」，而是**每个排序/哈希节点
各领一份的预算**：一条 SQL 里有三个 Sort 节点，就是三份
`work_mem`；并行排序再除以 worker 数。排序的预算被记在
`TupleSort main` 的账上，每进一批元组扣一次，扣到没钱就走外溢：

- 内存里放得下：数组就地增长（`src/backend/utils/sort/tuplesort.c:1052`
  的 `grow_memtuples`），装满后一次快排，EXPLAIN 里就是 `quicksort`；
- 放不下：把已排好的段倒进 `LogicalTape` 临时文件，最后多路归并，
  就是 `external merge`（字面来源
  `src/backend/utils/sort/tuplesort.c:2556`）。

顺带把两个常见误解钉掉。其一，`LIMIT 5` 的排序走的是第三条路
`top-N heapsort`（只维护 5 个元素的堆，几乎不吃预算）——所以
「小 LIMIT 也会外溢」通常是错觉。其二，哈希类算子的预算是
`work_mem × hash_mem_multiplier`（默认 2），明码在
`src/backend/executor/nodeHash.c:3621-3627` 的
`get_hash_memory_limit`：

```c
// src/backend/executor/nodeHash.c:3621-3627
size_t
get_hash_memory_limit(void)
{
	double		mem_limit;

	/* Do initial calculation in double arithmetic */
	mem_limit = (double) work_mem * hash_mem_multiplier * 1024.0;
```

调优时给排序和给哈希留的余量，要按两条线分别算。

## 3. 第三幕 天花板：1GB 少一字节

### 3.1 现场边界

单次 palloc 有个硬上限。在 psql 里逼近它：

```sql
SELECT length(repeat('x', 1073741819));   -- 成功,返回 1073741819
SELECT repeat('x', 1073741820);           -- 失败
ERROR:  requested length too large
```

1073741819 = 2³⁰ − 5。加上 text 头部 4 字节，结果是
1073741823 = 2³⁰ − 1——**正好是天花板本身**。再多 1 字节，
`repeat` 自己的预检查先拦下（`requested length too large`，
SQL 函数层的礼貌版本）。

绕过函数预检查、直接怼分配器的口子也拍到了。本文带的演示扩展
`palloc_demo` 有个裸探针 `palloc_raw(bytes)`，一个不设防的
`palloc`：

```text
SELECT palloc_raw(1073741824);
ERROR:  invalid memory alloc request size 1073741824
```

这条报错就是分配器本层的最后防线，全文只有一行
（`src/backend/utils/mmgr/mcxt.c:1178-1181`）：

```c
// src/backend/utils/mmgr/mcxt.c:1177-1181
void
MemoryContextSizeFailure(MemoryContext context, Size size, int flags)
{
	elog(ERROR, "invalid memory alloc request size %zu", size);
}
```

谁守着它：palloc 入口
（`src/backend/utils/mmgr/mcxt.c:1346`）在分配前先对天花板
做检查，超线就调上面这个函数。天花板的定义在
`src/include/utils/memutils.h:40`，为什么偏偏是 1GB，注释里
有正解：

```c
// src/include/utils/memutils.h:31-40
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

上限不是拍脑袋：varlena（text/bytea 等变长类型）的头部字段宽度
只能表达 1GB， datatype 们也都默认「可分配就能装进变长头」。
真要更大，走 `MemoryContextAllocHuge()` 那条放宽通道。

生产上撞到这一层的样子是「字段太大导致查询炸」：`string_agg`、
数组、大 json 的累计值过了 1 GB 就是这条——它不看
`work_mem`，是写死的类型边界。

## 4. 第四幕 泄漏：50 MB 住进 TopMemoryContext

「泄漏」在 PG 里不是抽象概念，是可以在账本上逐字节看见的。还是
那个演示扩展，两个探针函数：`palloc_top(bytes)` 把分配显式搬进
`TopMemoryContext`，`palloc_local(bytes)` 在当前上下文里分配。
一个会话从头跑到尾（**必须同一个会话**——每个 psql 连接一棵
独立的树）：

```sql
SELECT total_bytes FROM pg_backend_memory_contexts WHERE name='TopMemoryContext';
-- 99456
SELECT palloc_top(52428800);   -- 每次往根上挂 50MB
SELECT palloc_top(52428800);
SELECT total_bytes FROM pg_backend_memory_contexts WHERE name='TopMemoryContext';
-- 104957152   (99456 + 100MB,一分不差)
```

之后无论这条会话再跑多少条 SQL、报多少次错，这 100 MB 都在账上
——贴了「根上下文」标签的内存，只有**进程退出**一条回收线：

```text
\q 退出后重连
SELECT total_bytes FROM pg_backend_memory_contexts WHERE name='TopMemoryContext';
-- 99456   干干净净
```

这就是内核开发里「贴错标签」的经典事故形态：本想在查询上下文里
临时存个结构，抄了别处 `MemoryContextSwitchTo(TopMemoryContext)`
的样板忘了切回来——每个查询漏 50 MB，长会话不出半天就 OOM。
`shared_preload_libraries` 里的第三方扩展是重灾区，定位工具就是
第一幕那张账本：看哪个上下文在长，就知道是哪类代码在漏。

补一个对照组细节：在泄漏存在的前提下触发一次分配报错
（`palloc_raw(1073741824)` 的 ERROR），账本分毫不动——错误只清
查询期上下文，动不了根上的存量。这个不对称下一幕细说。

## 5. 第五幕 对照组：每行一份的干净内存

同一个 `palloc`，换个上下文标签，命运完全不同。后台会话 D 跑
这样一条查询——15 行，每行先泄 50 MB 再睡 1 秒，给我们留足
拍照时间：

```sql
SELECT palloc_local(52428800), pg_sleep(1) FROM generate_series(1,15);
```

飞行中快门（第一幕的拍法）：

```text
LOG:  level: 4; ExecutorState: 32816 total in 3 blocks; 7352 free (7 chunks); 25464 used
LOG:  level: 4; ExprContext: 52437040 total in 2 blocks; 7744 free (0 chunks); 52429296 used
```

读这两行的正确姿势：查询已经执行到第 7 行左右，**累计申请了
约 350 MB**，但账本上只有 50 MB——它们都进了 `ExprContext`
（执行器的按行上下文），**每行结束时被整体重置**，块保留给下一行
复用。执行器在行边界成规模地干这件事：`ResetExprContext` 就是一行
宏（`src/include/executor/executor.h:646-647`），整个执行器有
五十多处调用（比如 `src/backend/executor/nodeAgg.c:2932`，
聚合器每组结束清一次）。

```sql
-- 查询跑完后,同一会话再看:
SELECT name FROM pg_backend_memory_contexts WHERE name LIKE 'Executor%';
-- (0 rows)   查询枝整棵消失,.ExprContext 随之而去
```

这就是 SQL 函数「每行都拿到干净内存」的全部机制——你在 PL/pgSQL
里随手 `PERFORM` 的每一行中间结果，其实都住在这间每行打扫一次的
屋子里。而查询本身的生命终点还有一道总闸：portal 出栈时整棵删除
（`src/backend/utils/mmgr/portalmem.c:605`，
`MemoryContextDelete(portal->portalContext)`）——查询枝、
`ExecutorState`、`ExprContext`、`TupleSort` 一锅端。

出错的那条回收线走的是同一批上下文，只是入口不同：事务回滚先切到
一间专门的「急救室」干活（`src/backend/access/transam/xact.c`
的 `AtAbort_Memory`，切进 `TransactionAbortContext`——1.1 基线里
那个 32 KB 的小户，就是在为崩溃时刻待命），然后按 portal 出栈的
同一套逻辑清查询枝。第四幕那个「报错不清根上存量」的对照组，
正是这套分层的结果：**标签决定寿命，寿命到了不分好坏全部回收**。

## 6. 第六幕 动物园：type 列里的四种分配器

### 6.1 现场点名

第一幕的账本里 `type` 列只有 `AllocSet`，那是因为基线太安静。
全类型点名：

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

一个平平无奇的空闲会话里就住着三种。`type` 列的取值是上下文创建
时选的分配器，视图按类型逐一翻译（`src/backend/utils/adt/mcxtfuncs.c:146-161`）。

### 6.2 四种主张

| 分配器 | 主张 | 本机住户 | 源码 |
| --- | --- | --- | --- |
| AllocSet | 通用：变长块 + 空闲链表，palloc/pfree/reset 都行 | 几乎一切上下文 | `src/backend/utils/mmgr/aset.c:993` |
| Bump | 只增不清：无块头开销，最省最快，只能整体重置 | `Caller tuples`（排序的元组搬运） | `src/backend/utils/mmgr/bump.c:131` |
| Generation | 按代回收：块攒满一「代」一起退役 | `tuplestore tuples` | `memutils.h:140` 声明，`tuplestore.c:277` |
| Slab | 固定尺寸：每块等大，零碎片 | 逻辑解码（本会话看不到） | `reorderbuffer.c:346-351`、`radixtree.h:1846` |

选型逻辑写在这些分配器的头注释里。Bump 的自我介绍
（`src/backend/utils/mmgr/bump.c`）说得很直白：它最适合「短命、
引用范围小」的内存——没有块头，快且省，代价是**单个 pfree 不可用**
（没有块头就没法单独回收），谁乱 pfree 直接 ERROR。Slab 则专收
「一次分配、成千上万、每个等大」的住户——逻辑解码的变更缓冲
（`src/backend/replication/logical/reorderbuffer.c:346-351`）
和 radix 树节点（`src/include/lib/radixtree.h:1846`）都是它的
典型用户。

AllocSet 本尊也值得多看一眼，它是默认选项、也是四者里唯一
「什么都能干」的：小分配走空闲链表
（`src/backend/utils/mmgr/aset.c:85` 的 `ALLOC_CHUNK_LIMIT`），
超大分配绕过块管理单走 malloc
（`src/backend/utils/mmgr/aset.c:722` 的 `AllocSetAllocLarge`）。
第五幕 ExprContext「每行重置后块保留复用」的省心，就是它的
`MemoryContextReset` 语义。

### 6.3 选型的启示

四种分配器对应四种内存形态，这套「按寿命和形状选分配器」的思路
在扩展开发里同样适用：批量固定大小的对象用 Slab，只增不清的
批次用 Bump，默认拿不准就 AllocSet。选错的代价不是崩，是碎——
碎片化在账本上看不见（每行数字都正常），只有 `Grand total` 那行
和操作系统的 RSS 对不上号时才浮出水面。

## 7. 六幕速查

| 幕 | 现场 | 源码对应 |
| --- | --- | --- |
| 账本 | 视图基线；隔壁会话飞行中 50 MB | `mcxtfuncs.c:183`、`mcxtfuncs.c:264` |
| work_mem | external merge 126256kB / quicksort 262367kB | `tuplesort.c:1052`、`tuplesort.c:2556`、`nodeHash.c:3627` |
| 天花板 | 1073741819 成功；palloc_raw 撞线 | `memutils.h:40`、`mcxt.c:1178-1181` |
| 泄漏 | TopMemoryContext 99KB→104957152 | `mcxt.c:1346`（palloc 入口） |
| 对照组 | 15×50MB 只剩一个 50MB 的 ExprContext | `executor.h:646`、`portalmem.c:605` |
| 动物园 | Caller tuples=Bump；tuplestore tuples=Generation | `mcxtfuncs.c:146-161`、`bump.c:131` |

带走三句话：**palloc 带标签，标签定寿命**——查询枝、每行、根、
进程退出，四条回收线各管各的；**work_mem 是节点的预算不是会话的
限额**，排序和哈希两条线分开算；**分配器按寿命和形状选**，选错
不崩，但账本对不上 RSS 的那天你会想起这篇。

## 8. 相关阅读

- [共享内存：六个现场与源码对照](../postgresql-shmem-scenes/index.html)——姊妹篇：所有 backend 共享的那一半内存
- [pg内存管理](../mm/pgsql内存管理.md)——MemoryContext 树与 palloc 的实现细节走查
- [PostgreSQL 内存管理：一片共享内存，三座分配器，一座缓冲池](../postgresql-memory-management/index.html)——共享与私有的全景分层
- [缓冲区管理](../learning-path/05-buffer-manager.md)——排序实验里 shared read 的那 25000 个 buffer 从哪来
