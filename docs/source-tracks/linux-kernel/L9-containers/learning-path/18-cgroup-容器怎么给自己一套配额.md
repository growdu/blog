---
description: "cgroup 到底改了内核的什么：cgroup 树与 cgroup_root 的区别、css_set 怎么记录任务在哪个 cgroup、v2 的控制文件、subtree_control 与「no internal process」规则、cgroup.procs 写入后的迁移路径、四个控制器怎么记账。"
---

# cgroup：容器怎么给自己一套配额

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | cgroup 全链路：`struct cgroup` 树节点与 `struct cgroup_root` 层级根的区别；`struct cgroup_subsys_state` 与 `struct css_set` 这套「任务在哪个 cgroup」的记账结构；v2 的控制文件清单与 `cgroup_file_name` 的前缀规则；`subtree_control` 怎么开控制器；「no internal process」规则为什么存在；写 `cgroup.procs` 之后从 `__cgroup_procs_write` 到 `cgroup_migrate_execute` 的完整迁移路径；`cgroup_mkdir` 与 `cgroup.kill`；pids / memory / cpu / io 四个控制器各自的记账结构与限流点；cpuset、freezer、misc、dmem 这些扩展；以及 cgroup 为什么只管「用量」不管「可见性」。 | 2026-12-07 |

> 目标：把「cgroup 到底改了内核的什么」拆到字段与函数这一层。读完你应该能回答：
>
> - cgroup 是一棵树还是一棵森林？
> - 任务「在某个 cgroup 里」这件事，内核记在哪？
> - `cgroup.controllers` 和 `cgroup.subtree_control` 有什么区别？
> - 为什么一个 cgroup 里不能既有进程、又给子 cgroup 开控制器？
> - 往 `cgroup.procs` 里写一个 pid，内核做了哪几步？
> - `memory.max` 超了会怎样？`memory.high` 超了又会怎样？
> - `cpu.max` 是怎么变成调度器能用的东西的？
> - cgroup 能限制 CPU 吗？能限制内存吗？能限制进程数吗？
> - cgroup 能隔离文件吗？
>
> 行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`）。

## 18.1 cgroup 是什么：给进程记一本账

上一篇讲 namespace，内核改的是「**进程看到什么**」。
这一篇改的是「**进程能用多少**」。

cgroup 的用户态接口非常朴素——一个目录树，每个目录下面有一堆文件。
往 `cgroup.procs` 里写一个 pid，进程就被「记账」到那个目录上；
写 `memory.max`、`cpu.max`、`pids.max`，就是给这本账定额度。

内核里对应的结构体是 `struct cgroup`：

```c
// include/linux/cgroup-defs.h:486-500
struct cgroup {
	/* self css with NULL ->ss, points back to this cgroup */
	struct cgroup_subsys_state self;

	unsigned long flags;		/* "unsigned long" so bitops work */

	/*
	 * The depth this cgroup is at.  The root is at depth zero and each
	 * step down the hierarchy increments the level.  This along with
	 * ancestors[] can determine whether a given cgroup is a
	 * descendant of another without traversing the hierarchy.
	 */
	int level;

	/* Maximum allowed descent tree depth */
```

三个字段先记住：

- `self`——指向自己的 `cgroup_subsys_state`，`ss` 为 `NULL`，用来反查。
- `level`——深度，根是 0，每往下一层加 1。判断「是不是祖先」靠它。
- `subsys[]`——**每个控制器在这个 cgroup 上的状态**，一个控制器一个槽位。

`kn` 是 kernfs 节点——cgroup 目录树其实就是一棵 kernfs 树。

## 18.2 树还是森林：cgroup 与 cgroup_root

一个 cgroup 树叫一个 **hierarchy**。hierarchy 的根不是 `struct cgroup`，
而是一个单独的 `struct cgroup_root`：

```c
// include/linux/cgroup-defs.h:666-700
struct cgroup_root {
	struct kernfs_root *kf_root;

	/* The bitmask of subsystems attached to this hierarchy */
	unsigned int subsys_mask;

	/* Unique id for this hierarchy. */
	int hierarchy_id;

	/* A list running through the active hierarchies */
	struct list_head root_list;
	struct rcu_head rcu;	/* Must be near the top */

	/* Number of cgroups in the hierarchy, used only for /proc/cgroups */
	atomic_t nr_cgrps;

	/* Hierarchy-specific flags */
	unsigned int flags;

	/* The path to use for release notifications. */
	char release_agent_path[PATH_MAX];

	/* The name for this hierarchy - may be empty */
	char name[MAX_CGROUP_ROOT_NAMELEN];

	/*
	 * The root cgroup. The containing cgroup_root will be destroyed on its
	 * release. This must be embedded last due to flexible array at the end
	 * of struct cgroup.
	 */
	struct cgroup cgrp;
};

/*
 * struct cftype: handler definitions for cgroup control files
```

关键字段：

- `subsys_mask`——**这个 hierarchy 上挂了哪些控制器**。
- `hierarchy_id`——层级编号，`/proc/cgroups` 里能看到。
- `kf_root`——对应的 kernfs 根，挂载点就挂在这儿。
- `cgrp`——根 cgroup。注释写得很清楚：它必须**嵌在结构体最后**，
  因为 `struct cgroup` 尾部有柔性数组。

v1 和 v2 的差别就在这儿：

| | v1 | v2 |
| --- | --- | --- |
| hierarchy 数量 | **每个控制器一个** | **只有一个** |
| 挂载 | `mount -t cgroup -o memory none /sys/fs/cgroup/memory` | `mount -t cgroup2 none /sys/fs/cgroup` |
| 控制器能否混在一棵树里 | 不能 | 能 |

v1 里 memory、cpu、pids 各挂各的树，彼此不通。
v2 把所有控制器放进**同一棵树**，一个 cgroup 同时受多个控制器管——
这才是容器需要的形态。

v1 的挂载逻辑在 `kernel/cgroup/cgroup-v1.c`，
其中 `cgroup1_root_to_use()` 负责找到或新建一个 root：

```c
// kernel/cgroup/cgroup-v1.c:1160-1180
static int cgroup1_root_to_use(struct fs_context *fc)
{
	struct cgroup_fs_context *ctx = cgroup_fc2context(fc);
	struct cgroup_root *root;
	struct cgroup_subsys *ss;
	int i, ret;

	/* First find the desired set of subsystems */
	ret = check_cgroupfs_options(fc);
	if (ret)
		return ret;

	/*
	 * Destruction of cgroup root is asynchronous, so subsystems may
	 * still be dying after the previous unmount.  Let's drain the
	 * dying subsystems.  We just need to ensure that the ones
	 * unmounted previously finish dying and don't care about new ones
	 * starting.  Testing ref liveliness is good enough.
	 */
	for_each_subsys(ss, i) {
		if (!(ctx->subsys_mask & (1 << i)) ||
```

## 18.3 控制器：cgroup_subsys 与 cgroup_subsys_state

「控制器」在代码里是 `struct cgroup_subsys`——一个 vtable：

```c
// include/linux/cgroup-defs.h:792-822
struct cgroup_subsys {
	struct cgroup_subsys_state *(*css_alloc)(struct cgroup_subsys_state *parent_css);
	int (*css_online)(struct cgroup_subsys_state *css);
	void (*css_offline)(struct cgroup_subsys_state *css);
	void (*css_released)(struct cgroup_subsys_state *css);
	void (*css_free)(struct cgroup_subsys_state *css);
	void (*css_reset)(struct cgroup_subsys_state *css);
	void (*css_killed)(struct cgroup_subsys_state *css);
	void (*css_rstat_flush)(struct cgroup_subsys_state *css, int cpu);
	int (*css_extra_stat_show)(struct seq_file *seq,
				   struct cgroup_subsys_state *css);
	int (*css_local_stat_show)(struct seq_file *seq,
				   struct cgroup_subsys_state *css);

	int (*can_attach)(struct cgroup_taskset *tset);
	void (*cancel_attach)(struct cgroup_taskset *tset);
	void (*attach)(struct cgroup_taskset *tset);
	int (*can_fork)(struct task_struct *task,
			struct css_set *cset);
	void (*cancel_fork)(struct task_struct *task, struct css_set *cset);
	void (*fork)(struct task_struct *task);
	void (*exit)(struct task_struct *task);
	void (*release)(struct task_struct *task);
	void (*bind)(struct cgroup_subsys_state *root_css);

	bool early_init:1;

	/*
	 * If %true, the controller, on the default hierarchy, doesn't show
	 * up in "cgroup.controllers" or "cgroup.subtree_control", is
	 * implicitly enabled on all cgroups on the default hierarchy, and
```

回调分成几组：

- **生命周期**：`css_alloc` / `css_online` / `css_offline` / `css_released` / `css_free`。
- **迁移**：`can_attach` / `attach` / `cancel_attach`。
- **进程事件**：`can_fork` / `fork` / `exit` / `release`。
- **统计**：`css_rstat_flush` / `css_extra_stat_show` / `css_local_stat_show`。

而 `css_alloc` 分配出来的东西，是 `struct cgroup_subsys_state`：

```c
// include/linux/cgroup-defs.h:181-199
struct cgroup_subsys_state {
	/* PI: the cgroup that this css is attached to */
	struct cgroup *cgroup;

	/* PI: the cgroup subsystem that this css is attached to */
	struct cgroup_subsys *ss;

	/* reference count - access via css_[try]get() and css_put() */
	struct percpu_ref refcnt;

	/*
	 * Depending on the context, this field is initialized
	 * via css_rstat_init() at different places:
	 *
	 * when css is associated with cgroup::self
	 *   when css->cgroup is the root cgroup
	 *     performed in cgroup_init()
	 *   when css->cgroup is not the root cgroup
	 *     performed in cgroup_create()
```

`cgroup_subsys_state` 简称 **css**。它只做两件事：
记住「我属于哪个 cgroup」（`->cgroup`）和「我是哪个控制器」（`->ss`）。
控制器自己的私有数据放在 css 结构体的**第一个成员**：

```c
struct pids_cgroup {
	struct cgroup_subsys_state	css;
	/* ... */
};
```

所以 `css_pids(css)` 就是 `container_of(css, struct pids_cgroup, css)`。

控制器清单写在 `include/linux/cgroup_subsys.h` 里：

```c
// include/linux/cgroup_subsys.h:16-52
#if IS_ENABLED(CONFIG_CGROUP_SCHED)
SUBSYS(cpu)
#endif

#if IS_ENABLED(CONFIG_CGROUP_CPUACCT)
SUBSYS(cpuacct)
#endif

#if IS_ENABLED(CONFIG_BLK_CGROUP)
SUBSYS(io)
#endif

#if IS_ENABLED(CONFIG_MEMCG)
SUBSYS(memory)
#endif

#if IS_ENABLED(CONFIG_CGROUP_DEVICE)
SUBSYS(devices)
#endif

#if IS_ENABLED(CONFIG_CGROUP_FREEZER)
SUBSYS(freezer)
#endif

#if IS_ENABLED(CONFIG_CGROUP_NET_CLASSID)
SUBSYS(net_cls)
#endif

#if IS_ENABLED(CONFIG_CGROUP_PERF)
SUBSYS(perf_event)
#endif

#if IS_ENABLED(CONFIG_CGROUP_NET_PRIO)
SUBSYS(net_prio)
#endif

#if IS_ENABLED(CONFIG_CGROUP_HUGETLB)
```

这个头文件**自己不含任何定义**——它是一张清单，
被四个地方用不同的 `SUBSYS` 宏 `#include` 进去：

```c
// kernel/cgroup/cgroup.c:142-163
/* generate an array of cgroup subsystem pointers */
#define SUBSYS(_x) [_x ## _cgrp_id] = &_x ## _cgrp_subsys,
struct cgroup_subsys *cgroup_subsys[] = {
#include <linux/cgroup_subsys.h>
};
#undef SUBSYS

/* array of cgroup subsystem names */
#define SUBSYS(_x) [_x ## _cgrp_id] = #_x,
static const char *cgroup_subsys_name[] = {
#include <linux/cgroup_subsys.h>
};
#undef SUBSYS

/* array of static_keys for cgroup_subsys_enabled() and cgroup_subsys_on_dfl() */
#define SUBSYS(_x)								\
	DEFINE_STATIC_KEY_TRUE(_x ## _cgrp_subsys_enabled_key);			\
	DEFINE_STATIC_KEY_TRUE(_x ## _cgrp_subsys_on_dfl_key);			\
	EXPORT_SYMBOL_GPL(_x ## _cgrp_subsys_enabled_key);			\
	EXPORT_SYMBOL_GPL(_x ## _cgrp_subsys_on_dfl_key);
#include <linux/cgroup_subsys.h>
#undef SUBSYS
```

再加上 `include/linux/cgroup-defs.h` 里的那个：

```c
// include/linux/cgroup-defs.h:42-48
/* define the enumeration of all cgroup subsystems */
#define SUBSYS(_x) _x ## _cgrp_id,
enum cgroup_subsys_id {
#include <linux/cgroup_subsys.h>
	CGROUP_SUBSYS_COUNT,
};
#undef SUBSYS
```

四处合起来，`SUBSYS(cpu)` 展开出四样东西：id `cpu_cgrp_id`、
指针 `&cpu_cgrp_subsys`、名字 `"cpu"`、两个 static_key。

有意思的是**同一张清单还决定了各控制器代码住在哪**：

| 控制器 | 实现文件 |
| --- | --- |
| cpu | `kernel/sched/core.c` |
| memory | `mm/memcontrol.c` |
| io | `block/blk-cgroup.c` + `block/blk-throttle.c` |
| pids | `kernel/cgroup/pids.c` |
| cpuset | `kernel/cgroup/cpuset.c` |
| misc | `kernel/cgroup/misc.c` |
| dmem | `kernel/cgroup/dmem.c` |
| freezer | `kernel/cgroup/freezer.c` |
| rdma | `kernel/cgroup/rdma.c` |

cpu 控制器在调度器里、memory 控制器在 mm 里，这是有意为之：
它们本来就和那一层的代码缠得最紧。

## 18.4 css_set：任务「在哪个 cgroup」记在哪

这是最容易搞错的地方。**任务身上不直接存 cgroup 指针**——
`task_struct` 里存的是一个 `css_set`：

```c
// include/linux/cgroup-defs.h:286-300
struct css_set {
	/*
	 * Set of subsystem states, one for each subsystem. This array is
	 * immutable after creation apart from the init_css_set during
	 * subsystem registration (at boot time).
	 */
	struct cgroup_subsys_state *subsys[CGROUP_SUBSYS_COUNT];

	/* reference count */
	refcount_t refcount;

	/*
	 * For a domain cgroup, the following points to self.  If threaded,
	 * to the matching cset of the nearest domain ancestor.  The
	 * dom_cset provides access to the domain cgroup and its csses to
```

`struct css_set` 就是「**一组 css**」。一个任务在每种控制器上各有一个 css，
`subsys[]` 数组把这些 css 收在一起。

这么设计是为了 `fork()` 快：
fork 时子进程直接复制父进程的 `css_set` 引用，
只有 `fork` 事件需要逐个控制器回调。

`css_set` 里几个字段值得注意：

- `dom_cset`——domain cgroup 指向自己；threaded 的则指向最近的 domain 祖先。
  资源账记在 domain 这一层。
- `dfl_cgrp`——默认 hierarchy 上这个 css_set 对应的 cgroup。
- `nr_tasks`——用这个 css_set 的任务数。

`subsys[]` 数组是**不可变**的（注释里说了），
只有 boot 时的 `init_css_set` 例外。

一句话：**任务 → css_set → 一组 css → 各自的 cgroup**。

```mermaid
flowchart LR
    T["task_struct<br/>cgroups 指针"] --> S["css_set<br/>subsys[] 数组"]
    S --> C1["cpu 的 css"]
    S --> C2["memory 的 css"]
    S --> C3["pids 的 css"]
    C1 --> G1["cgroup /cpu"]
    C2 --> G2["cgroup /mem"]
    C3 --> G3["cgroup /pids"]
```

## 18.5 v2 的控制文件

cgroup v2 的核心文件都在每个 cgroup 目录下。
这份清单在 `kernel/cgroup/cgroup.c` 里：

```c
// kernel/cgroup/cgroup.c:5560-5600
static struct cftype cgroup_base_files[] = {
	{
		.name = "cgroup.type",
		.flags = CFTYPE_NOT_ON_ROOT,
		.seq_show = cgroup_type_show,
		.write = cgroup_type_write,
	},
	{
		.name = "cgroup.procs",
		.flags = CFTYPE_NS_DELEGATABLE,
		.file_offset = offsetof(struct cgroup, procs_file),
		.release = cgroup_procs_release,
		.seq_start = cgroup_procs_start,
		.seq_next = cgroup_procs_next,
		.seq_show = cgroup_procs_show,
		.write = cgroup_procs_write,
	},
	{
		.name = "cgroup.threads",
		.flags = CFTYPE_NS_DELEGATABLE,
		.release = cgroup_procs_release,
		.seq_start = cgroup_threads_start,
		.seq_next = cgroup_procs_next,
		.seq_show = cgroup_procs_show,
		.write = cgroup_threads_write,
	},
	{
		.name = "cgroup.controllers",
		.seq_show = cgroup_controllers_show,
	},
	{
		.name = "cgroup.subtree_control",
		.flags = CFTYPE_NS_DELEGATABLE,
		.seq_show = cgroup_subtree_control_show,
		.write = cgroup_subtree_control_write,
	},
	{
		.name = "cgroup.events",
		.flags = CFTYPE_NOT_ON_ROOT,
		.file_offset = offsetof(struct cgroup, events_file),
		.seq_show = cgroup_events_show,
```

一个一个看：

| 文件 | 作用 |
| --- | --- |
| `cgroup.procs` | 读：组里的进程；写：把进程挪进来 |
| `cgroup.threads` | 同上，但只作用于线程（threaded 子树用） |
| `cgroup.controllers` | 读：**这里能用**哪些控制器 |
| `cgroup.subtree_control` | 读/写：**给子 cgroup 开**哪些控制器 |
| `cgroup.type` | `domain` / `domain threaded` / `threaded` |
| `cgroup.events` | `populated` / `frozen` |
| `cgroup.stat` | 子 cgroup 数量、各控制器 css 数量 |
| `cgroup.freeze` | 冻结/解冻整棵子树 |
| `cgroup.kill` | 往里写 1，杀掉整棵子树的用户态进程 |

`cgroup.controllers` 和 `cgroup.subtree_control` 的区别是 v2 最容易搞混的地方：

- `cgroup.controllers` = **这个 cgroup 自己**能挂哪些控制器。
- `cgroup.subtree_control` = **这个 cgroup 的子 cgroup** 能挂哪些控制器。

两者对应的代码：

```c
// kernel/cgroup/cgroup.c:3230-3245
static int cgroup_controllers_show(struct seq_file *seq, void *v)
{
	struct cgroup *cgrp = seq_css(seq)->cgroup;

	cgroup_print_ss_mask(seq, cgroup_control(cgrp));
	return 0;
}

/* show controllers which are enabled for a given cgroup's children */
static int cgroup_subtree_control_show(struct seq_file *seq, void *v)
{
	struct cgroup *cgrp = seq_css(seq)->cgroup;

	cgroup_print_ss_mask(seq, cgrp->subtree_control);
	return 0;
}
```

`cgroup_control(cgrp)` 算的是「自己能用哪些」，
`cgrp->subtree_control` 存的是「给子 cgroup 开了哪些」。
前者其实是**父节点的 `subtree_control`**：

```c
// kernel/cgroup/cgroup.c:466-485
/* subsystems visibly enabled on a cgroup */
static u32 cgroup_control(struct cgroup *cgrp)
{
	struct cgroup *parent = cgroup_parent(cgrp);
	u32 root_ss_mask = cgrp->root->subsys_mask;

	if (parent) {
		u32 ss_mask = parent->subtree_control;

		/* threaded cgroups can only have threaded controllers */
		if (cgroup_is_threaded(cgrp))
			ss_mask &= cgrp_dfl_threaded_ss_mask;
		return ss_mask;
	}

	if (cgroup_on_dfl(cgrp))
		root_ss_mask &= ~(cgrp_dfl_inhibit_ss_mask |
				  cgrp_dfl_implicit_ss_mask);
	return root_ss_mask;
}
```

对非根 cgroup 来说，`cgroup_control()` 返回的就是
`cgroup_parent(cgrp)->subtree_control`。
所以「子目录里有 `memory.max`」这件事，
取决于**父目录的 `cgroup.subtree_control` 里有没有 `+memory`**。

`struct cgroup` 里这两个字段是分开的：

```c
	u32 subtree_control;
	u32 subtree_ss_mask;
	u32 old_subtree_control;
	u32 old_subtree_ss_mask;
```

`subtree_control` 是用户写的配置，`subtree_ss_mask` 是**实际生效**的那一份。
两者可能不一样——因为有些控制器是被「隐式」打开的。

### 18.5.1 文件名前缀是谁加的

控制器的文件在控制器自己的数组里只写了短名（`"max"`），
前缀是 cgroup 核心加的：

```c
// kernel/cgroup/cgroup.c:1557-1573
static char *cgroup_file_name(struct cgroup *cgrp, const struct cftype *cft,
			      char *buf)
{
	struct cgroup_subsys *ss = cft->ss;

	if (cft->ss && !(cft->flags & CFTYPE_NO_PREFIX) &&
	    !(cgrp->root->flags & CGRP_ROOT_NOPREFIX)) {
		const char *dbg = (cft->flags & CFTYPE_DEBUG) ? ".__DEBUG__." : "";

		snprintf(buf, CGROUP_FILE_NAME_MAX, "%s%s.%s",
			 dbg, cgroup_on_dfl(cgrp) ? ss->name : ss->legacy_name,
			 cft->name);
	} else {
		strscpy(buf, cft->name, CGROUP_FILE_NAME_MAX);
	}
	return buf;
}

```

`ss->name` 是 `"memory"`、`"cpu"`、`"io"`，
拼出来就是 `memory.max`、`cpu.max`、`io.max`。

`CFTYPE_NO_PREFIX` 和 `CGRP_ROOT_NOPREFIX` 两个开关可以不要前缀——
v1 就是靠 `CGRP_ROOT_NOPREFIX` 让 `memory.limit_in_bytes` 这种名字保持原样。

## 18.6 subtree_control：给子 cgroup 开控制器

往 `cgroup.subtree_control` 里写 `+cpu` 表示给子 cgroup 开 cpu 控制器。
这个动作要过一道检查：

```c
// kernel/cgroup/cgroup.c:3584-3625

	cgroup_apply_control_disable(cgrp);
}

static int cgroup_vet_subtree_control_enable(struct cgroup *cgrp, u32 enable)
{
	u32 domain_enable = enable & ~cgrp_dfl_threaded_ss_mask;

	/* if nothing is getting enabled, nothing to worry about */
	if (!enable)
		return 0;

	/* can @cgrp host any resources? */
	if (!cgroup_is_valid_domain(cgrp->dom_cgrp))
		return -EOPNOTSUPP;

	/* mixables don't care */
	if (cgroup_is_mixable(cgrp))
		return 0;

	if (domain_enable) {
		/* can't enable domain controllers inside a thread subtree */
		if (cgroup_is_thread_root(cgrp) || cgroup_is_threaded(cgrp))
			return -EOPNOTSUPP;
	} else {
		/*
		 * Threaded controllers can handle internal competitions
		 * and are always allowed inside a (prospective) thread
		 * subtree.
		 */
		if (cgroup_can_be_thread_root(cgrp) || cgroup_is_threaded(cgrp))
			return 0;
	}

	/*
	 * Controllers can't be enabled for a cgroup with tasks to avoid
	 * child cgroups competing against tasks.
	 */
	if (cgroup_has_tasks(cgrp))
		return -EBUSY;

	return 0;
}
```

四个检查点：

1. **这个 cgroup 得是个有效的 domain**（`cgroup_is_valid_domain`），
   否则 `-EOPNOTSUPP`。
2. **mixable 的（也就是根）不管**——根不受 no-internal-process 约束。
3. **domain 控制器不能开在 threaded 子树里**，反之 threaded 控制器可以。
4. **cgroup 里还有进程就不能开**——`-EBUSY`。

第 4 条就是下一节要讲的规则。

## 18.7 no internal process：为什么不能一边放进程一边开控制器

规则本身：**一个 cgroup 里如果直接有进程，就不能给它的子 cgroup 开 domain 控制器。**

理由是：domain 层的资源账是「这个 cgroup 及其所有后代」的账。
如果 cgroup 自己就有进程，而子 cgroup 又开了控制器，
那么同一个资源（比如 CPU 时间）既被 cgroup 自己消费，又被子 cgroup 消费——
两边的账都对不上，限额就失去意义了。

内核把这个检查放在**两个方向**上。

### 18.7.1 开控制器时检查「有没有进程」

就是 18.6 里那条 `cgroup_has_tasks(cgrp)` → `-EBUSY`。

### 18.7.2 移进程时检查「子树有没有开控制器」

```c
// kernel/cgroup/cgroup.c:2877-2901
int cgroup_migrate_vet_dst(struct cgroup *dst_cgrp)
{
	/* v1 doesn't have any restriction */
	if (!cgroup_on_dfl(dst_cgrp))
		return 0;

	/* verify @dst_cgrp can host resources */
	if (!cgroup_is_valid_domain(dst_cgrp->dom_cgrp))
		return -EOPNOTSUPP;

	/*
	 * If @dst_cgrp is already or can become a thread root or is
	 * threaded, it doesn't matter.
	 */
	if (cgroup_can_be_thread_root(dst_cgrp) || cgroup_is_threaded(dst_cgrp))
		return 0;

	/* apply no-internal-process constraint */
	if (dst_cgrp->subtree_control)
		return -EBUSY;

	return 0;
}

/**
```

`cgroup_migrate_vet_dst()` 检查目标 cgroup：

- v1 没有这个限制，直接返回 0。
- 目标得是有效 domain。
- 目标是 thread root 或已经是 threaded 的，跳过检查。
- **`dst_cgrp->subtree_control` 非零就 `-EBUSY`。**

对称地，前面还有一个「能不能既当 domain 又当 threaded 父节点」的判断：

```c
// kernel/cgroup/cgroup.c:388-402
static bool cgroup_is_threaded(struct cgroup *cgrp)
{
	return cgrp->dom_cgrp != cgrp;
}

/* can @cgrp host both domain and threaded children? */
static bool cgroup_is_mixable(struct cgroup *cgrp)
{
	/*
	 * Root isn't under domain level resource control exempting it from
	 * the no-internal-process constraint, so it can serve as a thread
	 * root and a parent of resource domains at the same time.
	 */
	return !cgroup_parent(cgrp);
}
```

`cgroup_is_mixable()` 的注释点明了根的特殊性：
**根不受 no-internal-process 约束**，所以根既可以是 thread root，
又可以同时是若干 resource domain 的父节点。

这也是为什么系统根 cgroup 里可以既有进程（`init` 那些），
又能给子 cgroup 开 `memory` 控制器。

## 18.8 写 cgroup.procs：一次迁移的完整路径

`echo 1234 > /sys/fs/cgroup/foo/cgroup.procs` 会走到哪？

### 18.8.1 第一步：解析和权限检查

```c
// kernel/cgroup/cgroup.c:5497-5540
static ssize_t __cgroup_procs_write(struct kernfs_open_file *of, char *buf,
				    bool threadgroup)
{
	struct cgroup_file_ctx *ctx = of->priv;
	struct cgroup *src_cgrp, *dst_cgrp;
	struct task_struct *task;
	ssize_t ret;
	enum cgroup_attach_lock_mode lock_mode;

	dst_cgrp = cgroup_kn_lock_live(of->kn, false);
	if (IS_ERR(dst_cgrp))
		return PTR_ERR(dst_cgrp);

	task = cgroup_procs_write_start(buf, threadgroup, &lock_mode);
	ret = PTR_ERR_OR_ZERO(task);
	if (ret)
		goto out_unlock;

	/* find the source cgroup */
	spin_lock_irq(&css_set_lock);
	src_cgrp = task_cgroup_from_root(task, &cgrp_dfl_root);
	spin_unlock_irq(&css_set_lock);

	/*
	 * Process and thread migrations follow same delegation rule. Check
	 * permissions using the credentials from file open to protect against
	 * inherited fd attacks.
	 */
	scoped_with_creds(of->file->f_cred)
		ret = cgroup_attach_permissions(src_cgrp, dst_cgrp,
						of->file->f_path.dentry->d_sb,
						threadgroup, ctx->ns);
	if (ret)
		goto out_finish;

	ret = cgroup_attach_task(dst_cgrp, task, threadgroup);

out_finish:
	cgroup_procs_write_finish(task, lock_mode);
out_unlock:
	cgroup_kn_unlock(of->kn);

	return ret;
}
```

做的事：

1. `cgroup_kn_lock_live()` 拿到目标 cgroup。
2. `cgroup_procs_write_start()` 解析 buf 里的 pid，
   `pid == 0` 表示「我自己」。
3. 找到源 cgroup（任务当前在哪儿）。
4. **`scoped_with_creds(of->file->f_cred)`** —— 用**打开文件时**的凭据做权限检查，
   不是用当前进程的凭据。这是为了防「继承 fd 攻击」：
   你打开一个自己有权限的 `cgroup.procs`，
   然后把它传给一个没权限的进程，后者就能借你的 fd 越权。
5. `cgroup_attach_permissions()` 检查能不能迁。
6. `cgroup_attach_task()` 真正干。

权限检查里有两条：

- **必须能写共同祖先**——`cgroup_procs_write_permission()` 找出源和目标的
  共同祖先，要求对它有写权限。
- **cgroup namespace 委派边界**——如果 `CGRP_ROOT_NS_DELEGATE` 打开，
  源和目标都必须在当前 cgroup namespace 可见的范围内。

这正是第 17 篇讲的 `CGRP_ROOT_NS_DELEGATE` 落地的地方。

### 18.8.2 第二步：收集源 css_set

```c
// kernel/cgroup/cgroup.c:3097-3125
int cgroup_attach_task(struct cgroup *dst_cgrp, struct task_struct *leader,
		       bool threadgroup)
{
	DEFINE_CGROUP_MGCTX(mgctx);
	struct task_struct *task;
	int ret = 0;

	/* look up all src csets */
	spin_lock_irq(&css_set_lock);
	task = leader;
	do {
		cgroup_migrate_add_src(task_css_set(task), dst_cgrp, &mgctx);
		if (!threadgroup)
			break;
	} while_each_thread(leader, task);
	spin_unlock_irq(&css_set_lock);

	/* prepare dst csets and commit */
	ret = cgroup_migrate_prepare_dst(&mgctx);
	if (!ret)
		ret = cgroup_migrate(leader, threadgroup, &mgctx);

	cgroup_migrate_finish(&mgctx);

	if (!ret)
		TRACE_CGROUP_PATH(attach_task, dst_cgrp, leader, threadgroup);

	return ret;
}
```

`cgroup_attach_task()` 遍历线程组（`while_each_thread`），
把每个任务的 `css_set` 收集进 `mgctx`。

`threadgroup` 参数区分 `cgroup.procs`（整组）和 `cgroup.threads`（单线程）。

### 18.8.3 第三步：迁移执行

`cgroup_migrate_execute()` 分两段：

**第一段**（`can_attach` + notifier）：

- 每个控制器先过 `can_attach()`——`pids` 控制器在这里检查进程数上限。
- 然后发 `CGROUP_TASK_MIGRATING` 通知，
  **有监听者拒绝就整次迁移失败**。

**第二段**是提交点：

```c
// kernel/cgroup/cgroup.c:2765-2790
	spin_lock_irq(&css_set_lock);
	list_for_each_entry(cset, &tset->src_csets, mg_node) {
		list_for_each_entry_safe(task, tmp_task, &cset->mg_tasks, cg_list) {
			struct css_set *from_cset = task_css_set(task);
			struct css_set *to_cset = cset->mg_dst_cset;

			get_css_set(to_cset);
			to_cset->nr_tasks++;
			css_set_move_task(task, from_cset, to_cset, true);
			from_cset->nr_tasks--;
			/*
			 * If the source or destination cgroup is frozen,
			 * the task might require to change its state.
			 */
			cgroup_freezer_migrate_task(task, from_cset->dfl_cgrp,
						    to_cset->dfl_cgrp);
			put_css_set_locked(from_cset);

		}
	}
	spin_unlock_irq(&css_set_lock);

	/*
	 * Migration is committed, all target tasks are now on dst_csets.
	 * Nothing is sensitive to fork() after this point.  Notify
	 * controllers that migration is complete.
```

在 `css_set_lock` 保护下，把任务从 `from_cset` 挂到 `to_cset`，
`nr_tasks` 加减，并且**如果源或目标被冻结，要重新计算任务该处于什么状态**。

注释写得很清楚：「**There are no failure cases after here**」——
过了这个点就不会失败了。

### 18.8.4 整条路径

```mermaid
flowchart TD
    A["echo 1234 > cgroup.procs"] --> B["__cgroup_procs_write"]
    B --> C["解析 pid<br/>找源 cgroup"]
    C --> D["用 f_cred 检查权限"]
    D --> E["cgroup_attach_task"]
    E --> F["收集源 css_set"]
    F --> G["can_attach + notifier"]
    G --> H["cgroup_migrate_execute<br/>提交点"]
```

## 18.9 建与删

### 18.9.1 mkdir

在 cgroupfs 里 `mkdir` 一个目录就是建一个 cgroup：

```c
// kernel/cgroup/cgroup.c:6154-6205
int cgroup_mkdir(struct kernfs_node *parent_kn, const char *name, umode_t mode)
{
	struct cgroup *parent, *cgrp;
	int ret;

	/* do not accept '\n' to prevent making /proc/<pid>/cgroup unparsable */
	if (strchr(name, '\n'))
		return -EINVAL;

	parent = cgroup_kn_lock_live(parent_kn, false);
	if (IS_ERR(parent))
		return PTR_ERR(parent);

	if (!cgroup_check_hierarchy_limits(parent)) {
		ret = -EAGAIN;
		goto out_unlock;
	}

	cgrp = cgroup_create(parent, name, mode);
	if (IS_ERR(cgrp)) {
		ret = PTR_ERR(cgrp);
		goto out_unlock;
	}

	/*
	 * This extra ref will be put in css_free_rwork_fn() and guarantees
	 * that @cgrp->kn is always accessible.
	 */
	kernfs_get(cgrp->kn);

	ret = css_populate_dir(&cgrp->self);
	if (ret)
		goto out_destroy;

	ret = cgroup_apply_control_enable(cgrp);
	if (ret)
		goto out_destroy;

	TRACE_CGROUP_PATH(mkdir, cgrp);

	/* let's create and online css's */
	kernfs_activate(cgrp->kn);

	ret = 0;
	goto out_unlock;

out_destroy:
	cgroup_destroy_locked(cgrp);
out_unlock:
	cgroup_kn_unlock(parent_kn);
	return ret;
}
```

步骤：

1. 名字里不能有 `\n`——否则 `/proc/<pid>/cgroup` 就没法解析了。
2. `cgroup_check_hierarchy_limits()` 检查层级深度和子节点数量上限。
3. `cgroup_create()` 建出 cgroup 和它的 kernfs 节点。
4. `css_populate_dir()` 给每个控制器分配 css。
5. `cgroup_apply_control_enable()` 把从父节点继承来的控制器打开。
6. `kernfs_activate()` 让文件真正出现在目录里。

### 18.9.2 cgroup.kill

v2 提供了一个「杀掉整棵子树」的接口：

```c
// kernel/cgroup/cgroup.c:4321-4360
static void cgroup_kill(struct cgroup *cgrp)
{
	struct cgroup_subsys_state *css;
	struct cgroup *dsct;

	lockdep_assert_held(&cgroup_mutex);

	cgroup_for_each_live_descendant_pre(dsct, css, cgrp)
		__cgroup_kill(dsct);
}

static ssize_t cgroup_kill_write(struct kernfs_open_file *of, char *buf,
				 size_t nbytes, loff_t off)
{
	ssize_t ret = 0;
	int kill;
	struct cgroup *cgrp;

	ret = kstrtoint(strstrip(buf), 0, &kill);
	if (ret)
		return ret;

	if (kill != 1)
		return -ERANGE;

	cgrp = cgroup_kn_lock_live(of->kn, false);
	if (IS_ERR(cgrp))
		return PTR_ERR(cgrp);

	/*
	 * Killing is a process directed operation, i.e. the whole thread-group
	 * is taken down so act like we do for cgroup.procs and only make this
	 * writable in non-threaded cgroups.
	 */
	if (cgroup_is_threaded(cgrp))
		ret = -EOPNOTSUPP;
	else
		cgroup_kill(cgrp);

	cgroup_kn_unlock(of->kn);
```

`cgroup_kill()` 从下往上遍历所有后代 cgroup，
对每个任务发 `SIGKILL`——**跳过内核线程和已经在退出的任务**。

两个限制：

- 写进去的值必须是 1，其它值 `-ERANGE`。
- **threaded 的 cgroup 不支持**（`-EOPNOTSUPP`），
  因为 kill 是进程组粒度的操作，threaded 子树里的任务不属于同一个进程组。

### 18.9.3 rmdir

`cgroup_rmdir()` 的入口很短：

```c
int cgroup_rmdir(struct kernfs_node *kn)
{
	struct cgroup *cgrp;
	int ret = 0;

	cgrp = cgroup_kn_lock_live(kn, false);
	if (IS_ERR(cgrp))
		return 0;

	ret = cgroup_destroy_locked(cgrp);
	if (!ret)
		TRACE_CGROUP_PATH(rmdir, cgrp);

	cgroup_kn_unlock(kn);
	return ret;
}
```

真正的工作在 `cgroup_destroy_locked()`：
它要先把 css 下线（`css_kill` → `css_offline` → `css_released` → `css_free`），
等没有任务还引用着，才真正释放。

## 18.10 pids 控制器：最简单的一个

pids 控制器限制**cgroup 里的任务数**。它的私有结构体：

```c
// kernel/cgroup/pids.c:49-66
struct pids_cgroup {
	struct cgroup_subsys_state	css;

	/*
	 * Use 64-bit types so that we can safely represent "max" as
	 * %PIDS_MAX = (%PID_MAX_LIMIT + 1).
	 */
	atomic64_t			counter;
	atomic64_t			limit;
	int64_t				watermark;

	/* Handles for pids.events[.local] */
	struct cgroup_file		events_file;
	struct cgroup_file		events_local_file;

	atomic64_t			events[NR_PIDCG_EVENTS];
	atomic64_t			events_local[NR_PIDCG_EVENTS];
};
```

`counter` 是当前任务数，`limit` 是上限。
`limit` 用 64 位存，是为了能把「无限」表示成 `PIDS_MAX = PID_MAX_LIMIT + 1`。

记账是**分层**的——每层 cgroup 都记一份总数：

```c
// kernel/cgroup/pids.c:166-198
static int pids_try_charge(struct pids_cgroup *pids, int num, struct pids_cgroup **fail)
{
	struct pids_cgroup *p, *q;

	for (p = pids; parent_pids(p); p = parent_pids(p)) {
		int64_t new = atomic64_add_return(num, &p->counter);
		int64_t limit = atomic64_read(&p->limit);

		/*
		 * Since new is capped to the maximum number of pid_t, if
		 * p->limit is %PIDS_MAX then we know that this test will never
		 * fail.
		 */
		if (new > limit) {
			*fail = p;
			goto revert;
		}
		/*
		 * Not technically accurate if we go over limit somewhere up
		 * the hierarchy, but that's tolerable for the watermark.
		 */
		pids_update_watermark(p, new);
	}

	return 0;

revert:
	for (q = pids; q != p; q = parent_pids(q))
		pids_cancel(q, num);
	pids_cancel(p, num);

	return -EAGAIN;
}

```

`pids_try_charge()` 从当前 cgroup 一路往上走，
每层 `atomic64_add_return()`，任何一层超过 `limit` 就回滚并返回 `-EAGAIN`。

注意回滚代码里那句注释：
「Not technically accurate if we go over limit somewhere up the hierarchy,
but that's tolerable for the watermark.」——**水位线允许略有偏差**，
因为它是统计值不是硬约束。

这也解释了 `pids.current` 的语义：它是**整棵子树的总数**，
不是「直属进程数」。父 cgroup 的 `pids.current` 是子 cgroup 的超集。

让兄弟组多跑两个任务，再去[分层任务配额](/labs/linux-kernel/#pids)试一次 fork。留意失败时子组试加的那一笔是否撤销。

## 18.11 memory 控制器：page_counter

memory 控制器最复杂，因为它要跟页分配器打交道。
它的核心结构体是 `struct page_counter`：

```c
// include/linux/page_counter.h:10-52
struct page_counter {
	/*
	 * Make sure 'usage' does not share cacheline with any other field in
	 * v2. The memcg->memory.usage is a hot member of struct mem_cgroup.
	 */
	atomic_long_t usage;
	unsigned long failcnt; /* v1-only field */

	CACHELINE_PADDING(_pad1_);

	/* effective memory.min and memory.min usage tracking */
	unsigned long emin;
	atomic_long_t min_usage;
	atomic_long_t children_min_usage;

	/* effective memory.low and memory.low usage tracking */
	unsigned long elow;
	atomic_long_t low_usage;
	atomic_long_t children_low_usage;

	unsigned long watermark;
	/* Latest cg2 reset watermark */
	unsigned long local_watermark;

	/* Keep all the read most fields in a separete cacheline. */
	CACHELINE_PADDING(_pad2_);

	bool protection_support;
	bool track_failcnt;
	unsigned long min;
	unsigned long low;
	unsigned long high;
	unsigned long max;
	struct page_counter *parent;
} ____cacheline_internodealigned_in_smp;

#if BITS_PER_LONG == 32
#define PAGE_COUNTER_MAX LONG_MAX
#else
#define PAGE_COUNTER_MAX (LONG_MAX / PAGE_SIZE)
#endif

/*
```

几个设计点：

- `usage` 是当前用量，**单独占一条 cacheline**——它是热路径上最常写的字段。
- `max` / `high` 是两个硬/软上限。
- `min` / `low` 是**保护**用的（下限保护，低水位回收）。
- `emin` / `elow` 是**生效的** min/low（考虑父节点约束后算出来的）。

`parent` 指针让记账能一路往上冒泡。

memory 控制器暴露的文件：

```c
// mm/memcontrol.c:5209-5250
static struct cftype memory_files[] = {
	{
		.name = "current",
		.flags = CFTYPE_NOT_ON_ROOT,
		.read_u64 = memory_current_read,
	},
	{
		.name = "peak",
		.flags = CFTYPE_NOT_ON_ROOT,
		.open = peak_open,
		.release = peak_release,
		.seq_show = memory_peak_show,
		.write = memory_peak_write,
	},
	{
		.name = "min",
		.flags = CFTYPE_NOT_ON_ROOT,
		.seq_show = memory_min_show,
		.write = memory_min_write,
	},
	{
		.name = "low",
		.flags = CFTYPE_NOT_ON_ROOT,
		.seq_show = memory_low_show,
		.write = memory_low_write,
	},
	{
		.name = "high",
		.flags = CFTYPE_NOT_ON_ROOT,
		.seq_show = memory_high_show,
		.write = memory_high_write,
	},
	{
		.name = "max",
		.flags = CFTYPE_NOT_ON_ROOT,
		.seq_show = memory_max_show,
		.write = memory_max_write,
	},
	{
		.name = "events",
		.flags = CFTYPE_NOT_ON_ROOT,
		.file_offset = offsetof(struct mem_cgroup, events_file),
```

`memory.max` 是硬上限，超了**分配直接失败**（`GFP_KERNEL` 分配会进入
直接回收，最终可能 OOM）。写进去时：

```c
// mm/memcontrol.c:5020-5040
static ssize_t memory_max_write(struct kernfs_open_file *of,
				char *buf, size_t nbytes, loff_t off)
{
	struct mem_cgroup *memcg = mem_cgroup_from_css(of_css(of));
	unsigned int nr_reclaims = MAX_RECLAIM_RETRIES;
	bool drained = false;
	unsigned long max;
	int err;

	buf = strstrip(buf);
	err = page_counter_memparse(buf, "max", &max);
	if (err)
		return err;

	xchg(&memcg->memory.max, max);

	if (of->file->f_flags & O_NONBLOCK)
		goto out;

	for (;;) {
		unsigned long nr_pages = page_counter_read(&memcg->memory);
```

写完 `memory.max` 之后，写入方**自己会尝试回收**：
只要当前用量还大于新的 max，就循环 `drain_all_stock(memcg)` 去回收，
最多试 `MAX_RECLAIM_RETRIES` 次。

`memory.high` 是软上限：超了不失败，而是**触发回收并把任务 throttle 住**。
写 `memory.high` 的路径几乎一样，但多了一个 `page_counter_set_high()`。

两者的区别值得单独记：

| | `memory.max` | `memory.high` |
| --- | --- | --- |
| 超了会怎样 | 分配失败，可能 OOM | 触发回收 + throttle |
| 是不是硬边界 | 是 | 否，可以暂时超出 |
| 写下去会立刻回收吗 | 会（写的人自己回收） | 会 |

`memory.events` 里的 `max` / `high` / `low` 计数就是在记这两种触发。

## 18.12 cpu 控制器：quota 怎么变成调度器的东西

cpu 控制器有两个维度：

- **权重**（`cpu.weight`）——有竞争时按比例分时间。
- **带宽**（`cpu.max`）——硬上限，`quota/period`。

cpu 控制器没有独立的实现文件，它就住在调度器里：`kernel/sched/core.c`。

```c
// kernel/sched/core.c:10506-10545

static struct cftype cpu_files[] = {
#ifdef CONFIG_GROUP_SCHED_WEIGHT
	{
		.name = "weight",
		.flags = CFTYPE_NOT_ON_ROOT,
		.read_u64 = cpu_weight_read_u64,
		.write_u64 = cpu_weight_write_u64,
	},
	{
		.name = "weight.nice",
		.flags = CFTYPE_NOT_ON_ROOT,
		.read_s64 = cpu_weight_nice_read_s64,
		.write_s64 = cpu_weight_nice_write_s64,
	},
	{
		.name = "idle",
		.flags = CFTYPE_NOT_ON_ROOT,
		.read_s64 = cpu_idle_read_s64,
		.write_s64 = cpu_idle_write_s64,
	},
#endif
#ifdef CONFIG_GROUP_SCHED_BANDWIDTH
	{
		.name = "max",
		.flags = CFTYPE_NOT_ON_ROOT,
		.seq_show = cpu_max_show,
		.write = cpu_max_write,
	},
	{
		.name = "max.burst",
		.flags = CFTYPE_NOT_ON_ROOT,
		.read_u64 = cpu_burst_read_u64,
		.write_u64 = cpu_burst_write_u64,
	},
#endif /* CONFIG_CFS_BANDWIDTH */
#ifdef CONFIG_UCLAMP_TASK_GROUP
	{
		.name = "uclamp.min",
		.flags = CFTYPE_NOT_ON_ROOT,
		.seq_show = cpu_uclamp_min_show,
```

`cpu.max` 的格式是 `"$MAX $PERIOD"` 或 `"quota period"`，
写进去最终落到 `tg_set_cfs_bandwidth()`：

```c
// kernel/sched/core.c:9815-9870
static int tg_set_cfs_bandwidth(struct task_group *tg,
				u64 period_us, u64 quota_us, u64 burst_us)
{
	int i, ret = 0, runtime_enabled, runtime_was_enabled;
	struct cfs_bandwidth *cfs_b = &tg->cfs_bandwidth;
	u64 period, quota, burst;

	period = (u64)period_us * NSEC_PER_USEC;

	if (quota_us == RUNTIME_INF)
		quota = RUNTIME_INF;
	else
		quota = (u64)quota_us * NSEC_PER_USEC;

	burst = (u64)burst_us * NSEC_PER_USEC;

	/*
	 * Prevent race between setting of cfs_rq->runtime_enabled and
	 * unthrottle_offline_cfs_rqs().
	 */
	guard(cpus_read_lock)();
	guard(mutex)(&cfs_constraints_mutex);

	ret = __cfs_schedulable(tg, period, quota);
	if (ret)
		return ret;

	runtime_enabled = quota != RUNTIME_INF;
	runtime_was_enabled = cfs_b->quota != RUNTIME_INF;
	/*
	 * If we need to toggle cfs_bandwidth_used, off->on must occur
	 * before making related changes, and on->off must occur afterwards
	 */
	if (runtime_enabled && !runtime_was_enabled)
		cfs_bandwidth_usage_inc();

	scoped_guard (raw_spinlock_irq, &cfs_b->lock) {
		cfs_b->period = ns_to_ktime(period);
		cfs_b->quota = quota;
		cfs_b->burst = burst;

		__refill_cfs_bandwidth_runtime(cfs_b);

		/*
		 * Restart the period timer (if active) to handle new
		 * period expiry:
		 */
		if (runtime_enabled)
			start_cfs_bandwidth(cfs_b);
	}

	for_each_online_cpu(i) {
		struct cfs_rq *cfs_rq = tg_cfs_rq(tg, i);
		struct rq *rq = cfs_rq->rq;

		guard(rq_lock_irq)(rq);
```

关键几步：

1. **单位换算**——用户态写的是微秒，内核用纳秒。
2. **`__cfs_schedulable()`**——检查这个 quota 在这棵调度器树上是否可行
   （父节点的 quota 装不装得下）。
3. **开关 `cfs_bandwidth_usage`**——从「无限」变成「有限」时计数加一，
   反过来减一。这个计数决定调度器要不要跑带宽分配逻辑。
4. **更新 `cfs_b->period/quota/burst`** 并重启周期定时器。
5. **每个 CPU 的 `cfs_rq`** 都要更新 `runtime_enabled`，
   已经 throttled 的要 unthrottle。

`cpu.max` 的三个约束写在 `cpu_max_write` 里：

- period 太小不行（有 `min_bw_quota_period_us` 下限）。
- period 太大也不行（有 `max_bw_quota_period_us` 上限）。
- quota 不能溢出，burst 不能超过 quota。

## 18.13 io 控制器：限速在块层

io 控制器限制**设备读写带宽和 IOPS**。
它的代码分成两半：

- `block/blk-cgroup.c`——记账和统计（`io.stat`）。
- `block/blk-throttle.c`——限速策略（`io.max`）。

io 控制器用的是**策略（policy）**模型，而不是普通的 css：

```c
// block/blk-cgroup.c:1226-1240
static struct cftype blkcg_files[] = {
	{
		.name = "stat",
		.seq_show = blkcg_print_stat,
	},
	{ }	/* terminate */
};

static struct cftype blkcg_legacy_files[] = {
	{
		.name = "reset_stats",
		.write_u64 = blkcg_reset_stats,
	},
	{ }	/* terminate */
};
```

一个控制器可以注册多个 policy，每个 policy 管一块设备。
`io.stat` 是所有 policy 的统计合集。

限速的那个 policy 在 `block/blk-throttle.c`：

```c
// block/blk-throttle.c:1624-1632
static struct cftype throtl_files[] = {
	{
		.name = "max",
		.flags = CFTYPE_NOT_ON_ROOT,
		.seq_show = tg_print_limit,
		.write = tg_set_limit,
	},
	{ }	/* terminate */
};

```

只有一个文件 `io.max`，但格式能同时描述多个设备的限速：

```
259:0 rbps=1048576 wbps=1048576 riops=100 wiops=100
```

**`io.max` 只能限制设备，不能限制路径**——
它限的是「对这个块设备的 IO」，不是「对这个文件的 IO」。
这是它和 `memory.max` 的根本差别：memory 限的是进程占的内存，
io 限的是设备被占的带宽。

所以同一个容器里如果有别的容器共享同一块盘，
`io.max` 分不清是谁在写。

## 18.14 cpuset：钉在哪些核上

cpuset 决定一个 cgroup 的任务能用**哪些 CPU 和哪些 NUMA 节点**。

```c
// kernel/cgroup/cpuset.c:3591-3625
static struct cftype dfl_files[] = {
	{
		.name = "cpus",
		.seq_show = cpuset_common_seq_show,
		.write = cpuset_write_resmask,
		.max_write_len = (100U + 6 * NR_CPUS),
		.private = FILE_CPULIST,
		.flags = CFTYPE_NOT_ON_ROOT,
	},

	{
		.name = "mems",
		.seq_show = cpuset_common_seq_show,
		.write = cpuset_write_resmask,
		.max_write_len = (100U + 6 * MAX_NUMNODES),
		.private = FILE_MEMLIST,
		.flags = CFTYPE_NOT_ON_ROOT,
	},

	{
		.name = "cpus.effective",
		.seq_show = cpuset_common_seq_show,
		.private = FILE_EFFECTIVE_CPULIST,
	},

	{
		.name = "mems.effective",
		.seq_show = cpuset_common_seq_show,
		.private = FILE_EFFECTIVE_MEMLIST,
	},

	{
		.name = "cpus.partition",
		.seq_show = cpuset_partition_show,
		.write = cpuset_partition_write,
```

文件分成三类：

- **可写的**：`cpus`、`mems`、`cpus.exclusive`、`cpus.partition`。
- **只读的派生值**：`cpus.effective`、`mems.effective`、`cpus.exclusive.effective`。
  「effective」是父子约束求交之后的**实际可用集合**。
- **根节点专用**：`cpus.subpartitions`（线程划分的份数）、`cpus.isolated`。

`cpus.effective` 的存在很关键：你写 `cpus` 时不一定要写全，
内核会算出一个父节点允许的交集。**子 cgroup 的 `cpus` 必须落在父节点的
`cpus.effective` 里**，否则写不进去。

`cpus.partition` 是 root 模式下的分区（isolated / root / member），
和 cgroup 树是另一套并行的层次。

## 18.15 freezer、misc、dmem

### 18.15.1 freezer：冻结

`cgroup.freeze` 写 1 冻结，写 0 解冻：

```c
// kernel/cgroup/cgroup.c:4261-4290
static int cgroup_freeze_show(struct seq_file *seq, void *v)
{
	struct cgroup *cgrp = seq_css(seq)->cgroup;

	seq_printf(seq, "%d\n", cgrp->freezer.freeze);

	return 0;
}

static ssize_t cgroup_freeze_write(struct kernfs_open_file *of,
				   char *buf, size_t nbytes, loff_t off)
{
	struct cgroup *cgrp;
	ssize_t ret;
	int freeze;

	ret = kstrtoint(strstrip(buf), 0, &freeze);
	if (ret)
		return ret;

	if (freeze < 0 || freeze > 1)
		return -ERANGE;

	cgrp = cgroup_kn_lock_live(of->kn, false);
	if (IS_ERR(cgrp))
		return PTR_ERR(cgrp);

	cgroup_freeze(cgrp, freeze);

	cgroup_kn_unlock(of->kn);
```

冻结的实现是**从下往上传播**的：

```c
	css_for_each_descendant_pre(css, &cgrp->self) {
		...
		dsct->freezer.e_freeze = (dsct->freezer.freeze ||
					  parent->freezer.e_freeze);
```

两个字段的区别：

- `freeze`——这个 cgroup 自己的请求。
- `e_freeze`——**effective**，自己的请求 OR 父节点的请求。

所以**冻结根 cgroup 会冻结整棵树**，而子 cgroup 自己冻结不影响父节点。

`cgroup.events` 里的 `frozen` 报的就是 `e_freeze` 生效后的状态。

### 18.15.2 misc：一个通用的资源容器

misc 控制器不绑定任何具体资源，它提供的是**资源池**语义：

```c
// kernel/cgroup/misc.c:395-425
static struct cftype misc_cg_files[] = {
	{
		.name = "max",
		.write = misc_cg_max_write,
		.seq_show = misc_cg_max_show,
		.flags = CFTYPE_NOT_ON_ROOT,
	},
	{
		.name = "current",
		.seq_show = misc_cg_current_show,
	},
	{
		.name = "peak",
		.seq_show = misc_cg_peak_show,
	},
	{
		.name = "capacity",
		.seq_show = misc_cg_capacity_show,
		.flags = CFTYPE_ONLY_ON_ROOT,
	},
	{
		.name = "events",
		.flags = CFTYPE_NOT_ON_ROOT,
		.file_offset = offsetof(struct misc_cg, events_file),
		.seq_show = misc_events_show,
	},
	{
		.name = "events.local",
		.flags = CFTYPE_NOT_ON_ROOT,
		.file_offset = offsetof(struct misc_cg, events_local_file),
		.seq_show = misc_events_local_show,
```

`misc.max` 限制池子总量，`misc.current` 是当前占用，
`misc.capacity` 是池子总容量。典型的使用者是 BPF、
或者任何想按 cgroup 记账但不想自己写控制器的场景。

### 18.15.3 dmem：设备内存

dmem 是**这棵树里新增的**控制器，管的是**设备内存**（GPU、加速器那类）：

```c
// kernel/cgroup/dmem.c:1002-1035
static struct cftype files[] = {
	{
		.name = "capacity",
		.seq_show = dmem_cgroup_region_capacity_show,
		.flags = CFTYPE_ONLY_ON_ROOT,
	},
	{
		.name = "current",
		.seq_show = dmem_cgroup_region_current_show,
	},
	{
		.name = "peak",
		.seq_show = dmem_cgroup_region_peak_show,
		.flags = CFTYPE_NOT_ON_ROOT,
	},
	{
		.name = "min",
		.write = dmem_cgroup_region_min_write,
		.seq_show = dmem_cgroup_region_min_show,
		.flags = CFTYPE_NOT_ON_ROOT,
	},
	{
		.name = "low",
		.write = dmem_cgroup_region_low_write,
		.seq_show = dmem_cgroup_region_low_show,
		.flags = CFTYPE_NOT_ON_ROOT,
	},
	{
		.name = "max",
		.write = dmem_cgroup_region_max_write,
		.seq_show = dmem_cgroup_region_max_show,
		.flags = CFTYPE_NOT_ON_ROOT,
	},
	{ } /* Zero entry terminates. */
```

它的文件结构和 memory 控制器几乎一样——
`current` / `peak` / `min` / `low` / `max`，
底下也是 `struct page_counter`。

区别在**记账的对象**：memory 控制器记的是普通内存页，
dmem 记的是**设备侧的内存池**。设备驱动通过
`dmem_cgroup_register_region()` 注册一个 region，
region 下面挂若干 pool，pool 的用量记到 cgroup 上。

## 18.16 资源统计：rstat

「这个 cgroup 用了多少 CPU 时间」这类问题不好答：
每个 CPU 上都有各自的计数，全局读一次要遍历所有 CPU，还要处理
「读的时候正在更新」的竞态。

内核的解法是 **per-CPU 计数 + 增量传播**：

```c
// include/linux/cgroup-defs.h:405-440
	/*
	 * Child cgroups with stat updates on this cpu since the last read
	 * are linked on the parent's ->updated_children through
	 * ->updated_next. updated_children is terminated by its container css.
	 */
	struct cgroup_subsys_state *updated_children;
	struct cgroup_subsys_state *updated_next;	/* NULL if not on the list */

	struct llist_node lnode;		/* lockless list for update */
	struct cgroup_subsys_state *owner;	/* back pointer */
};

/*
 * This struct hosts the fields which track basic resource statistics on
 * top of it - bsync, bstat and last_bstat.
 */
struct cgroup_rstat_base_cpu {
	/*
	 * ->bsync protects ->bstat.  These are the only fields which get
	 * updated in the hot path.
	 */
	struct u64_stats_sync bsync;
	struct cgroup_base_stat bstat;

	/*
	 * Snapshots at the last reading.  These are used to calculate the
	 * deltas to propagate to the global counters.
	 */
	struct cgroup_base_stat last_bstat;

	/*
	 * This field is used to record the cumulative per-cpu time of
	 * the cgroup and its descendants. Currently it can be read via
	 * eBPF/drgn etc, and we are still trying to determine how to
	 * expose it in the cgroupfs interface.
	 */
```

两层结构：

- `cgroup_rstat_base_cpu`——每个 CPU 一份，存 `bstat`（当前值）
  和 `last_bstat`（上次读时的快照）。
- `css_rstat_cpu`——记录「哪些子 cgroup 自上次读以来有更新」，
  挂在一个**无锁链表**（`llist_node`）上。

读的时候只遍历**有更新的**那些 cgroup，把增量加到父节点上，
然后更新快照。这就是 `cpu.stat`、`io.stat`、`memory.stat` 里
那些数字的来源。

`cgroup.stat` 本身是**结构性的**，不是资源用量：

```c
	seq_printf(seq, "nr_descendants %d\n", cgroup->nr_descendants);
```

加上每个控制器在子树里的 css 数量。

## 18.17 动手

### 18.17.1 挂一个 v2 层级

```bash
# 挂载 cgroup v2（现代发行版默认就是 v2）
mount -t cgroup2 none /sys/fs/cgroup

# 看根目录
ls /sys/fs/cgroup/
```

典型输出：

```
cgroup.controllers  cgroup.events  cgroup.freeze  cgroup.kill
cgroup.max.depth   cgroup.max.descendants  cgroup.procs
cgroup.stat        cgroup.subtree_control  cgroup.threads
cpu.max  cpu.stat  cpu.weight  io.max  io.stat
memory.current  memory.high  memory.max  memory.peak  memory.stat
pids.current  pids.events  pids.max
```

### 18.17.2 建一个 cgroup 并限制进程数

```bash
# 建一个子 cgroup
mkdir /sys/fs/cgroup/demo

# 开启 pids 控制器给子 cgroup
echo "+pids" > /sys/fs/cgroup/cgroup.subtree_control

# 现在 demo 目录下才有 pids.max
cat /sys/fs/cgroup/demo/pids.max

# 限制最多 10 个任务
echo 10 > /sys/fs/cgroup/demo/pids.max

# 看当前数
cat /sys/fs/cgroup/demo/pids.current
```

把一个进程挪进去：

```bash
# 把自己挪进去
echo $$ > /sys/fs/cgroup/demo/cgroup.procs
```

这时再看 `pids.current` 就是 1 了。

**注意顺序**：必须先 `echo "+pids" > cgroup.subtree_control`，
再在子目录里写 `pids.max`。
反过来会得到 `-ENOENT`——因为父节点还没把这个控制器传下去。

### 18.17.3 亲手撞一次 no-internal-process 规则

```bash
mkdir /sys/fs/cgroup/demo2

# demo2 里已经有进程了（上面挪进去的那个）
echo $$ > /sys/fs/cgroup/demo2/cgroup.procs

# 现在想在 demo2 上给子 cgroup 开 memory 控制器
echo "+memory" > /sys/fs/cgroup/demo2/cgroup.subtree_control
```

会得到：

```
bash: echo: write error: Device or resource busy
```

`-EBUSY`。这就是 18.7 那条规则。

绕过的办法是把进程挪走：

```bash
echo $$ > /sys/fs/cgroup/cgroup.procs
echo "+memory" > /sys/fs/cgroup/demo2/cgroup.subtree_control
```

### 18.17.4 限制内存

```bash
mkdir /sys/fs/cgroup/mem-demo
echo "+memory" > /sys/fs/cgroup/cgroup.subtree_control
echo 100M > /sys/fs/cgroup/mem-demo/memory.max
echo 50M > /sys/fs/cgroup/mem-demo/memory.high

# 看当前用量
cat /sys/fs/cgroup/mem-demo/memory.current
```

把一个吃内存的进程挪进去，它就会在 100M 处分配失败。

### 18.17.5 限制 CPU

```bash
mkdir /sys/fs/cgroup/cpu-demo
echo "+cpu" > /sys/fs/cgroup/cgroup.subtree_control

# 100ms 周期里最多用 20ms —— 相当于 20% 一个核
echo "20000 100000" > /sys/fs/cgroup/cpu-demo/cpu.max

# 看节流统计
cat /sys/fs/cgroup/cpu-demo/cpu.stat
```

输出里的 `nr_throttled` 和 `throttled_usec` 就是被限速的证据。

### 18.17.6 冻结和杀掉

```bash
mkdir /sys/fs/cgroup/frozen
echo $$ > /sys/fs/cgroup/frozen/cgroup.procs

echo 1 > /sys/fs/cgroup/frozen/cgroup.freeze
cat /sys/fs/cgroup/frozen/cgroup.events   # frozen 1

echo 0 > /sys/fs/cgroup/frozen/cgroup.freeze

# 一把杀掉整棵子树
echo 1 > /sys/fs/cgroup/frozen/cgroup.kill
```

### 18.17.7 观察某个进程在哪个 cgroup

```bash
# 单个进程
cat /proc/<pid>/cgroup

# 全部
cat /proc/*/cgroup | sort -u
```

v2 下输出是 `0::/demo`——格式是 `hierarchy-ID:controller-list:path`，
v2 只有一个 hierarchy，所以第一段恒为 0，第二段恒为空。

## 18.18 小结与落点

| 落点 | 一句话 |
| --- | --- |
| `struct cgroup` | 树节点；`subsys[]` 是各控制器在这个节点上的状态 |
| `struct cgroup_root` | 一个 hierarchy 的根；v1 一个控制器一个，v2 全部一个 |
| `cgroup_subsys` / `css` | 控制器 vtable 与它在某个 cgroup 上的实例 |
| `css_set` | 「任务在哪个 cgroup」的记账结构；`subsys[]` 不可变 |
| `cgroup.controllers` | 这个 cgroup 自己能用哪些控制器 |
| `cgroup.subtree_control` | 给子 cgroup 开哪些控制器 |
| no internal process | 有进程的 cgroup 不能给子 cgroup 开 domain 控制器 |
| `cgroup.procs` 写入 | 解析 → 权限 → 收集 css_set → can_attach → 提交迁移 |
| `cgroup.kill` | 往整棵子树发 `SIGKILL`，跳过内核线程 |
| pids | 分层计数，任一层超限就 `-EAGAIN` |
| memory | `page_counter` 管 max/high/min/low；max 是硬失败，high 是 throttle |
| cpu | `cpu.max` 变成调度器的 `cfs_bandwidth`；`cpu.weight` 是竞争时的比例 |
| io | 限**设备**带宽，不限路径；共享设备时分不清是谁的 IO |
| cpuset | `cpus` 是请求，`cpus.effective` 是父子求交后的实际集合 |
| freezer | `freeze` 是自己的请求，`e_freeze` 是 OR 上父节点后的生效值 |
| rstat | per-CPU 计数 + 增量传播，避免读全量时和更新撞车 |
| 边界 | cgroup 管「能用多少」，namespace 管「看得见什么」 |

三条容易记错的：

- **`cgroup.controllers` 是「我能用」，`cgroup.subtree_control` 是「给孩子用」**。
- **`memory.max` 超了是分配失败，`memory.high` 超了是节流**——两个不是一回事。
- **cgroup 不做隔离**：它能限制用量，但看不见的东西照样看得见，
  写得进去的文件也照样写得进去。

## 18.19 v7.4 相对老文章的改动

这棵树把 cgroup 的代码布局动过，老文章里的路径不少会踩空：

| 老版本的位置 | v7.4 实际 |
| --- | --- |
| `kernel/cgroup/cpu.c` | `kernel/sched/core.c`（cpu 控制器住进调度器） |
| `kernel/cgroup/memory.c` | `mm/memcontrol.c` |
| `kernel/cgroup/io.c` | `block/blk-cgroup.c` + `block/blk-throttle.c` |
| `kernel/cgroup/cpuacct.c` | 合并进 `cpu` 控制器 |
| `kernel/cgroup/blkio.c` | `block/blk-cgroup.c` |
| `kernel/cgroup/net_cls.c` | `kernel/net/core/...`（网络分类） |
| `kernel/cgroup/hugetlb.c` | `mm/hugetlb_cgroup.c` |
| `kernel/cgroup/devices.c` | 移到 LSM 一侧（device controller 归 BPF） |
| `include/linux/cgroup.h` | 大量定义挪进 `include/linux/cgroup-defs.h` |

**新加的控制器**：

- `dmem`（`kernel/cgroup/dmem.c`）——设备内存配额，Intel/RHEL 贡献。
- `misc`（`kernel/cgroup/misc.c`）——通用资源池。
- `rdma`（`kernel/cgroup/rdma.c`）——RDMA 资源限额。

**新加的 v2 文件**：

- `memory.peak`——记录用量峰值，写 0 复位。
- `memory.events.local` / `memory.events`——区分本级和整棵子树。
- `cgroup.max.depth` / `cgroup.max.descendants`——限制层级深度和子节点数。
- `cgroup.kill`——一把杀掉子树。
- `cpu.weight.nice`——用 nice 值表达权重。
- `cpus.exclusive` / `cpus.partition`——NUMA 隔离与分区。

另外 `struct cgroup` 里多了 `kill_seq`（给 `cgroup.kill` 做序号）、
`nr_populated_domain_children` / `nr_populated_threaded_children`
（把 domain 和 threaded 的 populated 计数拆开）。

## 18.20 下一章

容器这套东西到此就齐了：

- namespace 给你**一套视图**；
- cgroup 给你**一套配额**；
- 再加上镜像层（文件系统）和一丁点胶水，就是一个容器。

但容器终究是**跑在宿主机内核上**的进程。
它能不能真的安全，取决于两件事：

1. 这两套机制**接得对不对**——顺序错了、标志位漏了，隔离就有洞。
2. 剩下的内核面——系统调用、特权、文件描述符——有没有被**露出来**。

这两件事都不在「读内核源码」这条线上，而在**内核安全**那条线上。

**下一步**：回到 [Linux 源码学习之路：一张全景图 + 18 章路线](../../L1-getting-started/linux源码学习之路.md)
看一遍全局，把这条线读过的十来个阶段串起来。
再往下走，就该是内核安全那条线了。
