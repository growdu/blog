---
description: "从一个循环判断哪些迭代能并行、数据搬运是否划算，再看线程组织、访存和 CUDA 迁移步骤。"
---

# 从 CPU 到 GPU：并行思维的三次转向

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。这篇讲「为什么把 CPU 的循环搬进 CUDA 反而慢几十倍」，以及解法背后的三次思维转向：执行模型（顺序执行 → 大规模并行 + 延迟隐藏）、内存模型（缓存帮你 → 自己管访存）、编程模型（一个线程 → grid/block/thread 三级层次）。给出硬件地图（SM、warp、Tensor Core、寄存器/L2/HBM 三级内存）与具体数字（RTX 3060 12GB 与 H100 SXM5 两档）、GPU 不适用的六种情形、一条七步迁移路径、以及新手最常犯的六个错。硬件数字取自 NVIDIA 官方规格页与 CUDA 编程指南，核对时间 2026-12-06；本文没有在 GPU 上实跑过 benchmark，文中的性能判断都写成机制与量级，不写成实测数值。 | 2026-12-06 |

> **CPU 循环怎么拆给线程？** 初读看第三至五节。决定是否迁移前，先对照第六节。
>
> 延伸阅读　[怎样跑通向量加？](../../L2-cuda-kernel/first-cuda-kernel/index.md) · [拷贝能和计算重叠吗？](../host-device-transfer-overlap/index.md)

假设你有一个跑十亿次的循环，想把它搬到 GPU 上。先挑出第 42 次迭代，问两个问题。

- **它要等第 41 次的结果吗？** 如果只读取两个数组的第 42 个元素，相邻线程就可以各算一项。如果要用上一步的累计值，就得重新设计计算顺序。
- **数据现在在哪里？** 如果两个数组都在主机内存里，计时就得算上输入拷贝和结果回传。只看 GPU 上的计算时间，可能会高估加速效果。

带着这两个问题，再来看 GPU 怎么安排线程、读取数据，以及怎样用 CUDA 表达任务。

---

## 一、先给结论

把 CPU 的循环搬进 CUDA 变慢，通常是下面三件事之一或几件叠加：

| 症状 | 根因 | 对应转向 |
| --- | --- | --- |
| 每个线程干一件小事，GPU 忙不起来 | 执行模型：GPU 靠**并发**换吞吐，不是靠单线程快 | 第一次 |
| 越优化越慢，瓶颈在搬数据 | 内存模型：GPU 算得快、搬得慢，**访存**是主战场 | 第二次 |
| 结果偶尔算错，多跑几次就对了 | 编程模型：并行带来**同步**义务，CPU 上不存在 | 第三次 |

**先记住一句话**：CPU 是「少而快地做完一件事」，GPU 是「多而同时地做完很多件事」。
你脑子里的时间单位从「这条指令多久执行完」变成「这一批数据什么时候能全部处理完」。

---

## 二、硬件地图：先知道你在跟什么打交道

### 2.1 两个量级

| | 消费级（RTX 3060 12GB） | 数据中心（H100 SXM5） |
| --- | --- | --- |
| 架构 / compute capability | Ampere，8.6（sm_86） | Hopper，9.0（sm_90） |
| SM 数量 | 28 | 132 |
| CUDA core | 3,584 | 16,896 |
| Tensor Core | 112 | 528（第四代） |
| 显存 | 12 GB GDDR6（192-bit） | 80 GB HBM3（5,120-bit） |
| 显存带宽 | 360 GB/s | 3.35 TB/s |
| L2 缓存 | 3 MB | 50 MB |
| FP32 峰值 | 约 12.7 TFLOPS | 67 TFLOPS |
| BF16 Tensor（稠密） | — | 989 TFLOPS（稀疏 1,979） |

**这张表要横着读一次**：RTX 3060 的 SM 只有 28 个、带宽 360 GB/s；H100 有 132 个 SM、
带宽 3.35 TB/s。

**大模型推理与训练基本只在右边那一档跑** —— 这也是为什么
[本地部署的硬件基线](../../../llm-dev/L1-dev-environment/hardware-baseline/index.md)
那篇说「换显卡的收益远小于加内存」。

### 2.2 SM：GPU 的真正计算单元

一个 SM（Streaming Multiprocessor）里有：

- **若干 CUDA core**（FP32 算术单元）—— 数量因架构而异（上面两档是 128 / SM）；
- **若干 warp 调度器**（每个调度器每周期发射一条 warp 指令）；
- **寄存器文件**（每线程私有，最快的一级存储）；
- **共享内存 / L1 缓存**（同一块物理内存，两种用途，可以按比例切）——
  sm_86 每个 SM 100 KB、每 block 上限 99 KB；sm_90 每个 SM 228 KB、每 block 227 KB；
- **Tensor Core**（矩阵乘累加的专用单元，走张量核心指令，不是普通 CUDA core）；
- 一些**纹理 / 采样**单元（图形与图像处理用）。

**一句话**：SM 是一个「自带缓存与调度器的小型多核处理器」，GPU 就是几十上百个它。

### 2.3 warp：真正的调度单位

CUDA core 是**执行**单元，warp 才是**调度与执行**的单位。

- 一个 warp = **32 个线程**（所有现役 NVIDIA 架构都是 32）；
- 一个 warp 里的 32 个线程**共用一个程序计数器**，同一时刻执行**同一条指令**
  （这就是 SIMT：Single Instruction, Multiple Threads）；
- 32 个线程各自有一个「线程槽」（thread slot），硬件按槽位轮换活跃；
  某几个线程不满足分支条件时，它们**闲置**，但这一条指令仍然要花一个周期。

所以：**warp 内是「锁步执行」，分支不同则各走各的、串行地走**。
一个 32 线程的 warp 里如果有 16 个线程走 if、16 个走 else，这段代码的时间
**不是并行的一半，而是一整个**。这就是 **warp divergence（线程束分歧）**。

**推论**：写 GPU 代码时，思考的单位不是「线程」，是「warp」。
让同一个 warp 里的 32 个线程走**同一条路径**，是性能的第一原则。

64 个线程里恰好 32 个走重分支。把它们集中到一个 warp，再交替分给两个 warp，看看[分歧发生在哪一组](/labs/gpu-systems/#warp)。

### 2.4 三级内存

| 层级 | 容量（数量级） | 谁私有 | 延迟 | 怎么用 |
| --- | --- | --- | --- | --- |
| 寄存器 | 每线程几百个，合计每 SM 几百 KB | 线程私有 | ~1 周期 | 标量中间值；多了会 spill 到本地内存（很慢） |
| 共享内存（shared memory） | 每 SM 100 KB（sm_86）/ 228 KB（sm_90） | block 内共享 | 约 20–30 周期 | 块内做数据交换、 tiling 复用 |
| L2 缓存 | 3 MB（3060）/ 50 MB（H100） | 全卡共享 | 约 200 周期 | 跨 SM 复用、临时缓冲 |
| 显存（HBM / GDDR） | 12 GB / 80 GB | 全卡共享 | 约 400–800 周期 | 权重、KV cache、真正的工作集 |

**这张表就是「GPU 算得快、搬得慢」的来源**：H100 的 BF16 算力是 989 TFLOPS，
显存带宽 3.35 TB/s。**一次访存搬 4 个字节、只做 1 次乘加，访存就赢了**。

这个比值叫**算术强度**（arithmetic intensity）：每搬一字节能做多少次浮点运算。
它决定了你的 kernel 是**计算受限**（compute-bound）还是**访存受限**（memory-bound）。
**这一篇只需要记住结论，第三阶段会教你怎么算、怎么用 ncu 验证。**

### 2.5 NVLink：GPU 之间

H100 之间的 NVLink 4.0 是 900 GB/s。**它比 PCIe 快一个数量级**，这决定了
多卡训练与多机推理的通信代价 —— 也是「集群通信与算力调度」那一阶段的主题。

---

## 三、第一次转向：执行模型

```mermaid
flowchart TD
    Q{"迭代依赖上一步的结果吗"} -->|是| A["前缀累加"]
    Q -->|否| B["逐项向量加"]
    A --> C["分块扫描后合并偏移量"]
    B --> D["每个线程负责一个下标"]
    style Q fill:#164465,color:#fff,stroke:#164465
    style C fill:#d4f5ee,color:#10463e,stroke:#349889
    style D fill:#e0edff,color:#16365d,stroke:#608ac4
```

### 3.1 CPU 与 GPU 的分工

CPU 的设计目标：**让一个复杂任务尽快完成**。少而强的核（8–64 核）、
高主频（3–5 GHz）、深流水线、乱序执行、分支预测、几十 MB 的 L3。
代价是每核的成本高、每核的「并行度」低。

GPU 的设计目标：**让很多简单任务同时完成**。几千个简单的执行单元、
低主频（1.5–2.0 GHz 区间）、没有分支预测（改用 SIMT 与掩码）、
但**每个 SM 都有独立的寄存器与缓存**。

于是两边各有各的擅长：

| 任务特征 | 更适合 |
| --- | --- |
| 分支多、串行依赖重、单条链路长 | CPU |
| 数据量大、算式规整、元素之间独立 | GPU |
| 需要大量随机指针跳转 | CPU（GPU 上叫 uncoalesced access） |
| 需要高单线程响应 | CPU |

### 3.2 延迟隐藏：GPU 靠「多」而不是「快」

CPU 的一次访存延迟（几百周期）靠**乱序执行 + 多级缓存 + 预取**来掩盖：
在等待的间隙执行别的指令。

GPU 不用这招。它用**并发**：一个 SM 上同时驻留多个 warp
（sm_86 每 SM 最多 1,536 线程 = 48 个 warp；sm_90 是 2,048 线程 = 64 个 warp），
一个 warp 在等访存时，调度器发射另一个 warp 的指令。

**这带来一个反直觉的结论**：GPU 上「线程数太少」比「线程数太多」更糟。
只有 1 个 warp 驻留时，访存延迟完全暴露；驻留 8 个以上 warp，延迟基本被盖住。

**所以 GPU 性能的第一杠杆是并行度，不是单线程优化** —— 这是第一次转向的核心。

### 3.3 一次具体的对照

假设你要给 1 亿个 float 数组求和：

- **CPU**：单线程约 1 秒量级（内存带宽约 20–50 GB/s 量级，实际还受单核带宽限制）；
- **GPU 朴素写法**：每个线程一个元素 + 原子加，慢（原子冲突 + 未合并访存）；
- **GPU 正确写法**：分块归约，**访存合并**，带宽打满。

RTX 3060 的 360 GB/s vs CPU 单核实际的十几 GB/s，**差一个数量级**；
H100 的 3.35 TB/s 又是另一个数量级。

**关键不在「算得快」，在「把数据搬得够快、搬得够满」**。

---

## 四、第二次转向：内存模型

### 4.1 CPU 上你不需要知道的事

在 CPU 上写代码，你几乎从不操心「这个数组在哪一级缓存里」——缓存是透明的，
而且硬件会替你做**预取**（看到顺序访问就提前搬到缓存）。

GPU 上不行：

- **访存要合并（coalesced）**。硬件把一个 warp 的 32 个线程的访存请求
  打包成若干次「事务」。如果 32 个线程访问**连续地址**，打包成一两次事务；
  如果访问**相隔很远**的地址（典型是指针追逐），打包成 32 次事务 ——
  **有效带宽掉到 1/32**。
- **预取不可用**（对全局内存基本无效）。
- **缓存很小**（H100 的 L2 是 50 MB，模型权重动辄几十 GB）。
- **延迟高**（HBM 延迟约 400–800 周期，比 L2 高一个量级）。

### 4.2 三个必须改掉的写法

```c
// CPU 习惯：每个线程走一步，数据来自哪算哪
for (i = thread_id; i < n; i += stride) {
    out[i] = in[i] * 2.0f;    // in[i] 相隔 stride，stride 大了就不合并
}

// GPU 习惯：一个 warp 的 32 个线程访问连续的 128 字节
for (base = blockIdx.x * blockDim.x * 4; base < n; base += gridDim.x * blockDim.x * 4) {
    for (j = 0; j < 4; ++j) {                     // 一次处理 4 段连续区间
        int i = base + threadIdx.x + j * blockDim.x;   // 相邻线程 → 相邻地址
        if (i < n) out[i] = in[i] * 2.0f;
    }
}
```

第二段里，相邻线程访问相邻地址 —— 一个 warp 的 32 个 float 就是 128 字节，
正好是**一个**内存事务的宽度。这就是「合并访存」的全部含义。

### 4.3 一个能背下来的判据

**每读一个字节，你做了几次浮点运算？**

- 一次左右 → **访存受限**。优化方向：减少搬运（融合、压缩、复用），
  而不是加算力。
- 几十次以上 → **计算受限**。优化方向：提高计算单元利用率
  （Tensor Core、减少分支、用上更快的数学路径）。

大模型的 decode 阶段是典型的**访存受限**：每生成一个 token，
要把**整个模型的权重**从显存读一遍，只做一次矩阵向量乘法。
所以推理优化的主战场是**量化**（把权重从 2 字节压到 1 字节甚至 0.5 字节，
直接砍掉要搬的字节数），而不是加算力。
**这一条在「推理优化与调度」那一阶段会展开成完整的方法论。**

---

## 五、第三次转向：编程模型

### 5.1 三级层次

CUDA 的执行层次固定是三层：

```
grid（网格）           ← 一次启动的所有 block
 └─ block（线程块）     ← 同一 SM 上协作的一组线程，能用共享内存
     └─ thread（线程）  ← gridDim.x × gridDim.y × gridDim.z 个
```

对应三个内置变量：

| 变量 | 读出来是什么 | 典型用法 |
| --- | --- | --- |
| `threadIdx.x/y/z` | 本线程在 block 内的下标（0..blockDim.x-1） | 计算「我负责哪个元素」 |
| `blockIdx.x/y/z` | 本 block 在 grid 内的下标 | 计算「我负责哪一段数据」 |
| `blockDim.x/y/z` | 每 block 的线程数 | 算全局步长 |
| `gridDim.x/y/z` | 每 grid 的 block 数 | 同上 |

**经典的一维索引式**（记住这一条就够用了）：

```c
int i = blockIdx.x * blockDim.x + threadIdx.x;   // 全局唯一编号
if (i < n) out[i] = in[i] * 2.0f;                // 越界检查不能少
```

`blockDim.x` 通常取 128 或 256；`gridDim.x` 取 `ceil(n / blockDim.x)`，
或者取一个固定的、与 SM 数量相关的**倍数**（让每个 SM 都有活干）。

### 5.2 同步：CPU 上不存在的那份义务

CPU 多线程靠锁；GPU 上有一套更轻的机制，但**义务是实打实的**：

| 机制 | 作用范围 | 代价 |
| --- | --- | --- |
| warp 内隐式同步 | 同一 warp 的 32 个线程 | 免费（但也是**陷阱**：warp 内不能假设同步） |
| `__syncthreads()` | 同一个 block 的所有线程 | 需要该 block 的所有线程都到达，否则**死锁或 UB** |
| `__threadfence()` | 内存序 | 保证写对全局内存可见，昂贵 |
| 原子操作（`atomicAdd` 等） | 全卡 | 正确但**串行化**，慎用 |

**warp 内隐式同步是最容易踩的坑**：同一 warp 的线程走 `if` 分支时，
只有走到这个分支的那些线程执行它 —— 它们之间是同步的，但**不同分支之间没有同步**。
于是「读别人写的 shared memory」在某些 warp 里成立、在某些 warp 里不成立，
**结果偶尔算错、重跑又对了**。

> **本文不展开同步与竞态的完整规则** —— 那是第二阶段的内容（写归约 kernel 时
> 会正面撞上 `__syncthreads` 两侧的竞态）。这里只需要记住：**GPU 上并行 = 多一份同步义务。**

### 5.3 CPU 上没有的第四种开销：启动开销

一次 kernel 启动不是免费的：驱动要把参数交给 GPU、调度器要选 SM、
要等前面的 kernel 完成。**一次启动的开销大约在几微秒量级**。

后果：**启动次数比总计算量更值钱**。

- 一万次 0.1 微秒的 kernel = 一万次启动开销 dominate；
- PyTorch 里一个普通算子（add、matmul）背后是几十到上百次 kernel 启动。

这就是 **CUDA Graph** 存在的理由：把一串固定形状的 kernel 启动打包成一张图，
一次提交。vLLM 的 CUDA Graph 捕获、PyTorch 的 `torch.compile` 模式，
都在解决同一个问题。

---

## 六、GPU 不适用的六种情形

诚实地说，这一条比上面所有内容加起来更省你的时间：

1. **数据量小**。GPU 的启动开销与传输开销可能超过计算本身。
   经验阈值：**要处理的数据至少到万级、且能批量**，否则先在 CPU 上跑。
2. **强串行依赖**。每一步依赖上一步的结果（比如逐个递推的 DP、
   串行解析），并行化不了。
3. **分支密集**。warp divergence 让 GPU 在分支多时可能比 CPU 还慢。
4. **指针追逐 / 随机访存**。链表、稀疏图的邻接表跳转，访存无法合并。
5. **小矩阵 / 小 batch 的 GEMM**。GPU 赢在**大**矩阵的并行度，
   小矩阵上 cuBLAS 的 kernel 选择与启动开销会吃掉优势。
6. **延迟敏感的单次调用**。GPU 的启动 + 传输 + 计算叠加，
   端到端可能比 CPU 高几十到几百微秒。

**判断方法**：先问「这段计算的数据能不能一次性摊平成规整的数组」，
再问「数据量够不够填满 SM」。两个都是「是」，GPU 才可能赢。

---

## 七、一条七步的迁移路径

**不要一上来就写 kernel**。按这个顺序走，每一步都能独立验证：

| 步 | 做什么 | 怎么验证 |
| --- | --- | --- |
| 1 | **在 CPU 上写对** | 单元测试、随机输入、已知答案 |
| 2 | **量 CPU 基线** | 吞吐、延迟、访存量；**没有基线就没有优化** |
| 3 | **判断该不该上 GPU** | 用第六节那六条逐条排除 |
| 4 | **找现成库** | cuBLAS / cuDNN / CUTLASS / Triton / PyTorch 原生算子 —— **能用库就别手写** |
| 5 | **手写最朴素的 kernel** | 一维索引 + 越界检查，先求对 |
| 6 | **第一次量** | nsys 看时间线，ncu 看是访存受限还是计算受限 |
| 7 | **按瓶颈优化** | 访存受限 → 合并访存、融合、复用；计算受限 → Tensor Core、减少分支 |

第 4 步经常被跳过，于是人们花两周手写了一个比 cuBLAS 慢三倍的东西。
**能用库就用库；手写是为了理解机制，或者库里没有你要的那一个。**

---

## 八、六个最常见的新手错误

| 错误 | 后果 | 正确做法 |
| --- | --- | --- |
| 一个线程处理一个元素，元素之间靠 `stride` 跳跃 | 访存不合并，带宽浪费几十倍 | 相邻线程处理相邻地址 |
| 忘了越界检查 | 越界写 → 段错误或**静默算错** | `if (i < n)`，别指望运气 |
| 大量 `atomicAdd` | 同地址冲突串行化，比串行还慢 | 先在 block 内归约，再一次原子加 |
| grid 大小随手写 | SM 闲着，或线程数不够掩盖延迟 | grid 至少是 SM 数的整数倍 |
| 在 warp 内假设同步 | **结果偶尔错**，最难查的一类 bug | 只有 `__syncthreads()` 才提供 block 级同步 |
| 用 CPU 的直觉写分支 | warp divergence，实际一整个 warp 走两边 | 按 warp 对齐地分派数据 |

---

## 九、自测

1. 为什么 GPU 上「线程数太少」比「线程数太多」更糟？（答案方向：延迟隐藏）
2. 一个 warp 里 32 个线程，一半走 if、一半走 else，这段代码耗时是原来的几倍？
3. 你的 kernel 算术强度是 2 FLOP/byte，是访存受限还是计算受限？优化方向是什么？
4. `blockDim.x` 取 256、`gridDim.x` 取 1000，够不够把一张 132 个 SM 的卡喂饱？
5. 一个 1000 个元素的数组适合搬上 GPU 吗？为什么？
6. `__syncthreads()` 和 warp 内隐式同步差在哪？后者为什么会咬人？

---

## 十、边界与未核实项

- **本文没有在 GPU 上跑过 benchmark**。所有性能表述都写成**机制与量级**，
  不写成实测数值。具体到你手上的卡，差距可能很大 —— 请自己量。
- **硬件数字取自 NVIDIA 官方规格页**（核对时间 2026-12-06）：
  RTX 3060 12GB 的 CUDA core 数、显存位宽、compute capability，
  H100 SXM5 的 SM 数、Tensor Core 数、显存容量与带宽、L2 容量、BF16 稠密算力。
- **共享内存的容量上限随架构变**（sm_86 每 SM 100 KB、每 block 99 KB；
  sm_90 每 SM 228 KB、每 block 227 KB；静态分配每 block 默认 48 KB，
  超过要用动态共享内存 + `cudaFuncSetAttribute` 显式开启）。
  本文只给结论，**具体数字请查你自己那代架构的官方表**。
- **「每 SM 最多驻留多少 warp」是占用率（occupancy）的上限**，不是建议值 ——
  实际值取决于你的 kernel 用了多少寄存器与多少共享内存。
  占用率怎么算、怎么调，见第三阶段。
- **Tensor Core 的具体吞吐随架构与精度变**（H100 的 BF16 稠密是 989 TFLOPS、
  FP8 稠密 1,979 TFLOPS）。本文不展开各代差异 —— 那属于深挖篇的范围。

---

## 参考资料

本文涉及的硬件规格与编程模型，取自以下官方来源（核对时间：2026-12-06）：

| 事实 | 出处 |
| --- | --- |
| RTX 3060 12GB 的 CUDA core 数（3,584）、compute capability 8.6、显存 12 GB GDDR6 / 192-bit、核心与显存频率、TGP | [NVIDIA GeForce RTX 3060 系列官方页](https://www.nvidia.com/zh-cn/geforce/graphics-cards/30-series/rtx-3060-ti) |
| RTX 3060 的 SM 数（28）与显存带宽 360 GB/s（官方页未直接列出，此处按 15 Gbps × 192-bit 推导） | [GPU Ark — GeForce RTX 3060 12 GB 规格](https://gpuark.com/en/gpu/kfa2-rtx-3060-1-click-oc) |
| H100 SXM5 的 SM 数（132）、CUDA core（16,896）、Tensor Core（528）、80 GB HBM3 / 5,120-bit、3.35 TB/s、L2 50 MB、BF16 稠密 989 TFLOPS、NVLink 900 GB/s、FP32 67 TFLOPS | [NVIDIA H100 产品页规格表](https://www.nvidia.com/zh-tw/data-center/h100)、[NVIDIA H100 Tensor Core GPU Datasheet](https://www.nvidia.com/en-us/data-center/h100/) |
| SIMT 执行模型、warp 为调度单位、warp 内隐式同步与分支发散的行为；`__syncthreads()` 的语义与「所有线程必须到达」的要求；线程索引变量（`threadIdx` / `blockIdx` / `blockDim` / `gridDim`） | [CUDA C++ Programming Guide — §4.1 SIMT、§4.2 线程层次、§7 同步](https://docs.nvidia.com/cuda/cuda-programming-guide/index.html) |
| 访存合并（coalesced access）的定义与效果；`__syncthreads` 与 `__threadfence` 的区别；warp 内 shuffle 函数 `__shfl_*_sync` | 同上，§4.3 内存合并访问、§7.5 warp 级原语 |
| 每种 compute capability 的每 SM 共享内存、每 block 上限、每 SM 最大线程数与最大 warp 数（sm_80：164/163 KB、2048 线程、64 warp；sm_86：100/99 KB、1536 线程、48 warp；sm_90：228/227 KB、2048 线程、64 warp）；静态共享内存每 block 48 KB 默认上限与动态共享内存的 `cudaFuncSetAttribute` 开启方式；每 block 最大 1,024 线程、每线程最大 255 个寄存器 | [CUDA C++ Programming Guide — Technical Specifications per Compute Capability](https://docs.nvidia.com/cuda/cuda-programming-guide/index.html#technical-specifications-per-compute-capability) |
| CUDA Graph 用于把一串 kernel 启动打包提交，降低启动开销 | [CUDA C++ Programming Guide — CUDA Graphs](https://docs.nvidia.com/cuda/cuda-programming-guide/index.html#cuda-graphs) |
| PyTorch 的 `torch.compile` 编译与图捕获机制 | [PyTorch — torch.compile 文档](https://pytorch.org/docs/stable/generated/torch.compile.html) |
| vLLM 使用 CUDA Graph 捕获解码阶段以降低启动开销 | [vLLM 文档 — CUDA Graph](https://docs.vllm.ai/) |
| 本文提到的本地硬件基线（显存账 / 内存账 / 系统账）与「换显卡收益小于加内存」的判断 | [本地部署的硬件基线](../../../llm-dev/L1-dev-environment/hardware-baseline/index.md) |
