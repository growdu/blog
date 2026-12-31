---
date: 2026-12-29 13:02:00
author: growdu
description: "同一张表的 INSERT 在流式片段里多出四个字节。决定布局的是协商结果和当前上下文。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# 协议 v1 到 v4 的分派规则

同一张表的 INSERT 在流式片段里多出四个字节。决定布局的是协商结果和当前上下文。

[交互推演](/labs/logical-replication/#wire) · PostgreSQL 18.7 · L8 第 3 讲

## 协商最低版本

| 能力 | 最低版本 | 客户端必须维护的状态 |
| --- | --- | --- |
| 普通事务 | 1 | 当前事务和关系缓存 |
| streaming=on | 2 | 按顶层 XID 的片段集合 |
| two_phase=true | 3 | 预备事务和最终决议 |
| streaming=parallel | 4 | 并行回滚需要的额外位置及时间 |

版本只决定可以启用什么，不能断定每个事务都走流式路径。输出插件的协议选项与 CREATE SUBSCRIPTION 的默认参数也要分别看。

```mermaid
stateDiagram-v2
  等待 --> 段内: S
  段内 --> 等待: E
  等待 --> 提交: c
  等待 --> 回滚处理: A
  等待 --> 已准备: p
  已准备 --> 提交: K
  已准备 --> 回滚处理: r
```

## 手工构造一个片段

在分析器逐条粘贴下列载荷。第二条勾选流式段内，其他两条取消。首段标志为 1，顶层 XID 为 42。第二条 I 后先读 XID，再读关系号。

```text
530000002a01
490000002a000040004e0001740000000131
45
```

E 只结束片段。下次 S 可能属于另一个事务。A 里若子事务号与顶层不同，只撤回子事务相应的变化。选择 parallel 时 A 还带位置和时间，分析器需要显式勾选。

普通两阶段路径由 b 开始，P 使事务进入预备态，K 或 r 决定最终可见性。流式路径可以用 p 进入预备态。来源 O 和逻辑消息 M 也不一定对应表的行变化。

## 验证范围

实验台拆解的是字段布局，不能校验整条连接的协商历史。内置样本来自 v1，其余布局按 [PG18 消息格式](https://www.postgresql.org/docs/18/protocol-logicalrep-message-formats.html)实现，手造片段没有真实关系缓存，不能拿来直接回放。

## 源码对照

- [src/backend/replication/logical/proto.c:logicalrep_write_stream_start](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/proto.c#L1061)
- [src/backend/replication/logical/proto.c:logicalrep_write_stream_abort](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/proto.c#L1158)

[从 B 到 C 读懂一次完整提交](../tuple/index.md)　·　[返回 L8](/learning/logical-replication/L8/)　·　[TOAST 分片怎样变回一列](../chunks/index.md)
