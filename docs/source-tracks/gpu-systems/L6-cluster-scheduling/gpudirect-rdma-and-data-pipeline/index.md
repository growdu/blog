---
description: "训练里数据怎么喂进 GPU：主机到设备、设备到网卡、存储到显存三条路各自卡在哪；GPUDirect RDMA 与 GPUDirect Storage 绕过了什么、什么时候反而更慢；DataLoader 与 checkpoint 怎么配才不拖住训练。"
---

# 数据怎么喂进 GPU：主机、网卡、存储三条路的瓶颈

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。这篇是「算力与系统」合集 L6 系列的进阶文：讲数据进显存的三条路 —— 主机内存到设备（多进程 DataLoader 的内存与 CPU 争抢、prefetch 深度、`pin_memory` 何时失效、小文件放大）、设备到网卡（GPUDirect RDMA 绕过了什么、NCCL 何时走 GDR、IB 与 RoCE 的差异、小消息为何被延迟主导）、存储到显存（GPUDirect Storage 与 cuFile、page cache 的双刃剑、分布式存储的带宽账、checkpoint 的同步/分片/异步各自卡在哪），最后给一张症状→查法→改法的错配表。机制与配置项取自 CUDA GPUDirect RDMA、NCCL 环境变量、GPUDirect Storage、PyTorch DataLoader 与 Distributed Checkpoint 的官方文档；**本文没有在目标硬件上实测**，带宽是标称值或按公式推导，核对时间 2026-12-07。 | 2026-12-07 |

> **GPU 在等哪一段数据？** 主机拷贝看第二节，跨机传输看第三节，存储读取看第四节。
>
> 延伸阅读　[拷贝能和计算重叠吗？](../../L1-cpu-to-gpu/host-device-transfer-overlap/index.md) · [训练卡住先查什么？](../gpu-cluster-operations-runbook/index.md)

L1 那篇把单机这一段讲透了：pinned 内存、pageable 内存为什么让 `cudaMemcpyAsync` 悄悄变同步、双缓冲与流、DataLoader 的三个旋钮、统一内存的取舍。它的结尾写着「多卡之间的搬运、RDMA / GPUDirect、显存不够时的 offload 属于 L6」，这一篇接的就是这三件事。

主机到设备这一段只做衔接，重点放在另外两条路上。两条路共用一个名字 —— GPUDirect，思路也一样：把 CPU 内存从数据路径上拿掉，控制面留给 CPU。

---

## 一、先把三条路的账算清楚

```mermaid
flowchart TD
    Q{"数据来自本机存储吗"} -->|是| A["测读取和解码耗时"]
    Q -->|否| B["检查远端数据来源"]
    A --> C["对比缓存命中前后的吞吐"]
    B --> D["分开测网络传输和主机中转"]
    style Q fill:#164465,color:#fff,stroke:#164465
    style C fill:#d4f5ee,color:#10463e,stroke:#349889
    style D fill:#e0edff,color:#16365d,stroke:#608ac4
```

### 1.1 三条路的带宽不在一个量级

| 通路 | 典型带宽 | 口径 | 出处 |
| --- | --- | --- | --- |
| PCIe 4.0 x16 | 约 32 GB/s | 单向 | 规格换算 |
| PCIe 5.0 x16 | 约 64 GB/s | 单向 | 规格换算 |
| NVLink 4.0（H100 SXM） | 900 GB/s | 双向聚合 | NVIDIA 规格表 |
| InfiniBand NDR（400 Gb/s） | 约 50 GB/s | 单端口线速，单向 | ConnectX-7 规格表 + 换算 |
| 本地 NVMe（PCIe 4.0 x4） | 约 7.9 GB/s | 单向，链路理论上限 | 按 16 GT/s × 4 换算，未实测 |
| 本地 NVMe（PCIe 5.0 x4） | 约 15.8 GB/s | 单向，链路理论上限 | 按 32 GT/s × 4 换算，未实测 |
| 分布式存储 | 客户端网卡数 × 单口带宽 | 单向 | 结构，不给典型值 |

读这张表有两个坑。NVLink 的数是双向聚合，PCIe 与 IB 的数是单向 —— 拿 900 GB/s 去比 50 GB/s 会得出一个夸大的倍数，对齐口径后是 450 比 50。

400 Gb/s 是线速，扣掉协议开销后有效载荷更低；本地 NVMe 那两行是链路理论上限，真实盘达不到。所有达成率以自己环境的实测为准。

带宽之外还有延迟。RDMA 小消息的端到端延迟在微秒量级 —— 第三方来源给的是 1–1.5 µs，NVIDIA 规格页只写「亚微秒」，具体数值我没有核到官方口径，已列入未核实项。

### 1.2 一个训练 step 要搬多少数据

三条路的负载都能算出来，公式都很短：

```
输入侧 = 每卡 batch 样本数 × 单样本字节数
通信侧 = 2 × (N−1)/N × 每次 AllReduce 的数据量
输出侧 = checkpoint 字节数 ÷ 两次 checkpoint 之间的 step 数
```

通信侧那条在起步文里算过，这里不重复。输入侧与输出侧各举一个例子（都按公式推导）：

**图像**：224×224×3 的 uint8 约 147 KB 一张，batch 256 就是约 37.6 MB 一个 step。若 step 时间 50 ms，每卡需要 0.75 GB/s，一台 8 卡机器合计 6 GB/s。

**文本**：4096 个 token、每个 2 字节，约 8 KB 一个样本，batch 8 只有 64 KB。这个数小到几乎不占带宽 —— 预训练的输入侧瓶颈常常不在存储，而在样本组装与 tokenize 的 CPU 开销。

**checkpoint**：7B 模型，BF16 权重 14 GB、FP32 主权重 28 GB、FP32 Adam 的 m/v 56 GB，合计约 98 GB；分到 8 卡，每卡约 12 GB。

### 1.3 「算力没满」多数时候是喂不饱

一个 step 的时间可以拆成五段：等数据、H2D、计算、通信、checkpoint 落盘。MFU 的定义与算法在深挖文 §5.1。

GPU 利用率掉下来有两种形状，能直接指向不同的段：

- **锯齿**：每个 step 末尾掉一下，指向 DataLoader 或存储；
- **长平台**：每 N 个 step 出现一次，指向 checkpoint。

判据是 `step_time` 的 P99 与均值之比：锯齿让 P99 抬起来一点，checkpoint 让 P99 抬起来一大截。

---

## 二、主机到设备：只补 L1 没讲的部分

pinned 内存、`cudaMemcpyAsync` 的同步条件、双缓冲与流、三个旋钮都在 [L1 进阶文](../../L1-cpu-to-gpu/host-device-transfer-overlap/index.md) 里，本文不重复。这一章只补它没展开的四件事。

### 2.1 多进程 DataLoader 的内存与 CPU 争抢

PyTorch 文档写明 DataLoader 的 worker 是子进程，`prefetch_factor` 的含义是「每个 worker 提前备好的 batch 数」，默认 2；`num_workers=0` 时默认值是 `None`。

于是常驻的 batch 数约等于 `num_workers × prefetch_factor`。8 个 worker、prefetch 2、每 batch 200 MB，光预取就要约 3.2 GB 主机内存（按公式推导）。

子进程各自持有一份 Dataset 对象。把文件名列表、标注表这类大对象放进 `Dataset.__init__`，32 个 worker 就是 32 份拷贝 —— 这是宿主机内存 OOM 最常见的来源。

`persistent_workers=True` 让 worker 跨 epoch 存活；`in_order`（默认 True）关掉后 batch 不保证按 FIFO 返回，文档提示这会损害可复现性。

CPU 争抢的判据：worker 抢的是核与内存带宽。worker 数超过可用核数时 H2D 反而变慢 —— 看 `top -H` 里有没有一堆满核的 worker，再看 nsys 里 H2D 的耗时。

### 2.2 prefetch 深度怎么定

队列的作用是盖住「一个 batch 的加载时间」相对于 step 时间的抖动。深度不够，GPU 会等；深度过大，只是多占内存。一个够用的经验式（按公式推导）：

```
深度 ≥ ceil(单 batch 加载时间 ÷ step 时间) + 1
```

关键在于：加深 prefetch 只增加常驻内存与滞后，**不增加存储带宽，也不增加 CPU 产能**。worker 已经吃满 CPU 时，把 prefetch 从 2 调到 8 只会让队列更长。顺序是：先测单个 batch 的加载时间，再定深度，最后才动 worker 数。

### 2.3 `pin_memory` 与 `non_blocking` 什么时候失效

L1 已经列了三种错配：没开 `pin_memory` 就用 `non_blocking`、异步拷贝没完成就释放 pinned 缓冲、只调 `num_workers` 不看 CPU。这篇补三条：

**自定义类型不会被 pin。** 文档写明默认的 pin 逻辑只认 Tensor 以及 Tensor 的 map / iterable；自定义类型要自己实现 `pin_memory()` 方法。

**多卡多进程下 pinned 总量要按节点算。** 每个 rank 各自 pin 一份，8 卡节点上就是 8 倍。pinned 是稀缺资源（见 L1 §3.2），节点总内存要先扣掉这一块再分给 worker。

**`non_blocking=True` 不等于重叠。** 它只是不阻塞 CPU 线程，拷贝仍然排在 stream 上；计算要靠 event 与 stream 排好才真的重叠（L1 §四）。

### 2.4 小文件与随机读的放大

顺序读 1 MB 与随机读 4 KB 是两种负载：前者吃带宽，后者吃 IOPS 与每次的往返延迟。

放大系数 = 实际从存储读出的字节 ÷ 你需要的字节。文件系统块、page cache 的页粒度、预读都会让它大于 1。放到分布式存储上更贵 —— 每次 `open` / `stat` 都是一次元数据往返。

改法很朴素：把大量小文件打包成大文件（tar 分片、LMDB、webdataset 之类），让读变成顺序大块。这一步通常比换 IO 栈更划算（工程判断，不是实测对比）。

L1 推给 L6 的第三件事也在这条路上：显存不够时的 offload。ZeRO-Offload / FSDP 把优化器状态放在主机内存，每步都要 D2H / H2D 搬一遍，量级等于被 offload 的状态大小。

它换的是显存，代价是 PCIe 带宽与主机内存，显存账见 [训练并行与显存优化](../../L4-training-parallel/training-parallelism-and-memory/index.md)。

---

## 三、设备到网卡：GPUDirect RDMA

### 3.1 GDR 绕过了什么，前提是什么

没有 GDR 时，一次跨节点发送要经过：显存 → 主机内存（bounce buffer）→ 网卡，接收侧反过来。数据在 PCIe 上走两趟，还要占主机内存带宽。

GDR 让网卡直接读写显存。CUDA 的 GPUDirect RDMA 文档把它描述成第三方 PCIe 设备用 PCIe 的标准能力直接访问 GPU 显存；NVIDIA 的 GPUDirect 产品页写的是消除系统 CPU 与经由系统内存的缓冲拷贝。

前提有三条，都出自 CUDA GPUDirect RDMA 文档：

1. GPU 与对端设备必须共享同一个上游 PCIe root complex；
2. 路径分三档 —— 只经过 PCIe switch 最好；经过单个 CPU/IOH 可以工作但更差，文档指出某些处理器架构上 P2P 读带宽被严重限制；跨 QPI/HT 可能极慢甚至不可靠；
3. IOMMU 必须关闭或配置成 1:1 passthrough，因为 GDR 依赖所有 PCIe 设备看到同一套物理地址。

注册路径有两条。GPU Operator 文档的对照表里，DMA-BUF 需要 open kernel module、CUDA 11.7+、Turing 及以后的 GPU、Linux 5.12+，网络驱动可选；旧的 `nvidia-peermem` 不挑驱动与内核，但必须 MLNX_OFED 或 DOCA-OFED。NCCL 默认支持 DMA-BUF。

NVIDIA 的网络文档提醒了一件容易漏的事：peer memory 模块没加载时不会报错，GDR 会静默失败，表现只是延迟很高。验证方式是 `lsmod | grep peermem`。

### 3.2 NCCL 什么时候走 GDR

走不走 GDR 由两个环境变量决定（NCCL 环境变量文档）：

| 变量 | 作用 | 默认 |
| --- | --- | --- |
| `NCCL_NET_GDR_LEVEL` | GPU 与网卡之间允许的最大拓扑距离，超过就不用 GDR；取值 LOC / PIX / PXB / PHB / SYS | 不设时 NCCL 按架构与环境自行选择 |
| `NCCL_NET_GDR_READ` | 只管发送方向：网卡直接从显存读 | 2.4.2 之前全平台 0；之后 NVLink 平台 1，其余 0 |

官方文档明确写：整数取值不推荐，因为路径类型的编号会变，要用字符串标识符。

官方文档在 `NCCL_NET_GDR_READ` 下面还有一条注记：在 PCIe 这类平台上，发送时直接从显存读「已知比从 CPU 内存读略慢」。这是「GDR 反而更慢」最硬的一条官方依据。

所以 GDR 的收益主要来自省掉一次主机内存往返，不是无条件地提高带宽。确认实际走没走，看 NCCL 日志的传输类型（深挖文 §1.4）。

### 3.3 IB 与 RoCE 的差异落在哪几个变量上

InfiniBand 的链路层自带无损（基于信用的流控）并由子网管理器统一管理；RoCE v2 跑在 UDP/IP 上，无损要靠 PFC 加 ECN/DCQCN 在交换机与网卡上自己搭起来。这是网络侧的事，落到 NCCL 上是这几个变量：

| 变量 | 含义 | 官方默认 |
| --- | --- | --- |
| `NCCL_IB_HCA` | 选哪些 verbs 设备，`:` 后面是端口号 | 不限 |
| `NCCL_IB_GID_INDEX` | RoCE 模式下的 GID 索引 | -1（未设） |
| `NCCL_IB_TC` / `NCCL_IB_SL` | traffic class / service level | 0 / 0 |
| `NCCL_IB_TIMEOUT` | 超时 = 4.096 µs × 2^值 | 2.23 起为 20 |
| `NCCL_IB_RETRY_CNT` | 重试次数 | 7 |

`NCCL_IB_HCA` 的匹配规则有个坑，官方文档写得很直白：不加 `=` 时按前缀匹配，`mlx5_1` 会连带选中 `mlx5_10` 到 `mlx5_19`；`^` 开头表示排除列表。

RoCE 上还有一件事：2.21 起 NCCL 可以在 `NCCL_IB_GID_INDEX` 不设时自动选 GID，相关的变量是 `NCCL_IB_ADDR_FAMILY`、`NCCL_IB_ADDR_RANGE`、`NCCL_IB_ROCE_VERSION_NUM`。

这些值必须和你的交换机 QoS、DSCP 映射对齐，抄别人的配置文件大概率是错的。

### 3.4 小消息为什么被延迟主导

一次传输的时间可以粗略拆成两项：

```
时间 ≈ 延迟 + 字节数 ÷ 带宽
```

两项相等的那个尺寸，就是延迟主导与带宽主导的分界：分界尺寸 ≈ 延迟 × 带宽。按 2 µs 与 50 GB/s 算，分界约 100 KB（按公式推导，延迟取的是第三方量级值）。

分界以下，省一次主机内存往返比多几个 GB/s 更值钱 —— 这正是 GDR 的收益来源。分界以上，省带宽更值钱，走不走 GDR 差别不大。这也解释了 NCCL 为什么小消息偏好步数少的算法、大消息偏好带宽利用率高的算法，Ring 与 Tree 的账在深挖文 §1.2 算过。

---

## 四、存储到显存：GPUDirect Storage 与 checkpoint

### 4.1 GDS 与 cuFile 绕过了什么

没有 GDS 时，存储到显存要过三道：存储设备 DMA 写进内核 page cache → CPU 把数据从内核拷到用户缓冲 → H2D 拷贝。数据在 PCIe 上走两趟，中间还有一次 CPU 拷贝。

GDS 让存储设备（或 NVMe-oF 的网卡）直接 DMA 到显存。NVIDIA 的 GDS 文档的说法是避免经由 CPU 内存的 bounce buffer，对应更高的带宽、更低的延迟与更低的 CPU 负载。

编程接口是 cuFile，官方 API 参考里的核心函数是 `cuFileDriverOpen()`（打开驱动会话并读 `/etc/cufile.json`）、`cuFileHandleRegister()`（把 OS 的 fd 注册成句柄）、`cuFileBufRegister()`（预先注册显存缓冲）。

读写用 `cuFileRead()` / `cuFileWrite()`，另有 Async 与 Batch 版本。

官方文档有一条硬要求：文件必须以 `O_DIRECT` 打开，否则内容会被缓冲在系统内存里，与直接传输不兼容。CUDA 12.2 之后 `cuFileHandleRegister` 也接受非 `O_DIRECT` 的 fd，那种情况会走兼容模式。

兼容模式是 GDS 最容易被忽略的地方。nvidia-fs 没加载、文件系统不支持、PCIe 拓扑不允许 P2P、IOMMU 开着、请求没对齐，cuFile 都会退回「pread / pwrite 到主机内存 + `cudaMemcpy`」—— 结果是对的，但没有 GDS 的收益。

`/etc/cufile.json` 里的 `allow_compat_mode` 默认 false，官方配置表说置 false 才是切到 GDS 路径。GDS 偏好 4 KiB 对齐的文件偏移、长度与显存指针，不对齐的请求会走内部的 bounce buffer。

### 4.2 page cache 的双刃剑

page cache 是 GDS 绕开的东西，也是它绕开的代价。

不走 GDS 时，第二次读同一份数据直接从主机内存拿，几乎不碰存储。走 GDS 时，`O_DIRECT` 意味着每次读都要打到存储上，缓存命中没了。

所以 GDS 的适用面是一次性的、大块的、顺序的读：预训练语料的第一遍扫描、checkpoint 的恢复。「反复读同一批小数据」与「数据量小于主机内存」这两种情况，开 GDS 很可能变慢。

NVIDIA 的 GDS 设计指南里有一句值得记住：IO 要成为瓶颈，它必须在关键路径上。先量 dataloader 的等待占 step 时间多少，再决定要不要动 IO 栈。

### 4.3 顺序读、随机读与分布式存储的带宽账

单块本地 NVMe 的上限由 PCIe 通道数决定：Gen4 x4 约 7.9 GB/s、Gen5 x4 约 15.8 GB/s（链路理论值，未实测）。§1.2 的图像例子要 6 GB/s，一块 Gen4 x4 盘已经不够。

分布式存储的账要分两层。数据面受「客户端网卡数 × 单口带宽」限制；元数据面（open / stat / 目录遍历）是另一条路，GDS 不解决元数据问题。

### 4.4 checkpoint 的三种写法各自卡在哪

| 写法 | 怎么做 | 卡在哪 |
| --- | --- | --- |
| 同步 | `torch.save` 整个 state_dict，通常 rank 0 写 | 训练停等；单点带宽与序列化 |
| 分片 | `torch.distributed.checkpoint.save`，每个 rank 只写自己的 shard | 文件数多、元数据压力；训练停等仍在 |
| 异步 | `torch.distributed.checkpoint.async_save`（PyTorch 2.4+） | 主机内存与 staging 的 D2H |

官方文档对异步的描述是：先把 state_dict 拷到暂存存储（默认 CPU 内存），再在独立线程里写，返回 Future（较新版本返回含 staging 与 upload 两个 future 的对象）。

两条官方提醒：异步 checkpoint 会让 CPU 内存涨大约「每 rank 的 checkpoint 大小 × rank 数」，而 pinned 内存相对 pageable 更稀缺；一次只保留一个未完成的异步请求。

三种写法共同的坑：写完要验证能读回来。分片 checkpoint 支持加载时重新分片，换卡数也能读，这是它相对 `torch.save` 的一个实在好处。

---

## 五、常见错配

### 5.1 症状 → 怎么查 → 怎么改

| 症状 | 先查什么 | 判定依据 | 改法 |
| --- | --- | --- | --- |
| GPU 利用率锯齿状掉到 0 | nsys / torch profiler 的 dataloader 等待；`top -H` | 每个 step 末尾有一段 GPU 空转 | 调 `num_workers` / `prefetch_factor`；随机小读改顺序大读 |
| 每 N 个 step 一次长平台 | `step_time` 的 P99 与均值 | 平台长度约等于 checkpoint 写入时间 | 改分片 + 异步写；错开各 rank 的写盘时刻 |
| 跨节点通信远慢于标称 | NCCL 日志的传输类型与网卡 | 出现 `NET/Socket`，或只用了一张网卡 | 见深挖文 §1.4 / §1.5 |
| 存储读带宽上不去、CPU 却很闲 | `gdscheck -p`；`gds_stats` 的 posix 计数 | posix 计数非 0 | 关 IOMMU / ACS；查 `O_DIRECT` 与 4 KiB 对齐 |
| 开了 GDR 之后跨节点反而变慢 | `NCCL_DEBUG=INFO` 确认是否真走了 GDR | 关掉发送方向后变快 | PCIe 平台上按官方注记关掉 `NCCL_NET_GDR_READ` |
| 小消息通信延迟高 | 消息尺寸分布；算法选择 | 尺寸落在延迟 × 带宽以下 | 减少通信次数；用步数少的算法 |

### 5.2 什么时候该开 GDR / GDS

| 场景 | 该不该开 | 依据 |
| --- | --- | --- |
| 跨节点大消息，GPU 与网卡在同一 PCIe switch 下 | 开 GDR | 省一次主机内存往返（CUDA GPUDirect RDMA 文档） |
| PCIe 平台上的发送方向 | 谨慎 | NCCL 文档注记：可能比从 CPU 内存读略慢 |
| GPU 与网卡不在同一 root complex | 开不了 | CUDA GPUDirect RDMA 文档的硬前提 |
| 一次性大块顺序读，存储到显存是关键路径 | 开 GDS | GDS 文档 + `O_DIRECT` 机制 |
| 反复读同一批小数据、数据能放进主机内存 | 别开 | page cache 更快 |
| 海量小文件、元数据密集 | 先解决打包 | GDS 不解决元数据 |
| checkpoint 写入 | 先看分片与异步 | 写路径的瓶颈常在 CPU 内存与元数据 |

### 5.3 能照着跑的校验清单

下面是检查用的命令，不是某个具体环境的输出：

```bash
$ lspci -tv | grep -E "NVIDIA|Mellanox"       # GPU 与网卡是否在同一 root complex
$ lsmod | grep -E "nvidia_peermem|nvidia_fs"  # 两个内核模块在不在
$ gdscheck -p                                 # GDS 平台检查：nvfs / compat / IOMMU / ACS
$ gds_stats -p <pid> -l 3                     # 应用侧 nvfs / posix / unalign 计数
$ cat /proc/driver/nvidia-fs/stats            # 内核侧 GDS 计数与 POSIX 回退
```

判读要点：`gdscheck -p` 的结尾行是 `Platform verification succeeded`；`gds_stats` 里 `posix=0` 才说明全部走了加速路径。

---

## 六、自测

1. NVLink 的 900 GB/s 与 InfiniBand NDR 的 50 GB/s 为什么不能直接相除？各自是什么口径？
2. 一个 step 的时间可以拆成哪五段？GPU 利用率「锯齿」与「长平台」分别指向哪一段？
3. `prefetch_factor` 的默认值是多少？为什么把 prefetch 从 2 调到 8 在 worker 已经吃满 CPU 时没有用？
4. `pin_memory=True` 对自定义类型为什么可能不生效？
5. GPUDirect RDMA 的三条前提是什么？哪一条与 IOMMU 有关？
6. `NCCL_NET_GDR_READ` 只影响哪个方向？官方文档对它有什么负面注记？
7. GDS 为什么要求 `O_DIRECT`？什么情况下开 GDS 反而更慢？
8. 异步 checkpoint 的两个官方提醒是什么？为什么它会让主机内存涨起来？

---

## 七、边界与未核实项

- **本文没有在目标硬件上实测。** 带宽表里 PCIe / NVLink / IB 是官方规格或链路换算，NVMe 两行是按 PCIe 通道数换算的理论上限。
- **RDMA 小消息延迟的具体数值没有核到官方口径。** 第三方来源给的是 1–1.5 µs，§3.4 用它推分界尺寸时已标明是假设值。
- **GDS 的加速倍数本文没有给。** 官方文档强调 IO 必须在关键路径上才有收益；网上流传的倍数多来自厂商博客，未核。
- **显存注册成本（`cuFileBufRegister` 与 RDMA 的 BAR1 pinning）的量级未核**，本文只写「不是免费的」。
- **NCCL 环境变量的默认值随版本变化**（例如 `NCCL_IB_TIMEOUT` 在 2.23 起为 20）。以你所用版本的官方环境变量页为准。
- **RoCE 的无损配置（PFC / ECN / DCQCN）本文只提了它存在**，具体阈值与交换机配置不在本文范围。
- **本文没有覆盖**：Slurm 与 K8s 的存储选型、并行文件系统（Lustre / GPFS / Ceph）各自的 GDS 集成细节、NVMe-oF 的部署、checkpoint 的格式细节。

---

## 八、参考资料

| 事实 | 出处 |
| --- | --- |
| GPUDirect RDMA 让第三方 PCIe 设备直接访问显存；两设备必须共享同一上游 PCIe root complex；三条路径档位；IOMMU 必须关闭或 1:1 passthrough | [CUDA — GPUDirect RDMA](https://docs.nvidia.com/cuda/gpudirect-rdma/index.html)、[NVIDIA GPUDirect 产品页](https://www.nvidia.com/page/pg_58166.html) |
| DMA-BUF 与旧 `nvidia-peermem` 的前置条件；NCCL 默认支持 DMA-BUF；peer memory 模块未加载时 GDR 静默失败 | [GPU Operator — GPUDirect RDMA and Storage](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/gpu-operator-rdma.html)、[NVIDIA Networking — GDR System Requirements](https://networking-docs.nvidia.com/gpudirectrdma/system-requirements-and-recommendations) |
| `NCCL_NET_GDR_LEVEL`（LOC / PIX / PXB / PHB / SYS，整数不推荐）、`NCCL_NET_GDR_READ`（默认值与「PCIe 平台上略慢」的注记）、`NCCL_P2P_LEVEL`、`NCCL_IB_HCA`（`=` 精确匹配）、`NCCL_IB_GID_INDEX` / `NCCL_IB_TC` / `NCCL_IB_SL` / `NCCL_IB_TIMEOUT` / `NCCL_IB_RETRY_CNT` / `NCCL_IB_ADDR_FAMILY` | [NCCL 用户指南 — 环境变量](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/env.html) |
| GDS 避免经由 CPU 内存的 bounce buffer；文件必须以 `O_DIRECT` 打开；cuFile API 与兼容模式的触发条件；4 KiB 对齐；IO 要成为瓶颈必须在关键路径上 | [GDS Overview](https://docs.nvidia.com/gpudirect-storage/overview-guide/index.html)、[GDS cuFile API Reference](https://docs.nvidia.com/cuda/archive/11.8.0/cufile-api/index.html)、[GDS Design Guide](https://docs.nvidia.com/gpudirect-storage/design-guide/index.html) |
| `/etc/cufile.json` 的 `allow_compat_mode`（默认 false）；ACS 与 IOMMU 会把 P2P 流量推回 root complex | [GDS Parameters](https://docs.nvidia.com/cuda/archive/11.4.0/gds/configuration-guide/topics/gds-parameters.html)、[GDS Best Practices](https://docs.nvidia.com/cuda/archive/11.4.0/gds/best-practices-guide/index.html) |
| `gdscheck -p` 与 `Platform verification succeeded`；`gds_stats` 与 `/proc/driver/nvidia-fs/stats` 的 nvfs / posix 计数 | [GDS Troubleshooting Guide](https://docs.nvidia.com/gpudirect-storage/troubleshooting-guide/index.html) |
| ConnectX-7 的 400 Gb/s 总带宽与 NDR 速率 | [NVIDIA ConnectX-7 400G 数据表](https://resources.nvidia.com/en-us-accelerated-networking-resource-library/connectx-7-datasheet) |
| DataLoader 的 `num_workers`、`prefetch_factor`（默认 2）、`pin_memory`（只认 Tensor 与其 map / iterable）、`persistent_workers`、`in_order` | [PyTorch — torch.utils.data](https://pytorch.org/docs/stable/data.html) |
| Distributed Checkpoint 的 `save` / `async_save`：先暂存到 CPU 内存再在独立线程写、返回 Future、内存涨约每 rank 大小 × rank 数、一次只保留一个未完成请求、加载时重新分片 | [PyTorch — torch.distributed.checkpoint](https://docs.pytorch.org/docs/stable/distributed.checkpoint.html)、[异步保存 recipe](https://docs.pytorch.org/tutorials/recipes/distributed_async_checkpoint_recipe.html) |
| pinned 内存、pageable 与 `cudaMemcpyAsync` 的同步条件、双缓冲与流 | [主机与设备之间的数据搬运](../../L1-cpu-to-gpu/host-device-transfer-overlap/index.md) |
| AllReduce 的通信量公式、NCCL 的五种集合通信 | [集群通信与算力调度](../cluster-communication-and-scheduling/index.md) |
| NCCL 日志的传输类型判读、Ring / Tree 的选择、MFU 的定义 | [GPU 集群的落地手册](../gpu-cluster-operations-runbook/index.md) |
| 显存账与 ZeRO / FSDP 的分片方式 | [训练并行与显存优化](../../L4-training-parallel/training-parallelism-and-memory/index.md) |
