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

- **L22.0 版图与骨架**（1 篇）—— 四套引擎的全景与选型
- **L22.1 pg_regress 回归套件**（1 篇）—— 期望比对链路
- **L22.2 isolationtester 隔离测试**（1 篇）—— 死锁剧本解剖
- **L22.3 TAP 工具级测试**（1 篇）—— 集群编排导读
- **L22.4 test modules 与测试设施**（1 篇）—— 设施五类盘点与注入点深挖
- **L22.5 实战走场**（1 篇）—— 一个逻辑复制需求的完整配测试流程
- P2：社区 CI 与补丁的测试门槛（cfbot）—— 按需

## 本系列文章

| 文章 | 回答什么问题 |
| --- | --- |
| [测试引擎版图：make check 的世界](./testing-engine-map/index.md) | PG 的四套测试引擎各管哪类行为，给一处行为变化配测试从哪套入手 |
| [pg_regress：一条 SQL 的期望比对链路](./pg-regress-expected-diff-chain/index.md) | 一次 `make check` 从临时实例到 diff 落盘的完整链路，失败证据怎么读 |
| [isolationtester：一份死锁剧本的解剖](./isolationtester-deadlock-spec-anatomy/index.md) | 并发行为怎么被钉成逐字节可复现的用例 |
| [TAP 与 PostgreSQL::Test：从一个六十行的文件读起](./tap-cluster-node-testing/index.md) | 工具级与多节点行为怎么写成受控集群上的断言 |
| [test modules：测试自用的内核设施](./testing-modules-facilities/index.md) | 正常流程走不到的内核路径怎么被测试够到 |
| [实战：给一个逻辑复制需求配测试](./logical-replication-test-walkthrough/index.md) | 选型表怎么在一个真实需求上落地：拆行为、选引擎、抄样板、先红一次 |
