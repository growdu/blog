---
description: "内核给了你一整层观测手段：tracepoint、kprobe、perf、eBPF、/proc、debugfs、crash。这一章讲每层能看什么、开销多大、什么时候该用哪一层，以及怎么把 perf 与 ftrace 组合起来定位真正的性能问题。行号基于 v7.4 树。"
---

# 观测与调试：perf、ftrace、bpftrace、crash、eBPF

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：内核观测手段的全景分层与选型、tracepoint 的定义机制与 tracefs 接口、ftrace 的 function / function_graph 两个 tracer 与生产环境开销、kprobe / kretprobe / uprobe 的探测原理与动态事件接口、perf 的三层事件模型与采样原理、eBPF 的程序 / map / attach 三件套与 verifier 在防什么、/proc 与 debugfs / sysfs 的生产安全性、crash 的离线分析流程与符号构建、六个真实排障场景的组合拳、可复制的命令清单与 GDB 断点表，以及 v7.4 的变化对照表。 | 2026-12-06 |

> 目标：把「内核里发生了什么」这个问题拆成可以落地的操作。
> 读完你应该能回答：
> tracepoint、kprobe、perf event、eBPF 这四层观测手段，各自适合看什么？开销差多少个数量级？
> 为什么 `perf record` 说某个函数慢，`ftrace` 却说它走了完全不同的路径？
> verifier 到底在防什么？为什么它连「读一个内核指针」都不允许？
> 系统 load 高但 CPU 全闲、iowait 高、进程卡在 D 状态、软中断吃满 CPU —— 每种症状应该先开哪一层？
> 崩溃之后，手里只有 vmcore 和一个没有符号的 vmlinux，怎么一步步查到根因？
>
> 本文所有行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`，
> `git describe` 为 `v7.4-rc3-149-g666539eecdf4`）。
> 上一章讲并发与锁；这一章讲怎么把它观测出来。

## 11.1 全景：内核给了你哪几层观测手段

内核的观测接口不是一坨，而是**分层的**。每一层解决的是不同粒度的问题，
代价也不同。选错层的典型症状是：要么看不到想要的东西，要么看到了但把机器拖垮。

| 层 | 机制 | 能看什么 | 开销量级 | 什么时候用 |
| --- | --- | --- | --- | --- |
| tracepoint | ftrace 的静态埋点 | 事件级的语义（谁切换了、谁打开了文件） | 每事件几十到几百纳秒 | **默认首选** |
| kprobe / uprobe | 动态断点 | 任意函数的进入 / 返回 | 每命中几微秒（未优化） | tracepoint 没覆盖的路径 |
| perf event | PMU 硬件计数 + 软件计数 | 「多少」而不是「哪一次」 | 每采样一次约 1 微秒 | 找热点、量化占比 |
| eBPF | 在内核里跑受限程序 | 自定义聚合、过滤、统计 | 取决于程序复杂度 | tracepoint + kprobe 都不够时 |
| `/proc` | 伪文件系统 | 进程、内存、中断的快照 | 读一次几毫秒 | 日常巡检 |
| debugfs / tracefs | 调试专用文件系统 | 内部状态、trace buffer | 视文件而定 | 深挖 |
| sysfs | 设备模型 | 设备属性与拓扑 | 读一次几十微秒 | 日常巡检 |
| crash | 离线分析工具 | 崩溃瞬间的完整内存快照 | 零（事后） | 已经崩了 |

```mermaid
flowchart TD
    A["问题：内核里发生了什么"] --> B{"需要精确到每一次事件？"}
    B -->|"是，且有现成埋点"| C["tracepoint<br/>/sys/kernel/tracing/events/"]
    B -->|"是，但没有埋点"| D["kprobe / uprobe<br/>/sys/kernel/tracing/kprobe_events"]
    B -->|"否，只要占比"| E["perf event<br/>perf stat / perf record"]
    A --> F{"需要自定义聚合逻辑？"}
    F -->|"是"| G["eBPF<br/>bpftrace / bpftool / libbpf"]
    A --> H["已经崩了"]
    H --> I["crash<br/>vmcore + vmlinux + debuginfo"]
```

选型的核心方法论只有一句话：**从便宜到贵逐层升级**。

1. 先找 tracepoint。`/sys/kernel/tracing/available_events` 里能列出内核所有已注册的
   事件，覆盖面比大多数人以为的大得多 —— 调度、块层、网络、内存回收、文件系统全都有。
2. tracepoint 不够再上 kprobe。代价是从「零成本分支」变成「真的下断点」。
3. kprobe 还不够（要自己算、要跨事件关联、要按用户态逻辑过滤）才上 eBPF。
4. 「多少」的问题永远先问 perf。「哪一次」的问题才问 ftrace / eBPF。

| 症状 | 先开哪一层 | 理由 |
| --- | --- | --- |
| 「CPU 时间花在哪儿」 | perf stat / perf record | 需要的是占比，不是每一次 |
| 「这个函数为什么慢」 | perf record + ftrace | perf 给热点，ftrace 给路径 |
| 「谁在调这个函数」 | kprobe / eBPF | 需要参数和调用者上下文 |
| 「调度器在干什么」 | tracepoint（sched_*） | 内核自己埋好了 |
| 「进程卡住了」 | /proc/PID/stack + /proc/PID/wchan | 最便宜，通常直接给出答案 |
| 「已经 OOM / panic 了」 | crash | 事后分析，零开销 |

## 11.2 tracepoint：内核埋好的稳定观测点

### 11.2.1 它是什么

tracepoint 是**内核开发者主动埋在代码里的观测点**。它的定义形式是一段宏，
声明了「什么时候触发、记录哪些字段、怎么打印」。

以调度器切换为例，这棵树里事件定义在
`include/trace/events/sched.h:__trace_sched_switch_state`：

```c
// include/trace/events/sched.h:220-247
TRACE_EVENT(sched_switch,

	TP_PROTO(bool preempt,
		 struct task_struct *prev,
		 struct task_struct *next,
		 unsigned int prev_state),

	TP_ARGS(preempt, prev, next, prev_state),

	TP_STRUCT__entry(
		__array(	char,	prev_comm,	TASK_COMM_LEN	)
		__field(	pid_t,	prev_pid			)
		__field(	int,	prev_prio			)
		__field(	long,	prev_state			)
		__array(	char,	next_comm,	TASK_COMM_LEN	)
		__field(	pid_t,	next_pid			)
		__field(	int,	next_prio			)
	),

	TP_fast_assign(
		memcpy(__entry->prev_comm, prev->comm, TASK_COMM_LEN);
		__entry->prev_pid	= prev->pid;
		__entry->prev_prio	= prev->prio;
		__entry->prev_state	= __trace_sched_switch_state(preempt, prev_state, prev);
		memcpy(__entry->next_comm, next->comm, TASK_COMM_LEN);
		__entry->next_pid	= next->pid;
		__entry->next_prio	= next->prio;
		/* XXX SCHED_DEADLINE */
```

`TRACE_EVENT` 的五个参数对应五件事：

| 宏 | 作用 |
| --- | --- |
| `TP_PROTO` | 触发点的函数原型（编译器据此生成调用桩） |
| `TP_ARGS` | 传给 `trace_xxx()` 的实参列表 |
| `TP_STRUCT__entry` | 记录体的字段布局（决定 `raw` 事件的二进制格式） |
| `TP_fast_assign` | 触发时把现场变量拷进记录体 |
| `TP_printk` | 文本事件的打印格式（`%d`、`%s` 这类） |

注意 `TP_STRUCT__entry` 里**只有 `prev_comm` / `prev_pid` / `prev_prio` /
`prev_state` / `next_comm` / `next_pid` / `next_prio`** 这七个字段 ——
`prev` 和 `next` 指针本身不会被记录。

这是内核的硬规矩：**tracepoint 不得把内核指针
写进事件数据**，否则普通用户读 tracefs 就能拿到内核地址。

### 11.2.2 tracepoint 与 probe 的差别

这是本章最该先分清的一件事。

| | tracepoint | kprobe / uprobe |
| --- | --- | --- |
| 谁埋的 | 内核开发者主动写 | 你现场挂 |
| 触发方式 | 一个静态分支 + static_call | 真的改指令（int3） |
| 未启用时的开销 | 一次 `static_branch` 判断，预测失败约几纳秒 | 零（指令没被改） |
| 启用后的开销 | 一次函数调用 + 写 ring buffer | 异常陷入 + 单步 + 写 ring buffer |
| 稳定性 | 内核 ABI，字段名基本不变 | 依赖符号名和寄存器约定 |
| 适合 | 生产环境长期开 | 排障时临时开 |

关键差别在**未启用时**。tracepoint 的调用点在编译期就展开成了一个
static branch：

```c
// include/linux/tracepoint.h:365-382
#define __DEFINE_TRACE_EXT(_name, _ext, proto, args)			\
	static const char __tpstrtab_##_name[]				\
	__section("__tracepoints_strings") = #_name;			\
	extern struct static_call_key STATIC_CALL_KEY(tp_func_##_name);	\
	int __traceiter_##_name(void *__data, proto);			\
	void __probestub_##_name(void *__data, proto);			\
	struct tracepoint __tracepoint_##_name	__used			\
	__section("__tracepoints") = {					\
		.name = __tpstrtab_##_name,				\
		.key = STATIC_KEY_FALSE_INIT,				\
		.static_call_key = &STATIC_CALL_KEY(tp_func_##_name),	\
		.static_call_tramp = STATIC_CALL_TRAMP_ADDR(tp_func_##_name), \
		.iterator = &__traceiter_##_name,			\
		.probestub = &__probestub_##_name,			\
		.funcs = NULL,						\
		.ext = _ext,						\
	};								\
	__TRACEPOINT_ENTRY(_name);					\
```

每个 tracepoint 在链接期落到一个叫 `__tracepoints` 的特殊 section 里，
`struct tracepoint` 描述它的元信息：

```c
// include/linux/tracepoint-defs.h:39-46
struct tracepoint {
	const char *name;		/* Tracepoint name */
	struct static_key_false key;
	struct static_call_key *static_call_key;
	void *static_call_tramp;
	void *iterator;
	void *probestub;
	struct tracepoint_func __rcu *funcs;
```

这里已经能看出 v7.4 的一个变化：`static_call_key` 和 `static_call_tramp`
两个字段是**探针派发的新通道**。

老的 tracepoint 只有一个 `funcs` 链表，
新内核引入了 static call —— 探针数量少时走 static call（一次间接调用，
可被 CPU 的分支预测器命中），探针多时退回 `funcs` 链表遍历。
这是 `perf` 的 tracepoint 事件和 ftrace 的事件订阅能共存的关键。

### 11.2.3 调用点长什么样

内核里的实际调用点在 `kernel/sched/core.c:__schedule`：

```c
// kernel/sched/core.c:7379-7383
		psi_account_irqtime(rq, prev, next);
		psi_sched_switch(prev, next, !task_on_rq_queued(prev) ||
					     prev->se.sched_delayed);

		trace_sched_switch(preempt, prev, next, prev_state);
```

`trace_sched_switch(...)` 是一个内联展开的宏：先判 `tracepoint_enabled()`，
再走 static call 调 `__traceiter_sched_switch`，后者遍历订阅者链表，
每个订阅者是一个 `trace_event_call`（事件）或 `perf_event`（perf 采样）。

这就是为什么 tracepoint 能同时喂给 **ftrace**（写进 ring buffer）和
**perf**（走 perf event 的采样路径）：它们是同一批订阅者，只是消费方式不同。

### 11.2.4 tracefs：控制 tracepoint 的地方

tracepoint 的开关、过滤、输出全在 tracefs 里。这棵树里 tracefs 是一套
**独立的文件系统**（不是 debugfs 的子目录），入口在 `fs/tracefs/inode.c:tracefs_create_file`
的 `tracefs_create_file`。

内核自己在 `kernel/trace/trace.c` 里注册了这些控制文件，
`available_tracers` 和 `current_tracer` 就在 `kernel/trace/trace.c:init_tracer_tracefs`：

```c
// kernel/trace/trace.c:9007-9011
	trace_create_file("available_tracers", TRACE_MODE_READ, d_tracer,
			  tr, &show_traces_fops);

	trace_create_file("current_tracer", writable_mode, d_tracer,
			  tr, &set_tracer_fops);
```

内核还自带了一份 README，内容就是一份浓缩的使用手册
（`kernel/trace/trace.c:readme_msg`）：

```c
// kernel/trace/trace.c:4195-4212
static const char readme_msg[] =
	"tracing mini-HOWTO:\n\n"
	"By default tracefs removes all OTH file permission bits.\n"
	"When mounting tracefs an optional group id can be specified\n"
	"which adds the group to every directory and file in tracefs:\n\n"
	"\t e.g. mount -t tracefs [-o [gid=<gid>]] nodev /sys/kernel/tracing\n\n"
	"# echo 0 > tracing_on : quick way to disable tracing\n"
	"# echo 1 > tracing_on : quick way to re-enable tracing\n\n"
	" Important files:\n"
	"  trace\t\t\t- The static contents of the buffer\n"
	"\t\t\t  To clear the buffer write into this file: echo > trace\n"
	"  trace_pipe\t\t- A consuming read to see the contents of the buffer\n"
	"  current_tracer\t- function and latency tracers\n"
	"  available_tracers\t- list of configured tracers for current_tracer\n"
	"  error_log\t- error log for failed commands (that support it)\n"
	"  buffer_size_kb\t- view and modify size of per cpu buffer\n"
	"  buffer_total_size_kb  - view total size of all cpu buffers\n\n"
	"  trace_clock\t\t- change the clock used to order events\n"
```

注意 README 里写的挂载点是 `/sys/kernel/tracing` —— 这就是现代的标准位置。

| 文件 | 作用 | 常用写法 |
| --- | --- | --- |
| `available_events` | 列出所有可用的 tracepoint（`类别:事件名`） | `cat available_events` |
| `events/<类别>/<事件>/enable` | 单独开关一个事件 | `echo 1 > .../enable` |
| `events/<类别>/<事件>/filter` | 按字段过滤（pid、comm 等） | `echo 'common_pid==1234' > filter` |
| `events/<类别>/<事件>/format` | 看这个事件记录了什么字段 | `cat format` |
| `set_event` | 批量开关（不用进 events 目录） | `echo 'sched:sched_switch' > set_event` |
| `trace` | 读出当前 buffer 的全部内容 | `cat trace` |
| `trace_pipe` | **消费式**读，边写边读 | `cat trace_pipe` |
| `tracing_on` | 全局开关 | `echo 0 > tracing_on` |
| `buffer_size_kb` | 每 CPU ring buffer 大小 | `echo 4096 > buffer_size_kb` |
| `trace_options` | 输出选项（时间戳、print-parent 等） | `cat trace_options` |
| `available_tracers` | 当前内核编译进了哪些 tracer | `cat available_tracers` |
| `current_tracer` | 选哪个 tracer | `echo function > current_tracer` |

`trace` 和 `trace_pipe` 的区别：`trace` 是**静态快照**（读完
还在），`trace_pipe` 是**消费式**（读过就删）。`trace_pipe` 的读函数是
`tracing_read_pipe`（`kernel/trace/trace.c:tracing_read_pipe`），它先把上次的残留吐完，
再去 buffer 里捞新的：

```c
// kernel/trace/trace.c:5423-5447
tracing_read_pipe(struct file *filp, char __user *ubuf,
		  size_t cnt, loff_t *ppos)
{
	struct trace_iterator *iter = filp->private_data;
	ssize_t sret;

	/*
	 * Avoid more than one consumer on a single file descriptor
	 * This is just a matter of traces coherency, the ring buffer itself
	 * is protected.
	 */
	guard(mutex)(&iter->mutex);

	/* return any leftover data */
	sret = trace_seq_to_user(&iter->seq, ubuf, cnt);
	if (sret != -EBUSY)
		return sret;

	trace_seq_init(&iter->seq);

	if (iter->trace->read) {
		sret = iter->trace->read(iter, filp, ubuf, cnt, ppos);
		if (sret)
			return sret;
	}
```

这段代码里有一句「Avoid more than one consumer on a single file descriptor」
—— 同一个 fd 只能有一个读者。两个进程同时 `cat trace_pipe` 会互相抢数据。

### 11.2.5 trace-cmd 与内核 tracefs 的关系

`trace-cmd` 是独立工具，但它的数据采集部分**完全依赖内核的 tracefs**。

| | trace-cmd | 手写 shell + tracefs |
| --- | --- | --- |
| 采集 | 调 `trace-cmd record`，内部同样是写 tracefs | 自己写 `enable` / `echo 1 > tracing_on` |
| 输出 | 二进制 `trace.dat` + `trace-cmd report` 文本 | 直接是文本 |
| 时间戳 | 可用 `-O` 选项挂到 PTP/TSC 等硬件时钟 | 只有内核 `trace_clock` 提供的那几种 |
| 事件格式 | 自动从 `events/*/format` 读，能还原完整字段 | `cat trace` 也能看到，但字段名靠解析 |
| 离线 | `trace-cmd report` 在别的机器上也能读 | 不行 |
| 额外能力 | 插件（`trace-cmd plugin`）、latency 插件 | 无 |

关键点：**trace-cmd 没有自己的一套 trace 引擎**，它只是把 tracefs 的使用
封装得更舒服，并且额外做了「事件格式缓存」和「离线重放」。
所以内核的 tracefs 决定了你能看到什么，trace-cmd 决定了你多容易看。

| 内核 tracefs 提供的时钟 | 精度 | 代价 |
| --- | --- | --- |
| `local` | 每 CPU 各自读 TSC，跨 CPU 可能不同步 | 最低 |
| `global` | 全局同步 | 每次取时间要走全局锁，慢 |
| `counter` | 单调计数器 | 不是真时间 |
| `uptime` | jiffy | 粒度粗 |
| `perf` | 和 perf event 同一个时钟 | 中等 |
| `mono` / `boot` / `tai` | 单调 / 开机 / 国际原子时 | 好 |

## 11.3 ftrace：直接用 tracepoint 拼时间线

### 11.3.1 ftrace 是什么

ftrace 是内核的**函数追踪框架**。它最早的功能是「记录每个函数的进出」，
后来长成了两大类：

1. **function tracer** —— 记录函数入口，做成调用计数或调用图。
2. **event tracer** —— 记录 tracepoint 事件（上一节讲的那套）。

两者共享同一套 trace buffer、同一套过滤机制、同一套 tracefs 接口。

内核里 tracer 的抽象是 `struct tracer`（`kernel/trace/trace.h:tracer`）：

```c
// kernel/trace/trace.h:637-652
struct tracer {
	const char		*name;
	int			(*init)(struct trace_array *tr);
	void			(*reset)(struct trace_array *tr);
	void			(*start)(struct trace_array *tr);
	void			(*stop)(struct trace_array *tr);
	int			(*update_thresh)(struct trace_array *tr);
	void			(*open)(struct trace_iterator *iter);
	void			(*pipe_open)(struct trace_iterator *iter);
	void			(*close)(struct trace_iterator *iter);
	void			(*pipe_close)(struct trace_iterator *iter);
	ssize_t			(*read)(struct trace_iterator *iter,
					struct file *filp, char __user *ubuf,
					size_t cnt, loff_t *ppos);
	ssize_t			(*splice_read)(struct trace_iterator *iter,
					       struct file *filp,
```

每个 tracer 都是一个 `struct tracer` 实例 + 一组 `struct tracer_flags`（选项）。
`current_tracer` 文件写的就是 tracer 的名字。

### 11.3.2 function 与 function_graph 的差别

这棵树里两个最常用的函数 tracer 分别定义在
`kernel/trace/trace_functions.c:__tracer_data` 和
`kernel/trace/trace_functions_graph.c:__tracer_data`：

```c
// kernel/trace/trace_functions.c:491-503
static struct tracer function_trace __tracer_data =
{
	.name		= "function",
	.init		= function_trace_init,
	.reset		= function_trace_reset,
	.start		= function_trace_start,
	.default_flags	= &func_flags,
	.set_flag	= func_set_flag,
	.allow_instances = true,
#ifdef CONFIG_FTRACE_SELFTEST
	.selftest	= trace_selftest_startup_function,
#endif
};
```

```c
// kernel/trace/trace_functions_graph.c:1775-1792
static struct tracer graph_trace __tracer_data = {
	.name		= "function_graph",
	.update_thresh	= graph_trace_update_thresh,
	.open		= graph_trace_open,
	.pipe_open	= graph_trace_open,
	.close		= graph_trace_close,
	.pipe_close	= graph_trace_close,
	.init		= graph_trace_init,
	.reset		= graph_trace_reset,
	.print_line	= print_graph_function,
	.print_header	= print_graph_headers,
	.default_flags	= &tracer_flags,
	.set_flag	= func_graph_set_flag,
	.allow_instances = true,
#ifdef CONFIG_FTRACE_SELFTEST
	.selftest	= trace_selftest_startup_function_graph,
#endif
};
```

差别在输出形态：

| | `function` tracer | `function_graph` tracer |
| --- | --- | --- |
| 输出 | 一行一个函数：`cpuidle_enter+0x0/0x40` | 带缩进的调用树 |
| 深度 | 无限（只是函数入口） | 有最大深度限制 |
| 返回信息 | 不记录函数返回 | 记录进入/返回，能算耗时 |
| 选项前缀 | `options/func*` | `options/funcgraph-*` |
| 适合 | 统计「谁被调用了多少次」 | 看「调用链长什么样、谁在里面耗时」 |

`function_graph` 的输出长这样（示意）：

```text
           |  vfs_read() {
  3.234 us |    ksys_read() {
  4.567 us |      vfs_read() {
  ...
 12.345 us |    }
           |  }
```

每一行的 `|  ` 之间是**该函数占用的时间**（含子调用），前面的空格是**调用深度**。
这是排「某个系统调用内部时间花在哪」最直观的工具。

### 11.3.3 set_ftrace_filter：怎么按函数名过滤

不加过滤直接开 `function` tracer，等于把整个内核的函数调用都记一遍 ——
数据量能瞬间把 buffer 冲爆，机器直接卡死。所以**必须先过滤**。

过滤的实现入口是 `ftrace_filter_write`（`kernel/trace/ftrace.c:ftrace_filter_write`）：

```c
// kernel/trace/ftrace.c:5900-5905
ssize_t
ftrace_filter_write(struct file *file, const char __user *ubuf,
		    size_t cnt, loff_t *ppos)
{
	return ftrace_regex_write(file, ubuf, cnt, ppos, 1);
}
```

`set_ftrace_filter` 支持的语法（部分，来自 `kernel/trace/trace.c:tracing_trace_options_open` 一带的帮助文本）：

| 写法 | 含义 |
| --- | --- |
| `echo vfs_read > set_ftrace_filter` | 只记录 `vfs_read` |
| `echo 'vfs_*' > set_ftrace_filter` | 通配符匹配 |
| `echo '!*' > set_ftrace_filter` | 清空过滤（记录全部） |
| `echo ':mod:ext4' > set_ftrace_filter` | 只记录 ext4 模块里的函数 |
| `echo 'do_fault:traceoff' > set_ftrace_filter` | 命中时临时关掉 tracing（防递归） |
| `echo 'do_trap:traceoff:3' > set_ftrace_filter` | 关 3 次后再开 |

最后一种「traceoff」是**防递归**的关键。如果你在 `do_fault` 里插了探针，
而 `do_fault` 本身又触发 tracepoint，tracepoint 的处理代码可能再次 fault，
就死循环了。内核的做法是「命中即关闭 tracing，直到离开这个函数」。

除了 `set_ftrace_filter`，还有：

| 文件 | 作用 |
| --- | --- |
| `set_ftrace_filter` | 白名单：只记这些函数 |
| `set_ftrace_notrace` | 黑名单：记所有函数但排除这些 |
| `set_graph_function` | function_graph 的白名单 |
| `set_graph_notrace` | function_graph 的黑名单 |
| `available_filter_functions` | 列出当前可以过滤的函数名 |
| `stack_trace_filter` | 限制 `stack trace` 事件的栈深度来源 |
| `set_event` | 按名字开关 tracepoint 事件 |

`available_filter_functions` 的输出还带地址和模块信息：

```text
vfs_read [kernel]  (vfs_read+0x0/0x120)
```

### 11.3.4 function_graph 的选项

`function_graph` 有自己的一组选项，在 `options/funcgraph-*` 下：

| 选项 | 默认 | 作用 |
| --- | --- | --- |
| `options/funcgraph-duration` | 开启 | 是否显示每行耗时 |
| `options/funcgraph-proc` | 关闭 | 是否显示当前进程名（会切 PID，开销大） |
| `options/funcgraph-overhead` | 关闭 | 是否显示 tracer 自身的开销 |
| `options/funcgraph-tail` | 关闭 | 尾调用时把时间归给调用者 |
| `options/funcgraph-irqs` | 关闭 | 显示中断里的函数（开销大） |
| `options/funcgraph-frame` | 关闭 | 显示每帧的函数地址 |
| `options/funcgraph-graph-time` | 关闭 | 用时间戳而不是 CPU 计数 |
| `options/funcgraph-abstime` | 关闭 | 用绝对时间 |
| `max_graph_depth` | 0（不限） | 限制调用图深度 |

`options/funcgraph-proc` 是最值得警惕的一个：打开它意味着每记录一个函数
都要读一次 `current`，在高频函数上会明显拖慢系统。

### 11.3.5 生产环境的开销与注意事项

这是运维读者最关心的一段。结论先给：

> **在生产环境开 ftrace 是可以的，但必须满足三个条件：过滤到足够窄、
> 只开一个 tracer、只在短时间窗口内开。**

| 场景 | 能不能在生产开 | 理由 |
| --- | --- | --- |
| 开一个 tracepoint 事件（如 `sched:sched_switch`），采样窗口 30 秒 | 能 | 每事件几百纳秒，且可以只对特定 pid 开 |
| `function_graph` + `set_graph_function` 过滤到 3 个函数 | 能，但要有心理准备 | 命中时开销明显高于 tracepoint |
| `function` tracer 过滤到 100 个函数，全天开着 | 不建议 | 数据量大，buffer 反复被覆盖 |
| `function` tracer 不加过滤 | 绝对不行 | 每秒几百万条事件，会把机器打死 |
| `options/funcgraph-proc` 开着 + 高频函数 | 不行 | 每条记录都要取 current |

具体的开销来源有四个：

1. **记录本身**：往 per-CPU ring buffer 写一条记录。ring buffer 是每 CPU 一个，
   所以写入时没有跨 CPU 锁竞争 —— 这是 ftrace 设计上的关键。
2. **格式化**：`cat trace` 时才格式化（放在读取侧），所以「开着不动」几乎不花钱。
   但如果你用 `trace_pipe` 实时跟，格式化开销就落到采集侧了。
3. **时钟读取**：每条记录要打时间戳。用 `local` 时钟最便宜，用 `global` 时钟
   要拿全局锁，差距可以到十倍以上。
4. **buffer 被打满**：满了以后会覆盖旧数据（有 `overwrite` 模式）或丢新数据
   （`noprint` 模式）。默认是 `trace_clock` 那套打印，会看到
   `CPU:2 [LOST 123 EVENTS]`。

buffer 大小可以调：

```bash
cat /sys/kernel/debug/tracing/buffer_size_kb
echo 4096 > /sys/kernel/debug/tracing/buffer_size_kb
```

另外几条生产上的纪律：

| 纪律 | 原因 |
| --- | --- |
| 先 `echo 0 > tracing_on`，配好过滤再 `echo 1` | 避免配置窗口期记录无用数据 |
| 记得 `echo 0 > tracing_on` 收尾 | 忘记关是最常见的事故 |
| 不要同时开两个 tracer | `current_tracer` 是单选，但 tracer 之间会互相影响 |
| 用 `instances/` 建独立实例 | 多个租户各开各的，互不干扰 |
| 检查 `error_log` | 过滤器写错不会报错到终端，只会写到 `error_log` |

用 instance 隔离的做法：

```bash
cd /sys/kernel/debug/tracing
mkdir instances/myapp
cd instances/myapp
echo 'sched:sched_switch' > set_event
echo 1 > events/sched/sched_switch/enable
```

## 11.4 kprobe / kretprobe / uprobes：没有埋点也能观测

### 11.4.1 kprobe 的机制

tracepoint 覆盖不到的地方，kprobe 顶上：它把被探测函数的第一条指令
换成 `int3`（x86 上的断点指令），命中时陷入内核。

这棵树里探测点的描述是 `struct kprobe`（`include/linux/kprobes.h:kprobe`）：

```c
// include/linux/kprobes.h:59-94
struct kprobe {
	struct hlist_node hlist;

	/* list of kprobes for multi-handler support */
	struct list_head list;

	/*count the number of times this probe was temporarily disarmed */
	unsigned long nmissed;

	/* location of the probe point */
	kprobe_opcode_t *addr;

	/* Allow user to indicate symbol name of the probe point */
	const char *symbol_name;

	/* Offset into the symbol */
	unsigned int offset;

	/* Called before addr is executed. */
	kprobe_pre_handler_t pre_handler;

	/* Called after addr is executed, unless... */
	kprobe_post_handler_t post_handler;

	/* Saved opcode (which has been replaced with breakpoint) */
	kprobe_opcode_t opcode;

	/* copy of the original instruction */
	struct arch_specific_insn ainsn;

	/*
	 * Indicates various status flags.
	 * Protected by kprobe_mutex after this kprobe is registered.
	 */
	u32 flags;
};
```

注意 `opcode`（被替换掉的原指令）和 `ainsn`（原指令的架构相关副本）——
这是 kprobe 能「临时改指令」再恢复的基础。

x86 上的处理入口是 `kprobe_int3_handler`（`arch/x86/kernel/kprobes/core.c:kprobe_int3_handler`）：

```c
// arch/x86/kernel/kprobes/core.c:974-1010
int kprobe_int3_handler(struct pt_regs *regs)
{
	kprobe_opcode_t *addr;
	struct kprobe *p;
	struct kprobe_ctlblk *kcb;

	if (user_mode(regs))
		return 0;

	addr = (kprobe_opcode_t *)(regs->ip - sizeof(kprobe_opcode_t));
	/*
	 * We don't want to be preempted for the entire duration of kprobe
	 * processing. Since int3 and debug trap disables irqs and we clear
	 * IF while singlestepping, it must be no preemptible.
	 */

	kcb = get_kprobe_ctlblk();
	p = get_kprobe(addr);

	if (p) {
		if (kprobe_running()) {
			if (reenter_kprobe(p, regs, kcb))
				return 1;
		} else {
			set_current_kprobe(p, regs, kcb);
			kcb->kprobe_status = KPROBE_HIT_ACTIVE;

			/*
			 * If we have no pre-handler or it returned 0, we
			 * continue with normal processing.  If we have a
			 * pre-handler and it returned non-zero, that means
			 * user handler setup registers to exit to another
			 * instruction, we must skip the single stepping.
			 */
			if (!p->pre_handler || !p->pre_handler(p, regs))
				setup_singlestep(p, regs, kcb, 0);
			else
```

关键点：**`int3` 陷入 + 单步执行 + 恢复原指令**，每命中一次要走一遍这个流程。
这就是 kprobe 比 tracepoint 贵一个数量级的原因。

内核还做了 **kprobe 优化（kprobe optimization）**：如果被探测的函数第一条
指令可以相对跳转，kprobe 会把它改成一个 5 字节的相对 `jmp`，直接跳到
kprobe 的 trampoline，跳过 `int3` 的陷入开销。

这能把命中开销从「几微秒」
降到「几百纳秒」。但**有 `post_handler` 的 kprobe 不能优化**
（`kernel/kprobes.c:optimize_kprobe` 一带），因为优化后的路径没法在返回时做事。

### 11.4.2 kretprobe：返回地址 trampoline

kretprobe 要在函数**返回时**触发，问题是「返回」这个时刻没有硬件事件。
内核的做法是改写栈上的返回地址：把它换成一个 trampoline 地址，
函数 `ret` 的时候跳进 trampoline，trampoline 再调用 handler，
最后把真正的返回地址放回去继续返回。

这棵树里发生了一个重要变化：**kretprobe 的实现换成了 rethook**。

```c
// include/linux/kprobes.h:146-173
struct kretprobe {
	struct kprobe kp;
	kretprobe_handler_t handler;
	kretprobe_handler_t entry_handler;
	int maxactive;
	int nmissed;
	size_t data_size;
#ifdef CONFIG_KRETPROBE_ON_RETHOOK
	struct rethook *rh;
#else
	struct kretprobe_holder *rph;
#endif
};

#define KRETPROBE_MAX_DATA_SIZE	4096

struct kretprobe_instance {
#ifdef CONFIG_KRETPROBE_ON_RETHOOK
	struct rethook_node node;
#else
	struct rcu_head rcu;
	struct llist_node llist;
	struct kretprobe_holder *rph;
	kprobe_opcode_t *ret_addr;
	void *fp;
#endif
	char data[];
};
```

`CONFIG_KRETPROBE_ON_RETHOOK` 打开时，`struct kretprobe_instance` 里
不再有 `ret_addr` / `fp` 字段，而是内嵌一个 `struct rethook_node`：

```c
// include/linux/rethook.h:29-58
struct rethook {
	void			*data;
	/*
	 * To avoid sparse warnings, this uses a raw function pointer with
	 * __rcu, instead of rethook_handler_t. But this must be same as
	 * rethook_handler_t.
	 */
	void (__rcu *handler) (struct rethook_node *, void *, unsigned long, struct pt_regs *);
	struct objpool_head	pool;
	struct rcu_head		rcu;
};

/**
 * struct rethook_node - The rethook shadow-stack entry node.
 * @rcu: The rcu_head for deferred freeing.
 * @llist: The llist, linked to a struct task_struct::rethooks.
 * @rethook: The pointer to the struct rethook.
 * @ret_addr: The storage for the real return address.
 * @frame: The storage for the frame pointer.
 *
 * You can embed this to your extended data structure to store any data
 * on each entry of the shadow stack.
 */
struct rethook_node {
	struct rcu_head		rcu;
	struct llist_node	llist;
	struct rethook		*rethook;
	unsigned long		ret_addr;
	unsigned long		frame;
};
```

**rethook 是树里的通用机制**：它把「改写返回地址」抽象成
可复用的影子栈（shadow stack）。kretprobe 只是使用者之一。
多个 kretprobe 共用一套影子栈管理逻辑，嵌套调用时的
返回地址匹配（按帧指针回溯）由 `rethook_find_ret_addr`
（`kernel/trace/rethook.c:rethook_find_ret_addr`）处理。

内核里读 kretprobe 的返回值，BPF 侧走的是统一接口
`ftrace_regs_get_return_value()`（`include/linux/ftrace_regs.h:ftrace_regs_get_return_value`）：

```c
// include/linux/ftrace_regs.h:19-26
#define ftrace_regs_get_instruction_pointer(fregs) \
	instruction_pointer(&arch_ftrace_regs(fregs)->regs)
#define ftrace_regs_get_argument(fregs, n) \
	regs_get_kernel_argument(&arch_ftrace_regs(fregs)->regs, n)
#define ftrace_regs_get_stack_pointer(fregs) \
	kernel_stack_pointer(&arch_ftrace_regs(fregs)->regs)
#define ftrace_regs_get_return_value(fregs) \
	regs_return_value(&arch_ftrace_regs(fregs)->regs)
```

而内核 C 代码（比如 trace_kprobe 事件里取返回值）仍然直接用
`regs_return_value(regs)`（`kernel/trace/trace_kprobe.c:process_fetch_insn`）。

### 11.4.3 现场挂一个探针

kprobe 事件的控制文件是 `kprobe_events`，它的 fops 在
`kernel/trace/trace_kprobe.c:kprobe_events_ops`：

```c
// kernel/trace/trace_kprobe.c:1377-1384
static const struct file_operations kprobe_events_ops = {
	.owner          = THIS_MODULE,
	.open           = probes_open,
	.read           = seq_read,
	.llseek         = seq_lseek,
	.release        = seq_release,
	.write		= probes_write,
};
```

写进去的语法（`Documentation/trace/kprobetrace.rst:probe` 起）：

```text
p[:[GRP/][EVENT]] [MOD:]SYM[+offs]|MEMADDR [FETCHARGS]	: Set a probe
r[MAXACTIVE][:[GRP/][EVENT]] [MOD:]SYM[+0] [FETCHARGS]	: Set a return probe
p[:[GRP/][EVENT]] [MOD:]SYM[+0]%return [FETCHARGS]	: Set a return probe
-:[GRP/][EVENT]						: Clear a probe
```

参数说明在 `Documentation/trace/kprobetrace.rst:probe` 附近：

| 记号 | 含义 |
| --- | --- |
| `%REG` | 取寄存器 |
| `@ADDR` | 取内存（内核地址） |
| `@SYM[+offs]` | 取某个数据符号的内容 |
| `$argN` | 取第 N 个函数参数（x86 上） |
| `+|-offs` | 相对某个符号的偏移 |
| `stacktrace` | 抓调用栈 |
| `maxactive=N` | kretprobe 的最大并发实例数 |

实际用法：

```bash
cd /sys/kernel/debug/tracing

# 1) 挂一个进入探针，记录参数和返回值
echo 'p:vfs_read_enter vfs_read file=$arg1 count=$arg2' >> kprobe_events
echo 'r:vfs_read_ret vfs_read ret=$retval' >> kprobe_events

# 2) 打开事件
echo 1 > events/vfs_read_enter/enable
echo 1 > events/vfs_read_ret/enable

# 3) 看
cat trace

# 4) 清理
echo '-:vfs_read_enter' >> kprobe_events
echo '-:vfs_read_ret' >> kprobe_events
```

也可以用 `dynamic_events` 这个统一入口（`Documentation/trace/kprobetrace.rst:probe`）：

```text
You can also use /sys/kernel/tracing/dynamic_events instead of
kprobe_events. That interface will provide unified access to other
dynamic events too.
```

`dynamic_events` 的 fops 在 `kernel/trace/trace_dynevent.c:dynamic_events_ops`，
它同时管着 uprobes、fprobe、synthetic event 等所有「动态事件」。

### 11.4.4 uprobes：用户态的对应物

uprobes 是 kprobe 在用户空间的镜像：把用户态进程某条指令换成 `int3`。
这棵树里它在 `kernel/events/uprobes.c`（注意**不在** `kernel/uprobes.c`）：

```c
// kernel/events/uprobes.c:62-80
struct uprobe {
	struct rb_node		rb_node;	/* node in the rb tree */
	refcount_t		ref;
	struct rw_semaphore	register_rwsem;
	struct rw_semaphore	consumer_rwsem;
	struct list_head	pending_list;
	struct list_head	consumers;
	struct inode		*inode;		/* Also hold a ref to inode */
	union {
		struct rcu_head		rcu;
		struct work_struct	work;
	};
	loff_t			offset;
	loff_t			ref_ctr_offset;
	unsigned long		flags;		/* "unsigned long" so bitops work */

	/*
	 * The generic code assumes that it has two members of unknown type
	 * owned by the arch-specific code:
```

`struct uprobe` 用 rbtree 按「inode + offset」索引，一个二进制里的同一个
偏移可以同时被多个进程挂（`consumers` 链表）。

uprobes 的挂载点跟 kprobe 不一样：

| | kprobe | uprobe |
| --- | --- | --- |
| 语法 | `p:grp/ev SYM` | `p:grp/ev /path/to/binary:0x1234` |
| 依赖 | 符号名 | 二进制文件 + 偏移 |
| 用户态参数 | 寄存器 | 读用户内存 |
| 进程范围 | 全局 | 可以按 pid 过滤 |

内核里还有第三种：**fprobe**（`kernel/trace/fprobe.c`），它把「函数探针」
和「用户态探针」组合起来，可以同时挂在内核函数和用户函数上，
并且支持一次性（one-shot）触发。老文章里基本没人提这个，它是这棵树里
比较新的东西。

### 11.4.5 动态 kprobe 的代价

| 代价来源 | 说明 |
| --- | --- |
| 断点陷入 | 每命中一次 `int3` 陷入 + 单步恢复，几微秒 |
| 无法优化 | 有 `post_handler` 的 kprobe 不能优化（`kernel/kprobes.c:post_handler`） |
| 指令缓存失效 | 改写指令会让 I-cache 失效，热点函数上影响明显 |
| 调试寄存器有限 | x86 只有 4 个硬件断点，但 kprobe 走的是 int3，理论上不限数量 |
| 不能探测的地方 | `NOKPROBE_SYMBOL` 标注的函数、内联函数、被优化掉的黑名单函数 |

内核自己也承认这一点，`Documentation/trace/kprobes.rst` 那篇文档里
专门有一节「Probe Overhead」。

能探测哪些函数，看 `available_filter_functions`；不能探测的看
`/proc/kallsyms` 里带 `[kprobes]` 标记的。

## 11.5 perf：把事件变成可统计的采样

### 11.5.1 perf 的三层事件模型

perf 的事件分三层，这是理解 perf 的关键：

| 层 | 例子 | 计的是什么 | 典型用法 |
| --- | --- | --- | --- |
| 硬件事件 | `cycles`、`instructions`、`cache-misses`、`branch-misses` | PMU 硬件计数器 | 找 CPU 热点 |
| 软件事件 | `task-clock`、`page-faults`、`context-switches`、`cpu-migrations` | 内核软计数器 | 找切换/迁移开销 |
| tracepoint 事件 | `sched:sched_switch`、`syscalls:sys_enter_open` | 和 ftrace 同一套埋点 | 事件级统计与采样 |

perf 的命令注册在 `tools/perf/perf.c:commands` 这张表里：

```c
// tools/perf/perf.c:98-128
static const struct cmd_struct commands[] = {
	{ "archive",	NULL,	0 },
	{ "buildid-cache", cmd_buildid_cache, 0 },
	{ "buildid-list", cmd_buildid_list, 0 },
	{ "check",	cmd_check,	0 },
	{ "config",	cmd_config,	0 },
	{ "c2c",	cmd_c2c,	0 },
	{ "diff",	cmd_diff,	0 },
	{ "evlist",	cmd_evlist,	0 },
	{ "help",	cmd_help,	0 },
	{ "iostat",	NULL,	0 },
	{ "kallsyms",	cmd_kallsyms,	0 },
	{ "list",	cmd_list,	0 },
	{ "record",	cmd_record,	0 },
	{ "report",	cmd_report,	0 },
	{ "bench",	cmd_bench,	0 },
	{ "stat",	cmd_stat,	0 },
	{ "timechart",	cmd_timechart, 0 },
	{ "top",	cmd_top,	0 },
	{ "annotate",	cmd_annotate, 0 },
	{ "version",	cmd_version,	0 },
	{ "script",	cmd_script,	0 },
	{ "sched",	cmd_sched,	0 },
	{ "probe",	cmd_probe,	0 },
	{ "kmem",	cmd_kmem,	0 },
	{ "lock",	cmd_lock,	0 },
	{ "kvm",	cmd_kvm,	0 },
	{ "test",	cmd_test,	0 },
	{ "trace",	cmd_trace,	0 },
	{ "inject",	cmd_inject,	0 },
	{ "mem",	cmd_mem,	0 },
```

三个主力子命令的分工：

| 命令 | 回答什么问题 | 输出 |
| --- | --- | --- |
| `perf stat` | 计数是多少？ | 事件计数表（+ 百分比） |
| `perf record` + `perf report` | 时间花在哪儿？ | 采样点 → 函数归属 → 火焰图 |
| `perf probe` | 在某个函数上挂探针 | 在函数入口/返回处采样 |

### 11.5.2 perf 怎么和 tracepoint 结合

perf 把 tracepoint 当成一种特殊的事件源。事件名的格式是
`<类别>:<事件名>`，比如 `sched:sched_switch`。

打开一个 tracepoint 事件时，perf 会构造一个 `PERF_TYPE_TRACEPOINT` 的
`perf_event_attr`（`tools/perf/util/evsel.c:perf_event_attr`）：

```c
// tools/perf/util/evsel.c:652-660
	struct perf_event_attr attr = {
		.type	       = PERF_TYPE_TRACEPOINT,
		.sample_type   = (PERF_SAMPLE_RAW | PERF_SAMPLE_TIME |
				PERF_SAMPLE_CPU | PERF_SAMPLE_PERIOD),
	};
	struct evsel *evsel = zalloc(perf_evsel__object.size);
	int err = -ENOMEM, id = -1;

	if (evsel == NULL)
```

注意 `PERF_SAMPLE_RAW`：tracepoint 的负载是**原始事件数据**，perf 不解析它，
而是靠 `events/<类别>/<事件>/format` 描述的字段布局，在**离线**（report 时）
才解析成字段名。

这就是为什么 `perf record -e sched:sched_switch` 出来的
`perf.data` 在别的机器上也能读 —— 只要那个机器也有同样的 tracefs format 文件。

命令行的解析走 `tools/perf/util/parse-events.y:PE_ABORT` 这条规则：

```c
// tools/perf/util/parse-events.y:371-390
event_legacy_tracepoint:
tracepoint_name opt_event_config
{
	struct parse_events_state *parse_state = _parse_state;
	struct parse_events_error *error = parse_state->error;
	struct list_head *list;
	int err;

	list = alloc_list();
	if (!list)
		YYNOMEM;

	err = parse_events_add_tracepoint(parse_state, list, $1.sys, $1.event,
					error, $2, &@1);

	parse_events_terms__delete($2);
	free($1.sys);
	free($1.event);
	if (err) {
		free(list);
```

`perf probe` 则相反 —— 它用 kprobe 造一个**新的事件**，让 perf 来采样：

```bash
# 在 vfs_read 入口采样
perf probe -x ./probe
# 生成 /sys/kernel/debug/tracing/kprobe_events:
#   p:probe_vfs_read vfs_read

perf record -e probe:probe_vfs_read -a -- sleep 10
perf report --stdio
```

这条路径把 kprobe（动态、任意函数）和 perf（采样 + 符号化 + 火焰图）
结合了起来，是「perf 告诉你哪儿慢，ftrace 告诉你它走了哪条路」这句话的
具体落地方式之一。

### 11.5.3 perf.data 是怎么来的

perf 的采集路径：

1. `perf record` 解析事件，构造 `perf_event_attr`。
2. 对每个 CPU 调 `perf_event_open` 系统调用。调用点在
   `tools/perf/util/evsel.c:evsel__open_cpu`：

```c
// tools/perf/util/evsel.c:3102-3108
			pr_debug2_peo("sys_perf_event_open: pid %d  cpu %d  group_fd %d  flags %#lx",
				pid, cpu.cpu, group_fd, evsel->open_flags);

			fd = sys_perf_event_open(&evsel->core.attr, pid, cpu.cpu,
						group_fd, evsel->open_flags);

			FD(evsel, idx, thread) = fd;
```

3. 内核在每次事件触发时，把一条 sample 写进用户态 mmap 好的
   per-CPU ring buffer。**用户态不需要系统调用就能取到数据** ——
   perf 定期读 mmap 区域，把新数据格式化写进 `perf.data`。
4. 采样频率由 `sample_freq` / `sample_period` 控制，
   `tools/perf/util/evsel.c:evsel__set_default_freq_period` 一带做频率与周期的换算。

采样原理：

| 概念 | 含义 |
| --- | --- |
| 采样频率（`-F`） | 每秒采多少次，perf 根据实际负载自动调整 `sample_period` |
| 采样周期（`-c`） | 每发生 N 次事件采一次 |
| 频率模式 | perf 根据事件实际发生率动态调整周期，保证每秒采到目标次数 |
| 周期模式 | 固定周期，可重现，但负载低时会采不到样本 |

perf 的 mmap ring buffer 有三个关键设计：

| 设计 | 含义 |
| --- | --- |
| per-CPU | 每个 CPU 一个 buffer，写入无锁竞争 |
| watermark | 水位线唤醒，避免频繁陷入内核 |
| lost 计数 | buffer 满了会丢样本，`perf report` 会提示 lost events |

一个常见坑：`perf record` 在机器很忙时丢样本很多。解法是
`-m` 增大 mmap 缓冲，或者降低采样频率（`-F 99` 而不是 `-F 9999`）。

### 11.5.4 perf 的离线处理

`perf.data` 是个自定义二进制格式。读它的流程在
`tools/perf/util/session.c:perf_session__process_events`：

```c
// tools/perf/util/session.c:3871-3883
int perf_session__process_events(struct perf_session *session)
{
	if (perf_session__register_idle_thread(session) < 0)
		return -ENOMEM;

	if (perf_data__is_pipe(session->data))
		return __perf_session__process_pipe_events(session);

	if (perf_data__is_dir(session->data) && session->data->dir.nr)
		return __perf_session__process_dir_events(session);

	return __perf_session__process_events(session);
}
```

三个分支对应三种输入：管道（`perf record | perf report`）、目录（多次采集合并）、
普通文件。

符号化发生在 `tools/perf/util/machine.c` 里。内核地址要变成函数名，
靠的是 build-id + 符号表：

```bash
# 1. 看采样落在哪些符号
perf report --stdio --sort symbol

# 2. 看某个函数的汇编级热点
perf annotate vfs_read

# 3. 火焰图
perf report --stdio | flamegraph.pl > flame.svg
```

`perf report` 靠的是 `/proc/kallsyms` 或 build-id cache 把地址翻译成符号。
所以**内核必须有符号**（`CONFIG_KALLSYMS`），否则 report 出来全是
`[unknown]`。

### 11.5.5 perf 与 ftrace 的分工

这是本章最需要记住的一句话：

| 问题 | 工具 | 原因 |
| --- | --- | --- |
| 哪个函数占 CPU 时间最多？ | `perf record` + `perf report` | 采样 + 统计，直接给占比 |
| 这个函数内部的时间分布？ | `perf annotate` | 采样点的指令级归属 |
| 这个函数被谁调用？ | ftrace `function_graph` | 调用栈是显式的 |
| 这次调用到底走了哪条分支？ | ftrace `function_graph` / kprobe | 路径信息 |
| 系统调用的延迟分布？ | `perf trace` / tracepoint | 事件级时间戳 |
| 上下文切换了多少次？ | `perf stat -e context-switches` | 计数器 |

用一句话概括：**perf 是抽样统计，回答「多少」；ftrace 是全量记录，回答「哪一次」**。

一个实用的组合拳：

```bash
# 1. perf 定位热点
perf record -F 999 -g -- sleep 30
perf report --stdio | head -30

# 2. 假设热点是 vfs_read，开 ftrace 看它内部路径
cd /sys/kernel/debug/tracing
echo 'function_graph' > current_tracer
echo 'vfs_read' > set_graph_function
echo 1 > tracing_on
sleep 30
echo 0 > tracing_on
cat trace > /tmp/graph.txt
```

## 11.6 eBPF：可编程的观测

### 11.6.1 BPF 的三大件

BPF 程序不是随便一段 C 代码塞进内核就能跑的。它由三部分组成：

| 件 | 是什么 | 干什么 | 在这棵树里的位置 |
| --- | --- | --- | --- |
| **程序（prog）** | 一段受限的 BPF 指令序列 | 在内核里执行 | `kernel/bpf/verifier.c`（校验）、`kernel/bpf/core.c`（分配与 JIT） |
| **map** | 内核里的哈希表 / 数组 / 环形缓冲 | 存状态、和用户态交换数据 | `kernel/bpf/syscall.c`（创建）、`kernel/bpf/map_in_map.c`（嵌套）、`kernel/bpf/ringbuf.c`（ringbuf） |
| **attach** | 把程序挂到某个触发点上 | 决定什么时候跑 | `kernel/bpf/trampoline.c`（fentry/fexit）、`kernel/trace/bpf_trace.c`（tracepoint / kprobe / uprobe）、`kernel/bpf/mprog.c`（多挂载） |

用户态通过 `bpf()` 系统调用驱动这一切。命令分发表在
`kernel/bpf/syscall.c:__sys_bpf` 附近：

| 命令 | 干什么 |
| --- | --- |
| `BPF_MAP_CREATE` | 建 map |
| `BPF_MAP_LOOKUP_ELEM` / `BPF_MAP_UPDATE_ELEM` | 读写 map 元素 |
| `BPF_PROG_LOAD` | 加载程序（触发 verifier） |
| `BPF_PROG_ATTACH` | 把程序挂到某个点 |
| `BPF_LINK_CREATE` | 创建 link（attach 的新式接口） |
| `BPF_BTF_LOAD` | 加载 BTF |
| `BPF_PROG_GET_FD_BY_ID` | 按 id 拿程序 |
| `BPF_OBJ_GET_INFO_BY_FD` | 查对象信息（bpftool 的数据来源） |

### 11.6.2 程序：verifier 在防什么

程序加载的入口是 `bpf_prog_load`（`kernel/bpf/syscall.c:bpf_prog_load`）：

```c
// kernel/bpf/syscall.c:2952-2966
static int bpf_prog_load(union bpf_attr *attr, bpfptr_t uattr, struct bpf_log_attr *attr_log)
{
	enum bpf_prog_type type = attr->prog_type;
	struct bpf_prog *prog, *dst_prog = NULL;
	struct btf *attach_btf = NULL;
	struct bpf_token *token = NULL;
	bool bpf_cap;
	int err;
	char license[128];
	bool multi_func;

	if (CHECK_ATTR(BPF_PROG_LOAD))
		return -EINVAL;

	if (attr->prog_flags & ~(BPF_F_STRICT_ALIGNMENT |
```

它做完一堆属性检查之后，会在 `kernel/bpf/syscall.c:bpf_check` 调 `bpf_check()`，
进入 verifier。

verifier 的核心机制，kernel 自己的注释写得最清楚
（`kernel/bpf/verifier.c:bpf_mem_alloc` 起）：

```c
// kernel/bpf/verifier.c:63-120（节选，省略了中间几行）
/* bpf_check() is a static code analyzer that walks eBPF program
 * instruction by instruction and updates register/stack state.
 * All paths of conditional branches are analyzed until 'bpf_exit' insn.
 *
 * The first pass is depth-first-search to check that the program is a DAG.
 * It rejects the following programs:
 * - larger than BPF_MAXINSNS insns
 * - if loop is present (detected via back-edge)
 * - unreachable insns exist (shouldn't be a forest. program = one function)
 * - out of bounds or malformed jumps
 * The second pass is all possible path descent from the 1st insn.
 ...
 * On entry to each instruction, each register has a type, and the instruction
 * changes the types of the registers depending on instruction semantics.
 ...
 * At the start of BPF program the register R1 contains a pointer to bpf_context
 * and has type PTR_TO_CTX.
 ...
 * When verifier sees load or store instructions the type of base register
 * can be: PTR_TO_MAP_VALUE, PTR_TO_CTX, PTR_TO_STACK, PTR_TO_SOCKET. These are
 * four pointer types recognized by check_mem_access() function.
```

verifier 入口本身：

```c
// kernel/bpf/verifier.c:23940-23956
int bpf_check(struct bpf_prog **prog, union bpf_attr *attr, bpfptr_t uattr,
	      struct bpf_log_attr *attr_log)
{
	u64 start_time = ktime_get_ns();
	struct bpf_verifier_env *env;
	int i, len, ret = -EINVAL, err;
	bool is_priv;

	BTF_TYPE_EMIT(enum bpf_features);

	/* no program is valid */
	if (ARRAY_SIZE(bpf_verifier_ops) == 0)
		return -EINVAL;

	/* 'struct bpf_verifier_env' can be global, but since it's not small,
	 * allocate/free it every time bpf_check() is called
	 */
```

**verifier 具体在防什么？** 归纳成五类：

| 类别 | 例子 | 如果不防会怎样 | 相关代码 |
| --- | --- | --- | --- |
| **越界访问** | 读 map value 超出 `value_size`；栈访问超出 512 字节 | 读到别的 map 的数据或内核内存 | `check_mem_access()`（`kernel/bpf/verifier.c:check_mem_access`）、`check_stack_access_within_bounds()`（`kernel/bpf/verifier.c:check_stack_access_within_bounds`） |
| **内核指针泄漏** | 把 `PTR_TO_CTX` 之类的指针写进 map 或发给用户态 | 普通用户拿到内核地址 → 可以绕过 KASLR | `check_reference_leak()`（`kernel/bpf/verifier.c:check_reference_leak`） |
| **死循环** | 程序里有回边 | 挂死内核 | 第一遍 DFS 检查 DAG；`kernel/bpf/verifier.c:bpf_mem_alloc` 的注释直说了 |
| **类型不匹配** | 把标量当指针传给 helper | 任意内存读写 | `check_reg_type()`（`kernel/bpf/verifier.c:check_reg_type`） |
| **越权 helper 调用** | 非特权程序调用特权 helper | 提权 | `check_helper_call()`（`kernel/bpf/verifier.c:check_helper_call`） |

指针泄漏的检查长这样：

```c
// kernel/bpf/verifier.c:12408-12417
static int check_reference_leak(struct bpf_verifier_env *env, bool exception_exit)
{
	struct bpf_verifier_state *state = env->cur_state;
	enum bpf_prog_type type = resolve_prog_type(env->prog);
	struct bpf_reg_state *reg = reg_state(env, BPF_REG_0);
	bool refs_lingering = false;
	int i;

	if (!exception_exit && cur_func(env)->frameno)
		return 0;
```

它在程序退出时检查 R0（返回值寄存器）以及栈上还活着的引用
（`state->refs`）里有没有 `REF_TYPE_PTR` 类型的指针。有就拒绝。

一句话总结 verifier 的哲学：

> **BPF 程序必须在「不信任用户输入」的前提下，证明自己不会越界、不会泄漏指针、
> 不会死循环。** 证明的方式是**静态分析 + 符号执行**：把每条路径都走一遍，
> 维护每个寄存器的「类型 + 取值范围」。

代价是加载慢（几毫秒到几百毫秒）和程序复杂度受限（有指令数上限、
分支数上限、栈大小固定 512 字节）。

`check_mem_access` 上面那段注释里有一句很值得记：
「four pointer types recognized by check_mem_access() function」——
这棵树里 verifier 只承认四种指针类型（map value、ctx、stack、socket），
其他类型的指针访问一律拒绝。

### 11.6.3 map：程序和用户态之间的存储

map 的类型枚举在 `include/uapi/linux/bpf.h:bpf_map_type`：

```c
// include/uapi/linux/bpf.h:1041-1059
enum bpf_map_type {
	BPF_MAP_TYPE_UNSPEC,
	BPF_MAP_TYPE_HASH,
	BPF_MAP_TYPE_ARRAY,
	BPF_MAP_TYPE_PROG_ARRAY,
	BPF_MAP_TYPE_PERF_EVENT_ARRAY,
	BPF_MAP_TYPE_PERCPU_HASH,
	BPF_MAP_TYPE_PERCPU_ARRAY,
	BPF_MAP_TYPE_STACK_TRACE,
	BPF_MAP_TYPE_CGROUP_ARRAY,
	BPF_MAP_TYPE_LRU_HASH,
	BPF_MAP_TYPE_LRU_PERCPU_HASH,
	BPF_MAP_TYPE_LPM_TRIE,
	BPF_MAP_TYPE_ARRAY_OF_MAPS,
	BPF_MAP_TYPE_HASH_OF_MAPS,
	BPF_MAP_TYPE_DEVMAP,
	BPF_MAP_TYPE_SOCKMAP,
	BPF_MAP_TYPE_CPUMAP,
	BPF_MAP_TYPE_XSKMAP,
```

选型对照：

| map 类型 | 用途 | bpftrace/bpftool 里的对应 |
| --- | --- | --- |
| `HASH` | 通用键值对 | `bpftool map create ... type hash` |
| `ARRAY` | 定长数组，按下标 | `type array` |
| `LRU_HASH` | 有上限的哈希表，满了淘汰 | `type lru_hash` |
| `PERF_EVENT_ARRAY` | perf event 输出目标 | `type perf_event_array` |
| `RINGBUF` | 环形缓冲，程序 → 用户态 | `type ringbuf` |
| `ARRAY_OF_MAPS` / `HASH_OF_MAPS` | map 套 map | `type array_of_maps` |
| `STACK_TRACE` | 存调用栈 | `type stack_trace` |
| `BLOOM_FILTER` | 布隆过滤器，快速判「在不在」 | `type bloom_filter` |

**map-in-map** 是最需要解释的一种：外层 map 的 value 里装的是「内层 map 的
fd」。它的元数据分配在 `kernel/bpf/map_in_map.c:bpf_map_meta_alloc`：

```c
// kernel/bpf/map_in_map.c:10-35
struct bpf_map *bpf_map_meta_alloc(int inner_map_ufd)
{
	struct bpf_map *inner_map, *inner_map_meta;
	u32 inner_map_meta_size;
	CLASS(fd, f)(inner_map_ufd);

	inner_map = __bpf_map_get(f);
	if (IS_ERR(inner_map))
		return inner_map;

	/* Does not support >1 level map-in-map */
	if (inner_map->inner_map_meta)
		return ERR_PTR(-EINVAL);
	if (inner_map->excl_prog_sha)
		return ERR_PTR(-ENOTSUPP);
	if (!inner_map->ops->map_meta_equal)
		return ERR_PTR(-ENOTSUPP);

	/* An inner map has no used_maps reference to hold it under a queued callback. */
	if (btf_record_has_field(inner_map->record, BPF_RCU_HEAD))
		return ERR_PTR(-EOPNOTSUPP);

	inner_map_meta_size = sizeof(*inner_map_meta);
	/* In some cases verifier needs to access beyond just base map. */
	if (inner_map->ops == &array_map_ops || inner_map->ops == &percpu_array_map_ops)
		inner_map_meta_size = sizeof(struct bpf_array);
```

注意它被拆成了**单独的一个文件**（老文章里这段代码在 `kernel/bpf/syscall.c`）。
两个细节说明了 map-in-map 的复杂度：

- 只支持**一层**嵌套（`inner_map->inner_map_meta` 非空就报错）。
- 内层 map 的元数据大小可能超过 `struct bpf_map` 本身（array 类型要按
  `struct bpf_array` 算），因为 verifier 需要看到内层 map 的完整布局。

**ringbuf** 是现代 eBPF 输出数据的主力。它的分配在
`kernel/bpf/ringbuf.c:bpf_ringbuf_alloc`：

```c
// kernel/bpf/ringbuf.c:172-192
static struct bpf_ringbuf *bpf_ringbuf_alloc(size_t data_sz, int numa_node, bool overwrite_mode)
{
	struct bpf_ringbuf *rb;

	rb = bpf_ringbuf_area_alloc(data_sz, numa_node);
	if (!rb)
		return NULL;

	raw_res_spin_lock_init(&rb->spinlock);
	atomic_set(&rb->busy, 0);
	init_waitqueue_head(&rb->waitq);
	init_irq_work(&rb->work, bpf_ringbuf_notify);

	rb->mask = data_sz - 1;
	rb->consumer_pos = 0;
	rb->producer_pos = 0;
	rb->pending_pos = 0;
	rb->overwrite_mode = overwrite_mode;

	return rb;
}
```

它和 `PERF_EVENT_ARRAY` 的差别：

| | perf event array | ringbuf |
| --- | --- | --- |
| 每次输出 | 一次系统调用（`perf_event_output`） | 一次原子操作写进共享内存 |
| 数据保序 | 不保证 | 保证 |
| 满了 | 丢 | 丢（普通模式）或覆盖旧的（overwrite 模式） |
| 延迟 | 较高 | 很低 |

所以现代的 eBPF 观测工具基本都用 ringbuf。

### 11.6.4 attach：程序挂到哪里

BPF 程序的挂载点分几类：

| 挂载类型 | 挂到哪 | 实现 | 特点 |
| --- | --- | --- | --- |
| `BPF_PROG_TYPE_KPROBE` | 任意内核函数 | kprobe + `bpf_kprobe_multi_link_attach`（`kernel/trace/bpf_trace.c:bpf_kprobe_multi_link_attach`） | 灵活，能拿参数 |
| `BPF_PROG_TYPE_TRACEPOINT` | tracepoint | `bpf_probe_register`（`kernel/trace/bpf_trace.c:bpf_probe_register`） | 稳定 |
| `BPF_PROG_TYPE_RAW_TRACEPOINT` | tracepoint 的原始形式 | `bpf_get_raw_tracepoint`（`kernel/trace/bpf_trace.c:bpf_get_raw_tracepoint`） | 最快，能拿原始参数 |
| `BPF_TRACE_FENTRY` / `FXIT` | 任意可被 ftrace 追踪的函数 | trampoline（`kernel/bpf/trampoline.c`） | 最快，参数直接放寄存器 |
| `BPF_TRACE_FENTRY_MULTI` | 一组函数 | `kernel/bpf/mprog.c` | 一次 attach 挂多个 |

tracepoint 挂载的实现很直白 —— 按名字找到 tracepoint：

```c
// kernel/trace/bpf_trace.c:2093-2103
struct bpf_raw_event_map *bpf_get_raw_tracepoint(const char *name)
{
	struct bpf_raw_event_map *btp = __start__bpf_raw_tp;

	for (; btp < __stop__bpf_raw_tp; btp++) {
		if (!strcmp(btp->tp->name, name))
			return btp;
	}

	return bpf_get_raw_tracepoint_module(name);
}
```

`__start__bpf_raw_tp` / `__stop__bpf_raw_tp` 是链接器符号，
把内核里所有 `DEFINE_BPF_RAW_TP()` 声明的 tracepoint 圈成一个数组。
启动时填好，attach 时按名字二分/线性查。

fentry / fexit 走的是 **trampoline** 机制：内核在被追踪函数的入口插一段
跳板代码，BPF 程序编译成 trampoline 的一部分。挂载类型到 trampoline 类型的
映射在 `kernel/bpf/trampoline.c:bpf_attach_type_to_tramp`：

```c
// kernel/bpf/trampoline.c:828-841
static enum bpf_tramp_prog_type bpf_attach_type_to_tramp(struct bpf_prog *prog)
{
	switch (prog->expected_attach_type) {
	case BPF_TRACE_FENTRY:
	case BPF_TRACE_FENTRY_MULTI:
		return BPF_TRAMP_FENTRY;
	case BPF_MODIFY_RETURN:
		return BPF_TRAMP_MODIFY_RETURN;
	case BPF_TRACE_FEXIT:
	case BPF_TRACE_FEXIT_MULTI:
		return BPF_TRAMP_FEXIT;
	case BPF_TRACE_FSESSION:
	case BPF_TRACE_FSESSION_MULTI:
		return BPF_TRAMP_FSESSION;
```

`BPF_MODIFY_RETURN` 尤其有用：它能**改写函数的返回值**，
常用来做「给某个慢调用加超时」的实验。

多挂载（一次 attach 一组函数）的通用框架在 `kernel/bpf/mprog.c:bpf_mprog_link`：

```c
// kernel/bpf/mprog.c:7-28
static int bpf_mprog_link(struct bpf_tuple *tuple,
			  u32 id_or_fd, u32 flags,
			  enum bpf_prog_type type)
{
	struct bpf_link *link = ERR_PTR(-EINVAL);
	bool id = flags & BPF_F_ID;

	if (id)
		link = bpf_link_by_id(id_or_fd);
	else if (id_or_fd)
		link = bpf_link_get_from_fd(id_or_fd);
	if (IS_ERR(link))
		return PTR_ERR(link);
	if (type && link->prog->type != type) {
		bpf_link_put(link);
		return -EINVAL;
	}

	tuple->link = link;
	tuple->prog = link->prog;
	return 0;
}
```

### 11.6.5 bpftool：BPF 世界的瑞士军刀

`bpftool` 的命令表在 `tools/bpf/bpftool/main.c:commands`：

```c
// tools/bpf/bpftool/main.c:80-97
static const struct cmd commands[] = {
	{ "help",	do_help },
	{ "batch",	do_batch },
	{ "prog",	do_prog },
	{ "map",	do_map },
	{ "link",	do_link },
	{ "cgroup",	do_cgroup },
	{ "perf",	do_perf },
	{ "net",	do_net },
	{ "feature",	do_feature },
	{ "btf",	do_btf },
	{ "gen",	do_gen },
	{ "struct_ops",	do_struct_ops },
	{ "iter",	do_iter },
	{ "token",	do_token },
	{ "version",	do_version },
	{ 0 }
};
```

常用子命令：

| 命令 | 干什么 | 典型用法 |
| --- | --- | --- |
| `prog list` | 列出所有已加载的 BPF 程序 | `bpftool prog list` |
| `prog show id N` | 看某个程序的详情 | `bpftool prog show id 42` |
| `prog dump xlated id N` | 看程序的反汇编 | `bpftool prog dump xlated id 42` |
| `prog dump jited id N` | 看 JIT 之后的机器码 | `bpftool prog dump jited id 42` |
| `map list` | 列出所有 map | `bpftool map list` |
| `map show id N` | 看 map 的内容 | `bpftool map show id 5` |
| `map dump` | 导出 map 内容 | `bpftool map dump id 5` |
| `btf dump file vmlinux` | 从 vmlinux 导出 BTF | `bpftool btf dump file vmlinux format c` |
| `btf dump file vmlinux` 看结构体 | `bpftool btf dump file vmlinux format c \| grep task_struct` |
| `link list` | 列出所有 attach | `bpftool link list` |
| `feature list` | 探测内核支持的特性 | `bpftool feature list` |

`prog dump xlated` 的输出格式在这棵树里由
`tools/bpf/bpftool/xlated_dumper.c:dump_xlated_plain` 的 `dump_xlated_plain` 决定：

```c
// tools/bpf/bpftool/xlated_dumper.c:290-301
void dump_xlated_plain(struct dump_data *dd, void *buf, unsigned int len,
		       bool opcodes, bool linum)
{
	const struct bpf_prog_linfo *prog_linfo = dd->prog_linfo;
	const struct bpf_insn_cbs cbs = {
		.cb_print	= print_insn,
		.cb_call	= print_call,
		.cb_imm		= print_imm,
		.private_data	= dd,
	};
	struct bpf_func_info *record;
	struct bpf_insn *insn = buf;
```

而立即数会被渲染成人类可读的形式（`tools/bpf/bpftool/xlated_dumper.c:print_imm`
的 `print_imm`）：

```c
// tools/bpf/bpftool/xlated_dumper.c:181-201
static const char *print_imm(void *private_data,
			     const struct bpf_insn *insn,
			     __u64 full_imm)
{
	struct dump_data *dd = private_data;

	if (insn->src_reg == BPF_PSEUDO_MAP_FD)
		snprintf(dd->scratch_buff, sizeof(dd->scratch_buff),
			 "map[id:%d]", insn->imm);
	else if (insn->src_reg == BPF_PSEUDO_MAP_VALUE)
		snprintf(dd->scratch_buff, sizeof(dd->scratch_buff),
			 "map[id:%d][0]+%d", insn->imm, (insn + 1)->imm);
	else if (insn->src_reg == BPF_PSEUDO_MAP_IDX_VALUE)
		snprintf(dd->scratch_buff, sizeof(dd->scratch_buff),
			 "map[idx:%d]+%d", insn->imm, (insn + 1)->imm);
	else if (insn->src_reg == BPF_PSEUDO_FUNC)
		snprintf(dd->scratch_buff, sizeof(dd->scratch_buff),
			 "subprog[%+d]", insn->imm);
	else
		snprintf(dd->scratch_buff, sizeof(dd->scratch_buff),
			 "0x%llx", (unsigned long long)full_imm);
```

所以老文章里那种 `0: (b7) r1 = 0x0` 加上 `gpa` 之类的输出，在这棵树里
变成了 `map[id:7]` / `subprog[-1]` 这样的形式。

### 11.6.6 BTF：为什么 CO-RE 可行

**BTF（BPF Type Format）** 是内核的类型描述格式：结构体、联合体、枚举、
函数原型、变量，全带类型和成员偏移。

| 概念 | 说明 |
| --- | --- |
| vmlinux BTF | 从 vmlinux 里提取的内核全部类型信息 |
| 模块 BTF | 每个 ko 也有自己的 BTF（`.BTF` section） |
| BTF id | 内核里 BTF 对象的编号，`bpftool btf dump` 按 id 查 |

BTF 的查找入口是 `btf_find_by_name_kind`（`kernel/bpf/btf.c:btf_find_by_name_kind`）：

```c
// kernel/bpf/btf.c:662-675
s32 btf_find_by_name_kind(const struct btf *btf, const char *name, u8 kind)
{
	const struct btf *base_btf = btf_base_btf(btf);
	const struct btf_type *t;
	const char *tname;
	s32 id, total;

	if (base_btf) {
		id = btf_find_by_name_kind(base_btf, name, kind);
		if (id > 0)
			return id;
	}

	total = btf_nr_types(btf);
```

**CO-RE（Compile Once – Run Everywhere）** 靠的就是它：

1. 编译 BPF 程序时，用的是**编译机器上那个内核**的 BTF，把
   「我要读 `task_struct` 的 `pid` 字段」记成一个**重定位记录**
   （`struct bpf_core_relo`）。
2. 程序加载到目标机器时，libbpf 拿到**目标内核**的 BTF，
   重新计算字段偏移，把重定位记录填成目标机器上的实际偏移。
3. 重定位的核心函数是 `bpf_core_calc_relo_insn`
   （`tools/lib/bpf/relo_core.c:bpf_core_calc_relo_insn`）：

```c
// tools/lib/bpf/relo_core.c:1301-1313
int bpf_core_calc_relo_insn(const char *prog_name,
			    const struct bpf_core_relo *relo,
			    int relo_idx,
			    const struct btf *local_btf,
			    struct bpf_core_cand_list *cands,
			    struct bpf_core_spec *specs_scratch,
			    struct bpf_core_relo_res *targ_res)
{
	struct bpf_core_spec *local_spec = &specs_scratch[0];
	struct bpf_core_spec *cand_spec = &specs_scratch[1];
	struct bpf_core_spec *targ_spec = &specs_scratch[2];
	struct bpf_core_relo_res cand_res;
	const struct btf_type *local_type;
```

它做的匹配不是按字段序号，而是按**结构体的形状**：
「本地有一个叫 `task_struct` 的结构体，里面有个 `int` 类型的 `pid` 字段」，
在目标 BTF 里找一个**字段类型和名字都兼容**的结构体。
这样即使目标内核给 `task_struct` 加了字段、调整了布局，同一个 BPF 程序
依然能用。

BTF 的生成靠 pahole，构建脚本在 `scripts/Makefile.btf`：

```make
# scripts/Makefile.btf:1-17
# SPDX-License-Identifier: GPL-2.0

pahole-ver := $(CONFIG_PAHOLE_VERSION)
pahole-flags-y :=

JOBS := $(patsubst -j%,%,$(filter -j%,$(MAKEFLAGS)))

ifeq ($(call test-le, $(pahole-ver), 125),y)

pahole-flags-y                                  	+= --btf_gen_floats -j$(JOBS)

pahole-flags-$(call test-ge, $(pahole-ver), 125)	+= --skip_encoding_btf_inconsistent_proto --btf_gen_optimized

else

# Switch to using --btf_features for v1.26 and later.
pahole-flags-$(call test-ge, $(pahole-ver), 126)  = -j$(JOBS) --btf_features=encode_force,var,float,enum64,decl_tag,type_tag,optimized_func,consistent_func
```

### 11.6.7 bpftrace 在哪

**bpftrace 不在这棵树里** —— 它是一个独立的用户态仓库。但它依赖的
内核基础设施全在 `kernel/bpf/` 和 `kernel/trace/bpf_trace.c` 里：

| bpftrace 的能力 | 依赖的内核设施 |
| --- | --- |
| `kprobe:vfs_read { }` | `BPF_PROG_TYPE_KPROBE` + `bpf_kprobe_multi_link_attach` |
| `tracepoint:sched:sched_switch { }` | `BPF_PROG_TYPE_RAW_TRACEPOINT` + `bpf_get_raw_tracepoint` |
| `kretprobe:... { }` | `BPF_PROG_TYPE_KPROBE`（返回地址 trampoline） |
| `uprobe:/bin/bash:read { }` | `bpf_uprobe_multi_link_attach`（`kernel/trace/bpf_trace.c:bpf_uprobe_multi_link_attach`） |
| `profile:hz:99 { }` | perf event + `BPF_PROG_TYPE_PERF_EVENT` |
| `interval:s:1 { }` | perf event 的定时采样 |
| `software:faults:1 { }` | 软件 perf event |
| `BEGIN { }` / `END { }` | 程序加载/卸载时的特殊事件 |
| `printf(...)` | `bpf_trace_printk` helper |
| `hist(us)` / `lhist` / `stack()` | map + `bpf_get_stackid` helper |
| `count()` / `sum()` | map 聚合 |

所以 bpftrace 的用法可以放心讲，但**引用要落在内核侧的代码上**。

bpftrace 常用语法速查（这些是 bpftrace 自己的语言，不是内核代码）：

```bash
# 1) 每个进程的 vfs_read 次数
bpftrace -e 'kprobe:vfs_read { @[comm] = count(); }'

# 2) 慢在哪：统计 vfs_read 的耗时分布
bpftrace -e 'kprobe:vfs_read { @t = nsecs; } kretprobe:vfs_read { @us = hist((nsecs - @t) / 1000); }'

# 3) 谁在做 IO
bpftrace -e 'tracepoint:block:block_rq_issue { @[comm] = count(); }'

# 4) 上下文切换
bpftrace -e 'tracepoint:sched:sched_switch { @[comm] = count(); }'

# 5) 每个 PID 的 CPU 时间
bpftrace -e 'profile:hz:99 /pid == 1234/ { @[ustack] = count(); }'

# 6) 内核里耗时最长的函数（on-CPU 火焰图）
bpftrace -e 'profile:hz:99 /@/ { @[ustack(20)] = count(); }'

# 7) 找 D 状态进程
bpftrace -e 'kprobe:io_schedule { @[comm] = count(); }'
```

## 11.7 /proc、/sys、debugfs、sysfs：最朴素但最常用的三层

### 11.7.1 /proc：伪文件系统

`/proc` 是内核状态的一个**文本化视图**。它不是磁盘上的真文件，
每次 `read()` 都由内核现场生成。

| 文件 | 内容 | 用途 |
| --- | --- | --- |
| `/proc/stat` | CPU 时间按用户态/内核态/空闲/iowait 分类 | 看 CPU 分布 |
| `/proc/vmstat` | 虚拟内存统计（缺页、回收、脏页） | 看内存行为 |
| `/proc/meminfo` | 内存概览 | 快速看内存 |
| `/proc/interrupts` | 每个中断的触发次数 | 找中断风暴 |
| `/proc/softirqs` | 每个软中断的触发次数 | 找软中断热点 |
| `/proc/cmdline` | 内核命令行 | 确认启动参数 |
| `/proc/kallsyms` | 所有内核符号和地址 | 地址转符号 |
| `/proc/kcore` | 物理内存视图（受 kptr_restrict 保护） | 调试 |
| `/proc/vmcore` | 崩溃转储 | 给 crash 用 |
| `/proc/PID/stack` | 该进程的内核栈 | 看进程卡在哪 |
| `/proc/PID/wchan` | 该进程在内核里睡眠的函数名 | 最快的 D 状态诊断 |
| `/proc/PID/status` | 进程状态、上下文切换次数 | 综合信息 |
| `/proc/PID/smaps_rollup` | 内存占用细分 | 内存分析 |
| `/proc/sysrq-trigger` | 写字符触发内核动作 | 现场取证 |
| `/proc/self/` | 当前进程视角 | 脚本里很好用 |

`/proc/vmstat` 在这棵树里注册在 `mm/vmstat.c:init_mm_internals`：

```c
// mm/vmstat.c:2317-2321
	proc_create_seq("buddyinfo", 0444, NULL, &fragmentation_op);
	proc_create_seq("pagetypeinfo", 0400, NULL, &pagetypeinfo_op);
	proc_create_seq("vmstat", 0444, NULL, &vmstat_op);
	proc_create_seq("zoneinfo", 0444, NULL, &zoneinfo_op);
	register_sysctl_init("vm", vmstat_table);
```

（老文章里说 `/proc/vmstat` 在 `fs/proc/stat.c` —— 这棵树里已经搬到 `mm/` 下了。）

`/proc/softirqs` 在 `fs/proc/softirqs.c:proc_softirqs_init`：

```c
// fs/proc/softirqs.c:29-36
static int __init proc_softirqs_init(void)
{
	struct proc_dir_entry *pde;

	pde = proc_create_single("softirqs", 0, NULL, show_softirqs);
	pde_make_permanent(pde);
	return 0;
}
```

`/proc/interrupts` 在 `fs/proc/interrupts.c:proc_interrupts_init`：

```c
// fs/proc/interrupts.c:37-42
static int __init proc_interrupts_init(void)
{
	proc_create_seq("interrupts", 0, NULL, &int_seq_ops);
	return 0;
}
fs_initcall(proc_interrupts_init);
```

（这棵树里 `kernel/irq/proc.c:irq_proc_init` 还注册了另一份带约束的私有 `interrupts`。）

`/proc/kallsyms` 在 `kernel/kallsyms.c:kallsyms_proc_ops`：

```c
// kernel/kallsyms.c:925-937
static const struct proc_ops kallsyms_proc_ops = {
	.proc_open	= kallsyms_open,
	.proc_read	= seq_read,
	.proc_lseek	= seq_lseek,
	.proc_release	= seq_release_private,
};

static int __init kallsyms_init(void)
{
	proc_create("kallsyms", 0444, NULL, &kallsyms_proc_ops);
	return 0;
}
device_initcall(kallsyms_init);
```

`/proc/sysrq-trigger` 在 `drivers/tty/sysrq.c:sysrq_init_procfs`：

```c
// drivers/tty/sysrq.c:1232-1237
static void sysrq_init_procfs(void)
{
	if (!proc_create("sysrq-trigger", S_IWUSR, NULL,
			 &sysrq_trigger_proc_ops))
		pr_err("Failed to register proc interface\n");
}
```

### 11.7.2 sysfs：设备模型

sysfs 的核心模型是**「一个 kobject 一个目录」**。`struct kobject`
（`include/linux/kobject.h:kobject`）：

```c
// include/linux/kobject.h:64-82
struct kobject {
	const char		*name;
	struct list_head	entry;
	struct kobject		*parent;
	struct kset		*kset;
	const struct kobj_type	*ktype;
	struct kernfs_node	*sd; /* sysfs directory entry */
	struct kref		kref;

	unsigned int state_initialized:1;
	unsigned int state_in_sysfs:1;
	unsigned int state_add_uevent_sent:1;
	unsigned int state_remove_uevent_sent:1;
	unsigned int uevent_suppress:1;

#ifdef CONFIG_DEBUG_KOBJECT_RELEASE
	struct delayed_work	release;
#endif
};
```

建目录的逻辑在 `lib/kobject.c:create_dir`：

```c
// lib/kobject.c:67-83
static int create_dir(struct kobject *kobj)
{
	const struct kobj_type *ktype = get_ktype(kobj);
	const struct kobj_ns_type_operations *ops;
	int error;

	error = sysfs_create_dir_ns(kobj, kobject_namespace(kobj));
	if (error)
		return error;

	if (ktype) {
		error = sysfs_create_groups(kobj, ktype->default_groups);
		if (error) {
			sysfs_remove_dir(kobj);
			return error;
		}
	}
```

`kobj_type` 里的 `default_groups` 就是这个目录下会自动出现的一组属性文件
（`show` / `store` 回调）。所以「一个设备在 sysfs 里长什么样」，
完全由它的驱动用 `DEVICE_ATTR` / `ATTRIBUTE_GROUPS` 声明决定。

| sysfs 路径 | 内容 |
| --- | --- |
| `/sys/devices/` | 按总线/类别组织的设备树 |
| `/sys/class/net/eth0/` | 网卡的属性（ifindex、MTU、队列数） |
| `/sys/class/block/nvme0n1/` | 块设备的 queue 调参接口 |
| `/sys/devices/system/cpu/cpu0/cpufreq/` | CPU 调频 |
| `/sys/kernel/mm/` | 内存子系统（transparent hugepage 等） |
| `/sys/module/<name>/parameters/` | 模块参数的**运行时**改写 |

`/sys/module/*/parameters/` 是最实用的一个：改写模块参数不用重载模块。

### 11.7.3 debugfs：内部状态

debugfs 是**专门给内核开发者看的**文件系统，没有稳定性承诺，
每个子系统的内容完全不同。这棵树里 debugfs 的文件创建入口是
`fs/debugfs/inode.c:debugfs_create_file_full`：

```c
// fs/debugfs/inode.c:458-466
struct dentry *debugfs_create_file_full(const char *name, umode_t mode,
					struct dentry *parent, void *data,
					const void *aux,
					const struct file_operations *fops)
{
	return __debugfs_create_file(name, mode, parent, data, aux,
				&debugfs_full_proxy_file_operations,
				fops);
}
```

常见的 debugfs 目录：

| 路径 | 内容 |
| --- | --- |
| `/sys/kernel/debug/block/` | 块层的队列、tag、调度器状态 |
| `/sys/kernel/debug/tracing/` | tracefs（现代内核把 tracefs 挂这里） |
| `/sys/kernel/debug/sched/` | 调度器内部状态 |
| `/sys/kernel/debug/dri/` | DRM/显卡状态 |
| `/sys/kernel/debug/devices/` | 设备注册表 |
| `/sys/kernel/debug/gpio` | GPIO 状态 |
| `/sys/kernel/debug/regmap/` | regmap 寄存器访问 |
| `/sys/kernel/debug/efi/` | EFI 相关 |

### 11.7.4 哪些接口在生产上是安全的

这张表是本章最实用的部分：

| 接口 | 生产安全？ | 理由 |
| --- | --- | --- |
| `/proc/PID/status`、`/proc/stat` | 安全 | 数据量固定，读取便宜 |
| `/proc/PID/stack`、`wchan` | 安全 | 只在异常状态下才需要看 |
| `/proc/vmstat` | 安全 | 计数器，读取是 O(1) 级别的 |
| `/proc/interrupts`、`softirqs` | 安全 | 计数器 |
| `/proc/kallsyms` | 安全（内容受限） | 读的是符号表，不是内存 |
| `/sys/**` 的普通属性 | 安全 | 属性文件读的都是常量 |
| `/sys/module/*/parameters/*` | **谨慎** | 写进去会立刻改变内核行为 |
| `/proc/sys/kernel/*` | **谨慎** | 同上，且部分参数能触发危险操作 |
| `/proc/PID/smaps` | 谨慎 | 遍历所有 VMA，进程很大时开销可观 |
| `/proc/PID/pagemap` | **危险** | 每页一条记录，进程大就是灾难 |
| `/proc/kcore` | **危险** | 直接映射物理内存，读它会打爆内存带宽 |
| `/sys/kernel/debug/tracing/` 全开 | **危险** | 见 11.3.5 |
| `/proc/kpagecount`、`/proc/pagetypeinfo` | 谨慎 | 页级遍历，大内存机器上很慢 |

`/proc/kcore` 尤其要注意：它的「文件大小」就是物理内存大小，
一次 `cat` 就能把整个内存读一遍。生产上必须保证 `kptr_restrict` 和
`kcore` 的权限是收紧的。

`kptr_restrict` 的定义在 `kernel/printk/sysctl.c:printk_sysctls`：

```c
// kernel/printk/sysctl.c:69-77
	{
		.procname	= "kptr_restrict",
		.data		= &kptr_restrict,
		.maxlen		= sizeof(int),
		.mode		= 0644,
		.proc_handler	= proc_dointvec_minmax_sysadmin,
		.extra1		= SYSCTL_ZERO,
		.extra2		= SYSCTL_TWO,
	},
```

文档在 `Documentation/admin-guide/sysctl/kernel.rst:sys_info`：

```text
kptr_restrict
=============

This toggle indicates whether restrictions are placed on
exposing kernel addresses via ``/proc`` and other interfaces.

When ``kptr_restrict`` is set to 0 (the default) the address is hashed
before printing.
(This is the equivalent to %p.)

When ``kptr_restrict`` is set to 1, kernel pointers printed using the
%pK format specifier will be replaced with 0s unless the user has
``CAP_SYSLOG`` and effective user and group ids are equal to the real
ids.
```

三档的取舍：

| 值 | 行为 | 什么时候用 |
| --- | --- | --- |
| 0 | 地址被哈希（打乱但稳定） | 默认值；同一次启动内哈希不变，perf report 还能用 |
| 1 | 非 `CAP_SYSLOG` 用户看到 0 | 需要普通用户能看到自己进程的栈 |
| 2 | 所有人都看到 0 | 严格安全；但 `perf report` 会全是 `[unknown]` |

**注意**：值 0 不是「不限制」而是「哈希」—— 哈希在一次启动内是稳定的，
所以 `perf report` 依然能工作。老文章里说「kptr_restrict=0 表示不限制」
是不准确的。

## 11.8 crash：内核崩溃后的离线分析

### 11.8.1 crash 是什么

`crash` 是 Red Hat 的命令行工具，读三样东西：

| 输入 | 内容 | 从哪来 |
| --- | --- | --- |
| `vmcore` | 崩溃瞬间的物理内存转储 | kdump 抓的，或 `/proc/vmcore` |
| `vmlinux` | 内核 ELF（要有调试信息） | `/boot/vmlinux-<版本>` 或自己编的 |
| debuginfo | 单独的调试符号包 | `vmlinux` 里没有时的补充 |

`crash` 的工作方式：**用 gdb 作为后端**，但把 gdb 的交互包装成了
自己的命令集（`bt`、`ps`、`kmem`、`list`、`set`……）。
它靠 vmlinux 里的 DWARF 调试信息知道每个变量在 vmcore 里的位置。

> **注意**：这棵树里**没有** crash 工具的源码目录。内核侧只有
> **崩溃转储的产生机制**（`kernel/crash_core.c`），crash 工具本身是
> 独立项目。所以本章只引用内核侧的行号，crash 的命令用法按工具行为描述。

### 11.8.2 内核侧：崩溃时到底发生了什么

panic 路径的关键函数是 `panic_trigger_all_cpu_backtrace`
（`kernel/panic.c:panic_trigger_all_cpu_backtrace`）：

```c
// kernel/panic.c:541-552
static void panic_trigger_all_cpu_backtrace(void)
{
	/* Temporary allow non-panic CPUs to write their backtraces. */
	panic_triggering_all_cpu_backtrace = true;

	if (panic_this_cpu_backtrace_printed)
		trigger_allbutcpu_cpu_backtrace(raw_smp_processor_id());
	else
		trigger_all_cpu_backtrace();

	panic_triggering_all_cpu_backtrace = false;
}
```

内核会把每个 CPU 的寄存器状态和栈保存下来。这个数据最终变成
**ELF core notes**，保存逻辑在 `crash_save_cpu`（`kernel/crash_core.c:crash_save_cpu`）：

```c
// kernel/crash_core.c:529-545
void crash_save_cpu(struct pt_regs *regs, int cpu)
{
	struct elf_prstatus prstatus;
	u32 *buf;

	if ((cpu < 0) || (cpu >= nr_cpu_ids))
		return;

	/* Using ELF notes here is opportunistic.
	 * I need a well defined structure format
	 * for the data I pass, and I need tags
	 * on the data to indicate what information I have
	 * squirrelled away.  ELF notes happen to provide
	 * all of that, so there is no need to invent something new.
	 */
	buf = (u32 *)per_cpu_ptr(crash_notes, cpu);
	if (!buf)
```

内核同时提供一个「不重启、直接读 vmcore」的接口：
`/proc/vmcore`（`fs/proc/vmcore.c:vmcore_init`）：

```c
// fs/proc/vmcore.c:1757-1762
	proc_vmcore = proc_create("vmcore", S_IRUSR, NULL, &vmcore_proc_ops);
	if (proc_vmcore)
		proc_vmcore->size = vmcore_size;
	return 0;
}
fs_initcall(vmcore_init);
```

它的权限是 `S_IRUSR`（只有 root 可读），且 `proc_vmcore->size` 会被设成
**物理内存大小**。用 `dd` 把它读出来就是 vmcore 文件：

```bash
dd if=/proc/vmcore of=/var/crash/vmcore bs=1M
```

这需要 `CONFIG_PROC_VMCORE` 和 `CONFIG_CRASH_DUMP`，而且**只有在
panic 之后**（通过 `crashkernel` 参数预留的备用内核或 `kexec` 路径）。

### 11.8.3 crash 的命令行

```bash
crash /boot/vmlinux-6.1.0 /var/crash/vmcore
```

进去之后是 crash 自己的命令集：

| 命令 | 干什么 | 例子 |
| --- | --- | --- |
| `bt` | 打印当前线程的调用栈 | `bt` |
| `bt -a` | 所有 CPU 的栈 | `bt -a` |
| `bt <pid>` | 某个进程的栈 | `bt 1234` |
| `log` | 打印内核环形缓冲区（dmesg） | `log` |
| `dmesg` | 同上（别名） | `dmesg` |
| `ps` | 列出所有进程 | `ps` |
| `ps -m` | 包含内核线程 | `ps -m` |
| `ps -u` | 用户线程 | `ps -u` |
| `task` | 切换当前上下文到某个 pid | `task 1234` |
| `kmem` | 内存分配器的 slab 视图 | `kmem` |
| `kmem -s` | 按 slab cache 分组 | `kmem -s` |
| `list` | 遍历一个链表 | `list -H init_task.tasks -s pid,comm` |
| `tree` | 遍历树结构 | `tree -t init_task.tasks` |
| `set` | 修改变量 | `set init_task = 0` |
| `eval` | 求值任意 C 表达式 | `eval ((struct task_struct *)0xffff8800)->pid` |
| `sym` | 地址转符号 | `sym 0xffffffff81234567` |
| `rd` | 读内存 | `rd -a ffff880000000000 64` |
| `wr` | 写内存（**危险**） | `wr -a ffff880000000000 1 8` |
| `mount` | 挂载文件系统 | `mount` |
| `mod` | 列出加载的模块 | `mod -s` |
| `trace` | 追踪某个函数的调用路径 | `trace vfs_read` |
| `echo` | 打印全局变量 | `echo jiffies` |
| `extend` | 加载额外的调试信息 | `extend /usr/lib/debug/...` |
| `man` | 查看命令帮助 | `man list` |

**`list` 和 `eval` 是 crash 的杀手锏**：

```text
crash> list -H init_task.tasks -s pid,comm
PID    COMM
1      systemd
2      kthreadd
...

crash> eval ((struct task_struct *)0xffff88003d840000)->pid
4200

crash> eval *((struct task_struct *)0xffff88003d840000)->comm
"myapp"

crash> list -H mm->mmap->vm_next -s vm_end,vm_start
```

`eval` 能直接写 C 表达式，是因为 crash 拿着 vmlinux 的完整类型信息，
能按 DWARF 把 `->` 和 `[]` 翻译成实际的内存偏移。
**这等于在内核里跑 gdb，但是断在崩溃之后。**

几个实用的组合：

```text
crash> bt -a                  # 所有 CPU 的栈，看死锁
crash> ps -m                  # 所有线程状态
crash> task -R 2>&1 | grep D  # 找 D 状态的进程
crash> kmem -s | grep -i kmalloc  # slab 分布
crash> trace schedule          # 追踪某个函数
```

### 11.8.4 怎么把 vmlinux 带出调试符号

`crash` 需要的是**带调试信息的 vmlinux**，不是发行版 kernel 镜像。
两种获取方式：

**方式一：装 debuginfo 包**（发行版常见）

```bash
# RHEL / CentOS / Fedora
dnf install kernel-debuginfo
ls /usr/lib/debug/boot/vmlinux-$(uname -r)

# Debian / Ubuntu
apt install linux-image-$(uname -r)-dbg
ls /usr/lib/debug/boot/vmlinux-$(uname -r)

# Arch
pacman -S linux
```

**方式二：自己编一个**（最准，但要保证配置和正在跑的 kernel 一致）

编译选项在 `scripts/Makefile.debug` 里：

```make
# scripts/Makefile.debug:1-24
DEBUG_CFLAGS	:=
DEBUG_RUSTFLAGS	:=

debug-flags-y	:= -g

ifdef CONFIG_DEBUG_INFO_SPLIT
DEBUG_CFLAGS	+= -gsplit-dwarf
endif

debug-flags-$(CONFIG_DEBUG_INFO_DWARF4)	+= -gdwarf-4
debug-flags-$(CONFIG_DEBUG_INFO_DWARF5)	+= -gdwarf-5
ifeq ($(CONFIG_CC_IS_CLANG)$(CONFIG_AS_IS_GNU),yy)
# Clang does not pass -g or -gdwarf-* option down to GAS.
# Add -Wa, prefix to explicitly specify the flags.
KBUILD_AFLAGS	+= $(addprefix -Wa$(comma), $(debug-flags-y))
endif
DEBUG_CFLAGS	+= $(debug-flags-y)
KBUILD_AFLAGS	+= $(debug-flags-y)

ifdef CONFIG_DEBUG_INFO_DWARF4
DEBUG_RUSTFLAGS	+= -Zdwarf-version=4
else ifdef CONFIG_DEBUG_INFO_DWARF5
DEBUG_RUSTFLAGS	+= -Zdwarf-version=5
endif
```

要点：

| 选项 | 作用 | 代价 |
| --- | --- | --- |
| `CONFIG_DEBUG_INFO=y` | 基础调试信息 | vmlinux 变大 |
| `CONFIG_DEBUG_INFO_DWARF4` / `DWARF5` | DWARF 版本 | DWARF5 表达力更强 |
| `CONFIG_DEBUG_INFO_SPLIT` | 拆成 `.dwo` 文件 | vmlinux 变小，但 crash 需要同时加载 |
| `CONFIG_DEBUG_INFO_REDUCED` | 只保留基础类型信息 | vmlinux 小很多，但 `eval` 会缺字段 |
| `CONFIG_DEBUG_INFO_COMPRESSED_ZLIB` / `ZSTD` | 压缩调试段 | 需要内核和工具都支持解压 |
| `CONFIG_DEBUG_INFO_BTF` | 同时生成 BTF | 供 eBPF CO-RE 用 |

**注意 `CONFIG_DEBUG_INFO_REDUCED`**：开了它，crash 还能用，
但很多结构体的成员会被裁掉，`eval` 会报「unknown」。

另外，vmlinux 必须和正在运行的 kernel **同一份编译**。
`uname -v` 里的 `#1 SMP ...` 那串构建标识要和 vmlinux 对得上。

### 11.8.5 kdump 与 crashkernel

要拿到 vmcore，需要在启动时预留一块内存给备用内核（kdump）。
参数写在 `Documentation/admin-guide/kdump/kdump.rst:Debugger`：

```text
crashkernel syntax
===========================
1) crashkernel=size@offset

   Here 'size' specifies how much memory to reserve for the dump-capture kernel
   and 'offset' specifies the beginning of this reserved memory. For example,
   "crashkernel=64M@16M" tells the system kernel to reserve 64 MB of memory
   starting at physical address 0x01000000 (16MB) for the dump-capture kernel.

   The crashkernel region can be automatically placed by the system
   kernel at run time. This is done by specifying the base address as 0,
   or omitting it all together::

         crashkernel=256M@0

   or::

         crashkernel=256M
```

常用写法：

| 参数 | 含义 |
| --- | --- |
| `crashkernel=256M` | 预留 256MB，位置自动 |
| `crashkernel=256M@16G` | 在 16GB 处预留 256MB |
| `crashkernel=256M,high` | 尽量放在高端内存 |
| `crashkernel=256M,low` | 强制放在低端 |
| `crashkernel=256M@16G,separate` | 单独区域（`kdump` 新版默认行为） |
| `crashkernel=0` | 取消预留 |

典型流程：

```bash
# 1. 开机参数里加上
#    crashkernel=512M rhgb quiet

# 2. 系统 panic 后，备用内核启动
#    vmcore 被写到 /var/crash/

# 3. 事后分析
crash /usr/lib/debug/boot/vmlinux-$(uname -r) /var/crash/vmcore
```

### 11.8.6 取证时要不要放开 kptr_restrict / kcore

这是运维和安全之间最经典的取舍。

| 接口 | 放开的收益 | 放开的风险 |
| --- | --- | --- |
| `kptr_restrict=0` | `perf report` / `crash` 能直接显示地址和符号 | 地址哈希后仍可跨进程推断结构 |
| `kptr_restrict=1` | root 和 `CAP_SYSLOG` 能看到真实地址 | 中等 |
| `kptr_restrict=2` | 谁都看不到真实地址 | `perf report` 变成 `[unknown]` |
| `/proc/kcore` 可读 | 可以用 gdb 直接读内核内存、恢复现场 | **等于把整个物理内存暴露给读的人** |

**实用建议**：

1. **不要在生产上长期把 `kptr_restrict` 设成 2**。设成 0（哈希）就够 ——
   哈希在一次启动内稳定，perf 和 crash 都能工作。
2. **`/proc/kcore` 保持只有 root 可读**，而且**永远不要 `cat` 它**。
   要用就 `dd` 指定范围，或者用 `gdb` 的 `target remote` 精确读。
3. **需要真实地址时临时放开**：改完记得改回去。
4. `dmesg_restrict` 也值得设成 1（默认就是 1），
   免得普通用户 `dmesg` 看到内核里的敏感信息。

| 场景 | 建议的 `kptr_restrict` |
| --- | --- |
| 通用生产 | 0（默认，哈希） |
| 需要 `perf report` 显示内核符号 | 0 就够 |
| 需要 `crash` 里 `sym` 显示真实地址 | 0（哈希过的地址在 crash 里也能对上符号） |
| 多租户 / 强隔离 | 1，配合 `dmesg_restrict=1` |
| 极高安全要求 | 2，但要接受 perf report 失效 |

## 11.9 组合拳：几个真实排障场景

下面六个场景，每个都按「症状 → 依次用哪几层手段 → 期望看到什么 → 结论」
展开。**顺序很重要** —— 从最便宜的开始。

### 11.9.1 场景一：load 高但 CPU 全闲

| 步骤 | 手段 | 命令 | 期望看到什么 | 怎么读 |
| --- | --- | --- | --- | --- |
| 1 | `/proc/stat` | `vmstat 1 5` | `r` 高、`us`/`sy` 低 | load 统计的是**可运行 + 不可中断**任务数 |
| 2 | `/proc/PID/status` | `ps -eo pid,stat,wchan:30,comm \| awk '$2 ~ /D/'` | 一堆 `D` 状态 | D = 不可中断睡眠，通常是 IO |
| 3 | `/proc/PID/wchan` | `cat /proc/1234/wchan` | `blkdev_get_by_dev` / `wait_on_page` | 直接告诉你卡在哪个内核函数 |
| 4 | `/proc/PID/stack` | `cat /proc/1234/stack` | 完整内核调用栈 | 需要 root |
| 5 | `/proc/vmstat` | `grep -E 'pgmajfault\|pswpin\|pswpout' /proc/vmstat` | 换页在涨 | 内存不足导致的 IO |
| 6 | tracepoint | `echo 1 > /sys/kernel/debug/tracing/events/block/block_rq_issue/enable` | 每秒几千条 | 确认是块层排队还是别的 |

**结论口径**：
「load 高但 CPU 闲」几乎总是 **D 状态任务堆积**，根因在 IO 或者
不可中断的等待（NFS 挂起、块设备超时）。`/proc/PID/wchan` 一条命令
就能定位到具体函数。

### 11.9.2 场景二：磁盘 IO 慢，iowait 高

| 步骤 | 手段 | 命令 | 期望看到什么 | 怎么读 |
| --- | --- | --- | --- | --- |
| 1 | `/proc/stat` | `vmstat 1 5` | `wa` 显著 | iowait 占比 |
| 2 | `/proc/diskstats` | `cat /proc/diskstats` | 各设备的读写时间与队列深度 | 第 4 列是「设备上花的时间」（ms） |
| 3 | sysfs | `cat /sys/block/nvme0n1/queue/stat` | `read_ios`、`read_merges` | 合并/拆分比 |
| 4 | tracepoint | `block:block_rq_issue` + `block:block_rq_complete` | 每请求的排队时长 | 两个时间戳相减 |
| 5 | perf | `perf record -e block:block_rq_issue -a -- sleep 10` | 哪个进程在发 IO | 采样带 comm |
| 6 | eBPF | `bpftrace -e 'tracepoint:block:block_rq_issue { @[comm] = count(); }'` | 按进程名统计 IO 发起次数 | 定位是哪个应用 |

**结论口径**：
如果 `block_rq_issue` 到 `block_rq_complete` 的间隔长 → **设备慢**；
如果间隔短但请求发出得少而 `iowait` 高 → **队列积压**（IO 并发不够）。
如果耗时主要在 `submit_bio` 之前 → **文件系统/页缓存**层的问题。

### 11.9.3 场景三：进程卡在 D 状态

| 步骤 | 手段 | 命令 | 期望看到什么 | 怎么读 |
| --- | --- | --- | --- | --- |
| 1 | `/proc` | `cat /proc/PID/wchan` | 函数名 | 一行出答案 |
| 2 | `/proc` | `cat /proc/PID/stack` | 完整栈 | root 权限 |
| 3 | `/proc/PID/status` | `grep -E 'State\|voluntary' /proc/PID/status` | `State: D (disk sleep)` | 以及上下文切换次数 |
| 4 | `/proc/PID/io` | `cat /proc/PID/io` | `read_bytes` / `write_bytes` | 真实磁盘 IO 量 |
| 5 | tracepoint | `sched:sched_switch` 过滤这个 pid | 它的 prev_state | D 状态在 tracepoint 里能看到 |
| 6 | eBPF | `bpftrace -e 'kprobe:blkdev_get_by_dev { @[comm]=count(); }'` | 卡在设备获取 | 说明设备被独占 |

**几个常见的 `wchan` 值**：

| wchan | 含义 |
| --- | --- |
| `wait_on_page` / `wait_on_page_bit` | 等页缓存回写完成 |
| `blkdev_get_by_dev` | 打开块设备时被阻塞（设备独占/udev 竞争） |
| `do_wait_intr_irq` | 等中断 |
| `rwsem_down_read` / `rwsem_down_write` | 等 rwsem（很可能是设备热插拔） |
| `inode_lock` / `sb_start_write` | 等文件系统写锁 |
| `nfs_wait_bit_killable` | NFS 挂起（网络问题伪装成 IO 问题） |

**结论口径**：
`wchan` 是 D 状态诊断的**第一现场**。它如果是 `nfs_*`，
那根本不是磁盘慢，是网络慢。

### 11.9.4 场景四：软中断吃满 CPU

| 步骤 | 手段 | 命令 | 期望看到什么 | 怎么读 |
| --- | --- | --- | --- | --- |
| 1 | `/proc/softirqs` | `vmstat 1 5` + `watch -n1 cat /proc/softirqs` | 哪个 `TIMER`/`NET_RX` 在涨 | 每列一个 CPU |
| 2 | `/proc/stat` | `grep '^cpu' /proc/stat` | `si` 字段高 | 第 8 列是 softirq 时间 |
| 3 | `/proc/interrupts` | `cat /proc/interrupts` | 对应硬件中断次数 | 和 softirqs 对照 |
| 4 | tracepoint | `irq:irq_handler_entry` / `exit` | 中断处理时长 | entry/exit 时间戳相减 |
| 5 | eBPF | `bpftrace -e 'tracepoint:irq:irq_handler_exit { @[kstack]=count(); }'` | 哪个函数在跑 | 直接给出热点函数 |
| 6 | perf | `perf top -e irq:*` | 中断里的热点 | |

**结论口径**：
`NET_RX` 高 → 网卡收包软中断打满，典型解法是开 RSS/RPS 调优或者
增大 `net.core.netdev_budget`。`TIMER` 高 → 时钟太多，考虑
`NO_HZ` / `tickless`。

### 11.9.5 场景五：内存持续增长

| 步骤 | 手段 | 命令 | 期望看到什么 | 怎么读 |
| --- | --- | --- | --- | --- |
| 1 | `/proc/meminfo` | `watch -n1 cat /proc/meminfo` | 哪个池子在涨 | `Cached` 涨可能是页缓存（可回收，不是泄漏） |
| 2 | `/proc/vmstat` | `watch -n1 grep -E 'pgmajfault\|pgscan\|pgsteal' /proc/vmstat` | 回收是否跟得上 | `pgscan` 高而 `pgsteal` 低 = 回收效率差 |
| 3 | slab | `slabtop -o` | 哪个 slab cache 吃内存 | 涨得最快的是嫌疑犯 |
| 4 | per-cgroup | `cat /sys/fs/cgroup/memory.stat` | 哪个 cgroup | `anon` 高 = 用户态匿名页 |
| 5 | per-process | `pmap -x PID \| sort -k3 -n \| tail` | 哪个进程 | 看 `RSS` 和 `dirty` |
| 6 | eBPF | `bpftrace -e 'kprobe:kmem_cache_alloc { @[kstack]=count(); }'` | 谁在分配 | 直接抓到分配栈 |

**结论口径**：
内存增长要分三类：
**页缓存**（`Cached` 涨、`free` 低但 `MemAvailable` 高）—— 不是问题；
**slab**（`Slab` 涨）—— 找 `slabtop` 的第一名；
**匿名页**（`AnonPages` 涨）—— 找进程或 cgroup。

### 11.9.6 场景六：某个函数偶发变慢

| 步骤 | 手段 | 命令 | 期望看到什么 | 怎么读 |
| --- | --- | --- | --- | --- |
| 1 | perf | `perf record -F 999 -g -- sleep 60` | 热点分布 | 采样点落在哪 |
| 2 | perf | `perf report --stdio --sort symbol` | 哪个符号 | 百分比 |
| 3 | ftrace | `function_graph` + `set_graph_function` | 函数内部的时间分布 | 哪一段慢 |
| 4 | tracepoint | `sched:sched_switch` 看 prev_state | 是否在等 IO / 被抢占 | `prev_state` 字段 |
| 5 | perf | `perf record -e sched:sched_switch -c 1000 -- sleep 60` | 抢占分布 | 带 `sched:sched_switch` 记录 |
| 6 | eBPF | `bpftrace -e 'kprobe:f { @[nsecs]=hist(); }'` | 延迟分布 | 直方图 |
| 7 | eBPF | `bpftrace -e 'kprobe:f { @start[tid]=nsecs; } kretprobe:f /@start[tid]/ { @lat=hist((nsecs-@start[tid])/1000); }'` | 按线程的延迟分布 | 能看出是不是某个线程拖慢的 |

**结论口径**：
「偶发变慢」通常不是函数本身慢，而是
**在某些上下文里慢**（持有锁、被抢占、等 IO、CPU 频率低）。
`function_graph` + `sched_switch` 的 `prev_state` 一起看，
基本能区分「函数自己算得慢」和「函数在等」。

## 11.10 动手

### 11.10.1 命令清单

每条都写清：在什么场景下用、看什么输出、输出里的关键字段是什么意思。

#### A 组：日常巡检（零风险）

```bash
# 1) CPU 时间分布：us 用户态 / sy 内核态 / ni / si 软中断 / wa iowait
#    场景：怀疑 CPU 被内核态代码吃掉
#    关键字段：第 3 列 us、第 4 列 sy、第 7 列 si、第 8 列 wa
vmstat 1 5
```

```bash
# 2) 进程状态快照：哪些在 D、哪些在 R
#    场景：load 高但 CPU 闲
#    关键字段：STAT 列，D=不可中断睡眠，R=运行中，S=可中断睡眠
ps -eo pid,ppid,stat,ni,pri,rss,wchan:24,comm | sort -k3 | head -40
```

```bash
# 3) 找 D 状态进程并看它卡在哪
#    场景：进程卡住
#    关键字段：wchan 是内核函数名，直接告诉你卡在哪一步
for p in /proc/[0-9]*; do
  s=$(awk '/^State:/{print $2}' "$p/status" 2>/dev/null)
  [ "$s" = "D" ] && echo "$p $(cat "$p/wchan" 2>/dev/null)"
done
```

```bash
# 4) 内存三大池
#    场景：内存涨
#    关键字段：MemAvailable（真正可用）、Cached（页缓存，可回收）、
#              AnonPages（匿名页）、Slab（内核对象）
grep -E 'MemTotal|MemAvailable|Cached|AnonPages|Slab|Dirty|Writeback' /proc/meminfo
```

```bash
# 5) 缺页与回收
#    场景：内存吃紧
#    关键字段：pgmajfault=主缺页（真慢），pgscan/pgsteal=回收扫描量/回收量
grep -E 'pgmajfault|pgscan|pgsteal|pswpin|pswpout' /proc/vmstat
```

```bash
# 6) 中断分布：哪块网卡/设备在疯狂中断
#    场景：怀疑中断风暴
#    关键字段：每行一个 IRQ，第一列是设备名，数字是累计次数
cat /proc/interrupts | head -20
```

```bash
# 7) 软中断分布：NET_RX / TIMER 谁在涨
#    场景：CPU 满但用户态不忙
#    关键字段：行首是软中断名，TIMER/NET_RX/SCHED 是三大嫌疑
cat /proc/softirqs
```

```bash
# 8) 内核命令行动机
#    场景：确认内核参数（kdump 是否开了、isolcpus 用了没）
#    关键字段：直接就是 /proc/cmdline 的内容
cat /proc/cmdline
```

```bash
# 9) 内核符号表：把地址翻译成函数名
#    场景：手上有裸地址
#    关键字段：第三列是模块名（[ 内核 ] 表示 vmlinux 本身）
grep -i ' vfs_read$' /proc/kallsyms
```

#### B 组：ftrace / tracefs

```bash
# 10) 列出所有可用的 tracer
#     场景：先看内核编译进了哪些能力
#     关键字段：function / function_graph / nop / wakeup / irqsoff ...
cat /sys/kernel/debug/tracing/available_tracers
```

```bash
# 11) 列出所有可用的 tracepoint 事件
#     场景：找现成的埋点（首选手段）
#     关键字段：格式是 类别:事件名，直接 echo 到 set_event
cat /sys/kernel/debug/tracing/available_events | head -50
```

```bash
# 12) 看一个事件记录了什么字段
#     场景：写过滤条件前先看字段名
#     关键字段：field 段是字段名和偏移，print 段是格式
cat /sys/kernel/debug/tracing/events/sched/sched_switch/format
```

```bash
# 13) 记录 10 秒的调度切换（只抓关键字段）
#     场景：load 高、想知道谁在抢 CPU
#     关键字段：prev_state 里的 R/S/D/t 分别表示运行/可中断/不可中断/被跟踪
cd /sys/kernel/debug/tracing
echo 0 > tracing_on
echo 'sched:sched_switch' > set_event
echo 1 > events/sched/sched_switch/enable
sleep 10 > /dev/null
echo 0 > events/sched/sched_switch/enable
cat trace | head -50
```

```bash
# 14) 实时跟随（消费式读）
#     场景：复现问题时盯着看
#     关键字段：Ctrl-C 退出；同一 fd 只能一个读者
cd /sys/kernel/debug/tracing
echo 'sched:sched_switch' > set_event
echo 1 > tracing_on
cat trace_pipe
```

```bash
# 15) function_graph：看某个系统调用内部的时间分布
#     场景：某个函数偶发变慢
#     关键字段：| 与 | 之间的数字是该函数占用时间，缩进是调用深度
cd /sys/kernel/debug/tracing
echo 0 > tracing_on
echo 'function_graph' > current_tracer
echo 'vfs_read' > set_graph_function
echo 1 > tracing_on
sleep 10 > /dev/null
echo 0 > tracing_on
cat trace | head -40
```

```bash
# 16) 按 pid 过滤事件
#     场景：只关心一个应用
#     关键字段：写进 filter 文件后只保留匹配的
cd /sys/kernel/debug/tracing
echo 'common_pid == 1234' > events/sched/sched_switch/filter
```

```bash
# 17) 动态挂一个 kprobe 事件
#     场景：想看某个函数的参数和返回值
#     关键字段：$arg1 是第一个参数，$retval 是返回值
cd /sys/kernel/debug/tracing
echo 'p:my_vfs_read vfs_read file=$arg1 count=$arg2' >> kprobe_events
echo 'r:my_vfs_read_ret vfs_read ret=$retval' >> kprobe_events
echo 1 > events/my_vfs_read/enable
echo 1 > events/my_vfs_read_ret/enable
cat trace
# 清理：
# echo '-:my_vfs_read' >> kprobe_events
# echo '-:my_vfs_read_ret' >> kprobe_events
```

```bash
# 18) 检查 tracefs 有没有丢事件
#     场景：怀疑数据不全
#     关键字段：LOST 后面的数字是丢了多少条事件
grep -c LOST /sys/kernel/debug/tracing/trace
```

#### C 组：perf

```bash
# 19) 事件计数：CPU 时间花在哪儿
#     场景：找热点的第一步
#     关键字段：task-clock 百分比最高 = 最忙；context-switches 高 = 切换频繁
perf stat -e task-clock,context-switches,page-faults -- sleep 5
```

```bash
# 20) 硬件计数器：IPC、cache miss、分支预测失败
#     场景：CPU 效率低
#     关键字段：cycles/instructions = IPC；cache-misses/cycles = miss 率
perf stat -e cycles,instructions,cache-misses,branch-misses -- sleep 5
```

```bash
# 21) 采样 + 火焰图
#     场景：定位 CPU 热点
#     关键字段：--sort symbol 按符号排序；-F 999 是采样频率
perf record -F 999 -g -- sleep 30
perf report --stdio --sort symbol | head -40
```

```bash
# 22) 采样 + 火焰图（SVG）
#     场景：把结果给别人看
#     关键字段：生成的 SVG 是交互式的
perf record -F 999 -g -- sleep 30
perf script | flamegraph.pl > /tmp/flame.svg
```

```bash
 # 23) 只采某个 pid
#     场景：怀疑某个应用
#     关键字段：-p 指定 pid，-a 是全系统
perf record -F 999 -p 1234 -- sleep 30
```

```bash
# 24) 指令级热点
#     场景：知道函数了，想知道哪一行慢
#     关键字段：百分比 + 汇编 + 源码对照
perf record -F 999 -g -- sleep 30
perf annotate vfs_read
```

```bash
# 25) 用 tracepoint 事件采样
#     场景：想统计某类事件
#     关键字段：-e sched:sched_switch 是 tracepoint 事件
perf record -e sched:sched_switch -a -- sleep 10
perf report --stdio | head -30
```

```bash
# 26) perf probe：在函数入口挂采样点
#     场景：想按函数维度采样并符号化
#     关键字段：perf probe 会往 kprobe_events 写一条
perf probe -x ./p --func vfs_read
perf record -e probe:p -a -- sleep 10
```

```bash
# 27) 调度延迟统计
#     场景：进程响应慢
#     关键字段：sched:sched_switch 的采样能算出「在 runqueue 上等了多久」
perf record -e sched:sched_switch -a -- sleep 10
perf report --stdio --sort comm
```

#### D 组：eBPF / bpftool

```bash
# 28) 列出所有加载的 BPF 程序
#     场景：看这台机器上跑着什么观测程序
#     关键字段：每行一个 prog，看 type / name / id
bpftool prog list
```

```bash
# 29) 看某个 BPF 程序的详情
#     场景：想知道挂在哪、用了哪些 map
#     关键字段：pids 显示被哪些进程使用，map_ids 是用到的 map
bpftool prog show id 42
```

```bash
# 30) 看 BPF 程序的指令（反汇编）
#     场景：怀疑 BPF 程序行为不对
#     关键字段：map[id:N] 是 map 引用，subprog[N] 是子程序
bpftool prog dump xlated id 42
```

```bash
# 31) 列出所有 map
#     场景：看有没有失控的 map
#     关键字段：max_entries 是上限，memlock 字节数
bpftool map list
```

```bash
# 32) 看 map 里的内容
#     场景：看统计结果
#     关键字段：key/value 是一对一对的
bpftool map show id 5
```

```bash
# 33) 从 vmlinux 里导出 BTF，看内核类型
#     场景：写 eBPF 程序前确认结构体长什么样
#     关键字段：直接是 C 语言声明
bpftool btf dump file /sys/kernel/btf/vmlinux format c | grep -A 20 'struct task_struct {'
```

```bash
# 34) 看所有 link（attach 关系）
#     场景：想知道某个程序挂在哪
#     关键字段：prog_id 和 target 一起看
bpftool link list
```

```bash
# 35) 内核支持的 BPF 特性
#     场景：某个程序加载失败，先看特性是否支持
#     关键字段：probe_write_user / map_ringbuf 之类
bpftool feature list
```

```bash
# 36) bpftrace：统计函数调用次数（按进程名）
#     场景：谁在调这个函数
#     关键字段：@[comm] 是按进程名分桶，输出是每个 comm 的计数
bpftrace -e 'kprobe:vfs_read { @[comm] = count(); }'
```

```bash
# 37) bpftrace：函数延迟直方图
#     场景：函数偶发变慢，要看分布而不是平均
#     关键字段：nsecs 是纳秒；直方图的桶是延迟区间
bpftrace -e 'kprobe:vfs_read { @t = nsecs; }
              kretprobe:vfs_read /@t/ { @us = hist((nsecs - @t) / 1000); }'
```

```bash
# 38) bpftrace：off-CPU 火焰图（谁在等）
#     场景：CPU 不忙但吞吐上不去
#     关键字段：offcputime 是「不在 CPU 上」的时间
bpftrace -e 'profile:hz:99 /@/ { @[ustack(20), offcputime] = count(); }'
```

```bash
# 39) bpftrace：抓 IO 发起方
#     场景：磁盘慢，找谁在发 IO
#     关键字段：@[comm] 是进程名，count 是次数
bpftrace -e 'tracepoint:block:block_rq_issue { @[comm] = count(); }'
```

```bash
# 40) bpftrace：抓分配栈（内存泄漏定位）
#     场景：某个 slab 一直在涨
#     关键字段：@[kstack] 是内核调用栈
bpftrace -e 'kprobe:kmem_cache_alloc { @[kstack] = count(); }'
```

#### E 组：现场取证与 crash

```bash
# 41) 触发内核的 sysrq 动作（现场取证）
#     场景：机器已经无响应，但还能 ssh 进去
#     关键字段：
#       w = 打印所有 CPU 的寄存器
#       t = 打印所有线程的栈
#       x = 打印内核栈
#       l = 打印所有 CPU 的负载
#       s = 同步所有文件系统
#       c = 触发 crash（会 panic！）
echo w > /proc/sysrq-trigger
echo t > /proc/sysrq-trigger
```

```bash
# 42) 把 /proc/vmcore 存成文件（需要 CONFIG_PROC_VMCORE）
#     场景：panic 之后，在备用内核里抓转储
#     关键字段：size 就是物理内存大小
dd if=/proc/vmcore of=/var/crash/vmcore bs=1M
```

```bash
# 43) 起 crash 分析
#     场景：已经拿到 vmcore
#     关键字段：两个参数分别是 vmlinux 和 vmcore
crash /usr/lib/debug/boot/vmlinux-$(uname -r) /var/crash/vmcore
```

```bash
# 44) crash 里最常用的三条
#     场景：拿到 crash 提示符之后
#     bt = 崩溃点的栈
#     ps -m = 所有线程（带状态）
#     log = 内核日志
```

```bash
# 45) 查看 kdump 预留状态
#     场景：确认 crashkernel 参数生效了
cat /sys/kernel/kexec_crash_loaded
cat /proc/cmdline | tr ' ' '\n' | grep crashkernel
```

### 11.10.2 GDB 断点

在有符号的 vmlinux 上（`gdb vmlinux`），下面这些断点能回答不同的问题：

| 断点 | 位置 | 看什么变量 | 回答什么问题 |
| --- | --- | --- | --- |
| `kprobe_int3_handler` | `arch/x86/kernel/kprobes/core.c:kprobe_int3_handler` | `p`（命中的 kprobe）、`addr`、`regs` | 哪个探针被命中了、当时寄存器是什么 |
| `ftrace_filter_write` | `kernel/trace/ftrace.c:ftrace_filter_write` | `ubuf`、`cnt` | 用户写了什么过滤规则 |
| `tracing_read_pipe` | `kernel/trace/trace.c:tracing_read_pipe` | `iter->trace`（当前 tracer）、`iter->seq` | 谁在读 tracefs、用的是哪个 tracer |
| `rethook_find_ret_addr` | `kernel/trace/rethook.c:rethook_find_ret_addr` | `tsk`、`frame`、`rhn->ret_addr` | kretprobe 的返回地址怎么匹配的 |
| `bpf_prog_load` | `kernel/bpf/syscall.c:bpf_prog_load` | `attr->prog_type`、`attr->prog_flags`、`license` | 用户要加载什么类型的程序 |
| `bpf_check` | `kernel/bpf/verifier.c:bpf_check` | `attr->insn_cnt`、`env` | verifier 在哪一步拒绝了 |
| `check_reference_leak` | `kernel/bpf/verifier.c:check_reference_leak` | `state->acquired_refs`、`reg`（R0 的类型） | 哪个指针泄漏被判死了 |
| `bpf_map_meta_alloc` | `kernel/bpf/map_in_map.c:bpf_map_meta_alloc` | `inner_map_ufd`、`inner_map->map_type` | map-in-map 的元数据长什么样 |
| `btf_find_by_name_kind` | `kernel/bpf/btf.c:btf_find_by_name_kind` | `name`、`kind`、`base_btf` | BTF 名字解析走的是哪个 BTF |
| `bpf_get_raw_tracepoint` | `kernel/trace/bpf_trace.c:perf_event_query_prog_array` | `name`、`btp->tp` | 名字对不上还是 BTF 没建 |
| `bpf_attach_type_to_tramp` | `kernel/bpf/trampoline.c:bpf_attach_type_to_tramp` | `prog->expected_attach_type` | trampoline 类型映射对不对 |
| `bpf_ringbuf_alloc` | `kernel/bpf/ringbuf.c:bpf_ringbuf_notify` | `data_sz`、`numa_node`、`overwrite_mode` | ringbuf 分配参数 |
| `vprintk_store` | `kernel/printk/printk.c:vprintk_store` | `facility`、`level`、`fmt`、`r->text_buf_size` | 这条 printk 有多长、有没有被截断 |
| `prb_reserve` | `kernel/printk/printk_ringbuffer.c:prb_reserve` | `r->text_buf_size`、`rb->desc_ring` | printk ring buffer 有没有满 |
| `panic_trigger_all_cpu_backtrace` | `kernel/panic.c:panic_trigger_all_cpu_backtrace` | `panic_this_cpu_backtrace_printed` | panic 时有没有触发全 CPU 回溯 |
| `crash_save_cpu` | `kernel/crash_core.c:crash_save_cpu` | `regs`、`cpu`、`prstatus` | 每个 CPU 的寄存器存对了吗 |

几个实用的 gdb 片段：

```gdb
# 看 kprobe 命中了哪个符号
(gdb) break kprobe_int3_handler
(gdb) commands
> silent
> printf "kprobe at %p, ip=%p\n", p, regs->ip
> continue
> end
```

```gdb
# 看 verifier 拒绝的原因（用 attr_log 里的日志）
(gdb) break bpf_check
(gdb) run
(gdb) print *attr_log
```

```gdb
# 看 printk 有没有被截断
(gdb) break vprintk_store
(gdb) commands
> silent
> printf "len=%u trunc=%u fmt=%s\n", r->text_buf_size, trunc_msg_len, fmt
> continue
> end
```

```gdb
# crash_save_cpu：确认转储的寄存器
(gdb) break crash_save_cpu
(gdb) commands
> silent
> printf "cpu=%d rip=%p rsp=%p\n", cpu, regs->ip, regs->sp
> continue
> end
```

用 `gdb` 分析 vmcore（不需要 crash 也能用）：

```bash
gdb ./vmlinux /var/crash/vmcore
(gdb) info registers
(gdb) bt
(gdb) list *rip
```

## 11.11 小结

这一章的核心就五句话：

1. **内核的观测手段是分层的，从便宜到贵依次是：tracepoint → kprobe → eBPF。**
   tracepoint 是内核自己埋的，代价接近零；kprobe 要下断点，代价高一个数量级；
   eBPF 最灵活但要过 verifier。先用便宜的，不够再升级。
2. **tracepoint 是最该优先使用的一层。** 这棵树里
   `include/trace/events/sched.h:TRACE_EVENT` 那种 `TRACE_EVENT` 定义，
   加上 `include/linux/tracepoint.h:__DEFINE_TRACE_EXT` 生成的 `struct tracepoint`，
   构成了 ftrace 的全部基础。它的调用点是一个 static branch，
   未启用时几乎零开销。
3. **perf 回答「多少」，ftrace 回答「哪一次」。**
   `perf record` 采样 + 统计给占比，`function_graph` 给调用路径。
   两者配合才能定位「这个函数为什么慢」。
4. **eBPF 的门槛在 verifier。** 它用静态分析证明程序不会越界、
   不会泄漏内核指针、不会死循环（`kernel/bpf/verifier.c:bpf_mem_alloc` 起的注释
   讲得很清楚）。理解 verifier 在防什么，才知道自己的程序为什么被拒。
   BTF 是 CO-RE 的基础（`kernel/bpf/btf.c:btf_find_by_name_kind`）。
5. **crash 是事后分析，符号是前提。** `kernel/crash_core.c:crash_save_cpu` 负责
   保存现场，但分析要靠带调试信息的 vmlinux。
   `CONFIG_DEBUG_INFO` 现在被拆成 DWARF4/DWARF5/REDUCED/COMPRESSED
   一组选项（`scripts/Makefile.debug:CONFIG_DEBUG_INFO_DWARF4`）。

还有一个贯穿全章的观念：

> **观测手段的开销必须是「按需付费」的。**
> 生产环境上可以开 tracepoint，可以开一个过滤得很窄的 function_graph，
> 但绝不能开着不加过滤的 `function` tracer，
> 也不能在事故现场一边 `cat /proc/kcore` 一边 `cat /proc/pagemap`。
> 任何观测动作都会改变被观测的系统 —— 这既是性能问题，也是方法论问题。

## 11.12 v7.4 变化对照表

网上讲观测与调试的文章绝大多数写于 4.x / 5.x / 6.x 时代。
下面这些老说法**在 v7.4 这棵树上已经不成立**：

| 老文章里的说法 | 这棵树里的实际情况 |
| --- | --- |
| `/proc/sys/kernel/debug` 是 debugfs 的挂载点 | 那是 2.6 早期的路径；现代是 `/sys/kernel/debug`。这棵树里 debugfs 的文件创建入口是 `debugfs_create_file_full`（`fs/debugfs/inode.c:debugfs_create_file_full`） |
| tracefs 就是 debugfs 里的一个目录 | tracefs 已经是**独立文件系统**，有自己的 inode 分配（`fs/tracefs/inode.c:tracefs_super_operations`）和 `tracefs_create_file`（`fs/tracefs/inode.c:tracefs_create_file`） |
| tracepoint 的回调就是一个 `funcs` 链表 | `struct tracepoint`（`include/linux/tracepoint-defs.h:static_call_key`）多了 `static_call_key` 和 `static_call_tramp`，派发改走 static call |
| tracepoint 的事件定义放在 `kernel/trace/events/` 下 | 早就搬到 `include/trace/events/`；这棵树里是 `include/trace/events/sched.h:__trace_sched_switch_state`，而且**没有** `kernel/trace/events/` 这个目录 |
| kretprobe 用 `struct kretprobe_instance` 的 `ret_addr`/`fp` 字段 | `CONFIG_KRETPROBE_ON_RETHOOK` 下该结构体只剩 `struct rethook_node node`（`include/linux/kprobes.h:kretprobe_instance`），返回地址在 `rethook_node.ret_addr`（`include/linux/rethook.h:rethook_node`） |
| kretprobe 的 trampoline 是内核私有的 `__kretprobe_trampoline` | 现在抽象成通用的 rethook 影子栈，入口 `rethook_alloc`（`kernel/trace/rethook.c:rethook_alloc`）、查找 `rethook_find_ret_addr`（`kernel/trace/rethook.c:rethook_find_ret_addr`） |
| 取 kretprobe 返回值直接用 `regs_return_value(regs)` | BPF 侧统一走 `ftrace_regs_get_return_value()`（`include/linux/ftrace_regs.h:regs_return_value`）；内核 C 侧仍在 `kernel/trace/trace_kprobe.c:process_fetch_insn` 用 `regs_return_value` |
| uprobe 在 `kernel/uprobes.c` | 现在在 `kernel/events/uprobes.c`，`struct uprobe` 在 `kernel/events/uprobes.c:uprobe` |
| ftrace 的 ring buffer 在 `kernel/trace/trace_ring_buffer.c` | 文件改名为 `kernel/trace/ring_buffer.c`，写入入口是 `ring_buffer_write`（`kernel/trace/ring_buffer.c:ring_buffer_write`） |
| perf 的子命令实现放在 `tools/perf/builtin/` 目录 | 被拍平成 `tools/perf/builtin-record.c`、`tools/perf/builtin-report.c`；命令表在 `tools/perf/perf.c:commands` |
| perf 的 tracepoint 解析在 `tools/perf/util/traceevent.c` | 文件改名 `tools/perf/util/trace-event.c`；语法规则在 `tools/perf/util/parse-events.y:PE_ABORT` |
| BPF 程序对象在 `kernel/bpf/prog.c` 里的 `bpf_prog_create` | 这棵树里**没有** `kernel/bpf/prog.c`，也**没有** `bpf_prog_create`；加载入口是 `bpf_prog_load`（`kernel/bpf/syscall.c:bpf_prog_load`），对象分配在 `kernel/bpf/core.c:bpf_prog_alloc_no_stats` |
| map-in-map 的元数据分配在 `kernel/bpf/syscall.c` | 挪到了单独的文件 `kernel/bpf/map_in_map.c:bpf_map_meta_alloc` 的 `bpf_map_meta_alloc` |
| `bpftool prog dump xlated` 输出 `gpa` 之类的原始形式 | 现在由 `dump_xlated_plain`（`tools/bpf/bpftool/xlated_dumper.c:dump_xlated_plain`）渲染成 `map[id:N]` / `subprog[N]`（`tools/bpf/bpftool/xlated_dumper.c:print_imm`） |
| `/proc/vmstat` 在 `fs/proc/stat.c` | 现在在 `mm/vmstat.c:init_mm_internals` 的 `proc_create_seq("vmstat", ...)` |
| `/proc/interrupts` 只有一个实现 | `fs/proc/interrupts.c:proc_interrupts_init` 注册了一份，`kernel/irq/proc.c:irq_proc_init` 还注册了一份带约束的私有版本 |
| printk 的 kmsg dump 在 `kernel/printk/kmsg_dump.c` | 现在是 `kernel/printk/printk_ringbuffer.c`，写入入口 `prb_reserve`（`kernel/printk/printk_ringbuffer.c:prb_reserve`），最终经 `vprintk_store`（`kernel/printk/printk.c:vprintk_store`） |
| `CONFIG_DEBUG_INFO=y` 就能出符号 | 拆成 `CONFIG_DEBUG_INFO_DWARF4` / `DWARF5` / `REDUCED` / `COMPRESSED_ZLIB` / `COMPRESSED_ZSTD` 一组（`scripts/Makefile.debug:CONFIG_DEBUG_INFO_DWARF5`），还有 `CONFIG_DEBUG_INFO_BTF`（`scripts/Makefile.btf`） |
| `kptr_restrict=0` 表示「不限制，直接显示地址」 | `kptr_restrict=0` 表示**地址被哈希**（等价 `%p`）；1 是无 `CAP_SYSLOG` 显示 0；2 是所有人显示 0。文档在 `Documentation/admin-guide/sysctl/kernel.rst:sys_info` |
| BPF 只有 `KPROBE` / `TRACEPOINT` / `PERF_EVENT` 三种程序类型 | 注释里已经列到 `BPF_PROG_TYPE_{KPROBE,TRACEPOINT,PERF_EVENT,RAW_TRACEPOINT}`（`include/uapi/linux/bpf.h:bpf_prog_type`），实际枚举远不止；map 类型也多了 `BPF_MAP_TYPE_RINGBUF`（`include/uapi/linux/bpf.h:BPF_MAP_TYPE_RINGBUF`）、`BPF_MAP_TYPE_BLOOM_FILTER`（`include/uapi/linux/bpf.h:BPF_MAP_TYPE_BLOOM_FILTER`）、`BPF_MAP_TYPE_USER_RINGBUF`（`include/uapi/linux/bpf.h:BPF_MAP_TYPE_USER_RINGBUF`）、`BPF_MAP_TYPE_CGRP_STORAGE`（`include/uapi/linux/bpf.h:BPF_MAP_TYPE_CGRP_STORAGE`） |
| `BPF_MAP_TYPE_CGROUP_STORAGE` 是推荐写法 | 已被标记 deprecated，推荐 `BPF_MAP_TYPE_CGRP_STORAGE`（`include/uapi/linux/bpf.h:bpf_map_type`） |
| 没有 `fprobe` 这种东西 | 有。`kernel/trace/fprobe.c` 提供了把内核函数探针和用户态探针统一起来的机制 |
| 动态事件的入口就是 `kprobe_events` | 现在有统一的 `dynamic_events`（`kernel/trace/trace_dynevent.c:dynamic_events_ops`），kprobe / uprobe / fprobe / synthetic event 都从这里进 |
| `crash` 工具的源码在内核树里 | **不在**。这棵树里只有内核侧的崩溃转储产生机制（`kernel/crash_core.c:crash_save_cpu` 的 `crash_save_cpu`、`fs/proc/vmcore.c:vmcore_init` 的 `/proc/vmcore`）；crash 工具本身是独立项目 |

**读老文章的心法**：观测手段的**大框架**（tracepoint → ftrace →
perf → eBPF → crash）从 2.6 到现在基本没变，变的是**文件名、文件位置、
接口形态和实现细节**。

读这棵树时认准四样东西：
`include/trace/events/` 下的 `TRACE_EVENT` 定义、
`include/linux/tracepoint.h` 生成的 `struct tracepoint`、
`kernel/bpf/verifier.c` 的静态分析规则、
以及 `include/uapi/linux/bpf.h` 里的用户态 ABI 枚举。

## 11.13 下一章

下一章是 **[12 现代内核的变化：Rust、io_uring、RISC-V 与多架构](12-现代内核的变化-Rust-io_uring-RISC-V与多架构.md)**。
先回 [学习路线](../../L1-getting-started/linux源码学习之路.md) 看全貌。

下一章跳出「内核怎么工作」，看「内核本身在怎么变」：
Rust 写进内核之后，`kernel/` 目录里多出了什么；
io_uring 怎么把「系统调用」重构成「共享环形队列 + 提交/完成」；
RISC-V 上那些为 x86 假设做的适配是怎么处理的；
以及多架构下同一份代码要照顾多少种差异。
读完你就能回答「照着 4.x 的书学内核，哪些部分已经过时了」。

