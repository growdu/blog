---
title: "模型执行与算子"
description: "权重怎么从磁盘进显存、量化的 scale 存在哪、attention 后端怎么按硬件挑、csrc/ 里的 CUDA 算子怎么被 Python 调起来。"
cascade:
  categories:
    - 模型执行与算子
tags:
  - 模型执行与算子
---

# 模型执行与算子

权重怎么从磁盘进显存、量化的 scale 存在哪、attention 后端怎么按硬件挑、
`csrc/` 里的 CUDA 算子怎么被 Python 调起来。

这一系列把**「一次 forward 到底执行了什么」**拆开：前半章讲加载 —— safetensors 怎么读、
权重怎么按并行切、量化参数怎么跟着走；后半章讲执行 —— attention 后端的选择表在哪、
自定义算子怎么注册、kernel 怎么拿到 KV cache 的 block 表。

## 本系列文章

- [模型加载与权重：loader、量化与显存映射](./learning-path/07-模型加载与权重.md) —— 起步文
- [Attention 后端与 CUDA 算子](./learning-path/08-attention后端与算子.md) —— 进阶文
