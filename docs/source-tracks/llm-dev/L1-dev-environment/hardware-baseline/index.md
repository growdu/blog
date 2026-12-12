---
description: "买机器之前先把三笔账算清楚：显存装不装得下、内存留不留得住、系统版本卡不卡住驱动。本文用各项目官方文档把门槛列成对照表，再拿一台具体的消费级配置逐项对账，标出哪些能做、哪些是硬边界、哪些靠加内存就能救。"
---

# 本地部署的硬件基线：显存、内存与系统门槛

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。把「这台机器能不能跑大模型」拆成三笔互相独立的账：显存账（权重与 KV cache 装不装得下）、内存账（host 侧留不留得住）、系统账（驱动和运行时的版本门槛卡在哪）。给出三个可复跑的核验方法——Hugging Face 官方 API 取权重文件字节数、各组件官方文档的最低要求、按官方规格页逐项对账——并拿一台具体的消费级配置（RTX 3060 12GB / i5-10400F / 16GB 内存 / Win10 20H2）走完全流程，给出改造优先级。文中所有规格数字都来自厂商官方页面，权重大小按官方 API 返回的字节数计算，推导值一律标注。 | 2026-12-02 |

> 本文是「大模型开发」合集的本地部署专题第一篇。
>
> 同阶段：
>
> - [开发环境搭建：从零到跑通第一次模型调用](../local-dev-setup/index.md) —— 起步文
> - [本地推理与自托管：选型、部署与硬件账](../local-inference-and-self-hosting/index.md) —— 进阶文，本文的上游
> - [操作系统选型：从 Windows 20H2 到 Linux 的迁移决策](../os-selection-and-migration/index.md) —— 本文第三笔账的展开
> - [本地存储的部署清单：从采购到装后验证](../storage-and-disk-layout/index.md) —— 加盘怎么做
> - [本地 GPU 栈落地：驱动、CUDA、vLLM 容器与工具链](../gpu-stack-deployment/index.md) —— 装完怎么跑起来
>
> 跨阶段：
>
> - [显卡功能验证：FurMark 压测与 GPU-Z 传感器检测](../../../engineering/L2-tooling/gpu-verification/index.md) —— 硬件到手之后怎么验

上一篇把「自托管的三笔账」摆出来了：显存账、能力账、运维账。

这一篇往下扎一层，专治**买机器之前**那个最具体的问题：**「这台配置到底行不行？」**

「行不行」不是一个问题，是三个独立的问题。它们各自的失败方式不同、修法也不同：

1. **显存账**：权重和 KV cache 装不装得下显卡；
2. **内存账**：host 侧（系统内存）留不留得住运行时和数据搬运；
3. **系统账**：操作系统版本、驱动、运行时这三者的门槛卡在哪。

**三笔账里，显存账最常被讨论，内存账最常被忽略，系统账最常被当成「以后再说」。** 而一台机器失败的顺序，恰恰常常是系统账先崩、内存账次之、显存账最后才暴露——因为前两笔不解决，第三笔根本轮不到你算。

本文给三笔账各配一套**可复跑的核验方法**，然后拿一台具体配置走完全流程。

---

## 一、地图：三笔账，三种失败

```
┌────────────────────────────────────────────────────┐
│ ③ 系统账：门槛卡在哪                               │
│    OS 版本 / 驱动版本 / 运行时版本 互相咬合          │
│    失败形态：装不上、装上了跑不起来                  │
├────────────────────────────────────────────────────┤
│ ② 内存账：host 侧留不留得住                        │
│    权重搬运 / 页缓存 / 容器运行时 / 编译            │
│    失败形态：系统卡死、OOM、swap 抖动               │
├────────────────────────────────────────────────────┤
│ ① 显存账：装不装得下                              │
│    权重 + KV cache + 运行时开销                     │
│    失败形态：OOM、加载失败                          │
└────────────────────────────────────────────────────┘
```

**顺序不是随便排的。** 从下往上：

- ①不过关，后面直接白说——这是 [本地推理与自托管](../local-inference-and-self-hosting/index.md) 里说的「先定并发和上下文，再选卡」；
- ②不过关，①能装下也会在加载阶段崩掉；
- ③不过关，你连①都没机会算——**驱动装不上、运行时版本对不上**。

所以本文的顺序是：**先把 ① 算成一张能填的表，再补 ② 的下限，最后把 ③ 的门槛矩阵摊开。**

---

## 二、第一笔：显存账

### 2.1 权重的字节数：从官方 API 取，不靠估

上一篇给的公式是：

```
权重占用 ≈ 参数量 × 每参数字节
```

它是**下限估算**，因为量化模型的每个权重实际占多少字节取决于量化格式与分组方式，估不准。

**有一个更硬的口径：直接问 Hugging Face 官方 API 要权重文件的字节数。**

模型的仓库里放着切成若干片的 `.safetensors` 文件，每个文件在 API 返回里都带 `size`。把它们加总，就是**该量化版本权重的精确字节数**。这是官方分发的字节数，不是谁跑出来的 benchmark——可以直接复现：

```bash
curl -s "https://huggingface.co/api/models/<仓库名>?blobs=true" \
  | python3 -c "
import json,sys
d=json.load(sys.stdin)
tot=sum(f.get('size') or 0 for f in d['siblings']
        if f['rfilename'].endswith('.safetensors'))
print(tot, round(tot/1024**3,2),'GiB')"
```

> **口径说明**：这个数字是**权重文件本身的体积**，也就是显存占用的**下限**。真实占用还要加上 KV cache、CUDA context、激活值和框架开销。拿它当「刚好装得下」的判据会出错。

### 2.2 拿 12 GiB 显存实测一遍

下面这张表是按上面的方法，对若干公开模型仓库**逐个查询 API** 得到的权重大小（核对时间 2026-12-02）：

| 模型仓库 | 档位 | 权重字节数 | 折合 GiB | 12 GiB 装得下吗 |
| --- | --- | --- | --- | --- |
| `Qwen/Qwen2.5-7B-Instruct-AWQ` | 7B AWQ | 5,570,829,760 | 5.19 | ✅ |
| `unsloth/Llama-3.1-8B-Instruct-bnb-4bit` | 8B bnb-4bit | 5,702,746,383 | 5.31 | ✅ |
| `Qwen/Qwen2.5-14B-Instruct-AWQ` | 14B AWQ | 9,980,170,584 | 9.29 | ✅ 但很紧 |
| `Qwen/Qwen2.5-7B-Instruct` | 7B BF16 | 15,231,271,888 | 14.19 | ❌ |
| `Qwen/Qwen2.5-14B-Instruct-GPTQ-Int8` | 14B GPTQ-Int8 | 16,646,398,568 | 15.50 | ❌ |
| `Qwen/Qwen2.5-32B-Instruct-AWQ` | 32B AWQ | 19,328,993,904 | 18.00 | ❌ |

**这张表能直接读出三件事：**

1. **量化是分水岭**。同一个 7B，AWQ 是 5.19 GiB，BF16 是 14.19 GiB——**差 2.7 倍**。12 GiB 卡上，BF16 的 7B 装不下，AWQ 装得下。
2. **14B AWQ 是「能跑但难受」**。9.29 GiB 权重放在 12 GiB 卡上，**账面**剩 2.7 GiB；但 vLLM 默认只拿 90% 显存（见 §2.3），**实际只剩约 1.5 GiB** 给 KV cache 和运行时——长上下文或多并发会立刻 OOM。
3. **模型规模是硬墙**。32B 无论怎么量化都过不去（AWQ 已经是最省的档位之一）。

### 2.3 运行时还要再扣一笔

权重装下了，**不等于能跑起来**。运行时默认会先扣掉一块显存：

| 组件 | 官方口径 | 12 GiB 卡的实际可用量 |
| --- | --- | --- |
| vLLM | `--gpu-memory-utilization` 默认 **0.9** | 约 10.8 GiB |
| 剩余给 KV cache 与工作区 | —— | 约 **1.5 GiB**（可用 10.8 GiB 减掉 9.29 GiB 权重） |

**所以 14B AWQ 那行的「✅ 但很紧」，紧在哪里，现在有数字了**：可用 10.8 GiB 减掉 9.29 GiB 权重，**KV cache 只剩约 1.5 GiB**。按上一篇的 KV cache 公式，这只够很短的上下文和极低的并发。

> 校验一条：vLLM 官方文档把 `--gpu-memory-utilization` 的默认值写作 0.9。**参数默认值会随版本变，以 `vllm serve --help` 为准。**

### 2.4 把这张表变成「能不能做某件事」的判据

12 GiB 显存的实际能力边界：

| 你想做的事 | 结论 | 卡在哪 |
| --- | --- | --- |
| 跑 7B AWQ / 8B 4bit | ✅ | 还有约 5.6 GiB 给 KV cache，够正常用 |
| 跑 14B AWQ | ⚠️ | KV cache 只剩约 1.5 GiB，长上下文/多并发会 OOM |
| 跑 14B Int8 / 7B BF16 | ❌ | 权重本身超了 |
| 跑 32B | ❌ | 权重本身超了 |
| 全参训练任何 7B 以上模型 | ❌ | 训练要的不是一份权重，是优化器状态 + 梯度 + 激活值 |
| LoRA / QLoRA 微调 7B | ⚠️ | 要看具体配置，见 §3.2 |

**训练那一行值得单独说**：很多人以为「12 GiB 卡能跑 7B 就能训 7B」——**不成立**。训练侧要同时驻留权重、梯度、优化器状态和激活值，是权重的数倍。这条线的结论在上一篇的「不该自托管」表里已经写过：*「硬件是固定成本」*与*「训练不是这张卡能做的事」*。

### 2.5 本节要点

- **权重字节数从官方 API 取**，比「参数量 × 字节数」的估算硬得多；
- 12 GiB 的真实边界：7B AWQ 舒服，14B AWQ 紧，14B Int8 与 32B 没戏；
- **vLLM 默认只拿 90% 显存**，算账时要把这 10% 扣掉；
- 训练是另一笔账，别拿推理的结论套上去。

---

## 三、第二笔：内存账

### 3.1 host 内存比显存更容易先崩

一个反直觉的事实：**在 12 GiB 显存 + 16 GB 内存这种配置上，先崩的通常是内存，不是显存。**

原因是 host 侧同时住着这些东西：

```
系统内存占用
├─ 内核 + 桌面环境 + 文件缓存
├─ 权重搬运缓冲区（加载时要先把文件读进内存）
├─ 页缓存（mmap 加载的模型文件靠它）
├─ 容器运行时（Docker daemon + 容器内进程）
└─ 推理进程自身的 host 侧开销
```

**最关键的是「页缓存」那一项。** llama.cpp 和 vLLM 加载 GGUF / safetensors 走的是 mmap：文件被映射进进程地址空间，**不是一次读进内存**，但被访问过的页会留在页缓存里。所以：

- **第一次加载**慢（要从磁盘读）；
- **第二次加载**很快（页缓存命中）；
- **但这份缓存是拿 host 内存换的。**

**16 GB 内存上跑 14B AWQ（9.98 GB 文件）**，页缓存吃掉的量级接近 10 GB——加上系统和容器，几乎没有余量。

这就是为什么 **llama.cpp 官方专门给了显存溢出时的兜底**：

> `GGML_CUDA_ENABLE_UNIFIED_MEMORY=1` 可以启用统一内存，在 Linux 上允许**回退到系统内存**而不是崩溃。

**注意这句话的另一面**：能回退，是因为系统内存还有地方可让。系统内存被占满时，这条路也堵死。

### 3.2 各组件对内存的官方要求

| 组件 | 官方口径 | 出处性质 |
| --- | --- | --- |
| bitsandbytes | Python 3.10+、PyTorch 2.4+；Linux x86-64 CPU **最低 AVX2**（优化路径 AVX512F / AVX512BF16）；NVIDIA GPU **SM60+ 最低、SM75+ 推荐** | 官方 README 的系统要求表 |
| bitsandbytes | Windows 侧基线是 **Windows 11 / Windows Server 2022+** | 同上 |
| Ollama | 支持 compute capability **5.0+**，驱动版本 **550 及以上**；5.0–6.2 架构需 570 及以上 | 官方 GPU 文档 |
| llama.cpp | CPU 构建只需 CMake 与编译器；`libssl-dev` 可选（仅用于 HTTPS/TLS） | 官方 build.md |
| llama.cpp | 顶层 `cmake_minimum_required(VERSION 3.14...3.28)`，CUDA 后端要求 3.18 | 官方仓库 CMakeLists.txt |

**把这张表读回硬件上**：一张**没有 AVX-512** 的 CPU 能用 bitsandbytes（AVX2 是最低线），但拿不到 AVX512BF16 那条优化路径。llama.cpp 官方为此专门写了替代路径——通过 oneAPI 编译器构建，可以让**不支持 avx512 和 avx512_vnni 的 Intel 处理器**用上 `avx_vnni`。

**GPU 侧的门槛对照**：vLLM 官方要求 compute capability **7.5 或更高**；RTX 30 系列是 8.6，**在舒适区**。这意味着**换显卡的收益远小于加内存**。

### 3.3 内存带宽：算得清的那一笔

CPU 侧算内存不是看容量，是看**带宽**：

```
内存带宽 ≈ 传输速率 × 通道数 × 每字节位数
```

代入具体规格（数字来自 Intel ARK 与华硕官方规格页）：

| 项 | 值 | 出处 |
| --- | --- | --- |
| CPU | Intel Core i5-10400F，6 核 12 线程，2.90 GHz | Intel ARK |
| 内存类型 | DDR4 | 华硕 B560M-T 官方规格页 |
| 主板最高支持 | DDR4 5000（超频）；**10 代 CPU 原生最高 2666** | 华硕官方规格页 + 用户手册 |
| 插槽数 | **两组** DDR4 DIMM（A1 / B1，288-pin），每槽最高 32GB | 华硕官方用户手册 |
| 通道 | 双通道 | 华硕官方规格页 |

按 DDR4-2666、双通道、64-bit（8 字节）算：

```
2666 MT/s × 2 通道 × 8 字节 ≈ 42.6 GB/s
```

> **这是按内存控制器与 DDR4 规格推导的上限，不是某次实测的读数。** 它决定的是「CPU 喂数据给 GPU 的速度」，也就是 **prompt 处理（prefill）的天花板**。生成（decode）是逐 token 的，带宽压力小得多。

**这一栏还带出一个采购结论**：主板只有**两组**插槽，所以 16 GB → 32 GB 是**换掉两条 8 GB**，不是「再插两条」。官方手册的建议是**同厂商、同容量、同 CAS 值**。

### 3.4 16 GB 与 32 GB 的差别在哪一层体现

| 场景 | 16 GB | 32 GB | 差别在哪 |
| --- | --- | --- | --- |
| 加载 7B AWQ（5.19 GiB） | ✅ | ✅ | 无差别，页缓存也放得下 |
| 加载 14B AWQ（9.98 GB 文件） | ⚠️ 页缓存挤爆系统 | ✅ | **这一档是 16 GB 的分水岭** |
| 开统一内存兜底（显存溢出回退） | ❌ 没地方退 | ✅ | 依赖 host 内存余量 |
| Docker 里跑 vLLM + 模型缓存同开 | ⚠️ | ✅ | 容器运行时也要吃 host 内存 |
| 编译 CUDA / 拉镜像 | ⚠️ 容易 OOM | ✅ | 峰值内存需求高 |

**结论：16 GB 到 32 GB 这一档，是「能不能顺畅地跑 14B」的差别，不是「跑得更快」的差别。**

### 3.5 本节要点

- **host 内存比显存更容易先崩**，因为页缓存和容器运行时都在抢；
- mmap 加载的「第二次很快」是拿 host 内存换的；
- 各组件的官方最低要求是可查的，缺的是 **AVX-512 优化路径**，不是**能不能跑**；
- 内存带宽决定 prefill 速度；主板只有 2 个槽，升级是替换不是追加；
- **16 GB → 32 GB 是「能不能跑 14B」的差别。**

---

## 四、第三笔：系统账

### 4.1 门槛不在显卡上

买 GPU 的人盯 compute capability、显存、带宽。但**真正先把人挡在门外的是操作系统版本**。

原因很直白：**每一层都有自己的最低版本要求，而且这些要求是叠加的。** 显卡驱动要新 OS，CUDA 要新 OS，容器运行时也要新 OS。

### 4.2 Windows 侧的版本门槛

以 Windows 10 为例，下面每一行都是**某个组件自己的官方文档写的**：

| 组件 | 官方门槛 | 出处 |
| --- | --- | --- |
| WSL2 本身 | build 19041 及以上 | Microsoft WSL 文档 |
| WSLg | build 19044 及以上 | Microsoft WSLg 文档 |
| CUDA on WSL | Windows 10 **21H2** 及以上 | NVIDIA CUDA on WSL 指南 |
| CUDA 12.8 / 13.5 | Windows 10 **22H2** 及以上 | NVIDIA 安装指南 |
| Ollama（Windows 版） | Windows 10 **22H2** 及以上 | Ollama 官方文档 |
| Docker Desktop | build **19045**，且**官方支持列表不含 Home 版** | Docker 官方安装文档 |

**把 22H2 这个门槛横着划过去，会发现一件事**：**Windows 侧几乎所有 GPU AI 栈都要求 22H2 及以上。** 一个还在 20H2 的机器，不是「慢一点」，而是**一件都装不了**。

### 4.3 Linux 侧的官方支持矩阵（摘要）

| 组件 | 官方口径 |
| --- | --- |
| vLLM | **OS: Linux**；Python **3.11 – 3.14**；GPU compute capability **7.5+**；官方明写*「vLLM does not support Windows natively」* |
| CUDA Toolkit 13.5（Linux） | 支持 Ubuntu **26.04 / 24.04 / 22.04**、Debian 12（已弃用）/ 13 等；已验证版本 26.04.1 / 24.04.5 / 22.04.5；编译器 **GCC 6.x – 16.x** |
| PyTorch 2.15 | 官方 wheel 的 Python 标签覆盖 **cp311 – cp315**；CUDA 变体为 **cu132 / cu134**（**没有 cu130**）；CUDA 13 的 wheel 需要驱动 **≥ 580** 且 **sm_75+** |
| Docker Engine（Ubuntu） | 官方支持的 Ubuntu：**26.10 / 26.04 LTS / 24.04 LTS / 22.04 LTS** |
| Ollama | **未给出任何 Ubuntu 版本要求**，只给驱动版本（550+） |

> **这张表的详细展开、版本选型依据与迁移步骤在 [操作系统选型：从 Windows 20H2 到 Linux 的迁移决策](../os-selection-and-migration/index.md)。** 本文只把它当作第三笔账的入口。

**注意表里两处「版本陷阱」：**

1. **vLLM 0.33.0 只发布 cu130 二进制**，而 PyTorch 2.15.0 的官方 wheel 没有 cu130 变体（cu130 索引下 torch 最高是 2.14.1）。**版本对不上，装出来的东西就不是同一个东西。**
2. **CUDA 13.4 起，CUDA Toolkit 与 NVIDIA 驱动独立安装、独立版本化**，`cuda-toolkit` 元包**不装驱动**。这既是好消息（不用再纠缠驱动版本跟 Toolkit 绑死），也是坑（驱动得自己装够新）。

### 4.4 生命周期：选型的硬边界

| 系统 | 官方退役/维护时间 |
| --- | --- |
| Windows 10 20H2 | **早已 EOL**（2022-05-11） |
| Windows 10 Home / Pro | 同日退役（2025-10-14） |
| Ubuntu 22.04 LTS | 标准安全维护至 **2027-05** |
| Ubuntu 24.04 LTS | 标准安全维护至 **2029-05** |
| Ubuntu 26.04 LTS | 标准安全维护至 **2031-05** |

> **生命周期与维护期的官方口径以 [Ubuntu 发布周期](https://ubuntu.com/about/release-cycle) 与 [Windows 生命周期](https://learn.microsoft.com/en-us/lifecycle/products/windows-10-home-and-pro) 为准。**

**一张 2025 年之后还在用的 Win10 机器，最该做的第一件事不是谈 Linux，而是确认它还能不能升 Win11。** 这决定了后面所有选项是否还成立。

### 4.5 本节要点

- **门槛是叠加的**：驱动要新 OS，CUDA 要新 OS，容器运行时也要新 OS；
- Windows 侧几乎所有 GPU AI 栈都卡在 **22H2**；
- Linux 侧版本对不齐更隐蔽——**vLLM 的 cu130 与 PyTorch 2.15 的 wheel 变体就错开了**；
- **先确认生命周期，再谈技术选型。**

---

## 五、把一台具体的配置摊开对账

现在把三笔账用到一台真实机器上。配置来自厂商官方页面：

| 项 | 配置 | 来源 |
| --- | --- | --- |
| 操作系统 | Windows 10 家庭版 64 位，**20H2** | 实机 |
| CPU | Intel Core i5-10400F @ 2.90GHz，6 核 12 线程，14 nm | Intel ARK |
| 内存 | 16 GB（2 × 8GB DDR4 2666） | 实机 / 华硕官方规格页 |
| GPU | NVIDIA GeForce RTX 3060 12GB（compute capability 8.6） | NVIDIA 官方 |
| 主板 | 华硕 B560M-T（B560 芯片组，2 组 DDR4 槽，4 × SATA 6Gb/s，1 × M.2 Key M） | 华硕官方规格页 + 用户手册 |
| 硬盘 | WD Green SN350 480GB（**M.2 NVMe**，PCIe 3.0 x4） | 西部数据官方 |
| 显示器 | AOC 24B2W1（23.8 英寸） | 实机 |

### 5.1 逐项对账

**① 显存账：12 GiB**

| 目标 | 结论 |
| --- | --- |
| 7B AWQ / 8B 4bit | ✅ 舒服，还剩约 5.6 GiB 给 KV cache |
| 14B AWQ | ⚠️ 能跑，KV cache 只剩约 1.5 GiB，长上下文/多并发会 OOM |
| 14B Int8 / 7B BF16 / 32B | ❌ 权重超了 |
| 全参训练 | ❌ 不是这张卡的事 |
| LoRA / QLoRA 微调 7B | ⚠️ 取决于量化与序列长度，见下一篇 |

**② 内存账：16 GB**

- 页缓存要装下 14B AWQ 的 9.98 GB 文件 → **不够**；
- 结论：**这一笔是当前配置最该修的**。

**③ 系统账：Win10 20H2**

- WSL2 本身 ✅，**其余全 ❌**（§4.2 的门槛全部要求 22H2+）；
- Windows 10 已退役 → **必须先升 Win11**（前提是硬件支持，BIOS 的 PTT / Secure Boot 是前置条件）。

### 5.2 改造优先级

按「不花钱先做 → 花钱但收益最大 → 锦上添花」排：

| 优先级 | 动作 | 为什么排这个位置 |
| --- | --- | --- |
| **P0** | 确认能否升 Win11（查 BIOS 的 PTT / Secure Boot） | 零成本，且决定后面所有选项是否成立 |
| **P0** | 内存 16 GB → 32 GB（**换** 2 × 16GB，同型号同容量） | 唯一能解开「14B 装得下但跑不动」的改动 |
| **P1** | 核验电源 ≥ 550W | NVIDIA 官方对 RTX 3060 的电源建议；主板供电为 1 × 24-pin + 1 × 8-pin +12V |
| **P1** | 加一块 SATA SSD（主板 4 个 SATA 口全空，包装含 2 根数据线） | 装系统的盘和放模型的盘分开，见 [本地存储的部署清单](../storage-and-disk-layout/index.md) |
| **P2** | BIOS 里查 Above 4G Decoding / Re-Size BAR | 收益不确定，取决于硬件是否支持 |
| — | **不换 CPU、不换显卡** | sm_86 已在 vLLM（≥7.5）、Ollama、PyTorch 的舒适区；**换卡的收益远小于加内存** |

**注意 PCIe 这一栏**：华硕官方规格页写明，主板那条 x16 插槽在**第十代英特尔处理器**下是 **PCIe 3.0 x16** 模式。RTX 3060 12GB 是 PCIe 4.0 x16 的卡，插上去会跑在 3.0 x16 上。**这是主板 × CPU 共同决定的，换操作系统改不了。**

### 5.3 这台机器的最终判断

| 用途 | 结论 |
| --- | --- |
| API 调用开发 | ✅ 完全够 |
| 本地推理（Ollama / llama.cpp，7B AWQ） | ✅ 够 |
| 14B AWQ 推理 | ⚠️ 要先加内存 |
| LoRA / QLoRA 微调 7B | ⚠️ 内存 32 GB 之后可尝试 |
| 全参训练 | ❌ |
| vLLM | ❌ 当前系统版本不可用；升 Win11 后可走 WSL，或换 Linux |

---

## 六、边界与小结

**四条带走的：**

1. **三笔账分开算**：显存看权重与 KV cache，内存看页缓存与运行时，系统看版本门槛。混在一起算，结果就是「卡不够」这三个字——然后买错东西。
2. **权重字节数用官方 API 取**，不要用「参数量 × 字节数」当结论——那是下限估算。
3. **12 GiB 的真实边界**：7B 量化舒服，14B 量化很紧，14B Int8 与 32B 没戏；**训练是另一笔账**。
4. **16 GB → 32 GB 是「能不能跑 14B」的差别**，不是「快多少」的差别。主板只有 2 个内存槽，这是替换不是追加。

**本文没讲、留给后面的：**

- 操作系统具体选哪个版本、怎么迁 → [操作系统选型](../os-selection-and-migration/index.md)
- 加盘买什么、怎么接、怎么分区、怎么验 → [本地存储的部署清单](../storage-and-disk-layout/index.md)
- 驱动 / CUDA / vLLM 容器怎么装 → [本地 GPU 栈落地](../gpu-stack-deployment/index.md)
- 硬件到手怎么验 → [显卡功能验证](../../../engineering/L2-tooling/gpu-verification/index.md)

**边界与未核实项：**

- 显存一栏里「装得下吗」判的是**权重下限**。KV cache 的实际占用随模型结构、上下文长度和并发数变化，本文按 vLLM 默认的 90% 显存占用给出**剩余空间**，**不是实测峰值**。
- **NVIDIA 官方的 Resizable BAR 支持页在核对时返回 404**，本文因此不对 ReBAR 在该平台是否可用下结论，只标注「去 BIOS 里查有没有这个选项」。
- 内存带宽 42.6 GB/s 是**按 DDR4-2666 双通道 64-bit 推导的上限**，不是实测读数。
- 各组件的版本要求会随版本变。**本文核对时间 2026-12-02**，落地前请以对应项目的官方文档当时的状态为准。

---

## 引用

本文涉及的规格数字、版本要求与默认值，取自以下官方来源（核对时间：2026-12-02）：

| 事实 | 出处 |
| --- | --- |
| i5-10400F 的核心数、线程数、频率、内存类型与最大容量、PCIe 代际、指令集 | [Intel ARK — Core i5-10400F](https://www.intel.com/content/www/us/en/products/sku/199278/intel-core-i510400f-processor-12m-cache-up-to-4-30-ghz/specifications.html) |
| B560M-T 的内存规格（DDR4、10 代 CPU 原生 2666、双通道）、两组 DIMM 插槽、每槽 32GB、M.2 Key M 支持 PCIe 3.0 x4 与 SATA、4 × SATA 6Gb/s、供电接口 | [华硕 B560M-T 官方规格页](https://www.asus.com.cn/motherboards-components/motherboards/others/b560m-t/techspec/) 与[官方用户手册（C17744）](https://dlcdnets.asus.com/pub/ASUS/mb/LGA1200/B560M-T/C17744_B560M-T_UM_12P_WEB.pdf) |
| RTX 3060 12GB 的 compute capability 8.6 与电源建议 | [NVIDIA GeForce RTX 30 系列官方页](https://www.nvidia.com/en-us/geforce/graphics-cards/30-series/rtx-3060-3060ti/) |
| WD Green SN350 480GB 是 M.2 NVMe（PCIe 3.0 x4） | [西部数据 WD Green SN350 官方页](https://www.westerndigital.com/products/internal-drives/wd-green-sn350-nvme-ssd) |
| 各模型量化版本的权重字节数 | Hugging Face 官方模型 API：`https://huggingface.co/api/models/<仓库名>?blobs=true`，逐仓库查询 `.safetensors` 文件的 `size` 求和 |
| vLLM 的系统要求（OS: Linux、Python 3.11–3.14、compute capability 7.5+）、`--gpu-memory-utilization` 默认 0.9、*「vLLM does not support Windows natively」* | [vLLM — GPU Installation](https://raw.githubusercontent.com/vllm-project/vllm/main/docs/getting_started/installation/gpu.md) 与 [gpu.cuda.inc.md](https://raw.githubusercontent.com/vllm-project/vllm/main/docs/getting_started/installation/gpu.cuda.inc.md) |
| CUDA Toolkit 13.5 支持的 Linux 发行版、已验证版本、编译器区间、CUDA 13.4 起 Toolkit 与驱动解耦 | [CUDA Installation Guide for Linux](https://docs.nvidia.com/cuda/cuda-installation-guide-linux/) |
| PyTorch 2.15.0 的 Python 标签（cp311–cp315）、CUDA 变体（cu132 / cu134，无 cu130）、CUDA 13 wheel 需驱动 ≥580 且 sm_75+ | [PyTorch 官方 wheel 分发索引](https://download.pytorch.org/whl/torch/) 与 [PyTorch 2.15 — CUDA Semantics](https://docs.pytorch.org/docs/2.15/notes/cuda.html) |
| Docker Engine 官方支持的 Ubuntu 版本 | [Docker — Install Docker Engine on Ubuntu](https://docs.docker.com/engine/install/ubuntu.md) |
| Ollama 支持 compute capability 5.0+、驱动 550+（5.0–6.2 需 570+）、RTX 30 系列在支持表内 | [Ollama — Hardware support](https://raw.githubusercontent.com/ollama/ollama/main/docs/gpu.mdx) |
| bitsandbytes 的系统要求（Python 3.10+、PyTorch 2.4+、CPU 最低 AVX2 / 优化 AVX512F+AVX512BF16、GPU SM60+ 最低 SM75+ 推荐、Windows 侧基线 Windows 11 / Server 2022+） | [bitsandbytes 官方 README](https://raw.githubusercontent.com/bitsandbytes-foundation/bitsandbytes/main/README.md) |
| llama.cpp 的 CPU 构建步骤、`libssl-dev` 可选、oneAPI 路径让无 AVX-512/VNNI 的 Intel CPU 用上 `avx_vnni`、`GGML_CUDA_ENABLE_UNIFIED_MEMORY=1` | [llama.cpp — build.md](https://raw.githubusercontent.com/ggml-org/llama.cpp/master/docs/build.md) 与 [CMakeLists.txt](https://raw.githubusercontent.com/ggml-org/llama.cpp/master/CMakeLists.txt) |
| WSL2 build 19041+、WSLg build 19044+、CUDA on WSL 需 Win10 21H2+、Ollama Windows 需 22H2+ | [Microsoft WSL 安装文档](https://learn.microsoft.com/zh-cn/windows/wsl/install) 与 [NVIDIA CUDA on WSL](https://docs.nvidia.com/cuda/wsl-user-guide/index.html) / [Ollama Windows 文档](https://docs.ollama.com/windows) |
| Docker Desktop 要求 build 19045 且官方支持列表不含 Home 版 | [Docker Desktop — Windows 安装](https://docs.docker.com/desktop/setup/install/windows-install/) |
| Windows 10 Home / Pro 的退役日期 | [Microsoft 生命周期 — Windows 10 Home and Pro](https://learn.microsoft.com/en-us/lifecycle/products/windows-10-home-and-pro) |
| Ubuntu 各版本的标准安全维护截止 | [Ubuntu Release Cycle](https://ubuntu.com/about/release-cycle) |
| 权重占用 ≈ 参数量 × 每参数字节；KV cache ≈ 2 × 层数 × 头数 × head_dim × 序列长度 × 字节 × 并发 | 通用估算，非厂商公式；推导过程见 [本地推理与自托管](../local-inference-and-self-hosting/index.md) |
