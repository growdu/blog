---
description: "Inductor 的调度与融合：FX 图怎么变成调度节点、can_fuse 的否定清单（stream 边界、strict reduction、extern 算子）、共享访存打分与 10 字节阈值、10 轮贪心配对循环、垂直/水平两类融合，以及融合产物怎么织成一个带 mask 的 Triton kernel。"
difficulty: 3
---

# Inductor：算子怎么拼成 kernel

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 基于 PyTorch trunk 源码（本机 `/work/ai/cwork/pytorch`，`version.txt` = 2.17.0a0，commit `6dfe25f39f8`，2026-12-04；文中行号与代码块全部按这棵树核验）拆 Inductor 的融合与代码生成：调度节点怎么分类、can_fuse 的否定清单、融合打分怎么算、贪心配对怎么跑、拼完的节点组怎么织成一个 Triton kernel | 2026-12-15 |

```python
def f(x):
    return (x * 2 + 1).relu().sum()
```

eager 跑这个函数是 4 次 kernel 启动，`x*2`、`+1`、`relu`、`sum` 各一次，三个
中间张量各自落一次显存。`torch.compile` 之后只剩 **1 个 kernel**：三个逐元素
算子和那个 sum 被拼进了同一个循环体，中间结果活在寄存器里，一次都没碰
显存。

算子没有消失——是**融合**了。这篇文章拆 Inductor 的那次「拼」：哪些节点有
资格谈融合（合法性门）、值不值得融合（打分）、按什么顺序拼（贪心循环）、
拼完的产物长什么样（Triton 代码生成）。

它是[四段旅程](./compile-journey/index.md)
第四段的展开，原料是[AOTAutograd 那篇](./min-cut-partition/index.md)切好的
前向图与反向图。

---

## 一、调度节点：融合发生在编译期的哪一步

切分完的两张图进入 `compile_fx`（`torch/_inductor/compile_fx.py:compile_fx`），
先经 lowering 把每个 aten 算子降成 Inductor 自己的 ir 节点。

逐元素的落成
`Pointwise`/`Reduction`；matmul、conv 这类「有现成库 kernel」的落成
ExternKernel，交给 cuBLAS/cuDNN，Inductor 不重写它们。

然后构造 `Scheduler`，调度器构造函数做的**最后一件**事就是融合：

```python
# torch/_inductor/scheduler.py:6412-6417
        self._populate_stream_assignments()
        self._populate_mempool_assignments()

        self.nodes = self.fuse_nodes(self.nodes)
        if config._post_fusion_custom_pass is not None:
            self.nodes = config._post_fusion_custom_pass(self.nodes)
```

也就是说融合是**编译期的一次性决策**，运行时不再有调度开销。图里每个 ir
节点先包成调度节点，融合成功的组再包进一个「假节点」——它的名字起得很
诚实：

```python
# torch/_inductor/scheduler.py:4586-4593
class FusedSchedulerNode(BaseSchedulerNode):
    """
    This is a "fake" scheduler node that represents a group of scheduler nodes
    that are meant to be fused together. The way it does this is by maintaining
    its unmet dependencies as the union of its constituent nodes.
    """

    snodes: list[BaseSchedulerNode]
```

「未满足依赖取成员之并集」——融合组对外仍是一个节点，调度器后续的
排序、环检测、代码生成都只看这个外壳。

```mermaid
flowchart TD
    A["FX 图（AOTAutograd 切好的前/反向图）"] --> B["lowering：aten 算子降成 ir 节点<br/>逐元素 → Pointwise/Reduction<br/>matmul/conv → ExternKernel"]
    B --> C["Scheduler 构造：ir 包成调度节点"]
    C --> D["fuse_nodes：10 轮贪心配对"]
    D --> E["FusedSchedulerNode：一组节点一个外壳"]
    E --> F["每个融合组生成一个 Triton kernel"]
```

---

## 二、合法性：can_fuse 是一张否定清单

`can_fuse`（`torch/_inductor/scheduler.py:can_fuse`）回答「这两个节点能不能拼」。
它的判定方式值得先看一眼——不是找融合的理由，是**逐条排除**：

```python
# torch/_inductor/scheduler.py:11087-11099
    def can_fuse(
        self,
        node1: BaseSchedulerNode,
        node2: BaseSchedulerNode,
        can_reorder: bool = False,
        allow_mix_order_reduction: bool = True,
        check_cycle: bool = True,
    ) -> bool:
        """Determine if node1 and node2 can be combined into a single fused node.

        Speculative loop mutations (reordering, reindexing) are automatically
        rolled back if the fusion decision ultimately fails.
        """
```

docstring 最后一句是这套判定的性格：过程中会做投机性的循环重排，一旦
融合没成，全部回滚。否定清单的第一条是**物理边界**——不同 CUDA stream
或不同 mempool 的节点绝不融合（`torch/_inductor/scheduler.py:_fusion_blocked_by_placement`）。第二条是**语义正确性**：

```python
# torch/_inductor/scheduler.py:11197-11208
        if node1.is_template() and node2.has_strict_reduction():
            why("template fusion does not preserve strict reduction ordering")
            return False

        if (
            (node1.has_strict_reduction() or node2.has_strict_reduction())
            and node1.is_reduction()
            and node2.is_reduction()
        ):
            why("reduction fusion does not preserve strict reduction ordering")
            return False
```

「exact eager tile」这类按确定性 tile 切的规约，融合会改变它的分块与
次序——直接拒绝。第三条管**节点类型与拓扑序**：

```python
# torch/_inductor/scheduler.py:11317-11326
        if (
            isinstance(node2, (ExternKernelSchedulerNode, NopKernelSchedulerNode))
            and not node2.is_template()
        ):
            why("node2 is extern or nop")
            return False

        if node2.get_operation_names() & node1.ancestors:
            why("node1 must go before node2")
            return False
```

extern 算子（cuBLAS 的 matmul、cuDNN 的 conv）可以当融合组的**生产者**
（prologue：把逐元素的输入预处理织进模板 kernel），但不当**消费者**——
库 kernel 是黑盒，往里塞 epilogue 要走模板专用的通道。

拓扑序那条是硬
底线：node1 是 node2 的后代，顺序都反了，还谈什么拼。其余的门——设备
不一致（`torch/_inductor/scheduler.py:get_device`）、用户显式禁融的
buffer（`torch/_inductor/scheduler.py:no_fuse_buffer_names`）——同类，逐条数下去十来条。

每条拒绝都过 `why()` 记账。这个类就是否定清单的物证：

```python
# torch/_inductor/scheduler.py:3892-3911
class WhyNoFuse:
    node1: BaseSchedulerNode
    node2: BaseSchedulerNode
    reason: str
    args: tuple[Any, ...]

    def __init__(self, node1: BaseSchedulerNode, node2: BaseSchedulerNode) -> None:
        self.node1 = node1
        self.node2 = node2

    def __call__(self, reason: str, *args: Any) -> None:
        self.reason = reason
        self.args = args
        fusion_log.debug(self)

    def __str__(self) -> str:
        # Resolve names lazily: get_name() on wide fused nodes joins every child.
        return f"cannot fuse {self.node1.get_name()} with {self.node2.get_name()}: " + (
            self.reason % self.args
        )
```

打开 `TORCH_LOGS=fusion` 就能看到每一对被拒节点的具体原因——排查
「为什么我的两个算子没融合」时，答案不靠猜，日志里写着。

```mermaid
flowchart TD
    A{"can_fuse(node1, node2)"} --> B{"不同 stream / memool？"}
    B -- "是" --> X["拒绝：placement"]
    B -- "否" --> C{"strict reduction 被破坏？"}
    C -- "是" --> X2["拒绝：语义"]
    C -- "否" --> D{"node2 是 extern/nop？<br/>拓扑序颠倒？"}
    D -- "是" --> X3["拒绝：类型/顺序"]
    D -- "否" --> E{"设备不一致 /<br/>用户禁融？"}
    E -- "是" --> X4["拒绝：设备/配置"]
    E -- "否" --> F["进入打分（§三）"]
```

---

## 三、打分：省几次访存就值几分

过了合法性门，下一步问「值不值得」。融合的收益模型很朴素：两个 kernel
各读写一次中间张量，是两次显存往返；拼进同一个 kernel 后这些往返消失，
数据留在寄存器/共享内存。`score_fusion_memory`（`torch/_inductor/scheduler.py:score_fusion_memory`）
估计的就是**省下的访存量**，docstring 写明了两档策略：

```python
# torch/_inductor/scheduler.py:12080-12095
        """
        The first term in our fusion score that estimates number of saved
        memory operations.

        This function scores fusion candidates based on shared memory access patterns.
        Higher scores indicate better fusion candidates.

        Scoring strategy:
        1. If nodes share exact memory deps (same buffer + same indexing), return
           the sum of shared dep sizes (original behavior).
        2. If no dependency score remains, check for same-buffer reads with
           different indexing (e.g., split operations reading different slices).
           - Give bonus if nodes read from exactly the same set of buffers
           - Score based on overlap ratio: common_buffer_size / total_read_size
           - High overlap (>50%) suggests good cache locality benefit from fusion
        """
```

第一档：下标完全一致的共享依赖，分数 = 共享字节数之和——`x*2` 和 `+1`
之间那张中间张量的全部字节。第二档：读同一个 buffer 但下标不同（比如
split 出的两块），按重叠比例给一点奖励分。

打分不是纯增益函数，也是一道门。水平融合（互不依赖、读同一批数据的
节点对）的通用启发门在 `torch/_inductor/choices.py:can_fuse_horizontal`：

```python
# torch/_inductor/choices.py:1010-1018
        if shared_data_score < config.score_fusion_memory_threshold:
            WhyNoFuse(node1, node2)("score_fusion_memory_threshold")
            return False
        if scheduler.are_long_distant_nodes(node1, node2):
            WhyNoFuse(node1, node2)(
                "Nodes are too far away. Fusing them may increase peak memory."
            )
            return False
        return True
```

共享量低于阈值不融合；两个节点在原图里离得太远也不融合——拼起来会让
中间结果活得太久，峰值显存反而涨。阈值是多少？`torch/_inductor/config.py:score_fusion_memory_threshold`：

```python
# torch/_inductor/config.py:1216-1225
# If fusing two nodes only save less than score_fusion_memory_threshold memory,
# we should not bother fusing the nodes.
#
# This is especially helpful to resolve https://github.com/pytorch/pytorch/issues/133242
# Previously we fuse two nodes because of common read of a scalar tensor.
# If we skip it, the loop ordering after fusion mechanism kicks in and can
# brings more savings.
#
# For the cases loop ordering after fusion does not help, we don't lose much.
score_fusion_memory_threshold = 10
```

10 字节。一个标量张量的共享读（4~8 字节）不够格——这正是注释里那个
issue 的教训：只为读一个标量而融合，得不偿失。

候选不止一对时按优先级排队。排序键是一个五元组
（`torch/_inductor/choices.py:FusionScore`）：

```python
# torch/_inductor/choices.py:102-107
class FusionScore:
    template_score: int
    node_type_score: int
    memory_score: int
    buffer_overlap_score: int
    proximity_score: int
```

`score_fusion`（`torch/_inductor/choices.py:score_fusion`）组装它：模板类融合排最后
（`template_score`，等所有普通融合抢完机会）；同类节点融合优先于混合
（`node_type_score`）；然后是省的访存量、buffer 重叠分。

最后
`proximity_score` 是**负的原图距离**——离得越近的候选越先试
（`torch/_inductor/choices.py:score_fusion` 组装返回）。

---

## 四、贪心：10 轮配对循环

主循环在 `fuse_nodes`（`torch/_inductor/scheduler.py:fuse_nodes`）：

```python
# torch/_inductor/scheduler.py:7475-7490
    def fuse_nodes(self, nodes: list[BaseSchedulerNode]) -> list[BaseSchedulerNode]:
        """
        Combine eligible nodes into FusedSchedulerNodes.
        """
        with dynamo_timed(
            "Scheduler.fused_nodes", log_pt2_compile_event=True, log_waitcounter=True
        ):
            self._fusion_memory_state = None
            # A template reduction epilogue is benchmarked against the template
            # plus the reduction's own kernel, so hold it back until no other
            # fusion is left. Otherwise the reduction is timed before it fuses
            # with its consumers, which are then timed as separate kernels.
            self._template_reduction_deferral_on = True
            for i in range(10):
                old_len = len(nodes)
                fusion_log.debug(
```

`for i in range(10)`——不是一遍成型的全局规划，是**最多十轮的贪心**。
每轮 `fuse_nodes_once`（`torch/_inductor/scheduler.py:fuse_nodes_once`）按分数从高到低
逐对试 `can_fuse`，成了就当场合成一个新节点。

为什么要多轮？因为贪心会
改变棋盘：A、B 拼成新节点 C 之后，「C 和 D 能不能融」要用**合成后的**
读写集合重新算——一轮只能消化一层机会，跑到节点数不再减少为止。

候选对从哪来？`get_possible_fusions`（`torch/_inductor/scheduler.py:get_possible_fusions`）
不会全图两两乱试，它按 **buffer 分组**——共享同一个 buffer 的节点才有
融合价值，组内逐对试探（`torch/_inductor/scheduler.py:check_all_pairs`）：

```python
# torch/_inductor/scheduler.py:9622-9629
        buffer_names_grouping = collections.defaultdict(list)
        for node in nodes:
            if self.unfusable_node(node):
                continue
            for buf in node.used_buffer_names():
                buffer_names_grouping[buf].append(node)
        for node_grouping in buffer_names_grouping.values():
            check_all_pairs(node_grouping)
```

`unfusable_node`（`torch/_inductor/scheduler.py:unfusable_node`）先把无产出的节点
（nop、extern）剔出候选池。

每组内部的两两试探有上限
（`torch/_inductor/config.py:max_fusion_buffer_group_pairwise_attempts`，上限 64），
防止超大融合组把配对成本变成平方级。

一对节点的融合方向分两种，`can_fuse` 尾部按依赖关系分流
（`torch/_inductor/scheduler.py:can_fuse`）：

- **垂直**：node2 读 node1 写的值（producer→consumer）——两个算子织进
  同一个循环体，前者算完的值直接喂后者。合法性判据
  （`torch/_inductor/scheduler.py:can_fuse_vertical`）：「node2 的全部读，
  要么对上 node1 的写，要么由能在融合之前排完的其他节点供给」——
  即融合不能引入悬空依赖。
- **水平**：互不依赖、读同一批数据（比如两个分支各对 x 做一次逐元素
  变换）——拼进同一个 kernel 省的是**输入的重复读取**。§三那个
  10 字节阈值就是卡这条路的门（`torch/_inductor/choices.py:can_fuse_horizontal`）。

开头例子里的 `x*2 → +1 → relu → sum` 是教科书式的垂直链：三个逐元素
算子织在一起，sum 作为 reduction 消费前者的寄存器值，一个 kernel
吃掉全部四步。

```mermaid
flowchart TD
    subgraph V ["垂直融合：producer → consumer"]
        v1["x * 2"] --> v2["+ 1"] --> v3["relu"] --> v4["sum"]
    end
    subgraph H ["水平融合：common reads"]
        h1["relu(x)"] --> o["输出 1"]
        h2["sigmoid(x)"] --> o2["输出 2"]
    end
    V --> K1["1 个 kernel：<br/>中间值走寄存器"]
    H --> K2["1 个 kernel：<br/>x 只从显存读一次"]
```

对 `relu(2x+1)`，试着[合并相邻逐点算子](/labs/pytorch/#fusion)。每少发射一个 kernel，256 个 FP32 元素能省掉多少字节的读取和写回？

---

## 五、生成 Triton：一个融合 kernel 的诞生

融合组定稿后，每个组交 Triton 后端（`torch/_inductor/codegen/triton.py:TritonScheduling`）生成一个 kernel。入口
`codegen_node_schedule`（`torch/_inductor/codegen/simd.py:codegen_node_schedule`）的
docstring 把过程拆成三步，原样照录：

```python
# torch/_inductor/codegen/simd.py:4889-4907
        """
        Generate code for one fused scheduler node. kernel_features holds its
        SchedulerNodes in codegen order (node_schedule) and its sizes; every kernel
        built below computes all of them, and one is launched. In three steps:

        1. Build (_create_node_schedule_kernel): pick the tiling, create the kernels
           (one, or several variants with triton.multi_kernel) and generate each
           one's body: the Triton lines for the nodes' loads, compute and stores. A
           kernel has no signature, decorator or name yet, and nothing is written to
           the wrapper, so this can run more than once.
        2. Define (_define_node_schedule_kernels), on the kernels from step 1:
           merge their workspaces, then turn each one into its complete Triton source
           (decorator with size_hints, signature, setup lines, body) and write its
           definition (`name = async_compile.triton(...)`) into the output module,
           which sets its kernel_name. This runs once, after every kernel exists,
           because the merged workspace size is part of each source.
        3. Emit: wrap several variants in a MultiKernel, allocate the nodes' output
           buffers in the wrapper (mark_run) and write the launch.
        """
```

Build 阶段可以反复跑（多种 tiling 变体各来一遍），Define 阶段一次性把
完整源码写进输出模块。

生成的 kernel 形状是固定的：`ceil(numel / XBLOCK)`
个 program，每个 program 处理一块连续元素。逻辑循环维到硬件 grid 维的
映射在 `torch/_inductor/codegen/triton.py:iteration_ranges_get_pid`：

```python
# torch/_inductor/codegen/triton.py:8915-8922
        key = f"tl.program_id({entry.grid_dim})"
        # y_grid has a limit, so express it in terms of y and z in case of overflow.
        # Overflow can use the Z launch axis only when no logical Z tile uses it.
        if self.needs_yz_grid_overflow(entry):
            # For ynumel larger than max_ygrid, we need to use zdim.
            # For each z dimension, there are tl.num_programs(1) yblocks which is passed by grad(x,y,z).
            # So, we need to add tl.program_id(z) * tl.num_programs(y) *YBLOCK to get the correct yoffset.
            key = f"({key} + tl.program_id({entry.grid_dim + 1}) * tl.num_programs({entry.grid_dim}))"
```

每个 program 由 `tl.program_id(d)` 拿到自己在 grid 里的坐标，乘上块大小
得到本块的起始下标——y 轴超出硬件上限时还能借 z 轴拼接（注释里那三行
算的就是这个账）。

最后一块拼图是**越界处理**。numel 不是 XBLOCK 整数倍时，最后一个 program
的部分 lane 越界；每条访存都得带 mask。负责算下标和 mask 的
`indexing`（`torch/_inductor/codegen/triton.py:indexing`），docstring 一句话
说尽职责：

```python
# torch/_inductor/codegen/triton.py:4309-4316
        """
        Compute the index and mask to pass to tl.load() or tl.store().

        ``allow_reduction_invariant_indexing`` lets a caller request narrower
        indexing when it can consume a shape with omitted reduction axes. The
        returned ``IndexingOptions.reduction_axes_omitted`` records whether the
        narrowing was actually applied.
        """
```

所以「融合」在代码生成层的真面目是：把组内每个 ir 节点的
load/compute/store 表达式**按依赖顺序织进同一个循环体**——下标表达式
相同则复用同一个 mask 变量，公共子表达式只算一次，extern 之外的中间
张量根本不声明。

开头那个例子的产物，形状就是一个 `@triton.jit` 函数：
`tl.load` 带 mask 读 x，三行算术，reduction 循环收口，`tl.store` 一次。

```mermaid
flowchart TD
    A["grid = ceil(numel / XBLOCK)"] --> B["每个 program：<br/>pid = tl.program_id(d)"]
    B --> C["offset = pid * XBLOCK + arange"]
    C --> D["mask = offset < numel"]
    D --> E["tl.load(x + offset, mask)<br/>越界 lane 读 0"]
    E --> F["融合组的表达式按依赖顺序<br/>在寄存器里接力"]
    F --> G["tl.store(out + offset, 值, mask)"]
```

---

## 六、速查清单

| 想看什么 | 去哪 |
| --- | --- |
| 编译入口 | `torch/_inductor/compile_fx.py:compile_fx` |
| 融合主循环（10 轮贪心） | `torch/_inductor/scheduler.py:fuse_nodes` |
| 单轮配对 | `torch/_inductor/scheduler.py:fuse_nodes_once` |
| 合法性判据 | `torch/_inductor/scheduler.py:can_fuse` |
| 不能融合的原因日志 | `torch/_inductor/scheduler.py:WhyNoFuse`（WhyNoFuse） |
| extern 降级入口 | `torch/_inductor/lowering.py:fallback_node_due_to_unsupported_type` |
| 融合打分（省的访存） | `torch/_inductor/scheduler.py:score_fusion_memory` |
| 通用启发门（阈值/距离） | `torch/_inductor/choices.py:can_fuse_horizontal` |
| 阈值 10 字节 | `torch/_inductor/config.py:score_fusion_memory_threshold` |
| 排序五元组 | `torch/_inductor/choices.py:FusionScore`（组装在 `torch/_inductor/choices.py:score_fusion`） |
| 候选对生成（按 buffer 分组） | `torch/_inductor/scheduler.py:get_possible_fusions` |
| 垂直融合判据 | `torch/_inductor/scheduler.py:can_fuse_vertical` |
| Triton 生成三步 | `torch/_inductor/codegen/simd.py:codegen_node_schedule` |
| 下标与 mask | `torch/_inductor/codegen/triton.py:indexing` |
| grid 映射 | `torch/_inductor/codegen/triton.py:iteration_ranges_get_pid` |

四段旅程到这里合龙：dynamo 把控制流消化成纯数据流，AOTAutograd 用
最小割决定「存还是重算」，Inductor 把这两张图按「省访存」拼成寥寥
几个 kernel——eager 每个算子一次启动、一次显存往返的那些开销，
全部变成了编译期一次算完的决策。

没拆的最后一口井：`config.max_autotune` 打开之后，同一个融合组会生成
多种 tiling 变体并逐个 benchmark（§五的 Build 阶段可以反复跑，就是为
这个留的口子）——这是「编译期决策」思想推到极致的形态：连块大小都
现量现选。
