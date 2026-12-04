---
title: "扩展与可观测"
description: "不改内核怎么加功能：Lua 与 FUNCTION 两套脚本机制的差别、Module API 怎么把函数指针按名字交给模块、自定义数据类型与内存计量；以及线上出问题时先看哪个 INFO 字段、再敲哪条诊断命令。"
cascade:
  categories:
    - 扩展与可观测
tags:
  - 扩展与可观测
---

# 扩展与可观测

不改内核怎么加功能：Lua 与 FUNCTION 两套脚本机制的差别、Module API 怎么把函数指针
按名字交给模块、自定义数据类型与内存计量；以及线上出问题时先看哪个 INFO 字段、
再敲哪条诊断命令。

这是整条线的**收尾**，也是**真正用得上**的两件事：给现有 Redis 加个新功能，
以及线上出事时知道先看哪儿。

> **本阶段的版本坐标**：所有行号锚定 `/work/ai/cwork/redis`，分支 `unstable`，
> `git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55f`。

## 本阶段的主线章节

| # | 章节 | 回答什么问题 |
| --- | --- | --- |
| 15 | [脚本与模块：Lua、FUNCTION 与 Module API](./learning-path/15-脚本与模块LuaFUNCTION与ModuleAPI.md) | 三种扩展方式各适合什么？沙箱怎么限？模块的数据怎么存？ |
| 16 | [可观测与性能定位](./learning-path/16-可观测与性能定位.md) | 线上卡了先看哪个数？怎么定位到具体是哪个 key？ |

## 本阶段会点名的几处「网文对不上」

- **Lua 脚本和 Redis Functions 是两套机制**，不是一回事：
  前者要 `SCRIPT LOAD` 再 `EVALSHA`，后者是**持久化的库**，会进 RDB 和 AOF；
- 模块可以**往 key 上挂自己的元数据** —— 这棵树给模块留了 7 个元数据类
  （`KEY_META_ID_MODULE_FIRST` 到 `KEY_META_ID_MODULE_LAST`），内核不需要知道那些元数据是什么；
- 模块的内存**要自己走 `RedisModule_Alloc`**，否则不计入 `used_memory`；
- `src/vector.c` 不是向量集，真正的向量集是**模块** `modules/vector-sets`。

## 下一阶段

读完这条线，你应该能指着 Redis unstable 分支的源码说清一条命令从字节到执行再到回包的
完整路径，也能判断一个线上问题该先看哪个 INFO 字段。

[← 回到 Redis 源码内核](../_index.md)
