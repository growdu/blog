---
description: "跟着一次 make check 从入口走到 diff 落盘：临时实例怎么把输出环境钉死、parallel_schedule 怎么编排、期望文件怎么被逐字节比对、失败后三样证据怎么读，以及补一个新用例的完整流程。"
tldr: "pg_regress 的一切设计都服务「逐字节可比」：临时实例把区域、时区、字节序输出全部固定，编排表按依赖分组并发跑用例，比对先对候选期望逐个试 diff 挑最小差异再落一份 pretty diff。失败看三样证据：results 输出、regression.diffs、postmaster 日志。"
difficulty: 2
---

# pg_regress：一条 SQL 的期望比对链路

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。沿一次 `make check` 的执行路径拆 pg_regress：入口与角色、临时实例的输出稳定化、编排表语义、候选期望的比对算法、失败证据三件套，附补一个新用例的动手清单。PostgreSQL 18（REL_18_7）为基准，行号锚点核于本机源码树（2026-12-22 修订：开头换成 diff 文件长什么样——期望文件就是一段 SQL 加它被允许产生的完整输出；长段拆短，补 psql 调用、候选期望挑选、临时实例设置等源码证据与一张链路图；结尾换成补新用例的操作清单） | 2026-12-22 |
| growdu | 2026-12-23 重写至深稿基准：开头从一段构造的失败 diff 起手倒推整条链路，章节按链路环节重排；补齐临时实例启动全段（temp-install 与 tmp_install、initdb 模板拷贝、postgresql.conf 追加、端口推导与试位）、编排表分组与分波调度、输出捕获与文件查找顺序、备选期望挑选与 pretty diff 生成、TAP 状态行与退出码五段源码证据；新增五张 mermaid（含端到端比对时序图） | 2026-12-23 |

> 本文是「测试框架与回归验证」系列 L22.1 的正文。起步文[《测试引擎版图》](../testing-engine-map/index.md)给过四套引擎的全景；这一篇把 regress 这一套从黑盒拆开——从 `make check` 敲下到 diff 落盘，每一站发生了什么。

改了一处报错提示的文案，`make check` 跑完，红了。`src/test/regress/regression.diffs` 的末尾多出一块，长下面这样——路径与时戳做了删减，改动本身是构造的示意：

```diff
diff -U3 .../src/test/regress/expected/delete.out .../src/test/regress/results/delete.out
--- .../src/test/regress/expected/delete.out
+++ .../src/test/regress/results/delete.out
@@ -14,7 +14,7 @@
 ERROR:  invalid reference to FROM-clause entry for table "delete_test"
 LINE 1: DELETE FROM delete_test dt WHERE delete_test.a > 25;
                                          ^
-HINT:  Perhaps you meant to reference the table alias "dt".
+HINT:  Perhaps you meant to reference the table alias "dt" instead.
 SELECT id, a, char_length(b) FROM delete_test;
  id | a  | char_length
 ----+----+-------------
```

`-` 开头的行来自第一份文件，`+` 开头的来自第二份：期望里的 HINT 是 `Perhaps you meant to reference the table alias "dt"`，实际输出多了 instead，差异就这一处。被改动的文案，正对着 `src/test/regress/expected/delete.out` 里那个「带了别名却引用原表名」的错误。

这份 diff 的两份原料值得一一认脸。期望文件的开头是这样的：

```text
/* src/test/regress/expected/delete.out:1-18 */
CREATE TABLE delete_test (
    id SERIAL PRIMARY KEY,
    a INT,
    b text
);
INSERT INTO delete_test (a) VALUES (10);
INSERT INTO delete_test (a, b) VALUES (50, repeat('x', 10000));
INSERT INTO delete_test (a) VALUES (100);
-- allow an alias to be specified for DELETE's target table
DELETE FROM delete_test AS dt WHERE dt.a > 75;
-- if an alias is specified, don't allow the original table name
-- to be referenced
DELETE FROM delete_test dt WHERE delete_test.a > 25;
ERROR:  invalid reference to FROM-clause entry for table "delete_test"
LINE 1: DELETE FROM delete_test dt WHERE delete_test.a > 25;
                                         ^
HINT:  Perhaps you meant to reference the table alias "dt".
SELECT id, a, char_length(b) FROM delete_test;
```

对应的 SQL 在 `src/test/regress/sql/delete.sql`：

```sql
# src/test/regress/sql/delete.sql:11-16
-- allow an alias to be specified for DELETE's target table
DELETE FROM delete_test AS dt WHERE dt.a > 75;

-- if an alias is specified, don't allow the original table name
-- to be referenced
DELETE FROM delete_test dt WHERE delete_test.a > 25;
```

两份放一起看，期望文件的结构就清楚了：先是这段 SQL 的逐行回显，再是它被允许产生的东西——结果集、错误正文、`^` 指针、HINT，一样不缺。它不是关键结果的快照，而是这段 SQL 的完整规格。

这份取舍是成对给的：逐字节比对换来「规格即文件」，代价是任何合法变化都会红。PG 选了前者，代价用平台变体表和临时实例里固定下来的环境来摊。

最值得读的其实是 diff 的头一行。它不是 diff 程序打的，是 pg_regress 自己写进 `regression.diffs` 的（`src/test/regress/pg_regress.c:results_differ`）：`diff -U3` 后面跟着的，正是这次比对实际用的期望文件与实际输出文件。读失败报告先读头行——它告诉你 pg_regress 替你挑了哪份期望。

从这一行倒推，链路全在后面：这份 diff 由谁、在哪一步、用什么命令生成；实际输出怎么收上来的；SQL 在哪台实例上跑的；实例又是谁起的。倒推链反过来读，就是本篇的章节序：

```mermaid
flowchart LR
  A["diff 头行<br/>期望文件名"] --> B["results_differ<br/>候选挑选 + pretty diff"]
  B --> C["run_schedule<br/>跑完一组逐个比对"]
  C --> D["results/delete.out<br/>psql 的 stdout+stderr"]
  D --> E["psql -X -a<br/>临时实例上的 regression 库"]
  E --> F["make check<br/>GNUmakefile:97"]
```

本篇按正向链路拆五个环节：临时实例怎么起、编排表怎么调度、用例怎么跑、期望怎么比对、结果怎么汇总。每一环贴源码，链路的终点回到开头那份 diff。

## 一、临时实例怎么起：从 make check 到第一个连接

入口是 `src/test/regress/GNUmakefile:check` 的 `check` 目标，依赖 `all`——先把 pg_regress 二进制编出来，再调它跑编排表：

```make
# src/test/regress/GNUmakefile:94-98
REGRESS_OPTS = --dlpath=. --max-concurrent-tests=20 \
	$(EXTRA_REGRESS_OPTS)

check: all
	$(pg_regress_check) $(REGRESS_OPTS) --schedule=$(srcdir)/parallel_schedule $(MAXCONNOPT) $(EXTRA_TESTS)
```

`pg_regress_check` 的定义在 `src/Makefile.global.in`；`check` 还挂着一个所有测试目录共用的前置 `temp-install`：

```make
# src/Makefile.global.in:434-443
temp-install: | submake-generated-headers
ifndef NO_TEMP_INSTALL
ifneq ($(abs_top_builddir),)
ifeq ($(MAKELEVEL),0)
	rm -rf '$(abs_top_builddir)'/tmp_install
	$(MKDIR_P) '$(abs_top_builddir)'/tmp_install/log
	$(MAKE) -C '$(top_builddir)' DESTDIR='$(abs_top_builddir)'/tmp_install install >'$(abs_top_builddir)'/tmp_install/log/install.log 2>&1
	$(MAKE) -j1 $(if $(CHECKPREP_TOP),-C $(CHECKPREP_TOP),) checkprep >>'$(abs_top_builddir)'/tmp_install/log/install.log 2>&1

	$(with_temp_install) initdb --auth trust --no-sync --no-instructions --lc-messages=C --no-clean '$(abs_top_builddir)'/tmp_install/initdb-template >>'$(abs_top_builddir)'/tmp_install/log/initdb-template.log 2>&1
```

这一步先 `make install` 到 `tmp_install`——一棵临时的安装树，再对它 initdb 出一个 `initdb-template`。这次 initdb 每轮 `make check` 只做一次，后面的测试都复用这份模板。

pg_regress 拿到的参数也在这层拼好：

```make
# src/Makefile.global.in:705-713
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

三个参数定下测试的全部位置。`--temp-instance=./tmp_check` 声明要临时实例；`--inputdir=$(srcdir)` 指回源码树，`sql/` 与 `expected/` 从这里找。

`--bindir=` 留空有讲究——`with_temp_install` 已把 `tmp_install` 的 bin 目录放到 PATH 最前，psql、initdb 都从临时安装树里拿，系统装的旧版本混不进来。

进程侧，入口 `regression_main()`（`src/test/regress/pg_regress.h:regression_main`）在解析完参数后先建实例。环境里带 `INITDB_TEMPLATE` 时（`make check` 总是带），可以直接拷模板；否则现场 initdb：

```c
// src/test/regress/pg_regress.c:2334-2359
	initdb_template_dir = getenv("INITDB_TEMPLATE");
	if (initdb_template_dir == NULL || nolocale || debug || initdb_extra_opts_env)
	{
		note("initializing database system by running initdb");

		appendStringInfo(&cmd,
						 "\"%s%sinitdb\" -D \"%s/data\" --no-clean --no-sync",
						 bindir ? bindir : "",
						 bindir ? "/" : "",
						 temp_instance);
		if (debug)
			appendStringInfoString(&cmd, " --debug");
		if (nolocale)
			appendStringInfoString(&cmd, " --no-locale");
		if (initdb_extra_opts_env)
			appendStringInfo(&cmd, " %s", initdb_extra_opts_env);
		appendStringInfo(&cmd, " > \"%s/log/initdb.log\" 2>&1", outputdir);
		fflush(NULL);
		if (system(cmd.data))
		{
			bail("initdb failed\n"
				 "# Examine \"%s/log/initdb.log\" for the reason.\n"
				 "# Command was: %s",
				 outputdir, cmd.data);
		}
	}
```

`--no-clean` 与 `--no-sync` 都是省时间的——清理与 fsync 对一次性实例没有意义。带 `--no-locale`、`--debug` 这类会改变实例形态的参数时退回现场 initdb（分支条件在 `src/test/regress/pg_regress.c:regression_main`）；纯拷贝走 `cp -RPp`。

initdb 失败时 bail 消息直接把 `log/initdb.log` 的路径指给你。失败证据要指路，是这个程序从头到尾的习惯。

实例起来之前，pg_regress 先往生成的 `postgresql.conf` 里追加一组配置：

```c
// src/test/regress/pg_regress.c:2397-2408
	snprintf(buf, sizeof(buf), "%s/data/postgresql.conf", temp_instance);
	pg_conf = fopen(buf, "a");
	if (pg_conf == NULL)
		bail("could not open \"%s\" for adding extra config: %m", buf);

	fputs("\n# Configuration added by pg_regress\n\n", pg_conf);
	fputs("log_autovacuum_min_duration = 0\n", pg_conf);
	fputs("log_checkpoints = on\n", pg_conf);
	fputs("log_line_prefix = '%m %b[%p] %q%a '\n", pg_conf);
	fputs("log_lock_waits = on\n", pg_conf);
	fputs("log_temp_files = 128kB\n", pg_conf);
	fputs("max_prepared_transactions = 2\n", pg_conf);
```

六项里五项在扩日志记录面：锁等待、checkpoint、autovacuum、临时文件全记下来，`log_line_prefix` 带上时间与应用名——为的是 postmaster 日志里每条记录都能归到具体用例。

`max_prepared_transactions = 2` 是给 `prepared_xacts` 用例开的功能开关。用例需要额外配置时，`--temp-config` 指的文件会在其后追加（`pg_regress.c:regression_main`）。

端口不用人挑。没指定 `--port` 时由版本号推导（`src/test/regress/pg_regress.c:regression_main`）：`0xC000 | (PG_VERSION_NUM & 0x3FFF)`——本树 18.7 算出来是 65319，落在私有端口段 49152-65535。

被占用就逐个加一重试：`PQpingParams` 探测，最多试 16 次（`src/test/regress/pg_regress.c:regression_main`）。

Unix socket 更干脆——sockdir 用 `mkdtemp` 在 `/tmp/pg_regress-XXXXXX` 现造一个 0700 的目录（`pg_regress.c:make_temp_sockdir`），别的 OS 用户连不进来，trust 认证就够用了。

然后起 postmaster：

```c
// src/test/regress/pg_regress.c:2484-2493
	snprintf(buf, sizeof(buf),
			 "\"%s%spostgres\" -D \"%s/data\" -F%s "
			 "-c \"listen_addresses=%s\" -k \"%s\" "
			 "> \"%s/log/postmaster.log\" 2>&1",
			 bindir ? bindir : "",
			 bindir ? "/" : "",
			 temp_instance, debug ? " -d 5" : "",
			 hostname ? hostname : "", sockdir ? sockdir : "",
			 outputdir);
	postmaster_pid = spawn_process(buf);
```

`-F` 关掉 fsync，一次性实例不值得等磁盘。服务端日志从这一刻起定向到 `log/postmaster.log`——用例还没跑，这份日志文件已经就位。

实例只是运行环境，输出环境还要另钉三层。第一层在进程环境里。`initialize_environment()`（`src/test/regress/pg_regress.c:initialize_environment`）把报错文案、时区、日期格式先定死：

```c
// src/test/regress/pg_regress.c:770-786
	unsetenv("LANGUAGE");
	unsetenv("LC_ALL");
	setenv("LC_MESSAGES", "C", 1);

	/*
	 * Set encoding as requested
	 */
	if (encoding)
		setenv("PGCLIENTENCODING", encoding, 1);
	else
		unsetenv("PGCLIENTENCODING");

	/*
	 * Set timezone and datestyle for datetime-related tests
	 */
	setenv("PGTZ", "America/Los_Angeles", 1);
	setenv("PGDATESTYLE", "Postgres, MDY", 1);
```

注释把动机点破了：不设 `LC_MESSAGES=C`，psql 会输出翻译过的消息，然后产生 diff。同一处还有 `intervalstyle=postgres_verbose` 追加进 `PGOPTIONS`（`pg_regress.c:initialize_environment`）。

另有一长串 `unsetenv` 清掉 `PGUSER`、`PGPASSWORD`、`PGSERVICE` 等本机变量（`pg_regress.c:initialize_environment`）——你 shell 里攒下的连接偏好，一个都不许带进来。

第二层在数据库里。测试库建好的同时，六项设置一次写死：

```c
// src/test/regress/pg_regress.c:1969-1982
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

消息、货币、数字、时间四种 locale，加 bytea 的输出形式，加时区缩写表；再加 `TEMPLATE=template0`，保证测试库里没有本机安装留下的杂物。

这些命令由 `psql_add_command` 拼成一次 psql 调用的多个 `-c`（`pg_regress.c:psql_add_command`），一次连库全做完。期望文件里 `Mon` 还是 `周一`、`1.5` 还是 `1,5`，都能追到上面几行。

第三层在用例自己身上。编排表第一行是 `test: test_setup`，这个用例先把自己依赖的前提钉住：

```sql
# src/test/regress/sql/test_setup.sql:12-18
--
-- synchronous_commit=off delays when hint bits may be set. Some plans change
-- depending on the number of all-visible pages, which in turn can be
-- influenced by the delayed hint bits. Force synchronous_commit=on to avoid
-- that source of variability.
--
SET synchronous_commit = on;
```

注释说清了因果：synchronous_commit 关着时 hint bits 落盘时机不定，all-visible 页数跟着变，计划就变。三层钉法至此齐了——进程环境、数据库设置、用例自身的前提，逐字节比对敢拿全量回显当期望，靠的就是这些前置。

```mermaid
flowchart TB
  A["make check<br/>GNUmakefile:97"] --> B["temp-install<br/>tmp_install 树 + initdb 模板"]
  B --> C["pg_regress<br/>--temp-instance=./tmp_check"]
  C --> D{"INITDB_TEMPLATE<br/>在吗"}
  D -->|"在"| E["拷贝模板<br/>cp -RPp"]
  D -->|"不在"| F["initdb --no-clean --no-sync"]
  E --> G["conf 追加六项<br/>端口推导 65319"]
  F --> G
  G --> H["spawn postgres<br/>log/postmaster.log"]
```

## 二、编排表怎么调度：parallel_schedule 的分组语义

编排表是纯文本，头部注释立了规矩：

```make
# src/test/regress/parallel_schedule:1-17
# ----------
# src/test/regress/parallel_schedule
#
# Most test scripts can be run after running just test_setup and possibly
# create_index.  Exceptions to this rule are documented below.
#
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

两条规矩：多数用例只依赖 test_setup（有些还要 create_index）；一组不超过二十个测试，控制连接数。数一数第一行，正好二十个名字，按这个上限排的。`test: test_setup` 单独成行，它是后面所有组的公共前置，必须先跑完。

解析器对格式要求极严：

```c
// src/test/regress/pg_regress.c:1683-1691
		if (scbuf[0] == '\0' || scbuf[0] == '#')
			continue;
		if (strncmp(scbuf, "test: ", 6) == 0)
			test = scbuf + 6;
		else
		{
			bail("syntax error in schedule file \"%s\" line %d: %s",
				 schedule, line_num, scbuf);
		}
```

只认空行、`#` 注释和 `test: ` 前缀，其他直接 bail。所谓分组没有语法，就是排版：一行 `test:` 后面的名字构成一组，行与行之间串行，行内并发。

行内怎么跑看三个分支。`num_tests == 1` 时起完立刻等、跑完立刻比对；没限连接时整组同时起、一次 wait（`pg_regress.c:run_schedule`）。限了 `--max-connections` 就分波：

```c
// src/test/regress/pg_regress.c:1745-1766
	else if (max_connections > 0 && max_connections < num_tests)
	{
		int			oldest = 0;

		note_detail("parallel group (%d tests, in groups of %d): ",
					num_tests, max_connections);
		for (i = 0; i < num_tests; i++)
		{
			if (i - oldest >= max_connections)
			{
				wait_for_tests(pids + oldest, statuses + oldest,
							   stoptimes + oldest,
							   tests + oldest, i - oldest);
				oldest = i;
			}
			pids[i] = (startfunc) (tests[i], &resultfiles[i], &expectfiles[i], &tags[i]);
			INSTR_TIME_SET_CURRENT(starttimes[i]);
		}
		wait_for_tests(pids + oldest, statuses + oldest,
					   stoptimes + oldest,
					   tests + oldest, i - oldest);
		note_end();
```

波满就 wait 一批，批跑完再起下一批，日志里 `in groups of %d` 说的就是这件事。一行能塞的名字有硬上限：`MAX_PARALLEL_TESTS` 一百个（`pg_regress.c:MAX_PARALLEL_TESTS`），超了 bail。

`REGRESS_OPTS` 里的 `--max-concurrent-tests=20` 是另一条硬约束——某一行超过声明的上限就直接拒绝跑（`pg_regress.c:run_schedule`）。编排表头部那句「一组不超过二十个」由此有了机器语义。

依赖关系不进机器，进注释。`sanity_check` 独占一行：

```make
# src/test/regress/parallel_schedule:53-57
# ----------
# sanity_check does a vacuum, affecting the sort order of SELECT *
# results. So it should not run parallel to other tests.
# ----------
test: sanity_check
```

理由写在注释里：它做 VACUUM，会改变 `SELECT *` 的输出顺序。同类约束到处都是——temp 用例会重连、瞬时占两个连接，那一组被点名最多 19 个（parallel_schedule:112-118）。编排表没有依赖图，行序即依赖序，谁依赖谁靠写注释的人记着。

不走编排表的单文件模式从 `check-tests` 进：

```make
# src/test/regress/GNUmakefile:100-104
check-tests: all | temp-install
	$(pg_regress_check) $(REGRESS_OPTS) $(MAXCONNOPT) $(TESTS) $(EXTRA_TESTS)

installcheck: all
	$(pg_regress_installcheck) $(REGRESS_OPTS) --schedule=$(srcdir)/parallel_schedule --max-connections=1 $(EXTRA_TESTS)
```

`make check-tests TESTS="foo"` 把名字交给 pg_regress 当位置参数，剩下的实参都进了 `extra_tests` 链表（`pg_regress.c:regression_main`）。`installcheck` 则反过来强制串行：对已有实例跑，`--max-connections=1`——挤着并发跑别人的实例，环境噪音会把结果搅浑。

两条路殊途同归：

```c
// src/test/regress/pg_regress.c:2604-2615
	/*
	 * Ready to run the tests
	 */
	for (sl = schedulelist; sl != NULL; sl = sl->next)
	{
		run_schedule(sl->str, startfunc, postfunc);
	}

	for (sl = extra_tests; sl != NULL; sl = sl->next)
	{
		run_single_test(sl->str, startfunc, postfunc);
	}
```

`run_schedule` 与 `run_single_test`（`pg_regress.c:run_single_test`）共用同一个 startfunc 与同一个 `results_differ`。单跑一个用例与全量回归，比对逻辑一字不差，差异只在谁排的队。

```mermaid
flowchart TB
  A["读编排表一行<br/>test: a b c"] --> B{"num_tests"}
  B -->|"= 1"| C["起一个<br/>立即 wait<br/>立刻比对"]
  B -->|"> 1 且限连接"| D["分波<br/>wait 一批再起一批"]
  B -->|"> 1 未限"| E["全组并发<br/>一次 wait"]
  C --> F["逐用例<br/>results_differ"]
  D --> F
  E --> F
```

## 三、用例怎么跑：stdout 与 stderr 一起收进 results/

编排表里的一个名字，在 startfunc 里展开成三个路径：

```c
// src/test/regress/pg_regress_main.c:47-63
	snprintf(infile, sizeof(infile), "%s/sql/%s.sql",
			 outputdir, testname);
	if (!file_exists(infile))
		snprintf(infile, sizeof(infile), "%s/sql/%s.sql",
				 inputdir, testname);

	snprintf(outfile, sizeof(outfile), "%s/results/%s.out",
			 outputdir, testname);

	snprintf(expectfile, sizeof(expectfile), "%s/expected/%s.out",
			 expecteddir, testname);
	if (!file_exists(expectfile))
		snprintf(expectfile, sizeof(expectfile), "%s/expected/%s.out",
				 inputdir, testname);

	add_stringlist_item(resultfiles, outfile);
	add_stringlist_item(expectfiles, expectfile);
```

查找顺序都是 outputdir 在前、inputdir 在后：vpath 构建下源码树与构建树分离，两边都要找。源码注释还点了一个副产物——把改过的 `sql/foo.sql` 放进 outputdir，就能在树外覆盖同名用例。

用例本体是一条 shell 命令：

```c
// src/test/regress/pg_regress_main.c:70-81
	/*
	 * Use HIDE_TABLEAM to hide different AMs to allow to use regression tests
	 * against different AMs without unnecessary differences.
	 */
	appendStringInfo(&psql_cmd,
					 "\"%s%spsql\" -X -a -q -d \"%s\" %s < \"%s\" > \"%s\" 2>&1",
					 bindir ? bindir : "",
					 bindir ? "/" : "",
					 dblist->str,
					 "-v HIDE_TABLEAM=on -v HIDE_TOAST_COMPRESSION=on",
					 infile,
					 outfile);
```

开关逐个看：`-X` 不读 `~/.psqlrc`，本机配置进不来；`-a` 回显所有输入行——期望文件里那些 SQL 语句就是它打的，这是「期望文件即规格」的机制基础；`-q` 压掉提示性输出。

两个 `-v` 变量把表访问方法与 TOAST 压缩从输出里藏掉，块首注释写明动机：换一种堆叠实现不该带来不必要的差异。末尾 `> outfile 2>&1` 一把抓：stdout 与 stderr 进同一份 `results/<用例名>.out`，NOTICE、ERROR 与查询结果排在同一份文件里，顺序即真实顺序。

进程起法也省：

```c
// src/test/regress/pg_regress.c:1218-1240
	pid = fork();
	if (pid == -1)
	{
		bail("could not fork: %m");
	}
	if (pid == 0)
	{
		/*
		 * In child
		 *
		 * Instead of using system(), exec the shell directly, and tell it to
		 * "exec" the command too.  This saves two useless processes per
		 * parallel test case.
		 */
		char	   *cmdline2;

		cmdline2 = psprintf("exec %s", cmdline);
		execl(shellprog, shellprog, "-c", cmdline2, (char *) NULL);
		/* Not using the normal bail() here as we want _exit */
		bail_noatexit("could not exec \"%s\": %m", shellprog);
	}
	/* in parent */
	return pid;
```

fork 之后直接 exec shell，命令前缀 `exec`——注释算过账：每个并发用例省掉两个多余进程。库名 `regression` 在 `psql_init` 里定死（`pg_regress_main.c:psql_init`）；`PGAPPNAME` 设成 `pg_regress/<用例名>`，服务端日志里每条记录都能归到用例。

承接输出的文件在第一个用例开跑前就建好：

```c
// src/test/regress/pg_regress.c:1921-1945
	/* create outputdir directory if not present */
	if (!directory_exists(outputdir))
		make_directory(outputdir);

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

`open_result_files()`（`pg_regress.c:open_result_files`）造出三样：`regression.out`（运行状态的副本）、`regression.diffs`（差异汇总，先建为空）与 `results/` 目录。不管后面失败到什么程度，证据的存放位置先在。

这套驱动不是 regress 专用。startfunc 拿到的三张表（resultfiles / expectfiles / tags）按位对齐，允许一个用例名挂多份输出：

```c
// src/interfaces/ecpg/test/pg_regress_ecpg.c:198-208
	add_stringlist_item(resultfiles, outfile_stdout);
	add_stringlist_item(expectfiles, expectfile_stdout);
	add_stringlist_item(tags, "stdout");

	add_stringlist_item(resultfiles, outfile_stderr);
	add_stringlist_item(expectfiles, expectfile_stderr);
	add_stringlist_item(tags, "stderr");

	add_stringlist_item(resultfiles, outfile_source);
	add_stringlist_item(expectfiles, expectfile_source);
	add_stringlist_item(tags, "source");
```

ecpg 一个用例挂 stdout、stderr、翻译后源码三份输出，比对失败时 `diag("tag: %s", ...)` 告诉你红的是哪一份（`pg_regress.c:run_schedule`）。

isolationtester 的驱动 `pg_isolation_regress` 走得更远：它直接链接同一个 `pg_regress.o`，换的只是 startfunc（`src/test/isolation/Makefile:pg_isolation_regress`）——编排、比对、汇总三条链直接复用。

## 四、期望怎么比对：先挑平台期望，再挑最小差异

比对入口是 `results_differ`（`src/test/regress/pg_regress.c:results_differ`）。它先回答第一问：这个平台该用哪份期望。平台差异登记在 resultmap 里，一行一条：

```text
/* src/test/regress/resultmap:1-2 */
float4:out:.*-.*-cygwin.*=float4-misrounded-input.out
float4:out:.*-.*-mingw.*=float4-misrounded-input.out
```

每行三段：用例名、文件类型、平台正则，等号右边是变体文件名。正则匹配的对象是编译期钉进二进制的 `HOST_TUPLE`（`pg_regress.c:host_platform`），也就是 config.guess 的输出。整张表目前只有两行，都是 float4 的「错误舍入输入」变体。

匹配在 `load_resultmap()` 里做，注意链表是头插：

```c
// src/test/regress/pg_regress.c:675-684
		if (string_matches_pattern(host_platform, platform))
		{
			_resultmap *entry = pg_malloc(sizeof(_resultmap));

			entry->test = pg_strdup(buf);
			entry->type = pg_strdup(file_type);
			entry->resultfile = pg_strdup(expected);
			entry->next = resultmap;
			resultmap = entry;
		}
```

头插意味着同用例多条规则时后写的赢——源码注释说这是在模仿旧 shell 脚本的行为。接线点在 `initialize_environment()` 尾部（`pg_regress.c:initialize_environment`）：编排表还没读，平台期望已经定了。

第二问：实际输出与这份期望差多少。先跑一轮基础 diff：

```c
// src/test/regress/pg_regress.c:1438-1451
	/* Name to use for temporary diff file */
	snprintf(diff, sizeof(diff), "%s.diff", resultsfile);

	/* OK, run the diff */
	snprintf(cmd, sizeof(cmd),
			 "diff %s \"%s\" \"%s\" > \"%s\"",
			 basic_diff_opts, expectfile, resultsfile, diff);

	/* Is the diff file empty? */
	if (run_diff(cmd, diff) == 0)
	{
		unlink(diff);
		return false;
	}
```

临时 diff 文件就叫 `results/foo.diff`，紧跟在输出旁边，退出码 0 即通过、顺手删掉。非零才进入候选挑选——这一步比「拿 expected 比一下」多两层：

```c
// src/test/regress/pg_regress.c:1453-1490
	/* There may be secondary comparison files that match better */
	best_line_count = file_line_count(diff);
	strcpy(best_expect_file, expectfile);

	for (i = 0; i <= 9; i++)
	{
		char	   *alt_expectfile;

		alt_expectfile = get_alternative_expectfile(expectfile, i);
		if (!alt_expectfile)
			bail("Unable to check secondary comparison files: %m");

		if (!file_exists(alt_expectfile))
		{
			free(alt_expectfile);
			continue;
		}

		snprintf(cmd, sizeof(cmd),
				 "diff %s \"%s\" \"%s\" > \"%s\"",
				 basic_diff_opts, alt_expectfile, resultsfile, diff);

		if (run_diff(cmd, diff) == 0)
		{
			unlink(diff);
			free(alt_expectfile);
			return false;
		}

		l = file_line_count(diff);
		if (l < best_line_count)
		{
			/* This diff was a better match than the last one */
			best_line_count = l;
			strlcpy(best_expect_file, alt_expectfile, sizeof(best_expect_file));
		}
		free(alt_expectfile);
	}
```

`i` 从 0 数到 9，候选名由 `get_alternative_expectfile()` 生成——把最后一个点替换成 `_N`，`foo.out` 变 `foo_1.out` 到 `foo_9.out`（`pg_regress.c:get_alternative_expectfile`）。每份候选跑一遍 diff，谁产生的差异行数最少谁胜出；任何一份 diff 为空，立即通过。

resultmap 指了平台变体时还有一次兜底：canonical 的默认期望也试一遍，同样按行数参与竞选（`pg_regress.c:results_differ`）。三层挑选下来，`best_expect_file` 就是「离你的输出最近的那份期望」。

挑完之后，报告用的 diff 才登场。比对与报告是两套参数：

```c
// src/test/regress/pg_regress.c:63-69
#ifndef WIN32
const char *basic_diff_opts = "";
const char *pretty_diff_opts = "-U3";
#else
const char *basic_diff_opts = "--strip-trailing-cr";
const char *pretty_diff_opts = "--strip-trailing-cr -U3";
#endif
```

比对用空参数集——快，只要退出码；报告用 `-U3`——带三行上下文，给人看。Windows 两侧都加 `--strip-trailing-cr`，源码注释说是换行表示不一致的老问题。想换报告参数，环境变量 `PG_REGRESS_DIFF_OPTS` 在入口处覆盖（`pg_regress.c:regression_main`）。

开头那份 diff 的头一行，就是在这里写进文件的：

```c
// src/test/regress/pg_regress.c:1524-1538
	/* Write diff header */
	difffile = fopen(difffilename, "a");
	if (difffile)
	{
		fprintf(difffile,
				"diff %s %s %s\n",
				pretty_diff_opts, best_expect_file, resultsfile);
		fclose(difffile);
	}

	/* Run diff */
	snprintf(cmd, sizeof(cmd),
			 "diff %s \"%s\" \"%s\" >> \"%s\"",
			 pretty_diff_opts, best_expect_file, resultsfile, difffilename);
	run_diff(cmd, difffilename);
```

先追一行命令样式的头（最佳期望在这行露面），再把 `-U3` 的正文追加进去。`regression.diffs` 是逐失败用例追加的，一块记一次失败，块与块之间靠头行分隔。读失败报告的习惯从这里来：先扫每块的头行，确认 pg_regress 替你挑的期望是不是你以为的那份，再读正文。

```mermaid
flowchart TB
  A["results/foo.out<br/>实际输出"] --> B{"resultmap<br/>有平台变体?"}
  B -->|"有"| C["expected/foo_变体.out"]
  B -->|"无"| D["expected/foo.out"]
  C --> E["第一轮 diff<br/>退出码 0 即通过"]
  D --> E
  E -->|"有差异"| F["试 foo_1.out … foo_9.out<br/>比 diff 行数"]
  F --> G{"某个候选<br/>diff 为空?"}
  G -->|"是"| H["通过"]
  G -->|"否"| I["挑最小差异<br/>写头行 + 追加 pretty diff"]
  I --> J["test_status_failed"]
```

整条比对链串起来，参与者与先后顺序如下：

```mermaid
sequenceDiagram
    autonumber
    participant MK as make check
    participant PR as pg_regress
    participant PM as 临时实例 postmaster
    participant PS as psql（每用例一个）
    participant DF as diff 程序

    MK->>PR: temp-install 完成后带参启动
    PR->>PM: 拷贝或 initdb 模板、追加 conf、起库
    PR->>PM: create_database，六项 ALTER DATABASE SET
    PR->>PR: run_schedule 读 parallel_schedule
    PR->>PS: fork + exec psql -X -a -q，输入 sql/foo.sql
    PS->>PM: 连 regression 库逐句执行
    PS-->>PR: 退出，stdout+stderr 已落 results/foo.out
    PR->>DF: 基础 diff：平台变体与 foo_1..foo_9 逐个试
    DF-->>PR: 退出码与差异行数
    PR->>DF: diff -U3 最佳期望 results >> regression.diffs
    PR->>PR: test_status_ok / failed，累计 fail_count
    PR->>PR: 收尾 plan 与总结，有失败则 exit(1)
```

## 五、结果怎么汇总：状态行、失败清单与退出码

每个用例跑完立刻出一行状态，格式是 TAP：

```c
// src/test/regress/pg_regress.c:282-299
	int			testnumber = fail_count + success_count;

	/*
	 * Testnumbers are padded to 5 characters to ensure that testnames align
	 * vertically (assuming at most 9999 tests).  Testnames are prefixed with
	 * a leading character to indicate being run in parallel or not. A leading
	 * '+' indicates a parallel test, '-' indicates a single test.
	 */
	emit_tap_output(TEST_STATUS, "%sok %-5i%*s %c %-*s %8.0f ms",
					(ok ? "" : "not "),
					testnumber,
	/* If ok, indent with four spaces matching "not " */
					(ok ? (int) strlen("not ") : 0), "",
	/* Prefix a parallel test '+' and a single test with '-' */
					(parallel ? '+' : '-'),
	/* Testnames are padded to align runtimes */
					TESTNAME_WIDTH, testname,
					runtime);
```

`ok` 或 `not ok` 打头，序号补 5 位空格对齐，`+` 表示并发跑的、`-` 表示单跑的，末尾是毫秒数。对齐给人看，格式给 TAP 解析器看——注释交代了来龙去脉：meson 的解析器吃前导空格，所以两类测试都得有非空格前缀。

判定顺序有讲究：先看退出码，再看比对结果。

```c
// src/test/regress/pg_regress.c:1814-1829
			if (statuses[i] != 0)
			{
				test_status_failed(tests[i], INSTR_TIME_GET_MILLISEC(stoptimes[i]), (num_tests > 1));
				log_child_failure(statuses[i]);
			}
			else
			{
				if (differ)
				{
					test_status_failed(tests[i], INSTR_TIME_GET_MILLISEC(stoptimes[i]), (num_tests > 1));
				}
				else
				{
					test_status_ok(tests[i], INSTR_TIME_GET_MILLISEC(stoptimes[i]), (num_tests > 1));
				}
			}
```

psql 非零退出（连接断、进程炸）直接 failed 并补一条 diag 说明退出码；退出码为零才看 differ。两类失败从此分流：进程问题去 `postmaster.log` 找，输出问题去 `regression.diffs` 找。

失败的名字顺手攒进一个缓冲（`test_status_failed`，`pg_regress.c:test_status_failed`），全部跑完后一次性 diag——TAP 模式下诊断可能被 prove 折叠，摘要要单独保证可见。

收尾是一条直线：

```c
// src/test/regress/pg_regress.c:2620-2667
	if (temp_instance)
	{
		stop_postmaster();
	}

	/*
	 * If there were no errors, remove the temp instance immediately to
	 * conserve disk space.  (If there were errors, we leave the instance in
	 * place for possible manual investigation.)
	 */
	if (temp_instance && fail_count == 0)
	{
		if (!rmtree(temp_instance, true))
			diag("could not remove temp instance \"%s\"",
				 temp_instance);
	}

	/*
	 * Emit a TAP compliant Plan
	 */
	plan(fail_count + success_count);

	/*
	 * Emit nice-looking summary message
	 */
	if (fail_count == 0)
		note("All %d tests passed.", success_count);
	else
		diag("%d of %d tests failed.", fail_count, success_count + fail_count);

	if (file_size(difffilename) > 0)
	{
		diag("The differences that caused some tests to fail can be viewed in the file \"%s\".",
			 difffilename);
		diag("A copy of the test summary that you see above is saved in the file \"%s\".",
			 logfilename);
	}
	else
	{
		unlink(difffilename);
		unlink(logfilename);
	}

	fclose(logfile);
	logfile = NULL;

	if (fail_count != 0)
		exit(1);
```

停 postmaster；全绿才删临时实例——注释原话是省磁盘，红着就留在原地等人来查；然后打 TAP 的 `1..N` 计划行，报 `N of M tests failed`；最后按 `fail_count` 决定退出码。

有个容易漏看的细节：全绿时 `regression.diffs` 与 `regression.out` 会被 unlink（`pg_regress.c:regression_main`）——干净跑完不留报告文件，这两个文件在就说明有东西可看。`exit(1)` 顺着 make 一路传上去，CI 看到的就是这个数字。

## 六、失败证据怎么读

回到开头那份 diff，链路拆完，读失败的顺序也定了。三步：

1. **先归因**：读 `regression.diffs`。每块头行告诉你用的是哪份期望；块内每一处 `+`/`-` 都要能归到你这次改动。归因得了的是行为变更，归因不了的块是副作用的信号。
2. **再核对**：读 `results/<用例名>.out`。这是实际输出全量，不经比对算法挑选——归因不了的差异，先来这里确认它真的存在，还是候选挑选的副产物。
3. **最后看服务端**：读 `log/postmaster.log`。崩溃、PANIC、连接断——psql 非零退出的那类失败，答案在这里。重定向点在 `regression_main()`；实例整个起不来时，bail 消息直接指路（`pg_regress.c:regression_main`）。

判据一句：每块差异都能归因，就更新期望（resultmap 里有变体的，变体也要过一遍）；有归因不了的块，先查副作用，期望一个字不动。

这条链路的天花板也在这里：regress 是单会话顺序驱动的，用例之间不共享状态、用例内部没有交错——它的世界里没有并发。两个会话交错才暴露的行为（锁等待、死锁、快照异常），逐字节比对天生够不到。

够到它们要把受控输入换成另一种东西。理解了这篇的「先钉世界、再比字节」，下一篇看另一副钉法：[isolationtester：一份死锁剧本的解剖](../isolationtester-deadlock-spec-anatomy/index.md)——它把交错本身写成 spec，拿一份八会话的死锁剧本讲并发行为怎么被钉成可复现的用例。
