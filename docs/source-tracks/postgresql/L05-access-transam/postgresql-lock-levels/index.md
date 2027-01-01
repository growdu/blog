---
description: "「三级锁」与「八级锁」的源码级拆解:自旋锁/LWLock/重量级锁构成锁栈三级,八级是重量级表锁的八个模式。逐级给出实现、等待方式、死锁检测与可观测性,附八级冲突矩阵与逐级使用场景。"
tldr: "三级锁是锁栈:自旋锁忙等、LWLock 保护共享内存、重量级锁管对象且能死锁检测。八级是第三级表锁的八个模式,ACCESS SHARE 到 ACCESS EXCLUSIVE。冲突矩阵、排队、fastpath 逐条对 REL_18_7 源码。"
difficulty: 3
---

# 锁层级：三级锁与八级锁全景

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,三级锁栈与八级表锁模式的源码级拆解,结合 PostgreSQL 18.7(REL_18_7)源码 | 2026-12-10 |
| growdu | 2026-12-24 复查重写至深稿基准:开头重立问题「一个「锁」字散在四处观测里,先定级再定档」,新增矩阵按位与判读、advisory 锁与表锁共用矩阵、同进程不冲突计数器、ALTER 按子命令算锁档、行锁四模式借八级四档做重量级等价、死锁软解重排与 autovacuum 被取消六处源码证据,补齐两根轴、矩阵读法、一条 UPDATE 的两级对照三张 mermaid 与「场景 × 该拿的锁 × 矩阵判读」速查表 | 2026-12-24 |

> 本文是「锁机制」分块的一篇,负责把两个常被混用的词钉死:三级锁(spinlock/LWLock/重量级锁)与八级锁(表锁八个模式)。行锁的元组级细节不在这里重复,看[行锁：4 种锁模式与 MultiXact](./postgresql-row-lock-deep-dive/index.html)。同阶段前文:
>
> - [事务：BEGIN 到 COMMIT 的双层世界](./postgresql-transaction-lifecycle/index.html)——重量级锁的持有期跟着那篇里的事务状态机走
> - [MVCC：一条数据的分身术](./postgresql-mvcc/index.html)——为什么 PG 的读几乎不上锁,答案在快照规则里
> - [自治事务源码分析](./postgresql-autonomous-transaction/index.html)——本文 §3.3 提到的「同进程锁不冲突」在那篇展开过

## 0. 问题:一个「锁」字散在四处观测里

排查锁问题时,同一个「锁」字指的东西完全不同:`pg_locks` 里的 relation 锁是八档表锁,`pg_stat_activity` 的 wait_event 是 LWLock 的 tranche 名,日志里 `stuck spinlock detected` 是第一级唯一的露脸方式。

而日常 UPDATE 的行冲突根本不进任何视图,四处观测互不相通,认错观测位就查错方向——所以第一个问题是:**报错与视图里的「锁」,到底是哪一级、哪一档?**

「三级」「八级」就是给这个问题定的两根轴。三级按等待的时间尺度分:几条指令的忙等、一小段代码的信号量睡眠、可能拖住整个事务的排队加死锁检测。八级只描述第三级里表锁的强度档位,一到八从小到大;前两级连「档」的概念都没有。

**一句话主旨**:三级的分界线是「等的时间尺度」,八级是第三级表锁的八个强度档;八级冲突矩阵回答「谁能同时持有」,不回答「数据最后长什么样」。排查动作因此分两步:先定级,再定档。

**读者起点**:你知道 SELECT 和 DDL 在并发时的行为差异,知道 `pg_locks` 这个视图存在。不需要先读行锁深挖篇,行锁只在本篇 §6 作为八级的对应面出现。**读完你能拿到**:三级逐级实现对照、八级逐档源码落点与矩阵读法、一条 UPDATE 的两级锁对照,以及一张「场景 × 该拿的锁 × 矩阵判读」速查表。

两根轴的关系先钉进一张图:

```mermaid
flowchart TB
    L1["第一级 自旋锁<br/>几条指令,忙等,无队列无模式"]
    L2["第二级 LWLock<br/>共享内存结构,两个模式,睡信号量"]
    L3["第三级 重量级锁<br/>数据库对象,事务寿命,排队加死锁检测"]
    L1 -.->|"护第二级自己的状态位"| L2
    L2 -.->|"护锁表分区与 buffer"| L3
    L3 --> M["LOCKTAG_RELATION 上的八个 LOCKMODE<br/>lockdefs.h 一档一行,冲突矩阵在这层"]
    M --> M1["1 AS / 2 RS / 3 RX<br/>SELECT,FOR UPDATE,DML<br/>fastpath 三档"]
    M --> M2["4 SUE / 5 Share / 6 SRE<br/>维护与手工强锁"]
    M --> M3["7 EX / 8 AE<br/>挡写甚至挡读的大锁"]
```

虚线是「下层护上层」:第三级锁表自己的分区靠第二级的 16 把分区 LWLock 护着(§2),LWLock 状态位的翻转又是自旋锁的活(§1)。八级不是第三级之外的东西,是它内部对「表」这一类对象的细分刻度。

---

## 1. 第一级:自旋锁——忙等几条指令的临界区

自旋锁保护的是**几条指令就能离开**的临界区:改一个 buffer header 的标志位、翻一个共享数组计数器。它没有队列、没有模式、没有死锁检测——就一个原子变量,拿不到就原地转圈。

实现在 `src/include/storage/s_lock.h`,开头两句把定位说死了(`src/include/storage/s_lock.h`):

```c
// src/include/storage/s_lock.h:3-7
 * s_lock.h
 *	   Implementation of spinlocks.
 *
 *	NOTE: none of the macros in this file are intended to be called directly.
 *	Call them through the macros in spin.h.
```

核心循环就是一条 TAS(test-and-set)加自旋(`src/backend/storage/lmgr/s_lock.c:s_lock`):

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

转圈不是匀速的。`perform_spin_delay` 做指数退避:每 `spins_per_delay` 次失败才睡一次,睡的时长从 1 毫秒起步、按随机 1~2 倍增长,超过上限回卷(`src/backend/storage/lmgr/s_lock.c:perform_spin_delay`)。

退避轮数定在 1000,时长下限 1 毫秒、上限 1 秒(`src/backend/storage/lmgr/s_lock.c:NUM_DELAYS`),头注释按这组配置估了总时长:**转满 1000 轮大约两分钟**(`src/backend/storage/lmgr/s_lock.c`)。

自旋锁的全部可靠性押在一个假设上:持有人只占几条指令。假设破了,就是下面的下场。

超时上报的动作是 PANIC(`src/backend/storage/lmgr/s_lock.c:s_lock_stuck`):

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

注意级别:PANIC 不是 ERROR——它把整个实例重置(所有会话断开、走崩溃恢复)。这是三级里自旋锁独有的失败放大率:一把锁卡死,放大成全实例重启。生产日志见到 `stuck spinlock`,基本等于内核 bug 或共享内存被改坏,不是应用层参数能调的。

谁在用:LWLock 内部的状态位、buffer 描述符的标志位、共享内存哈希表的元数据——纳秒到微秒级临界区。自己写扩展几乎永远不该碰它,用 LWLock。

---

## 2. 第二级:LWLock——共享内存结构的读写闸门

LWLock 保护的是**一段代码对共享内存数据结构的访问**:找到一个 buffer、往 WAL 缓冲插一条记录、扫一遍 procArray。它比自旋锁高级在两点:有两种模式(独占/共享),拿不到可以睡在信号量上而不是烧 CPU。

结构体只有三个字段,全部家当(`src/include/storage/lwlock.h:LWLock`):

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

`state` 一个原子变量承载全部语义,编码把位宽算得很紧:独占写哨兵值 `LW_VAL_EXCLUSIVE`(定成 `MAX_BACKENDS + 1`,比最大共享持有人数还大 1),共享持有人数从 1 起累加,最高三位留给等待者与释放标志(`src/backend/storage/lmgr/lwlock.c:LW_FLAG_HAS_WAITERS`)。

摘取与释放的语义,文件头注释两句说尽(`src/backend/storage/lmgr/lwlock.c`):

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

拿不到时的处理是「先试原子、再进队列、醒了再试」的四阶段(`src/backend/storage/lmgr/lwlock.c`):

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

模式只有两个:`LW_EXCLUSIVE` 与 `LW_SHARED`,外加一个仅供等待队列内部使用的 `LW_WAIT_UNTIL_FREE`(`src/include/storage/lwlock.h:LWLockMode`)。第一级没有模式,这一级两个,到第三级才有八档——「模式」这个概念逐级才出现。

两条使用纪律,直接从实现推出来:

- **持有时长必须是「一段代码」**:不能跨事务,不能在持锁期间调用可能报错的复杂逻辑。没有死锁检测,一旦成环就真的挂死,手工取消未必解得开。
- **可观测性弱**:`pg_locks` 里看不到 LWLock,只有 `pg_stat_activity` 的 `wait_event` 按 tranche 命名能看到「正在等谁」。排查时 tranche 名是第一手定位:等 `WALInsert` 是写 WAL 并发瓶颈,等 `buffer_content` 是热页竞争。

还有一个值得记住的层级关系:第三级锁管理器自己的哈希表,就是靠这一级护的。锁表分成 16 个分区,每把分区锁是 MainLWLockArray 里的一把 LWLock(`src/include/storage/lwlock.h:LOG2_NUM_LOCK_PARTITIONS`)。

tag 哈希模 16 选分区,取锁的宏是 `LockHashPartitionLock`(`src/include/storage/lock.h:LockHashPartitionLock`)。

---

## 3. 第三级:重量级锁——事务级的对象占有

### 3.1 对象字典:LOCKTAG

重量级锁(锁管理器管理的锁)与前两级的本质区别:锁的是数据库对象,持有期以事务为单位,而且必须处理死锁——事务可能持几十把锁互相等待,只有这一级配备了等待队列与死锁检测器。

锁的对象由 LOCKTAG 描述,它就是锁哈希表的 key(`src/include/storage/lock.h:LockTagType`):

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

这张枚举顺手澄清两个常见误会。

**行锁不等于 LOCKTAG_TUPLE。** 元组锁存在但只在极少数场景短暂使用(投机插入等待);日常 UPDATE 冲突的「行锁」是元组头上的 `xmax` 标记,等待者等的是**持行事务的 `LOCKTAG_TRANSACTION` 锁**——`XactLockTableWait` 的注释说得很直白(`lmgr.c:XactLockTableWait`):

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

xmax 加等事务锁的完整机制(四种强度、MultiXact、升级路径)在[行锁：4 种锁模式与 MultiXact](./postgresql-row-lock-deep-dive/index.html),本篇不重复。

**advisory 锁与表锁共用同一套锁管理器。** `LOCKTAG_ADVISORY` 只是又一个 tag 类型,区别只在锁方法号——`DEFAULT_LOCKMETHOD` 与 `USER_LOCKMETHOD`(`src/include/storage/lock.h:DEFAULT_LOCKMETHOD`)。

所以 `pg_advisory_lock` 也吃 `max_locks_per_transaction` 的预算,也会出现在死锁报错里,它不是免费的。

### 3.2 语义表:冲突矩阵的数据载体

锁方法的语义表是一个四字段结构体,`conflictTab` 就是八级冲突矩阵的数据载体(`src/include/storage/lock.h:LockMethodData`,节选):

```c
// src/include/storage/lock.h:109-117(节选,省略了中间几行)
typedef struct LockMethodData
{
	int			numLockModes;
	const LOCKMASK *conflictTab;
	...
} LockMethodData;
```

两个锁方法指向的是同一张冲突表(`src/backend/storage/lmgr/lock.c:default_lockmethod`):

```c
// src/backend/storage/lmgr/lock.c:125-134
static const LockMethodData default_lockmethod = {
	MaxLockMode,
	LockConflicts,
	lock_mode_names,
#ifdef LOCK_DEBUG
	&Trace_locks
#else
	&Dummy_trace
#endif
};
```

`user_lockmethod`(advisory 锁用的那张,`src/backend/storage/lmgr/lock.c:user_lockmethod`)同样把 `conflictTab` 指向 `LockConflicts`。八级矩阵因此是表锁与 advisory 锁共用的同一套判定规则,advisory 锁参与死锁检测不是巧合,是同一张表算出来的。

锁表打满的报错也出自这一层:`out of shared memory` 加 `increase max_locks_per_transaction` 的提示,在 `LockAcquireExtended` 里(`src/backend/storage/lmgr/lock.c:LockAcquireExtended`)。

### 3.3 同进程锁不冲突:计数器,不是冲突检查

重量级锁允许同一个进程对同一个对象反复申请。这不是靠冲突检查放行的,是根本走不到冲突检查:申请先查本进程的 LOCALLOCK 计数,大于零就直接加一放行(`src/backend/storage/lmgr/lock.c:LockAcquireExtended`,节选):

```c
// src/backend/storage/lmgr/lock.c:933-946(节选,省略了中间几行)
	/*
	 * If we already hold the lock, we can just increase the count locally.
	...
	if (locallock->nLocks > 0)
	{
		GrantLockLocal(locallock, owner);
		if (locallock->lockCleared)
			return LOCKACQUIRE_ALREADY_CLEAR;
		else
			return LOCKACQUIRE_ALREADY_HELD;
	}
```

就算走到了冲突检查,注释也把规则写死:「one process's locks don't conflict with one another」——session 锁与事务锁也不互斥,算冲突前先把自家持有的位减掉(`src/backend/storage/lmgr/lock.c`)。

这条规则是不少机制的地基:自治事务篇里「同进程两个事务,内层会越过外层的锁」的隔离性陷阱,根源就是冲突检查按进程算、不按事务算;并行查询里 workers 与 leader 的锁组不打架,也靠它。反过来读:想靠「再申请一次同档锁」探测别人,探测不到自己。

### 3.4 fastpath:弱锁不进主锁表

弱锁(AS/RS/RX,恰好是普通 SELECT 与 DML 最常用的三档)可以不走主锁表,直接记在自己 PGPROC 的私有槽位里(`src/include/storage/proc.h`):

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

槽位按组划分,每组 16 个(`src/include/storage/proc.h:FP_LOCK_SLOTS_PER_GROUP`),组数随 `max_locks_per_transaction` 配。这就是「千万张表的 SELECT 为什么不会塞满主锁表」的答案:绝大多数读锁根本不进主哈希表。

副作用在观测:fastpath 锁不参与冲突,`pg_locks` 里有 `fastpath` 列标记;强锁请求一来,别人的弱锁会被迁回主锁表再排队。资格判定与迁移的现场对照在[锁机制：三级与八级的现场对照](./postgresql-lock-scenes/index.html) §1——看到弱锁行 `fastpath = f`,几乎必有强锁在场。

---

## 4. 三级对照:一张表说清分界

|  | 自旋锁 | LWLock | 重量级锁 |
| --- | --- | --- | --- |
| 保护对象 | 几条指令的临界区 | 共享内存数据结构 | 数据库对象/事务 |
| 模式 | 无(只有独占) | EXCLUSIVE / SHARED | 八级(表锁) |
| 拿不到时 | 忙等(烧 CPU) | 睡信号量,有等待队列 | 睡信号量,优先队列,可插队 |
| 持有时长 | 纳秒~微秒 | 一段代码(微秒~毫秒) | 直到事务提交/回滚(会话锁除外) |
| 死锁检测 | 无 | 无 | 有(先重排队列,救不回才报错) |
| 可观测性 | 无 | `pg_stat_activity` wait_event(tranche 名) | `pg_locks` 全量可见 |
| 失败后果 | 卡死 → **PANIC 全实例重启** | 卡死 → 相关会话挂起,手工干预 | 死锁 → 检测器报错踢人 |
| 头文件 | `s_lock.h` | `lwlock.h` | `lock.h` / `lockdefs.h` |

一图流的读法:`SELECT` 执行时,表层拿八级里的 ACCESS SHARE(fastpath),页内容改动走 buffer 的 LWLock,buffer header 标志位翻转走自旋锁——**一条 SQL 同时穿过三级**,只是每级的持有粒度完全不同。

---

## 5. 八级锁:表锁的八个模式

八个模式的权威定义就在头文件里,一行一档,注释即用途(`src/include/storage/lockdefs.h:NoLock`):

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

模式名里最有误导性的是「Row」两个词:**ROW SHARE/ROW EXCLUSIVE 是表级锁**,表示「这个事务意图在表里动行」,锁本身加在表对象上。真行锁(xmax)不在这八级里,这正是 §3 反复强调的分层。

档位不是执行器挑的,是解析期就定了:查询里被 FOR UPDATE/SHARE 锁住的引用名拿 RS,其余拿 AS;DML 的目标表拿 RX(§5.2)。

执行器只做断言,确认锁已在手(`src/backend/executor/execUtils.c:ExecGetRangeTableRelation` 的 `Assert(rte->rellockmode == AccessShareLock || CheckRelationLockedByMe(...))`——正常查询开表用 NoLock,不再拿锁)。

### 5.1 冲突矩阵:八级的判定规则

矩阵的原文就在锁管理器实现里,每行一个模式的冲突位掩码,位序与 `lockdefs.h` 的档号一致,前四档原文如下(`src/backend/storage/lmgr/lock.c:LockConflicts`):

```c
// src/backend/storage/lmgr/lock.c:60-81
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

后四档(Share 到 AE)同一构形延伸到数组结尾(`src/backend/storage/lmgr/lock.c:LockConflicts`),AE 行对全部八档置位。翻译成人读的 8×8 表(行=你已持有,列=对方要申请,×=冲突):

| 持有\申请 | AS | RS | RX | SUE | S | SRE | E | AE |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| **ACCESS SHARE** |  |  |  |  |  |  |  | × |
| **ROW SHARE** |  |  |  |  |  |  | × | × |
| **ROW EXCLUSIVE** |  |  |  |  | × | × | × | × |
| **SHARE UPDATE EXCLUSIVE** |  |  |  | × | × | × | × | × |
| **SHARE** |  |  | × | × |  | × | × | × |
| **SHARE ROW EXCLUSIVE** |  |  | × | × | × | × | × | × |
| **EXCLUSIVE** |  | × | × | × | × | × | × | × |
| **ACCESS EXCLUSIVE** | × | × | × | × | × | × | × | × |

在代码里,这张矩阵的用法就是一次按位与:申请档位的冲突掩码,与对象上已授权档位的合集相与,非零即冲突(`src/backend/storage/lmgr/lock.c:LockCheckConflicts`):

```c
// src/backend/storage/lmgr/lock.c:1541-1554
	/*
	 * first check for global conflicts: If no locks conflict with my request,
	 * then I get the lock.
	 *
	 * Checking for conflict: lock->grantMask represents the types of
	 * currently held locks.  conflictTable[lockmode] has a bit set for each
	 * type of lock that conflicts with request.   Bitwise compare tells if
	 * there is a conflict.
	 */
	if (!(conflictMask & lock->grantMask))
	{
		PROCLOCK_PRINT("LockCheckConflicts: no conflict", proclock);
		return false;
	}
```

`grantMask` 是这个对象上所有已授权档位的位合集;相与之前还会把「我自己已持有的位」减掉(§3.3)。矩阵没有第二份副本——8×8 表、`LockConflicts[]`、这一次按位与,是同一条规则的三种写法。

读矩阵的步骤固定,画出来是:

```mermaid
flowchart LR
    Q["拿到一对锁:<br/>谁已持有,谁要申请"] --> R["第一步:找行<br/>已持有的档位"]
    R --> C["第二步:找列<br/>对方申请的档位"]
    C --> X{"交叉格有 ×?"}
    X -- "无 ×" --> OK["可同时持有<br/>后到者立即放行"]
    X -- "有 ×" --> W["后申请者进等待队列<br/>NOWAIT 则直接报错"]
    SUE["对角线上唯一的 ×:<br/>SUE 行打 SUE 列"] -.->|"第 4 行"| X
    AE["第 8 行全 ×:<br/>AE 与所有档互斥"] -.->|"第 8 行"| X
```

从矩阵里读出四条最有实用价值的推论:

1. **普通读和普通写互不冲突**——AS 与 RX 格子是空的,MVCC 的「读不阻塞写」在表层就由这一格保证(底层靠快照,见 MVCC 篇)。
2. **SUE 与自身冲突**——对角线上唯一的 ×。同一个表上不能同时跑两个 CREATE INDEX CONCURRENTLY:第二个 CIC 会在 SUE 上排队,而它自己持着 SUE,双方互相等下去。这是排队的死等不是死锁,只能靠 `lock_timeout` 兜底;VACUUM(非 FULL)与 CIC 互斥,同理。
3. **SHARE 挡写不挡读**——建普通索引期间表可读不可写,这是「大表建索引先停业务」的原因,也是 CIC 存在的理由。
4. **ACCESS EXCLUSIVE 与全部冲突**——DDL 大锁一拿,`SELECT * FROM t LIMIT 1` 都要排队;一条没提交的 DDL 事务能把整张表的所有查询挂死,生产事故榜第一名。

### 5.2 逐级使用场景与源码落点

**ACCESS SHARE(1)——所有读。** 任何查询打开表就加,fastpath(§3.4)主要为它服务;热备上不受限,恢复期只有强于 RX 的申请会被拒(见本节 AE 段)。

**ROW SHARE(2)——读加锁。** FOR UPDATE/SHARE 的表档在解析期选:`isLockedRefname` 命中就 RS,否则 AS(`src/backend/parser/parse_relation.c:addRangeTableEntry`):

```c
// src/backend/parser/parse_relation.c:1537-1543
	/*
	 * Identify the type of lock we'll need on this relation.  It's not the
	 * query's target table (that case is handled elsewhere), so we need
	 * either RowShareLock if it's locked by FOR UPDATE/SHARE, or plain
	 * AccessShareLock otherwise.
	 */
	lockmode = isLockedRefname(pstate, refname) ? RowShareLock : AccessShareLock;
```

**ROW EXCLUSIVE(3)——所有改数据的语句。** INSERT/UPDATE/DELETE/MERGE 的目标表,解析器开门时拿(`src/backend/parser/parse_clause.c:setTargetTable`):

```c
// src/backend/parser/parse_clause.c:198-206
	/*
	 * Open target rel and grab suitable lock (which we will hold till end of
	 * transaction).
	 *
	 * free_parsestate() will eventually do the corresponding table_close(),
	 * but *not* release the lock.
	 */
	pstate->p_target_relation = parserOpenTable(pstate, relation,
												RowExclusiveLock);
```

RX 相互不冲突——同一张表可以并发写,行级纠纷交给 xmax(§6)。注意 RX 按对象算:堆表一把,语句用到的每个索引各一把;没走索引的语句不锁索引。

**SHARE UPDATE EXCLUSIVE(4)——「软 DDL」。** 八级里最精妙的一档:护住表的维护操作不与别的维护并发,又不挡业务读写。VACUUM(非 FULL)与 ANALYZE 都拿它,`vacuum.c` 的分流一行写死(`src/backend/commands/vacuum.c:vacuum_rel`):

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

ANALYZE 的注释把意图说明白:确保两个 ANALYZE 不并发,顺带挡掉并发 VACUUM(`src/backend/commands/analyze.c:analyze_rel`)。

CIC 也拿 SUE,但它要跨很多个事务干活,靠的是**会话锁**:事务级锁随 COMMIT 散掉,会话锁不散。注释明说这把锁「cannot block, even if someone else is waiting」——因为事务里已持同档锁,而同进程的锁不冲突(§3.3)(`src/backend/commands/indexcmds.c:DefineIndex`,节选):

```c
// src/backend/commands/indexcmds.c:1654-1663(节选,省略了中间几行)
	 * Before committing, get a session-level lock on the table, to ensure
	 * that neither it nor the index can be dropped before we finish. This
	 * cannot block, even if someone else is waiting for access, because we
	 * already have the same lock within our transaction.
	...
	LockRelationIdForSession(&heaprelid, ShareUpdateExclusiveLock);
```

**SHARE(5)——普通 CREATE INDEX。** 分流就写在 CIC 的开关上:不带 CONCURRENTLY 拿 Share,带则拿 SUE(`src/backend/commands/indexcmds.c:DefineIndex`)。挡全部写、放读,与 SUE 互斥——停写建索引与不停写建索引,依据各占一档。

**SHARE ROW EXCLUSIVE(6)——自行掌管的强锁。** 手工 `LOCK TABLE t IN SHARE ROW EXCLUSIVE MODE` 的主力档。LOCK TABLE 不只锁点名的表:继承树逐个加锁,分区表锁父表连带全部子分区(`src/backend/commands/lockcmds.c:LockTableRecurse`)。

档位与权限梯度也对齐:UPDATE/DELETE/TRUNCATE/MAINTAIN 权限可以拿任何档,SELECT 权限只够 AS 及以下,INSERT 权限够 RX 及以下(`src/backend/commands/lockcmds.c:LockTableAclCheck`)。

**EXCLUSIVE(7)——挡一切但放读。** 与除 AS 外全部冲突,连 FOR UPDATE 的 RS 都挡。

内置用户是 REFRESH MATERIALIZED VIEW CONCURRENTLY,注释交代为什么恰好是 EX:既要挡并发 REFRESH,也不允许对正被改的行做 FOR UPDATE/SHARE(`src/backend/commands/matview.c`)。

批量导入想放任报表查询、挡住一切写入与锁行,手工 `LOCK TABLE t IN EXCLUSIVE MODE` 就是这一档的用法。

**ACCESS EXCLUSIVE(8)——DDL 大锁。** ALTER TABLE 的开表参数就是它(`src/backend/commands/tablecmds.c:DefineRelation`):

```c
// src/backend/commands/tablecmds.c:1110-1112
	 * complaining about deadlock risks.
	 */
	rel = relation_open(relationId, AccessExclusiveLock);
```

但 ALTER TABLE 不一定拿 AE:锁档按子命令逐个算,起点是 SUE,只有会改堆、会重写目录的子命令才升 AE(`src/backend/commands/tablecmds.c:AlterTableGetLockLevel`,节选):

```c
// src/backend/commands/tablecmds.c:4629-4838(节选,两处拼读)
LOCKMODE
AlterTableGetLockLevel(List *cmds)
{
	ListCell   *lcmd;
	LOCKMODE	lockmode = ShareUpdateExclusiveLock;

	foreach(lcmd, cmds)
	{
		AlterTableCmd *cmd = (AlterTableCmd *) lfirst(lcmd);
		LOCKMODE	cmd_lockmode = AccessExclusiveLock; /* default for compiler */
	...
			case AT_ValidateConstraint: /* Uses MVCC in getConstraints() */
				cmd_lockmode = ShareUpdateExclusiveLock;
				break;
```

VALIDATE CONSTRAINT 被单独定为 SUE——这就是「大表加约束先 NOT VALID 再 VALIDATE」两段走的源码依据:第二段 ALTER 不再要 AE,业务读写都不断。

还有一处特殊化:AE 在热备上是 ERROR。恢复期间对 OBJECT/RELATION 申请强于 RX 的锁直接报错(`src/backend/storage/lmgr/lock.c:LockAcquireExtended`):

```c
// src/backend/storage/lmgr/lock.c:863-871
	if (RecoveryInProgress() && !InRecovery &&
		(locktag->locktag_type == LOCKTAG_OBJECT ||
		 locktag->locktag_type == LOCKTAG_RELATION) &&
		lockmode > RowExclusiveLock)
		ereport(ERROR,
				(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
				 errmsg("cannot acquire lock mode %s on database objects while recovery is in progress",
						lockMethodTable->lockModeNames[lockmode]),
				 errhint("Only RowExclusiveLock or less can be acquired on database objects during recovery.")));
```

PG **没有锁升级**:ALTER 从第一条语句就按最终档位申请,不存在「先拿弱锁再换强锁」的升级窗口。代价是 DDL 必须短小——CIC、NOT VALID 两段式、pg_repack,全都是把 AE 期缩到最短的工程手法。

### 5.3 排队规则:矩阵之外的第二层秩序

矩阵回答「能不能同时持有」,队列回答「谁先谁后」。拿不到锁的进程挂进 LOCK 对象的等待队列;这个队列其实是个优先队列,插队是常态而不是异常(`src/backend/storage/lmgr/proc.c`,节选):

```c
// src/backend/storage/lmgr/proc.c:1149-1174(节选,省略了中间几行)
 * JoinWaitQueue -- join the wait queue on the specified lock
 *
 * It's not actually guaranteed that we need to wait when this function is
 * called, because it could be that when we try to find a position at which
 * to insert ourself into the wait queue, we discover that we must be inserted
 * ahead of everyone who wants a lock that conflict with ours. In that case,
 * we get the lock immediately. Because of this, it's sensible for this function
 * to have a dontWait argument, despite the name.
 ...
 * NOTES: The process queue is now a priority queue for locking.
```

规则有三层:正常落队尾;若我已持有的锁与队里某等待者的申请冲突,插到它前面;插完发现前面没人挡我,当场拿锁不等(所以函数才带 `dontWait` 参数)。这条插队规则的现场推演——它正是「AE 排在队里还能堵住新 SELECT」的另一半——在[锁机制：三级与八级的现场对照](./postgresql-lock-scenes/index.html) §3,本篇记机制。

限时退出也在同一条等待路径上装填:真要进队列睡眠时,若配了 `lock_timeout`,它与 `deadlock_timeout` 两个定时器一次注册(`src/backend/storage/lmgr/proc.c:ProcSleep`)。

`statement_timeout`/`lock_timeout`/`idle_in_transaction_session_timeout` 三件套分别管「执行多久」「等锁多久」「事务空闲多久」,是队头阻塞事故的三道保险丝。批处理脚本碰生产表前先设 `lock_timeout`,是标准动作。

CIC 的第二阶段还演示了「为什么不绕开队列」:它要等所有可能写表的事务收尾,用的就是真锁申请(ShareLock),注释直说理由——若某个事务正等着拿这张表的排他锁,绕过锁代码去数 ProcArray 会漏掉互等,让锁管理器的死锁检测兜底才安全(`src/backend/commands/indexcmds.c:DefineIndex`,节选):

```c
// src/backend/commands/indexcmds.c:1694-1706(节选,省略了中间几行)
	 * Note: the reason we use actual lock acquisition here, rather than just
	 * checking the ProcArray and sleeping, is that deadlock is possible if
	 * one of the transactions in question is blocked trying to acquire an
	 * exclusive lock on our table.  The lock code will detect deadlock and
	 * error out properly.
	 */
	WaitForLockers(heaplocktag, ShareLock, true);
```

---

## 6. 八级与行锁怎么对上:一条 UPDATE 各拿什么锁

表档在解析期定下,RX 挂在表对象上;行上另有一套四模式,与八级不同族——但两者通过一张映射表对应起来。heapam.c 把四个行锁模式各配一个重量级档,行锁真要等的时候借它选强度(`src/backend/access/heap/heapam.c:tupleLockExtraInfo`,节选):

```c
// src/backend/access/heap/heapam.c:133-155(节选,省略了 MultiXactStatus 列)
			tupleLockExtraInfo[MaxLockTupleMode + 1] =
{
	{							/* LockTupleKeyShare */
		AccessShareLock,
	...
	{							/* LockTupleShare */
		RowShareLock,
	...
	{							/* LockTupleNoKeyExclusive */
		ExclusiveLock,
	...
	{							/* LockTupleExclusive */
		AccessExclusiveLock,
	...
};
```

读法:FOR KEY SHARE 的行锁,重量级等价档是 AS;FOR SHARE 对应 RS;改键列的 UPDATE(含 FOR UPDATE、DELETE)对应 AE,改非键列的 UPDATE 对应 EX。行锁平时住在 xmax 与提示位里不进 `pg_locks`,这四档只在真争议时以重量级元组锁现身。

映射表上方的注释还提醒:每个行锁模式各配一到两个 MultiXactStatus(锁一个、更新一个),那套状态机的细节在行锁深挖篇。

UPDATE 选哪个行锁档,由「改没改键列」决定:改到的列与键相交,拿最强的 LockTupleExclusive;不相交就降为 NoKeyExclusive,外键检查(FOR KEY SHARE)因此不冲突(`src/backend/executor/execMain.c:ExecUpdateLockMode` 的 `ExecUpdateLockMode`,键列取自索引属性位图)。

外键案例的现场——改非键列无感、改键列全库排队——在[锁机制：三级与八级的现场对照](./postgresql-lock-scenes/index.html) §6。

一条 UPDATE 的两级落点画在一起:

```mermaid
flowchart LR
    U["UPDATE t SET v = v + 1<br/>WHERE id = 1"] --> T["表级:ROW EXCLUSIVE<br/>堆表一张,用到的索引各一张"]
    T --> M["表上后续申请者<br/>查八级矩阵:RX 行四个 ×"]
    U --> K{"改到键列?"}
    K -- "没改" --> R1["行级:LockTupleNoKeyExclusive<br/>xmax 打 NoKeyUpdate 标记<br/>重量级等价档 EX"]
    K -- "改了" --> R2["行级:LockTupleExclusive<br/>重量级等价档 AE"]
    R1 --> W["后来的行级申请者<br/>等持行事务:transactionid 锁"]
    R2 --> W
```

读图要点:表级与行级的仲裁对象不同——表上排队查八级矩阵,行上等待锚在持行事务的 `LOCKTAG_TRANSACTION` 锁(§3.1)。同一句 UPDATE 被堵住,先看等待者的 `wait_event`:relation 是表档冲突,transactionid 是行冲突,两者的处理手法完全不同。

---

## 7. 死锁检测:先重排队列,再谈报错

前两级等的东西成环不了:自旋锁只有持有人,LWLock 的等待队列同样无环。重量级锁面对多对象占有,环可能出现,所以只有它配了检测器——而且它不只会报错,第一选择是重排等待队列把环解开。状态枚举写着(`src/include/storage/lock.h:DS_NOT_YET_CHECKED`):

```c
// src/include/storage/lock.h:508-517
/* Deadlock states identified by DeadLockCheck() */
typedef enum
{
	DS_NOT_YET_CHECKED,			/* no deadlock check has run yet */
	DS_NO_DEADLOCK,				/* no deadlock detected */
	DS_SOFT_DEADLOCK,			/* deadlock avoided by queue rearrangement */
	DS_HARD_DEADLOCK,			/* deadlock, no way out but ERROR */
	DS_BLOCKED_BY_AUTOVACUUM,	/* no deadlock; queue blocked by autovacuum
								 * worker */
} DeadLockState;
```

`DS_SOFT_DEADLOCK` 的说明是「deadlock avoided by queue rearrangement」:检测器在等待图上找到环后,先尝试重排各队列把环解开,解开就继续等;重排也救不回来才报 `deadlock detected`(`src/backend/storage/lmgr/deadlock.c`)。

触发时机分两档:入队瞬间与队列里某个等待者互为冲突,当场记死锁(early deadlock,不用等);否则睡满 `deadlock_timeout`(默认 1 秒)做一次全图搜环。AB-BA 现场的重演与死锁报错的逐字段读法在[锁机制：三级与八级的现场对照](./postgresql-lock-scenes/index.html) §7,本篇记分工。

检测器还会替你管一件事:等 autovacuum 超过时限的进程,会向挡路的 autovacuum 发取消信号——防折返(wraparound)的 vacuum 除外(`src/backend/storage/lmgr/proc.c:ProcSleep`,节选):

```c
// src/backend/storage/lmgr/proc.c:1508-1539(节选,省略了中间几行)
		/*
		 * If we are not deadlocked, but are waiting on an autovacuum-induced
		 * task, send a signal to interrupt it.
		 */
		if (deadlock_state == DS_BLOCKED_BY_AUTOVACUUM && allow_autovacuum_cancel)
	...
			/*
			 * Only do it if the worker is not working to protect against Xid
			 * wraparound.
			 */
			if ((statusFlags & PROC_IS_AUTOVACUUM) &&
				!(statusFlags & PROC_VACUUM_FOR_WRAPAROUND))
```

这就是「查询被 vacuum 堵住,vacuum 过一会儿自己消失了」的机理:是死锁检测的副产物把非关键 vacuum 取消了,不是它恰好跑完。应用层别依赖这个行为,长查询依然该配 `lock_timeout`。

---

## 8. 观测:三级各自去哪看

| 想看什么 | 去哪看 | 能看到什么 |
| --- | --- | --- |
| 重量级锁(八级) | `pg_locks` | 每把锁的 mode、granted、fastpath、waitstart,`pg_blocking_pids()` 直接给阻塞源 |
| LWLock 等待 | `pg_stat_activity.wait_event_type/wait_event` | `LWLock` + tranche 名(如 `buffer_content`、`WALInsert`) |
| 自旋锁 | 无(设计上就该无感) | 露脸即 PANIC 日志 `stuck spinlock detected` |
| 行锁等待 | `pg_locks` 的 transactionid 锁 | 等 `LOCKTAG_TRANSACTION`(§3.1,xmax 机制的等待点) |
| 锁队列位置 | `pg_locks` 中 `granted = f` 的行 + `pg_blocking_pids()` | 谁排在谁后面,`waitstart` 给排队起点 |

排查小抄:会话大量等 `LWLock` 且 tranche 是 `buffer_content`,是热页竞争(索引热点);等 `Lock`(wait_event_type)就去 `pg_locks` 对八级矩阵,`granted = f` 的行就是队列成员;等 `transactionid` 多半是行冲突,去行锁深挖篇对机制。自旋锁不出现在任何视图里,露脸即 PANIC 日志。

---

## 9. 速查:场景 × 该拿的锁 × 矩阵判读

| 场景 | 该拿的锁 | 矩阵判读 |
| --- | --- | --- |
| 报表/普通 SELECT | ACCESS SHARE(fastpath) | 只怕 AE;排队的 AE 会经 waitMask 堵住新来的 SELECT |
| OLTP 增删改 | ROW EXCLUSIVE(堆 + 用到的索引各一把) | 同档互不冲突;怕 Share/SRE/EX/AE 四档 |
| 读时锁行(FOR UPDATE) | ROW SHARE + 行上 LockTupleExclusive | 表档只怕 EX/AE;SRE 挡不住它(§5.2) |
| CIC 建索引 | SHARE UPDATE EXCLUSIVE + 会话锁 | 自冲突:第二个 CIC/VACUUM 死等非死锁;放行 RX 写 |
| 普通建索引 | SHARE | 挡全部写放读;与 SUE 互斥 |
| VACUUM / ANALYZE | SHARE UPDATE EXCLUSIVE | 与 CIC 互斥;防折返 vacuum 免疫取消信号(§7) |
| VACUUM FULL / 重建表 | ACCESS EXCLUSIVE | 与八档全冲突;热备上直接 ERROR |
| REFRESH MATVIEW CONCURRENTLY / 批量导入放报表 | EXCLUSIVE | 挡写与 FOR UPDATE,放普通读;继承树逐个子表都要过矩阵 |
| 改数据前占表 | SHARE ROW EXCLUSIVE | 挡写挡维护放读,连第二个 SRE 也挡 |
| 大表加列/加约束 | 主段 AE,VALIDATE 段降 SUE | `AlterTableGetLockLevel` 按子命令算;AE 期缩到最短 |

读表两条:「该拿的锁」列写的是表档,行上另拿什么见 §6;「矩阵判读」列的第一步都是先归档位、再查格子,而不是先调超时参数。

---

## 10. 结尾:两根轴与下一篇

三级是纵轴——为不同时长的占有配不同的机械;八级是横轴——第三级内部按占有强度分档。两轴拼起来,PG 锁系统就是一个可查的坐标系:再看到任何锁相关报错,先问「哪一级」(自旋锁收 core 报社区,LWLock 查 tranche 找热点,重量级锁进 `pg_locks`),再问「哪一档」,排查路径就定了。

矩阵到这里只回答了「谁能同时持有」。下一站往矩阵外走:[锁与一致性：apply 端的接缝](./postgresql-lock-consistency-apply/index.html)专门拆「矩阵管并发仲裁,不管数据终态」这道缝——订阅端 apply 的等待怎么被翻译进等待图,单通道顺序怎么替代锁。

本篇的另一半证据在旁边:行锁的完整机制(xmax、四种强度、MultiXact)在[行锁：4 种锁模式与 MultiXact](./postgresql-row-lock-deep-dive/index.html);重量级锁的持有期跟着事务状态机走,在[事务：BEGIN 到 COMMIT 的双层世界](./postgresql-transaction-lifecycle/index.html)。

MVCC 让读不锁表的那半边,在[MVCC：一条数据的分身术](./postgresql-mvcc/index.html)。
