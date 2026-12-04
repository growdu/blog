---
title: "集群与高可用"
description: "怎么分片、怎么发现故障、怎么切主：Redis Cluster 的槽位与 MOVED/ASK 重定向、PFAIL 与 FAIL 两级故障判定、这棵树新引入的 shard 与原子槽位迁移；Sentinel 的 S_DOWN/O_DOWN 状态机与选主打分。"
cascade:
  categories:
    - 集群与高可用
tags:
  - 集群与高可用
---

# 集群与高可用

怎么分片、怎么发现故障、怎么切主：Redis Cluster 的槽位与 `MOVED`/`ASK` 重定向、
`PFAIL` 与 `FAIL` 两级故障判定、这棵树新引入的 shard 与原子槽位迁移；
Sentinel 的 `S_DOWN`/`O_DOWN` 状态机与选主打分。

这一阶段讲的是**Redis 这套实现怎么解决分布式问题**，不重讲 Raft、Paxos 那些通用理论。
分片边界在哪、故障怎么被判定为「真的挂了」而不是「网络抖了一下」、
主备切换时怎么选出一个新主 —— 这三件事的实现各不相同。

> **本阶段的版本坐标**：所有行号锚定 `/work/ai/cwork/redis`，分支 `unstable`，
> `git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55f`。

## 本阶段的主线章节

| # | 章节 | 回答什么问题 |
| --- | --- | --- |
| 13 | [Redis Cluster：槽位、重定向与故障检测](./learning-path/13-RedisCluster槽位与重定向.md) | key 怎么分片？重定向怎么走？故障怎么判定？ |
| 14 | [Sentinel：主从切换的状态机](./learning-path/14-Sentinel与故障切换.md) | 谁来判故障？谁来选新主？切换期间怎么保证不脑裂？ |

## 本阶段会点名的几处「网文对不上」

- 集群模式下键空间**按槽位切成 16384 个 dict**（`CLUSTER_SLOT_MASK_BITS` = 14），
  不是一个大 dict 加槽位标记；
- `PFAIL` 是**本地**判定，`FAIL` 是**多数节点**确认 —— 这个区分决定了
  「一个节点挂掉」和「一个节点被隔离」的处理方式完全不同；
- 这棵树引入了 **shard**（比 slot 更细的分片单位）和**原子槽位迁移**，
  这是 7.x 没有的。

## 下一阶段

L8「扩展与可观测」：怎么不改内核加功能；线上出问题时先看哪几个数字。

[← 回到 Redis 源码内核](../_index.md)
