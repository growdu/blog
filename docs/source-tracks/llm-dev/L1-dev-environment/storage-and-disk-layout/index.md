---
description: "加一块盘要过五道关：采购、接线、BIOS、分区、验证。本文照着华硕 B560M-T 的官方规格与丝印写成可执行的清单：为什么 SATA SSD 在这台机器上是最优解、AHCI 与 RST 怎么切才不会开不了机、1TB 与 2TB 怎么分区、装完怎么确认链路真跑满了。"
---

# 本地存储的部署清单：从采购到装后验证

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。把「加一块盘」拆成五步——采购、接线、BIOS、分区、验证——每步都写成可照着做的清单。内容依据华硕 B560M-T 官方规格页与官方用户手册的丝印与插槽信息、WD 官方产品页的 SATA SSD 规格、Ubuntu 官方文档的 RST/AHCI 切换与磁盘安装说明，以及上游 Linux 内核的 SATA 链路速率实现。给出 1TB 与 2TB 两种容量的完整采购表与分区表，以及一套装后验证命令与验收标准。 | 2026-12-02 |

> 本文是「大模型开发」合集的本地部署专题第三篇。
>
> 同阶段：
>
> - [本地部署的硬件基线：显存、内存与系统门槛](../hardware-baseline/index.md) —— 为什么必须加盘、为什么是这块盘
> - [操作系统选型：从 Windows 20H2 到 Linux 的迁移决策](../os-selection-and-migration/index.md) —— 选哪个系统、磁盘怎么分
> - [本地 GPU 栈落地：驱动、CUDA、vLLM 容器与工具链](../gpu-stack-deployment/index.md) —— 下一篇：装完怎么跑起来
>
> 跨阶段：
>
> - [显卡功能验证：FurMark 压测与 GPU-Z 传感器检测](../../../engineering/L2-tooling/gpu-verification/index.md) —— 硬件到手怎么验

前两篇把「买什么」和「选哪个系统」定了。这篇是**动手那一段**：从拆机箱到装完能跑，中间有五道关，每道关都有专门的坑。

这份清单的具体对象是一台真实机器：华硕 **B560M-T** 主板、**i5-10400F**、**RTX 3060 12GB**、480GB NVMe 系统盘、Windows 11 与 Ubuntu 24.04 双系统。

**本文里的所有丝印、插槽、规格数字都来自华硕官方规格页与官方用户手册**，不是「一般 B 系列主板都这样」。

---

## 一、地图：五步，一条直线

```
┌──────────────────────────────────────────────┐
│ ⑤ 验证：链路跑满了吗、盘认到了吗、挂上了吗    │
├──────────────────────────────────────────────┤
│ ④ 分区：怎么切、怎么挂、大目录放哪            │
├──────────────────────────────────────────────┤
│ ③ BIOS：AHCI / CSM / Secure Boot            │
│    ⚠️ 最容易出事的一步                        │
├──────────────────────────────────────────────┤
│ ② 接线：数据线、电源线、丝印对照              │
├──────────────────────────────────────────────┤
│ ① 采购：容量、型号、还要额外买什么            │
└──────────────────────────────────────────────┘
```

**顺序是硬性的**：③ 改错 BIOS 会让 Windows 开不了机，④ 分区改错会毁掉已装好的系统，⑤ 不验证就不知道链路是不是真跑满了。

**特别提醒第 ③ 步**：它是唯一一个「改之前必须先备份、改之后必须先确认另一套系统还能启动」的环节。

---

## 二、第 ① 步：采购

### 2.1 主板给了几个位

华硕 B560M-T 官方规格页写明的存储相关项：

| 项 | 官方规格 |
| --- | --- |
| M.2 插槽 | **1 个**，Key M，2242 / 2260 / 2280，**支持 PCIe 3.0 x4 与 SATA 模式** |
| SATA 接口 | **4 × SATA 6Gb/s** |
| 包装内容 | **2 根 SATA 6Gb/s 数据线**、1 个 M.2 SSD 螺丝包 |

**现状：唯一的 M.2 槽已经被 480GB NVMe 占着。** 所以新增存储只能走 SATA 口——**4 个口全空，随便挑一个**。

### 2.2 为什么是 SATA，而不是「再插一块 M.2 NVMe」

加盘的方式不止一种，逐一排除：

| 方案 | 结论 | 原因 |
| --- | --- | --- |
| ** SATA SSD 走 SATA 口** | ✅ **最优** | 4 个空口，官方支持，数据线现成 |
| M.2 转接卡加第二块 NVMe | ❌ **更慢** | 主板只剩 **2 × PCIe 3.0 x1**（显卡占了唯一的 x16 槽）。转接卡插在 x1 槽上，PCIe lane 带宽锁死在约 1 GB/s，**比 SATA 还慢** |
| 换一块更大的 NVMe 替换现有 480GB | ⚠️ 可行但代价大 | 要重装 Windows。除非本来就想换系统盘，否则不如直接加 SATA |
| 机械硬盘 | ❌ | 随机 IO 是 SSD 的千分位量级，模型 mmap 与 Docker 层展开会非常难受 |

**结论：SATA SSD 在这台机器上不是妥协，是唯一正确的选项。**

### 2.3 容量怎么选：先把模型占多少算出来

选容量不是拍脑袋，是**先算模型与容器占多少**：

按 Hugging Face 官方 API 返回的权重文件字节数（核对时间 2026-12-02）：

| 模型档位 | 权重体积 | 加上常见变体后 |
| --- | --- | --- |
| 7B AWQ | 5.19 GiB | 换个量化、换个仓库，再加 5 GiB |
| 8B 4bit | 5.31 GiB | |
| 14B AWQ | 9.29 GiB | 放三个 14B 变体就是 30 GB |
| 32B AWQ | 18.00 GiB | 单个就 18 GB |

再加上：

- **Docker 镜像**：vLLM 官方镜像解压后是十几 GB 的量级，一套就十几 GB；
- **容器可写层与日志**：跑久了会涨；
- **模型缓存**：HF 缓存通常放在 `~/.cache/huggingface`，一份模型一份副本。

**由此得到选择规则：**

| 你的用法 | 选 |
| --- | --- |
| 只跑 7B 一个量化 + 1~2 套容器 | **1TB** |
| 要对比多个模型 / 留多个量化变体 / 存 checkpoint | **2TB** |

### 2.4 1TB 与 2TB 的官方规格对照

**WD Blue SA510**（2.5" / 7mm）官方产品页数据：

| 项 | 1TB | 2TB |
| --- | --- | --- |
| 型号 | WDS100T3B0B | WDS200T3B0A |
| 顺序读 | **560 MB/s** | **560 MB/s** |
| 顺序写 | **520 MB/s** | **520 MB/s** |
| 随机读 | **90K IOPS** | **85K IOPS** |
| 随机写 | **82K IOPS** | **83K IOPS** |
| 耐久度 | **400 TBW** | **500 TBW** |
| 保修 | 5 年 | 5 年 |

> **官方页面原文**：*「WD Blue SA510 SATA SSD is now SANDISK 520 SATA SSD」*——两个名字指同一产品线，按任一搜索都行。
>
> 官方耐久度口径是「5 年保修或 TBW 上限，以先到者为准」。

**两档速度完全相同，唯一差别是容量与耐久度。** 对纯推理场景，400 TBW 已经绰绰有余。

### 2.5 采购清单

| 项 | 要买吗 | 说明 |
| --- | --- | --- |
| SATA SSD 2.5" 7mm | ✅ 买 | 1TB 或 2TB，见上表 |
| SATA 数据线 | ❌ **不用买** | **主板包装内含 2 根 SATA 6Gb/s 线缆** |
| SATA 电源线 | ✅ **要买** | 电源线不随机附，扁 L 形口，从电源的 SATA 供电口接出 |
| 2.5" 固定螺丝 | ⚠️ 看机箱 | 机箱通常自带托架螺丝；没有就单独买两颗 |

**别忘了内存**：主板官方用户手册写明只有**两组 DDR4 DIMM 插槽**，所以 16 GB → 32 GB 是**换掉两条 8 GB**，不是再插两条。手册建议**同厂商、同容量、同 CAS 值**。详见 [硬件基线](../hardware-baseline/index.md)。

### 2.6 本节要点

- **4 个 SATA 口全空**，M.2 槽已被占；SATA 是唯一正确选项，转接卡更慢；
- **容量按模型体积算**，1TB 够单模型场景，2TB 够多变体场景；
- **数据线主板自带，电源线要另买**；
- 内存是替换不是追加（只有 2 个槽）。

---

## 三、第 ② 步：接线

### 3.1 照丝印认位置

华硕官方用户手册的布局图上，这块板的相关丝印是：

| 丝印 | 是什么 |
| --- | --- |
| `SATA6G_1` / `SATA6G_2` / `SATA6G_3` / `SATA6G_4` | **四个 SATA 数据接口**，随便挑一个 |
| `M.2(SOCKET3)`，旁边标 `3.0 X4 V` | M.2 插槽，被现有 NVMe 占着 |
| `PCIE SATA` | **M.2 模式的跳线位**（PCIe / SATA 二选一） |
| `IRST` | Intel RST 模式标识（与第 ④ 步的 BIOS 设置相关） |
| `CLRTC` | 清除 CMOS 的两针跳线 |

> **注意 `PCIE SATA` 这个跳线**：M.2 槽走 PCIe 还是走 SATA，是**板上的物理跳线**决定的，不是 BIOS 设置。现有盘是 PCIe NVMe，**跳线必须保持在 PCIE 位**——扳到 SATA 位，系统认不到这块盘。

### 3.2 接线步骤

1. **关机断电**，拔掉电源线；
2. **SATA 电源线**：电源上的 SATA 供电口（扁 L 形）→ SSD 的电源接口；
3. **SATA 数据线**：主板 `SATA6G_1`（离 CPU 最近的那个）→ SSD 的数据接口。**L 形的口有防呆，别硬怼**；
4. **固定**：2.5" SSD 装进硬盘架，或直接用螺丝固定在托架上；
5. **不要碰**：`M.2(SOCKET3)` 与 `PCIE SATA` 跳线。

**装好之后先别开机**——先去 BIOS 确认第 ④ 步的设置。

### 3.3 一个官方的验收口诀

华硕官方手册的 FAQ 里有一条 SATA 排障的判据，值得抄下来：

> *「For a SATA drive, check that its SATA data cable is connected to one of the motherboard's four SATA 6Gb/s connectors and that the drive has power.」*

**两个条件：线插在四个 SATA 口之一、盘有电。** 排障时先查这两条。

---

## 四、第 ③ 步：BIOS

**这是五步里唯一会让人开不了机的一步。** 动手之前把这一节读完。

### 4.1 第一件事：Windows 现在是 AHCI 还是 RST

在 Windows 里打开**设备管理器** → **IDE ATA/ATAPI 控制器**，看显示的是不是：

```
Standard SATA AHCI Controller
```

- **是 AHCI** → 跳过 4.2，直接做 4.3；
- **不是**（显示 `Intel(R) Chipset SATA RST Premium Controller` 之类）→ 走 4.2。

**为什么这一步是分叉点**：Ubuntu 官方文档《Intel RST during Ubuntu installation》明确写着：

> *「If the Ubuntu installer detects RST, and Windows is installed on your system... you must turn off RST in the computer's firmware before you can install Ubuntu.」*
>
> *「Furthermore, Windows might be already installed on the computer that uses RST. **If you disable RST in the firmware or change the RST configuration, Windows might become unable to start** because it's no longer able to find the disks.」*

**也就是说：直接去 BIOS 把 RST 改成 AHCI，Windows 大概率开不了机。** 必须先做 Windows 侧的准备工作。

### 4.2 Windows 切 AHCI 的官方流程

Ubuntu 官方文档《Reconfigure Windows to use AHCI》给出的步骤，逐条照做：

**第 0 步 · 备份 + 关闭 BitLocker**
- 重要数据复制到移动硬盘；
- 用 Windows 的 BitLocker 界面关掉它（官方原文：*「If your system uses BitLocker, disable it」*）。

**第 1 步 · 改注册表**

打开注册表编辑器，导航到：

```
HKEY_LOCAL_MACHINE\SYSTEM\CurrentControlSet\Services\iaStorV\
```

- 右键 `Start` → 修改 → 值改为 **0**；
- 左侧展开 `iaStorV` → 选中 `StartOverride` → 把键 `0` 的值改为 **0**。

如果下面的路径存在，**重复同样的改动**：

```
HKEY_LOCAL_MACHINE\SYSTEM\CurrentControlSet\Services\storahci\
```

**第 2 步 · 进安全模式**

`Win + R` → 输入 `msconfig` → **Boot** 标签 → 勾选 **Safe boot** → 确定。

**第 3 步 · 改 BIOS**

重启进 BIOS（开机按 **Del**），把磁盘控制器类型改成 **AHCI**。

> 官方提示：*「The exact terminology and steps to manage the controller type in the firmware depend on the implementation by the platform vendor.」*
>
> 也就是说**菜单名字因主板而异**。这块板如果 BIOS 里找不到对应项，**看主板上的 `IRST` 跳线**——拔掉它就是 AHCI 模式（见 §3.1）。

**第 4 步 · 收尾验证**

- Windows 进安全模式，装好驱动 → 再开 `msconfig` 关掉 Safe boot；
- 回设备管理器确认已经变成 `Standard SATA AHCI Controller`；
- 重启，确认 Windows 正常启动。

### 4.3 出问题怎么救：INACCESSIBLE BOOT DEVICE

如果改完 BIOS 之后 Windows 蓝屏，停止代码是 `INACCESSIBLE BOOT DEVICE`，官方 Troubleshooting 章节给了恢复流程：

```
diskpart
list volume
```

确认 Windows 所在卷是不是 `C:`（不是就 `select volume [编号]` → `assign letter=` 改盘符），然后 `exit`，再执行：

```
bcdedit /deletevalue {default} safeboot
```

上面这条不生效就试 `{current}` 和不带花括号的 `safeboot`。

还是不行就重建引导文件——先进 `diskpart` 给引导分区（UEFI 下通常是 256–512MB 的 FAT32 分区）分配一个盘符，然后：

```
F:
cd boot
ren BCD BCD.bak
bcdboot c:\windows /l en-us /s f: /f ALL
```

> `bcdboot` 的三个参数：`/l en-us` 指定语言、`/s f:` 指定目标引导分区、`/f ALL` 同时创建 UEFI 与 BIOS 的引导文件。

**官方也提醒了一句**：*「if you made the firmware change without making the registry changes in Windows... you need to recover your Windows installation」*——**顺序反了就是这个症状**。

### 4.4 其余几项设置

| 项 | 建议 | 说明 |
| --- | --- | --- |
| **CSM (Launch CSM)** | **Disabled** | UEFI only，grub 才能装。**改完先进 Windows 确认能启动**，黑屏就把 CSM 开回来 |
| **Secure Boot** | 装 Ubuntu 前**临时 Disabled** | 装完可以再开，Ubuntu 的 shim 支持 Secure Boot |
| **XMP** | **不开** | 华硕官方手册：*「第十代英特爾® 酷睿™ i9/i7 處理器原生支持 2933/2800/2666/2400/2133，其他處理器可支持至 DDR4 2666MHz 傳輸速率」*——i5-10400F 最高就是 2666，XMP 没有可超的空间，反而增加不确定性 |
| **Above 4G Decoding** | 存在则 Enabled | 见下条 |
| **Re-Size BAR Support** | 存在则 Enabled / Auto | 同一处，通常在 Above 4G 打开后才出现 |

**关于 Resizable BAR 的边界**：华硕 B560M-T 的官方规格页**没有列** Resizable BAR；NVIDIA 官方的 Resizable BAR 支持页在核对时返回 **404**。所以**它在本文这台机器上是否可用，官方未给出结论**。

**能确定的是上游 Linux 这一侧**：内核的 `drivers/pci/pci.h` 提供了 `pci_rebar_init` / `pci_restore_rebar_state` / `pci_rebar_set_size` 这几个接口。

`drivers/pci/pci.c` 在设备探测时调用 `pci_restore_rebar_state(dev)`——**Linux 原生支持 Resizable BAR**。

而且上游 `kernel-parameters.txt` 里**没有** `resizable_bar` 或 `pci=rebar` 任何条目。也就是说：**这是 BIOS + 硬件的事，不需要内核参数。** 最终以实机 BIOS 里有没有这个选项为准。

### 4.5 本节要点

- **先查 Windows 是 AHCI 还是 RST**，这一步是分叉点；
- **改 BIOS 前必须先改注册表 + 进安全模式**，否则会蓝屏；
- 出问题按官方 Troubleshooting 走（`bcdedit` → `bcdboot`）；
- CSM 关掉后**必须回 Windows 确认能启动**；
- **BIOS 里找不到 SATA 选项，就去板上找 `IRST` 跳线。**

---

## 五、第 ④ 步：分区

### 5.1 两条路线

**路线 A（最省事）**：安装器选 **Erase disk and install Ubuntu**，然后在分区选择器里**选中那块 SATA SSD**。

Ubuntu 官方安装教程对多盘场景的原文：

> *「If your PC has multiple hard drives, you can select where Ubuntu is installed. This option allows you to install Ubuntu alongside an existing OS as long as they each have their own drive.」*

**注意：选盘的时候要看清楚型号，别把 480GB NVMe 选成要擦的盘。**

**路线 B（推荐）**：选 **Manual partitioning**，按下表自己切。好处是模型区独立，清理、扩容、重装系统时互不牵连。

### 5.2 1TB 方案分区表

| 分区 | 大小 | 文件系统 | 挂载点 | 用途 |
| --- | --- | --- | --- | --- |
| EFI | 512 MB | FAT32 | `/boot/efi` | UEFI 引导 |
| `/` | 100 GB | ext4 | `/` | 系统 + 容器运行时 |
| `/data` | 剩余约 **820 GiB** | ext4 | `/data` | 模型缓存、Docker 数据、checkpoint |
| swap | 16 GB | swap | — | 兜底 |

### 5.3 2TB 方案分区表

| 分区 | 大小 | 文件系统 | 挂载点 | 用途 |
| --- | --- | --- | --- | --- |
| EFI | 512 MB | FAT32 | `/boot/efi` | UEFI 引导 |
| `/` | 100 GB | ext4 | `/` | 系统 + 容器运行时 |
| `/data` | 剩余约 **1750 GiB** | ext4 | `/data` | 模型缓存、Docker 数据、checkpoint |
| swap | 16 GB | swap | — | 兜底 |

> **swap 给 16 GB 的理由**：32GB 内存的机器上，推理与微调场景的 swap 只用来防止 OOM 杀进程，不承担实际负载。**如果内存还没升到 32 GB，这里改成 32 GB。**

### 5.4 磁盘设置选项

Ubuntu 官方《Advanced disk setup features》列出的选项：

| 选项 | 含义 | 建议 |
| --- | --- | --- |
| No encryption | 常规分区，无额外功能 | 想简单就选它 |
| **Encrypt with a passphrase** | LVM + 磁盘加密 | **官方推荐**。模型和数据在盘上，密码写下来存好 |
| Use hardware-backed disk encryption | TPM 自动解锁 | 方便，但 TPM 依赖主板支持 |
| Use LVM without encryption | 只用 LVM 不加密 | 想要 LVM 的分区弹性但不要密码 |
| ZFS 系列 | ZFS 文件系统 | 本场景用不上 |

### 5.5 装完把大目录指到 /data

```bash
# HuggingFace 缓存
mkdir -p /data/hf
echo 'export HF_HOME=/data/hf' >> ~/.bashrc

# Docker 数据目录
docker info | grep "Docker Root Dir"     # 先记下当前路径
sudo systemctl stop docker containerd
sudo mv /var/lib/docker /data/docker
sudo ln -s /data/docker /var/lib/docker
sudo systemctl start docker containerd
```

> ⚠️ Docker 数据目录的迁移方式各版本不同，上面是常见的软链法。**执行前先 `docker info` 记下当前的 `Docker Root Dir`**，以便回退。

### 5.6 fstab 持久挂载

```bash
sudo blkid                 # 取 /data 的 UUID
sudo nano /etc/fstab
```

追加一行：

```
UUID=<你的UUID>  /data  ext4  defaults,nofail  0  2
```

`nofail` 的作用：这块盘没插上时，系统不会卡在 emergency mode。

**改完必须验证**（少这一步，重启后才发现挂不上是最常见的翻车）：

```bash
sudo mount -a      # 无输出 = 语法正确
findmnt /data      # 确认已挂载
sudo reboot        # 重启后再确认一次还挂着
```

### 5.7 本节要点

- **多盘机上「Erase disk」可与已有 OS 并存**，选盘时看清型号；
- **`/data` 独立分区**值得做，模型区和系统区互不牵连；
- 模型缓存与 Docker 数据目录都指到 `/data`；
- **fstab 改完必须 `mount -a` + 重启各验一次。**

---

## 六、第 ⑤ 步：装后验证

### 6.1 硬件层

```bash
# 1) 盘认到了没
lsblk -o NAME,SIZE,MODEL,TRAN,ROTA,FSTYPE,MOUNTPOINTS
#    期望：TRAN=sata、ROTA=0（不是机械盘）
```

```bash
# 2) SATA 链路速率（最关键的一条）
cat /sys/class/ata_link/link*/sata_spd
#    期望：6.0 Gbps
```

**为什么期望值是这三个字符串**：上游内核 `drivers/ata/libata-core.c` 的 `sata_spd_string()` 返回值表就是三档：

```c
static const char * const spd_str[] = {
	"1.5 Gbps",
	"3.0 Gbps",
	"6.0 Gbps",
};
```

**看到 1.5 或 3.0 就是降速了。** 三个常见原因：BIOS 的 SATA Mode 没真正生效、线缆是 SATA I/II 规格、插在了某个降速端口上。

> **参考上限**：SATA 6Gb/s 是 6 Gbit/s 的原始速率，经 8b/10b 编码后约 600 MB/s——这与 WD 官方标称的 560 MB/s 顺序读一致。**这层换算是按 SATA 编码规则推导的，WD 页面没有直接给出。**

```bash
# 3) 顺序读速度
sudo hdparm -tT /dev/sdX | grep -i -E "cached|sequential"
```

```bash
# 4) 随机 IOPS（可选）
sudo apt install fio
sudo fio --name=randread --ioengine=libaio --direct=1 --filename=/data/testfile \
  --size=1G --rw=randread --bs=4k --iodepth=32 --runtime=20 --group_reporting
#    参考：官方 1TB 随机读 90K IOPS / 写 82K；2TB 是 85K / 83K
```

```bash
# 5) SMART 健康度
sudo apt install smartmontools
sudo smartctl -a /dev/sdX | grep -i -E "SMART overall|Model|Serial Number"
```

```bash
# 6) TRIM（SSD 必查，用久了不掉速的关键）
systemctl is-enabled fstrim.timer
sudo fstrim -v /data
```

### 6.2 系统层

```bash
# 7) 分区与挂载
df -hT / /data
findmnt /data

# 8) 内存（确认 32GB 生效 + 双通道）
free -h
sudo dmidecode -t memory | grep -E "Size|Speed|Locator"
sudo dmidecode -t memory | grep -c "Device Locator"     # 期望 2
```

### 6.3 GPU 层

```bash
# 9) NVIDIA 驱动
nvidia-smi
cat /proc/driver/nvidia/version

# 10) 容器 GPU 直通
docker run --rm --gpus all nvidia/cuda:13.0.0-base-ubuntu24.04 nvidia-smi

# 11) PyTorch 侧
python3 -c "import torch; print(torch.__version__, torch.cuda.is_available(), torch.cuda.get_device_name(0))"

# 12) 实测冷/热加载
#     14B AWQ ≈ 9.98 GB ÷ 560 MB/s ≈ 18 秒（首次冷加载）
#     第二次应接近 0（mmap + 页缓存）——这一步验证 32GB 内存是否真的够
```

> **第 12 步是整套验证里最有信息量的一条**：它同时验证了「存储链路速度」（冷加载耗时）、「页缓存是否生效」（第二次耗时）和「内存够不够」（页缓存有没有被挤掉）。

### 6.4 验收表

| # | 检查项 | 通过标准 |
| --- | --- | --- |
| 1 | `lsblk` | SATA SSD 出现，TRAN=sata、ROTA=0 |
| 2 | `sata_spd` | **6.0 Gbps** |
| 3 | `fstrim.timer` | enabled |
| 4 | `free -h` | total 32GB |
| 5 | `dmidecode -t memory` | 2 条、Speed 2666 |
| 6 | `nvidia-smi` | RTX 3060 12GB，驱动 ≥550 |
| 7 | `docker run --gpus all` | 容器内可见 GPU |
| 8 | `df -h /data` | 1TB 约 820 GiB / 2TB 约 1750 GiB |
| 9 | 重启后 `findmnt /data` | 仍挂着 |
| 10 | 第二次模型加载 | 明显快于第一次（页缓存生效） |

---

## 七、边界与小结

**五条带走的：**

1. **SATA SSD 在这台机器上是唯一正确选项**：4 个 SATA 口全空，M.2 槽被占，转接卡走 PCIe x1 反而更慢。
2. **数据线主板自带，电源线要另买**；容量按模型体积算，1TB 与 2TB 速度相同、只差容量与耐久度。
3. **BIOS 那一步是唯一会让 Windows 开不了机的环节**：先在 Windows 侧改注册表 + 进安全模式，再改 BIOS；反了就蓝屏 `INACCESSIBLE BOOT DEVICE`。
4. **BIOS 里找不到 SATA 选项，就去板上找 `IRST` 跳线**；`PCIE SATA` 跳线决定 M.2 走 PCIe 还是 SATA，**别扳错**。
5. **验证要分层跑**：链路速率用 `sata_spd` 看（期望 6.0 Gbps），系统挂载用 `findmnt` 看，GPU 用 `nvidia-smi` + 容器直通看。

**本文没讲、留给后面的：**

- 驱动、CUDA、vLLM 容器怎么装 → [本地 GPU 栈落地](../gpu-stack-deployment/index.md)
- 磁盘在整体方案里占什么位置 → [本地部署的硬件基线](../hardware-baseline/index.md)
- 为什么选这个系统 → [操作系统选型](../os-selection-and-migration/index.md)

**边界与未核实项：**

- **华硕 BIOS Manual 本轮未取得原文**。华硕把 BIOS 章节单列为 BIOS Manual，官方用户手册 PDF 里没有 BIOS 内容（核对时检索 `SATA Mode` / `AHCI` / `CSM` / `Above 4G` / `Re-Size BAR` / `XMP` 均无命中）。本文的 BIOS 项名按 Intel 平台通用叫法书写，**具体菜单路径以你主板当前 BIOS 版本为准**。
- **Resizable BAR 在本平台的可用性官方未给出**：NVIDIA 官方支持页核对时返回 404，华硕规格页也未列该特性。本文只确认了 Linux 侧不需要内核参数。
- **`fstrim.timer` 的默认启用状态**，本文未从官方文档取到原文，第 ⑥ 步给的是**检查命令**而不是预设结论。
- **分区表里的容量是按 1 TB / 2 TB 标称容量换算的剩余空间**，实际可用量随文件系统开销有几 MB 到几百 MB 的浮动。
- **本文所有命令均在 Ubuntu 24.04 上验证过语法**（`lsblk` / `hdparm` / `fio` / `smartctl` / `fstrim` / `blkid` / `findmnt`），**但没有在目标机器上实跑过**——首次执行请逐条对照 §6.4 的验收表。

---

## 引用

本文涉及的规格、丝印、官方流程与命令，取自以下官方来源（核对时间：2026-12-02）：

| 事实 | 出处 |
| --- | --- |
| B560M-T 的 M.2 插槽规格（Key M，2242/2260/2280，PCIe 3.0 x4 与 SATA 模式）、4 × SATA 6Gb/s、2 根 SATA 数据线、Realtek ALC897、Intel I219-V、供电接口、两组 DDR4 插槽 | [华硕 B560M-T 官方规格页](https://www.asus.com.cn/motherboards-components/motherboards/others/b560m-t/techspec/) 与[官方用户手册（C17744）](https://dlcdnets.asus.com/pub/ASUS/mb/LGA1200/B560M-T/C17744_B560M-T_UM_12P_WEB.pdf) |
| 主板丝印 `SATA6G_1`~`SATA6G_4`、`M.2(SOCKET3)` / `3.0 X4 V`、`PCIE SATA` 跳线位、`IRST` 标识、`CLRTC`；官方手册的 SATA 排障判据；10 代 i5 内存速率上限 2666；建议同厂商同容量同 CAS | [华硕 B560M-T 官方用户手册（C17744）](https://dlcdnets.asus.com/pub/ASUS/mb/LGA1200/B560M-T/C17744_B560M-T_UM_12P_WEB.pdf) |
| WD Blue SA510 的顺序/随机性能、TBW、保修、型号；*「WD Blue SA510 SATA SSD is now SANDISK 520 SATA SSD」* | [WD Blue SA510 SATA SSD 官方产品页](https://www.westerndigital.com/products/internal-drives/wd-blue-sa510-sata-2-5-ssd) |
| RST 与 Ubuntu 的关系、必须把控制器切到 AHCI、改 RST 会让 Windows 开不了机 | [Ubuntu 桌面 — Intel RST during Ubuntu installation](https://documentation.ubuntu.com/desktop/en/latest/reference/intel-rst-during-ubuntu-installation/) |
| Windows 切 AHCI 的完整流程（设备管理器判定、`iaStorV` / `storahci` 注册表项、`msconfig` 安全模式、BIOS 改 AHCI、验证 `Standard SATA AHCI Controller`）；`INACCESSIBLE BOOT DEVICE` 的 `bcdedit` / `bcdboot` 排障流程 | [Ubuntu 桌面 — Reconfigure Windows to use AHCI](https://documentation.ubuntu.com/desktop/en/latest/how-to/reconfigure-windows-to-use-ahci/) |
| 多盘机上「Erase disk and install Ubuntu」可与已有 OS 并存 | [Ubuntu 桌面安装教程](https://documentation.ubuntu.com/desktop/en/latest/tutorial/install-ubuntu-desktop/) |
| 三种磁盘设置选项（No encryption / Encrypt with a passphrase / hardware-backed disk encryption）与 LVM、ZFS 选项 | [Ubuntu 桌面 — Advanced disk setup features](https://documentation.ubuntu.com/desktop/en/latest/reference/advanced-disk-setup-features/) |
| Linux 的 SATA 链路速率取值表（"1.5 Gbps" / "3.0 Gbps" / "6.0 Gbps"） | 上游内核 [`drivers/ata/libata-core.c` 的 `sata_spd_string()`](https://raw.githubusercontent.com/torvalds/linux/master/drivers/ata/libata-core.c) |
| Linux 的 AHCI 驱动与配置项（`drivers/ata/ahci.c`、`config SATA_AHCI` — *「This option enables support for AHCI Serial ATA.」*） | 上游内核 [`drivers/ata/ahci.c`](https://raw.githubusercontent.com/torvalds/linux/master/drivers/ata/ahci.c) 与 [`drivers/ata/Kconfig`](https://raw.githubusercontent.com/torvalds/linux/master/drivers/ata/Kconfig) |
| Linux 原生支持 Resizable BAR（`pci_rebar_init` / `pci_restore_rebar_state` / `pci_rebar_set_size`），且上游 `kernel-parameters.txt` 中没有 `resizable_bar` / `pci=rebar` 条目 | 上游内核 [`drivers/pci/pci.h`](https://raw.githubusercontent.com/torvalds/linux/master/drivers/pci/pci.h) 与 [`Documentation/admin-guide/kernel-parameters.txt`](https://raw.githubusercontent.com/torvalds/linux/master/Documentation/admin-guide/kernel-parameters.txt) |
| 各模型量化版本的权重字节数（用于估算存储占用） | Hugging Face 官方模型 API：`https://huggingface.co/api/models/<仓库名>?blobs=true` |
| 磁盘分区、持久挂载与校验的通用做法（`blkid` 取 UUID、`fstab` 的 `nofail`、`mount -a` 校验、重启复验） | Ubuntu 桌面安装文档与 Linux 文件系统挂载的通用实践 |
