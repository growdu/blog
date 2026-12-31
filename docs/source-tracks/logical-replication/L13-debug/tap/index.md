---
date: 2026-12-29 18:01:00
author: growdu
description: "把保存点、回滚、过滤和读取进度拆成七个可重复验证的断言。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# 如何证明插件没有多算一次

把保存点、回滚、过滤和读取进度拆成七个可重复验证的断言。

[交互推演](/labs/logical-replication/#probe) · PostgreSQL 18.7 · L13 第 2 讲

## 先构造一个会漏检的测试

只验证最终表为空，无法分辨整笔回滚和插入后删除。只检查摘要条数，也抓不到保存点内多算的一次插入。[测试文件](https://github.com/growdu/blog/blob/master/tools/logical-replication/plugin/count.t) 同时检查调用成功、输出内容和消费后的状态。

| 断言 | 输入 | 预期 | 能发现什么 |
| --- | --- | --- | --- |
| 1、2 | 整笔回滚，再读取 | 两次标准输出均空 | 错误输出取消的事务 |
| 3 | 插入，保存点内再插入并撤销，外层更新删除 | I=1 U=1 D=1 | 多算子事务 |
| 4、5 | 同一事务写两表，先过滤 peek 再完整 get | I 从 1 变为 2 | 过滤错误或意外消费 |
| 6、7 | 只写 bar，过滤 get 后再读 | 两次均空 | 多余空摘要或遗漏推进 |

## 为什么每次调用都要检查退出码

psql 查询失败也可能没有标准输出。测试以 `-XAtq` 排除个人启动文件和表格装饰，用 `ON_ERROR_STOP=1` 在出错时退出。Perl 的 close 检查子进程状态，在比较空字符串之前先拦住 SQL 错误。插入两张表的语句放进同一次 `psql -c`，拆成两次调用会把一笔事务变成两笔。

## 做一次反向验证

在仓库根目录复制一份插件到临时目录。故意让每条 INSERT 计两次，然后检查哪条断言最早失败。此命令的预期结果是非零退出。

```bash
d=$(mktemp -d)
cp tools/logical-replication/plugin/* "$d/"
perl -pi -e 's/inserts\+\+/inserts += 2/' "$d/lr_count.c"
bash "$d/test.sh"
```

第三项应最早失败，实际 I=2。第四、五项也应失败，而没有匹配行的用例应继续通过。回到仓库运行 `bash tools/logical-replication/plugin/test.sh` 恢复七项通过。测试范围是独立 PGXS 插件，未跑 PostgreSQL 全部回归套件。

## 源码对照

- [src/backend/replication/logical/logical.c:begin_cb_wrapper](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/logical.c#L956)
- [src/backend/replication/logical/logical.c:change_cb_wrapper](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/logical.c#L1215)
- [src/backend/replication/logical/logicalfuncs.c:pg_logical_slot_get_changes_guts](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/logicalfuncs.c#L291)

[输出了几个字节，在哪里测](../trace/index.md)　·　[返回 L13](/learning/logical-replication/L13/)
