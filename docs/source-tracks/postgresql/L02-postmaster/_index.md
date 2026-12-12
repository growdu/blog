---
title: "后台进程家族"
description: "后台进程家族：能说清 postmaster 拉起的每个后台进程各干什么、什么时候退出。"
cascade:
  categories:
    - 后台进程家族
tags:
  - 后台进程家族
---

# 后台进程家族

能说清 postmaster 拉起的每个后台进程各干什么、什么时候退出。

> **本系列的目标**：能说清 postmaster 拉起的每个后台进程各干什么、什么时候退出。

这一段对应 PostgreSQL 源码的 `postmaster` 模块。

## 这一段分几块

- **L02.1 后台进程家族**（4 篇）
- **L02.2 检查点**（1 篇）

## 主线章节

| 章 | 章节 | 回答什么问题 |
| --- | --- | --- |
| 15 | [后台进程家族：postmaster 拉起的每一个进程](./learning-path/15-background-processes.md) | postmaster fork 了哪些进程？谁看管它们？ |

> 主线一共 25 章，顺序见[这条线的落地页](../_index.md)。
