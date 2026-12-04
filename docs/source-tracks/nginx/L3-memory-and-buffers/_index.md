---
title: "内存与缓冲"
description: "nginx 的内存几乎不还给系统：内存池、slab 分配器、buffer 与 chain 各自解决什么问题，请求体是怎么被一段段搬进内存的。"
cascade:
  categories:
    - 内存与缓冲
tags:
  - 内存与缓冲
---

# 内存与缓冲

nginx 的内存几乎不还给系统：内存池、slab 分配器、buffer 与 chain 各自解决什么问题，请求体是怎么被一段段搬进内存的。

> **本阶段的目标**：内存池、slab 分配器、buffer 与 chain —— nginx 的内存为什么几乎不还给系统。

这一阶段讲 nginx 的**内存观**。它和 PostgreSQL 那种「页为单位、缓存为主」的路子完全不同：nginx 上来就**一次性向系统要一大块内存**，之后靠 pool 与 slab 在里面自己切。理解了这套切法，后面 `proxy_buffer_size`、`client_body_buffer_size` 这些参数才有落点。

## 本系列文章

| # | 章节 | 回答什么问题 |
| --- | --- | --- |
| 05 | [内存池与 slab 分配器](./learning-path/05-内存池与slab分配器.md) | 一块内存怎么被切成 pool？slab 怎么在 pool 里分配对象？ |
| 06 | [buffer 与 chain](./learning-path/06-buffer与chain.md) | buffer 和 chain 各是什么？请求体是怎么被读成一条链的？ |

每一段都是**两篇**：一篇起步文、一篇进阶文。先把起步文读完再动进阶文 ——
后者默认你已经知道前一章的落点。

## 下一阶段

L4「配置系统」：配置文件怎么被切成 token、指令怎么注册与合并、server 与 location 怎么被选中。

[← 回到 nginx 源码内核](../_index.md)
