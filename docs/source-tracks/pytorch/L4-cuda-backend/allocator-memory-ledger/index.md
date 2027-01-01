---
description: "显存为什么只涨不跌：cudaMalloc 太贵所以批发出租——512B 取整、块池与 best-fit 检索、段拆分与释放合并、recordStream 的跨流事件、OOM 报错里 reserved 与 allocated 两种口径。按本机源码树逐字核验。"
difficulty: 3
---

# CUDACachingAllocator：一张卡的显存账

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 基于 PyTorch trunk 源码（本机 `/work/ai/cwork/pytorch`，`version.txt` = 2.17.0a0，commit `6dfe25f39f8`，2026-12-04；文中引用的行号与代码块全部按这棵树核验）拆 CUDA 缓存分配器：cudaMalloc 为什么不能直用、Block 与两个池的账本结构、一次分配从检索到拆分的全程、释放的合并规则、跨流使用的 recordStream 事件、OOM 报错里 reserved 与 allocated 的口径 | 2026-12-14 |

```python
x = torch.randn(4096, 4096, device='cuda')   # 申请 64 MB
del x                                        # 显存占用纹丝不动
y = torch.randn(4096, 4096, device='cuda')   # 秒回
torch.cuda.empty_cache()                     # 这时才还一点给驱动
```

四行代码，两个所有写 CUDA 的人都撞过的现象：**显存只涨不跌**、
**分配快得出奇**。它们是同一设计的两面。

[架构地图那篇](../../L1-overview/pytorch-architecture-map/index.md)
4.6 节说过：`cudaMalloc` 是同步调用，频繁申请释放既慢又碎，
所以 PyTorch 自建缓存分配器——`cudaMalloc` 一大块、切块出租、
释放不还驱动。

这篇文章把那三句话拆到函数级：块怎么记、怎么找、怎么切、怎么还、
跨流怎么保证安全，以及那句 `CUDA out of memory` 报错里每个数字
的口径。

本文假设你读过本系列前三篇，知道 stream（流）是 GPU 上的任务
队列；不需要 CUDA 显存管理的背景知识，出现的概念当场解释。

---

## 一、cudaMalloc 为什么不能直接用

每次张量运算都要显存：激活、梯度、参数。如果每个张量都
`cudaMalloc`/`cudaFree` 一轮，两个问题立刻出现：

1. **慢**：`cudaMalloc` 会隐式同步设备——所有在跑的 kernel 得
   让路，一次几毫秒，训练循环里每 step 上百次分配根本不可接受；
2. **碎**：每次申请一块「刚好」的大小，反复进出之后物理显存被
   切得七零八落，明明总空闲够 1 GB，却凑不出连续的一块。

分配器的答案是**批发转零售**：`cudaMalloc` 一次批发一大段
（segment），切成小块零售给张量；张量释放时块回到池里等下一次
复用，驱动一无所知。批发多大、怎么切，是写死的政策
（`c10/core/AllocatorConfig.h`）：

```cpp
// c10/core/AllocatorConfig.h:14-24
// "small" allocations are packed in 2 MiB blocks
constexpr size_t kSmallBuffer = 2097152;
// all sizes are rounded to at least 512 bytes
constexpr size_t kMinBlockSize = 512;
// largest "small" allocation is 1 MiB
constexpr size_t kSmallSize = 1048576;
// allocations between 1 and 10 MiB may use kLargeBuffer
constexpr size_t kMinLargeAlloc = 10485760;
// round up large allocations to 2 MiB
constexpr size_t kRoundLarge = 2097152;
```

五行注释就是三层政策：**小于 1 MiB 的申请走小池**（批发 2 MiB
一段，内部按 512 B 的倍数切块）；**1–10 MiB 走大池**（批发
大段）；**10 MiB 以上按 2 MiB 取整批发**。零售的最小面额
512 B——比这小的申请也按 512 B 记账，因为更细的粒度省不出
有意义的显存，却让账本碎成渣。

```mermaid
flowchart TB
    A["张量申请 1.2 MB"] --> B["round_size 取整"]
    B --> C{"大小分流"}
    C -- "≤ 1 MiB" --> D["小池<br/>批发 2 MiB 段"]
    C -- "1~10 MiB" --> E["大池<br/>批发大段"]
    C -- "> 10 MiB" --> F["按 2 MiB 取整批发"]
    D --> G["段内切块零售<br/>512 B 起步"]
    E --> G
    F --> G
```

---

## 二、账本结构：Block 与两个池

池里的每一块内存是一条 `Block` 记录。字段不多，每个都在
后面用到（`c10/cuda/CUDACachingAllocator.cpp:Block`）：

```cpp
// c10/cuda/CUDACachingAllocator.cpp:235-253
struct Block {
  c10::DeviceIndex device; // gpu
  cudaStream_t stream; // allocation stream
  CaptureId_t capture_id{0}; // capture in which this allocation was made
  stream_set stream_uses; // streams on which the block was used
  int32_t registration_counter{-1};
  size_t size; // block size in bytes
  size_t requested_size; // memory originally requested
  BlockPool* pool{nullptr}; // owning memory pool
  void* ptr{nullptr}; // memory address
  bool allocated{false}; // in-use flag
  bool mapped{true}; // is the virtual address range this Block references
                     // backed by physical pages. Always true when
                     // expandable_segment_ is null. When false
                     // This Block will be aligned to the segment size
                     // of its expandable_segment_.
  Block* prev{nullptr}; // prev block if split from a larger allocation
  Block* next{nullptr}; // next block if split from a larger allocation
  int event_count{0}; // number of outstanding CUDA events
```

五个字段值得点名：`stream`——块出生在哪条流，之后只给这条流
复用（第五节讲为什么）；`stream_uses`——除出生流外还被哪些流
用过（跨流安全的账）；`size` 与 `requested_size`——对齐后的
块大小与用户原本要的大小，两者的差就是零售取整的碎头；
`prev`/`next`——段内切分的双向链，合并邻居时靠它找亲戚。

池本身是两棵按比较器排好序的集合。排序键的顺序就是检索
策略（`c10/cuda/CUDACachingAllocator.cpp:BlockComparatorSizeCounterAddress`）：

```cpp
// c10/cuda/CUDACachingAllocator.cpp:1249-1269
bool BlockComparatorSizeCounterAddress::operator()(
    const Block* a,
    const Block* b) const {
  if (a->stream != b->stream) {
    return std::less<>{}(a->stream, b->stream);
  }
  if (a->size != b->size) {
    return a->size < b->size;
  }
  if (a->registration_counter != b->registration_counter) {
    return a->registration_counter < b->registration_counter;
  }
  return std::less<>{}(a->ptr, b->ptr);
}

bool BlockComparatorAddress::operator()(const Block* a, const Block* b) const {
  if (a->stream != b->stream) {
    return std::less<>{}(a->stream, b->stream);
  }
  return std::less<>{}(a->ptr, b->ptr);
}
```

第一个比较器管**找块**：同流优先、再按大小升序——集合有序，
检索就能用 `lower_bound` 直接跳到「第一个放得下的块」，这就是
**best-fit**（能装下的最小块优先，把大块留给大申请）。
第二个比较器管**找邻居**：按地址排——释放合并时，段的物理
布局就是这棵树的顺序。

---

## 三、一次分配的全程

`malloc` 的主干（`c10/cuda/CUDACachingAllocator.cpp:malloc`）：

```cpp
// c10/cuda/CUDACachingAllocator.cpp:1924-1972
    size_t size = round_size(orig_size);
    auto& pool = get_pool(size, stream);
    const size_t alloc_size = get_allocation_size(size);
    bool active_user_pool =
        pool.owner_PrivatePool && pool.owner_PrivatePool->allocator();
    // The expandable segments are only active on the default pool.
    bool is_expandable_segments_active =
        CUDAAllocatorConfig::expandable_segments() && !active_user_pool;
    AllocParams params(
        device_id,
        size,
        block_reuse_stream,
        &pool,
        alloc_size,
        is_expandable_segments_active);
    params.stat_types = get_stat_types_for_pool(pool);

#if TORCH_HAVE_SDT
    // `allocated` is cumulative, so its delta is the memory newly reserved by
    // this call even if the retry path below releases cached blocks.
    const auto& reserved_stat =
        stats.reserved_bytes[static_cast<size_t>(StatType::AGGREGATE)];
    const int64_t reserved_before = reserved_stat.allocated;
#endif

    // First, try to get a block from the existing pool.
    bool block_found =
        // Search pool
        get_free_block(params)
        // Trigger callbacks and retry search
        || (trigger_free_memory_callbacks(params) && get_free_block(params));

    // Can't reuse an existing block; try to get a new one.
    if (!block_found) {
      // Do garbage collection if the flag is set. Not during graph capture:
      // cudaFree invalidates it.
      if (allowed_memory_maximum.has_value() &&
          AcceleratorAllocatorConfig::garbage_collection_threshold() > 0.0 &&
          !is_capture_context()) [[unlikely]] {
        garbage_collect_cached_blocks(context);
        drain_deferred_custom_frees_outside_lock(lock);
      }

      // Attempt allocate
      // WARNING: alloc_block may release the allocator lock when calling
      // cudaMalloc. So far this function has not modified allocator state, but
      // keep in mind that any observed allocator state may change across calls
      // to alloc_block since it may release the lock.
      block_found = alloc_block(params, false, context, lock);
```

三个动作依次发生。

**取整**：`round_size`
（`c10/cuda/CUDACachingAllocator.cpp:round_size`）把申请对齐到
512 B 的倍数——第一节的零售面额在这里兑现。**检索**：
`get_free_block` 用第一节那棵有序集合做 best-fit
（`c10/cuda/CUDACachingAllocator.cpp:get_free_block`）：

```cpp
// c10/cuda/CUDACachingAllocator.cpp:4279-4290
  bool get_free_block(AllocParams& p) {
    BlockPool& pool = *p.pool;

    if (allowed_memory_maximum.has_value() &&
        AcceleratorAllocatorConfig::garbage_collection_threshold() > 0.0)
        [[unlikely]] {
      // Track block reuse interval only when garbage collection is enabled.
      ++pool.get_free_blocks_call_count;
    }
    auto it = pool.blocks.lower_bound(&p.search_key);
    if (it == pool.blocks.end() || (*it)->stream != p.stream())
      return false;
```

**兜底**：池里没有放得下的块，才走 `alloc_block` 去
`cudaMalloc` 批发新段——注意 WARNING 注释的自曝：分配器自己的
锁在 cudaMalloc 期间会被放开，「你观察到的一切状态都可能变」。
这也是分配器写得极其谨慎的原因：**它自己是被并发调用的**。

批到新段还要**切**：申请 1.2 MB、批来 2 MB 段，剩下的 0.8 MB
立刻切成一个空闲块留在池里。切出来的块由 `prev`/`next` 挂成
双向链，第五节合并时用。

```mermaid
flowchart LR
    A["申请 orig_size"] --> B["round_size<br/>对齐 512 B"]
    B --> C["get_pool 按大小分流"]
    C --> D{"get_free_block<br/>池里找 best-fit"}
    D -- 命中 --> G["拆出 size 大小的块<br/>余量留作空闲块"]
    D -- 未命中 --> E["alloc_block<br/>cudaMalloc 批发新段"]
    E --> G
    G --> H["返回给张量<br/>记录 requested_size"]
```

---

## 四、释放：块回池，不还驱动

`del x` 走到 `free(block)`：块标记 `allocated = false`，插回池
——**驱动一无所知，显存占用纹丝不动**。开头的谜解开一半。
剩下的一半是：回池的块如果能和邻居拼成整段，就该合并，
否则池会越放越碎。合并的守门规则
（`c10/cuda/CUDACachingAllocator.cpp:try_merge_blocks`）：

```cpp
// c10/cuda/CUDACachingAllocator.cpp:4154-4158
  size_t try_merge_blocks(Block* dst, Block* src, BlockPool& pool) {
    if (!src || src->allocated || src->event_count > 0 ||
        !src->stream_uses.empty() || dst->mapped != src->mapped) {
      return 0;
    }
```

四个否决条件，三个都在防「别人还在用」：邻居还在服役
（`allocated`）、邻居挂着未决的跨流事件（`event_count`，
第五节）、邻居被别的流用过且尚未确认完成（`stream_uses`）。

合并是**纯记账**——改指针、改大小，物理显存一个字节都不动。
只有合并出完整空闲段、且段被挤出池之后，`cudaFree` 才会发生——
那正是 `torch.cuda.empty_cache()` 手动触发的事。

到这里，「只涨不跌」的账算清了。显存有两个口径，OOM 报错里
并肩出现的两个词：

| 口径 | 含义 | 什么时候涨/降 |
| --- | --- | --- |
| allocated | 张量真正占用的 | 分配涨、张量释放降 |
| reserved | 向驱动批发来的总量 | 批发涨、`empty_cache` 降 |

`nvidia-smi` 看到的是 reserved；`torch.cuda.memory_allocated()`
看到的是 allocated。两者之差就是池里躺着待复用的空闲块——
「看起来满了，其实还够用」的数学。

```mermaid
flowchart TB
    subgraph R["nvidia-smi 看到的 = reserved"]
        S["已批发段"]
    end
    S --> A1["allocated：张量占用中"]
    S --> F1["池内空闲：等复用<br/>empty_cache 才归还驱动"]
```

---

## 五、跨流使用：recordStream 与事件

块只供出生流复用，是安全性假设。但真实训练里张量经常**跨流**：
一个 stream 上算出的中间结果，被另一个 stream 的 kernel 读。
分配器必须回答「这块显存什么时候能安全复用」——答案用事件
（event）记账。

张量被非出生流使用时，用户侧调 `tensor.record_stream(stream)`，
落进
（`c10/cuda/CUDACachingAllocator.cpp:recordStream`）：

```cpp
// c10/cuda/CUDACachingAllocator.cpp:2811-2825
  void recordStream(Block* block, cuda::CUDAStream stream) {
    std::lock_guard<std::recursive_mutex> lock(mutex);
    if (stream.stream() == block->stream) {
      // ignore uses on the allocation stream, since those don't require any
      // special synchronization
      return;
    }
    if (C10_UNLIKELY(capture_tracker_.hasActiveCaptures())) {
      if (capture_tracker_.reuseStream(stream.stream()) == block->stream) {
        // Ignore uses in the allocation's reuse domain, since they don't
        // require separate stream-lifetime tracking.
        return;
      }
    }
    block->stream_uses.insert(stream);
```

同流使用直接忽略——出生流的复用天然安全（同一条流内的操作
有序）。异流则把流记进 `stream_uses`：这块块从此**不能被合并、
不能被复用**（第四节合并函数的头两个否决条件就是冲它来的），
直到块释放时挂上事件、事件确认对应流的活干完了——
（`c10/cuda/CUDACachingAllocator.cpp:insert_events`）：

```cpp
// c10/cuda/CUDACachingAllocator.cpp:4936-4953
  void insert_events(Block* block) {
    c10::DeviceIndex prev_device = 0;
    C10_CUDA_CHECK(c10::cuda::GetDevice(&prev_device));

    stream_set streams(std::move(block->stream_uses));
    AT_ASSERT(block->stream_uses.empty());
    for (auto& stream : streams) {
      C10_CUDA_CHECK(c10::cuda::SetDevice(stream.device_index()));

      EventPool::Event event = create_event_internal(stream.device_index());
      C10_CUDA_CHECK(cudaEventRecord(*event, stream.stream()));

      block->event_count++;
      cuda_events[stream].emplace_back(std::move(event), block);
    }

    C10_CUDA_CHECK(c10::cuda::MaybeSetDevice(prev_device));
  }
```

在每个用过它的流上插一个 CUDA event，event 数挂在块上；分配器
周期性查询，事件齐了才解禁。这就是第一节那句注释
「allocations and frees 应被看作对内存段的使用，与 kernel
launch 同类」落到机制上的样子：**流的有序性是免费的正确性，
跨流才要付事件的代价**。

```mermaid
sequenceDiagram
    participant S1 as 出生流 A
    participant S2 as 消费流 B
    participant Al as 分配器
    S1->>Al: 块 X 出生（stream=A）
    S2->>Al: recordStream(X, B)
    Al->>Al: X.stream_uses += B
    Note over Al: X 不可合并、不可复用
    S1->>Al: del X（释放回池）
    Al->>S2: insert_events：在 B 上挂 event
    S2-->>Al: event 完成
    Al->>Al: X 解禁，可复用/合并
```

4 MiB 加上 8 MiB，能接住 10 MiB 的申请吗？把[缓存分配器](/labs/pytorch/#allocator)里的两个块隔开，再让大块等一个跨流事件，分别检查候选列表。

---

## 六、OOM 报错的解剖

池耗尽且 `cudaMalloc` 也失败时，才轮到那句报错。它的拼装现场
（`c10/cuda/CUDACachingAllocator.cpp:OutOfMemoryError` 节选）：

```cpp
// c10/cuda/CUDACachingAllocator.cpp:2165-2186
      TORCH_CHECK_WITH(
          OutOfMemoryError,
          false,
          "CUDA out of memory. Tried to allocate ",
          format_size(alloc_size),
          ". GPU ",
          static_cast<int>(device_id),
          " has a total capacity of ",
          format_size(device_total),
          " of which ",
          format_size(device_free),
          " is free. ",
          proc_info,
          allowed_info,
          "Of the allocated memory ",
          format_size(allocated_bytes + allocated_in_private_pools),
          " is allocated by PyTorch, ",
          private_pool_msg,
          "and ",
          format_size(
              reserved_bytes - allocated_bytes - allocated_in_private_pools),
          " is reserved by PyTorch but unallocated.",
```

每个数字一个口径，报错读法一表看全：

| 报错片段 | 口径 | 解读 |
| --- | --- | --- |
| Tried to allocate | 本次申请（取整后） | 这次要多少 |
| total capacity / is free | 驱动侧总量/剩余 | 卡的物理账 |
| is allocated by PyTorch | allocated | 张量真占的 |
| reserved but unallocated | reserved − allocated | **池里待复用的空闲块** |

最后那个「reserved but unallocated」最值得盯：它大，说明不是
真的没显存，是**碎片或池策略**让空闲块拼不出这次要的连续段。
报错尾部也因此附了 config 建议（`max_split_size`、
`expandable_segments`）——那些开关改的正是第三节的切块与
批发策略。看到 OOM，先看这行数字再动手：它大就调池，它小
才是真不够。

---

## 七、终局时序与速查清单

开头的四行代码，分配器视角的全程：

```mermaid
sequenceDiagram
    participant U as 用户代码
    participant Al as DeviceCachingAllocator
    participant D as 驱动
    U->>Al: randn(4096×4096) 申请 64 MB
    Al->>Al: round_size 64 MB 已对齐
    Al->>Al: get_free_block：无
    Al->>D: cudaMalloc 批发 64 MB 段（也许更大）
    Al-->>U: 切块出租，reserved +64 MB
    U->>U: del x → 块回池（reserved 不变）
    U->>Al: randn 再申请 64 MB
    Al-->>U: 池内 best-fit 命中，秒回
    U->>D: empty_cache → 合并段 cudaFree
    Note over D: 此时 nvidia-smi 才回落
```

| 想看什么 | 去哪 |
| --- | --- |
| 批发政策五行 | `c10/core/AllocatorConfig.h` |
| Block 的全部字段 | `c10/cuda/CUDACachingAllocator.cpp:Block` |
| best-fit 的排序键 | `c10/cuda/CUDACachingAllocator.cpp:BlockComparatorSizeCounterAddress` |
| malloc 主干 | `c10/cuda/CUDACachingAllocator.cpp:malloc` |
| 零售取整 | `c10/cuda/CUDACachingAllocator.cpp:round_size` |
| 批发段大小三档 | `c10/cuda/CUDACachingAllocator.cpp:get_allocation_size` |
| 释放合并的守门规则 | `c10/cuda/CUDACachingAllocator.cpp:try_merge_blocks` |
| 跨流记账 | `c10/cuda/CUDACachingAllocator.cpp:recordStream` |
| 跨流事件的挂法 | `c10/cuda/CUDACachingAllocator.cpp:insert_events` |
| OOM 报错的拼装 | `c10/cuda/CUDACachingAllocator.cpp:OutOfMemoryError` |

这一篇讲的是**显存的账**。块有了、流安了，下一个问题是
**算**：kernel 怎么被投递到流上、多流之间怎么同步、CUDA Graph
为什么能把整个循环压成一次发射——那是本系列后续篇章的内容，
从这张速查清单出发就能接上。

想在 CPU 侧先看同类的「池化复用」思想怎么落地，
[TensorIterator 那篇](../../L2-tensor-dispatch/tensoriterator-alignment/index.md)
讲的对齐与循环是 CPU 侧的账；两侧合起来，「一次运算的内存旅程」
就完整了。
