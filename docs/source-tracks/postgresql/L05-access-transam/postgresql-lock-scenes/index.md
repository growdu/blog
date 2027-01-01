---
description: "在一台真跑的 PostgreSQL 18.7 上把三级锁与八级锁逐档演一遍:一条 UPDATE 的解剖、读挡 DDL、CIC 与写入共存、AE 排队插队拖住新读者、外键改键后插入被挡、死锁循环 1 秒被检测——每个实验都有 pg_locks 输出与 REL_18_7 源码落点。"
tldr: "三级是锁栈:自旋锁看不见、LWLock 微秒级、重量级锁才进 pg_locks;八级是第三级表锁的八个模式,每一档本文都给出真机会话实验——谁拿锁、谁被挡、等了几秒、源码哪一行在申请。行锁四种模式用两个外键案例对比着看。"
difficulty: 3
---

# 锁机制：三级与八级的现场对照

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,在一台真跑的 PostgreSQL 18.7 上逐级逐档重演锁行为,每个现场配 pg_locks 实拍与 REL_18_7 源码落点 | 2026-12-16 |
| growdu | 2026-12-23 复查重写至深稿基准:开头重立问题「三级在哪一层、八级在哪一档」,正文改为七个场景逐场对照(读一行/改一行/改结构/建索引/读时锁行/行上两套账/死锁),新增 fastpath 资格与迁移、冲突判定两步、队列插队规则、行锁等待原语、入队即时死锁判五处源码证据,补齐层级关系、AE 排队、死锁环、加锁路径分支四张 mermaid 与「信号 × 层级 × 手法」速查表 | 2026-12-23 |

> 「锁机制」的机制面(锁栈怎么实现、冲突矩阵怎么编码、fastpath 与
> 排队规则)已有[锁层级：三级锁与八级锁全景](./postgresql-lock-levels/index.html)
> 一篇负责;本文负责另一半——**每一级、每一档,都给你一个真机会话
> 重演**:谁拿锁、`pg_locks` 长什么样、谁挡住谁、等了几秒。前置:
>
> - [锁层级：三级锁与八级锁全景](./postgresql-lock-levels/index.html)——三级锁栈与八级模式的源码全景,本文的实验在它给的框架里跑
> - [行锁：4 种锁模式与 MultiXact](./postgresql-row-lock-deep-dive/index.html)——行锁的 xmax/MultiXact 机制深挖,本文 §6 只拍它的现场
> - [共享内存：六个现场与源码对照](../../L03-storage/postgresql-shmem-scenes/index.html)——LWLock 与锁表都住在共享内存里,那篇拍了它们的出生

## 0. 问题:一条 UPDATE 的两套账

本文回答一个现场问题:**三级锁和八级锁各自在哪一层,现场怎么
区分**。先看标本——一条最普通的写操作,事务里挂着未提交,此刻
它的锁清单:

```sql
-- 会话 A
BEGIN; UPDATE t SET v = v + 1 WHERE id = 1;  -- 不提交
```

第三个会话里查它的锁清单:

```sql
SELECT locktype, mode, granted FROM pg_locks
WHERE pid = <A 的 pid> AND locktype NOT IN ('extension')
ORDER BY locktype;
```

```text
   locktype    |       mode       | granted
---------------+------------------+---------
 relation      | RowExclusiveLock | t
 relation      | RowExclusiveLock | t
 transactionid | ExclusiveLock    | t
 virtualxid    | ExclusiveLock    | t
(4 rows)
```

四行读法:两张 relation 是堆表 `t` 和它的主键索引,各一把
RowExclusive;transactionid 与 virtualxid 是它自己的事务号。这四行
全是同一级的账——第三级重量级锁。

但这只是账面上的一半。这条语句在执行的一秒里还动用了前两级几十
上百次——改元组前抢 buffer 的内容锁,在锁管理器的分区锁下写哈希
表,翻 ProcArray 时的自旋锁。它们一概不进 `pg_locks`。

一条 UPDATE 同时挂在两把刻度上:三级说它穿了几层,八级说它在第三
级里占哪个档。下面七场对照,每场是「同一件事」,给两套账各拍一张
现场。

两级的关系先钉进一张图——八级不是第三级之外的东西,是第三级内部
对「表」这一类对象的细分刻度:

```mermaid
flowchart TB
    L1["第一级 自旋锁<br/>几条指令的临界区,忙等"]
    L2["第二级 LWLock<br/>共享内存结构,睡信号量"]
    L3["第三级 重量级锁<br/>锁管理器,事务寿命,pg_locks 可见"]
    L1 -.->|"护 LWLock 自己的状态位"| L2
    L2 -.->|"护锁表分区与 buffer"| L3
    L3 --> M1["表对象 LOCKTAG_RELATION<br/>八级档位:AS 到 AE"]
    L3 --> M2["事务对象 LOCKTAG_TRANSACTION<br/>行锁等待的落点"]
    L3 --> M3["其余对象<br/>virtualxid / tuple / page / advisory"]
```

八级档位定义在一个枚举里,位掩码按长期打算留了 10 个槽,八级之外
还有两个空位(`src/include/storage/lock.h:MAX_LOCKMODES`):

```c
// src/include/storage/lock.h:82-83
/* MAX_LOCKMODES cannot be larger than the # of bits in LOCKMASK */
#define MAX_LOCKMODES		10
```

现场区分手法只有两步:先看 `pg_stat_activity` 的
`wait_event_type` 定「哪一级」(LWLock → 第二级,Lock → 第三级,
自旋锁不出现);再看 `pg_locks` 的 `mode` 列定「哪一档」。前两级
不配速查表里的绝大多数信号——它们要么看不见,要么露脸即是故障。

## 1. 场景一:读一行——三级全穿过,八级只落一档

最弱的一档是 ACCESS SHARE:一切对表的读取,`SELECT` 打开表就顺手
拿一把。入口统一在开表,`lockmode` 参数就是档位
(`src/backend/access/common/relation.c:relation_open`):

```c
// src/backend/access/common/relation.c:40-48
 *		An error is raised if the relation does not exist.
 *
 *		NB: a "relation" is anything with a pg_class entry.  The caller is
 *		expected to check whether the relkind is something it can handle.
 * ----------------
 */
Relation
relation_open(Oid relationId, LOCKMODE lockmode)
{
```

函数体里第一件正事是拿锁,而且**锁在 relcache 之前**——先锁后看:

```c
// src/backend/access/common/relation.c:53-55
	/* Get the lock before trying to open the relcache entry */
	if (lockmode != NoLock)
		LockRelationOid(relationId, lockmode);
```

这把 AS 多半不进主锁表:弱锁有资格走 fastpath,直接记在进程私有
数组里(`src/backend/storage/lmgr/lock.c:LockAcquireExtended`):

```c
// src/backend/storage/lmgr/lock.c:976-987
	/*
	 * Attempt to take lock via fast path, if eligible.  But if we remember
	 * having filled up the fast path array, we don't attempt to make any
	 * further use of it until we release some locks.  It's possible that some
	 * other backend has transferred some of those locks to the shared hash
	 * table, leaving space free, but it's not worth acquiring the LWLock just
	 * to check.  It's also possible that we're acquiring a second or third
	 * lock type on a relation we have already locked using the fast-path, but
	 * for now we don't worry about that case either.
	 */
	if (EligibleForRelationFastPath(locktag, lockmode) &&
		FastPathLocalUseCounts[FAST_PATH_REL_GROUP(locktag->locktag_field2)] < FP_LOCK_SLOTS_PER_GROUP)
```

资格由两个条件圈定:mode 小于 SHARE UPDATE EXCLUSIVE(即 AS、RS、
RX 三档),且本进程的槽位没满——每个分组 16 个槽
(`src/include/storage/proc.h:FP_LOCK_SLOTS_PER_GROUP`)。写满之前,SELECT 的表锁连主
哈希表都不碰。

fastpath 的锁不是「丢了账」,是记在别处。`pg_locks` 专门有一列标它:

```c
// src/backend/utils/adt/lockfuncs.c:361-366
		values[13] = BoolGetDatum(granted);
		values[14] = BoolGetDatum(instance->fastpath);
		if (!granted && instance->waitStart != 0)
			values[15] = TimestampTzGetDatum(instance->waitStart);
		else
			nulls[15] = true;
```

视图的供给方 `GetLockStatusData` 先扫各进程的私有数组,再扫主锁表
(`src/backend/storage/lmgr/lock.c:GetLockStatusData`):

```c
// src/backend/storage/lmgr/lock.c:3780-3791
	/*
	 * First, we iterate through the per-backend fast-path arrays, locking
	 * them one at a time.  This might produce an inconsistent picture of the
	 * system state, but taking all of those LWLocks at the same time seems
	 * impractical (in particular, note MAX_SIMUL_LWLOCKS).  It shouldn't
	 * matter too much, because none of these locks can be involved in lock
	 * conflicts anyway - anything that might must be present in the main lock
	 * table.  (For the same reason, we don't sweat about making leaderPid
	 * completely valid.  We cannot safely dereference another backend's
	 * lockGroupLeader field without holding all lock partition locks, and
	 * it's not worth that.)
	 */
```

注释里那句「none of these locks can be involved in lock conflicts
anyway」是这层设计的注脚:能走 fastpath 的锁根本不参与冲突,真有
冲突的对象必然已在主锁表里。观察纪律也给了:快照可能不一致,那些
数组不是同时锁住的。

资格会反转。强锁请求一来,fastpath 就得让路:先把别人已经记在私有
数组里的弱锁迁回主锁表,再继续走自己的申请
(`src/backend/storage/lmgr/lock.c:LockAcquireExtended`):

```c
// src/backend/storage/lmgr/lock.c:1025-1031
	if (ConflictsWithRelationFastPath(locktag, lockmode))
	{
		uint32		fasthashcode = FastPathStrongLockHashPartition(hashcode);

		BeginStrongLockAcquire(locallock, fasthashcode);
		if (!FastPathTransferRelationLocks(lockMethodTable, locktag,
										   hashcode))
```

SHARE UPDATE EXCLUSIVE 是两套规则之间的孤例——既没资格走
fastpath,也不惊动 fastpath,原因写在注释里
(`src/backend/storage/lmgr/lock.c:EligibleForRelationFastPath`):

```c
// src/backend/storage/lmgr/lock.c:263-264
 * that rarely conflict.  Because ShareUpdateExclusiveLock is
 * self-conflicting, it can't use the fast-path mechanism; but it also does
```

本场观察点:同一张表上一批 SELECT 的 relation 行若 `fastpath = t`,
说明弱锁还在私有数组里;看到 `fastpath = f` 的弱锁行,几乎必有强锁
在场把它们挤了下来——这本身就是「表上有维护操作」的间接信号。

三级视角回到同一条 SELECT:读页要抢 buffer 的内容锁,接口是
`src/backend/storage/buffer/bufmgr.c:LockBuffer` 的 `LockBuffer`:

```c
// src/backend/storage/buffer/bufmgr.c:5619-5629
/*
 * Acquire or release the content_lock for the buffer.
 */
void
LockBuffer(Buffer buffer, int mode)
{
	BufferDesc *buf;

	Assert(BufferIsPinned(buffer));
	if (BufferIsLocal(buffer))
		return;					/* local buffers need no lock */
```

内容锁(LWLock)护住「改页内字节」的几十条指令,页头标志位则由更
底层的原子变量兜着——第一级与第二级的分工在这里看得最清楚。自旋锁
的实现是一行宏(`src/include/storage/s_lock.h:S_LOCK`):

```c
// src/include/storage/s_lock.h:664-665
#define S_LOCK(lock) \
	(TAS(lock) ? s_lock((lock), __FILE__, __LINE__, __func__) : 0)
```

`TAS`(test-and-set)原子指令抢一下,抢不到就进 `s_lock` 原地转圈。
它没有模式、没有队列、没有 `pg_locks` 条目、没有等待事件——等一个
自旋锁的时间尺度是纳秒,登记开销比临界区本身还贵。它只露一次脸,
就是坏掉的时刻(`src/backend/storage/lmgr/s_lock.c:s_lock_stuck`):

```c
// src/backend/storage/lmgr/s_lock.c:89-90
	elog(PANIC, "stuck spinlock detected at %s, %s:%d",
		 func, file, line);
```

转圈超过时限(通常意味着持有人死在临界区里),进程组 PANIC,
postmaster 重启所有人。生产日志里见到 `stuck spinlock`,基本等于
「内核 bug 或硬件内存问题」,不是应用层能调的参数。

LWLock 等待看得见,但要运气。睡眠等待的原语是
`src/backend/storage/lmgr/lwlock.c:LWLockAcquire` 的 `LWLockAcquire`;每个
等待都在 `pg_stat_activity` 登记(`wait_event_type='LWLock'`)。

`wait_event` 列给出锁名,取值表在
`src/backend/utils/activity/wait_event_names.txt` 起的
`WaitEventLWLock` 段。等待通常只有微秒——快照大概率错过。

[共享内存篇第三幕](../../L03-storage/postgresql-shmem-scenes/index.html)
的并行查询实验里拍到过四名 worker 同时等在 LWLock 上的现场;本文
重跑同一实验,工人这次等在的是:

```text
  pid   |  backend_type   | wait_event_type |    wait_event
--------+-----------------+-----------------+------------------
 105882 | parallel worker | IPC             | MessageQueueSend
 105883 | parallel worker | IPC             | MessageQueueSend
 105884 | parallel worker | IPC             | MessageQueueSend
```

这组输出顺带钉死一个常见误读:`IPC/MessageQueueSend` 底层同样是
LWLock 在护队列——**等待事件是现象,锁是机制**,读
`pg_stat_activity` 要往 Mechanism 那一层再想一步。本场小结:同一件
「读一行」,三级账三级全穿(自旋、LWLock、重量级各一次),八级账只
落一档(AS),而且这一档多半记在主锁表之外。

## 2. 场景二:改一行——RX 家族互不相挡

所有写数据的语句(INSERT/UPDATE/DELETE/MERGE)在表上拿同一个档:
ROW EXCLUSIVE。冲突规则编码在
`src/backend/storage/lmgr/lock.c:LockConflicts` 的 `LockConflicts` 数组,RX
这一行只有四个 ✕:

```c
// src/backend/storage/lmgr/lock.c:74-76
	/* RowExclusiveLock */
	LOCKBIT_ON(ShareLock) | LOCKBIT_ON(ShareRowExclusiveLock) |
	LOCKBIT_ON(ExclusiveLock) | LOCKBIT_ON(AccessExclusiveLock),
```

RX 与 RX 之间的格子是空的——同一张表可以被任意多个事务并发写,
行与行的纠纷交给 xmax(§6),这是 PG 高并发的底盘。实验:A 挂一个
未提交写,B 建普通索引(需要 Share 档):

```text
   mode    | granted
-----------+---------
 ShareLock | f
```

B 等了 **4.01 秒**,A 提交才建起来。这就是「写挡建索引」的法律
依据——顺带看清一个不对称:普通 CREATE INDEX 挡写,而它自己的
表锁(Share)也怕写,同一格互为镜像。

本场观察点:写会话的 `pg_locks` 账就是 §0 解剖的四行——两张
relation 的 RowExclusive(堆 + 用到的索引各一把)、transactionid
与 virtualxid 各一把 Exclusive。少了哪张 relation 先别当异常,想想
这条 UPDATE 有没有走索引:没走的语句不锁索引。

## 3. 场景三:改结构——AE 的队列比矩阵多一层

ALTER/DROP/TRUNCATE/VACUUM FULL 拿最重的 ACCESS EXCLUSIVE。ALTER
的开表参数写得很直(`src/backend/commands/tablecmds.c:DefineRelation`):

```c
// src/backend/commands/tablecmds.c:1110-1112
	 * complaining about deadlock risks.
	 */
	rel = relation_open(relationId, AccessExclusiveLock);
```

注释里那句「keeps the lock manager from complaining about deadlock
risks」值得停一下:PG **没有锁升级**,ALTER 从第一条语句就按 AE
申请,不存在「先拿弱锁再换强锁」的升级窗口。代价是 DDL 必须短:
大表加列走 `NOT VALID` + `VALIDATE` 两段,加索引用 CIC,手法都在
缩 AE 期。

实验先看一对一:A 挂一条只读事务,B 做 DDL:

```sql
-- A
BEGIN; SELECT 1 FROM t WHERE id = 1;  -- 持 AS,不提交
-- B
ALTER TABLE t ADD COLUMN c2 int;      -- 需要 AE
```

B 卡住,快照:

```text
 wait_event_type | wait_event |         query
-----------------+------------+----------------------------------
 Lock            | relation   | ALTER TABLE t ADD COLUMN c2 int;

   locktype    |        mode         | granted
---------------+---------------------+---------
 relation      | AccessExclusiveLock | f
```

B 等了 **5.01 秒**。有一处容易看漏:AE 在 `pg_locks` 里已经登记为
`granted = f`——这个请求此刻在等待队列里,还没真正握在 B 手上。
「一条没提交的 SELECT 拖住一次 ALTER」的依据就这么两条:任何查询
打开表都要 AS,而 AS 只怕 AE。

升级成三会话:A 挂只读事务,B 的 ALTER 在队列,C **新开**一条普通
SELECT:

```text
  pid   |        mode         | granted
--------+---------------------+---------
 105352 | AccessShareLock     | t
 105353 | AccessExclusiveLock | f
 105362 | AccessShareLock     | f
```

三行同帧:A 的 AS 在锁上;B 的 AE 在队列;**C——一条什么都没得罪
的 SELECT——也在队列里**,`granted = f`,最终等了 **8.00 秒**才读
到数。矩阵只回答「AS 与 AE 冲突」;C 进队列的机理在冲突判定的
第二步——先查等待者的掩码,再查已持锁的掩码
(`lock.c:LockAcquireExtended`):

```c
// src/backend/storage/lmgr/lock.c:1088-1097
	/*
	 * If lock requested conflicts with locks requested by waiters, must join
	 * wait queue.  Otherwise, check for conflict with already-held locks.
	 * (That's last because most complex check.)
	 */
	if (lockMethodTable->conflictTab[lockmode] & lock->waitMask)
		found_conflict = true;
	else
		found_conflict = LockCheckConflicts(lockMethodTable, lockmode,
											lock, proclock);
```

B 入队时把自己的 AE 位写进了 `lock->waitMask`;C 的 AS 虽然与已持
有的 AS 无冲突,却与 waitMask 里的 AE 位相与为真——直接进队。这就
是 AE 的排队插队效应:一条排队的 DDL 能把新读者全堵在门外,生产
事故里「DDL 挂了,整库跟着挂」的机理就在这帧快照里。对策都在缩
AE 期,`lock_timeout` 是最后保险。

时序收成一张图:

```mermaid
sequenceDiagram
    participant A as 会话 A(只读事务)
    participant B as 会话 B(ALTER)
    participant C as 会话 C(新 SELECT)
    A->>A: 开表持 AccessShare,事务挂着不放
    B->>B: 申请 AccessExclusive,与 AS 冲突,入队
    Note over B: pg_locks 里 granted = f
    C->>C: 申请 AccessShare,矩阵说只怕 AE
    Note over C: waitMask 里有 AE,C 也进队——队头阻塞
    A->>A: 提交,放 AS
    B->>B: AE 放行,ALTER 执行完随事务放锁
    C->>C: 才轮到 AS,读到数
```

入队位置也有规则,不只是「排到队尾」。正常落队尾;若我已持有的锁
与队列里某个等待者的申请冲突,则插到那个等待者**前面**——注释把
两层意图都写了(`src/backend/storage/lmgr/proc.c:JoinWaitQueue`):

```c
// src/backend/storage/lmgr/proc.c:1226-1242
	/*
	 * Determine where to add myself in the wait queue.
	 *
	 * Normally I should go at the end of the queue.  However, if I already
	 * hold locks that conflict with the request of any previous waiter, put
	 * myself in the queue just in front of the first such waiter. This is not
	 * a necessary step, since deadlock detection would move me to before that
	 * waiter anyway; but it's relatively cheap to detect such a conflict
	 * immediately, and avoid delaying till deadlock timeout.
	 *
	 * Special case: if I find I should go in front of some waiter, check to
	 * see if I conflict with already-held locks or the requests before that
	 * waiter.  If not, then just grant myself the requested lock immediately.
	 * This is the same as the test for immediate grant in LockAcquire, except
	 * we are only considering the part of the wait queue before my insertion
	 * point.
	 */
```

落位动作就两行(`src/backend/storage/lmgr/proc.c:JoinWaitQueue`):

```c
// src/backend/storage/lmgr/proc.c:1313-1318
	if (insert_before)
		dclist_insert_before(waitQueue, &insert_before->links, &MyProc->links);
	else
		dclist_push_tail(waitQueue, &MyProc->links);

	lock->waitMask |= LOCKBIT_ON(lockmode);
```

本场观察点:`granted = f` 的行就是队列成员名单,`waitstart` 列
(§1 引过的 `lockfuncs.c:pg_lock_status`)给出每位等待者从何时排起;排
「谁挡住谁」用 `pg_blocking_pids()`,它读的就是这张等待图。

## 4. 场景四:建索引——一条命令的两个档位

同一条 CREATE INDEX,带不带 CONCURRENTLY 走两个档,分流写死在一行
(`src/backend/commands/indexcmds.c:DefineIndex`):

```c
// src/backend/commands/indexcmds.c:680-684
	 * NB: If the lock strength here ever changes, code that is run by
	 * parallel workers under the control of certain particular ambuild
	 * functions will need to be updated, too.
	 */
	lockmode = concurrent ? ShareUpdateExclusiveLock : ShareLock;
```

VACUUM 是同款分流:非 FULL 拿 SUE,FULL 直接升 AE
(`src/backend/commands/vacuum.c:vacuum_rel`):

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

**实验一(真实命令)**:对 220 MB 的表跑
`CREATE INDEX CONCURRENTLY`,快照拍到它拿着两把锁干活:

```text
           mode           | granted
--------------------------+---------
 RowExclusiveLock         | t
 ShareUpdateExclusiveLock | t
```

**实验二(共存合影)**:SUE 持有期间,另一个事务的 INSERT 照样
`granted = t`:

```text
  pid   |           mode           | granted
--------+--------------------------+---------
 104999 | ShareUpdateExclusiveLock | t
 105000 | RowExclusiveLock         | t
```

两行同时 `granted = t`——CIC 不挡写入,不是营销话术,是矩阵里 SUE
行没有 RX 的 ✕。反面:同一实验里 ALTER 拿 AE,`granted = f`,等了
**5.00 秒**。同一档锁,对写入宽、对维护和 DDL 狠——SUE 的设计意图
在两组输出里各自现形。

SUE 的自相冲突还有一个下场在 §1 已见过:它因此没有 fastpath 资格
(`lock.c:EligibleForRelationFastPath` 的注释)。两个 CIC 互相等是排队的死等,不是死锁
——检测器不管「自己那一列的 ✕」,只能靠 `lock_timeout` 兜底。普通
建索引(Share 档)挡写放读,4.01 秒的实验在场景二。

本场观察点:看 `pg_locks` 里 SUE 与 RX 同帧 `granted = t`,即 CIC
在跑且业务照常;若 SUE 与 SUE 同帧一真一假,就是两个维护操作在互
相排队,别当死锁查。

## 5. 场景五:读时锁行——RS 只怕两个敌人

`SELECT ... FOR UPDATE/FOR SHARE` 这类「读时锁行」,表上拿
ROW SHARE,行上另走 xmax(§6)。矩阵 RS 行只有两个 ✕,八级里最被
宽容的一档(`src/backend/storage/lmgr/lock.c:LockConflicts`):

```c
// src/backend/storage/lmgr/lock.c:71-72
	/* RowShareLock */
	LOCKBIT_ON(ExclusiveLock) | LOCKBIT_ON(AccessExclusiveLock),
```

这里有一个先入为主的纠错现场:我原本以为 SHARE ROW EXCLUSIVE 挡
`FOR UPDATE`,跑了——表被 SRE 持有时,`SELECT id FROM t WHERE
id=2 FOR UPDATE` **8 毫秒返回,畅通**。查矩阵才对:RS 只怕
EXCLUSIVE 和 AE。换成 EX 持表再跑:

```text
   locktype    |     mode      | granted
---------------+---------------+---------
 relation      | RowShareLock  | f
 virtualxid    | ExclusiveLock | t
```

`FOR UPDATE` 的表锁 `granted = f`,等了 **6.01 秒**。两条实验放
一起,RS 的生存空间一目了然:普通强锁不找读麻烦,只有
EXCLUSIVE/AE 连读加锁都拒。

EX 的内置用户是 `REFRESH MATERIALIZED VIEW CONCURRENTLY`
(`src/backend/commands/matview.c:ExecRefreshMatView`):

```c
// src/backend/commands/matview.c:127-128
	/* Determine strength of lock needed. */
	lockmode = stmt->concurrent ? ExclusiveLock : AccessExclusiveLock;
```

分流读法:普通 REFRESH 直接 AE,CONCURRENTLY 降到 EX——降的正是
AE 里「挡读」的那一档,留下「挡写与挡读加锁」的半张矩阵。EX 与
SRE 的分界线在这一格:挡不挡「读加锁」。批量导入想放报表但拒绝
任何人锁行,用 EX。

手工档位的 mode 直接来自语句,`LOCK TABLE` 命令把 `lockstmt->mode`
原样递进开表流程(`src/backend/commands/lockcmds.c:LockTableCommand`):

```c
// src/backend/commands/lockcmds.c:40-57
void
LockTableCommand(LockStmt *lockstmt)
{
	ListCell   *p;

	/*
	 * Iterate over the list and process the named relations one at a time
	 */
	foreach(p, lockstmt->relations)
	{
		RangeVar   *rv = (RangeVar *) lfirst(p);
		bool		recurse = rv->inh;
		Oid			reloid;

		reloid = RangeVarGetRelidExtended(rv, lockstmt->mode,
										  lockstmt->nowait ? RVR_NOWAIT : 0,
										  RangeVarCallbackForLockTable,
										  &lockstmt->mode);
```

内置命令几乎不用 SRE,它主要活在手工场景:
`LOCK TABLE t IN SHARE ROW EXCLUSIVE MODE`——SHARE 加自相冲突,
批量改数前先占住这张表,连另一个想占同档的也挡住,但放读。本场
观察点:同一条 `FOR UPDATE`,表锁 RS 的 `granted` 随对手档位翻转
(8 毫秒对 6.01 秒)——八级矩阵在现场最直观的一次显形。

## 6. 场景六:行上的两套账——xmax 不出门,重量级才现形

表锁八级之下,行上另有四个模式,定义与 SQL 的对应关系源码注释写得
明明白白(`src/include/nodes/lockoptions.h:LockTupleMode`):

```c
// src/include/nodes/lockoptions.h:49-59
typedef enum LockTupleMode
{
	/* SELECT FOR KEY SHARE */
	LockTupleKeyShare,
	/* SELECT FOR SHARE */
	LockTupleShare,
	/* SELECT FOR NO KEY UPDATE, and UPDATEs that don't modify key columns */
	LockTupleNoKeyExclusive,
	/* SELECT FOR UPDATE, UPDATEs that modify key columns, and DELETE */
	LockTupleExclusive,
} LockTupleMode;
```

行锁与表锁最大的不同:**它平时住在元组头的 xmax 与提示位里,不进
pg_locks**——重量级 tuple 锁条目只在真有争议时才现形。拿外键拍
正反两面,建 `parent(id PK, val)` 与 `child(pid REFERENCES parent)`:

**案例一:改非键列 vs 外键插入——共存,且零条目。**

```sql
-- A: UPDATE parent SET val = val + 1 WHERE id = 1;   (不提交)
-- B: INSERT INTO child VALUES (2, 1);               (不提交)
```

两句话各自成功;此刻 `pg_locks` 里 `locktype='tuple'` 的行数是
**0**。A 的更新按第三行注释拿的是 `NoKeyUpdate`(改的是 val,没碰
键),与外键检查要的 KeyShare 不冲突——整个检查靠 xmax 提示位
完成,重量级锁条目一个都没登记。

**案例二:改键列 vs 外键插入——重量级锁现形。**

```sql
-- A: UPDATE parent SET id = 2 WHERE id = 1;   (不提交,改键!)
-- B: INSERT INTO child VALUES (3, 1);
```

B 卡住,快照:

```text
  pid   |   locktype    |     mode      | granted
--------+---------------+---------------+---------
 105684 | transactionid | ShareLock     | f
 105681 | transactionid | ExclusiveLock | t
 105684 | tuple         | AccessShareLock | t
```

B 在等 **A 的事务**(`wait_event_type = Lock, wait_event =
transactionid`),而不是在等「那一行」——改键更新让外键检查与它
构成真冲突,B 的等待以事务号为锚。

外键检查的 SQL 长什么样,源码注释自己写了
(`src/backend/utils/adt/ri_triggers.c:RI_FKey_check`),拼串落点在
`RI_FKey_check()`:

```c
// src/backend/utils/adt/ri_triggers.c:450
			appendStringInfoString(&querybuf, " FOR KEY SHARE OF x");
```

行锁的申请入口统一在 `heap_lock_tuple`
(`src/backend/access/heap/heapam.c:heap_lock_tuple`):

```c
// src/backend/access/heap/heapam.c:4793-4800
TM_Result
heap_lock_tuple(Relation relation, HeapTuple tuple,
				CommandId cid, LockTupleMode mode, LockWaitPolicy wait_policy,
				bool follow_updates,
				Buffer *buffer, TM_FailureData *tmfd)
{
	TM_Result	result;
	ItemPointer tid = &(tuple->t_self);
```

真撞上时,等待原语是「等持行事务收尾」:

```c
// src/backend/access/heap/heapam.c:5231-5237
				/* wait for regular transaction to end, or die trying */
				switch (wait_policy)
				{
					case LockWaitBlock:
						XactLockTableWait(xwait, relation, &tuple->t_self,
										  XLTW_Lock);
						break;
```

`XLTW_Lock` 这个操作码会一路带进死锁报错的 CONTEXT,告诉读者是谁
在等行。生产启示就一句话:**更新父表非键列,业务无感;更新父表键
列,全库引用它的插入都要排队**——MySQL 系工程师迁过来时最容易被这
组行为惊讶。

本场观察点:`locktype='tuple'` 与 `locktype='transactionid'` 的分
工——前者是「真争议」的现场登记,后者是等待的锚。

`pg_stat_activity` 里对应的 `wait_event` 取值表在
`src/backend/utils/activity/wait_event_names.txt`:tuple 是
「等这一行」,transactionid 是「等事务收尾」。

## 7. 场景七:死锁——前两级死不了,第三级会破案

前两级等的是「一线」:自旋锁就一个持有人,LWLock 的等待队列也没有
环的概念——它们都不会死锁。重量级锁面对多对象占有,环可能出现,
所以只有它配了检测器(`src/backend/storage/lmgr/deadlock.c:DeadLockCheck`
的 `DeadLockCheck`):

```c
// src/backend/storage/lmgr/deadlock.c:219-220
DeadLockState
DeadLockCheck(PGPROC *proc)
```

检测分两档。快的一档在入队那一刻:队列前面的等待者与我互为冲突
(我挡他、他也挡我),当场记下死锁,不用等超时
(`src/backend/storage/lmgr/proc.c:JoinWaitQueue`):

```c
// src/backend/storage/lmgr/proc.c:1266-1276
					/*
					 * Yes, so we have a deadlock.  Easiest way to clean up
					 * correctly is to call RemoveFromWaitQueue(), but we
					 * can't do that until we are *on* the wait queue. So, set
					 * a flag to check below, and break out of loop.  Also,
					 * record deadlock info for later message.
					 */
					RememberSimpleDeadLock(MyProc, lockmode, lock, proc);
					early_deadlock = true;
					break;
				}
```

慢的一档是定时检查:入队后睡满 `deadlock_timeout` 才做一次全图搜
环(默认 1 秒,`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`)——多数
等待撑不满这个阈值,昂贵的搜环代码不必跑
(`src/backend/storage/lmgr/proc.c:ProcSleep`):

```c
// src/backend/storage/lmgr/proc.c:1373-1380
	/*
	 * Set timer so we can wake up after awhile and check for a deadlock. If a
	 * deadlock is detected, the handler sets MyProc->waitStatus =
	 * PROC_WAIT_STATUS_ERROR, allowing us to know that we must report failure
	 * rather than success.
	 *
	 * By delaying the check until we've waited for a bit, we can avoid
	 * running the rather expensive deadlock-check code in most cases.
```

经典 AB-BA 现场重演,A 拿行 1 想要行 2,B 拿行 2 想要行 1:

```text
ERROR:  deadlock detected
DETAIL:  Process 106152 waits for ShareLock on transaction 18835;
         blocked by process 106150.
Process 106150 waits for ShareLock on transaction 18836;
         blocked by process 106152.
HINT:  See server log for query details.
CONTEXT:  while updating tuple (0,14) in relation "t"
```

从 B 的第二次 UPDATE 到报错,约一秒——正是 `deadlock_timeout` 的
值(SHOW 实拍为 `1s`)。DETAIL 里两行就是**环本身**,双方 pid、
被等的 transactionid、互相挡谁,一应俱全;CONTEXT 给出案发现场的
元组物理位置。被挑中的牺牲者回滚,赢家若无其事继续。

```mermaid
flowchart LR
    A["会话 A<br/>持行 1,想改行 2"] -->|"等 B 的事务<br/>transactionid ShareLock"| B["会话 B<br/>持行 2,想改行 1"]
    B -->|"等 A 的事务"| A
    D["等待者自带的定时器<br/>deadlock_timeout 到点"] -.->|"全图搜环<br/>把自己报成死锁"| B
```

本场观察点:死锁报错自带双方坐标,不用再查;跨报错看不了环时,
`pg_blocking_pids()` 加 `pg_locks` 的等待行可以手工把环描出来。
前两级「死不了也查不了」与第三级「会死锁但会破案」,分工至此收齐。

## 8. 收拢:一次加锁的路径与两个观察视图

七场走完,把一次表锁申请从头到尾串起来。接力从开表开始:
`relation.c` 调 `LockRelationOid`,后者造 tag 并递进
(`src/backend/storage/lmgr/lmgr.c:LockRelationOid`):

```c
// src/backend/storage/lmgr/lmgr.c:106-116
void
LockRelationOid(Oid relid, LOCKMODE lockmode)
{
	LOCKTAG		tag;
	LOCALLOCK  *locallock;
	LockAcquireResult res;

	SetLocktagRelationOid(&tag, relid);

	res = LockAcquireExtended(&tag, lockmode, false, false, true, &locallock,
							  false);
```

从 `LockAcquireExtended` 起,路径按 fastpath 资格与冲突判定分岔,
七场实验各有落点:

```mermaid
flowchart TB
    ST["LockAcquireExtended<br/>tag + mode 进来"] --> FP{"mode 小于 SUE<br/>且槽位未满?"}
    FP -- "是" --> FPY["fastpath:记进私有数组<br/>pg_locks 的 fastpath 列为 t"]
    FP -- "否" --> SW{"可能有对手<br/>占着 fastpath?"}
    SW -- "是:mode 大于 SUE" --> TR["挂起 fastpath<br/>把别人的弱锁迁回主锁表"]
    SW -- "否" --> MT["分区 LWLock 下 SetupLockInTable"]
    TR --> MT
    MT --> CK{"与 waitMask 或<br/>已持锁冲突?"}
    CK -- "否" --> G["GrantLock,立即放行"]
    CK -- "是" --> Q["JoinWaitQueue 入队<br/>可能插队,可能当场判死锁"]
    Q --> W["WaitOnLock 睡眠<br/>deadlock_timeout 到点查环"]
```

两个观察视图各看哪一段。`pg_locks` 的 16 列是这张路径图的读数
(`src/backend/utils/adt/lockfuncs.c:pg_lock_status`):

```c
// src/backend/utils/adt/lockfuncs.c:116-147
		TupleDescInitEntry(tupdesc, (AttrNumber) 1, "locktype",
						   TEXTOID, -1, 0);
		TupleDescInitEntry(tupdesc, (AttrNumber) 2, "database",
						   OIDOID, -1, 0);
		TupleDescInitEntry(tupdesc, (AttrNumber) 3, "relation",
						   OIDOID, -1, 0);
		TupleDescInitEntry(tupdesc, (AttrNumber) 4, "page",
						   INT4OID, -1, 0);
		TupleDescInitEntry(tupdesc, (AttrNumber) 5, "tuple",
						   INT2OID, -1, 0);
		TupleDescInitEntry(tupdesc, (AttrNumber) 6, "virtualxid",
						   TEXTOID, -1, 0);
		TupleDescInitEntry(tupdesc, (AttrNumber) 7, "transactionid",
						   XIDOID, -1, 0);
		TupleDescInitEntry(tupdesc, (AttrNumber) 8, "classid",
						   OIDOID, -1, 0);
		TupleDescInitEntry(tupdesc, (AttrNumber) 9, "objid",
						   OIDOID, -1, 0);
		TupleDescInitEntry(tupdesc, (AttrNumber) 10, "objsubid",
						   INT2OID, -1, 0);
		TupleDescInitEntry(tupdesc, (AttrNumber) 11, "virtualtransaction",
						   TEXTOID, -1, 0);
		TupleDescInitEntry(tupdesc, (AttrNumber) 12, "pid",
						   INT4OID, -1, 0);
		TupleDescInitEntry(tupdesc, (AttrNumber) 13, "mode",
						   TEXTOID, -1, 0);
		TupleDescInitEntry(tupdesc, (AttrNumber) 14, "granted",
						   BOOLOID, -1, 0);
		TupleDescInitEntry(tupdesc, (AttrNumber) 15, "fastpath",
						   BOOLOID, -1, 0);
		TupleDescInitEntry(tupdesc, (AttrNumber) 16, "waitstart",
						   TIMESTAMPTZOID, -1, 0);
```

前三列读 tag(哪类对象),`mode` 读档,`granted`/`fastpath`/
`waitstart` 读队列状态——档位、握没握上、记在哪儿、等多久,四问
一次读齐。

`pg_stat_activity` 则补前两级:`wait_event_type = Lock` 的
`wait_event` 取值与 `locktype` 一一对应
(`src/backend/utils/activity/wait_event_names.txt`,节选):

```text
# src/backend/utils/activity/wait_event_names.txt:418-424(节选,省略了中间几行)
relation	"Waiting to acquire a lock on a relation."
page	"Waiting to acquire a lock on a page of a relation."
tuple	"Waiting to acquire a lock on a tuple."
transactionid	"Waiting for a transaction to finish."
virtualxid	"Waiting to acquire a virtual transaction ID lock; see <xref linkend=\"transaction-id\"/>."
```

判定顺序由此定型:先 `wait_event_type` 定级(LWLock → 第二级,
Lock → 第三级,自旋锁不出现,露脸即 PANIC);再 `pg_locks` 的
`mode` 定档;再 `pg_blocking_pids()` 找对家。

fastpath 分支上的锁不参与冲突,所以「查冲突」这个动作永远落在主锁
表那段路径上——`pg_locks` 里 `granted = f` 的行,就是这段路径的
现场登记。

## 9. 速查表:现场信号 × 对应锁层级 × 判定手法

| 现场信号 | 对应锁层级 | 判定手法 |
| --- | --- | --- |
| `stuck spinlock detected` PANIC 后全实例重启 | 第一级 自旋锁 | 内核 bug 或内存被改坏,收 core 报社区,应用层无参数可调 |
| `wait_event_type = LWLock` + tranche 名(如 buffer_content) | 第二级 LWLock | 看 `pg_stat_activity`;等待微秒级,多拍几帧快照 |
| `wait_event = relation` + `pg_locks` 有 `granted = f` 的表锁 | 第三级 表锁(AE 排队最常见) | 对 `pg_blocking_pids()` 找对家;查队头是谁 |
| SELECT 拖住 ALTER(5.01s) | 第三级 AS vs AE | 一切读都拿 AS;先找未提交的只读事务 |
| ALTER 之后新 SELECT 全堵(8.00s) | 第三级 AE 队头阻塞 | waitMask 让后来者进队(§3);`lock_timeout` 兜底 |
| CIC 与 INSERT 同帧 `granted = t` | 第三级 SUE vs RX | 矩阵 SUE 行没有 RX 的 ✕;维护不挡写 |
| 两个 CIC / VACUUM 互相等 | 第三级 SUE 自冲突 | 排队死等而非死锁,检测器不管;串行跑 |
| 同一条 FOR UPDATE 时快时慢 | 第三级 RS vs EX/SRE | RS 只怕 EX 与 AE(§5);查对手档位 |
| `locktype = tuple` 出现行 | 第三级 元组锁 | 真争议现场;多数行冲突只有 transactionid 行 |
| `wait_event = transactionid` | 第三级 事务锁(行冲突) | 等持行事务收尾(§6);机制在行锁深挖篇 |
| `pg_locks` 的 `fastpath = t` | 第三级 弱锁(AS/RS/RX) | 锁在私有数组;强锁请求会把它迁回主表(§1) |
| 约 1 秒后报 `deadlock detected` | 第三级 死锁 | DETAIL 两行即环(§7);牺牲者回滚,赢家继续 |
| 挂死但 `pg_locks` 空空如也 | 前两级(非第三级) | 查 `pg_stat_activity` 的 LWLock/PANIC;不进等待图 |

读表两条:「层级」列写的是判定动作要去的观察位,不是档位名;「手
法」列的第一步都是把信号归到具体场景,而不是先调超时参数。

## 10. 相关阅读

- [锁层级：三级锁与八级锁全景](./postgresql-lock-levels/index.html)——机制正本:锁栈实现、冲突矩阵编码、fastpath 与排队规则
- [锁与一致性：apply 端的接缝](./postgresql-lock-consistency-apply/index.html)——同系列上一篇:把本文的「谁挡谁」推进到「数据对不对」,接缝在 tag 与协议
- [行锁：4 种锁模式与 MultiXact](./postgresql-row-lock-deep-dive/index.html)——xmax 与 MultiXact 的完整机制,本文 §6 的深挖版
- [共享内存：六个现场与源码对照](../../L03-storage/postgresql-shmem-scenes/index.html)——锁表与 LWLock 的家,那篇拍了它们的出生
- [内存分配：六个现场与源码对照](../../L03-storage/postgresql-palloc-scenes/index.html)——私有内存的账本;长事务锁等待时,谁在吃内存
