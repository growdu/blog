---
description: "view 不复制数据，梯度却要补上逆变换：ViewInfo 与 rev_view_func 怎么把 view 的梯度送回 base、原地修改怎么靠共享版本计数器拦住、expand 的反向为什么是 sum_to——view 与 autograd 的完整接线。"
difficulty: 4
---

# ViewInfo：梯度怎么穿过 view 与原地修改

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 基于 PyTorch trunk 源码（本机 `/work/ai/cwork/pytorch`，`version.txt` = 2.17.0a0，commit `6dfe25f39f8`，2026-12-04；文中引用的行号与代码块全部按这棵树核验）拆 view 与 autograd 的接线：DifferentiableViewMeta 的共享版本计数器、ViewInfo 的正逆函数对、原地改 view 的 rebase 与 CopySlices、原地改 base 的版本检测与惰性重建、expand 的 sum_to 反向 | 2026-12-14 |

```python
base = torch.randn(3, 4, requires_grad=True)
v = base.view(12)      # 没有复制任何数据
v += 1                 # 通过 view 原地改，改的其实是 base
loss = v.sum()
loss.backward()        # base.grad 从哪来？
```

`view` 是 PyTorch 里最常见的零拷贝操作：`v` 和 `base` 共享同一块
内存，`v += 1` 改的就是 `base` 的数据。但站在 autograd 的角度看，
这里藏着三道难题。

**梯度给 `v` 的时候，怎么知道该送到 `base` 手里，还要先变换一次
形状？** **`base` 事后被人原地改了，前向算出的反向函数还作数吗？**
**`expand` 出来的张量，一份梯度对上多份拷贝，该听谁的？**

[上一篇](./engine-backward-execution/index.md)把执行器拆完了——
梯度沿 Edge 流动、按依赖计数就绪。这一篇拆的是 Edge 之外的第三层
元数据：view 张量身上挂的 `DifferentiableViewMeta`。

你如果见过 `RuntimeError: one of the variables needed for gradient
computation has been modified by an inplace operation`，这篇就是
它的完整出处。

本文假设你读过本系列前两篇；知道 `view` 共享存储、`stride` 是
步长即可，其余概念出现即解释。

---

## 一、view 的三重身份：新张量、共享存储、共享版本计数器

`base.view(12)` 产出的 `v` 是一个**新的** TensorImpl——形状变了，
但存储指向同一块内存。autograd 给它挂的元数据不是普通的
AutogradMeta，而是子类 DifferentiableViewMeta，构造函数里有一行
决定性代码（`torch/csrc/autograd/variable.cpp:DifferentiableViewMeta`）：

```cpp
// torch/csrc/autograd/variable.cpp:42-60
DifferentiableViewMeta::DifferentiableViewMeta(
    at::TensorImpl* self_impl,
    std::optional<ViewInfo> backward_info,
    std::optional<ViewInfo> forward_info,
    bool shared_view_info,
    CreationMeta creation_meta)
    : AutogradMeta(self_impl),
      backward_info_(std::move(backward_info)),
      forward_info_(std::move(forward_info)),
      shared_view_info_(shared_view_info),
      creation_meta_(creation_meta) {
  is_view_ = true;
  if (backward_info_.has_value()) {
    self_impl->set_version_counter(
        impl::version_counter(backward_info_.value().base_));
    attr_version_ = self_impl->version_counter().current_version();
    TORCH_INTERNAL_ASSERT(
        backward_info_.value().base_.unsafeGetTensorImpl() != self_impl);
  }
```

`set_version_counter(version_counter(base_))`——**view 不给自己
新建版本计数器，直接挂 base 那一个**。这是整篇的地基：

```mermaid
flowchart LR
    subgraph B["base 的 TensorImpl"]
        B1["Storage（数据）"]
        B2["版本计数器 = 3"]
    end
    subgraph V["view 的 TensorImpl"]
        V1["同一块 Storage"]
        V2["版本计数器 = 同一个 3"]
        V3["DifferentiableViewMeta<br/>ViewInfo: base + 正逆函数"]
    end
    B1 -.共享.- V1
    B2 -.共享.- V2
```

版本计数器是张量的「修改次数」。原地写一次，计数加一
——这是[分发层那篇](../../L2-tensor-dispatch/dispatcher-add-journey/index.md)
讲过的 ADInplaceOrView 功能位的职责之一（原地 op 在这层做
version bump）。计数器共享意味着：**无论通过 base 还是 view 写，
加的都是同一个数**。

谁改过、改了几次，两边看同一个事实。

后面第四节的一切检测都站在这根地基上。

---

## 二、账本上的 view：ViewInfo 与它的逆函数

`v` 需要回答两个问题：「我从哪个 base 来」（`base_`）、
「梯度到我这里，怎么变成 base 的梯度」（一对函数）。
装箱发生在 `as_view`（`torch/csrc/autograd/VariableTypeUtils.h:as_view`
的快速路径）：

```cpp
// torch/csrc/autograd/VariableTypeUtils.h:196-228
inline at::Tensor as_view(
    const at::Tensor& base,
    const at::Tensor& tensor,
    bool is_bw_differentiable,
    bool is_fw_differentiable,
    std::unique_ptr<ViewFunc> view_func = nullptr,
    std::function<at::Tensor(const at::Tensor&)> rev_view_func = nullptr,
    CreationMeta creation_meta = CreationMeta::DEFAULT,
    bool allow_tensor_metadata_change = true) {
  // Note [View of inference tensor]
  // For inference tensor this code can only be hit outside InferenceMode
  // since ADInplaceOrView is in the default_included_set.
  // If Inplace and View were separate dispatch keys we can just put Inplace
  // in the default_included_set, so that view ops on inference tensor doesn't
  // have to go through as_view even outside InferenceMode.
  if (base.is_inference())
    return tensor;

  auto diff_view_meta = torch::autograd::impl::get_view_autograd_meta(base);

  // To speed up the most common case, we specially handle when both the forward
  // and backward view infos are the same, and so a single shared ViewInfo can
  // be used for both of them.
  if ((!diff_view_meta || diff_view_meta->shared_view_info()) &&
      is_bw_differentiable && is_fw_differentiable) {
    throw_error_if_base_and_tensor_are_same(base, tensor);
    if (diff_view_meta) {
      creation_meta = propagate_creation_meta(
          diff_view_meta->get_creation_meta(), creation_meta);
      return make_variable_differentiable_view(
          tensor,
          diff_view_meta->get_backward_view().chain(
              base, tensor, std::move(view_func), std::move(rev_view_func)),
```

三个字段各管一件事：

| 字段 | 管什么 | 例 |
| --- | --- | --- |
| `view_func` | 前向视角：base 怎么变出这个 view | `(3,4)` → `(12)` 的形状重排 |
| `rev_view_func` | **反向视角：view 上收到的梯度，怎么变回 base 坐标** | `(12)` 的梯度重排回 `(3,4)` |
| `creation_meta` | 这个 view 出生在什么模式 | 正常 / no_grad / inference_mode |

注意快速路径里的 `.chain(...)`：view 之上再取 view
（`base.view(12)[::2]`），ViewInfo 会把两段正逆函数**串成一条链**
（`torch/csrc/autograd/variable.cpp:ViewInfo::chain`）——
梯度逆着走的时候，一次穿过整条链回到最初的 base，而不是逐环手动倒。

expand 是这对函数的特例。前向 `expand` 用 stride 0 骗过循环
（[TensorIterator 那篇](../../L2-tensor-dispatch/tensoriterator-alignment/index.md)
第二节），零成本「复制」出多份视图。

反向没有便宜可占——多份贡献必须**求和**，公式写在 yaml 里
（`tools/autograd/derivatives.yaml:expand`）：

```yaml
# tools/autograd/derivatives.yaml:666-668
- name: expand(Tensor(a) self, SymInt[] size, *, bool implicit=False) -> Tensor(a)
  self: at::sum_to(grad, self.sym_sizes())
  result: auto_linear
```

前向骗掉的，反向 `sum_to` 补回来。这一对操作是对称的：
**stride 0 让前向免费，代价记在反向的账上**。

---

## 三、原地改 view：版本计数、rebase 与 CopySlices

`v += 1` 这一步，ADInplaceOrView kernel 做两件事：bump 共享版本
计数器（3 → 4），然后 rebase——把这个原地修改**记到 base 的账上**。
rebase 的实现入口在 `set_gradient_edge`（`torch/csrc/autograd/variable.cpp:set_gradient_edge`）：

```cpp
// torch/csrc/autograd/variable.cpp:230-244
    const auto& view_info = diff_view_meta->get_backward_view();
    diff_view_meta->output_nr_ = gradient_edge.input_nr;
    auto copy_slices = c10::make_intrusive<CopySlices>(
        view_info.base_,
        at::TensorGeometry(self),
        view_info.has_view_fn() ? view_info.view_fn().clone_and_set() : nullptr,
        std::move(gradient_edge.function));
    if (self.requires_grad()) {
      // If self did not previously require grad, there are no hooks to move
      torch::autograd::impl::update_tensor_hooks_on_new_gradfn(
          view_info.base_, view_info.base_.grad_fn(), copy_slices);
    }
    set_gradient_edge(view_info.base_, {copy_slices, 0});
    self.grad_fn(); // trigger an update to the view's grad_fn
    return copy_slices;
```

```mermaid
flowchart LR
    A["v += 1<br/>经 ADInplaceOrView"] --> B["bump 共享版本计数器<br/>3 → 4"]
    A --> C["rebase_history"]
    C --> D["CopySlices 节点<br/>包住原地修改"]
    D --> E["挂在 base 的梯度边上<br/>（不挂在 v 上）"]
```

关键在倒数第二行的落点：原地修改生成的 `CopySlices` 节点**没有
挂在 `v` 上，而是挂在 base 的梯度边上**。道理想一下就通：`v += 1`
改变了 `base` 的数据，反向时经过这条边的任何梯度都得先做
「把修改后的内容按 view 函数切回 base 视角」的修正——责任落在
base 的边上才不会漏。

权威注释把两个方向的分工写得很清楚
（`torch/csrc/autograd/variable.h:DifferentiableViewMeta`）：

```cpp
// torch/csrc/autograd/variable.h:611-619
/// DifferentiableViewMeta is created to support gradient tracking of
/// such **in-place** operations. In particular,
///   + if an in-place op is done on base, the grad_fn field of the view may
///     become stale. So accesses should always go through grad_fn(), which
///     reconstructs an updated grad_fn if the version_counter has incremented.
///     All other fields are always valid.
///   + if an in-place op is done on view, in rebase_history() of view, which is
///     called after every in-place op in VariableType.cpp, the grad_fn of base
///     is updated.
```

两个方向，两条通路：改 view → rebase（这条边）；改 base →
view 的 grad_fn 可能过期，**每次访问都经 `grad_fn()` 现查现建**。
「现查」的依据就是第一节那个共享计数器——这就是它必须共享的原因：
base 与 view 要对「改没改过」达成一致，就不能各有各的账本。

---

## 四、原地改 base：版本检测与那句经典报错

现在拆那句报错。autograd 执行时，每个节点用到的张量都以
`SavedVariable` 形式存档，存档记下存档时的版本号；反向真用到它时
先对暗号（`torch/csrc/autograd/saved_variable.cpp:unpack`）：

```cpp
// torch/csrc/autograd/saved_variable.cpp:163-184
  // Only check version counter in the case without hooks
  // If user provides hooks, we can't track versions through the hooks
  if (!hooks_) {
    auto current_version = impl::version_counter(data_).current_version();

    if (saved_version_ != current_version) {
      std::stringstream message;
      message
          << "one of the variables needed for gradient computation has been "
             "modified by an inplace operation: ["
          << data_.toString() << ' ';
      if (data_.is_nested()) {
        message << data_._nested_tensor_size() << ']';
      } else {
        message << data_.sizes() << ']';
      }
      if (grad_fn) {
        message << ", which is output " << output_nr_ << " of "
                << grad_fn->forward_op_name() << ',';
      }
      message << " is at version " << current_version << "; expected version "
              << saved_version_ << " instead.";
```

版本号对不上，说明**反向公式依赖的输入已经不在存档时的状态**——
比如前向算 `z = x * w` 存下了 `w`，反向要用 `grad × w`，可 `w`
后来被原地改了，公式算出来的就是错的。与其给你错的梯度，不如
当场报错——报错原文就是上面这段字符串拼接。

注意措辞：报错条件是「**needed** for gradient computation」——
如果某个
输入的反向根本不用它（比如加法只用 grad，不回看输入），
原地改它不触发这个检查，梯度照样算。这也是「有时原地改不报错、
有时报错」的谜底：不是检测概率问题，是公式逐个输入看依赖。

view 场景多出一档：原地改的是 **base**，view 自身的 grad_fn 过期。
检测不只靠 SavedVariable，还有一层 CreationMeta 的分流
（`torch/csrc/autograd/variable.h:CreationMeta`）：

```mermaid
flowchart TB
    A["反向要用到某个张量"] --> B{"它被原地改过?"}
    B -- "没改（计数器对得上）" --> C["正常用存档"]
    B -- "改了" --> D{"公式需要它吗?<br/>（needed）"}
    D -- "不需要（如加法的输入）" --> E["不检查，梯度照算"]
    D -- "需要" --> F["SavedVariable 对暗号失败<br/>经典报错"]
    B -- "改的是 base，本张量是 view" --> G{"创建模式?"}
    G -- "grad 模式" --> H["grad_fn 按计数器<br/>惰性重建"]
    G -- "no_grad / inference" --> I["无可重建 → 直接报错"]
```

```cpp
// torch/csrc/autograd/variable.h:694-700
enum class CreationMeta : uint8_t {
  DEFAULT,
  IN_CUSTOM_FUNCTION,
  MULTI_OUTPUT_NODE,
  NO_GRAD_MODE,
  INFERENCE_MODE
};
```

这个枚举记着「view 出生时的模式」：no_grad 里造的 view、
inference_mode 里造的 view、自定义 Function 里造的 view，
对「base 后来被改」的容忍度不同。

no_grad 里的 view 没有 grad_fn 可过期，被改了直接报
「A view was created in no_grad mode and its base ... has been
modified inplace」（错误文案的拼装在
`torch/csrc/autograd/variable.cpp:handle_view_on_rebase`）。

三档行为一表看全：

| 场景 | 后果 |
| --- | --- |
| 反向公式需要的输入被原地改 | SavedVariable 版本对暗号失败 → 经典报错 |
| base 被改，view 在 grad 模式创建 | grad_fn 按版本计数器惰性重建，梯度正确 |
| base 被改，view 在 no_grad/inference 创建 | 直接报错（没有可重建的账本） |

同样在 `no_grad` 里改一次切片，[版本检查实验](/labs/pytorch/#version)让你在平方项和线性项之间切换。版本都加了 1，为什么只有一个反向报错？

---

## 五、终局时序与速查清单

回到开头的五行代码，一次 backward 里元数据的完整参与：

```mermaid
sequenceDiagram
    participant U as 用户代码
    participant AV as as_view
    participant M as DifferentiableViewMeta
    participant E as 引擎
    participant A as AccumulateGrad
    U->>AV: base.view(12)
    AV->>M: ViewInfo(base, view_fn, rev_fn)<br/>挂 base 的版本计数器
    U->>U: v += 1（bump 计数器 + rebase 到 base 边）
    U->>E: loss.backward()
    E->>M: 梯度到达 v
    M->>M: 沿 ViewInfo 的逆链变换回 base 坐标
    M->>A: base.grad 就位
    Note over E,M: 若 base 中途被改：<br/>grad_fn() 按计数器重建；<br/>公式依赖的输入则报错
```

| 想看什么 | 去哪 |
| --- | --- |
| view 挂 base 版本计数器 | `torch/csrc/autograd/variable.cpp:DifferentiableViewMeta` |
| 正逆函数装箱与链式化 | `torch/csrc/autograd/VariableTypeUtils.h:as_view`、`torch/csrc/autograd/variable.cpp:ViewInfo::chain` |
| 原地改 view 的 rebase 落点 | `torch/csrc/autograd/variable.cpp:set_gradient_edge` |
| 「grad_fn 会过期」的权威注释 | `torch/csrc/autograd/variable.h:DifferentiableViewMeta` |
| 经典报错的拼装现场 | `torch/csrc/autograd/saved_variable.cpp:unpack` |
| view 出生模式的五档枚举 | `torch/csrc/autograd/variable.h:CreationMeta` |
| no_grad/inference view 的报错文案 | `torch/csrc/autograd/variable.cpp:handle_view_on_rebase` |
| expand 的反向公式 | `tools/autograd/derivatives.yaml:expand` |

把这系列三篇合起来，autograd 的三层各就各位：**执行器**管调度
（谁就绪谁跑），**yaml 公式**管算什么（每个算子的偏导），
**ViewInfo 与版本计数器**管记账的正确性（梯度该还给谁、账本还有效
吗）。训练代码里 `loss.backward()` 一行背后，这三层同时在场；
后面遇到「梯度对不上」类的问题，按这三层各自排查，比从
「模型写错了」开始猜省时间得多。

想把「原地修改为什么危险」的规则面再压一遍
（哪些 op 会 bump、哪些上下文静默不报），
官方文档的 autograd mechanics 页与本篇的
`NOTE [View + Inplace detection]`（源码内，
`torch/csrc/autograd/variable.cpp` 检索该 NOTE 名）互为表里。
