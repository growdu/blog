---
title: "WAL 记录与恢复"
description: "WAL 记录与恢复：能说清一次提交落盘了什么、崩了以后靠什么爬起来。"
cascade:
  categories:
    - WAL 记录与恢复
tags:
  - WAL 记录与恢复
---

# WAL 记录与恢复

能说清一次提交落盘了什么、崩了以后靠什么爬起来。

> **本阶段的目标**：能说清一次提交落盘了什么、崩了以后靠什么爬起来。

这一段对应 PostgreSQL 源码的 `xlog` 模块。

