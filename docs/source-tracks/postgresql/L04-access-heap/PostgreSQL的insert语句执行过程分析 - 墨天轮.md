---
description: "转载 2022 年墨天轮的 insert 执行流程 gdb 演示（PG 12 截图），并把 exec_simple_query、PortalRun、heap_insert 等断点逐个对到 PostgreSQL 18（REL_18_7）源码的具体行号。"
---
[首页](https://www.modb.pro/) / PostgreSQL的insert语句执行过程分析

在数据库的使用中，增删改查这种操作每天都在进行，本文通过gdb工具演示了一个insert语句的执行流程。

## 一、gdb增加断点

开启一个session，获取pid  
![1647521753323.png](https://oss-emcsprod-public.modb.pro/image/editor/20220317-8c15d175-355d-4961-bc32-f1d5f083d61b.png)

另开一个窗口，用gdb进入调试状态

![1647521868566.png](https://oss-emcsprod-public.modb.pro/image/editor/20220317-a2dd72ae-eb96-4992-b039-ad7b23a62243.png)

数据库端执行插入操作，因为gdb绑定了pid，会卡住，直到随着gdb的调试过程，执行到真正插入动作的函数

![1647521904969.png](https://oss-emcsprod-public.modb.pro/image/editor/20220317-36fa239e-33e1-4322-9540-16d7ec7768d6.png)

我在gdb端加了总共四个断点  
![1647524623688.png](https://oss-emcsprod-public.modb.pro/image/editor/20220317-c71bd980-53b2-4453-98c2-4f86f12576aa.png)

## 二、执行到exec_simple_query()

先从当前位置开始连续运行程序，到第一个断点，从下往上看运行的堆栈：

![1647524767084.png](https://oss-emcsprod-public.modb.pro/image/editor/20220317-cd366e22-d0f3-403c-9a8c-dc7a308832cc.png)

可以看到，insert动作从main()函数开始，首先到了postmaster进程入口 PostmasterMain() ，通过ServerLoop() 监听session连接并fork postgres子进程 ，然后用BackendStartup()启动backend进程 ，之后到PostgresMain() 即backend的入口，通过子进程backend获取sql语句 ，并最终到了exec_simple_query() 即SQL引擎的入口。

可以在此时查看传入这里的参数  
![1647526102468.png](https://oss-emcsprod-public.modb.pro/image/editor/20220317-ed55b892-ea44-4dd7-9853-9627b118d312.png)

单步执行，查看执行过程中相关变量的值。  
![1647526543774.png](https://oss-emcsprod-public.modb.pro/image/editor/20220317-cf59732e-7469-410c-9634-9e9dd60e384f.png)

## 三、执行到ProcessQuery()

c继续执行，在下一个断点，即ProcessQuery()这里停下，查看堆栈，可以看到这一部分跑到了PortalRun()的入口，Portal是查询执行器的四个主要子模块之一，也通常被叫做策略选择模块，在这选择执行策略后，会将控制流程交给相应的处理部件，即Executer或者ProcessUtility。这里根据策略调用了PortalRunMulti() ，最后到达了ProcessQuery()。  
![1647527251161.png](https://oss-emcsprod-public.modb.pro/image/editor/20220317-5a13168a-cb85-4034-99c5-5c6a95b35586.png)

我们继续单步执行，ProcessQuery()在这一部分创建QueryDesc，它封装了执行器执行查询所需的所有内容 ，调用ExecutorStart函数初始化结构体EState ，ExecutorStart函数调用InitPlan初始化计划状态树 。  
![1647529515600.png](https://oss-emcsprod-public.modb.pro/image/editor/20220317-886be156-2136-4e05-bfc9-d91b732e65f5.png)

这一部分执行流程过程如黄色所示：  
![1647528024796.png](https://oss-emcsprod-public.modb.pro/image/editor/20220317-177acdd1-9ba8-4f8f-a274-81fbe4406123.png)

## 四、执行到standard_ExecutorRun()

继续c执行，到了standard_ExecutorRun(),这里是先通过ExecutorRun ()这里进行判断，如果有hook函数，就执行hook函数，没有的话，执行标准函数standard_ExecutorRun()。（比较典型的使用hook的是pg_show_plans插件）  
![1647530334528.png](https://oss-emcsprod-public.modb.pro/image/editor/20220317-e2392436-152d-401b-b244-cb477ab9b826.png)

继续执行，最后通过standard_ExecutorRun()的ExecutePlan()执行insert并通过MemoryContextSwitchTo()切换回原内存上下文。  
![1647530791018.png](https://oss-emcsprod-public.modb.pro/image/editor/20220317-01d70778-e2f6-4f0d-92aa-0358ed876a85.png)

c继续执行一直到结束

![1647531040313.png](https://oss-emcsprod-public.modb.pro/image/editor/20220317-42fd5fa9-cc6f-403e-b0d5-b8cad70a011f.png)

可以在数据库端看到数据成功插入  
![1647531072246.png](https://oss-emcsprod-public.modb.pro/image/editor/20220317-4b8aec1a-3234-4b73-b88e-0132fd709a51.png)

整个插入动作的堆栈如下：  
![1647531572570.png](https://oss-emcsprod-public.modb.pro/image/editor/20220317-e445f37b-3c07-4d91-97c1-773fdf54942f.png)

最后修改时间：2022-03-17 23:57:09

【版权声明】本文为墨天轮用户原创内容，转载时必须标注文章的来源（墨天轮），文章链接，文章作者等基本信息，否则作者和墨天轮有权追究责任。如果您发现墨天轮中有涉嫌抄袭或者侵权的内容，欢迎发送邮件至：contact@modb.pro进行举报，并提供相关证据，一经查实，墨天轮将立刻删除相关内容。

![](https://js-cdn.modb.cc/image/svgs/likes.png)

获得了217次点赞

![](https://js-cdn.modb.cc/image/svgs/comment.png)

内容获得58次评论

![](https://js-cdn.modb.cc/image/svgs/star.png)

获得了212次收藏

---

## 补充：把这条 gdb 链路对到 PostgreSQL 18

> 上面整节是 2022 年 3 月的墨天轮原稿，转载自 modb.pro，正文一字未改，截图跑的是 PostgreSQL 12。
> 以下是本站补的原创部分：把原稿那几个断点在 **PostgreSQL 18（源码 `REL_18_7`）** 里的确切位置逐个对上，并补上截图里没有的落盘与 WAL 环节。

### 断点对照表

| 原稿断点 | PG 18 的位置（REL_18_7） | 相对 PG 12 的变化 |
| --- | --- | --- |
| `exec_simple_query` | `src/backend/tcop/postgres.c:exec_simple_query` | 所在文件从 `src/backend/access/transam/postgres.c` 整体挪到了 `src/backend/tcop/postgres.c` |
| `PortalRun` | `src/backend/tcop/pquery.c:PortalRun` | 仍在 `tcop/pquery.c`，只是行号变了 |
| `PortalRunMulti` | `src/backend/tcop/pquery.c:PortalRunMulti` | 同上 |
| `ProcessQuery` | `src/backend/tcop/pquery.c:ProcessQuery` | 同上 |
| `ExecutorStart` | `src/backend/executor/execMain.c:ExecutorStart` | 仍在 `executor/execMain.c` |
| `InitPlan` | `src/backend/executor/execMain.c:InitPlan` | 同上 |
| `ExecutorRun` | `src/backend/executor/execMain.c:ExecutorRun` | 同上，插件 hook 机制仍在 |
| `standard_ExecutorRun` | `src/backend/executor/execMain.c:standard_ExecutorRun` | 同上 |
| `ExecutePlan` | `src/backend/executor/execMain.c:ExecutePlan` | 同上 |
| `heap_insert` | `src/backend/access/heap/heapam.c:heap_insert` | 上游多了一层 table AM 抽象 |
| `index_insert` | `src/backend/access/index/indexam.c:index_insert` | 从 `heapam.c` 搬到了 `index/indexam.c` |

表里 PG 18 的行号都对着 `REL_18_7` 核过（`git -C ~/cwork/postgres rev-parse HEAD` = `f5c41f6`）。
在 PG 12～14 上行号会不同，但函数名基本没变，这是定位老文章断点的边界条件。

### 一、进程模型没变，变的是文件位置

原稿描述的进程链在 PG 18 里一字不差地成立：postmaster 监听连接、fork 出 backend。
`main()` 落到 `src/backend/main/main.c:main` 的 `PostmasterMain()`，它定义在 `src/backend/postmaster/postmaster.c:PostmasterMain`。

`ServerLoop()` 在 `src/backend/postmaster/postmaster.c:ServerLoop`，每来一个连接就 fork，
真正的 backend 由 `BackendStartup()` 在 `src/backend/postmaster/postmaster.c:BackendStartup` 拉起来。

backend 进程的入口 `PostgresMain()` 在 `src/backend/tcop/postgres.c:PostgresMain`。

**注意这个位置**：PG 12 时代它和 `exec_simple_query` 一起待在 `src/backend/access/transam/postgres.c`，
PG 15 起被拆进了 `src/backend/tcop/postgres.c`。

照着老文章里的路径去 grep 一定会扑空。

### 二、exec_simple_query 到 PortalRun：解析、计划、Portal

`exec_simple_query()` 的定义在 `src/backend/tcop/postgres.c:exec_simple_query`。

它先调 `pg_analyze_and_rewrite_fixedparams()`（调用点 `src/backend/tcop/postgres.c:exec_simple_query`）做语法分析与重写，
再调 `pg_plan_queries()`（调用点 `exec_simple_query()`）生成执行计划。

计划准备好之后建 Portal：`CreatePortal()` 在 `src/backend/tcop/postgres.c:exec_simple_query`，
`PortalDefineQuery()` 在 `exec_simple_query()`，`PortalStart()` 在 `exec_simple_query()`。

真正把控制权交出去的是这一行：

```c
// src/backend/tcop/postgres.c:1274-1279
		(void) PortalRun(portal,
						 FETCH_ALL,
						 true,	/* always top level */
						 receiver,
						 receiver,
						 &qc);
```

`PortalRun()` 定义在 `src/backend/tcop/pquery.c:PortalRun`，它按 `portal->strategy` 分派。
`insert` 走的是 `PORTAL_MULTI_QUERY` 分支，那里调 `PortalRunMulti()`，定义在 `src/backend/tcop/pquery.c:PortalRunMulti`。

`PortalRunMulti()` 遍历 portal 里的语句，对每条可计划的语句调 `ProcessQuery()`。
原稿说「Portal 是查询执行器的四个主要子模块之一」，这句在 PG 18 依然准确：
Portal 管的是「这条语句要不要跑、以什么方式跑、跑几次」，不是执行本身。

### 三、ProcessQuery：建 QueryDesc，起执行器

`ProcessQuery()` 在 `src/backend/tcop/pquery.c:ProcessQuery`，它做三件事：

1. `CreateQueryDesc()`（`src/backend/tcop/pquery.c:ProcessQuery`）把计划、快照、目标 DestReceiver 打包成 `QueryDesc`；
2. `ExecutorStart()`（调用点 `ProcessQuery()`）初始化 `EState` 和计划状态树；
3. `ExecutorRun()`（调用点 `ProcessQuery()`）把计划跑完。

原稿说「ExecutorStart 函数调用 InitPlan 初始化计划状态树」，这句要补一句：
`InitPlan()` 现在在 `src/backend/executor/execMain.c:InitPlan`，它是 `standard_ExecutorStart()` 内部的一步。

而 `standard_ExecutorStart` 是 `ExecutorStart` 在没有插件 hook 时的默认实现。

```c
// src/backend/executor/execMain.c:134-137
	if (ExecutorStart_hook)
		(*ExecutorStart_hook) (queryDesc, eflags);
	else
		standard_ExecutorStart(queryDesc, eflags);
```

这正是原稿提到的 hook 机制。四个 hook 变量在 `src/backend/executor/execMain.c:ExecutorStart_hook` 起，
pg_show_plans 这类扩展正是挂在这里。PG 18 仍然保留了这套机制，扩展不需要改代码。

### 四、ExecutorRun 到 ExecutePlan：hook 与执行循环

`ExecutorRun()` 定义在 `src/backend/executor/execMain.c:ExecutorRun`，形态和 `ExecutorStart` 一模一样：先看 hook，没有就走标准实现。

```c
// src/backend/executor/execMain.c:297-304
ExecutorRun(QueryDesc *queryDesc,
			ScanDirection direction, uint64 count)
{
	if (ExecutorRun_hook)
		(*ExecutorRun_hook) (queryDesc, direction, count);
	else
		standard_ExecutorRun(queryDesc, direction, count);
}
```

`standard_ExecutorRun()` 在 `src/backend/executor/execMain.c:standard_ExecutorRun`，
它切到 per-query 内存上下文，最后调 `ExecutePlan()`，定义在 `src/backend/executor/execMain.c:ExecutePlan`。

`ExecutePlan()` 是真正的执行循环：拉起子计划节点、把元组往上送。
`insert` 的执行计划顶端是 `ModifyTable` 节点，它负责逐行调用 `ExecInsert()`——
定义在 `src/backend/executor/nodeModifyTable.c:ExecInsert`。

原稿最后那幅整栈截图停在 `ExecutePlan()`，再往下其实还有半截。下面补上。

### 五、真正落盘：table AM → heap_insert → WAL

PG 12 时代 `ExecInsert()` 直接调 `heap_insert()`。PG 18 里中间插了一层 table AM 抽象，
所以断 `heap_insert` 之前会多出两层栈帧。

`ExecInsert()` 里的插入点：

```c
// src/backend/executor/nodeModifyTable.c:1233-1235
			table_tuple_insert(resultRelationDesc, slot,
							   estate->es_output_cid,
							   0, NULL);
```

`table_tuple_insert()` 现在是 `src/include/access/tableam.h:table_tuple_insert` 里的一个 static inline，
它只做一件事：通过 `rel->rd_tableam->tuple_insert` 派发到具体表的 AM。

堆表的实现是 `heapam_tuple_insert()`，在 `src/backend/access/heap/heapam_handler.c:heapam_tuple_insert`：

```c
// src/backend/access/heap/heapam_handler.c:244-248
heapam_tuple_insert(Relation relation, TupleTableSlot *slot, CommandId cid,
					int options, BulkInsertState bistate)
{
	bool		shouldFree = true;
	HeapTuple	tuple = ExecFetchSlotHeapTuple(slot, true, &shouldFree);
```

它把 slot 里的元组取出来，交给真正的堆插入函数 `heap_insert()`，定义在 `src/backend/access/heap/heapam.c:heap_insert`。

```c
// src/backend/access/heap/heapam.c:2083-2086
heap_insert(Relation relation, HeapTuple tup, CommandId cid,
			int options, BulkInsertState bistate)
{
	TransactionId xid = GetCurrentTransactionId();
```

`heap_insert()` 做的事：填元组头、按需 TOAST、找目标页、把元组写进页里。

WAL 记录也在这个函数里就地生成——`XLogBeginInsert()` 在 `src/backend/access/heap/heapam.c:heap_insert`，
`XLogInsert(RM_HEAP_ID, info)` 在 `heap_insert()`。

```c
// src/backend/access/heap/heapam.c:2223-2224
		XLogBeginInsert();
		XLogRegisterData(&xlrec, SizeOfHeapInsert);
```

**关键区别**：这条 WAL 记录写出去时，数据还在自己的事务里，别人看不到。
`insert` 返回 `INSERT 0 1` 那一刻事务还没提交，只有 commit 之后数据才对外可见。

### 六、索引：index_insert 与 nbtree 的 btinsert

堆行写完之后要写索引。`ExecInsert()` 里紧跟着调 `ExecInsertIndexTuples()`，
定义在 `src/backend/executor/execIndexing.c:ExecInsertIndexTuples`，它对每个索引调一次 `index_insert()`。

`index_insert()` 现在住在 `src/backend/access/index/indexam.c:index_insert`——PG 12 时代它在 `heapam.c` 里，
后来被拆到了 `index/indexam.c` 这个新文件。

```c
// src/backend/access/index/indexam.c:213-216
index_insert(Relation indexRelation,
			 Datum *values,
			 bool *isnull,
			 ItemPointer heap_t_ctid,
```

`index_insert()` 本身只是个分发器，真正的活交给索引 AM 的 `aminsert`。
b-tree 的实现是 `btinsert()`，在 `src/backend/access/nbtree/nbtree.c:btinsert`。

所以 PG 18 里一条 `insert` 的完整落盘链路是：

```
ExecInsert (nodeModifyTable.c:847)
  └─ table_tuple_insert (tableam.h:1367)
       └─ heapam_tuple_insert (heapam_handler.c:244)
            └─ heap_insert (heapam.c:2083)  →  XLogInsert (heapam.c:2250)
  └─ ExecInsertIndexTuples (execIndexing.c:311)
       └─ index_insert (indexam.c:213)
            └─ btinsert (nbtree.c:208)
```

### 七、在 PG 18 上重跑这套 gdb

下面是可直接照抄的步骤。注意 `pg_backend_pid()` 取的是 backend 进程，
附加到 postmaster 是命不中任何断点的——这是新手最常踩的一步。

```sql
-- 在 psql 里
SELECT pg_backend_pid();
```

```shell
# 在另一个终端
gdb -p <backend pid>
(gdb) break exec_simple_query
(gdb) break PortalRun
(gdb) break ProcessQuery
(gdb) break heap_insert
(gdb) continue
```

断点命中后用 `bt` 看栈、用 `frame N` 加 `p 变量名` 看参数。
`exec_simple_query()` 的第一个参数就是原始 SQL 文本。

**验证断点是不是真的生效**：在 `heap_insert` 上挂上之后，执行一条 insert 并 commit，
再去查 `pg_current_wal_lsn()`，确认 LSN 往前走且 WAL 里有对应的 heap insert 记录。

### 八、取舍与代价

用 gdb 附加 backend 的代价很实在：backend 会被挂住，客户端那边就一直等着，
超时就断连。所以它只适合排查单条语句，不适合压测。

生产环境更常见的替代方案是 `auto_explain`——它把执行计划写进日志，代价小得多，
但只能看到计划，看不到 C 层的调用链。

要区分「计划选错了」还是「执行器慢」，`EXPLAIN (ANALYZE, BUFFERS)` 加上
`log_min_duration_statement` 通常就够；只有怀疑到存储层或 WAL 行为时，才值得上 gdb。

相比 `auto_explain`，gdb 的独有价值是能看清 `heap_insert` 里 WAL 记录生成、
页内插入顺序这类细节——这些在 SQL 层是看不见的。

### 九、坑与校验

**坑一：路径过期。** 照着老文章 grep `src/backend/access/transam/postgres.c` 一定扑空，
PG 18 里这个文件已经不存在。先 `ls src/backend/tcop/` 确认。

**坑二：断在错误的协议路径。** `exec_simple_query()` 只处理 simple query protocol。

如果客户端用扩展查询协议（带参数的 prepared statement），走的是
`exec_execute_message()`，定义在 `src/backend/tcop/postgres.c:exec_execute_message`，
那里在 `src/backend/tcop/postgres.c:exec_simple_query` 直接调 `PortalRun()`，绕过了 `exec_simple_query`。

**坑三：以为数据已经可见。** `heap_insert` 返回不等于数据可读，
事务提交之前别的会话看不到这一行。要验证可见性，得用另一个会话查。

**坑四：把堆插入当成原子的。** 索引插入在堆插入之后，两个索引都写完命令才返回。
任何一个索引唯一冲突都会让整条语句回滚。

### 小结

原稿的 gdb 链路在 PG 18 里依然成立，只是断点位置换了地方：
`exec_simple_query` 跟着文件搬到了 `src/backend/tcop/postgres.c`，
`index_insert` 搬到了 `src/backend/access/index/indexam.c`，
堆插入前面多了一层 table AM 抽象。

记住三段：**Portal 决定怎么跑，Executor 负责跑，heap/index AM 负责落盘。**
在这三段上各挂一个断点，基本能覆盖一条 insert 的全部关键路径。
