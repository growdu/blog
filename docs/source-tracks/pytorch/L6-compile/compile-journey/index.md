---
description: "@torch.compile 的四段旅程：PEP 523 拦帧、字节码到 FX Graph、AOTAutograd 联合追踪切前后向、Inductor 下沉成 Triton/C++ 代码，守卫决定第二次调用快在哪——每一站的源码入口。按本机源码树逐字核验。"
difficulty: 3
---

# torch.compile：一行装饰器的四段旅程

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 基于 PyTorch trunk 源码（本机 `/work/ai/cwork/pytorch`，`version.txt` = 2.17.0a0，commit `6dfe25f39f8`，2026-12-04；文中引用的行号与代码块全部按这棵树核验）拆 @torch.compile 的四段旅程：PEP 523 帧拦截的三态回调、字节码到 FX Graph 的捕获、AOTAutograd 的联合追踪与切分、Inductor 的代码下沉，以及守卫机制让第二次调用快在哪 | 2026-12-14 |

```python
@torch.compile
def f(x):
    return (x * 2).sum()

f(x)   # 第一次：慢（编译，可能几十秒）
f(x)   # 第二次：快（跑编译产物）
```

同一行 Python，两次调用，速度差几个数量级——中间发生了什么？
答案是一条四段的流水线：**dynamo 拦帧** → **捕获成图** →
**AOTAutograd 改写** → **Inductor 生成代码**，最后由**守卫**
决定每次调用走编译产物还是重新编译。

[架构地图](../../L1-overview/pytorch-architecture-map/index.md)
4.7 节把 compile 列为横切面：「生成的新后端以新的 dispatch 形式
挂回算子表」。这篇文章顺着一次编译从入口走到出口，把那句话展开
成四段可以跳进去的旅程。

本文假设你读过本系列前几篇（特别是分发那篇的 DispatchKeySet
与流那篇的异步模型）；不需要编译器背景，出现的概念当场解释。

---

## 一、PEP 523：dynamo 怎么拦住 Python

Python 3.12 之前的 CPython 提供了一个冷门钩子（PEP 523）：解释器
允许第三方在 C 层注册**帧评估回调**——每个 Python 函数帧被执行
前，先问一次回调「要自己来吗」。

dynamo 的地基就是它：`@torch.compile` 最终落到一个 C 函数，把回调装进
线程本地（`torch/csrc/dynamo/eval_frame.c:dynamo_set_eval_frame`）：

```c
// torch/csrc/dynamo/eval_frame.c:634-656
PyObject* dynamo_set_eval_frame(PyObject* new_callback, PyObject* module) {
  // Change the eval frame callback and return the old one
  //  - None: disables TorchDynamo
  //  - False: run-only mode (reuse existing compiles)
  //  - Python callable(): enables TorchDynamo
  PyObject* old_callback = eval_frame_callback_get();

  // Common case: if Dynamo is actually off, we might see a lot of
  // traffic setting the callback to None when it was already
  // None. Skip messing with threading, thread-local storage, and
  // reference counts.
  if (old_callback != new_callback) {
    if (Py_IsNone(new_callback)) {
      decrement_working_threads(PyThreadState_GET(), module);
    } else {
      increment_working_threads(PyThreadState_GET(), module);
    }

    Py_INCREF(new_callback);

    // Set thread local callback. This will drive behavior of our shim, if/when
    // it is installed.
    eval_frame_callback_set(new_callback);
```

回调有**三种取值**，注释自己列的：`None` 关掉 dynamo、
`False` 只复用已有编译不再新编、可调用对象 = 开启捕获。

线程本地存储意味着每个线程独立开关——[流那篇](../../L4-cuda-backend/stream-launch-graph/index.md)
讲过 autograd 工作线程有自己的当前流，这里同理：主线程开
compile，反向的工作线程按自己的回调状态走。

```mermaid
flowchart LR
    A["@torch.compile"] --> B["set_eval_frame<br/>装线程本地回调"]
    B --> C{"下一帧被调用"}
    C -- "回调=callable" --> D["dynamo 接管该帧"]
    C -- "回调=None/False" --> E["原样解释执行"]
    D --> F["进入第一段：捕获"]
```

---

## 二、第一段：字节码到 FX Graph

回调接管的帧不直接跑，而是先读它的**字节码**。入口是
`torch/_dynamo/convert_frame.py:convert_frame`
（[架构地图](../../L1-overview/pytorch-architecture-map/index.md)
引过它的名字）。

逐条指令解释字节码，把每个操作翻译成对 aten 算子的调用，
同时录下一条**符号执行轨迹**。轨迹整理出来就是一张 FX Graph：
以 aten 算子为节点、张量为边的普通 Python 数据结构。

这一段有两个对用户可见的行为。

**慢**。第一次调用要解释每条字节码、建图、处理控制流，所以
「第一次慢几十秒」的大头在这里与后面的编译器，不在 GPU。

**图中断（graph break）**。碰到解释不了的东西——打印、
pdb、某些 Python 动态特性——dynamo 把图**在这里切断**，
已捕获的部分照常编译，断点后的代码退回普通解释执行，后面能追
的部分另起一张图。

一行 `@torch.compile` 下来可能产出多张小图而不是一张大图；
graph break 多寡直接决定加速比，
`torch._dynamo.explain()` 可以数出来。

---

## 三、第二段：AOTAutograd 的联合追踪

光有前向图不够——**反向也要编译**，否则 backward 里每个算子
又落回分发器逐个跑。AOTAutograd（Ahead-Of-Time autograd）
的方案是先追踪出一张**联合图**（前向 + 反向在一起），再切成
两张分别编译。

API 的 docstring 把这套写得很直白
（`torch/_functorch/aot_autograd.py:aot_function` 节选）：

```python
# torch/_functorch/aot_autograd.py:714-752（节选）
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
    enable_log: bool = True,
    disable_functionalization: bool = False,
    _disable_torch_fn_metadata_mode: bool = False,
) -> Callable[_P, Any]:
    """
    Traces the forward and backward graph of :attr:`fn` using torch dispatch
    mechanism, and then compiles the generated forward and backward graphs
    through :attr:`fw_compiler` and :attr:`bw_compiler`.
    :func:`aot_function` traces the forward and backward graph ahead of time,
    and generates a joint forward and backward graph.  :attr:`partition_fn` is
    then used to separate out forward and backward graphs. The partitioner
    function can be used to perform optimizations such as recomputation.
```

三个关键词：

1. **联合图（joint graph）**：前向与反向一起追踪——反向的每个
   算子此时就有了「全图视野」，这是后面融合优化的前提；
2. **partition_fn**：把联合图切开成前向图与反向图。默认切法
   （`default_partition`，基于最小重算策略）决定「中间激活要不要
   存」——训练显存优化的 activation checkpointing 在图层面
   就是让 partitioner 选择重算而不是保存；
3. **函数化（functionalization）**：`x.add_(1)` 这类原地修改在
   图里被改写成「旧的进、新的出」的函数式形式——[ViewInfo 那篇](../../L3-autograd-engine/viewinfo-version-counter/index.md)
   依赖版本计数器在运行时兜底，图的世界里直接把变异从图上抹掉，
   联合追踪才没有歧义。

---

## 四、第三段：Inductor 下沉

切好的前向图与反向图交给后端编译器。默认后端是 Inductor，入口
的注释指明职责（`torch/_inductor/compile_fx.py:compile_fx` 节选）：

```python
# torch/_inductor/compile_fx.py:3211-3226（节选）
def compile_fx(
    model_: GraphModule,
    example_inputs_: Sequence[InputType],
    inner_compile: Callable[..., OutputCode] = compile_fx_inner,
    config_patches: dict[str, Any] | None = None,
    decompositions: dict[OpOverload, Callable[..., Any]] | None = None,
    ignore_shape_env: bool = False,
    compile_region_name: str | None = None,
) -> CompileFxOutput:
    """
    Main entry point for compiling given FX graph.  Despite the fact that this
    lives in :mod:`torch._inductor`, this function is responsible for calling
```

Inductor 干的活是**代码生成**：图里的算子序列被重排、融合——
比如 `(x * 2).sum()` 的乘法与求和合成一个 kernel，中间结果不落
显存——然后逐块下沉成两种产物：GPU 上生成 **Triton** kernel，
CPU 上生成 C++。

对比[分发那篇](../../L2-tensor-dispatch/dispatcher-add-journey/index.md)
的结论会有趣：那条竖线里「kernel 是构建期生成的」靠的是
`ufunc_inner_loop` 这类 yaml 指令，一条指令一个固定模式。

Inductor 则是**对任意捕获的图现场生成 kernel**——前者是模板
印刷，后者是按需织布，生成器思想一脉相承。

产物连同图、守卫一起**缓存**（进程内 + 磁盘缓存目录）。
下一次见到的输入特征相同时，编译这段可以整个跳过。

---

## 四段旅程的最后一站：守卫与重放

编译产物是**对着特定形状、类型、设备**生成的——换个 batch
大小直接跑会错。dynamo 在编译时顺手生成一批**守卫**（guards）：
对输入的形状、dtype、设备、Python 全局变量等的一组布尔检查
（构建于 `torch/_dynamo/guards.py:build_guards`）。

第二次调用的流程因此变成：帧回调仍然接管 → 先评估守卫 →
**全过**则直接调用缓存的编译产物（微秒级，没有解释与编译）→
**有守卫失败**则按失败的部分重新编译，旧产物按情况共存。
这也是几个常见现象的出处：

| 现象 | 机制 |
| --- | --- |
| 每个 batch 大小编译一次，越跑越慢 | 静态形状守卫逐个失败逐个重编 |
| 训练中打印/断言导致掉速 | 图中断，切碎编译单元 |
| `torch._dynamo.config.cache_size_limit` | 同一帧的编译产物上限，超了回退解释执行 |

```mermaid
sequenceDiagram
    participant Py as 调用方
    participant D as dynamo（帧回调）
    participant A as AOTAutograd
    participant I as Inductor
    participant G as 守卫
    Py->>D: 第一次 f(x)
    D->>D: 解释字节码，捕获 FX 图
    D->>A: 联合追踪 → 切前后向
    A->>I: 两张图分别编译
    I->>G: 生成守卫 + 缓存产物
    I-->>Py: 返回（第一次，慢）
    Py->>G: 第二次 f(x)
    G->>G: 评估守卫：形状/类型全过
    G-->>Py: 直接跑编译产物（快）
```

---

## 五、终局时序与速查清单

| 想看什么 | 去哪 |
| --- | --- |
| 三态回调的 C 入口 | `torch/csrc/dynamo/eval_frame.c:dynamo_set_eval_frame` |
| 帧捕获入口 | `torch/_dynamo/convert_frame.py:convert_frame` |
| 联合追踪与切分的自述 | `torch/_functorch/aot_autograd.py:aot_function` |
| Inductor 的图编译入口 | `torch/_inductor/compile_fx.py:compile_fx` |
| 守卫的构建 | `torch/_dynamo/guards.py:build_guards` |
| 编译产物数量上限 | `torch/_dynamo/config.py`（cache_size_limit） |
| 图中断的统计 | `torch._dynamo.explain()` |

四段旅程各有自己的深井：dynamo 的字节码解释器怎么把控制流
变成图、AOTAutograd 的最小重算切分怎么算、Inductor 的融合
策略与 Triton 代码怎么生成——都是后续专章的题目，本系列从
这张地图出发逐站去拆。

与[分发那篇](../../L2-tensor-dispatch/dispatcher-add-journey/index.md)
合读时的最后一块拼图：eager 路线里每次调用都要过一遍分发器的
位算术，编译路线把「选哪个 kernel」提前到了编译期。

两条路线共用同一套 aten 语义（[TensorIterator 那篇](../../L2-tensor-dispatch/tensoriterator-alignment/index.md)
的广播与类型提升在图里同样成立），差的是**何时做决定**。这就是
torch.compile 与 eager 的全部关系：不是另一个运行时，是同一套
算子语义的另一种调度时机。
