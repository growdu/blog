---
title: "存储引擎与共享内存"
description: "存储引擎与共享内存：能说清一个页从磁盘到 buffer 再到 backend 的全过程，以及页与文件的关系。"
cascade:
  categories:
    - 存储引擎与共享内存
tags:
  - 存储引擎与共享内存
---

# 存储引擎与共享内存

能说清一个页从磁盘到 buffer 再到 backend 的全过程，以及页与文件的关系。

> **本阶段的目标**：能说清一个页从磁盘到 buffer 再到 backend 的全过程，以及页与文件的关系。

这一段对应 PostgreSQL 源码的 `storage` 模块。

