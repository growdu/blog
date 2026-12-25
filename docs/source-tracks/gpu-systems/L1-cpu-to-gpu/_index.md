---
title: "GPU 编程入门：从 CPU 到 GPU"
description: "从一个循环判断哪些迭代能并行、数据搬运是否划算，再看线程组织、访存和 CUDA 迁移步骤。"
cascade:
  categories:
    - GPU 编程入门：从 CPU 到 GPU
tags:
  - GPU 编程入门：从 CPU 到 GPU
---

# GPU 编程入门：从 CPU 到 GPU

从一个循环判断哪些迭代能并行、数据搬运是否划算，再看线程组织、访存和 CUDA 迁移步骤。


## 本系列文章

- [从 CPU 到 GPU：并行思维的三次转向](./cpu-to-gpu-paradigm/index.md) —— 起步文
- [主机与设备之间的数据搬运：为什么你的 kernel 在等 PCIe](./host-device-transfer-overlap/index.md) —— 进阶文
