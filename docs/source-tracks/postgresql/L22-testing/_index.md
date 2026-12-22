---
title: "测试框架与回归验证"
description: "测试框架与回归验证：PostgreSQL 怎么测自己——pg_regress 的期望比对、isolationtester 的并发编排、TAP 的节点管理，四套测试引擎各管住哪一类行为。"
cascade:
  categories:
    - 测试框架与回归验证
tags:
  - 测试框架与回归验证
---

# 测试框架与回归验证

能读懂 PostgreSQL 怎么测自己：pg_regress 的期望比对、isolationtester 的并发编排、TAP 的节点管理用得起来，给一处行为变化配得上得了 CI 的测试。

> **本系列的目标**：能读懂 PostgreSQL 怎么测自己。

这一段讲**测试引擎**。同合集的分工：L01–L21 讲的是机制「是什么、为什么」，
这一系列讲的是**证明层**——「这些行为怎么被证明没被改坏」。期望比对、并发编排、
节点管理三套设施怎么协同，给一处行为变化配上测试，是读源码与改源码之间那道桥。
锚点是 **PG 18 源码树的 `src/test/`**；篇目规划见
`design/PostgreSQL合集测试引擎系列规划.md`。

## 这一段分几块

- **L22.0 版图与骨架**（1 篇）
- L22.1 pg_regress 回归套件 / L22.2 isolationtester 隔离测试 / L22.3 TAP 工具级测试 —— 随后续文章逐步开张

## 本系列文章

| 文章 | 回答什么问题 |
| --- | --- |
| [测试引擎版图：make check 的世界](./testing-engine-map/index.md) | PG 的四套测试引擎各管哪类行为，给一处行为变化配测试从哪套入手 |
