---
date: 2026-12-29 13:01:00
author: growdu
description: "在 PostgreSQL 18.7 上捕获插入、更新、删除和清空表的同一笔事务，逐字节核算中文字段。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# 从 B 到 C 读懂一次完整提交

在 PostgreSQL 18.7 上捕获插入、更新、删除和清空表的同一笔事务，逐字节核算中文字段。

[交互推演](/labs/logical-replication/#wire) · PostgreSQL 18.7 · L8 第 2 讲

## 在临时实例采集

在博客仓库根目录用 PG18 的非 root 安装运行 `bash tools/logical-replication/capture.sh`。脚本在私有目录初始化实例，使用临时槽。第一组输出顺序是 B、R、I、U、D、R、T、C。重发 R 是合法的，消费者应刷新缓存。不要硬编码 OID。

```text
49 00004000 4e 0002 74 00000001 31 74 00000003 e6b5b7
```

| 偏移 | 含义 | 样本 |
| --- | --- | --- |
| 0 | 类型 | I |
| 1–4 | 远端关系号 | 16384 |
| 5–7 | 新元组和列数 | N、2 |
| 8–13 | 文本标志、长度、值 | 1 |
| 14–21 | 文本标志、长度、UTF8 字节 | 海 |

把末尾长度 03 改为 04。余下只有三个字节，解析器在偏移 19 拒绝读取。改成 02 时，UTF8 字符被截断。按字符数计算长度，两种错误都可能出现。

## 关系消息的职责

先用 R 建立 OID 到模式、表名、复制身份和有序列定义的对应关系。Y 为类型提供名称信息，本地 OID 可能不同。更新时先看有没有 K 或 O，再读 N。删除只用旧身份。T 先列出关系数量和选项，不能按普通元组读取。

B 的 final_lsn 和 C 的 commit_lsn 帮助定位提交记录，C 还包含 end_lsn。消费者只有在提交边界才应让整笔变化对外可见。本例先插入后清空，最后表为空并不能证明中间没有发送变化。

```mermaid
flowchart LR
 B --> R --> I --> U --> D --> R2[刷新 R] --> T --> C
```

## 源码对照

- [src/backend/replication/logical/proto.c:logicalrep_write_insert](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/proto.c#L403)
- [src/backend/replication/logical/proto.c:logicalrep_write_tuple](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/proto.c#L767)

[复制连接怎样进入 CopyBoth](../session/index.md)　·　[返回 L8](/learning/logical-replication/L8/)　·　[协议 v1 到 v4 的分派规则](../versions/index.md)
