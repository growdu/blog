---
description: "GPU 集群的落地手册：集合通信怎么调、训练卡死怎么定位、拓扑感知调度怎么配、告警怎么设、容量与成本怎么算 —— 一份按故障类型组织的 runbook。"
---

# GPU 集群的落地手册：通信调优、故障排查与容量规划

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。这篇是「算力与系统」合集 L6 系列的深挖文：把上一系列的「有哪些东西」变成「出事了怎么办」的 runbook —— ①**集合通信调优**：Ring/Tree/NVLS 怎么选、通信量与时间怎么算、怎么用 NCCL 的日志反推拓扑识别对不对；②**训练卡死**：五种典型症状、每种的定位步骤与判定依据、为什么「通信挂死」几乎总是别的问题先坏；③**拓扑感知调度**：怎么保证 TP 组不跨节点、`NCCL_SOCKET_IFNAME` 与网卡绑定的关系；④**告警**：哪些指标必须告警、哪些是噪声、怎么定阈值；⑤**容量与成本**：MFU、卡时、显存池怎么算、什么指标该盯。命令与配置项取自 NCCL / Kubernetes / GPU Operator / DCGM 官方文档；**本文没有在多机 GPU 集群上实测**，所有带宽与时间是标称值或按公式推导，核对时间 2026-12-06。 | 2026-12-06 |

> **训练卡住先查什么？** 从第零节的归因树开始。作业挂起直读第二节，规划扩容看第五节。
>
> 延伸阅读　[多卡作业怎么跑起来？](../cluster-communication-and-scheduling/index.md) · [GPU 在等哪一段数据？](../gpudirect-rdma-and-data-pipeline/index.md)

上一篇讲了「有哪些东西」：五种集合通信、三种拓扑、K8s 调度、几种故障。
这一篇讲**「出事了怎么办」** —— 一份按**故障类型**组织的 runbook。

**为什么按故障类型组织**：AI Infra 岗的日常工作不是设计架构，
而是**凌晨两点有一个训练作业卡住了，你要在十分钟内判断出是通信问题还是硬件问题**。
**「知道有哪些组件」和「知道出事时先看什么」是两种能力。**
这一篇练的是第二种。

---

## 零、先看全局：一次作业失败的归因树

```mermaid
flowchart TD
    Q{"所有进程都进入同一次集合通信了吗"} -->|是| A["核对消息大小与通信日志"]
    Q -->|否| B["定位最后到达的进程"]
    A --> C["复现同规模通信并检查链路"]
    B --> D["回查数据加载、异常和同步点"]
    style Q fill:#164465,color:#fff,stroke:#164465
    style C fill:#d4f5ee,color:#10463e,stroke:#349889
    style D fill:#e0edff,color:#16365d,stroke:#608ac4
```

在钻进细节之前，先给一张**归因树**。作业不动，最外层只有四个可能：

```
作业卡住 / 失败
├── 1. 硬件坏了
│   ├── 某张卡掉了（Xid / ECC UE / PCIe error）
│   ├── NVLink 链路降速或失效
│   └── 某个进程崩了（OOM / segfault / 被 OOM killer 杀掉）
│
├── 2. 通信坏了
│   ├── 拓扑识别错了（选错了网卡 / 走了不该走的路径）
│   ├── 某个 rank 先死了，其它 rank 在等它 → 挂死
│   └── IB / RoCE 链路抖动
│
├── 3. 调度/资源问题
│   ├── 没被调度（等资源）
│   ├── 被抢占（Preempted）
│   └── 显存不足（OOM）
│
└── 4. 真的慢（不是坏）
    ├── 通信量太大（并行策略选错）
    ├── 算子退化（用了没优化的 kernel）
    └── 资源争抢（邻居作业在抢同一张卡的带宽）
```

**这张树是你排查的入口。** 走错分支最常见的表现是：
明明是「某个 rank 先死了」，却花两小时调 NCCL 参数。

**关键判据（记住这一条，能省掉大量时间）**：

> **通信挂死几乎从不是通信本身的问题。**
> NCCL 的集合通信是**同步屏障** —— 所有 rank 都得参与。
> 只要有**任何一个 rank** 因为别的原因（OOM、硬件故障、段错误）
> 提前退出，其它 rank 就会**永远等下去**。
>
> **所以「卡住」是症状，「某个 rank 先死了」才是病因。**
> 排查的第一件事永远是：**去看每个 rank 的日志，找最早报错的那个。**

这一条是本文最有价值的判断，写在第一节。

---

## 一、集合通信调优

### 1.1 先算通信量

调优之前先算账。一次 AllReduce，每个 rank 传输的数据量：

```
通信量 = 2 × (N−1)/N × S
```

其中 N 是 rank 数，S 是该次通信的数据量。

拿一个具体的场景：70B 模型、BF16 权重（140 GB）、数据并行 64 卡，
一次梯度 AllReduce：

```
S = 140 GB
每个 rank 通信量 = 2 × 63/64 × 140 GB ≈ 275 GB
```

H100 NVLink 900 GB/s，IB 400 Gb/s ≈ 50 GB/s。
**跨节点的部分**（假设 8 卡/节点、8 个节点）：每节点出向 ≈ 275/8 ≈ 34 GB。

跨节点传输时间下界：34 GB ÷ 50 GB/s ≈ **0.69 秒**。

而纯计算时间呢？一次前向 + 反向的 FLOPs 约 `6 × N_params × tokens`。
取 4096 tokens：6 × 70e9 × 4096 ≈ 1.7e15 FLOPs，
在 64 张 H100（BF16 989 TFLOPS 理论峰值）上理想是 1.7e15 / 6.3e16 ≈ **27 毫秒**。

**通信 690 毫秒 vs 计算 27 毫秒 —— 通信是计算的 25 倍。**

**这个账说明了一件重要的事**：
**数据并行在跨节点扩展时会撞上通信墙**，
除非把每次通信的量做小（ZeRO 的分片）或者把计算做多（梯度累积）。

**这就是「并行策略选择」的本质：不是选哪个更先进，而是选通信量与算力的匹配关系。**

### 1.2 Ring 与 Tree 怎么选

| | Ring | Tree |
| --- | --- | --- |
| 形态 | 数据在环上转圈 | 以根为中心的树 |
| 每步的数据量 | `S/N`（分成 N 份） | 根收全量，叶子收 1/N |
| 总步数 | 2(N−1) | 2·log₂(N) |
| 带宽利用率 | 高 | 根节点是瓶颈 |
| 延迟 | 随 N 线性增长 | 随 log N 增长 |
| 适合 | 大消息、大规模 | 小消息、小规模 |

**选择的直觉**：

- **消息小**（比如梯度分片后的几十 MB）→ **延迟主导** → Tree 更好（步数少）；
- **消息大**（比如几 GB 的 AllReduce）→ **带宽主导** → Ring 更好（不压榨根节点）。

NCCL 会**自动选择**，你通常不需要手动干预。

### 1.3 NVLS / CollNet：NVLink 域内的硬件加速

NVLink Switch 提供的 **NVLink SHARP** 硬件可以在域内做**在网络侧归约** ——
数据不用绕回 GPU 就能完成部分求和。

**效果**：在一个 8 卡 NVLink 域内，AllReduce 可以利用 NVLS 把带宽利用率提得更高。

**限制**：
- **只在 NVLink 域内有效**，跨节点走不了；
- 需要支持 SHARP 的硬件（NVSwitch）；
- NCCL 会在检测到时自动启用。

**面试里值得知道的一句话**：
**「NVLS 把部分归约推到了交换机里做，减少了 GPU 侧的往返。」**
这是「拓扑感知」从调度层下沉到通信层的例子。

### 1.4 用 NCCL 日志反推「拓扑识别对不对」

这是最实用的一段。

```bash
NCCL_DEBUG=INFO NCCL_DEBUG_SUBSYS=INIT,GRAPH NCCL_DEBUG_FILE=/tmp/nccl.%h.%p.log \
  torchrun --nproc_per_node=8 train.py
```

`%h` 是主机名、`%p` 是进程号 —— **每个 rank 一个日志文件**，这一点很关键。

日志里要看的三件事：

**① 通信通道的类型与带宽**

```
# 典型行（示意）
[0] NCCL INFO Channel 00/0 : 2[0] -> 3[0] via P2P/IPC
[0] NCCL INFO Channel 01/0 : 2[0] -> 3[0] via P2P/direct pointer
```

**判读**：

| 看到什么 | 说明 | 怎么办 |
| --- | --- | --- |
| `via P2P/direct pointer` | 走 NVLink / PCIe 直连，**好** | 正常 |
| `via P2P/IPC` | 走共享内存（同一节点内） | 正常，比 direct 慢 |
| `via NET/IB` 在**同节点**内 | **不该出现** —— 说明 P2P 没建立起来，退化了 | 查 `NCCL_P2P_DISABLE`、驱动版本、IOMMU |
| `via NET/Socket` 在跨节点 | IB 没用上，退化到 TCP | **重点排查**：`NCCL_IB_DISABLE`、IB 状态、`NCCL_SOCKET_IFNAME` |
| 出现 `NET/IB` 但带宽远低于标称 | IB 链路降速 / QoS 限制 | 查 IB 端口状态与链路速率 |

**② 传输类型（Transport）**

```
NCCL INFO Using [0] IB : IB [0] mlx5_0:1/IB (0)
```

`IB` = InfiniBand；`Socket` = TCP 回退；`CollNet` = NVLS/CollNet 路径。
**同一作业里应该全部一致** —— 混用说明拓扑识别不一致。

**③ 通道拓扑图（`NCCL_DEBUG_SUBSYS=GRAPH`）**

```
NCCL INFO 0 : 0[0] -> 1[0] [1] via P2P/direct pointer
NCCL INFO 1 : 1[0] -> 2[0] [2] via P2P/direct pointer
...
```

这告诉你**哪个 rank 和哪个 rank 直连**。

**最关键的一次性检查**：
**这个拓扑图和机器的物理拓扑对得上吗？**
对不上 → 拓扑识别错了 → 手工指定 `NCCL_TOPO_FILE` 或者修网卡绑定。

### 1.5 多网卡机器：IB 的绑定问题

**这是最常见、也最隐蔽的性能杀手。**

一台机器有 8 张 IB 网卡，但操作系统只把默认路由网卡配成了第一张 IB。
后果：所有跨节点的流量都从**同一张网卡**出去，
**其余 7 张闲着的** —— 带宽只有标称的 1/8。

**排查方法**：

```bash
# 看 NCCL 实际用了哪张网卡
grep -i "via NET" /tmp/nccl.*.log | head

# 看网卡状态
ibstat | grep -A2 "PortState\|Rate"
```

**修复**：用 `NCCL_SOCKET_IFNAME`（及 IB 场景下的 `NCCL_IB_HCA`）显式指定。

```bash
export NCCL_SOCKET_IFNAME=mlx5_0,mlx5_1,mlx5_2,mlx5_3
export NCCL_IB_HCA=mlx5_0,mlx5_1,mlx5_2,mlx5_3
```

**这是一个非常典型的「性能悬崖」**：
代码没变、模型没变，只是换了台机器就慢 5 倍。
**排查任何「突然变慢」时，第一件事是看 NCCL 日志里的传输类型。**

### 1.6 调优时的对照实验方法

NCCL 的环境变量很多，但**不要一次全改**。正确的做法是**二分定位**：

```
基线：NCCL_DEBUG=INFO，跑一次，记录时间与通道拓扑
  ↓
怀疑 IB 有问题 → NCCL_IB_DISABLE=1 跑一次
  ├─ 变快了 → IB 路径有问题（不是通信慢，是路径错了）
  └─ 没变 / 更慢 → IB 不是瓶颈，回到计算侧查
  ↓
怀疑 P2P 有问题 → NCCL_P2P_DISABLE=1 跑一次
  ├─ 变快了 → P2P 路径有问题
  └─ 没变 → P2P 正常
  ↓
怀疑算法 → NCCL_ALGO=Ring / NCCL_ALGO=Tree 对比
```

**「禁用某个路径后变快」是最强的信号**：
它说明被禁用的那条路径**不仅没帮助，还在拖后腿**（走了绕路、或者触发了某种退化）。

**这些开关是诊断工具，不是生产配置。**
生产环境里它们应该是关的（除非确实有问题），开着是妥协。

---

## 二、训练卡死：五种症状与定位步骤

### 2.1 症状一：所有 rank 一起停住，step 数不变

**现象**：日志里最后一个 step 是 8123，之后没有任何新输出。进程还在（没退出），CPU 占用接近 0。

**这是最典型的「通信挂死」。**

**定位步骤**：

**第一步：确认所有 rank 都还在（而不是有的已死）**

```bash
# 看进程
ps aux | grep train.py | grep -v grep

# 看栈（最关键的一步）
py-spy dump --pid <某个 rank 的 pid>
```

`py-spy` 会把每个线程卡在哪一行打出来。典型输出：

```
Thread 0x7F2A (active):
    File "train.py", line 120, in train
    File "torch/distributed/distributed_c10d.py", line 1234, in all_reduce
```

**如果栈停在 `all_reduce` / `broadcast` / `barrier` 这类集合通信上**，
说明它在等别的 rank。

**第二步：找出最早出错的那个 rank**

```bash
# 每个 rank 的日志里找 ERROR / Traceback
grep -l "Traceback\|Error\|error" logs/rank_*.log
```

**注意：不要只看最后一个报错的**。
挂死的那个 rank 不会报错（它在等），**报错的是提前死掉的那个**。

**第三步：确认死因**

常见的有：

- `CUDA out of memory` —— 显存不足（**最常见**）；
- `CUDA error: device error` —— 掉卡；
- `Segmentation fault` —— 野指针 / 驱动 bug；
- 被 `OOM killer` 杀掉 —— **宿主机内存**（不是显存）不足，
  看 `dmesg | grep -i "killed process"`；
- `NCCL WARN` 里的 timeout。

**第四步（确认是通信本身的问题时的兜底）**：

```bash
export NCCL_DEBUG=INFO
export NCCL_DEBUG_SUBSYS=INIT,GRAPH,ENV
# NCCL 的超时（NCCL 内建）+ 框架层的超时
export TORCH_NCCL_ASYNC_ERROR_HANDLING=1
```

`TORCH_NCCL_ASYNC_ERROR_HANDLING=1` 会让 PyTorch 在 NCCL 出错时**立刻抛异常**，
而不是无限等待。**这个开关应该默认打开**。

**第五步：加超时 watchdog**

```python
import torch.distributed as dist
dist.init_process_group(backend="nccl", timeout=timedelta(minutes=30))
```

**没有超时的分布式作业 = 挂到天荒地老。**
这是「工程上必做」的一条。

### 2.2 症状二：某个 rank 单独退出，其它 rank 挂死

**现象**：rank 3 的日志有 Traceback，其它 rank 卡住。

**这就是 §0 说的「某个 rank 先死了」**。

**处置**：

1. 修 rank 3 的问题（通常是 OOM 或掉卡）；
2. **注意：修完不一定要重跑全部**。
   如果有 checkpoint，可以从最近的 checkpoint 恢复；
3. **不要试图「跳过挂死的 rank」** —— 集合通信是全员的，跳过一个就会全挂。

**预防**：作业应该**定期存 checkpoint**（这既是训练需要，也是运维需要）。

### 2.3 症状三：作业反复重启，每次都挂在同一个 step

**现象**：调度器把它拉起来，跑一会儿又在同一个地方挂。

**这几乎一定是「确定性 bug」，不是随机硬件故障。**

**优先排查**：

1. **数据**：某个 batch 触发了边界情况（长度为 0 的样本、超长的样本、
   NaN/Inf）。**打印每一步的 batch id**，看重启后挂的是不是同一个 batch。
2. **某个特定 rank 的形状**：`batch_size` 不能被 `world_size` 整除时，
   最后那个不满的批次会让某个 rank 的序列长度不同 ——
   这在变长序列训练里是经典坑。
3. **通信与计算的比例**：在同一个 step 上，
   通信量突然变大（比如某个分支触发了 all-gather 整段序列）。

**判定依据**：随机性 vs 确定性。
**同一个 step 反复失败 = 确定性 = 代码或数据问题**；
随机失败 = 硬件或竞态。

### 2.4 症状四：作业跑着跑着变慢（性能悬崖）

**不是挂，是变慢。** 排查顺序：

**第一步：看是不是别的作业在抢资源**

```bash
nvidia-smi
# 看每张卡的利用率、显存占用、以及有没有别人的进程
```

**同机多作业**是最常见的原因 ——
两个作业的通信流量会互相干扰（尤其是共用 IB 网卡和 PCIe 交换机的部分）。

**第二步：看 GPU 状态**

```bash
nvidia-smi -q -d PERFORMANCE,CLOCK,TEMPERATURE
```

**重点看**：

- `Clocks Throttle Reasons` —— **是不是降频了**？
  - `Sw Thermal Slowdown` → 温度过高（数据中心风道问题）
  - `HW Power Brake Slowdown` → 功率上限
  - `SW Power Cap` → 功率墙
  - **`Sync Boost` → 有人在同一张卡上跑别的进程**
- `clocks.sm` 与 `clocks.max.sm` 的差距

**第三步：看是不是 CPU 侧的问题**

```bash
top -H -p <pid>       # 看线程
```

**典型症状**：GPU 利用率在 40%–60% 之间来回抖，
CPU 某个核 100%。这通常是：

- **数据加载（dataloader）成了瓶颈** —— 磁盘慢、解压慢、CPU 少；
- **Python 侧的开销**（每个 step 建了太多小对象）；
- **日志写得太频繁**（同步写盘）。

**第四步：看是不是 NCCL 路径变了**

**重新看一遍 NCCL 日志里的传输类型** —— 是不是这次走了 `NET/Socket`
而不是 `NET/IB`？**同样的代码、同样的机器，这次走 IB 下次走 Socket，
是真实发生过的**（比如 IB 链路瞬断后 NCCL 回退）。

### 2.5 症状五：CUDA out of memory

**显存 OOM 与宿主机内存 OOM 是两回事**，症状不同：

| | 显存 OOM | 宿主机内存 OOM |
| --- | --- | --- |
| 报错 | `CUDA out of memory. Tried to allocate ...` | `Killed` / `OOM killer` / 无 traceback 直接死 |
| 查哪 | `nvidia-smi` 的显存占用 | `dmesg -T \| grep -i "killed process"` |
| 常见原因 | batch 太大、碎片、没释放 | dataloader worker 太多、每个 worker 复制一份数据集 |

**显存 OOM 的处置，按收益排序**：

1. **开梯度累积**（换更小的 micro-batch，算力换显存）；
2. **开 gradient checkpointing**（重算换显存）；
3. **切分模型**（ZeRO / FSDP —— 见上一阶段）；
4. **减序列长度**；
5. **用 PyTorch 的显存分配器配置**：
   `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` —— 缓解碎片。

**宿主机内存 OOM 的常见修法**：
`dataloader` 的 `num_workers` 调小、`persistent_workers=True`、
`pin_memory=True`、数据集别在每个 worker 里复制一份。

---

## 三、拓扑感知调度

### 3.1 目标：别把 TP 组拆散

**张量并行（TP）要求组内的 GPU 之间有最快的互联** ——
TP=8 通常要求 8 张卡在**同一个 NVLink 域**（同一台机器）。

如果调度器把 TP=8 的 8 张卡分到了 4 台机器（每台 2 张），
那么每次 TP 的 AllReduce 都要跨节点走 IB ——
**性能可能掉 5–10 倍**。

**K8s 侧的机制**：

**① Node Label**

```bash
# 标记节点上的 GPU 型号与拓扑
kubectl label node gpu-node-01 feature.node.kubernetes.io/pci-10de.present=true
kubectl label node gpu-node-01 nvidia.com/gpu.product=H100-SXM-5-80GB
```

**② Node Affinity / Required Node Affinity**

把一个 TP 组约束到同一节点：

```yaml
affinity:
  nodeAffinity:
    requiredDuringSchedulingIgnoredDuringExecution:
      nodeSelectorTerms:
        - matchExpressions:
            - key: topology.kubernetes.io/zone
              operator: In
              values: ["zone-a"]
```

**③ Topology Manager（GPU Operator 提供）**

Topology Manager 会做**拓扑感知的 CPU/内存/GPU 分配**，
保证一个容器的 CPU 与 GPU 落在同一个 NUMA 域上。
**这对单卡推理的延迟影响很大**（跨 NUMA 访问内存要走节点间互连，延迟更高、带宽更低）。

**④ Volcano / Gang 调度**

多机训练需要**8 个 Pod 同时起来**才能开始 ——
否则先起来的 Pod 占着卡干等。
**Gang 调度保证「要么全起来，要么都不起」。**

```yaml
apiVersion: scheduling.volcano.sh/v1beta1
kind: PodGroup
spec:
  minMember: 8
  queue: training
```

### 3.2 MPI Job vs. 自研调度

| | Volcano MPIJob / Kubeflow MPI Operator | 自研（PyTorch Elastic 等） |
| --- | --- | --- |
| Gang 调度 | **原生支持** | 要自己对接 |
| 故障恢复 | 由 operator 拉起 | **PyTorch Elastic 自带 rendezvous 重启** |
| 复杂度 | 低 | 高 |
| 灵活性 | 受限 | 高 |

**大多数团队的做法**：K8s 管**资源与调度**（gang、拓扑、抢占），
PyTorch 自己的框架管**进程内的容错**（elastic rendezvous、checkpoint 重启）。
**两层分工，不要用一套解决所有问题。**

### 3.3 抢占（Preemption）

**训练作业被抢占是常态**，尤其在共享集群上。

**必须做的三件事**：

1. **周期性 checkpoint**（间隔按「重跑成本」定）；
2. **checkpoint 要写到持久卷**（容器本地盘会跟着 Pod 一起没）；
3. **作业要能自动从 checkpoint 恢复**。

**抢占提示（Pod 被标记 `Preempted`）与硬杀（SIGKILL）的区别**：
被抢占的作业通常有**宽限期**（K8s 的 `terminationGracePeriodSeconds`），
可以在被杀前存 checkpoint。
**默认宽限期是 30 秒 —— 存一个大 checkpoint 往往不够，要显式调大。**

---

## 四、告警：哪些该报，哪些是噪声

**告警设计的原则：一条告警必须对应一个可执行的动作。**
不能对应动作的，不是告警，是噪声。

### 4.1 必须告警的（对应明确动作）

| 指标 | 阈值 | 对应动作 |
| --- | --- | --- |
| **Xid 错误** | 任何非零增长 | **按 Xid 码查含义 → 决定是否换卡** |
| **ECC 不可纠正错误（UE）** | 任何非零 | **必须换卡** |
| **GPU 掉卡 / PCIe 错误计数** | 增长 | 报修 |
| **NVLink 错误计数** | 增长 | 互联问题，会拖垮整个训练 → 报修 |
| **GPU 温度接近降频阈值** | > 90%（示意） | 检查风道 / 迁移作业 |
| **节点失联** | — | 驱逐该节点上的作业 |

**「任何非零增长」** 这类阈值看起来太敏感，但**对硬件错误是对的**：
ECC CE（可纠正错误）的单次出现可能正常，
**但持续增长说明硬件在退化**。

### 4.2 不该直接告警的（要加条件 / 做聚合）

| 指标 | 为什么不能直接报 |
| --- | --- |
| **GPU 利用率低** | 常态就是低的（数据加载、checkpoint、编译）；**有 Pod 在用 + 利用率长期 0 才有意义** |
| **显存占用高** | 高利用率的服务本来就该占满 |
| **单次训练失败** | **随机失败是常态**（抢占、资源竞争）；**连续失败 N 次才报** |
| **训练 step 变慢** | 要和基线比，且要区分「所有节点都慢」和「个别节点慢」 |
| **ECC CE 计数** | 单次正常；**增速**才有意义 |

### 4.3 「某个节点拖后腿」怎么发现

**分布式作业最经典的病症：整体速度被最慢的那个节点拖住。**

**检测方法：按节点分组看指标。**

```promql
# 概念示例：按节点聚合的 GPU 利用率
avg by (node) (DCGM_FI_DEV_GPU_UTIL)

# 各节点训练吞吐（如果有 per-node 指标）
rate(training_tokens_total[5m]) by (node)
```

**判读**：如果 7 个节点是 1000 tok/s、1 个是 700 tok/s，
那这个作业的实际速度是 **700 tok/s**，不是平均值。

**排查那个慢节点**：

```bash
nvidia-smi -q -d PERFORMANCE,CLOCK   # 降频？
nvidia-smi -i 3 dmon -s u            # 实时利用率与温度
```

**最常见的三个原因**：

1. **那张卡在降频**（温度 / 功率 / 其它进程）；
2. **那张卡的 NVLink 链路异常**（比值明显偏低）；
3. **那个节点上的 dataloader 慢**（宿主机问题）。

### 4.4 DCGM 的关键指标

DCGM（NVIDIA Data Center GPU Manager）是这套监控的基础。常用指标：

| 指标 | 含义 |
| --- | --- |
| `DCGM_FI_DEV_GPU_UTIL` | GPU 利用率 |
| `DCGM_FI_DEV_MEM_USED` / `FREE` | 显存使用 |
| `DCGM_FI_DEV_GPU_TEMP` | 温度 |
| `DCGM_FI_DEV_POWER_USAGE` | 功耗 |
| `DCGM_FI_DEV_XID_ERRORS` | Xid 错误计数 |
| `DCGM_FI_DEV_GPU_CLOCK_EVENTS_THROTTLE_*` | 降频原因 |
| `DCGM_FI_PROF_GR_ENGINE_ACTIVE` | 实际计算引擎活跃比例 |
| `DCGM_FI_DEV_ROW_REMAP_FAIL` | 行重映射（硬件退化） |

**`DCGM_FI_PROF_GR_ENGINE_ACTIVE` 比 `DCGM_FI_DEV_GPU_UTIL` 更有信息量** ——
前者是「Tensor Core 真的在算吗」，后者只是「有 kernel 在跑吗」。
**一个卡可能 GPU_UTIL=100% 但 GR_ENGINE_ACTIVE=10%**（说明 kernel 质量差）。

### 4.5 自监控：训练进程自己报

**外部监控只能看到「进程还在不在」，看不到「训练进展到哪一步」。**

生产环境应该让训练进程自己暴露指标：

```
training/loss                 # 损失曲线
training/global_step          # 当前步数
training/tokens_per_second    # 吞吐
training/step_time_seconds    # 每步耗时
training/nccl_health          # 通信健康（心跳）
training/mfu                  # 模型 FLOPs 利用率
```

**最实用的是两个**：

1. **`step_time` 的滑动平均与 P99** —— 比吞吐更能反映卡顿；
2. **步数的心跳** —— 「N 分钟内 step 数没涨」是最灵敏的挂死信号，
   比 K8s 的 liveness probe 更准。

---

## 五、容量与成本

### 5.1 MFU：把「跑得慢」翻译成「钱花了多少」

**MFU（Model FLOPs Utilization）** = 实际达到的模型 FLOPs ÷ 硬件理论峰值 FLOPs。

```
MFU = (6 × N_params × tokens_per_step / step_time) / peak_flops
```

（`6 × N_params` 是前向 + 反向的常数：前向 2N，反向 4N。）

**参考量级**：

| 场景 | 典型 MFU |
| --- | --- |
| 大规模预训练（数据并行为主，调得好） | 40%–55% |
| 大规模预训练（通信受限或数据管道是瓶颈） | 20%–40% |
| 微调（LoRA / 全参小模型） | 20%–40% |
| 推理（decode 阶段） | **通常只有 5%–20%** |

**推理 MFU 低是结构性的**：decode 阶段是**访存受限**的
（每生成一个 token 要把全部权重读一遍，算术强度极低）。
**所以推理不该用 MFU 衡量，应该用「每卡每秒多少 token」和「每美元多少 token」。**

### 5.2 卡时（GPU-hour）的账

```
总卡时 = 卡数 × 小时数
每 epoch 卡时 = 总卡时 / epoch 数
单次实验成本 = 总卡时 × 单卡小时价
```

**降低总卡时的四个杠杆**（按通常的收益排序）：

1. **提高 MFU**（40% → 55%，卡时降 27%）；
2. **减少数据管道浪费**（GPU 在等数据的时间）；
3. **更好的收敛**（学习率调度、更好的初始化、更稳的优化器 → 少跑几个 epoch）；
4. **更早发现跑歪的作业**（前面说的监控 —— 一个跑歪的作业跑 6 小时才发现，
   就是白烧 6 小时卡时）。

**第 4 点常被低估。** 在大规模集群上，
「坏掉的作业占用的卡时」经常是一个可观的数字。

### 5.3 容量规划：三个必须算出来的数

**① 显存账**

```
训练：模型状态 + 激活 + 临时缓冲 + 通信缓冲 + 碎片余量
推理：模型权重 + KV cache + 运行时开销（CUDA context、显存碎片）
```

**推理侧的 KV cache 常常被低估** ——
回到上一篇：Llama-3-8B 每请求每 4096 token 是 536 MB。
**「一张 24 GB 卡能塞下 7B 模型」这句话里的 7B 权重只占 14 GB，
剩下 10 GB 要分给 KV cache —— 按 536 MB/请求算，只剩十几个请求。**
**这正是 PagedAttention 和 KV 量化存在的理由。**

**② 网络账**

```
跨节点带宽需求 = TP/PP 通信量 × 步频
```

**PP（流水线并行）的通信量比 TP 小得多**（只传激活，不是传梯度），
但**延迟敏感**（每个 stage 之间要等）。
**所以 PP 更适合跨节点，TP 更适合 NVLink 域内。**

**③ 时间账**

```
单次训练时长 = 总 token 数 / 吞吐 × ...
实际要用 step_time 的实测值，不是理论值
```

### 5.4 「每美元多少 token」：最终指标

推理侧最有用的一个数：

```
每美元 token 数 = (每秒 token 数 × 3600 × 利用小时) / 每卡小时成本
```

**它把所有的优化手段统一到了一个刻度上**：

| 优化 | 它怎么影响这个数 |
| --- | --- |
| 量化（FP8 / INT4） | 同样的卡装更多请求 → 吞吐上升 |
| PagedAttention | 同样的显存装更多请求 → 吞吐上升 |
| 连续批处理 | 提高利用率 → 吞吐上升 |
| 投机解码 | TPOT 下降 → 吞吐上升 |
| PD 分离 | TTFT 与 TPOT 解耦，各自优化 |
| 更便宜的卡 | 分母下降 |

**当你要向老板论证「该不该花两周做量化」时，
把这张表做出来，比任何微基准都有说服力。**

---

## 六、自测

1. 训练作业卡住时，你的**第一步**是什么？为什么不是调 NCCL 参数？
2. 为什么「通信挂死几乎总是别的问题先坏」？通信的什么性质导致了这一点？
3. 一个 rank 的日志有 Traceback，其它 rank 卡住 —— 哪个是病因？
4. `py-spy dump` 在排查卡死时的作用是什么？
5. `TORCH_NCCL_ASYNC_ERROR_HANDLING=1` 解决什么问题？
   为什么分布式作业**必须**设超时？
6. 为什么说「同一个 step 反复失败 = 确定性 bug」？
   这类问题的排查顺序是什么？
7. 「跑着跑着变慢」，给出至少四个排查方向和一个判断依据。
8. `Clocks Throttle Reasons` 里的 `Sync Boost` 是什么意思？
9. 怎么区分显存 OOM 和宿主机内存 OOM？各自的常见原因与修法？
10. 显存 OOM 的处置手段，按收益排序是什么？
11. 多网卡机器上跨节点带宽只有标称 1/8 的原因是什么？
    怎么修？怎么确认修好了？
12. NCCL 日志里，同节点内出现 `via NET/IB` 说明了什么？
13. 用 `NCCL_IB_DISABLE=1` 做对照实验时，「变快了」和「没变化」
    分别说明什么？
14. TP=8 的训练为什么不能跨节点？K8s 侧有哪些机制可以防止这件事？
15. Topology Manager 解决的是什么问题？为什么它对推理延迟影响大？
16. 训练作业被抢占时，必须做哪三件事？
    为什么默认的 30 秒宽限期往往不够？
17. 告警设计的原则是什么？
    为什么「GPU 利用率低」不能直接告警？
18. 什么条件下「单次训练失败」才值得告警？
19. `DCGM_FI_PROF_GR_ENGINE_ACTIVE` 和 `DCGM_FI_DEV_GPU_UTIL` 有什么区别？
20. 如何发现「某个节点拖后腿」？最常见的三个原因是什么？
21. 为什么训练该看 MFU 而推理不该？推理该看什么？
22. MFU 40% → 55% 能省多少卡时？这里有没有什么陷阱？
23. Llama-3-8B 在 24 GB 卡上，「7B 权重」之外还剩多少显存给 KV cache？
    这和 PagedAttention 有什么关系？
24. TP 和 PP 的通信特征有什么不同？为什么 PP 更适合跨节点？

---

## 七、边界与未核实项

- **本文没有在多机 GPU 集群上实测**。文中的带宽数字（H100 NVLink 900 GB/s、
  IB 400 Gb/s ≈ 50 GB/s 等）是**标称值**，
  所有时间与通信量的推导都是**按公式算的下界或量级估计**。
  真实值受拓扑、消息大小、拥塞、NUMA 放置影响很大。
- **§1.1 里的具体数字**（70B 模型、64 卡、4096 tokens、27 ms 计算）
  是**构造出来的示例**，用来演示怎么算账，不是任何真实实验。
- **NCCL 的日志格式与行内容在不同版本间会变**。
  文中的「典型行」是示意，**判读方法（通道类型、传输类型、拓扑图）比具体字符串更重要**。
- **NCCL 的环境变量清单不完整**，且**不同版本支持的变量不同**。
  实际调优时请以该版本的官方文档为准。
- **Xid 码的含义查的是 NVIDIA 官方 Xid 错误码表**，
  每个码对应不同的硬件/软件故障 —— **不要凭记忆猜**。
- **本文没有覆盖**：
  Slurm 与 K8s 的选型对比、
  存储系统（Lustre / GPFS / Ceph）对训练吞吐的影响、
  checkpoint 的格式与并行保存、
  多租户的配额与抢占策略设计、
  以及 GPU 虚拟化（vGPU / MIG）—— **MIG 值得单独讲**：
  它把一张物理卡切给多个租户，隔离更硬，但**不能跨实例做集合通信**。
- **「每美元多少 token」的具体算法**随云厂商定价与折扣而变，
  本文给的是**结构**，不是报价。

---

## 参考资料

本文涉及的工具、配置项、指标与算法口径，取自以下官方来源（核对时间：2026-12-06）：

| 事实 | 出处 |
| --- | --- |
| NCCL 集合通信原语（AllReduce / ReduceScatter / AllGather / Broadcast / AllToAll）与通信量公式 | [NCCL 文档 — 概览与集合操作](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/overview.html) |
| NCCL 的 Ring / Tree 算法与 NVLS、CollNet 支持 | [NCCL 文档 — 拓扑与算法选择](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/usage/collectives.html) |
| NCCL 环境变量（`NCCL_DEBUG`、`NCCL_DEBUG_SUBSYS`、`NCCL_DEBUG_FILE`、`NCCL_IB_DISABLE`、`NCCL_P2P_DISABLE`、`NCCL_SHM_DISABLE`、`NCCL_ALGO`、`NCCL_TOPO_FILE`、`NCCL_SOCKET_IFNAME`、`NCCL_IB_HCA`）与诊断用法 | [NCCL 文档 — 环境变量](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/usage/env.html) |
| NCCL 日志的调试子系统（INIT / GRAPH / ENV / ALL）与日志行解读 | [NCCL 文档 — Troubleshooting / Logging](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/troubleshooting.html) |
| `TORCH_NCCL_ASYNC_ERROR_HANDLING` 与分布式超时设置 | [PyTorch 分布式文档 — 环境变量与超时](https://pytorch.org/docs/stable/distributed.html) |
| `py-spy` 的 dump / top 采样无侵入诊断 Python 进程 | [py-spy 文档](https://github.com/benfred/py-spy) |
| GPU Operator 的组件（Driver Manager / Device Plugin / DCGM Exporter / Node Feature Discovery / Container Toolkit）与 Topology Manager | [NVIDIA GPU Operator 文档](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/index.html) |
| Kubernetes Device Plugin 机制与 `nvidia.com/gpu` 资源 | [Kubernetes 文档 — 设备插件](https://kubernetes.io/docs/concepts/extend-kubernetes/compute-storage-net/device-plugins/) |
| Volcano 的 gang 调度与 PodGroup / `minMember` | [Volcano 文档](https://volcano.sh/en/docs/) |
| K8s 的抢占宽限期 `terminationGracePeriodSeconds` | [Kubernetes 文档 — Pod 终止](https://kubernetes.io/docs/concepts/workloads/pods/pod/#termination-of-pods) |
| DCGM 的 exporter 与字段指标（GPU 利用率、显存、温度、功耗、Xid、降频原因、GR_ENGINE_ACTIVE） | [DCGM Exporter 文档](https://github.com/NVIDIA/dcgm-exporter)、[DCGM 文档](https://docs.nvidia.com/datacenter/dcgm/latest/) |
| Xid 错误码的含义与处置 | [NVIDIA Xid 错误码官方文档](https://docs.nvidia.com/deploy/xid-errors/index.html) |
| NVIDIA H100 的 NVLink 带宽、显存带宽与规格 | [NVIDIA H100 产品页规格表](https://www.nvidia.com/en-us/data-center/h100/) |
| InfiniBand / RoCE 的链路速率与 `ibstat` 工具 | [NVIDIA Network 文档 — InfiniBand](https://docs.nvidia.com/networking/display/infinibandpdi) |
| MFU 的定义与训练吞吐指标 | [HuggingFace 性能与效率文档](https://huggingface.co/docs/transformers/main/en/performance_torch) |
| KV cache 的显存计算与 PagedAttention（容量规划里的 KV 账） | [Efficient Memory Management for LLM Serving with PagedAttention (arXiv:2309.01180)](https://arxiv.org/abs/2309.01180) |
| 集合通信为什么是同步屏障、以及并行策略对通信量的影响 | [训练并行与显存优化：把一张卡放不下的模型，切给多张卡](../../L4-training-parallel/training-parallelism-and-memory/index.md) |
| 推理侧的吞吐、TTFT/TPOT 口径与「每美元多少 token」 | [推理优化与调度：让模型答得快、答得起](../../L5-inference-serving/inference-optimization-and-scheduling/index.md) |
