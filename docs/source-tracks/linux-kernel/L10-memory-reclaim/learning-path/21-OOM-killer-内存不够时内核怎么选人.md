---
description: "OOM killer 怎么选人：__alloc_pages_may_oom 的五道闸、oom_badness 的算分公式与 oom_score_adj 的权重、全局与 memcg OOM 的差别、oom_reaper 为什么更快还内存、dmesg 里 OOM 日志怎么读。"
---

# OOM killer：内存不够时内核怎么选人

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | OOM killer 的完整路径：`__alloc_pages_may_oom` 的触发条件与五道提前退出的闸、`out_of_memory` 的前置检查序列、`oom_badness` 的算分公式与 `oom_score_adj` 如何改权重、`oom_evaluate_task` 与 `select_bad_process` 的选人逻辑、全局 OOM 与 `mem_cgroup_out_of_memory` 的差别、`__oom_kill_process` 到底做了什么、`oom.group` 整组杀、`oom_reaper` 为什么内存回得更快、dmesg 里 OOM 日志的读法，以及 v7.4 相对老文章的改动。全部行号与函数名取自 `/work/ai/cwork/linux-v7.4-rc3`。 | 2026-12-07 |

> 目标：把「内存真的不够了，内核决定杀谁」拆到函数与字段这一层。读完你应该能回答：
>
> - 一次分配失败到什么程度才会真的叫 OOM killer？
> - `oom_badness` 的分数是怎么算出来的，`oom_score_adj` 在里面占多大分量？
> - 全局 OOM 与 memcg OOM 在选人范围上差在哪？
> - `oom_reaper` 单独一个内核线程在干什么，为什么它比等进程自己退出快？
> - 为什么被杀掉的经常不是「最该杀的那个」？
> - dmesg 里那几行 OOM 日志，每一行在告诉你什么？
>
> 行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`）。

## 21.1 先看一条真实的 OOM 日志

OOM 发生之后 dmesg 里会留下一串输出，顺序基本固定：

```
myapp invoked oom-killer: gfp_mask=0x140dca(GFP_HIGHUSER_MOVABLE|__GFP_COMP|__GFP_ZERO), order=0, oom_score_adj=0
...
oom-kill:constraint=CONSTRAINT_NONE,nodemask=(null),cpuset=...,mems_allowed=...,task=myapp,pid=1234,uid=1000
Out of memory: Killed process 1234 (myapp) total-vm:2097152kB, anon-rss:1048576kB, file-rss:128kB, shmem-rss:0kB, UID:1000 pgtables:2048kB oom_score_adj:0
```

这四段分别来自 `dump_header`、`dump_oom_victim`、`__oom_kill_process` 三个函数，
21.13 会逐行拆开讲。先把「它为什么会走到这里」说清楚。

## 21.2 触发：分配路径上的五道闸

OOM killer 不是「内存用完就触发」，而是分配路径在**回收已经彻底失败之后**的最后一步。
入口是 `__alloc_pages_may_oom`：

```
// mm/page_alloc.c:4050-4073
static inline struct page *
__alloc_pages_may_oom(gfp_t gfp_mask, unsigned int order,
	const struct alloc_context *ac, unsigned long *did_some_progress)
{
	struct oom_control oc = {
		.zonelist = ac->zonelist,
		.nodemask = ac->nodemask,
		.memcg = NULL,
		.gfp_mask = gfp_mask,
		.order = order,
	};
	struct page *page;

	*did_some_progress = 0;

	/*
	 * Acquire the oom lock.  If that fails, somebody else is
	 * making progress for us.
	 */
	if (!mutex_trylock(&oom_lock)) {
		*did_some_progress = 1;
		schedule_timeout_uninterruptible(1);
		return NULL;
	}
```

两件事：

- `struct oom_control oc` 在栈上构造，把这次分配的上下文（zonelist、nodemask、
  gfp_mask、order）打包带走。`memcg` 是 NULL —— 分配路径触发的全局 OOM。
- `mutex_trylock(&oom_lock)`：**抢不到就直接返回**，并且把 `*did_some_progress` 置 1。
  注释说得很直白：别人正在替我们推进。这把锁是「防止多个上下文同时开杀」的串行化点。

抢到锁之后，再走一遍 freelist（带 `ALLOC_WMARK_HIGH`），这是为了接住「并行的另一次 OOM
已经把内存腾出来了」的情况。还是没有，才进入下面这一串提前退出：

```
// mm/page_alloc.c:4088-4108
	/* Coredumps can quickly deplete all memory reserves */
	if (current->flags & PF_DUMPCORE)
		goto out;
	/* The OOM killer will not help higher order allocs */
	if (order > PAGE_ALLOC_COSTLY_ORDER)
		goto out;
	/*
	 * We have already exhausted all our reclaim opportunities without any
	 * success so it is time to admit defeat. We will skip the OOM killer
	 * because it is very likely that the caller has a more reasonable
	 * fallback than shooting a random task.
	 *
	 * The OOM killer may not free memory on a specific node.
	 */
	if (gfp_mask & (__GFP_RETRY_MAYFAIL | __GFP_THISNODE))
		goto out;
	/* The OOM killer does not needlessly kill tasks for lowmem */
	if (ac->highest_zoneidx < ZONE_NORMAL)
		goto out;
	if (pm_suspended_storage())
		goto out;
```

五道闸，每一道都对应一种「杀了也白杀」或「不该杀」的场景：

| 条件 | 为什么不叫 OOM killer |
| --- | --- |
| `current->flags & PF_DUMPCORE` | coredump 会迅速吃光保留页，杀了别人也救不了自己 |
| `order > PAGE_ALLOC_COSTLY_ORDER` | 高阶分配失败往往是碎片问题，不是总量问题，注释直接写「OOM killer will not help higher order allocs」 |
| `__GFP_RETRY_MAYFAIL` 或 `__GFP_THISNODE` | 调用方明说了自己有更合理的退路，「shooting a random task」不划算 |
| `highest_zoneidx < ZONE_NORMAL` | 低端内存（DMA 区）不够，杀进程腾不出 DMA 页 |
| `pm_suspended_storage()` | 休眠写盘过程中，不能杀 |

过了这五道，才调 `out_of_memory`。

## 21.3 out_of_memory：进门之后的一串检查

```
// mm/oom_kill.c:1096-1135
bool out_of_memory(struct oom_control *oc)
{
	unsigned long freed = 0;

	if (oom_killer_disabled)
		return false;

	if (!is_memcg_oom(oc)) {
		blocking_notifier_call_chain(&oom_notify_list, 0, &freed);
		if (freed > 0 && !is_sysrq_oom(oc))
			/* Got some memory back in the last second. */
			return true;
	}

	/*
	 * If current has a pending SIGKILL or is exiting, then automatically
	 * select it.  The goal is to allow it to allocate so that it may
	 * quickly exit and free its memory.
	 */
	if (task_will_free_mem(current)) {
		mark_oom_victim(current);
		queue_oom_reaper(current);
		return true;
	}

	/*
	 * The OOM killer does not compensate for IO-less reclaim.
	 * But mem_cgroup_oom() has to invoke the OOM killer even
	 * if it is a GFP_NOFS allocation.
	 */
	if (!(oc->gfp_mask & __GFP_FS) && !is_memcg_oom(oc))
		return true;

	/*
	 * Check if there were limitations on the allocation (only relevant for
	 * NUMA and memcg) that may require different handling.
	 */
	oc->constraint = constrained_alloc(oc);
	if (oc->constraint != CONSTRAINT_MEMORY_POLICY)
		oc->nodemask = NULL;
```

按顺序读，每一条都是一个「先别杀」的理由：

1. `oom_killer_disabled` —— 整个 killer 被关掉了（`oom_killer_disable()` 在
   suspend / 特殊场景里用）。
2. 非 memcg OOM 时先通知 `oom_notify_list` 上的订阅者。
   注释：`Got some memory back in the last second.` —— 只要有人在这一秒内
   释放了内存，就不用杀。
3. `task_will_free_mem(current)` —— **当前线程自己已经在退出**
   （有 pending SIGKILL 或者 `mm` 正在被拆）。那就不挑别人了，
   直接标记当前线程为 victim，让它能用保留内存赶紧退完。
4. `!(gfp_mask & __GFP_FS)` 且不是 memcg OOM —— `GFP_NOFS` 的分配杀了别人
   也帮不上自己，直接返回。注释补了一句：memcg OOM 是例外，
   `mem_cgroup_oom()` 即使对 `GFP_NOFS` 也必须调用 killer。
5. `constrained_alloc(oc)` 算出约束（cpuset / mempolicy / memcg），
   非 `CONSTRAINT_MEMORY_POLICY` 时把 `nodemask` 清掉。

后半段是真正的动作：

```
// mm/oom_kill.c:1135-1164
		oc->nodemask = NULL;
	check_panic_on_oom(oc);

	if (!is_memcg_oom(oc) && sysctl_oom_kill_allocating_task &&
	    current->mm && !oom_unkillable_task(current) &&
	    oom_cpuset_eligible(current, oc) &&
	    current->signal->oom_score_adj != OOM_SCORE_ADJ_MIN) {
		get_task_struct(current);
		oc->chosen = current;
		oom_kill_process(oc, "Out of memory (oom_kill_allocating_task)");
		return true;
	}

	select_bad_process(oc);
	/* Found nothing?!?! */
	if (!oc->chosen) {
		dump_header(oc);
		pr_warn("Out of memory and no killable processes...\n");
		/*
		 * If we got here due to an actual allocation at the
		 * system level, we cannot survive this and will enter
		 * an endless loop in the allocator. Bail out now.
		 */
		if (!is_sysrq_oom(oc) && !is_memcg_oom(oc))
			panic("System is deadlocked on memory\n");
	}
	if (oc->chosen && oc->chosen != (void *)-1UL)
		oom_kill_process(oc, !is_memcg_oom(oc) ? "Out of memory" :
				 "Memory cgroup out of memory");
	return !!oc->chosen;
```

三个分支：

- `sysctl_oom_kill_allocating_task` 打开时，**直接杀当前线程**，不扫描。
  这是给「知道自己要什么」的运维场景用的，默认关闭。
- 否则 `select_bad_process(oc)` 扫描选人。
- 一个都没选到：`dump_header` 打印现场，然后看情况 `panic` ——
  全局 OOM 且不是 sysrq 触发时直接 `panic("System is deadlocked on memory\n")`。
  注释解释了原因：在分配器里会进入死循环，不如现在就走。

## 21.4 选人：oom_badness 的算分公式

分数函数刻意做得很简单：

```
// mm/oom_kill.c:199-237
long oom_badness(struct task_struct *p, unsigned long totalpages)
{
	long points;
	long adj;

	if (oom_unkillable_task(p))
		return LONG_MIN;

	p = find_lock_task_mm(p);
	if (!p)
		return LONG_MIN;

	/*
	 * Do not even consider tasks which are explicitly marked oom
	 * unkillable or have been already oom reaped or the are in
	 * the middle of vfork
	 */
	adj = (long)p->signal->oom_score_adj;
	if (adj == OOM_SCORE_ADJ_MIN ||
			mm_flags_test(MMF_OOM_SKIP, p->mm) ||
			in_vfork(p)) {
		task_unlock(p);
		return LONG_MIN;
	}

	/*
	 * The baseline for the badness score is the proportion of RAM that each
	 * task's rss, pagetable and swap space use.
	 */
	points = get_mm_rss_sum(p->mm) + get_mm_counter_sum(p->mm, MM_SWAPENTS) +
		mm_pgtables_bytes(p->mm) / PAGE_SIZE;
	task_unlock(p);

	/* Normalize to oom_score_adj units */
	adj *= totalpages / OOM_SCORE_ADJ_MAX;
	points += adj;

	return points;
}
```

函数上方的注释把设计意图写得很清楚：
「启发式要尽可能简单、可预测。目标是让占用内存最多的任务拿到最高分，
以避免后续再次 OOM。」

分数由两部分组成：

**第一部分：内存占用。**

```
points = get_mm_rss_sum(mm)            // 匿名页 + 文件页 + shmem 页
       + get_mm_counter_sum(mm, MM_SWAPENTS)   // 已经换出去多少
       + mm_pgtables_bytes(mm) / PAGE_SIZE     // 页表本身占的页数
```

注意它把 **swap 用量也算进去了** —— 一个把大量内存换出去、自己只剩一点 RSS 的进程，
分数并不低。这是为了避免「换出得多反而安全」的荒谬结果。

**第二部分：oom_score_adj 的调整。**

```
adj *= totalpages / OOM_SCORE_ADJ_MAX;   // 归一化到 totalpages 的尺度
points += adj;
```

`OOM_SCORE_ADJ_MAX` 是 1000。`totalpages` 在全局 OOM 时是
`totalram_pages() + total_swap_pages`（见 21.5 的 `proc_oom_score`）。
所以 `oom_score_adj` 每加 1，分数变化 `totalpages / 1000` ——
也就是「相当于多占用了总内存的千分之一」。

`oom_score_adj` 的取值范围是 `[-1000, 1000]`：

- `-1000`（`OOM_SCORE_ADJ_MIN`）：直接 `return LONG_MIN`，**永不被选**。
  这是给关键进程（sshd、监控 agent）用的免死金牌。
- 正值：加权。`+1000` 意味着分数多出整整一个 `totalpages`，
  基本等于「只要有别人可选就不选我」之外的极端 —— 实际上它会让这个进程成为首选。
- 负值：减权。

### 21.4.1 两个直接出局的条件

在算分之前还有三个 `return LONG_MIN`：

- `oom_unkillable_task(p)`：全局 init（PID 1）或者内核线程，一律不杀：

```
// mm/oom_kill.c:159-167
/* return true if the task is not adequate as candidate victim task. */
static bool oom_unkillable_task(struct task_struct *p)
{
	if (is_global_init(p))
		return true;
	if (p->flags & PF_KTHREAD)
		return true;
	return false;
}
```

- `find_lock_task_mm(p)` 返回 NULL：这个进程没有 `mm`（已经退出，或者 `kthread_use_mm` 借来的）。
  注意它是**遍历所有线程**找一个有 `mm` 的 —— 一个多线程进程里某个线程退了不影响它被选。
- `adj == OOM_SCORE_ADJ_MIN`、`mm_flags_test(MMF_OOM_SKIP, p->mm)`、或者 `in_vfork(p)`。

`MMF_OOM_SKIP` 这个标志值得记住：它由 `oom_reaper` 在「这个 mm 我处理过了」之后设置
（`mm/oom_kill.c:oom_reap_task`），也由 `exit_mmap` 设置。含义是「别再看它了」。

## 21.5 /proc 里的两个数字

```bash
cat /proc/<pid>/oom_score       # 0..2000 的分数
cat /proc/<pid>/oom_score_adj   # -1000..1000 的调整值
```

`oom_score` 是给用户态看的归一化结果：

```
// fs/proc/base.c:582-602
static int proc_oom_score(struct seq_file *m, struct pid_namespace *ns,
			  struct pid *pid, struct task_struct *task)
{
	unsigned long totalpages = totalram_pages() + total_swap_pages;
	unsigned long points = 0;
	long badness;

	badness = oom_badness(task, totalpages);
	/*
	 * Special case OOM_SCORE_ADJ_MIN for all others scale the
	 * badness value into [0, 2000] range which we have been
	 * exporting for a long time so userspace might depend on it.
	 */
	if (badness != LONG_MIN)
		points = (OOM_SCORE_ADJ_MAX +
			  badness * OOM_SCORE_ADJ_MAX / (long)totalpages) * 2 / 3;

	seq_printf(m, "%lu\n", points);

	return 0;
}
```

`totalpages` 取的是 `totalram_pages() + total_swap_pages`，
和 `oom_badness` 的第二部分用的是同一个基准。
然后把 `badness` 缩放到 `[0, 2000]`：`(1000 + badness * 1000 / totalpages) * 2 / 3`。
`OOM_SCORE_ADJ_MIN` 的进程分数是 0。

`oom_score_adj` 的读写在同一个文件里：

```
// fs/proc/base.c:1242-1256
static ssize_t oom_score_adj_read(struct file *file, char __user *buf,
					size_t count, loff_t *ppos)
{
	struct task_struct *task = get_proc_task(file_inode(file));
	char buffer[PROC_NUMBUF];
	short oom_score_adj = OOM_SCORE_ADJ_MIN;
	size_t len;

	if (!task)
		return -ESRCH;
	oom_score_adj = task->signal->oom_score_adj;
	put_task_struct(task);
	len = snprintf(buffer, sizeof(buffer), "%hd\n", oom_score_adj);
	return simple_read_from_buffer(buf, count, ppos, buffer, len);
}
```

写入侧的边界检查在 `oom_score_adj_write`（`fs/proc/base.c:oom_score_adj_write`）：
超出 `[-1000, 1000]` 返回 `-EINVAL`。
老文章里提的 `/proc/<pid>/oom_adj`（范围 -17..15）是**已废弃**的接口，
这棵树里它只是 `oom_score_adj` 的一层翻译。

## 21.6 oom_evaluate_task：谁根本没资格进候选

扫描时每个任务都会过一遍 `oom_evaluate_task`：

```
// mm/oom_kill.c:299-349
static int oom_evaluate_task(struct task_struct *task, void *arg)
{
	struct oom_control *oc = arg;
	long points;

	if (oom_unkillable_task(task))
		goto next;

	/* p may not have freeable memory in nodemask */
	if (!is_memcg_oom(oc) && !oom_cpuset_eligible(task, oc))
		goto next;

	/*
	 * This task already has access to memory reserves and is being killed.
	 * Don't allow any other task to have access to the reserves unless
	 * the task has MMF_OOM_SKIP because chances that it would release
	 * any memory is quite low.
	 */
	if (!is_sysrq_oom(oc) && tsk_is_oom_victim(task)) {
		if (mm_flags_test(MMF_OOM_SKIP, task->signal->oom_mm))
			goto next;
		goto abort;
	}

	/*
	 * If task is allocating a lot of memory and has been marked to be
	 * killed first if it triggers an oom, then select it.
	 */
	if (oom_task_origin(task)) {
		points = LONG_MAX;
		goto select;
	}

	points = oom_badness(task, oc->totalpages);
	if (points == LONG_MIN || points < oc->chosen_points)
		goto next;

select:
	if (oc->chosen)
		put_task_struct(oc->chosen);
	get_task_struct(task);
	oc->chosen = task;
	oc->chosen_points = points;
next:
	return 0;
abort:
	if (oc->chosen)
		put_task_struct(oc->chosen);
	oc->chosen = (void *)-1UL;
	return 1;
}
```

除了 `oom_unkillable_task` 和 `oom_badness` 之外，还有三处逻辑：

- **`oom_cpuset_eligible`**：非 memcg OOM 时，被杀的进程必须能在当前允许的节点上释放内存。
  注释说 `p may not have freeable memory in nodemask` —— 在 cpuset 限制之外杀了也没用。
- **已经是 victim 的进程**：如果这个任务已经被标记为 victim 且正在被杀，
  别的任务就不该再拿到保留内存 —— `goto abort` 直接终止整轮扫描，
  `oc->chosen` 被置成 `(void *)-1UL`。
  除非它带 `MMF_OOM_SKIP`（那说明它已经被处理完了，可以跳过）。
- **`oom_task_origin(task)`**：主动调用 `set_current_oom_origin()` 标记自己的进程，
  分数直接 `LONG_MAX`。这是「我知道我在干一件会吃光内存的事，出事请先杀我」的显式声明。

比较是 `points < oc->chosen_points` 就跳过，所以**同分时后扫到的胜出**。

占用最多的进程一定被杀吗？在[谁最该被杀](/labs/linux-kernel/#oom)里只改缓存的 oom_score_adj，看选人怎么翻转。

## 21.7 select_bad_process：全局与 memcg 两条扫描路

```
// mm/oom_kill.c:355-370
static void select_bad_process(struct oom_control *oc)
{
	oc->chosen_points = LONG_MIN;

	if (is_memcg_oom(oc))
		mem_cgroup_scan_tasks(oc->memcg, oom_evaluate_task, oc);
	else {
		struct task_struct *p;

		rcu_read_lock();
		for_each_process(p)
			if (oom_evaluate_task(p, oc))
				break;
		rcu_read_unlock();
	}
}
```

两条路差别在扫描范围：

| | 全局 OOM | memcg OOM |
| --- | --- | --- |
| 扫描函数 | `for_each_process(p)` 遍历所有进程 | `mem_cgroup_scan_tasks(oc->memcg, ...)` 只遍历这个 cgroup |
| 候选范围 | 全系统（减去不可杀的） | 只有这个 memcg 里的任务 |
| `totalpages` | 全系统内存 + swap | 这个 memcg 的 `memory.max` 量级 |

这个差别是容器场景里最重要的一条：**容器里 OOM，被杀的一定是这个 cgroup 里的进程**，
宿主机上别的进程完全不受影响。

## 21.8 memcg OOM：mem_cgroup_out_of_memory

memcg 达到 `memory.max` 时的入口不一样：

```
// mm/memcontrol.c:1950-1977
static bool mem_cgroup_out_of_memory(struct mem_cgroup *memcg, gfp_t gfp_mask,
				     int order)
{
	struct oom_control oc = {
		.zonelist = NULL,
		.nodemask = NULL,
		.memcg = memcg,
		.gfp_mask = gfp_mask,
		.order = order,
	};
	bool ret = true;

	if (mutex_lock_killable(&oom_lock))
		return true;

	if (mem_cgroup_margin(memcg) >= (1 << order))
		goto unlock;

	/*
	 * A few threads which were not waiting at mutex_lock_killable() can
	 * fail to bail out. Therefore, check again after holding oom_lock.
	 */
	ret = out_of_memory(&oc);

unlock:
	mutex_unlock(&oom_lock);
	return ret;
}
```

和全局路径的差别有三点：

- `oc.memcg` 被填上，`oc.zonelist` 和 `oc.nodemask` 都是 NULL ——
  不需要考虑节点限制。
- 拿的是同一把 `oom_lock`，但用 `mutex_lock_killable` 而不是 `mutex_trylock`：
  **它会等**。因为这个 cgroup 已经被限死了，不杀就永远过不去。
- 先看 `mem_cgroup_margin(memcg) >= (1 << order)`：
  拿到锁之后 margin 又够了，说明别人已经释放，直接跳过。

memcg OOM 还有一个全局路径没有的入口：`pagefault_out_of_memory`
（`mm/oom_kill.c:pagefault_out_of_memory`）。缺页路径不能持有任何锁，所以它在这里专门处理 memcg OOM，
注释写得很清楚：全局 OOM 交给分配上下文里的那个 killer 处理。

## 21.9 杀一个进程到底做了什么

选中之后是 `oom_kill_process`：

```
// mm/oom_kill.c:1001-1047
static void oom_kill_process(struct oom_control *oc, const char *message)
{
	struct task_struct *victim = oc->chosen;
	struct mem_cgroup *oom_group;
	static DEFINE_RATELIMIT_STATE(oom_rs, DEFAULT_RATELIMIT_INTERVAL,
					      DEFAULT_RATELIMIT_BURST);

	/*
	 * If the task is already exiting, don't alarm the sysadmin or kill
	 * its children or threads, just give it access to memory reserves
	 * so it can die quickly
	 */
	task_lock(victim);
	if (task_will_free_mem(victim)) {
		mark_oom_victim(victim);
		queue_oom_reaper(victim);
		task_unlock(victim);
		put_task_struct(victim);
		return;
	}
	task_unlock(victim);

	if (__ratelimit(&oom_rs)) {
		dump_header(oc);
		dump_oom_victim(oc, victim);
	}

	/*
	 * Do we need to kill the entire memory cgroup?
	 * Or even one of the ancestor memory cgroups?
	 * Check this out before killing the victim task.
	 */
	oom_group = mem_cgroup_get_oom_group(victim, oc->memcg);

	__oom_kill_process(victim, message);

	/*
	 * If necessary, kill all tasks in the selected memory cgroup.
	 */
	if (oom_group) {
		memcg_memory_event(oom_group, MEMCG_OOM_GROUP_KILL);
		mem_cgroup_print_oom_group(oom_group);
		mem_cgroup_scan_tasks(oom_group, oom_kill_memcg_member,
				      (void *)message);
		mem_cgroup_put(oom_group);
	}
}
```

它先看 victim 是不是**已经在退出**（`task_will_free_mem`）：是的话只标记 + 排 reaper，
不打印也不杀 —— 免得惊动运维。然后做两件事：`dump_header` + `dump_oom_victim`
打现场（受 `__ratelimit` 限制，避免刷屏），再查 `oom.group`（21.10）。

真正动手的是 `__oom_kill_process`：

```
// mm/oom_kill.c:905-944
static void __oom_kill_process(struct task_struct *victim, const char *message)
{
	struct task_struct *p;
	struct mm_struct *mm;
	bool can_oom_reap = true;

	p = find_lock_task_mm(victim);
	if (!p) {
		pr_info("%s: OOM victim %d (%s) is already exiting. Skip killing the task\n",
			message, task_pid_nr(victim), victim->comm);
		put_task_struct(victim);
		return;
	} else if (victim != p) {
		get_task_struct(p);
		put_task_struct(victim);
		victim = p;
	}

	/* Get a reference to safely compare mm after task_unlock(victim) */
	mm = victim->mm;
	mmgrab(mm);

	/* Raise event before sending signal: task reaper must see this */
	count_vm_event(OOM_KILL);
	memcg_memory_event_mm(mm, MEMCG_OOM_KILL);

	/*
	 * We should send SIGKILL before granting access to memory reserves
	 * in order to prevent the OOM victim from depleting the memory
	 * reserves from the user space under its control.
	 */
	do_send_sig_info(SIGKILL, SEND_SIG_PRIV, victim, PIDTYPE_TGID);
	mark_oom_victim(victim);
	pr_err("%s: Killed process %d (%s) total-vm:%lukB, anon-rss:%lukB, file-rss:%lukB, shmem-rss:%lukB, UID:%u pgtables:%lukB oom_score_adj:%d\n",
		message, task_pid_nr(victim), victim->comm, K(mm->total_vm),
		K(get_mm_counter_sum(mm, MM_ANONPAGES)),
		K(get_mm_counter_sum(mm, MM_FILEPAGES)),
		K(get_mm_counter_sum(mm, MM_SHMEMPAGES)),
		from_kuid(&init_user_ns, task_uid(victim)),
		mm_pgtables_bytes(mm) >> 10, victim->signal->oom_score_adj);
```

顺序很重要，注释解释了为什么：

> We should send SIGKILL before granting access to memory reserves
> in order to prevent the OOM victim from depleting the memory
> reserves from the user space under its control.

先发 `SIGKILL`，再 `mark_oom_victim`。`mark_oom_victim` 的作用是
**让这个进程能动用内存保留区** —— 它要退出，退出路径本身需要分配内存
（`exit_mmap` 要拆页表），如果不给它保留页，它会卡在分配上，
内存永远还不回来。

接着打那行 `Out of memory: Killed process ...`，字段含义见 21.13。

然后是**同 mm 的其他线程组**：

```
// mm/oom_kill.c:947-985
	/*
	 * Kill all user processes sharing victim->mm in other thread groups, if
	 * any.  They don't get access to memory reserves, though, to avoid
	 * depletion of all memory.  This prevents mm->mmap_lock livelock when an
	 * oom killed thread cannot exit because it requires the semaphore and
	 * its contended by another thread trying to allocate memory itself.
	 * That thread will now get access to memory reserves since it has a
	 * pending fatal signal.
	 */
	rcu_read_lock();
	for_each_process(p) {
		if (!process_shares_mm(p, mm))
			continue;
		if (same_thread_group(p, victim))
			continue;
		if (is_global_init(p)) {
			can_oom_reap = false;
			mm_flags_set(MMF_OOM_SKIP, mm);
			pr_info("oom killer %d (%s) has mm pinned by %d (%s)\n",
					task_pid_nr(victim), victim->comm,
					task_pid_nr(p), p->comm);
			continue;
		}
		/*
		 * No kthread_use_mm() user needs to read from the userspace so
		 * we are ok to reap it.
		 */
		if (unlikely(p->flags & PF_KTHREAD))
			continue;
		do_send_sig_info(SIGKILL, SEND_SIG_PRIV, p, PIDTYPE_TGID);
	}
	rcu_read_unlock();

	if (can_oom_reap)
		queue_oom_reaper(victim);

	mmdrop(mm);
	put_task_struct(victim);
}
```

如果别的进程 `share_mm`（比如 `clone` 出来的进程或 `vfork` 的孩子），
它们也要一起杀，但**不给保留内存**（注释：to avoid depletion of all memory）。

例外是全局 init 共享了这个 mm —— 那就不能 reap，打印一行
`oom killer %d (%s) has mm pinned by %d (%s)` 并置 `MMF_OOM_SKIP`。

最后 `queue_oom_reaper(victim)`。

## 21.10 oom.group：一次杀一整组

有些负载是一组进程协作的（worker 池、supervisor + children），只杀一个往往没用 ——
剩下的进程会立刻把内存再吃满。

cgroup v2 的 `memory.oom.group` 就是为这个准备的：

```
// mm/oom_kill.c:1028-1046
	/*
	 * Do we need to kill the entire memory cgroup?
	 * Or even one of the ancestor memory cgroups?
	 * Check this out before killing the victim task.
	 */
	oom_group = mem_cgroup_get_oom_group(victim, oc->memcg);

	__oom_kill_process(victim, message);

	/*
	 * If necessary, kill all tasks in the selected memory cgroup.
	 */
	if (oom_group) {
		memcg_memory_event(oom_group, MEMCG_OOM_GROUP_KILL);
		mem_cgroup_print_oom_group(oom_group);
		mem_cgroup_scan_tasks(oom_group, oom_kill_memcg_member,
				      (void *)message);
		mem_cgroup_put(oom_group);
	}
```

`mem_cgroup_get_oom_group`（`mm/memcontrol.c:mem_cgroup_get_oom_group`）从 victim 所在的 memcg
往上找**第一个**设置了 `oom.group` 的祖先 cgroup。

然后 `mem_cgroup_scan_tasks(oom_group, oom_kill_memcg_member, ...)`
把这个 cgroup 里的任务全部走一遍 `__oom_kill_process`。

代价要算清楚：整组杀意味着一个失控的 worker 能把整个 cgroup 的进程都带走。
`memory.oom.group=1` 之前先想清楚这个 cgroup 里有没有「不能被杀」的东西。

## 21.11 oom_reaper：为什么内存回得更快

被 SIGKILL 的进程退出时要走 `exit_mmap`，那是一个相对慢的路径。
`oom_reaper` 这个内核线程绕开它，**直接去拆 victim 的地址空间**。

排队不是立刻的：

```
// mm/oom_kill.c:670-689
/*
 * Give the OOM victim time to exit naturally before invoking the oom_reaping.
 * The timers timeout is arbitrary... the longer it is, the longer the worst
 * case scenario for the OOM can take. If it is too small, the oom_reaper can
 * get in the way and release resources needed by the process exit path.
 * e.g. The futex robust list can sit in Anon|Private memory that gets reaped
 * before the exit path is able to wake the futex waiters.
 */
#define OOM_REAPER_DELAY (2*HZ)
static void queue_oom_reaper(struct task_struct *tsk)
{
	/* mm is already queued? */
	if (mm_flags_test_and_set(MMF_OOM_REAP_QUEUED, tsk->signal->oom_mm))
		return;

	get_task_struct(tsk);
	timer_setup(&tsk->oom_reaper_timer, wake_oom_reaper, 0);
	tsk->oom_reaper_timer.expires = jiffies + OOM_REAPER_DELAY;
	add_timer(&tsk->oom_reaper_timer);
}
```

`OOM_REAPER_DELAY` 是 `2*HZ`。注释解释了为什么要有延迟：
给 victim 一点时间自然退出 —— 延迟越长，OOM 的最坏情况越久；
延迟太短，reaper 会抢走退出路径需要的资源（比如 futex robust list 可能在
被 reap 的匿名内存里，reap 早了等待者就永远醒不来）。

真正的拆解在 `__oom_reap_task_mm`：

```
// mm/oom_kill.c:506-546
static bool __oom_reap_task_mm(struct mm_struct *mm)
{
	struct vm_area_struct *vma;
	bool ret = true;
	MA_STATE(mas, &mm->mm_mt, ULONG_MAX, ULONG_MAX);

	/*
	 * Tell all users of get_user/copy_from_user etc... that the content
	 * is no longer stable. No barriers really needed because unmapping
	 * should imply barriers already and the reader would hit a page fault
	 * if it stumbled over a reaped memory.
	 */
	mm_flags_set(MMF_UNSTABLE, mm);

	/*
	 * It might start racing with the dying task and compete for shared
	 * resources - e.g. page table lock contention has been observed.
	 * Reduce those races by reaping the oom victim from the other end
	 * of the address space.
	 */
	mas_for_each_rev(&mas, vma, 0) {
		if (vma->vm_flags & (VM_HUGETLB|VM_PFNMAP))
			continue;

		/*
		 * Only anonymous pages have a good chance to be dropped
		 * without additional steps which we cannot afford as we
		 * are OOM already.
		 *
		 * We do not even care about fs backed pages because all
		 * which are reclaimable have already been reclaimed and
		 * we do not want to block exit_mmap by keeping mm ref
		 * count elevated without a good reason.
		 */
		if (vma_is_anonymous(vma) || !(vma->vm_flags & VM_SHARED)) {
			if (zap_vma_for_reaping(vma))
				ret = false;
		}
	}

	return ret;
```

几个要点：

- 先置 `MMF_UNSTABLE`：`get_user` / `copy_from_user` 的使用者会知道这块内容不再可信。
  注释说不需要屏障，因为 unmap 本身已经隐含了屏障。
- **倒着扫**（`mas_for_each_rev`）：从地址空间的高端往低端拆。
  注释说这是为了减少和正在退出的线程竞争 —— 页表锁竞争是实测观察到的。
- 跳过 `VM_HUGETLB` 与 `VM_PFNMAP`：这两类内存不是普通匿名页。
- 只拆匿名 VMA 或非共享 VMA。注释说得很直白：
  「我们甚至不管 fs backed 的页，因为可回收的早就被回收了；
  而且不想为了它抬高 mm 引用计数而阻塞 `exit_mmap`」。

外层 `oom_reap_task_mm` 与重试逻辑：

```
// mm/oom_kill.c:595-625
#define MAX_OOM_REAP_RETRIES 10
static void oom_reap_task(struct task_struct *tsk)
{
	int attempts = 0;
	struct mm_struct *mm = tsk->signal->oom_mm;

	/* Retry the mmap_read_trylock(mm) a few times */
	while (attempts++ < MAX_OOM_REAP_RETRIES && !oom_reap_task_mm(tsk, mm))
		schedule_timeout_idle(HZ/10);

	if (attempts <= MAX_OOM_REAP_RETRIES ||
	    mm_flags_test(MMF_OOM_SKIP, mm))
		goto done;

	pr_info("oom_reaper: unable to reap pid:%d (%s)\n",
		task_pid_nr(tsk), tsk->comm);
	sched_show_task(tsk);
	debug_show_all_locks();

done:
	tsk->oom_reaper_list = NULL;

	/*
	 * Hide this mm from OOM killer because it has been either reaped or
	 * somebody can't call mmap_write_unlock(mm).
	 */
	mm_flags_set(MMF_OOM_SKIP, mm);

	/* Drop a reference taken by queue_oom_reaper */
	put_task_struct(tsk);
}
```

`MAX_OOM_REAP_RETRIES` 是 10 次，每次之间 `schedule_timeout_idle(HZ/10)`。
拿不到 `mmap_read_lock`（`mmap_read_trylock` 失败）就重试。

重试用完还是不行，打印 `oom_reaper: unable to reap pid:%d (%s)`，
并把现场（`sched_show_task` + `debug_show_all_locks`）打出来 ——
这种情况通常说明有东西长期持有 mmap 写锁。

无论成功失败，最后都置 `MMF_OOM_SKIP`：这个 mm 已经被处理过，
OOM killer 下一轮不要再选它。

## 21.12 为什么被杀的总不是「最该杀的」

这是 OOM killer 最被抱怨的一点。原因有四个，都在代码里：

**一、分数只看内存量，不看「谁导致的」。**
`oom_badness` 里没有任何「是不是这个进程把内存吃光的」的信息。
一个恰好在 OOM 时刻分配了一大块内存的无辜进程，分数会比一个慢慢泄漏的老进程高。
`oom_score_adj` 是唯一能表达「谁该背锅」的地方，得由运维自己设置。

**二、swappiness 让「被换出的」进程更安全。**
`points` 用的是 RSS + swapents + 页表。理论上换出得多分数不低，
但如果一个进程大部分内存是**共享的**（`get_mm_rss_sum` 只算它自己的映射），
它的分数会低于实际占用。共享内存的大户（memcached 之类）经常因此逃过。

**三、oom_reaper 与 MMF_OOM_SKIP 让同一个进程不会被反复选中。**
reaper 处理过的 mm 会被 `MMF_OOM_SKIP` 标记（`mm/oom_kill.c:oom_reap_task`），
下一轮 `oom_badness` 直接返回 `LONG_MIN`。这是对的 ——
但也意味着「第一次没杀干净」时，选人会跳过它。

**四、约束会缩小候选集。**
`oom_cpuset_eligible` 把候选限制在能释放当前节点内存的进程上；
memcg OOM 把候选限制在这个 cgroup 里。
所以「谁被杀」很大程度上由**触发 OOM 的上下文**决定，而不是由谁最该死决定。

工程上的结论：`oom_score_adj` 是唯一的抓手。给关键进程设 `-1000`（免死），
给已知的内存大户设正值（优先被杀）。这两件事做完之前，
讨论「OOM killer 为什么选错了人」没有意义。

## 21.13 dmesg 里的 OOM 行怎么读

第一行，来自 `dump_header`：

```
// mm/oom_kill.c:449-468
static void dump_header(struct oom_control *oc)
{
	pr_warn("%s invoked oom-killer: gfp_mask=%#x(%pGg), order=%d, oom_score_adj=%d\n",
		current->comm, oc->gfp_mask, &oc->gfp_mask, oc->order,
			current->signal->oom_score_adj);
	if (!IS_ENABLED(CONFIG_COMPACTION) && oc->order)
		pr_warn("COMPACTION is disabled!!!\n");

	dump_stack();
	if (is_memcg_oom(oc))
		mem_cgroup_print_oom_meminfo(oc->memcg);
	else {
		__show_mem(SHOW_MEM_FILTER_NODES, oc->nodemask, gfp_zone(oc->gfp_mask));
		if (should_dump_unreclaim_slab())
			dump_unreclaimable_slab();
	}
	mem_cgroup_show_protected_memory(oc->memcg);
	if (sysctl_oom_dump_tasks)
		dump_tasks(oc);
}
```

```
myapp invoked oom-killer: gfp_mask=0x140dca(GFP_HIGHUSER_MOVABLE|__GFP_COMP|__GFP_ZERO), order=0, oom_score_adj=0
```

| 字段 | 怎么读 |
| --- | --- |
| `myapp` | **触发 OOM 的线程**的名字。注意它不是被杀的那个 |
| `gfp_mask` | 这次分配的标志。`GFP_HIGHUSER_MOVABLE` 说明是用户态普通分配；`GFP_KERNEL` / `GFP_NOFS` 说明是内核在分配，通常指向 slab 或文件系统 |
| `order` | 分配阶数。`order=0` 是普通页；高阶说明是 THP 或大块内核分配 |
| `oom_score_adj` | 触发者自己的调整值 |

`dump_header` 之后还有 `dump_stack()`（触发者的栈）、
`__show_mem`（全局）或 `mem_cgroup_print_oom_meminfo`（memcg）。

再往下是 `dump_unreclaimable_slab`（不可回收 slab 比所有用户内存还多时），
以及 `sysctl_oom_dump_tasks` 打开时的 `dump_tasks`（每个进程的内存清单）。

第二行，来自 `dump_oom_victim`：

```
oom-kill:constraint=CONSTRAINT_NONE,nodemask=(null),cpuset=...,mems_allowed=...,task=myapp,pid=1234,uid=1000
```

`constraint` 告诉你 OOM 的性质：`CONSTRAINT_NONE` 是全局 OOM，
`CONSTRAINT_CPUSET` / `CONSTRAINT_MEMORY_POLICY` / `CONSTRAINT_MEMCG` 分别对应三种受限场景。
`task` / `pid` 这里是**被杀的那个**。

第三行，来自 `__oom_kill_process`：

```
Out of memory: Killed process 1234 (myapp) total-vm:2097152kB, anon-rss:1048576kB, file-rss:128kB, shmem-rss:0kB, UID:1000 pgtables:2048kB oom_score_adj:0
```

| 字段 | 含义 |
| --- | --- |
| `total-vm` | 虚拟地址空间大小，不是占用 |
| `anon-rss` | 匿名驻留页 —— 真正吃内存的部分 |
| `file-rss` | 文件页驻留（映射的文件） |
| `shmem-rss` | shmem / tmpfs 驻留 |
| `pgtables` | 页表本身占的内存 |
| `oom_score_adj` | 它的调整值。`-1000` 的进程本不该出现在这里 |

第四类，来自 `oom_reaper`（如果 reap 成功）：

```
oom_reaper: reaped process 1234 (myapp), now anon-rss:0kB, file-rss:0kB, shmem-rss:0kB
```

看到这一行说明 reaper 生效了，内存已经还回来了。

## 21.14 工程取舍与踩坑

**取舍一：`vm.panic_on_oom` 设不设。**
设 0（默认）：杀进程，系统活下来。设 1：全局 OOM 时 panic。
设 2：memcg OOM 也 panic。
容器宿主上通常保持 0；做内存确定性测试的机器上有时设 1 ——
因为「杀错人导致数据不一致」比「挂掉」更难查。

**取舍二：`vm.oom_kill_allocating_task`。**
打开之后不扫描，直接杀触发 OOM 的线程。好处是快、结果可预测；
坏处是一个无辜的分配者会替真正的内存大户背锅。
只有在你清楚「谁在分配谁就负责」的场景里才开。

**取舍三：memcg 的 `memory.max` 与 `memory.high`。**
`memory.high` 是软限制，超了只回收不杀；`memory.max` 是硬限制，超了就 OOM。
把 `high` 设得比 `max` 低一截，等于给回收留出提前量，
OOM 的次数会跟着降下来。

**踩坑一：把容器里的 OOM 当成宿主机内存不够。**
看 `constraint` 字段。`CONSTRAINT_MEMCG` 就是 cgroup 自己的事，
宿主机 `free` 看着还很宽裕是正常的。

**踩坑二：给关键进程设了 `oom_score_adj=-1000` 就以为万事大吉。**
`OOM_SCORE_ADJ_MIN` 只是**不参与打分**。如果它自己触发了 OOM 并且
`task_will_free_mem` 不成立，它依然可能被选中。

它带 `-1000` 时 `out_of_memory` 的 `oom_kill_allocating_task` 分支会跳过它，
但那只覆盖了一条路径。稳妥的做法是同时把它的内存用量限制在 memcg 里。

**踩坑三：OOM 之后不查 `dmesg`，只看监控的「内存使用率」。**
OOM 是**事件**，不是状态。监控面板上的使用率曲线在 OOM 那一刻往往是平滑的 ——
因为被杀进程一死，曲线立刻掉下去，看起来像「恢复正常」。
真正需要盯的是 `oom_kill` 计数：

```bash
grep -E 'oom_kill' /proc/vmstat
# cgroup v2
cat /sys/fs/cgroup/<path>/memory.events
# 历史
journalctl -k --grep 'Out of memory'
```

**校验：手动触发一次 OOM 观察全流程。**

```bash
# 开一个 memcg，限 64MB，然后在里面分配 200MB
mkdir /sys/fs/cgroup/oomtest
echo 64M > /sys/fs/cgroup/oomtest/memory.max
echo 0   > /sys/fs/cgroup/oomtest/memory.swap.max
sh -c 'echo $$ > /sys/fs/cgroup/oomtest/cgroup.procs; exec python3 -c "x=bytearray(200*1024*1024)"'
dmesg | tail -30
```

这比在生产上等着 OOM 发生可靠得多，也能顺便确认 `oom_reaper` 那几行会不会出现。

## 21.15 v7.4 相对老文章的改动

网上讲 OOM killer 的中文材料大多停在 4.x / 5.x。下面这些是照着敲会敲不通的地方
（逐条对着本树 grep 过）：

| 老文章里通常这么写 | 现在（本树 `v7.4.0-rc3`）实际是 |
| --- | --- |
| 用 `/proc/<pid>/oom_adj`（-17..15） | 早已废弃，现在只有 `/proc/<pid>/oom_score_adj`（-1000..1000），见 `fs/proc/base.c:oom_score_adj_write` |
| `oom_badness` 里有 `oom_adj` 的换算 | 只有 `oom_score_adj`：`adj *= totalpages / OOM_SCORE_ADJ_MAX`（`mm/oom_kill.c:oom_badness`） |
| OOM 只分全局和 memcg | 约束更细：`enum oom_constraint` 有 NONE / CPUSET / MEMORY_POLICY / MEMCG 四种（`mm/oom_kill.c:oom_constraint_text` 起的 `oom_constraint_text`） |
| 杀完就完了 | 有 `oom_reaper` 线程异步拆地址空间，延迟 `2*HZ`、最多重试 10 次（`mm/oom_kill.c:MAX_OOM_REAP_RETRIES`） |
| 没有「整组杀」 | cgroup v2 的 `memory.oom.group`（`mm/oom_kill.c:oom_kill_process` 起） |
| 没有主动释放内存的系统调用 | 有 `process_mrelease()`（`mm/oom_kill.c:process_mrelease`），拿 pidfd 让内核立刻 reap 一个正在退出的进程 |
| memcg OOM 入口是 `mem_cgroup_oom()` | 入口是 `mem_cgroup_out_of_memory()`（`mm/memcontrol.c:mem_cgroup_out_of_memory`）；另有缺页路径的 `pagefault_out_of_memory()`（`mm/oom_kill.c:pagefault_out_of_memory`） |
| `__oom_kill_process` 先标记再发信号 | 顺序是**先 SIGKILL 再 `mark_oom_victim`**（`mm/oom_kill.c:mark_oom_victim`），注释解释了原因：防止 victim 从用户态把保留内存耗光 |
| 单位是 `struct page`，用 `page_mapcount` | 全部换成了 folio 语义：`mm_pgtables_bytes`、`get_mm_counter_sum`、`find_lock_task_mm` |
| `dump_header` 打印全部任务 | 受 `sysctl_oom_dump_tasks`（`mm/oom_kill.c:sysctl_oom_dump_tasks`，默认 1）与 `__ratelimit(&oom_rs)`（`mm/oom_kill.c:dump_header`）双重限制 |

> 这张表只是开头。**每章末尾都会带一张本章相关的对照表** ——
> 读内核最费时间的往往不是「看不懂」，而是「看懂了老文章，敲了半天发现
> 那函数早就不在了」。

## 21.16 下一章

内存这一站到这里收尾：回收、swap、OOM 三条路走完，
「内核怎么把资源管住」这件事在内存上就齐了。

下一站换到另一条正交的轴上 —— **内核怎么保证这件事只有被允许的人能做**。
一次系统调用从用户态进来，要穿过 LSM、seccomp、能力检查这一串关卡，
才知道它到底能不能执行。

下一篇：[22 LSM：一次系统调用的安全检查路径](../../L11-security/learning-path/22-LSM-一次系统调用的安全检查路径.md)
