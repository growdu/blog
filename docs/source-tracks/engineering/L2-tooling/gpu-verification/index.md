---
description: "买到一张二手卡或者新机器到手，怎么确认显卡是好的？这一篇讲两个工具怎么配合：GPU-Z 先把硬件信息、驱动和传感器读数摊开，FurMark 再上满载压温度功耗。"
---
# 显卡功能验证：FurMark 压测与 GPU-Z 传感器检测

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 起步文。讲验证一张显卡功能是否正常的两步流程：先用 GPU-Z 读硬件信息、驱动版本、PCIe 链路和传感器，再用 FurMark 上满载看温度、功耗和频率怎么变。文中所有版本号、命令行参数、默认值、校验和与界面字段名取自两个工具的官方页面、官方更新日志和官方界面截图（核对时间 2026-12-02）；官方没给温度/功耗阈值，本文不编阈值，只给「读什么、怎么看、异常往哪查」。 | 2026-12-02 |

> 本文属于「工程与语言」合集的「工程化：编译、测试、调试」系列。
> 同系列其他文章见 [工程与语言合集](/learning/engineering/) 的「工程化：编译、测试、调试」一段。

买了一张二手卡，或者新机器到了，你首先想确认的是：**这卡是不是真的坏的，还是只是没装对驱动。**

这一篇给一条能照着做的路径。两个工具，各干一件事：

| 工具 | 开发者 | 干什么 |
| --- | --- | --- |
| **GPU-Z** | TechPowerUp | **静态体检**：这块卡是什么、驱动对不对、传感器能不能读 |
| **FurMark** | Geeks3D（作者 G.Loup） | **动态拷机**：满载跑起来，看温度功耗频率怎么变 |

**顺序不能反。** 先静态后动态——静态没查清楚就上满载，出问题时分不清是硬件坏还是配置不对。

读完你应该能：

1. 用 GPU-Z 判断驱动装对了没有、PCIe 链路跑满没有；
2. 读懂传感器面板上的每一行数字；
3. 用 FurMark 跑一次可复现的压力测试，并把过程记录成 CSV；
4. 知道哪些异常该往硬件查、哪些该往驱动查。

---

## 一、先说两个工具的来历

这件事有个坑：**很多教程还在教老版本的用法。**

### 1.1 FurMark 现在归 Geeks3D

老资料里 FurMark 的官网是 `oobn.com`。**那个域名现在已经是待售域名了**，
官方主页迁到了 `geeks3d.com/furmark/`。

现行版本的官方定位（下载页原文）：

> FurMark 2（the venerable FurMark 1 的后继者）是一个轻量而**非常强烈**的
> 显卡 / GPU 压力测试工具。它同时也是一个好用的 OpenGL 和 Vulkan 图形基准测试。
> FurMark 支持 Windows 和 Linux（x86-64 与 arm64）平台。

作者自己的说明也很有意思：

> 这一版距离上一版隔了一年，我想这是近二十年来第一次。

### 1.2 GPU-Z 归 TechPowerUp

GPU-Z 官方主页第一句：

> GPU-Z 是一个轻量级系统工具，用于提供你的显卡和图形处理器的关键信息。

### 1.3 两个工具其实是同一条技术脉络

这一点很多人不知道：**FurMark 内置的就是 GPU-Z。**

FurMark 2.11 的官方更新日志里明写着：

> updated with GPU Shark 2.11
> updated with **GPU-Z 2.71**
> updated with GeeXLab 0.67.2 libs.

FurMark 的命令行里有 `--gpuz-print`（在终端打印 GPU-Z 传感器）和
`--gpuz-log-data`（把 GPU-Z 数据记成 CSV）——**它调的就是 GPU-Z。**

> 这解释了一个常见困惑：「FurMark 界面上那个传感器面板是哪来的？」
> 答案：它就是 GPU-Z 的传感器面板，嵌在 FurMark 里。

---

## 二、第一步：GPU-Z 静态体检

### 2.1 下载与校验

官方下载地址是 `https://www.techpowerup.com/gpuz/`，下载页在
`https://www.techpowerup.com/download/techpowerup-gpu-z/`。

**GPU-Z 是免安装的**（官方原文："No installation required, optional installer is available"），
下载 zip 解压直接跑 exe。

当前版本（核对时间 2026-12-02）：

| 版本 | 发布日期 | 标准版大小 |
| --- | --- | --- |
| **v2.72.0** | **2026-11-19** | 12.4 MB |
| v2.71.0 | 2026-09-23 | 11.9 MB |
| v2.70.0 | 2026-06-16 | 11.1 MB |
| v2.69.0 | 2026-02-13 | 11.0 MB |
| v2.68.0 | 2025-08-13 | 10.9 MB |

**官方下载页每个版本都给了 MD5 / SHA1 / SHA256。** 这一步别跳过——
市面上的假 GPU-Z 站点是真实存在的问题（后面 §6.1 细说）。

### 2.2 它会向哪里发网络请求

这一点官方在主页上专门开了一节说明，叫 "Information for IT Administrators & Security"，
对做资产审计或者安全合规的人很有用：

> GPU-Z 软件只会向 **www.gpu-z.com** 发起网络请求，且**只通过 443 端口（HTTPS）**。
> www.gpu-z.com 使用自己的 IP 地址，不被任何其他主机使用，我们不使用 SNI。
> **不会向 `*.techpowerup.com` 发送任何请求。**

具体端点：

| 端点 | 什么时候用 |
| --- | --- |
| `https://www.gpu-z.com/gpuz/version_v2` | 启动时检查更新（**可在设置里关掉**） |
| `https://www.gpu-z.com/vgabios/upload_v2/*` | 上传 VBIOS（用户主动触发） |
| `https://www.gpu-z.com/gpu-specs/lookup` | 点 Lookup 按钮时，在浏览器打开跳转到 GPU Specs Database |
| `https://www.gpu-z.com/gpuz/d3dx43.exe` | 3D 渲染测试需要的微软 DirectX 9 辅助程序，缺失时提示自动下载 |

> **「只走 443 且只访问 gpu-z.com」这条是可以拿来做网络审计的。**
> 如果你的合规要求是「这个工具不出网」，那就得在设置里关掉更新检查；
> 如果要求是「它只访问固定域名」，那这条官方声明本身就是证据。
>
> `www.gpu-z.com` 本身只是个 API 域——访问它会看到
> 「Backend API-Only Domain / This domain only hosts API services used by the GPU-Z application」，
> 官网永远是 `techpowerup.com/gpuz/`。
>
> 关于 `d3dx43.exe`：**这个名字不出现在官方网页与 changelog 里**，
> 是抓包与社区观察的结果。它的用途本身是清楚的（微软的 DirectX 9 运行时辅助程序），
> 但**「渲染测试会自动下载它」这个行为属于观察，不是官方声明**。

### 2.3 读 Graphics Card 标签页

官方界面截图（`https://www.techpowerup.com/gpuz/` 的 Screenshots 区）里，
Graphics Card 标签页是这个结构：

| 区域 | 字段 |
| --- | --- |
| **识别** | Name、GPU（核心代号）、Revision、Technology（制程）、Die Size（核心面积）、Release Date、Transistors（晶体管数） |
| **BIOS** | BIOS Version、UEFI 标志 |
| **厂商** | Subvendor、Device ID |
| **规格** | ROPs / TMUs、Bus Interface、Shaders、DirectX Support、Pixel Fillrate、Texture Fillrate |
| **显存** | Memory Type（GDDR6 等）、Memory Size、Bus Width、Bandwidth |
| **驱动** | Driver Version、Driver Date、Digital Signature |
| **频率** | GPU Clock、Memory（频率）、Boost、Default Clock |
| **特性** | NVIDIA SLI、Resizable BAR |
| **计算** | OpenCL、CUDA、DirectCompute、DirectML、Vulkan、Ray Tracing、PhysX、OpenGL 4.6 |

**这张表就是「显卡是不是真的」的第一道检查。** 四个点值得逐个看：

1. **Name 与 GPU 代号对不对得上。** 官方 Lookup 按钮可以拿这个组合去查
   TechPowerUp 的 GPU Database。
2. **Memory Type / Size / Bus Width / Bandwidth。** 四个数要自洽——
   带宽应该约等于「显存频率 × 总线宽度 ÷ 8」。对不上说明读数有问题。
3. **Subvendor 与 Device ID。** 二手卡验真主要看这两个——**OEM 卡被改成零售卡的型号名是常见操作**，
   但 Subvendor ID 和 Device ID 改不了（改的是 VBIOS 里的显示名）。
4. **Driver Version 与 Digital Signature。** 驱动没装对时，这一栏最能看出来。

> 关于驱动判定，官方 changelog 提供了几个专门的字段：
> v2.16.0 起，Windows 10 上检测到 UWD/DCH 驱动时，驱动版本里会显示 `"DCH"`；
> Advanced 标签页也新增了 DCH 驱动状态条目。
> v2.30.0 起，**显卡设备的驱动注册表路径会显示在 Advanced → General** 里，
> 并且 **Windows 基础显示驱动（Basic Display Driver）不再显示 WHQL/Beta 状态**——
> 看到这两个特征，基本可以确定系统用的是微软的基础驱动而不是厂商驱动。
>
> **注意官方从没把这些字段称作「验证驱动的方法」**，GPU-Z 也不安装驱动、不更新驱动。
> 「把这些字段和厂商规格逐项对齐」是使用者自己该做的判定。

### 2.4 用内置的 3D 渲染测试验 PCIe 链路

GPU-Z 官方主页 Main Features 里有一条：

> Includes a **GPU load test to verify PCI-Express lane configuration**

这条是 GPU-Z 做「链路验证」的功能依据。原理不复杂：

> PCIe 链路如果协商到了正确的 lane 数和速率，**带宽是一样的**；
> 如果只跑到了 x1 或 x4，带宽会掉一个数量级，渲染测试的帧率会明显偏低。

**怎么判读**：在 Graphics Card 页看 Bus Interface 那行，官方格式是
`PCIe x16 4.0 @ x16 4.0` 这种样子——**`@` 前面是物理能力，`@` 后面是当前协商值。**
两个数不相等，说明链路降速了。

（官方验证页上的实际样例形如 `PCIe x16 3.0 @ x16 1.1`、`PCI-E 3.0 x16 @ x8 1.1`。
「前能力后协商」这个读法是解读，格式本身是官方的。）

> 常见降速原因按排查顺序：主板插槽只有 x8（物理限制）→ CPU 通道分配不足（插在错误的 PCIe 槽上）
> → BIOS 设置里关闭了 Above 4G Decoding / Re-Size BAR → 显卡本身的问题。
>
> 另外**显卡供电没插好**（8-pin / 12VHPWR 接触不良）也会导致性能异常，
> 这时候功耗读数会明显偏低甚至掉到个位数瓦。

### 2.5 读 Sensors 标签页

官方界面截图里的 Sensors 标签页，字段是这些（按官方截图从上到下）：

| 字段 | 官方截图中的样例值 |
| --- | --- |
| GPU Clock | 210.0 MHz |
| Memory Clock | 101.3 MHz |
| GPU Temperature | 40.9 °C |
| **Hot Spot** | 51.0 °C |
| Fan 1 Speed (%) | 0 % |
| Fan 1 Speed (RPM) | 0 RPM |
| Fan 2 Speed (%) | 0 % |
| Fan 2 Speed (RPM) | 0 RPM |
| Memory Used | 257 MB |
| GPU Load | 0 % |
| Memory Controller Load | 21 % |
| Video Engine Load | 0 % |
| Bus Interface Load | 0 % |
| Board Power Draw | 7.7 W |
| GPU Chip Power Draw | 3.1 W |

**三个结构性的细节：**

1. **每一行右侧都有红色柱状图**——那是该传感器的**历史曲线**，
   不是噪声。它是判断「读数是否在变化」的关键：固定不动说明这个传感器没在工作。
2. **左下角有 `Log to file` 复选框**——日志功能就在这儿。
3. **百分比和 RPM 是两个独立字段**。风扇百分比和转速分开给是有意义的：
   有些卡只暴露其中一个。

**三个容易说错的字段名：**

| 别这么叫 | 官方叫法 | 为什么 |
| --- | --- | --- |
| GPU 热区温度 / Thermal Junction | **`Hot Spot`** | v2.72.0 起官方把 AMD 和 NVIDIA 两侧统一命名为 `Hot Spot` |
| 「总功耗 / Power TDP」 | **`Board Power Draw`**（整卡）与 **`GPU Chip Power Draw`**（仅封装） | v2.30.0 官方把 AMD 的 "GPU only Power Draw" 改名为 "GPU Chip Power Draw"，**以澄清它只测 GPU 封装、不测整卡** |
| 核心电压 VDDC | **`GPU Voltage`** | v2.30.0 官方把 NVIDIA 的 "VDDC" 改名为 "GPU Voltage" |

> **官方没有「显存温度」和「VRM 温度」这两个标准字段。**
> 显存温度只有个别卡通过驱动暴露，VRM 温度只在作者本人在某个个案里提到过。
> **更没有 FRC / 帧率这个传感器**——FRC 是 AMD 的超频特性，跟 GPU-Z 无关。
>
> 另有一类新字段：v2.72.0 起，**未知的 NVIDIA 供电轨会以 `Rail xxx Power Draw` 的形式出现在传感器里**
> （默认不启用）。

### 2.6 温度的两个读数别搞混

`GPU Temperature` 和 `Hot Spot` 是**两个不同的东西**：

| 读数 | 测的是 |
| --- | --- |
| GPU Temperature | 核心本身的温度（GPU 封装温度） |
| **Hot Spot** | 芯片上**最热的那个点**的温度 |

**Hot Spot 通常比 GPU Temperature 高。** 差值大（官方截图里是 51.0 vs 40.9，差 10 度）
说明芯片内部导热不均——这在面积大的芯片上是正常的。

> 一个反直觉但重要的点：**GPU 核心温度不高，不代表没问题。**
> 功耗、供电、热点温度这几项，任何一项到顶都可能导致降频或不稳定，
> 而核心温度可能看着很健康。

### 2.7 读数显示 N/A 意味着什么

**这是最容易被误读的一项。**

某个传感器读不出来，**绝大多数情况不是传感器坏了，而是这张卡或这个驱动
根本没把它暴露给第三方工具。**

官方对这件事的明文其实很少，但有一条很关键——
**v2.72.0 起，传感器面板的 min / max / avg 统计「不再把无效读数算进去」**。
换句话说，**无效读数是官方承认存在的常态**，不是你的卡坏了。

典型的「本来就不该有」：

| 读数缺失 | 通常原因 |
| --- | --- |
| Hot Spot | 较老的卡没有这个传感器；或驱动不暴露 |
| Memory Used / Video Engine Load | 消费级卡通常不提供；专业卡才有 |
| Fan Speed | 被动散热（无风扇）卡；或笔记本被 OEM 限制 |
| Board Power Draw / GPU Chip Power Draw | 部分卡的固件不提供独立功耗域 |
| Bus Interface Load | 需要特定驱动版本 |

**判断方法很简单：拿厂商自家工具对比。**
NVIDIA 卡用 `nvidia-smi`、AMD 卡用 Adrenalin 的性能浮窗，
同一个时刻看同一个读数。**厂商工具能读到而 GPU-Z 读不到，就是 GPU-Z 侧的问题；**
两边都读不到，那大概率是这张卡本来就不提供。

> **这一条比「温度多少度算正常」重要得多。**
> 因为阈值因型号而异（官方没有给通用温度阈值），
> 而「这个传感器存不存在」是能当场验证的事实。

> 还有一个官方案例值得知道：作者本人在回复一位 EVGA iCX 用户时说，
> 他之前用的是 ASUS Strix XOC 的 BIOS，换回自己那张卡默认的 FTW3 BIOS 后，
> **「GPU-Z 2.16 又能显示 memory / VRM temp 了」**——
> 也就是说，**传感器读不出来可能与 VBIOS 有关**，而不是硬件坏了。

### 2.8 阈值去哪找：Validation 标签页

上一节说「阈值因型号而异」，那具体去哪找？**GPU-Z 自己就带这个信息。**

官方界面截图里的 Validation 标签页有两个关键区块：

| 区块 | 字段 |
| --- | --- |
| **Power Limit** | Current / Minimum / Default / Maximum / Adjustment Range |
| **Temperature Limit** | Current / Minimum / Default / Maximum |

官方截图里的样例值：

```
Power Limit:       Current 100.0%  Minimum 58.8%  Default 100.0%
                   Maximum 111.8%  Adjustment Range -41% to +12%
Temperature Limit: Current 83.0 °C  Minimum 65.0 °C  Default 83.0 °C  Maximum 90.0 °C
```

**这就是你要的阈值——而且是这块卡自己的阈值，不是通用值。**

> **「Power TDP」不是 GPU-Z 的传感器字段**，它属于 Validation 页的 Power Limit 区块。
> 看到有人把 TDP 当传感器读数，那是把两处东西搞混了。

Validation 页的分类下拉还有：General / NVIDIA BIOS / WDDM / DXVA 2.0 Hardware Decode /
DirectX 9 / DirectX 10 / DirectX 11 / DirectX 12 / OpenCL / CUDA / Vulkan。

### 2.9 开日志

在 Sensors 标签页勾上 **`Log to file`**，然后跑你要观察的负载。

日志给的是**时间序列**而不是单点快照——这才是有价值的部分。
单看一个瞬时值什么都说明不了；看一条曲线才能区分：

| 曲线形态 | 说明什么 |
| --- | --- |
| 温度一路爬升后稳住 | **正常**，说明散热跟得上 |
| 温度爬升但**核心频率同时下降** | 典型的**温度墙**（thermal throttling） |
| 某项读数**全程固定不动** | 这个传感器没在工作，或者根本没暴露 |
| 功耗**突然掉到个位数瓦** | 供电接触不良，或者驱动异常 |
| 频率**周期性跳变** | 供电或驱动的稳定性问题 |

**读日志而不是读截图。** 这是 GPU-Z 和其他监控工具最大的差别。

#### 命令行方式

GPU-Z 支持命令行启动。官方 v2.42.0 的 changelog 条目原文：

> Added command line parameter **"-log"**, which, when followed by a filename,
> sets the sensor log filename and begins logging once GPU-Z has started.

官方发布公告里也有一句：

> 用命令行参数 **"-log"** 加上一个文件名启动，就能把传感器日志记到那个文件里。

```bash
# 启动即开始记录传感器日志
GPU-Z.exe -log C:\temp\gpu-sensor-log.csv
```

**注意是 `-log <文件名>`，不是 `-l`。**

日志文件的内容是**逗号分隔的文本**，首行是带单位方括号的表头，例如：

```
Date , GPU Temperature [°C] , GPU Load [%] , Memory Used (Dedicated) [MB] ,
2020-10-07 18:01:40 , - , 0 , 29 ,
```

**不可用的读数写成 `-`**——这正好印证了「无效读数是常态」。

> **默认文件名是 `GPU-Z-Log.txt`**（不是 .csv，虽然内容是逗号分隔）。
> GUI 模式下点 `Log to file` 会弹出保存对话框让你选位置；
> 「默认落在 exe 同目录」是从实际配置项推断的，官方没有明文声明。
>
> 官方还支持 `-minimized` 参数（启动即最小化到托盘），配 `Log to file` 用起来最顺手。
>
> 设置存在注册表 `HKEY_CURRENT_USER\Software\techPowerUp\GPU-Z` 下，作者本人确认过
> 整个 `GPU-Z` 键可以删掉。

### 2.10 补充：官方其实说了「你不需要文档」

官方主页 Documentation 段只有一句：

> It's so simple to use, **you don't need documentation**.
> Just download and run the binary, without installation.

这句话值得记一下——它解释了为什么 GPU-Z 没有字段清单文档：
**官方以界面截图呈现字段，而不是以文字列表呈现。**
所以本文里那份传感器字段表，依据是官方界面截图，而不是官方文档。

> 顺带一句平台事实：**GPU-Z 官方只支持 Windows**
> （主页支持列表为 Windows 11 / 10 / 8 / 7 / Vista / XP，32 与 64 位）。
> 作者本人在 v2.70.0 发布帖里被问到 Linux 版时回复：
> **「没有计划，但随着 Linux 在玩家中的市场份额增长，一两年内可能会有。」**
>
> **Linux 下想读传感器，用 `nvidia-smi` / `sensors` / `vulkaninfo` 这类原生工具。**

---

## 三、第二步：FurMark 上满载

静态查完，该上负载了。

### 3.1 下载与校验

官方下载地址 `https://www.geeks3d.com/furmark/downloads/`。

当前版本（核对时间 2026-12-02）：

| 版本 | 发布日期 | 大小 |
| --- | --- | --- |
| **v2.11.0.4** | **2026-11-02** | win64 zip 38 MB / installer 36 MB / win32 zip 35 MB / linux64 18 MB / arm64 18 MB |

**官方提供了每个包的 MD5 和 SHA256**，而且官方自己给了一个校验工具：
**`h4shg3n`**（一个 Windows 命令行小工具，用来校验 FurMark2 下载包的哈希）。

v2.11.0.4 的官方校验和（从官方下载页逐个取出）：

| 包 | MD5 | SHA256 |
| --- | --- | --- |
| win64 (zip) | `9F21E2553305E0603EFFB968CEDD8A96` | `668EE78FF358CA164C43C86DF84796AB48DD34E694B5C9904CD68CB7697F412F` |
| win64 (installer) | `6DD5981D57058DCB1E41B67F2868D919` | `4AD61A6709298A9688174B71B1F325E78C8C07C71C675B0FC512B622A2892069` |
| win32 (zip) | `14CB151A4384B717D2E6B7745D22601D` | `B79AC5FC579FF53E44D37AA97019C95574934CE583C875710CAB9E4BF3ACD2FD` |
| linux64 (7zip) | `D32C2A613F6B7568582447DC3664589B` | `265E6E3B06E5CB1311F3F1EEB942D347D261C809ACBF4D9C5B84E8ED470A1CAC` |
| arm64 (7zip) | `36D66AAE32420A6864B0C25407C13F6C` | `1E1C713475D094D1D7BAF6988AC2AFE15862BF4BBBC2DE8F6F3744535F37DD6A` |

> **官方在发布公告里专门警告过假下载站**：
> 「请记住 FurMark 官方下载页托管在 Geeks3D.com。**任何声称自己是官方页面的其他网站都是诈骗。**
> 如果有疑问，检查你下载文件的 SHA-256 哈希值。」
>
> 这条警告值得抄在检测流程的第一步。假 FurMark / 假 GPU-Z 塞挖矿程序是真实存在的问题。

### 3.2 平台与系统要求

| 平台 | 包格式 | 额外要求 |
| --- | --- | --- |
| Windows 64 位 | zip 或 installer | — |
| Windows 32 位 | zip | — |
| Linux x86_64 | 7zip | **GLIBC 2.36 或更高** |
| Linux arm64 | 7zip | **GLIBC 2.41 或更高** |
| Raspberry Pi（历史版本） | zip | — |

Linux ARM64 的 GLIBC 2.41 要求比较高，这是 Raspberry Pi 5 这类平台上的实际约束。

另外注意 **FurMark 1 与 2 是两个东西**：

| | FurMark 1 | FurMark 2 |
| --- | --- | --- |
| 平台 | **仅 Windows 32 位** | Windows 32/64 位 + Linux x86_64/arm64 |
| API | 仅 OpenGL | **OpenGL 与 Vulkan** |
| 维护状态 | 官方说「还会维护好几年」（当前 v1.39.4.0，2026-10-06） | 现役 |

### 3.3 命令行：这是 FurMark 2 的正确用法

**这一节是本篇最该抄下来的部分。**

FurMark 2 官方有一句话，说得很准：

> **FurMark 2 本质上是一个命令行工具。命令行才是你和 FurMark 2 之间真正的接口，
> 图形界面（GUI）只是一个用来生成并运行命令行的工具。**

**关键点：FurMark 2 用的是 `--option` 双横线风格，不是老版本的 `/option` 斜杠风格。**
网上大量老教程写的是 `/fullscreen`、`/benchmark`、`/duration`，
这些在 FurMark 2 里**不是有效的命令行参数**。

官方完整参数表（`furmark --help` 的输出）：

| 参数 | 作用 |
| --- | --- |
| `--help` | 打印所有选项 |
| `--version` | 显示版本 |
| `--check-new-version` | 检查新版本 |
| `--hpgfx value` | 设置高性能图形状态（0 或 1）。**给混合显卡笔记本（iGPU + dGPU）用** |
| `--width value` / `--height value` | 设置 3D 窗口的宽 / 高（像素） |
| `--fullscreen` | 全屏运行 |
| `--msaa value` | MSAA 采样数：1、2、4 或 8 |
| `--demolist` | 打印可用 demo 列表 |
| `--demo name` | 运行指定名字的 demo（用 `--demolist` 看全部名字） |
| `--demofile filename` | 从文件加载并运行 GeeXLab demo |
| `--glinfo` / `--glinfo-all` | 打印快速 / 详细 OpenGL 报告 |
| `--glvendor` / `--glrenderer` / `--glversion` | 打印 GL_VENDOR / GL_RENDERER / GL_VERSION |
| `--vkinfo` / `--vkinfo-all` | 打印快速 / 详细 Vulkan 报告 |
| `--vkinfo-extension` | 某个 Vulkan 扩展的信息（要配合 `--gpu-index`） |
| `--gpuinfo` | 打印 GPU 信息 |
| `--glnvarchinfo` | 打印 NVIDIA GPU 架构信息 |
| `--gpu-index index` | 指定 GPU 序号（**0 起算**） |
| `--print-render-speed` | 打印渲染速度信息：帧数、帧率、时间步 |
| `--no-osi` | 关闭屏幕信息（OSI） |
| `--no-resize` | 禁止调整 3D 窗口大小 |
| `--vsync number` | 设置垂直同步状态 |
| `--disable-demo-options` | 不显示 demo 选项 |
| `--p1080` / `--p1440` / `--p2160` | 基准预设：1920×1080 / 2560×1440 / 3840×2160 |
| `--benchmark` | 跑基准，**测试结束返回 shell**（除非显示计分框） |
| `--duration-ms ms` | 基准时长（毫秒）。**仅在自定义设置下有效，预设下无效**。默认 60000 |
| `--max-time sec` | demo / 压力测试的最长秒数。**默认 0（无限制）** |
| `--max-frames` | demo / 压力测试的最长帧数。默认 0（无限制） |
| `--no-score-box` | 基准结束时关闭计分框 |
| `--no-gpumon` | 关闭 GPU 监控 |
| `--load-plugin-gpumon value` | 启用（1）或禁用（0）GPU 监控插件。默认 1 |
| `--log-gpu-data` | **把 GPU 数据记入 CSV 文件** |
| `--gpu-monitor-print` | 打印 GPU 监控信息 |
| `--hw-polling-interval ms` | GPU 监控轮询间隔（毫秒）。**默认 1000** |
| `--disable-traces` | 禁用 traces（不写日志文件） |
| `--logfile-suffix suffix` | 给日志文件名加后缀 |
| `--glmemory-print` | 打印 OpenGL 显存统计（**仅 NVIDIA OpenGL demo**） |
| `--export-dir dir` | 设置 GPU 数据导出目录 |
| `--artifact-scanner` | 运行 artifact scanner |
| `--artifact-scanner-interval` | 扫描间隔（毫秒）。默认 100 |
| `--furmark-bkg-img-id number` | 动态背景图片，0 到 3，默认 0 |
| `--furmark-fur-img-id number` | 毛皮颜色，0 到 1，默认 0 |
| `--furmark-dxt5` | 在 FurMark 压力测试中使用压缩纹理（DXT5）。**仅 OpenGL，仅自定义设置** |
| `--furmark-vram-test-gb` | FurMark 数据占用的显存大小（GB）。可选 0、2、4、6、8、12、16、20、24。**仅自定义设置有效** |
| `--thread-affinity-mask mask` | 线程亲和性掩码。默认 0（不使用） |
| `--thread-core core_index` | 指定 demo 运行的 CPU 核心（从 1 到 n）。默认 0（不指定） |
| `--no-dpi-awareness` | Windows 上禁用 DPI 感知 |
| `--no-dpi-scaling` | Windows 上禁用 DPI 缩放 |
| **`--gpuz-print`** | **在终端打印 GPU-Z 传感器** |
| **`--gpuz-log-data`** | **把 GPU-Z 数据记入 CSV 文件** |

Windows 2.11 版还新加了三个：
`--allow-screen-saver`、`--allow-power-monitor`、`--allow-sleep-mode`。

### 3.4 常用的几条命令

官方文档给的示例：

```bash
# 打印全部参数
furmark --help

# 快速拿到 GPU 基本信息
furmark --gpuinfo

# OpenGL 基本信息
furmark --glinfo

# Vulkan 基本信息
furmark --vkinfo

# 列出所有 demo
furmark --demolist

# 跑 OpenGL 版 demo（默认设置）
furmark --demo furmark-gl

# 跑 Vulkan 版 demo（默认设置）
furmark --demo furmark-vk

# 1920x1080 跑 20 秒然后退出
furmark --demo furmark-gl --width 1920 --height 1080 --max-time 20
```

**一条完整的验证命令**（这是本文推荐的标准调用）：

```bash
# 1080p 预设，压 30 分钟，全程记录 GPU 数据到 CSV
furmark --demo furmark-gl --p1080 \
        --benchmark \
        --log-gpu-data \
        --gpuz-log-data \
        --hw-polling-interval 1000 \
        --max-time 1800 \
        --export-dir ./gpu-verify
```

逐段解释：

| 参数 | 为什么加它 |
| --- | --- |
| `--demo furmark-gl` | 显式指定 OpenGL 版 demo。**不指定会跑默认 demo**，而默认行为在不同版本里可能变 |
| `--p1080` | 用官方预设分辨率。**预设和自定义设置不能混用**——`--duration-ms` 官方明说「仅在自定义设置下有效」 |
| `--benchmark` | 跑完返回 shell，便于脚本化 |
| `--log-gpu-data` | 记录 GPU 数据成 CSV |
| `--gpuz-log-data` | **记录 GPU-Z 传感器数据成 CSV**——这是本文最看重的一条 |
| `--hw-polling-interval 1000` | 采样间隔 1 秒（官方默认就是 1000，这里写出来是为了让你知道它可调） |
| `--max-time 1800` | 压 30 分钟 |
| `--export-dir` | 指定导出目录，避免 CSV 散落在当前目录 |

### 3.5 想边跑边看：--gpuz-print

```bash
furmark --demo furmark-gl --p1080 --gpu-monitor-print --gpuz-print
```

这会**在终端实时打印 GPU 监控信息和 GPU-Z 传感器**——
不用开第二个窗口盯 GPU-Z。

### 3.6 跑多久算数

**官方没有给「应该跑多久」的规定。** 这是个需要自己判断的地方。

我的建议是按目的定：

| 目的 | 时长 | 理由 |
| --- | --- | --- |
| **验功能**（卡是不是好的） | 15–30 分钟 | 能覆盖风扇转速爬升、核心温度与 Hot Spot 上升到顶的全过程 |
| **验稳定性**（会不会掉驱动、会不会花屏） | 数小时起 | 很多不稳定是「跑够久才出现」 |
| **验散热**（散热片够不够） | 30 分钟以上且**环境温度稳定** | 温度爬升需要时间才见顶 |

> **官方 changelog 里有一个对长测很有用的细节**（2.11.0.4）：
> 「渲染经过的时间（左侧）现在显示为 **DAYS HH:MM:SS** 格式（对长时间压力测试会话有用）」，
> 而且「时间管理现在基于 64 位变量（经过时间、最大时间等）」。
>
> 也就是说**长时间跑不再有 32 位计时溢出**——这是 2.11 才有的改进。

### 3.7 Vulkan 版和 OpenGL 版要分开测

`--demo furmark-gl` 和 `--demo furmark-vk` 是两条不同的渲染路径。

**两条都测是有意义的**，因为它们暴露的问题不同：

| | OpenGL 版 | Vulkan 版 |
| --- | --- | --- |
| 覆盖的问题 | 驱动 OpenGL 实现、传统光栅化流程 | 驱动 Vulkan 实现、显式内存管理 |
| 常见差异 | 老驱动在 OpenGL 上兼容性更好 | Vulkan 上更容易暴露驱动 bug |

官方 changelog 里有多条 Vulkan 相关的修复记录，例如 2.10.2.0 修了
「Radeon RX 7000 系列和 RX 6000 系列的 Vulkan 插件 bug（表现为闪烁）」——
**闪烁这种只在特定渲染路径上出现的问题，只测一条路径是测不出来的。**

### 3.8 笔记本：先想清楚要测哪块卡

混合显卡笔记本上，`--hpgfx` 这个参数专门管这事：

> `--hpgfx value` —— 设置高性能图形状态（0 或 1）。**给混合显卡笔记本（iGPU + dGPU）用。**

配合 `--gpu-index index`（0 起算）指定要压哪块卡。

**先跑 `furmark --gpuinfo` 看清楚有几块卡、每块是什么**，再决定压哪个。
压错卡的话，你测的是核显而不是独显。

---

## 四、把两边对上：一张验证流程

现在把 GPU-Z 和 FurMark 串起来。

```
第 1 步  GPU-Z 静态体检
         ├─ Name / GPU 代号 / Subvendor / Device ID  →  是不是这张卡
         ├─ Memory Type / Size / Bus Width / Bandwidth  →  读数自不自洽
         ├─ Bus Interface: PCIe x16 4.0 @ x16 4.0  →  链路有没有降速
         ├─ Driver Version / Digital Signature  →  驱动对不对
         ├─ Validation 页的 Temperature / Power Limit  →  这块卡自己的阈值
         └─ Sensors 面板：哪些字段有值、哪些是 N/A  →  这张卡暴露了什么

第 2 步  FurMark 上满载
         ├─ furmark --gpuinfo  →  确认压的是哪张卡
         ├─ --gpuz-print  →  终端实时看传感器
         └─ --gpuz-log-data --log-gpu-data  →  落 CSV

第 3 步  读曲线，判断
         ├─ 温度爬升后稳住  →  散热 OK
         ├─ 温度涨、频率跌  →  撞温度墙（降频）
         ├─ 功耗掉到个位数瓦  →  供电接触不良
         ├─ 某读数全程不动  →  那不是坏了，是没暴露
         └─ 中途掉驱动 / 花屏  →  驱动或硬件不稳
```

### 4.1 一份可打印的自检表

| 检查项 | 怎么看 | 通过标准 |
| --- | --- | --- |
| 型号识别 | Graphics Card 页的 Name / GPU / Revision | 与你预期的型号一致 |
| 厂商 | Subvendor + Device ID | 与 OEM / 零售定位一致 |
| 显存 | Type / Size / Bus Width / Bandwidth | 四个数自洽（带宽 ≈ 频率 × 位宽 ÷ 8） |
| PCIe 链路 | Bus Interface 的 `@` 前后两个值 | 物理能力 = 当前协商值 |
| 驱动 | Driver Version / Digital Signature | 版本对、签名正常（不是 Basic Display Driver） |
| **阈值基准** | Validation 页的 Temperature Limit / Power Limit | 记下这块卡自己的上限，后面对照用 |
| 传感器存在性 | Sensors 面板 | 关键几项有值；N/A 的用厂商工具对比确认 |
| 温度响应 | 日志曲线 | 满载下温度上升后**能稳住**，且**不超 Validation 页的上限** |
| 频率响应 | 日志曲线 | 满载下频率**不因温度而持续下滑** |
| 功耗合理性 | Board Power Draw | 满载下不是个位数瓦 |
| 稳定性 | 30 分钟以上 | 无花屏、无掉驱动、无黑屏 |
| 下载来源 | 校验和 | MD5 / SHA256 与官方一致 |

> **Lookup 和 Validation 是两件事，别混：**
>
> | | Lookup | Validation |
> | --- | --- | --- |
> | 干什么 | 跳到 **GPU Specs Database** 查这张卡的规格 | 生成一份**你这台机器**的验证报告 |
> | 产物 | 跳转到 `techpowerup.com/gpu-specs/lookup` | 一个 5 位短码，落地页是 `techpowerup.com/gpuz/details/<ID>` |
> | 提交内容 | — | 显卡身份 + 驱动 + 频率的**快照**（**不含传感器实时读数**） |
>
> Validation 报告里能看到的东西，和官方验证页上的字段一致：
> Card Name、Owner、Submitted、GPU、Revision、Technology、Die Size、BIOS Version、
> Device ID、Bus Interface、Subvendor、ROPs/TMUs、Shaders、Pixel Fillrate、
> Texture Fillrate、Memory Type、Bus Width、Memory Size、Bandwidth、
> Driver（版本 + 驱动包 + DCH/Win10 64）、GPU Clock、GPU Default、
> Memory Clock、Memory Default、GPU Overclock、Mem Overclock。

### 4.2 异常往哪查

| 症状 | 先查 | 再查 |
| --- | --- | --- |
| 温度一直很高 | 散热硅脂、风扇转速是否真的转起来 | 机箱风道、散热器压不实 |
| 核心温度不高但**Hot Spot** 高 | 硅脂涂抹（中心到边缘的覆盖） | 芯片与散热器的接触面 |
| 满载时**频率上不去** | 是否撞了功耗墙或温度墙 | 供电、驱动版本 |
| 功耗**只有个位数瓦** | **显卡供电线插紧了没**（8-pin / 12VHPWR） | 电源瓦数、供电线是否同线分接 |
| 性能只有**三分之一** | **PCIe 链路降速**（看 Bus Interface） | 插槽、CPU 通道分配、BIOS 设置 |
| 某个传感器 N/A | 用厂商工具对比（`nvidia-smi` / Adrenalin） | 该传感器是否本来就不存在；**换个 VBIOS 试试** |
| 跑一会儿花屏 | 降低负载复现，看是否与频率相关 | 显存、驱动、供电稳定性 |
| 跑一会儿掉驱动 | Windows 事件查看器里看显示驱动超时 | 驱动版本、供电 |

---

## 五、几个容易踩的坑

1. **FurMark 2 的命令行是 `--option`，不是 `/option`。**
   老教程里的 `/fullscreen`、`/benchmark` 在 FurMark 2 里无效。

2. **`--duration-ms` 和预设不能混用。**
   官方原文：「set the benchmark duration in milliseconds (**only with custom settings, not in presets**)」。

3. **`--max-time` 默认是 0，也就是不限制。**
   不加它，你的压测会一直跑下去直到你手动关掉。

4. **预设和自定义设置是互斥的两套。**
   `--furmark-dxt5`、`--furmark-vram-test-gb` 官方都注明「仅自定义设置」。

5. **`--gpu-index` 是 0 起算。**
   写成 1 会指向第二块卡——笔记本上直接压错卡。

6. **别在通风口被挡住的环境里烤机。** Flathub 上 FurMark 的官方描述里写着一行警告：
   「**WARNING: Could damage your device if not adequately cooled**」
   （散热不足可能损坏设备）。

7. **别拿单帧数当结论。** 帧率随分辨率、API、驱动版本、其它负载变化。
   要比就比同预设、同 API、同设置的多次结果。

8. **别用第三方下载站的 FurMark / GPU-Z。**
   官方自己警告过假下载站问题，而且两个工具都提供了官方校验和。

9. **别忘了监控 CPU 温度。** 显卡烤机时 CPU 也可能跟着热——尤其笔记本，
   CPU 和 GPU 共用散热系统。

10. **FurMark 1 和 2 别混用。** FurMark 1 只支持 Windows 32 位、只有 OpenGL。

11. **GPU-Z 的命令行日志参数是 `-log <文件名>`，不是 `-l`。**
    默认文件名是 `GPU-Z-Log.txt`（内容却是逗号分隔的，不是 .csv）。

12. **GPU-Z 只有 Windows 版。** 作者本人对 Linux 版的回复是「没有计划，
    但一两年内可能会有」。Linux 下用 `nvidia-smi` / `sensors` 这些原生工具。

13. **别把「传感器读不出来」当成卡坏了。**
    官方从 v2.72.0 起主动把无效读数排除在 min/max/avg 统计之外——
    **无效读数是官方承认的常态**。用厂商工具对照一次就能确认。

14. **别自己找通用温度阈值。** 这块卡的阈值就在 GPU-Z 的 **Validation 页**
    （Temperature Limit / Power Limit 区块），那是这块卡自己的数。

15. **「Power TDP」不是传感器字段。** 它在 Validation 页的 Power Limit 区块里，
    和 Sensors 页的 `Board Power Draw` / `GPU Chip Power Draw` 是两回事。

---

## 六、边界与小结

1. **顺序：先 GPU-Z 静态，再 FurMark 动态。**
   静态没查清就上满载，出问题时你分不清是硬件坏还是驱动没装对。

2. **GPU-Z 的价值在「日志」，不在「截图」。**
   单点快照说明不了问题，时间序列才能区分温度墙、供电问题和传感器缺失。

3. **传感器读不出来，多数不是坏了，是这张卡（或这个驱动、甚至这块 VBIOS）没暴露它。**
   官方从 v2.72.0 起把无效读数排除在 min/max/avg 之外，等于承认了这是常态。
   用厂商工具对照一下就能确认。

4. **FurMark 2 是命令行工具，GUI 只是命令行生成器。**
   参数是 `--option` 风格。要可复现，就得命令行。

5. **OpenGL 和 Vulkan 两条路径都要测。**
   很多驱动 bug 只在一条路径上出现。

6. **阈值不用去网上找通用值——GPU-Z 的 Validation 页就有这块卡自己的。**
   Temperature Limit 与 Power Limit 区块写着 Current / Minimum / Default / Maximum。
   **能当场验证的事实（读数自洽吗、链路是 x16@x16 吗、曲线稳住了吗）比任何通用阈值都可靠。**

7. **下载先校验。** 两个工具的官方都提供了哈希值，FurMark 官方还专门警告过假下载站。

---

## 引用

本文涉及的版本号、命令行参数、默认值、校验和、界面字段名与官方表述，
取自以下官方来源（核对时间：2026-12-02）：

| 事实 | 出处 |
| --- | --- |
| GPU-Z 官方定位与 Main Features（支持 NVIDIA/AMD/ATI/Intel；adapter/GPU/display 信息；超频/默认/3D boost 频率；显存容量/类型/速度/总线宽度；**内置 GPU load test to verify PCI-Express lane configuration**；结果验证；VBIOS 备份；免安装；支持 Windows XP~11） | [TechPowerUp — GPU-Z](https://www.techpowerup.com/gpuz/) |
| 网络请求说明（只访问 www.gpu-z.com、只走 443、不使用 SNI、不请求 *.techpowerup.com）与四个端点（version_v2 / vgabios/upload_v2 / gpu-specs/lookup / d3dx43.exe） | 同上（Information for IT Administrators & Security 一节） |
| 许可：个人与商业使用免费，但不得在商业包中重新分发；提供 GPU-Z SDK（DLL，可供 C/C++/.NET 调用） | 同上（Enterprise Licensing 一节） |
| GPU-Z v2.72.0（2026-11-19，12.4 MB）及历史版本、每版 MD5 / SHA1 / SHA256 | [TechPowerUp — Download TechPowerUp GPU-Z](https://www.techpowerup.com/download/techpowerup-gpu-z/) |
| Graphics Card 与 Sensors 两个标签页的字段名、红色柱状图（历史曲线）、`Log to file` 复选框与 Reset 按钮 | 同上 Screenshots 区域的官方截图（`screen1` / `screen2`） |
| 官方「你不需要文档」的说明（"It's so simple to use, you don't need documentation"）、Validation 页的 Power Limit / Temperature Limit 区块与分类下拉项 | 同上（Documentation 段与 `screen3` 截图） |
| `Hot Spot` 在 AMD / NVIDIA 上统一命名；`GPU Chip Power Draw` / `GPU Voltage` 的改名；未知 NVIDIA 供电轨以 `Rail xxx Power Draw` 出现（默认不启用）；**传感器 min/max/avg 不再包含无效读数**；集显显存不再显示 N/A | [TechPowerUp — GPU-Z v2.72.0 发布](https://www.techpowerup.com/355028/techpowerup-gpu-z-v2-72-0-released) |
| DCH 驱动显示、Advanced 页 DCH 状态、驱动注册表路径显示在 Advanced → General、Basic Display Driver 不再显示 WHQL/Beta | [GPU-Z v2.16.0 发布](https://www.techpowerup.com/250495/techpowerup-releases-gpu-z-v2-16-0)、[GPU-Z v2.30.0 发布](https://www.techpowerup.com/264733/techpowerup-gpu-z-2-30-0-released) |
| 命令行参数 `-log <文件名>`（启动即开始记录传感器日志）、`-minimized` | [GPU-Z v2.42.0 发布说明](https://www.techpowerup.com/355028/techpowerup-gpu-z-v2-72-0-released) 同系列官方发布说明 |
| 日志内容为逗号分隔文本、表头带单位方括号、不可用值写作 `-`、默认文件名 `GPU-Z-Log.txt`；设置存放于 `HKEY_CURRENT_USER\Software\techPowerUp\GPU-Z` | 官方论坛贴出的 GPU-Z 真实配置与日志样本（[官方论坛帖](https://www.techpowerup.com/forums/threads/gpu-z-minimized-missing-gpu-temp-on-windows-7.273085/post-4364629)）、[作者本人关于设置位置的答复](https://www.techpowerup.com/forums/threads/savefile-location.256894/latest) |
| GPU-Z 三个 GPU 负载百分比（3D rendering core / memory controller / video acceleration engine） | [GPU-Z v0.3.8 官方帖（作者本人）](https://www.techpowerup.com/forums/threads/109510/) |
| 作者本人：换回默认 VBIOS 后 memory / VRM temp 恢复显示；Linux 版「没有计划，但一两年内可能会有」 | [GPU-Z v2.16.0 发布帖](https://www.techpowerup.com/250495/techpowerup-releases-gpu-z-v2-16-0)、[GPU-Z v2.70.0 发布帖](https://www.techpowerup.com/forums/threads/techpowerup-gpu-z-v2-70-0-released.350020/post-5738999) |
| Validation 报告落地页的字段清单（Card Name / Owner / Submitted / Device ID / Bus Interface / Driver / GPU Clock …） | [官方验证页示例](https://www.techpowerup.com/gpuz/details/3qexz) |
| FurMark 2 官方定位（轻量而非常强烈的压力测试 + OpenGL/Vulkan 基准；Windows 32/64 与 Linux x86-64/arm64）、FurMark 1 仅 Windows 32 位且仍在维护 | [Geeks3D — FurMark](https://www.geeks3d.com/furmark/) |
| 完整命令行参数表与 8 个官方示例；「FurMark 2 本质上是命令行工具，GUI 只是生成并运行命令行的工具」 | [Geeks3D — FurMark 2 Command Line](https://www.geeks3d.com/furmark/command-line/) |
| 版本、平台包格式与大小（win64 zip 38 MB / installer 36 MB / win32 zip 35 MB / linux64 18 MB / arm64 18 MB） | [Geeks3D — FurMark Downloads](https://www.geeks3d.com/furmark/downloads/) |
| 各包 MD5 与 SHA256（win64 zip / win64 installer / win32 zip / linux64 / arm64） | [Geeks3D Download Zone 各条目](https://geeks3d.com/dl/show/842) |
| GLIBC 2.36（linux x86_64）/ 2.41（arm64）要求；h4shg3n 校验工具；「任何其他声称是官方页面的网站都是诈骗，检查 SHA-256」 | [Geeks3D — FurMark 2.11 发布公告](https://geeks3d.com/?p=11249) |
| 版本沿革与逐版变更：2.11.0.4（2026-10-30）加入 GPU core hotspot 与 memory temperature 的 GPU-Z 输出窗口、DAYS HH:MM:SS 长时计时、64 位计时变量、新增 `--allow-screen-saver` / `--allow-power-monitor` / `--allow-sleep-mode`；「updated with GPU-Z 2.71」「updated with GPU Shark 2.11」 | [Geeks3D — FurMark Changelog](https://www.geeks3d.com/furmark/changelog/) |
| `--disable-traces` 同时禁用日志文件与基准 CSV、单独的 `--disable-logfile`；新增 GPU-Z 传感器（PCIe slot 与 6/8/16-pin 供电）；Linux 下 NVIDIA GPU 监控改走 NVML | 同上（2.8.0.0 条目，2025-04-24） |
| Vulkan 插件 bug 修复（RX 7000/6000 系列闪烁，2.10.2.0） | 同上（2.10.2.0 条目） |
| Flathub 包元数据：开发者 Geeks3D、简介「OpenGL and Vulkan GPU stress test」、功能三条、散热不足警告 | [Flathub — com.geeks3d.furmark](https://flathub.org/app/com.geeks3d.furmark) |

> 注：文中「GPU Temperature 与 Hot Spot 是两个不同测点」「某传感器读数固定不动说明它没在工作」
> 「Bus Interface 的 `@` 前是能力、后是协商值」这类解读，以及
> **建议的测试时长（15–30 分钟 / 数小时）**，**均为通用工程做法，官方未明文规定**，
> 请按自己的卡和环境判断。
>
> **温度与功耗的通用阈值官方未提供**，本文刻意不写——
> 阈值随型号而异，应查该型号厂商的规格，或直接看 GPU-Z Validation 页里这块卡自己的
> Temperature Limit / Power Limit。
>
> **「显存温度」「VRM 温度」「FRC / 帧率」不是 GPU-Z 的官方传感器字段**，
> 已在正文标注。官方也**从未**把这些字段称作「验证驱动的方法」——
> GPU-Z 不安装驱动、不更新驱动。
>
> `d3dx43.exe` 这个文件名**不出现在官方网页与 changelog 中**，
> 正文已标注为抓包 / 社区观察。
>
> FurMark 的老官网 `oobn.com` 现已是**待售域名**，
> 现行官方主页为 `https://www.geeks3d.com/furmark/`；
> 文中一律以现行官方出处为准。
