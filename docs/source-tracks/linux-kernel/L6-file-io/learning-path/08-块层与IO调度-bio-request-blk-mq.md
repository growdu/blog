---
description: "块层把 bio 翻译成 request，blk-mq 用软队列和硬件队列派发请求，elevator 决定下发顺序，NVMe 用 SQE/CQE 和门铃跑完全程。行号基于 v7.4 树。"
---

# 块层与 I/O 调度：bio、request、blk-mq

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：`struct bio` 与 `struct bio_vec` 的内存侧描述、`struct request` 的设备侧描述、`blk_mq_bio_to_request` 的翻译过程、blk-mq 的软队列到硬件队列映射、`blk_mq_run_hw_queue` 到 `queue_rq` 的完整派发链、bio 的拆分与合并策略、`mq-deadline` / `bfq` / `kyber` 三种 in-tree elevator、设备中断到 `bio_endio` 的完成路径、NVMe 的 SQE/CQE 与门铃，以及 sysfs / debugfs / iostat / blktrace 的观测手段，附 GDB 断点表。 | 2026-12-06 |

> 目标：把「一次 `read()` 到底怎么变成硬盘上的物理动作」拆到内核函数和结构体字段这一层。
> 读完你应该能回答：
> `struct bio` 和 `struct request` 到底差在哪？谁决定请求下发给硬件的顺序？
> 为什么你的 SSD 有 8 个硬件队列，内核却让你看到 32 个 CPU 队列？
> 请求完成以后，是哪一行代码把数据交还给页缓存的？
>
> 本文所有行号基于 `/work/cwork/linux`（`v7.4.0-rc3`，即 `v7.4-rc3-149-g666539eecdf4`）。
> 上一章讲了页缓存与回写；这一章往下走一层，看页缓存把脏数据交给块层之后发生的事。

## 8.1 全景：块层在整条链路里的位置

上一章的末尾，`submit_bio` 把一个 bio 交了出去（`block/blk-core.c:submit_bio`）。
从这一行往下，块层要做的事情可以拆成三问：

| 问题 | 谁回答 | 数据结构 |
| --- | --- | --- |
| **我要读写哪几块内存？** | 上半部分（页缓存 / 文件系统） | `struct bio` |
| **我要读写设备的哪几个扇区？** | 块层 | `struct request` |
| **这些请求按什么顺序、什么时候下发？** | blk-mq + elevator + 驱动 | `struct blk_mq_hw_ctx` / `struct request_queue` |

整条链路分三段看：提交（bio 变成 request）、排队与派发（request 交给驱动）、
完成（中断回来把 bio 收掉）。第一段：

```mermaid
flowchart TD
    A["页缓存脏页<br/>fs/buffer.c"] --> B["submit_bio<br/>block/blk-core.c:960"]
    B --> C["__submit_bio<br/>block/blk-core.c:671"]
    C --> D["blk_mq_submit_bio<br/>block/blk-mq.c:3115"]
    D --> E["blk_mq_bio_to_request<br/>block/blk-mq.c:2678"]
    E --> F["blk_mq_insert_request<br/>block/blk-mq.c:2616"]
    F --> G["elevator 排队<br/>block/mq-deadline.c:620"]
    G --> H["blk_mq_run_hw_queue<br/>block/blk-mq.c:2345"]
```

request 进队列之后，排队、派发、一直到敲设备门铃是第二段：

```mermaid
flowchart TD
    H["blk_mq_run_hw_queue<br/>block/blk-mq.c:2345"] --> I["blk_mq_sched_dispatch_requests<br/>block/blk-mq-sched.c:317"]
    I --> J["blk_mq_dispatch_rq_list<br/>block/blk-mq.c:2109"]
    J --> K["q->mq_ops->queue_rq<br/>block/blk-mq.c:2141"]
    K --> L["nvme_queue_rq<br/>drivers/nvme/host/pci.c:1663"]
    L --> M["nvme_write_sq_db 门铃<br/>drivers/nvme/host/pci.c:724"]
    M --> N["nvme_irq<br/>drivers/nvme/host/pci.c:1862"]
    N --> O["nvme_handle_cqe<br/>drivers/nvme/host/pci.c:1789"]
```

第三段是设备做完之后中断回来的完成路径：

```mermaid
flowchart TD
    O["nvme_handle_cqe<br/>drivers/nvme/host/pci.c:1789"] --> P["nvme_complete_rq<br/>drivers/nvme/host/core.c:513"]
    O --> P2["blk_mq_complete_request_remote<br/>block/blk-mq.c:1308"]
    P2 --> P3["BLOCK_SOFTIRQ<br/>block/blk-mq.c:5372"]
    P --> R["blk_mq_end_request<br/>block/blk-mq.c:1165"]
    P3 --> R
    R --> S["blk_update_request<br/>block/blk-mq.c:974"]
    S --> T["bio_endio<br/>block/bio.c:1863"]
```

这三张图连起来看起来是一条直线，其实中间有两条岔路，恰好是本章要讲清楚的地方：

1. **岔路一（拆分与合并）**：一个 bio 的长度可能超过设备单次传输上限（`max_sectors_kb`），
   必须拆成多个 request；反过来，两个挨着的 bio 如果扇区连续，也可以合并成一个 request。
   拆分的入口在 `block/blk-mq.c:blk_mq_submit_bio`，合并的入口在 。
2. **岔路二（是否走调度器）**：`blk_mq_insert_request` 里有个判断
   （`block/blk-mq.c:blk_mq_insert_request`）：`q->elevator` 为空就把请求塞进软件队列，
   否则交给 elevator 排队。
   再往前一步，`blk_mq_submit_bio` 里还有第二个判断（`blk_mq_submit_bio`）
   决定是「先排队再派发」还是「直接硬发」。
   换句话说，**调度器不是必经之路，它是一条可选支线**。

> **注意**：整条链路里「谁把 bio 变成 request」只有一个地方 —— `blk_mq_bio_to_request`
> （`block/blk-mq.c:blk_mq_bio_to_request`）。第 02 章的《整体架构》里给过一张同类的表，
> 但把 `blk_mq_sched_dispatch_requests` 标成了 `block/blk-mq.c:blk_mq_sched_dispatch_requests`；
> 2380 只是 `blk_mq_run_hw_queue` 里的**调用点**，函数定义其实在
> `block/blk-mq-sched.c:blk_mq_sched_dispatch_requests`。本章会把整个派发链拆开讲。

## 8.2 bio：内存侧的 I/O 描述

`struct bio` 定义在 `include/linux/blk_types.h:bio`。它是「一次 I/O 涉及哪些内存」的回答：

```c
// include/linux/blk_types.h:210-250
struct bio {
	struct bio		*bi_next;	/* request queue link */
	struct block_device	*bi_bdev;
	blk_opf_t		bi_opf;		/* bottom bits REQ_OP, top bits
						 * req_flags.
						 */
	unsigned short		bi_flags;	/* BIO_* below */
	unsigned short		bi_ioprio;
	enum rw_hint		bi_write_hint;
	u8			bi_write_stream;
	blk_status_t		bi_status;

	/*
	 * The bvec gap bit indicates the lowest set bit in any address offset
	 * between all bi_io_vecs. This field is initialized only after the bio
	 * is split to the hardware limits (see bio_split_io_at()). The value
	 * may be used to consider DMA optimization when performing that
	 * mapping. The value is compared to a power of two mask where the
	 * result depends on any bit set within the mask, so saving the lowest
	 * bit is sufficient to know if any segment gap collides with the mask.
	 */
	u8			bi_bvec_gap_bit;

	atomic_t		__bi_remaining;

	/* The actual vec list, preserved by bio_reset() */
	union {
		struct bio_vec		*bi_io_vec;
		/* Driver specific dma map, valid IFF REQ_DMABUF is set */
		struct dma_buf_io_map	*bi_dmabuf_map;
	};

	struct bvec_iter	bi_iter;

	union {
		/* for polled bios: */
		blk_qc_t		bi_cookie;
		/* for plugged zoned writes only: */
		unsigned int		__bi_nr_segments;
	};
	bio_end_io_t		*bi_end_io;
```

逐个字段看：

| 字段 | 作用 | 为什么需要它 |
| --- | --- | --- |
| `bi_bdev` | 目标块设备 | 同一个 bio 只能属于一个设备 |
| `bi_opf` | 操作码 + 通用标志 | 低位是 `REQ_OP_READ` / `REQ_OP_WRITE`，高位是 `REQ_*` 标志 |
| `bi_flags` | `BIO_*` 标志 | 比如是否已经 clone、是否在链表中 |
| `bi_write_hint` | `enum rw_hint` | 告诉存储栈「这次写是顺序的还是随机的」 |
| `bi_status` | `blk_status_t` | 错误码在 bio 上就地携带，不用另找地方存 |
| `bi_bvec_gap_bit` | 段间地址空洞的最低位 | 只在 `bio_split_io_at()` 拆到硬件上限之后才有意义 |
| `__bi_remaining` | 原子计数 | 还剩几个 bio 没完成 |
| `bi_io_vec` | 内存段数组 | 真正的「数据在哪」 |
| `bi_iter` | 遍历器 | 当前读到第几段、段内偏移多少 |
| `bi_end_io` | 完成回调 | bio 全部完成后调用上层给的回调 |

内存段本身是 `struct bio_vec`（`include/linux/bvec.h:bio_vec`），只有三个字段：
页指针、页内偏移、长度。bio 之所以用「段数组」而不是一个连续缓冲区，
是因为**用户空间的缓冲区在物理内存上通常是不连续的**。
`struct bio_vec` 的定义：

```c
// include/linux/bvec.h:28-32
struct bio_vec {
	struct page	*bv_page;
	unsigned int	bv_len;
	unsigned int	bv_offset;
};
```

遍历状态单独放在 `struct bvec_iter`（`include/linux/bvec.h:bvec_iter`）里：

```c
// include/linux/bvec.h:92-115
struct bvec_iter {
	/*
	 * Current device address in 512 byte sectors. Only updated by the bio
	 * iter wrappers and not the bvec iterator helpers themselves.
	 */
	sector_t		bi_sector;

	/*
	 * Remaining size in bytes.
	 */
	unsigned int		bi_size;

	/*
	 * Current index into the bvec array. This indexes into `bi_io_vec` when
	 * iterating a bvec array that is part of a `bio`.
	 */
	unsigned int		bi_idx;

	/*
	 * Current offset in the bvec entry pointed to by `bi_idx` or into
	 * a dma-buf map.
	 */
	unsigned int		bi_offset;
} __packed __aligned(4);
```

这里有一个容易被忽略的设计：**遍历器与段数组是分开的**。
`bi_iter.bi_sector` 记的是**设备侧的扇区游标**，而不是内存地址 ——
它跟 `struct bio_vec` 一份数组，是为了让「读」的推进过程不必再回查
每个段的物理地址，DMA 引擎知道往哪搬。

### bio 的生命周期

```mermaid
flowchart LR
    A["bio_init<br/>block/bio.c:217"] --> B["bio_add_page<br/>block/bio.c:1071"]
    B --> C["submit_bio<br/>block/blk-core.c:960"]
    C --> D["bio_endio<br/>block/bio.c:1863"]
    D --> E["bio_put<br/>block/bio.c:862"]
```

- `bio_init`（`block/bio.c:bio_init`）把一个已经分配好的 bio 重置成可用状态；
  从 bioset 里取一个空 bio 用的是 `bio_alloc_bioset`（`block/bio.c:bio_alloc_bioset`）。
- `bio_add_page`（`block/bio.c:bio_add_page`）往段数组里追加一段内存。
- `bio_endio`（`block/bio.c:bio_endio`）是**上半部分和下半部分的交接点**：
  当一个 request 覆盖了 bio 的全部数据，块层就用它把控制权交还给页缓存。

> **提示**：调试 bio 时最有用的是 `bio_bi_end_io` 这类钩子，但更实用的还是 tracepoint。
> `block/bio.c` 里挂的 `trace_bio_submit` / `trace_bio_endio` 能把 bio 的生死串起来，
> 配 `blktrace` 或者直接 `perf trace -e block:block_bio_queue` 都能看。

## 8.3 request：设备侧的 I/O 描述

`struct request` 定义在 `include/linux/blk-mq.h:request`。它回答的是另一个问题：
**设备要读写哪一段扇区**。

```c
// include/linux/blk-mq.h:105-128
struct request {
	struct request_queue *q;
	struct blk_mq_ctx *mq_ctx;
	struct blk_mq_hw_ctx *mq_hctx;

	blk_opf_t cmd_flags;		/* op and common flags */
	req_flags_t rq_flags;

	int tag;
	int internal_tag;

	unsigned int timeout;

	/* the following two fields are internal, NEVER access directly */
	unsigned int __data_len;	/* total data len */
	sector_t __sector;		/* sector cursor */

	struct bio *bio;
	struct bio *biotail;

	union {
		struct list_head queuelist;
		struct request *rq_next;
	};
```

和 bio 对比，差别一目了然：

| 维度 | `struct bio` | `struct request` |
| --- | --- | --- |
| 面向 | 内存 | 设备 |
| 定位方式 | 页 + 偏移 + 长度（`bio_vec` 数组） | 扇区 + 长度 |
| 扇区游标 | `bi_iter.bi_sector` | `__sector`（内部字段） |
| 语义标志 | `bi_opf` | `cmd_flags` + `rq_flags` |
| 错误 | `bi_status` | `rq->status` |
| 数量 | 一个 bio 可对应多个 request | 一个 request 最多带一串 bio（`biotail`） |

内部字段刻意加了 `__` 前缀（`__data_len` / `__sector`），注释写得很直白：
**「以下字段是内部的，永远不要直接访问」**。要读就用 `blk_rq_pos` / `blk_rq_bytes`
这两个 inline（`include/linux/blk-mq.h:request`）。

### 翻译：`blk_mq_bio_to_request`

两边模型的转换点只有一个函数，`block/blk-mq.c:blk_mq_bio_to_request`：

```c
// block/blk-mq.c:2678-2701
static void blk_mq_bio_to_request(struct request *rq, struct bio *bio,
		unsigned int nr_segs)
{
	int err;

	if (bio->bi_opf & REQ_RAHEAD)
		rq->cmd_flags |= REQ_FAILFAST_MASK;

	rq->bio = rq->biotail = bio;
	rq->__sector = bio->bi_iter.bi_sector;
	rq->__data_len = bio->bi_iter.bi_size;
	rq->phys_gap_bit = bio->bi_bvec_gap_bit;

	rq->nr_phys_segments = nr_segs;
	if (bio_integrity(bio))
		rq->nr_integrity_segments = blk_rq_count_integrity_sg(rq->q,
								      bio);

	/* This can't fail, since GFP_NOIO includes __GFP_DIRECT_RECLAIM. */
	err = blk_crypto_rq_bio_prep(rq, bio, GFP_NOIO);
	WARN_ON_ONCE(err);

	blk_account_io_start(rq);
}
```

它做的事情只有一件：**把 bio 的段数组折算成设备层面的「起始扇区 + 长度」**。
`blk_recalc_rq_segments`（`block/blk-merge.c:blk_recalc_rq_segments`）顺便算一下这个 request
需要拆成几个 DMA 段（`rq->nr_segments`）。

翻译之后，request 还会把 bio 挂在自己身上（`rq->bio` / `rq->biotail`），
这样完成的时候才知道要通知哪些 bio。

> **注意**：`nr_segments` 是**设备约束**，不是内存约束。
> 一个 4KB 的 bio，如果落在设备的某个对齐边界上，可能需要 2 个 DMA 段。
> 这就是为什么「读 4KB」在 `iostat` 里可能看到 `r/sect` 是 8 而不是 8 —— 
> 扇区数是设备看到的，跟内存怎么散落无关。

### 两级 tag

请求从「被分配」到「被下发到硬件」之间，要占住一个**标签（tag）**。
这棵树里 tag 分两层，注释写得很清楚：

```c
// include/linux/blk-mq.h:415-435
	 */
	atomic_t		wait_index;

	/**
	 * @tags: Tags owned by the block driver. A tag at this set is only
	 * assigned when a request is dispatched from a hardware queue.
	 */
	struct blk_mq_tags	*tags;
	/**
	 * @sched_tags: Tags owned by I/O scheduler. If there is an I/O
	 * scheduler associated with a request queue, a tag is assigned when
	 * that request is allocated. Else, this member is not used.
	 */
	struct blk_mq_tags	*sched_tags;

	/** @numa_node: NUMA node the storage adapter has been connected to. */
	int			numa_node;
	/** @queue_num: Index of this hardware queue. */
	unsigned int		queue_num;

	/**
```

| 层级 | 字段 | 什么时候分配 | 用途 |
| --- | --- | --- | --- |
| 驱动 tag | `hctx->tags` | **派发时**才分配 | 驱动用来反查「这个 tag 对应哪个 request」 |
| 调度器 tag | `hctx->sched_tags` | **分配 request 时**就分配 | 调度器内部记账，占着就意味着「排队中」 |

tag 的存储是 sbitmap（`struct blk_mq_tags`，`include/linux/blk-mq.h:blk_mq_tags`）：

```c
// include/linux/blk-mq.h:777-795
struct blk_mq_tags {
	unsigned int nr_tags;
	unsigned int nr_reserved_tags;
	unsigned int active_queues;

	struct sbitmap_queue bitmap_tags;
	struct sbitmap_queue breserved_tags;

	struct request **rqs;
	struct request **static_rqs;
	struct list_head page_list;

	/*
	 * used to clear request reference in rqs[] before freeing one
	 * request pool
	 */
	spinlock_t lock;
	struct rcu_head rcu_head;
};
```

拿到 tag 之后用 `blk_mq_tag_to_rq`（`include/linux/blk-mq.h:blk_mq_tag_to_rq`）反查 request。
释放 tag 的地方是 `blk_mq_put_tag`（`block/blk-mq-tag.c:blk_mq_put_tag`）。

> **为什么分两级？** 因为「排队等待」和「已经发给硬件」是两种不同的占用。
> 调度器需要在请求刚被创建时就占住一个位置（否则同时涌进来的请求会撑爆队列），
> 而驱动只有在真正下发时才需要知道 tag。合成一层会导致
> 「队列里排队的请求」也消耗驱动侧的 tag，从而让驱动看到一个虚假的深度。

## 8.4 blk-mq：软件队列与硬件队列

blk-mq 这个名字容易让人误解：它不是「块层的调度器」，而是**块层的队列管理框架**。
它要解决的是「多核机器上，几十个 CPU 怎么共享少数几个硬件队列」。

### 三层对象

| 对象 | 类型 | 数量 | 归属 |
| --- | --- | --- | --- |
| 硬件队列 | `struct blk_mq_hw_ctx`（`include/linux/blk-mq.h:blk_mq_hw_ctx`） | `q->nr_hw_queues` 个 | 驱动，每个对应一个中断向量 / 一对 SQ-CQ |
| 软件队列 | `struct blk_mq_ctx` | 每 CPU 一个（`block/blk-mq.h:blk_mq_ctx`） | 块层，内核态 |
| 标签集 | `struct blk_mq_tag_set`（`include/linux/blk-mq.h:blk_mq_tag_set`） | 每个设备一份（或多份） | 块层 + 驱动共享 |

映射关系存在 `struct blk_mq_queue_map` 里（`include/linux/blk-mq.h:blk_mq_queue_map`）：

```c
// include/linux/blk-mq.h:475-479
struct blk_mq_queue_map {
	unsigned int *mq_map;
	unsigned int nr_queues;
	unsigned int queue_offset;
};
```

`mq_map` 是一张「CPU → 硬件队列号」的表。构建这张表有两个入口：

- `blk_mq_map_hw_queues`（`block/blk-mq-cpumap.c:blk_mq_map_hw_queues`）：**优先听驱动的话**，
  通过 `dev->bus->irq_get_affinity` 拿每个队列的中断亲和性，让 CPU 和硬件队列对齐；
- `blk_mq_map_queues`（`block/blk-mq-cpumap.c:blk_mq_map_queues`）：拿不到亲和性时的兜底 ——
  用 `group_cpus_evenly` 把 CPU **尽量均匀**地摊到各队列上。

```c
// block/blk-mq-cpumap.c:59-74
void blk_mq_map_queues(struct blk_mq_queue_map *qmap)
{
	const struct cpumask *masks;
	unsigned int queue, cpu, nr_masks;

	masks = group_cpus_evenly(qmap->nr_queues, &nr_masks);
	if (!masks) {
		for_each_possible_cpu(cpu)
			qmap->mq_map[cpu] = qmap->queue_offset;
		return;
	}

	for (queue = 0; queue < qmap->nr_queues; queue++) {
		for_each_cpu(cpu, &masks[queue % nr_masks])
			qmap->mq_map[cpu] = qmap->queue_offset + queue;
	}
```

块层自己还要把「每 CPU 的软件队列」挂到「硬件队列」上，这一步在
`blk_mq_map_swqueue`（`block/blk-mq.c:blk_mq_map_swqueue`）：

```c
// block/blk-mq.c:4199-4211
static void blk_mq_map_swqueue(struct request_queue *q)
{
	unsigned int j, hctx_idx;
	unsigned long i;
	struct blk_mq_hw_ctx *hctx;
	struct blk_mq_ctx *ctx;
	struct blk_mq_tag_set *set = q->tag_set;

	queue_for_each_hw_ctx(q, hctx, i) {
		cpumask_clear(hctx->cpumask);
		hctx->nr_ctx = 0;
		hctx->dispatch_from = NULL;
	}

```

关键的三个赋值在后面几行：`ctx->hctxs[j] = hctx` 让软队列记住自己归哪个硬队列；
`hctx->ctxs[hctx->nr_ctx++] = ctx` 让硬队列记住有哪些软队列归它；
`ctx->index_hw[hctx->type] = hctx->nr_ctx` 记录软队列在硬队列里的序号。

### 硬件队列有三种类型

`enum hctx_type`（`include/linux/blk-mq.h:hctx_type`）定义了三类硬件队列：

```c
// include/linux/blk-mq.h:488-494
enum hctx_type {
	HCTX_TYPE_DEFAULT,
	HCTX_TYPE_READ,
	HCTX_TYPE_POLL,

	HCTX_MAX_TYPES,
};
```

| 类型 | 用途 |
| --- | --- |
| `HCTX_TYPE_DEFAULT` | 普通 I/O |
| `HCTX_TYPE_READ` | 只服务读（`read_ahead` 之类） |
| `HCTX_TYPE_POLL` | 轮询式 I/O（`io_poll`） |

对 NVMe 来说，poll 队列**不配中断**，靠 CPU 自己转 CQE 环 —— 这就是
「`/sys/block/nvme0n1/queue/io_poll` 打开之后 CPU 占用飙高但延迟掉下来」的由来。

### 派发链：从软队列到驱动

现在把链条串起来。一次请求要真正下发到硬件，依次经过：

```mermaid
flowchart TD
    A["blk_mq_run_hw_queue<br/>block/blk-mq.c:2345"] --> B["blk_mq_sched_dispatch_requests<br/>block/blk-mq-sched.c:317"]
    B --> C["__blk_mq_sched_dispatch_requests<br/>block/blk-mq-sched.c:268"]
    C --> D["blk_mq_do_dispatch_sched<br/>block/blk-mq-sched.c:176"]
    C --> E["blk_mq_do_dispatch_ctx<br/>block/blk-mq-sched.c:213"]
    D --> F["blk_mq_dispatch_rq_list<br/>block/blk-mq.c:2109"]
    E --> F
    F --> G["q->mq_ops->queue_rq<br/>block/blk-mq.c:2141"]
```

第一步，`blk_mq_run_hw_queue`（`block/blk-mq.c:blk_mq_run_hw_queue`）：

```c
// block/blk-mq.c:2345-2381
void blk_mq_run_hw_queue(struct blk_mq_hw_ctx *hctx, bool async)
{
	bool need_run;

	/*
	 * We can't run the queue inline with interrupts disabled.
	 */
	WARN_ON_ONCE(!async && in_interrupt());

	might_sleep_if(!async && hctx->flags & BLK_MQ_F_BLOCKING);

	need_run = blk_mq_hw_queue_need_run(hctx);
	if (!need_run) {
		unsigned long flags;

		/*
		 * Synchronize with blk_mq_unquiesce_queue(), because we check
		 * if hw queue is quiesced locklessly above, we need the use
		 * ->queue_lock to make sure we see the up-to-date status to
		 * not miss rerunning the hw queue.
		 */
		spin_lock_irqsave(&hctx->queue->queue_lock, flags);
		need_run = blk_mq_hw_queue_need_run(hctx);
		spin_unlock_irqrestore(&hctx->queue->queue_lock, flags);

		if (!need_run)
			return;
	}

	if (async || !cpumask_test_cpu(raw_smp_processor_id(), hctx->cpumask)) {
		blk_mq_delay_run_hw_queue(hctx, 0);
		return;
	}

	blk_mq_run_dispatch_ops(hctx->queue,
				blk_mq_sched_dispatch_requests(hctx));
}
```

它做了三件检查：队列有没有被 quiesce（停掉）、当前 CPU 是不是这个 hctx 的
属主（不是就交给 `blk_mq_delay_run_hw_queue` 排到软中断）、然后才真正派发。
最后一行 `blk_mq_sched_dispatch_requests(hctx)` 就是**第 02 章标错位置的那个调用点**
（`blk-mq.c:blk_mq_run_hw_queue`）。

第二步，调度层。`blk_mq_sched_dispatch_requests`（`blk-mq-sched.c:blk_mq_sched_dispatch_requests`）
是个薄壳，真正的逻辑在 `__blk_mq_sched_dispatch_requests`
（`block/blk-mq-sched.c:__blk_mq_sched_dispatch_requests`）：

```c
// block/blk-mq-sched.c:268-315
static int __blk_mq_sched_dispatch_requests(struct blk_mq_hw_ctx *hctx)
{
	bool need_dispatch = false;
	LIST_HEAD(rq_list);

	/*
	 * If we have previous entries on our dispatch list, grab them first for
	 * more fair dispatch.
	 */
	if (!list_empty_careful(&hctx->dispatch)) {
		spin_lock(&hctx->lock);
		if (!list_empty(&hctx->dispatch))
			list_splice_init(&hctx->dispatch, &rq_list);
		spin_unlock(&hctx->lock);
	}

	/*
	 * Only ask the scheduler for requests, if we didn't have residual
	 * requests from the dispatch list. This is to avoid the case where
	 * we only ever dispatch a fraction of the requests available because
	 * of low device queue depth. Once we pull requests out of the IO
	 * scheduler, we can no longer merge or sort them. So it's best to
	 * leave them there for as long as we can. Mark the hw queue as
	 * needing a restart in that case.
	 *
	 * We want to dispatch from the scheduler if there was nothing
	 * on the dispatch list or we were able to dispatch from the
	 * dispatch list.
	 */
	if (!list_empty(&rq_list)) {
		blk_mq_sched_mark_restart_hctx(hctx);
		if (!blk_mq_dispatch_rq_list(hctx, &rq_list, true))
			return 0;
		need_dispatch = true;
	} else {
		need_dispatch = hctx->dispatch_busy;
	}

	if (hctx->queue->elevator)
		return blk_mq_do_dispatch_sched(hctx);

	/* dequeue request one by one from sw queue if queue is busy */
	if (need_dispatch)
		return blk_mq_do_dispatch_ctx(hctx);
	blk_mq_flush_busy_ctxs(hctx, &rq_list);
	blk_mq_dispatch_rq_list(hctx, &rq_list, true);
	return 0;
}
```

这段代码是整条派发链里**最值得逐行读**的一段，注释写得很坦白：

> 「Only ask the scheduler for requests, if we didn't have residual requests from the dispatch list.
> This is to avoid the case where we only ever dispatch a fraction of the requests available
> because of low device queue depth. Once we pull requests out of the IO scheduler,
> we can no longer merge or sort them.」

翻译成人话：**请求一旦从调度器里取出来，就失去被重新排序的机会了**。
所以先把 `hctx->dispatch` 上残留的请求发完（那是上次没发完的），
只有当它空了，才去调度器里取新的。这样在设备队列深度很浅时，
不会因为「取出来发不完」而白白浪费掉合并/排序的机会。

从这里往下分岔：

| 条件 | 走向 | 函数 |
| --- | --- | --- |
| `hctx->queue->elevator` 非空 | 走**调度器**，让 elevator 挑请求 | `blk_mq_do_dispatch_sched`（`block/blk-mq-sched.c:blk_mq_do_dispatch_sched`） |
| elevator 为空且队列忙 | 直接从**软件队列**取 | `blk_mq_do_dispatch_ctx`（`block/blk-mq-sched.c:blk_mq_do_dispatch_ctx`） |
| 都不满足 | 刷一遍别的 CPU 的软队列 | `blk_mq_flush_busy_ctxs` |

第三步，把请求交给驱动。`blk_mq_dispatch_rq_list`（`block/blk-mq.c:blk_mq_dispatch_rq_list`）：

```c
// block/blk-mq.c:2109-2155
bool blk_mq_dispatch_rq_list(struct blk_mq_hw_ctx *hctx, struct list_head *list,
			     bool get_budget)
{
	enum prep_dispatch prep;
	struct request_queue *q = hctx->queue;
	struct request *rq;
	int queued;
	blk_status_t ret = BLK_STS_OK;
	bool needs_resource = false;

	if (list_empty(list))
		return false;

	/*
	 * Now process all the entries, sending them to the driver.
	 */
	queued = 0;
	do {
		struct blk_mq_queue_data bd;

		rq = list_first_entry(list, struct request, queuelist);

		WARN_ON_ONCE(hctx != rq->mq_hctx);
		prep = blk_mq_prep_dispatch_rq(rq, get_budget);
		if (prep != PREP_DISPATCH_OK)
			break;

		list_del_init(&rq->queuelist);

		bd.rq = rq;
		bd.last = list_empty(list);

		ret = q->mq_ops->queue_rq(hctx, &bd);
		switch (ret) {
		case BLK_STS_OK:
			queued++;
			break;
		case BLK_STS_RESOURCE:
			needs_resource = true;
			fallthrough;
		case BLK_STS_DEV_RESOURCE:
			blk_mq_handle_dev_resource(rq, list);
			goto out;
		default:
			blk_mq_end_request(rq, ret);
		}
	} while (!list_empty(list));
```

核心就一行：`ret = q->mq_ops->queue_rq(hctx, &bd);`（`block/blk-mq.c:blk_mq_dispatch_rq_list`）。
返回值决定后续动作：

| 返回值 | 含义 | 块层的反应 |
| --- | --- | --- |
| `BLK_STS_OK` | 收下了 | 继续取下一个 |
| `BLK_STS_RESOURCE` | 暂时没资源（tag 用完） | 记下 `needs_resource`，把剩下的塞回 `hctx->dispatch` |
| `BLK_STS_DEV_RESOURCE` | 设备满了 | 同上 |
| 其他 | 出错了 | `blk_mq_end_request(rq, ret)` 直接报错结束 |

塞回去的代码在 `block/blk-mq.c:blk_mq_dispatch_rq_list`：

```c
// block/blk-mq.c:2174-2183
		/*
		 * If the caller allocated budgets, free the budgets of the
		 * requests that have not yet been passed to the block driver.
		 */
		if (!get_budget)
			blk_mq_release_budgets(q, list);

		spin_lock(&hctx->lock);
		list_splice_tail_init(list, &hctx->dispatch);
		spin_unlock(&hctx->lock);
```

> **注意**：这一行 `list_splice_tail_init(list, &hctx->dispatch)` 是整个 blk-mq 里
> **唯一一处**「请求从一条队列挪到另一条队列」的地方。也就是说，
> blk-mq 内部只有一条链表 `hctx->dispatch` 用来装「还没发出去的请求」。
> 很多人以为 blk-mq 有「软队列 → 硬队列 → 驱动队列」三级队列，
> 实际上是「软队列 / 调度器队列 → `hctx->dispatch` → 驱动」两级半。

### dispatch_busy：什么时候该停下来

`hctx->dispatch_busy` 是一个 EWMA（指数加权移动平均），
表示「这个硬件队列最近是不是忙不过来」。
维护它的函数是 `blk_mq_update_dispatch_busy`（`block/blk-mq.c:blk_mq_update_dispatch_busy`）：

```c
// block/blk-mq.c:2006-2021
static void blk_mq_update_dispatch_busy(struct blk_mq_hw_ctx *hctx, bool busy)
{
	unsigned int ewma;

	ewma = hctx->dispatch_busy;

	if (!ewma && !busy)
		return;

	ewma *= BLK_MQ_DISPATCH_BUSY_EWMA_WEIGHT - 1;
	if (busy)
		ewma += 1 << BLK_MQ_DISPATCH_BUSY_EWMA_FACTOR;
	ewma /= BLK_MQ_DISPATCH_BUSY_EWMA_WEIGHT;

	hctx->dispatch_busy = ewma;
}
```

这个值在 `blk_mq_submit_bio` 里被用来做决策（`block/blk-mq.c:blk_mq_submit_bio`）：

```c
// block/blk-mq.c:3236-3244
	hctx = rq->mq_hctx;
	if ((rq->rq_flags & RQF_USE_SCHED) ||
	    (hctx->dispatch_busy && (q->nr_hw_queues == 1 || !is_sync))) {
		blk_mq_insert_request(rq, 0);
		blk_mq_run_hw_queue(hctx, true);
	} else {
		blk_mq_run_dispatch_ops(q, blk_mq_try_issue_directly(hctx, rq));
	}
	return;
```

翻译一下这个条件：

- `rq->rq_flags & RQF_USE_SCHED`：这个 request 挂了调度器（走 elevator 队列），必须排队。
- `hctx->dispatch_busy && (q->nr_hw_queues == 1 || !is_sync)`：硬件队列忙，
  而且（只有一个硬件队列，或者这不是同步请求）—— 那就先入队，别硬塞。

否则走 `blk_mq_try_issue_directly`（`block/blk-mq.c:blk_mq_try_issue_directly`），
直接尝试下发，绕过排队。

> **为什么同步读要特殊对待？** 因为同步读就是 `read()` 里等结果的那个请求。
> 排队延迟会直接变成系统调用延迟。异步写（`write()` 走页缓存）多等一会儿无所谓，
> 所以异步请求在设备忙的时候更倾向于排队，而同步请求更倾向于硬发。

## 8.5 拆分、合并与 I/O 调度器

### 拆分：bio 大于设备单次上限

设备的 `struct queue_limits`（`include/linux/blkdev.h:queue_limits`）里有一堆上限，
最要紧的是 `max_sectors` / `max_hw_sectors` / `chunk_sectors`：

```c
// include/linux/blkdev.h:383-402
struct queue_limits {
	blk_features_t		features;
	blk_flags_t		flags;
	unsigned long		seg_boundary_mask;
	unsigned long		virt_boundary_mask;

	unsigned int		max_hw_sectors;
	unsigned int		max_dev_sectors;
	unsigned int		chunk_sectors;
	unsigned int		max_sectors;
	unsigned int		max_user_sectors;
	unsigned int		max_segment_size;
	unsigned int		max_fast_segment_size;
	unsigned int		physical_block_size;
	unsigned int		logical_block_size;
	unsigned int		alignment_offset;
	unsigned int		io_min;
	unsigned int		io_opt;
	unsigned int		max_discard_sectors;
	unsigned int		max_hw_discard_sectors;
```

`chunk_sectors` 是「一次可以合并成一个大请求的最大扇区数」，
`max_sectors` 是「单个 request 的扇区上限」。超了就得拆。

拆分的判断从 `bio_split_io_at`（`block/blk-merge.c:bio_split_io_at`）开始，
它遍历 bio 的段数组（`bio_for_each_bvec`），累加字节数，
一旦超过 `max_bytes` 或者段数超过 `lim->max_segments` 就停。

拆分的入口在 `blk_mq_submit_bio`（`block/blk-mq.c:blk_mq_submit_bio`）：

```c
// block/blk-merge.c:428-458
out:
	*segs = nsegs;
	bio->bi_bvec_gap_bit = ffs(gaps);
	return 0;
split:
	if (bio->bi_opf & REQ_ATOMIC)
		return -EINVAL;

	/*
	 * We can't sanely support splitting for a REQ_NOWAIT bio. End it
	 * with EAGAIN if splitting is required and return an error pointer.
	 */
	if (bio->bi_opf & REQ_NOWAIT)
		return -EAGAIN;

	*segs = nsegs;

	/*
	 * Individual bvecs might not be logical block aligned. Round down the
	 * split size so that each bio is properly block size aligned, even if
	 * we do not use the full hardware limits.
	 *
	 * It is possible to submit a bio that can't be split into a valid io:
	 * there may either be too many discontiguous vectors for the max
	 * segments limit, or contain virtual boundary gaps without having a
	 * valid block sized split. A zero byte result means one of those
	 * conditions occured.
	 */
	bytes = ALIGN_DOWN(bytes, bio_split_alignment(bio, lim));
	if (!bytes)
		return -EINVAL;
```

注意这段代码干的事**不是「把 bio 切成两半」**，而是回答另一个问题：
「在不超过设备限制的前提下，这一趟最多能搬多少字节？」
返回 0 表示不用拆；否则 `bytes` 就是拆分点。

真正动手切的是 `bio_submit_split_bioset`（`block/blk-merge.c:bio_submit_split_bioset`）：

```c
// block/blk-merge.c:120-140
struct bio *bio_submit_split_bioset(struct bio *bio, unsigned int split_sectors,
				    struct bio_set *bs)
{
	struct bio *split = bio_split(bio, split_sectors, GFP_NOIO, bs);

	if (IS_ERR(split)) {
		bio_endio_status(bio, errno_to_blk_status(PTR_ERR(split)));
		return NULL;
	}

	bio_chain(split, bio);
	trace_block_split(split, bio->bi_iter.bi_sector);
	WARN_ON_ONCE(bio_zone_write_plugging(bio));

	if (should_fail_bio(bio))
		bio_io_error(bio);
	else if (!blk_throtl_bio(bio))
		submit_bio_noacct_nocheck(bio, true);

	return split;
}
```

`bio_split` 按扇区切出一个新 bio，`bio_chain` 把它和原 bio 串成
`bi_next` 链，原 bio 带着「剩下的部分」立刻提交，新 bio 留给调用方。
于是拆分后的两个 bio 是**先后提交**的关系，而不是同时躺在队列里 ——
这正是块层能在拆完之后继续合并的原因。

包装层是 `__bio_split_to_limits`（`block/blk.h:__bio_split_to_limits`），
它按操作类型分派到 `bio_split_rw` / `bio_split_discard` /
`bio_split_write_zeroes`，直到 bio 满足所有设备限制：

```c
// block/blk.h:445-467
static inline struct bio *__bio_split_to_limits(struct bio *bio,
		const struct queue_limits *lim, unsigned int *nr_segs)
{
	switch (bio_op(bio)) {
	case REQ_OP_READ:
	case REQ_OP_WRITE:
		if (bio_may_need_split(bio, lim))
			return bio_split_rw(bio, lim, nr_segs);
		*nr_segs = 1;
		return bio;
	case REQ_OP_ZONE_APPEND:
		return bio_split_zone_append(bio, lim, nr_segs);
	case REQ_OP_DISCARD:
	case REQ_OP_SECURE_ERASE:
		return bio_split_discard(bio, lim, nr_segs);
	case REQ_OP_WRITE_ZEROES:
		return bio_split_write_zeroes(bio, lim, nr_segs);
	default:
		/* other operations can't be split */
		*nr_segs = 0;
		return bio;
	}
}
```

拆分之后 `blk_mq_bio_to_request` 才把剩下的 bio 翻译成 request。
注意顺序：**先拆，后翻译**。翻译的时候 bio 已经足够小，
扇区游标可以一次算清楚。

### 合并：两个 bio 拼成一个 request

反过来，页缓存一次刷出很多相邻的脏页时，每个页一个 bio 会导致
设备上出现大量小请求。合并逻辑的入口是 `blk_mq_attempt_bio_merge`
（`block/blk-mq.c:blk_mq_attempt_bio_merge`）：

```c
// block/blk-mq.c:3027-3037
static bool blk_mq_attempt_bio_merge(struct request_queue *q,
				     struct bio *bio, unsigned int nr_segs)
{
	if (!blk_queue_nomerges(q) && bio_mergeable(bio)) {
		if (blk_attempt_plug_merge(q, bio, nr_segs))
			return true;
		if (blk_mq_sched_bio_merge(q, bio, nr_segs))
			return true;
	}
	return false;
}
```

它先问电梯（elevator）愿不愿意合并 —— `blk_mq_sched_bio_merge`
（`block/blk-mq-sched.c:blk_mq_sched_bio_merge`）：

```c
// block/blk-mq-sched.c:335-368
bool blk_mq_sched_bio_merge(struct request_queue *q, struct bio *bio,
		unsigned int nr_segs)
{
	struct elevator_queue *e = q->elevator;
	struct blk_mq_ctx *ctx;
	struct blk_mq_hw_ctx *hctx;
	bool ret = false;
	enum hctx_type type;

	if (e && e->type->ops.bio_merge) {
		ret = e->type->ops.bio_merge(q, bio, nr_segs);
		goto out_put;
	}

	ctx = blk_mq_get_ctx(q);
	hctx = blk_mq_map_queue(bio->bi_opf, ctx);
	type = hctx->type;
	if (list_empty_careful(&ctx->rq_lists[type]))
		goto out_put;

	/* default per sw-queue merge */
	spin_lock(&ctx->lock);
	/*
	 * Reverse check our software queue for entries that we could
	 * potentially merge with. Currently includes a hand-wavy stop
	 * count of 8, to not spend too much time checking for merges.
	 */
	if (blk_bio_list_merge(q, &ctx->rq_lists[type], bio, nr_segs))
		ret = true;

	spin_unlock(&ctx->lock);
out_put:
	return ret;
}
```

如果设备没有电梯（比如 NVMe 的多队列模式下），就走通用的
`blk_attempt_plug_merge`（`block/blk-merge.c:blk_attempt_plug_merge`）：

```c
// block/blk-merge.c:1134-1159
bool blk_attempt_plug_merge(struct request_queue *q, struct bio *bio,
		unsigned int nr_segs)
{
	struct blk_plug *plug = current->plug;
	struct request *rq;

	if (!plug || rq_list_empty(&plug->mq_list))
		return false;

	rq = plug->mq_list.tail;
	if (rq->q == q)
		return blk_attempt_bio_merge(q, rq, bio, nr_segs, false) ==
			BIO_MERGE_OK;
	else if (!plug->multiple_queues)
		return false;

	rq_list_for_each(&plug->mq_list, rq) {
		if (rq->q != q)
			continue;
		if (blk_attempt_bio_merge(q, rq, bio, nr_segs, false) ==
		    BIO_MERGE_OK)
			return true;
		break;
	}
	return false;
}
```

它遍历 plug 队列（`struct blk_plug`，`include/linux/blk_plug.h:blk_plug`），
找最后一个 request，看它的扇区末尾是不是正好接着新 bio 的开头，
而且合并后的长度不超过 `chunk_sectors`。是，就把新 bio 挂到那个 request 上。

> **合并的三个前提**：扇区必须**相邻**、合并后长度不能超 `chunk_sectors`、
> 而且两个请求的**方向必须一致**（读不能跟读合，写不能跟写合）。
> 第三条最容易踩坑：顺序写和随机写混在一起时，合并率会掉得很厉害。
> 这也是 `blk-mq` 里 `blk_attempt_plug_merge` 要检查 `rq_data_dir()` 的原因。

### 三种 in-tree elevator

「电梯」这个概念是 2.6 时代的遗产 —— 那时候每个设备只有一条队列，
内核需要在队列上做排序以模拟磁盘寻道。现在设备自己有队列，
电梯退化成「在 blk-mq 的多队列之上再加一层排序」。

这棵树里 in-tree 的电梯有三个：

| 名称 | 文件 | `.elevator_name` 位置 | 特点 |
| --- | --- | --- | --- |
| `mq-deadline` | `block/mq-deadline.c` | `block/mq-deadline.c:DEADLINE_NEXT_RQ_ATTR` | 默认值，带超时保证：读请求等太久就强制下发 |
| `bfq` | `block/bfq-iosched.c` | `block/bfq-iosched.c:BFQ_ATTR` | 面向桌面/交互，带公平性，牺牲一点吞吐 |
| `kyber` | `block/kyber-iosched.c` | `block/kyber-iosched.c:KYBER_HCTX_DOMAIN_ATTRS` | 面向高延迟网络设备，用令牌桶限深 |

电梯的通用接口是 `struct elevator_mq_ops`（`block/elevator.h:elevator_mq_ops`），
每个电梯实现其中一部分：

| 钩子 | 作用 |
| --- | --- |
| `init_hctx` / `init_sched` | 硬件队列 / 调度器初始化 |
| `insert_requests` | 把 request 插进电梯队列 |
| `dispatch_requests` | 从电梯队列里挑一个 request 出来下发 |
| `elevator_init_fn` | 老式（非 mq）电梯的初始化 |

驱动侧通过 `q->elevator->type->ops.insert_requests(...)` 调用
（`block/blk-mq.c:blk_mq_insert_request`）。

**默认电梯是怎么定的？** 看 `elevator_set_default`（`block/elevator.c:elevator_set_default`）：

```c
// block/elevator.c:729-760
void elevator_set_default(struct request_queue *q)
{
	struct elv_change_ctx ctx = {
		.name = "mq-deadline",
		.no_uevent = true,
	};
	int err;

	/* now we allow to switch elevator */
	blk_queue_flag_clear(QUEUE_FLAG_NO_ELV_SWITCH, q);

	if (q->tag_set->flags & BLK_MQ_F_NO_SCHED_BY_DEFAULT)
		return;

	/*
	 * For single queue devices, default to using mq-deadline. If we
	 * have multiple queues or mq-deadline is not available, default
	 * to "none".
	 */
	ctx.type = elevator_find_get(ctx.name);
	if (!ctx.type)
		return;

	if ((q->nr_hw_queues == 1 ||
			blk_mq_is_shared_tags(q->tag_set->flags))) {
		err = elevator_change(q, &ctx);
		if (err < 0)
			pr_warn("\"%s\" elevator initialization, failed %d, falling back to \"none\"\n",
					ctx.name, err);
	}
	elevator_put(ctx.type);
}
```

关键在于那个条件：

> 只有当 `q->nr_hw_queues == 1` **或者** `blk_mq_is_shared_tags(q->tag_set->flags)` 为真时，
> 才挂上 `mq-deadline`。

也就是说：**多硬件队列 + 独立 tag 的设备，默认是「无电梯」**。
这时请求直接进软件队列，靠 blk-mq 自己派发，顺序完全由到达顺序决定 ——
对 NVMe 来说这正是想要的，因为 NVMe 控制器内部已经能做乱序执行和并行通道了，
内核再排一次序反而添乱。

### `/sys/block/<dev>/queue/` 里的旋钮

块层把大部分可调参数暴露在 sysfs 下。定义在 `block/blk-sysfs.c:QUEUE_LIM_RW_ENTRY` 附近：

```c
// block/blk-sysfs.c:611-627
QUEUE_RW_ENTRY(queue_requests, "nr_requests");
QUEUE_RW_ENTRY(queue_async_depth, "async_depth");
QUEUE_RW_ENTRY(queue_ra, "read_ahead_kb");
QUEUE_LIM_RW_ENTRY(queue_max_sectors, "max_sectors_kb");
QUEUE_LIM_RO_ENTRY(queue_max_hw_sectors, "max_hw_sectors_kb");
QUEUE_LIM_RO_ENTRY(queue_max_segments, "max_segments");
QUEUE_LIM_RO_ENTRY(queue_max_integrity_segments, "max_integrity_segments");
QUEUE_LIM_RO_ENTRY(queue_max_segment_size, "max_segment_size");
QUEUE_LIM_RO_ENTRY(queue_max_write_streams, "max_write_streams");
QUEUE_LIM_RO_ENTRY(queue_write_stream_granularity, "write_stream_granularity");
QUEUE_RW_ENTRY(elv_iosched, "scheduler");

QUEUE_LIM_RO_ENTRY(queue_logical_block_size, "logical_block_size");
QUEUE_LIM_RO_ENTRY(queue_physical_block_size, "physical_block_size");
QUEUE_LIM_RO_ENTRY(queue_chunk_sectors, "chunk_sectors");
QUEUE_LIM_RO_ENTRY(queue_io_min, "minimum_io_size");
QUEUE_LIM_RO_ENTRY(queue_io_opt, "optimal_io_size");
```

常用的几个：

| 文件 | 含义 | 典型用途 |
| --- | --- | --- |
| `nr_requests` | 队列深度（tag 总数） | 调大能提高并发，但占更多内存 |
| `scheduler` | 当前电梯名 | 切 `none` / `mq-deadline` / `bfq` / `kyber` |
| `nomerges` | 合并策略（位掩码） | 关掉合并会明显掉吞吐 |
| `io_poll` | 轮询 I/O | NVMe 上换成轮询，延迟更低但吃 CPU |
| `fua` | 写穿透（Force Unit Access） | 只对支持的设备有意义 |
| `rotational` | 是否机械盘 | 影响默认调度器与合并策略 |
| `iostats` | 是否统计 | 关掉能省一点开销 |
| `max_sectors_kb` | 单次请求最大扇区数 | 读 `/sys/block/<dev>/queue/max_sectors_kb` |
| `hw_sector_size` | 硬件扇区大小 | 只读，看设备真实粒度 |
| `read_ahead_kb` | 预读窗口 | 顺序读吞吐的关键旋钮 |

读写入口是 `queue_requests_show` / `queue_requests_store`
（`block/blk-sysfs.c:gendisk`、`block/blk-sysfs.c:queue_requests_store`）。

> **提示**：`scheduler` 这个文件的**写**接口走的是 `elv_iosched_store`
> （`block/elevator.c:elevator_change`），它会先 `elevator_change`
> 把当前电梯摘掉、再挂新的上去。所以「切调度器」不是改个字段，
> 而是一次真正的换装，中途会 flush 队列。
> 切之前最好先看看 `/sys/block/<dev>/queue/scheduler` 里列出来的候选：
> 括号里是当前生效的那个。

## 8.6 完成路径：中断到 `bio_endio`

请求发下去以后，数据会从设备回来。NVMe 的路径分两段：中断里先把 CQE 变成
`nvme_complete_rq`，再从那里走到 `bio_endio`。

```mermaid
flowchart TD
    A["nvme_irq<br/>drivers/nvme/host/pci.c:1862"] --> B["nvme_poll_cq<br/>drivers/nvme/host/pci.c:1841"]
    B --> C["nvme_handle_cqe<br/>drivers/nvme/host/pci.c:1789"]
    C --> D["nvme_find_rq<br/>drivers/nvme/host/nvme.h:700"]
    D --> E["nvme_complete_rq<br/>drivers/nvme/host/core.c:513"]
```

拿到 `nvme_complete_rq` 之后，本地完成和远程完成两条支线再汇到 `bio_endio`：

```mermaid
flowchart TD
    E["nvme_complete_rq<br/>drivers/nvme/host/core.c:513"]
    E --> F["nvme_complete_rq<br/>drivers/nvme/host/core.c:513"]
    E --> G["blk_mq_complete_request_remote<br/>block/blk-mq.c:1308"]
    G --> K["BLOCK_SOFTIRQ<br/>block/blk-mq.c:5372"]
    F --> H["blk_mq_end_request<br/>block/blk-mq.c:1165"]
    K --> H
    H --> I["blk_update_request<br/>block/blk-mq.c:974"]
    I --> J["blk_complete_request<br/>block/blk-mq.c:905"]
    J --> L["bio_endio<br/>block/bio.c:1863"]
```

### 完成的两个岔路：本地完成，还是延后/远程完成

驱动侧最常用的入口是 `blk_mq_complete_request`（`block/blk-mq.c:blk_mq_complete_request`）：

```c
// block/blk-mq.c:1342-1347
void blk_mq_complete_request(struct request *rq)
{
	if (!blk_mq_complete_request_remote(rq))
		rq->q->mq_ops->complete(rq);
}
EXPORT_SYMBOL(blk_mq_complete_request);

```

它先问一句「这个请求要不要交给别人完成」，问的是
`blk_mq_complete_request_remote`（`block/blk-mq.c:blk_mq_complete_request_remote`）：

```c
// block/blk-mq.c:1308-1332
bool blk_mq_complete_request_remote(struct request *rq)
{
	WRITE_ONCE(rq->state, MQ_RQ_COMPLETE);

	/*
	 * For request which hctx has only one ctx mapping,
	 * or a polled request, always complete locally,
	 * it's pointless to redirect the completion.
	 */
	if ((rq->mq_hctx->nr_ctx == 1 &&
	     rq->mq_ctx->cpu == raw_smp_processor_id()) ||
	     rq->cmd_flags & REQ_POLLED)
		return false;

	if (blk_mq_complete_need_ipi(rq)) {
		blk_mq_complete_send_ipi(rq);
		return true;
	}

	if (rq->q->nr_hw_queues == 1) {
		blk_mq_raise_softirq(rq);
		return true;
	}
	return false;
}
```

判定规则：

| 条件 | 决定 | 为什么 |
| --- | --- | --- |
| hctx 只有一个 ctx，且当前 CPU 就是它 | 本地完成 | 搬来搬去没意义 |
| 是轮询请求（`REQ_POLLED`） | 本地完成 | 轮询的那台 CPU 自己就在等结果 |
| 开了 `QUEUE_FLAG_SAME_COMP`，当前 CPU 与提交者不在同一个 cache 域 | 发 IPI 到提交者的 CPU | 「同核完成」，唤醒等待者时不用跨核 |
| 设备只有一个硬件队列 | 拉起 `BLOCK_SOFTIRQ` 软中断 | 硬中断上下文里不能做 `bio_endio` |

最后一条值得展开。`blk_mq_raise_softirq`（`block/blk-mq.c:blk_mq_raise_softirq`）
把 request 挂进当前 CPU 的 `blk_cpu_done` 链表，然后拉起 `BLOCK_SOFTIRQ`：

```c
// block/blk-mq.c:1297-1306
static void blk_mq_raise_softirq(struct request *rq)
{
	struct llist_head *list;

	preempt_disable();
	list = this_cpu_ptr(&blk_cpu_done);
	if (llist_add(&rq->ipi_list, list))
		raise_softirq(BLOCK_SOFTIRQ);
	preempt_enable();
}
```

软中断的处理函数 `blk_done_softirq`（`block/blk-mq.c:blk_done_softirq`）注册在
`block/blk-mq.c:blk_mq_init`：

```c
// block/blk-mq.c:1245-1259
static __latent_entropy void blk_done_softirq(void)
{
	blk_complete_reqs(this_cpu_ptr(&blk_cpu_done));
}

static int blk_softirq_cpu_dead(unsigned int cpu)
{
	blk_complete_reqs(&per_cpu(blk_cpu_done, cpu));
	return 0;
}

static void __blk_mq_complete_request_remote(void *data)
{
	__raise_softirq_irqoff(BLOCK_SOFTIRQ);
}

```

> **为什么不能在硬中断上下文里完成？** `bio_endio` 要唤醒等待的进程。
> 在硬中断上下文里唤醒，等于让一个刚被中断的进程立刻抢占 CPU ——
> 不仅慢，还会把中断延迟放大到不可控。延后到软中断，
> 至少中断处理本身是短的。
>
> **提示**：`blk_mq_complete_request_remote` 返回 `true` 的含义是
> 「这个 request 已经交给块层了，你别再碰它」。
> NVMe 就是这么做的：`nvme_try_complete_req`（`drivers/nvme/host/nvme.h:nvme_try_complete_req`）
> 直接返回 `blk_mq_complete_request_remote(req)` 的结果，
> `nvme_handle_cqe` 里只有它返回 `false` 时才自己把请求完成掉。
> 如果在这里返回 `true` 又顺手调一次 `blk_mq_end_request`，
> 这个 request 就会被完成两次 —— 是很难查的一类 bug。

### 部分完成：`blk_update_request`

`blk_mq_end_request`（`block/blk-mq.c:blk_mq_end_request`）：

```c
// block/blk-mq.c:1139-1171
static inline void __blk_mq_end_request_acct(struct request *rq, u64 now)
{
	if (rq->rq_flags & RQF_STATS)
		blk_stat_add(rq, now);

	blk_mq_sched_completed_request(rq, now);
	blk_account_io_done(rq, now);
}

inline void __blk_mq_end_request(struct request *rq, blk_status_t error)
{
	if (blk_mq_need_time_stamp(rq))
		__blk_mq_end_request_acct(rq, blk_time_get_ns());

	blk_mq_finish_request(rq);

	if (rq->end_io) {
		rq_qos_done(rq->q, rq);
		if (rq->end_io(rq, error, NULL) == RQ_END_IO_FREE)
			blk_mq_free_request(rq);
	} else {
		blk_mq_free_request(rq);
	}
}
EXPORT_SYMBOL(__blk_mq_end_request);

void blk_mq_end_request(struct request *rq, blk_status_t error)
{
	if (blk_update_request(rq, error, blk_rq_bytes(rq)))
		BUG();
	__blk_mq_end_request(rq, error);
}
EXPORT_SYMBOL(blk_mq_end_request);
```

它先调 `blk_update_request`（`block/blk-mq.c:blk_update_request`）——
这个函数处理的是**部分完成**：设备可能只搬完了一部分数据就报错，
这时 request 里还剩数据没搬完，要保留 request 继续用。

全部完成时走 `blk_complete_request`（`block/blk-mq.c:blk_complete_request`）：

```c
// block/blk-mq.c:905-950
static void blk_complete_request(struct request *req)
{
	const bool is_flush = (req->rq_flags & RQF_FLUSH_SEQ) != 0;
	int total_bytes = blk_rq_bytes(req);
	struct bio *bio = req->bio;

	trace_block_rq_complete(req, BLK_STS_OK, total_bytes);

	if (!bio)
		return;

	if (blk_integrity_rq(req) && req_op(req) == REQ_OP_READ)
		blk_integrity_complete(req, total_bytes);

	/*
	 * Upper layers may call blk_crypto_evict_key() anytime after the last
	 * bio_endio().  Therefore, the keyslot must be released before that.
	 */
	blk_crypto_rq_put_keyslot(req);

	blk_account_io_completion(req, total_bytes);

	do {
		struct bio *next = bio->bi_next;

		/* Completion has already been traced */
		bio_clear_flag(bio, BIO_TRACE_COMPLETION);

		if (blk_req_bio_is_zone_append(req, bio))
			blk_zone_append_update_request_bio(req, bio);

		if (!is_flush)
			bio_endio(bio);
		bio = next;
	} while (bio);

	/*
	 * Reset counters so that the request stacking driver
	 * can find how many bytes remain in the request
	 * later.
	 */
	if (!req->end_io) {
		req->bio = NULL;
		req->__data_len = 0;
	}
}
```

它遍历 request 上的整条 bio 链，逐个 `bio_endio`。
最后一句 `bio = next;` 里的 `next` 是 `bio->bi_next` ——
**这就是 bio 链的遍历点**。一个 request 可能带着好几个 bio
（合并进来的），完成时要把它们一个一个交还给上层。

## 8.7 NVMe 实例：从 request 到 SQE

这一节把上面抽象的流程落到一个具体驱动上。NVMe 的命令结构在这棵树里叫
`struct nvme_command`（`include/linux/nvme.h:nvme_command`），
完成结构叫 `struct nvme_completion`（`include/linux/nvme.h:nvme_completion`）。

### 队列是怎么建起来的

```mermaid
flowchart TD
    A["nvme_alloc_io_tag_set<br/>drivers/nvme/host/core.c:5090"] --> B["nvme_pci_map_queues<br/>drivers/nvme/host/pci.c:692"]
    B --> C["nvme_alloc_queue<br/>drivers/nvme/host/pci.c:2368"]
    C --> D["nvme_create_queue<br/>drivers/nvme/host/pci.c:2456"]
    D --> E["queue_request_irq<br/>drivers/nvme/host/pci.c:2403"]
    E --> F["nvme_setup_irqs<br/>drivers/nvme/host/pci.c:3130"]
```

`nvme_alloc_io_tag_set`（`drivers/nvme/host/core.c:nvme_alloc_io_tag_set`）决定队列深度：

```c
// drivers/nvme/host/core.c:5090-5116
int nvme_alloc_io_tag_set(struct nvme_ctrl *ctrl, struct blk_mq_tag_set *set,
		const struct blk_mq_ops *ops, unsigned int nr_maps,
		unsigned int cmd_size)
{
	int ret;

	memset(set, 0, sizeof(*set));
	set->ops = ops;
	set->queue_depth = min_t(unsigned, ctrl->sqsize, BLK_MQ_MAX_DEPTH - 1);
	/*
	 * Some Apple controllers requires tags to be unique across admin and
	 * the (only) I/O queue, so reserve the first 32 tags of the I/O queue.
	 */
	if (ctrl->quirks & NVME_QUIRK_SHARED_TAGS)
		set->reserved_tags = NVME_AQ_DEPTH;
	else if (ctrl->ops->flags & NVME_F_FABRICS)
		/* Reserved for fabric connect */
		set->reserved_tags = 1;
	set->numa_node = ctrl->numa_node;
	if (ctrl->ops->flags & NVME_F_BLOCKING)
		set->flags |= BLK_MQ_F_BLOCKING;
	set->cmd_size = cmd_size;
	set->driver_data = ctrl;
	set->nr_hw_queues = ctrl->queue_count - 1;
	set->timeout = NVME_IO_TIMEOUT;
	set->nr_maps = nr_maps;
	ret = blk_mq_alloc_tag_set(set);
```

`set->queue_depth = min_t(unsigned, ctrl->sqsize, BLK_MQ_MAX_DEPTH - 1);`
（`drivers/nvme/host/core.c:nvme_alloc_io_tag_set`）—— SQ 大小与内核上限取小。
`BLK_MQ_MAX_DEPTH` 是 10240（`include/linux/blk-mq.h`）。

`nvme_pci_map_queues`（`drivers/nvme/host/pci.c:nvme_pci_map_queues`）决定「几条硬件队列、每条映射到哪些 CPU」：

```c
// drivers/nvme/host/pci.c:692-719
static void nvme_pci_map_queues(struct blk_mq_tag_set *set)
{
	struct nvme_dev *dev = to_nvme_dev(set->driver_data);
	int i, qoff, offset;

	offset = queue_irq_offset(dev);
	for (i = 0, qoff = 0; i < set->nr_maps; i++) {
		struct blk_mq_queue_map *map = &set->map[i];

		map->nr_queues = dev->io_queues[i];
		if (!map->nr_queues) {
			BUG_ON(i == HCTX_TYPE_DEFAULT);
			continue;
		}

		/*
		 * The poll queue(s) doesn't have an IRQ (and hence IRQ
		 * affinity), so use the regular blk-mq cpu mapping
		 */
		map->queue_offset = qoff;
		if (i != HCTX_TYPE_POLL && offset)
			blk_mq_map_hw_queues(map, dev->dev, offset);
		else
			blk_mq_map_queues(map);
		qoff += map->nr_queues;
		offset += map->nr_queues;
	}
}
```

建队列时会给每条 I/O 队列配中断，`queue_request_irq`（`drivers/nvme/host/pci.c:queue_request_irq`）
负责向 PCI 层申请中断向量。

### 提交一个请求

请求进入驱动后的第一站是 `nvme_queue_rq`（`drivers/nvme/host/pci.c:nvme_queue_rq`）：

```c
// drivers/nvme/host/pci.c:1663-1690
static blk_status_t nvme_queue_rq(struct blk_mq_hw_ctx *hctx,
			 const struct blk_mq_queue_data *bd)
{
	struct nvme_queue *nvmeq = hctx->driver_data;
	struct nvme_dev *dev = nvmeq->dev;
	struct request *req = bd->rq;
	struct nvme_iod *iod = blk_mq_rq_to_pdu(req);
	blk_status_t ret;

	/*
	 * We should not need to do this, but we're still using this to
	 * ensure we can drain requests on a dying queue.
	 */
	if (unlikely(!test_bit(NVMEQ_ENABLED, &nvmeq->flags)))
		return BLK_STS_IOERR;

	if (unlikely(!nvme_check_ready(&dev->ctrl, req, true)))
		return nvme_fail_nonready_command(&dev->ctrl, req);

	ret = nvme_prep_rq(req);
	if (unlikely(ret))
		return ret;
	spin_lock(&nvmeq->sq_lock);
	nvme_sq_copy_cmd(nvmeq, &iod->cmd);
	nvme_write_sq_db(nvmeq, bd->last);
	spin_unlock(&nvmeq->sq_lock);
	return BLK_STS_OK;
}
```

三步走：

1. `nvme_prep_rq`（`drivers/nvme/host/pci.c:nvme_prep_rq`）—— 填命令、映射数据段：

```c
// drivers/nvme/host/pci.c:1626-1660
static blk_status_t nvme_prep_rq(struct request *req)
{
	struct nvme_iod *iod = blk_mq_rq_to_pdu(req);
	blk_status_t ret;

	iod->flags = 0;
	iod->nr_descriptors = 0;
	iod->total_len = 0;
	iod->meta_total_len = 0;
	iod->nr_dma_vecs = 0;

	ret = nvme_setup_cmd(req->q->queuedata, req);
	if (ret)
		return ret;

	if (blk_rq_nr_phys_segments(req)) {
		ret = nvme_map_data(req);
		if (ret)
			goto out_free_cmd;
	}

	if (blk_integrity_rq(req)) {
		ret = nvme_map_metadata(req);
		if (ret)
			goto out_unmap_data;
	}

	nvme_start_request(req);
	return BLK_STS_OK;
out_unmap_data:
	if (blk_rq_nr_phys_segments(req))
		nvme_unmap_data(req);
out_free_cmd:
	nvme_cleanup_cmd(req);
	return ret;
```

   里面 `nvme_setup_cmd`（`drivers/nvme/host/core.c:nvme_setup_cmd`）决定读写命令的具体字段，
   `nvme_setup_rw`（`drivers/nvme/host/core.c:nvme_setup_rw`）填 LBA 和长度：

```c
// drivers/nvme/host/core.c:1016-1058
static inline blk_status_t nvme_setup_rw(struct nvme_ns *ns,
		struct request *req, struct nvme_command *cmnd,
		enum nvme_opcode op)
{
	u16 control = 0;
	u32 dsmgmt = 0;

	if (req->cmd_flags & REQ_FUA)
		control |= NVME_RW_FUA;
	if (req->cmd_flags & (REQ_FAILFAST_DEV | REQ_RAHEAD))
		control |= NVME_RW_LR;

	if (req->cmd_flags & REQ_RAHEAD)
		dsmgmt |= NVME_RW_DSM_FREQ_PREFETCH;

	if (op == nvme_cmd_write && ns->head->nr_plids) {
		u16 write_stream = req->bio->bi_write_stream;

		if (WARN_ON_ONCE(write_stream > ns->head->nr_plids))
			return BLK_STS_INVAL;

		if (write_stream) {
			dsmgmt |= ns->head->plids[write_stream - 1] << 16;
			control |= NVME_RW_DTYPE_DPLCMT;
		}
	}

	if (req->cmd_flags & REQ_ATOMIC && !nvme_valid_atomic_write(req))
		return BLK_STS_INVAL;

	cmnd->rw.opcode = op;
	cmnd->rw.flags = 0;
	cmnd->rw.nsid = cpu_to_le32(ns->head->ns_id);
	cmnd->rw.cdw2 = 0;
	cmnd->rw.cdw3 = 0;
	cmnd->rw.metadata = 0;
	cmnd->rw.slba =
		cpu_to_le64(nvme_sect_to_lba(ns->head, blk_rq_pos(req)));
	cmnd->rw.length =
		cpu_to_le16((blk_rq_bytes(req) >> ns->head->lba_shift) - 1);
	cmnd->rw.reftag = 0;
	cmnd->rw.lbat = 0;
	cmnd->rw.lbatm = 0;
```

   `nvme_map_data`（`drivers/nvme/host/pci.c:nvme_map_data`）则负责把内存段翻译成
   PRP（Page Reference Pointer）或 SGL（Scatter Gather List）。

2. `nvme_sq_copy_cmd`（`drivers/nvme/host/pci.c:nvme_sq_copy_cmd`）—— 把 `struct nvme_command`
   写进提交队列的 CQ 里。

3. `nvme_write_sq_db`（`drivers/nvme/host/pci.c:nvme_write_sq_db`）—— **敲门铃**：

```c
// drivers/nvme/host/pci.c:724-740
static inline void nvme_write_sq_db(struct nvme_queue *nvmeq, bool write_sq)
	__must_hold(&nvmeq->sq_lock)
{
	if (!write_sq) {
		u16 next_tail = nvmeq->sq_tail + 1;

		if (next_tail == nvmeq->q_depth)
			next_tail = 0;
		if (next_tail != nvmeq->last_sq_tail)
			return;
	}

	if (nvme_dbbuf_update_and_check_event(nvmeq->sq_tail,
			nvmeq->dbbuf_sq_db, nvmeq->dbbuf_sq_ei))
		writel(nvmeq->sq_tail, nvmeq->q_db);
	nvmeq->last_sq_tail = nvmeq->sq_tail;
}
```

门铃（doorbell）是控制器寄存器里的一个「我准备了多少条命令」的计数器。
设备一直在轮询这个寄存器；只有当门铃值变了，它才知道软件队列里有新东西。
**没有门铃，NVMe 控制器就不知道该去读 SQ**，延迟会差出两个数量级。

> **提示**：NVMe 有一个「doorbell 写缓冲」（`q->dbbuf`）机制，
> 目的是合并多次门铃写。`nvme_dbbuf_update_and_check_event` 就是它的一部分
> （见 `drivers/nvme/host/pci.c:nvme_ring_cq_doorbell` 的 `nvme_ring_cq_doorbell`）。
> 排查「NVMe 性能上不去」时，`/sys/kernel/debug/block/nvme0n1/` 下的
> `nvme` 子目录能看出门铃写被合并了多少次。

### 完成一个请求

设备把结果写进完成队列（CQ），然后拉中断。`nvme_irq`（`drivers/nvme/host/pci.c:nvme_irq`）：

```c
// drivers/nvme/host/pci.c:1862-1873
static irqreturn_t nvme_irq(int irq, void *data)
{
	struct nvme_queue *nvmeq = data;
	DEFINE_IO_COMP_BATCH(iob);

	if (nvme_poll_cq(nvmeq, &iob)) {
		if (!rq_list_empty(&iob.req_list))
			nvme_pci_complete_batch(&iob);
		return IRQ_HANDLED;
	}
	return IRQ_NONE;
}
```

`nvme_poll_cq`（`drivers/nvme/host/pci.c:nvme_poll_cq`）循环取 CQE，
`nvme_handle_cqe`（`drivers/nvme/host/pci.c:nvme_handle_cqe`）：

```c
// drivers/nvme/host/pci.c:1789-1822
static inline void nvme_handle_cqe(struct nvme_queue *nvmeq,
				   struct io_comp_batch *iob, u16 idx)
{
	struct nvme_completion *cqe = &nvmeq->cqes[idx];
	__u16 command_id = READ_ONCE(cqe->command_id);
	struct request *req;

	/*
	 * AEN requests are special as they don't time out and can
	 * survive any kind of queue freeze and often don't respond to
	 * aborts.  We don't even bother to allocate a struct request
	 * for them but rather special case them here.
	 */
	if (unlikely(nvme_is_aen_req(nvmeq->qid, command_id))) {
		nvme_complete_async_event(&nvmeq->dev->ctrl,
				cqe->status, &cqe->result);
		return;
	}

	req = nvme_find_rq(nvme_queue_tagset(nvmeq), command_id);
	if (unlikely(!req)) {
		dev_warn_ratelimited(nvmeq->dev->ctrl.device,
				     "invalid id %d completed on queue %d\n",
				     command_id, le16_to_cpu(cqe->sq_id));
		return;
	}

	/*
	 * Tracing only; annotate a lockless snapshot of nvmeq->sq_tail using
	 * data_race(). This would also help suppress context analysis warning
	 * while accessing nvmeq->sq_tail without acquiring ->sq_lock.
	 */
	trace_nvme_sq(req, cqe->sq_head, data_race(nvmeq->sq_tail));
	if (!nvme_try_complete_req(req, cqe->status, cqe->result) &&
```

用 `command_id` 反查 request —— `nvme_find_rq`（`drivers/nvme/host/nvme.h:nvme_find_rq`）
在 tag 数组里查。查到之后调 `nvme_complete_rq`（`drivers/nvme/host/core.c:nvme_complete_rq`）：

```c
// drivers/nvme/host/core.c:474-511
static void __nvme_complete_rq(struct request *req)
{
	struct nvme_ctrl *ctrl = nvme_req(req)->ctrl;

	nvme_cleanup_cmd(req);

	/*
	 * Completions of long-running commands should not be able to
	 * defer sending of periodic keep alives, since the controller
	 * may have completed processing such commands a long time ago
	 * (arbitrarily close to command submission time).
	 * req->deadline - req->timeout is the command submission time
	 * in jiffies.
	 */
	if (ctrl->kas &&
	    req->deadline - req->timeout >= ctrl->ka_last_check_time)
		ctrl->comp_seen = true;

	switch (nvme_decide_disposition(req)) {
	case COMPLETE:
		nvme_end_req(req);
		return;
	case RETRY:
		nvme_retry_req(req);
		return;
	case FAILOVER:
		nvme_failover_req(req);
		return;
	case AUTHENTICATE:
#ifdef CONFIG_NVME_HOST_AUTH
		queue_work(nvme_wq, &ctrl->dhchap_auth_work);
		nvme_retry_req(req);
#else
		nvme_end_req(req);
#endif
		return;
	}
}
```

往下是 `nvme_complete_rq`（`drivers/nvme/host/core.c:nvme_complete_rq`）→
`__nvme_complete_rq`（同文件）→
`nvme_end_req`（`drivers/nvme/host/core.c:nvme_end_req`）→
`blk_mq_end_request`，回到 8.6 那条完成路径。

注意这条路径**不经过** `blk_mq_complete_request`：
NVMe 在处理 CQE 时已经自己判断过要不要远程完成
（就是刚才那个 `nvme_try_complete_req`），
所以它直接调 `blk_mq_end_request` 把活干完。

> **注意**：CQE 的读取顺序有个坑。`nvme_cqe_pending`（`drivers/nvme/host/pci.c:nvme_cqe_pending`）
> **先只读 phase 位**判断这一格有没有新完成项，确认有了才读其余字段 ——
> 否则会读到设备正在写的半成品。注释写得很明确：
> 「We read the CQE phase first to check if the rest of the entry is valid」。
> 这也是 NVMe 里 phase 位（`cq_phase`）存在的意义：它用一位实现了
> 「生产者-消费者」的区分。

### NVMe 与 blk-mq 的对接表

| blk-mq 概念 | NVMe 里的对应物 |
| --- | --- |
| 硬件队列 `hctx` | 一对 SQ / CQ（`struct nvme_queue`） |
| `hctx->tags` | NVMe 的 `tagset.tags[qid-1]` |
| `queue_rq` 回调 | `nvme_queue_rq`（`drivers/nvme/host/pci.c:nvme_queue_rq`） |
| `complete` 回调 | `nvme_pci_complete_rq`（`drivers/nvme/host/pci.c:nvme_pci_complete_rq`） |
| 「下发请求」 | 写 SQ + 敲 SQ 门铃 |
| 「请求完成」 | 读 CQE |
| 中断 | `nvme_irq` / `nvme_irq_check`（轮询模式下没有） |

## 8.8 观测与动手

### `/sys/block/<dev>/stat`

设备统计在 `block/genhd.c:part_stat_show`：

```c
// block/genhd.c:1066-1108
ssize_t part_stat_show(struct device *dev,
		       struct device_attribute *attr, char *buf)
{
	struct block_device *bdev = dev_to_bdev(dev);
	struct disk_stats stat;
	unsigned int inflight;

	inflight = bdev_count_inflight(bdev);
	if (inflight) {
		part_stat_lock();
		update_io_ticks(bdev, jiffies, true);
		part_stat_unlock();
	}
	part_stat_read_all(bdev, &stat);
	return sysfs_emit(buf,
		"%8lu %8lu %8llu %8u "
		"%8lu %8lu %8llu %8u "
		"%8u %8u %8u "
		"%8lu %8lu %8llu %8u "
		"%8lu %8u"
		"\n",
		stat.ios[STAT_READ],
		stat.merges[STAT_READ],
		(unsigned long long)stat.sectors[STAT_READ],
		(unsigned int)div_u64(stat.nsecs[STAT_READ], NSEC_PER_MSEC),
		stat.ios[STAT_WRITE],
		stat.merges[STAT_WRITE],
		(unsigned long long)stat.sectors[STAT_WRITE],
		(unsigned int)div_u64(stat.nsecs[STAT_WRITE], NSEC_PER_MSEC),
		inflight,
		jiffies_to_msecs(stat.io_ticks),
		(unsigned int)div_u64(stat.nsecs[STAT_READ] +
				      stat.nsecs[STAT_WRITE] +
				      stat.nsecs[STAT_DISCARD] +
				      stat.nsecs[STAT_FLUSH],
						NSEC_PER_MSEC),
		stat.ios[STAT_DISCARD],
		stat.merges[STAT_DISCARD],
		(unsigned long long)stat.sectors[STAT_DISCARD],
		(unsigned int)div_u64(stat.nsecs[STAT_DISCARD], NSEC_PER_MSEC),
		stat.ios[STAT_FLUSH],
		(unsigned int)div_u64(stat.nsecs[STAT_FLUSH], NSEC_PER_MSEC));
}
```

一共有 17 个字段，从左到右是：

| # | 字段 | 含义 |
| --- | --- | --- |
| 1 | read I/Os | 完成的读次数 |
| 2 | read merges | 读合并次数 |
| 3 | read sectors | 读的扇区数（×512） |
| 4 | read ticks | 读占用时间（ms） |
| 5 | write I/Os | 完成的写次数 |
| 6 | write merges | 写合并次数 |
| 7 | write sectors | 写的扇区数 |
| 8 | write ticks | 写占用时间（ms） |
| 9 | in_flight | 在途请求数 |
| 10 | io_ticks | 设备有请求的时间（ms） |
| 11 | time_in_queue | 请求在队列里等待的总时间（ms） |
| 12 | discards | 丢弃操作次数 |
| 13 | discard merges | 丢弃合并次数 |
| 14 | discard sectors | 丢弃的扇区数 |
| 15 | discard ticks | 丢弃占用时间（ms） |
| 16 | flush I/Os | flush 次数 |
| 17 | flush ticks | flush 占用时间（ms） |

关键算法：**平均排队延迟 = 字段 11 ÷ 字段 1**。
`time_in_queue` 除以读次数，就是每个读请求平均等了多久。

### blk-mq 的 debugfs

blk-mq 自己的调试信息在 `/sys/kernel/debug/block/<disk_name>/` 下
（debugfs 根在 `block/blk-core.c:blk_dev_init` 创建，每个磁盘的目录在
`block/blk-sysfs.c:blk_register_queue`）：

```c
// block/blk-mq-debugfs.c:601-622
static const struct blk_mq_debugfs_attr blk_mq_debugfs_hctx_attrs[] = {
	{"state", 0400, hctx_state_show},
	{"flags", 0400, hctx_flags_show},
	{"dispatch", 0400, .seq_ops = &hctx_dispatch_seq_ops},
	{"busy", 0400, hctx_busy_show},
	{"ctx_map", 0400, hctx_ctx_map_show},
	{"tags", 0400, hctx_tags_show},
	{"tags_bitmap", 0400, hctx_tags_bitmap_show},
	{"sched_tags", 0400, hctx_sched_tags_show},
	{"sched_tags_bitmap", 0400, hctx_sched_tags_bitmap_show},
	{"active", 0400, hctx_active_show},
	{"dispatch_busy", 0400, hctx_dispatch_busy_show},
	{"type", 0400, hctx_type_show},
	{},
};

static const struct blk_mq_debugfs_attr blk_mq_debugfs_ctx_attrs[] = {
	{"default_rq_list", 0400, .seq_ops = &ctx_default_rq_list_seq_ops},
	{"read_rq_list", 0400, .seq_ops = &ctx_read_rq_list_seq_ops},
	{"poll_rq_list", 0400, .seq_ops = &ctx_poll_rq_list_seq_ops},
	{},
};
```

目录结构：

| 路径 | 内容 |
| --- | --- |
| `/sys/kernel/debug/block/nvme0n1/hctx0/` | 单个硬件队列的统计 |
| `/sys/kernel/debug/block/nvme0n1/hctx0/cpu3/` | 挂在该 hctx 上的某个 CPU 软队列 |
| `/sys/kernel/debug/block/nvme0n1/sched/` | 调度器内部状态 |

硬件队列目录下最常看的几个：

这些文件在 `block/blk-mq-debugfs.c:blk_mq_debugfs_hctx_attrs` 一带注册：

| 文件 | 看什么 |
| --- | --- |
| `state` | hctx 的状态（在线 / quiesce 中） |
| `flags` | hctx 的标志位 |
| `dispatch` | `hctx->dispatch` 链表里的请求（seq_ops，可以 `cat` 出来） |
| `busy` | 当前占用数 |
| `ctx_map` | CPU 到 hctx 的映射表 |
| `tags` | 驱动侧 tag 的分配状态 |
| `tags_bitmap` | 驱动侧 tag 的位图 |
| `sched_tags` | 调度器侧 tag 的分配状态 |
| `sched_tags_bitmap` | 调度器侧 tag 的位图 |
| `active` | 活跃请求数 |
| `dispatch_busy` | 这个 hctx 忙不忙（就是 8.4 里那个 EWMA） |
| `type` | hctx 类型（default / read / poll） |

### iostat 与 blktrace

```text
$ iostat -x -d nvme0n1 1
Device  r/s     w/s     rkB/s    wkB/s   aqu-sz   r_await   w_await
nvme0n1 12.00   8.00    3072.0   4096.0   0.85     1.20      2.40
```

`aqu-sz` 是平均队列深度，`r_await` / `w_await` 是平均请求延迟（毫秒）。
`aqu-sz` 持续接近 1 说明设备一直在满负荷。

`blktrace` 能看到每一次请求的完整生命周期：

```text
$ blktrace -d -o /tmp/trace.dat /dev/nvme0n1
$ blkparse /tmp/trace.dat | head -20
```

输出里的 `Q` 是入队、`C` 是完成、中间是 `D`（dispatch）。
`Q` 到 `C` 的时间差就是**端到端延迟**，`D` 到 `C` 是**设备侧延迟**，
`Q` 到 `D` 是**块层内部延迟**（排队 + 调度）。这三个数拆开，
就能判断慢在磁盘还是在块层。

### GDB 断点

| 断点 | 位置 | 看什么 |
| --- | --- | --- |
| `submit_bio` | `block/blk-core.c:submit_bio` | bio 从哪来、`bi_opf` 是什么 |
| `__bio_split_to_limits` | `block/blk.h:bio_may_need_split` | bio 为什么要拆、拆成几段 |
| `blk_mq_bio_to_request` | `block/blk-mq.c:blk_mq_bio_to_request` | 翻译出来的 `rq->sector` / `nr_bytes` |
| `blk_mq_insert_request` | `block/blk-mq.c:blk_mq_insert_request` | 有没有电梯、进了哪条队列 |
| `blk_mq_run_hw_queue` | `block/blk-mq.c:blk_mq_run_hw_queue` | 哪个 hctx 在派发 |
| `blk_mq_dispatch_rq_list` | `block/blk-mq.c:blk_mq_dispatch_rq_list` | 派了几个、驱动返回了什么 |
| `blk_mq_prep_dispatch_rq` | `block/blk-mq.c:blk_mq_prep_dispatch_rq` | tag 够不够、预算够不够 |
| `nvme_queue_rq` | `drivers/nvme/host/pci.c:nvme_queue_rq` | SQE 长什么样 |
| `nvme_handle_cqe` | `drivers/nvme/host/pci.c:nvme_handle_cqe` | CQE 的状态码 |
| `blk_update_request` | `block/blk-mq.c:blk_update_request` | 完成了几字节、还剩多少 |
| `bio_endio` | `block/bio.c:bio_endio` | 数据交还给上层了 |

```gdb
(gdb) break submit_bio
(gdb) commands
> silent
> printf "bio=%p opf=0x%x sectors=%llu\n", bio, bio->bi_opf, (unsigned long long)bio->bi_iter.bi_size >> 9
> continue
> end
```

> **提示**：`blk_mq_prep_dispatch_rq`（`block/blk-mq.c:blk_mq_prep_dispatch_rq`）是排查
> 「请求发不出去」的最佳断点 —— 它会告诉你请求是因为没 tag、没预算、
> 还是因为队列被 quiesce 而卡住：

```gdb
(gdb) break blk_mq_prep_dispatch_rq
(gdb) commands
> silent
> printf "rq=%p prep=%d\n", rq, prep
> continue
> end
```

## 8.9 小结

这一章的核心就三句话：

1. **bio 和 request 是两套坐标系，靠一个函数翻译。**
   bio 站在内存侧（页 + 偏移 + 长度），request 站在设备侧（扇区 + 长度），
   `blk_mq_bio_to_request`（`block/blk-mq.c:blk_mq_bio_to_request`）负责翻译。
   拆分在前（`block/blk-mq.c:blk_mq_submit_bio`），翻译在后。
2. **blk-mq 是队列框架，不是调度器。**
   它把每 CPU 的软件队列映射到少数硬件队列上（`blk_mq_map_swqueue`，
   `block/blk-mq.c:blk_mq_map_swqueue`），派发链是
   `blk_mq_run_hw_queue` → `blk_mq_sched_dispatch_requests` →
   `blk_mq_dispatch_rq_list` → `q->mq_ops->queue_rq`。
   真正的「排什么顺序」由可选的 elevator 决定，
   而这棵树里 `mq-deadline` **只在单硬件队列或共享 tag 时才被挂上**
   （`block/elevator.c:elevator_set_default`）。
3. **完成路径和提交路径一样重要，而且更容易被忽略。**
   `blk_mq_complete_request`（`block/blk-mq.c:blk_mq_complete_request`）先判断要不要跨 CPU 完成，
   跨 CPU 时靠 `BLOCK_SOFTIRQ`（`block/blk-mq.c:blk_mq_init`）把请求交回原 CPU；
   最后由 `blk_complete_request`（`block/blk-mq.c:blk_complete_request`）遍历 bio 链，
   逐个 `bio_endio` 把数据还给页缓存。

## 8.10 v7.4 变化对照表

网上讲块层的文章绝大多数写于 4.x / 5.x 时代。那时的 blk-mq 和现在差得很远，
下面这些老说法**在 v7.4 这棵树上已经不成立**：

| 老文章里的说法 | 这棵树里的实际情况 |
| --- | --- |
| `blk_mq_map_request()` 把请求挂到硬件队列上 | 函数**不存在**；现在由 `blk_mq_map_swqueue`（`block/blk-mq.c:blk_mq_map_swqueue`）和 `blk_mq_map_queue_type`（`block/blk-mq.h:blk_mq_map_queue_type`）负责映射 |
| `__blk_mq_dispatch()` 是派发主函数 | 函数**不存在**；派发入口是 `blk_mq_sched_dispatch_requests`（`block/blk-mq-sched.c:blk_mq_sched_dispatch_requests`）和 `blk_mq_dispatch_rq_list`（`block/blk-mq.c:blk_mq_dispatch_rq_list`） |
| `blk_mq_sched_dispatch_requests()` 在 `block/blk-mq.c` 里 | 它在**单独的文件** `block/blk-mq-sched.c`（函数同上；这个文件 v4.10 才出现，见 `bd166ef183c2`） |
| `blk_mq_tag_to_tag()` 查 tag | 叫 `blk_mq_tag_to_rq`（`include/linux/blk-mq.h:blk_mq_tag_to_rq`），返回的是 request 指针 |
| `blk_finish_request()` 收尾 | 叫 `blk_mq_finish_request`（`block/blk-mq.c:blk_mq_finish_request`），而且是**静态**函数 |
| `blk_mq_complete_rq()` 完成请求 | 叫 `blk_mq_complete_request`（`block/blk-mq.c:blk_mq_complete_request`）；`blk_mq_complete_rq` 不存在 |
| `bio_alloc_init()` 分配并初始化 bio | 拆成两步：`bio_alloc_bioset`（`block/bio.c:bio_alloc_bioset`）取、`bio_init`（`block/bio.c:bio_init`）初始化 |
| 调度器 tag 就是驱动 tag | **两级 tag**：`hctx->tags`（派发时分配）和 `hctx->sched_tags`（分配 request 时分配），见 `include/linux/blk-mq.h:blk_mq_hw_ctx`、`include/linux/blk-mq.h:sched_tags` |
| `elevator_init(q, name)` 挂电梯 | 现在是 `elevator_set_default`（`block/elevator.c:elevator_set_default`）+ `elevator_type` 注册表（`block/elevator.c:elevator_type`） |
| 默认一定挂 `mq-deadline` | **只在 `nr_hw_queues == 1` 或共享 tag 时才挂**（同上）；多队列 NVMe 默认无电梯 |
| `nvme_map_irq()` 给队列配中断 | 叫 `queue_request_irq`（`drivers/nvme/host/pci.c:queue_request_irq`）；`nvme_map_irq` 不存在 |
| `nvme_pci_alloc_queue()` 分配队列 | 叫 `nvme_alloc_queue`（`drivers/nvme/host/pci.c:nvme_alloc_queue`）+ `nvme_create_queue`（`drivers/nvme/host/pci.c:nvme_create_queue`） |
| NVMe 的命令结构叫 `nvme_sqe` / `nvme_cqe` | 这棵树里叫 `struct nvme_command`（`include/linux/nvme.h:nvme_command`）和 `struct nvme_completion`（`include/linux/nvme.h:nvme_completion`） |
| `struct request` 里有 `int cpu` 字段 | 换成了 `struct blk_mq_hw_ctx *mq_hctx`（`include/linux/blk-mq.h:mq_hctx`） |
| `struct request` 里有 `cmd_type` / `cmd_flags` | 拆成 `cmd_flags`（`blk_opf_t`）和 `rq_flags`（`req_flags_t`）（`include/linux/blk-mq.h:cmd_flags`、`include/linux/blk-mq.h:rq_flags`） |
| `struct bio` 有 `bi_error`、`bi_phys_segments`、`bi_seg_front_size` | 全部没了：错误走 `bi_status`（`include/linux/blk_types.h:bio`），段数由 `bi_bvec_gap_bit` 和 request 的 `nr_phys_segments` 承担 |
| 块层 I/O 调度器并进了 `kernel/sched/fair.c` | **从来没有并进去**；`kernel/sched/fair.c` 里 `blk` 出现 0 次，块层调度器是独立的 elevator 机制（`block/elevator.c`） |

**读老文章的心法**：块层的**大框架**（bio → request → blk-mq → 驱动 → 完成）
从 2.6 到现在基本没变，变的都是名字和细节。

读这棵树时认四样东西：`struct bio` 的 `bi_iter`、`struct request` 的 `mq_hctx`、
`hctx->tags` / `hctx->sched_tags` 两级 tag、以及
`q->elevator->type->ops` 这一套 elevator 接口。

看到 `blk_mq_map_request`、`__blk_mq_dispatch`、`blk_mq_complete_rq`、
`nvme_sqe`、`nvme_cqe` 就当是老文章。

## 8.11 下一章

下一章是 **[09 网络协议栈：一次 `sendto` 的完整链路](../../L6-file-io/learning-path/09-网络协议栈-一次sendto的完整链路.md)**。
先回 [学习路线](../../L1-getting-started/linux源码学习之路.md) 看全貌。

下一章从块层跳到网络栈：用户态的 `sendto()` 怎么被拆成 TCP 段和 IP 包，
网卡收包以后怎么一路送进协议栈，最后又是怎么通过 `sock_recvmsg` 回到用户态。
读完你就能回答「一个 ping 报文在内核里经过了几次拷贝」这类问题。
