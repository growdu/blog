---
description: "swap 的完整往返：swp_entry 怎么编码成 PTE、folio_alloc_swap 怎么占槽、swap_writeout 怎么攒批提交到块层、do_swap_page 换入走同步还是预读、zram 与 zswap 各站在哪一环。"
---

# swap：换出换入怎么落到盘上

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | swap 的换出与换入全链路：`swp_entry` 的编码与 PTE 表示、`struct swap_info_struct` 的字段含义、`folio_alloc_swap` 分配槽位、swap table 取代 XArray swap cache、`swap_writeout` 到块层的批量提交、`struct swap_ops` 的两条后端、`do_swap_page` 的换入分支与两种预读、`swapon` / `swapoff` 的动作、zram 与 zswap 的位置、抖动的观测方法，以及 v7.4 相对老文章的改动。全部行号与函数名取自 `/work/ai/cwork/linux-v7.4-rc3`。 | 2026-12-07 |

> 目标：把「一个匿名页从内存到盘上、再从盘上回到内存」拆到函数与字段这一层。读完你应该能回答：
>
> - 一个 swap 槽在内核里用什么表示，它怎么塞进一个 PTE？
> - `folio_alloc_swap` 拿到槽位之后，swap cache 里存的是什么？
> - `swap_writepage` 去哪了，现在换出是怎么提交到块层的？
> - 换入时 `swapin_sync` 与 `swapin_readahead` 分别在什么条件下走？
> - `swapon` 与 `swapoff` 各自做了哪几件事，`swapoff` 为什么要扫所有进程？
> - zram 和 zswap 都不落盘，它们分别站在这条链的哪一环？
> - 「抖动」在 `/proc` 与 taskstats 里怎么看出来？
>
> 行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`）。

## 20.1 先看现场

```bash
cat /proc/swaps
swapon --show
grep -E 'Swap(Total|Free|Cached)' /proc/meminfo
```

`/proc/swaps` 每行是一个 swap 设备（分区或文件），带类型、优先级和已用量。

`SwapCached` 是 swap cache 里的页数 —— 这些页**同时**在内存里和 swap 上，
换入路径不用读盘就能直接拿。

`/proc/swaps` 的输出由 `mm/swapfile.c:swap_show` 的 `swap_show` 打印
（注册在 `mm/swapfile.c:swaps_op` 的 `swaps_op` 上），`swapon -s` 读的就是同一个文件。

## 20.2 寻址：一个 swap 槽就是一个 swp_entry

swap 的寻址单位是「槽」（slot）。一个槽用 `swp_entry_t` 表示 ——
高几位是**哪个 swap 设备**（type），低几位是**设备内的第几页**（offset）：

```
// include/linux/swapops.h:82-121
/*
 * Store a type+offset into a swp_entry_t in an arch-independent format
 */
static inline swp_entry_t swp_entry(unsigned long type, pgoff_t offset)
{
	swp_entry_t ret;

	ret.val = (type << SWP_TYPE_SHIFT) | (offset & SWP_OFFSET_MASK);
	return ret;
}

/*
 * Extract the `type' field from a swp_entry_t.  The swp_entry_t is in
 * arch-independent format
 */
static inline unsigned swp_type(swp_entry_t entry)
{
	return (entry.val >> SWP_TYPE_SHIFT);
}

/*
 * Extract the `offset' field from a swp_entry_t.  The swp_entry_t is in
 * arch-independent format
 */
static inline pgoff_t swp_offset(swp_entry_t entry)
{
	return entry.val & SWP_OFFSET_MASK;
}

/*
 * Convert the arch-independent representation of a swp_entry_t into the
 * arch-dependent pte representation.
 */
static inline pte_t swp_entry_to_pte(swp_entry_t entry)
{
	swp_entry_t arch_entry;

	arch_entry = __swp_entry(swp_type(entry), swp_offset(entry));
	return __swp_entry_to_pte(arch_entry);
}
```

`swp_entry` 负责拼，`swp_type` / `swp_offset` 负责拆，`swp_entry_to_pte` 负责把它
转成架构相关的 PTE 格式。这一层是「与架构无关的中间表示」，
每个架构再用自己的 `__swp_entry_to_pte` 落到具体的位布局上。

`type` 是**设备编号**，不是分区号 —— 系统里第几个被 `swapon` 上去的 swap 设备就是几。
所以 `swapoff` 再 `swapon` 一次，`type` 就会变。

### 20.2.1 PTE 里的新说法：softleaf

这棵树正在把「PTE 里非 present 的那一类条目」抽象成一个新类型 `softleaf_t`，
swap entry 只是其中一种：

```
// include/linux/leafops.h:19-35
enum softleaf_type {
	/* Fundamental types. */
	SOFTLEAF_NONE,
	SOFTLEAF_SWAP,
	/* Migration types. */
	SOFTLEAF_MIGRATION_READ,
	SOFTLEAF_MIGRATION_READ_EXCLUSIVE,
	SOFTLEAF_MIGRATION_WRITE,
	/* Device types. */
	SOFTLEAF_DEVICE_PRIVATE_READ,
	SOFTLEAF_DEVICE_PRIVATE_WRITE,
	SOFTLEAF_DEVICE_EXCLUSIVE,
	/* H/W posion types. */
	SOFTLEAF_HWPOISON,
	/* Marker types. */
	SOFTLEAF_MARKER,
};
```

迁移条目（`SOFTLEAF_MIGRATION_*`）、设备私有内存条目
（`SOFTLEAF_DEVICE_PRIVATE_*`，GPU 的 HMM 用）、硬件毒页（`SOFTLEAF_HWPOISON`）
和 marker 都在同一个枚举里。

`softleaf_from_pte`（`include/linux/leafops.h:softleaf_from_pte`）负责从 PTE 反解出这个抽象，
`do_swap_page` 的开头就是靠它分流的（见 20.9）。

老文章里「PTE 里存 swap entry」这句话还成立，但**类型名已经换了**，
而且它不再只表示 swap。

## 20.3 swap 设备在内存里长什么样

每个 swap 设备对应一个 `struct swap_info_struct`：

```
// include/linux/swap.h:236-273
struct swap_info_struct {
	struct percpu_ref users;	/* indicate and keep swap device valid. */
	unsigned long	flags;		/* SWP_USED etc: see above */
	signed short	prio;		/* swap priority of this type */
	struct plist_node list;		/* entry in swap_active_head */
	signed char	type;		/* strange name for an index */
	unsigned int	max;		/* size of this swap device */
	struct swap_cluster_info *cluster_info; /* array, one entry per cluster */
	struct list_head free_clusters; /* free clusters list */
	struct list_head full_clusters; /* full clusters list */
	struct list_head nonfull_clusters[SWAP_NR_ORDERS];
					/* list of cluster that contains at least one free slot */
	struct list_head frag_clusters[SWAP_NR_ORDERS];
					/* list of cluster that are fragmented or contented */
	unsigned int pages;		/* total of usable pages of swap */
	atomic_long_t inuse_pages;	/* number of those currently in use */
	struct swap_sequential_cluster *global_cluster; /* Use one global cluster for rotating device */
	spinlock_t global_cluster_lock;	/* Serialize usage of global cluster */
	struct rb_root swap_extent_root;/* root of the swap extent rbtree */
	struct block_device *bdev;	/* swap device or bdev of swap file */
	struct file *swap_file;		/* seldom referenced */
	struct completion comp;		/* seldom referenced */
	spinlock_t lock;		/*
					 * protect map scan related fields like
					 * inuse_pages and all cluster lists.
					 * Other fields are only changed
					 * at swapon/swapoff, so are protected
					 * by swap_lock. changing flags need
					 * hold this lock and swap_lock. If
					 * both locks need hold, hold swap_lock
					 * first.
					 */
	struct work_struct discard_work; /* discard worker */
	struct work_struct reclaim_work; /* reclaim worker */
	struct list_head discard_clusters; /* discard clusters list */
	struct plist_node avail_list;   /* entry in swap_avail_head */
	const struct swap_ops *ops;
};
```

挑几个字段说：

| 字段 | 含义 |
| --- | --- |
| `type` | 设备编号，也就是 `swp_entry` 里那个 type |
| `prio` / `list` / `avail_list` | 优先级。多个 swap 设备时按优先级从高到低用 |
| `max` / `pages` | 槽总数 / 可用槽数（`pages = max - 1`，第 0 页被 swap 头占了） |
| `cluster_info` | 每个 cluster 一个 `swap_cluster_info`，管这批槽的分配与状态 |
| `free_clusters` / `full_clusters` / `nonfull_clusters[]` | 空闲、已满、非满三类 cluster 链 |
| `inuse_pages` | 当前在用的槽数 |
| `bdev` / `swap_file` | 块设备，或 swap 文件对应的 `struct file` |
| `ops` | 这棵树新加的：后端操作表（见 20.8） |
| `swap_extent_root` | 槽号到磁盘扇区的映射，红黑树 |

`max` 与 `pages` 那个 `max - 1` 的关系在 `swapon` 里被显式校验过：
`si->pages != si->max - 1` 就报 `swap:%u != (max:%u - 1)` 并返回 `-EINVAL`
（`mm/swapfile.c:SYSCALL_DEFINE2`）。

第 0 页存的是 `union swap_header`，`mkswap` 写在上面的签名和坏页表就在那里。

## 20.4 换出第一步：folio_alloc_swap 拿槽位

第 19 篇里，`shrink_folio_list` 在确认一个匿名页可以换出之后，
调用的就是 `folio_alloc_swap`（`mm/vmscan.c:folio_alloc_swap`）：

```
// mm/swapfile.c:1744-1795
int folio_alloc_swap(struct folio *folio)
{
	unsigned int order = folio_order(folio);
	unsigned int size = 1 << order;

	VM_BUG_ON_FOLIO(!folio_test_locked(folio), folio);
	VM_BUG_ON_FOLIO(!folio_test_uptodate(folio), folio);

	if (order) {
		/*
		 * Reject large allocation when THP_SWAP is disabled. Check below
		 * whether splitting and retrying can make progress.
		 */
		if (!IS_ENABLED(CONFIG_THP_SWAP))
			goto failed;

		/*
		 * Allocation size should never exceed cluster size
		 * (HPAGE_PMD_SIZE).
		 */
		if (size > SWAPFILE_CLUSTER) {
			VM_WARN_ON_ONCE(1);
			goto failed;
		}
	}

again:
	local_lock(&percpu_swap_cluster.lock);
	if (!swap_alloc_fast(folio))
		swap_alloc_slow(folio);
	local_unlock(&percpu_swap_cluster.lock);

	if (!order && unlikely(!folio_test_swapcache(folio))) {
		if (swap_sync_discard())
			goto again;
	}

	/* Need to call this even if allocation failed, for MEMCG_SWAP_FAIL. */
	if (unlikely(mem_cgroup_try_charge_swap(folio))) {
		swap_cache_del_folio(folio);
		goto failed;
	}

	if (unlikely(!folio_test_swapcache(folio)))
		goto failed;

	return 0;

failed:
	if (get_nr_swap_pages() <= 0)
		return -ENOSPC;
	if (mem_cgroup_get_folio_swap_margin(folio) <= 0)
```

它做三件事：

1. **大页先过筛**。`!CONFIG_THP_SWAP` 时大页直接走 `failed`；
   分配大小超过 `SWAPFILE_CLUSTER` 也直接失败。
   注释里的理由：分配尺寸永远不该超过一个 cluster（`HPAGE_PMD_SIZE`）。
2. **分配槽位**。`swap_alloc_fast` / `swap_alloc_slow` 走 per-CPU 的
   `percpu_swap_cluster`；分配成功的副作用是**把 folio 挂进 swap cache**
   （后面 `folio_test_swapcache` 为真才算成功）。
3. **记账**。`mem_cgroup_try_charge_swap` 给这个 memcg 的 swap 用量记账，
   失败则 `swap_cache_del_folio` 把刚占的槽退掉。

失败返回值分得很细，注释在函数上方（`mm/swapfile.c:folio_alloc_swap`）：

- `-E2BIG`：拆开这个大页也许能换出去 —— 调用方（`shrink_folio_list`）会去拆分重试；
- `-ENOSPC`：全局 swap 空间没了；
- `-ENOMEM`：拆了也没用。

第 19 篇的 19.11 节讲的正是调用方拿到 `-E2BIG` 之后怎么处理。

## 20.5 swap cache 的新家：swap table

老文章会讲：swap cache 是 `swapper_space` 这个 `address_space` 里的一棵 XArray，
以 `swp_entry` 为键、folio 为值。**这棵树里不是了。**

先看那句诚实的注释：

```
// mm/swap_state.c:35-48
/*
 * swapper_space is a fiction, retained to simplify the path through
 * vmscan's shrink_folio_list.
 */
static const struct address_space_operations swap_aops = {
	.dirty_folio	= noop_dirty_folio,
#ifdef CONFIG_MIGRATION
	.migrate_folio	= migrate_folio,
#endif
};

struct address_space swap_space __read_mostly = {
	.a_ops = &swap_aops,
};
```

`swapper_space` 这个名字现在只剩注释里的「虚构」（fiction）：
`swap_space` 保留了 `address_space` 这个壳，好让 `shrink_folio_list` 那条路径
不用为 swap cache 写一套特例。

真正的索引在 `mm/swap_table.h`。每个 cluster 有一张表，表项与槽位一一对应：

```
// mm/swap_table.h:21-57
/*
 * A swap table entry represents the status of a swap slot on a swap
 * (physical or virtual) device. The swap table in each cluster is a
 * 1:1 map of the swap slots in this cluster.
 *
 * Swap table entry type and bits layouts:
 *
 * NULL:     |---------------- 0 ---------------| - Free slot
 * Shadow:   |SWAP_COUNT|Z|---- SHADOW_VAL ---|1| - Swapped out slot
 * PFN:      |SWAP_COUNT|Z|------ PFN -------|10| - Cached slot
 * Pointer:  |----------- Pointer ----------|100| - (Unused)
 * Bad:      |------------- 1 -------------|1000| - Bad slot
 *
 * COUNT is `SWP_TB_COUNT_BITS` long, Z is the `SWP_TB_ZERO_FLAG` bit,
 * and together they form the `SWP_TB_FLAGS_BITS` wide flags field.
 * Each entry is an atomic long.
 *
 * Usages:
 *
 * - NULL: Swap slot is unused, could be allocated.
 *
 * - Shadow: Swap slot is used and not cached (usually swapped out). It reuses
 *   the XA_VALUE format to be compatible with working set shadows. SHADOW_VAL
 *   part might be all 0 if the working shadow info is absent. In such a case,
 *   we still want to keep the shadow format as a placeholder.
 *
 *   Memcg ID is embedded in SHADOW_VAL.
 *
 * - PFN: Swap slot is in use, and cached. Memcg info is recorded on the page
 *   struct.
 *
 * - Pointer: Unused yet. `0b100` is reserved for potential pointer usage
 *   because only the lower three bits can be used as a marker for 8 bytes
 *   aligned pointers.
 *
 * - Bad: Swap slot is reserved, protects swap header or holes on swap devices.
 */
```

五种表项类型：

| 类型 | 尾位 | 含义 |
| --- | --- | --- |
| NULL | 全 0 | 槽空闲 |
| Shadow | `1` | 槽已用、未缓存（通常已换出到盘上） |
| PFN | `10` | 槽在用且已缓存，值是物理页帧号 |
| Pointer | `100` | 预留，未使用 |
| Bad | `1000` | 坏槽（保护 swap 头或设备上的空洞） |

Shadow 那一行有个细节：它**复用了 XA_VALUE 的格式**，好和工作集 shadow 兼容，
里面还嵌了 memcg ID。这是为了让「换出页的工作集信息」继续可用 ——
第 19 篇说的 refault 检测靠的就是它。

查找路径很短：

```
// mm/swap_state.c:93-119
struct folio *swap_cache_get_folio(swp_entry_t entry)
{
	struct swap_cluster_info *ci = __swap_entry_to_cluster(entry);
	unsigned int ci_off = swp_cluster_offset(entry);
	unsigned long swp_tb;
	struct folio *folio;

	for (;;) {
		swp_tb = swap_table_get(ci, ci_off);
		if (!swp_tb_is_folio(swp_tb))
			return NULL;
		folio = swp_tb_to_folio(swp_tb);
		if (!folio_try_get(folio))
			continue;
		/*
		 * The folio may have been freed and its memory reused before
		 * we got the reference. Make sure it is still in the slot.
		 */
		swp_tb = swap_table_get(ci, ci_off);
		if (likely(swp_tb_is_folio(swp_tb) &&
			   swp_tb_to_folio(swp_tb) == folio))
			return folio;
		folio_put(folio);
	}

	return NULL;
}
```

`__swap_entry_to_cluster(entry)` 找到 cluster，`swp_cluster_offset(entry)` 找到表内下标，
`swap_table_get` 读出表项。返回之前要**重读一次表项**确认 folio 还在那个槽里 ——
注释说得很清楚：folio 可能已经被释放、内存被复用了。

对比老代码，这段逻辑的差别不是「换个容器」，而是**索引粒度从全局变成 per-cluster**。
全局 XArray 要一把锁管所有槽；cluster 表天然把锁拆开。

## 20.6 换出怎么落到盘上

拿到槽位之后，`shrink_folio_list` 会把页交出去写。入口是 `swap_writeout`：

```
// mm/page_io.c:204-256
int swap_writeout(struct swap_io_ctx *ctx, struct folio *folio)
{
	int ret = 0;

	if (folio_free_swap(folio))
		goto out_unlock;

	/*
	 * Arch code may have to preserve more data than just the folio
	 * contents, e.g. memory tags.
	 */
	ret = arch_prepare_to_swap(folio);
	if (ret) {
		folio_mark_dirty(folio);
		goto out_unlock;
	}

	/*
	 * Use the swap table zero mark to avoid doing IO for zero-filled
	 * folios. The zero mark is protected by the cluster lock, which is
	 * acquired internally by swap_zeromap_folio_set/clear.
	 */
	if (is_folio_zero_filled(folio)) {
		swap_zeromap_folio_set(folio);
		goto out_unlock;
	}

	/*
	 * Clear bits this folio occupies in the zeromap to prevent zero data
	 * being read in from any previous zero writes that occupied the same
	 * swap entries.
	 */
	swap_zeromap_folio_clear(folio);

	if (zswap_store(folio)) {
		count_mthp_stat(folio_order(folio), MTHP_STAT_ZSWPOUT);
		goto out_unlock;
	}

	rcu_read_lock();
	if (!mem_cgroup_zswap_writeback_enabled(folio_memcg(folio))) {
		rcu_read_unlock();
		folio_mark_dirty(folio);
		return AOP_WRITEPAGE_ACTIVATE;
	}
	rcu_read_unlock();

	__swap_writeout(ctx, folio);
	return 0;
out_unlock:
	folio_unlock(folio);
	return ret;
}
```

这段把「一个页到底要不要真的写盘」分成了四种结局：

1. `folio_free_swap` 成功 —— 已经有更新的数据或者这个槽不再需要写，**直接跳过 IO**。
2. `is_folio_zero_filled(folio)` —— 全零页不写盘，只在 swap table 里打一个零标记
   （`swap_zeromap_folio_set`）。换入时看到这个标记直接填零（见 20.9 的 `swap_read_folio_zeromap`）。
   零页不落盘，是 swap 里最省空间的一招。
3. `zswap_store(folio)` 成功 —— 被 zswap 压进内存池了，**不落盘**（见 20.14）。
4. 都不行 → `__swap_writeout`，真的交给设备。

中间还有一个 memcg 级别的开关：`mem_cgroup_zswap_writeback_enabled` 为假时
返回 `AOP_WRITEPAGE_ACTIVATE` —— 意思是「这个 memcg 不许把 zswap 里的页再写回盘」，
于是这一页留在内存里不换出。

### 20.6.1 __swap_writeout 与批量提交

```
// mm/page_io.c:376-393
void __swap_writeout(struct swap_io_ctx *ctx, struct folio *folio)
{
	VM_BUG_ON_FOLIO(!folio_test_swapcache(folio), folio);

#ifdef CONFIG_TRANSPARENT_HUGEPAGE
	if (unlikely(folio_test_pmd_mappable(folio))) {
		count_memcg_folio_events(folio, THP_SWPOUT, 1);
		count_vm_event(THP_SWPOUT);
	}
#endif
	count_mthp_stat(folio_order(folio), MTHP_STAT_SWPOUT);
	count_memcg_folio_events(folio, PSWPOUT, folio_nr_pages(folio));
	count_vm_events(PSWPOUT, folio_nr_pages(folio));

	folio_start_writeback(folio);
	folio_unlock(folio);
	swap_add_folio(ctx, folio, WRITE);
}
```

关键是 `swap_add_folio(ctx, folio, WRITE)`：页被**攒进一个 `swap_io_ctx`**，
不是每页发一个 bio。攒的规则在这里：

```
// mm/page_io.c:325-374
static bool swap_can_merge(struct swap_io_ctx *ctx, struct folio *folio,
		int rw)
{
	struct swap_info_struct *sis = __swap_entry_to_info(folio->swap);
	struct bio_vec *last_bv = &ctx->sio->bvecs[ctx->sio->nr_bvecs - 1];
	struct folio *prev_folio = bvec_folio(last_bv);
	size_t prev_folio_size = folio_size(prev_folio);

	if (ctx->sis != sis)
		return false;
	return sis->ops->can_merge(folio, prev_folio, prev_folio_size, rw);
}

static void swap_add_folio(struct swap_io_ctx *ctx, struct folio *folio, int rw)
{
	struct swap_info_struct *sis = __swap_entry_to_info(folio->swap);
	struct swap_iocb *sio = ctx->sio;

	if (sio && !swap_can_merge(ctx, folio, rw)) {
		if (rw == WRITE)
			swap_write_submit(ctx);
		else
			swap_read_submit(ctx);
		sio = ctx->sio;
	}

	if (!sio) {
		ctx->sis = sis;
		ctx->sio = sio = mempool_alloc(sio_pool, GFP_NOIO);
		sio->nr_bvecs = 0;
		sio->len = 0;
	}
	bvec_set_folio(&sio->bvecs[sio->nr_bvecs], folio, folio_size(folio), 0);
	sio->len += folio_size(folio);

	/*
	 * Write out the iocb if we filled it, or if the device is synchronous.
	 *
	 * The latter is to work around expectations in the classic LRU code
	 * which make synchronous clearing of the folio writeback flag in the
	 * reclaim path beneficial.
	 */
	if (++sio->nr_bvecs == ARRAY_SIZE(sio->bvecs) ||
	    (rw == WRITE && (sis->flags & SWP_SYNCHRONOUS_IO))) {
		if (rw == WRITE)
			swap_write_submit(ctx);
		else
			swap_read_submit(ctx);
	}
}
```

`swap_can_merge` 判断新页能不能接在上一批后面（同一个 swap 设备，
并且后端说物理位置连续 —— 块设备看 `swap_folio_sector`，文件看 `swap_dev_pos`）。
不能合并就先提交，再开新的一批。攒满 `SWAP_CLUSTER_MAX` 个 bvec 也提交。

`SWP_SYNCHRONOUS_IO` 那一支是给 zram 这类设备准备的：
写请求**立即提交**，不等攒批。注释解释了动机 ——
经典 LRU 代码期望在回收路径里能同步清掉 folio 的 writeback 标志，
对同步设备这么做是有益的。

### 20.6.2 提交：swap_write_submit 与 swap_bdev_submit_write

```
// mm/page_io.c:699-707
void swap_write_submit(struct swap_io_ctx *ctx)
{
	if (!ctx->sio)
		return;
	count_vm_events(NRSWPOUT, 1);
	ctx->sis->ops->submit_write(ctx);
	ctx->sio = NULL;
	ctx->sis = NULL;
}
```

```
// mm/page_io.c:596-623
static void swap_bdev_submit_write(struct swap_io_ctx *ctx)
{
	struct swap_iocb *sio = ctx->sio;
	struct bio *bio = &sio->bio;

	bio_init(bio, ctx->sis->bdev, sio->bvecs, ARRAY_SIZE(sio->bvecs),
			REQ_OP_WRITE | REQ_SWAP);
	bio->bi_iter.bi_size = sio->len;
	bio->bi_iter.bi_sector = swap_folio_sector(bio_first_folio_all(bio));
	bio_associate_blkg_from_folio(bio, bio_first_folio_all(bio));

	if (ctx->sis->flags & SWP_SYNCHRONOUS_IO) {
		submit_bio_wait(bio);
		end_swap_bio_write(bio);
	} else {
		int p;

		for (p = 0; p < sio->nr_bvecs; p++) {
			if (folio_test_dropbehind(bvec_folio(&sio->bvecs[p]))) {
				bio_set_flag(bio, BIO_COMPLETE_IN_TASK);
				break;
			}
		}

		bio->bi_end_io = end_swap_bio_write;
		submit_bio(bio);
	}
}
```

`bio_init` 带上 `REQ_OP_WRITE | REQ_SWAP`，扇区由 `swap_folio_sector` 从 swap 槽号换算出来。
同步设备走 `submit_bio_wait` 当场等完成；异步设备挂 `end_swap_bio_write` 回调再 `submit_bio`。

`bio_associate_blkg_from_folio` 那行是 cgroup v2 的 IO 记账入口 ——
swap 写也会算进 blkcg。

## 20.7 struct swap_ops：两条后端

后端被抽象成一张操作表：

```
// include/linux/swap_ops.h:7-42
struct swap_iocb {
	union {
		struct kiocb	iocb;
		struct bio	bio;
	};
	struct bio_vec		bvecs[SWAP_CLUSTER_MAX];
	int			nr_bvecs;
	int			len;
};

struct swap_io_ctx {
	struct swap_iocb	*sio;
	struct swap_info_struct	*sis;
};

/*
 * SWAP_OPS_F_REQUIRE_NOFS:
 *	When set, all reclaim operations must operated as GFS_NOFS and not
 *	just GFP_NOIO, as GFP_NOIO allocations could recourse into the
 *	file system backing this swap file.
 */
#define SWAP_OPS_F_REQUIRE_NOFS		(1U << 0)

struct swap_ops {
	unsigned int		flags;

	bool (*can_merge)(struct folio *folio, struct folio *prev_folio,
			size_t prev_folio_size, int rw);
	void (*submit_write)(struct swap_io_ctx *ctx);
	void (*submit_read)(struct swap_io_ctx *ctx);
};

void swap_fs_prepare_rw(struct swap_io_ctx *ctx, int rw, struct iov_iter *iter);
bool swap_fs_can_merge(struct folio *folio, struct folio *prev_folio,
		size_t prev_folio_size, int rw);
int swap_fs_activate(struct swap_info_struct *sis, const struct swap_ops *ops);
```

`swap_iocb` 里那个 `union { struct kiocb iocb; struct bio bio; }` 很说明问题：
块设备后端用 `bio`，文件后端用 `kiocb` 走文件系统的 `read_iter` / `write_iter`。
两个后端各自提供 `can_merge`：

```
// mm/page_io.c:662-666
const struct swap_ops swap_bdev_ops = {
	.submit_write		= swap_bdev_submit_write,
	.submit_read		= swap_bdev_submit_read,
	.can_merge		= swap_bdev_can_merge,
};
```

文件后端通过 `swap_fs_activate` 把自己挂上去：

```
// mm/page_io.c:692-697
int swap_fs_activate(struct swap_info_struct *sis, const struct swap_ops *ops)
{
	sis->ops = ops;
	return add_swap_extent(sis, 0, sis->max, 0);
}
EXPORT_SYMBOL_GPL(swap_fs_activate);
```

`SWAP_OPS_F_REQUIRE_NOFS` 这个标志的注释是踩坑记录：swap 文件背后的文件系统
可能在回收时又被卷进来，所以这类后端要求所有回收操作走 `GFP_NOFS` 而不只是 `GFP_NOIO`。
`GFP_NOIO` 只保证不进 IO 路径，不保证不递归进文件系统。

## 20.8 换入：do_swap_page

访问一个被换出的地址会缺页，进 `do_swap_page`（`mm/memory.c:do_swap_page`）。
走到 swap 分支之后的核心几步：

```
// mm/memory.c:5065-5100
	/* Prevent swapoff from happening to us, and reject a bad entry. */
	si = get_swap_device(entry);
	if (IS_ERR_OR_NULL(si)) {
		if (IS_ERR(si))
			ret = VM_FAULT_SIGBUS;
		goto out;
	}

	folio = swap_cache_get_folio(entry);
	if (folio)
		swap_update_readahead(folio, vma, vmf->address);
	if (!folio) {
		/* Swapin bypasses readahead for SWP_SYNCHRONOUS_IO devices */
		if (data_race(si->flags & SWP_SYNCHRONOUS_IO))
			folio = swapin_sync(entry, GFP_HIGHUSER_MOVABLE,
					    thp_swapin_suitable_orders(vmf) | BIT(0),
					    vmf, NULL, 0);
		else
			folio = swapin_readahead(entry, GFP_HIGHUSER_MOVABLE, vmf);

		if (IS_ERR_OR_NULL(folio)) {
			/*
			 * Back out if somebody else faulted in this pte
			 * while we released the pte lock.
			 */
			vmf->pte = pte_offset_map_lock(vma->vm_mm, vmf->pmd,
					vmf->address, &vmf->ptl);
			if (likely(vmf->pte &&
				   pte_same(ptep_get(vmf->pte), vmf->orig_pte)))
				ret = VM_FAULT_OOM;
			folio = NULL;
			goto unlock;
		}

		/* Had to read the page from swap area: Major fault */
		ret = VM_FAULT_MAJOR;
```

按顺序读：

1. `get_swap_device(entry)` 拿设备引用。注释说这一步是为了
   **防止 swapoff 在中途发生**，同时挡住无效 entry。
2. `swap_cache_get_folio(entry)` 先查 swap cache。命中就不读盘，
   只调 `swap_update_readahead` 调整预读窗口。
3. 没命中才要读盘。分支条件只有一条：设备是不是 `SWP_SYNCHRONOUS_IO`。
   - 同步设备（zram）：`swapin_sync`，**不做预读**，只读这一页。
   - 普通设备：`swapin_readahead`，按预读策略多读几页。
4. 读失败时回到 PTE 锁下再确认一次：这个 PTE 还是不是原来那个 swap entry。
   是的话返回 `VM_FAULT_OOM`，否则说明别人已经帮我们换入了。
5. 读成功的返回 `VM_FAULT_MAJOR` —— 一次 major fault。

## 20.9 两种预读：按簇还是按地址

`swapin_readahead` 本身很短，它只做选择：

```
// mm/swap_state.c:1051-1065
struct folio *swapin_readahead(swp_entry_t entry, gfp_t gfp_mask,
				struct vm_fault *vmf)
{
	struct mempolicy *mpol;
	pgoff_t ilx;
	struct folio *folio;

	mpol = get_vma_policy(vmf->vma, vmf->address, 0, &ilx);
	folio = swap_use_vma_readahead() ?
		swap_vma_readahead(entry, gfp_mask, mpol, ilx, vmf) :
		swap_cluster_readahead(entry, gfp_mask, mpol, ilx);
	mpol_cond_put(mpol);

	return folio;
}
```

两种策略的差别是「按什么连续性预读」：

| 策略 | 连续性假设 | 适用 |
| --- | --- | --- |
| `swap_cluster_readahead` | 磁盘上相邻的槽可能都要用 | 顺序访问、预读窗口由 `page-cluster` 控制 |
| `swap_vma_readahead` | 虚拟地址相邻的页可能都要用 | 访问模式在地址空间上连续，但落盘位置散乱 |

`page-cluster` 是可调的 sysctl（`mm/swap_state.c:swap_readahead_sysctl_table` 的 `swap_readahead_sysctl_table`），
以 2 的幂计页数。默认 `enable_vma_readahead` 为真（`mm/swap_state.c:__read_mostly`），
所以这棵树默认走 VMA 预读。

`swapin_sync` 则完全没有预读这一层：

```
// mm/swap_state.c:746-766
struct folio *swapin_sync(swp_entry_t entry, gfp_t gfp, unsigned long orders,
			   struct vm_fault *vmf, struct mempolicy *mpol, pgoff_t ilx)
{
	struct swap_io_ctx ctx = {};
	struct folio *folio;

	do {
		folio = swap_cache_get_folio(entry);
		if (folio)
			return folio;
		folio = __swap_cache_alloc_folio(entry, gfp, orders, vmf, mpol, ilx);
	} while (PTR_ERR(folio) == -EEXIST);

	if (IS_ERR(folio))
		return folio;

	folio_add_lru(folio);
	swap_read_folio(&ctx, folio);
	swap_read_submit(&ctx);
	return folio;
}
```

它就是「查 cache → 分配 folio → 加进 LRU → 提交读」。对 zram 这种
读延迟跟内存访问一个量级的设备，预读没有意义，反而占内存。

## 20.10 读盘：swap_read_folio

```
// mm/page_io.c:458-499
void swap_read_folio(struct swap_io_ctx *ctx, struct folio *folio)
{
	struct swap_info_struct *sis = __swap_entry_to_info(folio->swap);
	bool synchronous = sis->flags & SWP_SYNCHRONOUS_IO;
	bool workingset = folio_test_workingset(folio);
	unsigned long pflags;
	bool in_thrashing;

	VM_BUG_ON_FOLIO(!folio_test_swapcache(folio) && !synchronous, folio);
	VM_BUG_ON_FOLIO(!folio_test_locked(folio), folio);
	VM_BUG_ON_FOLIO(folio_test_uptodate(folio), folio);

	/*
	 * Count submission time as memory stall and delay. When the device
	 * is congested, or the submitting cgroup IO-throttled, submission
	 * can be a significant part of overall IO time.
	 */
	if (workingset) {
		delayacct_thrashing_start(&in_thrashing);
		psi_memstall_enter(&pflags);
	}
	delayacct_swapin_start();

	if (swap_read_folio_zeromap(folio)) {
		folio_unlock(folio);
		goto finish;
	}

	if (zswap_load(folio) != -ENOENT)
		goto finish;

	/* We have to read from slower devices. Increase zswap protection. */
	zswap_folio_swapin(folio);
	swap_add_folio(ctx, folio, READ);

finish:
	if (workingset) {
		delayacct_thrashing_end(&in_thrashing);
		psi_memstall_leave(&pflags);
	}
	delayacct_swapin_end();
}
```

三处值得看：

- **零页短路**：`swap_read_folio_zeromap` 命中就解锁返回，一次 IO 都不发。
- **zswap 优先**：`zswap_load(folio) != -ENOENT` 就算成功，不碰设备。
  真要读慢设备时先调 `zswap_folio_swapin` —— 注释写的是
  「提高 zswap 的保护」，也就是把这一页在 zswap 里的热度提上去。
- **抖动记账**：`delayacct_thrashing_start` / `psi_memstall_enter`
  只在 `folio_test_workingset(folio)` 为真时开启。workingset 标志的意思是
  「这一页之前被换出过、现在换入」，也就是可能正在抖动。
  这一段把换入 IO 的耗时算进 thrashing 延迟和 PSI 的 memory stall。

## 20.11 swapon 做了什么

```
// mm/swapfile.c:3715-3750
SYSCALL_DEFINE2(swapon, const char __user *, specialfile, int, swap_flags)
{
	struct swap_info_struct *si;
	struct file *swap_file = NULL;
	struct address_space *mapping;
	struct dentry *dentry;
	int prio;
	int error;
	union swap_header *swap_header;
	int nr_extents;
	sector_t span;
	unsigned long maxpages;
	struct folio *folio = NULL;
	struct inode *inode = NULL;
	bool inced_nr_rotate_swap = false;

	if (swap_flags & ~SWAP_FLAGS_VALID)
		return -EINVAL;

	if (!capable(CAP_SYS_ADMIN))
		return -EPERM;

	/*
	 * Allocate or reuse existing !SWP_USED swap_info. The returned
	 * si will stay in a dying status, so nothing will access its content
	 * until enable_swap_info resurrects its percpu ref and expose it.
	 */
	si = alloc_swap_info();
	if (IS_ERR(si))
		return PTR_ERR(si);

	INIT_WORK(&si->discard_work, swap_discard_work);
	INIT_WORK(&si->reclaim_work, swap_reclaim_work);

	CLASS(filename, name)(specialfile);
	swap_file = file_open_name(name, O_RDWR | O_LARGEFILE | O_EXCL, 0);
```

系统调用一进来先做三道检查：`swap_flags` 合法性、`CAP_SYS_ADMIN`、
然后 `alloc_swap_info()` 找一个空闲的 `swap_info` 槽位。

注释里那句值得读：`alloc_swap_info` 返回的 `si` 会**停在 dying 状态**，
在 `enable_swap_info` 复活它的 percpu 引用并暴露出去之前，
没有任何路径能访问它的内容。swapon 的整个前半段都在这层保护里完成。

后半段的关键几步（`mm/swapfile.c:SYSCALL_DEFINE2` 起）：

```
// mm/swapfile.c:3805-3843
	maxpages = read_swap_header(si, swap_header, inode);
	if (unlikely(!maxpages)) {
		error = -EINVAL;
		goto bad_swap_unlock_inode;
	}

	si->max = maxpages;
	si->pages = maxpages - 1;
	nr_extents = setup_swap_extents(si, swap_file, &span);
	if (nr_extents < 0) {
		error = nr_extents;
		goto bad_swap_unlock_inode;
	}
	if (si->pages != si->max - 1) {
		pr_err("swap:%u != (max:%u - 1)\n", si->pages, si->max);
		error = -EINVAL;
		goto bad_swap_unlock_inode;
	}

	maxpages = si->max;

	if (si->bdev && bdev_stable_writes(si->bdev))
		si->flags |= SWP_STABLE_WRITES;

	if (si->bdev && bdev_synchronous(si->bdev))
		si->flags |= SWP_SYNCHRONOUS_IO;

	if (si->bdev && !bdev_rot(si->bdev)) {
		si->flags |= SWP_SOLIDSTATE;
	} else {
		atomic_inc(&nr_rotate_swap);
		inced_nr_rotate_swap = true;
	}

	/*
	 * Set up the swap cluster info after SWP_ flags handling as
	 * setup_swap_clusters_info() checks SWP_SOLIDSTATE.
	 */
	error = setup_swap_clusters_info(si, swap_header, maxpages);
```

- `read_swap_header` 读签名，算出 `maxpages`；
- `setup_swap_extents` 建立槽号到扇区的映射，返回 extent 数；
- 校验 `si->pages == si->max - 1`；
- 从块设备的 queue limits 里翻译出三个 swap 标志：
  `bdev_stable_writes` → `SWP_STABLE_WRITES`、
  `bdev_synchronous` → `SWP_SYNCHRONOUS_IO`、
  `!bdev_rot` → `SWP_SOLIDSTATE`（否则是旋转设备，要单独维护 global cluster）；
- 最后 `setup_swap_clusters_info` 建 cluster 表。

`SWP_SOLIDSTATE` 影响 cluster 的分配策略：固态设备上不需要像磁盘那样
「按旋转方向顺序分配」，`mm/swapfile.c:setup_swap_clusters_info` 那段就是按这个标志决定要不要建 `global_cluster`。

最后是那行你一定在 dmesg 里见过的输出：

```
// mm/swapfile.c:3907-3916
	/* Sets SWP_WRITEOK, resurrect the percpu ref, expose the swap device */
	enable_swap_info(si);

	pr_info("Adding %uk swap on %s.  Priority:%d extents:%d across:%lluk %s%s%s%s\n",
		K(si->pages), name->name, si->prio, nr_extents,
		K((unsigned long long)span),
		(si->flags & SWP_SOLIDSTATE) ? "SS" : "",
		(si->flags & SWP_DISCARDABLE) ? "D" : "",
		(si->flags & SWP_AREA_DISCARD) ? "s" : "",
		(si->flags & SWP_PAGE_DISCARD) ? "c" : "");
```

结尾的 `SS` / `D` / `s` / `c` 四个字母分别是
SOLIDSTATE、DISCARDABLE、AREA_DISCARD、PAGE_DISCARD 的缩写，
对应 swap 头的 `feature` 位。

## 20.12 swapoff 做了什么

```
// mm/swapfile.c:3184-3215
SYSCALL_DEFINE1(swapoff, const char __user *, specialfile)
{
	struct swap_info_struct *p = NULL;
	struct swap_cluster_info *cluster_info;
	struct file *swap_file, *victim;
	struct address_space *mapping;
	struct inode *inode;
	unsigned int maxpages;
	int err, found = 0;

	if (!capable(CAP_SYS_ADMIN))
		return -EPERM;

	BUG_ON(!current->mm);

	CLASS(filename, pathname)(specialfile);
	victim = file_open_name(pathname, O_RDWR|O_LARGEFILE, 0);
	if (IS_ERR(victim))
		return PTR_ERR(victim);

	mapping = victim->f_mapping;
	spin_lock(&swap_lock);
	plist_for_each_entry(p, &swap_active_head, list) {
		if (p->flags & SWP_WRITEOK) {
			if (p->swap_file->f_mapping == mapping) {
				found = 1;
				break;
			}
		}
	}
	if (!found) {
		err = -EINVAL;
```

前面这段只是「找到那个设备」。真正的重活是 `try_to_unuse`（`mm/swapfile.c:try_to_unuse` 调用）：

```
// mm/swapfile.c:2838-2858
static int try_to_unuse(unsigned int type)
{
	struct mm_struct *prev_mm;
	struct mm_struct *mm;
	struct list_head *p;
	int retval = 0;
	struct swap_info_struct *si = swap_info[type];
	struct folio *folio;
	swp_entry_t entry;
	unsigned int i;

	if (!swap_usage_in_pages(si))
		goto success;

retry:
	retval = shmem_unuse(type);
	if (retval)
		return retval;

	prev_mm = &init_mm;
	mmget(prev_mm);
```

为什么 `swapoff` 要扫所有进程的页表？因为 swap 设备上的每个槽都可能还被
某个进程的 PTE 引用着。要停用这个设备，就得把这些 PTE **全部换回内存**
（或者让它们指向别的设备），否则那些页就丢了。

`try_to_unuse` 先处理 shmem（`shmem_unuse`），再遍历 `mmlist_lock` 保护下的所有 mm，
逐个扫页表。代价与「系统里有多少进程 × 多少被换出的页」成正比 ——
所以线上 `swapoff` 一台大设备可能是分钟级的操作，而且期间要占用不少内存
（换回来的页得先有地方放）。

`swapoff` 期间 `get_swap_device` 会让正在做的缺页失败（见 20.8），
这就是 `do_swap_page` 开头那句「防止 swapoff 在我们身上发生」的来由。

## 20.13 zram：站在块设备那一侧

zram 是一个**内存里的块设备驱动**（`drivers/block/zram/zram_drv.c`）。
从 swap 的视角看，它就是一个普通块设备，只是数据被压缩了。

它对 swap 路径的影响集中在 `queue_limits` 里声明的特性：

```
// drivers/block/zram/zram_drv.c:3061-3086
static int zram_add(void)
{
	struct queue_limits lim = {
		.logical_block_size		= ZRAM_LOGICAL_BLOCK_SIZE,
		/*
		 * To ensure that we always get PAGE_SIZE aligned and
		 * n*PAGE_SIZED sized I/O requests.
		 */
		.physical_block_size		= PAGE_SIZE,
		.io_min				= PAGE_SIZE,
		.io_opt				= PAGE_SIZE,
		.max_hw_discard_sectors		= UINT_MAX,
		/*
		 * zram_bio_discard() will clear all logical blocks if logical
		 * block size is identical with physical block size(PAGE_SIZE).
		 * But if it is different, we will skip discarding some parts of
		 * logical blocks in the part of the request range which isn't
		 * aligned to physical block size.  So we can't ensure that all
		 * discarded logical blocks are zeroed.
		 */
#if ZRAM_LOGICAL_BLOCK_SIZE == PAGE_SIZE
		.max_write_zeroes_sectors	= UINT_MAX,
#endif
		.features			= BLK_FEAT_STABLE_WRITES |
						  BLK_FEAT_SYNCHRONOUS,
	};
```

`BLK_FEAT_SYNCHRONOUS` 会在 `swapon` 时被翻译成 `SWP_SYNCHRONOUS_IO`
（`mm/swapfile.c:SYSCALL_DEFINE2`）。这一个标志在 swap 路径上开了三个口子：

| 位置 | 效果 |
| --- | --- |
| `mm/page_io.c:swap_add_folio` | 写请求不攒批，立即提交 |
| `mm/page_io.c:swap_bdev_submit_write` | 用 `submit_bio_wait` 同步等完成 |
| `mm/memory.c:do_swap_page` | 换入不做预读，走 `swapin_sync` |
| `mm/shmem.c:shmem_swapin_folio` | shmem 换入同样跳过预读 |

`BLK_FEAT_STABLE_WRITES` 则对应 `SWP_STABLE_WRITES`（`mm/swapfile.c:SYSCALL_DEFINE2`）：
压缩块不能被原地部分改写，所以块层要保证写请求的稳定性。

注意 zram 的 `physical_block_size = io_min = io_opt = PAGE_SIZE` ——
它要求 IO 始终按页对齐，注释里解释了不这样做 discard 就无法保证清零。

所以 zram 的定位是：**swap 设备是内存**，换出换入都不碰真正的盘，
但整条 swap 代码路径照旧走。

## 20.14 zswap：站在写路径上

zswap 不是设备，它挂在**换出写路径中间**。

看 `swap_writeout`（20.6）里的调用顺序：`folio_free_swap` → 零页标记 →
`zswap_store` → 设备。所以 zswap 是「设备之前的一层压缩缓存」：

```
// mm/zswap.c:1526-1550
bool zswap_store(struct folio *folio)
{
	long nr_pages = folio_nr_pages(folio);
	swp_entry_t swp = folio->swap;
	struct obj_cgroup *objcg = NULL;
	struct mem_cgroup *memcg = NULL;
	struct zswap_pool *pool;
	bool ret = false;
	long index;

	VM_WARN_ON_ONCE(!folio_test_locked(folio));
	VM_WARN_ON_ONCE(!folio_test_swapcache(folio));

	if (!zswap_enabled)
		goto check_old;

	objcg = get_obj_cgroup_from_folio(folio);
	if (objcg && !obj_cgroup_may_zswap(objcg)) {
		memcg = get_mem_cgroup_from_objcg(objcg);
		if (shrink_memcg(memcg)) {
			mem_cgroup_put(memcg);
			goto put_objcg;
		}
		mem_cgroup_put(memcg);
	}
```

`zswap_store` 拿到 folio 与它的 swap entry，把压缩后的数据存进 zswap 池，
返回 true 就意味着**这一页不需要写盘**。换入时 `zswap_load`（`mm/zswap.c:zswap_load`）
先试 zswap，命中就不碰设备（见 20.10）。

两者的分工可以摆成一张表：

| | zram | zswap |
| --- | --- | --- |
| 形态 | 块设备（`/dev/zram0`），需要 `swapon` | 内核里的一层，写路径中间件 |
| 什么时候压缩 | 块层收到写请求时 | 回收路径调 `zswap_store` 时 |
| 压缩数据放哪 | 该设备自己的内存（`mem_limit`） | zswap 池（`zpool`） |
| 未压缩的页 | 不存在（写进去就压缩） | 可以被 `mem_cgroup_zswap_writeback_enabled` 拦下不写回 |
| 换入路径 | `SWP_SYNCHRONOUS_IO`，不预读 | `zswap_load` 优先于读盘 |
| 适用 | 想把「swap 就是内存」这件事做实 | 想给普通磁盘 swap 加一层内存缓存 |

一个常见误解：zram 与 zswap 一起用，zswap 的池子会白占内存。
实际工程里通常二选一 —— zram 给了你一个真正的 swap 设备，
zswap 是给已有 swap 设备做加速。

## 20.15 抖动怎么观察

「抖动」（thrashing）指的是：页刚被换出就又被访问，换入之后很快又被换出。
内核对这件事有专门的记账。

`swap_read_folio` 里那对 `delayacct_thrashing_start` / `_end`（20.10）
落到的实现是：

```
// kernel/delayacct.c:232-255
void __delayacct_thrashing_start(bool *in_thrashing)
{
	*in_thrashing = !!current->in_thrashing;
	if (*in_thrashing)
		return;

	current->in_thrashing = 1;
	current->delays->thrashing_start = local_clock();
}

void __delayacct_thrashing_end(bool *in_thrashing)
{
	if (*in_thrashing)
		return;

	current->in_thrashing = 0;
	delayacct_end(&current->delays->lock,
		      &current->delays->thrashing_start,
		      &current->delays->thrashing_delay,
		      &current->delays->thrashing_count,
		      &current->delays->thrashing_delay_max,
		      &current->delays->thrashing_delay_min,
		      &current->delays->thrashing_delay_max_ts);
}
```

`current->in_thrashing` 是一个「已经在记账中」的标志，避免嵌套重复计时。
计时结果进四个字段：`thrashing_delay`（总延迟）、`thrashing_count`（次数）、
`thrashing_delay_max` / `_min`（单次最长最短）以及最大延迟发生的时间戳。

这些数字通过 taskstats 的 genetlink 接口暴露，配套工具在树里：

```bash
# 需要 CONFIG_TASK_DELAY_ACCT 与 taskstats
gcc -I include tools/accounting/getdelays.c -o /tmp/getdelays
/tmp/getdelays -d -v <pid>
```

`getdelays` 的 verbose 模式会打印 `thrashing_count` 与 `thrashing_delay_total`
（`tools/accounting/getdelays.c:print_delayacct`），另一份工具是 `tools/accounting/delaytop.c`。

字段名在 `Documentation/accounting/delay-accounting.rst:thrashing` 有说明。

除此之外还有三个更便宜的信号：

```bash
# 1. swap 换入换出的速率（页/秒），抖动时 in 会持续上涨
grep -E 'pswpin|pswpout' /proc/vmstat
sleep 1; grep -E 'pswpin|pswpout' /proc/vmstat

# 2. major fault 速率
grep -E '^(majflt|pgmajfault)' /proc/vmstat

# 3. PSI 的 memory 压力
cat /proc/pressure/memory
```

`pgmajfault` 持续上涨 + `pswpin` 上涨 + `thrashing_count` 上涨，三个一起出现基本可以定性。

## 20.16 工程取舍与踩坑

**取舍一：swap 到底该不该开。**
开了：匿名内存有退路，不容易 OOM，但抖动时延迟会突然恶化（一次 major fault 是磁盘读）。
关掉：延迟可预测，但内存上限就是物理内存，超了直接 OOM。
经验上的分界线是**有没有低延迟的 swap 后端** —— 有 zram 或 NVMe 时开着划算，
只有机械盘时开了等于给业务埋一个尾延迟炸弹。

**取舍二：zram 大小怎么定。**
zram 的内存是压缩后的，所以「zram 大小 = 物理内存的一半」这类经验值只在
压缩比稳定时成立。更靠谱的做法是先看 `zramctl` 里的 `COMPR_DATA` / `DATA`，
实测压缩比，再反推 `mem_limit`。

**踩坑一：以为 `swapoff` 是秒级的。**
它要扫所有进程的页表并把页换回来（20.12）。在 swap 用量大的机器上，
`swapoff -a` 可能跑很久，并且中途需要足够的空闲内存。
准备动作是先 `swapoff` 最小的设备，把内存腾出来。

**踩坑二：给 `swapon` 传了带页缓存的 swap 文件。**
swap 文件不能有脏页缓存残留，也不能被别的进程写。
内核在 `swapon` 里用 `O_RDWR | O_LARGEFILE | O_EXCL` 打开它（`mm/swapfile.c:swapon`），
`O_EXCL` 就是为了防止这个。

**踩坑三：把 `SwapCached` 当成「已经换出的内存」。**
正好相反。swap cache 里的页**在内存里**，只是同时在 swap 上有一份。
它占物理内存，但换入时不用读盘。回收路径会优先清 swap cache
（`folio_free_swap`，`mm/page_io.c:folio_free_swap`）。

**校验：换出真的落到盘上了吗。**

```bash
# 提交前后各采一次，确认计数在动
grep -E 'pswpout|thp_swpout' /proc/vmstat
# zram 设备
zramctl
# 普通设备上直接看块层
iostat -x 1
```

## 20.17 v7.4 相对老文章的改动

网上讲 swap 的中文材料大多停在 4.x / 5.x。下面这些是照着敲会敲不通的地方
（逐条对着本树 grep 过）：

| 老文章里通常这么写 | 现在（本树 `v7.4.0-rc3`）实际是 |
| --- | --- |
| 换出调 `add_to_swap()` 拿槽位 | 叫 `folio_alloc_swap()`（`mm/swapfile.c:folio_alloc_swap`）；老名字在树里**搜不到** |
| 写盘调 `swap_writepage(struct page *, struct writeback_control *)` | 叫 `swap_writeout(struct swap_io_ctx *ctx, struct folio *folio)`（`mm/page_io.c:swap_writeout`）；老名字**搜不到** |
| 每个页发一个 bio | 攒批：`swap_add_folio`（`mm/page_io.c:swap_add_folio`）+ `swap_write_submit`（`mm/page_io.c:swap_write_submit`） |
| swap cache 是 `swapper_space` 里的 XArray | 是**每个 cluster 一张 swap table**（`mm/swap_table.h:swap_table`）；`swapper_space` 只剩注释里的「a fiction」（`mm/swap_state.c:swap_aops`） |
| 后端只有块设备 | 有 `struct swap_ops`（`include/linux/swap_ops.h:swap_ops`），块设备与文件系统两条后端 |
| 换入预读只有一种 | 两种：`swap_cluster_readahead` 与 `swap_vma_readahead`（`mm/swap_state.c:swap_vma_readahead`）；同步设备直接走 `swapin_sync` 不预读 |
| swap entry 存进 PTE，用 `swp_entry_t` 描述 | PTE 里的非 present 条目抽象成 `softleaf_t`（`include/linux/leafops.h:softleaf_type`），swap 只是 `SOFTLEAF_SWAP` |
| `mm/swap.c` 存在 | **文件没了**。swap 分散在 `mm/swapfile.c`、`mm/swap_state.c`、`mm/swap_table.h`、`mm/page_io.c`、`mm/zswap.c` |
| 单位是 `struct page` | 单位是 `struct folio`（`folio_alloc_swap`、`swap_read_folio`） |
| 抖动只能靠 major fault 猜 | 有 delayacct 的 `thrashing_*` 字段（`include/linux/delayacct.h:task_delay_info`）与 `getdelays -v` |
| zram 需要 `SWP_SYNCHRONOUS_IO` 之类的特殊处理 | 标志来自块层的 `BLK_FEAT_SYNCHRONOUS`（`drivers/block/zram/zram_drv.c:zram_add`），`swapon` 时自动翻译（`mm/swapfile.c:swapon`） |

> 这张表只是开头。**每章末尾都会带一张本章相关的对照表** ——
> 读内核最费时间的往往不是「看不懂」，而是「看懂了老文章，敲了半天发现
> 那函数早就不在了」。

## 20.18 下一章

回收走完了、swap 也写下去了，内存还是不够 —— 那就只剩最后一条路：
**杀掉一个进程**。这一步的判据比「谁用得最多」复杂得多，
它要照顾 oom_score_adj、memcg 边界、进程是不是已经在退出、
以及被杀之后谁来更快地把内存还回来。

下一篇：[21 OOM killer：内存不够时内核怎么选人](./21-OOM-killer-内存不够时内核怎么选人.md)
