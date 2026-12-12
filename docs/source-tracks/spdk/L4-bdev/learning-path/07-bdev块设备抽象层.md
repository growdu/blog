---
description: "SPDK 的 bdev 怎么把 NVMe、blob、lvol、raid 统一成一个块设备接口：两个核心结构体、注册表与名字唯一性、claim/open/close 三件套，以及一次读请求从入口到后端 submit_request 的完整路径。行号基于 27.01.0-pre。"
---

# 07 bdev：把异构存储统一成一个接口

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：bdev 解决什么问题、struct spdk_bdev 与 fn_table 方法表、struct spdk_bdev_io、注册表与名字唯一性、claim/open/close 三件套、一次读的完整路径、io channel 的线程绑定、iov 与零拷贝、状态码。 | 2026-12-07 |

> 这是「SPDK 源码内核」合集 L4 系列的起步文。
>
> 上一篇（[NVMe 控制器与队列对](../../L3-nvme/learning-path/05-NVMe控制器与队列对.md)）讲的是 NVMe 这一层怎么建模。
> 这一篇往上一层讲 **bdev** —— SPDK 怎么把 NVMe、blob、lvol、raid 这些完全不同的东西统一成一个块设备接口。
>
> 读完之后你应该能回答：
> 1. bdev 到底解决什么问题？为什么不直接让 nvmf 去调 NVMe 驱动？
> 2. `struct spdk_bdev` 上的 `fn_table` 是什么？为什么能力是「可选表项」而不是一堆成员函数？
> 3. claim、open、close 各自解决什么问题？为什么不能合并成一个？
> 4. 一次 `spdk_bdev_readv_blocks()` 走到后端的 NVMe 驱动，中间经过哪几个函数？
> 5. `spdk_bdev_get_io_channel()` 拿到的 channel 为什么必须绑在发起 I/O 的那个线程上？

本文所有行号基于 `/work/ai/cwork/spdk`（`VERSION` = `27.01.0-pre`，commit `5e718baec`）。

## 7.1 bdev 解决的问题：一次抽象，N 个后端

SPDK 里能读写块的东西太多了：NVMe 命名空间、Ceph RBD、iSCSI、DAOS、virtio-blk、OCF 缓存、lvol 精简池、blob、RAID、NBD……它们上面还压着一层：NVMe-oF 目标端与发起端、精简存储池、快照、克隆、vhost-blk。如果每一层都直接对接 NVMe 驱动，NVMe 驱动就得被写 N 遍。而 NVMe 驱动里最麻烦的部分 —— qpair、doorbell、tracker、重试、多路径 —— 恰恰是最不该被重复 N 遍的东西。bdev 就是那个「只写一遍」的位置。

```
  nvmf / 精简池 / 快照 / blob / lvol / raid  …      ← 使用者
              ↓ spdk_bdev_readv_blocks() …
      bdev 层（lib/bdev/bdev.c）：一个统一接口
              ↓ bdev->fn_table->submit_request()
  NVMe bdev / RBD bdev / iSCSI bdev / null bdev / malloc bdev …
```

bdev 层自己**不做任何 I/O**。它做的是：把请求收拾干净、查一遍合法性、按需要拆分、必要时换一块 bounce buffer，最后从一张方法表里挑一个函数指针交出去。

框架本体在 `lib/bdev/bdev.c`，子系统注册在 `module/event/subsystems/bdev/bdev.c`：

```c
// module/event/subsystems/bdev/bdev.c:43-52
static struct spdk_subsystem g_spdk_subsystem_bdev = {
	.name = "bdev",
	.init = bdev_subsystem_initialize,
	.fini = bdev_subsystem_finish,
	.write_config_json = bdev_subsystem_config_json,
};
SPDK_SUBSYSTEM_REGISTER(g_spdk_subsystem_bdev);
SPDK_SUBSYSTEM_DEPEND(bdev, accel)
SPDK_SUBSYSTEM_DEPEND(bdev, keyring)
```

## 7.2 两个核心结构体

### 7.2.1 `struct spdk_bdev`

`include/spdk/bdev_module.h:427`。真正要记的是开头那几个字段：

| 字段 | 行号 | 说明 |
| --- | ---: | --- |
| `void *ctxt` | `:429` | **后端自己的上下文**，bdev 层不解释它 |
| `char *name` | `:432` | 全局唯一的名字 |
| `uint32_t blocklen` | `:444` | **逻辑块大小** |
| `uint32_t io_type_supported` | `:450` | **支持哪些 I/O 类型的位图** |
| `uint64_t blockcnt` | `:453` | 块数 |
| `const struct spdk_bdev_fn_table *fn_table` | `:710` | **方法表** |

```c
// include/spdk/bdev_module.h:442-453
	/** Size in bytes of a logical block for the backend */
	uint32_t blocklen;
	/** Size in bytes of a physical block for the backend */
	uint32_t phys_blocklen;
	/** Bitmap of supported io types */
	uint32_t io_type_supported;
	/** Number of blocks */
	uint64_t blockcnt;
```

`io_type_supported` 是位图，bit N 对应 `enum spdk_bdev_io_type` 的第 N 项（判断在 `lib/bdev/bdev.c:4125`）。后端在注册时逐项回答「我支持哪种 I/O」，bdev 层把答案记成位图。

### 7.2.2 `fn_table`：能力是可选的表项

`include/spdk/bdev_module.h:299`：

```c
// include/spdk/bdev_module.h:299-316
struct spdk_bdev_fn_table {
	/** Destroy the backend block device object. If the destruct process
	 *  for the bdev is asynchronous, return 1 from this function, and
	 *  then call spdk_bdev_destruct_done() once the async work is
	 *  complete. If the destruct process is synchronous, return 0 if
	 *  successful, or <0 if unsuccessful.
	 */
	int (*destruct)(void *ctx);
	/** Process the IO. */
	void (*submit_request)(struct spdk_io_channel *ch, struct spdk_bdev_io *);
	/** Check if the block device supports a specific I/O type. */
	bool (*io_type_supported)(void *ctx, enum spdk_bdev_io_type);
	/** Get an I/O channel for the specific bdev for the calling thread. */
	struct spdk_io_channel *(*get_io_channel)(void *ctx);
```

**只有前四个是必须的** —— `destruct`（`:306`）、`submit_request`（`:309`）、`io_type_supported`（`:312`）、`get_io_channel`（`:315`）。其余的 `dump_info_json`（`:324`）、`write_config_json`（`:340`）、`get_spin_time`（`:345`）、`get_module_ctx`（`:348`）、`get_memory_domain_types`（`:361`）、`reset_device_stat`（`:366`）等**都可以是 NULL**。

几个后端填了哪些：

| 后端 | fn_table 位置 | submit_request | io_type_supported | get_io_channel | dump_info_json | write_config_json |
| --- | --- | :-: | :-: | :-: | :-: | :-: |
| NVMe | `module/bdev/nvme/bdev_nvme.c:4527` | ✓ | ✓ | ✓ | ✓ | ✓ |
| RAID | `module/bdev/raid/bdev_raid.c:1281` | ✓ | ✓ | ✓ | ✓ | ✓ |
| lvol | `module/bdev/lvol/vbdev_lvol.c:1109` | ✓ | ✓ | ✓ | ✓ | ✓ |
| null | `module/bdev/null/bdev_null.c:252` | ✓ | ✓ | ✓ | — | — |

`split` 是个例外：静态表（`module/bdev/split/vbdev_split.c:189`）里 `io_type_supported` 和 `get_io_channel` 都是空的 —— 它是「part base」型 vbdev，这两项由 `spdk_bdev_part_base_construct_ext()` 在运行时补上（`lib/bdev/part.c:491-492`）。

### 7.2.3 `struct spdk_bdev_io`

`include/spdk/bdev_module.h:1147`：

```c
// include/spdk/bdev_module.h:1149-1165
	struct spdk_bdev *bdev;
	/** Enumerated value representing the I/O type. */
	uint8_t type;
	uint8_t reserved0;
	/** Number of IO submission retries */
	uint16_t num_retries;
	uint32_t reserved1;
	/** A single iovec element for use by this bdev_io. */
	struct iovec iov;
	/** Array of iovecs used for I/O splitting. */
	struct iovec child_iov[SPDK_BDEV_IO_NUM_CHILD_IOV];
```

| 字段 | 行号 | 说明 |
| --- | ---: | --- |
| `struct spdk_bdev *bdev` | `:1149` | 这次 I/O 属于谁 |
| `uint8_t type` | `:1152` | I/O 类型（读 / 写 / flush / unmap / …） |
| `struct iovec iov` | `:1162` | **内嵌的单个 iovec**，省一次分配 |
| `union u` | `:1170` | **按类型区分的参数**（bdev / reset / abort / nvme_passthru / zone_mgmt） |
| `internal` | `:1184` | bdev 层私有，**后端不许碰** |
| `driver_ctx[0]` | `:1190` | **后端自己的 per-I/O 上下文** |

`driver_ctx[0]` 是零长数组 —— 后端把自己的 `struct nvme_bdev_io` 挂在这后面，bdev 层只把它当成不透明的字节。读写真正的参数在 `u` 里的 `struct spdk_bdev_io_block_params`（`include/spdk/bdev_module.h:866`）：`iovs` `:868`、`iovcnt` `:871`、`num_blocks` `:874`、`offset_blocks` `:877`。

## 7.3 注册与注销

模块先注册。宏是 `SPDK_BDEV_MODULE_REGISTER()`（`include/spdk/bdev_module.h:2003`），它是个构造函数，进程启动时自动调 `spdk_bdev_module_list_add()`（`lib/bdev/bdev.c:10157`）把模块挂进 `g_bdev_mgr.bdev_modules` 链表。**带 `examine_config` / `examine_disk` 回调的模块插到链表头部**（`:10173`），其余插到尾部（`:10175`）—— 这样物理 bdev 注册时，虚拟 bdev 模块已经准备好了。NVMe 后端只有一行（`module/bdev/nvme/bdev_nvme.c:417`）：`SPDK_BDEV_MODULE_REGISTER(nvme, &nvme_if);`

**bdev 注册：名字必须唯一。** `spdk_bdev_register()`（`lib/bdev/bdev.c:9525`）先调 `bdev_register()`（`:8532`）做校验：`bdev->module` 不能为空（`:8540`）、`bdev->name` 不能是空串（`:8542-8550`）、`bdev->blocklen` 不能为 0（`:8552-8555`）；UUID 没给就自己生成（`:8587-8589`）并加成别名（`:8594`）；再逐项问后端支持哪些 I/O 类型，记成位图（`:8603-8611`）。

然后 `bdev_name_add()`（`lib/bdev/bdev.c:5153`）把名字塞进全局红黑树：

```c
// lib/bdev/bdev.c:5163-5173
	bdev_name->bdev = bdev;
	spdk_spin_lock(&g_bdev_mgr.spinlock);
	tmp = RB_INSERT(bdev_name_tree, &g_bdev_mgr.bdev_names, bdev_name);
	spdk_spin_unlock(&g_bdev_mgr.spinlock);
	if (tmp != NULL) {
		SPDK_ERRLOG("Bdev name %s already exists\n", name);
		free(bdev_name->name);
		return -EEXIST;
	}
```

树是 `g_bdev_mgr.bdev_names`（`lib/bdev/bdev.c:105`），类型 `RB_HEAD(bdev_name_tree, spdk_bdev_name)`（`:87`），比较函数就是 `strcmp`（`:90`）。**`RB_INSERT` 返回非 NULL 就说明重名了**，返回 `-EEXIST`。bdev 的名字是全局唯一的 —— 这就是「`N0`」「`M0`」「`RAID0`」这些名字在 SPDK 里不能随便起的原因。

注册成功之后，`spdk_bdev_register()` 还会给这个 bdev 开一个只读描述符（`:9538`）并调 `bdev_examine()`（`:9552`）—— 通知各虚拟 bdev 模块「有个新设备来了，你看看要不要在上面叠一层」。

**注销。** `spdk_bdev_unregister()`（`lib/bdev/bdev.c:8866`）：状态必须不是 `UNREGISTERING` / `REMOVING`，否则直接回调 `-EBUSY`（`:8873-8880`）；状态置为 `SPDK_BDEV_STATUS_UNREGISTERING`（`:8883`）；遍历所有 channel，把还在跑的 I/O 收尾（`:8900-8901`）。真正的销毁要等**最后一个描述符被关掉**才发生 —— 见 `bdev_close()`（`lib/bdev/bdev.c:9433`），判定条件在 `:9468-9474`。

## 7.4 claim / open / close 三件套

这三个经常被混在一起，但解决的是三件不同的事。**open** 拿到一个「我可以用这个设备」的句柄，失败时是 `-ENODEV`（正在注销）或 `-EPERM`（要写但已被 claim）；**claim** 决定谁能写，失败时是 `-EPERM` / `-EINVAL` / `-EBUSY` / `-ENOTSUP` / `-ENOMEM`；**close** 归还句柄，不失败。

### 7.4.1 open：引用计数 + 写权限

`bdev_open()`（`lib/bdev/bdev.c:8993`）：

```c
// lib/bdev/bdev.c:9007-9022
	desc->bdev = bdev;
	desc->thread = thread;
	desc->write = write;
	spdk_spin_lock(&bdev->internal.spinlock);
	if (bdev->internal.status == SPDK_BDEV_STATUS_UNREGISTERING ||
	    bdev->internal.status == SPDK_BDEV_STATUS_REMOVING) {
		spdk_spin_unlock(&bdev->internal.spinlock);
		return -ENODEV;
	}
	if (write && bdev->internal.claim_type != SPDK_BDEV_CLAIM_NONE) {
		LOG_ALREADY_CLAIMED_ERROR("already claimed", bdev);
		spdk_spin_unlock(&bdev->internal.spinlock);
		return -EPERM;
	}
```

四个要点：**必须在 SPDK 线程上调用** —— `spdk_get_thread()` 为空直接 `-ENOTSUP`（`:8999-9002`）；描述符记住是哪个线程开的（`:9008`），`spdk_bdev_close()` 里有 `assert(desc->thread == spdk_get_thread())`（`:9488`）；**要写必须先没人 claim**（`:9018-9022`）；描述符挂到 `bdev->internal.open_descs` 链表上（`:9031`）。`spdk_bdev_close()`（`:9481`）把它摘下来，`desc->refs` 归零才释放（`:9448-9450`）。

### 7.4.2 claim：谁能写

claim 有两代。v1 是 `spdk_bdev_module_claim_bdev()`（`lib/bdev/bdev.c:9564`）—— 独占写：

```c
// lib/bdev/bdev.c:9563-9573
int
spdk_bdev_module_claim_bdev(struct spdk_bdev *bdev, struct spdk_bdev_desc *desc,
			    struct spdk_bdev_module *module)
{
	spdk_spin_lock(&bdev->internal.spinlock);
	if (bdev->internal.claim_type != SPDK_BDEV_CLAIM_NONE) {
		LOG_ALREADY_CLAIMED_ERROR("already claimed", bdev);
		spdk_spin_unlock(&bdev->internal.spinlock);
		return -EPERM;
	}
```

v2 是 `spdk_bdev_module_claim_bdev_desc()`（`lib/bdev/bdev.c:9873`），按描述符 claim，支持五种类型（名字映射在 `spdk_bdev_claim_get_name()`，`:9604`）：

| 类型 | 含义 | 额外要求 |
| --- | --- | --- |
| `SPDK_BDEV_CLAIM_NONE` | 不 claim | — |
| `SPDK_BDEV_CLAIM_EXCL_WRITE` | 独占写 | — |
| `SPDK_BDEV_CLAIM_READ_MANY_WRITE_ONE` | 多读单写 | 其它打开的描述符都不能写 |
| `SPDK_BDEV_CLAIM_READ_MANY_WRITE_NONE` | 多读无写 | 描述符必须是只读的 |
| `SPDK_BDEV_CLAIM_READ_MANY_WRITE_SHARED` | 多读多写 | **必须给 `shared_claim_key`**，而且 key 要一致 |

**claim 失败的原因**（从 `claim_verify_rwo` / `claim_verify_rom` / `claim_verify_rwm` 三个校验函数归纳，`lib/bdev/bdev.c:9718` / `:9755` / `:9790`）：`-EPERM` 是已经被 claim 了、或有别的描述符开着写；`-EINVAL` 是 claim 类型和 opts 对不上（read-write-shared 没给 key、read-write-once 带了 key、拿只读描述符去要 read-only-many claim）；`-EBUSY` 是 claim 类型冲突；`-ENOTSUP` 是类型不认识；`-ENOMEM` 是分配 claim 结构失败（`:9847`）。

> **claim 和 open 是两回事**：open 决定「我能不能用」，claim 决定「写权限归谁」。一个设备可以没有 claim，但被 open 成只读。

## 7.5 一次读的完整路径

这是本文的主线。从 `spdk_bdev_readv_blocks()` 出发，一直走到 NVMe 后端，再从完成回调走回来。

### 7.5.1 入口与填表

`spdk_bdev_readv_blocks()`（`lib/bdev/bdev.c:6153`）：

```c
// lib/bdev/bdev.c:6152-6162
int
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

`spdk_bdev_readv_blocks_ext()`（`:6200`）是同一个函数的增强版 —— 多带一个 `opts`，可以指定独立元数据、内存域、accel sequence、DIF 检查标志。真正干活的是 `bdev_readv_blocks_with_md()`（`:6100`）：

```c
// lib/bdev/bdev.c:6115-6128
	bdev_io = bdev_channel_get_io(channel);
	if (spdk_unlikely(!bdev_io)) {
		return -ENOMEM;
	}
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

三件事：**查范围** —— `bdev_io_valid_blocks()`（`:5909`）确认 `offset_blocks + num_blocks` 没超出 `blockcnt`，超出直接 `-EINVAL`；**拿一个 bdev_io** —— `bdev_channel_get_io()`（`:2688`）从本线程的缓存里拿，拿不到才去全局 mempool（`:2704`），这就是 04 章讲的「本地缓存 + 中心池」两级结构；**填字段** —— `u.bdev.iovs` / `iovcnt` / `num_blocks` / `offset_blocks`，然后 `bdev_io_init()`（`:4071`）把内部字段归零。

紧接着是 `_bdev_io_submit_ext()`（`lib/bdev/bdev.c:4012`）。它先问三件事：需不需要 bounce buffer（用户缓冲区不满足对齐要求，或者元数据要单独处理）、需不需要 accel buffer、需不需要先跑 accel sequence。任一为真就先拐个弯，**否则直接 `bdev_io_submit(bdev_io)`**（`:4053`）。

### 7.5.2 记账、拆分与通道标志

`bdev_io_submit()`（`lib/bdev/bdev.c:3852`）头几行是断言（`:3856`）和区间锁检查（`:3860-3869`），然后 `bdev_ch_add_to_io_submitted()`（`:3871`）挂到通道的在途链表、记 `submit_tsc`（`:3873`，完成时用它算延迟）、**需要拆分就先拆**（`bdev_io_split()`，`:3879-3882`），否则 `_bdev_io_submit(bdev_io)`（`:3884`）。

`_bdev_io_submit()`（`:3735`）处理通道级标志：

```c
// lib/bdev/bdev.c:3734-3743
static inline void
_bdev_io_submit(struct spdk_bdev_io *bdev_io)
{
	struct spdk_bdev *bdev = bdev_io->bdev;
	struct spdk_bdev_channel *bdev_ch = bdev_io->internal.ch;
	if (spdk_likely(bdev_ch->flags == 0)) {
		bdev_io_do_submit(bdev_ch, bdev_io);
		return;
	}
```

三条分支：**通道干净**（`flags == 0`）直接 `bdev_io_do_submit()`；**正在 reset** 立刻以 `ABORTED` 完成（`:3745-3746`）；**开了 QoS** 挂到 `qos_queued_io` 排队等限速器放行（`:3747-3753`）。

`bdev_io_do_submit()`（`:2973`）处理 NOMEM：

```c
// lib/bdev/bdev.c:3000-3013
	if (spdk_likely(TAILQ_EMPTY(&shared_resource->nomem_io))) {
		bdev_io_increment_outstanding(bdev_ch, shared_resource);
		bdev_io->internal.f.in_submit_request = true;
		bdev_submit_request(bdev, ch, bdev_io);
		bdev_io->internal.f.in_submit_request = false;
	} else {
		bdev_queue_nomem_io_tail(shared_resource, bdev_io, BDEV_IO_RETRY_STATE_SUBMIT);
		if (shared_resource->nomem_threshold == 0 && shared_resource->io_outstanding == 0) {
			/* Special case when we have nomem IOs and no outstanding IOs which completions
			 * could trigger retry of queued IOs */
			bdev_shared_ch_retry_io(shared_resource);
		}
	}
}
```

`shared_resource->nomem_io` 是「因为拿不到资源而排队」的请求队列。**队列空就正常提交**；不空就排到队尾，等同通道的其它 I/O 完成后由 `bdev_shared_ch_retry_io()` 重试。

### 7.5.3 交给后端

`bdev_submit_request()`（`lib/bdev/bdev.c:1637`）。**这是 bdev 层与后端之间的唯一接口点**：

```c
// lib/bdev/bdev.c:1649-1658
	/* The generic bdev layer should not pass an I/O with a dif_check_flags set that
	 * the underlying bdev does not support. Add an assert to check this.
	 */
	assert((bdev_io->type != SPDK_BDEV_IO_TYPE_WRITE &&
		bdev_io->type != SPDK_BDEV_IO_TYPE_READ) ||
	       ((bdev_io->u.bdev.dif_check_flags & bdev->dif_check_flags) ==
		bdev_io->u.bdev.dif_check_flags));
	bdev->fn_table->submit_request(ioch, bdev_io);
}
```

一行 `bdev->fn_table->submit_request(ioch, bdev_io);` 交出去。注意 `in_submit_request` 这个标志：它在 `bdev_io_do_submit()` 里置位（`:3002`），清除前如果完成回调回来了，bdev 层会把完成**推迟**（见 7.5.4）。

后端这边，NVMe 的 `bdev_nvme_submit_request()`（`module/bdev/nvme/bdev_nvme.c:3591`）：

```c
// module/bdev/nvme/bdev_nvme.c:3606-3619
	nbdev_io->io_path = bdev_nvme_find_io_path(nbdev_ch);
	if (spdk_unlikely(!nbdev_io->io_path)) {
		if (!bdev_nvme_io_type_is_admin(bdev_io->type)) {
			bdev_nvme_io_complete(nbdev_io, -ENXIO);
			return;
		}
		/* Admin commands do not use the optimal I/O path.
		 * Simply fall through even if it is not found.
		 */
	}
	_bdev_nvme_submit_request(nbdev_ch, bdev_io);
}
```

它先选一条「最优 I/O 路径」（多路径 NVMe 场景下有多个 qpair 可选），然后 `_bdev_nvme_submit_request()` 按 I/O 类型分派（`:3415`）：`SPDK_BDEV_IO_TYPE_READ` → `bdev_nvme_readv()`（`:3427`），`SPDK_BDEV_IO_TYPE_WRITE` → `bdev_nvme_writev()`（`:3444`）。`bdev_nvme_readv()`（`module/bdev/nvme/bdev_nvme.c:8876`）最终落到 `spdk_nvme_ns_cmd_read_iov()`（`:8898`）—— **这就是 05、06 章那条 NVMe 链路了**。

**从 bdev 到 NVMe 只隔了一个函数指针。** 中间所有拆分、对齐、QoS、内存域处理，NVMe 后端一概不知。

### 7.5.4 完成方向：反着走回来

后端拿到 NVMe 的完成队列项后调 `spdk_bdev_io_complete()`（`lib/bdev/bdev.c:8211`）：

```c
// lib/bdev/bdev.c:8210-8224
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

它做三件事：**查重** —— 状态必须还是 `PENDING`，否则 `assert(false)`（`:8217-8222`），一个 I/O 只能完成一次；**记状态** —— `bdev_io->internal.status = status`（`:8223`）；**减在途计数** —— `bdev_io_decrement_outstanding()`（`:8231`），并在 NOMEM 队列非空时唤醒重试。

然后 `bdev_io_complete()`（`:8080`）：**重入保护** —— 如果正在 `submit_request` 里，不直接调用户回调，而是 `spdk_thread_send_msg()` 推到线程消息队列（`:8086-8094`），因为用户的完成回调里经常会立刻再提交一个 I/O，直接回调会造成无限递归；再统计延迟（`:8096-8097`）、更新直方图（`:8103-8111`）和 I/O 统计（`:8113`）。

最后 `_bdev_io_complete()`（`:8063`）调用户回调：

```c
// lib/bdev/bdev.c:8071-8077
	assert(bdev_io->internal.cb != NULL);
	assert(spdk_get_thread() == spdk_bdev_io_get_thread(bdev_io));
	bdev_io->internal.cb(bdev_io, bdev_io->internal.status == SPDK_BDEV_IO_STATUS_SUCCESS,
			     bdev_io->internal.caller_ctx);
}
```

**这里有一个硬断言**：`assert(spdk_get_thread() == spdk_bdev_io_get_thread(bdev_io));`（`:8073`）—— **完成回调必须跑在提交 I/O 的那个线程上**。这是 io channel 设计的兑现，也是下一节要讲的东西。

### 7.5.5 整条链

```
提交：spdk_bdev_readv_blocks() (6153) → bdev_readv_blocks_with_md() (6100) → _bdev_io_submit_ext()
 (4012) → bdev_io_submit() (3852) → _bdev_io_submit() (3735) → bdev_io_do_submit() (2973)
 → bdev_submit_request() (1637) → fn_table->submit_request() → bdev_nvme_submit_request()
 (module/bdev/nvme/bdev_nvme.c:3591) → spdk_nvme_ns_cmd_read_iov() (:8898)
完成：spdk_bdev_io_complete() (8211) → bdev_io_complete() (8080) → _bdev_io_complete() (8063) → 用户回调
（括号里是 lib/bdev/bdev.c 的行号，除注明 bdev_nvme.c 的两处）
```

## 7.6 io channel：为什么必须绑线程

`spdk_bdev_get_io_channel()`（`lib/bdev/bdev.c:5271`）只有一行：

```c
// lib/bdev/bdev.c:5270-5274
struct spdk_io_channel *
spdk_bdev_get_io_channel(struct spdk_bdev_desc *desc)
{
	return spdk_get_io_channel(__bdev_to_io_dev(spdk_bdev_desc_get_bdev(desc)));
}
```

它转手调 `spdk_get_io_channel()`（`lib/thread/thread.c:2359`），那个函数按**「线程 × 设备」**找 channel：找到了就把引用计数加一并返回（`lib/thread/thread.c:2389-2404`），找不到才 `calloc` 一个新的。**同一个线程对同一个设备，永远拿到同一个 channel；不同线程拿到不同的 channel。**

为什么这是正确性要求？

1. **channel 里存的是无锁的 per-thread 状态** —— bdev_io 缓存（`bdev_channel_get_io()`，`lib/bdev/bdev.c:2688`）、在途 I/O 链表、锁区间链表，都不需要加锁
2. **后端的 channel 往往绑着硬件资源** —— NVMe 后端的 `bdev_nvme_get_io_channel()`（`module/bdev/nvme/bdev_nvme.c:4024`）拿的是 qpair，qpair 里的 tracker 数组是**单消费者**的
3. **完成回调必须在原线程** —— 前面那个断言 `assert(spdk_get_thread() == spdk_bdev_io_get_thread(bdev_io));`（`lib/bdev/bdev.c:8073`）就靠这个

bdev 层自己建 channel 时第一件事也是问后端要一个 —— `bdev_channel_create()`（`lib/bdev/bdev.c:4549`）里 `ch->channel = bdev->fn_table->get_io_channel(bdev->ctxt);`（`:4559`）。

> **实践含义**：在多线程应用里，**每个线程都要自己 `spdk_bdev_get_io_channel()`**，拿到的是自己的 channel。用别的线程的 channel 提交 I/O 是错的。

## 7.7 零拷贝与 iov

bdev 层对数据缓冲区**原则上不碰**。`u.bdev.iovs` 指向的就是用户给的 `struct iovec *`（`lib/bdev/bdev.c:6123`），从入口一路传到后端，中间只读不改。后端拿到后自己决定怎么用 —— NVMe 后端把它交给 `spdk_nvme_ns_cmd_read_iov()`（`module/bdev/nvme/bdev_nvme.c:8898`），NVMe 层再决定走 PRP 还是 SGL。

**唯一的例外是「单缓冲区」快捷路径**。`spdk_bdev_io_set_buf()`（`lib/bdev/bdev.c:1031`）在 `u.bdev.iovs` 为空时，直接改用 `spdk_bdev_io` 里**内嵌的那个 `struct iovec`**（`include/spdk/bdev_module.h:1162`）：

```c
// lib/bdev/bdev.c:1035-1046
	if (bdev_io->u.bdev.iovs == NULL) {
		bdev_io->u.bdev.iovs = &bdev_io->iov;
		bdev_io->u.bdev.iovcnt = 1;
	}
	iovs = bdev_io->u.bdev.iovs;
	assert(iovs != NULL);
	assert(bdev_io->u.bdev.iovcnt >= 1);
	iovs[0].iov_base = buf;
	iovs[0].iov_len = len;
```

用户只给一个连续缓冲区时，不用自己分配 iovec 数组。读方向上还有一条：**用户没给缓冲区时，后端可以向 bdev 要一块**。`spdk_bdev_io_get_buf()`（`lib/bdev/bdev.c:2015`）在 `:2032` 调 `bdev_io_get_buf()`（`:1990`），后者在 `:2007` 调 `spdk_iobuf_get()` —— 走的正是 04 章讲的 iobuf 两级池。

## 7.8 状态码

`enum spdk_bdev_io_status`（`include/spdk/bdev_module.h:378`）一共十个值：

| 值 | 数字 | 含义 |
| --- | ---: | --- |
| `SPDK_BDEV_IO_STATUS_SUCCESS` | `1` | 成功 |
| `SPDK_BDEV_IO_STATUS_PENDING` | `0` | 还没完成（不是最终状态） |
| `SPDK_BDEV_IO_STATUS_FAILED` | `-1` | 通用失败 |
| `SPDK_BDEV_IO_STATUS_NVME_ERROR` | `-2` | NVMe 报错，细节在 `internal.error.nvme`（`cdw0` / `sct` / `sc`） |
| `SPDK_BDEV_IO_STATUS_SCSI_ERROR` | `-3` | SCSI 报错，细节在 `internal.error.scsi`（`sc` / `sk` / `asc` / `ascq`） |
| `SPDK_BDEV_IO_STATUS_NOMEM` | `-4` | **资源不够**，bdev 层会重试 |
| `SPDK_BDEV_IO_STATUS_MISCOMPARE` | `-5` | compare 操作数据不一致 |
| `SPDK_BDEV_IO_STATUS_FIRST_FUSED_FAILED` | `-6` | 融合操作（compare-and-write）第一步就失败 |
| `SPDK_BDEV_IO_STATUS_ABORTED` | `-7` | 被中止（reset、abort、通道销毁） |
| `SPDK_BDEV_IO_STATUS_AIO_ERROR` | `-8` | 异步 IO 出错，细节在 `internal.error.aio_result` |

**负数是错误，正数是成功，0 是「还没完」**。

`NOMEM` 值得单拎出来：它的语义是「**不是失败，是还没排上**」。后端返回 `-ENOMEM`（NVMe 后端：`module/bdev/nvme/bdev_nvme.c:1806-1807`）会被翻译成 `NOMEM`，bdev 层把它挂到 `shared_resource->nomem_io` 队列，等同通道的其它 I/O 完成后再重试。另外 `SPDK_MIN_BDEV_IO_STATUS`（`:399`）是给错误统计数组当长度用的（`struct spdk_bdev_io_error_stat`，`lib/bdev/bdev.c:387`），**往枚举里加新状态码时得同时更新它**。

## 7.9 本章要点回顾

1. **bdev 是「只写一遍」的抽象** —— 框架在 `lib/bdev/bdev.c`，子系统注册在 `module/event/subsystems/bdev/bdev.c`
2. **`struct spdk_bdev`（`include/spdk/bdev_module.h:427`）描述设备**：名字、块大小、块数、支持的 I/O 类型位图（`:450`）、方法表（`:710`）；而 `fn_table`（`:299`）里能力是**可选表项** —— 除了 `destruct` / `submit_request` / `io_type_supported` / `get_io_channel`，其余都可以是 NULL
3. **`struct spdk_bdev_io`（`:1147`）描述一次 I/O**：`type`（`:1152`）、内嵌 iovec（`:1162`）、参数联合体 `u`（`:1170`）、后端私有 `driver_ctx`（`:1190`）
4. **名字全局唯一** —— 红黑树 `g_bdev_mgr.bdev_names`（`lib/bdev/bdev.c:105`），`RB_INSERT` 返回非 NULL 就是重名（`:5169`）
5. **claim 管写权限，open 管使用权** —— claim 失败有 `-EPERM` / `-EINVAL` / `-EBUSY` / `-ENOTSUP` / `-ENOMEM` 五种
6. **一次读的链路**：`spdk_bdev_readv_blocks()` → `bdev_readv_blocks_with_md()` → `_bdev_io_submit_ext()` → `bdev_io_submit()` → `_bdev_io_submit()` → `bdev_io_do_submit()` → `bdev_submit_request()` → `fn_table->submit_request()`
7. **完成方向反过来**：`spdk_bdev_io_complete()` → `bdev_io_complete()` → `_bdev_io_complete()` → 用户回调；正在提交时回来的完成会被**推迟**到线程消息队列（`lib/bdev/bdev.c:8086`），避免递归
8. **io channel 按「线程 × 设备」绑定**（`lib/thread/thread.c:2389`），完成回调必须回到原线程（`lib/bdev/bdev.c:8073`）；**状态码负数是错、正数是成功**，`NOMEM` 是「排队等资源」而不是失败

## 7.10 接下来

- **08 章**：[虚拟块设备：blob、lvol 与 raid](./08-虚拟块设备blob-lvol-raid.md) ——
  这一篇讲的 `fn_table` 方法表在虚拟 bdev 上是**另一套用法**：
  blob 和 lvol 不自己发 I/O，而是把请求转手给底下的 base bdev；
  raid 则是把一个请求**拆成 N 份**发给 N 个成员盘。
  下一章讲清楚 vbdev 的三种基本形态。
