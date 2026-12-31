---
description: "PyTorch 的架构地图：它是什么、在大模型栈里站在哪一层、仓库六大层怎么分、一次 nn.Linear 的调用怎么穿过这些层。全文引用按 /work/ai/cwork/pytorch（2.17.0a0 trunk，commit 6dfe25f39f8）逐字核验。"
difficulty: 2
---

# PyTorch：用途、定位与架构分层

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 基于 PyTorch trunk 源码（本机 `/work/ai/cwork/pytorch`，`version.txt` = 2.17.0a0，commit `6dfe25f39f8`，2026-12-04；文中引用的行号与代码块全部按这棵树核验）梳理整条合集的底层地图：PyTorch 是什么、在大模型栈里站在哪一层、仓库目录怎么对应架构分层、Python 与 C++ 的边界在哪、算子分发与 autograd 引擎各管什么，最后用一次 `nn.Linear` 的 forward 把所有层串成一条竖线 | 2026-12-14 |

你在 Python 里写 `nn.Linear(4096, 4096)`，前向一行 `F.linear`，反向一行 `loss.backward()`——
但真正执行乘法的不是 Python。`import torch` 之后，进程里多出来的是一个
几百 MB 的 C++ 库（libtorch），Python 侧的每个 Tensor 对象只是它内部
一个 C++ 对象的薄壳。

多数「PyTorch 架构」的材料停在框图：讲三层（前端、算子、后端），讲完就走了。
框图不能回答真问题：`torch/` 和 `aten/` 两个目录为什么都存在？
`import torch` 那一秒到底发生了什么？`nn.Linear` 的 forward 只有一行，
它怎么落成 CUDA 上的一次矩阵乘？这篇文章把这些接缝一张图一条链地打开。

本文假设你已经用 PyTorch 写过模型（`nn.Module`、loss、`backward()`），
知道 GPU、CUDA 大概是什么；不需要读过 C++ 源码。
文中每一处引用都给出 `文件:行号`，代码块与源码逐字一致。

---

## 一、PyTorch 是什么：一句话与三个用途

一句话：**带自动微分的张量计算库**。拆开就三个词——
张量（多维数组与它的运算）、自动微分（每步运算顺手记账，反向能算梯度）、
库（不是服务，不是框架，嵌在你的进程里）。

这三个词各对应一类用途：

| 用途 | 用的是哪个词 | 典型形态 |
| --- | --- | --- |
| 研究/实验 | 张量 + 自动微分 | notebook 里搭新结构，跑前向、拿梯度 |
| 训练 | 三者全用 | 数据进张量、loss 反传、优化器更新参数 |
| 推理部署 | 主要用张量 | 训好的模型进推理引擎，只跑前向 |

仓库对「张量库本体」这件事的自我描述只有两行
（`aten/src/README.md`）：

```text
# aten/src/README.md:1-5
This directory contains the low-level tensor libraries for PyTorch,
as well as the new ATen C++ bindings.

The low-level libraries trace their lineage from the original Torch.  There are
multiple variants of the library, summarized here:
```

注意这句的位置：它写在 `aten/src/README.md`，不在 `torch/` 下。
这个位置本身就是第一个架构事实——**张量库（ATen）比 Python 包（torch）更底层**，
Python 只是它的一层绑定。第三节展开。

---

## 二、在大模型开发中的定位：上下游都踩着它

把大模型开发从上到下摊开，PyTorch 站在正中间：

```mermaid
flowchart TB
    A["应用层<br/>Agent / RAG / 业务代码"] --> B["推理引擎与训练框架<br/>vLLM · SGLang · DeepSpeed · Megatron"]
    B --> C["模型实现层<br/>HuggingFace transformers / 自研 nn.Module"]
    C --> D["PyTorch<br/>张量 + 自动微分 + 算子分发"]
    D --> E["加速库与运行时<br/>cuDNN · cuBLAS · NCCL · Triton"]
    E --> F["驱动与硬件<br/>CUDA driver · GPU"]
```

它的特殊性在于：**它是唯一一层同时被上下游当作契约的**。

- 往下看，它假设「有一块能算的设备」：CPU 也好、CUDA 设备也好，
  张量运算的语义（形状、类型、梯度）不因设备而变——这个「不变」
  由它内部的分发机制保证（第四节的 dispatcher）。
- 往上看，它假设「上层说的就是张量运算」：transformers 的每个
  `nn.Module`、vLLM 的每条请求、DeepSpeed 的每次切分，最终都折叠成
  一串对它的调用。推理引擎再快，也快不过它给的一层——因为 kernel
  还是它编出来的 ATen 算子（或上层用它的扩展机制注册的新算子）。

所以「懂 PyTorch 源码」在大模型开发里的位置是：**应用层出问题时，
它是最后一个还能往下查的地方**。显存为什么没释放？梯度为什么没流到？
算子为什么慢？这些问题的答案都在这一层的源码里。

站上另外几条线的分工（互不重叠）：

- [算力与系统 · GPU 编程](/learning/gpu-systems/) 讲它**下面**的一层：
  CUDA 怎么编程、kernel 怎么调优、显存账怎么算；
- [大模型开发](/learning/llm-dev/) 讲它**上面**的工程：
  怎么把模型接进系统做成服务；
- [vLLM 源码内核](/learning/vllm/) 讲**建在它之上的引擎**：
  一条请求怎么被调度进 batch；
- 这条线讲**它自己**：张量怎么表示、算子怎么分发、梯度怎么算出来。

---

## 三、仓库地图：目录即分层

clone 下来的第一眼是目录，而 PyTorch 的目录几乎是架构图的投影：

| 目录 | 是什么 | 层 |
| --- | --- | --- |
| `torch/` | Python 包：你 `import` 的那层，nn/optim/autograd 的 Python 面 | API 皮 |
| `torch/csrc/` | Python 与 C++ 的接缝 + 各子系统的 C++ 侧（绑定、autograd 引擎、dynamo、distributed……） | 边界与引擎 |
| `aten/` | 张量库本体（ATen）：算子的声明、实现与 CUDA kernel | 算子层 |
| `c10/` | 最底层的核心库：TensorImpl、DispatchKey、Dispatcher、allocator 接口 | 地基 |
| `functorch/` | 函数式变换（vmap/grad 组合） | 横切 |
| `caffe2/` | 历史遗留的另一个运行时，与主线渐行渐远 | 遗产 |
| `tools/` | 代码生成器：算子绑定、dispatch 表都是编译期生成的 | 构建期 |
| `test/`、`third_party/` | 测试与第三方依赖 | 周边 |

```mermaid
flowchart LR
    subgraph P["你 import 的"]
        T["torch/<br/>Python 包"]
    end
    subgraph S["接缝与引擎"]
        CS["torch/csrc/<br/>绑定 · autograd 引擎<br/>dynamo · distributed"]
    end
    subgraph A["张量库本体"]
        AT["aten/<br/>算子声明与实现<br/>CPU / CUDA kernel"]
    end
    subgraph C["地基"]
        C10["c10/<br/>TensorImpl · DispatchKey<br/>Dispatcher · allocator 接口"]
    end
    T --> CS --> AT --> C10
    F["functorch/<br/>函数式变换"] -.横切.-> AT
    TL["tools/<br/>编译期代码生成"] -.生成绑定.-> CS
```

读法上有三个反直觉的事实，值得先钉住：

**第一，Python 包不是主体。** `torch/` 里确实有大量 Python
（`torch/nn/`、`torch/optim/`），但每一行计算最终都指向 C++。
主体是编译出来的 libtorch——`c10` + `aten` + `torch/csrc` 三块，
Python 只是暴露 API 的方式。

**第二，「架构分层」和「目录分层」基本重合。** 想看张量对象长什么样，
去 `c10/core/TensorImpl.h`；想看某个算子在哪实现，去 `aten/src/ATen/native/`；
想看 backward 怎么跑，去 `torch/csrc/autograd/engine.cpp`。
这份重合让源码可以按目录导航——本文的速查表（最后一节）就是按这个逻辑编的。

**第三，很多「文件」是编译期生成的。** 你在文档里见过的
`aten/src/ATen/functions/TensorBody.h`（C++ Tensor 类的完整方法集）、
Python 绑定注册表，都由 `tools/` 下的生成器从算子定义
（`aten/src/ATen/native/native_functions.yaml`）产出，
源码树里没有它们的成品。

读生成的代码要去读**生成器的输入**：看不懂某个绑定为什么长那样时，
先去 `native_functions.yaml` 里找它的算子定义。

---

## 四、分层架构：六层加三个横切面

把目录投影立起来，就是整条合集的地图。后面每个系列都从这张图进某一块：

```mermaid
flowchart TB
    subgraph L1["① Python API"]
        NN["torch/nn · torch/optim<br/>torch/autograd 的 Python 面"]
    end
    subgraph L2["② Python 与 C++ 的边界"]
        BIND["torch._C 扩展模块<br/>THPVariable / Module.cpp"]
    end
    subgraph L3["③ 算子层 ATen"]
        AT["native_functions.yaml<br/>native/ 算子实现"]
    end
    subgraph L4["④ 分发"]
        DISP["Dispatcher<br/>DispatchKeySet 路由"]
    end
    subgraph L5["⑤ 自动微分"]
        AG["autograd 引擎<br/>engine.cpp"]
    end
    subgraph L6["⑥ 设备后端"]
        BE["CPU kernel · CUDA kernel<br/>CUDACachingAllocator"]
    end
    L1 --> L2 --> L4
    L4 --> L3
    L3 --> L6
    L4 --> L5
    AG --> L6
    X1["横切：distributed（c10d）"] -.-> L6
    X2["横切：compile（dynamo/inductor）"] -.-> L4
    X3["横切：C++ 前端（LibTorch）"] -.-> L3
```

六层的分工一句话各说清，然后逐层给源码入口。

### 4.1 Python API 是薄皮

`torch/nn` 看起来是「框架」的部分，但每个模块的 forward 都薄得惊人。
`nn.Linear` 的全部执行逻辑（`torch/nn/modules/linear.py:forward`）：

```python
# torch/nn/modules/linear.py:130-134
    def forward(self, input: Tensor) -> Tensor:
        """
        Runs the forward pass.
        """
        return F.linear(input, self.weight, self.bias)
```

一行。参数管理（`__init__` 里的 `Parameter` 创建、初始化）、
设备搬运（`.to(device)`）、序列化是 Python 层的职责；
**计算本身一行都不做**，转手交给 `F.linear`——那是
`torch/nn/functional.py` 的入口，再往下就是 C++。
这不是偷懒，是分工：Python 层管「模型怎么组织」，
C++ 层管「运算怎么执行」。

### 4.2 边界：`torch._C` 与 THPVariable

`import torch` 的最后一步（`torch/__init__.py:USE_GLOBAL_DEPS`）：

```python
# torch/__init__.py:522-524
    if USE_GLOBAL_DEPS:
        _load_global_deps()
    from torch._C import *  # noqa: F403
```

`torch._C` 是编译出来的 C 扩展模块，libtorch 的机器码从这里进入进程。
（定义在 `torch/__init__.py:_load_global_deps`，负责先把
libtorch 的全局依赖库以 `RTLD_GLOBAL` 装载，避免多个 .so 各带一份符号。）

真正把扩展初始化起来的调用在 `torch/__init__.py:_initExtension`：
`from torch._C import _initExtension`——这个名字对应
`torch/csrc/Module.cpp:THPModule_initExtension`，
它把算子注册进分发器、把 C++ 类绑定成 Python 类（4.4 节回到这里）。

Python 侧的 Tensor 对象就是这些 C++ 对象的壳。壳长这样
（`torch/csrc/autograd/python_variable.h:THPVariable`）：

```cpp
// torch/csrc/autograd/python_variable.h:17-23
struct THPVariable {
  PyObject_HEAD
  // Payload
  at::Tensor cdata;
  // Hooks to be run on backwards pass (corresponds to Python attr
  // '_backwards_hooks', set by 'register_hook')
  PyObject* backward_hooks = nullptr;
```

`PyObject_HEAD` 是 Python 对象的公共头（引用计数、类型指针），
之后只挂了一个 `at::Tensor cdata`——真正的张量本体。
Python 里对 tensor 做的一切操作，都是这个壳把调用转给 `cdata`。

`import torch` 一次的完整加载链：

```mermaid
sequenceDiagram
    participant Py as Python 解释器
    participant Init as torch/__init__.py
    participant Deps as libtorch_global_deps
    participant C as torch._C（编译产物）
    participant M as Module.cpp
    Py->>Init: import torch
    Init->>Init: 版本与依赖检查
    Init->>Deps: _load_global_deps()
    Deps-->>Init: RTLD_GLOBAL 装载
    Init->>C: from torch._C import *
    C->>M: 加载 .so，符号就位
    Init->>M: _initExtension
    M->>M: THPModule_initExtension
    M-->>Init: 算子注册进分发器<br/>C++ 类绑定成 Python 类
```

### 4.3 张量本体：TensorImpl 与它的能力标签

张量的 C++ 本体在 `c10/core/TensorImpl.h:TensorImpl`：

```cpp
// c10/core/TensorImpl.h:550-567
struct C10_API TensorImpl : public c10::intrusive_ptr_target {
  TensorImpl() = delete;
  ~TensorImpl() override;
  // Note [Enum ImplType]
  // This enum is temporary. In the followup refactor we should
  // think about how to specialize TensorImpl creation for view
  // tensors. Currently we only special case its key_set_ but
  // there's also potential to share version_counter_ directly
  // without creating first and then override in as_view.
  enum ImplType { VIEW };

  /**
   * Construct a 1-dim 0-size tensor backed by the given storage.
   */
  TensorImpl(
      Storage&& storage,
      DispatchKeySet /*key_set*/,
      const caffe2::TypeMeta data_type);
```

三个要点：

1. **继承自 `intrusive_ptr_target`**：引用计数由 `intrusive_ptr`
   管理，Python 壳（`THPVariable.cdata`）持有一个引用——
   Python 对象和 C++ 对象的生命周期就这样挂钩。
2. **构造函数吃三样东西**：`Storage`（一维字节缓冲，数据在哪）、
   `DispatchKeySet`（这个张量挂了哪些能力标签）、
   `TypeMeta`（元素类型）。形状、步长等元信息也在 impl 里——
   数据（Storage）和元信息（TensorImpl）是两个对象，
   `view`/`reshape` 这类操作只造新的 impl 不复制数据。
3. **`DispatchKeySet` 是理解一切横切能力的钥匙**。这个张量
   「在哪个设备、要不要梯度、是不是 lazy」全是标签，
   每个标签对应一节会讲到的一个 key。

能力标签的枚举长这样（`c10/core/DispatchKey.h:DispatchKey`）：

```cpp
// c10/core/DispatchKey.h:136-153
enum class DispatchKey : uint16_t {

  // ~~~~~~~~~~~~~~~~~~~~~~~~~~ UNDEFINED ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ //
  // This is not a "real" functionality, but it exists to give us a "nullopt"
  // element we can return for cases when a DispatchKeySet contains no elements.
  // You can think a more semantically accurate definition of DispatchKey is:
  //
  //    using DispatchKey = std::optional<RealDispatchKey>
  //
  // and Undefined == nullopt.  We didn't actually represent
  // it this way because std::optional<RealDispatchKey> would take two
  // words, when DispatchKey fits in eight bits.

  Undefined = 0,

  // Define an alias for Undefined to represent CatchAll (long term
  // this will get eliminated, but for now it's convenient)
  CatchAll = Undefined,
```

注释自己就把设计说完了：key 是「功能位」，一个张量的 key 集合
决定「对它做运算时，哪些实现有机会插手」。CUDA 上的普通张量带
Dense + CUDA 相关的 key；`requires_grad=True` 再叠一层 Autograd key；
`torch.compile` 生成的新后端、profiler、lazy tensor，全是往这个集合里
塞 key。

**一个机制服务所有横切能力**，这是 PyTorch 架构里复用度最高的设计。

### 4.4 算子与分发：一张按能力索引的函数表

所有算子（`aten::linear`、`aten::add`……）的执行都经过同一个入口
——分发器（`aten/src/ATen/core/dispatch/Dispatcher.h:Dispatcher`）：

```cpp
// aten/src/ATen/core/dispatch/Dispatcher.h:67-75
/**
 * Top-level dispatch interface for dispatching via the dynamic dispatcher.
 * Most end users shouldn't use this directly; if you're trying to register
 * ops look in op_registration
 */
class TORCH_API Dispatcher final {
 private:
  // For direct access to backend fallback information
  friend class impl::OperatorEntry;
```

类注释的前缀说得直白：「按动态分发器走顶层分发接口」。
它内部维护一张**按算子组织的表**：每个算子一条记录，
记录里按 DispatchKey 各挂一个实现（CPU kernel、CUDA kernel、
autograd 节点、compile 的包装……）。

调用算子时，拿张量的 DispatchKeySet 选实现——这就是
「同一行代码不改动就能在 CPU 和 CUDA 上跑」的全部机制。

而这张表是在 `import torch` 时填的。4.2 节的 `_initExtension`
启动注册流程，方法表里能直接看到（`torch/csrc/Module.cpp:TorchMethods`）：

```cpp
// torch/csrc/Module.cpp:2064-2071（节选）
static std::initializer_list<PyMethodDef> TorchMethods = {
    {"_log_api_usage_once", LogAPIUsageOnceFromPython, METH_O, nullptr},
    {"_initExtension", THPModule_initExtension, METH_O, nullptr},
    {"_autograd_init", THPAutograd_initExtension, METH_NOARGS, nullptr},
    {"_add_docstr", THPModule_addDocStr, METH_VARARGS, nullptr},
    {"_swap_tensor_impl", THPModule_swap_tensor_impl, METH_VARARGS, nullptr},
    {"_init_names", THPModule_initNames, METH_O, nullptr},
    {"_has_distributed", THPModule_hasDistributed, METH_NOARGS, nullptr},
```

这些注册代码本身大多是生成的：`tools/` 下的代码生成器读
`native_functions.yaml`（每个算子的签名与实现清单），
产出把算子塞进分发器的 C++ 代码。算子的一次路由：

```mermaid
flowchart LR
    A["调用 aten::linear"] --> B["取参张量的 DispatchKeySet"]
    B --> C["Dispatcher 查算子表"]
    C --> D{"最高优先级 key?"}
    D -- "Autograd" --> E["autograd 节点<br/>记账 + 重新分发"]
    D -- "CUDA" --> F["CUDA kernel"]
    D -- "CPU" --> G["CPU kernel"]
    E --> C
```

### 4.5 自动微分：一个跑反向图的引擎

自动微分分两半。前向那半在算子层：带 Autograd key 的张量做运算时，
分发器先路由到 autograd 的实现——记账（谁依赖谁）、然后重新分发
到真正算数的 kernel。记下来的账是一张**有向图**：
节点是算子，边是张量的流向。

反向那半是**执行这张图的引擎**（`torch/csrc/autograd/engine.cpp:Engine::execute`）：

```cpp
// torch/csrc/autograd/engine.cpp:1472-1479
auto Engine::execute(
    const edge_list& root_edges,
    const variable_list& inputs,
    bool keep_graph,
    bool create_graph,
    bool accumulate_grad,
    const edge_list& outputs,
    bool disallow_implicit_grad_accumulation) -> variable_list {
```

`loss.backward()` 最终调到这里。引擎做的事：从根出发**拓扑序**遍历
前向记下的图，每个节点（算子的梯度函数）就绪后送进就绪队列
（`torch/csrc/autograd/engine.cpp:ReadyQueue::push`），
工作线程取出来执行——节点之间没有依赖就并行跑。
一次 backward 的执行流程：

```mermaid
flowchart TB
    A["loss.backward()"] --> B["Engine::execute"]
    B --> C["包装成 GraphTask<br/>GraphTask::GraphTask"]
    C --> D["根节点进就绪队列"]
    D --> E{"队列非空?"}
    E -- 是 --> F["工作线程取节点<br/>执行梯度函数"]
    F --> G["梯度沿边传给下游"]
    G --> H{"下游全部就绪?"}
    H -- 是 --> D
    H -- 否 --> E
    E -- 否 --> I["汇总输出梯度<br/>accumulate 到 .grad"]
```

为什么是独立引擎而不是「递归调梯度」？因为图里有分支和汇合：
一个张量被多个算子用，它的梯度要**求和后**再往上游传；
不同分支彼此独立，可以并行。这些是通用递归写不了的，
所以值得一个专门的执行器。这也是 PyTorch「define by run」
还能跑得快的原因：前向只记轻量级的账，反向的调度交给引擎。

### 4.6 设备后端：kernel 与显存

每层往下到最后就是「在某个设备上把数算出来」。CPU 侧是
`aten/src/ATen/native/` 下的 C++ 实现；CUDA 侧是同目录下的
`.cu` kernel 与对 cuDNN/cuBLAS 的调用。

显存管理值得单独一提，因为训练时「显存只涨不跌」的现象就从这里来。
CUDA 的 `cudaMalloc` 是同步调用，频繁申请释放既慢又碎。
PyTorch 自己写了一个**缓存分配器**
（`c10/cuda/CUDACachingAllocator.cpp`）：

```cpp
// c10/cuda/CUDACachingAllocator.cpp:134-142
// With this allocator, allocations and frees should logically be considered
// "usages" of the memory segment associated with streams, just like kernel
// launches. The programmer must insert the proper synchronization if memory
// segments are used from multiple streams.
//
// The library provides a recordStream() function to help insert the correct
// synchronization when allocations are used on multiple streams. This will
// ensure that the block is not reused before each recorded stream completes
// work.
```

策略：`cudaMalloc` 一大块，切成块（block）池化复用；tensor 释放时
块**不还给驱动**，留在池里等下一次申请。效果是速度快，
副作用是进程侧的显存占用只增不减——`torch.cuda.empty_cache()`
做的事就是把池里闲置的块还给驱动。

分配器本体是 `c10/cuda/CUDACachingAllocator.cpp:DeviceCachingAllocator`，
它的块拆分、流感知、碎片整理
是后续 CUDA 系列的内容。

### 4.7 三个横切面

有三个能力不站在某一层，而是横着切过所有层：

**分布式（`torch/csrc/distributed/c10d/`）。** 把「一组进程」抽象成
一个进程组基类（`torch/csrc/distributed/c10d/ProcessGroup.hpp:ProcessGroup`）：

```cpp
// torch/csrc/distributed/c10d/ProcessGroup.hpp:58-78
// ProcessGroup is a base class that captures collective and point to
// point communication in a fixed set of processes.
//
// The functions specified in the class below describe the API alone;
// implementations are provided in subclasses.
//
// Every function that performs I/O is executed asynchronously by a
// thread pool owned by the ProcessGroup (by default). They return an
// object that can be used to wait for completion or error.
//
// The ProcessGroup can instantiate subgroups with fewer or an equal
// number of members. Implementations must take care that multiple
// process groups can be used in parallel and synchronize accordingly.
//
// The ProcessGroup assumes a fixed set of processes. If the set
// changes, existing instances must be destructed and instantiation
// and initialization must start from scratch. For members of the
// process group to find each other (referred to as rendezvous from
// hereon)
//
class TORCH_API ProcessGroup : public torch::CustomClassHolder {
```

集合通信（all_reduce/broadcast…）定义在基类，实现在子类
（NCCL、Gloo 等后端），I/O 默认异步跑在自己的线程池里。
DDP、FSDP 都是这一层的使用者。

**编译（`torch/_dynamo/`、`torch/_inductor/`）。** Python 函数的字节码
被 dynamo 捕获成图（入口在 `torch/_dynamo/convert_frame.py:convert_frame`），
经 FX 图变换与自动微分改写，最后由 inductor
生成 Triton/C++ 代码。

整条流程绕着第四节的分发器转：生成的代码以新的 dispatch
形式挂回算子表。

```mermaid
flowchart LR
    A["Python 函数"] --> B["dynamo 捕获<br/>字节码到 FX 图"]
    B --> C["图变换与分解<br/>AOTAutograd"]
    C --> D["inductor 代码生成"]
    D --> E["Triton / C++ kernel"]
    E --> F["挂回算子表<br/>后续调用直接走编译产物"]
```

**C++ 前端（LibTorch）。** 同一套张量与 autograd 有一份纯 C++ 的 API
（`torch/csrc/api/include/torch/all.h`）：

```cpp
// torch/csrc/api/include/torch/all.h:11-20（节选）
#include <torch/autograd.h>
#include <torch/cuda.h>
#include <torch/data.h>
#include <torch/enum.h>
#include <torch/fft.h>
#include <torch/jit.h>
#include <torch/mps.h>
#include <torch/nested.h>
#include <torch/nn.h>
#include <torch/optim.h>
```

它就是「去掉 Python 皮」的那几层：部署到没有 Python 的环境时，
C++ 程序直接链接 libtorch，穿过 4.1/4.2 两层，
从 4.3 的张量本体开始用。

---

## 五、一条竖线：nn.Linear 的一次 forward

架构图要能落地才算数。把这六层叠回去，看
`y = model(x)`（`model` 是 `nn.Linear`）从上到下经过什么：

```mermaid
sequenceDiagram
    participant M as nn.Linear.forward
    participant F as F.linear
    participant TH as THPVariable 壳
    participant D as Dispatcher
    participant K as CUDA kernel
    M->>F: F.linear(input, weight, bias)
    F->>TH: Python Tensor 转 at::Tensor
    TH->>D: 调 aten::linear<br/>带上张量的 DispatchKeySet
    D->>D: 查算子表，选实现
    D->>K: CUDA 实现执行矩阵乘
    K-->>D: 结果写入新 TensorImpl
    D-->>TH: 返回 at::Tensor
    TH-->>F: 包成 Python Tensor
```

| 跳 | 发生什么 | 所在层 |
| --- | --- | --- |
| `forward` 转发 | 一行 Python，参数早已是张量 | ① Python API |
| `F.linear` → C++ | 越过绑定边界，参数解开壳 | ② 边界 |
| `aten::linear` 分发 | 按 DispatchKeySet 查表选实现 | ④ 分发 |
| （带梯度时）autograd 先接 | 记账节点入图，再重新分发 | ⑤ 自动微分 |
| kernel 执行 | CUDA 上算矩阵乘，结果落新块 | ⑥ 设备后端 |

值得注意：③算子层在这条竖线里既是被分发的对象，
也是分发表的**内容**——`aten::linear` 的实现注册在表里，
调用时被表选中。竖线走一遍，「同一行代码在不同设备上都能跑」
就不是口号了：变的只有分发表选中的那个 kernel，
张量语义一成不变。

反向再走一遍同一条竖线，方向相反：kernel 算出输出的梯度，
autograd 引擎沿前向记的图把梯度传回每个 `Parameter`，
最后 Python 侧的 `.grad` 更新——整条合集要拆开的就是这两个方向。

给 [Linear 前向](/labs/pytorch/#linear)一行三个特征，再去掉偏置。输出哪两个数会变？把输入长度改成 2，又会停在哪一步？

---

## 六、为什么是这些层（取舍）

分层不是画出来的，是三个真实的约束逼出来的：

**约束一：Python 的生态与 C++ 的性能都要。** 深度学习的用户
在 Python 里（数据、实验、可视化全在 Python 生态），
但矩阵运算的速度在 C++/汇编里。答案是把边界压到最薄——
Python 层只做组织（4.1 的 forward 一行就是证据），
一过 `torch._C` 全是 C++。

这也解释了为什么 PyTorch 的 profiling 常常「Python 时间可以忽略」：
时间都花在壳的下面。

**约束二：同一套语义要落在不同设备上。** CPU、CUDA、MPS、
将来的新硬件，如果各写一套调用入口，用户代码就要按设备分叉。
分发器（4.4）把「选哪个实现」收口成一个机制：调用方只管报
自己的能力标签，表来挑实现。副产品是横切能力全都免费搭了车——
autograd、compile、profiler 各自是一个 key，
不需要改任何算子实现就能全局生效。

**约束三：梯度计算有自己的调度需求。** 反向图有分支、有汇合、
跨设备，朴素的递归既慢又浪费并行度（4.5）。
autograd 因此是引擎而不是函数——这是 PyTorch 与
「手工推导梯度」时代真正的分水岭。

三个横切面各有存在理由，但共享同一个判断：
**不动六层的主干，用旁路机制扩能力**。分布式不改算子语义，
编译不改 Python 语义，C++ 前端不改计算语义。
这也是读 PyTorch 源码时判别「这是不是核心路径」的实用标准：
要动主干的能力（比如加一种设备），一定穿过分发器；
不需要穿过的（比如新的通信后端），是横切面的子类。

---

## 七、带走一张速查表：源码入口清单

| 想看什么 | 去哪 |
| --- | --- |
| 张量本体的字段与构造 | `c10/core/TensorImpl.h:TensorImpl` |
| 能力标签的枚举 | `c10/core/DispatchKey.h:DispatchKey` |
| 分发器的接口与算子表 | `aten/src/ATen/core/dispatch/Dispatcher.h:Dispatcher` |
| `import torch` 装载依赖 | `torch/__init__.py:_load_global_deps` |
| `import torch` 的最后一跳 | `torch/__init__.py:USE_GLOBAL_DEPS` |
| 扩展初始化与方法表 | `torch/csrc/Module.cpp:THPModule_initExtension`、`torch/csrc/Module.cpp:TorchMethods` |
| Python 张量壳 | `torch/csrc/autograd/python_variable.h:THPVariable` |
| 反向引擎的入口 | `torch/csrc/autograd/engine.cpp:Engine::execute` |
| 就绪队列 | `torch/csrc/autograd/engine.cpp:ReadyQueue::push` |
| CUDA 缓存分配器 | `c10/cuda/CUDACachingAllocator.cpp:DeviceCachingAllocator` |
| 集合通信的基类 | `torch/csrc/distributed/c10d/ProcessGroup.hpp:ProcessGroup` |
| dynamo 捕获入口 | `torch/_dynamo/convert_frame.py:convert_frame` |
| C++ 前端的伞形头文件 | `torch/csrc/api/include/torch/all.h` |
| 算子定义的单一来源 | `aten/src/ATen/native/native_functions.yaml` |
| 代码生成器 | `tools/`（读生成的代码，先读它的输入） |

这张地图上的每一层都值得单独一章，本合集后续按地图展开：
张量与分发的细节、autograd 引擎的调度、CUDA 后端与显存账、
分布式通信、编译链路——各占一个系列，从这张速查表出发进源码。

如果想先把地图最底下那层（硬件）看一遍再回来，
[从 CPU 到 GPU：三种编程范式](../../../gpu-systems/L1-cpu-to-gpu/cpu-to-gpu-paradigm/index.md)
讲的是 PyTorch 之下那层的分工；理解了 kernel 从哪里来，
这张图里的⑥层会更好读。
