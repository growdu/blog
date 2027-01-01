---
description: "内存用了 90% 为什么不是问题：四条水位线怎么决定 kswapd 什么时候醒，直接回收为什么卡住的是业务线程，LRU 的 active/inactive 两条链怎么老化，shrink_node 到 shrink_folio_list 这条链每一步在做什么。"
---

# 内存回收：kswapd、直接回收与 LRU 页面老化

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 内存回收的主线：四条水位线与 kswapd 的唤醒/睡眠条件、直接回收为什么会卡住业务线程、`reclaim_throttle` 的四种排队理由、LRU 四条链与 `folio_mark_accessed` 的两次机会、`shrink_node` → `shrink_lruvec` → `shrink_folio_list` 的分派链、anon 与 file 分开扫描的比例怎么算、THP 在回收里的位置，以及 v7.4 相对老文章的改动。全部行号与函数名取自 `/work/ai/cwork/linux-v7.4-rc3`。 | 2026-12-07 |

> 目标：把「内存不够了，内核怎么办」拆到函数与字段这一层。读完你应该能回答：
>
> - `free` 里的 available 是怎么算出来的，为什么它比 free 大得多？
> - min / low / high / promo 四条水位线分别卡在谁身上？
> - kswapd 什么时候被叫醒、什么时候肯睡，直接回收在什么条件下发生？
> - 一个页面从 active 掉到 inactive、最后被回收，中间经过哪几个判断？
> - `shrink_node` 到 `shrink_folio_list` 这条链上，每个函数负责哪一段？
> - THP 在回收里会被拆开吗，拆不动会怎样？
>
> 行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`）。

## 19.1 先破一个说法：「内存用了 90%」本身不是问题

装机之后第一件事，很多人会去 `free -g` 看剩余内存，然后被 `used` 那一栏吓一跳。
这行输出里真正跟「还能不能再分配」有关的，不是 `free`，是 `available`。

`available` 的算法在 `mm/show_mem.c:si_mem_available`，被 `si_meminfo` 之外的一条路径单独暴露给 `/proc/meminfo`：

```
// mm/show_mem.c:33-73
long si_mem_available(void)
{
	long available;
	unsigned long pagecache;
	unsigned long wmark_low = 0;
	unsigned long reclaimable;
	struct zone *zone;

	for_each_zone(zone)
		wmark_low += low_wmark_pages(zone);

	/*
	 * Estimate the amount of memory available for userspace allocations,
	 * without causing swapping or OOM.
	 */
	available = global_zone_page_state(NR_FREE_PAGES) - totalreserve_pages;

	/*
	 * Not all the page cache can be freed, otherwise the system will
	 * start swapping or thrashing. Assume at least half of the page
	 * cache, or the low watermark worth of cache, needs to stay.
	 */
	pagecache = global_node_page_state(NR_ACTIVE_FILE) +
		global_node_page_state(NR_INACTIVE_FILE);
	pagecache -= min(pagecache / 2, wmark_low);
	available += pagecache;

	/*
	 * Part of the reclaimable slab and other kernel memory consists of
	 * items that are in use, and cannot be freed. Cap this estimate at the
	 * low watermark.
	 */
	reclaimable = global_node_page_state_pages(NR_SLAB_RECLAIMABLE_B) +
		global_node_page_state(NR_KERNEL_MISC_RECLAIMABLE);
	reclaimable -= min(reclaimable / 2, wmark_low);
	available += reclaimable;

	if (available < 0)
		available = 0;
	return available;
}
```

三段加起来：空闲页减去保留页（`totalreserve_pages`）、
**一半左右的页缓存**、**一半左右的可回收 slab**。
注释里那句「不是所有页缓存都能释放，否则系统会开始换页或抖动」是整段的关键：
内核给自己留了「回收会疼」的余量，所以 available 不会把页缓存算满。

结论很直接：把内存填到 90% 是**内核的正常工作状态**，不是故障。
只有当可用量逼近水位线、回收开始跟不上分配的速度时，问题才真的出现。
而判断「回收跟不跟得上」，看的是水位线和 vmstat 里的扫描/回收计数，不是使用率百分比。

### 19.1.1 一条可以自己跑的对照

```bash
grep -E 'MemTotal|MemFree|MemAvailable|Cached|SReclaimable' /proc/meminfo
awk '/pages free|min |low |high |promo /' /proc/zoneinfo | head -20
```

第二条命令打印的是每个 zone 的四条水位线。它们在 `/proc/zoneinfo` 里的输出位置由 `mm/vmstat.c:zoneinfo_show_print` 的 `zoneinfo_show_print` 决定，`promo` 那一行是新加的（见 19.2）。

## 19.2 四条水位线：min / low / high / promo

老文章一般讲三条水位线。这棵树里是四条：

```
// include/linux/mmzone.h:784-790
enum zone_watermarks {
	WMARK_MIN,
	WMARK_LOW,
	WMARK_HIGH,
	WMARK_PROMO,
	NR_WMARK
};
```

四条线的值在启动和 `min_free_kbytes` 变化时由 `__setup_per_zone_wmarks` 算出来：

```
// mm/page_alloc.c:6668-6725
static void __setup_per_zone_wmarks(void)
{
	unsigned long pages_min = min_free_kbytes >> (PAGE_SHIFT - 10);
	unsigned long lowmem_pages = 0;
	struct zone *zone;
	unsigned long flags;

	/* Calculate total number of !ZONE_HIGHMEM and !ZONE_MOVABLE pages */
	for_each_zone(zone) {
		if (!is_highmem(zone) && zone_idx(zone) != ZONE_MOVABLE)
			lowmem_pages += zone_managed_pages(zone);
	}

	for_each_zone(zone) {
		u64 tmp;

		spin_lock_irqsave(&zone->lock, flags);
		tmp = (u64)pages_min * zone_managed_pages(zone);
		tmp = div64_ul(tmp, lowmem_pages);
		if (is_highmem(zone) || zone_idx(zone) == ZONE_MOVABLE) {
			/*
			 * __GFP_HIGH and PF_MEMALLOC allocations usually don't
			 * need highmem and movable zones pages, so cap pages_min
			 * to a small  value here.
			 *
			 * The WMARK_HIGH-WMARK_LOW and (WMARK_LOW-WMARK_MIN)
			 * deltas control async page reclaim, and so should
			 * not be capped for highmem and movable zones.
			 */
			unsigned long min_pages;

			min_pages = zone_managed_pages(zone) / 1024;
			min_pages = clamp(min_pages, SWAP_CLUSTER_MAX, 128UL);
			zone->_watermark[WMARK_MIN] = min_pages;
		} else {
			/*
			 * If it's a lowmem zone, reserve a number of pages
			 * proportionate to the zone's size.
			 */
			zone->_watermark[WMARK_MIN] = tmp;
		}

		/*
		 * Set the kswapd watermarks distance according to the
		 * scale factor in proportion to available memory, but
		 * ensure a minimum size on small systems.
		 */
		tmp = max_t(u64, tmp >> 2,
			    mult_frac(zone_managed_pages(zone),
				      watermark_scale_factor, 10000));

		zone->watermark_boost = 0;
		zone->_watermark[WMARK_LOW]  = min_wmark_pages(zone) + tmp;
		zone->_watermark[WMARK_HIGH] = low_wmark_pages(zone) + tmp;
		zone->_watermark[WMARK_PROMO] = high_wmark_pages(zone) + tmp;
		trace_mm_setup_per_zone_wmarks(zone);

		spin_unlock_irqrestore(&zone->lock, flags);
```

读这段要注意两处。

第一处：`WMARK_MIN` 不是平均分配的。低端内存（`!is_highmem` 且不是 `ZONE_MOVABLE`）
按 `min_free_kbytes` 与 zone 大小的比例分。

highmem 和 movable zone 则直接封顶到 `zone_managed_pages(zone) / 1024`，
并夹在 `SWAP_CLUSTER_MAX` 与 128 页之间。注释解释了原因：
`__GFP_HIGH` 与 `PF_MEMALLOC` 的分配基本用不上 highmem。

第二处：`LOW`、`HIGH`、`PROMO` 三条线是**等距**的，间距都是同一个 `tmp` ——
`max(min_free_kbytes 的四分之一, watermark_scale_factor 比例)`。
于是 `LOW = MIN + tmp`、`HIGH = LOW + tmp`、`PROMO = HIGH + tmp`。

这个「等距」设计是有意的：kswapd 的回收节奏和唤醒直接回收的门槛靠这个间距来调节。

四条的分工是这样：

| 水位线 | 谁会撞到它 | 撞到之后发生什么 |
| --- | --- | --- |
| `WMARK_MIN` | 任何普通分配 | 已经低于 min：只有 `__GFP_HIGH` / `PF_MEMALLOC` 的分配还能过，其余走直接回收 |
| `WMARK_LOW` | 分配路径在回收之前 | 唤醒 kswapd，同时允许当前线程进入直接回收 |
| `WMARK_HIGH` | kswapd 自己 | kswapd 把空闲页回收到 high 以上才肯睡 |
| `WMARK_PROMO` | 开启内存分层（memory tiering）的 NUMA 系统 | kswapd 的目标抬高到 promo，避免把热页留在快节点上被挤出去 |

`promo` 这一层是新东西。`pgdat_balanced` 里能直接看到它的切换条件：

```
// mm/vmscan.c:7120-7137
static bool pgdat_balanced(pg_data_t *pgdat, int order, int highest_zoneidx)
{
	int i;
	unsigned long mark = -1;
	struct zone *zone;

	/*
	 * Check watermarks bottom-up as lower zones are more likely to
	 * meet watermarks.
	 */
	for_each_managed_zone_pgdat(zone, pgdat, i, highest_zoneidx) {
		enum zone_stat_item item;
		unsigned long free_pages;

		if (sysctl_numa_balancing_mode & NUMA_BALANCING_MEMORY_TIERING)
			mark = promo_wmark_pages(zone);
		else
			mark = high_wmark_pages(zone);

```

只有 `sysctl_numa_balancing_mode` 带 `NUMA_BALANCING_MEMORY_TIERING` 时才用 promo，
否则仍然是 high。`shrink_lruvec` 里的判断用的是同一条规则（`mm/vmscan.c:should_abort_scan`）。

## 19.3 kswapd：什么时候被叫醒，什么时候肯睡

kswapd 是**每个 NUMA 节点一个**的内核线程（`kswapd/N`），不是全局单线程。
它的主循环在 `mm/vmscan.c:kswapd`：

```
// mm/vmscan.c:7642-7686
static int kswapd(void *p)
{
	unsigned int alloc_order, reclaim_order;
	unsigned int highest_zoneidx = MAX_NR_ZONES - 1;
	pg_data_t *pgdat = (pg_data_t *)p;
	struct task_struct *tsk = current;

	/*
	 * Tell the memory management that we're a "memory allocator",
	 * and that if we need more memory we should get access to it
	 * regardless (see "__alloc_pages()"). "kswapd" should
	 * never get caught in the normal page freeing logic.
	 *
	 * (Kswapd normally doesn't need memory anyway, but sometimes
	 * you need a small amount of memory in order to be able to
	 * page out something else, and this flag essentially protects
	 * us from recursively trying to free more memory as we're
	 * trying to free the first piece of memory in the first place).
	 */
	tsk->flags |= PF_MEMALLOC;
	set_freezable();

	WRITE_ONCE(pgdat->kswapd_order, 0);
	WRITE_ONCE(pgdat->kswapd_highest_zoneidx, MAX_NR_ZONES);
	atomic_set(&pgdat->nr_writeback_throttled, 0);
	for ( ; ; ) {
		bool was_frozen;

		alloc_order = reclaim_order = READ_ONCE(pgdat->kswapd_order);
		highest_zoneidx = kswapd_highest_zoneidx(pgdat,
							highest_zoneidx);

kswapd_try_sleep:
		kswapd_try_to_sleep(pgdat, alloc_order, reclaim_order,
					highest_zoneidx);

		/* Read the new order and highest_zoneidx */
		alloc_order = READ_ONCE(pgdat->kswapd_order);
		highest_zoneidx = kswapd_highest_zoneidx(pgdat,
							highest_zoneidx);
		WRITE_ONCE(pgdat->kswapd_order, 0);
		WRITE_ONCE(pgdat->kswapd_highest_zoneidx, MAX_NR_ZONES);

		if (kthread_freezable_should_stop(&was_frozen))
			break;
```

开头那行 `tsk->flags |= PF_MEMALLOC` 值得记住：kswapd 在回收过程中自己也可能需要
一点点内存来干「把页写出去」这件事，这个标志让它能直接动用保留页，
不至于为了释放内存而先去分配内存、然后递归地卡死自己。

唤醒它的地方是 `wakeup_kswapd`：

```
// mm/vmscan.c:7729-7767
void wakeup_kswapd(struct zone *zone, gfp_t gfp_flags, int order,
		   enum zone_type highest_zoneidx)
{
	pg_data_t *pgdat;
	enum zone_type curr_idx;

	if (!managed_zone(zone))
		return;

	if (!cpuset_zone_allowed(zone, gfp_flags))
		return;

	pgdat = zone->zone_pgdat;
	curr_idx = READ_ONCE(pgdat->kswapd_highest_zoneidx);

	if (curr_idx == MAX_NR_ZONES || curr_idx < highest_zoneidx)
		WRITE_ONCE(pgdat->kswapd_highest_zoneidx, highest_zoneidx);

	if (READ_ONCE(pgdat->kswapd_order) < order)
		WRITE_ONCE(pgdat->kswapd_order, order);

	if (!waitqueue_active(&pgdat->kswapd_wait))
		return;

	/* Hopeless node, leave it to direct reclaim if possible */
	if (kswapd_test_hopeless(pgdat) ||
	    (pgdat_balanced(pgdat, order, highest_zoneidx) &&
	     !pgdat_watermark_boosted(pgdat, highest_zoneidx))) {
		/*
		 * There may be plenty of free memory available, but it's too
		 * fragmented for high-order allocations.  Wake up kcompactd
		 * and rely on compaction_suitable() to determine if it's
		 * needed.  If it fails, it will defer subsequent attempts to
		 * ratelimit its work.
		 */
		if (!(gfp_flags & __GFP_DIRECT_RECLAIM))
			wakeup_kcompactd(pgdat, order, highest_zoneidx);
		return;
	}
```

三件事值得读：

- `pgdat->kswapd_highest_zoneidx` 和 `pgdat->kswapd_order` 是**唤醒方写、kswapd 读**的两个字段，
  用 `WRITE_ONCE` / `READ_ONCE` 配对。kswapd 在睡醒之后会把它们重置。
- `kswapd_test_hopeless(pgdat)`：这个节点已经被判定为「救不回来」，
  注释写得很直白 —— *Hopeless node, leave it to direct reclaim if possible*。
- 满足水位线时**不唤醒 kswapd**，但如果请求是高阶的，会去叫 `kcompactd`：
  空闲页够、只是碎片化，这是压缩的活，不是回收的活。

睡不睡由 `prepare_kswapd_sleep` 决定：

```
// mm/vmscan.c:7202-7230
static bool prepare_kswapd_sleep(pg_data_t *pgdat, int order,
				int highest_zoneidx)
{
	/*
	 * The throttled processes are normally woken up in balance_pgdat() as
	 * soon as allow_direct_reclaim() is true. But there is a potential
	 * race between when kswapd checks the watermarks and a process gets
	 * throttled. There is also a potential race if processes get
	 * throttled, kswapd wakes, a large process exits thereby balancing the
	 * zones, which causes kswapd to exit balance_pgdat() before reaching
	 * the wake up checks. If kswapd is going to sleep, no process should
	 * be sleeping on pfmemalloc_wait, so wake them now if necessary. If
	 * the wake up is premature, processes will wake kswapd and get
	 * throttled again. The difference from wake ups in balance_pgdat() is
	 * that here we are under prepare_to_wait().
	 */
	if (waitqueue_active(&pgdat->pfmemalloc_wait))
		wake_up_all(&pgdat->pfmemalloc_wait);

	/* Hopeless node, leave it to direct reclaim */
	if (kswapd_test_hopeless(pgdat))
		return true;

	if (pgdat_balanced(pgdat, order, highest_zoneidx)) {
		clear_pgdat_congested(pgdat);
		return true;
	}

	return false;
```

它做两件事：把还等在 `pfmemalloc_wait` 上的进程叫醒（否则它们会一直睡到下次唤醒），
然后用 `pgdat_balanced` 判断水位线是否达标。

### 19.3.1 一张够用的小图

```mermaid
flowchart TD
    A[分配路径发现空闲页低于 low] --> B[wakeup_kswapd]
    B --> C{节点 hopeless?}
    C -->|是| D[留给直接回收]
    C -->|否| E[kswapd balance_pgdat]
    E --> F[shrink_node]
    F --> G{水位线回到 high/promo?}
    G -->|否| E
    G -->|是| H[prepare_kswapd_sleep 睡下]
```

同样剩十个空闲页，为什么一边继续睡，另一边接着回收？在[回收水位](/labs/linux-kernel/#watermark)里只切换后台原先的状态。

## 19.4 直接回收：卡住的是你自己的业务线程

kswapd 来不及的时候，**当前正在分配的线程自己下场回收**。
入口是 `try_to_free_pages`：

```
// mm/vmscan.c:6967-6989
unsigned long try_to_free_pages(struct zonelist *zonelist, int order,
				gfp_t gfp_mask, const nodemask_t *nodemask)
{
	unsigned long nr_reclaimed;
	struct scan_control sc = {
		.nr_to_reclaim = SWAP_CLUSTER_MAX,
		.gfp_mask = current_gfp_context(gfp_mask),
		.reclaim_idx = gfp_zone(gfp_mask),
		.order = order,
		.nodemask = nodemask,
		.priority = DEF_PRIORITY,
		.may_writepage = 1,
		.may_unmap = 1,
		.may_swap = 1,
	};

	/*
	 * scan_control uses s8 fields for order, priority, and reclaim_idx.
	 * Confirm they are large enough for max values.
	 */
	BUILD_BUG_ON(MAX_PAGE_ORDER >= S8_MAX);
	BUILD_BUG_ON(DEF_PRIORITY > S8_MAX);
	BUILD_BUG_ON(MAX_NR_ZONES > S8_MAX);

```

注意 `nr_to_reclaim = SWAP_CLUSTER_MAX`（32 页）和 `priority = DEF_PRIORITY`（12）。
一次直接回收的目标很小，靠的是**多轮、每轮放大扫描量**（`total_size >> priority`）来收敛。
真正干活的那一轮要扫的页数随 `priority` 递减而指数增长 —— 越往后越暴力。

这就是直接回收让业务变卡的机制：调用 `malloc` 的那个线程，
在 `__alloc_pages` 里被要求先自己把内存腾出来，再拿分配结果。
从应用视角看，`malloc` 变慢了、`write` 变慢了、甚至连 `open` 都会卡一下。

### 19.4.1 分配路径上还有一道闸：throttle_direct_reclaim

在真正开始扫 LRU 之前，`__alloc_pages_slowpath` 会先问一次 `throttle_direct_reclaim`：

```
// mm/vmscan.c:6887-6909
static bool throttle_direct_reclaim(gfp_t gfp_mask, struct zonelist *zonelist,
				    const nodemask_t *nodemask)
{
	struct zoneref *z;
	struct zone *zone;
	pg_data_t *pgdat = NULL;

	/*
	 * Kernel threads should not be throttled as they may be indirectly
	 * responsible for cleaning pages necessary for reclaim to make forward
	 * progress. kjournald for example may enter direct reclaim while
	 * committing a transaction where throttling it could forcing other
	 * processes to block on log_wait_commit().
	 */
	if (current->flags & PF_KTHREAD)
		goto out;

	/*
	 * If a fatal signal is pending, this process should not throttle.
	 * It should return quickly so it can exit and free its memory
	 */
	if (fatal_signal_pending(current))
		goto out;

```

两类线程直接跳过：内核线程（`PF_KTHREAD`，比如 `kjournald` ——
注释说得很具体，它可能在提交事务时进入直接回收，掐住它会让别的进程卡在
`log_wait_commit()` 上），以及已经有致命信号待处理的线程（它该赶紧退出释放内存）。

其余线程会去看 `pfmemalloc` 保留区：如果保留区已经被消耗得很危险，
**当前线程先睡，等 kswapd 把水位线推回 low 再继续**。
这一步是把「所有人一起冲进回收」变成「排队等 kswapd」的关键阀门。

## 19.5 reclaim_throttle：回收里的四种排队理由

回收本身也可能卡住。卡住的原因被分成四类，每类一个等待队列：

```
// include/linux/mmzone.h:379-385
enum vmscan_throttle_state {
	VMSCAN_THROTTLE_WRITEBACK,
	VMSCAN_THROTTLE_ISOLATED,
	VMSCAN_THROTTLE_NOPROGRESS,
	VMSCAN_THROTTLE_CONGESTED,
	NR_VMSCAN_THROTTLE,
};
```

```
// mm/vmscan.c:583-598
void reclaim_throttle(pg_data_t *pgdat, enum vmscan_throttle_state reason)
{
	wait_queue_head_t *wqh = &pgdat->reclaim_wait[reason];
	long timeout, ret;
	DEFINE_WAIT(wait);

	/*
	 * Do not throttle user workers, kthreads other than kswapd or
	 * workqueues. They may be required for reclaim to make
	 * forward progress (e.g. journalling workqueues or kthreads).
	 */
	if (!current_is_kswapd() &&
	    current->flags & (PF_USER_WORKER|PF_KTHREAD)) {
		cond_resched();
		return;
	}
```

四种理由对应四种现实：

| 理由 | 卡在哪 | 现实中意味着什么 |
| --- | --- | --- |
| `WRITEBACK` | 等脏页写完 | 存储慢，或者写回队列太长 |
| `ISOLATED` | 等别的回收者把隔离的页处理完 | 并发回收太多（`too_many_isolated`） |
| `NOPROGRESS` | 扫了一轮什么都没回收出来 | 页面全都动不了，需要换策略 |
| `CONGESTED` | 等块设备不再拥塞 | 底层设备真堵了 |

注意 `reclaim_throttle` 开头那两行：非 kswapd 的 `PF_USER_WORKER` / `PF_KTHREAD` 直接不排队。
理由和 `throttle_direct_reclaim` 一样 —— 回收本身依赖它们推进。

`shrink_inactive_list` 里就能看到 `ISOLATED` 的用法：

```
// mm/vmscan.c:2103-2148
static unsigned long shrink_inactive_list(unsigned long nr_to_scan,
		struct lruvec *lruvec, struct scan_control *sc,
		enum lru_list lru)
{
	LIST_HEAD(folio_list);
	unsigned long nr_scanned;
	unsigned int nr_reclaimed = 0;
	unsigned long nr_taken;
	struct reclaim_stat stat;
	bool file = is_file_lru(lru);
	enum node_stat_item item;
	struct pglist_data *pgdat = lruvec_pgdat(lruvec);
	bool stalled = false;

	while (unlikely(too_many_isolated(pgdat, file, sc))) {
		if (stalled)
			return 0;

		/* wait a bit for the reclaimer. */
		stalled = true;
		reclaim_throttle(pgdat, VMSCAN_THROTTLE_ISOLATED);

		/* We are about to die and free our memory. Return now. */
		if (fatal_signal_pending(current))
			return SWAP_CLUSTER_MAX;
	}

	lru_add_drain();

	lruvec_lock_irq(lruvec);

	nr_taken = isolate_lru_folios(nr_to_scan, lruvec, &folio_list,
				     &nr_scanned, sc, lru);

	__mod_node_page_state(pgdat, NR_ISOLATED_ANON + file, nr_taken);
	item = PGSCAN_KSWAPD + reclaimer_offset(sc);
	mod_lruvec_state(lruvec, item, nr_scanned);
	mod_lruvec_state(lruvec, PGSCAN_ANON + file, nr_scanned);

	lruvec_unlock_irq(lruvec);

	if (nr_taken == 0)
		return 0;

	nr_reclaimed = shrink_folio_list(&folio_list, pgdat, sc, &stat, false,
					 lruvec_memcg(lruvec));
```

`too_many_isolated` 成立时先 `reclaim_throttle(pgdat, VMSCAN_THROTTLE_ISOLATED)` 等一下，
如果等完还是太多就直接返回 0 —— 宁可这轮什么都不回收，也不让隔离页无限堆积。

## 19.6 LRU：四条链，两次机会

回收要回答的问题是「哪一页最不值得留」。内核的答案是 **LRU（最近最少使用）近似**，
靠四条链表实现：

```
// include/linux/mmzone.h:366-377
#define LRU_BASE 0
#define LRU_ACTIVE 1
#define LRU_FILE 2

enum lru_list {
	LRU_INACTIVE_ANON = LRU_BASE,
	LRU_ACTIVE_ANON = LRU_BASE + LRU_ACTIVE,
	LRU_INACTIVE_FILE = LRU_BASE + LRU_FILE,
	LRU_ACTIVE_FILE = LRU_BASE + LRU_FILE + LRU_ACTIVE,
	LRU_UNEVICTABLE,
	NR_LRU_LISTS
};
```

`LRU_BASE=0`、`LRU_ACTIVE=1`、`LRU_FILE=2` 这三个偏移让枚举值可以用加法互相推：
`is_active_lru(lru)` 就是看它是不是 `LRU_ACTIVE_ANON` 或 `LRU_ACTIVE_FILE`（`include/linux/mmzone.h:lru_list`）。

于是有两条轴：**anon 还是 file**、**active 还是 inactive**。

- anon（匿名页）：没有后备文件，回收它的唯一办法是写进 swap。开销大。
- file（文件页）：有后备文件，干净页直接丢，脏页写回后丢。开销小。
- active：热。回收不动它，只在必要时把它**降级**到 inactive。
- inactive：候选区。回收从这里取页。

anon 与 file 分开成链，是为了让回收能在「换出匿名页」和「丢文件缓存」之间做比例选择，
而不是把两者混在一条链里按到达时间淘汰 —— 那样的话一串热缓存会把冷匿名页挤掉。

### 19.6.1 老化：PG_referenced 与访问位

页面被访问一次，不代表它热。内核要求**两次**：一次记在 folio 标志上，一次记在页表访问位上。

`folio_mark_accessed` 是访问路径上唯一需要记住的入口：

```
// mm/folio.c:426-459
void folio_mark_accessed(struct folio *folio)
{
	if (folio_test_dropbehind(folio))
		return;
	if (lru_gen_enabled()) {
		lru_gen_inc_refs(folio);
		return;
	}

	if (!folio_test_referenced(folio)) {
		folio_set_referenced(folio);
	} else if (folio_test_unevictable(folio)) {
		/*
		 * Unevictable pages are on the "LRU_UNEVICTABLE" list. But,
		 * this list is never rotated or maintained, so marking an
		 * unevictable page accessed has no effect.
		 */
	} else if (!folio_test_active(folio)) {
		/*
		 * If the folio is on the LRU, queue it for activation via
		 * cpu_fbatches.lru_activate. Otherwise, assume the folio is in a
		 * folio_batch, mark it active and it'll be moved to the active
		 * LRU on the next drain.
		 */
		if (folio_test_lru(folio))
			folio_activate(folio);
		else
			__lru_cache_activate_folio(folio);
		folio_clear_referenced(folio);
		workingset_activation(folio);
	}
	if (folio_test_idle(folio))
		folio_clear_idle(folio);
}
```

这段的分支可以直接读成一张状态机：

| 状态 | 访问一次之后 |
| --- | --- |
| inactive，未 referenced | 置 `PG_referenced`，留在 inactive |
| inactive，已 referenced | 升级到 active，并清掉 `PG_referenced` |
| active，未 referenced | 置 `PG_referenced` |
| active，已 referenced | 什么都不做 |
| unevictable | 什么都不做（这条链从不轮转） |

新分配出来的页从 inactive 开始。所以一个页面至少要**被访问两次**才会升到 active，
也就意味着刚 load 进来的数据不会被一次扫描就保护起来。
函数上方那段注释（`mm/folio.c:folio_mark_accessed`）列的正是这张表。

MGLRU（多代 LRU）打开时，`folio_mark_accessed` 直接改走 `lru_gen_inc_refs`，
不再维护 active/inactive 这套标志 —— 两条实现并存，见 19.13。

## 19.7 回收时怎么判「这一页还热不热」

扫描到 inactive 链尾的时候，`shrink_folio_list` 会调 `folio_check_references`：

```
// mm/vmscan.c:971-1035
static enum folio_references folio_check_references(struct folio *folio,
						  struct scan_control *sc)
{
	int referenced_ptes, referenced_folio;
	vma_flags_t vma_flags;

	referenced_ptes = folio_referenced(folio, 1, sc->target_mem_cgroup,
					   &vma_flags);

	/*
	 * The supposedly reclaimable folio was found to be in a VM_LOCKED vma.
	 * Let the folio, now marked Mlocked, be moved to the unevictable list.
	 */
	if (vma_flags_test(&vma_flags, VMA_LOCKED_BIT))
		return FOLIOREF_ACTIVATE;

	/*
	 * There are two cases to consider.
	 * 1) Rmap lock contention: rotate.
	 * 2) Skip the non-shared swapbacked folio mapped solely by
	 *    the exiting or OOM-reaped process.
	 */
	if (referenced_ptes == -1)
		return FOLIOREF_KEEP;

	if (lru_gen_enabled() && !lru_gen_switching()) {
		if (!referenced_ptes)
			return FOLIOREF_RECLAIM;

		return lru_gen_set_refs(folio, &vma_flags) ? FOLIOREF_ACTIVATE : FOLIOREF_KEEP;
	}

	referenced_folio = folio_test_clear_referenced(folio);

	if (referenced_ptes) {
		/*
		 * All mapped folios start out with page table
		 * references from the instantiating fault, so we need
		 * to look twice if a mapped file/anon folio is used more
		 * than once.
		 *
		 * Mark it and spare it for another trip around the
		 * inactive list.  Another page table reference will
		 * lead to its activation.
		 *
		 * Note: the mark is set for activated folios as well
		 * so that recently deactivated but used folios are
		 * quickly recovered.
		 */
		folio_set_referenced(folio);

		if (referenced_folio || referenced_ptes > 1)
			return FOLIOREF_ACTIVATE;

		/*
		 * Activate file-backed executable folios after first usage.
		 */
		if (is_exec_file_folio(folio, &vma_flags))
			return FOLIOREF_ACTIVATE;

		return FOLIOREF_KEEP;
	}

	return FOLIOREF_RECLAIM;
}
```

三个输入：

- `referenced_ptes`：`folio_referenced` 走反向映射把映射这个页的 PTE 全扫一遍，
  返回值是「有多少个 PTE 的访问位是 1」。同时它会把这些访问位**清掉** —— 这就是「老化」的物理动作：
  不清的话一个很久没碰的页会一直显示为「刚被访问过」。
- `referenced_folio`：`PG_referenced` 标志，被 `folio_test_clear_referenced` 读出并清零。
- `vma_flags`：这页被映射在什么样的 VMA 里。

判定结果有三种，`enum folio_references` 的取值：

| 返回 | 含义 |
| --- | --- |
| `FOLIOREF_RECLAIM` | 没人用，直接回收 |
| `FOLIOREF_KEEP` | 还有一次机会，放回 inactive 链再走一圈 |
| `FOLIOREF_ACTIVATE` | 升级到 active |

几个细节值得单独说：

1. `referenced_ptes == -1` 表示 rmap 锁竞争，`FOLIOREF_KEEP` 也就是「先别动」。
2. 被 `VM_LOCKED` 映射的页直接 `FOLIOREF_ACTIVATE` —— 它会被挪到 unevictable 链上，
   之后回收不再碰它。
3. 可执行文件的页在**第一次**被引用后就 activate（`mm/vmscan.c:is_exec_file_folio`）。
   代码页的换入代价高，内核给它更短的考察期。
4. 上面那句注释「所有被映射的页从实例化缺页的那一刻起就带着页表引用」
   解释了为什么要「看两次」：只被访问一次的映射页，其访问位是缺页时留下的，不算真热。

## 19.8 inactive 链该多长：inactive_is_low

active 链不能无限长，否则热数据全被保护着，回收会无页可收；
inactive 链也不能太短，否则页刚掉下来还没等第二次访问就被回收了。
`inactive_is_low` 就是那个比例控制器：

```
// mm/vmscan.c:2346-2391
/*
 * The inactive anon list should be small enough that the VM never has
 * to do too much work.
 *
 * The inactive file list should be small enough to leave most memory
 * to the established workingset on the scan-resistant active list,
 * but large enough to avoid thrashing the aggregate readahead window.
 *
 * Both inactive lists should also be large enough that each inactive
 * folio has a chance to be referenced again before it is reclaimed.
 *
 * If that fails and refaulting is observed, the inactive list grows.
 *
 * The inactive_ratio is the target ratio of ACTIVE to INACTIVE folios
 * on this LRU, maintained by the pageout code. An inactive_ratio
 * of 3 means 3:1 or 25% of the folios are kept on the inactive list.
 *
 * total     target    max
 * memory    ratio     inactive
 * -------------------------------------
 *   10MB       1         5MB
 *  100MB       1        50MB
 *    1GB       3       250MB
 *   10GB      10       0.9GB
 *  100GB      31         3GB
 *    1TB     101        10GB
 *   10TB     320        32GB
 */
static bool inactive_is_low(struct lruvec *lruvec, enum lru_list inactive_lru)
{
	enum lru_list active_lru = inactive_lru + LRU_ACTIVE;
	unsigned long inactive, active;
	unsigned long inactive_ratio;
	unsigned long gb;

	inactive = lruvec_page_state(lruvec, NR_LRU_BASE + inactive_lru);
	active = lruvec_page_state(lruvec, NR_LRU_BASE + active_lru);

	gb = (inactive + active) >> (30 - PAGE_SHIFT);
	if (gb)
		inactive_ratio = int_sqrt(10 * gb);
	else
		inactive_ratio = 1;

	return inactive * inactive_ratio < active;
}
```

它上方的注释直接给了对照表：

| 总内存 | 目标 active:inactive | inactive 上限 |
| --- | --- | --- |
| 10MB | 1:1 | 5MB |
| 100MB | 1:1 | 50MB |
| 1GB | 3:1 | 250MB |
| 10GB | 10:1 | 0.9GB |
| 100GB | 31:1 | 3GB |
| 1TB | 101:1 | 10GB |
| 10TB | 320:1 | 32GB |

比例是 `int_sqrt(10 * gb)`：内存越大，active 链占的份额越高。
理由写在注释里 —— inactive 链要大到「每个页在被回收前有机会被再引用一次」，
但又要小到「不抖动聚合预读窗口」。如果观察到 refault（刚回收又被读回来），inactive 链会被撑大。

## 19.9 分派链：shrink_node → shrink_lruvec → shrink_list → shrink_folio_list

回收的骨架是一条四层函数链：

```mermaid
flowchart TD
    A[shrink_node pgdat] --> B[shrink_lruvec 一个 memcg 的一个 node]
    B --> C[get_scan_count 决定扫哪几条链各扫多少]
    C --> D[shrink_list 按 active/inactive 分流]
    D --> E[shrink_active_list 降级]
    D --> F[shrink_inactive_list 隔离 + 回收]
    F --> G[shrink_folio_list 逐页判定]
```

`shrink_node` 是节点级入口，MGLRU 打开时它走完全不同的分支：

```
// mm/vmscan.c:6457-6472
static void shrink_node(pg_data_t *pgdat, struct scan_control *sc)
{
	unsigned long nr_reclaimed, nr_scanned, nr_node_reclaimed;
	struct lruvec *target_lruvec;
	bool reclaimable = false;

	if ((lru_gen_enabled() || lru_gen_switching()) && root_reclaim(sc)) {
		memset(&sc->nr, 0, sizeof(sc->nr));
		lru_gen_shrink_node(pgdat, sc);

		if (!lru_gen_switching())
			return;

	}

	target_lruvec = mem_cgroup_lruvec(sc->target_mem_cgroup, pgdat);
```

`lru_gen_enabled() || lru_gen_switching()` 成立且是全局回收时，
直接进 `lru_gen_shrink_node` 并**立刻返回** —— 老的那套 active/inactive 链压根不跑。
`lru_gen_switching()` 是「正在从旧 LRU 切到 MGLRU」的那个中间态，此时两条路径都要走。

`shrink_lruvec`（`mm/vmscan.c:shrink_lruvec`）负责一个 `lruvec` ——
也就是「一个 memcg 在一个 node 上」的 LRU 集合。
它的第一步是 `prepare_scan_control` 与 `get_scan_count`（见 19.10），
然后对四条链分别调 `shrink_list`：

```
// mm/vmscan.c:2332-2344
static unsigned long shrink_list(enum lru_list lru, unsigned long nr_to_scan,
				 struct lruvec *lruvec, struct scan_control *sc)
{
	if (is_active_lru(lru)) {
		if (sc->may_deactivate & (1 << is_file_lru(lru)))
			shrink_active_list(nr_to_scan, lruvec, sc, lru);
		else
			sc->skipped_deactivate = 1;
		return 0;
	}

	return shrink_inactive_list(nr_to_scan, lruvec, sc, lru);
}
```

`shrink_list` 只有 12 行，但把回收策略里最容易搞混的一点写清楚了：
**active 链不回收，只降级**。而且降级与否要看 `sc->may_deactivate` 的位，
不允许降级时只置一个 `sc->skipped_deactivate` 标志就返回 0。
这个标志会被 `shrink_node` 用来判断「这轮没回收到东西是不是因为不让降级」，进而调整下一轮。

### 19.9.1 shrink_folio_list：真正逐页判定的地方

```
// mm/vmscan.c:1158-1185
/*
 * shrink_folio_list() returns the number of reclaimed pages
 */
static unsigned int shrink_folio_list(struct list_head *folio_list,
		struct pglist_data *pgdat, struct scan_control *sc,
		struct reclaim_stat *stat, bool ignore_references,
		struct mem_cgroup *memcg)
{
	struct folio_batch free_folios;
	LIST_HEAD(ret_folios);
	LIST_HEAD(demote_folios);
	unsigned int nr_reclaimed = 0, nr_demoted = 0;
	unsigned int pgactivate = 0;
	bool do_demote_pass;
	struct swap_io_ctx ctx = {};

	folio_batch_init(&free_folios);
	memset(stat, 0, sizeof(*stat));
	cond_resched();
	do_demote_pass = can_demote(pgdat->node_id, sc, memcg);

retry:
	while (!list_empty(folio_list)) {
		struct address_space *mapping;
		struct folio *folio;
		enum folio_references references = FOLIOREF_RECLAIM;
		bool dirty, writeback;
		unsigned int nr_pages;
```

它拿到的是一条**已经从 LRU 上摘下来的链表**（`isolate_lru_folios` 干的活，
在 `mm/vmscan.c:isolate_lru_folios`），然后逐页处理。局部变量里有三个值得记住：

- `ret_folios`：这轮没回收掉的页，最后 `move_folios_to_lru` 放回去。
- `demote_folios`：可以降级到慢节点（见 19.13）的页。
- `ctx`（`struct swap_io_ctx`）：这批页的换出上下文，攒够了批量提交（见第 20 篇）。

逐页处理的主干可以概括成几次「先别急着回收」的检查：
被映射且引用计数不对的、脏页没写完的、正在回写的、`mlock` 的、
被 pin 住的（`folio_maybe_dma_pinned`）—— 每一种都有对应的 `keep_locked` / `activate_locked` 出口。
真正落到「换出」这一步的是 `folio_alloc_swap`，第 20 篇会展开。

## 19.10 get_scan_count：anon 与 file 各扫多少

「换出匿名页」和「丢文件缓存」的相对代价，由 `get_scan_count` 决定：

```
// mm/vmscan.c:2670-2702
static void get_scan_count(struct lruvec *lruvec, struct scan_control *sc,
			   unsigned long *nr)
{
	struct pglist_data *pgdat = lruvec_pgdat(lruvec);
	struct mem_cgroup *memcg = lruvec_memcg(lruvec);
	int swappiness = sc_swappiness(sc, memcg);
	u64 fraction[ANON_AND_FILE];
	u64 denominator = 0;	/* gcc */
	enum scan_balance scan_balance;
	enum lru_list lru;

	/*
	 * Proactive reclaim initiated by userspace for anonymous memory only.
	 * SWAPPINESS_ANON_ONLY is set only on the proactive reclaim path, so
	 * warn if it shows up elsewhere. When anon cannot be reclaimed (e.g.
	 * no swap), bail out instead of falling back to evicting file pages,
	 * which would violate the anon-only semantics.
	 */
	if (swappiness == SWAPPINESS_ANON_ONLY) {
		WARN_ON_ONCE(!sc->proactive);
		if (!can_reclaim_anon_pages(memcg, pgdat->node_id, sc)) {
			memset(nr, 0, sizeof(*nr) * NR_LRU_LISTS);
			return;
		}
		scan_balance = SCAN_ANON;
		goto out;
	}

	/* If we have no swap space, do not bother scanning anon folios. */
	if (!sc->may_swap || !can_reclaim_anon_pages(memcg, pgdat->node_id, sc)) {
		scan_balance = SCAN_FILE;
		goto out;
	}
```

先看两个硬门槛：

- `swappiness == SWAPPINESS_ANON_ONLY`：只有主动回收（`sc->proactive`，用户态发起的）
  会带这个值。注释说得很明确：这条路径只回收匿名内存，
  就算 anon 回收不了也**绝不退回去丢文件页** —— 那样就违背了 anon-only 的语义。
- 没有 swap 空间、或者这个 memcg 的 swap 用量已经到顶：直接 `SCAN_FILE`，
  一次都不扫 anon。`can_reclaim_anon_pages` 的完整判断在这里：

```
// mm/vmscan.c:411-440
static inline bool can_reclaim_anon_pages(struct mem_cgroup *memcg,
					  int nid,
					  struct scan_control *sc)
{
	if (memcg == NULL) {
		/*
		 * For non-memcg reclaim, is there space in any swap device?
		 * And under GFP_NOIO, is there enough swapcached anon to make
		 * scanning anon worthwhile?
		 */
		if (get_nr_swap_pages() > 0 &&
		    !reclaimable_anon_is_low(memcg, nid, sc))
			return true;
	} else {
		/*
		 * Is the memcg below its swap limit, and under GFP_NOIO does
		 * it have enough swapcached anon to make scanning worthwhile?
		 */
		if (mem_cgroup_get_nr_swap_pages(memcg) > 0 &&
		    !reclaimable_anon_is_low(memcg, nid, sc))
			return true;
	}

	/*
	 * The page can not be swapped.
	 *
	 * Can it be reclaimed from this node via demotion?
	 */
	return can_demote(nid, sc, memcg);
}
```

它比「有没有 swap」多一层：`reclaimable_anon_is_low` —— 在 `GFP_NOIO` 之下，
如果 swap cache 里的匿名页已经很少，扫 anon 就是白扫。

再看老文章里最容易写错的地方。`swappiness` 这个字段在 `struct scan_control` 里**已经不存在**了：

```
// mm/vmscan.c:92-121
	/*
	 * Scan pressure balancing between anon and file LRUs
	 */
	unsigned long	anon_cost;
	unsigned long	file_cost;

	/* Swappiness value for proactive reclaim. Always use sc_swappiness()! */
	int *proactive_swappiness;

	/* Can active folios be deactivated as part of reclaim? */
#define DEACTIVATE_ANON 1
#define DEACTIVATE_FILE 2
	unsigned int may_deactivate:2;
	unsigned int force_deactivate:1;
	unsigned int skipped_deactivate:1;

	/* zone_reclaim_mode, boost reclaim */
	unsigned int may_writepage:1;

	/* zone_reclaim_mode */
	unsigned int may_unmap:1;

	/* zone_reclaim_mode, boost reclaim, cgroup restrictions */
	unsigned int may_swap:1;

	/* Not allow cache_trim_mode to be turned on as part of reclaim? */
	unsigned int no_cache_trim_mode:1;

	/* Has cache_trim_mode failed at least once? */
	unsigned int cache_trim_mode_failed:1;
```

现在扫描比例靠两个累积出来的**代价**字段：`anon_cost` 与 `file_cost`。
它们由 `lru_cost` 记账（`mm/vmscan.c:lru_cost`），
每次回收成功都会把对应类型的代价乘上去，做不到时衰减 —— 相当于一个滑动窗口的「哪种页更好收」。
`may_deactivate` 与 `cache_trim_mode` 是两个新旋钮：

- `may_deactivate`（2 位，`DEACTIVATE_ANON` / `DEACTIVATE_FILE`）：这一轮允许把哪种 active 链降级。
  不允许时 `shrink_list` 直接跳过（见 19.9）。
- `cache_trim_mode`：当 file 链明显该收而收不动时打开，强制走更激进的缓存裁剪。
- `file_is_tiny`：当前节点的文件页少得危险，此时不要再去砍 file 链。

`swappiness` 本身还在（`int vm_swappiness = 60;`，`mm/vmscan.c:vm_swappiness`），
但它通过 `sc_swappiness(sc, memcg)` 读取，
正常回收取的是 `mem_cgroup_swappiness(memcg)`，只有主动回收才用 `sc->proactive_swappiness`。

### 19.10.1 anon 链什么时候连老化都不做

```
// mm/vmscan.c:2796-2810
/*
 * Anonymous LRU management is a waste if there is
 * ultimately no way to reclaim the memory.
 */
static bool can_age_anon_pages(struct lruvec *lruvec,
			       struct scan_control *sc)
{
	/* Aging the anon LRU is valuable if swap is present: */
	if (total_swap_pages > 0)
		return true;

	/* Also valuable if anon pages can be demoted: */
	return can_demote(lruvec_pgdat(lruvec)->node_id, sc,
			  lruvec_memcg(lruvec));
}
```

没有 swap、也没有可降级的慢节点时，给 anon 链做老化是纯浪费：
`can_age_anon_pages` 返回 false，`shrink_active_list` 就不会去碰 `LRU_ACTIVE_ANON`。
这就是为什么关掉 swap 之后，匿名内存几乎只能靠 OOM killer 解决 —— 回收路径从一开始就没打算动它。

## 19.11 THP 在回收里：拆分、-E2BIG、THP_SWPOUT_FALLBACK

透明大页（THP）在回收里是个麻烦：一个 2MB 的 folio 引用计数只要多一个，
整块就动不了。所以 `shrink_folio_list` 对大页的处理是一串「先拆，拆不了再说」：

```
// mm/vmscan.c:1371-1406
			if (folio_test_large(folio)) {
				/* cannot split folio, skip it */
				if (folio_expected_ref_count(folio) !=
				    folio_ref_count(folio) - 1)
					goto activate_locked;
				/*
				 * Split partially mapped folios right away.
				 * We can free the unmapped pages without IO.
				 */
				if (data_race(!list_empty(&folio->_deferred_list) &&
				    folio_test_partially_mapped(folio)) &&
				    split_folio_to_list(folio, folio_list))
					goto activate_locked;
			}
			ret = folio_alloc_swap(folio);
			if (ret) {
				int __maybe_unused order = folio_order(folio);

				if (!folio_test_large(folio))
					goto activate_locked_split;
				if (ret != -E2BIG)
					goto activate_locked;
				/* Fallback to swap normal pages */
				if (split_folio_to_list(folio, folio_list))
					goto activate_locked;
#ifdef CONFIG_TRANSPARENT_HUGEPAGE
				if (nr_pages >= HPAGE_PMD_NR) {
					count_memcg_folio_events(folio,
						THP_SWPOUT_FALLBACK, 1);
					count_vm_event(THP_SWPOUT_FALLBACK);
				}
#endif
				count_mthp_stat(order, MTHP_STAT_SWPOUT_FALLBACK);
				if (folio_alloc_swap(folio))
					goto activate_locked_split;
			}
```

读这段要分清三个出口：

1. **拆不动**（`folio_expected_ref_count` 不等于实际引用计数减一）：`goto activate_locked`，
   整块放回 active。宁可回收不到，也不做一次昂贵的拆分。
2. **部分映射的大页**（`folio_test_partially_mapped`）：立刻拆。
   注释说明了动机 —— 未被映射的那部分可以**不做 IO 直接释放**。
3. **换出失败返回 `-E2BIG`**：说明这个大页太大，swap 那边一次收不下。
   此时先 `split_folio_to_list` 拆成普通页，再对拆出来的块重试一次 `folio_alloc_swap`，
   并把 `THP_SWPOUT_FALLBACK` 计数加一 —— 这个计数在 `/proc/vmstat` 里能直接看到，
   它是「THP 换出退化」的现场证据。

## 19.12 一条不在老文章里的分支：降级（demotion）

内存分层的 NUMA 机器上，回收多了一个选项：**把冷页挪到慢节点，而不是丢掉**。

`shrink_folio_list` 里 `do_demote_pass` 打开时，冷页会被挂到 `demote_folios` 链表上，
循环结束后交给 `demote_folio_list`（`mm/vmscan.c:demote_folio_list`）。

后者用 `migrate_pages` 配合 `alloc_demote_folio`（`mm/vmscan.c:alloc_demote_folio`）把页搬到下一层。
降级成功也算回收成功（`mm/vmscan.c:shrink_folio_list` 起，`nr_reclaimed += nr_demoted`）。

这条路径的开关是 `can_demote`（`mm/vmscan.c:can_demote`），受 `sc->no_demotion` 限制。
它和 `can_reclaim_anon_pages` 联动：没有 swap 但能降级时，anon 页依然「可回收」。

## 19.13 MGLRU：同一件事的第二套实现

这棵树里 LRU 有两套实现，由 `lru_gen_enabled()` 切换（开关是 `mm/vmscan.c:lru_switch`）。

旧的那套就是上面讲的 active/inactive 双链 + `PG_referenced`。

新的 MGLRU（Multi-Gen LRU）用「代」代替两条链，对应一组 `lru_gen_*` 函数：

| 动作 | 函数 |
| --- | --- |
| 进程挂到某一代 | `lru_gen_add_mm`（`mm/vmscan.c:lru_gen_add_mm`） |
| 进程摘出 | `lru_gen_del_mm`（`mm/vmscan.c:lru_gen_del_mm`） |
| 回收一个 lruvec | `lru_gen_shrink_lruvec`（`mm/vmscan.c:lru_gen_shrink_lruvec`） |
| 节点初始化 | `lru_gen_init_pgdat`（`mm/vmscan.c:lru_gen_init_pgdat`） |

访问时走 `lru_gen_inc_refs`（`mm/folio.c:lru_gen_inc_refs`），回收走 `lru_gen_shrink_node`。

两套并存带来的直接后果是：`folio_mark_accessed`、`folio_check_references`、
`shrink_node` 三个函数里都有 `lru_gen_enabled()` 的分支。
读源码时看到 `lru_gen_switching()` 要意识到那是**正在切换**的中间态，
两条路径会同时跑，行为上以新代为准。

本文讲的全是旧那套。理由有两个：它是默认值，也是老文章里唯一讲的那套；
MGLRU 的「代」模型需要单独一篇才能讲清楚。

## 19.14 怎么观察回收在做什么

三组证据，按「便宜到贵」排：

**一、`/proc/vmstat` 里的扫描与回收计数。**

```bash
grep -E '^(pgscan|pgsteal|pgactivate|pgdeactivate|pgrefill|pgpgin|pgpgout|thp_swpout_fallback)' /proc/vmstat
```

`pgscan_*` 是扫了多少页，`pgsteal_*` 是回收了多少页。
`pgsteal / pgscan` 接近 0 说明**扫得很欢但什么都收不动** —— 典型的回收空转。
`pgactivate` 持续上涨说明热页在被反复升降级。

**二、`/proc/zoneinfo` 里的水位线与空闲页。**

```bash
awk '/Node|zone|pages free|min |low |high |promo /' /proc/zoneinfo
```

空闲页长期贴着 `low` 说明 kswapd 一直在追；
贴着 `min` 说明已经有人被直接回收掐住了。

**三、ftrace 上的 vmscan 事件。**

`mm/vmscan.c` 开头 `#include <trace/events/vmscan.h>`，
对应 `trace_mm_vmscan_wakeup_kswapd`、`mm_vmscan_lru_shrink_inactive` 等事件：

```bash
trace-cmd record -e vmscan -e kmem -p function_graph -F 'comm == "kswapd0"' sleep 5
```

或者更轻量地看某个线程有没有在直接回收：

```bash
cat /proc/<pid>/stack   # 看到 __alloc_pages_slowpath / try_to_free_pages 就是它
```

## 19.15 工程取舍与几个常见误判

**误判一：把「内存使用率高」当成需要加内存的理由。**
判断依据应该是 `available` 与水位线的距离，以及 `pgsteal/pgscan` 的比值。
使用率高 + 回收计数平静，是缓存被用起来了，属于设计意图。

**误判二：看到 kswapd 占 CPU 就调大 `min_free_kbytes`。**
`min_free_kbytes` 调大会把 `tmp` 撑大（见 19.2），四条线一起上移，
kswapd 醒得更频繁、目标更高。真正该看的是它醒来之后有没有收动东西。
如果 `pgsteal` 上不去，调水位线只是让它更用力地空转。

**误判三：以为 `swappiness=0` 就是「不换出」。**
在这棵树里，`swappiness` 只影响扫描比例，不再是「开关」。
要真正不换出，得 `swapoff` —— 那时 `can_reclaim_anon_pages` 返回 false，
anon 链连扫都不扫，回收只剩 file 链可用，代价是匿名内存只能等 OOM。

**取舍：直接回收换来的是低延迟还是高吞吐？**
`/proc/sys/vm/watermark_scale_factor` 调大，等于把 `LOW` 与 `HIGH` 之间的距离拉开，
kswapd 更早介入、直接回收更少发生，但空闲内存变多、缓存变少。
调小则相反。默认值 10（万分之十）是「大部分场景够用」的折中，
不是某个精确推导出来的数。

## 19.16 v7.4 相对老文章的改动

网上讲内存回收的中文材料大多停在 4.x / 5.x。下面这些是照着敲会敲不通的地方
（逐条对着本树 grep 过）：

| 老文章里通常这么写 | 现在（本树 `v7.4.0-rc3`）实际是 |
| --- | --- |
| 水位线是 min / low / high 三条 | **四条**，多了 `WMARK_PROMO`（`include/linux/mmzone.h:zone_watermarks`），由 `mm/page_alloc.c:__setup_per_zone_wmarks` 设置，memory tiering 下 kswapd 以它为目标 |
| `struct scan_control` 里有 `swappiness` 字段 | **没有了**。比例靠 `anon_cost` / `file_cost` 两个代价字段，读取走 `sc_swappiness()`（`mm/vmscan.c:sc_swappiness`） |
| 回收函数叫 `shrink_page_list` | 叫 `shrink_folio_list`（`mm/vmscan.c:shrink_folio_list`），参数是 `struct folio` |
| 隔离函数叫 `isolate_lru_pages` | 叫 `isolate_lru_folios`（`mm/vmscan.c:isolate_lru_folios`） |
| 换出时调 `add_to_swap()` | 调 `folio_alloc_swap()`（`mm/vmscan.c:folio_alloc_swap`），见第 20 篇 |
| LRU 只有一套实现 | 有两套：`lru_gen_enabled()` 决定走 MGLRU 还是老的 active/inactive |
| 回收就是「丢掉」 | 还有第三条路 **demotion**：把冷页迁到慢节点（`mm/vmscan.c:demote_folio_list` 的 `demote_folio_list`） |
| `struct page` 是回收的单位 | 单位是 `struct folio`；`folio_mark_accessed`、`folio_referenced` 都是 folio 版 |
| 页面计数看 `page_count()` | `folio_ref_count()` / `folio_expected_ref_count()` |
| THP 在回收里「会被拆分」 | 更细：拆不动就整块 activate；`-E2BIG` 才拆并计入 `THP_SWPOUT_FALLBACK`（同上） |

> 这张表只是开头。**每章末尾都会带一张本章相关的对照表** ——
> 读内核最费时间的往往不是「看不懂」，而是「看懂了老文章，敲了半天发现
> 那函数早就不在了」。

## 19.17 下一章

回收这条链走到 `shrink_folio_list` 就到了终点：再往下就是「把一个匿名页写出去」。
那件事在老文章里叫 `add_to_swap` + `swap_writepage`，在这棵树里已经完全换了一套名字，
连 swap cache 的数据结构都换了。

下一篇：[20 swap：换出换入怎么落到盘上](./20-swap-换出换入怎么落到盘上.md)
