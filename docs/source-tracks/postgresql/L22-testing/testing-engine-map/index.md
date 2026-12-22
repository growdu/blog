---
description: "PostgreSQL 怎么测自己：make check 背后的临时实例与期望比对，regress、isolation、TAP、test modules 四套引擎各管哪类行为，给一处行为变化配测试时从哪套入手。"
tldr: "PG 的测试引擎是四套各管一段的设施：regress 用期望文件逐字节比对 SQL 行为，isolationtester 用 spec 钉住并发交错，TAP 管工具与集群级行为，test modules 是测试自用的内核钩子。改一处行为先问它动了哪类行为，再选引擎。"
difficulty: 2
---

# 测试引擎版图：make check 的世界

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。四套测试引擎（regress / isolation / TAP / test modules）的分工版图：一次 `make check` 的完整旅程、每套引擎管哪类行为、给一处行为变化配测试时从哪套入手。PostgreSQL 18（REL_18_7）为基准，行号锚点核于本机源码树 | 2026-12-22 |

> 本文是「测试框架与回归验证」系列的起步文，给全系列当地图：讲的是 PG 源码树**自带**的测试引擎，不涉及 pgTAP 这类应用层测试框架。四套引擎的驱动细节各留一篇展开，本文只回答「有什么、在哪、什么时候用它」。

## 0. 一片红里，先看哪一个

改过内核的人多半遇到过这个场面：改了一处行为的代码——哪怕只是改了一条错误信息的措辞——`make check` 跑完，输出末尾躺着几行失败，`results/` 目录里多了几个 diff 文件，`expected/` 与 `results/` 逐行对不上。第一个问题不是「我改坏了什么」，而是「这些用例为什么会在意我改的东西」。

要回答这个问题，得先知道这些用例是谁写的、按什么规则比对、失败了之后证据在哪里。这套东西在 PG 源码树里是一个完整的子系统：四套引擎、两百多个 SQL 用例、一百多份并发剧本、将近两百个工具级测试脚本，全在 `src/test/` 一棵子树里。

**一句话主旨**：PG 的测试引擎不是一套框架，是四套各管一段的设施——regress 管 SQL 语句层的期望比对，isolationtester 管并发交错的编排复现，TAP 管工具与集群级行为，test modules 是测试自己要用的内核钩子；给一处行为变化配测试，先问它动了哪类行为，再选对应的引擎。

**读者起点**：你已经能把 PG 编译出来（[编译调试与代码布局](../../L01-main/learning-path/01-build-and-codebase.md)那一章的水平），跑过 `make check`，但没打开过 `src/test/` 里面那些文件。不需要先读任何一篇内核机制文章；文中需要落机制的地方直接给链接。

## 1. 证明层：机制文章没讲的那一半

这个合集前面的二十一个系列，讲的都是机制「是什么、为什么」：一条 SQL 怎么被解析执行，一次提交落盘了什么，一个锁加在哪一层。这个系列补的是另一半——**证明层**：这些行为怎么被证明没被改坏。

测试用例就是行为的可执行规格。想知道事务可见性的精确边界，`src/test/regress/expected/` 里那两百多份期望文件比任何文档都精确——每一份都是一段 SQL 与它被允许产生的完整输出的逐字节快照。想理解隔离级别的实际含义，读 isolation 的 spec 比读文档章节直接：哪个步进在哪个会话里执行、允许哪些交错、每种交错下允许看到什么，全写成了可重跑的剧本。

规模先给个数，后面每个引擎展开时对着看（REL_18_7 源码树实测）：

| 引擎 | 位置 | 规模 |
| --- | --- | --- |
| regress | `src/test/regress/` | 237 个 SQL 用例，269 份期望输出 |
| isolation | `src/test/isolation/` | 132 份 spec 剧本 |
| TAP | `src/bin/*/t/` + `src/test/{recovery,subscription,...}/t/` | src/bin 下 96 个脚本，recovery + subscription 89 个 |
| test modules | `src/test/modules/` | 约 48 个钩子型扩展 |

这四套不是历史的堆积，是按**行为类型**分的工。接下来的两节先讲它们共同的地基（一次 `make check` 到底发生了什么），再逐套看分工。

## 2. make check：一次回归的完整旅程

`make check` 在 `src/test/regress` 下敲下之后，发生的事按顺序是：

**建临时实例。** 测试不碰你机器上已有的任何数据库——pg_regress 先在一个临时目录里 initdb 出一套全新的实例，用一组测试专用的设置跑起来（回归测试要输出稳定，超时、区域、时区这些会随环境漂移的东西全部固定）。测试跑完，这套实例连同它的数据目录一起销毁。这就是「`make check` 不怕脏」的原因：它测的永远是一个从零建出来的干净世界。

**按编排表跑用例。** 用例的执行顺序写在 `parallel_schedule` 里：`test:` 一行列出同组并发执行的用例，组与组之间有依赖——一切用例都依赖最前面的 `test_setup`（建出后续用例要用的表、类型、函数），类型组依赖它，依赖 `point` 的 `geometry` 又排在它后面。这个文件里连并发度都写了理由：每组不超过二十个用例，是为了限制同时打开的连接数（`src/test/regress/parallel_schedule:7`）。改这个文件是加用例的正路：一个新 SQL 用例就是 `sql/` 里一个 `.sql` 加 `expected/` 里一份同名 `.out`，再到编排表里挂一行。

**逐字节比对。** 每个用例跑完，pg_regress 把实际输出与期望文件比对——不是比对关键断言，是**逐字节**比。结果文件放 `results/`，不一致就留下 diff。这是 regress 最特别的设计选择，§6 讲代价与理由。

**平台变体。** `expected/` 有 269 份，比 `sql/` 的 237 个多出来的三十来份不是冗余：同一用例在某些平台上允许不同输出。`resultmap` 里一行一条映射——比如 `float4` 的浮点舍入在 cygwin 与 mingw 上有已知的差异，映射到 `float4-misrounded-input.out` 这份变体期望。匹配哪份由正则挑：期望比对不是「一份标准答案」，是「一份标准答案加一份按平台核准的变体表」。

**失败之后。** 失败的用例留下三样证据：`results/` 里的实际输出、与期望的 diff、临时实例的 postmaster 日志。判断是不是自己改坏的第一步就在 diff 里——多出来的行是不是自己改的那个行为的下游。这一点 L22.1 的第一篇会拿一个真实的 diff 例子走一遍。

`make installcheck` 是同一套用例的另一种跑法：不对临时实例，对**你指定**的已有实例跑。它测出的东西不一样——临时实例是干净世界，已有实例带着你的数据、你的扩展、你的区域设置，很多「干净世界里不可能发生」的问题恰好在这里冒出来。两套跑法在 `make check-world` 里都会被走到（顶层 GNUmakefile 的 `check-world` 目标把 `src/test`、`src/pl`、`src/interfaces`、`contrib`、`src/bin` 的 check 与 installcheck 一起收进来）。

## 3. 四套引擎，各管一段

### 3.1 regress：SQL 语句层的期望比对

regress 管的是「一条语句跑下去，服务器答应什么」。用例是一段 SQL，期望是它的完整输出——查询结果、错误信息、NOTICE、WARNING 全都在比对范围里。改一条错误信息的措辞会打红一片，原因现在说得更准了：**错误信息文本是期望文件的组成部分**，它的变更就是行为变更，社区对此有专文约定。

它管不到的也清楚：用例是单会话顺序执行的，凡是「两个会话交错才暴露」的行为，regress 的世界里不存在交错这个概念——那是 isolationtester 的地盘。

### 3.2 isolationtester：并发行为的编排复现

并发测试的困难是时序不可复现：两个会话各跑各的，交错路径每次可能不同，断言写死哪条路径都会偶尔挂。isolationtester 的解法是把「交错」本身变成受控输入：一份 spec 声明有哪些会话、每个会话能执行哪些步进、允许哪些排列，测试器按声明驱动多个连接，把排列逐个跑出来。

看一份真实 spec 的开头（`src/test/isolation/specs/async-notify.spec:7`）：

```
session "notifier"
step "listenc"	{ LISTEN c1; LISTEN c2; }
step "notify1"	{ NOTIFY c1; }
step "notify2"	{ NOTIFY c2, 'payload'; }
```

session 声明角色，step 声明每个角色能做的动作，文件头部的 `permutation` 声明要跑哪些排列。spec 文本由 `specparse.y` 与 `specscanner.l` 解析，驱动逻辑在 `isolationtester.c`。132 份 spec 就是 132 份并发行为的剧本——死锁检测、快照可见性、复制冲突，全在里面。L22.2 会专门讲 spec 的写法与一份死锁 spec 的完整解读。

### 3.3 TAP：工具与集群级

regress 与 isolation 都在测「服务器答应什么」。但 PG 的发布物不只是服务器：initdb、pg_ctl、pg_dump、pg_basebackup、psql——几十个工具各有自己的行为面；复制与崩溃恢复这类问题还要在**多节点**上才暴露。这一段是 TAP 的地盘。

TAP（Test Anything Protocol）是一种证明式输出协议：测试打印 `ok`/`not ok` 加编号，`prove` 汇总。PG 的 TAP 测试是 Perl 脚本，底下压着一套自建的集群管理库 `PostgreSQL::Test::Cluster`——它能把 initdb、start、备库搭建、 promotion、`pg_basebackup` 全程编排起来，测试脚本里只剩业务断言。工具级测试的样板很薄，pg_ctl 的第一个测试（`src/bin/pg_ctl/t/001_start_stop.pl:11`）拢共几十行，开头就是三件套：

```perl
use PostgreSQL::Test::Cluster;
use PostgreSQL::Test::Utils;
use Test::More;
```

随后是 `program_help_ok` 这类工具级断言与 `command_exit_is` 这样的退出码检查。跑这些脚本的是 `prove`，加载路径由构建系统统一给（`src/Makefile.global.in:457` 的 `PG_PROVE_FLAGS` 把 `src/test/perl` 与测试自己的目录都加进 `@INC`）。

这一套设施的依赖纪律值得单独一看：Perl 侧唯一允许的非核心模块是 `IPC::Run`（`src/test/perl/PostgreSQL/Test/Utils.pm:58`），集群管理库自己的 README 里明说不要引入其他依赖——工具测试要在所有支持平台上跑得起来，依赖面就压到最窄。recovery 与 subscription 两个套件（89 个脚本）是这套库用得最深的地方：备份恢复、复制槽上限、逻辑复制的 DDL 处理，全是多节点剧本。想看一个真实的多节点测试长什么样，`src/test/recovery/t/019_replslot_limit.pl:11` 起步几十行就能读完。

### 3.4 test modules：测试自用的内核设施

第四套不是一种测试类型，是一批**为测试而生的内核扩展**，住在 `src/test/modules/`：注入点设施 `injection_points`（在指定位置主动打断或注入行为）、自定义资源管理器 `test_custom_rmgrs`、PG 18 的 `test_aio`、DDL 依赖反解析的 `test_ddl_deparse`，共约 48 个。它们不是给用户装的扩展——是把「只有测试才需要的钩子」做成可加载模块，让测试能触碰平时碰不到的内核路径。

注入点的机制本身（怎么注册、怎么在执行路径上挂载）是 L16 那篇[注入点与调试工具](../../L16-utils/learning-path/25-injection-points-and-debugging.md)的主题；这个系列在 L22.4 讲的是它们**当测试设施怎么用**：哪些内核路径只有靠注入点才测得到，以及社区自己的测试怎么组合这些设施（[test modules：测试自用的内核设施](../testing-modules-facilities/index.md)）。

## 4. check-world：地图的外延

`src/test/` 这棵树在顶层 `make check-world` 里只是主角之一。check-world 递归收进来的目录有 `src/test`、`src/pl`（PL/pgSQL、PL/Perl 这些过程语言的测试）、`src/interfaces`（libpq 与 ECPG）、`contrib`（每个 contrib 扩展自带回归）、`src/bin`。也就是说「PG 的测试引擎」实际覆盖面是：服务器内核、过程语言、客户端库、官方扩展、命令行工具——一份数据库发布物的每一层都有自己的用例。

另一个入口是 meson：源码树里每个测试目录都带着自己的 `meson.build`，PG 16 起 meson 构建是一等入口，`meson test` 跑的是同一批测试。本文以 autoconf 的 make 入口为准讲，两套入口驱动的是同一批用例，差异在编排层不在用例层。

## 5. 给一处行为变化配测试：入口怎么选

四套引擎的分工，落到实操是一张选型表。改了一处行为（或者新加了一个特性），按它动的是哪类行为找入口：

| 动了什么 | 用哪套 | 样板从哪抄 |
| --- | --- | --- |
| 一条语句的输出/错误信息/NOTICE | regress：新 `.sql` + 新 `.out`，`parallel_schedule` 挂一行 | 同类行为的既有用例（类型、索引、权限各自成组） |
| 并发交错下的行为（锁等待、死锁、可见性） | isolation：写 spec，`isolation_schedule` 挂一行 | 132 份 spec 里找同类（死锁看 deadlock 系列，NOTIFY 看 async-notify） |
| 工具的 CLI 行为（参数、退出码、help） | src/bin 的 TAP | `001_start_stop.pl` 这类工具自测 |
| 多节点/复制/恢复行为 | recovery、subscription 的 TAP | 同主题脚本（复制槽、备份、时间线） |
| 需要触碰异常内核路径 | test modules 的设施 + 前面四套 | 用注入点的既有测试 |

判断「该不该补测试」的口径也顺手钉在这里：行为变了（哪怕只是错误措辞），期望文件就跟着变，这不是「改测试凑合过去」——期望文件就是规格，规格变了测试自然变；要警惕的反方向是 diff 里出现了**与改动无关**的输出变化，那通常说明改动带了副作用，先查副作用再谈测试。

## 6. 取舍：为什么是四套而不是一套

**为什么 regress 是逐字节比对，而不是断言库。** 逐字节的代价看得见：输出有任何合法变化（排序规则改了提示语、时区表示变了格式）都会红，平台变体要用 resultmap 养着。换来的是两样断言库给不了的东西：期望文件天然是完整规格，多一行少一行都逃不掉；失败证据就是 diff 本身，不用先写断言再调断言。PG 选了「规格即文件」这条路，并把不稳定的输出在临时实例里全部钉死来压代价。

**为什么 TAP 是 Perl。** 不是语言偏好，是宿主约束：TAP 测试要编排集群——起进程、喂参数、收输出、管生命周期——这是 `IPC::Run` 的能力面，而它是唯一的非核心依赖。集群管理库建在它上面，整套 TAP 的依赖面因此压到最窄，这是「测试要在所有支持平台跑起来」倒逼出来的纪律。

**为什么 isolation 要独立一套引擎。** 并发行为的本质困难是交错路径不可复现，任何「跑一次断言一次」的框架都只能测到某一条路径。把交错本身变成受控输入（permutation 声明）、由测试器逐个驱动，是这个问题域需要的引擎形态，断言库表达不了它。

**为什么不写 pgTAP。** pgTAP 是给**应用开发者**在数据库里写单元测试的扩展，装在你自己的库上用。这个系列讲的是 PG **源码树自带**的引擎——读内核、改内核、给内核贡献时面对的那套。两者解决的问题不相交，混在一起讲反而模糊了「给内核配测试」这个主题。

## 7. 结尾：这张表和下一篇

全篇收进一张表：四套引擎（§3）各管一段行为，`make check` 的旅程（§2）解释它们共同的地基，选型表（§5）回答「我该用哪套」。读内核时多一双眼睛：看到一段行为拿不准语义，去 `src/test/` 找它的用例——测试用例就是行为的可执行规格，这句话是这个系列每一篇的出发点。

接着读按需求定，四套引擎各有一篇正文，另有一篇实战走场：

- 要看选型表在一个真实需求上怎么落地：[实战：给一个逻辑复制需求配测试](../logical-replication-test-walkthrough/index.md)，从拆行为到先红一次的完整流程；
- 要给一处行为变化补期望文件：[pg_regress：一条 SQL 的期望比对链路](../pg-regress-expected-diff-chain/index.md)，从编排到 diff 的完整驱动链路与失败证据的读法；
- 要钉一个并发场景：[isolationtester：一份死锁剧本的解剖](../isolationtester-deadlock-spec-anatomy/index.md)，拿一份八会话死锁剧本讲 spec 怎么写、时序怎么钉死；
- 要测工具或多节点行为：[TAP 与 PostgreSQL::Test：从一个六十行的文件读起](../tap-cluster-node-testing/index.md)，从工具自测读到受控集群编排；
- 要够到正常流程走不到的内核路径：[test modules：测试自用的内核设施](../testing-modules-facilities/index.md)，注入点与四类替身设施；
- 关联的既有文章：临时实例里被钉死的那些环境因素怎么影响输出稳定性，L01 的[编译调试与代码布局](../../L01-main/learning-path/01-build-and-codebase.md)给的是编译这一步的地基；注入点机制的完整讲解在 L16 的[注入点与调试工具](../../L16-utils/learning-path/25-injection-points-and-debugging.md)；「测试与性能无关、基准是另一套方法」的分工在 L19 的[性能剖析](../../L19-perf/learning-path/22-performance-profiling.md)里有对照面。

这个系列的篇目规划与后续批次的展开顺序，见系列页的「这一段分几块」——骨架已经立在那里，四套引擎各占一个子阶段，每一篇展开本文版图上的一格。
