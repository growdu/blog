---
description: "同一台 Linux 上 GPU 驱动为什么有多种形态：树内 DRM 开源路线（amdgpu / i915 / xe / nouveau）与树外专有模块（nvidia.ko）的对比，NVIDIA 开源化与 nova 新驱动，附排查顺序与动手清单。行号基于 v7.4 树。"
---

# G5 两条 GPU 驱动路线：amdgpu 与 NVIDIA 专有驱动

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 收尾篇：把视角从「一块卡怎么跑起来」拉到「同一个 Linux 上 GPU 驱动为什么有好几种形态」。先给树内 DRM 路线与树外专有模块的总表对比，再分别拆 NVIDIA（nouveau 的 nvkm/nvif 分层、树外 nvidia.ko 的形态与版本匹配、新进树的 nova / nova-core）、AMD（amdgpu 的 IP block 分层与 discovery 机制、radeon 与 amdgpu 的 SI/CIK 分水岭）、Intel（i915 与 xe 并存的原因与 force_probe 互斥）三条线，最后给「怎么选、怎么排」的排查顺序和一份动手清单。 | 2026-12-06 |

> 目标：把「这台机器上这块 GPU 现在到底是谁在管」这件事，从一个模糊的问题变成
> 一串可以照着敲的命令和可以照着读的源码。
> 读完你应该能回答：
> - 为什么 `lspci -k` 里同一个厂商会冒出好几种驱动名？amdgpu 和 radeon 的分水岭在哪一代卡？
> - NVIDIA 的开源内核模块（Open GPU Kernel Modules）和树里刚进的 `nova` 是什么关系？
> - 驱动升级把 GPU 弄挂了，我该按什么顺序查？Secure Boot 为什么是第一个要排除的？
>
> 本文所有行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`，
> `git describe` 为 `v7.4-rc3-149-g666539eecdf4`）。
>
> **本文有一条硬规矩**：凡是「不在内核源码树里」的事实（NVIDIA 专有驱动、
> CUDA/ROCm 发行版、Secure Boot 策略等），一律单独标成「树外事实」，
> 不写成源码引用；凡是能从树里核对的，一律给 `文件:行号`。
> 读者看到没行号的段落，就知道那是树外信息，需要自己去 NVIDIA 文档或发行版文档核对。

## G5.1 全景：一张卡从 PCI 枚举到「有人管它」

先把链路摆开。前面几篇讲过模块加载、设备模型、PCIe/BAR、DRM 框架、显存与页表、
命令提交与调度，这一篇要回答的是**分叉点在哪**。

第一张图是主干：从 PCI 枚举到「树内 DRM 驱动认领这个设备、注册出 `/dev/dri` 节点」。

```mermaid
flowchart TD
    A["PCI 枚举<br/>drivers/pci/pci-driver.c:1651 pci_uevent"] --> B["pci_match_device<br/>drivers/pci/pci-driver.c:190"]
    B --> C{"driver_override?<br/>include/linux/device.h:909"}
    C -->|"命中 override"| D["只绑指定的驱动"]
    C -->|"没有 override"| E["按 id_table 逐个匹配"]
    E --> F{"哪个 pci_driver 先来?"}
    F --> G["amdgpu<br/>drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:3196"]
    F --> H["radeon<br/>drivers/gpu/drm/radeon/radeon_drv.c:619"]
    F --> I["i915<br/>drivers/gpu/drm/i915/i915_pci.c:1030"]
    F --> J["xe<br/>drivers/gpu/drm/xe/xe_pci.c:1492"]
    F --> K["nouveau<br/>drivers/gpu/drm/nouveau/nouveau_drm.c:1483"]
    G --> M["drm_dev_register<br/>drivers/gpu/drm/drm_drv.c:1078"]
    H --> M
    I --> M
    J --> M
    K --> M
    M --> N["/dev/dri/cardN + renderDN<br/>drivers/gpu/drm/drm_sysfs.c:551"]
    M --> O["/sys/kernel/debug/dri/<uniq><br/>drivers/gpu/drm/drm_debugfs.c:401"]
```

第二张图是同一个分叉点上的另外三条出口：树外的 `nvidia.ko`、树内但不走 DRM 主设备号的
`DRM_ACCEL` 驱动、以及 amdgpu 里的 amdkfd。

```mermaid
flowchart TD
    F{"哪个 pci_driver 先来?"} --> L["nvidia.ko（树外）"]
    F --> Q["DRM_ACCEL 驱动<br/>drivers/accel/amdxdna/amdxdna_pci_drv.c:492"]
    G["amdgpu<br/>drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:3196"] --> T["amdkfd（同一个 .ko）<br/>drivers/gpu/drm/amd/amdkfd/kfd_chardev.c:56"]
    L --> P["/dev/nvidiactl / nvidia0 / nvidia-uvm<br/>（树外：走自己的 ioctl，不经 DRM）"]
    Q --> R["/dev/accel/accelN<br/>drivers/gpu/drm/drm_sysfs.c:564"]
    Q --> S["/sys/kernel/debug/accel/<uniq><br/>drivers/gpu/drm/drm_debugfs.c:302"]
    T --> U["/dev/kfd<br/>drivers/gpu/drm/amd/amdkfd/kfd_chardev.c:154"]
```

这两张图里有五个关键点，后面每一节都会回到它：

1. **分叉发生在 `pci_match_device`（`drivers/pci/pci-driver.c:pci_match_device`）**，也就是「哪个
   `pci_driver` 先认领这个设备」。内核不区分「开源」和「闭源」——它只区分
   `pci_driver` 结构体，谁的 `id_table` 匹配、且 `driver_override` 没否决，谁就上。
2. **树外模块走的是同一个入口**。`nvidia.ko` 也是注册成 `pci_driver`，也要过
   `module_sig_check` 和 vermagic 校验（`kernel/module/main.c:module_sig_check`、`kernel/module/main.c:check_modinfo`）。
   「闭源」不等于「不受内核管」。
3. **两条路线的用户态出口完全不同**。树内 DRM 驱动产出 `/dev/dri/cardN` 和
   `renderDN`（`drivers/gpu/drm/drm_sysfs.c:drm_sysfs_minor_alloc`）；树外的 nvidia.ko 自己发
   `/dev/nvidia*`，自己的 ioctl 协议，跟 DRM 框架没有半点关系。
4. **树内还有第三种出口**：`/dev/accel/accelN`（12.2.1）。加速器驱动复用 DRM
   基础设施，但走自己的 major 号（261）和自己的节点名——**因为它不是显卡**。
   同一个 `drm_dev_register` 流程，因为 `DRIVER_COMPUTE_ACCEL` 标志而分道扬镳。
5. **树内的路线不止一条**。AMD 的计算栈（`/dev/kfd`，12.6.8）走的也是树内代码，
   只是它**不走 DRM**，自己发字符设备。**「树内 vs 树外」是二分法，
   真正决定形态的是「这个设备要不要 modeset、要不要走标准 DRM ioctl」。**

## G5.2 总表：两条路线摆在一起看

| 维度 | 树内 DRM 开源路线 | 树外专有模块（NVIDIA `nvidia.ko`） |
| --- | --- | --- |
| 内核接口 | DRM 框架：`drm_dev_register`（`drivers/gpu/drm/drm_drv.c:drm_dev_register`）、`drm_driver` ops（`include/drm/drm_drv.h:drm_driver`）、render 节点、syncobj、scheduler | **不走 DRM**。自己注册 `pci_driver`，自己实现 ioctl、内存映射、同步原语 |
| 用户态接口 | `/dev/dri/cardN`、`/dev/dri/renderDN`（`drivers/gpu/drm/drm_sysfs.c:drm_sysfs_minor_alloc`）、`/sys/class/drm/`、`/sys/kernel/debug/dri/<uniq>/`（`drivers/gpu/drm/drm_debugfs.c:drm_debugfs_dev_init`） | `/dev/nvidiactl`、`/dev/nvidia0`、`/dev/nvidia-uvm`（**树外事实**）；`/proc/driver/nvidia/version`（**树外事实**） |
| 固件依赖 | 每家自己那套：AMD 的 `amdgpu/*_ip_discovery.bin`（`drivers/gpu/drm/amd/amdgpu/amdgpu_discovery.c:MODULE_FIRMWARE`）、Intel 的 GuC/HuC（`drivers/gpu/drm/xe/xe_uc_fw.c:XE_GUC_FIRMWARE_DEFS`）、NVIDIA 的 GSP RM | NVIDIA 专有固件（GSP 等），随闭源驱动分发（**树外事实**） |
| 调试手段 | debugfs（`drm_debugfs_create_files`，`drivers/gpu/drm/drm_debugfs.c:drm_debugfs_create_files`）、sysfs 属性、DRM 打印分类（`drm_print.c`） | 厂商自己的工具链（**树外事实**）；树内能看到的只有内核侧日志与 `dmesg` |
| 许可 | GPL / GPL v2 / "GPL and additional rights"（如 `drivers/gpu/drm/nouveau/nouveau_drm.c:MODULE_DESCRIPTION`、`drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:MODULE_DESCRIPTION`） | NVIDIA 专有许可（**树外事实**）；但注意 `nvidia.ko` 本身是 **GPL 许可的**——它以「GPL + 专有例外」的形式发布，才能用 GPL-only 的内核符号 |
| 版本耦合 | 与内核版本耦合弱（同一套源码编出不同发行版的 ko） | **极强**：内核模块、用户态 libcuda、`nvidia-smi` 三者版本必须严格一致（**树外事实**） |

关于最后一行「许可」那一格，有个容易搞混的点：模块加载时内核会检查
`MODULE_LICENSE` 字符串，不是 `"GPL"` 之类的许可，内核会被打上
`TAINT_PROPRIETARY_MODULE` 污点，并拒绝那些**只导出给 GPL 模块**的符号。
这个检查在 `kernel/module/main.c:module_augment_kernel_taints` 附近：

```c
// kernel/module/main.c:2651-2652
	if (!prev_taint && test_taint(TAINT_PROPRIETARY_MODULE))
		pr_warn("%s: module license taints kernel.\n", mod->name);
```

树外的 nvidia.ko 之所以能被加载，正是因为它声明了 `"GPL and additional rights"`
这类许可串——这跟 AMD 的 amdgpu 用的字符串**一模一样**：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:3264-3264
MODULE_LICENSE("GPL and additional rights");
```

对比 nouveau：

```c
// drivers/gpu/drm/nouveau/nouveau_drm.c:1590-1590
MODULE_LICENSE("GPL and additional rights");
```

> **要点**：`MODULE_LICENSE` 字符串是**模块作者对使用者的单方面声明**，不是内核
> 验证代码许可证的手段。内核信任这个字符串。这是 GPL 兼容性的一个「约定俗成」，
> 也是为什么树外闭源驱动愿意声明 GPL —— 不声明就用不了内核的 GPL-only 符号。
> 这个坑在专有驱动上非常常见：厂商想把驱动改成非 GPL 许可，结果发现整个驱动
> 编译不过。

### G5.2.1 第三条路：`drivers/accel/` 与 DRM_ACCEL 框架

上面那张表把世界分成「树内 DRM」和「树外专有」两栏。但树里其实还藏着
**第三种形态**，它既不是显示卡驱动，也不是树外模块，而是**计算加速器驱动**。

驱动的形态对硬件有要求：**NPU、AI 加速卡这类设备没有显示输出，也不需要
framebuffer，但它们要管理自己的显存、自己的命令队列、自己的同步**。硬塞进
DRM 的显示框架不合适，但重写一整套 ioctl 体系又太浪费——GEM、syncobj、
scheduler 这些基础设施完全可以复用。

内核给的答案是：**复用 DRM，但换一个 major 号和一套设备节点名**。

框架本体在 `drivers/accel/drm_accel.c`，Kconfig 说得很直白
（`drivers/accel/Kconfig:DRM_ACCEL`）：

```c
// drivers/accel/Kconfig:11-25
menuconfig DRM_ACCEL
	bool "Compute Acceleration Framework"
	help
	  Framework for device drivers of compute acceleration devices, such
	  as, but not limited to, Machine-Learning and Deep-Learning
	  acceleration devices.
	  If you say Y here, you need to select the module that's right for
	  your acceleration device from the list below.
	  This framework is integrated with the DRM subsystem as compute
	  accelerators and GPUs share a lot in common and can use almost the
	  same infrastructure code.
	  Having said that, acceleration devices will have a different
	  major number than GPUs, and will be exposed to user-space using
	  different device files, called accel/accel* (in /dev, sysfs
	  and debugfs).
```

「accel/accel*」这个命名不是随便定的，它由 `accel_devnode` 生成
（`drivers/accel/drm_accel.c:device`）：

```c
// drivers/accel/drm_accel.c:27-35
static char *accel_devnode(const struct device *dev, umode_t *mode)
{
	return kasprintf(GFP_KERNEL, "accel/%s", dev_name(dev));
}

static const struct class accel_class = {
	.name = "accel",
	.devnode = accel_devnode,
};
```

所以你会看到 `/dev/accel/accel0` 这种节点，而不是 `/dev/dri/renderD128`。
major 号是**写死的 261**（`include/drm/drm_accel.h:ACCEL_MAJOR`）：

```c
// include/drm/drm_accel.h:13-14
#define ACCEL_MAJOR		261
#define ACCEL_MAX_MINORS	256
```

**为什么 major 号要跟 DRM 分开？** 因为设备的语义不同。DRM 的
`cardN` 是显示设备（用户态要用 X11/Wayland 去 modeset），`renderD*` 是
渲染节点。加速器设备**没有 primary 节点**——它压根不参与显示。

DRM 内核侧对此有明确的互斥检查（`drivers/gpu/drm/drm_drv.c:drm_dev_init`）：

```c
// drivers/gpu/drm/drm_drv.c:745-750
	if (drm_core_check_feature(dev, DRIVER_COMPUTE_ACCEL) &&
				(drm_core_check_feature(dev, DRIVER_RENDER) ||
				drm_core_check_feature(dev, DRIVER_MODESET))) {
		DRM_ERROR("DRM driver can't be both a compute acceleration and graphics driver\n");
		return -EINVAL;
	}
```

**一个驱动不能既是加速器又是图形驱动。** 这条检查看着啰嗦，但它挡住的是
一类很难查的问题：驱动作者顺手把 `DRIVER_RENDER` 也加上，用户态于是
在 `/dev/dri/` 下找不到设备（因为加速器只注册 accel minor），却以为
「设备没绑上驱动」。

设备节点的分配在 `drivers/gpu/drm/drm_sysfs.c:drm_sysfs_minor_alloc`：

```c
// drivers/gpu/drm/drm_sysfs.c:563-570
	if (minor->type == DRM_MINOR_ACCEL) {
		minor_str = "accel%d";
		accel_set_device_instance_params(kdev, minor->index);
	} else {
		if (minor->type == DRM_MINOR_RENDER)
			minor_str = "renderD%d";
		else
			minor_str = "card%d";
```

同一段代码里三个分支，就是三种设备节点形态。debugfs 也跟着分家
（`drivers/gpu/drm/drm_debugfs.c:drm_debugfs_init_root`）：

```c
// drivers/gpu/drm/drm_debugfs.c:298-304
void drm_debugfs_init_root(void)
{
	drm_debugfs_root = debugfs_create_dir("dri", NULL);
#if IS_ENABLED(CONFIG_DRM_ACCEL)
	accel_debugfs_root = debugfs_create_dir("accel", NULL);
#endif
}
```

所以你会同时看到 `/sys/kernel/debug/dri/` 和 `/sys/kernel/debug/accel/`
两个根目录。G5.9.6 节的动手命令要分开查这两个。

树里现在有六个加速器驱动（`drivers/accel/Kconfig`）：

| 目录 | 设备 | Kconfig | 模块名 |
| --- | --- | --- | --- |
| `drivers/accel/amdxdna/` | AMD AI Engine（NPU，Ryzen AI 300 系列） | `drivers/accel/amdxdna/Kconfig:DRM_ACCEL_AMDXDNA` | `amdxdna` |
| `drivers/accel/ivpu/` | Intel NPU（Meteor Lake 及以后） | `drivers/accel/ivpu/Kconfig:DRM_ACCEL_IVPU` | `intel_vpu` |
| `drivers/accel/habanalabs/` | Habana Gaudi | `drivers/accel/habanalabs/Kconfig` | `habanalabs` |
| `drivers/accel/ethosu/` | ARM Ethos-U NPU | `drivers/accel/ethosu/Kconfig` | `ethosu` |
| `drivers/accel/qaic/` | Qualcomm AI Hub | `drivers/accel/qaic/Kconfig` | `qaic` |
| `drivers/accel/rocket/` | 树内第三方加速器示例 | `drivers/accel/rocket/Kconfig` | `rocket` |

驱动自己声明「我是加速器」的标志就是 `DRIVER_COMPUTE_ACCEL`
（`drivers/accel/ivpu/ivpu_drv.c:driver`）：

```c
// drivers/accel/ivpu/ivpu_drv.c:634-634
	.driver_features = DRIVER_GEM | DRIVER_COMPUTE_ACCEL,
```

**这一节的现实意义**：如果你在机器上看到 `/dev/accel/accel0` 而不是
`/dev/dri/renderD128`，那不是「没装驱动」，而是**这块设备根本不是显卡**。
它大概率是一颗 NPU 或者一块 AI 加速卡。12.9 的排查流程要把它当成
独立一类来看。

## G5.3 NVIDIA 专有驱动的形态（树外事实）

> **本节全部是树外事实**，依据是运行时可见的接口与公开文档，**不在内核源码树里**。
> 能从树里交叉验证的部分（模块加载的签名与 vermagic 检查、PCI 绑定的分叉点）
> 已经在 12.1、12.2 里用行号标了出来，这里不再重复。

NVIDIA 的专有驱动不是「一个 ko」，而是一组 ko 加一组用户态库，典型形态是：

| 组件 | 作用 |
| --- | --- |
| `nvidia.ko` | 核心内核模块：接管 PCI 设备、管理 VRAM 分配、提交命令 |
| `nvidia-modeset.ko` | 显示模式设置（接 KMS-like 的输出管理） |
| `nvidia_uvm.ko` | Unified Virtual Memory：CUDA 的 GPU 页表与按页迁移 |
| `nvidia-drm.ko` | 可选：让专有驱动**同时**提供 DRM 设备节点，让桌面合成器能走 DRM |
| libcuda / libnvidia-*.so | 用户态库：CUDA 运行时、OpenGL/Vulkan ICD |

加载之后你会看到这些设备节点（**树外事实**）：

| 节点 | 谁用 |
| --- | --- |
| `/dev/nvidiactl` | 控制通道：查询设备信息、加载固件、开关电源状态 |
| `/dev/nvidia0`、`/dev/nvidia1`… | 每个 GPU 一个，做实际的渲染/计算提交 |
| `/dev/nvidia-uvm` | UVM 的控制节点（`nvidia_uvm.ko` 提供） |
| `/dev/nvidia-caps` | 权限/能力管理（较新的驱动才有） |

**这四个 ko 的分工不是随便切的**，切分点就是「要不要走内核通用框架」：

- `nvidia.ko` + `nvidia_uvm.ko` + `nvidia-modeset.ko` 这三个是**必须**的，
  它们负责 PCI 接管、显存、提交、UVM、输出。
- `nvidia-drm.ko` 是**可选**的，而且它的存在本身就是一个历史包袱的产物——
  它是为了让 X11/Wayland 合成器能通过标准 DRM 协议接管输出，
  而不得不让专有驱动**再注册一个 DRM 设备**。

换句话说：**专有驱动为了融入 Linux 的图形栈，被迫在 DRM 框架里插一脚**。
这带来一个直接后果——**装 `nvidia-drm` 之后，`/dev/dri/card0` 会出现**。

于是「这台机器上到底是树内还是树外？」这个问题，
光看 `ls /dev/dri/` 是答不准的。**得看 `lspci -k` 里 "Kernel driver in use"
到底是 `nvidia` 还是 `nouveau`**（12.9.1）。

> **实践含义**：看到 `/dev/dri/card0` **不等于**在用树内 DRM 驱动。
> 专有驱动 + `nvidia-drm` 组件同样会产出这个节点。
> 判断依据只有一个：`/sys/bus/pci/devices/<addr>/driver` 软链接指向谁。

### 版本必须严格匹配：为什么

这是树外事实里最需要记住的一条：**内核模块、用户态库、驱动工具三者的版本号必须完全一致**。
`nvidia-smi` 报「CUDA version 12.4」的时候，那个 12.4 不是内核版本，而是
**用户态驱动的版本**；内核侧跑的是另一个号。

从树里能验证的一半是「内核会卡版本」。模块加载时内核比对 `.modinfo` 段的
`vermagic`：

```c
// kernel/module/main.c:2669-2673
	} else if (!same_magic(modmagic, vermagic, info->index.vers)) {
		pr_err("%s: version magic '%s' should be '%s'\n",
		       info->name, modmagic, vermagic);
		return -ENOEXEC;
	}
```

`vermagic` 是在编译期由 `scripts/module-common.c:INCLUDE_VERMAGIC` 写进去的：

```c
// scripts/module-common.c:21
MODULE_INFO(vermagic, VERMAGIC_STRING);
```

而 `VERMAGIC_STRING` 的组成在 `include/linux/vermagic.h:VERMAGIC_STRING`：

```c
// include/linux/vermagic.h:41-46
#define VERMAGIC_STRING 						\
	UTS_RELEASE " "							\
	MODULE_VERMAGIC_SMP MODULE_VERMAGIC_PREEMPT 			\
	MODULE_VERMAGIC_MODULE_UNLOAD MODULE_VERMAGIC_MODVERSIONS	\
	MODULE_ARCH_VERMAGIC						\
	MODULE_RANDSTRUCT
```

于是 `modinfo nvidia` 里那串 vermagic 是这样拼出来的：

```
7.4.0-rc3 SMP preempt mod_unload modversions <arch> <randstruct>
```

对上内核就装得上，对不上直接 `-ENOEXEC`。**注意 `modversions` 这一段**——
它对应 `CONFIG_MODVERSIONS`，意味着模块里每个用到的内核符号都带一个 CRC，
内核会逐个校验（`kernel/module/main.c:check_version`）。
树外专有驱动必须针对你的内核 ABI 单独编译，不能「一份 ko 走天下」。

而「内核模块 ↔ 用户态库」那一层的版本一致性，**是树外的**，靠的是闭源驱动自己
在 ioctl 里握手：用户态库把它的版本号传给内核模块，内核模块对不上就拒绝服务。
树里完全看不到这段代码——`nvidia.ko` 不在树里。

### 怎么查这两个版本

```bash
# 内核侧（树外接口，但由 nvidia.ko 提供）
cat /proc/driver/nvidia/version

# 模块侧：看 vermagic 是否对得上当前内核
modinfo nvidia | grep -E 'vermagic|version'
```

`modinfo` 的 `vermagic` 与 `uname -r` 对不上，就是「模块是给别的内核编的」。

### 为什么专有驱动不走 DRM

这是**历史原因加功能原因**的叠加，属于树外事实，但可以从树里看出后果：

1. **时间线**：NVIDIA 的专有驱动早于 DRM 框架成熟期。DRM 的 KMS 部分
   （`drm_modeset_register_all`，`drivers/gpu/drm/drm_drv.c:drm_modeset_register_all`）是后来才成型的，
   而专有驱动早就在生产环境跑了。
2. **功能面**：专有驱动要覆盖的东西远超 DRM 的抽象——GSP 固件 RPC、UVM 的
   GPU 页表管理、NVLink、集群通信、vGPU/MIG 虚拟化。这些在 DRM 里没有对应位置。
3. **结果**：专有驱动自己实现了一整套。用户拿到的不是 `/dev/dri/card0`，
   而是 `/dev/nvidia0`；桌面环境要支持它，得靠 `nvidia-drm` 这个可选组件
   **额外**再注册一个 DRM 设备（**树外事实**）。

树里能看到的只有「DRM 框架本身不排斥非 DRM 设备」这件事：
`drm_dev_register` 在注册 minor 节点时，会按 `DRIVER_COMPUTE_ACCEL` 标志
决定 debugfs 挂在 `dri/` 还是 `accel/` 下：

```c
// drivers/gpu/drm/drm_drv.c:1091-1094
	if (drm_core_check_feature(dev, DRIVER_COMPUTE_ACCEL))
		accel_debugfs_register(dev);
	else
		drm_debugfs_dev_register(dev);
```

### 和 nouveau 冲突怎么办

同一台机器上如果 `nouveau.ko` 和 `nvidia.ko` 都想认领那块卡，内核只会让一个
`pci_driver` 绑上去。这是**树外事实 + 树内机制**的组合：

- **树内机制**：`device_match_driver_override`（`include/linux/device.h:device_match_driver_override`）提供
  `driver_override` 机制，让你可以强制指定某个设备绑到某个驱动：

```c
// include/linux/device.h:909-916
static inline int device_match_driver_override(struct device *dev,
					       const struct device_driver *drv)
{
	guard(spinlock)(&dev->driver_override.lock);
	if (dev->driver_override.name)
		return !strcmp(dev->driver_override.name, drv->name);
	return -1;
}
```

  `pci_match_device` 在匹配前先问它（`drivers/pci/pci-driver.c:pci_match_device`）：

```c
// drivers/pci/pci-driver.c:198-201
	/* When driver_override is set, only bind to the matching driver */
	ret = device_match_driver_override(&dev->dev, &drv->driver);
	if (ret == 0)
		return NULL;
```

  写 `driver_override` 的接口是 sysfs 上的 `driver_override` 属性
  （**树外事实**：具体路径 `/sys/bus/pci/devices/0000:01:00.0/driver_override`，
  这个路径名由 `drivers/base/driver.c` 的通用实现提供）。

- **树外事实**：实际产品上 NVIDIA 的做法是**别让 nouveau 加载**——发行版把
  nouveau 打进 `blacklist`，或者在 initramfs 里 `modprobe -r nouveau`。
  另外 `nvidia-drm` 组件与 `nouveau` 也互斥：它们不能同时驱动同一个 DRM 设备。

- **树外事实**：`nouveau` 自己也提供开关——内核命令行 `nouveau.modeset=0` /
  `nouveau.config=NvGsp` 之类（树内能看到参数定义：`drivers/gpu/drm/nouveau/nouveau_drm.c:DECLARE_DYNDBG_CLASSMAP`），
  以及 `nouveau.config` 里的 `NvGspRm` 选项（`drivers/gpu/drm/nouveau/nvkm/subdev/gsp/tu102.c:tu102_gsp_load_rm`）。

## G5.4 NVIDIA 的开源化：从 GSP 到树里的 nova

这一节是本文里**信息量最大**的部分，因为「NVIDIA 开源化」这件事在这棵树上
已经不只是树外的宣传口号了——**树里已经有代码了**。

### G5.4.1 新旧两层开源

先厘清三个容易混的名词：

| 名字 | 在哪 | 覆盖哪些卡 | 状态 |
| --- | --- | --- | --- |
| nouveau | **树内** `drivers/gpu/drm/nouveau/` | NV04（Riva）到 Blackwell | 老牌逆向驱动，功能一直在追 |
| Open GPU Kernel Modules（OGM / OpenRM） | **树外**（GitHub `NVIDIA/open-gpu-kernel-modules`） | Turing 及以后 | NVIDIA 自己发布的开源内核模块，基于 GSP 固件 |
| nova / nova-core | **树内** `drivers/gpu/nova-core/`、`drivers/gpu/drm/nova/` | GSP 架构卡 | 新写的 Rust 驱动，目标是取代 nouveau |

而且树内的 nouveau **已经接了 GSP**——这正是 OGM 路线能在树内落地的技术前提。

看 `drivers/gpu/drm/nouveau/nvkm/subdev/gsp/` 目录，里面按 GSP RM 的固件版本
分了目录：

```
drivers/gpu/drm/nouveau/nvkm/subdev/gsp/rm/r535/   ← RM 535 时代的 RPC 实现
drivers/gpu/drm/nouveau/nvkm/subdev/gsp/rm/r570/   ← RM 570 时代
```

每个 RM 版本目录下有 `rm.c`、`gr.c`、`ce.c`、`fifo.c`、`disp.c`、`vmm.c` 等，
对应 GSP 资源管理器的各个命令集。而 `r535/rpc.c` 的文件头注释直接指向了
NVIDIA 的开源仓库：

```c
// drivers/gpu/drm/nouveau/nvkm/subdev/gsp/rm/r535/rpc.c:32-32
 * https://github.com/NVIDIA/open-gpu-kernel-modules/blob/535/src/nvidia/inc/kernel/gpu/gsp/message_queue_priv.h
```

树内还直接**摘抄**了 OGM 的 RM 头文件：

```c
// drivers/gpu/drm/nouveau/nvkm/subdev/gsp/rm/r535/nvrm/ce.h:9-9
/* Excerpt of RM headers from https://github.com/NVIDIA/open-gpu-kernel-modules/tree/535.113.01 */
```

**这就是树内可验证的证据**：nouveau 的 GSP 路径是照着 NVIDIA 自己的开源实现写的。
换句话说，OGM 不只是「树外的一个发行版」，它的协议定义已经被树内驱动采纳。

### G5.4.2 nova：树内的 Rust 新驱动

这棵树里多了一个全新的东西：`drivers/gpu/nova-core/`（90 个文件）和
`drivers/gpu/drm/nova/`（6 个文件）。这是 NVIDIA 主导、用 Rust 写的
GSP 架构驱动。

树里的文档把定位说得很清楚（`Documentation/gpu/nova/index.rst:nova`）：

> The nova driver project consists out of two separate drivers nova-core and
> nova-drm and intends to supersede the nouveau driver for NVIDIA GPUs based on
> the GPU System Processor (GSP).

拆开看这两个模块的分工：

| 模块 | Kconfig | 作用 |
| --- | --- | --- |
| `nova-core` | `drivers/gpu/nova-core/Kconfig:NOVA_CORE` | **一级驱动**：抽象 GPU 的硬件与固件接口（BAR、Falcon、GSP、MM、IRQ），供二级驱动复用 |
| `nova-drm` | `drivers/gpu/drm/nova/Kconfig:DRM_NOVA` | **二级驱动**：把 nova-core 接到 DRM 框架上 |

Kconfig 里两个都明确标了「还在开发中」：

```
config NOVA_CORE
	tristate "Nova Core GPU driver"
	...
	  This driver is work in progress and may not be functional.
```

（`drivers/gpu/nova-core/Kconfig:NOVA_CORE`）

`nova-core` 的模块元数据在 `drivers/gpu/nova-core/nova_core.rs:Some`：

```rust
// drivers/gpu/nova-core/nova_core.rs:73-80
module! {
    type: NovaCoreModule,
    name: "nova-core",
    authors: ["Danilo Krummrich"],
    description: "Nova Core GPU driver",
    license: "GPL v2",
    firmware: [],
}
```

`nova-drm` 那边用了 Rust 的 `module_auxiliary_driver!` 宏：

```rust
// drivers/gpu/drm/nova/nova.rs:11-17
kernel::module_auxiliary_driver! {
    type: NovaDriver,
    name: "nova-drm",
    authors: ["Danilo Krummrich"],
    description: "Nova GPU driver",
    license: "GPL v2",
}
```

这里有个值得学的设计：**auxiliary bus**。`nova-core` 自己是那个**直接绑定 PCI
设备**的一级驱动（`drivers/gpu/nova-core/driver.rs:from_class_and_vendor` 的 `impl pci::Driver for
NovaCoreDriver`，配套的 `pci_device_table!` 只认 NVIDIA 的

VGA / 3D class）。它 probe 完之后通过 auxiliary bus 注册一个「从设备」，
`nova-drm` 作为二级驱动挂到那个从设备上。树里的文档解释了
为什么要这么设计（`Documentation/gpu/nova/index.rst:Processor`）：

> nova-core, as the 1st level driver, provides an abstraction around the GPUs
> hard- and firmware interfaces providing a common base for 2nd level drivers,
> such as the vGPU manager VFIO driver and the nova-drm driver.

即：**PCI 设备只有 nova-core 认领**，它负责 BAR、Falcon、GSP、MM、IRQ 这些
「GPU 本身」的事情，然后通过 auxiliary bus 暴露一组 API
（`NovaCoreApi`，`drivers/gpu/nova-core/api.rs:NovaCoreApi`）；

二级驱动通过 auxiliary bus 拿到这个 API，不直接碰硬件。将来 vGPU 的
VFIO 驱动也能复用它——这就是分层的现实收益。

这个两级结构的代码证据在 `drivers/gpu/nova-core/driver.rs:pub`：

```rust
// drivers/gpu/nova-core/driver.rs:34-36
pub(crate) struct NovaCore<'bound> {
	#[allow(clippy::type_complexity)]
	_reg: auxiliary::Registration<'bound, ForLt!(NovaCoreApi<'_>)>,
```

以及 `drivers/gpu/drm/nova/driver.rs:NovaDriver` 里二级驱动怎么拿 API：

```rust
// drivers/gpu/drm/nova/driver.rs:63-68
impl auxiliary::Driver for NovaDriver {
    type IdInfo = ();
    type Data<'bound> = Nova<'bound>;
    const ID_TABLE: auxiliary::IdTable<Self::IdInfo> = &AUX_TABLE;

    fn probe<'bound>(
```

### G5.4.3 nova-core 里的 GSP 中断模型

`Documentation/gpu/nova/core/interrupts.rst` 是一份相当硬的文档，它描述了
Turing 及以后芯片上 GPU 的中断控制器。注意它把 NVIDIA 的开源实现当作
**对标对象**反复引用：

> Register names are the names from the GPU hardware reference headers. The
> pre-Hopper headers call the controller ``NV_CTRL`` and the Hopper-plus headers
> call it ``NV_GIN``. … OpenRM, NVIDIA's open-source GPU kernel driver, is cited
> wherever nova-core follows it.

（`Documentation/gpu/nova/core/interrupts.rst:GPU`）

它定义的三级结构（`Documentation/gpu/nova/core/interrupts.rst:Terminology`）：

| 层级 | 是什么 | 硬件对应 |
| --- | --- | --- |
| leaf | 一个 `LEAF` 寄存器，32 位，每一位是一个中断源的 pending 位 | Turing/Ampere/Ada 有 8 个 leaf，Hopper/Blackwell 有 16 个 |
| subtree | 连续两个 leaf，用 `TOP` 的一个位概括 | **MSI-X 下是投递单位**：一个 subtree 的所有中断走同一个 MSI-X entry |
| tree | 一个 `TOP` 寄存器加它下面的 leaf | 每个 PCIe function 一棵树 |

具体数字也在文档里（`Documentation/gpu/nova/core/interrupts.rst:Terminology`）：
CPU doorbell 是 vector 129，GSP event 是 vector 155。

这套寄存器在树里对应 `drivers/gpu/nova-core/irq/` 目录：
`interrupt_tree.rs`（leaf/subtree/tree 的操作）、`gsp.rs`（GSP 事件路径）、
`regs.rs`（寄存器定义）、`hal.rs`。

### G5.4.4 GSP RPC 到底长什么样

12.4.1 说了树内 nouveau 抄了 OGM 的头文件，但没说**抄的是什么协议**。
这一节把协议结构摊开——这是理解「GSP 架构到底改变了什么」的关键。

**GSP 是什么？** 一颗跑在 GPU 内部的**微控制器**。在 GSP 架构之前，
GPU 的资源分配、内存管理、调度这些「系统级」的活儿都由驱动在 CPU 上做；
GSP 架构之后，这些活儿被搬进了 GPU 内部那颗 GSP 固件里，
**驱动变成一个「发 RPC 的客户端」**。

RPC 走两条消息队列（`drivers/gpu/drm/nouveau/nvkm/subdev/gsp/rm/r535/rpc.c:GSP_MSG_MAX_SIZE`）：

> The GSP command queue and status queue are message queues for the
> communication between software and GSP. The software submits the GSP
> RPC via the GSP command queue, GSP writes the status of the submitted
> RPC in the status queue.

一条消息的元素结构是**三段式**（`drivers/gpu/drm/nouveau/nvkm/subdev/gsp/rm/r535/rpc.c:r535_gsp_msg`）：

| 段 | 是什么 | 干什么 |
| --- | --- | --- |
| message element header（`r535_gsp_msg`） | 队列元数据 | 「这条消息多长、在队列里的位置」 |
| RPC message header（`nvfw_gsp_rpc`） | RPC 元数据 | **RPC 函数号** |
| payload | 具体参数 | 某个 RPC 函数的参数 |

画出来是这样（`drivers/gpu/drm/nouveau/nvkm/subdev/gsp/rm/r535/rpc.c:nvfw_gsp_rpc`）：

```
    +------------------------+
    | Message Element Header |
    |    (r535_gsp_msg)      |
    +------------------------+
    |    GSP RPC Header      |
    |    (nvfw_gsp_rpc)      |
    +------------------------+
    |       Payload          |
    |    header(optional)    |
    |        params          |
    +------------------------+
```

**「RPC 函数号」这个设计是关键。** 在 GSP 之前，驱动和 GPU 之间的交互
是「写某个 MMIO 寄存器、轮询某个状态位」——**每个硬件版本都可能不一样**，
驱动要为每代芯片重写一遍。GSP 把它统一成了**编号的 RPC**：
函数号 + 参数块 + 返回值。**只要 GSP 固件版本对得上，同一套 RPC 就能用。**

这解释了为什么树内 nouveau 要按 RM 版本分目录（`rm/r535/`、`rm/r570/`）——
**RM 版本变了，函数号和参数布局就可能变**。

消息大小上限是 16 页（`drivers/gpu/drm/nouveau/nvkm/subdev/gsp/rm/r535/rpc.c:GSP_MSG_MAX_SIZE`）：

```c
// drivers/gpu/drm/nouveau/nvkm/subdev/gsp/rm/r535/rpc.c:26-27
#define GSP_MSG_MIN_SIZE GSP_PAGE_SIZE
#define GSP_MSG_MAX_SIZE (GSP_MSG_MIN_SIZE * 16)
```

超了怎么办？**拆分成多个元素**（`drivers/gpu/drm/nouveau/nvkm/subdev/gsp/rm/r535/rpc.c:NV_VGPU_MSG_FUNCTION_CONTINUATION_RECORD`）：

> In the bunch of the split elements, the first element has the expected
> function number, while the rest of the elements are sent with the
> function number NV_VGPU_MSG_FUNCTION_CONTINUATION_RECORD.

第一个元素带真正的函数号，后面的都带一个「续传」函数号。**接收方靠这个
把碎片拼回去。**

这套 RPC 在树里被抽象成一张**函数指针表**（`drivers/gpu/drm/nouveau/nvkm/subdev/gsp/rm/rm.h:nvkm_rm_api`）：

```c
// drivers/gpu/drm/nouveau/nvkm/subdev/gsp/rm/rm.h:34-51
struct nvkm_rm_api {
	const struct nvkm_rm_api_gsp {
		void (*set_rmargs)(struct nvkm_gsp *, bool resume);
		int (*set_system_info)(struct nvkm_gsp *);
		int (*get_static_info)(struct nvkm_gsp *);
		bool (*xlat_mc_engine_idx)(u32 mc_engine_idx, enum nvkm_subdev_type *, int *inst);
		void (*drop_send_user_shared_data)(struct nvkm_gsp *);
		void (*drop_post_nocat_record)(struct nvkm_gsp *);
		u32 (*sr_data_size)(struct nvkm_gsp *);
		int (*gcx_ready)(struct nvkm_gsp *gsp);
	} *gsp;

	const struct nvkm_rm_api_rpc {
		void *(*get)(struct nvkm_gsp *, u32 fn, u32 argc);
		void *(*push)(struct nvkm_gsp *gsp, void *argv,
			      enum nvkm_gsp_rpc_reply_policy policy, u32 repc);
		void (*done)(struct nvkm_gsp *gsp, void *repv);
	} *rpc;
```

注意 `rpc` 那三个函数：**`get`（准备参数）、`push`（发出去）、`done`（收回来）**。
这是典型的「准备 / 提交 / 完成」三段式，跟 DRM 自己的
`drm_exec` 提交模型是同一个思路——**因为它们解决的是同一个问题**：
一次 GPU 操作要跨 CPU 和 GPU 两个世界，需要有 in-flight 状态的跟踪。

再往上看一层，RM 版本的具体实现挂在 `nvkm_rm_api` 上
（`drivers/gpu/drm/nouveau/nvkm/subdev/gsp/rm/r535/rm.c:r535_api`）：

```c
// drivers/gpu/drm/nouveau/nvkm/subdev/gsp/rm/r535/rm.c:23-40
static const struct nvkm_rm_api
r535_api = {
	.gsp = &r535_gsp,
	.rpc = &r535_rpc,
	.ctrl = &r535_ctrl,
	.alloc = &r535_alloc,
	.client = &r535_client,
	.device = &r535_device,
	.fbsr = &r535_fbsr,
	.disp = &r535_disp,
	.fifo = &r535_fifo,
	.ce = &r535_ce,
	.gr = &r535_gr,
	.nvdec = &r535_nvdec,
	.nvenc = &r535_nvenc,
	.nvjpg = &r535_nvjpg,
	.ofa = &r535_ofa,
};
```

**这十六个入口就是 GSP 的一整套 RPC 命令集**：`gr` 是图形、`ce` 是计算引擎、
`nvdec`/`nvenc`/`nvjpg` 是视频编解码、`fifo` 是通道、`disp` 是显示、
`alloc`/`client`/`device` 是对象管理。

**再上一层**，同一份 API 会按芯片分叉——`r535_rm_tu102` 和 `r535_rm_ga102`
的 `api` 指针相同，但 `wpr` 不同（`drivers/gpu/drm/nouveau/nvkm/subdev/gsp/rm/r535/rm.c:r535_rm_tu102`）：

```c
// drivers/gpu/drm/nouveau/nvkm/subdev/gsp/rm/r535/rm.c:42-52
const struct nvkm_rm_impl
r535_rm_tu102 = {
	.wpr = &r535_wpr_libos2,
	.api = &r535_api,
};

const struct nvkm_rm_impl
r535_rm_ga102 = {
	.wpr = &r535_wpr_libos3,
	.api = &r535_api,
};
```

`wpr` 是 **WPR（Write Protection Region）**——固件代码在 GPU 内存里的
放置与保护区布局。TU102 和 GA102 的固件布局不同，所以 wpr 不同，
但 RPC 命令集相同。

**这就是三层分层的完整形状**：
「RM 版本（函数号与参数布局）→ 芯片（固件布局等差异）→ 具体命令集」。
 nouveau 把这个层次做得很干净，而 12.4.2 讲的 nova 走的是另一条路——
**照着 OGM 的定义直接实现，不做这层逆向抽象**。

### G5.4.5 为什么 nouveau 长期跟不上

三个原因，都能从树里看出来：

1. **新硬件需要固件与命令集支持**。从 NV04 到现在，NVIDIA 的硬件越来越倾向于
   **把工作推给片上固件**（GSP）。旧卡有 MMIO 寄存器可以读写，新卡大部分功能
   要通过 GSP 的 RPC 消息队列下发。这不是驱动写得好不好的问题，是硬件接口变了。
   树里 `r535/` 和 `r570/` 两个 RM 版本目录并存，就是这个证据：每换一代 GSP 固件，
   就要多一套 RPC 定义。
2. **逆向的信息来源受限**。nouveau 的作者要靠公开文档、固件镜像和实测来还原
   寄存器语义，而 OGM 是 NVIDIA 自己写的——同一批人知道全部细节。
3. **新卡往往先被闭源驱动独占**。闭源驱动能第一时间支持新硬件，开源驱动要排队。

而 nova 的思路是：**不再逆向，直接照着 OpenRM 写**。这就是为什么
`Documentation/gpu/nova/core/interrupts.rst` 通篇把 OpenRM 当作对标实现，
以及为什么 `drivers/gpu/nova-core/irq/interrupt_tree.rs` 里的逻辑能和
OpenRM 逐条对上。

> **对读者的现实意义**：截至这棵树的版本，`nova` 的 Kconfig 里两个配置都写着
> 「work in progress and may not be functional」（`drivers/gpu/nova-core/Kconfig:NOVA_CORE`、
> `drivers/gpu/drm/nova/Kconfig:DRM_NOVA`）。**别指望它今天能替代 nvidia.ko 跑 CUDA。**
> 它现在是一份「架构宣言 + 正在长的代码」，值得读，但不值得依赖。
> 真要今天用 NVIDIA 卡上的 CUDA，还是树外的专有驱动。

## G5.5 nouveau 的树内实现：nvkm 与 nvif

回到树内。nouveau 是所有树内 GPU 驱动里工程结构最有意思的一个，
因为它有一个**明确分层的抽象层**，而且这个分层在 `Documentation/gpu/nouveau.rst`
里被写下来了（`Documentation/gpu/nouveau.rst:NVKM`）：

> NVKM: NVIDIA Kernel Manager
> The NVKM component serves as the core abstraction layer within the nouveau
> driver, responsible for managing NVIDIA GPU hardware at the kernel level.

### G5.5.1 三层目录结构

nouveau 的代码分成三层，编译进**同一个** `nouveau.ko`（不是三个模块）：

| 层 | 目录 | 干什么 | 头文件在哪 |
| --- | --- | --- | --- |
| NVIF | `drivers/gpu/drm/nouveau/include/nvif/` | 内核与用户态之间的 ABI：对象类、ioctl 线格式 | `drivers/gpu/drm/nouveau/include/nvif/` |
| NVKM | `drivers/gpu/drm/nouveau/nvkm/` + `drivers/gpu/drm/nouveau/include/nvkm/` | 硬件抽象：engine、subdev、内存、固件 | `drivers/gpu/drm/nouveau/include/nvkm/core/`、`drivers/gpu/drm/nouveau/include/nvkm/engine/`、`drivers/gpu/drm/nouveau/include/nvkm/subdev/` |
| DRM | `drivers/gpu/drm/nouveau/*.c` | 接到 DRM 框架：文件操作、ioctl、fence、scheduler | 驱动根目录 |

构建文件在 `drivers/gpu/drm/nouveau/Kbuild`（**注意这棵树里 nouveau 没有
`Makefile`，只有 `Kbuild`**）：

```
# drivers/gpu/drm/nouveau/Kbuild:8-16
# NVKM - HW resource manager
#- code also used by various userspace tools/tests
include $(src)/nvif/Kbuild
nouveau-y := $(nvif-y)

# NVIF - NVKM interface library (NVKM user interface also defined here)
#- code also used by various userspace tools/tests
include $(src)/nvkm/Kbuild
nouveau-y += $(nvkm-y)
```

最后一行：

```
# drivers/gpu/drm/nouveau/Kbuild:74-74
obj-$(CONFIG_DRM_NOUVEAU) += nouveau.o
```

**所以只有 `nouveau.ko` 一个模块**，nvif 和 nvkm 都被折进去。这一点常被误解——
`nvkm.ko`、`nvif.ko` 并不存在。

### G5.5.2 入口：手动 pci_register_driver

nouveau **没有用** `module_pci_driver()` 宏，而是手动注册：

```c
// drivers/gpu/drm/nouveau/nouveau_drm.c:1482-1490
static struct pci_driver
nouveau_drm_pci_driver = {
	.name = "nouveau",
	.id_table = nouveau_drm_pci_table,
	.probe = nouveau_drm_probe,
	.remove = nouveau_drm_remove,
	.shutdown = nouveau_drm_shutdown,
	.driver.pm = &nouveau_pm_ops,
};
```

为什么不用宏？因为 nouveau 的 `drm_driver` 有**两个**（legacy KMS 和 atomic KMS），
要根据硬件能力在运行时选：

```c
// drivers/gpu/drm/nouveau/nouveau_drm.c:1417-1425
static const struct drm_driver
driver_legacy_kms = {
	.driver_features = DRIVER_GEM
			 | DRIVER_SYNCOBJ
			 | DRIVER_SYNCOBJ_TIMELINE
			 | DRIVER_MODESET
			 | DRIVER_RENDER,
	NOUVEAU_DRIVER_OPS,
};
```

```c
// drivers/gpu/drm/nouveau/nouveau_drm.c:1427-1436
static const struct drm_driver
driver_atomic_kms = {
	.driver_features = DRIVER_GEM
			 | DRIVER_SYNCOBJ
			 | DRIVER_SYNCOBJ_TIMELINE
			 | DRIVER_MODESET
			 | DRIVER_RENDER
			 | DRIVER_ATOMIC,
	NOUVEAU_DRIVER_OPS,
};
```

选择点在 `drivers/gpu/drm/nouveau/nouveau_drm.c:nouveau_drm_device_new`（nv50 及以后用 atomic）。
这个「一套代码两个 driver 结构体」的做法是 DRM 从 legacy modeset 迁移到 atomic
modeset 期间的典型产物。

设备匹配表：

```c
// drivers/gpu/drm/nouveau/nouveau_drm.c:1438-1451
static struct pci_device_id
nouveau_drm_pci_table[] = {
	{
		PCI_DEVICE(PCI_VENDOR_ID_NVIDIA, PCI_ANY_ID),
		.class = PCI_BASE_CLASS_DISPLAY << 16,
		.class_mask  = 0xff << 16,
	},
	{
		PCI_DEVICE(PCI_VENDOR_ID_NVIDIA_SGS, PCI_ANY_ID),
		.class = PCI_BASE_CLASS_DISPLAY << 16,
		.class_mask  = 0xff << 16,
	},
	{}
};
```

注意 `.class` 那一行：nouveau 只认 **display class** 的设备（`0x03xxxx`），
并且 class mask 只比大类。这是为了不抢 Tesla/计算卡的绑定。

### G5.5.3 NVIF：类号与对象模型

NVIF 层的核心是「**类号 + 对象**」这套模型。类号分两类，源码里注释说得很清楚：

```c
// drivers/gpu/drm/nouveau/include/nvif/class.h:5-5
/* these class numbers are made up by us, and not nvidia-assigned */
```

```c
// drivers/gpu/drm/nouveau/include/nvif/class.h:43-43
/* the below match nvidia-assigned (either in hw, or sw) class numbers */
```

于是 `drivers/gpu/drm/nouveau/include/nvif/` 下那些 `ifXXXX.h` / `clXXXX.h` 文件分两拨：

| 前缀 | 来源 | 例子 |
| --- | --- | --- |
| `ifXXXX.h` | NVIF 自己编的类号（`0x0000`–`0x0021` 等） | `if0000.h`（client）、`if0001.h`（control）、`if000c.h`（VMM）、`if0020.h`（channel） |
| `clXXXX.h` | NVIDIA 硬件/软件自己的类号 | `cl0002.h`（DMA，`0x02`）、`cl0080.h`（device，`0x80`）、`cl9097.h`（ZBC 压缩，`0x97`） |

对象本身的结构在 `drivers/gpu/drm/nouveau/include/nvif/object.h:nvif_object`，内核侧的对应物在
`drivers/gpu/drm/nouveau/include/nvkm/core/object.h:nvkm_object`：

```c
// drivers/gpu/drm/nouveau/include/nvkm/core/object.h:10-21
struct nvkm_object {
	const struct nvkm_object_func *func;
	struct nvkm_client *client;
	struct nvkm_engine *engine;
	s32 oclass;
	u32 handle;

	struct list_head head;
	struct list_head tree;
	u64 object;
	struct rb_node node;
};
```

这是**面向对象 + C** 的经典写法：每个对象挂一个 `func`（vtable），
`oclass` 是它的类号。内核侧还有一层 `struct nvkm_oclass`
（`drivers/gpu/drm/nouveau/include/nvkm/core/oclass.h:nvkm_oclass`），把「类」的描述和「对象实例」分开。

`nvkm_object_func`（`drivers/gpu/drm/nouveau/include/nvkm/core/object.h:nvkm_object_func`）定义了对象的生命周期钩子：
`ctor`/`dtor`/`init`/`fini`/`mthd`/`ntfy`/`map`/`unmap`/`bind`。

### G5.5.4 NVKM：engine 与 subdev

NVKM 把 GPU 硬件抽象成两类东西：

**engine**（`drivers/gpu/drm/nouveau/include/nvkm/core/engine.h:nvkm_engine`）：

```c
// drivers/gpu/drm/nouveau/include/nvkm/core/engine.h:11-15
struct nvkm_engine {
	const struct nvkm_engine_func *func;
	struct nvkm_subdev subdev;
	spinlock_t lock;
};
```

engine 的**完整清单不在这棵树里，而在 `drivers/gpu/drm/nouveau/include/nvkm/core/layout.h:nvkm_engine`**，
用一套 `NVKM_LAYOUT_ONCE` / `NVKM_LAYOUT_INST` 宏声明，还带实例数：

```c
// drivers/gpu/drm/nouveau/include/nvkm/core/layout.h:32-47
NVKM_LAYOUT_ONCE(NVKM_ENGINE_BSP     , struct nvkm_engine  ,      bsp)
NVKM_LAYOUT_INST(NVKM_ENGINE_CE      , struct nvkm_engine  ,       ce, 20)
NVKM_LAYOUT_ONCE(NVKM_ENGINE_CIPHER  , struct nvkm_engine  ,   cipher)
NVKM_LAYOUT_ONCE(NVKM_ENGINE_DISP    , struct nvkm_disp    ,     disp)
NVKM_LAYOUT_ONCE(NVKM_ENGINE_DMAOBJ  , struct nvkm_dma     ,      dma)
NVKM_LAYOUT_ONCE(NVKM_ENGINE_FIFO    , struct nvkm_fifo    ,     fifo)
NVKM_LAYOUT_ONCE(NVKM_ENGINE_GR      , struct nvkm_gr      ,       gr)
NVKM_LAYOUT_ONCE(NVKM_ENGINE_IFB     , struct nvkm_engine  ,      ifb)
NVKM_LAYOUT_ONCE(NVKM_ENGINE_ME      , struct nvkm_engine  ,       me)
NVKM_LAYOUT_ONCE(NVKM_ENGINE_MPEG    , struct nvkm_engine  ,     mpeg)
NVKM_LAYOUT_ONCE(NVKM_ENGINE_MSENC   , struct nvkm_engine  ,    msenc)
NVKM_LAYOUT_ONCE(NVKM_ENGINE_MSPDEC  , struct nvkm_engine  ,   mspdec)
NVKM_LAYOUT_ONCE(NVKM_ENGINE_MSPPP   , struct nvkm_engine  ,    msppp)
NVKM_LAYOUT_ONCE(NVKM_ENGINE_MSVLD   , struct nvkm_engine  ,    msvld)
NVKM_LAYOUT_INST(NVKM_ENGINE_NVDEC   , struct nvkm_nvdec   ,    nvdec, 8)
NVKM_LAYOUT_INST(NVKM_ENGINE_NVENC   , struct nvkm_nvenc   ,    nvenc, 4)
```

`NVKM_ENGINE_CE` 有 20 个实例——现代卡上 compute engine 是一大把，
这跟 Intel 的「多 GT、多 tile」是不同的问题，但复杂度来源类似。

**subdev**（`drivers/gpu/drm/nouveau/nvkm/subdev/` + `drivers/gpu/drm/nouveau/include/nvkm/subdev/`）：
GPU 上的**固件协处理器**和**全局管理器**。

目录里能看到：`acr`（ACR，认证并加载固件）、`gsp`（GPU System Processor，
新卡的通用固件协处理器）、`fsp`（Falcon Security Processor，负责校验并引导
GSP 固件本身）、`fb`（framebuffer）、`mmu`（显存管理单元）。

`pci`、`therm`、`volt`、`clk`、`ltc`（二级缓存）、`top`、`bar`（BAR 管理）、
`bus`、`mc`、`pmu`、`vfn`（虚拟功能）等。

固件协处理器本身叫 **falcon**（`drivers/gpu/drm/nouveau/include/nvkm/core/falcon.h`），
`gsp`/`fsp` 都是它的封装——这解释了为什么新卡的 RM 要按固件版本分目录：
换一代 GSP 就换一套 RPC 定义，但底下的 falcon 机制不变。

### G5.5.5 channel 与 fence：GPU 怎么告诉 CPU「我干完了」

**channel**（`struct nouveau_channel`，`drivers/gpu/drm/nouveau/nouveau_chan.h:nouveau_channel`）
是用户态拿到的一条命令流通道。它的结构体第一行是关键：

```c
// drivers/gpu/drm/nouveau/nouveau_chan.h:9-16
struct nouveau_channel {
	struct nvif_chan chan;

	struct nouveau_cli *cli;
	struct nouveau_vmm *vmm;

	struct nvif_mem mem_userd;
	struct nvif_object *userd;
```

`nvif_chan` 来自 `drivers/gpu/drm/nouveau/include/nvif/if0020.h`，是 NVIF 层的 channel 对象。
注意结构体里还有 `push`（pushbuffer）、`fence`（每通道的 fence 上下文）、
`dma`（一段小计数器的池）这些字段。

**fence** 是这一节的核心。`struct nouveau_fence` 极简：

```c
// drivers/gpu/drm/nouveau/nouveau_fence.h:11-18
struct nouveau_fence {
	struct dma_fence base;

	struct list_head head;

	struct nouveau_channel __rcu *channel;
	unsigned long timeout;
};
```

它就是个 `dma_fence` 加上「我挂在哪个 channel 上」。
真正干活的是 `struct nouveau_fence_chan`（`nouveau_fence.h:nouveau_fence_chan`）：

```c
// drivers/gpu/drm/nouveau/nouveau_fence.h:35-56
struct nouveau_fence_chan {
	spinlock_t lock;
	struct kref fence_ref;

	struct list_head pending;
	struct list_head flip;

	int  (*emit)(struct nouveau_fence *);
	int  (*sync)(struct nouveau_fence *, struct nouveau_channel *,
		     struct nouveau_channel *);
	u32  (*read)(struct nouveau_channel *);
	int  (*emit32)(struct nouveau_channel *, u64, u32);
	int  (*sync32)(struct nouveau_channel *, u64, u32);

	u32 sequence;
	u32 context;
	char name[32];

	struct work_struct uevent_work;
	struct nvif_event event;
	int notify_ref, dead, killed;
};
```

**在硬件上对应什么**：`read` 回调读的是 **GPU 最后完成的那条命令的序号**。
NV10 及以后这个序号在 `SET_REFERENCE` / `REFERENCE` 寄存器里：

```c
// drivers/gpu/drm/nouveau/nv10_fence.c:52-56
u32
nv10_fence_read(struct nouveau_channel *chan)
{
	return NVIF_RD32(&chan->user, NV06E, REFERENCE);
}
```

机制串起来是这样：

1. `nouveau_fence_emit`（`nouveau_fence.c:nouveau_fence_emit`）给 fence 分配一个单调递增的
   `seqno`，写进 GPU 的 `SET_REFERENCE` 寄存器（`nv10_fence.c:nv10_fence_emit` 里的
   `nv10_fence_emit`），同时 kick pushbuffer。**GPU 从这条命令开始，
   之后的命令序号都大于它。**
2. GPU 干活，中断来了，内核调 `nouveau_fence_update`
   （`drivers/gpu/drm/nouveau/nouveau_fence.c:nouveau_fence_update`）：

```c
// drivers/gpu/drm/nouveau/nouveau_fence.c:123-140
static void
nouveau_fence_update(struct nouveau_channel *chan, struct nouveau_fence_chan *fctx)
{
	struct nouveau_fence *fence, *tmp;
	bool drop = false;
	u32 seq = fctx->read(chan);

	list_for_each_entry_safe(fence, tmp, &fctx->pending, head) {
		if ((int)(seq - fence->base.seqno) < 0)
			break;

		if (nouveau_fence_signal(fence))
			drop = true;
	}

	if (drop)
		nvif_event_block(&fctx->event);
}
```

   `fctx->read(chan)` 读回 GPU 当前完成到哪，把 `pending` 链表里序号不大于它的
   fence 全部 signal 掉。**这就是「GPU 完成」到「内核唤醒等待者」的转换点。**

3. 用户态 `ioctl(FENCE_WAIT)` → `nouveau_fence_wait`（`nouveau_fence.c:nouveau_fence_wait`）。

Turing 及以后换成了 32 位 semaphore 机制：`gv100_fence_emit32`
（`drivers/gpu/drm/nouveau/gv100_fence.c:gv100_fence_emit32`）。这是典型的
「新硬件改了完成语义，驱动就得多一套后端」的例证。

### G5.5.6 按 chipset 分文件：`nouveau_bo0039.c` 这类命名

nouveau 根目录有一批奇怪的文件名：

```
drivers/gpu/drm/nouveau/nouveau_bo0039.c
drivers/gpu/drm/nouveau/nouveau_bo5039.c
drivers/gpu/drm/nouveau/nouveau_bo74c1.c
drivers/gpu/drm/nouveau/nouveau_bo85b5.c
drivers/gpu/drm/nouveau/nouveau_bo9039.c
drivers/gpu/drm/nouveau/nouveau_bo90b5.c
drivers/gpu/drm/nouveau/nouveau_boa0b5.c
```

**注意：这些文件里没有任何解释命名的注释**（前 28 行全是 MIT 许可头 + Authors 块）。
那这些数字是什么意思？

答案是：**它们是 NVIDIA 自己的类号（object class ID）**，不是芯片型号。
每个文件对应一个「缓冲对象拷贝引擎」的类号，文件负责实现这个类的
`move` 操作（TTM 里的 buffer move）。

证据在 `drivers/gpu/drm/nouveau/nouveau_bo.c:nouveau_bo_move_init` 的分发表里：

```c
// drivers/gpu/drm/nouveau/nouveau_bo.c:1023-1030
	{ "COPY1", 5, 0x90b8, nvc0_bo_move_copy, nvc0_bo_move_init },
	{ "COPY0", 4, 0x90b5, nvc0_bo_move_copy, nvc0_bo_move_init },
	{  "COPY", 0, 0x85b5, nva3_bo_move_copy, nv50_bo_move_init },
	{ "CRYPT", 0, 0x74c1, nv84_bo_move_exec, nv50_bo_move_init },
	{  "M2MF", 0, 0x9039, nvc0_bo_move_m2mf, nvc0_bo_move_init },
	{  "M2MF", 0, 0x5039, nv50_bo_move_m2mf, nv50_bo_move_init },
	{  "M2MF", 0, 0x0039, nv04_bo_move_m2mf, nv04_bo_move_init },
	{},
```

对照一下就明白了：

| 文件名 | 类号 | 含义 | move 函数 |
| --- | --- | --- | --- |
| `nouveau_bo0039.c` | `0x0039` | NV04 时代的 M2MF（memory-to-memory-fill） | `nv04_bo_move_m2mf`（`drivers/gpu/drm/nouveau/nouveau_bo0039.c:nv04_bo_move_m2mf`） |
| `nouveau_bo5039.c` | `0x5039` | NV50 时代的 M2MF | `nv50_bo_move_m2mf`（`drivers/gpu/drm/nouveau/nouveau_bo5039.c:nv50_bo_move_m2mf`） |
| `nouveau_bo9039.c` | `0x9039` | NVc0（Fermi）时代的 M2MF | `nvc0_bo_move_m2mf`（`drivers/gpu/drm/nouveau/nouveau_bo9039.c:nvc0_bo_move_m2mf`） |
| `nouveau_bo90b5.c` | `0x90b5` | Fermi 的 COPY | `nvc0_bo_move_copy`（`drivers/gpu/drm/nouveau/nouveau_bo90b5.c:nvc0_bo_move_copy`） |
| `nouveau_bo85b5.c` | `0x85b5` | Kepler 的 COPY | `nva3_bo_move_copy`（`drivers/gpu/drm/nouveau/nouveau_bo85b5.c:nva3_bo_move_copy`） |
| `nouveau_boa0b5.c` | `0xa0b5` | Volta 的 COPY | `nve0_bo_move_copy`（`drivers/gpu/drm/nouveau/nouveau_boa0b5.c:nve0_bo_move_copy`） |
| `nouveau_bo74c1.c` | `0x74c1` | NV74 的 **crypto** 类 | `nv84_bo_move_exec`（`drivers/gpu/drm/nouveau/nouveau_bo74c1.c:nv84_bo_move_exec`） |

**这里藏着一段工程史**：nouveau 的 buffer move 一开始只有一个通用实现，
后来每代 NVIDIA 的 copy 引擎类号都不同（`0x0039` → `0x5039` → `0x9039`），
于是每换一个类号就复制一份文件、起个名字。这就是「按 chipset 分文件」这个
命名风格背后的真实原因——**文件名跟着硬件类号走，不跟着代码结构走**。

对比一下更现代的做法：amdgpu 是「一个 IP block 一个版本一个文件」
（`gfx_v9_0.c`、`gfx_v12_1.c`），nouveau 是「一个硬件类号一个文件」。
前者按**驱动抽象**分，后者按**硬件标识**分。前者更容易加新硬件（加个文件就行），
后者更容易看出硬件差异。

顺便一提，老文章里说的 `nv04_bo_driver`、`nv50_bo_driver` 这些结构体**在现代
nouveau 里已经不存在了**。

现在是 `drivers/gpu/drm/nouveau/nouveau_bo.c:nouveau_bo_move_init`
里一张静态分发表，加上一个 `struct ttm_device_funcs nouveau_bo_driver`
（`nouveau_bo.c:nouveau_bo_driver`）。

### G5.5.7 scheduler 与 ABI16

nouveau 接的是 DRM 的**新** scheduler 接口，ops 类型是
`drm_sched_backend_ops`（不是老一代的 `drm_sched_helper_ops`）：

```c
// drivers/gpu/drm/nouveau/nouveau_sched.c:394-398
static const struct drm_sched_backend_ops nouveau_sched_ops = {
	.run_job = nouveau_sched_run_job,
	.timedout_job = nouveau_sched_timedout_job,
	.free_job = nouveau_sched_free_job,
};
```

初始化在 `nouveau_sched_init`（`nouveau_sched.c:nouveau_sched_init`），里面有一段
很有信息量的注释（`nouveau_sched_init`）：

> Using DRM_SCHED_PRIORITY_KERNEL, since that's what we're required to use
> when we want to have a single run-queue only.
> It's not documented, but one will find out when trying to use any
> other priority running into faults, because the scheduler uses the
> priority as array index.

**「优先级被当成数组下标用」**——这种「未文档化但事实上是约定」的接口细节，
是读内核代码时最该留意的一类信息。

**ABI16** 是 nouveau 的老用户态 ABI，在树里还留着，但已经基本只剩兼容用途。
`drivers/gpu/drm/nouveau/nouveau_abi16.c:nouveau_abi16_put` 的注释把话说尽了：

```c
// drivers/gpu/drm/nouveau/nouveau_abi16.c:76-85
/* Tracks objects created via the DRM_NOUVEAU_NVIF ioctl.
 *
 * The only two types of object that userspace ever allocated via this
 * interface are 'device', in order to retrieve basic device info, and
 * 'engine objects', which instantiate HW classes on a channel.
 *
 * The remainder of what used to be available via DRM_NOUVEAU_NVIF has
 * been removed, but these object types need to be tracked to maintain
 * compatibility with userspace.
 */
```

结构体定义在 `drivers/gpu/drm/nouveau/nouveau_abi16.h:nouveau_abi16`：

```c
// drivers/gpu/drm/nouveau/nouveau_abi16.h:33-37
struct nouveau_abi16 {
	struct nouveau_cli *cli;
	struct list_head channels;
	struct list_head objects;
};
```

配套的 ioctl 在 `drivers/gpu/drm/nouveau/nouveau_abi16.h:DRM_IOCTL_NOUVEAU_SETPARAM`：

```c
// drivers/gpu/drm/nouveau/nouveau_abi16.h:59-62
#define DRM_IOCTL_NOUVEAU_SETPARAM           DRM_IOWR(DRM_COMMAND_BASE + DRM_NOUVEAU_SETPARAM, struct drm_nouveau_setparam)
#define DRM_IOCTL_NOUVEAU_GROBJ_ALLOC        DRM_IOW (DRM_COMMAND_BASE + DRM_NOUVEAU_GROBJ_ALLOC, struct drm_nouveau_grobj_alloc)
#define DRM_IOCTL_NOUVEAU_NOTIFIEROBJ_ALLOC  DRM_IOWR(DRM_COMMAND_BASE + DRM_NOUVEAU_NOTIFIEROBJ_ALLOC, struct drm_nouveau_notifierobj_alloc)
#define DRM_IOCTL_NOUVEAU_GPUOBJ_FREE        DRM_IOW (DRM_COMMAND_BASE + DRM_NOUVEAU_GPUOBJ_FREE, struct drm_nouveau_gpuobj_free)
```

注意这些是 **`DRM_COMMAND_BASE` 之后的自定义 ioctl**，而不是标准 DRM ioctl。
这正是「nouveau 是 DRM 驱动，但用户态协议是自己的」的一个具体体现。

### G5.5.8 nouveau 的计算侧：UVMM 与 SVM

前七小节讲的都是显示与提交。但树里的 nouveau 还有两个跟**计算**有关的
子系统——这正对着 NVIDIA 的 CUDA 那一半。

**UVMM（Unified Virtual Memory Manager）** 管的是 GPU 虚拟地址空间。
它的数据结构（`drivers/gpu/drm/nouveau/nouveau_uvmm.h:nouveau_uvmm`）：

```c
// drivers/gpu/drm/nouveau/nouveau_uvmm.h:10-15
struct nouveau_uvmm {
	struct drm_gpuvm base;
	struct nouveau_vmm vmm;
	struct maple_tree region_mt;
	struct mutex mutex;
};
```

第一行 `struct drm_gpuvm base` 是关键：**它把 nouveau 的 UVMM
挂进了内核的通用 `drm_gpuvm` 框架**（`include/drm/drm_gpuvm.h:drm_gpuvm`）。
`drm_gpuvm` 是 DRM 为 GPU 虚拟地址空间准备的通用抽象——amdgpu 的
GPUVM 也用它。**同一个抽象，两个厂商各填各的 ops**。

`maple_tree region_mt` 是区间索引：GPU 虚拟地址是**一维区间**，
要快速查「这个地址属于哪个 BO」，用 maple tree 比链表快得多。
这个字段是「后来加的」——早期 nouveau 用的是 `drm_mm` 式的区间树。

再看 SVM（Shared Virtual Memory）——**让 GPU 直接访问 CPU 的虚拟地址**，
不需要显式拷贝。数据结构（`drivers/gpu/drm/nouveau/nouveau_svm.h:nouveau_svmm`）：

```c
// drivers/gpu/drm/nouveau/nouveau_svm.h:9-18
struct nouveau_svmm {
	struct mmu_notifier notifier;
	struct nouveau_vmm *vmm;
	struct {
		unsigned long start;
		unsigned long limit;
	} unmanaged;

	struct mutex mutex;
};
```

`mmu_notifier notifier` 是 SVM 的核心机制：**CPU 侧改了页表，
内核通过 notifier 通知驱动，驱动去更新 GPU 页表**。
`unmanaged.start/limit` 记的是「这一段是用户直接管的，不要动」。

SVM 在树里是**实验性且默认关闭**的（`drivers/gpu/drm/nouveau/Kconfig:DRM_NOUVEAU_SVM`）：

```c
// drivers/gpu/drm/nouveau/Kconfig:94-100
config DRM_NOUVEAU_SVM
	bool "(EXPERIMENTAL) Enable SVM (Shared Virtual Memory) support"
	depends on DEVICE_PRIVATE
	depends on DRM_NOUVEAU
	depends on STAGING
	select HMM_MIRROR
	select MMU_NOTIFIER
```

注意 `depends on STAGING`——**这个选项在 STAGING 树阶段就被标记为
「还没准备好进主线」**。对比 AMD：`HSA_AMD_SVM` 在
`drivers/gpu/drm/amd/amdkfd/Kconfig:HSA_AMD_SVM` 里是 `default y`，没有 STAGING 依赖。

**这个对比很能说明问题**：同一个功能（SVM/UVM），AMD 那边的内核实现
已经稳定到默认开启，nouveau 这边还在 STAGING 里不敢默认开。
**nouveau 追不上新卡的深层原因不只是「逆向工作量大」，还有「整条栈
（显示 + 计算 + 固件 + 新架构）都得同时跟上」**。

顺带说，HMM_MIRROR 和 MMU_NOTIFIER 这两个 `select` 在两边都出现——
它们是 SVM 的共同基础设施。**这类「谁都能 select 的底层能力」，
正是内核里共享层与厂商层的分界**。

## G5.6 AMD 的实现路线：IP block 分层

如果说 nouveau 的组织是「按硬件类号」，那 amdgpu 的组织是**「按 IP block」**——
这是两种截然不同的工程哲学。

### G5.6.1 IP block 是什么

amdgpu 的文档把这件事讲得最清楚（`Documentation/gpu/amdgpu/driver-core.rst:GPU`）：

> Each ASIC is a collection of hardware blocks. We refer to them as
> "IPs" (Intellectual Property blocks). Each IP encapsulates certain
> functionality. IPs are versioned and can also be mixed and matched.
> E.g., you might have two different ASICs that both have System DMA (SDMA) 5.x IPs.
> The driver is arranged by IPs.

**关键在于「版本化」和「可混搭」**：一块 Navi 卡和一个 datacenter 卡可能共用同一个
SDMA 5.x IP，但 GC 版本不同。所以驱动不按「芯片型号」组织，而按「IP + 版本」组织。

文档接着列了主要 IP（`Documentation/gpu/amdgpu/driver-core.rst:GPU`）：

| IP | 干什么 | 硬件对应 |
| --- | --- | --- |
| GMC | Graphics Memory Controller，管 VRAM/系统内存，**提供每进程的 GPU 虚拟地址空间** | Vega 之后去中心化，但编程模型仍按单一组件处理 |
| IH | Interrupt Handler，GPU 的中断控制器，把各 IP 的中断聚合成 ring buffer | |
| PSP | Platform Security Processor，执行可信应用、验证并加载其它块的固件 | |
| SMU | System Management Unit，**电源管理微控制器**，管时钟、电压、电源轨 | |
| DCN | Display Controller Next，显示控制器 | |
| SDMA | System DMA，多用途 DMA 引擎，内核用它做分页和 GPU 页表更新 | |
| GC | Graphics and Compute，3D 图形引擎 + shader 块 + CP 微控制器（ME/PFP/CE/MEC）+ RLC | 最大的块 |
| VCN | Video Core Next，多媒体引擎，编解码 | |

> **为什么 PSP 和 SMU 要单列？** 因为它们是**固件控制的**。PSP 负责验证和加载
> 其它 IP 的固件（所以内核必须先有 PSP 才能驱动任何东西）；SMU 负责电源状态，
> 所以「GPU 要不要 runtime suspend」这类决策最后问的是 SMU 而不是 CPU。
> 这两个 IP 的存在是 SoC 化 GPU 和早期显卡最大的架构差别。

### G5.6.2 寄存器头文件的真实布局

**这棵树里没有 `ip_blocks/` 这一层目录。** 寄存器头文件直接躺在
`drivers/gpu/drm/amd/include/asic_reg/` 下面，按 IP 分目录。实际有 39 个：

```
athub  bif  clk  dce  dcn  df  dpcs  gc  gca  gmc  hdp  lsdma
mmhub  mp  nbif  nbio  oss  pcie  pwr  rsmu  sdma  sdma0 .. sdma7
smu  smuio  thm  umc  uvd  vce  vcn  vpe  wafl  xgmi
```

每个目录里的文件名编码了 **IP 名 + 版本号**：

| 文件 | 含义 |
| --- | --- |
| `gc/gc_9_0_offset.h` | GC 9.0 的寄存器**偏移**（地址） |
| `gc/gc_9_0_sh_mask.h` | GC 9.0 的**移位与掩码**（位域定义） |
| `gc/gc_9_0_default.h` | GC 9.0 的寄存器**默认值** |
| `gca/gfx_8_0_d.h` | 老的 GFX 寄存器集（注意前缀是 `gfx_` 不是 `gc_`） |
| `gmc/gmc_8_2_d.h` | GMC 8.2（GMC 目录里最新的是 8.2，再往后被拆进 umc/mmhub） |
| `dcn/dcn_3_1_4_offset.h` | DCN 3.1.4 |

命名惯例体现在文件内容里（`drivers/gpu/drm/amd/include/asic_reg/gc/gc_10_1_0_offset.h:mmSQ_DEBUG_STS_GLOBAL`）：

```c
// drivers/gpu/drm/amd/include/asic_reg/gc/gc_10_1_0_offset.h:24-32
#define mmSQ_DEBUG_STS_GLOBAL                                                                          0x10A9
#define mmSQ_DEBUG_STS_GLOBAL_BASE_IDX                                                                 0
#define mmSQ_DEBUG_STS_GLOBAL2                                                                         0x10B0
#define mmSQ_DEBUG_STS_GLOBAL2_BASE_IDX                                                                0

// addressBlock: gc_sdma0_sdma0dec
// base address: 0x4980
#define mmSDMA0_DEC_START                                                                              0x0000
#define mmSDMA0_DEC_START_BASE_IDX                                                                     0
```

**`mmXXX` 是寄存器名，`_BASE_IDX` 是「这个寄存器在哪个地址块里」的索引**。
同一块里可能有 N 个实例（比如 8 个 SDMA 通道），BASE_IDX 就是实例号。
注释里的 `addressBlock` / `base address` 告诉你这块寄存器在哪个 MMIO 窗口的什么位置——
**这就是「寄存器定义」和「硬件内存布局」的连接点**。

访问这些寄存器靠 `soc15_common.h` 里的宏（`drivers/gpu/drm/amd/amdgpu/soc15_common.h:RREG32_SOC15`）：

```c
// drivers/gpu/drm/amd/amdgpu/soc15_common.h:64-66
#define RREG32_SOC15(ip, inst, reg) \
	__RREG32_SOC15_RLC__(adev->reg_offset[ip##_HWIP][inst][reg##_BASE_IDX] + reg, \
			 0, ip##_HWIP, inst)
```

`adev->reg_offset[ip][inst][block]` 是运行时填的三维偏移表——**寄存器地址不是编译期
常量**，因为不同 ASIC 上同一个 IP 的基址不同。这正是为什么 amdgpu 需要
「先识别 ASIC，再挂 IP block」的两阶段结构。

### G5.6.3 discovery：怎么认出 ASIC 并挂上 IP block

这是 amdgpu 最有意思的一段工程。核心函数是
`amdgpu_discovery_set_ip_blocks`（`drivers/gpu/drm/amd/amdgpu/amdgpu_discovery.c:amdgpu_discovery_set_ip_blocks`）：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_discovery.c:3451-3462
int amdgpu_discovery_set_ip_blocks(struct amdgpu_device *adev)
{
	int r;

	switch (adev->asic_type) {
	case CHIP_VEGA10:
		/* This is not fatal.  We only need the discovery
		 * binary for sysfs.  We don't need it for a
		 * functional system.
		 */
		amdgpu_discovery_init(adev);
		vega10_reg_base_init(adev);
```

**两级机制**：

**第一级：固件告诉驱动「我有哪些 IP、各什么版本」。**

现代 AMD 卡在系统内存里放一块「discovery 二进制」，
`amdgpu_discovery_init`（`amdgpu_discovery.c:amdgpu_discovery_init`）把它读出来。支持的固件名
在 `drivers/gpu/drm/amd/amdgpu/amdgpu_discovery.c:MODULE_FIRMWARE`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_discovery.c:137-145
MODULE_FIRMWARE("amdgpu/ip_discovery.bin");
MODULE_FIRMWARE("amdgpu/vega10_ip_discovery.bin");
MODULE_FIRMWARE("amdgpu/vega12_ip_discovery.bin");
MODULE_FIRMWARE("amdgpu/vega20_ip_discovery.bin");
MODULE_FIRMWARE("amdgpu/raven_ip_discovery.bin");
MODULE_FIRMWARE("amdgpu/raven2_ip_discovery.bin");
MODULE_FIRMWARE("amdgpu/picasso_ip_discovery.bin");
MODULE_FIRMWARE("amdgpu/arcturus_ip_discovery.bin");
MODULE_FIRMWARE("amdgpu/aldebaran_ip_discovery.bin");
```

解析出来的结果填进 `adev->ip_versions[hw_ip][instance]`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_discovery.c:2037-2043
					adev->ip_versions[hw_ip]
							 [ip->instance_number] =
						IP_VERSION_FULL(ip->major,
								ip->minor,
								ip->revision,
								variant,
								subrev);
```

`ip_versions` 的定义在 `drivers/gpu/drm/amd/amdgpu/amdgpu.h:amdgpu_device`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu.h:923
	uint32_t                        ip_versions[MAX_HWIP][HWIP_MAX_INSTANCE];
```

版本号的编码在 `drivers/gpu/drm/amd/amdgpu/amdgpu_ip.h:IP_VERSION_FULL`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_ip.h:78-83
#define IP_VERSION_FULL(mj, mn, rv, var, srev) \
	(((mj) << 24) | ((mn) << 16) | ((rv) << 8) | ((var) << 4) | (srev))
#define IP_VERSION(mj, mn, rv) IP_VERSION_FULL(mj, mn, rv, 0, 0)
#define IP_VERSION_MAJ(ver) ((ver) >> 24)
#define IP_VERSION_MIN(ver) (((ver) >> 16) & 0xFF)
#define IP_VERSION_REV(ver) (((ver) >> 8) & 0xFF)
```

**major/minor/rev 三段打包进一个 u32** —— 这样比较版本大小可以直接比整数，
`amdgpu_ip_version()`（`amdgpu.h:amdgpu_ip_version`）就是 `& ~0xFFU`（去掉 variant/subrev 低位）。

**第二级：按 IP 版本挂上对应的实现。**

每个 IP 有一组「set_ip_blocks」函数。看 GC（图形计算）这个：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_discovery.c:3068-3080
static int amdgpu_discovery_set_gc_ip_blocks(struct amdgpu_device *adev)
{
	switch (amdgpu_ip_version(adev, GC_HWIP, 0)) {
	case IP_VERSION(9, 0, 1):
	case IP_VERSION(9, 1, 0):
	case IP_VERSION(9, 2, 1):
	case IP_VERSION(9, 2, 2):
	case IP_VERSION(9, 3, 0):
	case IP_VERSION(9, 4, 0):
	case IP_VERSION(9, 4, 1):
	case IP_VERSION(9, 4, 2):
		amdgpu_device_ip_block_add(adev, &gfx_v9_0_ip_block);
		break;
```

**注意这里匹配的是「IP 版本」而不是「芯片型号」**。
`gfx_v9_0_ip_block` 覆盖了从 Vega 10 到 Arcturus 的一整串卡——因为它们共享
GC 9.x 的编程模型。这就是「IPs are versioned and can also be mixed and matched」
的直接体现。

挂上去的结构体（`drivers/gpu/drm/amd/amdgpu/amdgpu_ip.h:amdgpu_ip_block`）：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_ip.h:114-118
struct amdgpu_ip_block {
	struct amdgpu_ip_block_status status;
	const struct amdgpu_ip_block_version *version;
	struct amdgpu_device *adev;
};
```

而 `struct amdgpu_ip_block_version`（`amdgpu_ip.h:amdgpu_ip_block_version`）是静态描述符：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_ip.h:106-112
struct amdgpu_ip_block_version {
	const enum amd_ip_block_type type;
	const u32 major;
	const u32 minor;
	const u32 rev;
	const struct amd_ip_funcs *funcs;
};
```

`funcs` 是这个 IP 版本的**操作表**——挂上去之后所有对 GC 的调用都经由它。
在 `amdgpu.h:amdgpu_device` 有个数组存所有挂上的 IP block：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu.h:841-841
	struct amdgpu_ip_block          ip_blocks[AMDGPU_MAX_IP_NUM];
```

### G5.6.4 IP 类型的两套编号

树里有**两套** IP 编号，容易混：

| 编号 | 枚举 | 位置 | 干什么 |
| --- | --- | --- | --- |
| `enum amd_hw_ip_block_type` | `GC_HWIP = 1`, `HDP_HWIP`, `SDMA0_HWIP`… | `drivers/gpu/drm/amd/amdgpu/amdgpu_ip.h:amd_hw_ip_block_type` | **硬件 IP 身份**，用于 `ip_versions[hw_ip][inst]` 索引 |
| `enum amd_ip_block_type` | `AMD_IP_BLOCK_TYPE_COMMON`, `..._GMC`, `..._GFX`… | `drivers/gpu/drm/amd/include/amd_shared.h:amd_ip_block_type` | **驱动组件分类**，用于 IP block 数组下标 |

第二套的注释在 `drivers/gpu/drm/amd/include/amd_shared.h:amd_apu_flags`，说明了命名约定：

> GPUs are composed of IP (intellectual property) blocks… The IP blocks that
> comprise a particular GPU are listed in the GPU's respective SoC file… IP
> block implementations are named using the following convention:
> `<functionality>_v<version>` (E.g.: gfx_v6_0).

**`<functionality>_v<version>`** —— 这就是 amdgpu 的文件命名法：
`gfx_v9_0.c`、`gfx_v10_0.c`、`gfx_v11_0.c`、`gfx_v12_0.c`、`gfx_v12_1.c`
（各自定义 `gfx_vX_Y_ip_block`）。

### G5.6.5 soc 文件：SoC 层面的共性

IP block 是「功能块」，**soc 文件是「整芯片层面」的事**。
文档说（`Documentation/gpu/amdgpu/driver-core.rst:GPU`）：

> The soc files (e.g., vi.c, soc15.c nv.c) contain code for aspects of the
> SoC itself rather than specific IPs. E.g., things like GPU resets and
> register access functions are SoC dependent.

这棵树里的 soc 文件是：`soc15.c`、`soc21.c`、`soc24.c`、`soc_v1_0.c`、`vi.c`。

`soc15.c` 里的 `soc15_reg_base_init`（`drivers/gpu/drm/amd/amdgpu/soc15.c:soc15_reg_base_init`）
是典型的「按 ASIC 填寄存器基址」：

```c
// drivers/gpu/drm/amd/amdgpu/soc15.c:691-700
static void soc15_reg_base_init(struct amdgpu_device *adev)
{
	/* Set IP register base before any HW register access */
	switch (adev->asic_type) {
	case CHIP_VEGA10:
	case CHIP_VEGA12:
	case CHIP_RAVEN:
	case CHIP_RENOIR:
		vega10_reg_base_init(adev);
		break;
```

而 `soc15_common_early_init`（`soc15.c:soc15_common_early_init`）做另一件事——**根据 GC 版本挑出
这一代卡的「行为函数表」**：

```c
// drivers/gpu/drm/amd/amdgpu/soc15.c:951-953
	switch (amdgpu_ip_version(adev, GC_HWIP, 0)) {
	case IP_VERSION(9, 0, 1):
		adev->asic_funcs = &soc15_asic_funcs;
```

`soc15_asic_funcs`（`soc15.c:soc15_asic_funcs`）、`vega20_asic_funcs`（`soc15.c:vega20_asic_funcs`）、
`aqua_vanjaram_asic_funcs`（同文件）是三张「芯片行为表」，
装着 reset、时钟、电源、查询之类与 IP 无关、与芯片有关的操作。

> **为什么要有 `asic_funcs` 这一层？** 因为有些操作是「跨 IP 的」，没有单一 IP
> 归属。比如 GPU reset 要同时停 GMC、GC、SDMA，还要跟 PSP/SMU 打交道。
> `asic_funcs` 就是这类「SoC 级」操作的挂载点。
> 这跟 `ip_block_version.funcs` 是**两级不同的抽象**：`ip_block_version.funcs`
> 管一个 IP 内部，`asic_funcs` 管整卡。

### G5.6.6 radeon 与 amdgpu 的分水岭：SI 与 CIK

这棵树里对「radeon vs amdgpu」的说明写得非常明确，就在
`drivers/gpu/drm/amd/amdgpu/Kconfig:DRM_AMDGPU_SI`：

```
config DRM_AMDGPU_SI
	bool "Enable amdgpu support for SI parts"
	depends on DRM_AMDGPU
	help
	  Choose this option if you want to enable support
	  for SI (Southern Islands) asics.

	  SI (Southern Islands) are first generation GCN GPUs,
	  supported by both drivers: radeon (old) and amdgpu (new).
	  By default, SI dedicated GPUs are supported by amdgpu.

	  Use module options to override this:
	  To use radeon for SI,
	  radeon.si_support=1 amdgpu.si_support=0
```

以及 CIK（`drivers/gpu/drm/amd/amdgpu/Kconfig:DRM_AMDGPU_CIK`）：

```
	  CIK (Sea Islands) are second generation GCN GPUs,
	  supported by both drivers: radeon (old) and amdgpu (new).
	  By default,
	  CIK dedicated GPUs are supported by amdgpu
	  CIK APUs are supported by radeon
```

**所以分水岭是 GCN 第一代（SI，Southern Islands）**：

| 世代 | 代表芯片 | radeon | amdgpu |
| --- | --- | --- | --- |
| 上一代（legacy） | TAHITI/PITCAIRN/VERDE/OLAND/HAINAN 之前 | 支持 | 不支持 |
| **SI**（GCN 1st gen） | TAHITI, PITCAIRN, VERDE, OLAND, HAINAN | 支持 | 支持（默认开） |
| **CIK**（GCN 2nd gen） | BONAIRE, HAWAII, KAVERI, KABINI, MULLINS | 支持 | 支持（默认开） |
| VI（GCN 3rd gen） | TONGA, FIJI, CARRIZO, STONEY | 支持 | 支持 |
| GCN 4th 起 | POLARIS, VEGA, NAVI… | 不支持 | **只有 amdgpu** |

注意 CIK 那段里的细节：「**CIK 独显由 amdgpu 支持，CIK APU 由 radeon 支持**」。
APU 和独显走不同驱动，这是历史遗留（APU 的显示部分当年由 radeon 独占）。

**为什么会有这种重叠？** 因为 GCN 第一、二代既能用老的 radeon 路径，
也能用新的 amdgpu 路径——硬件上兼容，但 amdgpu 的特性（比如更好的 compute、
新的显存管理、userq）在这些老卡上也能用。内核不强选，而是让你用模块参数选：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:2366-2387
static bool amdgpu_support_enabled(struct device *dev,
				   const enum amd_asic_type family)
{
	const char *gen;
	const char *param;
	int module_param = -1;
	bool radeon_support_built = IS_ENABLED(CONFIG_DRM_RADEON);
	bool amdgpu_support_built = false;
	bool support_by_default = false;

	switch (family) {
	case CHIP_TAHITI:
	case CHIP_PITCAIRN:
	case CHIP_VERDE:
	case CHIP_OLAND:
	case CHIP_HAINAN:
		gen = "SI";
		param = "si_support";
		module_param = amdgpu_si_support;
		amdgpu_support_built = IS_ENABLED(CONFIG_DRM_AMDGPU_SI);
		support_by_default = true;
		break;
```

模块参数本身在 `drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:amdgpu_si_support`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:638-642
int amdgpu_si_support = -1;
#ifdef CONFIG_DRM_AMDGPU_SI
MODULE_PARM_DESC(si_support, "SI support (1 = enabled, 0 = disabled, -1 = default)");
module_param_named(si_support, amdgpu_si_support, int, 0444);
#endif
```

`-1` = 默认，`1` = 强制开，`0` = 强制关。radeon 那边有对称的参数
（`drivers/gpu/drm/radeon/radeon_drv.c:radeon_si_support`）。

> **对读者的实用价值**：如果你有一张老 GCN 卡（GCN 1/2 代），
> 而且发现新内核上 amdgpu 有点问题，可以试 `amdgpu.si_support=0 radeon.si_support=1`
> 切回老驱动。反之，新卡（GCN 3 代以后）**没有** radeon 路径可切。

### G5.6.7 显存：VRAM 管理器与 GTT

amdgpu 的显存管理建立在 **TTM**（Translation Table Manager）之上。VRAM 管理器
在 `drivers/gpu/drm/amd/amdgpu/amdgpu_vram_mgr.c:amdgpu_vram_mgr_init`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_vram_mgr.c:949-957
int amdgpu_vram_mgr_init(struct amdgpu_device *adev)
{
	struct amdgpu_vram_mgr *mgr = &adev->mman.vram_mgr;
	struct ttm_resource_manager *man = &mgr->manager;
	struct dmem_cgroup_region *cg;
	int err;

	ttm_resource_manager_init(man, &adev->mman.bdev,
				  adev->gmc.real_vram_size);
```

它用的是 `gpu_buddy`（`amdgpu_vram_mgr.c:amdgpu_vram_mgr_init`）——**buddy 分配器**，
和内核页分配器同源，用于在 VRAM 里切分连续块。

GTT 管理器在 `drivers/gpu/drm/amd/amdgpu/amdgpu_gtt_mgr.c:amdgpu_gtt_mgr_init`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_gtt_mgr.c:379-395
int amdgpu_gtt_mgr_init(struct amdgpu_device *adev, uint64_t gtt_size)
{
	struct amdgpu_gtt_mgr *mgr = &adev->mman.gtt_mgr;
	struct ttm_resource_manager *man = &mgr->manager;

	man->use_tt = true;
	man->func = &amdgpu_gtt_mgr_func;

	ttm_resource_manager_init(man, &adev->mman.bdev, gtt_size);

	drm_mm_init(&mgr->mm, 0, adev->gmc.gart_size >> PAGE_SHIFT);
	spin_lock_init(&mgr->lock);

	ttm_set_driver_manager(&adev->mman.bdev, TTM_PL_TT, &mgr->manager);
	ttm_resource_manager_set_used(man, true);
	return 0;
}
```

**GTT 是 GPU 页表用的「地址转换表」**——它是一块大内存，GPU 用它把 GPU 虚拟地址
翻成物理地址。`gmc.gart_size` 就是这块表的大小。
GPU 侧对应的是 MMHUB 这个 IP（`drivers/gpu/drm/amd/include/asic_reg/mmhub/`）。

`amdgpu_bo_init`（`drivers/gpu/drm/amd/amdgpu/amdgpu_object.c:amdgpu_bo_init`）是显存探测的入口，
它会打印你在 `dmesg` 里看到的那两行：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_object.c:1127-1129
	drm_info(adev_to_drm(adev), "Detected VRAM RAM=%lluM, BAR=%lluM\n",
		 adev->gmc.mc_vram_size >> 20,
		 (unsigned long long)adev->gmc.aper_size >> 20);
```

### G5.6.8 ROCm 的内核那一半：`amdkfd` 就在树里

前面说「ROCm 与驱动版本耦合」时把它当成树外事实讲。这里必须更正一个
容易混淆的地方：**ROCm 的用户态（HIP、rocBLAS、rocFFT）是树外的，但 ROCm 的
内核侧驱动 `amdkfd` 是在树里的**——它就躺在
`drivers/gpu/drm/amd/amdkfd/` 目录下，跟 amdgpu 源码挨着。

这一点非常关键，因为它把「NVIDIA 专有驱动 vs 树内开源驱动」这个二分法
打破了一个口子：**AMD 的计算栈是树内 + 树外拼起来的，NVIDIA 的计算栈
（CUDA + nvidia.ko）是纯树外的。** 两边都有树外部分，但只有 AMD 那边
树内那半是主线的一部分。

`amdkfd` 的 Kconfig 是这样的：

```c
// drivers/gpu/drm/amd/amdkfd/Kconfig:6-11
config HSA_AMD
	bool "HSA kernel driver for AMD GPU devices"
	depends on DRM_AMDGPU && (X86_64 || ARM64 || PPC64 || (RISCV && 64BIT) || (LOONGARCH && 64BIT))
	select HMM_MIRROR
	select MMU_NOTIFIER
	select DRM_AMDGPU_USERPTR
```

**第一行 `depends on DRM_AMDGPU` 就是「ROCm 依赖 amdgpu 版本」这句话在代码里的
全部含义。** 你不编译 amdgpu，KFD 根本没法单独存在——它没有自己的 PCI 驱动，
它是**寄生在 amdgpu 的 `pci_driver` 上的**。

这一点从构建系统上就能看出来。KFD 不是独立模块，它是 amdgpu 模块的一部分：

```make
# drivers/gpu/drm/amd/amdgpu/Makefile:289-292
ifneq ($(CONFIG_HSA_AMD),)
AMDKFD_PATH := ../amdkfd
include $(FULL_AMD_PATH)/amdkfd/Makefile
amdgpu-y += $(AMDKFD_FILES)
```

注意 `amdgpu-y +=`——**同一个 `.ko` 文件**。你在 `lsmod` 里看到的是
`amdgpu`，不是 `amdkfd`；`modinfo amdkfd` 也不存在。这解释了一个常见困惑：
「我明明装了 ROCm，为什么 `lsmod` 里没有 amdkfd？」——因为它压根不是独立模块。

`amdkfd` 的入口是 `kfd_init`（`drivers/gpu/drm/amd/amdkfd/kfd_module.c:kfd_init`），
它按顺序做四件事：

```c
// drivers/gpu/drm/amd/amdkfd/kfd_module.c:48-65
	err = kfd_chardev_init();
	if (err < 0)
		goto err_ioctl;

	err = kfd_topology_init();
	if (err < 0)
		goto err_topology;

	err = kfd_process_create_wq();
	if (err < 0)
		goto err_create_wq;

	/* Ignore the return value, so that we can continue
	 * to init the KFD, even if procfs isn't craated
	 */
	kfd_procfs_init();

	kfd_debugfs_init();
```

第一步 `kfd_chardev_init`（`drivers/gpu/drm/amd/amdkfd/kfd_chardev.c:kfd_chardev_init`）建的是
**一个字符设备**——不是 DRM 设备：

```c
// drivers/gpu/drm/amd/amdkfd/kfd_chardev.c:154-165
	kfd_char_dev_major = register_chrdev(0, kfd_dev_name, &kfd_fops);
	err = kfd_char_dev_major;
	if (err < 0)
		goto err_register_chrdev;

	err = class_register(&kfd_class);
	if (err)
		goto err_class_create;

	kfd_device = device_create(&kfd_class, NULL,
				   MKDEV(kfd_char_dev_major, 0),
				   NULL, kfd_dev_name);
```

设备名就叫 `"kfd"`（`drivers/gpu/drm/amd/amdkfd/kfd_chardev.c:kfd_dev_name`），所以你会在
`/dev/kfd` 看到它。**这个节点跟 `/dev/dri/renderD128` 是两回事**：后者走 DRM
ioctl 体系，前者走 KFD 自己的一套 ioctl（`KFD_IOCTL_CREATE_QUEUE` 之类）。

> **一个值得记住的对照**：NVIDIA 那边对应的节点是 `/dev/nvidiactl`（**树外事实**），
> AMD 这边是 `/dev/kfd`（**树内**）。两边都是「控制面字符设备 + 一堆 GPU 设备节点」
> 的结构，但 AMD 的控制面在树里。

队列类型在 `drivers/gpu/drm/amd/amdkfd/kfd_priv.h:kfd_queue_type`：

```c
// drivers/gpu/drm/amd/amdkfd/kfd_priv.h:444-451
enum kfd_queue_type  {
	KFD_QUEUE_TYPE_COMPUTE,
	KFD_QUEUE_TYPE_SDMA,
	KFD_QUEUE_TYPE_HIQ,
	KFD_QUEUE_TYPE_SDMA_XGMI,
	KFD_QUEUE_TYPE_SDMA_BY_ENG_ID,
	KFD_QUEUE_TYPE_MAX,
};
```

`HIQ` 那个特别有意思——它不是给用户跑 kernel 的，是**硬件调度器自己用的队列**。
调度策略的枚举（`drivers/gpu/drm/amd/include/kgd_kfd_interface.h:kfd_sched_policy`）解释了这套机制：

```c
// drivers/gpu/drm/amd/include/kgd_kfd_interface.h:101-105
enum kfd_sched_policy {
	KFD_SCHED_POLICY_HWS = 0,
	KFD_SCHED_POLICY_HWS_NO_OVERSUBSCRIPTION,
	KFD_SCHED_POLICY_NO_HWS
};
```

`HWS`（Hardware Scheduling）= 用**固件里的 command processor** 来调度用户队列；
`NO_HWS` = 直接手写 CP 寄存器，**注释里明说「只用于调试」**。

amdgpu 侧怎么把资源交给 KFD，看 `amdgpu_amdkfd_device_init`
（`drivers/gpu/drm/amd/amdgpu/amdgpu_amdkfd.c:amdgpu_amdkfd_device_init`）：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_amdkfd.c:179-186
	if (adev->kfd.dev) {
		struct kgd2kfd_shared_resources gpu_resources = {
			.compute_vmid_bitmap = adev->vm_manager.vmid_uq_mask_gfxhub,
			.num_pipe_per_mec = adev->gfx.mec.num_pipe_per_mec,
			.num_queue_per_pipe = adev->gfx.mec.num_queue_per_pipe,
			.gpuvm_size = min(adev->vm_manager.max_pfn
					  << AMDGPU_GPU_PAGE_SHIFT,
					  AMDGPU_GMC_HOLE_START),
```

这段就是 amdgpu 和 KFD 之间的**握手协议**：amdgpu 把「我有哪些 VMID 可用、
每个 MEC 有几条 pipe、总共能开多少队列」告诉 KFD，KFD 拿去管用户态队列。
两边通过 `kgd2kfd_shared_resources` 这个结构体对齐——**这个结构体就是
「amdgpu 与 ROCm 内核层之间的 ABI」**，改它就等于改 ROCm 的兼容性下限。

调用点在设备初始化流程里（`drivers/gpu/drm/amd/amdgpu/amdgpu_device.c:amdgpu_device_ip_init`），
但**被刻意加了条件**：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_device.c:2548-2551
	/* Don't init kfd if whole hive need to be reset during init */
	if (adev->init_lvl->level != AMDGPU_INIT_LEVEL_MINIMAL_XGMI) {
		amdgpu_amdkfd_device_init(adev);
	}
```

`AMDGPU_INIT_LEVEL_MINIMAL_XGMI` 是「只初始化到够跑 XGMI 就停」的级别——
那是 GPU reset 之后的恢复路径，此时还不能建立计算队列。

还有一处调用在 reset 流程里（`drivers/gpu/drm/amd/amdgpu/amdgpu_reset.c:amdgpu_reset_xgmi_reset_on_init_restore_hwctxt`），
说明 **GPU reset 之后 KFD 要重新初始化一遍**——这也是「跑着跑着 CUDA/ROCm
作业就报 device lost」时该看的地方。

**回到 12.8.1 的那个问题**：为什么「发行版自带的 amdgpu 太旧，跑不了新版 ROCm」
是常见问题？现在答案很具体了——因为 `amdkfd` 和 amdgpu 是**同一个 `.ko`**。

发行版那个旧模块里的 KFD 握手结构体（`kgd2kfd_shared_resources`）和队列
语义跟新版 ROCm 用户态库期望的不一样。

**你没法只升级 ROCm 的用户态库**，
必须连内核模块一起换——而内核模块一换，就牵扯到 DKMS、内核头文件、
Secure Boot 签名这一整套。

KFD 还在 sysfs 里暴露了完整的拓扑（`kfd_topology.c:kfd_topology_update_sysfs`），
节点、内存bank、cache、IO link 都在 `/sys/class/kfd/kfd/topology/` 下面——
这是 AMD 版的「拓扑发现」，对应 NVIDIA 那边 `nvidia-smi topo -m`（**树外事实**）。

### G5.6.9 卡与卡之间：XCP 分区与 UALink 互联

前面几节讲的都是「一张卡怎么被驱动起来」。但多卡机器上还有个问题：
**卡和卡之间怎么说话**。这条线上也有两条路：厂商私有的（NVIDIA 的 NVLink，
**树外事实**）和开放标准的（UALink / XCP）。

**XCP（eXpress Compute Platform）是把一张物理 GPU 切成多个逻辑分区**的机制。
树里的实现在 `drivers/gpu/drm/amd/amdgpu/amdgpu_xcp.c` 和
`drivers/gpu/drm/amd/amdxcp/`。

先看 XCP 管理器的数据结构（`drivers/gpu/drm/amd/amdgpu/amdgpu_xcp.h:amdgpu_xcp_mgr`）：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_xcp.h:127-143
struct amdgpu_xcp_mgr {
	struct amdgpu_device *adev;
	struct mutex xcp_lock;
	struct amdgpu_xcp_mgr_funcs *funcs;

	struct amdgpu_xcp xcp[MAX_XCP];
	uint8_t num_xcps;
	int8_t mode;

	 /* Used to determine KFD memory size limits per XCP */
	unsigned int num_xcp_per_mem_partition;
	struct amdgpu_xcp_cfg *xcp_cfg;
	uint32_t supp_xcp_modes;
	uint32_t avail_xcp_modes;
	/* used to determin KFD memory alloc mode for each partition */
	uint32_t mem_alloc_mode;
};
```

注意 `funcs` 这个成员——**XCP 的行为是插件式的**：切分区、查分区、
拿某个 IP 的信息、挂起恢复，全是函数指针（`amdgpu_xcp.h:amdgpu_xcp_mgr_funcs`）：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_xcp.h:145-153
struct amdgpu_xcp_mgr_funcs {
	int (*switch_partition_mode)(struct amdgpu_xcp_mgr *xcp_mgr, int mode,
				     int *num_xcps);
	int (*query_partition_mode)(struct amdgpu_xcp_mgr *xcp_mgr);
	int (*get_ip_details)(struct amdgpu_xcp_mgr *xcp_mgr, int xcp_id,
			      enum AMDGPU_XCP_IP_BLOCK ip_id,
			      struct amdgpu_xcp_ip *ip);
	int (*get_xcp_mem_id)(struct amdgpu_xcp_mgr *xcp_mgr,
			      struct amdgpu_xcp *xcp, uint8_t *mem_id);
```

**为什么要做成插件式？** 因为 XCP 的语义跟 ASIC 世代强相关——不同代 GPU
支持的分区模式（mode）不一样，切分方式也不一样。`supp_xcp_modes` 和
`avail_xcp_modes` 两个字段就是干这个的：一个说「这颗卡理论上支持哪些模式」，
一个说「当前固件允许哪些模式」。

调用方因此只管调 `amdgpu_xcp_switch_partition_mode`
（`amdgpu_xcp.h:amdgpu_xcp_mgr`），具体怎么切交给 funcs。这是内核里非常典型的手法：
**接口稳定，实现随硬件变**。

**UALink 是卡间的互联协议**。文档在
`Documentation/gpu/amdgpu/ualink.rst`，开头就把机制说清楚了
（`Documentation/gpu/amdgpu/ualink.rst:Overview`）：

> Connected GPUs in a pod can directly access the remove memory on another GPU
> over UALink. Unlike RMDA, there is no copy involved; it is direct loads/stores
> over the fabric.

「**no copy involved**」是关键——这是**直接 load/store**，不是 RDMA。
对 GPU 互访来说这个差别是决定性的：RDMA 要 CPU 参与、要走协议栈、
延迟在微秒级；直接访存是硬件级的一致性域。

文档接着解释地址空间（`Documentation/gpu/amdgpu/ualink.rst:Overview`）：远程显存
活在 **NPA（Network Physical Address）空间**里，每张卡有自己的一段，
互相之间交换 NPA 地址——而 **NPA 地址从不暴露给用户态**
（`Overview`）。

导出/导入的接口只有两个 ioctl（`Documentation/gpu/amdgpu/ualink.rst:User`）：
导出方把 GEM handle 换成 128 位 UALink handle，导入方拿这个 handle
换成本地的 GEM 对象。

树里的实现在 `drivers/gpu/drm/amd/amdgpu/amdgpu_ualink.c`（编译进 amdgpu 模块，
见 `drivers/gpu/drm/amd/amdgpu/Makefile:amdgpu_ualink`），配套的
`drivers/gpu/drm/amd/amdgpu/ualink_v1_0.c` 是协议版本 1.0 的实现。

头文件里能看出协议的形状——比如节点状态机
（`drivers/gpu/drm/amd/amdgpu/amdgpu_ualink.h:AMDGPU_UALINK_NODE_STATE`）：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_ualink.h:79-84
enum AMDGPU_UALINK_NODE_STATE {
	AMDGPU_UALINK_NODE_NOT_READY		= 0,
	AMDGPU_UALINK_NODE_PENDING		= 1,
	AMDGPU_UALINK_NODE_READY		= 2,
	AMDGPU_UALINK_NODE_TEARDOWN		= 3
};
```

还有一组 NPA 地址的位域定义（`amdgpu_ualink.h:AMDGPU_UALINK_NPA_ADDR_GPUID_SHIFT`）——比如
`AMDGPU_UALINK_NPA_ADDR_GPUID_MASK` 是「GPU ID 藏在 NPA 地址的第 29–38 位」，
`AMDGPU_UALINK_NPA_ADDR_RANGE_RESERVED` 是「第 9 位保留」。

**这一节为什么值得单写？** 因为它把「开放 vs 专有」这个问题从**驱动代码**
推到了**硬件互联**这一层。前面的所有讨论都是「谁写内核模块」，而 UALink

问的是「卡与卡之间的协议由谁定义」。这个问题上，两边都在往开放靠——
NVIDIA 参与了 UALink 联盟（**树外事实**），而 XCP 的推动方 AMD 把参考
实现放进了树里（`drivers/gpu/drm/amd/amdxcp/`）。

`amdxcp` 这个目录本身很小——只有三个文件（`amdgpu_xcp_drv.c` 163 行、
`amdgpu_xcp_drv.h` 30 行、`Makefile` 25 行）。它做的事也很克制
（`drivers/gpu/drm/amd/amdxcp/amdgpu_xcp_drv.c:amdgpu_xcp_driver`）：

```c
// drivers/gpu/drm/amd/amdxcp/amdgpu_xcp_drv.c:41-46
static const struct drm_driver amdgpu_xcp_driver = {
	.driver_features = DRIVER_GEM | DRIVER_RENDER,
	.name = "amdgpu_xcp_drv",
	.major = 1,
	.minor = 0,
};
```

**注意它跟 amdgpu 本身是两个独立的 `drm_driver`。** 一个 XCP 分区在
内核里是**一个独立的 DRM 设备**——有自己的 file_operations、自己的
minor 节点、自己的 GEM 命名空间。分区之间因此天然互相隔离：
每个分区看到的是自己的显存，不是整张卡的。

这跟 12.6.8 讲的 KFD 是配套的——`kgd2kfd_shared_resources` 里那个
`num_xcp_per_mem_partition` 字段（`amdgpu_xcp.h:amdgpu_xcp_mgr`）就是用来
告诉 KFD「每个 XCP 分区能分到多少显存」的。**分区切分直接影响
用户态能申请到的显存上限**，这是 XCP 和 ROCm 之间的接缝。

## G5.7 Intel 的两条线：i915 与 xe

### G5.7.1 一个厂商，两套驱动

Intel 是最特殊的：**同一个厂商同时维护两个完整的 GPU 驱动**。

| | i915 | xe |
| --- | --- | --- |
| 目录 | `drivers/gpu/drm/i915/` | `drivers/gpu/drm/xe/` |
| Kconfig | `drivers/gpu/drm/i915/Kconfig:DRM_I915` | `drivers/gpu/drm/xe/Kconfig` `config DRM_XE` |
| 覆盖 | 所有集成显卡（除极早期型号） | 部分「未来」的 GFX 卡；TGL/ADL/DG2 等已支持平台在 xe 下用于**原型开发** |
| 语言 | C | C（大量使用新内核 C API） |
| PCI 驱动 | `drivers/gpu/drm/i915/i915_pci.c:i915_pci_driver` | `drivers/gpu/drm/xe/xe_pci.c:xe_pci_driver` |

两边都注册成标准 `pci_driver`：

```c
// drivers/gpu/drm/i915/i915_pci.c:1030-1037
static struct pci_driver i915_pci_driver = {
	.name = DRIVER_NAME,
	.id_table = pciidlist,
	.probe = i915_pci_probe,
	.remove = i915_pci_remove,
	.shutdown = i915_pci_shutdown,
	.driver.pm = &i915_pm_ops,
};
```

```c
// drivers/gpu/drm/xe/xe_pci.c:1492-1503
static struct pci_driver xe_pci_driver = {
	.name = DRIVER_NAME,
	.id_table = pciidlist,
	.probe = xe_pci_probe,
	.remove = xe_pci_remove,
	.shutdown = xe_pci_shutdown,
	.sriov_configure = xe_pci_sriov_configure,
	.err_handler = &xe_pci_error_handlers,
#ifdef CONFIG_PM_SLEEP
	.driver.pm = &xe_pm_ops,
#endif
};
```

### G5.7.2 为什么并存：代码里的答案

**这是本文里最需要「以源码为准」的一节**，因为流传最广的说法是「xe 是 i915 的
继任者，xe 成熟后 i915 就会消失」。树里的证据比这个说法复杂。

**证据一：两边都指向同一套显示子系统。**

`Documentation/gpu/i915.rst:i915`：

> The display, or :ref:`drm-kms`, support for drm/i915 is provided by
> :ref:`drm/intel-display`, and shared with :ref:`drm/xe <drm/xe>`.

`Documentation/gpu/xe/index.rst:Intel`：

> The display, or :ref:`drm-kms`, support for drm/xe is provided by
> :ref:`drm/intel-display`, and shared with :ref:`drm/i915 <drm/i915>`.

**显示部分早就抽出来了**（`drivers/gpu/drm/display/`），两个驱动共用。
所以「两套驱动」不是从零开始各写一遍，而是**渲染/计算部分分叉，显示部分共用**。

**证据二：xe 自己说它现在处于「原型」阶段。**

`Documentation/gpu/xe/index.rst:Intel`：

> The drm/xe driver supports some future GFX cards with rendering, display,
> compute and media. Support for currently available platforms like TGL, ADL,
> DG2, etc is provided to prototype the driver.

**「prototype the driver」** —— xe 在已上市平台上跑，是为了**开发**，
不是要替换 i915。

**证据三：两边互为「屏蔽」，用 force_probe 实现。**

`drivers/gpu/drm/xe/xe_pci.c:xe_pci_probe`：

```c
// drivers/gpu/drm/xe/xe_pci.c:1161-1171
	if (desc->require_force_probe && !id_forced(pdev->device)) {
		dev_info(&pdev->dev,
			 "Your graphics device %04x is not officially supported\n"
			 "by xe driver in this kernel version. To force Xe probe,\n"
			 "use xe.force_probe='%04x' and i915.force_probe='!%04x'\n"
			 "module parameters or CONFIG_DRM_XE_FORCE_PROBE='%04x' and\n"
			 "CONFIG_DRM_I915_FORCE_PROBE='!%04x' configuration options.\n",
			 pdev->device, pdev->device, pdev->device,
			 pdev->device, pdev->device);
		return -ENODEV;
	}
```

**注意那两条指令必须成对使用**：要让 xe 接管一块卡，
得同时 `xe.force_probe='XXXX'` **和** `i915.force_probe='!XXXX'`。
反过来也一样。这是**在设备级别做互斥**的做法，比「编译时二选一」灵活得多，
也正是同一台机器上需要「先试 i915，不行再试 xe」这种策略的基础。

`desc->require_force_probe` 这个字段在设备表里大量出现
（`drivers/gpu/drm/xe/xe_pci.c:tgl_desc`、`rkl_desc`、`adl_s_desc`、`adl_p_desc`、`adl_n_desc`、`dg1_desc`、
`DG2_FEATURES`）——**每个「尚未正式支持」的
平台都带这个标记**。

Kconfig 里两边的说明是对称的（`drivers/gpu/drm/i915/Kconfig:DRM_I915_FORCE_PROBE` 和
`drivers/gpu/drm/xe/Kconfig:DRM_XE_FORCE_PROBE`）。i915 那边还多一句警告
（同上）：

> Force probing an unsupported device taints the kernel. It is recommended to
> upgrade to a kernel version with proper support as soon as it is
> available.

**force_probe 会给内核打污点**，但打的是 `TAINT_USER` 而不是
`TAINT_FORCED_MODULE`（`drivers/gpu/drm/i915/i915_pci.c:i915_pci_probe`：

```c
// drivers/gpu/drm/i915/i915_pci.c:982-986
	if (intel_info->require_force_probe) {
		dev_info(&pdev->dev, "Force probing unsupported Device ID %04x, tainting kernel\n",
				pdev->device);
		add_taint(TAINT_USER, LOCKDEP_STILL_OK);
	}
```

`TAINT_FORCED_MODULE` 是另一条路——那是 `insmod -f` 强塞模块时
`try_to_force_load()` 打的（`kernel/module/main.c:try_to_force_load`）。

和 GPU 驱动的 force_probe 不是一回事。xe 那边的 force_probe
（`drivers/gpu/drm/xe/xe_pci.c:xe_pci_probe`）**不打污点**，
只是 `dev_info` 提示一句——两边在这一步上并不对称。

**证据四：两边共用同一批固件。**

`drivers/gpu/drm/xe/xe_uc_fw.c:XE_GUC_FIRMWARE_DEFS`：

```c
// drivers/gpu/drm/xe/xe_uc_fw.c:122-125
	fw_def(METEORLAKE,	GT_TYPE_ANY,	major_ver(i915,	guc,	mtl,	70, 53, 0))	\
	fw_def(DG2,		GT_TYPE_ANY,	major_ver(i915,	guc,	dg2,	70, 53, 0))	\
	fw_def(DG1,		GT_TYPE_ANY,	major_ver(i915,	guc,	dg1,	70, 44, 1))	\
	fw_def(ALDERLAKE_N,	GT_TYPE_ANY,	major_ver(i915,	guc,	tgl,	70, 44, 1))	\
```

注意 `major_ver(i915, guc, mtl, ...)` 里的 **`i915`**——
xe 加载的 GuC/HuC 固件**文件名还是 `i915/` 目录下的**。因为固件是 Intel 硬件
自带的，文件名规范是 Intel 定的，两个驱动都得遵守。

`drivers/gpu/drm/xe/xe_uc_fw.c` 的注释把这件事讲得很清楚：

> 1) Platform officially supported by i915 - using Tigerlake as example.
>    Driver loads the following firmware blobs from disk:
>    	- i915/tgl_guc_<major>.bin
>    	- i915/tgl_huc.bin

而「xe 官方支持的平台」用的是 `xe/` 目录（`drivers/gpu/drm/xe/xe_uc_fw.c`）：

> 3) Platform officially supported by xe and out of force-probe. Using
>    "plat" as a short-name. Except for the different directory, the
>    behavior is the same as (1).

**「除了目录不同，行为一样」** —— 这是「两套驱动但底层机制高度重合」的直接证据。

### G5.7.3 两套的架构差异

| 维度 | i915 | xe |
| --- | --- | --- |
| 核心抽象 | `struct intel_gt`（`drivers/gpu/drm/i915/gt/intel_gt_types.h:intel_gt`）——一个 GT 一个结构体 | `struct xe_gt`（`drivers/gpu/drm/xe/xe_gt_types.h:xe_gt`）——**GT 挂在 tile 下** |
| 多 GT / tile | i915 的多 GT 概念较弱 | xe 显式引入 **tile** 概念，`xe_gt` 里有 `struct xe_tile *tile` 反指针 |
| 调度 | execlists / GuC submission | 新的 `xe_exec_queue` + `xe_gpu_scheduler`（`drivers/gpu/drm/xe/xe_gpu_scheduler.c`） |
| 固件 | GuC / HuC / GSC（`drivers/gpu/drm/i915/gt/uc/`） | GuC / HuC / GSC，且 GSC 有独立的 proxy 机制（`drivers/gpu/drm/xe/xe_gsc_proxy.c`） |

xe 的 GT 结构体开头就体现 tile 化（`drivers/gpu/drm/xe/xe_gt_types.h:xe_gt`）：

```c
// drivers/gpu/drm/xe/xe_gt_types.h:136-143
struct xe_gt {
	/** @tile: Backpointer to GT's tile */
	struct xe_tile *tile;

	/** @info: GT info */
	struct {
		/** @info.type: type of GT */
		enum xe_gt_type type;
```

**为什么要引入 tile？** 因为 Xe 架构（大到 Battlemage/Meteor Lake 之后）
一颗 GPU 上有**多套 GT**，每套 GT 有自己的 MMU、自己的调度域。
i915 时代一个 GT 基本等于一个「可独立调度单元」，
xe 把「tile」（物理上的一组 GT + 共享资源）和「GT」（可独立调度的单元）
明确分开了。

i915 那边 GT 结构体也带了不少状态（`drivers/gpu/drm/i915/gt/intel_gt_types.h:intel_gt`）：

```c
// drivers/gpu/drm/i915/gt/intel_gt_types.h:97-111
struct intel_gt {
	struct drm_i915_private *i915;
	const char *name;
	enum intel_gt_type type;

	struct intel_uncore *uncore;
	struct i915_ggtt *ggtt;

	struct intel_uc uc;
	struct intel_gsc gsc;
	struct intel_wopcm wopcm;

	struct {
		/* Serialize global tlb invalidations */
		struct mutex invalidate_lock;
```

`intel_uc uc` 是微控制器（GuC/HuC）的容器，`gsc` 是 GSC（GuC 的继任者，
跑在 Intel 自己的 CPU 核上）。

### G5.7.4 目录组织：i915 的「按代号分文件」

i915 的 `gt/` 目录有 164 个条目（161 个 `.c`/`.h` 加 4 个子目录），
命名风格是**按芯片代号**：

```
drivers/gpu/drm/i915/gt/gen2_engine_cs.c
drivers/gpu/drm/i915/gt/gen6_engine_cs.c
drivers/gpu/drm/i915/gt/gen6_ppgtt.c
drivers/gpu/drm/i915/gt/gen7_renderclear.c
drivers/gpu/drm/i915/gt/gen7_renderstate.c
drivers/gpu/drm/i915/gt/gen8_engine_cs.c
drivers/gpu/drm/i915/gt/gen8_ppgtt.c
drivers/gpu/drm/i915/gt/gen8_renderstate.c
drivers/gpu/drm/i915/gt/gen9_renderstate.c
```

`gen2` ~ `gen9` 是 Intel 的「第 N 代」内部代号（不是市场代号）。
而需要「按市场代号分」的东西（寄存器定义、固件加载）放进了
`drivers/gpu/drm/i915/gt/uc/`（GuC/HuC/GSC，57 个文件）。

**三种命名风格并存的例子**：

| 驱动 | 命名依据 | 例子 |
| --- | --- | --- |
| nouveau | **NVIDIA 硬件类号** | `nouveau_bo5039.c`（类 `0x5039`） |
| amdgpu | **IP block + 版本** | `gfx_v9_0.c`、`gc_10_1_0_offset.h` |
| i915 | **芯片代号** | `gen7_renderstate.c` |

有意思的是 amdgpu 同时用了两套命名：驱动组件按 `<功能>_v<版本>`
（`gfx_v9_0.c`），寄存器按 `<ip>_<major>_<minor>_<sub>`（`gc_10_1_0_offset.h`）。
**同一代芯片上，IP 版本和芯片代号不是一一对应的** —— 这正是 amdgpu 必须
用 discovery 机制从固件读出版本的原因。

### G5.7.5 固件这件事：GuC、HuC、GSC 与「版本匹配」

Intel 的固件是理解 i915 与 xe 关系的关键一环——**两套驱动跑在同一批固件上，
但对固件版本的要求不一样**。

**i915 侧**，固件类型是个三选一的枚举（`drivers/gpu/drm/i915/gt/uc/intel_uc_fw.h:intel_uc_fw_type`）：

```c
// drivers/gpu/drm/i915/gt/uc/intel_uc_fw.h:62-67
enum intel_uc_fw_type {
	INTEL_UC_FW_TYPE_GUC = 0,
	INTEL_UC_FW_TYPE_HUC,
	INTEL_UC_FW_TYPE_GSC,
};
#define INTEL_UC_FW_NUM_TYPES 3
```

- **GuC**（Graphics Micro Controller）——负责调度与中断分发，是 Intel 从
  Broadwell 时代开始引入的「固件接管调度」方案的关键。
- **HuC**（Hardware Micro Controller）——负责视频解码相关工作。
- **GSC**（Global System Controller）——更新一代的控制器，Meteor Lake 之后
  取代 GuC/HuC 的部分职责。

驱动在加载固件时会打印版本（`drivers/gpu/drm/i915/gt/uc/intel_uc.c:intel_gt`）：

```c
// drivers/gpu/drm/i915/gt/uc/intel_uc.c:430-437
static void print_fw_ver(struct intel_gt *gt, struct intel_uc_fw *fw)
{
	gt_info(gt, "%s firmware %s version %u.%u.%u\n",
		intel_uc_fw_type_repr(fw->type), fw->file_selected.path,
		fw->file_selected.ver.major,
		fw->file_selected.ver.minor,
		fw->file_selected.ver.patch);
}
```

你在 `dmesg` 里看到的 `GuC firmware i915/mtl_guc_70.53.0.bin version 70.53.0`
就是这一行。类型名 `GuC`/`HuC`/`GSC` 来自
`intel_uc_fw_type_repr`（`drivers/gpu/drm/i915/gt/uc/intel_uc_fw.h:intel_uc_fw_type_repr`）。

**xe 侧**的做法有一个关键区别：**匹配「兼容性版本」而不是「发布版本」**
（`drivers/gpu/drm/xe/xe_uc_fw.c:XE_HUC_FIRMWARE_DEFS`）：

```c
// drivers/gpu/drm/xe/xe_uc_fw.c:142-147
/* for the GSC FW we match the compatibility version and not the release one */
#define XE_GSC_FIRMWARE_DEFS(fw_def, major_ver)		\
	fw_def(NOVALAKE_S,	GT_TYPE_ANY,	major_ver(xe,	gsc,	nvl,	108, 1, 0))	\
	fw_def(PANTHERLAKE,	GT_TYPE_ANY,	major_ver(xe,	gsc,	ptl,	105, 1, 0))	\
	fw_def(LUNARLAKE,	GT_TYPE_ANY,	major_ver(xe,	gsc,	lnl,	104, 1, 0))	\
	fw_def(METEORLAKE,	GT_TYPE_ANY,	major_ver(i915,	gsc,	mtl,	102, 1, 0))
```

「compatibility version」这个概念在 xe 的类型定义里是显式的
（`drivers/gpu/drm/xe/xe_uc_fw_types.h:xe_uc_fw_version_types`）：

```c
// drivers/gpu/drm/xe/xe_uc_fw_types.h:80-84
enum xe_uc_fw_version_types {
	XE_UC_FW_VER_RELEASE,
	XE_UC_FW_VER_COMPATIBILITY,
	XE_UC_FW_VER_TYPE_COUNT
};
```

**为什么固件要有两个版本号？** 因为固件是**硬件的 ABI**，它的「发布版本」
随每次构建递增，但**兼容性版本**才是驱动真正关心的——驱动只关心
「这个固件的接口跟我对不对得上」。所以 xe 匹配 compatibility，
i915 那边的 `intel_uc_fw.h:intel_uc_fw_ver` 注释解释了同一件事：

> Originally, the driver required an exact match major/minor/patch firmware
> file and only supported that one version for any given platform.

——最早 i915 要求**完全匹配**，后来放宽了。

注意上表最后一行：`major_ver(i915, gsc, mtl, 102, 1, 0)`——**Meteor Lake 的
GSC 固件还是从 `i915/` 目录加载的**。而 xe 官方支持的平台用 `xe/` 目录。
同一个文件，两个驱动都能用。

还有一层细节：xe 的 GSC 固件是 **CPD（Compressible Payload Decompressor）
格式**，需要解析头才能拿到里面的各个条目。代码在
`drivers/gpu/drm/xe/xe_uc_fw.c:is_cpd_header`：

```c
// drivers/gpu/drm/xe/xe_uc_fw.c:475-475
	return *marker == GSC_CPD_HEADER_MARKER;
```

**这一节的实际价值**：当 Intel 显卡出现「固件加载失败」或者性能异常时，
`dmesg` 里的固件版本行是第一手线索。同一台机器上 i915 和 xe 报的固件版本
**可能不一样**（一个匹配 release、一个匹配 compatibility），
这不是 bug，是两套驱动对固件的要求不同。

## G5.8 怎么选、怎么排

### G5.8.1 生产环境选驱动的现实顺序

按「离手远」到「离手近」排，风险递增、控制力递减：

| 顺序 | 方案 | 适合 | 代价 |
| --- | --- | --- | --- |
| 1 | **发行版默认驱动** | 大多数人；桌面、通用服务器 | 版本可能旧；新硬件可能没支持 |
| 2 | **厂商专有驱动（NVIDIA）/ 发行版打包的第三方版本** | 需要 CUDA / ROCm / 特定厂商特性 | 树外模块；版本耦合；Secure Boot 麻烦 |
| 3 | **从源码编译树内驱动** | 需要打补丁、调试、或跟进尚未发布的内核 | 你得自己维护；内核 ABI 一变就得重编 |
| 4 | **自己移植 / 打厂商补丁到树内** | 极端场景 | 维护成本最高 |

**CUDA 与 ROCm 的版本机制不是一回事**，这个差别值得单独说清楚。

**CUDA 侧**（**树外事实**）：

- CUDA 有自己的版本号（12.x 等），它对应的是**用户态驱动（libcuda）**的版本，
  **不是**内核模块的版本。`nvidia-smi` 顶部那个 "CUDA Version" 说的是
  「这个用户态驱动最高支持到哪个 CUDA 运行时」。
- 内核驱动版本可以比它新或旧，只要 libcuda 与内核模块那对组合是 NVIDIA 发布的
  同一份就行。NVIDIA 的做法是定期发布「驱动 + 对应 CUDA 最低版本」的组合。
- **耦合点在树外**：内核模块和 libcuda 之间的接口是 NVIDIA 私有的
  ioctl 协议，**内核树里没有任何代码定义它**。所以内核无法帮你检查
  「这两个版本配不配得上」——只能靠 NVIDIA 自己在用户态报错。

**ROCm 侧**（**树内事实**，详见 12.6.8）：

- ROCm 的版本跟 amdgpu 的内核驱动版本是**分开**的，但 ROCm 依赖
  amdgpu 暴露的一组特定接口：`amdkfd` 用于 compute、`amdgpu` 用于图形。
- **耦合点在树内**：`amdkfd` 就在内核树里（`drivers/gpu/drm/amd/amdkfd/`），
  它和 amdgpu 编译成**同一个 `.ko`**（`drivers/gpu/drm/amd/amdgpu/Makefile:AMDKFD_FILES`）。
  两边的握手协议是 `kgd2kfd_shared_resources` 这个结构体
  （`drivers/gpu/drm/amd/include/kgd_kfd_interface.h:kgd2kfd_shared_resources`）。
- 所以「发行版自带的 amdgpu 太旧，跑不了新版 ROCm」这个常见问题，
  **根源是可以从树里读出来的**：发行版那个旧模块里的
  `kgd2kfd_shared_resources` 布局和队列语义跟新版 ROCm 用户态库期望的不一样，
  而你**没法只升级 ROCm 的用户态库**——必须连内核模块一起换，
  于是牵扯到 DKMS、内核头文件、Secure Boot 签名这一整套。

把两边放一起对比，**耦合的强弱和位置一目了然**：

| | NVIDIA（CUDA） | AMD（ROCm） |
| --- | --- | --- |
| 内核侧驱动 | 树外 `nvidia.ko`（**树外事实**） | 树内 `amdkfd`，与 amdgpu 同一个 `.ko` |
| 内核/用户态的接口定义 | 在树外，内核无法校验（**树外事实**） | 在树内，`kgd2kfd_shared_resources`（**树内事实**） |
| 升级路径 | 换 `.ko` + 换用户态库，两边一起 | 换 `.ko`（含 KFD），用户态库可后换 |
| 版本配错时的表现 | `nvidia-smi` 报 "couldn't communicate with the NVIDIA driver"（**树外事实**） | ioctl 返回 `EINVAL`，`dmesg` 里有 KFD 的错误 |
| 内核能不能帮你查 | 不能 | 至少 ABI 在树内、可对照源码查 |

> **实践落点**：选 NVIDIA 驱动时，「内核模块 + 用户态库」当成**一个不可拆的
> 整体**下载；选 AMD 时，把「amdgpu 模块版本」和「ROCm 版本」的兼容性
> 当成**同一个问题**的两面——先查 `modinfo amdgpu | grep version`，
> 再查你装的 ROCm 包要求的最低 amdgpu 版本。

### G5.8.2 驱动升级把 GPU 弄挂了的排查顺序

按这个顺序走，每一步都有明确的判据：

**第 0 步：确认是不是模块根本没装上。**

```bash
dmesg | grep -iE 'nvidia|nouveau|amdgpu|i915|xe|drm'
```

关键词与含义：

| dmesg 关键词 | 含义 |
| --- | --- |
| `version magic '...' should be '...'` | 模块的 vermagic 与当前内核不匹配（`kernel/module/main.c:check_modinfo`）——**编译时内核版本不对** |
| `module license taints kernel` | `MODULE_LICENSE` 声明成了非 GPL（`kernel/module/main.c:module_augment_kernel_taints`） |
| `Key was rejected by service` / `invalid signature` | 模块签名校验失败（`kernel/module/signing.c:module_sig_check`）——**Secure Boot 问题** |
| `NVRM: Xid` | NVIDIA 专有驱动的 GPU 错误（**树外事实**） |
| `amdgpu: ... failed` | amdgpu 探测失败 |
| `nouveau ... NOUVEAU: ...` | nouveau 的调试输出（`drivers/gpu/drm/nouveau/Kconfig:NOUVEAU_DEBUG` 控制级别） |

**第 1 步：确认模块在不在、签名过没过。**

```bash
lsmod | grep -E 'nvidia|nouveau|amdgpu|i915|xe'
modinfo nvidia | grep -E 'vermagic|signer|sig_key'
```

`modinfo` 的 `vermagic` 必须与 `uname -r` 对得上（构成见
`include/linux/vermagic.h:VERMAGIC_STRING`）。

**第 2 步（NVIDIA 专有驱动专属）：确认三个版本号。**

```bash
cat /proc/driver/nvidia/version   # 内核模块版本（树外接口）
nvidia-smi                         # 用户态驱动 + 看到的 GPU 状态
```

**这两行必须来自同一次发布**。混搭的典型症状是
`nvidia-smi` 报 "NVIDIA-SMI has failed because it couldn't communicate with the
NVIDIA driver"。

**第 3 步：确认设备到底绑给了谁。**

```bash
lspci -k | grep -A 3 -i 'vga\|3d\|display'
```

输出里的 `Kernel driver in use:` 才是**真正在管这块卡的那个**。
`Kernel modules:` 那行列的是**所有匹配的候选**——它经常同时列 nouveau 和 nvidia，
但只有前者是 in use。

**第 4 步：看 Secure Boot 和模块签名。**

```bash
mokutil --sb-state                    # Secure Boot 是否开启
dmesg | grep -iE 'lockdown|signature|key'
```

树里的机制：`CONFIG_MODULE_SIG`（`kernel/module/Kconfig:MODULE_SIG`）打开后，
模块必须签名才能加载；`CONFIG_MODULE_SIG_FORCE`（`kernel/module/Kconfig:MODULE_SIG_FORCE`）
更进一步，**无签名模块一律拒绝**。

检查发生在
`kernel/module/signing.c:module_sig_check` 的 `module_sig_check`，在
`kernel/module/main.c:load_module` 被调用——**先做签名检查，再做 ELF 合法性检查**。

注释说得很清楚这是为了「最小化损坏模块在签名检查前造成问题的机会」
（`kernel/module/main.c:load_module`）。

**Secure Boot 开着时，NVIDIA 专有驱动必须用 NVIDIA 签名的 DKMS 包，
或者你自己用受信任密钥（MOK）签。** 这是树外事实，但内核侧的机制是树内的。

**第 5 步：清干净重来。**

驱动冲突最常见的形态是「旧的还在，新的是新的，两个都想绑」。
先卸载再装：

```bash
sudo modprobe -r nvidia nvidia_modeset nvidia_uvm nvidia_drm 2>/dev/null
sudo modprobe nvidia
```

如果卸载失败，多半是有进程还持有 `/dev/nvidia*`（**树外事实**）：

```bash
sudo fuser -v /dev/nvidia*
sudo lsof /dev/nvidia* | head
```

**第 6 步：树内驱动的额外检查。**

| 症状 | 先看哪里 |
| --- | --- |
| 设备节点没出来 | `dmesg \| grep -i drm`，看 `drm_dev_register` 有没有跑 |
| 节点出来了但 `glxinfo` 报错 | `/sys/kernel/debug/dri/` 下的日志（`drivers/gpu/drm/drm_debugfs.c:drm_debugfs_dev_init`） |
| 多卡只认一张 | `cat /sys/class/drm/card*/device/uevent` 看每张卡的绑定 |
| amdgpu 显存识别错 | `dmesg \| grep -i "Detected VRAM"`（`amdgpu_object.c:amdgpu_bo_init`） |

## G5.9 动手：盘清「现在到底是谁在管这块卡」

这一节全是**能在自己机器上立刻跑**的命令。按顺序跑，每一步的结果都指向下一步。

### G5.9.1 第一层：PCI 层面

```bash
# 列出所有显示类设备，以及各自绑定的内核驱动
lspci -k | grep -A 3 -iE 'VGA compatible|3D controller|Display controller'
```

输出长这样（**树外事实**，示例）：

```
01:00.0 VGA compatible controller: NVIDIA Corporation TU117 [GeForce GTX 1750]
        Kernel driver in use: nvidia
        Kernel modules: nvidia, nouveau
        Kernel driver in use: nouveau
```

**关键**：看 `Kernel driver in use:`，`Kernel modules:` 那行只是候选。

更直接的：

```bash
# 每张卡的 uevent 里有 DRIVER= 字段
cat /sys/class/drm/card*/device/uevent
```

`uevent` 里的 `DRIVER=` 就是当前绑定的驱动名。
（这个 uevent 由 `drivers/pci/pci-driver.c:pci_uevent` 的 `pci_uevent` 生成，
它会填 `PCI_SLOT_NAME`、`MODALIAS`、`PCI_ID` 等。）

### G5.9.2 第二层：sysfs 的 driver 软链接

```bash
# PCI 设备的 driver 软链接，指向 /sys/bus/pci/drivers/<name>
readlink -f /sys/bus/pci/devices/0000:01:00.0/driver
```

输出 `/sys/bus/pci/drivers/nvidia` 或 `/sys/bus/pci/drivers/nouveau` 或
`.../amdgpu` 或 `.../i915` 或 `.../xe`。

**这个软链接是「谁在管这块卡」的权威答案**——比 `lspci -k` 更底层、更可靠。

顺带看绑定是谁：

```bash
ls -l /sys/bus/pci/devices/0000:01:00.0/driver_override
cat /sys/bus/pci/devices/0000:01:00.0/driver_override
```

> 空的表示没设 override。设置方法：
> `echo nouveau | sudo tee /sys/bus/pci/devices/0000:01:00.0/driver_override`
> 清空：写空字符串。
> 机制在 `include/linux/device.h:device_match_driver_override` 的 `device_match_driver_override`。

### G5.9.3 第三层：模块层

```bash
lsmod | grep -E 'nvidia|nouveau|amdgpu|i915|xe|nova'
```

```bash
# 模块的版本与签名信息
modinfo nvidia | grep -E '^(filename|version|license|vermagic|signer|sig_key)'
```

对树内模块，`vermagic` 一定和 `uname -r` 一致——因为它们是同一次内核构建产出的。

### G5.9.4 第四层：设备节点

```bash
# DRM 路线（树内）
ls -l /dev/dri/
# card0 -> 渲染节点, card0 是主节点, renderD128 是渲染节点

# NVIDIA 专有驱动（树外）
ls -l /dev/nvidia*
# /dev/nvidiactl  /dev/nvidia0  /dev/nvidia-uvm  /dev/nvidia-caps
```

**两种形态的设备节点完全不同**，这是最快的判别方式：
看到 `/dev/dri/renderD128` 就是树内 DRM 路线；
看到 `/dev/nvidia0` 而没有 `/dev/dri/card0` 就是树外专有驱动。

如果**同时**看到两组，说明有冲突（或者专有驱动装了 `nvidia-drm` 组件——
树外事实）。

### G5.9.5 第五层：内核模块版本信息

```bash
# 树内模块：通过 sysfs 拿
cat /sys/module/nouveau/version 2>/dev/null
cat /sys/module/amdgpu/version 2>/dev/null
cat /sys/module/i915/version 2>/dev/null
cat /sys/module/xe/version 2>/dev/null

# 树外的专有模块：走它自己的 procfs
cat /proc/driver/nvidia/version
```

> 树内的模块版本属性来自 `MODULE_VERSION()` 宏
> （`include/linux/module.h:MODULE_VERSION`），它把版本串写进 `.modinfo` 段，
> 内核再通过 `modinfo_version` 这个 modinfo 属性暴露成
> `/sys/module/<name>/version`（`kernel/module/main.c:MODINFO_ATTR`、`kernel/module/main.c:modinfo_attrs`）。

### G5.9.6 第六层：DRM 的 debugfs

```bash
# 树内 DRM 驱动的调试信息在这
ls /sys/kernel/debug/dri/
# 里面是 card0 / card1 / renderD128 等，每个下面是该设备的 debugfs 节点

mount | grep debugfs   # 没挂就先挂
sudo mount -t debugfs none /sys/kernel/debug
```

每个设备目录里的内容因驱动而异。通用入口在
`drivers/gpu/drm/drm_debugfs.c:drm_debugfs_create_files` 的 `drm_debugfs_create_files`。

**DRM 的调试分类**（`DRM_UT_CORE`、`DRM_UT_DRIVER` 等）可以按类过滤：

```bash
# 内核命令行加 drm.debug=0x1ff 能打开更多日志
dmesg | grep -i drm
```

`drm_debugfs_init_root`（`drm_debugfs.c:drm_debugfs_init_root`）创建了两个根目录：
`dri/` 给普通 DRM 设备，`accel/` 给 compute accel 设备——
分流依据是 `DRIVER_COMPUTE_ACCEL` 标志（`drm_debugfs.c:drm_debugfs_dev_init`）。

### G5.9.7 第七层：加速器与计算栈（不是显卡的那些设备）

如果这台机器上有 NPU 或 AI 加速卡，**它们不会出现在 `/dev/dri/` 下**——
走的是 `accel` 那一支（见 12.2.1）：

```bash
# 计算加速器节点
ls -l /dev/accel/
# accel0 accel1 ...

# 加速器的 debugfs 在另一个根目录
ls /sys/kernel/debug/accel/
```

**看到 `/dev/accel/accel0` 而不是 `/dev/dri/renderD128`，说明那不是显卡。**
对应的模块在树里是这六个之一：

```bash
lsmod | grep -E 'amdxdna|intel_vpu|habanalabs|ethosu|qaic|rocket'
```

AMD 的 ROCm 计算栈还要单独看一眼（12.6.8）：

```bash
# KFD 的字符设备——ROCm 用户态就是通过它跟内核说话
ls -l /dev/kfd

# amdkfd 不是独立模块，它是 amdgpu 的一部分
lsmod | grep amdgpu

# AMD 版的拓扑发现
ls /sys/class/kfd/kfd/topology/
# nodes/ mem_banks/ caches/ io_links/ p2p_links/
```

XCP 分区（12.6.9）的信息在 amdgpu 的 sysfs 下：

```bash
# XCP 分区数与模式
find /sys/bus/pci/drivers/amdgpu/ -name '*xcp*' 2>/dev/null
```

### G5.9.8 一份完整的「现状盘点」脚本

把上面几层串起来：

```bash
#!/bin/sh
# gpu-status.sh —— 盘清这台机器上的 GPU 现状
echo "=== 内核 ==="
uname -r

echo
echo "=== PCI 显示设备与绑定 ==="
lspci -k | grep -A 3 -iE 'VGA compatible|3D controller|Display controller'

echo
echo "=== 每张卡的 uevent（含 DRIVER=） ==="
for f in /sys/class/drm/card*/device/uevent; do
    [ -e "$f" ] || continue
    echo "--- $f"
    grep -E 'DRIVER=|PCI_ID=|PCI_SLOT_NAME=' "$f"
done

echo
echo "=== PCI driver 软链接 ==="
for d in /sys/bus/pci/devices/*/; do
    [ -e "$d/driver" ] || continue
    case "$(cat "$d/class" 2>/dev/null)" in
        0x03*) printf '%s -> %s\n' "${d%/}" "$(basename "$(readlink -f "$d/driver")")" ;;
    esac
done

echo
echo "=== 已加载模块 ==="
lsmod | grep -E 'nvidia|nouveau|amdgpu|i915|xe|nova'

echo
echo "=== NVIDIA 专有驱动版本（若在用） ==="
cat /proc/driver/nvidia/version 2>/dev/null || echo "(无)"

echo
echo "=== DRM 设备节点 ==="
ls -l /dev/dri/ 2>/dev/null || echo "(无)"
ls -l /dev/nvidia* 2>/dev/null || true

echo
echo "=== 计算加速器节点（不是显卡） ==="
ls -l /dev/accel/ 2>/dev/null || echo "(无)"
ls -l /dev/kfd 2>/dev/null || true

echo
echo "=== DRM debugfs ==="
ls /sys/kernel/debug/dri/ 2>/dev/null || echo "(debugfs 未挂载)"
ls /sys/kernel/debug/accel/ 2>/dev/null || true

echo
echo "=== 模块 vermagic 对照 ==="
for m in nvidia nouveau amdgpu i915 xe; do
    modinfo "$m" 2>/dev/null | grep -q . && \
      printf '%-8s %s\n' "$m" "$(modinfo "$m" 2>/dev/null | grep '^vermagic' | cut -d' ' -f2)"
done
echo "内核要求: $(uname -r)"
```

### G5.9.9 场景对照：看到什么该往哪查

| 你看到什么 | 结论 | 下一步 |
| --- | --- | --- |
| `lspci -k` 显示 `nvidia` in use，且有 `/dev/nvidia0` | 树外专有驱动在管 | `cat /proc/driver/nvidia/version` + `nvidia-smi` 对版本 |
| `lspci -k` 显示 `nouveau` in use，有 `/dev/dri/card0` | 树内 nouveau | 查 `Documentation/gpu/nouveau.rst`；需要新卡特性就考虑专有驱动 |
| `amdgpu` in use，`dmesg` 有 `Detected VRAM RAM=...M` | 树内 amdgpu 正常 | 显存识别错就查 `amdgpu_vram_mgr.c` 路径 |
| `i915` in use | 树内 i915 | 想试 xe 就用 `i915.force_probe='!XXXX'` + `xe.force_probe='XXXX'` |
| `xe` in use 但 `dmesg` 说 "not officially supported" | 你是 force_probe 上去的 | 内核已被污点；`xe.force_probe` 加 `i915.force_probe='!XXXX'` |
| 什么都没有 | 驱动没绑上 | `dmesg \| grep -i drm`；查 vermagic / 签名 / Secure Boot |
| `version magic '...' should be '...'` | 模块为别的内核编译 | 换匹配内核的模块，或用 DKMS 重编 |
| 有 `/dev/accel/accel0` 但没有 `/dev/dri/` | 这不是显卡，是 NPU/AI 加速卡（12.2.1） | `lsmod \| grep -E 'amdxdna\|intel_vpu\|habanalabs'` |
| 有 `/dev/kfd`，但 `lsmod` 里找不到 `amdkfd` | 正常——KFD 是 amdgpu 模块的一部分（12.6.8） | `modinfo amdgpu` 看版本；查 ROCm 用户态的版本要求 |
| ROCm 作业报 ioctl 错误但模块在 | 发行版的 amdgpu 太旧，KFD 握手 ABI 不匹配（12.8.1） | 升级整个 amdgpu 模块（含 KFD），不是只升 ROCm 用户态 |
| `nvidia-smi` 说 "couldn't communicate with the NVIDIA driver" | 内核模块与 libcuda 版本不匹配（**树外事实**） | 两个版本必须来自同一次发布；见 12.3 |
| `Key was rejected by service` | 签名校验失败 | Secure Boot / MOK / 用厂商签名的包 |

## G5.10 小结

这一章是整个「驱动模块 + GPU 驱动」两阶段的收束。三句话：

1. **同一个 Linux 上，GPU 驱动有两条路线**：走内核 DRM 框架的开源驱动
   （amdgpu / radeon / i915 / xe / nouveau），和厂商闭源模块（NVIDIA 的 nvidia.ko）。
   内核对两者一视同仁——都注册成 `pci_driver`，都要过 vermagic 和签名检查
   （`kernel/module/main.c:check_modinfo`、`kernel/module/signing.c:module_sig_check`）。
   分叉点在 `pci_match_device`（`drivers/pci/pci-driver.c:pci_match_device`），
   分叉之后用户态出口完全不同（`/dev/dri/*` vs `/dev/nvidia*`）。

2. **树内看 NVIDIA 的开源化，有三样东西**：nouveau（树内，已接 GSP，
   `drivers/gpu/drm/nouveau/nvkm/subdev/gsp/rm/r535/` 和 `r570/`）、
   Open GPU Kernel Modules（树外，但树内代码直接引用它的头文件，
   `drivers/gpu/drm/nouveau/nvkm/subdev/gsp/rm/r535/rpc.c:GSP_MSG_MAX_SIZE`）、
   以及这棵树里刚出现的 **nova / nova-core**（树内，Rust，两级 auxiliary bus 架构，
   `drivers/gpu/nova-core/`、`drivers/gpu/drm/nova/`，Kconfig 明说「work in progress」）。

3. **不同厂商的组织风格差异巨大，而且各有道理**：
   nouveau 按 **NVIDIA 硬件类号**分文件（`nouveau_bo5039.c` = 类 `0x5039`，
   分发表在 `nouveau_bo.c:nouveau_bo_move_init`）；
   amdgpu 按 **IP block + 版本**分（`gfx_v9_0.c`，寄存器在
   `drivers/gpu/drm/amd/include/asic_reg/<ip>/`，靠固件 discovery
   报出版本，解析结果填进 `adev->ip_versions`（`amdgpu_discovery.c:amdgpu_discovery_reg_base_init`）；
   i915 按**芯片代号**分（`gen7_renderstate.c`）。
   看驱动代码前先搞清它按什么分，能省很多搜索时间。

4. **「树内 vs 树外」在计算栈上被 AMD 打破了一半**：`amdkfd`（ROCm 的内核侧）
   **就在树里**（`drivers/gpu/drm/amd/amdkfd/`），而且和 amdgpu 编译成同一个
   `.ko`（`drivers/gpu/drm/amd/amdgpu/Makefile:AMDKFD_FILES`）。所以
   「发行版 amdgpu 太旧跑不了新版 ROCm」不是玄学——是 KFD 握手结构体
   `kgd2kfd_shared_resources`（`kgd_kfd_interface.h:kgd2kfd_shared_resources`）的 ABI 变了，
   而你没法只升级用户态。NVIDIA 那边则相反：CUDA 的内核/用户态接口
   **完全在树外**（**树外事实**），内核连检查都做不到。

5. **还有一条常被忽略的树内路线**：`drivers/accel/` 的 DRM_ACCEL 框架
   （`drivers/accel/Kconfig:DRM_ACCEL`）。NPU、AI 加速卡复用 DRM 的 GEM / syncobj /
   scheduler 基础设施，但拿**自己的 major 号 261**（`include/drm/drm_accel.h:ACCEL_MAJOR`）
   和**自己的节点名 `/dev/accel/accelN`**。内核还专门禁止一个驱动
   同时是加速器和图形驱动（`drivers/gpu/drm/drm_drv.c:drm_dev_init`）。
   在机器上排查时，**看到 `/dev/accel/` 就要意识到那不是显卡**。

## G5.11 v7.4 变化对照表

网上讲 GPU 驱动的文章大多基于 5.x / 6.x，甚至基于更早的 4.x。这棵树是
**v7.4.0-rc3**，下面这些说法**已经不成立**：

| 老文章里的说法 | 这棵树里的实际情况 |
| --- | --- |
| nouveau 有 `nouveau_abi16.c` 里的 `nvkm_abi16` 类 | 只有 `struct nouveau_abi16`（`drivers/gpu/drm/nouveau/nouveau_abi16.h:nouveau_abi16`）；**没有任何叫 NVK 的东西**（树内零命中） |
| nouveau 有 `nouveau_chan_init` / `nouveau_chan_alloc` | 是 `nouveau_channel_init`（`nouveau_chan.c:nouveau_channel_init`）/ `nouveau_channel_new`（`nouveau_chan.c:nouveau_channel_new`） |
| nouveau 有 `nouveau_fence_init` / `nouveau_fence_wait_ioctl` | 是 `nouveau_fence_create`（`nouveau_fence.c:nouveau_fence_create`）/ `nouveau_fence_wait`（`nouveau_fence.c:nouveau_fence_wait`） |
| nouveau 有 `nv04_bo_driver` / `nv50_bo_driver` | 都没了；现在是 `nouveau_bo.c:nouveau_bo_move_init` 的静态分发表 + `nouveau_bo.c:ttm_device_funcs` 的 `ttm_device_funcs` |
| nouveau 的 `nouveau_bo*.c` 里有注释解释编号 | **没有**。编号是 NVIDIA 硬件类号，含义在上面那张表里 |
| amdgpu 寄存器在 `asic_reg/ip_blocks/<ip>/` | **没有 `ip_blocks/` 这一层**。是 `drivers/gpu/drm/amd/include/asic_reg/<ip>/`（39 个目录） |
| amdgpu 有 `asic_reg.h`、`AMDGPU_ASICIP`、`ASICREG` 宏 | 都没有。寄存器访问宏在 `drivers/gpu/drm/amd/amdgpu/soc15_common.h:RREG32_SOC15`（`RREG32_SOC15`） |
| amdgpu 有 `amdgpu_discovery_setasic` / 一个叫 `amdgpu_gfx_init` 的初始化函数 | 是 `amdgpu_discovery_set_ip_blocks`（`amdgpu_discovery.c:amdgpu_discovery_set_ip_blocks`）；GFX 的挂载在 `amdgpu_discovery_set_gc_ip_blocks`。树里的 `amdgpu_gfx_*` 只是 `amdgpu_gfx.h:amdgpu_gfx_init_spm_golden` 那种调用 ops 的宏 |
| amdgpu 有 `soc16.c` | 没有。soc 文件是 `soc15.c`、`soc21.c`、`soc24.c`、`soc_v1_0.c`、`vi.c` |
| amdgpu 有 `CHIP_ALDER_BARAN` | 是 **`CHIP_ALDEBARAN`**（`include/drm/amd_asic_type.h:amd_asic_type`） |
| amdgpu 有 `struct amdgpu_ip_desc` | 是 `struct amdgpu_ip_block_version`（`amdgpu_ip.h:amdgpu_ip_block_version`）+ `enum amd_ip_block_type`（`amd_shared.h:amd_ip_block_type`） |
| amdgpu 的 `amdgpu_sched_run_job` 是调度入口 | 它只是个 tracepoint 名（`drivers/gpu/drm/amd/amdgpu/amdgpu_trace.h:amdgpu_job`）；真正的调度入口是 `drivers/gpu/drm/amd/amdgpu/amdgpu_job.c` 里的 `.run_job = amdgpu_job_run` |
| NVIDIA 只有 nouveau 和闭源驱动两个选项 | 这棵树里多了 **nova / nova-core**（`drivers/gpu/nova-core/`、`drivers/gpu/drm/nova/`），Rust 写的 GSP 驱动 |
| nouveau 是 C 写的单体 | 分三层：NVIF（ABI）、NVKM（硬件抽象）、DRM（框架接入），编译进**同一个** `nouveau.ko`（`drivers/gpu/drm/nouveau/Kbuild:CONFIG_DRM_NOUVEAU`） |
| ROCm 的内核侧是树外的（AMD 闭源模块） | **在树里**：`drivers/gpu/drm/amd/amdkfd/`，Kconfig 是 `drivers/gpu/drm/amd/amdkfd/Kconfig:HSA_AMD`，且编译进 amdgpu 模块（`drivers/gpu/drm/amd/amdgpu/Makefile:AMDKFD_FILES`）——`lsmod` 里看不到独立的 `amdkfd` |
| ROCm 用的是 `/dev/dri/renderD*` 做计算 | 计算走**另一个字符设备** `/dev/kfd`（`drivers/gpu/drm/amd/amdkfd/kfd_chardev.c:kfd_dev_name`、`drivers/gpu/drm/amd/amdkfd/kfd_chardev.c:kfd_chardev_init`），图形才走 `/dev/dri/` |
| NPU 驱动都是厂商私有的 | 树里有 `drivers/accel/` 框架（`drivers/accel/Kconfig:DRM_ACCEL`）和六个驱动（amdxdna / ivpu / habanalabs / ethosu / qaic / rocket），节点是 `/dev/accel/accelN` |
| DRM 设备节点只有 `cardN` 和 `renderDN` | 还有第三种 `accelN`（`drivers/gpu/drm/drm_sysfs.c:drm_sysfs_minor_alloc`），major 号 261，跟 DRM_MAJOR 分开 |
| `dmesg` 里 GPU 的调试信息都在 `/sys/kernel/debug/dri/` | 加速器在**另一个根目录** `/sys/kernel/debug/accel/`（`drivers/gpu/drm/drm_debugfs.c:drm_debugfs_init_root`） |

**读老文章的心法**：GPU 驱动的**框架层**（DRM、TTM、scheduler）思路还算稳定，
但**每个厂商的实现层改名很频繁**。nouveau 早年是一堆 `nvXX_*.c` 的大文件。

后来拆成 nvkm/nvif 两层；amdgpu 从「按 ASIC 型号」改成「按 IP 版本」；
Intel 从 i915 单一驱动变成 i915 + xe 两套。

**读任何 GPU 驱动代码前，先花十分钟看它的目录结构和 Kconfig**——
那比读函数体更能告诉你「这个驱动是什么年代、什么架构、什么思路」。

## G5.12 下一章

至此「Linux 源码」合集的**驱动模块 + GPU 驱动**两个系列全部结束。

从模块加载（`kernel/module/main.c`）到设备模型（`drivers/base/`）、
PCIe 与 BAR、DRM 框架（`drivers/gpu/drm/`）、显存与页表（TTM / GMMU）、
命令提交与调度（`drm_sched`），最后到这一篇的「多条路线怎么选」。

**读懂一块卡从 PCI 枚举到 GPU 跑起来的完整链路，需要的知识已经闭环了**。

后面如果继续这条线，可以考虑的方向是：

- **沿着中断往下走**：GPU 中断怎么从硬件进到内核（amdgpu 的 IH IP、
  nouveau 的 GSP event、nova 的 GIN tree），再往上怎么唤醒用户态；
- **沿着复位走**：GPU hang 了内核怎么救（amdgpu 的 `amdgpu_ring_soft_recovery`、
  xe 的 device wedging、nouveau 的 channel kill）；
- **沿着内存走**：GPU 的地址空间怎么和 CPU 的地址空间打通
  （IOMMU、`dma_buf`、SVM/UVM 的页表同步机制）。

想动手的话，先跑一遍 12.9.8 的脚本，然后去 `Documentation/gpu/` 翻一翻 ——
`Documentation/gpu/drivers.rst` 是这棵树里所有 GPU 驱动文档的目录页。

`Documentation/gpu/amdgpu/driver-core.rst` 是 amdgpu 架构讲得最清楚的一篇，
`Documentation/gpu/nova/core/interrupts.rst` 则是了解 NVIDIA 新路线的最佳入口。
