---
title: "配置系统"
description: "配置文件怎么被切成 token、指令怎么注册与合并、server 与 location 怎么被选中：nginx 的配置是一套自解释的 DSL。"
cascade:
  categories:
    - 配置系统
tags:
  - 配置系统
---

# 配置系统

配置文件怎么被切成 token、指令怎么注册与合并、server 与 location 怎么被选中：nginx 的配置是一套自解释的 DSL。

> **本阶段的目标**：配置文件怎么被切成 token、指令怎么注册与合并、server 与 location 怎么被选中。

这一阶段讲 nginx 的**配置系统**。它和 Redis 的配置是两种东西：Redis 的配置是命令，nginx 的配置是一棵**运行期可查询、可合并**的树。谁覆盖谁、哪个 location 赢，靠的是模块自己注册的指令和合并函数。

## 本系列文章

| # | 章节 | 回答什么问题 |
| --- | --- | --- |
| 07 | [指令解析](./learning-path/07-指令解析.md) | 一个配置文件是怎么被读成指令树的？ |
| 08 | [server 与 location 的查找](./learning-path/08-server与location的查找.md) | 一个请求怎么找到该走哪个 server 和 location？ |

每一段都是**两篇**：一篇起步文、一篇进阶文。先把起步文读完再动进阶文 ——
后者默认你已经知道前一章的落点。

## 下一阶段

L5「HTTP 协议栈」：请求行、请求头、请求体怎么被解析，keepalive 怎么复用连接；HTTP/2 与 HTTP/3 各自换掉了哪一层。。

[← 回到 nginx 源码内核](../_index.md)
