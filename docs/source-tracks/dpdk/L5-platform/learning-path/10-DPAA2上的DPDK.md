---
description: "DPAA2 是 NXP 的数据面加速架构，DPDK 在它上面有一套完全不同于 x86 的玩法：硬件 mempool、DPNI 硬件解析、QBMAN 取帧、多 portal 通道。本文把 drivers/net/dpaa2 与 drivers/mempool/dpaa2 拆开看。"
---

# DPAA2 上的 DPDK：硬件 mempool 与 DPNI

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：DPAA2 的硬件 mempool 与软件 mempool 有何不同、DPNI 硬件解析写进 buffer 头的四类信息、QBMAN 取帧路径、多 portal 通道模型、时间戳怎么落在 mbuf 动态字段上。 | 2026-12-02 |

> 前面九章讲的都是**通用 DPDK**。这一章讲一个**具体的平台**：
> NXP 的 DPAA2。
>
> 为什么单独讲它？两个理由：
>
> 1. **它跟站上另一条线直接相关** ——
>    [数据面：DPDK · VPP](../../../dataplane/L1-environment/lx2160使用dpdk/index.md)
>    那个合集里的 NXP2160、CDU、fastgtpu 项目，跑的就是这个平台。
> 2. **它的玩法跟 x86 完全不同** ——
>    硬件 mempool、硬件解析、QBMAN 取帧。
>    在 x86 上学的那些「软件包办一切」的直觉，在这里会失效。
>
> 读完之后你应该能回答：
> 1. 硬件 mempool 和软件 mempool 到底差在哪？
> 2. DPNI 往 buffer 头里写了哪四类信息？
> 3. DPAA2 的「通道」和 i40e 的「队列」有什么不同？

本文所有行号基于 `/Users/growduduan/cwork/dpdk`（`27.03.0-rc0`）。

## 10.1 两条完全不同的路

| | x86 + i40e | DPAA2 |
| --- | --- | --- |
| buffer 从哪来 | **软件** mempool 分配，DMA 地址写回描述符 | **硬件** buffer pool，网卡直接用 |
| 包解析 | CPU 解析 | **硬件** parser 写结果到 buffer 头 |
| 取帧 | 读网卡描述符 | **QBMAN**（队列/块管理器）软件 portal |
| 「队列」 | 一个 RX 队列 = 一批描述符 | **channel**（portal）+ buffer pool 的组合 |
| 内存 | CPU cache 友好 | buffer 在 **DPA** 内存里 |

**核心差别**：在 x86 上，网卡是一个「DMA 引擎」，需要软件给它指路；
在 DPAA2 上，网卡是一个**带自己内存和解析器的独立数据面**。

## 10.2 硬件 mempool

### 10.2.1 注册方式

```c
static const struct rte_mempool_ops dpaa2_mpool_ops = {
	.name = DPAA2_MEMPOOL_OPS_NAME,
	.alloc = rte_hw_mbuf_create_pool,
	.free = rte_hw_mbuf_free_pool,
	.enqueue = rte_hw_mbuf_free_bulk,
	.dequeue = rte_dpaa2_mbuf_alloc_bulk,
	.get_count = rte_hw_mbuf_get_count,
	.populate = dpaa2_populate,
};

RTE_MEMPOOL_REGISTER_OPS(dpaa2_mpool_ops);
```

`drivers/mempool/dpaa2/dpaa2_hw_mempool.c:dpaa2_mpool_ops`。

**注意注册宏是 `RTE_MEMPOOL_REGISTER_OPS`** —— 和软件 ring 那个
（`drivers/mempool/ring/rte_mempool_ring.c`）是同一套机制，
这就是 26.11 那次「mempool 驱动化」的意义：硬件 mempool 和软件 mempool
从此有了**同一种接入方式**。

### 10.2.2 和软件 mempool 的关键差别

| | 软件 ring mempool | DPAA2 硬件 mempool |
| --- | --- | --- |
| `.alloc` | 在软件堆上切一块内存 | `rte_hw_mbuf_create_pool` —— **让硬件分配 buffer pool** |
| `.dequeue` | 从 ring 里取一个 mbuf 指针 | `rte_dpaa2_mbuf_alloc_bulk` —— **从硬件要一批 buffer** |
| 内存归属 | EAL 的 memzone（CPU 可直接读写） | **DPA 内存**，CPU 访问要走特殊路径 |
| `populate` | 软件填充对象 | `dpaa2_populate` —— 把 buffer pool 的地址表交给硬件 |

**最关键的一点**：硬件 mempool 里，**mbuf 结构体本身在软件侧**，
但它指向的**数据 buffer 在硬件侧**。取一个 mbuf 意味着
「从硬件要一块数据区，并把 mbuf 的地址信息填好」。

> **实践含义**：DPAA2 上不能用 `rte_mbuf_alloc()` 然后直接往里写数据 ——
> 那个 buffer 硬件不知道，网卡不会往里写。
> 必须用硬件 mempool 的 `dequeue`。

## 10.3 DPNI：硬件网络接口

DPNI = DPAA2 Network Interface，是硬件里的**数据面处理节点**。
它不是网卡驱动里的「网卡」，而是**硬件上的一个可编程处理块**。

驱动侧的实现在 `drivers/net/dpaa2/base/dpaa2_hw_dpni.c`。

### 10.3.1 硬件往 buffer 头里写什么

```c
layout.options = DPNI_BUF_LAYOUT_OPT_DATA_HEAD_ROOM |
		DPNI_BUF_LAYOUT_OPT_FRAME_STATUS |
		DPNI_BUF_LAYOUT_OPT_PARSER_RESULT |
		DPNI_BUF_LAYOUT_OPT_DATA_ALIGN
```

`drivers/net/dpaa2/base/dpaa2_hw_dpni.c:dpaa2_attach_bp_list`。

**这四个选项是硬件 buffer 的布局约定**：

| 选项 | 含义 |
| --- | --- |
| `DATA_HEAD_ROOM` | 头部预留空间 —— **软件可以直接在协议头位置写东西** |
| `FRAME_STATUS` | 硬件写帧状态（错误、校验和结果等） |
| `PARSER_RESULT` | **硬件 parser 的解析结果** —— 五元组、协议类型、头部长度 |
| `DATA_ALIGN` | 数据对齐约定 |

> **`PARSER_RESULT` 是 DPAA2 最有价值的能力**：
> 硬件在收包时就把五元组解析出来，**直接写在 buffer 头里**。
> 软件读转发表时不用再解析 IP/TCP 头 —— 在高 PPS 场景下，
> 这一项能省掉可观的 CPU。

而 `dpaa2_dev_rx_parse()`（`drivers/net/dpaa2/dpaa2_rxtx.c:dpaa2_dev_rx_parse`）
就是从 buffer 头把这份解析结果读出来，填进 mbuf。

### 10.3.2 硬件转发也支持

```c
tc_cfg.dist_mode = DPNI_DIST_MODE_HASH;
```

`drivers/net/dpaa2/base/dpaa2_hw_dpni.c:rte_pmd_dpaa2_set_custom_hash`。

DPNI 可以按哈希做分发 —— 也就是硬件级哈希分发，
把包直接送到对应的 buffer pool。配合 07 章的 rte_flow，
DPAA2 上能做的硬件卸载比 x86 多。

## 10.4 收包路径：QBMAN

### 10.4.1 与 i40e 的对照

i40e 的收包是「读描述符 → 看 DD 位 → 补位」；
DPAA2 的收包是「**从 QBMAN portal 拉一批帧描述符**」。

核心函数：

```c
dpaa2_dev_rx_common(void *queue, struct rte_mbuf **bufs, uint16_t nb_pkts,
		    bool by_channel)
```

`drivers/net/dpaa2/dpaa2_rxtx.c:dpaa2_dev_rx_common`。

里面用到的 QBMAN 类型：

| 类型 | 是什么 |
| --- | --- |
| `struct qbman_result` | 从队列拉回来的**一个结果**（可能是一个帧，也可能是错误） |
| `struct qbman_swp` | **软件 portal** —— 软件访问硬件队列的窗口 |
| `struct qbman_pull_desc` | 拉取描述符，告诉硬件「我要几个」 |
| `const struct qbman_fd` | **帧描述符** —— 数据在哪、多长、哪个 buffer pool |

### 10.4.2 帧描述符变成 mbuf

```c
eth_fd_to_mbuf(const struct qbman_fd *fd,
```

`drivers/net/dpaa2/dpaa2_rxtx.c:eth_fd_to_mbuf`。还有分段版本 `eth_sg_fd_to_mbuf()`。

反方向是 `eth_mbuf_to_fd()`和 `eth_mbuf_to_sg_fd()`。

> **分段（SG）在这里是硬件层面的概念**：
> `qbman_fd` 里带一个「分段表」指针，描述这个包散落在哪几块 buffer 里。
> 06 章讲的「分段链」在 DPAA2 上有硬件对应物。

### 10.4.3 预取

```c
dpaa2_dev_prefetch_next_psr(const struct qbman_result *dq)
```

`dpaa2_rxtx.c:dpaa2_dev_prefetch_next_psr`，以及 `dpaa2_dev_prefetch_rx()`、
`dpaa2_dev_prefetch_rx_channel()`。

DPAA2 的 buffer 在硬件内存里，取数据比 x86 的普通内存慢，
所以预取比 x86 上更重要。

## 10.5 「通道」：DPAA2 特有的维度

DPAA2 的一个接收队列不是一个东西，而是**「软件 portal + 若干 buffer pool」**的组合。

```c
if (by_channel) {
	if (unlikely(!DPAA2_PER_LCORE_ETHRX_DPIO)) {
		ret = dpaa2_affine_qbman_ethrx_swp();
		...
	}
	swp = DPAA2_PER_LCORE_ETHRX_PORTAL;
}
```

`drivers/net/dpaa2/dpaa2_rxtx.c:dpaa2_dev_rx_common`。

**每个 lcore 有一个自己的 portal**（`DPAA2_PER_LCORE_ETHRX_PORTAL`），
而且要求**亲和**（`dpaa2_affine_qbman_ethrx_swp()`）。

| | i40e 的队列 | DPAA2 的通道 |
| --- | --- | --- |
| 数量 | 端口 × 队列号 | 端口 × 队列 × **channel** |
| 软件访问方式 | 读设备 BAR 里的描述符数组 | **portal**（软件窗口） |
| 亲和性 | 建议（NUMA） | **强制**（portal 绑核） |

驱动在初始化时挂四个候选实现（`drivers/net/dpaa2/dpaa2_ethdev.c:dpaa2_dev_init`）：

```c
eth_dev->rx_pkt_burst = dpaa2_dev_loopback_rx;   /* :3490 */
...
eth_dev->rx_pkt_burst = dpaa2_dev_rx;             /* :3492 */
...
eth_dev->rx_pkt_burst = dpaa2_dev_prefetch_rx;    /* :3494 */
```

> **「loopback」这个实现值得注意**：DPAA2 支持硬件回环 ——
> 发出去的包直接从硬件绕回来，**不经过 CPU**。
> 这是 DPAA2 做性能测试和故障注入的利器。

## 10.6 时间戳落在动态字段上

```c
dpaa2_timestamp_dynfield(struct rte_mbuf *mbuf)
{
	return RTE_MBUF_DYNFIELD(mbuf,
		dpaa2_timestamp_dynfield_offset, rte_mbuf_timestamp_t *);
}
```

`drivers/net/dpaa2/dpaa2_rxtx.c:dpaa2_timestamp_dynfield`。

**硬件时间戳不塞进 mbuf 的固定字段，而是用「动态字段」机制**：

- mbuf 结构体里预留了 `dynfield1[9]` / `dynfield2`（05 章提过）
- 驱动在初始化时算好偏移量 `dpaa2_timestamp_dynfield_offset`
- 收包时把时间戳写进那个偏移指向的位置

> **这是 DPDK 动态字段机制的典型用法**：
> 标准结构体不变，驱动自己往预留区里塞东西，
> 应用用 `RTE_MBUF_DYNFIELD()` 按同样的偏移读出来。
> **偏移量必须由驱动和应用共享** —— 所以它通常通过设备参数传下去。

## 10.7 PTP / 1588

DPAA2 的 PTP 支持在 `drivers/net/dpaa2/dpaa2_ptp.c`（184 行），
条件编译开关是 `RTE_LIBRTE_IEEE1588`。

 DPDK 自带一个 L2 PTP v2 客户端示例：`examples/ptpclient/ptpclient.c`。
它的文件头写得很清楚：

> This application is a simple Layer 2 PTP v2 client. It shows delta values

它处理三种 PTP 报文（结构体 `sync_msg`、`follow_up_msg`、`delay_req_msg` 在 `examples/ptpclient/ptpclient.c`）：

| 结构 | 用途 |
| --- | --- |
| `struct rte_ptp_hdr` | 通用 PTP 头 |
| `struct rte_ptp_timestamp origin_tstamp` | 发起时间戳 |
| `struct rte_ptp_timestamp precise_origin_tstamp` | 精确发起时间戳 |

> **站上那条线的材料正好接这里**：
> [NXP 运行 VPP](../../../dataplane/L1-environment/nxp运行vpp.md)、
> [nxp 测试报告](../../../dataplane/L1-environment/nxp测试报告/index.md)、
> [CDU 的 NXP2160 PTP1588 v2 实现方案](../../../dataplane/L3-plugin-dev/cdu_nxp2160_ptp1588v2实现方案.md)
> —— 讲的都是**在 DPAA2 上把 PTP 打通**这件事。
> 本章给的是这些项目底下那层「DPDK 在 DPAA2 上怎么工作」的地基。

## 10.8 本章要点回顾

1. **硬件 mempool 与软件 mempool 是同一套接入机制**的不同实现
   （`RTE_MEMPOOL_REGISTER_OPS`，`dpaa2_hw_mempool.c:RTE_MEMPOOL_REGISTER_OPS`）
2. **硬件 mempool 里 mbuf 在软件侧、数据 buffer 在 DPA 侧** ——
   不能用 `rte_mbuf_alloc()` 拿 buffer 去喂网卡
3. **DPNI 往 buffer 头写四类信息**（`dpaa2_hw_dpni.c:dpaa2_attach_bp_list`），
   其中 `PARSER_RESULT` 意味着**硬件帮你解析五元组**
4. **取帧靠 QBMAN portal**（`dpaa2_rxtx.c:dpaa2_dev_rx_common`），不是读网卡描述符
5. **channel 比队列多一层**：portal 必须绑核
6. **时间戳用动态字段**（`dpaa2_rxtx.c:dpaa2_timestamp_dynfield`），偏移量由驱动与应用共享

## 10.9 接下来

- **11 章**：数据面卸载 —— cryptodev、ipsec、bpf 这三条把工作交给硬件的路。
- **12 章**：性能定位 —— telemetry、xstats、perf 与 PMU，怎么回答
  「瓶颈在哪一层」。
