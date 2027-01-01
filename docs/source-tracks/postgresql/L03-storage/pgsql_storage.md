---
description: "PostgreSQL 18 存储层源码深挖：文件层 smgr/md.c/fd.c 的调用链、页层 bufpage.c 的页内布局、关系层 relmapper 的 OID→文件号映射，以及一个 relation 如何被切进多个 segment 文件。"
---
# pgsql 存储管理

这篇讲 PostgreSQL 的**存储层**。存储层在 PG 18 里分三层：文件层（`smgr` 抽象 → `md.c` → `fd.c`）、页层（`bufpage.c`）、关系层（`relmapper.c` / `relcache.c`）。

本文针对 **PostgreSQL 18.x**（源码树 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）。行号全部指向这棵树。不同大版本之间 `smgr` 的接口有增删，本文会显式点出。

## 边界：这套抽象管什么，不管什么

先说清适用范围，后面才好谈「为什么这么设计」。

| 层 | 负责 | 不负责 |
| --- | --- | --- |
| 关系层 | OID ↔ 物理文件号（relfilenumber）的映射、relcache 里的 `RelFileLocator` | 决定数据页怎么排布 |
| 文件层 | relation → 磁盘文件（fork + segment）、fd 池 | 页面内容语义（那是页层/AM 的事） |
| 页层 | 8KB 页内 header、line pointer、空闲空间计算 | 跨页的组织（那是 AM 的事） |

**规模前提**：单文件上限是 `RELSEG_SIZE` 个 block。默认编译下 `BLCKSZ=8192`、`RELSEG_SIZE=131072`（1GB），所以一个 segment 文件正好 1GB。这个值在编译期定死（`src/include/pg_config.h.in`），改它要重新 `initdb`；服务端启动时会校验控制文件里记的值，不一致直接 FATAL（`src/backend/access/transam/xlog.c:ReadControlFile`）。

**不适用**：无 WAL 的场景（`wal_level=minimal` 下的临时表）走的是同一套 `smgr`，只是跳过了 WAL 记录；崩溃恢复期的 redo 路径是另一条线（`smgr_redo`，`src/backend/catalog/storage.c:smgr_redo`）。

---

## 内存管理

包括**共享内存**、**本地内存**、**内存上下文**、**缓冲区**的管理。

- 共享内存

  共享内存中存储了所有进程的公共数据，例如锁变量、进程通信状态、共享缓冲区中的页面块等。

- 本地内存

  为每个后台进程所专有，是他们的工作区域，存储着属于该进程的Cache(高速缓存)、事务管理信息、进程信息等

- 内存上下文

  内存上下文（MemoryContext）用于统一管理内存分配和回收。

- 缓冲区

  磁盘中的文件块读入内存，被存放在缓冲区中, 称之为页面块或缓冲块。一个标准缓冲块大小为8K。PG设立了共享缓冲池（SharedBufferPool）和本地缓冲池

### 共享内存机制

1. 轻量级锁机制：用于防止多个进程并发访问共享内存中的数据发生冲突。
2. 进程间通信（IPC）机制：在进程之间进行通信和消息传递，使用消息队列同步进程之间的无效信息，还提供了对共享内存的管理。
3. 共享缓冲池（shared buffer）机制：存储在进程之间共享的页面块。

### 本地内存机制

1. 本地缓冲池机制：存储进程私有的页面块
2. Cache机制：将进程最近使用的一些系统数据缓存在其私有内存中，**级别高于缓冲池**

---

## 外存管理

包括**表文件管理**、**可见空间（VM）管理**、**空闲空间（FSM）管理**、**虚拟文件描述符（VFD）管理**以及**大数据存储管理**等

- 表文件管理

  PostgreSQL中每个表都用一个文件（表文件）存储，并以OID命名。文件大小超出限制，自动拆分并在文件名尾部加上顺序号以标识。

- 可见空间（VM）管理和空闲空间（FSM）管理

- 虚拟文件描述符（VFD）管理

- 大数据存储管理

在PostgreSQL中，每个数据库有一个数据库id。以数据库id创建目录，目录下存放对应的表。每个表都用一个文件存储，表文件以表的OID命名。
对于大小超出1G的表数据文件，PG会自动将其切分为多个文件来存储，切分出的文件用`OID.<顺序号>`来命名。

后缀为_fsm和_vm这两个表文件的附属文件是空间空闲映射表文件和可见性映射表文件。
每个表文件由多个BLCKSZ字节大小的page组成，文件的写入是以page为最小单位。
在PostgreSQL中，每个page缺省大小为8K，可以在编译PostgreSQL时指定BLCKSZ的大小，对于IO性能较好的硬件，增加BLCKSZ的大小可以显著提升数据库性能。
每个page又可以包含多个tuple（在PG中将保存在磁盘中的块称为page，而将内存中的块称为buffer，行称为tuple，这些都是与数学概念相同的）。

在PostgreSQL中，表文件中的tuple之间不进行关联，这样的表文件称为堆文件，每个堆文件都是由多个page组成。

---

## 存储层的三层结构

前面那段外存管理的描述停留在概念层面。下面把它落到源码：一次 `INSERT` 要落盘，PG 依次经过哪三层。

```
执行器
  │  RelationGetSmgr(rel)          ← 关系层：拿到 smgr 句柄
  ▼
smgropen() / smgrextend()         ← 文件层：抽象派发
  │
  ▼
md.c: _mdfd_getseg() → _mdfd_openseg()   ← 决定用哪个 segment 文件
  │
  ▼
fd.c: PathNameOpenFile() / FileWrite()    ← 真正落到 OS 文件描述符
```

### 第 0 层：relmapper —— OID 到底对应哪个文件

一个容易踩的坑：relation 的 OID 和它的物理文件号**不是一回事**。

`pg_class` 里存的是 `relfilenode`（0 表示「映射关系」），真正把 OID 翻译成文件号的是 `relmapper`。`RelFileLocator` 由三个 Oid 组成——表空间、数据库、relfilenumber：

```c
// src/include/storage/relfilelocator.h:58-63
typedef struct RelFileLocator
{
	Oid			spcOid;			/* tablespace */
	Oid			dbOid;			/* database */
	RelFileNumber relNumber;	/* relation */
} RelFileLocator;
```

`RelationInitPhysicalAddr` 在建 relcache 项时填这个结构体：普通关系直接用 `relfilenode`，映射关系去查 relmapper。

```c
// src/backend/utils/cache/relcache.c:1443-1454
		relation->rd_locator.relNumber = relation->rd_rel->relfilenode;
	}
	else
	{
		/* Consult the relation mapper */
		relation->rd_locator.relNumber =
			RelationMapOidToFilenumber(relation->rd_id,
									   relation->rd_rel->relisshared);
		if (!RelFileNumberIsValid(relation->rd_locator.relNumber))
			elog(ERROR, "could not find relation mapping for relation \"%s\", OID %u",
				 RelationGetRelationName(relation), relation->rd_id);
	}
```

`RelationMapOidToFilenumber` 的实现是纯查表：先扫「活跃更新」表（当前事务内刚改过的映射优先），再扫持久化的映射表。

```c
// src/backend/utils/cache/relmapper.c:164-176
RelFileNumber
RelationMapOidToFilenumber(Oid relationId, bool shared)
{
	const RelMapFile *map;
	int32		i;

	/* If there are active updates, believe those over the main maps */
	if (shared)
	{
		map = &active_shared_updates;
		for (i = 0; i < map->num_mappings; i++)
		{
			if (relationId == map->mappings[i].mapoid)
```

**验证方法**：`SELECT oid, relfilenode FROM pg_class WHERE relname = 't';` 看 OID 和文件号是否一致。对刚建的表两者通常相同；对做过 `TRUNCATE` 的表，`RelationSetNewRelfilenumber` 会分配一个**新的** relfilenumber（`src/backend/utils/cache/relcache.c:RelationSetNewRelfilenumber`），此时文件号与 OID 就分家了。

### 第 1 层：smgr —— 唯一的存储抽象入口

上层想碰磁盘，只能经过 `smgr`。它不是虚函数表，是手写的函数指针派发表 `smgrsw[]`，目前只有一项（磁带盘）：

```c
// src/backend/storage/smgr/smgr.c:128-152
static const f_smgr smgrsw[] = {
	/* magnetic disk */
	{
		.smgr_init = mdinit,
		.smgr_shutdown = NULL,
		.smgr_open = mdopen,
		.smgr_close = mdclose,
		.smgr_create = mdcreate,
		.smgr_exists = mdexists,
		.smgr_unlink = mdunlink,
		.smgr_extend = mdextend,
		.smgr_zeroextend = mdzeroextend,
		.smgr_prefetch = mdprefetch,
		.smgr_maxcombine = mdmaxcombine,
		.smgr_readv = mdreadv,
		.smgr_startreadv = mdstartreadv,
		.smgr_writev = mdwritev,
		.smgr_writeback = mdwriteback,
		.smgr_nblocks = mdnblocks,
		.smgr_truncate = mdtruncate,
		.smgr_immedsync = mdimmedsync,
		.smgr_registersync = mdregistersync,
		.smgr_fd = mdfd,
	}
};
```

派发模式是固定的：`smgrxxx()` 负责加锁/中断屏蔽，真正的活儿交给 `smgrsw[reln->smgr_which].smgr_xxx()`。`smgrcreate` 就是这个形状：

```c
// src/backend/storage/smgr/smgr.c:481-486
smgrcreate(SMgrRelation reln, ForkNumber forknum, bool isRedo)
{
	HOLD_INTERRUPTS();
	smgrsw[reln->smgr_which].smgr_create(reln, forknum, isRedo);
	RESUME_INTERRUPTS();
}
```

`smgropen` **不做任何 I/O**，它只在 `smgr relation table` 这张 hash 表里查/建一个 `SMgrRelation` 条目（`src/backend/storage/smgr/smgr.c:smgropen`）。文件是懒打开的：真正要读数据时才 `mdopenfork`。

> **注意**：PG 14 及更早，取 smgr 句柄用的是 `RelationOpenSmgr(rel)` 这个宏（定义在 `src/include/utils/rel.h`）；PG 15 起它被 `RelationGetSmgr()` 取代——后者是个 inline 函数，在 `rd_smgr` 为空时才调 `smgropen`，并顺手 `smgrpin` 防止事务结束时被销毁。PG 18 里已经没有 `RelationOpenSmgr` 这个名字了。
>
> ```c
> // `src/include/utils/rel.h:RelationGetSmgr`
> static inline SMgrRelation
> RelationGetSmgr(Relation rel)
> {
> 	if (unlikely(rel->rd_smgr == NULL))
> 	{
> 		rel->rd_smgr = smgropen(rel->rd_locator, rel->rd_backend);
> 		smgrpin(rel->rd_smgr);
> 	}
> 	return rel->rd_smgr;
> }
> ```

### 建表时文件是怎么被创建的

调用链很短：`RelationCreateStorage` → `smgropen` + `smgrcreate`。

```c
// src/backend/catalog/storage.c:150-154
	srel = smgropen(rlocator, procNumber);
	smgrcreate(srel, MAIN_FORKNUM, false);

	if (needs_wal)
		log_smgrcreate(&srel->smgr_rlocator.locator, MAIN_FORKNUM);
```

`smgrcreate` 落到 `mdcreate`，后者调 `relpath()` 算出路径，再用 `O_CREAT | O_EXCL` 打开：

```c
// src/backend/storage/smgr/md.c:236-254
	path = relpath(reln->smgr_rlocator, forknum);

	fd = PathNameOpenFile(path.str, _mdfd_open_flags() | O_CREAT | O_EXCL);

	if (fd < 0)
	{
		int			save_errno = errno;

		if (isRedo)
			fd = PathNameOpenFile(path.str, _mdfd_open_flags());
		if (fd < 0)
		{
			/* be sure to report the error reported by create, not open */
			errno = save_errno;
			ereport(ERROR,
					(errcode_for_file_access(),
					 errmsg("could not create file \"%s\": %m", path.str)));
		}
	}
```

`O_EXCL` 保证不会误覆盖已有文件。`isRedo` 分支只在崩溃恢复时走——那时文件可能已经存在（`src/backend/storage/smgr/md.c:mdcreate`）。

路径本身由 `GetRelationPath` 拼出来，注意 fork 号被编码进文件名：

```c
// src/common/relpath.c:143-152
GetRelationPath(Oid dbOid, Oid spcOid, RelFileNumber relNumber,
				int procNumber, ForkNumber forkNumber)
{
	RelPathStr	rp;

	if (spcOid == GLOBALTABLESPACE_OID)
	{
		/* Shared system relations live in {datadir}/global */
		Assert(dbOid == 0);
		Assert(procNumber == INVALID_PROC_NUMBER);
```

主 fork 的文件名就是 `base/<dbOid>/<relNumber>`；`fsm` / `vm` fork 是 `base/<dbOid>/<relNumber>_fsm`（`src/common/relpath.c:GetRelationPath`）。这里有个值得记的点：**PG 18 的文件名用 relfilenumber，不是 OID**。前文「表文件以表的OID命名」的说法在 PG 12 之前成立；之后 OID 与文件号可以分离（`TRUNCATE` 就会换号）。

---

## 一个 relation 的文件是怎么被切到 segment 的

这是本篇的核心问题。答案是：**按 block 号整除 `RELSEG_SIZE`**。

`smgrextend` 派发到 `mdextend`：

```c
// src/backend/storage/smgr/smgr.c:619-626
void
smgrextend(SMgrRelation reln, ForkNumber forknum, BlockNumber blocknum,
		   const void *buffer, bool skipFsync)
{
	HOLD_INTERRUPTS();

	smgrsw[reln->smgr_which].smgr_extend(reln, forknum, blocknum,
										 buffer, skipFsync);
```

`mdextend` 里那个整除就是切分点：

```c
// src/backend/storage/smgr/md.c:506-512
	v = _mdfd_getseg(reln, forknum, blocknum, skipFsync, EXTENSION_CREATE);

	seekpos = (off_t) BLCKSZ * (blocknum % ((BlockNumber) RELSEG_SIZE));

	Assert(seekpos < (off_t) BLCKSZ * RELSEG_SIZE);

	if ((nbytes = FileWrite(v->mdfd_vfd, buffer, BLCKSZ, seekpos, WAIT_EVENT_DATA_FILE_EXTEND)) != BLCKSZ)
```

三行代码讲完了整个寻址方案：

1. **segment 号** = `blocknum / RELSEG_SIZE` —— 决定用哪个文件；
2. **文件内偏移** = `blocknum % RELSEG_SIZE` —— 决定在文件里的第几页；
3. 两者用同一次整除的商和余数算出，**一次除法**完成两级寻址。

`_mdfd_getseg` 里就是那个商：

```c
// src/backend/storage/smgr/md.c:1743-1756
static MdfdVec *
_mdfd_getseg(SMgrRelation reln, ForkNumber forknum, BlockNumber blkno,
			 bool skipFsync, int behavior)
{
	MdfdVec    *v;
	BlockNumber targetseg;
	BlockNumber nextsegno;

	/* some way to handle non-existent segments needs to be specified */
	Assert(behavior &
		   (EXTENSION_FAIL | EXTENSION_CREATE | EXTENSION_RETURN_NULL |
			EXTENSION_DONT_OPEN));

	targetseg = blkno / ((BlockNumber) RELSEG_SIZE);
```

文件名就由这个段号拼出来：

```c
// src/backend/storage/smgr/md.c:1680-1694
static MdPathStr
_mdfd_segpath(SMgrRelation reln, ForkNumber forknum, BlockNumber segno)
{
	RelPathStr	path;
	MdPathStr	fullpath;

	path = relpath(reln->smgr_rlocator, forknum);

	if (segno > 0)
		sprintf(fullpath.str, "%s.%u", path.str, segno);
	else
		strcpy(fullpath.str, path.str);

	return fullpath;
}
```

所以 `base/16384/24576` 是第 0 段，`base/16384/24576.1` 是第 1 段，以此类推。

### 磁盘上的段布局约定

`md.c` 开头把这段约定写成了注释，值得原样引用：

```c
// src/backend/storage/smgr/md.c:52-59
 * On disk, a relation must consist of consecutively numbered segment
 * files in the pattern
 *	-- Zero or more full segments of exactly RELSEG_SIZE blocks each
 *	-- Exactly one partial segment of size 0 <= size < RELSEG_SIZE blocks
 *	-- Optionally, any number of inactive segments of size 0 blocks.
 * The full and partial segments are collectively the "active" segments.
 * Inactive segments are those that once contained data but are currently
 * not needed because of an mdtruncate() operation.  The reason for leaving
```

三条规则：

- 若干个**满段**（各 `RELSEG_SIZE` 个 block）；
- 恰好**一个不满段**；
- 后面可能跟若干**长度为 0 的废弃段**。

「废弃段保留而不删除」是个有意的设计：别的 backend 或 checkpointer 可能还持有这些段的 fd 引用；如果段被 unlink 后 relation 又扩回来，旧的 fd 引用会指向已被删除的 inode，数据可能写丢。

### 为什么切段而不是一个大文件

**取舍**：段大小定在 1GB，是权衡的结果，不是随意的。

- **上界**：`RELSEG_SIZE * BLCKSZ` 必须小于 OS 的单文件大小上限。历史上 32 位系统的上限是 2GB / 4GB。
- **下界**：切得太碎，文件描述符就得多开。`md.c` 的 `md_seg_fds[forknum][]` 数组是每个打开的段一个条目，段越小，同样大小的 relation 占的 fd 越多。
- **整数溢出**：`pg_config.h.in` 的注释明确说默认取 1GB 是为了「avoid any possible integer-overflow problems within the OS」。

代价是：**段边界上的一次读/写不能跨段**。`mdreadv` 里直接 `elog(ERROR, "read crosses segment boundary")`（`src/backend/storage/smgr/md.c:mdreadv`）——所以缓冲池一次读多个连续块时，如果正好跨过 1GB 边界，就必须拆成两次 I/O。

**验证方法**：

```sql
-- 看 relation 的文件路径
SELECT pg_relation_filepath('t');
-- 看各 fork 的实际占用
SELECT pg_relation_size('t'), pg_relation_size('t', 'fsm'), pg_relation_size('t', 'vm');
```

`pg_relation_size` 的实现直接印证了段的语义——它**按段号逐个 stat**：

```c
// src/backend/utils/adt/dbsize.c:335-351
	for (segcount = 0;; segcount++)
	{
		struct stat fst;

		CHECK_FOR_INTERRUPTS();

		if (segcount == 0)
			snprintf(pathname, MAXPGPATH, "%s",
					 relationpath.str);
		else
			snprintf(pathname, MAXPGPATH, "%s.%u",
					 relationpath.str, segcount);

		if (stat(pathname, &fst) < 0)
		{
			if (errno == ENOENT)
				break;
```

第 0 段无后缀，第 N 段加 `.N`，遇到第一个不存在的段就停——这与 `_mdfd_segpath` 的命名规则完全对应。

想在本地看到多段文件，做一张超过 1GB 的表即可：

```sql
CREATE TABLE big (id bigint, payload text);
INSERT INTO big SELECT g, repeat('x', 100) FROM generate_series(1, 12000000) g;
SELECT pg_relation_filepath('big');
```

然后去 `$PGDATA/base/<dbOid>/` 下看，会看到 `16384`（第 0 段）和 `16384.1`（第 1 段）。

---

## 第 2 层：页 —— 8KB 里面装了什么

文件层管「第几页、第几个字节」，页层管「一页内部怎么排」。

`PageInit` 初始化一个新页的 header，三个偏移量划出可用空间：

```c
// src/backend/storage/page/bufpage.c:41-60
void
PageInit(Page page, Size pageSize, Size specialSize)
{
	PageHeader	p = (PageHeader) page;

	specialSize = MAXALIGN(specialSize);

	Assert(pageSize == BLCKSZ);
	Assert(pageSize > specialSize + SizeOfPageHeaderData);

	/* Make sure all fields of page are zero, as well as unused space */
	MemSet(p, 0, pageSize);

	p->pd_flags = 0;
	p->pd_lower = SizeOfPageHeaderData;
	p->pd_upper = pageSize - specialSize;
	p->pd_special = pageSize - specialSize;
	PageSetPageSizeAndVersion(page, pageSize, PG_PAGE_LAYOUT_VERSION);
	/* p->pd_prune_xid = InvalidTransactionId;		done by above MemSet */
}
```

- `pd_lower`：line pointer 数组的末尾（往下长）；
- `pd_upper`：tuple 存放区的末尾（往上长）；
- `pd_special`：special space 的起点——索引页把元数据放在页尾。

两个 `pd_upper` / `pd_special` 相等，说明**堆页没有 special space**，索引页才有。

`PageHeaderData` 的定义（`src/include/storage/bufpage.h:PageHeaderData`）：

```c
// src/include/storage/bufpage.h:159-174
typedef struct PageHeaderData
{
	/* XXX LSN is member of *any* block, not only page-organized ones */
	PageXLogRecPtr pd_lsn;		/* LSN: next byte after last byte of xlog
								 * record for last change to this page */
	uint16		pd_checksum;	/* checksum */
	uint16		pd_flags;		/* flag bits, see below */
	LocationIndex pd_lower;		/* offset to start of free space */
	LocationIndex pd_upper;		/* offset to end of free space */
	LocationIndex pd_special;	/* offset to start of special space */
	uint16		pd_pagesize_version;
	TransactionId pd_prune_xid; /* oldest prunable XID, or zero if none */
	ItemIdData	pd_linp[FLEXIBLE_ARRAY_MEMBER]; /* line pointer array */
} PageHeaderData;

typedef PageHeaderData *PageHeader;
```

**验证方法**：`pageinspect` 扩展可以直接读页内结构。

```sql
CREATE EXTENSION pageinspect;
SELECT lp, lp_off, lp_len, lp_flags FROM heap_page_items(get_raw_page('t', 0));
```

`lp_off` / `lp_len` 就是 line pointer 指向的 tuple 在页内的字节位置和长度，和 `pd_lower` / `pd_upper` 一起就能把一页的布局画出来。

---

## 第 3 层：fd —— 虚拟文件描述符

`md.c` 不直接调 `open()`，而是走 `fd.c` 的 VFD 池。原因很实际：PostgreSQL 可能同时打开成千上万个文件（每个 relation 的每个 fork 的每个 segment 都可能是一个 fd），远超进程默认的 `ulimit -n`。

`md.c` 拿到的 `File` 是个整数索引，不是 OS fd：

```c
// src/backend/storage/file/fd.c:1582-1585
PathNameOpenFile(const char *fileName, int fileFlags)
{
	return PathNameOpenFilePerm(fileName, fileFlags, pg_file_create_mode);
}
```

`PathNameOpenFilePerm` 内部调 `AllocateVfd()` 从 VFD 池里取一个槽位（`src/backend/storage/file/fd.c:AllocateVfd`），真正的 OS fd 由 `fd.c` 在需要时打开，并在超出上限时用 LRU 关掉最久没用的那些。VFD 池在 `InitFileAccess` 里初始化（`src/backend/storage/file/fd.c:InitFileAccess`）。

**验证方法**：

```sql
-- 看 backend 打开了多少文件
SELECT pid, count(*) FROM pg_ls_filenames_map() GROUP BY pid;
```

或者直接数进程的文件描述符：

```bash
ls /proc/$(pg_backend_pid())/fd | wc -l
```

`pg_ls_filenames_map()` 是 PG 18 新增的（`pg_ls_dir` / `pg_ls_filenames_map` 属于 `file` 扩展相关的新视图），能直接看到文件名到 fd 的映射。

---

## 取舍与代价

### 为什么用 smgr 抽象，而不是直接 open()

**替代方案**：让执行器直接 `open()` / `pread()`。代价是什么？

- **fd 数量失控**：每个 backend 都独立开自己的 fd，一百个连接 × 十个表 × 三个 fork 就是三千个 fd，而 fd 是**进程级**资源，per-process 的 `ulimit -n` 撑不住。
- **无法换实现**：`smgrsw[]` 这张表的存在就是为了让 md.c 之外的东西能替换掉它。PG 18 里 `bulk_write.c` 就是这么加进来的（`src/backend/storage/smgr/bulk_write.c:smgr_bulk_start_rel`）。
- **段的语义无处安放**：切段逻辑如果散落在执行器里，每个写路径都得重复一遍「算段号、开对应段、算段内偏移」。放在 `md.c` 里只有一处。

**代价**：多一层间接。每一次读写都要过 `smgrxxx` → `smgrsw[].smgr_xxx` → `mdxxx` → `fd.c` 四跳。PG 用两种方式摊平它：一是把 `mdreadv` / `mdwritev` 做成批量接口（一次 iovec 多个块），二是把 `smgr` 的实现细节藏进 `SMgrRelation` 里，让调用方只看到 `RelationGetSmgr()` 返回的句柄。

### 为什么用 relfilenumber 而不是 OID 做文件名

**替代方案**：文件名直接用 OID。

问题在于 OID 是**全局唯一**的，但文件名的实际形态是 `base/<dbOid>/<relNumber>`，而 relNumber 只在「某个数据库的某个表空间内」唯一。OID 全局唯一反而带来麻烦：它会随 OID 计数器耗尽、随 `pg_upgrade`、随逻辑复制而变化。

relfilenumber 是**独立分配**的（`GetNewRelFileNumber`，`src/backend/catalog/catalog.c:GetNewRelFileNumber`），和 OID 解耦。代价是多了一层映射要维护——这就是 `relmapper.c` 存在的理由，以及为什么 `pg_class` 里那个 `relfilenode` 为 0 时要去查映射表。

---

## 坑与校验

**坑 1：以为文件名里的数字就是 OID。**
在 PG 12 之后不是了。`TRUNCATE` 会分配新 relfilenumber，`RelationSetNewRelfilenumber` 会改写 `pg_class.relfilenode`（`src/backend/utils/cache/relcache.c:RelationSetNewRelfilenumber`）。校验方法：

```sql
SELECT c.oid, c.relfilenode, pg_relation_filepath(c.oid)
FROM pg_class c WHERE c.relname = 't';
```

**坑 2：以为 `RELSEG_SIZE` 是个能调的配置项。**

它不是 GUC，是**编译期常量**，由 `configure` 的 `--with-segsize` 决定（默认 1GB）。`initdb` 会把当时的值写进控制文件，PG 启动时拿它和编译进去的值比一次：

```c
// src/backend/access/transam/xlog.c:4456-4465
	if (ControlFile->relseg_size != RELSEG_SIZE)
		ereport(FATAL,
				(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
				 errmsg("database files are incompatible with server"),
			/* translator: %s is a variable name and %d is its value */
					 errdetail("The database cluster was initialized with %s %d,"
							   " but the server was compiled with %s %d.",
							   "RELSEG_SIZE", ControlFile->relseg_size,
							   "RELSEG_SIZE", RELSEG_SIZE),
					 errhint("It looks like you need to recompile or initdb.")));
```

对不上就是 FATAL，服务器直接起不来。「换个 `--with-segsize` 重编译就能打开老集群」不成立——段切分已经写进文件布局了，只能走 `pg_upgrade`。

**坑 3：以为 `pg_relation_filepath()` 指的就是那个表的全部文件。**

它只给主 fork 的**第 0 段**，路径里不带段号（`src/backend/utils/adt/dbsize.c:pg_relation_filepath`，结尾是 `relpathbackend(rlocator, backend, MAIN_FORKNUM)`）。一个 3GB 的表在磁盘上是四个文件，这个函数只告诉你第一个在哪。

按前缀找全貌：

```bash
MAIN=$(psql -Atc "select pg_relation_filepath('t')")
ls -l "$PGDATA/$MAIN"*
```

```sql
SELECT pg_relation_filepath('t') AS first_segment,
       pg_relation_size('t')     AS bytes_on_disk;
```

**坑 4：以为只有主 fork 会切段。**

`fsm` / `vm` fork 一样会被切，只是段名是「fork 名 + `.N`」：`src/backend/utils/adt/dbsize.c`、`24576.1`、`24576_fsm`、`24576_fsm.1`。`_mdfd_segpath()` 先算出 fork 路径再拼段号（`src/backend/storage/smgr/md.c:_mdfd_segpath`），两个后缀是**叠加**的，不是二选一。

手工去磁盘上翻文件时，只按主 fork 的名字找，会漏掉 fsm / vm 的段。

**坑 5：以为 `smgropen()` 返回的对象能一直拿着用。**

PG 17 之前 `smgropen()` 返回的 `SMgrRelation` 生命周期是「不明确的」；PG 17 起才在注释里写死：

```c
// src/backend/storage/smgr/smgr.c:225-238
/*
 * smgropen() -- Return an SMgrRelation object, creating it if need be.
 *
 * In versions of PostgreSQL prior to 17, this function returned an object
 * with no defined lifetime.  Now, however, the object remains valid for the
 * lifetime of the transaction, up to the point where AtEOXact_SMgr() is
 * called, making it much easier for callers to know for how long they can
 * hold on to a pointer to the returned object.  If this function is called
 * outside of a transaction, the object remains valid until smgrdestroy() or
 * smgrdestroyall() is called.  Background processes that use smgr but not
 * transactions typically do this once per checkpoint cycle.
 *
 * This does not attempt to actually open the underlying files.
 */
```

要跨事务持有就 `smgrpin()`；`smgrunpin()` 之后对象进「未钉住」列表，等 `AtEOXact_SMgr()` 回收（`src/backend/storage/smgr/smgr.c:smgrunpin`）。

`RelationGetSmgr()` 已经顺手 pin 了（`src/include/utils/rel.h:RelationGetSmgr`），所以按惯例取句柄不会出事——出事的是自己 `smgropen()` 之后忘了 pin。

**校验清单**：

| 想确认的事 | 怎么做 |
| --- | --- |
| 这个表的文件在哪 | `SELECT pg_relation_filepath('t');` |
| 这个表切成了几个段 | `ls -l "$PGDATA/$(psql -Atc "select pg_relation_filepath('t')")"*` |
| 段和 fork 的命名规则 | `_mdfd_segpath()`，`src/backend/storage/smgr/md.c:_mdfd_segpath` |
| 表实际占多少字节 | `SELECT pg_relation_size('t');`（逐段 `stat` 求和，`src/backend/utils/adt/dbsize.c:pg_relation_size`） |
| `RELSEG_SIZE` 变没变 | 启动时的控制文件校验，`src/backend/access/transam/xlog.c:ReadControlFile`；它不是 GUC |
| `SMgrRelation` 能不能留到下个事务 | 只有 `smgrpin()` 过的才行，见 `src/backend/storage/smgr/smgr.c` |

---

## 小结

PG 的存储层是三层叠起来的：`smgr` 抽象（`smgrsw[]` 派发表）挡住实现差异，`md.c` 负责段寻址，`fd.c` 负责虚拟文件描述符；页层 `bufpage.c` 在它们之上，关系层 `relmapper.c` 负责把 OID 翻译成 relfilenumber。

建表的路径是 `RelationCreateStorage()` → `smgrcreate()` → `mdcreate()` → `PathNameOpenFile(..., O_CREAT | O_EXCL)`。

写入的路径是 `smgrextend()` → `mdextend()`，段号由 `blkno / RELSEG_SIZE` 一次整除算出，段内偏移是 `blkno % RELSEG_SIZE`。

要记住的三条边界：`RELSEG_SIZE` 是编译期常量；fork 后缀与段后缀叠加；`SMgrRelation` 的生命周期止于事务边界。

---

# reference

1. 本篇行号对应 PostgreSQL 源码树 `REL_18_7`（commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）里的 `src/backend/storage/smgr/`（`smgr.c` / `md.c`）、`src/backend/storage/file/fd.c`、`src/backend/utils/cache/relmapper.c`。
2. PostgreSQL 官方文档 · Database Physical Storage：<https://www.postgresql.org/docs/18/storage.html>
3. PostgreSQL 官方文档 · Database File Layout：<https://www.postgresql.org/docs/18/storage-file-layout.html>
4. PostgreSQL 官方文档 · System Catalog `pg_class`：<https://www.postgresql.org/docs/18/catalog-pg-class.html>
5. <https://www.jianshu.com/p/1ab0ed41caa2>
