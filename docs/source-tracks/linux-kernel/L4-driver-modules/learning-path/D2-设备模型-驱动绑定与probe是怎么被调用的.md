---
description: "设备与驱动怎么绑定、probe 怎么被调用：kobject/device/driver/bus/class、sysfs 与 uevent、bus 匹配、override、device_add→really_probe、-EPROBE_DEFER、devres、MSI-X。行号基于 v7.4 树。"
---

# D2 设备模型：驱动是怎么被绑到设备上的

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：kobject / device / driver / bus / class 五个角色与互相引用关系、为什么设备和驱动要拆成两个结构体、sysfs 的目录形状与 kobject 的对应、uevent 到 udev 的通知链路、bus 层匹配（PCI 的 vendor/device 表、设备树的 `of_match_table`、ACPI 的 `acpi_match_table`）与 `driver_override` 强制换绑、`device_add` → `bus_probe_device` → `device_initial_probe` → `__device_attach` → `really_probe` 的完整 probe 调用链、`-EPROBE_DEFER` 延迟 probe 的队列与超时、devres 的自动回收、中断与 MSI-X / irq_domain，最后给一个最小 PCI 驱动骨架和一份排查手册。 | 2026-12-06 |

> 目标：把「内核怎么知道板子上有这块卡」「它怎么找到该由哪个驱动来管」「它什么时候真正调用驱动的 `probe`」
> 这三件事拆到函数与结构体字段这一层。读完你应该能回答：
> 一块 PCI 显卡插上去，从上电到 `/dev/dri/card0` 出现，中间内核做了哪几步？
> `/sys/bus/pci/devices/0000:03:00.0/driver` 这个软链是谁建的，为什么它建了才代表「绑上了」？
> 为什么有些驱动的 `dmesg` 里反复刷 `deferred probe pending`，怎么把它揪出来？
>
> 本文所有行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`，
> `git describe` 为 `v7.4-rc3-149-g666539eecdf4`）。
> 上一章讲模块怎么加载、字符设备怎么建；这一章讲驱动和设备怎么对上号。

## D2.1 全景：一次 probe 的完整路径

上一章我们把模块加载和字符设备创建讲完了，但那时候设备是「已经存在」的 —— 驱动自己
`pci_get_device()` 找到它、然后 `pci_enable_device()`。这一章要补上前半段：
**设备本身是怎么出现在内核里的，内核又是怎么主动把驱动喊过来的。**

答案分两半：

- **设备侧**是「总线枚举」驱动的。PCI 控制器上电后扫描总线，发现每个插槽上的
  vendor/device ID，就造一个 `struct pci_dev`，塞进 `struct device`，再调
  `device_add()`（`drivers/base/core.c:device_add`）。这一步同时把设备「挂」进 sysfs 和
  总线，并给用户空间发一个 uevent。
- **驱动侧**是「注册 + 匹配」驱动的。驱动模块加载时调 `pci_register_driver()`，
  内核把它挂到 PCI 总线的驱动链表上，然后拿表里的 ID 逐个设备比对；对上了，
  就调这个驱动的 `probe` 回调。

两条路会在 `bus_probe_device()` 那儿汇合。整个路径分三段：设备怎么进到 sysfs、
谁触发匹配与 probe、probe 内部又做了什么。

```mermaid
flowchart TD
    A["PCI 枚举：pci_device_add()<br/>drivers/pci/probe.c:2733"] --> B["device_add()<br/>drivers/base/core.c:3645"]
    B --> C["kobject_add()<br/>lib/kobject.c:410"]
    C --> D["kobject_add_internal()<br/>lib/kobject.c:210"]
    D --> E["create_dir() → sysfs_create_dir_ns()<br/>lib/kobject.c:67"]
    B --> F["bus_add_device()<br/>drivers/base/bus.c:545"]
    F --> G["软链 /sys/bus/pci/devices/…<br/>drivers/base/bus.c:583"]
    B --> H["kobject_uevent(KOBJ_ADD)<br/>drivers/base/core.c:3744"]
    H --> I["kobject_uevent_env()<br/>lib/kobject_uevent.c:476"]
    I --> J["netlink_broadcast() → udev<br/>lib/kobject_uevent.c:331"]
```

设备进了 sysfs 之后，`bus_probe_device()` 开始给它找驱动：

```mermaid
flowchart TD
    K["dev_set_ready_to_probe() + bus_probe_device()<br/>drivers/base/core.c:3775"] --> L["device_initial_probe()<br/>drivers/base/dd.c:1181"]
    L --> M["__device_attach()<br/>drivers/base/dd.c:1101"]
    M --> N["__device_attach_driver()<br/>drivers/base/dd.c:990"]
    N --> O["driver_match_device()<br/>drivers/base/base.h:172"]
    O --> P["pci_bus_match() → pci_match_device()<br/>drivers/pci/pci-driver.c:1599"]
    N --> Q["driver_probe_device()<br/>drivers/base/dd.c:893"]
    Q --> R["__driver_probe_device()<br/>drivers/base/dd.c:828"]
    R --> S["really_probe()<br/>drivers/base/dd.c:653"]
```

进到 `really_probe()` 之后，剩下的就是调驱动的 `probe`、绑定成功：

```mermaid
flowchart TD
    S["really_probe()<br/>drivers/base/dd.c:653"] --> T["call_driver_probe()<br/>drivers/base/dd.c:622"]
    T --> U["pci_device_probe() → drv->probe()<br/>drivers/pci/pci-driver.c:496"]
    S --> V["driver_bound()<br/>drivers/base/dd.c:447"]
    V --> W["软链 /sys/bus/pci/drivers/…/0000:03:00.0<br/>drivers/base/dd.c:484"]
```

这几张图里有两个入口值得先记住，因为它们对应两种完全不同的场景：

| 入口 | 触发者 | 典型场景 |
| --- | --- | --- |
| `device_add()` → `bus_probe_device()` | 设备出现（枚举、热插拔） | 开机时板子上的卡、PCIe 热插拔 |
| `driver_attach()`（`drivers/base/dd.c:driver_attach`） | 驱动出现（模块加载、内建驱动注册） | `modprobe` 一个驱动去接管已经插着的设备 |

`driver_attach()` 走的是 `bus_for_each_dev()` 反过来遍历设备表，逻辑和
`bus_for_each_drv()` 对称。两条路最后都会汇到同一个 `driver_probe_device()`，
所以「先有设备还是先有驱动」不重要 —— 这正是把设备和驱动拆成两个结构体的核心收益。

## D2.2 五个角色：kobject / device / driver / bus / class

设备模型里最容易晕的地方，是这五个结构体层层套娃又互相引用。先把它们的身份摆清楚。

### D2.2.1 kobject：内核对象与 sysfs 的最小单位

`struct kobject`（`include/linux/kobject.h:kobject`）是整个模型的底座。它不是「设备」，
而是**内核对象在 sysfs 里的化身** —— 只要你把一个 kobject 加进某个 kset，
sysfs 里就会多出一个目录。

```c
// include/linux/kobject.h:64-82
struct kobject {
	const char		*name;
	struct list_head	entry;
	struct kobject		*parent;
	struct kset		*kset;
	const struct kobj_type	*ktype;
	struct kernfs_node	*sd; /* sysfs directory entry */
	struct kref		kref;

	unsigned int state_initialized:1;
	unsigned int state_in_sysfs:1;
	unsigned int state_add_uevent_sent:1;
	unsigned int state_remove_uevent_sent:1;
	unsigned int uevent_suppress:1;

#ifdef CONFIG_DEBUG_KOBJECT_RELEASE
	struct delayed_work	release;
#endif
};
```

几个字段的含义：

| 字段 | 含义 |
| --- | --- |
| `name` | 这个对象在 sysfs 里的名字，也就是目录名 |
| `parent` | 父对象，决定它在 sysfs 目录树里的位置 |
| `kset` | 所属的集合（集合本身也是一个 kobject），决定它落在哪个顶层目录 |
| `ktype` | 对象的类型，决定有哪些默认属性、释放时怎么办 |
| `sd` | 底层 kernfs 节点，真正的目录实体 |
| `kref` | 引用计数，防止父对象被删掉时子对象变成野指针 |

**为什么要有 kobject 这一层？** 因为要进 sysfs 的不只有「设备」，还有 class、bus、
driver 这些内核对象，它们都要发 uevent、都要有引用计数。每个结构体各写一套
sysfs 代码既重复又容易出错，kobject 把「怎么变成目录、怎么发 uevent、怎么算引用」
抽出来，各子系统只需回答「我叫什么、父对象是谁」。

### D2.2.2 device：硬件的抽象

`struct device`（`include/linux/device.h:device`）是**一个硬件实例**在内核里的代表。
它的第一个成员就是 `struct kobject kobj`（`device`），所以每个设备
天然带一个 kobject，能进 sysfs。

与 probe 相关的关键字段：

| 字段 | 位置 | 含义 |
| --- | --- | --- |
| `kobj` | `include/linux/device.h:kobj` | 内核对象化身，决定 sysfs 位置 |
| `parent` | `include/linux/device.h:parent` | 父设备（USB 设备的上级是 USB 接口，PCI 设备的上级是 PCI 桥） |
| `bus` | `include/linux/device.h:bus` | 挂在哪条总线上，决定用哪套匹配规则 |
| `driver` | `include/linux/device.h:driver` | 当前绑定的驱动，`NULL` 表示还没人管 |
| `driver_override` | `include/linux/device.h:device` | 强制指定驱动名，绕过 ID 表匹配 |
| `class` | 同上 | 属于哪个 class（按功能分类） |
| `of_node` / `fwnode` | `include/linux/device.h:of_node` | 对应的设备树节点 / 固件节点 |
| `devt` | `include/linux/device.h:devt` | 设备号（主/次），`MAJOR(devt)` 非 0 才会创建 `/dev` 节点 |
| `devres_head` | `include/linux/device.h:devres_head` | devres 资源链表，probe 失败时自动回收 |
| `links` | `include/linux/device.h:links` | device links，记录它依赖谁、谁依赖它 |

### D2.2.3 driver：一段代码 + 一张 ID 表

`struct device_driver`（`include/linux/device/driver.h:device_driver`）代表**一个驱动**。
注意它里面没有 kobject —— 驱动的 sysfs 节点不是设备节点，而是一个单独
`struct driver_private` 里的 kobject（由 `bus_add_driver()` 创建）。

```c
// include/linux/device/driver.h:100-133
struct device_driver {
	const char		*name;
	const struct bus_type	*bus;

	struct module		*owner;
	const char		*mod_name;	/* used for built-in modules */

	bool suppress_bind_attrs;	/* disables bind/unbind via sysfs */
	enum probe_type probe_type;

	const struct of_device_id	*of_match_table;
	const struct acpi_device_id	*acpi_match_table;

	int (*probe) (struct device *dev);
	void (*sync_state)(struct device *dev);
	int (*remove) (struct device *dev);
	void (*shutdown) (struct device *dev);
	int (*suspend) (struct device *dev, pm_message_t state);
	int (*resume) (struct device *dev);
	const struct attribute_group *const *groups;
	const struct attribute_group *const *dev_groups;

	const struct dev_pm_ops *pm;
	void (*coredump) (struct device *dev);

	struct driver_private *p;
	struct {
		/*
		 * Called after remove() but before devres entries are released.
		 * This is a Rust only callback.
		 */
		void (*post_unbind_rust)(struct device *dev);
	} p_cb;
};
```

三个匹配入口都在这里：`of_match_table`（设备树）、`acpi_match_table`（ACPI），
以及 PCI 那种「vendor/device 表」——PCI 的表不放这儿，而是放在 `struct pci_driver`
自己的 `id_table` 字段里（`include/linux/pci.h:pci_driver`），匹配逻辑也由 PCI 总线自己实现。

### D2.2.4 bus：设备与驱动相遇的地方

`struct bus_type`（`include/linux/device/bus.h:bus_type`）代表**一条总线类型**（PCI、USB、
I2C、platform……）。它是「设备」和「驱动」这两个世界唯一的会合点：

```c
// include/linux/device/bus.h:81-111
struct bus_type {
	const char		*name;
	const char		*dev_name;
	const struct attribute_group *const *bus_groups;
	const struct attribute_group *const *dev_groups;
	const struct attribute_group *const *drv_groups;

	int (*match)(struct device *dev, const struct device_driver *drv);
	int (*uevent)(const struct device *dev, struct kobj_uevent_env *env);
	int (*probe)(struct device *dev);
	void (*sync_state)(struct device *dev);
	void (*remove)(struct device *dev);
	void (*shutdown)(struct device *dev);
	const struct cpumask *(*irq_get_affinity)(struct device *dev,
			unsigned int irq_vec);

	int (*online)(struct device *dev);
	int (*offline)(struct device *dev);

	int (*suspend)(struct device *dev, pm_message_t state);
	int (*resume)(struct device *dev);

	int (*num_vf)(struct device *dev);

	int (*dma_configure)(struct device *dev);
	void (*dma_cleanup)(struct device *dev);

	const struct dev_pm_ops *pm;

	bool driver_override;
};
```

`match` 是这张表里最重要的一格：它决定「这个驱动管不管这个设备」。
`pci_bus_type`（`drivers/pci/pci-driver.c:pci_bus_match`）填的是 `pci_bus_match`，
I2C 总线填的是 `i2c_match_device`，platform 总线填的是 `platform_match`。

`driver_override` 这一格（`include/linux/device/bus.h:bus_type`）是个布尔开关：总线
声明支持「用名字强制指定驱动」，才会给设备加上 `driver_override` 这个 sysfs 属性。

PCI 总线打开了它（`drivers/pci/pci-driver.c:pci_bus_type`），platform 总线也打开了
（`drivers/base/platform.c:platform_bus_type`）。

### D2.2.5 class：按功能分组，不是按总线分组

`struct class`（`include/linux/device/class.h:level`）把设备**按功能**聚在一起。
`/sys/class/net` 里既有 PCIe 网卡，也有 USB 网卡，也有板载的 MAC —— 它们可能在
完全不同的总线上。class 关心的是「用户空间怎么用这个设备」，而不是「它挂在哪根线上」。

`struct class` 的字段很少，大部分工作由 `dev_groups`、`dev_uevent`、`devnode`
几个回调承担。`class_register()`（`drivers/base/class.c:class_register`）会建
kset（`drivers/base/class.c:classes_init`），`/sys/class/<name>` 就出现了。

### D2.2.6 为什么要把设备和驱动拆成两个结构体

这是整个设备模型最核心的设计决定，值得单独说清楚。

**如果只有一个结构体**（比如「设备」里直接塞一个函数指针表），那么：

1. **同一型号的十块卡要有十份函数指针表**，纯属浪费；
2. **驱动代码和设备枚举代码搅在一起**，PCI 的枚举逻辑要认识每个驱动的 probe 签名；
3. **没法表达「驱动还没来」**——枚举时驱动可能还没加载（模块化启动），
   设备得能先存在、等着；
4. **没法表达「换驱动」**——现场调试时想把设备从 A 驱动挪到 B 驱动，
   如果它们是同一个结构体就没法拆。

拆开之后：

| 问题 | 拆开之后的答案 |
| --- | --- |
| 驱动还没加载 | 设备照样 `device_add()`，`dev->driver` 保持 `NULL` |
| 驱动后加载 | `driver_attach()` 回头扫一遍设备表，把之前没人管的设备认领走 |
| 同一驱动管多块设备 | 一个 `struct device_driver`，`p->klist_devices` 列出所有它管的设备 |
| 强制换驱动 | `driver_override` 里写个名字，匹配时优先看它 |
| 驱动热卸载 | `driver_unregister()` 逐个调 `remove()`，再解绑软链 |

代价是内核要维护两套生命周期、两套 sysfs 目录，还要写匹配代码。但模块化内核、
HOTPLUG、live patching 全都建立在这个拆分上。

## D2.3 sysfs 的形状：内核对象怎么变成目录

### D2.3.1 kobject_add → sysfs 目录

`device_add()` 里第一件跟 sysfs 有关的事是 `kobject_add(&dev->kobj, dev->kobj.parent, NULL)`
（`drivers/base/core.c:device_add`）。它一路走到 `kobject_add_internal()`
（`lib/kobject.c:create_dir`），最后调 `create_dir()`：

```c
// lib/kobject.c:67-89
static int create_dir(struct kobject *kobj)
{
	const struct kobj_type *ktype = get_ktype(kobj);
	const struct kobj_ns_type_operations *ops;
	int error;

	error = sysfs_create_dir_ns(kobj, kobject_namespace(kobj));
	if (error)
		return error;

	if (ktype) {
		error = sysfs_create_groups(kobj, ktype->default_groups);
		if (error) {
			sysfs_remove_dir(kobj);
			return error;
		}
	}

	/*
	 * @kobj->sd may be deleted by an ancestor going away.  Hold an
	 * extra reference so that it stays until @kobj is gone.
	 */
	sysfs_get(kobj->sd);
```

**关键点：sysfs 目录名 = kobject 的 `name`，目录层级 = kobject 的 `parent` 链。**
sysfs 不是「另一套东西」，它就是 kobject 树的可视化。这是最容易搞混的一点：
你在 `/sys` 下看到的目录结构，就是内核里 `kobj->parent` 指针串起来的形状。

`kset` 决定这棵树挂在哪个顶层目录下面。内核预置了三个：

| kset | 创建位置 | 对应 sysfs 路径 |
| --- | --- | --- |
| `devices_kset` | `drivers/base/core.c:devices_kset` | `/sys/devices` |
| `bus_kset` | `drivers/base/bus.c:bus_kset` | `/sys/bus` |
| `class_kset` | `drivers/base/class.c:class_kset` | `/sys/class` |

`devices_kset` 是所有设备的「物理位置树」，一棵设备在总线拓扑里的真实路径。
一块插在第三条 PCIe 槽位的显卡，它的路径大概是
`/sys/devices/pci0000:00/0000:00:01.0/0000:01:00.0/0000:03:00.0` ——
每一层都是父设备的 kobject 目录。

### D2.3.2 `/sys/bus/pci/` 这一套软链

bus 注册时（`bus_register_internal()`，`drivers/base/bus.c:bus_register_internal`）会建三个 kset：
`devices`、`drivers`，以及 bus 自己的 kobject：

```text
/sys/bus/pci/
├── devices/          ← 软链，指回 /sys/devices/… 下的真实节点
│   ├── 0000:00:01.0 -> ../../../devices/pci0000:00/0000:00:01.0
│   └── 0000:03:00.0 -> ../../../devices/pci0000:00/0000:00:01.0/0000:01:00.0/0000:03:00.0
├── drivers/          ← 每个注册过的驱动一个目录
│   ├── i915/
│   │   ├── bind
│   │   ├── unbind
│   │   ├── 0000:03:00.0 -> ../../../devices/…/0000:03:00.0
│   │   └── uevent
│   └── nouveau/
├── drivers_autoprobe
└── uevent
```

这里有**四类软链**，来源各不相同：

| 软链 | 谁建 | 位置 | 含义 |
| --- | --- | --- | --- |
| `bus/devices/<BDF>` → 设备真实节点 | `bus_add_device()` | `drivers/base/bus.c:bus_add_device` | 「这条总线上的设备列表」 |
| 设备节点下的 `subsystem` → bus 节点 | `bus_add_device()` | 同上 | 「我属于哪条总线」 |
| 设备节点下的 `driver` → 驱动目录 | `driver_sysfs_add()` | `drivers/base/dd.c:driver_sysfs_add` | 「我现在被谁管着」 |
| `bus/drivers/<drv>/<BDF>` → 设备真实节点 | `driver_sysfs_add()` | 同上 | 「这个驱动管着哪些设备」 |

注意第三、四条是在 `driver_sysfs_add()` 里成对创建的 —— **设备上的 `driver` 软链
和驱动目录下的反向软链一定同时出现**。所以「`/sys/bus/pci/devices/0000:03:00.0/driver`
这个软链存在」就等价于「绑定成功了」；`lspci -k` 打印的 "Kernel driver in use"
也是从这条软链读出来的。

### D2.3.3 `/sys/class/<name>`

class 那边也建软链。`device_add_class_symlinks()`（`drivers/base/core.c:device_add_class_symlinks`）里：

```text
/sys/class/net/
├── eth0 -> ../../devices/pci0000:00/0000:00:1f.6/net/eth0
└── lo
```

class 目录里的条目**也是软链**，指回 `/sys/devices` 下的真实节点。所以
`/sys/class/net/eth0` 和 `/sys/devices/.../net/eth0` 指的是同一个东西，
只是入口不同：按总线找用 `/sys/bus/...`，按功能找用 `/sys/class/...`。

### D2.3.4 uevent：内核怎么告诉 udev

设备刚加进来时，内核要告诉用户空间「有个新设备」。这条通知走 netlink，
在内核里的起点是 `kobject_uevent()`。

`device_add()` 里发 uevent 的位置很讲究（`drivers/base/core.c:device_add`）：

```c
	/* Notify clients of device addition.  This call must come
	 * after dpm_sysfs_add() and before kobject_uevent().
	 */
	bus_notify(dev, BUS_NOTIFY_ADD_DEVICE);
	kobject_uevent(&dev->kobj, KOBJ_ADD);
```

`kobject_uevent()`（`lib/kobject_uevent.c:kobject_uevent`）转手调 `kobject_uevent_env()`
（`lib/kobject_uevent.c:kobject_uevent_env`），后者干三件事：

1. 找到这个 kobject 所属的 kset，拿到 uevent 的过滤器（`filter`）和子系统名（`name`）；
2. 拼环境变量：`ACTION=add`、`DEVPATH=...`，以及总线自己加的
   （PCI 的 `pci_uevent()`，`drivers/pci/pci-driver.c:pci_uevent`，会加
   `MODALIAS=pci:v00008086d000015B8sv...`、`PCI_CLASS=...`、`PCI_SLOT_NAME=...`）；
3. 用 `netlink_broadcast()`（`lib/kobject_uevent.c:netlink_broadcast`）发出去。

udev 收到 netlink 消息后，用 `DEVPATH` 定位到 `/sys` 里的节点，再读那个节点下的
`uevent` 文件（内容就是 `MODALIAS=...` 这些），据此决定加载哪个模块、创建什么
`/dev` 节点。**这就是 udev「发现设备」的全部机制** —— 内核只给一个路径，
udev 自己去 sysfs 里读。

一句话说：内核负责「事实」（我有什么设备、在哪、什么型号），udev 负责「策略」
（因此加载哪个模块、造什么节点、设什么权限）。

## D2.4 匹配：设备怎么找到驱动

### D2.4.1 入口是 `driver_match_device()`

先纠正一个常见的误解：**这棵树里没有一个叫 `bus_match_device()` 的通用函数**。
真正的通用入口是 `driver_match_device()`，而且它简单得出奇：

```c
// drivers/base/base.h:172-176
static inline int driver_match_device(const struct device_driver *drv,
				      struct device *dev)
{
	return drv->bus->match ? drv->bus->match(dev, drv) : 1;
}
```

总线没有提供 `match` 回调，就**默认匹配**（返回 1）。这解释了为什么有些总线
（比如某些虚拟总线）上的驱动几乎"见设备就认"。

匹配发生在 `__device_attach_driver()`（`drivers/base/dd.c:__device_attach_driver`）里，
它遍历总线上的每个驱动：

```c
// drivers/base/dd.c:990-1012
static int __device_attach_driver(struct device_driver *drv, void *_data)
{
	struct device_attach_data *data = _data;
	struct device *dev = data->dev;
	bool async_allowed;
	int ret;

	ret = driver_match_device(drv, dev);
	if (ret == 0) {
		/* no match */
		return 0;
	} else if (ret == -EPROBE_DEFER) {
		dev_dbg(dev, "Device match requests probe deferral\n");
		dev_set_can_match(dev);
		driver_deferred_probe_add(dev);
		/*
		 * Device can't match with a driver right now, so don't attempt
		 * to match or bind with other drivers on the bus.
		 */
		return ret;
	} else if (ret < 0) {
		dev_dbg(dev, "Bus failed to match device: %d\n", ret);
		return ret;
```

注意这里的三路分派，语义完全不同：

| `match` 返回值 | 含义 | 后果 |
| --- | --- | --- |
| `0` | 不匹配 | 换下一个驱动 |
| `> 0` | 匹配 | 调 `driver_probe_device()` |
| `-EPROBE_DEFER` | 「现在还说不准，等会儿再试」 | 设备进延迟队列，**不再试其他驱动** |
| 其他负值 | 总线出错 | 整个匹配中止 |

`-EPROBE_DEFER` 这一路是设备模型里少见的「匹配本身可以延迟」的设计 ——
有些总线的匹配依赖别的设备先就绪。

### D2.4.2 PCI 的匹配：vendor/device 表

PCI 的 `match` 是 `pci_bus_match()`（`drivers/pci/pci-driver.c:pci_bus_match`），
它转手调 `pci_match_device()`（`drivers/pci/pci-driver.c:pci_match_device`）：

```c
// drivers/pci/pci-driver.c:190-224
static const struct pci_device_id *pci_match_device(struct pci_driver *drv,
						    struct pci_dev *dev,
						    struct pci_device_id *id_copy)
{
	const struct pci_device_id *found_id = NULL;
	struct pci_device_id dev_id;
	int ret;

	/* When driver_override is set, only bind to the matching driver */
	ret = device_match_driver_override(&dev->dev, &drv->driver);
	if (ret == 0)
		return NULL;

	dev_id = pci_id_from_device(dev);
	/* Look at the dynamic ids first, before the static ones */
	scoped_guard(spinlock, &drv->dynids.lock) {
		struct pci_dynid *dynid;

		list_for_each_entry(dynid, &drv->dynids.list, node) {
			if (pci_match_one_id(&dynid->id, &dev_id)) {
				*id_copy = dynid->id;
				return id_copy;
			}
		}
	}

	found_id = do_pci_match_id(drv->id_table, &dev_id, ret > 0);
	if (found_id)
		return found_id;

	/* driver_override will always match, send a dummy id */
	if (ret > 0)
		return &pci_device_id_any;
	return NULL;
}
```

`list_for_each_entry(dynid, &drv->dynids.list, node) {` 一行 —— 抄的时候请按原文。）

这里能看出 PCI 匹配的三层结构：

1. **先看 `driver_override`**：设了就只认这一个驱动名，不看 ID 表；
2. **再看动态 ID 表**（`dynids`）：这是通过 `/sys/bus/pci/drivers/<drv>/new_id`
   在运行时临时加进去的 ID，用于给还没进内核的新硬件救急；
3. **最后看静态 `id_table`**：`PCI_DEVICE(vendor, device)` 宏展开的那张表。

`do_pci_match_id()` 支持四种匹配掩码：`PCI_DEVICE`、`PCI_DEVICE_CLASS`、
`PCI_SUBSYSTEM_*`，所以一个驱动可以声明「我支持所有 vendor 为 X 的设备」。

**硬件层面这对应什么？** PCI 配置空间的偏移 0x00 是 `Vendor ID`（2 字节）和
`Device ID`（2 字节），偏移 0x2C/0x2E 是 `Subsystem Vendor ID` / `Subsystem ID`，
偏移 0x09 的高字节是 `Class Code`。驱动里的 ID 表就是把配置空间的这几个字段
硬编码成一张查找表。

内核读配置空间（`pci_read_config_byte`）拿到值，
然后线性扫表 —— 一个几百项的表在启动时扫几百次，代价完全可以接受。

### D2.4.3 设备树与 ACPI 的匹配

嵌入式平台上没有 PCI 配置空间，设备信息来自固件。内核提供两套并行的匹配表：

| 机制 | 驱动的表 | 匹配函数 | 声明位置 |
| --- | --- | --- | --- |
| 设备树（DT/OF） | `of_match_table` | `of_match_device()`（`drivers/of/device.c:of_match_device`） | `include/linux/device/driver.h:device_driver` |
| ACPI | `acpi_match_table` | `acpi_match_device()`（`include/linux/acpi.h:acpi_match_device`） | 同上 |

设备树那张表用 `struct of_device_id`，除了 `compatible` 字符串还能带上
`reg`、`interrupt-parent` 等属性，匹配时可以顺带把中断号取出来 —— 这就是为什么
设备树驱动的 `probe` 里经常不用再单独查中断号。

### D2.4.4 `driver_override`：强制换一个驱动

`driver_override` 是设备上的一个字符串字段（`include/linux/device.h:driver_override`），
值就是驱动名。它的判定逻辑在 `device_match_driver_override()`
（`include/linux/device.h:device_match_driver_override`）：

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

三态返回值是这套 API 的关键约定：

| 返回 | 含义 |
| --- | --- |
| `1` | 设了 override 且就是这个驱动 —— **优先于 ID 表，强制匹配** |
| `0` | 设了 override 但不是这个驱动 —— **一票否决**，其他驱动也别想了 |
| `-1` | 没设 override —— 走正常的 ID 表匹配 |

这个「一票否决」语义是必需的：如果用户强行指定用驱动 B，那么驱动 A 即使
ID 表匹配，也必须被排除，否则会出现两个驱动都以为自己管这块卡的情况。

设置 override 的接口是 `__device_set_driver_override()`
（`dd.c:__device_set_driver_override`），但用户一般通过 sysfs 属性
`driver_override` —— 由 `driver_override_store()`（`drivers/base/bus.c:driver_override_store`）提供。

而它只有当总线声明了 `bus->driver_override` 时才会被挂上
（`drivers/base/bus.c:bus_add_device`）。

用户态用法：

```bash
echo -n nouveau | sudo tee /sys/bus/pci/devices/0000:03:00.0/driver_override
echo 0000:03:00.0 | sudo tee /sys/bus/pci/drivers/i915/unbind
echo 0000:03:00.0 | sudo tee /sys/bus/pci/drivers/nouveau/bind
echo -n "" | sudo tee /sys/bus/pci/devices/0000:03:00.0/driver_override
```

这四行依次是：先把 override 指向 `nouveau`，再解开当前绑定（`i915`），然后让
`nouveau` 重新 `bind`，最后把 override 清空恢复默认匹配。

注意 `bind` 之前必须先 `unbind`：已经绑定过的设备，`bind_store()`
（`drivers/base/bus.c:driver_match_device`）会走 `driver_match_device()` 判定，
但设备上已经有驱动时内核不会让两个驱动同时管一个设备。

```c
// drivers/base/bus.c:258-276
static ssize_t bind_store(struct device_driver *drv, const char *buf,
			  size_t count)
{
	const struct bus_type *bus = bus_get(drv->bus);
	struct device *dev;
	int err = -ENODEV;

	dev = bus_find_device_by_name(bus, NULL, buf);
	if (dev && driver_match_device(drv, dev)) {
		err = device_driver_attach(drv, dev);
		if (!err) {
			/* success */
			err = count;
		}
	}
	put_device(dev);
	bus_put(bus);
	return err;
}
```

**注意 `bind` 不等于 `driver_override`。** `bind` 只能把设备绑到一个**本来就匹配**
它的驱动上（ID 表对得上），它绕不过匹配检查。而 `driver_override` 是在匹配阶段
就强行改写规则 —— 这才是「强制换一个驱动」的正解。现场调试时经常需要后者。

### D2.4.5 匹配失败会怎样

如果没有任何驱动的 ID 表对得上：

- 设备仍然完整地存在于 `/sys/devices/…` 和 `/sys/bus/pci/devices/0000:03:00.0`；
- `modalias` 文件里仍有正确的 `pci:v00008086d000015B8...`；
- 但**没有 `driver` 软链**，`/sys/bus/pci/drivers/` 下也没有指向它的软链；
- `lspci -k` 显示 "Kernel modules: i915" 但 "Kernel driver in use: " 后面是空的。

这正是「内核认得这块卡，但没人管」的状态。常见原因有三个：模块没装（udev 该
加载但没加载成功）、ID 表写错、或者这个功能被内核配置裁掉了（`CONFIG_xxx` 没开）。

排查命令：

```bash
cat /sys/bus/pci/devices/0000:03:00.0/modalias      # 内核认为该由谁管
cat /sys/bus/pci/devices/0000:03:00.0/driver        # 实际谁在管（不存在=没绑上）
lspci -k -s 03:00.0                                 # 人类可读的版本
```

## D2.5 probe 的调用链

这一节是本文的主线。从 `device_add()` 到驱动的 `probe` 回调，中间有六层。

### D2.5.1 第一层：`device_add()` 把设备挂进世界

`device_add()`（`drivers/base/core.c:device_add`）做的事按顺序是：

| 步骤 | 代码位置 | 效果 |
| --- | --- | --- |
| 定名 | `drivers/base/core.c:dev_set_name` | `dev_set_name()`，名字一般是 `bus->dev_name + id` |
| `kobject_add()` | `drivers/base/core.c:device_add` | sysfs 里出现目录 |
| `device_add_class_symlinks()` | `drivers/base/core.c:device_add_class_symlinks` | `/sys/class/…` 下的软链 |
| `bus_add_device()` | 同上 | `/sys/bus/pci/devices/` 下的软链 |
| `dpm_sysfs_add()` + `device_pm_add()` | 同上 | 电源管理相关 |
| 建 `/dev` 节点 | 同上 | 只有 `devt` 有效时才建 |
| `kobject_uevent(KOBJ_ADD)` | 同上 | 通知 udev |
| `dev_set_ready_to_probe()` | 同上 | **放行 probe** |
| `bus_probe_device()` | 同上 | **开始 probe** |

倒数第二步和最后一步是本文的关键。`ready_to_probe` 这个标志位解决的是
「设备刚进链表、还没初始化完，就可能被别人抢先 probe」的竞态：

```c
// drivers/base/core.c:3774-3778
	device_lock(dev);
	dev_set_ready_to_probe(dev);
	device_unlock(dev);

	bus_probe_device(dev);
```

在这两行之前，`__driver_probe_device()` 里的 `dev_ready_to_probe(dev)` 检查
（`drivers/base/dd.c:__driver_probe_device`）会挡住任何抢跑的 probe。

### D2.5.2 第二层：`bus_probe_device()` → `device_initial_probe()`

`bus_probe_device()`（`drivers/base/bus.c:bus_probe_device`）转给 `__bus_probe_device()`
（`drivers/base/bus.c:device_initial_probe`），后者调 `device_initial_probe()`
（`dd.c:device_initial_probe`）：

```c
// drivers/base/dd.c:1181-1196
void device_initial_probe(struct device *dev)
{
	struct subsys_private *sp = bus_to_subsys(dev->bus);
	int ret;

	if (!sp)
		return;

	if (sp->drivers_autoprobe) {
		ret = __device_attach(dev, true);
		if (ret == 2)
			__device_attach(dev, false);
	}

	subsys_put(sp);
}
```

`sp->drivers_autoprobe` 是一个总线级开关：正常情况下 `true`，表示「设备一出现
就自动找驱动」。把它关掉（写 `/sys/bus/pci/drivers_autoprobe` 为 0）就能让设备
只登记不绑定，调试时很有用。

返回码 `2` 表示「异步 probe 没能排上队」，这时退回同步再试一次。

### D2.5.3 第三层：`__device_attach()` 遍历总线上的所有驱动

```c
// drivers/base/dd.c:1101-1132
static int __device_attach(struct device *dev, bool allow_async)
{
	int ret = 0;
	bool async = false;

	device_lock(dev);
	if (dev->p->dead) {
		goto out_unlock;
	} else if (dev->driver) {
		if (device_is_bound(dev)) {
			ret = 1;
			goto out_unlock;
		}
		ret = device_bind_driver(dev);
		if (ret == 0)
			ret = 1;
		else {
			device_set_driver(dev, NULL);
			ret = 0;
		}
	} else {
		struct device_attach_data data = {
			.dev = dev,
			.check_async = allow_async,
			.want_async = false,
		};

		if (dev->parent)
			pm_runtime_get_sync(dev->parent);

		ret = bus_for_each_drv(dev->bus, NULL, &data,
					__device_attach_driver);
```

三个分支：

1. `dev->p->dead` —— 设备正在被删除，白来一趟；
2. `dev->driver` 非空 —— 已经有主了。要么已经绑定（返回 1），要么是
   `driver_override` 指定的驱动，直接 `device_bind_driver()`；
3. 正常路径 —— `bus_for_each_drv()`（`drivers/base/bus.c:bus_for_each_drv`）遍历总线上的
   驱动链表，对每个驱动调 `__device_attach_driver()`。

遍历顺序即注册顺序。第一个匹配成功的驱动会赢下这个设备，后面的驱动不再尝试 ——
**PCI 总线上一个设备只可能有一个驱动**。

### D2.5.4 第四层：`driver_probe_device()`

`driver_probe_device()`（`drivers/base/dd.c:driver_probe_device`）是「绑定」这个动作的真正入口：

```c
// drivers/base/dd.c:893-913
static int driver_probe_device(const struct device_driver *drv, struct device *dev)
{
	int trigger_count = atomic_read(&deferred_trigger_count);
	int ret;

	atomic_inc(&probe_count);
	ret = __driver_probe_device(drv, dev);
	if (ret == -EPROBE_DEFER || ret == EPROBE_DEFER) {
		driver_deferred_probe_add(dev);

		/*
		 * Did a trigger occur while probing? Need to re-trigger if yes
		 */
		if (trigger_count != atomic_read(&deferred_trigger_count) &&
		    !defer_all_probes)
			driver_deferred_probe_trigger();
	}
	atomic_dec(&probe_count);
	wake_up_all(&probe_waitqueue);
	return ret;
}
```

`atomic_inc(&probe_count)` 是给 `wait_for_device_probe()` 用的计数 ——
`initcall` 阶段要等所有设备 probe 完才继续。返回 `-EPROBE_DEFER` 时，
设备被加进延迟队列。

### D2.5.5 第五层：`__driver_probe_device()`

它做三件「probe 之前」的准备：

```c
// drivers/base/dd.c:828-877
static int __driver_probe_device(const struct device_driver *drv, struct device *dev)
{
	int ret = 0;

	if (dev->p->dead || !device_is_registered(dev))
		return -ENODEV;
	if (dev->driver)
		return -EBUSY;

	/*
	 * In device_add(), the "struct device" gets linked into the subsystem's
	 * list of devices and broadcast to userspace (via uevent) before we're
	 * quite ready to probe. Those open pathways to driver probe before
	 * we've finished enough of device_add() to reliably support probe.
	 * Detect this and tell other pathways to try again later. device_add()
	 * itself will also try to probe immediately after setting
	 * "ready_to_probe".
	 */
	if (!dev_ready_to_probe(dev))
		return dev_err_probe(dev, -EPROBE_DEFER, "Device not ready to probe\n");

	/*
	 * Call dev_set_can_match() after calling dev_ready_to_probe(), so
	 * driver_deferred_probe_add() won't actually add the device to the
	 * deferred probe list when dev_ready_to_probe() returns false.
	 *
	 * When dev_ready_to_probe() returns false, it means that device_add()
	 * will do another probe() attempt for us.
	 */
	dev_set_can_match(dev);
	dev_dbg(dev, "bus: '%s': %s: matched device with driver %s\n",
		drv->bus->name, __func__, drv->name);

	pm_runtime_get_suppliers(dev);
	if (dev->parent)
		pm_runtime_get_sync(dev->parent);

	pm_runtime_barrier(dev);
	if (initcall_debug)
		ret = really_probe_debug(dev, drv);
	else
		ret = really_probe(dev, drv);
	pm_request_idle(dev);

	if (dev->parent)
		pm_runtime_put(dev->parent);

	pm_runtime_put_suppliers(dev);
	return ret;
}
```

两个 `pm_runtime_get_sync(dev->parent)` 值得留意：**probe 父设备之前会把它从
runtime suspend 里唤醒**。USB 接口的父设备是 USB 设备，PCIe 设备的父设备是桥 ——
父设备休眠着的话，子设备没法工作。

### D2.5.6 第六层：`really_probe()` —— 真正干活的地方

`really_probe()`（`drivers/base/dd.c:really_probe`）是整个设备模型的核心函数。它做的
事情按顺序是：

```c
// drivers/base/dd.c:653-699
static int really_probe(struct device *dev, const struct device_driver *drv)
{
	bool test_remove = IS_ENABLED(CONFIG_DEBUG_TEST_DRIVER_REMOVE) &&
			   !drv->suppress_bind_attrs;
	int ret, link_ret;

	if (defer_all_probes) {
		/*
		 * Value of defer_all_probes can be set only by
		 * device_block_probing() which, in turn, will call
		 * wait_for_device_probe() right after that to avoid any races.
		 */
		dev_dbg(dev, "Driver %s force probe deferral\n", drv->name);
		return -EPROBE_DEFER;
	}

	link_ret = device_links_check_suppliers(dev);
	if (link_ret == -EPROBE_DEFER)
		return link_ret;

	dev_dbg(dev, "bus: '%s': %s: probing driver %s with device\n",
		drv->bus->name, __func__, drv->name);
	if (!list_empty(&dev->devres_head)) {
		dev_crit(dev, "Resources present before probing\n");
		ret = -EBUSY;
		goto done;
	}

re_probe:
	device_set_driver(dev, drv);

	/* If using pinctrl, bind pins now before probing */
	ret = pinctrl_bind_pins(dev);
	if (ret)
		goto pinctrl_bind_failed;

	if (dev->bus->dma_configure) {
		ret = dev->bus->dma_configure(dev);
		if (ret)
			goto pinctrl_bind_failed;
	}

	ret = driver_sysfs_add(dev);
	if (ret) {
		dev_err(dev, "%s: driver_sysfs_add failed\n", __func__);
		goto sysfs_failed;
	}
```

逐条解释它为什么这么写：

| 步骤 | 为什么必须有 |
| --- | --- |
| `defer_all_probes` 检查 | 某些场景（suspend to RAM）必须冻结所有 probe |
| `device_links_check_suppliers()` | 检查它依赖的供应商设备（供电、时钟）就绪了没，没就 defer |
| `devres_head` 非空检查 | 上一次 probe 失败留下的资源没清干净，会导致状态错乱，直接 `-EBUSY` |
| `device_set_driver(dev, drv)` | **真正赋值 `dev->driver`** —— 从这一刻起设备「有主了」 |
| `pinctrl_bind_pins()` | 引脚复用要在驱动跑之前配好，否则第一个 MMIO 写就可能打歪 |
| `bus->dma_configure()` | 配 DMA mask、IOMMU 归属，必须在驱动分配 DMA 缓冲之前 |
| `driver_sysfs_add()` | 建 `/sys/bus/pci/drivers/<drv>/<BDF>` 和设备的 `driver` 软链 |

`device_set_driver` 这一步的时机很讲究：**它在驱动自己的 `probe` 之前就把
`dev->driver` 设上了**。这样一来，即使驱动的 `probe` 失败，设备也还「知道」
自己归谁管，内核能正确地做清理。

反过来说，`dev->driver != NULL` 并不代表
probe 成功 —— 判断绑定成功的标志是 `driver` 软链存在，或者
`device_is_bound()`（`drivers/base/dd.c:device_is_bound`）为真。

接着往下走：

```c
// drivers/base/dd.c:701-738
	if (dev->pm_domain && dev->pm_domain->activate) {
		ret = dev->pm_domain->activate(dev);
		if (ret)
			goto probe_failed;
	}

	ret = call_driver_probe(dev, drv);
	if (ret) {
		/*
		 * If fw_devlink_best_effort is active (denoted by -EAGAIN), the
		 * device might actually probe properly once some of its missing
		 * suppliers have probed. So, treat this as if the driver
		 * returned -EPROBE_DEFER.
		 */
		if (link_ret == -EAGAIN)
			ret = -EPROBE_DEFER;

		/*
		 * Return probe errors as positive values so that the callers
		 * can distinguish them from other errors.
		 */
		ret = -ret;
		goto probe_failed;
	}

	ret = device_add_groups(dev, drv->dev_groups);
	if (ret) {
		dev_err(dev, "device_add_groups() failed\n");
		goto dev_groups_failed;
	}

	if (dev_has_sync_state(dev)) {
		ret = device_create_file(dev, &dev_attr_state_synced);
		if (ret) {
			dev_err(dev, "state_synced sysfs add failed\n");
			goto dev_sysfs_state_synced_failed;
		}
	}
```

**注意 `ret = -ret;`**（`drivers/base/dd.c:really_probe`）—— probe 失败后，返回值被取反，
变成**正数**。

这是一个很容易踩的坑：`really_probe()` 返回正数表示失败，
返回 0 表示成功。而 `call_driver_probe()` 内部返回的还是原始的负 errno。
`driver_probe_device()` 的返回值因此是「正数 = 失败，0 = 成功」。

再往下是成功路径和失败路径的分岔：

```c
// drivers/base/dd.c:757-776
	driver_bound(dev);
	dev_dbg(dev, "bus: '%s': %s: bound device to driver %s\n",
		drv->bus->name, __func__, drv->name);
	goto done;

dev_sysfs_state_synced_failed:
dev_groups_failed:
	device_remove(dev);
probe_failed:
	driver_sysfs_remove(dev);
sysfs_failed:
	bus_notify(dev, BUS_NOTIFY_DRIVER_NOT_BOUND);
	if (dev->bus && dev->bus->dma_cleanup)
		dev->bus->dma_cleanup(dev);
pinctrl_bind_failed:
	device_links_no_driver(dev);
	device_unbind_cleanup(dev);
done:
	return ret;
}
```

失败路径是**一条按 label 逐级回退的链**：`device_remove()` → 撤掉 sysfs 软链 →
通知总线「没绑上」→ 清 DMA 配置 → 清 device links → `device_unbind_cleanup()`
释放 devres。**每一步都对应前面成功路径上做过的某个动作**，这个「逆序回滚」
是 `really_probe` 里最容易看漏的设计。

`driver_bound()`（`drivers/base/dd.c:driver_bound`）是成功路径的终点，它把设备挂进
驱动的设备链表、通知 device links、发 `KOBJ_BIND` uevent。

### D2.5.7 `call_driver_probe()`：总线级 probe 的中转

`really_probe()` 并不直接调 `drv->probe`，而是调 `call_driver_probe()`
（`drivers/base/dd.c:call_driver_probe`）：

```c
// drivers/base/dd.c:622-651
static int call_driver_probe(struct device *dev, const struct device_driver *drv)
{
	int ret = 0;

	if (dev->bus->probe)
		ret = dev->bus->probe(dev);
	else if (drv->probe)
		ret = drv->probe(dev);

	switch (ret) {
	case 0:
		break;
	case -EPROBE_DEFER:
		/* Driver requested deferred probing */
		dev_dbg(dev, "Driver %s requests probe deferral\n", drv->name);
		break;
	case -ENODEV:
	case -ENXIO:
		dev_dbg(dev, "probe with driver %s rejects match %d\n",
			drv->name, ret);
		break;
	default:
		/* driver matched but the probe failed */
		dev_err(dev, "probe with driver %s failed with error %d\n",
			drv->name, ret);
		break;
	}

	return ret;
}
```

**注意 `dev->bus->probe` 优先于 `drv->probe`。** 总线可以「截胡」——PCI 总线的
`probe` 回调是 `pci_device_probe()`（`drivers/pci/pci-driver.c:pci_device_probe`）。

它先做 PCI 特有的检查（是不是 SR-IOV VF、能不能 probe），再转手调
`pci_call_probe()` → 驱动的 `drv->probe(pdev, id)`。

这个中转层让总线能统一处理
「驱动 probe 之前该做什么」，比如 PCIe 的 runtime PM、SR-IOV 的特殊逻辑。

## D2.6 probe 的返回值与 `-EPROBE_DEFER`

### D2.6.1 三种结局

驱动的 `probe` 返回值决定了设备模型的走向：

| 返回值 | 语义 | 内核的反应 |
| --- | --- | --- |
| `0` | 成功 | 走成功路径，`driver_bound()`，建软链 |
| `-EPROBE_DEFER` | 「依赖还没就绪，等会儿再来」 | 设备进延迟队列，稍后重试 |
| `-ENODEV` / `-ENXIO` | 「这个设备我不要」 | 换下一个驱动试（`call_driver_probe` 里只打 debug 日志） |
| 其他负值 | 真的出错了 | 打 `dev_err`，进失败路径解绑 |

`-ENODEV` 特别值得注意：它**不是**「出错」，而是「拒绝」。内核会安静地换下一个
驱动继续试。这类返回值适合「我是这个总线的通用驱动，但这个具体设备我处理不了」。

### D2.6.2 延迟 probe 的队列在哪

`-EPROBE_DEFER` 不是简单地「稍后重试」—— 内核维护了两条链表：

| 链表 | 用途 |
| --- | --- |
| `deferred_probe_pending_list` | 已经 defer、正在等依赖的设备 |
| `deferred_probe_active_list` | 本轮要重试的设备 |

处理它们的是 `deferred_probe_work_func()`（`drivers/base/dd.c:deferred_probe_work_func`），
挂在一个普通 workqueue 上：

```c
// drivers/base/dd.c:82-108
static void deferred_probe_work_func(struct work_struct *work)
{
	struct device *dev;
	struct device_private *private;
	/*
	 * This block processes every device in the deferred 'active' list.
	 * Each device is removed from the active list and passed to
	 * bus_probe_device_deferred() to re-attempt the probe.  The loop
	 * continues until every device in the active list is removed and
	 * retried.
	 *
	 * Note: Once the device is removed from the list and the mutex is
	 * released, it is possible for the device get freed by another thread
	 * and cause a illegal pointer dereference.  This code uses
	 * get/put_device() to ensure the device structure cannot disappear
	 * from under our feet.
	 */
	mutex_lock(&deferred_probe_mutex);
	while (!list_empty(&deferred_probe_active_list)) {
		private = list_first_entry(&deferred_probe_active_list,
					typeof(*dev->p), deferred_probe);
		dev = private->device;
		list_del_init(&private->deferred_probe);

		get_device(dev);

		__device_set_deferred_probe_reason(dev, NULL);
```

work 本身是 `static DECLARE_WORK(deferred_probe_work, deferred_probe_work_func);`
（`drivers/base/dd.c:deferred_probe_work`）。

**谁来触发重试？** 关键是 `driver_deferred_probe_trigger()`（`drivers/base/dd.c:driver_deferred_probe_trigger`）。
任何「某个设备刚刚 probe 成功」的事件都会调它，把 pending 列表里的设备搬到
active 列表、重新排队 work。

`driver_bound()` 里就有一句
`driver_deferred_probe_trigger()`（`drivers/base/dd.c:driver_deferred_probe_trigger`）。

所以延迟 probe 的实际机制是：**谁先就绪谁喊一嗓子，大家再试一轮。**

### D2.6.3 超时：不让 defer 无限期挂着

如果依赖永远不来，设备会永远 defer。内核给了一个超时兜底：

- `driver_deferred_probe_timeout`（`drivers/base/dd.c:driver_deferred_probe_timeout`），默认值来自
  `CONFIG_DRIVER_DEFERRED_PROBE_TIMEOUT`，也可以用内核参数
  `deferred_probe_timeout=` 覆盖（`drivers/base/dd.c:deferred_probe_timeout_setup`）；
- 超时工作项 `deferred_probe_timeout_work`（`drivers/base/dd.c:deferred_probe_timeout_work`），
  跑 `deferred_probe_timeout_work_func()`（`drivers/base/dd.c:deferred_probe_timeout_work_func`），
  它把超时置 0、强制触发一轮重试，并打印还在 pending 的设备：

```c
// drivers/base/dd.c:302-318
static void deferred_probe_timeout_work_func(struct work_struct *work)
{
	struct device_private *p;

	fw_devlink_drivers_done();

	driver_deferred_probe_timeout = 0;
	driver_deferred_probe_trigger();
	flush_work(&deferred_probe_work);

	mutex_lock(&deferred_probe_mutex);
	list_for_each_entry(p, &deferred_probe_pending_list, deferred_probe)
		dev_warn(p->device, "deferred probe pending: %s", p->deferred_probe_reason ?: "(reason unknown)\n");
	mutex_unlock(&deferred_probe_mutex);

	fw_devlink_probing_done();
}
```

`deferred_probe_reason` 是驱动用 `dev_err_probe()` 或
`device_set_deferred_probe_reason()`（`drivers/base/dd.c:device_set_deferred_probe_reason`）写进去的
人类可读原因，比如「clock not ready」。超时一到，这些原因会被一条条打出来。

`deferred_probe_initcall()`（`drivers/base/dd.c:deferred_probe_initcall`）是个 `late_initcall`，
它负责把延迟 probe 打开（`driver_deferred_probe_enable = true`）并做第一轮重试，
同时安排超时工作项。

**延迟 probe 被刻意推迟到 `late_initcall` 才允许所有设备开始重试**，
免得跟大批设备的正常 probe 抢 CPU。

### D2.6.4 哪些依赖会造成 defer

这是最容易踩坑的一块。以下场景都会返回 `-EPROBE_DEFER`：

| 依赖 | 典型代码位置 | 场景 |
| --- | --- | --- |
| I2C adapter 还没注册 | `drivers/i2c/i2c-core-of-prober.c:i2c_of_probe_component` | 设备树里 `i2c2` 在 `i2c1` 后面声明 |
| regulator（供电）未就绪 | `drivers/regulator/core.c:set_machine_constraints` | 上游 regulator 的 probe 还没跑 |
| clock（时钟）父节点缺失 | `drivers/clk/clk.c:clk_core_fill_parent_index` | 时钟树还没注册完 |
| reset（复位）GPIO 未就绪 | `drivers/reset/core.c:__reset_add_reset_gpio_device` | 复位脚的 GPIO 控制器还没 probe |
| device link 的 supplier 未就绪 | `drivers/base/core.c:device_links_check_suppliers` | 设备树声明了 `links`，supplier 还没绑上 |

内建的 `dev_err_probe()`（`drivers/base/core.c:dev_err_probe`）会把这两种情况分开处理：

```c
	switch (err) {
	case -EPROBE_DEFER:
		device_set_deferred_probe_reason(dev, &vaf);
		dev_dbg(dev, "error %pe: %pV", ERR_PTR(err), &vaf);
		break;
```

**`-EPROBE_DEFER` 只打 `dev_dbg`（要开 `dynamic_debug` 才看得到），
其他错误打 `dev_err`。** 这是设计上的取舍：defer 是「正常流程」不是错误，
刷屏会淹掉真正的问题。所以你在 `dmesg` 里看不到 defer 的详细原因，
得靠 debugfs。

### D2.6.5 probe 一直 defer 怎么排查

按这个顺序查：

```bash
# 1. 看还有哪些设备卡在 pending 列表里（最直接）
sudo cat /sys/kernel/debug/devices_deferred

# 2. 看某个设备的状态
cat /sys/bus/pci/devices/0000:03:00.0/driver     # 不存在 = 没绑上
cat /sys/bus/pci/devices/0000:03:00.0/uevent     # 内核认为它该由谁管

# 3. 打开动态调试，把 defer 的原因打出来
echo 'file drivers/base/dd.c +p' | sudo tee /sys/kernel/debug/dynamic_debug/control
dmesg -w | grep -i "probe\|defer"

# 4. 找依赖链：哪个 supplier 没就绪
dmesg | grep -iE "defer|failed to probe|supplier"
```

`/sys/kernel/debug/devices_deferred` 的实现是 `deferred_devs_show()`
（`drivers/base/dd.c:deferred_devs_show`），它打印 pending 列表里每个设备的名字和 defer 原因：

```c
// drivers/base/dd.c:245-258
static int deferred_devs_show(struct seq_file *s, void *data)
{
	struct device_private *curr;

	mutex_lock(&deferred_probe_mutex);

	list_for_each_entry(curr, &deferred_probe_pending_list, deferred_probe)
		seq_printf(s, "%s\t%s", dev_name(curr->device),
			   curr->deferred_probe_reason ?: "\n");

	mutex_unlock(&deferred_probe_mutex);

	return 0;
}
```

如果 `deferred_probe_reason` 是空的（原因未知），多半是驱动直接 `return -EPROBE_DEFER;`
而没有用 `dev_err_probe()` 报出原因 —— 这是驱动作者的锅，不是内核的问题。

还有两个诊断开关：

- 内核参数 `deferred_probe_timeout=0` 可以**彻底关掉**延迟 probe，
  这样所有 defer 会立刻变成硬错误，错误信息直接出现在 `dmesg` 里；
- `driver_deferred_probe_check_state()`（`drivers/base/dd.c:driver_deferred_probe_check_state`）是给驱动用的
  辅助函数，它在「initcall 已完成且模块被禁用」时返回 `-ENODEV`，
  在「超时且模块可用」时返回 `-ETIMEDOUT`，把 defer 变成确定的失败。

把[延迟探测](/labs/linux-kernel/#probe)的观察窗口从两轮延长到四轮。若首轮返回的是 -ENODEV，而非 -EPROBE_DEFER，增加轮次还有用吗？

## D2.7 devres：probe 失败时的自动收尾

### D2.7.1 手动释放的经典 bug

传统写法里，驱动在 `probe` 里申请了三样东西，然后失败时必须手动倒回来：

```c
static int my_probe(struct device *dev)
{
	void *mem;

	mem = kmalloc(4096, GFP_KERNEL);
	if (!mem)
		return -ENOMEM;

	irq = request_irq(IRQ, handler, 0, "my", dev);
	if (irq < 0) {
		kfree(mem);              /* ← 忘了这行就漏了 */
		return irq;
	}

	if (some_other_failure()) {
		free_irq(IRQ, dev);
		kfree(mem);              /* ← 忘了这行就漏了 */
		return -EIO;
	}
	return 0;
}
```

每加一个失败分支就要加一行释放。写十次、忘一次，就是资源泄漏 —— 而且是那种
「只在出错时出现、平时测试不出来」的泄漏。

### D2.7.2 devres 的做法

devres 把「资源」和「释放函数」绑在一起，挂在 `dev->devres_head` 链表上
（`include/linux/device.h:device`）。设备解绑时统一释放：

```c
// drivers/base/devres.c:558-578
int devres_release_all(struct device *dev)
{
	unsigned long flags;
	LIST_HEAD(todo);
	int cnt;

	/* Looks like an uninitialized device structure */
	if (WARN_ON(dev->devres_head.next == NULL))
		return -ENODEV;

	/* Nothing to release if list is empty */
	if (list_empty(&dev->devres_head))
		return 0;

	spin_lock_irqsave(&dev->devres_lock, flags);
	cnt = remove_nodes(dev, dev->devres_head.next, &dev->devres_head, &todo);
	spin_unlock_irqrestore(&dev->devres_lock, flags);

	release_nodes(dev, &todo);
	return cnt;
}
```

调用点是 `device_unbind_cleanup()`（`drivers/base/dd.c:device_unbind_cleanup`），它出现在两处：
`really_probe()` 的失败路径（`drivers/base/dd.c:really_probe`）和驱动被卸载时。

**这就是 devres 可靠的原因：释放不写在驱动的错误分支里，而是写在设备模型
统一管理的解绑流程里。** 驱动只管申请，不管释放 —— 只要申请的时候用了 `devm_` 版本，
无论 probe 在哪一步失败、无论失败多少次，资源都会被回收。

### D2.7.3 `devm_` 变体是怎么注册的

`devm_ioremap_resource()` 是个典型的例子。它的头文件声明和实现分成两半：

`include/linux/device/devres.h:devm_free_pages` 是一份 `!CONFIG_HAS_IOMEM` 时的空实现；
真正的实现在 `lib/devres.c:devm_ioremap_resource`：

```c
// lib/devres.c:188-193
void __iomem *devm_ioremap_resource(struct device *dev,
				    const struct resource *res)
{
	return __devm_ioremap_resource(dev, res, DEVM_IOREMAP);
}
EXPORT_SYMBOL(devm_ioremap_resource);
```

干活的是 `__devm_ioremap_resource()`（`lib/devres.c:__devm_ioremap_resource`）：
查类型、**申请内存**（`devm_request_mem_region` 走
`__devm_request_region()`，`ioport.h:__devm_request_region`）、ioremap。
三步都注册 devres：

```c
// lib/devres.c:154-167
	if (!devm_request_mem_region(dev, res->start, size, pretty_name)) {
		ret = dev_err_probe(dev, -EBUSY, "can't request region for resource %pR\n", res);
		return IOMEM_ERR_PTR(ret);
	}

	dest_ptr = __devm_ioremap(dev, res->start, size, type);
	if (!dest_ptr) {
		devm_release_mem_region(dev, res->start, size);
		ret = dev_err_probe(dev, -ENOMEM, "ioremap failed for resource %pR\n", res);
		return IOMEM_ERR_PTR(ret);
	}

	return dest_ptr;
}
```

注意**失败时还要手动 `devm_release_mem_region()`** —— 因为此时还没返回给调用者，
devres 的自动释放不会触发。这段代码正是「devres 不是万能的，失败路径要自己收拾」
的例证：申请了三样（region、映射、以及名字字符串），失败时要倒回两步。

`devm_` 系列的完整清单很长（`devm_kzalloc`、`devm_kfree`、`devm_clk_get`、
`devm_regulator_get`、`devm_request_irq`……），规律是：**`devm_` 版本 = 原版本 +
自动挂在 `dev->devres_head` 上**。写新驱动时，优先找 `devm_` 版本。

## D2.8 中断：request_irq、threaded IRQ 与 MSI-X

### D2.8.1 `request_irq` 与 threaded IRQ

`request_irq()` 在这棵树里是一个 inline 包装：

```c
// include/linux/interrupt.h:174-179
static inline int __must_check
request_irq(unsigned int irq, irq_handler_t handler, unsigned long flags,
	    const char *name, void *dev)
{
	return request_threaded_irq(irq, handler, NULL, flags | IRQF_COND_ONESHOT, name, dev);
}
```

它加了一个 `IRQF_COND_ONESHOT` 标志，然后转给 `request_threaded_irq()`
（`kernel/irq/manage.c:request_threaded_irq`）—— **这棵树里所有中断请求最终都走 threaded IRQ
的实现**。

threaded IRQ 的模型是两级：

| 概念 | 含义 |
| --- | --- |
| hard handler | 在中断上下文（关中断、不能睡眠）执行，只做最少的事：读寄存器、清中断源 |
| thread handler | 在进程上下文（kthread）执行，可以睡眠、可以拿锁 |

调用 `request_irq()` 时 handler 是 primary（hard），thread_fn 是 NULL。

调用 `request_threaded_irq()` 时如果 handler 是 NULL，内核会装一个默认的
primary handler（`irq_default_primary_handler()`，`kernel/irq/manage.c:irq_default_primary_handler`），
把真正的活儿交给 thread_fn。

**工程上为什么重要？** 大量设备的 IRQ handler 需要睡眠 —— 要拿 mutex、要分配内存、
要访问可能睡眠的子系统（`copy_to_user` 之类）。

老式的 hard handler 里干这些事
会触发 "sleeping function called from invalid context" 警告甚至死锁。
threaded IRQ 之后，驱动可以放心地在 thread_fn 里做重活。

一个典型的 GPU 中断 handler 就是这个模式：hard handler 只从 MMIO 读一个
「事件寄存器」确认有中断，然后唤醒一个 kthread 去处理真正的命令队列。

**关于 `request_irq_sync`**：这个 API 在早期内核里存在，用来「同步地」请求中断
（确保 handler 在返回前已经就绪）。但它在这棵源码树里**已经不存在** ——
全树 grep 不到 `request_irq_sync`。老文章里提到它的地方需要更正。

现在需要类似语义时，正确的做法是用 `request_threaded_irq()` 明确指定
thread handler，或者依赖 `IRQF_ONESHOT` + 正确的中断屏蔽序列。

### D2.8.2 irq_domain：hwirq 到 virq 的翻译

中断号有两套编号：

| 概念 | 谁分配 | 例子 |
| --- | --- | --- |
| `hwirq`（硬件中断号） | 中断控制器 / 设备自己 | PCI 的 MSI-X 向量号 0..N |
| `virq`（Linux 中断号） | 内核的 irq domain | `/proc/interrupts` 第一列的数字 |

`irq_domain` 就是这两套编号之间的翻译表。域的操作回调定义在
`struct irq_domain_ops`（`include/linux/irqdomain.h:irq_domain_ops`），核心是
`alloc`、`map`、`xlate`、`free` 四个。

分配 virq 的入口是 `irq_domain_alloc_irqs()`：

```c
// include/linux/irqdomain.h:624-628
static inline int irq_domain_alloc_irqs(struct irq_domain *domain, unsigned int nr_irqs,
					int node, void *arg)
{
	return __irq_domain_alloc_irqs(domain, -1, nr_irqs, node, arg, false, NULL);
}
```

它转给 `__irq_domain_alloc_irqs()`（`kernel/irq/irqdomain.c:__irq_domain_alloc_irqs`），后者真正
分配 virq 并调用域的 `ops->alloc` 回调。

把 virq 和 hwirq 关联起来是 `irq_domain_associate()`：

```c
// kernel/irq/irqdomain.c:713-723
int irq_domain_associate(struct irq_domain *domain, unsigned int virq,
			 irq_hw_number_t hwirq)
{
	int ret;

	mutex_lock(&domain->root->mutex);
	ret = irq_domain_associate_locked(domain, virq, hwirq);
	mutex_unlock(&domain->root->mutex);

	return ret;
}
```

域本身有三种常见形态：

| 形态 | 创建函数 | 适用 |
| --- | --- | --- |
| linear | `irq_domain_create_linear()`（`include/linux/irqdomain.h:irq_domain_create_linear`） | 硬件中断号连续（老式 PIC、GIC 的 SPI） |
| tree | `irq_domain_create_tree()`（`include/linux/irqdomain.h:irq_domain_create_tree`） | 硬件中断号稀疏（PCI MSI） |
| hierarchy | `irq_domain_create_hierarchy()`（`include/linux/irqdomain.h:irq_domain_create_hierarchy`） | 多级中断控制器（PCIe MSI → 中断控制器 → CPU） |

层级域是现代平台的标准配置：**PCIe 的 MSI 消息先送到中断控制器（domain A），
由它再分配一个 CPU 中断（domain B）**。所以一个设备的 MSI 中断实际经过两层
映射，`/proc/interrupts` 里看到的是最里层那个 virq。

**注意 `irq_domain_add_irq()` 这个名字在这棵树里也不存在**（全树 grep 无结果）。
现在的 API 是 `irq_domain_alloc_irqs()` + `irq_domain_associate()`，
或者在层级域下用 `ops->alloc` 回调。

### D2.8.3 MSI-X：为什么 GPU 偏爱它

PCI 设备有两种中断方式：

| 方式 | 中断数量 | 硬件机制 | 代价 |
| --- | --- | --- | --- |
| INTx（传统） | 1（4 条线共享） | 拉低一根中断线 | 共享 → 必须串行化；中断风暴时性能崩 |
| MSI / MSI-X | MSI 最多 32 个，MSI-X 最多 2048 个 | 写内存地址（消息） | 需要地址空间；不能共享 |

MSI-X 是 MSI 的增强版：**每个向量有独立的地址**，而且消息被写进设备的
MSI-X 表格里（表格在设备自己的 MMIO 空间，硬件行为像一张「消息队列」）。

GPU 为什么偏爱 MSI-X？三个原因：

1. **多队列并行**。现代 GPU 有一堆硬件队列（渲染、拷贝、计算、编解码），
   每个队列一个中断向量，中断处理可以并行；INTx 只有一根线，全部串行。
2. **不需要共享锁**。INTx 共享意味着多个 CPU 可能同时处理同一条设备的
   中断，必须用自旋锁保护设备寄存器；MSI-X 每向量独立，可以直接用 per-CPU 队列。
3. **中断亲和性可控**。每个向量可以绑到不同的 CPU 核上。

内核里的入口是 `pci_alloc_irq_vectors()`（`drivers/pci/msi/api.c:pci_alloc_irq_vectors`）：

```c
// drivers/pci/msi/api.c:252-297
int pci_alloc_irq_vectors_affinity(struct pci_dev *dev, unsigned int min_vecs,
				   unsigned int max_vecs, unsigned int flags,
				   struct irq_affinity *affd)
{
	struct irq_affinity msi_default_affd = {0};
	int nvecs = -ENOSPC;

	if (flags & PCI_IRQ_AFFINITY) {
		if (!affd)
			affd = &msi_default_affd;
	} else {
		if (WARN_ON(affd))
			affd = NULL;
	}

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
EXPORT_SYMBOL(pci_alloc_irq_vectors_affinity);
```

分配顺序是 **MSI-X → MSI → INTx**（`PCI_IRQ_MSIX` / `PCI_IRQ_MSI` /
`PCI_IRQ_INTX` 三个标志定义在 `include/linux/pci.h:PCI_IRQ_INTX`）。
拿到向量数之后，用 `pci_irq_vector(dev, nr)` 取出第 nr 个向量对应的
**Linux virq**。

再交给 `request_threaded_irq()`。

硬件上这一切落在 PCI 配置空间的 MSI-X 能力结构（偏移 0x40）和设备 MMIO 里的
MSI-X 表格（每项 16 字节：消息地址 8 字节 + 数据 4 字节 + 向量控制 4 字节）。
每个 MSI-X 表项就存着「这个向量触发时，往这个地址写这个数据」。

内核把它实现成一个 irq_domain：`ops->alloc` 分配 virq 并写表项，
`ops->map` 把它挂到 `pci_msix_prepare_desc()`（`drivers/pci/msi/irqdomain.c:pci_msix_prepare_desc`）
描述的 `msi_desc` 上。

### D2.8.4 亲和性与 `/proc/interrupts`

IRQ 可以绑到特定的 CPU 上。内核接口是 `irq_set_affinity()`：

```c
// kernel/irq/manage.c:483-486
int irq_set_affinity(unsigned int irq, const struct cpumask *cpumask)
{
	return __irq_set_affinity(irq, cpumask, false);
}
```

它是 `EXPORT_SYMBOL_GPL` 的，驱动可以直接调。GPU 驱动通常**不**手动设亲和性，
而是交给 `pci_alloc_irq_vectors()` 加 `PCI_IRQ_AFFINITY` 标志，让内核自动
把向量摊到各个核上（`irq_create_affinity_masks()`）。

`/proc/interrupts` 是内核给的诊断视图，实现在 `kernel/irq/proc.c`：

```text
$ cat /proc/interrupts
           CPU0       CPU1       CPU2       CPU3
  0:         14          0          0          0   IO-APIC-edge      timer
  9:          0          0          0          0   IO-APIC-fasteoi   acpi
 24:      10234       2341       1234        567   PCI-MSI-edge      ahci
 25:          0       12345       2345       345   PCI-MSI-edge      nvme
100:       8901       8902       8903       8904   PCI-MSI-X        amdgpu
```

各列的含义：

- 前几列是各 CPU 上这个中断的处理次数；**某列数字持续增长 = 中断正在往那个核上跑**；
- 倒数第二列是中断控制器的名字（`PCI-MSI-X`、`IO-APIC-edge`、`IR-PCI-MSI`……）；
- 最后一列是注册时给的设备名（在 `request_irq()` 的 `name` 参数里）。

看 GPU 的中断分布，`PCI-MSI-X` 那一行的数字应该均匀分布在各个核上 ——
如果全挤在一列，说明亲和性没配好。

更细的视图在 `/proc/irq/<N>/` 目录下：`effective_affinity_list` 是实际生效的亲和性，
`smp_affinity_list` 是用户请求的，`node` 是 NUMA 节点分布。

## D2.9 一个最小 PCI 驱动的骨架

下面是示意代码（**不是源码原文**，所以没有锚注释）。它把本文讲的流程串起来：
注册 → probe 里申请资源 → 请求中断 → remove 里逆序释放。

```c
// SPDX-License-Identifier: GPL-2.0
#include <linux/module.h>
#include <linux/pci.h>
#include <linux/interrupt.h>
#include <linux/io.h>

#define MY_VENDOR_ID  0x10de
#define MY_DEVICE_ID  0x2484

struct my_dev {
	struct pci_dev *pdev;
	void __iomem *regs;
	int irq;
	void *priv;
};

/* 硬件相关的部分略去 */
static irqreturn_t my_irq_handler(int irq, void *dev_id);
static int my_hw_init(struct my_dev *d);
static void my_hw_fini(struct my_dev *d);

static int my_probe(struct pci_dev *pdev, const struct pci_device_id *id)
{
	struct my_dev *d;
	int ret;

	/* 1. 打开设备：使能 memory/IO 空间解码，唤醒设备 */
	ret = pci_enable_device(pdev);
	if (ret)
		return ret;

	/* 2. 独占 BAR 资源，防止别的驱动抢 */
	ret = pci_request_regions(pdev, "my_drv");
	if (ret)
		goto err_disable;

	/* 3. 映射 BAR0 到内核地址空间 */
	d = devm_kzalloc(&pdev->dev, sizeof(*d), GFP_KERNEL);
	if (!d)
		goto err_regions;
	d->pdev = pdev;
	d->regs = pci_iomap(pdev, 0, 0);
	if (!d->regs)
		goto err_regions;

	/* 4. 申请中断向量：优先 MSI-X，MSI 都不行就退回 INTx */
	ret = pci_alloc_irq_vectors(pdev, 1, 4, PCI_IRQ_MSIX | PCI_IRQ_INTX);
	if (ret < 0)
		goto err_unmap;

	d->irq = pci_irq_vector(pdev, 0);
	/* hard handler 传 NULL，内核会装默认的 irq_default_primary_handler，
	 * 真正的活儿交给线程化的 my_irq_handler */
	ret = devm_request_threaded_irq(&pdev->dev, d->irq, NULL,
					my_irq_handler, IRQF_ONESHOT, "my_drv", d);
	if (ret)
		goto err_vectors;

	/* 5. 把设备指针挂到 pci_dev 上，供 open/ioctl 使用 */
	pci_set_drvdata(pdev, d);

	/* 6. 真正的硬件初始化 */
	ret = my_hw_init(d);
	if (ret)
		goto err_irq;

	return 0;

err_irq:
	/* d 和 irq 是 devm_ 管的，probe 失败时内核会自己回收，这里不用管 */
err_vectors:
	pci_free_irq_vectors(pdev);
err_unmap:
	pci_iounmap(pdev, d->regs);
err_regions:
	pci_release_regions(pdev);
err_disable:
	pci_disable_device(pdev);
	return ret;
}

static void my_remove(struct pci_dev *pdev)
{
	struct my_dev *d = pci_get_drvdata(pdev);

	my_hw_fini(d);
	pci_set_drvdata(pdev, NULL);
	/* devm_ 管理的部分（d、irq）在 unbind 时由内核自动回收；
	 * 但 pci_alloc_irq_vectors() 分配的向量不属于 devres，要自己释放 */
	pci_free_irq_vectors(pdev);
}

static const struct pci_device_id my_id_table[] = {
	{ PCI_DEVICE(MY_VENDOR_ID, MY_DEVICE_ID) },
	{ }
};
MODULE_DEVICE_TABLE(pci, my_id_table);

static struct pci_driver my_driver = {
	.name     = "my_drv",
	.id_table = my_id_table,
	.probe    = my_probe,
	.remove   = my_remove,
};
module_pci_driver(my_driver);
```

对应的 Makefile 和 Kconfig：

```makefile
# Makefile
obj-$(CONFIG_MY_DRV) += my_drv.o

# Kconfig
config MY_DRV
	tristate "My PCI driver"
	depends on PCI
	help
	  A minimal example driver showing the device model lifecycle.
```

**几点值得注意的地方**：

1. **`pci_enable_device()` 要在 `pci_request_regions()` 之前**：前者写 PCI 命令
   寄存器的 Memory/IO Enable 位把设备打开，后者向资源管理器申请 BAR 区间。
   顺序反了会拿到一个还没被使能的地址空间。
2. **`pci_request_regions()` 必须在 `pci_iomap()` 之前**：资源管理器会检查这段
   地址有没有被别人占用 —— 这就是「两个驱动抢同一块卡」时你会看到
   `pci: BAR 0 can't be claimed` 的原因。
3. **`pci_iomap()` 出来的地址不能直接解引用**，必须用 `readl()` / `writel()`。
   BAR 可能落在 MMIO 空间也可能是 I/O 空间（用 `readb()`/`inb()`），
   32 位平台上映射地址还可能被截断。
4. **`devm_` 分配的内存和 `devm_request_threaded_irq()` 注册的中断不用手动释放**，
   但 `pci_alloc_irq_vectors()` 分配的向量属于 PCI 子系统，要显式
   `pci_free_irq_vectors()`。
5. **`module_pci_driver()` 宏**把 `pci_register_driver()` 和
   `pci_unregister_driver()` 展开成 module 的 init/exit。展开后是
   `__pci_register_driver()`（`drivers/pci/pci-driver.c:__pci_register_driver`）：

```c
// drivers/pci/pci-driver.c:1528-1544
int __pci_register_driver(struct pci_driver *drv, struct module *owner,
			  const char *mod_name)
{
	/* initialize common driver fields */
	drv->driver.name = drv->name;
	drv->driver.bus = &pci_bus_type;
	drv->driver.owner = owner;
	drv->driver.mod_name = mod_name;
	drv->driver.groups = drv->groups;
	drv->driver.dev_groups = drv->dev_groups;

	spin_lock_init(&drv->dynids.lock);
	INIT_LIST_HEAD(&drv->dynids.list);

	/* register with core */
	return driver_register(&drv->driver);
}
```

`driver_register()`（`drivers/base/driver.c:driver_register`）接着调 `bus_add_driver()`
（`drivers/base/bus.c:bus_add_driver`），后者把驱动挂进 `sp->klist_drivers`。

并且 —— 如果总线开了自动 probe —— 调 `driver_attach()`（`drivers/base/dd.c:driver_attach`）
回头扫一遍已有的设备。这就是「驱动后加载」的那条路径。

## D2.10 排查手册

按「现象 → 命令 → 落点」的顺序整理：

| 现象 | 命令 | 落点 |
| --- | --- | --- |
| 设备完全没出现 | `dmesg` &#124; `grep -i pci` | PCI 枚举有没有跑；`/sys/bus/pci/devices/` 下有没有它 |
| 设备出现了但没绑驱动 | `cat /sys/bus/pci/devices/0000:03:00.0/driver` | 软链不存在 = 没绑上 |
| 内核认为该谁管 | `cat /sys/bus/pci/devices/0000:03:00.0/modalias` | udev 靠它决定加载哪个模块 |
| 手工触发 uevent | `cat /sys/bus/pci/devices/0000:03:00.0/uevent` | 打印 `MODALIAS=` 等环境变量 |
| 人类可读的绑定状态 | `lspci -k -s 03:00.0` | "Kernel driver in use" |
| probe 报了什么 | `dmesg` &#124; `grep -i probe` | `probe with driver X failed with error N` |
| 卡在延迟 probe | `cat /sys/kernel/debug/devices_deferred` | 设备名 + defer 原因 |
| 中断分发情况 | `cat /proc/interrupts` | 哪一列在涨 |
| 单个中断的详情 | `ls /proc/irq/`、`cat /proc/irq/N/effective_affinity_list` | 亲和性、NUMA 节点 |
| 在线换绑 | `echo 0000:03:00.0 > /sys/bus/pci/drivers/<drv>/unbind` | `unbind_store()`，`drivers/base/bus.c:unbind_store` |
| 强制指定驱动 | `echo -n <drv> > /sys/bus/pci/devices/0000:03:00.0/driver_override` | `driver_override_store()`，`drivers/base/bus.c:driver_override_store` |
| 重新扫一遍总线 | `echo 1 > /sys/bus/pci/drivers_probe` | `bus_attr_drivers_probe`，`drivers/base/bus.c:bus_attr_drivers_probe` |
| 关掉自动 probe | `echo 0 > /sys/bus/pci/drivers_autoprobe` | 之后只能手工 `bind` |
| 设备被占用 | `lspci -vv -s 03:00.0` | "Region 0: Memory at ... (disabled)" |

几个组合起来特别有用的：

```bash
# 一次性看清楚某个设备的状态
DEV=/sys/bus/pci/devices/0000:03:00.0
echo "--- driver:";   ls -l $DEV/driver 2>&1
echo "--- modalias:"; cat $DEV/modalias
echo "--- uevent:";   cat $DEV/uevent
echo "--- override:"; cat $DEV/driver_override 2>&1
echo "--- deferred:"; cat /sys/kernel/debug/devices_deferred
```

## D2.11 这棵树里和「老文章」不一样的地方

设备模型的骨架几十年没变，但细节一直在挪。读老文章时注意这几处：

| 老文章里的说法 | 这棵树里的实际情况 |
| --- | --- |
| `include/linux/bus.h` 定义 `struct bus_type` | 挪到了 **`include/linux/device/bus.h`**（`include/linux/device/bus.h:bus_type`） |
| `include/linux/class.h` 定义 `struct class` | 挪到了 **`include/linux/device/class.h`**（`include/linux/device/class.h:level`） |
| `struct device_driver` 在 `include/linux/device.h` | 在 **`include/linux/device/driver.h`**（`include/linux/device/driver.h:device_driver`） |
| 通用匹配函数叫 `bus_match_device()` | 实际是 **`driver_match_device()`**（`drivers/base/base.h:driver_match_device`），它只是转发到 `bus->match` |
| `request_irq_sync()` | **这棵树里已不存在**，全树 grep 无结果 |
| `irq_domain_add_irq()` | **这棵树里已不存在**，现在用 `irq_domain_alloc_irqs()` + `irq_domain_associate()` |
| `pci_enable_msix()`（单个向量） | 只有 `pci_enable_msix_range()`（`drivers/pci/msi/api.c:pci_enable_msix_range`）；新代码统一走 **`pci_alloc_irq_vectors()`**（`drivers/pci/msi/api.c:pci_alloc_irq_vectors`）。`pci_request_irq()` 仍在（`include/linux/pci.h:pci_request_irq`），但那是旧的 per-vector 接口 |
| `devm_ioremap_resource` 在 `drivers/base/devres.c` | 实现在 **`lib/devres.c:devm_ioremap_resource`**，声明在 `include/linux/device/devres.h:devm_free_pages` |
| probe 失败返回负 errno | `really_probe()` 内部会 **`ret = -ret`**（`drivers/base/dd.c:really_probe`），返回正数 |

## D2.12 动手：在你自己的机器上走一遍

这一篇的东西都能在普通 x86 机器上验证，不需要特殊硬件。

**1. 看看 sysfs 的形状**

```bash
ls -l /sys/bus/pci/devices/ | head
ls -l /sys/bus/pci/devices/0000:00:02.0/
ls -l /sys/bus/pci/drivers/
ls -l /sys/class/net/
```

把 `/sys/bus/pci/drivers/` 下某个驱动目录里的软链和 `/sys/bus/pci/devices/`
下的软链对照着看 —— 同一个设备在两个地方各出现一次，一正一反，这正是
`driver_sysfs_add()` 一次建两条软链的结果。

**2. 确认一个设备的「身份信息」**

```bash
DEV=/sys/bus/pci/devices/0000:00:02.0
cat $DEV/uevent
cat $DEV/modalias
cat $DEV/vendor $DEV/device $DEV/class
```

`uevent` 里的 `MODALIAS=pci:v00008086d000010D3...` 就是 udev 拿去匹配模块的串。

**3. 找一个真的被绑上的驱动，看它的 bind/unbind**

```bash
DRV=$(readlink /sys/bus/pci/devices/0000:00:02.0/driver | xargs basename)
echo $DRV
ls /sys/bus/pci/drivers/$DRV/
cat /sys/bus/pci/drivers/$DRV/unbind
```

先只 `cat` 一下（看格式），**不要真的写进去** —— unbind 会真的把设备从驱动上摘下来，
网卡会断、磁盘会掉。对无风险的设备（比如一个没在用的 USB 设备）可以试试：

```bash
# 先记下当前状态
readlink /sys/bus/pci/devices/0000:00:14.0/driver
# 解绑（注意：设备会立刻失效）
echo 0000:00:14.0 | sudo tee /sys/bus/pci/drivers/<drv>/unbind
# 重新绑回去
echo 0000:00:14.0 | sudo tee /sys/bus/pci/drivers/<drv>/bind
```

**4. 用 `driver_override` 强制换驱动**

```bash
DEV=/sys/bus/pci/devices/0000:00:14.0
echo -n "usb-storage" | sudo tee $DEV/driver_override
cat $DEV/driver_override
# 换回默认
echo -n "" | sudo tee $DEV/driver_override
```

**5. 看 probe 的日志**

```bash
dmesg | grep -iE "probe|bind" | tail -30
# 或者只关心失败
dmesg | grep -iE "probe with driver .* failed"
```

**6. 看中断**

```bash
cat /proc/interrupts | head -5
cat /proc/interrupts | grep -iE "pci|msi|nvme|ahci|eth"
# 某个中断的详情
ls /proc/irq/
cat /proc/irq/$(ls /proc/irq | grep -E '^[0-9]+$' | head -1)/effective_affinity_list
```

**7. 制造一个延迟 probe**

在有 I2C 设备的机器上，`dmesg | grep -i defer` 通常能看到东西。没有的话可以自己造：

```bash
sudo mount -t debugfs none /sys/kernel/debug 2>/dev/null
cat /sys/kernel/debug/devices_deferred
cat /sys/kernel/debug/dynamic_debug/control | head -3
echo 'file drivers/base/dd.c +p' | sudo tee /sys/kernel/debug/dynamic_debug/control
dmesg | grep -i "defer\|probe" | tail -20
```

**8. 拿到「下次遇到 X 先看哪里」的落点**

| 遇到的问题 | 先看哪里 |
| --- | --- |
| 设备认出来了但没人管 | `/sys/bus/pci/devices/<BDF>/modalias` 对比 `driver` 软链 |
| probe 反复失败 | `dmesg` &#124; `grep -i probe`，找 `probe with driver X failed with error N` |
| probe 卡住不动 | `/sys/kernel/debug/devices_deferred` |
| 中断没来 | `/proc/interrupts` 看那一行有没有计数；没有 = 没 request 成功 |
| 中断来了但性能差 | `/proc/interrupts` 的 CPU 分布；不均 = 亲和性没配 |
| 想换驱动 | `driver_override`，不是 `bind` |
| BAR 抢不到 | `lspci -vv` 看 "can't be claimed"，是资源冲突不是驱动 bug |

## D2.13 小结

这一章的核心是六句话：

1. **设备和驱动是两个结构体**，因为它们出现的时机不同、生命周期不同、数量关系是 N:M。
   `bus` 是它们的会合点，`class` 是按功能对设备重新分组，`kobject` 负责把一切
   变成 sysfs 里的目录。
2. **sysfs 就是 kobject 树**。`kobject_add_internal()` → `create_dir()` →
   `sysfs_create_dir_ns()`，目录名是 `kobj->name`，层级是 `kobj->parent`，
   顶层由 `kset` 决定（`/sys/devices`、`/sys/bus`、`/sys/class`）。
3. **匹配是总线自己的事**。`driver_match_device()` 只是转发到 `bus->match`；
   PCI 用 vendor/device 表，设备树用 `of_match_table`，ACPI 用 `acpi_match_table`。
   `driver_override` 能在匹配阶段一票否决。
4. **probe 的路径是**：`device_add()` → `bus_probe_device()` →
   `device_initial_probe()` → `__device_attach()` → `__device_attach_driver()` →
   `driver_probe_device()` → `__driver_probe_device()` → `really_probe()` →
   `call_driver_probe()` → 你的 `probe`。另一条路（驱动后加载）走
   `driver_attach()`，汇到同一个 `driver_probe_device()`。
5. **`-EPROBE_DEFER` 是「稍后再来」**，队列在 `drivers/base/dd.c` 的
   `deferred_probe_work` 上，谁先就绪谁触发重试，超时由
   `deferred_probe_timeout_work` 兜底。排查入口是
   `/sys/kernel/debug/devices_deferred`。
6. **devres 替你收尾**。`devm_` 版本把资源和释放函数绑在一起，
   `device_unbind_cleanup()` 在解绑时统一回收，不用在每个错误分支里手动释放。

上一章（D1）讲的是驱动模块本身的加载与卸载：`insmod` 一个 `.ko` 到底触发了哪些动作、
符号解析怎么走、`init_module` 和 `module_init` 有什么区别、以及模块怎么被安全地
卸载（`rmmod` 时正在跑的中断怎么办）。

这一章接着往下走一层：模块加载完之后，**内核怎么知道板子上有块设备、
又是怎么把它交给某个驱动的**。先回 [学习路线](../../L1-getting-started/linux源码学习之路.md) 看全貌。

## D2.14 下一章

主线到此结束，但设备模型只是**地基**。下一章起是 GPU 这条最长也最复杂的设备线：

**[G1 GPU 硬件与 PCIe 枚举：BAR、MMIO 与中断](../../L5-gpu-driver/learning-path/G1-GPU硬件与PCIe枚举-BAR-MMIO与中断.md)**

它把这一章的通用框架套到一块真实的卡上：PCIe 枚举怎么找到它、
几个 BAR 各自映射了什么、几百个 IP block 的寄存器怎么切分、
用户态怎么通过 BAR 映射访问显存，以及 GPU 是怎么用 MSI-X 中断把内核喊醒的。
