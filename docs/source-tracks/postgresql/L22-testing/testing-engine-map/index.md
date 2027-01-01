---
description: "PostgreSQL 怎么测自己：make check 背后的临时实例与期望比对，regress、isolation、TAP、test modules 四套引擎各管哪类行为，给一处行为变化配测试时从哪套入手。"
tldr: "PG 的测试引擎是四套各管一段的设施：regress 用期望文件逐字节比对 SQL 行为，isolationtester 用 spec 钉住并发交错，TAP 管工具与集群级行为，test modules 是测试自用的内核钩子。改一处行为先问它动了哪类行为，再选引擎。"
difficulty: 2
---

# 测试引擎版图：make check 的世界

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。四套测试引擎（regress / isolation / TAP / test modules）的分工版图：一次 `make check` 的完整旅程、每套引擎管哪类行为、给一处行为变化配测试时从哪套入手。PostgreSQL 18（REL_18_7）为基准，行号锚点核于本机源码树（2026-12-22 修订：开头换成一次真实回归跑完、diff 落在 results/ 里的现场；长段拆短，补 parallel_schedule、int8.sql、临时实例设置等源码证据与一张引擎分工图；结尾换成四套引擎选型表加三条判据） | 2026-12-22 |
| growdu | 2026-12-23 重写至深稿基准：开头从「该塞进哪套引擎」的决策问题重起；逐套补挂载证据——check-world 收口清单、temp-install 的注入点、regress 双上限的准确分工、isolationtester 与 pg_regress 共用同一驱动框架、TAP 的 configure 闸门与 prove_check、modules 的 installcheck 豁口；新增四张图与二十余个源码块，结尾落选型速查表 | 2026-12-23 |

> 本文是「测试框架与回归验证」系列的起步文，给全系列当地图：讲的是 PG 源码树自带的测试引擎，不涉及 pgTAP 那类应用层测试框架。四套引擎的驱动细节各留一篇展开，本文只回答「有什么、在哪、什么时候用它」。

## 一处行为变化摆在面前，先过三个路由问题

改完一处内核代码，剩下的问题很具体：给这个变化配什么测试。PG 源码树里等着的有四套引擎，输入格式、挂载位置、失败证据各不相同。同一处变化，塞进 regress 是一份 `.sql` 加一份同名 `.out`；塞进 isolationtester 是一份 spec；塞进 TAP 是一个 `.pl` 文件。选错引擎，轻则用例表达不出来，重则把测试钉在一个不稳定的接口上。

路由按三个问题走，顺序固定：

1. 这个行为需要几个会话同时存在？一个会话就够的，归 pg_regress；两个以上才暴露的，先看 isolationtester，集群级的再找 TAP。
2. 要断言的是「输出长什么样」还是「事情有没有发生」？前者归 regress 的期望文件——它比对的是完整输出；后者归 TAP 的断言与 isolationtester 的步进输出。
3. 够不够得着内核内部状态？够不着，前两问的答案就是终点；够得着，先去 `src/test/modules` 找现成的钩子，再决定把用例挂在哪套引擎下面。

四套引擎的位置与分流见下图。虚线指「钩子从哪来」：test modules 不直接产出用例，它给前三套提供够得着的内核路径。

```mermaid
flowchart TB
  Q["一处行为变化要配测试"] --> Q1["Q1：需要几个会话"]
  Q --> Q3["Q3：要碰内核内部吗"]
  Q1 -->|一个会话| R1["pg_regress<br/>src/test/regress"]
  Q1 -->|两个以上| Q2["Q2：断言什么"]
  Q2 -->|输出长什么样| R1
  Q2 -->|事情有没有发生| R2["isolationtester<br/>src/test/isolation"]
  Q2 -->|工具与集群行为| R3["TAP<br/>src/bin/*/t/ + src/test/perl"]
  Q3 -->|要| R4["test modules<br/>src/test/modules"]
  Q3 -->|不要| DONE["前两问的答案就是终点"]
  R4 -.->|递钩子| R1
  R4 -.-> R2
  R4 -.-> R3
```

三条路留下的失败证据也不一样：regress 留 diff 文件，isolationtester 留逐排列的输出比对，TAP 留 ok / not ok 断言流。看图之前，先弄清四套引擎是怎么挂进构建系统的。

## 四套引擎住在哪：make check 的收口与挂载

四套引擎从同一批 make 目标挂进构建系统。顶层 GNUmakefile 把 `check` 派给 `src/test/regress`，把覆盖面更大的 `check-world` 按目录清单递归收口：

```make
# GNUmakefile.in:66-74
check-tests: | temp-install
check check-tests installcheck installcheck-parallel installcheck-tests: CHECKPREP_TOP=src/test/regress
check check-tests installcheck installcheck-parallel installcheck-tests: submake-generated-headers
	$(MAKE) -C src/test/regress $@

$(call recurse,check-world,src/test src/pl src/interfaces contrib src/bin src/tools/pg_bsd_indent,check)
$(call recurse,checkprep,  src/test src/pl src/interfaces contrib src/bin)

$(call recurse,installcheck-world,src/test src/pl src/interfaces contrib src/bin,installcheck)
```

`check-world` 的清单里，`src/test` 集中了四套引擎的目录，`src/bin` 收工具的 TAP 剧本，`contrib` 也带着自己的回归测试。`src/test` 下哪些子目录进递归，由一份清单决定，条件目录按构建开关追加：

```make
# src/test/Makefile:15-28
SUBDIRS = perl postmaster regress isolation modules authentication recovery subscription

ifeq ($(with_icu),yes)
SUBDIRS += icu
endif
ifeq ($(with_gssapi),yes)
SUBDIRS += kerberos
endif
ifeq ($(with_ldap),yes)
SUBDIRS += ldap
endif
ifeq ($(with_ssl),openssl)
SUBDIRS += ssl
endif
```

这份清单就是「make check 会跑什么」的正本。icu、kerberos、ldap、ssl 四个子目录只在对应构建开关打开时才进递归；modules 也挂在这里，但它有一条特殊规则，第四节单独说。

规模先给个数，均为 REL_18_7 树实测：regress 237 个 SQL 用例对 269 份期望输出，isolation 132 份 spec，`src/bin` 下 TAP 脚本 96 个，recovery 与 subscription 合计 89 个，`src/test/modules` 下 46 个扩展目录。四套引擎的体量差着量级，下面逐套拆「管什么、怎么挂载、边界在哪」。

## pg_regress：单会话行为的逐字节比对

### 管什么

regress 管的是「一段 SQL 执行完，输出长什么样」。用例正文就是一段 SQL，期望文件是这段 SQL 被允许产生的全部输出。`src/test/regress/sql/int8.sql` 的开头十四行：

```sql
/* src/test/regress/sql/int8.sql:1-14 */
--
-- INT8
-- Test int8 64-bit integers.
--

-- int8_tbl was already created and filled in test_setup.sql.
-- Here we just try to insert bad values.

INSERT INTO INT8_TBL(q1) VALUES ('      ');
INSERT INTO INT8_TBL(q1) VALUES ('xxx');
INSERT INTO INT8_TBL(q1) VALUES ('3908203590239580293850293850329485');
INSERT INTO INT8_TBL(q1) VALUES ('-1204982019841029840928340329840934');
INSERT INTO INT8_TBL(q1) VALUES ('- 123');
INSERT INTO INT8_TBL(q1) VALUES ('  345     5');
```

对应的期望文件 `src/test/regress/expected/int8.out`，把回显的语句、ERROR 正文与错误位置指针一起写死：

```text
/* src/test/regress/expected/int8.out:8-13 */
ERROR:  invalid input syntax for type bigint: "      "
LINE 1: INSERT INTO INT8_TBL(q1) VALUES ('      ');
                                         ^
INSERT INTO INT8_TBL(q1) VALUES ('xxx');
ERROR:  invalid input syntax for type bigint: "xxx"
LINE 1: INSERT INTO INT8_TBL(q1) VALUES ('xxx');
```

两行值得盯住：`ERROR:` 后面那句是错误信息正文，`^` 那行是指针。它们都在期望文件里，也就是说错误信息的措辞本身就是被比对的规格——改一句提示语，期望文件就得跟着改。反过来，diff 里冒出与改动无关的输出变化，通常说明改动带了副作用。

这就是 regress 的核心取舍：期望文件是完整输出的逐字节快照，不是断言集合。多一行少一行都逃不掉，代价是任何合法变化都会红。

### 怎么挂载

入口在 `src/test/regress/GNUmakefile:check` 的 `check` 目标，它把编排表和并发上限一起交给 pg_regress：

```make
# src/test/regress/GNUmakefile:94-98
REGRESS_OPTS = --dlpath=. --max-concurrent-tests=20 \
	$(EXTRA_REGRESS_OPTS)

check: all
	$(pg_regress_check) $(REGRESS_OPTS) --schedule=$(srcdir)/parallel_schedule $(MAXCONNOPT) $(EXTRA_TESTS)
```

这里的两个限制器分工容易混，代码见 `src/test/regress/pg_regress.c:run_schedule` 起。`--max-concurrent-tests=20` 是编排表「每组不超过二十个用例」的机器执法：解析出一组用例后，组比这个数大就直接 bail。`--max-connections` 才是管连接的：组更大但不触前者时，按它切批，跑完一批等一批再起下一批：

```c
/* src/test/regress/pg_regress.c:1740-1750 */
		else if (max_concurrent_tests > 0 && max_concurrent_tests < num_tests)
		{
			bail("too many parallel tests (more than %d) in schedule file \"%s\" line %d: %s",
				 max_concurrent_tests, schedule, line_num, scbuf);
		}
		else if (max_connections > 0 && max_connections < num_tests)
		{
			int			oldest = 0;

			note_detail("parallel group (%d tests, in groups of %d): ",
						num_tests, max_connections);
```

执行顺序写在 `src/test/regress/parallel_schedule` 里。`test:` 一行列出同组并发执行的用例，组与组按行序先后执行，依赖以注释标注：

```text
/* src/test/regress/parallel_schedule:7-17 */
# By convention, we put no more than twenty tests in any one parallel group;
# this limits the number of connections needed to run the tests.
# ----------

# required setup steps
test: test_setup

# ----------
# The first group of parallel tests
# ----------
test: boolean char name varchar text int2 int4 int8 oid float4 float8 bit numeric txid uuid enum money rangetypes pg_lsn regproc
```

第一组之前有一行 `test: test_setup`：它建出后续用例要用的表、类型与函数，几乎所有用例都排在它后面。第一组里的类型用例彼此独立，可以并发；再往后就有依赖了，`geometry` 依赖 `point`、`horology` 依赖 `date` 与 `timestamp`，这类约束以注释的形式标在对应组的上方。

单组最多一百个用例，超出会被 run_schedule 拒收（`src/test/regress/pg_regress.c:MAX_PARALLEL_TESTS` 定义的 `MAX_PARALLEL_TESTS`）。

临时实例在 make 这一层就挂上了。所有子目录共享同一条规则 `check: temp-install`（`src/Makefile.global.in`）：temp-install 先把整棵树以 DESTDIR 装进 `tmp_install/`，再用它 initdb 出一个模板库（`src/Makefile.global.in`），每套引擎的实例都从这里复制：

```make
# src/Makefile.global.in:405-411
# Testing

# In much the same way as above, these rules ensure that we build a temp
# install tree just once in any recursive "make check".  The additional test
# on abs_top_builddir prevents doing anything foolish to the root directory.

check: temp-install
```

regress 的消费端在 `pg_regress_check` 的定义里，`--temp-instance` 指向 `./tmp_check`：

```make
# src/Makefile.global.in:703-713
pg_regress_clean_files = results/ regression.diffs regression.out tmp_check/ tmp_check_iso/ log/ output_iso/

pg_regress_check = \
    echo "\# +++ regress check in $(subdir) +++" && \
    $(with_temp_install) \
    $(top_builddir)/src/test/regress/pg_regress \
    --temp-instance=./tmp_check \
    --inputdir=$(srcdir) \
    --bindir= \
    $(TEMP_CONF) \
    $(pg_regress_locale_flags) $(EXTRA_REGRESS_OPTS)
```

703 行的 `pg_regress_clean_files` 顺带报出证据目录的全集：`results/`、`regression.diffs`、`regression.out` 归 regress，`tmp_check_iso/` 与 `output_iso/` 归 isolation，`tmp_check/` 与 `log/` 归 TAP。

pg_regress 在跑第一个用例之前就把自己的证据文件准备好，代码在 `src/test/regress/pg_regress.c:open_result_files` 的 `open_result_files()`：

```c
/* src/test/regress/pg_regress.c:1925-1945 */
	/* create the log file (copy of running status output) */
	snprintf(file, sizeof(file), "%s/regression.out", outputdir);
	logfilename = pg_strdup(file);
	logfile = fopen(logfilename, "w");
	if (!logfile)
		bail("could not open file \"%s\" for writing: %m", logfilename);

	/* create the diffs file as empty */
	snprintf(file, sizeof(file), "%s/regression.diffs", outputdir);
	difffilename = pg_strdup(file);
	difffile = fopen(difffilename, "w");
	if (!difffile)
		bail("could not open file \"%s\" for writing: %m", difffilename);

	/* we don't keep the diffs file open continuously */
	fclose(difffile);

	/* also create the results directory if not present */
	snprintf(file, sizeof(file), "%s/results", outputdir);
	if (!directory_exists(file))
		make_directory(file);
```

先建文件、后填内容，把「跑挂了」和「跑挂了但没留下证据」分开。判断自己是不是改坏了，第一步落在 `regression.diffs` 与 `results/<用例名>.out` 里。这一段的挂载链画成图：

```mermaid
flowchart LR
  A["make check<br/>GNUmakefile.in:66-69"] --> B["temp-install<br/>Makefile.global.in:411"]
  B --> C["tmp_install/<br/>initdb 模板库"]
  A --> D["pg_regress<br/>--temp-instance=tmp_check"]
  C --> D
  D --> E["parallel_schedule<br/>test: 分组"]
  E --> F["sql/*.sql<br/>每组并发执行"]
  F --> G["expected/*.out<br/>逐字节比对"]
  G --> H["results/ 与 regression.diffs"]
```

给一个新行为配 regress 用例，落点就是三处：`sql/` 里一个 `.sql`、`expected/` 里一份同名 `.out`、`parallel_schedule` 里挂一行，挂哪组取决于依赖谁。扩展作者拿到的也是这套驱动：pg_regress 会被安装进 pgxsdir（`src/test/regress/GNUmakefile:install`），PGXS 的扩展用它跑自己的回归。

### 边界在哪

regress 的世界里没有「交错」。`installcheck` 甚至强制 `--max-connections=1`（`src/test/regress/GNUmakefile:installcheck`），一次只驱动一个连接；两个会话才暴露的锁等待、可见性差异，它照不出来。这是第一套引擎让位给 isolationtester 的地方。

逐字节比对要在机器之间成立，先把输出环境固定下来。pg_regress 建测试库时不用默认模板，显式定下六项设置，代码在 `src/test/regress/pg_regress.c:create_database`：

```c
/* src/test/regress/pg_regress.c:1969-1982 */
	if (encoding)
		psql_add_command(buf, "CREATE DATABASE \"%s\" TEMPLATE=template0 ENCODING='%s'%s", dbname, encoding,
						 (nolocale) ? " LOCALE='C'" : "");
	else
		psql_add_command(buf, "CREATE DATABASE \"%s\" TEMPLATE=template0%s", dbname,
						 (nolocale) ? " LOCALE='C'" : "");
	psql_add_command(buf,
					 "ALTER DATABASE \"%s\" SET lc_messages TO 'C';"
					 "ALTER DATABASE \"%s\" SET lc_monetary TO 'C';"
					 "ALTER DATABASE \"%s\" SET lc_numeric TO 'C';"
					 "ALTER DATABASE \"%s\" SET lc_time TO 'C';"
					 "ALTER DATABASE \"%s\" SET bytea_output TO 'hex';"
					 "ALTER DATABASE \"%s\" SET timezone_abbreviations TO 'Default';",
					 dbname, dbname, dbname, dbname, dbname, dbname);
```

区域、货币、数字、时间四种格式，bytea 的输出形式，还有时区缩写，六项都定下来。少定一项，就是一类随机器漂移的输出。`TEMPLATE=template0` 则保证测试库不带任何本地安装留下的杂物。

环境钉死后仍有平台差异要消化。`resultmap` 记录「同一用例在某些平台上合法输出本来就不同」的映射，由 `load_resultmap()` 读入（`pg_regress.c:load_resultmap`），`get_expectfile()` 按平台正则挑文件（`src/test/regress/pg_regress.c:get_expectfile`）：

```text
/* src/test/regress/resultmap:1-2 */
float4:out:.*-.*-cygwin.*=float4-misrounded-input.out
float4:out:.*-.*-mingw.*=float4-misrounded-input.out
```

比对不止比一份。`results_differ()`（`src/test/regress/pg_regress.c:results_differ`）先用默认期望跑一次 diff，不空就再试 `_1` 到 `_9` 的变体期望，挑 diff 行数最少的那份当「最接近的」，用它生成给人看的 diff：

```c
/* src/test/regress/pg_regress.c:1441-1447 */
	/* OK, run the diff */
	snprintf(cmd, sizeof(cmd),
			 "diff %s \"%s\" \"%s\" > \"%s\"",
			 basic_diff_opts, expectfile, resultsfile, diff);

	/* Is the diff file empty? */
	if (run_diff(cmd, diff) == 0)
```

比对用系统的 `diff`，判定用的 `basic_diff_opts` 默认是空串（`src/test/regress/pg_regress.h:basic_diff_opts`），给人看的那份默认 `-U3`（`src/test/regress/pg_regress.c:pretty_diff_opts`）。

想换参数，环境变量 `PG_REGRESS_DIFF_OPTS` 说了算（`src/test/regress/pg_regress.c:regression_main`）。

## isolationtester：并发交错的受控编排

### 管什么

isolationtester 管的是「几个会话交错到第几步会怎样」。它的做法是把交错变成受控输入：spec 声明有哪些会话、每个会话能执行哪些步进、允许哪些排列；测试器按声明驱动多个连接，把排列逐个跑出来。spec 语法本身在下一篇解剖，这里看编排器怎么消费它。

关键的默认行为在 `run_testspec()`：spec 没写 permutation，就把全部排列都跑一遍（`src/test/isolation/isolationtester.c:run_testspec`）：

```c
/* src/test/isolation/isolationtester.c:389-400 */
/*
 * Run the permutations specified in the spec, or all if none were
 * explicitly specified.
 */
static void
run_testspec(TestSpec *testspec)
{
	if (testspec->permutations)
		run_named_permutations(testspec);
	else
		run_all_permutations(testspec);
}
```

这个默认是有代价的：步进多几个，全排列的组合数就指数涨。所以既有 spec 大多显式写出关心的排列，132 份 spec 里挑样板远比从零写快。

### 怎么挂载

挂载入口在 `src/test/isolation/Makefile:check` 的 `check` 目标，编排表是 `isolation_schedule`，132 份 spec 各占一行，`test: deadlock-simple` 也在其中：

```make
# src/test/isolation/Makefile:61-65
installcheck: all
	$(pg_isolation_regress_installcheck) --schedule=$(srcdir)/isolation_schedule

check: all
	$(pg_isolation_regress_check) --schedule=$(srcdir)/isolation_schedule
```

isolationtester 与 regress 不是两套驱动。`pg_isolation_regress` 链接的就是 regress 编译出的同一个 `pg_regress.o`，只换掉 main：

```make
# src/test/isolation/Makefile:34-38
submake-regress:
	$(MAKE) -C $(top_builddir)/src/test/regress pg_regress.o

pg_regress.o: | submake-regress
	rm -f $@ && $(LN_S) $(top_builddir)/src/test/regress/pg_regress.o .
```

`pg_regress.h:regression_main` 声明的 `regression_main()` 收三个钩子——init、start_test、postfunc。

`src/test/regress/pg_regress_main.c:main` 的 main() 传进 psql 版钩子，`src/test/isolation/isolation_main.c:isolation_start_test` 传进 isolation 自己的 start_test。

一套驱动框架、两种用例格式。这就是为什么两套引擎的临时实例、编排表语义与证据目录长得一样：isolation 的 check 产物落在 `tmp_check_iso/` 与 `output_iso/`，名字在上一节那段 `pg_regress_clean_files` 里并排出现。

编排器驱动一条排列时，要判断「某个会话是不是被挡住了」。它不猜，问服务器：在控制连接上 prepare 一条查询，把所有会话的后端 PID 塞进数组参数（`src/test/isolation/isolationtester.c:main`）：

```c
/* src/test/isolation/isolationtester.c:220-229 */
	initPQExpBuffer(&wait_query);
	appendPQExpBufferStr(&wait_query,
						 "SELECT pg_catalog.pg_isolation_test_session_is_blocked($1, '{");
	/* The spec syntax requires at least one session; assume that here. */
	appendPQExpBufferStr(&wait_query, conns[1].backend_pid_str);
	for (i = 2; i < nconns; i++)
		appendPQExpBuffer(&wait_query, ",%s", conns[i].backend_pid_str);
	appendPQExpBufferStr(&wait_query, "}')");

	res = PQprepare(conns[0].conn, PREP_WAITING, wait_query.data, 0, NULL);
```

被查询的函数住在 `src/backend/utils/adt/waitfuncs.c:pg_isolation_test_session_is_blocked`，文件头的注释说得很直白——它是给 isolationtester 用的支撑函数，不对外公开：

```c
/* src/backend/utils/adt/waitfuncs.c:26-39 */
/*
 * pg_isolation_test_session_is_blocked - support function for isolationtester
 *
 * Check if specified PID is blocked by any of the PIDs listed in the second
 * argument.  Currently, this looks for blocking caused by waiting for
 * injection points, heavyweight locks, or safe snapshots.  We ignore blockage
 * caused by PIDs not directly under the isolationtester's control, eg
 * autovacuum.
 *
 * This is an undocumented function intended for use by the isolation tester,
 * and may change in future releases as required for testing purposes.
 */
Datum
pg_isolation_test_session_is_blocked(PG_FUNCTION_ARGS)
```

一条排列从发出到收齐的过程见下图：步进以异步查询发给各会话，控制连接轮询阻塞查询，没被挡的先收输出，被挡的等其他会话的步进完成。

步进等待的上限默认 360 秒（`src/test/isolation/isolationtester.c:max_step_wait`），环境变量 `PG_TEST_TIMEOUT_DEFAULT` 设成 N 秒时取 2N 为上限（`src/test/isolation/isolationtester.c:main`）。

```mermaid
sequenceDiagram
    autonumber
    participant CT as 控制连接 conns[0]
    participant SV as 服务器
    participant S1 as 会话 s1
    participant S2 as 会话 s2

    CT->>SV: 执行 spec 的 setup SQL
    CT->>S1: 异步发送步进 a1
    CT->>S2: 异步发送步进 b1
    loop 还有步进未完成
        CT->>SV: pg_isolation_test_session_is_blocked(各会话 PID)
        SV-->>CT: 谁被挡、谁没被挡
        CT->>S1: 没被挡的步进收输出
    end
    CT->>CT: 本条排列收齐，进入下一条排列
```

### 边界在哪

两个边界要记住。其一，排列数是组合爆炸的：不写 permutation 就是全排列，步进一多整套 spec 跑不完，所以编排表里每份 spec 的耗时差异很大，写 spec 时要主动圈定关心的排列。

其二，阻塞判定的支撑函数是内核里「不对外公开」的接口，注释明说后续版本可能改。依赖它的测试都绑在这个内部接口上，借用之前先想清楚。

还有两个入口细节。isolationtester 的 `main()` 在 `main()`，解析完 spec 打印 `Parsed test spec with %d sessions`（`src/test/isolation/isolationtester.c:main`）。

会话名会拼进 application_name，方便把日志行对回 spec 里的会话（`src/test/isolation/isolationtester.c:main`）。

## TAP：工具与集群级行为的证明式输出

### 管什么

PG 的发布物不只是一个服务器二进制。initdb、pg_ctl、pg_dump、pg_basebackup、psql 各有命令行行为面；复制、备份、崩溃恢复要在多节点拓扑上才暴露。这类行为期望文件比对不上——断言式的 TAP 测试接手。

TAP 剧本是 Perl 脚本，底下压着集群管理库 PostgreSQL::Test::Cluster，脚本里只剩断言。`src/bin/pg_ctl/t/001_start_stop.pl` 的开头：

```perl
# src/bin/pg_ctl/t/001_start_stop.pl:4-19
use strict;
use warnings FATAL => 'all';

use PostgreSQL::Test::Cluster;
use PostgreSQL::Test::Utils;
use Test::More;

my $tempdir = PostgreSQL::Test::Utils::tempdir;
my $tempdir_short = PostgreSQL::Test::Utils::tempdir_short;

program_help_ok('pg_ctl');
program_version_ok('pg_ctl');
program_options_handling_ok('pg_ctl');

command_exit_is([ 'pg_ctl', 'start', '--pgdata' => "$tempdir/nonexistent" ],
	1, 'pg_ctl start with nonexistent directory');
```

前三个断言（help、版本、选项处理）是所有工具 TAP 的标配开场；接着这条断言「对不存在的数据目录 start 必须退出码 1」。每条断言向标准输出吐一行 ok 或 not ok，prove 汇总，退出码就是测试结果。

### 怎么挂载

挂载点在工具目录自己的 Makefile：`check` 目标展开成 prove（`src/bin/pg_ctl/Makefile:check`）：

```make
# src/bin/pg_ctl/Makefile:49-53
check:
	$(prove_check)

installcheck:
	$(prove_installcheck)
```

prove 的加载路径由全局定义给出，Perl 侧的库统一从 `src/test/perl` 拿：

```make
# src/Makefile.global.in:455-459
# There are common routines in src/test/perl, and some test suites have
# extra perl modules in their own directory.
PG_PROVE_FLAGS = -I $(top_srcdir)/src/test/perl/ -I $(srcdir)
# User-supplied prove flags such as --verbose can be provided in PROVE_FLAGS.
PROVE_FLAGS =
```

TAP 不是默认开启的。configure 时的 `--enable-tap-tests` 决定 `enable_tap_tests` 的值（`src/Makefile.global.in`），条件块之外留了一句提示当 fallback（`src/Makefile.global.in`）：

```make
# src/Makefile.global.in:492-509
define prove_check
echo "# +++ tap check in $(subdir) +++" && \
rm -rf '$(CURDIR)'/tmp_check && \
$(MKDIR_P) '$(CURDIR)'/tmp_check && \
cd $(srcdir) && \
   TESTLOGDIR='$(CURDIR)/tmp_check/log' \
   TESTDATADIR='$(CURDIR)/tmp_check' \
   $(with_temp_install) \
   PGPORT='6$(DEF_PGPORT)' top_builddir='$(CURDIR)/$(top_builddir)' \
   PG_REGRESS='$(CURDIR)/$(top_builddir)/src/test/regress/pg_regress' \
   share_contrib_dir='$(abs_top_builddir)/tmp_install$(datadir)/$(datamoduledir)' \
   $(PROVE) $(PG_PROVE_FLAGS) $(PROVE_FLAGS) $(if $(PROVE_TESTS),$(PROVE_TESTS),t/*.pl)
endef

else
prove_installcheck = @echo "TAP tests not enabled. Try configuring with --enable-tap-tests"
prove_check = $(prove_installcheck)
endif
```

`prove_check` 与 `prove_installcheck` 的差别在临时实例：前者带 `$(with_temp_install)`，剧本自己 initdb 出节点；后者对着已安装的实例跑，只把 `PG_REGRESS` 指向树里的 pg_regress。

两条路径里 pg_regress 都在场：Cluster 起每个节点时调它做 `--config-auth`（`src/test/perl/PostgreSQL/Test/Cluster.pm:init`），四套引擎在这里接上。

底下那层库分两半。Utils.pm 管临时目录、日志、文件读写这类杂务，Perl 侧唯一允许的非核心模块是 `IPC::Run`（`src/test/perl/PostgreSQL/Test/Utils.pm`），进程编排全走它。

Cluster.pm 管节点生命周期：`init` 从 initdb 到配置改写一手包办（`src/test/perl/PostgreSQL/Test/Cluster.pm:init`），`start` 与 `stop`，`psql` 断言在 `src/test/perl/PostgreSQL/Test/Cluster.pm:psql`。

多节点剧本拿它起主备拓扑，`src/test/recovery/t/019_replslot_limit.pl` 引入 Cluster 之后，往下就是一个主节点加若干备节点的复制槽限额测试。整条挂载链见下图：

```mermaid
flowchart LR
  CFG["configure<br/>--enable-tap-tests"] --> MK["check 目标<br/>src/bin/*/Makefile"]
  MK --> PV["prove<br/>PG_PROVE_FLAGS"]
  PV --> PL["t/*.pl 剧本"]
  PL --> CL["PostgreSQL::Test::Cluster<br/>init / start / psql"]
  CL --> N1["initdb 出主节点"]
  CL --> N2["起备节点与拓扑"]
  PL --> OK["ok / not ok<br/>prove 汇总退出码"]
```

### 边界在哪

TAP 的边界在两头。断言形态上，它比「事情有没有发生」：退出码、文件内容、日志行、节点间复制延迟，都化成 ok / not ok；不比逐字节输出，所以适合行为面宽但输出不稳定的对象。

环境上，它要多一层依赖：Perl 加 prove，外加 IPC::Run 这一个非核心模块。没开 `--enable-tap-tests` 时所有 TAP 目标退化成上面那句提示——CI 里「TAP 没跑」往往不是失败，是被这句话代替了。

## test modules：给前三套递钩子的内核设施

### 管什么

test modules 不是第四种测试类型。它是一批「只为测试而活」的扩展，把正常流程走不到的内核路径做成可加载模块。`src/test/modules/README` 开头把这事说得毫不含糊：

```text
/* src/test/modules/README:4-20 */
src/test/modules contains PostgreSQL extensions that are primarily or entirely
intended for testing PostgreSQL and/or to serve as example code. The extensions
here aren't intended to be installed in a production server and aren't suitable
for "real work".

Furthermore, while you can do "make install" and "make installcheck" in
this directory or its children, it is NOT ADVISABLE to do so with a server
containing valuable data.  Some of these tests may have undesirable
side-effects on roles or other global objects within the tested server.
"make installcheck-world" at the top level does not recurse into this
directory.

Most extensions have their own pg_regress tests or isolationtester specs. Some
are also used by tests elsewhere in the tree.

If you're adding new hooks or other functionality exposed as C-level API this
is where to add the tests for it.
```

末段是给贡献者的指引：给内核加新钩子或 C 级接口，配套测试就放这里。

### 怎么挂载

模块的挂载分两半。构建侧，46 个目录全在 `src/test/modules` 下，与普通扩展一样带 control 文件与构建定义；使用侧，它们被前三套引擎的用例 `CREATE EXTENSION` 进来。injection_points 的控制文件只有四行：

```text
/* src/test/modules/injection_points/injection_points.control:1-4 */
comment = 'Test code for injection points'
default_version = '1.0'
module_pathname = '$libdir/injection_points'
relocatable = true
```

这一个模块三种引擎都用上了：`sql/` 下五个回归用例、`specs/` 下九份隔离剧本、`t/` 下一个 TAP 剧本。以它的回归用例为例，开头先把钩子装上：

```sql
/* src/test/modules/injection_points/sql/injection_points.sql:1-10 */
CREATE EXTENSION injection_points;

\getenv libdir PG_LIBDIR
\getenv dlsuffix PG_DLSUFFIX
\set regresslib :libdir '/regress' :dlsuffix

CREATE FUNCTION wait_pid(int)
  RETURNS void
  AS :'regresslib'
  LANGUAGE C STRICT;
```

几个代表性模块的模块入口（`PG_MODULE_MAGIC`）在各自主文件里：注入点设施在 `src/test/modules/injection_points/injection_points.c:INJ_MAX_WAIT`，PG 18 新增的 AIO 测试替身在 `src/test/modules/test_aio/test_aio.c:InjIoErrorState`。

另两个常被引用的：自定义资源管理器在 `src/test/modules/test_custom_rmgrs/test_custom_rmgrs.c:xl_testcustomrmgrs_message`，DDL 依赖反解析在 `src/test/modules/test_ddl_deparse/test_ddl_deparse.c`。

特殊规则在递归里。`src/test/Makefile` 把 modules 从 installcheck 与 install 的递归里滤掉了：

```make
# src/test/Makefile:36-44
# We want to recurse to all subdirs for all standard targets, except that
# installcheck and install should not recurse into the subdirectory "modules".

recurse_alldirs_targets := $(filter-out installcheck install, $(standard_targets))
installable_dirs := $(filter-out modules, $(SUBDIRS))

$(call recurse,$(recurse_alldirs_targets))
$(call recurse,installcheck, $(installable_dirs))
$(call recurse,install, $(installable_dirs))
```

原因写在 README 里：这些模块对装有真数据的实例可能有副作用（动角色、动全局对象），所以 `installcheck-world` 不进这个目录。`check` 仍会递归——临时实例跑完即弃，副作用无所谓。

### 边界在哪

用模块的代价，是把测试绑在一个内部接口上。钩子选错了，上游一改签名，测试先红。注入点机制的完整讲解在 L16（链接见文末），这里只提醒：先找现成钩子，找不到再评估要不要新加一个。

## 选型速查表：把三问落到一套引擎上

| 动了什么 | 用哪套 | 样板从哪抄 |
| --- | --- | --- |
| 一条语句的输出、错误信息、NOTICE | regress：新建 `.sql` 与同名 `.out`，在编排表挂一行 | 同类行为的既有用例（类型、索引、权限各自成组） |
| 并发交错下的行为：锁等待、死锁、可见性 | isolationtester：写 spec，在 `src/test/isolation/isolation_schedule` 挂一行 | `src/test/isolation/specs/` 里找同类，死锁看 deadlock 系列 |
| 工具的 CLI 行为：参数、退出码、help | `src/bin/*/t/` 下的 TAP | `src/bin/pg_ctl/t/001_start_stop.pl` 这类工具自测 |
| 多节点行为：复制、备份、时间线、恢复 | recovery 与 subscription 的 TAP | `src/test/recovery/t/019_replslot_limit.pl` 这类多节点剧本 |
| 需要触碰正常流程走不到的内核路径 | test modules 的设施，配上面几套里的任意一套 | 注入点的既有测试 |

三条判据，按顺序问下来：

1. 这个行为需要几个会话同时存在？一个会话就归 regress，两个以上先看 isolationtester，再看 TAP 的集群。
2. 它要断言的是「输出长什么样」还是「事情有没有发生」？前者归 regress，后者归 TAP 与 isolationtester。
3. 它需要碰内核内部状态吗？需要，就先找 test modules 里现成的钩子，再决定挂在哪套引擎下面。

三问问完，引擎基本就定了。真正要动脑的是第三问：钩子选错了，测试会绑死在一个并不稳定的内部接口上。

## 接着往哪读

选定引擎之后，往里走一层的是 [pg_regress：一条 SQL 的期望比对链路](../pg-regress-expected-diff-chain/index.md)：它讲的就是本文那张分工图里 regress 那条线——从建临时实例到 diff 落盘的完整驱动链路，以及失败证据该怎么读。

同系列另外三篇，对应其余三条线：

- 并发剧本：[isolationtester：一份死锁剧本的解剖](../isolationtester-deadlock-spec-anatomy/index.md)；
- 工具与多节点：[TAP 与 PostgreSQL::Test：从一个六十行的文件读起](../tap-cluster-node-testing/index.md)；
- 内核钩子：[test modules：测试自用的内核设施](../testing-modules-facilities/index.md)；
- 选型表落到一个真实需求上：[实战：给一个逻辑复制需求配测试](../logical-replication-test-walkthrough/index.md)。

往前的地基是 L01 的[编译调试与代码布局](../../L01-main/learning-path/01-build-and-codebase.md)，注入点机制的完整讲解在 L16 的[注入点与调试工具](../../L16-utils/learning-path/25-injection-points-and-debugging.md)。
