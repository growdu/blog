---
date: 2026-12-29 18:54:00
author: growdu
categories:
  - 数据结构与算法
tags:
  - 数据结构与算法
  - 树与跳表
description: "用订单号查找对比二叉搜索树的高度、B 树的扇出和叶页右链。"
---

# 从二叉树到 PostgreSQL 的一次范围扫描

订单号每天递增。把它们依次插进一棵普通搜索树，数据明明有序，查最后一单却越来越慢。先在[二叉搜索树](/labs/algorithms/#bst)里找 50，把输入从平衡切成升序。

## 一、为什么五个节点要比五次

二叉树的每个节点最多有两个孩子。对搜索树再加一条约束，在键互异时，左子树所有键都比根小，右子树所有键都比根大。因此先左、再根、最后右的中序遍历会输出升序序列。堆也可以画成二叉树，却没有这条左右顺序约束。

同样五个订单号，根为 30 时访问 30、40、50。按 10、20、30、40、50 的顺序插入，每次都走右边，结果像一条单链表。查找时间取决于高度。要让内存树保持矮，可以看下一篇红黑树。数据库还要考虑每次向下走会不会多访问一个页面。

## 二、把很多路口装进一页

打开[B 树实验](/labs/algorithms/#btree)。根页用两个边界把键分成三段，选一个子页就排除了另外两段。一个节点能指向多少个孩子叫扇出。假设每个内部页都有 100 个孩子，从根向下走两层就能覆盖一万个叶页。真实扇出受页面大小、键宽和填充程度影响。

```sql
CREATE TEMP TABLE orders AS
SELECT i AS order_id, repeat('x', 80) AS note
FROM generate_series(1, 100000) AS g(i);
CREATE INDEX orders_order_id ON orders USING btree (order_id);
ANALYZE orders;
EXPLAIN (ANALYZE, BUFFERS)
SELECT * FROM orders
WHERE order_id BETWEEN 18 AND 42 ORDER BY order_id;
```

图里故意只放稀疏的九个键。先去左叶页找到 18，再沿右链扫到中间页和右页，读到 50 就停。七个候选键共访问一个根页、三个叶页。点查 36 只需要两页。换成 31 到 34，定位成功却没有匹配项，查找仍有成本。

SQL 用连续编号，预期返回 25 行。看实际计划的扫描节点、索引条件与缓冲区统计。缓存命中、访问表页和重复访问都会影响计数，不能从 BUFFERS 直接读出树高。优化器也可以因选择率改变计划。

## 三、并发分裂时为什么还找得到

[PostgreSQL 18 的 nbtree 设计说明](https://github.com/postgres/postgres/blob/REL_18_STABLE/src/backend/access/nbtree/README)解释了页面的高键与右链。

假如拿到父页指针后子页刚好分裂，目标可能已经搬到右边。查找发现超出当前页范围时可以沿右链追过去。实验只展示静态范围扫描，省略了并发、重复键的 TID 排序和可见性检查。
