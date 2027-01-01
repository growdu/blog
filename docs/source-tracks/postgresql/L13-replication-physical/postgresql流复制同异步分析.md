---
description: "流复制的同步与异步，核心是 synchronous_commit 与 synchronous_standby_names 这两个参数。本文对着 PG 18.7 源码拆开同步等待链路、优先级与 quorum 两种算法、复制槽与同步复制的关系，以及异步复制下真实的数据丢失窗口。"
---
# postgresql流复制同异步分析

本文回答一个具体问题：**流复制到底是同步还是异步**。在 PG 里这不是一个开关，而是两个参数的组合结果：`synchronous_commit` 决定**等到哪一档**，`synchronous_standby_names` 决定**等谁、等几个**。两者任意一个没配对，同步复制就静默退化成了异步。

本文针对 **PostgreSQL 18.x**（源码 `REL_18_7`，commit `f5c41f6`），下面每个行号都对着这棵树核过。范围限定在**物理流复制**；逻辑复制虽然复用同一套 `synchronous_commit` 机制，但同步语义另有讲究，不在本文展开。

## 四个进程的交互

postgresql流复制主要是四个进程的交互。

- postgres（backend进程）（主节点）
  
  接受客户端的请求，并通过共享内存等待walsender唤醒。

- walsender（主节点）
  
  向walreceiver发送日志，通过tcp通信，采用流复制协议与walreceiver交互。

- walreceiver（备节点）
  
  向walsender请求日志，并回复wal日志接收，写入，数据apply信息，通过tcp通信，采用流复制协议与walsender通信。

- startup（备节点）
  
  进行日志回放，将wal日志redo成数据，通过共享内存和信号与walreceiver通信。

把这四个进程对应到源码位置，同步复制的等待链路就清楚了：

| 进程 | 关键位置 | 在同步复制里干什么 |
| --- | --- | --- |
| backend（主） | `src/backend/access/transam/xact.c:RecordTransactionCommit` | 提交时把自己挂进 `SyncRepQueue` 等待 |
| backend（主） | `src/backend/access/transam/xlog.c:XLogBackgroundFlush` | 写完 WAL 后唤醒 walsender |
| walsender（主） | `src/backend/replication/walsender.c:ProcessStandbyReplyMessage` | 解析备库的 `'r'` 报文，更新三个 LSN |
| walsender（主） | 同上 | 调 `SyncRepReleaseWaiters()` 唤醒等待中的 backend |
| walreceiver（备） | `src/backend/replication/walreceiver.c:XLogWalRcvSendReply` | 发出 `'r'` 报文，回报 write/flush/apply |
| startup（备） | `src/backend/access/transam/xlogrecovery.c:WaitForWALToBecomeAvailable` | 追不上归档时喊 walreceiver 起来拉 WAL |

backend 不是「等 walsender 唤醒」这么简单：它写完 WAL 释放 `WALWriteLock` 之后才调 `WalSndWakeupProcessRequests()`，然后才在 `SyncRepWaitForLSN()` 里挂起等自己的 LSN 被确认。

## 参数

流复制同异步由如下两个参数控制：

- synchronous_commit
  
  用于指定同异步模式。

- synchronous_standby_names
  
  用于指定同步时需要多少备节点确认。

### synchronous_commit

配置解析

```c
// src/backend/utils/misc/guc_tables.c:5207-5215
	{
		{"synchronous_commit", PGC_USERSET, WAL_SETTINGS,
			gettext_noop("Sets the current transaction's synchronization level."),
			NULL
		},
		&synchronous_commit,
		SYNCHRONOUS_COMMIT_ON, synchronous_commit_options,
		NULL, assign_synchronous_commit, NULL
	},
```

```c
// src/backend/utils/misc/guc_tables.c:352-365
static const struct config_enum_entry synchronous_commit_options[] = {
	{"local", SYNCHRONOUS_COMMIT_LOCAL_FLUSH, false},
	{"remote_write", SYNCHRONOUS_COMMIT_REMOTE_WRITE, false},
	{"remote_apply", SYNCHRONOUS_COMMIT_REMOTE_APPLY, false},
	{"on", SYNCHRONOUS_COMMIT_ON, false},
	{"off", SYNCHRONOUS_COMMIT_OFF, false},
	{"true", SYNCHRONOUS_COMMIT_ON, true},
	{"false", SYNCHRONOUS_COMMIT_OFF, true},
	{"yes", SYNCHRONOUS_COMMIT_ON, true},
	{"no", SYNCHRONOUS_COMMIT_OFF, true},
	{"1", SYNCHRONOUS_COMMIT_ON, true},
	{"0", SYNCHRONOUS_COMMIT_OFF, true},
	{NULL, 0, false}
};
```

配置不同的值代表不同的同步模式。

这里有个容易踩的细节：**`on` 不是独立的一档**。看 `src/include/access/xact.h:SYNCHRONOUS_COMMIT_ON`：

```c
// src/include/access/xact.h:68-80
typedef enum
{
	SYNCHRONOUS_COMMIT_OFF,		/* asynchronous commit */
	SYNCHRONOUS_COMMIT_LOCAL_FLUSH, /* wait for local flush only */
	SYNCHRONOUS_COMMIT_REMOTE_WRITE,	/* wait for local flush and remote
										 * write */
	SYNCHRONOUS_COMMIT_REMOTE_FLUSH,	/* wait for local and remote flush */
	SYNCHRONOUS_COMMIT_REMOTE_APPLY,	/* wait for local and remote flush and
										 * remote apply */
}			SyncCommitLevel;

/* Define the default setting for synchronous_commit */
#define SYNCHRONOUS_COMMIT_ON	SYNCHRONOUS_COMMIT_REMOTE_FLUSH
```

`SYNCHRONOUS_COMMIT_ON` 就是 `SYNCHRONOUS_COMMIT_REMOTE_FLUSH` 的别名。所以 `on` 的准确含义是「等本地 flush，并且等备库 flush」。

注意 GUC 的可选值列表里**没有 `remote_flush`**——用户能写的合法值只有 `local` / `remote_write` / `remote_apply` / `on` / `off` 这一组。

这个参数的值通过 `assign_synchronous_commit()` 翻译成内部的等待档位：

```c
// src/backend/replication/syncrep.c:1123-1141
void
assign_synchronous_commit(int newval, void *extra)
{
	switch (newval)
	{
		case SYNCHRONOUS_COMMIT_REMOTE_WRITE:
			SyncRepWaitMode = SYNC_REP_WAIT_WRITE;
			break;
		case SYNCHRONOUS_COMMIT_REMOTE_FLUSH:
			SyncRepWaitMode = SYNC_REP_WAIT_FLUSH;
			break;
		case SYNCHRONOUS_COMMIT_REMOTE_APPLY:
			SyncRepWaitMode = SYNC_REP_WAIT_APPLY;
			break;
		default:
			SyncRepWaitMode = SYNC_REP_NO_WAIT;
			break;
	}
}
```

`default` 分支覆盖了 `off` 和 `local`：两者都是 `SYNC_REP_NO_WAIT`，也就是**根本不在同步等待队列里排队**。三档 `SYNC_REP_WAIT_*` 的定义在 `src/include/replication/syncrep.h:SYNC_REP_NO_WAIT`：

```c
// src/include/replication/syncrep.h:18-27
#define SyncRepRequested() \
	(max_wal_senders > 0 && synchronous_commit > SYNCHRONOUS_COMMIT_LOCAL_FLUSH)

/* SyncRepWaitMode */
#define SYNC_REP_NO_WAIT		(-1)
#define SYNC_REP_WAIT_WRITE		0
#define SYNC_REP_WAIT_FLUSH		1
#define SYNC_REP_WAIT_APPLY		2

#define NUM_SYNC_REP_WAIT_MODE	3
```

`synchronous_commit` 是 `PGC_USERSET`，**可以按会话、按事务改**（`SET LOCAL synchronous_commit = off;`），这是它最有价值的地方：某些关键事务要同步，别的事务不要被同步备库的延迟拖住。

### synchronous_standby_names

配置解析

```c
// src/backend/utils/misc/guc_tables.c:4808-4817
	{
		{"synchronous_standby_names", PGC_SIGHUP, REPLICATION_PRIMARY,
			gettext_noop("Number of synchronous standbys and list of names of potential synchronous ones."),
			NULL,
			GUC_LIST_INPUT
		},
		&SyncRepStandbyNames,
		"",
		check_synchronous_standby_names, assign_synchronous_standby_names, NULL
	},
```

```c
// src/backend/replication/syncrep.c:1117-1121
void
assign_synchronous_standby_names(const char *newval, void *extra)
{
	SyncRepConfig = (SyncRepConfigData *) extra;
}
```

在check_synchronous_standby_names中解析后最终将其赋值给了SyncRepConfig。

解析走的是一套独立的语法（`src/backend/replication/syncrep_gram.y`），不是简单切字符串：

```c
// src/backend/replication/syncrep_gram.y:67-72
standby_config:
		standby_list				{ $$ = create_syncrep_config("1", $1, SYNC_REP_PRIORITY); }
		| NUM '(' standby_list ')'		{ $$ = create_syncrep_config($1, $3, SYNC_REP_PRIORITY); }
		| ANY NUM '(' standby_list ')'	{ $$ = create_syncrep_config($2, $4, SYNC_REP_QUORUM); }
		| FIRST NUM '(' standby_list ')'	{ $$ = create_syncrep_config($2, $4, SYNC_REP_PRIORITY); }
	;
```

四条产生式对应四种写法，**注意最后一条 `FIRST` 走的也是 `SYNC_REP_PRIORITY` 优先级模式**：

| 写法 | 语义 | 内部模式 |
| --- | --- | --- |
| `s1` | 等 `s1` 一个备库 | PRIORITY |
| `2 (s1, s2, s3)` | 等列表里前 2 个（按优先级） | PRIORITY |
| `ANY 1 (s1, s2, s3)` | 等任意 1 个（quorum） | QUORUM |
| `FIRST 2 (s1, s2, s3)` | 等列表里前 2 个 | PRIORITY |

synchronous_standby_names可以配置为某个具体的备节点名，也可以配置成any 1(*)的形式。

如

```shell
synchronous_standby_names = 'standby001'
```

或者

```shell
synchronous_standby_names='ANY 1 (*)'
```

匹配靠的是 walsender 的 `application_name`，优先级由列表里的**先后顺序**决定：

```c
// src/backend/replication/syncrep.c:859-896
static int
SyncRepGetStandbyPriority(void)
{
	const char *standby_name;
	int			priority;
	bool		found = false;

	/*
	 * Since synchronous cascade replication is not allowed, we always set the
	 * priority of cascading walsender to zero.
	 */
	if (am_cascading_walsender)
		return 0;

	if (!SyncStandbysDefined() || SyncRepConfig == NULL)
		return 0;

	standby_name = SyncRepConfig->member_names;
	for (priority = 1; priority <= SyncRepConfig->nmembers; priority++)
	{
		if (pg_strcasecmp(standby_name, application_name) == 0 ||
			strcmp(standby_name, "*") == 0)
		{
			found = true;
			break;
		}
		standby_name += strlen(standby_name) + 1;
	}

	if (!found)
		return 0;

	/*
	 * In quorum-based sync replication, all the standbys in the list have the
	 * same priority, one.
	 */
	return (SyncRepConfig->syncrep_method == SYNC_REP_PRIORITY) ? priority : 1;
}
```

三个要点：级联复制的 walsender 优先级恒为 0（所以级联不能当同步备库）；匹配是**大小写不敏感**的；quorum 模式下所有候选者优先级都是 1。

## walsender进程处理同步

```mermaid
graph TB
ProcessStandbyMessage-->|walsender收到walreceiver回复的r报文|ProcessStandbyReplyMessage
-->|唤醒满足条件的backend进程|SyncRepReleaseWaiters
-->|计算备库的回复确认是否满足要求,同时会计算writePtr,flushPtr,applyPtr|SyncRepGetSyncRecPtr
-->|获取候选者个数|SyncRepGetCandidateStandbys
-->|SYNC_REP_PRIORITY优先级模式计算ptr,最旧的|SyncRepGetOldestSyncRecPtr
SyncRepGetCandidateStandbys-->|非优先级模式计算ptr,第n个|SyncRepGetNthLatestSyncRecPtr
```

收到walreceiver的确认报文，walsender需要判断回复的standby个数是否满足配置的要求。SyncRepGetSyncRecPtr中会计算已经回复的standby个数并和配置的值进行比较，若满足则会返回true，否则返回false。

```c
// src/backend/replication/syncrep.c:516-516
	got_recptr = SyncRepGetSyncRecPtr(&writePtr, &flushPtr, &applyPtr, &am_sync);
```

```c
// src/backend/replication/syncrep.c:540-545
	if (!got_recptr || !am_sync)
	{
		LWLockRelease(SyncRepLock);
		announce_next_takeover = !am_sync;
		return;
	}
```

若确认的standby个数不足或者不是sync模式直接返回；

`got_recptr` 为假有两种原因：一是候选同步备库的数量不够（`num_standbys < SyncRepConfig->num_sync`），二是**这个 walsender 自己不在候选名单里**（`am_sync` 为假）。第二种情况很常见：`ANY 1 (s1, s2)` 这种配置下，只有「当前这个」walsender 在名单里并且凑齐了票数，才会去唤醒 backend。

若确认的standby个数满足，且是sync模式，则需要唤醒对应模式的backend进程。

```c
// src/backend/replication/syncrep.c:551-565
	if (walsndctl->lsn[SYNC_REP_WAIT_WRITE] < writePtr)
	{
		walsndctl->lsn[SYNC_REP_WAIT_WRITE] = writePtr;
		numwrite = SyncRepWakeQueue(false, SYNC_REP_WAIT_WRITE);
	}
	if (walsndctl->lsn[SYNC_REP_WAIT_FLUSH] < flushPtr)
	{
		walsndctl->lsn[SYNC_REP_WAIT_FLUSH] = flushPtr;
		numflush = SyncRepWakeQueue(false, SYNC_REP_WAIT_FLUSH);
	}
	if (walsndctl->lsn[SYNC_REP_WAIT_APPLY] < applyPtr)
	{
		walsndctl->lsn[SYNC_REP_WAIT_APPLY] = applyPtr;
		numapply = SyncRepWakeQueue(false, SYNC_REP_WAIT_APPLY);
	}
```

此时唤醒对应的后端进程后，后端进程将回复客户端。

可以看到，针对不同的同步模式，唤醒后端进程采用的是不同的lsn指针。

```c
// src/backend/replication/syncrep.c:1126-1141
	switch (newval)
	{
		case SYNCHRONOUS_COMMIT_REMOTE_WRITE:
			SyncRepWaitMode = SYNC_REP_WAIT_WRITE;
			break;
		case SYNCHRONOUS_COMMIT_REMOTE_FLUSH:
			SyncRepWaitMode = SYNC_REP_WAIT_FLUSH;
			break;
		case SYNCHRONOUS_COMMIT_REMOTE_APPLY:
			SyncRepWaitMode = SYNC_REP_WAIT_APPLY;
			break;
		default:
			SyncRepWaitMode = SYNC_REP_NO_WAIT;
			break;
	}
}
```

对于SYNC_REP_WAIT_WRITE，使用的是writePtr唤醒后端进程。

对于SYNC_REP_WAIT_FLUSH，使用的是flushPtr唤醒后端进程。

对于SYNC_REP_WAIT_APPLY，使用的是applyPtr唤醒后端进程。

需要强调：上面这段 `switch` 来自 `assign_synchronous_commit()`（`src/backend/replication/syncrep.c:assign_synchronous_commit`），它只是**设定档位**，真正决定「等不等」的是 `SyncRepWaitForLSN()`。

## 等待链路：backend 到底在等什么

提交时调用的就是这一个函数：

```c
// src/backend/access/transam/xact.c:1566-1567
	if (wrote_xlog && markXidCommitted)
		SyncRepWaitForLSN(XactLastRecEnd, true);
```

注意前置条件：**只有真正写了 WAL 并且分配了 xid 的事务才会等**。写临时表、只做 HOT pruning 的事务不进等待队列。

`SyncRepWaitForLSN()` 里第一件事就是「快速退出」：

```c
// src/backend/replication/syncrep.c:178-181
	if (!SyncRepRequested() ||
		((((volatile WalSndCtlData *) WalSndCtl)->sync_standbys_status) &
		 (SYNC_STANDBY_INIT | SYNC_STANDBY_DEFINED)) == SYNC_STANDBY_INIT)
		return;
```

这一行是**同步复制的真正开关**。`SYNC_STANDBY_DEFINED` 表示「确实配了同步备库」，没有它就直接返回——也就是说：

> `synchronous_commit = on` 但 `synchronous_standby_names` 为空时，提交**不会**等任何备库。

这就是「同步复制静默退化」的根源，也是排查时第一个要看的点。

第二个细节是档位封顶：

```c
// src/backend/replication/syncrep.c:183-187
	/* Cap the level for anything other than commit to remote flush only. */
	if (commit)
		mode = SyncRepWaitMode;
	else
		mode = Min(SyncRepWaitMode, SYNC_REP_WAIT_FLUSH);
```

`commit` 参数为假时，档位最多只到 FLUSH。原因是只有提交记录才会产生 apply 反馈，普通 WAL 记录没有 apply 位置可报。

挂进队列之后：

```c
// src/backend/replication/syncrep.c:250-254
	MyProc->waitLSN = lsn;
	MyProc->syncRepState = SYNC_REP_WAITING;
	SyncRepQueueInsert(mode);
	Assert(SyncRepQueueIsOrderedByLSN(mode));
	LWLockRelease(SyncRepLock);
```

队列按 LSN 排序（`SyncRepQueueInsert()` 在 `src/backend/replication/syncrep.c:SyncRepQueueInsert`），所以唤醒的时候可以从队头一路摘到底，摘到第一个 LSN 还没被覆盖的就停。

等待期间 backend 会把自己的进程标题改成 `waiting for X/X`（`src/backend/replication/syncrep.c:SyncRepWaitForLSN`），`ps` 上一眼能看出来谁卡在同步复制上。

## 优先级模式 vs quorum 模式

`SyncRepGetSyncRecPtr()` 根据模式二选一：

```c
// src/backend/replication/syncrep.c:640-650
	if (SyncRepConfig->syncrep_method == SYNC_REP_PRIORITY)
	{
		SyncRepGetOldestSyncRecPtr(writePtr, flushPtr, applyPtr,
								   sync_standbys, num_standbys);
	}
	else
	{
		SyncRepGetNthLatestSyncRecPtr(writePtr, flushPtr, applyPtr,
									  sync_standbys, num_standbys,
									  SyncRepConfig->num_sync);
	}
```

优先级模式取**最旧**的那个：

```c
// src/backend/replication/syncrep.c:659-686
static void
SyncRepGetOldestSyncRecPtr(XLogRecPtr *writePtr,
						   XLogRecPtr *flushPtr,
						   XLogRecPtr *applyPtr,
						   SyncRepStandbyData *sync_standbys,
						   int num_standbys)
{
	int			i;

	/*
	 * Scan through all sync standbys and calculate the oldest Write, Flush
	 * and Apply positions.  We assume *writePtr et al were initialized to
	 * InvalidXLogRecPtr.
	 */
	for (i = 0; i < num_standbys; i++)
	{
		XLogRecPtr	write = sync_standbys[i].write;
		XLogRecPtr	flush = sync_standbys[i].flush;
		XLogRecPtr	apply = sync_standbys[i].apply;

		if (XLogRecPtrIsInvalid(*writePtr) || *writePtr > write)
			*writePtr = write;
		if (XLogRecPtrIsInvalid(*flushPtr) || *flushPtr > flush)
			*flushPtr = flush;
		if (XLogRecPtrIsInvalid(*applyPtr) || *applyPtr > apply)
			*applyPtr = apply;
	}
}
```

quorum 模式取**第 N 新**的那个：

```c
// src/backend/replication/syncrep.c:712-727
	for (i = 0; i < num_standbys; i++)
	{
		write_array[i] = sync_standbys[i].write;
		flush_array[i] = sync_standbys[i].flush;
		apply_array[i] = sync_standbys[i].apply;
	}

	/* Sort each array in descending order */
	qsort(write_array, num_standbys, sizeof(XLogRecPtr), cmp_lsn);
	qsort(flush_array, num_standbys, sizeof(XLogRecPtr), cmp_lsn);
	qsort(apply_array, num_standbys, sizeof(XLogRecPtr), cmp_lsn);

	/* Get Nth latest Write, Flush, Apply positions */
	*writePtr = write_array[nth - 1];
	*flushPtr = flush_array[nth - 1];
	*applyPtr = apply_array[nth - 1];
```

差别很实在：`ANY 1 (s1, s2, s3)` 的意思是「**任意一个**备库确认就行」，所以取最新的那个位置；而 `FIRST 2 (s1, s2, s3)` 意味着 s1 和 s2 都要确认，取最旧的那个。

两者的**可用性取舍**正好相反：quorum 模式容错更好（挂一个还能凑数），但延迟更高（要等到「最快的那个」）；优先级模式延迟更低（只要头牌备库在），但头牌挂了整个同步就卡住。

## 复制槽与同步复制的关系

这两个机制经常被混为一谈，但它们解决的是**完全不同**的问题：

| 机制 | 解决的问题 | 影响的指标 |
| --- | --- | --- |
| 同步复制 | 提交返回给客户端之前，数据要不要先到备库 | 提交延迟、RPO |
| 复制槽 | 主库的 WAL 不要被提前删掉 | 备库掉线后的追回能力 |

同步复制**不会**阻止主库回收 WAL。只有复制槽会。槽的核心作用在 `ReplicationSlotReserveWal()`：

```c
// src/backend/replication/slot.c:1573-1581
ReplicationSlotReserveWal(void)
{
	ReplicationSlot *slot = MyReplicationSlot;
	XLogSegNo	segno;
	XLogRecPtr	restart_lsn;

	Assert(slot != NULL);
	Assert(slot->data.restart_lsn == InvalidXLogRecPtr);
	Assert(slot->last_saved_restart_lsn == InvalidXLogRecPtr);
```

建槽时把 `restart_lsn` 钉在当前 redo 位置，检查点算「最小不可回收 LSN」时就会把这一段 WAL 保住。

而 `restart_lsn` 往后推进，靠的是备库的确认报文：

```c
// src/backend/replication/walsender.c:2422-2441
PhysicalConfirmReceivedLocation(XLogRecPtr lsn)
{
	bool		changed = false;
	ReplicationSlot *slot = MyReplicationSlot;

	Assert(lsn != InvalidXLogRecPtr);
	SpinLockAcquire(&slot->mutex);
	if (slot->data.restart_lsn != lsn)
	{
		changed = true;
		slot->data.restart_lsn = lsn;
	}
	SpinLockRelease(&slot->mutex);

	if (changed)
	{
		ReplicationSlotMarkDirty();
		ReplicationSlotsComputeRequiredLSN();
		PhysicalWakeupLogicalWalSnd();
	}
```

注意它推进的是**备库报上来的 flush 位置**，不是 write 位置。也就是说，备库把 WAL 写进 page cache 但还没 fsync，主库这边**不会**推进 `restart_lsn`——这部分 WAL 仍然被视为「备库还没拿到」。这个设计是保守的，代价是主库多留一点 WAL。

建槽的 SQL 入口：

```c
// src/backend/replication/slotfuncs.c:64-86
Datum
pg_create_physical_replication_slot(PG_FUNCTION_ARGS)
{
	Name		name = PG_GETARG_NAME(0);
	bool		immediately_reserve = PG_GETARG_BOOL(1);
	bool		temporary = PG_GETARG_BOOL(2);
	Datum		values[2];
	bool		nulls[2];
	TupleDesc	tupdesc;
	HeapTuple	tuple;
	Datum		result;

	if (get_call_result_type(fcinfo, NULL, &tupdesc) != TYPEFUNC_COMPOSITE)
		elog(ERROR, "return type must be a row type");

	CheckSlotPermissions();

	CheckSlotRequirements();

	create_physical_replication_slot(NameStr(*name),
									 immediately_reserve,
									 temporary,
									 InvalidXLogRecPtr);
```

（原文写的是 `src/backend/replication/physicalslot.c` 里的 `pg_create_physical_replication_slot`，PG 18 里这个文件已经没有了，函数搬到了 `src/backend/replication/slotfuncs.c:pg_create_physical_replication_slot`。）

`immediately_reserve` 为真时，建槽就立刻把 `restart_lsn` 钉住，不等第一次 `START_REPLICATION`。生产环境建物理槽基本都要开这个参数，否则建完槽到备库连上来的这段时间里 WAL 可能被回收。

## 异步复制下的数据丢失窗口

把同步复制的各个「等待点」拆开，就能算出真实的 RPO 窗口。异步（`synchronous_commit = off` 或 `local`）下有三段：

| 窗口 | 触发条件 | 丢多少 |
| --- | --- | --- |
| 本地未落盘 | `synchronous_commit = off`，提交记录还在 WAL buffer 里 | 主库 crash 时丢最近若干笔提交 |
| 本地已落盘、备库未收到 | 异步复制的一切情况 | 备库落后主库的这段时间 |
| 备库已收到、未 apply | 备库 IO 慢或被长查询卡住 | 备库上「已收到但查不到」的窗口 |

第一个窗口的代码在 `src/backend/access/transam/xact.c:RecordTransactionCommit`：

```c
	else
	{
		/*
		 * Asynchronous commit case:
		 *
		 * This enables possible committed transaction loss in the case of a
		 * postmaster crash because WAL buffers are left unwritten. Ideally we
		 * could issue the WAL write without the fsync, but some
		 * wal_sync_methods do not allow separate write/fsync.
		 *
		 * Report the latest async commit LSN, so that the WAL writer knows to
		 * flush this commit.
		 */
		XLogSetAsyncXactLSN(XactLastRecEnd);
```

异步提交时 CLOGL 的更新也被推迟（`TransactionIdAsyncCommitTree()`），因为 WAL 还没落盘就先标记事务已提交是不安全的。

第二个窗口的大小，取决于备库落后多少。可以用这个量来估：

```sql
-- 主库上算：主库当前 WAL 位置 与 备库已确认 flush 位置 之差
SELECT pg_current_wal_lsn() - flush_lsn AS bytes_behind
FROM pg_stat_replication
WHERE application_name = 'standby1';
```

第三个窗口是「同步复制也消不掉」的部分：`remote_apply` 能保证备库已经 apply，但备库上的查询能不能立刻看到，取决于备库的 MVCC 快照——长事务会挡住 vacuum，进而挡住 apply 推进。这也是 `hot_standby_feedback` 存在的原因。

PG 17 以后还有一个专门对付 failover 丢数据的机制：`sync_replication_slots`（备库上开，`src/backend/utils/misc/guc_tables.c:ConfigureNamesBool`）让备库把自己的槽同步到主库。

主库侧再用 `synchronized_standby_slots`（`src/backend/utils/misc/guc_tables.c:ConfigureNamesString`）声明「这些槽要等备库确认才允许推进」。`StandbySlotsHaveCaughtup()` 就是主库等备库槽追上来的那个函数。

## 怎么验证

主库上看同步状态，最直接的是 `pg_stat_replication`：

```sql
-- src/backend/catalog/system_views.sql:906-930
CREATE VIEW pg_stat_replication AS
    SELECT
            S.pid,
            S.usesysid,
            U.rolname AS usename,
            S.application_name,
            S.client_addr,
            S.client_hostname,
            S.client_port,
            S.backend_start,
            S.backend_xmin,
            W.state,
            W.sent_lsn,
            W.write_lsn,
            W.flush_lsn,
            W.replay_lsn,
            W.write_lag,
            W.flush_lag,
            W.replay_lag,
            W.sync_priority,
            W.sync_state,
            W.reply_time
    FROM pg_stat_get_activity(NULL) AS S
        JOIN pg_stat_get_wal_senders() AS W ON (S.pid = W.pid)
        LEFT JOIN pg_authid AS U ON (S.usesysid = U.oid);
```

`sync_state` 列有四种取值，是判断同步是否真的生效的**权威依据**（取值逻辑在 `src/backend/replication/walsender.c:pg_stat_get_wal_senders`）：

| `sync_state` | 含义 |
| --- | --- |
| `async` | 优先级为 0，根本不在同步备库名单里 |
| `quorum` | quorum 模式下当前被选中的同步备库 |
| `potential` | 在名单里，但当前不是被选中的那一个 |
| `sync` | priority 模式下当前被选中的同步备库 |

可复现的验证步骤：

```shell
# 1) 主库：确认同步备库真的在位，而不是被静默降级成 async
psql -c "SELECT application_name, state, sync_state, sync_priority,
                sent_lsn, write_lsn, flush_lsn, replay_lsn
         FROM pg_stat_replication;"

# 2) 主库：确认参数本身配对了
psql -c "SHOW synchronous_standby_names;"
psql -c "SHOW synchronous_commit;"

# 3) 备库：确认 application_name 与 synchronous_standby_names 里的名字一致
psql -c "SHOW primary_conninfo;"
psql -c "SELECT application_name, state, sync_state FROM pg_stat_replication;"
```

第 3 步是高频翻车点：`primary_conninfo` 里没写 `application_name`，walreceiver 传上去的就只是 `fallback_application_name`（`cluster_name` 或 `"walreceiver"`），跟 `synchronous_standby_names` 里的名字对不上，主库这行就一直是 `async`。

想确认「同步等待真的挂住 backend」，最直接的办法是看进程标题：

```shell
# 主库上：同步复制生效时，正在提交的 backend 会显示 waiting for X/X
ps -eo pid,args | grep "waiting for" | head
```

再配合 `log_min_messages = debug1`，主库会打出接管消息：

```
LOG:  standby "standby1" is now a synchronous standby with priority 1
```

quorum 模式下则是 `standby "standby1" is now a candidate for quorum synchronous standby`（`src/backend/replication/syncrep.c:SyncRepReleaseWaiters`）。

## 取舍与代价

**同步 vs 异步的取舍**。同步复制的代价直接落在提交延迟上：一次往返 RTT，加上备库的 fsync 时间。跨机房部署时这个代价可能是几十毫秒甚至更高。异步复制则相反：提交延迟不受影响，但 RPO 从 0 变成了「备库落后多少就丢多少」。

**`remote_write` vs `remote_flush` vs `remote_apply`**。`remote_write` 只等备库写进 page cache，最快但最不安全——备库机器直接断电，那部分 WAL 就没了。

`remote_flush` 等备库 fsync，主库 crash 后备库一定能补上。`remote_apply` 最严格：备库已经 redo 完，查询立刻可见，代价是备库 IO 慢会直接变成主库的提交延迟。

**优先级 vs quorum**。前者延迟低但容错差（头牌挂了同步就卡住），后者容错好但延迟高（要凑数，且取第 N 新）。多数三副本场景用 `ANY 1 (s1, s2, s3)` 是性价比最高的折中。

**要不要用复制槽**。用了槽，主库 `pg_wal` 会一直被占着（这是它的意义），但必须有人监控 `pg_replication_slots` 的 `wal_status` 列，`lost` 状态的槽意味着 WAL 已经保不住了。不开槽就得靠 `wal_keep_size` 兜底，而这个值很难定。

**按事务切换**。`synchronous_commit` 是 `PGC_USERSET`，可以只给关键事务开同步：

```sql
BEGIN;
SET LOCAL synchronous_commit = remote_apply;
-- 关键写入
COMMIT;
```

这样绝大多数事务不受同步延迟影响，只有真正需要保证不丢的少数几笔付出代价。代价是应用层要自己判断哪些事务「关键」。

## 常见坑

**`synchronous_commit = on` 但同步备库没配上**。前面说过，`SyncRepWaitForLSN()` 会在 `SYNC_STANDBY_DEFINED` 缺失时直接返回，提交一点都不等。判断依据是主库 `pg_stat_replication.sync_state`，不是参数本身。

**`synchronous_standby_names` 写了名字但备库的 `application_name` 没配**。匹配靠 `application_name`（`SyncRepGetStandbyPriority()` 里 `pg_strcasecmp(standby_name, application_name)`），大小写不敏感但必须一致。

**以为 `remote_flush` 是合法取值**。GUC 层面没有 `remote_flush` 这个值，`on` 已经是它的别名了。写 `SET synchronous_commit = 'remote_flush';` 会报 `invalid value for parameter "synchronous_commit"`。

**以为 `synchronous_commit = off` 只是「不等备库」**。它比这更激进：本地 WAL 都不 fsync（`src/backend/access/transam/xact.c:RecordTransactionCommit` 起走异步提交分支），主库自己 crash 也会丢这笔提交。要「不等备库但保证本地落盘」，应该用 `local`。

**级联复制里的同步备库**。`SyncRepGetStandbyPriority()` 开头就 `if (am_cascading_walsender) return 0;`——级联的 walsender 永远不是同步备库。想要级联也同步，得在中间那一层配。

**`ANY 1 (*)` 的隐患**。通配符 `*` 会把任何连上来的 walsender 都算进候选，包括你不认识的那个。它方便，但也意味着「同步」的含义取决于当前有谁连着。

## 小结

同步复制的核心机制是三段拼接：backend 在 `SyncRepWaitForLSN()` 里挂进按 LSN 排序的等待队列；walsender 收到备库的 `'r'` 报文后用 `SyncRepGetSyncRecPtr()` 算出已同步的位置；位置够了就 `SyncRepWakeQueue()` 摘掉队头一批 backend。

`synchronous_commit` 只决定档位，`synchronous_standby_names` 才决定等谁。`synchronous_commit = on` 且 `synchronous_standby_names` 为空时，同步复制根本不会发生。

复制槽管的是 WAL 保留，同步复制管的是提交确认，两者互补而不互相替代。异步复制下的 RPO 窗口，用 `pg_current_wal_lsn() - flush_lsn` 去量，比猜要靠谱得多。
