---
description: "多卡到多机：NCCL 的五种集合通信各传什么、拓扑怎么影响性能；K8s 上的 GPU Operator、Volcano 调度与拓扑感知；以及 GPU 故障、掉卡与成本该怎么管。"
---

# 集群通信与算力调度：多卡、多机、多集群

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。这篇是「算力与系统」合集 L6 系列的起步文：讲清 NCCL 的五种集合通信（AllReduce / ReduceScatter / AllGather / Broadcast / All-to-All）各传什么数据量、为什么 NVLink 域要单独成组；集群拓扑（节点内 NVLink、节点间 IB/RoCE）怎么决定性能；调度层怎么管 GPU —— Kubernetes Device Plugin、GPU Operator、Volcano gang 调度与拓扑感知；最后讲故障（ECC 错误、掉卡、Xid 错误）与成本怎么算。工具与配置项取自 NCCL、Kubernetes、GPU Operator、Volcano 官方文档；**本文没有在多机环境实测**，通信带宽是标称值，核对时间 2026-12-06。 | 2026-12-06 |

> **多卡作业怎么跑起来？** 第一节看卡间通信，第二节看资源分配，第三节看故障处理。
>
> 延伸阅读　[训练卡住先查什么？](../gpu-cluster-operations-runbook/index.md) · [GPU 在等哪一段数据？](../gpudirect-rdma-and-data-pipeline/index.md)

前面五个阶段都在**单机的框里**：一个 kernel、一个模型、一张或几张卡。
最后这个阶段把框打开 —— **多台机器、几千张卡、一个 K8s 集群**。

这一阶段的现实是这样的：**你要的东西没了。**
卡还在那儿，但跑不动了；机器还在那儿，但调度不上去；
服务还在跑，但有一张卡报了 ECC 错误，谁也不知道。

这一篇讲三块：

1. **通信** —— NCCL 的五种集合通信、拓扑、为什么带宽差一个数量级。
2. **调度** —— K8s 怎么把 GPU 交给容器、怎么让一组任务一起拿到卡。
3. **运维** —— 故障怎么发现、怎么处置、成本怎么算。

---

## 一、通信：分布式训练的血管

```mermaid
flowchart TD
    Q{"每张卡都需要完整的归约结果吗"} -->|是| A["AllReduce"]
    Q -->|否| B["每张卡只保留一段归约结果"]
    A --> C["各卡得到相同的总和"]
    B --> D["ReduceScatter"]
    style Q fill:#164465,color:#fff,stroke:#164465
    style C fill:#d4f5ee,color:#10463e,stroke:#349889
    style D fill:#e0edff,color:#16365d,stroke:#608ac4
```

### 1.1 集合通信的五种基本动作

**集合通信（collective communication）**：一组进程（rank）一起做一个操作。

| 操作 | 每个 rank 的输入 | 每个 rank 的输出 | 总通信量（每 rank） |
| --- | --- | --- | --- |
| **Broadcast** | 只有 rank 0 有数据 | 所有 rank 都拿到 | 1 份 |
| **Reduce** | 每个 rank 各有数据 | 只有 rank 0 有结果 | 1 份（归约） |
| **AllReduce** | 每个 rank 各有数据 | 每个 rank 都拿到归约结果 | **2(N−1)/N 份** |
| **ReduceScatter** | 每个 rank 各有数据 | 每个 rank 拿到归约结果的一部分 | (N−1)/N 份 |
| **AllGather** | 每个 rank 各有一部分 | 每个 rank 拿到全部 | (N−1)/N 份 |
| **All-to-All** | 每个 rank 各有一部分 | 每个 rank 收到各 rank 的一部分 | 约 1 份 |

**注意 AllReduce 的通信量**：它要传两遍那么多（reduce + broadcast 的效果），
所以**它的带宽需求是 AllGather 的两倍**。

**这解释了训练并行里的通信代价**：

- **数据并行**：每步一次 AllReduce，传**全部梯度** → 通信量与模型大小成正比；
- **张量并行**：每层 2 次 AllReduce（+ 2 次反向）→ 通信**频繁**；
- **序列并行**：1 次 AllGather + 1 次 ReduceScatter → 通信量与 TP 相同；
- **专家并行（MoE）**：All-to-All → 通信模式最复杂，且**负载不均时最痛**。

### 1.2 三种实现策略

NCCL 实现集合通信有三种基本策略：

| 策略 | 怎么传 | 特点 |
| --- | --- | --- |
| **Ring** | 数据像环一样转圈，每步传给下一个 | 延迟随 N 线性增长，但带宽利用率高 |
| **Tree** | 以某个 rank 为根做树形 | 小规模延迟低，大规模根节点成瓶颈 |
| **NVLS / CollNet** | 用 NVLink 的 SHARP 硬件加速 | 只在 NVLink 域内可用，需要硬件支持 |

**实践要点**：NCCL 会**自动选**最优策略，
但**拓扑感知**（哪些 rank 在同一台机器、哪些走 NVLink）需要正确的配置。

128 MiB 的梯度，四卡和八卡跑环形归约时每卡各发多少？用[环形 AllReduce](/labs/gpu-systems/#ring)分别停在归约后和收集后核算。

### 1.3 拓扑：为什么「NVLink 域」是一等公民

这是集群通信里**最该记住的一条**。

```text
节点 A (8 卡, NVLink 全互联)  ← 900 GB/s
   ║  ← 节点间: InfiniBand / RoCE, 25~50 GB/s
节点 B (8 卡, NVLink 全互联)  ← 900 GB/s
```

**机内和机间差 20–35 倍。**

**推论**：

- **张量并行的 rank 必须尽量落在同一个 NVLink 域内**。
  TP=8 跨了两台机器 → 通信慢 20 倍 → 训练直接不划算。
- **流水线并行天生跨机也没问题** —— 它传的是**激活**，
  量小（每层一份，不是全部权重）。
- **数据并行的 AllReduce 可以跨机** —— 但要尽量用**分层 AllReduce**：
  机内先归约成一份，机间只传一份。

### 1.4 分层归约：数据并行的标准打法

```
朴素 AllReduce（跨 16 机，每机 8 卡）：
   每张卡都参与跨机通信 → 跨机带宽被 8 倍放大

分层 AllReduce：
   ① 机内 8 卡先 AllReduce（走 NVLink，900 GB/s）
   ② 每机出一个代表，8 个代表跨机 AllReduce（走 IB，25 GB/s）
   ③ 结果再机内广播
   → 跨机带宽只被放大 1 倍
```

**这就是 NCCL 的 `NCCL_ALGO=Tree` 与 NVLS 的意义所在** ——
它会自动识别 NVLink 域并做分层。

### 1.5 通信是同步的：它会传染

**一个关键机制**：集合通信是**阻塞的**。

```text
rank 0 的 GPU 很快，算完了，等 rank 5
       ↓
rank 5 的 GPU 在等它前面那次 AllReduce（被慢的 rank 拖住）
       ↓
整个训练步的时长 = 最慢那个 rank 的时长
```

**这叫「straggler（落后者）」**。在一个 100 卡的作业里，
**整体速度由最慢的那张卡决定**。

**三条应对**：

1. **减少通信次数** —— 通信占比高就说明并行策略选错了；
2. **通信与计算重叠** —— 用独立的 CUDA 流，让通信在计算的间隙里进行；
3. **监控每张卡的利用率** —— 找出慢的那张（见 3.4）。

> **一句话**：**在多卡系统里，你优化的是「最慢的那个 rank」，不是平均值。**

### 1.6 NCCL 常用环境变量

| 变量 | 作用 | 什么时候用 |
| --- | --- | --- |
| `NCCL_DEBUG=INFO` | 打印通信日志 | **排查问题的第一件事** |
| `NCCL_DEBUG_SUBSYS=INIT,GRAPH` | 只打印特定子系统的日志 | 日志太多时 |
| `NCCL_IB_DISABLE=1` | 禁用 InfiniBand | IB 有问题时**临时**关掉做对比 |
| `NCCL_P2P_DISABLE=1` | 禁用 GPU 间点对点 | P2P 挂死时排查 |
| `NCCL_ALGO` | 指定算法（Ring / Tree 等） | 调优时对比 |
| `NCCL_SHM_DISABLE=1` | 禁用共享内存传输 | 共享内存有问题时 |
| `NCCL_TOPO_FILE` | 指定拓扑文件 | 拓扑识别错误时手工指定 |
| `NCCL_SOCKET_IFNAME` | 指定通信用的网卡 | **多网卡机器上必设** |

> **`NCCL_DEBUG=INFO` 是这个领域的第一条命令。**
> 分布式训练出问题，90% 的情况先看它。

---

## 二、调度：把 GPU 交给对的人

### 2.1 从裸机到 K8s：为什么需要调度器

**裸机时代**：机器给你，你独占，跑完还回去。简单，但浪费 ——
有人申请 8 卡跑一个 5 分钟的任务，另外 100 张卡在闲。

**K8s 时代**：GPU 作为一种**可被容器申请的资源**（`nvidia.com/gpu`），
由调度器统一分配。

**调度器要解决的问题**：

1. **谁能拿到卡** —— 配额、优先级、抢占；
2. **拿到哪些卡** —— **拓扑感知**（别把 TP 组拆到不同机器上）；
3. **什么时候回收** —— 任务挂了要能回收卡；
4. **怎么监控** —— 卡的健康状态怎么上报。

### 2.2 GPU 怎么变成容器能申请的资源

**这条链路有四层**：

```text
① 宿主机装好 NVIDIA 驱动 + nvidia-container-toolkit
        ↓
② NVIDIA Device Plugin（每台机器一个 DaemonSet）
   把 GPU 注册成 K8s 的可扩展资源 "nvidia.com/gpu"
        ↓
③ Pod 写 resources.limits."nvidia.com/gpu": "2"
   → 调度器分配卡 → Device Plugin 把设备挂进容器
        ↓
④ GPU Operator 统一管理上面这些组件的安装与升级
```

**关键点**：

- **Device Plugin** 是真正把「物理卡」变成「K8s 资源」的那一层；
- **GPU Operator**（NVIDIA 的 Operator）把 Driver、Device Plugin、
  DCGM Exporter、Node Feature Discovery 等**打包成 Operator**，
  装一次全套，不用手动搞每一样；
- **DCGM Exporter** 负责把卡的指标（利用率、显存、温度、ECC 错误）
  暴露成 Prometheus 指标 —— **这是可观测性的基础**。

### 2.3 GPU Operator

**GPU Operator** 的价值：把「一台 GPU 机器该有的所有东西」打包。

它管的组件大致包括：

| 组件 | 作用 |
| --- | --- |
| **Driver Manager** | GPU 驱动的安装、升级、版本管理 |
| **Device Plugin** | GPU 注册为可调度资源 |
| **DCGM Exporter** | 指标采集与导出（Prometheus） |
| **DCGM GPU Operator** | DCGM 本身 |
| **Node Feature Discovery** | 标签节点（哪些卡、什么型号） |
| **NVIDIA Container Toolkit** | 让容器能用 GPU |

**它解决的问题是「一致性」** —— 一个集群里几十台机器，
驱动版本、插件版本、监控配置手动搞，早晚不一致。

### 2.4 拓扑感知调度：别把 TP 组拆散

**这是 GPU 调度最重要的一条规则**：

> **一个需要 N 张卡做张量并行的任务，这 N 张卡必须在同一个 NVLink 域内。**

**K8s 默认不知道这件事** —— 默认调度只看资源够不够，
不看「这 8 张卡是不是在同一台机器」。

**解法**：

1. **打标签**：Node Feature Discovery 给节点打上标签，
   比如 `nvidia.com/gpu.product=H100-SXM-5-80GB`、
   `nvidia.com/gpu.count=8`、`nvidia.com/topology` 之类的；
2. **用 nodeAffinity / podAffinity** 约束；
3. **用 Volcano 之类的批调度器**做 gang 调度（见下）。

**反过来，不做拓扑感知会怎样**：一个 8 卡 TP 训练任务被调度到 8 台不同机器上，
每步 AllReduce 都要走机间网络 —— **训练速度可能掉到 1/20**，
而且**不会报错**，只会「莫名其妙很慢」。这是最难查的一类问题。

### 2.5 Gang 调度：一起上，一起下

**问题**：一个分布式训练任务需要 8 张卡。
调度器可能先给了 3 张（其余卡被别人占了），任务**卡在初始化**，
占着 3 张卡干等着。

**Gang 调度**（成组调度）的规则：

> **要么 8 张卡全部到位，任务才开始；要么一张都不给。**

实现上用 **PodGroup** 资源：一个 PodGroup 声明「我需要 8 个 GPU」，
调度器等凑齐了才启动组里的 Pod。

**Volcano**（华为开源的批调度器）是 K8s 上 gang 调度的常用实现，
它还提供：

- **队列与配额**（多团队共享集群时的资源分配）；
- **公平共享与抢占**；
- **拓扑感知调度**。

### 2.6 抢占：训练任务被杀

K8s 的抢占是**按优先级**的：低优先级的 Pod 会被高优先级的**驱逐**。

**对训练任务来说，被抢占 = 训练中断**。

**应对**：

1. **训练必须做 checkpoint**（而且要定期做）—— 被抢占后能从 checkpoint 恢复；
2. **设置合适的优先级**（重要任务高优先级）；
3. **用队列隔离**（Volcano），不要让所有任务在一个队列里抢；
4. **注意驱逐的顺序**：K8s 驱逐时**先杀一个 Pod**，整个分布式任务就崩了 ——
   所以**驱逐信号（SIGTERM）要能触发「保存 checkpoint 后退出」**，
   而不是直接死。

> **这一条是训练平台最容易被忽略的工程细节**：
> 优雅退出（graceful shutdown）必须实现，否则每次抢占都白跑几小时。

---

## 三、运维：卡会坏，作业会挂

### 3.1 GPU 的几种典型故障

| 故障 | 现象 | 处置 |
| --- | --- | --- |
| **ECC 错误** | 单个 bit 可纠正（CE），多个 bit 不可纠正（UE） | UE 必须换卡；CE 计数快速增长要预警 |
| **Xid 错误** | 内核日志里的 `[Xid N]` | **按 Xid 码查含义** —— 不同码对应不同故障 |
| **掉卡 / PCIe 错误** | 进程看到 `CUDA error: device error`，之后所有 CUDA 调用失败 | 重启进程；多次掉卡要报修 |
| **显存不足（OOM）** | `CUDA out of memory` | 减 batch / 切分 / 用 ZeRO |
| **性能悬崖** | 同样的代码突然慢了很多 | 降频、其它负载干扰、邻居进程占卡 |
| **通信挂死** | 训练卡在某个 step 不动 | NCCL 超时；通常是某张卡先出了问题 |

**Xid 错误**是 NVIDIA 官方的错误码表，每一类对应明确的硬件或驱动问题。
**遇到未知问题，先查 Xid 码** —— 比猜快得多。

### 3.2 掉卡为什么会「一片红」

一个常见的现象：一张卡出问题，**整个作业的所有进程都报错**。

**原因**：分布式训练里任何一个 rank 挂掉，
其他 rank 在下一次集合通信时等不到它，**全部超时退出**。

**所以**：**第一现场的日志在挂掉的那张卡上**，不是「最后一个报错」的卡上。
这是排查分布式故障时最容易搞错的地方。

### 3.3 怎么监控

**DCGM（NVIDIA Data Center GPU Manager）** 是官方的 GPU 遥测与管理工具，
它提供：

- **指标采集**：利用率、显存、温度、功耗、时钟、ECC 计数、PCIe 错误、掉卡次数；
- **健康检查**：DCP（Diagnostic Check Protocol）主动探测；
- **诊断**：`dcgmi diag` 跑一整套健康检查。

**DCGM Exporter** 把这些指标暴露成 Prometheus 格式，接进现有的监控体系。

**该盯的几个指标**（做告警）：

| 指标 | 告警条件（示意） | 说明 |
| --- | --- | --- |
| **Xid 错误计数** | 任何非零增长 | **最重要** |
| **ECC 不可纠正错误（UE）** | 任何非零 | 必须换卡 |
| **GPU 利用率** | 长期为 0 但有 Pod 在用 | 进程挂了 / 卡被占 |
| **显存使用率** | 接近 100% 但利用率 0 | 分配了不用，或 OOM 边缘 |
| **温度 / 功耗** | 接近上限 | 降频风险 |
| **掉卡次数** | 增长 | 硬件问题 |
| **NVLink 错误计数** | 增长 | 互联问题，会拖垮整个训练 |

### 3.4 找出拖后腿的那张卡

**并行训练里整体速度由最慢的 rank 决定。** 怎么找出来：

1. **逐卡看利用率**：训练中每张卡都该是 100%；
   某张明显低 → 它是瓶颈（也可能是它所在机器的其它负载干扰）；
2. **逐卡看时钟**：降频的卡（温度高、功耗限制）会慢；
3. **逐卡看 ECC 与 Xid 计数**：硬件问题的直接证据；
4. **分批跑**：把 rank 分成两半做二分排除。

**注意**：低利用率有时不是「卡坏了」，而是
**数据加载慢**（GPU 在等数据）—— 这时候该看 CPU 与存储，不是 GPU。

### 3.5 成本怎么算

**GPU 时间的成本 = 卡的单价 × 占用时长**。

**降本的几条路**：

| 手段 | 怎么降本 | 代价 |
| --- | --- | --- |
| **提高利用率** | 从 40% 到 70% —— 卡价直接降三成 | 需要调度与监控 |
| **降低单卡成本** | 用更便宜的卡跑得动的模型 | 质量可能下降 |
| **减少卡时** | 训练更快收敛（更好的并行策略、更好的 kernel） | 工程投入 |
| **抢占式使用** | 便宜时段跑批量任务 | 任务不保证被调度 |
| **量化推理** | 同样的负载用一半的卡 | 质量需评测 |
| **及时回收** | 挂了的作业不占着卡 | 需要自动摘除机制 |

**利用率是最容易抓的一只**：一个集群里
**「平均利用率 40%」** 意味着 **60% 的钱在烧空气**。

**这张表也解释了为什么前面五个阶段那么重要**：
kernel 优化、并行策略、推理优化 —— **它们最终都落到「每美元多少 token」这个数上**。

---

## 四、自测

1. AllReduce 的通信量为什么是 ReduceScatter + AllGather 的两倍？
2. 一个 TP=8 的训练任务被调度到 8 台不同机器上，会发生什么？现象是什么？
3. 分层 AllReduce 为什么比朴素 AllReduce 快？快在哪一部分？
4. 数据并行每步的通信量与模型大小是什么关系？ZeRO-3 能改善多少？
5. 什么是 gang 调度？不做会怎样？
6. 一个分布式训练突然全体报错，第一个该看的是哪张卡的日志？为什么？
7. NCCL 通信挂死，最该先设哪个环境变量？
8. 一个集群的平均 GPU 利用率是 40%，这意味着什么？能省多少？

---

## 五、边界与未核实项

- **本文没有在多机环境实测**。通信带宽是**标称峰值**
  （NVLink 4.0 900 GB/s、InfiniBand NDR 200 Gbps 约 25 GB/s、
  PCIe 4.0 x16 约 32 GB/s），**实际可达带宽通常是标称的一半到四分之三**
  （取决于协议开销、拓扑、并发压力）。**请以自己环境的实测为准**。
- **NCCL 的环境变量与默认行为随版本变化**。
  本文列的是常见的几个，**完整清单见 NCCL 官方文档的 User Guide**。
- **Xid 错误码的含义以 NVIDIA 官方文档为准** ——
  本文没有列出具体码值，**因为不同驱动版本的码表会更新**。
- **GPU Operator、Kubernetes Device Plugin、Volcano 的配置项与版本兼容矩阵**
  在快速演进。本文讲的是**机制与职责划分**，
  具体 YAML 与版本对应请查各项目的官方文档。
- **DCGM 的告警阈值（本文表格里的那些数字）是示意性的**，
  **不是通用标准**。真实阈值要看你的机型、负载与历史基线。
- **成本那一节只讲了「怎么算」，没讲「多少钱」** ——
  卡的报价随市场与采购量变化，任何具体数字都会过期。
- **本文没有讲**：存储与数据流水线（训练数据的 IO 常常是真正的瓶颈）、
  分布式训练的容错与弹性（故障后如何从 checkpoint 快速恢复）、
  以及跨集群/跨云的调度。这些属于深挖篇范围。

---

## 参考资料

本文涉及的组件、配置与硬件口径，取自以下官方来源（核对时间：2026-12-06）：

| 事实 | 出处 |
| --- | --- |
| NCCL 的集合通信操作（Broadcast / Reduce / AllReduce / ReduceScatter / AllGather / All-to-All）与各自的通信量；Ring / Tree / NVLS 算法；拓扑感知与分层归约；`NCCL_DEBUG`、`NCCL_IB_DISABLE`、`NCCL_P2P_DISABLE`、`NCCL_ALGO`、`NCCL_SHM_DISABLE`、`NCCL_TOPO_FILE`、`NCCL_SOCKET_IFNAME` 等环境变量 | [NVIDIA NCCL 用户指南](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/) |
| NCCL 的通信操作语义与算法实现细节 | [NVIDIA NCCL 仓库](https://github.com/NVIDIA/nccl) |
| 集合通信原语在分布式训练中的使用（AllReduce / AllGather / ReduceScatter / All-to-All）与并行策略的通信模式 | [PyTorch 分布式文档](https://pytorch.org/docs/stable/distributed.html)、[NCCL 集合通信说明](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/usage/collectives.html) |
| Kubernetes Device Plugin 的机制（把 GPU 注册为 `nvidia.com/gpu` 扩展资源）；GPU Operator 管理的组件（Driver Manager、Device Plugin、DCGM Exporter、Node Feature Discovery、Container Toolkit） | [Kubernetes — GPU 调度与 Device Plugin](https://kubernetes.io/docs/tasks/manage-gpus/scheduling-gpus/)、[NVIDIA GPU Operator 文档](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/index.html) |
| DCGM 的指标集、Diagnostic Check Protocol、`dcgmi diag`；DCGM Exporter 的 Prometheus 导出 | [DCGM 文档](https://docs.nvidia.com/datacenter/dcgm/latest/user-guide/index.html)、[DCGM Exporter](https://github.com/NVIDIA/dcgm-exporter) |
| Volcano 的 gang 调度（PodGroup）、队列配额、拓扑感知 | [Volcano 文档](https://volcano.sh/en/docs/) |
| Kubernetes 的 Pod 抢占与驱逐语义；`terminationGracePeriodSeconds` 与优雅退出 | [Kubernetes — Pod 生命周期与终止](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/) |
| NVIDIA Xid 错误码表；ECC 错误（CE / UE）的定义与处置 | [NVIDIA Xid 错误码文档](https://docs.nvidia.com/deploy/xid-errors/index.html) |
| NVLink 4.0 带宽（900 GB/s，H100 SXM5）；InfiniBand NDR 200 Gbps 的带宽口径；PCIe 4.0 x16 理论带宽 | [NVIDIA H100 产品页规格表](https://www.nvidia.com/en-us/data-center/h100/)、[NVIDIA Networking 文档](https://docs.nvidia.com/networking/) |
| 训练侧的通信量分析（DP 的 AllReduce、TP 的层内通信、EP 的 All-to-All）与「straggler」效应 | [训练并行与显存优化](../../L4-training-parallel/training-parallelism-and-memory/index.md) |
| 推理侧对显存与延迟的要求（KV cache、连续批处理） | [推理优化与调度](../../L5-inference-serving/inference-optimization-and-scheduling/index.md) |
| 性能分析的量测方法（利用率、瓶颈定位） | [性能分析与算子调优](../../L3-perf-tuning/perf-analysis-and-kernel-tuning/index.md) |
