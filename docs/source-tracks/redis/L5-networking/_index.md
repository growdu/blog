---
title: "网络与事件循环"
description: "一个字节怎么变成一条命令、答案怎么写回 socket：RESP2 与 RESP3 的类型标记与 HELLO 协商、连接层怎么把 socket/TLS/unix 抽象成一套、事件循环怎么调度文件事件与时间事件，以及这棵树新设计的 IO 线程到底下放了哪一段。"
cascade:
  categories:
    - 网络与事件循环
tags:
  - 网络与事件循环
---

# 网络与事件循环

一个字节怎么变成一条命令、答案怎么写回 socket：RESP2 与 RESP3 的类型标记与
`HELLO` 协商、连接层怎么把 socket / TLS / unix socket 抽象成一套、
事件循环怎么调度文件事件与时间事件，以及这棵树新设计的 IO 线程到底下放了哪一段。

这一阶段是**执行主干的后半段**。L4 之前，读者对「Redis 是单线程」只有口号级别的理解；
读完这一段才知道 —— **单线程的是命令执行那一段，读写是可以在别的线程上做的**。

> **本阶段的版本坐标**：所有行号锚定 `/work/ai/cwork/redis`，分支 `unstable`，
> `git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55f`。

## 本阶段的主线章节

| # | 章节 | 回答什么问题 |
| --- | --- | --- |
| 09 | [RESP 协议与连接层](./learning-path/09-RESP协议与连接层.md) | 字节怎么变成命令？RESP2 和 RESP3 差在哪？ |
| 10 | [事件循环与 IO 多线程](./learning-path/10-事件循环与IO多线程.md) | 十万连接怎么扛？IO 线程下放了哪一段？ |

## 本阶段会点名的几处「网文对不上」

- `src/resp_parser.c` 解析的是**回包**，不是请求；
- `src/threads_mngr.c` 看着像线程池，其实是 **Linux 信号回调 API** 的封装；
- 真正的 IO 线程设计在 `src/iothread.c` —— 它管的是**读**，写还是主线程做的。

## 下一阶段

L6「持久化与复制」：数据怎么不丢；备机怎么追上来、断线怎么续。

[← 回到 Redis 源码内核](../_index.md)
