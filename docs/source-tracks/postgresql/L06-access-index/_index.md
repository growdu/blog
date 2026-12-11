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

## 主线章节

| 章 | 章节 | 回答什么问题 |
| --- | --- | --- |
| 20 | [索引访问方法：AM 通用层与扫描接口](./learning-path/20-index-am-framework.md) | 加一个索引方法，为什么实现十几个函数就够了？ |
| 07 | [B-Tree 索引](./learning-path/07-btree-index.md) | 索引为什么快？它是怎么被访问的？ |
| 10 | [进阶特性](./learning-path/10-advanced-topics.md) | 扩展怎么写？新特性怎么进内核？ |

> 主线一共 25 章，顺序见[这条线的落地页](../_index.md)。
