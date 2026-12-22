---
description: "解剖一份八会话的死锁剧本 deadlock-hard.spec：spec 语法的每个部件、谁先发现死锁靠 timeout 排序、编排器怎么驱动步进与判定阻塞、阻塞标记怎么把时序钉成确定性，附写一份自己的 spec 的动手清单。"
tldr: "isolationtester 把「交错」变成受控输入：spec 声明会话、步进与允许的排列，编排器逐个驱动。deadlock-hard 用八个会话围成锁环、给探测者 10ms 而其余 100s 的 deadlock_timeout、再用阻塞标记固定完成顺序——三招把一次死锁钉成每次都一样的输出。"
difficulty: 3
---

# isolationtester：一份死锁剧本的解剖

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。以 `specs/deadlock-hard.spec` 为标本解剖 isolationtester：spec 语法部件（session/step/setup/teardown/permutation）、死锁探测顺序的确定性设计、编排器的步进驱动与阻塞判定、阻塞标记与输出稳定性，附写一份自己 spec 的动手清单。PostgreSQL 18（REL_18_7）为基准，行号锚点核于本机源码树 | 2026-12-22 |

> 本文是「测试框架与回归验证」系列 L22.2 的正文。上一篇讲了[pg_regress 的比对链路](../pg-regress-expected-diff-chain/index.md)，结尾留了个口：单会话顺序执行的世界里不存在并发。这一篇讲的就是够到并发的那套引擎——拿树里最复杂的一类剧本（八会话死锁环）当标本，解剖到底。

## 0. 先立一个问题：死锁怎么才能「每次一样」

死锁是最典型的「跑一次一个样」的行为：哪个事务先被回滚、哪个会话还在等，取决于锁探测器的唤醒时机——竞态的正中心。用 regress 测不了（单会话没有交错）；就算用脚本并发跑，输出也每次都变，没法当期望比对。

`deadlock-hard.spec` 是这个难题的社区答案：八个会话围成一个锁等待环，**每次跑，输出的每一行都相同**。它怎么做到的？三个设计叠在一起：用 `deadlock_timeout` 的数量级差把「谁发现死锁」从时序问题变成配置问题；用编排器把「步进顺序」从竞态变成输入；用阻塞标记把「完成顺序的报告时机」钉死。这一篇按这份剧本的文本顺序解剖，每一段引出引擎的一个机制。

**一句话主旨**：isolationtester 的思路是把「交错」本身变成受控输入——spec 声明有哪些会话、每个会话能做什么、跑哪些排列；确定性的来源不是「运气好没抖」，是 timeout 分层、显式排列与阻塞标记三层设计。

**读者起点**：你知道 regress 怎么工作（上一篇的水平），对锁与死锁有概念（[事务与锁](../../L05-access-transam/learning-path/08-locks-and-concurrency.md)那一章够用）。不需要读过 isolationtester 的代码。

## 1. 语法层：spec 文件的部件

一份 spec 是一份纯文本，由 `specscanner.l` 切词、`specparse.y` 按语法组装——语法树里的节点名字就是部件清单：`step_list`、`session_list`、`permutation_list`（`src/test/isolation/specparse.y:48`），排列这一支的类型定义在 `src/test/isolation/specparse.y:35` 与 `src/test/isolation/specparse.y:36`，各部件的语法规则散布在 `session_list`（`src/test/isolation/specparse.y:107`）、`step_list`（`src/test/isolation/specparse.y:135`）、排列列表（`src/test/isolation/specparse.y:164`）与排列步进（`src/test/isolation/specparse.y:201`）五条规则里。部件一共五类：

| 部件 | 作用 | 在标本里的样子 |
| --- | --- | --- |
| `setup` / `teardown` | 整份剧本的前置与清理，各跑一次 | 建八张表 / 删八张表 |
| `session` | 声明一个会话（一个连接），可带会话级 setup | 八个 session 块 |
| `step` | 会话内可执行的最小动作，一段 SQL | `step s1a1 { LOCK TABLE a1; }` |
| `permutation` | 声明要跑的步进排列 | 一行白名单 |
| `notice` | 声明要收集的消息（可选） | 标本里没用 |

哪些 spec 参与运行由 `isolation_schedule` 决定，格式与 regress 的编排表同构——`test:` 一行一个（`src/test/isolation/isolation_schedule:1` 起）。**spec 文件放进 `specs/` 而编排表没有名字，等于没写**——跟 regress 的挂载规则完全一致，两套引擎在「注册即编排」上共用同一个设计。

## 2. 剧本本体：一个八会话的锁环

标本的 setup 干净利落——建八张空表 `a1` 到 `a8`，teardown 对称地删掉。真正的戏在八个 session 里：每个会话 BEGIN 后 `SET deadlock_timeout`，然后各拿一张表的锁、再求下一张——s1 拿 `a1` 求 `a2`，s2 拿 `a2` 求 `a3`……s8 拿 `a8` 求 `a1`。环闭上了，谁都走不了。

确定性设计藏在两处。第一处是 timeout 的分层：七个会话设 `'100s'`，唯独第八个（`src/test/isolation/specs/deadlock-hard.spec:65`）设 `'10ms'`（`:66`）。死锁探测器由 `deadlock_timeout` 唤醒——**谁的超时最短，谁最先醒来发现环**。10ms 与 100s 差四个数量级，「谁先失败」就从时序竞态变成了配置事实：永远是 s8 报 `ERROR: deadlock detected`。这个手法值得单独记住——**把竞态的裁决权交给配置，而不是交给调度运气**，是并发测试里最通用的一招，后面写自己 spec 时还会用到它。

第二处在排列那一行，下一节拆。

## 3. 编排器：步进怎么被驱动

声明了排列，执行交给编排器。编排器主入口在 `src/test/isolation/isolationtester.c:87`，步进先排序（`src/test/isolation/isolationtester.c:274`），然后按 spec 的声明二选一：没写 `permutation` 就走全排列递归（入口 `src/test/isolation/isolationtester.c:52`，每一轮叶子处调用 `src/test/isolation/isolationtester.c:479`）；写了声明就走具名排列（入口 `src/test/isolation/isolationtester.c:55`，逐条调用 `src/test/isolation/isolationtester.c:494`）。两条路最终都进 `run_permutation`（`src/test/isolation/isolationtester.c:520`）。对每个步进，编排器把 SQL 发给对应连接，然后回答一个关键问题：**这条 SQL 是完成了，还是卡住了？**

卡住的判定不是猜的：编排器周期性向服务器发一个系统函数查询——`pg_isolation_test_session_is_blocked`（定义在 `src/backend/utils/adt/waitfuncs.c:39`，头注释自陈「isolationtester 的支持函数」在 `src/backend/utils/adt/waitfuncs.c:27`），把当前会话的 pid 和其余会话的 pid 传进去，服务器在锁管理器里查「这个 pid 是不是正在等其余列出的 pid 持有的锁」（查询的拼装在 `src/test/isolation/isolationtester.c:222`）。回答「阻塞中」就给输出补一行 `<waiting ...>`，继续轮询；完成则补 `<... completed>`。轮询与完成的驱动在 `try_complete_steps`（`src/test/isolation/isolationtester.c:755`）与单步版本 `try_complete_step`（`src/test/isolation/isolationtester.c:818`），步进的排序键在 `src/test/isolation/isolationtester.c:68`，NOTICE 的收集走独立的回调（`src/test/isolation/isolationtester.c:73`）。

等待不是无限的。单步等待上限 `max_step_wait` 默认 360 秒（`src/test/isolation/isolationtester.c:47`，可用环境变量放大一倍计，`src/test/isolation/isolationtester.c:134`）；超时后编排器先给这条 SQL 发取消（注释在 `src/test/isolation/isolationtester.c:939`，判定在 `src/test/isolation/isolationtester.c:947`），再等一倍时间还不结束就整个放弃报错（`src/test/isolation/isolationtester.c:967` 一带）。取消不是失败—— 死锁剧本里「被回滚的那个会话」走的就是取消路径，它返回的错误文本是期望输出的一部分。

## 4. 输出稳定性：阻塞标记

现在看标本的最后一行——整个文件最精致的部分（`src/test/isolation/specs/deadlock-hard.spec:79`）：

```
permutation s1a1 s2a2 s3a3 s4a4 s5a5 s6a6 s7a7 s8a8
            s1a2 s2a3 s3a4 s4a5 s5a6 s6a7
            s7a8(s8a1) s8a1(*) s8c s7c s6c s5c s4c s3c s2c s1c
```

括号是**阻塞标记**：`s7a8(s8a1)` 读作「发起 s7a8，但编排器要等到 s8a1 也处于阻塞状态，才把 s7a8 的完成/等待状态写入输出」。它解决的是死锁解除瞬间的报告竞态——s8a1 探测到死锁失败后，s7a8 随即被放行，两个完成事件几乎同时到达，谁先被记录取决于调度。标本文件头部的注释把这一点说得很直白：加阻塞标记，是为了强制 s8a1 的完成先被报告。编排器对标记的处理在 `run_permutation` 内部，与等待超时共用同一套判定（`src/test/isolation/isolationtester.c:632` 的注释与 `src/test/isolation/isolationtester.c:645` 的两倍上限检查）。

星号是**哑标记**：`s8a1(*)` 表示「发起后不必等它完成就继续下一步进」。s8a1 这个步进的命运是被 s8 的 10ms 探测器取消，等待它完成没有意义；哑标记让剧本继续走 teardown 方向的步进，被取消的步进完成时再补记 `<... completed>` 与 ERROR。两个标记加上 timeout 分层，八会话环的每一行输出都成了确定值——`expected/deadlock-hard.out:1` 的 `Parsed test spec with 8 sessions` 起步，逐行就是：步进回显、`<waiting ...>`、`<... completed>`、`ERROR: deadlock detected`。

比对机制与 regress 完全同源：编排后的输出对 `expected/` 逐字节比，`results/` 放实际输出。上一篇的证据学（results → diffs → 日志）在这里原样适用，只是证据从「SQL 输出」换成了「交错轨迹」。

## 5. 找样板：132 份 spec 的读法

树里现有 132 份 spec，每份都是一个并发行为的最小复现。找样板的路径有两条：

**按主题找。** 死锁一族除了八会话的 hard 版，还有两会话的 `deadlock-simple`、跨 `INSERT`/外键的 `fk-deadlock` 系；可见性看 `eval-pipeline-quantifiers` 一类，通知看 `async-notify`。文件名即索引。

**按「时序面」找。** 有的剧本刻意把交错压缩到最小——`async-notify.spec:7` 的注释自陈「大部分步进只用一个会话的自通知，因为这样把时序顾虑压到最小」。写自己的 spec 之前先读这类「最小时序面」的样本，学的是**少用会话**：能用自通知说清的就不开第二个连接，每个多余的会话都是一分不稳定性。

新手常见坑顺手钉三条。其一，NOTICE 与 WARNING 也是输出，也会进比对——别只盯着查询结果；其二，没有显式 `permutation` 就是全排列，两个会话各三步就是 720 条轨迹，跑不完也稳不住，**永远显式声明排列**；其三，需要在输出里看到「等待中」就要用阻塞标记，靠「运气上它刚好在等」写的期望，迟早有一天在慢机器上红给你看。

## 6. 动手：写一份最小 spec

把前五节收进操作单。给一个并发行为写 spec，五步：

1. **先在纸上写出交错轨迹。** 哪些会话、各做什么、关键交错点在哪一步——写不出轨迹说明行为本身还没想清楚，先别碰键盘。
2. **最小化会话与步进。** 每个会话必须有别的会话替代不了的理由；步进一段 SQL 只做一件事。
3. **把裁决交给配置。** 涉及「谁先怎么样」的竞态，找对应的 timeout/阈值参数（`deadlock_timeout` 这类）做数量级分层，别依赖调度顺序。
4. **声明显式排列**，必要的位置加阻塞标记；跑一遍，拿 `results/` 里的实际轨迹逐行核准，入 `expected/`。
5. **慢机器上重跑三轮**——并发剧本的 flaky 都在慢机器现形；红一次就回第 3 步找没钉死的时序。

接入方式两行：spec 进 `specs/`，`isolation_schedule` 加 `test:` 一行。注册规则、失败证据、期望核准，与 regress 全套共用——学完两套，第三套 TAP 换的只是「剧本」的载体。

## 7. 结尾

这份八会话剧本值得反复看的地方，不在死锁本身——死锁的机制在 L05 那章讲过了——而在**确定性是怎么被一层层造出来的**：timeout 分层裁决「谁发现」，显式排列裁决「按什么顺序走」，阻塞标记裁决「完成顺序怎么报」。三层各管一段竞态，合起来把一个本质随机的行为钉成了逐字节可比的规格。

下一套引擎管的地盘更靠外：工具的行为面与多节点拓扑。pg_basebackup 怎么测？一套「备份—传输—恢复」的流程，两三个节点，还有时间维度——这些用 SQL 期望文件和交错剧本都装不下，得把「装一套 PG、起一套集群」变成测试语句。读下一篇：[TAP 与 PostgreSQL::Test：从一个六十行的文件读起](../tap-cluster-node-testing/index.md)。
