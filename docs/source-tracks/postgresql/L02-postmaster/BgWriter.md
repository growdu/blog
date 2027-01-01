---
description: "PG 18 把 bgwriter 与 checkpointer 拆成两个进程。本文按 REL_18_7 源码讲清 BgWriterMain 的主循环、BgBufferSync 的反馈控制，以及四个 bgwriter_* 参数各自管什么、何时 bgwriter 会退化成只按需写出。"
---
# BgWriter

Bgwriter是一个Background Writer进程的简称，Bgwriter会定时将缓存中一些已经更改的数据(脏缓冲区)写入到磁盘。

BgWriter是postmaster通过fork创建的子进程。

本文针对 PostgreSQL 18.x（源码 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）。在 18 上最要紧的一条边界是：**bgwriter 与 checkpointer 已经是两个并列的独立进程**，做检查点的活儿早就不在 bgwriter 里了。

按旧版本的「bgwriter 兼做检查点」思路去理解 18 的行为、监控脚本和容量估算，都会算错。

本文回答四个问题：bgwriter 什么时候被唤醒、每轮写多少脏页、四个 `bgwriter_*` 参数各自管什么、以及什么情况下它会退化成「只按需写出」。

## BgWriter配置参数

- bgwriter_delay

  启动时间间隔。

- bgwriter_lru_maxpages

  最大刷新页数。

- bgwriter_lru_multiplier

  乘数。

BgWriter从后向前扫描缓冲区的LRU链表写出最多bgwriter_lru_multiplier*N个脏页，并且不超过bgwriter_lru_maxpages。其中N是指最近两次BgWriter执行缓冲区清理期间系统新申请的缓冲页数。

上面这三个参数在 PG 18 里的准确口径是这样的：

| 参数 | 默认值 | 上下文 | 实际管的事 |
| --- | --- | --- | --- |
| `bgwriter_delay` | 200 ms | `PGC_SIGHUP` | 每轮之间的睡眠时间，也是反馈控制回路的节拍 |
| `bgwriter_lru_maxpages` | 100 | `PGC_SIGHUP` | 单轮最多写多少脏页；**设成 0 直接关掉后台回写** |
| `bgwriter_lru_multiplier` | 2.0 | `PGC_SIGHUP` | 按「最近分配速度的滑动均值 × 该倍数」估算下轮要腾出多少干净页 |
| `bgwriter_flush_after` | 64（仅 Linux） | `PGC_SIGHUP` | 攒够多少个「已写但未 fsync」的页就强制刷给操作系统；0 表示不做强制刷 |

四个都是 `PGC_SIGHUP`，`pg_ctl reload` 即可生效，不用重启。定义和取值范围在 `src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`：

```c
// src/backend/utils/misc/guc_tables.c:3226-3244
		{"bgwriter_delay", PGC_SIGHUP, RESOURCES_BGWRITER,
			gettext_noop("Background writer sleep time between rounds."),
			NULL,
			GUC_UNIT_MS
		},
		&BgWriterDelay,
		200, 10, 10000,
		NULL, NULL, NULL
	},

	{
		{"bgwriter_lru_maxpages", PGC_SIGHUP, RESOURCES_BGWRITER,
			gettext_noop("Background writer maximum number of LRU pages to flush per round."),
			gettext_noop("0 disables background writing.")
		},
		&bgwriter_lru_maxpages,
		100, 0, INT_MAX / 2,	/* Same upper limit as shared_buffers */
		NULL, NULL, NULL
	},
```

### bgwriter_delay

只是「轮间隔」，但它同时是反馈控制回路的时间基准，也是 `min_scan_buffers` 计算的除数（见下文）。取值范围 10–10000 毫秒。调小的代价是唤醒变频繁、`bgwriter` 进程在 `pg_stat_activity` 里更常处于活跃态，收益要靠 `maxwritten_clean` 不再上涨来验证。

### bgwriter_lru_maxpages

单轮的硬上限，也是**唯一的开关**。默认 100 页，上限 `INT_MAX / 2`（注释写的是「Same upper limit as shared_buffers」）。超过上限时 `PendingBgWriterStats.maxwritten_clean` 加一，这个计数器是判断 bgwriter 是否跟得上的第一手证据。

### bgwriter_lru_multiplier

乘在分配速度滑动均值上的系数，默认 2.0，范围 0.0–10.0。它决定 bgwriter 每轮「打算」腾出多少可复用页：估得准就少写，估小了就会追不上。

### bgwriter_flush_after

这个容易被忽略：它管的不是「写不写」，而是「写完之后什么时候顺手让操作系统把缓存刷到盘上」。

默认值随平台变——`src/include/pg_config_manual.h:DEFAULT_BACKEND_FLUSH_AFTER` 里 `HAVE_SYNC_FILE_RANGE` 时是 64，否则是 0。

机制在 `src/backend/storage/buffer/bufmgr.c:ScheduleBufferTagForWriteback`：每次写完一页就把 tag 记进待刷列表，攒够 `bgwriter_flush_after` 个就调 `IssuePendingWritebacks()` 排序合并后交给 OS。

注意它是**写回缓存**而不是 `fsync`，对崩溃恢复的持久性承诺没有影响，只影响 OS 层的脏页回吐节奏。

## 源码分析

### 启动

- 主进程fork子进程

```mermaid
graph TB
main-->PostmasterMain-->StartChildProcess-->fork_process-->AuxiliaryProcessMain-->BackgroundWriterMain
```
- 子进程流程

  ```mermaid
  graph TB
  BackgroundWriterMain-->|注册信号|GetCurrentTimestamp-->|分配内存上下文|AllocSetContextCreate-->MemoryContextSwitchTo-->WritebackContextInit-->sigsetjmp-->loop
  ```
  
  ```mermaid
  graph TB
  loop-->ResetLatch-->|处理信号包括退出BgWriter进程|HandleMainLoopInterrupts-->BgBufferSync-->pgstat_report_bgwriter-->FirstCallSinceLastCheckpoint-->WaitLatch-->|处理磁盘请求|loop
  ```
  
  sigsetjmp会保存目前堆栈环境，然后将目前的地址作一个记号。而在程序其他地方调用siglongjmp()时便会直接跳到这个记号位置，然后还原堆栈，继续程序的执行。 返回0时代表已经做好记号上，若返回非0则代表由siglongjmp（）跳转回来。

（原文这条启动链写的是 `...-->AuxiliaryProcessMain-->BackgroundWriterMain`，PG 18 里实际是 `postmaster_child_launch()` 查 `child_process_kinds` 这张分派表后直接调 `BackgroundWriterMain()`。）

`AuxiliaryProcessMainCommon()` 是在 `BackgroundWriterMain()` 内部第一句调的，见 `src/backend/postmaster/bgwriter.c:BackgroundWriterMain`。

postmaster 在进入运行态时会把 checkpointer 和 bgwriter 这两个子进程都拉起来（`src/backend/postmaster/postmaster.c:LaunchMissingBackgroundProcesses`）：

```c
// src/backend/postmaster/postmaster.c:3305-3312
	if (pmState == PM_RUN || pmState == PM_RECOVERY ||
		pmState == PM_HOT_STANDBY || pmState == PM_STARTUP)
	{
		if (CheckpointerPMChild == NULL)
			CheckpointerPMChild = StartChildProcess(B_CHECKPOINTER);
		if (BgWriterPMChild == NULL)
			BgWriterPMChild = StartChildProcess(B_BG_WRITER);
	}
```

两者是并列的，不是嵌套。真正的分派发生在这张静态表里：

```c
// src/backend/postmaster/launch_backend.c:199-201
	[B_BG_WRITER] = {"bgwriter", BackgroundWriterMain, true},
	[B_CHECKPOINTER] = {"checkpointer", CheckpointerMain, true},
	[B_IO_WORKER] = {"io_worker", IoWorkerMain, true},
```

头文件也没跟着拆——`src/include/postmaster/bgwriter.h` 的注释直说了「there is a separate process, but we did not bother to split this header」，两个进程的导出符号都还在这一个头里（`BackgroundWriterMain`）。

所以 PG 18 里**没有** `checkpointer.h` 这类文件，找头文件时别按文件名猜。

### 写文件

  ```mermaid
  graph TB
  BgBufferSync-->SyncOneBuffer-->FlushBuffer-->|写xlog文件|XLogFlush-->XLogWrite-->XLogFileInit-->XLogFileOpen-->pg_pwrite
  FlushBuffer-->|写数据文件|smgropen-->smgrwrite
  ```

入口在 `src/backend/postmaster/bgwriter.c:BackgroundWriterMain`。真正干活的是 `for (;;)` 里的这几步：

```c
// src/backend/postmaster/bgwriter.c:223-251
	for (;;)
	{
		bool		can_hibernate;
		int			rc;

		/* Clear any already-pending wakeups */
		ResetLatch(MyLatch);

		ProcessMainLoopInterrupts();

		/*
		 * Do one cycle of dirty-buffer writing.
		 */
		can_hibernate = BgBufferSync(&wb_context);

		/* Report pending statistics to the cumulative stats system */
		pgstat_report_bgwriter();
		pgstat_report_wal(true);

		if (FirstCallSinceLastCheckpoint())
		{
			/*
			 * After any checkpoint, free all smgr objects.  Otherwise we
			 * would never do so for dropped relations, as the bgwriter does
			 * not process shared invalidation messages or call
			 * AtEOXact_SMgr().
			 */
			smgrdestroyall();
		}
```

四件事按顺序做：

1. `ResetLatch(MyLatch)` 加 `ProcessMainLoopInterrupts()`：清掉攒着的信号，处理 SIGHUP 配置重载之类的请求。
2. `BgBufferSync(&wb_context)`：本轮脏页回写，返回值决定要不要进入低功耗休眠。
3. `pgstat_report_bgwriter()`：把本轮累计的 `buffers_clean`、`maxwritten_clean`、`buffers_alloc` 报进累积统计。
4. `FirstCallSinceLastCheckpoint()`：检查点刚做完时 `smgrdestroyall()`，把 smgr 缓存对象全释放掉——否则已 drop 的关系会一直占着 smgr 句柄。

然后进 `WaitLatch()`（`src/backend/postmaster/bgwriter.c:BackgroundWriterMain`）。这里有个容易忽略的细节：超时时间固定就是 `BgWriterDelay`，**bgwriter 是定时醒的，不是被事件驱动的**。

源码注释里也明说了，反馈控制回路期望 `BgBufferSync()` 大概每 `BgWriterDelay` 毫秒被调一次，跑偏太多控制效果会失真。

bgwriter 还兼了一件跟回写无关的活：定期打 `xl_running_xacts`（`src/backend/postmaster/bgwriter.c:BackgroundWriterMain`），让复制端更快进入一致状态，也顺带更频繁地清理 KnownXids 之类的资源。

挑 bgwriter 干这活是因为它是唯一一个「定时回到主循环」的进程——checkpointer 一旦开始做检查点就基本不在主循环里待着。间隔由 `LOG_SNAPSHOT_INTERVAL_MS` 控制，15 秒（`src/backend/postmaster/bgwriter.c:LOG_SNAPSHOT_INTERVAL_MS`）。

### BgBufferSync：脏页回写的反馈控制

`BgBufferSync()` 定义在 `src/backend/storage/buffer/bufmgr.c:BgBufferSync`。它不是「每轮从头扫到尾」，而是一个带滑动均值的反馈控制回路：先估算「上一轮到现在后端申请了多少 buffer」，再据此决定这一轮写多少。

分配速度的平滑处理是「快涨慢跌」（`src/backend/storage/buffer/bufmgr.c:BgBufferSync`）：

```c
// src/backend/storage/buffer/bufmgr.c:3805-3816
	/*
	 * Track a moving average of recent buffer allocations.  Here, rather than
	 * a true average we want a fast-attack, slow-decline behavior: we
	 * immediately follow any increase.
	 */
	if (smoothed_alloc <= (float) recent_alloc)
		smoothed_alloc = recent_alloc;
	else
		smoothed_alloc += ((float) recent_alloc - smoothed_alloc) /
			smoothing_samples;

	/* Scale the estimate by a GUC to allow more aggressive tuning. */
```

`smoothed_alloc` 是分配速度的滑动均值，`bgwriter_lru_multiplier` 乘上去得到 `upcoming_alloc_est`——本轮要腾出的可复用页目标数。

紧接着还有一道兜底：即使系统很闲，`min_scan_buffers` 也会保证每轮至少扫一点，让整个 buffer pool 在空闲期后也基本是干净的（`src/backend/storage/buffer/bufmgr.c:BgBufferSync`）。

真正的扫描循环在 `src/backend/storage/buffer/bufmgr.c:BgBufferSync`：

```c
// src/backend/storage/buffer/bufmgr.c:3851-3886
	/*
	 * Now write out dirty reusable buffers, working forward from the
	 * next_to_clean point, until we have lapped the strategy scan, or cleaned
	 * enough buffers to match our estimate of the next cycle's allocation
	 * requirements, or hit the bgwriter_lru_maxpages limit.
	 */

	num_to_scan = bufs_to_lap;
	num_written = 0;
	reusable_buffers = reusable_buffers_est;

	/* Execute the LRU scan */
	while (num_to_scan > 0 && reusable_buffers < upcoming_alloc_est)
	{
		int			sync_state = SyncOneBuffer(next_to_clean, true,
											   wb_context);

		if (++next_to_clean >= NBuffers)
		{
			next_to_clean = 0;
			next_passes++;
		}
		num_to_scan--;

		if (sync_state & BUF_WRITTEN)
		{
			reusable_buffers++;
			if (++num_written >= bgwriter_lru_maxpages)
			{
				PendingBgWriterStats.maxwritten_clean++;
				break;
			}
		}
		else if (sync_state & BUF_REUSABLE)
			reusable_buffers++;
	}
```

三个退出条件是「或」关系：扫到了策略点的位置（`bufs_to_lap` 用完）、可复用页攒够了 `upcoming_alloc_est`、或者写满了 `bgwriter_lru_maxpages`。

注意 `SyncOneBuffer(next_to_clean, true, wb_context)` 的第二个参数是 `true`，意思是**跳过最近用过的页**——那些页马上还要用，写出去是白费 IO。

整个回路可以画成：

```mermaid
graph TB
  A[StrategySyncStart 取分配计数] --> B[recent_alloc 进滑动均值 smoothed_alloc]
  B --> C["upcoming_alloc_est = smoothed_alloc × bgwriter_lru_multiplier"]
  C --> D{够了没有}
  D -->|不够| E[从 next_to_clean 往前扫 SyncOneBuffer]
  E --> F{写了 bgwriter_lru_maxpages 了吗}
  F -->|是| G[记 maxwritten_clean 并收工]
  F -->|否| D
  D -->|够了| H[返回可休眠标记]
```

### 什么时候 bgwriter 会退化成「只按需写出」

有两条路径，都值得单独盯。

#### 把 bgwriter_lru_maxpages 设成 0

这是最干脆的一种：直接关掉后台回写，脏页只在后端自己需要腾 buffer 时才写。`src/backend/storage/buffer/bufmgr.c:BgBufferSync`：

```c
// src/backend/storage/buffer/bufmgr.c:3692-3703

	/* Report buffer alloc counts to pgstat */
	PendingBgWriterStats.buf_alloc += recent_alloc;

	/*
	 * If we're not running the LRU scan, just stop after doing the stats
	 * stuff.  We mark the saved state invalid so that we can recover sanely
	 * if LRU scan is turned back on later.
	 */
	if (bgwriter_lru_maxpages <= 0)
	{
		saved_info_valid = false;
		return true;
```

`saved_info_valid = false` 是关键——把扫描状态清掉，下次改回非 0 时能从策略点重新起步，不会用陈旧的密度估计算出离谱的目标。代价很实在：所有写盘压力回到业务后端，尾延迟和 checkpoint 期间的 I/O 尖峰都会变差。除非有非常明确的理由（比如整个实例就是只读、或者外挂了自管的写回方案），不建议这么设。

#### 低功耗休眠（hibernation）

`BgBufferSync()` 的返回值 `can_hibernate` 为真，表示「策略点已经被扫过一圈，且这一轮没有新的 buffer 分配」（`bufmgr.c:BgBufferSync`）。连续两轮都为真时，bgwriter 进入长睡眠（`src/backend/postmaster/bgwriter.c:BackgroundWriterMain`）：

```c
// src/backend/postmaster/bgwriter.c:329-340
		if (rc == WL_TIMEOUT && can_hibernate && prev_hibernate)
		{
			/* Ask for notification at next buffer allocation */
			StrategyNotifyBgWriter(MyProcNumber);
			/* Sleep ... */
			(void) WaitLatch(MyLatch,
							 WL_LATCH_SET | WL_TIMEOUT | WL_EXIT_ON_PM_DEATH,
							 BgWriterDelay * HIBERNATE_FACTOR,
							 WAIT_EVENT_BGWRITER_HIBERNATE);
			/* Reset the notification request in case we timed out */
			StrategyNotifyBgWriter(-1);
		}
```

休眠时长是 `bgwriter_delay * HIBERNATE_FACTOR`，`HIBERNATE_FACTOR` 固定 50（`src/backend/postmaster/bgwriter.c:HIBERNATE_FACTOR`），也就是默认 200ms × 50 = 10 秒。

醒来靠两件事：一是 `WaitLatch` 超时，二是后端申请 buffer 时把它的 latch 叫醒——`StrategyNotifyBgWriter(MyProcNumber)` 登记通知，`StrategyGetBuffer()` 在 `src/backend/storage/buffer/freelist.c:StrategyGetBuffer` 读到登记值就 `SetLatch()`。

源码注释里也点明了这里有个竞态：bgwriter 可能刚看到分配计数为零、还没登记通知，就有后端申请了 buffer。缓解办法是要求连续两轮都判休眠才真休眠，而且不无限期休眠——这正是 `prev_hibernate` 这个变量的作用。

### 检查点与脏页上限的关系：CheckPointBuffers 走的是另一条路

这是本篇最容易搞混的地方。检查点要写出的脏页，**不是** bgwriter 写的，而是 checkpointer 自己写的。

`CheckPointGuts()` 里把主缓冲池的刷出交给 `CheckPointBuffers(flags)`（`src/backend/access/transam/xlog.c:CheckPointGuts`）：

```c
// src/backend/access/transam/xlog.c:7546-7562
CheckPointGuts(XLogRecPtr checkPointRedo, int flags)
{
	CheckPointRelationMap();
	CheckPointReplicationSlots(flags & CHECKPOINT_IS_SHUTDOWN);
	CheckPointSnapBuild();
	CheckPointLogicalRewriteHeap();
	CheckPointReplicationOrigin();

	/* Write out all dirty data in SLRUs and the main buffer pool */
	TRACE_POSTGRESQL_BUFFER_CHECKPOINT_START(flags);
	CheckpointStats.ckpt_write_t = GetCurrentTimestamp();
	CheckPointCLOG();
	CheckPointCommitTs();
	CheckPointSUBTRANS();
	CheckPointMultiXact();
	CheckPointPredicate();
	CheckPointBuffers(flags);

```

`CheckPointBuffers()` 在 `src/backend/storage/buffer/bufmgr.c:CheckPointBuffers`，它转手调 `BufferSync(flags)`。

由 checkpointer 逐个 `SyncOneBuffer(buf_id, false, &wb_context)`（`src/backend/storage/buffer/bufmgr.c:BufferSync`）。

两条路的关键差别在 `SyncOneBuffer()` 的第二个参数：

```c
// src/backend/storage/buffer/bufmgr.c:3961-3973
	buf_state = LockBufHdr(bufHdr);

	if (BUF_STATE_GET_REFCOUNT(buf_state) == 0 &&
		BUF_STATE_GET_USAGECOUNT(buf_state) == 0)
	{
		result |= BUF_REUSABLE;
	}
	else if (skip_recently_used)
	{
		/* Caller told us not to write recently-used buffers */
		UnlockBufHdr(bufHdr, buf_state);
		return result;
	}

```

|  | bgwriter | checkpointer |
| --- | --- | --- |
| 入口 | `BgBufferSync()`（`src/backend/storage/buffer/bufmgr.c:BgBufferSync`） | `BufferSync()` → `CheckPointBuffers()`（`src/backend/storage/buffer/bufmgr.c:CheckPointBuffers`） |
| `skip_recently_used` | `true`，跳过最近用过的页 | `false`，不跳过 |
| 扫哪些页 | 从策略点起，按估算目标扫一段 | 全池扫一遍带 `BM_CHECKPOINT_NEEDED` 标记的页，按表空间排序以摊平 I/O |
| 有页数上限吗 | 有，`bgwriter_lru_maxpages` | 没有上限，**检查点必须写完所有标记过的脏页** |

所以「检查点的脏页数上限」这个说法在 PG 18 上是不成立的：检查点没有页数上限，只有时间预算。

这个预算由 `checkpoint_completion_target` 控制。`IsCheckpointOnSchedule()` 拿当前进度和「已用时间 / `checkpoint_timeout`」「已写 WAL 段数 / `CheckPointSegments`」两条线比。

超前就在 `CheckpointWriteDelay()` 里那 100 毫秒的 `WaitLatch`（`src/backend/postmaster/checkpointer.c:CheckpointWriteDelay`）睡一下，让 I/O 摊开；落后了就赶紧写。

检查点节奏本身由 checkpointer 决定。超时触发在 `src/backend/postmaster/checkpointer.c:CheckpointerMain`（`CHECKPOINT_CAUSE_TIME`）。

WAL 写满 `max_wal_size` 时由 `XLogCheckpointNeeded()` → `RequestCheckpoint(CHECKPOINT_CAUSE_XLOG)` 触发（`src/backend/access/transam/xlog.c:XLogWrite`）。

两者在 `pg_stat_checkpointer` 里分别落到 `num_timed` 和 `num_requested`。

调高上限不一定能多写一页。让[后台写脏页](/labs/postgresql/#bgwriter)扫过两个不能清理的页，对照扫描位置和实际写出量。

## 怎么观察与验证

先看进程活着没有、状态是什么：

```sql
SELECT pid, backend_type, state, wait_event_type, wait_event,
       now() - query_start AS age
FROM pg_stat_activity
WHERE backend_type IN ('bgwriter', 'checkpointer', 'walwriter');
```

`wait_event` 是 `BgWriterMain` 还是 `BgWriterHibernate`，能直接看出它是在正常轮询还是已经在休眠。

PG 18 的 `BgWriterMain` 和 `BgWriterHibernate` 是两个不同的 wait event（见 `BackgroundWriterMain()` 和 `src/backend/postmaster/bgwriter.c:BackgroundWriterMain`）。

再看累计指标。PG 18 的 `pg_stat_bgwriter` 只剩三个计数（`src/backend/catalog/system_views.sql:pg_stat_get_bgwriter_buf_written_clean`）：

```sql
SELECT buffers_clean, maxwritten_clean, buffers_alloc FROM pg_stat_bgwriter;
```

`maxwritten_clean` 是最重要的那个：它在涨，说明单轮写满了 `bgwriter_lru_maxpages` 还没写够，后端开始自己写脏页了。

检查点那边：

```sql
SELECT num_timed, num_requested, num_done,
       write_time, sync_time, buffers_written
FROM pg_stat_checkpointer;
```

`write_time` 明显大于 `sync_time`，说明时间花在写数据而不是 fsync 上，此时调 `checkpoint_completion_target` 比调 `bgwriter_*` 更对症。

要确认某次检查点的细节，开 `log_checkpoints` 看重启日志里的 `checkpoint complete:` 那行（格式定义在 `src/backend/access/transam/xlog.c:LogCheckpointEnd`），里面有写出的 buffer 数、write/sync 耗时、distance 与 estimate 的对比。

想在 gdb 里直接看控制回路的中间量，带调试符号编译的 PG 可以在 `BgBufferSync()` 上打断点，看 `smoothed_alloc`、`upcoming_alloc_est`、`num_written` 这几个局部变量随轮次怎么变：

```bash
gdb -p $(head -1 $PGDATA/postmaster.pid)
(gdb) b BgBufferSync
(gdb) c
(gdb) p smoothed_alloc
(gdb) p upcoming_alloc_est
(gdb) p num_written
```

## 取舍与代价

**反馈控制 vs 固定扫描。** 相比「每轮固定扫 N 页」这种朴素做法，反馈控制的好处是不会在空闲系统上白扫、也不会在突发负载后追不上；代价是它天然滞后一轮——`smoothed_alloc` 是滑动均值，突发流量要等估计值爬上来才加大写盘力度，所以高负载尖峰的第一轮往往靠后端自己顶上去。

**后台写 vs 后端自己写。** 让后端写脏页最简单，代码路径最短，代价是 fsync 和 write 的时机会散落在各个后端上，I/O 不可预测，尾延迟直接受磁盘抖动影响。bgwriter 的价值就是把后台写集中起来，用 `bgwriter_delay` 把 I/O 摊平成可预期的节奏。

**拆分进程的代价。** PG 18 把 checkpointer 独立出来，好处是检查点期间 bgwriter 不会卡在 `BufferSync()` 里出不来——回写节奏不再被检查点打断。

代价是多了一个常驻进程和一份共享内存结构（`CheckpointerShmemInit()`，`src/backend/postmaster/checkpointer.c:CheckpointerShmemInit`）。对极小规格的实例，这个开销可以忽略；对超大实例，收益则很明显。

**该调哪个参数。** 想让后端少写点 → 调大 `bgwriter_lru_multiplier`；想让单轮写盘更保守、别抢检查点的 I/O → 调小 `bgwriter_lru_maxpages`；想让回写更跟得上 → 调大 `bgwriter_lru_maxpages` 或调小 `bgwriter_delay`。不建议只盯着 `bgwriter_delay` 调——它是节拍，不是力度。

## 坑与校验

1. **别照抄 PG 16/17 的说法。** 「bgwriter 兼做检查点」在 PG 9.2 之后就不成立了，PG 18 连代码文件都拆成了 `src/backend/postmaster/bgwriter.c` 和 `src/backend/postmaster/checkpointer.c`。写监控脚本时注意区分 `backend_type` 为 `bgwriter` 和 `checkpointer` 的两个 pid。
2. **`bgwriter_lru_maxpages = 0` 不是「调小」而是「关掉」。** GUC 的说明字符串直说了 "0 disables background writing"（`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`）。设成 0 之后脏页全靠后端按需写，性能画像会完全变样。
3. **`maxwritten_clean` 上涨要当回事。** 它是「bgwriter 没跟上」的唯一直接信号，别只盯着 `buffers_clean` 看总量——总量一直在涨，看不出追不追得上。
4. **`bgwriter_delay` 不是越大越省电。** 它同时是反馈回路的节拍和 `min_scan_buffers` 的除数，调太大会让空闲期的兜底扫描变得非常稀疏。
5. **验证顺序。** 先用 `pg_stat_activity` 确认进程在 `BgWriterMain` 而不是 `BgWriterHibernate` 上待着（休眠态是正常的，别误判成卡死），再用 `pg_stat_bgwriter` 的 `maxwritten_clean` 判断力度，最后才用 `log_checkpoints` 里的 write/sync 耗时核对整体效果。

## 小结

PG 18 的 bgwriter 是一个**定时醒、无状态、纯后台**的脏页回写进程：每 `bgwriter_delay` 毫秒醒一次，用 `BgBufferSync()` 里的滑动均值反馈控制估算本轮该写多少脏页，写满 `bgwriter_lru_maxpages` 就收工并记 `maxwritten_clean`。

它跟 checkpointer 是两码事——检查点的脏页由 checkpointer 自己通过 `CheckPointBuffers()` 全量写出，没有页数上限，只有 `checkpoint_completion_target` 管的时间预算。

调参的正确顺序是：先确认 `maxwritten_clean` 有没有涨，再决定动 `bgwriter_lru_multiplier`（力度）还是 `bgwriter_lru_maxpages`（上限），最后才考虑 `bgwriter_delay`（节拍）。
