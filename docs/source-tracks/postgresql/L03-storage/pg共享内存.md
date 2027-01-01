---
description: "PostgreSQL 18 的两套共享内存：后端之间共享的主共享内存区（ShmemInitStruct / ShmemInitHash / RequestAddinShmemSpace）与后端与并行 worker 之间共享的动态共享内存 DSM。含初始化时机、LWLock 机制与观测手段。"
---
# pg共享内存

本文回答一个具体问题：PostgreSQL 18 里「共享内存」到底有几套东西，
各自在什么时机被创建、谁负责加锁、怎么用 SQL 把它观测出来。

源码基线是 PostgreSQL 18.x，源码树 `REL_18_7`
（commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）。文中行号均当场核过。

## 基本数据结构

### PGShmemHeader

主共享内存区只有一个，开头是这个头（`src/include/storage/pg_shmem.h:PGShmemHeader`）：

```c
// src/include/storage/pg_shmem.h:29-42
typedef struct PGShmemHeader	/* standard header for all Postgres shmem */
{
	int32		magic;			/* magic # to identify Postgres segments */
#define PGShmemMagic  679834894
	pid_t		creatorPID;		/* PID of creating process (set but unread) */
	Size		totalsize;		/* total size of segment */
	Size		freeoffset;		/* offset to first free space */
	dsm_handle	dsm_control;	/* ID of dynamic shared memory control seg */
	void	   *index;			/* pointer to ShmemIndex table */
#ifndef WIN32					/* Windows doesn't have useful inode#s */
	dev_t		device;			/* device data directory is on */
	ino_t		inode;			/* inode number of data directory */
#endif
} PGShmemHeader;
```

逐字段看：

| 字段 | 作用 |
| --- | --- |
| `magic` | 段标识，`PGShmemMagic = 679834894`；认错了说明挂错了段 |
| `totalsize` | 整段字节数，所有分配的上限 |
| `freeoffset` | 已用到的位置，也是**下一次分配的起点** |
| `dsm_control` | DSM 控制段的 handle —— 两套共享内存在这里接头 |
| `index` | 指向 `ShmemIndex` 哈希表（名字 → 共享结构） |
| `device` / `inode` | 数据目录的设备号与 inode，用来确认这段内存属于这个集群 |

`device`/`inode` 这一对是防串集群的关键：postmaster 用数据目录的
inode 号做种子生成 IPC key，再靠它确认挂上来的段是自己的。

### ShmemIndexEnt

`index` 指向的那张哈希表，元素是这个名字（`src/include/storage/shmem.h:key`）：

```c
// src/include/storage/shmem.h:53-60
/* this is a hash bucket in the shmem index table */
typedef struct
{
	char		key[SHMEM_INDEX_KEYSIZE];	/* string name */
	void	   *location;		/* location in shared mem */
	Size		size;			/* # bytes requested for the structure */
	Size		allocated_size; /* # bytes actually allocated */
} ShmemIndexEnt;
```

`key` 最多 48 字节（`SHMEM_INDEX_KEYSIZE`，`src/include/storage/shmem.h:SHMEM_INDEX_KEYSIZE`），
所以共享结构的**名字不能超过 48 字节**。

`size` 是申请时的大小，`allocated_size` 是实际分配的（按 cache line 对齐后更大）——
这两个字段分开，正是为了能报出「你申请的和上次不一样」这种错误。

## 初始化

- 全局变量

```c
// src/backend/storage/ipc/shmem.c:91
static HTAB *ShmemIndex = NULL; /* primary index hashtable for shmem */
```

```mermaid
graph TB
CreateSharedMemoryAndSemaphores-->PGSharedMemoryCreate-->shmget/shmat
```

### 初始化时机：postmaster 早期，而且只做一次

整条链在 `src/backend/storage/ipc/ipci.c:CreateSharedMemoryAndSemaphores`：

```c
// src/backend/storage/ipc/ipci.c:199-250
void
CreateSharedMemoryAndSemaphores(void)
{
	PGShmemHeader *shim;
	PGShmemHeader *seghdr;
	Size		size;
	int			numSemas;

	Assert(!IsUnderPostmaster);

	/* Compute the size of the shared-memory block */
	size = CalculateShmemSize(&numSemas);
	elog(DEBUG3, "invoking IpcMemoryCreate(size=%zu)", size);

	/*
	 * Create the shmem segment
	 */
	seghdr = PGSharedMemoryCreate(size, &shim);

	/*
	 * Make sure that huge pages are never reported as "unknown" while the
	 * server is running.
	 */
	Assert(strcmp("unknown",
				  GetConfigOption("huge_pages_status", false, false)) != 0);

	InitShmemAccess(seghdr);

	/*
	 * Create semaphores.  (This is done here for historical reasons.  We used
	 * to support emulating spinlocks with semaphores, which required
	 * initializing semaphores early.)
	 */
	PGReserveSemaphores(numSemas);

	/*
	 * Set up shared memory allocation mechanism
	 */
	InitShmemAllocation();

	/* Initialize subsystems */
	CreateOrAttachShmemStructs();

	/* Initialize dynamic shared memory facilities. */
	dsm_postmaster_startup(shim);

	/*
	 * Now give loadable modules a chance to set up their shmem allocations
	 */
	if (shmem_startup_hook)
		shmem_startup_hook();
}
```

`Assert(!IsUnderPostmaster)` 是这段代码最要紧的一句：
**创建共享内存只能在 postmaster 里做**，子进程只能 attach。

顺序也是固定的：先算大小 → 建段 → `InitShmemAccess` 记下基址
→ `InitShmemAllocation` 装好分配器 → 各子系统登记自己的结构
→ DSM 起来 → 预加载库通过 hook 追加自己的空间。

「算大小」这一步在 `src/backend/storage/ipc/ipci.c:CalculateShmemSize`：

```c
// src/backend/storage/ipc/ipci.c:88-120
Size
CalculateShmemSize(int *num_semaphores)
{
	Size		size;
	int			numSemas;

	/* Compute number of semaphores we'll need */
	numSemas = ProcGlobalSemas();

	/* Return the number of semaphores if requested by the caller */
	if (num_semaphores)
		*num_semaphores = numSemas;

	/*
	 * Size of the Postgres shared-memory block is estimated via moderately-
	 * accurate estimates for the big hogs, plus 100K for the stuff that's too
	 * small to bother with estimating.
	 *
	 * We take some care to ensure that the total size request doesn't
	 * overflow size_t.  If this gets through, we don't need to be so careful
	 * during the actual allocation phase.
	 */
	size = 100000;
	size = add_size(size, PGSemaphoreShmemSize(numSemas));
	size = add_size(size, hash_estimate_size(SHMEM_INDEX_SIZE,
											 sizeof(ShmemIndexEnt)));
	size = add_size(size, dsm_estimate_size());
	size = add_size(size, DSMRegistryShmemSize());
	size = add_size(size, BufferManagerShmemSize());
	size = add_size(size, LockManagerShmemSize());
	size = add_size(size, PredicateLockShmemSize());
	size = add_size(size, ProcGlobalShmemSize());
	size = add_size(size, XLogPrefetchShmemSize());
```

每个子系统贡献一个 `XxxShmemSize()`，加起来就是段的总量。
这解释了一个常见现象：**给共享内存加一个新结构，必须同时改
`CalculateShmemSize`**，否则启动时会报「段太小」。

最底下真正落到系统调用的是 `PGSharedMemoryCreate`
（`sysv_shmem.c:PGSharedMemoryCreate`），SysV 实现下就是 `shmget` + `shmat`
（`InternalIpcMemoryCreate()` 和 `src/backend/port/sysv_shmem.c:InternalIpcMemoryCreate`）。

`shared_memory_type` 可以在 `sysv` / `mmap` / `windows` 之间选
（枚举在 `src/include/storage/pg_shmem.h:SHMEM_TYPE_WINDOWS`）。

### 子系统登记与扩展登记

各子系统登记自己的结构，走的是 `CreateOrAttachShmemStructs`
（`src/backend/storage/ipc/ipci.c:CreateOrAttachShmemStructs`）：

```c
// src/backend/storage/ipc/ipci.c:267-286
static void
CreateOrAttachShmemStructs(void)
{
	/*
	 * Now initialize LWLocks, which do shared memory allocation and are
	 * needed for InitShmemIndex.
	 */
	CreateLWLocks();

	/*
	 * Set up shmem.c index hashtable
	 */
	InitShmemIndex();

	dsm_shmem_init();
	DSMRegistryShmemInit();

	/*
	 * Set up xlog, clog, and buffers
	 */
```

注意顺序：**LWLock 必须先建好**，因为 `InitShmemIndex` 自己要用 `ShmemIndexLock`。

扩展（`shared_preload_libraries` 里的 .so）要加空间，走
`RequestAddinShmemSpace`（`src/backend/storage/ipc/ipci.c:RequestAddinShmemSpace`）：

```c
// src/backend/storage/ipc/ipci.c:73-79
void
RequestAddinShmemSpace(Size size)
{
	if (!process_shmem_requests_in_progress)
		elog(FATAL, "cannot request additional shared memory outside shmem_request_hook");
	total_addin_request = add_size(total_addin_request, size);
}
```

**只能从 `shmem_request_hook` 里调**，否则直接 FATAL —— 因为段的大小在
`CreateSharedMemoryAndSemaphores` 之前就定死了。

## 处理逻辑

```mermaid
graph TB
ShmemInitStruct-->ShmemAlloc-->ShmemAllocRaw
```

### ShmemInitStruct：名字换地址

这是最该记住的一个函数（`src/backend/storage/ipc/shmem.c:ShmemInitStruct`）：

```c
// src/backend/storage/ipc/shmem.c:386-425
void *
ShmemInitStruct(const char *name, Size size, bool *foundPtr)
{
	ShmemIndexEnt *result;
	void	   *structPtr;

	LWLockAcquire(ShmemIndexLock, LW_EXCLUSIVE);

	if (!ShmemIndex)
	{
		PGShmemHeader *shmemseghdr = ShmemSegHdr;

		/* Must be trying to create/attach to ShmemIndex itself */
		Assert(strcmp(name, "ShmemIndex") == 0);

		if (IsUnderPostmaster)
		{
			/* Must be initializing a (non-standalone) backend */
			Assert(shmemseghdr->index != NULL);
			structPtr = shmemseghdr->index;
			*foundPtr = true;
		}
		else
		{
			/*
			 * If the shmem index doesn't exist, we are bootstrapping: we must
			 * be trying to init the shmem index itself.
			 *
			 * Notice that the ShmemIndexLock is released before the shmem
			 * index has been initialized.  This should be OK because no other
			 * process can be accessing shared memory yet.
			 */
			Assert(shmemseghdr->index == NULL);
			structPtr = ShmemAlloc(size);
			shmemseghdr->index = structPtr;
			*foundPtr = false;
		}
		LWLockRelease(ShmemIndexLock);
		return structPtr;
	}
```

语义只有一句：**按名字查，查不到就分配，查到了就返回已有的那个**。
`foundPtr` 告诉你走的是哪条路 —— 扩展据此决定是「初始化」还是「attach」。

后面那段（`src/backend/storage/ipc/shmem.c:ShmemInitStruct`）是两个关键分支：
查到已有的结构时，会核对 `result->size != size`，不一致直接报错；
没查到时走 `ShmemAllocRaw` 分配，并把新条目登记进 `ShmemIndex`。

**`ShmemInitStruct` 要求同一个名字每次申请的大小完全一样**，
否则报错 `ShmemIndex entry size is wrong for data structure`。
这是共享内存里少见的「显式契约」。

### ShmemInitHash：共享哈希表

哈希表版本多两步（`src/backend/storage/ipc/shmem.c:ShmemInitHash`）：

```c
// src/backend/storage/ipc/shmem.c:331-368
HTAB *
ShmemInitHash(const char *name,		/* table string name for shmem index */
			  long init_size,	/* initial table size */
			  long max_size,	/* max size of the table */
			  HASHCTL *infoP,	/* info about key and bucket size */
			  int hash_flags)	/* info about infoP */
{
	bool		found;
	void	   *location;

	/*
	 * Hash tables allocated in shared memory have a fixed directory; it can't
	 * grow or other backends wouldn't be able to find it. So, make sure we
	 * make it big enough to start with.
	 *
	 * The shared memory allocator must be specified too.
	 */
	infoP->dsize = infoP->max_dsize = hash_select_dirsize(max_size);
	infoP->alloc = ShmemAllocNoError;
	hash_flags |= HASH_SHARED_MEM | HASH_ALLOC | HASH_DIRSIZE;

	/* look it up in the shmem index */
	location = ShmemInitStruct(name,
							   hash_get_shared_size(infoP, hash_flags),
							   &found);

	/*
	 * if it already exists, attach to it rather than allocate and initialize
	 * new space
	 */
	if (found)
		hash_flags |= HASH_ATTACH;

	/* Pass location of hashtable header to hash_create */
	infoP->hctl = (HASHHDR *) location;

	return hash_create(name, init_size, infoP, hash_flags);
}
```

**关键取舍就在 `dsize` 那一句**：共享哈希表的**目录大小是固定的、不能长**，
因为别的后端得能自己算出同一个地址。所以 `max_size` 必须在建表时就给准，
超了会退化（桶挤在一起）。

### ShmemAlloc：段内的分配器

`ShmemAlloc` 只包了一层错误处理（`src/backend/storage/ipc/shmem.c:ShmemAlloc`），
真正干活的是 `ShmemAllocRaw`（`src/backend/storage/ipc/shmem.c:ShmemAllocRaw`）：

```c
// src/backend/storage/ipc/shmem.c:185-227
static void *
ShmemAllocRaw(Size size, Size *allocated_size)
{
	Size		newStart;
	Size		newFree;
	void	   *newSpace;

	/*
	 * Ensure all space is adequately aligned.  We used to only MAXALIGN this
	 * space but experience has proved that on modern systems that is not good
	 * enough.  Many parts of the system are very sensitive to critical data
	 * structures getting split across cache line boundaries.  To avoid that,
	 * attempt to align the beginning of the allocation to a cache line
	 * boundary.  The calling code will still need to be careful about how it
	 * uses the allocated space - e.g. by padding each element in an array of
	 * structures out to a power-of-two size - but without this, even that
	 * won't be sufficient.
	 */
	size = CACHELINEALIGN(size);
	*allocated_size = size;

	Assert(ShmemSegHdr != NULL);

	SpinLockAcquire(ShmemLock);

	newStart = ShmemSegHdr->freeoffset;

	newFree = newStart + size;
	if (newFree <= ShmemSegHdr->totalsize)
	{
		newSpace = (char *) ShmemBase + newStart;
		ShmemSegHdr->freeoffset = newFree;
	}
	else
		newSpace = NULL;

	SpinLockRelease(ShmemLock);

	/* note this assert is okay with newSpace == NULL */
	Assert(newSpace == (void *) CACHELINEALIGN(newSpace));

	return newSpace;
}
```

**主共享内存区就是一个大 bump 分配器**：`freeoffset` 单调递增，
只往一头分配，**不回收**。释放共享内存靠的是「逻辑上废弃」，
真正的复用要等下一轮重启把段重建。

每块都 `CACHELINEALIGN` 到 cache line 边界，是为了让关键结构不被拆到两条 cache line 上。

## 动态共享内存（DSM）

DSM 是**第二套**共享内存，专门解决「运行时才需要多少、事先不知道」的问题。
典型用户是并行查询的 worker：主后端 fork 出 worker，
两者之间要共享中间结果。

### 控制段与 handle

DSM 的句柄是 32 位无符号整数（`src/include/storage/dsm_impl.h:dsm_handle`）：

```c
// src/include/storage/dsm_impl.h:54-58
/* A "name" for a dynamic shared memory segment. */
typedef uint32 dsm_handle;

/* Sentinel value to use for invalid DSM handles. */
#define DSM_HANDLE_INVALID ((dsm_handle) 0)
```

`0` 是哨兵值，表示「无效」。句柄只是个不透明的 32 位 ID，
真正的映射靠底层实现（posix / sysv / windows / mmap 四种，
见 `src/include/storage/dsm_impl.h:DSM_IMPL_POSIX`）。

postmaster 启动时建一个**控制段**（`src/backend/storage/ipc/dsm.c:dsm_postmaster_startup`）：

```c
// src/backend/storage/ipc/dsm.c:176-199
void
dsm_postmaster_startup(PGShmemHeader *shim)
{
	void	   *dsm_control_address = NULL;
	uint32		maxitems;
	Size		segsize;

	Assert(!IsUnderPostmaster);

	/*
	 * If we're using the mmap implementations, clean up any leftovers.
	 * Cleanup isn't needed on Windows, and happens earlier in startup for
	 * POSIX and System V shared memory, via a direct call to
	 * dsm_cleanup_using_control_segment.
	 */
	if (dynamic_shared_memory_type == DSM_IMPL_MMAP)
		dsm_cleanup_for_mmap();

	/* Determine size for new control segment. */
	maxitems = PG_DYNSHMEM_FIXED_SLOTS
		+ PG_DYNSHMEM_SLOTS_PER_BACKEND * MaxBackends;
	elog(DEBUG2, "dynamic shared memory system will support %u segments",
		 maxitems);
	segsize = dsm_control_bytes_needed(maxitems);
```

**控制段的槽位数是死的**：`64 + 5 × MaxBackends`
（常量在 `src/backend/storage/ipc/dsm.c:PG_DYNSHMEM_FIXED_SLOTS`）。
超出这个数就没有槽位可用了 —— 这是 DSM 的硬上限。

### dsm_create 与 dsm_attach

`dsm_create`（`src/backend/storage/ipc/dsm.c:dsm_create`）有个容易被忽略的分支：
如果主共享内存区里预留了一块空间，就从那儿切，不另外建段。

```c
// src/backend/storage/ipc/dsm.c:543-559
	if (dsm_main_space_fpm)
	{
		npages = size / FPM_PAGE_SIZE;
		if (size % FPM_PAGE_SIZE > 0)
			++npages;

		LWLockAcquire(DynamicSharedMemoryControlLock, LW_EXCLUSIVE);
		if (FreePageManagerGet(dsm_main_space_fpm, npages, &first_page))
		{
			/* We can carve out a piece of the main shared memory segment. */
			seg->mapped_address = (char *) dsm_main_space_begin +
				first_page * FPM_PAGE_SIZE;
			seg->mapped_size = npages * FPM_PAGE_SIZE;
			using_main_dsm_region = true;
			/* We'll choose a handle below. */
		}
	}
```

那块预留空间叫 `Preallocated DSM`（`src/backend/storage/ipc/dsm.c:dsm_shmem_init`），
大小是 `min_dynamic_shared_memory`（默认 0，即不预留）。
它的意义是：**把 DSM 段放进主共享内存区，就不用再走一遍 IPC key 协商**，
创建和 attach 都变成纯指针运算。

`dsm_attach`（`src/backend/storage/ipc/dsm.c:dsm_attach`）则相反：拿着 handle 去找映射，
找不到就报错。

### 命名段：DSM registry

想按名字共享一段 DSM，用 `GetNamedDSMSegment`
（`src/backend/storage/ipc/dsm_registry.c:GetNamedDSMSegment`）：

```c
// src/backend/storage/ipc/dsm_registry.c:131-168
void *
GetNamedDSMSegment(const char *name, size_t size,
				   void (*init_callback) (void *ptr), bool *found)
{
	DSMRegistryEntry *entry;
	MemoryContext oldcontext;
	void	   *ret;
	dsm_segment *seg;

	Assert(found);

	if (!name || *name == '\0')
		ereport(ERROR,
				(errmsg("DSM segment name cannot be empty")));

	if (strlen(name) >= offsetof(DSMRegistryEntry, handle))
		ereport(ERROR,
				(errmsg("DSM segment name too long")));

	if (size == 0)
		ereport(ERROR,
				(errmsg("DSM segment size must be nonzero")));

	/* Be sure any local memory allocated by DSM/DSA routines is persistent. */
	oldcontext = MemoryContextSwitchTo(TopMemoryContext);

	/* Connect to the registry. */
	init_dsm_registry();

	entry = dshash_find_or_insert(dsm_registry_table, name, found);
	if (!(*found))
	{
		entry->handle = DSM_HANDLE_INVALID;
		entry->size = size;
	}
	else if (entry->size != size)
		ereport(ERROR,
				(errmsg("requested DSM segment size does not match size of existing segment")));
```

注册表本身又是一块共享结构（`src/backend/storage/ipc/dsm_registry.c:DSMRegistryShmemInit`）：

```c
// src/backend/storage/ipc/dsm_registry.c:68-83
void
DSMRegistryShmemInit(void)
{
	bool		found;

	DSMRegistryCtx = (DSMRegistryCtxStruct *)
		ShmemInitStruct("DSM Registry Data",
						DSMRegistryShmemSize(),
						&found);

	if (!found)
	{
		DSMRegistryCtx->dsah = DSA_HANDLE_INVALID;
		DSMRegistryCtx->dshh = DSHASH_HANDLE_INVALID;
	}
}
```

注册表用的是 **DSHASH**（动态共享哈希表，挂在 DSA 上），
所以它能长大 —— 这是它和 `ShmemInitHash` 的关键区别。

## 轻量锁 LWLock

共享内存意味着多进程同时读写同一块内存，锁是必需品。
PG 用的是**轻量锁 LWLock**：一个自旋锁 + 等待队列，不进内核。

结构体很小（`src/include/storage/lwlock.h:LWLock`）：

```c
// src/include/storage/lwlock.h:41-50
typedef struct LWLock
{
	uint16		tranche;		/* tranche ID */
	pg_atomic_uint32 state;		/* state of exclusive/nonexclusive lockers */
	proclist_head waiters;		/* list of waiting PGPROCs */
#ifdef LOCK_DEBUG
	pg_atomic_uint32 nwaiters;	/* number of waiters */
	struct PGPROC *owner;		/* last exclusive owner of the lock */
#endif
} LWLock;
```

注意 `state` 是 `pg_atomic_uint32` —— **状态位用原子操作改**，
这正是它比普通 mutex 轻的原因：抢锁失败时进内核睡眠，
抢成功时全程用户态。

每个锁还独占一条 cache line（`src/include/storage/lwlock.h:LWLOCK_PADDED_SIZE`）：

```c
// src/include/storage/lwlock.h:62-72
#define LWLOCK_PADDED_SIZE	PG_CACHE_LINE_SIZE

StaticAssertDecl(sizeof(LWLock) <= LWLOCK_PADDED_SIZE,
				 "Miscalculated LWLock padding");

/* LWLock, padded to a full cache line size */
typedef union LWLockPadded
{
	LWLock		lock;
	char		pad[LWLOCK_PADDED_SIZE];
} LWLockPadded;
```

固定的锁在 `src/include/storage/lwlocklist.h` 那一串 `PG_LWLOCK(1, ShmemIndex)` 里，
编号从 1 开始（0 曾经是 `BufFreelistLock`）。

### LWLockAcquire：为什么是「唤醒后重试」

`LWLockAcquire`（`src/backend/storage/lmgr/lwlock.c:LWLockAcquire`）的注释里，
作者把设计取舍写得很清楚：

```c
// src/backend/storage/lmgr/lwlock.c:1221-1236
	/*
	 * Loop here to try to acquire lock after each time we are signaled by
	 * LWLockRelease.
	 *
	 * NOTE: it might seem better to have LWLockRelease actually grant us the
	 * lock, rather than retrying and possibly having to go back to sleep. But
	 * in practice that is no good because it means a process swap for every
	 * lock acquisition when two or more processes are contending for the same
	 * lock.  Since LWLocks are normally used to protect not-very-long
	 * sections of computation, a process needs to be able to acquire and
	 * release the same lock many times during a single CPU time slice, even
	 * in the presence of contention.  The efficiency of being able to do that
	 * outweighs the inefficiency of sometimes wasting a process dispatch
	 * cycle because the lock is not free when a released waiter finally gets
	 * to run.  See pgsql-hackers archives for 29-Dec-01.
	 */
```

一句话：**释放方不直接传锁，唤醒等待者后让它自己再抢一次**。
代价是可能多一次进程切换，收益是避免「传锁」把两个进程强行绑定在同一 CPU 上。

## 对外接口

| 接口 | 声明位置 | 用途 | 谁在用 |
| --- | --- | --- | --- |
| `ShmemInitStruct(name, size, &found)` | `src/include/storage/shmem.h:ShmemInitStruct` | 按名字申请/挂接一段共享内存 | 绝大多数子系统 |
| `ShmemInitHash(name, init, max, &info, flags)` | `src/include/storage/shmem.h:ShmemInitHash` | 建一张共享哈希表 | 锁管理器、失效队列等 |
| `ShmemAlloc(size)` | `src/include/storage/shmem.h:ShmemAlloc` | 在主共享内存区里裸分配 | 内部使用居多 |
| `RequestAddinShmemSpace(size)` | `src/include/storage/shmem.h:RequestAddinShmemSpace` | 预加载扩展申请额外空间 | `shared_preload_libraries` 里的 .so |
| `dsm_create(size, flags)` | `src/include/storage/dsm.h:dsm_create` | 建一段动态共享内存 | 并行查询、逻辑复制 |
| `dsm_attach(handle)` | `src/include/storage/dsm.h:dsm_attach` | 按 handle 挂接 DSM 段 | worker 进程 |
| `GetNamedDSMSegment(name, size, cb, &found)` | `src/backend/storage/ipc/dsm_registry.c:GetNamedDSMSegment` | 按名字取 DSM 段 | 扩展 |
| `LWLockAcquire / LWLockRelease` | `src/include/storage/lwlock.h:LWLockAcquire` | 轻量锁 | 全局 |

## 怎么观测

### pg_shmem_allocations：主共享内存区用了多少

视图 `pg_shmem_allocations` 定义在 `src/backend/catalog/system_views.sql`，
实现在 `src/backend/storage/ipc/shmem.c:pg_get_shmem_allocations`：

```c
// src/backend/storage/ipc/shmem.c:490-519
Datum
pg_get_shmem_allocations(PG_FUNCTION_ARGS)
{
#define PG_GET_SHMEM_SIZES_COLS 4
	ReturnSetInfo *rsinfo = (ReturnSetInfo *) fcinfo->resultinfo;
	HASH_SEQ_STATUS hstat;
	ShmemIndexEnt *ent;
	Size		named_allocated = 0;
	Datum		values[PG_GET_SHMEM_SIZES_COLS];
	bool		nulls[PG_GET_SHMEM_SIZES_COLS];

	InitMaterializedSRF(fcinfo, 0);

	LWLockAcquire(ShmemIndexLock, LW_SHARED);

	hash_seq_init(&hstat, ShmemIndex);

	/* output all allocated entries */
	memset(nulls, 0, sizeof(nulls));
	while ((ent = (ShmemIndexEnt *) hash_seq_search(&hstat)) != NULL)
	{
		values[0] = CStringGetTextDatum(ent->key);
		values[1] = Int64GetDatum((char *) ent->location - (char *) ShmemSegHdr);
		values[2] = Int64GetDatum(ent->size);
		values[3] = Int64GetDatum(ent->allocated_size);
		named_allocated += ent->allocated_size;

		tuplestore_putvalues(rsinfo->setResult, rsinfo->setDesc,
							 values, nulls);
	}
```

看它的输出：

```sql
-- 主共享内存区里每个结构占了多少
SELECT name, off, size, allocated_size
FROM pg_shmem_allocations
ORDER BY allocated_size DESC
LIMIT 20;
```

PG 18.7 上跑出来的前几行长这样（`off` 是该结构在段内的字节偏移）：

```
      name      |    off    |   size    | allocated_size
---------------+-----------+-----------+----------------
 Buffer Blocks |   6785664 | 134221824 |      134221824
 <anonymous>   |           |   4747776 |        4747776
 XLOG Ctl      |     60928 |   4208200 |        4208256
```

末尾还有两行是「匿名的」（没进 `ShmemIndex` 的裸分配）和「还没用掉的」，
这两行能告诉你段的利用率。

**这个视图要 `pg_read_all_stats` 角色**（`src/backend/catalog/system_views.sql`），
普通用户看不到。

### pg_backend_memory_contexts：注意它看的是本地内存

`pg_backend_memory_contexts` 经常被误当成共享内存视图，其实不是。
它实现于 `src/backend/utils/adt/mcxtfuncs.c:pg_get_backend_memory_contexts` 的
`pg_get_backend_memory_contexts`，遍历的是**当前后端的 `TopMemoryContext` 树**：

```c
// src/backend/utils/adt/mcxtfuncs.c:202-215
	/*
	 * Here we use a non-recursive algorithm to visit all MemoryContexts
	 * starting with TopMemoryContext.  The reason we avoid using a recursive
	 * algorithm is because we want to assign the context_id breadth-first.
	 * I.e. all contexts at level 1 are assigned IDs before contexts at level
	 * 2.  Because contexts closer to TopMemoryContext are less likely to
	 * change, this makes the assigned context_id more stable.  Otherwise, if
	 * the first child of TopMemoryContext obtained an additional grandchild,
	 * the context_id for the second child of TopMemoryContext would change.
	 */
	contexts = list_make1(TopMemoryContext);

	/* TopMemoryContext will always have a context_id of 1 */
	context_id = 1;
```

**要看共享内存，用 `pg_shmem_allocations`；要看某个后端的私有内存，
才用 `pg_backend_memory_contexts`。** 这两件事别混。

注意这个视图**没有 `backend_pid` 列** —— 它只看**当前后端自己**的内存上下文
（列是 `name` / `ident` / `type` / `level` / `path` / `total_bytes` 等，
见 `src/include/catalog/pg_proc.dat`）。

要看别的后端得用 `pg_log_backend_memory_contexts(pid)` 那个函数。

```sql
-- 当前后端的私有内存上下文（不是共享内存）
SELECT name, ident, type, level, total_bytes
FROM pg_backend_memory_contexts
ORDER BY total_bytes DESC
LIMIT 10;
```

### 谁在等 LWLock

等轻量锁的会话在 `pg_stat_activity` 里看得到：

```sql
SELECT pid, wait_event_type, wait_event, query
FROM pg_stat_activity
WHERE wait_event_type = 'LWLock';
```

`wait_event` 的取值来自 `src/backend/utils/activity/wait_event_names.txt` 起的
`WaitEventLWLock` 段，例如 `ShmemIndex`、`ProcArray`、`WALWrite`。
拿到名字就知道卡在哪把锁上 —— `ShmemIndex` 忙，通常是有人在建共享结构。

### DSM 段在操作系统里长什么样

DSM 段不进 `ipcs` —— posix 实现的 DSM 用的是 `shm_open` + `mmap`
（`src/backend/storage/ipc/dsm_impl.c:dsm_impl_posix`），不是 SysV 的 `shmget`，
所以 `ipcs` 里看不到它。要看它得看 PG 自己的账：

```sql
-- DSM 用哪种底层实现（posix / sysv / windows / mmap）
SHOW dynamic_shared_memory_type;
-- 在主共享内存区里预留多少给 DSM（默认 0）
SHOW min_dynamic_shared_memory;
```

`min_dynamic_shared_memory` 就是「在主共享内存区里预留多少给 DSM」，
默认 0；`dynamic_shared_memory_type` 默认是 `posix`。

## 取舍：两套共享内存怎么选

| 需求 | 用哪套 | 代价 |
| --- | --- | --- |
| 所有后端都要读写的固定结构 | 主共享内存区 + `ShmemInitStruct` | 大小必须在启动前算准 |
| 共享哈希表 | `ShmemInitHash` | 目录大小固定，超了会退化 |
| 运行时才知道要多少空间 | DSM（`dsm_create`） | 段数有硬上限（`64 + 5×MaxBackends`） |
| 按名字共享一段动态内存 | DSM registry（`GetNamedDSMSegment`） | 名字长度受限，大小必须一致 |
| 只有本后端用 | 进程私有内存 + `MemoryContext` | 无跨进程能力 |

**主共享内存区 vs DSM 的根本差别是「谁分配」**：
主共享内存区由 postmaster 一次性定大小、bump 分配、不回收；
DSM 由各个后端在运行时申请、用完可回收（有引用计数）。

换句话说：主共享内存区适合**生命周期等于集群**的结构，
DSM 适合**生命周期等于一次查询**的结构。

另一个取舍是 `shared_memory_type`：SysV 共享内存受系统的
`SHMMAX` / `SHMALL` 限制，而且 `shmget` 需要一个全局唯一的 key；
mmap（匿名映射）绕开了这些限制，还能配合 huge pages。
代价是 mmap 实现下要自己清理上一轮遗留的段。

## 坑

### 坑一：同名不同尺寸

同一个共享结构名，两处代码申请了不同大小，后启动的那个会拿到：

```
```

**共享结构的大小必须是一个编译期常量**，不能让调用方各填各的。

### 坑二：在错误的地方申请扩展空间

`RequestAddinShmemSpace` 写错了位置：

```
```

因为主共享内存区的大小在 `CreateSharedMemoryAndSemaphores` 里就定死了。
正确做法是在 `shmem_request_hook` 里申请，在 `shmem_startup_hook` 里使用。

### 坑三：以为 `pg_backend_memory_contexts` 能看共享内存

它看的是**当前后端的私有内存上下文树**。
共享内存要看 `pg_shmem_allocations`，DSM 要看 `dynamic_shared_memory_type`
和 `min_dynamic_shared_memory` 这两个 GUC。

顺带一个命名坑：PG 里**没有** `dynamic_shared_memory` 这个 GUC，
写 `SHOW dynamic_shared_memory;` 会直接报
`unrecognized configuration parameter "dynamic_shared_memory"` ——
带 `_type` 后缀的才是正主。

### 坑四：主共享内存区不会回收

`ShmemAllocRaw` 只把 `freeoffset` 往前推，没有 free 的概念。
「删掉」一个共享结构只是逻辑上不再用它，那块内存**一直占着**直到重启。
所以共享结构只适合长期存在的东西，不适合当作动态缓冲区。

### 坑五：DSM 段数有上限

控制段的槽位是 `64 + 5 × MaxBackends`，用满了就申请不到了。
并行查询 worker 开太多、或者大量会话同时要 DSM 段时，
会出现 `could not map dynamic shared memory segment` 一类的报错。
调大 `max_worker_processes` 能提高上限，但这是全局决定，代价不小。

## 小结

PG 18 的共享内存是**两套东西**：

- **主共享内存区**：postmaster 在启动早期一次性建段、算好大小，
  之后所有子系统用 `ShmemInitStruct` / `ShmemInitHash` 按名字登记进去；
  分配器是个只进不退的 bump 分配器，每块按 cache line 对齐。
- **动态共享内存 DSM**：运行时按需申请，句柄是 32 位整数，
  控制段在主共享内存区里，段数上限 `64 + 5 × MaxBackends`；
  命名段走 DSM registry（DSHASH，可以长大）。

连接两者的点是 `PGShmemHeader.dsm_control` 那个字段。
保护共享内存的锁是 LWLock —— 用户态自旋 + 等待队列，
释放方只唤醒不传锁，让等待者自己再抢一次。

观测上记牢一条：**共享内存看 `pg_shmem_allocations`，
私有内存看 `pg_backend_memory_contexts`**，两者别混。
