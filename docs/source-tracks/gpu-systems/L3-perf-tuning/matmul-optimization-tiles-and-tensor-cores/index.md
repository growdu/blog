---
description: "手写矩阵乘的三代优化：朴素实现为什么慢、共享内存分块与双缓冲怎么救、向量化访存与 Tensor Core 怎么接上，以及一条完整的「矩阵乘打满 Tensor Core」的路线。"
gpu_lab: true
---

# 矩阵乘的三代优化：从一行代码到打满 Tensor Core

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。这篇是「算力与系统」合集 L3 系列的深挖文：把「写矩阵乘」这件事拆成三代 —— ①朴素三重循环，②共享内存分块 + 双缓冲 + 向量化访存，③Tensor Core（WMMA / `mma.sync`）。每代都给出：为什么慢（算术强度、访存量、指令数）、改了什么、收益从哪来、怎么验证、什么时候不值得。还给了三张账（访存账、指令账、同步账）、一个完整的调优决策顺序，以及「面试里怎么讲」的答法。API 与指令口径取自 NVIDIA CUDA 官方文档与 CUTLASS / cuBLAS 文档；**本文没有在目标硬件上跑过基准**，所有加速比是**按公式推导的上界**，不是实测值。核对时间 2026-12-06。 | 2026-12-06 |

> **分块为什么能加速矩阵乘？** 对照第二、三节，数一数同一块数据被读取了几次。
>
> 延伸阅读　[怎么找到最耗时的算子？](../perf-analysis-and-kernel-tuning/index.md) · [什么时候值得手写算子？](../dsl-and-library-kernels/index.md)

上一篇讲了**怎么量**：用 ncu 说清一个 kernel 慢在哪。这一篇拿**矩阵乘**当标本，
把「量出来的结论 → 怎么改」这条路走完一遍。

选矩阵乘不是随手挑的。它是所有深度学习计算里**占比最大**的一个算子
（Transformer 的前向里，矩阵乘与注意力占了绝大部分 FLOPs），
也是**面试里最常被要求现场写**的东西。

矩阵乘的好处是：它有**确定的访存量**和**确定的 FLOPs**，
所以「这一版比上一版快多少」可以**先算出来，再验证** ——
这正是性能工程里最理想的形态。

---

## 一、先把账算清楚

写任何优化之前，先做一件事：**把这一版的 FLOPs 和访存字节数写下来。**

矩阵乘 C = A × B，A 是 M×K，B 是 K×N，C 是 M×N。

### 1.1 FLOPs 账

一次乘加（MAC）算 2 个 FLOPs（一次乘 + 一次加）。
总共 M×N×K 个 MAC，所以：

```
FLOPs = 2 × M × N × K
```

### 1.2 访存账

如果每次算 C 的一个元素都从全局内存读 A 和 B 的整行整列，
那访存量是天文数字。反过来看**最优情况**：每读一次 A、B 的元素，
它被用上多少次？

- A 的每个元素 a[i][k] 被用到 N 次（第 N 列都要它）；
- B 的每个元素 b[k][j] 被用到 M 次（第 M 行都要它）；
- C 的每个元素只写一次。

所以**理论最小访存量**是：

```
Bytes = (M×K + K×N + M×N) × sizeof(dtype)
```

于是得到这一版的**算术强度**：

```
AI = FLOPs / Bytes = 2MNK / ((M×K + K×N + M×N) × sizeof)
```

拿 M=N=K=4096、FP32（4 字节）算：

- FLOPs = 2 × 4096³ = 1.374 × 10¹¹ ≈ 137 GFLOP
- Bytes = 3 × 4096² × 4 = 2.01 × 10⁸ ≈ 201 MB
- AI ≈ 683 FLOP/byte

对照 H100 的拐点算术强度（BF16 稠密 989 TFLOPS ÷ 3.35 TB/s ≈ **295 FLOP/byte**）
—— 683 > 295，所以**这个尺寸的矩阵乘在 H100 上是计算受限的**，
理论上能跑满算力。

对照 RTX 3060（FP32 12.7 TFLOPS ÷ 360 GB/s ≈ **35 FLOP/byte**）
—— 683 >> 35，同样计算受限，而且余量大得多。

**这两个数字很重要**：它们说明**矩阵乘是一个「值得优化」的算子**，
而且在现代卡上**有算力可挖**。如果一个算子的 AI 远低于拐点，
那你再怎么调都是访存受限的，努力方向完全不同。

### 1.3 拐点随精度变

注意上面的对照用了两套不同的精度与峰值。**拐点不是常数**：

| 卡与精度 | 峰值算力 | 显存带宽 | 拐点 AI |
| --- | --- | --- | --- |
| H100 SXM5 FP32 | 67 TFLOPS | 3.35 TB/s | ≈ 20 FLOP/byte |
| H100 SXM5 BF16 Tensor Core | 989 TFLOPS | 3.35 TB/s | ≈ 295 FLOP/byte |
| H100 SXM5 FP8 Tensor Core | 1979 TFLOPS | 3.35 TB/s | ≈ 590 FLOP/byte |
| RTX 3060 FP32 | 12.7 TFLOPS | 360 GB/s | ≈ 35 FLOP/byte |

**这张表就是「为什么量化能提速」的全部理由**：
把 dtype 从 BF16 换成 FP8，峰值算力翻倍，拐点 AI 也翻倍 ——
同一个 kernel 的 AI 不变，它相对拐点的位置就变了一半。

**所以判断一个 kernel 是不是计算受限，必须先说清它用的是哪一档精度。**
用 FP32 的峰值去判一个 BF16 Tensor Core 的 kernel，结论会差 15 倍。

---

## 二、第一代：朴素实现与它慢在哪

```cuda
// 教科书写法：每个线程算 C 的一个元素
__global__ void matmul_naive(const float* A, const float* B, float* C,
                              int M, int N, int K) {
    int row = blockIdx.y * blockDim.y + threadIdx.y;
    int col = blockIdx.x * blockDim.x + threadIdx.x;
    if (row >= M || col >= N) return;

    float sum = 0.0f;
    for (int k = 0; k < K; ++k) {
        sum += A[row * K + k] * B[k * N + col];
    }
    C[row * N + col] = sum;
}
```

这个 kernel **结果是正确的**。它慢在三个地方，而且三个地方的量级差很多。

### 2.1 病根一：访存量差了 K 倍

朴素写法里，**同一个 block 内的所有线程**都要读 A 的同一行 `A[row*K + k]`。
更糟的是：**同一个 warp 内相邻线程**读的是 B 的相邻列
（`B[k*N + col]`，col 连续）—— 这部分访存是**合并的**，还行；
但 A 的读是**广播**（同一地址被 32 个线程读），硬件靠广播机制消化，
不算大问题。

真正的问题是：**A 和 B 的每个元素被反复从 L2 / 显存读**。
第 k 轮里，整个 grid 读的字节数是：

```
每轮：(M×K + K×N) × 4 字节
共 K 轮：K × (M×K + K×N) × 4 字节
```

而理论最小只需要 `(M×K + K×N + M×N) × 4` 字节。
**多出来的是 K 倍**（M=N=K=4096 时是 4096 倍）。

这块冗余全靠 L2 挡。H100 的 L2 是 50 MB，
而 A + B 一共 128 MB —— **装不下**。所以相当一部分访存真的打到了显存。

### 2.2 病根二：访存不合并

A 的访问 `A[row*K + k]`：相邻线程（相邻 col）读的地址相差 4096 字节
—— **完全不合并**。每读一个元素就要一次独立的访存事务，
32 线程的读被拆成 32 个事务，而不是 4 个（128 字节事务）。

**这就是 ncu 会报的 `dram__bytes_read` 远大于理论值、
`l1tex__t_sectors_pipe_lsu_mem_global_op_ld` 异常高的原因。**

### 2.3 病根三：算力被访存拖累

Tensor Core 之外的普通 FP32 FMA 执行单元，
一条指令完成一个乘加。但**取数要等**。
在这个 kernel 里，浮点执行单元（FMA）大部分时间是**闲着的**，
在等 LSU 把数据搬回来。

ncu 上看到的典型画像：
`sm__throughput` 不高、`dram__throughput` 接近 100%、
`warp stall reason` 里 **`Long Scoreboard` 占比很高**。

**Long Scoreboard 就是在等全局内存**。这是访存受限 kernel 的签名。

### 2.4 第一代的量级估计

不实测，只按模型估：假设有效带宽只有峰值的 1/10（访存不合并 + 冗余），
那这一版的时间下界是：

```
时间 ≥ 访存字节数 / 有效带宽
     ≥ K × (M×K + K×N) × 4 / (3.35 TB/s ÷ 10)
```

M=N=K=4096 时：4096 × 1.34×10⁸ 字节 ÷ 335 GB/s ≈ **1.6 秒**。

而打满算力的时间是 137 GFLOP ÷ 989 TFLOPS ≈ **0.14 毫秒**（BF16 情形）
或 137 GFLOP ÷ 67 TFLOPS ≈ **2.05 毫秒**（FP32 情形）。

**差了三个数量级。** 这就是「同一个数学问题，写法不同，差 1000 倍」。

---

## 三、第二代：共享内存分块 + 双缓冲 + 向量化

![分块乘法  /  跟踪一个输出块](./tile.svg)

这一代有三个改动，每一个都能单独解释收益。

<div class="gpu-lab" data-gpu-lab="matmul">
  <h4>交互实验：一次输出块的分块乘法</h4>
  <p class="gpu-lab-note">只跟踪 C 左上角的一个输出块。每一步把 A、B 的对应片段搬进共享内存，随后在片上做乘加；浅蓝色是本段需要的输入片段。</p>
  <div class="gpu-lab-toolbar"></div>
  <div class="gpu-lab-controls"></div>
  <div class="gpu-lab-stage"></div>
  <div class="gpu-lab-status" data-status></div>
  <noscript><p class="gpu-lab__static">浏览器未启用 JavaScript。规则不变：按 K 方向分块，A 和 B 片段进入共享内存后，会被同一个输出块内的多个线程复用。</p></noscript>
</div>

沿用上面的 6 × 6 矩阵，在[分块读数对照](/labs/gpu-systems/#tile)里换成边长 3 的块。两种读法的左上角结果相同，全局读取量差几倍？

### 3.1 改动一：分块（tiling）—— 把冗余访存塞进片上

**思路**：既然问题是「A 和 B 的元素被重复读」，
那就让**一个 block 负责的一小块输出**，
把这一小块需要的 A、B 片段**一次性搬进共享内存**，
然后在共享内存里算。

具体地，设块大小 `BM × BN`，K 方向切 `BK` 一段：

1. block 负责 C 的 `BM × BN` 那一块；
2. K 循环每次走 `BK` 步：把 A 的 `BM × BK` 片段和 B 的 `BK × BN` 片段
   从全局内存搬进共享内存（`__shared__` 数组）；
3. `__syncthreads()` 等搬完；
4. 每个线程在共享内存里累加它负责的那几个输出；
5. 再 `__syncthreads()`，然后进入下一段 K。

**访存量的变化**：A 的每段被读进共享内存后，
在 block 内被**所有 BN 列的线程**复用 —— 复用倍数是 `BN`。
B 的复用倍数是 `BM`。

全局访存字节数变成：

```
Bytes ≈ (M×K + K×N) × (N/BN + M/BM) / K 段数修正后 ≈ (M×K×M/BM + K×N×N/BN) × 4
```

以 `BM = BN = 128`、M=N=K=4096 为例：
- A 被读 4096/128 = 32 次
- B 被读 32 次

总访存 ≈ 32 × (2 × 4096² × 4) = 4.3 GB。

比朴素版（4096 倍冗余）好了两个数量级，而且**关键在于**：
现在 A 的一行被读进共享内存后，同一个 warp 的 32 个线程读的是
**连续的 32 个 float**（128 字节）—— **合并访存**。

### 3.2 改动二：让共享内存的访问也合并

分块之后，如果线程到元素的映射没设计好，
共享内存里又会出 bank 冲突。

**标准做法：让一个 warp 的 32 个线程在共享内存里排成 2×16 的小矩形**
（16 行 × 16 列，每个线程算 16 个输出：2 行 × 8 列），
这样：

- 读 `As[row][k]`：同一 warp 内 32 个线程读的是**同一个 k 的 2 个不同 row**
  → 广播 + 2 次访问，**无冲突**；
- 读 `Bs[k][col]`：32 个线程读的是 16 个不同 col × 2 个相同 k
  → 16 个连续 float（64 字节）落在 16 个不同 bank → **无冲突**。

共享内存有 **32 个 bank、每个 bank 4 字节**。
**只要同一个 warp 内 32 个线程访问 32 个不同的 bank 就没有冲突**；
访问同一个 bank 的不同地址就是冲突，会被串行化。

**这一层是「共享内存分块」真正的技术含量所在。**
很多人以为分块只是为了复用数据，其实**一半的价值在于它顺手把访存模式变成了合并的**。

### 3.3 改动三：双缓冲（double buffering）

分块之后新出现了一个瓶颈：**同步**。

朴素分块的执行流是：

```
搬数据 → 同步 → 算 → 同步 → 搬数据 → 同步 → 算 → ...
```

`__syncthreads()` 期间**所有线程都在等**，
搬数据的时候**所有线程都闲着**。搬数据的带宽利用只有一小部分。

**双缓冲**的做法：开**两块**共享内存 `smem[0]` 和 `smem[1]`：

```
搬第 0 段到 smem[0]
for k in 0..K/BK:
    异步发起第 k+1 段的搬数据 → smem[(k+1)%2]
    同步等第 k 段就绪
    用 smem[k%2] 算第 k 段
```

搬与算**重叠**了。CUDA 里用 `cp.async`（`__pipeline_memcpy_async`，
sm_80+）或 `cuda::memcpy_async` 实现真正的异步拷贝；
sm_75 及更早可以用双缓冲 + 手动 `__syncthreads()` 达到类似效果。

**注意一个容易踩的坑**：双缓冲把同步结构改成了**流水**，所以
「算第 k 段」和「搬第 k+1 段」用的是**不同的共享内存**，
同步点从「一次全局同步」变成了「每轮一次、但只等一段」。
如果代码里还留着「搬 → 同步 → 算 → 同步」的老结构，
双缓冲就退化成了「两个缓冲区轮流用」，**没有任何重叠收益**。

### 3.4 改动四：向量化访存（float4）

最后一个改动：**一次搬 4 个元素**。

- 读 `A` 时用 `reinterpret_cast<const float4*>` 一次读 16 字节；
- 一个 warp 的 32 线程一次读 32 × 16 = **512 字节**，
  而不是一个 128 字节事务 —— **指令数降到 1/4**。

CUDA 的向量类型（`float4` / `half8` 等）要求**16 字节对齐**。
`cudaMalloc` 返回的内存天然满足，但如果你从 `malloc` 或某个
offset 拿指针，**必须自己保证对齐**（`cudaMalloc` 出来再加 offset 也要算准）。

### 3.5 第二代之后：还剩多少瓶颈

把上面几项都做了之后：

- 访存冗余：从 K 倍降到 M/BM + N/BN 倍（几十倍）；
- 访存合并：全局访存合并，共享内存访问无 bank 冲突；
- 同步：搬与算重叠；
- 指令：向量化后访存指令数降 4 倍。

剩下的瓶颈就变成**真正的算力**了 —— 也变成**浮点执行单元**的瓶颈。

但注意：普通 FP32 FMA 执行单元在 H100 上只有 67 TFLOPS。
**Tensor Core 的 BF16 是 989 TFLOPS —— 差 15 倍。**

所以第二代到第三代，还有 15 倍要拿。

---

## 四、第三代：Tensor Core

### 4.1 为什么必须上 Tensor Core

Tensor Core 不是一个「更快的 FMA 指令」，它是一个**独立的执行单元**，
有**自己的寄存器文件和指令流**。

关键差别在于**一次算多少**：

- 普通 FMA 执行单元：一条指令做 **1 个 MAC**（每线程），
  指令吞吐就是浮点执行单元吞吐的上限；
- Tensor Core：一条 MMA 指令做**一整块**矩阵乘累加。

在 Ampere（sm_80）及之后的架构上，硬件指令是 `mma.sync.aligned.m16n8k16`：
它一次算 **16×8×16** 的乘加。A 操作数是 16×16，B 是 16×8，
输出 C/D 是 16×8。

**每条指令的 MAC 数 = 16×8×16 = 2048**，由 warp 的 32 个线程协同完成
（每线程负责 2048/32 = 64 个 MAC）。

这意味着**同样的 FLOPs，指令数少了几个数量级** ——
从「受指令发射率限制」变成「受 Tensor Core 阵列限制」。

### 4.2 两层 API：WMMA 与 `mma.sync`

CUDA 给你两层接口。

**高层：WMMA（`nvcuda::wmma`）**，sm_70+ 可用：

```cuda
#include <mma.h>
using namespace nvcuda;

__global__ void matmul_wmma(const half* A, const half* B, float* C,
                            int M, int N, int K) {
    // 声明 16×16×16 的 fragment
    wmma::fragment<wmma::matrix_a, 16, 16, 16, half, wmma::row_major> a_frag;
    wmma::fragment<wmma::matrix_b, 16, 16, 16, half, wmma::col_major> b_frag;
    wmma::fragment<wmma::accumulator, 16, 16, 16, float> c_frag;

    wmma::fill_fragment(c_frag, 0.0f);

    // 从共享内存加载到寄存器
    wmma::load_matrix_sync(a_frag, A_ptr, ldm);
    wmma::load_matrix_sync(b_frag, B_ptr, ldm);

    // 一次 MMA：c_frag += a_frag × b_frag
    wmma::mma_sync(c_frag, a_frag, b_frag, c_frag);

    // 写回
    wmma::store_matrix_sync(C_ptr, c_frag, ldm, wmma::mem_row_major);
}
```

几个必须记住的点：

1. **所有调用都是 warp 集体的**（warp-collective）。
   一个 warp 里 32 个线程必须**执行同一个** `mma_sync`，
   不能有分支让一部分线程跳过 —— **这会未定义行为**。
2. **累加器必须先初始化**。`fill_fragment` 漏掉是最常见的 bug，
   而且它**不报错**，只是结果不对。
3. **fragment 的元素到线程的映射是未指定的**。
   你不能假设「lane 0 持有 fragment 的第 0 行」——
   这既是限制，也是**保护**：它让你的代码不会依赖某一代硬件的具体布局。
4. `load_matrix_sync` 的指针要**按 256 字节对齐**，`ldm` 要是 16 字节的倍数。

**低层：`mma.sync` PTX 指令**，给你精确控制：

```
mma.sync.aligned.m16n8k16.row.col.f32.f16.f16.f32
```

- 形状固定：A 16×16、B 16×8、C/D 16×8；
- `.row.col` 是**硬件约束**（A 行主序、B 列主序），不能改；
- 每 lane 的寄存器数：A = 4 个（8 个 half）、B = 2 个、C/D = 4 个 fp32；
- 元素到 lane 的映射是**完全确定**的，你可以手工排布。

低层的好处是**能做 XOR swizzle**（消除 bank 冲突而不浪费共享内存）
和**更细的调度粒度**（16×8 比 16×16 更细）。
代价是你要自己算清楚每个 lane 该拿哪个元素。

**从 WMMA 迁到 `mma.sync` 是一步台阶，不是一步跳跃。**
先在 WMMA 上跑对，再考虑下沉一层。

### 4.3 Tensor Core 的三个隐藏成本

**成本一：数据类型转换。**

Tensor Core 不吃 FP32 输入（大部分架构上）。
FP32 矩阵乘要先转成 FP16/BF16/TF32 —— **转换本身要花时间和寄存器**。
这就是为什么「Tensor Core 让 FP32 变快了」这句话是错的：
**你得先付出转换的代价**，而且转换会引入精度损失。

**成本二：寄存器压力。**

`mma.sync` 一次要 4+2+4 = 10 个寄存器（不算地址与其它状态）。
加上 fragment 的 staging、循环变量、指针，寄存器用量很容易上 100+。
**一旦超过 255 就 spill**，性能断崖式下跌。

**成本三：形状与布局约束。**

硬件指令的形状是固定的（16×8×16、Hopper 上还有 m16n8k32 等）。
你的分块尺寸**必须与它对齐** —— 128×128 的块、8×8 的线程排列
（每线程 16×16 的输出）是常见的能整除的组合。

如果 M 或 N 不是 16 的倍数，**你需要边界处理**：
padding、或者用谓词（predicate）屏蔽无效 lanes。
**边界处理的写法会拖累内层循环**，所以边界那一段的代码通常单独写。

### 4.4 Hopper 与更新的架构

Hopper（sm_90）引入了 **WGMMA**（warpgroup MMA）：
**一个 warpgroup（4 个 warp = 128 线程）协作**执行一条 MMA，
而且它的**操作数可以直接从共享内存读**（不需要先 `ldmatrix` 到寄存器），
还支持**异步执行**（可以不等结果就发下一条）。

这让「Tensor Core 一直在算」变得容易得多：
数据搬运（`cp.async` / TMA）与计算天然重叠。

再往后（Blackwell，sm_100）有 `tcgen05` 一族指令，进一步把
「一个 warpgroup 协作」变成「一个 CTA 协作」。

**但这些都还没到「你必须会」的程度。**
面试与绝大多数岗位要求的是：知道 Tensor Core 是什么、
知道 WMMA 怎么用、知道它的约束、知道怎么判断一个算子该不该上它。

**知道往哪个方向走，比知道具体指令编码更重要。**

---

## 五、三张账与一个调优顺序

把上面所有东西压成可操作的形式。

### 5.1 访存账：算你的 kernel 读了多少字节

- **理论最小**：`Bytes_min = (M×K + K×N + M×N) × sizeof`
- **实际**：`Bytes_actual`，用 ncu 的 `dram__bytes_read.sum` 量
- **比值** = 冗余倍数。**这个比值应该接近 1**（矩阵乘是计算受限的）。

**如果冗余倍数远大于 1 → 先治访存，别碰别的。**

### 5.2 指令账：算你的 kernel 发了多少指令

- **理论最小**：每个 MAC 一条 FMA 指令，即 M×N×K 条（按 warp 计则 /32）
- **实际**：用 ncu 的 `smsp__inst_executed.sum` 量
- **比值**很大 → 指令发射是瓶颈 → 上 Tensor Core（指令数直接降几个数量级）

**Tensor Core 的收益，本质上就是把「指令账」的倍数从几千压到 1 附近。**

### 5.3 同步账：算你的 kernel 浪费在 `__syncthreads()` 上多少

- **实际**：ncu 的 `smsp__average_warps_issue_stalled_barrier_per_issue_active.ratio`
- **比值**高 → 搬算没重叠 → 上双缓冲 / `cp.async`

### 5.4 调优顺序

**这个顺序是本文最值钱的部分。** 按错的顺序做，收益会被后面的改动抵消。

```
第 0 步：确认这是计算受限还是访存受限
         ncu 看 sm__throughput vs dram__throughput
         注意「理论算术强度」和「实测画像」是两回事：
         矩阵乘在正常尺寸下的 AI 远高于拐点（§1.3），**理论上**是计算受限；
         但朴素写法因为 K 倍访存冗余与不合并访问，实测会看到 dram 打满、sm 空转 ——
         这时它是**实测访存受限**，得先治访存。
         先按实测画像定方向，别按理论 AI 定。

第 1 步：把访存合并做对
         全局访存合并（相邻线程读相邻地址）
         共享内存访问无 bank 冲突
         → 量：dram__bytes_read.sum、l1tex__t_sectors...

第 2 步：消除访存冗余（分块）
         复用 A/B 的片段，别让每个线程自己去全局内存捞
         → 量：访存冗余倍数（Bytes_actual / Bytes_min）

第 3 步：把搬与算重叠（双缓冲 / cp.async）
         别让所有线程一起等 __syncthreads()
         → 量：barrier stall ratio

第 4 步：减少指令数（向量化 float4 / half8）
         → 量：smsp__inst_executed.sum

第 5 步：换执行单元（Tensor Core）
         这一步的收益最大，但它也最挑数据形状与精度
         → 量：sm__pipe_tensor_op_hmma_cycles_active

第 6 步：再调 block 大小、寄存器用量、occupancy
         这一步的收益最小，但改动最便宜
```

**注意第 5 步的位置**：很多人一上来就想上 Tensor Core，
结果发现形状不对、精度转换开销吃掉了一半收益、
寄存器压力把 occupancy 压到 20%。
**先做第 1–4 步，第 5 步才划算。**

---

## 六、什么时候**不该**自己写矩阵乘

这是本文最实际的一段。

**在下列情况下，用 cuBLAS / cuBLASLt / CUTLASS 里的 kernel**：

1. **形状是常规的**（M/N/K 是 8/16 的倍数，尺寸不畸变）；
2. **不需要融合**（不需要把矩阵乘和上一个算子合成一个 kernel）；
3. **精度是标准精度**（不需要混合精度累加的特殊要求）；
4. **你不是在写框架**。

**cuBLAS 在常规形状上已经接近峰值**（具体比例随形状与架构变化）。
你自己写的 kernel 要超过它，需要同时做到：合并访存、零 bank 冲突、
搬算重叠、零 spill、用上 Tensor Core、形状对齐 —— 六个条件全满足。
这就是 CUTLASS 存在的原因：**它把这六件事都做满了，并且参数化了**。

**自己写矩阵乘真正划算的场景**：

1. **需要算子融合** —— 你要把矩阵乘和前面的激活函数、
   旁边的逐元素操作合成一个 kernel，省掉中间结果写回显存再读回。
   **这是推理侧最重要的优化手段**（也是 FlashAttention 的思路）。
2. **形状很特殊** —— 比如 M 很小（decode 阶段就是这种：
   batch × 1 个 query 对一整段 KV）。
   **M 小时的矩阵乘是访存受限的**，通用库往往针对大 M 优化。
3. **需要特殊的数据布局或稀疏结构**。

**判断标准一句话**：
**如果你的矩阵乘是一个独立的、形状常规的算子，就用库；
如果它是一堆算子中间的一段、或者形状特殊，就自己写。**

**面试里的答法**：
「我先判断形状与是否需要融合。常规形状我直接用 cuBLAS 并测量；
需要融合或者形状特殊，我才写 kernel —— 写的话我会按
**访存合并 → 分块 → 双缓冲 → 向量化 → Tensor Core** 的顺序来，
每一步都用 ncu 验证。」

**这个答法比「我会写 GEMM」强十倍**，因为它体现的是**判断力**。

---

## 七、自测

1. 矩阵乘的算术强度怎么算？M=N=K=4096、FP32 时是多少 FLOP/byte？
   它在 H100 上是计算受限还是访存受限？
2. 为什么拐点算术强度随精度变化？用 FP32 峰值去判一个 BF16
   Tensor Core 的 kernel 会错在哪？
3. 朴素矩阵乘的访存量比理论最小多几倍？多出来的部分被什么挡着？
   为什么在 L2 装不下时会真的打到显存？
4. `Long Scoreboard` 这个 warp stall reason 说明什么？
5. 共享内存分块的两大价值是什么？（提示：不止一个）
6. 什么是 bank 冲突？32 个 bank、每个 4 字节，
   怎么排线程到元素的映射才能既合并又无冲突？
7. 双缓冲为什么必须改同步结构？不改会怎样？
8. `float4` 访存有什么对齐要求？`cudaMalloc` 出来的内存加 offset 后还满足吗？
9. WMMA 的 fragment 有什么关键约束？
   **为什么「元素到 lane 的映射未指定」反而是好事**？
10. `mma.sync.m16n8k16` 一次算多少 MAC？
    一条指令比普通 FMA 少几个数量级的指令？
11. 上 Tensor Core 的三个隐藏成本是什么？
    为什么「Tensor Core 让 FP32 变快了」这句话是错的？
12. 调优顺序里为什么「上 Tensor Core」排在第 5 步而不是第 1 步？
13. 什么情况下自己写矩阵乘才划算？
    三个条件分别对应推理侧的什么场景？

---

## 八、边界与未核实项

- **本文没有在目标硬件上跑过基准**。文中的加速比、吞吐与时间
  **全部是按公式推导的上界或量级估计**，不是实测值。
  真实数字受形状、精度、架构、编译选项、时钟策略影响很大。
  请自己用 ncu 与 nsys 量。
- **H100 与 RTX 3060 的规格数字**取自 NVIDIA 官方产品页
  （FP32 67 / 12.7 TFLOPS、BF16 稠密 989 TFLOPS、
  FP8 1979 TFLOPS、HBM3 3.35 TB/s、GDDR6 360 GB/s），
  但**「峰值」是理论值**，实际可达比例随算子与形状变化。
- **`mma.sync` 的形状、寄存器数与 lane 映射**在官方文档里有精确表格，
  本文只写了 Ampere 一代的 `m16n8k16`；
  Hopper 的 `wgmma` 与 Blackwell 的 `tcgen05` 的形状与约束不同，
  本文没有展开。
- **WMMA 的 fragment 映射「未指定」**是 API 的规定；
  但具体某一代硬件的实际布局**可能**被社区逆向出来并被广泛依赖 ——
  **不要依赖这种逆向结果**，那不是 API 保证。
- **本文没有覆盖**：CUTLASS 的模板参数体系与 tile 调度、
  cuBLASLt 的算法选择（heuristics）与融合入口、
  Triton 与 CuTe DSL 的编程模型、稀疏矩阵乘、
  以及 Transformer 里 attention 的矩阵乘与普通 GEMM 的差异
  （后者要处理 mask、变长、在线 softmax —— 见
  [FlashAttention 与 PagedAttention 深入](../../L5-inference-serving/flashattention-and-pagedattention/index.md)）。
- **「什么时候不该自己写」这一段是经验判断**，
  不是硬性规则 —— 形状畸变、库不覆盖的布局、特殊融合需求
  都会改变结论。

---

## 参考资料

本文涉及的 API、指令、指标与规格，取自以下官方来源（核对时间：2026-12-06）：

| 事实 | 出处 |
| --- | --- |
| WMMA API（`nvcuda::wmma`）：`fragment` / `load_matrix_sync` / `mma_sync` / `store_matrix_sync` / `fill_fragment`，16×16×16 的操作数形状，warp 集体语义 | [CUDA C++ Programming Guide — §5.4.11 WMMA](https://docs.nvidia.com/cuda/cuda-programming-guide/index.html) |
| Tensor Core 支持的数据类型（FP16 / BF16 / TF32 / FP8 / INT8 / INT4）与各架构的差异 | [CUDA C++ Programming Guide — §3.2.2 Tensor Core](https://docs.nvidia.com/cuda/cuda-programming-guide/index.html) |
| `mma.sync.aligned.m16n8k16` 的操作数形状、寄存器数、lane 到元素的映射 | [CUDA C++ Programming Guide — §9.7.14 矩阵乘加指令](https://docs.nvidia.com/cuda/cuda-programming-guide/index.html) |
| PTX ISA：`mma` / `wgmma` / `ldmatrix` / `stmatrix` 指令族；`mma.sync` 的 lane 映射表 | [PTX ISA 文档 — 矩阵乘加](https://docs.nvidia.com/cuda/parallel-thread-execution/index.html) |
| 共享内存 32 个 bank、每个 bank 4 字节；bank 冲突的判定与消除 | [CUDA C++ Programming Guide — §4.2 共享内存](https://docs.nvidia.com/cuda/cuda-programming-guide/index.html) |
| 向量类型（`float4` 等）的 16 字节对齐要求 | [CUDA C++ Programming Guide — §4.2.2 向量类型内存访问](https://docs.nvidia.com/cuda/cuda-programming-guide/index.html) |
| 异步拷贝 `cp.async` / `__pipeline_memcpy_async`；多级流水 | [CUDA C++ Programming Guide — §7.4 异步拷贝](https://docs.nvidia.com/cuda/cuda-programming-guide/index.html) |
| `__syncthreads()` 的 warp 内行为与 barrier 停顿的度量 | [CUDA C++ Programming Guide — §7.5 同步原语](https://docs.nvidia.com/cuda/cuda-programming-guide/index.html) |
| ncu 指标：`smsp__inst_executed.sum`、`dram__bytes_read.sum`、`l1tex__t_sectors_pipe_lsu_mem_global_op_ld`、`smsp__average_warps_issue_stalled_barrier_per_issue_active.ratio`、`smsp__average_warps_issue_stalled_long_scoreboard_per_issue_active.ratio`、`sm__pipe_tensor_op_hmma_cycles_active` | [Nsight Compute Metrics Reference](https://docs.nvidia.com/nsight-compute/ProfilingGuide/) |
| Roofline 模型与拐点算术强度 | [NVIDIA Nsight Compute — Roofline Model](https://docs.nvidia.com/nsight-compute/) |
| cuBLAS / cuBLASLt 的矩阵乘与算法选择；CUTLASS 的模板化 GEMM 与 tile 调度 | [cuBLAS 文档](https://docs.nvidia.com/cuda/cublas/)、[CUTLASS 仓库](https://github.com/NVIDIA/cutlass) |
| Triton 的编程模型与 matmul 教程（更高层的替代路径） | [Triton 文档](https://triton-lang.org/main/index.html) |
| H100 SXM5 的 FP32 / BF16 / FP8 稠密算力、显存带宽、L2 容量 | [NVIDIA H100 产品页规格表](https://www.nvidia.com/en-us/data-center/h100/) |
| RTX 3060 12GB 的 FP32 算力、显存带宽、SM 数量 | [NVIDIA GeForce RTX 3060 系列官方页](https://www.nvidia.com/en-us/geforce/graphics-cards/30-series/rtx-3060/) |
| 上一篇的 ncu 诊断流程与六种病因 | [性能分析与算子调优：先说清慢在哪，再动手](../perf-analysis-and-kernel-tuning/index.md) |
| attention 的矩阵乘与普通 GEMM 的差异（变长、mask、在线 softmax） | [FlashAttention 与 PagedAttention 深入](../../L5-inference-serving/flashattention-and-pagedattention/index.md) |
