---
description: "拿一个虚构但典型的逻辑复制需求（订阅端冲突自动跳过）走一遍完整的配测试流程：先拆行为选引擎，再逐站写用例——regress 管 SQL 面、subscription TAP 管端到端剧本，isolation 与 modules 为什么零份额，以及跑核与提交形态。"
tldr: "需求进来先拆行为再选引擎：选项的 SQL 面进 regress（subscription.sql 的形状），冲突跳过的端到端语义进 subscription TAP（拓扑、冲突制造、wait_for_log、计数断言），生效时序靠 poll_query_until 而非 sleep。isolation 与 modules 零份额也是答案的一部分。"
difficulty: 3
---

# 实战：给一个逻辑复制需求配测试

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。以一个虚构的逻辑复制需求（订阅端冲突自动跳过）为主线走一遍配测试的完整流程：行为拆解与引擎选择、regress 的 SQL 面份额、subscription TAP 的端到端剧本（全部样板取自 REL_18_7 真实测试文件）、跑核顺序与提交形态。需求是虚构的，文中每一件测试基建与每一处行号锚点都是真的 | 2026-12-22 |

> 本文是「测试框架与回归验证」系列的收官实战。前四篇各拆一套引擎，这一篇把它们合起来用一次：需求进来，从拆行为到组提交走完。**需求是虚构的**（树上没有这个功能），但每一段测试代码的形状、每一处行号锚点都对着 REL_18_7 真实文件核过——看懂这一篇，换任何复制类需求，流程原样可用。

## 0. 需求：把手动跳过变成自动跳过

**需求 R（虚构）**：给订阅端加一个选项，检测到 apply 冲突时自动跳过冲突事务并继续复制，替代现在的手动流程。

为什么说这个需求「典型」？因为它的**现状**在树里全看得见。今天订阅端撞上冲突（比如发布端 UPDATE 的键在本地已存在），apply worker 停下来，运维要手动走一圈：翻订阅端日志找到错误事务的结束 LSN、`ALTER SUBSCRIPTION ... SKIP (lsn = ...)` 跳过、再恢复订阅。这圈手工活的完整剧本，树里的测试 `029_on_error.pl` 每一步都在教（`src/test/subscription/t/029_on_error.pl:19` 起的 `test_skip_lsn` 子例程）：轮询订阅已停（`:26` 的 `subenabled = FALSE`）、从日志抠出 finish LSN（`:31` 的 `slurp_file` 加正则）、执行 SKIP（`:39`）、插一条非冲突数据验证复制恢复。

而「after」世界的地基也在树里：冲突日志是结构化的（`src/backend/replication/logical/conflict.c:126` 的 `conflict detected on relation ... conflict=<类型>`），每类冲突有独立计数（`pg_stat_subscription_stats` 的 `confl_insert_exists` 这类列，`src/test/subscription/t/026_stats.pl:146` 在断言它们）。需求 R 要做的，就是把这三种已有材料接成一条自动路径。

**一句话主旨**：配测试的第一步不是打开编辑器，是把需求拆成行为类型、让每类行为找到自己的引擎——R 拆下来是「选项的 SQL 面、跳过的端到端语义、参数生效时序、跳过的原子性」四段，主战场在 subscription TAP，regress 拿小额，isolation 与 modules 零份额，而零份额也是答案的一部分。

**读者起点**：读完前四篇的水平。懂逻辑复制的概念即可（[逻辑复制主线章](../../L14-replication-logical/learning-path/13-logical-replication.md)够用）；文中引用的三个测试文件都在 REL_18_7 树里，可对照打开。

## 1. 第一步：拆行为，选引擎

起步文的选型表问的是「动了哪类行为」。R 拆成四段，逐段过表：

**行为 A——选项的 SQL 面。** `CREATE/ALTER SUBSCRIPTION ... WITH (skip_conflicts = ...)` 的解析、权限、事务块限制、非法取值的报错。这是「一条语句跑下去服务器答应什么」——regress 的地盘。份额小但躲不掉：错误信息文本是行为的一部分（上一篇 regress 篇讲过）。

**行为 B——跳过的端到端语义。** 冲突发生 → 自动跳过 → 复制继续 → 后续事务不丢。这是「发布端改了什么、订阅端变成什么」的验证，横跨两个实例、要等 apply worker 这个后台进程干活——TAP 的地盘，而且是 `src/test/subscription/` 这棵套件的正中央。

**行为 C——参数生效时序。** 选项变更要落到**正在运行**的 apply worker 上。涉及并发，但先想清楚是不是 isolationtester 的那类并发：isolationtester 驱动的是**同一实例上的受控会话**，靠阻塞判定与排列驱动交错；apply worker 是不可受控的后台进程，不吃 spec 也不吃排列。模型对不上，就是零份额——并发面仍在 TAP 里，靠轮询断言生效（§4 展开）。

**行为 D——跳过的原子性。** 跳过必须推进到**整个冲突事务**的结束 LSN，不能半事务：冲突事务之后的好事务必须照常落地。这段听起来要注入点（「让内核在这里精确失败」），实际上不用——冲突本身就是确定性可制造的：订阅端预插一行同键数据，apply 必然撞上。**能从外部确定性制造的失败，不需要往内核里装钩子**。modules 零份额。

四段合起来：主战场 subscription TAP（B、C、D），regress 小额（A），isolation、modules 零额。**四套引擎只有两套进场，是这道选型题的正确答案**——选型表的价值在判断，不在凑数。

## 2. 行为 A：regress 的份额

树里 `src/test/regress/sql/subscription.sql` 就是行为 A 的现成形状：它测的全是 SQL 面——角色权限、语法错误、事务块限制（`src/test/regress/expected/subscription.out:22` 那条 `cannot run inside a transaction block` 就住在这份期望里），**一行真正的复制都不碰**。

给 `skip_conflicts` 写行为 A 的用例，就是往这份文件加段落，形状照抄邻居：

```sql
-- fail - invalid value for skip_conflicts
CREATE SUBSCRIPTION regress_testsub CONNECTION 'foo'
    PUBLICATION testpub WITH (slot_name = NULL, skip_conflicts = 'maybe');
-- ok - valid boolean
CREATE SUBSCRIPTION regress_testsub CONNECTION 'foo'
    PUBLICATION testpub WITH (slot_name = NULL, skip_conflicts = true);
ALTER SUBSCRIPTION regress_testsub SET (skip_conflicts = false);
```

期望文件里对应错误文案逐行入 `expected/`。这里有个上一篇讲过的纪律直接复用：**错误信息文本是期望文件的组成部分**，选项校验的每条报错文案都要逐字核准——它将来就是用户看到的东西。

行为 A 在 regress 里的边界也要说清：**为什么不能顺手把真复制也测了？** pg_regress 是单实例世界，没有「发布端加订阅端」的拓扑；更要命的是 apply worker 是异步后台进程，产出不可逐字节比对——把异步行为塞进逐字节期望，等于把上一篇好不容易钉死的世界重新打湿。regress 拿 SQL 面，语义行为让给 TAP，这个分工不是偷懒。

## 3. 行为 B：TAP 主战场的完整剧本

端到端用例落进 `src/test/subscription/t/`，一个新文件，骨架四段——每一段都有树里的现成样板对着抄。

**拓扑。** `035_conflicts.pl` 的开头就是标准拓扑：发布端 `init(allows_streaming => 'logical')`（`src/test/subscription/t/035_conflicts.pl:16`），订阅端普通 init；两边建同构表，发布端 `CREATE PUBLICATION`、订阅端 `CREATE SUBSCRIPTION`，然后**等初始同步完成**——`wait_for_subscription_sync`（`src/test/subscription/t/035_conflicts.pl:56`，实现在 `src/test/perl/PostgreSQL/Test/Cluster.pm:3454`）。上一篇讲过等待必须是条件驱动的，这里就是那个规矩在复制场景的专用形态。

**制造冲突。** 不需要任何钩子：订阅端先插一行 `INSERT INTO conf_tab VALUES (2,2,2)`，发布端再插 `(2,3,4)` 推下去，apply 撞键必然失败。同一个键、两行不同数据，冲突类型与冲突内容完全确定——这就是行为 D 说的「外部可确定性制造的失败」。

**断言。** 三样证据对应三组断言，全部有现成样板：

- **日志**：`wait_for_log` 拿正则等日志出现（`src/test/subscription/t/035_conflicts.pl:79`，实现 `src/test/perl/PostgreSQL/Test/Cluster.pm:3488`）；035 的正则精确到 `conflict=multiple_unique_conflicts` 与每一行的键值细节。R 的用例同样等 `conflict=insert_exists` 出现，外加新行为的标记。基准偏移用 `-s logfile` 记文件长度再传入（`src/test/subscription/t/035_conflicts.pl:73`），避免读到上一段的旧日志。
- **计数**：`pg_stat_subscription_stats` 查 `apply_error_count` 与对应冲突类型的计数（`src/test/subscription/t/026_stats.pl:146` 的多列断言是现成形状）。自动跳过的世界里断言翻过来：**worker 不停**（`subenabled` 保持 TRUE，与 `029_on_error.pl:26` 那句「等订阅已停」形成精确对照——before 等它停，after 等它不停），同时冲突计数照样 +1——跳过是行为，不是隐身。
- **复制继续**：发布端随后插一条非冲突行，轮询订阅端查到它（`029_on_error.pl` 的 `test_skip_lsn` 用同款判据验证手动 SKIP 之后复制恢复，`src/test/subscription/t/029_on_error.pl:39` 是它的 SKIP 语句）。R 的用例把这套判据接在自动跳过后面——**跳过之后的世界必须继续转**，这是这类功能最容易漏测的部分。

三段连起来，行为 B 的一个用例就是：「制造冲突 → 等日志（自动跳过标记）→ 断言订阅未停 → 断言计数 → 插新行 → 轮询订阅端收到」。跑一遍读 `results/` 与订阅端日志，核准每行输出再定稿——期望核准的手艺，从 regress 一路用到这里。

## 4. 行为 C 与 D：时序与原子性

**生效时序。** 现有 SKIP 的参数处理在 `src/backend/commands/subscriptioncmds.c:1548`（`:1552` 的注释写明当时只认 LSN 选项）——R 加的新选项走同一条 ALTER 路径。测试关心的是「ALTER 发出之后，运行中的 worker 何时按新参数行事」。写法是上一篇 TAP 篇那条老规矩：**条件驱动的等待**。改动选项后 `poll_query_until` 轮询某个可观测面（`pg_subscription` 的新列、或新参数下的行为差异），等到条件成立再断言下游行为；固定 sleep 在这里比在别处更危险——apply worker 的反应时间横跨数量级。

**原子性。** 这是 R 最值得多写一个用例的地方：发布端连发**三个事务**——第一个制造冲突、第二三个是干净事务。自动跳过如果实现成了「跳过冲突语句」而不是「跳过冲突事务」，第二三个会跟着丢。用例断言：冲突被跳过、订阅端最终三行里有两行落地、缺失的恰是冲突事务的那些行。失败注入不需要模块（§1 的判断），但**边界断言要自己想到**——「跳过多少」的语义只有用多事务序列才能钉住。

**跑与核。** 单文件调试用 `PROVE_TESTS`：`make check PROVE_TESTS='t/035_conflicts.pl'` 这种形式是构建系统内建的支持（`src/Makefile.global.in:505` 的 prove_check 定义里那个 `$(if $(PROVE_TESTS),...)`），只跑指定脚本、临时实例照旧全套起停。定稿前慢机器重跑三轮——订阅套件的 flaky 几乎全在等待条件写宽了或写窄了。

## 5. 提交形态与最后一道核对

PG 社区的规矩：**内核改动与测试同一个 commit**——评审的人要同时看到行为与它的规格，cfbot 拉起分支跑的也是这个组合（这是系列 P2 篇的主题，此处只立规矩）。落到 R 上，一笔 commit 里应当有：内核的选项解析与 apply 路径改动、regress 的 SQL 面用例、subscription 的新 TAP 文件、以及（如有必要）现有套件里被新行为影响的期望更新。

提交前最后一道核对，是这四篇反复出现的那个动作的收束版：**把你写的测试跑红一次**。注释掉内核里的跳过逻辑再跑 TAP 用例——日志断言应该超时、订阅未停的断言应该翻红。一个从没红过的测试什么都没证明；红得其所，再恢复内核让它转绿，这份测试才第一次拥有了证明力。

## 6. 结尾：系列合上

从起步文的版图到这一篇的走场，这个系列的闭环是：**四套引擎是一张选型表，表上的每一格都对应一类行为，配测试的功夫全在「先问动了哪类行为」这一问上**。R 这道题问出了两套进场、两套零份额——零份额不是省事，是判断；判断完剩下的就是把进场那两套的样板抄对、把等待写成条件、把边界断言想全、让测试先红一次。

树上没有 R 这个功能，但 029、035、026 这三个文件里躺着的全是 R 的零件：手动跳过的剧本、结构化的冲突日志、按类型计数的仪表。读内核时多做一步——看到一个需求的「现状」部分，先去测试树里找它的可执行规格；找不到的，往往就是你要写的那部分。系列后续按需补一篇社区 CI（cfbot）与补丁测试门槛，见篇目规划；四套引擎的展开各在[起步文](../testing-engine-map/index.md) §7 的指路清单里。
