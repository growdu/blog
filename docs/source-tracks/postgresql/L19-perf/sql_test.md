---
description: "PostgreSQL 的测试分三套：pg_regress 对拍 sql/expected/results，isolationtester 跑多会话交错，Perl TAP 测进程行为。本文讲清三套机制的源码位置、怎么跑、怎么读 regression.diffs，以及改源码时该跑哪一套。"
---
# sql_test

给 PostgreSQL 写补丁，真正的门槛往往不是「改对没有」，而是「怎么证明改对了」。上游不接受「我本地跑过了」这种话，要的是一份别人能逐行复现的证据。

本文回答一个很具体的问题：PostgreSQL 自己的三套测试机制分别管什么、怎么跑、失败时该看哪个文件，以及你改了一行 C 代码之后，到底该跑哪一套。

全文针对 PG 18.x，源码树是 `REL_18_7`（commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）。

## 三套机制各管什么

| 机制 | 代码位置 | 驱动方式 | 判据 | 适合测什么 |
| --- | --- | --- | --- | --- |
| pg_regress | `src/test/regress/` | 拉起 `psql` 执行 `.sql` | 与 `expected/*.out` 逐字节对拍 | SQL 语义、类型、函数 |
| isolationtester | `src/test/isolation/` | libpq 多连接按 spec 交错 | 与 `expected/*.out` 对拍 | 锁、可见性、并发交错 |
| Perl TAP | 各组件 `t/` 目录 | Perl 直接调 API、起实例 | `Test::More` 断言 | 进程行为、备份恢复、升级 |

分界线是「被测对象是什么」。pg_regress 比的是**一个会话跑完一段 SQL 之后的输出文本**；isolationtester 比的是**多个会话交错执行之后的输出文本**；TAP 测的是**程序的进程行为**——退出码、stdout/stderr、文件系统副作用。

三者不能互相替代。一条 `pg_regress` 用例永远测不出「A 事务持锁时 B 事务会不会等」，因为 pg_regress 每个用例只有一个连接。

原文写的是 TPC-C 性能基准，那是另一类「测试」。本文补的是 PostgreSQL 源码自带的这套功能测试机制，TPC 部分原样保留在文末附录里。

## pg_regress 的对拍机制

### 目录即约定

`src/test/regress/` 下的布局就是全部约定：

- `sql/` —— 输入脚本，一个用例一个 `.sql` 文件。PG 18.7 里一共 237 个。
- `expected/` —— 期望结果，一个用例一个 `.out` 文件。PG 18.7 里 269 个。
- `results/` —— 本次运行的**实际**结果，运行时生成，被 `.gitignore` 忽略。
- `parallel_schedule` / `serial_schedule` —— 用例的编排顺序。

`expected/` 比 `sql/` 多出来的那 32 个文件不是多余的用例，而是**备选期望文件**：形如 `char_1.out`、`char_2.out`、`md5_1.out`、`select_having_1.out`。同一个用例在不同平台/字符集下输出不同时，用带编号的备选文件承接。

### PG 18 里 pg_regress 被拆成了两个文件

这条要特别点出来：老资料里常写的 `runRegressionTests`、`initializeResultFiles`、`makeRegressionDiff` 这几个函数名，在 PG 18 的源码里**已经不存在了**。

PG 18 把 pg_regress 拆成了两半：`src/test/regress/pg_regress.c` 负责通用流程（调度、对比、收尾），`src/test/regress/pg_regress_main.c` 负责 psql 这一侧的驱动。

核心流程是 `regression_main()`（`src/test/regress/pg_regress.c:regression_main`），它按顺序调三个函数。

先 `initialize_environment()` 准备环境，再 `run_schedule()`（`src/test/regress/pg_regress.c:run_schedule`）跑调度表，最后 `open_result_files()`（`src/test/regress/pg_regress.c:open_result_files`）建输出文件。

拆分的动机来自 ECPG 测试驱动重写：为了让 ECPG 的测试驱动在 MSVC 上不依赖 shell，psql 那一半被单独拎出来，ECPG 那边复用剩下的一半。

### 实际跑的是什么：一条 psql 命令

每个 `.sql` 用例最终就是一条 `psql` 命令行，由 `psql_start_test()`（`src/test/regress/pg_regress_main.c:psql_start_test`）拼出来：

```c
// src/test/regress/pg_regress_main.c:74-81
	appendStringInfo(&psql_cmd,
					 "\"%s%spsql\" -X -a -q -d \"%s\" %s < \"%s\" > \"%s\" 2>&1",
					 bindir ? bindir : "",
					 bindir ? "/" : "",
					 dblist->str,
					 "-v HIDE_TABLEAM=on -v HIDE_TOAST_COMPRESSION=on",
					 infile,
					 outfile);
```

这几个参数各有讲究：`-X` 不读 `~/.psqlrc`，避免开发者本机配置污染输出；`-a` 回显每条 SQL，于是 `expected/*.out` 里能看到执行的语句；`-q` 抑制那些烦人的提示；`2>&1` 把 psql 的 stderr 也并进 `results/*.out`，所以服务端报的错误会落在结果文件里而不是单独一份。

`-v HIDE_TABLEAM=on -v HIDE_TOAST_COMPRESSION=on` 是给用例用的 psql 变量，用来隐藏「本机默认表访问方法」「TOAST 压缩方式」这类环境差异。

跑的是哪个进程？临时实例下 pg_regress 直接 `postgres -D .../data -F ...`（`src/test/regress/pg_regress.c:regression_main`）。

这个 `postgres` 的入口是 `src/backend/main/main.c:main` 的 `main()`，再进 `src/backend/tcop/postgres.c:PostgresMain` 的 `PostgresMain()`。也就是说回归测试跑的是**真正的后端进程**，不是某个模拟器。

### 比较怎么做

拿到 `results/x.out` 之后，`results_differ()`（`src/test/regress/pg_regress.c:results_differ`）拿它跟 `expected/x.out` 跑 `diff`：

```c
// src/test/regress/pg_regress.c:1438-1444
	/* Name to use for temporary diff file */
	snprintf(diff, sizeof(diff), "%s.diff", resultsfile);

	/* OK, run the diff */
	snprintf(cmd, sizeof(cmd),
			 "diff %s \"%s\" \"%s\" > \"%s\"",
			 basic_diff_opts, expectfile, resultsfile, diff);
```

`basic_diff_opts` 在 Unix 上是空串，在 Windows 上是 `--strip-trailing-cr`（`basic_diff_opts` 与 `src/test/regress/pg_regress.c:basic_diff_opts`），用来吃掉 CRLF 差异。

如果主期望文件不匹配，`results_differ()` 会接着试 10 个备选期望文件（`foo_1.out` … `foo_9.out`），构造备选文件名的函数是 `get_alternative_expectfile()`（`src/test/regress/pg_regress.c:get_alternative_expectfile`）。

它挑**差异行数最少**的那一个当作最佳匹配，最后把带上下文的 diff 追加到 `regression.diffs`：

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

`pretty_diff_opts` 是 `-U3`，也就是每个 hunk 带 3 行上下文，够看清「哪一行开始不一样」。

平台级映射走另一条路：`resultmap` 文件把「测试名 + 平台正则」映射到另一个期望文件。

由 `load_resultmap()` 在启动时读入，`get_expectfile()`（`src/test/regress/pg_regress.c:get_expectfile`）按当前平台挑文件。PG 18.7 的 `resultmap` 只有两行，都是 `float4` 在 Cygwin/MinGW 上的特殊舍入期望。

### 环境差异怎么归一化

对拍的前提是「除了被测行为，环境本身不能制造差异」。PG 18.7 在 `initialize_environment()`（`src/test/regress/pg_regress.c:initialize_environment`）里做了四件事：

- 把 `LC_ALL`、`LANGUAGE` 清掉、`LC_MESSAGES` 设成 `C`，否则服务端报错文案会随 locale 变。
- 把 `PGTZ` 固定成 `America/Los_Angeles`、`PGDATESTYLE` 固定成 `Postgres, MDY`。
- 通过 `PGOPTIONS` 强制 `intervalstyle=postgres_verbose`。
- 把 `PGAPPNAME` 设成 `pg_regress`，这样在 `pg_stat_activity` 里能认出测试连接。

这也是为什么用例里要避免写死本地路径、当前时间、随机数。真要依赖随机数，PG 的做法是让用例自己把它「洗」成确定值，而不是指望框架归一化。

### 期望文件从哪来

`expected/` 不是自动生成的，它是**人看过 `results/` 之后手工确认并提交**的产物。框架只写 `results/`，从不写 `expected/`。

这个纪律是整套对拍能成立的前提：期望文件是一次「人工断言」。自动化只负责告诉你「输出变了」，不负责告诉你「变得对不对」。

## 怎么跑：check 与 installcheck

| 目标 | 实例来源 | 适用场景 | 关键差异 |
| --- | --- | --- | --- |
| `make check` | 临时实例，跑完即删 | 改完代码自己验 | 隔离环境，可重复 |
| `make installcheck` | 连到已有实例 | 对着生产同构环境验 | `--max-connections=1` 串行 |

两者的定义在 `src/test/regress/GNUmakefile:check` 与 `src/test/regress/GNUmakefile:installcheck`，底层的命令行在 `src/Makefile.global.in` 的 `pg_regress_check` 与 `pg_regress_installcheck` 两个变量里。

`pg_regress_check` 会带上 `--temp-instance=./tmp_check`，pg_regress 于是自己 `initdb`、起 postmaster、跑完删掉。删是有条件的：源码里只有在 `fail_count == 0` 时才 `rmtree` 临时实例，失败时故意留着给你查。

`pg_regress_installcheck` 不带 `--temp-instance`，改用 `--host`/`--port`/`--user` 连你指定的实例。

顶层 `make check` 还有一个前置步骤 `temp-install`（`src/Makefile.global.in` 的 `check: temp-install`）：它把整棵树装到 `tmp_install/` 并跑一次 `initdb`，让测试用的是**刚编出来的二进制**，而不是系统里装着的旧版本。

日常开发通常不跑完整 schedule，而是只跑自己那条：

```bash
# 在源码树根
make -C src/test/regress check-tests TESTS="my_feature"
make -C src/test/regress installcheck-tests TESTS="my_feature"
```

`check-tests` 与 `installcheck-tests` 在 `src/test/regress/GNUmakefile:check` 与 `src/test/regress/GNUmakefile:installcheck`。

### 另外两套怎么跑

隔离测试在 `src/test/isolation/Makefile:check` 有自己的 `check` 目标，跑的是 `isolation_schedule`：

```bash
make -C src/test/isolation check
# 只跑指定的几个 spec
./src/test/isolation/pg_isolation_regress fk-contention fk-deadlock
```

TAP 测试由 Perl 的 `prove` 驱动，封装在 `src/Makefile.global.in` 的 `prove_check` / `prove_installcheck` 里，需要配置时打开 `--enable-tap-tests`（`configure.ac`）。只跑某几个用 `PROVE_TESTS`：

```bash
make -C src/test/perl check PROVE_TESTS="t/001_basic.pl"
```

`src/test/perl/README` 说得很清楚：那目录放的是**共享基础设施**（`PostgreSQL::Test::Cluster` 等 Perl 模块），真正的测试脚本分散在各组件自己的 `t/` 目录下，比如 `src/bin/psql/t/001_basic.pl`、`src/test/recovery/t/001_stream_rep.pl`。

（顺带纠正一个常见误解：REL_18_7 上**没有** `src/test/tap/` 这个目录。TAP 用例是按组件分散在各自的 `t/` 目录下，共享基础设施放在 `src/test/perl/`。）

## 失败怎么读

### regression.diffs 的读法

跑完先看两样东西：`regression.diffs` 是差异明细，`regression.out` 是运行摘要。摘要文件在失败时才会留下——源码里在 `file_size(difffilename) == 0` 时把两个文件都 `unlink` 掉。

`regression.diffs` 的每一段长这样：

```text
diff -U3 expected/boolean.out results/boolean.out
@@ -12,7 +12,7 @@
 SELECT true AS true;
- t
+ f
```

第一行是 `diff` 命令本身（`-U3` 就是 `pretty_diff_opts`）。看的时候按这个顺序：

1. 先看 `@@` 的行号，判断差异是**局部**（几行）还是**整体偏移**（从某行起全错）。
2. 局部差异多半是行为变了；整体偏移多半是前面某条语句炸了，导致后面的输出整体错位。
3. 看 `<`（期望）和 `>`（实际）两行的内容，判断是「值变了」还是「多了一行/少了一行」。

### 三类典型失败

**一、输出不匹配。** psql 退出码是 0，但 `diff` 非空。这是绝大多数情况，通常意味着行为真的变了——可能是你改错了，也可能是你改对了、该更新 `expected/`。

**二、进程崩溃。** psql 退出码非 0，`run_single_test()`（`src/test/regress/pg_regress.c:run_single_test`）会调 `log_child_failure()` 打出 `(test process exited with exit code %d)` 之类的信息。

因为 psql 是 `2>&1` 重定向的，崩溃现场的 server 消息会混在 `results/<test>.out` 里；临时实例的服务端日志在 `log/postmaster.log`（见 `src/test/regress/pg_regress.c:regression_main`）。

**三、挂起。** 这一点最容易被误判：`pg_regress` 自己**没有** per-test 的墙钟超时（源码里没有 `alarm`/`SIGALRM`）。所以一个真的死锁的用例不会自己超时退出，它会让整个 schedule 卡在那儿不动，表现为 `results/<test>.out` 不再增长、控制台也不出新行。隔离测试才有明确超时。

顺带一个坑：`regression.diffs` 在全部通过时会被删掉，`regression.out` 也是。所以「找不到这两个文件」通常是好消息，不是「没跑」。

### 隔离测试的 schedule 与 spec 语法

隔离测试不用 `.sql`，用 `specs/*.spec`。PG 18.7 里 `specs/` 有 132 个 spec，`expected/` 有 141 个 `.out`。一个 spec 有四段：`setup`、`teardown`、若干 `session`（每个 session 里有若干 `step`）、以及 `permutation`。

```text
# src/test/isolation/specs/deadlock-simple.spec
setup
{
  CREATE TABLE a1 ();
}

teardown
{
  DROP TABLE a1;
}

session s1
setup		{ BEGIN; }
step s1as	{ LOCK TABLE a1 IN ACCESS SHARE MODE; }
step s1ae	{ LOCK TABLE a1 IN ACCESS EXCLUSIVE MODE; }
step s1c	{ COMMIT; }

session s2
setup		{ BEGIN; }
step s2as	{ LOCK TABLE a1 IN ACCESS SHARE MODE; }
step s2ae	{ LOCK TABLE a1 IN ACCESS EXCLUSIVE MODE; }
step s2c	{ COMMIT; }

permutation s1as s2as s1ae s2ae s1c s2c
```

对应的期望输出把交错过程完整记了下来：

```text
# src/test/isolation/expected/deadlock-simple.out
Parsed test spec with 2 sessions

starting permutation: s1as s2as s1ae s2ae s1c s2c
step s1as: LOCK TABLE a1 IN ACCESS SHARE MODE;
step s2as: LOCK TABLE a1 IN ACCESS SHARE MODE;
step s1ae: LOCK TABLE a1 IN ACCESS EXCLUSIVE MODE; <waiting ...>
step s2ae: LOCK TABLE a1 IN ACCESS EXCLUSIVE MODE;
ERROR:  deadlock detected
step s1ae: <... completed>
step s1c: COMMIT;
step s2c: COMMIT;
```

`<waiting ...>` 与 `<... completed>` 是关键：测试断言的不只是最终结果，还有**谁在等谁**。这就是 isolation 测试比 pg_regress 强的地方。

不写 `permutation` 的话，isolationtester 会自动枚举所有可能的交错（`run_all_permutations_recurse()`，`isolationtester.c:run_all_permutations_recurse`）。但显式写 permutation 更好，因为自动枚举会让耗时指数增长，而且遇到阻塞的命令时行为不可控。

spec 的语法由 `specparse.y` 解析，解析完立刻做后置校验（`check_testspec()`，`src/test/isolation/isolationtester.c:check_testspec`），比如 step 名必须全局唯一，重复就直接 `exit(1)`。

超时由环境变量控制：

```c
// src/test/isolation/isolationtester.c:128-134
	/*
	 * If PG_TEST_TIMEOUT_DEFAULT is set, adopt its value (given in seconds)
	 * as half the max time to wait for any one step to complete.
	 */
	env_wait = getenv("PG_TEST_TIMEOUT_DEFAULT");
	if (env_wait != NULL)
		max_step_wait = 2 * ((int64) atoi(env_wait)) * USECS_PER_SEC;
```

注意注释里那句「half the max time」：环境变量给的是秒，但实际等待上限是它的两倍。`src/test/isolation/README` 里写默认是 360 秒。慢机器上把 `PG_TEST_TIMEOUT_DEFAULT` 调大能避免假失败。

## 怎么加一条自己的回归用例

以加一个叫 `my_feature` 的用例为例：

```bash
# 1. 写输入脚本
cat > src/test/regress/sql/my_feature.sql <<'EOF'
SELECT 1 AS one;
EOF

# 2. 单跑这一条（临时实例）
make -C src/test/regress check-tests TESTS="my_feature"

# 3. 把实际结果拿来当期望——但必须逐行看过
cp src/test/regress/results/my_feature.out \
   src/test/regress/expected/my_feature.out

# 4. 加进调度表：在 parallel_schedule 里挑一行 "test: ...",
#    把 my_feature 追加进去

# 5. 再跑一遍，这次应该是绿的
make -C src/test/regress check-tests TESTS="my_feature"
```

第 3 步是整套流程里最需要纪律的一步。`results/my_feature.out` 是**框架的观察**，`expected/my_feature.out` 是**你的断言**。中间隔着一次人工判断。

### 「改了输出就更新 expected」为什么不是作弊

因为更新 `expected/` 是一次**显式声明**：我承认输出变了，我确认这个新输出是对的。

这套流程之所以能防住很多 bug，靠的是三件事叠加：

- 更新 expected 是**独立可见的 diff**。代码改动和期望改动在同一份 patch 里，reviewer 一眼能看出「你连输出都改了」，逼着他去核对。
- 如果你**忘了**改 expected，测试就是红的。忘了改是安全的，改错了才危险。
- 如果你的改动**本该**改输出却没改，测试也是红的。这一条正是 pg_regress 的价值所在。

反过来看那些「跑一下看看，不对就改期望」的做法：如果期望文件是自动同步的，测试就退化成了「跑通即通过」，什么也证明不了。

### 加一条隔离用例

隔离测试多两步：写 `specs/xxx.spec`、把期望写进 `expected/xxx.out`、并把测试名加进 `isolation_schedule`。`src/test/isolation/README` 里明确列了这三步。

`isolation_schedule` 里一行一个测试名，全是 `test: <名字>` 形式（PG 18.7 的 `isolation_schedule` 一共 130 行）。有些用例需要 `max_prepared_transactions >= 3`，默认不跑，要用 `make check-prepared-txns` 才带上。

## 改哪类代码跑哪套

| 你改了什么 | 该跑什么 | 为什么 |
| --- | --- | --- |
| 执行器、计划器、类型运算 | pg_regress | 行为变化体现为输出变化 |
| 锁、MVCC、可见性、DDL 并发 | isolation | 需要多会话交错才看得见 |
| C 模块 API、扩展接口 | TAP | 测的是函数契约与进程行为 |
| 备份恢复、复制、升级 | TAP（recovery / pg_upgrade） | 涉及文件与时间线，不是 SQL 能表达的 |
| 客户端程序行为（psql、pg_dump） | TAP | 关心退出码和输出，不是 SQL 语义 |

一个粗略但好用的判断：**如果你的 bug 需要两个会话才能触发，pg_regress 一定测不出来**；**如果你的 bug 只在进程退出时才显形（清理、刷盘、信号处理），pg_regress 也测不出来**——那要么用 TAP，要么在回归用例里加断言。

## 边界与取舍

### 比的是输出，不是语义

这是整套机制最大的边界。`expected/x.out` 是一段文本，对拍只能回答「这次输出的字节和上次一样吗」。

由此有两个方向的漏判：

- **输出变了但结果仍然错。** 错误信息里的措辞变了、顺序变了、多了个 NOTICE——对拍会红，但语义上你的改动可能既没修好 bug 也没引入 bug。反过来，输出变了也可能确实是回归。
- **输出没变但结果仍然错。** 如果你的改动让错误的结果恰好打印成同样的文本，对拍是绿的。这类 bug 靠对拍抓不到，得靠人写更细的断言，或者靠 TAP 的进程级断言。

结论：对拍是**必要不充分**的验证手段。它能把「我改的那块」框出来，但不能替代「我证明了改动是对的」。

### flaky 与平台差异

同一份源码在不同机器上跑出不同输出，是这套机制的日常摩擦点。常见来源：浮点舍入（`float4`/`float8`）、locale 排序、`--enable-nls` 与否、时区、大小端。PG 的应对手段是上面那套备选期望文件 + `resultmap` + `initialize_environment()` 里钉死 locale/时区/日期风格。

代价是：备选期望文件越多，测试越难维护。`src/test/isolation/README` 里甚至直接说造变体文件「is discouraged」，建议用 permutation 的 marker 去稳定输出，而不是靠多个期望文件兜底。

### 为什么提交上游前要跑完整套

单跑自己那一条只能证明「我那条没坏」。完整套能额外证明「我没弄坏别人依赖的东西」。

原因是用例之间**有共享状态**。`parallel_schedule` 第一行就是 `test: test_setup`，它建的角色、函数、扩展是后续用例的前置条件。

调度表里到处写着「xxx depends on yyy」「xxx shouldn't run concurrently with yyy」的注释。删掉整轮、只跑自己那条，很可能因为前置对象不存在而假红，也可能在缺少某个前置状态的前提下假绿。

并行度也是有意压住的：`src/test/regress/GNUmakefile:REGRESS_OPTS` 的 `REGRESS_OPTS` 里有 `--max-concurrent-tests=20`，每组最多 20 个用例同时跑。组内用例之间必须互不干扰，这是写新用例时的硬约束。

`installcheck` 更保守，直接 `--max-connections=1` 全部串行。代价是慢，收益是结果与机器负载无关——所以 CI 用 `check`，对着真实环境验时才用 `installcheck`。

### 三个目标各自的代价

|  | 优点 | 代价 |
| --- | --- | --- |
| pg_regress | 极快、判据明确、天然可并行 | 只能测单会话、只认文本 |
| isolation | 能测并发语义 | 慢、写法笨拙、易 flaky |
| TAP | 能测进程行为、能起真实实例 | 慢（要建实例）、断言靠人写 |

选型的实用建议：**先用 pg_regress 覆盖能覆盖的部分，剩下的再上 isolation 或 TAP**。因为 pg_regress 一条用例的边际成本最低，跑得最多。

## 小结

PostgreSQL 的测试体系是分层的：pg_regress 用文本对拍覆盖 SQL 语义，isolationtester 用 spec 覆盖并发语义，TAP 用 Perl 覆盖进程语义。

三件事最值得记住：

1. `expected/` 是人工断言，不是自动产物。更新它是一次声明，不是消音。
2. `regression.diffs` 看差异，`regression.out` 看摘要，`log/postmaster.log` 看崩溃现场。
3. 改执行器跑回归，改并发跑隔离，改 API 跑 TAP；提交上游前跑完整套，因为用例之间共享状态。

判断要不要写测试、该写哪种测试，先问一句：**我的 bug 需要几个会话才能触发？**

---

## 附录：另一类「测试」——性能基准 TPC-C 与 BenchmarkSQL

下面保留原文关于性能基准的内容。要点只有一句：它和上面三套功能测试是**不同维度**的东西——TPC-C 测的是吞吐与性价比，pg_regress 测的是行为是否正确。

两者不能互相替代，也不能用同一套判据。

TPC(事务处理性能委员会：Transaction Processing Performance Council)，是由数 10 家会员公司创建的非盈利组织，总部设在美国。TPC 的主要成员是计算机软硬件厂家，其主要成员包括 IBM，HP，Oracle，Microsoft 等。TPC 的功能是制定商务应用标准程序（Benchmark）的标准规范，性能和价格度量，并管理测试结果的发布。

TPC 不给出基准测试程序的代码，而只给出基准程序的标准规范。任何厂家或其它测试者都可以根据规范，最优的构造自己的系统。TPC 已经推出的基准程序包括：TPC-A，TPC-B，TPC-C，TPC-D，TPC-E，TPC-W。

- TPC-C 是在线事务处理（OLTP）的基准程序
- TPC-D 是决策支持的基准程序
- TPC-E 是大型企业的信息服务的基准程序

### TPC-C(TPCC)

TPC-C 是一种衡量 OLTP 系统性能和可伸缩性的基准测试项目。它由一系列的 OLTP 工作流组成，包括查询，更新及队列式小批量事务在内的广泛数据库功能。它模拟了一个典型的 OLTP 应用环境中的活动，这些活动由一系列复杂的事务组成。TPC-C 工作流应该具备以下特性：

- 适当复杂的 OLTP 事务
- 在线和延迟事务执行模型
- 多用户
- 适当的系统和应用执行时间
- 大量的磁盘输入和输出
- 事务完整性（ACID）
- 随机的数据访问
- 数据库由各种大小，属性和关系的表组成

### TPC-C 输入数据流

TPC-C 系统需要处理的交易有以下五种：

1. New-Order： 客户输入一笔新的订货交易
2. Payment：更新客户账户余额以反应其支付状况
3. Delivery：发货（批处理交易）
4. Order-Status：查询客户最近交易的状态
5. Stock-Level：查询仓库库存状况，以便能够及时补货。

各个类型的交易在系统中所占的比例：

1. New-Order： 45%
2. Payment：43%
3. Delivery：4%
4. Order-Status：4%
5. Stock-Level：4%

对于前四种类型的交易，要求响应时间在 5 秒以内；对于库存状况的查询交易，要求响应时间在 20 秒以内。

这五种交易作用在图 1 所示的九张表上，事务操作类型包括更新，插入，删除和取消操作。

### TPC-C 输出指标

TPC-C 的测试结果主要有两个指标：

- 流量指标（tpmC）：描述了系统在执行 Payment，Order-Status，Delivery，Stock-level 这四种交易的同时，每分钟可以处理的 New-Order 交易的数量。流量指标值越大越好。

- tpm 是 transactions per minute 的简称；C 指 TPC 中的 C 基准程序。它的定义是每分钟内系统处理的新订单个数。要注意的是，在处理新订单的同时，系统还要按图 1 的要求处理其 它 4 类事务 请求。从图 1 可以看出，新订单请求不可能超出全部事务请求的 45％，因此，当一个 系统的性能为 1000tpmC 时，它每分钟实际处理的请求数是 2000 多个。

- 性价比（Price/tpmC）：测试系统价格与流量指标的比值。性价比越小越好

### benchmarksql

BenchmarkSQL是对OLTP数据库主流测试标准TPC-C的开源实现。目前最新版本为V5.0，该版本支持Firebird，Oracle和PostgreSQL数据库，测试结果详细信息存储在CSV文件中，并可以将结果转换为HTML报告。

# reference

1. https://www.jianshu.com/p/769611dd86b7
