---
description: "驱动、CUDA、容器、工具链四层套在一起，任何一层版本对不上，装出来的东西就不是同一个东西。本文按 Ubuntu 与各项目官方文档走完流程：驱动怎么装、CUDA 与驱动为何解耦、vLLM 官方镜像怎么用、llama.cpp 与 Ollama 怎么编译运行，并给出一张集中标出版本坑的兼容矩阵。"
---

# 本地 GPU 栈落地：驱动、CUDA、vLLM 容器与工具链

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。把本地 GPU 软件栈拆成四层——驱动、CUDA Toolkit、容器与运行时、工具链——按依赖顺序走完 Ubuntu 24.04 上的部署流程。内容依据 Ubuntu 官方文档的驱动安装方式与 Secure Boot 说明、CUDA 官方安装指南、vLLM 官方安装文档与镜像标签规则、llama.cpp 官方 build.md 与 CMakeLists、Ollama 官方硬件文档、bitsandbytes 官方 README。给出一张版本兼容矩阵，把「装出来的东西不是同一个东西」的几个已知错位集中标出来。 | 2026-12-02 |

> 本文是「大模型开发」合集的本地部署专题第四篇，也是这一组的收尾。
>
> 同阶段：
>
> - [本地部署的硬件基线：显存、内存与系统门槛](../hardware-baseline/index.md) —— 先算三笔账
> - [操作系统选型：从 Windows 20H2 到 Linux 的迁移决策](../os-selection-and-migration/index.md) —— 选系统
> - [本地存储的部署清单：从采购到装后验证](../storage-and-disk-layout/index.md) —— 加盘
> - [本地推理与自托管：选型、部署与硬件账](../local-inference-and-self-hosting/index.md) —— 算完账怎么用
>
> 跨阶段：
>
> - [Agent、工具调用与推理服务：把能跑的东西变成能上线的服务](../../L5-agent-serving/agent-and-inference-serving/index.md) —— 推理服务的旋钮
> - [显卡功能验证：FurMark 压测与 GPU-Z 传感器检测](../../../engineering/L2-tooling/gpu-verification/index.md) —— 硬件健康度怎么验

前三篇把「买什么、选什么系统、怎么装盘」定了。这一篇是最后一段：**把软件栈装起来，让 GPU 真的在跑。**

这一段最容易出问题的原因不是步骤难，是**它有四层，每层都有版本号，而四层之间的版本必须对得上**。

---

## 一、地图：四层，顺序不能乱

```
┌────────────────────────────────────────────────────┐
│ ④ 工具链                                         │
│    llama.cpp / Ollama / bitsandbytes / 微调框架   │
│    ↕ 依赖 ③ 的运行时                             │
├────────────────────────────────────────────────────┤
│ ③ 容器与推理运行时                                │
│    Docker Engine / vLLM 官方镜像                 │
│    ↕ 依赖 ② 的 CUDA、依赖 ① 的驱动              │
├────────────────────────────────────────────────────┤
│ ② CUDA Toolkit                                   │
│    nvcc / CUDA 运行时库                           │
│    ↕ 依赖 ① 的驱动版本                           │
├────────────────────────────────────────────────────┤
│ ① NVIDIA 驱动                                    │
│    nvidia-smi / 内核模块                          │
└────────────────────────────────────────────────────┘
```

**这张图要读出两件事：**

**第一，从下往上装，一层都不能跳。** 驱动没装，`nvidia-smi` 不存在；驱动版本不够，CUDA 报 `cudaErrorInsufficientDriver`；CUDA 不对，框架 wheel 装不上或者能装但一跑就崩。

**第二，每一层都有「版本与版本的对齐」，而这些对齐关系是分散在各项目文档里的。** 本文最后用一张兼容矩阵把它们集中起来——**那才是这篇文章最该被引用的部分。**

还有一个必须先讲清的机制变化：

> **CUDA 13.4 起，CUDA Toolkit 与 NVIDIA 驱动是独立安装、独立版本化的。**

官方原文：*「Starting with CUDA 13.4, the CUDA Toolkit and the NVIDIA driver are installed and versioned independently.」*

同一段的后半句还说了：*「The recommended cuda-toolkit meta package installs the toolkit only and does not install a driver.」*

**这既是好消息也是坑**：好消息是你不用再纠结「哪个 CUDA 版本自带哪个驱动」；坑是**驱动得你自己装，而且得装够新**。

---

## 二、第 ① 层：NVIDIA 驱动

### 2.1 官方推荐的方式只有一条路

Ubuntu 26.04 的 release notes 写得很直白：

> *「The fastest way to get a driver is: `sudo ubuntu-drivers install --recommended`」*
> *「The supported way to get the latest driver is: `sudo ubuntu-drivers install nvidia:595`」*
> *「**The only drivers Ubuntu supports officially are those installed by the above methods.**」*

Ubuntu Server 的官方驱动文档补充了 Secure Boot 这一层：

> *「The ubuntu-drivers tool is recommended if your computer uses Secure Boot, since it will, by default, only install the pre-built, signed drivers which are known to work with Secure Boot.」*

**结论：用 `ubuntu-drivers`，不要去 NVIDIA 官网下 `.run` 文件。** 桌面的官方文档也配了一条警告：

> *「NVIDIA drivers installed from sources outside of those listed in this guide might potentially overwrite those provided by Ubuntu and might break Secure Boot.」*

### 2.2 具体操作

```bash
# 0) 先把系统和内核更新到位（官方文档要求先做这步）
sudo apt update && sudo apt upgrade
sudo reboot

# 1) 看这台机器可选哪些驱动
ubuntu-drivers list              # 桌面
ubuntu-drivers list --gpgpu      # 服务器 / 计算用途

# 2) 装
sudo ubuntu-drivers install --recommended
#   或者指定分支：
sudo ubuntu-drivers install nvidia:535

sudo reboot

# 3) 验证
nvidia-smi
cat /proc/driver/nvidia/version
```

**服务器 / 计算用途**走 `--gpgpu`，装的是 `-server` 后缀的分支（官方称之为 Enterprise Ready Drivers）：

```bash
sudo ubuntu-drivers install --gpgpu nvidia:535-server
sudo apt install nvidia-utils-535-server
```

### 2.3 Secure Boot 与 DKMS：一个不要碰的分支

官方文档把 DKMS 单独列了一节，标题下的第一句就是：

> *「**We don't recommend using the DKMS modules** unless you are running a custom kernel for which the prebuilt drivers are not supported. This is because the DKMS drivers are not signed with Canonical's key and thus do not support secure boot.」*

**翻译成人话**：DKMS 现场编译的模块没有用 Canonical 的密钥签名，Secure Boot 下加载不了。

**所以**：如果这台机器开着 Secure Boot，**只用 `ubuntu-drivers`**；除非你打算自己注册 MOK 密钥，否则不要碰 DKMS。

### 2.4 驱动分支怎么理解

Ubuntu 官方文档把驱动分支分成三类：

| 分支 | 全称 | 支持期 | 建议 |
| --- | --- | --- | --- |
| **PB** | Production Branch | 一年 | **官方推荐**：稳定性与新特性的平衡 |
| NFB | New Feature Branch | — | 要最新的 CUDA API 或新游戏时选 |
| LTSB | Long Term Support Branch | 三年 | 受监管的企业环境 |

查某个分支属于哪一类：

```bash
apt show nvidia-driver-595 | grep ^Support
```

### 2.5 一个 Linux 特有的坑

Ollama 官方文档记了一条 Linux 特有的问题：

> *「On linux, after a suspend/resume cycle, sometimes Ollama will fail to discover your NVIDIA GPU, and fallback to running on the CPU. You can workaround this driver bug by reloading the NVIDIA UVM driver with `sudo rmmod nvidia_uvm && sudo modprobe nvidia_uvm`」*

**笔记本合盖再打开之后 Ollama 突然变慢**——不是模型问题，是这个问题。

### 2.6 本节要点

- **只用 `ubuntu-drivers`**，这是官方唯一支持的路径；
- **Secure Boot 开着时绝对不要用 DKMS**；
- 更新系统与内核要在装驱动之前；
- 服务器用途走 `--gpgpu` + `-server` 分支。

---

## 三、第 ② 层：CUDA Toolkit

### 3.1 先明确一件事：你到底需不需要它

**很多场景根本不需要在宿主机装 CUDA Toolkit。**

| 你要做什么 | 需要宿主机装 CUDA Toolkit 吗 |
| --- | --- |
| 只用 Docker 跑 vLLM / PyTorch 镜像 | ❌ 不需要，镜像自带 |
| 用 `nvidia/cuda:*-base` 镜像做自己的构建 | ❌ 不需要，基础镜像自带 |
| 在宿主机上编译 llama.cpp 的 CUDA 后端 | ✅ 需要（要 `nvcc`） |
| 在宿主机上 `pip install torch` 并用 CUDA | ⚠️ 通常用官方 wheel 即可，不需要 toolkit |
| 用 `nvcc` 编译自定义 CUDA 扩展 | ✅ 需要 |

**判断标准很简单**：你要 `nvcc` 吗？要 → 装；不要 → 不装。

### 3.2 装的话，用 apt

CUDA 官方安装指南给出的 apt 路线，核心是加 NVIDIA 的软件源然后装元包：

```bash
# 具体源地址与 key 按官方文档当前版本给
sudo apt install cuda-toolkit-<版本>
```

**`cuda-toolkit` 这个元包只装 Toolkit，不装驱动**（官方原文如 §1 所引）。驱动仍然归 `ubuntu-drivers` 管。

> **两套系统不要混着来**：apt 装的包由 apt 升级，`.run` 文件装的东西由它自己的卸载脚本管。**同一台机器上混用两套升级路径是驱动问题的高发区。** 官方指南本身也把「包管理器安装」作为推荐路径。

### 3.3 驱动版本下限：CUDA 13 要 R580

vLLM 官方文档顺带把 CUDA 与驱动的对应关系写清楚了：

> *「For CUDA 13 images, the minimum host kernel is Linux 4.15 when running normally because CUDA 13 requires an R580 or newer driver. Compatibility mode supports R535 and R570 host drivers; R535 lowers the minimum host kernel to Linux 3.10, while R570 still requires Linux 4.15.」*

**这里有两个信息：**

1. **CUDA 13 的正常模式要 R580+ 驱动**；
2. **有兼容模式**（用 R535 / R570 跑 CUDA 13 的镜像），但 R570 仍要求内核 ≥ 4.15。

**对本文这台机器**：Ubuntu 24.04 的内核是 6.5 系的，比 4.15 高得多，**内核不构成约束**。真正的约束是**驱动版本**。

### 3.4 本节要点

- **先判断要不要装**：要 `nvcc` 才装；
- 用 apt 装 `cuda-toolkit` 元包，**它不含驱动**；
- **CUDA 13 的正常模式要 R580+ 驱动**；
- **不要混用 apt 与 `.run` 两套升级路径。**

---

## 四、第 ③ 层：容器与推理运行时

### 4.1 Docker Engine（不是 Docker Desktop）

Linux 上装的是 **Docker Engine**，官方文档给出的支持矩阵：

> *「To install Docker Engine, you need the 64-bit version of one of these Ubuntu versions: Ubuntu Stonking 26.10 / Ubuntu Resolute 26.04 (LTS) / Ubuntu Noble 24.04 (LTS) / Ubuntu Jammy 22.04 (LTS)」*

**24.04 LTS 在列表里。** 另外官方也提醒：Ubuntu 的衍生版（Linux Mint 等）不在官方支持范围内。

Windows 侧的对照（见 [操作系统选型](../os-selection-and-migration/index.md)）：Docker Desktop 要求 build 19045，且**官方支持列表不含 Home 版**。**这是「Linux 换来的具体收益」里最实在的一条。**

### 4.2 vLLM 官方镜像：标签规则变了

vLLM 官方文档关于镜像标签的原文：

> *「The default CUDA release images use Ubuntu 24.04. Separate `-ubuntu2404` release tags are no longer published. Use `latest` or `v<version>` instead of `latest-ubuntu2404` or `v<version>-ubuntu2404`; for architecture-specific tags, use `latest-x86_64` / `latest-aarch64` or `v<version>-x86_64` / `v<version>-aarch64`.」*

**这条值得单独拎出来**：网上大量旧教程在用 `vllm/vllm-openai:latest-ubuntu2404` 这样的标签，**这个标签现在不再发布了**。照抄旧教程会拉到意料之外的东西，或者直接找不到标签。

### 4.3 跑起来

```bash
# 拉镜像
docker pull vllm/vllm-openai:latest

# 跑一个模型
docker run --gpus all \
  -p 8000:8000 \
  -v /data/models:/models \
  vllm/vllm-openai:latest \
  --model /models/<模型目录> \
  --served-model-name <对外模型名>
```

**验证容器里的 GPU 直通**：

```bash
docker run --rm --gpus all nvidia/cuda:13.0.0-base-ubuntu24.04 nvidia-smi
```

### 4.4 显存：vLLM 会先扣掉一块

上一篇提过，这里给出确切口径：vLLM 的 `--gpu-memory-utilization` **默认 0.9**，也就是**默认只拿 90% 的显存**。

在 12 GiB 的卡上，实际可用约 10.8 GiB。**权重占 9.29 GiB 的话，KV cache 只剩约 1.5 GiB**——长上下文与多并发会立刻 OOM。

**这个参数的调整逻辑在 [本地推理与自托管](../local-inference-and-self-hosting/index.md) 里有完整的账，本文不重复。**

> **版本提醒（2026-12-05 补）**：上面的 0.9 是 **v0.33.0** 的默认值。**v0.34.0 起
> extensible KV cache 默认开启，该参数默认变成 1.0**，官方 release notes 的建议是
> 「多数情况下直接把它从配置里删掉」。最新口径见
> [vLLM、PyTorch 与 Ollama：本地推理的三层栈](../../L2-model-runtime/local-inference-stack/index.md)。

### 4.5 一个容易忽略的挂载点

**模型文件必须在容器里可见**，否则 vLLM 会去 Hugging Face 现拉一遍（浪费带宽，还可能拉的是另一个量化版本）。上面命令里的 `-v /data/models:/models` 就是干这个的。

**这也是为什么 [本地存储的部署清单](../storage-and-disk-layout/index.md) 里建议把 `/data` 单独分区**：容器要挂的就是它。

### 4.6 本节要点

- Linux 上是 **Docker Engine**，24.04 LTS 官方支持；
- **vLLM 镜像的 `-ubuntu2404` 标签已不再发布**，用 `latest` 或 `v<version>`；
- `--gpus all` 是容器访问 GPU 的入口；
- **vLLM 默认只拿 90% 显存**，算账时别忘了；
- **模型目录要挂进容器**，否则会去现拉。

---

## 五、第 ④ 层：工具链

### 5.1 llama.cpp

**CPU 版**（官方 build.md）：

```bash
sudo apt install cmake build-essential   # 依赖按官方文档
cmake -B build
cmake --build build --config Release -j 8
```

> 官方文档注明：`-j` 参数可并行编译，`cmake --build build --config Release -j 8` 是官方给的例子。
> 需要 HTTPS/TLS 时再装 `sudo apt-get install libssl-dev`（**可选**，不装也能构建，只是不带 HTTPS）。

**CUDA 版**：

```bash
cmake -B build -DGGML_CUDA=ON
cmake --build build --config Release -j 8
```

**指定自己这张卡的架构**（官方文档的例子是 `8.6` / `8.9`，对应 RTX 30 系与 40 系）：

```bash
cmake -B build -DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES="86"
```

**编译器版本下限**：顶层 `CMakeLists.txt` 写的是 `cmake_minimum_required(VERSION 3.14...3.28)`，CUDA 后端目录下的 `CMakeLists.txt` 写的是 `cmake_minimum_required(VERSION 3.18)`。**CMake 太老会在配置阶段就报错。**

**显存不够时的兜底**（对 12GB 卡跑 14B 很有用）：

```bash
export GGML_CUDA_ENABLE_UNIFIED_MEMORY=1
```

官方原文：*「The environment variable `GGML_CUDA_ENABLE_UNIFIED_MEMORY=1` can be used to enable unified memory in Linux.」*

后半句是它真正的价值：*「This allows swapping to system RAM instead of crashing when the GPU VRAM is exhausted.」*

**注意它的代价**：溢出的部分走系统内存，速度会明显下降——**这是「能跑」不是「跑得快」**。这也正是内存要升到 32 GB 的直接原因。

**一个对 10 代 Intel 特别重要的官方说明**：

> *「Building through oneAPI compilers will make avx_vnni instruction set available for intel processors that do not support avx512 and avx512_vnni.」*

**i5-10400F 正好是「不支持 avx512 和 avx512_vnni」的那一类**——官方给了用 oneAPI 编译器构建来拿到 `avx_vnni` 的路径。

### 5.2 Ollama

Linux 上装 Ollama，官方文档把 CUDA 驱动列为**可选**安装项：

> *「### Install CUDA drivers (optional)」*

**因为 Ollama 自带 CUDA 运行库**，它要的是**驱动**，不是完整 Toolkit。而驱动版本要求官方写得很清楚：

> *「Ollama supports Nvidia GPUs with compute capability 5.0+ and driver version 550 and newer. Nvidia GPUs with compute capability 5.0 through 6.2 require driver version 570 or newer.」*

**RTX 3060 的 compute capability 是 8.6，在官方支持表内，驱动 550+ 就够。**

### 5.3 bitsandbytes 与微调

官方 README 的系统要求：

| 项 | 要求 |
| --- | --- |
| Python | 3.10+ |
| PyTorch | 2.4+ |
| Linux x86-64 CPU | **最低 AVX2**；优化路径 AVX512F / AVX512BF16 |
| NVIDIA GPU | **SM60+ 最低，SM75+ 推荐** |

**i5-10400F 有 AVX2，够用**；RTX 3060 是 sm_86，**高于推荐的 SM75**。两条都过。

**但真正要注意的是 PyTorch 的版本匹配**——见下一节。

### 5.4 PyTorch 的版本匹配：最容易错位的地方

| 事实 | 值 | 出处 |
| --- | --- | --- |
| PyTorch 2.15.0 的 Python 标签 | **cp311 – cp315** | 官方 wheel 分发索引 |
| PyTorch 2.15.0 的 CUDA 变体 | **cu132 / cu134**（**没有 cu130**） | 同上 |
| cu130 索引下 torch 的最高版本 | **2.14.1** | `download.pytorch.org/whl/cu130/torch/` |
| vLLM 0.33.0 的预编译二进制 | **只有 cu130** | vLLM 官方文档 |
| vLLM 0.32.0 | **最后一个带 cu129 二进制的版本** | 同上 |
| CUDA 13 的 wheel | 需要驱动 **≥ 580**，且 **sm_75+** | PyTorch 2.15 CUDA 文档 |

**把这几条摆在一起，会看到一处明确的错位：**

```
vLLM 0.33.0        →  要 cu130 的 torch
PyTorch 2.15.0     →  只有 cu132 / cu134
cu130 索引         →  torch 最高只有 2.14.1
```

**结论：vLLM 0.33.0 要配的是 torch 2.14.1+cu130，不是 torch 2.15.0。** 具体以 vLLM 官方安装页指明的 `--index-url` 为准——**不要自己拼版本组合**。

**这是「装出来的东西不是同一个东西」最典型的一例**，也是本文存在的意义。

### 5.5 本节要点

- llama.cpp：CPU 构建只需 cmake + 编译器；CUDA 构建用 `-DGGML_CUDA=ON`，并**显式指定自己卡的架构**；
- `GGML_CUDA_ENABLE_UNIFIED_MEMORY=1` 是 12GB 卡跑 14B 的兜底，代价是速度；
- Ollama 在 Linux 上**自带 CUDA 运行库**，要的是驱动（550+），不是 Toolkit；
- bitsandbytes 的 AVX2 与 SM75 两条线，本文这台机器都过；
- **PyTorch 与 vLLM 的 CUDA 变体有一处明确错位，别自己拼。**

---

## 六、版本兼容矩阵

把全文的版本约束集中成一张表。**这张表是本文最该被引用的部分。**

| 层 | 组件 | 关键约束 | 出处性质 |
| --- | --- | --- | --- |
| ① 驱动 | NVIDIA 驱动（Ubuntu 打包版） | 只能用 `ubuntu-drivers` 装；Secure Boot 下必须是 Canonical 签名的预编译包 | 官方文档 |
| ① 驱动 | 驱动分支 | PB 一年 / NFB 最新 / LTSB 三年；官方推荐 PB | 官方文档 |
| ① 驱动 | Ollama 的最低驱动 | **550+**（compute capability 5.0–6.2 需 570+） | 官方文档 |
| ② CUDA | CUDA 13.5 支持的发行版 | Ubuntu 26.04 / 24.04 / 22.04、Debian 13（Debian 12 已弃用） | 官方安装指南 |
| ② CUDA | 编译器 | **GCC 6.x – 16.x** | 官方安装指南 |
| ② CUDA | Toolkit 与驱动 | **CUDA 13.4 起解耦**，`cuda-toolkit` 元包不含驱动 | 官方安装指南 |
| ② CUDA | CUDA 13 的驱动下限 | **R580+**（兼容模式支持 R535 / R570） | vLLM 官方文档 |
| ② CUDA | CUDA 13 的内核下限 | 正常模式 **Linux 4.15**（兼容模式 R535 可降到 3.10） | vLLM 官方文档 |
| ③ 运行时 | vLLM | **OS: Linux**；Python **3.11–3.14**；compute capability **7.5+** | 官方文档 |
| ③ 运行时 | vLLM 官方镜像基座 | **Ubuntu 24.04**；`-ubuntu2404` 标签**已不再发布** | 官方文档 |
| ③ 运行时 | vLLM 0.33.0 | **只有 cu130**；0.32.0 是最后一个 cu129 版本 | 官方文档 |
| ③ 运行时 | vLLM 源码编译 | 需要 **GCC ≥ 13** | 官方文档 |
| ③ 运行时 | vLLM 显存默认占用 | `--gpu-memory-utilization` 默认 **0.9** | 官方文档 |
| ③ 运行时 | Docker Engine 支持的 Ubuntu | 26.10 / 26.04 / 24.04 / 22.04 LTS | 官方文档 |
| ④ 工具链 | PyTorch 2.15.0 | Python **cp311–cp315**；CUDA 变体 **cu132 / cu134**（无 cu130） | 官方 wheel 索引 |
| ④ 工具链 | PyTorch CUDA 13 wheel | 驱动 **≥ 580**、**sm_75+** | PyTorch 文档 |
| ④ 工具链 | bitsandbytes | Python 3.10+、PyTorch 2.4+、CPU **AVX2**、GPU **SM60+**（推荐 SM75+） | 官方 README |
| ④ 工具链 | llama.cpp | CMake **3.14–3.28**（CUDA 后端 3.18）；CUDA 构建需 `-DCMAKE_CUDA_ARCHITECTURES` | 官方源码 |
| ④ 工具链 | Ollama | compute capability **5.0+**、驱动 **550+**；Linux 上 CUDA 驱动为可选安装项 | 官方文档 |

**三处最容易翻车的错位，按风险排序：**

1. **vLLM 0.33.0（要 cu130）↔ PyTorch 2.15.0（无 cu130）** —— 必须用 cu130 索引下的 torch 2.14.1。
2. **Ubuntu 22.04 默认 GCC 12.3 ↔ vLLM 源码编译需 GCC ≥ 13** —— 22.04 不能直接源码编译 vLLM。
3. **Windows + Docker Desktop ↔ Home 版不在官方支持列表** —— 这是选 Linux 的硬理由之一。

---

## 七、边界与小结

**六条带走的：**

1. **四层有顺序**：驱动 → CUDA → 容器与运行时 → 工具链，跳层必炸。
2. **驱动只用 `ubuntu-drivers`**；Secure Boot 开着时**绝对不要用 DKMS**（DKMS 模块没有 Canonical 签名）。
3. **CUDA 13.4 起 Toolkit 与驱动解耦**，`cuda-toolkit` 元包不含驱动；**CUDA 13 的正常模式要 R580+ 驱动**。
4. **vLLM 官方镜像的 `-ubuntu2404` 标签已不再发布**，用 `latest` / `v<version>`。
5. **PyTorch 与 vLLM 的 CUDA 变体有一处明确错位**——vLLM 0.33.0 要配 torch 2.14.1+cu130，不是 2.15.0。
6. **12GB 卡的三个抓手**：`--gpu-memory-utilization` 调显存分配、`GGML_CUDA_ENABLE_UNIFIED_MEMORY=1` 溢出兜底、**把系统内存升到 32GB**。

**本文没讲、留给后面的：**

- 推理服务的旋钮怎么调（并发、上下文、前缀缓存、指标）→ [Agent、工具调用与推理服务](../../L5-agent-serving/agent-and-inference-serving/index.md)
- 怎么证明改完之后「变好了」→ [给大模型系统做评测](../../L6-eval-and-cost/eval-harness/index.md)
- 硬件健康度怎么验 → [显卡功能验证](../../../engineering/L2-tooling/gpu-verification/index.md)

**边界与未核实项：**

- **本文所有命令与版本号核对时间 2026-12-02。** 各项目的版本要求会随版本变，落地前请以对应官方文档当时的状态为准；特别是 vLLM 的镜像标签与 PyTorch 的 wheel 变体。
- **本文没有在目标机器上实跑过。** 命令语法与官方文档一致，但具体输出（比如 `ubuntu-drivers list` 里出现哪些版本号）取决于当时的软件源状态。
- **`nvidia:595` 这个版本号是 26.04 release notes 里的示例。** 24.04 上 `ubuntu-drivers list` 显示的可用分支可能不同——**以 `ubuntu-drivers list` 的实际输出为准**，不要照抄版本号。
- **`nvidia-smi` 输出的具体字段随驱动版本变化**，本文不列字段清单。
- **装完之后「跑起来了」不等于「跑得对」**：显存够不够、上下文设多少、并发多少，仍要按 [本地推理与自托管](../local-inference-and-self-hosting/index.md) 的三笔账重新算一遍。

---

## 引用

本文涉及的安装方式、版本约束、默认参数与镜像标签规则，取自以下官方来源（核对时间：2026-12-02）：

| 事实 | 出处 |
| --- | --- |
| 驱动的官方安装方式（`ubuntu-drivers install --recommended` / `nvidia:595`）、*「The only drivers Ubuntu supports officially are those installed by the above methods.」* | [Ubuntu 26.04 LTS — Summary for LTS users](https://documentation.ubuntu.com/release-notes/26.04/summary-for-lts-users/) |
| `ubuntu-drivers` 在 Secure Boot 下的推荐理由、DKMS 模块未用 Canonical 密钥签名因而不支持 secure boot、`--gpgpu` 与 `-server` 分支、`nvidia-utils-<版本>-server`、`cat /proc/driver/nvidia/version` | [Ubuntu Server — NVIDIA drivers installation](https://documentation.ubuntu.com/server/how-to/graphics/install-nvidia-drivers/) |
| 非官方渠道的驱动可能覆盖 ubuntu-drivers 的驱动并破坏 Secure Boot；PB / NFB / LTSB 三类分支与官方推荐 PB；`apt show nvidia-driver-<版本> \| grep ^Support` 的查法；NVIDIA 驱动管理工具 | [Ubuntu 桌面 — Install NVIDIA drivers](https://documentation.ubuntu.com/desktop/en/latest/how-to/graphics/install-nvidia-drivers/) |
| CUDA 13.4 起 Toolkit 与驱动独立安装与版本化、`cuda-toolkit` 元包不含驱动；CUDA 13.5 支持的 Linux 发行版与已验证版本；编译器区间 GCC 6.x–16.x | [CUDA Installation Guide for Linux](https://docs.nvidia.com/cuda/cuda-installation-guide-linux/) |
| vLLM 的系统要求、*「vLLM does not support Windows natively」*、CUDA 13 需 R580+ 与兼容模式的内核下限、源码编译需 GCC ≥ 13 与 Ubuntu 24.04 默认 GCC 13、官方镜像基座为 Ubuntu 24.04 且 `-ubuntu2404` 标签不再发布、vLLM 0.33.0 只发 cu130 / 0.32.0 是最后一个 cu129 版本 | [vLLM — GPU Installation](https://raw.githubusercontent.com/vllm-project/vllm/main/docs/getting_started/installation/gpu.md) 与 [gpu.cuda.inc.md](https://raw.githubusercontent.com/vllm-project/vllm/main/docs/getting_started/installation/gpu.cuda.inc.md) |
| Docker Engine 官方支持的 Ubuntu 版本；Ubuntu 衍生版不官方支持 | [Docker — Install Docker Engine on Ubuntu](https://docs.docker.com/engine/install/ubuntu.md) |
| Ollama 在 Linux 上把 CUDA 驱动列为可选安装项；compute capability 5.0+ 与驱动 550+（5.0–6.2 需 570+）；RTX 30 系列在支持表内；suspend/resume 后 UVM 驱动的重载方法 | [Ollama — Linux](https://docs.ollama.com/linux) 与 [Ollama — Hardware support](https://raw.githubusercontent.com/ollama/ollama/main/docs/gpu.mdx) |
| llama.cpp 的 CPU / CUDA 构建步骤、`-j` 并行编译、`-DCMAKE_CUDA_ARCHITECTURES`、`libssl-dev` 可选、`GGML_CUDA_ENABLE_UNIFIED_MEMORY=1`、oneAPI 编译器让无 AVX-512/VNNI 的 Intel CPU 用上 `avx_vnni`；CMake 最低版本 | [llama.cpp — build.md](https://raw.githubusercontent.com/ggml-org/llama.cpp/master/docs/build.md)、[顶层 CMakeLists.txt](https://raw.githubusercontent.com/ggml-org/llama.cpp/master/CMakeLists.txt) 与 [CUDA 后端 CMakeLists.txt](https://raw.githubusercontent.com/ggml-org/llama.cpp/master/ggml/src/ggml-cuda/CMakeLists.txt) |
| bitsandbytes 的系统要求（Python 3.10+、PyTorch 2.4+、CPU 最低 AVX2 / 优化 AVX512F + AVX512BF16、GPU SM60+ 最低 SM75+ 推荐） | [bitsandbytes 官方 README](https://raw.githubusercontent.com/bitsandbytes-foundation/bitsandbytes/main/README.md) |
| PyTorch 2.15.0 的 Python 标签（cp311–cp315）、CUDA 变体（cu132 / cu134）、`manylinux_2_28`；cu130 索引下 torch 的最高版本为 2.14.1；CUDA 13 wheel 需驱动 ≥ 580 且 sm_75+ | [PyTorch 官方 wheel 分发索引](https://download.pytorch.org/whl/torch/)、[cu130 索引](https://download.pytorch.org/whl/cu130/torch/) 与 [PyTorch 2.15 — CUDA Semantics](https://docs.pytorch.org/docs/2.15/notes/cuda.html) |
