---
description: "从 loss.backward() 到 .grad 落盘：前向记下的 grad_fn 与 Edge、GraphTask 的依赖计数、工作线程的主循环、InputBuffer 的偷取与累加、AccumulateGrad 的偷取判据——反向执行器逐层拆开。"
difficulty: 3
---

# Engine：一次 backward 的完整执行

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 基于 PyTorch trunk 源码（本机 `/work/ai/cwork/pytorch`，`version.txt` = 2.17.0a0，commit `6dfe25f39f8`，2026-12-04；文中引用的行号与代码块全部按这棵树核验）沿一次 `loss.backward()` 拆反向执行器：前向图上的 Node 与 Edge、GraphTask 的依赖计数、工作线程主循环、`evaluate_function` 的就绪判定与 InputBuffer 的偷取/累加、AccumulateGrad 把梯度写到叶子上的判据 | 2026-12-14 |

```python
x = torch.randn(4, requires_grad=True)
w = torch.randn(4, requires_grad=True)
z = x * w
loss = z.sum()
loss.backward()
```

五行代码，[前两篇](../../L2-tensor-dispatch/dispatcher-add-journey/index.md)拆完了前三行的前向侧：
autograd kernel 先记账再分发，账本记下了谁依赖谁。这篇文章拆最后一行——
`backward()` 把那张图**执行**一遍的过程：梯度按什么顺序流动、
谁在等着谁、哪个线程在干活、`.grad` 最后怎么落上叶子。

看完你能回答四个平时没细想的问题：

1. 前向「记账」记下的到底是什么数据结构？
2. 反向为什么能并行——图是树吗？有环怎么办？
3. 多个下游都要梯度时，什么时候是「偷」什么时候是「加」？
4. `.grad` 什么时候是覆盖、什么时候是累加？

本文假设你读过本系列前两篇；不需要自动微分的理论背景，
出现的每个概念（Node、Edge、GraphTask）都当场解释。

---

## 一、前向记下的账本：Node、Edge 与三个节点

前向每做一次运算，图上就多一个**节点**。节点在 C++ 里是
`Node`，节点之间的连线是 `Edge`——连到「下游的哪个节点、
吃它第几个输入」。Edge 的全部身家只有两个字段
（`torch/csrc/autograd/edge.h:Edge`）：

```cpp
// torch/csrc/autograd/edge.h:14-28
struct Edge {
  Edge() noexcept : function(nullptr), input_nr(0) {}

  Edge(c10::intrusive_ptr<Node> function_, uint32_t input_nr_) noexcept
      : function(std::move(function_)), input_nr(input_nr_) {}

  /// Convenience method to test if an edge is valid.
  bool is_valid() const noexcept {
    return function != nullptr;
  }

  // Required for use in associative containers.
  bool operator==(const Edge& other) const noexcept {
    return this->function == other.function && this->input_nr == other.input_nr;
  }
```

`input_nr` 是常被忽略的字段：MulBackward 有两个输入要梯度
（x 的、w 的），Edge 用它区分「这份梯度是流向谁的」。
`x * w` 和 `z.sum()` 各自的节点在图里长这样：

| 图上节点 | C++ 类型 | 反向公式（记账来源） |
| --- | --- | --- |
| `SumBackward0` | 生成的 Node | 梯度广播回 `z` 的形状 |
| `MulBackward0` | 生成的 Node | 乘法的两条偏导 |
| `AccumulateGrad` ×2 | 手写，包着叶子 | 把到达的梯度写进 `.grad` |

反向公式不在节点代码里，在 yaml 里——生成器按它造出节点类
（`tools/autograd/derivatives.yaml:mul.Tensor`）：

```yaml
# tools/autograd/derivatives.yaml:1252-1255
- name: mul.Tensor(Tensor self, Tensor other) -> Tensor
  self: mul_tensor_backward(grad, other, self.scalar_type())
  other: mul_tensor_backward(grad, self, other.scalar_type())
  result: other_t * self_p + self_t * other_p
```

`self` 那行的意思是「流向 self 的梯度 = grad × other」——乘法
求导法则的机器可读版。`sum` 的对应条目在
`tools/autograd/derivatives.yaml:sum.dim_IntList`。

整张图在 backward 开始前就画完了：

```mermaid
flowchart LR
    X["叶子 x<br/>AccumulateGrad"] -- "x 的梯度" --> M["MulBackward0<br/>next_edges ×2"]
    W["叶子 w<br/>AccumulateGrad"] -- "w 的梯度" --> M
    M -- "z 的梯度" --> S["SumBackward0"]
    S == "loss 的梯度 = 1" ==> S0["反向从这进入"]
```

注意两个叶子各自挂着一个 AccumulateGrad 节点——它不是运算，
是「梯度在这里落到参数上」的收件人。它的构造函数里藏着一条
调度优先级（`torch/csrc/autograd/functions/accumulate_grad.cpp:AccumulateGrad`）：

```cpp
// torch/csrc/autograd/functions/accumulate_grad.cpp:84-87
// AccumulateGrad sets sequence_nr to the max value so it's always called
// ASAP during backwards.
AccumulateGrad::AccumulateGrad(Variable variable_)
    : Node(/*sequence_nr=*/UINT64_MAX), variable(std::move(variable_)) {
```

`sequence_nr` 是节点的单调序号，用于平局裁决；AccumulateGrad
直接取最大值——「同样就绪时，先让梯度落到叶子上」。记下这点，
第四节的主循环会用到。

---

## 二、入口：Python 的 backward 翻译成六个参数

`loss.backward()` 一路进到 C 引擎入口 `THPEngine_run_backward`
（`torch/csrc/autograd/python_engine.cpp:THPEngine_run_backward`）：

```cpp
// torch/csrc/autograd/python_engine.cpp:186-209
static PyObject* THPEngine_run_backward(
    PyObject* self,
    PyObject* args,
    PyObject* kwargs) {
  HANDLE_TH_ERRORS
  PyObject* tensors = nullptr;
  PyObject* grad_tensors = nullptr;
  unsigned char keep_graph = 0;
  unsigned char create_graph = 0;
  PyObject* inputs = nullptr;
  unsigned char allow_unreachable = 0;
  unsigned char accumulate_grad =
      0; // Indicate whether to accumulate grad into leaf Tensors or capture
  unsigned char disallow_implicit_grad_accumulation = 0;
  constexpr const char* accepted_kwargs[] = {
      "tensors",
      "grad_tensors",
      "keep_graph",
      "create_graph",
      "inputs",
      "allow_unreachable",
      "accumulate_grad",
      "disallow_implicit_grad_accumulation",
      nullptr};
```

Python 侧两个常用入口 `backward()` 与 `grad()` 调的是**同一个引擎**，
差别全在这几个参数的取值上：

| 参数 | `backward()` | `grad()` |
| --- | --- | --- |
| `tensors` / `grad_tensors` | `loss` / 全 1 种子 | 同左 |
| `accumulate_grad` | 1：梯度写进叶子的 `.grad` | 0：只收集返回，不落盘 |
| `inputs` | 空：全图执行 | 你指定的参数：图照跑，只收这些 |
| `allow_unreachable` | 0：指定 inputs 没接上就报错 | 1：接不上给 None |

「`.grad` 与 `grad()` 返回值」的差别不是两套实现，
是同一个执行器出口上的一个开关。

---

## 三、执行前的准备：GraphTask 与依赖计数

`Engine::execute` 收到 roots 后先立一份任务档案
（`torch/csrc/autograd/engine.cpp:Engine::execute`）：

```cpp
// torch/csrc/autograd/engine.cpp:1511-1526
  init_local_ready_queue();
  bool not_reentrant_backward_call = worker_device == NO_DEVICE;

  // Store root nodes so we can traverse through the graph later
  // e.g., for get_current_graph_task_execution_order
  c10::SmallVector<Node*, 4> temp_roots{root_edges.size()};
  for (const auto i : c10::irange(root_edges.size())) {
    temp_roots[i] = root_edges[i].function.get();
  }

  auto graph_task = std::make_shared<GraphTask>(
      /* keep_graph */ keep_graph,
      /* grad_mode */ create_graph,
      /* reentrant_depth */ not_reentrant_backward_call ? 0 : total_depth + 1,
      /* cpu_ready_queue */ local_ready_queue,
      /* graph_roots */ std::move(temp_roots));
```

GraphTask 是一次 backward 的全部状态。它的三个核心字段
（`torch/csrc/autograd/graph_task.h:GraphTask`）：

```cpp
// torch/csrc/autograd/graph_task.h:18-31
struct GraphTask : std::enable_shared_from_this<GraphTask> {
  std::atomic<uint64_t> outstanding_tasks_{0};
  // Indicates if an error occurred while executing any task.  When this is
  // true, it signals all threads to stop executing.
  std::atomic_bool has_error_{false};
  std::atomic_bool future_completed_{false};
  // It is safe to read keep_graph_ without synchronization
  bool keep_graph_;

  // To protect reads/writes to not_ready_, dependencies_, captured_vars_,
  // has_error_, future_result_, cpu_ready_queue_, and leaf_streams.
  std::mutex mutex_;
  std::unordered_map<Node*, InputBuffer> not_ready_;
  std::unordered_map<Node*, int> dependencies_;
```

- `dependencies_`：每个节点**还差几份输入梯度**才能开工；
- `not_ready_`：提前到达的梯度先存进 InputBuffer 等齐；
- `outstanding_tasks_`：还没跑完的任务数，归零即收工。

依赖数在建档后一次性算好：`compute_dependencies`
（`torch/csrc/autograd/engine.cpp:compute_dependencies`）
从 roots 出发把图扫一遍，每个被指向的节点计数加一。
我们的例子里：

| 节点 | 入边数（dependencies_ 初值） |
| --- | --- |
| SumBackward0 | 0（根，直接进就绪队列） |
| MulBackward0 | 1（等 SumBackward 的一条输出梯度） |
| AccumulateGrad ×2 | 各 1（等 MulBackward 对应输入的梯度） |

一张链图永远串行吗？不是——**入边数相同的分支节点会在各自线程里
同时开工**。并行的来源不是「图是树」，是「就绪判据按计数而非顺序」：

```mermaid
flowchart TB
    R["SumBackward0<br/>依赖 0，直接就绪"] --> M["MulBackward0<br/>依赖 1 → 0，就绪"]
    M --> A1["AccumulateGrad(x)<br/>依赖 1 → 0"]
    M --> A2["AccumulateGrad(w)<br/>依赖 1 → 0"]
    A1 -. "两个收件人就绪即跑<br/>多线程下并行" .-> A2
```

---

## 四、主循环：工作线程在跑什么

引擎常驻一组工作线程（每设备线程在
`torch/csrc/autograd/engine.cpp:thread_init` 里诞生），
它们的全部人生就是一个取任务循环
（`torch/csrc/autograd/engine.cpp:thread_main`）：

```cpp
// torch/csrc/autograd/engine.cpp:586-601
  while (graph_task == nullptr || !graph_task->future_result_->completed()) {
    // local_graph_task represents the graph_task we retrieve from the queue.
    // The outer graph_task represents the overall graph_task we need to execute
    // for reentrant execution.
    std::shared_ptr<GraphTask> local_graph_task;
    {
      // Scope this block of execution since NodeTask is not needed after this
      // block and can be deallocated (release any references to grad tensors
      // as part of inputs_).
      NodeTask task = local_ready_queue->pop();
      // This will only work if the worker is running a non backward task
      // TODO Needs to be fixed this to work in all cases
      if (task.isShutdownTask_) {
        C10_LOG_API_USAGE_ONCE("torch.autograd.thread_shutdown");
        break;
      }
```

`pop()` 阻塞取任务——没有任务就睡着，不烧 CPU。取到的
`NodeTask` 打包了「节点 + 输入缓冲 + 所属 GraphTask」，交给
`evaluate_function` 执行。

第一节埋的 `sequence_nr` 在这里派上用场：就绪队列内部按它排座次
（`torch/csrc/autograd/engine.cpp:ReadyQueue::push`），
AccumulateGrad 的 UINT64_MAX 让梯度一就绪就优先落到参数上——
趁没人改动它们之前，也趁缓存还热。

一个节点被执行的完整往返：

```mermaid
sequenceDiagram
    participant Q as ReadyQueue
    participant T as 工作线程
    participant E as evaluate_function
    participant B as InputBuffer
    Q->>T: pop 出 NodeTask
    T->>E: 调 fn（跑反向公式）
    E->>E: pre hooks → 反向计算 → post hooks
    loop 每条有效 next_edge
        E->>B: 梯度塞进下游的 InputBuffer
        B-->>E: 该输入是否凑齐?
    end
    E-->>Q: 凑齐的下游 push 进队列
```

---

## 五、凑齐才能开工：就绪判定与两种攒法

「凑齐」的判定在 `evaluate_function` 把梯度传给下游的时刻
（`torch/csrc/autograd/engine.cpp:evaluate_function`）：

```cpp
// torch/csrc/autograd/engine.cpp:1316-1335
  std::lock_guard<std::mutex> lock(graph_task->mutex_);
  for (const auto i : c10::irange(num_outputs)) {
    auto& output = outputs[i];
    const auto& next = fn.next_edge(i);

    if (!next.is_valid())
      continue;

    // Check if the next function is ready to be computed
    bool is_ready = false;
    auto& dependencies = graph_task->dependencies_;
    auto it = dependencies.find(next.function.get());

    if (it == dependencies.end()) {
      auto name = next.function->name();
      TORCH_CHECK(false, "dependency not found for ", name);
    } else if (--it->second == 0) {
      dependencies.erase(it);
      is_ready = true;
    }
```

拿到的每份梯度沿 `next_edge` 找到下游，把它的计数减一；
**减到零才 push 进就绪队列**——这就是反向执行不依赖拓扑排序
的原因：顺序是运行时用计数「熬」出来的，分支越多、并行窗口越大。

没凑齐的梯度去哪？下游节点的 InputBuffer 里等着。`add` 的
前两步藏着 `.grad` 语义的地基——**第一个到的偷走槽位，后面的才相加**
（`torch/csrc/autograd/input_buffer.cpp:InputBuffer::add`）：

```cpp
// torch/csrc/autograd/input_buffer.cpp:378-384
    if (!buffer[pos].defined()) {
      buffer[pos] = std::move(var);
    } else {
      c10::OptionalDeviceGuard device_guard{device};
      accumulate(buffer, pos, std::move(var));
    }
    return;
```

「偷走」（`std::move` 进槽）意味着单入边的链式图全程零拷贝：
SumBackward 产出的梯度张量一路 `move` 到 AccumulateGrad，
中途没有任何一次复制。只有真正有分支的节点才付「相加」的代价——
代价付在最需要它的地方。

取 `x = -2`，把 `x² + 3x` 的[两路梯度](/labs/pytorch/#backward)分别算一次。试试只对第二项的 x 做 detach，前向结果和最终梯度各变了多少？

---

## 六、落点：AccumulateGrad 的偷取判据

梯度最终到达叶子，收件人是 AccumulateGrad。它要回答的问题与
InputBuffer 同型：这份梯度是**直接当成** `.grad`，还是**加进**已有的
`.grad`？判据写在 apply 的注释里
（`torch/csrc/autograd/functions/accumulate_grad.cpp:AccumulateGrad::apply`）：

```cpp
// torch/csrc/autograd/functions/accumulate_grad.cpp:92-110
auto AccumulateGrad::apply(variable_list&& grads) -> variable_list {
  TORCH_CHECK(
      !variable.grad_fn(),
      "leaf variable has been moved into the graph interior");

  at::Tensor& variable_grad = variable.mutable_grad();

  // If the function has post hooks (for example, a DDP allreduce hook),
  // call_function in Engine.cpp will temporarily bump the expected refcount
  // by one, hence the addition of !post_hooks().empty() for
  // 'num_expected_refs' in addition to the one reference that we're holding.
  // 'num_expected_refs' is used to determine whether or not we should clone
  // the grad or can steal the grad.
  AccumulateGrad_apply_impl(
      std::move(grads),
      variable,
      variable_grad,
      1 + !post_hooks().empty() /* num_expected_refs */,
      [&variable_grad](at::Tensor&& grad_update) {
```

判据是**引用计数**：整条链上没有别人再持有这份梯度（引用数恰好
等于预期），就 move 进 `.grad`（偷）；还有人要用（比如挂了
DDP 的 hook），clone 后再写。三种情形一表看全：

| 情形 | 发生什么 | 代价 |
| --- | --- | --- |
| `.grad` 为空，引用独占 | 偷：梯度张量直接成为 `.grad` | 零拷贝 |
| `.grad` 已有 | `accumulate`：原地加 | 一次加法 |
| 有人还要用（hooks 等） | clone 后写入 | 一次拷贝 |

`torch.optim` 里那对经典选项对上了源码：`set_to_none=True`
把 `.grad` 置 None，就是为了让下次 backward 全走第一行的「偷」——
优化器里那一问「gradient accumulate 还是 zero_grad」，落点是这里的
第二行。

多线程下这些写法是安全的：apply 持着叶子级互斥锁
（`AccumulateGrad_apply_impl` 的 `mutex` 参数），两个分支的
AccumulateGrad 同时到达也不会写花。

---

## 七、终局时序与速查清单

`loss.backward()` 从头到尾：

```mermaid
sequenceDiagram
    participant P as backward()
    participant E as Engine::execute
    participant D as compute_dependencies
    participant Q as ReadyQueue
    participant N as 各节点
    participant A as AccumulateGrad
    P->>E: THPEngine_run_backward（六个参数）
    E->>D: 建档 GraphTask，扫图计数
    D-->>E: SumBackward0 依赖 0
    E->>Q: 根任务入队
    Q->>N: SumBackward0 执行（梯度广播回 z 形状）
    N->>N: MulBackward0 计数 1→0，入队
    N->>N: 两条 next_edge：grad×w 与 grad×x
    N->>A: 两个 AccumulateGrad 计数归零
    A->>A: 偷/加/clone 三选一，写进 .grad
    A-->>P: outstanding_tasks_ 归零，backward 返回
```

| 想看什么 | 去哪 |
| --- | --- |
| Edge 的全部身家 | `torch/csrc/autograd/edge.h:Edge` |
| 乘法的反向公式 | `tools/autograd/derivatives.yaml:mul.Tensor` |
| AccumulateGrad 的调度优先级 | `torch/csrc/autograd/functions/accumulate_grad.cpp:AccumulateGrad` |
| Python 入口的六个参数 | `torch/csrc/autograd/python_engine.cpp:THPEngine_run_backward` |
| GraphTask 的三个核心字段 | `torch/csrc/autograd/graph_task.h:GraphTask` |
| 依赖计数的建档调用 | `torch/csrc/autograd/engine.cpp:compute_dependencies` |
| 工作线程的主循环 | `torch/csrc/autograd/engine.cpp:thread_main` |
| 就绪判据：计数减到零 | `torch/csrc/autograd/engine.cpp:evaluate_function` |
| InputBuffer 的偷与加 | `torch/csrc/autograd/input_buffer.cpp:InputBuffer::add` |
| AccumulateGrad 的偷取判据 | `torch/csrc/autograd/functions/accumulate_grad.cpp:AccumulateGrad::apply` |
| 设备线程的诞生地 | `torch/csrc/autograd/engine.cpp:thread_init` |

为什么值得一个执行器而不是递归调梯度，[架构地图那篇](../../L1-overview/pytorch-architecture-map/index.md)给过一句——图有分支与汇合。这篇文章补上另一半：**分支即并行**。

依赖计数让「谁就绪谁跑」不需要预先排好的拓扑序，多线程的工作
队列恰好是它的天然执行模型。`inputs=` 只收部分参数、
`create_graph` 反向再记账、DDP 在 AccumulateGrad 上挂 hook
全减梯度，都只是往这套「节点 + 计数 + 队列」里放不同的乘客。

下一篇沿这条线往下钻一格：**不是每条梯度都这么走运**——
`view`、`expand`、原地修改让「梯度该还给谁」变成需要元数据
来回答的问题，那时登场的是 DifferentiableViewMeta 与版本计数器，
本系列后续专章拆它。

想把执行器的并行模型放到真硬件上看，
[GPU 集群的落地手册](../../../gpu-systems/L6-cluster-scheduling/gpu-cluster-operations-runbook/index.md)
讲的是多卡一层的同款问题——谁就绪谁跑，换成跨机器的语境。
