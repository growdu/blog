---
date: 2026-12-29 18:54:02
author: growdu
categories:
  - 数据结构与算法
tags:
  - 数据结构与算法
  - 树与跳表
description: "在 Redis 有序集合中区分按成员找分数和按跨度算排名，验证同分与缺失成员的行为。"
---

# Redis 排行榜怎样跳到第几名

排行榜已经能按名字找到分数，为什么还要一份有序结构？因为知道 E 得了 40 分，仍然不知道有多少人排在 E 前面。

## 一、先用 Redis 命令核对答案

在临时测试库里选一个未使用的键名，执行下面的命令。先看编码，再看顺序。

```text
ZADD demo:rank 10 A 20 B 30 D 30 C 40 E 50 F
OBJECT ENCODING demo:rank
ZRANGE demo:rank 0 -1 WITHSCORES
ZRANK demo:rank E
ZRANK demo:rank D
ZRANK demo:rank X
```

按分数升序，E 前面有 A、B、C、D，所以返回 4。D 虽然先写入，同分时成员按字节序比较，C 在 D 前，D 的排名为 3。X 不存在，返回 nil。若产品把最高分叫第一名，可用 ZREVRANK，再把非空结果加一。降序下同分成员的遍历方向也会反转。

## 二、用跨度代替逐个计数

打开[跳表实验](/labs/algorithms/#skiplist)。底层保存全部成员，上层只保留一部分。头到 D 的高层指针跨度为 4，表示沿底层前进四个位置。再往右会越过 E，于是下降，最后从 D 到 E 加 1。内部位置 5 减去 1 就是命令返回的 4。

同一份数据完全可以有不同的层高。层高随机，实验固定了一次可能的形状便于重放。插入一个新成员时，经过插入位置的跨度也要更新。假设在 B 和 C 之间加一个 25 分的成员，头到 D 的跨度从 4 变成 5，即使高层指针仍指向 D。

## 三、为什么小榜单看不到跳表

Redis 7.2 的小有序集合可能采用 listpack。上面的六个成员通常就属于这种情况，命令结果相同，内部路径不同。对于跳表编码，字典负责按成员找分数，跳表按分数和成员维持顺序。

可在 [Redis 7.2 的 t_zset.c](https://github.com/redis/redis/blob/7.2/src/t_zset.c) 里从 `zsetRank` 跟到 `zslGetRank`，观察每次前进怎样把 span 加到排名上。

想实际看到编码差异，可以在独立测试库的另一个空键上用默认配置写入 200 个不同成员，再查 OBJECT ENCODING。编码阈值可以配置，以自己的实例结果为准。
