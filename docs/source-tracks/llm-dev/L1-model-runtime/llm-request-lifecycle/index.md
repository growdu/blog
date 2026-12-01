---
description: "一次 API 调用不是「问一句、答一句」：它是分词、前向、采样、流式回传、计费五段流水线。本文把这五段拆开讲，顺带说清 token 怎么算、上下文窗口为什么是预算、解码参数在哪儿失效，以及模型做不到的三件事。"
---
# 一次 API 调用里发生了什么：从分词到采样的完整链路

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。把一次模型调用拆成五段流水线：分词、前向、采样、流式回传、计费；讲清 token 数与字符数的关系、上下文窗口为什么是 KV cache 的预算、解码参数（temperature / top_p / top_k）在新一代推理模型上的失效，以及 usage 字段该怎么读。文中引用的参数语义与字段名取自 OpenAI、Anthropic、Google 的官方 API 文档（链接在文中给出），未引用的性能数字一概不写。 | 2026-12-01 |

> 本文是「大模型开发」赛道的第一篇。同赛道后文：
>
> - [提示词与上下文工程：把需求变成模型能稳定执行的任务](../../L2-prompt-context/prompt-and-context-engineering/index.md)
> - [检索增强实战：分块、嵌入、重排，与「检索到什么就答什么」](../../L3-rag/rag-in-practice/index.md)
> - [Agent、工具调用与推理服务：把能跑的东西变成能上线的服务](../../L4-agent-serving/agent-and-inference-serving/index.md)

做「大模型开发」这行，最容易犯的错是把模型当成一个**黑箱函数**：输入一段文字，
输出段文字，中间发生了什么不管。

这个黑箱在 demo 里够用，一上生产就到处漏水：为什么同样的问题两次答案不一样？为什么
token 比我算的多了一倍？为什么这个模型不让我设 `temperature` 了？为什么推理模型明明
没输出一个字，账单上却有输出 token？

本文把一次调用拆成**五段流水线**，每段说清「它在干什么、你能控制什么、它会怎么坑你」。
读完你应该能回答三个问题：

1. 我这次请求到底花了多少 token，钱花在哪；
2. 模型的能力边界在哪，哪些事它天生做不好；
3. 什么时候该改提示、什么时候该换模型、什么时候该换架构。

---

## 一、地图：一次调用是五段路

```
你写的这段话
     │
     │  ① 分词（tokenize）：字符 → token
     ▼
  [ 1 2 3 4 ... ]                    ← token 序列，模型的输入单位
     │
     │  ② 前向（forward）：一次前向 = 下一个 token 的概率分布
     ▼
  P("好")=0.31  P("不")=0.02  P("，")=0.05 ...
     │
     │  ③ 采样（sampling）：从分布里挑一个 token
     ▼
  "好"
     │
     │  ④ 重复 ②③，直到触发停止条件
     ▼
  一段完整输出
     │
     │  ⑤ 流式回传（SSE）+ 计费（usage）
     ▼
  你看到的回答 + usage 账单
```

五段里，**你只能直接控制第 ① 段**（你写的文本）和第 ③ 段的少数参数（解码参数）。
第 ② 段是模型权重决定的，第 ④ 段的停止条件取决于你给不给 `stop`、给多少 `max_tokens`，
第 ⑤ 段是账单的形状。

工程上的绝大多数问题，出在这三处：

| 现象 | 真正的原因在哪 |
| --- | --- |
| token 数比预估多一倍 | ① 分词：你的字符被切成了更多 token |
| 成本突然涨上去 | ⑤ 计费：上下文每次都重发，且没有命中缓存 |
| 同一个问题答案不稳定 | ③ 采样：分布里有好几个差不多高的选项 |
| 参数设了不生效 / 直接报错 | ③ 采样：新一代模型把采样参数收走了 |
| 答案像在胡编 | ② 模型能力边界：它没有事实表，只有下一个 token 的分布 |

---

## 二、分词：token 不等于字

### 2.1 为什么要有 token 这一层

模型处理的是**固定长度的向量**，不是字符串。所以任何文本进入模型之前，都要先被切成
一串「词元」（token）。切分的规则叫 **tokenizer**。

主流做法是**子词合并**（subword merging）：从字节开始，把高频出现的字节组合合并成
一个 token。词表里既有 `the` 这种整词，也有 `Token` 这样的常见片段，还有
`Tokenization` 这种长词被切成的几段。

这带来一个直接后果：**token 的数量取决于文本内容和 tokenizer 的词表**，不取决于
「多少字」。

### 2.2 同一个模型家族，token 数都可能差三成

Anthropic 在定价文档里写得很直白：Claude 4.7 及之后的模型使用一套新的 tokenizer，
同一段文本产生的 token 比老模型**多约 30%**。

30% 是什么概念？一段 10 万 token 的系统提示，换一次模型就变成 13 万——上下文成本、
首字延迟、缓存命中率全部跟着变。

所以有一条硬规矩：

> **token 数必须用目标模型的 tokenizer 量，不能用「字数 × 经验系数」估。**

怎么量：

- OpenAI / Anthropic 都提供官方的 token 计数接口（官方文档里叫 token counting），
  传模型 ID 和文本，返回精确 token 数；
- 本地跑开源模型时，直接用该模型词表对应的 tokenizer 库
  （HuggingFace 上的 `AutoTokenizer`）离线计数。

### 2.3 上下文窗口是 token 数，不是字符数

「上下文窗口 128K」这句话里的 128K 指的是 **token**。换算成中文大约是几万个汉字
（具体取决于内容：中文一般比英文更省 token，而代码、URL、数字串更费）。

两个必须分清的概念：

| 概念 | 含义 | 什么时候会变 |
| --- | --- | --- |
| **上下文窗口** | 一次请求能装多少 token（输入 + 输出） | 换模型就变；新 tokenizer 也变 |
| **你这次用了多少** | usage 里报的 `prompt_tokens` / `input_tokens` | 每次请求都不一样 |

窗口大小是**上限**，不是额度。用得少不加分，用超了要么截断要么报错。

---

## 三、上下文窗口：它是 KV cache 的预算

### 3.1 为什么窗口是个「预算」而不是「容量」

Transformer 每生成一个 token，都要把之前所有 token 的 Key/Value（**KV cache**）
读一遍。窗口越大，KV cache 占的显存越多，能同时服务的请求就越少。

在自部署的场景里（见 [Agent、工具调用与推理服务](../../L4-agent-serving/agent-and-inference-serving/index.md)），
这是硬约束：vLLM 之类引擎会明确提示你 `--max-model-len` 调大就会挤占 KV cache，
并发数随之下降。

所以窗口的正确用法是**当预算花**，而不是当仓库装。

### 3.2 长上下文的两个现实问题

**位置问题**：模型对上下文不同位置的注意力并不均匀。通常是「开头」（指令）和
「结尾」（当前问题）最容易被用到，**中间**的内容容易被忽略。这意味着把最重要的
信息塞在正中间，是最糟的选择。

**重复问题**：每一轮对话都要把历史重新发一遍。上下文越长，每一轮的固定开销越大——
多轮对话到第 10 轮时，前 9 轮的全文都还在账单里。

这两个问题一个靠**上下文工程**解决（怎么排、怎么压），一个靠**缓存**解决（见
[提示词与上下文工程](../../L2-prompt-context/prompt-and-context-engineering/index.md)）。

---

## 四、解码：四个参数，四种控制

第 ③ 段「采样」是理解模型行为的钥匙。模型每一步算出的不是答案，而是**下一个 token
的概率分布**。怎么从分布里挑，是可以调的。

### 4.1 四个常用参数

| 参数 | 语义 | 谁有 | 常见取值与建议 |
| --- | --- | --- | --- |
| `temperature` | 缩放分布的尖锐程度 | OpenAI、Anthropic、Google | 范围 0–2，默认 1。越高越随机 |
| `top_p` | 核采样：只保留累计概率达到 p 的候选集 | OpenAI、Anthropic、Google | 0–1，默认 1（即不裁剪） |
| `top_k` | 只保留概率最高的 k 个候选 | Anthropic、Google | 整数。OpenAI 的 Chat Completions 没有这个参数 |
| `stop` | 命中就停 | 都有 | OpenAI 最多 4 条停止序列 |

OpenAI 的文档里有一句值得抄进自己的 checklist：**一般建议只调 `temperature` 或
`top_p` 其中一个，不要两个一起调**。两个一起调，实际生效的那个取决于实现，
在不同模型上表现会漂。

### 4.2 「确定性」是个误会

很多教程说 `temperature=0` 就是确定性的。这**不准确**：

- Anthropic 的术语表明确写着：即使 `temperature` 设为 0，结果也**不会完全确定**，
  相同的输入在不同调用之间可能给出不同输出；
- OpenAI 的 `seed` 参数文档也写明，固定种子**不保证**完全一致，还提供了一个
  已废弃的 `system_fingerprint` 字段来说明后端配置变了会影响复现。

真正稳定的做法只有一个：**把需要确定的部分从模型里拿出来**。比如抽取结构化字段时，
用 JSON Schema 约束输出，再用代码校验；需要严格一致的计算，写代码。

### 4.3 一条正在发生的趋势：采样参数被收走了

这是 2026 年最值得注意的接口变化之一：**新一代推理模型开始拒绝 `temperature` / `top_p`。**

| 厂商 | 行为 |
| --- | --- |
| OpenAI | 迁移指南要求：`reasoning effort` 不为 `none` 时，删掉 `temperature`、`top_p`、`top_logprobs`，否则返回 400 |
| Anthropic | 新模型迁移指南：省略 `temperature` / `top_p` / `top_k`；被拒的设置返回 400 |
| Google | Gemini 4 与 3.6+：忽略自定义的 `temperature` / `top_p` / `top_k`，并返回 deprecation 警告头 |

背后的逻辑是一致的：**当模型自己决定「思考多久」之后，你再告诉它「随机性多大」
就没有意义了**——推理模型内部已经有一套确定性的解码策略，采样参数只会互相干扰。

所以行为控制的杠杆换了位置：

| 想要的效果 | 旧办法 | 新办法 |
| --- | --- | --- |
| 让它更严谨 | 调低 `temperature` | 提示里写清判据 + 调高 reasoning effort |
| 让它输出固定格式 | 「请输出 JSON」 | 结构化输出（JSON Schema） |
| 让它多想一会儿 | 无 | reasoning effort / thinking 预算 |

这条线索也解释了本文为什么把「提示」放到下一阶段：**当采样旋钮被收走，提示就成了
你唯一能拧的东西。**

---

## 五、结构化输出：把「输出 JSON」变成契约

「请只输出 JSON，不要有别的」——这句话在实践中不太可靠。模型大概率会照做，但
「大概率」不是契约。

**结构化输出**把这件事下沉到解码层：约束解码器在每一步只允许生成符合 schema 的
token，输出形状由机器保证。

OpenAI 的写法是 `response_format`：

```json
{
  "model": "…",
  "messages": [{"role": "user", "content": "把这句话里的订单号抽出来：订单 20261130-8821 已发货"}],
  "response_format": {
    "type": "json_schema",
    "json_schema": {
      "name": "order_extraction",
      "strict": true,
      "schema": {
        "type": "object",
        "properties": {
          "order_id": {"type": "string"}
        },
        "required": ["order_id"],
        "additionalProperties": false
      }
    }
  }
}
```

三种形态的区别：

| 形态 | 保证什么 | 不保证什么 |
| --- | --- | --- |
| `json_object` | 整体是合法 JSON | 键名、类型、必填项 |
| `json_schema`（strict） | 键名、类型、必填项、额外键禁止 | **内容是对的** |
| 自己解析 | 什么都没有 | —— |

最后一行那条是重点：**结构化输出保证形状，不保证内容**。抽出来的 `order_id` 可能是
模型编的。形状对、值错，是另一类 bug，得靠代码侧校验（正则、查库、金额范围）兜住。

另一个现实限制：结构化输出的支持度**因模型而异**。自部署的开源模型里，
不少运行时只支持 `json_object`，不支持完整 schema 约束；vLLM 侧对应的是
`--enable-auto-tool-choice` 与结构化输出（guidance / xgrammar）那套能力。

---

## 六、usage：把成本读明白

第 ⑤ 段给你的账单，形状各家不同，但信息是一样的：**这次请求的输入有多大、输出有多大、
其中多少命中了缓存、输出里有多少是推理 token**。

### 6.1 OpenAI 的 usage

```json
{
  "usage": {
    "prompt_tokens": 19,
    "completion_tokens": 10,
    "total_tokens": 29,
    "prompt_tokens_details": {
      "cached_tokens": 0,
      "audio_tokens": 0
    },
    "completion_tokens_details": {
      "reasoning_tokens": 0,
      "audio_tokens": 0
    }
  }
}
```

四个值得盯的数：

| 字段 | 读法 |
| --- | --- |
| `prompt_tokens` | 你送进去的总量。**每一次请求都要重发** |
| `prompt_tokens_details.cached_tokens` | 其中命中缓存的部分（这部分通常更便宜） |
| `completion_tokens` | 模型输出的总量 |
| `completion_tokens_details.reasoning_tokens` | 推理模型的「思考」token——**它算输出** |

最后一行是账单刺客：推理模型可能一句话没输出，但内部思考了几千 token，这部分
按输出计费。预算里必须给它留位置。

### 6.2 Anthropic 的三个字段

Anthropic 把输入拆成三段，这是它做缓存计费的方式：

```json
{
  "usage": {
    "input_tokens": 50,
    "cache_creation_input_tokens": 100000,
    "cache_read_input_tokens": 0,
    "output_tokens": 393
  }
}
```

**总输入 = `input_tokens` + `cache_creation_input_tokens` + `cache_read_input_tokens`。**
三个数要分清看：

- `input_tokens`：完全没缓存住、按全价算的部分；
- `cache_creation_input_tokens`：这次写进缓存的部分（按写入价算，比全价贵）；
- `cache_read_input_tokens`：这次从缓存读到的部分（按命中价算，最便宜）。

一次典型的多轮对话长这样：第 1 轮 `creation` 大、`read` 为 0；第 2 轮起
`read` 涨起来、`creation` 变小。所以**「命中率」= `cache_read / (cache_read + cache_creation + input)`**，
这个数掉下来，钱就掉上去了。

---

## 七、模型做不到的三件事

前面讲的是「它怎么工作」，这一节讲「它天生做不到什么」。这一节决定了你的架构。

### 7.1 它没有事实表，只有分布

模型不知道任何具体事实，除非那个事实被编进了权重，或者被放进了这次请求的上下文。
它输出的一切，都是「在这个上下文下，下一个 token 最可能是什么」。

这就是幻觉的机制来源：**当上下文里没有答案时，模型不会说「我不知道」，它会输出
最像答案的东西**。输出格式完美，内容是编的。

所以「加一句『不知道就说不知道』」能降低幻觉率，但**不能消除**它——那是行为约束，
不是能力补丁。真正的防线在架构上：把事实检索出来放进上下文（见
[检索增强实战](../../L3-rag/rag-in-practice/index.md)），或者把确定性部分交给代码。

### 7.2 知识有截止日期

模型的权重停在训练数据截止的那一刻。它不知道那之后发生的事，也不知道它不知道。
更麻烦的是，它**不会主动暴露这个边界**——训练目标里没有「承认无知」这一项。

### 7.3 「听懂了」不等于「做对了」

指令跟随是一种**行为倾向**，不是**保证**。同一段提示，两次调用的输出可能不同；
同一段提示，换个模型版本，行为就变了；提示里互相矛盾的两条约束，模型可能先顾一条。

这三条的工程对策不在提示词里，在**流程**里：结构化输出 + 代码校验、检索 + 引用、
评测集 + 回归（每次换模型、换提示都跑一遍）。

---

## 八、什么时候该换模型，而不是换提示

新模型贵、慢、有时还不稳定。换之前先确认问题出在哪。

| 你观察到的 | 先试这个 | 再考虑换模型 |
| --- | --- | --- |
| 输出格式总是不对 | 结构化输出（JSON Schema）+ 代码校验 | 换模型没用，这是提示与约束问题 |
| 答案里的事实是编的 | 加检索、把事实放进上下文 | 换模型可能好一点，但根治靠检索 |
| 同样输入答案不一样 | 接受它，或把确定性部分移出模型 | 换模型换不来确定性 |
| 上下文太长被截断 | 压缩、裁剪、分段 | 换大窗口模型是最后一招 |
| 参数设了直接 400 | 删掉采样参数，改用 effort / 提示 | —— |
| 简单任务做得很贵 | 换更小的模型 | —— |
| 复杂推理做不对 | 拆任务、给中间步骤、允许工具 | 换更强的模型 |

最后一行是重点：**「模型不够强」和「提示没写清」在症状上很像**。区分办法是看
提示里有没有把判据、边界和输出契约写死——没写死就先补提示，补完还不行再换模型。

---

## 九、边界与小结

本文只讲**一次调用内部**。它没讲：

- 提示怎么写、上下文怎么排、缓存怎么命中 → [下一阶段](../../L2-prompt-context/prompt-and-context-engineering/index.md)
- 私有知识怎么接进来 → [检索增强](../../L3-rag/rag-in-practice/index.md)
- 自己部署模型时的旋钮与观测 → [推理服务](../../L4-agent-serving/agent-and-inference-serving/index.md)

三条带走的：

1. **token 数用目标模型的 tokenizer 量**，别用字数估——换 tokenizer 能差三成。
2. **先看 usage 再看回答**：`prompt_tokens` 决定成本，`cached_tokens` 决定你聪明不聪明，
   `reasoning_tokens` 决定账单会不会爆。
3. **采样参数正在被收走**：新一代推理模型拒绝 `temperature` / `top_p`，行为控制
   回到提示与 effort 上——而提示是你唯一能完全控制的东西。

---

## 引用

本文涉及的接口语义与字段名，取自以下官方文档（核对时间：2026-12-01）：

| 事实 | 出处 |
| --- | --- |
| `temperature` / `top_p` 的定义与「只调其一」的建议 | [OpenAI — Create chat completion](https://developers.openai.com/api/reference/chat/subresources/completions/methods/create/) |
| `max_tokens` 废弃、推荐 `max_completion_tokens` | 同上 |
| `seed` 不保证确定性、`system_fingerprint` 废弃 | 同上 |
| `response_format` 的 `json_object` / `json_schema` | 同上 |
| `usage` 各字段（`cached_tokens`、`reasoning_tokens`） | 同上 |
| 推理模型需移除 `temperature` / `top_p` / `top_logprobs` | [OpenAI — Reasoning 指南](https://developers.openai.com/api/docs/guides/reasoning) |
| 新 tokenizer 使同一文本多约 30% token | [Anthropic — Pricing](https://platform.claude.com/docs/about-claude/pricing) |
| `cache_creation_input_tokens` / `cache_read_input_tokens` 的含义 | [Anthropic — Prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching) |
| `temperature=0` 仍不保证完全确定 | [Anthropic — Glossary](https://platform.claude.com/docs/en/api/glossary) |
| 新模型省略 `temperature` / `top_p` / `top_k`，否则 400 | [Anthropic — Claude Opus 5.5 迁移指南](https://platform.claude.com/docs/en/about-claude/model-deprecations) |
| Gemini 4 / 3.6+ 忽略采样参数并返回 deprecation 头 | [Google — Gemini API 生成内容参考](https://ai.google.dev/gemini-api/docs/generate-content) |
| vLLM 的连续批处理、PagedAttention、前缀缓存与量化格式 | [vLLM 官方文档](https://docs.vllm.ai/en/latest/) |
