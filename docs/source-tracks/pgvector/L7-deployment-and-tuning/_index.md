---
title: "落地与调优"
description: "一条向量检索链路怎么搭起来、怎么调好：建表与灌数据的顺序、索引什么时候建、过滤为什么只能放在扫描之后、迭代扫描的两个终止条件、分区与多租户隔离；以及召回率怎么量、参数怎么调。"
cascade:
  categories:
    - 落地与调优
tags:
  - 落地与调优
---

# 落地与调优

一条向量检索链路怎么搭起来、怎么调好：建表与灌数据的顺序、索引什么时候建、
过滤为什么只能放在扫描之后、迭代扫描的两个终止条件、分区与多租户隔离；
以及召回率怎么量、参数怎么调。

L1 到 L6 讲的是**里面**——类型怎么存、距离怎么算、索引怎么建、怎么扫、
为什么非写新索引不可。这一系列站在**外面**，看一条真实的链路怎么搭起来。

两章：

- **链路篇**——从建表到监控的完整落地，每个决定背后是什么。
- **调优篇**——召回率怎么量、延迟怎么量、参数怎么调。

## 本系列文章

- [从建表到监控：一条向量检索链路的落地](./pipeline-from-table-to-monitor/index.md) —— 起步文
- [召回率与延迟怎么量怎么调](./measuring-and-tuning-recall/index.md) —— 进阶文

## 这一系列覆盖的源码

| 文件 | 讲什么 |
| --- | --- |
| `src/hnswbuild.c` | 维度约束、`ef_construction ≥ 2 × m` |
| `src/ivfbuild.c` | 采样数公式与「数据太少」的 NOTICE |
| `src/hnswscan.c` | 迭代扫描的两个终止条件 |
| `src/hnsw.c` / `src/ivfflat.c` | GUC 默认值与成本估算 |
| `src/vector.c` | `binary_quantize` 的符号位量化 |
| `src/backend/executor/execScan.c` | 过滤在索引 AM 返回之后施加 |

**版本锚点**：`/Users/growduduan/cwork/pgvector`，
`git describe` = `v0.8.7-147-g11d2b80`，HEAD = `11d2b80`。

## 三个最该记住的事实

**一、过滤在扫描之后。**
`category_id = 123` 进不了向量索引，它成了堆层过滤条件——
`execScan.c:ExecScan` 的 `ExecQual` 在索引 AM 吐出一条元组之后才判断。
10% 的过滤条件配默认的 `ef_search = 40`，平均只命中 4 行。

**二、没有 ORDER BY 就不会用 ANN 索引。**
`src/hnsw.c:hnswcostestimate` 与 `src/ivfflat.c:ivfflatcostestimate` 两处都写着
"Never use index without order"，代价直接设成无穷大。

**三、调参分两类。**
`ef_search` / `probes` 是查询期的，改完立刻生效；
`ef_construction` / `m` / `lists` 是建索引期的，**改了必须重建索引**。
而且 HNSW 有一条硬约束：`ef_construction ≥ 2 × m`。

## 这条线的完整读法

| 系列 | 主题 |
| --- | --- |
| L1 | 四种类型的内存布局与距离算子 |
| L2 | 两张类型适配表与索引访问方法 |
| L3 | HNSW 的分层图 |
| L4 | IVFFlat 的倒排 |
| L5 | SQL 表面与运维 |
| L6 | 为什么 PostgreSQL 不够 |
| L7 | 落地与调优 |

**先字节、再算子、再骨架、再算法、再表面，回头看起点，最后落到地上。**
读到这里，pgvector 这条线从「为什么需要它」到「怎么把它用好」就闭环了。
