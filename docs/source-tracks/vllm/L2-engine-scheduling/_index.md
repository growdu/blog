---
title: "引擎与调度"
description: "vLLM 的引擎与调度：前端进程和 EngineCore 进程怎么分工、请求怎么在 waiting 与 running 两个队列之间流转、连续批处理与分块 prefill 到底排的是什么。"
cascade:
  categories:
    - 引擎与调度
tags:
  - 引擎与调度
---

# 引擎与调度

vLLM 的引擎与调度：前端进程和 EngineCore 进程怎么分工、请求怎么在 waiting 与 running
两个队列之间流转、连续批处理与分块 prefill 到底排的是什么。

这一阶段回答的是**「谁决定下一个 step 跑哪些请求」**。vLLM 的吞吐优势大半来自这里：
不是把一个 batch 跑完再接下一个，而是每一步都重新挑一批、让新请求插进来、
让跑完的请求随时下车。搞清楚调度器，就搞清楚了 vLLM 快在哪。

## 本系列文章

- [引擎与进程模型：LLMEngine 与 EngineCore](./learning-path/03-引擎与进程模型.md) —— 起步文
- [调度器：连续批处理与分块 prefill](./learning-path/04-调度器与连续批处理.md) —— 进阶文
