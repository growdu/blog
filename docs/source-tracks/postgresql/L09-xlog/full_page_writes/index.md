---
description: "PostgreSQL 整页写（full_page_write）源码级拆解：为什么要整页写（撕裂页成因与代价）、XLogRecordAssemble 何时拼装整页镜像、恢复期如何用镜像页修页，以及 full_page_writes 开关的取舍与验证。"
---
# 数据库数据完整性问题（块折断）

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 扩写：结合 PostgreSQL 18（`REL_18_7`）源码，补齐 PG 侧整页写机制——撕裂页成因、镜像拼装与恢复期修页路径 | 2026-12-06 |

数据库保证数据库完整性（解决块折断问题）当前主要有如下三种方式：

1. 操作日志加double write机制（mysql采用该机制）;
2. 操作日志加full page write机制（postgresql同时采用这两种机制）；

3. 混合方式，既支持操作日志加double write，又支持操作日志加full page write（openguass采用该机制）；

> 订正说明：原文第 2 条说「postgresql 同时采用这两种机制」。在 PostgreSQL 18 里
> **只有 full page write，没有内置的 double write**。社区那个 double write
> 补丁（见下文「postgresql double_write社区补丁」）恰恰是**关掉**
> `full_page_writes`、用双写区替换它的方案——两者在 PG 里是互斥的两条路，
> 不是叠加的两层保险。

本文针对 **PostgreSQL 18.x**（源码 `REL_18_7`，commit
`f5c41f6681c910b3f69951bf6fb97c6d74605d25`），
把 PG 这一侧的整页写机制落到源码上。行号都是对着上面这个 commit 现场核过的。

本文解决的是这几个问题：为什么 PG 需要整页写、判定「检查点后第一次修改」
的代码在哪、镜像页怎么拼装、崩溃恢复时怎么用它修页，
以及 `full_page_writes` 开关的取舍与验证方法。

## 基本概念

### 块折断

数据库在将数据写入磁盘时一般是按page写入磁盘的，而page的大小一般与操作系统的文件块大小不一致。如postgresql默认page大小为8k，而操作系统中文件块大小一般为4k，由于底层是两个块组成的,比如刷第一个操作系统块到磁盘上了,而当刷第二个操作系统块的时候发生了停电等突然停机事故,就会发生块折断（数据块是否折断是根据块的checksum值来检查的），导致写入磁盘中的数据页不完整。

### 检查点

> 检查点是数据库实例恢复机制的关键，其目的是为了确定某个时间点之前的脏数据已经全部存盘了。目前的通用型关系型数据库都是采用WAL日志的方式来确保提交的事务不会丢失的，而为了提高数据库的性能，减少不必要的IO，所有的数据修改都是在数据库缓冲中完成的。一个数据块被读取到数据库缓冲中之后，对它的修改都是在内存中完成。被修改过的数据块或者数据页被称为脏块（脏页）。这些脏块会被延后写盘，以减少IO开销。

在数据中数据写入中，一般都通过先写日志（操作日志），再写数据的方式进行数据落盘。这样在数据库宕机的时候，可以通过redo（回放操作）来恢复日志。

> 检查点实际上是一个时间戳，这个时间戳之前的所有脏块都已经写盘，而这个时间戳之后的数据不一定是否存储。基于这个原则，那么做实例恢复的时候，只需要重演检查点之后的WAL日志记录，之前的不需要考虑了。

> 当检查点发生的时候，数据库需要完成几个工作，首先是扫描出数据库缓冲区中的所有脏页，然后把这些脏页都写入数据文件，然后执行fsync来确保操作系统缓冲区中的数据都已经真实的写盘。然后我们就可以标注当前数据库的检查点为最晚的脏块的最后修改时间。

> 检查点是数据库事件，它是指当前数据库dbwr进程将脏页从db buffer写到数据文件的进度，减少实例崩溃后，实例恢复的时间，是实例恢复的起点。

### 完全检查点

完全检查点是指检查点事件发送时，将所有脏页写入到磁盘时记录的进度。完全检查点有如下特点：

1. 若在检查点发生的时候，仍然有大量数据写入，那此时的脏页并不会写入磁盘；
2. 完全检查点发生的周期一般较长（相对于增量检查点而言），因而完全检查点会等累积了大量的脏数据后才会刷盘；
3. 当数据在某个检查点内突发时，会导致在该检查点刷盘时需要刷入大量脏数据；

### 增量检查点

增量检查点是相对于完全检查点而言，其发生的周期更短，且每次刷入磁盘的脏页数据不会累积。增量检查点能够减轻数据库写进程将脏页刷入磁盘的负担，均衡磁盘的IO操作；同时因为增量检查点更密集，当数据库发生宕机时检查点离宕机的数据点更近，其恢复数据也更快。

## double_write

### innodb的double_write机制

#### double_write 流程

> doublewrite由两部分组成，一部分为内存中的doublewrite buffer，其大小为2MB，另一部分是磁盘上共享表空间(ibdata x)中连续的128个页，即2个区(extent)，大小也是2M。
>
> 1. 当一系列机制触发数据缓冲池中的脏页刷新时，并不直接写入磁盘数据文件中，而是先拷贝至内存中的doublewrite buffer中
> 2. 接着从两次写缓冲区分两次写入磁盘共享表空间中(连续存储，顺序写，性能很高)，每次写1MB
> 3. 待第二步完成后，再将doublewrite buffer中的脏页数据写入实际的各个表空间文件(离散写)；(脏页数据固化后，即进行标记对应doublewrite数据可覆盖)
>
> 其实际流程如下图：
>
> ![](./pgsql_image/double_write_flow.png)

#### double_write恢复过程

> ![](./pgsql_image/double_write_crash_flow.png)
>
> 1. copy过程中，操作系统crash，重启之后，脏页未刷到磁盘，但更早的数据并没有发生损坏，重新写入即可
> 2. write到共享表空间过程中，操作系统crash，重启之后，脏页未刷到磁盘，但更早的数据并没有发生损坏，重新写入即可
> 3. write到独立表空间过程中，操作系统crash，重启之后，发现：
>    - 数据文件内的页损坏：头尾checksum值不匹配（即出现了partial page write的问题）。从共享表空间中d的doublewrite segment内恢复该页的一个副本到数据文件，再应用redo log；
>    - 若页自身的checksum匹配，但与doublewrite segment中对应页的checksum不匹配，则统一可以通过apply redo log来恢复。）
> 4. 比较页面的checksum，如果不对的话，直接从共享表空间的double write中找到该页的一个最近的副本，将其复制到表空间文件，再应用redo log，就完成了恢复过程。因为有副本所以也不担心表空间中数据页是否损坏。

### openguass的double write机制

openguass的double write机制与innodb类似，数据在写入文件系统之前，首先会写入双写文件。

> 一般磁盘的最小I/O单位为1个扇区（512字节），大部分文件系统的I/O单位为8个扇区。数据库最小的I/O单位为一个页面（16个扇区），因此如果在写入磁盘过程中发生宕机，可能出现一个页面只有部分数据写入磁盘的情况，会影响当前日志恢复的一致性。为了解决上述问题，openGauss引入了双写文件。所有页面在写入文件系统之前，首先要写入双写文件，并且双写文件以“O_SYNC | O_DIRECT”模式打开，保证同步写入磁盘。因为双写文件是顺序追加的，所以即使采用同步写入磁盘，也不会带来太明显的性能损耗。在数据库恢复时，首先从双写文件中将可能存在的部分写入磁盘的页面进行修复，然后再回放日志进行日志恢复。
>
> 此外也可以采用FPW（full page write，全页写）技术解决部分数据写入磁盘问题：在每次检查点之后，对于某个页面首次修改的日志中记录完整的页面数据。但是为了保证I/O性能的稳定性，目前openGauss默认使用增量检查点机制，而该机制与FPW技术无法兼容，所以在openGauss中目前采用双写技术来解决部分数据写入磁盘问题。

opengauss使用bgwriter和pagewriter两类线程来负责脏页的磁盘写入工作。

- bgwriter负责脏页持久化的主体工作
- pagewrite负责数据库检查点LSN的推进，将脏页数据拷贝至双写区域并落盘

openGauss采用一个无锁的全局脏页队列数组来依次记录曾经被用户写操作置脏的那些数据页面。

#### pgwriter

pgwriter的工作流程大致如下：

```mermaid
graph TB
获取当前脏页队列队首位置head的值-->从head值下标开始扫描脏页队列-->达到批量刷页上限后将本批脏页写入双写文件并分发给各个pagewriter线程并行写入文件系统-->pagewrite主线程等待所有子线程完成文件写操作-->将当前脏页队列的队首位置head设置为下一个待刷盘的脏页位置-->loop
```
代码流程如下：

```mermaid
graph TB
ckpt_pagewriter_main-->dw_upgrade_single-->dw_upgrade_batch-->dw_upgrade_renable_double_write-->ckpt_pagewriter_main_thread_loop
```
### openguass的增量检查点机制

在opengauss中，全量检查点时checkpoint线程同一时刻会将BufferPool中所有脏页写入磁盘，完成打点。

```mermaid
graph TB
checkpoint-->BufferPool-->tableFile
checkpoint--->controlFile
```
而增量检查点时会有专门的PageWriter线程维护一个脏页队列，定期将脏页刷到磁盘，checkpoint根据PageWriter刷页进度进行打点。

```mermaid
graph TB
PageWriter-->DirtyPageQueue-->tableFile
DirtyPageQueue-->|recovery lsn|checkpoint
checkpoint--->controlFile
```
### postgresql double_write社区补丁

> 为了优化full_page_write，社区提供了一个patch，它的主要设计是创建两个共享内存块队列，checkpoint专用buffer队列和非checkpoint专用buffer队列，同时关闭full_page_write。当用户DML产生的数据buffer需要刷盘时，并不是立即刷到磁盘，而是先进入double write的buffer队列，当buffer队列满时，则将buffer队列里面的数据首先刷到特别的double write文件，然后再将数据刷到数据库文件。通过这种设计就不需要在checkpoint 之后在对数据页面的第一次写的时候会将整个数据页面写到 xlog 里面。当数据库需要恢复的时候，遍历所有double write文件里面的记录块，找到每个记录块对应的数据库page，然后对这个page进行checksum，如果page损坏，那么直接把记录块里面的内容覆盖到buffer数据。最后把double write文件删除，重新初始化buffer队列。

补丁详情可查看[这里](https://www.postgresql.org/message-id/1962493974.656458.1327703514780.JavaMail.root@zimbra-prod-mbox-4.vmware.com)。

![](./pgsql_image/pg_double_write_flow.png)

## full_page_write

> 在postgresql中，当checkpoint后的一个块第一次变脏后就要整块写入到wal日志中,后续继续修改此块则只把修改的信息写入wal日志中。如果在此过程中发生了停电,则实例启动后会从checkpoint检查点，之后开始进行实例恢复,如果有块折断,则在全页写入的块为基础进行恢复,最后覆盖磁盘上的折断块,所以当每次checkpoint后如果数据有修改都会进行全页写入。这保证了在恢复过程中，接触到一个页面的第一个wal记录包含了整个页面，而不需要从数据文件中读取可能被破坏的页面。

> 打开full_page_write的代价是增加了必须被写入wal的数据量，也就是wal的写放大问题。这样会增加额外的IO和磁盘消耗。

上面两段讲的是**结论**。下面把 PG 18 的实现拆开：为什么必须整页写、
什么时候判定「这是检查点后第一次改」、镜像页怎么拼装、恢复期怎么用它修页。

### 为什么要整页写：撕裂页的成因与代价

WAL 规则只保证「日志先于数据落盘」。但这条规则本身挡不住**撕裂页**。

数据页是 8KB（PG 默认 `BLCKSZ`，见 `configure.ac` 的 `blocksize=8`），
而存储设备的原子写单位往往更小（4KB 扇区组、512B 扇区）。
一次 8KB 的页写落到 4KB 粒度的设备上，就可能被拆成两次独立提交。
第一次提交成功、第二次之前断电，磁盘上就留下一张**半新半旧**的页——
这就是 torn page（撕裂页）。

关键在于：这张页**不是全零，也不是旧版本**，而是「新旧内容的混合」。
它的页头（`pd_lower` / `pd_upper` / 行项数组）可能指向新数据，
行项本身却还是旧的，甚至有半条记录。这种页比「整页丢失」更危险——
它能让索引扫描走进一个自相矛盾的状态。

而 WAL 里的增量记录救不了它。假设一条 UPDATE 只改了页里的第 3 行，
WAL 里记的是「第 3 行的新值 + 行头」。回放时把这行覆盖回撕裂页上，
**页里其它行仍然是撕裂状态**，且无法察觉。

整页写（full page write）的解法很直接：**在往页上写任何东西之前，
先把这一页的完整内容存进 WAL**。这样恢复时手里有一份权威副本，
不需要信任磁盘上那张可能已经撕裂的页，直接用副本覆盖，再回放后续增量。

代价是实打实的 WAL 写放大：一个 8KB 的页，
即使只改一行，也要在 WAL 里写 8KB。而且不是只写一次——
每次检查点之后该页的**第一次**修改都要带一次完整镜像，
直到这个检查点周期内该页再次被完整刷盘为止。

### 判定「检查点后第一次修改」：RedoRecPtr

这个判定的核心是 `RedoRecPtr` —— 当前检查点的 redo 点，
存在 `XLogCtl->Insert.RedoRecPtr` 里（结构定义见
`src/backend/access/transam/xlog.c:RedoRecPtr`）。

`XLogRecordAssemble()` 逐个检查登记进来的 buffer，判断这一页要不要带镜像：

```c
// src/backend/access/transam/xloginsert.c:604-626
		/* Determine if this block needs to be backed up */
		if (regbuf->flags & REGBUF_FORCE_IMAGE)
			needs_backup = true;
		else if (regbuf->flags & REGBUF_NO_IMAGE)
			needs_backup = false;
		else if (!doPageWrites)
			needs_backup = false;
		else
		{
			/*
			 * We assume page LSN is first data on *every* page that can be
			 * passed to XLogInsert, whether it has the standard page layout
			 * or not.
			 */
			XLogRecPtr	page_lsn = PageGetLSN(regbuf->page);

			needs_backup = (page_lsn <= RedoRecPtr);
			if (!needs_backup)
			{
				if (*fpw_lsn == InvalidXLogRecPtr || page_lsn < *fpw_lsn)
					*fpw_lsn = page_lsn;
			}
		}
```

`needs_backup = (page_lsn <= RedoRecPtr)` 这一行就是整页写的判定式。
含义是：**这一页上一次被刷盘的 LSN 还停在当前检查点之前**，
所以它在本检查点周期内从未被完整写回过——它此刻在磁盘上的内容
可能是撕裂的，必须先备份。

反之，若 `page_lsn > RedoRecPtr`，说明这一页在本检查点周期内
已经被完整刷过盘了，磁盘内容可信，只需要记增量。

这段代码还顺手收集了 `fpw_lsn`——所有「没带镜像」的页里最小的页 LSN。
它的用途在下一节讲。

四个 `REGBUF_*` 标志定义在 `src/include/access/xloginsert.h:REGBUF_FORCE_IMAGE`：
`REGBUF_FORCE_IMAGE`（强制带镜像）、
`REGBUF_NO_IMAGE`（禁止带镜像）、
`REGBUF_WILL_INIT`（回放时要重新初始化该页，隐含 NO_IMAGE）、
`REGBUF_STANDARD`（页是标准布局，可以省掉页内的「洞」）。

### 拼装整页镜像：XLogRecordAssemble 的分支

判定出 `needs_backup` 之后，`XLogRecordAssemble()` 进入拼装分支。
第一件事是算「洞」——标准页布局里 `pd_lower` 到 `pd_upper` 之间
是全零的自由空间，不必写进 WAL：

```c
// src/backend/access/transam/xloginsert.c:663-682
			if (regbuf->flags & REGBUF_STANDARD)
			{
				/* Assume we can omit data between pd_lower and pd_upper */
				uint16		lower = ((PageHeader) page)->pd_lower;
				uint16		upper = ((PageHeader) page)->pd_upper;

				if (lower >= SizeOfPageHeaderData &&
					upper > lower &&
					upper <= BLCKSZ)
				{
					bimg.hole_offset = lower;
					cbimg.hole_length = upper - lower;
				}
				else
				{
					/* No "hole" to remove */
					bimg.hole_offset = 0;
					cbimg.hole_length = 0;
				}
			}
```

这个「洞」不是可有可无的优化——满页数据时 `pd_lower` 很小、
`pd_upper` 接近 `BLCKSZ`，洞占大半个页；空洞少的页能省下可观的空间。

第二件事是压缩。`wal_compression` 打开时，
镜像会在去掉洞之后再走一遍压缩算法：

```c
// src/backend/access/transam/xloginsert.c:690-709
		/*
		 * Try to compress a block image if wal_compression is enabled
		 */
		if (wal_compression != WAL_COMPRESSION_NONE)
		{
			is_compressed =
				XLogCompressBackupBlock(page, bimg.hole_offset,
										cbimg.hole_length,
										regbuf->compressed_page,
										&compressed_len);
		}

		/*
		 * Fill in the remaining fields in the XLogRecordBlockHeader
		 * struct
		 */
		bkpb.fork_flags |= BKPBLOCK_HAS_IMAGE;

		/* Report a full page image constructed for the WAL record */
		*num_fpi += 1;
```

注意 `num_fpi += 1`——这就是 `pg_stat_wal.wal_fpi` 的计数来源，
也是量化整页写放大最直接的指标。

第三件事是决定镜像**要不要真的覆盖磁盘页**。这一步靠
`BKPIMAGE_APPLY` 标志：

```c
// src/backend/access/transam/xloginsert.c:719-726
		/*
		 * If WAL consistency checking is enabled for the resource manager
		 * of this WAL record, a full-page image is included in the record
		 * for the block modified. During redo, the full-page is replayed
		 * only if BKPIMAGE_APPLY is set.
		 */
		if (needs_backup)
			bimg.bimg_info |= BKPIMAGE_APPLY;
```

`BKPIMAGE_APPLY` 只在 `needs_backup` 为真时置位。
`wal_consistency_checking` 打开时记录里也会带镜像，
但那个镜像**只是用来校验的**，回放时不能覆盖磁盘页。

所以读侧有两个不同的宏：
`XLogRecHasBlockImage()`（记录里有镜像）与
`XLogRecBlockImageApply()`（回放时要用它覆盖）。
两者不等价，这是 `src/include/access/xlogreader.h:XLogRecHasBlockImage` 起的定义。

### 拼装期间状态变了怎么办：重试机制

`RedoRecPtr` 和 `fullPageWrites` 在拼装期间可能变——比如正好赶上检查点、
或者 `full_page_writes` 被 SIGHUP 改了，或者在线备份开始了。

`XLogInsertRecord()` 拿到插入锁后会**重新核对一遍**：

```c
// src/backend/access/transam/xlog.c:845-858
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

`doPageWrites = (Insert->fullPageWrites || Insert->runningBackups > 0)`
这一行是**在线备份强制整页写**的落点：
只要有备份在进行中，`full_page_writes` 就算关着也要写整页镜像。

备份开始时的计数在 `src/backend/access/transam/xlog.c:do_pg_backup_start`（`runningBackups++`），
备份结束在 `src/backend/access/transam/xlog.c:do_pg_backup_stop`（`runningBackups--`）。
那里明确注释了「必须持有全部插入锁，才能与 `XLogInsertRecord()` 正确互锁」。

返回 `InvalidXLogRecPtr` 后，`XLogInsert()` 的
`do { ... } while (EndPos == InvalidXLogRecPtr)` 循环
（`src/backend/access/transam/xloginsert.c:XLogInsert`）会重新拼装一次。
这正是 `fpw_lsn` 存在的意义——它告诉上层「这些页需要重新算」。

### 注册 buffer：XLogRegisterBuffer 与 XLogRegisterData

要把一页挂进 WAL 记录，用 `XLogRegisterBuffer()`：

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

`BufferGetTag()` 在 `src/backend/storage/buffer/bufmgr.c:BufferGetTag`——
它从 buffer 描述符里取出 relfilelocator / fork 号 / 块号，
**不持锁**（前提是调用方已经 pin 住 buffer）。

这个 tag 就是恢复端「把镜像写回哪个文件的第几块」的依据。
页面本体由 `BufferGetPage()` 拿到，就是共享缓冲区里那一页。

调用方有责任先 `MarkBufferDirty()`（`src/backend/storage/buffer/bufmgr.c:MarkBufferDirty`）
并持有排他锁——`XLogRegisterBuffer()` 里的断言
（`src/backend/access/transam/xloginsert.c:XLogRegisterBuffer`）就是检查这个。
不锁就注册，脏页可能被并发刷盘，WAL 记的就对不上了。

页相关的增量数据用 `XLogRegisterBufData()` 挂，
与页无关的主数据用 `XLogRegisterData()` 挂
（实现见 `src/backend/access/transam/xloginsert.c:XLogRegisterData`）。
两者的区别在于：主数据在回放时通过 `XLogRecGetData()` 取，
块数据通过 `XLogRecGetBlockData()` 取。

### 恢复期怎么用镜像页修页

回放时，redo 函数调 `XLogReadBufferForRedo()`
（`src/backend/access/transam/xlogutils.c:XLogReadBufferForRedo`）拿页。
它返回四种结果之一：

| 返回值 | 含义 |
| --- | --- |
| `BLK_NEEDS_REDO` | 需要应用这条记录里的变更 |
| `BLK_DONE` | 这条记录已经应用过了 |
| `BLK_RESTORED` | 已经用整页镜像重建了这一页 |
| `BLK_NOTFOUND` | 这页已经被后来的操作截掉了 |

拿到页之后，如果记录里带了**应当应用**的镜像，就用镜像覆盖整页：

```c
// src/backend/access/transam/xlogutils.c:395-415
	/* If it has a full-page image and it should be restored, do it. */
	if (XLogRecBlockImageApply(record, block_id))
	{
		Assert(XLogRecHasBlockImage(record, block_id));
		*buf = XLogReadBufferExtended(rlocator, forknum, blkno,
									  get_cleanup_lock ? RBM_ZERO_AND_CLEANUP_LOCK : RBM_ZERO_AND_LOCK,
									  prefetch_buffer);
		page = BufferGetPage(*buf);
		if (!RestoreBlockImage(record, block_id, page))
			ereport(ERROR,
					(errcode(ERRCODE_INTERNAL_ERROR),
					 errmsg_internal("%s", record->errormsg_buf)));

		/*
		 * The page may be uninitialized. If so, we can't set the LSN because
		 * that would corrupt the page.
		 */
		if (!PageIsNew(page))
		{
			PageSetLSN(page, lsn);
		}
```

注意 `XLogReadBufferExtended()` 用的是 `RBM_ZERO_AND_LOCK` 模式——
先把这一页**清零**再写镜像。这正是整页写能救撕裂页的原因：
撕裂页的残余内容被彻底抹掉，不会和新镜像混在一起。

`RestoreBlockImage()` 在 `src/backend/access/transam/xlogreader.c:RestoreBlockImage`，
它负责把镜像字节解回页面。它还要处理压缩过的镜像
（`pglz` / `lz4` / `zstd` 三种，对应 `BKPIMAGE_COMPRESS_*` 标志）。

解压失败会返回 false，上层直接 `ereport(ERROR)`——
宁可恢复失败，也不能拿一个半对的页继续跑。

> 这里有一个容易忽略的顺序问题：镜像是**先覆盖，再回放增量**。
> 如果先回放增量再覆盖镜像，这一页在检查点之后的那些修改就被抹掉了。
> 源码里 `BLK_RESTORED` 这个返回值就是给上层 redo 函数看的信号，
> 告诉它们「这一页已经重建过了，别再重复应用本条记录的变更」。

### XLP_FIRST_IS_CONTRECORD 与 XLP_FIRST_IS_OVERWRITE_CONTRECORD

这两个标志都定义在 `src/include/access/xlog_internal.h:XLP_FIRST_IS_CONTRECORD` 起的
页头标志位里，但含义完全不同：

| 标志 | 值 | 含义 |
| --- | --- | --- |
| `XLP_FIRST_IS_CONTRECORD` | 0x0001 | 本页开头是上一条记录的**续记录** |
| `XLP_FIRST_IS_OVERWRITE_CONTRECORD` | 0x0008 | 本页开头是一条**覆盖缺失续记录**的记录 |

`XLP_FIRST_IS_CONTRECORD` 是正常机制。WAL 记录跨 `XLOG_BLCKSZ` 边界时，
剩余部分落到下一页，新页头打上这个标志，`xlp_rem_len` 记剩余字节数。
写侧的设置点在 `src/backend/access/transam/xlog.c:CopyXLogRecordToWAL` 附近。
读侧看到它，就知道这页不是新记录的开始。

`XLP_FIRST_IS_OVERWRITE_CONTRECORD` 则是**恢复期的补救措施**。
场景：一条 WAL 记录跨页时，如果前半段已经落盘、后半段所在的页
因为某种原因缺失，恢复就会卡在一条不完整的记录上。

PG 的处理办法是：在恢复结束时，往那个缺失的位置写一条
`XLOG_OVERWRITE_CONTRECORD` 记录（`0xD0`，定义在
`src/include/catalog/pg_control.h:XLOG_OVERWRITE_CONTRECORD`），并在页头打上
`XLP_FIRST_IS_OVERWRITE_CONTRECORD`。

```c
// src/backend/access/transam/xlog.c:7504-7514
	/*
	 * Initialize the XLOG page header (by GetXLogBuffer), and set the
	 * XLP_FIRST_IS_OVERWRITE_CONTRECORD flag.
	 *
	 * No other backend is allowed to write WAL yet, so acquiring the WAL
	 * insertion lock is just pro forma.
	 */
	WALInsertLockAcquire();
	pagehdr = (XLogPageHeader) GetXLogBuffer(pagePtr, newTLI);
	pagehdr->xlp_info |= XLP_FIRST_IS_OVERWRITE_CONTRECORD;
	WALInsertLockRelease();
```

读侧看到这个标志，就知道「我正在读的那条记录其实是残缺的，
别往下读了」：

```c
// src/backend/access/transam/xlogreader.c:752-757
			if (pageHeader->xlp_info & XLP_FIRST_IS_OVERWRITE_CONTRECORD)
			{
				state->overwrittenRecPtr = RecPtr;
				RecPtr = targetPagePtr;
				goto restart;
			}
```

它把 `RecPtr` 重置到目标页首、记录下被覆盖记录的 LSN，然后重新读一遍。
之所以要这么绕，是因为**物理副本无法「回退」**——
下游的流复制消费者没法接受一条被改写的 WAL 记录。
所以 PG 选择「保留原记录，另写一条覆盖记录来标记它已作废」，
让下游能识别出这条记录不可信。

这也是 `XLP_FIRST_IS_CONTRECORD` 与 `XLP_FIRST_IS_OVERWRITE_CONTRECORD`
必须分开的原因：前者是**正常的跨页续接**，后者是**异常补救**。
读侧对两者的处理路径完全不同（一个跳过续接，一个重启读取）。

### full_page_writes 开关

这个 GUC 的定义在 `src/backend/utils/misc/guc_tables.c:ConfigureNamesBool`：

```c
// src/backend/utils/misc/guc_tables.c:1203-1215
	{
		{"full_page_writes", PGC_SIGHUP, WAL_SETTINGS,
			gettext_noop("Writes full pages to WAL when first modified after a checkpoint."),
			gettext_noop("A page write in process during an operating system crash might be "
						 "only partially written to disk.  During recovery, the row changes "
						 "stored in WAL are not enough to recover.  This option writes "
						 "pages when first modified after a checkpoint to WAL so full recovery "
						 "is possible.")
		},
		&fullPageWrites,
		true,
		NULL, NULL, NULL
	},
```

关键点：

- **默认 `on`**；
- 上下文是 `PGC_SIGHUP`——可以 `ALTER SYSTEM SET` 或 reload 改，
  但改完要等 SIGHUP 生效；
- 改动的生效不是即时的。`UpdateFullPageWrites()`
  （`src/backend/access/transam/xlog.c:UpdateFullPageWrites`）会写一条
  `XLOG_FPW_CHANGE` 记录（`0x80`），
  好让归档恢复也知道这个状态。

关掉它之后，恢复期是能识别的——
`src/backend/access/transam/xlog.c:do_pg_backup_start` 起的错误信息写着
`WAL generated with "full_page_writes=off" was replayed`。

还有一个相关开关 `wal_log_hints`（`src/backend/utils/misc/guc_tables.c:ConfigureNamesBool`）：
即使不开校验和，也强制对 hint 位变化写整页镜像。
它的定位不同——`full_page_writes` 防的是撕裂页，
`wal_log_hints` 防的是 hint 位更新导致的页损坏。

### 取舍与代价

**关掉换吞吐**：关掉 `full_page_writes` 能显著降低 WAL 写放大，
代价是失去撕裂页的兜底。在「存储设备保证 8KB 原子写」的
NVMe 或带掉电保护写缓存的阵列上，这个风险确实低很多——
所以这是一个**由硬件可靠性决定**的取舍，不是纯粹的保守/激进。

**在线备份强制开启**：`runningBackups > 0` 时整页写是被强制的，
`full_page_writes` 关不掉（`src/backend/access/transam/xlog.c:XLogInsertRecord`）。
这意味着备份期间的 WAL 量会明显上升，且这个上升是不可避免的。

**压缩换 CPU**：`wal_compression`（PG 15 起支持 `pglz` / `lz4` / `zstd`）
能压缩整页镜像。它对整页写特别有效——因为镜像是**页的原始内容**，
包含大量重复的结构化数据，压缩率比增量记录高得多。
代价是每次写镜像都要多花 CPU。

**检查点间隔影响放大倍数**：检查点越频繁，「检查点后第一次修改」
发生得越频繁，整页镜像的数量就越多。`max_wal_size_mb` 和
`checkpoint_timeout` 调小会推高 `wal_fpi`。

`CalculateCheckpointSegments()`（`src/backend/access/transam/xlog.c:CalculateCheckpointSegments`）
里那句 `max_wal_size_mb / (1.0 + checkpoint_completion_target)`
就是 PG 对这个放大效应的补偿——它故意让 WAL 提前消耗得更快，
避免 WAL 目录爆掉。

**空间换安全**：整页镜像会让 WAL 段文件消耗得更快。
如果 `archive_command` 跟不上，`pg_wal` 目录会涨。
监控 `pg_stat_wal.wal_bytes` 与 `pg_stat_wal.wal_fpi` 的比值，
能看出整页写在你的负载下占了多大比例。

### 怎么验证

#### 用 pg_waldump 看整页镜像

`pg_waldump` 的 `-w/--fullpage` 参数专门筛出带整页镜像的记录
（帮助文本在 `src/bin/pg_waldump/pg_waldump.c:usage`，
筛选逻辑在 `src/bin/pg_waldump/pg_waldump.c:main`）：

```shell
# 先看 WAL 目录，确认段文件在
ls -l $PGDATA/pg_wal/

# 看一段 WAL 的全部记录
pg_waldump -p $PGDATA/pg_wal -s 0/1E000000 -t 0/1F000000

# 只看带整页镜像的记录 —— 整页写到底生效没有，一眼可见
pg_waldump -p $PGDATA/pg_wal -s 0/1E000000 -t 0/1F000000 -w

# 只看统计
pg_waldump -p $PGDATA/pg_wal -s 0/1E000000 -t 0/1F000000 --stats
```

如果 `-w` 过滤出来的记录很多，说明你的负载下整页写占比很高，
值得回头看看 `max_wal_size_mb` 是不是设得太小。

#### 用 SQL 看聚合指标

```sql
-- 整页镜像的条数与字节数
SELECT wal_records, wal_fpi, wal_bytes, wal_buffers_full FROM pg_stat_wal;

-- 整页镜像占 WAL 总量的比例
SELECT
    wal_records,
    wal_fpi,
    wal_bytes,
    round(100.0 * wal_fpi / NULLIF(wal_records, 0), 2) AS fpi_pct
FROM pg_stat_wal;

-- 当前开关状态
SHOW full_page_writes;
SHOW wal_log_hints;
SHOW wal_compression;
```

`pg_stat_wal` 的视图定义在 `src/backend/catalog/system_views.sql`，
底层是 `pg_stat_get_wal()`。

#### 验证 GUC 改动确实生效

`full_page_writes` 是 `PGC_SIGHUP`，改了之后：

```sql
-- 改配置
ALTER SYSTEM SET full_page_writes = off;
SELECT pg_reload_conf();

-- 确认新值已经读进后端的进程私有副本
SHOW full_page_writes;

-- 确认共享内存里的权威值也变了
-- （UpdateFullPageWrites 会写一条 XLOG_FPW_CHANGE 记录）
```

关键在于 `fullPageWrites` 有**两份**：进程私有的 GUC 值，和
`XLogCtl->Insert.fullPageWrites` 这个共享内存里的权威值。
真正决定写不写整页的是后者（`src/backend/access/transam/xlog.c:XLogInsertRecord`）。

共享内存那份由 checkpointer 在启动或收到 SIGHUP 后更新
（`src/backend/postmaster/checkpointer.c:UpdateSharedMemoryConfig` 的 `UpdateFullPageWrites()`，
它挂在 `UpdateSharedMemoryConfig()` 里）。
所以 `SHOW full_page_writes` 显示 `off` 但 WAL 里仍有整页镜像，
先别急着怀疑代码——看有没有真的 reload 过。

### 坑与校验

**别用 `pg_waldump` 的输出条数当整页写的条数**。
`-w` 是按「记录里有没有镜像」过滤的，
一条记录里可能有好几个带镜像的块引用，
统计口径和 `pg_stat_wal.wal_fpi`（按块计数）不一样。

**整页镜像不等于这一页的全部内容**。
带洞的页只存 `BLCKSZ - hole_length` 字节，
空洞部分在恢复时是零。`bimg_info` 里的 `BKPIMAGE_HAS_HOLE` 标志标记了这一点。
如果你的页不是标准布局（没有设 `REGBUF_STANDARD`），
洞不会被去掉，镜像就是完整的 `BLCKSZ` 字节。

**恢复时镜像覆盖会丢弃页上的 hint 位**。
`RestoreBlockImage()` 覆盖整页后，页 LSN 被重设
（`src/backend/access/transam/xlogutils.c:XLogReadBufferForRedoExtended`），
但之前积累的 hint 位优化成果也没了。
这不影响正确性，只影响后续性能。

**在线备份期间 `full_page_writes=off` 是无效的**。
前面说过，`runningBackups > 0` 会强制打开。
如果你的运维手册写着「备份时关掉 full_page_writes 省空间」，
那是按 MySQL 的直觉写的，在 PG 上不成立。

**`wal_compression` 压缩失败不报错，只是压缩效果不好**。
`XLogCompressBackupBlock()` 会在压缩后**比较收益**——
如果压缩省下的字节还抵不上多出来的压缩头，就退回存原始镜像。
所以你会看到 `bimg_info` 里压缩标志没置位，而这不是 bug。

### 小结

PG 的整页写机制可以压成一条判定式加两个动作：
**`page_lsn <= RedoRecPtr` 就必须带整页镜像**，
拼装时去掉页内空洞（可选再压缩），恢复时用镜像**清零后覆盖**那一页，
再回放后续增量。

它的存在理由是撕裂页——8KB 的页落在更小的原子写单位上，
断电会留下新旧混合的半张页，而 WAL 里的增量记录救不了它。
代价是 WAL 写放大，且在检查点越频繁、事务越大时越明显。

三个开关值得一起看：`full_page_writes`（默认开，防撕裂页）、
`wal_log_hints`（防 hint 位损坏）、`wal_compression`（压镜像体积）。
在线备份会强制整页写，这一点关不掉。
