---
description: "在两个 PG 实例上装 pglogical 并跑通 DDL 复制：编译、双实例参数、节点与复制集、订阅建链、进程观察，表同步与 replicate_ddl_command 两条同步路径，附排障判定与分步核对清单。"
---
# pglogical：DDL 复制搭建教程

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。在本机两个实例上装 pglogical，从编译、双实例配置到订阅建链完整走一遍，记下每一步的真实输出与进程列表 | 2026-03-11 |
| growdu | 2026-12-24 复查重写至深稿基准：修正第二实例 initdb 目录名（data1）与 front matter 描述；按 REL_18_7 给参数登记、预载时机、worker 配额、槽创建与 DDL 队列通道补内核锚点；补「加表到复制集」与「DDL 通道」之间缺的清场衔接；新增拓扑/时序/排障三张图与分步核对清单 | 2026-12-24 |

> 本文是「搭建与排障」分块的收尾篇，环境是**一台本机上的两个实例**（5432 / 5433），装的是第三方扩展 pglogical，不走内核的原生逻辑复制。配套源码：PostgreSQL 18.7（`REL_18_7`，本机 `/work/ai/cwork/postgres-rel18_7`，commit `f5c41f6681c`），内核侧的 `路径:行号` 锚点都在该树里可核；pglogical 扩展自身源码不在本地，涉及它内部的步骤按公开行为陈述，不强行落锚。同分块前两篇：
>
> - [逻辑复制：一次完整实操](./logical_use.md)——单实例两库，走原生通道；[逻辑复制：Docker 一键拉起集群](./postgresql-logical-replication-docker-setup/index.md)——容器版原生通道
>
> 本篇管的是前两篇都跑不了的那条路：让 DDL 也进复制流。机制为什么成立，在同合集的 [pglogical：回调接口与 DDL 通道](./pglogical详解/index.md)；本篇只管把环境搭起来，把每条命令背后的内核位置钉住。

## 先写下通过标准，再安装扩展

[内置复制的加列实验](/labs/logical-replication/#schema)可以用作对照。本文讨论第三方 pglogical 的显式 DDL 入口。

先核对要安装的扩展版本是否支持目标 PostgreSQL 版本，分别记录两端的 `SELECT version();` 和 `SELECT extversion FROM pg_extension WHERE extname = 'pglogical';`。内核源码的版本不能代替扩展的版本。

在独立测试库里准备四组互不影响的订单表，记录订阅端的列定义、行值和报错。下表给出验收方法，各版本的实测结果需要单独记录。

| 实验 | 怎么做 | 需要保存的证据 |
| --- | --- | --- |
| 对照 | 执行普通 ADD COLUMN，再走扩展的显式 DDL 接口 | 哪条路径真的让订阅端出现新列 |
| 次序 | 在扩展允许的事务边界内加列，并紧接着写入新列 | 先读到新结构再看到新值，检查期间是否因缺列重试 |
| 回滚 | 对允许事务回滚的 DDL 发起变更后回滚，再提交一笔独立标记行 | 标记行到达后，两端均无被撤销的列 |
| 恢复 | 在隔离环境中暂停消费，积累一次结构变更和后续写入，再恢复消费 | 记录重试位置、重复执行错误和最终数据。暂停只能验证积压恢复，崩溃一致性还需覆盖提交与确认之间的中断 |

读设计稿时，把四个问题落到具体对象。谁收集命令？怎样标识远端对象？哪一步把 DDL 和 DML 的顺序绑定到事务？重启后从哪个持久化位置继续？找不到证据的部分应标为待验证。

## 这篇要过哪几道坎

照原生逻辑复制的思路搭 pglogical，很快会撞上一串「跟原生不一样」。原生那边是两段配置加几条 SQL；pglogical 在这之上多出四道配合点，任何一道没对齐，症状都长得一样——数据不动、进程不在、日志里一句报错都没有：

1. 扩展要进 `shared_preload_libraries`，改完必须重启实例，否则 supervisor 进程根本不会出现；
2. supervisor、manager、apply 全是 background worker，挤 `max_worker_processes` 这一个池子，默认值 8 不一定够；
3. 表要主动加进复制集，`create table` 不会让表自己跟过去；
4. DDL 要走 `pglogical.replicate_ddl_command` 这条指定语句，裸 DDL 永远不过通道。

初稿把命令和输出都留了，但三个衔接处是断的。第二实例的 `initdb` 写成了 `-D data`，照抄会把第一个实例的目录盖掉；「将新建的表添加到对应的复制集」之后没贴订阅端的观察；「同步 DDL」一节里 `create table test_lo` 直接复跑，而这张表上一节刚建过，中间少了一句清场。本篇把初稿的命令与关键输出保留，逐段补上内核证据，把断掉的衔接补写成明说的步骤。

## 两个实例与六个进程

先把拓扑摆出来。两个实例平级，各自是完整的 postgres；复制关系是订阅端 apply worker 与发布端 walsender 之间的一条标准连接。pglogical 加进来的是三套自己的进程和一张队列表，原生加进来的是一个常驻 launcher：

```mermaid
flowchart TB
    subgraph P["provider 实例 5432（目录 data）"]
        PAPP["客户端会话: DML 与 replicate_ddl_command<br/>队列表是 DDL 的载体"]
        PWAL["WAL  wal_level=logical"]
        PWS["walsender<br/>装载 pglogical_output 插件"]
        PSLOT["复制槽<br/>插件 pglogical_output"]
        PSUP["pglogical supervisor<br/>静态 worker 随 postmaster 常驻"]
        PMGR["pglogical manager 5<br/>每库一个"]
        PAPP --> PWAL
        PWAL --> PWS
        PWS --- PSLOT
        PMGR --- PSUP
    end
    subgraph S["subscriber 实例 5433（目录 data1）"]
        SSUP["pglogical supervisor"]
        SMGR["pglogical manager 5"]
        SAW["pglogical apply 5:1763399739<br/>每订阅一个"]
        SSQL["订阅端执行<br/>行变更与队列消息"]
        SSUP --- SMGR
        SMGR --- SAW
        SAW --> SSQL
    end
    PWS -- "复制流 START_REPLICATION" --> SAW
```

三套 pglogical 进程的分工：supervisor 随 postmaster 常驻，按需拉起 manager 与 apply；manager 每个装了扩展的数据库一个；apply 每条订阅一个。

原生那侧的 `logical replication launcher` 也是 background worker，注册现场在 `src/backend/replication/logical/launcher.c:ApplyLauncherRegister`——内核在 postmaster 启动序列里替它把名字写死。两个实例的进程列表里各有一个，与 pglogical 无关。

supervisor 这种进程是静态 worker，注册走 `RegisterBackgroundWorker`，而内核注释写得很直白：这条路只有 postmaster 与「被 shared_preload_libraries 装载的模块的 _PG_init」能走，否则注册直接没有效果：

```c
/* src/backend/postmaster/bgworker.c:932-968（节选） */
/*
 * Register a new static background worker.
 *
 * This can only be called directly from postmaster or in the _PG_init
 * function of a module library that's loaded by shared_preload_libraries;
 * otherwise it will have no effect.
 */
	if (process_shared_preload_libraries_in_progress)
		return;
	ereport(LOG,
			(errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
			 errmsg("background worker \"%s\": must be registered in \"shared_preload_libraries\"",
					worker->bgw_name)));
```

这就是 pglogical 必须进 `shared_preload_libraries` 的直接原因：预载没配或者没重启，supervisor 就不会注册，进程列表里永远缺席。判定图的第一叉就是它。

## 第一步 编译两份产物

数据面不动框架，编译侧要出的东西却有两份：PG 本体和 pglogical 扩展。初稿按 PG 15 编译，后面 psql 输出里的 15.12 就是这么来的；本文的内核锚点全部按 `REL_18_7` 重核，编译命令两个大版本相同：

```shell
git clone https://git.postgresql.org/git/postgresql.git
cd postgresql
git checkout REL_15_STABLE # 以pg15为例
./configure --prefix=`pwd`/debug
make world -j16
make install-world
```

`make world` 比 `make` 多编文档与 contrib，初稿这么写就保留；`--prefix` 指到源码树内的 `debug/`，后面扩展编译找的 `pg_config` 都以它为准。接着编扩展：

```shell
git clone https://github.com/2ndQuadrant/pglogical.git
cd pglogical
export PG_CONFIG=/path/pg_config
make
make install
```

`PG_CONFIG` 指到上一步装出的 `debug/bin/pg_config`，扩展的 Makefile 靠它找头文件与库路径。pglogical 对新大版本的支持以它自己的 README 为准；初稿跑通的是 PG 15.12，本篇所有实测输出都来自那一轮。

## 第二步 两个实例各自配置

### 实例一（5432）

使用如下命令初始化数据库：

```shell
./initdb -D data -A trust
```

`-A trust` 是本机实验的写法：只在本机回环上跑、不带真实口令时才这么配，照搬到生产要换。初始化 data 后，修改 postgres.conf，添加如下内容：

```ini
# 逻辑解码的前提, POSTMASTER 级参数, 改完必须重启实例
wal_level = logical

# pglogical 自己的 supervisor / manager / apply 全从这池子走
max_worker_processes = 10
max_replication_slots = 10
max_wal_senders = 10

shared_preload_libraries = 'pglogical'
```

五个参数个个有内核户口。`wal_level` 默认不是 logical 而是 replica，登记处见 `src/backend/utils/misc/guc_tables.c:ConfigureNamesEnum`：

```c
/* src/backend/utils/misc/guc_tables.c:5268-5276（节选） */
	{"wal_level", PGC_POSTMASTER, WAL_SETTINGS,
	&wal_level,
	WAL_LEVEL_REPLICA, wal_level_options,
```

`PGC_POSTMASTER` 意味着改完必须重启实例；默认值那行的 `WAL_LEVEL_REPLICA` 就是「不配就起不来逻辑解码」的出处。

`max_wal_senders` 与 `max_replication_slots` 的登记在 `src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`，默认都是 10——管的是同时能跑的 walsender 数与同时能定义的槽数。

真正容易漏的是 `max_worker_processes`，默认只有 8（登记在 `guc_tables.c:ConfigureNamesInt`）。pglogical 的 supervisor、每个库的 manager、每条订阅的 apply，全从同一个 worker 数组抢位，数组长度就是这个参数。静态注册阶段超了会直接拒掉，报错与提示的原文如下：

```c
/* src/backend/postmaster/bgworker.c:994-1011（节选） */
	if (++numworkers > max_worker_processes)
		ereport(LOG,
				(errcode(ERRCODE_CONFIGURATION_LIMIT_EXCEEDED),
				 errmsg("too many background workers"),
				 errhint("Consider increasing the configuration parameter \"%s\".", "max_worker_processes")));
```

初稿配 10 而不是 8，就是给这套进程留位。还有个时机问题藏在 postmaster 的启动序列里：预载库的装载点在 apply launcher 注册之后，模块对 GUC 的改动在那之后才参与 MaxBackends 计算：

```c
/* src/backend/postmaster/postmaster.c:923-932（节选） */
	/*
	 * Register the apply launcher.  It's probably a good idea to call this
	 * before any modules had a chance to take the background worker slots.
	 */
	ApplyLauncherRegister();

	process_shared_preload_libraries();
```

MaxBackends 的算式在 `src/backend/utils/init/postinit.c:InitializeMaxBackends`，注释明说「必须在 shared_preload_libraries 改完 GUC 之后算」。

算式本体是 `MaxConnections + autovacuum_worker_slots + max_worker_processes + max_wal_senders + NUM_SPECIAL_WORKER_PROCS`，pglogical 的三套 worker 都记在 `max_worker_processes` 一项里。

所以 `shared_preload_libraries` 与进程配额改完必须重启，reload 没用。

`shared_preload_libraries` 本身的登记在 `src/backend/utils/misc/guc_tables.c:ConfigureNamesString`，`PGC_POSTMASTER` 且仅超级用户可改。

启动数据库并配置插件：

```shell
./pg_ctl -D data start -l logfile
```

### 实例二（5433）

在同一台机器上再初始化一个实例。初稿这一步写的是 `./initdb -D data`——那是笔误，下面 `pg_ctl` 用的是 `-D data1`，两个实例不能共用一个数据目录，重走时按这条来：

```shell
./initdb -D data1 -A trust
```

初始化 data1 后，修改 postgres.conf，添加如下内容（在实例一的基础上多一行端口）：

```ini
wal_level = logical

max_worker_processes = 10
max_replication_slots = 10
max_wal_senders = 10

shared_preload_libraries = 'pglogical'
port=5433
```

`port` 同样是 POSTMASTER 级参数，落到 `PostPortNumber` 这个全局变量（`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`）。

订阅端要不要 `wal_level = logical`？严格说它自己不发起解码：内核对解码的闸门是 `wal_level >= logical`（第四步引原文），对建槽的下限则是 `replica`，见 `src/backend/replication/slot.c:CheckSlotRequirements`。

`CheckSlotRequirements` 里两道检查，`max_replication_slots` 为 0 或 `wal_level` 低于 replica 都直接报错。两端同配是初稿口径，好处是这台实例随时能翻成级联发布端，不用回来补配置再重启一轮。

```shell
./pg_ctl -D data1 start -l logfile1
```

### 装扩展：一条 SQL 只管一个库

两个实例各自连上 postgres 库装扩展：

```shell
# 实例一
./psql -d postgres
psql (15.12)
Type "help" for help.

postgres=# create extension pglogical;
CREATE EXTENSION

# 实例二
./psql -d postgres -p 5433
postgres=# create extension pglogical;
CREATE EXTENSION
```

「预载」与「装扩展」是两件事。预载把库 dlopen 进 postmaster 与它之后 fork 的每个进程；`create extension` 只是把 pglogical 那套 SQL 对象（`pglogical` 模式、管理函数、队列表）注册进当前这一个数据库。

进程级的东西在实例重启后就位，库级的对象要等这条 SQL——第五步进程列表里 manager 出现的时间晚于 supervisor，就是这两步的时间差。

## 第三步 发布端：create_node 与复制集

连接数据库，注册发布节点：

```sql
./psql -d postgres
psql (15.12)
Type "help" for help.

postgres=# SELECT pglogical.create_node(
postgres(#     node_name := 'provider1',
postgres(#     dsn := 'host=127.0.0.1 port=5432 dbname=postgres'
postgres(# );
 create_node 
-------------
  2976894835
(1 row)
```

返回的 `2976894835` 是节点 id。创建复制集，将 public 模式中的所有表添加到 default 复制集中：

```sql
SELECT pglogical.replication_set_add_all_tables('default', ARRAY['public']);
```

初稿原文注释：复制集 default 的表都必需要有 primary key。这条是 pglogical 侧行为：订阅端回放 UPDATE 与 DELETE 要按行定位，没有主键（也没有可当作 replica identity 的索引）的表进不了名单。

此刻 public 下还没有用户表，所以这一步收进去的是一份空名单——名单的语义是「收表那一刻在库里的表」，之后新建的表不会自动进集合，第六步的观察就是从这来的。

## 第四步 订阅端：create_node 与 create_subscription

订阅端同样先注册节点：

```sql
./psql -d postgres -p 5433

postgres=# SELECT pglogical.create_node(
postgres(# node_name := 'subscriber1',
postgres(# dsn := 'host=127.0.0.1 port=5433 dbname=postgres'
postgres(# );
 create_node 
-------------
   330520249
(1 row)
```

节点创建完成后，创建订阅者：

```sql
postgres=# SELECT pglogical.create_subscription(
postgres(# subscription_name := 'subscription1',
postgres(# provider_dsn := 'host=127.0.0.1 port=5432 dbname=postgres'
postgres(# );
 create_subscription 
---------------------
          1763399739
(1 row)
```

返回值 `1763399739` 是订阅 id，记住它——第五步进程列表里 apply 进程名后半段就是这串数。

这条命令在发布端那一侧干的是建槽。内核入口是 walsender 的 `CREATE_REPLICATION_SLOT`（`src/backend/replication/walsender.c:CreateReplicationSlot`），逻辑槽分支先过「实例配没配好逻辑解码」这道检查，再以临时槽的方式建出来、对准一致性点、最后转正：

```c
/* src/backend/replication/walsender.c:1256-1366（节选） */
	CheckLogicalDecodingRequirements();

	ReplicationSlotCreate(cmd->slotname, true,
						  cmd->temporary ? RS_TEMPORARY : RS_EPHEMERAL,
						  two_phase, failover, false);

	ctx = CreateInitDecodingContext(cmd->plugin, NIL, need_full_snapshot,
									InvalidXLogRecPtr,
									WalSndPrepareWrite, WalSndWriteData,
									WalSndUpdateProgress);

	/* build initial snapshot, might take a while */
	DecodingContextFindStartpoint(ctx);

	if (!cmd->temporary)
		ReplicationSlotPersist();
```

`CreateInitDecodingContext` 的第一个参数 `cmd->plugin` 就是槽要挂的输出插件名，pglogical 的订阅用的是它自家的 `pglogical_output`。

插件能不能挂上框架，由 `LoadOutputPlugin`（`src/backend/replication/logical/logical.c:LoadOutputPlugin`）决定：找 `_PG_output_plugin_init` 符号，再逐个验 begin / change / commit 三个必填回调，缺一个就报错。

那张契约表的细节，pglogical详解 的「核心机制一」整节都在讲。上面节选里那句 `CheckLogicalDecodingRequirements` 是闸门本体，`wal_level` 不够直接拒：

```c
/* src/backend/replication/logical/logical.c:145-162（节选） */
void
CheckLogicalDecodingRequirements(void)
{
	if (wal_level < WAL_LEVEL_LOGICAL)
		ereport(ERROR,
				(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
				 errmsg("logical decoding requires \"wal_level\" >= \"logical\"")));
```

## 第五步 进程列表逐行读

订阅建好后看机器上的进程。初稿的输出保留如下，省略两个实例各四行 checkpointer / background writer / walwriter / autovacuum launcher 常规后台进程：

```shell
ps -ef | grep postgres
dys      1201049       1  0 3月08 ?       00:00:00 /work/cwork/postgresql/debug/bin/postgres -D /home/dys/data
dys      1201055 1201049  0 3月08 ?       00:00:00 postgres: pglogical supervisor 
dys      1201056 1201049  0 3月08 ?       00:00:00 postgres: logical replication launcher 
dys      1202949       1  0 00:08 ?        00:00:00 /work/cwork/postgresql/debug/bin/postgres -D /home/dys/data1
dys      1202955 1202949  0 00:08 ?        00:00:00 postgres: pglogical supervisor 
dys      1202956 1202949  0 00:08 ?        00:00:00 postgres: logical replication launcher 
dys      1220248 1201049  0 02:25 ?        00:00:00 postgres: pglogical manager 5 
dys      1222134 1202949  0 02:44 ?        00:00:00 postgres: pglogical manager 5 
dys      1222717 1202949  0 02:51 ?        00:00:00 postgres: pglogical apply 5:1763399739 
dys      1222722 1201049  0 02:51 ?        00:00:00 postgres: walsender dys 127.0.0.1(57692) START_REPLICATION
```

先看两个实例各一份的三个名字：

- `pglogical supervisor`——它就是第二步里那个必须预载才能注册的静态 worker，进程在，说明 `shared_preload_libraries` 配对了；
- `pglogical manager 5`——订阅建好后才出现。数字 5 是 postgres 库的 oid，initdb 把它写死为 5（`src/include/catalog/pg_database.h:DECLARE_OID_DEFINING_MACRO`）；manager 是「每个装了扩展的数据库一个」的那层；
- `logical replication launcher`——随 postmaster 启动就有，内核自家的进程。

只在订阅端一侧出现的：

- `pglogical apply 5:1763399739`——冒号前的 5 还是库 oid，冒号后的数字正是第四步 `create_subscription` 的返回值，订阅 id 直接写进了进程标题。

只在发布端一侧出现的：

- `walsender dys 127.0.0.1(57692) START_REPLICATION`——标题尾巴 `START_REPLICATION` 来自复制命令分发处的 `set_ps_display(cmdtag)`（`src/backend/replication/walsender.c:exec_replication_command`）。

`StartLogicalReplication`（`src/backend/replication/walsender.c:StartLogicalReplication`）是逻辑分支的入口：过闸门、抓槽、`CreateDecodingContext` 建解码上下文、进 `WalSndLoop(XLogSendLogical)` 主循环。

还有一眼「不该出现而没出现」：原生的 apply 进程叫 `logical replication apply worker`，tablesync 的叫 `logical replication tablesync worker`，名字由内核 launcher 动态注册时起（`launcher.c:logicalrep_worker_launch`）。

进程列表里没有这些名字——pglogical 的 apply 是它自己写的 worker，不走内核 launcher 的注册路径。进程名就是「通道换没换」的第一判据。

## 第六步 表不会自己跟过来

发布端建一张表：

```sql
./psql -d postgres
psql (15.12)
Type "help" for help.

postgres=# create table test_lo(id int primary key, name text, reg_time timestamp);
CREATE TABLE
```

可以看到已经在源库（pub）创建了表，可以看下目的库有没有同步该表：

```shell
./psql -d postgres -p 5433
psql (15.12)
Type "help" for help.

postgres=# \d
Did not find any relations.
```

可以看到目标库并没有自动同步该表。原因就是第三步说的名单语义：`add_all_tables` 执行那一刻 test_lo 还不存在，发布端解码在按集合过滤的那一步把它丢下了。

### 生成测试数据

在 pub 端执行，灌进去的 1000 行此刻同样不出门——表不在名单上，行变更过不了过滤：

```sql
postgres=# insert into test_lo select generate_series(1,1000),'postgres',now();
INSERT 0 1000
```

### 把表加进名单

把表手动加进 default 集合，`synchronize_data := true` 会顺带触发这张表的初始同步：

```sql
postgres=# select pglogical.replication_set_add_table( set_name := 'default', relation := 'test_lo',synchronize_data := true);
 replication_set_add_table 
---------------------------
 t
(1 row)

postgres=# select * from pglogical.replication_set_table ;
  set_id   | set_reloid | set_att_list | set_row_filter 
-----------+------------+--------------+----------------
 290045701 | test_lo    |              | 
(1 row)
```

这里补一段初稿没写明的衔接。初稿贴到 `show_subscription_table('subscription1','test_lo')` 这条查询为止，没有贴输出，也没有贴订阅端的 `\d`——按 `synchronize_data := true` 的语义，这一步之后订阅端应该通过表同步拿到 test_lo 的结构与数据。

往下走第七步之前要先把这张表清掉：在发布端执行 `drop table test_lo;`（订阅端若有同名表会跟着清，细节见 pglogical详解 的「DROP 的依赖检查」），否则那条 `create table test_lo` 在发布端就撞已存在。

初稿显然清过场才复跑通了 DDL 一节，只是没把这一步写出来；重走一遍时把它当成明说的步骤即可。

## 第七步 DDL 走指定语句才进流

逻辑复制不会自动同步 DDL，需要在创建表时使用 pglogical 指定的语句才会同步。在创建表时同步 DDL：

```sql
./psql -d postgres
psql (15.12)
Type "help" for help.

postgres=# SELECT pglogical.replicate_ddl_command(
postgres(# $$
postgres(# SET search_path = public;
postgres(# create table test_lo(id int primary key, name text, reg_time timestamp);
postgres(# $$
postgres(# );
 replicate_ddl_command 
-----------------------
 t
(1 row)

postgres=# \d
        List of relations
 Schema |  Name   | Type  | Owner 
--------+---------+-------+-------
 public | test_lo | table | dys
(1 row)

postgres=# \q
[dys@localhost bin]$ ./psql -d postgres -p 5433

postgres=# \d
        List of relations
 Schema |  Name   | Type  | Owner 
--------+---------+-------+-------
 public | test_lo | table | dys
可以看到源库和目标库都有了test_lo表。
```

这条通道为什么走得通，拆开看是一段很普通的行复制。时序如下：

```mermaid
sequenceDiagram
    participant C as 发布端会话
    participant Q as 队列表
    participant W as walsender
    participant R as 重组与回调
    participant A as pglogical apply

    C->>Q: 同一事务里 INSERT 一条 SQL 消息
    C->>C: 本地执行这条 DDL
    Q->>W: 队列表 INSERT 的普通行 WAL
    W->>R: DecodeInsert 当普通 INSERT 排队
    R->>R: 提交时按序重放
    R->>A: change 回调交输出插件
    A->>A: 特判队列表 取出 SQL 在订阅端执行
    A-->>W: 反馈 LSN 槽前推
```

内核侧能看到的三段，按 WAL 流动的顺序走。第一段，队列表的 INSERT 对解码器就是一条普通行变更，`DecodeInsert` 只关心三件事：是不是本库、origin 要不要过滤、然后排队：

```c
/* src/backend/replication/logical/decode.c:895-951（节选） */
static void
DecodeInsert(LogicalDecodingContext *ctx, XLogRecordBuffer *buf)
{
	/* only interested in our database */
	XLogRecGetBlockTag(r, 0, &target_locator, NULL, NULL);
	if (target_locator.dbOid != ctx->slot->data.database)
		return;
	/* output plugin doesn't look for this origin, no need to queue */
	if (FilterByOrigin(ctx, XLogRecGetOrigin(r)))
		return;
	change = ReorderBufferAllocChange(ctx->reorder);
	change->action = REORDER_BUFFER_CHANGE_INSERT;
	ReorderBufferQueueChange(ctx->reorder, XLogRecGetXid(r), buf->origptr,
							 change,
							 xlrec->flags & XLH_INSERT_ON_TOAST_RELATION);
}
```

中间那句 `FilterByOrigin` 顺带解释了防环：apply 会话写回的数据带着 origin 标记，解码时按 origin 过滤掉，不会再次出流。

第二段，提交推动重放——解码只把变更排队，真正按提交序交给插件的是提交记录触发的 `ReorderBufferCommit`：

```c
/* src/backend/replication/logical/reorderbuffer.c:2886-2903（节选） */
void
ReorderBufferCommit(ReorderBuffer *rb, TransactionId xid,
					XLogRecPtr commit_lsn, XLogRecPtr end_lsn,
					TimestampTz commit_time,
					RepOriginId origin_id, XLogRecPtr origin_lsn)
{
	txn = ReorderBufferTXNByXid(rb, xid, false, NULL, InvalidXLogRecPtr,
								false);

	/* unknown transaction, nothing to replay */
	if (txn == NULL)
		return;

	ReorderBufferReplay(txn, rb, xid, commit_lsn, end_lsn, commit_time,
						origin_id, origin_lsn);
}
```

重放循环里每条变更经 `ReorderBufferApplyChange`（`src/backend/replication/logical/reorderbuffer.c:ReorderBufferApplyChange`）分派到 `rb->apply_change`，这个函数指针在解码上下文建立时被指到 `change_cb_wrapper`。

wrapper 设置好输出状态后调插件填的回调表，`ctx->callbacks.change_cb(...)` 的调用点在 `src/backend/replication/logical/logical.c:change_cb_wrapper`。

第三段在插件内部：pglogical_output 认得队列表的 INSERT，按消息语义发给 apply，SQL 分支在订阅端执行。插件与 apply 都是 pglogical 自己的代码，不在本地核验树里，逐行拆解见 pglogical详解 的「核心机制五」。

对操作者有三个要点：

- DDL 与它依赖的 DML 要在同一个事务里调 `replicate_ddl_command`：函数自己不开事务，事务边界由调用者给，队列表那行没复制过去，DDL 就不会执行；
- 函数会清空 `search_path`，SQL 里的对象名要写全限定——上面那条命令里显式的 `SET search_path = public;` 就是为此；
- `$$` 里那段 SQL 是手写的，两端语义一致要自己保证，PG 给不出自动反解析。

重新生成测试数据：

```sql
[dys@localhost bin]$ ./psql -d postgres

postgres=# INSERT INTO public.test_lo VALUES (1001,'check',now());
INSERT 0 1
postgres=# \q
[dys@localhost bin]$ ./psql -d postgres -p 5433

postgres=# \d+
                                  List of relations
 Schema |  Name   | Type  | Owner | Persistence | Access method | Size  | Description 
--------+---------+-------+-------+-------------+---------------+-------+-------------
 public | test_lo | table | dys   | permanent   | heap          | 16 kB | 
(1 row)

postgres=# select * from test_lo;
  id  | name  |          reg_time          
------+-------+----------------------------
 1001 | check | 2026-03-09 03:28:47.696612
(1 row)
可以看到新插入的数据已经同步。
```

行变更与 DDL 都通了：订阅端这张表是 DDL 通道建出来的，行是普通 DML 通道灌进来的，两条路在一张表上会师。订阅关系本体的查询口径（`pglogical.subscription`、`pg_replication_slots`）在下一节。

## 两套环境怎么对账

到这里把三篇的环境摆在一起，差异就齐了：

| 项 | 原生通道（logical_use 与 Docker 篇） | pglogical（本篇） |
| --- | --- | --- |
| apply 进程名 | `logical replication apply worker`（内核 launcher 起） | `pglogical apply 5:<订阅id>`（扩展自己起） |
| 槽插件 | `pgoutput` | `pglogical_output` |
| 初始同步 | tablesync worker + 临时槽 + COPY 协议 | `synchronize_data := true` 触发表同步 |
| DDL | 不复制，订阅端手工建 | `replicate_ddl_command` 走队列表 |
| 常驻进程 | launcher + apply + tablesync | supervisor + manager + apply |

## 卡住了往哪儿查

环境卡住的症状几乎都收敛成一句「数据不动」。判定顺序是从进程往回查：

```mermaid
flowchart TB
    Q0["订阅端数据不动"] --> Q1{"进程列表有没有<br/>pglogical supervisor"}
    Q1 -->|"没有"| R1["shared_preload_libraries<br/>没配或没重启"]
    Q1 -->|"有"| Q2{"pglogical apply<br/>进程在吗"}
    Q2 -->|"不在"| R2["订阅端日志看报错<br/>确认订阅与槽"]
    Q2 -->|"在"| Q3{"pg_replication_slots<br/>槽 active 是 t 吗"}
    Q3 -->|"没有槽"| R3["create_subscription 没走完<br/>回第四步"]
    Q3 -->|"f"| R4["apply 断连或槽出问题<br/>看两端日志"]
    Q3 -->|"t"| Q4{"表在复制集名单里吗"}
    Q4 -->|"不在"| R5["replication_set_add_table<br/>或 add_all_tables"]
    Q4 -->|"在"| Q5{"DDL 走的是<br/>replicate_ddl_command 吗"}
    Q5 -->|"不是"| R6["裸 DDL 不过通道<br/>改走队列语句且同事务"]
    Q5 -->|"是"| R7["查 show_subscription_table<br/>与两端日志"]
```

### 槽这一站的观察与内核证据

第一站的观察 SQL：

```sql
-- 发布端: 槽在不在、活不活、挂的哪个插件
SELECT slot_name, plugin, slot_type, active, restart_lsn, confirmed_flush_lsn FROM pg_replication_slots;
-- 订阅端: 订阅关系本体
SELECT subname, subenabled, subslotname FROM pg_subscription;
-- 这张表同步到哪一步了
SELECT * FROM pglogical.show_subscription_table('subscription1','test_lo');
```

`pg_replication_slots` 视图的列正本在 `src/backend/catalog/system_views.sql:pg_get_replication_slots`，`plugin` 与 `active` 两列就是判定图 Q3 那一叉要看的：

```sql
# src/backend/catalog/system_views.sql:1019-1043（节选）
CREATE VIEW pg_replication_slots AS
    SELECT
            L.slot_name,
            L.plugin,
            L.slot_type,
            L.active,
            L.restart_lsn,
            L.confirmed_flush_lsn
    FROM pg_get_replication_slots() AS L
            LEFT JOIN pg_database D ON (L.datoid = D.oid);
```

两个最常见的槽报错有内核户口，槽名重复与槽位耗尽共用同一段分配逻辑：

```c
/* src/backend/replication/slot.c:401-425（节选） */
	for (i = 0; i < max_replication_slots; i++)
	{
		ReplicationSlot *s = &ReplicationSlotCtl->replication_slots[i];

		if (s->in_use && strcmp(name, NameStr(s->data.name)) == 0)
			ereport(ERROR,
					(errcode(ERRCODE_DUPLICATE_OBJECT),
					 errmsg("replication slot \"%s\" already exists", name)));
	}

	/* If all slots are in use, we're out of luck. */
	if (slot == NULL)
		ereport(ERROR,
				(errcode(ERRCODE_CONFIGURATION_LIMIT_EXCEEDED),
				 errmsg("all replication slots are in use"),
				 errhint("Free one or increase \"max_replication_slots\".")));
```

pglogical 一条订阅占一个常驻槽，表同步期还会叠加临时槽，`max_replication_slots = 10` 在多订阅环境里不是白给的；配成 0 更直接，整个槽机制在分配前就拒绝（第二步引过的 `CheckSlotRequirements`）。

上面这组查询都是只读的，随便跑。进程与 SQL 两层都对还不动，最后看的才是两端日志：发布端看 walsender 有没有解码报错，订阅端看 apply 的 SQL 分支执行失败没有；DDL 通道的失败在订阅端报错，报错文本就是 `$$` 里那条 SQL 自己的报错。

## 分步核对清单

按顺序执行，每步一条可判定的观察值；卡住回上一节的判定图找分支。

| 步 | 动作 | 预期观察 |
| --- | --- | --- |
| 1 | 两份产物编译完成 | `debug/bin/pg_config` 存在，pglogical 的 `.so` 落进 `lib/` |
| 2 | 实例一 initdb + conf + start | `SHOW wal_level;` 返回 `logical`，进程里有 `pglogical supervisor` |
| 3 | 实例二 `initdb -D data1` + conf + start | 5433 可连，参数与实例一相同 |
| 4 | 两端 `create extension pglogical` | `CREATE EXTENSION`，`\dx` 可见 |
| 5 | 发布端 `create_node` | 返回节点 id（初稿 2976894835） |
| 6 | 发布端 `replication_set_add_all_tables` | `pglogical.replication_set_table` 为空名单 |
| 7 | 订阅端 `create_node` + `create_subscription` | 返回订阅 id（初稿 1763399739） |
| 8 | `ps -ef \| grep postgres` | supervisor ×2、manager 5 ×2、apply、walsender 带 START_REPLICATION |
| 9 | 发布端 `create table` 后订阅端 `\d` | `Did not find any relations`（名单语义，预期行为） |
| 10 | `replication_set_add_table` 带 `synchronize_data := true` | 名单出现该表 |
| 11 | 清场后 `replicate_ddl_command` 建表 | 两端 `\d` 都有 test_lo |
| 12 | 发布端 INSERT 一行 | 订阅端同 id 行可见 |

第 8 步进程不齐先回第二步查 `shared_preload_libraries` 与是否重启；第 9 步不是故障；第 11 步忘了清场会在发布端报「关系已存在」。

## 下一站

环境通了之后，值得把「为什么这条路走得通」读一遍：[pglogical：回调接口与 DDL 通道](./pglogical详解/index.md)从 `OutputPluginCallbacks` 这张契约表讲起，把队列表当协议、origin 过滤、冲突解决这几套机制逐个拆开。

本篇进程列表里每个 pglogical 进程在干什么，在那篇都有源码级的答案；理解了那条通道的构造，回头再看第七步的时序图会一层层对上。

再往后一篇 [pglogical.so：加载机制拆解](./pglogical.so.md)讲扩展怎么被 dlopen 进进程，正好补第二步那两段预载代码的下一层。

## 参考资料

1. 初稿参考的 cnblogs 文章：[https://www.cnblogs.com/lottu/p/10972773.html](https://www.cnblogs.com/lottu/p/10972773.html)
2. 初稿参考的 modb 文章：[https://www.modb.pro/db/376539](https://www.modb.pro/db/376539)
3. PostgreSQL 源码树 `REL_18_7`（commit `f5c41f6681c`），本机路径 `/work/ai/cwork/postgres-rel18_7`；pglogical 侧行为按其公开源码的 `REL2_0_0` 分支口径陈述，未落行号锚
