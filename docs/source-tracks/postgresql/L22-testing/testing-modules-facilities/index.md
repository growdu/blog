---
description: "src/test/modules 里约 48 个测试自用扩展的用途地图：注入与干预、行为模拟与替身、数据结构单元测试、工具面测试、新机制演练场五类，并以 injection_points 为例拆注入设施的生命周期与真实用例。"
tldr: "test modules 不是第五种测试引擎，是前三套引擎消费的设施。约 48 个扩展按用途分五类：注入干预（injection_points）、替身模拟（test_custom_rmgrs、worker_spi）、内部数据结构单元测试（test_rbtree 一族）、工具面测试（test_pg_dump）、新机制演练场（test_aio）。要够到内核的异常路径，先找现成挂载点。"
difficulty: 3
---

# test modules：测试自用的内核设施

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。`src/test/modules` 的用途地图：按「测试要什么」分五类盘点代表性扩展，深挖 injection_points 的生命周期（attach/run/wakeup/detach）与它在 recovery 套件里的真实用例，附「自己的测试要不要动 modules」的判断口径。PostgreSQL 18（REL_18_7）为基准，行号锚点核于本机源码树 | 2026-12-22 |

> 本文是「测试框架与回归验证」系列 L22.4 的正文，也是版图上四套引擎的收尾。前三篇的引擎各有剧本载体，这一篇的东西不是引擎——先把这个误解拆掉，再谈它是什么。

## 0. 先立一个问题：正常流程走不到的路径怎么测

内核里有大量代码，正常流程永远走不到：WAL 写入中途磁盘满的恢复分支、复制槽在崩溃瞬间的状态、自定义资源管理器的重放路径、后台进程被 send 一个罕见信号时的清理。SQL 层够不到它们，交错编排也编排不出「内核内部第 300 行恰好失败」。

要让测试够到这些路径，只有一个办法：**预先把钩子装进内核**，让测试能从外部触发「在指定位置做指定的事」。`src/test/modules` 的约 48 个扩展就是这些钩子的家。起步文给过它一句话的位置（「测试自己要的内核设施」），这一篇把它拆开：它们是什么、分几类、怎么用，以及——最重要——注入点这套设施的完整生命周期。

**一句话主旨**：test modules 不是第五种测试类型，是**被**前三套引擎消费的设施；按用途分五类，其中注入点设施（injection_points）是够到任意内核挂载点的通用入口——43 个挂载点已经埋在内核里，多数异常路径测试要做的只是「挂上去、触发它、验证行为」。

**读者起点**：读完前三篇的水平。注入点的**机制**（注册、共享内存加载、执行路径）是 L16 那篇[注入点与调试工具](../../L16-utils/learning-path/25-injection-points-and-debugging.md)的主题，本文不重复，只在「当测试设施怎么用」处引用。

## 1. 先拆误解：modules 不是第五种引擎

树里的证据直接可查。`test_predtest` 是一副 regress 的形状——`sql/` 放用例、`expected/` 放期望，跑法走 pg_regress（它暴露的 SQL 函数实现在 `src/test/modules/test_predtest/test_predtest.c:29`）；`worker_spi` 与 `test_custom_rmgrs` 各带 `t/` 目录，是 TAP 套件。也就是说，**modules 里的扩展自身不规定测试方式**：扩展只是代码，被哪套引擎消费、怎么消费，取决于测试怎么写。

边界顺手钉两个。其一，最有名的 `test_decoding` **不在** `src/test/modules`，在 `contrib/`——它虽姓 test，身份是「输出插件的示例实现」，被 logic decoding 的测试当被测物用，不归这棵树管。其二，modules 里的扩展不是给用户装的——control 文件与 Makefile 都在，但你不会在任何生产库见到它们；它们的存在理由就是测试。

所以这一篇的组织方式不是「每个 module 一节」，而是按**测试的需求**分五类，每类挑代表讲「它替测试解决了什么」。

## 2. 五类设施，按需求盘点

**注入与干预类。** 代表是 `injection_points`（下一节深挖）与 `delay_execution`（用 planner 钩子把一条查询按指定延迟挂起来，`src/test/modules/delay_execution/delay_execution.c:42`，制造「这条 SQL 正在执行中」的窗口）。这类设施回答的需求是：**测试要够到某个精确的位置或时点**。

**替身与模拟类。** `test_custom_rmgrs` 注册一个自定义 WAL 资源管理器（模块壳在 `src/test/modules/test_custom_rmgrs/test_custom_rmgrs.c:27`），替测试验证自定义 rmgr 的整套协议；`worker_spi` 是后台进程的样板替身（worker 主循环在 `src/test/modules/worker_spi/worker_spi.c:134`，模块装载在 `src/test/modules/worker_spi/worker_spi.c:302`），验证动态后台 worker 的生命周期；`test_oat_hooks`、`test_rls_hooks` 是钩子替身，让测试观察到钩子被调用的完整序列。这类回答的需求：**测试要一个「按剧本行动」的假想角色**。

**内部数据结构单元测试类。** `test_rbtree`、`test_radixtree`、`test_integerset`、`test_tidstore`、`test_lfind`、`test_dsa`、`test_slru`——一整族「直接调内部 C API」的单元测试，把红黑树、基数树、整数集合这些内部数据结构的边界行为（插入、迭代、内存耗尽）钉死。这类回答的需求：**测试要绕过 SQL 层直接戳内部函数**。这是四套引擎都做不到的事，也是这棵树最接近传统「单元测试」的一角。

**工具与接口面类。** `test_pg_dump` 专测 pg_dump 的选择与过滤逻辑（用大量对象组合验证 dump 出对的子集）；`libpq_pipeline` 测 libpq 的流水线模式；`test_extensions` 测扩展的安装/升级/删除行为；`test_escape`、`test_json_parser`、`test_regex`、`test_parser` 各钉一个库级组件。这类回答的需求：**测试要覆盖一个组件的组合面**——组合面用 regress 的 SQL 表达不了时（dump 的对象选择、libpq 的消息时序），就住进来。

**新机制演练场类。** PG 18 的 `test_aio` 是正在成形的异步 IO 的专属测试；`test_dsm_registry`、`test_custom_types`、`test_ddl_deparse`、`xid_wraparound` 各自伴随一个新机制或历史顽疾。这类回答的需求：**新机制从第一天起就要有测试跟着长**——机制进内核，它的 module 同步进树，二者不分家。

## 3. 深挖一个：injection_points 的生命周期

五类里最通用的是注入点，值得整节展开。它的内核侧入口是一个宏：`src/include/utils/injection_point.h:17` 在 `USE_INJECTION_POINTS` 编译开关下定义 `INJECTION_POINT_LOAD`（展开在同文件 `src/include/utils/injection_point.h:18`），`INJECTION_POINT` 本体在启用时展开为 `InjectionPointRun`（`src/include/utils/injection_point.h:19`）、停用时展开成什么都不做的空语句（`src/include/utils/injection_point.h:24`）——**挂载点是写死在内核代码里的具名位置**，编译期存在、运行期按名字查表。树里已有 43 个这样的挂载调用，挑三个感受一下位置的性质：提升后的 WAL 段清理点（`src/backend/access/transam/xlog.c:6178`）、checkpoint 移除旧 WAL 前（`src/backend/access/transam/xlog.c:7347`）、创建重启点（`src/backend/access/transam/xlog.c:7733`）。每一个都是「正常流程会经过、但恰好在这里出错的行为极难用外部手段制造」的位置。

测试侧的消费面是一个 SQL 扩展，六条函数（`src/test/modules/injection_points/injection_points--1.0.sql:11` 起：attach 在 `src/test/modules/injection_points/injection_points--1.0.sql:11`、load 在 `src/test/modules/injection_points/injection_points--1.0.sql:22`、run 在 `src/test/modules/injection_points/injection_points--1.0.sql:32`、cached 在 `src/test/modules/injection_points/injection_points--1.0.sql:43`、wakeup 在 `src/test/modules/injection_points/injection_points--1.0.sql:54`、set_local 在 `src/test/modules/injection_points/injection_points--1.0.sql:65`）。生命周期四步：

**挂载**——`injection_points_attach`（实现在 `src/test/modules/injection_points/injection_points.c:343`）把「挂载点名 + 动作」登记进共享内存；挂了之后，内核执行到那个具名位置就会执行登记的动作。**触发**——动作里最常用的是 `error`：执行到挂载点直接抛错，模拟「这里失败了」；测试要的就是这个失败。**放行**——`injection_points_wakeup`（`src/test/modules/injection_points/injection_points.c:454`）唤醒在挂载点等待的测试进程：attach 时动作可以选 `wait`，内核线程停在挂载点，等测试在另一个会话里完成前置操作后由 wakeup 放行——这是造「精确窗口」的手段。**卸载**——`injection_points_detach`（`src/test/modules/injection_points/injection_points.c:514`），外加进程退出时的兜底清理（`src/test/modules/injection_points/injection_points.c:200`）。

两个辅助函数补全语义：`injection_points_load`（`src/test/modules/injection_points/injection_points.c:390`）在多进程环境里显式把挂载点加载进当前进程（挂载点的执行表按需加载，跨进程可见性靠共享内存），`injection_points_cached`（`src/test/modules/injection_points/injection_points.c:431`）测「已缓存进本进程」的分支——注入点设施自己也有要测的边界。执行入口 `injection_points_run` 与进程内设置 `injection_points_set_local` 的实现在 `src/test/modules/injection_points/injection_points.c:408` 与 `src/test/modules/injection_points/injection_points.c:494`。

**真实用例**看 recovery 套件怎么用它：测「手动创建的逻辑复制槽失效」的剧本里，两处 `SELECT injection_points_attach('skip-log-running-xacts', 'error')`（`src/test/recovery/t/035_standby_logical_decoding.pl:263` 与 `src/test/recovery/t/035_standby_logical_decoding.pl:810`）——挂一个「跳过 running-xacts 日志」的 error 注入，让检查点在关键位置失败，从而逼出槽失效的行为。这个用例里看不到任何「等运气」的成分：失败的位置、时机、动作全是输入。

机制层的展开（挂载点怎么注册进共享内存、执行路径上 `INJECTION_POINT` 宏的展开与开销）归 L16 那篇，此处只留一个测试视角的注脚：挂载点是**零成本设计**——没挂载时查表为空直接穿过，这也是它敢埋进 xlog 这类热路径的前提。

## 4. 判断口径：自己的测试要不要动 modules

给一处行为写测试时，按这个顺序找入口：

1. **先找现成挂载点。** 43 个挂载点覆盖了 WAL、复制、快照、SLRU 的关键路径——grep `INJECTION_POINT(` 看有没有你要的位置；有，测试里 attach 就够，零内核改动。
2. **挂载点没有，但行为能用 SQL 触发**——回到前三套引擎，regress/isolation/TAP 的世界已经够大，别为「SQL 够得到的事」动内核。
3. **确实要新挂载点**——加一行 `INJECTION_POINT("名字", ...)` 到目标路径。这是内核改动，按内核贡献的规矩走：名字要有语义（看 xlog 那三个例子，名字就是行为描述）、进主线要过社区评审。
4. **最后才是新 module**——为一个测试开一个新扩展的维护成本最高（control、SQL 面、C 代码、两套构建系统的注册一样不能少，`test_custom_rmgrs` 目录里那一套文件就是清单）。能并进既有 module 的不新开。

反方向的一条纪律同样重要：**modules 里的代码也要守规矩**。它们随主线编译（`USE_INJECTION_POINTS` 这类开关控制的是挂载点宏，不是 module 本身），编译不过、内存泄漏、平台不兼容，一样拦整个构建——「反正是测试代码」在这里不是免责牌。

## 5. 结尾：四套引擎的拼图齐了

到这里，起步文那张版图可以合上了：regress 管 SQL 语句层的期望比对，isolation 管交错下的并发行为，TAP 管工具与集群拓扑，modules 给前三套递上够到内核内部的钩子——四块各管一段，拼起来是「PG 的行为怎么被证明」的完整回答。读内核时多一个动作：看到一段拿不准语义的路径，先 grep `INJECTION_POINT(` 与 `src/test/`，**大概率已经有一份可执行的规格在那里等你看**。

系列后续还剩一篇 P2（社区 CI 与补丁的测试门槛，cfbot 怎么跑一个补丁、flaky 怎么被标记），按需展开；「给一处行为变化配测试」的选型表在起步文 §5，四篇正文各自是表里一行的完整展开。
