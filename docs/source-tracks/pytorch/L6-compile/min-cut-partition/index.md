---
description: "AOTAutograd 的切分器：联合图怎么来的（反向被当场跑一遍录进图）、存还是重算怎么变成容量网络上的最小割（节点边=存储开销、依赖边=∞、禁令=source 侧）、Dinic 求解、禁止重算的算子清单与用户意志标注，以及切完拆两张图的机制。"
difficulty: 3
---

# AOTAutograd：存还是重算的最小割

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 基于 PyTorch trunk 源码（本机 `/work/ai/cwork/pytorch`，`version.txt` = 2.17.0a0，commit `6dfe25f39f8`，2026-12-04；文中行号与代码块全部按这棵树核验）拆 AOTAutograd 的切分器：联合图怎么追踪出来、存/重算怎么建模成最小割、每条边的容量与禁令从哪来、Dinic 怎么解、切完怎么拆成前后两张图 | 2026-12-15 |

```python
model = Model(...)
compiled = torch.compile(model)
out = compiled(x)
out.sum().backward()
```

同一段代码，编译版训练常常比 eager **省一大截激活显存**，还能更快——
省显存的根源不在 Inductor，而在 AOTAutograd 的一次全局决策：反向需要的
中间结果，哪些存下来、哪些反向时重算一遍。

这篇文章拆 AOTAutograd 的切分器，讲清那次决策怎么做成：联合图怎么来
（答案是反向被**当场跑出来**的，不是推导的）、「存还是重算」怎么变成
图上的最小割问题、每条边的容量和禁令从哪来、Dinic 算法怎么解，以及切完
怎么拆成两张图。

它是[四段旅程](./compile-journey/index.md)第三段的展开，承接
[dynamo 那篇](./control-flow-three-exits/index.md)——那边控制流消化
完、图里只剩纯数据流，正好是这边的原料。

---

## 一、联合图：反向是被跑出来的

AOTAutograd 的入口 API 是 `aot_function`，docstring 把流程说得很直白：

```python
# torch/_functorch/aot_autograd.py:714-725
def aot_function(
    fn: Callable[_P, _R],
    fw_compiler: AOTDispatchCompiler,
    bw_compiler: AOTDispatchCompiler | None = None,
    partition_fn: Callable[..., Any] = default_partition,
    decompositions: dict[OpOverload, Callable[..., Any]] | None = None,
    num_params_buffers: int = 0,
    keep_inference_input_mutations: bool = False,
    inference_compiler: AOTDispatchCompiler | None = None,
    *,
    # Whether or not to trace with dynamic shapes
    dynamic: bool = False,
```

关键在「joint」这个词。追踪阶段的核心是 `create_joint`
（`torch/_functorch/_aot_autograd/graph_capture_wrappers.py:create_joint`）：一个
包装函数，先跑前向，**再当场调用 eager autograd 跑反向**——全程在假张量
与 proxy 追踪模式里，跑过的每个算子都被录进**同一张** FX 图。

前向跑完，先给图里的节点打标签——这句循环决定了后面每个节点算「前向的」
还是「反向的」：

```python
# torch/_functorch/_aot_autograd/graph_capture_wrappers.py:324-332
        mode = get_proxy_mode()
        if mode is None:
            raise AssertionError("Expected non-None proxy mode")
        for node in mode.tracer.graph.nodes:
            if _is_tangent(node):
                node.meta["partitioner_tag"] = "is_backward"
            else:
                node.meta["partitioner_tag"] = "is_forward"
```

然后反向。注意 `with` 里的标签上下文——反向期间录进图的节点全部带上
`is_backward`：

```python
# torch/_functorch/_aot_autograd/graph_capture_wrappers.py:415-419
            with (
                set_partitioner_tag_is_backward(),
                fx_traceback.preserve_node_meta(),
                ExitStack() as stack,
            ):
```

反向本体就是一次普通的 `torch.autograd.grad`——eager 引擎（
[引擎那篇](../../L3-autograd-engine/engine-backward-execution/index.md)
拆过的同一台机器）真的执行一遍，执行过的算子被 proxy 模式录下来：

```python
# torch/_functorch/_aot_autograd/graph_capture_wrappers.py:454-459
                    backward_out = torch.autograd.grad(
                        needed_outs,
                        grad_primals,
                        grad_outputs=needed_tangents,
                        allow_unused=True,
                    )
```

这就是联合图的全部：**前向算子 + 反向算子在一张图里，中间夹着一批
「前向产出、反向消费」的值**。哪些值被消费、被谁消费，图上看得一清
二楚——这是下一步全局决策的资本。

```mermaid
sequenceDiagram
    participant A as AOTAutograd
    participant F as 前向（is_forward 标签）
    participant G as torch.autograd.grad
    participant X as FX 联合图
    A->>F: 跑一遍前向（假张量）
    F->>X: 前向算子逐个录进图
    A->>G: 对需要梯度的输出当场调 grad
    G->>X: 反向算子逐个录进同一张图
    X-->>A: 联合图：前向+反向+中间值
```

---

## 二、切分问题：存还是重算，变成一个最小割

有了联合图，决策空间是什么？两个极端：

- **全存**：反向要的中间结果全在前向末尾存下来——内存爆炸，训练大模型
  直接 OOM。
- **全重算**：只存最初的输入，反向时把整个前向重推一遍——这就是激活
  检查点（activation checkpointing）的全部内容，算力换内存。

eager autograd 两种都不选：它**逐算子局部决策**——每个 backward 节点
各自保存自己要用的张量（引擎那篇讲过的 saved tensor 机制），谁也看不见
全局。AOTAutograd 看得见：一张完整的联合图。于是问题变成一个可以精确
表述的优化问题——**选一个保存集合，让总存储开销最小**。

torch.compile 训练路径的默认切分器是 `min_cut_rematerialization_partition`
（`torch/_inductor/compile_fx.py:min_cut_rematerialization_partition` 一处调用可证），它的 docstring
第一句就是这笔交易：

```python
# torch/_functorch/partitioners.py:4195-4205
def min_cut_rematerialization_partition(
    joint_module: fx.GraphModule,
    _joint_inputs: Any,
    compiler: str = "inductor",
    *,
    num_fwd_outputs: int,
    static_lifetime_input_indices: list[int] | None = None,
) -> tuple[fx.GraphModule, fx.GraphModule]:
    """
    Partitions the joint graph such that the backward recomputes the forward.
    Recomputing helps in trading off memory bandwidth with computation.
```

怎么建模？把联合图改装成一张**容量网络**（`solve_min_cut`，
`torch/_functorch/partitioners.py:solve_min_cut`），规则是：

| 网络里的边 | 容量 | 含义 |
| --- | --- | --- |
| `X_in → X_out`（每个节点拆成两个顶点） | 存 X 的开销（字节） | 割这条边 = 保存 X |
| `X_out → Y_in`（数据依赖） | ∞ | 依赖不许割 |
| `X_out → sink`（反向需要的值） | ∞ | 必须喂到反向侧 |
| `source → X_in`（禁止重算的 X） | ∞ | X 必须保存，不许重算 |

反向需要的值连到 sink——要么整条链落在反向侧（重算），要么在某个节点边
上被割断（保存后跨过去）：

```python
# torch/_functorch/partitioners.py:2760-2776
        if node in node_info.required_bw_nodes:
            # See Note: [tangents_closure vs required_bw_nodes]
            if node not in node_info.tangents_closure:
                nx_graph.add_edge(
                    node.name + "_out",
                    "sink",
                    capacity=math.inf,
                    reason="must be available for backward: input required for gradient",
                )
            else:
                nx_graph.add_edge(
                    node.name + "_in",
                    "sink",
                    capacity=math.inf,
                    reason="must be computed in backward: required for gradient",
                )
                continue
```

禁止重算的节点，从 source 拉一条 ∞ 边——被禁的节点若想重算（整个落进
反向侧），就得割一条 ∞ 边，最小割绝不会这么做：

```python
# torch/_functorch/partitioners.py:2743-2753
        banned_nodes.add(node)
        # A node will only ever be recomputed if there is a path from an
        # ancestor of this node to the backwards path through this node that
        # doesn't go through any saved value. If this node is saved, then that
        # condition is not possible.
        nx_graph.add_edge(
            "source",
            node.name + "_in",
            capacity=math.inf,
            reason=f"cannot recompute: {reason}" if reason else "cannot recompute",
        )
```

节点自身的开销边与依赖边：

```python
# torch/_functorch/partitioners.py:2828-2845
        # Creates the weights on the "node" edge
        if cannot_save_reason and (weight == math.inf or weight == INT_INF):
            nx_graph.add_edge(
                node.name + "_in",
                node.name + "_out",
                capacity=weight,
                reason=f"cannot save: {cannot_save_reason}",
            )
        else:
            nx_graph.add_edge(node.name + "_in", node.name + "_out", capacity=weight)

        for user in node.users:
            nx_graph.add_edge(
                node.name + "_out",
                user.name + "_in",
                capacity=math.inf,
                reason="data dependency",
            )
```

求解一句调用，网络交给最小割：

```python
# torch/_functorch/partitioners.py:2968-2969
    try:
        cut_value, partition = minimum_cut(nx_graph, "source", "sink")
```

**割的语义**：所有有限容量的边都长在节点上，所以割集必然落在某几个
`X_in → X_out` 边上——它们就是**保存清单**。落在 source 侧的子图在前向
执行，落在 sink 侧的子图在反向执行。最小割 = 总保存字节数最小的合法
方案；「重算」不是显式决定，是没被保存的部分自动留在反向侧的后果。

```mermaid
flowchart TD
    A["联合图"] --> B["建容量网络：<br/>每节点一条开销边"]
    B --> C["解最小割"]
    C --> D["割在节点边上 → 保存"]
    C --> E["留在反向侧 → 重算"]
    D --> F["前向图多一批输出 saved values"]
    E --> G["反向图里重推这段子图"]
```

---

## 三、每条边的容量与禁令从哪来

最小割是精确的，但输入给它的容量是**启发式**。这部分决定了实战里
「哪些算子被存、哪些被重算」的直觉。

**容量 = 字节数 × 距离偏置**。先算每个节点到反向的距离（反向不需要的
节点距离为 0，输出节点距离 ∞，其余取「经用户再走一步」的最小值）：

```python
# torch/_functorch/partitioners.py:4291-4299
    for node in reversed(joint_module.graph.nodes):
        if node.op == "output":
            node.dist_from_bw = int(1e9)
        elif not node_info.is_required_fw(node):
            node.dist_from_bw = 0
        else:
            node.dist_from_bw = int(1e9)
            for user in node.users:
                node.dist_from_bw = min(node.dist_from_bw, user.dist_from_bw + 1)
```

然后字节数乘上 `1.1^距离`——离反向越远的值，保存的开销被人为放大，
引导最小割优先保存「贴近反向」的结果：

```python
# torch/_functorch/partitioners.py:2710-2719
        # Heuristic to bias towards nodes closer to the backwards pass
        # Complete guess about current value
        mem_sz = int(
            # pyrefly: ignore [missing-attribute]
            mem_sz * (1.1 ** max(min(node.dist_from_bw, 100), 1))
        )
        if is_materialized(node):
            return mem_sz, None
        else:
            return mem_sz * 2, None
```

**禁令清单**是另一组启发式。`should_ban_recomputation` 逐个排除：随机数
算子（重算会拿到不同的数，正确性直接错）、计算密集算子（重算太贵）、
非内置算子（能不能安全重算没人保证）：

```python
# torch/_functorch/partitioners.py:2630-2636
        else:
            if op_types.is_random(node):
                return "random op"
            if op_types.is_compute_intensive(node):
                return "compute intensive op"
            if is_non_builtin_to_include(node):
                return "non-builtin op"
```

缩算子有一条独立的规则：输出比输入小 4 倍以上就不许重算——存缩算子的
结果很便宜，反向重推一遍 reduction 反而亏：

```python
# torch/_functorch/partitioners.py:2659-2671
        # If the output of an op is 4x smaller (arbitrary choice),
        # then we don't allow recomputation. The idea here is that for
        # things like reductions, saving the output of the reduction is very
        # cheap/small, and it makes sure we don't do things like recompute
        # normalizations in the backwards.
        if min_cut_options.ban_if_reduction:
            input_tensors_size = sum(
                _size_of(i) for i in node.args if isinstance(i, fx.Node)
            )
            output_size = _size_of(node)
            if output_size * 4 < input_tensors_size:
                return "reduction op"
        return None
```

用户意志也插得进来：`must_recompute`（checkpoint 策略标注了 `MUST_SAVE`
或 `MUST_RECOMPUTE` 的节点）会绕过或加强禁令——选择性激活检查点
（`torch/_functorch/_activation_checkpointing/` 整个目录）就是骑在这套
标注机制上的：把想重算的子图标出来，最小割替你执行。

| 算子类型 | 结局 | 出处 |
| --- | --- | --- |
| 逐元素（add / mul / 激活函数） | 默认重算——重算便宜，保存纯粹浪费内存 | 容量=字节数 |
| matmul / conv | 存——计算密集，重算太贵 | `is_compute_intensive` |
| dropout / rng | 存——重算会拿到不同的随机数 | `is_random` |
| reduction（输出比输入小 4 倍+） | 存——存的结果小，重算反而贵 | 4x 规则 |
| 参数与 buffer | 免费——`treat_parameters_as_free_to_save`，权重为 0 | builder 直传 |

---

## 四、求解：一份自家实现的 Dinic

调用落在 `torch/_functorch/_activation_checkpointing/min_cut.py` 的
`minimum_cut`（`torch/_functorch/_activation_checkpointing/min_cut.py:minimum_cut`）。
文件开头的模块 docstring 把这套建模原样复述了一遍——§二那张建网规则表
的出处就是它：

```python
# torch/_functorch/_activation_checkpointing/min_cut.py:1-8
"""Minimum cut specialized for activation-checkpointing graphs.

The activation-checkpointing partitioner represents each FX node by an ``in``
and an ``out`` vertex.  The edge between them is the cost of saving that
activation, dependency edges constrain which values can be recomputed, and
the source and sink represent the forward and backward sides of the
partition.  A minimum cut therefore selects the least expensive valid set of
activations to save.
```

为什么不用现成的 `networkx.minimum_cut`？docstring 自问自答——通用性
是要付账的：

```python
# torch/_functorch/_activation_checkpointing/min_cut.py:10-20
Why not use ``networkx.minimum_cut`` directly?
------------------------------------------------
NetworkX supports arbitrary graph and node types, several interchangeable
flow algorithms, reusable residual graphs, and extensive validation.  To
provide that generality it constructs a dictionary-backed residual
``DiGraph`` and performs the flow computation through nested Python mappings.
Activation-checkpointing graphs can contain tens of thousands of vertices and
are solved several times while choosing a memory budget, making that object
and traversal overhead a visible part of compilation.  Selecting NetworkX's
``dinitz`` flow function changes the flow algorithm but retains this generic
representation.
```

「解好几次」指 `choose_saved_values_set`
（`torch/_functorch/partitioners.py:choose_saved_values_set`）。

设了显存预算（`activation_memory_budget`）时，它会用**逐渐激进**的选项
连解三遍最小割——先按默认禁令解，再放开两条启发式，再放开白名单——
直到保存量降到预算以内。每次都是一个几万顶点的网络流问题。

算法本体是 Dinic（docstring 自述两步走）：

```python
# torch/_functorch/_activation_checkpointing/min_cut.py:28-37
Dinic's algorithm
-----------------
Dinic's algorithm repeatedly performs two operations:

1. A breadth-first search builds a *level graph*.  It assigns each reachable
   vertex its shortest residual distance from the source.  Flow is allowed to
   move only from level ``i`` to level ``i + 1``.
2. The algorithm sends a *blocking flow* through those level-respecting edges.
   Once no source-to-sink path remains in the level graph, another breadth-
   first search starts the next phase.
```

```mermaid
flowchart TD
    A["BFS 建层图：<br/>每个顶点标出到 sink 的残差距离"] --> B["沿层推进阻塞流：<br/>只允许 i → i+1"]
    B --> C{"还有 source→sink 路径？"}
    C -- "有" --> A
    C -- "无" --> D["流最大化<br/>残差可达性给出最小割"]
```

终止判据是残差可达性（sink 不可达即流最大化，几个割同值时取
仍能到达 sink 的一侧作反向侧）。工程细节也在这份 docstring 里说尽——
迭代式实现（长 FX 图撑不爆 Python 递归栈）、`current` 指针避免重扫
耗尽的边、反向边紧挨着正向边存：

```python
# torch/_functorch/_activation_checkpointing/min_cut.py:45-49
The general complexity is ``O(V^2 E)``, but the partitioner's graphs are
sparse and highly structured.  The implementation is iterative so long FX
graphs cannot overflow Python's recursion limit.  ``current`` pointers avoid
rescanning exhausted edges within a level-graph phase, and reverse edges are
stored next to their forward edges so ``edge ^ 1`` finds the reverse edge.
```

节点名先映射成稠密整数索引、残差网络用平坦数组存——代替
networkx 的字典残差网络。图大、解得多，每一点常数开销都乘得起来。

---

## 五、切完之后：两张图与运行时

割集定了，拆图的动作出人意料地朴素——docstring 自己说的：**复制联合图、
手动改输出、跑死代码消除**：

```python
# torch/_functorch/partitioners.py:4386-4394
    fw_module, bw_module = _extract_fwd_bwd_modules(
        joint_module,
        saved_values,
        # pyrefly: ignore [bad-argument-type]
        saved_sym_nodes=saved_sym_nodes,
        saved_opaque_nodes=saved_opaque_nodes,
        num_fwd_outputs=num_fwd_outputs,
        static_lifetime_input_nodes=node_info.static_lifetime_input_nodes,
    )
```

前向图复制一份，输出改成「原始输出 + 被保存的值」；反向图复制一份，输入
换成「梯度 + 被保存的值」。被重算的子图只存在于反向图里；被保存的节点
从前向的额外输出跨过来。死代码消除把两张图里用不到的部分扫掉。

随后反向图要按 eager 引擎的执行序**重排**
（`torch/_functorch/partitioners.py:reordering_to_mimic_autograd_engine`）——编译后的反向图没有引擎的
依赖计数调度，节点顺序直接就是执行顺序，所以得把 eager 那套拓扑序
（引擎那篇拆过的就绪队列）预先烙进图里。

```mermaid
sequenceDiagram
    participant U as 调用方
    participant F as 前向图
    participant B as 反向图
    U->>F: 输入
    F-->>U: 原始输出
    F-->>F: saved values 留存
    U->>B: grad_outputs
    B->>B: 用 saved values + 重算补齐
    B-->>U: 梯度
```

运行时包一层 `runtime_wrapper`（`torch/_functorch/_aot_autograd/runtime_wrappers.py:runtime_wrapper`）
把两张编译产物缝回一个可调用对象，backward 语义对外不变——调用方完全
感知不到中间被切过一刀。

---

## 六、速查清单

| 想看什么 | 去哪 |
| --- | --- |
| AOT 入口 API | `torch/_functorch/aot_autograd.py:aot_function` |
| 联合追踪入口 | `torch/_functorch/_aot_autograd/graph_capture_wrappers.py:create_joint` |
| 反向被当场跑出来 | `torch/_functorch/_aot_autograd/graph_capture_wrappers.py:inner_fn` |
| 默认切分器的调用处 | `torch/_inductor/compile_fx.py:min_cut_rematerialization_partition` |
| 切分器本体 | `torch/_functorch/partitioners.py:min_cut_rematerialization_partition` |
| 建网与求解 | `torch/_functorch/partitioners.py:solve_min_cut`（调用 `torch/_functorch/partitioners.py:minimum_cut`） |
| 距离偏置 1.1^dist | `torch/_functorch/partitioners.py:get_node_weight` |
| 禁令清单 | `torch/_functorch/partitioners.py:should_ban_recomputation`（reduction 规则 `torch/_functorch/partitioners.py:ban_if_reduction`） |
| 最小割实现（Dinic） | `torch/_functorch/_activation_checkpointing/min_cut.py:minimum_cut` |
| 预算多解 | `torch/_functorch/partitioners.py:choose_saved_values_set` |
| 拆两张图 | `torch/_functorch/partitioners.py:_extract_fwd_bwd_modules` |
| 反向图按引擎序重排 | `torch/_functorch/partitioners.py:reordering_to_mimic_autograd_engine` |
| 运行时包装 | `torch/_functorch/_aot_autograd/runtime_wrappers.py:runtime_wrapper` |
| 选择性激活检查点 | `torch/_functorch/_activation_checkpointing/`（目录） |

dynamo 送来一张前向图，AOTAutograd 把它和当场跑出来的反向缝成联合图，
再用一个最小割决定每个中间值的命运——存、重算、或被用户意志钉死。
下一口深井只剩一座：Inductor 拿到这两张图后，怎么把节点融合成
Triton kernel、怎么决定哪些算子拼在一起——见[起步文](./compile-journey/index.md)
结尾许出的清单。

与[引擎那篇](../../L3-autograd-engine/engine-backward-execution/index.md)
的合读：eager 的反向靠引擎的依赖计数在运行时调度，编译后的反向把同一套
顺序烙进图里（`reordering_to_mimic_autograd_engine`）；eager 每个节点各自
存自己的张量，编译后由一个几万顶点的最小割统一裁量。

两端跑的是同一套 aten 算子语义，差的还是那个老问题——
**决策提前到编译期**。
