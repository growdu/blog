---
title: "内存与字符串底座"
description: "Redis 的省内存全靠自己记账、自己管字符串：zmalloc 怎么记住每块内存多大、used_memory 怎么无锁记账、OOM 来了谁接管；sds 的五种头怎么选、一次扩容是 realloc 还是 memcpy。"
cascade:
  categories:
    - 内存与字符串底座
tags:
  - 内存与字符串底座
---

# 内存与字符串底座

Redis 的省内存全靠自己记账、自己管字符串：zmalloc 怎么在没有 `malloc_usable_size`
时记住每块内存多大、`used_memory` 怎么用 per-thread slot 无锁记账、OOM 来了谁接管；
sds 的五种头怎么选类型、一次扩容是 `realloc` 还是 `memcpy`。

这一阶段是**后面所有「省内存」话题的地基**。不懂 sds 就看不懂 listpack；
不懂 zmalloc 就看不懂 `used_memory` 那几个数，也看不懂为什么这棵树
要求所有内存分配 **8 字节对齐**。

> **本阶段的版本坐标**：所有行号锚定 `/work/ai/cwork/redis`，分支 `unstable`，
> `git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55f`。

## 本阶段的主线章节

| # | 章节 | 回答什么问题 |
| --- | --- | --- |
| 03 | [zmalloc：Redis 怎么记自己的内存](./learning-path/03-zmalloc与内存记账.md) | 一块内存怎么被记账？OOM 了谁决定放弃谁？ |
| 04 | [sds：为什么 Redis 不用 `char*`](./learning-path/04-sds字符串.md) | 字符串怎么做到「长度已知」？五种头怎么选？ |

## 本阶段会点名的几处「网文对不上」

- `zmalloc` 的前缀不只记大小，还**强制 8 字节对齐** —— 这不是优化，
  是 L3 章那套指针标记机制的前提；
- `used_memory` 不是一把全局锁，而是**按线程分槽**的无锁计数器；
- sds 的五种头不是「三种」，加上 `sdshdr8`/`sdshdr16` 一共五种。

## 下一阶段

L3「数据结构与编码」：一个 key 在内存里到底长什么样 —— 键空间怎么组织、
紧凑容器各是什么形状、编码什么时候转换。

[← 回到 Redis 源码内核](../_index.md)
