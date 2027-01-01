---
description: "数据面的最后一层可编程性：bpf() 系统调用怎么进内核、verifier 与 JIT 两道闸把字节码变成能跑的程序、maps 怎么做数据桥、XDP/tc/kprobe 三类挂载点各自落在收包与系统调用路径的哪一行。行号锚定 linux 7.4.0-rc3。"
---

# eBPF 与 XDP：内核可编程数据面

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 第 30 篇。把 eBPF 当作数据面上的一层可编程钩子来读：`bpf()` 系统调用的入口与分发、verifier 与 JIT 两道闸、maps 的数据桥角色、XDP/tc/kprobe 三类挂载点在收包路径与系统调用路径上的具体落点，XDP 五个 verdict 的语义。文中所有行号锚定 `/work/ai/cwork/linux-v7.4-rc3`（7.4.0-rc3，git `666539eecdf4`），核对时间 2026-12-18。 | 2026-12-18 |

> 第 28 篇讲的是**固定钩子**（netfilter 五个点），第 29 篇讲的是**排队与整形**（TC）。
> 这一篇补上数据面的最后一层：**可编程钩子**——eBPF。
> 它和前两篇的区别一句话说清：netfilter 的规则是「匹配即动作」，动作集合是内核定死的；
> eBPF 的「动作」是**你自己写的代码**，经过内核校验后在内核态执行。
>
> 读完之后你应该能回答：
> 1. 用户态调一次 `bpf()`，内核里经过哪几站？
> 2. 一段字节码凭什么能被内核放进去执行？verifier 与 JIT 各干什么？
> 3. XDP 的程序挂在收包路径的哪一行？它和 tc、kprobe 三类挂载点怎么分？
> 4. XDP 返回的五个 verdict 各自意味着什么？

本文所有行号基于 `/work/ai/cwork/linux-v7.4-rc3`
（`Makefile` 头部 `VERSION = 7` / `PATCHLEVEL = 4` / `EXTRAVERSION = -rc3`，
git `666539eecdf4`）。

## 30.1 先定位：一段字节码在内核里的位置

eBPF 不是「过滤」，是一台**内核里的可编程虚拟机**：用户态把字节码交进去，
内核校验、（可选）编译成机器码，然后挂到某个事件点上执行。
「挂到哪儿」由程序类型决定，类型清单是 UAPI 的一部分：

```c
// include/uapi/linux/bpf.h:1103-1113（节选，只取前几项）
enum bpf_prog_type {
	BPF_PROG_TYPE_UNSPEC,
	BPF_PROG_TYPE_SOCKET_FILTER,
	BPF_PROG_TYPE_KPROBE,
	BPF_PROG_TYPE_SCHED_CLS,
	BPF_PROG_TYPE_SCHED_ACT,
	BPF_PROG_TYPE_TRACEPOINT,
	BPF_PROG_TYPE_XDP,
	BPF_PROG_TYPE_PERF_EVENT,
	BPF_PROG_TYPE_CGROUP_SKB,
	BPF_PROG_TYPE_CGROUP_SOCK,
```

这张表的第一项到第十项就覆盖了本篇的三类挂载点：
`BPF_PROG_TYPE_XDP`（网卡收包）、`BPF_PROG_TYPE_SCHED_CLS`（tc 分类）、
`BPF_PROG_TYPE_KPROBE` / `BPF_PROG_TYPE_TRACEPOINT`（追踪）。
每个类型对应一组「这个类型允许调用的辅助函数」——verifier 按类型放行，见 30.3。

## 30.2 入口：`bpf()` 系统调用

用户态一切操作的唯一入口是 `bpf()` 系统调用。它在本树里是**五参**形态
（除了传统的 `cmd`/`attr`/`size`，多了两个 common attr 参数）：

```c
// kernel/bpf/syscall.c:6579-6583
SYSCALL_DEFINE5(bpf, int, cmd, union bpf_attr __user *, uattr, unsigned int, size,
		struct bpf_common_attr __user *, uattr_common, unsigned int, size_common)
{
	return __sys_bpf(cmd, USER_BPFPTR(uattr), size, USER_BPFPTR(uattr_common), size_common);
}
```

真正干活的是 `__sys_bpf()`（`kernel/bpf/syscall.c:__sys_bpf`）：一个按 `cmd`
分发的 switch，`BPF_MAP_CREATE` 与 `BPF_PROG_LOAD` 是其中最重的两个分支：

```c
// kernel/bpf/syscall.c:6436-6462（节选，省略了中间几个 map 分支）
	case BPF_MAP_CREATE:
		err = map_create(&attr, uattr, &attr_common, uattr_common, size_common);
		break;
	case BPF_MAP_LOOKUP_ELEM:
		err = map_lookup_elem(&attr);
		break;
	case BPF_MAP_UPDATE_ELEM:
		err = map_update_elem(&attr, uattr);
		break;
	case BPF_MAP_DELETE_ELEM:
		err = map_delete_elem(&attr, uattr);
		break;
	case BPF_PROG_LOAD:
		if (size >= offsetofend(union bpf_attr, log_true_size))
			offsetof_log_true_size = offsetof(union bpf_attr, log_true_size);
		err = bpf_log_attr_init(&attr_log, attr.log_buf, attr.log_size, attr.log_level,
					offsetof_log_true_size, uattr, &attr_common, uattr_common,
					size_common);
		err = err ?: bpf_prog_load(&attr, uattr, &attr_log);
		break;
```

读这十几个 case 有一个**结构性的认识**：`bpf()` 不是「加载一个程序」，
而是这一整类对象（map、程序、link、BTF……）的统一门厅。

「加载程序」具体发生在 `bpf_prog_load()`（`kernel/bpf/syscall.c:bpf_prog_load`），
它从 `union bpf_attr` 里取出字节码、许可协议、程序类型
（`attr->prog_type`，对应 `include/uapi/linux/bpf.h:bpf_attr` 的
`__u32 prog_type` 字段），然后进入下一站的闸门。

## 30.3 两道闸：verifier 与 JIT

`bpf_prog_load()` 的核心责任是**别让危险代码进内核**。第一道闸是
verifier——`bpf_check()`（`kernel/bpf/verifier.c:bpf_check`）：

```c
// kernel/bpf/verifier.c:23940-23955（节选，省略了中段的准备逻辑）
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
```

两件事值得记住。第一，`ret` 的初值是 `-EINVAL`——**默认有罪**，
字节码要自己证明清白：逐条指令模拟执行，寄存器类型、边界、
是否有环（死循环）全部核过才放行。

第二，那个注释很直白：`/* no program is valid */`——如果内核没编译任何
程序类型的 verifier 操作表，一切程序直接拒绝。verifier 报错时的日志会写进
用户态传进来的 `log_buf`，调试加载失败就看它。

第二道闸是**落执行形态**：verifier 过了的字节码，优先 JIT 成宿主架构的
机器码，没有 JIT 的架构退回解释器。两者在
`bpf_prog_select_runtime()`（`kernel/bpf/core.c:bpf_prog_select_runtime`）里收口：

```c
// kernel/bpf/core.c:2792-2805
 *	bpf_prog_select_runtime - select exec runtime for BPF program
 *	@fp: bpf_prog populated with BPF program
 *	@err: pointer to error variable
 *
 * Try to JIT eBPF program, if JIT is not available, use interpreter.
 * The BPF program will be executed via bpf_prog_run() function.
 *
 * Return: the &fp argument along with &err set to 0 for success or
 * a negative errno code on failure
 */
struct bpf_prog *bpf_prog_select_runtime(struct bpf_prog *fp, int *err)
{
	return __bpf_prog_select_runtime(NULL, fp, err);
}
```

（这段是注释与函数头同拍——
JIT 尝试在 `__bpf_prog_select_runtime()` 内部，其中对各个架构的
`bpf_int_jit_compile()` 的调用点在 `kernel/bpf/core.c:bpf_prog_jit_compile` 里。）

数据面挂上 XDP 程序之后，每个包都要跑一遍这段程序——
**JIT 与否直接决定这条路径能不能进生产**，这也是为什么 x86_64
内核默认开 `CONFIG_BPF_JIT`。

## 30.4 maps：字节码与用户态的数据桥

BPF 程序在内核态执行，但数据要被用户态看见，靠的是 **map**。
它是这一整套机制里唯一的双向数据通道：程序往里写、用户态从里读。
两种最常用的 map 在两处定义：

```c
// kernel/bpf/arraymap.c:84-93（节选）
static struct bpf_map *array_map_alloc(union bpf_attr *attr)
{
	bool percpu = attr->map_type == BPF_MAP_TYPE_PERCPU_ARRAY;
	int numa_node = bpf_map_attr_numa_node(attr);
	u32 elem_size, index_mask, max_entries;
	bool bypass_spec_v1 = bpf_bypass_spec_v1(NULL);
	u64 array_size, mask64;
	struct bpf_array *array;

	elem_size = round_up(attr->value_size, 8);
```

```c
// kernel/bpf/hashtab.c:658-666（节选）
static struct bpf_map *htab_map_alloc(union bpf_attr *attr)
{
	bool percpu = attr->map_type == BPF_MAP_TYPE_PERCPU_HASH;
	bool prealloc = !(attr->map_flags & BPF_F_NO_PREALLOC);
	struct bpf_htab *htab;
	int err, i;
	u64 cost;
```

array（`array_map_alloc`，按索引取值，O(1) 但容量固定）与
hash（`htab_map_alloc`，键值查找，可扩容，`prealloc` 决定预分配策略）
的取舍是写 eBPF 程序时的第一个设计决策。

创建走的是 30.2 那个 `BPF_MAP_CREATE` 分支（`kernel/bpf/syscall.c:__sys_bpf`）——
map 和程序一样，都是从 `bpf()` 这一个门厅进来的对象。

## 30.5 挂载点：XDP 在收包路径的哪一行

XDP 是数据面上**最早**的挂载点：程序在 skb 还没分配之前就看到包
（驱动 DMA 进来的裸帧），所以它是丢包/重定向类逻辑最快的位置。
程序能返回的 verdict 是一个显式枚举：

```c
// include/uapi/linux/bpf.h:6712-6718
enum xdp_action {
	XDP_ABORTED = 0,
	XDP_DROP,
	XDP_PASS,
	XDP_TX,
	XDP_REDIRECT,
};
```

五个 verdict 的语义在 30.7 有一张表。这里先看**程序在哪儿被调**。
没有驱动侧原生支持的网卡走**generic XDP**，挂在协议栈收包入口：

```c
// net/core/dev.c:5813-5822（节选）
static u32 netif_receive_generic_xdp(struct sk_buff **pskb,
				     struct xdp_buff *xdp,
				     const struct bpf_prog *xdp_prog)
{
	struct sk_buff *skb = *pskb;
	u32 mac_len, act = XDP_DROP;

	/* Reinjected packets coming from act_mirred or similar should
	 * not get XDP generic processing.
	 */
```

它的调用点在 `__netif_receive_skb_core()` 的收包主路径上
（`net/core/dev.c:do_xdp_generic`：`act = netif_receive_generic_xdp(pskb, &xdp, xdp_prog)`），
非 `XDP_PASS` 的 verdict 从 `do_xdp_generic` 起的 switch 里逐个处理。

驱动侧的 **native XDP** 更早、更快——程序在驱动的收包循环里直接跑，
不经过 skb；generic 版本的存在意义是「任何网卡都能用，但慢」。
二者执行的是同一种 `BPF_PROG_TYPE_XDP` 程序，性能差在挂载位置。

## 30.6 挂载点：tc 与 kprobe

XDP 之后的第二个数据面挂载点是 **tc**（第 29 篇的 qdisc 那一层）。
cls_bpf 是 tc 的一个 filter：`cls_bpf_classify()`
（`net/sched/cls_bpf.c:cls_bpf_classify`）在每条 filter 规则上跑一段 BPF 程序：

```c
// net/sched/cls_bpf.c:81-91（节选）
TC_INDIRECT_SCOPE int cls_bpf_classify(struct sk_buff *skb,
				       const struct tcf_proto *tp,
				       struct tcf_result *res)
{
	struct cls_bpf_head *head = rcu_dereference_bh(tp->root);
	bool at_ingress = skb_at_tc_ingress(skb);
	struct cls_bpf_prog *prog;
	int ret = -1;

	list_for_each_entry_rcu(prog, &head->plist, link) {
```

它挂在 tcf_proto 的 `.classify` 操作上（`net/sched/cls_bpf.c:cls_bpf_classify`）。
与 XDP 的区别一句话：**XDP 在 skb 之前，tc 在 skb 之后**——
tc 程序看到的是完整的 sk_buff，能用上协议栈的元信息，代价是比 XDP 晚。

第三类挂载点不在数据面上，而在**任意内核函数**上：kprobe。
`BPF_PROG_TYPE_KPROBE` 程序的典型工作是通过 helper 读内核数据：

```c
// kernel/trace/bpf_trace.c:265-269
BPF_CALL_3(bpf_probe_read_kernel, void *, dst, u32, size,
	   const void *, unsafe_ptr)
{
	return bpf_probe_read_kernel_common(dst, size, unsafe_ptr);
}
```

`bpf_probe_read_kernel` 是 kprobe/tracepoint 程序最常用的 helper——
「安全地读一段内核地址」。DeepFlow 的系统调用追踪探针
（见 [eBPF 源码内核](/learning/ebpf/) 合集）挂的就是这一类程序：
kprobe 到 `write`/`read`/`sendto`/`recvfrom`，把进程间通信数据旁路出来。

## 30.7 XDP 五个 verdict 一张表

| verdict | 语义 | 典型用途 |
| --- | --- | --- |
| `XDP_ABORTED` | 出错异常路径，内核会打 trace | 程序自身 bug 的兜底（枚举里它是 0，有意让「忘了赋值」显眼） |
| `XDP_DROP` | 丢弃 | DDoS 防火墙、最早丢包点 |
| `XDP_PASS` | 交给协议栈 | 正常放行（改动后继续走 28 篇那条路） |
| `XDP_TX` | 从**收到包的那个口**发回去 | 负载均衡器直接回包 |
| `XDP_REDIRECT` | 转给别的网卡或 CPU（AF_XDP） | 高性能转发、零拷贝抓包 |

## 30.8 小结与下一篇

数据面到这里读完了固定钩子（28 篇）、排队整形（29 篇）、可编程钩子（本篇）
三层。eBPF 这一层的**工业级实战**在另一个合集里展开：
[eBPF 源码内核](/learning/ebpf/)，以 DeepFlow 的 eBPF 探针为源码蓝本，
从它的 socket 追踪程序逐个钩子读起——本篇的 syscall/verifier/maps
在那一侧全部是「被使用」的对象。

也可以回到 [Linux 源码路线总览](/learning/linux-kernel/)，按顺序继续。
