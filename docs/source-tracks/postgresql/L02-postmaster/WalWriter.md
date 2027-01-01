---
description: "WAL writer 把 WAL 缓冲区落盘。本文按 PG 18.7 源码讲清 WalWriterMain 的循环、XLogBackgroundFlush 与 XLogFlush 的差别、wal_writer_delay 的作用，以及异步提交怎么叫醒 walwriter。"
---
# WalWriter

预写式日志WAL机制是对数据文件的修改必须是只能发生在这些修改已经记录到日志之后，即先写日志再写数据。

WalWriter进程负责定期从WAL缓冲区写出日志，并确定写出日志的起点和终点来调用XlogWriter将日志写入到磁盘。

本文针对 PostgreSQL 18.x（源码 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）。先说三个容易踩的边界：

- **PG 里没有 `wal_writer_sleep` 这个 GUC。** 跟「睡多久」有关的公开参数只有 `wal_writer_delay`。源码里那个 `SetWalWriterSleeping()` 不是参数，是内部状态标志。
- **`wal_sync_method` 在 Linux 上的默认值是 `fdatasync` 而不是 `fsync`**（原文写的是 fsync），默认值由 `src/include/access/xlogdefs.h:DEFAULT_WAL_SYNC_METHOD` 按平台决定。
- **`wal_buffers` 在 PG 18 的默认值是 `-1`（自动）**，不是 64K。自动值约等于 `shared_buffers / 32`。

下面回答四个问题：walwriter 到底在写什么、什么时候被唤醒、`XLogBackgroundFlush` 和 `XLogFlush` 差在哪、以及 WAL 段为什么不会无限膨胀。

## 参数配置

- wal_level

  控制wal存储的级别。wal_level确定有多少信息被写入到WAL。默认值是replica，它添加了WAL归档信息，包括只读服务器(流复制)所需的信息。还可以将其设置为minimal，即只写入从崩溃或立即关闭中恢复所需的信息。设置为Logical允许在逻辑解码场景中完成WAL流。

- fsync

  这个参数直接控制日志是否先写到磁盘。默认值为ON(先写)，这意味着系统应该通过发出wal_sync_method设置的fsync指令，来确保更改确实被刷新到磁盘。虽然关闭fsync通常可以提高性能，但在电源故障或系统崩溃时，这会导致不可恢复的数据损坏。因此，只有当您可以轻松地从外部数据重新创建整个数据库时，才建议关闭fsync。

- synchronous_commit

  此参数用于配置系统是否等待WAL完全完成后再将状态信息返回给用户事务。默认值为ON，表示必须等待WAL完成后才能返回事务状态信息；配置OFF可以更快地反馈事务状态。

- wal_sync_method

  这个参数控制WAL写入磁盘的fsync方法。默认值是fsync。可用的值包括open_datasync、fdatasync、fsync_writethrough、fsync、以及open_sync.open_datasync和open_sync。

  （原文写的是默认值 fsync，Linux 上 PG 18 的实际默认值是 **fdatasync**。）

  `src/include/port/linux.h:PLATFORM_DEFAULT_WAL_SYNC_METHOD` 定义了 `PLATFORM_DEFAULT_WAL_SYNC_METHOD`，`xlogdefs.h:DEFAULT_WAL_SYNC_METHOD` 据此选默认值；可选值列表在 `xlog.c:wal_sync_method_options`。

- full_page_writes

  指示是否将整个页面写入WAL。

- wal_buffers

  指示了用于存储WAL数据的内存空间量。系统默认值为64K。此参数还受wal_writer_delay和commit_delay这两个参数的影响。

  （原文写的是系统默认值为64K，PG 18 里 `wal_buffers` 的默认值是 **-1，即自动**。）

  自动值约等于 `shared_buffers / 32`，上限一个 WAL 段，下限 8 块（8×8KB=64KB）。算法在 `src/backend/access/transam/xlog.c:XLOGChooseNumBuffers`。

- wal_writer_delay

  WalWriter进程的写入间隔。默认值是200毫秒。如果时间过长，可能会导致WAL缓冲区内存不足；如果时间太短，会导致WAL不断写入，增加磁盘I/O负担。

  它是 walwriter 唯一跟「节奏」有关的公开参数，范围 1–10000 毫秒，`PGC_SIGHUP`（`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`）。

- wal_writer_flush_after

  当脏数据超过这个阈值时，它将被刷新到磁盘。

  （原文写的是「脏数据超过这个阈值就刷到磁盘」，PG 18 的准确语义是：**已写出但尚未 fsync 的 WAL 攒够这么多块就强制 fsync**。）

  单位是 WAL 块（8KB），默认 `(1024*1024)/XLOG_BLCKSZ`，也就是 1MB（`src/include/postmaster/walwriter.h:DEFAULT_WAL_WRITER_FLUSH_AFTER`）。

- commit_delay

  指示在WAL buffer中存储已提交的数据的时间。默认值为0毫秒，表示没有延迟;

  当它被设置为非零值时，在事务提交后，事务将不会被立即写入到WAL中，但它仍然存储在WAL buffer中，等待WalWriter进程定期写入磁盘。

  更准确地说：`commit_delay` 是**提交后 fsync 之前**主动等待的微秒数（范围 0–100000），目的是攒更多事务共用一次 fsync。

  它不延迟 WAL 的 write，只延迟 fsync，所以对 `synchronous_commit=off` 无效——异步提交根本不调 `XLogFlush()`。

- commit_siblings

  当事务发出提交请求时，如果数据库中的事务数量大于commit_sibling的值，事务将等待一段时间(commit_delay值)；否则，事务将直接写入到WAL。系统默认值是5，这个参数还确定了commit_delay的有效性。


walwriter 相关的两个 GUC 定义在 `src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`：

```c
// src/backend/utils/misc/guc_tables.c:3039-3058
		{"wal_writer_delay", PGC_SIGHUP, WAL_SETTINGS,
			gettext_noop("Time between WAL flushes performed in the WAL writer."),
			NULL,
			GUC_UNIT_MS
		},
		&WalWriterDelay,
		200, 1, 10000,
		NULL, NULL, NULL
	},

	{
		{"wal_writer_flush_after", PGC_SIGHUP, WAL_SETTINGS,
			gettext_noop("Amount of WAL written out by WAL writer that triggers a flush."),
			NULL,
			GUC_UNIT_XBLOCKS
		},
		&WalWriterFlushAfter,
		DEFAULT_WAL_WRITER_FLUSH_AFTER, 0, INT_MAX,
		NULL, NULL, NULL
	},
```

## 源码分析

### 启动

```mermaid
graph TB
main-->PostmasterMain-->StartChildProcess-->fork_process-->AuxiliaryProcessMain-->WalWriterMain
```

（原文这条启动链写的是 `...-->AuxiliaryProcessMain-->WalWriterMain`，PG 18 里实际是 `postmaster_child_launch()` 查 `child_process_kinds` 这张分派表后直接调 `WalWriterMain()`。）

walwriter 只在 `PM_RUN` 状态下才启动——恢复期间不写新 WAL，不需要它（`src/backend/postmaster/postmaster.c:LaunchMissingBackgroundProcesses`）：

```c
// src/backend/postmaster/postmaster.c:3314-3319
	/*
	 * WAL writer is needed only in normal operation (else we cannot be
	 * writing any new WAL).
	 */
	if (WalWriterPMChild == NULL && pmState == PM_RUN)
		WalWriterPMChild = StartChildProcess(B_WAL_WRITER);

```

分派同样走 `child_process_kinds` 这张表（`src/backend/postmaster/launch_backend.c:child_process_kinds`）：

```c
// src/backend/postmaster/launch_backend.c:205-207
	[B_WAL_WRITER] = {"wal_writer", WalWriterMain, true},

	[B_LOGGER] = {"syslogger", SysLoggerMain, false},
```

`WalWriterMain()` 的入口在 `src/backend/postmaster/walwriter.c:WalWriterMain`：

```c
// src/backend/postmaster/walwriter.c:87-98
void
WalWriterMain(const void *startup_data, size_t startup_data_len)
{
	sigjmp_buf	local_sigjmp_buf;
	MemoryContext walwriter_context;
	int			left_till_hibernate;
	bool		hibernating;

	Assert(startup_data_len == 0);

	MyBackendType = B_WAL_WRITER;
	AuxiliaryProcessMainCommon();

```

注意 `MyBackendType = B_WAL_WRITER;` —— 这决定了它在 `pg_stat_activity` 里显示为 `backend_type = 'walwriter'`，也决定了 `pg_stat_io` 里它的行只出现在 `object = 'wal'` 上（`pgstat_io.c:pgstat_tracks_io_object`）。

### 写文件

```mermaid
  graph TB
  loop-->ResetLatch-->|处理信号包括退出进程|HandleWalWriterInterruptss-->XLogBackgroundFlush-->WaitXLogInsertionsToFinish-->XLogWrite-->pgstat_report_wal-->WaitLatch-->loop
```
WalWriter会根据WalWriterDelay时间进行循环，当WalWriterDelay时间到达后，再次执行XLogBackgroundFlush进行WAL日志写入。
```c
int			WalWriterDelay = 200;
int			WalWriterFlushAfter = 128;

for (;;)
{
    if (XLogBackgroundFlush())
			left_till_hibernate = LOOPS_UNTIL_HIBERNATE;
	else if (left_till_hibernate > 0)
			left_till_hibernate--;
    if (left_till_hibernate > 0)
			cur_timeout = WalWriterDelay;	/* in ms */
	else
			cur_timeout = WalWriterDelay * HIBERNATE_FACTOR;

	(void) WaitLatch(MyLatch,
						 WL_LATCH_SET | WL_TIMEOUT | WL_EXIT_ON_PM_DEATH,
						 cur_timeout,
						 WAIT_EVENT_WAL_WRITER_MAIN);
}
```

（上面这段是原文手抄的简化版，其中 `WalWriterFlushAfter = 128` 这个初始值在 PG 18 里已经不再硬编码。）

PG 18 源码的原文在 `src/backend/postmaster/walwriter.c:WalWriterMain`：`WalWriterFlushAfter` 的初值是 `DEFAULT_WAL_WRITER_FLUSH_AFTER`，主循环里还多了 `hibernating` 标志的处理。

```c
// src/backend/postmaster/walwriter.c:240-272
		/* Clear any already-pending wakeups */
		ResetLatch(MyLatch);

		/* Process any signals received recently */
		ProcessMainLoopInterrupts();

		/*
		 * Do what we're here for; then, if XLogBackgroundFlush() found useful
		 * work to do, reset hibernation counter.
		 */
		if (XLogBackgroundFlush())
			left_till_hibernate = LOOPS_UNTIL_HIBERNATE;
		else if (left_till_hibernate > 0)
			left_till_hibernate--;

		/* report pending statistics to the cumulative stats system */
		pgstat_report_wal(false);

		/*
		 * Sleep until we are signaled or WalWriterDelay has elapsed.  If we
		 * haven't done anything useful for quite some time, lengthen the
		 * sleep time so as to reduce the server's idle power consumption.
		 */
		if (left_till_hibernate > 0)
			cur_timeout = WalWriterDelay;	/* in ms */
		else
			cur_timeout = WalWriterDelay * HIBERNATE_FACTOR;

		(void) WaitLatch(MyLatch,
						 WL_LATCH_SET | WL_TIMEOUT | WL_EXIT_ON_PM_DEATH,
						 cur_timeout,
						 WAIT_EVENT_WAL_WRITER_MAIN);
	}
```

每轮做三件事：清 latch、处理信号、调 `XLogBackgroundFlush()`。

`XLogBackgroundFlush()` 的返回值是「这轮有没有活干」。有活干就把休眠计数器 `left_till_hibernate` 重置回 `LOOPS_UNTIL_HIBERNATE`（50），没活干就减一。

减到 0 之后，睡眠时间从 `WalWriterDelay` 变成 `WalWriterDelay * HIBERNATE_FACTOR`（`src/backend/postmaster/walwriter.c:LOOPS_UNTIL_HIBERNATE`）。

按默认 `wal_writer_delay = 200` 毫秒算：

| 阶段 | 时长 |
| --- | --- |
| 正常轮询 | 每 200 ms 醒一次 |
| 进入长睡前 | 需要连续 50 轮（约 10 秒）没有活干 |
| 长睡期间 | 每次睡 `200 × 25 = 5000` 毫秒 |

`hibernating` 标志还会在真正长睡**之前**一轮就置上（`src/backend/postmaster/walwriter.c:WalWriterMain`），并通过 `SetWalWriterSleeping()` 广播出去。这样异步提交方一看就知道「walwriter 马上要长睡了，得叫醒它」，避免唤醒信号发在窗口里被丢掉。

## XLogBackgroundFlush 与 XLogFlush 的差别

这是本篇最核心的一处区别，两者**不是同一个函数的不同封装**，语义完全不同。

|  | `XLogFlush(record)` | `XLogBackgroundFlush()` |
| --- | --- | --- |
| 调用者 | 业务后端（同步提交、2PC、clog 更新等） | 只有 walwriter 进程 |
| 语义 | **必须**把 WAL 刷到 `record` 指定的 LSN，达不到就不返回 | 尽力而为，flush 目标由 GUC 决定，可以这轮不刷 |
| 写多少 | 精确到 `record`，不多写 | 最多写到当前 WAL 插入位置，可以少写 |
| 锁 | 自己拿 `WALWriteLock`，拿不到就等（group commit） | 调用方已持锁，内部再取一次 |
| 返回值 | `void` | `bool`，表示「有没有活干」 |

`XLogFlush()` 定义在 `src/backend/access/transam/xlog.c:XLogFlush`：

```c
// src/backend/access/transam/xlog.c:2776-2798
void
XLogFlush(XLogRecPtr record)
{
	XLogRecPtr	WriteRqstPtr;
	XLogwrtRqst WriteRqst;
	TimeLineID	insertTLI = XLogCtl->InsertTimeLineID;

	/*
	 * During REDO, we are reading not writing WAL.  Therefore, instead of
	 * trying to flush the WAL, we should update minRecoveryPoint instead. We
	 * test XLogInsertAllowed(), not InRecovery, because we need checkpointer
	 * to act this way too, and because when it tries to write the
	 * end-of-recovery checkpoint, it should indeed flush.
	 */
	if (!XLogInsertAllowed())
	{
		UpdateMinRecoveryPoint(record, false);
		return;
	}

	/* Quick exit if already known flushed */
	if (record <= LogwrtResult.Flush)
		return;

```

它会先看一眼 `LogwrtResult.Flush`——已经刷到哪儿了；已经覆盖目标就直接返回。真正干活的部分会「顺带」把当前所有待写 WAL 一起刷掉（源码注释里叫 piggyback），目的是尽量减少下一次 fsync 的次数。

`XLogBackgroundFlush()` 则完全不指定终点，它先算出「要写到哪」：

```c
// src/backend/access/transam/xlog.c:2965-2992
XLogBackgroundFlush(void)
{
	XLogwrtRqst WriteRqst;
	bool		flexible = true;
	static TimestampTz lastflush;
	TimestampTz now;
	int			flushblocks;
	TimeLineID	insertTLI;

	/* XLOG doesn't need flushing during recovery */
	if (RecoveryInProgress())
		return false;

	/*
	 * Since we're not in recovery, InsertTimeLineID is set and can't change,
	 * so we can read it without a lock.
	 */
	insertTLI = XLogCtl->InsertTimeLineID;

	/* read updated LogwrtRqst */
	SpinLockAcquire(&XLogCtl->info_lck);
	WriteRqst = XLogCtl->LogwrtRqst;
	SpinLockRelease(&XLogCtl->info_lck);

	/* back off to last completed page boundary */
	WriteRqst.Write -= WriteRqst.Write % XLOG_BLCKSZ;

	/* if we have already flushed that far, consider async commit records */
```

两个细节值得注意：

- `WriteRqst.Write -= WriteRqst.Write % XLOG_BLCKSZ;` —— 往回退到整块边界。**walwriter 只写完整的 WAL 块**，不写半个块。
- 已经刷到那儿的时候，会把目标改成 `XLogCtl->asyncXactLSN` 并把 `flexible` 置成 `false`——这是专门为异步提交留的路径，保证那些「还没 fsync 的提交记录」被真正写出去。

真正的决策逻辑在 `src/backend/access/transam/xlog.c:XLogBackgroundFlush`：

```c
// src/backend/access/transam/xlog.c:3028-3058
	now = GetCurrentTimestamp();
	flushblocks =
		WriteRqst.Write / XLOG_BLCKSZ - LogwrtResult.Flush / XLOG_BLCKSZ;

	if (WalWriterFlushAfter == 0 || lastflush == 0)
	{
		/* first call, or block based limits disabled */
		WriteRqst.Flush = WriteRqst.Write;
		lastflush = now;
	}
	else if (TimestampDifferenceExceeds(lastflush, now, WalWriterDelay))
	{
		/*
		 * Flush the writes at least every WalWriterDelay ms. This is
		 * important to bound the amount of time it takes for an asynchronous
		 * commit to hit disk.
		 */
		WriteRqst.Flush = WriteRqst.Write;
		lastflush = now;
	}
	else if (flushblocks >= WalWriterFlushAfter)
	{
		/* exceeded wal_writer_flush_after blocks, flush */
		WriteRqst.Flush = WriteRqst.Write;
		lastflush = now;
	}
	else
	{
		/* no flushing, this time round */
		WriteRqst.Flush = 0;
	}
```

三个条件是「或」关系：

1. `WalWriterFlushAfter == 0 || lastflush == 0` —— 第一次调用，或者按块计数的限制被关掉，无条件刷。
2. 距上次刷已经超过 `WalWriterDelay` —— 刷。这条是**异步提交时间上界的来源**：无论 walwriter 每轮干了多少活，最多隔 `wal_writer_delay` 就会真正 fsync 一次。
3. 未刷的块数达到 `wal_writer_flush_after` —— 刷。

都不满足时走 `else` 分支：`WriteRqst.Flush = 0`。**这个 0 的意思是「只 write 不 fsync」**——WAL 数据写进了操作系统的 page cache，但还没落盘。所以 walwriter 的很多轮次其实只做了 write，fsync 是稀疏的。

定了目标之后，真正写盘的部分在 `src/backend/access/transam/xlog.c:XLogBackgroundFlush`：

```c
// src/backend/access/transam/xlog.c:3069-3082
	START_CRIT_SECTION();

	/* now wait for any in-progress insertions to finish and get write lock */
	WaitXLogInsertionsToFinish(WriteRqst.Write);
	LWLockAcquire(WALWriteLock, LW_EXCLUSIVE);
	RefreshXLogWriteResult(LogwrtResult);
	if (WriteRqst.Write > LogwrtResult.Write ||
		WriteRqst.Flush > LogwrtResult.Flush)
	{
		XLogWrite(WriteRqst, insertTLI, flexible);
	}
	LWLockRelease(WALWriteLock);

	END_CRIT_SECTION();
```

先 `WaitXLogInsertionsToFinish()` 等在途的 WAL 插入做完，再拿 `WALWriteLock` 独占锁，然后 `XLogWrite()`。注意这把锁**和业务后端走 `XLogFlush()` 时抢的是同一把**——walwriter 和同步提交的后端会互相排队。

`flexible` 参数的区别在 `XLogWrite()` 里（`src/backend/access/transam/xlog.c:XLogWrite`）：`flexible=true` 允许在 WAL 缓冲区环的边界处停下，写到哪儿算哪儿；`false` 则必须写到指定位置。

## 什么时候 WAL 会被同步提交者顺带刷掉

这直接决定了 walwriter 在有同步提交压力的系统上还剩多少活。

提交路径在 `src/backend/access/transam/xact.c:RecordTransactionCommit`：

```c
// src/backend/access/transam/xact.c:1502-1506
	if ((wrote_xlog && markXidCommitted &&
		 synchronous_commit > SYNCHRONOUS_COMMIT_OFF) ||
		forceSyncCommit || nrels > 0)
	{
		XLogFlush(XactLastRecEnd);
```

`synchronous_commit > SYNCHRONOUS_COMMIT_OFF`（也就是 `on` / `remote_write` / `remote_apply`）时，后端自己调 `XLogFlush()` 把提交记录 fsync 到盘，然后才给客户端回「提交成功」。

**这时候 WAL 已经落盘了。** walwriter 后面再看到这段 WAL 时，`XLogBackgroundFlush()` 会发现 `WriteRqst.Write <= LogwrtResult.Flush`，直接返回 false（`src/backend/access/transam/xlog.c:XLogBackgroundFlush`）。

所以在一个以同步提交为主的系统里，walwriter 的实际负载比想象的轻得多——大部分 WAL 是被业务后端顺带刷掉的。反过来，在 `synchronous_commit=off` 的系统里，walwriter 是唯一的落盘者，它就是关键路径。

异步提交走的是另一条路（`src/backend/access/transam/xact.c:RecordTransactionCommit`）：

```c
// src/backend/access/transam/xact.c:1522-1533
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

`XLogSetAsyncXactLSN()` 只登记 LSN，不落盘。此时 CLOG 也不能立即更新——PG 用 `TransactionIdAsyncCommitTree()` 把「CLOG 可以在 WAL 刷到这个 LSN 之后才更新」这件事记下来。

顺带说清 `commit_delay` / `commit_siblings`：它们不是 walwriter 的参数，而是让**同步提交的后端**在 fsync 之前故意等一小会儿，好让更多事务挤进同一次 fsync（group commit）。

条件是 `CommitDelay > 0 && enableFsync && MinimumActiveBackends(CommitSiblings)`，见 `src/backend/access/transam/xlog.c:XLogFlush`。这是用**提交延迟**换**吞吐**的经典取舍。

## 异步提交怎么把 walwriter 叫醒

`XLogSetAsyncXactLSN()` 定义在 `XLogSetAsyncXactLSN()`，唤醒判定在 `src/backend/access/transam/xlog.c:XLogSetAsyncXactLSN`：

```c
// src/backend/access/transam/xlog.c:2629-2658
	/*
	 * If the WALWriter is sleeping, kick it to make it come out of low-power
	 * mode, so that this async commit will reach disk within the expected
	 * amount of time.  Otherwise, determine whether it has enough WAL
	 * available to flush, the same way that XLogBackgroundFlush() does.
	 */
	if (sleeping)
		wakeup = true;
	else
	{
		int			flushblocks;

		RefreshXLogWriteResult(LogwrtResult);

		flushblocks =
			WriteRqstPtr / XLOG_BLCKSZ - LogwrtResult.Flush / XLOG_BLCKSZ;

		if (WalWriterFlushAfter == 0 || flushblocks >= WalWriterFlushAfter)
			wakeup = true;
	}

	if (wakeup)
	{
		volatile PROC_HDR *procglobal = ProcGlobal;
		ProcNumber	walwriterProc = procglobal->walwriterProc;

		if (walwriterProc != INVALID_PROC_NUMBER)
			SetLatch(&GetPGProcByNumber(walwriterProc)->procLatch);
	}
}
```

两种情况会唤醒 walwriter：

1. walwriter 正在长睡（`sleeping` 为真）——必须叫醒，否则异步提交的时间上界就破了。
2. walwriter 没在睡，但待刷的块数已经达到 `wal_writer_flush_after`——提前叫醒，让它去 fsync。

唤醒方式是 `SetLatch(&GetPGProcByNumber(walwriterProc)->procLatch)`。`walwriterProc` 是 walwriter 启动时登记的（`src/backend/postmaster/walwriter.c:WalWriterMain`：`ProcGlobal->walwriterProc = MyProcNumber;`）。

`SetWalWriterSleeping()` 本身只是改一个共享内存里的布尔量（`src/backend/access/transam/xlog.c:SetWalWriterSleeping`）：

```c
// src/backend/access/transam/xlog.c:9570-9578
 * Update the WalWriterSleeping flag.
 */
void
SetWalWriterSleeping(bool sleeping)
{
	SpinLockAcquire(&XLogCtl->info_lck);
	XLogCtl->WalWriterSleeping = sleeping;
	SpinLockRelease(&XLogCtl->info_lck);
}
```

## WAL 段为什么不会无限膨胀

这一段要说准确：**回收和删除 WAL 段的是检查点，不是 walwriter。**

链条是这样的：WAL 写满一个段 → `XLogCheckpointNeeded()` 判断「距离上次检查点的 redo 指针已经超过 `CheckPointSegments` 段」→ 触发一次检查点 → 检查点结束后 `RemoveOldXlogFiles()` 把不再需要的旧段回收或删除。

触发点在 `src/backend/access/transam/xlog.c:XLogWrite`：

```c
// src/backend/access/transam/xlog.c:2491-2503
				/*
				 * Request a checkpoint if we've consumed too much xlog since
				 * the last one.  For speed, we first check using the local
				 * copy of RedoRecPtr, which might be out of date; if it looks
				 * like a checkpoint is needed, forcibly update RedoRecPtr and
				 * recheck.
				 */
				if (IsUnderPostmaster && XLogCheckpointNeeded(openLogSegNo))
				{
					(void) GetRedoRecPtr();
					if (XLogCheckpointNeeded(openLogSegNo))
						RequestCheckpoint(CHECKPOINT_CAUSE_XLOG);
				}
```

`CheckPointSegments` 由 `max_wal_size` 换算而来（`src/backend/access/transam/xlog.c:CalculateCheckpointSegments`）。

回收策略在 `XLOGfileslop()`（`src/backend/access/transam/xlog.c:XLOGfileslop`）：永远至少保留 `min_wal_size` 对应的段数，最多保留到 `max_wal_size`，中间的按「距离上次检查点的 redo 指针 + 估算的下一轮检查点距离」来定。

真正的删除/回收动作在 `RemoveOldXlogFiles()`（`src/backend/access/transam/xlog.c:RemoveOldXlogFiles`）：

```c
// src/backend/access/transam/xlog.c:3856-3867
static void
RemoveOldXlogFiles(XLogSegNo segno, XLogRecPtr lastredoptr, XLogRecPtr endptr,
				   TimeLineID insertTLI)
{
	DIR		   *xldir;
	struct dirent *xlde;
	char		lastoff[MAXFNAMELEN];
	XLogSegNo	endlogSegNo;
	XLogSegNo	recycleSegNo;

	/* Initialize info about where to try to recycle to */
	XLByteToSeg(endptr, endlogSegNo, wal_segment_size);
```

`XLogArchiveCheckDone()` 的意思是「这段 WAL 已经归档过了，才可以动」——归档没完成的段永远不会被删，这是归档和清理之间唯一的协调点。

三个相关参数：

| 参数 | 默认值 | 作用 |
| --- | --- | --- |
| `min_wal_size` | 80 MB（`DEFAULT_MIN_WAL_SEGS` 段） | 回收时至少保留这么多，低于这个值的段会留着复用 |
| `max_wal_size` | 1 GB（`DEFAULT_MAX_WAL_SEGS` 段） | 超过这个量就触发检查点，同时是回收的上界 |
| `wal_keep_size` | 0 | 强制为备库保留的 WAL 体积，防止复制槽掉线导致主库撑爆磁盘 |

WAL 段大小默认 16MB（`src/include/pg_config_manual.h:DEFAULT_XLOG_SEG_SIZE` 的 `DEFAULT_XLOG_SEG_SIZE`），由 `initdb --wal-segsize` 决定，创建后不可改。

另外提醒一句：这些回收逻辑都受**复制槽**约束。`XLogSetReplicationSlotMinimumLSN()`（`src/backend/access/transam/xlog.c:XLogSetReplicationSlotMinimumLSN`）会抬高「必须保留到哪」，一个落后的备库可以把 `max_wal_size` 直接撑爆——这时候该看的是复制槽，不是 walwriter。

## 怎么观察与验证

先看 walwriter 在干什么：

```sql
SELECT pid, backend_type, state, wait_event_type, wait_event
FROM pg_stat_activity
WHERE backend_type = 'walwriter';
```

`wait_event` 恒为 `WAL_WRITER_MAIN`（`src/backend/postmaster/walwriter.c:WalWriterMain`），因为它只在 `WaitLatch` 上等。

再看 WAL 的累计量。PG 18 的 `pg_stat_wal` 只有四个计数（`src/backend/catalog/system_views.sql:pg_stat_get_wal`），**没有** PG 16/17 时代的 `wal_write` / `wal_sync` 列：

```sql
SELECT wal_records, wal_fpi, wal_bytes, wal_buffers_full FROM pg_stat_wal;
```

`wal_buffers_full` 是最值得盯的一个：它在 WAL 缓冲区环转回来、必须自己把最老的页写出去时才加一（`src/backend/access/transam/xlog.c:AdvanceXLInsertBuffer`）。**这个计数持续上涨说明 WAL 产生速度超过了落盘速度**，而它的代价是写在业务后端线程上的——延迟直接打到事务上。

要看真正的写盘和 fsync 次数、耗时，去 `pg_stat_io` 里按 `object = 'wal'` 过滤：

```sql
SELECT backend_type, writes, write_bytes, write_time, fsyncs, fsync_time
FROM pg_stat_io
WHERE object = 'wal' AND backend_type = 'walwriter';
```

walwriter 的 WAL 写入记在 `src/backend/access/transam/xlog.c:XLogWrite`，fsync 记在 `src/backend/access/transam/xlog.c:issue_xlog_fsync`。把 `backend_type = 'walwriter'` 和业务后端的行对比一下，就能看出「WAL 的落盘到底是谁干的」。

看参数当前值：

```sql
SELECT name, setting, unit, context
FROM pg_settings
WHERE name IN ('wal_writer_delay', 'wal_writer_flush_after',
               'wal_buffers', 'synchronous_commit', 'wal_sync_method',
               'wal_level', 'commit_delay', 'commit_siblings');
```

`context` 一列会直接告诉你哪些能 `reload`、哪些必须重启。

在 gdb 里看 walwriter 的决策点：

```bash
gdb -p $(head -1 $PGDATA/postmaster.pid)
(gdb) b XLogBackgroundFlush
(gdb) c
(gdb) p WriteRqst.Write
(gdb) p WriteRqst.Flush
(gdb) p flushblocks
(gdb) p WalWriterFlushAfter
```

`WriteRqst.Flush` 为 0 就是「这轮只 write 不 fsync」；`flushblocks` 持续大于 `WalWriterFlushAfter` 就说明 WAL 产生得太快。

## 取舍与代价

**walwriter 存在 vs 不存在。** 相比让每个后端各自 fsync，walwriter 把 I/O 集中成可预测的批量，代价是多一个进程、一把 `WALWriteLock` 上的竞争，以及在同步提交为主的负载下收益有限（大部分 WAL 已经被业务后端顺带刷掉了）。

**异步提交的取舍。** `synchronous_commit=off` 换来的是提交延迟的大幅下降，代价是**已返回「提交成功」的事务在崩溃后可能丢失**——这个窗口上界就是 `wal_writer_delay` 的三倍。金融、订单类业务通常不敢开；日志、埋点类通常无所谓。

**`wal_writer_delay` 调大 vs 调小。** 调大减少 fsync 次数、吞吐更高，但异步提交的安全窗口更长、WAL 在 page cache 里滞留更久、崩溃时恢复要重放的 WAL 更多；调小则相反。这是个纯粹按业务语义做的选择，不是性能调优。

**`wal_writer_flush_after` 调大 vs 调小。** 调大让 fsync 更稀疏（吞吐高、持久性窗口长），调小让 fsync 更密（持久性窗口短、吞吐降）。设成 0 表示「不做按块计数的限制」，即每轮都尽量 flush——等价于把持久性优先放在吞吐之前。

**group commit 的代价。** `commit_delay` 让事务在 fsync 前多等一会儿，吞吐上去了但**每个事务的提交延迟都增加了**。这是用延迟换吞吐，只在提交并发足够高时划算——`commit_siblings` 就是防止在低并发时白白浪费。

**不要把活儿都堆到 walwriter 上。** 文件头注释明确说了：walwriter 的周期直接关系到异步提交的最大延迟，所以不适合往它身上加别的功能。原文提到的「提前创建 xlog 段」这类活儿，放在 bgwriter 那边更合适。

## 坑与校验

1. **别找 `wal_writer_sleep`。** PG 没有这个参数。`SetWalWriterSleeping()` 是内部标志，`src/backend/access/transam/xlog.c:SetWalWriterSleeping` 里就三行，改的是 `XLogCtl->WalWriterSleeping`。
2. **`wal_sync_method` 的默认值随平台变。** Linux 上是 `fdatasync`。用 `SHOW wal_sync_method;` 确认，别照抄文档里笼统的「fsync」。
3. **`wal_buffers` 不是固定 64K。** 默认 -1 是自动值，而且它是 `PGC_POSTMASTER`，改必须重启。自动算法在 `src/backend/access/transam/xlog.c:XLOGChooseNumBuffers`。
4. **`wal_writer_flush_after` 的单位是 WAL 块，不是字节。** 默认值 `(1024*1024)/XLOG_BLCKSZ` 是「1MB 的块数」，写配置时容易差 8 倍。
5. **`commit_delay` 只影响 fsync，不影响 WAL 的 write。** 把 `synchronous_commit=off` 和 `commit_delay` 混为一谈是常见误解——异步提交路径根本不调 `XLogFlush()`。
6. **WAL 涨满磁盘不一定是 walwriter 的问题。** 先看 `pg_stat_replication` 和复制槽：`wal_keep_size` 和复制槽的 `min_wal_size` 才是主因。walwriter 本身不保留任何 WAL 段。
7. **验证 walwriter 是否真的在干活。** 别只看 `pg_stat_wal`——它没有写盘计数。要看 `pg_stat_io` 里 `object='wal'` 的行，并对比 `backend_type='walwriter'` 和业务后端各自的 `fsyncs`。如果业务后端的 fsync 数远大于 walwriter，说明你的负载以同步提交为主，调 walwriter 参数收益有限。

## 小结

walwriter 是一个**极简的后台落盘进程**：每 `wal_writer_delay` 毫秒醒一次，调 `XLogBackgroundFlush()` 把 WAL 缓冲区里的数据写到 WAL 段文件里，并按 `wal_writer_delay` 或 `wal_writer_flush_after` 两个条件决定要不要 fsync。

它是**尽力而为**的——`WriteRqst.Flush = 0` 就表示这轮只写不刷。

与它对照的是 `XLogFlush()`：那个是**必须达成**的语义，同步提交的后端调它把提交记录 fsync 到盘才算完事，顺带把 walwriter 的活也干掉了。

调试 walwriter 的顺序应该是：先用 `pg_stat_activity` 确认进程在 `WAL_WRITER_MAIN` 上待着，再用 `pg_stat_wal.wal_buffers_full` 判断 WAL 产生速度是否超过落盘速度。

然后用 `pg_stat_io` 里 `object='wal'` 的行确认写盘和 fsync 到底由谁承担，最后才去动 `wal_writer_delay` 和 `wal_writer_flush_after`。

# reference

1. https://www.modb.pro/db/28621
