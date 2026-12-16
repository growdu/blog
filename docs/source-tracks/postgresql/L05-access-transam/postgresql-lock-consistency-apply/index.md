---
description: "背熟三级锁栈与八级冲突矩阵,遇到数据一致性事故仍然使不上劲:矩阵管并发仲裁,不管终态正确。订阅端 apply 靠单通道顺序白得一致性;并行 apply 靠 LOCKTAG_APPLY_TRANSACTION 把不可见的等待翻译成可检测的死锁环。"
tldr: "八级矩阵管「谁能同时持有」,一致性管「数据最后长什么样」。apply 的数据对不对不靠锁靠顺序;并行之后才需要两把会话锁把等待变成可检测的边。接缝在 tag 与协议,不在 mode。"
difficulty: 3
---

# 锁与一致性：apply 端的接缝

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,诊断「锁理论为什么接不上一致性」,以订阅端 apply 为标本,对 REL_18_7 源码拆解单通道顺序、LOCKTAG_APPLY_TRANSACTION 与等待图翻译 | 2026-12-16 |

> 本文回答一个很多人卡了很久的问题:三级锁、八级锁都学过了,也大致知道每档锁谁在用,为什么碰到数据一致性的事故还是无从下手?为什么锁知识和「数据对不对」连不起来,尤其到了订阅端 apply 的场景?前置阅读:
>
> - [锁层级：三级锁与八级锁全景](./postgresql-lock-levels/index.html)——三级锁栈与八级矩阵的坐标系,本文默认你已读过那篇
> - [MVCC：一条数据的分身术](./postgresql-mvcc/index.html)——快照规则,本文 §2 的第一台一致性机器
> - [行锁：4 种锁模式与 MultiXact](./postgresql-row-lock-deep-dive/index.html)——xmax 机制,本文 §2 的第二台

## 0. 钩子:背下了冲突矩阵,然后呢

先摆一个你可能亲身经历过的场面。你能对着白板把 8×8 冲突矩阵画出来,能讲清 SUE 自冲突为什么让两个 `CREATE INDEX CONCURRENTLY` 互等,能解释 AE 的队头阻塞;但订阅端报了 `duplicate key`,或者 apply worker 把本地业务拖死、日志里出现 `deadlock detected` 的时候,你翻出矩阵,发现**没有一个格子能查**——矩阵里任何一格写的都不是「数据不对」。

这不是你学得不够。八级冲突矩阵回答的问题是「**同一时刻,谁可以持有这个对象**」,而数据一致性要回答的问题是「**这些操作都做完之后,数据长什么样才算对**」。两张问题清单交集为零,所以拿着前者去找后者的答案,找不到是必然的,不是偶然的。

**一句话主旨**:矩阵是并发仲裁表,一致性是终态命题;PG 里前者从来不管后者——一致性由快照、xmax、顺序三台机器供给,锁系统只在需要「让某个进程停下来」的点上出借阻塞原语。订阅端 apply 是把这件事看得最清楚的标本:单 worker 时代一致性由顺序白给,锁毫无戏份;PG 16 引入并行 apply 之后,保序与死锁检测逼出了 `LOCKTAG_APPLY_TRANSACTION` 这个新 tag 和两把会话锁的协议——**理论接上实践的接缝,在 tag 与协议,不在 mode**。

**读者起点**:读过锁层级篇(三级锁栈、八级矩阵、队头阻塞),知道逻辑复制是「发布端解码、订阅端重放」。不需要读过并行 apply 的任何源码,本文自含。

---

## 1. 断桥:矩阵里没有「值」、没有「顺序」、没有「约束」

把两个问题清单并排摆开:

| | 能回答的问题 | 典型例子 |
| --- | --- | --- |
| 八级矩阵(锁层级篇 §5) | 同一时刻哪些模式可以共存于一个对象 | 两个 CIC 为什么互等;DDL 为什么挡住 `SELECT` |
| 数据一致性 | 一串事务执行完,终态对不对 | 两条并发 UPDATE 谁覆盖谁;两个节点同一行为什么不一样;这笔事务的变更先于那笔可见吗 |

矩阵对右边那排问题失灵,是因为它天生缺三个概念:

1. **没有「值」**。`ROW EXCLUSIVE` 与 `ROW EXCLUSIVE` 的格子是空的——同表并发写互不冲突,写写冲突的仲裁交给元组头上的 xmax,等的是持行事务的 `LOCKTAG_TRANSACTION`(锁层级篇 §3、行锁篇已拆)。也就是说,**「丢失更新」这类最典型的数据一致性事故,仲裁点不在八级矩阵里**。
2. **没有「顺序」**。矩阵是静态的兼容性陈述,只说「能不能同时持有」,不说「先后」。先提交先可见还是后提交先可见、变更按什么次序到达,矩阵无感。而复制场景的一致性几乎全是顺序命题——订阅端要按发布端的提交序重放。
3. **没有「约束」**。唯一键、外键、CHECK 都不是矩阵的格,由索引与执行器裁决。订阅端报 `duplicate key` 时矩阵帮不上任何忙——那不是锁问题,是「两端约束口径不一致 + 到达序」共同发出的信号。

那八级到底保护什么?**结构不变量**:DDL 重写表期间不许有人读(AE 挡 AS 那一格)、维护操作之间互斥(SUE 自冲突那一格)。这些是机械保护——保证「操作执行过程中对象不处于半成品状态」,不是「用户数据终态正确」。理解了这一点,断桥的第一半就清楚了:你学的那套坐标系,本来就不是为终态命题设计的。

---

## 2. 一致性由谁供给:三台机器,一个出借者

PG 的数据一致性真正由三台机器供给:

1. **快照规则(MVCC)**。终态读到的版本由快照判,不由锁判;读不阻塞写就是它的表层兑现。
2. **xmax 行级机制**。写写冲突在这里仲裁,等待点是「等持行事务收尾」——注意等待的 tag 是 `LOCKTAG_TRANSACTION`,锁的对象是**事务本身**,不是表、不是页、不是行所在的任何八级档位。
3. **顺序**。WAL 的单一写入序是全库变更的总顺序;恢复、逻辑解码、复制重放的一致性全部押在「按这个顺序重放会得到同样的终态」这一个事实上。

锁系统在其中的角色,一句话:**它不定义一致性,它在一致性需要「让某个进程停下来」的点上出借阻塞原语**。两个现成的证据:等行时,`XactLockTableWait` 挂在事务锁上等对方收尾(行锁篇);改结构时,ALTER TABLE 持 AE 改 catalog——这是矩阵的主场,但它保证的是改的过程中没人读半成品,改完后数据对不对仍由 redo 与快照裁决。

顺着这个视角看,重量级锁系统的语义单位就浮出来了。头文件的定义只说了一句话(`src/include/storage/lock.h:133-134`):

```c
// src/include/storage/lock.h:133-134
 * The LockTagType enum defines the different kinds of objects we can lock.
 * We can handle up to 256 different LockTagTypes.
```

锁什么,由 **tag** 回答;以多大强度锁,由 **mode** 回答;谁在什么时机以什么顺序拿放,由**协议**回答。八级 mode 是全部 tag 共用的强度词表——`pg_locks` 的 `locktype` 列把十二类 tag 原样列出来(`src/backend/utils/adt/lockfuncs.c:28-41`):relation、extend、frozenid、page、tuple、transactionid、virtualxid、spectoken、object、userlock、advisory、applytransaction。

前十一类里,真正载着一致性语义的几乎全是非 relation 的 tag:transactionid(等事务收尾)、spectoken(投机插入)、tuple。**只学了 mode 词表的人接不上一致性,是因为一致性事故的答案几乎总是写在 tag 和协议里**——这是断桥的第二半。

---

## 3. 标本:单 worker 的 apply,一致性白给

现在把标本摆上台。订阅端 apply worker 干的活,矩阵视角下和业务应用毫无区别:INSERT/UPDATE/DELETE 三条路径,开表全是同一个参数(`src/backend/replication/logical/worker.c:2427-2428`,另两处在 `worker.c:2586`、`worker.c:2797`):

```c
// src/backend/replication/logical/worker.c:2421-2428
	if (is_skipping_changes() ||
		handle_streamed_transaction(LOGICAL_REP_MSG_INSERT, s))
		return;

	begin_replication_step();

	relid = logicalrep_read_insert(s, &newtup);
	rel = logicalrep_rel_open(relid, RowExclusiveLock);
```

`RowExclusiveLock`,八级里第 3 档,和你的应用写同一张表时拿的锁一模一样。唯一的例外是 TRUNCATE——它重放的是结构级操作,所以拿结构级强度(`src/backend/replication/logical/worker.c:3289-3297`):

```c
// src/backend/replication/logical/worker.c:3289-3297
	LOCKMODE	lockmode = AccessExclusiveLock;

	/*
	 * Quick return if we are skipping data modification changes or handling
	 * streamed transactions.
	 */
	if (is_skipping_changes() ||
		handle_streamed_transaction(LOGICAL_REP_MSG_TRUNCATE, s))
		return;
```

除此之外,apply 不持有任何「特殊」的锁。那订阅端的数据凭什么和发布端一致?**凭顺序,不凭锁**。链路每一环都是顺序机器:

- 发布端:WAL 单一序 → 逻辑解码按提交序吐出事务(reorderbuffer 的重组,见[ReorderBuffer：事务与变更流的绑定](../../L14-replication-logical/postgresql-logical-replication-reorderbuffer-transaction/index.html));
- 传输:walsender 单条流,消息天然全序;
- 订阅端:apply worker 单循环逐条收(`src/backend/replication/logical/worker.c:3608-3612`),单线分发(`src/backend/replication/logical/worker.c:3402-3406`),收到 COMMIT 才提交对应事务——同一时刻只有一个事务在落地,提交序 = 到达序 = 发布端提交序。

```c
// src/backend/replication/logical/worker.c:3608-3612
/*
 * Apply main loop.
 */
static void
LogicalRepApplyLoop(XLogRecPtr last_received)
```

```c
// src/backend/replication/logical/worker.c:3402-3406
/*
 * Logical replication protocol message dispatcher.
 */
void
apply_dispatch(StringInfo s)
```

从 BEGIN 到 COMMIT 之间零把锁参与「保序」。这就是断桥的另一面,也是很多人在 apply 场景「用不上锁理论」的根源:**订阅端数据正确性的支柱根本不在锁系统里**。你在锁层级篇学的全部内容,对「订阅端数据对不对」这个问题本来就没有戏份——不是你没学到位,是这道题的答案写在别处。

---

## 4. 并行一开,顺序碎裂,锁登场

PG 16 的并行 apply 改变了 §3 的前提:leader apply worker(LA)把流式事务分发给并行 apply worker(PA)并发执行。「同一时刻只有一个事务在落地」没了,提交序需要重新买回来。为了买回它,PG 第一次在 apply 链路里造了锁——下面完整拆这场「造锁」,因为它是「锁机制接上一致性」全过程的第一现场。

### 4.1 新风险:发布端独立,订阅端依赖

风险定义写在 `applyparallelworker.c` 的头注释里(`src/backend/replication/logical/applyparallelworker.c:60-67`):

```c
// src/backend/replication/logical/applyparallelworker.c:60-67
 * Locking Considerations
 * ----------------------
 * We have a risk of deadlock due to concurrently applying the transactions in
 * parallel mode that were independent on the publisher side but became
 * dependent on the subscriber side due to the different database structures
 * (like schema of subscription tables, constraints, etc.) on each side. This
 * can happen even without parallel mode when there are concurrent operations
 * on the subscriber. In order to detect the deadlocks among leader (LA) and
```

拆开读:发布端串行执行、从不相遇的两个事务,到了订阅端可能并发——因为**两端的数据库结构可以不同**(订阅端多了唯一键、约束、触发器),发布端不存在的依赖,订阅端凭空长出来。注意后半句的「even without parallel mode」:apply worker 与本地业务会话并发时,同样的依赖错位照样发生。§3 那套「顺序白给」的前提,在这里已经被两端口径差异打穿了。

### 4.2 两个真实的死锁场景

头注释接着给了两个具体场景(`src/backend/replication/logical/applyparallelworker.c:87-99`):

```c
// src/backend/replication/logical/applyparallelworker.c:87-99
 * In order for lmgr to detect this, we have LA acquire a session lock on the
 * remote transaction (by pa_lock_stream()) and have PA wait on the lock before
 * trying to receive the next stream of changes. Specifically, LA will acquire
 * the lock in AccessExclusive mode before sending the STREAM_STOP and will
 * release it if already acquired after sending the STREAM_START, STREAM_ABORT
 * (for toplevel transaction), STREAM_PREPARE, and STREAM_COMMIT. The PA will
 * acquire the lock in AccessShare mode after processing STREAM_STOP and
 * STREAM_ABORT (for subtransaction) and then release the lock immediately
 * after acquiring it.
 *
 * The lock graph for the above example will look as follows:
 * LA (waiting to acquire the lock on the unique index) -> PA (waiting to
 * acquire the stream lock) -> LA
```

场景一(LA 对 PA):PA 正在执行 TX-1,LA 在执行 TX-2;LA 的 TX-2 撞上订阅端唯一键等着 PA 的 TX-1 放行,而 PA 做完手头的变更块,正等 LA 发下一批消息或收尾命令。两边各等各的——但 PA 的那个等待**睡在共享内存的消息队列上,不在任何锁系统的等待图里**,lmgr 的死锁检测器看不见它,环闭不上,卡死无解。

场景二是三方环(`src/backend/replication/logical/applyparallelworker.c:114-129`):

```c
// src/backend/replication/logical/applyparallelworker.c:114-129
 * In order for lmgr to detect this, we have PA acquire a session lock (this is
 * a different lock than referred in the previous case, see
 * pa_lock_transaction()) on the transaction being applied and have LA wait on
 * the lock before proceeding in the transaction finish commands. Specifically,
 * PA will acquire this lock in AccessExclusive mode before executing the first
 * message of the transaction and release it at the xact end. LA will acquire
 * this lock in AccessShare mode at transaction finish commands and release it
 * immediately.
 *
 * The lock graph for the above example will look as follows:
 * LA (waiting to acquire the transaction lock) -> PA-2 (waiting to acquire the
 * lock due to unique index constraint) -> PA-1 (waiting to acquire the stream
 * lock) -> LA
 *
 * This way when LA is waiting to finish the transaction end command to preserve
 * the commit order, we will be able to detect deadlock, if any.
```

PA-1、PA-2 各执行一个事务,PA-2 撞唯一键等 PA-1,PA-1 等 LA 的后续消息,而 LA 为了**保住提交序**必须等 PA-2 先收尾——三个进程互相等,其中两条边原本都不在等待图里。

把两个场景的共同形状提炼出来:**死锁不可检测,不是缺锁,而是缺边**。环上有一条等待藏在锁系统之外,检测器就永远凑不齐环。

### 4.3 解法:新 tag,借来的 mode

PG 16 的做法值得逐字看。它没有发明新的锁级别,没有发明新的模式,只加了一类 tag(`src/include/storage/lock.h:145-151`):

```c
// src/include/storage/lock.h:145-151
	LOCKTAG_SPECULATIVE_TOKEN,	/* speculative insertion Xid and token */
	LOCKTAG_OBJECT,				/* non-relation database object */
	LOCKTAG_USERLOCK,			/* reserved for old contrib/userlock code */
	LOCKTAG_ADVISORY,			/* advisory user locks */
	LOCKTAG_APPLY_TRANSACTION,	/* transaction being applied on a logical
								 * replication subscriber */
} LockTagType;
```

tag 的构成(`src/include/storage/lock.h:279-289`):

```c
// src/include/storage/lock.h:279-289
/*
 * ID info for a remote transaction on a logical replication subscriber is: DB
 * OID + SUBSCRIPTION OID + TRANSACTION ID + OBJID
 */
#define SET_LOCKTAG_APPLY_TRANSACTION(locktag,dboid,suboid,xid,objid) \
	((locktag).locktag_field1 = (dboid), \
	 (locktag).locktag_field2 = (suboid), \
	 (locktag).locktag_field3 = (xid), \
	 (locktag).locktag_field4 = (objid), \
	 (locktag).locktag_type = LOCKTAG_APPLY_TRANSACTION, \
	 (locktag).locktag_lockmethodid = DEFAULT_LOCKMETHOD)
```

注意最后一行:`DEFAULT_LOCKMETHOD`——和表锁共用同一个锁方法表,也就是**同一张八级冲突矩阵、同一个等待队列、同一个 DeadLockCheck**。整套重量级锁机械原样复用,新的只有「锁什么」。同一类 tag 下再用 objid 区分两把语义不同的锁(`src/backend/replication/logical/applyparallelworker.c:205-210`):

```c
// src/backend/replication/logical/applyparallelworker.c:205-210
/*
 * The type of session-level lock on a transaction being applied on a logical
 * replication subscriber.
 */
#define PARALLEL_APPLY_LOCK_STREAM	0
#define PARALLEL_APPLY_LOCK_XACT	1
```

**stream 锁(objid=0)**:补场景一缺的那条边。LA 侧,发 STREAM_STOP 之前先拿住(`src/backend/replication/logical/worker.c:1678-1687`):

```c
// src/backend/replication/logical/worker.c:1678-1687
		case TRANS_LEADER_SEND_TO_PARALLEL:
			Assert(winfo);

			/*
			 * Lock before sending the STREAM_STOP message so that the leader
			 * can hold the lock first and the parallel apply worker will wait
			 * for leader to release the lock. See Locking Considerations atop
			 * applyparallelworker.c.
			 */
			pa_lock_stream(winfo->shared->xid, AccessExclusiveLock);
```

PA 侧,把手头的变更块耗尽、没有下一块可处理时,以 AccessShare 试锁——**拿到就立刻放**(`src/backend/replication/logical/applyparallelworker.c:1623-1628`):

```c
// src/backend/replication/logical/applyparallelworker.c:1623-1628
	if (pg_atomic_sub_fetch_u32(&MyParallelShared->pending_stream_count, 1) == 0)
	{
		pa_lock_stream(MyParallelShared->xid, AccessShareLock);
		pa_unlock_stream(MyParallelShared->xid, AccessShareLock);
	}
}
```

「加锁即解锁」是本文最容易读反的一段。它不是为了互斥——是为了制造一条等待:如果 LA 正持着 AE(正在停流),PA 的 AS 请求就真睡在锁队列上,哪怕只有一个瞬间,「PA 等 LA」这条边就进了 lmgr 的等待图,死锁检测器看得见了。把 latch 上的睡眠翻译成等锁的睡眠,环才能闭合。

**xact 锁(objid=1)**:补场景二缺的那条边,方向反过来——PA 持 AE 从事务首条消息握到提交,LA 在事务收尾命令处以 AS 试锁,等 PA 放手(`src/backend/replication/logical/applyparallelworker.c:1286-1305`):

```c
// src/backend/replication/logical/applyparallelworker.c:1286-1306
/*
 * Wait until the parallel apply worker's transaction finishes.
 */
static void
pa_wait_for_xact_finish(ParallelApplyWorkerInfo *winfo)
{
	/*
	 * Wait until the parallel apply worker set the state to
	 * PARALLEL_TRANS_STARTED which means it has acquired the transaction
	 * lock. This is to prevent leader apply worker from acquiring the
	 * transaction lock earlier than the parallel apply worker.
	 */
	pa_wait_for_xact_state(winfo, PARALLEL_TRANS_STARTED);

	/*
	 * Wait for the transaction lock to be released. This is required to
	 * detect deadlock among leader and parallel apply workers. Refer to the
	 * comments atop this file.
	 */
	pa_lock_transaction(winfo->shared->xid, AccessShareLock);
	pa_unlock_transaction(winfo->shared->xid, AccessShareLock);
```

这一等,买回的正是 §3 免费拿到的提交序:「LA 必须等 PA 先提交,轮到自己才能提交」这个顺序约束,现在以锁等待的形式存在于等待图里。PA 提交侧的收尾有一个顺序敏感的细节——先置 FINISHED 状态,再放 AE 锁(`src/backend/replication/logical/worker.c:2246-2251`):

```c
// src/backend/replication/logical/worker.c:2246-2251
			/*
			 * It is important to set the transaction state as finished before
			 * releasing the lock. See pa_wait_for_xact_finish.
			 */
			pa_set_xact_state(MyParallelShared, PARALLEL_TRANS_FINISHED);
			pa_unlock_transaction(xid, AccessExclusiveLock);
```

顺序反过来会怎样:LA 的 AS 试锁成功后还要核对状态,状态没到位就报「lost connection to the parallel apply worker」——注释里那对函数(`pa_wait_for_xact_finish` 与这里的 FINISHED-before-unlock)是一对配套的握手。LA 侧的收口在 `pa_xact_finish`(`src/backend/replication/logical/applyparallelworker.c:1630-1655`):

```c
// src/backend/replication/logical/applyparallelworker.c:1630-1655
/*
 * Finish processing the streaming transaction in the leader apply worker.
 */
void
pa_xact_finish(ParallelApplyWorkerInfo *winfo, XLogRecPtr remote_lsn)
{
	Assert(am_leader_apply_worker());

	/*
	 * Unlock the shared object lock so that parallel apply worker can
	 * continue to receive and apply changes.
	 */
	pa_unlock_stream(winfo->shared->xid, AccessExclusiveLock);

	/*
	 * Wait for that worker to finish. This is necessary to maintain commit
	 * order which avoids failures due to transaction dependencies and
	 * deadlocks.
	 */
	pa_wait_for_xact_finish(winfo);

	if (!XLogRecPtrIsInvalid(remote_lsn))
		store_flush_position(remote_lsn, winfo->shared->last_commit_end);

	pa_free_worker(winfo);
}
```

注释自己把目的说破了:"maintain commit order"。§3 里「提交序 = 到达序」是白给的;到了并行模式,它是拿两把锁的协议**重新买**回来的。

还有一处细节回答「为什么不用现成的等事务原语」(`src/backend/replication/logical/applyparallelworker.c:131-135`):

```c
// src/backend/replication/logical/applyparallelworker.c:131-134
 * One might think we can use XactLockTableWait(), but XactLockTableWait()
 * considers PREPARED TRANSACTION as still in progress which means the lock
 * won't be released even after the parallel apply worker has prepared the
 * transaction.
```

两阶段提交下,本地 xid 进入 prepared 之后 `XactLockTableWait` 还当它在跑——等不到头。所以另造 tag,不借现成机制。

### 4.4 划重点:接缝的全部形状

把 §4 收拢成三句话:

1. **这两把锁不保护任何一行数据**。它们做的是翻译:把原本睡在消息队列与 latch 上的等待,翻译成 lmgr 等待图里的一条边,让死锁检测器凑齐环。
2. **mode 的语义跟着 tag 走,不跟着名字走**。同一个 `AccessShareLock`,tag 是 `LOCKTAG_RELATION` 时表示「我要读这张表」,tag 是 `LOCKTAG_APPLY_TRANSACTION` 时只是「等它放手的信号量」;`AccessExclusiveLock` 在这里也不是「DDL 大锁」,只是「独占占位」。八级词表被整个借走,原义全部卸载。
3. **一致性需要锁时,PG 扩的是 tag 和协议,不是级别和模式**。十二类 tag 里的 applytransaction 是为此而生;两把锁的加放时序(谁在哪个消息边界拿、拿到就放还是握到底)全部写在协议里。

反推回去,就是本文开头那个问题的答案:当你发现锁理论接不上手头的一致性问题时,缺的几乎从来不是更多 mode 知识——缺的是「**这里的等待对应哪个 tag、哪条协议边、顺序由哪台机器在保**」。

---

## 5. 兜底:检测不过关,就放弃并行

死锁检测是亡羊补牢。工程上还有一道更保守的闸:PA 一旦可能卡死——比如被本地会话的锁压住,或者 leader 到 PA 的消息队列发不进去——LA 不再硬塞,把剩余变更落到文件里序列化,等 PA 空出来再回放(`src/backend/replication/logical/applyparallelworker.c:1239-1252`):

```c
// src/backend/replication/logical/applyparallelworker.c:1239-1252
	winfo->serialize_changes = true;

	/* Initialize the stream fileset. */
	stream_start_internal(winfo->shared->xid, true);

	/*
	 * Acquires the stream lock if not already to make sure that the parallel
	 * apply worker will wait for the leader to release the stream lock until
	 * the end of the transaction.
	 */
	if (!stream_locked)
		pa_lock_stream(winfo->shared->xid, AccessExclusiveLock);

	pa_set_fileset_state(winfo->shared, FS_SERIALIZE_IN_PROGRESS);
```

发送侧的触发点在消息发不进去时(`src/backend/replication/logical/worker.c:606-614`):

```c
// src/backend/replication/logical/worker.c:606-614
			if (pa_send_data(winfo, s->len, s->data))
				return (action != LOGICAL_REP_MSG_RELATION &&
						action != LOGICAL_REP_MSG_TYPE);

			/*
			 * Switch to serialize mode when we are not able to send the
			 * change to parallel apply worker.
			 */
			pa_switch_to_partial_serialize(winfo, false);
```

这里的立场值得单独记:**一致性(提交序)是目的,并行度是可以随时牺牲的量**。锁能把等待变得可检测,但检测的前提是环真的闭合;当连检测都可能失效时,正确的动作是退回 §3 的顺序模式,用确定性换并行性。这是「接缝」的另一半——锁解决不了的场合,顺序机器兜底。

---

## 6. 把接缝变成抓手:订阅端一致性事故地图

理论接上了,落到排查上是三类事故、三套工具:

| 症状 | 性质 | 机制 | 去哪看 | 八级矩阵有用吗 |
| --- | --- | --- | --- | --- |
| `duplicate key`、行找不到、约束报错 | 逻辑异常 | 两端约束口径不同 + 到达序(§1 的「约束」缺口) | 日志的 `errcode 23505` 与冲突上下文;PG 17 起订阅端有冲突检测的记账,《订阅端 apply 与 DDL 同步》的「冲突检测」一节拆过 | 无用 |
| apply 卡住、LA/PA/本地会话互相等、`deadlock detected` | 机械异常 | 锁等待(§4 的等待图) | `pg_locks` 的 `locktype='applytransaction'` 行;`pg_stat_activity` 的 `wait_event='applytransaction'`;`pg_blocking_pids()`;`deadlock_timeout` 后检测器踢环上一员 | 有用,但要在等待图层面用,不是背矩阵 |
| 「订阅端执行顺序和发布端不一致」的疑虑 | 结构异常 | 并行模式的保序协议(§4.3) | 确认订阅的 `streaming` 配置;`pg_stat_subscription` 看 worker 形态;对照 §4.3 的两把锁是否如预期出现 | 间接 |

第二类里那把锁的可观测性,值得给足细节。`pg_locks` 对 `applytransaction` 的列映射(`src/backend/utils/adt/lockfuncs.c:328-336`):

```c
// src/backend/utils/adt/lockfuncs.c:328-336
			case LOCKTAG_APPLY_TRANSACTION:
				values[1] = ObjectIdGetDatum(instance->locktag.locktag_field1);
				values[8] = ObjectIdGetDatum(instance->locktag.locktag_field2);
				values[6] = ObjectIdGetDatum(instance->locktag.locktag_field3);
				values[9] = Int16GetDatum(instance->locktag.locktag_field4);
				nulls[2] = true;
				nulls[3] = true;
				nulls[4] = true;
				nulls[5] = true;
```

对照 `pg_locks` 的列序读:database=库 OID,transactionid=**远端 xid**,objid=**订阅的 OID**,objsubid=**0 是 stream 锁、1 是 xact 锁**(§4.3 的两个常量),relation/page/tuple/virtualxid 全空。所以「哪把锁」一眼可辨:

```sql
SELECT pid, granted, transactionid, objid, objsubid
FROM pg_locks WHERE locktype = 'applytransaction';
```

`granted=f` 的等待者是谁、它等的远端事务在哪个订阅、等的是流锁还是事务锁,一行 SQL 全齐;配合 `pg_stat_activity`(等锁时 `wait_event_type='Lock'`,`wait_event` 就是 `applytransaction`,官方释义见 `src/backend/utils/activity/wait_event_names.txt:429`)与 `pg_blocking_pids()`,§4.2 那两个环可以直接在视图里走一遍。

排查的心法也浓缩成三个问题——拿到任何 apply 侧的一致性疑虑,第一问永远不是「哪种锁模式冲突了」:

1. 这里的等待在等**谁**?(tag——transactionid 是等事务收尾,applytransaction 是等 apply 流/事务,relation 才是表锁的地盘)
2. 这条等待在等待图里**可见吗**?(协议——锁能检测死锁的前提是等待进了 lmgr;队列与 latch 上的等待检测器看不见)
3. **顺序**由谁在保?(机器——单 worker 靠单流重放,并行模式靠 xact 锁的收尾协议;都没有,才轮到锁)

---

## 7. 核心机制总结

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| 矩阵为什么接不上一致性 | 矩阵管「谁能同时持有」,一致性是终态命题;矩阵没有值/顺序/约束三个概念 | `src/backend/storage/lmgr/lock.c:60-105`(矩阵本体,锁层级篇已引) |
| 一致性由谁供给 | 快照规则 + xmax 行级机制 + 顺序;锁只在需要阻塞的点上出借原语 | `src/backend/storage/lmgr/lmgr.c:655-664`(等事务收尾) |
| 锁系统的语义单位是什么 | tag(锁什么)+ mode(强度)+ 协议(时机);mode 词表全 tag 共用 | `src/include/storage/lock.h:133-134`、`lockfuncs.c:28-41` |
| apply 的 DML 拿什么锁 | 普通客户端同款 `RowExclusiveLock`;TRUNCATE 例外拿 AE | `worker.c:2427-2428`、`2586`、`2797`、`3289-3297` |
| 单 worker 的一致性靠什么 | 单通道顺序:解码按提交序、单流传输、单循环重放;零把锁参与保序 | `worker.c:3608-3612`、`3402-3406` |
| 并行 apply 的新风险 | 发布端独立、订阅端依赖(两端结构不同);非并行也可能发生 | `applyparallelworker.c:60-67` |
| 死锁为什么检测不到 | 环上缺边:PA 等 LA 的等待睡在消息队列上,不在 lmgr 等待图 | `applyparallelworker.c:87-99`、`114-129` |
| PG 的解法加了什么 | 只加 tag:`LOCKTAG_APPLY_TRANSACTION`,复用同一套锁管理器与冲突矩阵 | `lock.h:145-151`、`lock.h:279-289` |
| stream 锁怎么补边 | LA 发 STREAM_STOP 前持 AE;PA 无块可处理时 AS 即放,制造等待 | `worker.c:1678-1687`、`applyparallelworker.c:1623-1628` |
| xact 锁怎么保序 | PA 全事务持 AE;LA 收尾时 AS 等待;PA 先置 FINISHED 再放锁 | `applyparallelworker.c:1286-1305`、`1630-1655`、`worker.c:2246-2251` |
| 为什么不用 XactLockTableWait | 两阶段下 prepared 仍被视作进行中,等不到头 | `applyparallelworker.c:131-135` |
| 检测失效时退到哪 | 序列化兜底:PA 卡住则 LA 落文件,退回顺序模式 | `applyparallelworker.c:1239-1252`、`worker.c:606-614` |
| `applytransaction` 锁怎么观测 | `pg_locks`:transactionid=远端 xid、objid=订阅 OID、objsubid=0/1 分 stream/xact | `lockfuncs.c:328-336`、`applyparallelworker.c:205-210` |

---

## 8. 结尾:带走的产物与下一篇

带走三样:**一句诊断**——矩阵管并发仲裁,一致性管终态正确,两者的接缝在 tag 与协议,不在 mode;**一张事故地图**(§6,三类事故三套工具,外加三个先问的问题);**一个识别力**——看 `pg_locks` 先看 `locktype` 列,再问这个 mode 在这个 tag 上是什么语义。

回头看锁层级篇:三级八级没有白学,它们回答的是「等待发生时,等的是哪种机械、多强」;本文补上的是「**这个等待代表什么语义**」——两半合起来,锁知识才第一次能回答「数据为什么不对」。

顺着读,按需取用:

- 加放时序的完整表格、PA 调用流程与监控细节(本文只拆了「为什么造这两把锁」):[并行 Apply：lock_stream 死锁防护](../../L14-replication-logical/postgresql-apply-parallel-lock-stream/index.html)
- apply worker 执行环境为什么特殊(跳过 parse/plan、触发器语义):[Apply Worker：与客户端执行差在哪](../../L14-replication-logical/postgresql-apply-vs-client-dml/index.html)
- 发布端提交序的第一现场——为什么解码能按提交序吐事务:[ReorderBuffer：事务与变更流的绑定](../../L14-replication-logical/postgresql-logical-replication-reorderbuffer-transaction/index.html)
- 订阅端全景(进程模型、冲突记账、表同步):主线章[订阅端 apply 与 DDL 同步：远端事务怎么在本地重放](../../L15-replication-apply/learning-path/23-subscription-apply-and-ddl-sync.md)
