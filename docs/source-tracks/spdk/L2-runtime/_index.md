---
title: "运行时地基"
description: "SPDK 的运行时怎么搭起来：自己的线程抽象、reactor 事件循环、以及两个最底层的无锁数据结构。"
cascade:
  categories:
    - 运行时地基
tags:
  - 运行时地基
---

# 运行时地基

SPDK 的运行时怎么搭起来：自己的线程抽象、reactor 事件循环、以及两个最底层的无锁数据结构。

SPDK 不做通用的异步框架，它只解决一件事：**让回调在对的线程上、以可预测的延迟跑起来**。这套东西是上面每一层的地基 —— NVMe 完成回调、RPC 响应、bdev 完成，都跑在它上面。

## 本系列文章

- [线程与事件循环：谁在跑这个回调](./learning-path/03-线程与事件循环.md) —— 起步文
- [无锁底座：ring 与 mempool](./learning-path/04-ring与mempool.md) —— 进阶文
