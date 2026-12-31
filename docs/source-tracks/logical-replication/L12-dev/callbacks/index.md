---
date: 2026-12-29 17:00:00
author: growdu
description: "从 PGXS 编译到 commit_cb 输出，解释为什么空表也能产生非空摘要。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# 一行写了三次，输出插件数几次

从 PGXS 编译到 commit_cb 输出，解释为什么空表也能产生非空摘要。

[交互推演](/labs/logical-replication/#plugin) · PostgreSQL 18.7 · L12 第 1 讲

## 先预测一笔交易

库存表插入一行，改一次主键，再删除。查询结果为空。审计方却关心这笔事务做过几次写入。打开 [lr_count.c](https://github.com/growdu/blog/blob/master/tools/logical-replication/plugin/lr_count.c)，先找最后的 `_PG_output_plugin_init`，顺着函数指针往上读。

```mermaid
flowchart LR
  A[startup 分配状态] --> B[begin 清零]
  B --> C[change 累加]
  C --> C
  C --> D{commit 有变化吗}
  D -->|有| E[准备缓冲区并写一条]
  E --> B
  D -->|无| B
```

`Counts` 分配在解码上下文中。每次 begin 只清零三个计数，保留选表条件。若把清零放在 startup，连续读取两笔事务时第二笔可能包含第一笔的写入。若放在 change，每次只剩最后一行。

## 在隔离实例复现

在博客仓库根目录执行。使用非 root 用户，PATH 首位放 PG18.7 的 bin，需要匹配的服务端头文件、PGXS、make、C 编译器和 Perl prove。

```bash
pg_config --version
pg_config --pgxs
bash tools/logical-replication/plugin/test.sh
```

脚本在临时目录编译并启动仅监听 Unix socket 的集群，退出时停库。若报 library may not be used as an output plugin，先对照本版本 logical.c 的加载检查。脚本仅在临时实例显式指定 `output_plugin_libraries=lr_count`。动态库搜索路径决定能否找到文件，允许列表决定是否允许用它解码。

看第三条断言。保存点之后额外插入的第二行已撤销，外层保留的三次操作产生 `I=1 U=1 D=1`。把整笔事务回滚则没有摘要。

## 这个数字能回答什么

它统计普通非流式解码回调中的行变化。没有记录值、顺序、TRUNCATE 或两阶段预提交状态。两份相同摘要可以来自不同的键，不能用它核对副本内容。启用事务分段后还要按 XID 隔离状态并处理 abort，不能直接复用这一个计数器。

## 源码对照

- [src/backend/replication/logical/logical.c:startup_cb_wrapper](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/logical.c#L892)
- [src/backend/replication/logical/logical.c:begin_cb_wrapper](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/logical.c#L956)
- [src/backend/replication/logical/logical.c:change_cb_wrapper](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/logical.c#L1215)
- [src/backend/replication/logical/logical.c:commit_cb_wrapper](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/logical.c#L988)

[返回 L12](/learning/logical-replication/L12/)　·　[过滤掉一张表后还能重新消费吗](../only-oid/index.md)
