---
description: "rte_graph 把转发逻辑组织成一张图：DPDK 负责调度这张图上的节点，你只管连边。本文按 27.03 源码讲清 graph 与 node 的分工、节点怎么注册、16 个内置节点分别干什么、26.11 那次调度算法改写，以及 rte_graph 和 rte_node 两套 API 名字的关系。"
---

# rte_graph 与 rte_node：把转发逻辑组织成图

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：graph 与 node 的分工、节点注册机制、16 个内置节点清单、图的构建与执行、26.11 的调度算法改写，以及 `lib/node/rte_node.h` 这个文件为什么不存在。 | 2026-12-02 |

> rte_flow 解决的是「**规则**怎么下到硬件」。
> 这一章解决的是「**软件里的处理逻辑**怎么组织」。
>
> DPDK 在这里给了你两种组织方式：
>
> | 方式 | 适合 |
> | --- | --- |
> | **传统循环**（自己写 for 循环处理 burst） | 逻辑简单、一个核一个固定流程 |
> | **rte_graph**（把逻辑拆成节点，连成一张图） | 逻辑分支多、要复用、要动态编排 |
>
> 读完之后你应该能回答：
> 1. graph 和 node 是什么关系？谁负责调度？
> 2. 一个节点怎么注册？它的链路（边）是怎么声明的？
> 3. 内置节点有 16 个，分别管什么？
> 4. **`lib/node/rte_node.h` 这个文件为什么找不到？**

本文所有行号基于 `/Users/growduduan/cwork/dpdk`（`27.03.0-rc0`）。

## 8.1 先纠正一个路径

```
$ ls lib/node/rte_node.h
ls: cannot access 'lib/node/rte_node.h': No such file or directory
```

**这个文件不存在。** node 的公共 API 全在 **`lib/graph/rte_graph.h`** 里：

```c
typedef uint32_t rte_node_t;       /**< Node id type. */
typedef uint16_t rte_edge_t;       /**< Edge id type. */
typedef uint16_t rte_graph_t;      /**< Graph id type. */
```

`lib/graph/rte_graph.h:rte_node_t`。

> **注意三个类型的宽度不一样**：node id 是 32 位，edge id 和 graph id 都是 16 位。
> 写代码时别假设它们一样大。

**目录分工**：

| 目录 | 内容 |
| --- | --- |
| `lib/graph/` | **框架**：图模型、节点模型、调度、执行、统计 |
| `lib/node/` | **具体节点实现**：16 个内置节点 |

`lib/node/` 里全是 `.c` 实现，公共声明在 `lib/graph/rte_graph.h` ——
这跟 `lib/ethdev/`（公共 API）与 `drivers/net/`（实现）的分工是一个套路。

## 8.2 节点：注册你的处理逻辑

### 8.2.1 注册结构

```c
struct rte_node_register {
	enum rte_node_flags flags;
	const char *name;
	rte_node_process_t process;
	rte_node_init_t init;
	rte_node_fini_t fini;
	rte_node_xstats_t xstats;
	const char *next_nodes[];
};
```

`lib/graph/rte_graph.h:rte_node_register`。

| 字段 | 作用 |
| --- | --- |
| `name` | 节点名 —— **链路靠名字声明** |
| `process` | **热路径**：处理一批包 |
| `init` / `fini` | 初始化与清理 |
| `xstats` | 导出统计 |
| `next_nodes[]` | **下一跳的节点名**（链路） |
| `flags` | `RTE_NODE_SOURCE_F` 表示这是个**源节点** |

> **「链路靠名字声明」是 graph 最特别的一点**。
> 你不写「节点 A 的下一个是节点 B 的第 3 号边」，
> 你写「节点 A 的下一个叫 `ethdev_tx-0`」，DPDK 在建图时按名字对上号。
> 这让**节点可以来自不同的库** —— 内置节点和你自己写的节点用同一套机制。

### 8.2.2 注册宏

```c
#define RTE_NODE_REGISTER(node)                                                \
```

`lib/graph/rte_graph.h:RTE_NODE_REGISTER`。

用法（以 `lib/node/null.c:null_node` 为例，最简单的节点）：

```c
RTE_NODE_REGISTER(null_node);
```

这个宏在编译期把节点登记进一张表，EAL 初始化时统一注册。

### 8.2.3 热路径回调

```c
rte_node_process_t
```

`lib/graph/rte_graph.h:rte_node_process_t`。签名大致是：

```c
uint16_t (*rte_node_process)(struct rte_graph *graph,
                              struct rte_node *node,
                              struct rte_node **node_to_next,
                              void *priv_data,
                              struct rte_mbuf **mbufs,
                              uint16_t nb_mbufs);
```

**返回值是「有多少个包被送去了下一跳」**。返回 0 就是全丢在这了
（配合 `pkt_drop` 节点就是这个用法）。

## 8.3 16 个内置节点

`lib/node/` 下用 `RTE_NODE_REGISTER()` 注册的节点：

| 节点 | 注册处 | 干什么 |
| --- | ---: | --- |
| `ethdev_rx` | `lib/node/ethdev_rx.c:ethdev_rx_node_base` | **源节点**：从网卡收包 |
| `ethdev_tx` | `lib/node/ethdev_tx.c:ethdev_tx_node_base` | 把包发回网卡 |
| `ip4_lookup` | `lib/node/ip4_lookup.c:ip4_lookup_node` | IPv4 路由查找 |
| `ip4_lookup_fib` | `lib/node/ip4_lookup_fib.c:ip4_lookup_fib_node` | IPv4 查找（FIB 版本，26.x 新） |
| `ip4_local` | `lib/node/ip4_local.c:ip4_local_node` | 判断是不是发给本机的包 |
| `ip4_rewrite` | `lib/node/ip4_rewrite.c:ip4_rewrite_node` | 改 IPv4 头（重写源/目的） |
| `ip4_reassembly` | `lib/node/ip4_reassembly.c:ip4_reassembly_node` | IP 分片重组 |
| `ip6_lookup` | `lib/node/ip6_lookup.c:ip6_lookup_node` | IPv6 路由查找 |
| `ip6_lookup_fib` | `lib/node/ip6_lookup_fib.c:ip6_lookup_fib_node` | IPv6 查找（FIB 版本） |
| `ip6_rewrite` | `lib/node/ip6_rewrite.c:ip6_rewrite_node` | 改 IPv6 头 |
| `kernel_rx` | `lib/node/kernel_rx.c:kernel_rx_node_base` | **源节点**：从内核收包 |
| `kernel_tx` | `lib/node/kernel_tx.c:kernel_tx_node_base` | 把包交给内核 |
| `null` | `lib/node/null.c:null_node` | 什么都不做（调试用） |
| `pkt_cls` | `lib/node/pkt_cls.c:pkt_cls_node` | 报文分类 |
| `pkt_drop` | `lib/node/pkt_drop.c:pkt_drop_node` | **丢包** |
| `udp4_input` | `lib/node/udp4_input.c:udp4_input_node` | UDP 输入处理 |
| `interface_tx_feature` | `lib/node/interface_tx_feature.c:if_tx_feature_node` | 出口特性处理 |

> `ethdev_rx` 和 `kernel_rx` 是**源节点**（带 `RTE_NODE_SOURCE_F` 标志）——
> 图的入口从它们开始。
>
> **注意 `kernel_rx` / `kernel_tx`**：它们替代了 KNI 的位置 ——
> KNI 在 23.11 被删掉之后，「把包交给内核协议栈」这条路在 graph 模型里
> 由这两个节点承接。

## 8.4 建图与执行

### 8.4.1 建图

```c
rte_graph_create()
```

`lib/graph/rte_graph.h:rte_graph_create`。参数是 `struct rte_graph_param`，
里面最关键的是 `node_patterns`—— **节点名的通配模式**。

`examples/l3fwd-graph/main.c:main` 里写的就是：

```c
static const char * const default_patterns[] = {
	"ip4*",
	"ethdev_tx-*",
	"pkt_drop",
};
```

**三种模式各有讲究**：

| 模式 | 含义 |
| --- | --- |
| `ip4*` | **前缀通配** —— 匹配所有以 `ip4` 开头的节点名 |
| `ethdev_tx-*` | 前缀通配 —— 匹配所有 `ethdev_tx-<port>-<queue>` |
| `pkt_drop` | **精确匹配** —— 只匹配这一个节点 |

网卡的收/发节点名里带着端口号和队列号，所以必须用通配。

### 8.4.2 执行

```c
rte_graph_walk(graph);
```

`examples/l3fwd-graph/main.c:graph_main_loop`。这个函数在 `lib/graph/rte_graph_worker.h:rte_graph_walk`，
是个 **inline**，按编译期的图模型分派：

```c
static inline void
rte_graph_walk(struct rte_graph *graph)
{
#if defined(RTE_GRAPH_MODEL_SELECT) && (RTE_GRAPH_MODEL_SELECT == RTE_GRAPH_MODEL_RTC)
	rte_graph_walk_rtc(graph);
#elif defined(RTE_GRAPH_MODEL_SELECT) && (RTE_GRAPH_MODEL_SELECT == RTE_GRAPH_MODEL_MCORE_DISPATCH)
	rte_graph_walk_mcore_dispatch(graph);
#else
	switch (rte_graph_worker_model_no_check_get(graph)) {
	case RTE_GRAPH_MODEL_MCORE_DISPATCH:
		rte_graph_walk_mcore_dispatch(graph);
		break;
	default:
		rte_graph_walk_rtc(graph);
	}
}
```

**分派有三条路**：编译期指定（`RTE_GRAPH_MODEL_SELECT` 宏）优先；
没指定就**运行时看图自己的模型**；运行时也没设就走 default。

两种模型（`lib/graph/rte_graph_worker_common.h:RTE_GRAPH_MODEL_RTC` / `lib/graph/rte_graph_worker_common.h:RTE_GRAPH_MODEL_MCORE_DISPATCH`）：

| 模型 | 常量 | 含义 |
| --- | --- | --- |
| **RTC** | `RTE_GRAPH_MODEL_RTC`（值为 0） | **Run To Completion** —— 一个核跑完整张图 |
| 多核分派 | `RTE_GRAPH_MODEL_MCORE_DISPATCH`（值为 1） | 节点可以指定跑在哪个核上 |

**默认是 RTC**：

```c
#define RTE_GRAPH_MODEL_RTC 0 /**< Run-To-Completion model. It is the default model. */
#define RTE_GRAPH_MODEL_MCORE_DISPATCH 1
#define RTE_GRAPH_MODEL_DEFAULT RTE_GRAPH_MODEL_RTC /**< Default graph model. */
```

`lib/graph/rte_graph_worker_common.h:RTE_GRAPH_MODEL_RTC`。

> **RTC vs 多核分派是 graph 最有价值的一个选择**：
> RTC 模式下**没有核间通信**，一个核拿到包，一路走到出口，
> 全程在同一个核的 cache 里 —— 延迟最低。多核分派则让不同节点跑在不同核上，
> 换来的代价是核间传包。

`examples/l3fwd-graph/main.c` 里两种都有实现
（`examples/l3fwd-graph/main.c:graph_config_rtc`、`examples/l3fwd-graph/main.c:graph_config_mcore_dispatch`）。

### 8.4.3 节点运行时的结构

```c
struct __rte_cache_aligned rte_node {
```

`lib/graph/rte_graph_worker_common.h:rte_node`。

**注意这个结构体在私有头文件里** —— 应用代码看不到它，
只能通过 `rte_node` 类型（uint32_t 的 id）操作节点。

它有一个静态断言守着快路径的紧凑性：

```c
static_assert(offsetof(struct rte_node, nodes) - offsetof(struct rte_node, ctx)
```

`lib/graph/rte_graph_worker_common.h:rte_node`。**意思是：ctx 到 nodes 之间的部分必须装得进一条 cache 行** ——
超过就会让热路径多一次 cache miss。

## 8.5 26.11 改了什么

这一章的节点代码不是老样子。26.11 对 graph 做了两处实打实的改动
（`doc/guides/rel_notes/release_26_11.rst`）：

### 8.5.1 调度算法重写

> **graph 调度机制改为拓扑序 bitmap 扫描**（原环形缓冲），
> 减少重复访问。

代码落在 `lib/graph/graph.c:rte_graph_create` 与 `lib/graph/graph.c:graph_clone`（注释写的是
"Compute topological depth for bitmap scheduling order"）。

bitmap 的构建在 `lib/graph/graph_populate.c:graph_src_bitmap_populate` 与
`lib/graph/graph_populate.c:graph_src_bitmap_rebuild`。

**为什么重要**：老算法是「按环形缓冲的顺序逐个访问节点」，
新算法是「算出拓扑深度 → 按拓扑序扫 bitmap」。
后者保证**一个包走过的路径上，节点不会被反复访问**。

### 8.5.2 graph profiling

编译期开关 `RTE_GRAPH_PROFILE`，按 burst 区间统计节点耗时：

```c
/* lib/graph/graph_debug.c:111-161 */
#ifdef RTE_GRAPH_PROFILE
		static const uint16_t sample_sizes[] = {
				0, 1, 2, RTE_GRAPH_PROFILE_BURST_SMALL,
				RTE_GRAPH_PROFILE_BURST_MEDIUM, RTE_GRAPH_PROFILE_BURST_LARGE};
		static_assert(RTE_DIM(sample_sizes) == 2U + RTE_DIM(n->usage_stats),
				"usage_stats array size mismatch");
		for (unsigned int idx = 0; idx < RTE_DIM(sample_sizes); idx++) {
			uint64_t calls;
			uint64_t cycles;
			double objs_per_call;
			if (idx < 2) {
				calls = n->usage_stats_01[idx].calls;
				cycles = n->usage_stats_01[idx].cycles;
				objs_per_call = (double)idx;
				fprintf(f, "       for %u objs/call\n",
					idx);
			} else {
				calls = n->usage_stats[idx - 2].calls;
				cycles = n->usage_stats[idx - 2].cycles;
				objs_per_call = calls == 0 ? 0.0 :
						(double)n->usage_stats[idx - 2].objs /
						(double)calls;
				if (idx < RTE_DIM(sample_sizes) - 1)
					fprintf(f, "       for [%u;%u[ objs/call",
						sample_sizes[idx], sample_sizes[idx + 1]);
				else
					fprintf(f, "       for %u+ objs/call",
						sample_sizes[idx]);
				if (calls != 0)
					fprintf(f, ", avg %.1f objs/call\n",
						objs_per_call);
				fprintf(f, "\n");
			}
			fprintf(f, "         calls=%" PRIu64,
				calls);
			if (calls != 0) {
				fprintf(f, " (%.1f%% of this node)\n",
					n->total_calls == 0 ? 0.0 :
					(double)calls / (double)n->total_calls * 100.0);
				fprintf(f, "         cycles=%" PRIu64 " (%.1f%% of this node), avg cycles/call=%.1f",
					cycles,
					n->total_cycles == 0 ? 0.0 :
					(double)cycles / (double)n->total_cycles * 100.0,
					(double)cycles / (double)calls);
				if (objs_per_call != 0.0)
					fprintf(f, ", avg cycles/obj=%.1f",
						(double)cycles / (double)calls / objs_per_call);
			}
			fprintf(f, "\n");
		}
#endif /* RTE_GRAPH_PROFILE */
```

> **这个开关是排查 graph 性能问题的利器**：
> 哪个节点吃掉了多少时间，一目了然。
> 代价是要重新编译 DPDK。

## 8.6 本章要点回顾

1. **公共 API 在 `lib/graph/rte_graph.h`**，不在 `lib/node/rte_node.h`
   （那个文件不存在）
2. **链路靠节点名声明**，不是靠索引 —— 所以内置节点和自写节点平等
3. **16 个内置节点**，入口是 `ethdev_rx` / `kernel_rx`
4. **两种执行模型**：RTC（一个核跑完整张图，延迟最低）和多核分派
5. **26.11 重写了调度算法**（拓扑序 bitmap 扫描）并加了 profiling
6. **快路径有 cache 行预算**：`static_assert` 守着（`rte_graph_worker_common.h:rte_node`）

## 8.7 接下来

- **09 章**：rte_eventdev 与 dispatcher —— 第三种编程模型。
  前两种里包都属于「某个队列」；eventdev 里，**包被投递给订阅它的处理者**。
