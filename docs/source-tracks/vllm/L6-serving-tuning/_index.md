---
title: "服务化与调优"
description: "把引擎变成服务：OpenAI 兼容的 API server 怎么起、tokenizer 在哪一步介入、流式输出怎么一 token 一 token 推回去，以及一次性能排查怎么分层走。"
cascade:
  categories:
    - 服务化与调优
tags:
  - 服务化与调优
---

# 服务化与调优

把引擎变成服务：OpenAI 兼容的 API server 怎么起、tokenizer 在哪一步介入、
流式输出怎么一 token 一 token 推回去，以及一次性能排查怎么分层走。

这一系列是**落地**。前面五个系列讲的是引擎内部怎么转，这一系列讲的是它怎么被外面的人用起来、
以及线上出问题的时候从哪一层开始查 —— 先看请求有没有进队列，再看调度有没有批上，
再看 KV cache 够不够，最后才轮到算子。

## 本系列文章

- [OpenAI 兼容服务：API server、tokenizer 与流式输出](./learning-path/11-服务化与流式输出.md) —— 起步文
- [性能调优：一次排查怎么分层走](./learning-path/12-性能调优与分层排查.md) —— 进阶文
