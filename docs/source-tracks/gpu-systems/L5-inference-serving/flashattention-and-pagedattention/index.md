---
description: "Attention 的两场革命：FlashAttention 怎么用分块与在线 softmax 把 N² 的显存账变成 O(N)，PagedAttention 怎么用块表与写时复制把 KV cache 的碎片与浪费压到几个百分点。"
gpu_lab: true
---

# FlashAttention 与 PagedAttention 深入：把显存账算平的两把刀

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。这篇是「算力与系统」合集 L5 系列的深挖文：① 先把标准 attention 的**显存账**算清楚 —— 为什么它需要 O(N²) 的中间结果；② **FlashAttention** 怎么用分块 + 在线 softmax 把它变成 O(N)，三代（FA1 tiling → FA2 更好的 warp 分工 → FA3 的 warp 专用化与 ping-pong 调度）各自解决了什么；③ **PagedAttention** 怎么解决 KV cache 的**碎片与浪费**，块表、引用计数、写时复制、前缀缓存是怎么串起来的；④ 两者的边界 —— 什么场景 FlashAttention 不够用、什么场景 PagedAttention 不够用。事实与数字取自原论文与 vLLM / NVIDIA 官方文档；**本文没有在目标硬件上跑过基准**，所有吞吐与百分比是**论文报告值或按公式推导**，不是本文实测。核对时间 2026-12-06。 | 2026-12-06 |

> **两种 Attention 分别省了什么？** 先看第六节的分工。关心计算读第二节，关心缓存分配读第五节。
>
> 延伸阅读　[首字慢还是逐字慢？](../inference-optimization-and-scheduling/index.md) · [分块为什么能加速矩阵乘？](../../L3-perf-tuning/matmul-optimization-tiles-and-tensor-cores/index.md)

上一篇讲了推理的**指标口径**（TTFT / TPOT / ITL / Goodput）与**优化手段清单**。
这一篇挑其中两个最硬核的、也是面试里最常被追问的两个做深：

- **FlashAttention** —— 解决「attention 本身要 O(N²) 显存」的问题；
- **PagedAttention** —— 解决「KV cache 有碎片、有浪费、没法共享」的问题。

这两件事经常被混为一谈，但它们**解决的是完全不同的账**：

| | FlashAttention 解决 | PagedAttention 解决 |
| --- | --- | --- |
| 账在哪 | **计算过程中的中间结果** | **KV cache 的存储管理** |
| 省什么 | 不 materialize N×N 的注意力矩阵 | 消除碎片、让前缀可共享 |
| 省多少 | 显存从 O(N²) 降到 O(N) | 浪费从几十百分点降到几个百分点 |
| 谁在用 | FlashAttention / FlashInfer / vLLM 的 attention backend | vLLM / SGLang 的 KV cache 管理器 |

**一个是算子，一个是内存管理器。**
搞清楚这个区分，后面所有优化手段的位置你就都知道了。

---

## 一、先把账算清楚

### 1.1 标准 attention 的显存账

给定 query 序列长度 N、head 数 H、head 维度 d、dtype 大小 s 字节。

**一次前向里，attention 需要保存/产生的东西**：

1. **Q、K、V 投影的输出**：3 × N × H × d × s 字节 —— 这部分是**必须**的（K/V 还要进 KV cache）。
2. **注意力矩阵** S = QKᵀ：每个 head 一个 N×N 矩阵，
   共 H × N² × s 字节。
3. **softmax 的输出 P**：同样是 H × N² × s。
4. **注意力输出 O = PV**：N × H × d × s —— 必须。

**第 2、3 项就是「N² 的显存账」**。

拿一个具体的：**Llama-3-8B**（32 层、32 个 query head、8 个 KV head、
head_dim 128、FP16）：

```
N = 4096（一段 4096 token 的上下文）
H_q = 32,  H_kv = 8,  d = 128,  s = 2

单层注意力矩阵：32 heads × 4096² × 2 B = 1.07 GB
softmax 输出：  同上                        = 1.07 GB
单层合计：                                 = 2.15 GB
32 层合计（假设都要留着）：                = 68.7 GB
```

**68.7 GB。** 一张 H100 是 80 GB —— **光中间结果就能吃满一整张卡**，
模型权重和 KV cache 根本放不下。

而 N 翻倍到 8192，这笔账变成 **275 GB**，**再翻倍就爆炸**。

**这就是长上下文的第一道墙 —— 而且它不是「算得慢」，是「装不下」。**

### 1.2 KV cache 的账（第二道墙）

KV cache 要**跨请求保留**（每个 token 的 K 和 V 都要留着，供后续 token 复用）：

```
KV 大小 = 2 (K 和 V) × 层数 × H_kv × N × d × s
```

Llama-3-8B、N=4096：

```
2 × 32 × 8 × 4096 × 128 × 2 B = 536 MB / 请求
```

**单个请求 536 MB。** 一张 24 GB 的卡，扣掉权重后能放几十个请求就不错了。

注意这里的**关键区别**：

- **注意力矩阵 S**：只在**一次前向内**临时存在，算完就扔（**但它必须被 materialize**）；
- **KV cache**：**跨 token、跨请求**长期存在。

**FlashAttention 干掉前者，PagedAttention 干掉后者的浪费。**

### 1.3 算术强度：一个容易被忽略的账

先算 attention 的 FLOPs：

```
QKᵀ：2 × N² × d（每个 head）
PV：2 × N² × d（每个 head）
合计：4 × H × N² × d FLOPs
```

而访存（如果 materialize 注意力矩阵）：
```
S 写 + 读 + P 写 + 读 + K/V 读 + O 写
≈ 4 × H × N² × s + (访存 QKV/O 的部分)
```

所以**标准 attention 的算术强度约等于**：

```
AI ≈ 4·H·N²·d / (4·H·N²·s) = d / s
```

head_dim=128、FP16（s=2）：**AI = 64 FLOP/byte**。

对照 H100 的拐点：
- FP32：≈ 20 FLOP/byte → **64 > 20**，勉强算力受限；
- BF16 Tensor Core：≈ 295 FLOP/byte → **64 << 295**，**严重访存受限**。

**所以用 BF16 Tensor Core 跑标准 attention，硬件的算力有 4/5 在闲置。**
FlashAttention 的收益不只是省显存 —— 它同时把算术强度**拉回到了硬件能吃下的区间**。

### 1.4 为什么「不 materialize」这件事这么难

一个自然的想法：**能不能不存 S，边算边 softmax？**

难在 softmax：

```
softmax(S)_i = exp(S_i) / Σ_j exp(S_j)
```

**分母是整行的和** —— 你必须看完**整行**才能算出归一化系数。
而矩阵乘是**分块**做的：算完第一块就要用它。

**所以朴素的做法是：先算完整个 S 存起来，再做 softmax，再乘 V。**

FlashAttention 的核心贡献，就是**把这个"两趟"变成"一趟"**：
在分块计算的过程中**增量地**维护 softmax 的统计量（最大值 m 与归一化和 l），
让每块一算完就能立刻乘上 V 的对应块写出去。

**这就是「在线 softmax」（online softmax）**，也是整篇文章的技术核心。

---

## 二、FlashAttention 第一代：分块 + 在线 softmax

### 2.1 在线 softmax 的递推

对一行向量 x，分块为 x₁, x₂, …, x_T，每块大小 B。

维护两个量：**运行最大值** m_t 和**归一化和** l_t：

```
初始：m_0 = -∞,  l_0 = 0

处理第 t 块：
  m_t = max(m_{t-1}, max(x_t))
  l_t = l_{t-1} · exp(m_{t-1} - m_t) + Σ_{i∈t} exp(x_{t,i} - m_t)

最终：softmax(x)_i = exp(x_i - m_T) / l_T
```

**关键点**：`l_{t-1} · exp(m_{t-1} - m_t)` 这一项，
是把**旧块**的贡献**重新缩放**到新的最大值尺度下。

因为 m_t ≥ m_{t-1}，`exp(m_{t-1} - m_t) ≤ 1` —— 旧的和不会变大，只是被缩小。
**数值稳定性被保住了**（不会像教科书里「先减全局 max」那样需要提前知道全局 max）。

### 2.2 分块 attention 的两条 loop

标准 attention（多头，简化成单头）：

```
S = Q Kᵀ        # N×N
P = softmax(S)  # N×N
O = P V         # N×N × N
```

FlashAttention（causal 情况，块大小 B_c 行 / B_r 列）：

```
把 Q、K、V 都分成块
for 每行块 i:
    初始化 m_i = -∞, l_i = 0, O_i = 0
    for 每列块 j (j ≤ i for causal):
        S_ij = Q_i K_jᵀ                    # B_c × B_r，只存在于寄存器/共享内存
        更新 m_i, l_i（在线 softmax）        # 用上面的递推
        O_i = O_i · exp(m_old - m_new) + P_ij V_j    # 注意 O 也要按新尺度重缩放
        ← O_i 的重缩放是关键：旧的 O_i 是按 m_old 尺度累的
    O_i = O_i / l_i
```

**三个数学事实**：

1. **S_ij 从不落到 HBM**：它是 B_c × B_r 的临时矩阵，留在寄存器与共享内存里。
2. **O_i 的重缩放是必须的**：`O_i` 累加的是「已按 m_old 归一化的 P × V」，
   当 m 变大时，旧的 O 必须乘上 `exp(m_old - m_new)` 才能保持一致。
3. **行块 i 内部的列块 j 是串行的**（因为 softmax 需要整行的统计量），
   但**行块 i 之间完全独立** → 可以在 SM 之间并行。

### 2.3 访存量：从 O(N²) 到 O(N²/M)

回到 1.1 的账。FlashAttention **不写不读 S 和 P**，所以：

```
HBM 访存 ≈ Q、K、V、O 的读写 + 额外读一次 K/V（因为每个行块都要重读 K/V）
         ≈ (H×N×d×s) × (1 + N/B_c) × 常数
```

其中 `N/B_c` 是「每个行块要重扫一遍全部 K/V」的次数。

**注意：这里的访存量对 N 是线性的**（`N × N/B_c` 里的 N 是 d×s 那个 N，
`N/B_c` 是块数）。而标准 attention 的访存量是 `H×N²×s` —— **平方**。

所以 FlashAttention 的**显存**账：

```
峰值显存 = O(H × N × d × s)     ← 与标准 attention 相同量级（只算 QKV/O）
标准 attention 额外需要：O(H × N² × s)
```

对 Llama-3-8B、N=4096 的那笔账：
- 标准：额外 68.7 GB
- FlashAttention：额外 ≈ 0

**这 68.7 GB 就是 FlashAttention 省下来的。**

### 2.4 FlashAttention 的第二个收益：IO 复杂度

论文的核心论证不光是省显存，还有 **HBM ↔ SRAM 的 IO 次数**。

在 SRAM 里做 FLOPs 是在「Tensor Core / FMA 执行单元」里做；
数据在 HBM 与 SRAM 之间搬运由 **Load/Store 指令**发起，
代价大约是算一次 FLOP 的**几十倍**。

标准 attention 里，S 和 P 各写一次读一次，IO 次数是 O(N²) 级的。
FlashAttention 把它们**全部留在片上**，IO 次数降到 O(N²/M)（M 是 SRAM 容量）。

论文的表述是：**FlashAttention 是 IO 感知的（IO-aware）**
—— 不是优化 FLOPs（它的 FLOPs 数和标准 attention 一样），
而是**减少 HBM 访问**。

**这个思路的普适价值远超 attention 本身**：
任何「中间结果太大、装不下」的问题，
答案往往是**分块 + 重新安排运算顺序**，而不是「换个更快的算法」。

### 2.5 FA1 的局限

FA1 在 A100 上达到了接近峰值的利用率，但有几个已知问题：

1. **warp 分工不均**：一个 warp 负责一个行块，warp 之间需要同步，
   有的 warp 早完成就在等 —— **尾部效应**。
2. **共享内存用量大**：为了并行度高，需要大的 SRAM 占用，
   限制了 occupancy。
3. **非 causal 场景下负载不均**：没有 causal mask 时，
   每个行块的工作量相同，反而好；但 causal 场景下，
   靠后的行块工作量大得多。

FA2 的核心是**改进了线程块与 warp 之间的任务划分**。

---

## 三、FlashAttention 第二代：更好的并行分解

FA2（arXiv:2307.08691）的改进，可以概括为**三条**。

### 3.1 改进一：沿序列维切分 warp 的工作

FA1 里，一个 warp 负责一整行块的所有列块，串行扫过全部 K/V。
FA2 改成：**不同 warp 负责不同的列块**（沿 K 维切），
最后再跨 warp 归约。

**好处**：每个 warp 只处理 K/V 的一个切片，
**所有 warp 的工作量都变成均等的**（不再是「前面的 warp 忙、后面的闲」）。

### 3.2 改进二：更好的线程到元素的映射

FA2 调整了「线程 ↔ 矩阵元素」的映射方式，
让**线程到数据的访问在共享内存里是无冲突的**（无 bank conflict），
同时**全局内存的访问是合并的**（coalesced）。

这直接对应上一篇（矩阵乘的三代优化）讲的：**分块的一半价值在于它顺手把访存模式变好了。**

FA2 论文报告：相对 FA1，**在 A100 上达到峰值的约 73%**（FP16，causal，head_dim 128 的情形），
并且**共享内存占用与 occupancy 都有改善**。

### 3.3 改进三：减少非矩阵乘的开销

FA2 明确指出：attention 不只是矩阵乘，还有 softmax、缩放、mask 这些
**非 GEMM 的部分**。它们**不受益于 Tensor Core**，
却占用了同样的执行时间。

FA2 的做法是**在 warp 之间做 softmax 的分工**，
让「非 GEMM 部分」也能并行起来，而不是被一个 warp 串行做完。

**这个观察非常重要**：在 attention 里，
**GEMM 部分和非 GEMM 部分的时间是均分的**。
所以你把 GEMM 优化到极致（比如上 FlashAttention），
也只拿回一半 —— **另一半卡在 softmax 与 mask 上**。

**这就是为什么 FA3 要做「warp 专用化」**（见 §4.1）。

### 3.4 FA2 的实际意义

FA2 是**工程上最常用的一代**：PyTorch 的 `scaled_dot_product_attention`
（SDPA）提供了多个后端（flash attention、memory-efficient、math、cuDNN 等）。

其中 **flash attention 后端走的就是 FlashAttention-2**；
HuggingFace 的 `attn_implementation="flash_attention_2"` 也一样。

**FlashAttention 的开源仓库主要提供 FA2 与 FA3**（FA3 的实现路径与 FA2 有区别，
要用 Hopper 专属路径，代码入口也不同）。

---

## 四、FlashAttention 第三代：Hopper 上的 warp 专用化

FA3（arXiv:2407.08608）专门针对 **Hopper（H100）** 架构设计，
核心贡献有三个。

### 4.1 贡献一：warp 专用化（warp specialization）

前面说过：attention 里 GEMM 部分与非 GEMM 部分串行执行，
各占约一半。**FA3 把它们分给不同的 warp**：

- **生产者 warp（producer）**：负责 softmax、mask、缩放这些非 GEMM 操作；
- **消费者 warp（consumer）**：负责矩阵乘（Tensor Core）。

两组 warp 在不同的 warpgroup 上并行跑，通过**共享内存 + 屏障**交接数据。

**收益**：GEMM 与非 GEMM **真正重叠**，
整体时间接近 max(GEMM 时间, 非 GEMM 时间) 而不是 sum。

**这就是「ping-pong 调度」（ping-pong scheduling）**：
两组 warpgroup **交替**执行 —— 一组做 GEMM 时另一组做 softmax，
下一轮交换角色。目的是**尽量不出现「所有 warp 都在等屏障」的空窗**。

### 4.2 贡献二：FP8 支持

FA3 在 H100 上支持 FP8 输入，论文报告在 H100 上达到 **约 1.2 PFLOPS** 的 FP8 吞吐
（对应 H100 FP8 峰值 1979 TFLOPS 的一半以上）。

**但要注意精度问题**：FP8 只有 8 位尾数，
attention 的 softmax 前面那层 QKᵀ 对精度比较敏感。
实践中常见做法是：**QKᵢ 用 FP8 或 BF16，PV 保留更高精度**，
或者在进入 attention 前对 Q/K 做 per-head 的缩放。

### 4.3 贡献三：不连贯处理（incoherent processing）+ Hadamard 变换

FA3 引入的一个很巧的技术：

问题：FP8 的**动态范围很窄**，Q 和 K 的元素值可能相差很大，
直接转 FP8 会**溢出或损失精度**。

解法：**对 Q、K 施加一个 Hadamard 变换**。
Hadamard 变换会把元素「打散」，让数值分布更均匀，
**从而在 FP8 的窄动态范围里表示得更好**。

Hadamard 变换还有一个性质：**它近似正交** ——
`HᵀH ≈ I`，所以它**不改变向量的范数**；Q 与 K 同时做变换后，`Q·Kᵀ` 的内积也近似不变，attention 的数值结果只差舍入误差。

代价：Hadamard 变换本身要花计算（一个快速变换，O(n log n)）。
**收益要大于这个开销时才值得用** —— 论文的实验显示在 FP8 下总体是赚的。

**这是一个「为了用更窄的数而先改变数据表示」的例子**，
思路和量化里的 outlier 处理、smoothing 是同一族的。

### 4.4 FA3 的适用边界

FA3 **强依赖 Hopper**。它用到了 Hopper 特有的能力
（`wgmma` 异步 MMA、TMA、`__grid_constant__`、更大的共享内存、
以及 Hopper 的 warpgroup 结构）。

**在 A100 或消费级卡上，FA3 的收益模型不成立** ——
那些架构没有 `wgmma` 的异步语义，warp 专用化也无法按同样方式做。

**所以「用 FA3」这个建议是带硬件前提的**。
面试里说得出这一点，比说得出 FA3 的数字更有分量。

---

## 五、PagedAttention：KV cache 的内存管理

![块表  /  一个请求的 10 个 token](./pages.svg)

**用 Python 查一次块表**。先猜第 8 号位置落在哪个物理块，再运行核对。

```python
table = [7, 2, 5]
def locate(pos):
    if not 0 <= pos < 10:
        raise IndexError(pos)
    block, offset = divmod(pos, 4)
    return table[block], offset

assert locate(8) == (5, 0)
for pos in (3, 4, 7, 8, 9):
    print(pos, locate(pos))
```

位置 7 在物理块 2 的末尾，位置 8 跳到物理块 5 的开头。逻辑上相邻的位置可以分散在显存中。

<div class="gpu-lab" data-gpu-lab="paged">
  <h4>交互实验：KV cache 分页与页表</h4>
  <p class="gpu-lab-note">给两条序列逐步生成 token，观察 KV 不再要求连续显存：逻辑块按页表映射到任意空闲物理页。页池满时会暴露抢占/释放的真实约束。</p>
  <div class="gpu-lab-toolbar"></div>
  <div class="gpu-lab-controls"></div>
  <div class="gpu-lab-stage"></div>
  <div class="gpu-lab-status" data-status></div>
  <noscript><p class="gpu-lab__static">浏览器未启用 JavaScript。规则不变：KV cache 按固定大小的逻辑块分配，通过页表映射到非连续物理显存页。</p></noscript>
</div>

把 24 个 token 分成 8 + 16 和 9 + 15 两组，分别放进[六页的 KV 池](/labs/gpu-systems/#pages)。第二组空着的位置为什么给不了另一个请求？

### 5.1 问题：KV cache 为什么浪费

回到 §1.2：Llama-3-8B 每请求 536 MB。如果按**最大长度**预留连续空间
（比如每请求都按 8192 token 预留），那实际只用 4096 token 时，
**一半的空间是空的**。

而且更糟的是**碎片**：请求来来去去，长度不一，
连续的大块空间被切成小的、分散的块，导致**无法分配的连续空间越来越多**。

vLLM 论文报告：**现有的 KV cache 管理方式浪费了 60%–80% 的显存**
（取决于工作负载），并且**无法实现前缀共享**（prefix sharing）——
两个请求有共同的开头，KV 却存了两份。

### 5.2 方案：像操作系统分页一样管理 KV

**PagedAttention 的核心思想直接借用操作系统的分页（paging）**：

| 操作系统 | KV cache 管理 |
| --- | --- |
| 虚拟地址空间 | 逻辑 token 序列 |
| 物理页 | 固定大小的 KV 块（默认 16 token/块） |
| 页表 | **块表（block table）** |
| 写时复制（COW） | 多个请求共享同一块时的写时复制 |
| 缺页中断 | 需要新块时的分配 |

**具体机制**：

1. **固定大小的块**：每个块存固定数量 token 的 K 和 V
   （vLLM 默认 block_size = 16 个 token）。
2. **块表**：每个请求（每个序列）有一张表，
   记录它的逻辑块号 → 物理块号的映射。
   `block_table[i] = 物理块编号`。
3. **物理池**：所有物理块放在一个预分配的池子里。
   池子按 GPU 显存切分。
4. **非连续访存**：attention kernel 读 KV 时，
   **通过块表间接寻址** —— 不是 `kv + block_id * block_size`，
   而是查表得到物理位置。

**这带来三个直接结果**：

1. **几乎没有浪费**：分配粒度是 16 token，不是整个请求。
   vLLM 论文报告浪费降到 **4% 以下**。
2. **前缀共享可行**：两个请求有相同的 token 前缀时，
   它们的前几块**指向同一批物理块**。
3. **几乎不需要连续大块显存**：显存碎片问题消失。

### 5.3 写时复制（Copy-on-Write）

前缀共享有个陷阱：**如果两个请求共享了前缀块，而其中一个请求在生成过程中
要修改这些块（追加新 token 时），另一个请求的块就被污染了。**

**解法是写时复制（COW）**：

- 块表里记录**引用计数**；
- 当一个请求要往某个共享块里写，而该块的引用计数 > 1 时，
  **先复制一份私有的**，再往私有副本里写；
- 引用计数减到 0 的块**回收进池子**。

**这就是操作系统的 COW 在硬件资源上的翻版**，连名字都一样。

### 5.4 前缀缓存（Prefix Caching）

有了块表 + COW，**前缀缓存就是自然结果**：

- 系统维护一个「前缀 → 块」的哈希索引；
- 新请求进来时，先算它的 token 前缀的哈希，
  去索引里查有没有已存在的块；
- 有就把这些块**直接引用过来**（refcount +1），请求的剩余部分才新分配。

vLLM 把它叫 **Automatic Prefix Caching（APC）**，并做了开关。

**收益场景非常明确**：

- **多轮对话**：第 N 轮请求包含前 N-1 轮的全部内容
  → **前缀全部命中，只算新增部分**。TTFT 直接降到只剩新增 token 的量。
- **共享 system prompt / few-shot 示例**：所有请求共享同一段前缀。
- **RAG / 检索增强**：多个请求共享同一批文档前缀。

**这也是为什么 vLLM 的 APC 主要在 agent、多轮对话场景里见效** ——
对话越长，共享前缀越长，命中率越高。

**注意一个反直觉的点**：多轮对话里，**cache hit 率高并不意味着 TTFT 一定低** ——
因为**被缓存的 KV 本身也要从显存读一遍**。
但读比算便宜得多（decode 一个 token 是访存受限的，
而 prefill 是算力受限的），所以命中仍然是大赢。

### 5.5 PagedAttention 对 attention kernel 的要求

这是 PagedAttention 落地时最容易被忽略的一点：
**它不是一个纯内存管理机制，它要求 attention kernel 支持非连续寻址。**

标准 attention kernel 假设 K/V 在显存里是连续的：
```
kv_ptr + blockIdx * block_size * d
```

PagedAttention 下要变成：
```
for 逻辑块 i:
    物理块 = block_table[i]
    kv_ptr + 物理块 * block_size * d
```

**这带来三个工程后果**：

1. **间接寻址开销**：每次访存多一次查表。
   查表本身可以缓存在共享内存或寄存器里（块表通常不大）。
2. **访存不再完全合并**：物理块之间在显存里可能不相邻，
   所以「连续读一个逻辑块内部」仍然合并，但**块与块之间**不合并。
   **这是 PagedAttention 相对 FlashAttention 的一个真实代价。**
3. **需要重写/改造 kernel**：标准的 FA2 kernel 不能直接用。
   vLLM 提供自己的 paged attention kernel（v1/v2 版本的 attention backend）。

**这也是为什么「FlashAttention + PagedAttention」经常需要一起做**：
FlashAttention 的 tiling 假设 K/V 在 SRAM 里能整块放下，
PagedAttention 让物理布局变散 —— 两者要在**同一个 kernel 设计里**调和。

### 5.6 量化 KV cache

PagedAttention 解决了**空间效率**，但没解决**单 token 的显存单价**。

KV cache 量化是另一条正交的路：

- 把 K/V 从 FP16 量化成 INT8 / FP8 / 甚至 INT4；
- 量化系数可以**按块存**（block-wise），进一步减小误差；
- 代价是 attention kernel 要**反量化**才能算，
  或者用**低精度 Tensor Core 直接算**（H100 的 FP8 Tensor Core）。

**组合起来的效果**：
PagedAttention 减少**浪费**（4% vs 60–80%），
KV 量化减少**单价**（2 字节 → 1 字节甚至 0.5 字节）。
两者相乘，才是长上下文推理省显存的全部故事。

**但要记住精度代价**：KV 量化会直接损失精度，
尤其在**长上下文**上误差会累积。
业界实践通常是 FP8 KV cache（相对安全），INT4 更激进。

---

## 六、两大技术的边界

这一节是本文最容易被面试官追问的地方。

### 6.1 FlashAttention 不解决什么

1. **不解决 KV cache 本身的显存占用** —— KV cache 还是要占 O(N) 显存。
   FlashAttention 只保证**计算过程中**不再额外需要 O(N²)。
2. **不减少 FLOPs** —— attention 的 FLOPs 数没变，
   它省的是 IO 与显存。**长上下文的 FLOPs 墙还在**。
3. **不是万能替代** —— 在**短序列**上，
   标准实现（cuBLAS batched GEMM + 融合 softmax）可能足够快，
   FA 的复杂度和 kernel 启动开销反而是负担。
   FA 的收益随 N 增大而明显。
4. **精度敏感场景要小心** —— 在线 softmax 是数值稳定的，
   但如果外层还要做别的数值操作（比如长序列上的累加），
   要重新评估。

### 6.2 PagedAttention 不解决什么

1. **不减少 KV 的字节数** —— 只是消除浪费、消除碎片。
2. **不减少 attention 的计算量** —— FLOPs 一点没少。
3. **不解决长上下文的位置编码 / 注意力稀疏性问题** ——
   那些要靠别的手段（稀疏注意力、线性注意力、滑动窗口）。
4. **间接寻址有真实开销** —— 见 §5.5。

### 6.3 什么时候两个都要

**短上下文 + 少量请求**：
FlashAttention 的收益有限（省的那点 N² 显存本来也不大），
PagedAttention 也没必要（没有碎片问题）。
**直接用标准实现 + 好的 batch 调度就行。**

**长上下文 + 高并发**（这是当前的主战场）：
两个都要。FlashAttention 保证单请求的计算过程不爆显存，
PagedAttention 保证高并发下的显存利用率。

**多轮对话 / 大量共享前缀**：
PagedAttention 的前缀缓存是刚需，
而且可能比 FlashAttention 更值钱（**直接省掉整段 prefill**）。

### 6.4 一张表

| 问题 | 首选手段 | 备选 |
| --- | --- | --- |
| attention 中间结果装不下 | **FlashAttention** | 分块 + 在线 softmax 的手工实现 |
| KV cache 浪费 / 碎片 | **PagedAttention** | 预留池 + 紧凑分配 |
| 多轮对话重复计算 | **前缀缓存**（依赖 PagedAttention 的块表） | radix tree（前缀树）匹配 |
| KV 单价高 | **KV 量化**（FP8 / INT8） | 换小 KV head 的模型（MQA/GQA） |
| prefill 慢 | chunked prefill + PD 分离 | 算子融合 |
| decode 慢 | 连续批处理 + 投机解码 | 更大的 GEMM 形状 |

---

## 七、自测

1. Llama-3-8B、N=4096、FP16 时，单层的注意力矩阵占多少显存？
   32 层合计多少？为什么一张 80 GB 的卡放不下？
2. **KV cache** 和 **注意力矩阵** 这两笔账的区别是什么？
   哪个是跨请求长期存在的？
3. attention 的算术强度约等于多少？为什么用 BF16 Tensor Core 时它「浪费」？
4. 为什么「不 materialize 注意力矩阵」这件事本身有难度？
   （提示：softmax 的分母）
5. 在线 softmax 的递推式里，`l_{t-1} · exp(m_{t-1} - m_t)` 这一项的作用是什么？
   为什么它同时保证了数值稳定？
6. 在分块 attention 里，为什么 **O_i 也要重缩放**？漏了会怎样？
7. FlashAttention 的访存量从 O(N²) 降到了什么量级？额外的那一项是什么？
8. 「IO 感知」这个提法比「减少 FLOPs」强在哪？
   这套思路能不能用在别的算子上？
9. FA2 相对 FA1 的三条改进是什么？其中哪一条最直接对应「消除尾部效应」？
10. FA2 论文报告在 A100 上达到峰值约百分之多少？什么配置下？
11. attention 里 GEMM 部分与非 GEMM 部分各占多少时间？
    这解释了 FA3 的哪个设计？
12. FA3 的三个贡献是什么？其中 warp 专用化怎么解决 GEMM/非 GEMM 串行的问题？
13. FA3 的 FP8 为什么需要 Hadamard 变换？Hadamard 变换的什么性质让它「安全」？
14. FA3 依赖哪些 Hopper 特有能力？在 A100 上还能用吗？
15. 传统 KV cache 管理浪费了多少显存（vLLM 论文报告的区间）？
    PagedAttention 把它降到多少？
16. PagedAttention 的块表、引用计数、写时复制分别解决什么？
17. 前缀缓存在什么场景收益最大？为什么？
18. PagedAttention 对 attention kernel 提出了什么额外要求？
    由此产生了什么真实开销？
19. KV 量化（FP8/INT4）的收益与代价分别是什么？
    为什么长上下文上要更谨慎？
20. 「FlashAttention + PagedAttention」为什么经常要一起做？
    两者在 kernel 设计上哪里有张力？

---

## 八、边界与未核实项

- **本文没有在目标硬件上跑过基准**。文中的所有吞吐数字
  （A100 约 73%、H100 约 740 TFLOPS FP16、约 1.2 PFLOPS FP8、
  碎片率 4% 以下、浪费 60%–80%）**都是原论文或官方文档报告的值**，
  不是本文实测。具体数字随硬件、序列长度、head_dim、batch、dtype 变化很大。
- **不同版本的实现差异很大**：FlashAttention 仓库的 FA2 与 FA3 代码路径、
  PyTorch SDPA 的后端选择、vLLM 的 v1/v2 attention backend
  都会影响实际行为。**本文描述的是机制与设计，不针对某个具体版本。**
- **PagedAttention 的默认 block_size 是 16 token**（vLLM 的默认值，
  可配置）；4% 的浪费率是在特定工作负载下报告的。
- **「attention 的 FLOPs 墙还在」**这句话指的是长上下文的
  **二次方** FLOPs 没有被改变；稀疏/线性注意力等路线不在本文范围内。
- **本文没有覆盖**：
  SGLang 的 radix tree 前缀匹配（与 PagedAttention 的块表是不同实现路线）、
  FlashInfer、FlashDecoding（decode 专用变体）、
  Multi-Query / Grouped-Query Attention（MQA/GQA）——
  后两者是**从模型结构上**减少 KV head 数，与 KV 量化、PagedAttention 正交，
  常一起用；
  以及 MLA（Multi-head Latent Attention）等进一步压缩 KV 表示的架构手段。
- **「FlashAttention 不减少 FLOPs」**是指它与标准 attention 的 FLOPs 相同；
  但**与更早的注意力算法**（Linformer、Performer 等）相比，
  FlashAttention 保留了精确计算。这是一个常见的混淆点。

---

## 参考资料

本文涉及的机制、数字与实现口径，取自以下来源（核对时间：2026-12-06）：

| 事实 | 出处 |
| --- | --- |
| FlashAttention 算法、IO 复杂度分析、分块与避免 materialize 的论证 | [FlashAttention: Fast and Memory-Efficient Exact Attention with IO-Awareness (arXiv:2205.14135)](https://arxiv.org/abs/2205.14135) |
| FlashAttention-2 的并行分解改进、warp 间分工、非 GEMM 部分并行、A100 上约 73% 峰值 | [FlashAttention-2: Faster Attention with Better Parallelism and Work Partitioning (arXiv:2307.08691)](https://arxiv.org/abs/2307.08691) |
| FlashAttention-3 的 warp 专用化、ping-pong 调度、FP8 支持、不连贯处理与 Hadamard 变换、H100 上约 740 TFLOPS FP16 与约 1.2 PFLOPS FP8 | [FlashAttention-3: Fast and Accurate Attention with Asynchrony and Low-precision (arXiv:2407.08608)](https://arxiv.org/abs/2407.08608) |
| PagedAttention 的块表设计、内存浪费从 60%–80% 降至 4% 以下、写时复制、前缀共享 | [Efficient Memory Management for Large Language Model Serving with PagedAttention (arXiv:2309.01180)](https://arxiv.org/abs/2309.01180) |
| vLLM 的 KV cache 管理、PagedAttention 实现、block_size 默认值、Automatic Prefix Caching | [vLLM 文档 — PagedAttention / KV Cache 管理](https://docs.vllm.ai/) |
| vLLM 的 Automatic Prefix Caching 的设计与启用方式 | [vLLM 文档 — Automatic Prefix Caching](https://docs.vllm.ai/) |
| PyTorch `scaled_dot_product_attention` 的后端选择与 FlashAttention 后端 | [PyTorch 文档 — scaled_dot_product_attention](https://pytorch.org/docs/stable/generated/torch.nn.functional.scaled_dot_product_attention.html) |
| HuggingFace Transformers 的 `flash_attention_2` 注意力实现 | [Transformers 文档 — Attention 接口](https://huggingface.co/docs/transformers/main/en/attention_interface) |
| Hopper 的 `wgmma` 异步 MMA、TMA 与 warpgroup 结构（FA3 依赖的硬件能力） | [PTX ISA 文档](https://docs.nvidia.com/cuda/parallel-thread-execution/index.html)、[CUDA C++ Programming Guide](https://docs.nvidia.com/cuda/cuda-programming-guide/index.html) |
| Tensor Core 的 FP8/FP16/BF16 支持与各架构峰值 | [CUDA C++ Programming Guide — §3.2.2](https://docs.nvidia.com/cuda/cuda-programming-guide/index.html)、[NVIDIA H100 产品页规格表](https://www.nvidia.com/en-us/data-center/h100/) |
| 共享内存容量、bank 冲突（attention kernel 的片上访问设计约束） | [CUDA C++ Programming Guide — §4.2](https://docs.nvidia.com/cuda/cuda-programming-guide/index.html) |
| 上一阶段的推理指标口径（TTFT / TPOT / ITL / Goodput）与优化手段清单 | [推理优化与调度：让模型答得快、答得起](../inference-optimization-and-scheduling/index.md) |
| 矩阵乘的分块、合并访存与 Tensor Core（attention 的 GEMM 部分） | [矩阵乘的三代优化](../../L3-perf-tuning/matmul-optimization-tiles-and-tensor-cores/index.md) |
