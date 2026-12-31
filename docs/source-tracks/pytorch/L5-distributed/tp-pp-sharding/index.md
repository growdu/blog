---
description: "模型放不下单卡之后的两种切法：张量并行把一层内的矩阵切开（Colwise/Rowwise 与两次集合通信）、流水线并行把层与层串起来（stage、microbatch 与 1F1B 调度）——各自的通信账与气泡代价。按本机源码树逐字核验。"
difficulty: 4
---

# 张量并行与流水线并行：两种切法

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 基于 PyTorch trunk 源码（本机 `/work/ai/cwork/pytorch`，`version.txt` = 2.17.0a0，commit `6dfe25f39f8`，2026-12-04；文中引用的行号与代码块全部按这棵树核验）拆两种并行策略：张量并行（DTensor 的 Colwise/Rowwise 切法与通信时机）、流水线并行（stage、microbatch 与 1F1B 调度）——各自的通信账、气泡代价与混合使用的边界 | 2026-12-14 |

```python
# 张量并行：一层内的矩阵切开
tp_model = parallelize_module(
    mlp, mesh["tp"], {"fc1": ColwiseParallel(), "fc2": RowwiseParallel()}
)

# 流水线并行：层与层之间切开
stage = build_stage(truncated_model, num_stages=4, ...)
schedule = Schedule1F1B(stage, n_microbatches=8)
```

[DDP 那篇](./ddp-buckets-hooks-overlay/index.md)解决了「算得快」，
没解决「放得下」：DDP 是**复制**——每个 rank 抱着整个模型。模型
长到单卡显存放不下时，复制路线到头，只剩切分。

切法沿两个正交的维度：**张量并行**（TP）把一层内部的权重矩阵
切开，每张卡算这一层的一角；**流水线并行**（PP）把层与层切开，
每张卡承包连续的一段。这篇文章拆两种切法的机制、通信账与代价。

本文假设你读过本系列前两篇（集合通信的流程、DDP 的桶）；矩阵
乘法 `Y = XA` 的形状记号随文解释。

---

## 一、切分维度：DeviceMesh 是切分的账本

两种切法可以叠用——8 卡可以是「2 路 TP × 4 路 PP」。

描述「哪些卡属于哪一路」的对象是 DeviceMesh
（`torch/distributed/tensor/device_mesh.py` 的 `DeviceMesh`）：
一个多维的卡编号阵列，每一维对应一种并行。`mesh["tp"]` 取出
张量并行子组，`mesh["pp"]` 取出流水线子组——策略写在 mesh 的
维度里，不散落在模型代码里。

```mermaid
flowchart TB
    subgraph M["DeviceMesh（8 卡 = 2×4）"]
        direction LR
        subgraph PP0["pp 组 0（第 1 段层）"]
            T00["卡 0<br/>tp 组 0"] --- T01["卡 1<br/>tp 组 1"]
        end
        subgraph PP1["pp 组 1（第 2 段层）"]
            T10["卡 2"] --- T11["卡 3"]
        end
        subgraph PP2["pp 组 2（第 3 段层）"]
            T20["卡 4"] --- T21["卡 5"]
        end
        subgraph PP3["pp 组 3（第 4 段层）"]
            T30["卡 6"] --- T31["卡 7"]
        end
    end
    PP0 -->|激活| PP1 -->|激活| PP2 -->|激活| PP3
```

---

## 二、张量并行：一层内的切法

以最简单的 MLP 为例：`Y = XA·B`（先乘 `A` 再乘 `B`）。TP 的
切法是配对的——**`A` 按列切（Colwise），`B` 按行切（Rowwise）**：

- `A` 按列切成 `[A₁|A₂]`，每卡算 `XAᵢ`——形状对得上，
  结果 `Y` 也被「按列切开」，每卡只持有**部分和**（数学上
  `Y = XA₁ + XA₂`，各卡手里的是其中一项）；
- `B` 按行切成 `[B₁; B₂]`，吃上一步自己那列的部分结果——
  乘完恰好把部分和凑齐，**差一次求和**。

那次求和就是集合通信。PyTorch 的 `parallel/style.py` 把这个
时机写在注释里（`torch/distributed/tensor/parallel/style.py:_prepare_output_fn`）：

```python
# torch/distributed/tensor/parallel/style.py:293-301
    @staticmethod
    def _prepare_output_fn(output_layouts, use_local_output, mod, outputs, device_mesh):
        # Rowwise sharding produces partial output, depending on output layouts:
        # 1. to replicate -> allreduce
        # 2. to shard -> reduce_scatter
        if outputs.placements != output_layouts:
            outputs = outputs.redistribute(placements=output_layouts, async_op=True)
        # back to local tensor if use_local_output is True
        return outputs.to_local() if use_local_output else outputs
```

「Rowwise 的输出是部分和（partial），按你要的布局补一次集合」：
想要完整副本就 `all_reduce`（[上一篇](./all-reduce-journey/index.md)
的老朋友）；下一层紧接着要切分输入就 `reduce_scatter`（求和
顺手按维切好，少搬一半数据）。

两个类的分工在 docstring 里说成一句话
（`torch/distributed/tensor/parallel/style.py:ColwiseParallel`）：

```python
# torch/distributed/tensor/parallel/style.py:46-50
class ColwiseParallel(ParallelStyle):
    """
    Partition a compatible nn.Module in a column-wise fashion. Currently supports nn.Linear and nn.Embedding.
    Users can compose it together with RowwiseParallel to achieve the sharding of more complicated modules.
    (i.e. MLP, Attention)
```

通信账随之清楚：**每过一个 MLP 块，付一次集合通信**（块内两次
矩阵乘只有第二次的输出需要汇总）。

72 层的模型 × 每 block 至少两次 attention/MLP 集合——TP 的
通信是**高频小额**，这正是它通常只放在机器内（NVLink 互联的卡
之间）的原因：同一层的卡每一步都要说话，必须快。

---

## 三、流水线并行：层间怎么串

PP 不动单层的数学，把**层序列**切开：第 0..11 层在卡 0，
12..23 在卡 1……每段叫一个 **stage**（`torch/distributed/pipelining/stage.py:_PipelineStageBase`
）。相邻 stage 之间只传激活值——
通信量是「batch × 序列 × 隐层」的一个激活张量，**低频大额**，
跨机器也扛得住。

朴素流水线有个致命浪费：卡 0 跑完它的段，卡 1 才开算，卡 0
干等——等所有前向跑完，反向又倒序等回来，**大部分时间在空转
（气泡，bubble）**。两个解法都靠**把 batch 切成 microbatch**：

- **GPipe**：所有 microbatch 的前向全跑完，再统一反向——前向
  气泡消了，反向开头仍有一段；
- **1F1B**：稳态下每个 stage 交替「一次前向、一次反向」——
  反向早早开始，气泡只剩启动/收尾的斜坡。

PyTorch 的 `Schedule1F1B` 自述（`torch/distributed/pipelining/schedules.py:Schedule1F1B`）
与其硬约束：

```python
# torch/distributed/pipelining/schedules.py:1502-1517
class Schedule1F1B(PipelineScheduleSingle):
    """
    The 1F1B schedule.
    Will perform one forward and one backward on the microbatches in steady state.
    """
    def __init__(
        self,
        stage: _PipelineStageBase,
        n_microbatches: int,
        loss_fn: Callable | None = None,
        args_chunk_spec: tuple[TensorChunkSpec, ...] | None = None,
        kwargs_chunk_spec: dict[str, TensorChunkSpec] | None = None,
        output_merge_spec: dict[str, Any] | tuple[Any] | None = None,
        scale_grads: bool = True,
    ):
```

构造尾部有一个检查（`torch/distributed/pipelining/schedules.py:n_microbatches`）：
`n_microbatches` 不得小于 stage 数。

约束背后的几何：1F1B 稳态要求每个 stage 手里始终有一个「正在做
反向的 microbatch」，链上最后一个 stage 是反向的起点——
microbatch 数少于 stage 数时，前面的 stage 会断粮。microbatch
越多气泡占比越小，但每个 microbatch 也有固定开销，实践中取
「远大于 stage 数」的平衡点。

stage 间传激活走点对点 send/recv（`torch/distributed/pipelining/_p2p.py`）
——不是集合通信，是[架构地图](../../L1-overview/pytorch-architecture-map/index.md)
4.7 节那句「点到点通信是两个人的事」的用武之地。

```mermaid
sequenceDiagram
    participant S0 as stage 0
    participant S1 as stage 1
    Note over S0,S1: 4 microbatches 的 1F1B 稳态
    S0->>S1: F0 的激活
    S0->>S1: F1 的激活
    S0->>S0: F2 前向
    S1->>S1: B0 反向（第一个反向）
    S0->>S1: F3 的激活
    S1->>S0: B0 的梯度
    S0->>S0: B1 反向
    Note over S0,S1: 稳态：两边始终 1F1B 交替，气泡只在两端
```

---

## 四、两把刀的边界与代价

| 维度 | 张量并行 | 流水线并行 |
| --- | --- | --- |
| 切什么 | 层内的权重矩阵 | 层序列 |
| 通信频率 | **每层两次**，高频小额 | 层间传激活，低频大额 |
| 通信对象 | 同 TP 组的卡（要求快互联） | 相邻 stage（可跨机） |
| 代价 | 每层的集合通信 | 气泡（空转时间） |
| 减负手段 | `reduce_scatter` 代替 `all_reduce` | 加 microbatch 数 |

正交性是设计的核心：mesh 的 TP 维内的卡**必须**连得快（同机
NVLink），PP 维可以跨机（以太网都行）——所以常见的部署是
「机器内 TP、机器间 PP」。

两个维度叠加后，DDP 往往还留在最外层（每份切好的完整模型再
复制一份），三层并行各管一个维度——这也是 DeviceMesh 要做成
多维的原因：一份数据结构描述全部维度，策略与模型代码解耦。

代价的另一面是复杂度：TP 让每层有了跨卡状态（调试时单卡打印
不再完整）；PP 让「一个 batch」变成「N 个 microbatch 的流水」，
loss 的聚合、梯度的缩放都要对齐 microbatch 粒度（`scale_grads`
参数干的就是这个，`torch/distributed/pipelining/schedules.py:scale_grads`）。

没有显存压力时，DDP 永远是第一选择——切分是**必要时的税**，
不是免费的午餐。

---

## 五、终局时序与速查清单

```mermaid
sequenceDiagram
    participant U as 用户代码
    participant M as DeviceMesh
    participant P as parallelize_module
    participant S as Schedule1F1B
    participant N as NCCL
    U->>M: 声明 2×4 的卡阵列
    U->>P: Colwise + Rowwise 标注各层
    P->>M: 权重按 placement 切分下发
    U->>S: build_stage + 8 microbatches
    S->>N: stage 间 send/recv 激活
    S->>N: TP 组内 allreduce / reduce_scatter
    Note over N: TP 高频小额（机内）<br/>PP 低频大额（可跨机）
    N-->>U: 梯度按 mesh 维度归位
```

| 想看什么 | 去哪 |
| --- | --- |
| Colwise/Rowwise 的组合声明 | `torch/distributed/tensor/parallel/style.py:ColwiseParallel` |
| 「partial 输出补哪次集合」的注释 | `torch/distributed/tensor/parallel/style.py:_prepare_output_fn` |
| DeviceMesh | `torch/distributed/tensor/device_mesh.py` |
| PipelineStage 基类 | `torch/distributed/pipelining/stage.py:_PipelineStageBase` |
| 1F1B 调度自述 | `torch/distributed/pipelining/schedules.py:Schedule1F1B` |
| microbatch 数的下限检查 | `torch/distributed/pipelining/schedules.py:n_microbatches` |
| 点对点传激活 | `torch/distributed/pipelining/_p2p.py` |
| 梯度按 microbatch 缩放 | `torch/distributed/pipelining/schedules.py:scale_grads` |

两种切法讲完，DDP + TP + PP 的组合拳就是同一套集合通信原语在
三个 mesh 维度上的不同排布。本系列下一站是这条线上的第三个
消费者：**FSDP**——它不切层、只切参数的「份」，训练时用完再
聚合，是「复制」与「切分」之间的第三条路；它与 DDP 的差异正是
显存账那套知识的直接应用，本系列后续专章拆它。

想看这些策略在真实集群上的吞吐实测与排障，
[GPU 集群的落地手册](../../../gpu-systems/L6-cluster-scheduling/gpu-cluster-operations-runbook/index.md)
讲的是运行时那一半。
