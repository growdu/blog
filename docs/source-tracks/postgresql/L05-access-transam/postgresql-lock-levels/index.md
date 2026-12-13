---
description: "「三级锁」与「八级锁」的源码级拆解:自旋锁/LWLock/重量级锁构成锁栈三级,八级是重量级表锁的八个模式。逐级给出实现、等待方式、死锁检测与可观测性,附八级冲突矩阵与逐级使用场景。"
tldr: "三级锁是锁栈:自旋锁忙等、LWLock 保护共享内存、重量级锁管对象且能死锁检测。八级是第三级表锁的八个模式,ACCESS SHARE 到 ACCESS EXCLUSIVE。冲突矩阵、排队、fastpath 逐条对 REL_18_7 源码。"
difficulty: 3
---

# 锁层级：三级锁与八级锁全景

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,三级锁栈与八级表锁模式的源码级拆解,结合 PostgreSQL 18.7(REL_18_7)源码 | 2026-12-10 |

> 本文是「锁机制」分块的一篇,负责把两个常被混用的词钉死:三级锁(spinlock/LWLock/重量级锁)与八级锁(表锁八个模式)。行锁的元组级细节不在这里重复,看[行锁：4 种锁模式与 MultiXact](./postgresql-row-lock-deep-dive/index.html)。同阶段前文:
>
> - [事务：BEGIN 到 COMMIT 的双层世界](./postgresql-transaction-lifecycle/index.html)——重量级锁的持有期跟着那篇里的事务状态机走
> - [MVCC：一条数据的分身术](./postgresql-mvcc/index.html)——为什么 PG 的读几乎不上锁,答案在快照规则里
> - [自治事务源码分析](./postgresql-autonomous-transaction/index.html)——本文 §2.1 提到的「同进程锁不冲突」在那篇展开过

## 0. 「三级」「八级」各指什么

PG 开发语境里,「三级锁」和「八级锁」是两个不同维度的说法,先钉住再展开:

- **三级锁**,说的是**锁的实现栈分三层**——自旋锁(spinlock)、轻量级锁(LWLock)、重量级锁(heavyweight lock,即锁管理器管理的锁)。三级之间不是「升级」关系,而是**用途完全不同的三套机械**:分别对付「几条指令的临界区」「一段代码对共享内存结构的访问」「一个事务对一个对象的长期占有」。
- **八级锁**,说的是**第三级里表锁(relation lock)的八个模式**——`ACCESS SHARE` 到 `ACCESS EXCLUSIVE`,也就是 SELECT 到 DDL 各自拿的那把「表级锁」。八级只属于三级里的第三级,前两级根本没有「级别」的概念。

一句话把两者放进同一张图:

```text
锁栈(三级)                      第三级内部的表锁模式(八级)
┌──────────────────────┐
│ 自旋锁 s_lock        │  几条指令;忙等;无死锁检测;PANIC 才露脸
├──────────────────────┤
│ LWLock lwlock        │  共享内存结构;EX/SH 两模式;等信号量;无死锁检测
├──────────────────────┤   ┌─────────────────────────────────┐
│ 重量级锁 lock.c      │ ← │ 8 个 LOCKMODE + 冲突矩阵 + 等待 │
│   锁管理器           │   │ 队列 + 死锁检测 + pg_locks 可见 │
└──────────────────────┘   └─────────────────────────────────┘
```

**一句话主旨**:三级的分界线是「**等的时间尺度**」——自旋锁赌临界区只占几条指令所以忙等,LWLock 赌临界区只占一小段代码所以睡信号量但不做死锁检测,重量级锁面对的是可能持续整个事务的占有所以必须排队、必须死锁检测;八级锁则是这个排队系统里,表对象可用的八档强度,每一档对应一类 SQL 命令的占有需求。

**读者起点**:你知道 SELECT 和 DDL 在并发时的行为差异,知道 `pg_locks` 这个视图存在。不需要先读行锁深挖篇。**读完你能拿到**:三级锁栈的逐级实现对照表、八级模式的逐级说明与冲突矩阵、以及一张「常见事故 → 对应哪级哪档」的速查表。

---

## 1. 第一级:自旋锁——赌几条指令的忙等

自旋锁保护的是**几条指令就能离开**的临界区:改一个 buffer header 的标志位、翻一个共享数组计数器。它没有队列、没有模式、没有死锁检测——就一个原子变量,拿不到就原地转圈赌持有人马上放手。

实现在 `src/include/storage/s_lock.h`,开头两句话把定位说死了(`src/include/storage/s_lock.h:3-7`):

```c
// src/include/storage/s_lock.h:3-7
 * s_lock.h
 *	   Implementation of spinlocks.
 *
 *	NOTE: none of the macros in this file are intended to be called directly.
 *	Call them through the macros in spin.h.
```

核心循环就是一条 TAS(test-and-set)加自旋(`src/backend/storage/lmgr/s_lock.c:97-112`):

```c
// src/backend/storage/lmgr/s_lock.c:97-112
int
s_lock(volatile slock_t *lock, const char *file, int line, const char *func)
{
	SpinDelayStatus delayStatus;

	init_spin_delay(&delayStatus, file, line, func);

	while (TAS_SPIN(lock))
	{
		perform_spin_delay(&delayStatus);
	}

	finish_spin_delay(&delayStatus);

	return delayStatus.delays;
}
```

自旋锁的**全部可靠性押在一个假设上**:持有人只占几条指令。所以它的故障模式也极端——如果某个持有人卡住不放手,自旋者会一直烧 CPU,直到超时上报,而上报的动作是 **PANIC**(`src/backend/storage/lmgr/s_lock.c:78-91`):

```c
// src/backend/storage/lmgr/s_lock.c:78-92
static void
s_lock_stuck(const char *file, int line, const char *func)
{
	if (!func)
		func = "(unknown)";
#if defined(S_LOCK_TEST)
	fprintf(stderr,
			"\nStuck spinlock detected at %s, %s:%d.\n",
			func, file, line);
	exit(1);
#else
	elog(PANIC, "stuck spinlock detected at %s, %s:%d",
		 func, file, line);
#endif
}
```

注意级别:PANIC 不是 ERROR——PANIC 会把**整个实例**重置(所有会话断开、走崩溃恢复)。日志里看到 `stuck spinlock detected` 基本意味着要么有 bug、要么共享内存被人改坏。这也是三级里自旋锁独有的「失败放大率」:单条锁的卡死被放大成全实例重启。

**谁在用自旋锁**:LWLock 内部的等待队列管理、buffer 描述符的标志位、共享内存哈希表的元数据等「纳秒到微秒」级临界区。你自己写扩展时几乎永远不该碰它——用 LWLock。

---

## 2. 第二级:LWLock——共享内存结构的读写闸门

LWLock(轻量级锁)保护的是**一段代码对共享内存数据结构的访问**——典型的持有时长是「找到一个 buffer」「往 WAL 缓冲插一条记录」「扫一遍 procArray」。它比自旋锁高级在两点:**有两种模式**(独占/共享,读多的结构可以并发读)和**有等待队列**(拿不到就睡在信号量上,不烧 CPU)。

结构体只有三个字段,全部家当(`src/include/storage/lwlock.h:41-50`):

```c
// src/include/storage/lwlock.h:41-50
typedef struct LWLock
{
	uint16		tranche;		/* tranche ID */
	pg_atomic_uint32 state;		/* state of exclusive/nonexclusive lockers */
	proclist_head waiters;		/* list of waiting PGPROCs */
#ifdef LOCK_DEBUG
	pg_atomic_uint32 nwaiters;	/* number of waiters */
	struct PGPROC *owner;		/* last exclusive owner of the lock */
#endif
} LWLock;
```

`state` 一个原子变量承载全部语义:独占时写入哨兵值 `LW_VAL_EXCLUSIVE`,共享时累加持有人计数(`src/backend/storage/lmgr/lwlock.c:47-53`):

```c
// src/backend/storage/lmgr/lwlock.c:47-53
 * For lock acquisition we use an atomic compare-and-exchange on the lockcount
 * variable. For exclusive lock we swap in a sentinel value
 * (LW_VAL_EXCLUSIVE), for shared locks we count the number of holders.
 *
 * To release the lock we use an atomic decrement to release the lock. If the
 * new value is zero (we get that atomically), we know we can/have to release
 * waiters.
```

拿不到时的处理是「先试原子、再进队列、醒了再试」的四阶段(`src/backend/storage/lmgr/lwlock.c:66-74`):

```c
// src/backend/storage/lmgr/lwlock.c:66-74
 * To mitigate those races we use a two phased attempt at locking:
 *	 Phase 1: Try to do it atomically, if we succeed, nice
 *	 Phase 2: Add ourselves to the waitqueue of the lock
 *	 Phase 3: Try to grab the lock again, if we succeed, remove ourselves from
 *			  the queue
 *	 Phase 4: Sleep till wake-up, goto Phase 1
 *
 * This protects us against the problem from above as nobody can release too
 *	  quick, before we're queued, since after Phase 2 we're already queued.
```

两个使用纪律,是从这套实现直接推出的:

- **持有时长必须是「一段代码」**,不能跨事务、不能在持锁期间调用可能报错的复杂逻辑——没有死锁检测,一旦形成环就真的卡死(表现是所有相关会话的 `wait_event_type = LWLock` 挂着不动,靠 DBA 手工 `pg_cancel_backend` 都未必能解,往往要重启)。
- **不写日志、不可重入**(独占模式下重复获取是断言错误)。它的可观测性弱于重量级锁:`pg_locks` 里看不到 LWLock,只有 `pg_stat_activity` 的 `wait_event`(按 tranche 命名,如 `buffer_content`、`WALInsert`)能看到**正在等谁**。

**tranche(批次)** 是 LWLock 的编组单位:同一用途的一批 LWLock 挂同一个 tranche 名,`buffer mapping`、`buffer content`、`WALInsert`、`XidGenLock`、`ProcArrayLock`……`MainLWLockArray` 里按 tranche 排布。排查 LWLock 争用时,wait_event 的 tranche 名就是第一手定位——等 `WALInsert` 说明写 WAL 并发瓶颈,等 `buffer_content` 说明热页竞争。

**谁在用 LWLock**:buffer 内容锁(改页前必拿)、WAL 插入锁、procArray 扫描锁、clog SLRU 锁、锁管理器自己的哈希表分区锁(第三级内部也要用第二级来保护自己,这是一个值得记住的层级关系)。

---

## 3. 第三级:重量级锁——事务级的对象占有

重量级锁(锁管理器管理的锁)与前两级的本质区别:**它锁的是数据库对象**(表、页、元组、事务本身、用户对象),**持有期以事务为单位**,而且**必须处理死锁**——事务可能持有几十把锁互相等待,只有这一级配备了等待队列、公平排队和死锁检测器。

锁的对象由 LOCKTAG 描述——它就是锁哈希表的 key(`src/include/storage/lock.h:136-153`):

```c
// src/include/storage/lock.h:136-151
typedef enum LockTagType
{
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
} LockTagType;
```

这张表值得逐行读,它顺手澄清了两个常见误会:

- **行锁不等于 LOCKTAG_TUPLE**。元组锁确实存在,但只在极少数场景短暂使用(如投机插入等待);日常 UPDATE 冲突的「行锁」是元组头上的 `xmax` 标记,等待者等的其实是**持有行的那个事务的 `LOCKTAG_TRANSACTION` 锁**——`XactLockTableWait` 的注释把这事说得很直白(`src/backend/storage/lmgr/lmgr.c:655-664`):

```c
// src/backend/storage/lmgr/lmgr.c:655-664
 * Note that this does the right thing for subtransactions: if we wait on a
 * subtransaction, we will exit as soon as it aborts or its top parent commits.
 * It takes some extra work to ensure this, because to save on shared memory
 * the XID lock of a subtransaction is released when it ends, whether
 * successfully or unsuccessfully.  So we have to check if it's "still running"
 * and if so wait for its parent.
 */
void
XactLockTableWait(TransactionId xid, Relation rel, ItemPointer ctid,
				  XLTW_Oper oper)
```

这套「xmax + 等事务锁」的机制细节(四种锁模式、MultiXact、升级路径)在[行锁：4 种锁模式与 MultiXact](./postgresql-row-lock-deep-dive/index.html),本文不重复。
- **advisory lock 与表锁共用同一套锁管理器**(`LOCKTAG_ADVISORY`),只是用独立的锁方法表(`USER_LOCKMETHOD`)。所以 `pg_advisory_lock` 也吃 `max_locks_per_transaction` 的预算、也参与死锁检测——很多人以为 advisory 锁是「免费的」,不是。

重量级锁的语义表是一张结构体,`conflictTab` 就是八级冲突矩阵的数据载体(`src/include/storage/lock.h:109-117`):

```c
// src/include/storage/lock.h:109-117(节选,省略了中间几行)
typedef struct LockMethodData
{
	const LOCKMASK *conflictTab;
	...
} LockMethodData;
```

**等待与死锁检测**也在这一级:拿不到锁的进程挂进 LOCK 对象的 `waitProcs` 公平队列,睡在信号量上;`deadlock_timeout`(默认 1 秒)后定时器触发死锁检测器 `DeadLockCheck`(`src/backend/storage/lmgr/proc.c:1866`,自治事务篇引过),在等待图上找环,发现环就把**检测者自己**报 `deadlock detected` 踢出。`pg_locks` 视图展示的就是这一级的全部状态——granted、等待队列位置、锁的对象,一目了然。

还有一处性能设计值得知道:**fastpath**。弱锁(`ACCESS SHARE`/`ROW SHARE`/`ROW EXCLUSIVE` 三种,正是普通 SELECT/DML 最常用的)可以不走主锁表,直接记在自己 PGPROC 的槽位里,省掉对锁管理器 LWLock 的争用(`src/include/storage/proc.h:80-86`):

```c
// src/include/storage/proc.h:80-86
/*
 * We allow a limited number of "weak" relation locks (AccessShareLock,
 * RowShareLock, RowExclusiveLock) to be recorded in the PGPROC structure
 * (or rather in shared memory referenced from PGPROC) rather than the main
 * lock table.  This eases contention on the lock manager LWLocks.  See
 * storage/lmgr/README for additional details.
 */
```

这就是「千万张表的 SELECT 为什么不把锁表打爆」的答案:绝大多数读锁根本不进主锁表。副作用是排查时要记得 `pg_locks` 看不到 fastpath 锁,强锁请求会让相关 fastpath 锁迁移回主锁表后才能看见全貌。

---

## 4. 三级对照:一张表说清分界

| | 自旋锁 | LWLock | 重量级锁 |
| --- | --- | --- | --- |
| 保护对象 | 几条指令的临界区 | 共享内存数据结构 | 数据库对象/事务 |
| 模式 | 无(只有独占) | EXCLUSIVE / SHARED | 八级(表锁) |
| 拿不到时 | 忙等(烧 CPU) | 睡信号量,有等待队列 | 睡信号量,公平队列,可跳过 |
| 持有时长 | 纳秒~微秒 | 一段代码(微秒~毫秒) | 直到事务提交/回滚 |
| 死锁检测 | 无 | 无 | 有(`deadlock_timeout` 后) |
| 可观测性 | 无 | `pg_stat_activity` wait_event(tranche 名) | `pg_locks` 全量可见 |
| 失败后果 | 卡死 → **PANIC 全实例重启** | 卡死 → 相关会话挂起,手工干预 | 死锁 → 检测器报错踢人 |
| 头文件 | `s_lock.h` | `lwlock.h` | `lock.h` / `lockdefs.h` |

一图流:`SELECT` 语句执行时,表层拿八级里的 `ACCESS SHARE`(fastpath),页内容改动走 buffer 的 LWLock,buffer header 标志位翻转走自旋锁——**一条 SQL 同时穿过三级**,只是每级的持有粒度完全不同。

---

## 5. 八级锁:表锁的八个模式

现在进入第三级内部。八个模式的**权威定义**就在头文件里,每个模式旁边标着谁在用(`src/include/storage/lockdefs.h:33-48`):

```c
// src/include/storage/lockdefs.h:33-48
/* NoLock is not a lock mode, but a flag value meaning "don't get a lock" */
#define NoLock					0

#define AccessShareLock			1	/* SELECT */
#define RowShareLock			2	/* SELECT FOR UPDATE/FOR SHARE */
#define RowExclusiveLock		3	/* INSERT, UPDATE, DELETE */
#define ShareUpdateExclusiveLock 4	/* VACUUM (non-FULL), ANALYZE, CREATE
									 * INDEX CONCURRENTLY */
#define ShareLock				5	/* CREATE INDEX (WITHOUT CONCURRENTLY) */
#define ShareRowExclusiveLock	6	/* like EXCLUSIVE MODE, but allows ROW
									 * SHARE */
#define ExclusiveLock			7	/* blocks ROW SHARE/SELECT...FOR UPDATE */
#define AccessExclusiveLock		8	/* ALTER TABLE, DROP TABLE, VACUUM FULL,
									 * and unqualified LOCK TABLE */

#define MaxLockMode				8	/* highest standard lock mode */
```

模式名里最有误导性的是「Row」两个词:**`ROW SHARE`/`ROW EXCLUSIVE` 是表级锁**,不是行锁——它们表示「这个事务**意图**在表里动行」,锁本身加在表对象上。真正意义上的行锁(xmax 机制)不在这八级里,这正是本文 §3 反复强调的分层。

### 5.1 冲突矩阵:八级的游戏规则

冲突矩阵的**原文**在锁管理器实现里,每一行是一个模式的冲突位掩码(`src/backend/storage/lmgr/lock.c:60-105`,节选):

```c
// src/backend/storage/lmgr/lock.c:60-105(节选,省略了中间几行)
/*
 * Data structures defining the semantics of the standard lock methods.
 *
 * The conflict table defines the semantics of the various lock modes.
 */
static const LOCKMASK LockConflicts[] = {
	0,

	/* AccessShareLock */
	LOCKBIT_ON(AccessExclusiveLock),

	/* RowShareLock */
	LOCKBIT_ON(ExclusiveLock) | LOCKBIT_ON(AccessExclusiveLock),

	/* RowExclusiveLock */
	LOCKBIT_ON(ShareLock) | LOCKBIT_ON(ShareRowExclusiveLock) |
	LOCKBIT_ON(ExclusiveLock) | LOCKBIT_ON(AccessExclusiveLock),

	/* ShareUpdateExclusiveLock */
	LOCKBIT_ON(ShareUpdateExclusiveLock) |
	LOCKBIT_ON(ShareLock) | LOCKBIT_ON(ShareRowExclusiveLock) |
	LOCKBIT_ON(ExclusiveLock) | LOCKBIT_ON(AccessExclusiveLock),
```

把它翻译成人们熟悉的那张 8×8 表(行=你已持有,列=对方要申请,×=冲突):

| 持有\申请 | AS | RS | RX | SUE | S | SRE | E | AE |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| **ACCESS SHARE** | | | | | | | | × |
| **ROW SHARE** | | | | | | | × | × |
| **ROW EXCLUSIVE** | | | | | × | × | × | × |
| **SHARE UPDATE EXCLUSIVE** | | | | × | × | × | × | × |
| **SHARE** | | | × | × | | × | × | × |
| **SHARE ROW EXCLUSIVE** | | | × | × | × | × | × | × |
| **EXCLUSIVE** | | × | × | × | × | × | × | × |
| **ACCESS EXCLUSIVE** | × | × | × | × | × | × | × | × |

从矩阵里读出四条最有实用价值的推论:

1. **普通读和普通写互不冲突**——AS 与 RX 格子是空的,这是 MVCC 的表层兑现:「读不阻塞写」由 `ACCESS SHARE` 不与 `ROW EXCLUSIVE` 冲突直接保证(底层靠快照,见 MVCC 篇)。
2. **SUE 与自身冲突**(矩阵第 4 行的 `×` 打在自己那列)——这是全文最容易踩的暗雷:**同一个表上不能同时跑两个 `CREATE INDEX CONCURRENTLY`**。第二个 CIC 会在 `SHARE UPDATE EXCLUSIVE` 上排队,而它自己持有 SUE,谁也不让谁,一列**表锁死等**(不是死锁,死锁检测器不管这种「自我冲突」,只会一直等,除非 `lock_timeout` 兜底)。VACUUM(非 FULL)与 CIC 也互斥,同理。
3. **SHARE(普通 CREATE INDEX)挡写不挡读**——建普通索引期间表可以读但不能写,这就是「大表建索引要先停业务」的原因,也是 CIC 存在的理由。
4. **ACCESS EXCLUSIVE 与全部冲突,连 AS 都冲突**——DDL 的大锁一拿,`SELECT * FROM t LIMIT 1` 都要排队。**一条没提交的 DDL 事务,能把整张表的所有查询挂死**,这是生产事故榜第一名(事务里做了 DDL,然后业务逻辑慢/卡住,表锁不放)。

### 5.2 逐级使用场景与源码落点

**ACCESS SHARE(1)——所有读。** 任何查询打开表就加(`AccessShareLock` 是执行器开表的标准参数,`src/backend/executor/execUtils.c:852` 的断言可见它无处不在)。fastpath 机制(§3)主要为它服务。

**ROW SHARE(2)——读加锁。** `SELECT ... FOR UPDATE/FOR SHARE` 在表上拿 RS(标记「我要锁行」),行上再走 xmax 机制。与 EXCLUSIVE 冲突、与普通写不冲突。

**ROW EXCLUSIVE(3)——所有改数据的语句。** INSERT/UPDATE/DELETE/MERGE。相互**不冲突**——同一张表可以并发插入/更新,行级冲突由 xmax 处理。

**SHARE UPDATE EXCLUSIVE(4)——「软 DDL」。** 这是八级里最精妙的一档:既要保护「表的物理/结构层维护」不与别的维护并发,又要尽量不挡业务。VACUUM、ANALYZE、CIC、`VALIDATE CONSTRAINT`、`REFRESH MATERIALIZED VIEW CONCURRENTLY` 都拿它。VACUUM FULL 是例外——它重写整张表,拿的是 AE,不是 SUE,判断就在源码里(`src/backend/commands/vacuum.c:2087-2093`):

```c
// src/backend/commands/vacuum.c:2087-2093
	/*
	 * Determine the type of lock we want --- hard exclusive lock for a FULL
	 * vacuum, but just ShareUpdateExclusiveLock for concurrent vacuum. Either
	 * way, we can be sure that no other backend is vacuuming the same table.
	 */
	lmode = (params->options & VACOPT_FULL) ?
		AccessExclusiveLock : ShareUpdateExclusiveLock;
```

**SHARE(5)——普通 CREATE INDEX。** 挡全部写,不挡读。与 RX 冲突是「建索引期间停写」的法律依据。

**SHARE ROW EXCLUSIVE(6)——自行掌管的强锁。** 手工 `LOCK TABLE t IN SHARE ROW EXCLUSIVE MODE` 或个别 DDL 使用;语义是「挡一切写和别的强锁,但允许读」。应用层做「读快照然后批量改」的临界区时值得认识它。

**EXCLUSIVE(7)——挡一切但放读。** 与除 AS 外全部冲突。手工 `LOCK TABLE t IN EXCLUSIVE MODE` 常见于批量导入时放任报表查询、挡住一切写入。

**ACCESS EXCLUSIVE(8)——DDL 大锁。** `ALTER TABLE`/`DROP TABLE`/`TRUNCATE`/`VACUUM FULL`/不带 `CONCURRENTLY` 的多数结构变更。ALTER TABLE 的开表参数就是它(`src/backend/commands/tablecmds.c:1110-1112`):

```c
// src/backend/commands/tablecmds.c:1110-1112
	 * complaining about deadlock risks.
	 */
	rel = relation_open(relationId, AccessExclusiveLock);
```

PG **没有锁升级**:ALTER TABLE 从一开始就按 AE 申请,不存在「先拿弱锁再请求强锁」的升级窗口(那才是死锁温床,其他数据库的老大难)。代价是 DDL 必须短小——所以大表加列要 `NOT VALID` + `VALIDATE` 两段走,加索引要 CIC,都是把 AE 期缩到最短的工程手法。

### 5.3 排队规则:矩阵之外的第二层秩序

冲突矩阵回答「能不能同时持有」,队列回答「谁先谁后」:

- **公平队列**:拿不到锁的进程挂进 LOCK 对象的 `waitProcs`;后续申请即使与队列前的等待者冲突,也不许越过(防止饿死)——这就是「一条慢查询排在 DDL 前面,DDL 及其后的所有查询全卡住」经典的**队头阻塞**:DDL 等慢查询(队列公平),新来的 SELECT 与 DDL 冲突(矩阵),全体排队。
- **`NOWAIT` / `lock_timeout`**:跳过排队(`NOWAIT` 直接报错)或限时(超时报错)。批处理脚本碰生产表前的标准防护。
- **查询超时全家桶**:`statement_timeout`/`lock_timeout`/`idle_in_transaction_session_timeout` 三件套分别管「执行多久」「等锁多久」「事务空闲多久」——队头阻塞事故的三道保险丝。

---

## 6. 观测:三级各自去哪看

| 想看什么 | 去哪看 | 能看到什么 |
| --- | --- | --- |
| 重量级锁(八级) | `pg_locks` | 每把锁的 mode、granted、对象(pid + locktype + relation…),`pg_blocking_pids()` 直接给阻塞源 |
| LWLock 等待 | `pg_stat_activity.wait_event_type/wait_event` | `LWLock` + tranche 名(如 `buffer_content`、`WALInsert`) |
| 自旋锁 | 无(设计上就该无感) | 露脸即 PANIC 日志 `stuck spinlock detected` |
| 行锁等待 | `pg_stat_activity` + `pg_locks` 的 transactionid 锁 | 等 `LOCKTAG_TRANSACTION`(§3,xmax 机制的等待点) |
| 锁队列位置 | `pg_locks` 中 `granted = f` 的行按 `pid` 对 `pg_blocking_pids()` | 谁排在谁后面 |

一个排查小抄:看到会话大量等 `LWLock` 且 tranche 是 `buffer_content`,是热页竞争(索引热点);等 `Lock`(wait_event_type)就去 `pg_locks` 对八级矩阵;等 `transactionid` 多半是行冲突,去行锁深挖篇对机制。

---

## 7. 实践清单:常见事故对应哪级哪档

| 事故 | 出事的层级/档位 | 防护 |
| --- | --- | --- |
| 事务里做 DDL 后业务卡住,全表查询挂死 | 第三级 AE + 队头阻塞 | DDL 独立事务;`lock_timeout` 兜底 |
| 两个 CIC 并发,互相等到天荒地老 | 第三级 SUE 自冲突 | 别对同一张表并发结构维护;排队串行跑 |
| `VACUUM FULL` 期间业务全停 | 第三级 AE(区别于 SUE 的普通 VACUUM) | 大表用 pg_repack 类工具替代 |
| 建普通索引期间写入全停 | 第三级 SHARE | 换 CIC;注意 CIC 自己的两阶段更长 |
| 会话集体挂在 `LWLock: buffer_content` | 第二级热页竞争 | 检查热点索引/热点行分布 |
| 日志 `stuck spinlock detected` 后全实例重启 | 第一级 PANIC | 收集 core + 版本号报社区,几乎必是 bug |
| advisory 锁把 `max_locks_per_transaction` 吃穿 | 第三级(ADVISORY 与表锁共池) | advisory 锁计数单独规划 |

---

## 8. 核心机制总结

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| 三级怎么分 | 自旋锁(忙等)/ LWLock(信号量队列)/ 重量级锁(锁管理器) | `src/include/storage/s_lock.h`、`src/include/storage/lwlock.h:41-50`、`src/include/storage/lock.h` |
| 自旋锁失控会怎样 | `elog(PANIC)` 全实例崩溃恢复 | `src/backend/storage/lmgr/s_lock.c:78-91` |
| LWLock 怎么实现 | 单原子变量:独占哨兵值/共享计数 + 等待链表 | `src/backend/storage/lmgr/lwlock.c:47-53` |
| 八级定义在哪 | `lockdefs.h` 一行一档,注释即用途 | `src/include/storage/lockdefs.h:33-48` |
| 冲突规则在哪 | `LockConflicts[]` 位掩码矩阵 | `src/backend/storage/lmgr/lock.c:60-105` |
| 行锁在这八级里吗 | 不在:xmax 标记 + 等持行事务的 `LOCKTAG_TRANSACTION` | `src/backend/storage/lmgr/lmgr.c:655-664` |
| 为什么 SELECT 不打爆锁表 | 弱锁走 fastpath,不进主锁表 | `src/include/storage/proc.h:80-86` |
| 哪两档 VACUUM 拿锁不同 | 非 FULL=SUE,FULL=AE | `src/backend/commands/vacuum.c:2087-2093` |
| 死锁谁在管 | 只有第三级:`deadlock_timeout` 后 `DeadLockCheck` | `src/backend/storage/lmgr/proc.c:1866` |
| SUE 与自身冲突的后果 | 同表两个 CIC/VACUUM 互相排队死等(非死锁) | 冲突矩阵第 4 行(`lock.c:78-79`) |

---

## 9. 结尾:带走的产物与下一篇

带走三样:一张三级对照表(§4,分界线是「等的时间尺度」)、八级矩阵与四条推论(§5.1,重点记 SUE 自冲突与 AE 队头阻塞)、一张事故速查表(§7)。

回头看标题:三级是**纵轴**(为不同时长的占有配不同的机械),八级是**横轴**(同一个机械里按占有强度分档)。两级说法拼起来,就是 PG 锁系统的完整坐标系——以后再看到任何锁相关报错或视图输出,先问自己一句「这是哪一级的锁」,排查路径立刻清晰一半。

顺着读:行锁的完整机制(xmax、四种锁强度、MultiXact、升级)在[行锁：4 种锁模式与 MultiXact](./postgresql-row-lock-deep-dive/index.html);重量级锁的持有期如何跟着事务状态机走,在[事务：BEGIN 到 COMMIT 的双层世界](./postgresql-transaction-lifecycle/index.html)的两台状态机里;MVCC 让读不锁表的那半边证据,在[MVCC：一条数据的分身术](./postgresql-mvcc/index.html)。
