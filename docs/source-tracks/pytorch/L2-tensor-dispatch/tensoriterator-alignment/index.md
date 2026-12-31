---
description: "kernel 拿到的总是对齐好的等长内存——三笔账（广播形状、类型提升、维度重排）怎么在循环开始前算清：stride 0 的骗术、result_type 的状态机、按步长排序再合并维度，最后 SIMD 循环的三条路。"
difficulty: 3
---

# TensorIterator：把不对齐的张量对齐

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 基于 PyTorch trunk 源码（本机 `/work/ai/cwork/pytorch`，`version.txt` = 2.17.0a0，commit `6dfe25f39f8`，2026-12-04；文中引用的行号与代码块全部按这棵树核验）拆 TensorIterator 的 build 全程：广播形状与 stride 0、类型提升的 result_type 状态机、维度按步长重排与合并、输出分配的快慢两条路，最后进 VectorizedLoop2d 的三条循环路径 | 2026-12-14 |

```python
a = torch.randn(3, 1)   # float32, shape (3, 1)
b = torch.randn(4)      # float64, shape (4,)
c = a + b               # float64, shape (3, 4)
```

这次连用三个不对齐：形状差两维（要广播）、dtype 不同（要提升）、
`b` 在内存里只有四个数（要被「读三遍」）。但 kernel 本体拿到的
从来不是这些麻烦——[上一篇](./dispatcher-add-journey/index.md)的结尾，
`add_stub` 收到的 iterator 已经把两段**等长、对齐**的内存准备好了，
kernel 只剩「逐元素相加」。

从三个不对齐到一个对齐，中间那层就是 TensorIterator。

这篇文章跟着 `build()` 走：八道工序各自在哪一行、广播的
「步长骗术」怎么让重复读数据变成零成本、类型提升用的是哪套规则、
维度为什么要重排再合并、以及最后的循环为什么有三条路。
你见过的 `The size of tensor a (...) must match the size of tensor b (...)`
也从这里来——那是广播规则的 TORCH_CHECK 原文。

本文假设你读过本系列前两篇（六层地图、分发全链），知道步长
（stride）是「跳到下一元素要走多少字节」；不需要提前了解
TensorIterator 的任何术语，出现即解释。

---

## 一、kernel 作者眼里的 iterator：一个 config 加两个 lambda

先看使用面。每个手写的 CPU kernel 都长这个形状——
树里的活样例，`ldexp`（`aten/src/ATen/native/BinaryOps.cpp:_ldexp_int_exponent`）：

```cpp
// aten/src/ATen/native/BinaryOps.cpp:1580-1587
  auto iter = TensorIteratorConfig()
    .check_all_same_dtype(false)
    .add_output(result)
    .add_const_input(self)
    .add_const_input(other)
    .build();

  ldexp_stub(iter.device_type(), iter);
```

`TensorIteratorConfig` 是一份声明式清单：谁是输出、谁是输入、
要不要检查同 dtype。`build()` 之后拿到一个迭代器——它不是迭代器
模式里那个「指针」，而是一份**执行计划**：广播后的形状、
每个张量按维度的字节步长、输出该在哪块内存。
kernel 拿着这份计划开循环。

`add` 的生成版本同理，只是 config 由 codegen 组出，树里能看到的
只有 yaml 里那行 `structured_inherits: TensorIteratorBase`
（见[上一篇](./dispatcher-add-journey/index.md)第五节）。

而循环怎么写，`Loops.h` 的文件头就是说明书
（`aten/src/ATen/native/cpu/Loops.h`）：

```cpp
// aten/src/ATen/native/cpu/Loops.h:3-13
// This file provides two functions to help write elementwise kernels:
//
//   cpu_kernel(TensorIterator iter, <lambda>)
//   cpu_kernel_vec(TensorIterator iter, <lambda>, <vec_lambda>)
//
// Both functions may generate vectorized code. The cpu_kernel implementation
// relies on the compiler's auto-vectorization. The cpu_kernel_vec
// implementation uses x86 SIMD intrinsics when available. These functions
// are only intended to be used in the ATen/native/cpu subdirectory, since files
// in other directories are not compiled with AVX/AVX2 enabled. See README.md
// for more details.
```

kernel 作者只提供两个 lambda：标量版和向量化版（一个数、八个数）。
遍历、广播、越界、并行都不归他管——全在 iterator 里。
最后一句注释还划了条编译边界：只有 `ATen/native/cpu/` 下的文件
开 AVX/AVX2，别处的代码写不出 SIMD。

`build()` 内部是一条八道工序的流水
（`aten/src/ATen/TensorIterator.cpp:build`）：

```cpp
// aten/src/ATen/TensorIterator.cpp:1482-1510
void TensorIteratorBase::build(TensorIteratorConfig& config) {
  // populate some persistent configuration fields
  is_reduction_ = config.is_reduction_;
  enforce_linear_iteration_ = config.enforce_linear_iteration_;

  // fill in operands_ based on configuration
  populate_operands(config);
  // set is_output and is_read_write flags on appropriate tensors
  mark_outputs();
  // Check that the outputs have no internal overlap
  // and do not share memory with inputs.
  compute_mem_overlaps(config);
  // compute the broadcasted shape
  compute_shape(config);
  // mark outputs for resizing if necessary
  mark_resize_outputs(config);
  // compute the result dtype and device
  compute_types(config);
  // try fast setup output tensor, if failed, fallback to normal setup
  if (!fast_set_up(config)) {
    // compute each tensor's stride after broadcasting
    compute_strides(config);
    // re-order dimensions to improve coalescing
    reorder_dimensions();
    // allocate the output tensor if it's not provided
    allocate_or_resize_outputs();
    // coalesce adjacent dimensions when possible
    if (!is_meta_) coalesce_dimensions();
  }
```

文章剩下的部分就是这串函数名，按顺序逐个拆。前半是三笔账：

```mermaid
flowchart LR
    A["收参数、定输出<br/>重叠检查"] --> B["compute_shape<br/>广播形状"]
    B --> C["compute_types<br/>公共 dtype 与设备"]
    C --> D{"fast_set_up<br/>全是连续张量?"}
```

后半是慢路的四道工序（快路直接跳到分配输出）：

```mermaid
flowchart LR
    E["compute_strides<br/>广播维 stride 置 0"] --> F["reorder_dimensions<br/>按步长重排维度"]
    F --> G["allocate_or_resize_outputs"]
    G --> H["coalesce_dimensions<br/>合并相邻维度"]
    H --> I["执行计划就绪<br/>kernel 开循环"]
```

---

## 二、形状账：广播与那句报错

`compute_shape` 的工作是把各张量的形状从右往左对齐，核心一行是
`shape_ = infer_size_dimvector(shape_, shape)`。规则本体在
`infer_size_impl`（`aten/src/ATen/ExpandUtils.cpp:infer_size_impl`）：

```cpp
// aten/src/ATen/ExpandUtils.cpp:24-41
  for (ptrdiff_t i = ndim - 1; i >= 0; --i) {
    ptrdiff_t offset = ndim - 1 - i;
    ptrdiff_t dimA = dimsA - 1 - offset;
    ptrdiff_t dimB = dimsB - 1 - offset;
    auto sizeA = (dimA >= 0) ? a[dimA] : 1;
    auto sizeB = (dimB >= 0) ? b[dimB] : 1;

    // If we know for sure one of them is 1, we are done.
    // otherwise for unbacked we assume non-broadcasting path.
    // Unbacked semantics should match python infer_size fake_impl.
    if (!TORCH_GUARD_OR_FALSE(sym_eq(sizeA, 1)) && !TORCH_GUARD_OR_FALSE(sym_eq(sizeB, 1))) {
      TORCH_MAYBE_SYM_CHECK(sym_eq(sizeA, sizeB),
          "The size of tensor a (", sizeA,
          ") must match the size of tensor b (", sizeB,
          ") at non-singleton dimension ", i);
    }
    // 1s map to the other size (even 0).
    expandedSizes[i] = TORCH_GUARD_OR_FALSE(sym_eq(sizeA, 1)) ? sizeB : sizeA;
```

从右往左逐维扫：越界的维度当 1；两边都不是 1 又不相等——
当场 TORCH_CHECK。`(3, 1)` 对 `(4,)` 的对齐过程：

| 步 | a 的维 | b 的维 | 结果 |
| --- | --- | --- | --- |
| 最右 | 1 | 4 | 一边是 1 → 取 4 |
| 中间 | 3 | 越界，按 1 处理 | 一边是 1 → 取 3 |
| 结果 | (3, 1) | (4,) | **(3, 4)** |

反过来，`torch.randn(3, 2) + torch.randn(4)` 会在最右维撞上
「3 和 4 都不是 1」——你背得出的报错就是上面 `infer_size_impl` 里那句 `TORCH_MAYBE_SYM_CHECK` 拼出来的：

> `The size of tensor a (3) must match the size of tensor b (4) at non-singleton dimension 1`

形状有了，第二步是给每个张量算「在这个形状下怎么走」。
广播的代价优雅到接近零——**大小为 1 的维度，步长直接写 0**
（`aten/src/ATen/TensorIterator.cpp:compute_strides`）：

```cpp
// aten/src/ATen/TensorIterator.cpp:1269-1276
      for (const auto i : c10::irange(original_shape.size())) {
        // see NOTE: [Computing output strides]
        if (original_shape[i] == 1 && shape_[offset + i] !=1) {
          op.stride_bytes[offset + i] = 0;
        } else {
          op.stride_bytes[offset + i] = original_stride[i] * element_size_in_bytes;
        }
      }
```

步长为 0 意味着「沿这一维走一步」什么都不用做：循环天真地
走过 (3, 4) = 12 个位置，`b` 的指针在第一维上根本不动——
四个数被读了三遍，但循环体对此**一无所知**。广播因此不需要
任何特判代码，它被折算成了乘法里的一个 0：

```mermaid
flowchart LR
    subgraph A["a: (3,1) f32"]
        A1["stride: 4B, 4B"]
    end
    subgraph B["b: (4,) f64 → 视作 (1,4)"]
        B1["stride: 0, 8B<br/>第一维步长 0 = 原地踏步"]
    end
    subgraph C["广播后 (3,4)"]
        C1["12 个位置统一遍历"]
    end
    A --> C
    B --> C
```

在[广播与步长](/labs/pytorch/#broadcast)里，先用长度 3 的行向量，再用长度 2 的列向量。追踪同一个输出位置 `[1,2]`，它们各从存储的哪个位置取值？

---

## 三、dtype 账：与 `torch.result_type` 同一套规则

`compute_types` 先扫一遍操作数，记下有没有输入 dtype 不一致；
有的话才走真正的提升计算（`aten/src/ATen/TensorIterator.cpp:compute_common_dtype`）：

```cpp
// aten/src/ATen/TensorIterator.cpp:307-320
ScalarType TensorIteratorBase::compute_common_dtype() {
  at::native::ResultTypeState state = {};
  for (const auto& op : operands_) {
    if (op.is_output) {
      continue;
    }

    state = at::native::update_result_type_state(op.tensor(), state);
  }

  common_dtype_ = at::native::result_type(state);
  TORCH_INTERNAL_ASSERT(common_dtype_ != ScalarType::Undefined);

  return common_dtype_;
```

值得注意的不是这几行本身，而是它调的那对函数：
`update_result_type_state` / `result_type`
（声明在 `aten/src/ATen/native/TypeProperties.h:update_result_type_state`）——
**与 `torch.result_type()` 完全同一套**。

所以「float32 加 float64 得 float64」不是 iterator 的私货，
是全站统一的类型提升规则；你在 Python 里问
`torch.result_type(a, b)` 得到的答案，就是 iterator 在 C++ 里
算的答案。

提升的落点分两层：输入先被提升到公共 dtype
（`promote_inputs_to_common_dtype` 路径，用 cast 包一层），
输出在分配时直接按公共 dtype 开。

`enforce_safe_casting_to_output_` 开着时（比如 `out=` 指定了
一个放不下的 dtype），还会多一道「公共 dtype 能否安全收进输出」
的检查。这些开关都在
`TensorIteratorConfig` 上，由每个算子按需声明——第一节那个
`check_all_same_dtype(false)` 就是其中之一。

---

## 四、内存账：重排维度再合并

形状和 dtype 定了，还差最后一件事：让循环**走得顺**。
CPU 的 SIMD 喜欢连续内存，而张量的维度顺序（C 连续是最后一维最快）
未必让最内层循环踩在连续地址上。两步整理：

**第一步，按步长给维度排序**（`aten/src/ATen/TensorIterator.cpp:reorder_dimensions`）：

```cpp
// aten/src/ATen/TensorIterator.cpp:227-240
void TensorIteratorBase::reorder_dimensions() {
  // Sort the dimensions based on strides in ascending order with reduced dims
  // at the front. NOTE: that this inverts the order of C-contiguous tensors.
  // strides[0] is the fastest moving dimension instead of strides[ndim - 1].
  // See NOTE: [Computing output strides] and inline  comments for more detailed description

  perm_.resize(ndim());
  if (ndim() == 1) {
    perm_[0] = 0;
    return;
  }

  // initialize perm with n-1, n-2, ..., 1, 0
  std::iota(perm_.rbegin(), perm_.rend(), 0);
```

注释里那句「this inverts the order of C-contiguous tensors」
是理解 iterator 的钥匙之一：重排之后，iterator 的**第 0 维**
是步长最小的（最快移动）——与 C 连续张量「最后一维最快」正好相反。
kernel 从此不必关心输入原本是什么布局：反正 perm 已经把
「最快的方向」放在了最内层。

**第二步，能合并的相邻维度直接捏扁**（`aten/src/ATen/TensorIterator.cpp:coalesce_dimensions`）：

```cpp
// aten/src/ATen/TensorIterator.cpp:617-637
void TensorIteratorBase::coalesce_dimensions() {
  if (ndim() <= 1) {
    return;
  }

  // We can coalesce two adjacent dimensions if either dim has size 1 or if:
  // shape[n] * stride[n] == stride[n + 1].
  auto can_coalesce = [&](int dim0, int dim1) {
    auto shape0 = shape_[dim0];
    auto shape1 = shape_[dim1];
    if (shape0 == 1 || shape1 == 1) {
      return true;
    }
    for (const auto i : c10::irange(ntensors())) {
      auto& stride = operands_[i].stride_bytes;
      if (shape0 * stride[dim0] != stride[dim1]) {
        return false;
      }
    }
    return true;
  };
```

合并判据一行：`shape[n] * stride[n] == stride[n+1]`——
「沿前一维走一步的跨度」恰好等于「沿后一维走一步的跨度」时，
两维在内存上是一条直线，捏成一维 `(3×4,)` 不损失任何信息。
一个 (3,4) 的 C 连续张量经过重排 + 合并，最终就是一条
长度 48 字节的直线——多维问题在一维循环里结束：

```mermaid
flowchart LR
    subgraph Before["重排前（C 连续 (3,4)）"]
        D1["dim0: 3 行, stride 32B<br/>dim1: 4 列, stride 8B"]
    end
    subgraph Mid["reorder：按步长排序"]
        D2["dim0: 4 列, stride 8B<br/>dim1: 3 行, stride 32B"]
    end
    subgraph After["coalesce：32 = 4*8 成立"]
        D3["dim0: 12, stride 8B<br/>一条直线"]
    end
    Before --> Mid --> After
```

整理完的执行计划还有一个布尔查询接口
（`aten/src/ATen/TensorIterator.cpp:is_contiguous`）：

```cpp
// aten/src/ATen/TensorIterator.cpp:785-793
bool TensorIteratorBase::is_contiguous() const {
  if (numel() == 1) {
    return true;
  }
  if (ndim() != 1) {
    return false;
  }
  return has_contiguous_first_dim();
}
```

重排 + 合并之后「ndim 为 1 且首维连续」——这个判断是第六节
循环选路的开关。

---

## 五、分支与兜底：快路、32 位、并行切片

回到 build 流水：如果所有张量都是连续的，`fast_set_up`
（`aten/src/ATen/TensorIterator.cpp:fast_set_up`）直接跳过重排与合并
——连续张量的形状天然就是最优排布，连输出分配都按连续格式一步到位。
最常见的大张量逐元素运算走的就是这条快路。

如果张量太大，还有一层切分。`can_use_32bit_indexing`
（`aten/src/ATen/TensorIterator.cpp:can_use_32bit_indexing`）检查总元素数和
每个操作数的最大偏移是否都在 int32 范围内：

```cpp
// aten/src/ATen/TensorIterator.cpp:1281-1296
bool TensorIteratorBase::can_use_32bit_indexing() const {
  int64_t max_value = std::numeric_limits<int32_t>::max();
  if (numel() > max_value) {
    return false;
  }
  for (auto& op : operands_) {
    int64_t max_offset = 1;
    for (const auto dim : c10::irange(ndim())) {
      max_offset += (shape_[dim] - 1) * op.stride_bytes[dim];
    }
    if (max_offset > max_value) {
      return false;
    }
  }
  return true;
}
```

超了就用 `split()` 沿最大维一分为二，递归处理——32 位索引更快，
代价是超过 2³¹ 个元素时要切成多段。执行时的并行切片也在这里：
`for_each` 按粒度把任务分给线程池
（`aten/src/ATen/TensorIterator.cpp:for_each`）：

```cpp
// aten/src/ATen/TensorIterator.cpp:742-754
void TensorIteratorBase::for_each(loop2d_t loop, int64_t grain_size) {
  int64_t numel = this->numel();
  if (numel == 0) {
    return;
  } else if (numel < grain_size || at::get_num_threads() == 1) {
    serial_for_each(loop, {0, numel});
    return;
  } else {
    at::parallel_for(0, numel, grain_size, [&](int64_t begin, int64_t end) {
      serial_for_each(loop, {begin, end});
    });
  }
}
```

小于 `grain_size`（默认约 32K 个元素）不值得起线程，串行做完；
大任务按 numel 均分给线程池。同一个 kernel 函数不用改一行，
就同时获得了「小任务不亏、大任务吃满核」的行为。

---

## 六、循环本体：三条路的分岔

一切就绪，进入循环。选路逻辑在 `operator()`
（`aten/src/ATen/native/cpu/Loops.h:VectorizedLoop2d`）：

```cpp
// aten/src/ATen/native/cpu/Loops.h:298-324
  void operator()(char** base, const int64_t *strides, int64_t size0, int64_t size1) {
    data_t data;
    std::copy_n(base, ntensors, data.data());
    const int64_t *outer_strides = &strides[ntensors];

    if (is_contiguous<traits>(strides)) {
      for ([[maybe_unused]] const auto i : c10::irange(size1)) {
        vectorized_loop(data.data(), size0, 0, op, vop);
        advance(data, outer_strides);
      }
    } else {
      using Indices = std::make_index_sequence<traits::arity>;
      unroll_contiguous_scalar_checks<traits>(strides, Indices{}, [&](size_t idx) {
        if (idx) {
          for ([[maybe_unused]] const auto i : c10::irange(size1)) {
            vectorized_loop(data.data(), size0, idx, op, vop);
            advance(data, outer_strides);
          }
        } else {
          for ([[maybe_unused]] const auto i : c10::irange(size1)) {
            basic_loop(data.data(), strides, 0, size0, op);
            advance(data, outer_strides);
          }
        }
      });
    }
  }
```

三条路，按快慢排序：

1. **全连续** → `vectorized_loop`：SIMD 全速，一次灌一个向量宽度；
2. **不连续，但有输入是「步长 0 的广播标量」** → 仍走
   `vectorized_loop`，只是把那个标量预先灌进一个向量寄存器
   （`S` 参数指明哪个位置是广播源）——第二节那个「步长 0 的骗术」
   在这里兑现：广播维度在循环里根本不出现；
3. **真正散乱的内存** → `basic_loop` 标量逐元素，靠编译器
   自动向量化兜底。

第一条路的主循环值得细看——两倍向量宽度展开加尾巴处理
（`aten/src/ATen/native/cpu/Loops.h:vectorized_loop`）：

```cpp
// aten/src/ATen/native/cpu/Loops.h:241-256
  Vec opt_scalar = Vec(S > 0 ? c10::load((scalar_t*)data[S]) : scalar_t(0));
  int64_t i = 0;
  for (; i <= n - 2 * Vec::size(); i += 2 * Vec::size()) {
    auto args1 = dereference_vec<traits>(&data[1], opt_scalar, S, i);
    auto args2 = dereference_vec<traits>(&data[1], opt_scalar, S, i + Vec::size());
    auto out1 = std::apply(vop, std::move(args1));
    auto out2 = std::apply(vop, std::move(args2));
    out1.store(data[0] + i * sizeof(scalar_t));
    out2.store(data[0] + (i + Vec::size()) * sizeof(scalar_t));
  }
  for (; i < n; i += Vec::size()) {
    const int64_t count = std::min(static_cast<int64_t>(Vec::size()), n - i);
    auto args = dereference_vec_partial<traits>(&data[1], opt_scalar, S, i, count);
    auto out = std::apply(vop, std::move(args));
    out.store(data[0] + i * sizeof(scalar_t), count);
  }
```

主循环每次吃 `2 * Vec::size()` 个元素（两次加载、两次计算、
两次存储，给 CPU 的乱序执行留出重叠空间）；尾巴单独处理，
`count` 不足一个向量宽度时用带掩码的部分加载/存储收尾。

```mermaid
flowchart TB
    A["循环入口<br/>VectorizedLoop2d"] --> B{"所有张量连续?"}
    B -- 是 --> C["路 1：vectorized_loop<br/>SIMD 全速"]
    B -- 否 --> D{"有步长 0 的<br/>广播标量输入?"}
    D -- 是 --> E["路 2：vectorized_loop(S)<br/>标量预灌向量寄存器"]
    D -- 否 --> F["路 3：basic_loop<br/>标量 + 编译器自动向量化"]
    C --> G["外层维度前进一格<br/>advance"]
    E --> G
    F --> G
    G --> A
```

---

## 七、终局时序与速查清单

三笔账合起来，`a + b`（(3,1) f32 加 (4,) f64）从 build 到循环：

```mermaid
sequenceDiagram
    participant K as 生成的 add kernel
    participant B as build()
    participant S as shape 账
    participant T as dtype 账
    participant M as 内存账
    participant L as VectorizedLoop2d
    K->>B: config（输出 + 两个输入）
    B->>S: compute_shape
    S-->>B: (3,4)，检查不过就报错
    B->>T: compute_types
    T-->>B: common dtype = float64
    B->>M: fast_set_up 失败 → strides/reorder/coalesce
    M-->>B: 一维 12 元素的直线
    B-->>K: 执行计划
    K->>L: cpu_kernel_vec（标量 lambda + 向量 lambda）
    L-->>K: f64 SIMD，广播侧步长 0
```

| 想看什么 | 去哪 |
| --- | --- |
| build 的八道工序 | `aten/src/ATen/TensorIterator.cpp:build` |
| 广播规则与经典报错 | `aten/src/ATen/ExpandUtils.cpp:infer_size_impl` |
| 广播维步长置 0 | `aten/src/ATen/TensorIterator.cpp:compute_strides` |
| 类型提升（与 result_type 同源） | `aten/src/ATen/TensorIterator.cpp:compute_common_dtype` |
| 维度按步长重排 | `aten/src/ATen/TensorIterator.cpp:reorder_dimensions` |
| 相邻维度合并的判据 | `aten/src/ATen/TensorIterator.cpp:coalesce_dimensions` |
| 「是否连续」的判定 | `aten/src/ATen/TensorIterator.cpp:is_contiguous` |
| 32 位索引检查与切分 | `aten/src/ATen/TensorIterator.cpp:can_use_32bit_indexing` |
| 并行切片的粒度 | `aten/src/ATen/TensorIterator.cpp:for_each` |
| 循环三条路的分岔 | `aten/src/ATen/native/cpu/Loops.h:VectorizedLoop2d` |
| SIMD 主循环与尾巴 | `aten/src/ATen/native/cpu/Loops.h:vectorized_loop` |
| kernel 作者的使用面 | `aten/src/ATen/native/cpu/Loops.h` |

到这里，[L2 系列](/learning/pytorch/L2/)的两层地基都拆完了：
分发层回答「谁来做」，TensorIterator 回答「怎么把原料备齐」。
剩下那半句「做完之后梯度怎么流回来」是 autograd 引擎的事，
本合集后续专章拆它。

想看同一套「对齐再计算」思想在 GPU 上的做法，
[矩阵乘的三代优化](../../../gpu-systems/L3-perf-tuning/dsl-and-library-kernels/index.md)
讲的是分块与共享内存——同样的「把访存整理好，计算才快」，
代价模型换成了显存带宽。
