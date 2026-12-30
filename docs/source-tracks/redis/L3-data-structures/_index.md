---
title: "数据结构与编码"
description: "一个 key 在内存里到底长什么样：这棵树的新 dict（64 字节 bucket 与 child bucket 链）与 kvstore 怎么组织键空间，listpack / quicklist / intset 这几个紧凑容器各是什么形状，编码转换的阈值从哪来。"
cascade:
  categories:
    - 数据结构与编码
tags:
  - 数据结构与编码
---

# 数据结构与编码

一个 key 在内存里到底长什么样：这棵树的新 dict（64 字节 bucket 与 child bucket 链）
与 kvstore 怎么组织键空间，listpack / quicklist / intset 这几个紧凑容器各是什么形状，
编码转换的阈值从哪来、转换在哪个函数里做。

这是整条线**最有辨识度的一段**。网文讲 Redis 必讲「小 key 用 listpack、
大 key 用 hashtable」，但**没人告诉你转换的阈值从哪来、转换在哪个函数里做**。

> **本系列的版本坐标**：所有行号锚定 `/work/ai/cwork/redis`，分支 `unstable`，
> `git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55f`。

## 本系列的主线章节

| # | 章节 | 回答什么问题 |
| --- | --- | --- |
| 05 | [kvstore 与 dict：键空间的三层结构](./learning-path/05-kvstore与dict键空间.md) | 一个 key 存在哪？槽位怎么定？桶里装的是什么？ |
| 06 | [紧凑编码：listpack / quicklist / intset 与编码转换](./learning-path/06-紧凑编码与编码转换.md) | 小对象怎么省内存？什么时候转、转在哪个函数？ |

## 本系列会点名的几处「网文对不上」

- 哈希表**不是** `dictEntry **buckets` 加冲突链表了 —— 是 **64 字节一个 bucket、
  桶内 7 个槽位、满了挂子桶**；
- 键空间**不是**一个 `dict` —— 是 `kvstore` 包着一组 dict，集群模式下按槽位切成 16384 个；
- **键和值统一成了一个对象**（`kvobj`），过期时间也搬进了这个对象的元数据位；
- 桶里存了哈希的**高 8 位**，查找时先按它过滤，不匹配的条目连指针都不用解引用。

## 下一系列

L4「命令执行与对象」：命令怎么被找到、怎么被检查、怎么被执行、什么时候被拒。

[← 回到 Redis 源码内核](../_index.md)
