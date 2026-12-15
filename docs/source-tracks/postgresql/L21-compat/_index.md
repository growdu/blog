---
title: "兼容性与迁移"
description: "兼容性与迁移：Oracle、SQL Server、MySQL 怎么落到 PostgreSQL——兼容层、机制改写、工具转换与零停机割接，每条路的成本结构、工具链与割接剧本。"
cascade:
  categories:
    - 兼容性与迁移
tags:
  - 兼容性与迁移
---

# 兼容性与迁移

能把 Oracle、SQL Server、MySQL 的一份 schema 与流量落到 PostgreSQL：兼容层用得上、语法差算得出、增量追得上、割接切得稳。

> **本系列的目标**：能把 Oracle、SQL Server、MySQL 的一份 schema 与流量落到 PostgreSQL。

这一段讲**迁移工程**。同合集的分工：L20 的三库 DDL 两篇讲语句清单与语法表面（选型视角），L14/L15 讲逻辑复制的内核机制；这里讲的是「真要迁，怎么评估、怎么搬、怎么追增量、怎么切流」。SQL Server 一支的锚是 Babelfish 这类兼容层技术——不改应用的迁移路线。

## 这一段分几块

- **L21.0 版图与路线**（1 篇）
- L21.1 Oracle 兼容 / L21.2 SQL Server 兼容（Babelfish）/ L21.3 MySQL 兼容 / L21.4 迁移工程与割接 —— 随后续文章逐步开张

## 本系列文章

| 文章 | 回答什么问题 |
| --- | --- |
| [兼容性版图：四家怎么落到 PG](./compatibility-map/index.md) | 迁 PG 的四条路，各自的成本结构与选路判据 |
