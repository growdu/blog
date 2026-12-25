---
description: "kernel 的结果为什么和 CPU 对不上、为什么每次跑都不一样、__syncthreads 到底管多大范围、占用率卡在哪、compute-sanitizer 四个工具分别查什么，以及一张写完 kernel 后的检查清单。"
---

# 把一个 kernel 写对：精度、竞态、占用率与调试清单

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。这篇是「算力与系统」合集 L2 系列的进阶文：起步文带你写出第一个能跑的 kernel，这篇讲「能跑」之后会踩什么 —— 精度为什么和 CPU 对不上、为什么每次跑结果不一样、`__syncthreads` 的作用域到底多大、占用率卡在哪个限制上、compute-sanitizer 四个工具各查什么。工具能力与同步语义取自 NVIDIA Compute Sanitizer 文档与 CUDA 编程指南；**本文没有在具体 GPU 上实测**，所有数值是口径与量级，核对时间 2026-12-07。 | 2026-12-07 |

> **结果偶尔算错怎么办？** 数值有偏差看第二节，多次运行结果不同看第三、四节。
>
> 延伸阅读　[怎样跑通向量加？](../first-cuda-kernel/index.md) · [怎么找到最耗时的算子？](../../L3-perf-tuning/perf-analysis-and-kernel-tuning/index.md)

起步文里有一节叫「浮点数：累加顺序会改结果」，只给了一句结论。

那句话背后是一整类 bug：结果和 CPU 参考**对不上**，或者**每次跑都不一样**。
这两件事看起来像精度问题，其实有一半不是。

这篇把它们拆开：先讲精度，再讲确定性，再讲同步，最后讲怎么查。

---

## 一、什么叫「写对」：三个层次

```mermaid
flowchart TD
    Q{"固定输入重复运行，结果稳定吗"} -->|是| A["每次偏差相同"]
    Q -->|否| B["结果偶尔变化"]
    A --> C["对照高精度参考值检查误差"]
    B --> D["检查越界、未初始化读取和竞态"]
    style Q fill:#164465,color:#fff,stroke:#164465
    style C fill:#d4f5ee,color:#10463e,stroke:#349889
    style D fill:#e0edff,color:#16365d,stroke:#608ac4
```

| 层次 | 判据 | 查它的工具 |
| --- | --- | --- |
| **不越界、不漏同步** | 不崩、不读未初始化内存 | compute-sanitizer |
| **数值对** | 与参考实现比，在容差内 | 参考实现 + 容差断言 |
| **可复现** | 同一输入每次跑，结果逐位相同 | 跑两遍比 `memcmp` |

**这三个层次是包含关系，不是并列关系。**

第一层不过，后面两层无从谈起 —— 越界读进来的东西本身就没意义。
但第二层过了不代表第三层过了：**一个带浮点 `atomicAdd` 的归约，
数值完全正确，就是每次跑都不逐位相同。**

起步文教你的是第一层的一半。这篇补齐剩下的。

---

## 二、精度：结果为什么和 CPU 对不上

### 2.1 浮点加法不满足结合律

`(a + b) + c` 和 `a + (b + c)` 在 IEEE-754 下**不是同一个数**。

GPU 的并行归约必然改变求和顺序。起步文里那个两级归约，
把「按顺序累加」换成了「按树累加」—— 结果就会差最后几位。

**这不是 bug，是设计。** 问题是：你的测试能不能容忍它。

### 2.2 累加器精度：最容易踩的坑

**输入精度和累加精度是两件事。**

```cuda
// 错的示范：fp16 输入，fp16 累加
__half acc = 0;
for (int i = 0; i < n; i++) acc += x[i];   // n 大了就变成一坨

// 对的：fp16 输入，fp32 累加
float acc = 0.0f;
for (int i = 0; i < n; i++) acc += __half2float(x[i]);
```

fp16 的有效位数只有 11 位（10 位显式尾数），表示范围约到 65504。
往里加一个远小于它的数，结果**完全不变** —— 累加器被「大数吃小数」吃掉。

**规则：输入可以是低精度，累加器用 fp32。** Tensor Core 也是这么设计的：
输入截断到 tf32，**累加用 fp32**。

### 2.3 三种低精度的区别

| 格式 | 指数位 | 尾数位 | 特点 |
| --- | --- | --- | --- |
| fp16 | 5 | 10 | 范围窄（≈65504），易溢出 |
| bf16 | 8 | 7 | 范围同 fp32，精度更低 |
| tf32 | 8 | 10 | 只作 Tensor Core 输入，累加 fp32 |

**选法**：范围要紧、动态范围大 → bf16；数值密集但范围可控 → fp16；
训练里的矩阵乘 → tf32。

注意 tf32 **不是一个存储格式** —— 你不会把数据存成 tf32。
它是 Tensor Core 指令的输入规格。

### 2.4 Kahan 求和

需要比 fp32 更高的累加精度、又不想开 fp64 时，用 Kahan 补偿求和：
多维护一个「上一步丢掉的余量」，下一步加回去。

**代价**：寄存器翻倍，且编译器可能把补偿优化掉（需要 `__fadd_rn` 之类的内建函数，
或者关掉 `-use_fast_math`）。**用之前先确认生成代码里补偿项还在。**

---

## 三、确定性：为什么每次跑结果都不一样

### 3.1 浮点 atomicAdd 的到达顺序

```cuda
atomicAdd(&out[0], val);   // 每次跑的顺序都不同
```

硬件会串行化这些加法，但**到达顺序取决于 SM 调度和总线仲裁**。
顺序不同 → 结合律不成立 → 最后几位不同。

**结果是：数值正确，但每次跑都逐位不同。**

PyTorch 的可复现性文档点名了一批这类算子：
`index_add_`、`scatter_add_`、`bincount`、embedding bag 的反向。

### 3.2 栅栏修不了这个

这是最容易走错的一步：**以为加个同步就能定序。**

**不能。** `__syncthreads()` 和 `__syncwarp()` 只保证
**块内 / warp 内的执行顺序与内存可见性**，它们**不给原子操作建立全局顺序**。

同步 ≠ 累加顺序。要定序，得让累加的**树形结构只依赖输入规模**，
不依赖调度。

### 3.3 固定拓扑的归约是确定的

反过来：起步文那个两级归约**是确定的**。

因为它的树形结构只取决于 `n` 和 `blockDim.x`，与哪个 block 先跑无关：
- 每个线程按固定步长串行累加；
- 块内按固定形状做树形合并，每一层 `__syncthreads()`；
- 最后 32 个 lane 用 `__shfl_down_sync` / `__shfl_xor_sync` 合并；
- 每个 block 写自己那一格 `partials[blockIdx.x]`。

**只要每个 block 独占一个输出槽、树形固定，结果就逐位可复现。**

### 3.4 想用原子又想要确定性

三条路：

| 做法 | 代价 |
| --- | --- |
| 改成固定拓扑的树形归约 | 多一次 kernel 启动 + `O(blocks)` 中间缓冲 |
| 「最后一个 block 收尾」：计数器 + `__threadfence()` + 尾块按索引顺序合并 | 单次启动，但逻辑复杂（CUB 走的是这条路） |
| 定点 / 长累加器（fp64 或整数） | 加法精确、可交换，代价是速度 |

**注意 `__threadfence()` 是内存栅栏，不是全局栅栏** ——
它保证写入对其它线程可见，不保证别的 block 都跑完了。

### 3.5 确定性的边界

上面这些保证的是**同一 GPU、同一配置下的逐次可复现**。

**跨 GPU、跨 blockDim、跨 gridDim 通常不成立** —— 树形结构变了。
CPU 参考和 GPU 之间也不逐位相同，因为两边对 FMA 融合（contraction）的选择可能不同。

**所以：跟 CPU 比用容差，跟自己比用 `memcmp`。**

---

## 四、同步：`__syncthreads` 的作用域到底多大

### 4.1 三个层次

| 原语 | 作用域 | 保证 |
| --- | --- | --- |
| `__syncwarp(mask)` | 一个 warp 内 | mask 里那些 lane 都到了 |
| `__syncthreads()` | 一个 block 内 | 块里所有线程都到了，且共享内存可见 |
| `cooperative_groups::grid.sync()` | 整个 grid | 需要 cooperative launch |

**`__syncthreads()` 管不了一个 block 之外的事。**
跨 block 的同步只有两条路：分成两次 kernel（同一 stream 有隐式顺序），
或者 cooperative launch。

### 4.2 Volta 之后 warp 不再隐式锁步

这是老代码最常见的坑。

**Volta（SM 7.0）起，每个线程有独立的程序计数器和调用栈。**
「一个 warp 里的 32 个线程永远同时执行同一条指令」这个假设不再成立。

所以下面这段是**数据竞争**：

```cuda
// 错：靠 warp 隐式锁步
volatile float *s = ...;
s[lane] = val;
if (lane < 16) s[lane] += s[lane + 16];   // 竞争
```

**正确写法**用 warp shuffle 或 `__syncwarp()`：

```cuda
// 对：显式 warp 内归约
for (int off = 16; off > 0; off >>= 1)
    val += __shfl_down_sync(0xffffffff, val, off);
```

`__shfl_down_sync` 的第一个参数是 **mask** ——
参与同步的 lane 集合。无参的 `__syncwarp()` 默认 `0xffffffff`，
**如果实际活跃的 lane 少于 32 个，这个 mask 就是错的。**

### 4.3 条件分支里的 `__syncthreads`

`__syncthreads()` 必须在**块内所有线程都会执行到**的位置。

```cuda
if (tid < 32) {
    ...
    __syncthreads();   // 错：只有一部分线程走到，行为未定义
}
```

**只有 warp 内的线程走了它，其他 warp 永远等不到** ——
轻则死锁，重则静默出错。

compute-sanitizer 的 `synccheck` 就是查这类问题的。

---

## 五、占用率：为什么你的 kernel 只有 30%

### 5.1 四个限制

一个 SM 能同时驻留多少个 warp，受四个上限同时约束：

| 限制 | 由什么决定 |
| --- | --- |
| 寄存器总量 | 每线程寄存器数 × 线程数 ≤ SM 的寄存器文件 |
| 共享内存总量 | 每个 block 的 shared 用量 × block 数 |
| 每 SM 的 block 数上限 | 架构常数 |
| 每 SM 的 warp 数上限 | 架构常数 |

**任何一个撞上，占用率就掉下来。** 具体数值随架构变，
用官方的 Occupancy Calculator 或 `cudaOccupancyMaxActiveBlocksPerMultiprocessor` 查。

### 5.2 怎么查自己卡在哪

编译时让 ptxas 报资源用量：

```bash
nvcc -Xptxas -v kernel.cu
```

输出里看 `registers`、`smem`、`cmem` 三行。
寄存器超了会 spill 到 local memory —— 那比占用率低更糟。

### 5.3 占用率不是目标

**占用率是手段。** 60% 占用率但每线程干更多活的 kernel，
可以比 100% 占用率的更快。

**判据**：看 ncu 的 `achieved_occupancy` 和 `sm__throughput`。
如果算力单元已经打满，再提占用率没用；如果是延迟受限（stall 在 long scoreboard），
提占用率才有用。

---

## 六、调试：compute-sanitizer 四个工具

Compute Sanitizer 随 CUDA Toolkit 提供，取代了旧的 `cuda-memcheck`（CUDA 12 已移除）。

```bash
compute-sanitizer --tool memcheck ./app
```

| 工具 | 查什么 |
| --- | --- |
| **memcheck**（默认） | 越界 / 未对齐访问（global、local、shared）、硬件异常、内存泄漏 |
| **racecheck** | `__shared__` 内存的数据竞争（**只查片上共享内存**） |
| **initcheck** | 读未初始化的 **global** 内存 |
| **synccheck** | `__syncthreads()` / `__syncwarp()` / Cooperative Groups 的非法使用 |

**使用顺序有讲究**：后三个工具假定程序没有内存错误。
**先跑 memcheck，干净了再跑另外三个** —— 否则报出来的一堆竞争可能只是越界的次生现象。

几个有用的开关：

- `--error-exitcode 1` —— CI 里用，错了就退出非零；
- `--kernel-name <regex>` —— 只查某一个 kernel；
- `--launch-skip N --launch-count M` —— 只查第 N 到 N+M 次启动；
- `nvcc -lineinfo` —— 让报错能定位到源码行（不需要 `-G`，`-G` 会让性能大幅下降）。

---

## 七、参考实现与容差：测试怎么写

**规则：每个 kernel 配一个 CPU 参考实现。**

```cuda
// CPU 参考
double ref = 0;
for (int i = 0; i < n; i++) ref += x[i];

// 比对
double got = ...;
double tol = 1e-5 * n * max(1.0, fabs(ref));   // 相对 + 绝对
assert(fabs(got - ref) < tol);
```

三条要点：

1. **容差随规模放大**。误差大致按 `O(n·ε)` 增长，固定绝对容差在大 `n` 上必然假红。
2. **CPU 参考用 fp64**。参考本身不该有精度问题。
3. **确定性的部分单独测**。跑两遍 GPU 比 `memcmp`，
   这条断言能抓出**所有**调度相关的 bug —— 包括那些数值刚好对的。

**测试输入要有代表**：随机数、边界值（全 0、含 inf/nan、长度不是 2 的幂）。

---

## 八、检查清单

写完一个 kernel，按这个顺序过：

1. **越界**：每个 `idx` 都做了边界检查？gridDim 向上取整了？
2. **同步**：`__syncthreads()` 在条件分支外？没有依赖 warp 隐式锁步？
3. **精度**：累加器是 fp32？输入低精度但累加高精度？
4. **确定性**：有没有浮点 `atomicAdd`？测试里有没有跑两遍比 `memcmp`？
5. **资源**：`-Xptxas -v` 看过寄存器 / shared 用量？有没有 spill？
6. **消毒**：`compute-sanitizer --tool memcheck` 干净？然后 racecheck / initcheck / synccheck？
7. **参考实现**：有 CPU 版本？容差按规模放大了？
8. **错误检查**：kernel 之后有 `cudaDeviceSynchronize()` + 错误码断言？

**一条铁律**：kernel 是异步的，不同步就读不到它的错误 ——
错误码要到下一次同步点才报，位置可能离现场很远。

---

## 九、边界与未核实项

- **本文没有在具体 GPU 上实测**。寄存器上限、每 SM 的 warp/block 上限、
  共享内存总量都是**架构相关**的，以具体架构的官方文档和 Occupancy Calculator 为准。
- **确定性保证的范围是「同一 GPU、同一配置」**。跨 GPU、跨 blockDim 不保证。
- **CPU 与 GPU 之间不逐位相同**，FMA contraction 的选择不同。
  这不是 bug，比对要用容差。
- **`compute-sanitizer` 的工具与开关随版本变**。`cuda-memcheck` 在 CUDA 12 已移除，
  新版本可能增删选项，**以当前 CUDA 版本的文档为准**。
- **`racecheck` 只查片上共享内存**，global 内存的竞争它看不到。
- **本文没有讲**：多卡下的一致性、Tensor Core 编程（`wmma` / `mma`）、
  CUDA Graph 的调试 —— 这几块见 L3 与 L6。

---

## 十、参考资料

| 事实 | 出处 |
| --- | --- |
| Compute Sanitizer 四个工具（memcheck / racecheck / initcheck / synccheck）各查什么；`--error-exitcode`、`--kernel-name`、`--launch-skip/--launch-count`；`cuda-memcheck` 在 CUDA 12 移除 | [Compute Sanitizer User Guide](https://docs.nvidia.com/compute-sanitizer/ComputeSanitizer)、[Efficient CUDA Debugging: How to Hunt Bugs with NVIDIA Compute Sanitizer（NVIDIA 开发者博客）](https://developer.nvidia.com/blog/debugging-cuda-more-efficiently-with-nvidia-compute-sanitizer/) |
| 浮点加法不满足结合律导致并行归约不可复现；`__syncthreads` / `__syncwarp` 只保证块内 / warp 内的执行与内存可见性、不给原子操作建立全局顺序；固定拓扑树形归约是确定的 | [Impacts of floating-point non-associativity on reproducibility for HPC and deep learning applications（arXiv:2408.05148）](https://arxiv.org/abs/2408.05148)、[CUDA Synchronization: Barriers, Atomics and Warp Shuffles](https://cuda.live/tutorials/synchronization) |
| 浮点 `atomicAdd` 顺序不确定导致逐次结果不同（`index_add_` / `scatter_add_` / `bincount` / embedding bag 反向）；确定性算法模式 | [PyTorch Reproducibility](https://shiftlab-pytorch-github-io.netlify.app/docs/1.6.0/notes/randomness)、[Deterministic-order parallel reduction in CUDA](https://landthelab.com/questions/deterministic-order-parallel-reduction-in-cuda) |
| 确定性归约的三种工程做法（固定拓扑树 / 尾块收尾 / 定点累加器） | [Reproducible floating-point atomic addition in data-parallel environment（Annals of CSIS 2015）](https://annals-csis.org/proceedings/2015/pliks/86.pdf) |
| 起步文讲的错误检查宏、线程索引、两级归约与 nsys / ncu 入门 | [写你的第一个 CUDA kernel：从向量加到分块归约](../first-cuda-kernel/index.md) |
