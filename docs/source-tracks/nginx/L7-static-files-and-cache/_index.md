---
title: "静态文件与缓存"
description: "静态文件怎么被送出去（sendfile 与 aio 的边界）、file cache 怎么存、open file cache 怎么省掉系统调用。"
cascade:
  categories:
    - 静态文件与缓存
tags:
  - 静态文件与缓存
---

# 静态文件与缓存

静态文件怎么被送出去（sendfile 与 aio 的边界）、file cache 怎么存、open file cache 怎么省掉系统调用。

> **本系列的目标**：静态文件怎么被送出去、file cache 怎么存、open file cache 怎么省系统调用。

这一系列讲 nginx 的**另一条主用途**：发静态文件。这条路上有三套缓存机制，很容易混：proxy cache 缓存的是**上游的响应**，file cache 缓存的是**磁盘文件的内容**，open file cache 缓存的是**文件描述符与元数据**。

## 本系列文章

| # | 章节 | 回答什么问题 |
| --- | --- | --- |
| 13 | [静态文件与 sendfile](./learning-path/13-静态文件与sendfile.md) | 零拷贝到底省了什么？aio 什么时候反而不划算？ |
| 14 | [文件缓存](./learning-path/14-文件缓存.md) | file cache 与 open file cache 各自缓存的是什么？ |

每一段都是**两篇**：一篇起步文、一篇进阶文。先把起步文读完再动进阶文 ——
后者默认你已经知道前一章的落点。

## 下一系列

L8「stream 与扩展」：TCP 代理（stream 模块）怎么做、DNS 怎么解析、日志怎么落盘、编译期选项怎么决定这些模块在不在。。

[← 回到 nginx 源码内核](../_index.md)
