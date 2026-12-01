---
description: "Agent 的失败不报错：它绕路、多花钱、悄悄答错。本文讲三层可观测（span、轨迹树、成本归因）、OpenTelemetry GenAI 语义约定该发哪些属性、六道护栏各自拦什么，以及 Agent 特有的七种跑飞方式与对应的兜底设计。"
---
# Agent 的可观测与护栏：多步任务怎么不跑飞

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。接第四篇「Agent、工具调用与推理服务」的下半段：讲 Agent 这类系统特有的观测对象——span、轨迹树与成本归因；OpenTelemetry GenAI 语义约定该发哪些属性、内容采集为什么要默认关；六道护栏分别拦什么；以及 Agent 特有的七种跑飞方式与对应的兜底设计。协议与约定取自 OpenTelemetry、Anthropic、MCP 的官方规范（链接在文末）。 | 2026-12-01 |

> 本文是「大模型开发」赛道 L4 的进阶篇。同阶段与同赛道前后文：
>
> - [Agent、工具调用与推理服务：把能跑的东西变成能上线的服务](../agent-and-inference-serving/index.md)
> - [给大模型系统做评测：离线评测集、判官与回归](../../L6-eval-and-cost/eval-harness/index.md)
> - [提示即代码：版本、评测集与回归门禁](../../L3-prompt-context/prompt-as-code/index.md)
> - [检索增强实战：分块、嵌入、重排，与「检索到什么就答什么」](../../L4-rag/rag-in-practice/index.md)

上一篇讲完「怎么把 Agent 跑起来」，留了一句没展开的话：**Agent 是最难测的一类系统。**

它的失败不报错。普通服务挂了会返回 500，Agent 挂了会——换个方向继续跑，多调几次工具，
最后给出一个「看起来很有道理」的答案。你在监控上看到的是：成功率没掉，延迟涨了，
token 涨了，账单涨了。**没有一个指标会说「它跑偏了」。**

这一篇讲两件事：**怎么让它跑偏的时候你能看见**（可观测），和**怎么让它跑不出圈**
（护栏）。

---

## 一、地图：Agent 的失败是「静默」的

```
普通服务失败 → 5xx / 异常栈 / 告警         ← 有信号
Agent 失败   → 换个方向 / 多调几次工具
             → 给出一个自信的错答案
             → 监控上：成功率没掉，成本在涨  ← 没信号
```

所以 Agent 的工程量，一大半花在**造信号**上。三个层次：

| 层 | 观测什么 | 回答什么问题 |
| --- | --- | --- |
| 单次调用 | 模型调用、工具调用的 span | 这一步花了多少 token、多少毫秒？ |
| 一次运行 | **轨迹树**（agent → LLM → tool） | 它为什么调了这些工具？哪一步开始偏？ |
| 一段时间 | 指标与成本归因 | 哪个功能、哪个模型、哪个租户在烧钱？ |

第三层最容易被忽略，但它决定了「账单涨了」这件事你能不能查清楚。

---

## 二、第一层：单次调用的 span

### 2.1 用 OpenTelemetry 的 GenAI 语义约定

不要自己发明字段名。OpenTelemetry 的 **GenAI 语义约定**（semantic conventions）定义了
一套跨厂商通用的属性名：任何后端（Jaeger、Grafana Tempo、Datadog、OpenSearch……）都能
读懂同一份 trace。

约定现在住在独立仓库 `open-telemetry/semantic-conventions-genai` 里——2026 年 6 月，
主仓库 `semantic-conventions` 把它们移了出去，原来的页面标注为不再维护。

### 2.2 该发哪些属性

一次模型调用，发这些：

| 属性 | 放什么 |
| --- | --- |
| `gen_ai.operation.name` | `chat` / `embeddings` / `execute_tool` / `invoke_agent` / `create_agent` |
| `gen_ai.provider.name` | `anthropic` / `openai` / …（这是**必需项**） |
| `gen_ai.request.model` | 请求的模型 id |
| `gen_ai.request.max_tokens` | 输出上限（如果你设了） |
| `gen_ai.response.model` / `gen_ai.response.id` | 实际响应的模型与请求 id |
| `gen_ai.response.finish_reasons` | 终止原因（对应上一篇讲的 `stop_reason`） |
| `gen_ai.usage.input_tokens` / `gen_ai.usage.output_tokens` | token 数 |

两个容易踩的点：

**一、`gen_ai.provider.name` 是必需的，老的 `gen_ai.system` 已被取代。** 过渡期两种都
可能出现在不同 instrumentation 里，查询时得两个都考虑。

**二、约定只记 token，不记钱。** 成本要自己算——按价格表把 token 换算成金额，写进
**你自己命名空间**里的属性（比如 `myapp.cost_usd`）。这不是约定该管的事，但它恰恰是
你最需要的那一列。

### 2.3 工具调用与 Agent 调用

工具执行是独立的一类 span：

| 属性 | 放什么 |
| --- | --- |
| `gen_ai.operation.name` | `execute_tool` |
| `gen_ai.tool.name` | 工具名 |
| `gen_ai.tool.call.id` | 这次调用的 id（对应上一篇说的「按 id 对应，不要按数组位置」） |

Agent 运行是更上层的一层：`invoke_agent` / `create_agent` span，带 `gen_ai.agent.name`。
MCP 另有自己的 span 约定，走 MCP 的调用也能接进同一张图。

### 2.4 内容采集：默认关

约定里有两个**事件**能带完整内容：`gen_ai.content.prompt` 和
`gen_ai.content.completion`。它们是 **opt-in** 的，默认不采集——这是对的，因为里面
可能有个人信息、密钥、用户的私密内容。

工程上的建议：

- **生产环境默认关**；
- 需要排查时**按 trace id 临时开**，而不是常开；
- 真要落存储，用采集器的 `redaction` 处理器把内容属性挡在写入之前；
- 需要长期留存内容用于评测时，存到**你自己控制的存储**里，并在 span 里留引用
  （约定为此提供了输入/输出引用的属性），别把内容塞进 trace 后端。

### 2.5 钉版本

约定里所有 `gen_ai.*` 属性在 2026 年仍然是 **Development** 状态——名字和结构**还会
变**。所以：

> **用，但钉版本。** 把 instrumentation 库的版本写进依赖锁文件，升级时单独做一次
> 变更评审（顺便重跑一遍评测）。

这不是保守，是因为「仪表盘和告警规则建立在字段名之上」——字段一改名，你的看板会
静悄悄地不再报警。

---

## 三、第二层：轨迹树

Agent 特有的观测对象是**轨迹**（trajectory）：一次运行里，模型调了哪些工具、传了什么
参数、拿到了什么结果、然后为什么换了方向。

Agent 的 span 树长这样：

```
invoke_agent（一次任务）
   ├── chat（规划）
   │      └── execute_tool（search_docs）
   │             └── chat（基于结果继续规划）
   │                    ├── execute_tool（get_order）
   │                    └── execute_tool（send_email）   ← 这一步出问题
   └── chat（收尾）
```

这张图能回答普通日志回答不了的问题：

- **它为什么调了 send_email？** 看它前面那次 chat 的输入输出。
- **从哪一步开始偏的？** 看第一个「结果与计划不匹配」的节点。
- **哪一步最贵？** 看每个 span 的 token 与耗时。
- **同样的任务为什么这次没调那个工具？** 对比两次的轨迹。

### 3.1 轨迹要记什么

不要记全部内容（体积、隐私、噪音）。记**结构**：

| 记什么 | 为什么 |
| --- | --- |
| 工具名 + 参数摘要 | 知道它想干什么；参数里的 PII 要脱敏 |
| 结果的**摘要**（长度、类型、错误码） | 知道拿到了什么，不必存全文 |
| 每步的 token 与耗时 | 归因成本与延迟 |
| 终止原因 | 是正常结束、撞上限、还是被拒绝 |
| 模型 id | 换代后对比轨迹 |

### 3.2 Agent 评测的两条路

Anthropic 的 Agent 评测那篇把评测分成两类，各管一件事：

| 类型 | 问什么 | 例子 |
| --- | --- | --- |
| **结果评测**（outcome） | 最终结果对不对？ | 工单是否被正确关闭；文件是否写对了 |
| **轨迹评测**（trajectory） | 过程对不对？ | 是否调了不该调的工具；参数是否合法；步骤数是否超预期 |

只有结果评测，Agent 会「蒙对」——结果对了但过程离谱（绕了 20 步、调用了不该调的
写接口）。只有轨迹评测，系统会「按规矩办事但没解决问题」。**两条都要。**

指标上，Anthropic 给了两个容易混的定义：

- `pass@k`：k 次尝试里**至少有一次**成功的概率。适合「重试一下能过」的场景。
- `pass^k`：**每一次**都成功的概率。适合「必须每次都对」的场景。

用户实际体验的是 `pass^k`——一个需要重试三次才对的 Agent，用户不会觉得它可靠。

---

## 四、第三层：成本归因

「账单涨了」要能拆到**功能**、**模型**、**租户**三个维度。做法不复杂：

```
每一跳 span 都带：模型 id、token 数、功能名、租户 id
        ↓
按维度聚合 → 成本看板
```

三件具体的事：

1. **记 token，不要只记请求数。** Agent 的成本差异主要来自步数，而步数差异主要来自
   上下文长度。只记请求数，你会看到「请求数没涨但账单涨了」却找不到原因。
2. **缓存命中要单独记。** 命中缓存的 token 和未命中的价格差着几倍，混在一起算，
   你既看不出缓存有没有生效，也算不出真实成本。
3. **按功能归因。** 「这个功能一次任务花了多少钱」比「这个模型一个月花了多少钱」
   更有用——前者能指导改提示、加护栏、限步数。

---

## 五、六道护栏

可观测让你**看见**跑偏，护栏让你**不让它跑出去**。六道，按请求的生命周期排：

| # | 护栏 | 拦什么 | 常见实现 |
| --- | --- | --- | --- |
| 1 | **输入闸** | 超长输入、越权内容、明显的注入特征 | 长度上限、租户/权限校验、模式检测 |
| 2 | **工具准入** | 这一轮不该出现的工具 | 按任务阶段动态给工具集 |
| 3 | **参数校验** | 越界的目标对象、非法参数 | Schema 校验 + 业务校验（上一篇讲的） |
| 4 | **执行确认** | 不可逆 / 对外 / 花钱的操作 | 人在环上、审批流 |
| 5 | **预算闸** | 步数、时间、token、金额 | 三个上限 + 熔断 |
| 6 | **输出闸** | 不该外泄的内容、格式不合规 | Schema 校验 + 敏感信息扫描 |

### 5.1 第 5 道最值得展开：预算闸与熔断

上一篇讲过三个上限（步数、预算、重复调用），这里补上**熔断**的判定条件：

| 触发条件 | 判定 |
| --- | --- |
| 步数超上限 | 停 |
| token / 金额超预算 | 停 |
| 同一个工具、同样的参数，连续出现 | 停（多半是死循环） |
| 工具连续失败 N 次 | 停（多半是参数错了，继续试也是错） |
| 连续多轮没有新信息 | 停（上下文里没有新东西了） |

最后一条是实践里最容易被忽略的：Agent 卡住的时候不一定在调工具，它可能在**反复改写
同一段推理**。所以除了「重复调用」，还要看「重复思考」——如果连续几轮的输入除了
时间戳没有变化，就是卡住了。

### 5.2 第 1 道的现实：注入挡不住，只能降权

上一篇说过，提示注入没有百分之百的防御。这里给一个更实际的框架：

> **把「不可信文本」和「指令」在结构上分开，并且让权限不依赖模型是否听话。**

具体三招：

- 用户输入、检索文档、工具返回值、第三方 MCP 的工具描述——**全部当数据，不当指令**；
- 工具返回值**不写回系统提示**，只作为对话内容返回；
- 权限在执行器侧判定，模型说「要删这个文件」时执行器照样检查这件事是否被允许。

最后一条是唯一真正有效的防线：**模型被注入最多是「建议错动作」，而不是「做错动作」**。

---

## 六、Agent 特有的七种跑飞

把上面所有东西落成一张排查表：

| 症状 | 大概率原因 | 先查什么 |
| --- | --- | --- |
| 反复调同一个工具 | 工具返回值没被理解，或者结果里没有它需要的字段 | 看那次调用的**结果**（是不是空、是不是格式不对） |
| 越权调用 | 工具集给太宽 | 这一轮给了哪些工具？ |
| 跑了很多步没结果 | 上下文里缺少关键约束 | 轨迹里的早期 prompt 是不是被裁掉了 |
| 答案自信但错的 | 工具结果被模型误读了 | 看模型有没有在工具结果上做无依据的推断 |
| 成本突然涨 | 步数变多或上下文变长 | 每步的 token 数曲线 |
| 同样的任务结果不一样 | 采样随机 + 轨迹分叉 | 对比两次轨迹的第一个分叉点 |
| 半夜一批任务全失败 | 依赖的外部系统挂了 | 工具调用里的错误码 |

这张表的价值在于：**每一行都能落到一个可观测的字段上**，不需要「感觉它最近有点怪」。

---

## 七、边界与小结

本文讲的是**跑起来之后**。它没讲：

- 工具协议本身、权限模型 → [Agent、工具调用与推理服务](../agent-and-inference-serving/index.md)
- 评测集怎么建、判官怎么用 → [评测体系](../../L6-eval-and-cost/eval-harness/index.md)
- 提示怎么版本化与回归 → [提示即代码](../../L3-prompt-context/prompt-as-code/index.md)
- 自建推理服务的旋钮 → [推理服务](../agent-and-inference-serving/index.md)

七条带走的：

1. **Agent 的失败是静默的**，所以观测的重点是「造信号」，不是「记日志」。
2. **用 OpenTelemetry 的 GenAI 语义约定**：`gen_ai.operation.name`、
   `gen_ai.provider.name`、`gen_ai.request.model`、`gen_ai.usage.*` 记 token；
   **成本自己算**。
3. **内容采集默认关**，按需临时开，落存储前先脱敏。
4. **约定还在 Development**，用但要钉版本；升级 instrumentation 要单独评审。
5. **轨迹树比日志有用得多**：结果评测管「对不对」，轨迹评测管「过程对不对」，
   两条都要。
6. **六道护栏**：输入闸、工具准入、参数校验、执行确认、预算闸、输出闸。
7. **注入挡不住，只能降权**：权限必须在执行器侧。

最后一句总结这一篇：**Agent 的可靠性不来自更强的模型，来自「它偏了你能看见、
它跑出去你拦得住」。** 这两件事都是工程活，不是模型能力问题。

---

## 引用

本文涉及的协议、约定与口径，取自以下官方文档（核对时间：2026-12-01）：

| 事实 | 出处 |
| --- | --- |
| GenAI 语义约定的属性名（`gen_ai.operation.name`、`gen_ai.provider.name`、`gen_ai.request.model`、`gen_ai.usage.*`、`gen_ai.response.*`、`gen_ai.tool.*`、`gen_ai.agent.name`） | [OpenTelemetry — semantic-conventions-genai](https://github.com/open-telemetry/semantic-conventions-genai) |
| 约定迁出主仓库（2026 年 6 月）、属性仍为 Development 状态 | 同上 |
| 内容属性（prompt / completion）默认不采集、可选开启 | 同上 |
| 指标（`gen_ai.client.operation.duration`、token usage、服务端首 token 延迟等） | 同上 |
| MCP 的 span 约定 | 同上（MCP 章节） |
| Agent 评测术语（task / trial / grader / transcript / outcome / harness）、结果评测与轨迹评测、`pass@k` 与 `pass^k` | [Anthropic — Agent evals](https://platform.claude.com/docs/en/build-with-claude/agent-evals) |
| workflow 与 agent 的区分、编排模式 | [Anthropic — Building effective agents](https://platform.claude.com/docs/en/build-with-claude/building-effective-agents) |
| 工具结果按 id 对应、工具执行错误作为结果返回 | [Anthropic — Handle tool calls](https://platform.claude.com/docs/en/agents-and-tools/tool-use/handle-tool-calls) |
| MCP 的两类错误、人在环上、不可信注解按不可信处理 | [MCP — Tools 规范](https://modelcontextprotocol.io/specification/latest/server/tools) |
| 工具调用协议与 `stop_reason` 取值 | [Anthropic — Tool use](https://platform.claude.com/docs/en/agents-and-tools/tool-use/overview) |
| 工具定义带来的系统提示开销（Opus 5.5 在 `tool_choice` 为 auto/none 时为 286 token） | [Anthropic — Pricing](https://platform.claude.com/docs/en/about-claude/pricing) |
| 站内《Agent、工具调用与推理服务》 | 站内 [同阶段起步篇](../agent-and-inference-serving/index.md) |
