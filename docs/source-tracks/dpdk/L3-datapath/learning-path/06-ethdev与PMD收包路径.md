---
description: "一个包从网卡的接收描述符变成 mbuf，中间到底发生了什么？本文按 27.03 源码把这条链路拆开：ethdev 的设备模型、rte_eth_rx_burst 的四行、fast-path ops 怎么装上去、PCI 设备怎么变成端口，并以 i40e 为例逐行读 i40e_recv_pkts()。"
---

# ethdev 与 PMD：一次收包的完整路径

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：`rte_eth_dev` 的设备模型、`rte_eth_rx_burst` 的四行、fast-path ops 的安装、PCI 设备到端口的转换，以及 i40e 收包路径的逐行解读。 | 2026-12-02 |

> 前面两章把内存和队列讲完了。这一章把**网卡这一侧**接上：
> 一个包从网卡的硬件描述符，变成你手里的 `struct rte_mbuf *`，
> 中间经过了哪些函数、哪些数据结构。
>
> 读完之后你应该能回答：
> 1. `rte_eth_rx_burst()` 本身做了什么？（答案：几乎什么都没做）
> 2. `struct rte_eth_dev` 现在在哪个头文件里？
> 3. 收包时网卡描述符不够用，驱动是怎么补上的？
> 4. 轮询模式和中断模式，差别落在代码的哪一行？

本文所有行号基于 `/Users/growduduan/cwork/dpdk`（`27.03.0-rc0`）。

## 6.1 ethdev：所有网卡共用的抽象

DPDK 不让你直接碰厂商驱动。它定义一层**通用设备模型**（ethdev = Ethernet device），
所有 PMD（网卡驱动）都按这个模型注册自己。

### 6.1.1 `struct rte_eth_dev`：一个端口的全部

```c
struct __rte_cache_aligned rte_eth_dev {
	eth_rx_burst_t rx_pkt_burst; /**< Pointer to PMD receive function */
	eth_tx_burst_t tx_pkt_burst; /**< Pointer to PMD transmit function */

	/** Pointer to PMD transmit prepare function */
	eth_tx_prep_t tx_pkt_prepare;
	/** Get the number of used Rx descriptors */
	eth_rx_queue_count_t rx_queue_count;
	/** Check the status of a Rx descriptor */
	eth_rx_descriptor_status_t rx_descriptor_status;
	...
	const struct eth_dev_ops *dev_ops; /**< Functions exported by PMD */
	/** Fast path flow API functions exported by PMD */
	const struct rte_flow_fp_ops *flow_fp_ops;
	struct rte_device *device; /**< Backing device */
	struct rte_intr_handle *intr_handle; /**< Device interrupt handle */

	RTE_ATOMIC(struct rte_eth_rxtx_callback *) post_rx_burst_cbs[RTE_MAX_QUEUES_PER_PORT];
	RTE_ATOMIC(struct rte_eth_rxtx_callback *) pre_tx_burst_cbs[RTE_MAX_QUEUES_PER_PORT];

	enum rte_eth_dev_state state; /**< Flag indicating the port state */
	void *security_ctx; /**< Context for security ops */
};
```

`lib/ethdev/ethdev_driver.h:rte_eth_dev`。

> **一处搬家**：这个结构体**不在 `rte_ethdev.h` 里**，而在
> `lib/ethdev/ethdev_driver.h`。按老文章去 `rte_ethdev.h` 找 `struct rte_eth_dev`
> 会扑空 —— 它现在是**驱动侧的私有头文件**，应用代码不该直接用它。

四个要点：

| 字段 | 说明 |
| --- | --- |
| `rx_pkt_burst` / `tx_pkt_burst` | **热路径函数指针**，PMD 的收包/发包实现 |
| `dev_ops` | 驱动导出的**慢路径**函数（配置、建队列、启动、停止） |
| `flow_fp_ops` | rte_flow 的快速路径操作（见 07 章） |
| `post_rx_burst_cbs` / `pre_tx_burst_cbs` | 应用注册的**收发前后回调** |

**快慢两条路径的分离是 DPDK 性能设计的关键**：
热路径上只做「读描述符 → 填 mbuf → 返回」，任何配置、任何加锁都不该出现在那里。

## 6.2 `rte_eth_rx_burst()`：四行

```c
rte_eth_rx_burst(uint16_t port_id, uint16_t queue_id,
```

`lib/ethdev/rte_ethdev.h:rte_eth_rx_burst`。

这个函数**本身几乎什么都不做**。它做的是：

1. 取 `rte_eth_fp_ops[port_id]`（fast-path ops 的数组）
2. 取该端口该队列的 `rx_queue_data`
3. 调 `p->rx_pkt_burst(qd, rx_pkts, nb_pkts)`
4. 打个 mbuf history 标记，可选地跑一下 `post_rx_burst_cbs`

**真正的活都在驱动里。** 这就是为什么「换一个网卡型号，性能差很多」——
因为热路径是每家自己写的。

### 6.2.1 fast-path ops 是怎么装上去的

```c
eth_dev_fp_ops_setup(struct rte_eth_fp_ops *fpo,
```

`lib/ethdev/ethdev_private.c:eth_dev_fp_ops_setup`。

它把 `struct rte_eth_dev` 里那些函数指针**拷贝**到一张以端口号为下标的表
（`rte_eth_fp_ops[]`）。拷贝而不是直接引用，是为了热路径上**只碰一张紧凑的表**，
少一次间接寻址。

> **多进程下的意义**：副进程有自己的 `rte_eth_dev` 副本，
> 但 fast-path ops 表是**进程本地**的，所以每个进程可以直接调驱动的收包函数。

## 6.3 从 PCI 设备到端口

```
rte_bus_scan()         lib/eal/common/eal_common_bus.c:60
    ↓
rte_bus_probe()        lib/eal/common/eal_common_bus.c:161
    ↓
pci_probe_device()     drivers/bus/pci/pci_common.c:183
    ↓  按 vendor_id / device_id 匹配驱动，调 drv->probe_device
rte_eth_dev_create()   lib/ethdev/ethdev_driver.c:311
    ↓  分配 struct rte_eth_dev，注册进 eth_devices[]
端口就绪
```

### 6.3.1 匹配逻辑

`pci_probe_device()`（`drivers/bus/pci/pci_common.c:pci_probe_device`）按 PCI 的
vendor id / device id 找驱动。找不到就没人认领这个设备 ——
**这就是「网卡在 lspci 里看得见，但端口列表是空的」的常见原因**。

它还做了一件事：

```c
if (pci_dev->device.numa_node < 0 && rte_socket_count() > 1)
	PCI_LOG(INFO, "Device %s is not NUMA-aware", pci_dev->name);
```

设备没有 NUMA 亲和性 → 多路机器上的性能陷阱（02 章讲过）。

## 6.4 配置：`rte_eth_dev_configure()`

```c
rte_eth_dev_configure(uint16_t port_id, uint16_t nb_rx_q, uint16_t nb_tx_q,
```

`lib/ethdev/rte_ethdev.c:rte_eth_dev_configure`。它把三样东西定下来：

| 参数 | 定的事 |
| --- | --- |
| `nb_rx_q` / `nb_tx_q` | 队列数（**每个核至少一个队列**） |
| `rxmode` | MTU、卸载能力、多队列模式（RSS / DCB / VMDq） |
| `intr_conf` | **中断模式** |

### 6.4.1 中断模式的开关

```c
struct rte_eth_intr_conf {
```

`lib/ethdev/rte_ethdev.h:rte_eth_intr_conf`。里面的位域 `lsc` / `rxq` / `rmv` 决定：

| 模式 | 配置 | 效果 |
| --- | --- | --- |
| **轮询**（默认） | 不开中断 | 核一直转，网卡有包就取 |
| **中断** | `intr_conf = { .intr_enable = 1 }` | 网卡有包才唤醒核 |

DPDK 的性能模型建立在轮询之上。**中断模式会引入两个致命开销**：

1. 上下文切换（内核 → 用户态）
2. 丢包（包到了但中断没来）

> **实践**： DPDK 的场景（网关、NFV、存储网络）几乎都用轮询。
> 中断模式只适合「流量很低但不能丢」的场合。

## 6.5 以 i40e 为例：一次收包

`i40e` 是 Intel 的 10GbE 网卡驱动，是读 PMD 的好例子 —— 代码规范、注释全。

### 6.5.1 挂上函数指针

```c
dev->rx_pkt_burst = i40e_recv_pkts;
```

`drivers/net/intel/i40e/i40e_ethdev.c:eth_i40e_dev_init`。

### 6.5.2 逐行读 `i40e_recv_pkts()`

入口在 `drivers/net/intel/i40e/i40e_rxtx.c:i40e_recv_pkts`。核心循环长这样：

```c
sw_ring = rxq->sw_ring;                                  /* :632 */

/* Check the DD bit first */
if (!(rx_status & (1 << I40E_RX_DESC_STATUS_DD_SHIFT)))   /* :642 */
	break;

nmb = rte_mbuf_raw_alloc(rxq->mp);                       /* :645 */

rxe = &sw_ring[rx_id];                                   /* :660 */
rte_prefetch0(sw_ring[rx_id].mbuf);                      /* :666 */

rxdp->read.pkt_addr = dma_addr;                          /* :682 */

rte_prefetch0(RTE_PTR_ADD(rxm->buf_addr, RTE_PKTMBUF_HEADROOM));  /* :688 */
rxm->nb_segs = 1;                                        /* :689 */
rxm->pkt_len = rx_packet_len;                            /* :691 */
rxm->data_len = rx_packet_len;                           /* :692 */
rxm->port = rxq->port_id;                                /* :693 */
rxm->ol_flags = 0;                                       /* :694 */
```

把这七步翻译成人话：

```mermaid
flowchart TD
    A["读网卡描述符<br/>检查 DD 位"] --> B{"DD 位有效?"}
    B -->|"否"| Z["没有包，退出"]
    B -->|"是"| C["rte_mbuf_raw_alloc<br/>拿一个替补 mbuf"]
    C --> D["从 sw_ring 取回旧 mbuf<br/>交付给应用"]
    D --> E["把替补 mbuf 的 DMA 地址<br/>写回描述符"]
    E --> F["预取数据区<br/>+ HEADROOM"]
    F --> G["填 mbuf 元信息<br/>len / port / flags"]
```

### 6.5.3 关键点一：DD 位是「网卡写完了」的标志

```c
if (!(rx_status & (1 << I40E_RX_DESC_STATUS_DD_SHIFT)))
```

`i40e_rxtx.c:i40e_recv_pkts`。**DD = Descriptor Done**。网卡把包写进内存后，会在描述符的状态位里置上 DD。

**这是所有 PMD 的通用套路**：读描述符 → 看完成位 → 没完成就说明队列是空的。

### 6.5.4 关键点二：描述符不够用，要拿替补顶上

```c
nmb = rte_mbuf_raw_alloc(rxq->mp);
```

`i40e_rxtx.c:i40e_recv_pkts`。网卡描述符的数量是**固定的**（比如 1024 个），而包是连续的。
所以每次网卡把一个描述符用掉，驱动必须**马上补一个新的 mbuf 上去**，
否则描述符用光，网卡就收不了包了。

```c
rxdp->read.pkt_addr = dma_addr;
```

`i40e_rxtx.c:i40e_recv_pkts` —— 把替补 mbuf 的 DMA 地址写回描述符。**网卡下次收包就直接写进这块内存**，
这就是零拷贝：包从网卡到应用，**一次 memcpy 都没有**。

### 6.5.5 关键点三：sw_ring 是「网卡侧」和「应用侧」的交接面

```c
rxe = &sw_ring[rx_id];
```

`i40e_rxtx.c:i40e_recv_pkts`。网卡描述符（`rxdp`）在**网卡的内存**里（PCI BAR 空间），
应用不能直接读 —— 那会造成不可缓存的访存。

所以 i40e 维护了一张**软件环** `sw_ring`：每项存一个 mbuf 指针。
网卡写完包后，驱动把 mbuf 从 `sw_ring` 取出来交给应用，同时把替补 mbuf
挂回去，并写好 DMA 地址。

> **这就是 DPDK 的「ring」在硬件层面的样子**：
> 一圈描述符 + 一圈软件指针，两圈通过「补位」维持同步。
> 04 章讲的 `rte_ring` 是同一套思想的软件实现。

### 6.5.6 关键点四：预取

```c
rte_prefetch0(sw_ring[rx_id].mbuf);
rte_prefetch0(RTE_PTR_ADD(rxm->buf_addr, RTE_PKTMBUF_HEADROOM));
```

`i40e_rxtx.c:i40e_recv_pkts` 里两次预取：。第一次预取 mbuf 指针，第二次预取**数据区**。

数据区的地址 = `buf_addr + RTE_PKTMBUF_HEADROOM`（05 章那个编译期常量，
默认 128）—— 因为数据不是从 buffer 开头开始的。

## 6.6 收包路径全景

```mermaid
sequenceDiagram
    participant NIC as 网卡
    participant DRV as i40e 驱动
    participant SW as sw_ring
    participant APP as 应用

    NIC->>DRV: 描述符 DD 位置位
    DRV->>DRV: rte_mbuf_raw_alloc 取替补
    DRV->>SW: 取下旧 mbuf
    DRV->>NIC: 写回替补的 DMA 地址
    DRV->>DRV: 填 mbuf 元信息
    DRV-->>APP: rx_pkt_burst 返回 mbuf 数组
```

## 6.7 一个已经消失的 PMD：KNI

这一节单独讲，因为它是 DPDK 历史上**最有名的一个 PMD**，也因为
**它已经不在了**。

```
$ find ~/cwork/dpdk -iname "*kni*"
（零命中）
```

KNI（Kernel Network Interface）是 DPDK 提供的一个虚拟网卡驱动：
让用户态程序收发的包**通过一个内核模块交给内核协议栈**，
于是同一个网卡上的包，一部分进内核（走内核协议栈），
一部分留在用户态（DPDK 应用自己处理）—— 这在网关、防火墙场景里很常见。

**它被上游删除了**：

```c
commit f78c100bc87119c6a94130a6689d773afdaa9d98
Author: Stephen Hemminger <stephen@networkplumber.org>
Date:   Tue Aug 1 09:05:00 2023 -0800

    remove KNI

    The KNI driver had design flaws such as calling userspace with kernel
    mutex held that made it prone to deadlock. The design also introduced
    security risks because the kernel driver trusted the userspace
    (DPDK) kni interface. The kernel driver was never reviewed by the
    upstream kernel community and would never have been accepted.

    And since the Linux kernel API is not stable, it was a continual
    source of maintenance issues especially with distribution kernels.

    There are better ways to inject packets into the kernel such as
    virtio_user, tap and XDP drivers. All of these do not need out
    of tree kernel drivers.

    The deprecation was announced in 22.11 release
```

删除的规模：**54 个文件、6533 行**。被删掉的包括
`lib/kni/rte_kni.c`（843 行）、`lib/port/rte_port_kni.c`（515 行）等等。

### 6.7.1 删掉的理由

| 理由 | 说明 |
| --- | --- |
| **死锁风险** | 持有内核 mutex 时回调用户态 |
| **安全问题** | 内核驱动无条件信任用户态传进来的数据 |
| **进不了主线** | 内核驱动从未被上游内核社区审查，永远不会被接受 |
| **维护成本** | 内核 API 不稳定，各发行版都要单独跟 |

弃用早在 **22.11** 就宣布了，实际删除在 **23.11**。

### 6.7.2 替代方案

提交信息里点名了三条路，在当前这棵树里都能找到：

| 替代方案 | 目录 | 说明 |
| --- | --- | --- |
| **virtio_user** | `drivers/net/virtio/` | 虚拟机里的标准 virtio 通道，主线内核自带 |
| **tap** | `drivers/net/tap/` | 通过 Linux 的 `/dev/net/tun` 交给内核 |
| **XDP** | `drivers/net/af_xdp/` | AF_XDP 套接字，绕过内核协议栈直接收发 |
| （顺带）af_packet | `drivers/net/af_packet/` | 通过 `AF_PACKET` socket |

> **这四条都不需要 out-of-tree 内核模块** —— 这正是删除 KNI 的核心收益。
>
> **注意别把两件事搞混**：
> DPDK 的 KNI（已删）和 **VPP 自己的 KNI 插件**（还在）不是一回事。
> VPP 的 KNI 走的是它自己的 `libkni` 内核模块，**依然有效** ——
> 站上「数据面：DPDK · VPP」那条线里的 fastup KNI 设计就属于这一类。

## 6.8 本章要点回顾

1. **`struct rte_eth_dev` 在 `lib/ethdev/ethdev_driver.h:rte_eth_dev`**，
   不在 `rte_ethdev.h` 里
2. **`rte_eth_rx_burst()` 几乎什么都不做**（`rte_ethdev.h:rte_eth_rx_burst`），
   它只是转到驱动的 `rx_pkt_burst`
3. **快慢路径分离**：热路径只有函数指针，慢路径在 `dev_ops` 里
4. **DD 位**是「网卡写完了」的标志（`i40e_rxtx.c:i40e_recv_pkts`）
5. **描述符补位**是零拷贝的关键（取替补 mbuf、把 DMA 地址写回描述符）
6. **sw_ring 是网卡侧与应用侧的交接面**，硬件 ring 不可直接读

## 6.9 接下来

- **07 章**：rte_flow —— 把「匹配什么包」「对它做什么」这两件事，
  从 CPU 搬到网卡硬件上去做。现代 DPDK 数据面的核心 API。
