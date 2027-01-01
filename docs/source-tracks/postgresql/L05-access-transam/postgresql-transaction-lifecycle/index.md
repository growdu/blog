---
description: "如果你只学过 SQL，看到事务大概是这样的："
---
# 事务：BEGIN 到 COMMIT 的双层世界

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿，结合 PostgreSQL 17 源码 | 2026-08-20 |
| growdu | 2026-12-24 复查升级至深稿基准：锚点全部重核到 REL_18_7，关键路径改逐字源码块，补全生命周期、提交时序、回滚路径三张 mermaid；纠正「BEGIN 不开事务」「CLOG 落盘不等 WAL」「距 XID 回卷 2.31 亿」三处旧说法 | 2026-12-24 |

> 本文是「MVCC 与事务」阶段「事务生命周期」分块的一篇。配套源码版本：PostgreSQL 18.7（REL_18_7，本机 `/work/ai/cwork/postgres-rel18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`），文中行号全部按这棵树核过。同阶段相关篇目：
>
> - [MVCC：一条数据的分身术](./postgresql-mvcc/index.html)——本文只回答事务本身走到哪一步；一行数据到底可不可见，判据在那篇的快照规则里
> - [锁层级：三级锁与八级锁全景](./postgresql-lock-levels/index.html)——提交与回滚的收尾都要「放资源、放锁」，那个次序在那篇按锁层级展开
> - [自治事务：一进程一事务的铁律](./postgresql-autonomous-transaction/index.html)——本文的两台状态机在那篇被推到边界：一个进程为什么同时只能有一个活动事务

如果你只学过 SQL，看到事务大概是这样的：

```sql
BEGIN;
UPDATE account SET balance = balance - 100 WHERE id = 1;
UPDATE account SET balance = balance + 100 WHERE id = 2;
COMMIT;
```

三行字，简单直接。现在把问题问具体一点：这三条命令之间，内核分别做了什么？多数人答得出「COMMIT 时写 WAL」，再往下就断了——BEGIN 自己写过任何东西吗？没有 BEGIN 的那条 UPDATE 凭什么叫事务？出错之后到 ROLLBACK 之间那段时间，系统处在什么状态？

答案都指向同一处源码：`src/backend/access/transam/xact.c`。它同时维护两台状态机——`TBlockState` 跟着客户端协议走，`TransState` 决定内核真正执行哪段代码。

**本文回答**：这两台机器怎么协作，BEGIN、COMMIT、ROLLBACK、SAVEPOINT、PREPARE TRANSACTION 各拨了哪个状态，以及提交时那几条不能换序的动作为什么必须是这个次序。

**读者起点**：你会写 SQL，知道事务「要么全做、要么全不做」；不需要先读 MVCC 篇，一行数据可不可见的判据不在本文范围。读完你能拿到：两台状态机的完整映射、提交三段动作的次序与原因、回滚路径、子事务栈、两阶段提交与 XID 限速的落点，最后是一张现象速查表。

---

## 两台状态机装在同一个栈帧里

`xact.c` 顶部定义了这两个枚举（`src/backend/access/transam/xact.c:TransState` 与 `src/backend/access/transam/xact.c:TBlockState`）：

```c
/* src/backend/access/transam/xact.c:142-185 */
typedef enum TransState
{
	TRANS_DEFAULT,				/* idle */
	TRANS_START,				/* transaction starting */
	TRANS_INPROGRESS,			/* inside a valid transaction */
	TRANS_COMMIT,				/* commit in progress */
	TRANS_ABORT,				/* abort in progress */
	TRANS_PREPARE,				/* prepare in progress */
} TransState;

/*
 *	transaction block states - transaction state of client queries
 *
 * Note: the subtransaction states are used only for non-topmost
 * transactions; the others appear only in the topmost transaction.
 */
typedef enum TBlockState
{
	/* not-in-transaction-block states */
	TBLOCK_DEFAULT,				/* idle */
	TBLOCK_STARTED,				/* running single-query transaction */

	/* transaction block states */
	TBLOCK_BEGIN,				/* starting transaction block */
	TBLOCK_INPROGRESS,			/* live transaction */
	TBLOCK_IMPLICIT_INPROGRESS, /* live transaction after implicit BEGIN */
	TBLOCK_PARALLEL_INPROGRESS, /* live transaction inside parallel worker */
	TBLOCK_END,					/* COMMIT received */
	TBLOCK_ABORT,				/* failed xact, awaiting ROLLBACK */
	TBLOCK_ABORT_END,			/* failed xact, ROLLBACK received */
	TBLOCK_ABORT_PENDING,		/* live xact, ROLLBACK received */
	TBLOCK_PREPARE,				/* live xact, PREPARE received */

	/* subtransaction states */
	TBLOCK_SUBBEGIN,			/* starting a subtransaction */
	TBLOCK_SUBINPROGRESS,		/* live subtransaction */
	TBLOCK_SUBRELEASE,			/* RELEASE received */
	TBLOCK_SUBCOMMIT,			/* COMMIT received while TBLOCK_SUBINPROGRESS */
	TBLOCK_SUBABORT,			/* failed subxact, awaiting ROLLBACK */
	TBLOCK_SUBABORT_END,		/* failed subxact, ROLLBACK received */
	TBLOCK_SUBABORT_PENDING,	/* live subxact, ROLLBACK received */
	TBLOCK_SUBRESTART,			/* live subxact, ROLLBACK TO received */
	TBLOCK_SUBABORT_RESTART,	/* failed subxact, ROLLBACK TO received */
} TBlockState;
```

`TransState` 只有六个值，每个都对应一段真实在跑的内核代码；`TBlockState` 有二十个值，其中一大半是「等下一条命令」的驻留态，比如 `TBLOCK_ABORT` 表示块内出错、只剩 ROLLBACK 可用。前者的每次跳转都要干活，后者常常只是记下「客户端刚说了什么」。

两台机器不各自漂着，它们装在同一个栈帧里。`TransactionStateData` 同时持有 `state` 与 `blockState` 两个字段（`src/backend/access/transam/xact.c:TransactionStateData`），外加这套事务自己的内存上下文与资源所有者：

```c
/* src/backend/access/transam/xact.c:196-205 */
	FullTransactionId fullTransactionId;	/* my FullTransactionId */
	SubTransactionId subTransactionId;	/* my subxact ID */
	char	   *name;			/* savepoint name, if any */
	int			savepointLevel; /* savepoint level */
	TransState	state;			/* low-level state */
	TBlockState blockState;		/* high-level state */
	int			nestingLevel;	/* transaction nesting depth */
	int			gucNestLevel;	/* GUC context nesting depth */
	MemoryContext curTransactionContext;	/* my xact-lifetime context */
	ResourceOwner curTransactionOwner;	/* my query resources */
```

一个事务从 BEGIN 到提交的全生命周期，画成一张图就是下面这样。上半部分是客户端能感知的命令与协议态，下半部分是 `TransState` 决定的内核动作：

```mermaid
flowchart TB
    subgraph user["高层 TBlockState:客户端协议视角"]
        A["TBLOCK_DEFAULT<br/>空闲"]
        B["TBLOCK_STARTED<br/>单语句事务"]
        C["TBLOCK_INPROGRESS<br/>显式块活着"]
        D["TBLOCK_ABORT<br/>块内出错,等 ROLLBACK"]
        E["TBLOCK_END<br/>收到 COMMIT"]
    end
    subgraph kernel["低层 TransState:内核代码分支视角"]
        K1["TRANS_START → TRANS_INPROGRESS<br/>StartTransaction"]
        K2["TRANS_COMMIT<br/>CommitTransaction"]
        K3["TRANS_ABORT<br/>AbortTransaction"]
    end
    A -->|"任意一条 SQL 到达<br/>都会先进 StartTransaction"| K1
    B -->|"语句结束即真提交"| K2
    C -->|"块内每条语句:只涨命令号"| K1
    E -->|"CommitTransactionCommandInternal"| K2
    D -->|"收到 ROLLBACK"| K3
```

---

## 每条 SQL 外面都套着同一层壳

先看外壳。后端处理每条命令时都会经过 `start_xact_command`（`src/backend/tcop/postgres.c:start_xact_command`）：

```c
/* src/backend/tcop/postgres.c:2790-2799 */
static void
start_xact_command(void)
{
	if (!xact_started)
	{
		StartTransactionCommand();

		xact_started = true;
	}
	else if (MyXactFlags & XACT_FLAGS_PIPELINING)
```

它对 BEGIN、UPDATE、SELECT 一视同仁：只要事务还没启动，就先调 `StartTransactionCommand`。命令收尾时对应的 `finish_xact_command` 调 `CommitTransactionCommand`（`src/backend/tcop/postgres.c:finish_xact_command`）。

所以「一个事务的边界」不是 BEGIN 画出来的，而是这条壳画出来的——每条 SQL 天生就包在 Start/Commit 之间。

BEGIN 的全部工作，是把壳的收尾动作改掉。`BeginTransactionBlock` 只做一次状态改写（`src/backend/access/transam/xact.c:BeginTransactionBlock`）：

```c
/* src/backend/access/transam/xact.c:3952-3963 */
		case TBLOCK_STARTED:
			s->blockState = TBLOCK_BEGIN;
			break;

			/*
			 * BEGIN converts an implicit transaction block to a regular one.
			 * (Note that we allow this even if we've already done some
			 * commands, which is a bit odd but matches historical practice.)
			 */
		case TBLOCK_IMPLICIT_INPROGRESS:
			s->blockState = TBLOCK_BEGIN;
			break;
```

此前那台低层机器已经启动了：内存上下文、资源所有者、虚拟事务号都在 `StartTransaction` 里就绪，BEGIN 什么都没补。

它只把 `blockState` 从 `TBLOCK_STARTED` 拨到 `TBLOCK_BEGIN`，好让紧接着的 `CommitTransactionCommand` 不再把事务提交掉。准确的说法是：**BEGIN 并不是「开事务」的命令，它拦住的是自动提交**。

拦住之后靠什么维持？看 `CommitTransactionCommandInternal` 对四种驻留态的处理（`src/backend/access/transam/xact.c:CommitTransactionCommandInternal`）：

```c
/* src/backend/access/transam/xact.c:3220-3252 */
		case TBLOCK_STARTED:
			CommitTransaction();
			s->blockState = TBLOCK_DEFAULT;
			break;

			/*
			 * We are completing a "BEGIN TRANSACTION" command, so we change
			 * to the "transaction block in progress" state and return.  (We
			 * assume the BEGIN did nothing to the database, so we need no
			 * CommandCounterIncrement.)
			 */
		case TBLOCK_BEGIN:
			s->blockState = TBLOCK_INPROGRESS;
			break;

			/*
			 * This is the case when we have finished executing a command
			 * someplace within a transaction block.  We increment the command
			 * counter and return.
			 */
		case TBLOCK_INPROGRESS:
		case TBLOCK_IMPLICIT_INPROGRESS:
		case TBLOCK_SUBINPROGRESS:
			CommandCounterIncrement();
			break;

			/*
			 * We are completing a "COMMIT" command.  Do it and return to the
			 * idle state.
			 */
		case TBLOCK_END:
			CommitTransaction();
			s->blockState = TBLOCK_DEFAULT;
```

这四个分支就是 PostgreSQL 的 autocommit 实现——没有 autocommit 配置项，只有状态机分派：单条语句从 `TBLOCK_STARTED` 进来、提交后回空闲；BEGIN 只改一次状态；块内语句只涨命令号；COMMIT 到来才真的提交。

`TBLOCK_END` 分支提交完还会看一眼 `chain`：`COMMIT AND CHAIN` 会用原来的隔离级别立即开一个新事务（`src/backend/access/transam/xact.c:CommitTransactionCommandInternal`）。

`CommandCounterIncrement` 值得多看一眼：块内第二条 UPDATE 能看见第一条的结果，靠的就是它推进命令号，让同一事务内的后续命令「看见」前面的改动（`src/backend/access/transam/xact.c:CommandCounterIncrement`）。

用户视角的完整动词表如下，每一行都能在上面的 switch 里找到分支：

| 命令 | TBlockState 流转 | 内核侧对应 |
| --- | --- | --- |
| `BEGIN` / `START TRANSACTION` | `TBLOCK_STARTED` → `TBLOCK_BEGIN` → `TBLOCK_INPROGRESS` | 不碰数据库，只改状态 |
| `COMMIT` | `TBLOCK_END` | `CommitTransaction` |
| `ROLLBACK`（事务活着） | `TBLOCK_ABORT_PENDING` | `AbortTransaction` + `CleanupTransaction` |
| 块内出错后 `ROLLBACK` | `TBLOCK_ABORT` → `TBLOCK_ABORT_END` | 只剩 `CleanupTransaction` |
| `SAVEPOINT s` | `TBLOCK_SUBBEGIN` → `TBLOCK_SUBINPROGRESS` | 压栈新 `TransactionState` |
| `RELEASE s` / 块内 `COMMIT` | `TBLOCK_SUBRELEASE` / `TBLOCK_SUBCOMMIT` | 弹栈，改动记入父事务 |
| `PREPARE TRANSACTION 'gid'` | `TBLOCK_PREPARE` | `PrepareTransaction` |

---

## 起点：StartTransaction

外壳第一圈调到的 `StartTransaction`（`src/backend/access/transam/xact.c:StartTransaction`）：

```c
/* src/backend/access/transam/xact.c:2102-2119 */
	s->state = TRANS_START;
	s->fullTransactionId = InvalidFullTransactionId;	/* until assigned */

	/* Determine if statements are logged in this transaction */
	xact_is_sampled = log_xact_sample_rate != 0 &&
		(log_xact_sample_rate == 1 ||
		 pg_prng_double(&pg_global_prng_state) <= log_xact_sample_rate);

	/*
	 * initialize current transaction state fields
	 *
	 * note: prevXactReadOnly is not used at the outermost level
	 */
	s->nestingLevel = 1;
	s->gucNestLevel = 1;
	s->childXids = NULL;
	s->nChildXids = 0;
	s->maxChildXids = 0;
```

注意第二行赋值：`fullTransactionId` 一开始就是无效值。事务启动时拿到的只有虚拟事务号 vxid（`src/backend/access/transam/xact.c:StartTransaction`：组合进程号与本地号、插进 `VirtualXactLockTable`、登进 proc array）。

真正的 XID 要等第一条需要写数据的语句调 `GetCurrentTransactionId` 时，才由 `AssignTransactionId` 去申请（`src/backend/access/transam/xact.c:AssignTransactionId`）。

这就是只读事务可以一辈子不占 XID 的原因。XID 是 MVCC 可见性的判据，也是 CLOG、快照、回卷保护全都跟着算的东西——只读事务不申请，这些都省掉了。

启动阶段还完成 `AtStart_Memory`/`AtStart_ResourceOwner`、GUC 与缓存的初始化，最后把 `state` 置为 `TRANS_INPROGRESS`（`src/backend/access/transam/xact.c:StartTransaction`）。

---

## 提交：CommitTransaction 的三段动作

客户端发 COMMIT 后，`EndTransactionBlock` 把状态拨到 `TBLOCK_END`（`src/backend/access/transam/xact.c:EndTransactionBlock`），外壳在下一圈调 `CommitTransaction`。这个函数的动作次序是排死的，分三段：

第一段还能跑用户代码。延迟触发器、可保存游标、ON COMMIT 动作都在这里执行，而且要循环到没有新排队——关闭游标可能再排触发器（`src/backend/access/transam/xact.c:CommitTransaction`）：

```c
/* src/backend/access/transam/xact.c:2273-2287 */
	for (;;)
	{
		/*
		 * Fire all currently pending deferred triggers.
		 */
		AfterTriggerFireDeferred();

		/*
		 * Close open portals (converting holdable ones into static portals).
		 * If there weren't any, we are done ... otherwise loop back to check
		 * if they queued deferred triggers.  Lather, rinse, repeat.
		 */
		if (!PreCommit_Portals(false))
			break;
	}
```

第二段是真正落盘。从这里开始不允许再出错：`HOLD_INTERRUPTS` 挡掉取消信号，`state` 拨到 `TRANS_COMMIT`，然后是提交全程最关键的一次调用（`src/backend/access/transam/xact.c:CommitTransaction`）：

```c
/* src/backend/access/transam/xact.c:2357-2405（节选，省略了并行 worker 分支） */
	/* Prevent cancel/die interrupt while cleaning up */
	HOLD_INTERRUPTS();

	/* Commit updates to the relation map --- do this as late as possible */
	AtEOXact_RelationMap(true, is_parallel_worker);

	/*
	 * set the current transaction state information appropriately during
	 * commit processing
	 */
	s->state = TRANS_COMMIT;
	s->parallelModeLevel = 0;
	s->parallelChildXact = false;	/* should be false already */

	/* Disable transaction timeout */
	if (TransactionTimeout > 0)
		disable_timeout(TRANSACTION_TIMEOUT, false);

	if (!is_parallel_worker)
	{
		/*
		 * We need to mark our XIDs as committed in pg_xact.  This is where we
		 * durably commit.
		 */
		latestXid = RecordTransactionCommit();
	}
	/* parallel worker 自己不标记 XID，提交记录由 leader 负责写 */

	TRACE_POSTGRESQL_TRANSACTION_COMMIT(MyProc->vxid.lxid);

	/*
	 * Let others know about no transaction in progress by me. Note that this
	 * must be done _before_ releasing locks we hold and _after_
	 * RecordTransactionCommit.
	 */
	ProcArrayEndTransaction(MyProc, latestXid);
```

注释把次序钉死了：`ProcArrayEndTransaction` 必须在 `RecordTransactionCommit` 之后、放锁之前。原因在 `src/backend/access/transam/README`：快照与提交被严格串行——`GetSnapshotData` 持共享 `ProcArrayLock` 拍快照，事务退出运行集必须持排他锁。

反过来走会怎样？先摘掉自己的 running 标记再落提交记录，别的会话拍快照时我们会「不存在」，可 WAL 里又还没有提交记录，崩溃后一个别人已经看见的提交就凭空丢了。

第三段是收尾释放，次序同样有讲究：先放其他后端看得见的资源（文件、buffer pin），再放锁，最后放后端私有状态（`src/backend/access/transam/xact.c:CommitTransaction`）。这样等锁的后端醒来时，看到的是一个已经收拾干净的结束者。三段动作连起来看时序：

```mermaid
sequenceDiagram
    autonumber
    participant SH as 外壳:CommitTransactionCommandInternal
    participant CT as CommitTransaction
    participant RC as RecordTransactionCommit
    participant WAL as WAL
    participant CL as CLOG pg_xact
    participant PA as ProcArray

    SH->>CT: TBLOCK_END 分支进入
    CT->>CT: 第一段:延迟触发器,关游标<br/>(仍可能出错,错了改走回滚)
    CT->>RC: 第二段:state=TRANS_COMMIT 后调用
    RC->>WAL: XactLogCommitRecord 写提交记录
    RC->>WAL: XLogFlush(XactLastRecEnd)<br/>等 fsync,这里才是「持久」
    RC->>CL: TransactionIdCommitTree 置 COMMITTED
    RC-->>CT: 返回 latestXid
    CT->>PA: ProcArrayEndTransaction<br/>摘掉 running 标记
    CT->>CT: 第三段:放资源→放锁→放私有状态
```

### 提交记录、刷盘与 CLOG 的次序

`RecordTransactionCommit` 里藏着本文最重要的一个细节。写 WAL 提交记录之前，先进临界区并把 checkpoint 挡住（`src/backend/access/transam/xact.c:RecordTransactionCommit`）：

```c
/* src/backend/access/transam/xact.c:1439-1452 */
		Assert((MyProc->delayChkptFlags & DELAY_CHKPT_START) == 0);
		START_CRIT_SECTION();
		MyProc->delayChkptFlags |= DELAY_CHKPT_START;

		/*
		 * Insert the commit XLOG record.
		 */
		XactLogCommitRecord(GetCurrentTransactionStopTimestamp(),
							nchildren, children, nrels, rels,
							ndroppedstats, droppedstats,
							nmsgs, invalMessages,
							RelcacheInitFileInval,
							MyXactFlags,
							InvalidTransactionId, NULL /* plain commit */ );
```

`XactLogCommitRecord`（实现在 `src/backend/access/transam/xact.c:XactLogCommitRecord`）把子事务列表、待删除文件、失效消息按需打进一条 `XLOG_XACT_COMMIT` 记录，信息有无由 `xinfo` 的标志位决定（`src/include/access/xact.h:XACT_XINFO_HAS_DBINFO`）。

提交时间戳则顺路记进 `pg_commit_ts`，由 `TransactionTreeSetCommitTsData` 写入（`src/backend/access/transam/commit_ts.c:TransactionTreeSetCommitTsData`），受 `track_commit_timestamp` 参数控制，默认关闭。

写完记录后，同步提交与异步提交在这里分开走。同步路径先等 WAL 落盘，再把 CLOG 置位（`src/backend/access/transam/xact.c:RecordTransactionCommit`）：

```c
/* src/backend/access/transam/xact.c:1502-1518 */
	if ((wrote_xlog && markXidCommitted &&
		 synchronous_commit > SYNCHRONOUS_COMMIT_OFF) ||
		forceSyncCommit || nrels > 0)
	{
		XLogFlush(XactLastRecEnd);

		/*
		 * The commit record is on disk, but not in CLOG yet.  A test can stop
		 * here to see what others make of the transaction meanwhile.
		 */
		INJECTION_POINT_CACHED("commit-before-clog-update", NULL);

		/*
		 * Now we may update the CLOG, if we wrote a COMMIT record above
		 */
		if (markXidCommitted)
			TransactionIdCommitTree(xid, nchildren, children);
```

次序是「先刷 WAL，后置 CLOG」：两条语句之间有个确认窗口，提交记录已在盘上而 CLOG 还没置位，仓库甚至留了 `commit-before-clog-update` 注入点专门测试这个窗口。

异步提交（`synchronous_commit = off`）不在这里等，只把 LSN 交给 walwriter，CLOG 置位也要推迟到 WAL 刷过之后（`src/backend/access/transam/xact.c:RecordTransactionCommit`：`XLogSetAsyncXactLSN` 加 `TransactionIdAsyncCommitTree`）。

CLOG 本身是落盘的永久存储，不是「运行时状态」；它不额外写 WAL，靠的是恢复时从提交记录重放。CLOG 页上还挂着一段 LSN（每组 32 个 XID，`clog.c:CLOG_XACTS_PER_LSN_GROUP`），保证 CLOG 页先于对应 WAL 刷盘的次序不破——细节见 `src/backend/access/transam/README`。

还有一处容易被漏掉：CLOG 已置位时，本事务在 proc array 里仍是 running、锁也还握着，同步复制的等待发生在这之后（`src/backend/access/transam/xact.c:RecordTransactionCommit`）。也就是说「别人可见」与「我退场」之间隔了 `SyncRepWaitForLSN` 与放锁两步，不是同一瞬间。

### CLOG：每个 XID 只占 2 bit

提交状态存哪了？`pg_xact`（PG 10 前叫 `pg_clog`）。每个 XID 只占两个比特，四种取值定义在 `src/include/access/clog.h:TRANSACTION_STATUS_IN_PROGRESS`：

```c
/* src/include/access/clog.h:27-31 */
#define TRANSACTION_STATUS_IN_PROGRESS		0x00
#define TRANSACTION_STATUS_COMMITTED		0x01
#define TRANSACTION_STATUS_ABORTED			0x02
#define TRANSACTION_STATUS_SUB_COMMITTED	0x03
```

位宽与页容量在 `src/backend/access/transam/clog.c:CLOG_BITS_PER_XACT`：

```c
/* src/backend/access/transam/clog.c:61-64 */
/* We need two bits per xact, so four xacts fit in a byte */
#define CLOG_BITS_PER_XACT	2
#define CLOG_XACTS_PER_BYTE 4
#define CLOG_XACTS_PER_PAGE (BLCKSZ * CLOG_XACTS_PER_BYTE)
```

按默认块大小 8 KB 算，一页记 32768 个 XID 的状态。MVCC 判可见性时问的「这个 xmin 提交了吗」，落点就是查这张 2 bit 表——它跟快照规则的关系在 [MVCC：一条数据的分身术](./postgresql-mvcc/index.html) 里展开，本文只锁定一点：置位发生在提交记录落盘之后（同步提交路径），回滚路径则相反，可以不等刷盘就置位。

---

## 回滚：默认假设它本来就该回滚

回滚比提交省事，省在 WAL 上。`RecordTransactionAbort` 开头的注释把逻辑挑明（`src/backend/access/transam/xact.c:RecordTransactionAbort`）：

```c
/* src/backend/access/transam/xact.c:1791-1804 */
	/*
	 * We have a valid XID, so we should write an ABORT record for it.
	 *
	 * We do not flush XLOG to disk here, since the default assumption after a
	 * crash would be that we aborted, anyway.  For the same reason, we don't
	 * need to worry about interlocking against checkpoint start.
	 */

	/*
	 * Check that we haven't aborted halfway through RecordTransactionCommit.
	 */
	if (TransactionIdDidCommit(xid))
		elog(PANIC, "cannot abort transaction %u, it was already committed",
			 xid);
```

崩溃恢复对没提交记录的事务一律按「已中止」处理，所以 ABORT 记录写完就完，从不等 fsync。CLOG 置位也照做、同样不等刷盘（`src/backend/access/transam/xact.c:RecordTransactionAbort`）：

```c
/* src/backend/access/transam/xact.c:1853-1861 */
	/*
	 * Mark the transaction aborted in clog.  This is not absolutely necessary
	 * but we may as well do it while we are here; also, in the subxact case
	 * it is helpful because XactLockTableWait makes use of it to avoid
	 * waiting for already-aborted subtransactions.  It is OK to do it without
	 * having flushed the ABORT record to disk, because in event of a crash
	 * we'd be assumed to have aborted anyway.
	 */
	TransactionIdAbortTree(xid, nchildren, children);
```

中间那条 PANIC 值得记住：一个事务不可能「先提交了又被中止」，`TransactionIdDidCommit` 为真还走中止路径，说明临界区里出了大事，直接 PANIC 进崩溃恢复。

对没有 XID 的事务，`RecordTransactionAbort` 直接返回——没写过数据，没人关心它是否中止（`src/backend/access/transam/xact.c:RecordTransactionAbort`）。提交那条路同理：`RecordTransactionCommit` 里 `markXidCommitted` 为假时连提交记录都不写。

语句抛错后走 `AbortCurrentTransaction`（`postgres.c:PostgresMain`），按 `blockState` 分派：单语句事务直接 `AbortTransaction` + `CleanupTransaction` 回空闲；块内出错则只做 `AbortTransaction`，停在 `TBLOCK_ABORT` 等 ROLLBACK。

`AbortTransaction` 本身是一场从简到繁的清理（`src/backend/access/transam/xact.c:AbortTransaction`）：

```c
/* src/backend/access/transam/xact.c:2844-2865 */
	/*
	 * Release any LW locks we might be holding as quickly as possible.
	 * (Regular locks, however, must be held till we finish aborting.)
	 * Releasing LW locks is critical since we might try to grab them again
	 * while cleaning up!
	 */
	LWLockReleaseAll();

	/* Clear wait information and command progress indicator */
	pgstat_report_wait_end();
	pgstat_progress_end_command();

	pgaio_error_cleanup();

	/* Clean up buffer content locks, too */
	UnlockBuffers();

	/* Reset WAL record construction state */
	XLogResetInsertion();

	/* Cancel condition variable sleep */
	ConditionVariableCancelSleep();
```

先放轻量锁再收拾常规锁，因为清理过程自己还要拿锁；WAL 组装状态、条件变量、等待状态一并复位，最后还要清掉等锁现场（`LockErrorCleanup`，`src/backend/access/transam/xact.c:AbortTransaction`）。

之后写 ABORT 记录、摘 running 标记，次序与提交完全对称（`src/backend/access/transam/xact.c:AbortTransaction`）：

```c
/* src/backend/access/transam/xact.c:2950-2971 */
	if (!is_parallel_worker)
		latestXid = RecordTransactionAbort(false);
	else
	{
		latestXid = InvalidTransactionId;

		/*
		 * Since the parallel leader won't get our value of XactLastRecEnd in
		 * this case, we nudge WAL-writer ourselves in this case.  See related
		 * comments in RecordTransactionAbort for why this matters.
		 */
		XLogSetAsyncXactLSN(XactLastRecEnd);
	}

	TRACE_POSTGRESQL_TRANSACTION_ABORT(MyProc->vxid.lxid);

	/*
	 * Let others know about no transaction in progress by me. Note that this
	 * must be done _before_ releasing locks we hold and _after_
	 * RecordTransactionAbort.
	 */
	ProcArrayEndTransaction(MyProc, latestXid);
```

`AbortTransaction` 结束时状态停在 `TRANS_ABORT`，要等 ROLLBACK 到来才由 `CleanupTransaction` 删资源所有者、删内存上下文、回 `TRANS_DEFAULT`（`src/backend/access/transam/xact.c:CleanupTransaction`）。

两步分开是刻意的：出错现场可能连内存都不够，`AbortTransaction` 开头就切到预留的 `TransactionAbortContext`（`src/backend/access/transam/xact.c:AbortTransaction`），保证最坏情况下也能把状态机走完。完整路径如下：

```mermaid
flowchart TB
    ERR["语句执行中 elog(ERROR)<br/>longjmp 跳回外壳"] --> A["AbortCurrentTransaction<br/>按 blockState 分派"]
    A -->|"TBLOCK_STARTED<br/>单语句事务"| A1["AbortTransaction<br/>CleanupTransaction"]
    A -->|"TBLOCK_INPROGRESS<br/>显式块"| A2["AbortTransaction<br/>停在 TBLOCK_ABORT"]
    A2 --> W["后续语句全部被拒<br/>只有 ROLLBACK 能走"]
    W -->|"收到 ROLLBACK"| E["TBLOCK_ABORT_END:<br/>CleanupTransaction 收尾"]
    A2 -->|"事务活着时直接 ROLLBACK"| P["TBLOCK_ABORT_PENDING:<br/>AbortTransaction + CleanupTransaction"]
    A1 --> D["TBLOCK_DEFAULT"]
    E --> D
    P --> D
```

---

## 子事务（SAVEPOINT）：栈上的迷你事务

`SAVEPOINT` 落在 `DefineSavepoint` 上：合法分支只做一件事——`PushTransaction` 压栈一个新的 `TransactionState`，把保存点名存进顶层上下文（`src/backend/access/transam/xact.c:DefineSavepoint`）：

```c
/* src/backend/access/transam/xact.c:4408-4422 */
	switch (s->blockState)
	{
		case TBLOCK_INPROGRESS:
		case TBLOCK_SUBINPROGRESS:
			/* Normal subtransaction start */
			PushTransaction();
			s = CurrentTransactionState;	/* changed by push */

			/*
			 * Savepoint names, like the TransactionState block itself, live
			 * in TopTransactionContext.
			 */
			if (name)
				s->name = MemoryContextStrdup(TopTransactionContext, name);
			break;
```

真正的启动发生在外壳下一圈：`TBLOCK_SUBBEGIN` 分支调 `StartSubTransaction`，给子事务建自己的内存上下文、自己的资源所有者（子所有者挂在父所有者下面，`src/backend/access/transam/xact.c:StartSubTransaction`）：

```c
/* src/backend/access/transam/xact.c:5096-5107 */
	s->state = TRANS_START;

	/*
	 * Initialize subsystems for new subtransaction
	 *
	 * must initialize resource-management stuff first
	 */
	AtSubStart_Memory();
	AtSubStart_ResourceOwner();
	AfterTriggerBeginSubXact();

	s->state = TRANS_INPROGRESS;
```

收尾时再给扩展回调发一条 `SUBXACT_EVENT_START_SUB`（`src/backend/access/transam/xact.c:StartSubTransaction`）。

子事务要写数据时同样走 `AssignTransactionId` 拿 XID，并在 `pg_subtrans` 记下父 XID（`src/backend/access/transam/xact.c:AssignTransactionId`）。

子 XID 每 64 个一批写一条 `XLOG_XACT_ASSIGNMENT`，供备库回放时跟踪运行中的事务（上限值 `src/include/storage/proc.h:PGPROC_MAX_CACHED_SUBXIDS`）。

子事务提交时不写任何记录，只把改动并回父事务——注释把历史也讲清楚了（`src/backend/access/transam/xact.c:CommitSubTransaction`）：8.4 之前会立刻在 CLOG 置 SUB_COMMITTED，现在这步被推迟到顶层提交时对整棵树一次完成。

`ROLLBACK TO` 的实现藏在 `TBLOCK_SUBRESTART` 分支（`xact.c:CommitTransactionCommandInternal`）：中止并弹出失败子事务，然后 `DefineSavepoint(NULL)` 加 `StartSubTransaction` 重开同名保存点。这里有个容易写错的细节——**XID 从不复用**。看一组具体命令：

| 命令序列 | 状态栈动作 | XID 与 CLOG |
| --- | --- | --- |
| `BEGIN` | 顶层 `TBLOCK_INPROGRESS` | 顶层 XID 100（首条写语句时分配） |
| `SAVEPOINT a` | 压栈 `TBLOCK_SUBBEGIN` → `SUBINPROGRESS` | 无 XID（还没写数据） |
| `UPDATE` | 子事务写数据 | 子 XID 101，`SubTransSetParent` 记父 |
| `ROLLBACK TO a` | 中止弹出 101，重开同名保存点 | 101 立刻置 ABORTED；新保存点拿新 XID 102 |
| `COMMIT` | 弹栈后顶层提交 | `TransactionIdCommitTree(100, [102])` 整棵树一次置位 |

顶层提交时，`xactGetCommittedChildren` 收集的只有还活着的子 XID；被回滚的 101 在它自己的中止路径里早已置位，不会出现在提交记录的子事务列表里。

---

## 两阶段提交：事务状态离开本进程

`PREPARE TRANSACTION 'gid'` 解决的是另一个问题：事务状态必须活到本进程退出之后。`PrepareTransaction` 先把状态拨到 `TRANS_PREPARE`，然后把事务状态序列化成一份两阶段文件（`twophase.c:TwoPhaseFilePath`：文件名 `pg_twophase/<epoch><xid>`）。

序列化入口是 `MarkAsPreparing` 登记全局事务，随后 `StartPrepare` 与各子系统的 `AtPrepare_*` 把锁、谓词锁、统计、失效消息写进状态文件，`EndPrepare` 收口（`src/backend/access/transam/twophase.c:EndPrepare`）。

写完之后关键的一步是把本进程的锁转交给一个占位的 PGPROC（源码注释称 dummy PGPROC，`src/backend/access/transam/xact.c:PrepareTransaction`）：

```c
/* src/backend/access/transam/xact.c:2709-2721 */
	/*
	 * Transfer our locks to a dummy PGPROC.  This has to be done before
	 * ProcArrayClearTransaction().  Otherwise, a GetLockConflicts() would
	 * conclude "xact already committed or aborted" for our locks.
	 */
	PostPrepare_Locks(xid);

	/*
	 * Let others know about no transaction in progress by me.  This has to be
	 * done *after* the prepared transaction has been marked valid, else
	 * someone may think it is unlocked and recyclable.
	 */
	ProcArrayClearTransaction(MyProc);
```

锁转移必须在摘 running 标记之前，否则 `GetLockConflicts` 会误判「锁已无人持有」。此后本进程与这个事务彻底脱钩：连接可以断、进程可以退，事务靠 `pg_twophase` 目录里的文件活着。

重启后由 `StandbyRecoverPreparedTransactions` 找回（`src/backend/access/transam/twophase.c:StandbyRecoverPreparedTransactions`），等协调者发 `COMMIT PREPARED` 或 `ROLLBACK PREPARED`。

两条收尾分别落在 `RecordTransactionCommitPrepared`（`src/backend/access/transam/twophase.c:RecordTransactionCommitPrepared`）与 `RecordTransactionAbortPrepared` 上，动作与普通提交、中止对称。

两条硬限制写在 `PrepareTransaction` 里：碰过临时对象的事务不能 PREPARE，导出过快照的事务同样被拒（`src/backend/access/transam/xact.c:PrepareTransaction`）。

`max_prepared_transactions` 必须非零，否则命令直接被拒（`src/backend/access/transam/twophase.c:MarkAsPreparing`）。

协调者若在 PREPARE 之后失联，这些事务会握着锁一直等——这是两阶段提交的固有代价，运维上要盯着 `pg_prepared_xacts`。

---

## XID 从哪来，什么时候停发

XID 是 32 位（`src/include/access/transam.h:BootstrapTransactionId`：1 是 Bootstrap、2 是 Frozen、普通事务从 3 起，上界 `MaxTransactionId = 0xFFFFFFFF`）。

分配点在 `GetNewTransactionId`：持 `XidGenLock` 取 `nextXid`，同时顺手把新页的 CLOG、`pg_subtrans`、`pg_commit_ts` 清零扩展（`src/backend/access/transam/varsup.c:GetNewTransactionId`）。

这个函数还承担回卷保护的第一层检查（`src/backend/access/transam/varsup.c:GetNewTransactionId`）：

```c
/* src/backend/access/transam/varsup.c:123-145 */
	if (TransactionIdFollowsOrEquals(xid, TransamVariables->xidVacLimit))
	{
		/*
		 * For safety's sake, we release XidGenLock while sending signals,
		 * warnings, etc.  This is not so much because we care about
		 * preserving concurrency in this situation, as to avoid any
		 * possibility of deadlock while doing get_database_name(). First,
		 * copy all the shared values we'll need in this path.
		 */
		TransactionId xidWarnLimit = TransamVariables->xidWarnLimit;
		TransactionId xidStopLimit = TransamVariables->xidStopLimit;
		TransactionId xidWrapLimit = TransamVariables->xidWrapLimit;
		Oid			oldest_datoid = TransamVariables->oldestXidDB;

		LWLockRelease(XidGenLock);

		/*
		 * To avoid swamping the postmaster with signals, we issue the autovac
		 * request only once per 64K transaction starts.  This still gives
		 * plenty of chances before we get into real trouble.
		 */
		if (IsUnderPostmaster && (xid % 65536) == 0)
			SendPostmasterSignal(PMSIGNAL_START_AUTOVAC_LAUNCHER);
```

四道限由 `SetTransactionIdLimit` 按最老未冻结 XID 推算（`varsup.c:SetTransactionIdLimit`）：`xidWrapLimit` 定在 `oldest_datfrozenxid + 2^31`；距它 300 万个事务设 `xidStopLimit`，距 4000 万设 `xidWarnLimit`。

越过后两道限的后果写在错误文本里——`xidStopLimit` 一过，除单用户模式外所有要 XID 的命令都被拒（`src/backend/access/transam/varsup.c:GetNewTransactionId`）。

正常 XID 空间约 21 亿（2^31），四道限按越界深度递进处理：`xidVacLimit` 触发 autovacuum（每 65536 个事务提醒一次）、`xidWarnLimit` 开始告警、`xidStopLimit` 拒发、`xidWrapLimit` 是硬顶。

腾空间的手段是 autovacuum 把老 XID 冻结——冻结本身是 MVCC 的事，在 [MVCC：一条数据的分身术](./postgresql-mvcc/index.html) 里展开。本文只锁定因果：**冻结停了，`xidStopLimit` 就会让整个库停摆**，报错文本会直接点名哪个库、让你进去做 `VACUUM`。

---

## 速查表：现象 → 先看哪里

排查事务问题时，按现象查这几个落点：

| 现象 | 先看哪里 | 源码落点 |
| --- | --- | --- |
| BEGIN 之后不写任何 WAL | BEGIN 只拨 `blockState`，`TBLOCK_BEGIN` 分支零动作 | `xact.c:CommitTransactionCommandInternal` |
| 块内第二条语句看不见第一条的改动 | 命令号没推进 | 同上 |
| COMMIT 卡住很久 | 卡在 `XLogFlush` 等 fsync；查 `synchronous_commit` 档位 | `xact.c:RecordTransactionCommit` |
| 提交返回了，备库迟迟不可见 | `SyncRepWaitForLSN` 在等同步复制确认 | 同上 |
| 会话断开，事务还握着锁 | 两阶段 prepared 事务残留 | `twophase.c:StandbyRecoverPreparedTransactions` |
| `cannot abort transaction %u, it was already committed` PANIC | 临界区内提交流程中途出错 | `xact.c:RecordTransactionAbort` |
| ROLLBACK 后 SAVEPOINT 行为异常 | 子事务栈与 `TBLOCK_SUBRESTART` 重开同名保存点 | `CommitTransactionCommandInternal` |
| 大量子事务拖慢备库回放 | 每 64 个子 XID 一条 assignment 记录 | `proc.h:PGPROC_MAX_CACHED_SUBXIDS` |
| `database is not accepting commands that assign new transaction IDs` | XID 停发的四道限，最老库需要全库 VACUUM | `varsup.c:GetNewTransactionId` |

最后说三处最容易踩的点：

1. **BEGIN 拦住的是自动提交，不是事务本身**——低层事务在第一条语句到达时已经启动，BEGIN 只让这一次收尾不真提交。
2. **提交的次序是铁律**——写提交记录、等 WAL 落盘、置 CLOG、摘 running 标记、放锁，任何两步对调都可能造出「别人已看见、盘上却没了」的提交。
3. **回滚永远不等刷盘**——崩溃恢复默认未提交即中止，ABORT 记录与 CLOG 置位都不需要持久化保证。

理解了这套两台状态机的协作，下一篇看[自治事务：一进程一事务的铁律](./postgresql-autonomous-transaction/index.html)就顺了：它回答「为什么一个进程同时只能有一个活动事务」，把本文的 `TransactionStateData` 栈帧推到架构铁律的位置。

顺路也可以回看 [MVCC：一条数据的分身术](./postgresql-mvcc/index.html)，看提交状态如何变成一行数据的可见性。

## 参考资料

- PostgreSQL 18.7 源码（REL_18_7，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）：
  - `src/backend/access/transam/xact.c` — 两台状态机、Start/Commit/Abort/Prepare 四条主路径
  - `src/backend/access/transam/varsup.c` — `GetNewTransactionId` 与四道回卷限
  - `src/backend/access/transam/clog.c`、`commit_ts.c`、`twophase.c` — CLOG、提交时间戳、两阶段状态文件
  - `src/backend/storage/ipc/procarray.c` — `ProcArrayEndTransaction` 与提交可见性登记
  - `src/backend/access/transam/README` — 提交与快照串行、异步提交的 LSN 次序约束
- 《PostgreSQL 15 内部原理》, Egor Rogov
- [PostgreSQL Documentation — Transaction Processing](https://www.postgresql.org/docs/current/transaction-iso.html)
