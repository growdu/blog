---
description: "一次 NVMe 读请求从 bdev 走进控制器、敲下 doorbell、再从 CQ 走回应用的完整路径：每一步对应哪个文件哪一行，以及中途会遇到的排队、拆分与重试。"
---

# 一次 NVMe 读请求的完整路径

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：从 spdk_bdev_readv_blocks 到 doorbell 的一次完整提交链、从 CQ 回收的一次完整完成链、tracker 与 PRP 的关系、bdev 与 NVMe 两层各自的排队点、以及在每一步上看什么统计。 | 2026-12-07 |

> 这是「SPDK 源码内核」合集 L3 系列的进阶文。
>
> 上一篇（[NVMe 控制器与队列对](./05-NVMe控制器与队列对.md)）讲的是 NVMe 这一层的**静态结构**：
> 一个控制器、若干队列对、doorbell 在哪、tracker 长什么样。
> 这一篇讲**动态过程**：一个读请求从应用调下去，怎么变成 SQ 里的一条命令、
> 怎么把 doorbell 敲响、怎么从 CQ 里被捞回来、怎么回到应用手里。
>
> 读完之后你应该能回答：
> 1. `spdk_bdev_readv_blocks()` 到 `fn_table->submit_request()` 之间发生了什么？
> 2. 一个用户态的 iovec 是怎么变成 NVMe 命令里那两个 PRP 指针的？
> 3. **队列深度在哪些地方会被卡住？**（bdev 一处、NVMe 一处，性质完全不同）
> 4. 完成是怎么从硬件走回应用的？中间经过了哪几层「翻译」？
> 5. 为什么 bdev 的完成回调不能直接在提交上下文里跑？

本文所有行号基于 `/work/ai/cwork/spdk`（`VERSION` = `27.01.0-pre`，
commit `5e718baec`）。

## 6.1 先把整条链画出来

一次读请求要穿过两层框架：

```
应用层
  spdk_bdev_readv_blocks(desc, ch, iov, iovcnt, offset_blocks, num_blocks, cb, cb_arg)
        │  lib/bdev/bdev.c:6153
        ▼
bdev 通用层 ──────────────── 跟「盘是什么」无关，只跟「怎么提交一个 IO」有关
  bdev_readv_blocks_with_md()          lib/bdev/bdev.c:6100
    ├─ 填 struct spdk_bdev_io          lib/bdev/bdev.c:6120-6128
    ├─ bdev_io_init()
    └─ _bdev_io_submit_ext()            lib/bdev/bdev.c:4012
         └─ bdev_io_submit()            lib/bdev/bdev.c:3852
              └─ _bdev_io_submit()      lib/bdev/bdev.c:3735
                   └─ bdev_io_do_submit()          lib/bdev/bdev.c:2973
                        └─ bdev_submit_request()   lib/bdev/bdev.c:1637
                             └─ bdev->fn_table->submit_request(ioch, bdev_io)
        ▼
NVMe 后端 ────────────────── 「盘是什么」的部分
  bdev_nvme_submit_request()            module/bdev/nvme/bdev_nvme.c:3591
    └─ _bdev_nvme_submit_request()      module/bdev/nvme/bdev_nvme.c:3415
         └─ bdev_nvme_readv()           module/bdev/nvme/bdev_nvme.c:8876
              └─ spdk_nvme_ns_cmd_read_iov()      lib/nvme/nvme_ns_cmd.c:1241
                   └─ nvme_ns_cmd_rw_iov_ext()    lib/nvme/nvme_ns_cmd.c:1185
                        └─ nvme_qpair_submit_request()   lib/nvme/nvme_qpair.c:1257
                             └─ _nvme_qpair_submit_request()  lib/nvme/nvme_qpair.c:1119
                                  └─ nvme_transport_qpair_submit_request()
                                                          lib/nvme/nvme_transport.c:678
                                       └─ [pcie] nvme_pcie_qpair_submit_request()
                                                          lib/nvme/nvme_pcie_common.c:1900
                                            ├─ 抢 tracker，建 PRP          :1243
                                            ├─ 命令拷进 SQ               :692
                                            └─ 敲 doorbell                :248
        ▼
硬件 ──► SQ ──► 设备执行 ──► CQ ──► reactor 轮询回收
        nvme_pcie_qpair_process_completions()  lib/nvme/nvme_pcie_common.c:873
          └─ nvme_pcie_qpair_complete_tracker()  lib/nvme/nvme_pcie_common.c:713
               └─ nvme_complete_request()        lib/nvme/nvme_internal.h:1779
                    └─ cb_fn(cb_arg, cpl)  →  bdev_nvme 的完成回调
                         └─ __bdev_nvme_io_complete()  module/bdev/nvme/bdev_nvme.c:1117
                              └─ spdk_bdev_io_complete()  lib/bdev/bdev.c:8211
                                   └─ bdev_io_complete()   lib/bdev/bdev.c:8080
                                        └─ 你的 cb(bdev_io, success, cb_arg)
```

这条链有 **29 个函数**。接下来按「提交方向」和「完成方向」各走一遍，
每一站都给文件行号。

## 6.2 第一站：bdev 的通用入口

应用调的是 `spdk_bdev_readv_blocks()`（`lib/bdev/bdev.c:6153`）：

```c
// lib/bdev/bdev.c:6153-6162
spdk_bdev_readv_blocks(struct spdk_bdev_desc *desc, struct spdk_io_channel *ch,
	struct iovec *iov, int iovcnt,
	uint64_t offset_blocks, uint64_t num_blocks,
	spdk_bdev_io_completion_cb cb, void *cb_arg)
{
	struct spdk_bdev *bdev = spdk_bdev_desc_get_bdev(desc);

	return bdev_readv_blocks_with_md(desc, ch, iov, iovcnt, NULL, offset_blocks,
		num_blocks, NULL, NULL, NULL, bdev->dif_check_flags, false, cb, cb_arg);
}
```

它自己不干活，只把参数转交给 `bdev_readv_blocks_with_md()`
（`lib/bdev/bdev.c:6100`）。这个函数才是真正填 `struct spdk_bdev_io` 的地方：

```c
// lib/bdev/bdev.c:6120-6128
	bdev_io->internal.ch = channel;
	bdev_io->internal.desc = desc;
	bdev_io->type = SPDK_BDEV_IO_TYPE_READ;
	bdev_io->u.bdev.iovs = iov;
	bdev_io->u.bdev.iovcnt = iovcnt;
	bdev_io->u.bdev.md_buf = md_buf;
	bdev_io->u.bdev.num_blocks = num_blocks;
	bdev_io->u.bdev.offset_blocks = offset_blocks;
	bdev_io_init(bdev_io, bdev, cb_arg, cb);
```

**这里有一个关键点**：`bdev_io` 不是调用者提供的，是从**通道的空闲池**里取的 ——
`bdev_channel_get_io()`（`lib/bdev/bdev.c:2688`）。取不到就是 `-ENOMEM`。
所以 bdev 的 I/O 对象是**每个 io_channel 一份私有池**，跨线程复用同一个
`struct spdk_bdev_io` 是非法的。

填完字段，最后交给 `_bdev_io_submit_ext()`：

```c
// lib/bdev/bdev.c:6141-6145
	bdev_io->u.bdev.memory_domain = domain;
	bdev_io->u.bdev.memory_domain_ctx = domain_ctx;
	bdev_io->u.bdev.accel_sequence = seq;
	bdev_io->internal.f.has_metadata = has_metadata;
	bdev_io->u.bdev.dif_check_flags = dif_check_flags;
```

```c
// lib/bdev/bdev.c:6147-6150
	_bdev_io_submit_ext(desc, bdev_io);

	return 0;
}
```

`_bdev_io_submit_ext()`（`lib/bdev/bdev.c:4012`）是 bdev 层的第一道闸门。
它依次检查四件事，任何一件不满足就直接把 IO 判失败：

| 检查 | 函数 | 不满足时 |
| --- | --- | --- |
| 设备正在 reset | `ch->flags & BDEV_CH_RESET_IN_PROGRESS` | `SPDK_BDEV_IO_STATUS_ABORTED` |
| 要不要 DIF（校验）上下文 | `bdev_io_needs_metadata()` | `bdev_io_init_dif_ctx()` |
| 要不要 bounce buffer | `bdev_io_needs_bounce_buffer()` | 拷到中转缓冲区再提交 |
| 要不要 accel 序列 | `bdev_io_needs_sequence_exec()` | 读写顺序编排 |

四关都过了，才轮到真正的提交：

```c
// lib/bdev/bdev.c:4042-4054
	if (bdev_io_needs_sequence_exec(bdev_io)) {
		if (bdev_io->type == SPDK_BDEV_IO_TYPE_WRITE) {
			bdev_io_exec_sequence(bdev_io, bdev_io_submit_sequence_cb);
			return;
		}
		/* For reads we'll execute the sequence after the data is read, so, for now, only
		 * clear out accel_sequence pointer and submit the IO */
		assert(bdev_io->type == SPDK_BDEV_IO_TYPE_READ);
		bdev_io->u.bdev.accel_sequence = NULL;
	}

	bdev_io_submit(bdev_io);
}
```

> **读和写在这里分道扬镳**：写要先跑完 accel 序列再提交，读是先把数据取回来
> 再跑序列。所以**读的完成顺序不等于提交顺序** —— 这是 accel 存在时的
> 一个常见误解。

## 6.3 bdev 层的四道闸门

`bdev_io_submit()`（`lib/bdev/bdev.c:3852`）是 bdev 层的第二道闸门，
做三件事：

1. **检查锁定区间**（`ch->locked_ranges`）—— 有人正在对这个区域做
   flush / reset 的话，这个 IO 得排队等；
2. **记时间戳** `bdev_io->internal.submit_tsc = spdk_get_ticks();`
   —— 后面算延迟全靠它；
3. **拆不拆**。

```c
// lib/bdev/bdev.c:3860-3869
	if (!bdev_io->internal.f.child_io && !TAILQ_EMPTY(&ch->locked_ranges)) {
		struct lba_range *range;

		TAILQ_FOREACH(range, &ch->locked_ranges, tailq) {
			if (bdev_io_range_is_locked(bdev_io, range)) {
				TAILQ_INSERT_TAIL(&ch->io_locked, bdev_io, internal.ch_link);
				return;
			}
		}
	}
```


拆分（split）是 bdev 层最值钱的一个机制：一个跨越了「不可分割边界」的
IO 会被拆成多个子 IO，每个子 IO 独立提交，父 IO 等全部子 IO 回来才完成。
这在 NVMe 上就是**一次大读变成多条小命令**。

拆完之后进 `_bdev_io_submit()`（`lib/bdev/bdev.c:3735`），
它按 `bdev_ch->flags` 分派：

- `flags == 0`（最常见）：直接 `bdev_io_do_submit()`；
- `BDEV_CH_RESET_IN_PROGRESS`：直接判 ABORTED；
- `BDEV_CH_QOS_ENABLED`：进 QoS 队列，等配额。

## 6.4 落到方法表

`bdev_io_do_submit()`（`lib/bdev/bdev.c:2973`）是 bdev 层最后一道闸门。
它做一件本篇文章最想强调的事：**在真正交给后端之前，先判断内存够不够**。

```c
// lib/bdev/bdev.c:3000-3005
	if (spdk_likely(TAILQ_EMPTY(&shared_resource->nomem_io))) {
		bdev_io_increment_outstanding(bdev_ch, shared_resource);
		bdev_io->internal.f.in_submit_request = true;
		bdev_submit_request(bdev, ch, bdev_io);
		bdev_io->internal.f.in_submit_request = false;
	} else {
```

`nomem_io` 是「**因为拿不到内存而排队的 IO**」的队列。名字里的 `nomem`
不是「没内存了」，而是「**这个 IO 要分配的内存暂时拿不到**」——
比如 NVMe 后端要为一个很大的读申请 PRP 列表，或者 bounce buffer 不够。

处理办法是**排队 + 退避**：IO 挂进 `nomem_io`，等有 IO 完成释放出资源，
再由 `bdev_shared_ch_retry_io()`（`lib/bdev/bdev.c:1672`）重新提交。

> **排查启示**：bdev 层如果出现 IO 堆积，先看是不是 `nomem_io` 不空。
> 它指向的是**内存**，不是设备。

真正交给后端的是这一句：

```c
// lib/bdev/bdev.c:1657-1658
	bdev->fn_table->submit_request(ioch, bdev_io);
}
```

**这就是 bdev 的全部秘密**：bdev 通用层不认识 NVMe，它只认一张方法表。
`bdev->fn_table` 是 `struct spdk_bdev_fn_table`，里面是
`submit_request` / `complete_request` / `get_io_channel` / `destroy` 这些函数指针。
换后端 = 换一张表。

## 6.5 NVMe 后端接棒

`submit_request` 的具体实现取决于后端。以 NVMe 为例是
`bdev_nvme_submit_request()`（`module/bdev/nvme/bdev_nvme.c:3591`）：

```c
// module/bdev/nvme/bdev_nvme.c:3590-3594
static void
bdev_nvme_submit_request(struct spdk_io_channel *ch, struct spdk_bdev_io *bdev_io)
{
	struct nvme_bdev_channel *nbdev_ch = spdk_io_channel_get_ctx(ch);
	struct nvme_bdev_io *nbdev_io = (struct nvme_bdev_io *)bdev_io->driver_ctx;
```

**第一件事是挑一条 I/O 路径**：`bdev_nvme_find_io_path(nbdev_ch)`
（`module/bdev/nvme/bdev_nvme.c:3606`）。

NVMe 后端有**多条路径**：一个控制器可以有好几个 IO 队列对，
bdev 会按「哪个队列对最闲」来挑一条。挑不到（控制器挂了）就
`-ENXIO` 直接失败。

然后进 `_bdev_nvme_submit_request()`（`module/bdev/nvme/bdev_nvme.c:3415`），
按 IO 类型分派：

```c
// module/bdev/nvme/bdev_nvme.c:3423-3436（节选）
	switch (bdev_io->type) {
	case SPDK_BDEV_IO_TYPE_READ:
		if (bdev_io->u.bdev.iovs && bdev_io->u.bdev.iovs[0].iov_base) {

			rc = bdev_nvme_readv(nbdev_io,
				bdev_io->u.bdev.iovs,
				bdev_io->u.bdev.iovcnt,
				bdev_io->u.bdev.md_buf,
				bdev_io->u.bdev.num_blocks,
				bdev_io->u.bdev.offset_blocks,
				bdev_io->u.bdev.dif_check_flags,
				bdev_io->u.bdev.memory_domain,
				bdev_io->u.bdev.memory_domain_ctx,
				bdev_io->u.bdev.accel_sequence);
```

注意这个 `if`：**如果调用者没给缓冲区**，
后端会自己去要一个（`spdk_bdev_io_get_buf()`），
所以「读请求的缓冲区从哪来」有两条路。

## 6.6 NVMe 层造命令

`bdev_nvme_readv()`（`module/bdev/nvme/bdev_nvme.c:8876`）把 bdev 的语义
翻译成 NVMe 的语义，最后调 `spdk_nvme_ns_cmd_read_iov()`
（`lib/nvme/nvme_ns_cmd.c:1241`）：

```c
// lib/nvme/nvme_ns_cmd.c:1202-1213
	if (iov_count == 1) {
		req = _nvme_ns_cmd_rw_req_init_contig(ns, qpair, iov[0].iov_base, NULL, 0, 0, lba, lba_count, cb_fn,
		cb_arg, io_flags, seq);
	} else {
		req = _nvme_ns_cmd_rw_req_init_iov(ns, qpair, iov, iov_count, NULL, 0, 0, lba,
		lba_count, cb_fn, cb_arg, io_flags, seq);
	}
	if (req == NULL) {
		return -ENOMEM;
	}
	req->payload.opts = opts;
```

**连续缓冲区走 contig 路径，散的走 iov 路径** —— 两条路径的差别是
PRP 怎么组织。NVMe 规范只认 PRP（物理地址页表）和 SGL（散列表），
**它不知道什么叫 iovec**。

再往里 `nvme_ns_cmd_rw_iov_ext()`（`lib/nvme/nvme_ns_cmd.c:1185`）
填命令字段、拆请求（一个读太大就拆成多条命令），
最后调 `nvme_qpair_submit_request()`（`lib/nvme/nvme_qpair.c:1257`）。

## 6.7 队列对的第二道闸门

`nvme_qpair_submit_request()` 是 NVMe 层的入口。它做两件事：

**第一，把请求挂到「排队队列」上**（`qpair->queued_req`）：

```c
// lib/nvme/nvme_qpair.c:1269-1283
	if (spdk_unlikely(!STAILQ_EMPTY(&qpair->queued_req) && req->num_children == 0)) {
		/*
		* Requests that have no children should be sent to the transport after all
		* currently queued requests. Requests with children will be split and go back
		* through this path.  We need to make an exception for the fabrics commands
		* while the qpair is connecting to be able to send the connect command
		* asynchronously.
		*/
		if (req->cmd.opc != SPDK_NVME_OPC_FABRIC ||
			nvme_qpair_get_state(qpair) != NVME_QPAIR_CONNECTING) {
			STAILQ_INSERT_TAIL(&qpair->queued_req, req, stailq);
			req->queued = true;
			return 0;
		}
	}
```

**这里有个容易忽略的语义**：返回 0 **不代表命令发出去了**，
只代表「我收下了」。请求还躺在 `queued_req` 里。

**第二，检查队列对的状态**：

```c
// lib/nvme/nvme_qpair.c:1209-1218
	if (spdk_likely(nvme_qpair_get_state(qpair) == NVME_QPAIR_ENABLED) ||
		(req->cmd.opc == SPDK_NVME_OPC_FABRIC &&
		nvme_qpair_get_state(qpair) == NVME_QPAIR_CONNECTING)) {
		rc = nvme_transport_qpair_submit_request(qpair, req);
	} else {
		/* The controller is being reset - queue this request and
		* submit it later when the reset is completed.
		*/
		return -EAGAIN;
	}
```

> **这是 NVMe 层的排队点，和 bdev 层的 `nomem_io` 性质完全不同**：
> bdev 的排队是**内存不够**；NVMe 的排队是**设备在 reset**。
> 上层看到 `-EAGAIN` 就知道该稍后重试。

## 6.8 传输层：一张方法表打天下

`nvme_transport_qpair_submit_request()`（`lib/nvme/nvme_transport.c:678`）
很短，但**它体现了 SPDK NVMe 驱动最重要的设计**：

```c
// lib/nvme/nvme_transport.c:677-689
int
nvme_transport_qpair_submit_request(struct spdk_nvme_qpair *qpair, struct nvme_request *req)
{
	const struct spdk_nvme_transport *transport;

	if (spdk_likely(!nvme_qpair_is_admin_queue(qpair))) {
		return qpair->transport->ops.qpair_submit_request(qpair, req);
	}

	transport = nvme_get_transport(qpair->ctrlr->trid.trstring);
	assert(transport != NULL);
	return transport->ops.qpair_submit_request(qpair, req);
}
```

**IO 队列走 `qpair->transport`（直接挂在队列对上），admin 队列走
`ctrlr->trid.trstring` 查表** —— 因为 admin 队列是控制器级的，
它必须能找到「这个控制器当初是用什么传输建起来的」。

再往下就是 PCIe 传输的实现 `nvme_pcie_qpair_submit_request()`
（`lib/nvme/nvme_pcie_common.c:1900`）。它做的第一件事是**抢一个 tracker**：

```c
// lib/nvme/nvme_pcie_common.c:1915-1933
	tr = TAILQ_FIRST(&pqpair->free_tr);

	if (tr == NULL) {
		pqpair->stat->queued_requests++;
		/* Inform the upper layer to try again later. */
		rc = -EAGAIN;
		goto exit;
	}

	pqpair->stat->submitted_requests++;
	TAILQ_REMOVE(&pqpair->free_tr, tr, tq_list); /* remove tr from free_tr */
	TAILQ_INSERT_TAIL(&pqpair->outstanding_tr, tr, tq_list);
	pqpair->qpair.queue_depth++;
	tr->req = req;
	tr->cb_fn = req->cb_fn;
	tr->cb_arg = req->cb_arg;
	req->cmd.cid = tr->cid;
	/* Use PRP by default. This bit will be overridden below if needed. */
	req->cmd.psdt = SPDK_NVME_PSDT_PRP;
```

**`free_tr` 空了就是 `-EAGAIN`** —— 这是 NVMe 层的**第三个排队点**，
也是最直接的一个：**tracker 不够**。

tracker 是什么？05 章讲过：它是 **SPDK 侧的请求槽位**，
里面内嵌了 PRP 列表和 SGL 描述符（`lib/nvme/nvme_pcie_internal.h:82`）。
一个 tracker 恰好 4096 字节，连续分配，保证设备能直接访问。

> **所以「队列深度」在 NVMe 这层的物理含义是 tracker 的个数**。
> 每一个在飞的命令占一个 tracker。tracker 用完了，
> 再多的 IO 也发不出去。

## 6.9 iovec 怎么变成两个 PRP 指针

这是全文最硬核的一段：**NVMe 命令里只有两个指针**
（`prp1` 和 `prp2`），而用户给的是一串 iovec。

SPDK 的解法是：**PRP 列表内嵌在 tracker 里**。

tracker 构造的时候（`lib/nvme/nvme_pcie_common.c:89`）：

```c
// lib/nvme/nvme_pcie_common.c:88-94
static void
nvme_qpair_construct_tracker(struct nvme_tracker *tr, uint16_t cid, uint64_t phys_addr)
{
	tr->prp_sgl_bus_addr = phys_addr + offsetof(struct nvme_tracker, u.prp);
	tr->cid = cid;
	tr->req = NULL;
}
```

`prp_sgl_bus_addr` 是 **tracker 里那片 PRP 数组的物理地址**。

然后 `nvme_pcie_prp_list_append()`（`lib/nvme/nvme_pcie_common.c:1244`）
把用户的每一段虚拟地址翻译成物理地址，一条条塞进去：

```c
// lib/nvme/nvme_pcie_common.c:1280-1293
	if (i == 0) {
		NVME_QPAIR_DEBUGLOG(qpair, "prp1 = %p\n", (void *)phys_addr);
		cmd->dptr.prp.prp1 = phys_addr;
		seg_len = page_size - ((uintptr_t)virt_addr & page_mask);
	} else {
		if ((phys_addr & page_mask) != 0) {
			NVME_QPAIR_ERRLOG(qpair, "PRP %u not page aligned (%p)\n", i, virt_addr);
			return -EFAULT;
		}

		NVME_QPAIR_DEBUGLOG(qpair, "prp[%u] = %p\n", i - 1, (void *)phys_addr);
		tr->u.prp[i - 1] = phys_addr;
		seg_len = page_size;
	}
```

最后决定 `prp2` 填什么：

```c
// lib/nvme/nvme_pcie_common.c:1301-1310
	cmd->psdt = SPDK_NVME_PSDT_PRP;
	if (i <= 1) {
		cmd->dptr.prp.prp2 = 0;
	} else if (i == 2) {
		cmd->dptr.prp.prp2 = tr->u.prp[0];
		NVME_QPAIR_DEBUGLOG(qpair, "prp2 = %p\n", (void *)cmd->dptr.prp.prp2);
	} else {
		cmd->dptr.prp.prp2 = tr->prp_sgl_bus_addr;
		NVME_QPAIR_DEBUGLOG(qpair, "prp2 = %p (PRP list)\n", (void *)cmd->dptr.prp.prp2);
	}
```

三种情况，一张表：

| PRP 条目数 | `prp1` | `prp2` | 设备怎么读 |
| ---: | --- | --- | --- |
| 1 | 第一个物理页 | 0 | 只读一页 |
| 2 | 第一个物理页 | 第二个物理页 | 读两页 |
| ≥ 3 | 第一个物理页 | **PRP 列表的地址** | 顺着列表读下去 |

> **第三种情况是本文最值得记住的一点**：
> `prp2` 不是「第二个数据页」，而是「** PRP 列表在哪**」的指针。
> 而这个列表就躺在 tracker 里 —— 这就是 tracker 必须**连续分配**、
> 而且必须**内嵌**在 4096 字节对齐块里的原因。

## 6.10 敲 doorbell

命令构造完了，该把命令放进 SQ、敲 doorbell 了。
`nvme_pcie_qpair_submit_tracker()`（`lib/nvme/nvme_pcie_common.c:667`）
做这件事：

```c
// lib/nvme/nvme_pcie_common.c:692-701
	if (spdk_unlikely((ctrlr->quirks & NVME_QUIRK_MAXIMUM_PCI_ACCESS_WIDTH) && pqpair->sq_in_cmb)) {
		nvme_pcie_copy_command_mmio(&pqpair->cmd[pqpair->sq_tail], &req->cmd);
	} else {
		/* Copy the command from the tracker to the submission queue. */
		nvme_pcie_copy_command(&pqpair->cmd[pqpair->sq_tail], &req->cmd);
	}

	if (spdk_unlikely(++pqpair->sq_tail == pqpair->num_entries)) {
		pqpair->sq_tail = 0;
	}
```

**注意这里没有内存屏障** —— 屏障在 doorbell 那一步。
命令写进 SQ 只是往设备可见的内存里写，还没通知设备。

```c
// lib/nvme/nvme_pcie_common.c:703-709
	if (spdk_unlikely(pqpair->sq_tail == pqpair->sq_head)) {
		NVME_QPAIR_ERRLOG(qpair, "sq_tail is passing sq_head!\n");
	}

	if (!pqpair->flags.delay_cmd_submit) {
		nvme_pcie_qpair_ring_sq_doorbell(qpair);
	}
```

**`delay_cmd_submit` 是一个开关**。打开之后，doorbell 不在这里敲，
而是攒到下一轮轮询时一起敲（`lib/nvme/nvme_pcie_common.c:993-998`）。
这是「**批量化 doorbell**」的优化 —— 一批命令只敲一次门，
而不是一个命令敲一次。

> **性能上的第一个分水岭**：doorbell 是 PCIe 的 MMIO 写，
> 每次都要过 PCIe 层的Posted Write。一次一个 IO 敲一次门，
> 和一次敲一次门，在高 IOPS 场景下差别很大。

## 6.11 完成方向：轮询 CQ

设备把命令做完之后，把 completion 写进 CQ。SPDK **不用中断** ——
它一直在轮询。

轮询的入口是 poll group（05 章讲过）：

```
spdk_nvme_poll_group_process_completions()   lib/nvme/nvme_poll_group.c:386
  └─ STAILQ_FOREACH(tgroup)                    lib/nvme/nvme_poll_group.c:401-409
       └─ nvme_transport_qpair_process_completions()
            └─ [pcie] nvme_pcie_qpair_process_completions()
                                            lib/nvme/nvme_pcie_common.c:873
```

`nvme_pcie_qpair_process_completions()` 的主循环（`lib/nvme/nvme_pcie_common.c:929`）
从 `pqpair->cpl[pqpair->cq_head]` 开始，**靠 phase 位判断这一项是不是真的**：

```c
// lib/nvme/nvme_pcie_common.c:960-979
		if (spdk_unlikely(++pqpair->cq_head == pqpair->num_entries)) {
			pqpair->cq_head = 0;
			pqpair->flags.phase = !pqpair->flags.phase;
		}

		tr = &pqpair->tr[cpl->cid];
		pqpair->sq_head = cpl->sqhd;

		if (tr->req) {
			/* Prefetch the req's STAILQ_ENTRY since we'll need to access it
			 * as part of putting the req back on the qpair's free list.
			 */
			__builtin_prefetch(&tr->req->stailq);
			nvme_pcie_qpair_complete_tracker(qpair, tr, cpl, true);
		} else {
			NVME_QPAIR_ERRLOG(qpair, "cpl does not map to outstanding cmd\n");
			/* opc=0 is safe: PCIe never carries fabric commands */
			spdk_nvme_qpair_print_completion_ext(qpair, cpl, 0);
			assert(0);
		}
```

**三件事同时发生**：

1. `cq_head` 前进，phase 位翻转（这是 NVMe 规范里区分「这一格是新数据
   还是旧数据」的机制）；
2. `pqpair->sq_head = cpl->sqhd;` —— **设备的 SQ head 从 completion 里回来**，
   这是释放 SQ 空间的唯一依据；
3. `cpl->cid` 是命令 ID，直接当数组下标找到 tracker —— **O(1) 定位，
   零查找**。

回收完之后敲 CQ 的 doorbell：

```c
// lib/nvme/nvme_pcie_common.c:986-991
	if (num_completions > 0) {
		pqpair->stat->completions += num_completions;
		nvme_pcie_qpair_ring_cq_doorbell(qpair);
	} else {
		pqpair->stat->idle_polls++;
	}
```

**`idle_polls` 这个计数器非常有用**：它统计「这一轮轮询一个 completion
都没收到」。如果它一直在涨，说明设备没活干或者 poll group 太大了。

同样是设备完成两条命令，[NVMe 请求槽](/labs/spdk/#tracker)里只切换是否轮询 CQ。看看第六条请求何时才能进 SQ。

## 6.12 从 tracker 回到应用

`nvme_pcie_qpair_complete_tracker()`（`lib/nvme/nvme_pcie_common.c:713`）
把 tracker 还回池子、把请求还给上层：

```c
// lib/nvme/nvme_pcie_common.c:746-760
	} else {
		TAILQ_REMOVE(&pqpair->outstanding_tr, tr, tq_list);
		pqpair->qpair.queue_depth--;

		/* Only check admin requests from different processes. */
		if (nvme_qpair_is_admin_queue(qpair) && req->pid != getpid()) {
			nvme_pcie_qpair_insert_pending_admin_request(qpair, req, cpl);
		} else {
			nvme_complete_request(tr->cb_fn, tr->cb_arg, qpair, req, cpl);
		}

		tr->req = NULL;

		TAILQ_INSERT_HEAD(&pqpair->free_tr, tr, tq_list);
	}
```

**`tr->req = NULL` 之后 tracker 才回到 `free_tr`** —— 这个顺序保证
「tracker 在飞的时候不会被复用」。

`nvme_complete_request()`（`lib/nvme/nvme_internal.h:1779`）最后调回调：

```c
// lib/nvme/nvme_internal.h:1824-1829
	_nvme_free_request(req, qpair);

	if (spdk_likely(cb_fn)) {
		cb_fn(cb_arg, cpl);
	}
}
```

这里的 `cb_fn` 是 NVMe 层的回调，对 bdev 后端来说就是
`bdev_nvme_readv_done`（`module/bdev/nvme/bdev_nvme.c:8434`）。
它把 NVMe 的状态码翻译成 bdev 的状态码：

```c
// module/bdev/nvme/bdev_nvme.c:1116-1127
static inline void
__bdev_nvme_io_complete(struct spdk_bdev_io *bdev_io, enum spdk_bdev_io_status status,
	const struct spdk_nvme_cpl *cpl)
{
	spdk_trace_record(TRACE_BDEV_NVME_IO_DONE, 0, 0, (uintptr_t)bdev_io->driver_ctx,
	(uintptr_t)bdev_io);
	if (cpl) {
		spdk_bdev_io_complete_nvme_status(bdev_io, cpl->cdw0, cpl->status.sct, cpl->status.sc);
	} else {
		spdk_bdev_io_complete(bdev_io, status);
	}
}
```

**这一层是「翻译层」**：NVMe 的 `sct`/`sc`（状态码类型 + 状态码）
被翻译成 bdev 的 `SPDK_BDEV_IO_STATUS_*`。翻译规则在
`spdk_bdev_io_complete_nvme_status()`（`lib/bdev/bdev.c:8381`）。

再往上一层就是 bdev 的通用完成路径 `spdk_bdev_io_complete()`
（`lib/bdev/bdev.c:8211`）：

```c
// lib/bdev/bdev.c:8210-8223
void
spdk_bdev_io_complete(struct spdk_bdev_io *bdev_io, enum spdk_bdev_io_status status)
{
	struct spdk_bdev *bdev = bdev_io->bdev;
	struct spdk_bdev_channel *bdev_ch = bdev_io->internal.ch;
	struct spdk_bdev_shared_resource *shared_resource = bdev_ch->shared_resource;

	if (spdk_unlikely(bdev_io->internal.status != SPDK_BDEV_IO_STATUS_PENDING)) {
		SPDK_ERRLOG("Unexpected completion on IO from %s module, status was %s\n",
		spdk_bdev_get_module_name(bdev),
		bdev_io_status_get_string(bdev_io->internal.status));
		assert(false);
	}
	bdev_io->internal.status = status;
```

**注意那个 `assert(false)`** —— 一个 IO 完成两次是 SPDK 里的严重错误，
不是可以恢复的 bug。

最后一站是 `bdev_io_complete()`（`lib/bdev/bdev.c:8080`），
它干两件事：算延迟、防止递归。

```c
// lib/bdev/bdev.c:8086-8094
	if (spdk_unlikely(bdev_io->internal.f.in_submit_request)) {
		/*
		* Defer completion to avoid potential infinite recursion if the
		* user's completion callback issues a new I/O.
		*/
		spdk_thread_send_msg(spdk_bdev_io_get_thread(bdev_io),
		bdev_io_complete, bdev_io);
		return;
	}
```

**这是全文最实用的一段代码。**

`in_submit_request` 这个标志在 `bdev_io_do_submit()` 里被置上
（`lib/bdev/bdev.c:3002`），在提交返回时清掉（`:3004`）。
如果设备**同步**完成了这个 IO（有些后端会这样，比如本地文件），
完成回调就会在提交栈上被调用 —— 而用户回调里如果又提交新 IO，
就会无限递归下去。

SPDK 的处理是：**把完成推到消息队列里，异步做**。
`spdk_thread_send_msg()` 就是 03 章讲的那个「同 reactor 内投递消息」。

> **实践含义**：你的完成回调里提交新 IO 是安全的，
> 但它**不会在提交上下文里同步执行** —— 它会被推迟到下一轮消息处理。
> 如果你依赖「回调返回就意味着新 IO 已经发出」，那会误判。

## 6.13 三个排队点，一张表

一次读请求在 SPDK 里可能卡在三个地方，**性质完全不同**：

| 排队点 | 在哪 | 触发条件 | 返回值 | 该查什么 |
| --- | --- | --- | --- | --- |
| `nomem_io` | `lib/bdev/bdev.c:3006` | 内存 / PRP 列表 / bounce buffer 拿不到 | 不返回，等回调 | mempool 有没有被 per-core cache 吃掉 |
| `queued_req` | `lib/nvme/nvme_qpair.c:1279` | 上一个请求还没发出去 | 返回 0 | 队列对是不是在 reset |
| `free_tr` 空 | `lib/nvme/nvme_pcie_common.c:1917` | tracker 用完 | `-EAGAIN` | 队列深度 / `--io-qsize` |

还有第四个，**不在这条链上**：

| 排队点 | 在哪 | 触发条件 |
| --- | --- | --- |
| `locked_ranges` | `lib/bdev/bdev.c:3865` | 同一区域正在 flush / reset |
| QoS 队列 | `lib/bdev/bdev.c:3752` | 限速 |

> **排查顺序建议**：先看 NVMe 层的 `free_tr`（队列深度够不够），
> 再看 bdev 层的 `nomem_io`（内存够不够），最后看 QoS / locked_ranges。
> 顺序反了容易把「内存问题」当成「设备问题」查半天。

## 6.14 一条链的三个观察点

走完一遍之后，再看这几个统计量就知道卡在哪：

| 看什么 | 在哪 | 含义 |
| --- | --- | --- |
| `pqpair->stat->queued_requests` | `lib/nvme/nvme_pcie_common.c:1918` | tracker 不够的次数 |
| `pqpair->stat->submitted_requests` | `lib/nvme/nvme_pcie_common.c:1924` | 真正发出去的次数 |
| `pqpair->stat->completions` | `lib/nvme/nvme_pcie_common.c:987` | 回收的 completion 数 |
| `pqpair->stat->idle_polls` | `lib/nvme/nvme_pcie_common.c:990` | 轮询了但啥也没收到 |
| `bdev_io->internal.submit_tsc` | `lib/bdev/bdev.c:3873` | 提交时刻，算延迟的基准 |

`submit_tsc` 值得单独说一句：它是在 `bdev_io_submit()` 里打的，
完成时在 `bdev_io_complete()` 里用 `spdk_get_ticks()` 减（`lib/bdev/bdev.c:8096-8097`），
得到的就是**这个 IO 在 SPDK 内部待了多久** —— 从 bdev 提交到 bdev 完成，
**不含设备之前的排队，也不含用户回调本身的时间**。

## 6.15 本章要点回顾

1. **bdev 通用层不认识 NVMe**，它只认 `bdev->fn_table` 这张方法表
2. `struct spdk_bdev_io` 是**每通道私有**的，不是调用者提供的
3. bdev 层有四道闸门：reset 检查、locked_ranges、拆分、QoS
4. **`nomem_io` 是内存问题，`queued_req` 是设备 reset 问题，
   `free_tr` 空是队列深度问题** —— 三个排队点性质完全不同
5. **tracker 就是 NVMe 层的「队列深度」**，一个在飞命令占一个
6. **PRP 列表内嵌在 tracker 里**；`prp2` 填的是列表地址，不是第二个数据页
7. 读和写对 accel 序列的处理顺序相反 —— **读的完成顺序不等于提交顺序**
8. **doorbell 可以批量化**（`delay_cmd_submit`），这是 PCIe MMIO 写的开销
9. 完成路径有四层翻译：NVMe `sct`/`sc` → bdev status → `bdev_io_complete` → 用户回调
10. **完成回调绝不在提交栈上同步执行** —— `in_submit_request` 会把它推到消息队列

## 6.16 接下来

- **07 章**：[bdev 块设备抽象层](../../L4-bdev/learning-path/07-bdev块设备抽象层.md) —— 这一篇用到的方法表、`fn_table`、
  `nomem_io` 这些机制，从头到尾讲一遍：
  bdev 怎么把 NVMe、blob、lvol、raid 统一成一个接口。
