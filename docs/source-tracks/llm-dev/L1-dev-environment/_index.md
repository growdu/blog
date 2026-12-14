---
title: "开发环境与本地推理"
description: "先把环境跑起来：依赖与密钥怎么管、本地模型怎么跑、第一次请求怎么发出去；如果要把模型搬到自己机器上跑，还有硬件基线、系统选型、存储部署与 GPU 软件栈四篇实操。"
cascade:
  categories:
    - 开发环境与本地推理
tags:
  - 开发环境与本地推理
---

# 开发环境与本地推理

先把环境跑起来：依赖与密钥怎么管、本地模型怎么跑、第一次请求怎么发出去；如果要把模型
搬到自己机器上跑，还有硬件基线、系统选型、存储部署与 GPU 软件栈四篇实操。

这一系列是整条线的**第 0 步**：环境没跑通，后面所有话题都是空谈。后面几条线上
（[模型运行时](../L2-model-runtime/_index.md)、[检索增强](../L4-rag/_index.md) 这些）
默认你已经能跑通一次请求。

## 本系列文章

### 环境起步

- [开发环境搭建：从零到跑通第一次模型调用](./local-dev-setup/index.md) —— 起步文
- [本地推理与自托管：选型、部署与硬件账](./local-inference-and-self-hosting/index.md) —— 进阶文

### 本地部署专题

从「这台机器到底行不行」到「装完真的能跑起来」，前四篇按依赖顺序读，
最后一篇是一台 12GB 消费级机器的完整部署实录，装完可对照验证：

1. [本地部署的硬件基线：显存、内存与系统门槛](./hardware-baseline/index.md) —— 先把三笔账算清楚
2. [操作系统选型：从 Windows 20H2 到 Linux 的迁移决策](./os-selection-and-migration/index.md) —— 再决定换不换系统、换哪个版本
3. [本地存储的部署清单：从采购到装后验证](./storage-and-disk-layout/index.md) —— 加盘、接线、分区、验收
4. [本地 GPU 栈落地：驱动、CUDA、vLLM 容器与工具链](./gpu-stack-deployment/index.md) —— 最后把软件栈装起来
5. [Ubuntu 26.04 + NVIDIA 12GB：个人 AI Coding 环境部署手册](./ubuntu26_nvidia12gb_vllm_opencode_deployment_guide.md) —— 一条真实机器上的完整实录

### 装好之后：工具地图与读码

1. [大模型开发的工具地图：哪些要读源码，哪些只要会用](./dev-toolchain-map/index.md) —— 环境就绪之后该掌握什么、怎么读、怎么改

### 一块地基：nvcc

这是「装的时候会碰到、但没人讲清楚」的东西：

1. [nvcc 是什么：CUDA 从 .cu 到 SASS 的编译流水线](./nvcc-and-cuda-compilation/index.md) —— 一条 .cu 文件怎么变成机器码、虚拟架构与真实架构怎么配

### 从下载到接入：一条完整链路

把「下载 → 起服 → 接入」三段串成一条能跑通的命令序列：

1. [HF 下载模型、vLLM 启动服务、Claude 接入：一条链路的每个名词与参数](./hf-vllm-claude-pipeline/index.md) —— HF 拉模型、vLLM 起服、Claude Code 连本地模型，每个名词、命令、参数、环境变量逐个拆

这个专题的**统一口径**：所有版本要求、规格数字、命令都以**各项目官方文档与厂商官方页面**
为准，核对时间写在这一系列的每篇文章里；推导出来的值一律标注是推导，官方没给的写「官方未给出」。
