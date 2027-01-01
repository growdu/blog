---
description: "跟一个 IPv4 包走完 netfilter 的五个钩子：钩子表怎么排优先级、iptables 与 nftables 各自落在内核哪一行、conntrack 状态表怎么挂在钩子上、表满时丢的到底是哪个包。"
---

# netfilter 钩子与 conntrack

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | netfilter 五个钩子的调用点与优先级、iptables 与 nftables 在内核里的落点、conntrack 状态表与 NAT 的依赖关系、conntrack 表满时的丢包路径；代码与行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`） | 2026-12-07 |

> 目标：读完能回答——一个包从网卡进来到出去，中间被哪几个钩子拦过、谁先谁后；`iptables -A` 那条规则在内核里是哪段代码在跑；`conntrack -L` 里那些状态位各自什么时候被置上；为什么关掉 conntrack 之后 NAT 规则会失效；`nf_conntrack: table full` 出现时丢的是哪个包。
>
> 行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`）。

## 28.1 这篇讲什么、不讲什么

前面第 09 篇把一次 `sendto` 从用户态跟到了网卡，中间隔着 socket、TCP、IP 三层。
那一篇在 `ip_output` 附近留了个口子：包在 IP 层会被几个固定位置「拦一下」，
拦它的东西就是 netfilter。

这篇只讲 IPv4 那一套（`NFPROTO_IPV4`）。IPv6 的钩子编号和注册方式同构，
差别在 `net->nf.hooks_ipv6[]` 这个数组上，不另开一篇。
也不讲 `iptables` 命令的语法、`nft` 的语法、ebtables、arptables——
那些是「怎么用」，这条线讲的是「内核里为什么这样表现」。

要看的三件事：钩子框架本身（谁注册、谁先跑、裁决有几种）、
两套用户态前端在内核里的落点（`ipt_do_table` 与 `nft_do_chain`）、
conntrack 这张状态表怎么靠钩子活下来。

## 28.2 五个钩子在哪一行被调用

钩子不是回调链表，是**协议栈代码里写死的五个位置**。
`enum nf_inet_hooks` 给出编号，协议栈在固定的地方拿编号去查表：

```c
// include/uapi/linux/netfilter.h:42-50
enum nf_inet_hooks {
	NF_INET_PRE_ROUTING,
	NF_INET_LOCAL_IN,
	NF_INET_FORWARD,
	NF_INET_LOCAL_OUT,
	NF_INET_POST_ROUTING,
	NF_INET_NUMHOOKS,
	NF_INET_INGRESS = NF_INET_NUMHOOKS,
};
```

注意 `NF_INET_INGRESS` 是**借用** `NF_INET_NUMHOOKS` 这个下标的。
老文章里一般只列五个钩子，`NF_INET_INGRESS` 是后来加的第六个位置，
它不在 IP 层，而在 tc 的 ingress 钩子上（`include/uapi/linux/netfilter.h:nf_dev_hooks`）。

五个位置在 IPv4 里的调用点是：

| 钩子 | 调用点 | 源码 |
| --- | --- | --- |
| `NF_INET_PRE_ROUTING` | `ip_rcv()` 做完 IP 头校验、还没查路由 | `net/ipv4/ip_input.c:ip_rcv` |
| `NF_INET_LOCAL_IN` | `ip_local_deliver()`，路由判决是「给本机」 | `net/ipv4/ip_input.c:ip_local_deliver` |
| `NF_INET_FORWARD` | `ip_forward()`，路由判决是「转发」 | `net/ipv4/ip_forward.c:ip_forward` |
| `NF_INET_LOCAL_OUT` | `__ip_local_out()`，本机发出的包刚过路由 | `net/ipv4/ip_output.c:__ip_local_out` |
| `NF_INET_POST_ROUTING` | `ip_output()`，包要交给邻居子系统之前 | `net/ipv4/ip_output.c:ip_output` |

拿 `ip_rcv()` 看一眼调用长什么样：

```c
// net/ipv4/ip_input.c:603-615
int ip_rcv(struct sk_buff *skb, struct net_device *dev, struct packet_type *pt,
	   struct net_device *orig_dev)
{
	struct net *net = dev_net(dev);

	skb = ip_rcv_core(skb, net);
	if (skb == NULL)
		return NET_RX_DROP;

	return NF_HOOK(NFPROTO_IPV4, NF_INET_PRE_ROUTING,
		       net, NULL, skb, dev, NULL,
		       ip_rcv_finish);
}
```

`NF_HOOK` 最后一个参数 `ip_rcv_finish` 是**钩子全放行之后要接着跑的那个函数**。
这一点很关键：钩子不是在旁边看着，而是插在 `ip_rcv_core` 和 `ip_rcv_finish` 之间，
谁都可以让 `ip_rcv_finish` 永远不被调用（丢包），或者让包被 `NF_STOLEN` 拿走。

`LOCAL_OUT` 那一处用的不是 `NF_HOOK` 而是 `nf_hook` 本身
（`net/ipv4/ip_output.c:output`），`POST_ROUTING` 用的是 `NF_HOOK_COND`
（`net/ipv4/ip_output.c:ip_output`）——后者多一个条件参数，
`IPSKB_REROUTED` 置位时直接跳过钩子，避免二次经过同一套规则。

一个包实际走哪几个钩子，取决于路由判决：

```mermaid
flowchart TD
  A[网卡收到包] --> B[PRE_ROUTING]
  B --> C{路由判决}
  C -->|给本机| D[LOCAL_IN]
  C -->|转发| E[FORWARD]
  D --> F[本机协议栈上层]
  E --> G[POST_ROUTING]
  G --> H[邻居子系统 / 网卡发出]
  I[本机应用发包] --> J[LOCAL_OUT]
  J --> G
```

转发路径是 4 个钩子（PRE_ROUTING、FORWARD、POST_ROUTING，加上 ingress 那一层另算），本机收是 2 个（PRE_ROUTING、LOCAL_IN），本机发是 2 个（LOCAL_OUT、POST_ROUTING）。

`iptables` 的 `-t nat` 之所以分成 `PREROUTING` / `POSTROUTING` 两条链，就是这张图决定的：目的地址改写必须在查路由之前做，源地址改写必须在查完之后做。

## 28.3 钩子表本身：一个数组加一次优先级排序

注册一个钩子用 `struct nf_hook_ops`。老文章贴这个结构体的时候一般只有 8 个字段，
这棵树多了一个 `hook_ops_type`：

```c
// include/linux/netfilter.h:99-112
struct nf_hook_ops {
	struct list_head	list;
	struct rcu_head		rcu;

	/* User fills in from here down. */
	nf_hookfn		*hook;
	struct net_device	*dev;
	void			*priv;
	u8			pf;
	enum nf_hook_ops_type	hook_ops_type:8;
	unsigned int		hooknum;
	/* Hooks are ordered in ascending priority. */
	int			priority;
};
```

`hook_ops_type` 的取值在 `include/linux/netfilter.h:nf_hook_ops_type`：
`NF_HOOK_OP_NF_TABLES`、`NF_HOOK_OP_BPF`、`NF_HOOK_OP_NFT_FT`、`NF_HOOK_OP_NAT`。
它让旁路代码（BPF 程序、硬件 offload）能判断「钩子是谁装的」，
卸载模块时也不必扫描整张表。

注册进去之后，钩子并不是挂在链表上，而是被**压平成一个数组**，
`struct nf_hook_entries` 里的 `hooks[]` 按 `priority` 升序排好，
执行时就是一个 `for` 循环，没有任何链表遍历。
`nf_hook_entries_grow()` 负责这次排序插入：

```c
// net/netfilter/core.c:133-167
	new = allocate_hook_entries_size(alloc_entries);
	if (!new)
		return ERR_PTR(-ENOMEM);

	new_ops = nf_hook_entries_get_hook_ops(new);

	i = 0;
	nhooks = 0;
	while (i < old_entries) {
		if (orig_ops[i] == &dummy_ops) {
			++i;
			continue;
		}

		if (inserted || reg->priority > orig_ops[i]->priority) {
			new_ops[nhooks] = (void *)orig_ops[i];
			new->hooks[nhooks] = old->hooks[i];
			i++;
		} else {
			new_ops[nhooks] = (void *)reg;
			new->hooks[nhooks].hook = reg->hook;
			new->hooks[nhooks].priv = reg->priv;
			inserted = true;
		}
		nhooks++;
	}

	if (!inserted) {
		new_ops[nhooks] = (void *)reg;
		new->hooks[nhooks].hook = reg->hook;
		new->hooks[nhooks].priv = reg->priv;
	}

	return new;
}
```

那个 `if (inserted || reg->priority > orig_ops[i]->priority)`
就是排序规则：同优先级的先来者排在前面，所以**同优先级按注册顺序执行**。
这也是为什么 conntrack 的 `NF_IP_PRI_CONNTRACK` 必须是一个明确的小负数，
而不能靠「谁先加载谁先跑」。

数组是 RCU 替换的：注册时分配新数组、填好、再 `rcu_assign_pointer`，
正在跑的包继续用旧数组，读侧全程在 `rcu_read_lock()` 里。
代价是每次注册/注销都要整表重排，但对读路径没有锁。

`CONFIG_DEBUG_MISC` 打开时，`hooks_validate()`（`net/netfilter/core.c:hooks_validate`）
会在替换前逐个核对新数组的顺序，顺序不对就 `WARN_ON`。
调试钩子顺序问题的时候，先把 `CONFIG_DEBUG_MISC` 打开，比读代码快。

## 28.4 nf_hook 的快路径：没注册钩子时几乎零成本

`nf_hook()` 是个 inline 函数，参数多到看起来吓人，但它的关键是开头那几行：

```c
// include/linux/netfilter.h:242-247
#ifdef CONFIG_JUMP_LABEL
	if (__builtin_constant_p(pf) &&
	    __builtin_constant_p(hook) &&
	    !static_key_false(&nf_hooks_needed[pf][hook]))
		return 1;
#endif
```

`nf_hooks_needed[pf][hook]` 是一个 **static key**（jump label）。某个位置一个钩子都没注册时，这个 key 是 false，分支被替换成一条 `nop`，整个 `nf_hook()` 退化成「直接返回 1」。

这就是为什么一台没跑防火墙的机器，开着 `CONFIG_NETFILTER` 也不该有可测量的收包开销——不是因为代码跑得快，而是因为代码根本不跑。

一旦这个位置有钩子，key 变 true，分支跳到慢路径：

```c
// include/linux/netfilter.h:274-281
	if (hook_head) {
		struct nf_hook_state state;

		nf_hook_state_init(&state, hook, pf, indev, outdev,
				   sk, net, okfn);

		ret = nf_hook_slow(skb, &state, hook_head, 0);
	}
```

`nf_hook_state` 把「这个包此刻在哪、属于谁」打包传给每个钩子
（`include/linux/netfilter.h:hook`）：`hook` 编号、`pf`、
`in`/`out` 两个 net_device、`sk`（本机发出的包才有）、`net` 命名空间，
以及 `okfn`——钩子裁决放行后要调用的后续函数。

`state->net` 是 netns 维度隔离的根：每个 netns 有自己的一套 `hooks_ipv4[]`，
所以容器里的 iptables 规则和宿主机互不影响。

## 28.5 nf_hook_slow：四种裁决

真正跑钩子的是 `nf_hook_slow()`，一个朴素的数组遍历加 switch：

```c
// net/netfilter/core.c:624-659
/* Returns 1 if okfn() needs to be executed by the caller,
 * -EPERM for NF_DROP, 0 otherwise.  Caller must hold rcu_read_lock. */
int nf_hook_slow(struct sk_buff *skb, struct nf_hook_state *state,
		 const struct nf_hook_entries *e, unsigned int s)
{
	unsigned int verdict;
	int ret;

	for (; s < e->num_hook_entries; s++) {
		verdict = nf_hook_entry_hookfn(&e->hooks[s], skb, state);
		switch (verdict & NF_VERDICT_MASK) {
		case NF_ACCEPT:
			break;
		case NF_DROP:
			kfree_skb_reason(skb,
					 SKB_DROP_REASON_NETFILTER_DROP);
			ret = NF_DROP_GETERR(verdict);
			if (ret == 0)
				ret = -EPERM;
			return ret;
		case NF_QUEUE:
			ret = nf_queue(skb, state, s, verdict);
			if (ret == 1)
				continue;
			return ret;
		case NF_STOLEN:
			return NF_DROP_GETERR(verdict);
		default:
			WARN_ON_ONCE(1);
			return 0;
		}
	}

	return 1;
}
EXPORT_SYMBOL(nf_hook_slow);
```

四种裁决的含义要分清：

- `NF_ACCEPT`：这个钩子没意见，继续跑下一个钩子。
- `NF_DROP`：包在这里被 `kfree_skb_reason()` 释放，后续钩子和 `okfn` 都不再执行。
  `SKB_DROP_REASON_NETFILTER_DROP` 会进 drop reason 统计，
  用 `perf trace` 或 `bpftrace` 追 `kfree_skb_reason` 能直接看到丢在哪个钩子上。
- `NF_QUEUE`：交给用户态（`NFQUEUE`）。`nf_queue()` 返回 1 表示「已排队，
  这个包在内核里的处理到此为止」，循环 `continue` 只是为了让返回值走统一出口。
- `NF_STOLEN`：钩子把包拿走了（典型是 `nfnetlink_queue`、conntrack helper 改写、
  或者 BPF `redirect`）。包没被释放，但也不该继续走——返回 `NF_DROP_GETERR(verdict)`，
  默认是 0，调用方看到 0 就不调 `okfn`。

`verdict & NF_VERDICT_MASK` 这个掩码是给 `NF_QUEUE` 用的：
高 16 位可以塞 queue 编号，低位才是裁决本身。

`nf_hook_slow()` 的返回值语义写在函数头的注释里：
1 表示「调用方该接着跑 `okfn`」，`-EPERM` 表示丢包，0 表示别的钩子已经处理掉了。
这段注释是理解 netfilter 返回值最快的地方，比翻 `NF_HOOK` 宏的定义省事。

## 28.6 优先级是一张全局约定表

优先级不是随便定的数，`include/uapi/linux/netfilter_ipv4.h` 里有一张全行业约定的表：

```c
// include/uapi/linux/netfilter_ipv4.h:29-45
enum nf_ip_hook_priorities {
	NF_IP_PRI_FIRST = __KERNEL_INT_MIN,
	NF_IP_PRI_RAW_BEFORE_DEFRAG = -450,
	NF_IP_PRI_CONNTRACK_DEFRAG = -400,
	NF_IP_PRI_RAW = -300,
	NF_IP_PRI_SELINUX_FIRST = -225,
	NF_IP_PRI_CONNTRACK = -200,
	NF_IP_PRI_MANGLE = -150,
	NF_IP_PRI_NAT_DST = -100,
	NF_IP_PRI_FILTER = 0,
	NF_IP_PRI_SECURITY = 50,
	NF_IP_PRI_NAT_SRC = 100,
	NF_IP_PRI_SELINUX_LAST = 225,
	NF_IP_PRI_CONNTRACK_HELPER = 300,
	NF_IP_PRI_CONNTRACK_CONFIRM = __KERNEL_INT_MAX,
	NF_IP_PRI_LAST = __KERNEL_INT_MAX,
};
```

这张表的排序本身就是一条设计说明：

1. `RAW`（-300）在 `CONNTRACK`（-200）之前 —— `raw` 表的 `NOTRACK` 目标能赶在
   conntrack 之前把包标成 untracked，代价是这条连接后面的 NAT、状态匹配全部失效。
2. `NAT_DST`（-100）在 `FILTER`（0）之前 —— 目的地址先改写，过滤规则看到的
   就是改写后的目的地址。这就是 `DNAT` 必须在 `PREROUTING` 做、
   而 `-t nat` 的 `PREROUTING` 链和 `-t filter` 的 `INPUT`/`FORWARD` 链能配合的原因。
3. `NAT_SRC`（100）在 `FILTER` 之后 —— 源地址改写不影响过滤决策。
4. `CONNTRACK_CONFIRM`（`__KERNEL_INT_MAX`）在最后 —— conntrack 条目必须等包
   真正走完全程才进哈希表，避免半路被丢掉的包留下垃圾条目。

`NF_IP_PRI_CONNTRACK_CONFIRM` 和 `NF_IP_PRI_LAST` 都是 `__KERNEL_INT_MAX`，
这两个值相同意味着 confirm 钩子和「最后」是同一个位置，
实际上没有任何模块会注册在 `NF_IP_PRI_LAST`。

## 28.7 iptables 落在 `ipt_do_table`

`iptables` 规则不下沉成一段段代码，它被编译成一张 `struct ipt_entry` 数组，
挂在 `xt_table` 上；每条链上的 hook 函数都是同一个 `ipt_do_table()`，
靠 `priv` 区分是哪张表（filter / nat / mangle / raw）。

```c
// net/ipv4/netfilter/ip_tables.c:221-241
/* Returns one of the generic firewall policies, like NF_ACCEPT. */
unsigned int
ipt_do_table(void *priv,
	     struct sk_buff *skb,
	     const struct nf_hook_state *state)
{
	const struct xt_table *table = priv;
	unsigned int hook = state->hook;
	static const char nulldevname[IFNAMSIZ] __attribute__((aligned(sizeof(long))));
	const struct iphdr *ip;
	/* Initializing verdict to NF_DROP keeps gcc happy. */
	unsigned int verdict = NF_DROP;
	const char *indev, *outdev;
	const void *table_base;
	struct ipt_entry *e, **jumpstack;
	unsigned int stackidx, cpu;
	const struct xt_table_info *private;
	struct xt_action_param acpar;
	unsigned int addend;

	/* Initialization */
```

几个细节值得记：

- `verdict` 初始化成 `NF_DROP`。老文章常写「默认策略在链尾决定」，
  实际代码里这是为了让编译器不报「可能未初始化」，真正的默认策略在链尾的
  `xt_standard_target` 里。
- `jumpstack` 是**每 CPU 的一小段栈**，用来实现用户自定义链的跳转和返回。
  它不是递归，深度有上限，所以「链套链」不会把内核栈打爆。
- `addend = xt_write_recseq_begin()` 配合 `private = READ_ONCE(table->private)`
  拿表内容。这是 seqlock 的写侧计数，规则替换期间读侧能察觉并重试。

规则匹配的主循环在 `net/ipv4/netfilter/ip_tables.c:ipt_do_table`。
它的骨架是「先 `ip_packet_match()` 比 IP 头五元组，再逐个 `xt_ematch_foreach()`
跑扩展 match，最后取 target」：

```c
// net/ipv4/netfilter/ip_tables.c:282-300（节选，省略了中间几行）
		WARN_ON(!e);
		if (!ip_packet_match(ip, indev, outdev,
		    &e->ip, acpar.fragoff)) {
 no_match:
			e = ipt_next_entry(e);
			continue;
		}

		xt_ematch_foreach(ematch, e) {
			acpar.match     = ematch->u.kernel.match;
			acpar.matchinfo = ematch->data;
			if (!acpar.match->match(skb, &acpar))
				goto no_match;
		}

		counter = xt_get_this_cpu_counter(&e->counters);
		ADD_COUNTER(*counter, skb->len, 1);
```

`no_match` 是个函数内的 goto 标签，match 失败和 target 返回 `XT_CONTINUE`
都跳到这里。计数器是 per-CPU 的（`xt_get_this_cpu_counter`），
所以 `iptables -vL` 看到的包数是各 CPU 求和，规则更新时会有短暂的统计不一致。

一句话：iptables 的性能成本 = 钩子数 × 规则数 × 每条规则的 match 次数。
`iptables -L` 有几千条规则时，`ipt_do_table()` 就是热点函数，
用 `perf top` 能直接看到它占满软中断。

## 28.8 nftables 落在 `nft_do_chain`

nftables 换了模型：规则不编译成定长结构体数组，而是编译成**字节码 blob**，
每条规则是一串表达式（`nft_expr`）加一个 `struct nft_rule_dp` 头，
解释执行：

```c
// net/netfilter/nf_tables_core.c:249-292
unsigned int
nft_do_chain(struct nft_pktinfo *pkt, void *priv)
{
	const struct nft_chain *chain = priv, *basechain = chain;
	const struct net *net = nft_net(pkt);
	const struct nft_expr *expr, *last;
	const struct nft_rule_dp *rule;
	struct nft_regs regs;
	unsigned int stackptr = 0;
	struct nft_jumpstack jumpstack[NFT_JUMP_STACK_SIZE];
	bool genbit = READ_ONCE(net->nft.gencursor);
	struct nft_rule_blob *blob;
	struct nft_traceinfo info;

	info.trace = false;
	if (static_branch_unlikely(&nft_trace_enabled))
		nft_trace_init(&info, pkt, basechain);
do_chain:
	if (genbit)
		blob = rcu_dereference(chain->blob_gen_1);
	else
		blob = rcu_dereference(chain->blob_gen_0);

	rule = (struct nft_rule_dp *)blob->data;
next_rule:
	regs.verdict.code = NFT_CONTINUE;
	for (; !rule->is_last ; rule = nft_rule_next(rule)) {
		nft_rule_dp_for_each_expr(expr, last, rule) {
			if (expr->ops == &nft_cmp_fast_ops)
				nft_cmp_fast_eval(expr, &regs);
			else if (expr->ops == &nft_cmp16_fast_ops)
				nft_cmp16_fast_eval(expr, &regs);
			else if (expr->ops == &nft_bitwise_fast_ops)
				nft_bitwise_fast_eval(expr, &regs);
			else if (expr->ops != &nft_payload_fast_ops ||
				 !nft_payload_fast_eval(expr, &regs, pkt))
				expr_call_ops_eval(expr, &regs, pkt);

			if (regs.verdict.code != NFT_CONTINUE)
				break;
		}

		switch (regs.verdict.code) {
		case NFT_BREAK:
```

三个跟老文章不一样的地方：

- `blob_gen_0` / `blob_gen_1` 是**双缓冲**。规则集更新时新 blob 写进另一代，
  切换只改 `net->nft.gencursor` 这一个 bit，读侧靠 `READ_ONCE` 取自己那一代，
  不需要 seqlock 重试。`struct nft_rule_blob` / `struct nft_rule_dp` 这两个名字
  在 4.x 的文章里是看不到的，那时候是直接遍历 `chain->rules` 链表。
- 常见表达式（`cmp`、`cmp16`、`bitwise`、`payload`）走**内联快速路径**，
  剩下的才 `expr_call_ops_eval()` 间接调用。这是 nftables 敢说自己比 iptables 快的
  实际来源：省掉的是函数指针跳转和 `xt_entry_match` 的通用 match 框架。
- `struct nft_jumpstack jumpstack[NFT_JUMP_STACK_SIZE]` 在栈上，
  跳链深度超过 `NFT_JUMP_STACK_SIZE` 会返回 `ELOOP` 并丢包
  （`net/netfilter/nf_tables_core.c:nft_do_chain`）。

裁决出口在函数尾部，注意它把 drop reason 也带上了：

```c
// net/netfilter/nf_tables_core.c:340-348
	nft_trace_packet(pkt, &regs.verdict, &info, NULL, NFT_TRACETYPE_POLICY);

	if (static_branch_unlikely(&nft_counters_enabled))
		nft_update_chain_stats(basechain, pkt);

	if (nft_base_chain(basechain)->policy == NF_DROP)
		return NF_DROP_REASON(pkt->skb, SKB_DROP_REASON_NETFILTER_DROP, EPERM);

	return nft_base_chain(basechain)->policy;
```

`NF_DROP_REASON()` 把原因塞进 skb 的 drop reason 字段，
`kfree_skb_reason()` 那头就能统计出「因为 nftables 丢的」。
4.x 的老文章里 `nft_do_chain` 直接 `return NF_DROP`，丢包原因是丢失的。

nftables 的 ipv4 filter 链注册在 `nft_chain_filter_ipv4` 这张表里
（`net/netfilter/nft_chain_filter.c:nft_chain_filter_ipv4`）。

它用 `hook_mask` 一次性在 `LOCAL_IN` / `FORWARD` / `LOCAL_OUT` 三个位置
注册同一个 `nft_do_chain_ipv4`（`net/netfilter/nft_chain_filter.c:nft_do_chain_ipv4`），
由 `priv` 里的 `struct nft_chain` 区分是哪条链。











## 28.9 conntrack 怎么挂上去

conntrack 不是 netfilter 的内置功能，而是一个**注册了 4 个钩子的普通模块**：

```c
// net/netfilter/nf_conntrack_proto.c:240-265
static const struct nf_hook_ops ipv4_conntrack_ops[] = {
	{
		.hook		= ipv4_conntrack_in,
		.pf		= NFPROTO_IPV4,
		.hooknum	= NF_INET_PRE_ROUTING,
		.priority	= NF_IP_PRI_CONNTRACK,
	},
	{
		.hook		= ipv4_conntrack_local,
		.pf		= NFPROTO_IPV4,
		.hooknum	= NF_INET_LOCAL_OUT,
		.priority	= NF_IP_PRI_CONNTRACK,
	},
	{
		.hook		= nf_confirm,
		.pf		= NFPROTO_IPV4,
		.hooknum	= NF_INET_POST_ROUTING,
		.priority	= NF_IP_PRI_CONNTRACK_CONFIRM,
	},
	{
		.hook		= nf_confirm,
		.pf		= NFPROTO_IPV4,
		.hooknum	= NF_INET_LOCAL_IN,
		.priority	= NF_IP_PRI_CONNTRACK_CONFIRM,
	},
};
```

四个钩子分两组：`-200` 的两个负责**查表 / 建条目**，最后两个负责**确认**。
本机收的包在 `LOCAL_IN` 确认，本机发和转发的包在 `POST_ROUTING` 确认——
差别在于包在哪个位置「确定不会在到达目的地前被本地丢弃」。

`nf_confirm()`（`net/netfilter/nf_conntrack_proto.c:nf_confirm`）本身是个薄壳：
没有 helper 也没有序列号调整需求时直接 `return nf_conntrack_confirm(skb)`。

它最终调到 `__nf_conntrack_confirm()`（`net/netfilter/nf_conntrack_core.c:__nf_conntrack_confirm`）。

`__nf_conntrack_confirm()` 是 conntrack 里最需要并发保护的一段：
它要检查「有没有另一个 skb 已经抢先把这个未确认的条目插进哈希表」。
典型场景是网桥 flood 或广播包被 `skb_clone()` 成多份。

发现已经被确认过就 `WARN_ON_ONCE(1)` 并丢包（`net/netfilter/nf_conntrack_core.c:__nf_conntrack_confirm`）。所以一个 skb 被 clone 之后，带着同一个未确认 conntrack 的副本只能有一个活下来。

查表和建条目在 `nf_conntrack_in()` 里：

```c
// net/netfilter/nf_conntrack_core.c:2001-2035
unsigned int
nf_conntrack_in(struct sk_buff *skb, const struct nf_hook_state *state)
{
	enum ip_conntrack_info ctinfo;
	struct nf_conn *ct, *tmpl;
	u_int8_t protonum;
	int dataoff, ret;

	tmpl = nf_ct_get(skb, &ctinfo);
	if (tmpl || ctinfo == IP_CT_UNTRACKED) {
		/* Previously seen (loopback or untracked)?  Ignore. */
		if ((tmpl && !nf_ct_is_template(tmpl)) ||
		     ctinfo == IP_CT_UNTRACKED)
			return NF_ACCEPT;
		skb->_nfct = 0;
	}

	/* rcu_read_lock()ed by nf_hook_thresh */
	dataoff = get_l4proto(skb, skb_network_offset(skb), state->pf, &protonum);
	if (dataoff <= 0) {
		NF_CT_STAT_INC_ATOMIC(state->net, invalid);
		ret = NF_ACCEPT;
		goto out;
	}

	if (protonum == IPPROTO_ICMP || protonum == IPPROTO_ICMPV6) {
		ret = nf_conntrack_handle_icmp(tmpl, skb, dataoff,
					       protonum, state);
		if (ret <= 0) {
			ret = -ret;
			goto out;
		}
		/* ICMP[v6] protocol trackers may assign one conntrack. */
		if (skb->_nfct)
			goto out;
```

签名已经和 4.x 的老文章不一样了：现在是 `nf_conntrack_in(skb, state)`，
参数 `net` 和 `hooknum` 都被 `state` 取代（`net` 取 `state->net`，
`pf` 取 `state->pf`）。照老文章写 `nf_conntrack_in(net, skb, dataoff, ...)`
在这棵树上编译不过。

真正的查表在 `resolve_normal_ct()`（`nf_conntrack_core.c:resolve_normal_ct`）：先 `nf_ct_get_tuple()` 从包里抽五元组，再用 `hash_conntrack_raw()` 算哈希，`__nf_conntrack_find_get()` 查全局哈希表；查不到就 `init_conntrack()` 新建。

两个方向各存一份 tuple（`IP_CT_DIR_ORIGINAL` 和 `IP_CT_DIR_REPLY`），所以一个连接在哈希表里占两个节点。

## 28.10 状态位与 ctinfo

`resolve_normal_ct()` 的尾部决定这个包在 conntrack 眼里是什么状态：

```c
// net/netfilter/nf_conntrack_core.c:1903-1921
	ct = nf_ct_tuplehash_to_ctrack(h);

	/* It exists; we have (non-exclusive) reference. */
	if (NF_CT_DIRECTION(h) == IP_CT_DIR_REPLY) {
		ctinfo = IP_CT_ESTABLISHED_REPLY;
	} else {
		unsigned long status = READ_ONCE(ct->status);

		/* Once we've had two way comms, always ESTABLISHED. */
		if (likely(status & IPS_SEEN_REPLY))
			ctinfo = IP_CT_ESTABLISHED;
		else if (status & IPS_EXPECTED)
			ctinfo = IP_CT_RELATED;
		else
			ctinfo = IP_CT_NEW;
	}
	nf_ct_set(skb, ct, ctinfo);
	return 0;
}
```

`ctinfo` 写进 `skb->_nfct` 的低两位，iptables 的 `-m state --state` 匹配的就是它。

`enum ip_conntrack_info` 的取值在 `include/uapi/linux/netfilter/nf_conntrack_common.h:ip_conntrack_info`：`IP_CT_NEW`、`IP_CT_RELATED`、`IP_CT_ESTABLISHED`、`IP_CT_REPLY` 等。

`CTINFO2DIR()` 宏把 `ESTABLISHED` 和 `ESTABLISHED_REPLY` 折回方向位，`__nf_conntrack_confirm()` 开头就用它判断「这是不是原始方向」。

条目自身的状态是 `ct->status` 里的位图：

```c
// include/uapi/linux/netfilter/nf_conntrack_common.h:44-82
	IPS_EXPECTED_BIT = 0,
	IPS_EXPECTED = (1 << IPS_EXPECTED_BIT),

	/* We've seen packets both ways: bit 1 set.  Can be set, not unset. */
	IPS_SEEN_REPLY_BIT = 1,
	IPS_SEEN_REPLY = (1 << IPS_SEEN_REPLY_BIT),

	/* Conntrack should never be early-expired. */
	IPS_ASSURED_BIT = 2,
	IPS_ASSURED = (1 << IPS_ASSURED_BIT),

	/* Connection is confirmed: originating packet has left box */
	IPS_CONFIRMED_BIT = 3,
	IPS_CONFIRMED = (1 << IPS_CONFIRMED_BIT),

	/* Connection needs src nat in orig dir.  This bit never changed. */
	IPS_SRC_NAT_BIT = 4,
	IPS_SRC_NAT = (1 << IPS_SRC_NAT_BIT),

	/* Connection needs dst nat in orig dir.  This bit never changed. */
	IPS_DST_NAT_BIT = 5,
	IPS_DST_NAT = (1 << IPS_DST_NAT_BIT),

	/* Both together. */
	IPS_NAT_MASK = (IPS_DST_NAT | IPS_SRC_NAT),

	/* Connection needs TCP sequence adjusted. */
	IPS_SEQ_ADJUST_BIT = 6,
	IPS_SEQ_ADJUST = (1 << IPS_SEQ_ADJUST_BIT),

	/* NAT initialization bits. */
	IPS_SRC_NAT_DONE_BIT = 7,
	IPS_SRC_NAT_DONE = (1 << IPS_SRC_NAT_DONE_BIT),

	IPS_DST_NAT_DONE_BIT = 8,
	IPS_DST_NAT_DONE = (1 << IPS_DST_NAT_DONE_BIT),

	/* Both together */
	IPS_NAT_DONE_MASK = (IPS_DST_NAT_DONE | IPS_SRC_NAT_DONE),
```

几个位在实战里最常被问：

- `IPS_SEEN_REPLY`：双向都见过包。一旦置上就不再清除，
  这是 `ESTABLISHED` 和 `NEW` 的分界，也是 `ASSURED` 的前提。
- `IPS_ASSURED`：条目不会被 early drop 提前回收。表满时先杀没 assured 的。
- `IPS_CONFIRMED`：条目已进全局哈希表。NAT 规则就是在条目**未确认**时改它的。
- `IPS_SRC_NAT` / `IPS_DST_NAT`：这个连接需要做哪种 NAT，改完不改回来。
- `IPS_SEQ_ADJUST`：TCP 序列号被改写过（NAT 改了端口或地址，
  或者 helper 改过载荷），需要 seqadj 扩展跟着改。

`IPS_SEEN_REPLY` 在 `nf_conntrack_in()` 尾部被置位
（`net/netfilter/nf_conntrack_core.c:nf_conntrack_in`），条件是「这是回复方向」
且「`test_and_set_bit` 之前是 0」。

所以 `nf_conntrack_event_cache(IPCT_REPLY, ct)` 只触发一次，
`conntrackd` 之类的用户态监听者不会被重复通知。

首包、同向后续包、对端回复包，conntrack 挂的状态各不相同。[认流与确认](/labs/linux-kernel/#conntrack)把这三种情况各走一遍。











## 28.11 超时与 TCP 状态机

conntrack 不是「有包就更新」的简单表，它有自己的一套 TCP 状态机，
即 `net/netfilter/nf_conntrack_proto_tcp.c:tcp_conntracks` 起的
`tcp_conntracks[2][6][TCP_CONNTRACK_MAX]`。

这张表把 TCP 标志位组合映射成 conntrack 状态转移，
`nf_conntrack_tcp_packet()` 用它判断这个包合不合法、要不要更新状态。











每种状态的存活时间是 `tcp_timeouts[]`：

```c
// net/netfilter/nf_conntrack_proto_tcp.c:61-76
static const unsigned int tcp_timeouts[TCP_CONNTRACK_TIMEOUT_MAX] = {
	[TCP_CONNTRACK_SYN_SENT]	= 2 MINS,
	[TCP_CONNTRACK_SYN_RECV]	= 60 SECS,
	[TCP_CONNTRACK_ESTABLISHED]	= 5 DAYS,
	[TCP_CONNTRACK_FIN_WAIT]	= 2 MINS,
	[TCP_CONNTRACK_CLOSE_WAIT]	= 60 SECS,
	[TCP_CONNTRACK_LAST_ACK]	= 30 SECS,
	[TCP_CONNTRACK_TIME_WAIT]	= 2 MINS,
	[TCP_CONNTRACK_CLOSE]		= 10 SECS,
	[TCP_CONNTRACK_SYN_SENT2]	= 2 MINS,
	/* RFC1122 says the R2 limit should be at least 100 seconds.
	   Linux uses 15 packets as limit, which corresponds
	   to ~13-30min depending on RTO. */
	[TCP_CONNTRACK_RETRANS]		= 5 MINS,
	[TCP_CONNTRACK_UNACK]		= 5 MINS,
};
```

这张表是理解「conntrack 表为什么会被打满」的关键：
`ESTABLISHED` 默认 5 天，一条长连接即使对端早就没了，
条目也要等 5 天才被 GC 回收（除非有 RST/FIN 走状态机提前转移）。
`nf_conntrack_tcp_timeout_established` 是运维最常调的那个 sysctl，
把它从 5 天改成几小时，条目数能掉一个数量级。

`SYN_SENT` 只有 2 分钟，但 `SYN_RECV` 是 60 秒——
一次 SYN 洪水会在 60 秒窗口里堆出大量半连接条目。
`nf_conntrack_max` 配得比 `tcp_max_syn_backlog` 小的时候，
先撑爆的是 conntrack 表而不是 accept 队列。

GC 由 `gc_worker()` 驱动（`net/netfilter/nf_conntrack_core.c:gc_worker`）。
它有两档：`nf_conntrack_max95`（表用到 95%）触发周期性扫描，
`nf_conntrack_max`（100%）触发 `early_drop()` 立即回收。

## 28.12 NAT 为什么必须靠 conntrack

`nf_nat_setup_info()` 是 NAT 的入口，签名在这棵树上收的是 `struct nf_nat_range2`：

```c
// net/netfilter/nf_nat_core.c:758-785
unsigned int
nf_nat_setup_info(struct nf_conn *ct,
		  const struct nf_nat_range2 *range,
		  enum nf_nat_manip_type maniptype)
{
	struct net *net = nf_ct_net(ct);
	struct nf_conntrack_tuple curr_tuple, new_tuple;

	/* Can't setup nat info for confirmed ct. */
	if (nf_ct_is_confirmed(ct))
		return NF_ACCEPT;

	if (WARN_ON(maniptype != NF_NAT_MANIP_SRC &&
		    maniptype != NF_NAT_MANIP_DST))
		return NF_DROP;

	if (WARN_ON(nf_nat_initialized(ct, maniptype)))
		return NF_DROP;

	/* What we've got will look like inverse of reply. Normally
	 * this is what is in the conntrack, except for prior
	 * manipulations (future optimization: if num_manips == 0,
	 * orig_tp = ct->tuplehash[IP_CT_DIR_ORIGINAL].tuple)
	 */
	nf_ct_invert_tuple(&curr_tuple,
			   &ct->tuplehash[IP_CT_DIR_REPLY].tuple);

	get_unique_tuple(&new_tuple, &curr_tuple, range, ct, maniptype);
```

第一行那个 `if (nf_ct_is_confirmed(ct)) return NF_ACCEPT;` 就是答案的一半：
NAT 改的是 conntrack 条目里的 reply tuple，
一旦条目被确认（进了全局哈希表、别的 CPU 可能正在查它），再改就是数据竞争。
所以 NAT 只能作用在包**第一次**经过、条目还没确认的时候。

另一半在函数后半段（`net/netfilter/nf_nat_core.c:nf_nat_setup_info`）：
它把算出来的新 tuple 用 `nf_conntrack_alter_reply()` 写回条目，
置上 `IPS_SRC_NAT` / `IPS_DST_NAT`。

如果是源 NAT，还要把条目挂进 `nf_nat_bysource` 哈希表，
保证同一个源地址的多个连接拿到同一个端口；最后置 `_DONE` 位。











之后的包不需要再跑规则：`nf_nat_inet_fn()`（`net/netfilter/nf_nat_core.c:nf_nat_inet_fn`）
每个包都挂，但只在 `IP_CT_NEW` / `IP_CT_RELATED` 时才调 `nf_nat_setup_info()`，
其余情况直接按条目里存好的映射改地址和端口。

NAT 规则只在连接的第一个包上生效，
这就是「NAT 规则改动对已有连接无效」的原因。

NAT 自己注册的四个钩子在 `nf_nat_ipv4_ops`（`net/netfilter/nf_nat_proto.c:nf_nat_ipv4_ops`），
优先级正是 `NAT_DST`（-100）和 `NAT_SRC`（100），每个都带
`.hook_ops_type = NF_HOOK_OP_NAT`。

目的改写挂 `PRE_ROUTING` 和 `LOCAL_OUT`，源改写挂 `POST_ROUTING` 和 `LOCAL_IN`，
和 28.2 那张图完全对上。

`nf_nat_inet_fn()` 开头还有一句：

```c
// net/netfilter/nf_nat_core.c:902-909
	ct = nf_ct_get(skb, &ctinfo);
	/* Can't track?  It's not due to stress, or conntrack would
	 * have dropped it.  Hence it's the user's responsibilty to
	 * packet filter it out, or implement conntrack/NAT for that
	 * protocol. 8) --RR
	 */
	if (!ct || in_vrf_postrouting(state))
		return NF_ACCEPT;
```

这段代码说的是：包上没挂 conntrack 条目，NAT 直接放行。所以
包上没挂 conntrack 条目，NAT 直接放行。所以 `raw` 表里一条 `NOTRACK`
会让对应的 NAT 规则完全失效；反过来，`-t nat` 规则写了却没生效，
先确认包有没有被 track。

## 28.13 表满：丢包发生在哪一行

表满的判断在分配函数里：

```c
// net/netfilter/nf_conntrack_core.c:1658-1673
	/* We don't want any race condition at early drop stage */
	ct_count = atomic_inc_return(&cnet->count);

	if (unlikely(ct_count > nf_conntrack_max)) {
		if (!early_drop(net, hash)) {
			if (!conntrack_gc_work.early_drop)
				conntrack_gc_work.early_drop = true;
			atomic_dec(&cnet->count);
			if (net == &init_net)
				net_warn_ratelimited("nf_conntrack: table full, dropping packet\n");
			else
				net_warn_ratelimited("nf_conntrack: table full in netns %u, dropping packet\n",
						     net->ns.inum);
			return ERR_PTR(-ENOMEM);
		}
	}
```

三个细节：

- 计数用的是 `atomic_inc_return(&cnet->count)`，**先加后判**。
  这样并发下宁可多判几次「满了」，也不会超发条目。
- 先给 `early_drop()` 一次机会，它扫 `NF_CT_EVICTION_RANGE` 个桶，
  优先回收没被 `IPS_ASSURED` 保护的条目
  （`net/netfilter/nf_conntrack_core.c:early_drop`）。回收成功就继续分配。
- 回收也失败才丢包，并 `atomic_dec` 把计数退回去。
  丢的是**这个新包**，也就是还没建立连接的第一个包，
  已建立的连接不受影响——这解释了为什么表满时表现为「新连接建不起来、
  老连接还能通」，而不是全部断掉。

`net_warn_ratelimited()` 带限流，所以日志里看到一行 `table full` 意味着
远不止一个包被丢。容器场景下这条日志会多一句 `in netns %u`，
这是这几年的改动：老文章贴的日志只有前一种格式，
在多 netns 机器上按老格式去 grep 会漏掉容器里的告警。

`nf_conntrack_max` 的默认值由哈希表大小决定：

```c
// net/netfilter/nf_conntrack_core.c:2642-2667
	if (!nf_conntrack_htable_size) {
		nf_conntrack_htable_size
			= (((nr_pages << PAGE_SHIFT) / 16384)
			   / sizeof(struct hlist_head));
		if (BITS_PER_LONG >= 64 &&
		    nr_pages > (4 * (1024 * 1024 * 1024 / PAGE_SIZE)))
			nf_conntrack_htable_size = 262144;
		else if (nr_pages > (1024 * 1024 * 1024 / PAGE_SIZE))
			nf_conntrack_htable_size = 65536;

		if (nf_conntrack_htable_size < 1024)
			nf_conntrack_htable_size = 1024;
		/* Use a max. factor of one by default to keep the average
		 * hash chain length at 2 entries.  Each entry has to be added
		 * twice (once for original direction, once for reply).
		 * When a table size is given we use the old value of 8 to
		 * avoid implicit reduction of the max entries setting.
		 */
		max_factor = 1;
	}

	nf_conntrack_hash = nf_ct_alloc_hashtable(&nf_conntrack_htable_size, 1);
	if (!nf_conntrack_hash)
		return -ENOMEM;

	nf_conntrack_max = max_factor * nf_conntrack_htable_size;
```

注释里的「the old value of 8」是历史包袱：以前默认 `max_factor = 8`，即条目上限是哈希桶数的 8 倍。现在默认 `max_factor = 1`，平均链长保持 2（一个连接两个方向各占一个节点）。

所以老文章里「conntrack 表默认大小 = 内存/16384 × 8」这个算法**不再成立**，同样内存下默认条目数是原来的 1/8。手动写 `nf_conntrack_htable_size` 时仍然走 8 倍那条路，注释最后一句说的就是这个。

## 28.14 观察与验证

几条能直接跑的命令，对应上面每一节：

```bash
# 钩子表里到底装了谁（需要 BPF 能力，或用 nft list ruleset 间接看）
sudo bpftrace -e 'kprobe:nf_hook_slow { @[arg2] = count(); }'

# 每个钩子被调用的次数
sudo bpftrace -e '
kprobe:nf_hook_slow {
  @[ksym(*((u8 *)arg1))] = count();
}'
```

`nf_hook_slow` 的第二个参数是 `struct nf_hook_state *`，偏移 0 就是 `hook` 编号，
上面这段能直接给出五个钩子各自的调用量。

```bash
# conntrack 现状
sudo conntrack -S
cat /proc/sys/net/netfilter/nf_conntrack_count
cat /proc/sys/net/netfilter/nf_conntrack_max
```

`conntrack -S` 里的 `drop` / `insert_failed` / `early_drop` 三个计数
正好对应 28.13 的三条路径：`drop` 是表满丢包，`early_drop` 是回收成功，
`insert_failed` 是 `__nf_conntrack_confirm()` 里撞上 dying 条目。

```bash
# 把丢包原因打出来：哪个钩子丢的
sudo bpftrace -e '
tracepoint:skb:kfree_skb {
  @[args->location] = count();
}'
```

`kfree_skb` tracepoint 的 `location` 字段就是 `kfree_skb_reason()` 的调用点，
能看到 `nf_hook_slow` 那一行的话，说明丢在钩子循环里。

想验证「NAT 只在第一个包上生效」，可以先 `conntrack -F` 清表，
再 `conntrack -L -p tcp --dport 80` 看条目里的 `src=` / `dst=`，
然后改一条 NAT 规则、重新发一个包——旧连接继续按老映射走，新连接走新规则。

## 28.15 v7.4 相对老文章的改动

老的中文资料大多停在 4.x / 5.x，照着抄会有下面这些地方对不上：

| 老文章里通常这么写 | 现在（本树 `v7.4.0-rc3`）实际是 |
| --- | --- |
| `nf_conntrack_in(net, skb, dataoff, protonum, state)` | `nf_conntrack_in(skb, state)`，`net`/`pf` 从 `state` 里取（`net/netfilter/nf_conntrack_core.c:net`） |
| `struct nf_hook_ops` 只有 `hook`/`dev`/`priv`/`pf`/`hooknum`/`priority` | 多了 `enum nf_hook_ops_type hook_ops_type:8`（`include/linux/netfilter.h:hook`） |
| 「netfilter 有五个钩子」 | `enum nf_inet_hooks` 里还有 `NF_INET_INGRESS = NF_INET_NUMHOOKS`（`include/uapi/linux/netfilter.h:nf_inet_hooks`） |
| `nft_do_chain()` 遍历 `chain->rules` 链表 | 遍历 `blob_gen_0`/`blob_gen_1` 双缓冲里的 `struct nft_rule_dp`（`net/netfilter/nf_tables_core.c:nft_do_chain`） |
| `nft_do_chain()` 丢包 `return NF_DROP` | `NF_DROP_REASON(pkt->skb, SKB_DROP_REASON_NETFILTER_DROP, EPERM)`，带丢包原因（同上） |
| `nf_nat_setup_info(ct, range, maniptype)`，`range` 是 `struct nf_nat_range` | `const struct nf_nat_range2 *range`（`net/netfilter/nf_nat_core.c:nf_nat_setup_info`） |
| 表满日志只有 `nf_conntrack: table full, dropping packet` | 非 `init_net` 时多一句 `in netns %u`（`net/netfilter/nf_conntrack_core.c:__nf_conntrack_alloc`） |
| 「默认 `nf_conntrack_max` = 哈希桶数 × 8」 | 默认 `max_factor = 1`，只有显式指定 `nf_conntrack_htable_size` 时才用 8（`net/netfilter/nf_conntrack_core.c:nf_conntrack_init_start`） |
| `nf_hook_slow()` 丢包只 `kfree_skb()` | `kfree_skb_reason(skb, SKB_DROP_REASON_NETFILTER_DROP)`（`net/netfilter/core.c:nf_hook_slow`） |

## 28.16 下一章

这一篇讲的是包**过**哪些钩子、被谁改写。包离开 `POST_ROUTING` 之后还有一段路：
它要进 qdisc 排队、等网卡发出去，那一段的排队规则决定了延迟和丢包长什么样。
[29 TC：qdisc 与流量整形](./29-TC-qdisc与流量整形.md) 接着讲。
