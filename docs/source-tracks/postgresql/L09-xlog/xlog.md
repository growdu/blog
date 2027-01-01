---
description: "WAL 写入链路落到源码：XLogBeginInsert → XLogInsert → XLogInsertRecord → XLogFlush → XLogWrite 的调用链，WAL 记录的三段式磁盘格式（24 字节定长头 + 块头 + 可选整页镜像），以及 pg_waldump 的验证手段。"
---
# xlog

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 扩写：结合 PostgreSQL 18（`REL_18_7`）源码，拆开 WAL 写入链路与记录的磁盘格式 | 2026-12-06 |

WAL（Write-Ahead Log）是 PostgreSQL 的持久化骨架：所有数据页的修改在落盘之前，
先把描述这次修改的日志记录写进 WAL。这一篇把这条链路落到 PG 18 的源码上——
每条记录怎么被拼装、怎么被放进 WAL buffer、怎么被写到磁盘，读侧又是怎么把它解回
结构体的。

本文针对 **PostgreSQL 18.x**（源码 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）。
行号都是对着上面这个 commit 现场核过的。

本文讲的是**主库正常运行时的 WAL 写入路径**，不覆盖流复制槽、`pg_receivewal`、
逻辑解码与 WAL 压缩（`wal_compression`）的实现细节——那些另有出处。

## 全局状态：XLogCtl 与 XLogCtlData

WAL 子系统的全部共享状态挂在 `XLogCtl` 这一个指针上，它指向一段共享内存里的
`XLogCtlData`：

```c
// src/backend/access/transam/xlog.c:567-567
static XLogCtlData *XLogCtl = NULL;
```

`XLogCtlData` 里既有「插入侧」的状态（`Insert` 子结构），也有「写盘侧」的状态
（写入请求位点、写入结果位点）。写盘侧用两个结构体表达：一个是**请求**
（`XLogwrtRqst`，别人要求写到哪），一个是**结果**（`XLogwrtResult`，实际写到哪）：

```c
// src/backend/access/transam/xlog.c:320-330
typedef struct XLogwrtRqst
{
	XLogRecPtr	Write;			/* last byte + 1 to write out */
	XLogRecPtr	Flush;			/* last byte + 1 to flush */
} XLogwrtRqst;

typedef struct XLogwrtResult
{
	XLogRecPtr	Write;			/* last byte + 1 written out */
	XLogRecPtr	Flush;			/* last byte + 1 flushed */
} XLogwrtResult;
```

这四个字段是整条写入链路的**唯一进度真相**。判断「某条 WAL 是否已经持久化」
永远看 `LogwrtResult.Flush`，而不是 `Insert.CurrBytePos`——后者只说明字节已经
被分配进 WAL buffer，离磁盘还差一次 fsync。

插入侧的状态放在 `XLogCtlInsert` 里：

```c
// src/backend/access/transam/xlog.c:397-446
typedef struct XLogCtlInsert
{
	slock_t		insertpos_lck;	/* protects CurrBytePos and PrevBytePos */

	/*
	 * CurrBytePos is the end of reserved WAL. The next record will be
	 * inserted at that position. PrevBytePos is the start position of the
	 * previously inserted (or rather, reserved) record - it is copied to the
	 * prev-link of the next record. These are stored as "usable byte
	 * positions" rather than XLogRecPtrs (see XLogBytePosToRecPtr()).
	 */
	uint64		CurrBytePos;
	uint64		PrevBytePos;

	/*
	 * Make sure the above heavily-contended spinlock and byte positions are
	 * on their own cache line. In particular, the RedoRecPtr and full page
	 * write variables below should be on a different cache line. They are
	 * read on every WAL insertion, but updated rarely, and we don't want
	 * those reads to steal the cache line containing Curr/PrevBytePos.
	 */
	char		pad[PG_CACHE_LINE_SIZE];

	/*
	 * fullPageWrites is the authoritative value used by all backends to
	 * determine whether to write full-page image to WAL. This shared value,
	 * instead of the process-local fullPageWrites, is required because, when
	 * full_page_writes is changed by SIGHUP, we must WAL-log it before it
	 * actually affects WAL-logging by backends.  Checkpointer sets at startup
	 * or after SIGHUP.
	 *
	 * To read these fields, you must hold an insertion lock. To modify them,
	 * you must hold ALL the locks.
	 */
	XLogRecPtr	RedoRecPtr;		/* current redo point for insertions */
	bool		fullPageWrites;

	/*
	 * runningBackups is a counter indicating the number of backups currently
	 * in progress. lastBackupStart is the latest checkpoint redo location
	 * used as a starting point for an online backup.
	 */
	int			runningBackups;
	XLogRecPtr	lastBackupStart;

	/*
	 * WAL insertion locks.
	 */
	WALInsertLockPadded *WALInsertLocks;
} XLogCtlInsert;
```

> 订正说明：原文（写这份笔记时的版本）里 `XLogCtlInsert` 还有一个
> `bool forcePageWrites;` 字段，PG 18 里**已经没有**了——它在 commit
> `342bb38bfeb`（"Get rid of XLogCtlInsert->forcePageWrites"，PG 16 周期合入）
> 里被删除。原文写的 `XLogCtlData` 里那一段
> `XLogwrtResult LogwrtResult;` 成员在 PG 18 里也**拆成了三个原子量**
> `logInsertResult` / `logWriteResult` / `logFlushResult`
> （commit `c9920a9068e`，PG 17 周期合入），这样读进度不必再抢 `info_lck`。
> 上面的代码块已按 `REL_18_7` 的实际内容订正。

`RedoRecPtr` 是整页写（full page write）的判定基准：它是当前检查点的 redo 点。
页 LSN 小于等于 `RedoRecPtr`，就说明这一页在本次检查点之后还没被写过，
它的磁盘内容可能已经被撕裂页写坏——这种页必须带上整页镜像。细节见
[full_page_writes](./full_page_writes/index.md)。

## LSN 与 WAL 段大小

LSN 在 PG 18 里就是一个 `uint64`：

```c
// src/include/access/xlogdefs.h:17-30
/*
 * Pointer to a location in the XLOG.  These pointers are 64 bits wide,
 * because we don't want them ever to overflow.
 */
typedef uint64 XLogRecPtr;

/*
 * Zero is used indicate an invalid pointer. Bootstrap skips the first possible
 * WAL segment, initializing the first WAL page at WAL segment size, so no XLOG
 * record can begin at zero.
 */
#define InvalidXLogRecPtr		0
#define XLogRecPtrIsValid(r)	((r) != InvalidXLogRecPtr)
#define XLogRecPtrIsInvalid(r)	((r) == InvalidXLogRecPtr)
```

WAL 段大小（`wal_segment_size`）在 PG 18 里是**运行时**变量，不再是编译期常量。
源码树里的默认值定义在 `src/include/pg_config_manual.h:DEFAULT_XLOG_SEG_SIZE`，是 16MB。

合法区间在 `src/include/access/xlog_internal.h:WalSegMinSize` 起的
`WalSegMinSize`（1MB）到 `WalSegMaxSize`（1GB），且必须是 2 的幂。
后端通过 `xlog.c:wal_segment_size` 的全局变量
`wal_segment_size` 访问它。

> 订正说明：原文把段大小写成了编译期宏 `WalSegSz`。在 PG 18 的**后端**代码里
> 这个宏已经不存在了——`WalSegSz` 只在**前端工具**里还留着
> （例如 `src/bin/pg_basebackup/streamutil.c:WalSegSz` 把它定义成一个 `int` 变量）。
> 后端一律用运行时的 `wal_segment_size`，段内偏移用
> `XLogSegmentOffset(xlogptr, wal_segsz_bytes)` 宏算
> （`src/include/access/xlog_internal.h:XLogSegmentOffset`）。

## 写入链路：五步

一条 WAL 记录从「业务代码要记一笔」到「字节落到 WAL 段文件里」，走的是五步。
每一步都有明确的源码位置。

### 第 1 步：XLogBeginInsert —— 开一条新记录

调用方先调 `XLogBeginInsert()` 声明「我要开始记一笔了」，然后用
`XLogRegisterBuffer()` / `XLogRegisterData()` 把要写的内容挂上去，
最后 `XLogInsert()` 落锤。

顺序是强制的：`XLogBeginInsert()` 内部有一个
`begininsert_called` 静态标志，忘了调会直接 `elog(ERROR, ...)`。

```c
// src/backend/access/transam/xloginsert.c:148-163
void
XLogBeginInsert(void)
{
	Assert(max_registered_block_id == 0);
	Assert(mainrdata_last == (XLogRecData *) &mainrdata_head);
	Assert(mainrdata_len == 0);

	/* cross-check on whether we should be here or not */
	if (!XLogInsertAllowed())
		elog(ERROR, "cannot make new WAL entries during recovery");

	if (begininsert_called)
		elog(ERROR, "XLogBeginInsert was already called");

	begininsert_called = true;
}
```

### 第 2 步：XLogRegisterBuffer / XLogRegisterData —— 挂内容

`XLogRegisterBuffer()` 把一个 buffer（一个数据页）登记进来，同时记下它的
relfilelocator、fork 号和块号：

```c
// src/backend/access/transam/xloginsert.c:264-277
	if (block_id >= max_registered_block_id)
	{
		if (block_id >= max_registered_buffers)
			elog(ERROR, "too many registered buffers");
		max_registered_block_id = block_id + 1;
	}

	regbuf = &registered_buffers[block_id];

	BufferGetTag(buffer, &regbuf->rlocator, &regbuf->forkno, &regbuf->block);
	regbuf->page = BufferGetPage(buffer);
	regbuf->flags = flags;
	regbuf->rdata_tail = (XLogRecData *) &regbuf->rdata_head;
	regbuf->rdata_len = 0;
```

注意 `BufferGetTag()` 是在 `src/backend/storage/buffer/bufmgr.c:BufferGetTag` 定义的——
它把 buffer 描述符里的 tag 拷出来，**不持锁**（调用方必须已经 pin 住）。
这个 tag 就是「这个 buffer 到底是哪个文件的第几块」，写进 WAL 记录后，
恢复端才知道要把镜像页写回哪里。

`XLogRegisterData()` 挂的是「主数据」——不关联任何具体页的负载，
比如 `pg_xact` 的提交记录：

```c
// src/backend/access/transam/xloginsert.c:363-389
void
XLogRegisterData(const void *data, uint32 len)
{
	XLogRecData *rdata;

	Assert(begininsert_called);

	if (num_rdatas >= max_rdatas)
		ereport(ERROR,
				(errmsg_internal("too much WAL data"),
				 errdetail_internal("%d out of %d data segments are already in use.",
									num_rdatas, max_rdatas)));
	rdata = &rdatas[num_rdatas++];

	rdata->data = data;
	rdata->len = len;

	/*
	 * we use the mainrdata_last pointer to track the end of the chain, so no
	 * need to clear 'next' here.
	 */

	mainrdata_last->next = rdata;
	mainrdata_last = rdata;

	mainrdata_len += len;
}
```

`XLogRegisterData()` 挂的是 `XLogRecData` 链表（结构定义在
`src/include/access/xlog_internal.h:XLogRecData`），是「数据片段链」而不是连续内存——
WAL 记录在磁盘上不要求载荷连续。

### 第 3 步：XLogInsert —— 拼装 + 落锤

`XLogInsert()` 做两件事：先让 `XLogRecordAssemble()` 把所有登记内容拼成一条
完整的记录，再交给 `XLogInsertRecord()` 真正写进 WAL buffer。

中间有一个 `do { ... } while (EndPos == InvalidXLogRecPtr)` 重试循环——
拼装期间 `RedoRecPtr` 或 `fullPageWrites` 可能变了，得重算。

```c
// src/backend/access/transam/xloginsert.c:504-529
	do
	{
		XLogRecPtr	RedoRecPtr;
		bool		doPageWrites;
		bool		topxid_included = false;
		XLogRecPtr	fpw_lsn;
		XLogRecData *rdt;
		int			num_fpi = 0;

		/*
		 * Get values needed to decide whether to do full-page writes. Since
		 * we don't yet have an insertion lock, these could change under us,
		 * but XLogInsertRecord will recheck them once it has a lock.
		 */
		GetFullPageWriteInfo(&RedoRecPtr, &doPageWrites);

		rdt = XLogRecordAssemble(rmid, info, RedoRecPtr, doPageWrites,
								 &fpw_lsn, &num_fpi, &topxid_included);

		EndPos = XLogInsertRecord(rdt, fpw_lsn, curinsert_flags, num_fpi,
								  topxid_included);
	} while (EndPos == InvalidXLogRecPtr);

	XLogResetInsertion();

	return EndPos;
```

`GetFullPageWriteInfo()` 在 `src/backend/access/transam/xlog.c:GetFullPageWriteInfo`。
它返回的是**后端私有缓存副本**，注释写得很清楚：可能过期甚至未初始化，
所以只能用于「先试一下」，最终判定由持锁后的 `XLogInsertRecord()` 复核。

`XLogInsert()` 返回的 LSN 是**这条记录末尾的位置**（即下一条记录的起点），
这个值可以直接当作「我修改的这些页，WAL 必须至少刷到这里」的依据——
这就是 WAL 规则「先写日志再写数据」在代码里的落点。

### 第 4 步：XLogInsertRecord —— 放进 WAL buffer

这是最核心的一步。`XLogInsertRecord()` 在
`src/backend/access/transam/xlog.c:XLogInsertRecord`，做的是：

1. 分类（普通记录 / XLOG_SWITCH / XLOG_CHECKPOINT_REDO），后两类要拿**所有**
   插入锁；
2. 拿一把 WAL 插入锁，复核 `RedoRecPtr` 和 `doPageWrites`——
   若发现「刚被打开」或「有页还没备份」，就返回 `InvalidXLogRecPtr` 让上层重来；
3. `ReserveXLogInsertLocation()` 预留空间并填 `xl_prev`；
4. 算 CRC；
5. `CopyXLogRecordToWAL()` 把记录拷进 WAL buffer。

复核那段是关键：

```c
// src/backend/access/transam/xlog.c:840-858
		if (RedoRecPtr != Insert->RedoRecPtr)
		{
			Assert(RedoRecPtr < Insert->RedoRecPtr);
			RedoRecPtr = Insert->RedoRecPtr;
		}
		doPageWrites = (Insert->fullPageWrites || Insert->runningBackups > 0);

		if (doPageWrites &&
			(!prevDoPageWrites ||
			 (fpw_lsn != InvalidXLogRecPtr && fpw_lsn <= RedoRecPtr)))
		{
			/*
			 * Oops, some buffer now needs to be backed up that the caller
			 * didn't back up.  Start over.
			 */
			WALInsertLockRelease();
			END_CRIT_SECTION();
			return InvalidXLogRecPtr;
		}
```

注意 `doPageWrites` 的判定是 `fullPageWrites || runningBackups > 0`：
**做在线备份期间强制开整页写**，哪怕 `full_page_writes=off`。
这是备份能自洽的前提——备份开始后的所有页变化都必须能在 WAL 里找到完整镜像。

拷贝进 WAL buffer 的过程在 `src/backend/access/transam/xlog.c:CopyXLogRecordToWAL` 起的循环里。
记录跨越 `XLOG_BLCKSZ` 边界时，剩余部分写进下一页，并在新页头打上
`XLP_FIRST_IS_CONTRECORD` 标记：

```c
// src/backend/access/transam/xlog.c:1278-1293
			currpos = GetXLogBuffer(CurrPos, tli);
			pagehdr = (XLogPageHeader) currpos;
			pagehdr->xlp_rem_len = write_len - written;
			pagehdr->xlp_info |= XLP_FIRST_IS_CONTRECORD;

			/* skip over the page header */
			if (XLogSegmentOffset(CurrPos, wal_segment_size) == 0)
			{
				CurrPos += SizeOfXLogLongPHD;
				currpos += SizeOfXLogLongPHD;
			}
			else
			{
				CurrPos += SizeOfXLogShortPHD;
				currpos += SizeOfXLogShortPHD;
			}
```

这就是 `XLP_FIRST_IS_CONTRECORD` 的定义处
（`src/include/access/xlog_internal.h:XLP_FIRST_IS_CONTRECORD`）。读侧看到它，就知道这一页开头
不是新记录，而是上一条记录的延续。

另一头 `XLP_FIRST_IS_OVERWRITE_CONTRECORD`
（`src/include/access/xlog_internal.h:XLP_FIRST_IS_OVERWRITE_CONTRECORD`）则是恢复期修补缺失 contrecord 用的
特殊标记，两者的区别见 [full_page_writes](./full_page_writes/index.md)。

记录尾部还会做 `MAXALIGN64` 对齐，保证下一条记录起点对齐：

```c
// src/backend/access/transam/xlog.c:1357-1361
	else
	{
		/* Align the end position, so that the next record starts aligned */
		CurrPos = MAXALIGN64(CurrPos);
	}
```

### 第 5 步：XLogFlush → XLogWrite —— 真正落盘

`XLogFlush(record)` 保证「直到 `record` 这个 LSN 为止的 WAL 都已 fsync 到盘」。
它在 `src/backend/access/transam/xlog.c:XLogFlush`：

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

这个函数体现了 **group commit** 的设计：它不会为每个提交单独 fsync，
而是尽量把排队等 fsync 的后端「捎带」到一起，一次 fsync 覆盖尽可能多的记录。
锁的争用逻辑在 `src/backend/access/transam/xlog.c:XLogFlush` 起的循环里——
拿不到 `WALWriteLock` 就先让出，等别人替自己刷了再复查。

`XLogWrite()` 在 `src/backend/access/transam/xlog.c:XLogWrite`，它把 WAL buffer 里
连续的若干页攒成一次 `pg_pwrite()`：

```c
// src/backend/access/transam/xlog.c:2428-2439
				 * Measure I/O timing to write WAL data, for pg_stat_io.
				 */
				start = pgstat_prepare_io_time(track_wal_io_timing);

				pgstat_report_wait_start(WAIT_EVENT_WAL_WRITE);
				written = pg_pwrite(openLogFile, from, nleft, startoffset);
				pgstat_report_wait_end();

				if (written <= 0)
				{
					char		xlogfname[MAXFNAMELEN];
					int			save_errno;

```

写完整段时立刻 fsync（`src/backend/access/transam/xlog.c:XLogWrite` 调用
`issue_xlog_fsync()`，定义在 `src/backend/access/transam/xlog.c:issue_xlog_fsync`），
这样后面再来 fsync 请求时不必回头重开旧段文件。

> 顺序提醒：**写入（`XLogWrite`）不等于持久化（fsync）**。
> `LogwrtResult.Write` 前进只说明字节交给了内核，
> `LogwrtResult.Flush` 前进才说明落到了盘上。判断「提交是否持久」
> 只能看后者。

## WAL 记录的三段式磁盘格式

`XLogRecord` 本身很短——定长 24 字节（64 位平台；`xl_tot_len` 4 +
`xl_xid` 4 + `xl_prev` 8 + `xl_info` 1 + `xl_rmid` 1 + 2 字节填充 +
`xl_crc` 4），后面跟零个或多个变长部分：

```c
// src/include/access/xlogrecord.h:41-55
typedef struct XLogRecord
{
	uint32		xl_tot_len;		/* total len of entire record */
	TransactionId xl_xid;		/* xact id */
	XLogRecPtr	xl_prev;		/* ptr to previous record in log */
	uint8		xl_info;		/* flag bits, see below */
	RmgrId		xl_rmid;		/* resource manager for this record */
	/* 2 bytes of padding here, initialize to zero */
	pg_crc32c	xl_crc;			/* CRC for this record */

	/* XLogRecordBlockHeaders and XLogRecordDataHeader follow, no padding */

} XLogRecord;

#define SizeOfXLogRecord	(offsetof(XLogRecord, xl_crc) + sizeof(pg_crc32c))
```

**第 1 段**：上面这个定长头。`xl_prev` 是前一条记录的 LSN——它让 WAL 变成了
一条可以双向遍历的链。`xl_crc` 覆盖整条记录（头的 CRC 是在
`XLogInsertRecord()` 里补上的，因为那时才知道 `xl_prev`）。

**第 2 段**：块引用头（`XLogRecordBlockHeader`）。每引用一个被修改的页就有一个，
4 字节：

```c
// src/include/access/xlogrecord.h:103-115
typedef struct XLogRecordBlockHeader
{
	uint8		id;				/* block reference ID */
	uint8		fork_flags;		/* fork within the relation, and flags */
	uint16		data_length;	/* number of payload bytes (not including page
								 * image) */

	/* If BKPBLOCK_HAS_IMAGE, an XLogRecordBlockImageHeader struct follows */
	/* If BKPBLOCK_SAME_REL is not set, a RelFileLocator follows */
	/* BlockNumber follows */
} XLogRecordBlockHeader;

#define SizeOfXLogRecordBlockHeader (offsetof(XLogRecordBlockHeader, data_length) + sizeof(uint16))
```

`fork_flags` 的低 4 位是 fork 号，高 4 位是标志位（定义在
`src/include/access/xlogrecord.h:BKPBLOCK_FORK_MASK` 起的 `BKPBLOCK_FORK_MASK` /
`BKPBLOCK_FLAG_MASK`）。

`BKPBLOCK_HAS_IMAGE` 表示带整页镜像，`BKPBLOCK_HAS_DATA` 表示带增量数据，
`BKPBLOCK_WILL_INIT` 表示这页在回放时要重新初始化，
`BKPBLOCK_SAME_REL` 表示和上一个块引用同一个文件
（省掉重复的 `RelFileLocator`）。

**第 3 段**：可选的整页镜像头 + 镜像数据。如果块引用带 `BKPBLOCK_HAS_IMAGE`，
还会跟一个 `XLogRecordBlockImageHeader`（5 字节）：

```c
// src/include/access/xlogrecord.h:141-154
typedef struct XLogRecordBlockImageHeader
{
	uint16		length;			/* number of page image bytes */
	uint16		hole_offset;	/* number of bytes before "hole" */
	uint8		bimg_info;		/* flag bits, see below */

	/*
	 * If BKPIMAGE_HAS_HOLE and BKPIMAGE_COMPRESSED(), an
	 * XLogRecordBlockCompressHeader struct follows.
	 */
} XLogRecordBlockImageHeader;

#define SizeOfXLogRecordBlockImageHeader	\
	(offsetof(XLogRecordBlockImageHeader, bimg_info) + sizeof(uint8))
```

`hole_offset` / `BKPIMAGE_HAS_HOLE` 是 PG 对页内空洞的优化：标准页布局里
`pd_lower` 到 `pd_upper` 之间是全零的自由空间，不值得写进 WAL。
未压缩时实际写入的镜像字节数是 `BLCKSZ - hole_length`。

三种带镜像的组合值得记一下：

| 场景 | 镜像头 | 镜像数据 | 增量数据 |
| --- | --- | --- | --- |
| 普通块修改（未达阈值） | 无 | 无 | 有 |
| 首次修改（需整页写） | 有 | 整页（去掉 hole） | 无 |
| 首次修改 + 增量 | 有 | 整页（去掉 hole） | 有 |

第三种由 `REGBUF_KEEP_DATA` 标志触发（`src/include/access/xloginsert.h:REGBUF_KEEP_DATA`），
`XLogRecordAssemble()` 里对应 `src/backend/access/transam/xloginsert.c:XLogRecordAssemble`
那段判断。

带了 `REGBUF_KEEP_DATA` 就无条件保留增量数据，
否则「只要了整页镜像就不再带增量」。

## 读侧：xlogreader.c

写进去容易，读出来才是难点——WAL 记录可能跨页、可能压缩、
可能有整页镜像。读侧的主力是 `src/backend/access/transam/xlogreader.c`。

`XLogReadRecord()`（`src/backend/access/transam/xlogreader.c:XLogReadRecord`）是入口，
它取一条已解码的记录。

真正的解码在 `XLogDecodeNextRecord()`
（`src/backend/access/transam/xlogreader.c:XLogDecodeNextRecord`）——
它处理跨页续记录、页头长度差异、以及 `XLP_FIRST_IS_CONTRECORD` 的跳过逻辑。

`DecodeXLogRecord()`（`src/backend/access/transam/xlogreader.c:DecodeXLogRecord`）
负责把字节流拆成结构体。它一边拆一边**交叉校验**——
每个字段读出来都要对得上标志位，否则直接判定记录非法。
比如块引用头这一段：

```c
// src/backend/access/transam/xlogreader.c:1792-1809
			COPY_HEADER_FIELD(&blk->data_len, sizeof(uint16));
			/* cross-check that the HAS_DATA flag is set iff data_length > 0 */
			if (blk->has_data && blk->data_len == 0)
			{
				report_invalid_record(state,
									  "BKPBLOCK_HAS_DATA set, but no data included at %X/%X",
									  LSN_FORMAT_ARGS(lsn));
				goto err;
			}
			if (!blk->has_data && blk->data_len != 0)
			{
				report_invalid_record(state,
									  "BKPBLOCK_HAS_DATA not set, but data length is %u at %X/%X",
									  (unsigned int) blk->data_len,
									  LSN_FORMAT_ARGS(lsn));
				goto err;
			}
			datatotal += blk->data_len;
```

`COPY_HEADER_FIELD` 宏自带越界检查——剩余字节不够就直接跳到 `shortdata_err`。
这种「读到多少算多少、但每一步都验」的风格，是 WAL 格式能被外部工具
（`pg_waldump`、逻辑解码插件）安全解析的前提。

读侧解出的块引用信息，通过 `src/include/access/xlogreader.h:XLogRecHasBlockImage` 起的
一组宏暴露：

```c
// src/include/access/xlogreader.h:423-428
#define XLogRecHasBlockImage(decoder, block_id)		\
	((decoder)->record->blocks[block_id].has_image)
#define XLogRecBlockImageApply(decoder, block_id)		\
	((decoder)->record->blocks[block_id].apply_image)
#define XLogRecHasBlockData(decoder, block_id)		\
	((decoder)->record->blocks[block_id].has_data)
```

`XLogRecHasBlockImage` 与 `XLogRecBlockImageApply` 的区别很要紧：
前者说「记录里带了镜像」，后者说「回放时**要**用这个镜像覆盖磁盘页」。

两者不等价——`wal_consistency_checking` 打开时，记录里也会带镜像，
但那是为了校验，不该覆盖数据页（`BKPIMAGE_APPLY` 没置位）。
置位逻辑在 `src/backend/access/transam/xloginsert.c:XLogRecordAssemble`。

## 统计：xlogstats.c

`src/backend/access/transam/xlogstats.c` 把「记录长度」拆成两块：
普通数据长度和整页镜像长度。

```c
// src/backend/access/transam/xlogstats.c:43-48
	/*
	 * Calculate the length of the record as the total length - the length of
	 * all the block images.
	 */
	*rec_len = XLogRecGetTotalLen(record) - *fpi_len;
}
```

`XLogRecGetLen()` 本身在 `src/backend/access/transam/xlogstats.c:XLogRecGetLen`。
这个拆分就是 `pg_stat_wal` 里 `wal_bytes` 与 `wal_fpi` 两列的来源——
`wal_fpi` 直接告诉你「有多少字节是整页镜像」。想量化整页写的写放大，
看这一列比看 `wal_bytes` 有用得多。

## 怎么验证

### 用 pg_waldump 看真实记录

`pg_waldump` 是读 WAL 最直接的工具，它的 `-w/--fullpage` 参数专门筛出
带整页镜像的记录：

```shell
# 列出当前 WAL 段
ls -l $PGDATA/pg_wal/

# 看最近的记录
pg_waldump -p $PGDATA/pg_wal -s 0/1E000000 -t 0/1F000000

# 只看带整页镜像的记录（整页写是否生效，一眼可见）
pg_waldump -p $PGDATA/pg_wal -s 0/1E000000 -t 0/1F000000 -w

# 看统计而不是逐条记录
pg_waldump -p $PGDATA/pg_wal -s 0/1E000000 -t 0/1F000000 --stats
```

`-w` 的实现就在 `src/bin/pg_waldump/pg_waldump.c:usage`（帮助文本）
和 `src/bin/pg_waldump/pg_waldump.c:main`（筛选逻辑）。

### 用 SQL 看聚合指标

```sql
-- 当前 LSN 与 WAL 位置
SELECT pg_current_wal_lsn(), pg_current_wal_insert_lsn();

-- WAL 写入量、整页镜像字节数、wal buffer 满的次数
SELECT wal_records, wal_fpi, wal_bytes, wal_buffers_full FROM pg_stat_wal;

-- 每个 WAL 段文件的大小（确认段大小配置生效）
SELECT pg_size_pretty(sum(size)) FROM pg_ls_waldir();
```

`pg_stat_wal` 的列定义在 `src/backend/catalog/system_views.sql`。
`wal_buffers_full` 计数不为零，说明 `wal_buffers` 不够用——
WAL 写入者不得不等插入者让出空间，这是调优 `wal_buffers` 的直接信号。

### 观察等待事件

```sql
SELECT wait_event_type, wait_event, count(*)
FROM pg_stat_activity
WHERE backend_type = 'client backend'
  AND wait_event_type = 'LWLock'
GROUP BY 1, 2 ORDER BY 3 DESC;
```

WAL 写入路径上会出现的等待事件是 `WALWrite`（`WAIT_EVENT_WAL_WRITE`，
在 `src/backend/access/transam/xlog.c:XLogWrite` 埋点）和 `WALFlush`
（`WAIT_EVENT_WAL_FLUSH`）。

大量后端卡在 `WALFlush` 说明磁盘 fsync 是瓶颈，
这时候加 `synchronous_commit` 之外的调优往往不如换盘。

## 取舍与代价

**多写 WAL 换崩溃安全**：这是 WAL 的基本取舍。`full_page_writes=on`
（默认）会让每次检查点后首次修改的页在 WAL 里留一份完整镜像，
代价是 WAL 写放大。

尤其是「大事务 + 小检查点间隔」的组合，`wal_fpi` 会显著上升。
`wal_compression`（PG 15 起支持 `pglz` / `lz4` / `zstd`）
能压掉这部分体积，代价是 CPU。

**段大小 vs 段文件数**：`wal_segment_size` 从 16MB 调大到 1GB，
段文件数量少一半以上，减少目录项压力和 `archive_command` 的调用次数。

但单个段文件变大意味着归档和恢复时每次要处理的块更大，延迟更毛刺。
这个值只能在 `initdb` 时定，运行时改不了（`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`
里它是 `PGC_INTERNAL` 且 `GUC_DISALLOW_IN_FILE`）。

**WAL buffer 大小**：`wal_buffers` 默认 16MB。太小会让 WAL 写入者频繁等
插入者（`wal_buffers_full` 上涨），太大会占内存且延长崩溃恢复时要重放的量。
经验值是 `wal_buffers ≈ 2 × wal_segment_size` 的下界加一点余量。

**group commit 的延迟换吞吐**：`XLogFlush()` 里的 `CommitDelay` 睡眠
（`src/backend/access/transam/xlog.c:XLogFlush`）故意牺牲一点单事务延迟，
换取更多后端挤进同一次 fsync。吞吐优先的批量导入场景收益明显，
低延迟的 OLTP 场景则要留意。

## 坑与校验

**「WAL 写了」不等于「WAL 持久了」**。这是最常见的误判。
`XLogWrite()` 返回只说明 `pg_pwrite()` 完成了，字节还在内核页缓存里。

要确认持久化，看 `LogwrtResult.Flush`（源码里对应
`src/backend/access/transam/xlog.c:GetFlushRecPtr` 的 `GetFlushRecPtr()`），
而不是 `LogwrtResult.Write`。

**`pg_current_wal_lsn()` 与 `pg_current_wal_insert_lsn()` 不是一回事**。
前者是「已经 flush 到的位置」，后者是「已经分配出去的位置」。
用后者去做复制槽配置或 PITR 目标，会得到一个还没持久化的点。

**`pg_waldump` 报 `invalid record length` 不一定是 WAL 坏了**。
常见原因是 `-s` 起点没对齐到记录边界，或者 `-t` 终点切进了记录中间。

`pg_waldump` 会严格按记录边界走（`src/backend/access/transam/xlogreader.c:DecodeXLogRecord`
起那段逐字段校验），所以起点错一个字节就会一路报下去。
先用一个明显是段首的 LSN 试。

**别在 `full_page_writes=off` 时指望崩溃恢复**。
关掉整页写后，如果恰好赶上撕裂页写，恢复端没有镜像可用来重建那一页，
只能报错。

PG 在恢复期检测到这种 WAL 会直接拒绝：
`src/backend/access/transam/xlog.c:do_pg_backup_start` 起的错误信息明确写着
`WAL generated with "full_page_writes=off" was replayed`。

**在 `REL_18_7` 上核对行号**。WAL 这块代码在近几个大版本里动过不少
（`XLogCtlData` 的字段拆分、`forcePageWrites` 的删除都在其中），
照着老文章的行号翻源码会翻空。本文的行号对应 `REL_18_7`。

## 小结

WAL 写入链路可以压成五步：`XLogBeginInsert` 开记录，
`XLogRegisterBuffer` / `XLogRegisterData` 挂内容，`XLogInsert` 拼装并落锤，
`XLogInsertRecord` 复核并放进 WAL buffer，`XLogFlush` / `XLogWrite` 落盘。

磁盘格式是三段式：24 字节定长头（含 `xl_prev` 和 CRC）、
若干块引用头（4 字节一个）、可选的整页镜像头（5 字节）加镜像数据。
读侧的 `DecodeXLogRecord()` 把这段字节流逐字段拆回来，每一步都做交叉校验。

真正要记住的是两条边界：**写入不等于持久化**（看 `Flush` 不看 `Write`），
以及**整页写是崩溃安全的底线**（`full_page_writes` 默认开，
别为了省 WAL 把它关掉）。
