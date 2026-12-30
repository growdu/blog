---
title: "落地与调优"
description: "app/ 里的应用怎么跑起来、JSON-RPC 控制面怎么用，以及一次性能排查怎么分层走。"
cascade:
  categories:
    - 落地与调优
tags:
  - 落地与调优
---

# 落地与调优

app/ 里的应用怎么跑起来、JSON-RPC 控制面怎么用，以及一次性能排查怎么分层走。

前五站讲的是「SPDK 怎么工作」，这一站讲「**怎么把它用起来、出问题怎么查**」。控制面是 SPDK 的特色：整台服务器由一个 unix socket 上的 JSON-RPC 驱动，可以热插拔盘、热改配置。

## 本系列文章

- [应用层与 JSON-RPC 控制面](./learning-path/11-应用层与JSON-RPC控制面.md) —— 起步文
- [性能调优：一次排查怎么分层走](./learning-path/12-性能调优与分层排查.md) —— 进阶文
