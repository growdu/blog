---
description: "语音对话怎么做？这一篇讲实时交互的三条传输（WebSocket / WebRTC / SIP）、Realtime 的会话与密钥机制、会话上限与重连的现实、以及 Anthropic 为何不做语音。"
---
# 实时交互与语音：Realtime API 与流式音频

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 进阶文。讲把「文字流式」升级成「语音实时」的工程细节：三种传输方式各自适合什么、浏览器端 ephemeral client secret 怎么签发、60 分钟会话上限对产品设计意味着什么、重连为什么官方不给你 resume API、以及 Realtime 与 GPT-Live 两套事件名不通用带来的迁移坑。文中所有模型名、端点、参数与默认值取自官方文档（核对时间 2026-12-01），未实测的延迟数字一概不写。 | 2026-12-01 |

> 本文是「大模型开发」合集 L8 系列的进阶文。起步文见
> [多模态输入：图像、文档与音频怎么送进模型](./multimodal-input/index.md)。

上一篇讲的是**把内容送进去**。这一篇讲**实时**。

「实时」这个词在工程上很含混。它至少指三件不同的事：

| 层次 | 含义 | 典型场景 |
| --- | --- | --- |
| **低延迟首字** | 文本流式，token 一个个蹦 | 聊天界面 |
| **低延迟音频** | 音频块连续播放，不必等整段生成 | 语音播报、TTS |
| **双向实时** | 用户说话时模型能打断、能回应 | 语音助手、客服 |

**第三层才是「实时交互」**，也是这一篇的主角。它难在哪里？

不在音频编码（那是ffmpeg的事）。难在**生命周期管理**：连接要建、密钥要签发、
会话语义要保持、断线要恢复、超时要处理。这跟文本流式的「一发一收」是两种模型。

---

## 一、地图：先把四件事分清

OpenAI 这条线上有**四样**东西，很容易混：

| | 是什么 | 干什么 |
| --- | --- | --- |
| **Realtime API** | 一套双向实时接口 | 语音对话、低延迟交互 |
| **Realtime 模型** | `gpt-realtime-2.1` | 跑在上面的模型 |
| **GPT-Live** | 另一套接口（`gpt-live-1.1`） | 官方现在把**新**语音应用指向它 |
| **Speech API** | 一发一收的合成接口 | 只做 TTS，不做对话 |

**GPT-Live 是最容易漏掉的一项。** 官方文档现在明确把**新的语音应用指向 GPT-Live**
（`gpt-live-1.1`），而不是 Realtime。但它们的**事件名不通用**——这是本篇最大的坑，
第八节展开。

先看 Realtime 本体。

---

## 二、三种传输：WebSocket、WebRTC、SIP

Realtime 支持三条连接路径：

| 传输 | 端点 | 谁发起 | 适合 |
| --- | --- | --- | --- |
| **WebSocket** | `wss://api.openai.com/v1/realtime?model=...` | 你的服务端 | 服务端对服务端、中转 |
| **WebRTC** | `POST /v1/realtime/calls` | 浏览器直接连 | **浏览器端语音对话**（首选） |
| **SIP** | SIP 中继 | 电话侧 | 电话接入 |

### 2.1 浏览器端：为什么是 WebRTC

浏览器直连 WebRTC 的原因很实际：**音频采集和播放是浏览器原生能力**，
不需要你把麦克风数据录成 WAV 再传到服务器。

用 WebRTC 时，浏览器端要连的是 **`POST /v1/realtime/calls`**——
注意这是个 **POST**，不是 WebSocket 握手。

### 2.2 服务端：用 WebSocket

服务端场景（你的后端要跟模型保持一条长期双向连接）用 WebSocket：
`wss://api.openai.com/v1/realtime?model=...`。

模型名放在 **query string** 里，不是 body 里。

### 2.3 SIP：电话场景

需要接 PSTN 电话时走 SIP。这一条对你的架构影响很大——
它意味着你的系统里多了一个「电话」入口，事件模型和 WebRTC 不完全一样。

### 2.4 选型表

| 你的场景 | 选 |
| --- | --- |
| 网页里的语音助手 | **WebRTC** |
| 服务端做 TTS 对话中转 | **WebSocket** |
| 电话客服 | **SIP** |
| 只要「文字转语音播放」，不需要对话 | **Speech API**（上一篇 §7.2） |

---

## 三、浏览器端密钥：ephemeral client secret

WebRTC 直连有个问题：**浏览器里的密钥不能是长期 API key**。

解法是**临时密钥（ephemeral client secret）**：你的服务端签发一个短命密钥，
浏览器拿它去连 Realtime。

签发端点：

```
POST /v1/realtime/client_secrets
```

关键参数是 `expires_after.seconds`：

| 项目 | 值 |
| --- | --- |
| 最小 | **10 秒** |
| 最大 | **7200 秒** |
| 默认 | **600 秒** |

三条要记住的性质：

1. **默认 600 秒（10 分钟）。** 够用，但别把它当长会话——密钥先过期、会话还在。
2. **密钥过期 ≠ 会话结束。** 官方文档明确：secret 过期之后，**已建立的会话仍然可以继续**。
   密钥只用来**发起**连接，不用来维持连接。
3. **过期后要重连怎么办？** 重新签发一个新的 secret，再发起新会话。

第 2 条是很多实现的 bug 来源：代码里每次发消息都检查 secret 是否过期，
过期了就断开——但实际上连接还好好的。**secret 只在建连时用一次。**

---

## 四、会话生命周期：60 分钟这个硬上限

**Realtime 会话上限是 60 分钟。**

这是官方文档写明的硬限制。它对产品设计的影响比看上去大：

| 你的产品形态 | 60 分钟够吗 | 要做什么 |
| --- | --- | --- |
| 一通客服电话 | 通常够 | 结束前主动挂断并提示 |
| 一个语音助手常驻 | 不够 | 需要「续期」逻辑 |
| 语音陪伴 / 长会话 | 不够 | 见本节末 |

### 4.1 会话怎么结束

正常结束的路径是发**会话关闭事件**，让双方都有机会收尾。
比「直接断 TCP」干净得多——断 TCP 会让对方来不及发最终响应。

### 4.2 超过 60 分钟怎么办

三条路：

| 做法 | 说明 |
| --- | --- |
| **主动收尾 + 重开** | 到点前引导结束，然后开新会话（要有状态传递机制） |
| **切到非实时接口** | 会话后半段降级成普通请求 |
| **换 GPT-Live** | 见第六节 |

**关键前提**：换会话意味着**上下文要自己搬**。Realtime 不替你保存会话状态到可跨会话复用的地方
（这一点和第八节的「没有 resume API」是同一个根源）。

### 4.3 产品层的建议

实践上，更稳的做法是**把 60 分钟当设计约束而不是故障**：

- 界面显示剩余时长；
- 到点前主动提示「本次会话即将结束，总结一下我们聊的内容？」；
- 结束时产出结构化小结并落到你的存储里（这正好接上
  [生产化：流式、会话存储与多租户](../../L7-app-development/production-hardening/index.md) 里的会话存储）。

---

## 五、重连：官方没有 resume API

这是这一篇**最该记住**的一条事实：

> **官方没有提供 session resume API。** 重连后恢复上下文，是**你自己应用的事**。

官方 SDK 在这件事上只负责**传输层**：帮你重连 WebSocket、处理心跳。
**它不管你的业务状态。**

### 5.1 为什么这是个问题

断线发生时，你的应用状态可能包括：

- 已经说过的话（对话历史）；
- 音频缓冲里还没播的部分；
- 会话级配置（音色、指令、工具定义）；
- 业务状态（用户填了一半的表单、选中的商品）。

SDK 只能帮你重建**连接**。上面这些，**一件都不会自动恢复**。

### 5.2 三种恢复策略

| 策略 | 做法 | 适用 |
| --- | --- | --- |
| **不恢复，重开会话** | 断线即新会话，把已知的对话历史作为初始上下文重放 | 多数场景够用 |
| **应用侧维护状态** | 自己在服务端存会话状态，重连时用 `conversation.item.create` 之类的事件回放 | 需要严格连续性 |
| **降级到非实时** | 断线后转成普通请求模式继续 | 对实时性要求不高的功能 |

第一种是最省事的，**因为模型本身是无状态的**——你能重放对话历史，就能近似恢复。
这也是为什么「服务端保存会话状态」这件事在实时语音产品里不是可选项。

### 5.3 心跳与保活

不管哪种策略，长连接都要处理**空闲超时**。中间设备（网关、NAT、负载均衡）
对「连接上但没数据」通常有回收策略。

具体的心跳间隔官方文档没给统一数字，**按你的链路上最短的那个超时来定**，
并预留余量。这跟上一篇提到的 SSE 心跳是同一类问题。

---

## 六、GPT-Live：官方现在指向的新方向

前面提过：**官方现在把新的语音应用指向 GPT-Live**（`gpt-live-1.1`），
而不是 Realtime。

它的端点是：

```
wss://api.openai.com/v1/live/sessions
```

事件名：

| 事件 | 作用 |
| --- | --- |
| `session.start` | 开始会话 |
| `session.input_audio.append` | 追加输入音频 |
| `session.output_audio.delta` | 接收输出音频增量 |
| `session.close` | 关闭会话 |

还有一个特性：**sideband 回放前 3 秒**。这在打断处理上有用——
用户插话时，系统能回放被打断前的音频，让会话不至于出现「断片」。

### 6.1 最关键的一条：事件名不通用

> **Live 与 Realtime 的事件名不通用。**

这句话的实际含义是：**你不能把 Realtime 的客户端代码直接指向 GPT-Live。**
事件名要改，握手要改，状态机可能也要改。

这对你的规划意味着什么：

| 你现在做的是 | 建议 |
| --- | --- |
| 全新项目、还没动手 | **直接上 GPT-Live**（官方指向它） |
| 已经用 Realtime 做了生产系统 | **别急着迁**，Realtime 没被关停；但要把事件名隔离成一层适配 |
| 只是想试试语音 | 用 SDK 跑通最小链路，别自己手撸协议 |

第三条尤其要强调：**自己手撸 Realtime 事件协议，是这条路上最贵的做法。**
事件名会变（GPT-Live 就是证据），适配层是必需品。

---

## 七、Realtime 与多模态输入的关系

Realtime 还能收**图像和文本**——不只是音频。

所以一个「看着屏幕回答问题」的实时助手是可行的：
视频流抽帧 → 作为图像事件送入 → 模型回答。

但有个现实约束：**图像会占上下文预算**（上一篇 §3 讲过怎么算）。
实时会话里图像尤其要克制，因为会话可能持续很久，
**每一张图都会一直占着窗口**。

另外，Realtime 的**语音输入是流式的音频块**，不是文件。
所以上一篇讲的「25 MB 文件上限」「按句切分」那套**在 Realtime 里不适用**——
那里根本不存在「整段文件」这个东西。

**这两条要分清**：Speech API 是文件语义，Realtime 是流语义。

---

## 八、迁移与兼容：三个具体的坑

### 8.1 音色集合不同

上一篇说过，这里再钉一次：

- **Speech API** 有 13 个音色，官方推荐 `marin` / `cedar`；
- **Realtime** 的音色集合**不同**——**没有 `nova`、`onyx`、`fable`**。

跨接口复用音色 ID 会 400 或静默回落。

### 8.2 TTS 迁移目标不支持 Speech API

上一篇 §7.2 提到过，这里补完整链条：

```
tts-1 / tts-1-hd / gpt-4o-mini-tts
        ↓ 2027-01-06 关停
gpt-realtime-2.1-mini  ← 官方迁移目标
        ↓ 但它不支持 /v1/audio/speech
```

所以「从 TTS 迁到 Realtime」不是换个模型名的事——
**接口形态完全不同**（一收一发 vs 双向流）。

### 8.3 事件名分层

给一条具体的工程建议：**把事件名收敛到一层**。

```python
# 你的业务代码只认这几个语义事件
class SemanticEvent:
    SESSION_STARTED = "session.started"
    USER_AUDIO = "user.audio"
    ASSISTANT_AUDIO = "assistant.audio"
    INTERRUPTED = "interrupted"
    CLOSED = "closed"
```

在适配层里把 Realtime 和 GPT-Live 的原生事件映射到这些语义事件。
这样换底层实现时，业务代码一行不动。

**这个建议的价值不在于今天的 Realtime**，而在于官方已经用 GPT-Live 证明了
「事件名会变」不是杞人忧天。

---

## 九、一份落地清单

**架构层**

- [ ] 先确定传输：浏览器 → WebRTC；服务端 → WebSocket；电话 → SIP
- [ ] 确认走 **Realtime** 还是 **GPT-Live**（新项目官方指向后者）
- [ ] 事件名收敛到自己的语义层，不把原生事件名散进业务代码

**密钥层**

- [ ] 服务端签发 ephemeral client secret，`expires_after.seconds` 按需设置（10–7200，默认 600）
- [ ] **只在建连时用 secret**，不要在每次发消息时检查它是否过期
- [ ] 长期 API key 只留在服务端，绝不进浏览器

**会话层**

- [ ] 把 **60 分钟** 当设计约束：界面显示剩余时间、到点前引导收尾
- [ ] 会话结束时产出结构化小结并落库（接会话存储）
- [ ] 想清楚「重开会话时怎么把上下文带过去」

**健壮性层**

- [ ] 实现**断线重连**（SDK 只管传输，业务状态自己维护）
- [ ] 明确重连后的恢复策略：重放历史 / 应用侧状态 / 降级
- [ ] 处理**用户打断**（barge-in）：能中断模型的输出播放
- [ ] 配心跳，防中间设备掐空闲连接
- [ ] 音色 ID 按接口区分，别跨接口复用

---

## 十、边界与小结

1. **实时交互的难点是生命周期，不是音频。** 音频编码有成熟方案，
   而「连接怎么建、密钥怎么签、会话怎么续、断线怎么恢复」全是你的活。

2. **官方给了你传输层，没给你业务层。** SDK 帮你重连，
   但上下文、状态、恢复**一律要你自己维护**。服务端存会话状态因此不是可选项。

3. **60 分钟是硬上限，要把它当产品设计约束。** 到点收尾 + 结构化小结，
   比撞上限后被动断开体面得多。

4. **Realtime 与 GPT-Live 的事件名不通用。** 官方自己都在推新方向了——
   把事件名隔离成一层，是最便宜的保险。

5. **语音这条路只有 OpenAI。** Anthropic 没有音频模态，
   别在架构里假装它有（上一篇 §1）。

---

## 引用

本文涉及的模型名、端点、参数与默认值，取自以下官方文档（核对时间：2026-12-01）：

| 事实 | 出处 |
| --- | --- |
| Realtime 模型 `gpt-realtime-2.1` | [OpenAI — Realtime](https://developers.openai.com/api/docs/guides/realtime.md) |
| WebSocket 端点 `wss://api.openai.com/v1/realtime?model=...` | 同上 |
| WebRTC `POST /v1/realtime/calls`、SIP | 同上 |
| 浏览器端 ephemeral client secret：`POST /v1/realtime/client_secrets`、`expires_after.seconds` 10–7200 默认 600、secret 过期后会话仍可继续 | [OpenAI — Realtime conversations](https://developers.openai.com/api/docs/guides/realtime-conversations.md) |
| 会话上限 60 分钟、官方无 session resume API、重连恢复由应用负责 | [OpenAI — Realtime conversations](https://developers.openai.com/api/docs/guides/realtime-conversations.md) |
| Realtime 音色集合与 Speech API 不同（无 `nova` / `onyx` / `fable`）、音色 ID 与转写模型清单 | [OpenAI — Voice, WebSockets](https://developers.openai.com/api/docs/guides/voice-websockets.md) |
| 音频格式与 Realtime 的流式语义 | [OpenAI — Audio](https://developers.openai.com/api/docs/guides/audio.md) |
| GPT-Live 模型 `gpt-live-1.1`、端点 `wss://api.openai.com/v1/live/sessions`、事件名 `session.start` / `session.input_audio.append` / `session.output_audio.delta` / `session.close`、sideband 回放前 3 秒、官方把新语音应用指向 GPT-Live | [OpenAI — Voice, WebSockets](https://developers.openai.com/api/docs/guides/voice-websockets.md) |

> 注：文中「心跳间隔按链路上最短超时来定」是通用工程做法，
> 官方文档未给出统一的心跳间隔数值。
