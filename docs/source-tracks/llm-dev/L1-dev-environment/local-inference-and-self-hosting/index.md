---
description: "自托管不是「省点 API 钱」，是拿显存、并发和运维能力去换。本文讲清三件事：本地跑模型要占多少显存（权重、KV cache、量化各自怎么算）、三种本地运行时各自的真实边界、以及自托管到底在什么场景下划算。"
---
# 本地推理与自托管：选型、部署与硬件账

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。把「自托管模型」这件事拆成三笔账：显存账（权重、KV cache、量化格式各占多少）、能力账（本地运行时相对云端 API 缺什么）、运维账（谁扛升级、扩容、监控）。给出显存估算的结构性公式、vLLM 的官方启动参数与默认值、Ollama 与 llama.cpp 的定位差异，以及「什么时候该自托管、什么时候不该」的判据。文中引用的参数名、默认值、端点取自各项目官方文档（核对时间 2026-12-01），未引用的性能数字一概不写。 | 2026-12-01 |

> 本文是「大模型开发」合集的进阶文。起步文见 [开发环境搭建：从零到跑通第一次模型调用](./local-dev-setup/index.md)。
>
> 同合集后文：
>
> - [Agent、工具调用与推理服务：把能跑的东西变成能上线的服务](../../L5-agent-serving/agent-and-inference-serving/index.md)
> - [Agent 的可观测与护栏：多步任务怎么不跑飞](../../L5-agent-serving/agent-observability-and-guardrails/index.md)

上一篇把环境跑通了：依赖锁住、密钥管好、第一次请求发出去。

这一篇处理一个更贵的问题：**要不要把模型搬到自己机器上跑？**

这是个经常被简化的问题。常见的说法是「自托管省钱」——这句话对一部分场景成立，但它掩盖了三笔更重要的账：

1. **显存账**：模型要占多少显存，你有多少；
2. **能力账**：本地运行时比云端 API 少了什么；
3. **运维账**：谁来扛升级、扩容、监控。

本文按这三笔账走一遍，最后给一个判据：**什么场景该自托管，什么场景不该。**

---

## 一、地图：自托管的三笔账

```
┌──────────────────────────────────────────────┐
│ ③ 运维账：谁扛升级、扩容、监控、出故障        │
│    GPU 采购 / 驱动版本 / 模型热更 / 兜底       │
├──────────────────────────────────────────────┤
│ ② 能力账：本地少了什么                        │
│    上下文窗口 / 结构化输出 / 缓存 / 工具调用   │
├──────────────────────────────────────────────┤
│ ① 显存账：装得下吗                           │
│    权重 + KV cache + 运行时开销               │
└──────────────────────────────────────────────┘
```

三笔账的顺序是有讲究的：**先看①装不装得下**（装不下后面都白说），再看②缺什么（缺的功能能不能补），最后看③谁运维。

绝大多数「自托管失败」的案例，卡在①或③，而不是②。

---

## 二、第 ① 笔：显存账

### 2.1 权重：参数量 × 每参数字节数

这是最确定的一笔账。模型权重在显存里占多少，取决于**参数量**和**每个参数占几个字节**。

| 精度 | 每参数字节 | 说明 |
| --- | --- | --- |
| fp32 | 4 | 基本不用 |
| fp16 / bf16 | 2 | 训练和推理的常见默认 |
| int8 | 1 | 量化 |
| int4 | ≈ 0.5 | 量化，常见于 GGUF 的 Q4 系列 |

算式就是：

```
权重占用 ≈ 参数量 × 每参数字节
```

举例：70B 参数的模型，fp16 是 `70e9 × 2 ≈ 140 GB`；int4 量化后是 `70e9 × 0.5 ≈ 35 GB`。

> **这是通用估算，不是某家厂商的官方公式。** 它算的是「权重这一块」，不包括 KV cache、不包括框架本身的显存开销。把它当成**下限**看，不是上限。

### 2.2 KV cache：真正会吃掉你的显存的那一块

KV cache 是**动态占用**——它随并发数和上下文长度增长。这一点比权重更值得担心，因为权重是固定成本，KV cache 是你上线之后会突然爆的那一块。

粗略的结构：

```
KV cache ≈ 2 × 层数 × 注意力头数 × head_dim × 序列长度 × 每元素字节 × 并发数
```

其中「2」是因为 K 和 V 各一份。

从这条式子能直接读出三个结论：

| 你调大了什么 | 显存怎么变 | 后果 |
| --- | --- | --- |
| `--max-model-len`（最大上下文长度） | 线性增长 | 单条长请求占更多，但**同时服务的条数**按比例减少 |
| 并发数（`--max-num-seqs`） | 线性增长 | 直接挤占 KV cache 空间 |
| 模型层数 / 隐藏维度 | 线性增长 | 换模型时重算 |

**这就是为什么 vLLM 启动时会警告你 `--max-model-len` 调大就会挤占 KV cache、并发数随之下降。** 上下文窗口不是「上限」，是**预算**——你给一条长请求多分，别的请求就没份了。

（KV cache 与上下文预算的关系详见 [一次 API 调用里发生了什么](../../L2-model-runtime/llm-request-lifecycle/index.md)。）

### 2.3 量化：拿精度换显存

量化把权重从 fp16 压到 int8/int4，代价是精度损失。

| 方案 | 显存 | 代价 |
| --- | --- | --- |
| fp16 / bf16 | 基准 | 无 |
| int8 | 约省一半 | 精度损失小 |
| int4（GGUF Q4 等） | 约省到 1/4 | 精度损失明显，需要实测 |

**量化的精度损失必须在你的任务上实测**，不能假设「4bit 差不多」。不同模型、不同量化级别、不同任务，损失差很多。评测怎么做，见 [给大模型系统做评测](../../L6-eval-and-cost/eval-harness/index.md)。

### 2.4 落地算一遍

假设你要跑一个 7B 模型（fp16 权重），给 8K 上下文，并发 16：

| 项 | 估算 | 说明 |
| --- | --- | --- |
| 权重 | 7e9 × 2 ≈ **14 GB** | 固定 |
| KV cache | 取决于层数/头数/序列长/并发 | **会随并发涨** |
| 运行时开销 | 框架、激活值、通信缓冲 | 实测为主 |

结论：**14 GB 权重只是门槛**。同样的 7B 模型，上下文从 4K 提到 32K、并发从 4 提到 32，KV cache 会翻好几倍，可能直接把你 24 GB 卡吃满。

所以**先定并发和上下文，再选卡**，不是反过来。

### 2.5 本节要点

- 权重占用 ≈ 参数量 × 每参数字节，这是**下限估算**，不是厂商公式；
- KV cache 随并发和上下文**线性增长**，是上线后爆显存的主因；
- 量化省显存但损精度，必须在自己的任务上实测；
- **先定并发和上下文，再选硬件。**

---

## 三、第 ② 笔：能力账

「OpenAI 兼容」这四个字很有用，但它指的是**协议兼容**，不是**能力等价**。

### 3.1 本地运行时明确标注的能力边界

这一节列的都是**官方文档里明写**的限制，不是我的推测：

| 运行时 | 官方文档写明的能力边界 |
| --- | --- |
| Ollama | 支持的是 OpenAI API 的**一个子集**；`/v1/responses` **只支持非 stateful**（无 `previous_response_id`、无 `conversation`）；OpenAI API 没有设置上下文大小的方式（要写 `Modelfile` 再 `ollama create`） |
| vLLM | Chat Completions 的 `suffix` 参数不支持、`user` 参数被忽略；`parallel_tool_calls=false` 才保证每次只返回 0 或 1 个 tool call（设 true 时返回几个取决于模型） |
| llama.cpp | 提供 `/v1/chat/completions` 的 OpenAI 兼容端点，但覆盖范围由具体构建与模型决定 |

### 3.2 三个最容易踩的差异

**差异一：上下文窗口默认更小。**

云端模型给你 128K、200K 上下文是常态；本地运行时给的默认值往往小得多。Ollama 专门文档化了怎么改（`Modelfile` + `ollama create`），vLLM 靠 `--max-model-len`。

**这意味着你本地测通的提示，换到云端可能行为不同**——上下文窗口大小本身会影响模型表现（位置效应，见 [一次 API 调用里发生了什么](../../L2-model-runtime/llm-request-lifecycle/index.md)）。

**差异二：结构化输出支持度不一样。**

云端模型对 JSON Schema 的支持是全的；本地运行时里，不少只支持 `json_object` 那一档，不支持完整的 schema 约束。vLLM 侧对应的是 `--enable-auto-tool-choice` 和结构化输出（guidance / xgrammar）那套能力。

**如果你的业务依赖结构化输出，这就是一条硬边界**——本地能跑通不代表线上能跑通。

**差异三：缓存语义不同。**

云端 API 的提示缓存是**服务端**的，你什么都不用管；本地运行时没有「缓存写入价 / 缓存读取价」这回事，或者实现方式不同。

反过来，**本地运行时有自己的前缀缓存**——vLLM 的 `--enable-prefix-caching` 就是干这个的，它按 token 精确匹配（详见 [Agent、工具调用与推理服务](../../L5-agent-serving/agent-and-inference-serving/index.md)）。

### 3.3 一条判断准则

> **如果你的业务逻辑依赖「云端 API 的某个具体能力」（结构化输出的完整 schema、stateful 会话、某个工具调用语义），那本地环境只能用来验证业务逻辑，不能用来验证「线上行为一致」。**

这句话反过来也成立：**如果你要做的是「同一套代码能切本地和云端」**，那就得把差异显式建模——把「哪些能力是云端专有的」列出来，切换时按能力开关，而不是靠一个 `base_url` 蒙眼切过去。

### 3.4 本节要点

| 差异 | 影响 |
| --- | --- |
| 上下文窗口默认更小 | 本地测通的提示，线上行为可能不同 |
| 结构化输出支持度不同 | 依赖 schema 约束的业务，本地跑通 ≠ 线上跑通 |
| 缓存语义不同 | 云端提示缓存是服务端的事；本地有前缀缓存，但语义不是一回事 |
| stateful 会话不支持 | 多轮会话的上下文要自己管（见 [应用开发入门](../../L7-app-development/backend-integration/index.md)） |

---

## 四、第 ③ 笔：运维账

这一笔最难估，也最容易被忽略。

### 4.1 你接手了什么

自托管意味着你接手了这些事：

| 事项 | 具体是什么 |
| --- | --- |
| **硬件** | GPU 采购或租用、机型选型、备件 |
| **驱动与运行时** | NVIDIA 驱动、CUDA 版本、框架版本——**这三者的兼容矩阵是运维噩梦的来源** |
| **模型管理** | 下载、量化版本选择、热更、灰度切版本 |
| **服务治理** | 限流、扩缩容、多实例负载均衡 |
| **观测** | 延迟分位、吞吐、错误率、KV cache 使用率 |
| **兜底** | 挂了怎么办？降级到哪个模型？要不要保留云端 API 作为 fallback |

其中**驱动 / CUDA / 框架版本的兼容**是最容易出事的一环。vLLM 官方 quickstart 把 Prerequisites 写得很明确：

> OS: Linux；Python: 3.8 – 3.12；GPU: compute capability 7.0 或更高（V100、T4、RTX20xx、A100、L4、H100 等）。

这三个约束**任何一个不满足，装的都不是同一个东西**。自托管的版本管理，本质上是在管这条兼容链。

### 4.2 vLLM 的启动旋钮

vLLM 官方 CLI 文档给出的默认值（参数默认值会随版本变，以 `vllm serve --help` 为准）：

| 参数 | 含义 | 默认值 |
| --- | --- | --- |
| `--port` | 监听端口 | **8000** |
| `--host` | 监听地址 | None |
| `--api-key` | 服务端校验的 key（不传则不校验） | None |
| `--gpu-memory-utilization` | GPU 显存的利用比例 | —— |
| `--max-model-len` | 最大上下文长度 | —— |
| `--max-num-seqs` | 同时处理的序列数上限 | —— |
| `--enable-prefix-caching` | 开启前缀缓存 | —— |
| `--enable-chunked-prefill` | 分块 prefill | **False** |

这几个参数和上面两笔账直接对应：

- `--max-model-len` 和 `--max-num-seqs` 一起决定 **KV cache 怎么分**（显存账）；
- `--gpu-memory-utilization` 决定**给 KV cache 留多少**；
- `--enable-prefix-caching` 是**本地版的缓存抓手**（能力账）。

vLLM 通过 `/metrics` 暴露 Prometheus 指标，其中几个和运维直接相关：

| 指标 | 看什么 |
| --- | --- |
| `vllm:gpu_cache_usage_perc` | GPU 缓存占用率——**逼近 1 就是快满了** |
| `vllm:gpu_prefix_cache_hit_rate` | 前缀缓存命中率 |
| `vllm:time_to_first_token_seconds` | 首 token 延迟 |

### 4.3 观测：先有指标，再谈扩容

自托管的一个常见失败模式是：**上线后没人知道该扩还是该调**。

最低限度要盯这几个：

| 指标 | 告警条件 | 处置方向 |
| --- | --- | --- |
| 首 token 延迟（p95） | 持续上升 | 调 KV cache 分配，或加实例 |
| `gpu_cache_usage_perc` | 逼近 1 | 降 `--max-model-len` 或提并发上限前先算账 |
| 前缀缓存命中率 | 掉下来 | 检查系统提示有没有被破坏（见 [提示即代码](../../L3-prompt-context/prompt-as-code/index.md)） |
| 错误率 | 5xx 上升 | 看是不是 OOM 或版本问题 |

完整的观测口径（含 OpenTelemetry 语义约定）见 [Agent 的可观测与护栏](../../L5-agent-serving/agent-observability-and-guardrails/index.md)。

### 4.4 兜底：留一条云端退路

**最实用的自托管架构，是「自托管为主 + 云端 API 兜底」**：

- 正常流量走本地实例；
- 本地实例过载、OOM 或发新版本时，**溢出**到云端 API；
- 或者反过来：新功能先在云端验证，稳定了再下沉到本地。

这样你既拿到了自托管的成本优势，又不会被「一次驱动升级搞挂整个服务」绑架。

这条设计的前提是：**你的调用层足够薄**，一个 `base_url` + 一个模型名就能切换。这正是 [开发环境搭建](./local-dev-setup/index.md) 强调分层的原因。

### 4.5 本节要点

- 自托管 = 接手硬件、驱动/CUDA/框架兼容、模型管理、服务治理、观测、兜底七件事；
- 观测指标要在上线前就定好，否则扩容没有依据；
- **留一条云端退路**，这是自托管最值得抄的一条架构。

---

## 五、什么时候该自托管

现在可以给判据了。

### 5.1 该自托管

| 场景 | 为什么 |
| --- | --- |
| **数据不能出内网** | 合规硬要求，没有讨论空间 |
| **延迟要可控** | 首 token 延迟对交互体验影响大，云端的多跳和排队不可控 |
| **调用量足够大且模式稳定** | 固定负载下，摊薄硬件成本后可能比按 token 付费便宜 |
| **需要用云端没有的模型** | 特定领域模型、微调后的模型、云厂商未收录的开源模型 |
| **要改推理参数** | 需要控制采样、引导解码、批处理策略 |

### 5.2 不该自托管

| 场景 | 为什么 |
| --- | --- |
| **调用量小或波动大** | 硬件是固定成本，云端按量付费在低利用率下几乎必然更便宜 |
| **模型迭代快** | 云端新模型上线你自动就有；自托管要自己评估、量化、验证、灰度 |
| **团队没有 GPU 运维能力** | 驱动、CUDA、框架三件套的兼容问题会持续消耗人力 |
| **需要的能力本地没有** | 结构化输出的完整 schema、stateful 会话等，见 §3 |
| **只是想「学一下」** | 本地跑通 ≠ 线上行为一致，学习阶段用云端 API 的信号更准 |

### 5.3 决策表

```
                    数据必须出内网？
                   /              \
                 是                否
                 |                 |
            该自托管          调用量大且稳定？
                            /            \
                          是              否
                          |               |
                    该自托管（算硬件账）  团队有 GPU 运维能力？
                                        /            \
                                      是              否
                                      |               |
                                 该自托管          用云端 API
```

**注意这张表里，「自托管」后面永远跟着「算硬件账」和「留兜底」两件事。** 只答「该自托管」而不算账，是把决策推迟到上线后爆炸。

---

## 六、边界与小结

本文只讲**自托管的账**。它没讲：

- 推理服务的完整旋钮与编排 → [Agent、工具调用与推理服务](../../L5-agent-serving/agent-and-inference-serving/index.md)
- 成本怎么按业务口径算 → [算清大模型的账](../../L6-eval-and-cost/cost-model-and-routing/index.md)
- 应用层怎么封装后端 → [应用开发入门](../../L7-app-development/backend-integration/index.md)

四条带走的：

1. **显存是三笔账里的第一笔**：权重 ≈ 参数量 × 字节数（是下限不是上限），KV cache 随并发和上下文线性增长。**先定并发和上下文，再选卡。**
2. **OpenAI 兼容 ≠ 能力等价**：上下文窗口、结构化输出、stateful 会话、缓存语义，四处都有差异。本地能跑通不代表线上行为一致。
3. **运维是第三笔账，也是最容易漏的**：驱动/CUDA/框架兼容、模型热更、指标告警、兜底方案。观测指标要在上线前定好。
4. **自托管的最优形态是「本地为主 + 云端兜底」**：它要求你的调用层足够薄——一个 `base_url` 就能切换。

---

## 引用

本文涉及的参数名、默认值、端点与限制，取自以下官方文档（核对时间：2026-12-01）：

| 事实 | 出处 |
| --- | --- |
| vLLM 的系统要求（Linux / Python 3.8–3.12 / GPU compute capability 7.0+） | [vLLM — Quickstart](https://docs.vllm.ai/en/latest/getting_started/quickstart.html) |
| `vllm serve` 的 `--port` 默认 8000、`--host` 默认 None、`--api-key` 默认 None、`--enable-chunked-prefill` 默认 False | [vLLM — CLI Guide](https://docs.vllm.cc/en/latest/cli/index.html) |
| vLLM 支持的 OpenAI API 端点；`suffix` 不支持、`user` 被忽略；`parallel_tool_calls=false` 保证 0 或 1 个 tool call | [vLLM — OpenAI-Compatible Server](https://docs.vllm.ai/en/latest/serving/openai_compatible_server.html) |
| vLLM 的 `--enable-prefix-caching` 前缀缓存与 `/metrics` 指标（`vllm:gpu_cache_usage_perc`、`vllm:gpu_prefix_cache_hit_rate`、`vllm:time_to_first_token_seconds`） | [vLLM — OpenAI-Compatible Server](https://docs.vllm.ai/en/latest/serving/openai_compatible_server.html) |
| Ollama 支持 OpenAI API 子集；`/v1/responses` 只支持非 stateful；OpenAI API 无法设置上下文大小（需 `Modelfile` + `ollama create`）；`/api/show` 可查模型支持哪些 reasoning effort | [Ollama — OpenAI compatibility](https://docs.ollama.com/api/openai-compatibility) |
| Ollama 本地端口 11434 与 `/api/chat`、`/api/tags`、`/api/pull`、`/api/show` | [Ollama — API Introduction](https://docs.ollama.com/api/introduction) |
| llama.cpp 的 GGUF 量化模型；`llama-server` 的 OpenAI 与 Anthropic 兼容端点；`--port` 默认 **9931**、`--host` 默认 `127.0.0.1`；`--sse-ping-interval` 默认 30 秒 | [llama.cpp — Server README](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md) |
| 权重占用 ≈ 参数量 × 每参数字节；KV cache ≈ 2 × 层数 × 头数 × head_dim × 序列长度 × 字节 × 并发 | 通用估算，非厂商公式；结构与 [vLLM — PagedAttention / KV cache](https://docs.vllm.ai/en/latest/) 一致 |
