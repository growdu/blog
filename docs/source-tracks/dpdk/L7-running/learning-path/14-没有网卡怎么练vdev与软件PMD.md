---
description: "手上没有网卡也能把 DPDK 跑起来：vdev 是一条与 PCI 平级的总线，net_ring / net_null / net_pcap 这些软件网卡怎么注册、怎么被 --vdev 拉起来，以及它们能替代真卡到什么程度、替代不了什么。源码基于 27.03.0-rc0。"
---

# 没有网卡怎么练：vdev 与软件 PMD

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：vdev 总线的注册与匹配机制、`--vdev` 从命令行到端口的完整链路、net_ring 软件网卡的收发实现、23 个网卡类 vdev 的用途分类，以及 vdev 与真网卡的能力边界。 | 2026-12-02 |

> 前面六站讲的都是「DPDK 内部怎么工作」。
> 这一站换一个问题：**你手上没有网卡，怎么练？**
>
> 读完之后你应该能回答：
> 1. `--vdev=net_ring0` 这一串字符，在源码里被哪几层代码接力处理？
> 2. vdev 是一条总线还是一种设备？它跟 PCI 总线是什么关系？
> 3. `net_ring` 这个软件网卡的「收包」到底做了什么？
> 4. 有了 vdev，什么时候还是必须上真卡？

本文所有行号基于 `/Users/growduduan/cwork/dpdk`（`27.03.0-rc0`，
`git describe` = `v26.11-1-gddb3b0c47d`）。

> **本文不讨论**：巨页与内存（02 章）、EAL 启动主流程（03 章）、
> mbuf 的字段布局（05 章）、硬件卸载（11 章）。
> 这里只讲「没有硬件时，DPDK 用什么顶上」这一件事。

## 14.1 问题边界：为什么需要 vdev

DPDK 的数据面是围着**真网卡**建的：收包靠网卡的中断描述符，发包靠网卡的
发送队列，性能全靠「网卡 DMA + 用户态轮询」这一套。
没有网卡，这套东西学不动 —— 但绝大多数人第一次学 DPDK 时手上并没有卡。

上游给出的答案是 **vdev（virtual device）**：把「设备」这个概念从
「PCI 上一块物理卡」扩展成「一条命令就能造出来的虚拟设备」。

代价是它**不是网卡**。它没有 DMA、没有队列、没有中断、没有 RSS。
但它把 ethdev 这一层的全部语义完整地保留了下来 ——
`rte_eth_rx_burst()` 怎么调、`rte_mbuf` 怎么来、队列怎么建、
端口怎么统计，vdev 上跑出来的行为和真卡一模一样。

> **一句话定位**：vdev 让你在**语义层**学 DPDK，在**性能层**什么都学不到。

## 14.2 vdev 是一条总线

DPDK 的设备抽象叫**总线（bus）**。总线负责三件事：
枚举设备、把设备匹配到驱动、调用驱动的 probe。
真网卡走 **PCI 总线**（`drivers/bus/pci/`），vdev 走 **vdev 总线**
（`drivers/bus/vdev/`）。

```text
dpdk/drivers/bus/
├── pci/          # 枚举 /sys/bus/pci 下的设备
├── vdev/         # 枚举「命令行里写出来的」设备
├── vmbus/  platform/  dpaa/  cdx/  uacce/  ifpga/
└── auxiliary/
```

vdev 总线的全部实现就在一个文件里：`drivers/bus/vdev/vdev.c`（618 行）。
它的结构体长这样：

```c
static struct rte_bus rte_vdev_bus = {
	.scan = vdev_scan,
	.probe = rte_bus_generic_probe,
	.free_device = vdev_free_device,
	.cleanup = vdev_cleanup,
	.find_device = vdev_find_device,
	.match = vdev_bus_match,
	.probe_device = vdev_probe_device,
	.unplug_device = vdev_unplug_device,
	.parse = vdev_parse,
	.dma_map = vdev_dma_map,
	.dma_unmap = vdev_dma_unmap,
	.get_iommu_class = vdev_get_iommu_class,
	.dev_iterate = rte_bus_generic_dev_iterate,
};
```

`drivers/bus/vdev/vdev.c:rte_vdev_bus`。注册在 `drivers/bus/vdev/vdev.c:RTE_REGISTER_BUS`（`RTE_REGISTER_BUS(vdev, rte_vdev_bus)`）。

> **注意这个结构体里没有 `.hotplug`**。
> vdev 设备不会热插拔 —— 它是你启动时用命令行写出来的，
> 进程活着就一直在，进程死了就没了。

## 14.3 `--vdev=net_ring0` 的完整链路

这一串字符要经过四层代码才会变成一个能收发的端口。

### 14.3.1 第一层：命令行解析

```c
LIST_ARG("--vdev", NULL, "Add a virtual device to the system; format=<driver><id>[,key=val,...]", vdev)
```

`lib/eal/common/eal_option_list.h:vdev`。

`LIST_ARG` 意味着这个选项**可以重复写** —— 要加两个虚拟设备就写两次 `--vdev`。
格式是 `<driver><id>[,key=val,...]`，即「驱动名 + 设备编号 + 可选参数」。

解析完的参数先进 EAL 的 devargs 队列：

```c
TAILQ_FOREACH(arg, &args.vdev, next)
	if (eal_option_device_add(RTE_DEVTYPE_VIRTUAL, arg->arg) < 0)
		return -1;
```

`lib/eal/common/eal_common_options.c:eal_parse_args`。
`-a`（允许列表）和 `-b`（阻止列表）都走 `lib/eal/common/eal_common_options.c:eal_option_device_add`，三种设备类型走同一个入口。

### 14.3.2 第二层：总线扫描，把 devargs 变成设备

```c
/* for virtual devices we scan the devargs_list populated via cmdline */
RTE_EAL_DEVARGS_FOREACH(rte_vdev_bus.name, devargs) {

	dev = calloc(1, sizeof(*dev));
	...
	dev->device.devargs = devargs;
	dev->device.numa_node = SOCKET_ID_ANY;
	dev->device.name = devargs->name;

	rte_bus_add_device(&rte_vdev_bus, &dev->device);
	...
}
```

`drivers/bus/vdev/vdev.c:vdev_scan`。

**这一步是 vdev 和 PCI 最大的区别**：PCI 总线是去 `/sys/bus/pci/devices/`
底下扒真实设备，vdev 总线是去**命令行给的清单**里扒。
所以 vdev 的「设备枚举」本质上是「字符串解析」。

另外 `drivers/bus/vdev/vdev.c:vdev_scan` 里有一段特殊逻辑：如果当前进程是 secondary，
它会通过多进程通道向 primary 发一个 `VDEV_SCAN_REQ`，
把 primary 那边已经造好的 vdev 列表要过来。
**vdev 是可以跨进程共享的** —— 这也是为什么 `--vdev` 写一次，
主从两个进程看到的是同一组虚拟设备。

### 14.3.3 第三层：名字匹配到驱动

```c
static bool
vdev_bus_match(const struct rte_driver *drv, const struct rte_device *dev)
{
	const char *name = dev->name;

	/* Check driver name match */
	if (strncmp(drv->name, name, strlen(drv->name)) == 0)
		return true;

	/* Check driver alias match */
	if (drv->alias && strncmp(drv->alias, name, strlen(drv->alias)) == 0)
		return true;

	return false;
}
```

`drivers/bus/vdev/vdev.c:vdev_bus_match`。

这里是**前缀匹配**，不是精确匹配，有两个后果：

1. `--vdev=net_ring0` 匹配到驱动 `net_ring`，剩下的 `0` 是实例编号。
2. `--vdev=net_ringsomething` **也会**匹配到 `net_ring` 驱动 ——
   驱动名是前缀就行。写错名字不一定报错，可能悄悄匹配到别的驱动。

同一份逻辑在 `vdev_parse`里又写了一遍，供 EAL 查询用。

### 14.3.4 第四层：驱动 probe

```c
static int
vdev_probe_device(struct rte_driver *drv, struct rte_device *dev)
{
	struct rte_vdev_device *vdev_dev = RTE_BUS_DEVICE(dev, *vdev_dev);
	struct rte_vdev_driver *vdev_drv = RTE_BUS_DRIVER(drv, *vdev_drv);
	const char *name;
	enum rte_iova_mode iova_mode;

	name = rte_vdev_device_name(vdev_dev);
	...
	iova_mode = rte_eal_iova_mode();
	if ((vdev_drv->drv_flags & RTE_VDEV_DRV_NEED_IOVA_AS_VA) && (iova_mode == RTE_IOVA_PA)) {
		VDEV_LOG(ERR, "%s requires VA IOVA mode but current mode is PA, not initializing",
				name);
		return -1;
	}

	return vdev_drv->probe(vdev_dev);
}
```

`drivers/bus/vdev/vdev.c:vdev_probe_device`。

注意中间那个 IOVA 判断：**有些 vdev 驱动只能工作在 VA 模式下**
（标志 `RTE_VDEV_DRV_NEED_IOVA_AS_VA`，定义在
`drivers/bus/vdev/bus_vdev_driver.h:RTE_VDEV_DRV_NEED_IOVA_AS_VA`）。
vdev 总线自己也会影响整个进程的 IOVA 模式选择：

```c
static enum rte_iova_mode
vdev_get_iommu_class(void)
{
	...
	RTE_BUS_FOREACH_DEV(dev, &rte_vdev_bus) {
		name = rte_vdev_device_name(dev);
		if (vdev_parse(name, &driver))
			continue;

		if (driver->drv_flags & RTE_VDEV_DRV_NEED_IOVA_AS_VA)
			return RTE_IOVA_VA;
	}

	return RTE_IOVA_DC;
}
```

`drivers/bus/vdev/vdev.c:vdev_get_iommu_class`。

> **这就是 03 章那个 IOVA 决策树的一条分支**：
> 加一个要求 VA 模式的 vdev，可能把整个进程的地址模式从 PA 翻成 VA。
> 排查「明明配了物理地址怎么变成虚拟地址了」时，记得看一眼 `--vdev` 参数。

### 14.3.5 整条链路画出来

前半段：从命令行到「设备」。

```mermaid
flowchart TD
    A["命令行 --vdev=net_ring0"] --> B["eal_option_list.h<br/>LIST_ARG --vdev"]
    B --> C["eal_common_options.c<br/>eal_option_device_add(VIRTUAL)"]
    C --> D["devargs 队列"]
    D --> E["vdev.c vdev_scan<br/>RTE_EAL_DEVARGS_FOREACH"]
    E --> F["rte_bus_add_device<br/>得到 struct rte_vdev_device"]
```

后半段：从「设备」到「端口」。

```mermaid
flowchart TD
    A["rte_vdev_device"] --> B["vdev.c vdev_bus_match<br/>驱动名/别名前缀匹配"]
    B --> C["vdev.c vdev_probe_device<br/>IOVA 模式检查"]
    C --> D["vdev_drv->probe()"]
    D --> E["net_ring 的 rte_pmd_ring_probe"]
    E --> F["rte_eth_vdev_allocate<br/>拿到 ethdev 槽位"]
```

## 14.4 驱动侧要做什么：`rte_eth_vdev_allocate`

网卡类的 vdev 驱动，probe 的第一步都是给自己申请一个 ethdev 槽位：

```c
static inline struct rte_eth_dev *
rte_eth_vdev_allocate(struct rte_vdev_device *dev, size_t private_data_size)
{
	struct rte_eth_dev *eth_dev;
	const char *name = rte_vdev_device_name(dev);

	eth_dev = rte_eth_dev_allocate(name);
	if (!eth_dev)
		return NULL;

	if (private_data_size) {
		eth_dev->data->dev_private = rte_zmalloc_socket(name,
			private_data_size, RTE_CACHE_LINE_SIZE,
			dev->device.numa_node);
		...
	}

	eth_dev->device = &dev->device;
	eth_dev->intr_handle = NULL;

	eth_dev->data->numa_node = dev->device.numa_node;
	return eth_dev;
}
```

`lib/ethdev/ethdev_vdev.h:rte_eth_vdev_allocate`。

三个要点：

1. **这个头文件是内部头**（在 `lib/ethdev/` 下，不在 `lib/ethdev/include/`），
   应用代码看不到，也不该看。
2. `rte_eth_dev_allocate()` 在 `lib/ethdev/ethdev_driver.c:rte_eth_dev_allocate`，
   真正干活的是 PCI 那边的同类函数，两边共用同一个 ethdev 设备表。
   **这是「vdev 和真卡在 ethdev 层完全一样」的根因**。
3. `rte_zmalloc_socket(..., dev->device.numa_node)` —— 私有数据按
   **vdev 自己的 NUMA 节点**分配。而 vdev 设备默认是
   `SOCKET_ID_ANY`（`vdev.c:insert_vdev`、`vdev.c:vdev_scan`），所以实际落点由 socket_id 决定。

## 14.5 `net_ring`：一个真的能用的软件网卡

`net_ring` 是最值得先读的一个软件网卡，因为它的实现只有 800 行，
而且「收发」一目了然。

### 14.5.1 注册

```c
static struct rte_vdev_driver pmd_ring_drv = {
	.driver.alias = "eth_ring",
	.probe = rte_pmd_ring_probe,
	.remove = rte_pmd_ring_remove,
};

RTE_PMD_REGISTER_VDEV(net_ring, pmd_ring_drv);
RTE_PMD_REGISTER_PARAM_STRING(net_ring,
	ETH_RING_NUMA_NODE_ACTION_ARG "=name:node:action(ATTACH|CREATE)");
```

`drivers/net/ring/rte_eth_ring.c:pmd_ring_drv`。

注册宏本身：

```c
#define RTE_PMD_REGISTER_VDEV(nm, vdrv)\
RTE_INIT(vdrvinitfn_ ##vdrv)\
{\
	(vdrv).driver.name = RTE_STR(nm);\
	rte_vdev_register(&vdrv);\
} \
RTE_PMD_EXPORT_NAME(nm)
```

`drivers/bus/vdev/bus_vdev_driver.h:RTE_PMD_REGISTER_VDEV`。

宏把 `nm` 同时用作**驱动名**（`net_ring`）和**导出符号名**。
而 `pmd_ring_drv.driver.alias = "eth_ring"` 又给了第二个可匹配的名字 ——
所以 `--vdev=net_ring0` 和 `--vdev=eth_ring0` 都能找到这个驱动。

> **别名机制是 DPDK 的历史包袱**：网卡驱动的名字在 ethdev 世界里
> 习惯叫 `eth_xxx`（eth_ring、eth_tap、eth_null），
> 而 vdev 世界里习惯叫 `net_xxx`。两个都留着，是为了兼容十几年前的名字。

### 14.5.2 「收包」就是从 ring 里取

```c
static uint16_t
eth_ring_rx(void *q, struct rte_mbuf **bufs, uint16_t nb_bufs)
{
	unsigned int i;
	void **ptrs = (void *)&bufs[0];
	struct ring_queue *r = q;
	const uint16_t nb_rx = (uint16_t)rte_ring_dequeue_burst(r->rng,
			ptrs, nb_bufs, NULL);
	for (i = 0; i < nb_rx; i++)
		bufs[i]->port = r->in_port;
	if (r->rng->flags & RING_F_SC_DEQ)
		r->rx_pkts += nb_rx;
	else
		rte_atomic_fetch_add_explicit(&r->rx_pkts, nb_rx, rte_memory_order_relaxed);
	return nb_rx;
}
```

`drivers/net/ring/rte_eth_ring.c:eth_ring_rx`。

**整个「网卡」的收包逻辑就是 `rte_ring_dequeue_burst()`** ——
从软件队列里取 mbuf 指针，补上 `port` 字段，返回个数。
发包是对称的 `rte_ring_enqueue_burst()`。

> **由此可见**：DPDK 的数据面本质是「mbuf 指针在队列之间流动」。
> 网卡的 DMA 只是其中一种搬运方式，`net_ring` 用软件队列搬，
> 两者对上层完全一样。04 章讲的 ring 机制在这里直接派上用场。

### 14.5.3 驱动 ops 表

```c
static const struct eth_dev_ops ops = {
	.dev_close = eth_dev_close,
	.dev_start = eth_dev_start,
	.dev_stop = eth_dev_stop,
	.dev_set_link_up = eth_dev_set_link_up,
	.dev_set_link_down = eth_dev_set_link_down,
	.dev_configure = eth_dev_configure,
	.dev_infos_get = eth_dev_info,
	.rx_queue_setup = eth_rx_queue_setup,
	.tx_queue_setup = eth_tx_queue_setup,
	.link_update = eth_link_update,
	.stats_get = eth_stats_get,
	.stats_reset = eth_stats_reset,
	...
};
```

`drivers/net/ring/rte_eth_ring.c:ops`。

对比 06 章讲的 i40e：这里的慢路径操作**几乎全是空壳**
（`drivers/net/ring/rte_eth_ring.c:eth_dev_configure` 直接 `return 0`）。
因为软件网卡没有可配置的东西 —— 没有 MTU 协商，没有 offload 开关，
没有队列上限以外的约束。

> **这就是 vdev 的能力上限的源码形态**：
> 慢路径是空的，快路径是队列操作。
> 硬件相关的一切（RSS、offload、MTU、链路协商）都无处安放。

### 14.5.4 两条路：命令行造 vs 代码造

`net_ring` 有两种用法，一种在命令行，一种在代码里。

**命令行**：`--vdev=net_ring0`，probe 走 `rte_pmd_ring_probe`，
里面会按参数创建或附着（`DEV_CREATE` / `DEV_ATTACH`，枚举在 `drivers/net/ring/rte_eth_ring.c:dev_action`），
参数用 `nodeaction=` 指定「哪个节点上的哪个名字」：

```c
#define ETH_RING_NUMA_NODE_ACTION_ARG	"nodeaction"
...
RTE_PMD_REGISTER_PARAM_STRING(net_ring,
	ETH_RING_NUMA_NODE_ACTION_ARG "=name:node:action(ATTACH|CREATE)");
```

`drivers/net/ring/rte_eth_ring.c:ETH_RING_NUMA_NODE_ACTION_ARG`（用在 `drivers/net/ring/rte_eth_ring.c:RTE_PMD_REGISTER_PARAM_STRING` 里）。

**代码里**：直接用库 API 把已有的 ring 变成一个网卡端口 ——
```c
int rte_eth_from_rings(const char *name,
		struct rte_ring * const rx_queues[],
		const unsigned nb_rx_queues,
		struct rte_ring *const tx_queues[],
		const unsigned nb_tx_queues,
		const unsigned numa_node);
```
声明在 `drivers/net/ring/rte_eth_ring.h:rte_eth_from_rings`，实现在
`drivers/net/ring/rte_eth_ring.c:rte_eth_from_rings`。
还有个快捷版 `rte_eth_from_ring()`，一个 ring 当收发两用。

这个 API 在源码里的实现方式很有意思：它把栈上的参数指针塞进一个
per-lcore 变量，probe 时再取出来 ——

```c
/* rte_eth_from_rings() stashes a pointer to its on-stack args here */
static RTE_DEFINE_PER_LCORE(struct ring_internal_args *, eth_ring_internal_args);
```

`drivers/net/ring/rte_eth_ring.c:ring_internal_args`，probe 里的取出点在 `drivers/net/ring/rte_eth_ring.c:rte_pmd_ring_probe`。

> **这是 DPDK 里常见的一种「上下文传递」手法**：因为 probe 是总线统一调用的，
> 签名里没法带业务参数，只能借 per-lcore 变量搭把手。
> 04 章讲的 per-lcore cache 机制在这里又露了一次头。

## 14.6 软件网卡清单

`drivers/net/` 下能作为 vdev 注册的网卡驱动，一共 21 个名字（tap 一个驱动注册了两个名字）。
`RTE_PMD_REGISTER_VDEV(` 的注册点如下（按用途分组）：

| 用途 | vdev 名 | 注册位置 | 说明 |
| --- | --- | --- | --- |
| 纯软件回环 | `net_null` | `drivers/net/null/rte_eth_null.c:pmd_null_drv` | 收包时凭空造包、发包直接丢掉 |
| 抓包回放 | `net_pcap` | `drivers/net/pcap/pcap_ethdev.c:pmd_pcap_drv` | 从 pcap 文件读、从 pcap 文件写 |
| 内核隧道 | `net_tap` / `net_tun` | `drivers/net/tap/rte_eth_tap.c:pmd_tap_drv`、`drivers/net/tap/rte_eth_tap.c:pmd_tun_drv` | 接内核的 tap/tun 设备 |
| 原始套接字 | `net_af_packet` | `drivers/net/af_packet/rte_eth_af_packet.c:pmd_af_packet_drv` | AF_PACKET，收真包但走内核协议栈 |
| AF_XDP | `net_af_xdp` | `drivers/net/af_xdp/rte_eth_af_xdp.c:pmd_af_xdp_drv` | 绕过内核直取网卡队列 |
| 内存共享 | `net_memif` | `drivers/net/memif/rte_eth_memif.c:pmd_memif_drv` | 进程间共享网卡（配合 memif 插件） |
| 软交换转发 | `net_softnic` | `drivers/net/softnic/rte_eth_softnic.c:pmd_softnic_drv` | 把包转到用户态协议栈 |
| 链路聚合 | `net_bonding` | `drivers/net/bonding/rte_eth_bond_pmd.c:pmd_bond_drv` | 绑多个真实端口 |
| 故障切换 | `net_failsafe` | `drivers/net/failsafe/failsafe.c:failsafe_drv` | 主备口切换 |
| 虚拟机前端 | `net_vhost` | `drivers/net/vhost/rte_eth_vhost.c:pmd_vhost_drv` | 宿主机上的 vhost-user 后端 |
| 虚拟机前端 | `net_virtio_user` | `drivers/net/virtio/virtio_user_ethdev.c:virtio_user_driver` | virtio-user 后端 |
| 虚拟机前端 | `net_vdev_netvsc` | `drivers/net/vdev_netvsc/vdev_netvsc.c:vdev_netvsc_vdev` | Hyper-V 加速 |
| 厂商软件态 | `net_ionic` | `drivers/net/ionic/ionic_dev_vdev.c:rte_vdev_ionic_pmd` | |
| 厂商软件态 | `net_mvpp2` / `net_mvneta` | `drivers/net/mvpp2/mrvl_ethdev.c:pmd_mrvl_drv`、`drivers/net/mvneta/mvneta_ethdev.c:pmd_mvneta_drv` | Marvell |
| 厂商软件态 | `net_pfe` / `net_enetfec` | `drivers/net/pfe/pfe_ethdev.c:pmd_pfe_drv`、`drivers/net/enetfec/enet_ethdev.c:pmd_enetfec_drv` | NXP |
| 厂商软件态 | `net_vdev_nfb` | `drivers/net/nfb/nfb_vdev.c:vdev_nfb_vdev` | Netronome |
| 厂商软件态 | `net_octeontx` | `drivers/net/octeontx/octeontx_ethdev.c:octeontx_pmd_drv` | Marvell Octeon |
| 纯软件回环 | `net_ring` | `drivers/net/ring/rte_eth_ring.c:pmd_ring_drv` | 拿 ring 当网卡 |

> **vdev 不止用于网卡**。同一条总线上还挂着
> 事件设备（`event_sw`、`event_skeleton`、`event_opdl`、`event_dsw`）、
> 加密设备（`crypto_null`、`crypto_openssl`、`crypto_virtio_user`）、
> 压缩设备（`compress_zlib`）、rawdev、dma 等等。
> **凡是「需要一块设备才能跑」的子系统，上游都配了软件替身** ——
> 这是 DPDK 单元测试体系的基础。

### 14.6.1 `net_null`：为什么它是练手的第一选择

`net_null` 的行为和名字有点反直觉：**它收包不是从外面收，是凭空造**。

```c
static uint16_t
eth_null_rx(void *q, struct rte_mbuf **bufs, uint16_t nb_bufs)
{
	...
	packet_size = h->internals->packet_size;
	if (rte_pktmbuf_alloc_bulk(h->mb_pool, bufs, nb_bufs) != 0)
		return 0;

	for (i = 0; i < nb_bufs; i++) {
		bufs[i]->data_len = (uint16_t)packet_size;
		bufs[i]->pkt_len = packet_size;
		bytes += packet_size;
		bufs[i]->port = h->internals->port_id;
	}
	...
	return nb_bufs;
}
```

`drivers/net/null/rte_eth_null.c:eth_null_rx`。

**它从 mempool 里取一批 mbuf，填上长度和端口号就交给你** ——
包长默认 64 字节（`drivers/net/null/rte_eth_null.c:default_packet_size`），
内容是内存里原本的样子（加 `copy=1` 参数会拷一份固定内容的包，
见 `drivers/net/null/rte_eth_null.c:eth_null_copy_rx`）。

发包那边则是黑洞：

```c
	rte_pktmbuf_free_bulk(bufs, nb_bufs);
```

`drivers/net/null/rte_eth_null.c:eth_null_tx`。

> **为什么它适合练手**：收包这一侧有真实的 mbuf 流量（从 mempool 里分配），
> 发包这一侧有真实的「mbuf 被驱动回收」（直接 `free_bulk` 还回池子）——
> **一个 `net_null` 端口就能把「收 → 处理 → 发 → 回收」整条链路跑通。**
>
> 但要注意：`net_null` 没有描述符环，也就**没有 16 章讲的
> `tx_free_thresh` 阈值回收机制** —— 那是硬件驱动的玩法。
> `net_null` 是发完立刻还。

## 14.7 工程取舍：vdev 能替代真卡到什么程度

### 14.7.1 能替代的

| 场景 | vdev 够不够 | 为什么 |
| --- | --- | --- |
| 学 ethdev API 语义 | **够** | 端口、队列、mbuf、统计的调用路径与真卡完全一致 |
| 写应用层转发逻辑 | **够** | `rte_eth_rx_burst` → 处理 → `rte_eth_tx_burst` 这条链路是真的 |
| 单元测试 / CI | **够** | `net_null`、`net_ring` 就是给自动化测试用的 |
| 验证多进程模型 | **够** | vdev 可以跨 primary/secondary 共享 |
| 验证 NUMA 分配逻辑 | **够** | `nodeaction=` 参数能指定 NUMA 节点 |
| 协议栈开发（VPP 插件之类） | **够** | `net_af_packet`、`net_tap` 能接真包 |

### 14.7.2 替代不了的

| 能力 | vdev 有吗 | 真卡才有 |
| --- | --- | --- |
| 真实性能数据 | ❌ | 队列深度、缓存行争用、中断亲和性，全部测不出来 |
| RSS / 多队列哈希 | ❌ | `net_ring` 只有单队列语义 |
| 硬件卸载 | ❌ | TSO/GSO/checksum offload 全靠网卡 |
| 中断模式 | ❌ | `eth_dev_start` 只是个空壳，没有中断向量 |
| 链路状态 | ❌ | `pmd_link` 是写死的 `RTE_ETH_LINK_DOWN`（`rte_eth_ring.c:pmd_link`） |
| NUMA 真实拓扑 | ❌ | 虚拟机的 NUMA 拓扑和裸机不一样 |
| 巨页与 VFIO | ❌ | vdev 设备没有 DMA，碰不到 VFIO |

> **一句话**：vdev 是**语义测试台**，不是**性能测试台**。
> 性能结论必须在真机上拿 —— 这一点没有替代品，
> 任何声称用 vdev 测出 DPDK 性能的结论都不可信。

### 14.7.3 折中方案

如果你的目标是「**没有物理网卡，但要有真实性能**」，有三条路：

| 方案 | 能拿到什么 | 代价 |
| --- | --- | --- |
| 容器 + `vfio-passthrough` | 真性能，硬件卸载全在 | 需要 host 直通权限，CI 里难做 |
| 云上 SR-IOV / 云厂商弹性网卡 | 真性能 | 要云环境，网卡型号受限 |
| vdev + 真机 CI 双轨 | 逻辑问题在 vdev 上抓，性能问题在真机上抓 | 两套环境要维护 |

> **推荐做法**：日常开发用 vdev 做**逻辑正确性**回归，
> 发版前在真机上跑一轮**性能基线**。
> 两者不要互相替代 —— 这是本文最实用的一条建议。

## 14.8 踩坑与校验

### 坑 1：驱动名是前缀匹配，写错不一定报错

`--vdev=net_rings` 会匹配到 `net_ring` 驱动（`vdev.c:vdev_bus_match` 是前缀比较），
不会提示「驱动不存在」。

**校验办法**：启动日志里会有 `Initializing pmd_ring for <name>`（`rte_eth_ring.c:rte_pmd_ring_probe`），
或者用 telemetry 查端口列表（12 章：`/ethdev/list`）。

### 坑 2：同一个 vdev 只能有一个端口

```c
	if (find_vdev(name)) {
		/*
		 * A vdev is expected to have only one port.
		 * So there is no reason to try probing again,
		 * even with new arguments.
		 */
		ret = -EEXIST;
		goto fail;
	}
```

`drivers/bus/vdev/vdev.c:insert_vdev`。

**一个 vdev 名字只能对应一个端口**。想造两个，得写两个不同的名字
（`--vdev=net_ring0 --vdev=net_ring1`），而不是把同一个名字写两遍。

### 坑 3：secondary 进程里的 vdev 从哪来

如果主进程没写 `--vdev`，从进程自己写了 `--vdev`，
两边看到的是**两套不同的虚拟设备**。vdev 总线在 secondary 里
会先向 primary 请求一份（`vdev.c:vdev_scan`），但那只覆盖
「primary 也有」的设备。**结论**：`--vdev` 要么两边都写、要么都别写。

### 坑 4：`rte_vdev_init()` 可以在运行时加设备

```c
RTE_EXPORT_SYMBOL(rte_vdev_init)
int
rte_vdev_init(const char *name, const char *args)
```

`drivers/bus/vdev/vdev.c:rte_vdev_init`。

这是**运行时**插一个 vdev 的入口，`app/test/test_vdev.c:test_vdev_bus` 就是这么用的。
但要注意：它是**进程私有**的 —— 这个设备只在本进程可见，
不像命令行 `--vdev` 那样能跨进程共享。

### 坑 5：vdev 与 IOVA 模式

前面提过：加了要求 VA 模式的 vdev，整个进程会切到 VA 模式。
**校验办法**：`--iova-mode=va` 显式指定，或者看启动日志里
`rte_eal_iova_mode()` 的输出。03 章讲过这个决策树。

## 14.9 接下来

- **15 章**：线程模型 —— lcore 是什么、EAL 怎么把活派给各个核、
  主从进程怎么协作。有了 vdev 你能跑起来了，但还只跑得动一个核。
- **16 章**：发送路径 —— 发包那一侧的 mbuf 所有权是怎么交接的。
  06 章讲了收，16 章讲发。
