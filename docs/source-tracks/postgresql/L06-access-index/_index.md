---
title: "索引通用层"
description: "索引通用层：能说清索引的通用层（am、scan、insert）怎么把具体的索引实现接进来。"
cascade:
  categories:
    - 索引通用层
tags:
  - 索引通用层
---

# 索引通用层

能说清索引的通用层（am、scan、insert）怎么把具体的索引实现接进来。

> **本阶段的目标**：能说清索引的通用层（am、scan、insert）怎么把具体的索引实现接进来。

这一段对应 PostgreSQL 源码的 `access/index` 模块。

