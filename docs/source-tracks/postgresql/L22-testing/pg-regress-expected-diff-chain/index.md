---
description: "跟着一次 make check 从入口走到 diff 落盘：临时实例怎么把输出环境钉死、parallel_schedule 怎么编排、期望文件怎么被逐字节比对、失败后三样证据怎么读，以及补一个新用例的完整流程。"
tldr: "pg_regress 的一切设计都服务「逐字节可比」：临时实例把区域、时区、字节序输出全部固定，编排表按依赖分组并发跑用例，比对先对候选期望逐个试 diff 挑最小差异再落一份 pretty diff。失败看三样证据：results 输出、regression.diffs、postmaster 日志。"
difficulty: 2
---

# pg_regress：一条 SQL 的期望比对链路

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。沿一次 `make check` 的执行路径拆 pg_regress：入口与角色、临时实例的输出稳定化、编排表语义、候选期望的比对算法、失败证据三件套，附补一个新用例的动手清单。PostgreSQL 18（REL_18_7）为基准，行号锚点核于本机源码树 | 2026-12-22 |

> 本文是「测试框架与回归验证」系列 L22.1 的正文。起步文[《测试引擎版图》](./../testing-engine-map/index.md)给过四套引擎的全景；这一篇把 regress 这一套从黑盒拆开——从 `make check` 敲下到 diff 落盘，每一站发生了什么。

## 0. 先立一个问题：为什么它可以逐字节

「逐字节比对」这件事在别的测试框架里几乎见不到——断言库都是「挑重点比」。regress 敢逐字节，靠的不是比对算法强，而是**比对之前，世界先被钉死了**：跑用例的实例是临时建的，区域、时区、消息语言、二进制输出的格式，全在一处被固定成同样的值。这一篇沿执行路径走一遍，你会反复看到同一个手法：**凡是不稳定的东西，在进用例之前先固定**。

**一句话主旨**：pg_regress 的链路是「建一个确定的世界 → 按编排表跑 SQL → 对候选期望挑最小 diff → 失败留三样证据」；理解了「先钉世界、再比字节」这个次序，期望文件该怎么写、失败该怎么读，就都有了着落。

**读者起点**：你跑过 `make check`，知道 regress 用 `expected/` 目录放期望文件（起步文的水平）。不需要读过 pg_regress 的代码；文中每个论断都给源码锚点，对照 REL_18_7 树可直接打开。

## 1. 入口：两个角色

`src/test/regress` 的 `make check` 目标定义在 `src/test/regress/GNUmakefile:97`——顺带说个查源码时的小坑：这个目录里的 `Makefile` 是 12 行的薄壳，真身是旁边 134 行的 `GNUmakefile`，`installcheck` 目标同在真身（`src/test/regress/GNUmakefile:103`）。`make check` 做两件事：先建临时安装，再把活交给 pg_regress 这个可执行程序。注意 pg_regress 不是 Makefile 里的一串 shell——它是编译出来的独立二进制，入口在 `src/test/regress/pg_regress_main.c:111` 的 `main`，真正的逻辑都在 `pg_regress.c` 里，按用例派发执行的调用点在 `src/test/regress/pg_regress.c:2609`。

这个分工程度决定了两件事：其一，`make installcheck`（目标在 `src/test/regress/GNUmakefile:103`）复用同一个二进制，只是换一组参数——不对临时实例跑、对你指定的实例跑；其二，别的子系统的测试（contrib、pl）也拿 pg_regress 当驱动，学一次到处用。

## 2. 世界先被钉死：临时实例与确定性设置

测试库的创建代码在 `pg_regress.c` 的 `create_database`：用 `template0` 而不是 `template1`（注释里写明理由——template1 里可能被装了扩展之类的「安装本地杂质」），随后一串 `ALTER DATABASE` 把四类区域设置全部固定成 `'C'`（`src/test/regress/pg_regress.c:1976`），外加两条对输出影响最大的：

- `bytea_output = 'hex'`（`src/test/regress/pg_regress.c:1980`）——bytea 的输出格式是会话可调的，固定成 hex，期望文件里的二进制值才有唯一形状；
- `timezone_abbreviations = 'Default'`——时区缩写表随安装环境变，固定成内置默认表。

这些设置就是「逐字节可比」的地基。你在期望文件里看到的每一行输出，都隐含着「世界已经被钉成这样」的前提——反过来读也一样：**期望文件里出现 `Mon` 还是 `周一`、`1.5` 还是 `1,5`，差异几乎都能追到这几行设置没被满足**。做 installcheck 对已有实例跑时没有这层保护，失败里混进环境噪音的比例会明显上升，这是两套跑法结果不可互换的根子。

临时安装（temp install）是另一层「钉死」：`make check` 不碰你机器上的任何现成实例，先在临时目录 initdb 一套全新的。测试跑完整个目录销毁。起步文讲过它，这里补一句它跟期望文件的关系——临时实例里没有任何「你装过的东西」，所以期望文件不需要为「用户可能装了什么」留变体；installcheck 就没这个待遇。

## 3. 编排表：parallel_schedule 的三件事

用例的执行顺序不在 pg_regress 的代码里，在 `parallel_schedule` 这份数据文件里。它只有一种语句——`test:` 一行，语义有三层：

**组内并发。** 同一行 `test:` 列出的用例并发执行，行与行之间按出现顺序串行。这个文件连并发度都给出了理由：每组不超过二十个用例，为的是限制同时打开的连接数（`src/test/regress/parallel_schedule:7`）。

**依赖靠行序表达。** 最前面一行是 `test: test_setup`（`src/test/regress/parallel_schedule:12`），它建出后面所有用例要用的表、类型、函数；`geometry` 依赖 `point`，所以 `point` 在前一行的组里。文件里用注释标注了每组的前置要求——读这个文件的正确方式是当 DAG 读，行序就是拓扑序。

**挂载即注册。** 给一个新用例接入回归，不需要改任何代码：`sql/` 里放 `foo.sql`，`expected/` 里放 `foo.out`，编排表加一行 `test: foo`。名字对上就跑。反过来说，**编排表里没有名字的用例不会被执行**——「我加了文件但没红也没绿」多半是漏了这一行。

## 4. 比对：候选期望与最小 diff

用例执行由 `run_schedule` 驱动（`src/test/regress/pg_regress.c:1643`）：把用例的 `.sql` 喂给 psql，实际输出写进 `results/foo.out`。有意思的是比对这一步——它比「拿 expected 比一下」多两层：

**第一层：候选期望不止一份。** 比对开始时先调 `load_resultmap`（`src/test/regress/pg_regress.c:620`，主流程在 `src/test/regress/pg_regress.c:921` 接线）加载 `resultmap`，这是一份「哪个平台用哪份期望」的映射表，一行一条，格式是 `用例名:输出类型:平台正则=变体文件名`。看真实的头两行（`src/test/regress/resultmap:1`）：

```
float4:out:.*-.*-cygwin.*=float4-misrounded-input.out
float4:out:.*-.*-mingw.*=float4-misrounded-input.out
```

cygwin 与 mingw 的浮点舍入有已知差异，`float4` 在这两个平台上允许对一份**变体期望**（`float4-misrounded-input.out`）。这也是 `expected/` 有 269 份而 `sql/` 只有 237 个的差额来源——多出来的三十来份不是冗余，是平台变体。

**第二层：挑 diff 最小的那份。** 比对循环（`src/test/regress/pg_regress.c:1444` 起的 `expect_diff` 一族，跑 diff 的公共入口在 `src/test/regress/pg_regress.c:1372`）拿结果文件对每份候选期望跑一遍基础 diff（选项见 `src/test/regress/pg_regress.c:64`，Windows 上追加 `--strip-trailing-cr`）：先是平台变体（`src/test/regress/pg_regress.c:1473`），没有变体或变体不匹配再用默认期望（`src/test/regress/pg_regress.c:1501`），哪份候选产生的差异行数最少就选哪份为「最佳期望」。选出来之后才写给人看的报告——用 `-U3` 的 pretty diff（`src/test/regress/pg_regress.c:65`）把结果与最佳期望的差异写进 `regression.diffs`（`src/test/regress/pg_regress.c:1530`、写入文件名在 `src/test/regress/pg_regress.c:1537` 与 `src/test/regress/pg_regress.c:1933`）。

这个「先挑后报」的设计有个直接推论：**你看到的 diff 永远是「最接近你输出的那份期望」的 diff**。如果 resultmap 配错了平台，你会对着一份本不该用的变体期望的 diff 发呆——排查比对类问题时，先确认 `best expect file` 是不是你以为的那份。diff 选项可以用环境变量 `PG_REGRESS_DIFF_OPTS` 覆盖（`src/test/regress/pg_regress.c:2137`），比如换更大的上下文窗口。

## 5. 失败之后：三样证据

一个用例失败，树上留下三样东西，读的顺序有讲究：

1. **`results/foo.out`**——实际输出全量。先看它：你的改动如果真的影响了行为，对应的变化一定在这里，不依赖比对算法。
2. **`regression.diffs`**——结果与最佳期望的 pretty diff（同 `src/test/regress/pg_regress.c:1933`）。它是报告不是数据：看 diff 里的每一块差异是不是都能归因到你的改动；多出来的、无关的差异块是「改动带了副作用」的信号。
3. **`log/postmaster.log`**——临时实例的服务端日志（重定向在 `src/test/regress/pg_regress.c:2487`）。断言失败看前两样就够；崩溃、PANIC、回归测试中途连接断掉，答案在这里——整个临时实例起不来时 pg_regress 会直接 bail 并把这份日志的路径指给你（`src/test/regress/pg_regress.c:2541`）。顺带一提，`results/` 目录本身也是比对前置建的（`src/test/regress/pg_regress.c:1942`）——失败证据的组织方式是引擎设计的一部分，不是跑完顺手留的。

顺手把「改期望还是改代码」的判据钉在这：diff 里每一块差异**都能**归因到你的改动 → 行为变了，更新期望；**有**归因不了的块 → 先查副作用，期望一个字都不动。这条判据起步文给过，这里是它的证据学基础——你手里有全量实际输出，归因是可做的，不靠猜。

## 6. 动手：补一个新用例的全流程

把前面四节收进一张操作单。给 regress 补一个新用例，五步：

1. **写 `sql/foo.sql`。** 用例自足：需要的表自己建（`test_setup` 里的公共对象优先用，但别依赖别的用例留下的状态——每个用例对世界只有一个承诺：`test_setup` 已经跑过）。
2. **跑出实际输出。** 先不建期望文件直接跑，pg_regress 会在 `results/foo.out` 里给你实际输出（没有期望可比时测试按失败计，这正是我们要的）。
3. **逐行核准再入 `expected/foo.out`。** 这一步不能省也不能自动化到底——实际输出里的每一行都要过一遍「这是预期行为吗」：NOTICE 的文案、行的顺序、浮点表示。**盲抄实际输出当期望，等于把 bug 钉进规格**。输出不该逐字节稳定的部分（时间戳、路径），用例里先替换成占位符。
4. **挂编排表。** `parallel_schedule` 里加 `test: foo`，依赖重的放后面的组，轻的跟同类用并组。
5. **本地跑三轮再提交。** 同一用例连跑几遍结果必须一致——不一致说明用例自己有时序依赖，回第 1 步修用例，不是修期望。

改既有行为时的流程是同一张单的变体：跑全量回归 → 红 → 按 §5 的顺序读证据 → 判定「行为变更」→ 更新对应期望（如果 resultmap 有变体，变体也要过一遍）→ 单独提交，commit message 里写清「行为变更的出处」。期望文件与改动的代码**同一个 commit**——这是社区的硬约定，分开提交会让中间状态的定义变模糊。

## 7. 结尾：链路的下一站

回到开头的问题——「为什么它可以逐字节」现在有了完整答案：世界先被钉死（§2 的确定性设置与临时实例），编排可控（§3），比对前先挑最佳候选（§4），证据可归因（§5）。四件事少一件，逐字节就退化成「碰运气比字符串」。

这套机器的边界也在这条链路里看得清楚：`run_schedule` 是单会话顺序驱动的，用例与用例之间不共享状态、用例内部没有交错——**regress 的世界里不存在并发**。两个会话交错才暴露的行为（锁等待、死锁、快照异常），这条链路天生够不到。够到它们是下一套引擎的活：[isolationtester：一份死锁剧本的解剖](../isolationtester-deadlock-spec-anatomy/index.md)拿一份八会话的死锁剧本，讲并发行为怎么被钉成可复现的用例。
