---
description: "从三尖括号到结果就绪：kernel 发射是异步投递、流是 GPU 任务队列、当前流是线程本地账、wait_stream 等的是 GPU 侧依赖不是 CPU、CUDA Graph 把上千次发射压成一次重放。按本机源码树逐字核验。"
difficulty: 3
---

# Stream：从 kernel 发射到结果就绪

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 基于 PyTorch trunk 源码（本机 `/work/ai/cwork/pytorch`，`version.txt` = 2.17.0a0，commit `6dfe25f39f8`，2026-12-04；文中引用的行号与代码块全部按这棵树核验）拆 kernel 发射与同步的全程：三尖括号那一行的投递语义、当前流的线程本地实现、三件同步套件各自在等什么、CUDA Graph 的捕获与重放 | 2026-12-14 |

```python
s = torch.cuda.Stream()
with torch.cuda.stream(s):
    y = x @ w                  # 这次矩阵乘投到流 s 上
torch.cuda.current_stream().wait_stream(s)
z = y.sum()
```

[上一篇](./allocator-memory-ledger/index.md)算清了显存的账；
这篇文章接着上篇结尾的问题往下走——kernel 选出来之后，**怎么
到达 GPU、什么时候执行完、CPU 又是怎么做到「发射完就返回」的**。
四行代码里藏着四个平时不细想的问题：

1. `y = x @ w` 这一行返回时，矩阵乘**算完了吗**？
2. `wait_stream` 到底在等谁？它阻塞 CPU 吗？
3. 训练循环一次 forward 要发射上千个 kernel，为什么还能转得动？
4. CUDA Graph 为什么能把这上千次发射压成一次重放，代价是什么？

本文假设你读过本系列前三篇（知道 dispatcher 怎么选 kernel、
分配器怎么管显存、流怎么进 Block 的字段）；不需要 CUDA
编程背景，出现的概念当场解释。

---

## 一、发射是投递，不是等待

从分发层的视角，CUDA 算子的终点是 kernel 被调用。对逐元素
运算，那个「调用」长这样（`aten/src/ATen/native/cuda/CUDALoops.cuh:launch_vectorized_kernel`）：

```cpp
// aten/src/ATen/native/cuda/CUDALoops.cuh:555-568
    case 8:
#ifdef USE_ROCM
      launch_rocm_vectorized_elementwise_kernel<8>(grid, stream, N, f, data, multi_vector);
#else
      if (use_sm107_optimizations) {
        vectorized_elementwise_kernel<8, func_t, array_t, tws_128b >= 8>
            <<<grid, num_threads(), 0, stream>>>(N, f, data);
      } else {
        vectorized_elementwise_kernel<8, func_t, array_t>
            <<<grid, num_threads(), 0, stream>>>(N, f, data);
      }
#endif
      C10_CUDA_KERNEL_LAUNCH_CHECK();
      break;
```

三尖括号是 CUDA 的发射语法，四个参数依次是：grid（多少个
block）、block 内线程数、共享内存字节数、**stream**。

grid 在发射前两行刚算好——`grid = (N + bws - 1) / bws`
（`aten/src/ATen/native/cuda/CUDALoops.cuh:launch_vectorized_kernel`）：元素总数
除以「每 block 处理的元素数」，向上取整，每个 block 认领一段。

关键语义在这一行返回之后：**CPU 侧的发射只是把任务写进流的
队列，kernel 此刻多半还没开始执行**。Python 那行 `y = x @ w`
返回时，矩阵乘只在队列里排着。

这解释了[分发那篇](../../L2-tensor-dispatch/dispatcher-add-journey/index.md)
留下的另一半谜题——为什么 profiling 里 Python 与 C++ 的时间
加起来远小于 wall time：CPU 把一整段循环的发射全部投完就往下走，
GPU 在队列里慢慢消化，两侧是流水不是串行。

发射行的最后一道检查 `C10_CUDA_KERNEL_LAUNCH_CHECK()` 只验证
**发射本身**（grid 超上限、参数非法这类配置错误）；kernel 内部
的错误要等结果被同步读取时才浮出来——「为什么报错行号对不上」
的常见根源就在这。

---

## 二、流是队列，当前流是线程本地账

流（stream）就是那条队列：**同一条流里的任务严格按序执行，
不同流之间并行**。PyTorch 给每个线程、每张卡维护一个「当前流」，
实现是一个线程本地数组（`c10/cuda/CUDAStream.cpp:current_streams`）：

```cpp
// c10/cuda/CUDAStream.cpp:165
thread_local std::unique_ptr<StreamId[]> current_streams = nullptr;
```

读它和写它的两个入口
（`c10/cuda/CUDAStream.cpp:getCurrentCUDAStream` / `setCurrentCUDAStream`）：

```cpp
// c10/cuda/CUDAStream.cpp:384-399
CUDAStream getCurrentCUDAStream(DeviceIndex device_index) {
  initCUDAStreamsOnce();
  if (device_index == -1) {
    device_index = current_device();
    c10::cuda::SetTargetDevice();
  }
  check_gpu(device_index);
  return CUDAStreamForId(device_index, current_streams[device_index]);
}

void setCurrentCUDAStream(CUDAStream stream) {
  initCUDAStreamsOnce();
  auto device_index = stream.device_index();
  check_gpu(device_index);
  current_streams[device_index] = stream.id();
}
```

`with torch.cuda.stream(s)` 的全部魔法就是第二段——把线程本地
数组的槽位换成 `s`。

而**每一个** CUDA 算子在发射前都会调第一段问「我现在该投到哪条
流」；[显存账那篇](./allocator-memory-ledger/index.md)里
`Block.stream` 字段、分配器 `malloc` 的 `stream` 参数，源头都是
这一次询问。一张图把三个角色摆正：

```mermaid
flowchart LR
    A["with stream(s)"] --> B["setCurrentCUDAStream<br/>改线程本地槽位"]
    B --> C["算子发射前<br/>getCurrentCUDAStream"]
    C --> D["kernel 投进流 s 的队列"]
    C --> E["分配器问流<br/>Block.stream = s"]
    D --> F["同流按序执行<br/>跨流并行"]
```

线程本地意味着：主线程切了流，**autograd 的工作线程不受影响**——
它们有自己的当前流（默认流）。反向传播的 kernel 因此不会因为你
在主线程里试了几个流而乱掉，多线程下的流语义是隔离的。

---

## 三、同步三件套：各自在等什么

异步投递的代价是「结果不即时」，PyTorch 给三件套来收口：

| 手段 | 等什么 | 阻塞 CPU? |
| --- | --- | --- |
| `torch.cuda.synchronize()` | 全部流全部任务 | 是 |
| `stream.synchronize()` | 这条流排空 | 是 |
| `event.record()` + `event.synchronize()` | 某个标记点 | 是（标记点前） |
| `stream_b.wait_stream(stream_a)` | GPU 侧：a 的标记点 | **否** |

第四行最值得展开。`wait_stream` 的底层是
`cudaStreamWaitEvent`——把「等」记在 **GPU 侧的队列**里：流 b
后续的任务在硬件层排队等流 a 的标记，CPU 调完立刻返回继续干
别的。实现是 CUDAEvent 的 `block`（`c10/cuda/CUDAEvent.h:block`）：

```cpp
// c10/cuda/CUDAEvent.h:166-175
  // Note: cudaStreamWaitEvent must be called on the same device as the stream.
  // The event has no actual GPU resources associated with it.
  void block(const CUDAStream& stream) {
    if (is_created_) {
      CUDAGuard guard(stream.device_index());
#if !defined(USE_ROCM) || ROCM_VERSION >= 70000
      // it is an error to use cudaEventWaitExternal when not doing stream
      // capture (same applies to hipEventWaitExternal on ROCm 7.0+)
      unsigned int flags = (c10::cuda::currentStreamCaptureStatusMayInitCtx() !=
                                c10::cuda::CaptureStatus::None &&
```

开头那四行代码于是各就各位：`y = x @ w` 投进流 s，CPU 立刻
返回；`wait_stream(s)` 只是在**默认流**的队列里插了一个
「s 的标记点前不许动」的门禁；`z = y.sum()` 投进默认流，排在
门禁之后——数据依赖就这一句，全程没有一个 CPU 等待。

多流编程的正确姿势因此只有一条规则：**谁消费另一条流的数据，
谁先 wait_stream，不写就是竞态**。

```mermaid
sequenceDiagram
    participant CPU as 主线程
    participant A as 默认流
    participant S as 流 s
    CPU->>S: y = x @ w（投递）
    Note over CPU: 立刻返回
    CPU->>A: wait_stream(s)<br/>= 门禁：s 标记点前不许动
    Note over CPU: 依然不阻塞
    CPU->>A: z = y.sum()（投递，排在门禁后）
    Note over A,S: GPU 侧：s 跑完 → 门禁开 → sum 执行
```

---

## 四、CUDA Graph：把上千次发射压成一次重放

异步已经很快，但发射本身有 CPU 成本：每次发射要校验参数、
准备 kernel、写队列，微秒级。一个训练 step 上千个 kernel，
就是上千微秒的 CPU 开销——小 batch、多 layer 的场景里这段
开销占比可观。CUDA Graph 的思路：**捕获模式**下，发射不再
真正入队，而是被记录成图节点；捕获完毕实例化，之后一次
`cudaGraphLaunch` 重放整个图。

PyTorch 侧的捕获入口是 `CUDAGraph::capture_begin`
（`aten/src/ATen/cuda/CUDAGraph.cpp:capture_begin`，节选）：

```cpp
// aten/src/ATen/cuda/CUDAGraph.cpp:249-263
  c10::cuda::CUDACachingAllocator::beginAllocateToPool(
      capture_dev_, mempool_id_, create_allocate_filter<cudaStream_t>());
  record_retained_pool(mempool_id_);

  at::getHostAllocator(at::kCUDA)->begin_allocate_to_pool(mempool_id_, create_allocate_filter<c10::Stream>());

  // The pool is now acquired and being recorded to. Track this so reset() can
  // release it even if the capture fails before capture_end() completes.
  allocated_pool_ = true;
  capturing_to_pool_ = true;

  // cudaStreamCaptureModeGlobal is the most conservative option to
  // prevent potentially unsafe CUDA API calls during capture.  See
  // https://docs.nvidia.com/cuda/cuda-runtime-api/group__CUDART__STREAM.html#group__CUDART__STREAM_1g9d0535d93a214cbf126835257b16ba85
  AT_CUDA_CHECK(cudaStreamBeginCapture(capture_stream_, capture_mode));
```

第一行就接上了[显存账那篇](./allocator-memory-ledger/index.md)的
伏笔：捕获期间，**分配器被整体路由到这张图的私有池**
（`beginAllocateToPool`——上一篇 Block 字段里那个 `capture_id`
的用途）。

为什么必须私有池？因为图重放时 kernel 的地址都烘死在图里了，
**重放期间任何一块显存都不能易主**——只有独占池能保证这一点。
这也解释了捕获的几条硬限制：捕获必须在非默认流
（`aten/src/ATen/cuda/CUDAGraph.cpp:capture_begin` 里的 TORCH_CHECK）、
捕获段内不能有 CPU 参与的动态控制流、不能中途 cudaFree。

重放则出乎意料地短（`aten/src/ATen/cuda/CUDAGraph.cpp:replay`
的结尾）：

```cpp
// aten/src/ATen/cuda/CUDAGraph.cpp:415-433
void CUDAGraph::replay() {
  TORCH_CHECK(capture_ended_,
              "Called CUDAGraph::replay without a preceding successful capture.");
  // Instantiating on demand is handled by the Python replay() wrapper (which
  // can do so for keep_graph=true). At this level the exec graph must exist.
  TORCH_CHECK(has_graph_exec_,
              "Called CUDAGraph::replay before the graph was instantiated; "
              "call instantiate() first.");

  c10::OptionalDeviceGuard device_guard{capture_stream_.device()};

  for (auto& captured_state : captured_generator_states_) {
    if (captured_state.capture_id == capture_id_) {
      captured_state.generator_state->replay_prologue(
          *captured_state.capture_state, captured_state.wholegraph_increment);
    }
  }
  // graph_exec_ may be replayed in any stream.
  AT_CUDA_CHECK(cudaGraphLaunch(graph_exec_, at::cuda::getCurrentCUDAStream()));
```

上千次发射折叠成最后一行的 `cudaGraphLaunch` 一次调用。注释
补了一句自由度：重放可以发生在任何流（与捕获流无关）——
捕获时地址被烘死，但**执行时**排队纪律照旧。随机数是唯一的
例外处理：每次重放前 `replay_prologue` 把 RNG 状态按捕获时的
增量推进一步，保证「同一张图、每次重放、随机数不同」。

```mermaid
flowchart LR
    A["捕获模式<br/>cudaStreamBeginCapture"] --> B["发射被记录成图节点<br/>分配走私有池"]
    B --> C["EndCapture → 实例化<br/>地址烘进 graph_exec"]
    C --> D["每次重放<br/>cudaGraphLaunch 一次"]
    E["普通模式对照：上千次发射<br/>每次微秒级 CPU 开销"] -.捕获替代.-> A
```

---

## 五、终局时序与速查清单

从发射到重放的全程：

```mermaid
sequenceDiagram
    participant Py as 训练循环
    participant T as 当前流（TLS）
    participant Q as 流队列
    participant G as GPU
    Py->>T: with stream(s) 切槽位
    Py->>Q: 发射上千个 kernel（异步）
    Q->>G: 同流按序、跨流并行
    Py->>Q: wait_stream = 门禁
    Note over Py: CPU 全程不等
    Q->>G: GPU 侧按依赖消化
    Py->>Py: 下一个 step：cudaGraphLaunch 重放
    Note over G: 私有池地址原样复用
```

| 想看什么 | 去哪 |
| --- | --- |
| 三尖括号发射现场 | `aten/src/ATen/native/cuda/CUDALoops.cuh:launch_vectorized_kernel` |
| grid 的算式 | `aten/src/ATen/native/cuda/CUDALoops.cuh:num_threads` |
| 当前流的线程本地数组 | `c10/cuda/CUDAStream.cpp:current_streams` |
| 读/写当前流 | `c10/cuda/CUDAStream.cpp:getCurrentCUDAStream` / `setCurrentCUDAStream` |
| 事件把流挂起（GPU 侧门禁） | `c10/cuda/CUDAEvent.h:block` |
| 捕获起点：私有池路由 + BeginCapture | `aten/src/ATen/cuda/CUDAGraph.cpp:capture_begin` |
| 捕获必须非默认流的检查 | 同上 |
| 重放：一次 cudaGraphLaunch | `aten/src/ATen/cuda/CUDAGraph.cpp:replay` |
| Block 里的 capture_id | `c10/cuda/CUDACachingAllocator.cpp:capture_id` |

发射、排队、同步、重放——这一篇把「算」的调度面拆完，
和[上一篇的显存账](./allocator-memory-ledger/index.md)合起来，
GPU 侧两本账（内存与任务）都摊开了。本系列后续进入它们的
交叉地带：多卡。单卡流水再顺，一张卡的显存和算力都有上限，
下一步是 c10d——`ProcessGroup` 怎么把集合通信铺到多张卡上，
本合集后续专章拆它。

想在硬件侧把发射本身看透（block 调度、共享内存、占用率），
[第一个 CUDA kernel](../../../gpu-systems/L2-cuda-kernel/first-cuda-kernel/index.md)
从向量加法起步讲的是同一件事的手写视角。
