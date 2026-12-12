---
title: "KV cache 与显存"
description: "显存账怎么算平：KV cache 按 block 切之后谁来分配、显存不够时怎么抢占、跑完的请求留下的前缀怎么被后来的请求复用。"
cascade:
  categories:
    - KV cache 与显存
tags:
  - KV cache 与显存
---

# KV cache 与显存

显存账怎么算平：KV cache 按 block 切之后谁来分配、显存不够时怎么抢占、
跑完的请求留下的前缀怎么被后来的请求复用。

这一系列是 vLLM 的**看家本领**。PagedAttention 的原理在
[算力与系统 · GPU 编程](../../gpu-systems/L5-inference-serving/_index.md) 那条线里讲过，
这里讲的是**它落到代码里长什么样**：block 怎么编号、free block 怎么串成链表、
一次抢占要搬走什么、前缀缓存的哈希是怎么算出来的。

## 本系列文章

- [显存账与 PagedAttention：block 怎么管](./learning-path/05-显存账与block管理.md) —— 起步文
- [前缀缓存、抢占与换出](./learning-path/06-前缀缓存与抢占换出.md) —— 进阶文
