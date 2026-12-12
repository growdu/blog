---
title: "HTTP 协议栈"
description: "请求行、请求头、请求体怎么被解析，keepalive 怎么复用连接；HTTP/2 与 HTTP/3 各自换掉了哪一层。"
cascade:
  categories:
    - HTTP 协议栈
tags:
  - HTTP 协议栈
---

# HTTP 协议栈

请求行、请求头、请求体怎么被解析，keepalive 怎么复用连接；HTTP/2 与 HTTP/3 各自换掉了哪一层。

> **本系列的目标**：请求行、请求头、请求体怎么被解析；HTTP/2 与 HTTP/3 各换了哪一层。

这一系列讲 nginx 的**协议层**。HTTP/1.1 那一套在 nginx 里是「一条连接一个请求」的顺序状态机；HTTP/2 把它换成了多路复用，HTTP/3 直接换掉了传输层。读懂这三者的差别，才知道为什么 `worker_connections` 在 HTTP/2 下要重新算。

## 本系列文章

| # | 章节 | 回答什么问题 |
| --- | --- | --- |
| 09 | [请求解析](./learning-path/09-请求解析.md) | 一个请求从字节到结构体要经过几步？ |
| 10 | [HTTP/2 与 HTTP/3](./learning-path/10-HTTP2与HTTP3.md) | 多路复用与 QUIC 分别把状态机挪到了哪里？ |

每一段都是**两篇**：一篇起步文、一篇进阶文。先把起步文读完再动进阶文 ——
后者默认你已经知道前一章的落点。

## 下一系列

L6「反向代理与负载均衡」：upstream 怎么选后端、连接怎么复用、四种调度算法各按什么挑。

[← 回到 nginx 源码内核](../_index.md)
