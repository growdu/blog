---
title: "命令执行与对象"
description: "命令怎么被找到、怎么被检查、怎么被执行、什么时候被拒：480 个命令 JSON 怎么生成 commands.def，命令表怎么建怎么查，processCommand 到 call 这条链上有哪些关卡。"
cascade:
  categories:
    - 命令执行与对象
tags:
  - 命令执行与对象
---

# 命令执行与对象

命令怎么被找到、怎么被检查、怎么被执行、什么时候被拒：480 个命令 JSON 怎么生成
`commands.def`，命令表怎么建怎么查，`processCommand` 到 `call` 这条链上有哪些关卡，
以及过期与淘汰这两个后台机制怎么配合。

这一系列是**执行主干的前半段**。读完你应该能指着源码回答：
「这条命令为什么被拒了」——是命令表里没有、是 arity 对不上、是 OOM、
还是过期键被拦下来了。

> **本系列的版本坐标**：所有行号锚定 `/work/ai/cwork/redis`，分支 `unstable`，
> `git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55f`。

## 本系列的主线章节

| # | 章节 | 回答什么问题 |
| --- | --- | --- |
| 07 | [命令表：480 个 JSON 怎么变成命令](./learning-path/07-命令表与命令查找.md) | 命令的元数据从哪来？命令表怎么建、怎么查？ |
| 08 | [一次命令的完整生命周期](./learning-path/08-一次命令的完整生命周期.md) | 从 `processCommand` 到 `call`，中间有哪些关卡？ |

## 本系列会点名的几处「网文对不上」

- 命令的元数据**不是手写的** —— `src/commands/*.json` 生成 `src/commands.def`；
- 命令表**不是一个 C 数组** —— 建好之后放进一个 `dict`，查命令走字典；
- 过期检查**不在 `src/expire.c`** —— `expireIfNeeded` 在 `src/db.c` 里，
  `src/expire.c` 装的是主动过期周期。

## 下一系列

L5「网络与事件循环」：一个字节怎么变成一条命令、答案怎么写回 socket。

[← 回到 Redis 源码内核](../_index.md)
