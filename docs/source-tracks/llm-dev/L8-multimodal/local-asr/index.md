---
description: "语音怎么变成文字？这一篇按「识别语言 × 部署形态 × 许可协议」给一张本地 ASR 选型地图（Whisper、Faster-Whisper、FunASR、SenseVoice、sherpa-onnx），走两条最小部署路径：Whisper 家族的十行代码与 FunASR 的中文全家桶，最后听、想、说三件套拼成完整的本地语音助手。"
---

# 本地语音识别：Whisper 与中文开源方案

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 实操文。把语音识别从云端 API 搬回自己的机器：ASR 与 TTS 的方向之别（语音→文本 对 文本→语音）、按「识别语言 × 部署形态 × 许可协议」排的本地 ASR 选型地图（Whisper、Faster-Whisper、FunASR 生态、sherpa-onnx），两条最小部署路径——Whisper 家族十行代码出文本、FunASR 一条命令起 OpenAI 兼容服务，以及与 Piper 拼成听—想—说三件套的完整语音助手。文中所有许可证、模型规格、命令与性能数字取自各项目官方仓库与 GitHub API（核对时间 2026-12-18），性能数字均为官方自报口径，未实测的一概不写。 | 2026-12-18 |

> 本文是「大模型开发」合集 L8 系列的实操文。起步文见
> [多模态输入：图像、文档与音频怎么送进模型](../multimodal-input/index.md)，
> 进阶文见 [实时交互与语音：Realtime API 与流式音频](../realtime-and-voice/index.md)，
> 上一篇实操文见 [本地语音合成：Piper 与中文开源方案](../local-tts/index.md)。

上一篇把「说」搬回了本地：Piper 与四家中文合成方案，听—想说这条线还差一半。
这一篇解另一半：「听」。用户对着麦克风说一句「帮我查 PostgreSQL 的逻辑复制机制」，
机器得先把它变成文字，才轮到 LLM 接手——这一步就是 ASR
（Automatic Speech Recognition，自动语音识别），通常叫语音输入或转写。

把「听」搬回本地的理由，和上一篇搬「说」的理由是同一批：
录音不出门的合规约束、按调用计费的成本账、断网环境照样能用。
起步文 §7.1 里那些排着关停时间线的云端转写模型，则是第四个理由——
**依赖云端接口，就要接受别人定的生命周期**，这句话在合成那边说过一遍了。

这一篇给你一张本地 ASR 选型地图，两条能直接跑通的最小部署路径，
最后把听（ASR）、想（LLM）、说（TTS）三件套拼成一个完整的本地语音助手。

这一篇假设你读过上一篇（知道 Piper 部署与链路拼接长什么样）、
知道流式与非流式的区别（进阶文讲过流语义）。不需要信号处理背景；
两条部署路径一条 CPU 就能跑，一条吃一块消费级 GPU。

---

## 一、ASR 与 TTS：同一条语音线的两个方向

| | ASR（语音识别） | TTS（语音合成） |
| --- | --- | --- |
| 方向 | 语音 → 文本 | 文本 → 语音 |
| 在链路里的位置 | LLM 的**上游**，替用户说话 | LLM 的**下游**，替机器说话 |
| 难点 | 说不准：口音、噪声、多音字、同音词 | 说得不自然：韵律、情感、音色 |
| 输出质量怎么量 | WER/CER（错字率，越低越好） | 听感（人耳评，没有统一数字） |
| 上篇的位置 | — | [本地语音合成](../local-tts/index.md) |

方向一换，工程问题全换。TTS 篇关心的音色、克隆、情感控制，在 ASR 这边
一个都不是重点；ASR 关心的是另外三件事：

- **标点与分段**。识别出的文本要喂给 LLM，「今天天气不错我们出去走走」和
  「今天天气不错，我们出去走走」是两种输入质量。所以 ASR 生态里专门有
  标点模型这一类目（第四节展开）；
- **专有名词**。「PostgreSQL」「vLLM」这类词，通用模型容易转成同音的错字。
  应对手段叫**热词**——把专有名词显式喂给识别器加权；
- **流式与否**。进阶文讲过文件语义与流语义的分别，在 ASR 这里落地成两条路线：
  **非流式**（整段音频进去，整段文字出来，准确率优先，适合录音转写）和
  **流式**（音频块边进、文字边出，延迟优先，适合边说边识别的实时输入）。
  这一对分野是 ASR 选型的第一个分叉，比选哪家更优先。

衡量口径先钉一句：ASR 的公开指标是 WER（英文词错率）/ CER（中文字错率），
但它们都是**特定测试集上的数字**，换到你的麦克风、你的行话、你的会议室，
数字会换一批。本篇引用的所有准确率与速度数字都是官方自报，
能帮你排除明显不适配的档位，不能替你做最终裁决。

---

## 二、选型地图：四家一张表

| 项目 | 定位 | 中文支持 | 硬件 | 许可 |
| --- | --- | --- | --- | --- |
| [Whisper](https://github.com/openai/whisper) | 多语言基准模型，六档规格 | 多语言识别（中文在列，中文为主的场景往下看 FunASR） | CPU 可跑（large 约需 10GB 显存），GPU 加速 | **MIT**（代码与模型权重都是） |
| [Faster-Whisper](https://github.com/SYSTRAN/faster-whisper) | Whisper 的高性能推理实现 | 同 Whisper | CPU/GPU，int8 量化进一步省显存 | **MIT** |
| [FunASR](https://github.com/modelscope/FunASR) | 中文工业级工具箱（Paraformer / SenseVoice / Fun-ASR-Nano） | 中文优先：方言、热词、标点、VAD、说话人分轨 | CPU/GPU 都有对应档 | 工具箱 **MIT**；**模型权重逐个看许可** |
| [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) | 端侧运行时（新一代 Kaldi） | 多个中文档（含方言），流式+非流式 | 从 Cortex A7 到 x86 服务器，含手机/NPU | **Apache-2.0** |

三句读表须知，跟合成那张表同一个规矩：

1. 表里的速度与准确率数字都是**各家自报**，口径互不相同，横向不构成排序；
2. 「中文支持」说的是**能力清单**（官方声明的语言与配套模型），
   不是听感结论——CER 要拿你自己的音频量；
3. 许可列最容易过期也最贵，上线前以仓库当天状态为准。
   这张表里唯一「代码和模型不同源」的是 FunASR，第四节专门说。

---

## 三、部署实录一：Whisper 家族，从原版到提速版

### 3.1 先跑原版，感受基线

OpenAI 的 [openai/whisper](https://github.com/openai/whisper) 是这一代
开源语音识别的起点：一个 Transformer 序列到序列模型，用多任务训练
同时覆盖多语言识别、语音翻译、语种识别——官方 README 的说法是
**一个模型替代了传统语音处理流程里的多个阶段**。代码与模型权重都是 MIT。

```bash
pip install -U openai-whisper
# 系统要有 ffmpeg（原版靠它读音频）
sudo apt install ffmpeg

whisper meeting.mp3 --model turbo
whisper japanese.wav --language Japanese --task translate
```

六档规格一张表（官方 README 原表，速度以 large 为 1 倍、显存为约数）：

| 规格 | 参数量 | 显存 | 相对速度 | 备注 |
| --- | --- | --- | --- | --- |
| tiny | 39M | ~1GB | ~10x | |
| base | 74M | ~1GB | ~7x | |
| small | 244M | ~2GB | ~4x | |
| medium | 769M | ~5GB | ~2x | |
| large | 1550M | ~10GB | 1x | |
| turbo | 809M | ~6GB | ~8x | large-v3 的提速版 |

turbo 那行有两个注脚，官方 README 都写了：它是 large-v3 的优化版，
速度接近 8 倍、精度损失极小；但**它没有为翻译任务训练**——
`--task translate` 在它身上会退回原语言，要翻译用 medium 或 large。
另外原版的转写按 **30 秒滑窗**推进，这是后面理解 faster-whisper 批量加速的背景。

### 3.2 换 faster-whisper：同样精度，更快更省

[SYSTRAN/faster-whisper](https://github.com/SYSTRAN/faster-whisper)
不是新模型，是 Whisper 的**推理引擎重实现**（基于 CTranslate2）：
官方口径同精度下最高快 4 倍、内存更省，CPU 和 GPU 都支持 int8 量化。

```bash
pip install faster-whisper
# 不需要系统 ffmpeg —— 音频解码用 PyAV，FFmpeg 库打包在包里
# GPU 跑需要 cuBLAS (CUDA 12) + cuDNN 9，Linux 上可以 pip 装：
pip install nvidia-cublas-cu12 nvidia-cudnn-cu12==9.*
```

```python
from faster_whisper import WhisperModel

model = WhisperModel("large-v3", device="cuda", compute_type="float16")
# 显存紧就换 int8：compute_type="int8_float16"（GPU）或 "int8"（CPU）

segments, info = model.transcribe("meeting.mp3", beam_size=5,
                                  vad_filter=True)
print(info.language, info.language_probability)
for seg in segments:
    print(f"[{seg.start:.1f}s -> {seg.end:.1f}s] {seg.text}")
```

这段代码里埋着 faster-whisper 文档特意警告的一个坑：**`segments`
是生成器**，`transcribe()` 返回时识别还没开始跑，迭代到它才开始——
想立刻跑完就 `list(segments)`。调试时发现「怎么瞬间就返回了」，
先想到这一条。

加速与省显存的量化账（官方基准：**13 分钟**音频、large-v2、
RTX 3070 Ti 8GB、CUDA 12.4）：

| 实现 | 精度 | 耗时 | 显存 |
| --- | --- | --- | --- |
| openai/whisper | fp16 | 2m23s | 4708MB |
| faster-whisper | fp16 | 1m03s | 4525MB |
| faster-whisper | int8 | 59s | 2926MB |
| faster-whisper（batch_size=8） | int8 | **16s** | 4500MB |

CPU 也有档：small 模型 int8 在 i7-12700K 八线程上转写同样的 13 分钟
用 1 分 42 秒——**比实时快约 7 倍**，意味着没有 GPU 的机器也能做
录音转写。注意这些基准的硬件口径都是官方环境，你的 3060 上要自己重测。

三个日常会用到的工程开关，都出自同一份 README：

- `vad_filter=True`：内置 Silero VAD 先把静音段剪掉再送识别
  （默认保守，只去掉超过 2 秒的静音）；
- `word_timestamps=True`：词级时间戳，做字幕对齐用；
- `BatchedInferencePipeline`：批量转写的即插即用封装
  （`batch_size=16`），批量模式下 VAD 默认开启。

### 3.3 中文场景给 Whisper 家族的定位

Whisper 家族的中文识别在列，但以「多语言通用」的姿态存在；
中文为主的产品（会议纪要、客服质检、语音输入法），下一步直接看
FunASR——那是按中文工业场景造的。你的中文音频到底该用哪边，
FunASR 官方文档给的建议值得照抄：**拿你自己的音频和硬件做基准再定**，
它甚至专门写了从 Whisper 迁移的评测示例。

---

## 四、部署实录二：中文优先——FunASR 全家桶

[modelscope/FunASR](https://github.com/modelscope/FunASR) 的自我定位是
「工业级语音识别工具箱」：离线、流式、端侧三种部署都管，
ASR、VAD、标点、说话人、情感、音频事件这些模型组成套件提供，
还有 OpenAI 兼容的服务形态。代码 MIT；**预训练权重单独授权**，
用哪个模型就看哪张模型卡——这是它和上面三家最不一样的地方。

### 4.1 三个识别模型先分清

| 模型 | 参数量 | 语言 | 一句话 |
| --- | --- | --- | --- |
| [Paraformer-zh](https://huggingface.co/funasr/paraformer-zh) | 220M | 中/英 | 中文转写主力，带时间戳；配流式版 Paraformer-zh-streaming |
| [SenseVoiceSmall](https://huggingface.co/FunAudioLLM/SenseVoiceSmall) | 234M | 中/英/日/韩/粤 | 转写之外带**情感与音频事件标签**，CPU 优先 |
| Fun-ASR-Nano | 800M | 中/英/日 + 中文方言 | 最新的 LLM 底座款，支持 vLLM 批量加速 |

工具箱里还有几个「配件」模型，正是中文场景的痛点所在：
ct-punc（标点恢复，290M）、fsmn-vad（VAD，0.4M）、cam++（说话人嵌入，7.2M）、
emotion2vec+large（情感识别，300M）。

### 4.2 五件套一次装好

```bash
pip install torch torchaudio
pip install funasr
```

AutoModel 把识别、VAD、标点、说话人**串成一次调用**，热词用
`hotword` 参数直接喂——这是 Faster-Whisper 没有现成对应物的能力：

```python
from funasr import AutoModel

model = AutoModel(model="paraformer-zh",
                  vad_model="fsmn-vad",
                  punc_model="ct-punc",
                  spk_model="cam++",
                  device="cuda")
result = model.generate(input="meeting.wav",
                        hotword="PostgreSQL 20 vLLM 20")
for seg in result[0]["sentence_info"]:
    print(f"[{seg['start']/1000:.1f}s] 说话人{seg['spk']}: {seg['sentence']}")
```

一段会议录音进去，出来的是**带时间戳、带标点、按说话人分轨**的文本——
会议纪要场景要的几乎就是这一行调用的直接产物。往下再接一步 LLM 摘要，
就是完整的转写流程（第六节拼链路时回到这里）。

### 4.3 流式识别：边说边出字

录音转写走上面的非流式；实时语音输入要走流式模型
Paraformer-zh-streaming，官方示例的核心结构：

```python
model = AutoModel(model="paraformer-zh-streaming", device="cuda")
chunk_size = [0, 10, 5]        # 官方示例配置，对应 600ms 音频块
chunk_stride = chunk_size[1] * 960   # 16kHz 下的块长
cache = {}                     # 跨块的会话状态，同一个会话要复用
res = model.generate(input=chunk, cache=cache,
                     chunk_size=chunk_size, is_final=False)
```

音频按 600 毫秒一块喂，`cache` 在块间保持会话状态，最后一块传
`is_final=True` 收口。麦克风采集进来的音频天然就是这个形状——
实时语音输入的服务端，主体就是「收音频块 → 循环调用 → 推文本增量」。

### 4.4 服务化：一条命令起 OpenAI 兼容接口

FunASR 自带一个 OpenAI 兼容的 HTTP 服务，这一条对架构的意义在第六节展开：

```bash
pip install funasr fastapi uvicorn python-multipart
funasr-server --host 127.0.0.1 --port 8000 --model sensevoice --device cpu
```

起的是 `/v1/audio/transcriptions` 端点——和云端转写 API 同构。
客户端代码不改，把 base_url 从云端换到本机，转写就从云端切到本地。

再往上的加速路径官方也都铺好了：批量场景用 vLLM 跑 Fun-ASR-Nano
（`AutoModelVLLM`），流式服务有现成 Docker 镜像，端侧还有 GGUF +
llama.cpp 的单文件运行时——官方口径其中文 CER 约为 whisper.cpp 的
三分之一（自报数字，听自己的音频为准）。

### 4.5 许可：工具箱和权重是两回事

FunASR 的 README 把这件事写在 License 节最前面：**仓库源码 MIT，
预训练模型权重单独授权**，部分模型卡指向 FunASR 模型开源协议。
选型时把它当成和 IndexTTS（上一篇的协议红线案例）同一类问题处理：
工具可以放心 fork，**上线的那个权重要看清那张卡**。

---

## 五、端侧档：sherpa-onnx，从手表到浏览器

前面三家都在「服务器」的语境里。[k2-fsa/sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)
（新一代 Kaldi 生态）的目标是另一头：**离线跑进设备**。
Apache-2.0，仓库描述一句话说全：语音识别、语音合成、说话人分轨、
语音增强、声源分离、VAD，全用 onnxruntime，不联网。

- **平台矩阵**是它的护城河：Android / iOS / HarmonyOS / WearOS /
  Windows / macOS / Linux / WebAssembly / 树莓派 / Jetson / RK3588，
  外加五种 NPU（瑞芯微、高通、昇腾等）；
- **12 种语言 API**（C++/C/Python/JS/Java/C#/Kotlin/Swift/Go/Dart/Rust/Pascal），
  你的客户端是什么语言，它就有什么壳；
- **流式与非流式都提供**：流式双语中英 zipformer、可以跑在 Cortex A7 上的
  14M 中文小模型、SenseVoice 的 ONNX 版（中英日韩粤 + 多种方言）都在
  官方预训练模型清单里；
- 和上一篇的连接点：它**也能跑 TTS**（Piper、Matcha、Kokoro 音色都在
  它的模型清单里）——端侧的「听」和「说」可以是同一个运行时。

什么时候选它：目标是 App、浏览器页面、开发板、车载设备——
推理发生在「没有 GPU、没有 Python 的地方」，sherpa-onnx 就是那一档的默认答案。

---

## 六、拼回完整链路：听—想—说三件套

本地 ASR 装好只是半截活。上一篇结尾留了一个 `speak` 工具；
这一篇补上 `listen`，整条回路闭合：

```
麦克风 ─▶ VAD ─▶ ASR ─▶ LLM ─▶ TTS ─▶ 扬声器
        有人说话吗  语音→文本   生成回答   文本→语音
```

### 6.1 一块 12GB 卡的分账

上一篇说过本地 GPU 栈（[L1 的部署实录](../../L1-dev-environment/gpu-stack-deployment/index.md)
按一台 12GB 消费级机器写过）。把 ASR 也摆进来，显存这样分：

| 组件 | 摆放 | 显存口径 | 依据 |
| --- | --- | --- | --- |
| ASR | **CPU**（faster-whisper small/medium int8） | 0（占内存约 1.5–2.3GB） | 官方 CPU 基准：13 分钟音频 1 分 42 秒，比实时快约 7 倍 |
| LLM | GPU（vLLM） | 12GB 的主体 | 留给它的越大越好，见 L1/L5 两篇 |
| TTS | CPU（Piper） | 0 | 上一篇的结论：Piper 的定位就是 CPU 出声 |

ASR 放 CPU 是这个分账的关键一步：语音输入的吞吐压力远小于 LLM
（人说话的速率有限），用 CPU 换 GPU 给 LLM，是这台机器上性价比最高的摆法。
真要挤上 GPU，faster-whisper int8 的 large-v3 也只占约 3GB（官方口径
2926MB），但那 3GB 从 vLLM 的上下文预算里扣。

### 6.2 三个服务，解耦着起

上一篇和这一篇各自都能跑通之后，建议按**三个独立服务**起：
ASR 服务（funasr-server 或 faster-whisper 套壳）、LLM 服务（vLLM）、
TTS 服务（Piper HTTP）。解耦的理由上一篇讲过一半（各自独立升级、
显存互不绑架），这里补上另一半——**接口的公共语言**：

- ASR 侧：funasr-server 起的就是 OpenAI 兼容的 `/v1/audio/transcriptions`；
  社区还有 speaches 这类基于 faster-whisper 的 OpenAI 兼容服务；
- LLM 侧：vLLM 本来就对外说 OpenAI 协议；
- TTS 侧：OpenAI 的 Speech API 接口形状简单（文本进、音频出），
  自己的服务照着这个形状封一层，客户端代码在云端与本地之间切换时**零改动**。

三个服务都说一种方言，才有「先用云端、随时切本地」的退路——
这正是 L8 前两篇反复出现的主题：接口会变，适配层是必需品。

### 6.3 场景三问，定完再选型

官方工具箱有十几个模型，选型别从模型开始，从这三个问题开始
（每问一个答案，候选就砍掉一多半）：

**一问：使用方式。**

| 你的形态 | 走哪条 |
| --- | --- |
| 录音文件转写（会议、播客、视频） | 非流式：faster-whisper（VAD + 批量） |
| 边说边出字（语音输入、打字助手） | 流式：Paraformer-zh-streaming / sherpa-onnx zipformer |
| 会议纪要要分说话人 | FunASR 五件套（cam++ 说话人 + ct-punc 标点） |
| 语音助手（听+想+说） | 三服务解耦，本节架构 |

**二问：识别语言。**

| 语音构成 | 优先 |
| --- | --- |
| 中文为主（含方言） | FunASR（Paraformer / SenseVoice / Fun-ASR-Nano） |
| 中英混说 | zipformer 双语模型 / SenseVoice |
| 英文为主、多语言杂 | Whisper 家族（.en 档或 turbo） |

**三问：部署形态。**

| 约束 | 形态 |
| --- | --- |
| 完全离线（合规/断网） | 本地三件套， sherpa-onnx 管端侧设备 |
| 录音不能出门，问答可以 | 本地 ASR + 云端 LLM——只把「听」拉下来 |
| 都可以上云 | 起步文 §7.1 的云端转写 API，本文作为迁移备胎 |

---

## 七、边界与小结

1. **方向先分清，形态再分叉。** ASR 是 LLM 的上游，选型第一刀切在
   「文件转写还是流式识别」——这一刀比选哪家都重要。
2. **录音转写：faster-whisper 起步。** 免 ffmpeg、int8 省显存、
   批量与 VAD 现成；中文为主的会议场景再上 FunASR 五件套
   （标点、说话人、热词是它独有的组合）。
3. **实时输入：选流式那批。** Paraformer-zh-streaming 或
   sherpa-onnx 的 zipformer；流式的会话状态要自己维护（`cache`），
   断线重连想清楚状态怎么带——进阶文讲过的教训在这里换个形式再出现。
4. **数字全是官方自报。** 基准硬件是 3070 Ti 和 i7-12700K，不是你的机器；
   FunASR 官方文档那句「用你自己的音频和硬件做基准」是唯一可信的评测方法。
5. **协议红线只有一条要特别记**：FunASR 的工具箱是 MIT，
   但模型权重逐卡授权——上线前看那张卡，别拿工具链的 MIT 外推。

到这里，L8 系列的语音三篇合上了：合成篇给了「说」，识别篇给了「听」，
中间的「想」是这个合集从 L1 讲到 L7 的全部内容。

`listen` + `speak` 两个工具挂进
[Agent、工具调用与推理服务](../../L5-agent-serving/agent-and-inference-serving/index.md)
的工具列表，语音就成了 Agent 的又一层接口。

一块机器怎么摆这三样，回
[本地 GPU 栈落地](../../L1-dev-environment/gpu-stack-deployment/index.md)
和 [硬件基线](../../L1-dev-environment/hardware-baseline/index.md) 先算账。

---

## 引用

本文涉及的许可证、模型规格、命令与性能数字，取自以下官方来源（核对时间：2026-12-18）：

| 事实 | 出处 |
| --- | --- |
| Whisper 定位（多任务覆盖多语言识别/翻译/语种识别，单模型替代传统流程多阶段）、代码与模型权重均为 MIT、`pip install -U openai-whisper` 与系统 ffmpeg 依赖、30 秒滑窗、CLI 用法、turbo 为 large-v3 提速版且未为翻译训练 | [openai/whisper — README](https://github.com/openai/whisper) |
| 六档模型表（39M/74M/244M/769M/1550M/809M，显存约数与相对速度） | 同上（Available models and languages 表） |
| faster-whisper 为 CTranslate2 重实现、同精度最高快 4 倍、CPU/GPU int8 量化、`pip install faster-whisper`、PyAV 打包 FFmpeg 免系统安装、GPU 需 cuBLAS (CUDA 12) + cuDNN 9 及 pip 安装方式、`segments` 为生成器（文档原话警告）、`vad_filter`（Silero，默认只去 >2s 静音）、`word_timestamps`、`BatchedInferencePipeline` 与批量默认开 VAD、distil-whisper 兼容、模型自动从 HuggingFace 拉取 | [SYSTRAN/faster-whisper — README](https://github.com/SYSTRAN/faster-whisper) |
| faster-whisper 基准（13 分钟音频、large-v2、RTX 3070 Ti 8GB：openai/whisper fp16 2m23s/4708MB，faster-whisper fp16 1m03s/4525MB、int8 59s/2926MB、batch 8 int8 16s；small CPU i7-12700K int8 1m42s/1477MB） | 同上（Benchmark 节） |
| faster-whisper 许可 MIT | GitHub API 仓库 license 字段 |
| FunASR 定位（工业级工具箱：离线/流式/端侧；ASR·VAD·标点·说话人·情感事件·OpenAI 兼容服务）、工具箱 MIT 而预训练权重单独授权（部分指向 FunASR 模型开源协议）、`pip install funasr` 与 Python ≥3.8、AutoModel 五件套示例（paraformer-zh + fsmn-vad + ct-punc + cam++）、`hotword` 热词参数、sentence_info 输出（时间戳/说话人） | [modelscope/FunASR — README](https://github.com/modelscope/FunASR) |
| 模型动物园（Paraformer-zh 220M 带时间戳、SenseVoiceSmall 234M 中英日韩粤 + 情感 + 音频事件、Fun-ASR-Nano 800M 中英日 + 方言支持 vLLM、ct-punc 290M、fsmn-vad 0.4M、cam++ 7.2M、emotion2vec+large 300M） | 同上（Model Zoo 表） |
| 流式示例（paraformer-zh-streaming、chunk_size [0,10,5] 对应 600ms 块、`cache` 跨块状态、`is_final` 收口、16kHz） | 同上（Usage — Streaming 节） |
| `funasr-server` 起 OpenAI 兼容服务（`--host/--port/--model/--device`、`/v1/audio/transcriptions` 端点）、vLLM 批量（AutoModelVLLM）、GGUF + llama.cpp 端侧单文件（中文 CER 约为 whisper.cpp 的三分之一，官方自报）、流式 Docker 镜像、「用你自己的音频和硬件做基准」建议 | 同上（Deploy 节） |
| sherpa-onnx 定位与范围（新一代 Kaldi、onnxruntime 离线：识别/合成/说话人/VAD/增强/分离）、Apache-2.0、平台矩阵（Android/iOS/HarmonyOS/WearOS/桌面/WebAssembly/树莓派/Jetson/RK3588 与五种 NPU）、12 种语言 API、流式与非流式模型清单（zipformer 双语、Cortex A7 可跑的 14M 中文档、SenseVoice ONNX 版含方言）、TTS 模型清单含 Piper/Matcha/Kokoro | [k2-fsa/sherpa-onnx — README](https://github.com/k2-fsa/sherpa-onnx)、GitHub API 仓库 license 字段与仓库描述 |
| speaches 为基于 faster-whisper 的 OpenAI 兼容服务 | [SYSTRAN/faster-whisper — README](https://github.com/SYSTRAN/faster-whisper)（Community integrations 节） |
| Piper 部署与 CPU 定位、链路拼接与服务解耦的上下文（本文转述；核对时间 2026-12-17） | 站内 [本地语音合成](../local-tts/index.md) |
| 云端转写模型与关停时间线、`gpt-transcribe` 与 `whisper-1` 的取舍（本文转述；原文核对时间 2026-12-01） | 站内 [多模态输入](../multimodal-input/index.md) §7.1 及其所引 OpenAI 官方文档 |

> 注：三处边界说清楚——
> ① 本篇所有基准数字的硬件口径（RTX 3070 Ti、i7-12700K、A100）与读者自己的机器
> 不同，换算出的「比实时快 N 倍」仅供量级判断，选型前用自己麦克风与语料重测；
> ② FunASR 的模型权重许可逐卡独立，本文只核对了工具箱的 MIT 与「权重单独授权」
> 这一声明，未逐张核过每张模型卡；
> ③ 转写他人录音前先确认授权，会议录音的告知义务按所在场景的合规要求执行——
> 这是工程与合规常识，上述官方文档均无对应条款。
