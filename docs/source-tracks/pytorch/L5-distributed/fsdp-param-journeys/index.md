---
description: "FSDP 的参数三次全卡旅程：前向 all-gather 聚齐、计算完 reshard 释放、反向再 all-gather、梯度 reduce-scatter 分家——显存省在三样全切，代价是通信翻倍，靠预取与独立流找回来。按本机源码树逐字核验。"
difficulty: 4
---

# FSDP：参数的三次全卡旅程

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 基于 PyTorch trunk 源码（本机 `/work/ai/cwork/pytorch`，`version.txt` = 2.17.0a0，commit `6dfe25f39f8`，2026-12-04；文中引用的行号与代码块全部按这棵树核验）拆 FSDP（fully_shard）的参数旅程：前向前的 all-gather、用完即散的 reshard、反向的二次 all-gather 与梯度的 reduce-scatter，预取与独立通信流怎么把翻倍的通信找回来 | 2026-12-14 |

```python
from torch.distributed.fsdp import fully_shard

for block in model.blocks:
    fully_shard(block)          # 每个 block 切成 N 份，每卡一份
fully_shard(model)              # 根模块最后切
```

[DDP 那篇](./ddp-buckets-hooks-overlay/index.md)说 DDP 是复制路线：
每个 rank 抱着**整个模型**——参数、梯度、优化器状态，三样全套
×N 张卡。模型 70B 参数、bf16 训练，光参数就要 140 GB，单卡根本
装不下。

复制到头了，[上一篇](./tp-pp-sharding/index.md)的切分 TP/PP 是
往「层」上动刀；FSDP（fully_shard）是第三条路：
**模型还是那个模型，但参数、梯度、优化器状态各切成 N 份，每卡
只留一份**——用哪块参数时临时聚齐，用完立刻散开。

这个「聚了又散」让每块参数在一次训练 step 里要走**三次全卡
旅程**：前向前 all-gather、反向再 all-gather、梯度算完
reduce-scatter。显存省下了，通信翻倍了——这篇文章拆的就是这三段
旅程怎么走、以及 PyTorch 用哪两招把翻倍的通信找回来。

本文假设你读过本系列前三篇；`all-gather`（每人交一份碎片，
收回拼好的完整版）与 `reduce-scatter`（每人交完整版，收回
归约好的自己那份碎片）两个原语的语义随文使用。

---

## 一、显存账：三样全切

`fully_shard` 的 docstring 自己就把机制讲完了
（`torch/distributed/fsdp/_fully_shard/_fully_shard.py:fully_shard`）：

```python
# torch/distributed/fsdp/_fully_shard/_fully_shard.py:119-131（节选）
    """
    Apply fully sharded data parallelism (FSDP) to ``module``, where FSDP
    shards module parameters, gradients, and optimizer states across data
    parallel workers to save memory at the cost of communication.

    At initialization, FSDP shards the module's parameters across the data
    parallel workers given by ``mesh``. Before forward, FSDP all-gathers the
    sharded parameters across the data-parallel workers to get the unsharded
    parameters for forward computation. If ``reshard_after_forward`` is
    ``True``, then FSDP frees the unsharded parameters after forward and
    re-all-gathers them in backward before gradient computation. After gradient
    computation, FSDP frees the unsharded parameters and reduce-scatters the
    unsharded gradients across data-parallel workers.
```

三样全切的账，与 DDP 对比一眼见底（N 卡、P 参数）：

| 显存项 | DDP（每卡） | FSDP（每卡） |
| --- | --- | --- |
| 参数 | P | P/N |
| 梯度 | P | P/N（归约后） |
| 优化器状态 | ~2P（Adam 的动量与二阶矩） | ~2P/N |
| 合计 | ~4P | **~4P/N** |

DDP 的 4P 是复制的代价，FSDP 把三样全摊到 1/N——70B 模型 8 卡
每卡只扛约 9B 的量。代价写在 docstring 第一段末尾：
「at the cost of communication」——具体是三次全卡操作对 DDP 的
一次 allreduce，量级约 1.5 倍。省的是显存上限，付的是带宽时间。

```mermaid
flowchart TB
    subgraph D["DDP：每卡全量"]
        D1["参数 P"] --> D2["梯度 P"] --> D3["优化器 ~2P"]
    end
    subgraph F["FSDP：每卡 1/N"]
        F1["参数 P/N"] --> F2["梯度 P/N"] --> F3["优化器 ~2P/N"]
    end
    D -. "放不下时的出路" .-> F
```

---

## 二、生命周期：用完再聚，用完即散

参数的碎片态与完整态之间的切换挂在 module hook 上。前向入口
（`torch/distributed/fsdp/_fully_shard/_fsdp_param_group.py:pre_forward`）：

```python
# torch/distributed/fsdp/_fully_shard/_fsdp_param_group.py:662-675
    def pre_forward(
        self, module: nn.Module, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        logger.debug("%s", self._with_fqn("FSDP::pre_forward"))
        with record_function(self._with_fqn("FSDP::pre_forward")):
            # FORWARD at entry means another module in the grouped
            # ``fully_shard([a, b])`` already registered post_backward this
            # pass; skip to avoid duplicate ``RegisterPostBackwardFunction``
            # autograd nodes.
            with _spmd_no_typecheck():
                entering_forward_pass = self._training_state != TrainingState.FORWARD
                self._training_state = TrainingState.FORWARD
                self.unshard(self.unshard_async_op)
                self.wait_for_unshard()
```

`unshard()` 就是 all-gather：把散在 N 张卡上的参数碎片拼回完整
参数，供这一层的前向使用。反向对应一个 `pre_backward`（再次
unshard——因为前向用完已经散掉了）。

散开的动作是 `reshard`（`torch/distributed/fsdp/_fully_shard/_fsdp_param_group.py:reshard`）：

```python
# torch/distributed/fsdp/_fully_shard/_fsdp_param_group.py:615-625
    def reshard(self):
        if self._training_state == TrainingState.FORWARD:
            if not self._reshard_after_forward:
                return
            if self._use_post_forward_mesh:
                self._to_sharded_post_forward()
                self._reshard_after_forward_event = self.device_handle.Event()
                if self._reshard_after_forward_event is not None:
                    self._reshard_after_forward_event.record()
                return
        self._to_sharded()
```

`reshard_after_forward` 是关键旋钮：前向用完就散（省显存，反向
再聚一次），还是保留到反向一起散（省一次通信，多占显存）。

构造时的默认值藏在 docstring 引文里——「if
`reshard_after_forward` is `True`, then FSDP frees ... and
re-all-gathers them in backward」。

而根模块默认相反（`_fully_shard.py` 的注释：root 会被改回
`False`——反向从根开始，根模块的参数反向立刻要用，散了马上又聚，
纯属白折腾）。

```mermaid
flowchart LR
    A["碎片态<br/>参数 P/N"] -->|"pre_forward:<br/>all-gather"| B["完整态<br/>参数 P"]
    B --> C["前向计算"]
    C -->|"reshard<br/>（reshard_after_forward=True）"| A
    A -->|"pre_backward:<br/>再 all-gather"| D["完整态"]
    D --> E["反向计算"]
    E -->|"post_backward:<br/>reduce-scatter"| F["梯度碎片<br/>P/N"]
```

---

## 三、翻倍的通信怎么活：预取与独立流

三次旅程比 DDP 的一次多两趟，直接串行做就是 1.5 倍的墙钟时间。
FSDP 的两招都在[流那篇](../../L4-cuda-backend/stream-launch-graph/index.md)
的知识框架里。

**第一招：预取（prefetch）。** 当前 unit 在反向计算的同时，
下一个 unit 的 all-gather 已经在路上。

`pre_backward` 的 `default_prefetch` 按反向就绪次序查表，预聚下一个 unit
（`torch/distributed/fsdp/_fully_shard/_fsdp_param_group.py:_backward_prefetch`）。

通信与计算重叠：当前层的反向在算，下一层的参数在路上。

**第二招：独立通信流。** all-gather 不占计算流。

专门的 `all_gather_stream` 负责搬运，收尾用一个事件把两条流对齐
（`torch/distributed/fsdp/_fully_shard/_fsdp_collectives.py:all_gather_stream`）：

```python
# torch/distributed/fsdp/_fully_shard/_fsdp_collectives.py:394-402
    all_gather_stream.wait_stream(all_gather_copy_in_stream)
    with device_handle.stream(all_gather_stream):
        all_gather_work = all_gather_comm(
            output_tensor=all_gather_output,
            input_tensor=all_gather_input,
            group=group,
            async_op=async_op,
        )
        all_gather_event = all_gather_stream.record_event()
```

计算流在忙当前层，通信流在搬下一层的参数；前向真正用到时
`wait_for_unshard()` 在计算流上等那个事件——
[流那篇](../../L4-cuda-backend/stream-launch-graph/index.md)的门禁
语义原样复用。

梯度的归约同理：reduce-scatter 走 `dist.reduce_scatter_single`
（`torch/distributed/fsdp/_fully_shard/_fsdp_collectives.py:reduce_scatter_single`），
发生在 `post_backward`，也挂在自己的流上。

```mermaid
sequenceDiagram
    participant C as 计算流
    participant G as 通信流
    C->>C: unit 1 反向计算
    G->>G: unit 2 参数 all-gather（预取）
    C->>C: unit 2 反向计算
    G->>G: unit 3 参数 all-gather（预取）
    C->>G: wait：unit 2 参数就绪?
    G-->>C: 事件齐，开算
    Note over C,G: 两条流永远至少一条在忙
```

---

## 四、代价表：三种并行的位置

| 维度 | DDP | FSDP | TP/PP |
| --- | --- | --- | --- |
| 单卡显存 | ~4P（全量三件套） | ~4P/N（三样全切） | TP: ~4P/TP 组；PP: ~4P/段 |
| 通信内容 | 梯度 allreduce ×1 | AG + AG + RS（约 1.5 倍） | TP 每层集合 / PP 传激活 |
| 通信时机 | 反向桶就绪时 | 前向后、反向前后三次 | TP 层内 / PP 层间 |
| 模型代码侵入 | 无（包一层） | 按 unit 切（`fully_shard(block)`） | 显式标注每层 |
| 适合场景 | 放得下时的默认 | 放不下的大模型训练 | 极限规模与跨机扩展 |

选型判据一句话：**放得下就 DDP，放不下先 FSDP（切数据维度，
模型代码基本不动），极限规模再叠 TP/PP（切模型本身）**。

FSDP 与 TP 可以同 mesh 叠用（[上一篇](./tp-pp-sharding/index.md)
的 DeviceMesh 多维），但叠加的调试成本是真实代价——每一层的问题
都要先问「是哪个维度的」。

---

## 五、终局时序与速查清单

```mermaid
sequenceDiagram
    participant Py as 用户代码
    participant H as module hooks
    participant C as 通信流
    participant O as 优化器
    Py->>H: fully_shard(block)×N（初始化即切份）
    Py->>H: 前向 → pre_forward
    H->>C: all-gather 参数（异步）
    H->>H: wait_for_unshard → 前向计算
    H->>H: post_forward → reshard（散开）
    Py->>H: backward → pre_backward
    H->>C: 再 all-gather（预取下一 unit）
    H->>C: 梯度算完 → reduce-scatter
    H->>O: 优化器状态只在碎片上，step 直接更新 P/N
```

| 想看什么 | 去哪 |
| --- | --- |
| fully_shard 的机制自述 | `torch/distributed/fsdp/_fully_shard/_fully_shard.py:fully_shard` |
| 前向入口：unshard + 等待 | `torch/distributed/fsdp/_fully_shard/_fsdp_param_group.py:pre_forward` |
| 散开与 reshard_after_forward | `torch/distributed/fsdp/_fully_shard/_fsdp_param_group.py:reshard` |
| 反向预取的查表 | `torch/distributed/fsdp/_fully_shard/_fsdp_param_group.py:_backward_prefetch` |
| 独立 all-gather 流与事件 | `torch/distributed/fsdp/_fully_shard/_fsdp_collectives.py:all_gather_stream` |
| 梯度 reduce-scatter | `torch/distributed/fsdp/_fully_shard/_fsdp_collectives.py:reduce_scatter_single` |
| 梯度碎片转 DTensor | `torch/distributed/fsdp/_fully_shard/_fsdp_param.py:to_sharded_dtensor` |

至此，数据维度的三条路线（复制 DDP、切份 FSDP、切层 TP/PP）
在本系列全部拆完，它们的公共地基——集合通信原语、流与事件、
显存分配器——分别在前几篇里立过。

本合集的下一站换一个横切面：
**torch.compile**——同一行 Python 模型代码，被捕获成图、改写、
重新生成代码的完整旅程（[架构地图](../../L1-overview/pytorch-architecture-map/index.md)
路线图上最后一块未拆的大地），后续系列从 dynamo 的捕获入口进。

想把 FSDP 的配置旋钮放到真实集群上实测（reshard 策略、CPU
offload、混合精度），
[GPU 集群的落地手册](../../../gpu-systems/L6-cluster-scheduling/gpu-cluster-operations-runbook/index.md)
讲的是运行时那一半。
