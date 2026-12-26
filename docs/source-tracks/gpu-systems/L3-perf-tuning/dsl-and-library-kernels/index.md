---
description: "不手写 CUDA 也能写 kernel：Triton 的 tile 级编程模型、CuTe DSL 的布局代数、cuBLASLt 的启发式搜索与 epilogue 融合，以及三条路线各自卡在哪、什么时候该换。"
---

# 不写 CUDA 也能写 kernel：Triton、CuTe DSL 与库路线

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。「算力与系统」合集 L3 系列进阶文：把起步文点名但没展开的三条路走一遍 —— Triton 的 tile 级编程模型（`program_id`、mask 语义、`tl.dot`、autotune）、CuTe DSL 的布局代数（Layout = shape × stride，TMA 与 warpgroup MMA 怎么被表达）、cuBLASLt 的启发式搜索与 epilogue 融合，再给对照表与决策表。API 名称与参数名取自 Triton 官方文档、CUTLASS 的 CuTe DSL 文档与 cuBLAS 文档，Triton 部分另以本地 Triton 3.9.0 源码核过。**本文没有在目标硬件上跑过任何基准**，文中性能数字一律是论文或官方博客的报告值。核对时间 2026-12-07。 | 2026-12-07 |

> **什么时候值得手写算子？** 先看第五节的路线对照，再回到第二至四节选实现。
>
> 延伸阅读　[怎么找到最耗时的算子？](../perf-analysis-and-kernel-tuning/index.md) · [分块为什么能加速矩阵乘？](../matmul-optimization-tiles-and-tensor-cores/index.md)

起步文第六节末尾给了四条建议：fp16/bf16 矩阵乘用 cuBLAS、卷积用 cuDNN、极致性能用 CUTLASS、快速原型用 Triton。
那四行是**结论**，这篇补的是**理由** —— 凭什么成立、天花板在哪、什么时候你会撞上。

深挖文把手写矩阵乘的三代优化讲透了。那条路能走通，但成本结构很少被算清楚：
写对一个能上线的 kernel，和写对一个 tutorial 里的 kernel，差的不是工作量，是**可维护性**。

所以这篇的立场是：**先算清手写的成本，再决定要不要付。**

---

## 一、先把账算清楚：手写 kernel 的真实成本

```mermaid
flowchart TD
    Q{"现成库能覆盖目标操作吗"} -->|是| A["先测库函数"]
    Q -->|否| B["写 Triton 原型"]
    A --> C["达到目标就保留库实现"]
    B --> D["与参考输出和性能基线对比"]
    style Q fill:#164465,color:#fff,stroke:#164465
    style C fill:#d4f5ee,color:#10463e,stroke:#349889
    style D fill:#e0edff,color:#16365d,stroke:#608ac4
```

### 1.1 四笔成本，只有第一笔是写代码

深挖文那条路走完，产出的是一个能在 H100 上打满 Tensor Core 的矩阵乘。但它只算了**一次性的开发成本**。真实的账有四笔：

| 成本项 | 什么时候付 | 怎么量 |
| --- | --- | --- |
| 开发 | 写出来之前 | 人天 |
| 正确性 | 第一次跑对之前 | 边界情况数 × 每次定位时间 |
| 维护 | 上线之后 | 形状分布变了要不要重调参数 |
| 移植 | 换架构时 | 重新设计 + 重新验证的周期 |

后三笔才是大头，而且都不在「写 kernel」这个动作里。

**正确性**：深挖文 §4.3 讲了 Tensor Core 的三个隐藏成本，其中一个是形状必须与硬件指令对齐。
M、N、K 不是 16 的倍数时要做边界处理，而边界那段代码正是 bug 的高发区 —— 它只在特定形状下才被走到。

**维护**：一个手写 kernel 的性能依赖 block 大小、共享内存用量、寄存器数目的组合，这套参数是针对某个架构、某个形状分布调出来的。
batch size 变了、序列长度变了，参数就要重调。

**移植**：深挖文 §4.4 提到 Hopper 的 `wgmma` 操作数可以直接从共享内存读，Blackwell 又换成了 `tcgen05` 一族指令。换一代架构，指令族都变了。

### 1.2 「打满硬件」是六个条件的逻辑与

深挖文 §6 已经把这句话说出来了：手写 kernel 要超过库，需要**同时**做到合并访存、零 bank 冲突、搬算重叠、零 spill、用上 Tensor Core、形状对齐。

六个条件的关系是逻辑与，不是加权平均。做到五个、漏一个，收益可能被漏掉的那个全部吃掉：
漏了合并访存，Tensor Core 再快也在等数据；漏了零 spill，一次寄存器溢出就是一次显存往返；
漏了搬算重叠，双缓冲退化成两个缓冲区轮流用；漏了形状对齐，边界处理进内层循环。

「手写 kernel 性能参差不齐」的根源就在这里：不是没人会写，是这六个条件构成一道**组合门槛**。
CUTLASS 的存在价值，就是把这六件事做满并且参数化了。

### 1.3 判据：这个算子值不值得自己写

三个问题，缺一不可：

1. **它在 profile 里占多少？** 起步文 §2.1 的结论是 kernel 只占小头时，优化 kernel 是浪费时间。
2. **库能不能覆盖？** 常规形状、标准精度、不需要融合，三条都满足就走库路线。
3. **融合能省多少字节？** 融合的收益是省掉中间结果的写回与读回。省下的字节数 ÷ 显存带宽 = 省下的时间。

**一个反直觉的推论**：值不值得自己写，和算术强度无关，和**占比**与**融合收益**有关。
一个访存受限的算子如果只占总耗时的 3%，自己写它最多也只能拿到 3%。

---

## 二、Triton：把编程单位从线程换成 tile

### 2.1 编程模型倒置：写「一块」而不是「一个线程」

CUDA 的模型是「标量程序 + 分块的线程」：你写一个线程做什么，硬件把它复制到 32 个 lane、若干个 block 里。

Triton 把它倒过来 —— 你写一整个 tile 上的张量运算，编译器决定怎么拆给线程。
官方文档把自己的模型称为 **tile-based SPMD programming model**：tile 是分布在某个 program 上的 N 维数组。

官方文档在对比 Triton 与 Gluon（同一套编译器栈上的更底层语言）时说得很直接：Triton 把 tile 布局、内存分配、
数据搬运与异步性都交给编译器，代价是手调的低层代码可以打败它，而这时用户几乎无能为力，因为细节都被隐藏了。

倒置换掉了四样东西：

- 没有 `threadIdx`：位置由 `tl.program_id(axis)` 给出，`axis` 只能取 0 / 1 / 2；
- 没有 `__shared__`：片上暂存由编译器分配；
- 没有 `__syncthreads()`：块内同步由编译器插入；
- 边界检查写成 mask，而不是 `if (idx < n) return;`。

### 2.2 一个讲义式的融合 kernel

下面这段是讲义式示意代码，用来逐行说明 Triton 的原语在干什么；它不是任何官方教程源码的逐字复制，块大小与掩码的写法按讲清语义取舍过。

```python
import triton
import triton.language as tl

@triton.jit
def fused_gemm_bias_relu(A, B, BIAS, C, M, N, K,
                         stride_am, stride_ak, stride_bk, stride_bn,
                         stride_cm, stride_cn,
                         BLOCK_M: tl.constexpr, BLOCK_N: tl.constexpr,
                         BLOCK_K: tl.constexpr):
    pid_m = tl.program_id(0)
    pid_n = tl.program_id(1)

    offs_m = pid_m * BLOCK_M + tl.arange(0, BLOCK_M)
    offs_n = pid_n * BLOCK_N + tl.arange(0, BLOCK_N)
    offs_k = tl.arange(0, BLOCK_K)

    a_ptrs = A + offs_m[:, None] * stride_am + offs_k[None, :] * stride_ak
    b_ptrs = B + offs_k[:, None] * stride_bk + offs_n[None, :] * stride_bn

    acc = tl.zeros((BLOCK_M, BLOCK_N), dtype=tl.float32)

    for k in range(0, tl.cdiv(K, BLOCK_K)):
        k_rem = K - k * BLOCK_K
        a = tl.load(a_ptrs, mask=offs_k[None, :] < k_rem, other=0.0)
        b = tl.load(b_ptrs, mask=offs_k[:, None] < k_rem, other=0.0)
        acc = tl.dot(a, b, acc)
        a_ptrs += BLOCK_K * stride_ak
        b_ptrs += BLOCK_K * stride_bk

    bias = tl.load(BIAS + offs_n, mask=offs_n < N, other=0.0)
    acc = tl.maximum(acc + bias[None, :], 0.0)

    c_ptrs = C + offs_m[:, None] * stride_cm + offs_n[None, :] * stride_cn
    tl.store(c_ptrs, acc,
             mask=(offs_m[:, None] < M) & (offs_n[None, :] < N))
```

逐段读：

- `BLOCK_M: tl.constexpr` —— 标注的是编译期常量。块大小是常量，编译器才能把共享内存用量和循环展开次数算死，并为每个块大小单独生成一份代码。
- `tl.arange(0, BLOCK_M)` —— 生成 `[0, BLOCK_M)` 的连续整数，块长度必须是 2 的幂。
- `offs_m[:, None] * stride_am` —— 广播成 `(BLOCK_M, 1)` 再与 `(1, BLOCK_K)` 相加，得到 `(BLOCK_M, BLOCK_K)` 的指针张量。指针算术是逐元素的。
- `tl.load(a_ptrs, mask=..., other=0.0)` —— 按 mask 逐元素加载，mask 为假的位置不发起访存、返回 `other`。
- `tl.dot(a, b, acc)` —— 一次算 `(BLOCK_M, BLOCK_K) × (BLOCK_K, BLOCK_N)`，结果累加到 `acc`。
- `tl.maximum(acc + bias[None, :], 0.0)` —— bias 与 ReLU 写在 kernel 里，中间结果不落显存。
- `tl.store(c_ptrs, acc, mask=...)` —— mask 为假的位置不写。

对照深挖文的手写版本：那里要自己做共享内存分块、双缓冲、`__syncthreads()`、`mma.sync` 的 lane 映射；这里全部交给编译器。

### 2.3 mask 的三条语义

两个签名的 `mask` / `other` 是这一节的主角：

- `tl.load(pointer, mask=None, other=None, *, cache_modifier="", eviction_policy="", volatile=False)`
- `tl.store(pointer, value, mask=None, *, cache_modifier="", eviction_policy="")`

1. `mask=None` 表示**不加掩码**，所有 lane 都访存 —— 不是自动做边界检查。
2. `other=None` 时，被掩掉位置的值是**未定义的**。结果要喂给后续算术，就必须给 `other`。
3. 只给 `other` 不给 `mask` 会在编译期直接报错，不是静默忽略。

最常见的 bug 是把 `tl.load(p, mask=m)` 的结果直接喂给 `tl.sum`：被掩掉的位置是未定义值，归约结果就是垃圾。
给 `other=0.0` 就干净了。`tl.store` 没有 `other` —— mask 为假就是不写。

### 2.4 块指针已死，张量描述符接替

早期 Triton 用 `tl.make_block_ptr(base, shape, strides, offsets, block_shape, order)` 配合 `tl.advance` 表达「父张量里的一块」。

这条路在 Triton 3.9.0 已被移除：两个函数仍在命名空间里，但调用即抛 `NotImplementedError`，`tl.load` / `tl.store` 也不再接受 `boundary_check` / `padding_option`。接替它的是张量描述符：

```python
desc = tl.make_tensor_descriptor(A, shape=[M, K], strides=[K, 1],
                                 block_shape=[BLOCK_M, BLOCK_K])
a = desc.load([m_off, k_off])
```

约束比块指针多：base 必须 16 字节对齐、最后一维必须连续、只支持 2–5 维，device 侧构造还要先 `triton.set_allocator(...)` 给它一块全局内存草稿。
回报是在支持 TMA 的 NVIDIA GPU 上它会落成真正的 TMA 描述符，搬运交给 TMA 硬件。

### 2.5 autotune：把调参变成搜索

```python
@triton.autotune(
    configs=[
        triton.Config({'BLOCK_M': 64,  'BLOCK_N': 64,  'BLOCK_K': 32}, num_warps=4, num_stages=3),
        triton.Config({'BLOCK_M': 128, 'BLOCK_N': 256, 'BLOCK_K': 64}, num_warps=8, num_stages=4),
    ],
    key=['M', 'N', 'K'],
)
@triton.jit
def kernel(...):
    ...
```

`triton.Config(kwargs, num_warps=4, num_stages=3, num_ctas=1, maxnreg=None, pre_hook=None, ir_override=None)`：

- `kwargs` 是传给 kernel 的元参数（那些 `tl.constexpr`）。
- `num_warps` 是一个 program 用几个 warp（`8` 即 256 线程）。
- `num_stages` 是编译器做循环软件流水用几级，官方措辞是 software-pipelining loops。
- `num_ctas` 是 block cluster 里的 block 数，只有 SM90+ 有意义。
- `maxnreg` 是每线程寄存器上限，对应 PTX 的 `.maxnreg`。

`triton.autotune(configs, key, ...)` 的 `key` 是参数名列表，这些参数的值一变就重跑全部配置；`prune_configs_by` 可以剪枝；
设 `TRITON_PRINT_AUTOTUNING=1` 能把每个配置的耗时与最终选中的那个打出来。

成本要算进去：autotune 是**每个 key 值跑一遍所有配置**。key 里放 `M, N, K` 意味着每遇到一个新形状就重测一轮。
在形状多变的推理服务里这可能不可接受 —— 上线时通常把 key 收窄到 batch 档位，或者关掉 autotune 把配置写死。

### 2.6 Triton 擅长什么、卡在哪

擅长的：

- 逐元素与归约（`tl.sum` / `tl.max` / `tl.cumsum` 一行就是一次块内归约，不用自己写 warp shuffle 树）。
- 算子融合（matmul + bias + 激活写进一个 kernel，中间结果留在寄存器里）。
- attention 变体（变长、mask、在线 softmax 都能在 tile 层面直接表达）。
- 跨后端（同一份源码可跑 NVIDIA 与 AMD）。

卡住的部分都在「编译器替你决定」这件事上：

- **warp 级编排做不了**。warp 专用化（producer 只搬数据、consumer 只算）在 Triton 里是编译器 pass 决定的，用户的间接旋钮只有 `tl.range(..., warp_specialize=...)` 与 `num_stages`。
- **寄存器与共享内存不能精确编排**。`maxnreg` 只能给上限，不能指定「哪几个 warp 多拿、哪几个少拿」。
- **异步流水的结构不能自定义**。`num_stages` 是一个整数，不是一张流水图。

拿 FlashAttention-3（arXiv:2407.08608）做对照：它靠 producer warpgroup 只发 TMA 加载、consumer 只发 WGMMA，
用 `setmaxnreg` 在两者之间重分配寄存器，再加两个 consumer warpgroup 之间的 ping-pong 调度。

论文的消融给出：只留 warp 专用化、去掉 GEMM–softmax 流水是 582 TFLOPs/s，只留流水、去掉 warp 专用化是 570 TFLOPs/s，两者都做是 661 TFLOPs/s。
这三个数是**论文报告值**（H100 SXM5），不是本文实测。三件事里前两件在 Triton 的抽象层上基本没有对应的用户接口。

---

## 三、CuTe DSL：把布局变成可以运算的东西

### 3.1 Layout 就是 (Shape, Stride) 对

CuTe DSL 是 CUTLASS 4.x 起的 Python DSL，PyPI 包名 `nvidia-cutlass-dsl`（4.9.0，2026-12-02 发布），入口是 `import cutlass.cute as cute`。

CUTLASS 仓库 README 对它的定位是：一个与 CuTe C++ 抽象完全一致的低层编程模型，暴露 layout、tensor、硬件 atom 这些核心概念，并给出对硬件线程与数据层级的完全控制。
编译路径是 Python → tracing → MLIR → PTX → SASS，不需要 NVCC / NVRTC。

它最核心的抽象是 Layout —— 一个 `(Shape, Stride)` 对，实现**从坐标到下标**的映射：

```python
import cutlass
import cutlass.cute as cute

row_major = cute.make_layout((M, N), stride=(N, 1))   # stride 是关键字参数
col_major = cute.make_layout((M, N), stride=(1, M))
```

配套的两个函数把这件事说死了：`cute.crd2idx(coord, layout)` 是**展平后的坐标与展平后的 stride 的内积**，
`cute.idx2crd(idx, shape)` 是按字典序把一维下标展开成坐标、**不看 stride**。

所以「行主序」和「列主序」在 CuTe 里不是两套代码，是两个 Layout 值。深挖文里那句「硬件指令要求 A 行主序、B 列主序」在这里变成「换一个 stride 元组」。

### 3.2 用代数表达分块

CuTe 官方文档管这套东西叫 **Layout algebra**：

| 运算 | 语义 |
| --- | --- |
| `coalesce` | 把能合并的相邻 mode 合并，不改变它作为函数的行为 |
| `composition(A, B)` | 函数复合 `A∘B`，结果是另一个 Layout |
| `complement(A, M)` | 找出「A 没选中的那些元素」的 Layout |
| `logical_divide(A, B)` | `A∘(B, B*)` —— 把 A 切成「B 指的那块」和「剩下的那些块」两个 mode |
| `logical_product(A, B)` | `(A, A*∘B)` —— 把 A 按 B 复制若干份 |

`logical_divide` 是分块的数学定义：给定数据布局 A 和 tile 布局 B，结果的第一个 mode 是 tile 本身，第二个 mode 是「tile 的排布」。
再套上 `zipped_divide` / `tiled_divide` / `flat_divide` 三种重排，就能把结果整理成方便取第 k 块的形式。

这解决了手写 kernel 里最脏的那部分活。深挖文 §3.2 讲「让一个 warp 的 32 个线程在共享内存里排成 2×16 的小矩形」，
在 CuTe 里是给 `cute.make_tiled_mma` 传一个 `atom_layout_mnk`。线程到元素的映射、swizzle 消 bank 冲突，都是 Layout 的复合运算。

### 3.3 TMA 与 warpgroup MMA 怎么被表达

Hopper 上的两件新硬件在 CuTe DSL 里各有一个模块。

**TMA** 在 `cutlass.cute.nvgpu.cpasync` 下。官方 Hopper 示例的写法是构造 atom、再做 partition、最后当拷贝原语用：

```python
tma_atom, tma_tensor = cute.nvgpu.cpasync.make_tiled_tma_atom(
    op, tensor, smem_layout, smem_tile, num_multicast=mcast_dim)
tAsA, tAgA = cute.nvgpu.cpasync.tma_partition(tma_atom, ..., smem, gmem)
cute.copy(tma_atom, tAgA[k], tAsA[stage], tma_bar_ptr=bar)
```

**WGMMA** 在 `cutlass.cute.nvgpu.warpgroup` 下，先用 `cute.make_tiled_mma` 构造 tiled MMA：

```python
tiled_mma = cute.make_tiled_mma(
    warpgroup.MmaF16BF16Op(ab_dtype, acc_dtype, instruction_shape,
                           a_src=warpgroup.OperandSource.SMEM,
                           a_major_mode=..., b_major_mode=...),
    atom_layout_mnk=..., permutation_mnk=...)
cute.gemm(tiled_mma, acc, tCrA, tCrB, acc)
```

形状约束是硬的：M 必须是 64，N 在 8 到 256 之间按 8 取值，K 固定（FP16/BF16 是 16，FP8/INT8 是 32）。
流水用 `warpgroup.fence()` / `commit_group()` / `wait_group(n)` 三件套排序。

**warp 专用化没有专门的构造**，官方 FAQ 的回答是「和 C++ 里完全一样的做法，只是换成 Python 语法」：拿 `cute.arch.warp_idx()` 做分支。

配 `cute.arch.warpgroup_reg_alloc` / `warpgroup_reg_dealloc` 在 warpgroup 之间重分配寄存器，外层套 `cutlass.pipeline` 的 pipeline 对象。

**这些是 Triton 给不了的。** Triton 把 warpgroup 的角色分配藏在编译器 pass 里；CuTe DSL 把「谁搬、谁算、寄存器怎么分」写成你手里的参数。

### 3.4 代价与分工

代价是学习曲线。`composition` 的语义要读完「divide out the stride」和「mod out the shape」两段才讲得清；
写法上是编译期 Python int / `cutlass.Constexpr` 与运行期 `Int32` / `Float32` 两套值混用，`print` 只对静态值有效，动态值要用 `cute.printf`。

**版本风险是真实存在的**：官方 FAQ 写着 beta 期间不承诺可移植性，pipeline、scheduler 这类 helper 类可能随社区反馈调整；
弃用策略是「至少隔四个小版本才移除」，4.6 里弃用的东西最早 4.10 才能删。

分工可以这么记（**这是本文的判断**，NVIDIA 官方文档里没有把 CuTe DSL 和 Triton 放在一起比较过）：
快速原型、算子融合、逐元素与归约走 Triton；要用满 Hopper / Blackwell 的 TMA、WGMMA、`tcgen05`、要自己排 warp 角色走 CuTe DSL；
常规形状的矩阵乘、不想自己写，走 cuBLASLt。

---

## 四、库路线：cuBLASLt 的启发式与 epilogue

### 4.1 一次启发式查询，返回一批候选

cuBLASLt 文档对它的定位是：一个专用于 GEMM 的轻量库，在矩阵布局、输入类型、计算类型以及**算法与启发式的选择**上提供参数化的灵活性；
并且像 cuFFT 先建 plan 再复用那样，一组选项定下来之后可以反复用于不同输入。

一次完整的调用是四步：建 descriptor（`cublasLtMatmulDescCreate`）、建四个矩阵布局（`cublasLtMatrixLayoutCreate`）、
建 preference（`cublasLtMatmulPreferenceCreate`）、然后查询启发式：

```c
cublasLtMatmulHeuristicResult_t res[8];
int returned = 0;
cublasLtMatmulAlgoGetHeuristic(lt, op, aL, bL, cL, dL, pref,
                               8, res, &returned);
```

返回的候选按**预估计算时间递增**排序。每个 `cublasLtMatmulHeuristicResult_t` 有四个字段要读：

- `algo`：传给 `cublasLtMatmul`。
- `workspaceSize`：这个 algo 实际要多少工作区。
- `state`：**只有它是 `CUBLAS_STATUS_SUCCESS` 时其余字段才有效**。
- `wavesCount`：设备利用度，`1.0f` 表示能占满整张卡。

两个默认值会让很多人吃亏：

| preference 属性 | 默认值 | 后果 |
| --- | --- | --- |
| `CUBLASLT_MATMUL_PREF_MAX_WORKSPACE_BYTES` | **0** | 不给工作区，需要工作区的算法被直接排除 |
| `CUBLASLT_MATMUL_PREF_SEARCH_MODE` | `CUBLASLT_SEARCH_BEST_FIT` | 按最佳匹配搜 |

`cublasLtMatmulSearch_t` 只有两个取值：`CUBLASLT_SEARCH_BEST_FIT` 与 `CUBLASLT_SEARCH_LIMITED_BY_ALGO_ID`（后者要先 `cublasLtMatmulAlgoInit`）。

想自己挑算法就走第二条，三步：

1. `cublasLtMatmulAlgoGetIds` 拿 ID 列表。
2. `cublasLtMatmulAlgoInit` 初始化。
3. `cublasLtMatmulAlgoCapGetAttribute` 查能力、`cublasLtMatmulAlgoConfigSetAttribute` 改配置（tile ID、split-K 数量、reduction scheme、CTA swizzling）。

如果 `algo` 传 `NULL`，`cublasLtMatmul` 会**隐式做一次默认启发式查询**。这很方便，但默认 preference 是零工作区 —— 这是「同一个算子换一次调用方式就变慢」的常见来源。
启发式查询本身在主机 CPU 上跑，官方说耗时是几十微秒量级，所以文档建议**每个形状只查一次并缓存结果**。

### 4.2 候选不等于最优，NVIDIA 自己这么写

这一点值得单独拎出来，因为「用了 cuBLASLt 就到头了」是个很常见的误解。

cuBLASLt 参考文档只说候选是按**预估**时间排序的，没承诺最优。更直接的表述在 NVIDIA 2024 年 6 月的官方博客里：
默认运行时启发式**并不保证严格最快**，cuBLAS 因此才暴露 `cublasLtMatmulAlgoGetHeuristic` 让用户自己做 auto-tuning。

博客里那套推荐系统在大规模问题空间上达到的是最佳可用性能的 **93%（geomean）**。换句话说，**剩下那 7% 要靠你自己遍历候选并计时**：
把 `requestedAlgoCount` 放大、逐个候选计时、缓存胜者。缓存的失效条件是 descriptor、epilogue、对齐、库版本、目标 GPU 任一变化。

### 4.3 epilogue 融合：库自带的融合入口

`CUBLASLT_MATMUL_DESC_EPILOGUE` 加上 `CUBLASLT_MATMUL_DESC_BIAS_POINTER`，就是库路线版本的算子融合：

```c
cublasLtEpilogue_t epi = CUBLASLT_EPILOGUE_GELU_BIAS;
cublasLtMatmulDescSetAttribute(op, CUBLASLT_MATMUL_DESC_EPILOGUE,     &epi,  sizeof epi);
cublasLtMatmulDescSetAttribute(op, CUBLASLT_MATMUL_DESC_BIAS_POINTER, &bias, sizeof bias);
```

可选的 epilogue 覆盖了前向与反向两条路：`RELU` / `GELU` 及其 `_BIAS` 组合、带 `_AUX` 的版本（额外输出一份激活前的值，供反向用）、
`DRELU` / `DGELU` 梯度版本、以及 `BGRADA` / `BGRADB` 两种 bias 梯度。三条约束必须记住：

- bias 向量的长度必须等于 **D 的行数**，且元素连续存放（stride 为 1）；
- **D 的内存序是 `CUBLASLT_ORDER_ROW` 时，「激活 + bias」组合的 epilogue 不支持**；
- batch mode 是 `CUBLASLT_BATCH_MODE_POINTER_ARRAY` 时只支持 `CUBLASLT_EPILOGUE_DEFAULT`，是 `CUBLASLT_BATCH_MODE_GROUPED` 时只支持 `DEFAULT` 与 `BIAS`。

第二条尤其要注意：它意味着 row-major 框架直接调 cuBLASLt 拿不到 bias+GELU 融合，得先把问题转成列主序的等价形式。

### 4.4 库不够用的四种情况

**要融合的东西不在 epilogue 列表里。** 库只覆盖它列出来的那些后处理。要融合的是 softmax、量化加反量化、MoE 的路由、或者两个相邻 GEMM 之间的任意计算，库路线就没了。

**形状很特殊。** cuBLASLt 文档明确写着它不保证支持所有尺寸与配置，主业是提供最快的 kernel，所以会带隐含限制。
深挖文 §6 举的例子在这里成立：decode 阶段 M 极小（M = batch × 1 个 query），这种形状是访存受限的，而通用库是按大 M 优化的。

**精度组合非常规。** FP8 的 `CUDA_R_8F_E4M3` / `CUDA_R_8F_E5M2` 库是支持的，但缩放方式要通过 `CUBLASLT_MATMUL_DESC_A_SCALE_MODE` 一类属性指定，默认是 `CUBLASLT_MATMUL_MATRIX_SCALE_SCALAR_32F`。更怪的组合就要自己写。

**算子根本不是 GEMM。** 库不会替你写 attention、不会写稀疏结构、不会写自定义的采样。

---

## 五、三条路线对照与决策

### 5.1 对照表

| 维度 | 手写 CUDA | Triton | CuTe DSL | cuBLASLt |
| --- | --- | --- | --- | --- |
| 你写的抽象层 | 一个线程的标量代码 | 一个 tile 的张量运算 | Layout 与 tiled atom 的组合 | 一次 API 调用的参数 |
| 谁决定线程映射 | 你 | 编译器 | 你（用 Layout 表达） | 库 |
| 融合能力 | 任意 | 任意 | 任意 | 只限 epilogue 列表 |
| 新硬件跟进 | 你自己重写 | 等编译器 pass | 有对应模块即用 | 库自动跟上 |
| warp 级编排 | 完全可控 | 编译器决定 | 可控 | 不可控 |
| 学习曲线 | 陡，且要按架构重来 | 平 | 陡，且随版本动 | 平 |
| 卡在哪 | 六条件组合门槛 | 细节被隐藏 | 概念多、版本敏感 | epilogue 与形状覆盖不到 |

### 5.2 决策表

| 情况 | 走哪条 |
| --- | --- |
| 常规形状 + 标准精度 + 不需要融合 | cuBLASLt，先查启发式再逐候选计时 |
| 要 bias / GELU / ReLU 融合，且 D 不是 row-major | cuBLASLt 的 epilogue |
| 要融合的东西不在 epilogue 列表里 | Triton |
| 逐元素、归约、attention 变体 | Triton |
| 形状畸变（M 极小、稀疏、非常规布局） | Triton 先试，不够再下沉 |
| 要用满 TMA / WGMMA / `tcgen05`，要自己排 warp 角色 | CuTe DSL |
| 以上都试过，仍然差一点 | 手写 CUDA |
| 算子占总耗时不到几个百分点 | 都不写，先去看别处 |

### 5.3 什么时候不该自己写

1. **profile 里占比够大吗？** 起步文 §2.1 的结论在这里直接适用 —— kernel 不是大头时，优化 kernel 是浪费时间。
2. **库或 Triton 已经覆盖了吗？** 常规形状 + 标准精度 + 不需要融合，就直接用库。
3. **融合的字节账算过吗？** 省下的字节数 ÷ 显存带宽 = 省下的时间。这个数相对总耗时太小，融合就不值得为它开一个 kernel。

还有一条容易忽略的：**不要为了「学」而上生产**。手写矩阵乘的价值在理解，不在上线 —— 起步文第六节和深挖文第六节都说了同一句话，这里第三次说。

---

## 六、自测

1. `tl.load(p, mask=m)` 与 `tl.load(p, mask=m, other=0.0)` 喂给 `tl.sum` 时结果有什么不同？为什么？
2. `tl.constexpr` 标注的块大小为什么必须是编译期常量？它换来了什么？
3. `tl.make_block_ptr` 现在还能用吗？接替它的是什么，后者的约束有哪些？
4. `triton.Config` 的 `num_warps` 与 `num_stages` 各控制什么？`triton.autotune` 的 `key` 放 `M, N, K` 有什么代价？
5. CuTe 的 Layout 是什么？`logical_divide` 的两个 mode 分别是什么？
6. `cublasLtMatmulAlgoGetHeuristic` 返回的候选按什么排序？`cublasLtMatmulHeuristicResult_t` 的 `state` 字段该怎么读？
7. `CUBLASLT_MATMUL_PREF_MAX_WORKSPACE_BYTES` 的默认值是多少？不改它会排除掉哪些算法？
8. 为什么说「用了 cuBLASLt 就到头了」是误解？官方博客给的数字是多少？
9. 库路线的 epilogue 融合有哪三条硬约束？row-major 的框架会遇到哪一条？

---

## 七、边界与未核实项

- **本文没有在目标硬件上跑过任何基准。** 文中唯一的性能数字是 FlashAttention-3 论文的消融表（582 / 570 / 661 TFLOPs/s，H100 SXM5）与 cuBLASLt 博客的 93% geomean，两者都是**论文 / 官方博客报告值**。
- **WebFetch 在本次写作环境里对 docs.nvidia.com、triton-lang.org、github.com 全部被拦**，官方文档只能通过 `curl` 抓取原页、检索摘要与本地 Triton 源码核对。Triton 的 API 语义以**本地 Triton 3.9.0 源码**为准，官方文档页面作旁证。
- **Triton API 随版本变化很快。** 本文以 3.9.0 为准：`tl.make_block_ptr` / `tl.advance` 在该版本已抛 `NotImplementedError`，3.8 及更早的教程代码在 3.9.0 上跑不起来。
- **`tl.dot` 的最小形状约束是后端提供的。** Triton 3.9.0 的 NVIDIA 后端对 FP16/BF16 要求 M ≥ 1、N ≥ 1、K ≥ 16，FP32 是 K ≥ 8，INT8/FP8 是 K ≥ 32。网上流传的「每个维度都要 ≥ 16」是旧版本的说法，**旧版本的确切阈值本次未核实**。
- **CuTe DSL 的 API 在 CUTLASS 4.x 的小版本之间动过。** 本文的模块路径与函数名取自 4.9.0 的官方文档与示例，具体签名请以你安装的版本的文档为准。示例目录在 4.9 里是 `examples/python/CuTeDSL/cute/hopper/...`，4.2 及更早是扁平结构。
- **CuTe DSL 与 Triton 的分工是本文的判断。** 本次在 CUTLASS 文档里**没有**找到任何把两者放在一起比较的官方表述。
- **cuBLASLt 的 epilogue 与 compute type 的关系未核实。** 本次核到的 epilogue 限制是 batch mode、D 的内存序以及 n 方向切分，**没有**在官方文档里找到「某个 epilogue 只支持某个 compute type」的说法。
- **`cublasLtMatmulSearch_t` 只有两个取值。** 网上资料里出现过 `CUBLASLT_SEARCH_EXHAUSTIVE` 之类的名字，**本次在 cuBLAS 13.5 文档里查不到**。
- **本文没有覆盖**：CUTLASS C++ 模板体系、cuDNN 的卷积与 attention 融合、多 stream 与 CUDA Graph 对这些路线的影响、以及 Gluon 与 TLX 这类 Triton 的低层扩展。

---

## 八、参考资料

核对时间：2026-12-07。

| 事实 | 出处 |
| --- | --- |
| `tl.load` / `tl.store` / `tl.dot` / `tl.arange` / `tl.program_id` / `tl.maximum` 的签名与语义；`tl.make_tensor_descriptor` 的约束 | [Triton Language API](https://triton-lang.org/main/python-api/triton.language.html)、[triton.language.dot](https://triton-lang.org/main/python-api/generated/triton.language.dot.html)、[triton.language.make_tensor_descriptor](https://triton-lang.org/main/python-api/generated/triton.language.make_tensor_descriptor.html) |
| `triton.Config` 的五个参数与默认值；`triton.autotune` 的 `configs` / `key` / `prune_configs_by` | [triton.Config](https://triton-lang.org/main/python-api/generated/triton.Config.html)、[triton.autotune](https://triton-lang.org/main/python-api/generated/triton.autotune.html) |
| tile-based SPMD 模型；Triton 把布局 / 内存分配 / 数据搬运 / 异步性交给编译器、手调低层代码可以打败它；Triton 的起源 | [Introduction to Gluon](https://triton-lang.org/main/getting-started/tutorials/gluon/intro.html)、[Triton（MAPL 2019）](http://www.eecs.harvard.edu/htk/publication/2019-mapl-tillet-kung-cox.pdf) |
| `tl.make_block_ptr` / `tl.advance` 在 3.9.0 抛 `NotImplementedError`；`boundary_check` / `padding_option` 一并移除 | 本地 Triton 3.9.0 源码（`triton/language/core.py`）；[pytorch#154025](https://github.com/pytorch/pytorch/issues/154025)、[vllm#60502](https://github.com/vllm-project/vllm/pull/60502) |
| Layout = (Shape, Stride)、`crd2idx` / `idx2crd`、Layout algebra 五个运算的定义 | [CuTe Layouts](https://docs.nvidia.com/cutlass/latest/media/docs/cpp/cute/01_layout.html)、[CuTe Layout Algebra](https://docs.nvidia.com/cutlass/latest/media/docs/cpp/cute/02_layout_algebra.html) |
| 包名 `nvidia-cutlass-dsl`、`make_layout` / `make_tiled_mma` / `copy` / `gemm` 的签名；编译到 PTX 再到 SASS；beta 期可移植性声明与弃用策略 | [CuTe DSL Overview](https://docs.nvidia.com/cutlass/latest/media/docs/pythonDSL/overview.html)、[FAQ](https://docs.nvidia.com/cutlass/latest/media/docs/pythonDSL/faqs.html)、[Core API](https://docs.nvidia.com/cutlass/latest/media/docs/pythonDSL/cute_dsl_api/cute.html)、[CUTLASS README](https://github.com/NVIDIA/cutlass/blob/main/README.md) |
| warpgroup MMA 的模块与形状约束（M = 64、8 ≤ N ≤ 256 步长 8、K 固定）、`fence` / `commit_group` / `wait_group`；`make_tiled_tma_atom` / `tma_partition` 与 Hopper 示例；warp 专用化靠 `cute.arch.warp_idx()` 手动分支 | [WGMMA Programming Guide](https://docs.nvidia.com/cutlass/latest/media/docs/pythonDSL/guides/mma/wgmma_programming.html)、[cpasync API](https://docs.nvidia.com/cutlass/latest/media/docs/pythonDSL/cute_dsl_api/cute_nvgpu_cpasync.html)、[Hopper dense_gemm 示例](https://github.com/NVIDIA/cutlass/blob/main/examples/python/CuTeDSL/cute/hopper/kernel/dense_gemm/dense_gemm.py) |
| cuBLASLt 的定位与 plan 复用类比、不保证支持所有尺寸与配置；启发式按预估时间递增排序；`cublasLtMatmulHeuristicResult_t` 四个字段；preference 默认值；`cublasLtMatmulSearch_t` 两个取值；传 NULL algo 时隐式查询；epilogue 取值与三条约束；FP8 类型与 scale mode | [cuBLAS 文档](https://docs.nvidia.com/cuda/cublas/index.html) |
| 默认运行时启发式「不保证严格最快」、推荐系统达到最佳可用性能的 93%（geomean） | [Introducing Grouped GEMM APIs in cuBLAS（NVIDIA 技术博客，2024-06-12）](https://developer.nvidia.com/blog/introducing-grouped-gemm-apis-in-cublas-and-more-performance-updates/) |
| FlashAttention-3 的 warp 专用化、`setmaxnreg`、ping-pong 调度与消融数字 | [FlashAttention-3（arXiv:2407.08608）](https://arxiv.org/abs/2407.08608) |
| 手写矩阵乘的三代优化、Tensor Core 的三个隐藏成本、`wgmma` 与 `tcgen05` | [矩阵乘的三代优化](../matmul-optimization-tiles-and-tensor-cores/index.md) |
| ncu 诊断流程、Roofline 判据、「kernel 不是大头就别优化 kernel」 | [性能分析与算子调优](../perf-analysis-and-kernel-tuning/index.md) |

---

**下一篇看** [训练并行与显存优化：把一张卡放不下的模型，切给多张卡](../../L4-training-parallel/training-parallelism-and-memory/index.md) ——
算子这一层到此为止：能写对、能找到瓶颈、知道什么时候不该手写。再往上一层，是单卡放不下时怎么切，
切法的每一步都要先算清显存账。

想把本文第二节里被编译器藏起来的那些事拆开看，同阶段的深挖文讲了共享内存分块为什么顺手把访存变成合并的、
双缓冲为什么必须改同步结构、`mma.sync` 的 lane 映射到底长什么样。

看完 [矩阵乘的三代优化：从一行代码到打满 Tensor Core](../matmul-optimization-tiles-and-tensor-cores/index.md) 再回来看 Triton 的 `tl.dot` 落成了什么，就有实感了。
