---
description: "DRM 框架怎么把 GPU 变成 /dev/dri 下的设备节点，一次 ioctl 怎么从用户态走到内核处理函数。行号基于 v7.4-rc3 源码树。"
---

# G2 DRM 框架：从 /dev/dri 到一次 ioctl

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | DRM 子系统为什么存在、`drivers/gpu/drm/` 的分层；设备注册（`devm_drm_dev_alloc` → `drm_minor_alloc` → `drm_minor_register`）与 cardN / renderDN / controlDN 三类节点的分工与权限差异；打开设备时 `drm_stub_open` → `drm_open` → `drm_file_alloc` 建立的 `struct drm_file`；`drm_ioctl` 的「查表 + 编码匹配」派发算法；`DRM_IOCTL_MODE_GETRESOURCES` 从 `sys_ioctl` 到 `drm_mode_getresources` 的完整路径；KMS 的 `drm_mode_config` 与 legacy/atomic 两种模式设置；render 节点上的 `DRM_IOCTL_AMDGPU_CS`。附一份排查手册与动手清单。 | 2026-12-06 |

> 目标：把「我 `open("/dev/dri/card0")` 之后，内核到底发生了什么」「一次 `ioctl()` 是怎么被路由到具体处理函数的」「为什么我的程序只能开 renderD128 开不了 card0」这三件事，拆到具体的函数、结构体字段和行号。
> 读完你应该能回答：`/dev/dri/card0` 这个设备节点是谁在什么时候创建的？primary 节点和 render 节点在**内核代码里**到底差在哪（不是概念上，是哪一行判断）？`drm_ioctl` 是怎么把一个整数命令码变成函数指针的？`DRM_MASTER` / `DRM_AUTH` / `DRM_RENDER_ALLOW` 三个权限位分别卡住了什么？KMS 为什么要搞出 atomic 一套？
>
> 本文所有行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`，`git describe` 为 `v7.4-rc3-149-g666539eecdf4`）。
> 上一篇（G1）讲 GPU 硬件怎么被 PCIe 枚举、BAR 怎么映射；下一篇（G3）顺着 ioctl 往下走，落到「显存与 GEM」那一层。

## G2.1 从 fbdev 到 DRM：GPU 出现之后，旧世界撑不住了

先说清楚一件事：**DRM 不是「显卡驱动」，它是一层框架**。AMD 的 amdgpu、Intel 的 i915/xe、NVIDIA 的 nouveau，全都是在这个框架上写的插件。框架负责的是「操作系统该管的那部分」，厂商驱动负责的是「这块卡具体怎么寄存器怎么编程」。

fbdev 时代（1990 年代末到 2000 年代初）的模型极其简单：`/dev/fb0` 是一块线性显示缓冲区，用户态往里写像素，硬件扫描引擎按固定时序把这块内存扫到屏幕上。整个模型里没有「GPU」这个角色——显示芯片就是一块 DMA 引擎，把显存搬到屏幕。

这套模型在 GPU 出现后同时崩了三处：

**第一，显示和渲染变成了两条独立的通路。** 一块现代显卡上有两个几乎不相关的硬件模块：一条是 **CRTC + encoder + connector**（扫描引擎，负责按行序把像素送到 DP/HDMI 接收器），另一条是 **3D/Compute 引擎**（负责光栅化、着色、计算）。

fbdev 假设「像素在显存里的某个位置，扫描引擎去读」，但它没法表达「我先把渲染结果写进一块 scratch 缓冲，再用一块别的缓冲做扫描输出」——而这恰恰是现代图形栈的基本操作。

**第二，GPU 是多客户端资源，但 fbdev 没有仲裁。** 三个进程同时往 `/dev/fb0` 写会互相踩。DRM 需要回答：谁可以跑命令流？两个人共享一块 buffer 怎么办？一块 buffer 什么时候可以安全地释放？

**第三，fbdev 的「一个设备文件对应一种能力」假设不成立。** 一个只做 CUDA 风格计算、不碰显示的进程，凭什么要拿到显示控制权？fbdev 没有「最小权限接口」的概念。

### G2.1.1 从 DRI 到 DRM：一段简史

理解 DRM 的设计取舍，得知道它是在跟什么东西竞争。

**DRI 1（1999-2001）** 是「直接渲染」的尝试：把 3D 加速的核心（变换、光栅化）从 X server 里拆出来，做成一个用户态库（DirectGL / libGL），让应用直接往显卡的命令环里写。这样 X server 不再是渲染的瓶颈。但它的问题是**没有内核仲裁**——两个进程同时往同一个硬件上下文写命令，硬件只能听一个。

**DRI 2** 引入了 **DRM（Direct Rendering Manager）** 这个内核模块家族——`drm`、`drm_modeset`、`drm_ati`、`drm_radeon`……每个 GPU 厂商一个内核模块，提供统一的 ioctl 接口（GEM 内存管理、命令提交、认证），用户态则由 Mesa 提供统一的 GL 实现。

**「谁拥有 GPU」这个仲裁问题，从用户态搬进了内核。**

**DRI 3（2008 前后）** 把 KMS（Kernel Mode Setting）并进来：显示模式设置从 X server 搬进内核。搬的理由很硬——「谁拥有显卡」这件事必须在内核里仲裁，否则 X server 一崩溃就会留下一个黑屏的、而且**没有任何进程能恢复**的显示状态。

**再往后** 是 render 节点（2011）、atomic modeset（2012）、`DRM_IOCTL_MODE_ATOMIC`（2015）、writeback connector、color management、syncobj timeline……一路加的要么是「把更多决策往内核搬」，要么是「把更多能力从内核往外放」。

这条历史线解释了 DRM 里几乎所有「看起来很怪」的设计：

| 历史包袱 | 今天的形态 |
| --- | --- |
| DRI 2 时代每个厂商一个内核模块 | 统一到 `drivers/gpu/drm/<vendor>/`，但 `struct drm_driver` 的字段是历史拼装出来的 |
| DRI 1 时代「认证才能用 GPU」 | `DRM_MASTER` 认证流程至今保留，但 render 节点给了旁路 |
| fbdev 时代「一个设备一种能力」 | primary / render / control / accel 四种 minor |
| X server 拥有显卡的年代 | KMS 把显示状态搬进内核，于是有了 CRTC / connector / plane 这套对象 |
| 早期只支持 64 块卡 | minor 号段 0-63 写死，超出后溢出到 192+ |

DRM 的答案是把一个物理 GPU 拆成**若干个能力不同的设备节点**，每个节点对应不同的权限边界，核心抽象由五块组成：

| DRM 提供的东西 | 解决什么问题 | 核心抽象 | 主要代码 |
| --- | --- | --- | --- |
| **设备抽象** | 怎么把一块 GPU 变成内核里的对象、怎么生成用户可打开的节点 | `struct drm_device` / `struct drm_minor` | `drivers/gpu/drm/drm_drv.c` |
| **内存管理抽象**（GEM） | 显存 buffer 怎么分配、怎么在进程间共享、怎么 mmap 到用户态 | `struct drm_gem_object` / 句柄表 | `drivers/gpu/drm/drm_gem.c` |
| **命令提交抽象**（RUNMQ） | 谁可以往 GPU 上丢命令、怎么调度、怎么同步 | `struct drm_exec` / `drm_sched` | `drivers/gpu/drm/drm_exec.c` |
| **模式设置抽象**（KMS） | 显示输出怎么配置：分辨率、刷新率、多屏、gamma | `struct drm_mode_config` + 四类对象 | `drivers/gpu/drm/drm_mode_config.c` |
| **缓冲区共享**（PRIME） | 两个进程怎么共用一块 GPU 内存 | dma-buf fd + GEM handle | `drivers/gpu/drm/drm_prime.c` |

`drivers/gpu/drm/` 目录本身也是按这个分层摆的：

| 路径 | 职责 |
| --- | --- |
| `drm_drv.c` | 设备生命周期：`drm_device` 分配、minor 分配与注册、DRM 主设备号注册、stub fops |
| `drm_file.c` | 一次 `open()` 对应一个 `struct drm_file`；`read`/`poll` 事件队列 |
| `drm_ioctl.c` | ioctl 编码、查表派发、权限检查 |
| `drm_ioc32.c` | 32 位兼容层的结构体搬运 |
| `drm_gem.c` | GEM 对象、句柄表、mmap |
| `drm_mode_config.c` | KMS 对象的注册与查询 |
| `drm_atomic.c` / `drm_atomic_helper.c` | atomic modeset 的状态、校验、提交 |
| `drm_auth.c` | DRM-Master 与认证（magic number） |
| `drm_client.c` | **内核内**客户端框架（fbdev 模拟用它） |
| `clients/` | 内置内核客户端：`drm_fbdev_client.c` |
| `ttm/` | 跨厂商的 GPU 内存管理框架（VRAM / GTT / 系统内存） |
| `bridge/`、`display/` | 显示桥（DP→DSI）、DSI 控制器等中继器件 |
| `amdgpu/`、`i915/`、`xe/`、`nouveau/`、`vc4/`… | 各厂商驱动 |
| `../accel/` | 计算加速子系统（`drivers/accel/drm_accel.c`），走独立主设备号 |

## G2.2 全景：一次 ioctl 的完整旅程

先看全局。这三张图里的每个节点都标了文件与行号，后面逐段展开。

第一张是「注册」这一段：一块 PCIe 卡怎么变成 `/dev/dri` 下的节点。

```mermaid
flowchart TD
    A["PCIe 枚举完成<br/>amdgpu_probe<br/>drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:2478"] --> B["devm_drm_dev_alloc<br/>drm_dev_init<br/>drivers/gpu/drm/drm_drv.c:837"]
    B --> C["drm_minor_alloc<br/>RENDER + PRIMARY 各一个<br/>drivers/gpu/drm/drm_drv.c:144"]
    C --> D["drm_sysfs_minor_alloc<br/>命名 card0 / renderD128<br/>drivers/gpu/drm/drm_sysfs.c:551"]
    D --> E["drm_dev_register<br/>drm_minor_register<br/>drivers/gpu/drm/drm_drv.c:1078"]
    E --> F["devtmpfs 建节点<br/>/dev/dri/card0<br/>/dev/dri/renderD128"]
    F --> G["用户 open 节点"]
```

第二张是「open」这一段：用户打开节点之后，内核怎么建出 `struct drm_file`。

```mermaid
flowchart TD
    G["用户 open 节点"] --> H["drm_stub_open<br/>replace_fops 换成驱动 fops<br/>drivers/gpu/drm/drm_drv.c:1218"]
    H --> I["drm_open<br/>drivers/gpu/drm/drm_file.c:369"]
    I --> J["drm_open_helper<br/>drm_file_alloc<br/>drivers/gpu/drm/drm_file.c:316"]
    J --> K["struct drm_file<br/>句柄表 / client_id / master<br/>include/drm/drm_file.h:165"]
```

第三张是「ioctl」这一段：命令怎么按号段派发、权限怎么检查。

```mermaid
flowchart TD
    L["用户 ioctl"] --> M["sys_ioctl<br/>fs/ioctl.c:584"]
    M --> N["drm_ioctl<br/>drivers/gpu/drm/drm_ioctl.c:834"]
    N --> O{"DRM_IOCTL_NR(cmd)<br/>落在哪个号段?"}
    O -->|"0x40 到 0x9F<br/>驱动私有"| P["dev->driver->ioctls<br/>index = nr - 0x40"]
    O -->|"其它号<br/>DRM 核心"| Q["drm_ioctls 表<br/>index = nr"]
    P --> R["drm_ioctl_kernel<br/>权限检查<br/>drivers/gpu/drm/drm_ioctl.c:800"]
    Q --> R
    R --> S{"flags 放行吗"}
    S -->|"DRM_MASTER / DRM_AUTH<br/>DRM_RENDER_ALLOW"| T["具体处理函数"]
    S -->|"不放行"| U["返回 -EACCES"]
```

## G2.3 设备注册：一块 PCIe 卡怎么变成内核对象

### G2.3.1 `devm_drm_dev_alloc`：分配一块带 devres 的 `drm_device`

驱动侧的入口长这样（amdgpu 的 `probe`）：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:2478-2484
	adev = devm_drm_dev_alloc(&pdev->dev, &amdgpu_kms_driver, typeof(*adev), ddev);
	if (IS_ERR(adev))
		return PTR_ERR(adev);

	adev->dev  = &pdev->dev;
	adev->pdev = pdev;
	ddev = adev_to_drm(adev);
```

`devm_drm_dev_alloc` 是个宏（`include/drm/drm_drv.h:__devm_drm_dev_alloc`），底层是 `__devm_drm_dev_alloc()`（`drivers/gpu/drm/drm_drv.c:devm_drm_dev_init`）。它做两件容易被忽略的事：

1. **允许驱动把 `struct drm_device` 嵌在自己的私有结构里**（上面 amdgpu 传的 `typeof(*adev)` 和 `ddev` 偏移量就是这个意思）。老的 `drm_dev_alloc()` 做不到这点，只能单独分配一个 `drm_device`，两者靠 `container_of` 反向关联。嵌入的好处是：驱动私有数据和 DRM 核心数据在同一次分配里，生命周期天然绑定，也不会出现两次分配的先后顺序问题。
2. **走 devres**：设备解绑时内核自动释放，不需要驱动写一堆 `goto err_free`。

真正的初始化在 `drm_dev_init()`（`drivers/gpu/drm/drm_drv.c:drm_dev_init`）。它做的第一件有实质意义的事，是**按驱动能力决定要建哪几个 minor**：

```c
// drivers/gpu/drm/drm_drv.c:778-792
	if (drm_core_check_feature(dev, DRIVER_COMPUTE_ACCEL)) {
		ret = drm_minor_alloc(dev, DRM_MINOR_ACCEL);
		if (ret)
			goto err;
	} else {
		if (drm_core_check_feature(dev, DRIVER_RENDER)) {
			ret = drm_minor_alloc(dev, DRM_MINOR_RENDER);
			if (ret)
				goto err;
		}

		ret = drm_minor_alloc(dev, DRM_MINOR_PRIMARY);
		if (ret)
			goto err;
	}
```

注意这几行的**互斥关系**：一个设备要么是「计算加速设备」（`DRIVER_COMPUTE_ACCEL`，比如 Intel 的 NPU，只能有 ACCEL 节点，走独立主设备号），要么是「图形设备」（有 PRIMARY，可能还有 RENDER）。上面还专门检查了「不能同时是计算加速和图形设备」，直接返回 `-EINVAL`。

这是一个**硬件约束的体现**：计算加速卡和显示通路是两回事，让一个设备同时扮演两种角色会让权限模型变得没法推理——计算卡上没有 CRTC，而 DRM 的「primary 节点」语义天然包含 modeset。

### G2.3.2 `drm_minor_alloc`：minor 号是怎么分的

DRM 用的是老式的「主设备号 + 次设备号」模型。**整个 DRM 子系统共用一个主设备号 226**（`include/drm/drm_ioctl.h:DRM_MAJOR` 的 `DRM_MAJOR`），在内核初始化时一次性注册：

```c
// drivers/gpu/drm/drm_drv.c:1282-1284
	ret = register_chrdev(DRM_MAJOR, "drm", &drm_stub_fops);
	if (ret < 0)
		goto error;
```

注意注册的是 `drm_stub_fops` —— 一份**占位的** `file_operations`，真正的驱动 fops 要等到 `open()` 的时候才换上去。这个设计后面 G2.5 节会展开。

次设备号（minor）的分配规则写死在 `drivers/gpu/drm/drm_drv.c:drm_minor_alloc_release`：

```c
// drivers/gpu/drm/drm_drv.c:130-142
/*
 * DRM used to support 64 devices, for backwards compatibility we need to maintain the
 * minor allocation scheme where minors 0-63 are primary nodes, 64-127 are control nodes,
 * and 128-191 are render nodes.
 * After reaching the limit, we're allocating minors dynamically - first-come, first-serve.
 * Accel nodes are using a distinct major, so the minors are allocated in continuous 0-MAX
 * range.
 */
#define DRM_MINOR_LIMIT(t) ({ \
	typeof(t) _t = (t); \
	_t == DRM_MINOR_ACCEL ? XA_LIMIT(0, ACCEL_MAX_MINORS) : XA_LIMIT(64 * _t, 64 * _t + 63); \
})
#define DRM_EXTENDED_MINOR_LIMIT XA_LIMIT(192, (1 << MINORBITS) - 1)
```

`DRM_MINOR_LIMIT(t)` 就是 `64 * t`，而 `enum drm_minor_type` 的值恰好是 0/1/2：

```c
// include/drm/drm_file.h:62-67
enum drm_minor_type {
	DRM_MINOR_PRIMARY = 0,
	DRM_MINOR_CONTROL = 1,
	DRM_MINOR_RENDER = 2,
	DRM_MINOR_ACCEL = 32,
};
```

于是号段是死的：**PRIMARY 占 0-63，CONTROL 占 64-127，RENDER 占 128-191**，192 以上是扩展段（`DRM_EXTENDED_MINOR_LIMIT`），先到先得。

这解释了为什么你机器上第一个渲染节点叫 `renderD128` 而不是 `renderD1` —— 它不是「第几个渲染节点」，而是**次设备号 128 渲染出来的东西**。

这段号段划分是纯粹的历史包袱：早期 DRM 每块卡同时开 primary/control/render 三个字符设备，各占 64 个号。后来 control 节点被证明从来没人用（见 9.4.3），但号段不能动——一改，用户态那些硬编码了 `major 226, minor 64` 的老程序就全废了。

`drm_minor_alloc()` 本身：

```c
// drivers/gpu/drm/drm_drv.c:144-174
static int drm_minor_alloc(struct drm_device *dev, enum drm_minor_type type)
{
	struct drm_minor *minor;
	int r;

	minor = drmm_kzalloc(dev, sizeof(*minor), GFP_KERNEL);
	if (!minor)
		return -ENOMEM;

	minor->type = type;
	minor->dev = dev;

	r = xa_alloc(drm_minor_get_xa(type), &minor->index,
		     NULL, DRM_MINOR_LIMIT(type), GFP_KERNEL);
	if (r == -EBUSY && (type == DRM_MINOR_PRIMARY || type == DRM_MINOR_RENDER))
		r = xa_alloc(&drm_minors_xa, &minor->index,
			     NULL, DRM_EXTENDED_MINOR_LIMIT, GFP_KERNEL);
	if (r < 0)
		return r;

	r = drmm_add_action_or_reset(dev, drm_minor_alloc_release, minor);
	if (r)
		return r;

	minor->kdev = drm_sysfs_minor_alloc(minor);
	if (IS_ERR(minor->kdev))
		return PTR_ERR(minor->kdev);

	*drm_minor_get_slot(dev, type) = minor;
	return 0;
}
```

三件事值得注意：

- **号段满了就溢出到扩展段**（`-EBUSY` 时再分配一次，这次不限定类型）。所以在一台插了 64 块以上 GPU 的机器上，第 65 块的 primary 节点可能变成 `card192`。
- **`minor->kdev` 是个 `struct device`**，它才是最终变成 `/dev/dri/xxx` 的东西。
- **`*drm_minor_get_slot(dev, type) = minor`**：一个设备最多一个 primary、一个 render，存在 `dev->primary` / `dev->render` 里。`drm_minor_get_slot()`（`drivers/gpu/drm/drm_drv.c:drm_minor_get_slot`）是个 switch，注意它的 `default: BUG()` —— **DRM_MINOR_CONTROL 在这棵树里已经彻底没有实现者了**。

### G2.3.3 设备节点的名字：`card0` 与 `renderD128`

名字在 `drm_sysfs_minor_alloc()` 里定下来：

```c
// drivers/gpu/drm/drm_sysfs.c:563-576
	if (minor->type == DRM_MINOR_ACCEL) {
		minor_str = "accel%d";
		accel_set_device_instance_params(kdev, minor->index);
	} else {
		if (minor->type == DRM_MINOR_RENDER)
			minor_str = "renderD%d";
		else
			minor_str = "card%d";

		kdev->devt = MKDEV(DRM_MAJOR, minor->index);
		kdev->class = drm_class;
		kdev->groups = card_dev_groups;
		kdev->type = &drm_sysfs_device_minor;
	}
```

两个关键点：

1. `kdev->devt = MKDEV(DRM_MAJOR, minor->index)` —— 主设备号 226，次设备号就是上面分配的那个 index。**`card0` 是 minor 0，`renderD128` 是 minor 128。**
2. `kdev->class = drm_class` —— 这个 class 的 `devnode` 回调决定最终路径：

```c
// drivers/gpu/drm/drm_sysfs.c:99-102
static char *drm_devnode(const struct device *dev, umode_t *mode)
{
	return kasprintf(GFP_KERNEL, "dri/%s", dev_name(dev));
}
```

所以 `dev_name(kdev)` = `"card0"` → devnode 回调返回 `"dri/card0"` → devtmpfs 在 `/dev/` 下建出 `/dev/dri/card0`。渲染节点同理得到 `/dev/dri/renderD128`。

这个 `devnode` 回调是内核通用的机制（`drivers/base/core.c:devnode` 的 `device_get_devnode()`：先问 `dev->type->devnode`，再问 `dev->class->devnode`）。

DRM 挂在 class 上而不是 type 上，意味着**每个设备都自己带一个 `struct device`**，这正是为什么 DRM 的一个物理设备能派生出好几个节点。

### G2.3.4 `drm_dev_register`：把节点挂出去

`drm_dev_register()`（`drivers/gpu/drm/drm_drv.c:drm_dev_register`）在 amdgpu 里紧跟在 `amdgpu_driver_load_kms()` 之后（`drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:amdgpu_driver_load_kms`）。它做四件事：

1. 注册 debugfs 目录（`drm_debugfs_dev_register()`，或者 accel 设备走 `accel_debugfs_register()`）。
2. 依次 `drm_minor_register()` RENDER、PRIMARY、ACCEL 三种 minor。`drm_minor_register()`（`drivers/gpu/drm/drm_drv.c:drm_minor_register`）内部会 `device_add(minor->kdev)`——**这一刻 `/dev/dri/card0` 才真正出现在文件系统里**。
3. `create_compat_control_link(dev)`（见 9.4.3）。
4. 调 `driver->load`，然后 `drm_modeset_register_all(dev)`——把 KMS 的 CRTC/connector/plane/encoder 全部注册进 `drm_mode_config`。

顺序是有讲究的：**先注册节点，后注册 modeset 对象**。因为用户态一看到 `/dev/dri/card0` 就可能立刻 `open()` 并 `ioctl(DRM_IOCTL_MODE_GETRESOURCES)`，如果这时候 connector 还没进链表，用户态就会看到「0 个 connector」并且不再重试。

### G2.3.5 注册顺序与热插拔：为什么顺序不能乱

`drm_dev_register()`（`drivers/gpu/drm/drm_drv.c:drm_dev_register`）里的顺序不是随便排的，每一步都对应一个「用户态可能已经在等」的承诺：

1. **注册 debugfs**——先让 `/sys/kernel/debug/dri/` 有东西，诊断工具才有地方输出。
2. **注册 RENDER / PRIMARY / ACCEL 三个 minor**——`device_add()` 一执行，devtmpfs 就把 `/dev/dri/card0` 建出来了。**此刻用户态已经可以 open 它**，尽管驱动还没跑 `driver->load`。
3. **建 controlD 软链接**。
4. **置 `dev->registered = true`**。
5. **调 `driver->load(dev, flags)`**——驱动在这里做真正的硬件初始化：申请 BAR、映射寄存器、初始化内存管理器。
6. **`drm_modeset_register_all(dev)`**——把 CRTC / connector / plane / encoder 全部挂进 `mode_config`。

第 2 步和第 6 步之间的这个窗口期是真实存在的：**节点已经可见，但显示拓扑还没注册**。这时用户态调 `DRM_IOCTL_MODE_GETRESOURCES`，会拿到 0 个 connector。

DRM 对这个窗口的处理方式有点粗暴但有效：`drm_mode_getresources()` 里有一段 FIXME 明确写着这个隐患（`drm_mode_config.c:drm_mode_getresources`），而真正的解法是**驱动自己的责任**——「驱动应该只在静态 connector 全部初始化完之后才注册自己，动态 connector 也应该只在完全初始化好之后才加进链表」。

反过来，**`drm_dev_register()` 必须在硬件初始化完之后调用**。amdgpu 顺序是 `amdgpu_driver_load_kms()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:amdgpu_driver_load_kms`）→ `drm_dev_register()`（同文件）。反过来，用户态可能在 BAR 未映射时就打开节点。

**热插拔是反过来的。** 设备被拔掉时，驱动调 `drm_dev_unregister()`（`drivers/gpu/drm/drm_drv.c:drm_dev_unregister`）：

```c
// drivers/gpu/drm/drm_drv.c:1175-1195
void drm_dev_unregister(struct drm_device *dev)
{
	dev->registered = false;

	drm_client_sysrq_unregister(dev);
	drm_panic_unregister(dev);

	drm_client_dev_unregister(dev);

	if (drm_core_check_feature(dev, DRIVER_MODESET))
		drm_modeset_unregister_all(dev);

	if (dev->driver->unload)
		dev->driver->unload(dev);

	remove_compat_control_link(dev);
	drm_minor_unregister(dev, DRM_MINOR_ACCEL);
	drm_minor_unregister(dev, DRM_MINOR_PRIMARY);
	drm_minor_unregister(dev, DRM_MINOR_RENDER);
	drm_debugfs_dev_fini(dev);
}
```

顺序和注册时**严格相反**：先撤 KMS 对象，再撤 minor（设备节点消失），最后撤 debugfs。`drm_minor_unregister()`（`drivers/gpu/drm/drm_drv.c:drm_minor_unregister`）里会 `device_unregister()`，`/dev/dri/card0` 就没了。

而「设备被拔掉但内核模块还在」（比如 Thunderbolt 转接的 eGPU）走的是另一条路：`drm_dev_unplug()`（`drivers/gpu/drm/drm_drv.c:drm_dev_unplug`）只置 `dev->unplugged = true`。

节点还在，但所有 ioctl 都返回 `-ENODEV`——这个检查在 `drm_ioctl()` 的最前面（`drivers/gpu/drm/drm_ioctl.c:drm_ioctl_kernel`）和 `drm_ioctl_kernel()` 里各做一次。

**这是 eGPU 被拔掉时用户态看到 `ENODEV` 而不是 `EIO` 的原因。**

## G2.4 三类节点：cardN / renderDN / controlDN

这是全篇最容易被网上文章带偏的地方，所以单开一节。

### G2.4.1 对照表

| 节点 | minor 号段 | 打开后 `file_priv->minor->type` | 允许的 ioctl | 能不能 modeset | 能不能拿 DRM-Master | 典型使用者 |
| --- | --- | --- | --- | --- | --- | --- |
| `/dev/dri/card0` | 0-63 | `DRM_MINOR_PRIMARY` | 全部（core + KMS legacy + atomic） | 能 | 能（`DRM_IOCTL_SET_MASTER`） | Xorg、Wayland compositor、weston、modeset 工具 |
| `/dev/dri/renderD128` | 128-191 | `DRM_MINOR_RENDER` | 只有标了 `DRM_RENDER_ALLOW` 的 | **不能** | **不能** | mesa、用户态驱动、PyTorch/Vulkan 计算后端 |
| `/dev/dri/controlD64` | 64-127（**已废弃**） | — | — | — | — | **v7.4-rc3 里已经不存在这个设备节点** |
| `/dev/accel/accel0` | 独立主设备号 | `DRM_MINOR_ACCEL` | accel 子系统自己的 | 不能 | 不能 | 计算加速卡（Habana 等） |

### G2.4.2 权限差异：节点是「能力边界」，不是「文件名」

先说文件权限，再说能力边界——这两件事经常被混为一谈。

**文件权限**：内核的 devtmpfs 默认给新节点 `0600`（`drivers/base/devtmpfs.c:devtmpfs_create_node`：`if (req.mode == 0) req.mode = 0600;`），因为 DRM 的 `devnode` 回调没有设置 mode。发行版随后用 udev 规则（通常是 `60-drm.rules`）把它改成：

- `cardN` → `0660 root:video`
- `renderDN` → `0660 root:render`

这两个组通常在 `/etc/group` 里。你要做的只是把用户加进对应的组。**这跟内核能力检查是两套完全独立的机制。**

**能力边界**：这一层才是 DRM 设计的重点，在 `drm_ioctl_permit()` 里执行：

```c
// drivers/gpu/drm/drm_ioctl.c:611-633
static int drm_ioctl_permit(u32 flags, struct drm_file *file_priv)
{
	/* ROOT_ONLY is only for CAP_SYS_ADMIN */
	if (unlikely((flags & DRM_ROOT_ONLY) && !capable(CAP_SYS_ADMIN)))
		return -EACCES;

	/* AUTH is only for authenticated or render client */
	if (unlikely((flags & DRM_AUTH) && !drm_is_render_client(file_priv) &&
		     !file_priv->authenticated))
		return -EACCES;

	/* MASTER is only for master or control clients */
	if (unlikely((flags & DRM_MASTER) &&
		     !drm_is_current_master(file_priv)))
		return -EACCES;

	/* Render clients must be explicitly allowed */
	if (unlikely(!(flags & DRM_RENDER_ALLOW) &&
		     drm_is_render_client(file_priv)))
		return -EACCES;

	return 0;
}
```

四条规则，逐条翻译：

- `DRM_ROOT_ONLY`：需要 `CAP_SYS_ADMIN`。这是给「全局改设备状态」的老接口留的。
- `DRM_AUTH`：要么你是 render 客户端，要么你已经在 primary 节点上完成过认证（`file_priv->authenticated`）。
- `DRM_MASTER`：你必须是当前的 DRM-Master。注意这条**不是**「你是 primary 节点就行」——primary 节点上的非 master 进程照样被拒。
- `DRM_RENDER_ALLOW`：**反向规则**。没有这个标志的 ioctl，render 客户端一律不许用。这条是白名单机制，也是 render 节点安全性的关键。

看最后一条和第三条的配合就明白了 render 节点的思路：

- `DRM_IOCTL_MODE_SETCRTC` 的 flags 是 `DRM_MASTER`（`drivers/gpu/drm/drm_ioctl.c:drm_ioctls`）。render 客户端永远不是 master，直接被第三条拦掉。
- `DRM_IOCTL_VERSION` 的 flags 是 `DRM_RENDER_ALLOW`（`drm_ioctls`）。它没有 `DRM_AUTH`，所以 primary 节点上未认证的进程也能调——版本查询是只读的，没什么好防的。
- `DRM_IOCTL_AMDGPU_CS` 的 flags 是 `DRM_AUTH|DRM_RENDER_ALLOW`（`drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:amdgpu_ioctls_kms`）。render 客户端因为是 render client 所以满足 `DRM_AUTH`；primary 客户端则必须先认证。

### G2.4.3 render 节点为什么值得单独拆出来

这不是「为了方便」，而是**安全边界的必然结果**。

老模型（fbdev 时代延续下来的 DRM 1.0 模型）是这样的：一个进程想用 GPU 渲染，必须打开 primary 节点（`/dev/dri/card0`），然后通过一套叫 **DRM-Master 认证** 的流程获得 GPU 访问权。

认证流程具体是：primary 节点上同时有且仅有一个「master」（通常是 X server 或 compositor）。

一个想渲染的客户端打开 primary 节点，调用 `DRM_IOCTL_GET_MAGIC` 拿一个 magic number，然后把这个 magic number **通过 master 的 socket 传给 master**，master 调用 `DRM_IOCTL_AUTH_MAGIC` 认证它。

认证通过后 `file_priv->authenticated` 被置 1，这个客户端才能调带 `DRM_AUTH` 的 ioctl。

magic number 的分配代码：

```c
// drivers/gpu/drm/drm_auth.c:94-111
int drm_getmagic(struct drm_device *dev, void *data, struct drm_file *file_priv)
{
	struct drm_auth *auth = data;
	int ret = 0;

	guard(mutex)(&dev->master_mutex);
	if (!file_priv->magic) {
		ret = idr_alloc(&file_priv->master->magic_map, file_priv,
				1, 0, GFP_KERNEL);
		if (ret >= 0)
			file_priv->magic = ret;
	}
	auth->magic = file_priv->magic;

	drm_dbg_core(dev, "%u\n", auth->magic);

	return ret < 0 ? ret : 0;
}
```

你看到 `file_priv->master->magic_map` —— **认证的前提是「存在一个 master」**。这就把一个纯粹的计算需求，变成了「必须先有一个图形服务器在跑、并且愿意认证我」的依赖。容器里跑训练任务、无头服务器上跑 CUDA ——全都卡在这里。

render 节点就是为拆掉这个依赖而生的。DRM 官方文档把理由讲得很直白（`Documentation/gpu/drm-uapi.rst:operations`）：

> With the increased use of offscreen renderers and GPGPU applications, clients no longer require running compositors or graphics servers to make use of a GPU. But the DRM API required unprivileged clients to authenticate to a DRM-Master prior to getting GPU access.

具体到内核代码，render 节点带来的变化有四条：

1. **不需要 master**。`drm_open_helper()` 里只有 primary 客户端才会去 `drm_master_open()`（见 9.5.3）。render 客户端压根没有 `struct drm_master`。
2. **不允许 modeset**。所有 modeset 相关的 ioctl 都带 `DRM_MASTER`，render 客户端直接被 `drm_ioctl_permit()` 第三条拒掉。
3. **最小特权接口**。只有显式标了 `DRM_RENDER_ALLOW` 的 ioctl 可用；没有标志的一律拒绝（`drm_ioctl_permit()` 第四条）。这意味着**内核作者必须逐个审查驱动自己的 ioctl**，决定哪些能暴露给 render 节点。
4. **杜绝了 buffer 泄漏的老路**。DRM 1.0 里客户端可以用 FLINK（全局名字）去猜别的进程的 buffer 名字，或者猜 mmap offset，从而访问到别人的 buffer。render 节点上只有自己进程内的 GEM handle（`file_priv->object_idr`），句柄表是 per-file 的，别的进程看不见。跨进程共享必须显式走 PRIME/dma-buf。

代价是：**驱动必须能在「没有 master」的情况下正常工作**。如果某个驱动的显示状态依赖 master 对象，它就不支持 render 节点（`DRIVER_RENDER` 特性位不开）。

### G2.4.4 controlD 节点：v7.4-rc3 里的现状

这里必须纠正一个流传很广的说法。

`DRM_MINOR_CONTROL = 1` 这个枚举值还在（`drm_file.h:drm_minor_type`），历史文档也说 control 节点会被创建（`Documentation/gpu/drm-uapi.rst:operations`：「a currently unused control node, called controlD<num> is also created」）。

**但在这棵 v7.4-rc3 树里，control 节点已经是一个真正的设备节点这件事是不成立的。**

证据有三条：

1. `drm_minor_get_slot()`（`drivers/gpu/drm/drm_drv.c:drm_minor_get_slot`）的 switch 里根本没有 `DRM_MINOR_CONTROL` 分支，落到 `default: BUG()`。
2. `drm_dev_init()`（`drivers/gpu/drm/drm_drv.c:drm_dev_init`）只分配 ACCEL / RENDER / PRIMARY。
3. 全树 grep `DRM_MINOR_CONTROL` 只有 `include/drm/drm_file.h:drm_minor_type` 这一处定义，没有任何使用者。

那 `controlD64` 这个名字去哪了？留了一个 **sysfs 软链接**，纯粹是为了兼容老用户态：

```c
// drivers/gpu/drm/drm_drv.c:1015-1030
	/*
	 * Some existing userspace out there uses the existing of the controlD*
	 * sysfs files to figure out whether it's a modeset driver. It only does
	 * readdir, hence a symlink is sufficient (and the least confusing
	 * option). Otherwise controlD* is entirely unused.
	 *
	 * Old controlD chardev have been allocated in the range
	 * 64-127.
	 */
	name = kasprintf(GFP_KERNEL, "controlD%d", minor->index + 64);
	if (!name)
		return -ENOMEM;

	ret = sysfs_create_link(minor->kdev->kobj.parent,
				&minor->kdev->kobj,
				name);
```

看清注释里的关键词：**「It only does readdir」**。老用户态只是遍历 sysfs 目录、看有没有 `controlD*` 这一项，来判断「这个驱动支不支持 modeset」。既然只是 `readdir`，一个符号链接就够了，没必要真的占一个字符设备。

所以结论是：

| | 状态 |
| --- | --- |
| `/dev/dri/controlD64` 这个**设备节点** | **不存在**（v7.4-rc3） |
| sysfs 里的 `controlD64` **软链接** | 存在，但只在驱动支持 `DRIVER_MODESET` 时才建（`drm_drv.c:create_compat_control_link`） |
| 号段 64-127 | 保留不用（`DRM_MINOR_LIMIT(DRM_MINOR_CONTROL)` 算出来还是这个段，但没人用） |

**排查时不要在 `/dev/dri/` 里找 `controlD*`，找不到是对的。**

### G2.4.5 为什么不能把节点 `chmod 0666` 了事

一个很自然的想法是：既然 render 节点是「最小特权」接口，那直接 `chmod 0666 /dev/dri/renderD128` 不就人人可用了？

DRM 的回答是：**能力边界不能只靠文件权限**。理由有三层。

**第一，文件权限管不了「能做什么」。** 文件权限回答的是「谁能打开这个文件」，不是「打开之后能调哪些 ioctl」。一个能打开 `/dev/dri/card0` 的普通用户，靠文件权限完全无法阻止他调 `DRM_IOCTL_MODE_SETCRTC` 去改显示输出——真正卡住他的是内核里的 `DRM_MASTER` 检查。

**文件权限是第一道门，ioctl 权限标志是第二道门，两道门都得有，缺一道就漏。**

**第二，多用户共享一台机器时，文件权限的粒度太粗。**

一台渲染农场上，`render` 组的任何用户都能打开 render 节点、都能提交命令——这是可接受的，因为 render 节点上的操作本来就只影响自己的上下文。但 primary 节点不一样：那里的 `DRM_MASTER` 是**设备级唯一**的，同一时刻只能有一个客户端持有。多用户机器上，「谁能管显示」这件事不能靠「谁能打开文件」来表达。

**第三，`DRM_RENDER_ALLOW` 白名单是内核侧的保证，不是发行版配出来的。** 发行版的 udev 规则只决定「谁能打开」；「打开后能做什么」完全由内核源码里的 flags 决定。

这条边界必须写在内核里，因为它是**默认拒绝**的：驱动作者必须逐个 ioctl 显式标 `DRM_RENDER_ALLOW`，忘了标就意味着 render 客户端用不了（而不是「默认能用」）。

新加一个驱动 ioctl 而忘了标 flags，结果是「用户发现这个功能在 render 节点上莫名其妙不可用」——这是安全的失败方向。

所以发行版做的事是：`cardN` 给 `root:video 0660`，`renderDN` 给 `root:render 0660`。**两组人，两种能力。** 有 `video` 组的人能管显示，有 `render` 组的人能做计算。

## G2.5 打开设备：从 `open()` 到 `struct drm_file`

### G2.5.1 stub fops 与 `replace_fops`：为什么要有这一手

DRM 主设备号 226 注册时挂的是 `drm_stub_fops`：

```c
// drivers/gpu/drm/drm_drv.c:1248-1252
static const struct file_operations drm_stub_fops = {
	.owner = THIS_MODULE,
	.open = drm_stub_open,
	.llseek = noop_llseek,
};
```

这份 fops 里只有一个 `.open`。为什么？因为**每个驱动提供的 fops 是不一样的**（`.read` 是不是 DRM 的事件读、`.mmap` 是不是 GEM mmap、`.flush` 要不要等 GPU 空闲），而主设备号是全 DRM 共用的一个。DRM 的做法是：在 `open()` 的时候，根据这次打开的是哪个 minor，换成对应驱动的 fops。

```c
// drivers/gpu/drm/drm_drv.c:1218-1246
static int drm_stub_open(struct inode *inode, struct file *filp)
{
	const struct file_operations *new_fops;
	struct drm_minor *minor;
	int err;

	DRM_DEBUG("\n");

	minor = drm_minor_acquire(&drm_minors_xa, iminor(inode));
	if (IS_ERR(minor))
		return PTR_ERR(minor);

	new_fops = fops_get(minor->dev->driver->fops);
	if (!new_fops) {
		err = -ENODEV;
		goto out;
	}

	replace_fops(filp, new_fops);
	if (filp->f_op->open)
		err = filp->f_op->open(inode, filp);
	else
		err = 0;

out:
	drm_minor_release(minor);

	return err;
}
```

`replace_fops(filp, new_fops)` 是内核的通用机制（`fs/file_table.c` 附近），作用是**把这个 `struct file` 的 `f_op` 指针原子地换掉**，同时把新 fops 的引用计数加一、旧的减一。换完之后 `filp->f_op->open` 就是驱动自己提供的 open 了。

这一手解决了两个问题：

- **主设备号共用 vs 驱动 fops 各自不同**的矛盾。
- **驱动热卸载**：如果驱动模块已经被卸载，`fops_get()` 会返回 `NULL`（模块引用计数归零），此时返回 `-ENODEV`，而不是调用一个已被释放代码的函数指针。

### G2.5.2 primary 与 render 的 fops 到底差在哪

这里必须把话说准。**内核里并不存在「primary 版 fops」和「render 版 fops」两份结构体。**

驱动只提供**一份** `struct file_operations`。以 amdgpu 为例：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:3072-3088
static const struct file_operations amdgpu_driver_kms_fops = {
	.owner = THIS_MODULE,
	.open = drm_open,
	.flush = amdgpu_flush,
	.release = amdgpu_drm_release,
	.unlocked_ioctl = drm_ioctl,
	.mmap = drm_gem_mmap,
	.poll = drm_poll,
	.read = drm_read,
#ifdef CONFIG_COMPAT
	.compat_ioctl = drm_compat_ioctl,
#endif
#ifdef CONFIG_PROC_FS
	.show_fdinfo = drm_show_fdinfo,
#endif
	.fop_flags = FOP_UNSIGNED_OFFSET,
};
```

注意 `.open = drm_open` —— 不是驱动自己写的 open。DRM 核心已经把「建立 `drm_file`」这件事做完了，驱动要做的只是往 `file_priv->driver_priv` 里塞自己的私有数据（`.open` 回调 `drm_driver.open`，见 `drivers/gpu/drm/drm_file.c:drm_file`）。

那 primary 和 render 的差别在哪？**在运行时，靠 `file_priv->minor->type` 判断。** 这两个内联函数就是全部答案：

```c
// include/drm/drm_file.h:431-448
static inline bool drm_is_primary_client(const struct drm_file *file_priv)
{
	return file_priv->minor->type == DRM_MINOR_PRIMARY;
}

/**
 * drm_is_render_client - is this an open file of the render node
 * @file_priv: DRM file
 *
 * Returns true if this is an open file of the render node, i.e.
 * &drm_file.minor of @file_priv is a render minor.
 *
 * See also the :ref:`section on render nodes <drm_render_node>`.
 */
static inline bool drm_is_render_client(const struct drm_file *file_priv)
{
	return file_priv->minor->type == DRM_MINOR_RENDER;
}
```

`file_priv->minor` 是打开时从 inode 的次设备号反查出来的那个 `drm_minor`（`drivers/gpu/drm/drm_file.c:drm_minor`），它的 `type` 字段从 alloc 时就定死了（`drivers/gpu/drm/drm_drv.c:drm_minor`）。

**所以准确的表述是：primary 和 render 节点共用同一套 fops、同一套 ioctl 派发代码、同一张 `drm_ioctls` 表；差别全部体现在 `drm_ioctl_permit()` 的四条规则里。**

那句「render 节点不允许 modeset」在代码里的准确落点是：modeset 的 ioctl 带 `DRM_MASTER` 标志，而 render 客户端永远不是 master（`drm_is_current_master()` 见 `drivers/gpu/drm/drm_auth.c:drm_is_current_master`）。

### G2.5.3 `drm_open` 与 `drm_open_helper`

换成驱动 fops 之后，`filp->f_op->open` 就是 `drm_open`：

```c
// drivers/gpu/drm/drm_file.c:369-403
int drm_open(struct inode *inode, struct file *filp)
{
	struct drm_device *dev;
	struct drm_minor *minor;
	int retcode;

	minor = drm_minor_acquire(&drm_minors_xa, iminor(inode));
	if (IS_ERR(minor))
		return PTR_ERR(minor);

	dev = minor->dev;
	if (drm_dev_needs_global_mutex(dev))
		mutex_lock(&drm_global_mutex);

	atomic_fetch_inc(&dev->open_count);

	/* share address_space across all char-devs of a single device */
	filp->f_mapping = dev->anon_inode->i_mapping;

	retcode = drm_open_helper(filp, minor);
	if (retcode)
		goto err_undo;

	if (drm_dev_needs_global_mutex(dev))
		mutex_unlock(&drm_global_mutex);

	return 0;

err_undo:
	atomic_dec(&dev->open_count);
	if (drm_dev_needs_global_mutex(dev))
		mutex_unlock(&drm_global_mutex);
	drm_minor_release(minor);
	return retcode;
}
```

三个要点：

1. **`drm_minor_acquire(&drm_minors_xa, iminor(inode))`**：`iminor(inode)` 从 inode 拿到次设备号，再从 xarray 里反查出 `struct drm_minor`。这就是「用户态打开哪个节点 → 内核知道自己是哪个节点」的关键一跳。
2. **`filp->f_mapping = dev->anon_inode->i_mapping`**：所有属于同一个 DRM 设备的字符设备**共享同一个 address_space**。这样用户在 card0 和 renderD128 上 mmap 同一个 GEM 对象时，虚拟地址空间是连通的——否则 `mmap` 同一个 buffer 会得到两个不相干的映射。
3. **`drm_global_mutex`**：一个全局大锁。`drm_dev_needs_global_mutex()`（`drivers/gpu/drm/drm_file.c:drm_dev_needs_global_mutex`）判断这个设备要不要它——老驱动需要，新驱动不需要。这是 DRM 里著名的「全局大锁」，也是 DRM 框架历史上被诟病最多的地方之一（一个卡的 open/close 能把所有卡的 open/close 全串起来）。

真正的初始化在 `drm_open_helper()`：

```c
// drivers/gpu/drm/drm_file.c:339-354
	if (drm_is_primary_client(priv)) {
		ret = drm_master_open(priv);
		if (ret) {
			drm_file_free(priv);
			return ret;
		}
	}

	filp->private_data = priv;
	priv->filp = filp;

	mutex_lock(&dev->filelist_mutex);
	list_add(&priv->lhead, &dev->filelist);
	mutex_unlock(&dev->filelist_mutex);

	return 0;
```

**`if (drm_is_primary_client(priv))`** —— 这就是 primary 与 render 在打开路径上的**唯一**结构性差异：primary 客户端会去申请一个 `struct drm_master`（`drm_master_open()`，`drivers/gpu/drm/drm_auth.c:drm_master_open`），render 客户端不会。

这一行的存在，直接对应了 9.4.3 里「render 节点不需要 master」。

另外注意 `list_add(&priv->lhead, &dev->filelist)` —— 每个打开的 `drm_file` 都会挂到设备的 `filelist` 上。这条链表就是 `drm_getclient` ioctl 遍历的来源，也是 `/sys/kernel/debug/dri/card0/clients/` 目录的来源。

### G2.5.4 `struct drm_file`：一个 fd 的全部私有状态

`drm_file_alloc()` 建立的 `struct drm_file`（`include/drm/drm_file.h:drm_file`）是「一个文件描述符 = 一份 GPU 上下文」的载体：

```c
// drivers/gpu/drm/drm_file.c:143-181
	/* Get a unique identifier for fdinfo: */
	file->client_id = atomic64_inc_return(&ident);
	rcu_assign_pointer(file->pid, get_pid(task_tgid(current)));
	file->minor = minor;

	/* for compatibility root is always authenticated */
	file->authenticated = capable(CAP_SYS_ADMIN);

	INIT_LIST_HEAD(&file->lhead);
	INIT_LIST_HEAD(&file->fbs);
	mutex_init(&file->fbs_lock);
	INIT_LIST_HEAD(&file->blobs);
	INIT_LIST_HEAD(&file->pending_event_list);
	INIT_LIST_HEAD(&file->event_list);
	init_waitqueue_head(&file->event_wait);
	file->event_space = 4096; /* set aside 4k for event buffer */

	spin_lock_init(&file->master_lookup_lock);
	mutex_init(&file->event_read_lock);
	mutex_init(&file->client_name_lock);

	if (drm_core_check_feature(dev, DRIVER_GEM))
		drm_gem_open(dev, file);

	if (drm_core_check_feature(dev, DRIVER_SYNCOBJ))
		drm_syncobj_open(file);

	drm_prime_init_file_private(&file->prime);

	if (!drm_core_check_feature(dev, DRIVER_COMPUTE_ACCEL))
		drm_debugfs_clients_add(file);

	if (dev->driver->open) {
		ret = dev->driver->open(dev, file);
		if (ret < 0)
			goto out_prime_destroy;
	}

	return file;
```

几个关键字段（行号见 `include/drm/drm_file.h`）：

| 字段 | 行号 | 内容 | 为什么重要 |
| --- | --- | --- | --- |
| `minor` | `include/drm/drm_file.h:minor` | 指向本次打开的 `drm_minor` | **primary/render 判定的唯一依据** |
| `client_id` | `include/drm/drm_file.h:client_id` | 全局递增的客户端编号 | debugfs 里 `/sys/kernel/debug/dri/card0/clients/client-<id>/` 的目录名 |
| `authenticated` | `include/drm/drm_file.h:authenticated` | 是否已完成 DRM 认证 | `drm_ioctl_permit()` 的 `DRM_AUTH` 分支查它 |
| `master` | `include/drm/drm_file.h:master` | 指向 `struct drm_master` | primary 客户端才有；magic number 挂在它上面 |
| `object_idr` | `include/drm/drm_file.h:object_idr` | **per-file 的 GEM 句柄表** | 这是隔离的核心：句柄只在创建它的进程里有效 |
| `magic` | `include/drm/drm_file.h:magic` | 本客户端的 magic number | 认证流程的凭证 |
| `fbs` / `fbs_lock` | `include/drm/drm_file.h:fbs` | 本客户端持有的 framebuffer 链表 | `DRM_IOCTL_MODE_GETRESOURCES` 只返回自己的 fb |
| `event_list` / `event_space` | `include/drm/drm_file.h:drm_file` / `include/drm/drm_file.h:event_space` | 事件队列与配额 | `read()` / `poll()` 的实现基础 |
| `driver_priv` | `include/drm/drm_file.h:driver_priv` | 驱动的私有数据 | amdgpu 挂的是 `struct amdgpu_fpriv` |

**`object_idr` 这一条值得展开**：GEM 句柄的分配在 `drm_gem_handle_create_tail()`（`drivers/gpu/drm/drm_gem.c:drm_gem_handle_create_tail`），它在 `file_priv->table_lock` 这把自旋锁下往 `file_priv->object_idr` 里 `idr_alloc` 一个号。

这正是 render 节点安全性承诺的物理实现：**句柄 42 在进程 A 里指 buffer X，在进程 B 里指的就是完全无关的东西**。用户态拿到的只是一个 int，必须回到发起 ioctl 的那个 fd 才能翻译成对象。这也是为什么 DRM 1.0 时代的 FLINK（全局名字）被视为安全隐患——FLINK 是全局的，猜得到就能访问。

### G2.5.5 `read` / `poll` / `mmap` 各自干什么

fops 里这三个回调不是「字符设备的标准三件套」，各有专门用途：

- **`drm_read`**（`drivers/gpu/drm/drm_file.c:drm_read`）：读**事件**。DRM 的异步事件（vblank、page flip 完成、hotplug）不是通过 ioctl 返回的，而是排队塞进 `file_priv->event_list`，用户态 `read()` 时逐个取出。每个事件带一个 `struct drm_event` 头，里面有 type 和长度。
- **`drm_poll`**（`drivers/gpu/drm/drm_file.c:drm_poll`）：告诉用户态「事件队列非空，可以读了」。实现极简——挂上 `event_wait` 等待队列，如果 `event_list` 非空就返回 `EPOLLIN | EPOLLRDNORM`。用户态的 `poll()`/`epoll()` 靠它实现「等 vblank」。
- **`drm_gem_mmap`**（`drivers/gpu/drm/drm_gem.c:drm_gem_mmap`）：把 GEM 对象的 GPU 虚拟地址映射到用户态。这里有硬件背景：**GPU 有自己的地址空间**，用户态拿到的 mmap 地址其实是「GPU 地址」，CPU 通过 GTT 页表或 BAR 窗口间接访问它。下一篇（G3）会展开这一层。

`event_space = 4096`（`drivers/gpu/drm/drm_file.c:drm_file_alloc`）是个配额：每个客户端最多攒 4KB 未读事件，防止一个不读 `read()` 的客户端把内核内存吃光。

### G2.5.6 DRM-Master：一个全局唯一的角色

`struct drm_master`（`include/drm/drm_auth.h:drm_master`）是 DRM 里唯一一个**设备级唯一**的角色：一块卡同时只能有一个 master。

master 的产生在 `drm_master_open()`：

```c
// drivers/gpu/drm/drm_auth.c:317-335
int drm_master_open(struct drm_file *file_priv)
{
	struct drm_device *dev = file_priv->minor->dev;
	int ret = 0;

	/* if there is no current master make this fd it, but do not create
	 * any master object for render clients
	 */
	guard(mutex)(&dev->master_mutex);
	if (!dev->master) {
		ret = drm_new_set_master(dev, file_priv);
	} else {
		spin_lock(&file_priv->master_lookup_lock);
		file_priv->master = drm_master_get(dev->master);
		spin_unlock(&file_priv->master_lookup_lock);
	}

	return ret;
}
```

注释里那句 "but do not create any master object for render clients" 是整个设计的题眼：**render 客户端连 master 对象都不沾。** 它不是「一个不是 master 的客户端」，而是「根本没有 master 这个概念」的客户端。

（严格说，上面这段逻辑对 render 客户端不会执行到——`drm_open_helper()` 只对 primary 客户端调它，见 9.5.3。这句注释是在提醒读代码的人：别在这里给 render 客户端建 master。）

master 的交接靠两个 ioctl：`DRM_IOCTL_SET_MASTER`（`include/uapi/drm/drm.h:DRM_IOCTL_SET_MASTER`，nr = 0x1E）对应 `drm_setmaster_ioctl()`。

`DRM_IOCTL_DROP_MASTER`（`include/uapi/drm/drm.h:DRM_IOCTL_DROP_MASTER`）对应 `drm_dropmaster_ioctl()`（`drivers/gpu/drm/drm_auth.c:drm_dropmaster_ioctl`）。

```c
// drivers/gpu/drm/drm_auth.c:245-278
int drm_setmaster_ioctl(struct drm_device *dev, void *data,
			struct drm_file *file_priv)
{
	int ret;

	guard(mutex)(&dev->master_mutex);

	ret = drm_master_check_perm(dev, file_priv);
	if (ret)
		return ret;

	if (drm_is_current_master_locked(file_priv))
		return ret;

	if (dev->master)
		return -EBUSY;

	if (!file_priv->master)
		return -EINVAL;

	if (!file_priv->is_master)
		return drm_new_set_master(dev, file_priv);

	if (file_priv->master->lessor != NULL) {
		drm_dbg_lease(dev,
			      "Attempt to set lessee %d as master\n",
			      file_priv->master->lessee_id);
		return -EINVAL;
	}

	drm_set_master(dev, file_priv, false);

	return ret;
}
```

`if (dev->master) return -EBUSY;` 这一行是并发的关键：**master 只能有一个**，已经有主了再来抢就失败。这不是「后来者覆盖」，因为「显示输出归谁管」必须在硬件层面唯一——两个 compositor 同时驱动一块屏，硬件上无法收敛到一个确定的状态。

X server 崩溃重启时，靠的就是 `DROP_MASTER` 把位置腾出来：旧 master 退出时 `drm_master_release()`（`drivers/gpu/drm/drm_auth.c:drm_master_release`）会撤销它持有的所有输出租约（`drm_lease_revoke()`），然后新 master 才能进来。

### G2.5.7 `drm_client`：内核里的「客户端」

一个容易混淆、但必须说准的点：**`drm_client_init()` 不是用户态 `open()` 的路径。**

在 v7.4-rc3 里，`drm_client` 框架（`drivers/gpu/drm/drm_client.c`）是给**内核内部**的客户端用的——它让「一个内核子系统」可以像用户态程序那样去操作一块 DRM 设备。

```c
// drivers/gpu/drm/drm_client.c:80-107
int drm_client_init(struct drm_device *dev, struct drm_client_dev *client,
		    const char *name, const struct drm_client_funcs *funcs)
{
	int ret;

	if (!drm_core_check_feature(dev, DRIVER_MODESET) || !dev->driver->dumb_create)
		return -EOPNOTSUPP;

	client->dev = dev;
	client->name = name;
	client->funcs = funcs;

	ret = drm_client_modeset_create(client);
	if (ret)
		return ret;

	ret = drm_client_open(client);
	if (ret)
		goto err_free;

	drm_dev_get(dev);

	return 0;

err_free:
	drm_client_modeset_free(client);
	return ret;
}
```

看 `drm_client_open(client)`——**内核客户端最终也是去 `open()` 那个设备节点**，拿到一个真正的 `struct drm_file`（`struct drm_client_dev` 里的 `file` 字段，`include/drm/drm_client.h:drm_client_dev`）。

所以内核客户端和用户态客户端在 DRM 核心眼里**没有区别**：都是「一个持有 `drm_file` 的客户端」。

内核客户端真正的价值在于它有回调：

```c
// drivers/gpu/drm/drm_client.c:124-148
void drm_client_register(struct drm_client_dev *client)
{
	struct drm_device *dev = client->dev;
	int ret;

	mutex_lock(&dev->clientlist_mutex);
	list_add(&client->list, &dev->clientlist);

	if (client->funcs && client->funcs->hotplug) {
		/*
		 * Perform an initial hotplug event to pick up the
		 * display configuration for the client. This step
		 * has to be performed *after* registering the client
		 * in the list of clients, or a concurrent hotplug
		 * event might be lost; leaving the display off.
		 *
		 * Hold the clientlist_mutex as for a regular hotplug
		 * event.
		 */
		ret = client->funcs->hotplug(client);
		if (ret)
			drm_dbg_kms(dev, "client hotplug ret=%d\n", ret);
	}
	mutex_unlock(&dev->clientlist_mutex);
}
```

`hotplug` 回调是「显示配置变了，你该重新配置了」的通知。**这正是 fbdev 模拟的工作方式**：内核里跑一个 fbdev 客户端，监听 hotplug，一旦有人往 `/dev/fb0` 写，就用 KMS 把它搬到某个 CRTC 上。

```c
// drivers/gpu/drm/clients/drm_fbdev_client.c:171-180
	drm_WARN(dev, !dev->registered, "Device has not been registered.\n");
	drm_WARN(dev, dev->fb_helper, "fb_helper is already set!\n");

	fb_helper = kzalloc_obj(*fb_helper);
	if (!fb_helper)
		return -ENOMEM;
	drm_fb_helper_prepare(dev, fb_helper, color_mode, NULL);

	ret = drm_client_init(dev, &fb_helper->client, "fbdev", &drm_fbdev_client_funcs);
	if (ret) {
```

注意 `drm_fbdev_client_setup()` 是在 `drm_dev_register()` **之后**才被调用的（驱动要等 `drm_dev_register()` 返回才敢建 fbdev），因为 fbdev 客户端一上来就要操作 KMS 对象。

**把两套概念对起来：**

| | 用户态客户端 | 内核客户端 |
| --- | --- | --- |
| 入口 | `open("/dev/dri/card0")` | `drm_client_init()` + `drm_client_open()` |
| 载体 | `struct drm_file` | `struct drm_client_dev`，内部**也有**一个 `struct drm_file` |
| 注册时机 | `drm_open_helper()` 里挂到 `dev->filelist` | `drm_client_register()` 里挂到 `dev->clientlist` |
| 有回调吗 | 没有（事件靠 `read()` / `poll()`） | 有（`hotplug` 等） |
| 典型用途 | X server、GPU 计算程序 | fbdev 模拟、虚拟化平台的显示服务 |

## G2.6 ioctl 派发：查表，不是 switch

这是本篇最需要「以源码为准」的一节。

### G2.6.1 命令码是怎么编码的

ioctl 命令码是一个 32 位整数，四段拼起来：

| 字段 | 位宽 | 位置 | 含义 |
| --- | --- | --- | --- |
| `dir` | 2 | 31-30 | 方向：`00` 无、`01` 写、`10` 读、`11` 读写 |
| `size` | 14 | 29-16 | **结构体大小**（字节数） |
| `type` | 8 | 15-8 | 驱动自定义的「类型」字节，DRM 固定用 `'d'`（0x64） |
| `nr` | 8 | 7-0 | 命令序号 |

编码规则在 `include/uapi/asm-generic/ioctl.h:_IOC`（`_IOC`），拆位宏在同文件 `include/uapi/asm-generic/ioctl.h:_IOC_NR`（`_IOC_NR` / `_IOC_SIZE`）。

**为什么 size 只有 14 位**：因为它存的是**字节数**，14 位最多表达 16KB。DRM 的 ioctl 结构体里要塞的最多是「一堆 ID 指针」，几十字节量级，绰绰有余。

**为什么 nr 只有 8 位**：这是 16 位时代的遗产——当年 ioctl 命令码就是一个 16 位整数，`type` 和 `nr` 各占 8 位。8 位序号意味着一个驱动最多有 256 个私有 ioctl。DRM 把 `0x40-0x9F` 这一段（96 个）划给驱动用，剩下的留给核心 ioctl。

DRM 在 `include/uapi/drm/drm.h:DRM_IOCTL_BASE` 定义了自己的包装：

```c
// include/uapi/drm/drm.h:1076-1084
#define DRM_IOCTL_BASE			'd'
#define DRM_IO(nr)			_IO(DRM_IOCTL_BASE,nr)
#define DRM_IOR(nr,type)		_IOR(DRM_IOCTL_BASE,nr,type)
#define DRM_IOW(nr,type)		_IOW(DRM_IOCTL_BASE,nr,type)
#define DRM_IOWR(nr,type)		_IOWR(DRM_IOCTL_BASE,nr,type)

#define DRM_IOCTL_VERSION		DRM_IOWR(0x00, struct drm_version)
#define DRM_IOCTL_GET_UNIQUE		DRM_IOWR(0x01, struct drm_unique)
#define DRM_IOCTL_GET_MAGIC		DRM_IOR( 0x02, struct drm_auth)
```

三个关键点：

1. **type 固定是 `'d'`（0x64）**。`drm_ioctl()` 里第一件事就是检查这个（`drivers/gpu/drm/drm_ioctl.c:drm_ioctl`）：`if (DRM_IOCTL_TYPE(cmd) != DRM_IOCTL_BASE) return -ENOTTY;`。这样一个非 DRM 的 ioctl 命令打过来，会被干净地拒掉。
2. **nr 是 8 位**，取值 0x00-0xFF。这个 8 位空间被切成两段（`include/uapi/drm/drm.h:DRM_COMMAND_BASE`）：

```c
// include/uapi/drm/drm.h:1363-1364
#define DRM_COMMAND_BASE                0x40
#define DRM_COMMAND_END			0xA0
```

- `0x00-0x3F`：DRM 核心 ioctl（VERSION、GET_MAGIC、GEM_CLOSE……）
- `0x40-0x9F`：**驱动私有 ioctl**，各驱动自己用（AMDGPU 的 GEM_CREATE、CS、INFO……）
- `0xA0-0xFF`：又是 DRM 核心 ioctl（KMS 的 MODE_GETRESOURCES、MODE_SETCRTC、MODE_ATOMIC……）

3. **size 段编码了结构体大小**，内核用它来知道要往用户态拷贝多少字节。

拿本文要走的例子算一算（64 位平台）：

| ioctl | 宏 | nr | size | 完整命令码 |
| --- | --- | --- | --- | --- |
| `DRM_IOCTL_VERSION` | `DRM_IOWR(0x00, struct drm_version)` | 0x00 | 64 | `0xc0406400` |
| `DRM_IOCTL_MODE_GETRESOURCES` | `DRM_IOWR(0xA0, struct drm_mode_card_res)` | 0xA0 | 64 | `0xc04064a0` |
| `DRM_IOCTL_MODE_SETCRTC` | `DRM_IOWR(0xA2, struct drm_mode_crtc)` | 0xA2 | 104 | `0xc06864a2` |
| `DRM_IOCTL_AMDGPU_CS` | `DRM_IOWR(0x40 + 0x04, union drm_amdgpu_cs)` | 0x44 | 见头文件 | `0xc0??6444` |

再补几个后面会遇到的（nr 从 `include/uapi/drm/drm.h` 与 `include/uapi/drm/amdgpu_drm.h` 里数出来）：

| ioctl | nr | 段 | 处理函数 |
| --- | --- | --- | --- |
| `DRM_IOCTL_VERSION` | 0x00 | 核心 | `drm_version` |
| `DRM_IOCTL_GET_MAGIC` | 0x02 | 核心 | `drm_getmagic` |
| `DRM_IOCTL_GEM_CLOSE` | 0x09 | 核心 | `drm_gem_close_ioctl` |
| `DRM_IOCTL_AUTH_MAGIC` | 0x11 | 核心 | `drm_authmagic` |
| `DRM_IOCTL_SET_MASTER` | 0x1E | 核心 | `drm_setmaster_ioctl` |
| `DRM_IOCTL_PRIME_HANDLE_TO_FD` | 0x2D | 核心 | `drm_prime_handle_to_fd_ioctl` |
| `DRM_IOCTL_AMDGPU_GEM_CREATE` | 0x40 | 驱动 | `amdgpu_gem_create_ioctl` |
| `DRM_IOCTL_AMDGPU_CS` | 0x44 | 驱动 | `amdgpu_cs_ioctl` |
| `DRM_IOCTL_AMDGPU_SCHED` | 0x55 | 驱动 | `amdgpu_sched_ioctl` |
| `DRM_IOCTL_MODE_GETRESOURCES` | 0xA0 | 核心 | `drm_mode_getresources` |
| `DRM_IOCTL_MODE_SETCRTC` | 0xA2 | 核心 | `drm_mode_setcrtc` |
| `DRM_IOCTL_MODE_PAGE_FLIP` | 0xB0 | 核心 | `drm_mode_page_flip_ioctl` |
| `DRM_IOCTL_MODE_ATOMIC` | 0xBC | 核心 | `drm_mode_atomic_ioctl` |
| `DRM_IOCTL_MODE_GETFB2` | 0xCE | 核心 | `drm_mode_getfb2_ioctl` |

注意 `0xA0`、`0xB0`、`0xBC`、`0xCE` 全都**不在** `[0x40, 0xA0)` 里——KMS 的 ioctl 一个都不在驱动段。这就是 `is_driver_ioctl` 的判定用 `< DRM_COMMAND_END` 而不是 `<=` 的原因。

`struct drm_version` 的 64 字节是这么来的（`include/uapi/drm/drm.h:drm_version`）：三个 `int`（12 字节）+ `__kernel_size_t` 的 padding + 三个 8 字节指针 + 三个 8 字节的 size_t，正好 64。

### G2.6.2 两张表

DRM 有**两张** ioctl 表，一张在核心，一张在驱动。

核心表在 `drivers/gpu/drm/drm_ioctl.c:DRM_IOCTL_DEF`，用 `DRM_IOCTL_DEF` 宏定义：

```c
// drivers/gpu/drm/drm_ioctl.c:635-647
#define DRM_IOCTL_DEF(ioctl, _func, _flags)	\
	[DRM_IOCTL_NR(ioctl)] = {		\
		.cmd = ioctl,			\
		.func = _func,			\
		.flags = _flags,		\
		.name = #ioctl			\
	}
	
/* Ioctl table */
static const struct drm_ioctl_desc drm_ioctls[] = {
	DRM_IOCTL_DEF(DRM_IOCTL_VERSION, drm_version, DRM_RENDER_ALLOW),
	DRM_IOCTL_DEF(DRM_IOCTL_GET_UNIQUE, drm_getunique, 0),
	DRM_IOCTL_DEF(DRM_IOCTL_GET_MAGIC, drm_getmagic, 0),
```

关键在 `[DRM_IOCTL_NR(ioctl)] = {...}` —— **这是一个指定下标的数组初始化器**，下标就是命令码里的 nr 字段。`DRM_IOCTL_NR(ioctl)` 定义在 `include/drm/drm_ioctl.h:DRM_IOCTL_NR`，就是 `_IOC_NR(n)`。

于是 `drm_ioctls[0]` 是 VERSION，`drm_ioctls[0xA0]` 是 MODE_GETRESOURCES。**查表就是一次数组下标运算。**

驱动表用另一个宏，因为下标要减去偏移：

```c
// include/drm/drm_ioctl.h:151-157
#define DRM_IOCTL_DEF_DRV(ioctl, _func, _flags)				\
	[DRM_IOCTL_NR(DRM_IOCTL_##ioctl) - DRM_COMMAND_BASE] = {	\
		.cmd = DRM_IOCTL_##ioctl,				\
		.func = _func,						\
		.flags = _flags,					\
		.name = #ioctl						\
	}
```

减去 `DRM_COMMAND_BASE`（0x40）之后，驱动表的范围变成 0x00-0x5F，与核心表互不重叠。

两张表的元素类型都是 `struct drm_ioctl_desc`（`include/drm/drm_ioctl.h:drm_ioctl_desc`）：

| 字段 | 含义 |
| --- | --- |
| `cmd` | 完整命令码，内核用它算 size，**不用用户态传进来的那个** |
| `func` | 处理函数指针 |
| `flags` | 权限位（`DRM_AUTH` / `DRM_MASTER` / `DRM_ROOT_ONLY` / `DRM_RENDER_ALLOW`） |
| `name` | 字符串名字，只用于调试输出 |

### G2.6.3 派发主流程

```c
// drivers/gpu/drm/drm_ioctl.c:834-872
long drm_ioctl(struct file *filp,
	      unsigned int cmd, unsigned long arg)
{
	struct drm_file *file_priv = filp->private_data;
	struct drm_device *dev;
	const struct drm_ioctl_desc *ioctl = NULL;
	drm_ioctl_t *func;
	unsigned int nr = DRM_IOCTL_NR(cmd);
	int retcode = -EINVAL;
	char stack_kdata[128];
	char *kdata = NULL;
	unsigned int in_size, out_size, drv_size, ksize;
	bool is_driver_ioctl;

	dev = file_priv->minor->dev;

	if (drm_dev_is_unplugged(dev))
		return -ENODEV;

	if (DRM_IOCTL_TYPE(cmd) != DRM_IOCTL_BASE)
		return -ENOTTY;

	is_driver_ioctl = nr >= DRM_COMMAND_BASE && nr < DRM_COMMAND_END;

	if (is_driver_ioctl) {
		/* driver ioctl */
		unsigned int index = nr - DRM_COMMAND_BASE;

		if (index >= dev->driver->num_ioctls)
			goto err_i1;
		index = array_index_nospec(index, dev->driver->num_ioctls);
		ioctl = &dev->driver->ioctls[index];
	} else {
		/* core ioctl */
		if (nr >= DRM_CORE_IOCTL_COUNT)
			goto err_i1;
		nr = array_index_nospec(nr, DRM_CORE_IOCTL_COUNT);
		ioctl = &drm_ioctls[nr];
	}
```

**这就是全部的「派发」。** 没有 switch-case 罗列几十个 ioctl，只有一次数组下标运算。

细节值得逐条拆：

- **`nr = DRM_IOCTL_NR(cmd)`**：从用户态传来的 32 位命令码里抠出 nr 字段。
- **`DRM_IOCTL_TYPE(cmd) != DRM_IOCTL_BASE`**：type 必须是 `'d'`。
- **`is_driver_ioctl = nr >= 0x40 && nr < 0xA0`**：号段判定。注意这是**闭区间下开区间**，`0xA0`（MODE_GETRESOURCES）落在核心区。
- **`array_index_nospec()`**（`drivers/gpu/drm/drm_ioctl.c:array_index_nospec`）：这是 Spectre v1 缓解措施。数组下标如果来自用户态且没做边界检查，CPU 的分支预测器可能根据历史值「猜」出一个越界地址，泄露别的内存。`array_index_nospec` 强制 CPU 相信真实下标。
- **`num_ioctls` 是 `ARRAY_SIZE(dev->driver->ioctls)`**（`include/drm/drm_drv.h:drm_driver`）。注意驱动表的实际长度是**最大下标 + 1**，因为用的是指定下标初始化器，中间可能有大片空洞。所以 `num_ioctls` 是个偏大的上界。

然后是数据搬运：

```c
// drivers/gpu/drm/drm_ioctl.c:874-916
	drv_size = _IOC_SIZE(ioctl->cmd);
	out_size = in_size = _IOC_SIZE(cmd);
	if ((cmd & ioctl->cmd & IOC_IN) == 0)
		in_size = 0;
	if ((cmd & ioctl->cmd & IOC_OUT) == 0)
		out_size = 0;
	ksize = max(max(in_size, out_size), drv_size);

	drm_dbg_core(dev, "comm=\"%s\" pid=%d, dev=0x%lx, auth=%d, %s\n",
		     current->comm, task_pid_nr(current),
		     (long)old_encode_dev(file_priv->minor->kdev->devt),
		     file_priv->authenticated, ioctl->name);

	/* Do not trust userspace, use our own definition */
	func = ioctl->func;

	if (unlikely(!func)) {
		drm_dbg_core(dev, "no function\n");
		retcode = -EINVAL;
		goto err_i1;
	}

	if (ksize <= sizeof(stack_kdata)) {
		kdata = stack_kdata;
	} else {
		kdata = kmalloc(ksize, GFP_KERNEL);
		if (!kdata) {
			retcode = -ENOMEM;
			goto err_i1;
		}
	}

	if (copy_from_user(kdata, (void __user *)arg, in_size) != 0) {
		retcode = -EFAULT;
		goto err_i1;
	}

	if (ksize > in_size)
		memset(kdata + in_size, 0, ksize - in_size);

	retcode = drm_ioctl_kernel(filp, func, kdata, ioctl->flags);
	if (copy_to_user((void __user *)arg, kdata, out_size) != 0)
		retcode = -EFAULT;
```

几个安全设计：

- **`func = ioctl->func` 用的是内核自己表里的指针**（`drivers/gpu/drm/drm_ioctl.c:drm_ioctl`，注释直接写着 "Do not trust userspace, use our own definition"）。用户态传的 `cmd` 只用来取 nr 和 size，**函数指针永远来自内核的静态表**。
- **`ksize` 取三者的最大值**：用户态传的 size、内核表的 size、方向位算出来的 size。为什么要取最大？因为用户态可能用旧的、更小的结构体调（内核表里的 size 更新）。多出来的部分会被清零，保证处理函数看到的是一个填好的、不会泄露旧栈内容的结构体。
- **128 字节以内走栈上缓冲区**（`char stack_kdata[128]`，`drivers/gpu/drm/drm_ioctl.c:stack_kdata`），超过才 kmalloc。绝大多数 ioctl 的结构体都很小，走栈省一次分配。
- **`copy_from_user` / `copy_to_user`**：数据只在进 ioctl 处理的**那一刻**跨越用户/内核边界。

### G2.6.4 `drm_ioctl_kernel`：内核侧的分权

```c
// drivers/gpu/drm/drm_ioctl.c:800-818
long drm_ioctl_kernel(struct file *file, drm_ioctl_t *func, void *kdata,
		      u32 flags)
{
	struct drm_file *file_priv = file->private_data;
	struct drm_device *dev = file_priv->minor->dev;
	int ret;

	/* Update drm_file owner if fd was passed along. */
	drm_file_update_pid(file_priv);

	if (drm_dev_is_unplugged(dev))
		return -ENODEV;

	ret = drm_ioctl_permit(flags, file_priv);
	if (unlikely(ret))
		return ret;

	return func(dev, kdata, file_priv);
}
```

**`drm_ioctl_kernel` 就是「内核侧」的入口。** 它拿到的 `kdata` 已经是内核内存，`func` 是内核函数指针——**它完全不知道用户态的存在**。

这个分层是 DRM 里最漂亮的设计之一，也是很多别的内核子系统照抄的：

- **用户态侧**（`drm_ioctl`）负责：编码解码、查表、边界检查、`copy_from_user` / `copy_to_user`。
- **内核侧**（`drm_ioctl_kernel`）负责：权限检查、调用处理函数。

好处是：**32 位兼容层可以直接复用内核侧**。`drm_ioc32.c` 里的 compat 函数把 32 位结构体搬成 64 位结构体之后，直接调 `drm_ioctl_kernel()`，不用再走一遍用户态侧的查表逻辑。

### G2.6.5 32 位兼容层

```c
// drivers/gpu/drm/drm_ioc32.c:363-392
long drm_compat_ioctl(struct file *filp, unsigned int cmd, unsigned long arg)
{
	unsigned int nr = DRM_IOCTL_NR(cmd);
	struct drm_file *file_priv = filp->private_data;
	struct drm_device *dev = file_priv->minor->dev;
	drm_ioctl_compat_t *fn;
	int ret;

	/* Assume that ioctls without an explicit compat routine will just
	 * work.  This may not always be a good assumption, but it's better
	 * than always failing.
	 */
	if (nr >= ARRAY_SIZE(drm_compat_ioctls))
		return drm_ioctl(filp, cmd, arg);

	nr = array_index_nospec(nr, ARRAY_SIZE(drm_compat_ioctls));
	fn = drm_compat_ioctls[nr].fn;
	if (!fn)
		return drm_ioctl(filp, cmd, arg);

	drm_dbg_core(dev, "comm=\"%s\", pid=%d, dev=0x%lx, auth=%d, %s\n",
		     current->comm, task_pid_nr(current),
		     (long)old_encode_dev(file_priv->minor->kdev->devt),
		     file_priv->authenticated,
		     drm_compat_ioctls[nr].name);
	ret = (*fn)(filp, cmd, arg);
	if (ret)
		drm_dbg_core(dev, "ret = %d\n", ret);
	return ret;
}
```

同样是查表，只是查的是 `drm_compat_ioctls[]`（`drivers/gpu/drm/drm_ioc32.c:compat_drm_mode_addfb2`）。

这张表里只有 **7 个** ioctl 需要特殊处理（VERSION、GET_UNIQUE、GET_CLIENT、GET_STATS、SET_UNIQUE、UPDATE_DRAW、WAIT_VBLANK、MODE_ADDFB2），因为它们的结构体里有指针或者 `long`，32 位和 64 位布局不一样。

**其余的 ioctl 全部走 `drm_ioctl(filp, cmd, arg)` 原路返回**——因为它们的结构体里全是固定宽度的整数，布局在 32/64 位上完全一致。这就是一个非常划算的工程决策：只处理真正需要处理的，其余的零成本兼容。

### G2.6.6 uapi 头文件放在哪儿，以及它们的规矩

DRM 的用户态 ABI 定义在 `include/uapi/drm/` 下。这个目录是内核的 **uapi 目录**——里面的头文件会被装到 `/usr/include/linux/drm/`，供用户态程序 include。

| 文件 | 内容 |
| --- | --- |
| `include/uapi/drm/drm.h` | 通用 ioctl 定义（VERSION、GET_MAGIC、GEM、PRIME、MODE_*）与通用结构体 |
| `include/uapi/drm/drm_mode.h` | KMS 的结构体与常量（`drm_mode_card_res`、`drm_mode_modeinfo`、对象类型魔数） |
| `include/uapi/drm/drm_fourcc.h` | 像素格式的 FOURCC 定义 |
| `include/uapi/drm/amdgpu_drm.h` | amdgpu 私有 ioctl（`DRM_IOCTL_AMDGPU_*`） |
| `include/uapi/drm/i915_drm.h`、`include/uapi/drm/xe_drm.h` | Intel 私有 ioctl |
| `include/uapi/drm/nouveau_drm.h` | nouveau 私有 ioctl |

**uapi 头文件有一条铁律：不能破坏 ABI。** 一旦某个结构体、某个 ioctl 号发布出去，它就永远不能改——改了用户态就崩。所以 uapi 目录里的东西改起来比内核内部代码克制得多：结构体只能在末尾追加并保留 padding，ioctl 只能加新号，老的永远留着，连「把 `int` 换成 `__u32`」这种在内部代码里天经地义的清理都不允许。

这解释了 `struct drm_mode_card_res` 里那些看起来啰嗦的 `__u64` 指针和 `__u32` 计数——它们不是为了优雅，是为了**在 32 位和 64 位上布局一致**，这样同一份头文件编出来的程序在任何架构上发出来的 ioctl 命令码都一样。

`Documentation/gpu/drm-uapi.rst` 是这一整套约定的正本，写给驱动作者和用户态库作者看。里面还规定了「哪些 ioctl 可以在 render 节点上用」——就是 `DRM_RENDER_ALLOW` 那一套，以及「驱动必须保证 render 节点在没有 master 的情况下也能工作」。

**反过来说，`include/drm/`（内核内部头）里的东西没有这个约束。** `struct drm_file`（`include/drm/drm_file.h:drm_file`）、`struct drm_mode_config`（`include/drm/drm_mode_config.h:drm_mode_config`）——内核随时可以改，因为用户态看不到它们。

所以读 DRM 代码时要分清：**`include/uapi/drm/` 里的是「契约」，`include/drm/` 里的是「实现」。** 看到内核内部结构体变了不用惊讶，那不是 ABI；看到 uapi 结构体变了才是事故。

## G2.7 走一遍 `DRM_IOCTL_MODE_GETRESOURCES`

现在把整条链路串起来。假设用户态要问「你这块卡上有几个 CRTC、几个 connector、几个 encoder」。

### G2.7.1 用户态

```c
struct drm_mode_card_res res;
uint32_t crtc_ids[16], conn_ids[16], enc_ids[16];

memset(&res, 0, sizeof(res));
res.crtc_id_ptr = (uint64_t)(uintptr_t)crtc_ids;
res.connector_id_ptr = (uint64_t)(uintptr_t)conn_ids;
res.encoder_id_ptr = (uint64_t)(uintptr_t)enc_ids;
res.count_crtcs = 16;
res.count_connectors = 16;
res.count_encoders = 16;

ioctl(fd, DRM_IOCTL_MODE_GETRESOURCES, &res);
```

结构体定义（`include/uapi/drm/drm_mode.h:Copyright`）：

```c
// include/uapi/drm/drm_mode.h:253-266
struct drm_mode_card_res {
	__u64 fb_id_ptr;
	__u64 crtc_id_ptr;
	__u64 connector_id_ptr;
	__u64 encoder_id_ptr;
	__u32 count_fbs;
	__u32 count_crtcs;
	__u32 count_connectors;
	__u32 count_encoders;
	__u32 min_width;
	__u32 max_width;
	__u32 min_height;
	__u32 max_height;
};
```

注意这个结构体的设计：**计数和 ID 数组是分离的**。

用户态先分配数组、把指针塞进去、把数组容量填进 `count_*`；内核先把真实数量写回 `count_*`，再往数组里填 ID。

**「指针」是典型的 DRM 1.0 风格**——它是 `__u64` 而不是指针，因为 32 位兼容层需要它宽度固定（否则同一个结构体在 32 位用户态下指针只有 4 字节，布局就变了）。这也是为什么 compat 表里没有 `MODE_GETRESOURCES`：它天然兼容。

### G2.7.2 一步步走

**第 1 步：系统调用入口。**

```c
// fs/ioctl.c:584-601
SYSCALL_DEFINE3(ioctl, unsigned int, fd, unsigned int, cmd, unsigned long, arg)
{
	CLASS(fd, f)(fd);
	int error;

	if (fd_empty(f))
		return -EBADF;

	error = security_file_ioctl(fd_file(f), cmd, arg);
	if (error)
		return error;

	error = do_vfs_ioctl(fd_file(f), fd, cmd, arg);
	if (error == -ENOIOCTLCMD)
		error = vfs_ioctl(fd_file(f), cmd, arg);

	return error;
}
```

三步：LSM 检查（`security_file_ioctl`）、`do_vfs_ioctl()` 处理那些特殊的 `cmd`（比如 `FIOCLEX` 这种 VFS 自己的 magic，`fs/ioctl.c:vfs_ioctl`）、最后 `vfs_ioctl()`（`fs/ioctl.c:FIOCLEX`）调用 `filp->f_op->unlocked_ioctl`。

DRM 的 `unlocked_ioctl` 就是 `drm_ioctl`（在 `amdgpu_driver_kms_fops` 里，`.unlocked_ioctl = drm_ioctl`，`drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:amdgpu_driver_kms_fops`）。

**第 2 步：`drm_ioctl` 查表。**

`cmd = 0xc04064a0`。`DRM_IOCTL_NR(cmd)` = 0xA0 = 160。0xA0 不在 `[0x40, 0xA0)` 里，所以走核心分支：

```c
// drivers/gpu/drm/drm_ioctl.c:868-871
		if (nr >= DRM_CORE_IOCTL_COUNT)
			goto err_i1;
		nr = array_index_nospec(nr, DRM_CORE_IOCTL_COUNT);
		ioctl = &drm_ioctls[nr];
```

`DRM_CORE_IOCTL_COUNT` = `ARRAY_SIZE(drm_ioctls)`（`drivers/gpu/drm/drm_ioctl.c:DRM_CORE_IOCTL_COUNT`）。查到的表项是：

```c
// drivers/gpu/drm/drm_ioctl.c:678
	DRM_IOCTL_DEF(DRM_IOCTL_MODE_GETRESOURCES, drm_mode_getresources, 0),
```

`flags = 0`——**没有 `DRM_MASTER`，没有 `DRM_AUTH`，也没有 `DRM_RENDER_ALLOW`**。

这意味着：render 客户端**可以**调用它！因为最后一条规则是「没有 `DRM_RENDER_ALLOW` 的 ioctl，render 客户端不许用」……等等，反过来读：`!(flags & DRM_RENDER_ALLOW) && drm_is_render_client(file_priv)` → render 客户端被拒。

所以 flags=0 时，render 客户端**会被拒**。这符合语义：查询显示拓扑属于显示侧的事，render 节点是给计算用的，不该暴露显示拓扑（虽然暴露了也没什么危害，但 DRM 的默认是「没显式放开就不给」）。

而 primary 客户端（非 master、未认证）可以调用——因为 `flags = 0` 时四条规则全部不触发。

**第 3 步：数据搬运。**

`in_size = out_size = _IOC_SIZE(cmd) = 64`。用户传的 cmd 和内核表里的 cmd 一致，所以 `drv_size` 也等于 64。`ksize = 64`。64 ≤ 128，所以 `kdata` 指向栈上的 `stack_kdata[128]`。

`copy_from_user(kdata, arg, 64)` 把用户的 `drm_mode_card_res` 搬进内核栈；因为 64 == in_size，不补零。

**第 4 步：`drm_ioctl_kernel` → 权限检查 → 处理函数。**

`drm_ioctl_permit(0, file_priv)` 四条规则都不触发，返回 0。然后：

```c
// drivers/gpu/drm/drm_ioctl.c:817-817
	return func(dev, kdata, file_priv);
```

`func` = `drm_mode_getresources`。

### G2.7.3 `drm_mode_getresources` 干了什么

```c
// drivers/gpu/drm/drm_mode_config.c:95-125
int drm_mode_getresources(struct drm_device *dev, void *data,
			  struct drm_file *file_priv)
{
	struct drm_mode_card_res *card_res = data;
	struct drm_framebuffer *fb;
	struct drm_connector *connector;
	struct drm_crtc *crtc;
	struct drm_encoder *encoder;
	int count, ret = 0;
	uint32_t __user *fb_id;
	uint32_t __user *crtc_id;
	uint32_t __user *connector_id;
	uint32_t __user *encoder_id;
	struct drm_connector_list_iter conn_iter;

	if (!drm_core_check_feature(dev, DRIVER_MODESET))
		return -EOPNOTSUPP;

	mutex_lock(&file_priv->fbs_lock);
	count = 0;
	fb_id = u64_to_user_ptr(card_res->fb_id_ptr);
	list_for_each_entry(fb, &file_priv->fbs, filp_head) {
		if (count < card_res->count_fbs &&
		    put_user(fb->base.id, fb_id + count)) {
			mutex_unlock(&file_priv->fbs_lock);
			return -EFAULT;
		}
		count++;
	}
	card_res->count_fbs = count;
	mutex_unlock(&file_priv->fbs_lock);
```

几个细节：

- **`drm_core_check_feature(dev, DRIVER_MODESET)`**：不支持 modeset 的驱动直接 `-EOPNOTSUPP`。
- **framebuffer 只返回本客户端持有的**（`list_for_each_entry(fb, &file_priv->fbs, ...)`）。CRTC 和 encoder 是全局的（`drm_for_each_crtc(dev)`），但 connector 还要过 `drm_lease_held()`——这是 DRM 输出租约（lease）机制：虚拟机里可以把某个显示器「租」给一个专用的 guest。
- **`put_user()` 逐个写回用户空间**，写失败返回 `-EFAULT`。
- **`count` 是真实数量**，会覆盖用户态传入的 `count_*`。用户态拿 `count_crtcs` 就知道实际有多少个。

理解这个结构体，要理解它背后的一次「两阶段协议」。

DRM 1.0 的 ioctl 几乎都是「一次往返」的风格：调一次，返回结果。但 `MODE_GETRESOURCES` 的结果是一个**变长数组**——一块卡可能有 1 个 connector，也可能有 8 个。内核不可能提前知道数量。

于是有了这个「先给容量，再拿内容」的两阶段：

1. **用户态**：分配数组（比如 `uint32_t crtc_ids[16]`），把指针塞进 `crtc_id_ptr`，把容量 16 写进 `count_crtcs`。
2. **内核**：遍历链表数出真实数量 `count`，写回 `count_crtcs`；同时**最多**填 `count_crtcs` 个 ID 进数组——注意那个双重条件 `if (count < card_res->count_crtcs && put_user(...))`：既不越界写，也尽量用满用户给的容量。
3. **用户态**：读回 `count_crtcs`。如果它恰好等于 16，说明数组可能被装满了，得重新分配再来一轮。

「可能装不满」这件事本身有点别扭，但它是 **DRM 1.0 兼容性的产物**：早年的 DRM 协议没有「返回变长数组」的标准做法，就只能在同一个结构体里塞指针。

**为什么 `crtc_id_ptr` 是 `__u64` 而不是 `__u64 __user *`**：因为结构体本身要能从 32 位用户态原样传上来。

32 位下指针只有 4 字节，如果直接用指针，同一份 uapi 头文件在 32/64 位上编出来的结构体大小就不同了，ioctl 的 size 段对不上。

统一成 64 位整数，布局就固定了；32 位用户态把指针塞进去时，内核用 `u64_to_user_ptr()` 转回来（`drivers/gpu/drm/drm_mode_config.c:u64_to_user_ptr`）。

这也是 `drm_compat_ioctls[]`（`drivers/gpu/drm/drm_ioc32.c:compat_drm_mode_addfb2`）里**没有** `MODE_GETRESOURCES` 的原因：它天然兼容，不需要额外的转换函数。

**最后一步**：`drm_ioctl` 里的 `copy_to_user((void __user *)arg, kdata, out_size)` 把填好的 `drm_mode_card_res` 拷回用户态。用户态再按 `count_*` 去读那些数组。

**整条链路汇总：**

| 步骤 | 函数 | 位置 |
| --- | --- | --- |
| 1 | `sys_ioctl` | `fs/ioctl.c:SYSCALL_DEFINE3` |
| 2 | `vfs_ioctl` → `filp->f_op->unlocked_ioctl` | `fs/ioctl.c:vfs_ioctl` |
| 3 | `drm_ioctl`（查表） | `drivers/gpu/drm/drm_ioctl.c:drm_ioctl` |
| 4 | `copy_from_user` → `kdata` | 同上 |
| 5 | `drm_ioctl_kernel` | `drivers/gpu/drm/drm_ioctl.c:drm_ioctl_kernel` |
| 6 | `drm_ioctl_permit` | `drivers/gpu/drm/drm_ioctl.c:drm_ioctl_permit` |
| 7 | `drm_mode_getresources` | `drivers/gpu/drm/drm_mode_config.c:drm_mode_getresources` |
| 8 | `copy_to_user` | 同上 |

## G2.8 模式设置（KMS）：四类对象与两代协议

### G2.8.1 `struct drm_mode_config`：显示子系统的全部状态

KMS 的所有状态都挂在 `struct drm_mode_config`（`include/drm/drm_mode_config.h:drm_mode_config`）里，它内嵌在 `struct drm_device` 中。核心字段：

| 字段 | 行号 | 内容 |
| --- | --- | --- |
| `mutex` | `include/drm/drm_mode_config.h:mutex` | 「modeset 大锁」，保护一切没被更细粒度锁保护的东西。注释里自己都写着 "the big scary modeset BKL" |
| `connection_mutex` | `include/drm/drm_mode_config.h:connection_mutex` | 保护 connector 状态与 connector→encoder→CRTC 路由链 |
| `object_idr` | `include/drm/drm_mode_config.h:object_idr` | **所有 KMS 对象的 ID 分配器**（fb、crtc、connector、plane 统一编号） |
| `tile_idr` | `include/drm/drm_mode_config.h:tile_idr` | 单独给 tiled sink 用的 ID 空间 |
| `fb_list` / `num_fb` | `include/drm/drm_mode_config.h:fb_list` / `include/drm/drm_mode_config.h:num_fb` | 全局 framebuffer 链表 |
| `crtc_list` / `num_crtc` | `include/drm/drm_mode_config.h:crtc_list` / `include/drm/drm_mode_config.h:num_crtc` | CRTC 链表 |
| `connector_list` / `num_connector` | `include/drm/drm_mode_config.h:connector_list` / `include/drm/drm_mode_config.h:num_connector` | connector 链表 |
| `encoder_list` / `num_encoder` | `include/drm/drm_mode_config.h:encoder_list` / `include/drm/drm_mode_config.h:num_encoder` | encoder 链表 |
| `plane_list` / `num_total_plane` | `include/drm/drm_mode_config.h:plane_list` / `include/drm/drm_mode_config.h:num_total_plane` | plane 链表 |
| `property_list` | `include/drm/drm_mode_config.h:property_list` | 全局 property 链表 |

初始化在 `drmm_mode_config_init()`：

```c
// drivers/gpu/drm/drm_mode_config.c:625-651
int drmm_mode_config_init(struct drm_device *dev)
{
	int ret;

	mutex_init(&dev->mode_config.mutex);
	drm_modeset_lock_init(&dev->mode_config.connection_mutex);
	mutex_init(&dev->mode_config.idr_mutex);
	mutex_init(&dev->mode_config.fb_lock);
	mutex_init(&dev->mode_config.blob_lock);
	INIT_LIST_HEAD(&dev->mode_config.fb_list);
	INIT_LIST_HEAD(&dev->mode_config.crtc_list);
	INIT_LIST_HEAD(&dev->mode_config.connector_list);
	INIT_LIST_HEAD(&dev->mode_config.encoder_list);
	INIT_LIST_HEAD(&dev->mode_config.property_list);
	INIT_LIST_HEAD(&dev->mode_config.property_blob_list);
	INIT_LIST_HEAD(&dev->mode_config.plane_list);
	INIT_LIST_HEAD(&dev->mode_config.colorop_list);
	INIT_LIST_HEAD(&dev->mode_config.privobj_list);
	idr_init_base(&dev->mode_config.object_idr, 1);
	idr_init_base(&dev->mode_config.tile_idr, 1);
	ida_init(&dev->mode_config.connector_ida);
	spin_lock_init(&dev->mode_config.connector_list_lock);

	init_llist_head(&dev->mode_config.connector_free_list);
	INIT_WORK(&dev->mode_config.connector_free_work, drm_connector_free_work_fn);

	ret = drm_mode_create_standard_properties(dev);
```

**五类 KMS 对象的硬件含义**（这是理解 KMS 的关键，必须和硬件对上）：

| KMS 对象 | 对应的硬件 | 数量特征 | 注册函数 |
| --- | --- | --- | --- |
| **CRTC** | 显示控制器：把 framebuffer 按时序扫描出来，产生像素流 | 一块卡有几个显示输出就有几个 CRTC | `drm_crtc_init_with_planes()`（`drivers/gpu/drm/drm_crtc.c:drm_crtc_init_with_planes`） |
| **Encoder** | 编码器：把 CRTC 的像素流转成某种信号协议（DP/HDMI/DSI/VGA） | 一个 CRTC 可以有多个 encoder（DP++ 场景） | `drm_encoder_init()`（`drivers/gpu/drm/drm_encoder.c:drm_encoder_init`） |
| **Connector** | 物理接口：DP 口、HDMI 口 | 一个输出口一个 | `drm_connector_init()`（`drivers/gpu/drm/drm_connector.c:drm_connector_init`） |
| **Plane** | 硬件合成器的一层：把若干块内存按位置、缩放、alpha 混合成一张图 | 通常比 CRTC 多（每个 CRTC 有主 plane + overlay plane） | `drm_universal_plane_init()`（`include/drm/drm_plane.h:drm_universal_plane_init`） |
| **Framebuffer** | 一块被硬件能读到的内存 + 格式描述 | 不属于 `mode_config` 的四类，但共用 `object_idr` | `drm_framebuffer_init()` |

**注意「plane 数量 > CRTC 数量」不是软件抽象，是硬件事实**：一块 4K 屏的桌面要叠视频窗口，硬件至少要两层合成单元。plane 的 zpos（层叠顺序）、src/dst 矩形、格式、亮度，都是「plane 能不能同时上硬件」这个问题的产物。

### G2.8.2 legacy modeset vs atomic modeset

**legacy（DRM 1.0）** 是「一条 ioctl 改一件事」的模型：

- `DRM_IOCTL_MODE_SETCRTC`（`include/uapi/drm/drm.h:DRM_IOCTL_MODE_SETCRTC`，nr = 0xA2）改 CRTC：设 fb、设位置、设 mode。
- `DRM_IOCTL_MODE_SETPLANE` 改 plane。
- `DRM_IOCTL_MODE_ADDFB2` 加 framebuffer。
- 各自带 `DRM_MASTER` 标志。

每个 ioctl 单独生效，中间状态是可见的。核心实现是 `drm_mode_setcrtc()`（`drivers/gpu/drm/drm_crtc.c:drm_mode_setcrtc`）。

**legacy 的问题在硬件上是硬伤。** 假设你要换分辨率：一块 4K 屏从 1920x1080 切到 3840x2160，这不是一个操作，而是**至少三四个必须原子完成的动作**：改 CRTC 的时序寄存器、关掉旧的 plane、把新的 framebuffer 挂上去、重新使能 plane。在 legacy 模型下，这些是多个独立的 ioctl，每个都会短暂地生效。

而显示硬件有个硬约束：**扫描引擎不能停在「配置了一半」的状态**。很多 GPU 一旦 CRTC 被使能而 framebuffer 尺寸不匹配，就会输出黑屏、闪黑、甚至触发硬件看门狗。更糟的是，legacy 路径里每个 ioctl 各自拿锁、各自提交，中途失败就会留下一个不一致的显示状态。

**atomic** 引入的解决方案是：**用户态描述「我想要什么」，内核一次性验证并一次性提交。**

用户态传一个 `struct drm_mode_atomic`（`include/uapi/drm/drm.h:DRM_IOCTL_MODE_ATOMIC`，nr = 0xBC），里面是三组平行数组：对象 ID 列表、每个对象的 property 数量、每个 property 的 ID 和值。

内核侧 `drm_mode_atomic_ioctl()`（`drivers/gpu/drm/drm_atomic_uapi.c:drm_mode_atomic_ioctl`）：

1. 检查驱动支持 atomic（`drm_core_check_feature(dev, DRIVER_ATOMIC)`，`drivers/gpu/drm/drm_atomic_uapi.c:drm_core_check_feature`）。
2. 检查用户态开了 atomic cap（`file_priv->atomic`，`drivers/gpu/drm/drm_atomic_uapi.c:file_priv`）。**这个 cap 是显式协商的**——用户态必须先调 `DRM_IOCTL_SET_CLIENT_CAP` 声明「我懂 atomic 协议」，否则内核拒绝。这是为了防止老用户态误调。
3. `drm_atomic_commit_alloc(dev)` 建一个 `struct drm_atomic_commit`。
4. 遍历对象列表，对每个对象调 `drm_atomic_set_property()`（`drivers/gpu/drm/drm_atomic_uapi.c:drm_atomic_set_property`）把 property 值写进对象的 state。
5. 提交。

提交的核心：

```c
// drivers/gpu/drm/drm_atomic.c:1868-1884
int drm_atomic_commit(struct drm_atomic_commit *state)
{
	struct drm_mode_config *config = &state->dev->mode_config;
	struct drm_printer p = drm_info_printer(state->dev->dev);
	int ret;

	if (drm_debug_enabled(DRM_UT_STATE))
		drm_atomic_print_new_state(state, &p);

	ret = drm_atomic_check_only(state);
	if (ret)
		return ret;

	drm_dbg_atomic(state->dev, "committing %p\n", state);

	return config->funcs->atomic_commit(state->dev, state, false);
}
```

**`drm_atomic_check_only()`（`drm_atomic.c:drm_atomic_check_only`）是「验证」阶段**：逐个检查 plane、CRTC、connector 的新旧状态是否自洽（`drm_atomic_plane_check()`、`drm_atomic_crtc_check()`、`drm_atomic_connector_check()`）。

任何一项不合法就整体拒绝，**不改动任何硬件**。

然后才是「提交」阶段：驱动的 `atomic_commit` 回调。驱动的通用 helper 是：

```c
// drivers/gpu/drm/drm_atomic_helper.c:1113-1138
int drm_atomic_helper_check(struct drm_device *dev,
			    struct drm_atomic_commit *state)
{
	int ret;

	ret = drm_atomic_helper_check_modeset(dev, state);
	if (ret)
		return ret;

	if (dev->mode_config.normalize_zpos) {
		ret = drm_atomic_normalize_zpos(dev, state);
		if (ret)
			return ret;
	}

	ret = drm_atomic_helper_check_planes(dev, state);
	if (ret)
		return ret;

	if (state->legacy_cursor_update)
		state->async_update = !drm_atomic_helper_async_check(dev, state);

	drm_self_refresh_helper_alter_state(state);

	return ret;
}
```

`drm_atomic_helper_check_modeset()`（`drivers/gpu/drm/drm_atomic_helper.c:drm_atomic_helper_check_modeset`）是硬件约束的集中体现：

检查 CRTC 的时序能不能被当前 encoder 支持、plane 的尺寸/格式/位置是否落在 CRTC 的能力范围内、多个 plane 的 zpos 是否冲突、CRTC 的 active 变化是否和 plane 的 enable 状态匹配。

### G2.8.3 为什么 KMS 决策放在用户态

这是 KMS 设计里最反直觉的一点：**明明是显示硬件的状态，为什么要让用户态决定？**

答案在于 **DRM 的一条基本原则：内核不替用户态做「策略」决策，只做「能力校验」和「原子执行」。**

理由有四层：

**第一，策略是桌面环境的领域知识。** 「两个显示器要不要镜像」「窗口应该放在哪个屏上」「多屏的缩放比例」——这些是 compositor 的决定，不是内核的。内核如果替用户态决定，桌面环境就没法定制。

**第二，atomic 的核心价值恰恰在于「用户态已经算好了」。** atomic 的意义不是「一次提交」，而是**用户态可以自己做全局的可行性分析**。

旧模型里，用户态改 CRTC 之后才知道 plane 不匹配，于是再改 plane，但改 plane 又可能让另一个 CRTC 不匹配……只能来回试。

atomic 模型里，用户态手里有完整的显示状态（它自己维护了一份「每个 connector 接哪个 CRTC、每个 plane 放什么」的模型），可以一次性算出所有约束并提交。

这就是 `drm_atomic_helper_check_modeset()` 存在的意义：**它是内核替用户态「把关」的最后一道门，但不是替用户态做决策。** 用户态可以先用 `DRM_MODE_ATOMIC_TEST_ONLY` 标志试提交一次（`drm_atomic_uapi.c:drm_mode_atomic_ioctl`），内核只校验不提交，失败就返回错误，用户态据此调整。

### G2.8.4 一次分辨率切换：两种协议的实际差别

假设用户要把 1920x1080 切成 3840x2160。这不是「改一个数」，硬件上要动好几样东西：

- CRTC 的时序寄存器（像素时钟、行/列总长、同步脉冲位置）
- 挂在 CRTC 上的 plane 的源矩形和目标矩形
- plane 指向的 framebuffer 及其尺寸
- encoder 的信令速率（4K60 要跑的链路带宽是 1080p60 的好几倍）

**legacy 怎么做**：一串独立的 ioctl。

```
ioctl(fd, DRM_IOCTL_MODE_ADDFB2, &fb2);        // 先创建一个 4K 的 framebuffer
ioctl(fd, DRM_IOCTL_MODE_SETPLANE, &plane);     // 把 plane 指向新 fb
ioctl(fd, DRM_IOCTL_MODE_SETCRTC, &crtc);       // 改 CRTC 的 mode
```

这三个 ioctl 各自拿锁、各自提交。中间任何一步失败，屏幕上就是一个「半改完」的状态。更麻烦的是**顺序不能随便调**：如果先改了 CRTC 的时序而 plane 还指着旧尺寸的 fb，扫描引擎会按新的时序去读一块尺寸不对的显存——硬件要么输出花屏，要么直接触发超时。

legacy 的补救办法是：内核在每一步内部都做检查，发现不一致就拒绝那一步，让用户态回滚。**但「回滚」是用户态的责任**，而且用户态并不知道硬件此刻到底处于什么状态。

**atomic 怎么做**：一次提交。

用户态先算好最终状态——「CRTC 0 用 mode X，plane 0 指向 fb 2，缩放是 1:1，zpos 是 0」——然后填进三组平行数组：

```
objs        = [ CRTC_ID, PLANE_ID, FB_ID ]
count_props = [ 3,       2,        1      ]
props       = [ MODE_ID, CRTC_ID, ... FB_ID, ... ]
prop_values = [ &mode,  1,        &fb_handle ]
```

内核侧 `drm_mode_atomic_ioctl()`（`drivers/gpu/drm/drm_atomic_uapi.c:drm_mode_atomic_ioctl`）逐个对象调 `drm_atomic_set_property()`：

```c
// drivers/gpu/drm/drm_atomic_uapi.c:1210-1222
int drm_atomic_set_property(struct drm_atomic_commit *state,
			    struct drm_file *file_priv,
			    struct drm_mode_object *obj,
			    struct drm_property *prop,
			    u64 prop_value,
			    bool async_flip)
{
	struct drm_mode_object *ref;
	u64 old_val;
	int ret;

	if (!drm_property_change_valid_get(prop, prop_value, &ref))
		return -EINVAL;
```

注意 `drm_property_change_valid_get()`：**每个 property 值在写进去之前就要过一次合法性检查**。

property 是「一个带类型的名字-值对」——比如 `DPMS` 只能是 On/Off/Bluetooth，`"MODE"` 指向一个 mode blob。

property 机制让「改一个属性」变成一个通用的、可扩展的操作，而不需要为每个新特性增加一个 ioctl。

这也是为什么 KMS 的对象 ID 是**带类型的**（`include/uapi/drm/drm_mode.h:Copyright`）：

```c
#define DRM_MODE_OBJECT_CRTC 0xcccccccc
#define DRM_MODE_OBJECT_CONNECTOR 0xc0c0c0c0
#define DRM_MODE_OBJECT_ENCODER 0xe0e0e0e0
#define DRM_MODE_OBJECT_PROPERTY 0xb0b0b0b0
#define DRM_MODE_OBJECT_BLOB 0xbbbbbbbb
#define DRM_MODE_OBJECT_PLANE 0xeeeeeeee
#define DRM_MODE_OBJECT_COLOROP 0xfafafafa
```

这些魔数看着费解，其实是为了让**用户态一眼看出 ID 是哪类对象**——`0xcccccccc` 结尾的必然是 CRTC，`0xeeeeeeee` 结尾的必然是 plane。

ID 本身是 `object_idr` 里的一个小整数（`include/drm/drm_mode_config.h:drm_mode_config`），用户态在构造请求时必须自己把「类型标记」和「小整数」拼起来（`id | type`），内核再靠低位区分。

所有 property 都写完之后，状态进入 `drm_atomic_check_only()`（`drivers/gpu/drm/drm_atomic.c:drm_atomic_check_only`）做全局校验：

- 每个 plane 的新 src/dst 矩形是否在 fb 的尺寸内？
- plane 的格式是否被 CRTC 支持？
- zpos 是否冲突？同一个 CRTC 上有没有两个 plane 抢同一个硬件层？
- CRTC 的 mode 是否被它当前的 encoder 支持？

任何一条不满足，**整个提交被拒绝，硬件一个寄存器都不动**。

校验通过后，才进驱动的 `atomic_commit` 回调，由驱动把这套「目标状态」翻译成寄存器操作。

**这就是 atomic 的全部意义**：不是「一次 ioctl」，而是「**要么全做，要么全不做**」。硬件在任意时刻看到的都是自洽的显示状态。

**第三，硬件差异太大，只有驱动和用户态配合才能算清楚。** 「这块屏支持哪些分辨率」是 EDID + 驱动能力表的事；「用户想要什么」是应用的事。这两件事必须分开。

**第四，原子性需要「一次性」拿到所有信息。** 只有当用户态已经决定了全部目标状态，内核才能在一次加锁、一次硬件编程里完成所有变更。如果内核要自己决定，那它就得在持有大锁的时候去「猜」用户想要什么。

所以整个 KMS 的分工是：

| 谁 | 负责什么 |
| --- | --- |
| 用户态（compositor） | **策略**：显示拓扑、分辨率选择、哪个窗口放哪 |
| DRM 核心 | **能力边界**：ID 分配、锁、状态对象、提交顺序 |
| 驱动 | **硬件能力**：寄存器怎么写、哪些组合硬件做不到 |
| `drm_atomic_helper_check_modeset()` | **交叉验证**：把「用户态想要的」和「硬件能做的」对一遍 |

### G2.8.5 像素是怎么真的亮起来的

前面讲的都是「数据结构」，这一节把它们接回硬件。

**用户态合成器**（Mutter / Weston / KWin / 浏览器自己的合成器）把一帧画面切成若干张图：主图层、带 alpha 的叠加层、光标层。每层对应一个 plane。它收集到的信息是：

- 这个 plane 用哪个 framebuffer（fb id）
- 从 framebuffer 的哪个矩形取（src）、贴到屏幕的哪个矩形（dst）
- 层叠顺序（zpos）、像素格式、是否 blend
- CRTC 用哪个 mode、接哪个 connector

**这整份快照一次性交给内核**（`DRM_IOCTL_MODE_ATOMIC`，`include/uapi/drm/drm.h:DRM_IOCTL_MODE_ATOMIC`）。内核拿到后**先 check，再 commit**，两步都不能省：

**第一步：check —— 全部一起验，验不过就一个都不做。**

- `drm_atomic_helper_check()`（`drivers/gpu/drm/drm_atomic_helper.c:drm_atomic_helper_check`）是总入口
- 它调 `drm_atomic_helper_check_planes()`（同文件 `drivers/gpu/drm/drm_atomic_helper.c:drm_atomic_helper_check_planes`）逐个 plane 验：格式这个 plane 支不支持、dst 矩形有没有超出 CRTC 的可见区、zpos 有没有冲突，最后交给**驱动自己的** `atomic_check` 回调
- 再调 `drm_atomic_helper_check_modeset()`（同文件 `drivers/gpu/drm/drm_atomic_helper.c:drm_atomic_helper_check_modeset`）验显示链路：mode 变了没有、enable 和 connector_mask 对不对得上、connector 有没有能驱动它的 encoder

**第二步：commit —— 驱动把状态翻译成寄存器写。**

`drm_atomic_commit()`（`drivers/gpu/drm/drm_atomic.c:drm_atomic_commit`）最终走到 `drm_atomic_helper_commit()`（`drivers/gpu/drm/drm_atomic_helper.c:drm_atomic_helper_commit`），驱动在这里写硬件。

**硬件上发生了什么：**

- `struct drm_mode_modeinfo`（`include/uapi/drm/drm_mode.h:Copyright`）里的 `clock`、`htotal`、`vtotal`、`hsync_start/end`、`vsync_start/end`，被写进显示控制器的**时序发生器**。`htotal`/`vtotal` 决定一帧的总周期，`clock` 是像素时钟——刷新率就是 `clock / (htotal * vtotal)`。这就是为什么 modeset 本质上是「改时序寄存器」。
- 每个 plane 的 fb 地址、格式、src/dst 矩形、alpha，被写进**合成器单元**的取数参数。硬件扫描引擎按 `htotal × vtotal` 的节奏一行行把像素从显存读出来、缩放、混合、输出。
- encoder 再把像素流编码成 DP 的 8b/10b 或 HDMI 的 TMDS 信号送出去。

**为什么决策必须在用户态？** 因为要满足的约束是**全局的、互相冲突的**：哪个 plane 分配到哪个 zpos、哪个 CRTC 带哪个 connector、要不要为了省带宽改用压缩格式、显存带宽够不够支撑两个 4K 输出。这些约束之间要解一个组合优化问题，而**只有用户态知道全局意图**（窗口叠了几层、有没有视频要硬解、要不要省电）。

内核只做两件事：验（能不能做到）和落（把状态写下去）。legacy 的 `DRM_IOCTL_MODE_SETCRTC`（`drivers/gpu/drm/drm_crtc.c:drm_mode_setcrtc`）做不到「全有或全无」——它一次只改一个 CRTC 的 fb，中途失败就可能停在半配置状态，屏幕上就是黑屏或撕裂。atomic 的价值就在这里。

## G2.9 计算侧：render 节点上的 `DRM_IOCTL_AMDGPU_CS`

前九节讲的都是显示侧。计算侧走的是**完全相同的派发机制**，只是落在驱动自己的表上。

### G2.9.1 命令码落在驱动段

```c
// include/uapi/drm/amdgpu_drm.h:64-69
#define DRM_IOCTL_AMDGPU_GEM_CREATE	DRM_IOWR(DRM_COMMAND_BASE + DRM_AMDGPU_GEM_CREATE, union drm_amdgpu_gem_create)
#define DRM_IOCTL_AMDGPU_GEM_MMAP	DRM_IOWR(DRM_COMMAND_BASE + DRM_AMDGPU_GEM_MMAP, union drm_amdgpu_gem_mmap)
#define DRM_IOCTL_AMDGPU_CTX		DRM_IOWR(DRM_COMMAND_BASE + DRM_AMDGPU_CTX, union drm_amdgpu_ctx)
#define DRM_IOCTL_AMDGPU_BO_LIST	DRM_IOWR(DRM_COMMAND_BASE + DRM_AMDGPU_BO_LIST, union drm_amdgpu_bo_list)
#define DRM_IOCTL_AMDGPU_CS		DRM_IOWR(DRM_COMMAND_BASE + DRM_AMDGPU_CS, union drm_amdgpu_cs)
#define DRM_IOCTL_AMDGPU_INFO		DRM_IOW(DRM_COMMAND_BASE + DRM_AMDGPU_INFO, struct drm_amdgpu_info)
```

`DRM_AMDGPU_CS = 0x04`（`include/uapi/drm/amdgpu_drm.h:DRM_AMDGPU_CS`），加上 `DRM_COMMAND_BASE = 0x40`，nr = **0x44**。落在 `[0x40, 0xA0)` 里 → **驱动私有段**。

驱动表：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:3105-3116
const struct drm_ioctl_desc amdgpu_ioctls_kms[] = {
	DRM_IOCTL_DEF_DRV(AMDGPU_GEM_CREATE, amdgpu_gem_create_ioctl, DRM_AUTH|DRM_RENDER_ALLOW),
	DRM_IOCTL_DEF_DRV(AMDGPU_CTX, amdgpu_ctx_ioctl, DRM_AUTH|DRM_RENDER_ALLOW),
	DRM_IOCTL_DEF_DRV(AMDGPU_VM, amdgpu_vm_ioctl, DRM_AUTH|DRM_RENDER_ALLOW),
	DRM_IOCTL_DEF_DRV(AMDGPU_SCHED, amdgpu_sched_ioctl, DRM_MASTER),
	DRM_IOCTL_DEF_DRV(AMDGPU_BO_LIST, amdgpu_bo_list_ioctl, DRM_AUTH|DRM_RENDER_ALLOW),
	DRM_IOCTL_DEF_DRV(AMDGPU_FENCE_TO_HANDLE, amdgpu_cs_fence_to_handle_ioctl, DRM_AUTH|DRM_RENDER_ALLOW),
	/* KMS */
	DRM_IOCTL_DEF_DRV(AMDGPU_GEM_MMAP, amdgpu_gem_mmap_ioctl, DRM_AUTH|DRM_RENDER_ALLOW),
	DRM_IOCTL_DEF_DRV(AMDGPU_GEM_WAIT_IDLE, amdgpu_gem_wait_idle_ioctl, DRM_AUTH|DRM_RENDER_ALLOW),
	DRM_IOCTL_DEF_DRV(AMDGPU_CS, amdgpu_cs_ioctl, DRM_AUTH|DRM_RENDER_ALLOW),
	DRM_IOCTL_DEF_DRV(AMDGPU_INFO, amdgpu_info_ioctl, DRM_AUTH|DRM_RENDER_ALLOW),
```

注意这个表是**稀疏的**：`AMDGPU_GEM_CREATE` 的下标是 0，`AMDGPU_CTX` 是 2，`AMDGPU_BO_LIST` 是 3，`AMDGPU_CS` 是 4，`AMDGPU_VM` 是 0x13，`AMDGPU_USERQ` 是 0x16……中间全是空洞。

`num_ioctls = ARRAY_SIZE(amdgpu_ioctls_kms)` 就是最大下标 + 1。

空洞处的 `func` 是 NULL，`drm_ioctl` 里有这个检查（`drivers/gpu/drm/drm_ioctl.c:func`）：`if (unlikely(!func)) { retcode = -EINVAL; goto err_i1; }`。

### G2.9.2 处理函数

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c:1443-1466
int amdgpu_cs_ioctl(struct drm_device *dev, void *data, struct drm_file *filp)
{
	struct amdgpu_device *adev = drm_to_adev(dev);
	struct amdgpu_bo_list_entry *e;
	struct amdgpu_cs_parser parser;
	int r;

	if (amdgpu_ras_intr_triggered())
		return -EHWPOISON;

	if (!adev->accel_working)
		return -EBUSY;

	PM_RUNTIME_ACQUIRE_IF_ENABLED_AUTOSUSPEND(dev->dev, lock);

	r = PM_RUNTIME_ACQUIRE_ERR(&lock);
	if (r)
		return r;

	r = amdgpu_cs_parser_init(&parser, adev, filp, data);
	if (r) {
		drm_err_ratelimited(dev, "Failed to initialize parser %d!\n", r);
		return r;
	}
```

**这个函数就是「内核 GPU 编程接口」的样子。** 它拿到的 `data` 是已经从用户态拷进内核的 `union drm_amdgpu_cs`（里面有 ring 编号、IB 的地址和长度、上下文句柄、栅栏句柄），`filp` 是发起方的上下文。

值得注意的三件事：

- **`amdgpu_ras_intr_triggered()` → `-EHWPOISON`**：RAS（Reliability、Availability、Serviceability）机制。如果 GPU 之前发生过 page fault，硬件状态已经被污染，此时继续提交命令会让内核状态和硬件状态永久不一致，所以直接拒绝。这是硬件约束直接翻译成 ioctl 返回值。
- **`adev->accel_working`**：GPU 已经彻底挂掉（比如之前超时了）就返回 `-EBUSY`。
- **运行时电源管理**（`PM_RUNTIME_ACQUIRE_*`）：提交命令前必须把 GPU 从 runtime suspend 里唤醒。

`amdgpu_cs_pass1` / `amdgpu_cs_pass2` 是两遍扫描：pass1 走一遍用户态给的命令流，统计需要多少显存、哪些 buffer 要 pin 住；pass2 真正把命令写进 GPU 的 ring buffer。这是「用户态给一份命令流，内核负责把它变成硬件能执行的东西」的具体形态。

### G2.9.3 三个节点的视角对照

| | `/dev/dri/card0` | `/dev/dri/renderD128` |
| --- | --- | --- |
| 打开后的 `minor->type` | `DRM_MINOR_PRIMARY` | `DRM_MINOR_RENDER` |
| 有 `struct drm_master` 吗 | 有（`drm_master_open()`） | **没有** |
| `DRM_IOCTL_MODE_SETCRTC` | master 可以 | **-EACCES** |
| `DRM_IOCTL_MODE_GETRESOURCES` | 可以 | **-EACCES**（flags=0，render 白名单没放开） |
| `DRM_IOCTL_AMDGPU_CS` | 需要先认证 | **直接可以** |
| `DRM_IOCTL_VERSION` | 可以 | 可以（`DRM_RENDER_ALLOW`） |
| `DRM_IOCTL_PRIME_HANDLE_TO_FD` | 可以 | 可以（`DRM_RENDER_ALLOW`） |
| 有 DRM-Master 认证流程 | 要 | **不需要** |

**「GPU 计算的读者怎么用」**：打开 `/dev/dri/renderD128`，然后就能直接 `ioctl(fd, DRM_IOCTL_AMDGPU_CS, &cs)` 提交命令流，不需要任何图形服务器、任何认证、任何 root 权限（只要文件权限允许）。这就是 9.4.3 那套设计的兑现。

### G2.9.4 从 CS 到硬件：ring buffer 与调度器

`amdgpu_cs_ioctl()` 处理的只是「解析 + 提交」两件事，真正的执行要靠两套硬件设施。

**第一套是 ring buffer（命令环）。** 每块 GPU 有若干条命令环（amdgpu 里叫 `ring`），每条环是显存里的一段环形缓冲区。CPU（这里是内核）往环里写命令包，GPU 的硬件前端按顺序取出并执行。关键性质是**生产者写、消费者读，两边各自推进自己的指针**：

- CPU 侧：写指针由软件维护；写之前要检查剩余空间够不够（不够就得等 GPU 追上，或者另开一段）
- GPU 侧：读指针由硬件维护；CPU 通过 MMIO 读它，算出「环里还剩多少空间」

这条「软件维护写指针、硬件维护读指针」的双指针环，是所有 GPU 命令提交的基础。它也解释了为什么提交命令时必须持有 GPU 上下文锁：**两个 CPU 线程同时写同一条环，写指针会打架**。

**第二套是调度器。** 多个客户端（不同进程、不同上下文）可能同时往 GPU 上排队，而 GPU 只有有限的硬件通道（graphics、compute、copy、decode……），每个通道同一时刻只能跑一个任务。谁先谁后，就是内核调度器要解决的问题。

DRM 把这部分抽象成 `struct drm_exec`（`drivers/gpu/drm/drm_exec.c`）加驱动提供的调度实体实现（amdgpu 侧对应 `struct drm_sched_entity`，`include/drm/gpu_scheduler.h:drm_sched_entity`）。内核负责：

- 维护每个客户端的**调度队列**（一串还没跑的 job）
- 在客户端之间做**公平调度**
- 处理**抢占**（有的硬件支持上下文抢占，有的只支持等当前 job 跑完）
- 处理**同步**（syncobj / fence）

amdgpu 的 job 队列在用户态侧的对应物是 `DRM_IOCTL_AMDGPU_SCHED`（nr = 0x55），它带 `DRM_MASTER` 标志——也就是说**只有 primary 客户端能直接调调度接口**，render 客户端不行。

**这就串起了 9.9.3 和本节**：render 节点上的 `DRM_IOCTL_AMDGPU_CS` 提交的是「往某条环里写命令」这一件事；「谁先跑」由内核调度器决定；而这个调度器对 render 客户端是不可见的——它不需要知道调度策略，只需要知道自己的 fence 什么时候 signal。

下一篇（G3）会具体拆 GEM：命令包里引用的显存地址是怎么来的、GPU 页表项每一位是什么含义。

### G2.9.5 primary 与 render：共享什么，不共享什么

两个节点指向**同一个** `struct drm_device`、同一块硬件、同一份显存。但它们能看到的东西并不一样：

| | primary (`card0`) | render (`renderD128`) |
| --- | --- | --- |
| 硬件 | 同一块 | 同一块 |
| KMS 对象（CRTC/connector/plane） | 可见可改 | **完全不可见** |
| GEM 句柄表 | 有自己的一份 | 有自己的一份，**与 primary 不通用** |
| master 身份 | 可以拿 | 拿不了 |
| DRM-Master 相关的 ioctl | 允许 | 拒绝 |

**GEM 句柄表是 per-file 的。**

`struct drm_file` 里那个 `object_idr`（`include/drm/drm_file.h:drm_file`）是每个打开的文件私有的 ID 分配器：primary 客户端 `ioctl(fd, DRM_IOCTL_MODE_ADDFB, ...)` 拿到一个 fb id = 3，这个 3 只在**这个 fd 的表里**有意义；

render 客户端即使拿到 3，查的也是自己的表，压根不是同一个东西。

那跨进程怎么共享显存？靠 **PRIME / dma-buf**：

- 导出方调 `drm_gem_prime_export()`（`drivers/gpu/drm/drm_prime.c:drm_gem_prime_export`），把一个 GEM 对象变成一个 **dma-buf**，再通过 `DRM_IOCTL_PRIME_HANDLE_TO_FD`（`include/uapi/drm/drm.h:DRM_IOCTL_PRIME_HANDLE_TO_FD`）传成一个文件描述符
- 导入方拿到这个 fd，调 `drm_gem_prime_import()`（`drivers/gpu/drm/drm_prime.c:drm_gem_prime_import`），在自己的句柄表里得到一个新的 id，但**底下是同一块物理显存**

为什么不用整数 id 共享？因为整数 id 是 per-file 的进程内概念，跨进程没有意义；dma-buf 是内核里的**独立对象**，有自己的生命周期、自己的句柄机制（`dma_buf` + `fops`），还能跨驱动、跨 GPU 导出。这就是 Wayland 合成器把渲染好的帧交给客户端（游戏、VA-API 硬解、`wl_drm`）的标准路径。

理解了这一点，两类节点的关系就清楚了：**primary 是「显示通路的入口」，render 是「计算通路的入口」，它们通过 dma-buf 在数据上会合，而不是在控制面上。**

## G2.10 排查手册

### G2.10.1 节点与 sysfs

```bash
# 有哪些节点、权限是什么
ls -l /dev/dri/
# crw-rw---- 1 root video    226,   0 Dec  6 09:12 card0
# crw-rw---- 1 root render   226, 128 Dec  6 09:12 renderD128

# sysfs 里 DRM 认定的对象（注意：这里能看到 connector、也可能有 controlD 软链接）
ls /sys/class/drm/
# card0  card0-DP-1  card0-HDMI-A-1  renderD128

# 物理设备是谁
cat /sys/class/drm/card0/device/vendor      # 0x1002 = AMD, 0x8086 = Intel, 0x10de = NVIDIA
cat /sys/class/drm/card0/device/device      # PCI device id
cat /sys/class/drm/card0/device/uevent

# 这个节点是哪种 minor
cat /sys/class/drm/card0/dev      # 226:0
cat /sys/class/drm/renderD128/dev # 226:128

# 显卡的 BAR 和显存（硬件视角）
lspci -vv -s <slot> | grep -A3 "Memory at"
cat /sys/class/drm/card0/device/resource

# 内核认到了几个 CRTC / connector
cat /sys/class/drm/card0/enable
ls /sys/class/drm/card0/ | grep -c '^card0-'
```

**判断口径**：

| 现象 | 说明 |
| --- | --- |
| `/dev/dri/` 里只有 `renderD128`，没有 `card0` | 驱动没开 `DRIVER_MODESET`（计算专用），或 primary 节点创建失败 |
| 有 `card0` 但没有 `renderD128` | 驱动没开 `DRIVER_RENDER` 特性 |
| `/sys/class/drm/` 里**没有** `controlD*` | 正常，v7.4-rc3 里它只是软链接，且只在 modeset 驱动上才建 |
| `/proc/dri/` 不存在 | 正常。DRM 的 procfs 接口已被移除（`drivers/gpu/drm/drm_proc.c` 在这棵树里不存在），改看 debugfs |

### G2.10.2 debugfs

```bash
# 需要 root，可能要先 mount
mount -t debugfs none /sys/kernel/debug 2>/dev/null

ls /sys/kernel/debug/dri/
# 0            ← 主设备号 226
# card0

ls /sys/kernel/debug/dri/card0/
# clients        ← 每个打开的 drm_file 一个目录
# state
# crtc-0  crtc-1
# connector-0
# encoder-0
# framebuffer-0

# 每个客户端
ls /sys/kernel/debug/dri/card0/clients/
# client-1  client-2
cat /sys/kernel/debug/dri/card0/clients/client-1/proc_info
# drm-pid:  1234
# drm-client-id:  1
# drm-master:  1
# drm-authenticated:  1
# drm-connector-0:  1
# ...
```

`clients/` 目录由 `drm_debugfs_clients_add()`（`drivers/gpu/drm/drm_debugfs.c:drm_debugfs_clients_add`）在 `drm_file_alloc()` 里创建（`drivers/gpu/drm/drm_file.c:drm_file`）。

**这是判断「谁占着 card0」的最好工具**：一个 `drm-master: 1` 的客户端就是当前的 DRM-Master，其他没 master 的客户端要么是已认证的普通客户端，要么就是「在等认证」的状态。

### G2.10.3 `drm_info`（libdrm 自带）

```bash
drm_info
# Device #0: card0
#   Type: primary
#   Driver: amdgpu
#   Features:
#     Connectors: yes
#     Atomic: yes
#     Overlay: yes
#     Staging KMS: yes
#     ...
#   Enabled features:
#     Buffers: yes
#     ...
```

libdrm 的 `drm_info` 会遍历 `/sys/class/drm/` 找到所有节点，逐个 `open()` 并调 `DRM_IOCTL_VERSION` 和 `DRM_IOCTL_GET_CAP`，把能力位打印出来。

**关键读法**：`Type: primary` vs `Type: render` —— 这就是 9.4.1 那张表在实际机器上的体现。

### G2.10.4 内核日志

```bash
dmesg | grep -i drm
# [    5.123456] amdgpu 0000:03:00.0: [drm] Initialized amdgpu 1.0.0 for 0000:03:00.0 on minor 0
# [    5.234567] amdgpu 0000:03:00.0: [drm] Cannot find any CRTC
# [    5.345678] amdgpu 0000:03:00.0: [drm] Found 1 CRTCs for device

dmesg | grep -i "Initialized.*for.*on minor"
# 每次 DRM 设备注册成功都会打一行，注意 "on minor N"
```

最后那行日志来自 `drm_dev_register()`（`drivers/gpu/drm/drm_drv.c:drm_dev_register`），**它告诉你这块卡分到了哪个 minor 号**——这是把「`/dev/dri/card0`」和「内核里的 minor 0」对上的最直接证据。

### G2.10.5 每个进程的 GPU 用量

```bash
# 现代内核：fdinfo（需要 CONFIG_PROC_FS）
cat /proc/$(pidof your_gui_app)/fdinfo/3
# pos:	0
# flags:	02000000
# mnt_id:	29
# ino:	1234
# drm-driver:	amdgpu
# drm-client-id:	2
# drm-pdev:	0000:03:00.0
# drm-engine-render:	123456 ns
# drm-memory-system:	123456 KiB
# drm-memory-local:	45678 KiB

# 或者 fdinfo 汇总
grep -l drm-client-id /proc/*/fdinfo/* 2>/dev/null
```

这比 `/proc/dri/` 靠谱——`/proc/dri/` 那个接口已经从内核里删掉了。实现是 `drm_show_fdinfo()`（`drivers/gpu/drm/drm_file.c:drm_show_fdinfo`）。

### G2.10.6 ioctl 报错时的排查顺序

拿到一个 `-1` 加一个 errno，按这张表排：

| errno | 大概率原因 | 先查哪里 |
| --- | --- | --- |
| `ENOTTY` | 命令码的 type 不是 `'d'`，或者 nr 超出表范围 | 你算的命令码对不对？`DRM_IOCTL_NR` / `DRM_IOCTL_TYPE` |
| `EINVAL` | 查到了表项但 `func == NULL`（驱动表的空洞），或者结构体里的指针/值不合法 | 你调的是不是这个驱动真的实现的 ioctl？ |
| `EACCES` | `drm_ioctl_permit()` 拦下来了 | 是 render 节点吗？认证了吗？是 master 吗？ |
| `EFAULT` | `copy_from_user` / `copy_to_user` 失败 | 传给 ioctl 的结构体指针是不是有效用户态地址 |
| `ENODEV` | 设备被拔了（`drm_dev_is_unplugged`） | 是不是 eGPU / 热插拔场景 |
| `EBUSY` | 硬件不 ready（`adev->accel_working` 为假），或者设备已经是别人的 master | `dmesg \| grep -i drm` |
| `ENOMEM` | `kmalloc` 失败，或者事件队列配额用完 | 内存是不是紧张 |

其中 `EACCES` 最常见，也最值得多说一句：**它几乎总是「能力」问题，而不是「文件权限」问题。** 具体是哪一条规则拦的，看 `drm_ioctl_permit()` 的四条（`drivers/gpu/drm/drm_ioctl.c:drm_ioctl_permit`）：

- 带的 flags 有 `DRM_MASTER` → 你不是当前 master
- 带的 flags 有 `DRM_AUTH` → 你既不是 render 客户端，也没认证过
- 带的 flags 有 `DRM_ROOT_ONLY` → 你没有 `CAP_SYS_ADMIN`
- 带的 flags **没有** `DRM_RENDER_ALLOW`，而你在 render 节点上 → 白名单没放开

**最快的定位办法**是把动态调试打开，看内核打出来的那行 `auth=%d` 和 ioctl 名字：

```bash
echo 'file drivers/gpu/drm/drm_ioctl.c +p' > /sys/kernel/debug/dynamic_debug/control
dmesg -w | grep drm
```

你会看到类似这样一行：

```
[drm] comm="myapp" pid=1234, dev=0xe200, auth=0, DRM_IOCTL_MODE_SETCRTC
```

- `auth=0` 说明这个客户端**没认证过**。
- 前缀 `[drm]` 来自 `__drm_dev_vprintk()`（`drivers/gpu/drm/drm_print.c:__drm_dev_vprintk`），`comm`/`pid`/`dev`/`auth`/ioctl 名五段分别对应 `drm_dbg_core()`（`drivers/gpu/drm/drm_ioctl.c:drm_dbg_core`）里的格式串。
- `dev=0xe200` 是老式编码的主次设备号（`old_encode_dev()`，`include/linux/kdev_t.h:old_encode_dev`：`(MAJOR(dev) << 8) | MINOR(dev)`）——`0xe2` 就是 226 = `DRM_MAJOR`，`0x00` 是 minor 0，也就是 `card0`；`renderD128` 会是 `0xe280`。
- 最后一个字段是**查表命中的表项名字**。从名字就能反查它带的是哪个 flags 标志——回到 `drivers/gpu/drm/drm_ioctl.c` 里搜 `DRM_IOCTL_DEF(DRM_IOCTL_MODE_SETCRTC, ...)`，第三个参数就是。

## G2.11 动手：亲手看一次 ioctl 怎么被派发

### G2.11.1 确认节点与 minor 号

```bash
ls -l /dev/dri/
cat /sys/class/drm/card0/dev        # 期望 226:0
cat /sys/class/drm/renderD128/dev   # 期望 226:128
grep -i "on minor" /dev/null; dmesg | grep -i "on minor"
```

对上了：`226` 就是 `include/drm/drm_ioctl.h:DRM_MAJOR` 的 `DRM_MAJOR`，`0` 和 `128` 就是 `DRM_MINOR_LIMIT()` 算出来的号段。

### G2.11.2 算出 ioctl 命令码

```bash
cat > /tmp/ioc.c <<'EOF'
#include <stdio.h>
#include <sys/ioctl.h>
#include <linux/types.h>

struct drm_mode_card_res {
	__u64 fb_id_ptr, crtc_id_ptr, connector_id_ptr, encoder_id_ptr;
	__u32 count_fbs, count_crtcs, count_connectors, count_encoders;
	__u32 min_width, max_width, min_height, max_height;
};

int main(void)
{
	unsigned int cmd = _IOWR('d', 0xA0, struct drm_mode_card_res);
	printf("cmd      = 0x%08x\n", cmd);
	printf("nr       = 0x%02x\n", _IOC_NR(cmd));
	printf("type     = 0x%02x ('%c')\n", _IOC_TYPE(cmd), _IOC_TYPE(cmd));
	printf("size     = %u\n", _IOC_SIZE(cmd));
	printf("dir      = %u (3 = read+write)\n", _IOC_DIR(cmd));
	return 0;
}
EOF
gcc -o /tmp/ioc /tmp/ioc.c && /tmp/ioc
```

期望输出：

```
cmd      = 0xc04064a0
nr       = 0xa0
type     = 0x64 ('d')
size     = 64
dir      = 3 (3 = read+write)
```

拿这个 `0xc04064a0` 去和 `drm_ioctl()` 对：`DRM_IOCTL_NR(cmd)` = 0xA0，不在 `[0x40, 0xA0)` 里 → 核心表 `drm_ioctls[0xA0]` → `drm_mode_getresources`。

### G2.11.3 用 strace 看真实的 ioctl

```bash
# 打开 render 节点并查版本
strace -e trace=ioctl,openat ./your_compute_app 2>&1 | grep -i drm

# 单独用 libdrm 的小工具
strace -e trace=ioctl drm_info 2>&1 | head -40
```

典型输出：

```
openat(AT_FDCWD, "/dev/dri/renderD128", O_RDWR) = 3
ioctl(3, 0xc0406400, {version_major=1, version_minor=4, ...}) = 0
```

`0xc0406400` 就是 `DRM_IOCTL_VERSION`。用 `grep DRM_IOCTL_VERSION /work/ai/cwork/linux-v7.4-rc3/include/uapi/drm/drm.h` 就能对上定义。

### G2.11.4 打开内核的 DRM 调试日志

```bash
# 把 DRM core 的调试打开（需要 root）
mount -t debugfs none /sys/kernel/debug 2>/dev/null
echo 1 > /sys/kernel/debug/dri/0/verbose   # 具体路径看 dmesg 提示

# 或者用动态调试
echo 'file drivers/gpu/drm/drm_ioctl.c +p' > /sys/kernel/debug/dynamic_debug/control
dmesg -w | grep drm
```

`drm_ioctl()` 里的这行调试（`drivers/gpu/drm/drm_ioctl.c:drm_ioctl`）会把**每一次 ioctl 的命令名、pid、dev、auth 状态**打出来：

```c
	drm_dbg_core(dev, "comm=\"%s\" pid=%d, dev=0x%lx, auth=%d, %s\n",
		     current->comm, task_pid_nr(current),
		     (long)old_encode_dev(file_priv->minor->kdev->devt),
		     file_priv->authenticated, ioctl->name);
```

看到 `auth=0` 就是还没认证的客户端，`name=` 后面是 `ioctl->name` 字段——**这就是查表命中的那个表项的名字**。

### G2.11.5 验证 render 节点确实挡住了 modeset

```bash
cat > /tmp/rn.c <<'EOF'
#include <stdio.h>
#include <fcntl.h>
#include <errno.h>
#include <string.h>
#include <sys/ioctl.h>
#include <linux/types.h>

struct drm_mode_card_res {
	__u64 fb_id_ptr, crtc_id_ptr, connector_id_ptr, encoder_id_ptr;
	__u32 count_fbs, count_crtcs, count_connectors, count_encoders;
	__u32 min_width, max_width, min_height, max_height;
};

int main(void)
{
	int fd = open("/dev/dri/renderD128", O_RDWR);
	if (fd < 0) { perror("open render"); return 1; }

	int r = ioctl(fd, _IOWR('d', 0xA0, struct drm_mode_card_res), &(struct drm_mode_card_res){0});
	printf("GETRESOURCES on render node -> %d (%s)\n", r, r < 0 ? strerror(errno) : "ok");

	r = ioctl(fd, _IOWR('d', 0x00, char[64]), &(char[64]){0});
	printf("VERSION    on render node -> %d (%s)\n", r, r < 0 ? strerror(errno) : "ok");
	return 0;
}
EOF
gcc -o /tmp/rn /tmp/rn.c && /tmp/rn
```

期望：`GETRESOURCES` 返回 `-1` 且 errno 是 `EACCES`（因为它的 flags 是 0，render 白名单没放开），`VERSION` 返回 0（因为它带 `DRM_RENDER_ALLOW`）。**这就是 9.6.2 那条 `DRM_RENDER_ALLOW` 规则的可执行证明。**

## G2.12 小结与落点

把全篇压成几句：

1. **DRM 是一层框架，不是驱动。** 它提供设备抽象、GEM 内存抽象、命令提交抽象、KMS 模式设置抽象、PRIME 共享这五件事；厂商驱动在上面写自己的寄存器编程。
2. **一个物理 GPU 对应多个设备节点。** `devm_drm_dev_alloc()` → `drm_dev_init()`（`drivers/gpu/drm/drm_drv.c:drm_dev_init`）按驱动能力分配 minor → `drm_sysfs_minor_alloc()`（`drivers/gpu/drm/drm_sysfs.c:drm_sysfs_minor_alloc`）定名字 → `drm_dev_register()`（`drivers/gpu/drm/drm_drv.c:drm_dev_register`）把节点挂出去。号段由 `DRM_MINOR_LIMIT()`（`drivers/gpu/drm/drm_drv.c:DRM_MINOR_LIMIT`）写死：primary 0-63、control 64-127、render 128-191。
3. **`controlD*` 在 v7.4-rc3 里已经不是设备节点了**，只剩一个 sysfs 软链接（`drivers/gpu/drm/drm_drv.c:create_compat_control_link`），为的是让老用户态的 `readdir` 还能用。
4. **primary 和 render 在内核代码里的差别只有一处判定**：`file_priv->minor->type`。共用同一套 fops、同一张 `drm_ioctls` 表、同一个 `drm_ioctl` 派发函数。真正的差别体现在 `drm_ioctl_permit()`（`drivers/gpu/drm/drm_ioctl.c:drm_ioctl_permit`）的四条权限规则上。
5. **`drm_ioctl` 是查表不是 switch。** `DRM_IOCTL_NR(cmd)` 取出 8 位 nr，`0x40-0x9F` 查驱动表（`dev->driver->ioctls`，下标减 0x40），其余查核心表（`drm_ioctls`，下标就是 nr）。函数指针永远取自内核的静态表，用户态的命令码只用来取 nr 和 size。
6. **KMS 把决策放在用户态，内核只做校验和原子执行。** `drm_atomic_check_only()`（`drivers/gpu/drm/drm_atomic.c:drm_atomic_check_only`）验证，`drm_atomic_helper_check_modeset()`（`drivers/gpu/drm/drm_atomic_helper.c:drm_atomic_helper_check_modeset`）拿硬件能力对一遍用户的意图，硬件状态永远不会被改到一半。

**下次遇到 X，先看哪里：**

| 症状 | 先看 |
| --- | --- |
| `open("/dev/dri/card0")` 报 `EACCES` / `EPERM` | ① 文件权限：`ls -l /dev/dri/` 和你的组；② `drm_ioctl_permit()`（`drivers/gpu/drm/drm_ioctl.c:drm_ioctl_permit`）四条规则；③ `drm_ioctl_flags()`（`drivers/gpu/drm/drm_ioctl.c:drm_ioctl_flags`）——只有 vmwgfx 还在用它 |
| ioctl 返回 `-ENOTTY` | type 不是 `'d'`，或 nr 超出表范围（都在 `drivers/gpu/drm/drm_ioctl.c:drm_ioctl`） |
| ioctl 返回 `-EACCES` | flags 里有没有 `DRM_MASTER`（你不是 master）/ `DRM_AUTH`（你没认证）/ 缺 `DRM_RENDER_ALLOW`（你在 render 节点上） |
| ioctl 返回 `-EINVAL` 且命令码没报错 | 查表命中了空洞（`func == NULL`，也在 `drm_ioctl()` 里） |
| `drm_mode_getresources` 返回的 connector 是 0 个 | `drm_dev_register()` 里 `drm_modeset_register_all()`（`drivers/gpu/drm/drm_mode_config.c:drm_modeset_register_all`）跑没跑；驱动有没有 `DRIVER_MODESET` |
| 想看谁占着 card0 | `/sys/kernel/debug/dri/card0/clients/`（`drm_debugfs_clients_add()`，`drivers/gpu/drm/drm_debugfs.c:drm_debugfs_clients_add`） |
| 想知道某个 fd 是 primary 还是 render | `cat /proc/<pid>/fdinfo/<fd>` 里的 `drm-client-id`，对应 debugfs 的 `client-<id>` 目录 |
| 想知道 minor 号怎么来的 | `DRM_MINOR_LIMIT()`（`drivers/gpu/drm/drm_drv.c:DRM_MINOR_LIMIT`）+ `dmesg | grep "on minor"` |

下一篇（G3）会顺着这条链路往下走：`drm_ioctl` 落到驱动之后，显存是怎么被分配的，GEM 对象怎么变成用户态 mmap 到的地址，以及 GPU 页表项的每一位到底是什么意思。

## G2.13 下一章

下一章是 **[G3 显存与 GEM：GPU 内存怎么被分配、映射与共享](G3-显存与GEM-GPU内存怎么被分配和共享.md)**。
先回 [学习路线](../../L1-getting-started/linux源码学习之路.md) 看全貌。

这一章走的是 ioctl 派发之后的路：`drm_ioctl` 落到驱动之后，
`drm_gem_alloc_object` 怎么造出一个 buffer 对象，TTM 与 GEM 两层内存管理器
各自负责什么，用户态 `mmap` 之后那个地址背后站着哪一张页表，
以及两块卡之间怎么通过 dma-buf 共享同一份显存。

读完下一章，你就知道「显存」这两个字在源码里到底对应哪几个结构体。
