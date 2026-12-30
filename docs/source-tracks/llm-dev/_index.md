---
title: "大模型开发"
description: "先看清要投哪一类岗位，再把大模型做成一个能上线的系统：岗位地图、开发环境、模型运行时、提示与上下文、检索增强、Agent 与推理服务、评测与成本、应用开发、多模态与实时交互。"
cascade:
  categories:
    - 大模型开发
tags:
  - 大模型开发
---

# 大模型开发

先看清要投哪一类岗位，再把大模型做成一个能上线的系统：岗位地图、开发环境、模型运行时、提示与上下文、检索增强、Agent 与推理服务、评测与成本、应用开发、多模态与实时交互。

这条线讲的是**工程**：怎么把一个大模型接进系统，让它稳定干活、算清成本，上线之后还能观测。

开头是**岗位地图**（L0）：四类 AI 岗位的分界线、硬门槛、自测题、12 周的练法，以及一张能力地图与升级路径。它是这个合集的准备阶段 —— 职业规划入口，不是技术前置，不打算换岗可以直接跳到 L1。
L1–L8 是**工程主线**：环境 → 运行时 → 提示 → 检索 → Agent/服务 → 多模态；评测与成本（L6）、应用交付（L7）是**贯穿能力**，在真实项目里会反复回到 L2–L5 上迭代。

→「AI 到底怎么工作」这一层在 [AI 与工具](../ai-tools/_index.md) 那条线上讲——那里是原理，
这里是产品：默认你已经知道模型大致怎么工作，关心的是「怎么把它做成一个别人能用的东西」。

## 系列

- [岗位地图与能力自测](./L0-job-map/_index.md) —— 四类岗位的分界线、硬门槛、自测题与 12 周练法
- [开发环境与本地推理](./L1-dev-environment/_index.md) —— 先把环境跑起来：依赖、密钥、本地模型
- [模型运行时与能力边界](./L2-model-runtime/_index.md) —— 一次请求内部发生了什么，模型的边界在哪
- [提示词与上下文工程](./L3-prompt-context/_index.md) —— 把需求变成模型能稳定执行的任务
- [检索增强与向量](./L4-rag/_index.md) —— 分块、嵌入、重排，以及「检索到什么就答什么」
- [Agent、工具调用与推理服务](./L5-agent-serving/_index.md) —— 从能跑到上线：编排、防护、观测与成本
- [评测与成本](./L6-eval-and-cost/_index.md) —— 怎么证明它变好了，以及这要花多少钱
- [应用开发与交付](./L7-app-development/_index.md) —— 怎么把它接进真实产品交付给用户
- [多模态与实时交互](./L8-multimodal/_index.md) —— 图像、文档、音频怎么送进去，语音与实时对话怎么接

文章类型用**起步 / 进阶 / 深挖**标内容深度，**实操**标内容形式：**起步文**讲清这一层是什么、
怎么用；**进阶文**讲这一层在生产里会遇到什么、以及拿什么抓手解决；**深挖文**专挑这一层里
最容易做错的地方拆开讲；**实操文**是一条可跟着走的动手手册。各系列的阅读顺序与标注
以系列页（知识树 series_topics）为准。

**L1 另有「本地部署路径」**。四篇按依赖顺序读：从「这台机器行不行」到「装完真能跑」——
硬件基线 → 系统选型 → 存储部署 → GPU 软件栈；另有一台 12GB 消费级机器的完整部署实录与
「HF 拉模型 → vLLM 起服务 → 客户端接入」的端到端链路实操。「工具地图与读码」「nvcc 编译
流水线」两篇是**环境就绪后的工程深挖**，不必当作跑通模型的前置条件。**这几组的所有版本
要求与规格数字都以各项目官方文档为准**，核对时间写在每篇的引用节里。

## 本系列文章

### L0 岗位地图与能力自测

- [大模型与 AI 岗位地图：招聘要求反推的能力矩阵与自测](./L0-job-map/job-map-and-skill-matrix/index.md) —— 起步文
- [大模型开发：能力地图与升级路径](./L0-job-map/capability-map/index.md) —— 参考

### L1 开发环境与本地推理

- [开发环境搭建：从零到跑通第一次模型调用](./L1-dev-environment/local-dev-setup/index.md) —— 起步文
- [本地推理与自托管：选型、部署与硬件账](./L1-dev-environment/local-inference-and-self-hosting/index.md) —— 进阶文
- [本地部署的硬件基线：显存、内存与系统门槛](./L1-dev-environment/hardware-baseline/index.md) —— 实操文
- [操作系统选型：从 Windows 20H2 到 Linux 的迁移决策](./L1-dev-environment/os-selection-and-migration/index.md) —— 实操文
- [本地存储的部署清单：从采购到装后验证](./L1-dev-environment/storage-and-disk-layout/index.md) —— 实操文
- [本地 GPU 栈落地：驱动、CUDA、vLLM 容器与工具链](./L1-dev-environment/gpu-stack-deployment/index.md) —— 实操文
- [Ubuntu 26.04 + NVIDIA 12GB：个人 AI Coding 环境部署手册](./L1-dev-environment/ubuntu26_nvidia12gb_vllm_opencode_deployment_guide.md) —— 实操文
- [HF 下载模型、vLLM 启动服务、Claude 接入:一条链路的每个名词与参数](./L1-dev-environment/hf-vllm-claude-pipeline/index.md) —— 实操文
- [大模型开发的工具地图：哪些要读源码，哪些只要会用](./L1-dev-environment/dev-toolchain-map/index.md) —— 深挖文
- [nvcc 是什么：CUDA 从 .cu 到 SASS 的编译流水线](./L1-dev-environment/nvcc-and-cuda-compilation/index.md) —— 深挖文

### L2 模型运行时与能力边界

- [一次 API 调用里发生了什么：从分词到采样的完整链路](./L2-model-runtime/llm-request-lifecycle/index.md) —— 起步文
- [模型选型与微调：什么时候该自己训一个模型](./L2-model-runtime/model-selection-and-fine-tuning/index.md) —— 进阶文
- [vLLM、PyTorch 与 Ollama：本地推理的三层栈](./L2-model-runtime/local-inference-stack/index.md) —— 深挖文

### L3 提示词与上下文工程

- [提示词与上下文工程：把需求变成模型能稳定执行的任务](./L3-prompt-context/prompt-and-context-engineering/index.md) —— 起步文
- [提示即代码：版本、评测集与回归门禁](./L3-prompt-context/prompt-as-code/index.md) —— 进阶文

### L4 检索增强与向量

- [检索增强实战：分块、嵌入、重排，与「检索到什么就答什么」](./L4-rag/rag-in-practice/index.md) —— 起步文
- [检索质量工程：用评测集把召回率拉到九成](./L4-rag/retrieval-quality-engineering/index.md) —— 进阶文
- [向量库与嵌入模型选型：索引类型、维度、距离与重建](./L4-rag/embedding-and-vector-db/index.md) —— 深挖文

### L5 Agent、工具调用与推理服务

- [Agent、工具调用与推理服务：把能跑的东西变成能上线的服务](./L5-agent-serving/agent-and-inference-serving/index.md) —— 起步文
- [Agent 的可观测与护栏：多步任务怎么不跑飞](./L5-agent-serving/agent-observability-and-guardrails/index.md) —— 进阶文
- [多智能体协作：supervisor、专家并行与 handoff](./L5-agent-serving/multi-agent-collaboration/index.md) —— 深挖文
- [MCP 的扩展体系：规范本体、Skills、Tasks 与 File Uploads](./L5-agent-serving/mcp-protocol-and-extensions/index.md) —— 深挖文

### L6 评测与成本

- [给大模型系统做评测：离线评测集、判官与回归](./L6-eval-and-cost/eval-harness/index.md) —— 起步文
- [算清大模型的账：token 成本、单位经济学与模型分流](./L6-eval-and-cost/cost-model-and-routing/index.md) —— 进阶文
- [数据飞轮：从生产日志到可回归的评测集](./L6-eval-and-cost/data-flywheel/index.md) —— 深挖文

### L7 应用开发与交付

- [应用开发入门：把模型接进你的后端](./L7-app-development/backend-integration/index.md) —— 起步文
- [生产化：流式、会话存储与多租户](./L7-app-development/production-hardening/index.md) —— 进阶文
- [提示注入纵深防御：从威胁模型到六层防线](./L7-app-development/prompt-injection-defense/index.md) —— 深挖文

### L8 多模态与实时交互

- [多模态输入：图像、文档与音频怎么送进模型](./L8-multimodal/multimodal-input/index.md) —— 起步文
- [实时交互与语音：Realtime API 与流式音频](./L8-multimodal/realtime-and-voice/index.md) —— 进阶文
