---
description: "图像、PDF、音频怎么送进模型？这一篇把两家的多模态输入协议逐字段对齐：image_url 在两个 API 里形状不同、base64 前缀各家习惯不同、图像 token 有两套算法、PDF 有视觉与文本两条路线、引用与音频的边界在哪。"
---
# 多模态输入：图像、文档与音频怎么送进模型

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 起步文。把多模态输入按「送什么」拆成图像、文档、音频三段，逐字段对齐 OpenAI 与 Anthropic 的官方协议：两个 API 里 `image_url` 形状不同、base64 前缀各家习惯不同、图像 token 有 patch 与 28 像素栅格两套算法、PDF 走视觉路线还是文本路线、citations 的适用范围，以及 Anthropic 根本不收音频这件事。文中所有字段名、默认值、上限与示例数字取自官方文档（核对时间 2026-12-01），未实测的性能一概不写。 | 2026-12-01 |

> 本文是「大模型开发」合集 L8 系列的起步文。进阶文见
> [实时交互与语音：Realtime API 与流式音频](../realtime-and-voice/index.md)。

前面七个阶段讲的都是**文本**。但真实产品里，用户发的是截图、发票、录音，
Agent 要读的是 PDF、表格、界面截图。

多模态输入看起来是「把文件传上去」，实际上是**三套完全不同的协议**：

| 输入 | 送什么 | 代价怎么算 | 最容易写错的地方 |
| --- | --- | --- | --- |
| **图像** | URL 或 base64 | 按像素栅格算 token | `image_url` 在两个 API 里形状不一样 |
| **文档** | PDF / 纯文本 | 视觉路线与文本路线差一个数量级 | base64 前缀各家习惯不同 |
| **音频** | 文件上传 | 转写 / 合成两条链路 | Anthropic 根本不收音频 |

这一篇按这三段讲。读完你应该能：

1. 把一张图正确地送进 OpenAI 和 Anthropic，且不被 400 打回；
2. 算出一次多模态请求大概要花多少 token；
3. 知道 PDF 该走哪条路线、引用该怎么标；
4. 知道音频在两家分别是干什么的。

---

## 一、地图：三条路，三个不同的「送」

先把两家的能力边界摆平。这一节的结论很硬，后面的细节都是它的展开。

| | OpenAI | Anthropic |
| --- | --- | --- |
| **图像输入** | 支持 | 支持 |
| **文档（PDF）** | 支持 | 支持 |
| **音频输入** | 支持（转写 / 实时） | **不支持** |
| **音频输出** | 支持（Speech API / Realtime） | **不支持** |

Anthropic 不支持音频不是「还没做」，是**产品边界**。官方模型总览里只列了文本和图像两种模态，
消息 API 的 `ContentBlockParam` 里没有任何音频块；即使走 OpenAI 兼容层传 `input_audio`
或 `file` 内容部分，接口会直接返回 **400**。

> 结论：**要做语音，走 OpenAI 那条线。** 别指望「我用一个抽象层同时接两家」——
> 多模态输入这层可以抽象，音频这层不能。

---

## 二、图像：两个 API，两种形状

这是多模态接入第一大坑，而且几乎人人踩过。

### 2.1 `image_url` 的两种形状

**Chat Completions** 里，`image_url` 是一个**对象**：

```json
{
  "role": "user",
  "content": [
    {
      "type": "image_url",
      "image_url": {
        "url": "https://example.com/photo.png",
        "detail": "high"
      }
    },
    {
      "type": "text",
      "text": "这张图里有什么？"
    }
  ]
}
```

**Responses** 里，`image_url` 是一个**字符串**：

```json
{
  "model": "gpt-5.2",
  "input": [
    {
      "role": "user",
      "content": [
        {
          "type": "input_image",
          "image_url": "https://example.com/photo.png"
        },
        {
          "type": "input_text",
          "text": "这张图里有什么？"
        }
      ]
    }
  ]
}
```

**写错了就是 400**，错误信息通常只说「invalid type」之类的泛化描述，不告诉你哪个字段形状不对。
新手最常见的自检方式：把 `image_url` 的对象形态直接抄到 Responses 里，或者反过来。

### 2.2 base64：谁带 `data:` 前缀，谁不带

这是第二个高频坑。

| | OpenAI | Anthropic |
| --- | --- | --- |
| 形态 | `data:image/png;base64,<数据>` | **裸 base64，不带 `data:` 前缀** |
| 媒体类型在哪 | 前缀里（`image/png`） | 单独的 `media_type` 字段 |

Anthropic 的图片块长这样：

```json
{
  "type": "image",
  "source": {
    "type": "base64",
    "media_type": "image/png",
    "data": "iVBORw0KGgoAAAANSUhEUg..."
  }
}
```

三个容易写错的细节：

1. **`media_type` 用 snake_case**，不是 `mediaType`；
2. **`data` 是纯 base64**，如果你把 OpenAI 那种 `data:image/png;base64,` 整串塞进去，会被当成非法 base64；
3. **`media_type` 恰好只有 4 个合法值**：`image/jpeg`、`image/png`、`image/gif`、`image/webp`。

顺带一条行为细节：**GIF 只取第一帧**。别指望模型逐帧看动图。

### 2.3 `detail`：4 个值，不是 3 个

OpenAI 侧的 `detail` 有 4 个取值：

| 值 | 含义 |
| --- | --- |
| `auto` | 由模型自己决定。**实际行为随模型不同**，不要假设它是固定的 |
| `low` | 低分辨率 |
| `high` | 高分辨率 |
| `original` | 保留原始分辨率，**按模型可用** |

`original` 的可用性是**按模型**的：`gpt-5.4` 及更新的 `gpt-5.6-*` / `gpt-6-astra` 支持，
而 `gpt-5.2`、`gpt-4.1-mini` **不支持**。给不支持的模型传 `original`，行为不是报错，
而是回落——所以别把它当成「保证行为」的开关。

**Anthropic 没有 `detail` 参数。** 这是最容易照抄出错的地方。Anthropic 的对应机制是两条：

1. **模型分辨率档**：模型自己分 Standard 与 High-resolution 档；
2. **`transformations.oversized_image`**：只有两个取值 —— `"downsize"`（**默认**，超大图自动缩小）
   与 `"error"`（超大图直接报错）。

```json
{
  "type": "image",
  "source": {
    "type": "base64",
    "media_type": "image/png",
    "data": "iVBORw0KGgoAAAANSUhEUg..."
  },
  "transformations": {
    "oversized_image": "downsize"
  }
}
```

默认是 `downsize`，所以**一张巨大的图通常不会失败，而是会被悄悄缩小**——
这更危险，因为你以为模型看的是原图。

### 2.4 三种 source，两种文档五种

Anthropic 的 `source` 类型，图像有 3 种：

| `source.type` | 字段 |
| --- | --- |
| `base64` | `media_type` + `data` |
| `url` | `url` |
| `file` | `file_id` |

而**文档（PDF）**有 5 种：

| `source.type` | 说明 |
| --- | --- |
| `base64` | 文档字节的 base64 |
| `text` | 直接给纯文本 |
| `content` | 给已经抽好的内容块 |
| `url` | 公网可访问的 PDF 地址 |
| `file` | 走 Files API 上传后的 `file_id` |

**图像不能走 `text` / `content`，文档可以。** 这两条列表别互相套用。

---

## 三、图像的 token 账：两套完全不同的算法

知道 token 怎么算，才能在请求前就把预算算出来。两家的算法**完全不同**。

### 3.1 OpenAI：patch 栅格

OpenAI 的图像 token 按 **32 像素**为一格（patch）：

```
patch_count = ceil(width / 32) × ceil(height / 32)
```

算出来的 patch 数**超过模型预算**时，先按下面这个系数把图缩小：

```
shrink_factor = sqrt((32² × patch_budget) / (width × height))
```

缩放后再乘**模型倍率**，向上取整得到最终 token 数。

模型倍率表：

| 模型 | 倍率 |
| --- | --- |
| `gpt-6-astra`、`gpt-5.6-*`、`gpt-5.5`、`gpt-5.4*`、`gpt-5.2` | **1.2** |
| `gpt-4.1-mini` | **1.62** |

官方的两个示例：

| 图像 | 模型 / detail | token |
| --- | --- | --- |
| 1024×1024 | `gpt-6-astra` / high | **1229** |
| 2048×2048（先缩到 1600×1600） | `gpt-6-astra` / high | **3000** |

> 注意这两个数字**不等于** `ceil(1024/32)² × 1.2 = 1229` 这种简单算法——
> 中间还有低分辨率基线 token、缩放规则等。**要精确预估，请用官方文档给的计算器或直接读响应里的 usage。**

老一代模型走的是 **tile** 制，公式完全不同：

| 模型 | 公式 |
| --- | --- |
| `gpt-4o`、`gpt-4.1` | `85 + 170 / tile` |
| `gpt-5.1` | `70 + 140 / tile` |
| `gpt-4o-mini` | `2833 + 5667 / tile`（`low` 只算 base） |

**这一节最实用的结论**：换模型时，图像成本会变，而且**不是线性地变**。
倍率从 1.2 到 1.62 是 35% 的差别，但换算法（patch → tile）可能是几倍的差别。
做成本模型时，图像要单独一行，不能并进「平均每 token 成本」里。

### 3.2 Anthropic：28 像素栅格

Anthropic 的算法简单得多：

```
vision_tokens = ceil(width / 28) × ceil(height / 28)
```

但它有**两个档**，档位由模型决定：

| 档 | 最长边上限 | 视觉 token 上限 |
| --- | --- | --- |
| **Standard** | **1568 px** | **1568** |
| **High-resolution**（Claude 4.7+） | **2576 px** | **4784** |

官方示例：

| 图像 | 处理 | 视觉 token |
| --- | --- | --- |
| 1000×1000 | Standard | **1296** |
| 1920×1080 | Standard（降为 1456×819） | **1560** |
| 1920×1080 | High-resolution | **2691** |

> `ceil(1000/28) = 36`，`36 × 36 = 1296`——这个能对上。
> 1920×1080 在 Standard 档先被缩到 1456×819，再算 `ceil(1456/28) × ceil(819/28) = 52 × 30 = 1560`。
> **缩放发生在算 token 之前**，这就是为什么它不等于直接拿原图算。

### 3.3 两套算法放一起看

| | OpenAI | Anthropic |
| --- | --- | --- |
| 栅格 | 32 px | 28 px |
| 是否有缩放 | 超预算时按 `shrink_factor` 缩 | 按档位先缩到最长边上限 |
| 是否有倍率 | 有（1.2 / 1.62 等） | 无 |
| 上限表达 | 每图 patch ≤ 30,000 | Standard 1568 / High-res 4784 token |

**为什么这个区别重要**：Anthropic 的 28 栅格比 OpenAI 的 32 栅格**更细**，
同样的图在 Anthropic 侧的视觉 token 更多（约 `(32/28)² ≈ 1.31` 倍）。
跨家对比成本时，这一点经常被忽略。

---

## 四、限额：先看能不能送进去，再谈效果

限额分两层：**单次请求的限制**和**尺寸的限制**。前者决定你会不会收到 4xx，后者决定效果会不会打折。

### 4.1 Anthropic

| 项目 | 限制 |
| --- | --- |
| 单图体积 | **10 MB**（base64 编码**之后**）；Bedrock 上是 **5 MB** |
| 单图边长 | **8000 × 8000 px** |
| 请求体大小 | **128 MB**（一方 API）；Bedrock **20 MB** / GCP **30 MB** / 其他云 **32 MB** |
| 单请求图片数 | **3 档**：claude.ai 上 **20** / 200k 上下文模型 **100** / 其他 **600** |
| PDF 页数 | 每请求 **≤ 600 页**；但**上下文 < 1M token 的模型只有 100 页** |
| Files 单文件 | **500 MB** |
| Files 单组织总量 | **1 TB** |

两条容易漏的：

- **图片数超过 20 张时，尺寸上限更严。** 官方建议要么每边 ≤ 3000 px，要么总数 ≤ 20。
- **「重发历史」和「tool_result 里带的图片」都计入图片数。**
  多轮对话里每轮回传历史图，图片数会悄悄累积——第 3 轮就可能撞上限。

### 4.2 OpenAI

| 项目 | 限制 |
| --- | --- |
| 图像 payload | **≤ 512 MB / 请求** |
| 单请求图片数 | **≤ 1500 张 / 请求** |
| 单图 patch 数 | **≤ 30,000** |
| 文件输入 | 每个文件 **< 50 MB**，**同一请求合计 50 MB** |

限流宽得多，但**文件输入那条 50 MB 合计线**是最容易撞的：一次传 3 个 20 MB 的 PDF 就超了。

### 4.3 通用做法（官方文档未明确，属于工程实践）

以下几点在官方文档里**没有明确写出**，属于通用防御做法，按工程惯例处理：

- **图片 URL 必须能被公网访问**。而且如果你接受用户提供 URL，**必须防 SSRF**——
  这是你自己后端的漏洞，不是 provider 的问题。
- **base64 会让体积膨胀约 4/3**。官方没给这个系数，但你自己算传输开销时按它估。
- **别在 URL 里塞凭证**。URL 会进日志、进缓存、进第三方日志。

---

## 五、文档：PDF 的两条路线

PDF 的关键决策只有一个：**走视觉路线，还是走文本路线。**

| | 视觉路线 | 文本路线 |
| --- | --- | --- |
| 做法 | 把 PDF 的**页面图**交给模型看 | 先把 PDF **抽成文本**，再把文本交给模型 |
| 图表保真度 | 高 | **丢失**（除非先转成图片） |
| token 成本 | 每页一张图 + 每页文本 | 只有文本 |
| 适合 | 扫描件、带图表的报告、版式敏感 | 纯文字合同、代码导出、说明书 |

### 5.1 Anthropic 的 PDF 机制

**Anthropic 每页 PDF 会同时给模型两样东西：这一页的页面图 + 这一页的文本。**

官方给的量级：

```
每页文本 ≈ 1,500 – 3,000 tokens
每页页面图 ≤ 1,568 视觉 token
```

也就是说，一页 PDF 大约 **3000 – 4600 token**。60 页就是 18 万到 27 万 token——**页数是 PDF 的成本主变量**。

### 5.2 OpenAI 的 PDF 机制

OpenAI **同时抽取文本和页面图**（页面图需要**视觉模型**才能处理）。

关键差异：**非 PDF 文件只抽文本，不抽嵌图**。所以：

> 想保住图表和版式保真度，**先把文件转成 PDF**，再送进模型。

这条规则解释了为什么很多「文档问答」效果不好：用户传了个 `.docx`，里面精心排版的图表被丢掉了。

### 5.3 PDF 的 source 五种选择

前面列过，落到实践上：

| 场景 | 用哪种 |
| --- | --- |
| 本地文件，要长期复用 | 先 `Files` 上传拿 `file_id`，用 `source.type = "file"` |
| 公网 PDF | `source.type = "url"` |
| 一次性的小文件 | `source.type = "base64"` |
| 已经有纯文本 | `source.type = "text"` |
| 已经有结构化内容块 | `source.type = "content"` |

`file` 走 Files API 的好处是**同一份文件可以反复引用，不用每次重传**——
这在多轮对话里省流量的效果非常明显。

---

## 六、引用：citations 有明确的适用边界

引用不是「给个开关就有」，它有一堆限制，逐条记：

| 限制 | 内容 |
| --- | --- |
| **逐文档开启** | citations 是**按 document** 打开的，**不能混用**——不能一部分开一部分不开 |
| **只引用文本** | **不能引用图片** |
| **与结构化输出不兼容** | 同时用 citations 和 structured outputs 会得到 **400** |
| **不计入 token** | `cited_text` 不计输出 token；把引用带回去也**不计**输入 token |

三种定位类型：

| 场景 | 定位字段 |
| --- | --- |
| PDF | `page_location`（**1-indexed**，`end` 是**开区间**） |
| 纯文本 | `char_location` |
| 自定义内容 | `content_block_location` |

`end` 是开区间这一点容易写错——如果你的引用区间是第 3 到第 5 个字符，`end` 指的是「**之后**的那个位置」，不是闭区间。

还有一组字段位置容易搞混。在 Anthropic 的文档块里：

```json
{
  "type": "document",
  "source": { "type": "text", "media_type": "text/plain", "data": "..." },
  "title": "季度报告",
  "context": "这是财务部分的补充材料",
  "citations": { "enabled": true }
}
```

`title`、`context`、`citations` 是**document block 的同级字段**，
**不是 `source` 的子字段**。把它们塞进 `source` 里会被拒。

`title` 的上限是 **500 字符**。

---

## 七、音频：转写、合成，以及一条关停时间线

音频这块两家分工完全不同，按「输入」和「输出」分开看。

### 7.1 输入：语音转文本

**OpenAI 侧**的当前状态（**这条时间线要盯**）：

| 模型 | 状态 |
| --- | --- |
| `gpt-transcribe` | **当前模型** |
| `gpt-4o-transcribe` | **2027-02-26 关停** |
| `gpt-4o-mini-transcribe` | **2027-02-26 关停** |
| `whisper-1` | **2027-02-26 关停** |
| `gpt-4o-transcribe-diarize` | **2027-02-26 关停** |
| `/v1/audio/translations` 端点 | **2027-02-26 关停** |

硬限制：

- 文件 **≤ 25 MB**；
- 格式：`flac` `mp3` `mp4` `mpeg` `mpga` `m4a` `ogg` `wav` `webm`；
- **官方没有给音频时长上限**，只说按 25 MB 分块，且**不要从句中切**。

最后一条是实操里最容易做错的地方：**分块要按句子边界切，不能按固定字节切**。
按固定字节切会把一句话劈成两半，两半分别转写后语义都不完整。

两个参数别搞混：

| 参数 | 用在 |
| --- | --- |
| `language`（单数） | 旧模型的单语种指定 |
| `languages`（复数，数组） | `gpt-transcribe` 的多语种列表 |

**两者不能同时发。** 看到 `language` 和 `languages` 一起出现，是自己写错了。

`timestamp_granularities[]` 只有 **`whisper-1`** 支持——而 `whisper-1` 2027-02-26 关停。
所以依赖这个参数的方案需要提前做迁移。

**Anthropic 侧：没有音频输入。** 前面说过，这里再钉一次——官方模型总览只列文本 + 图像，
`ContentBlockParam` 无音频块，OpenAI 兼容层传 `input_audio` / `file` 内容部分返回 **400**。

### 7.2 输出：文本转语音

| 模型 | 状态 |
| --- | --- |
| `gpt-4o-mini-tts` | **2027-01-06 关停** |
| `tts-1`、`tts-1-hd` | **2027-01-06 关停** |
| `gpt-realtime-2.1-mini` | 官方给的迁移目标——**但它不支持 `/v1/audio/speech`** |

最后那行是个陷阱：**迁移目标不支持 Speech API**。
也就是说，从 `tts-1` 迁走之后，走 Speech API 这条路需要改设计，
或者转到 Realtime 走另一套（见进阶文 [实时交互与语音](../realtime-and-voice/index.md)）。

输出格式：

| 格式 | 说明 |
| --- | --- |
| `mp3` | **默认** |
| `opus` | |
| `aac` | |
| `flac` | |
| `wav` | |
| `pcm` | **24 kHz、16-bit、signed little-endian 原始采样** |

`pcm` 那行值得单独记：**裸采样，没有文件头**。要播要自己包一层 WAV 头，
要传要自己算字节数（`采样率 × 采样数 × 2`）。

音色（voice）也要注意区分：

- **Speech API 有 13 个音色**，官方推荐 `marin` 和 `cedar`；
- **Realtime 的音色集合不同**——**没有 `nova`、`onyx`、`fable`**。

跨接口复用音色 ID 会踩坑。

---

## 八、一份操作清单

送一份图或文档进模型之前，按这张表过一遍：

**OpenAI 侧**

- [ ] 用 Responses 就用**字符串** `image_url`，用 Chat Completions 就用**对象** `image_url`
- [ ] `detail` 只用 `auto` / `low` / `high` / `original`，且 `original` 先确认模型支持
- [ ] 算 token 用 **32 像素 patch + 倍率**，别用老模型的 tile 公式
- [ ] 文件输入注意**同请求合计 50 MB** 这条线
- [ ] 音频用 `gpt-transcribe`，别用 `whisper-1`（已排关停时间线）

**Anthropic 侧**

- [ ] base64 **不带 `data:` 前缀**，`media_type` 用 snake_case 且只取那 4 个值
- [ ] 图片 `source` 只能 `base64` / `url` / `file`；文档才有 5 种
- [ ] `title` / `context` / `citations` 放在 **document block 同级**，不是 `source` 里
- [ ] 想要原图不缩小就显式设 `oversized_image: "error"`，别吃默认的 `downsize`
- [ ] 图片数过 20 张时，收紧每边尺寸；多轮对话注意**历史图也计数**
- [ ] PDF 页数按 600 页上限算，但 **< 1M 上下文的模型只有 100 页**
- [ ] citations 与 structured outputs **二选一**

**通用**

- [ ] 用户给的 URL **做 SSRF 防护**
- [ ] 音频分块**按句子切**，不按字节切
- [ ] 预估成本时图像**单独一行**，不并进平均 token 成本

---

## 九、边界与小结

三句话收口：

1. **多模态输入的难点不是「怎么传」，是「形状对不对、代价算不算得清」。**
   形状错了是 400（好查），代价算错了是账单（难查）。所以第 2 节和第 3 节才是重点。

2. **文档的问题最终会落到「视觉路线还是文本路线」这一个决策上。**
   需要图表保真就转 PDF 走视觉，代价是每页 3000–4600 token；
   纯文字需求走文本路线，别为不需要的图付视觉的钱。

3. **音频是 OpenAI 的地盘。** Anthropic 侧没有这个模态，别在抽象层里假装它有——
   遇到音频需求直接分流到 OpenAI。

还有三件事这一篇没展开，因为它们各自都够写一篇：

- **实时语音**（Realtime API、WebSocket、WebRTC、SIP）——见 [实时交互与语音](../realtime-and-voice/index.md)；
- **Agent 读图之后怎么调工具**（多模态 + tool use 的组合）——见
  [Agent、工具调用与推理服务](../../L5-agent-serving/agent-and-inference-serving/index.md)；
- **上下文预算怎么分配**（图像和文本抢同一份窗口）——见
  [提示词与上下文工程](../../L3-prompt-context/prompt-and-context-engineering/index.md)。

---

## 引用

本文涉及的字段名、默认值、上限与示例数字，取自以下官方文档（核对时间：2026-12-01）：

| 事实 | 出处 |
| --- | --- |
| `image_url` 在 Chat Completions 是对象、在 Responses 是字符串 | [OpenAI — Images and vision](https://developers.openai.com/api/docs/guides/images-vision.md) |
| `detail` 的 4 个取值、`original` 的模型可用性、`auto` 行为随模型不同 | 同上 |
| 图像 token 计算（patch 数、`shrink_factor`、模型倍率 1.2 / 1.62）、官方示例数字 | 同上 |
| 老模型 tile 制公式（`gpt-4o` / `gpt-4.1` / `gpt-5.1` / `gpt-4o-mini`） | 同上 |
| 图像 payload 512 MB、1500 张、单图 30,000 patch、文件输入 50 MB 合计 | [OpenAI — File inputs](https://developers.openai.com/api/docs/guides/file-inputs.md) |
| 转写模型与 2027-02-26 关停清单、文件 25 MB 与格式、`language` vs `languages`、`timestamp_granularities` 仅 `whisper-1` | [OpenAI — Speech to text](https://developers.openai.com/api/docs/guides/speech-to-text.md) |
| TTS 模型 2027-01-06 关停、迁移目标不支持 Speech API、输出格式与 PCM 参数、Speech 与 Realtime 音色集合不同 | [OpenAI — Text to speech](https://developers.openai.com/api/docs/guides/text-to-speech.md) |
| 视觉 token = `ceil(w/28) × ceil(h/28)`、Standard 1568 / High-resolution 2576 与 4784 上限、官方示例 | [Anthropic — Vision](https://platform.claude.com/docs/en/build-with-claude/vision.md) |
| `media_type` 的 4 个值、GIF 只取第一帧、base64 不带 `data:` 前缀、`source` 三种 | 同上 |
| `oversized_image`（`downsize` 默认 / `error`）、Anthropic 无 `detail` 参数 | 同上 |
| PDF 每页 1,500–3,000 文本 token + ≤ 1,568 视觉 token、每请求 600 页（< 1M 上下文模型 100 页） | [Anthropic — PDF support](https://platform.claude.com/docs/en/build-with-claude/pdf-support.md) |
| 文档 source 五种、`title`（≤ 500 字符）/ `context` / `citations` 为 block 同级字段 | [Anthropic — Messages API](https://platform.claude.com/docs/en/api/messages.md) |
| citations 逐文档开启、只引用文本、与结构化输出不兼容、三种定位类型、`cited_text` 不计 token | [Anthropic — Citations](https://platform.claude.com/docs/en/build-with-claude/citations.md) |
| 单图 10 MB、边长 8000×8000、请求体 128 MB（Bedrock 20 / GCP 30 / 其他 32 MB）、图片数三档、> 20 张时尺寸更严、历史图与 tool_result 图片计入 | [Anthropic — Overview](https://platform.claude.com/docs/en/api/overview.md) |
| Files 单文件 500 MB、单组织 1 TB | [Anthropic — Files](https://platform.claude.com/docs/en/build-with-claude/files.md) |
| Anthropic 仅文本 + 图像两种模态、无音频块、兼容层传 `input_audio` / `file` 返回 400 | [Anthropic — Models overview](https://platform.claude.com/docs/en/about-claude/models/overview.md) |

> 注：文中「图片 URL 必须公网可达」「base64 膨胀约 4/3」「音频需按句切分」
> 三条属于**通用工程做法**，官方文档未给出对应数字或条款，请按自己后端的实际情况落地。
