---
description: "从 2026 年在招岗位的要求倒推：四类 AI 岗位的分界线、每类反复出现的硬门槛、能被验证的能力自测题、可量化的指标语言，以及 12 周的练法与作品集清单。"
---

# 大模型与 AI 岗位地图：招聘要求反推的能力矩阵与自测

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。把 2026 年 12 月在招的大模型 / AI 岗位要求做一次归纳：四类岗位的分界线在哪、每类反复出现的硬门槛是什么、哪些要求是「换个名字的旧活」、哪些指标能让人把优化说清楚，以及一套 12 周的练法与三个能加分的项目模板。岗位要求来自公开在招 JD 的归纳（来源见文末引用表，核对时间 2026-12-06）；JD 会变，本文写的是当时的共性项，不是任何一家公司的承诺。硬件与框架的版本口径取自各项目官方文档。 | 2026-12-06 |

> 本文是「大模型开发」合集 L0 系列的起步文，是这个合集的**序章**。
>
> 同阶段：
>
> - [大模型与 AI 岗位地图：招聘要求反推的能力矩阵与自测](./job-map-and-skill-matrix/index.md) —— 本文
>
> 相邻阶段：
>
> - [开发环境与本地推理](/learning/llm-dev/) —— 先把环境跑起来

这一整条线讲的是**怎么把大模型做成能上线的系统**。但如果只按技术栈读，读完你会知道
「提示怎么写」「RAG 怎么接」，却答不上面试官真正问的那句：

> 「你做过什么？拿什么指标证明它变好了？」

所以第一篇得先把**岗位的坐标系**摆出来。不是抄 JD 关键词——抄关键词投出去只会被下一轮
筛掉——而是搞清楚：招聘方要求的那一串名词，背后分别对应**哪种活**、**需要哪种底子**、
以及**怎么证明你真的做过**。

这篇是这篇合集的入口。读完它你应该能回答三个问题：

1. 我要投的是哪一类岗位？它的硬门槛是哪几条？
2. 我现在缺的那几条，各自对应这个合集（和[「算力与系统 · GPU 编程」](/learning/gpu-systems/)那条线）里的哪一段？
3. 三个月后，我拿什么东西去证明？

---

## 一、为什么从招聘要求倒推，而不是从技术栈倒推

技术栈是「学什么」，岗位要求是「凭什么录用你」。两者的差别不是信息量，而是**判据**。

技术栈告诉你要学 vLLM、LangChain、FSDP；但它不告诉你：

- **哪些是门槛，哪些是加分**。JD 里那句「熟悉 vLLM/SGLang」和「深入理解 SM、warp、
  shared memory、Tensor Core、访存层级」，权重完全不是一个量级。
- **同一串名词背后是不同的活**。「CUDA」这一个词，在不同岗位里指三件不同的事：
  会写 kernel、会调 kernel 的 profile、会用 kernel 库拼出一个系统。
- **拿什么证明**。招聘方真正在意的往往不是「你会什么」，而是「你能不能把一件事做到
  可量化地更好」——这句话在 JD 里的标准写法是「能清晰阐述做了什么、为什么有效、收益多少」。

反过来，从岗位要求倒推有个副作用：**它会告诉你哪些东西可以不学**。

比如「Agent 编排」这一块，2024 年是热点，2026 年的岗位描述里它往往只占一行；
而「读源码 + 改内核 + 向上游提 PR」在推理岗里从加分项变成了分水岭。
**流行度和岗位需求不是一回事**，这正是需要一张地图的原因。

下面这张图把四类岗位和它们各自的底子摆在一起：

```mermaid
flowchart TD
    A[AI 工程岗位] --> B[应用开发]
    A --> C[推理优化与算子]
    A --> D[训练框架与分布式]
    A --> E[AI Infra 与平台]
    B --> B1[RAG / Agent / 评测 / 交付]
    C --> C1[CUDA kernel / 量化 / 调度]
    D --> D1[并行策略 / ZeRO / 数据流水线]
    E --> E1[K8s / 调度 / 可观测 / 成本]
    B1 --> F[共同底座]
    C1 --> F
    D1 --> F
    E1 --> F
    F --> F1[Python 工程力]
    F --> F2[Linux 与网络]
    F --> F3[系统与性能直觉]
```

四类岗位共用同一个底座：**Python 工程力 + Linux/网络 + 系统与性能直觉**。
这是「从 CPU 编程向 GPU 编程转变」这句话的真实含义——不是丢掉 CPU 那些东西，
而是把同一套「先量、再改」的工程直觉搬到一块性能特征完全不同的硬件上。

---

## 二、四类岗位：分界线在哪

### 2.1 大模型应用开发工程师

**一句话画像**：Python 工程化能力 + RAG 全链路实战 + Agent 框架落地 + 效果评测与成本控制。

JD 里反复出现的词，分四组。

**检索**：切片（Chunk）策略、Embedding 选型、混合检索、查询改写、Rerank 重排、多路召回；
向量库至少一种（Milvus、pgvector、Chroma、FAISS、Weaviate、Qdrant、Elasticsearch）。

**编排**：Agent 框架至少一种（LangChain、LangGraph、LlamaIndex、Dify、AutoGen、CrewAI、RAGFlow）；
Function Calling / Tool Use、多轮与长期记忆、ReAct/CoT、多 Agent 协作、工作流引擎。

**模型与提示**：主流模型 API（GPT、Claude、通义、DeepSeek、Llama、GLM、Kimi）；
Prompt 工程与版本管理、Few-shot、CoT、A/B 测试。

**效果与观测**：Recall@K、MRR、准确率、幻觉率、token 成本、延迟；
评测集自建与自动化评测流水线、LLMOps 可观测（LangSmith / Langfuse、Tracing、告警）。

**加分项**：轻量微调（SFT / LoRA / QLoRA、DPO / GRPO）、混合精度训练、推理部署
（vLLM / SGLang、量化、私有化）、MCP / A2A / GraphRAG / 上下文工程、多模态文档解析与 OCR、
知识图谱与 Text2SQL、AI 编程工具提效、开源项目与技术博客、垂直行业经验。

**这条岗位的常见误判**：以为「会用框架 = 会做应用」。JD 里那句「能写生产级服务，
而非只跑 Notebook」是认真的——异步并发、异常与日志规范、会话存储、多租户、
灰度与回滚，这些在 Notebook 里一个都不存在。本站 L7「应用开发与交付」讲的就是这一段。

### 2.2 推理优化与算子工程师

**一句话画像**：会用推理框架只是门票，真正的分水岭是**读源码 + 改内核**。

JD 里反复出现的词，分五组。

**门槛**：扎实 CUDA 编程能力，深入理解 SM、warp、shared memory、Tensor Core、访存层级；
推理框架源码级理解并二次开发（vLLM、SGLang、TensorRT-LLM、TensorRT、LmDeploy、
Megatron-LM、DeepSpeed、TGI）。

**算子**：Attention / GEMM / LayerNorm / MoE / Element-wise 逼近硬件理论峰值；
FlashAttention、算子融合；量化算子（FP8 / INT4 / INT8，GPTQ、AWQ）；
长上下文、MoE、投机解码场景的定制 kernel；CUDA Graph 降低 launch 开销。

**调度**：Prefill/Decode 分离、Continuous Batching、Chunked Prefill、PagedAttention、
Prefix Caching、投机解码。

**并行与通信**：TP / PP / DP / EP / CP；通信库 NCCL。

**异构硬件**：昇腾 CANN、寒武纪、沐曦、海光 ROCm。

**工具面**：Nsight Compute / Nsight Systems（ncu / nsys）、CUTLASS、Triton、cuBLAS / cuDNN。

**加分项**：向 vLLM / SGLang / FlashAttention / FlashInfer 提交 PR、MLSys / OSDI / ASPLOS / SC 论文；
了解 Hopper / Blackwell 架构、HBM 带宽特性；Triton / CuTe DSL / TileLang；
混合精度与 FP8 推理；多模态（DiT、扩散模型）推理经验。

**这条岗位的常见误判**：以为「会写 CUDA = 会做推理优化」。会写和写得好之间隔着
一整套量测方法——**你必须能说出这个 kernel 慢在哪：访存受限还是计算受限？**
这正是本站新开的[「算力与系统 · GPU 编程」](/learning/gpu-systems/)那条线要补的东西。

### 2.3 训练框架与分布式训练工程师

**一句话画像**：并行策略 + 训练框架 + 数据流水线 + 性能优化，四条主线。

JD 里反复出现的词，分四组。

**并行策略**：数据并行（DP）、张量并行（TP）、流水线并行（PP）三种基础并行；
进阶要求序列并行（SP）、专家并行（MoE）、上下文并行（CP）、混合并行（3D / 4D）。
ZeRO / FSDP 是最常被点名的显存优化技术。

**框架**：Megatron-LM、DeepSpeed、FSDP、Colossal-AI、TorchTitan、Accelerate、VeRL、
Megablocks / Tutel、NCCL / RDMA。

**底层能力**：Python + C++，需了解 PyTorch 内部机制（Autograd / ATen / Dispatcher）；
CUDA / Triton kernel 与算子融合、FlashAttention、混合精度（FP8 / AMP）、激活重计算。

**工程**：集合通信（AllReduce）、显存优化、Checkpoint 与容错恢复、数值正确性校验；
数据流水线（清洗、去重、分词器定制、分词效率、长尾分布校准）。

**常见规模要求**：千卡以上训练实战是普遍加分项；能定位 OOM、loss 震荡 / NaN、
梯度爆炸、收敛慢、通信瓶颈、慢节点。

**这条岗位的常见误判**：以为「调过 accelerate 命令行 = 会分布式训练」。
分布式的难点全在**显存账怎么算**和**通信什么时候成为瓶颈**——前者决定你选哪种并行，
后者决定 3D 并行的切法。

### 2.4 AI Infra 与平台工程师

**一句话画像**：把 GPU 当生产资料管起来——调度、隔离、可观测、成本。

JD 里反复出现的词：Kubernetes / GPU Operator / Volcano / Ray；容器化；多租户调度、
故障自愈、显存池化、限流降级；可观测性（Tracing、监控、Prometheus / Grafana、DCGM）；
异构硬件纳管；成本与利用率；CI/CD 与发布流水线。

**这条岗位的常见误判**：以为「Infra = 运维」。Infra 岗的核心是**在有限的卡上把利用率
和稳定性同时做上去**，这需要既懂调度算法，也懂模型服务的资源画像（显存占多少、
请求什么形状）。

### 2.5 四个分界线

| 判据 | 应用开发 | 推理优化 | 训练框架 | Infra 平台 |
| --- | --- | --- | --- | --- |
| 主要产出 | 可用的功能与效果 | 更快的 kernel 与更高的吞吐 | 跑得起来的训练与更省的显存 | 稳定跑着的集群与更低的成本 |
| 核心问题 | 用户要什么、模型答得对不对 | 这段计算慢在哪 | 这么多卡怎么协同 | 卡怎么分、坏了怎么办 |
| 面试主战场 | 系统设计 + 效果指标 | 手写 kernel + 性能分析 | 并行方案 + 显存账 | 调度 + 故障演练 |
| 量化语言 | Recall@K、幻觉率、P95、每百万 token 成本 | TTFT、TPOT、吞吐、MFU、kernel 耗时占比 | MFU、收敛步数、显存峰值、有效带宽 | GPU 利用率、排队时长、故障恢复时间、单位成本 |

**这张表就是本合集的路线图**：后三列对应[「算力与系统 · GPU 编程」](/learning/gpu-systems/)那条线，
第一列对应你正在读的这篇合集。

---

## 三、能力矩阵：硬门槛、可迁移、加分

把上面的要求压成一张可执行的表。「硬门槛」= 缺了基本进不了面试；「可迁移」=
你已有的底子能直接顶上去；「加分」= 有更好，没有也能面。

| 能力 | 应用开发 | 推理优化 | 训练框架 | Infra 平台 | 属于本站哪一段 |
| --- | --- | --- | --- | --- | --- |
| Python 工程力（异步、类型、测试、日志） | 硬门槛 | 可迁移 | 可迁移 | 可迁移 | L1 环境、L7 交付 |
| Linux / 容器 / 网络 | 硬门槛 | 硬门槛 | 硬门槛 | 硬门槛 | L1 环境 |
| C++ 读改能力 | 加分 | 硬门槛 | 硬门槛 | 加分 | 算力线 L2 |
| CUDA 编程与 GPU 体系结构 | 加分 | 硬门槛 | 硬门槛 | 加分 | 算力线 L1–L3 |
| 性能剖析（nsys / ncu / roofline） | 加分 | 硬门槛 | 硬门槛 | 加分 | 算力线 L3 |
| Transformer 内部机制 | 硬门槛 | 硬门槛 | 硬门槛 | 可迁移 | L2 模型运行时 |
| RAG / 检索 / 重排 | 硬门槛 | 加分 | 可迁移 | — | L4 检索增强 |
| Agent / 工具调用 / 编排 | 硬门槛 | 可迁移 | — | — | L5 Agent |
| 评测体系与回归门禁 | 硬门槛 | 加分 | 加分 | 加分 | L6 评测与成本 |
| 推理引擎源码（vLLM / SGLang） | 加分 | 硬门槛 | 可迁移 | 可迁移 | L2 运行时、算力线 L5 |
| 并行策略与显存优化 | 加分 | 硬门槛（EP/CP） | 硬门槛 | 可迁移 | 算力线 L4 |
| 集合通信与拓扑 | 加分 | 硬门槛 | 硬门槛 | 硬门槛 | 算力线 L6 |
| 调度 / K8s / 可观测 | 加分 | 加分 | 加分 | 硬门槛 | 算力线 L6 |
| 成本模型与容量规划 | 加分 | 加分 | 加分 | 硬门槛 | L6 成本、算力线 L5–L6 |

**怎么读这张表**：竖着看一列，就是那个岗位的自测清单；横着看一行，就是你当前
技能在这个岗位里值多少钱。比如「Linux / 容器 / 网络」这一行在四列里全是硬门槛——
**这就是为什么本站把 DPDK、nginx、PostgreSQL 这些放在成长路线主线上**：
它们不是「以后再学」的知识，是四条 AI 岗位共同的地基。

---

## 四、自测：八道题，答不上来就是没学会

自测的标准不是「我听说过」，而是「**我能拿什么证明**」。每题后面括号里是验证方式。

**题 1（应用 / 通用）**：你的 RAG 系统，召回率是 20% 还是 90%？这个数从哪来的？
评测集多大、怎么构造、标注一致性如何？有没有把生成模型换成别的再测一遍？
（验证：能说出 Recall@K 的计算口径、评测集规模与一次跑通的耗时。）

**题 2（应用 / 通用）**：线上一次请求 12 秒，其中 9 秒在等第一个 token、3 秒在生成。
你怎么证明这 12 秒里有 8 秒是你自己造成的？
（验证：能画出这条链路的分段耗时——排队 / 检索 / prefill / decode / 后处理。）

**题 3（推理优化）**：给你一个跑在 H100 上的 attention kernel，吞吐只有峰值的一半。
你怎么定位？先看什么、后看什么？
（验证：能说出 roofline 与算术强度的判断、occupancy 与寄存器占用的关系、
访存是否合并、SM 利用率与 DRAM 带宽谁先饱和，以及用 ncu 看哪几个 section。）

**题 4（推理优化）**：写一个把一百万个 float 求和的 CUDA kernel。
（验证：**当场写**。要处理归约、warp 内 shuffle、块间归约、边界、以及浮点累加顺序
带来的误差；能说出为什么不能直接 `atomicAdd` 而不担心精度与竞争。）

**题 5（推理优化）**：模型从 16 精度换到 8 精度，显存省了一半，吞吐只涨了 20%。
这个结果合理吗？怎么继续？
（验证：知道内存受限段（decode）与计算受限段（prefill）的差别；
知道量化收益主要来自把权重从显存搬进带宽瓶颈；知道 batch 变大之后瓶颈会转移。）

**题 6（训练框架）**：70B 模型、8 张 80GB 卡，训练时 OOM 了。你有哪几条路？
每条路的代价是什么？
（验证：能算出权重 / 梯度 / 优化器状态 / 激活各占多少（Adam 的优化器状态是权重的
几倍）；能对比 ZeRO-1/2/3、FSDP 的分片粒度、激活重计算、TP 的通信代价，
以及「先换并行策略还是先上量化」的判断顺序。）

**题 7（训练框架 / Infra）**：1024 卡跑训练，其中 3 张变慢了 10 倍。
你会怎么发现、怎么处理？
（验证：知道 NCCL 的集合通信对慢节点敏感（ring AllReduce 的木桶效应）；
知道要做节点级健康检查与超时剔除；知道重试与 checkpoint 恢复的策略。）

**题 8（Infra / 通用）**：给你一个月的推理服务预算，怎么花？
（验证：能把它拆成「卡 / 利用率 / 每百万 token 成本 / 峰值保障」，
并说出 TTFT 与 TPOT 各自的优化手段与副作用——**提吞吐通常会伤 TTFT，反之亦然**。）

**这八题没有一道需要背。**它们的共同点是：全都要一个**量**、一条**因果链**、
一个**验证方法**。这就是这个岗位真正的筛子。

---

## 五、被忽略的隐含项：指标语言

JD 里有一句话几乎在所有推理与平台岗里出现：

> 「要求可量化的优化成果，能清晰阐述做了什么、为什么有效、收益多少。」

这句话拆开是三层，缺一层就答不上来：

1. **基线**——优化前是多少？在什么负载、什么硬件、什么 batch、什么并发下测的？
2. **改了什么**——一句话说清机制，而不是说「优化了模型」。
3. **收益**——同一个负载下的前后对比，并且说明**副作用**（吞吐涨了，TTFT 是不是变差了？）

常用的量（先认名字，再去查定义）：

| 指标 | 定义 | 谁在意 |
| --- | --- | --- |
| TTFT | Time To First Token，首 token 延迟 | 应用与推理岗 |
| TPOT | Time Per Output Token，每个输出 token 的平均耗时 | 推理岗 |
| ITL | Inter-Token Latency，token 间隔 | 推理岗 |
| 吞吐 | tokens/s（区分输入与输出） | 推理与平台岗 |
| Goodput | 满足 SLO 的有效吞吐 | 推理岗 |
| P95 / P99 | 长尾延迟分位 | 应用与平台岗 |
| MFU | Model FLOPs Utilization，实际利用率与理论峰值之比 | 训练岗 |
| 带宽利用率 / 算术强度 | 判断访存受限还是计算受限 | 优化岗 |
| 每百万 token 成本 | 折算到钱的单价 | 应用与平台岗 |
| GPU 利用率 / 显存占用 | 资源画像 | 平台岗 |

**一个反直觉但很实用的判据**：很多「优化」其实是**指标搬运**——
把请求排队时间挪进 TTFT、把 batch 拉大换吞吐、把精度降下去换成本。
面试官问「你的收益从哪来」，就是在筛这种搬运。所以每个指标都要能说清**它搬的是哪一段**。

---

## 六、12 周怎么练（每周都要有产出）

时间表不是按「学完再做」排的，是按**产出倒推**的。每周末必须有一个能给别人看的东西。

| 周次 | 主题 | 产出（一件能给别人看的东西） |
| --- | --- | --- |
| 1 | 岗位地图与基线 | 选定一个目标岗位；把它拆成 10 条硬门槛；给每条打「会 / 半会 / 不会」 |
| 2 | 环境与硬件账 | 一份自己机器的算账：显存、带宽、这张卡适合什么规模的模型 |
| 3 | 一次调用内部发生了什么 | 把一次请求的分段耗时画出来，标出每一段在 CPU 还是 GPU 上 |
| 4 | GPU 编程入门 | 手写向量加 kernel，能编译、能跑、能解释每个参数的含义 |
| 5 | 访存与归约 | 手写归约 kernel；对比朴素实现与 shared memory 实现的耗时差异 |
| 6 | 性能剖析 | 用 nsys / ncu 给出你自己 kernel 的 roofline 定位与三条结论 |
| 7 | 训练并行 | 算一张显存账：给定的卡数与模型规模下，哪种并行组合不 OOM |
| 8 | 推理优化 | 在同一负载下对比 FP16 与 INT8/FP8：吞吐、TTFT、精度各变多少 |
| 9 | 推理引擎源码 | 读通一条请求在 vLLM 里的完整路径：调度 → 分页 KV → kernel → 采样 |
| 10 | RAG 全链路 | 一个能跑的检索服务 + 一套评测集，报告 Recall@K 与幻觉率 |
| 11 | Agent 与工具调用 | 一个多步任务 + 护栏 + 回归评测集 |
| 12 | 交付与复盘 | 一份 README + 一份指标报告 + 三分钟讲清楚你做了什么、为什么有效、收益多少 |

**三个纪律**：

- **每周都要有量**。没有基线的优化不算优化。
- **每两周产出一次能给别人看的东西**。作品集是攒出来的，不是最后一周补的。
- **第 12 周的「三分钟讲清楚」是硬要求**。讲不清楚的项目，在面试里等于没做。

---

## 七、作品集：三个模板

JD 里「有已上线的项目」和「有能说清指标的项目」是两个档位。差的那一档，靠的是**读法**。

### 7.1 一个推理优化项目

```
一句话：把 X 模型的 P99 TTFT 从 A 降到 B，方法是 C，代价是 D。
基线：硬件型号 + 模型规模 + 输入输出长度 + 并发数 + 测量方法 + 测量工具版本。
改了什么：机制层面的描述（不是「调参」）。
收益：TTFT / TPOT / 吞吐 / 每百万 token 成本 的前后对比表。
副作用：显存占用、精度、长尾、批处理策略上的变化。
复现：命令、配置、commit；给一个别人能跑起来的最小数据集。
```

### 7.2 一个 RAG / Agent 应用项目

```
一句话：把某流程的 X 从 A 变成 B（时间 / 质量 / 成本三选一）。
基线：现在的做法是什么，为什么不够。
改了什么：切块策略 / 召回结构 / 重排 / 工具编排，具体到参数。
收益：Recall@K、端到端准确率、幻觉率、P95、单次成本。
线上：灰度方式、回滚条件、监控指标。
```

### 7.3 一个训练 / 集群项目

```
一句话：在 N 卡 M 小时把 S 规模的模型训到 X，MFU 是 Y。
账：权重 / 梯度 / 优化器状态 / 激活各占多少，怎么分片。
并行策略：为什么选这个组合，通信量与通信占比。
稳定性：怎么发现慢节点、怎么处理 OOM 与 NaN、checkpoint 与恢复策略。
```

**三个模板有一个共同点**：都要求写清**基线**。没有基线的收益数字是无效的——
这也是面试官第一个追问的地方。

---

## 八、五个常见误区

1. **抄 JD 关键词**。JD 是筛简历用的，不是考卷。写出「精通 CUDA」不如写出
   「把这个 kernel 的带宽利用率从 40% 提到 78%，用 ncu 定位是访存未合并」。
2. **先学框架再学底**。框架会换，底子不会。先把「会写 kernel、会定位瓶颈、
   会算显存账」立住，框架只是调用方式。
3. **把「跑通」当成果**。跑通是起点；能说清**为什么这样跑**、**换一个负载会怎样**才是成果。
4. **只练技术不练表达**。这一行的筛子有一半在「讲不清楚」。每做一件事就写三句话：
   做了什么、为什么有效、收益多少——写满 20 个项目，你的面试就有一半的弹药了。
5. **把 CPU 那套直接搬到 GPU**。这是「从 CPU 编程向 GPU 编程转变」最容易踩的坑：
   同样的循环搬到 GPU 上，通常**慢几十倍**。原因不是 GPU 弱，而是你的代码还在按
   CPU 的方式组织——GPU 怕的是分支、怕的是不合并的访存、怕的是小 kernel 的启动开销。
   这正是[「算力与系统 · GPU 编程」](/learning/gpu-systems/)那条线要讲的事。

---

## 九、下一步

- **不知道自己缺哪一块** → 回到第三节那张表，逐行打勾；打完你就知道该从哪个合集读起。
- **确定投应用岗** → 顺着本合集 L1 → L8 读下去，评测与成本（L6）那两篇是面试里最能拉开差距的。
- **确定投推理 / 训练 / Infra 岗** → 从[「算力与系统 · GPU 编程」](/learning/gpu-systems/)那条线的 L1 开始，
  同时把本合集 L2（模型运行时）作为背景——你得知道推理引擎在做什么，才能改它。
  读到「深挖文」那一层时，这三篇是**面试里最能拉开差距**的：
  [矩阵乘的三代优化：从一行代码到打满 Tensor Core](../../../gpu-systems/L3-perf-tuning/matmul-optimization-tiles-and-tensor-cores/index.md)（算子岗必问）、
  [FlashAttention 与 PagedAttention 深入：把显存账算平的两把刀](../../../gpu-systems/L5-inference-serving/flashattention-and-pagedattention/index.md)（推理优化岗必问）、
  [GPU 集群的落地手册：通信调优、故障排查与容量规划](../../../gpu-systems/L6-cluster-scheduling/gpu-cluster-operations-runbook/index.md)（Infra 岗的日常）。
- **三条线都要** → 先做第六节的 12 周表，按周推进；每周末交一件能给别人看的东西。

---

## 引用

本文的岗位要求归纳来自公开在招 JD（核对时间：2026-12-06）。**岗位要求会变**，
本文写的是当时的共性项，不代表任何一家公司此刻的招聘标准；投递前请以目标岗位
当前挂出的 JD 为准。硬件与框架的版本口径取自各项目官方文档。

| 事实 | 出处 |
| --- | --- |
| 推理优化岗的硬门槛表述：「扎实 CUDA 编程能力，深入理解 SM、warp、shared memory、Tensor Core、访存层级」；「熟练使用 Nsight Compute / Nsight Systems 定位计算/访存/通信瓶颈」；框架源码级二次开发（vLLM、SGLang、TensorRT-LLM、Megatron-LM、DeepSpeed、TGI）；算子方向（Attention/GEMM/LayerNorm/MoE）、FlashAttention、算子融合、量化（FP8/INT4/INT8，GPTQ/AWQ）、投机解码、CUDA Graph；调度层（PD 分离、Continuous Batching、Chunked Prefill、PagedAttention、Prefix Caching）；并行（TP/PP/DP/EP/CP）；NCCL/RDMA；异构硬件（昇腾/寒武纪/沐曦/海光）；指标语言 TTFT/TPOT/吞吐/Goodput/P95/每百万 token 成本 | [大模型推理优化工程师（多份在招 JD）](https://career.nankai.edu.cn/correcruit/content/id/120189.html)、[多模态大模型推理算子优化工程师-Data AML](https://careerplan.io/jobs/7347535879454853427-data-aml-at-bytedance)、[大模型算子优化工程师-小红书 Dots](https://jobs.niuqizp.com/job-v8U5NtCMt.html)、[大模型推理优化工程师](https://m.liepin.com/a/82317961.shtml)、[大模型推理研发工程师-昆仑芯](https://kunlunxin.zhiye.com/xiangqing?jobId=151263046)、[大模型推理优化与 GPU 算子开发工程师](https://datahub.ac.cn/ai-jobs/jobs/job_8d7c49b63080.html)、[大模型推理基础设施专家](https://jobs.ivyea.com/jobs/11938) |
| AI Infra 岗的技能频次统计（GPU 显存层次/带宽/占用率 65%、CUDA kernel 编程 76%、Transformer 内部机制 59%、性能剖析 53%、C++/CUDA 扩展 44%、GPU 架构 41%、Triton 35%、roofline 15%、CUTLASS/CuTe DSL 18%、GPU 集群可观测 18%） | [AI-Infra_2026 深度版（岗位方向归纳）](https://github.com/Fyrgo8/llm-notes/blob/main/学习资料/求职/方向/AI-Infra_2026深度版.md)、[AI Infrastructure Engineer Interview — How to Prepare](https://www.knoweaseai.com/blog/ai-infrastructure-engineer-interview)、[Senior SWE, Kernels/CUDA - xAI](https://careerplan.io/jobs/5286869007-sr-software-engineer-kernelscuda-c-at-xai)、[SWE, Kernels/CUDA - SpaceX](https://zerogtalent.com/space-jobs/spacex/software-engineer-kernels-cuda-c-8946226002) |
| 训练岗的并行策略要求（DP/TP/PP 基础 + SP/EP/CP 进阶 + 混合并行）、ZeRO/FSDP、框架清单（Megatron-LM、DeepSpeed、Colossal-AI、TorchTitan、Accelerate、VeRL、Megablocks/Tutel）、NCCL/RDMA、PyTorch 内部机制（Autograd/ATen/Dispatcher）、CUDA/Triton 算子融合与 FlashAttention、混合精度与激活重计算、集合通信、checkpoint 与数值校验、PB 级数据流水线与分词器定制、常见故障（OOM/loss 震荡/NaN/梯度爆炸/收敛慢/通信瓶颈/慢节点） | [大模型训练框架工程师](https://jinliqiuzhi.com/jobs/28429)、[大模型训练框架工程师-阶跃星辰](https://datahub.ac.cn/ai-jobs/jobs/job_7baad877608f.html)、[大模型训练引擎工程师-壁仞科技](https://datahub.ac.cn/ai-jobs/jobs/job_1496f9027534.html)、[分布式训练工程师](https://m.quanzhi.com/job/detail/6a582c7e62f6005b2b1b84ce)、[央企研究所-大模型算法工程师](https://m.liepin.com/a/80712707.shtml) |
| 应用岗的画像：Python + FastAPI/Flask 异步并发与日志异常规范、「能写生产级服务，而非只跑 Notebook」、RAG 全链路（切片/Embedding/混合检索/查询改写/Rerank/多路召回）、向量库与 Agent 框架清单、评测指标（Recall@K/MRR/准确率/幻觉率/token 成本/延迟）、LLMOps 可观测（LangSmith/Langfuse）、加分项（SFT/LoRA/QLoRA、DPO/GRPO、混合精度、vLLM/SGLang 与量化、MCP/A2A/GraphRAG、多模态解析、知识图谱/Text2SQL） | [大模型应用开发工程师（校招）](https://wecruit.hotjob.cn/SU6629d2ce1eb8053acd8065ac/pb/posDetail.html?postId=6a754baf431548130488e73d&postType=campus)、[RAG/大模型应用开发工程师](https://m.zhaopin.com/jobs/CCL1305152930J40836076916.htm)、[AI Agent 应用开发工程师](https://m.yupao.com/zhaogong/376995237.html)、[大模型智能应用开发工程师（RAG&Agent）](https://www.shushuqiuzhi.com/job/191599)、[大模型应用开发工程师](https://m.quanzhi.com/job/detail/69ef1a195e571018290916a3) |
| 面试侧的常见考点：从零手写 reduce kernel 与 shared-memory 分块 matmul；沿显存层次做推理；NCCL/NVLink/拓扑；H100 = 132 SM × 128 core、warp = 32 线程；HBM 与算力的带宽差（3.35 TB/s vs BF16 峰值）解释了为什么 LLM 推理是内存受限；continuous batching、paged attention、投机解码（Medusa/EAGLE）、量化（FP8/INT8/INT4/AWQ/GPTQ）、张量/流水/专家并行 | [AI Inference Infrastructure Interview Prep 2026](https://www.techinterview.org/post/3233475331/ai-inference-infrastructure-interview-prep-2026-vllm-triton)、[AI Infrastructure Engineer Interview — How to Prepare](https://www.knoweaseai.com/blog/ai-infrastructure-engineer-interview)、[Nvidia software engineer interview: the AI-infrastructure 2026 loop](https://aimvantage.uk/blog/nvidia-software-engineer-interview-2026) |
| 岗位要求的可量化导向：「可量化的优化成果，能清晰阐述做了什么、为什么有效、收益多少」 | [大模型推理优化工程师（多份在招 JD 的共性表述）](https://www.quanzhi.com/job/6afd537f770239cf2f000a11)、[大模型推理调优工程师](https://m.liepin.com/job/1986090947.shtml) |
| H100 SXM5 的规格：132 SM / 16,896 FP32 core、528 个第四代 Tensor Core、80 GB HBM3（5,120-bit）、3.35 TB/s、L2 50 MB、BF16/FP16 Tensor Core 稀疏 1,979 TFLOPS / 稠密 989 TFLOPS、NVLink 900 GB/s、MIG 最多 7 实例 | [NVIDIA H100 Tensor Core GPU Datasheet](https://www.nvidia.com/en-us/data-center/h100/)、[NVIDIA H100 产品页规格表](https://www.nvidia.com/zh-tw/data-center/h100) |
| 本文涉及的框架能力口径：vLLM 的 PagedAttention、continuous batching、chunked prefill、prefix caching、投机解码、FP8 量化；SGLang 的 RadixAttention 前缀缓存与投机解码；PyTorch FSDP 的 `FULL_SHARD` / `SHARD_GRAD_OP` / `NO_SHARD` 三种分片策略与 `torch.compile`；DeepSpeed ZeRO-1/2/3；Megatron-LM 的张量 / 流水线 / 序列 / 上下文 / 专家并行；NCCL 的集合通信原语；Triton、TileLang、CuTe DSL 作为 kernel DSL 的现状 | [vLLM 文档](https://docs.vllm.ai/)、[SGLang 文档](https://docs.sglang.ai/)、[PyTorch FSDP 文档](https://pytorch.org/docs/stable/fsdp.html)、[PyTorch torch.compile 文档](https://pytorch.org/docs/stable/generated/torch.compile.html)、[DeepSpeed ZeRO 文档](https://www.deepspeed.ai/tutorials/zero/)、[Megatron-LM 文档](https://docs.nvidia.com/megatron-core/)、[NCCL 文档](https://docs.nvidia.com/deeplearning/nccl/)、[Triton 文档](https://triton-lang.org/)、[TileLang](https://tilelang.com/)、[CUTLASS](https://github.com/NVIDIA/cutlass) |
