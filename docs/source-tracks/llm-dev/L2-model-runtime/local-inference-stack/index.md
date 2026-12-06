---
description: "vLLM、PyTorch、Ollama 三个名字常被混着讲，其实分属三层。本文讲清各自的定位与边界、各自提供的功能、怎么装怎么用，以及模型格式不通用、OpenAI 兼容不等于能力等价、CUDA 变体容易错位这三个真问题。"
---
# vLLM、PyTorch 与 Ollama：本地推理的三层栈

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。把三个常被混着讲的名字按层摆开：PyTorch 是库（张量、自动微分、GPU 加速），vLLM 是建在它上面的高吞吐推理引擎，Ollama 是把 llama.cpp 封装成好用的本地服务。三者各占一层，不是同一层的三个选项。逐个讲清定位与功能边界、官方给的硬性要求、装与用的完整命令、OpenAI 兼容端点的实际覆盖范围，再给「什么时候用哪个」的判据，以及混用时会遇到的三个真问题：模型格式不通用、OpenAI 兼容不等于能力等价、CUDA 变体与驱动容易错位。文中引用的版本号、参数名、端点与限制取自各项目官方文档与官方发行说明（链接在文末的引用表里，核对时间 2026-12-05），未引用的性能数字一概不写。 | 2026-12-05 |

> 本文是「大模型开发」赛道 L2 阶段的第三篇。同阶段：
>
> - [一次 API 调用里发生了什么：从分词到采样的完整链路](../llm-request-lifecycle/index.md) —— 起步文
> - [模型选型与微调：什么时候该自己训一个模型](../model-selection-and-fine-tuning/index.md) —— 进阶文
>
> 相邻阶段：
>
> - [本地推理与自托管：选型、部署与硬件账](../../L1-dev-environment/local-inference-and-self-hosting/index.md) —— 算账与选型
> - [本地 GPU 栈落地：驱动、CUDA、vLLM 容器与工具链](../../L1-dev-environment/gpu-stack-deployment/index.md) —— 怎么装
> - [nvcc 是什么：CUDA 从 .cu 到 SASS 的编译流水线](../../L1-dev-environment/nvcc-and-cuda-compilation/index.md) —— 编译流水线

前面的文章把这套环境拆成了硬件账、驱动与 CUDA、编译流水线几段。**这一篇补上一个
缺口**：真正每天要打交道的三个软件——vLLM、PyTorch、Ollama——各自是什么、各自管哪一段、
你到底该用哪个。

它们经常被放在一句话里讲（「用 PyTorch 训模型，用 vLLM 部署，用 Ollama 本地跑」），
但这句话掩盖了一个更重要的结构：**这三个东西不在同一层，彼此也不完全替代。**

---

## 一、地图：三个名字，三种角色

| 名字 | 一句话定位 | 你用它做的事 |
| --- | --- | --- |
| **PyTorch** | 张量计算、自动微分与 GPU 加速的深度学习框架 | **写代码**：训练、微调、写自定义算子 |
| **vLLM** | 建在 PyTorch 之上的高吞吐推理引擎 | **交服务**：把模型变成一个扛得住并发的接口 |
| **Ollama** | 把 llama.cpp 封装成好用的模型运行时（本地或云端） | **跑起来**：把模型拉下来就能用 |

它们在栈里的位置是这样的：

```
      PyTorch（库：算子 / 自动微分 / 分布式）
          │
          ├── transformers（模型代码：modeling_*.py）
          │        │
          │        └── vLLM（推理引擎：分页注意力 / 连续批处理 / 调度）
          │                 └── OpenAI 兼容服务（/v1/chat/completions）
          │
          └── PEFT / TRL / bitsandbytes（微调与量化的周边）


      llama.cpp（推理引擎：ggml / GGUF / CUDA 后端）
          │
          └── Ollama（模型库 + 打包 + API + 跨平台安装）
                  └── OpenAI 兼容子集（/v1/chat/completions）
```

### 1.1 三个常见误解

**误解一：PyTorch 是个「跑模型的服务框架」。**

PyTorch 是**库**，不是服务。它不监听端口、不管 HTTP、不管模型分发。你 import 它，
写一段代码，它在你进程里算。它是 vLLM 的底座，是 transformers 的底座，也是
bitsandbytes、PEFT 这些工具的底座。

**误解二：Ollama 是 PyTorch 的封装。**

Ollama 底下**不是 PyTorch，是 llama.cpp**。它的模型文件是 GGUF 格式，走的是 ggml
计算图，GPU 后端也是 llama.cpp 自己写的 CUDA kernel。**这条边界的实际后果**是：
Ollama 加载的模型和 vLLM 加载的模型不是同一种文件格式，不能直接换。

**误解三：vLLM 是 PyTorch 的「加速开关」。**

不是。vLLM 是**另一个推理引擎**，只是恰好也建在 PyTorch 之上。它自己实现了
分页注意力、连续批处理、调度器与 KV cache 管理——这些都不在 PyTorch 里。
PyTorch 提供的是算子和自动微分，**推理怎么调度、显存怎么分、batch 怎么组，是 vLLM 自己的活**。

### 1.2 怎么记住这三层

一句话版本：

> **PyTorch 是你写代码时用的库，vLLM 和 Ollama 是你把模型交出去时用的服务。**

前两篇讲的是「怎么把机器和软件栈装起来」，这一篇讲「装好之后你每天敲的是哪几个命令」。
两者是接得上的：装栈那篇的 CUDA 13 驱动门槛，在这里会变成「我到底能不能装上当前的
vLLM 与 PyTorch」；装栈那篇的显存账，在这里会变成「显存到底被谁吃掉了」。

---

## 二、PyTorch：底座

### 2.1 它是什么

官方文档的第一句话就是它的定义：

> *「PyTorch is an optimized tensor library for deep learning using GPUs and CPUs.」*

官网 features 页给的定位是 **End-to-end Machine Learning Framework**，
导语是这么写的：

> *「PyTorch enables fast, flexible experimentation and efficient production through a
> user-friendly front-end, distributed training, and ecosystem of tools and libraries.」*

**「张量库」这三个字是关键。** PyTorch 的核心抽象是张量，梯度是引擎自动算出来的，
你写前向、反向由 autograd 补上。四件东西构成它的全部：

| 部件 | 官方说法（逐字） |
| --- | --- |
| **Tensor** | *「N-dimensional arrays that serve as PyTorch's fundamental data structure. They support automatic differentiation, hardware acceleration, and provide a comprehensive API for mathematical operations.」* |
| **autograd** | *「PyTorch's automatic differentiation engine that tracks operations performed on tensors and builds a computational graph dynamically to be able to compute gradients.」* |
| **nn.Module** | *「A modular framework for building neural networks with pre-defined layers, activation functions, and loss functions. The `nn.Module` base class provides a clean interface for creating custom network architectures with parameter management.」* |
| **torch.distributed** | *「Scalable distributed training and performance optimization in research and production is enabled by the torch.distributed backend.」* |

`torch.utils.data.DataLoader` 负责数据批处理，`torch.optim` 负责优化器，
这两块在官方教程里是独立的一章（Learn the Basics 的第 2、6 步）。

**PyTorch 自己不提供模型**。Llama、Mistral 这些模型的开源实现，是在 transformers 里
用 PyTorch 写的（`modeling_llama.py` 这样的文件）。

### 2.2 在大模型这条链上，你什么时候会直接用到它

| 场景 | 用到 PyTorch 的哪部分 |
| --- | --- |
| 微调一个模型 | autograd + optimizer + 分布式 |
| 写一个自定义算子 | `torch.utils.cpp_extension`，扩展走 nvcc 编译 |
| 调试训练过程 | 张量、梯度、`torch.cuda.memory` |
| 只想调用模型 | **用不到**——你调的是 vLLM 或 Ollama 的 HTTP 接口 |

最后一行值得强调：**「用不用 PyTorch」和「用不用 GPU」是两件事。**
本地跑一个 Ollama 的模型，机器上确实有 PyTorch，但它是 Ollama 依赖链里的一个包，
不是你写代码时 import 的东西。

### 2.3 装：版本组合是这里最容易错的地方

PyTorch 官方通过**独立的 wheel 索引**分发，每个 CUDA 版本一条索引。
官方 release notes 给的命令是这三行：

```bash
# PyPI 上的 wheel 现在用的是 CUDA 13.2
pip install torch

# 要 CUDA 13.4 的 wheel
pip install torch --index-url https://download.pytorch.org/whl/cu134

# 要留在 CUDA 12.6 / 13.0，就把版本钉在 2.14
pip install torch==2.14.0 --index-url https://download.pytorch.org/whl/cu126
```

**当前这一组的数字**（核对时间 2026-12-05，PyTorch 2.15.0 发布于 2026-10-28）：

| 事实 | 值 |
| --- | --- |
| 当前稳定版 | **2.15.0**（2026-10-28） |
| Python 标签 | cp311 – cp315（2.15 起最低 3.11，不再发布 cp310） |
| 2.15 的 CUDA 变体 | **cu132 / cu134**（PyPI 默认 wheel = CUDA 13.2） |
| cu130 索引下的 torch 最高版本 | **2.14.1** |
| CUDA 13 wheel 的硬要求 | 驱动 **≥ 580**，GPU **≥ sm_75**（Turing） |

**这张表里有一处明确的错位**：官方 release notes 写的是
「The 2.15 wheels are `cu132` and `cu134`; `cu126` and `cu130` are no longer built.」
**所以还停在 CUDA 12.x 驱动的机器、要 cu130 或 cu126 wheel 的场景，都只能钉在 2.14。**

**别自己拼版本组合。** 每个 CUDA 变体的索引页上最高版本是多少，以
`download.pytorch.org/whl/<cu编号>/torch/` 上实际列出的为准。

### 2.4 用：三段最小代码

**第一段：确认这台机器真的能用 GPU。**

```python
import torch

print("torch:", torch.__version__)
print("编译时的 CUDA 版本:", torch.version.cuda)
print("CUDA 可用:", torch.cuda.is_available())
if torch.cuda.is_available():
    print("设备:", torch.cuda.get_device_name(0))
    print("算力:", torch.cuda.get_device_capability(0))
```

**这段代码值得每个新环境先跑一遍。** `torch.cuda.is_available()` 返回 `False` 的原因
通常有三个：装成了 CPU 版 wheel、CUDA 变体和驱动对不上、容器里没直通 GPU。

**第二段：一个最小训练循环。**

```python
import torch
from torch import nn

model = nn.Linear(1024, 1024).cuda()
optimizer = torch.optim.AdamW(model.parameters(), lr=1e-3)

x = torch.randn(8, 1024, device="cuda")
loss = model(x).pow(2).mean()

loss.backward()          # 反向传播：梯度由 autograd 自动算出来
optimizer.step()         # 更新参数
```

**第三段：混合精度与编译。**

```python
# 混合精度：bf16 是当前大模型训练的常用选择
with torch.amp.autocast("cuda", dtype=torch.bfloat16):
    out = model(x)

# torch.compile：把 eager 模式下的算子序列编译成优化过的内核
compiled = torch.compile(model)
```

**API 名字有个坑**：老的 `torch.cuda.amp.autocast(...)` 已经标记弃用，
官方要求改用 `torch.amp.autocast("cuda", ...)`。

**bf16 与 fp16 的差别在于数值范围。** 官方文档说 `GradScaler` 用来防止下溢，
因为 fp16 的数值范围上界只有 65504。

官方对 bf16 预训练模型有一条专门的警告：

> *「most bf16-pretrained models cannot operate in the fp16 numerical range of max 65504
> and will cause gradients to overflow instead of underflow.」*

**所以 bf16 预训练模型换成 fp16，症状是 NaN，不是变慢。**

官方还给了硬件选择依据：

> *「Note that BFloat16 is only available on Ampere type GPUs.」*

`torch.compile` 那边要记住两件事。官方说它是 just-in-time compiler：

> *「the first one or two calls to a compiled function pay a compilation cost before you
> see any speedup. Cold-start (uncached) compile time typically ranges from seconds to
> minutes for common models.」*

另一件是 **graph break**——遇到处理不了的 Python 控制流，官方会退回 eager 继续执行，
并且明确提醒「graph breaks may cause unexpected slowness」。

### 2.5 分布式：单机多卡怎么起

```bash
# 每个进程一张卡
torchrun --nproc_per_node=2 train.py
```

官方文档里 `torch.distributed.launch` 已被标记弃用，让位给 `torchrun`。

**DDP（DistributedDataParallel）** 的官方定位是：

> *「transparently performs distributed data parallel training.」*

也就是**每张卡存一份完整模型，只同步梯度**。

**FSDP** 是模型大到单卡放不下时的选择，官方文档说它受 DeepSpeed 的
**ZeRO Stage 3** 启发：

> *「A wrapper for sharding module parameters across data parallel workers.」*

2.15 的文档里 **FSDP2 是推荐路径**。官方 RFC 的原话：

> *「PyTorch FSDP2 (RFC) provides a fully sharded data parallelism (FSDP) implementation
> targeting performant eager-mode while using per-parameter sharding for improved
> usability」*

还在用 FSDP1 的代码，官方直接建议迁移。

### 2.6 写自定义算子：那条 nvcc 链路

要写一个自己算的 kernel，就得写 C++/CUDA 扩展。PyTorch 提供的入口是
`torch.utils.cpp_extension`：

```python
from torch.utils.cpp_extension import load

mod = load(
    name="my_op",
    sources=["my_op.cu"],
    extra_cuda_cflags=["-O3"],
)
```

**`load()` 背后走的就是 nvcc。** 官方文档的原话：

> *「Such files will be detected and compiled with `nvcc` rather than the C++ compiler.
> This includes passing the CUDA lib64 directory as a library directory, and linking
> `cudart`. You can pass additional flags to `nvcc` via `extra_cuda_cflags` ... If not,
> setting the `CUDA_HOME` environment variable is the safest option.」*

**这条链路的每个环节（编译阶段、两段式架构、分离编译）**
[nvcc 是什么](../../L1-dev-environment/nvcc-and-cuda-compilation/index.md) 那一篇讲过，
这里不重复。

**一个容易踩的坑**：官方提醒 `load_inline` 是即时编译的。

> *「Compiling toolchains are not included when you install torch and must be
> additionally installed.」*

**装了 torch 不等于装了 nvcc**，用 `load_inline` 写 CUDA 扩展时要另外装 CUDA Toolkit。

一个实用提示：`torch.compile` 与手写扩展各有各的位置。**先用 `torch.compile`
试一遍**——它通常能拿到大部分收益，且不需要你碰 CUDA。确实需要自定义 kernel
时，再往下走。

### 2.7 本节要点

- PyTorch 是**库**不是服务；它提供的是张量、自动微分与分布式，不是模型；
- 你直接用到它的时刻是**写代码**：微调、调试、写扩展；纯调用场景用不到；
- **装的时候认准 CUDA 变体**：2.15 只有 cu132 / cu134，cu130 停在 2.14.1；
- bf16 需要 Ampere 及更新的卡，且**在支持的 GPU 上不需要 scaler**；
  fp16 配 bf16 预训练模型会出 NaN；
- `torch.compile` 用编译换吞吐，代价是首次调用的编译开销和 graph break 带来的意外变慢。


## 三、vLLM：推理引擎

### 3.1 它是什么

vLLM 是一个**推理引擎**：把模型加载进 GPU 做前后向计算，再把生成的 token 按流式吐出来。
官方文档第一句话就是这么定义它的：

> *「vLLM is a fast and easy-to-use library for LLM inference and serving.」*

仓库与 PyPI 上的描述是另一句：

> *「A high-throughput and memory-efficient inference and serving engine for LLMs」*

它的两项标志性工作：**PagedAttention**（论文 *Efficient Memory Management for Large
Language Model Serving with PagedAttention*，SOSP 2023）与 **V1 引擎架构**。
官方文档现在写的是：

> *「We have fully deprecated V0.」*

**V0 已经彻底移除，V1 是唯一的引擎**；v0.34.0 里连 Model Runner V1 也删掉了，
只剩 Model Runner V2 一个 GPU runner。**读 vLLM 源码时如果还按 V0 的结构去找文件，会找不到。**

它建在 PyTorch 与 transformers 之上——模型代码是 transformers 的，算子是 PyTorch 的，
**调度、显存管理、批处理策略是 vLLM 自己的**。

| 版本 | 发布日期 | 一句话 |
| --- | --- | --- |
| v0.34.0 | 2026-11-16 | 当前最新版；extensible KV cache 默认开，MRV2 成唯一 runner |
| v0.33.0 | 2026-11-02 | 只发 cu130 二进制 |
| v0.32.0 | 2026-10-18 | **最后一个带 cu129 二进制的版本** |

### 3.2 功能：它到底多做了什么

官方 README 把 vLLM 的能力列成两栏——「fast」与「flexible and easy to use」。
下面每一条都有官方出处：

| 能力 | 官方说法（逐字） |
| --- | --- |
| **分页注意力** | *「Efficient management of attention key and value memory with PagedAttention」* |
| **连续批处理** | *「Continuous batching of incoming requests, chunked prefill, prefix caching」* |
| **分块 prefill** | *「Chunked prefill allows vLLM to process large prefills in smaller chunks and batch them together with decode requests.」* |
| **前缀缓存** | *「caches the KV cache of existing queries, so that a new query can directly reuse the KV cache if it shares the same prefix」* |
| **分布式推理** | *「Tensor, pipeline, data, expert, and context parallelism for distributed inference」* |
| **投机解码** | *「Speculative decoding including n-gram, suffix, EAGLE, DFlash」* |
| **量化** | *「FP8, MXFP8/MXFP4, NVFP4, INT8, INT4, GPTQ/AWQ, GGUF, compressed-tensors, ModelOpt, TorchAO, and more」* |
| **结构化输出** | *「vLLM supports the generation of structured outputs using xgrammar or guidance as backends.」* |
| **LoRA** | *「Adapters can be efficiently served on a per-request basis with minimal overhead.」* |
| **多协议服务** | *「OpenAI-compatible API server, plus Anthropic Messages API and gRPC support」* |
| **模型覆盖面** | *「vLLM seamlessly supports 200+ model architectures on HuggingFace」* |

**这张表里真正改变架构的是前三项。** 传统推理按「请求」成批：一个请求进来，
凑够一批一起算，这一批里最慢的那个决定整批的延迟。连续批处理把粒度降到 token——
**每个 decode step 都可以换人**。这是 vLLM 吞吐与普通引擎拉开差距的主要原因。

分页注意力解决的是另一个问题：传统实现给每个请求预留一块连续的 KV 空间，
请求长度事先未知，**预留多了浪费，预留少了不够**。分页之后，KV 切成固定大小的块
（`--block-size`），按需分配。

**官方对它的定位是「drop-in replacement」**：

> *「vLLM can be deployed as a server that implements the OpenAI API protocol. This allows vLLM to be used as a drop-in replacement for applications using OpenAI API.」*

### 3.3 硬性要求

当前版本（v0.34.0）的官方要求：

| 项 | 要求 | 出处 |
| --- | --- | --- |
| 操作系统 | **Linux** | 安装页 prerequisites |
| Python | **3.11 – 3.14** | 安装页；PyPI `requires_python: <3.15,>=3.11` |
| NVIDIA GPU | **compute capability 7.5 或更高**（T4、RTX 20xx、A100、L4、H100、B200 等） | CUDA 安装页 requirements 段 |
| CUDA 版本 | release 二进制是 **CUDA 13.0** | *「vLLM release binaries are compiled with CUDA 13.0」* |
| 驱动版本 | CUDA 13 需要 **R580 或更新**的驱动 | *「CUDA 13 requires an R580 or newer driver」* |
| AMD ROCm | 6.3 或以上（v0.34.0 的发布产物是 ROCm 10.0） | ROCm 安装页 |
| 源码编译 | **GCC/G++ ≥ 13** | CUDA 安装页 |

**Windows 不支持原生运行**。官方原文：

> *「vLLM does not support Windows natively. To run vLLM on Windows, you can use the Windows Subsystem for Linux (WSL) with a compatible Linux distribution, or use some community-maintained forks.」*

**这一条对版本敏感**：Python 的下限、算力门槛每个版本都在动。
**装之前以当前安装页写的要求为准**。

同赛道 [本地 GPU 栈落地](../../L1-dev-environment/gpu-stack-deployment/index.md)
记的是 2026-12-02 那版的要求（Python 3.8–3.12、算力 7.0+），对应的是 v0.33.0；
本文这些数字以 **v0.34.0** 为准。

### 3.4 装

```bash
# 官方推荐：uv + 自动选 torch 后端
uv pip install vllm --torch-backend=auto

# 装 FlashInfer 的预编译 kernel
vllm download-kernels
```

**`vllm download-kernels` 不要省。** 官方解释：没有它，vLLM 会在启动时下载并编译
kernel，**在 Hopper 及更新的卡上要额外花好几分钟，Blackwell 上尤其明显**。

pip 版本（指定 CUDA 13.0 的 wheel 源）：

```bash
pip install vllm --extra-index-url https://download.pytorch.org/whl/cu130
vllm download-kernels
```

**官方明确建议装在全新的环境里**，原因是 CUDA 与 PyTorch 的 ABI 不兼容时，
报错会出现在很后面、很难定位。官方还提醒：**不要用 conda 装的 PyTorch**——
它会静态链接 NCCL，与 vLLM 使用的 NCCL 冲突。

**`--torch-backend=auto` 到底自动了什么**：官方文档说，uv 会「inspecting the installed
CUDA driver version」来挑 PyTorch 的索引。要指定具体后端就写
`--torch-backend=cu132`（或环境变量 `UV_TORCH_BACKEND=cu132`）。

**每个版本发了哪些 CUDA 变体，官方列在 `wheels.vllm.ai/<版本>/`**，
不用去猜。

**再强调一遍那件事**：vLLM 的 wheel 自带 PyTorch。官方文档的原话是

> *「The vLLM wheel bundles PyTorch and all required dependencies, and you should use the
> included PyTorch for compatibility.」*

**所以你 `pip install torch` 装的那个 PyTorch，vLLM 根本不用**（详见 §6.3）。

### 3.5 起服务

```bash
vllm serve <模型名> \
  --served-model-name <对外暴露的模型名> \
  --tensor-parallel-size 2 \
  --max-model-len 8192 \
  --enable-prefix-caching
```

最常调的参数（默认值取自官方配置类，**会随版本变，以 `vllm serve --help` 为准**）：

| 参数 | 默认值 | 含义 |
| --- | --- | --- |
| `--port` | **8000** | 监听端口 |
| `--host` | None | 监听地址（不指定时服务在 `http://localhost:8000`） |
| `--api-key` | None | 服务端校验的 key，可传多个以便轮换 |
| `--served-model-name` | 等于 `--model` | 对外暴露的模型名 |
| `--tensor-parallel-size` | 1 | 张量并行度（切成几卡） |
| `--pipeline-parallel-size` | 1 | 流水线并行度 |
| `--max-model-len` | None | 最大上下文长度，**不指定时从模型 config 自动推导** |
| `--max-num-seqs` | 128 | 单次迭代处理的序列数上限（官方说这个默认值主要供测试用，真实部署建议按 Engine 的建议设） |
| `--gpu-memory-utilization` | **1.0** | 显存利用比例（启用 extensible KV cache 时；否则 0.92） |
| `--enable-prefix-caching` | **True** | 前缀缓存，默认开 |
| `--enable-chunked-prefill` | **True** | 分块 prefill，V1 默认开 |
| `--block-size` | **64** | KV 块的 token 数（v0.34.0 起从 16 改为 64） |
| `--kv-cache-dtype` | auto | KV cache 的数据类型，可设 `fp8` 省显存 |
| `--quantization` / `-q` | None | 量化方法，不传则读模型 config 里的 `quantization_config` |
| `--dtype` | auto | auto 表示按模型选择 fp16 或 bf16 |
| `--load-format` | auto | 优先 safetensors，回退 pytorch bin |
| `--trust-remote-code` | False | 允许执行模型仓库里的自定义代码 |
| `--enable-auto-tool-choice` | False | 自动工具调用 |
| `--speculative-config` | None | 投机解码配置 |

**`--gpu-memory-utilization` 这一条变了，值得单独讲。** v0.34.0 把 extensible KV cache
设为默认开启，官方 release notes 的原话是：

> *「vLLM sizes the KV cache from memory actually free after warmup, so most models get a
> bigger cache and more throughput - in most cases you should now **remove
> `gpu_memory_utilization`** from your configs.」*

**换句话说，这个参数从「必调」变成了「一般不用管」。** 但它仍有代价——官方同时写明，
在部分模型上单 token 解码延迟会上升（H200 上并发 128 时 TPOT 增加 6–18%），
介意的话可以用 `--gpu-memory-utilization 0.9` 或 `--no-enable-extensible-kv-cache` 退回旧行为。

**官方给的参数自查方法**：

```bash
vllm serve --help=all          # 列出所有 flag
vllm serve --help=max-num-seqs # 查看单个参数
vllm serve --help=max          # 按关键字搜索
```

### 3.6 用：OpenAI 兼容接口

服务起来之后，它提供的是 OpenAI 风格的端点。官方文档列出的主要入口：

| 类别 | 端点 |
| --- | --- |
| 生成 | `/v1/chat/completions`、`/v1/completions`、`/v1/responses` |
| 向量与音频 | `/v1/embeddings`、`/v1/audio/transcriptions`、`/v1/audio/translations` |
| 其它协议 | `/v1/messages`（Anthropic）、`/v2/embed`（Cohere）、`/rerank` |
| 模型与令牌 | `/v1/models`、`/tokenize`、`/detokenize`、`/tokenizer_info` |
| 运维 | `/health`、`/health_generate`、`/metrics`、`/version`、`/load` |

官方示例（curl）：

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
      "model": "Qwen/Qwen2.5-1.5B-Instruct",
      "messages": [
          {"role": "system", "content": "You are a helpful assistant."},
          {"role": "user", "content": "Who won the world series in 2020?"}
      ]
  }'
```

官方示例（Python 客户端）：

```python
from openai import OpenAI

client = OpenAI(
    api_key="EMPTY",
    base_url="http://localhost:8000/v1",
)

chat_response = client.chat.completions.create(
    model="Qwen/Qwen2.5-1.5B-Instruct",
    messages=[
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "Tell me a joke."},
    ],
)
print(chat_response)
```

**「OpenAI 兼容」有几个必须说清的限定。** 官方文档逐条列了：

| 参数 / 行为 | 官方口径 |
| --- | --- |
| `suffix` | **只对 fill-in-the-middle 类模型支持**（官方举例 DeepSeek V4） |
| `user` | **被忽略** |
| `image_url.detail` | **不支持** |
| `parallel_tool_calls` | 设 `false` 时才保证每次只返回 0 或 1 个 tool call |
| 未提供 chat template 的模型 | chat 请求会**全部报错**，要用 `--chat-template` 指定 |
| `generation_config.json` | **默认会被应用**，可能覆盖默认采样参数；要关用 `--generation-config vllm` |
| 一个端口托管几个模型 | **一个**——官方说明多模型要起多个实例再在外面加一层路由 |

**协议兼容不等于能力等价**，这一条本赛道已经算过账，见
[本地推理与自托管](../../L1-dev-environment/local-inference-and-self-hosting/index.md)。

### 3.7 一个必须知道的安全边界

`--api-key` **不保护所有端点**。官方原文：

> *「API key authentication does not protect every endpoint. The `--api-key` option (or
> `VLLM_API_KEY` environment variable) only authenticates requests to endpoints under the
> `/v1`, `/v2`, `/inference`, and `/cohere` path prefixes. Other endpoints on the same HTTP
> server are **not** authenticated ... **Do not rely on `--api-key` alone to secure vLLM.**」*

**同一个 HTTP 服务上，`/metrics`、`/health`、LoRA 动态加载这些端点都不校验 key。**
要对外暴露这个服务，网络层与鉴权层得自己补。

### 3.8 容器：生产里更常见的形态

```bash
docker run --runtime nvidia --gpus all \
  -v ~/.cache/huggingface:/root/.cache/huggingface \
  -p 8000:8000 \
  --ipc=host \
  vllm/vllm-openai:latest \
  --model Qwen/Qwen3-0.6B
```

**`--ipc=host` 是给张量并行用的**：官方说明这个参数（或 `--shm-size`）让容器能访问
主机的共享内存。多卡 TP 时少了它会出问题。

**镜像标签有过一次变更，这是个坑**：官方文档说，默认 CUDA 镜像基于 Ubuntu 24.04，
**单独的 `-ubuntu2404` 标签不再发布**——要用 `latest` 或 `v<版本>`，
架构相关的标签用 `latest-x86_64` / `v<版本>-aarch64` 这种。
网上大量旧教程还在用 `latest-ubuntu2404`，照抄会拉不到或者拉到别的东西。

**把模型目录挂进容器也别省**：模型文件不在容器里可见的话，
vLLM 会去 Hugging Face 现拉一遍，浪费带宽，还可能拉的是另一个量化版本。

### 3.9 观测

`/metrics` 暴露 Prometheus 指标，与运维直接相关的几个：

| 指标 | 看什么 |
| --- | --- |
| `vllm:gpu_cache_usage_perc` | GPU 缓存占用率——逼近 1 就是快满了 |
| `vllm:gpu_prefix_cache_hit_rate` | 前缀缓存命中率 |
| `vllm:time_to_first_token_seconds` | 首 token 延迟 |

完整的观测口径见 [Agent、工具调用与推理服务](../../L5-agent-serving/agent-and-inference-serving/index.md)。

### 3.10 本节要点

- vLLM 与 PyTorch 分工明确：**PyTorch 管一次前向怎么算，vLLM 管一批请求怎么排**；
- 分页注意力 + 连续批处理 + 分块 prefill 是它与普通引擎拉开差距的三项；
- **V0 已被彻底移除**，v0.34.0 连 Model Runner V1 也删了，读源码别按老结构找文件；
- **默认值会变**：`--enable-prefix-caching` 与 `--enable-chunked-prefill` 现在默认开，
  `--gpu-memory-utilization` 默认 1.0 且官方建议多数情况下直接删掉；
- **`--api-key` 不保护全部端点**，只对外暴露时不能只靠它。

---

## 四、Ollama：把模型跑起来

### 4.1 它是什么

官方首页对自己的定义是这么写的：

> *「Ollama is the easiest way to run and build with open AI models locally or in the
> cloud on macOS, Windows, and Linux.」*

**它底下是 llama.cpp。** 这不是社区传言，是官方 README 里「Supported backends」
一节写着的：

> *「llama.cpp project founded by Georgi Gerganov.」*

模型格式也因此是 GGUF——`/api/tags` 返回的 `details.format` 字段值就是 `gguf`。

**理解这一层，后面的取舍都是自然结果**：格式不通用、量化默认、
显存不够会摊到多卡或落回内存。

**它现在已经不只是「本地服务」了。** 官方文档首页就是这么划的三条线：
「Use open models in your desktop apps and coding agents, or build them into your
application.」

| 用法 | 入口 |
| --- | --- |
| 桌面应用里的模型 | ollama.com 桌面端 |
| 编程智能体 | `ollama launch claude`（也支持 Codex、OpenCode、VS Code、Droid） |
| 在自己应用里调模型 | REST API（本地或云端） |

当前正式版是 **v0.40.21（2026-12-04 发布）**，最新预发布是 v0.40.22-rc0。

### 4.2 功能

| 能力 | 说明 |
| --- | --- |
| **模型库** | 官方维护的常用模型集合，一条 `pull` 就能下载 |
| **Modelfile** | 用几行声明把「模型 + 参数 + 系统提示 + 模板」打包成一个新模型 |
| **本地 REST API** | `/api/chat`、`/api/generate`、`/api/embed` 等 |
| **OpenAI 兼容子集** | `/v1/chat/completions`、`/v1/responses`、`/v1/embeddings` |
| **Anthropic 兼容** | `/v1/messages`，可以直接当 Claude Code 的后端 |
| **云端 API** | `https://ollama.com/api` 与 `https://ollama.com/v1`，用 `OLLAMA_API_KEY` |
| **工具调用** | `tools` 字段，模板要支持 `{{ .Tools }}` |
| **结构化输出** | `format` 可以给 `"json"` 或一个 JSON schema |
| **Embedding** | `/api/embed`，返回 L2 归一化向量，维度随模型（典型 384–1024） |
| **思考模型** | 请求带 `think` 字段，响应里 `message.thinking` 单独给推理过程 |
| **跨平台** | Linux、macOS、Windows，CPU 也能跑 |

### 4.3 装

Linux 上的官方安装脚本：

```bash
curl -fsSL https://ollama.com/install.sh | sh
```

**一个容易忽略的点**：Linux 文档把 CUDA 驱动列成 **"Install CUDA drivers (optional)"**。
官方在故障排查文档里的原话是：

> *「Ollama includes multiple LLM libraries compiled for different GPUs and CPU
> vector features.」*

**也就是说，CUDA/ROCm 运行库是预编译内置的，用户要自己装的是驱动，不是完整 Toolkit。**

官方文档写明的 NVIDIA 显卡要求：

> *「Ollama supports Nvidia GPUs with compute capability 5.0+ and driver version 550 and
> newer. Nvidia GPUs with compute capability 5.0 through 6.2 require driver version 570 or
> newer.」*

**驱动版本不够时，Ollama 会退到 CPU 上跑**——不会报错，但你会以为「怎么这么慢」。
排查 Ollama 性能问题的第一件事是先看 `ollama ps` 的 PROCESSOR 列。

### 4.4 用：几条命令

```bash
# 拉模型（默认是量化过的版本）
ollama pull gemma4

# 直接开聊
ollama run gemma4

# 看本地有哪些模型
ollama ls

# 看哪些模型此刻驻留在内存里
ollama ps

# 立刻把某个模型从内存里卸掉
ollama stop gemma4

# 启动服务端
ollama serve
```

**`ollama ps` 的输出格式是 `NAME ID SIZE PROCESSOR UNTIL`**，PROCESSOR 列有三种取值：

| 显示 | 含义 |
| --- | --- |
| `100% GPU` | 整个模型在显存里 |
| `100% CPU` | 整个模型在系统内存里 |
| `48%/52% CPU/GPU` | 两边各占一部分 |

这一列能回答一个常见问题：「我刚才明明跑过它，怎么现在又慢起来了」——
因为模型被换出内存了。**默认驻留 5 分钟**，`keep_alive` 参数或 `OLLAMA_KEEP_ALIVE`
环境变量可以改这个时间。

CLI 里还有两个新面孔：`ollama launch` 用来配置并启动外部集成，
`ollama signin` / `signout` 用来登录 ollama.com（推送模型、拉私有模型、跑云端模型）。

### 4.5 用：Modelfile，把配置固化成模型

Ollama 的一个特色是**模型不只是权重，还是一份配置**。

```dockerfile
FROM gemma4
PARAMETER temperature 0.7
PARAMETER num_ctx 8192
SYSTEM 你是一个严谨的后端工程师，回答用中文，先给结论再给理由。
```

```bash
ollama create my-assistant -f Modelfile
ollama run my-assistant
```

**`FROM` 有三种写法**，这一点在换模型格式时会用到：

| 写法 | 从哪来 |
| --- | --- |
| `FROM llama3.2` | 从模型库里已有的模型派生 |
| `FROM /path/to/safetensors/dir` | 从 safetensors 权重目录 |
| `FROM ./model-*.gguf` | 从 GGUF 文件（分片用通配符） |

**指令集**（官方当前版本）：`FROM`、`PARAMETER`、`TEMPLATE`、`SYSTEM`、`LICENSE`、
`MESSAGE`、`REQUIRES`、`CAPABILITY`。**没有 `ADAPTER`**——那是更早期的指令。

参数默认值里有两个容易记错的：

| 参数 | 默认值 |
| --- | --- |
| `num_ctx` | **2048** |
| `temperature` | **0.8** |
| `top_k` | 40 |
| `top_p` | 0.9 |
| `num_predict` | -1（不限） |
| `draft_num_predict` | 4（投机解码） |

### 4.6 用：本地 API

默认监听 `127.0.0.1:11434`。

```bash
curl http://localhost:11434/api/chat -d '{
  "model": "gemma4",
  "messages": [{"role": "user", "content": "你好"}],
  "stream": false
}'
```

**原生端点**（当前 openapi.yaml 里的全集）：

| 端点 | 用途 |
| --- | --- |
| `/api/generate` | 单轮生成 |
| `/api/chat` | 对话 |
| `/api/embed` | 生成向量 |
| `/api/tags` | 列出本地模型 |
| `/api/ps` | 列出运行中的模型 |
| `/api/show` | 查看模型信息（模板、参数、能力） |
| `/api/create` / `/api/copy` / `/api/delete` | 模型的建、复制、删 |
| `/api/pull` / `/api/push` | 模型的拉、推 |
| `/api/blobs/:digest` | 查 blob 是否存在（HEAD）／上传 blob（POST） |
| `/api/version` | 版本号 |

**旧的 `/api/embeddings` 已被 `/api/embed` 取代**，官方原话是
「this endpoint has been superseded by `/api/embed`」。

**兼容层有三个**：

| 层 | 端点 |
| --- | --- |
| OpenAI | `/v1/chat/completions`、`/v1/completions`、`/v1/models`、`/v1/embeddings`、`/v1/responses`、`/v1/audio/speech` 等 |
| Anthropic | `/v1/messages` |
| Ollama 云端 | `https://ollama.com/api` 与 `https://ollama.com/v1` |

本地服务上 OpenAI 客户端需要带一个 `api_key`，但**官方明确说它会被忽略**。

### 4.7 存储布局：模型在哪儿

**存放位置分平台**，这一条容易记错：

| 平台 | 路径 |
| --- | --- |
| Linux | **`/usr/share/ollama/.ollama/models`** |
| macOS | `~/.ollama/models` |
| Windows | `C:\Users\%username%\.ollama\models` |

Linux 用标准安装脚本装的时候，这个目录属于 `ollama` 用户，换目录后要
`sudo chown -R ollama:ollama <directory>`。

目录结构是**清单 + 内容寻址的 blob**：

```
models/
├── manifests/       模型清单（记着它由哪些 blob 组成、参数是什么）
├── manifests-v2/    新版清单目录
└── blobs/           blobs/sha256-<64位hex>，按内容哈希存放的实际数据
```

blob 的文件名规则在源码里是 `^sha256-[0-9a-fA-F]{64}$`。

**这套布局是「同一个模型 + 不同参数」能共享权重的原因**：参数记在清单里，
权重存在 blob 里被多个清单引用。

常用的环境变量：

| 变量 | 作用 |
| --- | --- |
| `OLLAMA_MODELS` | 改模型存储位置 |
| `OLLAMA_HOST` | 改监听地址（默认只绑 `127.0.0.1`） |
| `OLLAMA_KEEP_ALIVE` | 模型在内存里驻留多久 |
| `OLLAMA_CONTEXT_LENGTH` | 默认上下文长度 |
| `OLLAMA_NUM_PARALLEL` | 每个模型同时处理的并行请求数上限 |
| `OLLAMA_MAX_LOADED_MODELS` | 同时驻留的模型数上限（默认是 GPU 数的 3 倍） |
| `OLLAMA_NO_CLOUD` | 设为 1 禁用云功能 |

### 4.8 坑

**坑一：OpenAI 兼容是子集，不是等价。**

官方文档开头就写着「Ollama supports a subset of the OpenAI API」。
具体哪些字段不认，官方逐条列了：

| 端点 | 官方标注不支持的东西 |
| --- | --- |
| `/v1/chat/completions` | `tool_choice`、`logit_bias`、`user`、`n`；**Logprobs** |
| `/v1/completions` | `best_of`、`echo`、`logit_bias`、`user`、`n`；**Logprobs** |
| `/v1/embeddings` | `user`；token 数组形式的 `input` |

图片**只支持 base64，不支持 Image URL**。

**坑二：`/v1/responses` 只支持无状态。**

官方原文：

> *「Ollama supports the OpenAI Responses API. Only the non-stateful flavor is supported
> (i.e., there is no `previous_response_id` or `conversation` support).」*

**坑三：上下文长度有四套口径，别混。**

| 入口 | 怎么设 |
| --- | --- |
| 服务端默认 | `OLLAMA_CONTEXT_LENGTH=8192 ollama serve` |
| 交互式会话 | `/set parameter num_ctx 4096` |
| 原生 API | 请求里的 `options.num_ctx` |
| **OpenAI 兼容层** | **没有这个字段**，只能建 Modelfile 再 `ollama create` |

官方还有一张按显存给默认档位的表：**显存小于 24 GiB 给 4k，24–48 GiB 给 32k，
48 GiB 以上给 256k**。

**坑四：并行请求会撑大上下文。**

官方原文：「Parallel request processing for a given model results in increasing the
context size by the number of parallel requests.」2K 上下文配 4 个并行请求，
实际会变成 8K 上下文并额外占显存。

**`OLLAMA_NUM_PARALLEL` 在非 MLX 后端上默认是 1**，也就是说默认不并行。

**坑五：驱动版本不够会静默退回 CPU。**

见 §4.3。现象是「能用，但很慢」。

**坑六：模型格式与 vLLM 不通用。**

见 §6.1。

### 4.9 本节要点

- Ollama 是**把 llama.cpp 封装成好用的运行时**：模型库 + Modelfile + API + 跨平台安装；
- Linux 上**只要驱动、不要 Toolkit**，但**驱动版本不够会静默退回 CPU**；
- **OpenAI 兼容是子集**：`tool_choice`、`logit_bias`、`user`、`n` 不支持，
  `/v1/responses` 只支持无状态；
- 上下文长度有四套入口，**OpenAI 兼容层那一套不存在**；
- 并行请求会成倍撑大上下文，而默认并行度是 1。


## 五、怎么选：它们不在同一层，所以不是三选一

把三层摊开，选择就清楚了：

| 你要做的事 | 用哪个 | 为什么 |
| --- | --- | --- |
| 训练、微调、改模型结构 | **PyTorch** | 只有这一层有自动微分 |
| 写自定义算子或 CUDA 扩展 | **PyTorch** + nvcc | 扩展走的是 nvcc 那条编译链（见 [nvcc 是什么](../../L1-dev-environment/nvcc-and-cuda-compilation/index.md)） |
| 个人本地点个模型就聊 | **Ollama** | 一条命令装好，模型库现成，量化默认 |
| 单机或多卡上扛并发的服务 | **vLLM** | 分页注意力 + 连续批处理是它的核心 |
| 要一个 OpenAI 兼容接口 | **vLLM** 或 **Ollama** | 两者都提供，但覆盖范围不同（见 §4.8 与 §6.2） |
| 要结构化输出、工具调用 | **两者都支持** | Ollama 用 `format` 与 `tools` 字段；vLLM 用 `response_format` 与 `tools` |
| 要在高并发下复用前缀、省算力 | **vLLM** | 前缀缓存与连续批处理是它与普通引擎拉开差距的机制 |
| 显存只有 8G、想先试试 | **Ollama** | 模型库里的模型默认就是 Q4_K_M 这类量化版本 |
| 模型权重装不进显存 | **Ollama** | 放不下就摊到多张卡，或者落回系统内存 |

### 5.1 这张表不是官方结论

**先说清出处**：vLLM 的官方文档里**没有任何把 vLLM 与 Ollama 做对比的内容**——
检索整个文档目录，只有两处顺带提到 Ollama，都是在介绍第三方前端（LobeChat、Open WebUI）。
Ollama 的官方文档同样没有这类对比。

**所以上面这张表是本文的判断，不是某个项目官方给出的结论。** 判据是三样：
各自官方文档写明的功能边界、各自的模型文件格式、各自定位的目标场景。

### 5.2 两条典型链路

```
   训练 / 微调                      部署
  ┌───────────┐   safetensors   ┌───────────┐   OpenAI 兼容 API
  │ PyTorch   │ ─────────────→ │  vLLM     │ ──────────────────→  你的应用
  │ + PEFT/TRL│                 │ + Docker  │
  └───────────┘                 └───────────┘
```

```
   HF 权重 ──→ 转换（llama.cpp 的 convert_hf_to_gguf.py）──→ GGUF
                                                              │
                                                    ┌─────────┴─────────┐
                                                    │  Ollama           │
                                                    │ 本地聊天 / 小工具  │
                                                    └───────────────────┘
```

**两条链路不互通**：上面那条的模型文件是 safetensors，下面那条是 GGUF。要换运行时，
要么换模型文件，要么换运行时——**这一条是本文最容易被忽略的实际成本**（见 §6.1）。

### 5.3 一个常见误解要拆开

「我要不要装 PyTorch？」这个问题本身提得不好——**取决于你要不要写代码**。

- 只做**调用**（应用侧发请求）：装 vLLM 或 Ollama 就够，PyTorch 是它们自己拉进去的依赖；
- 要做**定制**（微调、写算子、改调度）：PyTorch 是你直接 import 的东西，必须自己装对版本。

---

## 六、混用时的三个真问题

### 6.1 模型文件格式不通用

| 运行时 | 吃的模型文件 |
| --- | --- |
| vLLM | Hugging Face 格式（safetensors），或指向本地模型目录 |
| Ollama | **GGUF**（通过 `Modelfile` 的 `FROM` 声明） |
| PyTorch / transformers | Hugging Face 格式（safetensors） |

**后果**：vLLM 上跑得很好的模型，不能直接 `ollama run`；反过来也不行。
中间需要一次格式转换，而转换不是无损的——量化会掉精度。

**这不是本文的推论，是架构决定的**：Ollama 底下是 llama.cpp，llama.cpp 的模型格式就是
GGUF（见 [工具地图](../../L1-dev-environment/dev-toolchain-map/index.md) 里那份读码路径表）。

### 6.2 「OpenAI 兼容」不等于能力等价

这一条在 [本地推理与自托管](../../L1-dev-environment/local-inference-and-self-hosting/index.md)
里已经算过账，本文只补具体的差异。**两个本地运行时都提供 OpenAI 风格的端点，
但字段级别的支持集合不是一回事。**

| 维度 | vLLM | Ollama |
| --- | --- | --- |
| 官方口径 | 「Our Chat API is compatible with OpenAI's Chat Completions API」 | 「Ollama supports a subset of the OpenAI API」 |
| `tool_choice` | 支持（配 `--enable-auto-tool-choice`） | **不支持** |
| `user` | **被忽略** | **不支持** |
| Logprobs | 支持（`logprobs` 请求字段） | **不支持** |
| 图片的 URL 形式 | **不支持** | **不支持**（只收 base64） |
| 运行时改上下文长度 | 引擎侧 `--max-model-len` 启动时定 | **OpenAI 兼容层没有这个字段** |

**对你的影响很直接：用同一套代码切本地和云端时，不能靠改 `base_url` 就完事。**
上面每一行都是一个开关，代码里得显式判断。

### 6.3 CUDA 变体与驱动容易错位

三个项目的 CUDA 约束各不相同，凑在一起最容易出错：

| 项目 | CUDA 相关的要求 |
| --- | --- |
| PyTorch 2.15.0 | 只有 **cu132 / cu134** 两个变体，cu130 索引停在 2.14.1 |
| vLLM v0.34.0 | release 二进制编译于 **CUDA 13.0**，要 **R580+** 驱动 |
| Ollama | 预编译内置 LLM 库，只要**驱动 550+**（算力 5.0–6.2 要 570+） |

**这里有一处特别容易踩的坑**：vLLM 的 wheel **自带 PyTorch**。官方安装文档的原话是
「The vLLM wheel bundles PyTorch and all required dependencies, and you should use
the included PyTorch for compatibility.」

**也就是说，你 `pip install torch` 装的那个 PyTorch，vLLM 根本不用。**
你按 PyTorch 官方索引挑的 cu 编号，对 vLLM 没有任何约束力。

**要记住的纪律只有一条：不要自己拼版本组合**，一律以各项目官方安装页指明的
`--index-url` 为准。相关细节本赛道另有专文：
[本地 GPU 栈落地](../../L1-dev-environment/gpu-stack-deployment/index.md)。

---

## 七、边界与小结

本文讲的是**这三个软件各自是什么、怎么用、什么时候用哪个**。它没讲：

- 显存怎么算 → [本地推理与自托管](../../L1-dev-environment/local-inference-and-self-hosting/index.md)
- 驱动、CUDA、容器怎么装 → [本地 GPU 栈落地](../../L1-dev-environment/gpu-stack-deployment/index.md)
- 编译流水线与自定义扩展 → [nvcc 是什么](../../L1-dev-environment/nvcc-and-cuda-compilation/index.md)
- 推理服务的旋钮与观测 → [Agent、工具调用与推理服务](../../L5-agent-serving/agent-and-inference-serving/index.md)
- 该读哪些源码 → [大模型开发的工具地图](../../L1-dev-environment/dev-toolchain-map/index.md)

五条带走的：

1. **三者不同层，不是三选一**：PyTorch 是你写代码时用的库，vLLM 和 Ollama 是你把模型交出去时用的服务。判断题应该问「我在写代码还是在交服务」。
2. **Ollama 底下是 llama.cpp，vLLM 底下是 PyTorch**：这决定了模型文件格式不通用，换运行时要付转换的代价。
3. **PyTorch 的自动微分只对训练有意义**：纯推理场景你几乎不直接用它，但它决定了你能不能微调、能不能写算子。
4. **「OpenAI 兼容」只保证协议，不保证字段**：`tool_choice`、`logit_bias`、`user`、`n`、
   Logprobs 在 Ollama 上都没有；切本地和云端要按能力开关走。
5. **版本组合别自己拼**：PyTorch 2.15 只发 cu132 / cu134，vLLM 的 wheel 自带 PyTorch，
   CUDA 变体与驱动的错位是安装失败的头号原因，一律照官方安装页的 `--index-url` 走。

---

## 引用

本文涉及的版本号、默认参数、端点清单与能力限制，全部取自以下官方来源
（核对时间：2026-12-05）。**凡是官方文档没有写明的，本文不写。**

| 事实 | 出处 |
| --- | --- |
| vLLM 的官方定义「a fast and easy-to-use library for LLM inference and serving」；仓库与 PyPI 的描述「A high-throughput and memory-efficient inference and serving engine for LLMs」；标语「Easy, fast, and cheap LLM serving for everyone」 | [vLLM — 文档首页](https://docs.vllm.ai/en/latest/) |
| 支持 200+ 模型架构；「drop-in replacement for applications using OpenAI API」；官方 curl 与 Python 客户端示例 | [vLLM — Quickstart](https://docs.vllm.ai/en/latest/getting_started/quickstart/) |
| PagedAttention、连续批处理、分块 prefill、前缀缓存、分布式并行、投机解码、量化格式、结构化输出、LoRA、多协议服务的逐字表述 | [vLLM — 文档首页的功能清单](https://docs.vllm.ai/en/latest/) |
| PagedAttention 的论文（*Efficient Memory Management for Large Language Model Serving with PagedAttention*，SOSP 2023） | [arXiv:2309.06180](https://arxiv.org/abs/2309.06180) |
| 「We have fully deprecated V0.」；V1 的硬件支持状态；已移除的特性（`best_of`、per-request logits processors、GPU↔CPU KV cache swapping）；未支持的模型类型 | [vLLM — V1 指南](https://docs.vllm.ai/en/latest/usage/v1_guide/) |
| 版本 **v0.34.0（2026-11-16）**；extensible KV cache 默认开启且官方建议「多数情况下把 `gpu_memory_utilization` 从配置里删掉」；Model Runner V1 移除、MRV2 成为唯一 GPU runner；默认 `--block-size` 从 16 改为 64；`huggingface_hub >= 2.0.0`；发布产物为 ROCm 10.0 | [vLLM v0.34.0 Release Notes](https://github.com/vllm-project/vllm/releases/tag/v0.34.0) |
| Python **3.11 – 3.14**；release 二进制编译于 **CUDA 13.0**；「vLLM 0.32.0 is the last release with CUDA 12.9 binaries」；nightly 默认 CUDA 13.2；`vllm download-kernels` 的用途（避免启动时编译 kernel，Hopper 与 Blackwell 上额外耗时数分钟）；conda 装的 PyTorch 静态链接 NCCL 会与 vLLM 冲突；建议装在全新环境 | [vLLM — GPU 安装（CUDA 细节）](https://raw.githubusercontent.com/vllm-project/vllm/main/docs/getting_started/installation/gpu.cuda.inc.md) |
| `--torch-backend=auto` 通过「inspecting the installed CUDA driver version」自动选 PyTorch 索引，`--torch-backend=cu132` 可指定；各版本的 CUDA 变体清单在 `wheels.vllm.ai/<版本>/`；**「The vLLM wheel bundles PyTorch and all required dependencies, and you should use the included PyTorch for compatibility.」** | [vLLM — GPU 安装](https://docs.vllm.ai/en/latest/getting_started/installation/gpu.html) |
| NVIDIA GPU **compute capability 7.5+**；CUDA 13 需要 **R580+** 驱动、兼容模式支持 R535/R570；**「vLLM does not support Windows natively」**（只能走 WSL 或社区分支）；ROCm 6.3+；源码编译需 **GCC/G++ ≥ 13**；镜像标签规则（「Separate `-ubuntu2404` release tags are no longer published」） | [vLLM — GPU 安装](https://raw.githubusercontent.com/vllm-project/vllm/main/docs/getting_started/installation/gpu.md) |
| 各 CLI 参数的**准确名称、默认值与含义**（`--port` 8000、`--host`、`--api-key`、`--served-model-name`、`--tensor-parallel-size`、`--pipeline-parallel-size`、`--max-model-len`、`--max-num-seqs`、`--gpu-memory-utilization`、`--enable-prefix-caching`、`--enable-chunked-prefill`、`--block-size`、`--kv-cache-dtype`、`--quantization`、`--dtype`、`--load-format`、`--trust-remote-code`、`--enable-auto-tool-choice`、`--speculative-config`）；`vllm serve --help` 的分组查询用法 | [vLLM — CLI 指南](https://github.com/vllm-project/vllm/blob/main/docs/cli/README.md) 与 [vLLM — 引擎参数](https://docs.vllm.ai/en/latest/configuration/engine_args/) |
| 端点清单；「The server currently hosts **one model at a time**」；`generation_config.json` 默认生效、可用 `--generation-config vllm` 关闭；`/health_generate` 的就绪语义 | [vLLM — Serving 端点总览](https://docs.vllm.ai/en/latest/serving/online_serving/) |
| `suffix` 只支持 fill-in-the-middle 类模型、`user` 被忽略、`image_url.detail` 不支持、`parallel_tool_calls=false` 时保证 0 或 1 个 tool call；「Our Chat API is compatible with OpenAI's Chat Completions API」；`logprobs` 请求字段 | [vLLM — OpenAI 兼容服务器](https://docs.vllm.ai/en/latest/serving/online_serving/openai_compatible_server/) |
| 「API key authentication does not protect every endpoint」——`--api-key` 只覆盖 `/v1`、`/v2`、`/inference`、`/cohere` 四个前缀，「Do not rely on `--api-key` alone to secure vLLM」 | [vLLM — 安全](https://docs.vllm.ai/en/latest/usage/security/) |
| 官方镜像名 `vllm/vllm-openai`、标签方案、`--ipc=host` 的用途（张量并行需要共享内存）、模型缓存挂载、非 root 运行方式 | [vLLM — Docker](https://docs.vllm.ai/en/latest/deployment/docker/) |
| 特性之间的互斥关系（LoRA × 投机解码不支持、pooling × 前缀缓存不适用等） | [vLLM — 特性矩阵](https://docs.vllm.ai/en/latest/features/) |
| `/metrics` 暴露的 Prometheus 指标（`vllm:gpu_cache_usage_perc`、`vllm:gpu_prefix_cache_hit_rate`、`vllm:time_to_first_token_seconds`） | [vLLM — OpenAI 兼容服务器](https://docs.vllm.ai/en/latest/serving/online_serving/openai_compatible_server/) |
| PyTorch 的官方定义「an optimized tensor library for deep learning using GPUs and CPUs」；官网定位「End-to-end Machine Learning Framework」；核心组件（Tensor / Autograd / Neural Network API / DataLoaders）的逐字定义 | [PyTorch 2.15 文档首页](https://docs.pytorch.org/docs/2.15/index.html)、[PyTorch — Features](https://pytorch.org/features/) 与 [PyTorch Main Components](https://docs.pytorch.org/docs/2.15/user_guide/pytorch_main_components.html) |
| 当前稳定版 **2.15.0（2026-10-28）**；Python 最低提到 **3.11**（不再发布 cp310）；**2.15 只构建 cu132 / cu134**，PyPI 默认 wheel 用 CUDA 13.2，cu126 与 cu130 停建；CUDA 13 wheel 需驱动 **≥ 580** 与 **sm_75** 以上的 GPU | [PyTorch v2.15.0 Release](https://github.com/pytorch/pytorch/releases/tag/v2.15.0) |
| 官方安装命令（`pip install torch`、`--index-url https://download.pytorch.org/whl/cu134`、要留在 CUDA 12.6 / 13.0 就把版本钉在 2.14） | [PyTorch v2.15.0 Release](https://github.com/pytorch/pytorch/releases/tag/v2.15.0) |
| PyTorch 2.15.0 的 Python 标签（cp311–cp315）与 CUDA 变体（cu132 / cu134）；cu130 索引下 torch 的最高版本为 2.14.1 | [PyTorch 官方 wheel 分发索引](https://download.pytorch.org/whl/torch/)、[cu130 索引](https://download.pytorch.org/whl/cu130/torch/) 与 [cu132 索引](https://download.pytorch.org/whl/cu132/torch/) |
| `torch.amp` 的官方用法：`autocast` 只包前向、「Backward passes under autocast are not recommended」；`torch.cuda.amp.autocast` 已弃用；`GradScaler` 防下溢的原理；fp16 上界 65504 与 bf16 预训练模型在 fp16 下溢/溢出的警告 | [PyTorch 2.15 — Automatic Mixed Precision](https://docs.pytorch.org/docs/2.15/amp.html) 与 [Mixed precision numerical stability](https://docs.pytorch.org/docs/2.15/notes/amp_examples.html) |
| 「BFloat16 is only available on Ampere type GPUs」；「use BF16 if you have an Ampere architecture GPU」 | [PyTorch — Efficient Large Scale Training](https://pytorch.org/blog/efficient-large-scale-training-with-pytorch/) |
| `torch.compile` 的官方定位与 TorchDynamo / TorchInductor / AOT Autograd 三层；冷启动编译耗时「seconds to minutes for common models」；graph break 的定义与「may cause unexpected slowness」 | [PyTorch 2.15 — torch.compiler](https://docs.pytorch.org/docs/2.15/user_guide/torch_compiler/torch.compiler.html)、[Reducing compile time](https://docs.pytorch.org/docs/2.15/user_guide/torch_compiler/compile/programming_model.reducing_compile_time.html) 与 [Graph breaks](https://docs.pytorch.org/docs/2.15/user_guide/torch_compiler/compile/programming_model.graph_breaks_index.html) |
| DDP「transparently performs distributed data parallel training」；FSDP「A wrapper for sharding module parameters across data parallel workers」与 ZeRO Stage 3 溯源；FSDP2 的官方定位与 per-parameter sharding；`torch.distributed.launch` 让位给 `torchrun` | [PyTorch 2.15 — DDP notes](https://docs.pytorch.org/docs/2.15/notes/ddp.html)、[FSDP](https://docs.pytorch.org/docs/2.15/fsdp.html)、[FSDP2 `fully_shard`](https://docs.pytorch.org/docs/2.15/distributed.fsdp.fully_shard.html) 与 [Distributed](https://docs.pytorch.org/docs/2.15/distributed.html) |
| 「Such files will be detected and compiled with `nvcc` rather than the C++ compiler」；`extra_cuda_cflags` 转发给 nvcc；`CUDA_HOME` 环境变量；`load_inline` 需要的编译工具链不随 torch 安装提供 | [PyTorch 2.15 — torch.utils.cpp_extension](https://docs.pytorch.org/docs/2.15/cpp_extension.html) |
| Ollama 的官方定义「Ollama is the easiest way to run and build with open AI models locally or in the cloud on macOS, Windows, and Linux.」；README 的「Start building with open models」；文档首页把使用面分成桌面应用、编程智能体、集成进自己应用三条 | [Ollama 官网](https://ollama.com/)、[Ollama GitHub README](https://github.com/ollama/ollama/blob/main/README.md) 与 [Ollama 文档首页](https://docs.ollama.com/) |
| 「Supported backends — llama.cpp project founded by Georgi Gerganov.」；GGUF 导入流程与「Ollama does not quantize GGUF models during import.」；`details.format` 的值为 `gguf` | [Ollama — README](https://github.com/ollama/ollama/blob/main/README.md)、[Ollama — Import a model](https://docs.ollama.com/import) 与 [Ollama — List models](https://docs.ollama.com/api/tags) |
| 版本 **v0.40.21（2026-12-04）** 与预发布 **v0.40.22-rc0** | [Ollama Releases](https://github.com/ollama/ollama/releases) 与 [releases.atom](https://github.com/ollama/ollama/releases.atom) |
| NVIDIA 显卡要求「compute capability 5.0+ and driver version 550 and newer」「compute capability 5.0 through 6.2 require driver version 570 or newer」；`CUDA_VISIBLE_DEVICES` 的用法 | [Ollama — GPU support](https://docs.ollama.com/gpu) |
| 「Ollama includes multiple LLM libraries compiled for different GPUs and CPU vector features.」；`OLLAMA_LLM_LIBRARY`；Linux 文档里「Install CUDA drivers (optional)」 | [Ollama — Troubleshooting](https://docs.ollama.com/troubleshooting) 与 [Ollama — Linux](https://docs.ollama.com/linux) |
| CLI 命令（`run` / `launch` / `pull` / `rm` / `ls` / `create` / `ps` / `stop` / `serve` / `signin` / `signout` / `show` / `cp`）；多行输入与多模态的写法 | [Ollama — CLI reference](https://docs.ollama.com/cli) |
| Modelfile 指令表（`FROM` / `PARAMETER` / `TEMPLATE` / `SYSTEM` / `LICENSE` / `MESSAGE` / `REQUIRES` / `CAPABILITY`）；`FROM` 的三种写法；参数默认值（`num_ctx` 2048、`temperature` 0.8、`top_k` 40、`top_p` 0.9、`num_predict` -1、`draft_num_predict` 4） | [Ollama — Modelfile reference](https://docs.ollama.com/modelfile) 与 [Ollama — Template](https://docs.ollama.com/template) |
| 原生 API 端点全集与请求/响应字段；`/api/embeddings` 已被 `/api/embed` 取代；错误码 | [Ollama — openapi.yaml](https://docs.ollama.com/openapi.yaml)、[Ollama — API reference](https://docs.ollama.com/api) 与 [Ollama — API errors](https://docs.ollama.com/api/errors) |
| 基础 URL（本地 `http://localhost:11434/api`、云端 `https://ollama.com/api`、OpenAI 兼容 `https://ollama.com/v1`、Anthropic 客户端基址 `http://localhost:11434`） | [Ollama — API introduction](https://docs.ollama.com/api/introduction) |
| OpenAI 兼容层的支持矩阵：`/v1/chat/completions` 不支持 `tool_choice`、`logit_bias`、`user`、`n` 与 Logprobs；`/v1/completions` 不支持 `best_of`、`echo` 等；图片只收 base64；`/v1/responses`「Only the non-stateful flavor is supported (i.e., there is no `previous_response_id` or `conversation` support)」；音频端点自 v0.40.8 起提供 | [Ollama — OpenAI compatibility](https://docs.ollama.com/api/openai-compatibility) |
| Anthropic 兼容层 `/v1/messages` 及其「Not supported」清单 | [Ollama — Anthropic compatibility](https://docs.ollama.com/api/anthropic-compatibility) |
| 工具调用（`tools` 字段与模板里的 `{{ .Tools }}`）；结构化输出（`format` 取 `"json"` 或 JSON schema，云端不支持）；Embedding（`/api/embed` 返回 L2 归一化向量，典型 384–1024 维）；Thinking（`think` 字段与 `message.thinking`）；Vision（`images` 数组） | [Ollama — Tool calling](https://docs.ollama.com/capabilities/tool-calling)、[Structured outputs](https://docs.ollama.com/capabilities/structured-outputs)、[Embeddings](https://docs.ollama.com/capabilities/embeddings)、[Thinking](https://docs.ollama.com/capabilities/thinking) 与 [Vision](https://docs.ollama.com/capabilities/vision) |
| 上下文长度的四种入口（`OLLAMA_CONTEXT_LENGTH`、`/set parameter num_ctx`、`options.num_ctx`、Modelfile 的 `PARAMETER num_ctx`）；按显存给默认档位（<24 GiB 给 4k、24–48 GiB 给 32k、≥48 GiB 给 256k） | [Ollama — FAQ](https://docs.ollama.com/faq) 与 [Ollama — Context length](https://docs.ollama.com/context-length) |
| 并发行为（两层并发、显存不足时排队并卸载旧模型、并行请求数会成倍撑大上下文）；多 GPU 加载规则；默认驻留 5 分钟；`ollama ps` 的 PROCESSOR 列三种取值 | [Ollama — FAQ](https://docs.ollama.com/faq) |
| 模型存放位置（Linux `/usr/share/ollama/.ollama/models`、macOS `~/.ollama/models`、Windows `C:\Users\%username%\.ollama\models`）；`OLLAMA_MODELS` / `OLLAMA_HOST` / `OLLAMA_KEEP_ALIVE` / `OLLAMA_NUM_PARALLEL` / `OLLAMA_MAX_LOADED_MODELS` / `OLLAMA_MAX_QUEUE` / `OLLAMA_FLASH_ATTENTION` / `OLLAMA_KV_CACHE_TYPE` / `OLLAMA_ORIGINS` / `OLLAMA_NO_CLOUD` | [Ollama — FAQ](https://docs.ollama.com/faq) |
| `manifests/`、`manifests-v2/` 与 `blobs/sha256-<64位hex>` 的目录常量与 blob 文件名规则 | [Ollama — manifest/paths.go](https://github.com/ollama/ollama/blob/main/manifest/paths.go) 与 [manifest/manifest.go](https://github.com/ollama/ollama/blob/main/manifest/manifest.go) |
