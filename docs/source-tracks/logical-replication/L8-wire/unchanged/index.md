---
date: 2026-12-29 13:04:00
author: growdu
description: "从一次主键修改区分空值、空字符串和沿用目标端旧值，并解释目标行漂移的风险。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# 未修改的大字段为什么只有一个 u

从一次主键修改区分空值、空字符串和沿用目标端旧值，并解释目标行漂移的风险。

[交互推演](/labs/logical-replication/#toast) · PostgreSQL 18.7 · L8 第 5 讲

## 改键不改正文

采集脚本先写入 6000 个 x，再把 id 从 2 改为 3。协议分析器的第三组事务只有 B、U 和 C。该连接前面已收到关系定义，可继续使用。

```text
55 00004000 4b 0002 74 00000001 32 6e
            4e 0002 74 00000001 33 75
```

第一段是 K，给出旧的键 2，非键列用占位表示。第二段是 N，键变为 3，正文标记 75 对应 u，后面没有长度。整个 U 只有 25 字节。

| 标记 | 后面有长度吗 | 更新目标列的动作 |
| --- | --- | --- |
| n | 无 | 设置 SQL NULL |
| u | 无 | 保留旧外部值对应的内容 |
| t | 有 | 解析文本，长度 0 也合法 |
| b | 有 | 使用协商的二进制表示 |

## 做一次反例

在两个隔离实例上先同步一行，然后只在订阅端改写正文。再在发布端仅更新主键。若收到的是 u，目标端需要沿用自己的旧值，偏差可能继续保留。

```sql
SELECT id, octet_length(body), left(body,8)
FROM toast_demo WHERE id IN (2,3);
```

这条查询只是快速定位。两个正文长度和前缀一样，仍不能证明整列相同。完整核对应逐键比较原始值，且要约定观察时点。

```mermaid
flowchart TD
  U[收到更新] --> K[按旧键查行]
  K --> V{字段标记}
  V -->|u| Old[取目标旧值]
  V -->|n| Null[写空值]
  V -->|t 或 b| New[解析新字段]
```

若接收端只保存增量而没有可查询的旧行，需要把 u 作为独立状态传给下游。直接映射成 JSON null 会把未修改误读成清空。

## 源码对照

- [src/backend/replication/logical/proto.c:logicalrep_write_tuple](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/proto.c#L767)
- [src/backend/replication/logical/worker.c:apply_handle_update](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/worker.c#L2584)

[TOAST 分片怎样变回一列](../chunks/index.md)　·　[返回 L8](/learning/logical-replication/L8/)
