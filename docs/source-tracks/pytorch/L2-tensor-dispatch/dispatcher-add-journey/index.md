---
description: "沿一次 x + 1 走完 PyTorch 的分发全链：生成的 Python 绑定、DispatchKeySet 的位算术、OperatorEntry 的定长表、autograd 的记账与重新分发，到 ufunc codegen 生成的 kernel——为什么你在源码树里找不到 add 的 CPU 实现。"
difficulty: 3
---

# Dispatcher：一次 add 怎么找到它的 kernel

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 基于 PyTorch trunk 源码（本机 `/work/ai/cwork/pytorch`，`version.txt` = 2.17.0a0，commit `6dfe25f39f8`，2026-12-04；文中引用的行号与代码块全部按这棵树核验）沿一次 `x + 1` 拆分发全链：`__add__` 的生成绑定、DispatchKeySet 的两段位编码与 O(1) 索引算术、OperatorEntry 的定长函数表、autograd 层的记账与重新分发、TensorIterator 与 ufunc codegen 生成的 kernel | 2026-12-14 |

`x = torch.randn(4); y = x + 1`

一行 Python，两个问题：`x` 在 CPU 上和 CUDA 上得到的是**两段不同的机器码**，
你的代码一行没改——运行时是谁做的这个决定？以及，想跳进 `add` 的
kernel 里看它怎么算，你会发现在源码树里 grep 不到它的 CPU 实现。

[上一张架构地图](../../L1-overview/pytorch-architecture-map/index.md)把分发层画成了
「按能力标签查函数表」。这篇文章把这句话拆开：表长什么样、标签怎么编码、
查表那几步位运算怎么算出数组下标、autograd 怎么在算数之前插一脚，
最后回答「kernel 去哪了」——它是生成的。

本文假设你读过上一章的六层地图，知道 C++ 的 `std::array` 和位运算；
不需要提前了解 dispatcher 的任何术语，出现即解释。
文中每一处引用都给出 `文件:行号`，代码块与源码逐字一致。

---

## 一、Python 侧：`__add__` 是一张生成的绑定表

`x + 1` 在 Python 里触发的是 `torch.Tensor.__add__`。这个魔术方法的
绑定写在代码生成器的模板里
（`tools/autograd/templates/python_variable_methods.cpp:variable_methods`）：

```cpp
// tools/autograd/templates/python_variable_methods.cpp:1238-1240
  {"__add__", castPyCFunctionWithKeywords(TypeError_to_NotImplemented_<THPVariable_add>), METH_VARARGS | METH_KEYWORDS, nullptr},
  {"__radd__", castPyCFunctionWithKeywords(TypeError_to_NotImplemented_<THPVariable_add>), METH_VARARGS | METH_KEYWORDS, nullptr},
  {"__iadd__", castPyCFunctionWithKeywords(TypeError_to_NotImplemented_<THPVariable_add_>), METH_VARARGS | METH_KEYWORDS, nullptr},
```

三个细节值得停一下：

1. `__add__` 与 `__radd__` 指向**同一个函数** `THPVariable_add`——
   `x + 1` 和 `1 + x` 走同一个入口，参数顺序由生成的函数体处理；
2. `__iadd__`（`x += 1`）指向的是另一个名字 `THPVariable_add_`——
   尾下划线是原地版本 `add_`，它和 `add` 在分发层是**两个算子**；
3. `THPVariable_add` 本身在源码树里不存在：函数体由
   `tools/autograd/gen_python_functions.py` 生成（函数名的拼法在
   `tools/autograd/gen_python_functions.py:get_pycname`，`f"THPVariable_{name}"`），
   内容就是把解析好的参数调进 C++ 分发入口。

标量参数在这一层被消化：`1` 会被包成一个 0 维张量（wrapped number），
所以分发器看到的签名是 `add.Tensor`，而不是另一条 `add.Scalar` 的路。
同一件事在 C++ 内部也有体现——native 层的标量重载就是一层包装
（`aten/src/ATen/native/BinaryOps.cpp:wrapped_scalar_tensor`）：

```cpp
// aten/src/ATen/native/BinaryOps.cpp:1181-1183
Tensor add(const Tensor& self, const Scalar& other, const Scalar& alpha) {
  return at::add(self, wrapped_scalar_tensor(other), alpha);
}
```

从这里开始，控制权交给 C++。整条链的全貌先立起来，后面每一节填一格：

```mermaid
sequenceDiagram
    participant Py as x + 1
    participant B as THPVariable_add（生成）
    participant D as Dispatcher::call
    participant T as OperatorEntry 查表
    participant A as autograd kernel
    participant K as CPU kernel（生成）
    Py->>B: 1 包成 0 维张量
    B->>D: at::_ops::add_Tensor::call
    D->>D: 从参数提取 DispatchKeySet
    D->>T: 按位算术算出数组下标
    T-->>D: Autograd 槽位的 kernel
    D->>A: 调用（记账 + 重新分发）
    A->>T: 剥掉 Autograd 位再查表
    T-->>K: CPU 槽位的 kernel
    K-->>B: 结果写进新 TensorImpl
```

---

## 二、算子表：每个算子一条记录，每条记录一张定长数组

分发器里「表」的单位不是全局一张大表，而是**每个算子一条记录**
（`OperatorEntry`），记录的核心是那张真正的函数表
（`aten/src/ATen/core/dispatch/OperatorEntry.h:dispatchTable_`）：

```cpp
// aten/src/ATen/core/dispatch/OperatorEntry.h:227
  std::array<KernelFunction, c10::num_runtime_entries> dispatchTable_;
```

`std::array<KernelFunction, num_runtime_entries>`——**定长**，
长度是运行期分发键的总数。每个可分发的能力位在这个数组里占一个槽位：
CPU kernel 在 CPU 的槽位，CUDA kernel 在 CUDA 的槽位，autograd 的
包装 kernel 在 autograd 的槽位。

查表因此可以做到最朴素的程度——**算出下标，取元素**
（`aten/src/ATen/core/dispatch/OperatorEntry.h:lookup`）：

```cpp
// aten/src/ATen/core/dispatch/OperatorEntry.h:174-192
  const KernelFunction& lookup(DispatchKeySet ks) const {
    const auto idx = ks.getDispatchTableIndexForDispatchKeySet();
    if (idx == -1) [[unlikely]] {
      reportError(ks.highestPriorityTypeId());
    }
    const auto& kernel = dispatchTable_[idx];
    // A valid kernel *always* has a boxed kernel and *may* have an
    // unboxed kernel. However, we typically do unboxed calls in at::
    // APIs, where the kernel 1) will very likely be valid and 2)
    // should have an unboxed kernel. Checking the unboxed kernel
    // first will allow us to avoid touching the boxed kernel at all
    // in the common case.
    if (!kernel.isValidUnboxed()) [[unlikely]] {
      if (!kernel.isValid()) {
        reportError(ks.highestPriorityTypeId());
      }
    }
    return kernel;
  }
```

没有哈希、没有链表、没有字符串比较：一次位移、一次加法、一次数组
取值。这是分发层能压进每一次算子调用的前提——它必须足够便宜，
因为**每一次** `x + 1` 都要走一遍。

这张表是 `import torch` 时填的（上一章 4.4 节的 `_initExtension`）。
注册的输入是那张 yaml 清单，`add.Tensor` 的条目原文
（`aten/src/ATen/native/native_functions.yaml:add.Tensor`）：

```yaml
# aten/src/ATen/native/native_functions.yaml:540-552
- func: add.Tensor(Tensor self, Tensor other, *, Scalar alpha=1) -> Tensor
  device_check: NoCheck   # TensorIterator
  structured_delegate: add.out
  variants: function, method
  dispatch:
    SparseCPU, SparseCUDA, SparseMPS, SparseMeta, SparseXPU: add_sparse
    SparseCsrCPU, SparseCsrCUDA, SparseCsrMeta, SparseCsrXPU: add_sparse_csr
    MkldnnCPU: mkldnn_add
    ZeroTensor: add_zerotensor
    Meta: add_Tensor_meta
    NestedTensorCPU, NestedTensorHPU, NestedTensorCUDA, NestedTensorXPU: NestedTensor_add_Tensor
  tags: [core, pointwise]
```

读法：`dispatch:` 只登记**特殊**实现（稀疏、Mkldnn、ZeroTensor、Meta）。
密集的 CPU/CUDA 槽位这里看不到——它们由 `structured_delegate: add.out`
接管，答案在第五节。一份 yaml 同时是四个生成器的输入：
Python 绑定、autograd kernel、分发注册、文档签名，都从这里出。

---

## 三、DispatchKeySet：两段位编码与一次乘加算出下标

上一章说每个张量挂着一张能力标签（DispatchKeySet）。它怎么编码、
怎么变成数组下标，是这一篇最值钱的五段位运算。

先看设计自述（`c10/core/DispatchKeySet.h:DispatchKeySet`）：

```cpp
// c10/core/DispatchKeySet.h:50-60
// A representation of a set of DispatchKeys. A DispatchKeySet contains both
// "functionality" bits and "backend bits", and every tensor holds its own
// DispatchKeySet. The Dispatcher implements multiple dispatch by grabbing the
// keyset on every input tensor, or’ing them together, and dispatching to a
// specific piece of functionality. The functionality bits are *ordered*. When
// multiple functionality bits are set, we use the highest priority
// functionality. Similarly, multiple backend bits can theoretically be set if
// you call an operator with multiple tensors from difference devices (e.g. CPU
// and CUDA), although support for mixed device dispatch is limited (the only
// kernels that gracefully handle mixed device inputs for now are cuda kernels
// that take in a scalar cpu tensor).
```

编码规则就三句：

1. **64 位整数**，分「功能位」（高段）与「后端位」（低段）两段；
2. 功能位**有序**——多个功能同时设置时，取优先级最高的那个：
   一个普通张量同时带 Autograd 位和 CPU 后端位，先走 autograd；
3. 多次分发（multiple dispatch）= **把所有张量参数的 key set 按位或**。

「按位或」发生在分发入口。`Dispatcher::call` 的开头
（`aten/src/ATen/core/dispatch/Dispatcher.h:Dispatcher::call`）：

```cpp
// aten/src/ATen/core/dispatch/Dispatcher.h:779-793
template <class Return, class... Args>
C10_ALWAYS_INLINE_UNLESS_MOBILE Return Dispatcher::call(
    const TypedOperatorHandle<Return(Args...)>& op,
    Args... args) const {
  auto dispatchKeySet =
      op.operatorDef_->op.dispatchKeyExtractor()
          .template getDispatchKeySetUnboxed<Args...>(args...);
#if defined(HAS_TORCH_SHOW_DISPATCH_TRACE) || !defined(NDEBUG)
  DispatchTraceNestingGuard debug_guard;
  if (show_dispatch_trace()) {
    detail::_print_dispatch_trace(
        "[call]", toString(op.operator_name()), dispatchKeySet);
  }
#endif
  const KernelFunction& kernel = op.operatorDef_->op.lookup(dispatchKeySet);
```

参数里谁贡献 key 位？每个张量。提取器的工作就是遍历参数、
把张量的 `key_set_` 或起来
（`aten/src/ATen/core/dispatch/DispatchKeyExtractor.h:getDispatchKeySetUnboxed`）：

```cpp
// aten/src/ATen/core/dispatch/DispatchKeyExtractor.h:195-198
  DispatchKeySet getDispatchKeySetUnboxed(const Args&... args) const {
    auto ks = detail::multi_dispatch_key_set(args...);
    return getDispatchKeySetFromRawDispatchKeySet(ks);
  }
```

注意一个容易想歪的点：key set 是**从参数算出来的**，不是从
「这个算子支持什么」算出来的。所以分发回答的问题永远是
「这几个张量需要什么能力」，而不是「add 能在哪些设备上跑」。

然后是位算术。把 64 位 key set 变成函数表下标的全文
（`c10/core/DispatchKeySet.h:getDispatchTableIndexForDispatchKeySet`）：

```cpp
// c10/core/DispatchKeySet.h:484-495
  [[nodiscard]] int getDispatchTableIndexForDispatchKeySet() const {
    auto functionality_idx =
        DispatchKeySet(repr_ >> num_backends).indexOfHighestBit();
    auto offset_and_mask = offsetsAndMasks()[functionality_idx];
    // Mask the functionality bits out first, then right-shift by 1.
    // right-shifting by 1 because everything is zero-indexed.
    // E.g. 000001 (CPU) should give us an offset of 0, 000010 (CUDA) should
    // give us an offset of 1, etc.
    auto backend_idx =
        DispatchKeySet((repr_ & offset_and_mask.mask) >> 1).indexOfHighestBit();
    return offset_and_mask.offset + backend_idx;
  }
```

四步，全在寄存器里：

```mermaid
flowchart LR
    A["64 位 keyset"] --> B["高段：右移 num_backends<br/>取最高功能位"]
    B --> C["查 offsetsAndMasks 表<br/>得 offset 与 mask"]
    C --> D["低段：keyset 与 mask 相与<br/>取最高后端位"]
    D --> E["下标 = offset + backend_idx"]
    E --> F["dispatchTable_ 下标"]
```

| 例子（功能位 → 后端位） | 高段取到 | 低段取到 | 落到哪个槽位 |
| --- | --- | --- | --- |
| Autograd + CPU | Autograd | CPU | autograd 的 CPU 槽位 |
| Autograd + CUDA | Autograd | CUDA | autograd 的 CUDA 槽位 |
| 只有 CPU | CPU | CPU | CPU kernel 槽位 |

优先级最高位赢，这就是「autograd 先于后端」的全部实现——
不是 if-else 分支，是**位序**。

---

## 四、autograd 那一跳：记账 kernel 与重新分发

于是带 `requires_grad=True` 的 `x + y` 落在 autograd 槽位。这个槽位里的
kernel 由另一个生成器产生，其行为规则写在
`tools/autograd/derivatives.yaml:add.Tensor`：

```yaml
# tools/autograd/derivatives.yaml:229-232
- name: add.Tensor(Tensor self, Tensor other, *, Scalar alpha=1) -> Tensor
  self: handle_r_to_c(self.scalar_type(), grad)
  other: handle_r_to_c(other.scalar_type(), maybe_multiply(grad, alpha.conj()))
  result: self_t + maybe_multiply(other_t, alpha)
```

这就是反向公式本身：`∂L/∂self = grad`，`∂L/∂other = grad × alpha`。
前向时生成的 autograd kernel 按它**记账**——两个输入都需要梯度就建一个
加法反传节点，然后把算数本身交回给真正的 kernel：从 key set 里**剥掉
autograd 位**，再走一遍查表。

重新分发的接口注释把这套约定写得很直白
（`aten/src/ATen/core/dispatch/Dispatcher.h:redispatch`）：

```cpp
// aten/src/ATen/core/dispatch/Dispatcher.h:191-197
  // Like call, but intended for use in a redispatch in kernels that have
  // explicitly performed the DispatchKey update calculatulation. This will take
  // the DispatchKeySet completely as is and dispatch to the kernel of the
  // corresponding highest priority key in the set. Note that this version of
  // redispatch treats the inputted DispatchKeySet *as is*, and does NOT mask
  // out the highest priority key. See Note [Plumbing Keys Through The
  // Dispatcher]
```

不带梯度的张量也逃不开这一跳吗？逃不开，但它很便宜：普通张量的
key set 里同样有 autograd 功能位，落进来的 kernel 检查没有梯度要记，
立刻重新分发——多付一次查表的代价。相邻还有一个 `ADInplaceOrView`
功能位，专管原地与视图两件事，注释原文
（`c10/core/DispatchKey.h:ADInplaceOrView`）：

```cpp
// c10/core/DispatchKey.h:255-263
  // ADInplaceOrView key is used by inplace or view ops to register a kernel
  // that does additional setup for future autograd computation.
  //
  // 1. For inplace ops this kernel does version bump
  // 2. For view ops this kernel does `as_view` setup where we properly setup
  //    DifferentiableViewMeta on the view tensors.
  //
  // For other ops it's fallthrough kernel since there's no extra
  // work to do.
```

`x.add_(1)` 会在这层做版本号自增（version bump），`x.view(2, 2)` 在这层
挂视图元数据；普通功能性的 `add` 在这层是直通（fallthrough）。
这三个功能位叠在同一个张量上，一次调用的分发因此是**循环剥皮**：

```mermaid
flowchart TB
    A["keyset：ADInplaceOrView + Autograd + CPU"] --> B["取最高功能位"]
    B --> C{"是 CPU?"}
    C -- 否 --> D["调该功能位的 kernel"]
    D --> E{"kernel 干什么?"}
    E -- "记账/版本号/视图元数据" --> F["剥掉这个功能位<br/>重新查表"]
    F --> B
    C -- 是 --> G["CPU kernel 执行算数"]
    E -- "fallthrough" --> F
```

关键观察：**autograd 不是分发层的特例，是正常乘客**。它和 CUDA 后端、
torch.compile 的新后端、profiler 一样，都是表里的一个槽位。
「一个机制服务所有横切能力」在这篇里第一次落到实处。

---

## 五、落进 kernel：为什么树里找不到 add 的 CPU 实现

autograd 剥掉自己后，key set 只剩 CPU 后端位，下标直指 CPU kernel。
跳进去——**找不到**。`grep -r add_kernel aten/src` 只有量化版；
手写的加法 kernel 在这棵树上不存在，而且不是丢了。

答案在 yaml 的 `add.out` 条目里
（`aten/src/ATen/native/native_functions.yaml:add.out`）：

```yaml
# aten/src/ATen/native/native_functions.yaml:565-571
- func: add.out(Tensor self, Tensor other, *, Scalar alpha=1, Tensor(a!) out) -> Tensor(a!)
  device_check: NoCheck   # TensorIterator
  structured: True
  structured_inherits: TensorIteratorBase
  ufunc_inner_loop:
    Generic: add (AllAndComplex, BFloat16, Half, ComplexHalf)
    ScalarOnly: add (Bool)
```

三个字段把 add 的 kernel 交给了机器：

1. `structured: True`——add.out 是结构化 kernel：输出张量的分配、
   形状推导、广播、类型提升全部先走一遍 TensorIterator（由
   `structured_inherits: TensorIteratorBase` 指定），kernel 本体只管
   「对齐好的两段内存逐元素相加」；
2. `ufunc_inner_loop`——这就是生成指令：`Generic: add` 告诉 codegen
   按所有浮点/复数/半精度类型生成名为 `add` 的向量化内循环，
   `ScalarOnly: add` 补 Bool 这种不能走向量化的标量分支；
3. 生成的文件里有一行注册——它就是模板里这句
   （`torchgen/dest/ufunc.py` 的 `compute_ufunc_cuda`）：

```python
# torchgen/dest/ufunc.py:328
        REGISTER_DISPATCH({stub_sig.name}, &{stub_sig.kernel_name})
```

对 `add` 展开，就是 `REGISTER_DISPATCH(add_stub, &add_kernel)`——
树里 grep 不到的那一行，构建时才落进生成文件。

而「backend 往 stub
里注册自己」这个模式，树里有一个手写的活样例：
MPS 后端
（`aten/src/ATen/native/mps/operations/BinaryKernel.mm:add_mps_kernel`）：

```cpp
// aten/src/ATen/native/mps/operations/BinaryKernel.mm:353
REGISTER_DISPATCH(add_stub, &add_mps_kernel)
```

stub 本体的声明在 `aten/src/ATen/native/BinaryOps.h:add_stub`
（`DECLARE_DISPATCH(structured_binary_fn_alpha, add_stub)`）。

它是个「按设备分发的二级跳板」：`TensorIterator` 准备好后，
结构化 kernel 调 `add_stub(device_type(), iter, alpha)`，
stub 再按设备类型选注册进来的 kernel。

为什么套两层？因为很多算子共享同一个数学形状（逐元素二元运算 +
alpha 缩放），stub 让「为所有设备补齐这个算子」变成
「在每个后端注册一个函数」。

复用的现成例子是减法——`sub` 的 kernel 就是 add 套个负号
（`aten/src/ATen/native/BinaryOps.cpp:sub_out`）：

```cpp
// aten/src/ATen/native/BinaryOps.cpp:435-444
TORCH_IMPL_FUNC(sub_out) (
  const Tensor& self, const Tensor& other, const Scalar& alpha, const Tensor& result
) {
  // Negate in the arithmetic type, preserving -0 and avoiding integer overflow.
  const auto neg_alpha = common_dtype() == kFloat && alpha.isIntegral(false)
      ? Scalar(-alpha.to<float>())
      : -alpha;
  add_stub(device_type(), *this, neg_alpha);
  TORCH_INTERNAL_ASSERT(result.scalar_type() == output().dtype());
}
```

注意注释里的讲究：负 alpha 在算术类型里取负——保住 `-0`，
也躲开整数取负的溢出。一行注释，两个 bug 的墓碑。

```mermaid
flowchart LR
    A["add.Tensor"] -- "structured_delegate" --> B["add.out"]
    B -- "structured_inherits" --> C["TensorIterator<br/>广播 · 类型提升 · 分配"]
    B -- "ufunc_inner_loop" --> D["torchgen 生成<br/>按 dtype 的向量化循环"]
    D -- "REGISTER_DISPATCH" --> E["add_stub<br/>BinaryOps.h"]
    F["MPS 手写kernel<br/>BinaryKernel.mm:add_mps_kernel"] --> E
    G["CPU/CUDA 生成kernel<br/>构建目录里"] --> E
```

---

## 六、终版时序：一次 add 的每一跳与代价

把五节合起来，`x + 1`（x 是普通 CPU 张量，不开梯度）的完整旅程：

| 跳 | 发生什么 | 锚 |
| --- | --- | --- |
| Python → C++ | `__add__` 绑定进生成的 `THPVariable_add`，`1` 包成 0 维张量 | 模板 `python_variable_methods.cpp:variable_methods` |
| 提取 key set | 张量参数的 `key_set_` 按位或 | `DispatchKeyExtractor.h:getDispatchKeySetUnboxed` |
| 算下标 | 高段选功能位、低段选后端位 | `DispatchKeySet.h:getDispatchTableIndexForDispatchKeySet` |
| autograd 短暂接手 | 无梯度可记，立刻重新分发 | `derivatives.yaml:add.Tensor`（有梯度时） |
| ADInplaceOrView 直通 | 功能性 add 在这层是 fallthrough | `DispatchKey.h:ADInplaceOrView` |
| CPU kernel | TensorIterator 备好内存，生成循环逐元素相加 | `native_functions.yaml:add.out` |
| 返回 | 结果落进新 TensorImpl，包回 Python 壳 | 上一章 4.2 |

两层「生成」对称地压住了两端：Python 绑定是生成的
（否则每个算子手写一遍参数解析），CPU/CUDA kernel 也是生成的
（否则每个 dtype × 每个设备手写一遍循环）。

中间夹着的那层——key set 编码、函数表、位算术——是整棵树里
手写最讲究的热路径，也是 torch.compile、profiler、lazy tensor
这些后来者能够**零侵入**挂上
的原因：它们只需要在自己的槽位里放一个 kernel。

CUDA 版的差异只有一处：低段后端位取到 CUDA，槽位里是 CUDA 的
kernel——同一套 yaml、同一张表、同一个循环剥皮。

混合设备（CUDA 张量 + CPU 标量张量）是刻意照顾的特例，
key set 注释的最后一句话承认了边界：只有「cuda kernel 吃标量 cpu 张量」
这一种组合被温柔对待（`c10/core/DispatchKeySet.h:DispatchKeySet`）。

---

## 七、带走一张速查表：分发链的源码入口

| 想看什么 | 去哪 |
| --- | --- |
| `__add__`/`__radd__`/`__iadd__` 的绑定模板 | `tools/autograd/templates/python_variable_methods.cpp:variable_methods` |
| 生成 Python 函数名的拼法 | `tools/autograd/gen_python_functions.py:get_pycname` |
| 分发入口：提 key set + 查表 + 调 kernel | `aten/src/ATen/core/dispatch/Dispatcher.h:Dispatcher::call` |
| 重新分发的接口约定 | `aten/src/ATen/core/dispatch/Dispatcher.h:redispatch` |
| 函数表本体（定长数组） | `aten/src/ATen/core/dispatch/OperatorEntry.h:dispatchTable_` |
| 查表：算下标、取元素、验有效性 | `aten/src/ATen/core/dispatch/OperatorEntry.h:lookup` |
| 参数 key set 的合并 | `aten/src/ATen/core/dispatch/DispatchKeyExtractor.h:getDispatchKeySetUnboxed` |
| 两段位编码的自述 | `c10/core/DispatchKeySet.h:DispatchKeySet` |
| 位算术：key set → 数组下标 | `c10/core/DispatchKeySet.h:getDispatchTableIndexForDispatchKeySet` |
| `add.Tensor` 的算子条目 | `aten/src/ATen/native/native_functions.yaml:add.Tensor` |
| `add.out` 的结构化与生成指令 | `aten/src/ATen/native/native_functions.yaml:add.out` |
| add 的反向公式 | `tools/autograd/derivatives.yaml:add.Tensor` |
| ADInplaceOrView 的职责 | `c10/core/DispatchKey.h:ADInplaceOrView` |
| REGISTER_DISPATCH 的发射模板 | `torchgen/dest/ufunc.py` 的 `compute_ufunc_cuda` |
| stub 注册的手写样例（MPS） | `aten/src/ATen/native/mps/operations/BinaryKernel.mm:add_mps_kernel` |
| 复用 add_stub 的减法 | `aten/src/ATen/native/BinaryOps.cpp:sub_out` |

这条链上还剩一块没有展开的地基：`TensorIterator` 怎么把广播、类型提升、
输出分配这三件麻烦事在 kernel 之前办完——它是结构化 kernel 的
地基，也是很多「形状错误」报错信息的真正出处，本系列后续专章拆它。

想把这一层之下的 GPU 侧先看一遍，
[第一个 CUDA kernel：从向量加法开始](../../../gpu-systems/L2-cuda-kernel/first-cuda-kernel/index.md)
讲的是同一类「逐元素循环」在 GPU 上的写法；读完回头看
`ufunc_inner_loop` 生成的那些循环，会亲切很多。
