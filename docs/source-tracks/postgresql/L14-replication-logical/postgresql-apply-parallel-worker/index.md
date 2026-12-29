---
date: 2026-09-11
author: growdu
categories:
  - db
  - postgresql
tags:
  - postgresql
  - 逻辑复制
  - 并行 apply
  - streaming
  - 源码分析
  - applyparallelworker
description: "跟踪两笔交错事务的 worker 分配、文件回退和提交等待，区分流式分段与事务间并行。"
---

# 并行 Apply：运行机制

> **源码基线**:PostgreSQL 18(`src/backend/replication/logical/{applyparallelworker,worker,launcher}.c`)
> **读者**:PG 内核开发者、DBA、需要深入理解 streaming=parallel 行为的工程师

## 一、什么是 Apply Parallel Worker

假设 A 的第一段已经到达，接着收到 B，再收到 A 的第二段。订阅端可以让 W1 一边应用 A，一边让 W2 处理 B。A 的两段共用 W1 的本地事务。发布端先提交 B，订阅端也得先完成 B。

[切换两个名额、一个名额和发送超时](/labs/logical-replication/#parallel)。停在 A 后段，注意哪个进程接收它。再走到 B 提交，观察谁在等待。

```mermaid
sequenceDiagram
    participant L as Leader
    participant X as W1
    participant Y as W2
    L->>X: A 第一段
    L->>Y: B 第一段
    L->>X: A 第二段
    L->>Y: 提交 B
    Y-->>L: B 完成
    L->>X: 提交 A
    X-->>L: A 完成
```

### 逐段对照 PG18 源码

| 决策 | 源码位置 | 观察点 |
| --- | --- | --- |
| A 首段 | worker.c 1532–1535 | 只有 first_segment 才尝试分配进程 |
| 登记归属 | applyparallelworker.c 499–511 | XID 对应一个 winfo，后续片段沿用映射 |
| B 没拿到名额 | worker.c 1549、2193 | leader 暂存变更，到流式提交时回读 |
| B 拿到名额 | worker.c 2207–2210 | 发出提交消息后调用 pa_xact_finish |
| 等待完成 | applyparallelworker.c 1649 | 等待返回后记录位置映射，随后释放 worker |

即使只有一个大事务，订阅端提前执行部分变更，也可能缩短发布端提交后的等待。增加名额只对有更多可并行事务的负载有帮助。若发布端没有发出流式片段，这条路径就不会触发。

下文的 C 示例用于说明控制流程，具体签名、锁和调用位置以实验台链接的 PG18 源码为准。

## 二、整体架构

### 2.1 三个角色

```mermaid
flowchart TB
    subgraph Pub[Publisher 端]
        WAL[WAL 流]::: pub
    end

    subgraph Sub[Subscriber 端]
        Net[流复制协议]
        AL[Apply Launcher<br/>bgworker]::: sub
        Leader[Apply Worker<br/>leader]::: sub
        PA1[PA Worker 1]::: pa
        PA2[PA Worker 2]::: pa
        PA3[PA Worker N]::: pa
    end

    DB[(Subscriber DB)]::: db

    WAL --> Net --> AL --> Leader
    Leader -->|shm_mq 数据通道| PA1
    Leader -->|shm_mq 数据通道| PA2
    Leader -->|shm_mq 数据通道| PA3
    Leader -->|shm_mq 错误通道| Leader
    PA1 -->|apply SQL| DB
    PA2 -->|apply SQL| DB
    PA3 -->|apply SQL| DB
    PA1 -.->|lmgr 锁| Leader
    PA2 -.->|lmgr 锁| Leader
    PA3 -.->|lmgr 锁| Leader

    classDef pub fill:#dcfce7,stroke:#15803d
    classDef sub fill:#dbeafe,stroke:#1d4ed8
    classDef pa fill:#fef9c3,stroke:#a16207
    classDef db fill:#fce7f3,stroke:#be185d
```

### 2.2 角色职责

| 角色 | 进程类型 | 职责 | 源码入口 |
| --- | --- | --- | --- |
| **Apply Launcher** | bgworker | 启动/管理 apply worker | `launcher.c::ApplyLauncherMain` |
| **Apply Worker(leader)** | bgworker | 接收 WAL stream,管理 PA worker,推进 origin | `worker.c::ApplyWorkerMain` |
| **Parallel Apply Worker** | bgworker | 处理分配到的流式事务,apply DML | `applyparallelworker.c::ParallelApplyWorkerMain` |

### 2.3 数据流

```mermaid
sequenceDiagram
    autonumber
    participant Pub as Publisher
    participant Net as Stream
    participant Ldr as Leader Worker
    participant PA as PA Worker
    participant DB as Subscriber DB

    Pub->>Net: 发送 STREAM_START(STREAM_PARALLEL)
    Net->>Ldr: 接收 stream 头
    Ldr->>Ldr: pa_launch_parallel_worker(xid)
    Note over Ldr: 启动或复用 PA worker

    Ldr->>PA: shm_mq 发送 STREAM_CHUNK 数据
    PA->>PA: LogicalRepApplyLoop
    PA->>DB: apply DML

    Pub->>Net: 发送 STREAM_CHUNK...
    Net->>Ldr: 接收下一个 chunk
    Ldr->>PA: shm_mq 转发

    Note over PA,DB: 如果 PA 慢 → spill to disk<br/>partial serialize 机制

    Pub->>Net: 发送 STREAM_STOP
    Ldr->>PA: STREAM_STOP(等 PA 完成)
    PA->>DB: 完成所有 apply
    PA-->>Ldr: 报告完成

    Pub->>Net: 发送 STREAM_COMMIT
    Ldr->>PA: 等待 PA commit 准备
    PA->>DB: 提交本地事务
    PA-->>Ldr: PA 完成
    Ldr->>Ldr: 推进 replication origin
```

## 三、核心数据结构

### 3.1 三个核心结构

```mermaid
classDiagram
    class ParallelApplyWorkerShared {
        +shm_mq_handle* mq_handle
        +shm_mq_handle* error_mq_handle
        +TransactionId xid
        +Oid suboid
        +XLogRecPtr finish_lsn
        +XLogRecPtr send_lsn
        +ParallelApplyWorkerStatus pa_status
        +int parallel_apply_wait_id
        +volatile bool pa_lock_held
    }
    class ParallelApplyWorkerInfo {
        +int worker_index
        +dsm_segment* seg
        +shm_mq_handle* mq_handle
        +shm_mq_handle* error_mq_handle
        +TransactionId xid
        +Oid suboid
        +ParallelApplyWorkerShared* shared
        +List* streams
        +bool in_use
        +bool in_stream
        +bool lost
    }
    class ParallelApplyWorkerPool {
        +HTAB* hash
        +int nfree
        +int nunused
        +List* free_workers
    }
    ParallelApplyWorkerInfo --> ParallelApplyWorkerShared
    ParallelApplyWorkerPool "1" --> "*" ParallelApplyWorkerInfo
```

### 3.2 关键结构定义(源码引用)

#### ParallelApplyWorkerShared(共享段内,所有进程可见)

```c
/* src/include/replication/worker_internal.h */
typedef struct ParallelApplyWorkerShared {
    slock_t        mutex;          /* 保护下面的状态字段 */
    ParallelApplyWorkerStatus pa_status;

    TransactionId  xid;            /* PA 正在处理的事务 */
    Oid            suboid;         /* subscription OID */
    XLogRecPtr     finish_lsn;     /* 该事务的 finish LSN */
    XLogRecPtr     send_lsn;       /* 该事务的 send LSN(用于支持 partial serialize) */

    shm_mq_handle *mq_handle;     /* leader → PA 数据通道 */
    shm_mq_handle *error_mq_handle;/* PA → leader 错误通道 */
    int            parallel_apply_wait_id;  /* lmgr 等待 ID */
    volatile bool  pa_lock_held;   /* PA 是否持有流锁 */
} ParallelApplyWorkerShared;
```

#### ParallelApplyWorkerInfo(leader 进程本地)

```c
typedef struct ParallelApplyWorkerInfo {
    int           worker_index;    /* 在 LogicalRepWorker 数组中的索引 */
    dsm_segment  *seg;             /* 共享内存段 */
    shm_mq_handle *mq_handle;      /* 指向 shared.mq_handle */
    shm_mq_handle *error_mq_handle;/* 指向 shared.error_mq_handle */

    TransactionId xid;
    Oid           suboid;
    ParallelApplyWorkerShared *shared;

    List         *streams;         /* 该 worker 处理的 stream 列表 */
    bool          in_use;
    bool          in_stream;
    bool          lost;            /* 异常退出标记 */
} ParallelApplyWorkerInfo;
```

#### ParallelApplyWorkerPool(PA worker 池)

```c
/* applyparallelworker.c */
static HTAB *ParallelApplyWorkerPool = NULL;  /* 全局 hash,key = xid */
static int  parallel_apply_worker_nfree = 0;   /* 空闲 worker 数 */
static int  parallel_apply_worker_nunused = 0; /* 未使用 worker 数 */
```

> 💡 **注意**:`ParallelApplyWorkerPool` 是 **leader apply worker 进程内的全局变量**,不在共享内存里。

### 3.3 DSM Segment + shm_mq

```mermaid
flowchart LR
    subgraph DSM[DSM Segment<br/>dsm_create per PA worker]
        S1[shm_mq<br/>leader → PA<br/>数据通道]
        S2[shm_mq<br/>PA → leader<br/>错误通道]
        S3[ParallelApplyWorkerShared<br/>状态 + 同步字段]
    end
    Ldr[Leader Process] -->|attach + sender| S1
    Ldr -->|attach + receiver| S2
    Ldr -->|读写| S3
    PA[PA Process] -->|attach + receiver| S1
    PA -->|attach + sender| S2
    PA -->|读写| S3
```

**关键点**:
- 每启动一个 PA worker,**单独** `dsm_create` 一个段(不用一个大段分给所有人,避免浪费)
- 段大小 = `pa_setup_dsm_size()` 计算
- 段 handle 通过 `BackgroundWorkerArray` 传给 PA 子进程

## 四、启动流程

### 4.1 启动顺序

```mermaid
sequenceDiagram
    participant C as CREATE SUBSCRIPTION
    participant Post as postmaster
    participant AL as ApplyLauncher
    participant AW as ApplyWorker<br/>(leader)
    participant PA as PA Worker
    participant BG as BackgroundWorkerArray

    C->>Post: streaming=parallel
    Post->>AL: fork launcher
    AL->>AW: fork + attach subscription
    AW->>AW: ApplyWorkerMain
    Note over AW: 循环接收 stream

    AW->>AW: 收到 STREAM_START<br/>streaming=parallel
    AW->>AW: pa_can_start()?<br/>检查 max_parallel_apply_workers
    AW->>BG: 申请 BackgroundWorker slot
    BG->>PA: fork + 给 dsm_segment handle
    PA->>PA: ParallelApplyWorkerMain
    PA->>AW: shm_mq ready
    AW->>AW: 把 winfo 加入 ParallelApplyWorkerPool
```

### 4.2 关键函数:`pa_launch_parallel_worker`

```c
/* src/backend/replication/logical/worker.c */
static bool
pa_launch_parallel_worker(TransactionId xid,
                          Oid suboid,
                          XLogRecPtr relptr,
                          ParallelApplyWorkerInfo **winfo)
{
    /* 1. 检查能否启动 */
    if (!pa_can_start())
        return false;

    /* 2. 申请 background worker 槽位 */
    slot = AssignParallelApplyWorkerSlot(suboid, &worker_index);

    /* 3. 创建 DSM segment */
    size = pa_setup_dsm_size();
    dsm_segment *seg = dsm_create(size, 0);

    /* 4. 在 DSM 中创建 shm_mq(数据 + 错误) */
    pa_setup_dsm(winfo_local);

    /* 5. 注册 BackgroundWorker */
    worker.bgw_flags = BGWORKER_SHMEM_ACCESS;
    worker.bgw_start_time = BgWorkerStart_ConsistentState;
    worker.bgw_main = ParallelApplyWorkerMain;
    /* 关键:把 dsm_segment handle 通过 main_arg 传给子进程 */
    snprintf(worker.bgw_main_arg, ...);
    RegisterDynamicBackgroundWorker(&worker, &handle);

    /* 6. 把 winfo 加入 pool */
    *winfo = pa_allocate_worker(xid);
    hash_search(ParallelApplyWorkerPool, ...);

    return true;
}
```

**源码位置**:`worker.c::apply_handle_stream_start` 内部调用。

### 4.3 关键检查:`pa_can_start`

```c
/* applyparallelworker.c */
static bool pa_can_start(void)
{
    /* 检查 max_parallel_apply_workers_per_subscription 是否已满 */
    if (nparallelapplyworkers >= max_parallel_apply_workers_per_subscription)
        return false;

    /* 检查当前事务是否已分配 worker */
    if (pa_find_worker(MyLogicalRepWorker->xid) != NULL)
        return false;

    return true;
}
```

**注意**:**不检查 worker pool 是否有空闲 worker** —— 即使有空闲,也可能启动新的(只有当超过 pool 阈值后才复用)。

### 4.4 关键函数:`pa_setup_dsm`

```c
/* applyparallelworker.c */
static void pa_setup_dsm(ParallelApplyWorkerInfo *winfo)
{
    /* 分配共享段 */
    winfo->seg = dsm_create(pa_setup_dsm_size(), 0);

    /* 映射到 leader 进程 */
    dsm_segment_address(winfo->seg);

    /* 在段内分配 ParallelApplyWorkerShared */
    winfo->shared = dsm_segment_address(winfo->seg) + 0;
    MemSet(winfo->shared, 0, sizeof(ParallelApplyWorkerShared));

    /* 创建两个 shm_mq:数据通道 + 错误通道 */
    shm_mq_create(&mq, ...)            /* leader 写,PA 读 */
    shm_mq_create(&error_mq, ...)      /* PA 写,leader 读 */

    /* 关联到 shared */
    winfo->shared->mq_handle = shm_mq_attach(&mq, seg, ...);
    winfo->shared->error_mq_handle = shm_mq_attach(&error_mq, seg, ...);

    /* 设为可发送/可接收 */
    shm_mq_set_sender(winfo->shared->mq_handle);
    shm_mq_set_receiver(winfo->shared->error_mq_handle);
}
```

### 4.5 DSM 大小计算

```c
static Size pa_setup_dsm_size(void)
{
    Size        size = 0;

    size = add_size(size, sizeof(ParallelApplyWorkerShared));
    size = add_size(size, shm_mq_size(...));  /* 数据 mq */
    size = add_size(size, shm_mq_size(...));  /* 错误 mq */
    /* 对齐 */
    size = BUFFERALIGN(size);

    return size;
}
```

## 五、运行机制:数据流转

### 5.1 完整的 stream 处理流程

```mermaid
sequenceDiagram
    autonumber
    participant Pub as Publisher
    participant Ldr as Leader Worker
    participant PA as PA Worker
    participant DB as Subscriber DB

    Pub->>Ldr: STREAM_START(streaming=parallel, xid, suboid)
    Note over Ldr: apply_handle_stream_start()
    Ldr->>Ldr: pa_can_start()?
    Ldr->>Ldr: pa_launch_parallel_worker()
    Ldr-->>PA: fork + 传递 dsm_segment handle

    PA->>PA: ParallelApplyWorkerMain
    PA->>PA: 初始化 ParallelApplyWorkerShared
    PA->>PA: WaitLatch(mq_handle)

    Ldr->>PA: shm_mq_send(START_STREAM message)
    PA->>PA: ProcessParallelApplyMessages()

    loop 持续接收 stream chunks
        Pub->>Ldr: STREAM_CHUNK
        Ldr->>Ldr: apply_handle_stream_chunk()
        Ldr->>PA: shm_mq_send(CHUNK data)
        PA->>DB: apply DML
    end

    alt PA 慢于 publisher
        Ldr->>Ldr: pa_switch_to_partial_serialize()<br/>部分变更落盘
    else 一切正常
        Ldr->>PA: 持续推送
    end

    Pub->>Ldr: STREAM_STOP
    Ldr->>Ldr: apply_handle_stream_stop()
    Ldr->>Ldr: pa_lock_stream(xid, AccessExclusive)
    Note over Ldr: 防 PA / leader 死锁
    Ldr->>PA: 等待 PA 完成当前 chunk
    PA->>PA: 处理完当前所有数据
    PA->>DB: 提交本地事务(暂时,等待 leader ack)

    Ldr->>Ldr: 收到 STREAM_COMMIT
    Ldr->>PA: 发送 commit
    PA->>DB: 正式 commit
    PA-->>Ldr: ack 完成
    Ldr->>Ldr: 推进 replication origin
```

### 5.2 关键函数:`pa_send_data`

```c
/* applyparallelworker.c */
bool pa_send_data(ParallelApplyWorkerInfo *winfo,
                  Size nbytes,
                  const void *data)
{
    /* 1. 持有 shm_mq 锁(通过 shm_mq 内部) */
    /* 2. 把数据写入 shm_mq */
    shm_mq_send(winfo->shared->mq_handle, nbytes, data, ...);
    /* 3. 如果 PA 阻塞等待 → 唤醒(通过 latch) */
    SetLatch(winfo->shared->waitLatch);
    return true;
}
```

### 5.3 关键函数:`pa_lock_stream`(防死锁)

```c
/* applyparallelworker.c */
static void pa_lock_stream(TransactionId xid)
{
    /* leader 在发送 STREAM_STOP 之前获取锁 */
    LockSharedObject(...);  /* AccessExclusive */
    winfo->shared->pa_lock_held = true;
}

static void pa_unlock_stream(...)
{
    /* STREAM_COMMIT 后释放 */
    winfo->shared->pa_lock_held = false;
    UnlockSharedObject(...);
}
```

**为什么需要这个锁?** 见下一节"并发安全"。

### 5.4 关键函数:`pa_wait_for_xact_finish`

```c
/* applyparallelworker.c */
static void pa_wait_for_xact_finish(ParallelApplyWorkerInfo *winfo)
{
    /* leader 等待 PA 完成(在 STREAM_COMMIT 阶段) */
    while (!pa_get_xact_state(winfo, PA_FINISHED))
    {
        /* 如果 PA 持有锁且等待 → lmgr 等待 */
        if (winfo->shared->pa_lock_held)
            ProcWaitForSignal();

        WaitLatch(...);  /* 等 PA 唤醒 */
    }
}
```

## 六、并发安全:死锁防护

### 6.1 死锁场景(源码注释里有详细描述)

```mermaid
sequenceDiagram
    autonumber
    participant Pub as Publisher
    participant LA as Leader (LA)
    participant PA as PA Worker
    participant DB as Subscriber DB

    Note over Pub: TX-1:INSERT foo K=5<br/>TX-2:UPDATE foo K=5
    Pub->>LA: TX-1 BEGIN + INSERT
    LA->>PA: stream TX-1 的 INSERT
    PA->>DB: apply INSERT
    Note over PA: 拿到 row-level lock

    Pub->>LA: TX-2 BEGIN + UPDATE
    LA->>DB: leader 直接 apply UPDATE(TX-2)
    Note over LA: TX-2 在 leader 串行 apply
    LA->>DB: blocked waiting row lock<br/>(PA 持锁)
```

**死锁**:
- PA 等 leader 给下一段 stream(LA 等 PA 完成 TX-1)
- LA 等 PA 释放行锁(PA 等 LA 给 stream)

### 6.2 解法:`pa_lock_stream` + lmgr

```c
/* leader 在 STREAM_STOP 前获取 AccessExclusive 锁 */
pa_lock_stream(xid);

/* PA 在等下一段 stream 时,先 acquire 这把锁 */
/* 如果 LA 持有 → PA blocked(释放自己持有的行锁) */
if (!pa_lock_held)
    LockSharedObject(LA_xid, AccessShare);
else
    ProcWaitForSignal();  /* 等 LA 处理完 */

/* leader 在 STREAM_COMMIT 后释放锁 */
pa_unlock_stream(xid);
```

**这套机制让 lmgr 锁管理器能检测到这种循环等待并 abort 一方**。

### 6.3 文件 spill(partial serialize)

区分两次决定。首段没有分到 worker，整笔事务由 leader 暂存。已经分到 worker 后，若共享消息队列持续无法写入，leader 可以把剩余消息转存到文件，仍由原 worker 应用。

在 `applyparallelworker.c` 中搜索 `SHM_SEND_TIMEOUT_MS`。PG18 此处有约十秒的内部重试预算。以提交消息为例，跟踪 `worker.c:2218–2230` 的模式切换、文件写入和 `FS_SERIALIZE_DONE`，最后仍需等待原 worker 完成。

## 七、Worker Pool 设计

### 7.1 Pool 结构

```mermaid
flowchart LR
    A[ParallelApplyWorkerPool<br/>HTAB]::: root --> B{key = xid}
    B --> C1[ParallelApplyWorkerInfo #1]::: warm
    B --> C2[ParallelApplyWorkerInfo #2]::: warm
    B --> C3[ParallelApplyWorkerInfo #3]::: warm
    C1 --> D1[in_use: true<br/>xid: 1234]::: hot
    C2 --> D2[in_use: false<br/>可复用]::: ok
    C3 --> D3[in_use: true<br/>xid: 5678]::: hot
    classDef root fill:#dcfce7,stroke:#15803d
    classDef warm fill:#dbeafe,stroke:#1d4ed8
    classDef hot fill:#fee2e2,stroke:#dc2626
    classDef ok fill:#d1fae5,stroke:#047857
```

### 7.2 复用策略(源码头部注释)

```text
/* applyparallelworker.c 头部注释 */
我们维护每个 worker 的信息(ParallelApplyWorkerInfo)在
ParallelApplyWorkerPool 中。成功启动新 worker 后,它的信息被
加入 pool。Worker 完成 apply 后被标记为"可复用"。

在启动新 worker 之前,我们先检查 pool 是否有可复用的。
注意:我们保留 pool 中最多 max_parallel_apply_workers_per_subscription / 2 个
worker,超过后,worker 完成事务后直接退出(不留在 pool 中)。
```

**关键策略**:
- `parallel_apply_worker_nunused <= max_parallel_apply_workers_per_subscription / 2`:保持在 pool
- 否则:worker 完成后退出(节省内存)

### 7.3 关键函数:`pa_allocate_worker`

```c
/* applyparallelworker.c */
ParallelApplyWorkerInfo *
pa_allocate_worker(TransactionId xid)
{
    /* 1. 先查 pool 是否有空闲的 */
    if (parallel_apply_worker_nfree > 0 && !pool_full()) {
        winfo = llast(ParallelApplyWorkerPool->free_list);
        winfo->xid = xid;
        parallel_apply_worker_nfree--;
        return winfo;
    }

    /* 2. 没有空闲的,启动新 worker */
    pa_launch_parallel_worker(xid, &winfo);
    return winfo;
}
```

### 7.4 关键函数:`pa_free_worker`

```c
static void pa_free_worker(ParallelApplyWorkerInfo *winfo)
{
    /* 1. 标记 in_use = false */
    winfo->in_use = false;

    /* 2. 决定是否保留在 pool */
    parallel_apply_worker_nunused++;
    if (parallel_apply_worker_nunused > max_parallel_apply_workers_per_subscription / 2) {
        /* 超过阈值 → 关闭这个 worker */
        pa_free_worker_info(winfo);  /* 终止 + dsm_detach */
        parallel_apply_worker_nunused--;
    } else {
        /* 保留在 pool,加入 free_list */
        lappend(ParallelApplyWorkerPool->free_list, winfo);
        parallel_apply_worker_nfree++;
    }
}
```

## 八、PA Worker 的主循环

### 8.1 入口:`ParallelApplyWorkerMain`

```c
/* applyparallelworker.c */
void ParallelApplyWorkerMain(Datum main_arg)
{
    /* 1. 解析 main_arg 拿到 dsm_segment handle */
    dsm_segment *seg = ...;
    ParallelApplyWorkerShared *shared = dsm_attach(seg);

    /* 2. 初始化全局变量 MyParallelShared */
    MyParallelShared = shared;

    /* 3. 初始化进程 */
    InitProcess();
    InitPostgres(...);
    /* 4. 进入 apply 循环 */
    LogicalParallelApplyLoop(shared->mq_handle);
}
```

### 8.2 主循环:`LogicalParallelApplyLoop`

```c
static void LogicalParallelApplyLoop(shm_mq_handle *mqh)
{
    while (true) {
        /* 1. 等 latch 或消息 */
        ResetLatch(MyLatch);
        WaitLatch(MyLatch, WL_LATCH_SET | WL_SOCKET_READABLE, -1,
                  WAIT_EVENT_PARALLEL_APPLY_MAIN);

        /* 2. 处理消息(来自 leader 的变更) */
        if (ParallelApplyMessagePending)
            ProcessParallelApplyMessages();

        /* 3. 处理中断(来自 leader 的命令) */
        if (ParallelApplyMessageInterruptPending)
            ProcessParallelApplyInterrupts();

        /* 4. 检查是否需要退出 */
        CHECK_FOR_INTERRUPTS();
        if (got_stophandler)
            break;
    }

    /* 5. 清理 */
    pa_shutdown(0, 0);
}
```

### 8.3 消息处理:`ProcessParallelApplyMessages`

```c
static void ProcessParallelApplyMessages(void)
{
    StringInfoData msg;
    char msg_type;

    while (shm_mq_receive(mqh, &msg, false)) {
        msg_type = pq_getmsgbyte(&msg);
        switch (msg_type) {
            case 'w':  /* STREAM_START */
                /* 进入新 stream 的状态 */
                break;
            case 'p':  /* STREAM_CHUNK */
                /* 处理一段变更 */
                apply_change(&msg);
                break;
            case 'k':  /* STREAM_STOP */
                /* stream 结束,准备 commit */
                apply_stream_stop(&msg);
                break;
            case 'c':  /* STREAM_COMMIT */
                /* commit */
                apply_commit(&msg);
                break;
            case 'a':  /* STREAM_ABORT */
                apply_abort(&msg);
                break;
        }
    }
}
```

## 九、错误处理与中断

### 9.1 错误传递路径

```mermaid
sequenceDiagram
    participant PA as PA Worker
    participant ErrMQ as shm_mq (错误通道)
    participant Ldr as Leader Worker

    PA->>PA: 触发 ERROR(比如约束冲突)
    Note over PA: ereport(ERROR) / ereport(FATAL)

    PA->>ErrMQ: 序列化错误信息
    Note over PA: 通过 emit_log_hook 拦截<br/>(详见 emode_for_destination)

    ErrMQ->>Ldr: shm_mq 错误消息
    Ldr->>Ldr: 收到错误,标记 ParallelApplyWorkerShared.pa_status = PA_ERROR
    Ldr->>Ldr: HandleParallelApplyMessageInterrupt
    Ldr->>Ldr: 决定怎么处理
    alt disable_on_error = on
        Ldr->>Ldr: DisableSubscription
    else disable_on_error = off
        Ldr->>Ldr: 跳过失败事务
    end
```

### 9.2 关键函数:`HandleParallelApplyMessageInterrupt`

```c
void HandleParallelApplyMessageInterrupt(void)
{
    ParallelApplyWorkerShared *shared = MyParallelShared;

    switch (shared->pa_status) {
        case PA_ERROR:
            /* 错误:转发给用户 */
            ereport(ERROR, ...);
            break;
        case PA_FATAL:
            /* 致命错误:终止整个 apply */
            ereport(FATAL, ...);
            break;
        case PA_FINISHED:
            /* 正常完成 */
            break;
        default:
            break;
    }
}
```

## 十、如何验证并行回放

在订阅端先核对配置和订阅选项。PG18 默认使用 parallel，实际能否分配还受每订阅上限、全局逻辑复制进程和后台进程容量约束。

```sql
SELECT name, setting, context FROM pg_settings
WHERE name IN ('max_parallel_apply_workers_per_subscription',
               'max_logical_replication_workers','max_worker_processes');
SELECT subname, substream FROM pg_subscription;
SELECT subname, worker_type, pid, leader_pid, received_lsn
FROM pg_stat_subscription
ORDER BY subname, leader_pid, pid;
```

`substream` 中 p 表示 parallel，t 表示 on，f 表示 off。用 psql 的 `\watch 1` 重复最后一条查询，观察 parallel apply 行的 leader_pid。并行进程的 received_lsn 为空，不能用它推算回放延迟。短事务也可能在两次采样之间完成。

在发布端同时采样以下计数。对同一个槽比较两次结果，注意统计重置时间。stream_count 增加只能证明发生了流式解码，无法单独证明订阅端使用了并行进程。

```sql
SELECT slot_name, stream_txns, stream_count, stream_bytes,
       spill_txns, spill_bytes, stats_reset
FROM pg_stat_replication_slots;
```

### 设计一次有对照的测试

在隔离环境固定表结构、索引、数据量和网络条件。先运行一笔大事务，再运行两笔同时写不同主键范围的大事务。分别在 streaming 为 on 和 parallel 时记录发布端提交到订阅端新查询首次看到标记行的时间。

如果 stream_count 没增长，先检查发布端的 `logical_decoding_work_mem` 和事务规模。若发生流式传输但订阅端没观察到 worker，检查订阅选项、进程额度和采样间隔。若进程在等待锁，继续检查 `pg_stat_activity` 与 `pg_blocking_pids(pid)`。

## 参考

- [PG18 订阅选项](https://www.postgresql.org/docs/18/sql-createsubscription.html)
- [PG18 统计视图](https://www.postgresql.org/docs/18/monitoring-stats.html)
- [并行进程实现](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/applyparallelworker.c#L1649)
