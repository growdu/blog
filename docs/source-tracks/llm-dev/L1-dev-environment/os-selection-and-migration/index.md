---
description: "换操作系统这件事，先问是不是必须换，再问换成哪个版本，最后才问单系统还是双系统。本文用各项目官方文档把 Linux 的真实收益、Windows 的版本门槛、Ubuntu 各版本的支持矩阵摊成对照表，并给出一台 12GB 显存消费级配置的具体选型结论与迁移路线。"
---

# 操作系统选型：从 Windows 20H2 到 Linux 的迁移决策

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。把「要不要换成 Linux」拆成四个必须按顺序回答的问题：不动 OS 这个选项还成不成立、Linux 换来的到底是什么、换成哪个版本、单系统还是双系统。用 CUDA / vLLM / PyTorch / Docker / Ollama 的官方文档把 Windows 侧与 Linux 侧的门槛列成两张矩阵，用 Ubuntu 官方发布日程与生命周期表做版本对照，并指出 26.04 在 16GB 内存机器上三个具体的坑（Python 3.14 默认、/tmp 默认 tmpfs、Wayland-only 桌面）。最后给出一台具体配置的选型结论与迁移路线。 | 2026-12-02 |

> 本文是「大模型开发」合集的本地部署专题第二篇。
>
> 同阶段：
>
> - [本地部署的硬件基线：显存、内存与系统门槛](../hardware-baseline/index.md) —— 本文的上游：先算三笔账
> - [本地推理与自托管：选型、部署与硬件账](../local-inference-and-self-hosting/index.md) —— 进阶文
> - [本地存储的部署清单：从采购到装后验证](../storage-and-disk-layout/index.md) —— 磁盘怎么分
> - [本地 GPU 栈落地：驱动、CUDA、vLLM 容器与工具链](../gpu-stack-deployment/index.md) —— 装完怎么跑起来

上一篇把三笔账算完，结论落在「这台机器的瓶颈是内存，系统版本是硬门槛」。

这一篇处理那个门槛本身：**操作系统到底要不要换、换成什么。**

「换 Linux 好不好」是个被问得最多、也最容易被一句话糊弄过去的问题。常见的两种糊弄方式：

- 「Linux 更适合开发环境」——**没说清适合什么**；
- 「Windows 也行，用 WSL 就行」——**没说清 WSL 是不是官方推荐路径**。

本文按四个必须按顺序回答的问题走一遍。

---

## 一、地图：四个问题，顺序不能反

```
┌──────────────────────────────────────────────────┐
│ ④ 单系统还是双系统？                              │
│    磁盘布局 / 日常需求还在不在 Windows 上          │
├──────────────────────────────────────────────────┤
│ ③ 换成哪个版本？                                  │
│    24.04 / 26.04 / 22.04 —— 各组件官方支持矩阵    │
├──────────────────────────────────────────────────┤
│ ② 换来的到底是什么？                              │
│    哪些能力在 Linux 上是原生、在 Windows 上是绕行  │
├──────────────────────────────────────────────────┤
│ ① 不动 OS 这个选项，还成不成立？                 │
│    生命周期 / 版本门槛 —— 这一关过不去，后面免谈   │
└──────────────────────────────────────────────────┘
```

**顺序的关键在第 ① 步。**

很多讨论直接从「Linux vs Windows」开始，跳过了「不动 OS」这一档。**但对一台机器来说，第一档往往是「维持现状 + 升级」**，不是「换发行版」。

对本文这台机器（Win10 家庭版 20H2）来说，第 ① 步的答案是：**维持现状不成立，但「升级到 Win11 后维持 Windows」成立。** 这个答案一旦确定，Linux 的价值就从「唯一出路」降级成「要不要多付出运维成本换一个更顺的路径」——**这是一个完全不同量级的决策。**

---

## 二、第 ① 步：先确认「不动 OS」还成不成立

### 2.1 生命周期是第一道门

| 系统 | 官方口径 | 状态 |
| --- | --- | --- |
| Windows 10 20H2 | **2022-05-11 结束支持** | 已 EOL |
| Windows 10 Home / Pro | **2025-10-14 同日退役** | 已退役 |
| Windows 11 | 官方支持中 | ✅ |

**注意「Home 与 Pro 同日退役」这一条**：很多人以为「买 Home 版是不是少支持几年」，实际上**两者是同一天**。Home 与 Pro 的差别在功能，不在生命周期。

**这意味着：一台还在 Win10 的机器，第一件该做的不是讨论 Linux，而是确认它还能不能升 Win11。**

### 2.2 版本门槛才是真正卡人的地方

「升到 Win11」听起来像免费的升级，但**对 GPU AI 栈来说，Win11 这个目标本身还不够**。逐个组件看官方文档：

| 组件 | 官方 Windows 门槛 | 出处 |
| --- | --- | --- |
| WSL2 本身 | build **19041** 及以上 | Microsoft WSL 文档 |
| WSLg | build **19044** 及以上 | Microsoft WSLg 文档 |
| CUDA on WSL | Windows 10 **21H2** 及以上 | NVIDIA CUDA on WSL 指南 |
| CUDA 12.8 / 13.5 | Windows 10 **22H2** 及以上 | NVIDIA 安装指南 |
| Ollama（Windows 版） | Windows 10 **22H2** 及以上 | Ollama 官方文档 |
| Docker Desktop | build **19045**，且**官方支持列表不含 Home 版** | Docker 官方安装文档 |

**横着看这张表，有一条线特别清楚：Windows 侧几乎所有 GPU AI 栈都要求 22H2 及以上。**

20H2 → 22H2 → Win11，是一条**必须走完的升级路径**（中间不能跳）。而每一步都要先确认硬件支持——Win11 的前置条件里，**TPM 2.0 与 Secure Boot 的支持情况要进 BIOS 看**，这是这台主板能不能升 Win11 的决定性因素。

> **这一步的成本是零，但它的结论决定后面所有选项。** 在讨论「Linux 好不好」之前，先花十分钟进 BIOS 看一下 PTT / Secure Boot 在不在。

### 2.3 「不动 OS」这一档的完整清单

把它写全，方便对照：

| 档位 | 需要做什么 | 适合谁 |
| --- | --- | --- |
| **A. 维持 Win10 20H2** | 什么都不做 | **谁都不适合**——GPU 栈一件都装不了，系统也不再有安全更新 |
| **B. 升到 Win11** | 20H2 → 22H2 → Win11 | 日常离不开 Windows 软件的人 |
| **C. 装 Linux（双系统）** | 加一个 Linux 系统，Windows 保留 | 既要 Windows 日常，又要做 GPU 开发的人 |
| **D. 换成单系统 Linux** | 重装 | 这台机器只做开发的人 |

**本文这台机器的现实起点是 B**：先升 Win11（或者升 Win11 与装 Linux 同时规划）。**「换 Linux」是在 B 之上多出来的一个选项，不是 B 的替代品。**

---

## 三、第 ② 步：Linux 换来的到底是什么

### 3.1 逐场景的能力对照

这是全文最该记住的一张表。**每一格都来自对应组件的官方文档，不是推测。**

| 用途 | Windows 11 + WSL2 | Linux 原生 | 差别有多大 |
| --- | --- | --- | --- |
| API 调用开发 | ✅ | ✅ | **无差别** |
| llama.cpp / Ollama 本地推理 | ✅ | ✅ | **无差别** |
| **vLLM** | ⚠️ 官方明写*「does not support Windows natively」*，只给 WSL 路径；且 WSL 默认只分配 50% 内存，官方建议 `export MAX_JOBS=1` | ✅ | **最大的一档** |
| **Docker 容器化** | ⚠️ Docker Desktop 官方支持列表不含 Home 版；只能走 WSL 后端 | ✅ 原生 Docker Engine | 大 |
| 微调（peft / bitsandbytes / unsloth） | ⚠️ WSL 下路径、CUDA 版本容易对不齐 | ✅ | 中 |
| 全参训练 | ❌ | ❌ | **无差别**（显存不够） |

**这张表能读出三件事：**

1. **本地推理这件事，Windows 和 Linux 没差别。** 如果你只是想用 Ollama 跑个 7B，升到 Win11 就够了，不用换系统。
2. **真正拉开差距的是 vLLM 和 Docker。** 这两件事在 Linux 上是原生支持，在 Windows 上是「官方明确不支持，只能绕」。
3. **训练在两边都不行**，原因是显存而不是系统。

### 3.2 「WSL 就行」这句话的准确说法

vLLM 官方文档里确实提了 WSL：

> *「vLLM does not support Windows natively. To run vLLM on Windows, you can use the Windows Subsystem for Linux (WSL) with a compatible Linux distribution, or use some community-maintained forks...」*

**注意这句的语气**：先说「不支持原生」，再给「可以用 WSL」，并且末尾提到还有社区维护的分支。**这是「给条出路」，不是「推荐路径」。**

更具体地，vLLM 官方文档在 WSL 相关处还写了：

> WSL 默认只分配 **50%** 内存，官方建议 `export MAX_JOBS=1`。

**把这两条放一起看**：在 WSL 上跑 vLLM，内存默认只有一半、编译并发被建议压到 1，还要自己处理 Windows 侧路径与 CUDA 版本的对齐。**这不是「一样，只是多一层」，是「多一层，且这一层有官方承认的摩擦」。**

### 3.3 Linux 侧的「工具链一致」也是收益

这一条不容易被量化，但很实在：

| 组件 | Linux 侧的官方基座 |
| --- | --- |
| vLLM 官方 Docker 镜像 | **Ubuntu 24.04** |
| CUDA 13.5 已验证版本 | Ubuntu **26.04.1** / **24.04.5** / **22.04.5** |
| PyTorch 2.15 官方 wheel | `manylinux_2_28`（要求 glibc ≥ 2.28） |

**宿主机跟容器基座对齐，是最省心的一种配置。** vLLM 官方文档里与 Ubuntu 版本直接相关的唯一表述就是：*「Ubuntu 24.04, the base of the default vLLM image, ships GCC 13 by default」*。

### 3.4 本节要点

- **本地推理不构成换系统的理由**，升 Win11 就够；
- **vLLM 和 Docker 才构成理由**，而且是量级差别；
- WSL 是官方给的出路，不是推荐路径——它有官方承认的摩擦（50% 内存、`MAX_JOBS=1`）；
- 训练在哪个系统上都不行，别把它算进 Linux 的收益。

---

## 四、第 ③ 步：换成哪个版本

### 4.1 版本不是挑「最新」，是挑「组件都认」

**这一步的正确做法是反过来问：我要用的组件，官方支持哪些版本？**

把 CUDA 三个版本的官方支持矩阵横着摆：

| 发行版 | CUDA 12.4 | CUDA 12.8 | CUDA 13.5 |
| --- | --- | --- | --- |
| Ubuntu 26.04 LTS | ❌ | ❌ | ✅（验证版本 26.04.1） |
| Ubuntu 24.04 LTS | ❌ | ✅（z ≤ 1） | ✅（验证版本 24.04.5） |
| Ubuntu 22.04 LTS | ✅（z ≤ 3） | ✅（z ≤ 5） | ✅（验证版本 22.04.5） |
| Debian 12 | ✅（12.x ≤ 4） | ✅ | ⚠️ **已弃用**（CUDA 13.5 是最后一个支持版本） |
| Debian 13 | ❌ | ❌ | ✅ |

**读这张表得出的第一个结论：新版 CUDA 的支持面是往下兼容的**——CUDA 13.5 同时支持三个 Ubuntu LTS，而 CUDA 12.4 只认到 22.04。**选一个新一点的 LTS，比选一个老的 LTS 更安全**，因为新 CUDA 反而支持更多发行版。

（验证版本的完整字段：26.04.1 = kernel 7.0.0-31 / GCC 15.2.0 / glibc 2.43；24.04.5 = kernel 7.0.0-38 / GCC 13.3.0 / glibc 2.35；22.04.5 = kernel 6.5.0-45 / GCC 12.3.0 / glibc 2.35。）

### 4.2 另一个约束：编译器

vLLM 官方文档在源码构建一节写着：

> *「Building from source requires GCC/G++ ≥ 13. Ubuntu 24.04, the base of the default vLLM image, ships GCC 13 by default.」*

把它和 CUDA 的编译器区间对起来：

| Ubuntu | 默认 GCC | 满足 vLLM 源码编译的 GCC ≥ 13？ |
| --- | --- | --- |
| 22.04 | 12.3.0 | ❌ |
| 24.04 | 13.3.0 | ✅ |
| 26.04 | 15.2.0 | ✅（CUDA 13.5 支持 GCC 6.x – 16.x） |

**所以 22.04 有一个隐藏的坑**：它能装 CUDA 13.5，但**不能直接源码编译 vLLM**（除非自己装新版 GCC）。

### 4.3 生命周期：版本选型的硬边界

| 版本 | 发布 | 标准安全维护至 | Ubuntu Pro (ESM) 至 |
| --- | --- | --- | --- |
| **26.04 LTS**（Resolute Raccoon） | 2026-04 | **2031-05** | 2036-05 |
| **24.04 LTS**（Noble） | 2024-04 | **2029-05** | 2034-05 |
| **22.04 LTS**（Jammy） | 2022-04 | **2027-05** | 2032-05 |
| 26.10（临时版，Stonking） | 2026-10 | 2027-07（仅标准维护） | — |

> **口径提示**：26.04 的截止日期存在两个官方表述——release-cycle 表写 **May 2031**，而 26.04 的 release notes 写 *「will be supported until April 2031」*。两者相差一个月，本文不做统一，取更保守的那个理解。

### 4.4 三方对照

| | **24.04 LTS** | 26.04 LTS | 22.04 LTS |
| --- | --- | --- | --- |
| 标准维护到 | 2029-05 | 2031-05 | 2027-05 |
| CUDA 13.5 | ✅ 24.04.5 | ✅ 26.04.1 | ✅ 22.04.5 |
| vLLM 官方 Docker 镜像基座 | ✅ **就是它** | ❌ | ❌ |
| vLLM 源码编译需 GCC ≥ 13 | ✅ 13.3.0 | ✅ 15.2.0 | ❌ 12.3.0 |
| 默认 Python | 3.12 | 3.14 | 3.10（vLLM 要 3.11+ ❌） |
| Docker Engine 官方支持 | ✅ | ✅ | ✅ |
| PyTorch 2.15 wheel 覆盖 | cp312 ✅ | cp314 ✅ | cp310 ❌ |
| `/tmp` 默认 tmpfs | ❌（在磁盘上） | ⚠️ **✅（吃内存）** | ❌ |
| 桌面 Wayland-only | ❌（X11 仍在） | ⚠️ **✅** | ❌ |
| cgroup v1 | 仍在 | ⚠️ **已移除** | 仍在 |

### 4.5 26.04 在 16GB 内存机器上的三个坑

**26.04 完全可用，但有三个变化值得单独拎出来**，因为它们直接影响小内存机器：

**坑一：`/tmp` 默认变成 tmpfs。**

Ubuntu 26.04 的 release notes 写着：

> *「Ubuntu now comes with the upstream tmp.mount unit by default. As a result, the /tmp directory is now a tmpfs file system by default.」*

**tmpfs 是拿 RAM 当磁盘用。** pip 的临时文件、编译产物、模型下载的中间文件，全都会挤占内存。在 16GB（乃至 32GB）的机器上，这是一个会突然咬人的默认值。

**坑二：桌面会话只跑 Wayland。**

> *「The Ubuntu Desktop session now runs only on the Wayland back end, because GNOME Shell can no longer run as an X.org session.」*
> *「Machines using Nvidia graphics now fully support Wayland.」*

X11 应用走 XWayland 兼容层，KDE/Xfce/MATE/i3 等其他 X11 会话仍可启动。**如果你要接电视、录屏、远程控制，这三个变化（Wayland-only + GNOME 50）需要提前知道。**

**坑三：默认 Python 从 3.12 跳到 3.14。**

好消息是官方都覆盖了：**vLLM 要求 Python 3.11–3.14**，**PyTorch 2.15.0 的官方 wheel 标签覆盖 cp311–cp315**——**3.14 落在两者范围内，不需要退版本**。

但 26.04 发布才几个月，**第三方 wheel 的 cp314 覆盖度不如 3.12**。这是一个「官方口径没问题、但生态余量小」的问题。

### 4.6 本节结论

> **推荐 Ubuntu 24.04 LTS。** 四条理由每条都能对上官方原文：
>
> 1. vLLM 官方 Docker 镜像的基座就是 Ubuntu 24.04，宿主机跟基座对齐最省事；
> 2. CUDA 13.5 在 24.04.5 上有官方验证版本；
> 3. vLLM 源码编译要求 GCC ≥ 13，24.04 默认 GCC 13.3.0 刚好达标；
> 4. 默认 Python 3.12 的第三方 wheel 覆盖度最好，且 `/tmp` 留在磁盘、Wayland 尚未独占桌面。

**26.04 也完全可行**，代价是接受 `/tmp` tmpfs、Wayland-only、Python 3.14 三件事（**在 16GB 内存机器上，tmpfs 那条要格外注意**）。

**22.04 不推荐**：2027-05 到期、默认 GCC 不满足 vLLM 源码编译、默认 Python 3.10 不满足 vLLM。

---

## 五、第 ④ 步：单系统还是双系统

### 5.1 三个方案

| 方案 | 结构 | 适合谁 | 代价 |
| --- | --- | --- | --- |
| **C. 双系统** | Windows 独占一块盘，Linux 独占另一块盘 | 既要 Windows 日常，又要做 GPU 开发 | 两套系统各自的维护成本；磁盘布局要想清楚 |
| **D. 单系统 Linux** | 整台机器只有 Linux | 这台机器只做开发 | 日常 Windows 需求（Office、微信、国产软件、游戏）全没了 |
| **B+ . Windows 11 单系统 + WSL** | 只有 Windows，Linux 跑在 WSL 里 | 不想重装，只跑 llama.cpp / Ollama | **vLLM 与 Docker 这块吃亏** |

### 5.2 双系统的磁盘布局

Ubuntu 官方安装教程里有一句直接对应这个场景：

> *「If you have multiple hard drives, you can select where Ubuntu is installed. This option allows you to install Ubuntu alongside an existing OS as long as they each have their own drive.」*

**两块盘各自独立，是最省心的双系统形态**——安装器选「Erase disk and install Ubuntu」时只需选中目标盘，不会碰到另一块盘上的 Windows。

本文这台机器的推荐布局：

```
NVMe 480GB（现有）              SATA SSD（新增）
├─ Windows 11  ≈ 200GB         └─ Ubuntu 24.04（整盘）
└─ 剩余空间给 Windows 用           ├─ /      100GB
                                  ├─ /data  剩余（模型与容器）
                                  └─ swap   16GB
```

**为什么 Linux 放 SATA 而不是反过来**：Windows 已经装在 NVMe 上，动它风险大；**新增 SATA SSD 只花一块盘的钱，Windows 那边零风险。** 具体采购与接线细节见 [本地存储的部署清单](../storage-and-disk-layout/index.md)。

**swap 为什么只给 16GB**：32GB 内存的机器上，推理与微调场景的 swap 只用来防止 OOM 杀进程，不承担实际负载。给 16GB 足够，而且 swap 放 SATA 比放 NVMe 慢，更不该指望它扛事。

### 5.3 一个容易被忽略的细节：Secure Boot

双系统装 grub 时，**Secure Boot 是最常见的拦路虎**。实务上的做法是：

1. 装 Ubuntu 前**临时关掉 Secure Boot**；
2. 装完 Ubuntu，**再把 Secure Boot 开回来**——Ubuntu 的 shim 支持 Secure Boot；
3. 后续更新内核不会因为 Secure Boot 而失败。

**具体 BIOS 选项与操作顺序在 [本地存储的部署清单](../storage-and-disk-layout/index.md) 里，那篇是照着主板丝印一步一步写的。**

---

## 六、边界与小结

**四条带走的：**

1. **先确认「不动 OS」还成不成立**，再谈换不换。Win10 已退役，20H2 的机器必须先解决升级路径——**这一步零成本，但结论决定后面所有选项**。
2. **本地推理不构成换系统的理由**；真正拉开差距的是 **vLLM 与 Docker**。WSL 是官方给的出路，不是推荐路径。
3. **版本选型的正确做法是反过来问「组件官方支持哪些版本」**，不是挑最新。**24.04 LTS 是官方口径最一致的选择**（vLLM 镜像基座、CUDA 验证版本、GCC 13、Python 3.12 全都对齐）。
4. **26.04 在 16GB 内存机器上要注意 `/tmp` 默认 tmpfs**——这是它比 24.04 多出来的一个真实风险。

**本文没讲、留给后面的：**

- 磁盘具体怎么买、怎么接、怎么分区、怎么验 → [本地存储的部署清单](../storage-and-disk-layout/index.md)
- 驱动、CUDA、vLLM 容器怎么装起来 → [本地 GPU 栈落地](../gpu-stack-deployment/index.md)
- 三笔账怎么算 → [本地部署的硬件基线](../hardware-baseline/index.md)

**边界与未核实项：**

- **各组件的版本要求会随版本变**，本文核对时间 2026-12-02。落地前请以对应项目官方文档当时的状态为准。
- **Ubuntu 26.04 的维护截止有两个官方表述**（release-cycle 表的 May 2031 与 release notes 的 April 2031），本文未做统一。
- **Windows 11 能否升上去，取决于这台主板的 BIOS 是否提供 TPM 2.0 与 Secure Boot 支持**——这一项需要进 BIOS 实机确认，本文无法代为判定。
- **单系统 Linux 的「日常需求没了」是取舍判断，不是技术事实**。是否值得取决于这台机器在日常生活里承担什么角色，本文不做价值判断。

---

## 引用

本文涉及的版本要求、支持矩阵与生命周期，取自以下官方来源（核对时间：2026-12-02）：

| 事实 | 出处 |
| --- | --- |
| vLLM 的系统要求（OS: Linux、Python 3.11–3.14、compute capability 7.5+）、*「vLLM does not support Windows natively」*、WSL 内存默认 50% 与 `MAX_JOBS=1` 的建议、源码编译需 GCC ≥ 13、*「Ubuntu 24.04, the base of the default vLLM image, ships GCC 13 by default」*、官方 Docker 镜像基座为 Ubuntu 24.04 | [vLLM — GPU Installation](https://raw.githubusercontent.com/vllm-project/vllm/main/docs/getting_started/installation/gpu.md) 与 [gpu.cuda.inc.md](https://raw.githubusercontent.com/vllm-project/vllm/main/docs/getting_started/installation/gpu.cuda.inc.md) |
| CUDA 12.4 / 12.8 / 13.5 支持的 Linux 发行版、已验证版本（OS / kernel / GCC / glibc）、编译器区间 GCC 6.x–16.x、Debian 12 在 13.5 已弃用 | [CUDA Installation Guide for Linux](https://docs.nvidia.com/cuda/cuda-installation-guide-linux/)、[CUDA 12.8 归档](https://docs.nvidia.com/cuda/archive/12.8.0/cuda-installation-guide-linux/index.html)、[CUDA 12.4 归档](https://docs.nvidia.com/cuda/archive/12.4.0/cuda-installation-guide-linux/index.html) |
| Ubuntu 26.04 的 Python 3.12 → 3.14、GCC → 15.2、glibc → 2.43、`/tmp` 默认 tmpfs（systemd `tmp.mount`）、Ubuntu Desktop 会话只跑 Wayland、NVIDIA 机器已完整支持 Wayland、GNOME 50、cgroup v1 移除、驱动安装方式 `ubuntu-drivers install --recommended` 与 `nvidia:595` | [Ubuntu 26.04 LTS — Summary for LTS users](https://documentation.ubuntu.com/release-notes/26.04/summary-for-lts-users/) 与 [Ubuntu 26.04 — Release schedule](https://documentation.ubuntu.com/release-notes/26.04/schedule/) |
| Ubuntu 各版本的标准安全维护与 Ubuntu Pro (ESM) 截止；LTS 五年标准维护、ESM 再十年、Legacy 再五年 | [Ubuntu Release Cycle](https://ubuntu.com/about/release-cycle) |
| Docker Engine 官方支持的 Ubuntu 版本（26.10 / 26.04 LTS / 24.04 LTS / 22.04 LTS）；Ubuntu 衍生版不官方支持 | [Docker — Install Docker Engine on Ubuntu](https://docs.docker.com/engine/install/ubuntu.md) |
| PyTorch 2.15.0 的 Python 标签覆盖 cp311–cp315、CUDA 变体 cu132 / cu134、Linux wheel 为 `manylinux_2_28`、Linux 要求 glibc ≥ 2.28 | [PyTorch 官方 wheel 分发索引](https://download.pytorch.org/whl/torch/) 与 [PyTorch — Installation](https://pytorch.org/get-started/locally/) |
| Ollama 未给出任何 Ubuntu 版本要求，只要求驱动 550+（5.0–6.2 架构需 570+） | [Ollama — Hardware support](https://raw.githubusercontent.com/ollama/ollama/main/docs/gpu.mdx) 与 [Ollama — Linux](https://docs.ollama.com/linux) |
| WSL2 需 build 19041+、WSLg 需 build 19044+ | [Microsoft WSL 安装文档](https://learn.microsoft.com/zh-cn/windows/wsl/install) |
| CUDA on WSL 需 Windows 10 21H2+；CUDA 12.8 / 13.5 需 Windows 10 22H2+ | [NVIDIA CUDA on WSL](https://docs.nvidia.com/cuda/wsl-user-guide/index.html) 与 [CUDA 安装指南（Windows）](https://docs.nvidia.com/cuda/cuda-installation-guide-windows/) |
| Ollama Windows 版要求 Windows 10 22H2+ | [Ollama — Windows](https://docs.ollama.com/windows) |
| Docker Desktop 要求 build 19045，且官方支持列表不含 Home 版 | [Docker Desktop — Windows 安装](https://docs.docker.com/desktop/setup/install/windows-install/) |
| Windows 10 20H2 于 2022-05-11 结束支持；Windows 10 Home 与 Pro 于 2025-10-14 同日退役 | [Microsoft 生命周期 — Windows 10 Home and Pro](https://learn.microsoft.com/en-us/lifecycle/products/windows-10-home-and-pro) |
| 多盘机上「Erase disk and install Ubuntu」可与已有 OS 并存；三种磁盘设置选项（No encryption / Encrypt with a passphrase / hardware-backed） | [Ubuntu 桌面安装教程](https://documentation.ubuntu.com/desktop/en/latest/tutorial/install-ubuntu-desktop/) 与 [Advanced disk setup features](https://documentation.ubuntu.com/desktop/en/latest/reference/advanced-disk-setup-features/) |
