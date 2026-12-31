---
date: 2026-12-29 18:00:00
author: growdu
description: "在 PG18.7 的 OutputPluginWrite 里观察一次输出，区分缓冲区、日志与下游确认。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# 输出了几个字节，在哪里测

在 PG18.7 的 OutputPluginWrite 里观察一次输出，区分缓冲区、日志与下游确认。

[交互推演](/labs/logical-replication/#probe) · PostgreSQL 18.7 · L13 第 1 讲

## 先用纸笔算出长度

`I=1 U=1 D=1` 包含九个可见 ASCII 字符和两个空格。预期是 11 字节。psql 显示的换行、复制协议外层头部、字符串结尾的零字节都不在这个数字里。

顺着上节插件的 commit_count 读。准备输出后插件向 ctx->out 追加内容，OutputPluginWrite 检查准备标记，再调用 ctx->write。把 DEBUG1 放在检查之后、调用之前，既能排除漏掉准备的错误路径，又能在缓冲区交给下一层前观察长度。

## 固定源码再打补丁

从博客仓库根目录运行以下 Bash 命令。需要本地 PostgreSQL Git 仓库、构建依赖和 Perl prove。这个零上下文补丁按固定行号定位，只用于下列提交。

```bash
set -euo pipefail
root=$PWD
d=$(mktemp -d /tmp/pgtrace.XXXXXXXX)
git -C ~/cwork/postgres archive fc1dbe144d265f61bab632b1ea8aec598f68780a |
  tar -xf - -C "$d"
(
  cd "$d"
  patch -p1 < "$root/tools/logical-replication/plugin/trace.patch"
  sed -n '802,808p' src/backend/replication/logical/logical.c
  ./configure --prefix="$d/pg" --without-zlib --without-icu --without-readline CFLAGS=-O0
  make -sj6
  make -s install
)
PATH="$d/pg/bin:$PATH" TRACE=1 bash tools/logical-replication/plugin/test.sh
```

## 三行日志为何不是三笔交易

本次实测三条 `lr_lab payload_bytes=11`。第一条来自保存点用例，后两条是同一笔混合事务分别经过 peek 与 get。I=1 和 I=2 长度相同。若将插入次数改为 10，预期长度增加一字节，同时要修改相应测试期望值。

无日志时按顺序检查测试是否使用新 pg_config、日志级别能否记录 DEBUG1、过滤是否让 commit 提前返回。即使日志出现，也只能证明执行到写出前。要判断下游持久化，仍需查看消费者的提交记录。实验结束后测试库已停止，构建和日志保留在临时目录。

## 源码对照

- [src/backend/replication/logical/logical.c:OutputPluginWrite](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/logical.c#L802)
- [src/backend/replication/logical/logical.c:OutputPluginWrite](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/logical.c#L805)

[返回 L13](/learning/logical-replication/L13/)　·　[如何证明插件没有多算一次](../tap/index.md)
