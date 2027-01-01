---
description: "把一台运行中的 PostgreSQL 18.7 当成现场：ipcs 里凭空多出的那段、pg_locks 里 granted=f 的一行、/dev/shm 里冒出的文件、一个真跑得通的扩展、两种生产报错、一次重启清零——六个现场对着 REL_18_7 源码逐一落地。"
tldr: "多进程架构没有全局变量，共享内存就是所有 backend 都进得来的那间机房：启动时一次性建段、按名字登记、bump 分配不回收；运行期的等待、并行、扩展和报错都能在现场找到对应物；重启即回收。"
difficulty: 3
---

# 共享内存：六个现场与源码对照

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,在一台真跑的 PostgreSQL 18.7 上以六个运行现场对照 REL_18_7 源码,拆共享内存的创建、登记、并发、动态段与故障面 | 2026-12-16 |

> 「共享内存」这个词读十遍，不如 `ipcs -m` 看一眼。本文把一台运行中的
> PostgreSQL 18.7 当成现场，六个你亲手就能复现的场景，逐一对回 REL_18_7
> 源码。前置：
>
> - [缓冲区管理](../learning-path/05-buffer-manager.md)——共享内存里最大的一块就是缓冲池，那篇讲页怎么在其中流转
> - [Latch 机制详解](../postgresql-latch-mechanism/index.html)——本文第二幕的唤醒链，那边有Latch 的完整拆解
> - [pg共享内存](../pg共享内存.md)——两套共享内存的数据结构与 API 走查，本文不重复的细节以那篇为准

## 0. 钩子：156966912 字节

先看现场。一台刚启动的 PostgreSQL（`shared_memory_type = sysv`），
`ipcs -m` 里凭空多出一段：

```text
------ Shared Memory Segments --------
key        shmid      owner      perms      bytes      nattch     status
0x0c5276e6 4          dys        600        156966912  9
```

156966912 字节，九个进程挂着它。postmaster、checkpointer、三个 io
worker、bgwriter、walwriter、两个 launcher——每一个都能直接读写这一段。
**它们是九个独立进程，地址空间互不相通**，凭什么共享这 150 MB？

答案就是本文的全部内容：PostgreSQL 是多进程架构，没有线程可用的
「进程内全局变量」，所以数据库的全部公共状态——缓冲池、锁表、事务
ID 生成器、进程数组、统计——都住在这段共享内存里。剩下的六个现场，
就是带你把这段内存的出生、使用、扩容、故障和死亡各看一遍。

## 1. 第一幕 启动：ipcs 里那段内存是怎么来的

### 1.1 key 是数据目录的 inode

换个数据目录再 `ipcs -m`，key 就不一样——因为 key 不是随机的，
是从数据目录算出来的（`src/backend/port/sysv_shmem.c:PGSharedMemoryCreate`）：

```c
// src/backend/port/sysv_shmem.c:706-713
	struct stat statbuf;
	Size		sysvsize;

	/*
	 * We use the data directory's ID info (inode and device numbers) to
	 * positively identify shmem segments associated with this data dir, and
	 * also as seeds for searching for a free shmem key.
	 */
```

注释说得直白：拿数据目录的 inode 和设备号做种子找空闲 key
（`sysv_shmem.c:PGSharedMemoryCreate` 的
`NextShmemSegID = statbuf.st_ino`）。所以同一个数据目录反复重启，
key 稳定不变——我们的实验集群重启后 key 一直是 `0x0c5276e6`，
只有内核分配的 shmid 从 4 变成 15。

这份稳定还顺带解决了一个安全问题：挂着别的集群的段没有意义，
inode 对不上就是别人的段（`src/include/storage/pg_shmem.h:PGShmemHeader`
那对 `device`/`inode` 字段就是干这个的）。

### 1.2 大小是启动前算出来的总账

段要一次建好、之后不能再长，所以建段前得把所有子系统的需求加总
（`src/backend/storage/ipc/ipci.c:CalculateShmemSize` 的 `CalculateShmemSize`）：

```c
// src/backend/storage/ipc/ipci.c:101-114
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
```

每个子系统贡献一个 `XxxShmemSize()`，逐项 `add_size`。我们这台机器
算出来的就是 156966912——大头是 `shared_buffers = 128MB`（缓冲池
本体 134221824 字节 + 描述符等元数据）。

**要加一个常驻共享结构，就得在这一串里加一行**；漏了，启动时
`ShmemAlloc` 分配到它就 `out of shared memory`。

真正的系统调用就藏在这条链的末端：`PGSharedMemoryCreate`
（`src/backend/port/sysv_shmem.c:PGSharedMemoryCreate`）拿到 key 和 size，转手交给
`InternalIpcMemoryCreate`（`src/backend/port/sysv_shmem.c:InternalIpcMemoryCreate`）。

里面那句 `shmget(memKey, size, IPC_CREAT | IPC_EXCL | IPCProtection)`
（`src/backend/port/sysv_shmem.c:InternalIpcMemoryCreate`）才是真正向内核要内存的地方。
第五幕的启动失败报错，砸的就是这一行。

这条挂载链是第一幕的骨架，画在一起：

```mermaid
flowchart TB
    K["数据目录 inode<br/>key = st_ino（1.1 节）"]
    A["CalculateShmemSize 算总账<br/>逐子系统 add_size（1.2 节）"]
    B["PGSharedMemoryCreate<br/>InternalIpcMemoryCreate"]
    C["shmget(key, size,<br/>IPC_CREAT|IPC_EXCL|IPCProtection)"]
    D["段头 PGShmemHeader<br/>totalsize / freeoffset / index / dsm_control"]
    E["ShmemInitStruct 按名登记<br/>ShmemIndex：名字 → 地址（1.6 节）"]
    F["fork 继承映射<br/>九个进程看到同一段（1.5 节）"]
    G["FATAL: could not create<br/>shared memory segment（5.2 节）"]

    K --> A
    A --> B
    B --> C
    C -->|"成功"| D
    D --> E
    E --> F
    C -.->|"SHMMAX / SHMALL 拦下"| G
```

### 1.3 段的开头：PGShmemHeader

段建成后的第一个住户是定长的头（`src/include/storage/pg_shmem.h:PGShmemHeader`）：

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

四个字段各管一件事：`totalsize` 是总账上限；`freeoffset` 是分配器
游标（§1.4 的主角）；`index` 指向 `ShmemIndex`——一张
「名字 → 地址」的哈希表，段内所有按名登记的结构都靠它找得到；
`dsm_control` 指向动态共享内存的控制段——主共享内存区和 DSM 两套
体系在这里接头（第三幕）。

### 1.4 分配器是一个只进不退的游标

所有 `ShmemInitStruct` 的申请最终落到这里
（`src/backend/storage/ipc/shmem.c:ShmemAllocRaw` 的 `ShmemAllocRaw`）：

```c
// src/backend/storage/ipc/shmem.c:208-219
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
```

一个自旋锁保护下的 bump 分配：游标前移，永不回头。没有 free——
「释放」共享结构只有逻辑上的废弃，物理复用要等下次重启把整段
推倒重建（第六幕）。另外每块分配先过 `CACHELINEALIGN`
（`src/backend/storage/ipc/shmem.c:ShmemAllocRaw`），避免关键结构被拆在两条
cache line 上——第四幕里你会看到这笔开销真实存在。

### 1.5 每个后端怎么看见同一份：fork 继承

九个进程为什么能访问同一段？Unix 上答案朴素得惊人：**fork 继承
映射**。postmaster 把段映射进自己的地址空间，之后每个子进程 fork
出来时原样带着这份映射——连虚拟地址都一样。源码注释自己把这事
写明了（`src/backend/storage/lmgr/lock.c`）：

```c
// src/backend/storage/lmgr/lock.c:432-443
/*
 * Initialize the lock manager's shmem data structures.
 *
 * This is called from CreateSharedMemoryAndSemaphores(), which see for more
 * comments.  In the normal postmaster case, the shared hash tables are
 * created here, and backends inherit pointers to them via fork().  In the
 * EXEC_BACKEND case, each backend re-executes this code to obtain pointers to
 * the already existing shared hash tables.  In either case, each backend must
 * also call InitLockManagerAccess() to create the locallock hash table.
 */
void
LockManagerShmemInit(void)
```

现场证据用 `nattch` 拍最直观——它是内核记的「这段内存有几个进程
挂着」的计数：

```text
会话连入期间:  0x0c5276e6 4  dys  600  156966912  10
会话退出之后:  0x0c5276e6 4  dys  600  156966912  9
```

每来一个 backend，计数加一。基线的九个，就是第一节开头数过的
postmaster 加八个后台进程。

### 1.6 SQL 里看家底：pg_shmem_allocations

段里都有什么、各自多大，一张视图全给：

```sql
SELECT name, off, size, allocated_size
FROM pg_shmem_allocations
ORDER BY allocated_size DESC
LIMIT 12;
```

18.7 上的真实输出：

```text
         name         |    off    |   size    | allocated_size
----------------------+-----------+-----------+----------------
 Buffer Blocks        |   6785664 | 134221824 |      134221824
 <anonymous>          |           |   4747776 |        4747776
 XLOG Ctl             |     60928 |   4208200 |        4208256
 AioHandleIOV         | 150414592 |   2850816 |        2850816
                      | 154691840 |   2275072 |        2275072
 AioHandle            | 148811008 |   1603584 |        1603584
 AioHandleData        | 153265408 |   1425408 |        1425408
 Buffer Descriptors   |   5737088 |   1048576 |        1048576
 transaction          |   4269824 |    529568 |         529664
 Checkpointer Data    |   147741952 |    524344 |        524416
 Checkpoint BufferIds | 141269632 |    327680 |         327680
 RWConflictPool       | 146524032 |    326424 |        326528
```

怎么读这份清单：

- **Buffer Blocks** 是缓冲池的本体，134 MB，`off = 6785664`——
  它前面已经住进了信号量、ShmemIndex、LWLock 数组等小户。
- **size 与 allocated_size 两列的差**就是对齐开销：`XLOG Ctl` 申请
  4208200、实发 4208256，差值是补到边界用的垫子。1.4 节的
  `CACHELINEALIGN` 落到账面上就是这样。
- **`<anonymous>`** 是没走 `ShmemInitStruct` 的裸分配，不在
  ShmemIndex 里挂号，所以只有大小没有名字。

那张「名字 → 地址」的表本身也是段内的一个住户
（`src/include/storage/shmem.h:key`，键长度上限
`SHMEM_INDEX_KEYSIZE = 48` 字节）。

登记接口 `ShmemInitStruct`（`src/backend/storage/ipc/shmem.c:ShmemInitStruct`）
有一条硬契约：**同名结构两次申请的大小必须完全一致**，否则
`ShmemInitStruct()` 直接报
`ShmemIndex entry size is wrong for data structure`。

扩展作者最容易踩的就是这条，第四幕会绕一次。

## 2. 第二幕 等待：一行 UPDATE 卡住的六秒

### 2.1 现场

两张表各就位后，两个 psql 会话，同一行，一前一后：

```sql
-- 会话 A
BEGIN; UPDATE t SET v = v + 1 WHERE id = 1;  -- 提交前先睡 8 秒

-- 会话 B（A 睡着时执行）
UPDATE t SET v = v + 1 WHERE id = 1;         -- 卡住
```

趁 B 卡着，在第三个会话里看：

```sql
SELECT pid, wait_event_type, wait_event, state
FROM pg_stat_activity
WHERE datname = current_database() AND wait_event IS NOT NULL;
```

```text
  pid  | wait_event_type |  wait_event   | state
-------+-----------------+---------------+--------
 87290 | Timeout         | PgSleep       | active
 87300 | Lock            | transactionid | active
```

再看锁的登记情况：

```sql
SELECT locktype, transactionid AS txid, pid, mode, granted
FROM pg_locks WHERE locktype = 'transactionid';
```

```text
   locktype    | txid |  pid  |     mode      | granted
---------------+------+-------+---------------+---------
 transactionid |  766 | 87356 | ShareLock     | f
 transactionid |  767 | 87356 | ExclusiveLock | t
 transactionid |  766 | 87353 | ExclusiveLock | t
```

B（pid 87356）在 A 的 xid 766 上挂着一把 `granted = f` 的
ShareLock，等了 6.011 秒——正好是 A 持锁的窗口。

### 2.2 等待本身就是共享内存里的一行

`granted = f` 那一行物理上在哪？就在段内的锁表里。锁管理器的
两张哈希表建在共享内存（`src/backend/storage/lmgr/lock.c:LockManagerShmemInit` 和
`LockManagerShmemInit()`）：

```c
// src/backend/storage/lmgr/lock.c:465-470
	LockMethodLockHash = ShmemInitHash("LOCK hash",
									   init_table_size,
									   max_table_size,
									   &info,
									   HASH_ELEM | HASH_BLOBS | HASH_PARTITION);
```

`LOCK hash` 记「哪个对象被谁以什么模式锁着」，`PROCLOCK hash` 记
「哪个进程持有/等待哪个锁」。B 的等待在两张表里各占一行——
**「等锁」不是某个进程的私有心理活动，是所有进程都能查到的一条
公共记录**。`pg_locks` 不过是把这两张哈希表读给你看。

那张 `transactionid` 等待，是行锁等待的标准姿势：B 想更新同一行，
发现元组头里的 xid 是 766，于是去共享锁表里对 766 申请 ShareLock
（「有事务在提交时叫醒我」），塞进等待队列，然后睡觉。

睡觉的动作在 `src/backend/storage/lmgr/lmgr.c:XactLockTableWait` 的
`XactLockTableWait` 里发起，最终落到
`src/backend/storage/lmgr/proc.c:ProcSleep` 的 `ProcSleep`——把自己的
PGPROC 挂进等待链，对准自己的信号量 `PGSemaphoreLock` 睡下去。

### 2.3 提交那一下发生了什么

A 会话 `ROLLBACK`（或提交）的那一瞬间，共享内存里连续发生三件事：

1. **CLOG 翻字节**——事务 766 的最终状态写进提交日志
   （`src/backend/access/transam/clog.c:TransactionIdSetTreeStatus` 的
   `TransactionIdSetTreeStatus`）。CLOG 也在段里，8 KB 页存放
   每事务 2 个比特。
2. **ProcArray 除名**——766 从活跃进程数组里摘掉
   （`src/backend/storage/ipc/procarray.c:ProcArrayEndTransaction` 的
   `ProcArrayEndTransaction`）。快照从此看不到这个事务。
3. **解锁并唤醒**——锁表里 766 的等待者被逐个唤醒，B 的信号量
   收到信号，醒来重新检查 766 的状态，确认锁可以继续（或重试），
   六秒的等待结束。

`wait_event` 名字是机器可查的，不是文档笔谈：取值来自
`src/backend/utils/activity/wait_event_names.txt` 起的
`WaitEventLock` 段。

```mermaid
sequenceDiagram
    participant A as 会话 A (xid 766)
    participant L as 共享锁表 (LOCK hash)
    participant B as 会话 B
    Note over A: UPDATE row, 未提交
    B->>L: ShareLock on 766, granted=f
    B->>B: ProcSleep, 信号量睡眠
    Note over A: ROLLBACK / COMMIT
    A->>A: CLOG 翻字节 + ProcArray 除名
    A->>L: 释放 766, 唤醒等待者
    L-->>B: 信号量到达
    B->>B: 重查 766 状态, 继续执行
```

这一幕就是「为什么必须共享内存」的完整论证：等待、唤醒、提交
状态、进程名单，全是跨进程的公共事实；它们只要有一份住在某个
进程的私有内存里，别的进程就永远等不醒、看不见。

## 3. 第三幕 并行：/dev/shm 里冒出来的文件

### 3.1 现场

1200 万行的大表、四个并行 worker 强制打开：

```sql
SET max_parallel_workers_per_gather = 4;
SET parallel_setup_cost = 0;
SET parallel_tuple_cost = 0;
EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF) SELECT count(*) FROM big;
```

```text
Finalize Aggregate (actual rows=1.00 loops=1)
   ->  Gather (actual rows=5.00 loops=1)
         Workers Planned: 4
         Workers Launched: 4
         ->  Partial Aggregate (actual rows=1.00 loops=5)
               ->  Parallel Seq Scan on big
                     (actual rows=2400000.00 loops=5)
Execution Time: 1115.181 ms
```

loops=5：leader 加四个 worker，各扫 240 万行。查询跑着的时候盯住
`/dev/shm`：

```text
-rw------- 1 dys dys  346240 Dec 16 21:10 /dev/shm/PostgreSQL.2206674698
-rw------- 1 dys dys  196736 Dec 16 21:10 /dev/shm/PostgreSQL.2710736716
-rw------- 1 dys dys 1048576 Dec 16 21:10 /dev/shm/PostgreSQL.555169812
```

查询结束，前两个文件消失——但 1 MB 那个留下来了。这是本幕最好
看的疑点，3.3 节给出答案。

### 3.2 DSM：第二套共享内存

这些文件是**动态共享内存**（DSM）。主共享内存区的死穴在第一幕
已经看清：大小启动前算死、只进不退。而并行查询要共享的元数据——
worker 的参数、各 worker 的扫描进度、元组队列——查完就没了，
大小还依赖执行计划。DSM 就是给这类「生命周期等于一次查询」的
需求准备的第二套体系。

查询的共享段是 leader 在 `InitializeParallelDSM`
（`src/backend/access/transam/parallel.c:InitializeParallelDSM`）里建出来的：

```c
// src/backend/access/transam/parallel.c:325-327
	segsize = shm_toc_estimate(&pcxt->estimator);
	if (pcxt->nworkers > 0)
		pcxt->seg = dsm_create(segsize, DSM_CREATE_NULL_IF_MAXSEGMENTS);
```

fork 出 worker 后把段句柄递进去，worker `dsm_attach` 挂上来，
元组队列（`shm_mq`）在段里架好——worker 扫出的行经共享内存
送回 leader，不走任何套接字。查询结束、全员 detach，段自动销毁，
`/dev/shm` 里的文件随之消失。

底层落盘的名字在 posix 实现里拼出来
（`src/backend/storage/ipc/dsm_impl.c:dsm_impl_windows`）：

```c
// src/backend/storage/ipc/dsm_impl.c:627
	snprintf(name, 64, "%s.%u", SEGMENT_NAME_PREFIX, handle);
```

`SEGMENT_NAME_PREFIX` 是 `/PostgreSQL.`，句柄是 32 位整数——
现场文件名 `PostgreSQL.2206674698` 与源码逐字对上。

### 3.3 那个 1 MB 的文件是谁的

查询结束还赖着不走的文件有两个，先看小的那个，29776 字节——
它不是查询的，是**服务器的 DSM 控制段**，postmaster 启动时就建好
（`src/backend/storage/ipc/dsm.c:dsm_postmaster_startup` 的 `dsm_postmaster_startup`）。

控制段有多大、能管多少段，是写死的公式
（`src/backend/storage/ipc/dsm.c:PG_DYNSHMEM_FIXED_SLOTS` 和
`src/backend/storage/ipc/dsm.c:dsm_postmaster_startup`）：

```c
// src/backend/storage/ipc/dsm.c:195-196
	maxitems = PG_DYNSHMEM_FIXED_SLOTS
		+ PG_DYNSHMEM_SLOTS_PER_BACKEND * MaxBackends;
```

两个常量是 64 和 5。这台机器 `MaxBackends = 136`
（`max_connections=100 + autovacuum_worker_slots=16 +
max_worker_processes=8 + max_wal_senders=10 + 2`）。

公式在 `src/backend/utils/init/postinit.c:InitializeMaxBackends`，尾项定义在
`src/include/storage/proc.h:NUM_SPECIAL_WORKER_PROCS`。所以
64 + 5×136 = **744 个槽位**。

每槽是一条 40 字节的 `dsm_control_item`（句柄、引用计数、页区间、
pinned 位，定义在 `src/backend/storage/ipc/dsm.c:dsm_control_item`），加
16 字节头，16 + 40×744 = **29776 字节**——现场那个文件的字节数，
一分不差。

开 `log_min_messages = debug2` 启动能直接看到这行自报家门：

```text
DEBUG:  dynamic shared memory system will support 744 segments
```

控制段跟主共享内存的关系，就落在 §1.3 那个段头的
`dsm_control` 字段上：handle 存在段头里，全服务器的 DSM 段都
从这条引用可达。我们的现场还拍到所有进程映射它用的**同一个虚拟地址**
——postmaster 建好、fork 继承，和 1.5 节是同一个机制。

再看 1 MB 那个。它跟查询无关，重启后就存在，谁也不删。
顺着 `/proc/*/maps` 排查，两个 launcher 进程都映射着它；对照源码，
唯一会在服务器层面创建 DSM 的两条路径都不在此列——最终答案是
统计子系统：PG 18 的累计统计（pgstats）把数据放在一个 DSA 上。

而 DSA 的「出生地」特殊——它先在**主共享内存里**开了一个
256 KB 的内置区（注释原话见
`src/backend/utils/activity/pgstat_shmem.c:pgstat_dsa_init_size`：
`allowing it to be initialized in postmaster`）：

```c
// src/backend/utils/activity/pgstat_shmem.c:176-181
	/*
	 * Create a small dsa allocation in plain shared memory. This is
	 * required because postmaster cannot use dsm segments. It also
	 * provides a small efficiency win.
	 */
	ctl->raw_dsa_area = p;
```

统计条目一多、256 KB 装不下，DSA 就要外扩段，首段大小是
`DSA_DEFAULT_INIT_SEGMENT_SIZE = 1 MB`（`src/include/utils/dsa.h:DSA_DEFAULT_INIT_SEGMENT_SIZE`）；
再往后按几何级数走（`src/backend/utils/mmgr/dsa.c:make_new_segment`）：

```c
// src/backend/utils/mmgr/dsa.c:2125-2126
	total_size = area->control->init_segment_size *
		((size_t) 1 << (new_index / DSA_NUM_SEGMENTS_AT_EACH_SIZE));
```

1 MB、2 MB、2 MB、4 MB……验证办法是把统计条目灌出来：9000 张表
各插一行，`pg_stat_user_tables` 长到 9002 条的几秒后，`/dev/shm`
里应声多出两个文件：

```text
-rw------- 1 dys dys 2097152 Dec 16 21:25 /dev/shm/PostgreSQL.2139058922
-rw------- 1 dys dys 2097152 Dec 16 21:25 /dev/shm/PostgreSQL.2285244188
```

第 2、3 号槽正好是 2 MB——与公式逐项对上。至此答案确定：
**`/dev/shm` 里常驻的 1 MB，是 pgstats 的 DSA 第一个外扩段**；
监控统计量大、DDL 频繁的库，这些段会按几何级数一路长下去。

## 4. 第四幕 写一个真扩展：共享内存公告板

前三幕都是「读」别人的共享内存；这一幕自己写一个。目标很小：
一块所有 backend 都能读写的公告板，两个 SQL 函数 `board_set` /
`board_get`，两个不同 psql 会话读写同一块内存。

### 4.1 先撞一次墙：不 preload 直接建扩展

把扩展装进一个**没有** preload 它的集群，`CREATE EXTENSION`
当场被拦：

```text
ERROR:  shmem_board must be loaded via shared_preload_libraries
DETAIL:  Add 'shmem_board' to shared_preload_libraries configuration
  and restart the server.
```

守卫就写在 `_PG_init` 开头——检查那个标志变量
（`src/include/miscadmin.h:process_shared_preload_libraries_in_progress`）：

```c
// src/include/miscadmin.h:513
extern PGDLLIMPORT bool process_shared_preload_libraries_in_progress;
```

为什么拦得这么死？因为主共享内存区的大小在启动时就算死了
（1.2 节），**扩展必须在算账之前报名**，而普通会话里加载 .so 的
时机必然晚于算账。preload 机制就是为扩展留的「赶在算账之前报名」通道。

### 4.2 扩展代码

完整可用，去掉注释后约 100 行：

```c
/* shmem_board.c —— 共享内存公告板 */
#include "postgres.h"

#include "fmgr.h"
#include "miscadmin.h"
#include "storage/ipc.h"
#include "storage/lwlock.h"
#include "storage/shmem.h"
#include "utils/builtins.h"
#include "varatt.h"

PG_MODULE_MAGIC;

/* 公告板本体：一个住在主共享内存区的结构体 */
typedef struct BoardShared
{
	char		message[1024];	/* 当前公告内容 */
	pid_t		last_writer;	/* 最后写入者的进程号 */
	LWLock	   *lock;			/* 指向命名 LWLock 组里的第一把锁 */
} BoardShared;

static BoardShared *board = NULL;
static shmem_request_hook_type prev_shmem_request_hook = NULL;
static shmem_startup_hook_type prev_shmem_startup_hook = NULL;

#define BOARD_NAME		"shmem_board data"
#define BOARD_TRANCHE	"shmem_board"

static void
board_shmem_request(void)
{
	if (prev_shmem_request_hook)
		prev_shmem_request_hook();

	/* 在 CalculateShmemSize 之前登记需求 */
	RequestAddinShmemSpace(MAXALIGN(sizeof(BoardShared)));
	RequestNamedLWLockTranche(BOARD_TRANCHE, 1);
}

static void
board_shmem_startup(void)
{
	bool		found;
	LWLockPadded *tranche;

	if (prev_shmem_startup_hook)
		prev_shmem_startup_hook();

	board = (BoardShared *)
		ShmemInitStruct(BOARD_NAME, sizeof(BoardShared), &found);
	tranche = GetNamedLWLockTranche(BOARD_TRANCHE);
	board->lock = &tranche[0].lock;

	if (!found)					/* 第一次启动才初始化内容 */
	{
		strlcpy(board->message, "(empty)", sizeof(board->message));
		board->last_writer = 0;
	}
}

void _PG_init(void);
void _PG_fini(void);

void
_PG_init(void)
{
	if (!process_shared_preload_libraries_in_progress)
		ereport(ERROR,
				(errmsg("shmem_board must be loaded via shared_preload_libraries"),
				 errdetail("Add 'shmem_board' to shared_preload_libraries "
						   "configuration and restart the server.")));

	prev_shmem_request_hook = shmem_request_hook;
	shmem_request_hook = board_shmem_request;
	prev_shmem_startup_hook = shmem_startup_hook;
	shmem_startup_hook = board_shmem_startup;
}

void
_PG_fini(void)
{
	shmem_request_hook = prev_shmem_request_hook;
	shmem_startup_hook = prev_shmem_startup_hook;
}

PG_FUNCTION_INFO_V1(board_set);

Datum
board_set(PG_FUNCTION_ARGS)
{
	text	   *msg = PG_GETARG_TEXT_PP(0);
	Size		len = VARSIZE_ANY_EXHDR(msg);

	if (len >= sizeof(board->message))
		ereport(ERROR,
				(errmsg("message too long, max %zu bytes",
						sizeof(board->message) - 1)));

	LWLockAcquire(board->lock, LW_EXCLUSIVE);
	memcpy(board->message, VARDATA_ANY(msg), len);
	board->message[len] = '\0';
	board->last_writer = MyProcPid;
	LWLockRelease(board->lock);

	PG_RETURN_INT32((int32) MyProcPid);
}

PG_FUNCTION_INFO_V1(board_get);

Datum
board_get(PG_FUNCTION_ARGS)
{
	char		buf[sizeof(board->message)];

	LWLockAcquire(board->lock, LW_SHARED);
	strlcpy(buf, board->message, sizeof(buf));
	LWLockRelease(board->lock);

	PG_RETURN_TEXT_P(cstring_to_text(buf));
}
```

对着源码读这段，扩展要接的每根线都有出处：

| 扩展里的动作 | 内核侧对应物 |
| --- | --- |
| `RequestAddinShmemSpace` | 把字节数记进总账，`src/backend/storage/ipc/ipci.c:RequestAddinShmemSpace` |
| `shmem_request_hook` / `shmem_startup_hook` | 两个 hook 槽位，`src/include/miscadmin.h:shmem_request_hook_type`、`src/include/storage/ipc.h:shmem_startup_hook` |
| `ShmemInitStruct("shmem_board data", ...)` | 按名登记进 ShmemIndex（§1.5） |
| `RequestNamedLWLockTranche` / `GetNamedLWLockTranche` | 领一把属于扩展的 LWLock，声明在 `src/include/storage/lwlock.h:GetNamedLWLockTranche` |
| `LWLockAcquire` / `LWLockRelease` | 轻量锁，`src/backend/storage/lmgr/lwlock.c:LWLockAcquire` |

### 4.3 现场：两个会话，一块内存

`shared_preload_libraries = 'shmem_board'`、重启、
`CREATE EXTENSION`，然后：

```sql
-- 会话 A
SELECT board_set('服务器维护窗口：周六 02:00-04:00') AS writer_pid;
 writer_pid
------------
      91812

-- 会话 B（另一个 psql 连接）
SELECT board_get() AS message;
             message
----------------------------------
 服务器维护窗口：周六 02:00-04:00
```

两个进程，一块内存，B 读到的正是 A 写的。§1.6 那张视图里也能
查到这笔新登记——注意 size 与 allocated_size 的差，就是 §1.4
说的对齐垫子：

```sql
SELECT name, off, size, allocated_size
FROM pg_shmem_allocations WHERE name LIKE 'shmem_board%';
```

```text
       name       |    off    | size | allocated_size
------------------+-----------+------+----------------
 shmem_board data | 154691456 | 1040 |           1152
```

## 5. 第五幕 两种报错：共享内存不够用长什么样

### 5.1 锁表打满：out of shared memory

第二幕看过锁表是共享哈希，它有硬上限：`LOCK hash` 的
`max_table_size` 由 `NLOCKENTS()` 算出（`src/backend/storage/lmgr/lock.c:NLOCKENTS`），
约为 `max_locks_per_transaction × MaxBackends`。

默认 `max_locks_per_transaction = 64`、这台机器 MaxBackends=136，
上限就是九千多把「对象锁」。超过之后，申请路径在
`src/backend/storage/lmgr/lock.c:LockAcquireExtended` 抛出：

```c
// src/backend/storage/lmgr/lock.c:1038-1042
			if (reportMemoryError)
				ereport(ERROR,
						(errcode(ERRCODE_OUT_OF_MEMORY),
						 errmsg("out of shared memory"),
						 errhint("You might need to increase \"%s\".", "max_locks_per_transaction")));
```

现场复现只要一条 SQL——在**默认配置**的库里，一个事务里建 8000
张表（每张表一把 relation 锁），第 7409 张上撞线：

```text
ERROR:  out of shared memory
HINT:  You might need to increase "max_locks_per_transaction".
CONTEXT:  SQL statement "CREATE TABLE pgfill_7409(i int)"
PL/pgSQL function inline_code_block line 1 at EXECUTE
```

撞线点 7408 ≈ 64×136 − 已被各后台进程占用的那一小部分，与公式
吻合。生产上撞到这条的多是长事务锁了几千张表、分区表的分区被
整事务锁定，或者 `DROP SUBSCRIPTION` 之类的批量操作；解法按
优先级：拆事务、拆批量、调 `max_locks_per_transaction`（改它要
重启，因为锁表大小启动时算死）。

### 5.2 启动失败：shmget 撞上内核红线

第一幕说建段走 `shmget`（`src/backend/port/sysv_shmem.c:InternalIpcMemoryCreate`），
内核的 `SHMMAX`/`SHMALL` 就是拦在这。把 `shared_buffers` 开到
512 GB 再启动：

```text
FATAL:  could not create shared memory segment: Cannot allocate memory
DETAIL:  Failed system call was shmget(key=5123406, size=560614244352, 03600).
HINT:  This error usually means that PostgreSQL's request for a shared
  memory segment exceeded your kernel's SHMALL parameter.  You might need
  to reconfigure the kernel with larger SHMALL.
```

`DETAIL` 把失败的系统调用原样端出来了：key 来自数据目录 inode
（1.1 节），size 是算出来的总账。这条报错的出口正是
`InternalIpcMemoryCreate` 里 `shmget` 失败后的分支
（`src/backend/port/sysv_shmem.c:InternalIpcMemoryCreate` 起）。

绕开内核红线的口子是 `shared_memory_type`（取值 `sysv` /
`mmap` / `windows`，`pg_shmem.h:SHMEM_TYPE_WINDOWS`）：
默认 `mmap` 的匿名映射不受 `SHMMAX` 约束。本文实验集群特意设了
`sysv`，就是为了 `ipcs` 能看见它——代价是又回到了内核红线之下，
这正是两种实现的取舍所在。

## 6. 尾声 重启：重启就是回收

最后把生命周期走完。停库那一刻：

```text
$ pg_ctl stop -m fast
$ ipcs -m
------ Shared Memory Segments --------
key        shmid      owner      perms      bytes      nattch     status
（空）
$ ls /dev/shm/PostgreSQL.*
（无任何文件）
```

内核里的段没了，DSM 文件也没了。再启动，`ipcs` 里回来一段新的
（shmid 从 4 变 15，key 不变——还是那个 inode），第一、三、四幕
的每样东西按原顺序重建。最直观的证据还是公告板：

```text
停库前: SELECT board_get();
  服务器维护窗口：周六 02:00-04:00
重启后: SELECT board_get();
  (empty)
```

公告内容没了——4.2 节里 `if (!found)` 那个分支再次生效：
重启后 `ShmemInitStruct` 找不到旧账（`found = false`），按初值
重建。共享内存没有持久化语义，它活多久，服务器进程就活多久；
要跨重启的公共状态，得落盘（控制文件、WAL），那是别的文章的事。

```mermaid
flowchart LR
    subgraph born["出生 · postmaster 启动"]
        A1["算总账<br/>CalculateShmemSize"] --> A2["shmget 建段<br/>PGSharedMemoryCreate"] --> A3["按名登记<br/>ShmemInitStruct"]
    end
    subgraph live["使用 · 每个后端"]
        B1["fork 继承映射"] --> B2["锁表/缓冲池/CLOG<br/>公共事实的存放地"]
        B3["DSM: 一次查询的临时段<br/>dsm_create/dsm_attach"] -.-> B2
    end
    subgraph death["死亡 · 服务器重启"]
        C1["ipcs 清空<br/>/dev/shm 清空"] --> C2["found=false<br/>一切按初值重建"]
    end
    born --> live --> death --> born
```

这几幕串起来，其实是同一条原则在不同生命周期上的应用：共享内存
解决的是「多进程的公共事实放在哪」，主共享内存区和 DSM 的分界
是占有物的寿命——与服务器同生的住主区，与一次查询同生的走
DSM；而无论哪种，重启都会把一切推平重建。排查这类问题时，
`ipcs`、`/dev/shm`、`pg_shmem_allocations` 三处对得上，机制就
是健康的；对不上，八成是哪一层的清理没走完。

## 8. 相关阅读

- [pg共享内存](../pg共享内存.md)——两套共享内存的结构体与 API 走查，本文的姊妹篇：那篇管「数据结构长什么样」，本文管「现场怎么看见它」
- [PostgreSQL Latch 机制详解](../postgresql-latch-mechanism/index.html)——第二幕唤醒链的下半场：Latch 怎么一路捅到 epoll
- [PostgreSQL 内存管理：一片共享内存，三座分配器，一座缓冲池](../postgresql-memory-management/index.html)——共享内存与进程私有内存的全景分层
- [缓冲区管理](../learning-path/05-buffer-manager.md)——段内最大住户 Buffer Blocks 的工作机制
