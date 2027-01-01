---
description: "DPDK 程序启动时到底发生了什么：rte_eal_init 里的十五步各自在干什么、参数怎么被 rte_argparse 解析、IOVA 模式怎么定、网卡怎么被枚举和探测、以及 lcore 线程怎么拉起来。本文按 27.03 源码逐步走完这条链路，并标出三处已经被上游删掉的老 API。"
---

# EAL 启动全流程

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：`rte_eal_init` 的完整时序、`rte_argparse` 参数体系、IOVA 模式的自动探测、PCI 设备枚举到 PMD 探测的链路、lcore 线程模型，以及三处已被上游移除的老 API。 | 2026-12-02 |

> 上一章讲内存从哪来。这一章讲**从进程入口到第一个包到达**之间的那一段：
> 命令行怎么变成运行时配置、网卡怎么被找到、线程怎么被拉起来。
>
> 读完之后你应该能回答：
> 1. `rte_eal_init()` 返回之后，系统里多了些什么？
> 2. `-c` 和 `-l` 的区别是什么？为什么 `-c` 被标了废弃？
> 3. 网卡从 PCI 总线到能收发包，中间隔着几个探测步骤？
> 4. **`rte_eal_launch()` 去哪了？**

本文所有行号基于 `/Users/growduduan/cwork/dpdk`（`27.03.0-rc0`）。

## 3.1 一次启动的完整时序

`rte_eal_init()` 在 `lib/eal/linux/eal.c:rte_eal_init`（freebsd / windows 各有一份自己的）。
它按下面的顺序做完所有准备工作，然后返回：

```mermaid
flowchart TD
    A["rte_eal_init(argc, argv)<br/>lib/eal/linux/eal.c"] --> B["1. eal_collate_args<br/>合并参数"]
    B --> C["2. eal_parse_log_options<br/>日志级别"]
    C --> D["3. rte_eal_cpu_init<br/>CPU 拓扑"]
    D --> E["4. eal_parse_args<br/>解析全部参数"]
    E --> F["5. eal_plugins_init<br/>加载 .so 插件"]
    F --> G["6. rte_config_init"]
    G --> H["7. rte_eal_intr_init<br/>中断"]
    H --> I["8. rte_bus_scan<br/>扫总线"]
    I --> J["9. IOVA 模式决策"]
    J --> K["10. eal_hugepage_info_init<br/>登记巨页"]
    K --> L["11. rte_eal_memzone_init"]
    L --> M["12. rte_eal_memory_init<br/>映射物理内存"]
    M --> N["13. rte_eal_malloc_heap_init"]
    N --> O["14. rte_eal_tailqs_init"]
    O --> P["15. rte_bus_probe<br/>探测设备"]
```

**注意第 9 步和第 15 步的顺序**：IOVA 模式在**设备探测之前**就要定下来，
因为后面网卡 DMA 用虚拟地址还是物理地址，取决于这个决定。**这个选择一旦做出就不能改** ——
改它意味着重新映射所有内存。

### 3.1.1 八个总线

第 8 步 `rte_bus_scan()`（`lib/eal/common/eal_common_bus.c:rte_bus_scan`）扫的是**总线**，
不是网卡。总线是一层抽象，DPDK 里常见的几条：

| 总线 | 扫什么 | 目录 |
| --- | --- | --- |
| `pci` | PCI 设备（绝大多数网卡） | `drivers/bus/pci/` |
| `vmbus` | 虚拟机总线（Hyper-V） | `drivers/bus/vmbus/` |
| `cdev` | 字符设备（VFIO mediated device） | `drivers/bus/cdev/` |
| `platform` | 设备树匹配的设备（如 DPAA2） | `drivers/bus/platform/` |

## 3.2 参数：`-c` 已经不是推荐写法了

27.03 的参数体系是一张**宏驱动的表**：`lib/eal/common/eal_option_list.h`，
一共 50 个条目，分四种宏：

```c
LIST_ARG("--allow", "-a", "Add device to allow-list, ...", allow)
STR_ARG("--coremask", "-c", "[Deprecated] Hexadecimal bitmask of cores to use", coremask)
BOOL_ARG("--no-pci", NULL, "Disable all PCI devices", no_pci)
OPT_STR_ARG("--huge-unlink", NULL, "Unlink hugetlbfs files on exit (existing|always|never)", huge_unlink)
```

解析发生在 `eal_parse_args()`（`lib/eal/common/eal_common_options.c:eal_parse_args`），
底层是 `rte_argparse`（`lib/eal/common/cmdline.c`）。

### 3.2.1 三处已经被删掉的老参数

| 老写法 | 现状 | 锚点 |
| --- | --- | --- |
| `-f config.ini` | **已移除**。运行时配置文件没了，参数只能走命令行 | 选项表里搜不到 `--file` |
| `rte_eal_args_parse()` | **已移除**。解析已经内建进 `rte_eal_init` | 全库搜不到这个符号 |
| `rte_eal_get_hugepage_size()` | **从来不存在**。替代是 `rte_eal_has_hugepages()`（`lib/eal/common/eal_common_config.c:rte_eal_has_hugepages`）和 memzone 上的 `hugepage_sz` 字段 | — |

> **`-f` 被移除这件事影响面很大**：老文章里的
> `app/testpmd -f /etc/dpdk/app/testpmd.ini` 在当前这棵树上会直接报
> 「unrecognized option」。要传配置，用 `--file-prefix`（共享内存文件名）
> 和 `--proc-type`（主/副进程），这两个还在（`lib/eal/common/eal_option_list.h:proc_type`、`lib/eal/common/eal_option_list.h:file_prefix`）。

### 3.2.2 `-c` 与 `-l`

```c
STR_ARG("--coremask", "-c", "[Deprecated] Hexadecimal bitmask of cores to use", coremask)
STR_ARG("--lcores", "-l", "List of CPU cores to use", lcores)
```

`-c` 是**位掩码**（`0xf` 表示 0–3 号核），`-l` 是**列表**（`0-3,8`）。
前者被标了 `[Deprecated]`，因为位掩码表达不了非连续集合，而 NUMA 机器上
「哪些核归 socket 0」往往就是不连续的。

```bash
# 老写法
./l3fwd -c 0xff -n 4

# 新写法
./l3fwd -l 0-3 -n 4
```

### 3.2.3 一个必须懂的参数：`--iova-mode`

```c
STR_ARG("--iova-mode", NULL, "IOVA mapping mode, physical (pa)/virtual (va)", iova_mode)
```

不指定时是 `DC`（由总线自动决定）。自动探测的代码在 `lib/eal/linux/eal.c:rte_eal_init`：

```c
/* Always call rte_bus_get_iommu_class() to trigger DMA mask detection and validation */
enum rte_iova_mode bus_iova_mode = rte_bus_get_iommu_class();     /* :696 */
if (internal_conf->iova_mode == RTE_IOVA_DC) {                    /* :699 */
        ...
        if (iova_mode == RTE_IOVA_DC) {
                /* Buses did not request a specific IOVA mode. */
                if (!RTE_IOVA_IN_MBUF) {
                        iova_mode = RTE_IOVA_VA;                   /* :707 */
                ...
```

| 模式 | 含义 | 什么时候用 |
| --- | --- | --- |
| `va` | 网卡 DMA 用**虚拟地址** | 默认。网卡支持 IOMMU，能直接用进程虚拟地址 |
| `pa` | 网卡 DMA 用**物理地址** | 网卡不支持 IOMMU，或用了 UIO 驱动 |
| `DC` | 由总线决定（默认） | 让 EAL 自动选 |

> **踩坑提示**：在某些虚拟机和容器环境下，IOMMU 不可用但自动探测仍选了 `va`，
> 结果是**网卡收得到包但数据全是乱的**。这时要显式加 `--iova-mode=pa`。

## 3.3 网卡是怎么被找到的

### 3.3.1 两步走：scan 与 probe

```
rte_bus_scan()          lib/eal/common/eal_common_bus.c:60
    ↓  找出总线上有哪些设备，记下 PCI 地址
rte_bus_probe()         lib/eal/common/eal_common_bus.c:161
    ↓  把设备交给匹配的驱动
pci_probe_device()      drivers/bus/pci/pci_common.c:183
    ↓  驱动 probe 回调
rte_eth_dev_create()    lib/ethdev/ethdev_driver.c:311
    ↓
一个可以 rte_eth_rx_burst() 的端口
```

**scan 和 probe 分开**是有意的：scan 只认设备，probe 才让它变成端口。
中间可以插入过滤 —— `-a`（allow-list）和 `-b`（block-list）就是在这一步生效的。

### 3.3.2 probe 里的 NUMA 检查

`pci_probe_device()`（`drivers/bus/pci/pci_common.c:pci_probe_device`）里有一句值得注意：

```c
if (pci_dev->device.numa_node < 0 && rte_socket_count() > 1)
        PCI_LOG(INFO, "Device %s is not NUMA-aware", pci_dev->name);
```

**设备没有 NUMA 亲和性** —— 这在多路机器上是性能陷阱：
网卡挂在哪个节点你不确定，内存该分配在哪也就不确定。

### 3.3.3 IOVA 模式在这里做第二次确认

```c
dev_iova_mode = pci_device_iova_mode(pci_drv, pci_dev);
iova_mode = rte_eal_iova_mode();
if (dev_iova_mode != RTE_IOVA_DC &&
    dev_iova_mode != iova_mode) {
        PCI_LOG(ERR, "  Expecting '%s' IOVA mode but current mode is '%s', not initializing", ...);
```

驱动可以要求特定的 IOVA 模式；和 EAL 选的不一致就**拒绝初始化这个设备**。
这是「设备明明在，但端口列表是空的」的一类原因。

## 3.4 lcore 与线程：线程是怎么拉起来的

### 3.4.1 CPU 拓扑先建好

第 3 步 `rte_eal_cpu_init()`（`lib/eal/common/eal_common_lcore.c:rte_eal_cpu_init`）先把
「哪些逻辑核、哪些物理核、每个核属于哪个 socket」这张表建出来。
后面所有的绑核、per-lcore cache 都是靠这张表。

### 3.4.2 拉起 worker

```c
/* launch per-lcore init on every lcore */
rte_eal_mp_remote_launch(l2fwd_launch_one_lcore, NULL, CALL_MAIN);
RTE_LCORE_FOREACH_WORKER(lcore_id) {
        if (rte_eal_wait_lcore(lcore_id) < 0) {
```

`examples/l2fwd/main.c:main`。这是 27.03 里**唯一正确的启动姿势**。

| API | 位置 | 作用 |
| --- | --- | --- |
| `rte_eal_mp_remote_launch()` | `lib/eal/common/eal_common_launch.c:rte_eal_mp_remote_launch` | 在所有 worker 核上跑同一个函数 |
| `rte_eal_remote_launch()` | `lib/eal/common/eal_common_launch.c:rte_eal_remote_launch` | 只在指定的单个核上跑 |
| `rte_eal_wait_lcore()` | `lib/eal/common/eal_common_launch.c:rte_eal_wait_lcore` | 等某个 worker 跑完 |
| `rte_eal_mp_wait_lcore()` | `lib/eal/common/eal_common_launch.c:rte_eal_mp_wait_lcore` | 等所有 worker 跑完 |
| `RTE_LCORE_FOREACH_WORKER` | `lib/eal/include/rte_lcore.h:RTE_LCORE_FOREACH_WORKER` | 遍历所有 worker 核 |

### 3.4.3 `rte_eal_launch()` 已经不存在了

这是 27.03 里最容易被老文章坑到的一处：

```
$ grep -rn "rte_eal_launch" --include="*.c" --include="*.h" .
（零命中）
```

**每一篇 DPDK 教程里的经典写法**：

```c
/* 18.11 / 21.11 / 22.11 时代 */
rte_eal_launch(lcore_main, NULL);
```

**在 27.03 上编译不过。** 替代品就是上面那个 `rte_eal_mp_remote_launch()`。

> 顺带一提：头文件也换了。老代码 `#include <rte_eal.h>` 拿 launch 相关声明，
> 现在示例里写的是 `#include <rte_launch.h>`（`examples/l2fwd/main.c` 的 `#include <rte_launch.h>`）。

### 3.4.4 `RTE_LCORE_FOREACH_WORKER` 里的「worker」是谁

主 lcore（`--main-lcore` 指定的那个）**不算 worker**。所以
`RTE_LCORE_FOREACH_WORKER` 遍历到的是「除主核之外、且在 `-l` 列表里的核」。

一个典型的多核转发程序长这样：

```
主 lcore ：初始化、配置端口、启动网卡，然后进入调度循环
worker  ：rte_eal_mp_remote_launch 拉起来，每个核独占一批队列
```

**为什么一个核一个队列**：DPDK 的性能模型建立在「每个核有独立队列」上 ——
两个核抢同一个队列，cache 一致性开销立刻吃掉所有收益。

## 3.5 多进程：共享内存与 `--file-prefix`

`eal_hugepage_info_init()` 把巨页布局写进共享内存（02 章讲过），
`--file-prefix` 决定这块共享内存的**文件名**。

| 参数 | 作用 |
| --- | --- |
| `--proc-type=primary\|secondary\|auto` | 声明自己是主进程还是副进程 |
| `--file-prefix=<前缀>` | 共享内存文件名前缀；**跑多个主进程组时必填** |
| `--in-memory` | 不在文件系统上建共享文件（**关闭副进程支持**） |

```bash
# 主进程
./l3fwd -l 0-3 -n 4 --proc-type=primary --file-prefix=app0

# 副进程（同一组，共享网卡和内存）
./l3fwd -l 0-3 -n 4 --proc-type=secondary --file-prefix=app0
```

> **`--file-prefix` 漏了会怎样**：两个进程组用同一个默认前缀，
> 副进程会**连到主进程组的数据结构上**，行为完全不可预期。
> 这是多进程场景里最难查的一类 bug。

## 3.6 启动期的常见报错对照

| 现象 | 多半是什么 |
| --- | --- |
| `No hugepages found` | 没预留巨页 |
| `Cannot allocate memory` | `-m` 要的内存超过可用巨页 |
| 端口列表为空 | 驱动 `.so` 路径 / `-a` 过滤 / IOVA 模式不匹配 |
| `Cannot mmap hugepage file` | hugetlbfs 没挂载或大小不符 |
| `EAL: Unknown device` | 绑错 PCI 地址 |
| `IOMMU support is disabled` | 需要显式 `--iova-mode=pa` |

## 3.7 本章要点回顾

1. **`rte_eal_init` 有十五步**（`lib/eal/linux/eal.c:rte_eal_init`），顺序有意义：
   **IOVA 模式（第 9 步）必须在设备探测（第 15 步）之前**
2. **参数表是宏驱动的**：`lib/eal/common/eal_option_list.h`，50 个条目
3. **三处老 API 已消失**：`-f/--file`、`rte_eal_args_parse()`、`rte_eal_launch()`
4. **`-c` 已废弃**，用 `-l`
5. **设备发现分两步**：`rte_bus_scan` 认设备 → `rte_bus_probe` 让它变成端口
6. **worker 不含主 lcore**：`RTE_LCORE_FOREACH_WORKER`（`rte_lcore.h:RTE_LCORE_FOREACH_WORKER`）

## 3.8 接下来

- **04 章**：mempool 与无锁队列 —— 内存和线程都就位了，怎么在它们之上建对象池，
  以及 26.11 那次 mempool 驱动化重构到底改了什么。
