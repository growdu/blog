---
description: "并行网格怎么排：TP / PP / DP / EP 四个度各占哪一维、通信量差几个数量级、带宽口径怎么读、rank 怎么映射成坐标，以及五种常见错配怎么查怎么改。"
---

# 并行网格怎么排：TP / PP / DP / EP 四个度各占哪一维

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。这篇是「算力与系统」合集 L4 系列的第二篇深挖文：把起步文里「TP 放机内、PP 跨机、DP 兜底」这三句话展开成一张能照着排的网格 —— 四个度各自切什么、每步通信量差几个数量级、带宽数字的口径怎么读、rank 怎么映射成坐标、Megatron-LM 与 PyTorch 的参数怎么对应、常见错配怎么查怎么改。通信量与带宽口径取自 Megatron-LM（SC'21）、ZeRO（SC'20）、DeepSeek-V3 三篇论文与 NVIDIA 官方文档；**本文没有在多卡环境实测**，文中的字节数、倍数与百分比是论文报告值或按公式推导，不是实测值。核对时间 2026-12-07。 | 2026-12-07 |

> 本文是「算力与系统」合集 L4 系列的深挖文。同系列：
>
> - [训练并行与显存优化：把一张卡放不下的模型，切给多张卡](../training-parallelism-and-memory/index.md) —— 起步文
> - [流水线并行的气泡账：从 1F1B 到零气泡与 DualPipe](../pipeline-bubble-and-scheduling/index.md) —— 深挖文
> - **并行网格怎么排：TP / PP / DP / EP 四个度各占哪一维** —— **本文**
>
> 相邻阶段：
>
> - [性能分析与算子调优：先说清慢在哪，再动手](../../L3-perf-tuning/perf-analysis-and-kernel-tuning/index.md) —— 上一阶段
> - [推理优化与调度：让模型答得快、答得起](../../L5-inference-serving/inference-optimization-and-scheduling/index.md) —— 下一个阶段

起步文讲完了「模型放不下就切」，给了五条结论：
TP 放机内、PP 跨机、DP 兜底、ZeRO 分片换显存、MoE 上 EP。

这五条都对，但它们没说清**怎么组合**。真到配置一个 128 卡的作业，
要回答的是四个具体问题：每个度取多大、谁占哪一维、rank 怎么排、
排错了会怎样。

这篇把网格当成一个可以算的东西来讲。四个度各自的通信量差几个数量级，
这个差值决定了顺序；顺序决定了 rank 到坐标的映射；
映射错了的表现是性能悬崖，不是报错。

上一篇的气泡公式（`(p−1)/m` 那套）这里不再推导，
需要时只引用结论，细节看[流水线并行的气泡账](../pipeline-bubble-and-scheduling/index.md)。

---

## 一、先把账算清楚：四个度各切什么、发多少

### 1.1 四个度各切什么

| 度 | 切的东西 | 一个 step 里发什么 | 通信落在哪 |
| --- | --- | --- | --- |
| **TP** | 层内权重矩阵（一处按列切、一处按行切） | 每层前向 2 次 all-reduce、反向 2 次 | TP 组内，实践上必须机内 |
| **PP** | 层（沿深度分段） | 相邻阶段点对点传激活与梯度 | 阶段之间，可跨机 |
| **DP** | 数据 batch | 每 step 一次梯度归约 | DP 组内，可跨机 |
| **EP** | MoE 的专家 | 每 MoE 层 dispatch + combine 两次 all-to-all | 机内 + 机间分层 |

这四行是全文的地基。后面所有「为什么这样排」都能回到这张表上：
**切的东西不同，决定了通信的频率、量级和能不能被藏起来。**

### 1.2 通信量量级：四个度差几个数量级

记号：`b` = micro-batch，`s` = 序列长度，`h` = hidden size，
`t` = TP 度，`Ψ` = 该卡持有的参数量。

| 度 | 每卡发多少 | 频率 | 出处 |
| --- | --- | --- | --- |
| TP | 每层 `8·b·s·h·(t−1)/t` 个元素 | 每个 micro-batch、每一层 | Megatron SC'21 口径 |
| PP | 每个阶段边界 `b·s·h` 个元素 | 每个 micro-batch、每个边界 | Megatron SC'21 口径 |
| DP | 每 step `2Ψ` 个元素 | 每个 step 一次 | ZeRO 论文口径 |
| EP | 每 MoE 层每 token 约 `2·k·h` 个元素 | 每个 micro-batch、每 MoE 层 | 按公式推导 |

TP 那一行的来历：每层 4 次 all-reduce，每次搬 `b·s·h` 大小的张量，
环形 all-reduce 每卡搬 `2(t−1)/t` 份，合起来就是 `8·b·s·h·(t−1)/t`。

拿一个具体配置算一下，看差多少（**以下是按公式推导，不是实测**）：

| 配置 | 量 | 值 |
| --- | --- | --- |
| 70B 稠密模型、`h=8192`、`s=8192`、`b=1`、80 层、TP=8 | `b·s·h` | 6.7×10⁷ 元素 ≈ 134 MB（bf16） |
| 同上，TP=8 | 每卡每 micro-batch 的 TP 流量 | 80 层 × 4.7×10⁸ 元素 ≈ **75 GB** |
| 同上，PP=4 | 每卡每 micro-batch 的 PP 流量 | 1 个边界 × 134 MB ≈ **0.13 GB** |
| 同上，TP=8、PP=4 | 每卡每 step 的 DP 流量 | `2Ψ`，`Ψ`=70B/32 ≈ 8.7 GB |

**TP 与 PP 的流量差了五百倍以上**，而且 TP 的通信在每一层的关键路径上，
PP 只在阶段边界发生一次。这个数量级差是第二节全部结论的来源。

### 1.3 每种并行省下哪一项显存

起步文算过四笔账：参数 2 字节、梯度 2 字节、Adam 优化器状态 12 字节、激活另算。
四个度各自除掉的是不同的项：

| 度 | 参数 | 梯度 | 优化器状态 | 激活 |
| --- | --- | --- | --- | --- |
| TP = t | ÷t | ÷t | ÷t | 层内部分 ÷t；配序列并行后整层激活 ÷t |
| PP = p | ÷p | ÷p | ÷p | ÷p（每卡只存自己那几层） |
| DP = d | 不变 | 不变 | 不变 | 不变 |
| EP = e | 专家部分 ÷e | 专家部分 ÷e | 专家部分 ÷e | 不变 |

DP 这一行是关键：**纯 DP 一项显存都不省**。
它的价值有两个 —— 吃掉剩下的卡，以及配合 ZeRO / FSDP 做分片：

| 方案 | 每卡模型状态（不含激活） | 每 step 通信量 |
| --- | --- | --- |
| 纯 DP | `2Ψ + 2Ψ + 12Ψ = 16Ψ` | `2Ψ` |
| ZeRO-1 | `2Ψ + 2Ψ + 12Ψ/d` | `2Ψ` |
| ZeRO-2 | `2Ψ + 2Ψ/d + 12Ψ/d` | `2Ψ` |
| ZeRO-3 | `16Ψ/d` | `3Ψ`（1.5 倍） |

（通信量那两列是 ZeRO 论文 §7 的口径：ZeRO-1/2 与基线 DP 相同，ZeRO-3 是 1.5 倍。）

### 1.4 这张表怎么读

三条读法：

1. **显存是乘法**。TP、PP、EP 各除一次，ZeRO 再除一次，
   四个因子相乘才是每卡真实的模型状态。
2. **通信频率差三个数量级**。TP 每层每 micro-batch 都发，
   DP 每 step 才发一次。频率高的那个必须配最快的链路。
3. **DP 是唯一不省显存的度**。所以排网格时 DP 永远排最后 ——
   前面三个度把模型切到能跑，剩下的卡才归 DP。

---

## 二、拓扑约束：带宽口径决定谁留在机内

### 2.1 三个带宽数字，先说清口径

| 链路 | 数值 | 口径 | 出处 |
| --- | --- | --- | --- |
| H100 SXM5 NVLink 4.0 | 900 GB/s | 双向聚合（18 条链路 × 50 GB/s）；单向 450 GB/s | NVIDIA Hopper Tuning Guide |
| A100 NVLink 3.0 | 600 GB/s | 双向聚合（12 条链路） | 同上 |
| H100 PCIe Gen5 x16 | 128 GB/s | 双向；单向 64 GB/s | NVIDIA H100 产品页 / Hopper 架构文章 |
| InfiniBand NDR 单端口 | 50 GB/s | 单向线速（400 Gb/s ÷ 8），实测略低 | NVIDIA Quantum-2 产品页 |
| DeepSeek-V3 集群自述 | NVLink 160 GB/s 对 IB 50 GB/s | 报告自己的口径，约 3.2 倍 | DeepSeek-V3 技术报告 §3.2.2 |

**读这张表最容易犯的错是把 900 GB/s 和 50 GB/s 直接相除。**
前者是双向聚合，后者是单向。换成同一口径（都取单向）：
450 GB/s 对 50 GB/s，约 9 倍。差一个数量级，但远不到「18 倍」。

### 2.2 为什么 TP 组必须留在 NVLink 域内

三个理由叠在一起：

- **量大**。§1.2 算过：TP=8、70B、`s=8192` 时每卡每 micro-batch 约 75 GB
  （按公式推导）。这条流量搬到 50 GB/s 的 IB 上，一个 micro-batch 要一秒多。
- **频率高**。每层 4 次，一个 80 层的模型就是 320 次集合通信，
  每次都卡在关键路径上，只能部分与计算重叠。
- **延迟敏感**。all-reduce 要等所有卡到齐，组里只要有一张卡慢，整组都等。

Megatron SC'21 论文把这条写成了它的第一个 takeaway：

> tensor model parallelism should generally be used up to degree *g*
> when using *g*-GPU servers, and then pipeline model parallelism can be
> used to scale up to larger models across servers.

同一篇论文还报告：**次优的 (t, p) 组合最多会掉 2 倍吞吐**，
即使机间链路带宽很高。这是论文报告值。

### 2.3 PP 与 DP 为什么可以跨机

PP 和 DP 的通信都有两个 TP 没有的性质：量小、或者能重叠。

PP 只在阶段边界传激活，量级是 `b·s·h`，比 TP 小五百倍以上；
而且是点对点，不需要等齐一组卡。DP 每 step 才归约一次，
梯度归约可以挂在反向传播的尾巴上，和计算重叠（Megatron 的
`--overlap-grad-reduce` 就是干这个）。

论文给了一组实测数字来支撑这个判断（**论文报告值**）：
1T 参数的 GPT 在 3072 张 A100 上训练时，
流水线阶段间点对点通信的有效对分带宽是 **892 GB/s**，
DP 组 all-reduce 的有效对分带宽是 **13 TB/s**（论文原文取整到这个数；
部分二手资料写成 12.9 TB/s）。

换句话说，在那个规模下，跨机链路既没被 PP 也没被 DP 打满。
PP 与 DP 的跨机通信是**有余量**的，TP 的没有。

### 2.4 EP 的 all-to-all 为什么要分层

EP 的通信是 all-to-all：每个 token 按路由结果被送到持有对应专家的卡上，
算完再送回来。它有两个麻烦：

- **量随 top-k 线性增长**，而且每个 MoE 层要发两次（dispatch 与 combine）；
- **路由不均时各卡负载差很多**，有的卡收到 100 个 token，有的收到 10 个。

DeepSeek-V3 的做法是按机内 / 机间把 all-to-all 拆成两段：

```
token 路由结果 → 目标节点（最多 4 个）
   ↓ 第一段：走 IB，送到目标节点上「同 in-node index」的那张卡
   ↓ 第二段：走 NVLink，转发到真正持有专家的那张卡
   ↓ 算完原路返回，IB 与 NVLink 两段重叠
```

报告的口径：限制每个 token 最多被派发到 **4 个节点**，
这样「实际只选 8 个路由专家，但按同样的通信代价最多可以扩到 13 个
（4 个节点 × 每节点约 3.2 个专家）」。

一般原则：**EP 组尽量铺满机内**（例如 EP = 8 × 节点数），
让 all-to-all 的绝大部分字节落在 NVLink 上，IB 只走跨节点的残余。

这条约束正在被硬件改写。机柜级 NVLink 已经在把「一个 NVLink 域」
从 8 张卡扩到一整柜 —— NVIDIA GB200 NVL72 把 72 张卡放进同一个域
（官方产品页给的是 130 TB/s 聚合带宽）。这时 TP 的度可以超过 8，
但域外的流量仍然掉回 IB / 以太网量级，**「每层都要通信的度优先放域内」这条没变**。

---

## 三、网格怎么排：rank 到坐标的映射

### 3.1 网格是什么，顺序怎么定

一张网格就是把 `world_size` 个 rank 排成 N 维数组，每一维对应一个并行度。
一个 process group 就是「固定其它维，沿某一维取一行」。

关键的自由度只有一个：**order** —— 哪个维变化最快。

下面是讲义式伪代码，说明 order 字符串怎么决定坐标与进程组
（不是某个框架的真实实现）：

```python
# 讲义式伪代码：order 从左到右 = 从变化最快到变化最慢
def coords(rank, order, sizes):
    out, r = {}, rank
    for dim in order:              # 最左的维 stride = 1
        out[dim] = r % sizes[dim]
        r //= sizes[dim]
    return out

def group_of(rank, dim, order, sizes):
    stride = 1
    for d in order[: order.index(dim)]:
        stride *= sizes[d]         # 左边那些维的乘积
    return [rank + i * stride for i in range(sizes[dim])]
```

Megatron-Core 的 `initialize_model_parallel` 默认 `order="tp-cp-ep-dp-pp"`，
也就是 **TP 最内、DP 居中、PP 最外**。

Megatron-LM 的 `--use-tp-pp-dp-mapping` 会把它换成 `tp-cp-ep-pp-dp`，
即 **TP 最内、PP 居中、DP 最外** —— 这是 Llama 3 那种 FSDP 在最外的排法。

所以「TP 最内」是共识；PP 与 DP 谁在外面，有两种流派。

### 3.2 为什么是这个顺序

**TP 必须在最内**，理由是硬的：`torchrun` 按节点连续编号，
一台 8 卡机器上的 rank 就是连续的 8 个。
TP=8 且 TP 在最内时，一个 TP 组恰好是一台机器 —— 天然落在 NVLink 域内。

把 TP 挪到中间或最外，TP 组就会跨节点，§2.2 那三个理由立刻全部生效。

**DP 与 PP 谁最外**，两种流派各有道理：

| 排法 | 谁最外 | 好处 | 适合 |
| --- | --- | --- | --- |
| `tp-cp-ep-dp-pp`（默认） | PP | 流水线相邻阶段距离近，点对点延迟低 | 纯 DP + 分布式优化器 |
| `tp-cp-ep-pp-dp` | DP | FSDP / ZeRO-3 的参数 all-gather 组更大更整齐 | FSDP2、ZeRO-3 |

DP 每 step 的通信量（`2Ψ`）比 PP（`b·s·h`）大得多，
但 DP 的归约能与反向重叠，PP 的点对点延迟直接进流水线的节拍。
两者谁放外面都不算错，**按你用的分片方案选**。

### 3.3 一个具体的映射：TP=8 / PP=4 / DP=4，共 128 卡

设 16 台 8 卡机器，CP=EP=1，order 取 `tp-dp-pp`。
那么 `rank = tp + 8·dp + 32·pp`，节点号 = `rank // 8 = dp + 4·pp`。

| pp | dp | ranks | 节点 | 管什么 |
| --- | --- | --- | --- | --- |
| 0 | 0 | 0–7 | 0 | 第 0–19 层，dp 副本 0 |
| 0 | 1 | 8–15 | 1 | 第 0–19 层，dp 副本 1 |
| 0 | 2 | 16–23 | 2 | 第 0–19 层，dp 副本 2 |
| 0 | 3 | 24–31 | 3 | 第 0–19 层，dp 副本 3 |
| 1 | 0 | 32–39 | 4 | 第 20–39 层，dp 副本 0 |
| … | … | … | … | … |
| 3 | 3 | 120–127 | 15 | 第 60–79 层，dp 副本 3 |

三个进程组各自落在哪里：

```
TP 组（pp=0, dp=0）：rank 0,1,2,3,4,5,6,7      → 全在节点 0，NVLink
DP 组（pp=0, tp=0）：rank 0, 8, 16, 24          → 节点 0/1/2/3，跨 4 台
PP 组（dp=0, tp=0）：rank 0, 32, 64, 96         → 节点 0/4/8/12，跨 4 台

节点 0        节点 1        节点 2        节点 3
[T0..T7]     [T0..T7]     [T0..T7]     [T0..T7]   ← PP 阶段 0
 dp0          dp1          dp2          dp3
   └──────────── DP 组（pp=0, tp=0）──────────┘
节点 4        节点 5        节点 6        节点 7
[T0..T7]     [T0..T7]     [T0..T7]     [T0..T7]   ← PP 阶段 1
   ↑
   └─ PP 组（dp=0, tp=0）从节点 0 跳到节点 4
```

**每个 PP 阶段占 4 台机器 = 32 张卡 = DP4 × TP8。**
这个「一个阶段正好是若干整机」的整齐性不是巧合，它是 TP 最内带来的直接结果。

### 3.4 Megatron-LM 的参数怎么对应

| 参数 | 对应网格的哪一维 |
| --- | --- |
| `--tensor-model-parallel-size` | TP |
| `--pipeline-model-parallel-size` | PP |
| `--context-parallel-size` | CP |
| `--expert-model-parallel-size` | EP（**细分 DP**，不是新增一维） |
| `--expert-tensor-parallel-size` | ETP（专家层的 TP，默认等于 TP） |
| `--sequence-parallel` | 不新增维，与 TP 共用同一个组 |
| `--num-layers-per-virtual-pipeline-stage` | 不新增维，把每个阶段再交错切成 v 段 |
| `--use-tp-pp-dp-mapping` | 换 order 字符串 |

两个容易搞错的口径：

- **`world_size = TP × PP × CP × DP`**。EP 不是乘上去的，
  它细分 DP：`TP × DP = ETP × EP × EDP`。
- 序列并行和交错流水线**都不改变网格形状**，只改变每个维度内部怎么算。

下面是讲义式的启动片段，用 128 卡跑 TP8 × PP4 × DP4（参数名取自官方文档，
具体默认值随版本变化）：

```bash
# 讲义式片段：16 台 8 卡机器，共 128 卡
torchrun --nproc-per-node=8 --nnodes=16 pretrain_gpt.py \
  --tensor-model-parallel-size 8 \
  --pipeline-model-parallel-size 4 \
  --context-parallel-size 1 \
  --sequence-parallel \
  --num-layers-per-virtual-pipeline-stage 2 \
  --micro-batch-size 1 \
  --global-batch-size 512
```

算出来的 DP = 128 ÷ (8 × 4 × 1) = 4，
micro-batch 数 = 512 ÷ (1 × 4) = 128。这个 128 远大于 PP=4，气泡占比很低
（公式见[上一篇](../pipeline-bubble-and-scheduling/index.md)）。

### 3.5 DeepSeek-V3 的网格：PP=16 / EP=64 / ZeRO-1 / TP=1

V3 的配置是 2048 张 H800、**PP=16、EP=64（跨 8 个节点）、ZeRO-1、TP=1**。
这是一份技术报告给的口径，不是本文推的。

三个值得拆开看的选择：

- **TP=1**。报告没有单独解释为什么不用 TP。下面这段是本文的推断：
  V3 是细粒度 MoE（256 个路由专家，每 token 激活 8 个），
  EP=64 已经把专家层切到 64 份，再叠 TP 只会让 dispatch 之后多一层 all-reduce；
  而 V3 的计算与通信接近 1:1，气泡和通信必须一起压（用的是 DualPipe），
  再加一层每层 all-reduce 会让重叠更难做。
- **EP=64 跨 8 个节点**。配合 §2.4 的分层 all-to-all：
  每个 token 最多去 4 个节点，IB 段与 NVLink 段重叠。
- **ZeRO-1 而不是 ZeRO-3**。EP 已经把专家参数切得很碎，
  剩下要分片的主要是共享部分与优化器状态；
  ZeRO-1 的通信量是 `2Ψ`，ZeRO-3 是 `3Ψ`，选便宜的那个。

### 3.6 PyTorch 的 device mesh 写法

PyTorch 侧把同一件事做成了 `DeviceMesh`（下面是讲义式写法）：

```python
# 讲义式写法：三维网格，最后一维是 TP（组内 rank 相邻）
from torch.distributed.device_mesh import init_device_mesh

mesh = init_device_mesh("cuda", (4, 4, 8), mesh_dim_names=("dp", "pp", "tp"))
tp_group = mesh.get_group("tp")   # 沿最后一维取一行 → 机内
dp_mesh = mesh["dp"]              # 给 fully_shard 用：只留 DP 那一维
```

三条来自官方文档的约束：

- `init_device_mesh` 会为**每个维度**建 process group，
  `mesh_shape` 的乘积必须等于 world_size；
- 所有 rank 传的 `mesh_shape` 与 `mesh_dim_names` 必须一致，不一致会静默挂住；
- PyTorch 官方的 TP 教程用的是二维 `(dp, tp)`：TP 在最后一维，
  FSDP2 只拿 dp 那个子网格。

排序规则与 Megatron 的 order 字符串是同一件事 —— 只是 PyTorch 用数组下标表达，
Megatron 用字符串表达。

---

## 四、常见错配：症状、怎么查、怎么改

### 4.1 TP 组跨了节点或跨了 NUMA

**症状**：MFU 掉到 20–30%，nsys 里 all-reduce 的时间占比很高，
而且降低 micro-batch 也不见好转。

**怎么查**：把每个 rank 的主机名和 PCI bus id 打出来，看一个 TP 组是否落在同一台机器；
用 `nvidia-smi topo -m` 看机内 GPU 之间是 NVL 还是 SYS；
在 TP 组内跑 `nccl-tests` 的 `all_reduce_perf`，和标称带宽比。

**怎么改**：TP ≤ 一个 NVLink 域里的卡数。
如果机器是 PCIe 卡或 NVLink 只覆盖部分卡，就别开 TP，
改用 PP + ZeRO，或者干脆换机器。

### 4.2 PP 切分不均

**症状**：气泡比 `(p−1)/m` 算出来的大得多；或者某个阶段先 OOM，
而其它阶段显存还很空。

**怎么查**：打开框架的分阶段计时（Megatron 的 `--timing-log-level`），
把每个阶段的 `t_f`、`t_b` 单独打出来比。
`(p−1)/m` 那套公式假设各阶段耗时相等，真实模型里首尾阶段要多算 embedding 与 loss。

**怎么改**：用 `--account-for-embedding-in-pipeline-split` 与
`--account-for-loss-in-pipeline-split` 把首尾开销摊开；
或者用 `--num-layers-per-virtual-pipeline-stage` 开交错式调度，
让每张卡拿多段不连续的层（代价是通信量乘 v，见上一篇）。

### 4.3 DP 与 ZeRO stage 的显存账算错

**症状**：以为开了 ZeRO-1 就够，跑起来 OOM；
或者显存还宽裕却上了 ZeRO-3，吞吐掉了。

**怎么查**：把 Ψ 换成**该卡实际持有的参数量**，再查 §1.3 那张表。
常见错误是拿全模型参数去算，忘了 TP 与 PP 已经除过了。

**怎么改**：先按 `16Ψ/t/p` 估每卡模型状态，再按激活与通信缓冲留余量。
`ZeRO-2` 往往是性价比最高的一档；`ZeRO-3` 通信量是 1.5 倍，
只在显存真的放不下时再上。

### 4.4 EP 与 TP 叠加把通信放大

**症状**：MoE 层的 all-to-all 和 all-reduce 同时打满，
显存却没省多少。

**怎么查**：确认专家层用的 ETP 是不是等于 TP。EP 组与 ETP 组是两套正交的组，
ETP>1 时每个专家还要再切 t 份，dispatch 之后还要在 ETP 组内做 all-reduce。

**怎么改**：细粒度 MoE 把 ETP 设成 1（Megatron-Core 的 MoE 文档推荐这一档），
把省下的那一维让给 EP；同时 `--sequence-parallel` 要打开 ——
官方文档写明 EP 与 TP 组合时必须开序列并行。

### 4.5 全局 batch 的关系搞错

**症状**：改了 TP 或 PP 之后 loss 曲线突然变差；或者流水线填不满。

**怎么查**：`global_batch_size = micro_batch_size × DP × micro-batch 数`。
改并行度会改 DP，DP 变了而另外两项没跟着改，全局 batch 就悄悄变了，
学习率却没跟着调。

**怎么改**：显式给 `--global-batch-size`，让框架自己反推 micro-batch 数；
启动后核对日志里打印的 DP 与 micro-batch 数。
micro-batch 数必须 ≥ PP 度，否则流水线填不满。

---

## 五、怎么算你自己的网格

### 5.1 四步法

1. **算每卡的模型状态**。`Ψ_local = Ψ ÷ (TP × PP)`，专家另按 EP 算，
   代入 §1.3 的表，得到每卡不含激活的字节数。
2. **定 TP**。TP ≤ 一个 NVLink 域里的卡数（8 卡 SXM 机器就是 8）。
   单层放不下才用 TP，放得下就别用。
3. **定 PP**。TP 补完还装不下，就用 PP 补。
   PP 会带气泡，`micro-batch 数` 要远大于 PP 度。
4. **DP 兜底**。剩下的卡全给 DP，再按显存选 ZeRO stage。

判据：**TP 组跨机了就是排错了**；气泡占比超过 20% 就该动调度。

### 5.2 决策表

| 情况 | 建议 |
| --- | --- |
| 单卡装得下 | 纯 DP + ZeRO-1/2，别排网格 |
| 单层放不下 | TP = 机内卡数，配序列并行 |
| 单层放得下、整体放不下 | TP（机内） × PP（跨机） |
| MoE 模型 | EP 优先铺满机内，ETP=1 |
| 显存极紧、卡很多 | ZeRO-3 / FSDP `FULL_SHARD`，接受 1.5 倍通信量 |
| 用 FSDP2 | DP 放最外（对应 `--use-tp-pp-dp-mapping`） |
| 小集群（≤ 16 卡） | TP + DP 两个度就够，PP 的气泡不划算 |

### 5.3 什么时候不值得排网格

三种情况下，把网格排细是负收益：

- **模型本来就装得下**。纯 DP 加 ZeRO-2 的实现最简单、最好查，
  多开一个度就多一类故障模式。
- **卡数很少**。16 张卡开 TP4 × PP2 × DP2，三个度全有，
  收益抵不过气泡和组管理的复杂度。
- **你的瓶颈不在通信**。数据加载慢、kernel 没调好、激活检查点开多了，
  这些先治，否则排网格只是在错误的基础上做优化。

一句话判据：**先看 MFU 和通信时间占比，再决定要不要动网格。**

---

## 六、自测

1. TP、PP、DP、EP 各自切的是什么？各自省下哪一项显存？
2. TP 每层发几次 all-reduce？为什么 Megatron 论文把它算成 `8·b·s·h·(t−1)/t`？
3. 为什么「900 GB/s 的 NVLink 比 50 GB/s 的 IB 快 18 倍」这句话是错的？
   正确的倍数是多少？
4. TP 为什么必须留在 NVLink 域内？PP 和 DP 为什么可以跨机？
5. DeepSeek-V3 为什么要限制每个 token 最多去 4 个节点？
   它的 all-to-all 分成哪两段？
6. Megatron 默认的 order 是什么？`--use-tp-pp-dp-mapping` 改了什么？
7. TP=8、PP=4、DP=4、128 卡，rank 37 的 `(pp, dp, tp)` 坐标是什么？
   它在第几台机器上？和它同属一个 PP 组的另外三个 rank 是谁？
8. EP 是网格里新增的一维吗？`world_size` 的正确算式是什么？
9. 序列并行与交错式流水线会不会改变网格形状？
10. 全局 batch 怎么由 micro-batch、DP、micro-batch 数算出来？
    改 TP 之后为什么容易把全局 batch 弄错？

---

## 七、边界与未核实项

- **本文没有在多卡环境实测**。§1.2 的字节数（75 GB / 0.13 GB / 8.7 GB）
  与 §1.4 的倍数是**按公式推导**的量级估计，不含通信缓冲、碎片与框架开销。
- **带宽口径混用是常见错误**。NVLink 的 900 GB/s 是双向聚合，
  IB NDR 的 50 GB/s 是单向线速；H100 PCIe Gen5 的 128 GB/s 是双向。
  引用时必须写清方向。
- **H800 的 NVLink 规格没有 NVIDIA 官方数据表**。
  第三方普遍写 400 GB/s 双向，但本文只引用了 DeepSeek-V3 报告自述的
  160 GB/s（NVLink）对 50 GB/s（IB）这一组数，其余未采信。
- **Megatron 的 world_size 口径有两处不一致**：NVIDIA 文档写
  `TP × PP × CP × EP × DP`，而 Megatron-LM 的实际计算是 `TP × PP × CP × DP`
  （EP 细分 DP）。**本文采信后者，但没能读到源码逐行核对，标为待核实**；
  `order` 字符串与 `--use-tp-pp-dp-mapping` 的行为同样随版本变化，
  以当前版本的官方文档为准。
- **DeepSeek-V3 为什么用 TP=1，报告没有给出解释**，§3.5 里那段是本文的推断。
- **「次优的 (t, p) 组合最多掉 2 倍吞吐」「892 GB/s / 13 TB/s」是论文报告值**，
  实验规模是 3072 张 A100，不能直接外推到别的集群。
- **EP 的 all-to-all 通信量（`2·k·h`）是按公式推导的量级**，不是实测值；
  真实值还受路由不均衡与 token 丢弃策略影响。
- **本文没有覆盖**：上下文并行（CP）怎么排、专家负载均衡（EPLB）、
  分布式 checkpoint 与容错、以及推理侧的并行网格（那属于下一阶段）。

---

## 八、参考资料

本文涉及的通信量、带宽与框架口径，取自以下来源（核对时间：2026-12-07）：

| 事实 | 出处 |
| --- | --- |
| TP 每层前向 2 次、反向 2 次 all-reduce；每层每设备每 micro-batch `8·b·s·h·(t−1)/t`；PP 相邻阶段每 micro-batch 每方向 `b·s·h`；Takeaway #1「TP 用到单机卡数为止，跨机用 PP」；次优 (t,p) 最多掉 2 倍吞吐；3072 张 A100 上 PP 点对点有效对分带宽 892 GB/s、DP all-reduce 13 TB/s；scatter/gather 把跨阶段 IB 流量从 `b·s·h` 降到 `b·s·h/t` | [Efficient Large-Scale Language Model Training on GPU Clusters Using Megatron-LM（arXiv:2104.04473）](https://arxiv.org/abs/2104.04473) |
| 基线 DP 每 step 通信量 `2Ψ`；ZeRO-1 / ZeRO-2 与基线相同；ZeRO-3 为 `3Ψ`（1.5 倍） | [ZeRO: Memory Optimizations Toward Training Trillion Parameter Models（arXiv:1910.02054）](https://arxiv.org/abs/1910.02054) |
| 671B MoE 在 2048 张 H800 上 PP=16 / EP=64 / ZeRO-1 / TP=1；NVLink 160 GB/s 对 IB 50 GB/s（约 3.2 倍）；每个 token 最多派发到 4 个节点；8 个路由专家可扩到最多 13 个而通信代价不变 | [DeepSeek-V3 技术报告（arXiv:2412.19437）](https://arxiv.org/abs/2412.19437) |
| Megatron 式 TP 的 4 次 all-reduce 与 `f` / `g` 共轭算子 | [Megatron-LM: Training Multi-Billion Parameter Language Models Using Model Parallelism（arXiv:1909.08053）](https://arxiv.org/abs/1909.08053) |
| 序列并行用 all-gather + reduce-scatter 替换 all-reduce，通信总量与 TP 相同；激活显存 `sbh(34/t + 5as/(ht))` | [Reducing Activation Recomputation in Large Transformer Models（arXiv:2205.05198）](https://arxiv.org/abs/2205.05198) |
| H100 NVLink 4.0：18 条链路、每条 50 GB/s 双向、合计 900 GB/s 双向；A100 为 12 条链路 600 GB/s 双向 | [NVIDIA Hopper Tuning Guide](https://docs.nvidia.com/cuda/hopper-tuning-guide/index.html) |
| H100 SXM 的 NVLink 900 GB/s 与 PCIe Gen5 128 GB/s 规格 | [NVIDIA H100 产品页](https://www.nvidia.com/en-us/data-center/h100/) |
| InfiniBand NDR 每端口 400 Gb/s（单向 50 GB/s） | [NVIDIA Quantum-2 InfiniBand 平台](https://www.nvidia.com/en-us/networking/quantum2/) |
| GB200 NVL72 的 72 卡 NVLink 域与 130 TB/s 聚合带宽 | [NVIDIA GB200 NVL72 产品页](https://www.nvidia.com/en-us/data-center/gb200-nvl72/) |
| `--tensor-model-parallel-size` / `--pipeline-model-parallel-size` / `--context-parallel-size` / `--expert-model-parallel-size` / `--expert-tensor-parallel-size` / `--sequence-parallel` / `--num-layers-per-virtual-pipeline-stage` / `--use-tp-pp-dp-mapping` 的语义；EP 与 TP 组合必须开序列并行 | [Megatron-Core Parallelism Strategies Guide](https://docs.nvidia.com/megatron-core/developer-guide/latest/user-guide/parallelism-guide.html)、[NVIDIA Megatron-LM 仓库](https://github.com/NVIDIA/Megatron-LM) |
| `init_device_mesh` 的 `mesh_shape` / `mesh_dim_names`、每个维度建一个 process group、参数必须全 rank 一致 | [PyTorch — DeviceMesh 文档](https://pytorch.org/docs/stable/distributed.html) |
| FSDP2 与 TP 的二维网格（TP 在最后一维、FSDP 只用 dp 子网格） | [PyTorch — Tensor Parallel 教程](https://pytorch.org/tutorials/intermediate/TP_tutorial.html) |
| 上一篇的气泡公式 `(p−1)/m`、交错式 `(p−1)/(v·m)`、DualPipe 的代价 | [流水线并行的气泡账：从 1F1B 到零气泡与 DualPipe](../pipeline-bubble-and-scheduling/index.md) |
| 起步文的显存四笔账（参数 / 梯度 / 优化器状态 / 激活）与五种并行各自切什么 | [训练并行与显存优化：把一张卡放不下的模型，切给多张卡](../training-parallelism-and-memory/index.md) |

排网格这件事，训练和推理用的是同一套度，只是约束不同：
训练看气泡与吞吐，推理看延迟与 KV 缓存。

**下一篇看** [推理优化与调度：让模型答得快、答得起](../../L5-inference-serving/inference-optimization-and-scheduling/index.md) ——
同一张网格放到推理侧，TP 为什么还是最内那一维，以及它和 PagedAttention 的 KV 缓存怎么配合。
