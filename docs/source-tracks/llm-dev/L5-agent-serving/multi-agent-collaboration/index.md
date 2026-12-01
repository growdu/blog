---
description: "什么时候该上多智能体？这一篇用 Anthropic 的官方工程文章和 OpenAI Agents SDK 的实际 API 讲清三种编排形态（supervisor / handoff / agent-as-tool）、成本倍数从哪来、上下文怎么隔离，以及哪些任务官方明确说别用多智能体。"
---
# 多智能体协作：supervisor、专家并行与 handoff

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 深挖文。讲多智能体系统到底怎么搭：Anthropic 官方多智能体工程文章里的 orchestrator-worker 架构与上下文隔离做法、OpenAI Agents SDK 的 handoff / input_filter / agent-as-tool 三种机制的准确语义、guardrail 的 tripwire 熔断、以及 MCP 作为工具生态的当前规范状态。文中所有类名、字段名、默认值与官方数字取自官方文档和官方源码仓库（核对时间 2026-12-01），官方未给出的口径一律标注为推算或通用做法。 | 2026-12-01 |

> 本文是「大模型开发」赛道 L5 阶段的第三篇。同阶段前两篇：
>
> - [Agent、工具调用与推理服务：把能跑的东西变成能上线的服务](./agent-and-inference-serving/index.md)
> - [Agent 的可观测与护栏：多步任务怎么不跑飞](./agent-observability-and-guardrails/index.md)

单智能体跑得好好的，为什么要拆成一群？

这个问题问反了。正确的问题是：**你的任务里，哪些部分是可以真正并行的？**

如果答案是「没有」，那多智能体就是纯成本。
如果答案是「一大半」，那多智能体可能是正解。

这一篇讲清楚三件事：**官方怎么定义多智能体、代码里怎么搭、成本和边界在哪。**

---

## 一、地图：先看官方给出的适用条件

Anthropic 有一篇讲多智能体研究系统的工程文章（官方标题 *How we built our multi-agent
research system*，发布于 2025-06-13），里面给出的适用条件比任何二手解读都清楚。

### 1.1 什么时候适合

官方正面列举的三条：

1. **heavy parallelization**（可大量并行的任务）；
2. **information that exceeds single context windows**（信息量超过单个上下文窗口）；
3. **interfacing with numerous complex tools**（要对接大量复杂工具）。

再补一条官方对研究类任务的具体描述：研究任务要求「能随着调查展开而转向、或探索旁支关联」，
模型要自主运行很多轮——**线性的一次性流水线处理不了这类任务**。

### 1.2 什么时候不适合

官方明确列了**两类**「今天还不适合」的场景：

| 不适合 | 官方理由 |
| --- | --- |
| **所有 agent 需要共享同一份上下文** | 隔离上下文正是多智能体的机制前提 |
| **agent 之间有大量相互依赖** | 拆开就没法串起来 |
| **多数编码类任务** | 官方举的例子：「可真正并行的子任务比研究任务少」 |
| **实时协调与委派** | 官方原话：LLM agent「**目前还不太擅长**实时地相互协调与委派」 |

最后一条特别值得注意：**多智能体在「实时协调」上是被官方承认的短板。**
这跟你听到的「多智能体是未来」是相反的判断——那是指**广度优先的并行探索**，
不是指「让一群 agent 实时开会」。

> 注意「编码类任务」那条是官方举的 **for instance**（举例），不是绝对禁令。
> 但结合「可并行子任务少」这个理由，做工程编排时要对多智能体保持怀疑。

### 1.3 OpenAI 的同一件事，结论一致

OpenAI 官方 PDF《A practical guide to building agents》里的表述更直白：

> 我们的总体建议是**先最大化单个 agent 的能力**。更多 agent 常常引入额外的复杂度和开销，
> 而一个工具和概念分离良好的单 agent 通常就够用了。

它给的拆多 agent 的三条判据：

| 判据 | 说明 |
| --- | --- |
| **复杂逻辑** | 提示里 if-then-else 分支太多 |
| **工具过载** | 官方说法：有些 agent 管 10 个以上清晰工具就吃力，另一些超过 15 个定义良好的工具就崩 |
| **提示/指令复杂到难以拆分** | 拆了也讲不清 |

最后一句「**a deterministic solution may suffice**」（确定性方案也许就够了）
更值得贴在墙上——**在决定上 agent 之前，先确认这个任务真的需要 agent。**

---

## 二、三种编排形态，代码里长什么样

OpenAI Agents SDK 里，官方明确区分了三种形态。它们**不是三种风格，是三种控制权归属**。

### 2.1 官方选型对照表

| Pattern | 怎么运作 | 什么时候用 |
| --- | --- | --- |
| **Agents as tools** | manager 保持对话控制，通过 `Agent.as_tool()` 调用专家 agent | 你希望**一个 agent 拥有最终答案**、合并多个专家输出、或在一处集中执行 guardrails |
| **Handoffs** | triage agent 路由，专精 agent 成为本回合的 active agent | 你希望**专家直接回复用户**、保持提示聚焦、或切换 active instructions 而无需 manager 复述结果 |

官方说两者**可组合**：triage agent 先 handoff，被交接的 specialist 再把别的 agent 当工具用。

### 2.2 handoff：控制权转移

```python
from agents import Agent, handoff

billing = Agent(name="billing_agent", instructions="处理账单与退款")

triage = Agent(
    name="triage",
    instructions="判断用户问题属于账单还是技术支持，不确定就问清楚。",
    handoffs=[handoff(billing, tool_name_override="transfer_to_billing")],
)
```

语义要点：**「handoff 之后，专精 agent 成为本回合的 active agent」**——
它直接回复用户。

handoff 的可选参数：

| 参数 | 作用 |
| --- | --- |
| `tool_name_override` | 改工具名（默认是 `transfer_to_<agent_name>`） |
| `tool_description_override` | 改工具描述 |
| `on_handoff` | 交接回调 |
| `input_type` | 让模型在交接时**额外产出结构化元数据**（如 reason / priority） |
| `input_filter` | 上下文过滤（见 §2.4） |
| `is_enabled` | bool 或返回 bool 的函数，**运行时开关** |
| `nest_handoff_history` | 嵌套交接历史 |

`input_type` 是这里最有意思的一个：它让模型在交接的**同时**说明理由，
这个理由会作为结构化数据传给接收方。**这比让接收方去猜「为什么把活派给我」可靠得多。**

### 2.3 agent-as-tool：控制权不移交

```python
from agents import Agent

researcher = Agent(name="researcher", instructions="检索资料并给出结论")

manager = Agent(
    name="manager",
    instructions="协调专家，汇总成最终答案。",
    tools=[researcher.as_tool("research", "检索资料")],
)
```

语义：**manager 始终持有对话和最终答案。**
专家的输出回到 manager，manager 负责综合。

官方选型表里那句「**or enforce guardrails in a single place**」是关键差别：
把多个 agent 装进一个 manager，护栏只需要写一遍。

### 2.4 input_filter：上下文隔离

**这是 handoff 里最容易被忽略的机制。**

官方原文：handoff 发生时，**新 agent 会看到全部历史对话**，就像它接管了这次对话。
如果你想改变这一点，就设 `input_filter`。

过滤器签名：

```python
(HandoffInputData) -> HandoffInputData
```

`HandoffInputData` 有五个字段：

| 字段 | 内容 |
| --- | --- |
| `input_history` | 完整输入历史 |
| `pre_handoff_items` | 交接前的条目 |
| `new_items` | 交接后新增的条目 |
| `input_items` | 整体输入条目 |
| `run_context` | 运行上下文 |

内置的现成过滤器在 `agents.extensions.handoff_filters`，例如 `remove_all_tools`。

run 级也能设：`RunConfig.handoff_input_filter`。
**优先级：per-handoff 的 `input_filter` 优先。**

还有一个相关开关 `nest_handoff_history`——
默认 handoff **不转移对话**，接收方仍看到全部历史；
`nest_handoff_history` 改变这个默认行为。

### 2.5 三种机制的边界

| | 对话所有权 | 谁给最终答案 | 上下文默认 |
| --- | --- | --- | --- |
| **handoff** | 转移给专家 | 专家 | 专家看到全部历史 |
| **agent-as-tool** | 不转移 | manager | manager 看到全部 |
| **input_filter** | — | — | 交接时裁剪可见历史 |

**一句话记住三者**：handoff 是「你接着说」，agent-as-tool 是「你去问完再汇报」，
input_filter 是「交接时别把整本日记都带过去」。

---

## 三、官方实现：orchestrator-worker

Anthropic 那篇研究系统的架构，官方叫 **orchestrator-worker pattern**：

> 一个 lead agent 协调整个流程，同时把工作委派给并行运行的专精 subagent。

### 3.1 为什么这么设计能work

官方的解释很直白，值得原样记住：

> 搜索的本质是压缩……Subagent 通过**并行使用自己的上下文窗口**来实现压缩，
> 在把最重要的 token 浓缩给 lead research agent 之前，同时探索问题的不同侧面。

关键词是 **separation of concerns**（关注点分离）——不同的工具、不同的提示、
不同的探索路径，这**降低了路径依赖**。

subagent 因此被官方称为「**intelligent filters**」：它们各自消化大量原始材料，
只把结论交回去。

### 3.2 两条具体的工程做法

官方在附录里给了两条很实用的做法：

**做法一：长会话靠「新上下文」续命。**
上下文接近上限时，agent 可以 spawn 一个**干净上下文的新 subagent**，
通过谨慎的 handoff 保持连续性，并从外部 memory 取回研究计划。

**做法二：subagent 输出直接写文件系统。**
官方原话：把 subagent 输出写到文件系统，**以最小化「传话游戏」（game of telephone）**。

这条特别值得抄。理由是：大段输出留在对话历史里，会被反复复制，
既浪费 token 又让信息逐级失真。落到文件系统后只回传一个引用。

> 落地：**产物写存储，回传引用。** 这条对任何多 agent 系统都成立，
> 不限于研究场景。

### 3.3 Anthropic 官方上下文工程的另一份材料

《Effective context engineering for AI agents》（2025-09-29）给出**上下文层面**的三选一：

| 手段 | 适合 |
| --- | --- |
| **Compaction**（压缩） | 需要大量来回的任务，维持对话流 |
| **Structured note-taking**（结构化笔记 / agentic memory） | 有清晰里程碑的迭代式开发 |
| **Sub-agent architectures** | 复杂研究与分析，**并行探索有回报**的场景 |

它还给了 subagent 的量级口径：**每个 subagent 可能探索几万 token，
但只返回 1,000–2,000 token 的凝练摘要。**

这个 1,000–2,000 的区间，是你在设计多 agent 上下文预算时最该记住的数字：
**subagent 的价值就在于压缩比**。如果你的 subagent 返回 20,000 token，
那它基本就是个普通函数调用，多 agent 的收益就没了。

---

## 四、成本：倍数从哪来

### 4.1 官方的两个数字

Anthropic 官方文章的原话：

> 在我们的数据里，agent 通常消耗大约 **chat 交互的 4 倍** token，
> 而**多智能体系统消耗大约 chat 的 15 倍** token。

**基准都是 chat，不是单智能体。** 官方文章**从未**给出「多智能体是单智能体的 N 倍」这种说法。

如果你要写这个换算，得标清楚：

| 说法 | 状态 |
| --- | --- |
| 多智能体 = chat 的 15× | **官方口径** |
| agent = chat 的 4× | **官方口径** |
| 多智能体 = 单智能体的 3.75× | **据上面两项推算**（15÷4），**官方未直接给出** |

### 4.2 官方的成本门槛

多智能体不是「贵一点」，是**贵一个数量级**。官方自己把这件事写成一等约束：

> 这些架构会快速烧掉 token。**要让多智能体在经济上可行，
> 任务本身的价值必须高到足以支付增量性能带来的成本。**

所以「什么时候该上多智能体」的判据可以写成一个不等式：

```
任务价值 > 多智能体相对单智能体的增量成本
```

不是「任务复杂」就够了，是**任务复杂且值钱**。

### 4.3 token 用量是主要性能杠杆

在公开 benchmark **BrowseComp** 上，官方说「三个因素解释了 95% 的性能方差」，
其中 **token 使用量单独解释了 80%**。另外两个是工具调用次数与模型选择。

还有一条官方论断：

> 升级到 Claude Sonnet 4 带来的性能提升，**大于**把 Claude Sonnet 3.7 的 token 预算翻倍。

这两条合起来的意思是：**多 agent 系统里，"多花 token"本身就是一个有效的优化手段，
但"换更便宜的模型 + 多花 token"往往比"用贵模型少花 token"划算。**

（BrowseComp 是 OpenAI 的公开 benchmark，但「95% / 80%」这两个数是 Anthropic 在自己
的实验里对该 benchmark 的分析，属于**他方数据**，不要当成本站实测。）

### 4.4 官方给的性能对比（注意口径）

官方原话：

> 一个以 **Claude Opus 4 作 lead agent、Claude Sonnet 4 作 subagent** 的多智能体系统，
> 在我们的**内部研究评测**上，比 **single-agent Claude Opus 4 高出 90.2%**。

三个限定必须一起写：

1. 主/子模型组合（Opus 4 lead + Sonnet 4 subagents）；
2. 对照组是 **single-agent Claude Opus 4**；
3. 评测集是 **Anthropic 内部研究评测**，不是公开 benchmark。

**不要写成「在 BrowseComp 上提升 90.2%」**——那是两个不同的东西。

### 4.5 OpenAI 侧的并发上限

Responses API 上的 hosted multi-agent（beta）有一个官方参数：

| 参数 | 默认 | 官方推荐 | 统计口径 |
| --- | --- | --- | --- |
| `max_concurrent_subagents` | **3** | **3** | **整棵树**的活跃 subagent（**不含 root**） |

「整棵树」这个口径意味着：**孙 agent 也占额度**，不只是直接子 agent。

官方同时提醒：加 subagent 会增加 token 用量，且**对以下任务可能收益不大**：

- 依赖**单一有序推理链**的任务；
- 需要**频繁写入共享可变状态**的任务；
- 已经被**一个慢速外部操作**主导的任务。

这三条是「什么时候别用多智能体」的第三组判据，比前面两家的说法更具体。

---

## 五、工具层：MCP 的当前状态

多智能体系统里，subagent 通常有各自的工具集。工具怎么接？现在的事实口径。

### 5.1 当前规范版本

**MCP 当前最新规范版本是 `2026-07-28`。**
历史版本依次为 `2025-11-25`、`2025-06-18`、`2025-03-26`、`2024-11-05`。

### 5.2 传输方式：现在只有两种

| 传输 | 说明 |
| --- | --- |
| **stdio** | 换行分隔的消息，走 client 启动的子进程的标准输入输出 |
| **Streamable HTTP** | 每条消息是一个 HTTP POST 到单一 MCP 端点，回复可以是 JSON 对象或 request-scoped SSE 流 |

**旧版 HTTP+SSE 传输在 `2026-07-28` 被正式标记为 Deprecated。**

### 5.3 2026-07-28 的三个重大变更

| 变更 | 内容 |
| --- | --- |
| **无状态化** | 移除了 `initialize` / `notifications/initialized` 握手；每个请求在 `_meta` 中自带协议版本与 client capabilities |
| **强制 `server/discover`** | 新增必选 RPC，用于能力发现 |
| **移除会话** | 去掉了 protocol-level sessions 与 `Mcp-Session-Id` 头 |

另外：**Roots、Sampling、Logging 三个特性被标记 Deprecated。**

> 这三条对写代码有直接影响：**别再写 `initialize` 握手流程**，
> 也别依赖 `Mcp-Session-Id` 来维持状态。

### 5.4 原语与角色

三个 server 原语：**Tools**（可执行函数）、**Resources**（上下文数据源）、**Prompts**（可复用模板）。
client 侧原语：**Elicitation**（服务端向用户索取额外信息）。

三个参与者：

| 角色 | 是什么 |
| --- | --- |
| **MCP Host** | AI 应用（如 Claude Code / Claude Desktop / VS Code），协调管理一个或多个 MCP client |
| **MCP Client** | 与某个 MCP server 保持专用连接的组件 |
| **MCP Server** | 提供上下文的程序，可本地可远程 |

### 5.5 SDK 包名（这里最容易写错）

| 语言 | 包名 | 备注 |
| --- | --- | --- |
| **Python** | **`mcp`** | 要求 **Python 3.11+**；安装 `mcp[cli]` 会带 `mcp dev` / `mcp run` / `mcp install` 命令 |
| **TypeScript** | **`@modelcontextprotocol/server`** + **`@modelcontextprotocol/client`** | **v2 已拆分**；旧的 `@modelcontextprotocol/sdk` 是 **v1.x 分支** |

TS 那边 v2 发布于 2026-07-27，旧包至少继续接收 bug fix 与安全更新六个月。
**写 `npm i @modelcontextprotocol/sdk` 在 2026-12 已经不是最新状态。**

### 5.6 授权：OAuth 2.1

| 要点 | 内容 |
| --- | --- |
| 是否必需 | **可选**（OPTIONAL），且只对 **HTTP 类传输**定义 |
| stdio | **SHOULD NOT** 遵循此授权规范，应从环境变量取凭证 |
| 基准 | **OAuth 2.1**（引用 `draft-ietf-oauth-v2-1-13`，是 IETF draft，**还不是 RFC**） |
| 角色 | MCP server 扮演 OAuth 2.1 **resource server**，MCP client 扮演 client，授权服务器独立 |
| 发现 | server **MUST** 实现 RFC9728 Protected Resource Metadata；client **MUST** 用它做授权服务器发现 |
| token 传递 | access token **MUST NOT** 出现在 URI query string 里 |
| 资源指示 | client **MUST** 实现 RFC8707 resource indicators（`resource` 参数须同时出现在授权请求与 token 请求中） |

`2026-07-28` 的授权新变化：**OAuth 2.0 Dynamic Client Registration（RFC7591）被标记 Deprecated**，
官方推荐改用 **Client ID Metadata Documents**（DCR 仅保留向后兼容）；
新增 step-up authorization 流程与 scope challenge 处理。

---

## 六、护栏：guardrail 与 tripwire

多 agent 系统里，护栏不能只在一个地方。OpenAI Agents SDK 的机制名是 **guardrails**，
熔断机制叫 **tripwire**。

### 6.1 三类 agent 级护栏

| 类型 | 作用范围 |
| --- | --- |
| **Input guardrails** | 只对链路中**第一个** agent 生效 |
| **Output guardrails** | 只对**产出最终输出**的 agent 生效 |
| **Tool guardrails** | **每次调用 function tool 都跑**（含 local MCP tool） |

**「只对第一个 agent 生效」和「只对最终输出的 agent 生效」这两条限定非常重要。**
在一个 5 个 agent 的系统里，中间 agent 的输入输出**没有护栏覆盖**——
除非你用 tool guardrails。

### 6.2 tripwire 的流程

```
guardrail 函数返回 GuardrailFunctionOutput(output_info=..., tripwire_triggered=bool)
        ↓
SDK 检查 .tripwire_triggered
        ↓
为 true → 立刻抛异常并中止 agent 执行
```

异常类：

| 场景 | 异常类 |
| --- | --- |
| 输入 | `InputGuardrailTripwireTriggered` |
| 输出 | `OutputGuardrailTripwireTriggered` |
| 工具输入 | `ToolInputGuardrailTripwireTriggered` |
| 工具输出 | `ToolOutputGuardrailTripwireTriggered` |

### 6.3 一个容易写反的点：并行 vs 阻塞

**input guardrail 默认是并行的**（`run_in_parallel=True`）：

| 模式 | 参数 | 行为 | 代价 |
| --- | --- | --- | --- |
| **并行**（默认） | `run_in_parallel=True` | 与 agent 同时跑 | 延迟低，但**可能已经消耗了 token 才被拦下** |
| **阻塞** | `run_in_parallel=False` | guardrail 先跑完 | **省 token、避免工具副作用** |

**默认的并行模式有一个真实风险**：guardrail 和 agent 同时跑，
agent 可能已经开始调工具了，而 guardrail 还没判定完。
**有副作用的工具（发邮件、扣款、写库）应该用阻塞模式。**

output guardrail 始终在 agent 完成后运行，**不支持 `run_in_parallel`**。

### 6.4 装饰器

```python
@input_guardrail
@output_guardrail
@tool_input_guardrail
@tool_output_guardrail
```

---

## 七、Responses API 与 Agents SDK 的关系

这一节容易被写错，官方文档写得很清楚。

**Agents SDK 默认走 Responses API。** 官方原话：

> SDK 出厂支持两种 OpenAI 模型接入方式：
> - **推荐**：`OpenAIResponsesModel`，调用新的 Responses API；
> - `OpenAIChatCompletionsModel`，调用 Chat Completions API。
>
> SDK **默认使用 Responses API**。

官方还建议优先用 Responses，理由是很多第三方 provider 还不支持 Responses。

**若干能力是 Responses-only 的**（在 Chat Completions 上会被拒）：

- `ToolSearchTool`
- `tool_namespace()`
- `@function_tool(defer_loading=True)`
- `ProgrammaticToolCallingTool`
- `tool_choice="programmatic_tool_calling"`

### 7.1 三层不是一回事

官方新文档把 agent 相关的东西分成**三层**，很容易混：

| 你想做什么 | 从哪开始 |
| --- | --- |
| 用 OpenAI 托管的 Codex harness 跑 agent | **Agents API** |
| 在自己的应用里控制 agent loop，用可复用的 agents / tools / handoffs | **Agents SDK** |
| 直接处理模型响应，自己控制集成 | **Responses API** |

集成成本：Agents API **低** / Agents SDK **中** / Responses API **高**。

官方对 Agents SDK 的定位原话：

> 当你的服务器拥有部署、工具实现、状态存储和审批决策的控制权，
> 而 SDK 负责跑 agent loop 并调用这些工具时，用 SDK 这条路。

**这三层和 §2 的三种编排形态是不同维度**：
层次说的是「谁跑 agent loop」，形态说的是「多个 agent 之间怎么协作」。

### 7.2 hosted multi-agent（beta）与 SDK 层的 handoff 是两回事

Responses API 层有一套**托管的多智能体（beta）**：

| 项目 | 值 |
| --- | --- |
| 开关 | `multi_agent.enabled=true` + beta header `OpenAI-Beta: responses_multi_agent=v1` |
| root agent 名字 | **`/root`** |
| 协作动作 | `spawn_agent`、`send_message`、`followup_task`、`wait_agent`、`interrupt_agent`、`list_agents` |

**这套和 SDK 层的 handoff / as_tool 不是一回事**，别混写。

---

## 八、prompt 该怎么写

Anthropic 官方给了 **8 条**原则（官方小标题），这里挑最有实操价值的四条。

### 8.1 教编排者怎么委派

每个 subagent 需要四样东西：

1. **objective**（目标）；
2. **output format**（输出格式）；
3. **工具与来源指引**（用什么工具、去哪找）；
4. **清晰的任务边界**（什么不归我管）。

官方说，一开始只写「research the semiconductor shortage」这种简短指令，
会导致**重复劳动**——多个 subagent 干同一件事。

### 8.2 按查询复杂度分配工作量

官方把分级规则直接写进提示：

| 查询类型 | 配置 |
| --- | --- |
| 简单事实查询 | **1 个 agent / 3–10 次工具调用** |
| 直接对比 | **2–4 个 subagents / 每个 10–15 次调用** |
| 复杂研究 | **10+ 个 subagents**，且职责清晰划分 |

这条是**可以直接抄进提示的**。

### 8.3 工具描述质量决定成败

官方的说法很硬：agent-tool 接口和 HCI 一样重要；
**差的工具描述会把 agent 引向完全错误的方向**。

官方还提到用 MCP server 接外部工具，但警告「agent 遇到的陌生工具，
描述质量参差不齐」。

另外官方做了个 **tool-testing agent**：拿到有缺陷的 MCP 工具就去用、改写描述——
这个优化让后续 agent 的**任务完成时间下降 40%**。

（40% 是 Anthropic 自述的内部数据，不是第三方 benchmark。）

### 8.4 并行化两种

| 层级 | 做法 | 官方效果 |
| --- | --- | --- |
| lead agent | **同时起 3–5 个 subagents** | 复杂查询的研究时间**最多缩短 90%** |
| subagent | **同时用 3+ 个工具** | 同上 |

（同样是 Anthropic 自述的内部数据。）

官方的总结句值得抄：

> 好的提示不只是严格的指令，而是**协作的框架**——
> 它定义分工、问题解决方式和努力预算。

---

## 九、一份落地清单

**先问该不该做**

- [ ] 任务能真正并行吗？（官方：不共享上下文、无大量相互依赖）
- [ ] 任务价值撑得住 15× 的 token 量级吗？
- [ ] 是不是确定性代码就够了？（官方：`a deterministic solution may suffice`）

**选形态**

- [ ] 要一个 agent 持有最终答案 → **agent-as-tool**（护栏集中在一处）
- [ ] 要专家直接回用户 → **handoff**
- [ ] 交接时别带整本历史 → **input_filter`（per-handoff 优先于 run 级）
- [ ] 让模型交接时说明理由 → `input_type`

**控成本**

- [ ] 每个 subagent 的返回控制在 **1,000–2,000 token** 量级（官方口径）
- [ ] 大产物**写文件系统**，只回传引用（官方：减少「传话游戏」）
- [ ] `max_concurrent_subagents` 按**整棵树**算，不是直接子 agent 数

**挂护栏**

- [ ] 中间 agent 用 **tool guardrails** 补位（input/output guardrail 只覆盖首尾）
- [ ] **有副作用的工具用阻塞模式**（`run_in_parallel=False`）

**接工具**

- [ ] MCP 按 **`2026-07-28`** 规范写：不写 `initialize` 握手，不依赖 `Mcp-Session-Id`
- [ ] TS 用 **`@modelcontextprotocol/server`** + **`/client`**（不是旧的 `/sdk`）
- [ ] HTTP 传输走 OAuth 2.1 + RFC9728 发现；stdio 从环境变量取凭证

---

## 十、边界与小结

1. **多智能体的判据是「可并行」和「任务值钱」，不是「任务复杂」。**
   官方两条硬边界：所有 agent 需要共享上下文、agent 之间有大量相互依赖——都不适合。

2. **三种形态的区别是控制权归属。**
   handoff 转移对话（专家直接回用户），agent-as-tool 不转移（manager 持有最终答案），
   input_filter 决定交接时对方能看到多少历史。

3. **成本是数量级差异，不是百分比差异。**
   官方口径：多智能体 = chat 的 15×，agent = chat 的 4×。
   「多智能体比单智能体贵 3.75×」是推算，官方没说过。

4. **subagent 的价值就是压缩比。**
   官方口径：探索几万 token，返回 1,000–2,000 token 摘要。
   返回一大坨，多智能体就白拆了。

5. **MCP 刚改过规范（`2026-07-28`）**，无状态化 + 强制 `server/discover`；
   TS SDK 已拆包。按旧文档写的握手流程现在跑不通。

---

## 引用

本文涉及的类名、字段名、默认值与官方数字，取自以下官方文档与官方源码仓库
（核对时间：2026-12-01）：

| 事实 | 出处 |
| --- | --- |
| 多智能体适用条件、不适用场景、orchestrator-worker 架构、上下文隔离、文件系统产物、prompt 八原则、4×/15× token、90.2%、BrowseComp 方差分析、20–50 案例起步 | [Anthropic — How we built our multi-agent research system](https://www.anthropic.com/research/multi-agent-research-system) |
| 五种模式（prompt chaining / routing / parallelization / orchestrator-workers / evaluator-optimizer）、workflows 与 agents 的二分、「先找最简方案」 | [Anthropic — Building effective agents](https://www.anthropic.com/research/building-effective-agents) |
| 上下文三选一（compaction / structured note-taking / sub-agent architectures）、subagent 返回 1,000–2,000 token | [Anthropic — Effective context engineering for AI agents](https://www.anthropic.com/research/effective-context-engineering-for-ai-agents) |
| handoff / `handoff()` / `HandoffInputData` 五字段 / `input_filter` / `nest_handoff_history` / `Agent.as_tool()` / agents-as-tools 与 handoffs 选型表 | [OpenAI Agents SDK — Handoffs](https://openai.github.io/openai-agents-python/handoffs/)、[multi_agent.md](https://github.com/openai/openai-agents-python/blob/main/docs/multi_agent.md) |
| guardrails / tripwire / 四类异常 / `run_in_parallel` 默认并行 | [OpenAI Agents SDK — Guardrails](https://openai.github.io/openai-agents-python/guardrails/)、[guardrails.md](https://github.com/openai/openai-agents-python/blob/main/docs/guardrails.md) |
| Agents SDK 默认 Responses API、Responses-only 能力、三层选型表、hosted multi-agent 的 beta 头与六个动作、`max_concurrent_subagents` 默认 3 | [OpenAI — Agents guide](https://developers.openai.com/api/docs/guides/agents.md)、[Agents SDK models](https://github.com/openai/openai-agents-python/blob/main/docs/models/index.md) |
| 「先最大化单 agent」、三条拆多 agent 判据、`deterministic solution may suffice` | [OpenAI — A practical guide to building agents](https://cdn.openai.com/business-guides-and-resources/a-practical-guide-to-building-agents.pdf) |
| MCP `2026-07-28` 规范、无状态化、`server/discover`、两种传输、HTTP+SSE 弃用、原语与角色 | [MCP — Changelog](https://modelcontextprotocol.io/specification/2026-07-28/changelog.md)、[Transports](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports.md)、[Architecture](https://modelcontextprotocol.io/docs/2026-07-28/learn/architecture.md) |
| Python SDK 包名 `mcp` 与 3.11+ 要求、TS v2 拆包为 `@modelcontextprotocol/server` + `/client` | [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)、[MCP TypeScript SDK](https://github.com/modelcontextprotocol/typescript-sdk) |
| OAuth 2.1、RFC9728、RFC8707、RFC9207、DCR 弃用与 Client ID Metadata Documents | [MCP — Authorization](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization.md) |

> 注：文中 90.2% / 80% / 95% / 40% / 90% 均为 **Anthropic 官方文章自述的内部数据**，
> 不是第三方 benchmark，也不构成本站实测。其中 15× 与 4× 的基准是 chat 交互，
> 「3.75×」一节明确标注为推算。
