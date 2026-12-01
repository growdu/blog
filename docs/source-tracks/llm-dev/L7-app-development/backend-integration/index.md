---
description: "把模型接进后端，第一步不是调 SDK，是先决定几件事：密钥放哪、多轮上下文放哪、输出要不要结构化、流式要不要。本文按这个顺序走一遍，给出后端封装的最小形态、两个 API 在结构化输出与会话状态上的具体差异、以及一份可直接抄的接口设计清单。"
---
# 应用开发入门：把模型接进你的后端

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。讲怎么把模型接进后端：先划清浏览器与后端的边界（key 绝不下发），再决定多轮上下文存在服务端还是用 provider 的 stateful 会话（对照 OpenAI Responses API 的 `previous_response_id` 与 Ollama 明确不支持 stateful 的事实），然后讲结构化输出在两个 API 上的参数差异（Chat Completions 的 `response_format` 与 Responses 的 `text.format`），最后给一份后端接口设计清单和一份最小可用的 FastAPI 形态。文中引用的参数名、字段名、端点取自官方文档（核对时间 2026-12-01），未引用的性能数字一概不写。 | 2026-12-01 |

> 本文是「大模型开发」赛道的 L7 阶段起步文。同阶段进阶文：
>
> - [生产化：流式、会话存储与多租户](./production-hardening/index.md)
>
> 前面六个阶段讲的是「怎么把它做出来」。这一篇讲**怎么把它接进你的后端**。

前面的文章都停在「我发起了请求，拿到了一段文字」。这一步到产品之间，隔着一整个后端层。

这个后端层要回答的问题很具体：

1. **谁拿钥匙？** 浏览器不能直连模型 API——key 一旦进前端就等于公开。
2. **多轮上下文放哪？** 客户端传，还是服务端存？
3. **输出要不要结构化？** 要的话，两个 API 的参数写法不一样。
4. **要不要流式？** 要的话，后端接口的形状也得跟着变。

本文按这个顺序讲。每一节都给一个能直接抄的形态。

---

## 一、地图：浏览器 → 后端 → 模型

```
┌──────────────┐        ┌──────────────┐        ┌──────────────┐
│   浏览器      │  HTTP  │   你的后端    │  HTTPS  │  模型 API     │
│              │ ─────► │              │ ─────► │              │
│  用户输入     │        │  持 key      │        │  OpenAI      │
│  渲染输出     │ ◄───── │  组装上下文   │ ◄───── │  Anthropic   │
│              │        │  校验输出     │        │  Ollama      │
└──────────────┘        └──────────────┘        └──────────────┘
                        ▲
                        │ key 只存在于这一层
```

**这张图里唯一重要的规则是：key 只存在于中间那层。**

原因很直接：前端产物（打包后的 JS）里的任何字符串，浏览器用户都能看到。你把 key 写进 `VITE_` 或 `REACT_APP_` 开头的环境变量，它就跟着 bundle 进了用户的浏览器。

### 1.1 为什么不能让浏览器直连

除了 key 泄露，还有三个后果：

| 后果 | 说明 |
|---|---|
| **账单失控** | 任何人拿到你的 key 都能刷你的额度 |
| **无法限流** | 你没有中间层，就没法做「每用户每秒 N 次」 |
| **无法审计** | 请求直接打到厂商，你看不到是谁发的 |

所以哪怕是个人项目、哪怕你觉得「就一个 key」，也应该是：**前端调你的接口，你的接口调模型。**

---

## 二、多轮上下文：两种放法

### 2.1 放法 A：客户端传全量历史

前端（或你的调用方）每次都把完整的历史消息数组传上来：

```python
messages = [
    {"role": "user", "content": "我叫小明"},
    {"role": "assistant", "content": "你好小明"},
    {"role": "user", "content": "我叫什么"},
]
```

```python
response = client.responses.create(model="gpt-5.5", input=messages)
```

**优点**：简单、无状态、服务端不用存东西、横向扩展容易。
**缺点**：历史越来越长，请求体越来越大，token 成本随轮数线性涨（见 [提示词与上下文工程](../../L3-prompt-context/prompt-and-context-engineering/index.md)）。

### 2.2 放法 B：服务端存会话

服务端维护一个会话 ID，每次只传「新增的这一轮」：

```python
# 会话存在你自己的数据库里
history = load_history(session_id)          # 从 DB / Redis 读
history.append({"role": "user", "content": new_input})

response = client.responses.create(model="gpt-5.5", input=history)
save_history(session_id, history)
```

**优点**：请求体小；可以做**上下文裁剪**（只发最近 N 轮 + 一份摘要）；可以按用户做隔离。
**缺点**：服务端变成有状态，要管存储、过期、并发写。

### 2.3 放法 C：provider 的 stateful 会话

OpenAI 的 Responses API 提供两种由厂商侧维护会话的方式：

| 机制 | 参数 | 说明 |
| --- | --- | --- |
| **链式响应** | `previous_response_id` | 传上一个响应的 ID，模型自己接上下文 |
| **会话对象** | `conversation` | 显式创建一个会话对象，之后按对象引用 |

链式的写法：

```python
first = client.responses.create(model="gpt-5.5", input="我叫小明")
second = client.responses.create(
    model="gpt-5.5",
    input="我叫什么",
    previous_response_id=first.id,
)
```

### 2.4 但这个选项不是到处都有

这是选型时必须知道的一条硬事实：

> Ollama 的 OpenAI 兼容端点里，`/v1/responses` **只支持非 stateful 形态** —— 官方文档明确写了：没有 `previous_response_id`，也没有 `conversation` 支持。

而 Ollama 的兼容文档还补了一句：云端 API 不支持 stateful Responses、也不支持通过 `/v1/responses` 做内置 web search。

**这意味着**：如果你写代码时用了 `previous_response_id`，那么一旦你把 `base_url` 切到本地 Ollama，**这段代码会直接坏掉**。

### 2.5 用 provider 会话时，有两条反直觉的事实

OpenAI 官方的会话状态指南里有两条容易被忽略、但直接影响成本和设计的规则：

| 事实 | 影响 |
| --- | --- |
| **Response 对象默认保存 30 天**（`store=False` 可关闭）；**挂在 conversation 上的对象和它的 items 不受这 30 天 TTL 限制** | 链式会话 (`previous_response_id`) 的历史会过期；conversation 对象不会 |
| **即使用了 `previous_response_id`，链上所有历史 input token 仍按 input token 计费** | 「上下文在服务端、不用重发」**不等于**「不花钱」 |

第二条尤其重要。provider 帮你保管上下文，但**账单不会因此变便宜**——你只是不用自己把它传过去，厂商照样把它算进输入 token。

所以 provider 会话省的是**你的带宽和代码**，不是**你的钱**。真正省钱的是缓存（见 [提示词与上下文工程](../../L3-prompt-context/prompt-and-context-engineering/index.md)）和模型分流（见 [算清大模型的账](../../L6-eval-and-cost/cost-model-and-routing/index.md)）。

### 2.6 怎么选：一张决策表

| 情况 | 选 |
| --- | --- |
| 只用云端 API，想少写状态管理 | 放法 C（`previous_response_id`） |
| 要切本地运行时（Ollama / vLLM / llama.cpp） | 放法 B（服务端存历史） |
| 上下文很长，要裁剪/摘要 | 放法 B |
| 无状态服务 / 边缘计算 | 放法 A |

**如果你的代码要同时跑云端和本地，就选放法 B。** 它在两边行为一致——代价是你得自己存历史，而这本来也是产品需要的（用户要看历史记录、要能删）。

### 2.7 服务端存历史的一个必做项：裁剪

放法 B 的最大风险是**历史无限增长**。第 50 轮时，你发过去的是 50 轮对话。

两种常见策略：

| 策略 | 做法 | 适合 |
| --- | --- | --- |
| **滑动窗口** | 只保留最近 N 轮 | 短对话、客服 |
| **摘要 + 窗口** | 早期轮次压缩成一段摘要，保留最近 N 轮原文 | 长对话、需要记住早期约定的场景 |

摘要这一步本身要调模型（多一次成本），而且摘要本身也可能丢信息。所以摘要要**周期性**做（比如每 10 轮），不要每轮都做。

还有一条更省事的做法：**把它交给提示与上下文工程那一层**去解决（见 [提示词与上下文工程](../../L3-prompt-context/prompt-and-context-engineering/index.md)），本文只负责把「历史存在哪」这个位置定下来。

---

## 三、结构化输出：两个 API 写法不同

如果你要从模型输出里抽字段（订单号、分类、是否合规），**不要用「请只输出 JSON」这种提示**——那是概率，不是契约。

结构化输出把约束下沉到解码层。但两个 API 的参数位置不一样，这是最容易写错的地方。

### 3.1 Chat Completions API：`response_format`

```python
response = client.chat.completions.create(
    model="gpt-5.5",
    messages=[{"role": "user", "content": "把订单号抽出来：订单 20261130-8821 已发货"}],
    response_format={
        "type": "json_schema",
        "json_schema": {
            "name": "order_extraction",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
                "additionalProperties": False,
            },
        },
    },
)
```

### 3.2 Responses API：`text.format`

同样一件事，在 Responses API 里参数路径变了：

```python
response = client.responses.create(
    model="gpt-5.5",
    input="把订单号抽出来：订单 20261130-8821 已发货",
    text={
        "format": {
            "type": "json_schema",
            "name": "order_extraction",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
                "additionalProperties": False,
            },
        }
    },
)
```

OpenAI 的官方 README 里就有一个 `text={"format": {"type": "json_object"}}` 的例子，印证了这个参数路径。

### 3.3 对照表

| | Chat Completions | Responses |
| --- | --- | --- |
| 参数路径 | `response_format` | `text.format` |
| 顶层字段 | `json_schema` 里放 `name` / `strict` / `schema` | `format` 里放 `type` / `name` / `strict` / `schema` |
| 取结果 | `completion.choices[0].message.content` | `response.output_text` |

**换 API 时忘了改参数路径，是 400 的常见来源。** 如果你的项目同时要接两个 API，把这一层包起来：

```python
def request_json(client, *, prompt, schema, api="responses"):
    if api == "responses":
        return client.responses.create(
            model=MODEL,
            input=prompt,
            text={"format": {"type": "json_schema", "schema": schema, "strict": True}},
        )
    return client.chat.completions.create(
        model=MODEL,
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_schema", "json_schema": schema},
    )
```

### 3.4 三种形态的保证强度

| 形态 | 保证什么 | 不保证什么 |
| --- | --- | --- |
| `json_object` | 整体是合法 JSON | 键名、类型、必填项 |
| `json_schema`（`strict`） | 键名、类型、必填项、禁止额外键 | **内容是对的** |
| 自己解析 | 什么都没有 | —— |

**结构化输出保证形状，不保证内容。** 抽出来的 `order_id` 可能是模型编的。形状对、值错，是另一类 bug，得靠代码侧校验（正则、查库、金额范围）兜住。

### 3.5 Anthropic 侧：顶层 `output_config.format`

Anthropic 也没有 `response_format`。它的官方路径是**顶层的 `output_config`**：

```python
message = client.messages.create(
    model="claude-opus-5-5",
    max_tokens=1024,
    messages=[{"role": "user", "content": "把订单号抽出来：订单 20261130-8821 已发货"}],
    output_config={
        "format": {
            "type": "json_schema",
            "schema": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
                "additionalProperties": False,
            },
        }
    },
)
```

返回的 JSON 在**文本块**里（`text` block），不是工具调用块里。

Python SDK 还有更省事的写法——直接传 Pydantic 模型：

```python
from pydantic import BaseModel

class Order(BaseModel):
    order_id: str

message = client.messages.parse(
    model="claude-opus-5-5",
    max_tokens=1024,
    messages=[{"role": "user", "content": "把订单号抽出来：订单 20261130-8821 已发货"}],
    output_format=Order,          # SDK 自动转成 output_config.format
)
order = message.parsed_output    # 直接是 Order 对象
```

### 3.6 别把「JSON 输出」和「严格工具」混成一件事

Anthropic 官方把这两个能力明确列为**互补**的两件事：

| 能力 | 参数 | 管什么 |
| --- | --- | --- |
| **JSON outputs** | `output_config.format` | Claude **说什么**（响应正文是 JSON） |
| **Strict tool use** | 工具上的 `strict: true` | Claude **怎么调函数**（工具入参过 schema 校验） |

`strict` 这个字段是**挂在 tool 上的**，作用是保证工具名和入参通过 schema 校验——它**不是**用来强制正文输出 JSON 的。

两者可以在同一个请求里同时用，但官方文档明确提示：

> Claude 可能先调工具（`tool_use`），也可能直接回 JSON（`text`）。

所以「用 `tool_choice` 强制模型返回 JSON 正文」是**过时做法**，不是官方路径。而且 Anthropic 的 JSON outputs 是 **stable** 特性（早期需要 beta 头 `structured-outputs-2025-11-13`，现已不需要）。

**代价上，官方路径也更省**：JSON outputs 直接约束正文，不产生一次工具调用的 token 成本。

一个附带的事实：启用结构化输出时，Anthropic 会**自动追加一段说明输出格式的系统提示**，所以你的输入 token 会略高一点；而且改 `output_config.format` 会让该会话线程的**提示缓存失效**。

### 3.7 无论哪种，都要校验

拿到结构化输出之后，**先校验再用**：

```python
import json
from pydantic import BaseModel, ValidationError

class Order(BaseModel):
    order_id: str

def parse(raw: str) -> Order | None:
    try:
        return Order.model_validate_json(raw)
    except ValidationError:
        return None      # 校验失败就当这次没成功，别把脏数据往下游送
```

再补一层业务校验（`order_id` 是不是真的存在），因为 schema 保证不了内容。

---

## 四、流式：后端接口的形状要跟着变

### 4.1 为什么要流式

模型的响应时间随输出长度线性增长。一段 500 字的回答可能要十几秒——**在这个十几秒里界面完全空白，用户会以为卡死了**。

流式让文字边生成边出现，把「等待感」变成「阅读感」。

### 4.2 SDK 侧的流式

OpenAI（官方 README）：

```python
stream = client.responses.create(
    model="gpt-5.5",
    input="写一句话的睡前故事",
    stream=True,
)
for event in stream:
    print(event)
```

底层是 **SSE（Server-Sent Events）**。

Anthropic：

```python
with client.messages.stream(
    model="claude-opus-5-5",
    max_tokens=1024,
    messages=[{"role": "user", "content": "写一句话的睡前故事"}],
) as stream:
    for text in stream.text_stream:
        print(text, end="", flush=True)
```

### 4.3 后端怎么转发

最直接的形态是把模型的 SSE **透传**给你的前端：

```python
from fastapi import FastAPI
from fastapi.responses import StreamingResponse

app = FastAPI()

@app.post("/api/chat")
async def chat(req: ChatRequest):
    async def gen():
        stream = client.responses.create(
            model=MODEL,
            input=req.messages,
            stream=True,
        )
        async for event in stream:
            yield f"data: {event.to_json()}\n\n"
        # 结束标记：见下面的说明

    return StreamingResponse(gen(), media_type="text/event-stream")
```

**关于 `[DONE]` 哨兵**：OpenAI 风格的流常用 `data: [DONE]` 表示结束。但要说清楚——**`[DONE]` 不在 SSE 规范里**，它是 OpenAI 兼容约定。SSE 规范本身只有 `event` / `data` / `id` / `retry` 四个字段，流的结束靠**连接关闭**表达。

OpenAI 官方的流式指南用的是**语义化事件**（`response.created` / `response.output_text.delta` / `response.completed` / `error`），并没有把 `[DONE]` 当作规范内容展示。

所以：**透传时不要自己造这个标记**——上游发什么你就发什么。如果上游是 OpenAI 兼容服务，它自然会发 `[DONE]`；如果上游用的是语义化事件（没有 `[DONE]`），你补一个反而会让客户端困惑。

如果你的前端用 `EventSource`，注意它**只支持 GET，且不能自定义请求头**（构造器只有 `url` 和 `withCredentials` 两个选项）。所以要么把参数塞进 query string，要么用 `fetch` + `ReadableStream` 自己解析。生产上更常见的是后者。

另外有一个容易踩的协议限制：**非 HTTP/2 时，每个浏览器对每个域名的 SSE 连接数上限是 6**（Chrome / Firefox 都把它标为 Won't fix）。HTTP/2 没有这个限制。

### 4.4 两个必须注意的点

**第一，流式不会被自动重试。** OpenAI SDK 文档明确说了：流式消费不自动重试，因为重放请求可能把已经交付给应用的内容重复一遍。所以**流式路径要自己处理失败**（见 [生产化](./production-hardening/index.md)）。

**第二，反向代理会缓冲。** nginx 默认会缓冲上游响应，流式会被攒成一坨再吐出来——表现就是「流式失效了」。要么关掉代理的缓冲，要么在应用层直连。这个坑的完整清单见进阶文。

### 4.5 一个更简单的选择：先不做流式

如果你的产品是「提交表单 → 等结果 → 展示」，**流式不是必需的**。先跑通非流式，把结构化输出、错误处理、成本控制做好，再加流式。

理由：流式会显著增加前端和后端的复杂度（断线重连、半截输出怎么办、重复渲染），而它的收益是体验层面的。**先把正确性做对。**

---

## 五、一份可直接抄的后端接口设计

前面四节的东西，落到接口上是这样的：

```python
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

app = FastAPI()

class ChatRequest(BaseModel):
    session_id: str | None = None
    message: str = Field(min_length=1, max_length=8000)

class ChatResponse(BaseModel):
    session_id: str
    reply: str
    usage: dict
    request_id: str | None = None

@app.post("/api/chat", response_model=ChatResponse)
async def chat(req: ChatRequest):
    # 1) 限流与鉴权 —— 在这一层做，不要指望厂商替你做
    # 2) 取历史（放法 B）
    history = load_history(req.session_id) if req.session_id else []
    history.append({"role": "user", "content": req.message})

    try:
        # 3) 调模型
        resp = client.responses.create(model=MODEL, input=history)
    except openai.RateLimitError:
        raise HTTPException(status_code=429, detail="rate limited")
    except openai.APIStatusError as e:
        # 4) 把 request_id 记进日志，排障要靠它
        logger.error("upstream failed", extra={"request_id": e.request_id})
        raise HTTPException(status_code=502, detail="upstream error")

    # 5) 存历史
    save_history(req.session_id, history + [{"role": "assistant", "content": resp.output_text}])

    # 6) 成本从 usage 读，不从账单猜
    return ChatResponse(
        session_id=req.session_id,
        reply=resp.output_text,
        usage=resp.usage.model_dump(),
        request_id=resp._request_id,
    )
```

### 5.1 这份代码里有五个决策点

| # | 决策 | 为什么 |
| --- | --- | --- |
| 1 | 限流鉴权在**你的后端**做 | 厂商不认识你的用户 |
| 2 | 历史存服务端（放法 B） | 能切本地运行时，且能做裁剪 |
| 3 | 按异常类型分别处理 | 429 该退避重试，5xx 该告警，不该一样处理 |
| 4 | 日志里带 `request_id` | 排障的唯一凭据 |
| 5 | `usage` 随响应返回 | 成本可观测（见 [算清大模型的账](../../L6-eval-and-cost/cost-model-and-routing/index.md)） |

### 5.2 自检清单

| 检查项 | 怎么验 |
| --- | --- |
| key 没进前端 | 打包产物里搜 key 前缀，搜不到 |
| 前端不能直连模型 API | 浏览器网络面板里没有模型厂商域名 |
| 能限流 | 同一用户连发 N 次，第 N+1 次返回 429 |
| 错误分过类 | 故意用错 key / 故意超长输入，看返回码对不对 |
| request_id 落进日志 | 制造一次 5xx，日志里能搜到 id |
| usage 被记录 | 能查到某个请求花了多少 token |

最后三条最好都**故意制造一次错误**来验——很多线上事故的根因是「这条错误路径从来没被执行过」。

---

## 六、边界与小结

本文只讲**把模型接进后端**。它没讲：

- 流式在前端怎么渲染、断线怎么重连 → [生产化](./production-hardening/index.md)
- 多租户怎么隔离、密钥怎么轮换 → 同上
- 成本怎么按业务口径算、怎么分流模型 → [算清大模型的账](../../L6-eval-and-cost/cost-model-and-routing/index.md)
- 上线后怎么观测 → [Agent 的可观测与护栏](../../L5-agent-serving/agent-observability-and-guardrails/index.md)

四条带走的：

1. **key 永远只在后端。** 前端 → 你的后端 → 模型 API，中间层不可省——它同时是限流、审计、兜底的位置。
2. **上下文放法要按运行时选。** 用 `previous_response_id` 的代码切到 Ollama 会直接坏（它明确不支持 stateful）；要能切本地，就自己存历史（放法 B）。
3. **结构化输出的参数路径两个 API 不一样**：Chat Completions 是 `response_format`，Responses 是 `text.format`。换 API 忘改就是 400。
4. **结构化输出保证形状，不保证内容。** 一定要做 schema 校验 + 业务校验两道。

---

## 引用

本文涉及的参数名、字段名与官方文档明确写出的限制，取自以下官方文档（核对时间：2026-12-01）：

| 事实 | 出处 |
| --- | --- |
| OpenAI SDK 主要入口是 Responses API；`client.responses.create` 的 `instructions` / `input` 参数；`response.output_text`；`text={"format": {"type": "json_object"}}` 的参数路径；`previous_response_id` / `conversation` 会话状态 | [OpenAI Python API library — PyPI（README）](https://pypi.org/project/openai/) |
| Chat Completions 的 `response_format` 与 `json_schema`（`name` / `strict` / `schema`） | [OpenAI — Structured outputs](https://developers.openai.com/api/docs/guides/structured-outputs) |
| Anthropic SDK 的 `messages.create`（`max_tokens` / `messages` / `model`）、`AsyncAnthropic` 异步客户端 | [Anthropic Python SDK — PyPI](https://pypi.org/project/anthropic/) |
| Anthropic 用顶层 `output_config.format` 做 JSON outputs（stable）；`strict: true` 挂在 tool 上管工具入参校验；两者互补；`output_format` 参数已废弃 | [Anthropic — Structured outputs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs)、[Anthropic — Strict tool use](https://platform.claude.com/docs/en/agents-and-tools/tool-use/strict-tool-use) |
| Ollama 的 `/v1/responses` 只支持非 stateful（无 `previous_response_id`、无 `conversation`）；云端 API 不支持 stateful Responses；支持的是 OpenAI API 子集 | [Ollama — OpenAI compatibility](https://docs.ollama.com/api/openai-compatibility) |
| OpenAI Response 对象默认保存 30 天（`store=False` 可关闭）；conversation 对象及其 items 不受该 TTL 限制；使用 `previous_response_id` 时链上历史 input token 仍计费 | [OpenAI — Conversation state](https://developers.openai.com/api/docs/guides/conversation-state) |
| 流式基于 SSE；`stream=True` 后 `for event in stream` 遍历事件；异步客户端接口一致 | [OpenAI Python API library — PyPI（README）](https://pypi.org/project/openai/) |
| SSE 的字段与注释行、`Last-Event-ID` 自动重发；`EventSource` 构造器只有 `url` 与 `withCredentials`；非 HTTP/2 时每浏览器每域名 SSE 连接上限 6；`[DONE]` 不在规范内 | [HTML Living Standard — Server-sent events](https://html.spec.whatwg.org/multipage/server-sent-events.html)、[MDN — EventSource](https://developer.mozilla.org/en-US/docs/Web/API/EventSource/EventSource) |
| Anthropic 的 `client.messages.stream()` 与 `text_stream` | [Anthropic Python SDK — PyPI](https://pypi.org/project/anthropic/) |
| 错误类型分层（`RateLimitError` / `APIStatusError` / `APIConnectionError`）、默认重试 2 次、默认超时 10 分钟、**流式不自动重试**、`_request_id` 来自 `x-request-id` | [OpenAI Python API library — PyPI（README）](https://pypi.org/project/openai/) |
