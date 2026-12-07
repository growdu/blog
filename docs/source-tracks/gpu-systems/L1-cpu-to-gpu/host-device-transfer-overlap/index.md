---
description: "数据搬运比计算慢多少、为什么 pageable 内存让 cudaMemcpyAsync 变同步、pinned 内存怎么开、双缓冲与流怎么把拷贝藏进计算、DataLoader 该怎么配、统一内存什么时候别用。"
---

# 主机与设备之间的数据搬运：为什么你的 kernel 在等 PCIe

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。这篇是「算力与系统」赛道 L1 阶段的进阶文：起步文讲的是「三次思维转向」，这篇讲「生产里会卡在哪、拿什么抓手解决」—— 带宽差多少个量级、pageable 内存为什么让 `cudaMemcpyAsync` 悄悄变同步、pinned 内存的机制与代价、双缓冲与流怎么把拷贝藏进计算、DataLoader 的三个旋钮、统一内存与 zero-copy 的取舍，最后给一张排查清单。异步语义取自 CUDA Runtime API 的「API synchronization behavior」文档；**本文没有在具体机型上实测**，带宽是官方规格、百分比是按规格算的量级，核对时间 2026-12-07。 | 2026-12-07 |

> 本文是「算力与系统」赛道 L1 阶段的进阶文。同阶段：
>
> - [从 CPU 到 GPU：并行思维的三次转向](../cpu-to-gpu-paradigm/index.md) —— 起步文
> - **主机与设备之间的数据搬运：为什么你的 kernel 在等 PCIe** —— **本文**
>
> 相邻阶段：
>
> - [写你的第一个 CUDA kernel：从向量加到分块归约](../../L2-cuda-kernel/first-cuda-kernel/index.md) —— 下一个阶段

起步文里有一句话：GPU 靠「多」而不是「快」来隐藏延迟。

那句话讲的是片上 —— SM 靠 warp 切换把访存延迟藏起来。

但有一类延迟 SM 藏不住：**数据还在主机内存里**。
SM 再多也没有用，因为数据根本还没到芯片上。

这篇只讲这一件事：从主机内存到显存这一段路有多窄、
什么情况下你以为在异步搬运其实在同步、怎么让这一段和计算重叠。

---

## 一、先把带宽的账摆出来

### 1.1 三条路的带宽不是一个量级

| 通路 | 典型带宽 | 口径 |
| --- | --- | --- |
| PCIe 3.0 x16 | 约 16 GB/s | 单向 |
| PCIe 4.0 x16 | 约 32 GB/s | 单向 |
| PCIe 5.0 x16 | 约 64 GB/s | 单向 |
| NVLink 3.0（A100） | 600 GB/s | 双向聚合 |
| NVLink 4.0（H100 SXM） | 900 GB/s | 双向聚合 |
| NVLink 5.0（Blackwell） | 1.8 TB/s | 双向聚合 |
| HBM（A100 / H100） | 约 1.5 TB/s / 约 3.35 TB/s | 显存内部 |

**两个读表的坑：**

- **NVLink 的数是双向聚合。** NVIDIA 官方就是这么标的。
  要算单方向得减半（H100 约 450 GB/s/方向）。做对比时口径必须对齐。
- **NVLink 走不走得通取决于机型。** H100 NVL（PCIe 版）只有 600 GB/s，
  不是 SXM5 的 900 GB/s。买卡前对一遍 SKU。

### 1.2 差多少

拿 PCIe 5.0 x16 的 64 GB/s 去比 H100 的 3.35 TB/s：

```
3350 / 64 ≈ 52 倍
```

**显存内部比 PCIe 快五十倍量级。**

这意味着：一次从主机读一个 1 GB 的张量，
在 H100 内部顺序扫一遍只要约 0.3 ms，走 PCIe 传一遍要约 16 ms。

**所以「计算/搬运」的比值决定一切。**
算一个只扫一遍的 kernel，搬运时间就是总时间；算一个复用一百次的 kernel，
搬运可以忽略。起步文里那条「GPU 不适用的六种情形」，根子都在这个比值上。

---

## 二、为什么你的 `cudaMemcpyAsync` 其实在同步

这是本篇最重要的一节。

### 2.1 名字里的 Async 是有条件的

CUDA Runtime API 文档的「API synchronization behavior」一节写得很直白：

> For transfers from pageable host memory to device memory, a stream sync is performed
> before the copy is initiated. The function will return once the pageable buffer has
> been copied to the staging memory for DMA transfer to device memory, but the DMA
> may not have completed.

对 `cudaMemcpyAsync`：

> Device to/from pageable host memory transfers "might be synchronous with respect to the host."
> If pageable memory must first be staged to pinned memory, the driver may synchronize
> with the stream and stage the copy into pinned memory. For all other transfers,
> the function should be fully asynchronous.

翻译成一句话：**只要主机内存是 pageable 的，驱动就可能先同步 stream，
把数据拷进一块内部的 pinned staging buffer，再发起 DMA。**

同步的那一下，把前面排着的 kernel 全等完了 —— 你精心排的重叠没了。

### 2.2 为什么会这样：GPU 只能 DMA 到物理页

拷贝引擎拿到的是一份描述符（源地址、目的地址、长度、方向），
它没法对 pageable 的用户页做缺页处理。IOMMU 也救不了。

所以只有两条路：

1. **把页钉住**，拿到物理地址；
2. **拷进驱动自己管的 pinned 缓冲**，再 DMA 过去。

驱动选的是第 2 条。于是数据在主机内存里走三趟：
CPU 读用户缓冲 → CPU 写 staging → 拷贝引擎读 staging。

**D2H 的 pageable 更糟** —— 文档写明要等拷贝**完成**才返回，
连 staging 拷回用户缓冲那一步都算在里面。

### 2.3 一个小例外

很小的 H2D 拷贝事实上是异步的：驱动直接把源数据拷进硬件命令缓冲。

但这只是「小」的副作用，不能当成设计依据。
固定开销的量级在第三方实测里是 1.5–3.3 µs 量级（**单一来源，不是官方口径**），
超过这个尺寸就必须走 pinned。

### 2.4 结论

| 主机内存 | H2D | D2H |
| --- | --- | --- |
| pageable | 可能同步（走 staging） | **完成才返回** |
| pinned | 异步 | 异步 |

**「异步」的三个前提**：pinned 主机内存、非默认 stream、
以及方向是 H2D 或 D2D。三条缺一条就要打折扣。

---

## 三、pinned 内存：怎么开，代价是什么

### 3.1 怎么开

```cuda
float *h;
cudaHostAlloc(&h, N * sizeof(float), cudaHostAllocDefault);
// 用完
cudaFreeHost(h);
```

`cudaMallocHost` 是等价的旧接口。

三个常用的 flag：

| flag | 作用 |
| --- | --- |
| `cudaHostAllocDefault` | 普通页锁定内存 |
| `cudaHostAllocPortable` | 多 context 下都能用（多卡时需要） |
| `cudaHostAllocWriteCombined` | 只写不读场景更快；读会极慢 |

**WriteCombined 是个坑**：它绕过 CPU cache，
CPU 侧写快、读极慢。只用在「CPU 只写、GPU 只读」的地方。

### 3.2 代价

pinned 内存不是免费的：

- **分配慢**：要进内核把页钉住，比 `malloc` 贵几个数量级；
- **不能换出**：页锁定，操作系统没法 swap，物理内存被长期占住；
- **是稀缺资源**：钉太多会让系统整体抖动。

**做法**：启动时分配一次、循环复用。不要在训练循环里反复 `cudaHostAlloc`。

---

## 四、双缓冲：把拷贝藏进计算

### 4.1 前提：流不能互相阻塞

默认 stream（legacy stream 0）会和其他 stream 隐式同步 —— 是个全局栅栏。

要真重叠，用 `cudaStreamCreateWithFlags(&s, cudaStreamNonBlocking)` 建流，
或者编译时加 `--default-stream per-thread`。

### 4.2 双缓冲的骨架

把一个 batch 切成 K 段，每段走「H2D → kernel → D2H」，
让相邻两段分别占两条流：

```
时间 →
流0: [H2D 段0][kernel 段0][D2H 段0]        [H2D 段2][kernel 段2][D2H 段2]
流1:         [H2D 段1][kernel 段1][D2H 段1]        [H2D 段3][kernel 段3][D2H 段3]
```

用 `cudaEventRecord` / `cudaStreamWaitEvent` 保证：
- 下一段的 H2D 必须等这一段的 H2D 用完那块 pinned 缓冲；
- kernel 必须等自己的 H2D 完成。

用两个 pinned 缓冲轮换（真正的「双缓冲」），
配合 `cudaStreamQuery` 在 CPU 侧轮询，能做到搬运与计算基本全覆盖。

### 4.3 什么时候重叠没用

- **kernel 已经占满 GPU**：拷贝引擎和 SM 抢的是不同的资源，
  但如果 kernel 本身已经算满，拷贝只能藏进它本来就有的空隙里；
- **搬运占比本来就小**：先算占比，再决定值不值得引入流的复杂度；
- **只有一条流**：一条流里 H2D、kernel、D2H 是串行的，重叠不起来。

**判据**：用 nsys 看时间线。如果拷贝和 kernel 在时间轴上不重叠，
先查 pinned，再查 stream，最后才改代码。

---

## 五、框架层：DataLoader 的三个旋钮

PyTorch 训练循环里，同一件事换了个名字：

| 旋钮 | 作用 |
| --- | --- |
| `pin_memory=True` | worker 把 batch 放进 pinned 内存 |
| `num_workers>0` + `prefetch_factor` | 后台进程提前备好若干个 batch |
| `.to(device, non_blocking=True)` | 发起异步 H2D，不阻塞主线程 |

**三个常见错配：**

1. **`non_blocking=True` 但没开 `pin_memory`** —— 走回 pageable 的 staging 路径，
   异步是假的。开了 `non_blocking` 反而让人以为已经优化过了。
2. **开完就释放张量** —— 异步拷贝还没完成就把 pinned 内存 free 了。
   跨流复用缓冲时用 `record_stream()`，或者干脆别提前释放。
3. **只调 `num_workers` 不看 CPU** —— worker 抢的是 CPU 和内存带宽，
   开太多反而让 H2D 更慢。

**排查顺序**：先确认 `pin_memory=True` 生效（看 nsys 里 H2D 的耗时），
再看 `num_workers` 够不够（看 `nvidia-smi` 的 GPU 利用率有没有周期性掉到 0），
最后才动 prefetch。

---

## 六、统一内存与 zero-copy：什么时候别用

### 6.1 统一内存

`cudaMallocManaged` 分配的内存主机和设备都能直接访问。

**机制**：页可以在主机和设备之间迁移。首次访问触发缺页，驱动把页搬过去。

**代价**：**第一次触碰很贵**，而且是按页迁移 —— 访问模式不对就是反复搬运。

**用它的情况**：数据结构复杂、访问顺序不好预测（稀疏、图遍历）。

**要配的动作**：
- `cudaMemPrefetchAsync` 把数据提前搬到位；
- `cudaMemAdvise`（如 `cudaMemAdviseSetPreferredLocation`）告诉驱动常驻哪边。

**别用它的情况**：访问模式是明确的、规则的 —— 那就老老实实
pinned + `cudaMemcpyAsync`，可控可测。

### 6.2 zero-copy（mapped）

`cudaHostAllocMapped` 分配的 pinned 内存，kernel 能直接读写，
**不走拷贝**。

**听起来更好，其实是把 PCIe 延迟搬进 kernel 里**：
kernel 每读一个字节都要过 PCIe。带宽还是那条 64 GB/s，
而且完全没有缓存友好的批量访问。

**只在一种情况下划算**：数据很大、**每块只读一次**、且 kernel 计算量足够摊薄。
比如一次性的流式处理。

---

## 七、排查清单

GPU 利用率上不去时，按这个顺序查：

1. **看时间线**：nsys 跑一个 step，看 H2D、kernel、D2H 是否重叠。
2. **查 pinned**：主机缓冲是不是 pinned 的？异步是不是真的？
3. **查 stream**：是不是只有默认流？有没有隐式同步？
4. **算占比**：搬运占 step 时间的百分之几？低于 10% 就别改搬运了。
5. **查 CPU 侧**：`num_workers` 够不够？dataloader 是不是瓶颈？
6. **查容量**：pinned 内存分配了多少？有没有在循环里反复分配？
7. **确认口径**：带宽对比时，NVLink 的双向聚合数和 PCIe 的单向数别混。

**一句话判据**：搬运占比高 → 先 pinned，再多流，最后才考虑改算法。

---

## 八、边界与未核实项

- **本文没有在具体机型上实测**。带宽表是官方规格，实际达成率受
  主板、驱动、拓扑、NUMA 绑定影响。
- **NVLink 的数是双向聚合，PCIe 的数是单向**。做对比前先统一口径。
- **NVLink 带宽随 SKU 变**：H100 SXM 是 900 GB/s，H100 NVL 只有 600 GB/s。
  本文只列了典型值，**以具体 SKU 的官方规格为准**。
- **HBM 带宽同代内也分版本**（A100 40GB 与 80GB 不同），
  本文给的是量级，不是某个 SKU 的准确值。
- **小拷贝的固定开销（1.5–3.3 µs）是第三方实测的单一来源**，
  不是 NVIDIA 官方口径，换机型就变。
- **驱动行为是「可能」不是「一定」**：文档用词是 "may synchronize"，
  不同驱动版本的表现可能不同。**以当前 CUDA 版本的 API 文档为准**。
- **本文没有讲**：多卡之间的搬运（那是 L6）、RDMA / GPUDirect、
  显存不够时的 offload 策略。

---

## 九、参考资料

| 事实 | 出处 |
| --- | --- |
| pageable 主机内存会让 `cudaMemcpy` / `cudaMemcpyAsync` 走 staging 并同步 stream；D2H pageable 完成才返回；pinned + 非默认流才真异步 | [CUDA Runtime API — API synchronization behavior](https://docs.nvidia.com/cuda/archive/12.1.0/cuda-runtime-api/api-sync-behavior.html) |
| 拷贝引擎不能对 pageable 页做缺页处理；pageable 路径要经过驱动自管的 pinned staging 缓冲；小 H2D 拷贝直接进硬件命令缓冲、固定开销 1.5–3.3 µs | [The CUDA Handbook — Asynchronous Memcpy](https://www.cudahandbook.com/book/ch6/asynchronous-memcpy)、[Pinned Host Memory and Why Pageable Transfers Cannot Be Asynchronous](https://mercemay.com/articles/gpu-computing/heterogeneous-systems/pinned-host-memory-and-asynchronous-transfers) |
| 在 CUDA C/C++ 里用流与事件重叠数据传输与计算 | [How to Overlap Data Transfers in CUDA C/C++（NVIDIA 开发者博客）](https://developer.nvidia.com/zh-cn/blog/?p=432) |
| NVLink 各代带宽（A100 600 GB/s、H100 SXM 900 GB/s、Blackwell 1.8 TB/s）与 PCIe 各代 x16 带宽；双向聚合口径与 SKU 差异 | [NVLink 与 NVSwitch：机内的 GPU 高速网](https://netpath.wutz.dev/learn/hpc/nvlink)、[NVLink and NVSwitch](https://www.gpupartner.com/reference/nvlink-and-nvswitch) |
| 起步文讲的三级内存、执行模型与「GPU 不适用的六种情形」 | [从 CPU 到 GPU：并行思维的三次转向](../cpu-to-gpu-paradigm/index.md) |
