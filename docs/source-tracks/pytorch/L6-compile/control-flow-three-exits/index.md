---
description: "dynamo 追踪一段带循环与分支的函数：字节码主循环怎么逐条执行、张量运算怎么登记成 FX 节点、if 的三条出路（常量物理跳走、符号变守卫、张量断图）、for 循环的物理展开、边界守卫与循环内断图的整帧回退。"
difficulty: 3
---

# dynamo：控制流怎么变成图

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 基于 PyTorch trunk 源码（本机 `/work/ai/cwork/pytorch`，`version.txt` = 2.17.0a0，commit `6dfe25f39f8`，2026-12-04；文中行号与代码块全部按这棵树核验）拆 dynamo 的字节码解释器：指令主循环、张量运算怎么变成 FX 节点、if 的三条出路、for 的物理展开与循环边界守卫、循环内断图为什么整帧回退 | 2026-12-15 |

```python
@torch.compile
def f(x, n):
    acc = x
    for i in range(3):
        acc = acc + 1
    if n > 0:
        acc = acc * 2
    return acc
```

编译通过后 dump 出 FX Graph，会看到两件怪事：**循环不见了**——`acc = acc + 1`
在图里出现 3 次，而不是一个带循环的算子；**if 也不见了**——图里只有乘法，
没有分叉。控制流去哪了？

这篇文章拆 dynamo 的字节码解释器来回答这个问题。答案是：控制流没有被
翻译进图，而是在追踪时被**消化**掉——常量条件物理跳走、符号条件变成守卫、
张量条件直接断图；循环则靠一遍遍物理重放被展开。图里自始至终只有数据流。

读者起点：读过[四段旅程](./compile-journey/index.md)（知道 convert_frame
在哪、守卫干什么）就够了；本文是它第二段「字节码到 FX Graph」的内部展开。
不需要编译器背景，出现的概念当场解释。

---

## 一、解释器本体：一边解释，一边记账

[上一篇](./compile-journey/index.md)讲过：dynamo 接管帧之后，入口是
`torch/_dynamo/convert_frame.py:convert_frame`。它建出一个
`InstructionTranslator`（`torch/_dynamo/convert_frame.py:trace_frame`）并让它跑
`run()`。

`run()` 的核心只有一行——一个按条执行字节码的 while 循环：

```python
# torch/_dynamo/symbolic_convert.py:2271-2273
                try:
                    while self.step():
                        pass
```

`step()` 处理**恰好一条**指令（`torch/_dynamo/symbolic_convert.py:step`）：
取指、指令指针加一、然后查表分发——跟 CPython 自己的解释器循环是同一个形状：

```python
# torch/_dynamo/symbolic_convert.py:1885-1893
    def step(self) -> bool:
        """Process exactly one instruction, return False we should exit"""
        self.error_on_graph_break = _get_error_on_graph_break()

        ip = self.instruction_pointer
        if ip is None:
            return False
        self.current_instruction = inst = self.instructions[ip]
        self.instruction_pointer = ip + 1
```

```python
# torch/_dynamo/symbolic_convert.py:1932-1934
        try:
            self.dispatch_table[inst.opcode](self, inst)
            return not self.output.should_exit
```

差别在于值的世界。解释器的值栈上放的**不是 Python 对象**，是
`VariableTracker` 的子类实例：常量是 `ConstantVariable`，张量是
`TensorVariable`，模块是 `NNModuleVariable`……对普通值，追踪器按 Python
语义当场算掉；对张量，运算**不执行**——只记账。

记账发生在 `TensorVariable.call_method`（`torch/_dynamo/variables/tensor.py:call_method`）：
每个落在张量上的方法调用，最终走到这里，生成一个 FX 节点：

```python
# torch/_dynamo/variables/tensor.py:1308-1315
        from .builder import wrap_fx_proxy

        try:
            proxy = tx.output.create_proxy(
                "call_method",
                name,
                *proxy_args_kwargs([self, *args], kwargs),
            )
```

沿 `OutputGraph`（`torch/_dynamo/output_graph.py:create_proxy`）落到
当前追踪器的 FX 图上。随后 `wrap_fx_proxy` 用**假张量**（FakeTensor）推算
结果的形状与 dtype——运算从头到尾没碰过真数据，节点上带的全是元数据，
真 kernel 由后面的编译器生成。

这就是「一边解释、一边记账」的全部含义。

```mermaid
flowchart TD
    A["run()：while self.step()"] --> B["step()：取下一条字节码"]
    B --> C{"操作数是张量吗"}
    C -- "是" --> D["call_method<br/>create_proxy 登记节点"]
    D --> E["wrap_fx_proxy<br/>假张量推形状"]
    C -- "不是" --> F["按 Python 语义<br/>在追踪器里算掉"]
    E --> A
    F --> A
```

---

## 二、if 的三条出路：一个分诊台

Python 3.12+ 的 `if cond:` 编译成 `POP_JUMP_IF_FALSE` 一类条件跳转。dynamo
把这些跳转指令全部接到同一个工厂函数上——注意下面的赋值发生在类体里，
等于给一批 opcode 注册同一个 handler：

```python
# torch/_dynamo/symbolic_convert.py:2906-2913
    JUMP_FORWARD = jump

    POP_JUMP_IF_FALSE = generic_jump(operator.not_, False)
    POP_JUMP_IF_TRUE = generic_jump(operator.truth, False)
    JUMP_IF_FALSE_OR_POP = generic_jump(operator.not_, True)
    JUMP_IF_TRUE_OR_POP = generic_jump(operator.truth, True)
```

循环底部的条件跳转（`POP_JUMP_BACKWARD_IF_*`，`torch/_dynamo/symbolic_convert.py:POP_JUMP_BACKWARD_IF_TRUE`）
也走同一个分诊台。分诊逻辑在 `generic_jump` 的 `inner` 里
（`torch/_dynamo/symbolic_convert.py:inner`），按**条件值的类型**走三条路：

```python
# torch/_dynamo/symbolic_convert.py:980-986
        if value.is_python_constant():
            if truth_fn(value.as_python_constant()):
                if push:
                    self.push(value)
                self.jump(inst)
        elif value.is_tensor() and self.should_compile_partial_graph():
            jump_graph_break(self, inst, value)
```

**出路一：常量——物理跳走。** `truth_fn` 当场求值这个 Python 常量：为真就
`jump()`（`torch/_dynamo/symbolic_convert.py:jump`）把指令指针拨到跳转目标，
为假就顺着落下去。两条路里，**只有这次实际会走的那条**被解释——另一条路的
字节码根本没被执行，它的算子一个都进不了图。

那下次走了另一条路怎么办？条件值本身被守卫钉住了：这个常量从全局变量、
模块属性这类来源来的时候，builder 包装它时就装了等值守卫（§三会看到
同款机制钉住循环边界）。守卫失败 → 重新编译 → 这次解释另一条路 → 另一张图。
一句话：**if 在图外，结论在守卫里**。

**出路二：符号——变成守卫。** `SymNodeVariable` 是形状与动态 int 的化身，
分诊台对它有一段专门处理：

```python
# torch/_dynamo/symbolic_convert.py:1014-1032
        elif isinstance(value, SymNodeVariable):
            try:
                # if the user is branching on a SymBool, guard on it
                # if the user has code like:
                #    if size:
                #        ...
                # then they are just testing truthiness: guard that the expr != 0
                if isinstance(value.sym_num, torch.SymBool):
                    eval_result = value.evaluate_expr(self.output)
                else:
                    eval_result = guard_bool(value.sym_num != 0)
            except exc.UserError as e:
                if self.should_compile_partial_graph():
                    return jump_graph_break(self, inst, value, extra_msg=f"\n{e}")
                raise
            if truth_fn(eval_result):
                if push:
                    self.push(value)
                self.jump(inst)
```

`evaluate_expr` 落到 `guard_scalar`——把 `s0 != 0` 这样的表达式**装进守卫**，
再按当前值选边：

```python
# torch/_dynamo/variables/tensor.py:3346-3351
    def evaluate_expr(
        self, output_graph: Optional["OutputGraph"] = None
    ) -> bool | int | float:
        try:
            return guard_scalar(self.sym_num)
        except GuardOnDataDependentSymNode as e:
```

效果：`if x.shape[0] > 0:` 这类**形状条件**不挡编译——分支照样二选一进图，
守卫里多了 `size(0) > 0` 这一条；换了形状走另一条路时守卫失败，重编另一张。
守卫怎么评估、怎么在第二次调用时拦住帧，见[上一篇](./compile-journey/index.md)
第五段（`torch/_dynamo/guards.py:build_guards`）。

**出路三：张量——断图。** 条件是张量的**值**（`if loss.item() > 0:`）就是
数据依赖分支：编译期没人知道结果。分诊台走 `jump_graph_break`
（`torch/_dynamo/symbolic_convert.py:jump_graph_break`），它的核心动作：

```python
# torch/_dynamo/symbolic_convert.py:863-883
        all_stack_locals_metadata = self.output.compile_subgraph(
            self,
            reason=GraphCompileReason(
                f"generic_jump {typestr(value)}{extra_msg}", [self.frame_summary()]
            ),
            stack_pops=1,
        )
        self.pop()

        if_next = self.create_call_resume_at(
            self.next_instruction,
            all_stack_locals_metadata,
        )
        if push:
            self.push(value)
        if inst.target is None:
            raise AssertionError("expected inst.target is not None to be true")
        if_jump = self.create_call_resume_at(
            inst.target,
            all_stack_locals_metadata,
        )
```

`compile_subgraph` 把**已经捕获的前缀**编译掉；`create_call_resume_at` 为
**两条分支各生成一个续体函数**（resume function）——跳转指令本身留在续体
生成的字节码里。控制流没有进图，只是图被切成了两半，中间隔着一次
Python 级的跳转。

```mermaid
flowchart TD
    A["POP_JUMP_IF_*"] --> B{"条件值的类型"}
    B -- "Python 常量" --> C["jump()：物理改指针<br/>另一条路不被访问"]
    B -- "SymNode（形状）" --> D["evaluate_expr：条件进守卫<br/>按当前值选边"]
    B -- "Tensor 的值" --> E["jump_graph_break：<br/>前缀编译 + 两个续体"]
    C --> F["图里只有走中那条路"]
    D --> F
    E --> G["图断成两截<br/>跳转留在续体字节码"]
```

| 条件是什么 | 分诊判定 | 出路 | 图里留下什么 | 代价 |
| --- | --- | --- | --- | --- |
| Python 常量 | `is_python_constant()` | 物理跳走 | 走中那条路的算子 | 换值时守卫失败、重编 |
| 符号（形状/动态 int） | `SymNodeVariable` | 钉进守卫 | 走中那条路的算子 | 表达式换值时重编 |
| 张量的值 | `is_tensor()` | 断图 | 前缀半张图 + 两个续体 | 运行时多一次 Python 跳转 |

---

## 三、for 循环：图里没有循环算子，是物理展开

如果图是「解释一遍字节码」得来的，循环怎么办？答案朴素得让人怀疑：
**真的解释三遍**。字节码里 `for` 循环的形状是：`GET_ITER` 拿迭代器 →
循环体 → `JUMP_BACKWARD` 跳回 → `FOR_ITER` 问下一个。逐个看这三处。

`FOR_ITER` 的 handler（`torch/_dynamo/symbolic_convert.py:FOR_ITER`）——向
迭代器要下一个值，`StopIteration` 就跳出去：

```python
# torch/_dynamo/symbolic_convert.py:2914-2942
    def FOR_ITER(self, inst: Instruction) -> None:
        # in 3.15+, make sure TOS remains a null
        if sys.version_info >= (3, 15):
            null = self.pop()
        it = self.pop().realize()
        self.push(it)
        if sys.version_info >= (3, 15):
            self.push(null)
        try:
            val = it.next_variable(self)
            self.push(val)
        except (
            StopIteration,
            exc.ObservedUserStopIteration,
            exc.ObservedIndexError,
        ) as e:
            if isinstance(e, (exc.ObservedUserStopIteration, exc.ObservedIndexError)):
                exc.handle_observed_exception(self)

            if sys.version_info >= (3, 12):
                # CPython 3.12 actually jumps to the instruction after the END_FOR
                # and performs the action of END_FOR as part of FOR_ITER. We jump
                # to the END_FOR and run it, so we need to make sure 2 values are
                # on the stack for it to pop.
                self.push(ConstantVariable.create(None))
            else:
                # pop the iterator in Python < 3.12
                self.pop()
            self.jump(inst)
```

注意最后那行 `self.jump(inst)`——循环退出走的正是 §二出路一那个物理跳转：
迭代器耗尽是一次普通的常量条件跳转。`range` 的迭代器 `RangeIteratorVariable`
取下一个值的实现，就是一个物理倒数（`torch/_dynamo/variables/lists.py:tp_iternext_impl`）：

```python
# torch/_dynamo/variables/lists.py:3921-3928
        # ref: https://github.com/python/cpython/blob/v3.13.3/Objects/rangeobject.c#L1072-L1091
        if self.len <= 0:
            raise_observed_exception(StopIteration, tx)

        self.len -= 1
        current = self.start
        self.start += self.step
        return VariableTracker.build(tx, current)
```

而循环底部的回边——看这个赋值，回边跳转的 handler **就是** §二那个普通
`jump`：

```python
# torch/_dynamo/symbolic_convert.py:4959-4960
    JUMP_BACKWARD = jump
    JUMP_BACKWARD_NO_INTERRUPT = jump
```

把三处串起来：`JUMP_BACKWARD` 把指令指针拨回循环头 → `step()` 继续取指 →
循环体的每条指令被**再解释一遍** → 里面的张量运算经 §一的 `create_proxy`
再登记一遍。三圈下来，图里是 3 个 add 节点，没有任何循环结构。

```mermaid
sequenceDiagram
    participant T as 追踪器（step 循环）
    participant I as RangeIteratorVariable
    participant G as FX Graph
    T->>I: FOR_ITER：next_variable()
    I->>I: len -= 1，返回当前值
    T->>G: 循环体算子 create_proxy
    T->>T: JUMP_BACKWARD = jump：指针拨回循环头
    T->>I: FOR_ITER：next_variable()（第二圈）
    I-->>T: StopIteration（len 耗尽）
    T->>T: jump 出循环
```

**展开的前提：迭代次数在编译期是具体常量。** `GET_ITER` 把 `range` 变成
迭代器时，有一道裁决（`torch/_dynamo/variables/lists.py:tp_iter_impl`）：

```python
# torch/_dynamo/variables/lists.py:1039-1048
    def tp_iter_impl(self, tx: "InstructionTranslatorBase") -> VariableTracker:
        # ref: https://github.com/python/cpython/blob/v3.13.3/Objects/rangeobject.c#L896-L927
        if not all(var.is_python_constant() for var in self.items):
            # Can't represent a `range_iterator` without well defined bounds
            return variables.misc.DelayGraphBreakVariable(
                msg="Cannot create range_iterator: bounds (start, stop, step) must be fully defined as concrete constants.",
            )
        return RangeIteratorVariable(
            self.start(), self.stop(), self.step(), self.range_length()
        )
```

边界不是常量（比如 symint、张量的形状值）→ 返回一个「延迟断图」变量
（`torch/_dynamo/variables/misc.py:DelayGraphBreakVariable`），下一步
用到它就抛 Unsupported、断图。

所以 `for i in range(t.shape[0])` 这类**形状驱动的循环**，要么形状被特化成
常量（守卫），要么断图——没有第三种。

**那常量边界从哪来、守卫怎么钉？** builder 包装 int 时，被判定为「该特化」
的那批（判定规则在 `torch/_dynamo/utils.py:is_int_specialization_case`：非局部来源——全局变量、
nn 模块属性、默认参数值、0/1 这类）会装上等值守卫：

```python
# torch/_dynamo/variables/builder.py:3401-3406
                    self.install_guards(
                        functools.partial(
                            GuardBuilder.EQUALS_MATCH, recompile_hint=recompile_hint
                        )
                    )
                    return ConstantVariable.create(value=value, source=self.source)
```

局部 int 参数默认**不**特化（`torch/_dynamo/config.py:specialize_int`，走惰性 symint 路线）——但一旦拿它当 `range`
边界，就逼它落地：要么特化成常量加守卫，要么触发上面的断图。

| 写法 | 边界是什么 | 结局 |
| --- | --- | --- |
| `for i in range(3)` | 字面量 | 展开 3 圈，无守卫 |
| `range(n)`，n 是模块属性/全局/默认值 | 被特化的 int | 展开 + 等值守卫；换个 n 重编一遍 |
| `range(n)`，n 是局部参数（默认动态） | 惰性 symint | 落地时特化（守卫）或断图 |
| `range(t.shape[0])` | symint | 特化或断图 |

「每个 batch 大小编译一次、越跑越慢」的根子就在第二行：等值守卫逐个失败、
逐个重编——[上一篇](./compile-journey/index.md)守卫表格里的现象，在循环
这里找到了源头。

```mermaid
sequenceDiagram
    participant U as 调用方
    participant G as 守卫（EQUALS_MATCH）
    participant D as dynamo
    U->>G: f(x, n=5)
    G->>G: n == 5 通过
    G-->>U: 跑第 1 张图（按 n=5 展开）
    U->>G: f(x, n=7)
    G->>G: n == 5 失败
    G->>D: 重新追踪
    D-->>U: 第 2 张图（按 n=7 展开）
```

---

## 四、断图碰上循环：整帧回退

现在把最坏的情况拼出来：断图发生在**循环体里**。

Unsupported 异常最常见的入口是函数调用——`CALL` 指令的 handler 整个被
一个装饰器包着，`print`、pdb 这类解释不了的东西在这里被抓到
（`torch/_dynamo/symbolic_convert.py:break_graph_if_unsupported`）：

```python
# torch/_dynamo/symbolic_convert.py:4942-4947
    @break_graph_if_unsupported(
        push=True,
        msg_prefix="Encountered graph break when attempting to trace CALL: a function call, e.g. f(x, y)",
    )
    def CALL(self, inst: Instruction) -> None:
        self._call(inst)
```

装饰器捕获 Unsupported 后，先做一件事——看看自己是不是在循环里。判据是
`maybe_has_backedge`（`torch/_dynamo/symbolic_convert.py:maybe_has_backedge`），注释自己
承认是启发式：

```python
# torch/_dynamo/symbolic_convert.py:1604-1608
    def maybe_has_backedge(self) -> bool:
        # This function employs a heuristic. It does not reliably detect a backedge.
        # The heuristic is straightforward: starting from the current instruction and
        # continuing to the end, if any jump instruction targets an instruction before
        # the current one, there might be a backedge.
```

从当前指令往后扫，只要有一条跳转的目标在当前位置之前，就当「可能有回边」。
误报宁可多、不可漏——漏了会生成错误的续体，多报只是回退 eager，代价不对称。

有回边 → 不做部分编译，直接升级成整帧放弃：

```python
# torch/_dynamo/symbolic_convert.py:5594-5605
    def raise_loop_graph_break(
        code: types.CodeType, exc: Unsupported | UserError | StepUnsupported
    ) -> NoReturn:
        unimplemented(
            gb_type="graph break in loop",
            context=f"frame skipped: {format_frame_info(code)}",
            explanation="torch.compile detected a graph break in a for/while loop. "
            "Skipping the frame and falling back to eager, as graph breaks in loops are not supported.",
            hints=[*graph_break_hints.CAUSED_BY_EARLIER_GRAPH_BREAK],
            from_exc=exc,
            skip_frame=True,
        )
```

`skip_frame=True` 的意思是：**这个函数不编译了**，整帧回退 eager。对照
§二出路三：断点在循环外，图断成两截、两截都编译；断点在循环体内，一截
都不给。

```mermaid
flowchart TD
    A["循环体里抛 Unsupported<br/>（print / 数据依赖分支）"] --> B{"maybe_has_backedge？<br/>从当前指令向后扫回边"}
    B -- "无回边（不在循环）" --> C["compile_subgraph：前缀成图"]
    C --> D["create_call_resume_at：<br/>生成续体，两分支各一"]
    B -- "有回边（在循环里）" --> E["raise_loop_graph_break<br/>skip_frame=True"]
    E --> F["整帧回退 eager<br/>这个函数不编译了"]
```

为什么这么粗暴？部分编译要生成续体函数，从断点之后继续执行。断点在循环体
中间时，续体得从「循环走到一半、迭代器在值栈上、回边目标悬在半空」的状态里
恢复——CPython 没给这种状态留一条简单的重建路径。与其生成一个错综复杂的
续体，不如整帧交还给解释器。

**实战对照**：`print` 放循环外，一次断图、两段编译，代价可控；放进循环体，
整帧不编译，加速归零。`torch._dynamo.explain()` 数出来的断图原因里，
带 "in loop" 的那些值得最先处理。

---

## 五、速查清单

| 想看什么 | 去哪 |
| --- | --- |
| 解释器主循环 | `torch/_dynamo/symbolic_convert.py:run` |
| 单条指令的处理 | `torch/_dynamo/symbolic_convert.py:step` |
| 指令分发表 | `torch/_dynamo/symbolic_convert.py:dispatch_table` |
| 张量方法调用 → FX 节点 | `torch/_dynamo/variables/tensor.py:call_method`（登记在 `torch/_dynamo/variables/tensor.py:create_proxy`） |
| 物理跳转 `jump()` | `torch/_dynamo/symbolic_convert.py:jump` |
| 条件跳转的分诊台 | `torch/_dynamo/symbolic_convert.py:generic_jump` |
| 符号条件 → 守卫 | `torch/_dynamo/variables/tensor.py:evaluate_expr` |
| 断图：前缀编译 + 续体 | `torch/_dynamo/symbolic_convert.py:compile_subgraph` |
| `FOR_ITER` | `torch/_dynamo/symbolic_convert.py:FOR_ITER` |
| range 迭代器倒数 | `torch/_dynamo/variables/lists.py:tp_iternext_impl` |
| 循环边界裁决 | `torch/_dynamo/variables/lists.py:tp_iter_impl` |
| 延迟断图变量 | `torch/_dynamo/variables/misc.py:DelayGraphBreakVariable` |
| int 特化与等值守卫 | `torch/_dynamo/variables/builder.py:install_guards`（判定在 `torch/_dynamo/utils.py:is_int_specialization_case`） |
| 循环内断图 → 整帧回退 | `torch/_dynamo/symbolic_convert.py:raise_loop_graph_break` |
| 回边启发式 | `torch/_dynamo/symbolic_convert.py:maybe_has_backedge` |

控制流被消化完，图里只剩纯数据流——这正是下一站想要的原料：AOTAutograd
拿到这张前向图后怎么联合追踪出反向、怎么用最小重算切分决定「哪些中间结果
存下来、哪些反向时重算」，以及 Inductor 的融合策略怎么把节点拼成
Triton kernel，都是[起步文](./compile-journey/index.md)结尾许出的深井。

与[分发那篇](../../L2-tensor-dispatch/dispatcher-add-journey/index.md)合读
的呼应：eager 路线里「选哪个 kernel」每次调用都要过一遍分发器，编译路线
把它提前到编译期——而这篇文章讲清了「提前」的代价：分支与循环的结论，要么
被守卫钉死，要么把图切碎。

理解了这个代价，`torch._dynamo.explain()` 输出里的每一条重编原因，就都能
读到它的机制出处。
