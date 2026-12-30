---
description: "PolarDB-PG 与原生 PostgreSQL 的逐条机制对比：共享存储与本地存储在主备切换、vacuum、DDL 锁上的真实差别，一写多读的 LSN 屏障，以及 PG 18 的内核跟进速度与扩展生态。带可核验的源码锚点与选型边界，不给营销结论。"
---
# polardb竞争力分析

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 扩写：把 PolarDB 与 PostgreSQL 的横向对比改写成机制级对比，逐条落到 PostgreSQL `REL_18_7` 与 openGauss 源码锚点，并标注哪些结论无法核实 | 2026-12-06 |

> 这篇面向做技术选型的人。横向对比最容易滑成营销话术，所以这里的规矩是：**每条差异都落到一个可核验的机制上，并说清在什么场景下谁更合适**。核不到的东西，会明写「核不到」。

## 一、边界：这篇文章能核什么，不能核什么

**能核的是两棵源码树**：PostgreSQL `REL_18_7`（commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）与 openGauss 内核树。文中每条 `src/...:行号` 都能当场 `sed -n` 复核。

**不能核的有三类，本文一律不写死**：PolarDB 的私有实现细节、任何性能与延迟数字、跨版本的功能对照表。这三类只能来自厂商文档或实测，本文不替它们背书。

**一个前提必须说清**：PolarDB-PG 的内核与 openGauss 同源。本文用 openGauss 源码佐证「共享存储 / 一写多读 / DDL 同步」的**机制形态**——下面凡是 openGauss 的位置，都是 openGauss 的代码，不是 PolarDB 的代码。PolarDB 在此之上还改了多少，本机无法核实。

## 二、先摆正坐标系：PolarDB 不是一个产品

原文把 PolarDB-X、PolarDB-PG、PolarDB for MySQL 混着讲「100% 兼容」，那是产品线层面的宣传口径。真正能和 PostgreSQL 对齐能力边界的，只有共享存储那一支：

| 产品线 | 内核 | 拓扑 | 直接对标物 |
| --- | --- | --- | --- |
| PolarDB-X | 自研分布式内核 | 分库分表、多节点 | 分库分表中间件 + MySQL 协议 |
| PolarDB-PG | openGauss 系内核 + 共享存储 | 1 主 N 只读，共享存储 | PostgreSQL + 共享存储 |
| PolarDB for MySQL | MySQL 内核 + 共享存储 | 1 主 N 只读，共享存储 | MySQL + 共享存储 |

本文只谈第二行与原生 PostgreSQL 的逐条差异。第一行（PolarDB-X vs OceanBase）留在文末原文照录里，因为那是另一组问题。

## 三、PolarDB-PG 的架构差异点：共享存储

### 3.1 数据文件不在本地盘

PostgreSQL 的备节点要靠基准备份把整个数据目录搬过去，入口是 `src/backend/backup/basebackup.c:236` 的 `perform_base_backup()`：

```c
// src/backend/backup/basebackup.c:236-252
static void
perform_base_backup(basebackup_options *opt, bbsink *sink,
					IncrementalBackupInfo *ib)
{
	bbsink_state state;
	XLogRecPtr	endptr;
	TimeLineID	endtli;
	backup_manifest_info manifest;
	BackupState *backup_state;
	StringInfo	tablespace_map;

	/* Initial backup state, insofar as we know it now. */
	state.tablespaces = NIL;
	state.tablespace_num = 0;
	state.bytes_done = 0;
	state.bytes_total = 0;
	state.bytes_total_is_valid = false;
```

共享存储把这一步整个消掉了：数据文件在共享文件系统上，计算节点不持有本地数据目录，只挂载 + 回放日志。**这是 PolarDB 一切优势的源头，也是它全部约束的源头**——后面 3.3、3.4 两节的代价，都是从「数据不在本地」推出来的。

### 3.2 主备切换：为什么不用搬数据文件

PostgreSQL 侧切换的隐含前提是「新主节点必须已经拥有一份完整数据目录」，所以从冷备提升要先把 WAL 追平。共享存储下这个前提不成立：备节点本来就能看到同一份数据文件。

同源机制在 openGauss 的 SS（共享存储）模式里能直接看到。切换时主库向 DMS 发起 demote，备库回调后拉起 startup 线程完成提升：

```c
// src/gausskernel/ddes/adapter/ss_switchover.cpp:72-87（节选，省略了中间一行日志）
void SSHandleSwitchoverPromote()
{
    ereport(LOG, (errmsg("[SS switchover] Standby promote: begin StartupThread.")));
    Assert(g_instance.dms_cxt.SSReformerControl.primaryInstId != SS_MY_INST_ID);

    /* let StartupXLOG do the rest of switchover standby promotion */
    if (pmState == PM_WAIT_BACKENDS) {
        g_instance.pid_cxt.StartupPID = initialize_util_thread(STARTUP);
        Assert(g_instance.pid_cxt.StartupPID != 0);
        pmState = PM_STARTUP;
    }
    return;
}
```

注意这里**没有任何拷贝数据目录的步骤**：备节点只是把状态机推进到 `PM_STARTUP`，让启动进程接手。

对照 PostgreSQL，备节点启动时是 startup 进程调 `StartupXLOG()`（`src/backend/postmaster/startup.c:258`），再进 `src/backend/access/transam/xlog.c:5463` 的 `StartupXLOG()`。

最后由 `src/backend/access/transam/xlogrecovery.c:1686` 的 `PerformWalRecovery()` 回放 WAL——但前提是数据目录已经在那里。

demote 与 promote 的配对在 `src/gausskernel/ddes/adapter/ss_dms_callback.cpp:415` 和 `src/gausskernel/ddes/adapter/ss_dms_callback.cpp:464`，分别是 `CBSwitchoverDemote()` 与 `CBSwitchoverPromote()`。

新主 ID 通过共享控制页确认，见 `src/gausskernel/ddes/adapter/ss_dms_callback.cpp:515` 的 `SetPrimaryIdOnStandby()`。

### 3.3 代价一：全局 xmin，vacuum 变保守

共享存储下，主库回收元组时不能只看自己的最老快照——只读节点可能还持有更老的事务视图，主库一旦把那些行冻结或回收，只读节点上正在跑的查询就会读坏。

openGauss SS 模式为此维护了一份**集群级最老 xmin**。

`src/gausskernel/ddes/adapter/ss_xmin.cpp:179` 的 `SSUpdateNodeOldestXmin()` 把各节点的最老快照汇总起来，`src/gausskernel/ddes/adapter/ss_xmin.cpp:159` 的 `SSGetGlobalOldestXmin()` 供回收路径查询：

```c
// src/gausskernel/ddes/adapter/ss_xmin.cpp:159-177
uint64 SSGetGlobalOldestXmin(uint64 globalxmin)
{
    ss_xmin_info_t *xmin_info = &g_instance.dms_cxt.SSXminInfo;
    uint64 ret_globalxmin = globalxmin;
    SpinLockAcquire(&xmin_info->global_oldest_xmin_lock);
    if (!xmin_info->global_oldest_xmin_active) {
        if (TransactionIdPrecedes(xmin_info->prev_global_oldest_xmin, globalxmin)) {
            ret_globalxmin = xmin_info->prev_global_oldest_xmin;
        }
        SpinLockRelease(&xmin_info->global_oldest_xmin_lock);
        return ret_globalxmin;
    }

    if (TransactionIdPrecedes(xmin_info->global_oldest_xmin, globalxmin)) {
        ret_globalxmin = xmin_info->global_oldest_xmin;
    }
    SpinLockRelease(&xmin_info->global_oldest_xmin_lock);
    return ret_globalxmin;
}
```

代价很直白：**读侧存在长事务时，回收进度会被全局最老 xmin 卡住**。PostgreSQL 是每个实例各自推进回收，互不牵制。所以「写多读少」的负载在共享存储集群里更容易膨胀，而同样负载在原生 PostgreSQL 上不会。

### 3.4 代价二：绑定特定存储协议

共享存储不是免费的 POSIX 文件。openGauss 的实现里，DMS 是通过动态加载一个独立共享库接入的，入口是 `src/gausskernel/ddes/adapter/ss_dms.cpp:45` 的 `dms_load_symbol()`。

DMS 侧再回调内核的页级读写、事务、快照接口：`src/gausskernel/ddes/adapter/ss_dms_callback.cpp:239` 的 `CBGetSnapshotData()`、`src/gausskernel/ddes/adapter/ss_dms_callback.cpp:356` 的 `CBGetCurrModeAndLockBuffer()`。

原生 PostgreSQL 走的是标准文件接口：`src/backend/storage/file/fd.c:1092` 的 `BasicOpenFile()`、`src/backend/storage/file/fd.c:389` 的 `pg_fsync()`。

落到什么存储上由操作系统和挂载方式决定。**这不是「PolarDB 更先进」与「PostgreSQL 更落后」的差别，是「一体化交付」与「可组合」的差别。**

### 3.5 DDL 的集群级同步

「共享存储下 DDL 能集群级同步」这个说法，在本机 openGauss 源码里能核到的形态是：**DDL 锁被广播到其他节点，其他节点在本地持同样的锁**。主库侧在 `src/gausskernel/ddes/adapter/ss_dms_bufmgr.cpp:634` 的 `SSLockAcquire()`：

```c
// src/gausskernel/ddes/adapter/ss_dms_bufmgr.cpp:634-652
int SSLockAcquire(const LOCKTAG *locktag, LOCKMODE lockmode, bool sessionLock, bool dontWait,
    dms_opengauss_lock_req_type_t reqType)
{
    dms_context_t dms_ctx;
    InitDmsContext(&dms_ctx);
    SSBroadcastDDLLock ssmsg;
    ssmsg.type = BCAST_DDLLOCK;
    errno_t rc = memcpy_s(&(ssmsg.locktag), sizeof(LOCKTAG), locktag, sizeof(LOCKTAG));
    securec_check(rc, "\0", "\0");
    ssmsg.lockmode = lockmode;
    ssmsg.sessionlock = sessionLock;
    ssmsg.dontWait = dontWait;
    unsigned int count = SS_BROADCAST_FAILED_RETRYCOUNTS;
    int ret = DMS_ERROR;

    int output_backup = t_thrd.postgres_cxt.whereToSendOutput;
    t_thrd.postgres_cxt.whereToSendOutput = DestNone;
    /* retry 3 times to get the lock (22seconds) */
    while (ret != DMS_SUCCESS && !dontWait && count) {
```

备节点侧收到广播后，在本地执行一次 `LockAcquire()`（`src/gausskernel/ddes/adapter/ss_dms_callback.cpp:1257` 的 `CBProcessLockAcquire()`）：

```c
// src/gausskernel/ddes/adapter/ss_dms_callback.cpp:1257-1270
static int32 CBProcessLockAcquire(char *data, uint32 len)
{
    if (unlikely(len != sizeof(SSBroadcastDDLLock))) {
        ereport(DEBUG1, (errmodule(MOD_DMS), errmsg("[SS] invalid broadcast ddl lock message")));
        return DMS_ERROR;
    }

    SSBroadcastDDLLock *ssmsg = (SSBroadcastDDLLock *)data;
    LockAcquireResult res;
    uint32 saveInterruptHoldoffCount = t_thrd.int_cxt.InterruptHoldoffCount;
    PG_TRY();
    {
        res = LockAcquire(&(ssmsg->locktag), ssmsg->lockmode, false, ssmsg->dontWait);
    }
```

**这里要纠正一个常见说法**：写作前核对的是「DDL 锁写进 WAL、只读节点回放到该 LSN 后自己持锁」。

但本机 openGauss 源码里看到的是 **DMS 广播 lock acquire/release**（`src/gausskernel/ddes/adapter/ss_dms_callback.cpp:1289` 的 `CBProcessLockRelease()`），不是 WAL 携带 DDL 锁的形态。

两种机制效果相近但失败模式不同，评估 PolarDB 时应向厂商确认走的是哪条路径。

### 3.6 一写多读与一致性：LSN 屏障

只读节点共享同一份数据文件，但它们的 WAL 是各节点独立回放的。于是「只读节点读到最新数据」这件事需要一个屏障：读请求带上一个 LSN，只读节点要等自己的回放追上这个 LSN 才返回。

这不是强同步。屏障只保证「不读到比该 LSN 更旧的数据」，不保证读到的一定是最新已提交数据——中间还有 WAL 传输延迟。

PostgreSQL 侧有等价的原语可供观察：`src/backend/access/transam/xlogfuncs.c:357` 的 `pg_last_wal_replay_lsn()`，注释写得很直白——「how much of WAL is visible to read-only connections during recovery」。

这两个观测点都是现成的 SQL，可以直接用来量「只读节点落后主节点多少」：

```sql
-- 主库：备节点回放到了哪、落后多少
SELECT application_name, state, sent_lsn, write_lsn, flush_lsn, replay_lsn,
       sync_state, write_lag, flush_lag, replay_lag
  FROM pg_stat_replication;

-- 只读节点：自己回放到哪（这就是 LSN 屏障的观测点）
SELECT pg_is_in_recovery(), pg_last_wal_replay_lsn();

-- 主库：确认同步复制档位（等待放在写侧时的配置）
SHOW synchronous_commit;
SHOW synchronous_standby_names;

-- 主库：看长事务（它会拖住回收，也是共享存储集群里膨胀的源头）
SELECT pid, now() - xact_start AS age, state, query
  FROM pg_stat_activity
 WHERE xact_start IS NOT NULL
   AND now() - xact_start > interval '5 minutes'
 ORDER BY age DESC;
```

机制差异在于**等待放在哪一侧**。PostgreSQL 把等待放在**写路径**：提交时用 `synchronous_commit=remote_apply` 加 `synchronous_standby_names`，主库等备库回放到位才返回。实现入口是 `src/backend/replication/syncrep.c:148` 的 `SyncRepWaitForLSN()`：

```c
// src/backend/replication/syncrep.c:147-157
void
SyncRepWaitForLSN(XLogRecPtr lsn, bool commit)
{
	int			mode;

	/*
	 * This should be called while holding interrupts during a transaction
	 * commit to prevent the follow-up shared memory queue cleanups to be
	 * influenced by external interruptions.
	 */
	Assert(InterruptHoldoffCount > 0);
```

同一个文件里 `src/include/replication/syncrep.h:25` 定义了 `SYNC_REP_WAIT_APPLY`，即「等到备库**应用**完」这一档。

两者的取舍很具体：**PolarDB 把一致性延迟放在读路径（读快写慢，写侧不卡）；PostgreSQL 把它放在写路径（写慢读快，读侧不卡）**。延迟预算是按读多还是写多来定的，不是谁更强。

## 四、内核分叉的长期维护成本

PolarDB-PG 的内核是 PostgreSQL 的深度分叉。openGauss 树是最好的量尺：`src/gausskernel/` 下有 1185 个 `.cpp` 文件，内核整体用 C++ 重写，`wal_level` 这个 PG 时代的老 GUC 在 `src/gausskernel/storage/access/rmgrdesc/xlogdesc.cpp:31` 还保留着同名枚举。

更直接的证据是这棵树里 PG 血统的残留：`src/include/pg_config.h.win32:563` 至今仍是 `#define PG_VERSION "9.2.4"`，`src/include/pg_config.h.win32:566` 是 `PG_VERSION_NUM 90204`。也就是说这棵树的血统锚在 PostgreSQL 9.2 系。

### 4.1 特性移植是可以逐个核的

「PG 新特性要等移植」不是抽象说法，可以拿具体符号去对：

- PostgreSQL 18 有 `uuidv7()`：`src/backend/utils/adt/uuid.c:676`。openGauss 的 uuid 实现在 `src/common/backend/utils/adt/uuid.cpp:25`（`uuid_in`）、`src/common/backend/utils/adt/uuid.cpp:202`（`uuid_cmp`）等处，**整棵树里搜不到 `uuidv7`**。
- PostgreSQL 18 有 `io_method` 这个异步 I/O 开关：`src/backend/utils/misc/guc_tables.c:5463`，配套实现在 `src/backend/storage/aio/aio_init.c:60`。openGauss 树里**没有 `io_method`**。

对使用者的实际含义：想要 PG 18 的某个新特性，得先确认它在 PolarDB-PG 的基线内核里存在。这是一次**每次升级都要重做的核对**，而不是一次性成本。

### 4.2 逻辑解码这条线

两边都有逻辑解码，但形态不同。

PostgreSQL 侧入口在 `src/backend/replication/logical/decode.c:88` 的 `LogicalDecodingProcessRecord()`，订阅端在 `src/backend/replication/logical/worker.c:4852` 的 `ApplyWorkerMain()`。

openGauss 侧对应 `src/gausskernel/storage/replication/logical/decode.cpp:211` 的 `LogicalDecodingProcessRecord()`、`src/gausskernel/storage/replication/logical/worker.cpp:2097` 的 `ApplyWorkerMain()`。

差异点在于 openGauss 的逻辑解码侧**没有把 DDL 当成一等公民**。

在 `src/gausskernel/storage/replication/logical/` 目录下搜 DDL 处理，只找到「同事务内 DDL 会导致部分修改丢失」的告警（`src/gausskernel/storage/replication/logical/logical.cpp:1847`），没有 PostgreSQL 那套 DDL 复制框架。

跨版本复制前必须实测。

## 五、PostgreSQL 侧的优势：可核的部分

### 5.1 扩展生态

`contrib/` 下有 58 个扩展模块目录，从统计到校验一应俱全：`contrib/pg_stat_statements/pg_stat_statements.c:316` 是统计视图的扩展入口，`contrib/amcheck/verify_heapam.c:250` 是堆表校验函数。

第三方扩展（pgvector、PostGIS、TimescaleDB 这类）不在 `contrib/` 里，但它们的安装前提是**目标内核没有偏离上游太远**。内核分叉越深，这类扩展的适配成本越高——这是第四节那个「每次升级都要重做的核对」的直接下游。

### 5.2 新特性跟进最快

PostgreSQL 18 当期就有的东西，在 openGauss 树里往往查无此名：`uuidv7()`（`src/backend/utils/adt/uuid.c:676`）、`io_method`（`src/backend/utils/misc/guc_tables.c:5463`）。这不是贬低分叉，是分叉的固有成本：上游每个新特性，下游都要有人评估、移植、回归。

### 5.3 不依赖特定存储硬件

PostgreSQL 的存储访问收敛在标准文件接口：`src/backend/storage/file/fd.c:1092` 的 `BasicOpenFile()`、`src/backend/storage/file/fd.c:389` 的 `pg_fsync()`。块存储、云盘、本地 NVMe、NAS 都能跑，代价只是性能差异。共享存储集群则要求特定协议、特定运维体系。

### 5.4 跨平台

`src/backend/port/win32_sema.c:96` 里的 `CreateSemaphore()` 说明信号量与共享内存有 Windows 实现，`src/backend/port/win32_shmem.c` 也存在。PostgreSQL 在 Linux、BSD、macOS、Windows 上都有官方构建。

## 六、逐条对照：什么场景选谁

| 维度 | PolarDB-PG（共享存储） | 原生 PostgreSQL | 什么时候选谁 |
| --- | --- | --- | --- |
| 新增只读节点 | 挂共享存储即可，不搬数据 | 需 `pg_basebackup` 复制全量数据目录 | 只读弹性优先、数据量大 → PolarDB |
| 主备切换 | 不搬数据文件（`ss_switchover.cpp:69`） | 新主须已有完整数据目录 | 已有热备时差别不大；冷备提升差别大 → PolarDB |
| vacuum 进度 | 受集群全局最老 xmin 约束（`ss_xmin.cpp:159`） | 各实例独立推进 | 写多读少、要求回收及时 → PostgreSQL |
| DDL 一致性 | DDL 锁广播到其他节点（`ss_dms_bufmgr.cpp:634`） | 各节点独立回放，靠冲突取消机制 | 频繁 DDL 且要求只读节点同步看到 → PolarDB |
| 写后读一致性 | 读侧 LSN 屏障 | 写侧 `synchronous_commit=remote_apply`（`syncrep.c:148`） | 延迟预算决定等在读侧还是写侧 |
| 新特性跟进 | 内核分叉，需逐个确认是否已移植 | 上游当期即有 | 要 PG 18 新特性 → PostgreSQL |
| 扩展生态 | 受内核分支限制 | 第三方扩展最全 | 要 pgvector / PostGIS / TimescaleDB → PostgreSQL |
| 存储与部署 | 绑定特定共享存储协议与云环境 | 标准 POSIX 文件，多云私有化皆可 | 私有化、多云、异构 → PostgreSQL |

**没有「谁更强」这一栏，因为不存在。** 共享存储赢在把「加节点」这件事的成本降到了接近零；原生 PostgreSQL 赢在不被任何架构决策锁死。

## 七、取舍与迁移代价

选 PolarDB-PG 要付的代价有三条：一是绑定特定共享存储协议与运维体系，出了这套体系基本没法用；二是内核分叉意味着自研扩展要跟着分支走，升级要回归；三是读侧长事务会通过全局 xmin 卡住回收，写多的负载更容易膨胀。

选原生 PostgreSQL 要付的代价也有三条：一是扩只读节点要复制数据目录，存储和时间成本都在那儿；二是写后读一致性要自己设计，要么用 `synchronous_commit=remote_apply` 把等待放在写侧，要么在应用层轮询 `pg_last_wal_replay_lsn()` 把等待放在读侧；三是只读扩展的运维是线性成本。

迁移方向也要分清：**PolarDB-PG → PostgreSQL** 是往「少能力、多自由」的方向走，逻辑导出 + 逻辑复制是常规路径，但共享存储集群上多写节点的历史遗留要单独清；**PostgreSQL → PolarDB-PG** 是往「多能力、少自由」的方向走，扩展要先确认在目标内核分支里存在。

## 八、怎么自己核

下面这几条命令就是本文所有结论的复核方式。同一段源码，在两棵树里各跑一遍，差异就是第四节说的「移植成本」：

```bash
# 1) PostgreSQL 侧：备节点回放的调用链入口
cd /Users/growduduan/cwork/postgres
grep -n "StartupXLOG" src/backend/access/transam/xlog.c
grep -n "PerformWalRecovery" src/backend/access/transam/xlogrecovery.c
grep -n "pg_last_wal_replay_lsn" src/backend/access/transam/xlogfuncs.c

# 2) 共享存储：DDL 锁怎么跨节点同步
cd /Users/growduduan/cwork/openGauss-server
grep -n "BCAST_DDLLOCK" src/gausskernel/ddes/adapter/ss_dms_bufmgr.cpp
grep -n "CBProcessLockAcquire" src/gausskernel/ddes/adapter/ss_dms_callback.cpp

# 3) 特性是否已移植：同一个符号在两棵树里各有什么
cd /Users/growduduan/cwork/postgres      && grep -rn "uuidv7" src/backend/utils/adt/uuid.c
cd /Users/growduduan/cwork/openGauss-server && grep -rn "uuidv7" src/    # 零结果 = 未移植
```

## 九、坑与校验

**别把只读节点当成强一致读源。** LSN 屏障只保证不读到更旧的数据，不保证读到的一定是已提交的最新数据。要判断隔离级别，看的是「屏障等的是哪个 LSN、这个 LSN 和提交 LSN 差多少」。

**别假设共享存储集群里 vacuum 会按主节点单独推进。** 全局 xmin（`src/gausskernel/ddes/adapter/ss_xmin.cpp:159`）会让回收跟着最慢的只读节点走。校验办法是长期观察只读节点上有没有长事务，以及表膨胀曲线。

**别默认 DDL 在只读节点立刻可见。** 广播机制（`src/gausskernel/ddes/adapter/ss_dms_bufmgr.cpp:634`）有重试次数和超时上限，广播失败时的行为要向厂商确认。

**升级前必做的一次核对**：把新要用到的 PG 特性，在 PolarDB-PG 的目标内核里按符号名 grep 一遍，找不到就当作没有。这个检查花十分钟，能省掉几周的移植期。

**迁移后必须校验行数与校验和**，不能只看「表建出来了」。共享存储集群上多写节点场景尤其要核对有没有遗漏的写节点数据。

## 十、小结

PolarDB-PG 的竞争力来自**一个架构选择**：把数据文件从本地盘挪到共享存储。这一步换来的是加节点快、切换快、只读扩展快；付出的代价是绑定特定存储协议、内核分叉、以及回收进度受全局 xmin 约束。

PostgreSQL 的竞争力来自**没有这个选择**：数据在本地盘，节点之间靠 WAL 流复制，生态、跨平台、特性跟进都因此更自由。代价是扩节点和保证写后读一致性要自己扛。

选型时问三个问题就够了：**只读节点要不要频繁增删？写后读一致性的延迟算在读侧还是写侧？能不能接受绑定一套存储与内核分支？** 三个答案都指向 PolarDB 就选 PolarDB，否则原生 PostgreSQL 的天花板更高。

---

## 原文照录（厂商口径，保留不改）

### polardb简介

> **100%兼容mysql和postgresql生态**，秒级弹性、高性能、海量存储、安全可靠的**云原生数据库**。
>
> 云原生数据库 PolarDB 是阿里云自研产品，在存储计算分离架构下，利用了软硬件结合的优势，100%兼容 MySQL 和 PostgreSQL 生态，为用户提供秒级弹性、高性能、海量存储、安全可靠的数据库服务。
>
> PolarDB 分布式版历经十余年淬炼，始终保持对阿里集团“双十一购物狂欢节”所有相关业务的全面支撑。PolarDB 坚定遵循**自主可控、开放生态**的发展思路，持续围绕 MySQL、PostgreSQL 开源生态构建企业级、分布式能力，以求最大程度降低用户的学习使用成本。

### 产品

- PolarDB-X
- PolarDB-PG

### 应用场景

#### polarDB-X（分布式）

- 交通物流：每秒万级并发
- 政府：高可用
- 金融：业务强一致
- 电商零售：大促秒杀

#### PolarDB-PG

- 金融级业务场景
- HTAP 混合负载场景
- 多模计算业务场景
- 数据归集与计算场景

具体又分为开源版和公共云版，开源版能力要弱于公共云版。

## 本文无法核实的部分

- PolarDB 的任何性能、延迟、吞吐数字：本文一个都没给，因为没有可复现的来源。
- PolarDB 相对 openGauss 内核的具体改动：无源码，不推测。
- PolarDB-PG 所基于的 PostgreSQL 版本基线：未核实。
- 公共云版与开源版的能力差异：未核实。
- 市场份额、版本发布节奏、与其他产品的性能位次：未核实。

## oceanbase与polardb的对比

> PolarDB-X 和 OceanBase 都是阿里云提供的分布式关系型数据库产品，它们都具有高可用、高性能、分布式等特点。但是两者也存在一些差异。
>
> 数据库理论基础不同 PolarDB-X 基于传统的 ACID 理论，支持多种 SQL 查询语言和存储过程等功能，比较适合传统 OLTP 业务场景。而 OceanBase 基于 BASE 理论，支持事务和强一致性模型，同时还支持类似 Hadoop 的 MapReduce 分析计算框架，更适合复杂的 OLAP 和大数据场景。
>
> 数据分片粒度不同 PolarDB-X 的数据分片粒度可以在表级别或者库级别进行配置，而 OceanBase 支持更细粒度的表内分片。这意味着在大规模数据处理场景下，OceanBase 可以更好地支持水平扩展。
>
> 存储引擎不同 PolarDB-X 使用了自主研发的存储引擎 PolarCore，该引擎基于快照隔离技术，实现了全局串行执行事务，并支持快照读写等特性。而 OceanBase 则采用了自主研发的存储引擎 OceanBase Storage，该引擎使用了分布式存储架构，支持多种数据类型和索引类型，并实现了分布式事务和 ACID 特性。
>
> 总之，PolarDB-X 和 OceanBase 都是阿里云提供的强大分布式关系型数据库产品，在不同的场景下都有其优势和特点。需要根据实际业务需求和数据处理规模来选择适合的产品。

>OceanBase和PolarDB-X都是阿里云自研的分布式关系型数据库，但是它们的定位不同。OceanBase是阿里巴巴集团自研的高性能、高可用、高可扩展的分布式关系型数据库，适用于企业级核心业务系统。而PolarDB-X是阿里云自研的下一代云原生数据库，支持MySQL、PostgreSQL和Oracle语法，存储容量最高可达100TB，单库最多可扩展到16个节点。

> PolarDB-X和OceanBase都是阿里云提供的高性能分布式关系型数据库产品，它们在一些核心特性上具有相似之处，同时也有各自的特定优势和差异。以下是对两者的比较分析：
>
> 1. **兼容性**：PolarDB-X能够兼容多种数据库引擎，包括MySQL、PostgreSQL以及高度兼容Oracle语法的引擎，这为不同需求的用户提供了更多的灵活性。而OceanBase也有自己的兼容性设计，但具体细节可能需要进一步了解。
> 2. **架构设计**：PolarDB-X是基于第三代云计算架构研发的，强调在兼容性和性能上的优化。OceanBase作为阿里巴巴集团内部长时间打磨的数据库产品，其架构设计同样成熟且经过多年双11等重大活动的考验。
> 3. **性能与可用性**：两者都具备高可用和高性能的特点，能够满足企业级应用的需求。不过，具体的性能指标如事务处理能力、查询响应时间等方面可能会有所不同，这通常需要通过实际的性能测试来确定。
> 4. **应用场景**：PolarDB-X和OceanBase可能针对不同的应用场景进行了优化。例如，PolarDB-X可能在云原生应用和多引擎兼容性方面有更多的优势，而OceanBase可能在大规模事务处理和数据一致性方面表现更为突出。
> 5. **服务与生态**：作为阿里云的产品，两者都能享受到阿里云提供的全方位服务和支持。但在具体的生态整合和工具配套方面，可能会有所差异。
>
> 总的来说，PolarDB-X和OceanBase都是优秀的分布式数据库选项，它们在兼容性、架构设计、性能与可用性、应用场景和服务与生态上各有特点。用户在选择时应根据自己的业务需求和技术偏好来决定使用哪个产品。

## 应用案例

- 淘宝
- 京东电商
- 蚂蚁金服支付
- ping++
- 启迪公交

## 选型检查表

按顺序问自己，每条都能在本机源码上找到对应的观察点：

| # | 检查项 | 怎么观察 | 指向谁 |
| --- | --- | --- | --- |
| 1 | 只读节点要频繁增删吗 | 扩容一次要复制多少数据目录（`src/backend/backup/basebackup.c:236`） | 频繁 → PolarDB |
| 2 | 写后读一致性的延迟算在读侧还是写侧 | `synchronous_commit` 档位（`src/backend/replication/syncrep.c:148`） | 看读写比 |
| 3 | 能不能绑定一套存储与内核分支 | DMS 接入方式（`src/gausskernel/ddes/adapter/ss_dms.cpp:45`） | 不能 → PostgreSQL |
| 4 | 用的 PG 新特性在目标内核里移植了吗 | 按符号名在两棵树里 grep（`uuidv7` / `io_method`） | 没移植 → PostgreSQL |
| 5 | 依赖的第三方扩展能装上吗 | 扩展对内核分支的适配情况 | 装不上 → PostgreSQL |
| 6 | 回收进度会被只读节点拖住吗 | 全局最老 xmin（`src/gausskernel/ddes/adapter/ss_xmin.cpp:159`） | 写多读少 → PostgreSQL |
| 7 | DDL 要在只读节点立刻可见吗 | DDL 锁的同步路径（`src/gausskernel/ddes/adapter/ss_dms_bufmgr.cpp:634`） | 要 → PolarDB |

# reference

1. https://www.polardbx.com/home
2. https://www.polardbx.com/product?type=PolarDB-X
3. https://www.polardbx.com/product?type=PolarDB-PG
4. https://www.36dianping.com/vs/cehs.html
5. https://developer.aliyun.com/ask/497222
