---
description: "initdb 如何在空目录里造出一个可用的 PostgreSQL 集群：目录骨架、模板库、引导模式，以及 postgres --boot 的完整调用链与 gdb 复现。"
---
# initdb

`initdb` 是 PostgreSQL 的建库工具。它在一个空目录里生成完整的集群骨架：数据目录结构、`postgresql.conf` 与 `pg_hba.conf` 等配置文件、两个模板库，以及一套能立刻启动的 WAL 与控制文件。

这篇文章只做一件事：把 `initdb` 拆开看，说明它**不是**把文件一个个写出来，而是**拉起一个真正的后端进程**把集群建出来的。

## 环境与边界

本文针对 PostgreSQL 18.x（源码 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）。所有行号都取自这份源码树，换版本必须重新核。

- 适用规模：单机、单实例、常规建库流程。容器镜像打包、国产库改造、存算分离都不在这条链路上。
- 前置条件：`initdb` 必须以非 root 用户运行，目标目录要么不存在要么为空。
- 不适用：已经初始化过的目录上再跑一次（会被拒绝），以及 `--data-checksums` 之外的存储参数调优。

## initdb 在启动链路里的位置

| 阶段 | 谁在跑 | 产物 |
| --- | --- | --- |
| 建目录 | `initdb` 自己 | `base/`、`global/`、`pg_wal/` 等子目录 |
| 写配置 | `initdb` 自己 | `postgresql.conf`、`pg_hba.conf`、`pg_ident.conf` |
| 建模板库 | `postgres --boot` | `template0`、`template1` |
| 补尾巴 | `postgres --single` | `postgres` 库、权限、系统视图 |

后面两行才是重点：**initdb 构造出的目录本身不是一个可用的数据库**，它还缺系统目录里的元数据行。那些元数据必须由后端自己写进去。

## initdb 自己做了什么

`main()` 在 `src/bin/initdb/initdb.c:main`，参数解析完就进 `initialize_data_directory()`，定义在 `src/bin/initdb/initdb.c:initialize_data_directory`。

这个函数按顺序做四件事：

1. `create_data_directory()`（`src/bin/initdb/initdb.c:create_data_directory`）建 PGDATA 根目录并设好权限位。
2. 逐个 `mkdir()` 建子目录，然后 `write_version_file()`（`src/bin/initdb/initdb.c:write_version_file`）写 `PG_VERSION`。
3. `setup_config()`（`src/bin/initdb/initdb.c:setup_config`）生成各配置文件，其中 `postgresql.conf` 来自 `postgresql.conf.sample`。
4. 调 `bootstrap_template1()`（调用点在 `src/bin/initdb/initdb.c:initialize_data_directory`）——从这里开始就不是 initdb 自己在写了。

## 关键机制：initdb 跑了一个后端

`bootstrap_template1()` 定义在 `src/bin/initdb/initdb.c:bootstrap_template1`。它读 `postgres.bki`（initdb 阶段预生成的一份纯文本建库指令），然后拼出一条命令行：

```c
// src/bin/initdb/initdb.c:1612-1612
	printfPQExpBuffer(&cmd, "\"%s\" --boot %s %s", backend_exec, boot_options, extra_options);
```

`boot_options` 是常量 `" -F -c log_checkpoints=false"`（`src/bin/initdb/initdb.c:boot_options`）。`backend_exec` 是 initdb 自己编译出来的 `postgres` 可执行文件路径。

接下来 `PG_CMD_OPEN(cmd.data)`（`src/bin/initdb/initdb.c:bootstrap_template1`）把这行命令变成一个管道。这个宏定义在 `src/bin/initdb/initdb.c:PG_CMD_OPEN`：

```c
// src/bin/initdb/initdb.c:321-326
#define PG_CMD_OPEN(cmd) \
do { \
	cmdfd = popen_check(cmd, "w"); \
	if (cmdfd == NULL) \
		exit(1); /* message already printed by popen_check */ \
} while (0)
```

`popen_check()` 在 `src/bin/initdb/initdb.c:popen_check`，本质上就是 `popen()` 加错误检查。于是 **initdb 变成了 `postgres --boot` 的标准输入管道**：initdb 往管道里写 BKI 脚本，postgres 读一条、执行一条。

### postgres 那一端

`postgres` 的入口是 `src/backend/main/main.c:main`。它先看 `argv[1]` 是不是 `--` 开头的 dispatch 选项：

```c
// src/backend/main/main.c:210-210
			BootstrapModeMain(argc, argv, false);
```

不带 `--boot` 时走的是 `PostmasterMain(argc, argv)`（`src/backend/main/main.c:main`），也就是正常启动一个监听端口的服务端。initdb 用的是前者，所以**整个建库过程没有任何网络端口被打开**。

`BootstrapModeMain()` 在 `src/backend/bootstrap/bootstrap.c:BootstrapModeMain`，它做后端式的初始化，然后：

```c
// src/backend/bootstrap/bootstrap.c:364
	BootStrapXLOG(bootstrap_data_checksum_version);
```

`BootStrapXLOG()` 定义在 `src/backend/access/transam/xlog.c:BootStrapXLOG`，负责把 WAL 段、控制文件、初始 checkpoint 一次性造出来。声明在 `src/include/access/xlog.h:BootStrapXLOG`。

至此调用链完整了：

```text
initdb main()
  → initialize_data_directory()
    → bootstrap_template1()
      → PG_CMD_OPEN() → popen("postgres --boot -F -c log_checkpoints=false")
        → postgres main() → parse_dispatch_option() → BootstrapModeMain()
          → BootStrapXLOG() → 写 global/pg_control + pg_wal/00000001000000000000000001
```

BKI 脚本写完后 initdb 再用 `backend_options`（`src/bin/initdb/initdb.c:backend_options`，含 `--single`）跑一遍，补上 `postgres` 库和权限。

## 用 gdb 跟一遍

下面是实际跟出来的会话。**注意其中的行号不是 PG 18 的行号**，这段 transcript 来自更早的分支，读的时候按函数名对齐：

```shell
Breakpoint 2, bootstrap_template1 () at initdb.c:1309
1309    {
(gdb) bt
#0  bootstrap_template1 () at initdb.c:1309
#1  0x0000555555560e1f in initialize_data_directory () at initdb.c:2732
#2  0x0000555555561abd in main (argc=3, argv=0x7fffffffe318) at initdb.c:3101
(gdb) b 1378
Breakpoint 3 at 0x55555555e5a8: file initdb.c, line 1378.
(gdb) c
Continuing.
running bootstrap script ...
Breakpoint 3, bootstrap_template1 () at initdb.c:1378
1378            PG_CMD_OPEN;
(gdb) p cmd
$1 = "\"/usr/local/postgresql/bin/postgres\" --boot -X 16777216  -F -c log_checkpoints=false  \000000200214345367377177000000P374310367377177000000240321377377377177000000000000000000377177000000000000000000000000000000235v341367377177000000225v341367377177000000`\325377377377177000000247000000000000000000000D322377377377177000000026307XUUU000000200243XUUU000000=\334313000b000000000P322377377377177000000"...

(gdb)

```

可以看到，initdb最终会调用postgres来初始化数据库。

这条结论在 PG 18 依然成立，而且更精确：**initdb 调用的是 `postgres --boot`，即 bootstrap 模式的后端，而不是完整的服务端**。`--boot` 这个词直接写在 initdb 拼出来的命令行里（`src/bin/initdb/initdb.c:bootstrap_template1`），是可以在 gdb 里直接看到的事实。

想在 PG 18 上复核，把断点打在 `PG_CMD_OPEN` 宏展开处：

```shell
gdb --args ./initdb -A trust data
(gdb) b initdb.c:1620
(gdb) run
(gdb) p cmd
$1 = {data = "\".../postgres\" --boot -F -c log_checkpoints=false"}
```

## 取舍：为什么不让 initdb 直接写文件

假设不用 `postgres --boot`，让 initdb 自己往 `pg_class`、`pg_attribute` 里插行，可行但代价很大：

- 代价一：initdb 要复制一套后端的类型系统、索引维护、WAL 写入逻辑，等于把后端实现两遍。
- 代价二：系统目录的 OID 分配、索引构建、约束校验都得自己写对，错了会得到一个「能启动但元数据不一致」的集群。
- 相比之下，复用后端只有一个前提：`postgres --boot` 必须能在没有数据目录的情况下独立跑起来。

这就是取舍：把「写元数据」这件事交给唯一有资格做它的组件（后端），initdb 只负责编排。代价是建库多了一个子进程和一次管道传输，收益是元数据正确性由同一份代码保证。

另一个可选方案是 `initdb --sync-only`（只同步数据目录，不建库）或者直接 `pg_basebackup` 克隆现有集群。代价是克隆出来的集群带着源集群的 OID 分配历史，不如 `initdb` 干净。

## 坑与校验

**坑一：以为 initdb 建完就能连。** 建完只存在 `template0`、`template1`、`postgres` 三个库，业务库要自己 `CREATE DATABASE`。

**坑二：行号照抄。** 本文所有锚点都是 PG 18 的行号，从旧分支抄来的 gdb 输出里的行号对不上是正常的。

校验建库结果，用这几条：

```shell
$ cat data/PG_VERSION
18
$ ls data/base
1 4 5 16384
$ ls data/pg_wal
00000001000000000000000001
$ data/bin/pg_controldata data | head -20
```

`pg_controldata` 是验证「WAL 段和 pg_control 确实被 BootStrapXLOG() 造出来了」的最直接手段。如果 `latest checkpoint location` 是 `0/0` 附近，说明 bootstrap 没走完。

再确认模板库里的系统对象数量正常：

```sql
test=# select count(*) from pg_class where relnamespace = 'pg_catalog'::regnamespace;
```

## 小结

`initdb` 的真正工作只有一句话：**它把 `postgres --boot` 当成自己的子进程，用 BKI 脚本喂出一个完整的集群**。

- `src/bin/initdb/initdb.c:main` 是入口，`src/bin/initdb/initdb.c:initialize_data_directory` 是骨架搭建。
- `src/bin/initdb/initdb.c:bootstrap_template1` 是那条 `--boot` 命令行，`src/bin/initdb/initdb.c:PG_CMD_OPEN` 是把它变成管道的宏。
- `src/backend/main/main.c:main` 是 dispatch 点，`src/backend/bootstrap/bootstrap.c:BootstrapModeMain` 是 WAL 落地的位置。

理解了这条链，后面看 `pg_ctl` 怎么拉起正常服务端、postmaster 怎么 fork 出一堆子进程，就顺下来了。
