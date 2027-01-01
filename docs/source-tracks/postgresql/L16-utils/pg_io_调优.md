---
description: "PostgreSQL 18 的 I/O 调优：一次读与一次写在源码里的完整路径，shared_buffers、io_method、wal_level、checkpoint_completion_target 等旋钮的作用与默认值，以及用 pg_stat_io 区分读慢、写慢、存储慢的实测顺序。"
---
# pg_io_调优

本文要解决的是「PostgreSQL 的 I/O 调优到底该从哪儿下手」这个问题。

调优最容易走偏的地方，是**先动参数、后找原因**。这篇反过来：先把一次读、一次写在源码里的完整路径摊开，把每个旋钮对应到路径上的具体位置，最后给出「先测量、再分类、后调参」的顺序。

读完你应该能回答两个问题：一次查询的读、一次提交的写，分别卡在哪一层；以及看到 I/O 慢的时候，先看哪张统计表、先动哪个参数。

## 适用范围与前提

本文针对 PostgreSQL 18.x，源码基线 `REL_18_7`（commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`），文中每个行号都在这棵树上核对过。

PG 18 重写过读路径，引入了 `StartReadBuffer` / `WaitReadBuffers` 拆分与异步 I/O 框架。PG 17 及更早版本的 `bufmgr.c` 结构不同，本文锚点不适用于 17 及以下。

另外本文讨论的是**单实例、常规缓冲池**场景。临时表走 local buffer、`debug_io_direct` 直写（PG 18 里它属于 `DEVELOPER_OPTIONS`，不是生产旋钮）、以及流复制备库的 WAL 预取各有独立路径，结论不能直接外推。

## 读路径：一页数据怎么进共享缓冲区

自上而下是入口、分发、缓冲池、存储管理层、文件层、系统调用。每一层能优化的东西完全不同。

| 层 | 位置 | 职责 | 这一层的旋钮 |
| --- | --- | --- | --- |
| 入口 | `src/backend/storage/buffer/bufmgr.c:ReadBuffer` | `ReadBuffer()` → `ReadBufferExtended()` | 读模式 `RBM_*` |
| 分发 | `src/backend/storage/buffer/bufmgr.c:ReadBuffer_common` | `ReadBuffer_common()` 判命中 | — |
| 缓冲池 | `src/backend/storage/buffer/bufmgr.c:BufferAlloc` | `BufferAlloc()` 查哈希表 | `shared_buffers` |
| 存储管理 | `src/backend/storage/smgr/smgr.c:smgrreadv` | `smgrreadv()` 切分请求 | `io_combine_limit` |
| 文件层 | `src/backend/storage/smgr/md.c:mdreadv` | `mdreadv()` 组 iovec | `debug_io_direct`（开发者选项） |
| 系统调用 | `src/backend/storage/file/fd.c:FileReadV` | `FileReadV()` → `pg_preadv()` | 只能换存储 |

入口只做一件事：把请求转交给统一实现。

```c
// src/backend/storage/buffer/bufmgr.c:804-819
inline Buffer
ReadBufferExtended(Relation reln, ForkNumber forkNum, BlockNumber blockNum,
				   ReadBufferMode mode, BufferAccessStrategy strategy)
{
	Buffer		buf;

	/*
	 * Read the buffer, and update pgstat counters to reflect a cache hit or
	 * miss.  The other-session temp-relation check is enforced by
	 * ReadBuffer_common().
	 */
	buf = ReadBuffer_common(reln, RelationGetSmgr(reln), 0,
							forkNum, blockNum, mode, strategy);

	return buf;
}
```

`ReadBuffer_common()` 里有一处很容易被忽略的设计：它默认把这次读标记成「立即等待」。

```c
// src/backend/storage/buffer/bufmgr.c:1247-1259
	flags = READ_BUFFERS_SYNCHRONOUSLY;
	if (mode == RBM_ZERO_ON_ERROR)
		flags |= READ_BUFFERS_ZERO_ON_ERROR;
	operation.smgr = smgr;
	operation.rel = rel;
	operation.persistence = persistence;
	operation.forknum = forkNum;
	operation.strategy = strategy;
	if (StartReadBuffer(&operation,
						&buffer,
						blockNum,
						flags))
		WaitReadBuffers(&operation);
```

也就是说，单页读**不会**走异步 I/O，因为立刻要等，异步只会多一次派发开销。真正吃满并发的是顺序扫描 / 索引扫描里成批推进的读。

命中与否在 `BufferAlloc()` 里决定，靠一张哈希表（buffer mapping table）：

```c
// src/backend/storage/buffer/bufmgr.c:2033-2036
	/* see if the block is in the buffer pool already */
	LWLockAcquire(newPartitionLock, LW_SHARED);
	existing_buf_id = BufTableLookup(&newTag, newHash);
	if (existing_buf_id >= 0)
```

没命中就要真去读。PG 18 的读路径是「可合并 + 可异步」的：`smgrreadv()` 一次能拿若干页，`mdreadv()` 把它变成 iovec，最后落到 `preadv`。

```c
// src/backend/storage/smgr/md.c:893-894
			nbytes = FileReadV(v->mdfd_vfd, iov, iovcnt, seekpos,
							   WAIT_EVENT_DATA_FILE_READ);
```

```c
// src/backend/storage/file/fd.c:2187-2190
retry:
	pgstat_report_wait_start(wait_event_info);
	returnCode = pg_preadv(vfdP->fd, iov, iovcnt, offset);
	pgstat_report_wait_end();
```

### 纠错：`ReadRecentBuffer` 不在普通读路径上

常见说法是「读未命中时先 `ReadRecentBuffer` 预读」。这在 PG 18 里不成立。

`ReadRecentBuffer()` 定义在 `src/backend/storage/buffer/bufmgr.c:ReadRecentBuffer`，全树只有一个调用点：`src/backend/access/transam/xlogutils.c:XLogReadBufferExtended`，即 WAL 重做（redo）路径的快速通道。

```c
// src/backend/access/transam/xlogutils.c:494-501
	/* Do we have a clue where the buffer might be already? */
	if (BufferIsValid(recent_buffer) &&
		mode == RBM_NORMAL &&
		ReadRecentBuffer(rlocator, forknum, blkno, recent_buffer))
	{
		buffer = recent_buffer;
		goto recent_buffer_fast_path;
	}
```

它省的是 redo 时的 buffer mapping 查表，不是普通查询的预读。

真正的读-ahead 走另一条线，四层依次是：

| 层 | 位置 | 干什么 |
| --- | --- | --- |
| 缓冲池 | `src/backend/storage/buffer/bufmgr.c:PrefetchSharedBuffer` | `PrefetchSharedBuffer()` 判断要不要预读 |
| 存储管理 | `src/backend/storage/smgr/smgr.c:smgrprefetch` | `smgrprefetch()` 派发到文件层 |
| 文件层 | `src/backend/storage/smgr/md.c:mdprefetch` | `mdprefetch()` 按段边界切分 |
| 系统调用 | `src/backend/storage/file/fd.c:FilePrefetch` | `FilePrefetch()` → `posix_fadvise(POSIX_FADV_WILLNEED)` |

```c
// src/backend/storage/buffer/bufmgr.c:586-600
	/* If not in buffers, initiate prefetch */
	if (buf_id < 0)
	{
#ifdef USE_PREFETCH
		/*
		 * Try to initiate an asynchronous read.  This returns false in
		 * recovery if the relation file doesn't exist.
		 */
		if ((io_direct_flags & IO_DIRECT_DATA) == 0 &&
			smgrprefetch(smgr_reln, forkNum, blockNum, 1))
		{
			result.initiated_io = true;
		}
#endif							/* USE_PREFETCH */
	}
```

注意这段代码在 `#ifdef USE_PREFETCH` 里。`USE_PREFETCH` 由 `USE_POSIX_FADVISE` 派生（`src/include/pg_config_manual.h:USE_PREFETCH`），平台不提供 `posix_fadvise()` 时这段就不编译，预读等于没有。

## 写路径：脏页怎么变成磁盘上的字节

写要分两条线看：**数据文件**和 **WAL**。两者的顺序不同，但靠 WAL 规则保证一致。

### 数据文件这条线

脏页留在共享缓冲区里，谁来刷？两个进程：

- `bgwriter`：只管**回写脏页**，主循环在 `src/backend/postmaster/bgwriter.c:BackgroundWriterMain`，每轮调 `BgBufferSync()`。

```c
// src/backend/postmaster/bgwriter.c:233-236
		/*
		 * Do one cycle of dirty-buffer writing.
		 */
		can_hibernate = BgBufferSync(&wb_context);
```

- `checkpointer`：只管**检查点**，代码在 `src/backend/postmaster/checkpointer.c`，通过 `CheckPointBuffers()`（`src/backend/storage/buffer/bufmgr.c:CheckPointBuffers`）调用 `BufferSync()`。

这里要纠一个流传很广的说法：**bgwriter 与 checkpointer 拆成两个进程是 PostgreSQL 9.2 的事，不是 PG 18 的变更**。PG 18 只是把 `io_method` 相关的异步写接了进来，两者的分工从 9.2 起就没变过。

检查点刷脏页时有一个重要差别：只写「检查点开始那一瞬间是脏的」页，而不是把期间新弄脏的页也写掉。

```c
// src/backend/storage/buffer/bufmgr.c:3387-3389
	if (!((flags & (CHECKPOINT_IS_SHUTDOWN | CHECKPOINT_END_OF_RECOVERY |
					CHECKPOINT_FLUSH_ALL))))
		mask |= BM_PERMANENT;
```

`BufferSync()` 会先给这些页打上 `BM_CHECKPOINT_NEEDED` 标记，再逐页写。标记的作用是让后台写进程知道哪些页已经被检查点覆盖，避免重复写。

### WAL 这条线

WAL 由独立的 `walwriter` 进程（`src/backend/postmaster/walwriter.c:WalWriterMain`）周期性调 `XLogBackgroundFlush()`（`src/backend/access/transam/xlog.c:XLogBackgroundFlush`）刷出去。

业务提交走 `XLogFlush()`（`src/backend/access/transam/xlog.c:XLogFlush`）。它的第一件事是看是不是已经刷过了：

```c
// src/backend/access/transam/xlog.c:2796-2798
	/* Quick exit if already known flushed */
	if (record <= LogwrtResult.Flush)
		return;
```

这段「已经刷过就直接返回」是组提交（group commit）的地基：一批并发提交里，只有第一个真正去做 `write` + `fsync`，其余的发现 `Flush` 已经覆盖了它们的 LSN 就直接返回。

WAL 记录由 `XLogInsertRecord()`（`src/backend/access/transam/xlog.c:XLogInsertRecord`）写入 WAL 缓冲区。注意它在 `xlog.c` 而不是 `xloginsert.c`，后者只负责组装记录数据。

### WAL 与数据文件的先后：靠 full_page_writes 兜底

WAL 规则是「先写日志，再写数据」。但检查点之后第一次改某页时，如果直接写数据页而中途断电，就可能出现**块折断**（torn page）——页头是新的、页体是旧的。

`full_page_writes` 的做法是：检查点之后第一次修改某页时，把**整页镜像写进 WAL**。恢复时如果发现块折断，就用这个镜像重做整页。这是写放大换一致性，默认 `on`（`src/backend/utils/misc/guc_tables.c:ConfigureNamesBool`）。

原文里写「将整个页面写到 WAL 里面」，方向是对的，但容易读成「页面写到 WAL 文件」，准确说法是**整页镜像作为一条 WAL 记录写进 WAL 流**。

`wal_init_zero`（默认 `on`，`src/backend/utils/misc/guc_tables.c:ConfigureNamesBool`）是另一件事：新建 WAL 文件时先铺零而不是留着旧内容，避免恢复时读到不属于本次时间线的残页。

## 读侧的旋钮

| 参数 | 默认值 | 定义位置 | 管什么 |
| --- | --- | --- | --- |
| `shared_buffers` | 16384 块（BLCKSZ=8KB 时约 128MB） | `src/backend/utils/misc/guc_tables.c:ConfigureNamesInt` | 共享缓冲区页数 |
| `effective_io_concurrency` | 16 | 同上 | 同时在飞的 I/O 数 |
| `io_method` | `worker` | `src/backend/utils/misc/guc_tables.c:ConfigureNamesEnum` | 异步 I/O 的执行方式 |
| `io_max_concurrency` | -1（自动） | `ConfigureNamesInt` | 单进程并发 I/O 上限 |
| `io_combine_limit` | 128KB / BLCKSZ | `src/include/storage/bufmgr.h:DEFAULT_IO_COMBINE_LIMIT` | 单次 I/O 合并多少页 |
| `work_mem` | 4MB | `ConfigureNamesInt` | 排序/哈希落盘阈值 |
| `temp_file_limit` | -1（不限） | `ConfigureNamesInt` | 单进程临时文件上限 |

### 纠错：`effective_io_concurrency` 没有被 `io_method` 取代

PG 18 引入了异步 I/O 框架，`io_method` 有三种取值：

```c
// src/backend/storage/aio/aio.c:63-71
/* Options for io_method. */
const struct config_enum_entry io_method_options[] = {
	{"sync", IOMETHOD_SYNC, false},
	{"worker", IOMETHOD_WORKER, false},
#ifdef IOMETHOD_IO_URING_ENABLED
	{"io_uring", IOMETHOD_IO_URING, false},
#endif
	{NULL, 0, false}
};
```

但 `effective_io_concurrency` **仍然存在且未废弃**：

```c
// src/backend/utils/misc/guc_tables.c:3257-3269
	{
		{"effective_io_concurrency",
			PGC_USERSET,
			RESOURCES_IO,
			gettext_noop("Number of simultaneous requests that can be handled efficiently by the disk subsystem."),
			gettext_noop("0 disables simultaneous requests."),
			GUC_EXPLAIN
		},
		&effective_io_concurrency,
		DEFAULT_EFFECTIVE_IO_CONCURRENCY,
		0, MAX_IO_CONCURRENCY,
		NULL, NULL, NULL
	},
```

两者的关系不是「取代」，而是「一个定并发度、一个定执行机制」。PG 18 里 `effective_io_concurrency` 的主要消费者换成了新的 read stream：

```c
// src/backend/storage/aio/read_stream.c:578-585
		/*
		 * Avoid circularity while trying to look up tablespace settings or
		 * before spccache.c is ready.
		 */
		max_ios = effective_io_concurrency;
	}
	else if (flags & READ_STREAM_MAINTENANCE)
		max_ios = get_tablespace_maintenance_io_concurrency(tablespace_id);
```

`io_max_concurrency` 默认 -1，PG 18 会按 `shared_buffers` 与连接数算一个自动值（`src/backend/storage/aio/aio_init.c:AioChooseMaxConcurrency` 的 `AioChooseMaxConcurrency()`，上限 64）。它改的是 AIO 框架里每个进程能同时持有多少个 AIO 句柄。

### `shared_buffers` 与 OS 页缓存：双重缓存

PostgreSQL 的共享缓冲区和操作系统的页缓存是**两层**独立的缓存。同一页可能同时存在于两处，于是有两次拷贝、两次可能的失效。

调 `shared_buffers` 时的取舍很清楚：

- 调**大**：`shared_buffers` 装得下热点集时，命中率高，OS 拷贝少；但内存占用大，且一旦工作集超过它，多出来的切换成本会体现为「读放大」。
- 调**小**（比如 2GB 的机器给 128MB）：把缓存交给 OS。OS 的页缓存是全局的，多实例共享同一份文件缓存更划算，PG 的 `shared_buffers` 只当第二级。但双层缓存的拷贝成本仍在。

一个常见误区是「`shared_buffers` 应该设成总内存的 25%」。这个经验来自 PG 9.x 时代（那时 OS 页缓存很不可靠）。今天更实用的判断是：先量 `pg_stat_io` 的 `hits` 比例，再决定要不要动它。

`shared_buffers` 是 `PGC_POSTMASTER`（`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`），改它必须重启，这是它比其他旋钮难调的原因之一。

### `work_mem` 与 `temp_file_limit`

`work_mem` 不是 I/O 参数，但它直接决定排序和哈希是留在内存还是**落临时文件**。落盘就是实打实的 I/O，而且是那种又慢又伤的 I/O。

调它的正确姿势是按**单个算子的实际用量**算，而不是按会话数 × 全局值。`work_mem` 是每个 sort / hash 节点各算一份，一个复杂查询可能同时有多个。

`temp_file_limit` 是单进程的临时文件总量上限，默认 -1 不限。它不是提速参数，是**刹车**：某个查询排序炸了把磁盘写满时，至少不会把整台机器拖垮。生产上建议设成有限值。

## 写侧的旋钮

| 参数 | 默认值 | 定义位置 | 管什么 |
| --- | --- | --- | --- |
| `wal_level` | `replica` | `src/backend/utils/misc/guc_tables.c:ConfigureNamesEnum` | WAL 记多少内容 |
| `max_wal_size` | 64 段（1GB） | `src/backend/utils/misc/guc_tables.c:ConfigureNamesInt` | WAL 体积上限 |
| `min_wal_size` | 5 段（80MB） | 同上 | WAL 回收下限 |
| `checkpoint_timeout` | 300s | 同上 | 检查点时间上限 |
| `checkpoint_completion_target` | 0.9 | `src/backend/utils/misc/guc_tables.c:ConfigureNamesReal` | 检查点摊平比例 |
| `bgwriter_delay` | 200ms | `ConfigureNamesInt` | bgwriter 轮次间隔 |
| `bgwriter_lru_maxpages` | 100 | `ConfigureNamesInt` | 每轮最多刷几页 |
| `bgwriter_lru_multiplier` | 2.0 | `ConfigureNamesReal` | 释放速度的倍数 |
| `bgwriter_flush_after` | 64 块 | `ConfigureNamesInt` | 写多少块后强制回写 |
| `full_page_writes` | on | `src/backend/utils/misc/guc_tables.c:ConfigureNamesBool` | 首次改页写整页镜像 |
| `synchronous_commit` | `on` | `ConfigureNamesEnum` | 提交时是否等 WAL 落盘 |

### `wal_level = minimal` 到底省了什么

`wal_level` 决定 WAL 里记多少内容。`minimal` 是最省的一档，但它省的不是「所有 WAL」，而是**在当前事务里新建或截断的关系的 WAL**。

判断逻辑在 `RelationNeedsWAL()`：

```c
// src/include/utils/rel.h:639-642
#define RelationNeedsWAL(relation)										\
	(RelationIsPermanent(relation) && (XLogIsNeeded() ||				\
	  (relation->rd_createSubid == InvalidSubTransactionId &&			\
	   relation->rd_firstRelfilelocatorSubid == InvalidSubTransactionId)))
```

而 `XLogIsNeeded()` 的定义就是一句比较：

```c
// src/include/access/xlog.h:109
#define XLogIsNeeded() (wal_level >= WAL_LEVEL_REPLICA)
```

所以 `wal_level = minimal` 时，`XLogIsNeeded()` 为假，只有「本事务内刚建的表」会跳过 WAL。已存在表的正常 INSERT/UPDATE **照样写 WAL**。

代价是明确的：`wal_level = minimal` 不能开流复制（`max_wal_senders > 0` 时启动会报错，见 `src/backend/postmaster/postmaster.c:PostmasterMain`）、不能开 `archive_mode`、不能做 PITR。它是「一次性导入场景」的选项，不是通用优化。

### `max_wal_size` 与 `checkpoint_timeout`：两个上限，谁先到谁触发

这两个是**两个独立的上限**，任一先到就触发检查点：

- `checkpoint_timeout`（时间上限）：默认 300 秒，即 5 分钟。
- `max_wal_size`（体积上限）：默认 64 个 WAL 段。

原文说「写满多少个 WAL 时执行 checkpoint」，更准确说是「WAL 累计到 `max_wal_size` 附近」就触发。因为触发阈值不是 `max_wal_size` 本身，而是换算过的段数：

```c
// src/backend/access/transam/xlog.c:2188-2195
	target = (double) ConvertToXSegs(max_wal_size_mb, wal_segment_size) /
		(1.0 + CheckPointCompletionTarget);

	/* round down */
	CheckPointSegments = (int) target;

	if (CheckPointSegments < 1)
		CheckPointSegments = 1;
```

分母里的 `1.0 + CheckPointCompletionTarget` 是关键：检查点自己也要消耗 WAL，所以触发点要提前，留出余量。

调参取向：把 `max_wal_size` 调大、`checkpoint_timeout` 调大，都能拉长检查点间隔、摊薄单次尖峰。但两者拉得太长会让「崩溃后需要重放的 WAL 变多」，恢复时间变长，且 WAL 占用磁盘变多。这是有代价的取舍，不是免费午餐。

`min_wal_size` 则是回收下限：WAL 目录使用量低于它时，旧段会被复用而不是删除。这给突发写入留了缓冲空间，避免「刚删完又要写」造成抖动。

### 纠错：`checkpoint_completion_target` 默认是 0.9 不是 0.5

原文写「默认为 0.5」。PG 18 的默认值是 **0.9**（`src/backend/utils/misc/guc_tables.c:ConfigureNamesReal`），官方文档 `doc/src/sgml/config.sgml` 也写的是 0.9。这个默认值从 PostgreSQL 14 起改的（commit `bbcc4eb2e08`，此前是 0.5）。

它的语义是：检查点写脏页的动作，摊到「两次检查点间隔」的 90% 里完成。

```c
// src/backend/postmaster/checkpointer.c:851-852
	/* Scale progress according to checkpoint_completion_target. */
	progress *= CheckPointCompletionTarget;
```

摊平的具体机制在 `CheckpointWriteDelay()`（`src/backend/postmaster/checkpointer.c:CheckpointWriteDelay`）：每写完一页就算一次进度，如果按比例「提前完成」，就睡 100ms 再继续。

```c
// src/backend/postmaster/checkpointer.c:770-778
 */
void
CheckpointWriteDelay(int flags, double progress)
{
	static int	absorb_counter = WRITES_PER_ABSORB;

	/* Do nothing if checkpoint is being executed by non-checkpointer process */
	if (!AmCheckpointerProcess())
		return;
```

所以：值越高，脏页写得越慢越均匀，尖峰越平；值越低，检查点越早写完，尖峰越陡。官方明确不建议调低。

原文那句「checkpoint_completion_target 设置得越高，写入速度越低，对客户而言体验越好」方向是对的，但补充一点：**过高（接近 1.0）会让检查点拖到下一次触发点**，反而危险。0.9 是官方选的折中。

### bgwriter 的四个参数

- `bgwriter_delay`（200ms）：两次轮次之间的间隔。间隔短，脏页摊得平；间隔长，后台写跟不上，前台就可能因为拿不到干净页而**自己刷脏页**（同步写），延迟直接打到用户查询上。
- `bgwriter_lru_maxpages`（100）：每轮最多刷多少页。设成 0 就是彻底关掉后台写，所有写都落到前台。
- `bgwriter_lru_multiplier`（2.0）：按「最近服务进程申请的缓冲区数 × 这个倍数」估算要腾出多少干净页。
- `bgwriter_flush_after`（64 块）：后台写累计写了这么多块，就强制让 OS 把页缓存写回，限制 OS 侧脏数据量。

`bgwriter_flush_after` 的目的是防止「检查点末尾发 fsync，或 OS 后台批量回写」时突然卡住。代价是更多、更碎的写回。

### `synchronous_commit`

`synchronous_commit = on`（默认）意味着提交时要等 WAL 落盘。关掉它（`off`）或调成 `local` / `remote_write`，提交返回会快很多，但**崩溃时会丢最近若干笔提交**。

这是典型的取舍参数：拿持久性换延迟。它属于「业务能接受丢事务」的场景（比如可以重放的幂等写入），而不是通用优化。

## 检查点为什么会有 I/O 尖峰

一个检查点期间，I/O 压力来自两处叠加：

1. **刷脏页**：`BufferSync()` 把检查点开始时脏的页全部写出去。这是尖峰的主体。
2. **写 WAL**：检查点记录本身、以及检查点期间新产生的 WAL，都要写出去。

如果把所有脏页在极短时间内写完，就会出现一个陡峭的波形：检查点瞬间占满带宽，写完之后又出现一段空闲。业务流量正好撞上尖峰，延迟就炸了。

`checkpoint_completion_target` 就是用来把这个波形摊平的：把写脏页的动作按进度比例摊到整个检查点周期里，让检查点的 I/O 曲线接近一条平线。

机制是「边写边睡」。`CheckpointWriteDelay()` 每次被调用时判断：如果按当前进度早就该完成了，那说明落后于计划，赶紧写；如果还在计划内，就睡 100ms。`IsCheckpointOnSchedule()` 拿进度同时和两个量比：已写入的 WAL 段数、以及已过去的秒数。

## 实测：怎么区分读慢、写慢、存储慢

### `pg_stat_io`：PG 16 引入的 I/O 统计

`pg_stat_io` 是按「进程类型 × 对象 × 上下文」三个维度切分的 I/O 计数。视图定义在 `src/backend/catalog/system_views.sql`：

```sql
-- src/backend/catalog/system_views.sql:1171-1193
CREATE VIEW pg_stat_io AS
SELECT
       b.backend_type,
       b.object,
       b.context,
       b.reads,
       b.read_bytes,
       b.read_time,
       b.writes,
       b.write_bytes,
       b.write_time,
       b.writebacks,
       b.writeback_time,
       b.extends,
       b.extend_bytes,
       b.extend_time,
       b.hits,
       b.evictions,
       b.reuses,
       b.fsyncs,
       b.fsync_time,
       b.stats_reset
FROM pg_stat_get_io() b;
```

底层结构（`src/include/pgstat.h:PgStat_IO`）是一个三维数组，键分别是对象、上下文、操作：

```c
// src/include/pgstat.h:337-341
typedef struct PgStat_IO
{
	TimestampTz stat_reset_timestamp;
	PgStat_BktypeIO stats[BACKEND_NUM_TYPES];
} PgStat_IO;
```

三个维度的取值：

- `backend_type`：`client backend`、`background writer`、`checkpointer`、`walwriter`、`autovacuum worker`、`io worker` 等（名字定义在 `src/backend/utils/init/miscinit.c:GetBackendTypeDesc`）。
- `object`：`relation`、`temp relation`、`wal`（`src/backend/utils/activity/pgstat_io.c:pgstat_get_io_object_name`）。
- `context`：`normal`、`bulkread`、`bulkwrite`、`vacuum`、`init`（`src/backend/utils/activity/pgstat_io.c:pgstat_get_io_context_name`）。

### 三条定位查询

**第一步：看总量分布，判断是读问题还是写问题。**

```sql
SELECT backend_type, object, context,
       reads, read_bytes, read_time,
       writes, write_bytes, write_time,
       fsyncs, fsync_time
FROM pg_stat_io
WHERE reads > 0 OR writes > 0 OR fsyncs > 0
ORDER BY (read_time + write_time + fsync_time) DESC;
```

`read_time` 远大于 `write_time` → 读瓶颈；`write_time` 或 `fsync_time` 大 → 写瓶颈；两者都大但字节数不大 → 延迟型存储（小 IO 高延迟）。

**第二步：区分「PostgreSQL 慢」与「存储慢」。**

关键看 `backend_type`。如果 `client backend` 的 `read_time` 占大头，问题在 PG 自己的路径（缓冲池命中率低、计划不好）；如果 `checkpointer` 或 `background writer` 的 `write_time` 占大头，是后台写的问题。

再配合 `read_bytes / reads` 看平均块大小：如果一次读只有 4KB，说明是随机小块读，存储的 IOPS 是瓶颈；如果平均几百 KB，说明是顺序大块读，带宽是瓶颈。

**第三步：看 fsync 与检查点。**

```sql
SELECT num_timed, num_requested, num_done,
       write_time, sync_time, buffers_written
FROM pg_stat_checkpointer;

SELECT buffers_clean, maxwritten_clean, buffers_alloc
FROM pg_stat_bgwriter;

SELECT wal_records, wal_fpi, wal_bytes, wal_buffers_full
FROM pg_stat_wal;
```

`pg_stat_checkpointer.write_time` 持续升高说明检查点没摊平；`pg_stat_wal.wal_fpi` 增长说明 `full_page_writes` 的写放大在发生；`wal_buffers_full` 频繁出现说明 `wal_buffers` 不够，WAL 插入在等缓冲。

### 一个观察点

`pg_stat_io` 的 `stats_reset` 列和 `pg_stat_reset()` 配合用。改了参数前后各 reset 一次再对比，比看累积值可靠得多——否则分不清是刚才这一分钟的还是上个月攒的。

## 调优的顺序

方法论分四步，顺序不能换。

**一、先测量。** 至少拿到 `pg_stat_io` 的三条分布、`pg_stat_checkpointer` 的 `write_time`/`sync_time`、以及 `pg_stat_database` 的 `blks_hit` 比例。没有基线就调参，等于蒙。

**二、给瓶颈分类。** 四类症状，四条不同的路：

| 症状 | 判断依据 | 该动的旋钮 |
| --- | --- | --- |
| 读多 | `client backend` 的 `read_time` 高、`hits` 比例低 | `shared_buffers`、`work_mem` |
| 写多 | `client backend` 的 `write_time` 高 | 批量化、少写、事务粒度 |
| 刷脏多 | `background writer` 的 `write_time` 高 | `bgwriter_delay`、`bgwriter_lru_maxpages` |
| WAL 多 | `wal` 对象的 `write_bytes` 高、`wal_fpi` 涨 | `wal_level`、`full_page_writes`、`synchronous_commit` |

**三、一次只动一个参数。** I/O 参数之间会互相影响：`max_wal_size` 影响检查点触发时机，检查点影响 `shared_buffers` 里的脏页分布，`shared_buffers` 又影响 `io_max_concurrency` 的自动计算。同时动三个，出了结果也不知道是哪个起的作用。

**四、验证。** 改完重新 reset 统计，跑同样的负载，对比基线。

### 为什么「盲目调大 `shared_buffers`」经常无效甚至有害

- **无效**：工作集根本没超过原来的 `shared_buffers`。命中率已经很高了，再加只是白占内存。这时候真正的瓶颈可能在 `work_mem`（排序落盘）或存储延迟上。
- **有害**：`shared_buffers` 是 `PGC_POSTMASTER`，改了要重启；重启后若机器内存紧张，OS 页缓存被挤压，反而多一层缺失。
- **更隐蔽的害**：PG 18 的 `io_max_concurrency` 自动值是按 `shared_buffers` 算的（`src/backend/storage/aio/aio_init.c:AioChooseMaxConcurrency`），`shared_buffers` 暴涨会让自动并发度跟着涨，超过存储能承受的并发数，延迟方差反而变大。

## 坑与校验

**「checkpoint_completion_target 默认 0.5」是旧版本的说法**，PG 18 是 0.9。照着 0.5 配反而会把检查点压得更陡。

**「bgwriter 和 checkpointer 是 PG 18 才拆开的」也是旧说法**，9.2 就拆了。理解成 PG 18 新特性会得出错误的调参优先级。

**`wal_level = minimal` 不是「关掉 WAL」**。它只对本事务内新建/截断的关系跳过 WAL，已有表的 DML 照写不误。想靠它给高写入量系统减负是误解。

**`effective_io_concurrency = 0` 会关掉并发读**。在 NVMe 上把它调大可能提升吞吐，但同时在飞的 IO 越多，尾延迟越差。判断标准应该看 P99 而不是平均延迟。

**`bgwriter_lru_maxpages = 0` 是核按钮**。关掉后台写意味着所有脏页由前台同步刷，延迟直接打到用户查询。只在明确知道代价时用。

**检查 `temp_file_limit`**。它是最后一道防线，不是提速手段。

**参数改完要看 `pg_stat_io` 的 `stats_reset` 时间戳**，确认统计确实是从改动之后开始统计的，否则你看到的还是旧数据。

## 小结

I/O 调优的路径是：把读和写各自的调用链走一遍 → 用 `pg_stat_io` 的三维分布定位到具体哪一类 I/O → 一次只动一个旋钮 → 重置统计验证。

PG 18 相比老版本最大的变化在读路径：`io_method` 提供了 `sync` / `worker` / `io_uring` 三种异步执行方式，`io_combine_limit` 让单次 I/O 能合并多页。

注意 `io_uring` 需要编译时链上 liburing，否则这个选项根本不出现。但 `effective_io_concurrency` 并没有被 `io_method` 取代，它现在由 read stream 消费，管的是「同时在飞的 IO 有几个」。

检查点侧的核心仍是两件事：`max_wal_size` 与 `checkpoint_timeout` 两个上限决定**什么时候**开始，`checkpoint_completion_target`（默认 0.9）决定**怎么摊平**。

### 带走的排查清单

| 现象 | 先看 | 再决定 |
| --- | --- | --- |
| 查询整体变慢 | `pg_stat_io` 里 `client backend` 的 `read_time` | 命中率低 → `shared_buffers`；排序落盘 → `work_mem` |
| 延迟有周期性尖刺 | `pg_stat_checkpointer.write_time` | 尖峰 → 调大 `max_wal_size` / `checkpoint_timeout` |
| 提交延迟高 | `pg_stat_wal` 的 `wal_buffers_full` 与 `wal_fpi` | 前者 → `wal_buffers`；后者 → `full_page_writes` 的写放大 |
| 写回拖慢前台 | `pg_stat_io` 里 `background writer` 的 `write_time` | `bgwriter_delay` / `bgwriter_lru_maxpages` |
| 磁盘写满 | `temp_file_limit` 有没有被触发 | 排序/哈希落盘 → 调 `work_mem` |

每次改完参数，先 `SELECT pg_stat_reset();` 再跑一轮同样的负载，然后对比 `pg_stat_io` 的 `stats_reset` 时间戳。

## vacuum

- autovacuum

  自动清理进程，在压测期间，可以关闭，减少IO争抢

## reference

1. https://www.modb.pro/db/28822

排查清单见上一节「小结」，源码入口见「读路径：一页数据怎么进共享缓冲区」与「写路径：脏页怎么变成磁盘上的字节」两节。
