---
date: 2026-12-29 13:00:00
author: growdu
description: "同一个字母可以出现在三层协议里。先认清消息边界，再把数据交给解码器。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# 复制连接怎样进入 CopyBoth

同一个字母可以出现在三层协议里。先认清消息边界，再把数据交给解码器。

[交互推演](/labs/logical-replication/#wire) · PostgreSQL 18.7 · L8 第 1 讲

## 从连接到第一行

连接使用 replication=database，指定数据库。IDENTIFY_SYSTEM 可核对集群身份、时间线和位置。以下为复制连接命令示例，要求已经有使用 pgoutput 的逻辑槽和发布。

```text
START_REPLICATION SLOT lab LOGICAL 0/0
  (proto_version '1', publication_names 'lab')
```

服务端进入 CopyBoth 后，双方都可发送 CopyData。TCP 的一次 read 可能只拿到半条消息，也可能拿到多条。先读外层消息类型和长度，长度包括自身的四字节，不包括类型。

```mermaid
sequenceDiagram
  participant C as 客户端
  participant P as Walsender
  C->>P: START_REPLICATION
  P-->>C: CopyBothResponse
  P-->>C: CopyData 内的 w 和 pgoutput
  P-->>C: k 请求响应
  C->>P: r 返回进度
```

## 如何剥掉外层

w 后面依次有三个八字节字段，分别表示起点、WAL 末端与发送时间。它们之后才是插件载荷。k 携带末端、时间和一个请求标志。收到需要响应的保活消息时应及时返回实际进度，避免把保活误解成业务提交。

r 包含写入、刷盘、应用位置、时间和请求标志。对外部消费者，先持久化业务结果和恢复位置再提升确认点。连接重建时检查系统身份和槽状态，别把另一条历史上的相同数字当作恢复依据。

## 自测

协议分析器接受去掉外层后的单条载荷。把一个 w 头直接送进去会怎样？第一字节无法映射到 pgoutput 类型。SQL 解码函数返回的 data 已是插件载荷，不要再跳过 25 字节。

## 源码对照

- [src/backend/replication/walsender.c:StartLogicalReplication](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/walsender.c#L1476)
- [src/backend/replication/logical/worker.c:LogicalRepApplyLoop](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/worker.c#L3737)

[返回 L8](/learning/logical-replication/L8/)　·　[从 B 到 C 读懂一次完整提交](../tuple/index.md)
