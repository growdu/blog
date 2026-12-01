---
description: "评测集从哪来？这一篇讲数据飞轮的四个环节：生产日志挖用例、边界用例三类桶、评测集成熟度怎么分级、以及把评测结果送回提示与模型的闭环。重点是评测平台本身正在换代。"
---
# 数据飞轮：从生产日志到可回归的评测集

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 深挖文。讲评测集怎么持续长大：从生产日志挖用例、边界用例该覆盖哪三类、评测集怎么分成熟度、人工标注与模型判官怎么配、以及「评完之后怎么把结论送回提示与模型」这个闭环。文中引用的评测方法、判官分类、保留期与平台状态取自官方文档与官方博客（核对时间 2026-12-01）；「数据飞轮」本身无官方标准定义，已在文中标注为业界通用实践。 | 2026-12-01 |

> 本文是「大模型开发」赛道 L6 阶段的第三篇。同阶段前两篇：
>
> - [给大模型系统做评测：离线评测集、判官与回归](./eval-harness/index.md)
> - [算清大模型的账：token 成本、单位经济学与模型分流](./cost-model-and-routing/index.md)

上一篇讲评测怎么跑。这一篇讲**评测集本身怎么长大**。

为什么这件事值得单独一篇？因为它决定了一个系统的**长期天花板**：

- 评测集固定不变 → 系统在你看不到的地方悄悄退化，你不知道；
- 评测集随真实失败增长 → 系统跟着真实世界一起进化。

这就是所谓「数据飞轮」的直觉。但先说清楚一件事：

> **「数据飞轮」没有任何官方标准或官方定义。** 它是业界通用实践的说法。
> 下面引用的都是它周边**有官方出处的组成部分**，框架本身不是官方框架。

---

## 一、地图：飞轮的四个环节

```
    ① 生产日志 ──挖用例──▶ ② 评测集 ──跑评测──▶ ③ 评测结果
         ▲                                          │
         │                                          ▼
         └──── ④ 反馈回提示/模型 ◀── 分析与标注 ◀─┘
```

四个环节分别对应四个问题：

| 环节 | 问题 | 谁回答 |
| --- | --- | --- |
| ① 挖用例 | 从哪找评测用例？ | 官方：**从你自己的日志里挖** |
| ② 建集 | 评测集该覆盖什么？ | 官方：三类**边界用例桶** |
| ③ 判分 | 谁来判分？ | 官方：三类 grader + **成对比较** |
| ④ 回流 | 结果怎么变成改进？ | 官方：从失败案例回推提示与模型 |

第 ④ 环节是最容易断的——大部分团队停在第 ③ 环节，
评测跑完生成一张报告，然后**没人把结论送回提示词**。

---

## 二、环节一：从生产日志挖用例

### 2.1 官方的原话

OpenAI 官方评测最佳实践文档里有一句非常直接：

> **Log everything: Log as you develop so you can mine your logs for good eval cases.**

翻译过来就是：**开发时就全量记日志，这样你才能从日志里挖出好的评测用例。**

这跟「日志要脱敏、要控制成本」是冲突的。官方 Cookbook 里那篇
《Eval Driven System Design》（页面自标 **archived**）把话说得更重：

> 生产数据是你演进评测集与训练集的**最真实来源**。

它还给了两条具体动作：

> 捕获用户的纠正与反馈，然后系统性地把这些洞察**喂回你的提示或重训练流程**。

> 记录 traces、跟踪输出，并**主动采样真实用户交互**做人工复核。

### 2.2 为什么是「真实失败」而不是「随机样本」

Anthropic 官方博客《Demystifying evals for AI agents》给出的路线是：
**从 20–50 个真实失败案例起步**。

这两个数字是给 agent 评测场景的起点建议，但方法论对所有场景成立：

| 采样方式 | 收益 | 代价 |
| --- | --- | --- |
| **随机采样线上请求** | 覆盖广，看起来有代表性 | 大部分是「本来就对」的案例，信号密度低 |
| **从失败/低分/用户纠正里采** | 每个案例都对应一个真问题 | 分布偏斜，不能代表整体表现 |

**这两者要搭配**：随机采样用来**监控整体不退化**，失败采样用来**驱动改进**。
只做前者，你抓不到新型失败；只做后者，你的评测集会慢慢变成「困难集」，
整体准确率数字会失真。

### 2.3 落地要处理的三件事

官方只给了原则，没给流水线。落地时这三件事得自己定：

| 问题 | 建议 |
| --- | --- |
| **采样率** | 全量留痕、**按需采样**。不要全量存原始 prompt——那既是成本也是风险 |
| **脱敏** | 用户 PII 在**入库前**处理，不要等到分析时 |
| **数据契约** | 至少记：请求 ID、时间、输入、输出、usage、**工具调用轨迹**、用户反馈标记 |

第 3 条里的「工具调用轨迹」特别重要：
**只看输入输出，看不出「模型选错了哪个工具」这种失败。**

---

## 三、环节二：评测集该覆盖什么

### 3.1 官方给的三个桶

OpenAI 官方文档把评测集该包含什么归纳成**边界用例的三类桶**：

| 桶 | 内容 |
| --- | --- |
| **输入多样性** | 非英语 / 多语言；XML、JSON、Markdown、CSV 等不同格式；**图像模态** |
| **上下文复杂性** | 一条请求含多个意图；拼写错误；超短请求；**超长上下文**；工具返回歧义属性名（如 `"on: 123"`）；多次工具调用参数错误；**多智能体循环交接** |
| **个性化与定制** | 越狱尝试；格式要求；**用户提示与系统提示冲突** |

这三条桶里藏着几个信号：

- **「多智能体循环交接」被单独列出**——说明官方的评测用例库已经覆盖
  [多智能体协作](../../L5-agent-serving/multi-agent-collaboration/index.md) 里的典型故障模式；
- **「用户提示与系统提示冲突」**——这是间接提示注入的入口之一，
  和 [提示注入纵深防御](../../L7-app-development/prompt-injection-defense/index.md) 是同一件事；
- **「图像模态」在输入多样性桶里**——多模态输入要有自己的评测用例，
  不是「文本测过了就算测过了」。

### 3.2 边界用例从哪来

官方的建议是**从真实失败来**，但**边界桶**要单独设计：

| 桶 | 来源 |
| --- | --- |
| 输入多样性 | **人工构造**。真实的线上流量通常集中在一两种语言和格式上 |
| 上下文复杂性 | **人工构造** + 从线上发现的 bug 里补 |
| 个性化与定制 | **人工构造**（越狱、格式要求）+ 用户投诉 |

**经验**：边界桶里 100% 应该有人工构造的用例。
线上日志只能告诉你「什么发生过」，告诉不了你「什么可能发生」。

### 3.3 留出集：Anthropic 的官方用词

Anthropic 的 eval-tool 文档流程图里有一句：

> Develop test cases → Engineer preliminary prompt → Test prompt against cases →
> Refine prompt → EVALS! Test against **held-out evals** → Ship polished prompt

**`held-out evals` 是 Anthropic 官方用词**，指的是留出集——
调提示时不用、最终验收才用的那部分用例。

但要诚实地说清楚边界：

| 官方说了 | 官方**没说** |
| --- | --- |
| 存在 held-out evals 这个概念 | 留出集该占**多大比例** |
| 用它做最终验收 | 冻结流程怎么定 |
| pass@k / pass^k 的区分（博客） | 每次改动的**显著性门槛** |

**这三条不要编。** 留出集的比例（常见做法是 10–20%）是社区经验，不是官方规定。

---

## 四、环节三：谁来判分

### 4.1 三类 grader

Anthropic 官方博客给的 grader 分三类：

| 类型 | 怎么判 | 优点 | 缺点 |
| --- | --- | --- | --- |
| **code-based** | 规则 / 断言 / 单元测试 | 便宜、可复现、无歧义 | 只能判「形式对不对」 |
| **model-based** | 模型判官 | 能判语义质量 | 有成本、会漂移 |
| **human** | 人评 | 金标准 | 贵、慢、难规模化 |

**实践顺序：能用 code-based 就别用 model-based，能用 model-based 就别用人评。**

### 4.2 模型判官的四种形态

Anthropic 官方博客把 model-based grader 分成四类：

| 形态 | 说明 |
| --- | --- |
| **rubric scoring** | 按评分细则给分 |
| **natural-language assertions** | 用自然语言写断言（如「答案必须提到 Acme Inc.」） |
| **pairwise comparison** | **成对比较**——A 和 B 哪个更好 |
| **multi-judge consensus** | 多个判官投票 |

**成对比较（pairwise comparison）值得特别说。**

它的优势是**不需要绝对标准**：判断「A 比 B 好」远比判断「A 有 87 分」容易得多，
人如此，模型也如此。代价是**不能直接给出绝对分数**——
你只能得到一个相对排名。

用它的场合：模型升级前后的 A/B 对比、提示词的两个版本对比。
**不适用**：需要「上线门槛是 90 分」这种绝对判定的场景。

### 4.3 判官设计的官方建议

Anthropic 官方文档《Tips for LLM-based grading》给了三条：

| 建议 | 官方例子 |
| --- | --- |
| **详细清晰 rubric** | 「答案首句必须提到 Acme Inc.，否则自动判 incorrect」 |
| **经验化 / 具体** | 只输出 `correct` / `incorrect`，或 1–5 分 |
| **让判官推理** | `Encourage reasoning: Use a grader model with thinking on…` |

第一条那个例子的写法值得抄——**把判官规则写成可机械检查的条件**，
而不是「答案要相关」这种没法判的描述。

### 4.4 评分与人工校准

OpenAI 官方文档在评分解读那节明确要求：

> **Maintain agreement: Use human feedback to calibrate automated scoring.**

即：**人工反馈用来校准自动评分**。

这意味着**校准是一次性的、持续的**——判官换模型、换提示、换评测集之后，
校准要重做。跳过这步，你的分数会随着时间无声漂移。

### 4.5 一条容易忽略的判官纪律

OpenAI 官方文档列的反模式里有两条特别实用：

| 反模式 | 官方原话（意译） |
| --- | --- |
| **指标过于笼统** | 只依赖学术指标，比如 perplexity 或 BLEU 分数 |
| **有偏的设计** | 构建评测数据集时……（官方原句在此处被截断） |

第一条对很多团队是当头一棒：**BLEU / perplexity 这类学术指标对开放式生成任务基本没有意义。**
你要的判官是「答案是否包含关键信息」「结论是否与文档一致」这种**任务相关的断言**。

OpenAI 官方还提醒：分数通常是 0–1，需要**结合人工判断**来解读。

---

## 五、环节四：把结果送回去

评测跑完，报告生成了。然后呢？

### 5.1 官方的收尾原话

OpenAI 官方评测文档的结尾是这么写的：

> 当你的评测成熟到能稳定衡量性能时，
> **就把评测数据转去改进你的应用性能**。

这就是飞轮的闭合点。官方 Cookbook 那篇（archived）里的闭环描述更具体：

> 捕获用户的纠正与反馈，然后系统性地把这些洞察**喂回你的提示或重训练流程**。

**注意两个方向**：
1. **回提示**——改提示词、改检索策略、改工具描述；
2. **回模型**——重训练、微调、换模型。

大部分团队只做了第一个方向的**一部分**（改提示），
而第二个方向（换模型/微调）很少被当成「评测驱动的动作」。

### 5.2 回提示：哪几处最值得改

按性价比排：

| 改哪里 | 为什么 |
| --- | --- |
| **工具描述** | Anthropic 官方说过：差的工具描述会把 agent 引向完全错误的方向 |
| **检索策略** | 召回不到 → 提示再好也没用（见 [检索质量工程](../../L4-rag/retrieval-quality-engineering/index.md)） |
| **分块** | 同上，切块决定召回上限 |
| **系统提示** | 边界规则、格式约束 |
| **输出契约** | 结构化输出的 schema |

**工具描述排第一是有官方依据的**：
Anthropic 官方做过一个 tool-testing agent，改写有缺陷的工具描述后，
后续 agent 的任务完成时间**下降 40%**。

### 5.3 回模型：什么时候该考虑

| 信号 | 该考虑 |
| --- | --- |
| 提示已经调得很细，评测分还是上不去 | 换模型 |
| 任务有稳定的领域格式 | 微调 |
| 任务价值撑得住多智能体的 token 量级 | 多智能体（见 [多智能体协作](../../L5-agent-serving/multi-agent-collaboration/index.md)） |
| 成本压不下来 | 模型分流（见 [算清大模型的账](../../L6-eval-and-cost/cost-model-and-routing/index.md)） |

### 5.4 反馈的采集：用户信号

「用户点赞/点踩」是最便宜的反馈源。官方口径：

**Anthropic** 把 **User feedback——像点踩或 bug 报告这样的显式信号**列为六种评测方法之一。
官方同时给了它的缺点，这部分比优点更有用：

| 官方列出的缺点 | 含义 |
| --- | --- |
| 稀疏且自选择 | 只有很不满或很满意的人才点 |
| 偏向严重问题 | 中间的体验没人反馈 |
| 用户很少解释原因 | 知道被点踩，不知道为什么 |
| 非自动化 | 要人工去捞 |
| 过度依赖用户会损害用户体验 | 弹窗问「为什么打 1 分」会让人走 |

**OpenAI 侧没有公开的 `/v1/feedback` 端点**（官方 API 参考里不存在该路径）。
官方相邻机制是**组织级数据共享开关**：管理员可在组织设置里启用
「共享 API 模型反馈」，启用后成员在 Playground 回复上会看到点踩按钮。
**启用 ZDR 的账户无法加入共享。**

### 5.5 数据留存：飞轮的前提

飞轮要转，数据得留着。这里有两条硬事实。

**OpenAI 侧：**

| 项目 | 事实 |
| --- | --- |
| `store` 默认值 | **true** |
| Response 对象保留 | **30 天**（可在 dashboard logs 页查看或用 API 取回） |
| 关闭方式 | 创建 Response 时设 `store: false` |
| **重要例外** | **Conversations 对象及其 items 不受 30 天 TTL 限制** |

最后一条是这条表里最容易被漏的：**不能笼统说「OpenAI 存 30 天就删」**——
会话对象不受这条 TTL 管。

`store: false` 后不能再用 `previous_response_id` 复用该响应；
ZDR 组织必须 `store: false`（此时 reasoning 以加密内容回传，需自行回放）。

**Anthropic 侧：**

官方 `API and data retention` 页承诺：

> 保留的数据**未经你的明确许可，绝不用于模型训练**。

> 只保留技术上是该功能运行所必需的数据。

> 会话内容（你的提示和 Claude 的输出）**默认不保留**；
> 例外是 **Covered Models，它们要求 30 天保留**。

其他官方保留期：

| 项目 | 保留期 |
| --- | --- |
| Activity Feed | **6 年** |
| Claude Code `/feedback`（含 `/bug`、`/share`）transcript | **5 年** |
| Development Partner Program 数据 | 最长 **2 年** |

**「Conversation content 默认不保留，但 Covered Models 要求 30 天保留」这一条是 Anthropic 特有的。**
如果你在合规材料里写「会话内容不留存」，那在 Covered Models 上是错的。

顺带纠正一个常见写法：**OpenAI 的「2023-03-01 起 API 数据默认不用于训练」这个日期是对的；
Anthropic 没有等价的日期式表述**——商业条款下是合同承诺，
消费者计划（Free / Pro / Max / Ultra）是用户可选加入。
**别把两者写成「同一日期生效」。**

### 5.6 ZDR 不等于什么都不留

这是个高频误解。

**OpenAI 侧：**

| 存储类别 | 说明 |
| --- | --- |
| **Abuse monitoring logs** | 默认对所有 API 用量生成，最长保留 **30 天**（法律要求或保护服务/第三方时可更长） |
| **Application state** | 部分 API 特性持久化的数据 |

ZDR 与 Modified Abuse Monitoring 都需**事先获得 OpenAI 批准**，可按 organization 或 project 选。
**例外（官方明文）**：图像/文件输入中的疑似 CSAM，即使开了 ZDR 仍会为人工审核保留。

**Anthropic 侧**：现在有三套安排——Legacy ZDR、HIPAA readiness、
**Enterprise Frontier Safeguards (EFS ZDR)**；ZDR 需联系销售、按组织逐个申请与开通。

还有一个很实用的官方事实：

> **对于使用 OpenAI API 且遵循 ZDR 策略的组织，tracing 不可用。**

（`openai-agents-python` 的 tracing 文档原话。）

**这条对「要不要开 tracing」是硬约束**——
合规组织要用 OpenAI Agents SDK 的内置 tracing，得先解决 ZDR 的冲突。

---

## 六、评测平台本身正在换代

这一节是本篇**时效性最强**的部分，落地前请自己再确认一次。

### 6.1 OpenAI Evals 平台已排定关停

官方页面顶部的原文：

> OpenAI 正在弃用 Evals 平台……对现有用户，Evals 将于 **2026 年 10 月 31 日**变为只读，
> 平台计划于 **2026 年 11 月 30 日**关停。

**换句话说：写「用 OpenAI Evals 平台搭评测集」已经不能算现役建议了。**
官方页面本身现在推荐先看 Promptfoo。

同时，Cookbook 里那篇《Eval Driven System Design》页面**自标 archived**。
引用它时应该带上这个状态说明。

### 6.2 这意味着什么

| 影响 | 说明 |
| --- | --- |
| **别把评测平台当成长期依赖** | 平台会关停，评测集的**数据格式**要能导出 |
| **评测集要自持** | 用**框架无关**的格式（JSONL 等）存，别绑死在某个平台的私有结构上 |
| **本地优先** | 能在本地跑起来的评测集，迁移成本最低 |
| **判官逻辑要独立** | 判官代码是自己的资产，不是平台功能 |

第四条是最实际的：**评测集 + 判官代码是你自己的资产，跑它的工具是可替换的。**

### 6.3 Anthropic 侧的官方评测工具

Anthropic 官方文档页是 `platform.claude.com/docs/en/test-and-evaluate/develop-tests`，
同标题另有 `/eval-tool`、`/define-success` 两个路径，**内容同源**。

页面结构：

```
Define your success criteria → Common success criteria → Build evaluations →
Eval design principles → Example evals → Grade your evaluations →
Tips for LLM-based grading → Next steps
```

**成功标准要「四性」**（官方用词）：

| 性 | 含义 |
| --- | --- |
| **Specific** | 具体 |
| **Measurable** | 可度量 |
| **Achievable** | 可达成 |
| **Relevant** | 相关 |

官方给的**安全标准示例**很值得抄：

> 在 10,000 次试验中，被内容过滤器标记为有毒的输出**少于 0.1%**。

这就是「把模糊主题量化」的范例——「安全性要好」没法判，
「1 万次试验中毒素标记率 < 0.1%」可以判。

### 6.4 常见成功标准的维度

官方列的维度：

```
Task fidelity（任务达成度）
Consistency（一致性）
Relevance and coherence（相关性与连贯性）
Tone and style（语气与风格）
Privacy preservation（隐私保护）
Context utilization（上下文利用）
Latency（延迟）
Price（价格）
```

**最后两项提醒一件事**：官方把延迟和价格列进「成功标准」——
也就是说**它们是评测的一部分，不是评测之外的运维指标**。

---

## 七、能力评测 vs 回归评测

Anthropic 官方博客给的一个区分，值得单独记：

| 类型 | 测什么 | 用来做什么 |
| --- | --- | --- |
| **capability eval** | 能力上限 | 「这个模型/提示能做到什么水平」 |
| **regression eval** | 稳定性 | 「这次改动有没有弄坏之前能对的事」 |

**两类评测集的维护方式不同**：

| | capability eval | regression eval |
| --- | --- | --- |
| 变化频率 | 跟着模型/提示能力变化 | 跟着线上 bug 变化 |
| 失败处理 | 达不到就调模型/提示 | 达不到就**修 bug** |
| 用途 | 选型、验收 | **CI 门禁** |

**回归评测才是能挂 CI 的那种。**
能力评测通常是阶段性的（换模型时、季度验收时）。

### 7.1 pass@k 与 pass^k

同一篇博客里的一组概念，区分清楚很重要：

| 记号 | 含义 | 关心什么 |
| --- | --- | --- |
| **pass@k** | k 次尝试里**至少一次**成功 | 能力上限——多试几次能不能行 |
| **pass^k** | k 次尝试里**每次都**成功 | 稳定性——每次都能行才行 |

**产品要的是 pass^k，能力探测要的是 pass@k。**
一个模型 pass@5 = 90% 但 pass^5 = 40%，意味着它**不稳定**——
用户会反复遇到失败。这两者不能混着汇报。

### 7.2 瑞士奶酪模型

Anthropic 官方博客里有一张 **"Zooming Out Swiss Cheese Model"**（分层防御示意图）。

这个隐喻正好也是本篇 [提示注入纵深防御](../../L7-app-development/prompt-injection-defense/index.md)
那一篇的核心：**每一层防御都有漏洞，只有多层叠加才把风险压到可接受**。

对数据飞轮来说，它的含义是：**评测集、判官、回归门禁、回流机制——
每一环都有漏洞，四环叠起来才形成闭环。**

---

## 八、一份落地清单

**采集**

- [ ] 开发时就**全量记日志**，明确「日志就是评测集的原料」
- [ ] 在**入库前**脱敏，别等到分析时
- [ ] 记全：请求 ID、输入、输出、usage、**工具调用轨迹**、用户反馈标记
- [ ] 两路采样：**随机**采样（监控不退化）+ **失败**采样（驱动改进）

**建集**

- [ ] 三个桶都有：输入多样性 / 上下文复杂性 / 个性化与定制
- [ ] 边界桶**必须有人工构造**的用例
- [ ] 留出一份 **held-out evals**，调参时不用
- [ ] 用**框架无关的格式**存（JSONL），不绑平台私有结构

**判分**

- [ ] 能 code-based 就别 model-based
- [ ] 判官规则写成**可机械检查的条件**（「首句必须提到 X」）
- [ ] 模型判官**开 thinking**
- [ ] 人工反馈**校准**自动评分；判官换了就重校准
- [ ] 报告 **pass@k 和 pass^k 两个数**

**回流**

- [ ] 每轮评测的失败案例都要**分派到具体改动**（改提示 / 改检索 / 改工具描述 / 换模型）
- [ ] 工具描述的修改优先级最高（官方：改工具描述让任务完成时间降 40%）
- [ ] 评测结论要**回流到提示或重训练**，不能只生成报告

**合规**

- [ ] 明确 provider 的 `store` 行为与保留期；**Conversations 不受 30 天 TTL**
- [ ] **ZDR ≠ 不留存**：滥用监测日志、疑似 CSAM 图像、Covered Models 30 天
- [ ] ZDR 组织**用不了** Agents SDK 的内置 tracing
- [ ] 别把「OpenAI 2023-03-01」和「Anthropic」写成同一日期生效

---

## 九、边界与小结

1. **「数据飞轮」本身没有官方定义。**
   本文引的都是它周边有官方出处的部分（评测方法、判官分类、留存政策、飞轮式闭环），
   框架本身请当作业界实践。

2. **评测集的原料是生产日志，官方原话就是「从日志里挖」。**
   但要**两路采样**：随机采样监控不退化，失败采样驱动改进。只做后者会让评测集偏斜。

3. **评测集用框架无关的格式存。**
   OpenAI Evals 平台已排定 2026-11-30 关停——工具会换代，数据不能跟着绑定。

4. **判官要有校准机制。**
   官方要求用人工反馈校准自动评分。跳过这步，分数会随时间无声漂移。

5. **回流是最容易断的一环。**
   官方收尾原话就是「把评测数据转去改进应用性能」。
   跑完不回流，飞轮就是个昂贵的监控器。

6. **报告两个数：pass@k 和 pass^k。**
   产品要的是 pass^k。pass@k 高而 pass^k 低 = 能力够但不稳。

---

## 引用

本文引用的评测方法、判官分类、保留期与平台状态，取自以下官方文档与官方博客
（核对时间：2026-12-01）：

| 事实 | 出处 |
| --- | --- |
| 「Log everything … mine your logs for good eval cases」、边界用例三类桶、反模式（过于笼统的指标 / 有偏的设计）、分数通常 0–1 且需结合人工判断、人工校准自动评分、收尾的「把评测数据转去改进应用性能」 | [OpenAI — Evaluation best practices](https://developers.openai.com/api/docs/guides/evaluation-best-practices) |
| 生产数据是最真实来源、捕获用户纠正并喂回提示或重训练、记录 traces 并采样人工复核（页面自标 archived） | [OpenAI Cookbook — Eval Driven System Design](https://developers.openai.com/cookbook/examples/partners/eval_driven_system_design/receipt_inspection) |
| 三类 grader、model-based 四形态（含 pairwise comparison）、capability vs regression eval、pass@k vs pass^k、Swiss Cheese 图、从 20–50 个真实失败起步、user feedback 的优缺点 | [Anthropic — Demystifying evals for AI agents](https://www.anthropic.com/research/demystifying-evals-for-ai-agents) |
| 成功标准四性、安全标准示例（1 万次试验中 < 0.1% 毒素标记）、常见成功标准维度、判官三条建议、held-out evals 流程 | [Anthropic — Develop tests](https://platform.claude.com/docs/en/test-and-evaluate/develop-tests)、[Eval tool](https://platform.claude.com/docs/en/test-and-evaluate/eval-tool) |
| `store` 默认 true、Response 保存 30 天、Conversations 不受 30 天 TTL、ZDR 下 `store` 一律 false | [OpenAI — Create response](https://developers.openai.com/api/reference/python/resources/responses/methods/create)、[Your data](https://developers.openai.com/api/docs/guides/your-data) |
| 2023-03-01 起 API 数据默认不用于训练、滥用监测日志默认 30 天、应用状态、ZDR 与 Modified Abuse Monitoring 需批准、疑似 CSAM 例外 | [OpenAI — Your data](https://developers.openai.com/api/docs/guides/your-data) |
| 组织级「共享 API 模型反馈」开关、ZDR 组织无法加入共享 | [OpenAI Help — Sharing API feedback and evals data](https://help.openai.com/articles/10306912) |
| 会话内容默认不保留、Covered Models 要求 30 天保留、不用于训练承诺、Activity Feed 6 年、`/feedback` transcript 5 年、EFS ZDR | [Anthropic — API and data retention](https://platform.claude.com/docs/en/manage-claude/api-and-data-retention)、[Claude Code data usage](https://code.claude.com/docs/en/data-usage) |
| OpenAI Evals 平台弃用时间线（2026-10-31 只读、2026-11-30 关停） | [OpenAI — Evaluation best practices](https://developers.openai.com/api/docs/guides/evaluation-best-practices)（页面顶部公告） |
| ZDR 组织不可用 tracing | [openai-agents-python — Tracing](https://github.com/openai/openai-agents-python/blob/main/docs/tracing.md) |

> 注：**「数据飞轮」无官方标准定义**，本文将其明确标注为业界通用实践；
> 其余引用均为官方文档或官方博客。
>
> 留出集的**比例**、**冻结流程**、每次改动的**显著性门槛**均无官方规定，
> 本文未给出具体数字；「20–50 个真实失败起步」出自 Anthropic 官方博客，
> 是 agent eval 场景的起点建议，不是通用标准。
