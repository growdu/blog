---
description: "在容器里用 code-server 搭一套 PostgreSQL 远程调试环境：拉镜像、编译带调试符号的源码、跑通 initdb 与 pg_ctl，并给出 gdb 断点位置与排坑清单。"
---
# code-server调试postgresql

调 PostgreSQL 源码，最花时间的往往不是写断点，而是把「能跑起来、能进 gdb」的环境搭顺。这篇记录一套在容器里用 code-server 搭远程调试环境的完整流程，以及每个步骤背后的源码依据。

## 环境与边界

本文针对 PostgreSQL 18.x（源码 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）。行号取自这份源码树。

- 运行环境：Linux 容器，code-server 提供 VS Code 界面，gdb 在容器内调试。
- 适用规模：读源码、打断点、单步跟流程；不涉及性能剖析和生产压测。
- 前置条件：容器内以非 root 用户运行 `postgres`——这不是建议，是源码里的硬检查（后面会讲）。
- 不适用：需要跨机器复现的集群、需要真实磁盘延迟的场景。

## 搭建环境

1. 搭建code-server

```shell
docker pull ghcr.io/growdu/oh-my-code/coder:v1.4
```

2. 启动code-server

```shell
git clone https://github.com/growdu/oh-my-code.git
cd oh-my-code
docker-compose up -d
```

3. 登录code-server

4. 下载postgresql源码

```shell
git clone git://git.postgresql.org/git/postgresql.git
```

> 这一行需要订正：**`git://` 协议现在克隆不了**。PostgreSQL 官方文档里仍写着这个 URL，但实际执行会报 `fatal: Could not read from remote repository`；改用 HTTPS 才能成功。
>
> ```shell
> git clone https://git.postgresql.org/git/postgresql.git
> ```
>
> 相关的开发者邮件列表讨论也确认了这一点（2025-10-23，pgsql-hackers 上 Gurjeet Singh 的报告：同一 URL 用 https 可以，git 协议不行）。

5. 安装c语言插件

从[这里](https://github.com/microsoft/vscode-cpptools/releases)下载插件安装。

## 编译postgresql

```shell
./configure --prefix=`pwd`/debug --enable-debug CFLAGS='-O0 -g'
make world -j 8
make install-world
```

编译完成后如下：

```shell
➜  postgresql git:(REL_12_STABLE) ✗ ls debug 
bin  include  lib  share
```

### 这几个参数各自改了什么

`--enable-debug` 对应 `configure.ac` 的 `PGAC_ARG_BOOL(enable, debug, ...)`。它的作用是**给编译加 `-g`**，让二进制带调试符号。默认值是 `no`，也就是说默认构建出来的 postgres 是**没有符号表**的——gdb 只能看到地址，看不到函数名和变量名。

`CFLAGS='-O0 -g'` 是手工补的一刀。`-O0` 关掉优化，避免变量被优化掉、内联掉，导致断点位置漂移。`-g` 和 `--enable-debug` 重复，但显式写出来更保险，因为 `-O0` 会让所有函数都不被内联，这对跟流程很关键。

`--enable-cassert` 是另一个开关，对应 `configure.ac`。它把 `Assert()` 变成真正生效的检查。**调试 PostgreSQL 时强烈建议一起打开**：内核里大量不变量是靠 `Assert()` 守着的，关掉它们等于关掉了自检。

```shell
./configure --prefix=`pwd`/debug --enable-debug --enable-cassert CFLAGS='-O0 -g'
```

### make world 还是 make world-bin

顶层 `GNUmakefile.in:world` 把 `world` 定义成对 `doc src config contrib` 四个目录递归构建——**包含文档**。文档那一步很慢，而且对调试毫无用处。

只要能跑起来的二进制，用 `world-bin` 更快：

```shell
make world-bin -j 8
make install-world
```

代价是少了 contrib 扩展（如 `pg_stat_statements`）。如果你的调试需要看扩展统计，那就老老实实 `make world`。

`make install-world` 会把 `bin/`、`include/`、`lib/`、`share/` 装到 `--prefix` 指定的目录，也就是上面命令里的 `debug/`。

## 运行postgresql

```shell
./initdb -A trust data
./pg_ctl -D data -l logfile start
```

因为 `install-world` 装到了 `debug/` 下面，实际路径是：

```shell
$ cd debug/bin
$ ./initdb -A trust data
$ ./pg_ctl -D data -l logfile start
```

`-A trust` 是跳过密码认证，本地调试用；生产环境千万别这么配。`-l logfile` 把 postmaster 的输出重定向到文件，这是调试时最重要的一个开关——没有它，错误信息会随着父进程退出一起消失。

`initdb` 的入口在 `src/bin/initdb/initdb.c:main`，`pg_ctl` 的 start 路径在 `src/bin/pg_ctl/pg_ctl.c:do_start`。这两条链路的细节在同阶段的其他文章里展开。

## 断点实战：三个值得打的位置

调试 PostgreSQL，断点位置的选择比断点语法重要得多。三个起点覆盖了绝大多数问题：

**一、postmaster 启动**：`PostmasterMain()` 在 `src/backend/postmaster/postmaster.c:PostmasterMain`。想看它 fork 出了哪些子进程、监听了哪些端口，从这里往下跟。

**二、普通后端进程**：每个连接对应一个后端，入口是 `BackendMain()`（`src/backend/tcop/backend_startup.c:BackendMain`）。SQL 解析、执行计划、脏页刷盘都在这条路径上。

**三、统一入口**：`main()` 在 `src/backend/main/main.c:main`。这是所有子程序的汇合点——`--boot`、`--single`、正常 postmaster 模式都从这里分派。搞不清一个进程属于哪种模式时，在这里打断点最省事。

### 让 gdb 跟住 fork 出来的子进程

postmaster 会 fork 出大量子进程，gdb 默认**不跟随** fork，子进程里断点不会命中。两种做法：

```shell
(gdb) set follow-fork-mode child
(gdb) set detach-on-fork off
```

`follow-fork-mode child` 让 gdb 自动跟到子进程；`detach-on-fork off` 保留父进程的调试会话，这样你能同时看到 postmaster 和它的孩子。

postmaster 真正 fork 的地方是 `fork_process()`。子进程里再通过 `child_process_kinds[child_type].main_fn()`（`src/backend/postmaster/launch_backend.c:postmaster_child_launch`）跳到各自的主函数。

想看清「这个 PID 到底是哪个进程」，在 `src/backend/postmaster/launch_backend.c:postmaster_child_launch` 打断点最直接——`child_type` 就是答案。

## 取舍

| 选择 | 优点 | 代价 | 建议 |
| --- | --- | --- | --- |
| 容器 + code-server | 环境可复现，销毁成本低 | 宿主机看不到文件，IO 性能打折 | 日常跟流程 |
| 宿主机直接装 | 性能接近真实，文件随手可看 | 依赖冲突难清理 | 要压测或长期跟 |
| `make world` | 含 contrib 和文档 | 构建慢一倍起 | 需要扩展时 |
| `make world-bin` | 只编核心，快 | 没有 contrib | 日常调试 |
| `--enable-cassert` | 内核自检生效 | 一点点性能损耗 | **建议开** |

code-server 相比「ssh + vim」的价值在于：C/C++ 插件能直接做跳转、找引用、显示类型，gdb 也更容易配。这些在读内核代码时的省时是实打实的。

## 坑与校验

**坑一：用 root 起 postgres。** 源码里 `check_root()`（`src/backend/main/main.c:check_root`）会直接 `exit(1)`，报 `"root" execution of the PostgreSQL server is not permitted`。

容器里默认是 root，所以必须先建普通用户再切过去。这是新手最常撞的一个坎，而且报错信息不会告诉你「换个用户就行」。

那个检查在 `src/backend/main/main.c:main` 被调用，早于任何 dispatch 分派——所以连 `postgres --boot` 也会被拦。

**坑二：改了代码但没重新 install。** `--prefix` 指向 `debug/`，`gdb` 里跑的是 `debug/bin/postgres`。改完源码只 `make` 不 `make install`，断点打在新代码上、进程跑的是旧二进制，会得出完全错误的结论。

**坑三：忘了 `-l`。** 没有日志文件，postmaster 启动失败时错误信息随进程一起消失，只能看到一句 `could not start server`。养成习惯：`-l logfile` 永远加上。

**坑四：端口冲突。** 默认 `listen_addresses = 'localhost'`（见 `src/backend/utils/misc/postgresql.conf.sample`），默认端口 5432。容器里跑多个实例时改 `postgresql.conf` 里的 `port`，或者直接用 Unix socket 连。

校验环境是否正常，一组命令就够：

```shell
$ ./pg_ctl -D data status
pg_ctl: server is running (PID: 1234)
$ ./pg_controldata data | head -20
$ psql -h /tmp -d postgres -c "select version();"
```

`version()` 的输出要和你编译的分支对上。如果显示的是系统安装的 PostgreSQL 而不是你的 debug 版本，说明连的不是这个实例——用 `-h /tmp` 指定 socket 目录可以排除掉这种误连。

确认二进制确实带符号：

```shell
$ file debug/bin/postgres
debug/bin/postgres: ELF 64-bit LSB pie executable, with debug_info, not stripped
```

看到 `with debug_info` 才说明 `--enable-debug` 生效了。

## 小结

这套环境的核心其实只有三件事：

- **源码**：从 `https://git.postgresql.org/git/postgresql.git` 克隆，记住 `git://` 已经不能用了。
- **编译**：`--enable-debug --enable-cassert CFLAGS='-O0 -g'`，日常用 `make world-bin` 提速。
- **运行**：非 root 用户，`initdb -A trust` 建库，`pg_ctl -l` 启动，日志永远留着。

调试时的三个断点起点：`src/backend/main/main.c:main`（统一入口）、`src/backend/postmaster/postmaster.c:PostmasterMain`（postmaster）、`src/backend/tcop/backend_startup.c:BackendMain`（后端）。
