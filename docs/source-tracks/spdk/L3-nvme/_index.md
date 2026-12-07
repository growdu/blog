---
title: "NVMe 协议栈"
description: "SPDK 的 NVMe 驱动怎么建模：控制器与队列对怎么配、doorbell 怎么敲、一次读请求怎么走到硬件再走回来。"
cascade:
  categories:
    - NVMe 协议栈
tags:
  - NVMe 协议栈
---

# NVMe 协议栈

SPDK 的 NVMe 驱动怎么建模：控制器与队列对怎么配、doorbell 怎么敲、一次读请求怎么走到硬件再走回来。

NVMe 是 SPDK 的地基设施，也是这套代码里**最贴近硬件**的一层。这里的每个结构体都对着一份 NVMe 规范里的字段 —— 读懂这一章，就读懂了 SPDK 怎么把协议翻译成内存写和轮询。

## 本系列文章

- [NVMe 控制器与队列对](./learning-path/05-NVMe控制器与队列对.md) —— 起步文
- [一次 NVMe 读请求的完整路径](./learning-path/06-一次NVMe读请求的完整路径.md) —— 进阶文
