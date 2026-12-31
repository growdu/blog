---
description: "从 __dev_queue_xmit 跟到 qdisc 的 enqueue/dequeue：pfifo_fast、fq_codel、htb 各自怎么排队，u32/flower/bpf 怎么分类，tbf 与 police 怎么限速，以及换 qdisc 为什么会改延迟。"
---

# TC：qdisc 与流量整形

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 发送路径上 qdisc 的入队与出队、pfifo_fast / fq_codel / htb 三种排队规则、u32 / flower / bpf 三种分类器、tbf 与 police 两种限速、CoDel 判据与 bufferbloat；代码与行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`） | 2026-12-07 |

> 目标：读完能回答——一个包离开协议栈之后在哪排队；`tc qdisc replace` 换的到底是内核里哪个函数指针；`fq_codel` 凭什么能压住 bufferbloat；`tc filter` 的 u32 / flower / bpf 三种分类器在内核里分别怎么跑；限速用 qdisc（tbf）和用 action（police）差在哪；为什么同一台机器换个 qdisc，ping 的延迟能差一个数量级。
>
> 行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`）。

## 29.1 这篇的位置

第 09 篇把包送到了 `__dev_queue_xmit()`，第 28 篇讲完包在 netfilter 钩子上被拦、被改。
包出了 `POST_ROUTING` 之后还有最后一段：**排队**。

这段排队在内核里叫 qdisc（queueing discipline），用户态工具叫 `tc`。
它决定三件事：包什么时候发、按什么顺序发、发不出去时丢谁。
带宽、延迟、丢包率这三个指标里，qdisc 直接管后两个，间接管第一个。

这篇讲发送方向（egress）。接收方向的 ingress qdisc 只有 `clsact` / `ingress` 这两类，
做的事情主要是分类和丢包，没有真正的排队，机制简单，不展开。

## 29.2 qdisc 是什么：一个 enqueue/dequeue 的盒子

`struct Qdisc` 里最要紧的是两个函数指针：`enqueue` 和 `dequeue`。
网卡上的每个发送队列（`struct netdev_queue`）挂一个 qdisc，
包发出去之前先进这个盒子，网卡空了就从盒子里取。

`tc qdisc add dev eth0 root fq_codel` 这条命令改的就是 `txq->qdisc` 指向的那个对象，
以及它的 `ops`。内核里 `struct Qdisc_ops` 是这样注册的：

```c
// net/sched/sch_generic.c:1003-1016
struct Qdisc_ops pfifo_fast_ops __read_mostly = {
	.id		=	"pfifo_fast",
	.priv_size	=	sizeof(struct pfifo_fast_priv),
	.enqueue	=	pfifo_fast_enqueue,
	.dequeue	=	pfifo_fast_dequeue,
	.peek		=	pfifo_fast_peek,
	.init		=	pfifo_fast_init,
	.destroy	=	pfifo_fast_destroy,
	.reset		=	pfifo_fast_reset,
	.dump		=	pfifo_fast_dump,
	.change_tx_queue_len =  pfifo_fast_change_tx_queue_len,
	.owner		=	THIS_MODULE,
	.static_flags	= TCQ_F_NOLOCK | TCQ_F_CPUSTATS,
};
```

`priv_size` 是这个 qdisc 私有数据的字节数，`qdisc_priv(qdisc)` 返回它的地址。
`pfifo_fast_priv` 就是三个 ring（`net/sched/sch_generic.c:pfifo_fast_priv`）。

`static_flags` 里的 `TCQ_F_NOLOCK` 是这几年最要紧的一个变化：它表示这个 qdisc
自己管并发，不需要外层拿 root lock。29.4 会看到它怎么改变发送路径。

默认 qdisc 由编译期的 `CONFIG_DEFAULT_NET_SCH` 决定，`sch_default_qdisc()` 在 late_initcall 里把它装上（`sch_api.c:sch_default_qdisc`），`default_qdisc_ops` 默认指向 `pfifo_fast_ops`（`net/sched/sch_generic.c:Qdisc_ops`）。

运行期可以用`/proc/sys/net/core/default_qdisc` 改（`net/core/sysctl_net_core.c:set_default_qdisc`，它的 `proc_handler` 是 `set_default_qdisc`），但只对**之后**新创建的网卡生效。

## 29.3 发送路径：从 `__dev_queue_xmit` 到 qdisc

```c
// net/core/dev.c:4989-5002
int __dev_queue_xmit(struct sk_buff *skb, struct net_device *sb_dev)
{
	struct net_device *dev = skb->dev;
	struct netdev_queue *txq = NULL;
	enum skb_drop_reason reason;
	int cpu, rc = -ENOMEM;
	bool again = false;
	struct Qdisc *q;

	skb_reset_mac_header(skb);
	skb_assert_len(skb);

	if (unlikely(skb_shinfo(skb)->tx_flags &
		     (SKBTX_SCHED_TSTAMP | SKBTX_BPF)))
```

这个函数做的事按顺序是：挑发送队列（`skb_get_tx_queue`，按 `skb->queue_mapping`
或 CPU 映射）、取 `txq->qdisc`、把包交给 qdisc。
真正的入队动作在 `dev_qdisc_enqueue()`：

```c
// net/core/dev.c:4378-4388
static int dev_qdisc_enqueue(struct sk_buff *skb, struct Qdisc *q,
			     struct sk_buff **to_free,
			     struct netdev_queue *txq)
{
	int rc;

	rc = q->enqueue(skb, q, to_free) & NET_XMIT_MASK;
	if (rc == NET_XMIT_SUCCESS)
		trace_qdisc_enqueue(q, txq, skb);
	return rc;
}
```

一层薄壳，直接转 `q->enqueue`。返回值用 `NET_XMIT_MASK` 掩掉高位，
因为返回值里还塞了 `__NET_XMIT_BYPASS` / `__NET_XMIT_STOLEN` 这类标志位。

`to_free` 这个参数是 5.x 之后加的：qdisc 决定丢包时不能直接 `kfree_skb()`，
因为调用方可能正处在 RCU 临界区或者持着别的引用，
所以把待释放的 skb 挂到 `*to_free` 上，由调用方出了临界区再统一放。
`qdisc_enqueue()` 这个 inline 只是把参数原样传下去：

```c
// include/net/sch_generic.h:950-954
static inline int qdisc_enqueue(struct sk_buff *skb, struct Qdisc *sch,
				struct sk_buff **to_free)
{
	return sch->enqueue(skb, sch, to_free);
}
```

老文章里这个函数是 `qdisc_enqueue(skb, sch)` 两个参数，
自己写 qdisc 模块的话照抄会编译不过。

`trace_qdisc_enqueue` 是 tracepoint，`perf trace -e qdisc:qdisc_enqueue`
能看到每次入队，配合 `qdisc:qdisc_dequeue` 就能算出排队时间。
这是排查「延迟到底花在排队还是花在链路上」最直接的证据。

## 29.4 无锁 qdisc 与 defer_list

`__dev_xmit_skb()`（`net/core/dev.c:__dev_xmit_skb`）按 qdisc 的 flags 分两条路。

带 `TCQ_F_NOLOCK` 的（pfifo_fast、fq_codel、mq 等）走上面这条：
队列空且 `TCQ_F_CAN_BYPASS` 时直接 `sch_direct_xmit()` 发走，绕过排队；
否则 `dev_qdisc_enqueue()` 再 `qdisc_run()`。

不带 `TCQ_F_NOLOCK` 的（htb、tbf、prio 等）走下面这条：先把 skb 挂到
`q->defer_list` 这个 llist 上，用 `try_cmpxchg` 无锁入队
（`net/core/dev.c:__dev_xmit_skb`）。

谁 CAS 成功且发现列表原本为空，谁就负责 `spin_lock(root_lock)`，
然后 `llist_del_all()` 把整串取出来处理。





defer_list 有个长度上限 `net_hotdata.qdisc_max_burst`：

```c
// net/core/dev.c:4441-4447
		if (first_n && !defer_count) {
			defer_count = atomic_long_inc_return(&q->defer_count);
			if (unlikely(defer_count > READ_ONCE(net_hotdata.qdisc_max_burst))) {
				kfree_skb_reason(skb, SKB_DROP_REASON_QDISC_BURST_DROP);
				return NET_XMIT_DROP;
			}
		}
```

超过就丢，丢包原因是 `SKB_DROP_REASON_QDISC_BURST_DROP`。
这个上限是为了防止一把锁被压爆——如果 64 个 CPU 同时往一个 qdisc 塞包而
持锁的那个 CPU 还没处理完，defer_list 会无限长。
默认值在 `net/core/hotdata.c:__cacheline_aligned`：

```c
// net/core/hotdata.c:10-26
struct net_hotdata net_hotdata __cacheline_aligned = {
	.offload_base = LIST_HEAD_INIT(net_hotdata.offload_base),
	.gro_normal_batch = 8,

	.netdev_budget = 300,
	/* Must be at least 2 jiffes to guarantee 1 jiffy timeout */
	.netdev_budget_usecs = 2 * USEC_PER_SEC / HZ,

	.tstamp_prequeue = 1,
	.max_backlog = 1000,
	.qdisc_max_burst = 1000,
	.dev_tx_weight = 64,
	.dev_rx_weight = 64,
	.sysctl_max_skb_frags = MAX_SKB_FRAGS,
	.sysctl_skb_defer_max = 128,
	.sysctl_mem_pcpu_rsv = SK_MEMORY_PCPU_RESERVE
};
```

`qdisc_max_burst = 1000`、`dev_tx_weight = 64`（`__qdisc_run` 一轮最多发 64 个包）、
`max_backlog = 1000`（接收侧 backlog 上限）。
这三个数是「内核在软中断里一次干多少活」的旋钮，30 篇会用到 `max_backlog`。

## 29.5 出队：`qdisc_restart` 与 `__qdisc_run`

入队之后要有人把包取出来发给网卡。路径是 `qdisc_restart()` 循环：

```c
// net/sched/sch_generic.c:457-495
static inline bool qdisc_restart(struct Qdisc *q, int *packets, int budget)
{
	spinlock_t *root_lock = NULL;
	struct netdev_queue *txq;
	struct net_device *dev;
	struct sk_buff *skb;
	bool validate;

	/* Dequeue packet */
	skb = dequeue_skb(q, &validate, packets, budget);
	if (unlikely(!skb))
		return false;

	if (!(q->flags & TCQ_F_NOLOCK))
		root_lock = qdisc_lock(q);

	dev = qdisc_dev(q);
	txq = skb_get_tx_queue(dev, skb);

	return sch_direct_xmit(skb, q, dev, txq, root_lock, validate);
}

void __qdisc_run(struct Qdisc *q)
{
	int quota = READ_ONCE(net_hotdata.dev_tx_weight);
	int packets;

	while (qdisc_restart(q, &packets, quota)) {
		quota -= packets;
		if (quota <= 0) {
			if (q->flags & TCQ_F_NOLOCK)
				set_bit(__QDISC_STATE_MISSED, &q->state);
			else
				__netif_schedule(q);

			break;
		}
	}
}
```

`dequeue_skb()`（`net/sched/sch_generic.c:dequeue_skb`）先看 `q->gso_skb`——
那是上一次 `sch_direct_xmit()` 没发完（比如网卡满了、或者分段后只发了一部分）
被重新排队的包，它们优先于 qdisc 自己的队列。
只有 `gso_skb` 空了才调 `q->dequeue()`。

`sch_direct_xmit()` 是真正把包交给驱动的地方：它拿 txq 的锁、
调 `dev_hard_start_xmit()`，驱动返回 `NETDEV_TX_BUSY` 就把包塞回 `gso_skb`。
注意 `validate` 这个出参：它表示这个包还需要过一遍
`validate_xmit_skb()`（30 篇会讲，GSO 分段和校验和卸载在那里做）。

`__qdisc_run()` 的 `quota` 来自 `dev_tx_weight = 64`。

一轮发满 64 个包就停，改成异步继续：无锁 qdisc 置 `__QDISC_STATE_MISSED`，有锁 qdisc 走 `__netif_schedule()` 把 txq 挂到 softnet 的 output_queue 上，等下一次 `net_tx_action()` 软中断再接着发。这个「一次只干 64 个」的限额是为了让出 CPU，不然一个满队列能把软中断占住。

## 29.6 pfifo_fast：默认的那个

```c
// net/sched/sch_generic.c:802-810
#define PFIFO_FAST_BANDS 3

/*
 * Private data for a pfifo_fast scheduler containing:
 *	- rings for priority bands
 */
struct pfifo_fast_priv {
	struct skb_array q[PFIFO_FAST_BANDS];
};
```

三个 band，按 `skb->priority` 映射（`sch_default_prio2band`）：
band 0 放交互式流量（TCP ACK、SSH），band 1 放普通流量，band 2 放批量流量。
出队时严格按 0 → 1 → 2 的顺序，所以高优先级不会被低优先级饿死。

入队函数很直白：

```c
// net/sched/sch_generic.c:818-840
static int pfifo_fast_enqueue(struct sk_buff *skb, struct Qdisc *qdisc,
			      struct sk_buff **to_free)
{
	int band = sch_default_prio2band[skb->priority & TC_PRIO_MAX];
	struct pfifo_fast_priv *priv = qdisc_priv(qdisc);
	struct skb_array *q = band2list(priv, band);
	unsigned int pkt_len = qdisc_pkt_len(skb);
	int err;

	err = skb_array_produce(q, skb);

	if (unlikely(err)) {
		tcf_set_qdisc_drop_reason(skb, QDISC_DROP_OVERLIMIT);

		if (qdisc_is_percpu_stats(qdisc))
			return qdisc_drop_cpu(skb, qdisc, to_free);
		else
			return qdisc_drop(skb, qdisc, to_free);
	}

	qdisc_update_stats_at_enqueue(qdisc, pkt_len);
	return NET_XMIT_SUCCESS;
}
```

`struct skb_array` 是无锁单生产者单消费者环，配套 `skb_array_produce` /`skb_array_consume`。

老文章里这三个 band 是三条 `struct sk_buff_head` 链表，带 spinlock；现在是 per-queue 环，配合 `TCQ_F_NOLOCK | TCQ_F_CPUSTATS`，统计也是 per-CPU 的（`qdisc_drop_cpu` / `qdisc_is_percpu_stats`）。

pfifo_fast 的问题是它**没有丢包策略**：`txqueuelen` 满了就尾部丢包，
队列里堆多少它不管。链路一慢，队列就被填满，排队延迟线性增长——
这就是 bufferbloat 的教科书场景。

## 29.7 fq_codel 与 bufferbloat

`fq_codel` = flow queueing + CoDel。Flow queueing 部分按流（哈希五元组）
各开一条队列，轮转着发（DRR，deficit round robin）；
CoDel 部分给每条流一个独立的丢包判据。

出队逻辑：

```c
// net/sched/sch_fq_codel.c:284-322
static struct sk_buff *__fq_codel_dequeue(struct Qdisc *sch)
{
	struct fq_codel_sched_data *q = qdisc_priv(sch);
	struct sk_buff *skb;
	struct fq_codel_flow *flow;
	struct list_head *head;

begin:
	head = &q->new_flows;
	if (list_empty(head)) {
		head = &q->old_flows;
		if (list_empty(head))
			return NULL;
	}
	flow = list_first_entry(head, struct fq_codel_flow, flowchain);

	if (flow->deficit <= 0) {
		WRITE_ONCE(flow->deficit, flow->deficit + q->quantum);
		list_move_tail(&flow->flowchain, &q->old_flows);
		goto begin;
	}

	skb = codel_dequeue(sch, &sch->qstats.backlog, &q->cparams,
			    &flow->cvars, &q->cstats, qdisc_pkt_len,
			    codel_get_enqueue_time, drop_func, dequeue_func);

	if (!skb) {
		/* force a pass through old_flows to prevent starvation */
		if ((head == &q->new_flows) && !list_empty(&q->old_flows))
			list_move_tail(&flow->flowchain, &q->old_flows);
		else
			list_del_init(&flow->flowchain);
		goto begin;
	}
	qdisc_bstats_update(sch, skb);
	WRITE_ONCE(flow->deficit, flow->deficit - qdisc_pkt_len(skb));

	return skb;
}
```

两个链表 `new_flows` / `old_flows`：新活跃的流放 `new_flows`，发过一轮就挪到 `old_flows` 队尾，优先照顾新流（让短连接和交互式流量先走）。

`deficit` 是这条流这一轮还剩多少字节额度，发完就加 `quantum` 再排到队尾。`codel_dequeue()` 是每条流自己的 CoDel 判据，参数 `&flow->cvars` 是每流独立的。

注意 `codel_dequeue` 的第一个参数是 `sch` 而不是 flow——
CoDel 的 backlog 是整个 qdisc 的，但 `cvars`（丢包状态机）是每流的。
这是 fq_codel 相对单队列 codel 的关键差别：一条流被判定拥塞，
不会连累别的流。

## 29.8 CoDel 的判据：sojourn time、target、interval

CoDel 不看队列长度，只看**排队时间**（sojourn time）。
默认参数：

```c
// include/net/codel_impl.h:54-62
static void codel_params_init(struct codel_params *params)
{
	params->interval = MS2TIME(100);
	params->target = MS2TIME(5);
	params->ce_threshold = CODEL_DISABLED_THRESHOLD;
	params->ce_threshold_mask = 0;
	params->ce_threshold_selector = 0;
	params->ecn = false;
}
```

`target = 5ms`、`interval = 100ms`。判据在 `codel_should_drop()`：

```c
// include/net/codel_impl.h:109-148
static bool codel_should_drop(const struct sk_buff *skb,
			      void *ctx,
			      struct codel_vars *vars,
			      struct codel_params *params,
			      struct codel_stats *stats,
			      codel_skb_len_t skb_len_func,
			      codel_skb_time_t skb_time_func,
			      u32 *backlog,
			      codel_time_t now)
{
	bool ok_to_drop;
	u32 skb_len;

	if (!skb) {
		vars->first_above_time = 0;
		return false;
	}

	skb_len = skb_len_func(skb);
	WRITE_ONCE(vars->ldelay, now - skb_time_func(skb));

	if (unlikely(skb_len > stats->maxpacket))
		WRITE_ONCE(stats->maxpacket, skb_len);

	if (codel_time_before(vars->ldelay, params->target) ||
	    *backlog <= params->mtu) {
		/* went below - stay below for at least interval */
		vars->first_above_time = 0;
		return false;
	}
	ok_to_drop = false;
	if (vars->first_above_time == 0) {
		/* just went above from below. If we stay above
		 * for at least interval we'll say it's ok to drop
		 */
		vars->first_above_time = now + params->interval;
	} else if (codel_time_after(now, vars->first_above_time)) {
		ok_to_drop = true;
	}
	return ok_to_drop;
```

读法：

1. `ldelay = now - skb_time_func(skb)` 就是队头这个包的排队时间。2. 排队时间低于 `target`（5ms），或者队列里只剩不到一个 MTU：不清状态，直接放行。

3. 第一次超标：记下 `first_above_time = now + interval`，**不丢**。4. 从第一次超标算起，持续超标满 `interval`（100ms）还没降下来：开始丢。

为什么要有 100ms 这个窗口？因为一次突发（比如一个 TSO 大包、
一次应用一次性写 1MB）在几毫秒内就能把队列顶过 5ms，
但它自己会很快排空。等满 100ms 还堵着，说明是**持续**拥塞而不是突发。

一旦开始丢，CoDel 进入丢包模式，丢包间隔按 `codel_control_law()`
（`include/net/codel_impl.h` 里 `codel_control_law`）算：
间隔 ∝ 1/sqrt(丢包次数)，丢得越多丢得越密，直到队列排空。
排空之后 `first_above_time` 归零，状态机复位。

`ce_threshold` 是给 ECN 用的：延迟超过这个阈值就在 IP 头打 CE 标记而不是丢包。
默认 `CODEL_DISABLED_THRESHOLD` 是关的，`ecn = false` 也是关的，
所以默认行为是丢包。要用 ECN 得 `tc qdisc change dev eth0 root fq_codel ecn`。

`struct codel_params` 里的 `ce_threshold_selector` / `ce_threshold_mask`
（`codel.h:codel_params`）是后来加的字段，
让 CE 标记可以按 DSCP 选择性生效，老文章里的 `codel_params` 只有
`interval` / `target` / `mtu` / `ecn` 四个。

## 29.9 htb：类与令牌桶

htb（Hierarchical Token Bucket）是「带宽保证 + 借用」的结构：
一棵类树，每个类有自己的 rate（保证带宽）和 ceil（上限），
子类空闲时父类可以把带宽借出去。

入队先分类，再按类的令牌情况决定是入叶子 qdisc 还是直发：

```c
// net/sched/sch_htb.c:625-655
static int htb_enqueue(struct sk_buff *skb, struct Qdisc *sch,
		       struct sk_buff **to_free)
{
	int ret;
	unsigned int len = qdisc_pkt_len(skb);
	struct htb_sched *q = qdisc_priv(sch);
	struct htb_class *cl = htb_classify(skb, sch, &ret);

	if (cl == HTB_DIRECT) {
		/* enqueue to helper queue */
		if (q->direct_queue.qlen < q->direct_qlen) {
			__qdisc_enqueue_tail(skb, &q->direct_queue);
			WRITE_ONCE(q->direct_pkts, q->direct_pkts + 1);
		} else {
			return qdisc_drop(skb, sch, to_free);
		}
	} else if (!cl) {
		if (ret & __NET_XMIT_BYPASS)
			qdisc_qstats_drop(sch);
		__qdisc_drop(skb, to_free);
		return ret;
	} else if ((ret = qdisc_enqueue(skb, cl->leaf.q,
					to_free)) != NET_XMIT_SUCCESS) {
		if (net_xmit_drop_count(ret)) {
			qdisc_qstats_drop(sch);
			WRITE_ONCE(cl->drops, cl->drops + 1);
		}
		return ret;
	} else {
		htb_activate(q, cl);
	}

```

`htb_classify()` 决定包进哪个类：

```c
// net/sched/sch_htb.c:220-244
static struct htb_class *htb_classify(struct sk_buff *skb, struct Qdisc *sch,
				      int *qerr)
{
	struct htb_sched *q = qdisc_priv(sch);
	struct htb_class *cl;
	struct tcf_result res;
	struct tcf_proto *tcf;
	unsigned int hops = 0;
	int result;

	/* allow to select class by setting skb->priority to valid classid;
	 * note that nfmark can be used too by attaching filter fw with no
	 * rules in it
	 */
	if (skb->priority == sch->handle)
		return HTB_DIRECT;	/* X:0 (direct flow) selected */
	cl = htb_find(skb->priority, sch);
	if (cl) {
		if (cl->level == 0)
			return cl;
		/* Start with inner filter chain if a non-leaf class is selected */
		tcf = rcu_dereference_bh(cl->filter_list);
	} else {
		tcf = rcu_dereference_bh(q->filter_list);
	}
```

三条路：`skb->priority` 恰好等于 qdisc handle 时直发（`HTB_DIRECT`）；
`skb->priority` 能直接查到叶子类就用它；
否则挂 filter 链，由 `tcf_classify_qdisc()` 一层层往下走。

`hops` 这个变量是防环的：filter 里可以用 `goto` 动作跳到另一个类，
htb 限制跳的次数，超过就放弃分类。分不到类的包（`cl == NULL`）直接丢，
并把 `__NET_XMIT_BYPASS` 标志带回给调用方。

htb 的限速靠令牌桶：每个类有 `rate` 和 `ceil` 两个速率，
`htb_accnt_tokens()` 按经过的时间往桶里补令牌，出队时扣掉。
令牌不够时类被标记为 throttled，包留在叶子 qdisc 里，
由 `qdisc_watchdog` 定时器在令牌够了的时候重新调度。

## 29.10 tbf 与 police：两种限速

限速有两条路：qdisc 层面的 tbf，和 action 层面的 police。

tbf 的核心是 `tbf_dequeue()` 里那段令牌计算：

```c
// net/sched/sch_tbf.c:294-306
		now = ktime_get_ns();
		toks = min_t(s64, now - q->t_c, q->buffer);

		if (tbf_peak_present(q)) {
			ptoks = toks + q->ptokens;
			if (ptoks > q->mtu)
				ptoks = q->mtu;
			ptoks -= (s64) psched_l2t_ns(&q->peak, len);
		}
		toks += q->tokens;
		if (toks > q->buffer)
			toks = q->buffer;
		toks -= (s64) psched_l2t_ns(&q->rate, len);
```

`q->t_c` 是上次出队的时间戳，`now - q->t_c` 是攒了多久的令牌。
`q->buffer` 是桶深（`tc qdisc add ... tbf rate 1mbit burst 32kbit` 里的 burst）。

`psched_l2t_ns(&q->rate, len)` 把「这个包有多少字节」换算成
「按 rate 要花多少纳秒」，扣掉之后 `toks >= 0` 才允许发。

`ptoks` 是 peak rate 的第二层桶，配置了 `peakrate` 才启用。
两层的 `toks|ptoks` 要同时非负才能发（`net/sched/sch_tbf.c:tbf_dequeue`）。

令牌不够时 `qdisc_watchdog_schedule_ns()` 定时器被排上，
到点重新调度出队（`net/sched/sch_tbf.c:tbf_dequeue`）。
tbf 底下还能挂一个子 qdisc（`q->qdisc`），决定桶里有令牌时先发谁。

police 是 action，挂在 filter 上，粒度是「匹配到的包」：

```c
// net/sched/act_police.c:252-281
TC_INDIRECT_SCOPE int tcf_police_act(struct sk_buff *skb,
				     const struct tc_action *a,
				     struct tcf_result *res)
{
	struct tcf_police *police = to_police(a);
	s64 now, toks, ppstoks = 0, ptoks = 0;
	struct tcf_police_params *p;
	int ret;

	tcf_lastuse_update(&police->tcf_tm);
	bstats_update(this_cpu_ptr(police->common.cpu_bstats), skb);

	p = rcu_dereference_bh(police->params);
	ret = p->action;

	if (p->tcfp_ewma_rate) {
		struct gnet_stats_rate_est64 sample;

		if (!gen_estimator_read(&police->tcf_rate_est, &sample) ||
		    sample.bps >= p->tcfp_ewma_rate)
			goto inc_overlimits;
	}

	if (tcf_police_mtu_check(skb, p->tcfp_mtu)) {
		if (!p->rate_present && !p->pps_present) {
			ret = p->tcfp_result;
			goto end;
		}

		now = ktime_get_ns();
```

和 tbf 的差别：

| | tbf（qdisc） | police（action） |
| --- | --- | --- |
| 作用对象 | 整个队列 | 匹配某条 filter 的包 |
| 超限行为 | 留在队列里等令牌 | 直接丢（或 `conform-exceed` 指定的动作） |
| 能否和分类组合 | 底下可挂子 qdisc | 本身就是 filter 的一部分 |
| 统计 | qdisc 的 overlimits | action 的 overlimits |

`tcfp_ewma_rate` 和 `pps_present` 是后来的字段：前者是「按指数滑动平均速率超限也丢」，
后者支持按包率（pps）而不只是字节率限速。老文章里 police 只有 `rate` / `burst` 两个维度。

一个 600 B 的包到来时，桶里只有 400 B。[令牌不足时](/labs/linux-kernel/#tokens)让同一个包分别经过整形器和配置为丢弃的监管动作。

## 29.11 filter：u32 / flower / bpf 怎么分类

filter 挂在 qdisc 或类上，结构是 `struct tcf_proto`，
每个 `tcf_proto` 有一个 `ops->classify`：

```c
// include/net/sch_generic.h:358-367
struct tcf_proto_ops {
	struct list_head	head;
	char			kind[IFNAMSIZ];

	int			(*classify)(struct sk_buff *,
					    const struct tcf_proto *,
					    struct tcf_result *);
	int			(*init)(struct tcf_proto*);
	void			(*destroy)(struct tcf_proto *tp, bool rtnl_held,
					   struct netlink_ext_ack *extack);
```

三种常用的分类器：

```c
// net/sched/cls_flower.c:320-346
TC_INDIRECT_SCOPE int fl_classify(struct sk_buff *skb,
				  const struct tcf_proto *tp,
				  struct tcf_result *res)
{
	struct cls_fl_head *head = rcu_dereference_bh(tp->root);
	bool post_ct = qdisc_skb_cb(skb)->post_ct;
	u16 zone = tc_skb_cb(skb)->zone;
	struct fl_flow_key skb_key;
	struct fl_flow_mask *mask;
	struct cls_fl_filter *f;

	list_for_each_entry_rcu(mask, &head->masks, list) {
		flow_dissector_init_keys(&skb_key.control, &skb_key.basic);
		fl_clear_masked_range(&skb_key, mask);

		skb_flow_dissect_meta(skb, &mask->dissector, &skb_key);
		/* skb_flow_dissect() does not set n_proto in case an unknown
		 * protocol, so do it rather here.
		 */
		skb_key.basic.n_proto = skb_protocol(skb, false);
		skb_flow_dissect_tunnel_info(skb, &mask->dissector, &skb_key);
		skb_flow_dissect_ct(skb, &mask->dissector, &skb_key,
				    fl_ct_info_to_flower_map,
				    ARRAY_SIZE(fl_ct_info_to_flower_map),
				    post_ct, zone);
		skb_flow_dissect_hash(skb, &mask->dissector, &skb_key);
		skb_flow_dissect(skb, &mask->dissector, &skb_key,
```

flower 走的是 `skb_flow_dissect()`：把包头拆成一个 `fl_flow_key`，再和预编译好的 mask 比。

`skb_flow_dissect_ct()` 让 flower 能匹配 conntrack 状态（`ct state +trk` 这类条件），`post_ct` 决定是在 conntrack 之前还是之后取状态。这一层是 flower 比 u32 好用的原因：它认识协议字段，u32 只认识偏移量。

u32 的做法完全不同，它是按偏移量在包头里抠 4 字节做掩码比较，
用一棵哈希树组织规则（`net/sched/cls_u32.c:u32_classify`）。
它什么协议都能匹配（包括二层），代价是规则写起来容易错位。

bpf 分类器把决定权交给一段 BPF 程序：

```c
// net/sched/cls_bpf.c:81-98
TC_INDIRECT_SCOPE int cls_bpf_classify(struct sk_buff *skb,
				       const struct tcf_proto *tp,
				       struct tcf_result *res)
{
	struct cls_bpf_head *head = rcu_dereference_bh(tp->root);
	bool at_ingress = skb_at_tc_ingress(skb);
	struct cls_bpf_prog *prog;
	int ret = -1;

	list_for_each_entry_rcu(prog, &head->plist, link) {
		int filter_res;

		qdisc_skb_cb(skb)->tc_classid = prog->res.classid;

		if (tc_skip_sw(prog->gen_flags)) {
			filter_res = prog->exts_integrated ? TC_ACT_UNSPEC : 0;
		} else if (at_ingress) {
			/* It is safe to push/pull even if skb_shared() */
```

`tc_skip_sw()` 表示这条规则被 offload 到硬件了，软件侧跳过。
`at_ingress` 决定要不要先把 skb 线性化（ingress 上 skb 可能是非线性 frag）。
BPF 程序的返回值就是 `TC_ACT_*`，能直接丢包、redirect、或者返回 classid。

分类的公共骨架在 `__tcf_classify()`，它管两件别的事：filter 链的串联和 reclassify 上限。

```c
// net/sched/cls_api.c:1727-1743
static inline int __tcf_classify(struct sk_buff *skb,
				 const struct tcf_proto *tp,
				 const struct tcf_proto *orig_tp,
				 struct tcf_result *res,
				 bool compat_mode,
				 struct tcf_exts_miss_cookie_node *n,
				 int act_index,
				 u32 *last_executed_chain)
{
#ifdef CONFIG_NET_CLS_ACT
	const int max_reclassify_loop = 16;
	const struct tcf_proto *first_tp;
	int limit = 0;

reclassify:
#endif
	for (; tp; tp = rcu_dereference_bh(tp->next)) {
```

`max_reclassify_loop = 16` 是个硬上限：filter 里 `action goto chain` 可以跳链，
两个链互相跳就成环了。

```c
// net/sched/cls_api.c:1803-1818
#ifdef CONFIG_NET_CLS_ACT
reset:
	if (unlikely(limit++ >= max_reclassify_loop)) {
		net_notice_ratelimited("%u: reclassify loop, rule prio %u, protocol %02x\n",
				       tp->chain->block->index,
				       tp->prio & 0xffff,
				       ntohs(tp->protocol));
		tcf_set_drop_reason(skb,
				    SKB_DROP_REASON_TC_RECLASSIFY_LOOP);
		return TC_ACT_SHOT;
	}

	tp = first_tp;
	goto reclassify;
#endif
}
```

超过 16 次就丢包，丢包原因是 `SKB_DROP_REASON_TC_RECLASSIFY_LOOP`，
同时 `net_notice_ratelimited` 打一行日志。
看到这行日志基本可以确定是 filter 的 `goto` 写成了环。

## 29.12 为什么换 qdisc 会改延迟

把上面几节串起来，延迟的来源就清楚了。

一个包从 `__dev_queue_xmit` 到网卡，路上花的时间是：

```
排队时间（qdisc 里） + 驱动处理 + 链路传输
```

后两项由硬件和链路决定，换 qdisc 改不了。qdisc 改的是第一项。

pfifo_fast 的队列长度上限是 `txqueuelen`（默认 1000 个包）。
1Gbps 链路上 1000 个 1500 字节的包 = 12ms 排队延迟；
链路降到 10Mbps，同一个队列就是 1.2 秒。这就是 bufferbloat：
队列不丢包也不限速，只是把包攒着，延迟随队列长度线性增长。

fq_codel 不看长度看时间：队头排队超过 5ms 且持续 100ms 就开始丢，
把队列稳在「够用但不深」的水位。同时它按流隔离，
一条大流量流把自己的队列填满，别的流的包还在各自的队列里排前面。

所以换 qdisc 的效果是：

- pfifo_fast → fq_codel：队列深度从「按包数」变成「按时间」，
  轻载时延迟几乎不变，拥塞时延迟从几十毫秒掉到几毫秒。
- 加 tbf 限速：包在 qdisc 里等令牌，延迟被 rate 和 burst 决定，
  burst 配大了延迟就大（桶深 = 最大突发 = 最大等待）。
- htb：每个类有独立队列，类之间不互相挤，
  但同一类内部还是靠它挂的叶子 qdisc（通常是 fq_codel 或 pfifo）。

一个反直觉的推论：**把 `txqueuelen` 调小能降延迟，但它降的是上限不是均值**，
而且太小会在突发时丢包。真正该调的是 qdisc 类型和 CoDel 的 target/interval。

## 29.13 观察与验证

```bash
# 当前网卡上挂了什么 qdisc
tc qdisc show dev eth0
tc -s qdisc show dev eth0
```

`-s` 给出 `backlog`（当前队列字节数）、`qlen`（包数）、
`dropped` / `overlimits` / `requeues` 三个计数。
`overlimits` 在 tbf 上表示令牌不够被限速的次数，在 htb 上是类被 throttle 的次数。

```bash
# 每一层的类树和 filter
tc -s class show dev eth0
tc filter show dev eth0 root
```

```bash
# 排队时间：入队到出队的间隔
sudo bpftrace -e '
tracepoint:qdisc:qdisc_enqueue { @[str(args->qdisc)] = nsecs; }
tracepoint:qdisc:qdisc_dequeue /@[str(args->qdisc)]/ {
  @sojourn = hist((nsecs - @[str(args->qdisc)]) / 1000000); }
'
```

这个直方图就是 CoDel 眼里的 `ldelay`。`fq_codel` 的 `target` 是 5ms，
所以直方图应该集中在 5ms 以下；`pfifo_fast` 拥塞时会出现长尾。

```bash
# 换 qdisc 前后对比（先记基线）
tc qdisc replace dev eth0 root fq_codel
ping -c 100 -i 0.01 10.0.0.1
```

配合 `iperf3` 打满链路再 ping，能直接看到 bufferbloat 的差别：
pfifo_fast 下 ping 的 RTT 会从几毫秒涨到几十上百毫秒，
fq_codel 下基本不动。

```bash
# 丢包原因
sudo bpftrace -e 'tracepoint:skb:kfree_skb { @[args->location] = count(); }'
```

`QDISC_DROP_OVERLIMIT`、`SKB_DROP_REASON_QDISC_BURST_DROP`、
`SKB_DROP_REASON_TC_RECLASSIFY_LOOP` 这几个原因分别对应 29.6、29.4、29.11。

## 29.14 v7.4 相对老文章的改动

| 老文章里通常这么写 | 现在（本树 `v7.4.0-rc3`）实际是 |
| --- | --- |
| `pfifo_fast` 的三个 band 是三条 `struct sk_buff_head` 链表 | `struct skb_array q[PFIFO_FAST_BANDS]`，无锁环（`net/sched/sch_generic.c:pfifo_fast_priv`） |
| pfifo_fast 需要 root lock | `.static_flags = TCQ_F_NOLOCK \| TCQ_F_CPUSTATS`（`net/sched/sch_generic.c:pfifo_fast_ops`） |
| `qdisc_enqueue(skb, sch)` | `qdisc_enqueue(skb, sch, to_free)`，丢包交给调用方统一释放（`include/net/sch_generic.h:sk_buff`） |
| qdisc 只有「有锁」一条发送路径 | `TCQ_F_NOLOCK` 走 bypass 快路径，否则走 `defer_list` 无锁入队 + 上限 `qdisc_max_burst`（`net/core/dev.c:__dev_xmit_skb`） |
| `struct codel_params` 只有 `interval`/`target`/`mtu`/`ecn` | 多了 `ce_threshold` / `ce_threshold_selector` / `ce_threshold_mask`（`include/net/codel_impl.h:interval`） |
| police 只能按字节率限速 | `tcfp_ewma_rate` 支持按 EWMA 速率超限丢包，`pps_present` 支持按包率限速（`net/sched/act_police.c:tcf_police_act`） |
| filter `goto` 跳链没有硬上限的说法 | `max_reclassify_loop = 16`，超限丢包并打 `reclassify loop` 日志（`net/sched/cls_api.c:__tcf_classify`、`net/sched/cls_api.c:max_reclassify_loop`） |
| 「默认 qdisc 是 pfifo_fast」 | 编译期 `CONFIG_DEFAULT_NET_SCH` 决定，运行期 `/proc/sys/net/core/default_qdisc` 只能改之后新建的网卡（`net/sched/sch_api.c:sch_default_qdisc`） |

## 29.15 下一章

这一篇讲的是包**离开协议栈之后**怎么排队。数据面上还有一层可编程的钩子
没展开——eBPF 与 XDP，见下一篇
[30 eBPF 与 XDP：内核可编程数据面](./30-eBPF与XDP-内核可编程数据面.md)。

skb 的内存与缓冲区账（占多少内存、TSO/GRO 在哪一步拆包并包）这条线后续会补上。
现在也可以回到 [Linux 源码路线总览](/learning/linux-kernel/)，按顺序继续读下一个合集。
