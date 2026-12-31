---
description: "blob、lvol、raid 这三个虚拟块设备怎么在下层 bdev 之上再合成一层：blob 的写时复制、lvol 的按需分配、raid 的条带与副本，外加三者的空间账与 JSON-RPC 入口。"
---

# 虚拟块设备：blob、lvol 与 raid

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：合成型 bdev 的共同模式、blob 的写时复制、lvol 的按需分配、raid 的条带与副本、三者对照与空间账、JSON-RPC 入口与叠放链路。 | 2026-12-07 |

> 这是「SPDK 源码内核」合集 L4 系列的进阶文。
>
> 上一篇（[bdev：把异构存储统一成一个接口](./07-bdev块设备抽象层.md)）讲的是 bdev 这个统一接口本身。这一篇看三个**建立在 bdev 之上的虚拟块设备** —— blob、lvol、raid。
>
> 读完之后你应该能回答：
> 1. blob、lvol、raid 三者共同的模式是什么？
> 2. blob 的 clone 为什么不拷数据？写时复制在哪个函数里发生？
> 3. lvol 的「逻辑大小」和「物理占用」为什么是两个数？
> 4. raid0 的 IO 怎么按块号分发到成员？raid1 的读和写分别怎么走？
> 5. 「blob 叠在 lvol 上再叠在 raid 上」在源码里是怎么串起来的？
>
> 本文所有行号基于 `/work/ai/cwork/spdk`（`VERSION` = `27.01.0-pre`，commit `5e718baec`）。

## 8.1 这棵树里有多少种 bdev 后端

```
$ ls module/bdev/
aio  crypto  daos  delay  error  ftl  gpt  iscsi  kvmalloc  lvol
malloc  null  nvme  ocf  passthru  raid  rbd  split  uring  virtio
xnvme  zone_block
```

按目录列出来是**二十来种**。有真设备驱动（nvme、rbd、iscsi），有纯软件后端（malloc、null、delay、error），有的是**在别的 bdev 之上再合成一层**的（lvol、raid、split、gpt、zone_block、ftl、ocf）。这一篇只讲合成型的三个：blob、lvol、raid。

> **一个容易搞反的方向**：`module/blob/bdev/` 不是「把 blobstore 暴露成 bdev」，方向是反的。8.5 节讲。

## 8.2 共同模式：合成型 bdev

三个东西的共同点：**它们自己都不是设备**。blob 不是设备，是「一块地址空间 + 一张映射表」；lvol 不是设备，是「blobstore 里划出来的一块逻辑空间」；raid 不是设备，是「几个 bdev 按某个规则拼起来的一个 bdev」。所以它们都是**在一个或多个下层 bdev 之上再合成一层**。

### 8.2.1 合成的方式：换掉 fn_table

bdev 的一切行为由一张函数表决定（`include/spdk/bdev_module.h:spdk_bdev_fn_table`）：

```c
// include/spdk/bdev_module.h:306-315
	int (*destruct)(void *ctx);

	/** Process the IO. */
	void (*submit_request)(struct spdk_io_channel *ch, struct spdk_bdev_io *);

	/** Check if the block device supports a specific I/O type. */
	bool (*io_type_supported)(void *ctx, enum spdk_bdev_io_type);

	/** Get an I/O channel for the specific bdev for the calling thread. */
	struct spdk_io_channel *(*get_io_channel)(void *ctx);
```

**合成型的做法就是：拿一张自己的 fn_table，把下层 bdev 藏在 `ctx` 里。** lvol 的表在 `module/bdev/lvol/vbdev_lvol.c:vbdev_lvol_fn_table`：

```c
// module/bdev/lvol/vbdev_lvol.c:1109-1113
static struct spdk_bdev_fn_table vbdev_lvol_fn_table = {
	.destruct		= vbdev_lvol_unregister,
	.io_type_supported	= vbdev_lvol_io_type_supported,
	.submit_request		= vbdev_lvol_submit_request,
	.get_io_channel		= vbdev_lvol_get_io_channel,
```

raid 的表在 `module/bdev/raid/bdev_raid.c:g_raid_bdev_fn_table`：

```c
// module/bdev/raid/bdev_raid.c:1281-1285
static const struct spdk_bdev_fn_table g_raid_bdev_fn_table = {
	.destruct		= raid_bdev_destruct,
	.submit_request		= raid_bdev_submit_request,
	.io_type_supported	= raid_bdev_io_type_supported,
	.get_io_channel		= raid_bdev_get_io_channel,
```

**两张表的槽位几乎一样** —— 在框架看来它们做的是同一件事：「收到一个 bdev_io，按某个规则把它变成对下层的若干次 IO」。区别只在 `submit_request` 里那套规则是什么。

### 8.2.2 blob 不在 bdev 层，它在下一层

blob 用的不是 bdev 的 fn_table，而是 blobstore 自己的一套接口 —— `struct spdk_bs_dev`（`include/spdk/blob.h:spdk_bs_dev`）：`read` / `write` / `readv` / `writev` / `unmap` / `copy` / `create_channel` …… **`spdk_bs_dev` 在 bdev 层之下，blobstore 不知道 bdev 是什么。**

```
  应用 / nvmf
  bdev 层（spdk_bdev_fn_table）         ← raid 在这里
  lvol 层（lib/lvol + module/bdev/lvol） ← lvol 横跨这一层
  blobstore 层（spdk_bs_dev）            ← blob 在这里
  普通 bdev（NVMe / 文件 / malloc …）
```

**lvol 是唯一横跨两层的**：它上半截把自己注册成 bdev（`module/bdev/lvol/vbdev_lvol.c:_create_lvol_disk` 挂上 `vbdev_lvol_fn_table`），下半截把 blobstore 的 blob 暴露出去。

## 8.3 blob（一）：blobstore 与 blob

`struct spdk_blob`（`lib/blob/blobstore.h:spdk_blob`）是「一个逻辑卷」，最要紧的字段是 `spdk_blob_id parent_id`（`lib/blob/blobstore.h:parent_id`）—— **父 blob（快照）的 id。有 parent 就意味着这个 blob 的某些块还没分开，还住在 parent 那里。这是写时复制的全部前提。**

`struct spdk_blob_store`（`lib/blob/blobstore.h:spdk_blob_store`）是「整块盘上的 blob 池」，关键字段：`struct spdk_bs_dev *dev`（`lib/blob/blobstore.h:dev`，底层设备）、`struct spdk_bit_pool *used_clusters`（`lib/blob/blobstore.h:used_clusters`，**已占用 cluster 的位池**）、`uint32_t cluster_sz`（`lib/blob/blobstore.h:cluster_sz`，分配单位，默认 1 MB）、`uint64_t total_clusters`（`lib/blob/blobstore.h:total_clusters`，**物理容量上限**）、`uint64_t num_free_clusters`。blobstore 建的时候先算清楚能分多少个 cluster（`lib/blob/blobstore.c:bs_alloc`：`bs->total_clusters = dev->blockcnt / (bs->cluster_sz / dev->blocklen)`），紧接着建位池 `spdk_bit_array_create(bs->total_clusters)`，失败就 `-ENOMEM`。

### 8.3.1 一张映射表

blob 的元数据里存着 `blob->active.clusters[]`：**下标是 blob 内部的 cluster 号，值是它在底层设备上的起始 LBA，值为 0 表示「还没分配」。** 查表在 `lib/blob/blobstore.h:bs_blob_io_unit_to_lba`：

```c
// lib/blob/blobstore.h:594-606
	shift = blob->bs->io_units_per_cluster_shift;
	assert(io_unit < blob->active.num_clusters * io_units_per_cluster);
	if (shift != 0) {
		lba = blob->active.clusters[io_unit >> shift];
	} else {
		lba = blob->active.clusters[io_unit / io_units_per_cluster];
	}
	if (lba == 0) {
		return 0;
	} else {
		return lba + io_unit % io_units_per_cluster;
	}
}
```

**这个函数是整个 blobstore 的核心**：「blob 里的第 N 个单位对应底层哪个 LBA」。**答不上来就返回 0，意思是「这一段我没数据」。** 配套的判断在 `lib/blob/blobstore.h:bs_io_unit_is_allocated`：

```c
// lib/blob/blobstore.h:645-656
static inline bool
bs_io_unit_is_allocated(struct spdk_blob *blob, uint64_t io_unit)
{
	uint64_t lba = bs_blob_io_unit_to_lba(blob, io_unit);

	if (lba == 0) {
		assert(spdk_blob_is_thin_provisioned(blob));
		return false;
	} else {
		return true;
	}
}
```

**「分配了没有」这个判断，就建立在「查出来的 LBA 是不是 0」上。** 0 是保留值 —— blobstore 的元数据区占着盘的最前面，物理第 0 个 LBA 不会被分出去。

## 8.4 blob（二）：写时复制

### 8.4.1 clone 做了什么

`spdk_bs_create_clone()`（`lib/blob/blobstore.c:spdk_bs_create_clone`）流程很短：开原 blob，**建一个空的、薄配置的 blob，然后把两者的 cluster 表换过来。** 新 blob 是薄配置：`opts.thin_provision = true`（`lib/blob/blobstore.c:bs_clone_origblob_open_cpl`）—— **起来时一个 cluster 都没分配。** 然后交换 cluster 表 —— `bs_snapshot_swap_cluster_maps()`（`lib/blob/blobstore.c:bs_snapshot_swap_cluster_maps`）：

```c
// lib/blob/blobstore.c:6648-6653
	cluster_temp = blob1->active.clusters;
	blob1->active.clusters = blob2->active.clusters;
	blob2->active.clusters = cluster_temp;

	num_allocated_clusters_temp = blob1->active.num_allocated_clusters;
	blob1->active.num_allocated_clusters = blob2->active.num_allocated_clusters;
```

**只是把两个数组的指针对调 —— 一个字节的数据都没搬。** 交换之后：原 blob 拿到 clone 的空表，clone 拿到原 blob 的满表。**clone 的表里每一项都指向原 blob 用的那些物理 LBA —— 现在 clone 和原 blob 指向同一批物理块。**

### 8.4.2 读的时候：哪边是最新的

clone 刚建好时两边数据一样，不需要判断。**关键在于 clone 被写之后**：写之前，clone 要先把要覆盖的那个 cluster **从 parent 复制出来**，这叫写时复制（copy-on-write，CoW）。

读的时候要判断：这个 io_unit 是 clone 自己的，还是 parent 的？判断函数是 `blob_calculate_lba_and_lba_count()`（`lib/blob/blobstore.c:blob_calculate_lba_and_lba_count`）：

```c
// lib/blob/blobstore.c:3000-3009
	if (!bs_io_unit_is_allocated(blob, io_unit)) {
		assert(blob->back_bs_dev != NULL);
		*lba = bs_io_unit_to_back_dev_lba(blob, io_unit);
		*lba_count = bs_io_unit_to_back_dev_lba(blob, *lba_count);
		return false;
	} else {
		*lba = bs_blob_io_unit_to_lba(blob, io_unit);
		return true;
	}
}
```

**返回值就是「这段是不是已经分开到 clone 自己名下了」。** `false` 表示「我这儿没数据，答案在 `back_bs_dev`（也就是 parent）那儿」。读路径的分叉在 `lib/blob/blobstore.c:bs_batch_read_dev`：`is_allocated` 为真就 `bs_batch_read_dev()` 读 blob 自己的物理块，为假就 `bs_batch_read_bs_dev()` 读 parent。**两条路，两个不同的设备。**

### 8.4.3 写的时候：先把 cluster 抢过来

写路径在 `bs_allocate_and_copy_cluster()`（`lib/blob/blobstore.c:bs_allocate_and_copy_cluster`），它先判断三件事：`blob->parent_id != SPDK_BLOBID_INVALID`（`lib/blob/blobstore.c:parent_id`，**我不是根 blob，背后有 parent**，需要 CoW）、`is_zeroes`（`lib/blob/blobstore.c:is_zeroes`，**parent 那块本来就是全零，不用复制，直接写**）、`can_copy`（`lib/blob/blobstore.c:can_copy`，**下层设备支持 COPY IO，设备直接拷，CPU 不参与**）。**只有这三条同时成立，才会真的分配一个 DMA buffer 当中转**。`blob_can_copy()`（`lib/blob/blobstore.c:blob_can_copy`）就是问下层：「你支不支持 `SPDK_BDEV_IO_TYPE_COPY`？」最后落到实际动作：

```c
// lib/blob/blobstore.c:2977-2986
	if (blob->parent_id != SPDK_BLOBID_INVALID && !is_zeroes) {
		if (can_copy) {
			blob_copy(ctx, op, copy_src_lba);
		} else {
			/* Read cluster from backing device */
			bs_sequence_read_bs_dev(ctx->seq, blob->back_bs_dev, ctx->buf,
						bs_dev_io_unit_to_lba(blob, blob->back_bs_dev, cluster_start_io_unit),
						bs_dev_byte_to_lba(blob->back_bs_dev, blob->bs->cluster_sz),
						blob_write_copy, ctx);
		}
```

三条路：**设备 COPY**、**CPU 读出来再写进去**、**没有 parent 直接写**（`else` 分支里的 `blob_insert_cluster_on_md_thread()`）。**中间那条的一次「读 + 写」，就是写放大的来源。** 新 cluster 从哪来？`bs_claim_cluster()`（`lib/blob/blobstore.c:bs_claim_cluster`）—— 一个位池的分配器，拿不到就返回 `UINT32_MAX`，再往上就是 `-ENOSPC`（`lib/blob/blobstore.c:bs_allocate_cluster`）。

> **一句话总结 blob 的 CoW**：**clone 时不拷数据（只换表）；写的时候才把要覆盖的那一个 cluster 拷出来。拷的粒度是 cluster（默认 1 MB），不是 block —— 改一个字节也要搬 1 MB。**

## 8.5 blob（三）：`module/blob/bdev/` 的方向是反的

`module/blob/bdev/blob_bdev.c` 里的东西，**不是**「把 blobstore 暴露成 bdev」，它做的是**反过来**：**把一个普通 bdev 包成 blobstore 能用的下层设备。** 入口是 `spdk_bdev_create_bs_dev()`（`module/blob/bdev/blob_bdev.c:spdk_bdev_create_bs_dev`），按名字打开一个 bdev，然后填出一张 `spdk_bs_dev` 的表（`blob_bdev_init()`，`module/blob/bdev/blob_bdev.c:blob_bdev_init`）。表尾巴上这几个方法最关键 —— 它们是 blobstore 在问下层问题：

```c
// module/blob/bdev/blob_bdev.c:509-516
	if (spdk_bdev_io_type_supported(bdev, SPDK_BDEV_IO_TYPE_COPY)) {
		b->bs_dev.copy = bdev_blob_copy;
	}
	b->bs_dev.get_base_bdev = bdev_blob_get_base_bdev;
	b->bs_dev.is_zeroes = bdev_blob_is_zeroes;
	b->bs_dev.is_range_valid = bdev_blob_is_range_valid;
	b->bs_dev.translate_lba = bdev_blob_translate_lba;
}
```

**`is_zeroes` / `is_range_valid` / `translate_lba`** —— 「你这块是不是全零」「这个范围还有效吗」「这个 LBA 翻译过去是多少」。

反过来，**blob 当下层用**是另一套：`lib/blob/blob_bs_dev.c` 的 `bs_create_blob_bs_dev()`（`lib/blob/blob_bs_dev.c:bs_create_blob_bs_dev`）把一个 blob 包成**只读**的 `spdk_bs_dev` —— 写是指向 `-EPERM` 的（`lib/blob/blob_bs_dev.c:spdk_bs_dev`）。谁在用它？快照流程（`lib/blob/blobstore.c:bs_snapshot_newblob_sync_cpl`）：**快照做完之后，原 blob 的下层就变成了这个只读的快照 blob。这就是「parent」的物理形态。**

## 8.6 lvol（一）：lvol store 与 lvol

lvol 站在 blobstore 上面：**lvol store**（`struct spdk_lvol_store`，`include/spdk_internal/lvolstore.h:spdk_lvol_store`）是一个 blobstore 加一个名字和一堆卷；**lvol**（`struct spdk_lvol`，`include/spdk_internal/lvolstore.h:spdk_lvol`）是 blobstore 里的一个 blob 加上 bdev 身份：

```c
// include/spdk_internal/lvolstore.h:109-117
struct spdk_lvol {
	struct spdk_lvol_store		*lvol_store;
	struct spdk_blob		*blob;
	spdk_blob_id			blob_id;
	char				unique_id[SPDK_LVOL_UNIQUE_ID_MAX];
	char				name[SPDK_LVOL_NAME_MAX];
	struct spdk_uuid		uuid;
	char				uuid_str[SPDK_UUID_STRING_LEN];
	struct spdk_bdev		*bdev;
```

**`struct spdk_blob *blob` 是关键 —— lvol 就是 blob。lvol 没有自己的存储格式，它就是 blobstore 里的一个 blob，只不过额外注册了一个 bdev 出来给外面用。** store 那边有 `bs_dev`（底层设备）、`blobstore`、`super_blob`（store 自己的元数据 blob）、`lvols` 链表。

`spdk_lvs_init()`（`lib/lvol/lvol.c:spdk_lvs_init`）拿一个 `spdk_bs_dev` 建 blobstore（`lib/lvol/lvol.c:spdk_bs_init` 调 `spdk_bs_init()` —— **在下层设备上格式化出一套 blobstore 元数据**）。然后每个 lvol 注册成一个 bdev，`_create_lvol_disk()`（`module/bdev/lvol/vbdev_lvol.c:_create_lvol_disk`）里算容量：

```c
// module/bdev/lvol/vbdev_lvol.c:1186-1193
	bdev = &lvol_bdev->bdev;
	bdev->name = lvol->unique_id;
	bdev->product_name = "Logical Volume";
	bdev->blocklen = spdk_bs_get_io_unit_size(lvol->lvol_store->blobstore);
	total_size = spdk_blob_get_num_clusters(lvol->blob) *
		     spdk_bs_get_cluster_size(lvol->lvol_store->blobstore);
	assert((total_size % bdev->blocklen) == 0);
	bdev->blockcnt = total_size / bdev->blocklen;
```

**`total_size` 用的是 `spdk_blob_get_num_clusters()`（逻辑 cluster 数），不是已分配的 cluster 数。这就是「逻辑大小 vs 物理占用」分开的第一个地方。**

## 8.7 lvol（二）：按需分配

`spdk_lvol_create()`（`lib/lvol/lvol.c:spdk_lvol_create`）：

```c
// lib/lvol/lvol.c:1211-1215
	req->lvol = lvol;
	spdk_blob_opts_init(&opts, sizeof(opts));
	opts.thin_provision = thin_provision;
	opts.num_clusters = spdk_divide_round_up(sz, spdk_bs_get_cluster_size(bs));
	opts.clear_method = lvol->clear_method;
```

**`opts.num_clusters = spdk_divide_round_up(sz, cluster_size)` —— 用户要多大就声明多少个 cluster。但这只是「声明」。** `thin_provision` 为真时，这个 blob 起来是空的（`active.clusters[]` 全是 0，一个物理块都没占）。

**空间是写的时候才拿的。** 写路径 `blob_request_submit_op_single()`（`lib/blob/blobstore.c:blob_request_submit_op_single`）分两路：`is_allocated` 为真就直接写，为假就「先分配，再写」—— 后者走的是另一条分支：

```c
// lib/blob/blobstore.c:3261-3270
		} else {
			/* Queue this operation and allocate the cluster */
			spdk_bs_user_op_t *op;

			op = bs_user_op_alloc(_ch, &cpl, op_type, blob, payload, 0, offset, length);
			if (!op) {
				cb_fn(cb_arg, -ENOMEM);
				return;
			}
```

**这就是精简池的全部秘密：「没分配」不是一个错误状态，而是一个正常状态**，它触发的是「分配 + 写」两步走（`bs_allocate_and_copy_cluster()`）。三个数在源码里是分开的：**逻辑 cluster 数** `spdk_blob_get_num_clusters()`（`lib/blob/blobstore.c:spdk_blob_get_num_clusters`）、**已分配 cluster 数** `spdk_blob_get_num_allocated_clusters()`（`lib/blob/blobstore.c:spdk_blob_get_num_allocated_clusters`）、**store 里空闲的** `spdk_bs_free_cluster_count()`（`lib/blob/blobstore.c:spdk_bs_free_cluster_count`）。

**一个 lvol 声明 100 GB，物理上可能只占了几 GB。差值是「还没写过的空洞」。** 空洞什么时候回收？`SPDK_BLOB_UNMAP` 路径（`lib/blob/blobstore.c:blob_request_submit_op_single`）：如果这一段正好是整个 cluster，就把它还回位池（`bs_release_cluster()`，`lib/blob/blobstore.c:bs_release_cluster`）。

## 8.8 raid（一）：层次结构

`struct raid_bdev`（`module/bdev/raid/bdev_raid.h:raid_bdev`）里关键字段：`struct spdk_bdev bdev`（`module/bdev/raid/bdev_raid.h:bdev`，注册进 bdev 层的那一个）、`struct raid_base_bdev_info *base_bdev_info`（`module/bdev/raid/bdev_raid.h:base_bdev_info`，**每个下层 bdev 一项**）、`uint32_t strip_size`（`module/bdev/raid/bdev_raid.h:strip_size`，条带大小，单位是块）、`uint32_t strip_size_shift`（`module/bdev/raid/bdev_raid.h:strip_size_shift`，**条带大小的 log2**）、`enum spdk_bdev_raid_state state`、`uint8_t num_base_bdevs`。**`strip_size_shift` 是条带大小的 log2 —— 用移位代替除法，让分发逻辑走位运算。**

raid 不是一个模块，是**一层框架 + 若干 level**。level 枚举在 `include/spdk/module/bdev/raid.h:spdk_bdev_raid_level`：`RAID0`（0）、`RAID1`（1）、`RAID5F`（95）、`CONCAT`（99）。**每个 level 一个独立源文件。** raid1 的描述符：

```c
// module/bdev/raid/raid1.c:619-623
static struct raid_bdev_module g_raid1_module = {
	.level = SPDK_BDEV_RAID_LEVEL_RAID1,
	.base_bdevs_min = 2,
	.base_bdevs_constraint = {CONSTRAINT_MIN_BASE_BDEVS_OPERATIONAL, 1},
	.memory_domains_supported = true,
```

**`base_bdevs_min = 2`** —— 至少两个成员。**`base_bdevs_constraint = {CONSTRAINT_MIN_BASE_BDEVS_OPERATIONAL, 1}`** —— **最少要有一个成员活着，数组才能工作。**

框架只做三件事：找到 level 对应的模块、open 下层 bdev、把 IO 交给模块的 `submit_rw_request`。入口是 `raid_bdev_submit_request()`（`module/bdev/raid/bdev_raid.c:raid_bdev_submit_request`）：读先 `spdk_bdev_io_get_buf()` 拿缓冲区，写直接下发。条带大小的校验在 `_raid_bdev_create()`（`module/bdev/raid/bdev_raid.c:_raid_bdev_create`）：**raid1 不允许有条带大小**（它是整块复制）；**别的 level 的条带大小必须是 2 的幂**，因为分发时要用移位。

## 8.9 raid（二）：条带与副本

### 8.9.1 raid0 条带

`raid0_submit_rw_request()`（`module/bdev/raid/raid0.c:raid0_submit_rw_request`）：

```c
// module/bdev/raid/raid0.c:92-107
	start_strip = raid_io->offset_blocks >> raid_bdev->strip_size_shift;
	end_strip = (raid_io->offset_blocks + raid_io->num_blocks - 1) >>
		    raid_bdev->strip_size_shift;
	if (start_strip != end_strip && raid_bdev->num_base_bdevs > 1) {
		assert(false);
		SPDK_ERRLOG("I/O spans strip boundary!\n");
		raid_bdev_io_complete(raid_io, SPDK_BDEV_IO_STATUS_FAILED);
		return;
	}

	pd_strip = start_strip / raid_bdev->num_base_bdevs;
	pd_idx = start_strip % raid_bdev->num_base_bdevs;
	offset_in_strip = raid_io->offset_blocks & (raid_bdev->strip_size - 1);
	pd_lba = (pd_strip << raid_bdev->strip_size_shift) + offset_in_strip;
	pd_blocks = raid_io->num_blocks;
	base_info = &raid_bdev->base_bdev_info[pd_idx];
```

四步：`start_strip = offset_blocks >> shift`（第几条带）→ `pd_idx = start_strip % num_base_bdevs`（**哪个成员**）→ `offset_in_strip = offset_blocks & (strip_size - 1)`（条带内偏移）→ `pd_lba = (pd_strip << shift) + offset_in_strip`（**物理 LBA**）。

> **注意那个 `assert(false)`**：「一次 IO 不能跨条带边界」（多成员 raid0 下），跨了直接失败。**上层要跨条带，得由 bdev 层按 `optimal_io_boundary` 拆开** —— 这正是 `raid0_start()` 里设 `bdev->optimal_io_boundary = raid_bdev->strip_size` 的原因（`module/bdev/raid/raid0.c:raid0_start`）。

容量在 `raid0_start()`（`module/bdev/raid/raid0.c:raid0_start`）里算：先取所有成员的最小 blockcnt，向下取整到条带边界，再乘成员数 `num_base_bdevs`（`module/bdev/raid/raid0.c:num_base_bdevs`）。**上层容量 = 最小成员容量 × 成员数，成员大小不一样时多的那部分直接被砍掉。** 条带 raid 不增加容量，它换来的是并行度 —— 不同条带落在不同成员上，可以同时发。

### 8.9.2 raid1 副本

**读只发一份。** `raid1_submit_read_request()`（`module/bdev/raid/raid1.c:raid1_submit_read_request`）先选成员，选法在 `raid1_channel_next_read_base_bdev()`（`module/bdev/raid/raid1.c:raid1_channel_next_read_base_bdev`）：**选「在途读块数最少」的那个** —— **这就是负载均衡，读被摊到所有成员上。** 选中之后 `raid_io->base_bdev_io_submitted = idx`（`module/bdev/raid/raid1.c:base_bdev_io_submitted`），**不是两份都读。**

**写发 N 份。** `raid1_submit_write_request()`（`module/bdev/raid/raid1.c:raid1_submit_write_request`）：

```c
// module/bdev/raid/raid1.c:286-294
	if (raid_io->base_bdev_io_submitted == 0) {
		raid_io->base_bdev_io_remaining = raid_bdev->num_base_bdevs;
		raid_bdev_io_set_default_status(raid_io, SPDK_BDEV_IO_STATUS_FAILED);
	}

	raid1_init_ext_io_opts(&io_opts, raid_io);
	for (idx = raid_io->base_bdev_io_submitted; idx < raid_bdev->num_base_bdevs; idx++) {
		base_info = &raid_bdev->base_bdev_info[idx];
		base_ch = raid_bdev_channel_get_base_channel(raid_io->raid_ch, idx);
```

**`base_bdev_io_remaining = num_base_bdevs` —— 每个成员都要完成，才算这次 IO 完成。** 计数逻辑在 `raid_bdev_io_complete_part()`（`module/bdev/raid/bdev_raid.c:raid_bdev_io_complete_part`）：**最后一次部分完成时才真正回调上层，状态取「最后一个报上来的状态」，默认是 FAILED，任何一份成功都不会把它翻回 SUCCESS。** 而某个成员掉了（`base_ch == NULL`）就跳过它，**但这一份 IO 仍算失败。**

> **所以 raid1 的写是「全有或全无」**：**一个成员失败，整个 IO 报失败，数据可能已经写进了一半的成员。** 副本模式没有「部分成功」的语义 —— 这也是 raid1 需要重建进程（`submit_process_request`）的原因。

## 8.10 三者对照

| 维度 | **blob** | **lvol** | **raid** |
| --- | --- | --- | --- |
| **在哪一层** | blobstore 层（`spdk_bs_dev` 之下） | 横跨 blobstore 与 bdev | bdev 层 |
| **核心结构** | `struct spdk_blob`（`lib/blob/blobstore.h:spdk_blob`） | `struct spdk_lvol`（`include/spdk_internal/lvolstore.h:spdk_lvol`） | `struct raid_bdev`（`module/bdev/raid/bdev_raid.h:raid_bdev`） |
| **合成了几层** | blobstore 本身 = 1 层（映射表） | blobstore + blob = **2 层** | **1 层**（多个下层拼一个） |
| **下层是什么** | 一个 `spdk_bs_dev`（普通 bdev 包的） | 一个 blobstore | **多个 bdev** |
| **数据在哪** | 下层设备的物理 LBA，映射表记在哪 | 同一个 blobstore 的 cluster | 每个成员各一份 |
| **要写时复制吗** | **clone / 快照要** | **要**（未分配的块不存在） | **副本要**（写在所有成员上） |
| **逻辑大小 / 物理占用** | `num_clusters` vs `num_allocated_clusters` | **分开**（精简池的本质） | 条带：相同；副本：**乘 N** |
| **失败语义** | 分配不到 cluster → `-ENOSPC` | 同 blob | 副本：**全有或全无** |
| **公开 RPC** | **没有**（只能走 C API 或 lvol） | `bdev_lvol_create` 等 | `bdev_raid_create` 等 |

**最值得记的一条**：**lvol 的空间账和 blob 的空间账是同一套** —— 同一个 blobstore、同一个位池、同一个 cluster 分配器。lvol 只是给 blob 换了个名字并注册了个 bdev。

## 8.11 空间账与写放大

**lvol：逻辑大小 ≠ 物理占用。** 声明见 `lib/lvol/lvol.c:spdk_lvol_create`；实占是「写一个 cluster 才占一个 cluster」；`SPDK_BLOB_UNMAP` 一个完整 cluster 就把它还回位池（`lib/blob/blobstore.c:blob_request_submit_op_single`）。代价是 store 的 `total_clusters` 是硬上限（`lib/blob/blobstore.c:bs_alloc`）—— **声明总量超过它就会 `-ENOSPC`。**

**blob clone：共享是免费的，分离是要钱的。** clone 本身只换表，零拷贝；clone 被写时，被写的那一个 cluster 要从 parent 复制出来，**粒度 = cluster = 默认 1 MB**。下层支持 COPY IO 时（`blob_can_copy()`，`lib/blob/blobstore.c:blob_can_copy`）**设备直接拷，CPU 不参与搬数据**。

**raid：副本就是乘 N。** raid0 容量 = 最小成员 × 成员数，**空间不涨**；raid1 每个成员存全量，**空间乘 N，写也是每次写 N 份**。

> **一句话对照**：**blob 的放大是「粒度问题」（1 MB 对 1 字节）；raid1 的放大是「份数问题」（写 N 遍）；lvol 不产生写放大，但会产生「空洞」（没写的块不占空间）。**

## 8.12 实践：JSON-RPC 与叠放链路

四组 RPC，位置都在源码里：**`bdev_malloc_create`** —— `module/bdev/malloc/bdev_malloc_rpc.c:rpc_bdev_malloc_create`，造一个内存盘；**`bdev_lvol_create_lvstore`** —— `module/bdev/lvol/vbdev_lvol_rpc.c:rpc_bdev_lvol_create_lvstore`，在某个 bdev 上建一个 lvol store；**`bdev_lvol_create`** —— `module/bdev/lvol/vbdev_lvol_rpc.c:rpc_bdev_lvol_create`，在 store 里建一个卷（**`size_in_mib` 是逻辑大小，`thin_provision` 决定要不要一上来就占满**）；**`bdev_raid_create`** —— `module/bdev/raid/bdev_raid_rpc.c:rpc_bdev_raid_create`，建一个 raid bdev（**`strip_size_kb` 是条带大小，`base_bdevs` 是成员名单，`raid_level` 是 0/1/95/99**）。

**blob 没有 RPC** —— 整个 SPDK 树里搜 `SPDK_RPC_REGISTER`，blobstore 一条都没有。**blob 只能通过 C API 用，或者经由 lvol（lvol store 内部就是 blobstore）。**

### 8.12.1 一条链路怎么叠

```
   应用 / nvmf
        │  spdk_bdev_read_blocks()
        ▼
   lvol 的 bdev            module/bdev/lvol/vbdev_lvol.c
        │  submit_request → spdk_blob_io_readv_ext()
        ▼
   blobstore 的 blob        lib/blob/blobstore.c
        │  active.clusters[] 查表；未分配的 → back_bs_dev
        ▼
   blobstore 的下层 bs_dev  module/blob/bdev/blob_bdev.c
        │  bdev → bs_dev 适配
        ▼
   raid bdev（可选）        module/bdev/raid/
        │  submit_request → 条带分发
        ▼
   NVMe / 文件 / …
```

**关键的一环是 `module/blob/bdev/blob_bdev.c` 的适配**：它把「raid bdev」包装成 blobstore 能用的 `spdk_bs_dev`，于是 blobstore 根本不知道底下是 raid。**反过来也行**：raid 的成员可以是 lvol 的 bdev（`bdev_raid_create` 的 `base_bdevs` 里填 lvol 的名字就行）。**所以层与层之间没有固定顺序 —— 唯一的要求是每层都能把自己的下层包装成上一层认识的接口。**

### 8.12.2 从下往上建起来的实际步骤

1. `bdev_malloc_create` → N0、N1（或直接用 NVMe 命名空间）。
2. `bdev_raid_create` → RAID0(N0, N1)（可选）。
3. `bdev_lvol_create_lvstore` → LVS(RAID0)，**在 raid 上建 blobstore**。
4. `bdev_lvol_create` → LVOL1、LVOL2，在 lvs 里切卷。

**第 3 步就是「blob 叠在 raid 上」** —— `bdev_lvol_create_lvstore` 内部会调 `spdk_bdev_create_bs_dev_ext()`（`module/bdev/lvol/vbdev_lvol.c:spdk_bdev_create_bs_dev_ext`）把 RAID0 那个 bdev 包成 `spdk_bs_dev`，再交给 `spdk_lvs_init()`（`lib/lvol/lvol.c:spdk_lvs_init`）去格式化 blobstore。

## 8.13 本章要点回顾

1. **blob / lvol / raid 都是「合成型 bdev」** —— 在下层 bdev 之上再合成一层，靠换掉 `spdk_bdev_fn_table` 实现。
2. **blob 在 blobstore 层**，接口是 `spdk_bs_dev`（`include/spdk/blob.h:spdk_bs_dev`）；**lvol 横跨两层**；raid 在 bdev 层。
3. **`module/blob/bdev/` 的方向是反的** —— 它把普通 bdev 包成 `spdk_bs_dev` 给 blobstore 用；反过来（blob 当下层）是 `lib/blob/blob_bs_dev.c` 的**只读**版本。
4. **blob 的 CoW：clone 时只换 cluster 表（`lib/blob/blobstore.c:bs_snapshot_swap_cluster_maps`），零拷贝；写的时候才把那个 cluster 从 parent 复制出来**（`lib/blob/blobstore.c:bs_allocate_and_copy_cluster`），**粒度是 cluster（默认 1 MB）**。
5. **读的时候靠 `bs_io_unit_is_allocated()` 判断「数据在我这儿还是 parent 那儿」**（`lib/blob/blobstore.h:bs_io_unit_is_allocated`），分叉在 `lib/blob/blobstore.c:blob_request_submit_op_single`。
6. **lvol 就是 blobstore 里的一个 blob**；**精简池的本质是「没分配不等于错」** —— 写到一个未分配的块会先触发 `bs_allocate_and_copy_cluster()`。
7. **lvol 的逻辑大小与物理占用是两个数**：`num_clusters` vs `num_allocated_clusters`（`lib/blob/blobstore.c:spdk_blob_get_num_clusters` / `lib/blob/blobstore.c:spdk_blob`）。
8. **raid 是框架 + 若干 level 模块**，level 枚举在 `include/spdk/module/bdev/raid.h:spdk_bdev_raid_level`。
9. **raid0 的分发是四步移位/取模**（`module/bdev/raid/raid0.c:raid0_submit_rw_request`），**一次 IO 不许跨条带**；**raid1 读只发一份、写发 N 份**，**写是「全有或全无」**（`module/bdev/raid/bdev_raid.c:raid_bdev_io_complete_part`）。
10. **blob 没有 JSON-RPC**；lvol 和 raid 有（`bdev_lvol_create`、`bdev_raid_create`）。

## 8.14 接下来

- **L5 阶段的第一篇**：SPDK 的网络出口 socket 抽象层。到这里存储侧的地基（bdev → blob → lvol → raid）已经铺完，下一篇转向网络侧 —— 同一套「一层接口 + 一张函数表」的手法，在 socket 上是怎么再用一遍的。见 [socket 抽象层与网络出口](../../L5-network/learning-path/09-socket抽象层与网络出口.md)。
