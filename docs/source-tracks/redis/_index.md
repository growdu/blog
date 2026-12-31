---
title: "Redis 源码内核"
description: "Redis 源码内核：从一棵 23 万行的 C 树怎么读起，到一个 key 怎么在内存里落位、怎么在盘上留存、怎么复制到备机，再到扩展与线上定位，一条主线 16 章。"
cascade:
  categories:
    - Redis 源码内核
tags:
  - Redis 源码内核
---

# Redis 源码内核

从一棵 23 万行的 C 树怎么读起，到一个 key 怎么在内存里落位、怎么在盘上留存、
怎么复制到备机，再到扩展与线上定位，一条主线 16 章。

这条线讲的是**源码**：Redis 的每一层到底在做什么、为什么这么设计、性能损耗落在哪。

主线是 **16 章**，分 **8 个系列**：每一段读两篇 —— 一篇起步文、一篇进阶文，
读完这一段你就多回答得出一个真问题。

> **本线的版本坐标**：所有行号锚定 `/work/ai/cwork/redis`，分支 `unstable`，
> `git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55f`。
>
> **版本号为什么是 `255.255.255`**：`src/version.h:REDIS_VERSION` 是 unstable 分支的占位符，
> 真实发布号在切稳定分支时人工改写。认准 `git describe --tags` 的结果，
> 别拿 `INFO` 里的 `redis_version` 当版本。
>
> **不要拿它去对 7.x 的老文章** —— 这棵树里哈希表换了实现、键空间换了容器、
> 对象结构换了位置、zset 多了一档 B+ tree。下面每章都会显式点名差异。

**每章的「引用」表是这篇文章的账本**：你可以拿着它逐条回到源码核对。
这是这条线与网上那些 Redis 源码文章的根本区别 —— 那些文章的行号没人核过。

## 系列

- [环境与起步](./L1-getting-started/_index.md) —— 先把这棵树编译起来，把它的地图画出来
- [内存与字符串底座](./L2-memory-and-strings/_index.md) —— 内存从哪来、被谁记着账；字符串怎么做到「长度已知」
- [数据结构与编码](./L3-data-structures/_index.md) —— 一个 key 在内存里到底长什么样
- [命令执行与对象](./L4-command-execution/_index.md) —— 命令怎么被找到、怎么被检查、怎么被执行
- [网络与事件循环](./L5-networking/_index.md) —— 一个字节怎么变成一条命令
- [持久化与复制](./L6-persistence-and-replication/_index.md) —— 数据怎么不丢；备机怎么追上来
- [集群与高可用](./L7-cluster-and-ha/_index.md) —— 怎么分片、怎么发现故障、怎么切主
- [扩展与可观测](./L8-extensions-and-observability/_index.md) —— 怎么不改内核加功能；线上出事先看哪几个数

## 本系列文章

### L1 环境与起步

- [源码树地图：一棵 23 万行的 C 树怎么读](./L1-getting-started/learning-path/01-源码树地图与构建.md) —— 起步文
- [启动全流程与配置系统](./L1-getting-started/learning-path/02-启动全流程与配置系统.md) —— 进阶文

### L2 内存与字符串底座

- [zmalloc：Redis 怎么记自己的内存](./L2-memory-and-strings/learning-path/03-zmalloc与内存记账.md) —— 起步文
- [sds：为什么 Redis 不用 char*](./L2-memory-and-strings/learning-path/04-sds字符串.md) —— 进阶文

### L3 数据结构与编码

- [kvstore 与 dict：键空间的三层结构](./L3-data-structures/learning-path/05-kvstore与dict键空间.md) —— 起步文
- [紧凑编码：listpack / quicklist / intset 与编码转换](./L3-data-structures/learning-path/06-紧凑编码与编码转换.md) —— 进阶文

### L4 命令执行与对象

- [命令表：480 个 JSON 怎么变成命令](./L4-command-execution/learning-path/07-命令表与命令查找.md) —— 起步文
- [一次命令的完整生命周期](./L4-command-execution/learning-path/08-一次命令的完整生命周期.md) —— 进阶文

### L5 网络与事件循环

- [RESP 协议与连接层](./L5-networking/learning-path/09-RESP协议与连接层.md) —— 起步文
- [事件循环与 IO 多线程](./L5-networking/learning-path/10-事件循环与IO多线程.md) —— 进阶文

### L6 持久化与复制

- [RDB 与 AOF：数据怎么落到盘上](./L6-persistence-and-replication/learning-path/11-RDB与AOF.md) —— 起步文
- [复制链路：从 PSYNC 到增量](./L6-persistence-and-replication/learning-path/12-复制链路从PSYNC到增量.md) —— 进阶文

### L7 集群与高可用

- [Redis Cluster：槽位、重定向与故障检测](./L7-cluster-and-ha/learning-path/13-RedisCluster槽位与重定向.md) —— 起步文
- [Sentinel：主从切换的状态机](./L7-cluster-and-ha/learning-path/14-Sentinel与故障切换.md) —— 进阶文

### L8 扩展与可观测

- [脚本与模块：Lua、FUNCTION 与 Module API](./L8-extensions-and-observability/learning-path/15-脚本与模块LuaFUNCTION与ModuleAPI.md) —— 起步文
- [可观测与性能定位](./L8-extensions-and-observability/learning-path/16-可观测与性能定位.md) —— 进阶文

## 这棵树和教科书 Redis 的出入

写这条线之前，先把「网文讲的和这棵树不一样的」这几处摆出来。
这几处每章都会再点名一次，但先在这里看一遍全貌：

| 位置 | 教科书（7.x） | 这棵树（unstable） |
| --- | --- | --- |
| 哈希表 | `dictEntry **ht_table[2]` + 冲突挂 entry 链表 | **64 字节 bucket + child bucket 链**新实现，桶内 7 个槽位 |
| 键空间 | `redisDb->dict` 直接存 key | **`kvstore`** 包在 dict 外面，集群模式下按槽位切成 16384 个 dict |
| 对象结构 | `struct redisObject` 在 `src/server.h` | 挪到了 **`src/object.h`**，且多出 `iskvobj` 位与 `metabits` 元数据位图 |
| 过期时间 | 单独一张 `expires` 表，键值对存时间戳 | **时间戳搬进对象元数据**（`keymeta.h`，类 0 固定给 TTL） |
| zset | listpack / skiplist+dict 二选一 | 多一档 **B+ tree**（`src/zset_btree.c`，`OBJ_ENCODING_BTREE`） |

另外三处「名字对不上」的坑：

- `src/vector.c` **不是**「向量集」，是一个通用 append-only 动态数组；
  真正的向量集是**模块** `modules/vector-sets`；
- `src/fwtree.c` 是 **Fenwick Tree（树状数组）**，不是「模糊树」；
- `src/hash_entry.c` 对应网文里的 `hashType*` 那层，**没有** `src/hashtable.c`。

## 这棵树自带的新东西

网文里根本查不到、但 2024 年之后的 Redis 确实有了的东西：

- **模块编排层** —— 顶层 `Makefile` 是模块编排器，`make` 走 `scripts/build.sh`，
  模块按 `modules/manifest.mk` 决定编不编；
- **命令 JSON 化** —— `src/commands/*.json`（480 个）生成 `src/commands.def`，
  命令元数据不再手写；
- **keyspace 元数据** —— 过期时间搬进对象位图，模块还能挂自己的元数据类；
- **内存预取** —— `src/memory_prefetch.c`，批量命令提前把 key 拉进 cache；
- **IO 多线程** —— `src/iothread.c` + `src/threads_mngr.c`，读写下沉到线程池；
- **B+ tree zset** —— `src/zset_btree.c`。

**这六样就是这条线存在的理由。**
