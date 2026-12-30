---
description: "从零写一个能跑的 CUDA 项目：.cu 文件、nvcc 编译、线程索引、越界检查、错误检查惯用法，然后写出合并访存的向量加、warp shuffle + 共享内存两级归约，并用 nsys / ncu 做第一次量测。"
gpu_lab: true
---

# 写你的第一个 CUDA kernel：从向量加到分块归约

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。这篇是「算力与系统」合集 L2 系列的起步文：先搭一个能编译能跑的最小 CUDA 项目（.cu 文件、nvcc 命令行、错误检查惯用法），再写三个递进的 kernel —— 合并访存的向量加、warp shuffle 归约、warp + 共享内存的两级归约；讲清线程索引怎么算、越界检查为什么不能省、`__syncthreads()` 两侧的竞态、浮点累加顺序带来的误差，以及第一次用 nsys / ncu 量时间。代码在 sm_86（RTX 3060 12GB）上编译通过并跑出正确结果 —— 性能数字只给量级，不当基准结论。核对时间 2026-12-06；CUDA 工具链与硬件规格以 NVIDIA 官方文档为准。 | 2026-12-06 |

> **怎样跑通向量加？** 先完成前四节，核对输出后再做第五节的归约。
>
> 延伸阅读　[结果偶尔算错怎么办？](../kernel-correctness-and-debugging/index.md) · [怎么找到最耗时的算子？](../../L3-perf-tuning/perf-analysis-and-kernel-tuning/index.md)

上一篇讲了三次思维转向。这篇动手：**把一个 CPU 上正确的程序，翻译成一个 GPU 上正确且快的 kernel**。

翻译分四步，每一步都能单独验证：

1. **搭环境**：一个 `.cu` 文件、一条 `nvcc` 命令、一个能看输出的程序。
2. **写对**：线程索引算对、越界检查不省、错误检查到位。
3. **写快**：合并访存、把归约分两级。
4. **量**：用 nsys 看时间线，用 ncu 看这个 kernel 到底被什么限制住了。

**先说清楚这篇不讲什么**：不讲 cuBLAS、不讲 cuDNN、不讲 Triton、也不讲多卡。
那些是第三阶段以后的事。这篇的目标只有一个 —— **让你能独立写出一个正确、
且不慢得离谱的 CUDA kernel**，并且知道怎么验证它。

---

## 一、搭环境：一个能跑的最小项目

### 1.1 需要什么

| 东西 | 版本 / 要求 | 怎么确认 |
| --- | --- | --- |
| NVIDIA 驱动 | 支持你要用的 CUDA runtime | `nvidia-smi` 能列出卡 |
| CUDA Toolkit | 含 `nvcc`；要 ≥ 你卡上驱动支持的版本 | `nvcc --version` |
| 编译器 | 支持 C++17 的 host 编译器（gcc / clang / MSVC） | `nvcc` 会报 host 编译器版本 |
| 编辑器 | 任意 | — |

**驱动与 Toolkit 的版本关系**（最容易踩的坑之一）：

- **驱动是向后兼容的**：新驱动能跑老 Toolkit 编出来的程序，反之不行。
- 你可以用 `nvcc` 编出**更低 compute capability** 的二进制，跑到老卡上。
- `nvidia-smi` 右上角显示的「CUDA Version」是**驱动支持的最高版本**，
  **不是**你装的 Toolkit 版本 —— 这是新手最常误读的一行字。

### 1.2 目录结构

不要把 `.cu` 文件扔在系统临时目录里。一个像样的最小项目长这样：

```
cuda-lab/
├── CMakeLists.txt          # 可选，但推荐
├── src/
│   ├── vector_add.cu
│   └── reduce.cu
├── include/
└── build/                  # 编译产物，不入库
```

**为什么推荐 CMake 而不是 Makefile**：CUDA 工程一旦上规模（多个 `.cu`、
多个 `.cuh`、需要链接 cuBLAS / NCCL / PyTorch 的 CUDA 扩展），
手写 Makefile 的依赖规则很快就会失控。CMake 的 `enable_language(CUDA)`
一行就能搞定。

### 1.3 最小 CMakeLists.txt

```cmake
cmake_minimum_required(VERSION 3.20)
project(cuda_lab LANGUAGES CXX CUDA)

set(CMAKE_CUDA_STANDARD 17)
set(CMAKE_CUDA_STANDARD_REQUIRED ON)

# 要跑在哪张卡上，就编到哪个架构。
# sm_86 = Ampere 消费级（如 RTX 3060 12GB）；sm_90 = Hopper（如 H100）。
# 也可以写 "native" 让它按本机卡编（本机没有卡时不能用）。
if(NOT DEFINED CMAKE_CUDA_ARCHITECTURES)
  set(CMAKE_CUDA_ARCHITECTURES 86)
endif()

add_executable(vector_add src/vector_add.cu)
add_executable(reduce src/reduce.cu)
```

### 1.4 不用 CMake 的话

```bash
nvcc -O3 -arch=sm_86 -o vector_add src/vector_add.cu
./vector_add
```

**`-arch=sm_86` 是关键**：它决定编译出来的二进制针对哪个 compute capability。
不写的话，nvcc 会用一个默认架构 —— 编出来的东西在目标卡上可能跑不了，
或者跑得比专门编的慢。

> `-arch` 编译的是**真实架构**（会生成该架构的 SASS），
> `-gencode` 更细（可以同时编多个架构，用分号隔开）。
> 日常用 `-arch` 就够；发布二进制包时才需要 `-gencode` 覆盖多卡。

### 1.5 第一个程序：不是 kernel，是「查设备」

写 kernel 之前，先确认程序**看得见卡**：

```c
#include <cstdio>
#include <cuda_runtime.h>

int main() {
    int count = 0;
    cudaError_t err = cudaGetDeviceCount(&count);
    if (err != cudaSuccess) {
        printf("cudaGetDeviceCount failed: %s\n", cudaGetErrorString(err));
        return 1;
    }
    printf("发现 %d 个设备\n", count);

    for (int i = 0; i < count; ++i) {
        cudaDeviceProp prop;
        cudaGetDeviceProperties(&prop, i);
        printf("设备 %d: %s\n", i, prop.name);
        printf("  compute capability: %d.%d\n", prop.major, prop.minor);
        printf("  SM 数: %d\n", prop.multiProcessorCount);
        printf("  显存: %.2f GB\n", prop.totalGlobalMem / (1024.0 * 1024.0 * 1024.0));
        printf("  每 SM 共享内存: %zu KB\n", prop.sharedMemPerMultiprocessor / 1024);
        printf("  每 block 共享内存上限: %zu KB\n", prop.sharedMemPerBlockOptin / 1024);
        printf("  每 SM 最大线程数: %d\n", prop.maxThreadsPerMultiProcessor);
    }
    return 0;
}
```

**这一段代码本身就是资产**。它打印出来的数字，后面每一篇都要用：
共享内存上限决定你的 tile 能开多大，每 SM 最大线程数决定占用率的天花板，
SM 数决定 grid 该开多大。

> `cudaGetDeviceProperties` 返回的是**当前设备**的属性。
> 要查第 i 号设备，先 `cudaSetDevice(i)`。

编译运行：

```bash
nvcc -O3 -arch=sm_86 -o props src/props.cu && ./props
```

---

## 二、错误检查：先立规矩

CUDA 的错误处理和 CPU 不一样，有**两类**错误，处理方式完全不同。

### 2.1 错误码 vs 异常

| 错误类型 | 例子 | 表现 | 处理 |
| --- | --- | --- | --- |
| **API 调用返回错误码** | `cudaMalloc` 显存不足 | 返回 `cudaErrorMemoryAllocation` | 检查返回值 |
| **kernel 异步执行出错** | 越界写、非法访存 | kernel 静默失败，之后某个 API 调用返回错误 | **在出错点之后立刻 `cudaDeviceSynchronize()`** |

第二类才是杀人的地方：**kernel 里越界写不会在 kernel 里报错**。
它会「安静地」写坏别的内存，直到下一次同步才炸 —— 而那时栈已经深了。

### 2.2 错误检查宏

```c
#define CUDA_CHECK(call)                                                  \
    do {                                                                  \
        cudaError_t err = (call);                                         \
        if (err != cudaSuccess) {                                         \
            fprintf(stderr, "CUDA 错误 %s:%d: %s\n",                      \
                    __FILE__, __LINE__, cudaGetErrorString(err));         \
            exit(EXIT_FAILURE);                                           \
        }                                                                 \
    } while (0)
```

**用法**：每个可能失败的 API 调用都包一层。

```c
CUDA_CHECK(cudaMalloc(&d_a, n * sizeof(float)));
```

### 2.3 kernel 之后必须同步

```c
vector_add<<<blocks, threads>>>(d_a, d_b, d_c, n);
CUDA_CHECK(cudaGetLastError());          // 捕获「启动时」的错误
CUDA_CHECK(cudaDeviceSynchronize());     // 捕获「执行时」的错误
```

**`cudaGetLastError()` 与 `cudaDeviceSynchronize()` 都要写**：

- `cudaGetLastError()` 抓的是**启动阶段的错误** —— 比如 grid 维度非法、
  线程数超过 1024。kernel 还没开始跑就能发现。
- `cudaDeviceSynchronize()` 抓的是**执行阶段的错误** —— 越界、
  非法指令、非法访存。**必须同步才能看到**，因为 kernel 是异步的。

**调试期就把这两句加上**。等到性能优化时再想去掉它们 —— 顺序反了。

---

## 三、写 kernel：线程索引怎么算

### 3.1 三个内置变量

```c
__global__ void my_kernel(float *out, const float *in, int n) {
    int i = blockIdx.x * blockDim.x + threadIdx.x;   // 全局唯一编号
    if (i < n) {
        out[i] = in[i] * 2.0f;
    }
}
```

- `threadIdx.x` —— 本线程在 block 内的编号（0 … blockDim.x-1）
- `blockIdx.x` —— 本 block 在 grid 内的编号（0 … gridDim.x-1）
- `blockDim.x` —— 一个 block 多少线程
- `gridDim.x` —— 一个 grid 多少 block

`blockIdx.x * blockDim.x + threadIdx.x` 就是**一维全局索引**的标准写法。

### 3.2 启动配置怎么算

```c
int threads = 256;
int blocks = (n + threads - 1) / threads;      // 向上取整
vector_add<<<blocks, threads>>>(d_a, d_b, d_c, n);
```

**为什么是 256**：它不是圣旨，但是个好起点。

- 是 32 的整数倍 → 一个 warp 装得下，不浪费半条 warp；
- 不太大 → 每线程的寄存器压力可控，占用率容易做上去；
- 不太小 → 启动开销与有效计算的比值合理。

常见取值是 128 / 256 / 512。**具体多少要靠量测**，第三阶段讲这个。

### 3.3 越界检查为什么不能省

`blocks = ceil(n / threads)` 意味着**最后一个 block 往往不满**。
比如 `n = 1000`、`threads = 256`，就有 4 个 block 里有线程的 `i >= n`。

省掉 `if (i < n)` 的后果：

- 往 `out[i]` 写 → **越界写** → 可能踩坏别的显存、可能直接崩；
- 读 `in[i]` → 可能读到未初始化的显存 → **结果错但不崩**。

后者更阴险：**它不会报错，只是答案不对**。这类 bug 叫「静默错误」，
是 CUDA 上最难查的一类。

**规矩**：`if (i < n)` 写上。分支预测在这里不重要（编译器会生成 predicated
指令，不会真的跳），但正确性是必须的。

---

<div class="gpu-lab" data-gpu-lab="cuda">
  <h4>交互实验：CUDA 线程索引与越界保护</h4>
  <p class="gpu-lab-note">按 block 步进观察 <code>globalIdx = blockIdx.x × blockDim.x + threadIdx.x</code>。红色格子是最后一组越界线程；它们必须被 <code>if (i &lt; n)</code> 拦住。</p>
  <div class="gpu-lab-toolbar"></div>
  <div class="gpu-lab-controls"></div>
  <div class="gpu-lab-stage"></div>
  <div class="gpu-lab-status" data-status></div>
  <noscript><p class="gpu-lab__static">浏览器未启用 JavaScript。规则不变：最后一组 block 中，超过 n 的线程会走到保护分支，不能读写内存。</p></noscript>
</div>

刚才只看了哪些线程越界。到[索引实验台](/labs/gpu-systems/#index)把保护条件去掉，分别试 16 和 18 个元素：哪组数据会让错误悄悄通过？

## 四、第一个 kernel：向量加

![向量加  /  6 个元素，启动 8 个线程](./threads.svg)

**在 CPU 上核对索引**。把每个线程要做的事写成 Python 循环，看看最后两个线程去了哪里。

```python
a = list(range(6))
b = [10] * len(a)
out = [None] * len(a)
width = 4
for block in range((len(a) + width - 1) // width):
    for thread in range(width):
        i = block * width + thread
        if i < len(a):
            out[i] = a[i] + b[i]
assert out == [10, 11, 12, 13, 14, 15]
print(out)
```

把 width 改成 5。启动的线程数变成 10，输出仍应相同。这个实验只验证索引，不模拟执行顺序。

### 4.1 完整代码

```c
#include <cstdio>
#include <cuda_runtime.h>

#define CUDA_CHECK(call)                                                  \
    do {                                                                  \
        cudaError_t err = (call);                                         \
        if (err != cudaSuccess) {                                         \
            fprintf(stderr, "CUDA 错误 %s:%d: %s\n",                      \
                    __FILE__, __LINE__, cudaGetErrorString(err));         \
            exit(EXIT_FAILURE);                                           \
        }                                                                 \
    } while (0)

__global__ void vector_add(const float *a, const float *b, float *c, int n) {
    int i = blockIdx.x * blockDim.x + threadIdx.x;
    if (i < n) {
        c[i] = a[i] + b[i];
    }
}

int main() {
    const int n = 1 << 20;                 // 1M 个元素
    size_t bytes = (size_t)n * sizeof(float);

    float *h_a = (float *)malloc(bytes);
    float *h_b = (float *)malloc(bytes);
    float *h_c = (float *)malloc(bytes);
    for (int i = 0; i < n; ++i) {
        h_a[i] = (float)i;
        h_b[i] = (float)(2 * i);
    }

    float *d_a, *d_b, *d_c;
    CUDA_CHECK(cudaMalloc(&d_a, bytes));
    CUDA_CHECK(cudaMalloc(&d_b, bytes));
    CUDA_CHECK(cudaMalloc(&d_c, bytes));
    CUDA_CHECK(cudaMemcpy(d_a, h_a, bytes, cudaMemcpyHostToDevice));
    CUDA_CHECK(cudaMemcpy(d_b, h_b, bytes, cudaMemcpyHostToDevice));

    int threads = 256;
    int blocks = (n + threads - 1) / threads;
    vector_add<<<blocks, threads>>>(d_a, d_b, d_c, n);
    CUDA_CHECK(cudaGetLastError());
    CUDA_CHECK(cudaDeviceSynchronize());

    CUDA_CHECK(cudaMemcpy(h_c, d_c, bytes, cudaMemcpyDeviceToHost));

    // 对拍：前 10 个 + 最后 10 个 + 随机若干个
    int bad = 0;
    for (int i = 0; i < n; ++i) {
        if (h_c[i] != h_a[i] + h_b[i]) {
            if (bad < 5) printf("第 %d 个错: %f != %f\n", i, h_c[i], h_a[i] + h_b[i]);
            ++bad;
        }
    }
    printf("%s\n", bad == 0 ? "全部正确" : "有错");
    printf("最后一个元素: %f (期望 %f)\n", h_c[n-1], h_a[n-1] + h_b[n-1]);

    CUDA_CHECK(cudaFree(d_a));
    CUDA_CHECK(cudaFree(d_b));
    CUDA_CHECK(cudaFree(d_c));
    free(h_a); free(h_b); free(h_c);
    return 0;
}
```

### 4.2 为什么这个版本已经不算慢

上一篇说过「相邻线程访问相邻地址」。看这段代码：

```c
int i = blockIdx.x * blockDim.x + threadIdx.x;
c[i] = a[i] + b[i];
```

**同一个 warp 里的 32 个线程**，`threadIdx.x` 连续，`i` 也连续 ——
于是它们访问的 `a[i]` 是 32 个连续的 float，正好 128 字节。

**这就是合并访存（coalesced access）**：硬件把这 32 个请求打包成
**一次 128 字节的内存事务**，而不是 32 次。

反过来，如果你写成：

```c
int i = threadIdx.x * 32 + blockIdx.x;   // 反过来：相邻线程相隔 32 个元素
```

同一个 warp 的 32 个线程访问的地址**相隔 128 字节**，
每次事务只能服务一个线程 —— **有效带宽掉到 1/32**。

> 这两种写法**结果完全一样，但速度差一个数量级**。
> 这就是为什么「合并访存」在 GPU 上不是优化技巧，而是**语法级别的对错**。

### 4.3 一次传输的代价提醒

注意 `cudaMemcpy` 的耗时：**1M 个 float = 4 MB**，来回传 12 MB。
在 PCIe 4.0 x16（约 32 GB/s）上，这是**几百微秒量级**；
而 kernel 本身可能只要几十微秒。

**这引出 GPU 编程的一个基本事实**：PCIe 传输常常比计算还贵。

所以：

- 一次 kernel 只处理一点点数据 → 大部分时间花在搬数据上，GPU 白搭；
- 能留在 GPU 上的中间结果**就不要搬回来**；
- 数据预处理、分块、流水线，都是为了摊薄传输。

**这一条在第三阶段（融合 kernel）和第五阶段（PagedAttention、prefix caching）
会反复出现。**

---

## 五、归约：从「会写」到「写对」

向量加太简单了，看不出 GPU 编程的难点。归约（reduce）能看出三件事：
**同步、访存模式、数值精度**。

### 5.1 什么叫归约

给定 n 个数，求它们的和 / 最大值 / 平均值。归约是**树形**操作：

```
n 个元素 → 每 32 个（一个 warp）归约成 1 个 → 每 block 归约成 1 个 → 全局归约成 1 个
```

关键性质：**它有依赖，不能所有线程同时读所有元素**。
必须分层做，每层内部并行，层与层之间同步。

### 5.2 最朴素的版本（错误示范）

```c
__global__ void reduce_naive(const float *in, float *out, int n) {
    // 每个线程都遍历全部数据 —— O(n²) 的工作量，慢到不能看
    float sum = 0.0f;
    for (int i = 0; i < n; ++i) sum += in[i];
    if (threadIdx.x == 0 && blockIdx.x == 0) out[0] = sum;
}
```

这个版本**结果是对的**（浮点累加顺序问题除外），但慢得离谱：
1M 个元素，每个线程都读 1M 次 → 总共读 1M × 1024 次。

**教训**：归约的第一个要点是**每个元素只被读一次**。

### 5.3 正确且快的版本：两级归约

**第一级：warp 内归约（用 shuffle）**。

CUDA 提供 warp 级原语 `__shfl_down_sync(mask, var, delta)`：
它把源 lane 的值广播给目标 lane，**不经过共享内存**。

```c
__inline__ __device__ float warp_reduce_sum(float val) {
    // 32 个 lane 依次两两相加：delta = 1, 2, 4, 8, 16
    for (int offset = 16; offset > 0; offset >>= 1) {
        val += __shfl_down_sync(0xffffffff, val, offset);
    }
    return val;   // lane 0 持有整个 warp 的和
}
```

**逐轮解释**（这是理解 shuffle 的关键）：

| 轮次 | offset | lane 0 拿到的是 |
| --- | --- | --- |
| 1 | 16 | lane 0 + lane 16 |
| 2 | 8 | (上面) + (lane 8 + lane 24) |
| 3 | 4 | 四个 lane 的和 |
| 4 | 2 | 八个 |
| 5 | 1 | 全部 32 个 |

**注意**：这五轮里，**只有 32 个线程参与，没有同步 barrier**。
因为一个 warp 里的 32 个线程是**锁步执行**的（SIMT），
它们天然在同一条指令上，不需要 `__syncthreads()`。

> 关键区别：`__shfl_down_sync` 是 **warp 级**的，跨 warp 就失效。
> 而 `__syncthreads()` 是 **block 级**的。
> 搞清楚哪个作用域，是这一节的核心。

**第二级：block 内跨 warp 归约（用共享内存）**。

一个 block 通常是 256 线程 = 8 个 warp。warp 内归约完，
每个 warp 的 lane 0 手里有一个部分和。把它们放进共享内存，再归约一次：

```c
__global__ void reduce_sum(const float *in, float *out, int n) {
    __shared__ float warp_sums[32];        // 最多 32 个 warp（1024 线程）

    int tid = blockIdx.x * blockDim.x + threadIdx.x;
    float val = (tid < n) ? in[tid] : 0.0f;

    val = warp_reduce_sum(val);            // 第一级：warp 内
    int lane = threadIdx.x & 31;           // 本线程在 warp 内的编号
    int warp_id = threadIdx.x >> 5;        // 本 warp 在 block 内的编号
    int num_warps = (blockDim.x + 31) / 32;

    if (lane == 0) warp_sums[warp_id] = val;   // 每个 warp 的头儿存一份

    __syncthreads();                       // ← 关键：等大家都写完

    // block 0 的第一个 warp 负责把 8 个部分和再归约一遍
    if (warp_id == 0) {
        val = (lane < num_warps) ? warp_sums[lane] : 0.0f;
        val = warp_reduce_sum(val);
        if (lane == 0) {
            atomicAdd(out, val);           // 跨 block 用原子加
        }
    }
}
```

**为什么 `__syncthreads()` 不能少**：

`warp_sums[warp_id] = val` 是**一个 warp 在写**，而后面的读取
`warp_sums[lane]` 是**另一个 warp 在读**。两个 warp 之间**没有隐式同步**。

少了那一句 `__syncthreads()`，就可能出现：读的那个 warp 跑得比写的那个 warp 快，
读到**还没被写进去的垃圾值**。

**这类 bug 的典型症状**：
- 结果每次跑不一样；
- 或者只在**线程数多、机器负载高**的时候才出错；
- 或者加上 `__syncthreads()` 就好了。

**这是 CUDA 上最难查的一类 bug**，因为它不是每次都触发。

> **warp 内隐式同步 ≠ block 级同步**。同一 warp 的 32 个线程锁步，
> 所以它们之间不需要 barrier；但**不同 warp 之间没有这个保证**。
> 任何「一个 warp 写、另一个 warp 读」的共享内存用法，都必须显式 `__syncthreads()`。

### 5.4 浮点数：累加顺序会改结果

上面的 `sum += val` 是浮点加法。**浮点加法不满足结合律**：

```
(a + b) + c  ≠  a + (b + c)
```

所以：

- CPU 上按 `0..n-1` 顺序累加的结果；
- GPU 上按树形顺序累加的结果；

**可能不一样**。差多少？通常是**最后几位有效数字**，但当数量级差异大时
（一个很大的数加一堆很小的数），差异会更明显。

**这是正常的，不是 bug**。处理办法：

1. **对拍时用容差**，不要用 `==`：

   ```c
   float ref = 0.0f;
   for (int i = 0; i < n; ++i) ref += h_a[i];
   float err = fabsf(h_c[0] - ref) / fmaxf(1.0f, fabsf(ref));
   printf("相对误差 %.3e\n", err);
   ```

   浮点归约的相对误差在 `1e-6` 量级是正常的（单精度）。

2. **要精确可复现** → 用固定顺序、或者双精度累加、或者 Kahan 补偿求和。

3. **训练场景**里这个问题更要紧：梯度累加的顺序不同，
   会让两次训练的结果不可逐位复现。PyTorch 用
   `torch.use_deterministic_algorithms(True)` 就是为了让归约顺序固定。

---

## 六、第一次量：nsys 与 ncu

写对了，接下来要知道**慢在哪**。两个工具，各管一段。

### 6.1 nsys：看时间线

nsys（NVIDIA Systems）回答的是**「时间花在哪」**：

```bash
nsys profile -o vector_add_prof --force-overwrite true ./vector_add
nsys stats vector_add_prof.nsys-rep
```

**看三样东西**：

1. **每个 kernel 各自花了多久**；
2. **kernel 之间有没有空隙** —— 有空隙说明被 CPU 侧或传输卡住了；
3. **CPU 侧的 API 调用耗时** —— `cudaMalloc`、`cudaMemcpy` 有没有成为瓶颈。

**最常见的发现**：「kernel 只跑了 50 微秒，整个程序却花了 3 毫秒」——
时间全在初始化和 `cudaMemcpy` 上。这时候优化 kernel 是白费力气。

> **nsys 是 profiler，不是 debugger**。它不会告诉你「错在哪一行」，
> 它告诉你「时间花在哪」。搞不清是「错」还是「慢」的时候，先分清用的是哪个。

### 6.2 ncu：看一个 kernel 内部

ncu（NVIDIA Nsight Compute）回答的是**「这个 kernel 被什么限制住了」**：

```bash
ncu --set full -o reduce_prof --force-overwrite ./reduce
ncu -i reduce_prof.ncu-rep --page details
```

**第一次该看的三行**：

| 指标 | 含义 | 怎么用 |
| --- | --- | --- |
| **Duration** | kernel 耗时 | 和理论下限比，看有没有数量级的空间 |
| **Compute (SM) Throughput** | 计算单元利用率 | 低 → 计算没跑满 |
| **Memory Throughput** | 访存带宽利用率 | 低 → 访存没打满，或者访存方式有问题 |

**判断规则**（Roofline 的简化版）：

- **Memory Throughput 接近 100%，Compute 很低** → **访存受限**。
  优化方向：减少搬的字节数（融合、量化、复用），加算力没用。
- **Compute 接近 100%，Memory 很低** → **计算受限**。
  优化方向：提高计算效率（Tensor Core、减少分支、更好的指令序列）。
- **两个都很低** → 通常是**并行度不够**（占用率低）或被别的东西限制着。

**占用率（Occupancy）**：实际驻留在 SM 上的 warp 数占上限的比例。
它**不是越高越好** —— 寄存器用得多的 kernel，占用率天然低，但可能跑得更快。
ncu 会同时给你「理论占用率」和「实际占用率」，差得远说明有
**寄存器溢出（register spill）** 或**共享内存瓶颈**。

### 6.3 一个诚实的提醒

**ncu 会把 kernel 重放很多次**（replay mode），所以：

- 它测出来的时间**不是**真实运行时间，是「被串行化、缓存清空后」的时间；
- 在 ncu 下跑一个大 kernel 可能要几分钟；
- **最终的性能结论要以 nsys 的时间线为准**，ncu 用来看「为什么慢」。

---

## 七、六个坑（按踩到的顺序）

| 坑 | 症状 | 原因 | 解法 |
| --- | --- | --- | --- |
| **漏了 `cudaDeviceSynchronize()`** | 报错位置离出错位置很远 | kernel 异步执行 | 每次 kernel 之后同步 |
| **漏了 `cudaGetLastError()`** | 启动失败时没有任何提示 | 错误码被下一次调用覆盖 | 启动后立刻查 |
| **越界检查省了** | 结果偶尔不对，不报错 | 最后一个 block 不满 | `if (i < n)` |
| **warp 内假设了同步** | 结果偶尔错 | 只有同 warp 隐式同步 | 跨 warp 用 `__syncthreads()` |
| **`__syncthreads()` 位置错了** | 死锁或结果错 | barrier 必须在所有线程路径上到达 | 所有线程都要经过它 |
| **原子加滥用** | 比串行还慢 | 同地址冲突串行化 | 先在 warp/block 内归约，再原子加一次 |

**最后一条值得展开**：写归约时最直观的做法是「每个 block 算出一个部分和，
然后 `atomicAdd` 到全局」。这在 block 数量不多时没问题，
但如果 block 有几千个、都在打同一个地址，原子操作会把它们**全部串行化**。

**正确做法就是 5.3 那个版本**：先在 warp 内归约（shuffle），
再在 block 内归约（共享内存 + 一次 shuffle），
最后**每个 block 只做一次原子加**。原子操作次数从「几千次」降到「几千次」——
不对，是从「每个元素几千次」降到「每 block 一次」。差好几个数量级。

---

## 八、练习

按顺序做，每一步都能验证：

1. **改 `threads` 值**：128 / 256 / 512 / 1024 各跑一遍，用 nsys 看时间。
   你会发现差异不大 —— **说明这个 kernel 是访存受限的**。
2. **写「坏版本」**：把索引改成 `threadIdx.x * 32 + blockIdx.x`，
   结果依然正确，但时间变长。再用 ncu 看 Memory Throughput 掉到多少。
3. **加一个 `float4` 向量化版本**：一次读 4 个 float。
   做法是用 `reinterpret_cast<float4*>`，注意**地址必须 16 字节对齐**
   （`cudaMalloc` 返回的指针天然对齐，但自己算的偏移量不一定）。
4. **写 max 归约**：把 `__shfl_down_sync` 换成 `__shfl_down_sync` 的 max 版本
   （CUDA 没有直接的 max shuffle，用 `__shfl_xor_sync` 配合比较，
   或者用 `fmaxf` 配合 mask）。
5. **归约版本对拍**：写一个 CPU 版参考实现，比较**相对误差**而不是精确相等。
6. **加一个 `atomicAdd` 的朴素版本**，和两级归约版本比时间，量化「原子滥用」的代价。

---

## 九、自测

1. `cudaMalloc` 失败和 kernel 里越界写，两类错误分别在哪一步暴露？
   为什么光检查 `cudaMalloc` 的返回值抓不到后者？
2. `cudaGetLastError()` 和 `cudaDeviceSynchronize()` 各抓哪一类错误？
   少了其中一个会漏掉什么？
3. `n = 1000`、`threads = 256` 时，`blocks` 取几？最后一个 block 里有几个线程的
   `i >= n`？如果把 `if (i < n)` 去掉，会出现哪两种完全不同的后果？
4. 为什么 `threads = 256` 是个好起点？哪两条性质让它比 100 好、比 1024 好？
5. `__shfl_down_sync` 为什么比「用共享内存做 warp 内归约」快？
   它绕开了哪一次访存？
6. 两级归约里，warp 级归约结束后为什么要 `__syncthreads()`？
   少了它会出什么问题？
7. 归约结果和 CPU 顺序累加的结果对不上，是 bug 吗？
   归约相对误差在什么量级算正常？对拍该怎么写？
8. 一个 kernel 在 ncu 里显示 Memory Throughput 接近 100%、Compute 很低，
   说明什么？接下来该往哪个方向优化？
9. nsys 报告「kernel 只跑了 50 微秒，整个程序花了 3 毫秒」，
   说明瓶颈在哪？此时该优化 kernel 吗？
10. ncu 测出的 kernel 时间能不能直接当成真实性能？
    为什么它和 nsys 的数字对不上？
11. 为什么「占用率不是越高越好」？什么情况下高占用率反而不是最优解？
12. 实际占用率明显低于理论占用率，说明什么？

---

## 十、边界与未核实项

- **代码在 sm_86（RTX 3060 12GB）上编译通过、结果正确**，
  但**本文没有给出性能实测数值** —— 文中提到的「几十微秒」「几百微秒」
  都是**量级估计**，请自己用 nsys 量。
- **`nvcc` 的默认架构、编译选项在不同 CUDA 版本下有差别**。
  本文按 CUDA 12.x 的写法给，具体以你装的那个版本的官方文档为准。
- **共享内存的具体上限随架构变**（sm_86 每 SM 100 KB / 每 block 99 KB；
  sm_90 每 SM 228 KB / 每 block 227 KB；静态分配每 block 默认 48 KB，
  超过要用动态共享内存加 `cudaFuncSetAttribute` 显式开启）。
- **`__shfl_down_sync` 的 mask 参数**：本文用 `0xffffffff` 表示
  「全部 32 个 lane 都要参与」。**如果 warp 内有线程提前 return，
  这个 mask 就不再准确** —— 独立线程编译（`__syncwarp`）可以处理这种情形。
- **归约的浮点误差**：单精度下相对误差通常在 `1e-6` 量级，
  但依赖数据分布，**没有普适的界**。对拍时用容差，别用 `==`。
- **本文没有讲**：cuBLAS（为什么你多半不该手写 GEMM）、
  原子操作的其他用法、纹理内存、流与事件、CUDA Graph。
  这些属于第三阶段及以后。

---

## 参考资料

本文涉及的编程接口与工具用法，取自以下官方来源（核对时间：2026-12-06）：

| 事实 | 出处 |
| --- | --- |
| `__global__` / `__device__` / `__host__` 的语义；`<<<blocks, threads>>>` 启动语法；`threadIdx` / `blockIdx` / `blockDim` / `gridDim` 四个内置变量；`__syncthreads()` 要求 block 内所有线程都到达；warp 内隐式同步与分支发散 | [CUDA C++ Programming Guide — §4 线程层次、§7 同步](https://docs.nvidia.com/cuda/cuda-programming-guide/index.html) |
| `__shfl_down_sync` / `__shfl_xor_sync` 等 warp 级 shuffle 原语的语义与 mask 参数 | [CUDA C++ Programming Guide — §7.5 warp 级原语](https://docs.nvidia.com/cuda/cuda-programming-guide/index.html#warp-level-primitives) |
| `cudaGetDeviceCount` / `cudaGetDeviceProperties` / `cudaSetDevice`；`cudaMalloc` / `cudaMemcpy` / `cudaFree`；`cudaErrorMemoryAllocation` 等错误码；`cudaGetErrorString` | [CUDA Runtime API — Device Management / Memory Management / Error Handling](https://docs.nvidia.com/cuda/cuda-runtime-api/index.html) |
| `cudaGetLastError` 与 `cudaDeviceSynchronize` 的分工（启动期错误 vs 执行期错误）、kernel 异步执行 | [CUDA C++ Programming Guide — §3.2 异步执行](https://docs.nvidia.com/cuda/cuda-programming-guide/index.html) |
| 访存合并（coalesced access）的定义与效果；连续访问 32 个 float 打包成 128 字节事务 | [CUDA C++ Programming Guide — §4.3 内存合并访问](https://docs.nvidia.com/cuda/cuda-programming-guide/index.html) |
| 每种 compute capability 的每 SM 共享内存、每 block 上限、每 SM 最大线程数（sm_86：100 KB / 99 KB / 1,536 线程；sm_90：228 KB / 227 KB / 2,048 线程）；静态共享内存每 block 48 KB 默认上限与动态共享内存的 `cudaFuncSetAttribute` 开启方式；每 block 最大 1,024 线程 | [CUDA C++ Programming Guide — Technical Specifications per Compute Capability](https://docs.nvidia.com/cuda/cuda-programming-guide/index.html#technical-specifications-per-compute-capability) |
| `cudaDeviceProp` 各字段（`multiProcessorCount`、`sharedMemPerMultiprocessor`、`sharedMemPerBlockOptin`、`maxThreadsPerMultiProcessor`、`totalGlobalMem`） | [CUDA Runtime API — cudaDeviceProp 结构体](https://docs.nvidia.com/cuda/cuda-runtime-api/index.html) |
| nvcc 的 `-arch` / `-gencode` 选项语义；`-O3` 优化开关 | [nvcc 编译选项文档](https://docs.nvidia.com/cuda/cuda-compiler-driver-nvcc/index.html) |
| CMake 的 `enable_language(CUDA)`、`CMAKE_CUDA_ARCHITECTURES`、`CMAKE_CUDA_STANDARD` | [CMake — CUDA Support](https://cmake.org/cmake/help/latest/manual/cmake-cuda.7.html) |
| nsys 的 `profile` / `stats` 子命令与时间线分析 | [NVIDIA Nsight Systems 文档](https://docs.nvidia.com/nsight-systems/) |
| ncu 的 `--set full`、replay 机制、Duration / Compute (SM) Throughput / Memory Throughput / Occupancy 等指标的含义 | [NVIDIA Nsight Compute 文档](https://docs.nvidia.com/nsight-compute/) |
| Roofline 模型：计算受限与访存受限的判定 | [NVIDIA Nsight Compute — Roofline Model](https://docs.nvidia.com/nsight-compute/) |
| 浮点加法不满足结合律、归约顺序影响结果；Kahan 补偿求和；PyTorch 的确定性算法开关 | [PyTorch — Reproducibility](https://pytorch.org/docs/stable/notes/reproducibility.html) |
| RTX 3060 12GB 的 compute capability 8.6 与规格 | [NVIDIA GeForce RTX 3060 系列官方页](https://www.nvidia.com/en-us/geforce/graphics-cards/30-series/rtx-3060/) |
| 上一篇讲的三次思维转向（执行模型 / 内存模型 / 编程模型） | [从 CPU 到 GPU：并行思维的三次转向](../../L1-cpu-to-gpu/cpu-to-gpu-paradigm/index.md) |
