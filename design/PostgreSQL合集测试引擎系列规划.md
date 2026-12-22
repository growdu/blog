# PostgreSQL 合集测试引擎系列规划

> 状态：规划稿（2026-12-22），**骨架与起步文已随本稿落地**（批次一、二合并为一个 commit）；L22.1–L22.3 与 P2 按批次补。  
> 范围：postgresql 合集新增一个系列（L22）。落地动了 `data/learning-path.json`（加系列与四个子阶段、起步文 `path_exact`）、系列目录页、起步文、知识树登记、归期与计数面量。

## 1. 为什么开这个系列

PostgreSQL 的测试引擎是内核工程里最成体系的资产，也是「读内核」与「改内核」之间的那道桥：

- **src/test/regress**（pg_regress）：两百多个 SQL 用例对着 `expected/` 做逐字节比对，是这套引擎的地基，也是所有行为变化最先被照出来的地方；
- **src/test/isolation**（isolationtester）：用 spec 描述多会话交错，把锁等待、死锁、快照可见性这类「跑一次一个样」的并发行为钉成可复现的用例；
- **TAP 测试**（`src/test/perl` 的 PostgreSQL::Test 加 `src/bin/*/t/`）：工具级行为用证明式输出测，一个 Cluster 从 initdb 到主备拓扑全程受控；
- **src/test/modules**：injection_points、test_custom_rmgrs 这类钩子型扩展，测试自己要的内核设施也住在源码树里。

站上 L01–L21 讲的是机制「是什么、为什么」；这个系列补的是**证明层**：「这些行为怎么被证明没被改坏」。给一处行为变化配上进得了 CI 的测试，是内核贡献的第一道工序——也是读源码时最常缺的那块拼图：**测试用例就是行为的可执行规格**。

## 2. 与既有内容的边界

| 既有内容 | 它讲的 | 新系列的分工 |
| --- | --- | --- |
| L19 性能剖析与基准 | 测**性能**（剖析器、基准工具） | 新系列测**正确性**：期望比对与并发编排，不碰基准方法 |
| L16 注入点与调试工具 | injection points 的**机制**与运行时观察 | 新系列讲注入点**当测试设施怎么用**，机制不重复，引用 |
| L17 扩展与插件机制 | 扩展怎么挂进执行路径 | test_decoding 等钩子型扩展在新系列里**作为测试基建出现**，插件机制本身在那边 |
| L13/L14/L15 复制三系列 | 复制**机制**源码 | 新系列的 TAP 实战拿复制行为当练习场，机制一句带过加链接 |
| L01 编译与调试 | 编译出来的是什么 | 新系列假设你会编译，`make check` 一句带过加链接 |

一句话：**既有内容讲行为本身，新系列讲行为的可执行规格。**

## 3. 系列定位

| 项 | 值 |
| --- | --- |
| 合集 | postgresql（不动合集结构，只加系列） |
| 系列 id | `L22`（末尾追加；两位写法；不重编号） |
| 目录 | `docs/source-tracks/postgresql/L22-testing/` |
| 标题 | 测试框架与回归验证 |
| 目标（goal） | 能读懂 PostgreSQL 怎么测自己：pg_regress 的期望比对、isolationtester 的并发编排、TAP 的节点管理用得起来，给一处行为变化配得上得了 CI 的测试 |
| 主线 | 不进 25 章主线链，`spine: []`，与 L20/L21 同为链外系列 |
| 归期 | p5（深水区），与 L20/L21 同期 |
| 版本坐标 | PG 18（REL_18_7）为基准；测试设施的版本沿革（TAP 何时引入、哪些版本扩张了覆盖）落笔前对官方文档与源码 git 历史核验，不凭印象写 |

规模感（REL_18_7 源码树实测，写作时可重跑刷新）：regress 237 个 SQL / 269 份期望输出、isolation 132 份 spec、`src/bin` TAP 96 个、recovery + subscription TAP 89 个、`src/test/modules` 约 48 个钩子型扩展。

## 4. 系列骨架：一个起步文位 + 三个「按引擎」子阶段

四套引擎按读者会用到的方式拆三个子阶段，子阶段用 L21 的 children 模式（learning-path.json 的 `children` 里逐篇 `path_exact`，系列页按 `stage_id` 分层）。

### L22.0 版图与骨架（起步文位，独立子阶段）

| # | 标题草案 | 回答什么问题 |
| --- | --- | --- |
| 1 | 测试引擎版图：make check 的世界 | PG 自己怎么测自己：四套引擎（regress / isolation / TAP / modules）各管哪一类行为，`check-world` 从哪些目录收测试，跑一套完整回归需要什么（临时安装、Perl 环境、时间量级）。**起步文**，给全系列当地图 |

### L22.1 pg_regress 回归套件

**子阶段目标**：能读懂 pg_regress 的驱动链路，为一处行为变化补出对的期望文件。

| # | 标题草案 | 回答什么问题 | 要点 |
| --- | --- | --- | --- |
| 2 | pg_regress：一条 SQL 的期望比对链路 | 一条回归用例从 schedule 到 diff 走完哪几步 | `parallel_schedule` 的编排、`sql/` 进 `expected/` 出、逐字节比对与差异怎么读（`results/`、diff 输出、失败时的 postmaster 日志）、`resultmap` 与平台/排序规则变体 |
| 3 | make check 的临时安装与 installcheck | 测试跑在一个什么实例上 | temp install 的生命周期、`installcheck` 对已有实例、两者能测到的东西差在哪、schedule 粒度（单 test 与 testrun） |
| 4 | 给行为变化补期望文件 | 改了一处行为，expected 该不该动、怎么动 | 判定「行为变化 vs 回归」的顺序、生成新期望的正确姿势、什么时候该怀疑测试而不是改结果（假阳性、顺序依赖、flaky 的常见来源） |

### L22.2 isolationtester 隔离测试

**子阶段目标**：能用 spec 描述并发行为，把一组锁等待或死锁场景钉进测试。

| # | 标题草案 | 回答什么问题 | 要点 |
| --- | --- | --- | --- |
| 5 | isolationtester：并发行为怎么被编排 | 一个 spec 从文本到多会话交错走完哪几步 | spec 结构（setup/teardown/session/step/permutation）、specparse.y 与 specscanner.l 的语法层、permutation 怎么驱动步进、notice 与输出比对 |
| 6 | 用隔离测试钉住一个并发场景 | 实战：写一个锁等待/死锁/可见性 spec | 从现象到 spec 的翻译法、不稳定交错的处置（blocking 语义、step 的等待点）、132 份既有 spec 里挑可读样板 |

### L22.3 TAP 工具级测试

**子阶段目标**：能用 PostgreSQL::Test 写工具级测试，把一条工具侧行为钉进测试。

| # | 标题草案 | 回答什么问题 | 要点 |
| --- | --- | --- | --- |
| 7 | TAP 与 PostgreSQL::Test：工具级测试的地基 | 证明式输出怎么被 prove 汇总、节点管理给什么 | TAP 协议本身、`PostgreSQL::Test::Cluster/Utils/BackgroundPsql` 的能力面、IPC::Run 依赖与平台约束、`src/bin` 与 `src/test/recovery`、`src/test/subscription` 的既有样板 |
| 8 | 用 TAP 写一个节点级测试 | 实战：从 initdb 到主备拓扑的受控集群 | Cluster 起停与日志、psql 断言与 BackgroundPsql 会话、把一条恢复/复制行为钉进测试、参数化与 skip 的取舍 |

### P2（按需追加）

| # | 标题草案 | 回答什么问题 |
| --- | --- | --- |
| 9 | test modules：测试自己要的内核设施 | injection_points、test_custom_rmgrs、test_aio 这类钩子型扩展怎么当测试设施用（注入点机制在 L16，引用不展开） |
| 10 | cfbot 与补丁的测试门槛 | 社区 CI 怎么跑一个补丁、flaky 怎么被标记与处理、测试进主线的现实标准 |

共 10 篇：8 篇核心 + 2 篇 P2。

## 5. 落地批次

| 批次 | 内容 | 交付物 |
| --- | --- | --- |
| 一、二（已落地） | 系列接线 + 起步文 | learning-path.json L22 + 目录页 + 篇 1 + 知识树 + 归期 + 数字字面量 + 台账，一个 commit |
| 三~五（已落地，2026-12-22 合并一笔） | L22.1–L22.3 各一篇正文 + test modules 升格为 L22.4 并落正文 | 比对链路（合并原篇 2/3/4）、死锁剧本解剖（合并原篇 5/6）、TAP 导读（合并原篇 7/8）、设施盘点（原 P2 篇 9 升格）；三篇进锚点密度白名单（TAP 篇为 Perl 锚点不进口径） |
| 六（已落地，2026-12-22） | L22.5 实战走场 | 《实战：给一个逻辑复制需求配测试》——虚构需求走完整配测试流程，样板取自树内 029/035/026 套件；新增 L22.5 子阶段 |
| P2 | cfbot | 社区 CI 与补丁的测试门槛，按需 |

每篇文章落地时的接线（L21 的套路直接沿用）：`learning-path.json` **两处** path_exact（stage 级 + 对应 child）→ commit → capture-dates → amend → `npm run sync` → bootstrap 派生 documents → validate → 一并 amend。

## 6. 系列接线清单（批次一、二，已按此执行）

1. `data/learning-path.json`：`stages` 追加 L22（id/dir/title/goal，`match` 用 `path_prefix` 指到 `L22-testing/`）+ 四个 `children`（起步文落 `L22.0` 的 `path_exact`，其余子阶段 `match` 全空，后续逐篇补）；顶部 `note` 追加一笔结构变更。
2. `docs/source-tracks/postgresql/L22-testing/_index.md`：新建系列目录页（title/description/cascade.categories/tags）。
3. 知识树：跑 bootstrap 派生 `content/series/postgresql-L22.json`（含子阶段）、`content/documents/postgresql-L22.json`（随起步文）并刷新 `collections/postgresql.json` 的 `series_order`（策展字段保留）。不手写。
4. `data/journey.json`：`postgresql/L22` 归入 p5。
5. `data/date-overrides.json`：起步文日期，commit 后 capture-dates、amend 收同一笔。
6. 系列数字字面量：`agent.md` 与 `README.md` 里的「N 个系列」、`tests/test_journey_path.py` 的 `len(stages)` 断言，随实况 +1（落地时基线是 136 → 137；ai-stack 批次把基线推到 135，并发的 reflections 批次推到 136）。
7. `review/scope/` 台账：`sync-review-scope.py` 整表重算（新系列目录页进桶 1，起步文进桶 5）。
8. 跑测试：`build-journey --check` + `build-knowledge validate --check-coverage` + `pytest tests/ -q`。

另有两处顺手改：合集入口 `docs/source-tracks/postgresql/_index.md` 的系列清单加 L22 一行；配色**不动**（系列复用合集配色）。

## 7. 待核验事实清单（写每篇前逐条过）

规划里的能力描述按公开常识与本机 REL_18_7 源码树写的，**落笔前必须逐条对官方文档/源码核验**，核不出可靠来源的不写：

- 测试设施的版本沿革：TAP 何时引入、`src/bin` 全覆盖到哪个版本、isolationtester 何时进树、`make check-world` 的组成变迁（篇 1/7 的地基）；
- meson 与 autoconf 两套构建下的测试入口差（`meson test` vs `make check`），PG 16+ 的现状（篇 1）；
- `resultmap` 与排序规则/平台变体的现行清单（篇 2）；
- temp install 的具体组成与 `installcheck` 的先决条件（篇 3）；
- spec 语法的现行能力面（permutation 之外还有什么、blocking 语义的准确边界——对 `specparse.y`/`isolationtester.c` 核）（篇 5/6）；
- PostgreSQL::Test 各模块的现行 API 与 IPC::Run 的平台约束（篇 7/8）；
- injection_points、test_custom_rmgrs、test_aio 各自挂在什么钩子上（篇 9，机制问题回 L16 核）；
- cfbot 的运行方式与标记 flaky 的现行做法（篇 10）。

## 8. 不做的事

- **不写成测试教程**：怎么用 pgTAP / unit test 框架写应用层测试不在范围——这个系列讲的是 PG **源码树自带**的测试引擎；
- 不展开 CI 平台搭建（自建 runner、GitHub Actions 配方）——篇 10 只讲社区现状；
- 不动 25 章主线链与既有 permalink；
- 不在 L13–L17、L19 既有文章里扩写——新系列自成一体，交叉点用链接；
- flaky 的具体用例点名克制写：点名的案例要核到当时邮件列表/commit 再落笔，不凭印象说「某个测试经常挂」。
