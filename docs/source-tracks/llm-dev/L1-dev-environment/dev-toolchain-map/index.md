---
description: "大模型开发的工具栈不是一张购物清单。这一篇把常用开源工具按层摆开，讲清哪些只要会用、哪些必须读源码（附逐条核验过的仓库路径），给出三种角色的默认技术栈，以及机器就绪后读代码和写代码的五步法。"
---
# 大模型开发的工具地图：哪些要读源码，哪些只要会用

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 深挖文。讲大模型开发该掌握哪些工具：按六层把常用开源项目摆开，标出每个是「会用」还是「要读源码」，给出必须读源码的六个仓库的具体入口路径与读法、三种角色的默认技术栈，以及环境就绪后读代码与写代码的五步法。文中所有仓库路径、目录结构与文档链接在 2026-12-03 逐条访问核验过（存在的记 200、已迁移的记新路径），官方文档没写的口径一律标注「官方未给出」。 | 2026-12-03 |

> 本文是「大模型开发」赛道 L1 阶段的第七篇。同阶段前六篇：
>
> - [开发环境搭建：从零到跑通第一次模型调用](./local-dev-setup/index.md)
> - [本地推理与自托管：选型、部署与硬件账](./local-inference-and-self-hosting/index.md)
> - [本地部署的硬件基线：显存、内存与系统门槛](./hardware-baseline/index.md)
> - [操作系统选型：从 Windows 20H2 到 Linux 的迁移决策](./os-selection-and-migration/index.md)
> - [本地存储的部署清单：从采购到装后验证](./storage-and-disk-layout/index.md)
> - [本地 GPU 栈落地：驱动、CUDA、vLLM 容器与工具链](./gpu-stack-deployment/index.md)
>
> 前六篇把「机器和软件栈装起来」讲完了。这一篇回答装好之后的问题：
> **接下来该掌握哪些工具，哪些要读源码，以及怎么读、怎么改。**

装好机器和 CUDA 之后，最常见的两种走偏是两种：

一种是把工具清单当购物清单——装了一堆框架，每个都只跑了官方 hello world；
另一种是钻进去读源码——从 `transformers` 的 `__init__.py` 开始读，读了两周，
一行产品代码没写出来。

两种的病根是同一个：**没先分清「会用」和「要读源码」这两档要求。**

---

## 一、地图：工具只有三档要求

### 1.1 三档，而不是两档

| 档位 | 要求 | 达标标志 |
| --- | --- | --- |
| **会用** | 会装、会配、会调、会排错 | 能独立完成一个任务，查文档就能上手 |
| **读源码** | 知道一次请求在内部怎么流 | 报错落在框架里时，能顺着调用链定位到具体文件与函数 |
| **会改** | 能给上游提一个能被接受的补丁 | 改动有测试、有基准、不破坏别人的用法 |

绝大多数人一辈子只需要前两档。第三档是给要改框架、做内核级优化、
或者维护自己分支的人准备的——**入坑最深的那批人，往往两档都只到了一半。**

### 1.2 什么时候**必须**读源码

三个触发条件，满足其一就该读：

1. **报错落在框架内部**——栈顶是框架代码，不是你的代码。文档不会写「这里为什么抛这个」。
2. **性能还要再要一档**——延迟、吞吐、显存三者至少有一个不达标，而你已经用满了官方旋钮。
3. **行为与文档不一致**——同一份模型，两个框架结果不同；同一个参数，官方说法对不上实测。

### 1.3 什么时候**不该**读源码

反过来，三种情形读源码是浪费：

- **文档里有明确的接口契约**——读接口不如读契约，契约才是你要遵守的东西；
- **问题能被 issue 复现**——搜 issue 比读源码快十倍，因为维护者已经把路径写在那儿了；
- **你只是要调参**——把旋钮转到位比读实现更有用。

**一句话判据**：读源码是为了回答「它为什么这么做」，不是为了回答「它是怎么做的」。

---

## 二、工具全景：六层，每层标清要求

### 2.1 怎么读这张表

下面六张表是这一篇的主体。每一行四列：

- **工具**：项目名；
- **仓库 / 文档**：仓库地址或官方文档地址；
- **定位**：它解决什么问题；
- **要求**：`会用` / `读源码` / `会改`。

仓库地址与文档地址在 2026-12-03 逐条访问核验过。标注**路径已迁移**的，
是核验时发现原地址返回 301/404、实际已搬到新位置的——这类变化在开源生态里很常见，
写下来是为了让你按图索骥时少走弯路。

### 2.2 第 ① 层：模型与权重

| 工具 | 仓库 / 文档 | 定位 | 要求 |
| --- | --- | --- | --- |
| Hugging Face Hub | https://huggingface.co/docs/hub/ | 模型、数据集、Spaces 的托管与版本管理 | 会用 |
| Transformers | https://github.com/huggingface/transformers | 统一了上千种模型的写法与加载方式 | 读源码 |
| Datasets | https://github.com/huggingface/datasets | 数据集加载、清洗、分片与流式读取 | 会用 |
| sentence-transformers | https://github.com/huggingface/sentence-transformers | 嵌入模型的开箱封装 | 会用 |
| FlagEmbedding | https://github.com/FlagOpen/FlagEmbedding | BGE 系列嵌入与重排模型 | 会用 |
| bitsandbytes | https://github.com/bitsandbytes-foundation/bitsandbytes | 量化训练与推理的常用算子库 | 会用 |

### 2.3 第 ② 层：推理运行时

| 工具 | 仓库 / 文档 | 定位 | 要求 |
| --- | --- | --- | --- |
| vLLM | https://github.com/vllm-project/vllm ｜ https://docs.vllm.ai/en/latest/ | GPU 上的高吞吐推理引擎 | 读源码 |
| SGLang | https://github.com/sgl-project/sglang ｜ https://docs.sglang.io/ | 面向结构化输出与 Agent 负载的推理引擎 | 读源码 |
| llama.cpp | https://github.com/ggml-org/llama.cpp | C/C++ 推理引擎，跑 GGUF 量化模型 | 读源码 |
| Ollama | https://github.com/ollama/ollama | 把 llama.cpp 封装成好用的本地服务 | 会用 |
| Text Generation Inference | https://github.com/huggingface/text-generation-inference | HF 官方的推理服务 | 会用 |
| Triton Inference Server | https://github.com/triton-inference-server/server | 多框架、多模型的推理服务 | 会用 |

### 2.4 第 ③ 层：训练与微调

| 工具 | 仓库 / 文档 | 定位 | 要求 |
| --- | --- | --- | --- |
| PyTorch | https://github.com/pytorch/pytorch ｜ https://docs.pytorch.org/docs/stable/index.html | 训练与推理的基础框架 | 读源码 |
| PEFT | https://github.com/huggingface/peft | LoRA 等参数高效微调 | 会用 |
| TRL | https://github.com/huggingface/trl | SFT、DPO、GRPO 等训练器 | 会用 |
| Accelerate | https://github.com/huggingface/accelerate | 分布式训练启动与设备管理 | 会用 |
| DeepSpeed | https://github.com/deepspeedai/DeepSpeed | ZeRO 分片与混合精度训练 | 读源码 |
| torchtitan | https://github.com/pytorch/torchtitan | PyTorch 官方的并行训练参考实现 | 会用 |
| LLaMA-Factory | https://github.com/hiyouga/LlamaFactory | 一站式微调工具 | 会用 |
| Unsloth | https://github.com/unslothai/unsloth ｜ https://unsloth.ai/docs | 省显存的微调实现 | 会用 |
| FlashAttention | https://github.com/Dao-AILab/flash-attention | 注意力算子优化 | 会用 |
| xFormers | https://github.com/facebookresearch/xformers | 注意力与显存优化组件 | 会用 |

### 2.5 第 ④ 层：数据与检索

| 工具 | 仓库 / 文档 | 定位 | 要求 |
| --- | --- | --- | --- |
| FAISS | https://github.com/facebookresearch/faiss ｜ https://faiss.ai/ | 向量索引的 C++ 底座 | 读源码 |
| Qdrant | https://github.com/qdrant/qdrant ｜ https://qdrant.tech/documentation/quickstart/ | 带过滤的向量数据库 | 会用 |
| Milvus | https://github.com/milvus-io/milvus ｜ https://milvus.io/docs/quickstart.md | 分布式向量数据库 | 会用 |
| pgvector | https://github.com/pgvector/pgvector | PostgreSQL 的向量扩展 | 会用 |
| LlamaIndex | https://github.com/run-llama/llama_index ｜ https://developers.llamaindex.ai/python/framework/ | 数据连接与检索编排 | 会用 |
| LangChain | https://github.com/langchain-ai/langchain ｜ https://docs.langchain.com/ | 通用编排框架 | 会用 |

### 2.6 第 ⑤ 层：Agent 与协议

| 工具 | 仓库 / 文档 | 定位 | 要求 |
| --- | --- | --- | --- |
| MCP Python SDK | https://github.com/modelcontextprotocol/python-sdk | MCP 的 Python 实现 | 读源码 |
| MCP TypeScript SDK | https://github.com/modelcontextprotocol/typescript-sdk | MCP 的 TypeScript 实现 | 会用 |
| LangGraph | https://github.com/langchain-ai/langgraph | 状态机式的 Agent 编排 | 读源码 |
| OpenAI Agents SDK | https://github.com/openai/openai-agents-python | handoff、guardrail 一套件 | 会用 |
| Ray Serve | https://github.com/ray-project/ray | 模型服务的编排与弹性 | 会用 |
| KServe | https://github.com/kserve/kserve | Kubernetes 上的推理服务 | 会用 |

### 2.7 第 ⑥ 层：工程与观测

| 工具 | 仓库 / 文档 | 定位 | 要求 |
| --- | --- | --- | --- |
| uv | https://github.com/astral-sh/uv | Python 依赖与虚拟环境管理 | 会用 |
| FastAPI | https://github.com/fastapi/fastapi | 把模型能力包成 HTTP 服务 | 会用 |
| pytest | https://github.com/pytest-dev/pytest | Python 测试框架 | 会用 |
| Docker Engine | https://docs.docker.com/engine/ | 把环境钉死 | 会用 |
| NVIDIA Container Toolkit | https://github.com/NVIDIA/nvidia-container-toolkit | 让容器能用上 GPU | 会用 |
| Kubernetes | https://github.com/kubernetes/kubernetes | 容器编排 | 会用 |
| Prometheus | https://github.com/prometheus/prometheus | 指标采集与告警 | 会用 |
| Grafana | https://github.com/grafana/grafana | 指标看板 | 会用 |
| Nsight Systems | https://docs.nvidia.com/nsight-systems/UserGuide/index.html | 系统级时间线剖析 | 会用 |
| Nsight Compute | https://docs.nvidia.com/nsight-compute/index.html | CUDA kernel 级剖析 | 会用 |
| Langfuse | https://github.com/langfuse/langfuse ｜ https://langfuse.com/docs | LLM 调用链与评测平台 | 会用 |
| Arize Phoenix | https://github.com/Arize-ai/phoenix | 开源的可观测与评测 | 会用 |
| promptfoo | https://github.com/promptfoo/promptfoo ｜ https://www.promptfoo.dev/docs/intro/ | 提示与红队评测 | 会用 |
| inspect_ai | https://github.com/UKGovernmentBEIS/inspect_ai ｜ https://inspect.aisi.org.uk/ | 评测框架 | 会用 |
| lm-evaluation-harness | https://github.com/EleutherAI/lm-evaluation-harness | 基准评测的通用跑法 | 会用 |
| DeepEval | https://github.com/confident-ai/deepeval | 评测集与判官 | 会用 |
| Ragas | https://github.com/vibrantlabsai/ragas | RAG 专项评测 | 会用 |

两个补充说明。**Nsight Systems 与 Nsight Compute 没有公开的 GitHub 仓库**——
核验时 NVIDIA 组织下只有 `NVIDIA/NsightSystemsPlugins`（第三方插件），所以这两个只能引官方文档。

另外三个仓库**已经搬家**，按旧地址找会扑空：
`explodinggradients/ragas` → `vibrantlabsai/ragas`、
`UKPLab/sentence-transformers` → `huggingface/sentence-transformers`、
`hiyouga/LLaMA-Factory` → `hiyouga/LlamaFactory`。

---

## 三、必须读源码的六个仓库：入口在哪、怎么读

这一节给具体的路径。**所有路径在 2026-12-03 用 HTTP 状态码逐条核验过**，
写不出来的路径不写。默认分支：vLLM 与 transformers 用 `main`，
llama.cpp 与 DeepSpeed 用 `master`。

### 3.1 vLLM：读调度器与 KV cache

| 目的 | 路径 |
| --- | --- |
| 架构总览 | `docs/design/arch_overview.md` |
| 分页注意力原理 | `docs/design/paged_attention.md` |
| 前缀缓存 | `docs/design/prefix_caching.md` |
| 调度器实现 | `vllm/v1/core/sched/scheduler.py` |
| KV cache 管理 | `vllm/v1/core/kv_cache_manager.py` |
| 引擎主循环 | `vllm/v1/engine/core.py` |
| 异步引擎入口 | `vllm/v1/engine/async_llm.py` |
| GPU 侧模型执行 | `vllm/v1/worker/gpu/model_runner.py` |
| 请求到 block 的映射 | `vllm/v1/worker/gpu/block_table.py` |
| 批输入组装 | `vllm/v1/worker/gpu/input_batch.py` |
| 投机解码 | `vllm/v1/worker/gpu/spec_decode/` |
| 结构化输出 | `vllm/v1/worker/gpu/structured_outputs.py` |
| 注意力后端 | `vllm/v1/attention/backends/flash_attn.py` |
| 并行状态与通信组 | `vllm/distributed/parallel_state.py` |
| OpenAI 兼容入口 | `vllm/entrypoints/openai/api_server.py` |
| 调度器测试 | `tests/v1/core/test_scheduler.py` |
| 压测脚本 | `benchmarks/benchmark_serving.py` |

**读法**：先读 `docs/design/` 那几篇设计文档，把「为什么这么设计」读明白，
再去读 `scheduler.py` 的实现。顺序反了会陷进细节。

**读到什么算够**：能回答「一个请求从 API 入口到第一次前向，经过了哪几个对象」。

### 3.2 llama.cpp 与 ggml：读后端与量化

| 目的 | 路径 |
| --- | --- |
| 模型结构定义 | `src/llama-arch.cpp` |
| 模型加载 | `src/llama-model.cpp` |
| 上下文与 KV | `src/llama-context.cpp` |
| 计算图构建 | `src/llama-graph.cpp` |
| CUDA 后端 | `ggml/src/ggml-cuda/ggml-cuda.cu` |
| Metal 后端 | `ggml/src/ggml-metal/ggml-metal.cpp` |
| 服务端 | `tools/server/` |
| 基准工具 | `tools/llama-bench/` |
| 量化工具 | `tools/quantize/` |
| 多模态 | `tools/mtmd/` |
| 加一个新模型的官方指引 | `docs/development/HOWTO-add-model.md` |
| 性能调优提示 | `docs/development/token_generation_performance_tips.md` |
| 调试与测试 | `docs/development/debugging-tests.md` |
| HF 权重转 GGUF | `convert_hf_to_gguf.py` |

**读法**：从 `src/llama-arch.cpp` 开始——它定义了模型权重在内存里的布局，
后面所有文件都在解释这些字节怎么被用。

### 3.3 Transformers：读建模与生成

| 目的 | 路径 |
| --- | --- |
| 模型的建模实现 | `src/transformers/models/llama/modeling_llama.py` |
| 生成循环 | `src/transformers/generation/utils.py` |
| KV cache 实现 | `src/transformers/cache_utils.py` |
| 模型加载与分片 | `src/transformers/modeling_utils.py` |

**读法**：任何一个模型的 `modeling_*.py` 都是从上往下读的**单文件**，
先看 `forward()` 里的计算顺序，再回头看 attention 的实现细节。

官方文档里有一句值得贴在墙上——原文说的是「Transformers 是为人与编码智能体设计的，
可以读也可以改」；另一句说的是「每个模型就是一个从上读到底的文件」。
这两句合起来解释了为什么它值得读。

### 3.4 PyTorch：读 FSDP 与 autograd

| 目的 | 路径 |
| --- | --- |
| 常用函数 | `torch/nn/functional.py` |
| 优化器 | `torch/optim/adamw.py` |
| FSDP（传统） | `torch/distributed/fsdp/__init__.py` |
| FSDP2（可组合式） | `torch/distributed/_composable/fsdp/__init__.py` |
| autograd 引擎 | `torch/csrc/autograd/engine.cpp` |
| 编译加速 | `torch/_dynamo/__init__.py` |

**读法**：`torch/csrc/autograd/engine.cpp` 是 C++ 实现的自动微分引擎，
想搞清楚「反向图什么时候被执行」就得从这里进。

### 3.5 MCP Python SDK：读协议实现

同赛道别处写过《[MCP 的扩展体系：规范本体、Skills、Tasks 与 File Uploads](../../L5-agent-serving/mcp-protocol-and-extensions/index.md)》，
讲的是**协议怎么定的**；这一节讲的是**实现落在哪几行代码**。

| 目的 | 路径 |
| --- | --- |
| 低层服务器 | `src/mcp/server/lowlevel/server.py` |
| Skills 支持 | `src/mcp/server/skills.py` |
| Elicitation | `src/mcp/server/elicitation.py` |
| requestState 机制 | `src/mcp/server/request_state.py` |
| 客户端的中途输入 | `src/mcp/client/_input_required.py` |
| 扩展协商 | `src/mcp/client/extension.py` |
| 共享的 Skills 逻辑 | `src/mcp/shared/skills.py` |
| 消息类型 | `src/mcp/shared/message.py` |
| 上下文 | `src/mcp/shared/context.py` |
| URI 模板 | `src/mcp/shared/uri_template.py` |
| 路径安全 | `src/mcp/shared/path_security.py` |

**读法**：`src/mcp/shared/` 是协议语义的地基，客户端与服务端都依赖它；
先读 `shared/`，再读 `server/` 与 `client/`。

### 3.6 FAISS 与 LangGraph：索引与状态机

| 项目 | 目的 | 路径 |
| --- | --- | --- |
| FAISS | HNSW 图构建与搜索 | `faiss/impl/HNSW.cpp` |
| FAISS | HNSW 索引的 Python 封装 | `faiss/IndexHNSW.cpp` |
| FAISS | 暴力索引基线 | `faiss/IndexFlat.cpp` |
| FAISS | 倒排表 | `faiss/invlists/InvertedLists.cpp` |
| FAISS | Python 绑定 | `faiss/python/class_wrappers.py` |
| LangGraph | Pregel 执行循环 | `libs/langgraph/langgraph/pregel/_loop.py` |
| LangGraph | 图算法 | `libs/langgraph/langgraph/pregel/_algo.py` |
| LangGraph | 状态定义 | `libs/langgraph/langgraph/graph/state.py` |

**读法**：FAISS 从 `faiss/impl/HNSW.cpp` 进——这是全仓最值得读的一份索引实现；
LangGraph 从 `pregel/_loop.py` 进，Pregel 是它的执行模型。

---

## 四、只需要会用的清单：按角色取

会用的部分不需要读源码，但**需要知道边界在哪**——每个工具都有它明确的适用范围。

| 你的角色 | 必会 | 选会 | 明确不用碰 |
| --- | --- | --- | --- |
| 应用开发 | Transformers、LangChain / LlamaIndex、FastAPI、pgvector / Qdrant、pytest | LangGraph、MCP SDK | DeepSpeed、torchtitan、FAISS 源码 |
| 平台运维 | Docker、vLLM 镜像、Prometheus、Nsight Systems、Kubernetes | KServe、Triton、Ray Serve | Transformers 源码、PEFT |
| 算法 / 训练 | PyTorch、Transformers、PEFT、TRL、Accelerate、DeepSpeed | torchtitan、Unsloth、FlashAttention | vLLM 源码、KServe |
| 数据 / 检索 | sentence-transformers、FlagEmbedding、Qdrant / Milvus、Datasets | FAISS 源码、pgvector | SGLang、DeepSpeed |

**「明确不用碰」这一列同样重要。** 它不是轻视，是保护——
在没有具体需求时读内核源码，是最容易让人半途而废的姿势。

---

## 五、实际开发时的技术栈

### 5.1 三种默认栈

| 场景 | 默认栈 | 什么时候该换 |
| --- | --- | --- |
| **应用开发** | Python + FastAPI + 闭源模型 API + pgvector + pytest | 要控成本或延迟，才引入本地推理 |
| **自托管服务** | vLLM 或 SGLang + Docker + K8s + Prometheus/Grafana | 模型放不下，才考虑 llama.cpp 这条 CPU / 边缘路线 |
| **训练微调** | PyTorch + Transformers + PEFT + TRL + Accelerate | 单机放不下，才上 FSDP / DeepSpeed |

这三条栈有一个共同点：**每一层都可以单独替换**。
应用层不知道推理层是 vLLM 还是 API，训练层不知道部署层是 K8s 还是裸机。
这条「层间只用接口说话」的规矩，比选哪个框架重要得多。

### 5.2 一份最小可用栈

如果只装五样东西，装这些：

1. **Python + uv + 一个锁文件**——依赖必须可复现，这是所有后续工作的地基；
2. **Transformers**——模型的统一入口；
3. **一个推理运行时**（vLLM 或 llama.cpp，按机器选）——本地能跑起来；
4. **pytest**——没有测试就没有改代码的安全感；
5. **Docker**——把「我这台机器能跑」变成「任何机器都能跑」。

### 5.3 版本对齐：三条硬规矩

| 规矩 | 理由 |
| --- | --- |
| **pin 到 tag，不 pin 到 main** | 主分支每天都在动，你的复现能力会一夜之间失效 |
| **锁文件进版本库** | 依赖树必须能被另一个人还原 |
| **推理服务用官方镜像 tag** | 镜像 tag 里的 CUDA 与驱动组合是被官方验过的 |

官方文档对「文档与代码不同步」的提醒值得记住：
读文档时**先确认自己装的版本**，再看这个版本的文档。
Transformers 的文档站甚至为每个版本号单独提供索引，按版本取才对。

---

## 六、机器就绪后：怎么读代码，怎么写代码

### 6.1 读代码的五步法

| 步骤 | 做什么 | 判断做到没有 |
| --- | --- | --- |
| ① **跑通** | 先跑官方最小示例，看到输出 | 你能复现官方的结果 |
| ② **定位** | 在栈顶找到「是你调的」那行 | 你知道问题落在哪一层 |
| ③ **追链** | 顺着调用往上游追，直到入口 | 你能画出调用链 |
| ④ **读测** | 找这个功能的测试用例来读 | 你知道作者认为的正确行为是什么 |
| ⑤ **改** | 先加一个会失败的测试，再改实现 | 改动有回归保护 |

**第 ④ 步是最容易被跳过、也最不该跳过的一步。**
测试是作者写给未来自己的注释，它比任何文档都更接近「这段代码想干什么」。

### 6.2 三个具体的示范

**一次 vLLM 请求**：API 入口 `vllm/entrypoints/openai/api_server.py` →
异步引擎 `vllm/v1/engine/async_llm.py` → 引擎主循环 `vllm/v1/engine/core.py`。

调度在 `vllm/v1/core/sched/scheduler.py`，KV cache 分配在
`vllm/v1/core/kv_cache_manager.py`。再往后是 GPU 侧执行
`vllm/v1/worker/gpu/model_runner.py`，注意力后端在 `vllm/v1/attention/backends/`。

**一次 llama.cpp 推理**：`src/llama-model.cpp` 读权重 →
`src/llama-context.cpp` 建上下文与 KV → `src/llama-graph.cpp` 构建计算图 →
后端执行（`ggml/src/ggml-cuda/` 或 `ggml/src/ggml-metal/`）。

**一次 Transformers 生成**：`modeling_utils.py` 加载模型 →
`models/llama/modeling_llama.py` 前向 → `generation/utils.py` 的生成循环 →
`cache_utils.py` 管 KV cache。

### 6.3 读不动的时候，换这三个入口

1. **设计文档**——vLLM 的 `docs/design/` 有一整套，llama.cpp 的 `docs/development/` 也有；
2. **Issue 与 PR**——别人的问题往往正好是你要走的路，维护者已经把路径写在讨论里；
3. **测试**——`tests/v1/core/test_scheduler.py` 这类文件，比实现文件短得多，却把行为说清了。

### 6.4 从读代码到写代码：第一次改动怎么下

| 步骤 | 具体做法 |
| --- | --- |
| 先复现 | 用仓库自带的测试或 benchmark 造一个能稳定复现问题的用例 |
| 再定位 | 用上面的五步法找到根因所在的那几行 |
| 先写测试 | 写一个**现在会失败**的测试，把期望行为固定下来 |
| 小步改 | 一次只动一个函数，改完立刻跑那条测试 |
| 跑基准 | 用 `benchmarks/benchmark_serving.py` 这类官方脚本量一下，别凭感觉说「变快了」 |
| 记下取舍 | 写清楚这个改动牺牲了什么，换来了什么 |

**「记下取舍」这一步别省。** 它既是上游 PR 的必要部分，
也是三个月后你自己回看时唯一能救命的线索。

---

## 七、边界

三点边界必须摆清。

**工具清单是快照，不是标准。** 本文核验于 2026-12-03。核验当天就有四个地址对不上了：
三条是仓库搬家，一条是路径从 `vllm/v1/worker/gpu_model_runner.py` 挪到了
`vllm/v1/worker/gpu/model_runner.py`。**开源生态里路径是会动的**，
本文给路径是为了让你找得到，不是为了让你背下来。

**不要为读源码而读源码。** §1.3 那三种情形里，读源码都是浪费。
多数人的正确顺序是：先用会用的那一档把活干出来，等遇到具体障碍再下潜。
下潜一次解决一个真问题，比连续三个月泡在框架里强。

**工具解决不了模型能力问题。** 本文讲的是工程栈。
模型答得不好，那是大模型运行时与提示工程那一层的事——
《[一次 API 调用里发生了什么：从分词到采样的完整链路](../../L2-model-runtime/llm-request-lifecycle/index.md)》
讲的是这一层。把推理框架调得再快，也变不出模型没有的知识。

---

## 引用

| 来源 | 用途 | 链接 |
| --- | --- | --- |
| vLLM 仓库与设计文档 | 调度器、KV cache、引擎、注意力后端、压测脚本的路径 | https://github.com/vllm-project/vllm |
| vLLM 官方文档 | 版本化的配置项与部署说明 | https://docs.vllm.ai/en/latest/ |
| llama.cpp 仓库与 `docs/development/` | 模型结构、计算图、后端、加模型指引 | https://github.com/ggml-org/llama.cpp |
| Transformers 仓库与文档 | 建模文件、生成循环、KV cache、模型加载路径 | https://github.com/huggingface/transformers |
| PyTorch 仓库与文档 | FSDP、autograd 引擎、`torch._dynamo` 路径 | https://github.com/pytorch/pytorch |
| MCP Python SDK 仓库 | 协议实现：skills、elicitation、requestState、扩展协商 | https://github.com/modelcontextprotocol/python-sdk |
| FAISS 仓库与官网 | HNSW、倒排表、Python 绑定路径 | https://github.com/facebookresearch/faiss |
| LangGraph 仓库 | Pregel 执行循环与状态定义路径 | https://github.com/langchain-ai/langgraph |
| SGLang 仓库与文档 | 调度器、注意力后端、OpenAI 兼容入口路径 | https://github.com/sgl-project/sglang |
| DeepSpeed 仓库 | ZeRO 分片与运行时路径 | https://github.com/deepspeedai/DeepSpeed |
| PEFT 仓库 | LoRA 的层实现与模型集成路径 | https://github.com/huggingface/peft |
| Nsight Systems / Nsight Compute 官方文档 | 系统级与 kernel 级剖析工具（无公开仓库） | https://docs.nvidia.com/nsight-systems/UserGuide/index.html |
| Anthropic MCP 官方规范 | 协议本体，与本文的实现路径互为对照 | https://modelcontextprotocol.io/specification/2026-07-28/changelog.md |
