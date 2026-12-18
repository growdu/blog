---
description: "语音合成怎么搬回自己机器上？这一篇按「中文支持 × 硬件门槛 × 许可协议」给一张本地 TTS 选型地图（Piper、MeloTTS、CosyVoice、GPT-SoVITS、IndexTTS），再走两条最小部署路径：CPU 上的 Piper 与 GPU 上中文优先的 CosyVoice，外加克隆特定音色的路线与协议红线。"
---

# 本地语音合成：Piper 与中文开源方案

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 实操文。把语音合成从云端 API 搬回自己的机器：一张按「中文支持 × 硬件门槛 × 许可协议」排的本地 TTS 选型地图（Piper、MeloTTS、CosyVoice、GPT-SoVITS、IndexTTS），两条最小部署路径——CPU 上十分钟出声的 Piper、GPU 上中文优先的 CosyVoice，克隆特定人声的 GPT-SoVITS 路线，以及把合成服务拼回对话链路的三个接缝。文中所有许可证、语言清单、命令与性能数字取自各项目官方仓库文档与 PyPI 元数据（核对时间 2026-12-17），性能数字均为官方自报口径，未实测的一概不写。 | 2026-12-17 |

> 本文是「大模型开发」合集 L8 系列的实操文。起步文见
> [多模态输入：图像、文档与音频怎么送进模型](../multimodal-input/index.md)，
> 进阶文见 [实时交互与语音：Realtime API 与流式音频](../realtime-and-voice/index.md)。

前两篇把语音这条线讲到了云端为止：起步文 §7.2 讲 Speech API，进阶文讲 Realtime。
但起步文留了一个没解的扣：`tts-1` 系列已排上 2027-01-06 关停，
官方给的迁移目标又不支持 Speech API——走云端这条路，接口形态要改。
而语音助手常开、内网不出网、批量文字转播报，云端方案各有各的难处。

这一篇解这个扣：把合成搬到自己机器上。读完你应该能拿着一张选型表挑项目，
并照两条最小部署路径把声音跑出来。

这一篇假设你已经读过 L8 前两篇（知道云端 Speech API 与 Realtime 长什么样、
为什么 2027-01-06 是个坎），知道 ONNX 和常驻服务是什么。
不需要语音学背景；两条部署路径里，一条只要 CPU，一条要一块消费级 GPU。

---

## 一、选型的第一个分界：随便一个声音，还是特定的声音

本地 TTS 项目多到眼花，但选型的第一刀不在「哪家效果最好」，在这个问题：

> 你要的是「随便一个声音把文字念出来」，还是「一个特定的声音把文字念出来」？

| 你要的 | 对应路线 | 代表项目 | 硬件门槛 |
| --- | --- | --- | --- |
| 随便一个声音，稳定出声 | VITS 系：小模型 + ONNX | Piper、MeloTTS | CPU 就够，树莓派能跑 |
| 特定的声音（你的主播、你的角色） | LLM-based 系：zero-shot 克隆 | CosyVoice、GPT-SoVITS、IndexTTS | 消费级 GPU |

分界线背后是两代技术。VITS（2021 年前后成熟）把「文本 → 音频」压进一个小模型，
快、轻、离线，代价是音色基本锁死在训练数据里。LLM-based TTS（2024 年起井喷）
把合成变成语言模型的活：几秒参考音频就能换音色（zero-shot 克隆）、
中英混读更稳、方言与情感可控，代价是模型重了、要 GPU、首包延迟以百毫秒计。

Piper 的音色清单里中文只有一个说话人（第三节展开），
所以中文产品基本注定往表的下半区看——但上半区仍然值得认识，
它是「把合成跑在最便宜硬件上」的参照系。

---

## 二、选型地图：五家一张表

| 项目 | 路线 | 中文支持 | 硬件 | 许可 | 一句话定位 |
| --- | --- | --- | --- | --- | --- |
| [Piper](https://github.com/OHF-Voice/piper1-gpl) | VITS + ONNX | zh_CN 仅一个说话人 huayan（medium / x_low 两档） | CPU / 树莓派 | 代码 **GPL-3.0-or-later**（PyPI 元数据）；音色逐个看 MODEL_CARD | 边缘设备离线出声 |
| [MeloTTS](https://github.com/myshell-ai/MeloTTS) | VITS | 中文说话人支持中英混读 | CPU 实时（官方口径） | **MIT**（README 明示商用免费） | CPU 上要中文的最短路径 |
| [CosyVoice](https://github.com/QwenAudio/CosyVoice) | LLM-based，0.5B | 9 种语言 + 18 种以上中文方言 | GPU（官方 Docker 按 NVIDIA runtime 发布） | **Apache-2.0** | 中文优先的主力：方言、流式、发音改写 |
| [GPT-SoVITS](https://github.com/bilibili/GPT-SoVITS) | LLM + SoVITS | 中 / 英 / 日 / 韩 / 粤 | 消费级 GPU（4060Ti 自报 RTF 0.028） | **MIT** | 克隆特定人声：5 秒零样本、1 分钟微调 |
| [IndexTTS](https://github.com/index-tts/index-tts) | LLM-based，0.8B | 中 / 英 / 日 / 西 / 阿 | GPU（4090 bf16 自报 RTF 约 0.21） | **bilibili 自有协议**（非 OSI） | 情感与语速的细粒度控制 |

三句读表须知：

1. 表里的 RTF、延迟数字都是**各家自报**，口径互不相同，横向不构成排序；
2. 「中文支持」列说的是**能力清单**（官方文档声明的语言与说话人），
   不是听感结论——听感请去各家 demo 页自己听；
3. 许可列是这张表里**最容易过期也最贵**的一列，签约或上线前以仓库当天状态为准。

---

## 三、部署实录一：CPU 档，Piper 从安装到出声

### 3.1 先认清仓库现状

Piper 的家搬过一次。老仓库 `rhasspy/piper` 是**归档状态**（public archive），
README 只剩一行「Development has moved」；现在维护的家在
`OHF-Voice/piper1-gpl`，PyPI 包名不变，还是 `piper-tts`。

这次搬家连许可一起换了：老仓库档案页标的还是 MIT，
现在 PyPI 上 `piper-tts` 1.8.0 的许可元数据是 **GPL-3.0-or-later**——
新仓库名里的「gpl」说的就是这件事。如果你几年前用过老版 Piper，
选型表里的「MIT」该更新了。另外 Open Home Foundation 在公开找维护者，
评估它的长期风险时，这是要算进去的一句话。

### 3.2 三步出声

官方 CLI 文档给的流程是「装 → 列音色 → 下载 → 合成」：

```bash
pip install piper-tts

python3 -m piper_tts.download_voices                      # 列出全部音色
python3 -m piper_tts.download_voices zh_CN-huayan-medium  # 下载中文音色
# 音色名格式：<语言>-<说话人>-<档位>，以列表输出为准

python3 -m piper_tts -m zh_CN-huayan-medium -f hello.wav -- '今天天气不错，我们出去走走。'
```

几个实用细节，都出自同一份 CLI 文档：

- 每个音色是**两个文件**（`.onnx` 模型 + `.onnx.json` 配置）；
- 装了 ffplay 可以去掉 `-f` 直接播放；
- `--cuda` 开 GPU 推理，需要换装 onnxruntime-gpu；
- 中文音色下载时会**额外拉一个 g2pW 字音模型**（放哪由 `--extra-models-dir` 控制）。

最后一条值得展开：Piper 内嵌 espeak-ng 做音素化，但中文不走它——
PyPI 元数据里 `piper-tts` 有一个专门的 `zh` extra，装的是
g2pW（字音预测）、transformers、sentence-stream、unicode-rbnf：

```bash
pip install 'piper-tts[zh]'
```

中文支持不是「顺便能跑」，是一组显式的依赖——这也是判断一个项目
对某语言支持深浅的快速办法：看它为这门语言单独付了多少工程。

### 3.3 中文支持的现状，以及把它用对地方

官方音色文档列出 44 个语言/地区变体，中文只有 zh_CN 一项；
点进 zh_CN 目录，说话人只有一个 huayan，质量档位两档（medium、x_low）。

所以 Piper 在中文场景的定位要说清楚：它不是「中文优先」的选择，
是「离线轻量」的选择。树莓派、NAS、没有 GPU 的内网机器，
要的是「任何断网环境都能出声」，不是「最好听的中文」。
听感这一关，去官方 samples 页自己听 huayan 的样音再下结论；
要中文质量，看下一节。

### 3.4 从一次性出声到常驻服务

官方 CLI 文档自己说了：命令行每次跑都要重新加载模型，慢，
重复使用的正确形态是常驻 HTTP 服务。装 `[http]` extra 后起服务，
POST 一段 JSON 返回 WAV；Python API 与 C/C++ API 在同一份文档树里。
Home Assistant 与 NVDA（读屏软件）就是这么集成它的——
这两个用户本身，就是「CPU 上稳定出声」这个定位的最好背书。

---

## 四、部署实录二：中文优先，CosyVoice 从安装到 vLLM

### 4.1 版本线先分清

CosyVoice 现在挂在 QwenAudio 组织下（旧地址 FunAudioLLM/CosyVoice 会重定向）。
三代模型：

| 版本 | 发布 | 参数量 | 一句话 |
| --- | --- | --- | --- |
| CosyVoice 1.0 | 2024 年 | 300M | 老基底，另有 SFT / Instruct 变体 |
| CosyVoice 2.0 | 2024-12 | 0.5B | 双向流式，论文口径首包低至 150ms |
| Fun-CosyVoice 3.0 | 2025-12 | 0.5B | 官方 README 明示「推荐用它」：9 语言 + 18 种以上中文方言 |

### 4.2 最小部署

官方 README 的安装路径（conda 是它指定的，别用系统 Python 硬上）：

```bash
git clone --recursive https://github.com/FunAudioLLM/CosyVoice.git
cd CosyVoice && git submodule update --init --recursive

conda create -n cosyvoice -y python=3.10
conda activate cosyvoice
pip install -r requirements.txt

# 模型下载：海外用 HuggingFace，国内用 ModelScope（二选一）
python3 -c "from huggingface_hub import snapshot_download; snapshot_download('FunAudioLLM/Fun-CosyVoice3-0.5B-2512', local_dir='pretrained_models/Fun-CosyVoice3-0.5B')"

python example.py                                             # 官方推荐从它看各模型用法
python3 webui.py --port 50000 --model_dir pretrained_models/Fun-CosyVoice3-0.5B
```

sox 兼容问题按 README 的 apt/yum 提示装；官方 ttsfrd 文本正则化资源不装也能跑
（默认回落 wetext）。这两条都是 README 原文的兜底说明，
第一次装遇到坑先回去翻 README，别自己猜。

### 4.3 它解决了中文 TTS 的哪些老麻烦

从官方特性清单里挑对中文产品最值钱的三条：

- **方言**。粤语、闽南、四川、东北、上海、天津、山东等 18 种以上方言口音，
  外加中英日韩德西法意俄九种语言——产品要下沉或出海，这一条是硬需求；
- **发音改写（pronunciation inpainting）**。多音字可以用拼音内联改写
  （英文对应 CMU 音素）——「银行」念 xíng 还是 háng，终于有地方写字说了算；
- **双向流式**。文本进流 + 音频出流，官方口径延迟低至 150ms。
  注意这是 TTS 环节的数字，不是你全链路的数字（第六节展开）。

另有 instruct 模式控制语种、方言、情感、语速、音量。

### 4.4 服务化：vLLM、TRT-LLM 或官方镜像

生产部署三条路，都在官方 README 里：

| 路径 | 要点 |
| --- | --- |
| **vLLM** | CosyVoice2/3 支持 vLLM 0.11.x+（V1 引擎）与 0.9.0；README 给了独立 conda 环境的装法（vllm 0.11.0 + transformers 4.57.1） |
| **TensorRT-LLM** | 官方口径对 LLM 部分约 4 倍加速，`runtime/triton_trtllm` 下 docker compose 起服务 |
| **官方镜像** | `runtime/python` 有现成 grpc / fastapi Docker 路径，不想自己拼服务时用 |

选哪条看你们已有的推理底座：已经有 vLLM 集群就顺手，
追极限吞吐再上 TRT-LLM——与 L1 的 GPU 栈、L5 的推理服务是同一套取舍。

---

## 五、克隆路线与效果上限：GPT-SoVITS 与 IndexTTS

### 5.1 GPT-SoVITS：把「某个特定的人」变成音色

中文开源圈克隆路线最出名的名字。官方 README 的两个数字：
**5 秒**参考音频做 zero-shot 克隆，**1 分钟**数据微调（few-shot）提相似度；
跨语种支持中、英、日、韩、粤。

它真正的强项是**工具链**：WebUI 内置人声伴奏分离（UVR5）、训练集自动切分、
中文 ASR 标注、转写校对——从一段原始录音到可用的自定义音色，全程在网页里点完。

版本线 v1 → v2 → v3 → v4 → V2Pro → V5：V2Pro 用接近 v2 的硬件成本
做到 v4 的效果；v5 加了 cuda_graph 与 flash_attention 推理加速。
速度是官方自报的（v2 ProPlus）：4060Ti RTF 0.028、4090 0.014、M4 CPU 0.526——
笔记本 CPU 也能慢速出声，别指望实时。许可 MIT。

克隆之前先想清楚一件事：你有没有用这个声音的授权。
只克隆自己有权使用的声音——这是工程与合规的常识，官方文档不替你把关。

### 5.2 IndexTTS：效果上限与协议红线并存

bilibili 的 IndexTeam 出品，最新版 IndexTTS-2.5（2026 年 8 月发布）
支持中、英、日、西、阿五种语言，控制面是这批项目里最细的：

| 控制维度 | 形态 |
| --- | --- |
| 情感 | 8 维向量（happy / angry / sad / afraid / disgusted / melancholic / surprised / calm）、情感参考音频、文本情感描述三选 |
| 语速 | `duration_factor` 0.5–2.0 |
| 发音 | 拼音 / CMU 音素 / 日文假名三种内联注音 |

安装走 uv（`uv sync --all-extras`），要求 CUDA 12.8 以上；
4090 上 bf16 自报 RTF 约 0.21；生产部署有官方 vLLM recipe；模型 0.8B。

但是——它的许可是 **bilibili Model Use License Agreement**，不是 OSI 开源协议。
能下载、能自用、能做研究；商用条款要单独谈（README 明确写了联系邮箱）。
把它放进选型表的那一刻，协议和技术指标是同一行里的两个字段，
不存在「先用再谈」。

### 5.3 中文场景的三选一小抄

| 你要 | 选 | 一句理由 |
| --- | --- | --- |
| 方言 + 流式 + 宽松协议 | CosyVoice | Apache-2.0，中文方言覆盖最广 |
| 克隆特定人声 + MIT | GPT-SoVITS | 1 分钟微调，工具链全 |
| 情感表现力上限 | IndexTTS | 控制面最细，但协议要谈 |

---

## 六、把合成服务拼回对话链路

本地 TTS 装好只是半截活，另外半截是接进你已经有的对话链路：

```
LLM 文本流 ──按句切──▶ TTS 服务 ──音频块──▶ 播放器
```

三个接缝：

1. **断句**。起步文讲音频输入时说过「按句切分」；输出侧同理——
   把 LLM 的流式输出按句子边界切成小段送 TTS，第一句先响，
   而不是等整段回答生成完。Piper 的 HTTP 形态天然按段出 WAV；
   CosyVoice 走流式接口时文本侧也是流。
2. **延迟预算分开记账**。CosyVoice 官方的 150ms 是 TTS 环节首包；
   用户感受到的是「LLM 首字 + 断句等待 + TTS 首包 + 传输」四段之和。
   优化前先把四段分开量，别把账全记在 TTS 头上。
3. **服务形态对齐现有底座**。Piper 自带 HTTP 服务形态；
   CosyVoice 有官方 grpc / fastapi 镜像与 vLLM 路径；
   挂成 Agent 的工具就是一个 `speak(text, voice)` 接口——
   工具定义与执行器的分工见
   [Agent、工具调用与推理服务](../../L5-agent-serving/agent-and-inference-serving/index.md)。

---

## 七、取舍与红线

**本地还是云端。** 云端 API 买到的是弹性（不加机器扛峰值）与省心（运维是别人的）；
本地买到的是可控——不出网、单价随批量摊薄、接口不会被别人排期下线。

起步文那个「迁移目标不支持 Speech API」的扣，本质就是最后一项：
**依赖云端接口，就要接受别人定的生命周期。** `tts-1` 系列的关停时间线
（2027-01-06）是这条规则最近的一次演示。批量播报、内网隔离、语音助手常开
这三类场景，值得为「可控」付一台 GPU 的钱；日调用量小的轻场景，云端仍然便宜。

**协议红线**，一张表说清：

| 项目 | 许可 | 上线前的动作 |
| --- | --- | --- |
| Piper（piper1-gpl） | GPL-3.0-or-later（PyPI 元数据）；官方音色文档自述定位是个人使用与研究 | 读官方 LICENSING / COMMERCIAL_USE 文档，逐音色看 MODEL_CARD |
| MeloTTS | MIT | README 明示商用免费 |
| CosyVoice | Apache-2.0 | 常规 Apache 义务 |
| GPT-SoVITS | MIT | 常规 MIT 义务 |
| IndexTTS | bilibili Model Use License | 非 OSI 协议，商用先联系官方 |

**为什么名单里只有五家。** ChatTTS、Fish Speech、Kokoro、F5-TTS 这些名字
在这个领域都很活跃，这篇没收录不是负面评价——每个档位挑了一个代表：
轻量档 Piper、CPU 中文档 MeloTTS、中文 LLM 档 CosyVoice、克隆档 GPT-SoVITS、
情感档 IndexTTS。

同一档放两个名字，表格就不再是地图而是电话簿。
实际选型时，用第一节那个分界问题先定档，再看当年档位里的活跃项目。

---

## 八、边界与小结

1. **先答分界问题，再挑项目。**「随便一个声音」去 VITS 系（Piper / MeloTTS），
   「特定的声音」去 LLM-based 系（CosyVoice / GPT-SoVITS / IndexTTS）。
   这一刀切完，候选从几十个缩到两三个。
2. **中文优先选 CosyVoice 起步。** 方言、流式、发音改写、Apache-2.0，
   四样凑齐的只此一家；要克隆再叠加 GPT-SoVITS。
3. **协议和技术指标一起看。** IndexTTS 的情感控制最细，许可也最特殊；
   Piper 搬了家，许可从 MIT 换成 GPL-3.0。这一列的半衰期比性能数字短得多。
4. **数字全是官方自报。** RTF、150ms，本文一个都没复测；它们能帮你排除
   明显不适配的档位，不能帮你做最后名次的裁决——拿自己的真实文本
   去各家的 demo 页听，是唯一可信的评测。

这一系列到这里：输出侧（本地合成）就位，语音这条线还差「听」的那一半——
把用户的语音变成文字，见
[本地语音识别：Whisper 与中文开源方案](../local-asr/index.md)；
听、想、说三件套合起来，才是完整的本地语音交互。

把今天起的这个 `speak` 工具挂进
[Agent、工具调用与推理服务](../../L5-agent-serving/agent-and-inference-serving/index.md)
的工具列表，语音就成了你的 Agent 的一层接口。

机器还没备好的，回
[本地 GPU 栈落地：驱动、CUDA、vLLM 容器与工具链](../../L1-dev-environment/gpu-stack-deployment/index.md)
把底座先立起来。

---

## 引用

本文涉及的许可证、语言清单、命令与性能数字，取自以下官方来源（核对时间：2026-12-17）：

| 事实 | 出处 |
| --- | --- |
| rhasspy/piper 为归档状态（public archive）、开发迁至 OHF-Voice/piper1-gpl、PyPI 包名仍为 `piper-tts` | [rhasspy/piper](https://github.com/rhasspy/piper)（归档横幅与 README 重定向行） |
| CLI 全套命令（`download_voices` 列表与下载、`-m` / `-f`、ffplay 播放、`--cuda` 需 onnxruntime-gpu、每音色两文件）、命令行每次加载模型慢、常驻建议 HTTP 服务、中文音色额外下载 g2pW 模型与 `--extra-models-dir` | [piper1-gpl — docs/CLI.md](https://github.com/OHF-Voice/piper1-gpl/blob/main/docs/CLI.md) |
| 音色 VITS 训练 + ONNX 导出、44 个语言/地区变体含 zh_CN、逐音色 MODEL_CARD、整体定位自述「个人使用与文本转语音研究」 | [piper1-gpl — docs/VOICES.md](https://github.com/OHF-Voice/piper1-gpl/blob/main/docs/VOICES.md) |
| zh_CN 目录仅 huayan 一个说话人、medium / x_low 两档 | HuggingFace [rhasspy/piper-voices](https://huggingface.co/rhasspy/piper-voices/tree/v1.0.0/zh/zh_CN) 目录树 |
| `piper-tts` 1.8.0 许可 GPL-3.0-or-later、`[zh]` extra（g2pW / transformers / sentence-stream / unicode-rbnf）、`[http]` extra（flask）、requires-python ≥ 3.9 | PyPI [piper-tts](https://pypi.org/project/piper-tts/) 元数据、OHF-Voice/piper1-gpl 仓库 license 字段（GPL-3.0） |
| HTTP 服务形态（`[http]` extra、POST JSON 返回 WAV、Python / C/C++ API） | [piper1-gpl — docs/API_HTTP.md](https://github.com/OHF-Voice/piper1-gpl/blob/main/docs/API_HTTP.md) |
| MeloTTS 语言表（中文说话人支持中英混读）、CPU 实时推理、MIT 商用免费、VITS 系实现 | [myshell-ai/MeloTTS — README](https://github.com/myshell-ai/MeloTTS) |
| CosyVoice 仓库现挂 QwenAudio 组织（旧地址 FunAudioLLM 重定向）、Apache-2.0 | [QwenAudio/CosyVoice](https://github.com/QwenAudio/CosyVoice)、GitHub 仓库 license 字段 |
| CosyVoice 三代版本线（1.0 300M / 2.0 0.5B 2024-12 / Fun-CosyVoice3-0.5B-2512 2025-12 且 README 明示推荐）、9 语言 + 18 种以上中文方言、双向流式延迟低至 150ms、发音改写（拼音 / CMU）、instruct 模式、conda py3.10 安装、sox 与 ttsfrd(wetext) 兜底、vLLM 0.11.x+（V1 引擎）与 0.9.0、TRT-LLM 约 4 倍加速、`runtime/python` grpc / fastapi 镜像 | [QwenAudio/CosyVoice — README](https://github.com/QwenAudio/CosyVoice) |
| GPT-SoVITS：5 秒 zero-shot / 1 分钟 few-shot、中英日韩粤、WebUI 工具链（UVR5 分离、切分、中文 ASR、标注）、版本线 v1→v2→v3→v4→V2Pro→V5、V2Pro 用 v2 硬件成本达 v4 效果、v5 加 cuda_graph 与 flash_attention、RTF 自报（4060Ti 0.028 / 4090 0.014 / M4 CPU 0.526）、MIT、Windows 整合包与 Docker 镜像、conda py3.10 | [bilibili/GPT-SoVITS — README](https://github.com/bilibili/GPT-SoVITS) |
| IndexTTS-2.5（2026-08 发布）：中英日西阿五语种、8 维情感向量与情感参考音频 / 文本情感、`duration_factor` 0.5–2.0、拼音 / CMU / 假名注音、uv 安装与 CUDA 12.8+、4090 bf16 RTF 约 0.21、vLLM recipe、0.8B 参数、许可为 bilibili Model Use License（商用联系邮箱） | [index-tts/index-tts — README](https://github.com/index-tts/index-tts) |
| `tts-1` 系列 2027-01-06 关停、迁移目标不支持 Speech API（本文转述；原文核对时间 2026-12-01） | 站内 [多模态输入](../multimodal-input/index.md) §7.2 及其所引 OpenAI 官方文档 |

> 注：三处边界说清楚——
> ① RTF、首包延迟等性能数字**全部是各项目官方自报**，口径互不相同，
> 本文未做任何横向复测，不构成名次裁决；
> ② Piper 的音色许可逐个独立（MODEL_CARD），官方音色文档对整体用途的自述是
> 「个人使用与文本转语音研究」，商用前请读官方 LICENSING 与 COMMERCIAL_USE 两份文档；
> ③ 「只克隆有授权的声音」「防范合成语音滥用」是工程与合规常识，
> 上述官方文档多数没有明文条款，落地前按自己的法务意见执行。
