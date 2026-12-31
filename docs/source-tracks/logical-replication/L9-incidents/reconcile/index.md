---
date: 2026-12-29 14:04:00
author: growdu
description: "用一条可直接运行的 FULL JOIN 找出源端独有、目标独有和列值不一致三类差异。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# 同样三行订单，怎样查出错键和错值

用一条可直接运行的 FULL JOIN 找出源端独有、目标独有和列值不一致三类差异。

[交互推演](/labs/logical-replication/#compare) · PostgreSQL 18.7 · L9 第 5 讲

## 先确定要比较的集合

若发布只发送金额至少 100 的订单，源端期望集合应使用相同的谓词和列清单。对多发布按操作合并过滤条件。先等初始同步结束，在受控写入窗口停止变动，确认同订阅且不受过滤的标记行已经可见。

```sql
WITH expected(id,amount) AS (
 VALUES (1,100),(2,120),(3,NULL::int)
), actual(id,amount) AS (
 VALUES (1,100),(2,121),(4,NULL::int)
)
SELECT coalesce(e.id,a.id) AS id,
 CASE WHEN e.id IS NULL THEN 'extra'
      WHEN a.id IS NULL THEN 'missing'
      ELSE 'changed' END AS reason
FROM expected e FULL JOIN actual a USING(id)
WHERE e.id IS NULL OR a.id IS NULL
   OR e.amount IS DISTINCT FROM a.amount
ORDER BY 1;
```

返回 2 changed、3 missing、4 extra。两个结果集行数都是三。把第四个键改回 3，再把 121 改成 120，差异消失。IS DISTINCT FROM 能区分空值与非空值。

```mermaid
flowchart LR
 A[两侧冻结样本] --> B[按主键区间对齐]
 B --> C[比较缺失与多余]
 C --> D[逐列比较]
 D --> E[修复后复测]
```

## 扩到大表

从两个实例分别导出有版本标记的样本，在隔离核验库载入两张暂存表。使用相同的不重叠主键区间和一致的排序规则。先确认键唯一，避免多对多连接放大差异。

为每个区间保存上下界、时间、源端过滤条件和差异键。若不能获得静止窗口或等价的一致快照，把结果标成待复核，不能直接按第一次差异覆盖线上数据。

## 源码对照

- [src/backend/replication/pgoutput/pgoutput.c:pgoutput_row_filter](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/pgoutput/pgoutput.c#L1301)
- [src/backend/replication/logical/worker.c:apply_handle_commit_internal](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/worker.c#L2301)

[旧主突然退出，怎样证明新主能接管](../promotion/index.md)　·　[返回 L9](/learning/logical-replication/L9/)
