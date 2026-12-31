---
description: "从 PCIe 枚举讲到 GPU 的 BAR、MMIO 映射、用户态 mmap 与中断分发，逐层落到 v7.4.0-rc3 内核树的具体函数与行号。"
---

# G1 GPU 硬件与 PCIe 枚举：BAR、MMIO 与中断

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | GPU 驱动专题的起步文。从 PCIe 设备身份讲起，一路走过 BAR 的含义与解码、固件与内核的资源分配分工、`ioremap` 与 `pci_iomap` 的取舍、MMIO 访问的内存序约束、amdgpu 如何把一个 BAR 切给十几个 IP 块、用户态 mmap 的偏移语义，以及 MSI/MSI-X 与 GPU 中断解复用。全部行号基于 `v7.4.0-rc3` 内核树逐条核对。 | 2026-12-06 |

> **目标**
>
> 这一阶段讲 GPU 驱动。前置阶段已经讲完模块加载与设备模型绑定，所以这一篇从
> 「设备已经被绑定到驱动上了」开始，往下钻到总线和硬件那一层。
>
> GPU 驱动是内核里最复杂的驱动之一，但它的骨架其实只有三件事：
> **把设备的地址空间映射进来**（MMIO）、**把设备的通知通道接通**（中断）、
> **把设备的内存管理交给显存管理器**（VRAM / GTT）。
>
> 这一篇专治第一件和第二件。
>
> **读完你应该能回答哪几个问题**
>
> 1. BAR 到底是什么？为什么说「BAR 是窗口不是显存」这句话是这一整篇的核心？
> 2. 固件已经摆好了 BAR 的地址，内核为什么还要再分配一遍？
>    `pci_assign_resource` 和 `pci_request_regions` 分别管什么？
> 3. `ioremap` 和 `pci_iomap` 到底差在哪？为什么 GPU 驱动两个都要用？
> 4. 一个 4GB 的 BAR，64 位地址的高 32 位存在哪里？
> 5. amdgpu 是怎么在**一个** BAR 里找到 GFX、SDMA、VCN 各自信箱的地址的？
> 6. 用户态 `mmap` 拿到的那个偏移，是物理地址吗？还是 BAR 地址？
> 7. GPU 上明明有十几个队列，为什么 `/proc/interrupts` 里只有一行？
> 8. GPU 卡住了，到底是谁来决定要不要 reset？FLR 是什么？
>
> **版本说明**
>
> 本文所有行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`，
> `git describe` 为 `v7.4-rc3-149-g666539eecdf4`）。
>
> 这棵树里有几处和网上流传的旧路径不一样，本文以树里的实际路径为准：
> `pci_iomap` 系列在 `drivers/pci/iomap.c`（不在 `drivers/pci/bus.c`）；
> `include/uapi/linux/pci_regs.h` 才是 BAR 寄存器位定义的地方；
> `drivers/gpu/drm/ttm/ttm_bo_vm.c` 里才有 TTM 的 mmap 实现。

## G1.1 全景：一张 GPU 从总线到用户态的路

先把整条路摊开，再一段段往下钻。下面这两张图是本篇的主干，
节点上的 `文件:行号` 都是可以在上面那棵树里当场核对的。

第一张图只讲「地址空间怎么被映射进来」这一段，从固件写 BAR 寄存器
一路走到内核拿到 `void __iomem *`：

```mermaid
flowchart TD
    A["固件 UEFI/ACPI 写 BAR 寄存器<br/>drivers/pci/probe.c:2026"] --> B["内核读回 BAR 原始值<br/>drivers/pci/probe.c:201"]
    B --> C["解码成 struct resource<br/>drivers/pci/probe.c:117"]
    C --> D["分配总线地址 pci_assign_resource<br/>drivers/pci/setup-res.c:378"]
    D --> E["打开 MEM 解码 pci_enable_device_mem<br/>drivers/pci/pci.c:2161"]
    E --> F["登记占用 pci_request_regions<br/>drivers/pci/pci.c:4045"]
    F --> G["映射进内核 ioremap / pci_iomap<br/>drivers/pci/iomap.c:29"]
```

第二张图接着往下讲：映射进来之后，内核自己用 `readl`/`writel` 读写这段地址，
amdgpu 再把它切给各个 IP 块、并从这里分出用户态 mmap 的那条路，
中断向量也在这一步申请：

```mermaid
flowchart TD
    G["映射进内核 ioremap / pci_iomap<br/>drivers/pci/iomap.c:29"] --> H["readl / writel 访问<br/>include/asm-generic/io.h:224"]
    H --> I["amdgpu: BAR5 映射成 rmmio<br/>drivers/gpu/drm/amd/amdgpu/amdgpu_device.c:3936"]
    I --> J["按 IP 块切段 reg_offset<br/>drivers/gpu/drm/amd/amdgpu/amdgpu_discovery.c:2017"]
    I --> K["用户态 mmap 走 drm_gem_mmap<br/>drivers/gpu/drm/drm_gem.c:1379"]
    K --> L["落到 ttm_bo_mmap_obj<br/>drivers/gpu/drm/ttm/ttm_bo_vm.c:489"]
    G --> M["申请中断向量 只申请一个<br/>drivers/gpu/drm/amd/amdgpu/amdgpu_irq.c:372"]
    M --> N["IH 环按 client_id/src_id 解复用<br/>drivers/gpu/drm/amd/amdgpu/amdgpu_irq.c:522"]
```

这条路上有三道「翻译」，每道翻译都在做一件类似的事：
**把硬件世界的概念翻译成内核世界的抽象**。

- 第一道：PCIe 的 BAR 寄存器 → `struct resource`（内核的资源树节点）。
- 第二道：`struct resource` → 虚拟地址（`void __iomem *`）。
- 第三道：GPU 的物理 VRAM → 用户进程的虚拟地址（`mmap`）。

三道翻译各自有各自的坑，而 GPU 的特殊性在于：
**它同时有「寄存器空间」「显存」「门铃」三种完全不同的东西，
但它们在 PCIe 上看起来都只是 BAR**。

### G1.1.1 谁在什么时候动 BAR

上面那张图是「空间」上的路径，下面这张表是「时间」上的路径。
把两件事分开看，才不会把「固件写的」和「内核写的」搞混：

| 时刻 | 谁在做 | 做了什么 | 关键函数 |
| --- | --- | --- | --- |
| 上电 | 固件 | 给设备分配地址空间，写进 BAR | UEFI/ACPI |
| 内核启动 | PCI 核心 | 扫描总线，发现设备 | `pci_scan_bus()` |
| 发现设备 | PCI 核心 | 读 vendor/device id、class code；探测 BAR 大小；填 `dev->resource[]` | `pci_setup_device()` |
| 资源分配 | PCI 核心 | 在资源树上给每个 BAR 选地址 | `pci_assign_resource()` |
| 驱动匹配 | PCI 核心 | 找到匹配的驱动，调它的 probe | `pci_device_probe()` |
| probe 里 | **驱动自己** | 开解码、占资源、映射、申请中断向量 | `amdgpu_pci_probe()` |

**关键在于最后两行的分界：地址分配是 PCI 核心干的，驱动只负责「用」。**
驱动 probe 时拿到的 `dev->resource[]` 已经是填好地址的，
所以 `pci_resource_start(dev, 5)` 直接就能给出 BAR5 的基址 ——
驱动根本不需要自己找地址空间。

驱动 probe 的入口在 `drivers/pci/pci-driver.c:pci_device_probe`：

```c
// drivers/pci/pci-driver.c:496-519
static int pci_device_probe(struct device *dev)
{
	int error;
	struct pci_dev *pci_dev = to_pci_dev(dev);
	struct pci_driver *drv = to_pci_driver(dev->driver);

	if (!pci_device_can_probe(pci_dev))
		return -ENODEV;

	pci_assign_irq(pci_dev);

	error = pcibios_alloc_irq(pci_dev);
	if (error < 0)
		return error;

	pci_dev_get(pci_dev);
	error = __pci_device_probe(drv, pci_dev);
	if (error) {
		pcibios_free_irq(pci_dev);
		pci_dev_put(pci_dev);
	}

	return error;
}
```

再往里一层是 `local_pci_probe()`（`drivers/pci/pci-driver.c:local_pci_probe`），
它最后调 `pci_drv->probe(pci_dev, ddi->id)` —— 这就是 amdgpu 的
`amdgpu_pci_probe()` 被调用的地方。

**顺便解释一个常见疑问：为什么网卡驱动可以自己 `dma_alloc_coherent()`，
GPU 驱动却不能？**

因为网卡驱动申请的是**自己发的 DMA 事务用的内存** ——
地址是内核分配的，设备是「发起方」。

而 BAR 是**设备主动声明的**：GPU 硬件自己说「我需要这么大一片地址空间，
我把它放在这里」，内核只能照着办。BAR 的地址不是内核给设备「分配」的工作内存，
而是「设备内部空间的对外映射地址」——
一个设备有几个 BAR、每个 BAR 多大，都是硬件决定的，软件改不了。

这就是为什么 GPU 驱动的资源分配看起来和网络驱动那么不一样：
网络驱动调 `dma_alloc_coherent()` 拿内存，GPU 驱动调
`pci_request_regions()` 拿**别人已经分配好的**地址。
**前者是「我要一块内存」，后者是「我要用那块内存」。**

## G1.2 GPU 在总线上的样子

### G1.2.1 身份：vendor id、device id 与 class code

PCIe 设备在总线上首先是一组配置空间寄存器。内核靠两个字段认出它：

- **vendor id / device id**：谁家的、哪个型号。16 位 + 16 位，
  存在配置空间的偏移 `0x00`（vendor）和 `0x02`（device）。
  内核里有一张巨大的对照表 `include/linux/pci_ids.h`。
- **class code**：设备属于哪一类功能。24 位，拆成 base class / sub class / prog IF。
  显示控制器（GPU）的 base class 是 `0x03`：

```c
// include/linux/pci_ids.h:38-42
#define PCI_BASE_CLASS_DISPLAY		0x03
#define PCI_CLASS_DISPLAY_VGA		0x0300
#define PCI_CLASS_DISPLAY_XGA		0x0301
#define PCI_CLASS_DISPLAY_3D		0x0302
#define PCI_CLASS_DISPLAY_OTHER		0x0380
```

内核的 `pci_is_display()` 之类的判断就是拿 class code 比的。
你可以在 `lspci` 里看到这一行：

```text
01:00.0 VGA compatible controller [0300]: Advanced Micro Devices, Inc. [AMD] Navi 21 [Radeon RX 6800/6900 XT] (rev c0)
```

方括号里的 `[0300]` 就是 class code（`0300` 是 `PCI_CLASS_DISPLAY_VGA`）。

**为什么内核要单列一个 display class？** 因为显示设备有普通设备没有的责任：
它要接管输出（CRTC / 显示控制器）、要处理用户态的内存映射（`drm_gem`）、
还要处理 vblank 中断。这些责任在别的 class 里不存在，
所以内核为它准备了 `drivers/gpu/drm/` 那一整套框架。

### G1.2.2 BAR 是什么：一个地址窗口

这是全文最重要的一点，先说清楚。

**BAR = Base Address Register = 基址寄存器。**

每个 PCIe 设备有 6 个标准 BAR（外加一个 ROM BAR），编号 BAR0 到 BAR5。
每个 BAR 在设备内部对应一段**设备自己的地址空间**，
BAR 里的值是「这一段设备空间在系统总线上的起始物理地址」。

打个比方：

- **设备内部**（BAR 的那一侧）：一堆寄存器、一块显存、一排门铃。
  设备自己知道这些东西的偏移：比如「我的 GFX 寄存器从 0x20000 开始」，
  「我的门铃从 0x1000 开始，每个 4 字节」。
- **系统总线**（BAR 值的这一侧）：CPU 用的是统一的物理地址空间。
  设备要能被访问，就得把自己的内部地址「翻译」成系统物理地址。

BAR 就是这张翻译表的寄存器。CPU 想读设备内部的某个寄存器，
必须算出「系统物理地址 = BAR 基址 + 设备内部偏移」，然后走这条地址去访问。

所以：

> **BAR 描述的是一段地址窗口（window），指向设备内部某块空间。
> BAR 本身不存储任何数据，它只是告诉 CPU「往这个地址打，设备会应答」。**

关键在于：**这个窗口后面是显存还是寄存器，BAR 自己是不知道的，
必须靠驱动知道。**

这正是「BAR 是窗口不是显存」这句话的全部含义。BAR0 可能是显存孔径，
也可能是寄存器空间，取决于这颗 GPU 的设计；内核读 BAR 的时候只能读出
基址和长度，读不出「后面是什么」。

再强调一次，因为这是最容易搞混的地方：

| 概念 | 是什么 | 谁决定 |
| --- | --- | --- |
| BAR | 一个寄存器，装着「系统物理地址基址 + 属性位」 | 固件填初值，内核可能重填 |
| BAR 窗口 | 设备内部某段地址空间在总线上的映射 | 由 BAR 值决定 |
| 设备内部空间 | 寄存器 / 显存 / 门铃 | **驱动知道，BAR 不知道** |
| 显存（VRAM） | 显卡上的真实 DRAM | GPU 硬件 |
| VRAM 孔径（aperture） | BAR0 上开的一个「看得见 VRAM 的窗口」 | GPU 硬件 + 驱动 |

一句话：**显存是硬件里的 DRAM；BAR0 上的显存孔径是通往这块 DRAM 的一个窗口。**
CPU 通过孔径访问显存，不等于 CPU 就是在访问 BAR 本身。

amdgpu 的代码把这层关系写得很直白，比如读 FB 内容的辅助函数
`amdgpu_device_read_fb_via_bar0()`
（`amdgpu_device.c:amdgpu_device_read_fb_via_bar0`）里，
它先把 BAR0 的范围和 `adev->gmc.aper_base`（显存孔径基址）对一遍，
对不上就直接报错：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_device.c:794-804
	aper_base = adev->gmc.aper_base;
	aper_size = adev->gmc.visible_vram_size ? adev->gmc.visible_vram_size :
						  adev->gmc.aper_size;

	if (aper_base || aper_size) {
		if (aper_base != bar_start || aper_size > bar_size)
			return -EINVAL;
	} else {
		aper_base = bar_start;
		aper_size = bar_size;
	}
```

注意 `aper_base != bar_start` 这个判断：孔径的基址**必须落在 BAR0 之内**。
这不是巧合，而是硬件约束：孔径是 BAR0 的一个子窗口。

### G1.2.3 BAR 里的位

BAR 不是一个纯粹的地址寄存器，低几位是属性位。
定义在 `include/uapi/linux/pci_regs.h:PCI_BASE_ADDRESS_SPACE`：

```c
// include/uapi/linux/pci_regs.h:102-111
#define  PCI_BASE_ADDRESS_SPACE		0x01	/* 0 = memory, 1 = I/O */
#define  PCI_BASE_ADDRESS_SPACE_IO	0x01
#define  PCI_BASE_ADDRESS_SPACE_MEMORY	0x00
#define  PCI_BASE_ADDRESS_MEM_TYPE_MASK	0x06
#define  PCI_BASE_ADDRESS_MEM_TYPE_32	0x00	/* 32 bit address */
#define  PCI_BASE_ADDRESS_MEM_TYPE_1M	0x02	/* Below 1M [obsolete] */
#define  PCI_BASE_ADDRESS_MEM_TYPE_64	0x04	/* 64 bit address */
#define  PCI_BASE_ADDRESS_MEM_PREFETCH	0x08	/* prefetchable? */
#define  PCI_BASE_ADDRESS_MEM_MASK	(~0x0fUL)
#define  PCI_BASE_ADDRESS_IO_MASK	(~0x03UL)
```

这几个位各自回答一个问题：

| 位 | 名字 | 含义 | 内核怎么用 |
| --- | --- | --- | --- |
| bit0 | `PCI_BASE_ADDRESS_SPACE` | 0=内存空间，1=I/O 端口空间 | 决定用 `ioremap` 还是 `ioport_map` |
| bit2:1 | `PCI_BASE_ADDRESS_MEM_TYPE_MASK` | 32 位 / 64 位地址 | 64 位时下一个 BAR 是高 32 位 |
| bit3 | `PCI_BASE_ADDRESS_MEM_PREFETCH` | 可预取 | 允许 CPU 做读预取、写合并 |
| bit4+ | 地址本身 | 低位对齐到 BAR 大小 | 就是基址 |

内核在 `decode_bar()` 里把这些位翻译成 `IORESOURCE_*` 标志：

```c
// drivers/pci/probe.c:117-131
static inline unsigned long decode_bar(struct pci_dev *dev, u32 bar)
{
	u32 mem_type;
	unsigned long flags;

	if ((bar & PCI_BASE_ADDRESS_SPACE) == PCI_BASE_ADDRESS_SPACE_IO) {
		flags = bar & ~PCI_BASE_ADDRESS_IO_MASK;
		flags |= IORESOURCE_IO;
		return flags;
	}

	flags = bar & ~PCI_BASE_ADDRESS_MEM_MASK;
	flags |= IORESOURCE_MEM;
	if (flags & PCI_BASE_ADDRESS_MEM_PREFETCH)
		flags |= IORESOURCE_PREFETCH;
```

`IORESOURCE_*` 这一套标志定义在 `include/linux/ioport.h:IORESOURCE_BITS`，
是内核资源树的通用词汇。注意 `IORESOURCE_PREFETCH`
（`include/linux/ioport.h:IORESOURCE_PREFETCH`）的注释是 `/* No side effects */`：

- **可预取（prefetchable）**：读这个窗口不会有副作用，CPU 可以提前把后面的
  数据拉进缓存。对显存孔径来说这是天大的好事 —— 顺序读纹理数据能飞起来。
- **不可预取**：读可能有副作用（比如读一个「清除中断标志」的寄存器就会把标志清了），
  CPU 必须老老实实一次读一个，不能合并。

GPU 的 BAR 分工基本上按这个性质来：显存孔径是可预取的，
寄存器窗口和门铃是不可预取的。门铃尤其不能预取 ——
写门铃是「投递一次任务」，多写一次就是多投递一次任务。

### G1.2.4 32 位 BAR 与 64 位 BAR

如果一个 BAR 是 64 位类型（`PCI_BASE_ADDRESS_MEM_TYPE_64`），
它的低 32 位在 BAR n 里，**高 32 位在 BAR n+1 里**。
也就是说 64 位 BAR 天然占用两个 BAR 槽位。

```c
// drivers/pci/probe.c:133-148
	mem_type = bar & PCI_BASE_ADDRESS_MEM_TYPE_MASK;
	switch (mem_type) {
	case PCI_BASE_ADDRESS_MEM_TYPE_32:
		break;
	case PCI_BASE_ADDRESS_MEM_TYPE_1M:
		/* 1M mem BAR treated as 32-bit BAR */
		break;
	case PCI_BASE_ADDRESS_MEM_TYPE_64:
		flags |= IORESOURCE_MEM_64;
		break;
	default:
		/* mem unknown type treated as 32-bit BAR */
		break;
	}
	return flags;
}
```

这个「高半截在下一个 BAR」的约定，是 PCIe 规范的历史包袱。
在 32 位地址时代，PCI 总线地址只有 32 位，PCIe 为了兼容只能沿用
「一个寄存器 32 位」的老布局，于是 64 位地址被劈成两半。

内核把这件事记在 `IORESOURCE_MEM_64` 标志里（`include/linux/ioport.h:IORESOURCE_MEM_64`），
资源分配和 `pci_resource_len()` 都会把它考虑进去。
对读者来说，实际影响是：**看 `lspci -v` 时如果某个 BAR 标了 64 位，
下一个 BAR 不是独立资源，而是它的上半截。**

### G1.2.5 BAR0 / BAR2 / BAR5 各干什么

BAR 的分工是设备自己定的，PCIe 规范不规定。但 GPU 的行业惯例相当稳定，
以 amdgpu 为例（这棵树里的实际代码）：

| BAR | 内容 | 内核里的对应物 | 访问方式 |
| --- | --- | --- | --- |
| BAR0 | VRAM 孔径（aperture） | `adev->gmc.aper_base` | `ioremap_cache` / `ioremap_wc` |
| BAR1 | 多为 FB 附属或未用 | — | — |
| BAR2 | 门铃（doorbell） | `adev->doorbell.base` | `writel` |
| BAR3 | 显存管理表（GTT/UMD）相关 | — | — |
| BAR4 | 随芯片而异：可能是 64 位 BAR 的低半，也可能未使用 | — | — |
| BAR5 | **MMIO 寄存器空间**（BONAIRE 之后） | `adev->rmmio_base` | `ioremap` + `readl`/`writel` |

门铃的基址在 `drivers/gpu/drm/amd/amdgpu/amdgpu_doorbell_mgr.c:amdgpu_doorbell_init`
直接取自 BAR2：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_doorbell_mgr.c:209-215
	/* doorbell bar mapping */
	adev->doorbell.base = pci_resource_start(adev->pdev, 2);
	adev->doorbell.size = pci_resource_len(adev->pdev, 2);

	adev->doorbell.num_kernel_doorbells =
		min_t(u32, adev->doorbell.size / sizeof(u32),
		      adev->doorbell_index.max_assignment + 1);
```

写门铃的代码只有两行，但它是「GPU 是异步的」这件事的最好体现：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_doorbell_mgr.c:59-69
void amdgpu_mm_wdoorbell(struct amdgpu_device *adev, u32 index, u32 v)
{
	if (amdgpu_device_skip_hw_access(adev))
		return;

	if (index < adev->doorbell.num_kernel_doorbells)
		writel(v, adev->doorbell.cpu_addr + index);
	else
		dev_err(adev->dev,
			"writing beyond doorbell aperture: 0x%08x!\n", index);
}
```

CPU 往门铃里写一个「队列号 + 序号」，GPU 的硬件就会去取那条命令。
**CPU 不等 GPU 干完活** —— 这就是 GPU 驱动所有并发复杂性的根源，
也是为什么 GPU 驱动必须有中断。

### G1.2.6 BAR 有多大：写全 1 再读回来

BAR 里存的是地址，但内核需要知道这段地址有多长 —— 不然没法在资源树上分配，
也没法算 `ioremap()` 的长度。

硬件没有专门的「BAR 大小」寄存器。办法是 PCIe 规范规定的一个小把戏：
**往 BAR 里写全 1，再读回来。**

原理是这样的：BAR 里地址所在的那些位是**可写的**，
而低位（掩码位）是**只读的**。你写进去的全 1 里，地址位被硬件接受，
掩码位被硬件强制清零。读回来时，地址位还是 1（你写的是 1），
掩码位是 0。于是「读回值里最低的那个 1 位的位号」就编码了 BAR 的大小。

内核的实现是 `__pci_size_bars()`（`drivers/pci/probe.c:__pci_size_bars`）：

```c
// drivers/pci/probe.c:166-178
static void __pci_size_bars(struct pci_dev *dev, int count,
			    unsigned int pos, u32 *sizes, bool rom)
{
	u32 orig, mask = rom ? PCI_ROM_ADDRESS_MASK : ~0;
	int i;

	for (i = 0; i < count; i++, pos += 4, sizes++) {
		pci_read_config_dword(dev, pos, &orig);
		pci_write_config_dword(dev, pos, mask);
		pci_read_config_dword(dev, pos, sizes);
		pci_write_config_dword(dev, pos, orig);
	}
}
```

读原值 → 写全 1 → 读回大小 → 写回原值。**第四步是必须的**：
不把原值写回去，设备的地址就变成「全 1」这个不存在的地址了。

探测期间还有一件重要的事：**必须先关掉设备的地址解码**。
否则在 BAR 里写全 1 的那段时间里，设备会试图应答一个乱七八糟的地址，
可能引发总线错误，或者把请求抢走。

`pci_read_bases()`（`drivers/pci/probe.c:pci_read_bases`）负责这件事：

```c
// drivers/pci/probe.c:341-356
	/* No printks while decoding is disabled! */
	if (!dev->mmio_always_on) {
		pci_read_config_word(dev, PCI_COMMAND, &orig_cmd);
		if (orig_cmd & PCI_COMMAND_DECODE_ENABLE) {
			pci_write_config_word(dev, PCI_COMMAND,
				orig_cmd & ~PCI_COMMAND_DECODE_ENABLE);
		}
	}

	__pci_size_stdbars(dev, howmany, PCI_BASE_ADDRESS_0, stdbars);
	if (rom)
		__pci_size_rom(dev, rom, &rombar);

	if (!dev->mmio_always_on &&
	    (orig_cmd & PCI_COMMAND_DECODE_ENABLE))
		pci_write_config_word(dev, PCI_COMMAND, orig_cmd);
```

这里 `__pci_size_stdbars()` 一次性把**所有**标准 BAR 都探测完，
而不是一个一个探测 —— 函数注释里解释了原因
（`drivers/pci/probe.c:PCI_COMMAND_DECODE_ENABLE`）：在虚拟化环境里 PCI BAR 可能非常大，
一个一个探测意味着反复地关/开解码，开销不可接受。

还有一条退路：如果内核重新分配地址失败，
`pci_assign_resource()` 会调 `pci_revert_fw_address()`
（`setup-res.c:pci_revert_fw_address`），退回去用固件留下的那个地址 ——
注释里写得很直白：「至少有机会能工作，比干脆不使能设备强」。
这是内核里典型的优雅降级思路：**能凑合就别彻底放弃**。

## G1.3 枚举与资源分配：谁在什么时候动 BAR

### G1.3.1 固件先摆好

PCIe 设备的 BAR 在上电时是**空的**（或者填着固件随手写的值）。
UEFI/ACPI 固件在启动时负责给设备分配地址空间，
把结果写进 BAR 寄存器。为什么固件要干这事？
因为操作系统启动时，固件已经把设备的「身份」和「资源需求」都告诉了 OS，
OS 拿去和别的设备一起做全局规划。如果 OS 擅自改地址，
可能和固件分配给别的设备的地址冲突。

但内核并不完全信任固件。所以内核启动时会**重新读一遍** BAR，
看看固件到底写了什么，然后在必要时**自己重新分配**。

### G1.3.2 读回 BAR：pci_setup_device 与 pci_read_bases

内核侧的第一步是 `pci_setup_device()`
（`drivers/pci/probe.c:pci_setup_device`），它做的是「把设备在配置空间里写的东西读出来，
翻译成内核能用的结构」：

```c
// drivers/pci/probe.c:2119
		pci_read_bases(dev, PCI_STD_NUM_BARS, PCI_ROM_ADDRESS);
```

`pci_read_bases()`（`drivers/pci/probe.c:pci_read_bases`）遍历所有标准 BAR
（`PCI_STD_NUM_BARS` = 6，`pci_regs.h:PCI_STD_NUM_BARS`）
外加 ROM BAR。单个 BAR 的读取是 `__pci_read_base()`
（同文件）：

```c
// drivers/pci/probe.c:201-212
int __pci_read_base(struct pci_dev *dev, enum pci_bar_type type,
		    struct resource *res, unsigned int pos, u32 *sizes)
{
	u32 l = 0, sz;
	u64 l64, sz64, mask64;
	struct pci_bus_region region, inverted_region;
	const char *res_name = pci_resource_name(dev, res - dev->resource);

	res->name = pci_name(dev);

	pci_read_config_dword(dev, pos, &l);
	sz = sizes[0];
```

`pci_read_config_dword(dev, pos, &l)` 是真正读配置空间的那一下。
`pos` 就是 BAR 的偏移（`PCI_BASE_ADDRESS_0` = 0x10，
`PCI_BASE_ADDRESS_4` = 0x20，`PCI_BASE_ADDRESS_5` = 0x24，
见 `pci_regs.h:PCI_BASE_ADDRESS_0`）。

`sz` 是这个 BAR 的**大小**。大小怎么知道？靠一个经典技巧：
**往 BAR 里写全 1，再读回来。**
硬件会把地址位保留下来、把低位抹成 0，于是读回值里的 0 位个数就是 BAR 的大小。
内核做完这个探测后必须把原值写回去（否则设备的地址就废了），
这段逻辑在 `__pci_read_base()` 后半段。

这个「写全 1 再读回」的探测是硬件规格规定的，代价是探测期间设备地址是乱的，
所以内核在探测前后要小心处理命令寄存器的使能位。

读回来的东西被塞进 `dev->resource[bar]` —— 一个 `struct resource`
（`ioport.h:resource`）。这个结构体是内核资源树的基本单元：
`start` / `end` / `flags` / `name`。
**至此，「BAR 是窗口」这件事在数据结构上落地了：**
内核把它变成了资源树里的一个节点，有起止地址和属性标志。

### G1.3.3 地址分配 vs 资源占用：两个容易混的动作

这是本节最值得记的一组区分，也是实际写驱动时最容易搞错的地方。

**动作一：分配地址。** 把「这段资源该放在总线的哪个物理地址」决定下来。
这是 `pci_assign_resource()` 的活（`drivers/pci/setup-res.c:pci_assign_resource`）：

```c
// drivers/pci/setup-res.c:378-397
int pci_assign_resource(struct pci_dev *dev, int resno)
{
	struct resource *res = pci_resource_n(dev, resno);
	const char *res_name = pci_resource_name(dev, resno);
	resource_size_t align, size;
	int ret;

	if (res->flags & IORESOURCE_PCI_FIXED)
		return 0;

	res->flags |= IORESOURCE_UNSET;
	align = pci_resource_alignment(dev, res);
	if (!align) {
		pci_info(dev, "%s %pR: can't assign; bogus alignment\n",
			 res_name, res);
		return -EINVAL;
	}

	size = resource_size(res);
	ret = _pci_assign_resource(dev, resno, size, align);
```

它调用 `_pci_assign_resource()` 去资源树上找一个不冲突的位置，
把 `start`/`end` 填好。**这一步只决定地址，不产生任何独占效果。**

**动作二：占用资源。** 声明「从现在起这段地址归我，别人别碰」。
这是 `pci_request_regions()` 的活（`drivers/pci/pci.c:pci_request_regions`），
它最终落到 `__pci_request_region()`：

```c
// drivers/pci/pci.c:3900-3926
static int __pci_request_region(struct pci_dev *pdev, int bar,
				const char *name, int exclusive)
{
	if (!pci_bar_index_is_valid(bar))
		return -EINVAL;

	if (pci_resource_len(pdev, bar) == 0)
		return 0;

	if (pci_resource_flags(pdev, bar) & IORESOURCE_IO) {
		if (!request_region(pci_resource_start(pdev, bar),
				    pci_resource_len(pdev, bar), name))
			goto err_out;
	} else if (pci_resource_flags(pdev, bar) & IORESOURCE_MEM) {
		if (!__request_mem_region(pci_resource_start(pdev, bar),
					pci_resource_len(pdev, bar), name,
					exclusive))
			goto err_out;
	}

	return 0;

err_out:
	pci_warn(pdev, "BAR %d: can't reserve %pR\n", bar,
		 &pdev->resource[bar]);
	return -EBUSY;
}
```

`request_region()` / `__request_mem_region()` 是 `lib/resource.c` 里的通用接口，
它们在全局资源树里给 `[start, end]` 打上「已占用」的标记，并记下占用者名字。

**为什么内核要分成这两步？** 因为地址分配是**总线层面的全局决策**，
由 PCI 核心（`drivers/pci/setup-res.c`）在枚举阶段统一做，
需要考虑所有设备、所有桥、所有窗口的兼容性；
而资源占用是**驱动层面的所有权声明**，由驱动在 probe 时做，
表达的是「我正在用这个 BAR，别人不要动」。

**两者的顺序不能颠倒**：先有地址，才能占用地址。
`pci_request_regions()` 内部会检查地址是否已分配，没分配会报错。

顺带说 `pci_claim_resource()`（`drivers/pci/setup-res.c:pci_claim_resource`）——
这个是「我已经自己管理这段地址了，别去重新分配它」的标记，
和 `pci_request_regions()` 不是一回事。

### G1.3.4 打开解码开关

地址摆好了，还要让设备「开始应答」这个地址。
这靠 PCI 命令寄存器（offset 0x04）里的 `PCI_COMMAND_MEMORY`（内存空间使能）
和 `PCI_COMMAND_IO`（I/O 空间使能）两位。

`pci_enable_device_mem()`（`drivers/pci/pci.c:pci_enable_device_mem`）只开内存空间，
`pci_enable_device()`（`drivers/pci/pci.c:pci_enable_device`）两个都开：

```c
// drivers/pci/pci.c:2161-2182
int pci_enable_device_mem(struct pci_dev *dev)
{
	return pci_enable_device_flags(dev, IORESOURCE_MEM);
}
EXPORT_SYMBOL(pci_enable_device_mem);

/**
 * pci_enable_device - Initialize device before it's used by a driver.
 * @dev: PCI device to be initialized
 *
 * Initialize device before it's used by a driver. Ask low-level code
 * to enable I/O and memory. Wake up the device if it was suspended.
 * Beware, this function can fail.
 *
 * Note we don't actually enable the device many times if we call
 * this function repeatedly (we just increment the count).
 */
int pci_enable_device(struct pci_dev *dev)
{
	return pci_enable_device_flags(dev, IORESOURCE_MEM | IORESOURCE_IO);
}
EXPORT_SYMBOL(pci_enable_device);
```

注意 GPU 驱动用的是 `pci_enable_device_mem()` 而不是 `pci_enable_device()`。
原因很实在：**GPU 上没有 I/O 端口空间**（那是 ISA 时代的遗产，
现代 PCIe 设备基本不用），开 I/O 解码纯属浪费，还可能触发
某些老设备的怪问题。

`pci_enable_device_flags()` 内部会先 `pci_set_power_state(dev, PCI_D0)`
把设备唤醒到 D0，再去开命令寄存器（`drivers/pci/pci.c:pci_enable_device_flags` 附近的
`do_pci_enable_device()`）。

**这一点很重要**：GPU 卡如果被 runtime PM 挂到了 D3cold，
它的 BAR 就是「不可访问」的 —— 你去读寄存器会得到全 1（`-1`）。
这是排查 GPU 问题时最常见的现象之一。

### G1.3.5 ROM BAR：VBIOS 在哪

GPU 还有一个特殊的 BAR：**ROM BAR**（配置空间 offset 0x30，
`PCI_ROM_ADDRESS`）。它里面装的是 VBIOS（老的叫法）或 VBIOS2（UEFI 用的）。

内核读 ROM BAR 的地方在 `drivers/pci/probe.c:pci_setup_device` 那一行的参数里
（`pci_read_bases(dev, PCI_STD_NUM_BARS, PCI_ROM_ADDRESS)`），
x86 上把 ROM 拷进内核内存的代码在 `arch/x86/pci/common.c:pcibios_device_add`。

**注意 ROM BAR 和标准 BAR 是两套东西**：
标准 BAR 是「设备内部空间的窗口」，ROM BAR 是「一段只读固件的窗口」。
它的 `IORESOURCE_ROM_ENABLE` 位（`include/linux/ioport.h` 系列）
表示当前是否使能。

amdgpu 读 VBIOS 的代码在 `drivers/gpu/drm/amd/amdgpu/amdgpu_bios.c:amdgpu_read_platform_bios`，
用的是 `adev->pdev->rom` 这个物理地址，然后 `ioremap` 进来。

### G1.3.6 资源树：地址不是随便挑的

内核的所有物理地址分配都走一棵**资源树**（`struct resource` 的父子关系）。
根是整个系统的地址空间，往下按总线分叉，大致长这样：

```text
系统地址空间
├── 0x00000000-0x000FFFFF    PCI I/O 空间
├── 0x10000000-0x7FFFFFFF    PCI 内存空间（32 位 BAR 的地盘）
│   ├── PCI Bus 0
│   │   ├── 0000:00:00.0   Host Bridge
│   │   ├── 0000:01:00.0   GPU（BAR0 / BAR2 / BAR5）
│   │   └── ...
│   └── PCI Bus 1
└── 0x8000000000000000-...   PCI 内存空间（64 位 BAR 的地盘）
```

这棵树的意义是**冲突检测**：给新设备分配地址时，
沿着树往下找一段没人占用的空间；有人占了就继续往下找下一个候选。

**桥是这里的关键角色。** 一条 PCIe 链路的两端各有各的地址视图：
显卡那边的 BAR 地址是「相对于显卡这一侧的桥」的，
CPU 看到的却是「系统全局地址」。桥（PCI-to-PCI bridge）负责做地址翻译。

如果一段地址超出了桥的窗口容量，桥就转发不了 ——
这就是为什么同一张卡插在不同插槽上，`lspci` 显示的 BAR 地址可能完全不同，
而能力集也可能不一样（桥的每一段都有最大带宽和窗口上限）。

资源树里的每个节点还带一组 `IORESOURCE_*` 标志
（`include/linux/ioport.h:IORESOURCE_BITS`），最常用的几个：

| 标志 | 含义 | 谁在用 |
| --- | --- | --- |
| `IORESOURCE_IO` | I/O 端口空间 | `pci_iomap_range()` 判断走 `ioport_map` 还是 `ioremap` |
| `IORESOURCE_MEM` | 内存空间 | 同上 |
| `IORESOURCE_PREFETCH` | 可预取 | 决定能不能用可缓存映射 |
| `IORESOURCE_MEM_64` | 64 位地址 | 资源分配时按 64 位算 |
| `IORESOURCE_UNSET` | 地址还没分配 | 未分配的设备不允许使能 |
| `IORESOURCE_EXCLUSIVE` | 用户态不许映射 | 保留资源 |

`IORESOURCE_UNSET` 尤其值得注意：`pci_assign_resource()` 一开始就给它打上
（`drivers/pci/setup-res.c:pci_assign_resource`），分配成功后再清掉
（`pci_assign_resource`）。

这样任何时刻都能从标志位看出
「这段资源的地址定了没」，`pci_enable_resources()`
（`drivers/pci/setup-res.c:pci_enable_resources`）就是靠这个标志来拒绝使能一个还没分配好的设备。

### G1.3.7 小结表

| 阶段 | 谁做 | 干什么 | 出处 |
| --- | --- | --- | --- |
| 上电 | 固件 | 分配地址、写进 BAR | UEFI/ACPI |
| 枚举 | `pci_setup_device` → `pci_read_bases` | 读回 BAR，探测大小，解码成 `struct resource` | `drivers/pci/probe.c:pci_setup_device` |
| 分配 | `pci_assign_resource` | 在资源树上给这段空间选地址 | `drivers/pci/setup-res.c:pci_assign_resource` |
| 使能 | `pci_enable_device_mem` | 打开 MEM 解码，设备开始应答 | `drivers/pci/pci.c:pci_enable_device_mem` |
| 占用 | `pci_request_regions` | 声明所有权，防止别人抢 | `drivers/pci/pci.c:pci_request_regions` |
| 映射 | `ioremap` / `pci_iomap` | 变成内核可访问的虚拟地址 | `drivers/pci/iomap.c:pci_iomap_range` |

## G1.4 把 BAR 映射进内核

### G1.4.1 三种 API 的分工

资源分配完了，CPU 要能真的访问它，办法是建立虚拟地址到物理地址的映射。
x86 上这个映射叫 **ioremap**（I/O 映射），和普通的 `ioremap` 概念区分一下：
PCIe 设备的物理地址是「非 RAM 的地址」，走的是内存控制器而不是普通内存路径，
所以不能直接用 `phys_to_virt()`，必须走 `ioremap()` 这套。

内核提供几个层次不同的 API，**它们的区别正是本节要讲的**：

#### `ioremap()` —— 最原始的

```c
void __iomem *ioremap(resource_size_t offset, unsigned long size);
```

它只做一件事：把物理地址区间映射成内核虚拟地址。
**它不知道 PCI 的存在**，不知道自己映射的是哪个设备的哪个 BAR，
也不会替你记录「这段地址已经被占用」。

裸用 `ioremap()` 的风险：映射失败没人知道、映射成功也没人记帐、
卸载驱动时忘了 `iounmap()` 就泄漏。所以生产代码里很少直接用它。

#### `devm_ioremap_resource()` —— 带 devres 的版本

```c
// lib/devres.c:188-192
void __iomem *devm_ioremap_resource(struct device *dev,
				    const struct resource *res)
{
	return __devm_ioremap_resource(dev, res, DEVM_IOREMAP);
}
```

它在 `ioremap()` 的基础上做了三件事：
**（1）检查资源是不是内存型**（`__devm_ioremap_resource()` 在
`lib/devres.c:__devm_ioremap_resource` 检查 `resource_type(res) != IORESOURCE_MEM`）；

**（2）用 `devm_` 托管**——设备解绑时自动 `iounmap`，不会泄漏；
**（3）把资源标记成「已映射」**（`res->flags |= IORESOURCE_MAPPED`）。

`devm_ioremap_resource_wc()`（`lib/devres.c:devm_ioremap_resource_wc`）是 write-combined 版本。

#### `pci_iomap()` —— PCI 子系统里的版本

这就是 PCIe 驱动和普通驱动最容易被搞混的一个区别。

`pci_iomap()` 在这棵树里住在 **`drivers/pci/iomap.c`**
（不是在老文章常说的 `drivers/pci/bus.c`），实现在 `drivers/pci/iomap.c:pci_iomap`，
真正的逻辑在 `pci_iomap_range()`（`drivers/pci/iomap.c:pci_iomap_range`）：

```c
// drivers/pci/iomap.c:29-57
void __iomem *pci_iomap_range(struct pci_dev *dev,
			      int bar,
			      unsigned long offset,
			      unsigned long maxlen)
{
	resource_size_t start, len;
	unsigned long flags;

	if (!pci_bar_index_is_valid(bar))
		return NULL;

	start = pci_resource_start(dev, bar);
	len = pci_resource_len(dev, bar);
	flags = pci_resource_flags(dev, bar);

	if (len <= offset || !start)
		return NULL;

	len -= offset;
	start += offset;
	if (maxlen && len > maxlen)
		len = maxlen;
	if (flags & IORESOURCE_IO)
		return __pci_ioport_map(dev, start, len);
	if (flags & IORESOURCE_MEM)
		return ioremap(start, len);
	/* What? */
	return NULL;
}
```

看这段代码就能明白 **`pci_iomap` 和 `ioremap` 的区别**：

| | `ioremap()` | `pci_iomap()` |
| --- | --- | --- |
| 参数 | 裸物理地址 + 长度 | `pci_dev *` + BAR 号 + 偏移 + 最大长度 |
| 知道是 PCI 设备吗 | 不知道 | 知道 |
| 自动处理 IO 空间吗 | 不会（你得自己用 `ioport_map`） | 会：按 `IORESOURCE_IO` 自动选 `__pci_ioport_map` 还是 `ioremap` |
| 会检查 BAR 合法性吗 | 不会 | 会：`pci_bar_index_is_valid()` |
| 会做资源记账吗 | 不会 | **会**：地址取自 `dev->resource[bar]`，和内核资源树里的那一段是同一个东西 |
| 谁负责 unmap | 调用方 | 调用方 `pci_iounmap()`（`drivers/pci/iomap.c:pci_iounmap`） |

所谓「`pci_iomap` 在 PCI 子系统里做资源记账」，具体指的就是：
**它通过 `pci_resource_start()` / `pci_resource_len()` / `pci_resource_flags()`
这组宏去读 `dev->resource[bar]`，而不是让调用方自己维护一份地址表。**

这样映射的地址天然和内核资源树里的那段资源是同一个东西，
不会出现「映射了 A 设备地址却以为是 B 设备」的低级错误。

代价是：`pci_iomap` 是 PCI 专属的，拿到的是「设备资源的映射」，
拿不到「任意物理地址的映射」。**两者不是替代关系，而是不同层次。**

实践上，GPU 驱动常常**两个都用**：

- 寄存器窗口：用 `pci_iomap(dev, bar, 0)` 或 `devm_ioremap_resource()`，
  因为要按 BAR 语义访问。
- 显存孔径：用 `devm_ioremap_resource()` 或者直接 `ioremap_cache()` /
  `ioremap_wc()`，因为孔径的地址来自 `adev->gmc.aper_base`，
  而且需要 write-combining 这种特殊映射方式，`pci_iomap` 不提供。

### G1.4.2 readl / writel 与内存序

映射完拿到的指针类型是 `void __iomem *`。
这个类型的存在本身就是一条警告：**你不能用普通的指针算术去访问它**。

为什么？因为 MMIO 访问和普通内存访问有本质区别：

| | 普通内存 | MMIO |
| --- | --- | --- |
| 缓存 | 有 CPU cache | 通常是 UC（不可缓存）或 WC（写合并） |
| 写 | 先进 cache，脏了才刷出去 | **posted write**：写出去就走了，不等设备应答 |
| 副作用 | 无 | 有（读一个寄存器可能清标志） |
| 编译器能优化吗 | 能 | 部分不能（要 volatile + barrier） |

`readl()` / `writel()` 是内核提供的 MMIO 访问器，实现在
`include/asm-generic/io.h`：

```c
// include/asm-generic/io.h:222-237
#ifndef readl
#define readl readl
static inline u32 readl(const volatile void __iomem *addr)
{
	u32 val;

	if (rwmmio_tracepoint_enabled(rwmmio_read))
		log_read_mmio(32, addr, _THIS_IP_, _RET_IP_);
	__io_br();
	val = __le32_to_cpu((__le32 __force)__raw_readl(addr));
	__io_ar(val);
	if (rwmmio_tracepoint_enabled(rwmmio_post_read))
		log_post_read_mmio(val, 32, addr, _THIS_IP_, _RET_IP_);
	return val;
}
#endif
```

拆开看它做了三件事：

1. **`__io_br()` / `__io_ar()`**：读之前的 barrier 和读之后的 barrier。
   读之前的 barrier 保证「之前写的寄存器值已经到达设备」，
   读之后的 barrier 保证「读回来的值不会被后续的写提前发出去」。
2. **`__le32_to_cpu()`**：字节序转换。PCIe 设备一律是小端，
   而 x86 是小端主机 —— 在 x86 上这个转换是空操作，
   但在 big-endian 主机上必须换。写成 `readl()` 就自动正确了。
3. **tracepoint 埋点**：内核可以追踪每一次 MMIO 读写，
   这是排查「GPU 固件在读哪个寄存器」这类问题的利器。

`writel()`（`include/asm-generic/io.h:writel`）对称：

```c
// include/asm-generic/io.h:286-298
#ifndef writel
#define writel writel
static inline void writel(u32 value, volatile void __iomem *addr)
{
	if (rwmmio_tracepoint_enabled(rwmmio_write))
		log_write_mmio(value, 32, addr, _THIS_IP_, _RET_IP_);
	__io_bw();
	__raw_writel((u32 __force)__cpu_to_le32(value), addr);
	__io_aw();
	if (rwmmio_tracepoint_enabled(rwmmio_post_write))
		log_post_write_mmio(value, 32, addr, _THIS_IP_, _RET_IP_);
}
#endif
```

**为什么不能用裸的 `__iomem` 指针访问？**
因为 `void __iomem *` 加上 `volatile` 只保证了「编译器不优化掉这次访问」，
却没保证「CPU 不重排这次访问」。
`readl()` 里的 `__io_br()` / `__io_ar()` 是 CPU 级别的屏障，
保证的是**内存序**，编译器层面管不了。

在 x86 上这些 barrier 大多是空的（x86 的访存序天然很强），
但在 ARM/PowerPC 上它们是真的指令。所以**驱动代码必须用 `readl`/`writel`，
不能因为「在 x86 上没区别」就乱写** —— 换个架构就炸。

### G1.4.3 posted write 与 wmb / rmb

MMIO 里最需要小心的是 **posted write**。

PCIe 的写事务默认是 **posted** 的：CPU 把写数据推出去就认为完成了，
**不等待设备回一个完成响应**。好处是延迟低、带宽高；
坏处是——**CPU 无法通过写操作知道设备到底收到了没有**。

这就带来一个真实的问题：

> CPU 往 GPU 的某个寄存器写了一个「启动命令」，
> 然后紧接着往另一个寄存器写「状态」。
> PCIe 允许这两笔写以任何顺序到达设备吗？

答案是：**PCIe 保证同一方向的写事务按序到达**（ordering rule），
所以单纯的两个 MMIO 写不会乱序。但是——

**如果第一个写不是 MMIO，而是普通内存写呢？**

比如驱动要「先在系统内存里填好命令缓冲区（普通内存写，进了 CPU cache），
再写门铃（MMIO posted write）」。这时候 PCIe 规定：
普通内存写和 posted MMIO 写之间**没有顺序保证**，
PCIe 可能会把 posted write 提到前面发出去 —— 门铃先响，命令还没到，
GPU 拿到的是垃圾。

**这就是 `wmb()`（write memory barrier）存在的原因**：
它是「写内存屏障」，保证屏障之前的普通内存写，
在屏障之后的 MMIO 写之前对设备可见。

`rmb()`（read memory barrier）是对称的：
保证屏障之后的读，不会看到屏障之前还没写进去的数据。

amdgpu 里这两个 barrier 都有真实用例。看 IH 环（中断处理环）的写入：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_ih.c:156-169
	for (i = 0; i < num_dw; ++i)
	        ih->ring[wptr++] = cpu_to_le32(iv[i]);

	wptr <<= 2;
	wptr &= ih->ptr_mask;

	/* Only commit the new wptr if we don't overflow */
	if (wptr != READ_ONCE(ih->rptr)) {
		wmb();
		WRITE_ONCE(*ih->wptr_cpu, cpu_to_le32(wptr));
	} else if (adev->irq.retry_cam_enabled) {
		dev_warn_once(adev->dev, "IH soft ring buffer overflow 0x%X, 0x%X\n",
			      wptr, ih->rptr);
	}
```

这里 `ih->ring[wptr++] = ...` 是**普通内存写**，
而 `*ih->wptr_cpu` 是一块被 GPU 也能看到的共享内存（WC 映射）。
`wmb()` 保证：环里的数据先落地，wptr 再更新。
**GPU 看到 wptr 更新时，环里的数据一定已经就位。**
少一个 `wmb()`，GPU 就可能读到半新半旧的数据。

读取方向同样：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_ih.c:223-229
	/* Order reading of wptr vs. reading of IH ring data */
	rmb();

	while (ih->rptr != wptr && --count) {
		amdgpu_irq_dispatch(adev, ih);
		ih->rptr &= ih->ptr_mask;
	}
```

`rmb()` 保证：读到新的 wptr 之后再去读环里的数据，
读到的就是新数据。

还有一类 barrier 是 **CPU 之间的**，用 `smp_rmb()` / `smp_wmb()`。
GPU 驱动里多核访问同一份状态时需要它们，比如
`drivers/gpu/drm/amd/amdgpu/amdgpu_sdma.c:smp_rmb` 就用到了 `smp_rmb()`。

**小结一下三种 barrier 的分工：**

| barrier | 保证什么 | 什么时候用 |
| --- | --- | --- |
| `wmb()` | 之前的普通内存写 vs 后面的 MMIO 写 | CPU 填好命令 → 敲 MMIO 门铃 |
| `rmb()` | 之前的 MMIO 读 vs 后面的普通内存读 | 读硬件状态 → 更新软件缓存 |
| `smp_wmb()` / `smp_rmb()` | CPU 之间的顺序 | 多核共享状态 |

### G1.4.4 为什么 `__iomem` 指针不能随便做指针算术

`void __iomem *` 这个类型存在的唯一目的，就是**让编译器别把它当普通内存指针**。

在 C 里，`p + 4` 对普通指针来说是「下一个 int」。
但对 MMIO 来说，寄存器不一定 4 字节对齐、也不一定是 4 字节宽 ——
有些老设备（ISA 时代的设备）寄存器只有 8 位或 16 位。
`__iomem` 加上 `volatile` 让编译器在指针算术上保守处理，
强制你显式地写出「我这次访问的是 32 位」。

更根本的一点：**MMIO 访问不能被合并。**
编译器看到两次写同一个 `volatile u32 *`，会不会合成一次？
`volatile` 会阻止它。`readl()` 内部还额外加了 barrier，
把 CPU 层面的重排也一并管住。

**`ioremap()` 在 x86 上到底做了什么？**
它最终走到 `arch/x86/mm/ioremap.c:__ioremap_caller` 的 `__ioremap_caller()`，
建立页表映射。映射建立之后，一次 `readl()` 大致是：

1. CPU 用虚拟地址查页表，得到物理地址；
2. 因为这是设备地址（不是普通 RAM），页表项被标成「不可缓存」，
   于是不会走普通内存的缓存路径，而是发出一个 PCIe 读请求；
3. 读回数据。

第 2 步是关键：**普通 RAM 和设备地址走的是完全不同的硬件路径。**
这就是为什么设备地址不能直接用 `phys_to_virt()` ——
那样做出来的映射是可缓存的，CPU 会把寄存器读到的值缓存起来，
写操作也可能被重排或合并，设备行为立刻变得不可预测。

那缓存属性是怎么定下来的？看 `ioremap_change_attr()`
（`arch/x86/mm/ioremap.c:ioremap_change_attr`）：

```c
// arch/x86/mm/ioremap.c:45-60
int ioremap_change_attr(unsigned long vaddr, unsigned long size,
			enum page_cache_mode pcm)
{
	unsigned long nrpages = size >> PAGE_SHIFT;
	int err;

	switch (pcm) {
	case _PAGE_CACHE_MODE_UC:
	default:
		err = _set_memory_uc(vaddr, nrpages);
		break;
	case _PAGE_CACHE_MODE_WC:
		err = _set_memory_wc(vaddr, nrpages);
		break;
	case _PAGE_CACHE_MODE_WT:
		err = _set_memory_wt(vaddr, nrpages);
```

UC = UnCacheable（不可缓存），WC = Write Combining（写合并），WT = Write Through（写直达）。
`ioremap()` 在 x86 上默认是 UC_MINUS（`arch/x86/mm/ioremap.c:ioremap_uc`，要严格的 UC 得用 `ioremap_uc()`），`ioremap_wc()` 是 WC，`ioremap_cache()` 是可缓存。
**这一层是「设备地址」和「普通内存」在硬件层面的分界线**，
也是 G1.5.4 节里「同一个芯片上两套映射策略」的物理基础。

**内核还提供了一套 tracepoint 来观察 MMIO**，
定义在 `include/trace/events/rwmmio.h`，四个事件分别是
`rwmmio_read` / `rwmmio_post_read` / `rwmmio_write` / `rwmmio_post_write`。

`readl()` 里那两行 `rwmmio_tracepoint_enabled()` 检查就是它们的入口。
排查「驱动到底在读哪个寄存器」这类问题时，这是最直接的证据来源
（G1.10.6 节会实际用一下）。

## G1.5 amdgpu 具体怎么做：把一个 BAR 切给十几个 IP 块

前面几节讲的是通用机制。这一节看具体到 amdgpu 这个驱动身上，
它面对的硬件问题是什么，代码怎么解的。

### G1.5.1 probe 链路

amdgpu 在这棵树里的入口不是老文章常写的 `amdgpu_probe`，
而是 `amdgpu_pci_probe()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:amdgpu_pci_probe`）：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:2489-2497
	ret = pci_enable_device(pdev);
	if (ret)
		return ret;

	pci_set_drvdata(pdev, ddev);

	amdgpu_init_debug_options(adev);

	ret = amdgpu_driver_load_kms(adev, flags);
```

链路是：

```text
amdgpu_pci_probe          drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:2431
  └─ pci_enable_device    drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:2489
  └─ amdgpu_driver_load_kms  drivers/gpu/drm/amd/amdgpu/amdgpu_kms.c:138
       └─ amdgpu_device_init  drivers/gpu/drm/amd/amdgpu/amdgpu_device.c:3782
```

`amdgpu_device_init()` 是真正的初始化主体，里面干的事按顺序大致是：
发现 ASIC 型号 → 查 IP-discovery 固件拿到各 IP 块的寄存器基址 →
映射 BAR → 初始化各个 IP 块（GFX / SDMA / VCN / PSP …）→ 初始化中断 → 初始化复位框架。

IP 块的发现发生在 `drivers/gpu/drm/amd/amdgpu/amdgpu_device.c:amdgpu_device_ip_early_init`：
`amdgpu_discovery_set_ip_blocks(adev)`。

### G1.5.2 一块 GPU 上有十几个 IP 块

一颗现代 GPU 芯片内部是十几个功能块并列的结构：
GFX（图形）、COMPUTE（计算）、VCN（视频编解码）、SDMA（拷贝引擎）、
PSP（安全处理器）、UMP（统一内存）、NBIO（PCIe 接口）……
每一个都有自己的寄存器空间，彼此在设备内部地址上不重叠。

**问题来了**：这些寄存器在设备内部是**分散**的。
有的在 BAR5 的 0x00000，有的在 0x20000，有的在 0x30000。
如果每个 IP 块都单独 `ioremap` 一次，
不但映射次数多，而且每个 IP 块的基址在不同 ASIC 型号上还各不相同 ——
写驱动的人要为每颗芯片手写一张寄存器表。

**amdgpu 的解法**：不按 IP 块分别映射，而是**把整个寄存器 BAR 映射一次**，
然后每个 IP 块只记一个「段内偏移」。

映射代码在 `amdgpu_device_init()` 里：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_device.c:3923-3943
	/* Registers mapping */
	/* TODO: block userspace mapping of io register */
	if (adev->asic_type >= CHIP_BONAIRE) {
		adev->rmmio_base = pci_resource_start(adev->pdev, 5);
		adev->rmmio_size = pci_resource_len(adev->pdev, 5);
	} else {
		adev->rmmio_base = pci_resource_start(adev->pdev, 2);
		adev->rmmio_size = pci_resource_len(adev->pdev, 2);
	}

	for (i = 0; i < AMD_IP_BLOCK_TYPE_NUM; i++)
		atomic_set(&adev->pm.pwr_state[i], POWER_STATE_UNKNOWN);

	adev->rmmio = ioremap(adev->rmmio_base, adev->rmmio_size);
	if (!adev->rmmio)
		return -ENOMEM;

	dev_info(adev->dev, "register mmio base: 0x%08X\n",
		 (uint32_t)adev->rmmio_base);
	dev_info(adev->dev, "register mmio size: %u\n",
		 (unsigned int)adev->rmmio_size);
```

三个要点：

1. **只映射一次**：`adev->rmmio` 是整个寄存器 BAR 的虚拟地址基址。
2. **BAR 号随 ASIC 而变**：BONAIRE 之后的芯片用 BAR5，更老的用 BAR2 ——
   这就是「同一份驱动代码要兼容十几代硬件」的直观体现。
   注意这里用的是**裸 `ioremap()`** 而不是 `devm_ioremap_resource()`，
   因为 amdgpu 的映射生命周期比 `probe` 长得多（要活到设备解绑），
   而且它要在多处引用同一个基址。
3. **注释里的 TODO**：`/* TODO: block userspace mapping of io register */`
   —— 说明当时就知道寄存器窗口不应该暴露给用户态（下面 G1.6 节会讲）。

### G1.5.3 段内偏移从哪来：IP-discovery 固件

既然只映射一次，那每个 IP 块的基址从哪来？

答案是**一块由 AMD 提供的固件二进制**（IP Discovery）。
驱动把它读进内存，里面有一张表：每个 IP 块（用 hw_id 标识）
有几个实例（instance）、每个实例的寄存器基址（base address）是什么。

解析代码在 `amdgpu_discovery_reg_base_init()`
（`drivers/gpu/drm/amd/amdgpu/amdgpu_discovery.c:amdgpu_discovery_reg_base_init`），
最终落地的赋值在 `amdgpu_discovery_reg_base_init`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_discovery.c:2012-2018
			for (hw_ip = 0; hw_ip < MAX_HWIP; hw_ip++) {
				if (hw_id_map[hw_ip] == le16_to_cpu(ip->hw_id) &&
				    hw_id_map[hw_ip] != 0) {
					DRM_DEBUG("set register base offset for %s\n",
							hw_id_names[le16_to_cpu(ip->hw_id)]);
					adev->reg_offset[hw_ip][ip->instance_number] =
						ip->base_address;
```

`adev->reg_offset` 的类型在 `drivers/gpu/drm/amd/amdgpu/amdgpu.h:amdgpu_device`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu.h:861-862
	/* soc15 register offset based on ip, instance and  segment */
	uint32_t		*reg_offset[MAX_HWIP][HWIP_MAX_INSTANCE];
```

三个维度：

| 维度 | 含义 | 上限 |
| --- | --- | --- |
| `hwip` | 哪种 IP 块（GFX / SDMA / VCN …） | `MAX_HWIP` = 72（`amdgpu_ip.h:amd_hw_ip_block_type`） |
| `instance` | 这种 IP 块的第几个实例（一颗芯片可能有 4 个 SDMA） | `HWIP_MAX_INSTANCE` = 48（`amdgpu_ip.h:HWIP_MAX_INSTANCE`） |
| `seg`（段） | 同一个 IP 块内部的第几段寄存器空间 | 由 `base_address[]` 数组长度决定 |

`base_address` 是**数组**（`ip->base_address` 是指针），
说明一个 IP 块可以有多段不相邻的寄存器区。
这在硬件上是常事：比如 GFX 的主寄存器区在 BAR 的低处，
但它的 MMIO 扩展寄存器可能隔了很远才出现。

**注意这里 `reg_offset` 存的是「段内偏移」而不是「绝对地址」** ——
它是在 BAR 内部的相对位置。加到 `adev->rmmio` 上才是真正的虚拟地址。

取用这些偏移的宏在 `drivers/gpu/drm/amd/amdgpu/soc15.h:SOC15_REG_ENTRY_OFFSET`：

```c
// drivers/gpu/drm/amd/amdgpu/soc15.h:94-98
#define SOC15_REG_ENTRY_OFFSET(entry)	(adev->reg_offset[entry.hwip][entry.inst][entry.seg] + entry.reg_offset)

/* Over ride the instance id */
#define SOC15_REG_ENTRY_OFFSET_INST(entry, inst) \
	(adev->reg_offset[entry.hwip][inst][entry.seg] + entry.reg_offset)
```

于是访问一个寄存器的完整路径是：

```text
硬件偏移 = reg_offset[hwip][inst][seg]  +  entry.reg_offset
虚拟地址 = adev->rmmio + 硬件偏移 * 4
```

最后一步在 `amdgpu_device_rreg()`
（`drivers/gpu/drm/amd/amdgpu/amdgpu_reg_access.c:amdgpu_device_rreg`）：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_reg_access.c:371-382
	if ((reg * 4) < adev->rmmio_size) {
		if (!(acc_flags & AMDGPU_REGS_NO_KIQ) &&
		    amdgpu_sriov_runtime(adev) &&
		    down_read_trylock(&adev->reset_domain->sem)) {
			ret = amdgpu_kiq_rreg(adev, reg, 0);
			up_read(&adev->reset_domain->sem);
		} else {
			ret = readl(((void __iomem *)adev->rmmio) + (reg * 4));
		}
	} else {
		ret = amdgpu_reg_pcie_rd32(adev, reg * 4);
	}
```

三点值得注意：

1. `reg` 是**以 dword 为单位**的偏移，所以乘 4 才是字节偏移。
2. `readl(((void __iomem *)adev->rmmio) + (reg * 4))` —
   这是 8.4.2 说的「为什么用 `readl` 而不是裸访问」的直接例证：
   指针加法只是算地址，真正的访问必须走 MMIO 访问器。
3. 偏移超出 `rmmio_size` 时走另一条路（`amdgpu_reg_pcie_rd32`）——
   但它并不是走 PCIe 配置空间：现代 ASIC 装的是 `amdgpu_device_indirect_rreg`，
   用 BAR5 映射里的 index/data 寄存器对做间接访问（`amdgpu_reg_access.c:amdgpu_device_indirect_rreg`），
   基址仍然是 `adev->rmmio`。变的只是「偏移怎么算」，不是「从哪个 BAR 读」。

**这段代码回答了「一个 BAR 怎么被切成好几个 IP 块段」这个问题。**
在这棵树里，切分的实现方式是：
**一次映射整个 BAR + 每个 IP 块记一组段内偏移**。
比「每个 IP 块单独 ioremap」的好处是：

- 映射次数从十几个降到一次，简化了错误处理和资源记账；
- 所有 IP 块共享一个 `void __iomem *`，`readl`/`writel` 路径统一；
- 段内偏移来自固件二进制，**新 ASIC 出来时不需要改驱动代码**，
  换一块 IP-discovery 固件就行。

代价是：每次访问寄存器都要多一次「查表 + 相加」，
而且 `reg_offset` 是二级指针（`uint32_t *`），多一次解引用。
在现代 CPU 上这些开销可以忽略，但驱动作者清楚这个取舍。

### G1.5.4 三个 BAR，三种用途

| BAR | 内容 | 映射方式 | 访问方式 | 代码位置 |
| --- | --- | --- | --- | --- |
| BAR0 | VRAM 孔径 | `ioremap_cache` / `ioremap_wc` | 普通内存访问 | `drivers/gpu/drm/amd/amdgpu/amdgpu_ttm.c:amdgpu_ttm_init` |
| BAR2 | 门铃 | `devm_ioremap_resource` / `ioremap` | `writel` | `drivers/gpu/drm/amd/amdgpu/amdgpu_doorbell_mgr.c:amdgpu_doorbell_init` |
| BAR5 | MMIO 寄存器 | `ioremap`（整块一次） | `readl` / `writel` | `drivers/gpu/drm/amd/amdgpu/amdgpu_device.c:amdgpu_device_init` |

孔径的映射特别值得看一眼，因为它最直观地体现了「BAR 是窗口」：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_ttm.c:2176-2185
	if (adev->gmc.xgmi.connected_to_cpu)
		adev->mman.aper_base_kaddr = ioremap_cache(adev->gmc.aper_base,
				adev->gmc.visible_vram_size);
	else if (adev->gmc.is_app_apu)
		DRM_DEBUG_DRIVER(
			"No need to ioremap when real vram size is 0\n");
	else
#endif
		adev->mman.aper_base_kaddr = ioremap_wc(adev->gmc.aper_base,
				adev->gmc.visible_vram_size);
```

`adev->gmc.aper_base` 就是 BAR0 的基址（见
`drivers/gpu/drm/amd/amdgpu/gmc_v7_0.c:gmc_v7_0_mc_init`），
`ioremap_cache` 是可缓存映射，`ioremap_wc` 是 write-combining 映射。

**为什么孔径要可缓存 / WC？** 因为 CPU 访问孔径 = 访问 VRAM，
而 VRAM 访问是典型的「大块顺序读」场景。
可缓存意味着 CPU 缓存能留住数据，顺序读几乎不 miss；
WC 意味着写不会被写回内存，而是直接合并写进显存，
适合「CPU 生成的纹理直接上传到显存」。

反过来，**寄存器窗口必须用不可缓存映射**（普通 `ioremap`），
因为寄存器有副作用，缓存会破坏语义。

同一颗芯片上两套截然不同的映射策略，根源就在于
「这段地址后面是显存还是寄存器」——而这件事，**只有驱动知道**。

同一个 BAR 地址，CPU 写下去的是显存还是寄存器？[BAR 窗口背后是什么](/labs/linux-kernel/#bar)把三个窗口各走一遍。

### G1.5.5 门铃区：BAR2 后面也是显存

上面说 BAR2 是门铃区，容易让人以为「门铃是一种特殊的寄存器」。
其实在 amdgpu 上，**门铃区本身是显存里划出来的一块**，
BAR2 是开在这块显存上的一个窗口。

证据在显存分配器里（`drivers/gpu/drm/amd/amdgpu/amdgpu_ttm.c:amdgpu_ttm_io_mem_reserve`）：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_ttm.c:679-684
	case AMDGPU_PL_DOORBELL:
		mem->bus.offset = mem->start << PAGE_SHIFT;
		mem->bus.offset += adev->doorbell.base;
		mem->bus.is_iomem = true;
		mem->bus.caching = ttm_uncached;
		break;
```

`mem->bus.offset += adev->doorbell.base;` 这一行说明：
门铃 BO 的总线地址 = 自己在显存里的偏移 + BAR2 的基址。
也就是说，**门铃区的物理地址落在 BAR2 的窗口范围内**，
CPU 写门铃，走的是「PCIe 写 → BAR2 窗口 → 显存里的门铃区」这条路。

而 `mem->bus.caching = ttm_uncached;` 说明它是不可缓存的 ——
理由和 G1.2.3 节说的一样：门铃写的是「投递事件」，
多写一次就是多投递一次，不能被合并。

**这是「BAR 是窗口」这个概念最好的例子**：

| BAR | 窗口后面是什么 |
| --- | --- |
| BAR0 | 显存（孔径） |
| BAR2 | 显存里的一块门铃区 |
| BAR5 | 寄存器 |

三个 BAR，**两个后面是显存，一个是寄存器**。
如果有人笼统地说「GPU 的 BAR 是显存」，这句话就完全错了。

### G1.5.6 门铃索引：CPU 敲的是哪一口钟

门铃不是一个寄存器，而是一排。每条硬件队列在门铃区里占一个槽位，
CPU 往槽位里写「队列序号」，GPU 收到后去取对应的命令。

内核的队列和用户态的队列要分开，所以门铃槽位也分开管理：

- **kernel doorbell**：内核自己用的（GFX 的 RING00/RING01、SDMA 队列）。
  数量由 `adev->doorbell.num_kernel_doorbells` 限定，
  计算方式在 `drivers/gpu/drm/amd/amdgpu/amdgpu_doorbell_mgr.c:amdgpu_doorbell_init`。
  实际分配走 `amdgpu_doorbell_create_kernel_doorbells()`
  （`drivers/gpu/drm/amd/amdgpu/amdgpu_doorbell_mgr.c:amdgpu_doorbell_create_kernel_doorbells`），
  它在显存里申请一块 BO 并拿到内核虚拟地址 `adev->doorbell.cpu_addr`。
- **user doorbell**：留给用户态进程的队列用。

为什么要限制数量？看写门铃的那段代码：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_doorbell_mgr.c:64-68
	if (index < adev->doorbell.num_kernel_doorbells)
		writel(v, adev->doorbell.cpu_addr + index);
	else
		dev_err(adev->dev,
			"writing beyond doorbell aperture: 0x%08x!\n", index);
```

`index` 是调用者给的，**内核必须自己检查它有没有越界**。
用户态能通过 ioctl 指定队列号，如果内核不校验，
一个越界的 index 就会写到 BAR2 之外的地址 —— 那已经是别的设备的寄存器了。
这是 GPU 驱动里典型的「用户态输入必须当作不可信」的例子：
**驱动替用户态守着边界，因为越界之后受害的是别的设备。**

## G1.6 用户态怎么访问 GPU 的内存

### G1.6.1 mmap 路径

用户态访问 GPU 内存，走的是 `mmap()` 系统调用。DRM 框架里的路径是：

```text
用户态 mmap(fd, offset, length)
  → file_operations.mmap  (= drm_gem_mmap)
  → drm_gem_mmap                drivers/gpu/drm/drm_gem.c:1379
  → drm_gem_object_lookup_at_offset   drivers/gpu/drm/drm_gem.c:1276
  → drm_gem_mmap_obj            drivers/gpu/drm/drm_gem.c:1225
  → 驱动的 .mmap 回调（drm_gem_ttm_mmap）
  → ttm_bo_mmap_obj             drivers/gpu/drm/ttm/ttm_bo_vm.c:489
```

第一层是 `drm_gem_mmap()`：

```c
// drivers/gpu/drm/drm_gem.c:1379-1396
int drm_gem_mmap(struct file *filp, struct vm_area_struct *vma)
{
	struct drm_gem_object *obj;
	int ret;

	obj = drm_gem_object_lookup_at_offset(filp, vma->vm_pgoff,
					      vma_pages(vma));
	if (IS_ERR(obj))
		return PTR_ERR(obj);

	ret = drm_gem_mmap_obj(obj,
			       drm_vma_node_size(&obj->vma_node) << PAGE_SHIFT,
			       vma);

	drm_gem_object_put(obj);

	return ret;
}
```

### G1.6.2 关键点：那个 offset 不是物理地址

**用户态传进来的 `offset` 既不是物理地址，也不是 BAR 地址。**
它是 DRM 的 **VMA offset** —— 一个由 DRM 自己分配出来的「句柄」。

DRM 为每个 buffer object 分配一段连续的、虚拟的偏移空间，
用户态拿这个偏移去 `mmap`，内核通过 VMA offset manager
（`drivers/gpu/drm/drm_vma_manager.c`）反查回是哪个 BO。

这么设计的原因很实际：

- **安全**：用户态拿不到任何物理地址，也就无法绕过驱动去乱改内存。
- **可移植**：偏移是 DRM 分配的，跨设备、跨进程都有统一语义。
- **可复用**：同一个 BO 可以被多个进程 mmap，DRM 用
  `drm_vma_node_is_allowed()`（`drivers/gpu/drm/drm_gem.c:drm_vma_node_is_allowed` 附近）
  检查访问权限。

反查的代码：

```c
// drivers/gpu/drm/drm_gem.c:1287-1291
	drm_vma_offset_lock_lookup(dev->vma_offset_manager);
	node = drm_vma_offset_exact_lookup_locked(dev->vma_offset_manager,
						  start, pages);
	if (likely(node)) {
		obj = container_of(node, struct drm_gem_object, vma_node);
```

注意 `drm_gem_object_lookup_at_offset()` 的注释里那句说明
（`drivers/gpu/drm/drm_gem.c:drm_gem_object_lookup_at_offset`）：
如果查到的对象引用计数已经是 0，说明它正在被销毁，必须当成无效。

### G1.6.3 落到 TTM：VM_PFNMAP

`drm_gem_mmap_obj()` 之后会调到驱动的 `.mmap` 回调。
amdgpu 用的是 TTM（Translation Table Manager）这套显存管理框架，
最终落到 `ttm_bo_mmap_obj()`：

```c
// drivers/gpu/drm/ttm/ttm_bo_vm.c:489-513
int ttm_bo_mmap_obj(struct vm_area_struct *vma, struct ttm_buffer_object *bo)
{
	/* Enforce no COW since would have really strange behavior with it. */
	if (vma_is_cow_mapping(vma))
		return -EINVAL;

	drm_gem_object_get(&bo->base);

	/*
	 * Drivers may want to override the vm_ops field. Otherwise we
	 * use TTM's default callbacks.
	 */
	if (!vma->vm_ops)
		vma->vm_ops = &ttm_bo_vm_ops;

	/*
	 * Note: We're transferring the bo reference to
	 * vma->vm_private_data here.
	 */

	vma->vm_private_data = bo;

	vm_flags_set(vma, VM_PFNMAP | VM_IO | VM_DONTEXPAND | VM_DONTDUMP);
	return 0;
}
```

`vm_flags_set(vma, VM_PFNMAP | VM_IO | VM_DONTEXPAND | VM_DONTDUMP)` 这一行信息量很大：

| flag | 含义 | 为什么 GPU 需要 |
| --- | --- | --- |
| `VM_PFNMAP` | 映射是「物理页帧直映」，没有普通的匿名页 | 页框来自显存管理器的分配，不是普通内存分配器 |
| `VM_IO` | 这是一个 I/O 映射 | 让缺页处理走 `->fault` 而不是普通缺页路径 |
| `VM_DONTEXPAND` | 不允许 `mremap` 扩张 | 扩了会破坏 GPU 内存布局 |
| `VM_DONTDUMP` | 不进 core dump | GPU 显存 dump 出来没有意义，还可能几 GB |

**这一步也再次印证了「BAR 是窗口」**：
用户态 mmap 到的可能是 VRAM（通过孔径），也可能是 GTT 里的系统内存。
用户态**不需要知道**是哪一种，它只知道自己拿到了一段可以读写的地址。
「这段地址背后是显存还是内存」这件事，被完全封在驱动和 TTM 里。

### G1.6.4 amdgpu 的两条具体路径

用户态怎么拿到那个 VMA offset？amdgpu 提供了专门的 ioctl。

第一条是 `AMDGPU_GEM_MMAP` ioctl，入口
`amdgpu_gem_mmap_ioctl()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_gem.c:amdgpu_gem_mmap_ioctl`）：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_gem.c:647-677
int amdgpu_mode_dumb_mmap(struct drm_file *filp,
			  struct drm_device *dev,
			  uint32_t handle, uint64_t *offset_p)
{
	struct drm_gem_object *gobj;
	struct amdgpu_bo *robj;

	gobj = drm_gem_object_lookup(filp, handle);
	if (!gobj)
		return -ENOENT;

	robj = gem_to_amdgpu_bo(gobj);
	if (amdgpu_ttm_tt_get_usermm(robj->tbo.ttm) ||
	    (robj->flags & AMDGPU_GEM_CREATE_NO_CPU_ACCESS)) {
		drm_gem_object_put(gobj);
		return -EPERM;
	}
	*offset_p = amdgpu_bo_mmap_offset(robj);
	drm_gem_object_put(gobj);
	return 0;
}

int amdgpu_gem_mmap_ioctl(struct drm_device *dev, void *data,
			  struct drm_file *filp)
{
	union drm_amdgpu_gem_mmap *args = data;
	uint32_t handle = args->in.handle;

	memset(args, 0, sizeof(*args));
	return amdgpu_mode_dumb_mmap(filp, dev, handle, &args->out.addr_ptr);
}
```

`amdgpu_bo_mmap_offset()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_object.h:amdgpu_bo_mmap_offset`）
就是把 BO 的 VMA 节点偏移取出来：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_object.h:232-235
static inline u64 amdgpu_bo_mmap_offset(struct amdgpu_bo *bo)
{
	return drm_vma_node_offset_addr(&bo->tbo.base.vma_node);
}
```

第二条是读寄存器：`AMDGPU_INFO_READ_MMR_REG` ioctl，
处理代码在 `drivers/gpu/drm/amd/amdgpu/amdgpu_kms.c:amdgpu_info_ioctl`。
用户态传一个寄存器偏移，内核用 `amdgpu_asic_read_register()` 读出来返回。

**为什么读寄存器要走 ioctl，而不是让用户态直接 mmap BAR？**
三个原因：

1. **安全**。寄存器能改 GPU 的几乎所有状态。让用户态直接映射寄存器窗口，
   等于把 GPU 完全交到用户进程手里，任何越界写都是灾难。
   amdgpu 在映射代码里那句 `/* TODO: block userspace mapping of io register */`
   （`drivers/gpu/drm/amd/amdgpu/amdgpu_device.c:amdgpu_device_init`）
   就是这个意思——**当年就没打算放开，后来也没放开**。
2. **需要上下文**。SRAM/MMR 读写的语义依 ASIC 而定，
   有的需要先切换时钟域、有的要走特殊通道。ioctl 让内核有机会做这些。
3. **可审计**。所有寄存器访问都经过内核，可以打 tracepoint、可以限速。

### G1.6.5 用户内存、GTT 与 VMA 偏移的分配

用户态要访问的 GPU 内存，数据不一定在显存里。
现代 GPU 有一套「统一内存」机制：显存不够时可以把页放进系统内存，
由 GPU 通过 PCIe 读写（这叫 GTT，也叫 HMM）。
所以「mmap 一个 BO」拿到的地址，背后可能是：

- **GPU 显存的物理页**（通过 BAR0 的孔径映射）；
- **系统内存的物理页**（通过 GTT 表让 GPU 去访问）。

**用户态不需要知道是哪一种。**
DRM / TTM 这一层把「BO 的物理页在哪」和「用户态的虚拟地址」彻底解耦：
用户态的虚拟地址是连续的，底下的物理页可以分散在显存和内存里。
这是虚拟内存的老把戏，GPU 只是把「页」换成了「显存的物理页」。

VMA 偏移的分配也是同一个思路。`drm_vma_offset_add()`
（`drivers/gpu/drm/drm_vma_manager.c:drm_vma_offset_add`）：

```c
// drivers/gpu/drm/drm_vma_manager.c:202-217
int drm_vma_offset_add(struct drm_vma_offset_manager *mgr,
		       struct drm_vma_offset_node *node, unsigned long pages)
{
	int ret = 0;

	write_lock(&mgr->vm_lock);

	if (!drm_mm_node_allocated(&node->vm_node))
		ret = drm_mm_insert_node(&mgr->vm_addr_space_mm,
					 &node->vm_node, pages);

	write_unlock(&mgr->vm_lock);

	return ret;
}
EXPORT_SYMBOL(drm_vma_offset_add);
```

`drm_mm_insert_node()` 是 DRM 自己的地址空间切分器
（`drm_mm` 那一套树形结构，和内核的 `mm_struct` 思路类似，
但切的是「VMA 偏移空间」而不是进程的虚拟地址空间）。
它保证**同一个 DRM 设备上，所有 BO 拿到的偏移区间互不重叠**。

好处是：**用户态不需要自己协调偏移**。
两个进程各 mmap 一个 BO，偏移一定不冲突；
同一个进程 mmap 同一个 BO 两次，拿到的是同一段偏移（内核会复用节点）。
这比让用户态自己维护一张「偏移 → 句柄」的表要安全得多。

## G1.7 中断：GPU 怎么喊人

### G1.7.1 三种中断投递方式

PCIe 设备可以用三种方式给 CPU 发中断：

| 方式 | 机制 | 特点 |
| --- | --- | --- |
| **INTx** | 传统的中断线（INTA/B/C/D），可以共享 | 慢；每个设备一条线，插槽有限；共享需要 APIC 仲裁 |
| **MSI** | 写一个内存地址，触发一次中断 | 最多 32 个向量；不需要中断线 |
| **MSI-X** | 写一张表里的一个条目，触发一次中断 | 最多 1024 个向量；每个向量可以独立配置地址和目标 CPU |

MSI/MSI-X 的本质是「**写内存触发中断**」，所以它天然支持多个向量：
每个向量对应一次不同地址的写，CPU 的中断控制器（APIC/IO-APIC）
根据那个地址知道是哪个向量。

### G1.7.2 分配向量：pci_alloc_irq_vectors

驱动通过 `pci_alloc_irq_vectors()` 申请向量。

它住在
**`drivers/pci/msi/api.c`**（不是老路径 `drivers/pci/msi/msi.c`），
入口是 `pci_alloc_irq_vectors`，真正干活的是
`pci_alloc_irq_vectors_affinity()`（`drivers/pci/msi/api.c:pci_alloc_irq_vectors_affinity`）：

```c
// drivers/pci/msi/api.c:267-296
	if (flags & PCI_IRQ_MSIX) {
		nvecs = __pci_enable_msix_range(dev, NULL, min_vecs, max_vecs,
						affd, flags);
		if (nvecs > 0)
			return nvecs;
	}

	if (flags & PCI_IRQ_MSI) {
		nvecs = __pci_enable_msi_range(dev, min_vecs, max_vecs, affd);
		if (nvecs > 0)
			return nvecs;
	}

	/* use INTx IRQ if allowed */
	if (flags & PCI_IRQ_INTX) {
		if (min_vecs == 1 && dev->irq) {
			/*
			 * Invoke the affinity spreading logic to ensure that
			 * the device driver can adjust queue configuration
			 * for the single interrupt case.
			 */
			if (affd)
				irq_create_affinity_masks(1, affd);
			pci_intx(dev, 1);
			return 1;
		}
	}

	return nvecs;
}
```

**优先级是 MSI-X > MSI > INTx**，而且是自动降级的：
只要驱动在 `flags` 里允许了多种类型，内核就按这个顺序尝试，
MSI-X 不可用就退到 MSI，再不行退到 INTx。
`pci_alloc_irq_vectors()` 的 `min_vecs` / `max_vecs` 是**向量数区间**。

`__pci_enable_msix_range()`（`drivers/pci/msi/msi.c:__pci_enable_msix_range`）里有个关键约束：

```c
// drivers/pci/msi/msi.c:826-842
	hwsize = pci_msix_vec_count(dev);
	if (hwsize < 0)
		return hwsize;

	if (!pci_msix_validate_entries(dev, entries, nvec))
		return -EINVAL;

	if (hwsize < nvec) {
		/* Keep the IRQ virtual hackery working */
		if (flags & PCI_IRQ_VIRTUAL)
			hwsize = nvec;
		else
			nvec = hwsize;
	}

	if (nvec < minvec)
		return -ENOSPC;
```

**向量数上限由设备的 MSI-X 表大小决定。**
GPU 芯片通常提供很大的 MSI-X 表（几十上百个向量），
所以「一个队列一个向量」在硬件上是可行的。

### G1.7.3 irq_domain：把硬件中断号变成 Linux IRQ

中断在 Linux 里有两套编号：**hwirq**（硬件编号）
和 **virq**（Linux 虚拟中断号）。`irq_domain` 负责这两者的映射。

典型场景：

- PCI 设备的 MSI-X 向量由 MSI-X 硬件分配一个 hwirq，
  中断控制器（IO-APIC 或 `msi_domain`）为它分配一个 virq。
- GPU 自己是一个**中断控制器**：它有几百个内部中断源（GFX 通道完成、
  SDMA 页面故障、PSP 消息、PSP 的 UALINK 事件……），
  但对外只暴露**一个** PCIe MSI-X 向量。
  内部这几百个源要能被别的驱动（比如 ACP 驱动）注册处理，
  就需要 GPU 自己提供一个 irq_domain。

amdgpu 就是这么做的：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_irq.c:835-845
int amdgpu_irq_add_domain(struct amdgpu_device *adev)
{
	adev->irq.domain = irq_domain_create_linear(NULL, AMDGPU_MAX_IRQ_SRC_ID,
						    &amdgpu_hw_irqdomain_ops, adev);
	if (!adev->irq.domain) {
		dev_err(adev->dev, "GPU irq add domain failed\n");
		return -ENODEV;
	}

	return 0;
}
```

`AMDGPU_MAX_IRQ_SRC_ID` = 0x100 = 256
（`drivers/gpu/drm/amd/amdgpu/amdgpu_irq.h:AMDGPU_MAX_IRQ_SRC_ID`），
所以这是一个 256 级的 linear domain。

**注意一个容易搞错的地方**：`irq_domain_add_irq()` 这个 API
**在这棵树里已经不存在了**。

新代码用 `irq_domain_alloc_irqs()`
（`include/linux/irqdomain.h:__irq_domain_alloc_irqs`，转调 `__irq_domain_alloc_irqs()`
在 `kernel/irq/irqdomain.c:__irq_domain_alloc_irqs`）

或者 `irq_create_mapping()`
（`include/linux/irqdomain.h:irq_create_mapping`，实现在 `kernel/irq/irqdomain.c:irq_create_mapping_affinity`）。

amdgpu 用的是后者，因为它要的是「按需映射某一个 src_id」：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_irq.c:876-881
unsigned int amdgpu_irq_create_mapping(struct amdgpu_device *adev, unsigned int src_id)
{
	adev->irq.virq[src_id] = irq_create_mapping(adev->irq.domain, src_id);

	return adev->irq.virq[src_id];
}
```

`irq_create_mapping()` 是「懒映射」：只有真正要用这个中断源的驱动
才会去创建 virq，没用到的 src_id 永远不占中断号。
256 个源不可能全部分配中断号——那会浪费 Linux 的中断号空间。

### G1.7.4 关键：这棵树里的 amdgpu 只申请了一个中断向量

这是本节要重点讲清楚的地方 —— 它和流传很广的
「GPU 一个队列一个中断向量」说法并不一样。

很多资料说「GPU 每个队列一个中断向量」。在这棵树里，**amdgpu 不是这样做的**。
`amdgpu_irq_init()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_irq.c:amdgpu_irq_init`）的代码写得很明确：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_irq.c:363-393
	/* Enable MSI if not disabled by module parameter */
	adev->irq.msi_enabled = false;

	if (!amdgpu_msi_ok(adev))
		flags = PCI_IRQ_INTX;
	else
		flags = PCI_IRQ_ALL_TYPES;

	/* we only need one vector */
	r = pci_alloc_irq_vectors(adev->pdev, 1, 1, flags);
	if (r < 0) {
		dev_err(adev->dev, "Failed to alloc msi vectors\n");
		return r;
	}

	if (amdgpu_msi_ok(adev)) {
		adev->irq.msi_enabled = true;
		dev_dbg(adev->dev, "using MSI/MSI-X.\n");
	}

	INIT_WORK(&adev->irq.ih1_work, amdgpu_irq_handle_ih1);
	INIT_WORK(&adev->irq.ih2_work, amdgpu_irq_handle_ih2);
	INIT_WORK(&adev->irq.ih_soft_work, amdgpu_irq_handle_ih_soft);
	INIT_WORK(&adev->irq.ih_psp_work, amdgpu_irq_handle_ih_psp);
	INIT_WORK(&adev->irq.ih_ualink_work, amdgpu_irq_handle_ih_ualink);

	/* Use vector 0 for MSI-X. */
	r = pci_irq_vector(adev->pdev, 0);
	if (r < 0)
		goto free_vectors;
	irq = r;
```

三个数字必须看清楚：

- `pci_alloc_irq_vectors(adev->pdev, 1, 1, flags)`：
  **min = 1，max = 1**。只申请一个向量。上面那行注释
  `/* we only need one vector */` 说得很直白。
- `pci_irq_vector(adev->pdev, 0)`：用的是 **0 号向量**。
- `request_irq(irq, amdgpu_irq_handler, IRQF_SHARED, ...)`
  （`drivers/gpu/drm/amd/amdgpu/amdgpu_irq.c:amdgpu_irq_init`）：
  注册的处理器只有一个 `amdgpu_irq_handler`。

**那么十几个队列的中断去哪了？**

答案是 **IH（Interrupt Handler）环**：GPU 内部有一个硬件模块，
它把各个 IP 块的中断事件打包成「中断向量（IV, Interrupt Vector）」，
写进一块**主机可见的内存环**里；CPU 收到那唯一的一个 MSI-X 中断后，
去读这个环，把里面的 IV 逐条分发到对应的 IP 块。

IH 环的结构在 `drivers/gpu/drm/amd/amdgpu/amdgpu_ih.h:amdgpu_ih_ring`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_ih.h:53-72
struct amdgpu_ih_ring {
	unsigned		ring_size;
	uint32_t		ptr_mask;
	u32			doorbell_index;
	bool			use_doorbell;
	bool			use_bus_addr;

	struct amdgpu_bo	*ring_obj;
	uint32_t		*ring;
	uint64_t		gpu_addr;

	uint64_t	wptr_addr;
	uint32_t		*wptr_cpu;

	uint64_t	rptr_addr;
	uint32_t		*rptr_cpu;

	bool                    enabled;
	unsigned		rptr;
	struct amdgpu_ih_regs	ih_regs;
```

这是一个典型的**生产者-消费者环**：
GPU（生产者）写 `ring` 并更新 `wptr`；CPU（消费者）读 `ring` 并更新 `rptr`。

顶层的中断处理器只做一件事：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_irq.c:235-248
static irqreturn_t amdgpu_irq_handler(int irq, void *arg)
{
	struct drm_device *dev = (struct drm_device *) arg;
	struct amdgpu_device *adev = drm_to_adev(dev);
	irqreturn_t ret;

	ret = amdgpu_ih_process(adev, &adev->irq.ih);
	if (ret == IRQ_HANDLED)
		pm_runtime_mark_last_busy(dev->dev);

	amdgpu_ras_interrupt_fatal_error_handler(adev);

	return ret;
}
```

然后 `amdgpu_ih_process()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_ih.c:amdgpu_ih_process`）
逐条取 IV，交给 `amdgpu_irq_dispatch()`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_irq.c:546-560
	client_id = entry.client_id;
	src_id = entry.src_id;

	if (client_id >= AMDGPU_IRQ_CLIENTID_MAX) {
		dev_dbg(adev->dev, "Invalid client_id in IV: %d\n", client_id);

	} else	if (src_id >= AMDGPU_MAX_IRQ_SRC_ID) {
		dev_dbg(adev->dev, "Invalid src_id in IV: %d\n", src_id);

	} else if (((client_id == AMDGPU_IRQ_CLIENTID_LEGACY) ||
		    (client_id == SOC15_IH_CLIENTID_ISP)) &&
		   adev->irq.virq[src_id]) {
		generic_handle_domain_irq(adev->irq.domain, src_id);

	} else if (!adev->irq.client[client_id].sources) {
```

**这就是「中断向量数与队列数的关系」的准确答案**：

> **在这棵树里，PCIe 层的 MSI-X 向量数 = 1，与队列数无关。**
> **队列级的中断区分，是在 GPU 内部的 IH 环里用 `client_id` + `src_id`
> 两个字段做的软件解复用。**

那 `client_id` 和 `src_id` 怎么把「哪个队列」区分出来的？
靠的是 `enum amdgpu_cp_irq`（`drivers/gpu/drm/amd/amdgpu/amdgpu.h:amdgpu_cp_irq`）：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu.h:336-349
enum amdgpu_cp_irq {
	AMDGPU_CP_IRQ_GFX_ME0_PIPE0_EOP = 0,
	AMDGPU_CP_IRQ_GFX_ME0_PIPE1_EOP,
	AMDGPU_CP_IRQ_COMPUTE_MEC1_PIPE0_EOP,
	AMDGPU_CP_IRQ_COMPUTE_MEC1_PIPE1_EOP,
	AMDGPU_CP_IRQ_COMPUTE_MEC1_PIPE2_EOP,
	AMDGPU_CP_IRQ_COMPUTE_MEC1_PIPE3_EOP,
	AMDGPU_CP_IRQ_COMPUTE_MEC2_PIPE0_EOP,
	AMDGPU_CP_IRQ_COMPUTE_MEC2_PIPE1_EOP,
	AMDGPU_CP_IRQ_COMPUTE_MEC2_PIPE2_EOP,
	AMDGPU_CP_IRQ_COMPUTE_MEC2_PIPE3_EOP,

	AMDGPU_CP_IRQ_LAST
};
```

**注意粒度是「通道（pipe）」不是「队列」。**
一颗芯片上 GFX 有 2 个 pipe、COMPUTE 有 8 个 pipe，
EOP（End Of Packet）中断就是按 pipe 报的，
而不是按用户提交的每一个队列报的。

同一个 pipe 上的多个队列共享一个中断源，
驱动靠查询各自的「ring 的状态寄存器」来分辨是哪个队列完成 ——
这是典型的 **interrupt coalescing**（中断合并）：
把多个小事件合并成一次中断，减少中断风暴。

`amdgpu_irq_add_id()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_irq.c:amdgpu_irq_add_id`）
就是把一个 IP 块的中断源注册到这张分发表上：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_irq.c:480-498
	if (client_id >= AMDGPU_IRQ_CLIENTID_MAX)
		return -EINVAL;

	if (src_id >= AMDGPU_MAX_IRQ_SRC_ID)
		return -EINVAL;

	if (!source->funcs)
		return -EINVAL;

	if (!adev->irq.client[client_id].sources) {
		adev->irq.client[client_id].sources =
			kzalloc_objs(struct amdgpu_irq_src *,
				     AMDGPU_MAX_IRQ_SRC_ID);
		if (!adev->irq.client[client_id].sources)
			return -ENOMEM;
	}

	if (adev->irq.client[client_id].sources[src_id] != NULL)
		return -EINVAL;
```

`client[client_id].sources[src_id]` 就是一张二维分发表，
`source->funcs->process` 是真正的处理函数。

### G1.7.5 那「多队列要多向量」的说法从哪来

上面说的是 amdgpu 的做法。但「一个队列一个中断向量」这个说法本身没错，
它是**另一种设计**，两种设计在 PCIe 层长得很像，在软件层完全不同。

| 设计 | PCIe 层向量数 | 队列区分方式 | 优点 | 缺点 |
| --- | --- | --- | --- | --- |
| **每队列一向量** | = 队列数 | 硬件直接区分 | 延迟低，无 demux 开销 | 中断风暴；MSI-X 表有限；每向量都要独立 affinity |
| **单向量 + IH 环**（amdgpu 这棵树） | 1 | 软件按 `client_id`/`src_id` 解复用 | 中断开销可控；队列数不受向量表限制 | 多一次软件分发；IH 环要防溢出 |

判断一个驱动是哪一种，最快的办法就是看 `pci_alloc_irq_vectors()` 的参数：
`max_vecs` 等于 1 就是单向量设计，大于 1 就是多向量设计。

**为什么要做软件解复用？** 因为 PCIe 的 posted write 语义下，
中断本质上就是一次内存写。如果每个小事件都触发一次中断，
在几千个队列的场景下 CPU 会淹没在中断里。

而且驱动往往还要在中断上下文里做很轻的事（置一个位、唤醒等待者），
把它推迟到 work 里处理更划算 —— 注意 `amdgpu_irq_init()` 里那五个
`INIT_WORK`（`drivers/gpu/drm/amd/amdgpu/amdgpu_irq.c:INIT_WORK`）。

ih1 / ih2 / ih_soft / ih_psp / ih_ualink 这五个 IH 环各自有独立的 work，
处理被推迟到进程上下文。

### G1.7.6 怎么数 GPU 的中断向量

`/proc/interrupts` 里每个 Linux 中断号一行。
GPU 的 MSI-X 向量会显示成一条（因为只申请了一个）：

```bash
cat /proc/interrupts | grep -i drm
```

输出大概是：

```text
  42:  123456      PCI-MSI 67120864-edge      amdgpu
```

怎么读这行：

- `42` 是 Linux 中断号（virq）。
- `67120864` 是 PCI 的地址（domain:bus:device:function 的编码），
  用来确认这条中断属于哪张卡。
- `edge` 是触发方式（MSI-X 是边沿触发）。
- `amdgpu` 是驱动名（来自 `request_irq()` 的最后一个参数，
  也就是 `adev_to_drm(adev)->driver->name`）。

**如果你的卡是「每队列一向量」的设计，这里会是 N 行**，
N 等于驱动申请的最大向量数。所以**数一下有几行，
就知道驱动用的是哪种中断模型**——这是最快的自检方法。

另外，别忘了 GPU 上还有别的中断源：
ACP（音频协处理器）、PSP、UCSI 等，各占各的行。

### G1.7.7 irq_domain 的两种形态

`irq_domain` 有两种典型形态，amdgpu 用的是第一种。

- **linear（线性域）**：hwirq 就是 0..N 的连续编号，和硬件编号一一对应，
  映射关系存在一张数组里。amdgpu 用的就是这种：
  `irq_domain_create_linear(NULL, AMDGPU_MAX_IRQ_SRC_ID, ...)`
  （`drivers/gpu/drm/amd/amdgpu/amdgpu_irq.c:amdgpu_irq_add_domain`），256 级。
  好处是查表 O(1)；代价是域的大小在创建时定死了。
- **hierarchical（层级域）**：hwirq 被拆成若干段（segment），每段再往下细分。
  适合「中断号很多、需要按组分配」的场景，比如 PCIe switch 后面的设备。

linear 域有一个副作用值得记住：**没被使用的 src_id 也占掉一个槽位**，
只是不占 Linux 的 virq —— 因为 virq 是懒创建的
（`irq_create_mapping()`，`include/linux/irqdomain.h:irq_create_mapping`）。
所以一个 256 级的域，实际用到的 virq 可能只有十几个。

**那 virq 到底是谁的？** virq 就是 Linux 的中断号，
`/proc/interrupts` 里显示的就是它。

`generic_handle_domain_irq(adev->irq.domain, src_id)`
（`drivers/gpu/drm/amd/amdgpu/amdgpu_irq.c:amdgpu_irq_dispatch`）的作用是：
把硬件的这个 src_id 翻译成 virq，再调用注册在这个 virq 上的处理函数。

换句话说，**GPU 既是一个 PCI 设备，又是一个中断控制器**，
两套编号体系并存，中间靠 irq_domain 搭桥。
这也是为什么 `amdgpu_irq_add_domain()` 的注释里说这个域是给
「由别的驱动驱动的、但会发 GPU 中断的组件」用的（比如 ACP）。

### G1.7.8 MSI-X 到底长什么样

MSI-X 在设备里有一张表，每个表项 16 字节，格式是：

| 偏移 | 大小 | 内容 |
| --- | --- | --- |
| 0 | 8 | Message Address（往这里写就触发中断） |
| 8 | 4 | Message Upper Address（64 位地址的高位） |
| 12 | 4 | Vector Control（bit0 = mask，置 1 表示屏蔽这个向量） |

表项数量写死在设备的能力位里（`PCI_MSIX_FLAGS_QSIZE`，
`include/uapi/linux/pci_regs.h:PCI_MSIX_FLAGS_QSIZE`，掩码 `0x07FF`，即最多 2048 个）。
内核读它的代码是 `pci_msix_vec_count()`（`drivers/pci/msi/api.c:pci_msix_vec_count`）：

```c
// drivers/pci/msi/api.c:70-79
int pci_msix_vec_count(struct pci_dev *dev)
{
	u16 control;

	if (!dev->msix_cap)
		return -EINVAL;

	pci_read_config_word(dev, dev->msix_cap + PCI_MSIX_FLAGS, &control);
	return msix_table_size(control);
}
```

**MSI 和 MSI-X 的本质区别**：

| | MSI | MSI-X |
| --- | --- | --- |
| 有没有表 | 没有 | 有 |
| 向量怎么表示 | 一个地址 + 一个 data 值 | 表项，每项一个地址 |
| 上限 | 32 | 2048（常见实现 256 或 1024） |
| 每个向量能单独屏蔽吗 | 不能（要关整个设备） | 能（Vector Control 的 mask 位） |

对 GPU 来说这个差别很关键：GPU 内部的中断源可能有几百个，
MSI 的 32 个上限根本不够，MSI-X 才够。
但 amdgpu 这棵树里只用了 1 个向量 —— 因为它在软件层就做了解复用，
根本不需要那么多硬件向量。

**这就是「软件解复用」的价值**：
不去占用宝贵的 MSI-X 向量表，也不用为每个向量单独配置 CPU affinity，
一个向量 + 一张软件分发表就够了。

## G1.8 其它系统级资源：电源、复位与错误处理

### G1.8.1 D0 / D3cold：GPU 的省电状态

PCI 设备的电源状态分 D0（工作）、D1、D2、D3hot、D3cold。
D3cold 意味着「设备主电被切断了」——**这时候 BAR 完全不可访问**。

进入 D3cold 的代码在 `__pci_set_power_state()`
（`drivers/pci/pci.c:__pci_set_power_state`）：

```c
// drivers/pci/pci.c:1604-1617
	if (state == PCI_D3cold) {
		/*
		 * To put the device in D3cold, put it into D3hot in the native
		 * way, then put it into D3cold using platform ops.
		 */
		error = pci_set_low_power_state(dev, PCI_D3hot, locked);

		if (pci_platform_power_transition(dev, PCI_D3cold))
			return error;

		/* Powering off a bridge may power off the whole hierarchy */
		if (dev->current_state == PCI_D3cold)
			__pci_bus_set_current_state(dev->subordinate, PCI_D3cold, locked);
	} else {
```

**先 D3hot 再 D3cold** 是 PCIe 规范要求的顺序：
D3hot 是「主电还在、时钟可能停了」，D3cold 是「主电断了」，
必须一级一级降。这个顺序约束在 `pci_set_low_power_state()` 里实现。

驱动侧的入口是 **runtime PM**。PCI 核心提供了
`pci_pm_runtime_suspend()`（`drivers/pci/pci-driver.c:pci_pm_runtime_suspend`）、
`pci_pm_runtime_resume()`（`drivers/pci/pci-driver.c:pci_pm_runtime_resume`）。

`pci_pm_runtime_idle()`（`drivers/pci/pci-driver.c:pci_pm_runtime_idle`），
挂在 `pci_dev_pm_ops`（`drivers/pci/pci-driver.c:pci_dev_pm_ops`）上。

GPU 驱动一般用 `pm_runtime_get_sync()` / `pm_runtime_put_autosuspend()` 包裹每一次
寄存器访问。看 amdgpu 的中断处理器（`drivers/gpu/drm/amd/amdgpu/amdgpu_irq.c:amdgpu_irq_handler`），
里面有一句：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_irq.c:241-243
	ret = amdgpu_ih_process(adev, &adev->irq.ih);
	if (ret == IRQ_HANDLED)
		pm_runtime_mark_last_busy(dev->dev);
```

`pm_runtime_mark_last_busy()` 告诉 PM 核心「刚刚还在用，别急着挂起」。

**实践意义**：GPU 挂在 D3cold 时，你去读寄存器会得到 `-1`，
会看到设备像是「死了」。排查时先确认电源状态。

### G1.8.2 FLR：Function Level Reset

**FLR = Function Level Reset**，是 PCIe 定义的一种「软复位」：
只复位一个 PCI function（一个设备功能），不影响同一芯片上的其他 function
（比如一张卡上的 GPU function 和音频 function 是分开的）。

FLR 的实现分两层：PCIe 规范的「写一个寄存器触发」，
和「走 CFG 空间的 FLR 能力位」。内核里的入口是 `pcie_flr()`
（`drivers/pci/pci.c:pcie_flr`）和 `pcie_reset_flr()`
（`drivers/pci/pci.c:pcie_reset_flr`），能力位是 `PCI_EXP_DEVCTL_BCR_FLR`。

**FLR 什么时候用？**

- **VF 热重置**：虚拟机里的 GPU 直通设备，管理员想重置它。
- **驱动自己请求**：GPU 挂了又救不回来，走「软复位」比「整机复位」代价小。
- **GPU reset 的一种实现**：某些 ASIC 支持通过 FLR 触发内部复位。

amdgpu 里 FLR 出现在虚拟化路径上，`amdgpu_virt_pre_reset()`
（`drivers/gpu/drm/amd/amdgpu/amdgpu_virt.c:amdgpu_sriov_vf_mode`）里
能看到驱动把 MP1 状态机置到 `PP_MP1_STATE_FLR`。

**FLR 和「GPU reset」不是一回事**，这点要分清：

| | FLR | GPU reset |
| --- | --- | --- |
| 层次 | PCIe 层（总线功能复位） | GPU 芯片内部复位 |
| 粒度 | 一个 PCI function | 整颗 GPU（或某个 IP 块） |
| 实现 | PCIe 规范定义的寄存器操作 | GPU 自己的复位机制（不同 ASIC 完全不同） |
| 谁做 | PCIe 控制器 / 驱动 | GPU 驱动 |

### G1.8.3 GPU reset：内核里的框架

GPU 挂死（Xid、RAS 错误、MMIO fault）之后，
「谁来决定要不要 reset、怎么 reset」是个大问题。
amdgpu 为此建了一套框架。

**框架的入口**是 `amdgpu_device_gpu_recover()`
（`amdgpu_device.c:amdgpu_device_gpu_recover`），
它最终会调到 `amdgpu_reset_perform_reset()`
（`drivers/gpu/drm/amd/amdgpu/amdgpu_reset.c:amdgpu_reset_perform_reset`）：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_reset.c:250-268
int amdgpu_reset_perform_reset(struct amdgpu_device *adev,
			       struct amdgpu_reset_context *reset_context)
{
	int ret;
	struct amdgpu_reset_handler *reset_handler = NULL;

	if (adev->reset_cntl)
		reset_handler = adev->reset_cntl->get_reset_handler(
			adev->reset_cntl, reset_context);
	if (!reset_handler)
		return -EOPNOTSUPP;

	ret = reset_handler->perform_reset(adev->reset_cntl, reset_context);
	if (ret)
		return ret;

	return reset_handler->restore_hwcontext(adev->reset_cntl,
						reset_context);
}
```

三个阶段清晰可见：

1. `get_reset_handler()`：根据 reset 的**来源**（`reset_context->src`）
   选出合适的复位策略。不同来源用不同的复位方法
   （`AMD_RESET_METHOD_MODE1` 还是 `AMD_RESET_METHOD_MODE2`，
   定义在 `drivers/gpu/drm/amd/amdgpu/amdgpu_reset.h:AMDGPU_RESET_SRCS` 附近）。
2. `perform_reset()`：真正执行复位。
3. `restore_hwcontext()`：把软件状态重新推给硬件（队列、上下文、时钟……）。

复位框架的初始化在 `amdgpu_reset_init()`
（`drivers/gpu/drm/amd/amdgpu/amdgpu_reset.c:amdgpu_reset_init`），
由 `amdgpu_device_init()` 调用（`drivers/gpu/drm/amd/amdgpu/amdgpu_device.c:amdgpu_device_init`）。

**复位来源**枚举在 `drivers/gpu/drm/amd/amdgpu/amdgpu_reset.h:AMDGPU_RESET_SRCS`：

| 来源 | 含义 |
| --- | --- |
| `AMDGPU_RESET_SRC_JOB` | 某个作业超时（典型的 GPU hang） |
| `AMDGPU_RESET_SRC_RAS` | RAS 子系统报告的硬件错误 |
| `AMDGPU_RESET_SRC_MES` | 内存引擎自检失败 |
| `AMDGPU_RESET_SRC_HWS` | 看门狗超时 |
| `AMDGPU_RESET_SRC_USER` | 用户态主动请求 |
| `AMDGPU_RESET_SRC_USERQ` | 用户队列相关 |

**注意：不同来源走不同的复位策略。** 比如一个作业超时
（用户态的活儿干错了）没必要用最重的复位方式；
而硬件 RAS 错误可能必须用更强的复位。

### G1.8.4 RAS 与「Xid 类错误」

**先说清楚术语**：「Xid」是 NVIDIA 专有驱动里的错误码编号
（比如 Xid 79 = GPUTASK 挂起，Xid 31 = MMIO fault），
**它不是 Linux 内核的术语，在内核源码树里搜不到**。
所以本文不会给一个「Xid 号 ↔ 内核函数」的对照表 —— 那种表在开源树里无从核对。

**但在概念上确实存在对应物**：「GPU 检测到硬件级错误并需要恢复」。
AMD 这一侧的开源实现是 **RAS（Reliability, Availability, Serviceability）**
子系统，代码在 `drivers/gpu/drm/amd/amdgpu/amdgpu_ras.c`。

RAS 报致命错误时，走的是和普通作业超时一样的恢复通道，
只是 reset 的来源标记不同：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_ras.c:2807-2808
		reset_context.src = AMDGPU_RESET_SRC_RAS;
		set_bit(AMDGPU_SKIP_COREDUMP, &reset_context.flags);
```

上面 `reset_context.src = AMDGPU_RESET_SRC_RAS;` 标记了来源，
最后调到 `amdgpu_device_gpu_recover(ras->adev, NULL, &reset_context);`
（`drivers/gpu/drm/amd/amdgpu/amdgpu_ras.c:amdgpu_ras_do_recovery`）。

**所以「Xid 类错误 ↔ reset」这个关系，在开源树里的准确表述是**：

> GPU 的硬件错误检测机制（AMD 叫 RAS，NVIDIA 叫 Xid）
> → 设置 reset 来源标记 → 走统一的 `amdgpu_device_gpu_recover()` 流程
> → `amdgpu_reset_perform_reset()` 按来源选策略 → 复位 → 恢复上下文。

复位方式的选择见 `amdgpu_reset_get_desc()`
（`drivers/gpu/drm/amd/amdgpu/amdgpu_reset.c:amdgpu_reset_get_desc`），
`AMDGPU_RAS_GPU_RESET_MODE1_RESET` / `MODE2_RESET`

（`drivers/gpu/drm/amd/amdgpu/amdgpu_ras.h:AMDGPU_RAS_GPU_RESET_MODE2_RESET`）说明
**连 RAS 错误本身都有两种复位强度**。

### G1.8.5 PCIe 错误恢复回调

还有一层：PCIe 层面的错误（AER）也会触发恢复。
内核通过 `struct pci_error_handlers` 让驱动挂钩四个回调。
amdgpu 的注册在 `drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:amdgpu_pci_err_handler`：

| 回调 | 何时被调用 | amdgpu 的实现 |
| --- | --- | --- |
| `error_detected` | PCI 总线错误被检测到 | `amdgpu_pci_error_detected`（`amdgpu_device.c:amdgpu_pci_error_detected`） |
| `mmio_enabled` | MMIO 解码被重新打开 | `amdgpu_pci_mmio_enabled`（`amdgpu_device.c:amdgpu_pci_mmio_enabled`） |
| `slot_reset` | 插槽被复位 | `amdgpu_pci_slot_reset`（`amdgpu_device.c:amdgpu_pci_slot_reset`） |
| `err_handler` | 汇总 | `amdgpu_pci_err_handler`（`amdgpu_drv.c:amdgpu_pci_err_handler`） |

这套机制处理的是「PCIe 总线本身出错」的情况
（比如 GPU 从 PCIe 插槽里物理松动了一下又插回去了）。
此时内核会禁用 MMIO、复位设备、重新使能，
驱动需要在回调里重新初始化自己的状态 —— `amdgpu_pci_mmio_enabled()`
就是干这个的。

### G1.8.6 时钟、门控与 ASPM：省电的另外几层

GPU 的省电不只有 D3cold 一个层次，实际上有好几层可以同时生效：

| 层次 | 开关 | 谁管 |
| --- | --- | --- |
| 电源状态 | D0 / D3hot / D3cold | PCI 核心（`drivers/pci/pci.c`） |
| ASPM（链路省电） | L0s / L1 / L1ss | PCIe 端口与设备协商 |
| 时钟门控 | 各 IP 块的 clock gate | GPU 驱动 |
| SRBM 软复位 | 局部复位某个 IP 块 | GPU 驱动 |

**ASPM（Active State Power Management）** 指 PCIe 链路本身的省电机制：
链路空闲时进入 L1（降低链路速率甚至关掉），有流量时回到 L0。
它需要链路两端协商，所以是「设备 + 桥 + 根端口」三方的事。

内核里的入口是 `pcie_aspm_powersave_config_link()`，
在 `do_pci_enable_device()` 里被调用。

**时钟门控**是 GPU 特有的一层：GPU 内部几十个 IP 块，
不用的时候可以把它们的时钟停掉（gate），省电又省发热。
但时钟停掉之后访问它们的寄存器会出问题（挂住或者读到全 1），
所以驱动必须保证「访问寄存器前先开时钟」。

这就是为什么 GPU 驱动的寄存器访问路径上到处都有
`amdgpu_device_skip_hw_access()` 这样的检查
（`drivers/gpu/drm/amd/amdgpu/amdgpu_device.c:amdgpu_device_skip_hw_access`）：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_device.c:908-912
/* Check if hw access should be skipped because of hotplug or device error */
bool amdgpu_device_skip_hw_access(struct amdgpu_device *adev)
{
	if (adev->no_hw_access)
		return true;
```

「设备出错或者正在热插拔」的时候，访问硬件寄存器是危险的 ——
可能挂死 CPU，或者读到垃圾。所以驱动在每个寄存器访问点都先问一句
「现在还能访问硬件吗」。

**SRBM 软复位**能只复位一个 IP 块而不动整颗 GPU，
比如复位一个挂死的 SDMA 引擎，而不用把整张卡重启。
相关代码在 `drivers/gpu/drm/amd/amdgpu/gfx_v7_0.c:gfx_v7_0_soft_reset` 的
`gfx_v7_0_soft_reset()`：

```c
// drivers/gpu/drm/amd/amdgpu/gfx_v7_0.c:4537-4543
static int gfx_v7_0_soft_reset(struct amdgpu_ip_block *ip_block)
{
	struct amdgpu_device *adev = ip_block->adev;
	u32 grbm_soft_reset = 0, srbm_soft_reset = 0;
	u32 tmp;
	int i;
	int r;
```

`GRBM` 是 GFX 的命令处理器（Graphics Register Bus Master），
`SRBM` 是 SDMA 的对应物。**能只复位一个块而不复位整颗芯片，
是 GPU 错误恢复能做到「细粒度」的关键** ——
一个视频解码引擎挂死，不该让正在跑的计算任务陪葬。

## G1.9 排查手册：出问题先看哪里

下面这张表是「症状 → 该看哪」的路标。

| 症状 | 第一条命令 | 说明 |
| --- | --- | --- |
| 卡完全认不到 | `lspci -nn \| grep -i vga` | 看 vendor/device id 在不在 |
| 认到了但没驱动 | `lspci -k -d ::0300` | `-k` 显示占用该设备的内核驱动 |
| BAR 地址不对 | `lspci -vvv -s <slot>` | 看 `Memory at 0x...` 那一段 |
| MSI-X 有几个向量 | `lspci -vvv -s <slot> \| grep -A2 "MSI-X"` | `Table Size` 就是硬件向量数 |
| 驱动有没有绑上 | `lsmod \| grep amdgpu` / `dmesg \| grep -i amdgpu` | 看 probe 有没有报错 |
| 是不是加载失败 | `dmesg \| grep -iE "amdgpu\|drm" \| head -50` | probe 失败原因在这里 |
| 资源分配 | `ls -l /sys/bus/pci/devices/0000:01:00.0/resource*` | 每个 BAR 一个文件，内容是起始地址和长度 |
| BAR 原始值 | `setpci -s 01:00.0 0x10.l 0x14.l 0x18.l` | 直接读配置空间里的 BAR |
| 显存孔径 | `setpci -s 01:00.0 0x10.l` | BAR0 就是孔径 |
| 中断向量数 | `cat /proc/interrupts \| grep -i drm` | **几行就是几个向量** |
| 中断归属哪张卡 | `cat /proc/interrupts \| grep -i <PCI 地址>` | 对应 `lspci` 里的地址 |
| 是不是被 runtime PM 挂了 | `cat /sys/bus/pci/devices/0000:01:00.0/power_state` | 不是 D0 就是被挂起了 |
| 手动唤醒 | `echo on > /sys/bus/pci/devices/0000:01:00.0/power/control` | 排除 D3cold 导致的「读寄存器全 1」 |
| 设备电源状态 | `cat /sys/bus/pci/devices/0000:01:00.0/power_state` | 同上 |
| 复位 | `echo 1 > /sys/bus/pci/devices/0000:01:00.0/reset` | PCI 层级复位（不是 GPU reset） |
| 运行时挂死 | `dmesg \| grep -iE "xid\|ras\|timeout\|reset"` | 找 reset 的触发原因 |
| GPU 占用者 | `fuser -v /dev/dri/card0` / `lsof /dev/dri/*` | 谁占着卡 |
| 显存占用 | `cat /sys/kernel/debug/dri/0/amdgpu_gem_info` | 每个 BO 的显存占用 |

**几个容易踩的坑：**

1. `lspci -vvv` 里 BAR 显示成 `Memory at 0x... [size=16G]`，
   那个 16G 是**窗口大小**，不是「有 16G 显存」。
   显存大小要看 `cat /sys/class/drm/card0/device/mem_info_vram_total`
   （AMD 卡的路径，依驱动而异）。

2. `resource0` `resource1` … 对应 BAR0、BAR1……
   `cat /sys/bus/pci/devices/0000:01:00.0/resource0` 会打印
   `0x00000000e0000000 0x0000000010000000`（起始地址 长度）。
   **长度就是窗口大小。**

3. `/proc/interrupts` 里的行数反映的是**驱动申请了几个向量**，
   不是硬件支持几个。硬件支持几个看 `lspci -vvv` 的 MSI-X Table Size。

## G1.10 动手

如果你手上有 Linux 机器（哪怕没有独显，带核显也行），
下面这些命令能让你把这篇讲的东西亲手看一遍。

### G1.10.1 先看自己机器上的 GPU 长什么样

```bash
# 列出所有显示类设备（class code 0300）
lspci -nn | grep -iE 'VGA|Display|3D controller'

# 看某张卡的完整信息（把 01:00.0 换成你的）
lspci -vvv -s 01:00.0

# 重点看这几段：
#   Region 0: Memory at 0x... [size=16G]      <- BAR0，显存孔径
#   Region 2: Memory at 0x... [size=4K]       <- BAR2，门铃
#   Region 5: Memory at 0x... [size=2M]       <- BAR5，寄存器
#   Capabilities: [80] MSI-X: Enable+ Count=1/1 <- MSI-X 向量数
```

把 `Region` 那一段的编号记下来 —— 这就是 G1.2.5 节那张表的实例。

### G1.10.2 用 setpci 直接读 BAR 寄存器

```bash
# BAR0 的原始值（低 4 位是属性位，高位是地址）
setpci -s 01:00.0 0x10.l
# 输出例如 0x00000000e0000000

# 掩掉低 4 位属性位，看纯地址
setpci -s 01:00.0 0x10.l | awk '{print $1 & 0xfffffff0}'

# 一次读完 BAR0..BAR5
for off in 0x10 0x14 0x18 0x1c 0x20 0x24; do
  printf "%s: " $off
  setpci -s 01:00.0 $off.l
done
```

**动手验证 64 位 BAR 的「高半截在下一个 BAR」：**
如果 BAR4（0x20）的低两位是 `01`（bit0=1 表示 I/O？不对）——
正确的判据是 bit2:1 == 0b10（`PCI_BASE_ADDRESS_MEM_TYPE_64` = 0x04）。

用上面的循环对比 BAR4 和 BAR5 的值，如果 BAR5 的高位是 BAR4 的高位加上偏移，
那就说明它们是一对 64 位 BAR。

### G1.10.3 看内核眼里的 BAR

```bash
# 每个 BAR 一个 resource 文件，内容是 "起始地址 长度"
for f in /sys/bus/pci/devices/0000:01:00.0/resource*; do
  echo -n "$f: "
  cat $f
done

# 和 lspci 的输出对照：长度应该一致
```

```bash
# lspci 的 [size=16G] 和 resource0 的第二个数字应该是同一个数
lspci -vvv -s 01:00.0 | grep "Region 0"
cat /sys/bus/pci/devices/0000:01:00.0/resource0
```

### G1.10.4 数一数 GPU 的中断向量

```bash
# 有几行就是驱动申请了几个向量
cat /proc/interrupts | grep -iE "drm|amdgpu|nouveau|radeon|i915"

# 展开看每一行：irq号 计数 设备名
cat /proc/interrupts | grep -iE "drm|amdgpu" | while read irq cnt rest; do
  echo "irq=$irq count=$cnt $rest"
done
```

**这一步是最有价值的验证。**
如果你用的是 Intel 核显（i915），你会看到多行；
如果你用的是 AMD 卡（amdgpu），通常只有一行 ——
印证了 G1.7.4 节讲的「这棵树里的 amdgpu 只申请一个向量」。

再看看中断有没有在涨（说明 GPU 真的在活动）：

```bash
watch -n 1 "cat /proc/interrupts | grep -i drm"
```

### G1.10.5 确认「BAR 是窗口不是显存」

这条命令能让你亲眼看到「同一个 BAR 地址背后是什么」：

```bash
# 看看 BAR0 的窗口有多大（这是窗口大小，不是显存大小）
cat /sys/bus/pci/devices/0000:01:00.0/resource0

# 看看真正的显存有多大
cat /sys/class/drm/card0/device/mem_info_vram_total 2>/dev/null || \
  cat /sys/kernel/debug/dri/0/amdgpu_gem_info | head -20
```

对一块 16GB 的显卡，你会看到 BAR0 的窗口可能是 16G，
而 `mem_info_vram_total` 也是 16G —— 但它们是两回事：
前者是**PCIe 窗口的大小**（设备声明「我这里有这么大一片空间」），
后者是**芯片上真实焊着的 DRAM 容量**。
在某些设备上窗口甚至比显存大（多出来的部分是保留的），
或者比显存小（只能看见一部分）。

### G1.10.6 追踪 MMIO 访问

内核有 MMIO tracepoint，可以看见驱动到底在读哪个寄存器：

```bash
# 需要 root 和 debugfs
mount -t debugfs none /sys/kernel/debug 2>/dev/null

# 打开 rwmmio 事件
echo 1 > /sys/kernel/tracing/events/rwmmio/rwmmio_read/enable
echo 1 > /sys/kernel/tracing/events/rwmmio/rwmmio_write/enable

# 抓 2 秒
timeout 2 cat /sys/kernel/tracing/trace > /tmp/mmio.txt

# 关掉
echo 0 > /sys/kernel/tracing/events/rwmmio/rwmmio_read/enable
echo 0 > /sys/kernel/tracing/events/rwmmio/rwmmio_write/enable

# 看看驱动访问了哪些地址
grep amdgpu /tmp/mmio.txt | head -40
```

这能让你直观地看到 G1.4.2 节说的「每次 `readl` 都有 tracepoint」，
以及 G1.5.3 节说的「寄存器访问就是 `rmmio + 段内偏移`」。

### G1.10.7 排除 runtime PM 造成的「假死」

```bash
# 当前电源状态
cat /sys/bus/pci/devices/0000:01:00.0/power_state

# 禁止自动挂起
echo on > /sys/bus/pci/devices/0000:01:00.0/power/control

# 再跑一遍上面的读写测试
```

如果禁止挂起之后「读寄存器全 1」的现象消失了，
那问题的根因就是 D3cold，不是驱动 bug。

### G1.10.8 制造一次复位

```bash
# PCI 层级复位（不是 GPU reset，会让设备从枚举重新开始）
echo 1 > /sys/bus/pci/devices/0000:01:00.0/reset

# 复位后确认设备回来了
dmesg | tail -30 | grep -i amdgpu
lspci -k -s 01:00.0
```

注意这个 `reset` 是 PCIe function 级的（类似 FLR），
和驱动内部的 GPU reset 是两回事。

### G1.10.9 把这一篇的结论在启动日志里对一遍

amdgpu 初始化时会打印寄存器窗口的基址和大小，
这两行正是 `drivers/gpu/drm/amd/amdgpu/amdgpu_device.c:amdgpu_device_init` 打出来的：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_device.c:3940-3943
	dev_info(adev->dev, "register mmio base: 0x%08X\n",
		 (uint32_t)adev->rmmio_base);
	dev_info(adev->dev, "register mmio size: %u\n",
		 (unsigned int)adev->rmmio_size);
```

所以：

```bash
dmesg | grep -i "register mmio"
```

输出大概是：

```text
amdgpu 0000:01:00.0: register mmio base: 0xfeb00000
amdgpu 0000:01:00.0: register mmio size: 2097152
```

**拿这个基址去和 `lspci -vvv` 的 Region 5 对一下**：
`0xfeb00000` 应该就是 Region 5 的起始地址。
这一步能当场验证「内核用的就是 BAR5，而不是别的 BAR」。

中断那两行同理：

```bash
dmesg | grep -iE "using MSI|irq initialized"
```

对应 `drivers/gpu/drm/amd/amdgpu/amdgpu_irq.c:amdgpu_irq_init` 的
`dev_dbg(adev->dev, "using MSI/MSI-X.\n");` 和
`amdgpu_irq_init` 的
`dev_dbg(adev->dev, "irq initialized.\n");`。

**如果「using MSI」那行没出现，说明 MSI 没使能成功，驱动退回了 INTx** ——
这在排查「中断延迟高」或者「中断号和其他设备冲突」时是个关键线索。

### G1.10.10 常见日志片段对照表

| 日志片段 | 来自 | 说明 |
| --- | --- | --- |
| `register mmio base/size` | `drivers/gpu/drm/amd/amdgpu/amdgpu_device.c:amdgpu_device_init` | 内核用的寄存器窗口在哪 |
| `using MSI/MSI-X.` | `drivers/gpu/drm/amd/amdgpu/amdgpu_irq.c:amdgpu_irq_init` | 中断走的是 MSI/MSI-X 还是 INTx |
| `irq initialized.` | 同上 | 中断装好了 |
| `Failed to alloc msi vectors` | 同上 | 向量申请失败，驱动会退回 probe 失败 |
| `BAR %d: can't reserve %pR` | `drivers/pci/pci.c:__pci_request_region` | BAR 占用失败，**通常说明另一个驱动抢了同一段资源** |
| `%s %pR: can't assign; no space` | `drivers/pci/setup-res.c:pci_assign_resource` | 地址分配失败（总线空间不够） |
| `%s %pR: failed to assign` | 同上 | 彻底分配不出来 |
| `register mmio base` 之后没有别的 | — | probe 在映射之后失败，去看紧跟着的 `dev_err` |
| `GPU reset` / `reset domain` 相关 | `amdgpu_reset.c` | GPU 被复位了，去找触发源（RAS / JOB / USER） |
| `page fault` / `MMIO` 相关 | `amdgpu_ras.c` | 硬件级错误，RAS 上报了 |

### G1.10.11 下次遇到问题，先看哪里

把这张表贴在手边：

| 问题 | 先看 |
| --- | --- |
| 「设备认不到」 | `lspci -nn` → 有没有这个 ID |
| 「设备认得到但没功能」 | `lspci -k` → 有没有内核驱动占着 |
| 「读到全 1」 | 是不是 D3cold（`power_state`） |
| 「卡死不动」 | `dmesg \| grep -iE "ras\|reset\|timeout"` → 谁触发的 reset |
| 「中断不涨」 | `/proc/interrupts` → 有几行、计数涨不涨 |
| 「显存不对」 | `mem_info_vram_total` 对 `resource0` 的长度 → 窗口 ≠ 容量 |
| 「BAR 地址和我想的不一样」 | `lspci -vvv` 的 Region 段 → 换个插槽就可能变，这是桥的限制 |

## G1.11 小结

这一篇从 PCIe 枚举讲到中断，把 GPU 驱动最底层的两件事讲完了。
回顾一下几个最容易记错的点：

1. **BAR 是窗口，不是显存。** BAR 里存的是「设备内部某段空间的系统物理地址基址」。
   窗口后面是寄存器、是显存、是门铃，BAR 自己不知道，只有驱动知道。
   BAR0 上的显存孔径是通往 VRAM 的窗口，VRAM 本身是芯片上的 DRAM。

2. **地址分配和资源占用是两件事。**
   `pci_assign_resource()`（`drivers/pci/setup-res.c:pci_assign_resource`）决定地址放哪；
   `pci_request_regions()`（`drivers/pci/pci.c:pci_request_regions`）声明所有权。

3. **`ioremap` 和 `pci_iomap` 不是替代关系。**
   前者是裸映射，后者知道 PCI 设备、能自动区分 IO/内存空间、
   会做 BAR 合法性检查、并通过 `pci_resource_*()` 和内核资源树对上账。

4. **MMIO 访问必须用 `readl`/`writel`。**
   它们带 barrier（`__io_br()` / `__io_ar()` / `__io_bw()` / `__io_aw()`）
   和字节序转换。裸指针访问在 x86 上可能看不出问题，换架构就炸。

5. **posted write 要求 barrier。**
   `wmb()` 保证「命令缓冲区写完了」先于「门铃写出去」；
   `rmb()` 保证「读到新指针后数据已就位」。

6. **一个 BAR 切给十几个 IP 块，靠的是「一次映射 + 段内偏移」。**
   `adev->rmmio` 是整块 BAR 的映射（`amdgpu_device.c:amdgpu_device_init`），
   `adev->reg_offset[hwip][inst][seg]` 是各段的偏移
   （`amdgpu_discovery.c:amdgpu_discovery_reg_base_init`，来自 IP-discovery 固件）。

7. **用户态 mmap 的 offset 是 DRM 分配的 VMA 偏移，不是物理地址也不是 BAR 地址。**
   `drm_gem_mmap()`（`drivers/gpu/drm/drm_gem.c:drm_gem_mmap`）→
   `drm_gem_object_lookup_at_offset()` 反查 BO →
   `ttm_bo_mmap_obj()`（`drivers/gpu/drm/ttm/ttm_bo_vm.c:ttm_bo_mmap_obj`）设上 `VM_PFNMAP`。

8. **这棵树里的 amdgpu 只申请一个 MSI-X 向量**（`amdgpu_irq.c:amdgpu_irq_init`）。
   队列级区分在 GPU 内部用 IH 环 + `client_id`/`src_id` 做软件解复用，
   粒度是「通道」而不是「队列」（`enum amdgpu_cp_irq`，`amdgpu.h:amdgpu_cp_irq`）。
   数 `/proc/interrupts` 里 GPU 的行数，就知道你机器上是哪种模型。

9. **GPU 挂死之后谁决定 reset。**
   RAS（AMD 的说法，对应 NVIDIA 闭源驱动里的 Xid）→ 设置 reset 来源 →
   `amdgpu_device_gpu_recover()` → `amdgpu_reset_perform_reset()`
   （`amdgpu_reset.c:amdgpu_reset_perform_reset`）按来源选策略 → 复位 → 恢复上下文。

下一篇开始，我们会把视角抬高一层：这些 BAR、这些中断向量、
这些显存窗口，在 DRM 这一层是怎么被组织成「一个能用的图形设备」的。

## G1.12 下一章

下一章是 **[G2 DRM 框架：从 `/dev/dri` 到一次 ioctl](G2-DRM框架-从dev-dri到一次ioctl.md)**。
先回 [学习路线](../../L1-getting-started/linux源码学习之路.md) 看全貌。

这一章讲的是**一块卡单独存在时**的样子：它自己的 BAR、自己的寄存器、自己的中断。
但用户态要用的不是「一张卡」，而是「一个设备」—— 你要能打开它、
在上面建上下文、给它发命令。这一章讲的 `DRM_IOCTL_AMDGPU_CS`
是整条 GPU 链路上最长的一条路，也是这条链路真正开始的地方。

读完下一章，你就知道内核里的「一块 GPU」是怎么变成用户态 `/dev/dri/card0` 的。
