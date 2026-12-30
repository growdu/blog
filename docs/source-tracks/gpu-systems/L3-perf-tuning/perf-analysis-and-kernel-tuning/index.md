---
description: "用 Nsight Compute 说清一个 kernel 慢在哪：访存受限还是计算受限、占用率多少、瓶颈在哪个流水线；然后按结论改 —— 合并访存、向量化访存、寄存器压力与展开、共享内存分块、Tensor Core。"
---

# 性能分析与算子调优：先说清慢在哪，再动手

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。这篇是「算力与系统」合集 L3 系列的起步文：讲清性能分析的两步（nsys 看时间线、ncu 看单个 kernel 内部），Roofline 判据（访存受限 vs 计算受限）、占用率与它的真实含义、ncu 的四类必看指标（SM 吞吐、显存吞吐、DRAM 吞吐、warp 停顿原因），然后给六个可执行的改法 —— 合并访存、向量化访存、寄存器压力与 spill、分块与共享内存、算子融合、Tensor Core —— 每个都说明「什么时候该用、怎么验证、什么时候不值得」。工具选项与指标名取自 NVIDIA 官方文档；**本文没有在目标硬件上跑过 profile**，示例数字只作示意量级，不作基准结论。核对时间 2026-12-06。 | 2026-12-06 |

> **怎么找到最耗时的算子？** 第二节选分析工具，第五节对照症状，第七节按步骤复测。
>
> 延伸阅读　[分块为什么能加速矩阵乘？](../matmul-optimization-tiles-and-tensor-cores/index.md) · [什么时候值得手写算子？](../dsl-and-library-kernels/index.md)

上一篇你能写出一个正确、不慢得离谱的 kernel。这篇解决下一个问题：
**当它确实慢的时候，你凭什么知道它慢在哪？**

新手最常见的调优方式是「猜」：改改 block 大小、改改循环顺序、试试 `#pragma unroll`，
然后看运气。这套方法有时管用，但它**不可复现**、**无法积累**。

**正确的顺序是：先量，后改。** 这篇讲的就是「量」这件事的具体做法，
以及量出来之后常见的六种病因和各自的药方。

---

## 一、为什么不能靠猜

先说清楚代价。这不是洁癖 —— 是**投入产出**问题。

一个 kernel 的性能由几十个因素共同决定：访存是否合并、寄存器够不够、
共享内存够不够、占用率高不高、指令序列好不好、是不是访存受限、
L2 命中率多少、时钟有没有降下来……

**猜中一个因素的收益，可能被另一个因素抵消。** 比如：
你把 block size 从 256 调到 512，占用率上去了，但寄存器不够开始 spill，
净效果是**变慢了**。没有 profile 的话，你根本不知道刚才那次「优化」是负收益。

三条规矩：

1. **改动一次，量一次**。一次改多个东西，量出来是变好还是变坏都说不清是哪个起作用。
2. **每次都留基线**。基线是那个「优化前的数字」，没有基线，「变快了」没有意义。
3. **量的是 kernel，不是整个程序**。整个程序的耗时有传输和初始化在里面。

---

## 二、两把尺子：nsys 与 ncu 的分工

```mermaid
flowchart TD
    Q{"nsys 时间线上 GPU 持续忙碌吗"} -->|是| A["定位耗时最长的核函数"]
    Q -->|否| B["找到空档前的事件"]
    A --> C["用 ncu 检查访存与计算"]
    B --> D["检查主机提交、拷贝和同步"]
    style Q fill:#164465,color:#fff,stroke:#164465
    style C fill:#d4f5ee,color:#10463e,stroke:#349889
    style D fill:#e0edff,color:#16365d,stroke:#608ac4
```

上一阶段提过，这里说得更细。

| 工具 | 回答的问题 | 典型用法 |
| --- | --- | --- |
| **nsys**（Nsight Systems） | **时间花在哪** | 看时间线：kernel 之间有没有空隙、传输占多少、CPU 是不是瓶颈 |
| **ncu**（Nsight Compute） | **这个 kernel 内部怎么了** | 看单个 kernel 的指标：瓶颈、占用率、指令分布 |

**用 nsys 定范围，用 ncu 挖细节。** 顺序反了会很痛苦：
拿 ncu 去查一个只占 2% 耗时的 kernel，改半天也没用。

### 2.1 nsys：先看时间线

```bash
nsys profile -o prof --force-overwrite true ./my_app
nsys stats prof.nsys-rep
```

**看三样东西**：

| 看什么 | 怎么判断 | 说明了什么 |
| --- | --- | --- |
| 每个 kernel 的耗时排序 | 哪个最贵 | 优化对象选它 |
| kernel 之间的空隙 | 有没有明显空白 | 有空隙 → 瓶颈在 CPU 侧或传输，不在 kernel |
| `cudaMemcpy` / `cudaMalloc` 的耗时 | 占比多少 | 传输是不是主要开销 |

**最常见的发现**（也是最值得记住的一条）：

> 「kernel 一共跑了 200 微秒，整个程序花了 50 毫秒。」

这种情况下**优化 kernel 是浪费时间**。要动的是：批量传输、复用显存、
避免重复分配、减少 API 调用。

**一个具体例子**：每个推理请求都单独 `cudaMalloc` 一块 KV cache，
然后立刻释放。`cudaMalloc` 要同步全局、可能触发同步 —— **一个请求里调十几次，
延迟就上去了**。这是推理服务里非常常见的性能坑。

### 2.2 ncu：看一个 kernel 内部

```bash
# 全指标跑一遍（慢，只在调试时用）
ncu --set full -o kprof --force-overwrite ./my_app

# 只看几个关键指标（快，迭代时用）
ncu --metrics sm__throughput.avg.pct_of_peak_sustained_elapsed,dram__throughput.avg.pct_of_peak_sustained_elapsed,sm__warps_active.avg.pct_of_peak_sustained_active ./my_app

# 只看某一个 kernel（按名字过滤）
ncu --kernel-name regex:my_kernel --launch-count 1 ./my_app

# 只看第 10 次启动的那个 kernel（跳过前面的预热）
ncu --launch-skip 10 --launch-count 1 ./my_app
```

**`--launch-skip` 很重要**：真实程序里前几次启动通常是预热
（分配、编译、cache 填充），**不代表稳态性能**。

> **ncu 会重放 kernel**（replay）来收集不同指标，
> 所以 ncu 报出来的 Duration **不是**真实运行时间。
> **最终的性能数字以 nsys 为准**，ncu 只用来回答「为什么慢」。

---

## 三、Roofline：访存受限还是计算受限

这是**最重要的一次判断**，它决定了后面所有优化的方向。

### 3.1 算术强度

**算术强度** = 每次访存做了多少次浮点运算（FLOP/byte）。

```text
算术强度 = FLOP 数 / 从显存搬来的字节数
```

举几个例子：

| 操作 | FLOP | 搬的字节 | 算术强度 |
| --- | --- | --- | --- |
| `c[i] = a[i] + b[i]` | 1 | 12（读 a、b，写 c） | 0.08 |
| 矩阵向量乘 `y = W·x`（W 是 4096×4096） | 2·4096² = 33.5M | 67 MB | 0.5 |
| 矩阵乘 `C = A·B`（4096³ fp32） | 2·4096³ = 137 G | 3 × 67 MB | 683 |

**读法**：算术强度差了好几个数量级。

### 3.2 Roofline 判据

把两个数放一起看：

- **算力上限**：这台卡能达到的最高 FLOPS（RTX 3060 约 12.7 TFLOPS FP32；
  H100 的 BF16 Tensor 稠密 989 TFLOPS）；
- **带宽上限**：这张卡能达到的最高字节/秒（RTX 3060 360 GB/s；H100 3.35 TB/s）。

**Roofline 图**把「算力上限」画成横轴、「带宽上限」画成纵轴，
每个 kernel 按算术强度落在图上：

- 点在**斜线以下** → **访存受限**（memory-bound）
- 点在**斜线上方、平台以下** → **计算受限**（compute-bound）

**实用简化**：算术强度 < 几十 → 几乎肯定访存受限。

### 3.3 判据的两个来源

一是**算术**（上面那张表），二是**ncu 的两个指标**：

| 指标 | 含义 | 读法 |
| --- | --- | --- |
| `sm__throughput.avg.pct_of_peak_sustained_elapsed` | SM 流水线利用率 | 接近 100% → 计算单元忙 |
| `dram__throughput.avg.pct_of_peak_sustained_elapsed` | 显存带宽利用率 | 接近 100% → 显存忙 |

**判断表**：

| SM 吞吐 | DRAM 吞吐 | 结论 | 优化方向 |
| --- | --- | --- | --- |
| 低 | 高 | **访存受限** | 少搬字节：融合、复用、量化、更好的访存模式 |
| 高 | 低 | **计算受限** | 提高算力利用率：Tensor Core、减少分支、更好的指令序列 |
| 低 | 低 | **都不是瓶颈** | 看占用率、指令混合、依赖链 —— kernel 本身没什么活可干 |
| 高 | 高 | 罕见 | 已经接近机器极限了 |

> **注意第三行**：「两个都低」是最常见的情况，也是新手最容易误判的。
> 它通常意味着 **occupancy 不足** 或 **指令之间有依赖链**，
> 见第四、第五节。

### 3.4 为什么大模型推理几乎总是访存受限

这一条值得单独说，因为它是大模型这条线最核心的物理事实。

**Prefill 阶段**（处理输入 prompt）：一次算很多 token，矩阵乘的规模大，
算术强度高 → **计算受限**。

**Decode 阶段**（一个一个生成 token）：每生成一个 token，
要把**整个模型的权重从显存读一遍**，只做一次矩阵向量乘法。

举例：一个 7B 模型，权重 fp16 是 14 GB。每生成一个 token：

- 搬运量：14 GB
- 计算量：约 2 × 7×10⁹ = 14 GFLOP
- 算术强度：14 GFLOP / 14 GB = **1 FLOP/byte**

**算术强度只有 1** —— 极度访存受限。H100 的 BF16 算力是 989 TFLOPS，
带宽是 3.35 TB/s，拐点算术强度约 295。**1 远低于 295**。

**结论**：decode 阶段的速度**几乎完全由显存带宽决定**。

**于是所有的推理优化都指向同一个方向 —— 少搬字节**：

- **量化**：权重从 fp16 压到 int8 → 搬的字节减半 → 速度接近翻倍
- **KV cache 压缩**：同上
- **批处理**：把多个请求的权重读取**共享**一次 → 带宽利用率提升
- **算子融合**：少读一次中间结果

**这就是「量化是推理优化第一优先级」这个结论的物理来源**，
不是经验之谈。

---

## 四、占用率：被误解得最厉害的指标

### 4.1 定义

**占用率（occupancy）** = 实际驻留在 SM 上的 warp 数 / 硬件允许的上限。

上限由三样东西决定：

1. **每 SM 最多驻留多少线程**（架构相关，sm_86 是 1,536 线程 = 48 warp）；
2. **每线程用多少寄存器**（寄存器文件总量 ÷ 每线程寄存器数）；
3. **每 block 用多少共享内存**（共享内存总量 ÷ 每 block 用量）。

**任何一个超了，占用率就降。**

### 4.2 两个常见误解

**误解一：「占用率越高越好」**。

**不对。** 占用率只是「有多少 warp 在等着」，不是「效率有多高」。
一个寄存器用得极省的 kernel 占用率 100%，但它可能一条指令都没算 ——
**100% 的 warp 全在等内存**。

**误解二：「占用率低就一定要调高」**。

**也不一定。** 很多 kernel（尤其是寄存器需求高的、需要大量计算的）
**靠提高 ILP（指令级并行）而不是 TLP（线程级并行）来掩盖延迟** ——
一个线程手里的多条独立指令，本来就能填满流水线。

**判断方法**：看 ncu 的 **warp 停顿原因分布**。

### 4.3 warp 停顿原因：真正的诊断工具

ncu 会给出 warp「停在哪里」的分布，这是最有价值的诊断信息之一。

| 停顿原因 | 含义 | 通常怎么办 |
| --- | --- | --- |
| `Stall Long Scoreboard` | **等全局内存** | 典型的访存受限 → 合并访存、复用、缓存 |
| `Stall Wait` | 等固定延迟的指令（乘法、除法） | 指令级并行不足 → 展开、换更快的指令 |
| `Stall Barrier` | **等 `__syncthreads()`** | block 内负载不均 → 减少同步、让各 warp 工作量均衡 |
| `Stall MIO Throttle` | 共享内存/指令队列拥塞 | 共享内存 bank 冲突、指令发射太密 |
| `Stall Not Selected` | **有活干但没排上** | **这是好事** —— 说明并行度足够，调度器是瓶颈以外的因素 |
| `Stall Selected` | 正在执行 | 正常 |

**读法**：

- **`Long Scoreboard` 占比高** → 访存是瓶颈（和 Roofline 的结论一致，互相印证）。
- **`Barrier` 占比高** → 你的 `__syncthreads()` 太多了，或者 block 内各 warp
  工作量不均（有的 warp 早干完在等）。
- **`Not Selected` 占比高** → warp 很多但都在排队 —— 通常没问题。

### 4.4 怎么提高占用率

**三条路，按性价比排序**：

1. **减少每线程的寄存器用量** —— 加 `__launch_bounds__`：

   ```c
   __global__ __launch_bounds__(256, 4) void my_kernel(...) { ... }
   ```

   第二个参数是「每个 SM 至少要驻留几个 block」。
   编译器会据此限制寄存器用量（可能引入 spill —— 要看 `-Xptxas -v` 的输出）。

2. **减少共享内存用量** —— 见第六节。

3. **调整 block size** —— 在 128 / 256 / 512 之间试，看哪个占用率与效率的组合最好。

> **编译器已经做过的优化，别重复做**：它会自动做指令调度、寄存器分配、
> 一定程度的展开。**你手写的 `#pragma unroll` 常常比编译器更差** ——
> 过度展开会增加寄存器压力，反而降低占用率。

### 4.5 看寄存器用量

```bash
nvcc -O3 -arch=sm_86 -Xptxas -v -o app src/app.cu
```

输出里每个 kernel 会有一行：

```
ptxas info: Used 48 registers, 1024 bytes smem, 380 bytes cmem[0]
```

**如果看到 `spill stores` / `spill loads` 不是 0**，说明寄存器不够，
数据被**溢出到本地内存**（local memory，实际在显存里）—— **这是灾难性的**：
一次本该在寄存器里的访问变成了一次显存往返。

**出现 spill 时怎么办**：先试着减少寄存器用量（限制数组大小、
不要把大数组声明在寄存器里、减小 block size）。
实在不行就 `__launch_bounds__`。

---

## 五、六种常见病因与药方

### 5.1 病因一：访存不合并

**症状**：DRAM 吞吐不高，但 SM 吞吐也不高；`Long Scoreboard` 占比高。

**病因**：同一个 warp 里 32 个线程访问的地址不连续。

**药方**：调整索引映射，让**相邻线程访问相邻地址**。

```c
// 不好：相邻线程相隔 32 个 float
int i = threadIdx.x * 32 + blockIdx.x;

// 好：相邻线程相邻
int i = blockIdx.x * blockDim.x + threadIdx.x;
```

**注意**：有些算法天然需要「跨步访问」（比如转置、隔行扫描）。
这时候要在**布局**上想办法（分块 + 转置），而不是硬改索引。

[合并访存实验](/labs/gpu-systems/#sectors)把 32 个 float 的起点平移一个元素。读的还是 128 B，多出来的那个 32 B 扇区是哪个线程碰到的？

### 5.2 病因二：没向量化访存

**症状**：访存受限，但地址其实是连续的。

**病因**：每次只读 4 字节（一个 float），而硬件一次能搬 16 字节。

**药方**：用 `float4` / `int4` 一次搬 16 字节。

```c
// 一次搬 16 字节（4 个 float）
const float4* in4 = reinterpret_cast<const float4*>(in);
float4 v = in4[tid];
// ... 用 v.x / v.y / v.z / v.w
```

**前提**：**地址必须 16 字节对齐**。
`cudaMalloc` 返回的地址天然对齐，但你要是自己加偏移（`ptr + i`）就不一定。

**收益**：访存指令数减少 4 倍，**带宽利用率明显提升**。
前提是 kernel 本身访存受限 —— 如果本来就是计算受限，这个改动没意义。

### 5.3 病因三：寄存器 spill

**症状**：`nvcc -Xptxas -v` 显示 `spill stores` / `spill loads` 非 0；
或 `stall wait` 占比高。

**病因**：每线程寄存器需求超过上限。

**药方**：

- 检查有没有**大数组被声明在局部变量**（会自动进寄存器数组，
  超过阈值就进本地内存）；
- 减小 block size（每线程寄存器需求不变，但每 block 的总量降了）；
- 用 `__launch_bounds__` 给编译器明确的驻留目标；
- **把中间结果放共享内存**，而不是寄存器。

### 5.4 病因四：共享内存 bank 冲突

**症状**：`Stall MIO Throttle` 占比高。

**病因**：共享内存被分成 **32 个 bank**，每个 bank 宽 4 字节。
一个 warp 里 32 个线程如果访问**不同地址但同一个 bank**，就要分多轮访问。

**经典例子**：

```c
__shared__ float tile[32][32];

// 冲突：同一列的 32 个线程，地址相差 32 个 float = 128 字节
//        128 % 128 = 0 → 全落在同一个 bank
float v = tile[threadIdx.x][0];

// 不冲突：加 padding，每行占 33 个 float
__shared__ float tile_p[32][33];
float w = tile_p[threadIdx.x][0];
```

**判断规则**：`共享内存地址 / 4 % 32` 就是 bank 号。
**同一 warp 内 32 个线程的 bank 号应该尽量分散**。

### 5.5 病因五：算子没融合

**症状**：访存受限，且 nsys 显示有很多个小 kernel。

**病因**：中间结果写回显存，再读出来。

**药方**：**把多个算子融进一个 kernel**，中间结果留在寄存器或共享内存里。

**最经典的例子是 FlashAttention**：朴素的 attention 要把
`Q·Kᵀ` 的完整矩阵（seq_len × seq_len）写进显存，再 softmax，再乘 V ——
显存占用 O(n²)，访存量 O(n²)。

FlashAttention 分块计算，
**softmax 的归约统计量在线维护**，中间矩阵**从不落显存** ——
访存量降到 O(n)，显存占用降到 O(n)。

> **注意适用边界**：融合要求相邻算子之间**数据依赖紧密**
> （上一个的输出就是下一个的输入，且能放在同一个 block 的共享内存里）。
> 如果中间结果很大（超过共享内存容量），融合就不成立。

### 5.6 病因六：没用上 Tensor Core

**症状**：计算受限，且 SM 吞吐高但**远低于这张卡的峰值**。

**病因**：kernel 用的是普通 FP32 指令，而卡上有专门的 Tensor Core
（BF16/FP16/INT8 的矩阵乘累加单元），吞吐是普通单元的数倍到十几倍。

**药方**：

- 用 WMMA / `mma` 指令，或者直接用**带 Tensor Core 的库**：
  cuBLAS（fp16/bf16）、cuDNN、CUTLASS；
- 数据布局要匹配（通常需要 **TN 布局**）；
- 精度要匹配：Tensor Core 原生支持 FP16/BF16/TF32/FP8/INT8/INT4。

**这条是最容易出成果的一条** —— 因为它不优化访存，直接把算力上限抬一个数量级。

**但要注意**：用 Tensor Core 意味着降精度（FP32 → BF16/FP16），
**结果会变**。这在训练里通常可接受（配合 loss scaling 或 BF16 原生训练），
在某些推理场景需要评估精度损失。**先看精度要求，再看性能。**

---

## 六、分块：访存受限问题的通用解法

上面几个药方里，「分块（tiling）」反复出现，值得单独讲。

### 6.1 原理

**问题**：一个矩阵太大放不进共享内存。

**解法**：把它切成小块，每块放得进共享内存，一块一块算。

```
A = [A11 A12]     B = [B11 B21]
    [A21 A22]        [B12 B22]

C11 = A11·B11      C12 = A11·B12
C21 = A21·B11      C22 = A21·B22
```

**收益是双重的**：

1. **复用**：A11 被用了两次，B11 被用了两次 ——
   读一次全局内存，用多次；
2. **并行**：四个块可以同时算。

**这就是所有高性能 GEMM 的基本结构** —— cuBLAS、CUTLASS、Triton 的
matmul tutorial，讲的都是这件事。

### 6.2 分块大小怎么定

**受两个上限约束**：

```
tile 大小 ≤ 共享内存容量
tile 大小 × 每线程工作量 ≤ 寄存器容量
```

**太小**：复用不够，访存仍然多。
**太大**：放不下，或者寄存器不够开始 spill。

**调参方法**：在几个 2 的幂（32、64、128、256）之间试，
每次用 ncu 看 `dram__throughput` 与 `sm__throughput` 怎么变。

### 6.3 别自己从头写

**除非你在学，否则不要手写 GEMM。**

- 要 fp16/bf16 的矩阵乘 → **cuBLAS / cuBLASLt**；
- 要卷积 → **cuDNN**；
- 要极致性能、要控制融合 → **CUTLASS**（模板化的，代价是学习曲线陡）；
- 要可读、要快速原型 → **Triton**（比 CUDA kernel 好写，性能接近手写）。

**手写 GEMM 的价值在于理解，不在于上线。**

---

## 七、一个可执行的调优流程

把上面串成流程：

```text
1. nsys 看时间线
   └─ kernel 占多少？空隙多不多？
      ├─ kernel 只占小头 → 先去优化传输/分配/API 调用
      └─ kernel 是大头 → 挑出最贵的那个，进入 2

2. ncu 看那个 kernel
   ├─ dram 吞吐高、sm 吞吐低 → 访存受限 → 3.1–3.3
   ├─ sm 吞吐高、dram 吞吐低 → 计算受限 → 3.4（Tensor Core）
   ├─ 两个都低 → 看占用率与停顿原因 → 4.3、5.3
   └─ 有 spill → 5.3

3. 改一处，量一次
   └─ 每次只动一个因素
```

**每一步都要有基线数字。** 「快了」不是一个可交付的结果，
「从 120 µs 降到 85 µs」才是。

---

## 八、自测

1. 一个 kernel 的 DRAM 吞吐 92%、SM 吞吐 18%，它在瓶颈上吗？下一步该做什么？
2. 大模型 decode 阶段的算术强度大约是多少？为什么量化能把速度提上去？
3. 占用率 100% 的 kernel 一定快吗？为什么？
4. ncu 报告 `Stall Barrier` 占比很高，说明什么？该怎么改？
5. `nvcc -Xptxas -v` 报告 `spill stores: 64`，这是什么？有什么后果？
6. 一个 `float4` 向量化访存的改动，在**计算受限**的 kernel 上会有收益吗？
7. 为什么 FlashAttention 既是「融合」又是「分块」的例子？

---

## 九、边界与未核实项

- **本文没有在目标硬件上跑过 profile**。文中的指标名是真的
  （取自 NVIDIA 官方文档），但**示例的百分比数字是示意性的**，
  不是任何真实 kernel 的实测值。请自己用 ncu 量。
- **指标名随 Nsight Compute 版本变化**。本文列的是当前通用的几个；
  完整清单见 ncu 的 `--list-sets` 与官方文档。
- **`dram__throughput` 测的是显存带宽**，但 kernel 走 L2 命中的访存
  不计入 DRAM —— 所以**访存受限的 kernel 也可能 DRAM 吞吐不高**
  （数据全在 L2 里）。这时要看 `lts__t_sector_hit_rate.pct`（L2 命中率）。
- **Roofline 的拐点算术强度**依赖「峰值算力」用的是哪一档精度。
  用 FP32 算的拐点，和用 BF16 Tensor Core 算的拐点差 15 倍 ——
  **判据必须和 kernel 实际用的精度对齐**。
- **本文没有讲**：Triton 与 CuTe DSL 的编程模型、
  定制 kernel 与主流框架的取舍、multi-stream 与 CUDA Graph 的性能影响、
  以及具体的 ncu 报告解读。这些属于深挖篇范围。
- **具体的最优参数与硬件强相关**。本文给的所有「128 / 256 / 512」
  都是起点，不是结论。

---

## 参考资料

本文涉及的工具、指标与接口，取自以下官方来源（核对时间：2026-12-06）：

| 事实 | 出处 |
| --- | --- |
| nsys 的 `profile` / `stats` 子命令；时间线分析与 kernel 耗时、API 调用耗时的归因 | [NVIDIA Nsight Systems 文档](https://docs.nvidia.com/nsight-systems/) |
| ncu 的 `--set full` / `--metrics` / `--kernel-name` / `--launch-skip` / `--launch-count` 选项；replay 机制；kernel 级的 Duration、Compute (SM) Throughput、Memory Throughput、Achieved Occupancy、Warp Stall Reasons 等 section 与指标 | [NVIDIA Nsight Compute 文档](https://docs.nvidia.com/nsight-compute/) |
| `sm__throughput.avg.pct_of_peak_sustained_elapsed` 与 `dram__throughput.avg.pct_of_peak_sustained_elapsed` 的定义 | [Nsight Compute Metrics Reference](https://docs.nvidia.com/nsight-compute/ProfilingGuide/) |
| Roofline 模型与拐点算术强度（performance ceiling = bandwidth ceiling × arithmetic intensity） | [NVIDIA Nsight Compute — Roofline Model](https://docs.nvidia.com/nsight-compute/) |
| `__launch_bounds__` 的语义与对寄存器分配的影响 | [CUDA C++ Programming Guide — §7.5.4 启动边界](https://docs.nvidia.com/cuda/cuda-programming-guide/index.html) |
| `nvcc` 的 `-Xptxas -v` 选项（打印每 kernel 的寄存器用量、共享内存用量、spill 情况） | [nvcc 编译选项文档 — `-Xptxas`](https://docs.nvidia.com/cuda/cuda-compiler-driver-nvcc/index.html) |
| 共享内存 32 个 bank、每个 bank 4 字节；bank 冲突的成因与 padding 消除法 | [CUDA C++ Programming Guide — §4.2 共享内存](https://docs.nvidia.com/cuda/cuda-programming-guide/index.html) |
| `float4` 等向量类型的 16 字节对齐要求；`cudaMalloc` 返回对齐内存 | [CUDA C++ Programming Guide — §4.2.2 向量类型内存访问](https://docs.nvidia.com/cuda/cuda-programming-guide/index.html) |
| Tensor Core 支持的数据类型（FP16/BF16/TF32/FP8/INT8/INT4）与 WMMA API | [CUDA C++ Programming Guide — §3.2.2 Tensor Core](https://docs.nvidia.com/cuda/cuda-programming-guide/index.html) |
| cuBLAS / cuBLASLt 的矩阵乘与算法选择；cuDNN 的卷积库；CUTLASS 的模板化 kernel | [cuBLAS 文档](https://docs.nvidia.com/cuda/cublas/)、[cuDNN 文档](https://docs.nvidia.com/deeplearning/cudnn/)、[CUTLASS 仓库](https://github.com/NVIDIA/cutlass) |
| Triton 的编程模型与 matmul 教程 | [Triton 文档](https://triton-lang.org/main/index.html) |
| FlashAttention 的分块与在线 softmax，避免物化 n×n 注意力矩阵 | [FlashAttention 论文（arXiv:2205.14135）](https://arxiv.org/abs/2205.14135)、[FlashAttention-2（arXiv:2307.08691）](https://arxiv.org/abs/2307.08691) |
| 上一篇写的向量加与两级归约 kernel | [写你的第一个 CUDA kernel](../../L2-cuda-kernel/first-cuda-kernel/index.md) |
| H100 的 BF16 Tensor Core 稠密算力（989 TFLOPS）与显存带宽（3.35 TB/s）；RTX 3060 12GB 的 FP32 算力与显存带宽 | [NVIDIA H100 产品页规格表](https://www.nvidia.com/en-us/data-center/h100/)、[NVIDIA GeForce RTX 3060 系列官方页](https://www.nvidia.com/en-us/geforce/graphics-cards/30-series/rtx-3060/) |
