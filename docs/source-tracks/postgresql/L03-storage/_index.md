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

## 这一段分几块

- **L03.1 缓冲池与页**（4 篇）
- **L03.2 共享内存与 IPC**（6 篇）
- **L03.3 存储抽象与文件**（2 篇）

## 主线章节

| 章 | 章节 | 回答什么问题 |
| --- | --- | --- |
| 04 | [存储抽象层 SMGR](./learning-path/04-storage-abstraction.md) | 数据落在哪一层文件上？谁来 open 它？ |
| 05 | [缓冲区管理](./learning-path/05-buffer-manager.md) | 磁盘上的页是怎么被读进内存的？ |

> 主线一共 25 章，顺序见[这条线的落地页](../_index.md)。
