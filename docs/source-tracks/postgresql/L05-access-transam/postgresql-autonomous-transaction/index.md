---
description: "PostgreSQL 至今没有原生自治事务,根子在「一个进程同时只有一个活动事务」这条架构铁律上。本文按 REL_18_7 源码拆解这条铁律的每一处证据,并回答:为什么自治事务只建议在 backend 会话里用 dblink 做,而不建议在 bg worker 里做。"
tldr: "一个进程只有一个顶层事务槽位:PGPROC、ResourceOwner 全是单例,同进程放不下第二个事务。自治=借一个新 backend:backend 错误接得住,bg worker 一错就 proc_exit,偶发失败放大成崩溃循环。"
difficulty: 3
---

# 自治事务：一进程一事务的铁律

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,从 PGPROC 与事务状态栈的源码约束推自治事务的实现边界,对照普通事务/子事务/dblink 三条路径,结合 PostgreSQL 18.7(REL_18_7)源码 | 2026-12-10 |
| growdu | 2026-12-24 复查升级至深稿基准:锚点全部重核到 REL_18_7,新增子事务压栈/弹栈、PL/pgSQL EXCEPTION(pl_exec.c)、dblink 事务边界三张 mermaid,补 PushTransaction/BeginInternalSubTransaction 逐字块;纠正 dblink 所在目录与 spi.c 行号两处旧引用 | 2026-12-24 |

> 本文是「PostgreSQL 源码内核」MVCC 与事务阶段的一篇。配套源码版本:PostgreSQL 18.7(REL_18_7,本机 `/work/ai/cwork/postgres-rel18_7`,commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`),文中行号全部按这棵树核过。同阶段前文:
>
> - [事务：BEGIN 到 COMMIT 的双层世界](./postgresql-transaction-lifecycle/index.html)——本文反复引用的 `TransState`/`TBlockState` 两台状态机,在那篇里拆得最细
> - [行锁：4 种锁模式与 MultiXact](./postgresql-row-lock-deep-dive/index.html)——本文 2.1 节「父持锁、子等待」的死锁分析,前置知识在那篇
> - [MVCC：一条数据的分身术](./postgresql-mvcc/index.html)——自治事务的提交对外可见与否,判据在那篇的快照规则里

## 0. 从一个滚没了的审计记录说起

先看一个所有从 Oracle 迁过来的工程师都会踩的坑。你给资金表挂了一个触发器,要求每次 UPDATE 都往审计表里写一条流水,审计表只追加、永不删:

```sql
CREATE OR REPLACE FUNCTION audit_transfer() RETURNS trigger AS $$
BEGIN
    INSERT INTO audit_log (op, account_id, amount, at_time)
    VALUES ('UPDATE', NEW.id, NEW.balance, now());
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_audit AFTER UPDATE ON account
FOR EACH ROW EXECUTE FUNCTION audit_transfer();
```

业务层跑:

```sql
BEGIN;
UPDATE account SET balance = balance - 100 WHERE id = 1;
-- 应用层这里出错,决定整体回滚
ROLLBACK;
```

`ROLLBACK` 之后去查 `audit_log`:空的。审计记录跟着业务事务一起滚没了——`INSERT INTO audit_log` 是在业务事务里执行的,它和那条 UPDATE 同生共死。

Oracle 里这有一句标准解法:函数声明里加 `PRAGMA AUTONOMOUS_TRANSACTION`,让函数体里的写操作开在一个独立提交的事务里,外面怎么滚都影响不到它。这就是自治事务(autonomous transaction)的定义:**在代码结构上嵌套在另一个事务里,在提交语义上完全独立**。

PostgreSQL 到今天(18.7)都没有这个特性——不是没做,是做不了。全树搜 `src/` 和 `contrib/`,`autonomous` 一个字都搜不到;官方 wiki 上这个特性挂了很多年,补丁来了几轮都没能进上游。问题出在哪?不是缺一条语法,而是撞上了 PostgreSQL 事务子系统的一条架构铁律:

> **一个进程,同一时刻,只有一个活动事务。**

本文就做三件事:用源码把这条铁律的每一处证据钉死(第 1 节);说清子事务这套最接近自治的构造差在哪、PL/pgSQL 的 EXCEPTION 块又怎么用它(第 2 节);回答为什么自治事务只建议在 backend 会话里用 dblink 做,不建议在 bg worker 里做(第 4、5、6 节)。

**这篇钉死的判断**:自治事务要求「外层事务还活着的同时,第二个事务独立提交」,而 PostgreSQL 进程里每一套事务身份——PGPROC、状态栈、ResourceOwner——都只有一个槽位。同进程放不下第二个事务,一切可行实现都等价于「借一个新进程」。

**读它的前提**:你读过事务生命周期那篇(知道 `TransState`/`TBlockState` 两台状态机),知道 MVCC 的快照规则,知道行锁加在哪;不需要 Oracle 经验。读完你能拿到:三种事务形态的对照表、EXCEPTION 块与子事务栈的对应关系、一套能跑的 dblink 模板(含四个真实坑)、「backend 还是 bg worker」的判定链。

---

## 1. 差别的根源:事务的「身家」在一个进程里只有一套

先不谈自治事务,谈谈 PostgreSQL 给一个事务配了哪些家当。看三处全局变量,它们合起来就是「一个进程当前事务」的全部身份。第一处,事务状态栈的栈底和当前指针。`src/backend/access/transam/xact.c:TopTransactionStateData`:

```c
/* src/backend/access/transam/xact.c:248-261 */
static TransactionStateData TopTransactionStateData = {
	.state = TRANS_DEFAULT,
	.blockState = TBLOCK_DEFAULT,
	.topXidLogged = false,
};
/*
 * unreportedXids holds XIDs of all subtransactions that have not yet been
 * reported in an XLOG_XACT_ASSIGNMENT record.
 */
static int	nUnreportedXids;
static TransactionId unreportedXids[PGPROC_MAX_CACHED_SUBXIDS];
static TransactionState CurrentTransactionState = &TopTransactionStateData;
```

`CurrentTransactionState` 是一个单指针:不在事务里指向栈底,在顶层事务里指向栈底,在子事务里指向压栈后的当前层。无论多少层,同一时刻这个指针只有一个值,它就是「这个进程现在是谁」的答案;事务生命周期那篇讲的 `TransState`/`TBlockState` 两台状态机,就住在这个指针指向的结构里。

第二处,资源所有者。buffer 的 pin、锁、文件描述符、内存,这些「用完要还」的东西全部记在 ResourceOwner 名下,提交时统一释放;而记账的主体本身也是全局单例,`src/include/utils/resowner.h:CurrentResourceOwner`:

```c
/* src/include/utils/resowner.h:33-36 */
extern PGDLLIMPORT ResourceOwner CurrentResourceOwner;
extern PGDLLIMPORT ResourceOwner CurTransactionResourceOwner;
extern PGDLLIMPORT ResourceOwner TopTransactionResourceOwner;
extern PGDLLIMPORT ResourceOwner AuxProcessResourceOwner;
```

第三处最关键:进程身份。每个服务进程在共享内存里有一把 `PGPROC`,事务的 XID 就登记在这把 PGPROC 上,`src/include/storage/proc.h:xid`:

```c
/* src/include/storage/proc.h:187-190 */
	TransactionId xid;			/* id of top-level transaction currently being
								 * executed by this proc, if running and XID
								 * is assigned; else InvalidTransactionId.
								 * mirrored in ProcGlobal->xids[pgxactoff] */
```

注释值得逐词读:「id of top-level transaction currently being executed by this proc」。一把 PGPROC 只有一个顶层 XID 槽位,镜像进 `ProcGlobal->xids[]` 全局数组;所有其他 backend 算快照(`GetSnapshotData`)遍历的就是它,谁的 XID 在里面,谁就对全集群「正在运行」。

一个进程把自己的 XID 写进去,只发生在顶层事务分配 XID 的那一刻,`src/backend/access/transam/varsup.c:GetNewTransactionId`:

```c
/* src/backend/access/transam/varsup.c:250-261 */
	if (!isSubXact)
	{
		Assert(ProcGlobal->subxidStates[MyProc->pgxactoff].count == 0);
		Assert(!ProcGlobal->subxidStates[MyProc->pgxactoff].overflowed);
		Assert(MyProc->subxidStatus.count == 0);
		Assert(!MyProc->subxidStatus.overflowed);
		/* LWLockRelease acts as barrier */
		MyProc->xid = xid;
		ProcGlobal->xids[MyProc->pgxactoff] = xid;
	}
	else
```

注意 `if (!isSubXact)`:只有顶层事务才占用这唯一的 XID 槽位,子事务走 `else` 分支,塞进另一个有容量上限(`PGPROC_MAX_CACHED_SUBXIDS`)的子事务缓存里。

这三样东西决定了自治事务在 PostgreSQL 里的处境。自治事务要求:外层事务继续存活的前提下,第二个事务拿到自己的 XID、自己记账、自己提交、自己的提交对外立即可见。对照上面三处,每一样都缺槽位:

- 第二个事务要有一个顶层 XID → 需要 `PGPROC` 再腾一个 `xid` 槽位,没有;
- 第二个事务要独立记账 → 需要第二副 `CurrentResourceOwner`,没有;
- 第二个事务要独立的状态机 → 需要 `CurrentTransactionState` 指向另一棵栈,也没有。

一个进程把这三样全部占死。**同进程并行第二个顶层事务,在 PostgreSQL 的数据结构上放不下**——这就是铁律的源码形态。

### 1.1 事务开张时,这套身份是一次整套发的

`StartTransaction`(每次新事务的第一站,`StartTransaction()`)把这副身份整套重发一遍。资源管理部分最先初始化,`src/backend/access/transam/xact.c:StartTransaction`:

```c
/* src/backend/access/transam/xact.c:2167-2171 */
	/*
	 * must initialize resource-management stuff first
	 */
	AtStart_Memory();
	AtStart_ResourceOwner();
```

内存上下文(`TopTransactionContext` 等)和 ResourceOwner 全部新建;随后把虚拟 XID 插进本进程的锁表、登记进 `MyProc`;最后初始化 GUC、缓存回调、AFTER 触发器账本,`src/backend/access/transam/xact.c:StartTransaction`:

```c
/* src/backend/access/transam/xact.c:2217-2222 */
	/*
	 * initialize other subsystems for new transaction
	 */
	AtStart_GUC();
	AtStart_Cache();
	AfterTriggerBeginXact();
```

这是一次整套的交接:状态机、内存、资源记账、进程身份、GUC 环境,五样一起换,不存在「只换其中两样」的事务切换。任何想在同一进程里造自治事务的尝试,都必须回答:外层这五样怎么原样冻住、内层提交后怎么原样解冻?每一样里都有挂在共享内存上的状态——XID 在 ProcArray、锁在 LOCK 表——不是存个指针就能完成的操作。

---

## 2. 子事务:最接近自治的构造,和它差在哪

PostgreSQL 有一种「事务里套事务」的现成构造——子事务,`SAVEPOINT` 的底层实现。它和自治事务长得很像:有自己的 XID、有自己的 ResourceOwner、可以单独回滚。但它在最关键的一点上和自治事务相反:**提交命运仍系于父事务**。

子事务开张分两步。第一步,压栈:`PushTransaction`(`src/backend/access/transam/xact.c:PushTransaction`)在 `TopTransactionContext` 里分配一个新栈帧,填好父子关系,最后把单指针拨过去:

```c
/* src/backend/access/transam/xact.c:5466-5473 */
	s->fullTransactionId = InvalidFullTransactionId;	/* until assigned */
	s->subTransactionId = currentSubTransactionId;
	s->parent = p;
	s->nestingLevel = p->nestingLevel + 1;
	s->gucNestLevel = NewGUCNestLevel();
	s->savepointLevel = p->savepointLevel;
	s->state = TRANS_DEFAULT;
	s->blockState = TBLOCK_SUBBEGIN;
```

栈帧建好后,`PushTransaction` 的最后一行把单指针拨向新帧(`CurrentTransactionState = s`,`PushTransaction()`);新帧此刻还没有 XID,要等第二步——分配 XID 并登记父子关系,`src/backend/access/transam/xact.c:PushTransaction`:

```c
/* src/backend/access/transam/xact.c:702-713 */
	 * NB: we must make the subtrans entry BEFORE the Xid appears anywhere in
	 * shared storage other than PGPROC; because if there's no room for it in
	 * PGPROC, the subtrans entry is needed to ensure that other backends see
	 * the Xid as "running".  See GetNewTransactionId.
	 */
	s->fullTransactionId = GetNewTransactionId(isSubXact);
	if (!isSubXact)
		XactTopFullTransactionId = s->fullTransactionId;
	if (isSubXact)
		SubTransSetParent(XidFromFullTransactionId(s->fullTransactionId),
						  XidFromFullTransactionId(s->parent->fullTransactionId));
```

`SubTransSetParent`(`src/backend/access/transam/subtrans.c:SubTransSetParent`)把父子关系写进 pg_subtrans SLRU。**子事务从建立起,父子关系就登记在册了**。

压栈、弹栈、出错回退三条路画在一起,就是子事务栈的全貌:

```mermaid
flowchart TB
    A["顶层事务 TBLOCK_INPROGRESS"] -->|"SAVEPOINT 或<br/>BeginInternalSubTransaction"| B["PushTransaction 压栈"]
    B --> C["TBLOCK_SUBINPROGRESS,指针指向子帧"]
    C -->|"RELEASE"| D["CommitSubTransaction<br/>锁移交父帧,CLOG 不写"]
    C -->|"块内出错"| E["RollbackAndReleaseCurrentSubTransaction<br/>回滚并弹栈"]
    D -->|"PopTransaction 弹栈"| A
    E -->|"弹栈,指针回到父帧"| A
```

然后是全文最关键的一段注释。子事务 `RELEASE` 之后,`CommitSubTransaction`(`CommitSubTransaction()`)执行「提交」,但它的「提交」是这样的,`src/backend/access/transam/xact.c:CommitSubTransaction`:

```c
/* src/backend/access/transam/xact.c:5158-5162 */
	/*
	 * Prior to 8.4 we marked subcommit in clog at this point.  We now only
	 * perform that step, if required, as part of the atomic update of the
	 * whole transaction tree at top level commit or abort.
	 */
```

翻译过来:子事务的「提交」不写 CLOG。8.4 以前还写,后来改了——父事务随时可能回滚,回滚时子事务必须一起变脏;如果子提交时就把状态钉进 CLOG,父回滚就得回头改状态。

所以真正的状态落盘被推迟到顶层事务提交或中止的那一刻。落盘的形状是整棵事务树(顶 XID 加全部子 XID)一次性原子写入,函数是 `TransactionIdSetTreeStatus`(`clog.c:TransactionIdSetTreeStatus`),顶层提交路径的调用点在 `xact.c:RecordTransactionCommit`。

子事务收尾时对锁的处理更能说明问题,`src/backend/access/transam/xact.c:CommitSubTransaction`:

```c
/* src/backend/access/transam/xact.c:5193-5203 */
		XactLockTableDelete(XidFromFullTransactionId(s->fullTransactionId));
	/*
	 * Other locks should get transferred to their parent resource owner.
	 */
	ResourceOwnerRelease(s->curTransactionOwner,
						 RESOURCE_RELEASE_LOCKS,
						 true, false);
	ResourceOwnerRelease(s->curTransactionOwner,
						 RESOURCE_RELEASE_AFTER_LOCKS,
						 true, false);
```

子事务自己只释放一样东西:它的 XID 锁。其余全部锁移交给父事务的 ResourceOwner——注意是移交,不是释放。子事务拿的锁从此挂在父事务名下:父提交它们才真正释放,父回滚它们随父一起放掉。这就是子事务和自治事务的分水岭:

|  | 子事务 | 自治事务 |
| --- | --- | --- |
| 有没有自己的 XID | 有(通过 `GetNewTransactionId`) | 有 |
| XID 写进哪 | PGPROC 的子事务缓存 + pg_subtrans 父子关系表 | 独立进程的 PGPROC 顶层槽位 |
| 「提交」写不写 CLOG | 不写,状态随顶层事务整树原子落 | 写,标准 `CommitTransaction` 全流程 |
| 拿到的锁归谁 | 移交给父事务的 ResourceOwner | 归自己进程,自己提交时自己放 |
| 父回滚,它怎么样 | 一起滚 | 不受影响 |
| 它回滚,父怎么样 | 不受影响(`ROLLBACK TO`) | 不受影响 |

自治事务的定义就是右边一列。左边一列是 PostgreSQL 已经做到的极限:**子事务有独立的 XID,却没有独立的提交**。

### 2.1 为什么子事务永远不会「自己等自己」

还有一个隐蔽但致命的差别。子事务和父事务共用同一把 PGPROC,它们的锁全部登记在同一个进程名下;而锁表判断「我要的锁是否已被人持有」时第一步就是查自己,`src/backend/storage/lmgr/lock.c:LockAcquireExtended`:

```c
/* src/backend/storage/lmgr/lock.c:933-944 */
	/*
	 * If we already hold the lock, we can just increase the count locally.
	 *
	 * If lockCleared is already set, caller need not worry about absorbing
	 * sinval messages related to the lock's object.
	 */
	if (locallock->nLocks > 0)
	{
		GrantLockLocal(locallock, owner);
		if (locallock->lockCleared)
			return LOCKACQUIRE_ALREADY_CLEAR;
		else
```

同一个进程再申请自己已持有的锁,不进等待队列,计数加一就返回——**一个进程在锁表里永远不和自己冲突**,子事务天然不会卡死在父事务持有的锁上。

自治事务没有这个豁免。它是另一个进程、另一把 PGPROC,锁表把父子当两个独立会话。父事务持有某行的行锁,自治事务去更新同一行,它照常进入等待队列。

等锁超过 `deadlock_timeout`(默认 1000 毫秒,`guc_tables.c:ConfigureNamesInt`)后,`DeadLockCheck`(`src/backend/storage/lmgr/proc.c:CheckDeadLock`)抓出「父持锁 → 子等待 → 父等子」这条环,报 `deadlock detected` 踢掉一个事务。这一坑到 4.3 节展开。

顺带把这件事说透:假如有人硬要在同一进程里塞第二个事务,连「死锁」都轮不上。它去拿父事务持有的任何锁,`lock.c` 都会答「你已经持有了」,直接放行——内层事务越过外层事务的锁,隔离性当场破产。这条也从反面解释了为什么自治事务必须是两个进程:不是不想,是单进程的锁语义根本表达不了「两个互斥的事务」。

### 2.2 PL/pgSQL 的 EXCEPTION 块:这套栈最重的用户

子事务不只是给 `SAVEPOINT` 用的。PL/pgSQL 的 `BEGIN...EXCEPTION` 块——第 0 节那个审计函数体的错误骨架——就是拿子事务实现的。

`exec_stmt_block` 遇到带 `EXCEPTION` 子句的块,先把外层的内存上下文和 ResourceOwner 存起来,然后压一个子事务,`src/pl/plpgsql/src/pl_exec.c:exec_stmt_block`:

```c
/* src/pl/plpgsql/src/pl_exec.c:1788-1792 */
		stmt_mcontext = get_stmt_mcontext(estate);
		BeginInternalSubTransaction(NULL);
		/* Want to run statements inside function's memory context */
		MemoryContextSwitchTo(oldcontext);
```

这里用的不是 `DefineSavepoint`,是 `BeginInternalSubTransaction`(`xact.c:BeginInternalSubTransaction`)。它和 `SAVEPOINT` 走同一个 `PushTransaction`,但允许在 `TBLOCK_STARTED` 这种没进 BEGIN 块的状态下开子事务。

它还自己补齐 `CommitTransactionCommand`/`StartTransactionCommand` 的配对(`src/backend/access/transam/xact.c:BeginInternalSubTransaction`),这两点函数头注释写得很直白(`src/backend/access/transam/xact.c`)。

块体正常跑完,提交内层子事务、回到外层的上下文(`ReleaseCurrentSubTransaction`,`src/pl/plpgsql/src/pl_exec.c:exec_stmt_block`),外层拿回原来的内存上下文与 ResourceOwner。

块体内任何一条语句 `ereport(ERROR)`,longjmp 会跳进 `PG_CATCH`:先把错误数据抄进自己的内存上下文,再回滚并弹出内层子事务,`src/pl/plpgsql/src/pl_exec.c:exec_stmt_block`:

```c
/* src/pl/plpgsql/src/pl_exec.c:1842-1855 */
		PG_CATCH();
		{
			ErrorData  *edata;
			ListCell   *e;
			estate->err_text = gettext_noop("during exception cleanup");
			/* Save error info in our stmt_mcontext */
			MemoryContextSwitchTo(stmt_mcontext);
			edata = CopyErrorData();
			FlushErrorState();
			/* Abort the inner transaction */
			RollbackAndReleaseCurrentSubTransaction();
```

回滚用的是 `RollbackAndReleaseCurrentSubTransaction`（`src/backend/access/transam/xact.c:RollbackAndReleaseCurrentSubTransaction`），它一次做完：`AbortSubTransaction` → `CleanupSubTransaction` → 弹栈还指针。

收拾完残局才轮到 handler 匹配:逐个比 `exception_matches_conditions`,命中就把 `SQLSTATE`/`SQLERRM` 两个变量赋值,然后执行 handler 里的语句(`src/pl/plpgsql/src/pl_exec.c:exec_stmt_block`)。

一个都不命中,原错误经 `ReThrowError`(`src/pl/plpgsql/src/pl_exec.c:exec_stmt_block`)往外抛,交给上一层——可能是外层异常块,可能是 5.1 节的主循环恢复点。整段生命周期画成时序:

```mermaid
sequenceDiagram
    participant BL as exec_stmt_block
    participant ST as 子事务栈
    participant BD as 块体语句
    BL->>ST: BeginInternalSubTransaction 压栈
    BL->>BD: exec_stmts 跑块体
    BD-->>BL: ereport(ERROR) longjmp 进 PG_CATCH
    BL->>ST: RollbackAndReleaseCurrentSubTransaction<br/>块体写入全部回滚
    BL->>BL: 逐个比 exception_matches_conditions<br/>命中:赋 SQLSTATE/SQLERRM,跑 handler
    BL->>BL: 全不命中:ReThrowError 往外抛
```

这张图解释了第 0 节的一个细节:审计触发器里写 `BEGIN...EXCEPTION WHEN OTHERS`,子事务回滚的只是异常块内部的写入,外层业务事务照旧。它同样解释了第 3 节的一个限制:异常块里写 `COMMIT` 会被拒绝,「异常块承诺回滚」和「顶层事务就此了结」不能同时成立。

---

## 3. 普通/子/自治之外,还有两种「看起来像」的东西

给出现有实现之前,先把两个容易混淆的机制排除掉,它们都不满足自治事务的定义。

**一是过程里的 COMMIT。** PostgreSQL 11 起,`CALL` 执行的过程可以在函数体里写 `COMMIT`/`ROLLBACK`。看起来「事务里提交了一部分」,实际是把当前事务整个了结再开一个新事务——提交点之前的一切全部落地,不存在「外层继续、内层独立」的并行。

这条路径由 SPI 的 nonatomic 上下文承载,`src/backend/executor/spi.c:_SPI_execute_plan`:

```c
/* src/backend/executor/spi.c:2434-2441 */
	/*
	 * We allow nonatomic behavior only if options->allow_nonatomic is set
	 * *and* the SPI_OPT_NONATOMIC flag was given when connecting and we are
	 * not inside a subtransaction.  The latter two tests match whether
	 * _SPI_commit() would allow a commit; see there for more commentary.
	 */
	allow_nonatomic = options->allow_nonatomic &&
		!_SPI_current->atomic && !IsSubTransaction();
```

而它「提交」的实现是,`src/backend/executor/spi.c:_SPI_commit`:

```c
/* src/backend/executor/spi.c:281-285 */
		/* Do the deed */
		CommitTransactionCommand();
		/* Immediately start a new transaction */
		StartTransactionCommand();
```

`CommitTransactionCommand` + `StartTransactionCommand`:先了结当前,再开下一个,标准的会话内顺序事务。

顺带注意 `_SPI_execute_plan` 注释里的另一个约束——nonatomic 提交不允许发生在子事务里(`!IsSubTransaction()`),检查在 `_SPI_commit()`。原因注释写得很直白:架在 SPI 上的 PL 拿子事务实现异常块,在异常块里了结顶层事务会击穿异常块的回滚承诺,`src/backend/executor/spi.c:_SPI_commit`。

**二是序列号。** `nextval()` 的递增在事务回滚后不恢复——很多人拿它当「PG 有准自治事务」的证据。但序列只是不做 undo:没有独立提交语义,没有独立 XID,也不能在回滚后保留你写的行。排除完,真正可行的路只剩一条,下一节。

---

## 4. PG 今天的自治事务:借一个进程

既然同进程放不下第二个事务,唯一的活路是让第二个事务活在另一个进程里。社区给出的所有可用方案——dblink、pg_background、各种 fork 的内核补丁——殊途同归,都是这一句的不同写法。本节拆官方 contrib 里就有的 dblink 方案:不碰内核,生产可用。

### 4.1 一条自治写操作的完整链路

dblink 的模型:调用方(你的 backend)通过 libpq 再连回本库一次,postmaster 为这条连接 fork 一个新的 backend,SQL 在新 backend 里跑。新 backend 有自己全套的 `StartTransaction`/`CommitTransaction`/`AbortTransaction`,有自己独立的 PGPROC 和 XID,自己提交。

先拿连接。`dblink_connect`(`dblink_connect()`)先校验连接串,再走 libpq 建连,失败就地报 ERROR,`contrib/dblink/dblink.c:dblink_connect`:

```c
/* contrib/dblink/dblink.c:396-404 */
	libpqsrv_check_proxy_conninfo(connstr);
	/* OK to make connection */
	conn = libpqsrv_connect(connstr, dblink_we_connect);
	if (PQstatus(conn) == CONNECTION_BAD)
	{
		msg = pchomp(PQerrorMessage(conn));
		libpqsrv_disconnect(conn);
```

`libpqsrv_connect`(`src/include/libpq/libpq-be-fe-helpers.h:libpqsrv_connect`)内部是 `PQconnectStart`:一条真实的客户端连接,走到 postmaster,换来一个真实的新 backend。

然后 `dblink_exec`(`contrib/dblink/dblink.c:dblink_exec`)把 SQL 文本发过去——`libpqsrv_exec`(`src/include/libpq/libpq-be-fe-helpers.h:libpqsrv_exec`)内部是 `PQexec`。

新 backend 收到后走标准的 `exec_simple_query`:单条语句自动包在 `TBLOCK_STARTED` 状态的事务里,语句结束即提交(事务生命周期那篇讲过这条自动包装路径)。

也可以 `dblink_send_query`(`dblink_send_query()`)异步发,`contrib/dblink/dblink.c:dblink_send_query`:

```c
/* contrib/dblink/dblink.c:779-782 */
	/* async query send */
	retval = PQsendQuery(conn, sql);
	if (retval != 1)
		elog(NOTICE, "could not send query: %s", pchomp(PQerrorMessage(conn)));
```

异步版的时序对自治场景很关键:send 完先回调用方,结果以后再取(`dblink_get_result`,`contrib/dblink/dblink.c:dblink_get_result`)。调用方的外层事务完全不用等新 backend 落盘,「审计先记上、业务慢慢跑」就是这么做的。

### 4.2 开箱模板:滚不掉的审计

把第 0 节那个例子用 dblink 重做一遍。先建一条回环的 Foreign Server(dblink 支持用 FDW 定义复用连接串):

```sql
CREATE EXTENSION dblink;

CREATE SERVER loopback FOREIGN DATA WRAPPER postgres_fdw
    OPTIONS (dbname 'mydb', port '5432');
CREATE USER MAPPING FOR PUBLIC SERVER loopback
    OPTIONS (user 'auditor', password '***');
```

触发器函数改成走自治会话:

```sql
CREATE OR REPLACE FUNCTION audit_transfer() RETURNS trigger AS $$
BEGIN
    PERFORM dblink('loopback', format(
        'INSERT INTO audit_log (op, account_id, amount, at_time)
         VALUES (%L, %s, %s, %L)',
         'UPDATE', NEW.id, NEW.balance, now()));
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
```

现在再跑第 0 节的场景:`BEGIN; UPDATE ...; ROLLBACK;` 之后,`audit_log` 里有那条记录。它是在另一个 backend 里提交的,CLOG 里写的是自己的状态,外层回滚碰不到它。

两个进程的事务边界画出来是这样:

```mermaid
flowchart LR
    subgraph P1["进程一:调用方 backend"]
        A["BEGIN + UPDATE account<br/>外层事务拿住业务行锁"] --> B["dblink('loopback', sql)<br/>libpq 回环"]
    end
    subgraph P2["进程二:dblink 新 backend"]
        D["单语句自动包事务"] --> E["INSERT audit_log<br/>自己的 XID 自己的锁"]
        E --> F["CommitTransaction<br/>CLOG 写 COMMITTED"]
    end
    B -->|"postmaster fork"| D
    A -.->|"此后 ROLLBACK"| G["外层回滚,审计记录还在"]
    F -.->|"先落盘的提交不回滚"| G
```

### 4.3 四个真实的坑

这段模板能用,但直接上生产会踩四个坑,一个个说。

**坑一:和父事务互相死锁。** 机制在 2.1 节:自治会话是新 PGPROC。最常见的事故是审计表和业务表存在外键或触发链,自治 INSERT 被迫去等父事务持有的锁;反过来父事务又在等 dblink 返回(同步模式下父事务就阻塞在 `dblink_exec` 上)。环成了,`deadlock_timeout` 之后死锁检测器动手。

缓解有两条纪律:自治会话里只碰父事务没碰过的表;dblink 侧永远设超时——连接串带 `connect_timeout`,SQL 侧在自治会话里 `SET LOCAL statement_timeout`(不影响调用方)。

**坑二:同步调用把外层挂起。** `dblink_exec` 是同步的:外层事务阻塞着等新 backend 完事才回来,期间外层持有的一切锁继续持有,长事务的恶果一样不少。不需要回值的场景用 `dblink_send_query` 加 `dblink_get_result`,或者接受同步、但把它放在事务的最后一步。

**坑三:临时表和会话状态不属于你。** 临时 schema 挂在进程上(`MyProc->tempNamespaceId`,`src/backend/catalog/namespace.c:InitTempTableNamespace`)。自治会话是另一个进程,它的临时表、会话级 GUC、游标、`SET` 过的 search_path 全是它自己的,调用方看不见也用不着。

想在自治会话里写临时表再回来读,读不到——那不是 bug,是「独立会话」定义的一部分。

**坑四:连接是付费的。** 每次匿名 `dblink('connstr', ...)` 建一条新连接,fork 一个新 backend,这笔开销摊在一个每行都触发的审计触发器上,完全不可接受。纪律:用命名连接(`dblink_connect('audit_conn', 'loopback')` 一次,后续 `dblink_exec('audit_conn', ...)` 复用)。

且心里要有数——进程名额是同一个总数,`src/backend/utils/init/postinit.c:InitializeMaxBackends`:

```c
/* src/backend/utils/init/postinit.c:560-561 */
	MaxBackends = MaxConnections + autovacuum_worker_slots +
		max_worker_processes + max_wal_senders + NUM_SPECIAL_WORKER_PROCS;
```

自治会话从 `MaxConnections` 里扣一个名额,调用方自己占的当然也算。高并发加每事务一条自治会话的模型,把连接预算乘了个系数,容量规划时必须算进去。

---

## 5. 为什么只建议在 backend 进程里做

到这里为止,「借进程」对谁都成立——backend 可以借,bg worker 理论上也能借。从这一节开始,两条路彻底分岔。先看 backend 的独特之处:它有会话,而且它的会话不会因为一次错误就终结。

### 5.1 backend 的错误模型:错了,断事务,不断会话

自治事务是一个预期会失败的构造。审计表满了、权限不够、唯一键冲突、被死锁检测器选中——这些都不是「异常」,是这个机制设计里的日常。关键在于失败之后调用方还剩什么。

backend 的主循环 `PostgresMain`(`PostgresMain()`)里埋着一个恢复点,`sigsetjmp` 在 `src/backend/tcop/postgres.c:PostgresMain`,任何 `ereport(ERROR)` 都会被送到这里。看它怎么收拾残局:

```c
/* src/backend/tcop/postgres.c:4454-4460 */
		/*
		 * Abort the current transaction in order to recover.
		 */
		AbortCurrentTransaction();
		if (am_walsender)
			WalSndErrorCleanup();
```

收拾完还把错误状态机清干净,`src/backend/tcop/postgres.c:PostgresMain`:

```c
/* src/backend/tcop/postgres.c:4479-4484 */
		/*
		 * Now return to normal top-level context and clear ErrorContext for
		 * next time.
		 */
		MemoryContextSwitchTo(MessageContext);
		FlushErrorState();
```

然后回到主循环继续读下一条命令。错误杀掉的只是事务,会话活着,客户端收到了完整的错误报告,可以决定重试、绕道或者放弃。

PL/pgSQL 的 `BEGIN...EXCEPTION` 块(2.2 节拆过,底层是子事务)就建立在这套恢复能力上:自治调用失败、捕获、降级写本地表、继续跑业务,在 backend 里这是一个完整可编程的失败处理链。

对自治事务而言这意味着:失败的自治调用(死锁被踢、超时、约束冲突)表现为一个可捕获的 ERROR,调用方接住,外层事务毫发无伤。这是自治事务得以被日常使用的全部前提。

### 5.2 backend 的取消设施:自治会话可以被单独干预

自治会话既然是一条真连接,它就是 `pg_stat_activity` 里可见的普通 backend,于是整套会话级管理设施全部可用:`pg_cancel_backend(pid)` 单独取消它,`pg_terminate_backend(pid)` 单独杀掉它,对它设 `statement_timeout`。

看它的 `wait_event_type` 判断是不是又卡在锁上。自治事务出了毛病,诊断和干预的界面都是现成的。

---

## 6. 为什么不建议在 bg worker 里做

bg worker 也是一个进程,也能装 `BGWORKER_BACKEND_DATABASE_CONNECTION` 旗标连上数据库、跑 SPI——autovacuum 和逻辑复制 apply worker 都是这么活的。「bg worker 能跑事务」是真的,所以「为什么不建议跑自治事务」需要说得非常具体。四条理由,按致命程度排。

### 6.1 第一条:错误模型相反——ERROR 在这里等于进程死亡

5.1 节说 backend 错了断事务不断会话。bg worker 的入口 `BackgroundWorkerMain` 里同样有一个 `sigsetjmp` 恢复点(`src/backend/postmaster/bgworker.c:BackgroundWorkerMain`)。

但它对自己错误结局的描述只有一句话:clean up, report the error, and go away。`src/backend/postmaster/bgworker.c:BackgroundWorkerMain`:

```c
/* src/backend/postmaster/bgworker.c:800-811 */
		/* Report the error to the parallel leader and the server log */
		EmitErrorReport();
		/*
		 * Do we need more cleanup here?  For shmem-connected bgworkers, we
		 * will call InitProcess below, which will install ProcKill as exit
		 * callback.  That will take care of releasing locks, etc.
		 */
		/* and go away */
		proc_exit(1);
	}
```

逐句读:`EmitErrorReport()` 把错误写到日志和 leader;然后 `proc_exit(1)`——**进程退场**。没有 `AbortCurrentTransaction` 然后继续,没有恢复循环,worker 的一次 ERROR 就是它的死。

死掉之后 postmaster 按注册时的策略重启它:重启时序由 `bgw_restart_time` 控制,没有 never-restart 旗标的 worker 在崩溃后立即重启,`src/backend/postmaster/bgworker.c`:

```c
/* src/backend/postmaster/bgworker.c:568-576 */
/*
 * Reset background worker crash state.
 *
 * We assume that, after a crash-and-restart cycle, background workers without
 * the never-restart flag should be restarted immediately, instead of waiting
 * for bgw_restart_time to elapse.  On the other hand, workers with that flag
 * should be forgotten immediately, since we won't ever restart them.
 *
 * This function should only be called from the postmaster.
```

重启之后,自治事务按设计会以一定频率失败。在 backend 里,失败率 5% 意味着 5% 的调用走异常分支,系统照常服务;在 bg worker 里,失败率 5% 意味着 5% 的 worker 生命周期以 `proc_exit(1)` 收场,重启、再失败、再重启——**自治的偶发失败被错误模型放大成崩溃循环**。这不是能力问题,是失败语义的匹配问题。

真实的 worker 代码即使再讲究,也改变不了这个终局。逻辑复制 apply worker 算是错误处理写得最严谨的 bg worker 了,它的 apply 主函数捕获错误后做的事是,`src/backend/replication/logical/worker.c:start_apply`:

```c
/* src/backend/replication/logical/worker.c:4564-4572 */
			/*
			 * Report the worker failed while applying changes. Abort the
			 * current transaction so that the stats message is sent in an
			 * idle state.
			 */
			AbortOutOfAnyTransaction();
			pgstat_report_subscription_error(MySubscription->oid, !am_tablesync_worker());
			PG_RE_THROW();
```

`AbortOutOfAnyTransaction()` 把事务收拾干净,然后 `PG_RE_THROW()` 把错误重新抛出——抛给谁?抛给 `BackgroundWorkerMain` 那个 `sigsetjmp`,于是回到 `proc_exit(1)`。讲究只是让失败报告更完整一点(订阅错误计数、统计上报),进程的死没有变,重启循环也没有变。

### 6.2 第二条:并行 worker 里,事务控制被内核直接禁止

有一类 bg worker 连「试试」的资格都没有。并行查询的 worker 的事务块状态被钉死在 `TBLOCK_PARALLEL_INPROGRESS`(`src/backend/access/transam/xact.c:TBLOCK_PARALLEL_INPROGRESS`),用户级 COMMIT 落到这个状态的处理是 FATAL,`EndTransactionBlock`:

```c
/* src/backend/access/transam/xact.c:4177-4185 */
			/*
			 * The user issued a COMMIT that somehow ran inside a parallel
			 * worker.  We can't cope with that.
			 */
		case TBLOCK_PARALLEL_INPROGRESS:
			ereport(FATAL,
					(errcode(ERRCODE_INVALID_TRANSACTION_STATE),
					 errmsg("cannot commit during a parallel operation")));
			break;
```

注意级别:**FATAL 不是 ERROR**——ERROR 还能被 `PG_CATCH` 接住,FATAL 直接终止进程。ROLLBACK 同罪,`src/backend/access/transam/xact.c:UserAbortTransactionBlock` 的 `cannot abort during a parallel operation`,同为 FATAL。

并行 worker 里唯一被允许的收场方式是 `EndParallelWorkerTransaction`(`xact.c:EndParallelWorkerTransaction`),它只在并行操作正常收尾时由 leader 侧的机制触发。换句话说,并行 worker 连「借进程」的资格都被显式剥夺了——它本身就是被借来的进程,内核不许它再造第二层。

### 6.3 第三条:没有「会话」可依赖——worker 只拿到半套设施

5 节说 backend 有不会因错误终结的会话。bg worker 的初始化路径暴露了它只拿到一半的会话设施。`BackgroundWorkerMain` 里有一段注释说明 InitPostgres 被推迟了,`src/backend/postmaster/bgworker.c:BackgroundWorkerMain`:

```c
/* src/backend/postmaster/bgworker.c:834-837 */
	 * Note that in normal processes, we would call InitPostgres here.  For a
	 * worker, however, we don't know what database to connect to, yet; so we
	 * need to wait until the user code does it via
	 * BackgroundWorkerInitializeConnection().
```

`InitPostgres` 要等 worker 代码自己调 `BackgroundWorkerInitializeConnection` 才发生;而且不连数据库的 worker 根本不调它——checkpointer、walwriter 这类辅助进程一辈子没有 `MyDatabaseId`,连 SQL 都执行不了。

信号面也分了档:数据库型 worker 装 `StatementCancelHandler`(`BackgroundWorkerMain()`),非数据库型直接忽略,`src/backend/postmaster/bgworker.c:BackgroundWorkerMain`:

```c
/* src/backend/postmaster/bgworker.c:764-772 */
	else
	{
		pqsignal(SIGINT, SIG_IGN);
		pqsignal(SIGUSR1, SIG_IGN);
		pqsignal(SIGFPE, SIG_IGN);
	}
	pqsignal(SIGTERM, bgworker_die);
	/* SIGQUIT handler was already set up by InitPostmasterChild */
	pqsignal(SIGHUP, SIG_IGN);
```

这意味着两件事。其一,「自治会话出问题、调用方接住并处理」这套 5 节里的完整失败处理链,在 worker 里没有承载物:worker 没有 Portal 栈、没有客户端协议、没有一个可以回到的「空闲等下一条命令」状态。那不是加个 try/catch 的事,是要在 worker 里重造半个 `PostgresMain`。

其二,worker 的主循环都是为单一职责手写的状态机(apply worker 的 `LogicalRepApplyLoop`、autovacuum 的表循环)。同步 dblink 调用会把主循环阻塞在 socket 上——apply worker 卡住就不发 feedback,walsender 侧的保活全停。

而异步 dblink 又要求主循环去泵 libpq 事件,等于把另一套事件循环嵌进状态机。两条路都是把另一套职责压进这个单一职责的循环。

### 6.4 第四条:就算全忍了,账还是不划算

退一步,假设某个 worker 全部接受了 6.1-6.3:加 `PG_CATCH` 兜错误、避开并行、只碰没锁的表、容忍阻塞。剩下的还是一笔算不平的账:每个自治调用一条 libpq 连接、一个新 backend,从 `MaxConnections` 里扣。

走 pg_background 式的动态 worker,占的是 `max_worker_processes` 槽位,而 `src/backend/utils/init/postinit.c:InitializeMaxBackends` 的算式里这一项也只此一份。N 个 worker 乘每次过账一条自治会话,进程名额直接乘系数,而换来的一切(独立提交)用下一节的模式几乎都能免费拿到。

### 6.5 bg worker 想要「独立提交」?有正路,autovacuum 走给你看

反驳到这里,把正路给出来。bg worker 真正需要的东西,绝大多数时候不是自治事务,而是**顺序的多个顶层事务**——干完一件,提交,放下全部上下文,开下一件。autovacuum 的表循环就是这么干的,`src/backend/postmaster/autovacuum.c:do_autovacuum`:

```c
/* src/backend/postmaster/autovacuum.c:2251-2257 */
		/*
		 * To commit the deletion, end current transaction and start a new
		 * one.  Note this also releases the locks we took.
		 */
		PopActiveSnapshot();
		CommitTransactionCommand();
		StartTransactionCommand();
```

注意这条注释的后半句:「this also releases the locks we took」——顺序事务换来了自治事务最想要的东西(这批改动落地、不再受后续失败影响),同时把上一段事务的锁全部放掉,没有为此付出第二个进程、第二份连接、一套跨进程协调。

它唯一的「牺牲」是:提交之后,外层的执行状态(游标、快照、已 pin 的 buffer)不再跨提交延续——而这个延续,恰恰只有 backend 的会话模型才提供,也恰恰是自治事务在 worker 里给不了的东西。

判据由此变得非常干净:

- worker 里要的是「前一段工作落地、不受后段失败牵连」→ 顺序事务,autovacuum 模式;
- worker 里真的要「外层活着的同时内层独立提交」→ 说明这件事需要一个会话,它不该是 worker,该是一条客户端连接,或者把这件事派回 backend 侧做。

---

## 7. 取舍:为什么内核不直接做,以及别的路为什么没走通

**内核补丁路线。** 上游社区先后有过几轮自治事务补丁,思路都是同一进程内的状态切换:压住外层的 `TransactionState`/ResourceOwner/快照,给内层一套新的。

对照第 1 节的三处槽位,这条路每一站都要回答「共享态怎么办」:内层的 XID 没有第二个 PGPROC 槽位可写;锁表里两个事务共享同一把 PROCLOCK,拿锁即越权(2.1 节);外层快照已经带进了执行器,内层一提交,外层的可见性契约就得重新定义。

这些不是工程难度,是语义分裂——「提交」这个词在单进程两套事务下不再有唯一含义。补丁一轮轮没进上游,根子在这。

**pg_background 路线。** Robert Haas 的 pg_background 扩展证明了 bg worker 可以执行 SQL:注册一个动态 worker、连库、把命令文本塞给它、收结果。看起来是「bg worker 跑自治事务」的正面案例,细看恰恰是反证:它把那个 worker 造成了一个 mini-backend——自己的连接语义、自己的事务边界、命令与结果走队列往返。

绕了一圈,还是「借一个进程」,而且借的还是 6.1 节那种一错即死的进程形态,失败模型比 dblink 的会话链路更糙。它能工作,但它不是「在 bg worker 里做自治事务」,是「用 bg worker 临时扮演 backend」。

**为什么官方答案停在 dblink。** dblink 方案的一切语义都建立在现成的会话边界上:XID、锁、CLOG、可见性、取消、超时,每一样都不需要发明新含义。代价是每笔自治一跳网络回环,加一次文本协议的类型转换(timestamp/numeric 走字符串)。

官方扩展(`contrib/dblink`)自带、不碰内核、失败模型与 backend 完全兼容——在「没有原生特性」的约束下,这是语义最干净的一档。真要无跳变、强类型的自治事务,答案不在 PG 的扩展生态里,在 Oracle——或者等上游哪天把语义难题解开。

顺带把最后两个易混项钉掉。**逻辑复制 apply worker** 看起来「替别人提交事务」,但它提交的是自己的 apply 事务,一个订阅一个 worker,事务之间是顺序关系,不是自治。

**两阶段提交的 PREPARE** 看起来「事务脱离会话存在」,但它是外层会话的事务被暂存,预备者的进程可以死,事务由全局的 prepared-xact 机制接管——那是「事务比进程活得久」,不是「一个进程两个事务」。

---

## 8. 实践清单

**业务侧:什么时候用、怎么用不踩坑**

- 需求先过一遍筛:要的是「回滚也留痕」(审计、计费流水、发件记录)→ 自治事务;要的是「一批工作分多次落地」→ 顺序事务加应用侧编排;要的是「跨会话可见的进度标记」→ advisory lock 或独立的进度表,根本不用碰事务边界。
- 用 dblink:命名连接 + 回环 Foreign Server,一次建好处处复用;连接串带 `connect_timeout`,自治 SQL 前先 `SET statement_timeout`。
- 自治会话里只碰父事务**没有锁过**的表;审计表别挂外键指向业务表。
- 调用侧永远包 `BEGIN...EXCEPTION WHEN OTHERS`,失败降级(比如写本地待补表),别让自治失败牵连业务事务。

**内核侧:什么时候轮到 bg worker、什么时候轮到 backend**

- worker 里要独立提交 → 顺序事务(`CommitTransactionCommand` + `StartTransactionCommand`),参照 autovacuum;提交即放下,不要试图跨提交延续执行状态。
- worker 里发现「必须外层活着内层独立提交」→ 这个需求不属于 worker,把它移回 backend 侧(或改成一条独立连接的任务)。
- worker 的主循环不要放同步阻塞的外呼(dblink 同步调用、长事务的 libpq 往返);真要外呼,主循环得为它泵事件,先想清楚这个代价。

---

## 9. 速查表:问题 → 答案 → 源码落点

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| 为什么同进程做不了自治事务 | 事务身份只有一套:`CurrentTransactionState` 单指针、`CurrentResourceOwner` 等全局单例、PGPROC 唯一顶层 XID 槽位 | `xact.c:CurrentTransactionState`、`resowner.h:CurrentResourceOwner`、`proc.h:xid` |
| 子事务栈怎么进、怎么出 | 压栈走 `PushTransaction`(填 parent,拨单指针);RELEASE 走 `CommitSubTransaction` + `PopTransaction`;出错走 `RollbackAndReleaseCurrentSubTransaction` | `xact.c:PushTransaction`、`xact.c:CommitSubTransaction`、`xact.c:RollbackAndReleaseCurrentSubTransaction` |
| 子事务与自治差在哪 | 子事务提交不写 CLOG,状态随顶层事务整树原子落;锁移交父事务 | `CommitSubTransaction` |
| EXCEPTION 块的底层是什么 | `BeginInternalSubTransaction` 压栈,`PG_CATCH` 里 `RollbackAndReleaseCurrentSubTransaction`,全不命中 `ReThrowError` | `pl_exec.c:exec_stmt_block` |
| 同进程两个事务会怎样 | 锁表答「已持有」,内层越过外层锁,隔离性破产 | `lock.c:LockAcquireExtended` |
| 自治事务今天怎么做 | dblink 回环:libpq 连接 → postmaster fork 新 backend → 标准事务栈独立提交 | `dblink.c:dblink_connect`、`dblink.c:dblink_send_query` |
| 过程里 COMMIT 是不是自治 | 不是:先了结当前事务再开下一个,顺序事务 | `spi.c:_SPI_commit` |
| backend 为什么适合 | ERROR → `AbortCurrentTransaction` → `FlushErrorState` → 会话继续;取消/超时设施齐全 | `postgres.c:PostgresMain` |
| bg worker 为什么不适合 | ERROR → `proc_exit(1)` → postmaster 重启 → 崩溃循环;并行 worker 事务控制是 FATAL | `bgworker.c:BackgroundWorkerMain`、`xact.c:EndTransactionBlock` |
| worker 要独立提交的正路 | 顺序事务:提交即释放全部锁,开下一个事务 | `autovacuum.c:do_autovacuum` |

---

## 10. 回到标题,把判断说完整

回头看标题,那句话现在可以完整说了:自治事务要求第二个事务在外层存活时独立提交,而 PostgreSQL 的进程只有一个事务的容身之处——所以它只能借进程。借来的进程要有「错了还能接着用」的失败语义,这样的语义只有 backend 会话有;bg worker 的一错即死会把它放大成重启循环,并行 worker 更是被 FATAL 直接拒绝。**不是建议,是结构**。

理解了这条链,两篇邻居都顺下来了:子事务那套压栈/弹栈的完整状态机,在[事务生命周期](./postgresql-transaction-lifecycle/index.html)里逐状态拆过。

落地前先查第 9 节的速查表、过第 8 节的清单——「自治会话只碰父事务没碰过的表」是最贵一坑的解药。本文 2.1 节提到的死锁检测环,到[行锁：4 种锁模式与 MultiXact](./postgresql-row-lock-deep-dive/index.html)里看它落在哪一层的锁上;读完这三篇,「事务、子事务、自治事务」在 PostgreSQL 里的位置就齐了。
