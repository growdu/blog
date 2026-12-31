---
date: 2026-12-29 17:02:00
author: growdu
description: "逐行消费真实十六进制报文，验证关系缓存、截断拒绝与提交位置。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# 只收到 INSERT，能交给下游吗

逐行消费真实十六进制报文，验证关系缓存、截断拒绝与提交位置。

[交互推演](/labs/logical-replication/#consumer) · PostgreSQL 18.7 · L12 第 3 讲

## 给提交划一条线

一条 INSERT 足以让人看到新订单，却不能证明整笔订单消息已经抵达。[离线消费者](https://github.com/growdu/blog/blob/master/tools/logical-replication/consume.cjs) 把关系映射放在事务外，把变化列表放在事务内。前者供下一笔复用，后者只能在本笔通过检查后发出。

```mermaid
stateDiagram-v2
  [*] --> Idle
  Idle --> Pending: B
  Pending --> Pending: R 刷新关系
  Pending --> Pending: I U D T 暂存
  Pending --> Idle: C 位置匹配后输出
  Pending --> Error: 输入结束或缺表
```

## 跑正例和反例

在仓库根目录使用 Node 18+ 和 PG18.7。采集脚本自建临时库。标准输出只保存十六进制，一行一条消息。

```bash
sample=$(mktemp)
bash tools/logical-replication/capture.sh > "$sample"
node tools/logical-replication/consume.cjs < "$sample"
head -n 3 "$sample" | node tools/logical-replication/consume.cjs
```

完整输入应得到三行 JSON，变化顺序分别为 IUDT、I、U。第三笔没有重新发送 R，清空关系缓存就会失败。截断在 B、R、I 后的输入应以非零状态退出，提示缺少 COMMIT，第一笔没有输出。若截断发生在第二笔，已经打印的第一笔仍然有效。

## C 里为什么有两个位置

对照 proto.c。B 的 final_lsn 和 C 的 commit_lsn 对应同一提交记录，消费者比较这两项。C 另带 end_lsn，表示事务结束位置。把后者拿去与 B 比较会误拒绝正常输入。

这里仅接受 UTF-8 的 v1 消息子集，每条最多 64 KiB，输出表名和操作摘要，不重建行，也不发送 ACK。采集端 get 已读取槽，管道失败不能要求它自动重发。在线消费者还需要持久化变化与检查点、重复投递处理、大事务限额和连接重建逻辑。

## 源码对照

- [src/backend/replication/logical/proto.c:logicalrep_write_begin](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/proto.c#L54)
- [src/backend/replication/logical/proto.c:logicalrep_write_rel](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/proto.c#L673)
- [src/backend/replication/logical/proto.c:logicalrep_write_commit](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/proto.c#L78)

[过滤掉一张表后还能重新消费吗](../only-oid/index.md)　·　[返回 L12](/learning/logical-replication/L12/)
