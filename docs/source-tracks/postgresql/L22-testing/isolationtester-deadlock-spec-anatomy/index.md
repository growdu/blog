---
description: "解剖一份八会话的死锁剧本 deadlock-hard.spec：spec 语法的每个部件、谁先发现死锁靠 timeout 排序、编排器怎么驱动步进与判定阻塞、阻塞标记怎么把时序钉成确定性，附写一份自己的 spec 的动手清单。"
tldr: "isolationtester 把「交错」变成受控输入：spec 声明会话、步进与允许的排列，编排器逐个驱动。deadlock-hard 用八个会话围成锁环、给探测者 10ms 而其余 100s 的 deadlock_timeout、再用阻塞标记固定完成顺序——三招把一次死锁钉成每次都一样的输出。"
difficulty: 3
---

# isolationtester：一份死锁剧本的解剖

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。以 `specs/deadlock-hard.spec` 为标本解剖 isolationtester：spec 语法部件（session/step/setup/teardown/permutation）、死锁探测顺序的确定性设计、编排器的步进驱动与阻塞判定、阻塞标记与输出稳定性，附写一份自己 spec 的动手清单。PostgreSQL 18（REL_18_7）为基准，行号锚点核于本机源码树（2026-12-22 修订：开头直接贴出 deadlock-hard.spec 的真实会话文本，从两个 timeout 的量级差切入；长段拆短，补 specparse.y 语法、编排器驱动、期望输出等源码证据与一张编排路径图；结尾换成写 spec 的最小清单） | 2026-12-22 |
| growdu | 2026-12-23 重写至深稿基准：spec 词法/语法、编排器步进与等待判定、阻塞标记运行时三段机制各补源码原文与锚点，新增锁环拓扑、编排路径、轮询时序三张图，期望输出逐行对回打印代码；修正死锁报错到达路径（走 PGRES_FATAL_ERROR，不走编排器取消）与全排列计数两处旧说 | 2026-12-23 |

> 本文是「测试框架与回归验证」系列 L22.2 的正文。上一篇讲了[pg_regress 的比对链路](../pg-regress-expected-diff-chain/index.md)，结尾留了个口：单会话顺序执行的世界里不存在并发。这一篇讲的就是够到并发的那套引擎——拿树里最复杂的一类剧本（八会话死锁环）当标本，解剖到底。

先看 `src/test/isolation/specs/deadlock-hard.spec` 里的第一个会话（`src/test/isolation/specs/deadlock-hard.spec`）：

```text
/* src/test/isolation/specs/deadlock-hard.spec:23-27 */
session s1
setup		{ BEGIN; SET deadlock_timeout = '100s'; }
step s1a1	{ LOCK TABLE a1; }
step s1a2	{ LOCK TABLE a2; }
step s1c	{ COMMIT; }
```

最后一个会话长这样（`src/test/isolation/specs/deadlock-hard.spec`）：

```text
/* src/test/isolation/specs/deadlock-hard.spec:65-69 */
session s8
setup		{ BEGIN; SET deadlock_timeout = '10ms'; }
step s8a8	{ LOCK TABLE a8; }
step s8a1	{ LOCK TABLE a1; }
step s8c	{ COMMIT; }
```

八个会话各拿一张表的锁再求下一张：s1 持 a1 等 a2，s2 持 a2 等 a3，一路排到 s8 持 a8 等 a1。环闭上了，谁都走不了。前面七个把 `deadlock_timeout` 设成 `'100s'`，只有 s8 设成 `'10ms'`。

十毫秒与一百秒差四个数量级。这个参数不是探测器的全局配置，而是每个等待锁的后端自己带的：`ProcSleep` 把进程挂进等待队列时，用它给自己起一个定时器（`src/backend/storage/lmgr/proc.c:ProcSleep`）：

```c
/* src/backend/storage/lmgr/proc.c:1388-1403 */
if (!InHotStandby)
{
    if (LockTimeout > 0)
    {
        EnableTimeoutParams timeouts[2];

        timeouts[0].id = DEADLOCK_TIMEOUT;
        timeouts[0].type = TMPARAM_AFTER;
        timeouts[0].delay_ms = DeadlockTimeout;
        timeouts[1].id = LOCK_TIMEOUT;
        timeouts[1].type = TMPARAM_AFTER;
        timeouts[1].delay_ms = LockTimeout;
        enable_timeouts(timeouts, 2);
    }
    else
        enable_timeout_after(DEADLOCK_TIMEOUT, DeadlockTimeout);
```

定时器到点，触发的是 `CheckDeadLock`。函数头注释把这件事说全了（`src/backend/storage/lmgr/proc.c:CheckDeadLock`）：

```c
/* src/backend/storage/lmgr/proc.c:1819-1829 */
/*
 * CheckDeadLock
 *
 * We only get to this routine, if DEADLOCK_TIMEOUT fired while waiting for a
 * lock to be released by some other process.  Check if there's a deadlock; if
 * not, just return.  (But signal ProcSleep to log a message, if
 * log_lock_waits is true.)  If we have a real deadlock, remove ourselves from
 * the lock's wait queue and signal an error to ProcSleep.
 */
static void
CheckDeadLock(void)
```

它调 `DeadLockCheck` 做真正的搜环：先试着调整等待队列的次序化解，化不掉才认死锁（`src/backend/storage/lmgr/deadlock.c`）：

```c
/* src/backend/storage/lmgr/deadlock.c:204-220 */
/*
 * DeadLockCheck -- Checks for deadlocks for a given process
 *
 * This code looks for deadlocks involving the given process.  If any
 * are found, it tries to rearrange lock wait queues to resolve the
 * deadlock.  If resolution is impossible, return DS_HARD_DEADLOCK ---
 * the caller is then expected to abort the given proc's transaction.
 *
 * Caller must already have locked all partitions of the lock tables.
 *
 * On failure, deadlock details are recorded in deadlockDetails[] for
 * subsequent printing by DeadLockReport().  That activity is separate
 * because (a) we don't want to do it while holding all those LWLocks,
 * and (b) we are typically invoked inside a signal handler.
 */
DeadLockState
DeadLockCheck(PGPROC *proc)
```

认死锁的那条报错，就是锁管理器里最常见的一行输出（`src/backend/storage/lmgr/deadlock.c:DeadLockReport`）：

```c
/* src/backend/storage/lmgr/deadlock.c:1133-1138 */
ereport(ERROR,
        (errcode(ERRCODE_T_R_DEADLOCK_DETECTED),
         errmsg("deadlock detected"),
         errdetail_internal("%s", clientbuf.data),
         errdetail_log("%s", logbuf.data),
         errhint("See server log for query details.")));
```

于是「谁先失败」从时序竞态变成了配置事实。八个人都在环里，谁的定时器先到点谁去搜环，搜到的都是同一个环，搜到者自己被撤——永远是 s8 报 `ERROR: deadlock detected`，s8 的事务回滚，它持有的 a8 被释放，s7 的 s7a8 随即拿到锁。

把竞态的裁决权交给配置，而不是交给调度运气，这是并发测试里最通用的一招。下面这张图是这份 spec 摆出来的环，每条边读作「等谁持有的锁」：

```mermaid
flowchart LR
  S1["s1 持 a1 等 a2"] --> S2["s2 持 a2 等 a3"]
  S2 --> S3["s3 持 a3 等 a4"]
  S3 --> S4["s4 持 a4 等 a5"]
  S4 --> S5["s5 持 a5 等 a6"]
  S5 --> S6["s6 持 a6 等 a7"]
  S6 --> S7["s7 持 a7 等 a8"]
  S7 --> S8["s8 持 a8 等 a1 · 探测器 10ms"]
  S8 --> S1
```

这份 spec 还用了另外两招把剩下的不确定性钉死，下面逐段拆。

## 一份 spec 由哪些部件组成

spec 是纯文本，`specscanner.l` 切词、`specparse.y` 按语法组装。两个文件经 flex 与 bison 生成解析器源码，编进 isolationtester 这个前端程序（构建目标见 `src/test/isolation/Makefile:all`，bison 规则见 `src/test/isolation/Makefile:specparse`）。

顶层产生式只有一条：setup 列表、teardown、会话列表、排列列表，四个部件按固定次序出现（`src/test/isolation/specparse.y`）：

```c
/* src/test/isolation/specparse.y:62-76 */
TestSpec:
			setup_list
			opt_teardown
			session_list
			opt_permutation_list
			{
				parseresult.setupsqls = (char **) $1.elements;
				parseresult.nsetupsqls = $1.nelements;
				parseresult.teardownsql = $2;
				parseresult.sessions = (Session **) $3.elements;
				parseresult.nsessions = $3.nelements;
				parseresult.permutations = (Permutation **) $4.elements;
				parseresult.npermutations = $4.nelements;
			}
		;
```

语法树里的节点名就是部件清单，全都定义在 `%union` 里（`src/test/isolation/specparse.y`）——`Session`、`Step`、`Permutation` 一层套一层，`ptr_list` 是通用的变长数组。

子部件的列表产生式分头长：会话列表在 `src/test/isolation/specparse.y`，步进列表在 `src/test/isolation/specparse.y`；排列一侧的两条分别落在 175 与 201。部件一共五类：

| 部件 | 作用 | 在标本里的样子 |
| --- | --- | --- |
| `setup` / `teardown` | 整份剧本的前置与清理，每条排列各跑一次 | 建八张表 / 删八张表 |
| `session` | 声明一个会话（一个连接），可带会话级 setup | 八个 session 块 |
| `step` | 会话内可执行的最小动作，一段 SQL | `step s1a1 { LOCK TABLE a1; }` |
| `permutation` | 声明要跑的步进排列 | 一行白名单 |
| `notice` | 声明要收集的消息（可选） | 标本里没用 |

切词这一侧的关键词只有六个，必须排在 identifier 规则前面，否则会被当成普通名字吃掉（`src/test/isolation/specscanner.l`）：

```c
/* src/test/isolation/specscanner.l:73-84 */
 /* Keywords (must appear before the {identifier} rule!) */
notices			{ return NOTICES; }
permutation		{ return PERMUTATION; }
session			{ return SESSION; }
setup			{ return SETUP; }
step			{ return STEP; }
teardown		{ return TEARDOWN; }

 /* Whitespace and comments */
[\n]			{ yyline++; }
{comment}		{ /* ignore */ }
{space}			{ /* ignore */ }
```

SQL 块走独立状态机：读到 `{` 切进 `sql` 状态，读到 `}` 收束成一个 `sqlblock` 记号，块内换行原样保留，所以一段 SQL 能跨行（状态声明在 `src/test/isolation/specscanner.l`）：

```c
/* src/test/isolation/specscanner.l:108-131 */
 /* SQL blocks: { UPDATE ... } */
 /* We trim leading/trailing whitespace, otherwise they're unprocessed */
"{"{space}*		{

					litbufpos = 0;
					BEGIN(sql);
				}
<sql>{space}*"}" {
					litbuf[litbufpos] = '\0';
					spec_yylval.str = pg_strdup(litbuf);
					BEGIN(INITIAL);
					return(sqlblock);
				}
<sql>.			{
					addlitchar(yytext[0]);
				}
<sql>\n			{
					yyline++;
					addlitchar(yytext[0]);
				}
<sql><<EOF>>	{
					spec_yyerror("unterminated sql block");
				}
```

这套词法有一个直接后果：SQL 块里没法写出 `}` 字符，注释 `#` 也在块内失效。树里目录页的说明把它写成了明文规则（`src/test/isolation/README`）。

解析器只管把文本变成 `TestSpec`，合法性检查是 `check_testspec` 的事（`src/test/isolation/isolationtester.c:main`）。它先建一张全部步进的有序表，验步进名唯一，重名直接退出（`src/test/isolation/isolationtester.c:check_testspec`）：

```c
/* src/test/isolation/isolationtester.c:276-286 */
	/* Verify that all step names are unique. */
	for (i = 1; i < nallsteps; i++)
	{
		if (strcmp(allsteps[i - 1]->name,
				   allsteps[i]->name) == 0)
		{
			fprintf(stderr, "duplicate step name: %s\n",
					allsteps[i]->name);
			exit(1);
		}
	}
```

排列里引用了不存在的步进名，同样在这一步报错退出；声明了排列却没用到的步进只给一行 `unused step name` 警告，不拦（`src/test/isolation/isolationtester.c:check_testspec`）。

哪些 spec 参与运行由 `isolation_schedule` 决定，格式与 regress 的编排表同构，`test:` 一行一个（`src/test/isolation/isolation_schedule` 起，死锁一族从 `src/test/isolation/isolation_schedule` 排到 27）。

spec 文件放进 `specs/` 而编排表里没有名字，等于没写——跟 regress 的挂载规则完全一致。

## 编排器怎么把一条排列跑出来

编排器是单进程前端。连接布局在文件头写死了：0 号是控制连接，管 setup、teardown 与等待探测；其余每个会话一条（`src/test/isolation/isolationtester.c:IsoConnInfo`）。每条连接把 pid、会话名与当前活跃步进记在同一个结构里：

```c
/* src/test/isolation/isolationtester.c:19-38 */
#define PREP_WAITING "isolationtester_waiting"

/*
 * conns[0] is the global setup, teardown, and watchdog connection.  Additional
 * connections represent spec-defined sessions.
 */
typedef struct IsoConnInfo
{
	/* The libpq connection object for this connection. */
	PGconn	   *conn;
	/* The backend PID, in numeric and string formats. */
	int			backend_pid;
	const char *backend_pid_str;
	/* Name of the associated session. */
	const char *sessionname;
	/* Active step on this connection, or NULL if idle. */
	PermutationStep *active_step;
	/* Number of NOTICE messages received from connection. */
	int			total_notices;
} IsoConnInfo;
```

`main()` 建好连接后，把等待探测要用的查询拼出来（`src/test/isolation/isolationtester.c:main`）。参数是当前会话的 pid 加一个花括号包住的 pid 列表——其余所有会话：

```c
/* src/test/isolation/isolationtester.c:220-235 */
	initPQExpBuffer(&wait_query);
	appendPQExpBufferStr(&wait_query,
						 "SELECT pg_catalog.pg_isolation_test_session_is_blocked($1, '{");
	/* The spec syntax requires at least one session; assume that here. */
	appendPQExpBufferStr(&wait_query, conns[1].backend_pid_str);
	for (i = 2; i < nconns; i++)
		appendPQExpBuffer(&wait_query, ",%s", conns[i].backend_pid_str);
	appendPQExpBufferStr(&wait_query, "}')");

	res = PQprepare(conns[0].conn, PREP_WAITING, wait_query.data, 0, NULL);
	if (PQresultStatus(res) != PGRES_COMMAND_OK)
	{
		fprintf(stderr, "prepare of lock wait query failed: %s",
				PQerrorMessage(conns[0].conn));
		exit(1);
	}
```

查询在控制连接上 prepared（`src/test/isolation/isolationtester.c:main`），每次轮询只传一个 pid。

为什么列表装的是全部会话而不是「看起来相关」的几个，注释交待了原因：测试表平时没有并发用户，本可以直接问「是不是在等任何锁」，但 autovacuum 偶尔会拿 AccessExclusiveLock 截表，这类瞬时的等待不能算数（`src/test/isolation/isolationtester.c:main`）。

解析、校验与会话数的打印都在 `main()` 里完成（`src/test/isolation/isolationtester.c:main`）：`spec_yyparse` 从 stdin 读进 spec，`check_testspec` 做交叉链接。

然后打出那行 `Parsed test spec with N sessions`（`src/test/isolation/isolationtester.c:main`）——期望文件的第一行就是它。

声明了排列，执行交给 `run_testspec`。没写 `permutation` 就走全排列递归（叶子处调用 `src/test/isolation/isolationtester.c:run_testspec`）。

生成法是「堆」：每个会话的步进摞成一堆，递归时从各堆按序取，堆空了得到一条完整交错（`src/test/isolation/isolationtester.c:run_all_permutations`）。

写了声明就走具名排列（逐条调用 `src/test/isolation/isolationtester.c:run_named_permutations`）。

两条路最终都进 `run_permutation()`（`src/test/isolation/isolationtester.c:run_permutation`）。它先把排列里的步进名字打成 `starting permutation:` 一行（529），再跑全局 setup 与各会话 setup。

然后是逐条步进的循环（`src/test/isolation/isolationtester.c:run_permutation`）。每条步进落位前先答一个问题：这个会话的上一步收干净了吗？

```c
/* src/test/isolation/isolationtester.c:581-593 */
		/*
		 * Check whether the session that needs to perform the next step is
		 * still blocked on an earlier step.  If so, wait for it to finish.
		 */
		if (iconn->active_step != NULL)
		{
			struct timeval start_time;

			gettimeofday(&start_time, NULL);

			while (iconn->active_step != NULL)
			{
				PermutationStep *oldstep = iconn->active_step;
```

还在跑就以 STEP_RETRY 身份反复调 `try_complete_step`，等它收尾。收完还不算完——旧步进的完成可能放开别人，所以把 waiting 数组整个再扫一遍（`src/test/isolation/isolationtester.c:run_permutation`）：

```c
/* src/test/isolation/isolationtester.c:618-626 */
				/*
				 * Check for other steps that have finished.  We should do
				 * this if oldstep completed, as it might have unblocked
				 * something.  On the other hand, if oldstep hasn't completed,
				 * we must poll all the active steps in hopes of unblocking
				 * oldstep.  So either way, poll them.
				 */
				nwaiting = try_complete_steps(testspec, waiting, nwaiting,
											  STEP_NONBLOCK | STEP_RETRY);
```

轮到发本步：SQL 用 `PQsendQuery` 异步发出（`src/test/isolation/isolationtester.c:run_permutation`），连接上记下活跃步进（675），然后立刻做一次非阻塞试收（688）。没等锁、也没被标记压住就当场打印；否则排进 waiting 数组：

```c
/* src/test/isolation/isolationtester.c:687-696 */
		/* Try to complete this step without blocking.  */
		mustwait = try_complete_step(testspec, pstep, STEP_NONBLOCK);

		/* Check for completion of any steps that were previously waiting. */
		nwaiting = try_complete_steps(testspec, waiting, nwaiting,
									  STEP_NONBLOCK | STEP_RETRY);

		/* If this step is waiting, add it to the array of waiters. */
		if (mustwait)
			waiting[nwaiting++] = pstep;
```

waiting 的容量是会话数（`src/test/isolation/isolationtester.c:run_permutation`）——同一时刻每个会话至多欠一条步进，数组只需要装下它们。排列跑完还有一段终局收尾：把 waiting 里剩下的全部等完，还剩就是编排层认定的死局：

```c
/* src/test/isolation/isolationtester.c:699-705 */
	/* Wait for any remaining queries. */
	nwaiting = try_complete_steps(testspec, waiting, nwaiting, STEP_RETRY);
	if (nwaiting != 0)
	{
		fprintf(stderr, "failed to complete permutation due to mutually-blocking steps\n");
		exit(1);
	}
```

下图是编排器处理一条排列的路径：

```mermaid
flowchart TB
  A["取下一条步进"] --> B{"会话还挂着上一步吗"}
  B -->|是| C["STEP_RETRY 轮询至收尾"]
  B -->|否| D["PQsendQuery 发出本步"]
  C --> D
  D --> E{"非阻塞试收成功吗"}
  E -->|否| F["排进 waiting 数组"]
  E -->|是| G["当场打印结果"]
  F --> H["轮询 waiting 里的步进"]
  G --> H
  H -->|没跑完| A
  H -->|跑完| I["终局收尾加 teardown"]
```

## 一条步进的等待与阻塞判定

单步的收与等都在 `try_complete_step()`。它面对的是异步 libpq 连接：SQL 已经发出，本函数靠 select 盯着套接字，每轮最多等 10 毫秒（`src/test/isolation/isolationtester.c:try_complete_step`）：

```c
/* src/test/isolation/isolationtester.c:860-877 */
	gettimeofday(&start_time, NULL);
	FD_ZERO(&read_set);

	while (PQisBusy(conn))
	{
		FD_SET(sock, &read_set);
		timeout.tv_sec = 0;
		timeout.tv_usec = 10000;	/* Check for lock waits every 10ms. */

		ret = select(sock + 1, &read_set, NULL, NULL, &timeout);
		if (ret < 0)			/* error in select() */
		{
			if (errno == EINTR)
				continue;
			fprintf(stderr, "select failed: %m\n");
			exit(1);
		}
		else if (ret == 0)		/* select() timeout: check for lock wait */
```

select 超时才做锁判定。带 STEP_NONBLOCK 标记时，向控制连接发那条 prepared 查询，回答是一个布尔值（`src/test/isolation/isolationtester.c:try_complete_step`）：

```c
/* src/test/isolation/isolationtester.c:882-897 */
			/* If it's OK for the step to block, check whether it has. */
			if (flags & STEP_NONBLOCK)
			{
				bool		waiting;

				res = PQexecPrepared(conns[0].conn, PREP_WAITING, 1,
									 &conns[step->session + 1].backend_pid_str,
									 NULL, NULL, 0);
				if (PQresultStatus(res) != PGRES_TUPLES_OK ||
					PQntuples(res) != 1)
				{
					fprintf(stderr, "lock wait query failed: %s",
							PQerrorMessage(conns[0].conn));
					exit(1);
				}
				waiting = ((PQgetvalue(res, 0, 0))[0] == 't');
```

回答 t 还要再查一遍连接上有没有已经到的数据：锁检查查询自己也耗时间，NOTICE 可能在这空当里到了（`src/test/isolation/isolationtester.c:try_complete_step`）。补读之后连接居然空闲了，就当它完成；仍然忙才定性为「waiting」，打 `<waiting ...>` 并返回未完成：

```c
/* src/test/isolation/isolationtester.c:900-928 */
				if (waiting)	/* waiting to acquire a lock */
				{
					/*
					 * Since it takes time to perform the lock-check query,
					 * some data --- notably, NOTICE messages --- might have
					 * arrived since we looked.  We must call PQconsumeInput
					 * and then PQisBusy to collect and process any such
					 * messages.  In the (unlikely) case that PQisBusy then
					 * returns false, we might as well go examine the
					 * available result.
					 */
					if (!PQconsumeInput(conn))
					{
						fprintf(stderr, "PQconsumeInput failed: %s\n",
								PQerrorMessage(conn));
						exit(1);
					}
					if (!PQisBusy(conn))
						break;

					/*
					 * conn is still busy, so conclude that the step really is
					 * waiting.
					 */
					if (!(flags & STEP_RETRY))
						printf("step %s: %s <waiting ...>\n",
							   step->name, step->sql);
					return true;
				}
```

判定本身在服务器端跑。`pg_isolation_test_session_is_blocked` 住在 `waitfuncs.c:pg_isolation_test_session_is_blocked`，文件头自陈身份：isolationtester 的支撑函数，未写进文档，行为随测试需要而变（`src/backend/utils/adt/waitfuncs.c`）：

```c
/* src/backend/utils/adt/waitfuncs.c:26-37 */
/*
 * pg_isolation_test_session_is_blocked - support function for isolationtester
 *
 * Check if specified PID is blocked by any of the PIDs listed in the second
 * argument.  Currently, this looks for blocking caused by waiting for
 * injection points, heavyweight locks, or safe snapshots.  We ignore blockage
 * caused by PIDs not directly under the isolationtester's control, eg
 * autovacuum.
 *
 * This is an undocumented function intended for use by the isolation tester,
 * and may change in future releases as required for testing purposes.
 */
```

回答分三支。第一支查注入点：wait_event 类型是 InjectionPoint 就算被挡（`src/backend/utils/adt/waitfuncs.c:pg_isolation_test_session_is_blocked`）。

第二支查重量级锁，拿 `pg_blocking_pids` 返回的挡路 pid 与会话名单求交，用的是两层朴素循环。不用现成的 arrayoverlaps，注释说得直白：那要走缓存查找，而测试要在 debug_discard_caches 打开时尽量快（`waitfuncs.c:pg_isolation_test_session_is_blocked`）：

```c
/* src/backend/utils/adt/waitfuncs.c:93-98 */
	for (i = 0; i < num_blocking_pids; i++)
		for (j = 0; j < num_interesting_pids; j++)
		{
			if (blocking_pids[i] == interesting_pids[j])
				PG_RETURN_BOOL(true);
		}
```

第三支查安全快照等待，有挡路者就算真（`src/backend/utils/adt/waitfuncs.c:pg_isolation_test_session_is_blocked`）。三支都不中才回答 false。

「挡路」的定义在 `pg_blocking_pids` 的文件头：锁模式与请求冲突的持有者算硬挡，排在等待队列更前面的申请者算软挡（`src/backend/utils/adt/lockfuncs.c`）：

```c
/* src/backend/utils/adt/lockfuncs.c:446-451 */
/*
 * pg_blocking_pids - produce an array of the PIDs blocking given PID
 *
 * The reported PIDs are those that hold a lock conflicting with blocked_pid's
 * current request (hard block), or are requesting such a lock and are ahead
 * of blocked_pid in the lock's wait queue (soft block).
```

README 把判定范围写成了明文：isolationtester 靠 pg_locks 视图认「被挡」，所以只有重量级锁的等待会被发现（`src/test/isolation/README`）。

等待不是无限的。单步等待上限 `max_step_wait` 默认 360 秒（`src/test/isolation/isolationtester.c:max_step_wait`），环境变量 `PG_TEST_TIMEOUT_DEFAULT` 能改它——README 交代了换算：变量给的是期望秒数的一半（`src/test/isolation/README`）。

超时后的处置是一个三级阶梯，代码注释写得毫不含糊：

```c
/* src/test/isolation/isolationtester.c:938-964 */
			/*
			 * After max_step_wait microseconds, try to cancel the query.
			 *
			 * If the user tries to test an invalid permutation, we don't want
			 * to hang forever, especially when this is running in the
			 * buildfarm.  This will presumably lead to this permutation
			 * failing, but remaining permutations and tests should still be
			 * OK.
			 */
			if (td > max_step_wait && !canceled)
			{
				PGcancelConn *cancel_conn = PQcancelCreate(conn);

				if (PQcancelBlocking(cancel_conn))
				{
					/*
					 * print to stdout not stderr, as this should appear in
					 * the test case's results
					 */
					printf("isolationtester: canceling step %s after %d seconds\n",
						   step->name, (int) (td / USECS_PER_SEC));
					canceled = true;
				}
				else
					fprintf(stderr, "PQcancel failed: %s\n", PQcancelErrorMessage(cancel_conn));
				PQcancelFinish(cancel_conn);
			}
```

三个刻度：360 秒发取消，720 秒整个退出（`src/test/isolation/isolationtester.c:try_complete_step`）——再等一倍还不结束就整个退出，注释原话是 That stinks, but it's better than waiting forever（966）。

取消提示特意打到 stdout 而不是 stderr，注释写明它该出现在用例的比对内容里（`src/test/isolation/isolationtester.c:try_complete_step`）。

死锁剧本里的 `ERROR: deadlock detected` 走的不是取消路径——它来得早得多，是普通查询结果带着 `PGRES_FATAL_ERROR` 回来的。收尾打印逐个取结果，错误只打 severity 与 message 正文（`src/test/isolation/isolationtester.c:try_complete_step`）：

```c
/* src/test/isolation/isolationtester.c:1016-1034 */
				case PGRES_FATAL_ERROR:

					/*
					 * Detail may contain XID values, so we want to just show
					 * primary.  Beware however that libpq-generated error results
					 * may not contain subfields, only an old-style message.
					 */
					{
						const char *sev = PQresultErrorField(res,
															 PG_DIAG_SEVERITY);
						const char *msg = PQresultErrorField(res,
															 PG_DIAG_MESSAGE_PRIMARY);

						if (sev && msg)
							printf("%s:  %s\n", sev, msg);
						else
							printf("%s\n", PQresultErrorMessage(res));
					}
					break;
```

格式串 `%s:  %s` 的冒号后是两个空格——期望文件里 `ERROR:  deadlock detected` 的两个空格就是它给的。每行输出都有出处，这是比对能逐字节成立的前提。

轮询的全部动作汇总成一张时序图：

```mermaid
sequenceDiagram
    autonumber
    participant T as 编排器
    participant S as 步进所在的会话连接
    participant C as 控制连接
    participant DB as 服务器
    T->>S: PQsendQuery 发出本步 SQL
    loop PQisBusy 为真期间
        T->>T: select 盯套接字，至多 10ms
        alt 超时仍无数据
            T->>C: PQexecPrepared 发等待探测查询
            C->>DB: pg_isolation_test_session_is_blocked
            DB-->>C: t 或 f
            C-->>T: 布尔值
            alt 回答 t 且连接仍忙
                T->>T: 打印 waiting 并返回未完成
            else 回答 f
                T->>T: 继续下一轮 select
            end
        else 有数据到达
            T->>S: PQconsumeInput 读进来
        end
    end
    T->>S: PQgetResult 逐个取结果
    S-->>T: 结果集或 ERROR 正文
```

把[并发测试排列](/labs/postgresql/#isolation)停在第三步，先别把等待当成死锁。接下来让 B 提交一次、反向申请一次，看等待边怎么变。

## 两个标记：阻塞与哑标记

标本文件最精致的是最后一段（`src/test/isolation/specs/deadlock-hard.spec`）：

```text
/* src/test/isolation/specs/deadlock-hard.spec:71-79 */
# Note: when s8a1 detects the deadlock and fails, s7a8 is released, making
# it timing-dependent which query completion is received first by the tester.
# To ensure output stability, add a blocking mark to force s8a1's completion
# to be reported first.  There is a second timing dependency, too: the tester
# might or might not observe s8a1 during its short lock wait state.  Apply a
# dummy blocking mark to s8a1 to ensure it will be reported as "waiting"
# regardless of that.

permutation s1a1 s2a2 s3a3 s4a4 s5a5 s6a6 s7a7 s8a8 s1a2 s2a3 s3a4 s4a5 s5a6 s6a7 s7a8(s8a1) s8a1(*) s8c s7c s6c s5c s4c s3c s2c s1c
```

括号里的是阻塞标记：`s7a8(s8a1)` 读作「发起 s7a8，但编排器要等到 s8a1 也处于阻塞状态，才把 s7a8 的等待或完成写进输出」。它解决的是死锁解除瞬间的报告竞态——s8a1 探测到死锁失败后，s7a8 随即被放行，两个完成事件几乎同时到达，谁先被记录取决于调度。

星号是哑标记：`s8a1(*)` 表示发起后立刻记为 waiting，不等它完成。s8a1 的命运是被 10ms 探测器取消，编排器可能根本来不及观察到它短暂等锁的样子；哑标记把这条抖动直接抹平。

标记的语法接在步进名后面。一条排列步进可以带多个标记（`src/test/isolation/specparse.y`）：

```c
/* src/test/isolation/specparse.y:217-234 */
permutation_step:
			identifier
			{
				$$ = pg_malloc(sizeof(PermutationStep));
				$$->name = $1;
				$$->blockers = NULL;
				$$->nblockers = 0;
				$$->step = NULL;
			}
			| identifier '(' blocker_list ')'
			{
				$$ = pg_malloc(sizeof(PermutationStep));
				$$->name = $1;
				$$->blockers = (PermutationStepBlocker **) $3.elements;
				$$->nblockers = $3.nelements;
				$$->step = NULL;
			}
		;
```

括号里的标记本身有三条产生式，对应三种类型（`src/test/isolation/specparse.y`）：

```c
/* src/test/isolation/specparse.y:252-280 */
blocker:
			identifier
			{
				$$ = pg_malloc(sizeof(PermutationStepBlocker));
				$$->stepname = $1;
				$$->blocktype = PSB_OTHER_STEP;
				$$->num_notices = -1;
				$$->step = NULL;
				$$->target_notices = -1;
			}
			| identifier NOTICES INTEGER
			{
				$$ = pg_malloc(sizeof(PermutationStepBlocker));
				$$->stepname = $1;
				$$->blocktype = PSB_NUM_NOTICES;
				$$->num_notices = $3;
				$$->step = NULL;
				$$->target_notices = -1;
			}
			| '*'
			{
				$$ = pg_malloc(sizeof(PermutationStepBlocker));
				$$->stepname = NULL;
				$$->blocktype = PSB_ONCE;
				$$->num_notices = -1;
				$$->step = NULL;
				$$->target_notices = -1;
			}
	;
```

三个类型枚举与运行时字段都在头文件里（`src/test/isolation/isolationtester.h:PSB_ONCE`）：等另一条步进、等另一个会话的 N 条 NOTICE、以及「等一次」：

```c
/* src/test/isolation/isolationtester.h:42-58 */
typedef enum
{
	PSB_ONCE,					/* force step to wait once */
	PSB_OTHER_STEP,				/* wait for another step to complete first */
	PSB_NUM_NOTICES,			/* wait for N notices from another session */
} PermutationStepBlockerType;

typedef struct
{
	char	   *stepname;
	PermutationStepBlockerType blocktype;
	int			num_notices;	/* only used for PSB_NUM_NOTICES */
	/* These fields are filled by check_testspec(): */
	Step	   *step;			/* link to referenced step (if any) */
	/* These fields are runtime workspace: */
	int			target_notices; /* total notices needed from other session */
} PermutationStepBlocker;
```

`check_testspec` 在解析后把标记链接到真正的步进对象。注释里有一条容易忽略的宽容：标记可以指向排列中排在后面的步进（`src/test/isolation/isolationtester.c:check_testspec`）：

```c
/* src/test/isolation/isolationtester.c:326-331 */
		/*
		 * Identify any blocker steps.  We search only the current
		 * permutation, since steps not used there couldn't be concurrent.
		 * Note that it's OK to reference later permutation steps, so this
		 * can't be combined with the previous loop.
		 */
```

但有一条不许：标记不能压在本会话自己的步进上（`src/test/isolation/isolationtester.c:check_testspec`）：

```c
/* src/test/isolation/isolationtester.c:361-367 */
				/* can't block on completion of step of own session */
				if (blocker->step->session == pstep->step->session)
				{
					fprintf(stderr, "permutation step \"%s\" cannot block on its own session\n",
							pstep->name);
					exit(1);
				}
```

运行时三种类型的处理各走一处。哑标记 PSB_ONCE 最特别：首次调用直接报 waiting，连锁判定都不做（`src/test/isolation/isolationtester.c:try_complete_step`）：

```c
/* src/test/isolation/isolationtester.c:832-852 */
	/*
	 * If the step is annotated with (*), then on the first call, force it to
	 * wait.  This is useful for ensuring consistent output when the step
	 * might or might not complete so fast that we don't observe it waiting.
	 */
	if (!(flags & STEP_RETRY))
	{
		int			i;

		for (i = 0; i < pstep->nblockers; i++)
		{
			PermutationStepBlocker *blocker = pstep->blockers[i];

			if (blocker->blocktype == PSB_ONCE)
			{
				printf("step %s: %s <waiting ...>\n",
					   step->name, step->sql);
				return true;
			}
		}
	}
```

另外两种在 `step_has_blocker` 里判定：完成结果已经到手，只要还有未满足的标记，完成报告就压着不发（`src/test/isolation/isolationtester.c:try_complete_step`）：

```c
/* src/test/isolation/isolationtester.c:1078-1110 */
/* Detect whether a step has any unsatisfied blocker conditions */
static bool
step_has_blocker(PermutationStep *pstep)
{
	int			i;

	for (i = 0; i < pstep->nblockers; i++)
	{
		PermutationStepBlocker *blocker = pstep->blockers[i];
		IsoConnInfo *iconn;

		switch (blocker->blocktype)
		{
			case PSB_ONCE:
				/* Ignore; try_complete_step handles this specially */
				break;
			case PSB_OTHER_STEP:
				/* Block if referenced step is active */
				iconn = &conns[1 + blocker->step->session];
				if (iconn->active_step &&
					iconn->active_step->step == blocker->step)
					return true;
				break;
			case PSB_NUM_NOTICES:
				/* Block if not enough notices received yet */
				iconn = &conns[1 + blocker->step->session];
				if (iconn->total_notices < blocker->target_notices)
					return true;
				break;
		}
	}
	return false;
}
```

PSB_NUM_NOTICES 的目标值在步进发出那一刻定格：从目标会话当前累计的 NOTICE 数加上要求的条数（`src/test/isolation/isolationtester.c:run_permutation`）：

```c
/* src/test/isolation/isolationtester.c:677-685 */
		/* Remember target number of NOTICEs for any blocker conditions. */
		for (j = 0; j < pstep->nblockers; j++)
		{
			PermutationStepBlocker *blocker = pstep->blockers[j];

			if (blocker->blocktype == PSB_NUM_NOTICES)
				blocker->target_notices = blocker->num_notices +
					conns[blocker->step->session + 1].total_notices;
		}
```

计数器的累加点在通知处理器里：每条 NOTICE 到达就把会话的 `total_notices` 加一，同时立起 `any_new_notice` 旗子（`src/test/isolation/isolationtester.c:isotesterNoticeProcessor`）。

旗子不是白立的。waiting 数组按入队序扫描，收尾顺序天然依赖数组顺序，标记会打破这个假设。`try_complete_steps` 的收尾条件为此加了一层：只要还有带标记的步进在等，本轮又发生过完成或来了 NOTICE，就整轮重扫（`src/test/isolation/isolationtester.c:try_complete_steps`）：

```c
/* src/test/isolation/isolationtester.c:772-801 */
		/* Scan the array, try to complete steps. */
		while (w < nwaiting)
		{
			if (try_complete_step(testspec, waiting[w], flags))
			{
				/* Still blocked, leave it alone. */
				if (waiting[w]->nblockers > 0)
					have_blocker = true;
				w++;
			}
			else
			{
				/* Done, remove it from array. */
				if (w + 1 < nwaiting)
					memmove(&waiting[w], &waiting[w + 1],
							(nwaiting - (w + 1)) * sizeof(PermutationStep *));
				nwaiting--;
			}
		}

		/*
		 * If any of the still-waiting steps have blocker conditions attached,
		 * it's possible that one of the steps we examined afterwards has
		 * released them (either by completing, or by sending a NOTICE).  If
		 * any step completions or NOTICEs happened, repeat the loop until
		 * none occurs.  Without this provision, completion timing could vary
		 * depending on the order in which the steps appear in the array.
		 */
	} while (have_blocker && (nwaiting < old_nwaiting || any_new_notice));
	return nwaiting;
```

注释里那句 Without this provision 就是这条设计的自我说明：没有它，完成时机随数组顺序漂。标记能做的是推迟「报告完成」，不是推迟「发起」——README 写明了发起条件：前序同会话步进收尾、且紧邻的上一条步进完成或被判为 blocked，就发下一条（`src/test/isolation/README`）。

树里另有两份 spec 用了非默认标记，正好各占一种。`timeouts.spec` 通篇用星号——超时只有 10ms，编排器可能来不及观察到等待，索性全标上（`src/test/isolation/specs/timeouts.spec:with`）：

```text
/* src/test/isolation/specs/timeouts.spec:30-45 */
# It's possible that the isolation tester will not observe the final
# steps as "waiting", thanks to the relatively short timeouts we use.
# We can ensure consistent test output by marking those steps with (*).

# statement timeout, table-level lock
permutation rdtbl sto locktbl(*)
# lock timeout, table-level lock
permutation rdtbl lto locktbl(*)
# lock timeout expires first, table-level lock
permutation rdtbl lsto locktbl(*)
# statement timeout expires first, table-level lock
permutation rdtbl slto locktbl(*)
# statement timeout, row-level lock
permutation wrtbl sto update(*)
# lock timeout, row-level lock
permutation wrtbl lto update(*)
```

NOTICE 标记的全树唯一使用者是 `insert-conflict-specconflict`：两个会话都在等咨询锁，s2 的 upsert 要等 s1 的 10 条 NOTICE 到齐才算完成（`src/test/isolation/specs/insert-conflict-specconflict.spec:s2_upsert`）：

```text
/* src/test/isolation/specs/insert-conflict-specconflict.spec:224-226 */
   # Both sessions wait on advisory locks
   # (but don't show s2_upsert as complete till we've seen all of s1's notices)
   s1_upsert s2_upsert (s1_upsert notices 10)
```

代价也要算清楚：标记越多，剧本越难读，一个笔误就能让整条排列停摆。PG 选了少用标记、只在报告顺序真的会抖的地方加——这也是为什么标本里只有两处标记，却撑住了八会话的整条轨迹。

## 期望文件长什么样

编排出来的输出与 regress 一样逐字节比对：实际输出放 `results/`，期望放 `expected/`。标本的期望文件开头是：

```text
/* src/test/isolation/expected/deadlock-hard.out:1-22 */
Parsed test spec with 8 sessions

starting permutation: s1a1 s2a2 s3a3 s4a4 s5a5 s6a6 s7a7 s8a8 s1a2 s2a3 s3a4 s4a5 s5a6 s6a7 s7a8 s8a1 s8c s7c s6c s5c s4c s3c s2c s1c
step s1a1: LOCK TABLE a1;
step s2a2: LOCK TABLE a2;
step s3a3: LOCK TABLE a3;
step s4a4: LOCK TABLE a4;
step s5a5: LOCK TABLE a5;
step s6a6: LOCK TABLE a6;
step s7a7: LOCK TABLE a7;
step s8a8: LOCK TABLE a8;
step s1a2: LOCK TABLE a2; <waiting ...>
step s2a3: LOCK TABLE a3; <waiting ...>
step s3a4: LOCK TABLE a4; <waiting ...>
step s4a5: LOCK TABLE a5; <waiting ...>
step s5a6: LOCK TABLE a6; <waiting ...>
step s6a7: LOCK TABLE a7; <waiting ...>
step s7a8: LOCK TABLE a8; <waiting ...>
step s8a1: LOCK TABLE a1; <waiting ...>
step s8a1: <... completed>
ERROR:  deadlock detected
step s7a8: <... completed>
```

后半段是死锁解除后的整条放行链：

```text
/* src/test/isolation/expected/deadlock-hard.out:23-36 */
step s8c: COMMIT;
step s7c: COMMIT;
step s6a7: <... completed>
step s6c: COMMIT;
step s5a6: <... completed>
step s5c: COMMIT;
step s4a5: <... completed>
step s4c: COMMIT;
step s3a4: <... completed>
step s3c: COMMIT;
step s2a3: <... completed>
step s2c: COMMIT;
step s1a2: <... completed>
step s1c: COMMIT;
```

每一类行都能对回一段打印代码。第一行来自 `main()`（`src/test/isolation/isolationtester.c:main`），`starting permutation:` 来自 `run_permutation`（529）；`step s8c: COMMIT;` 这类完成行来自首次收尾的打印（1004），`<... completed>` 来自重试路的完成行（1002）。

等待行有三个出处：锁判定确认的 925、哑标记强制的 847、收尾仍被标记压住的 995。`ERROR:  deadlock detected` 来自 FATAL 结果的打印（1030）。对照前文引用过的那些 printf，36 行期望文件没有一行是凭空的。

完成顺序也值得盯住。s8a1 报错后，先是 `step s7a8: <... completed>`——它的完成报告被阻塞标记押到 s8a1 不再活跃才放行；接着 s8c、s7c 两条 COMMIT，然后 s6a7 才完成：a7 是被 s7c 的提交释放的。此后每一条 COMMIT 放开一位，s5a6、s4a5、s3a4、s2a3、s1a2 依次完成，恰好沿环的逆序走了一遍。

比对机制与 regress 完全同源，证据学（results → diffs → 日志）原样适用，只是证据从「SQL 输出」换成了「交错轨迹」。启动器就是同一个 pg_regress 换了个执行器：spec、results、expected 三个路径在 `src/test/isolation/isolation_main.c:isolation_start_test` 一带拼出来。

## 找样板的读法

树里现有 132 份 spec，每份都是一个并发行为的最小复现。找样板有两条路。

按主题找。死锁一族除八会话的 hard 版，还有两会话锁升级的 `deadlock-simple`、软边硬边混搭的 `deadlock-soft`、跨 INSERT 与外键的 `fk-deadlock` 系列，以及提醒你别把「无死锁」测出死锁的 `multixact-no-deadlock` 与 `tuplelock-upgrade-no-deadlock`。

可见性行为看 `eval-plan-qual`——READ COMMITTED 下对被并发改掉的行重执行 UPDATE 与 DELETE；可串行化异常看 `read-only-anomaly`；通知看 `async-notify`。文件名即索引。

按时序面找。有的剧本刻意把交错压到最小——`src/test/isolation/specs/async-notify.spec` 的注释自陈「大部分步进只用一个会话的自通知，因为这样把时序顾虑压到最小」。写自己的 spec 之前先读这类样本，学的是少用会话：能用自通知说清的就不开第二个连接，每个多余的会话都是一分不稳定性。

参数分层也自成一族。`fk-deadlock.spec` 里 s1 是 `'100ms'`、s2 是 `'10s'`（`src/test/isolation/specs/fk-deadlock.spec`）——与 deadlock-hard 同一招，量级换成毫秒对秒，因为外键触发器里的等待比 LOCK TABLE 短得多。

体量谱系两头的样本都值得翻：`deadlock-simple.spec` 全文 29 行，`prepared-transactions.spec` 有 1507 行。

样板不在大小，在文件头有没有把设计意图写出来——`deadlock-soft.spec` 的开头把两条硬边与两条软边点名（`deadlock-soft.spec:e1`），`read-only-anomaly.spec` 连论文出处都挂在注释里（`src/test/isolation/specs/read-only-anomaly.spec:isolation`）。

## 写一份 spec 的最小清单

一份能进仓库的 spec，七项：

1. **写清 setup 与 teardown。** 剧本的世界要能从零建起，也要能拆干净；两段对称着写。对照 `deadlock-hard.spec` 的 6 行与 18 行。
2. **声明会话与步进。** 一个 `session` 块一个连接，一个 `step` 一段 SQL；步进名全 spec 唯一，重名在 `check_testspec` 直接退出。
3. **声明显式排列。** 不写 `permutation` 是全交错：两个会话各三步是 20 条交错，八个会话各三步约 3.7×10^17 条——递归跑不到头，也稳不住。
4. **把裁决交给配置。** 涉及「谁先怎么样」的地方，用参数做数量级分层：deadlock-hard 用 100s 对 10ms，fk-deadlock 用 100ms 对 10s，探测者永远拿最短的那档。
5. **需要稳定报告顺序就加标记。** `(step)` 等那条步进完成，`(*)` 强制记 waiting，`(step notices n)` 等目标会话的 NOTICE 计数；标记只推迟报告，不推迟发起。
6. **核准期望文件。** 跑一遍，拿 `results/` 里的实际轨迹逐行核准「这是预期行为吗」，再落进 `expected/`。盲抄实际输出当期望，等于把 bug 钉进规格。
7. **慢机器上重跑三轮。** 并发剧本的 flaky 都在慢机器现形；等待上限不够就调大 `PG_TEST_TIMEOUT_DEFAULT`，红一次就回第 4 步找没固定住的时序。

接入两行：spec 进 `specs/`，`isolation_schedule` 加一行 `test:`。注册规则、失败证据、期望核准，与 regress 全套共用。

下一篇是 [TAP 与 PostgreSQL::Test：从一个六十行的文件读起](../tap-cluster-node-testing/index.md)：并发剧本能装下「两个会话怎么交错」，装不下「两三个节点怎么搭起来又怎么拆掉」——备份、复制、恢复这些要在多节点拓扑上跑，得把「装一套 PG、起一套集群」变成测试语句。
