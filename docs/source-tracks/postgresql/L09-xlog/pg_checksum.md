---
description: "PostgreSQL 数据页校验和深挖：pg_checksum_page 的 32 路 FNV-1a 变体、写入时为什么要拷整页、PageIsVerified 如何判定损坏、校验和失败之后的恢复路径，以及开启校验和的写放大代价。"
---

# pg_checksum

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 扩写：结合 PostgreSQL 18（`REL_18_7`）源码，拆开数据页校验和的算法、写入/读取路径与失败恢复 | 2026-12-06 |

> 原文写的是「pg 在将数据写入磁盘时才会进行 checksum 的计算写入」，PG 18 里其实要更细：校验和不是「写磁盘时」才算，而是**页被标记为脏、准备从共享缓冲区刷出去之前**算好并写进 `pd_checksum` 字段；而读回时算一遍做比对。下面把这两条路径都拆开。

PostgreSQL 的校验和分两层，别混在一起：数据页校验和（16 位，页级，检测静默数据损坏）和 WAL 记录 CRC32C（32 位，记录级，无条件开启）。全文针对 PostgreSQL 18（源码 `REL_18_7`，commit `f5c41f6`）。

本文拆开这两层机制的算法、写入与读取路径、失败之后的恢复行为，并算清开启校验和的写放大代价。

## 一、两套校验和

|  | 数据页校验和 | WAL 记录 CRC |
| --- | --- | --- |
| 存放位置 | 页头 `pd_checksum`（`uint16`） | `XLogRecord.xl_crc`（`pg_crc32c`） |
| 算法 | 32 路并行 FNV-1a 变体 | CRC32C（`pg_crc32c`，走硬件指令） |
| 开关 | `pg_control` 里的 `data_checksum_version` | 无条件开启 |
| 覆盖范围 | 单个数据页 | 一条 WAL 记录 |
| 能发现什么 | 位翻转、坏块、错误的页内容 | WAL 记录传输或存储损坏 |

> 常见的误解是 PG 有 `wal_checksums` 这个 GUC，可以单独开关 WAL 校验。PG 18 里**没有**这个参数 —— 全树 grep 命中数为 0。WAL 记录头里的 `xl_crc` 是无条件计算、无条件校验的。

WAL 记录写入时算 CRC（`xloginsert.c:XLogRecordAssemble`），读回时校验（`src/backend/access/transam/xlogreader.c:ValidXLogRecord`）。CRC 不对就报「incorrect resource manager data checksum in record at ...」并中止恢复。

## 二、数据页校验和的开关：data_checksums

开关状态不在配置文件里，而是记在 `pg_control` 的 `data_checksum_version` 字段（`src/include/catalog/pg_control.h:data_checksum_version`）。运行时由 `DataChecksumsEnabled()` 读出来：

```c
// src/backend/access/transam/xlog.c:4607-4611
DataChecksumsEnabled(void)
{
	Assert(ControlFile != NULL);
	return (ControlFile->data_checksum_version > 0);
}
```

> 0 表示关，大于 0 表示开着。PG 18 只有一个版本号：`PG_DATA_CHECKSUM_VERSION` 定义为 1（`src/include/storage/bufpage.h:PG_DATA_CHECKSUM_VERSION`）。

集群内部通过一个只读的 GUC 暴露这个状态：

```c
// src/backend/utils/misc/guc_tables.c:1990-1996
		{"data_checksums", PGC_INTERNAL, PRESET_OPTIONS,
			gettext_noop("Shows whether data checksums are turned on for this cluster."),
			NULL,
			GUC_NOT_IN_SAMPLE | GUC_DISALLOW_IN_FILE | GUC_RUNTIME_COMPUTED
		},
		&data_checksums,
		false,
```

它是 `PGC_INTERNAL` + `GUC_DISALLOW_IN_FILE` + `GUC_RUNTIME_COMPUTED`，所以不能写进 `postgresql.conf`，只能 `SHOW`：

```sql
SHOW data_checksums;
```

### PG 18 的重要变化：initdb 默认开启

这是 PG 18 最值得注意的一处行为变化。`src/bin/initdb/initdb.c:data_checksums` 里默认值是 `true`：

```c
// src/bin/initdb/initdb.c:167-167
static bool data_checksums = true;
```

对比一下：REL_16_0 和 REL_17_0 的同一行都是 `static bool data_checksums = false;`，REL_18_0 才改成 `true`。

对应的提交是 `04bec894a`（2024-10-16，*initdb: Change default to using data checksums*），同时新增了 `--no-data-checksums` 用来显式关掉（`src/bin/initdb/initdb.c:main`）。

> 原文写的是「pg 在将数据写入磁盘时才会进行 checksum 的计算写入」，PG 18 里其实还有一层变化：**新建集群默认就带校验和**，不再是「要不要开」的问题，而是「要不要关」。

代价是这个默认值不能随便改：`pg_upgrade` 要求新旧集群的校验和设置一致，否则拒绝升级。

## 三、算法：32 路并行 FNV-1a 变体

实现不在 `.c` 文件里，而在头文件 `src/include/storage/checksum_impl.h`。理由写在 `src/backend/storage/page/checksum.c`：外部程序可以直接 `#include` 这个头文件来复用校验和代码。

算法的骨架是：

- `N_SUMS = 32`：把 8 KB 页拆成 32 条并行累加的 FNV 哈希流（`src/include/storage/checksum_impl.h:N_SUMS`）。
- 每条流用一个不同的初始偏移（`checksumBaseOffsets`），避免 32 条流完全同步。
- 每轮把 32 个 `uint32` 混进各自的流，最后异或折叠成一个 32 位结果。
- 混入块号 `blkno`，用来发现「页被搬到别的位置」这类错误。
- 折叠成 16 位时加 1，避免出现全 0 的校验和值。

对外只有一个入口，声明在 `src/include/storage/checksum.h:pg_checksum_page`：

```c
// src/include/storage/checksum_impl.h:186-215
uint16
pg_checksum_page(char *page, BlockNumber blkno)
{
	PGChecksummablePage *cpage = (PGChecksummablePage *) page;
	uint16		save_checksum;
	uint32		checksum;

	/* We only calculate the checksum for properly-initialized pages */
	Assert(!PageIsNew((Page) page));

	/*
	 * Save pd_checksum and temporarily set it to zero, so that the checksum
	 * calculation isn't affected by the old checksum stored on the page.
	 * Restore it after, because actually updating the checksum is NOT part of
	 * the API of this function.
	 */
	save_checksum = cpage->phdr.pd_checksum;
	cpage->phdr.pd_checksum = 0;
	checksum = pg_checksum_block(cpage);
	cpage->phdr.pd_checksum = save_checksum;

	/* Mix in the block number to detect transposed pages */
	checksum ^= blkno;

	/*
	 * Reduce to a uint16 (to fit in the pd_checksum field) with an offset of
	 * one. That avoids checksums of zero, which seems like a good idea.
	 */
	return (uint16) ((checksum % 65535) + 1);
}
```

注意这里的一个细节：函数会**临时把 `pd_checksum` 置零**再计算，最后恢复原值。更新校验和不是这个函数的职责 —— 调用方拿到结果后自己写回 `pd_checksum`。

## 四、写入路径：为什么要复制整页

从共享缓冲区刷盘时，别的进程可能正在改同一页的 hint bit（比如把元组标记为可见）。如果直接对共享页算校验和，算出来的值可能对不上最终落盘的内容。

```mermaid
graph TB
PageSetChecksumCopy-->pg_checksum_page-->pg_checksum_block
```

所以 PG 复制一份再算。`PageSetChecksumCopy()` 的完整实现：

```c
// src/backend/storage/page/bufpage.c:1508-1532
char *
PageSetChecksumCopy(Page page, BlockNumber blkno)
{
	static char *pageCopy = NULL;

	/* If we don't need a checksum, just return the passed-in data */
	if (PageIsNew(page) || !DataChecksumsEnabled())
		return page;

	/*
	 * We allocate the copy space once and use it over on each subsequent
	 * call.  The point of palloc'ing here, rather than having a static char
	 * array, is first to ensure adequate alignment for the checksumming code
	 * and second to avoid wasting space in processes that never call this.
	 */
	if (pageCopy == NULL)
		pageCopy = MemoryContextAllocAligned(TopMemoryContext,
											 BLCKSZ,
											 PG_IO_ALIGN_SIZE,
											 0);

	memcpy(pageCopy, page, BLCKSZ);
	((PageHeader) pageCopy)->pd_checksum = pg_checksum_page(pageCopy, blkno);
	return pageCopy;
}
```

> 原文写的是 `pageCopy = MemoryContextAlloc(TopMemoryContext, BLCKSZ);`，PG 18 里其实换成了 `MemoryContextAllocAligned(TopMemoryContext, BLCKSZ, PG_IO_ALIGN_SIZE, 0)` —— 校验和代码要求页按 `PG_IO_ALIGN_SIZE` 对齐，普通 `palloc` 的对齐粒度不够。

调用点在写缓冲的后端里，`src/backend/storage/buffer/bufmgr.c:FlushBuffer`。注释解释了为什么要拷贝：

> Update page checksum if desired. Since we have only shared lock on the buffer, other processes might be updating hint bits in it, so we must copy the page to private storage if we do checksumming.

还有一条路径是 `PageSetChecksumInplace()`（`src/backend/storage/page/bufpage.c:PageSetChecksumInplace`），用在**没有其他进程能改这块内存**的场合。

具体有三个调用点：本地临时缓冲（`localbuf.c:FlushLocalBuffer`）、批量写（`src/backend/storage/smgr/bulk_write.c:smgr_bulk_flush`）、哈希索引的最后一页（`src/backend/access/hash/hashpage.c:_hash_alloc_buckets`）。

它不拷贝，直接就地写 `pd_checksum`。

## 五、读取路径：PageIsVerified

页从磁盘读进共享缓冲区后，缓冲区管理器会调 `PageIsVerified()`（`src/backend/storage/page/bufpage.c:PageIsVerified`）做体检：

```mermaid
graph TB
PageIsVerified-->pg_checksum_page-->pg_checksum_block
```

> 原文的流程图写的是 `PageIsVerifiedExtended`，PG 18 里这个函数叫 `PageIsVerified`（旧名字里的 "Extended" 后缀在 PG 18 去掉了）。

```c
// src/backend/storage/page/bufpage.c:94-120
PageIsVerified(PageData *page, BlockNumber blkno, int flags, bool *checksum_failure_p)
{
	const PageHeaderData *p = (const PageHeaderData *) page;
	size_t	   *pagebytes;
	bool		checksum_failure = false;
	bool		header_sane = false;
	uint16		checksum = 0;

	if (checksum_failure_p)
		*checksum_failure_p = false;

	/*
	 * Don't verify page data unless the page passes basic non-zero test
	 */
	if (!PageIsNew(page))
	{
		if (DataChecksumsEnabled())
		{
			checksum = pg_checksum_page(page, blkno);

			if (checksum != p->pd_checksum)
			{
				checksum_failure = true;
				if (checksum_failure_p)
					*checksum_failure_p = true;
			}
		}
```

这个函数做三件事：

1. 如果整页是全零（新页或被截断的空洞），直接放行 —— 扩展关系后崩溃会留下这样的页。
2. 校验和算一遍，跟 `pd_checksum` 比。
3. 页头字段做「看起来合理」的检查（`pd_lower <= pd_upper <= pd_special <= BLCKSZ` 等）。注释说得很清楚：这些检查**不能**证明页头正确，只是保证它「看着够正常，可以放进缓冲区」。

失败时的处理：

```c
// src/backend/storage/page/bufpage.c:149-162
	if (checksum_failure)
	{
		if ((flags & (PIV_LOG_WARNING | PIV_LOG_LOG)) != 0)
			ereport(flags & PIV_LOG_WARNING ? WARNING : LOG,
					(errcode(ERRCODE_DATA_CORRUPTED),
					 errmsg("page verification failed, calculated checksum %u but expected %u",
							checksum, p->pd_checksum)));

		if (header_sane && (flags & PIV_IGNORE_CHECKSUM_FAILURE))
			return true;
	}

	return false;
}
```

这里有两个开关：

- `PIV_LOG_WARNING` / `PIV_LOG_LOG`：决定是发 WARNING 还是只写 LOG。缓冲区管理器用的是 `PIV_LOG_LOG`（`src/backend/storage/buffer/bufmgr.c:buffer_readv_complete_one`），因为读页的完成动作可能跑在任意后端或 IO worker 上，真正的报错要留给上层统一发。
- `PIV_IGNORE_CHECKSUM_FAILURE`：校验和失败但页头看着正常时，仍然返回「可用」。这是给「统计性读」用的逃生舱。

## 六、校验和失败之后：恢复路径

### 6.1 读文件时短读

底层存储层发现读不满一个整页时，直接报数据损坏：

```c
// src/backend/storage/smgr/md.c:954-962
				else
					ereport(ERROR,
							(errcode(ERRCODE_DATA_CORRUPTED),
							 errmsg("could not read blocks %u..%u in file \"%s\": read only %zu of %zu bytes",
									blocknum,
									blocknum + nblocks_this_segment - 1,
									FilePathName(v->mdfd_vfd),
									transferred_this_segment,
									size_this_segment)));
```

> 原文提到的是 `md.c` 里的 `verify_file` → `errstart(ERRCODE_DATA_CORRUPTED)`，PG 18 的 `src/backend/storage/smgr/md.c` 里其实**没有** `verify_file` 这个函数；对应的逻辑现在是 `mdreadv()` 里的短读处理，错误码一样是 `ERRCODE_DATA_CORRUPTED`。

`mdreadv()` 里还有一段针对 PG 18 的特殊处理：如果 `zero_damaged_pages` 打开或者处于恢复状态，就把读不满的部分**清零**再继续（`src/backend/storage/smgr/md.c:mdreadv`）。PG 18 在这个分支上加了 `Assert(false)`，提示这段兼容代码后续要删掉。

### 6.2 页校验和不匹配

上层拿到「invalid page」之后，缓冲区管理器会统一报：

```c
// src/backend/storage/buffer/bufmgr.c:7359-7363
		Assert(!zeroed_any);	/* can't have invalid pages when zeroing them */
		affected_count = zeroed_or_error_count;
		msg_one = _("invalid page in block %u of relation \"%s\"");
		msg_mult = _("%u invalid pages among blocks %u..%u of relation \"%s\"");
		det_mult = _("Block %u held the first invalid page.");
```

错误码同样是 `ERRCODE_DATA_CORRUPTED`（`src/backend/storage/buffer/bufmgr.c:buffer_readv_report`）。如果 `zero_damaged_pages` 打开，消息会变成「invalid page in block %u of relation \"%s\"; zeroing out page」，即把坏页清零后继续。

`zero_damaged_pages` 是 `PGC_SUSET` 的开发者选项（`src/backend/utils/misc/guc_tables.c:ConfigureNamesBool`），默认关。

### 6.3 崩溃恢复时读到的坏页

恢复过程要重放 WAL，重放时读数据页走 `XLogReadBufferForRedo()` → `XLogReadBufferExtended()`（`xlogutils.c:XLogReadBufferForRedoExtended`）。如果页有完整页镜像（full-page image），WAL 里带了整页内容，直接覆盖，不用管磁盘上的坏页。

没有全页镜像时就要真读磁盘。这时遇到校验和不匹配，恢复会中止 —— **损坏页在 WAL 重放路径上没法自动绕过**，这是校验和存在的意义：让你明确知道数据坏了，而不是悄悄读出垃圾。

## 七、怎么观察、怎么验证

### 7.1 看统计

PG 会把校验和失败次数记进 `pg_stat_database`：

```sql
SELECT datname, checksum_failures, checksum_last_failure
FROM pg_stat_database
WHERE checksum_failures > 0;
```

两个列分别由 `pg_stat_get_db_checksum_failures()`（`src/backend/utils/adt/pgstatfuncs.c:pg_stat_get_db_checksum_failures`）和 `pg_stat_get_db_checksum_last_failure()` 提供。没开校验和时这两个函数直接返回 NULL。

### 7.2 离线校验

`pg_checksums` 工具可以在停库状态下全量扫描数据目录：

```shell
$ pg_checksums --check --pgdata=/path/to/data
checksum verification failed in file "base/16384/2619", block 12: calculated checksum 1A2B but block contains 3C4D

$ pg_checksums --enable --pgdata=/path/to/data   # 给已有集群补上校验和
$ pg_checksums --disable --pgdata=/path/to/data
$ pg_checksums --check --pgdata=/path/to/data -v
```

用完记得停库 —— 工具是直接读写数据文件的，运行中用会损坏集群。

（上面的报错行格式取自 `src/bin/pg_checksums/pg_checksums.c:scan_file` 的 `pg_log_error` 格式串，文件名与校验和数值是示例。）

核心的检查循环在 `src/bin/pg_checksums/pg_checksums.c:scan_file`：

```c
// src/bin/pg_checksums/pg_checksums.c:221-234
		/* New pages have no checksum yet */
		if (PageIsNew(buf.data))
			continue;

		csum = pg_checksum_page(buf.data, blockno + segmentno * RELSEG_SIZE);
		if (mode == PG_MODE_CHECK)
		{
			if (csum != header->pd_checksum)
			{
				if (ControlFile->data_checksum_version == PG_DATA_CHECKSUM_VERSION)
					pg_log_error("checksum verification failed in file \"%s\", block %u: calculated checksum %X but block contains %X",
								 fn, blockno, csum, header->pd_checksum);
				badblocks++;
			}
```

注意它算校验和时用的是 `blockno + segmentno * RELSEG_SIZE` —— 块号必须是**全局块号**，否则跨段文件算出来的值对不上。

### 7.3 验证 WAL 侧

WAL 记录 CRC 是无条件开的，不需要配置。恢复时如果报：

```
ERROR:  incorrect resource manager data checksum in record at 0/12345678
```

说明 WAL 记录本身损坏了（磁盘坏块或传输损坏），这不是数据页校验和能管的范围。

### 7.4 复现一次校验和失败

想确认「坏块会被拦住」，可以在停库状态下人为破坏一个数据页：

```shell
$ pg_checksums --check --pgdata=/var/lib/postgresql/18/main
$ pg_controldata /var/lib/postgresql/18/main | grep checksum
Data page checksum version: 1
```

然后用 `dd` 翻转某个关系文件里的一页，再启动集群，观察日志：

```sql
SELECT * FROM pg_stat_database WHERE checksum_failures > 0;
```

`pg_controldata` 输出的 `Data page checksum version` 就是 `pg_control` 里的 `data_checksum_version`。值是 1 就说明校验和开着，0 就是没开。

## 八、代价：写放大到底有多大

把账算清楚：

| 项目 | 开校验和 | 不开 |
| --- | --- | --- |
| 存储 | 页头多 2 字节（`pd_checksum` 是 `uint16`），8 KB 页里占 0.024% | 无 |
| 写路径 CPU | 每页刷盘前一次 8 KB `memcpy` + 8 KB 校验和计算 | 无 |
| 读路径 CPU | 每页读入时算一次 8 KB 校验和 | 无 |
| 内存 | 每个后端一份 8 KB 的 `pageCopy`（`TopMemoryContext` 里分配一次） | 无 |
| WAL 量 | hint bit 必须进 WAL | 可选 |

最后一行值得展开。开了校验和之后，页头的 `pd_checksum` 就成了「页内容的一部分」，任何改动页内容的后台进程（包括改 hint bit）都必须让 WAL 记录这次改动，否则崩溃恢复后重算出来的校验和与页头里的对不上。源码里就是这么表达的：

```c
// src/include/access/xlog.h:120-120
#define XLogHintBitIsNeeded() (DataChecksumsEnabled() || wal_log_hints)
```

所以开校验和会**间接增加 WAL 流量**。这是启用校验和最容易被忽略的间接成本。

至于 FNV-1a 变体本身：它是纯整数乘加，没有 CRC32C 那样的硬件指令可用。在 CPU-bound 的高并发写入场景下，这部分开销比存储上多出的 2 字节重要得多。

## 九、取舍

| 方案 | 优点 | 代价 | 适用场景 |
| --- | --- | --- | --- |
| PG 18 默认（`initdb` 带校验和） | 开箱即用，能发现静默损坏 | 写/读路径 CPU 开销，WAL 量增加 | 新建集群的默认选择 |
| `initdb --no-data-checksums` | 少一份 CPU 开销 | 坏块静默腐蚀，事后无法察觉 | 纯缓存层、有副本且有端到端校验 |
| `pg_checksums --enable` 给老集群补 | 不重建集群就能加校验和 | 需要停库、全量重写一遍数据文件 | 想给存量集群加保护 |
| 只依赖 WAL + 副本 | 无额外 CPU 开销 | 检不出已经落盘的坏块 | 有异地副本且副本定期全量校验 |

关键决策点：**校验和只能在 initdb 时决定或用 `pg_checksums` 离线开启，不能在线开关**。`data_checksums` 是 `GUC_DISALLOW_IN_FILE` 的只读 GUC，`DataChecksumsEnabled()` 读的又是 `pg_control` 里的固定值，运行时改不了。

另外 `pg_upgrade` 要求新旧集群校验和设置一致 —— 升级路径上改这个设置要额外规划。

## 十、坑清单

1. **以为校验和能防住所有损坏**：它只检测位级别的静默损坏，不防逻辑损坏、不防误删除、不防恶意篡改。
2. **以为开了校验和就不需要备份**：校验和告诉你「坏了」，不告诉你「怎么恢复」。
3. **改完 `postgresql.conf` 里的 `data_checksums` 发现没生效**：那个参数本来就是只读的，`GUC_DISALLOW_IN_FILE` 会直接拒绝。
4. **用 `pg_checksums --enable` 时没停库**：工具直接读写数据文件，运行中用会损坏集群。
5. **`pg_checksums` 报「block contains 0」**：那是新页（`PageIsNew`），工具会跳过，不是损坏。
6. **把 `zero_damaged_pages` 当解决方案**：它把坏页清零，坏页里的数据就没了。它换来的是「集群能起来」，代价是「那部分数据永久丢失」。
7. **以为 WAL CRC 可以关**：PG 18 没有 `wal_checksums` 这个参数，WAL CRC 无条件开启。
8. **只做 `pg_checksums --check` 而不看 `checksum_failures`**：离线扫描能发现坏块，但运行期已经发现的失败次数更能说明问题出在哪个库。

## 小结

数据页校验和是一套很便宜的机制：算法上是 32 路并行的 FNV-1a 变体，存储上是页头里的 2 个字节，判定入口是 `PageIsVerified()`。

它的实现代价集中在两处：写路径要复制整页再算，读路径每页都要算一遍；再加上 hint bit 必须 WAL-log 带来的间接 WAL 增量。

PG 18 把 `initdb` 的默认改成了开启校验和，这是判断「要不要开」这个问题的分水岭 —— 现在要讨论的通常是「为什么不用默认值」。
