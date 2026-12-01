---
title: "大模型开发"
description: "把大模型做成一个能上线的系统：能力边界、提示与上下文、检索增强、Agent 与推理服务、评测与成本。"
cascade:
  categories:
    - 大模型开发
tags:
  - 大模型开发
---

# 大模型开发

把大模型做成一个能上线的系统：能力边界、提示与上下文、检索增强、Agent 与推理服务、评测与成本。

这条线讲的是**工程**：怎么把一个大模型接进系统，让它稳定干活、算清成本，上线之后还能观测。

「AI 到底怎么工作」这一层在 [AI 与工具](../ai-tools/_index.md) 那条线上讲——那里是原理，
这里是产品：默认你已经知道模型大致怎么工作，关心的是「怎么把它做成一个别人能用的东西」。

## 阶段

- [模型运行时与能力边界](./L1-model-runtime/_index.md) —— 一次请求内部发生了什么，模型的边界在哪
- [提示词与上下文工程](./L2-prompt-context/_index.md) —— 把需求变成模型能稳定执行的任务
- [检索增强与向量](./L3-rag/_index.md) —— 分块、嵌入、重排，以及「检索到什么就答什么」
- [Agent、工具调用与推理服务](./L4-agent-serving/_index.md) —— 从能跑到上线：编排、防护、观测与成本
- [评测与成本](./L5-eval-and-cost/_index.md) —— 怎么证明它变好了，以及这要花多少钱

每个阶段两篇：**起步文**讲清这一层是什么、怎么用；**进阶文**讲这一层在生产里会
遇到什么、以及拿什么抓手解决。

## 本系列文章

### L1 模型运行时与能力边界

- [一次 API 调用里发生了什么：从分词到采样的完整链路](./L1-model-runtime/llm-request-lifecycle/index.md) —— 起步文
- [模型选型与微调：什么时候该自己训一个模型](./L1-model-runtime/model-selection-and-fine-tuning/index.md) —— 进阶文

### L2 提示词与上下文工程

- [提示词与上下文工程：把需求变成模型能稳定执行的任务](./L2-prompt-context/prompt-and-context-engineering/index.md) —— 起步文
- [提示即代码：版本、评测集与回归门禁](./L2-prompt-context/prompt-as-code/index.md) —— 进阶文

### L3 检索增强与向量

- [检索增强实战：分块、嵌入、重排，与「检索到什么就答什么」](./L3-rag/rag-in-practice/index.md) —— 起步文
- [检索质量工程：用评测集把召回率拉到九成](./L3-rag/retrieval-quality-engineering/index.md) —— 进阶文

### L4 Agent、工具调用与推理服务

- [Agent、工具调用与推理服务：把能跑的东西变成能上线的服务](./L4-agent-serving/agent-and-inference-serving/index.md) —— 起步文
- [Agent 的可观测与护栏：多步任务怎么不跑飞](./L4-agent-serving/agent-observability-and-guardrails/index.md) —— 进阶文

### L5 评测与成本

- [给大模型系统做评测：离线评测集、判官与回归](./L5-eval-and-cost/eval-harness/index.md) —— 起步文
- [算清大模型的账：token 成本、单位经济学与模型分流](./L5-eval-and-cost/cost-model-and-routing/index.md) —— 进阶文
