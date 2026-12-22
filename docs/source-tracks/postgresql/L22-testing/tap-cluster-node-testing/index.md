---
description: "从 pg_ctl 的六十行 TAP 文件读起，读到一套主备集群的多节点测试：prove 怎么跑、工具级断言三件套、PostgreSQL::Test::Cluster 的动词面、BackgroundPsql 的交互会话，附写一个节点级测试的最小骨架。"
tldr: "TAP 测试的阶梯：60 行的 pg_ctl 自测教你工具级断言三件套；019_replslot_limit 教你 Cluster 的动词面——new/init/backup/init_from_backup/wait_for_catchup，每个动词背后是 Cluster.pm 的一个方法。等待用 poll_query_until，交互用 BackgroundPsql，依赖只留 IPC::Run。"
difficulty: 2
---

# TAP 与 PostgreSQL::Test：从一个六十行的文件读起

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。以 `src/bin/pg_ctl/t/001_start_stop.pl` 与 `src/test/recovery/t/019_replslot_limit.pl` 两个真实文件为标本导读 TAP 测试：协议与跑法、工具级断言、Cluster 的动词面、等待与交互的正确姿势、依赖纪律，附写一个节点级测试的最小骨架。PostgreSQL 18（REL_18_7）为基准，行号锚点核于本机源码树 | 2026-12-22 |

> 本文是「测试框架与回归验证」系列 L22.3 的正文。前两篇的引擎各有一份「剧本」载体——SQL 加期望文件、spec 加排列。这一篇的载体是 Perl 测试脚本：从树里最短的一类 TAP 文件读起，一路读到多节点编排。

## 0. 先立一个问题：这类测试的「剧本」长什么样

pg_basebackup 的行为面没法用一条 SQL 表达：它要装一套实例、发起备份、把备份恢复成另一套实例。崩溃恢复更甚：要起主库、建备库、制造崩溃、验证恢复后的状态。这类测试的共同形状是——**测试代码本身就是一份操作剧本**：装、起、操作、断言，一步步写下来。

PG 把这份剧本用 Perl 写，断言输出走 TAP（Test Anything Protocol）：每条断言打印 `ok`/`not ok` 加编号，`prove` 汇总计数。底下压着一套自建的集群管理库 `PostgreSQL::Test`，把「装一套 PG」这类重活变成一行调用。读这类测试因此有个诀窍：**剥掉 Cluster 的调用，剩下的才是测试本身**。这一篇就按这个读法，从最短的文件开始。

**一句话主旨**：TAP 测试的能力阶梯是三层——工具级断言（一个二进制的 help/退出码）、单节点断言（initdb 起一套、发 SQL 查结果）、多节点编排（备份、流复制、提升）；`PostgreSQL::Test::Cluster` 的每个动词对应树里的一个方法，读测试就是读动词序列。

**读者起点**：你读过 regress 与 isolation 两套引擎（前两篇的水平）；Perl 能读懂语句即可——这套库不炫技，几乎全是直白的方法调用。

## 1. 协议与跑法：prove 在哪接线

TAP 的格式薄到可以一句话说完：`ok 1 - 断言名` / `not ok 2 - 断言名`，末尾一行计划数。薄协议换来的是跑法简单——`prove` 把一批脚本的输出汇总成通过/失败计数，没有自建框架的锁定。

Make 层的接线在三处：`src/Makefile.global.in:492` 定义 `prove_check`（临时实例里跑 TAP 的标准入口，`:508` 退化到 installcheck 变体），加载路径由 `src/Makefile.global.in:457` 的 `PG_PROVE_FLAGS` 统一给——把 `src/test/perl` 与测试自己的目录都加进 `@INC`，所以任何 TAP 脚本开头 `use PostgreSQL::Test::Cluster` 都能命中。各工具自己的一行挂接看 `src/bin/pg_ctl/Makefile:49`：`check:` 目标就是一句 `$(prove_check)`。跟前两套引擎一样，**新测试接入是数据不是代码**——建 `t/` 目录放脚本，Makefile 挂一行。

## 2. 第一个文件：pg_ctl 的六十行

`src/bin/pg_ctl/t/001_start_stop.pl` 是树里最短的 TAP 套件之一，通读只要一分钟。去掉版权头与 use 行，全篇三段：

**工具级断言三件套**（`src/bin/pg_ctl/t/001_start_stop.pl:14` 与 `src/bin/pg_ctl/t/001_start_stop.pl:15`）：`program_help_ok`、`program_version_ok` 加一条参数处理检查。这三个断言测的是**工具级约定**——`--help` 要能打印并成功退出、`--version` 要报版本号、未知参数要报错。任何 PG 工具的测试套件都以这三条开场，写到自己的测试里照抄即可：它们不依赖任何实例，是纯 CLI 层的行为。

**第一个真正的行为断言**（`src/bin/pg_ctl/t/001_start_stop.pl:18`）：`command_exit_is([ 'pg_ctl', 'start', '--pgdata' => "$tempdir/nonexistent" ], 1, ...)`——对不存在的数据目录执行 start，断言退出码为 1。注意这个断言的形状：**输入是一条命令行，期望是一个退出码**。工具级测试的断言大多就这么朴素，复杂度都在「把环境装出来」那一步。

**实例级的起停**：脚本后半段用 Cluster 真正 initdb 并 start 一个实例、发 `pg_ctl stop`、断言状态。到这里，`src/bin/pg_ctl/t/001_start_stop.pl:11` 引入的 `PostgreSQL::Test::Cluster` 才开始干活——这也正是读 TAP 文件的节奏：前几十行工具级，后面实例级，分界线清晰。

## 3. 多节点编排：019 的动词面

多节点测试的标本选 `src/test/recovery/t/019_replslot_limit.pl`（复制槽 wal 上限的行为）。它的骨架是一串动词，每个动词背后是 Cluster.pm 的一个方法：

```perl
my $node_primary = PostgreSQL::Test::Cluster->new('primary');        # src/test/recovery/t/019_replslot_limit.pl:16
$node_primary->init(allows_streaming => 1, extra => ['--wal-segsize=1']); # src/test/recovery/t/019_replslot_limit.pl:17
$node_primary->start;                                                 # src/test/recovery/t/019_replslot_limit.pl:24
$node_primary->safe_psql('postgres', "SELECT pg_create_physical_replication_slot('rep1')");
$node_primary->backup($backup_name);                                  # src/test/recovery/t/019_replslot_limit.pl:37
my $node_standby = PostgreSQL::Test::Cluster->new('standby_1');       # src/test/recovery/t/019_replslot_limit.pl:40
$node_standby->init_from_backup($node_primary, $backup_name, has_streaming => 1); # src/test/recovery/t/019_replslot_limit.pl:41
$node_standby->start;                                                 # src/test/recovery/t/019_replslot_limit.pl:45
$node_primary->wait_for_catchup($node_standby);                       # src/test/recovery/t/019_replslot_limit.pl:48
$node_primary->advance_wal(1);                                        # src/test/recovery/t/019_replslot_limit.pl:60
```

对照方法表读：`init`（`src/test/perl/PostgreSQL/Test/Cluster.pm:602`）包办 initdb 加参数；`start`/`stop`/`promote`（`src/test/perl/PostgreSQL/Test/Cluster.pm:1123` 与 `src/test/perl/PostgreSQL/Test/Cluster.pm:1212`、`src/test/perl/PostgreSQL/Test/Cluster.pm:1326`）管生命周期；`backup`（`src/test/perl/PostgreSQL/Test/Cluster.pm:837`）发起备份，`init_from_backup` 用备份铺出第二个节点——**备库在这个库里就是一个新的 Cluster 对象**，没有特殊的「备库类」；`safe_psql`（`src/test/perl/PostgreSQL/Test/Cluster.pm:2000`）发 SQL 拿结果，失败即中止测试（相对地，`src/test/perl/PostgreSQL/Test/Cluster.pm:2119` 的 `psql` 返回原始结构、由你自己处置——除非要断言「失败长什么样」，一律用 safe 版）；`wait_for_catchup`（配合 `src/test/perl/PostgreSQL/Test/Cluster.pm:2686` 的 `poll_query_until` 轮询）等备库追上。

这段骨架里藏着多节点测试最重要的纪律：**「等待」必须是条件驱动的**。`wait_for_catchup` 内部是 `poll_query_until`——轮询一个 SQL 直到它返回真，超时报错。自己的测试里凡是「等复制追上」「等 checkpoint 完成」，都用这个形状写，不要写固定 sleep：sleep 在慢机器上不足、在快机器上浪费，而且把真正的失败（永远追不上）伪装成慢。

后文的测试逻辑就是在这个骨架上堆断言：`advance_wal` 推进 WAL 段（`:60`、`:70`），轮询 `pg_replication_slots` 断言槽状态从 `reserved` 走到 `obsolete`。**行为变了，断言的载体是 SQL 查询 + `is()` 比较**——前两篇学的「期望核准」手艺在这里换了个形式继续用。

## 4. 交互与异步：BackgroundPsql

有一类行为发生在「会话还没完」的窗口里：一个 psql 会话开着事务不动，另一个会话做操作，观察前者收到什么。这类测试需要**交互式会话**——发一条 SQL 后先不收结果，等别的步进做完再回来收。`PostgreSQL::Test::BackgroundPsql` 就是这个用途：`new` 起一个持久会话（`src/test/perl/PostgreSQL/Test/BackgroundPsql.pm:84`），`query` 发语句（`src/test/perl/PostgreSQL/Test/BackgroundPsql.pm:235`），`query_until` 发语句并等它出现预期输出（`src/test/perl/PostgreSQL/Test/BackgroundPsql.pm:332`）。

真实用例在 recovery 套件里：测逻辑复制槽失效，测试在提升（promote）之前就开好一个后台 psql 会话，提升完成后回来收它的输出（`src/test/recovery/t/035_standby_logical_decoding.pl:1088` 的注释原话：在提升之前打开后台会话）。另一类常用件是 `slurp_file`（`src/test/perl/PostgreSQL/Test/Utils.pm:512`）——把服务端日志读进字符串做断言，配 `tempdir`（`src/test/perl/PostgreSQL/Test/Utils.pm:293`）定位文件。工具箱兜底还有 `system_or_bail`（`src/test/perl/PostgreSQL/Test/Utils.pm:367`）：跑外部命令、失败即中止。

## 5. 依赖纪律：为什么 Perl 侧只有一个第三方模块

整套 TAP 库唯一的非核心依赖是 `IPC::Run`（`src/test/perl/PostgreSQL/Test/Utils.pm:58`），库自己的 README 明文要求不得引入其他非核心模块（`src/test/perl/README:106`）。这不是洁癖：TAP 测试要在**所有支持平台**上跑得起来，包括没有丰富 Perl 生态的 Windows；依赖面每宽一分，某个平台的 CI 就多一分「环境装不上」的失败。集群管理库建在 `IPC::Run` 的进程编排能力上，其余全部用核心模块拼——这是「测试要跟着发布物走全平台」倒逼出来的纪律，写自己的节点级测试时值得沿袭：能不引的模块都不引。

## 6. 动手：写一个节点级测试的最小骨架

收进操作单。给一个工具行为或多节点行为写 TAP，五步：

1. **找同类样板抄骨架。** 工具行为看 `src/bin/*/t/`，复制恢复看 `src/test/recovery/t/`，逻辑复制看 `src/test/subscription/t/`——同名行为几乎必有先例，改行为断言就好。
2. **开头三件套 + use 行**照抄（`:14` 那三条），实例在 `t/tmp_check` 下的临时目录里，脚本结束自动清理。
3. **动词序列写完再填断言。** 先把「装、起、操作、等」的骨架写通（用 `wait_for_catchup`/`poll_query_until` 做等待），再逐个埋 `is()`/`command_exit_is()`；断言名写「行为」不写「步骤」——它是要给人看的。
4. **失败即停。** 环境类步骤全用 safe 系（`safe_psql`、`system_or_bail`），让前置失败立刻暴露，别让测试在坏环境里跑出一片假红。
5. **慢机器重跑三轮**，与 isolation 篇同一条纪律；Windows 是独立的失败源，`--strip-trailing-cr` 类换行问题在这里冒头。

接入两行：`t/xxx.pl` 进工具或套件的 `t/` 目录，Makefile 挂 `check:` 一行（`src/bin/pg_ctl/Makefile:52` 的 installcheck 变体对已装实例跑）。

## 7. 结尾

三个文件读完，TAP 这套引擎的形状出来了：断言协议薄到没有锁定，重量全在 `PostgreSQL::Test` 这层「把基础设施变成动词」的库里；工具级、单节点、多节点三级能力沿同一个 API 面铺开。它跟前两套的分工也正好补齐——regress 管「服务器答应什么」，isolation 管「交错之下答应什么」，TAP 管「工具与拓扑 behave 成什么样」。

还剩一类行为前三套都够不到：正常流程永远走不到的内核路径——错误恢复分支、资源耗尽、罕见时序。够到它们要靠把钩子预先装进内核。读最后一篇：[test modules：测试自用的内核设施](../testing-modules-facilities/index.md)。
