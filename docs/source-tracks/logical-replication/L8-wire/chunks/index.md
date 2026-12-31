---
date: 2026-12-29 13:03:00
author: growdu
description: "用 6000 字节外置文本跟踪 TOAST 表、事务缓存和最终行消息。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# TOAST 分片怎样变回一列

用 6000 字节外置文本跟踪 TOAST 表、事务缓存和最终行消息。

[交互推演](/labs/logical-replication/#toast) · PostgreSQL 18.7 · L8 第 4 讲

## 先排除压缩变量

在空测试库建立一张普通表。EXTERNAL 允许移出行外，并避开常见的重复文本被压缩成很小一块的情况。设置策略后再插入。

```sql
CREATE TABLE toast_demo(id int PRIMARY KEY, body text);
ALTER TABLE toast_demo ALTER body SET STORAGE EXTERNAL;
INSERT INTO toast_demo VALUES (1,repeat('x',6000));
SELECT octet_length(body), pg_column_size(body) FROM toast_demo;
SELECT reltoastrelid::regclass FROM pg_class WHERE oid='toast_demo'::regclass;
```

有目录读取权限时在 psql 用下面的单条生成查询查看该表的实际分片。表内只有一个外部值，所以能直接按序号汇总。

```sql
SELECT format('SELECT chunk_id, chunk_seq, length(chunk_data)
 FROM %s ORDER BY 1,2',reltoastrelid::regclass)
FROM pg_class WHERE oid='toast_demo'::regclass
\gexec
```

默认 8 KiB 数据页下，若每片最多 1996 字节，6000 会得到 1996、1996、1996、12。拖到 5900 再比较。不同页大小、压缩方式和行内布局会改变实际结果。

```mermaid
flowchart LR
  A[TOAST 表写入] --> B[按事务和 valueid 暂存]
  B --> C[根据 chunk_seq 重组]
  C --> D[替换主行中的外部引用]
  D --> E[插件写出一列]
```

## 如何处理缺片

ReorderBufferToastAppendChunk 归集片段，ReorderBufferToastReplace 处理主行引用。缺少中间片时不能凭长度补零。实验中的缺片选项只模拟拒绝输出，实际错误位置取决于哪个检查先发现异常。

回到协议分析器选择外置大字段。6000 字节文本连同键和元组头共 6019 字节。分片计数和网络消息数量没有一一对应关系。

## 源码对照

- [src/backend/replication/logical/reorderbuffer.c:ReorderBufferToastAppendChunk](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/reorderbuffer.c#L5103)
- [src/backend/replication/logical/reorderbuffer.c:ReorderBufferToastReplace](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/reorderbuffer.c#L5186)

[协议 v1 到 v4 的分派规则](../versions/index.md)　·　[返回 L8](/learning/logical-replication/L8/)　·　[未修改的大字段为什么只有一个 u](../unchanged/index.md)
