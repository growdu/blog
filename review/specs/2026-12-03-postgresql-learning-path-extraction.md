# 设计：把 PostgreSQL 从「历史赛道」抽成一条能读下去的源码学习路径

日期：2026-12-03
状态：待批准
作者：growdu × Claude

---

## 〇、一句话结论

**这条线的原料早就在了。** `docs/source-tracks/postgresql/*/learning-path/01…14` 这
14 章（2026-08-18 同批写的，合计 11 721 行）已经是一条完整的 PostgreSQL 源码主线，
体例（目标 + 架构图 + `src/...` 路径 + C 结构体）离 pgvector 只差「版本坐标」和
「边界与小结 / 引用」两节。

「太杂、没有体系」不是内容不够，是**四件事叠在一起**：

1. **赛道被降级** —— `data/learning-path.json` v3 把 `postgresql` 放进了 `history`，
   首页看不到它，`/learning/postgresql/` 只是个二级页面；
2. **分层不是教学轴** —— 8 个层目录是「按主题堆料」（L7 逻辑复制占 77 篇 = 全线 37%），
   不是「按学习顺序」；而真正的顺序（14 章）被打散进这 8 个层里；
3. **页面把料平铺** —— `/learning/postgresql/` 每段按路径字母序列出全部文章
   （L1 27 篇、L7 82 篇），主线章节和草稿混排，读者看不出先读哪篇；
4. **体例不齐** —— 207 篇里 79% 没有 `title`、0 篇有 `cascade.categories`，
   4 种命名形态并存，只有 40 篇达到「函数名 + 行号」标准。

**抽取方案 = 一条主线（8 段 × 起步文/进阶文 = 16 篇）+ 一个资料区（其余 ~190 篇降级）
+ 一批移出（内部设计文档 / 跑题 / 重复）。**

主线的骨架已经在仓库里，这活主要是**策展 + 搬家 + 改体例**，不是从零写。

---

## 一、事实基线（2026-12-03 实测）

| 事实 | 数值 | 怎么测的 |
| --- | --- | --- |
| `docs/source-tracks/postgresql/` 文章数 | **207 篇**（另 2 个 `.html` 附件） | `find … -name '*.md'`（排除 `_index.md`） |
| 站点计数 | **215** | 209 个文件 + 6 个视频内容单元（`video/`） |
| 层目录 | 8 个（`L1-getting-started` … `L8-extensions-perf`） | `ls docs/source-tracks/postgresql/` |
| 命名形态 | **4 种并存**：目录型 98 / 平铺中文名 72 / 子目录中文名 23 / `learning-path/NN-slug.md` 14 | 逐篇分类 |
| 最厚的一层 | **L7 逻辑复制与流式 77 篇（37%）** | 逐层计数 |
| 内部设计文档 | **20 篇**（`L7/ai_coding/` 8、`sqlserver/` 6、`logical_parallel_apply/` 3、`pa_decode/` 3） | 内容是 PolarDB/SQL Server 兼容项目的评审记录 |
| 跑题文章 | **11 篇**（`macos安装mysql.md` 装 MySQL、`taos基本使用.md` 是 TDengine、`polardb竞争力分析.md` 是竞品营销…） | 逐篇读 |
| 早期草稿/占位 | **84 篇**（含 6 行、5 行的「内容还在整理」） | `wc -l` + 人工 |
| 同题重复簇 | **15 组**（行锁 2、ReorderBuffer 3、Apply Parallel Worker 5、逻辑复制 DDL 20+…） | 逐篇比对 |
| 达到「函数名 + 行号」标准的文章 | **40 篇**（含 ≥20 处 `file.c:NNN` 形式），其中 **23 篇挤在 L7** | 逐篇 grep |
| 「伪深挖」 | **12 篇 `*-deep-dive/`** 只有文件名没有行号（citus / pgaudit / pgbackrest / pgvector…） | 逐篇 grep |
| 主线章节 | **14 篇**，合计 **11 721 行**，全部固化在 `2026-08-18 15:39:32` | `find … -path '*/learning-path/*.md'` |
| 主线章内部交叉引用 | **778 处** `N.M` 形式 + 5 处「第 N 章」 | grep |
| front matter | 8 种组合；**159/207 只有 `description`**；**0 篇有 `cascade.categories`** | 逐篇 |
| 赛道位置 | `data/learning-path.json` v3 的 **`history.tracks`** 里 | 读 JSON |
| 站点现状 | `/learning/postgresql/` 页面**存在**（history 二级页），8 段、215 篇平铺 | `public/learning/postgresql/index.html` |
| 正文里指向它的链接 | **16 处** `/learning/postgresql/`（根 `_index.md` 12 处 + `postgresql-community-gems` 3 处 + 1 处） | grep |
| 根 `_index.md` 里的 `.html` 形态链接 | **92 条**（与 `permalink: :year/:month/:day/:title/` 不符，构建后是死链） | grep |
| 成长路线里的位置 | `data/journey.json` p4「走进内核」引 `postgresql/L1…L6、L8`，p5「深水区」引 `postgresql/L7` | 读 JSON |

### 1.1 顺带查出来的两个现状问题（与本次抽取直接相关）

1. **pgvector 赛道还没上线。** `docs/source-tracks/pgvector/` 有 10 篇文章，
   `data/learning-path.json` 里也有这个赛道，但 `source/_posts/` 里没有它 ——
   跑一次 `npm run sync` 才会发布。也就是说，**我们要模仿的那个「样板」现在站上还没有**，
   `/learning/` 总览页的 7 张卡片里也没有 pgvector。
2. **`python3 tools/build-learning-path.py --check` 现在是红的**：

   ```
   语料对不上：docs/ 和 source/_posts/ 不是同一批文章
     源码树里没进产物的：source-tracks/pgvector/L1-types-and-distance/… （10 条）
   ```

   同一个原因。**动手抽 PostgreSQL 之前得先把它抹平** —— 否则后面的每一道验收都在一个红的基线上跑。

---

## 二、诊断：为什么「杂」

### 2.1 层次是「主题堆料」，不是「教学顺序」

现在的 8 层是按知识主题分的（存储 / 索引 / 事务 / WAL / 复制 / 逻辑复制 / 扩展），
这本身没错 —— 问题是它**同时承担了「学习路径的阶段」这一个角色**。
后果有三：

- 编号主线（01–14）与层编号**互相打架**：01,02→L1；03→L3；04,05→L2；06,08→L4；
  07→L3；09,11→L5；10,14→L8；12→L6；13→L7。
  **按层读会打断主线，按主线读会跨层乱跳。**
- **层内主题互相渗透**：L3 里躺着一篇逻辑复制的 Stream 执行，
  L4 里躺着一篇逻辑复制的 `RUNNING_XACTS`，L6 里躺着一篇 5 行的逻辑解码占位。
- **层内没有编排**：`_index.md` 的「本系列文章」只是按路径字母序的全量清单，
  L7 那张 77 行的表里，「逻辑复制源码分析」和「postgresql-snapbuild-deep-dive」并排躺着。

### 2.2 段与段之间的「体量」严重失衡

L1 27 · L2 16 · L3 14 · L4 9 · L5 13 · L6 21 · L7 77 · L8 30。
其中 L5 有 **69% 是占位草稿**（13 篇里 9 篇，含 6 行和 5 行的「内容还在整理」），
L6 有 **4 篇转载 + 15 篇零散草稿**。L7 一层吃掉全线的 37%。

### 2.3 规范不齐，让「体系」无从体现

- 4 种命名形态并存（目录型 / 中文名平铺 / 中文名子目录 / `NN-slug.md`）；
- 79% 的文章没有 `title`（标题靠 H1 或文件名兜底，段页里的链接文字因此千奇百怪：
  `- [tcpdump -i eth1 -s0 -nnX -w startup_trust.cap]`、`- [一、结论（先说清楚）]`）；
- 0 篇有 `cascade.categories` —— 分类链断在这一层；
- L1 的 `_index.md` 自述「**这一阶段不碰源码细节**」，而这一层里有 5 篇硬核源码深挖，
  另有 8 篇历史/选型/职业规划（「18 个月成为内核开发者」这类）—— 自述与内容直接矛盾。

### 2.4 深度标准不统一

40 篇达到「函数名 + 行号」（pgvector 标准），84 篇是草稿，12 篇是**挂着 `deep-dive` 名字的
架构讲解**（只有源文件名 + 一堆 SQL 示例，没有一行号）。不区分这三种，读者分不清
「这篇文章有多硬」。

### 2.5 有一个已经写好的答案，只是没被用起来

`data/journey.json`（成长路线）里，**p4「走进内核」引的就是 `postgresql/L1…L6、L8`**，
目标写得清清楚楚：「沿着一条 SQL 的完整轨迹走一遍：存储怎么落页、索引怎么走管线、
事务怎么隔离、WAL 怎么写、复制怎么追、扩展怎么写」；p5「深水区」引 `postgresql/L7`。

**成长路线早就把「主线 7 段 + 逻辑复制深水区」定义好了**，只是赛道页（`/learning/`）
没有按这个骨架组织，于是两端对不上。

---

## 三、目标形态

### 3.1 主线：8 段 × 起步文/进阶文 = 16 篇

**关键决定：阶段 id 与目录名一律不动**（`L1-getting-started` … `L8-extensions-perf`）。
理由有三条：

1. `data/journey.json` 的 `postgresql/L1…L8` 一行不用改，成长路线零漂移；
2. `tests/test_journey_path.py:123` 的阶段数字面量（现在 71）只因**新增**赛道才动；
3. 主线章的**章号 01–14 也保留** —— 这 14 章之间有 **778 处 `N.M` 形式的交叉引用**
   （`见 12.11`、`13.22-13.23`），重排章号要连带改这些引用和全部 H1，
   收益只是好看，风险是改错。

于是「教学顺序」由**阶段**表达，「文章身份」由**章号**表达，两者分开。
段页里同时给出这两栏，读者不会晕。

| 阶段 | 主题 | 起步文 | 进阶文 | 这一段读完该能回答 |
| --- | --- | --- | --- | --- |
| L1 | 起步与全景 | 01 编译调试与代码布局 | 02 进程架构与生命周期 | 代码怎么摆、一个连接对应什么进程 |
| L2 | 存储引擎 | 04 存储抽象层 SMGR | 05 缓冲区管理 | 数据落在哪、怎么被读进内存 |
| L3 | 索引与查询管线 | 03 查询管线全景 | 07 B-Tree 索引 | 一条 SQL 怎么走完解析→执行；索引为什么快 |
| L4 | 事务、MVCC 与并发 | 06 堆表与 MVCC | 08 事务、锁与并发 | 隔离级别靠什么实现、行锁加在哪一层 |
| L5 | WAL、checkpoint 与恢复 | 09 WAL 与恢复 | 11 崩溃恢复深入 | 一次提交落盘了什么、崩了怎么爬起来 |
| L6 | 复制与高可用 | 12 物理复制深入 | ★ 复制槽端到端（`postgresql-create-replication-slot-deep-dive`，已存在，需改体例） | 备库怎么追主库、复制槽挡住什么 |
| L7 | 逻辑复制与流式 | ★ 逻辑复制端到端（已有一篇 `postgresql-logical-replication-end-to-end`，需改体例） | 13 逻辑复制深入 | WAL 怎么变成一条可订阅的变更流 |
| L8 | 扩展、性能与生态 | 10 进阶特性 | 14 列存与 cstore_fdw | 扩展怎么写、行存与列存的本质差异 |

★ = 两处需要补写的**进阶文/起步文**（原料已在仓库里，是改体例不是新写）。

**延伸阅读**（达标深挖文按段归位，作为段页第二档，不进主线计数）：

| 段 | 延伸阅读（都是 ≥20 处行号引用的达标文） |
| --- | --- |
| L1 | `postgresql-module-architecture`、`postgresql-background-worker`、`postgresql-libpq-mechanism` |
| L2 | `postgresql-catalog-snapshot-deep-dive`（2 795 行）、`postgresql-catalog-storage`、`postgresql-toast-deep-dive`、`postgresql-memory-management`、`postgresql-shared-memory` |
| L3 | `postgresql-syscache-deep-dive`、`postgresql-read-a-row-deep-dive`、`postgresql-read-catalog-table`、`postgresql-rangevar-and-data-structures` |
| L4 | `postgresql-row-lock-deep-dive`（3 052 行）、`postgresql-latch-mechanism`、`postgresql-parallel-worker` |
| L5 | `postgresql-wal-record-types` |
| L6 | `postgresql-create-replication-slot-deep-dive`（升为进阶文后另留副本） |
| L7 | `postgresql-reorderbuffer-c-function-reference`（reorderbuffer.c 5615 行 / 95 函数）、`postgresql-snapbuild-deep-dive`、`postgresql-apply-parallel-worker-code-analysis`（applyparallelworker.c 1646 行）、`postgresql-logical-replication-end-to-end-flow`、`…-lsn-flow`、…-catalog-visibility`、…-stream-publisher`、…-streaming-spill`（L7 的 27 篇达标文几乎全部归这一段） |
| L8 | `pgbench-internals`、`postgresql-injection-points` |

> 这一张表本身就是「杂」的解药：**L7 那 77 篇里真正的源码料（27 篇）本来就属于 L7 这一段**，
> 问题不是它们放错了地方，是它们和 50 篇草稿、设计文档混在一张清单里。

### 3.2 资料区：其余 ~190 篇降级，不删

移出主线（物理上搬到 `docs/source-tracks/postgresql-notes/`），保留可读、可搜、可链：

- 7 篇 L8 的 `*-deep-dive`（citus / citus-columnar / cstore-fdw / pg-duckdb / pg-stat-statements /
  pgaudit / pgbackrest / pgcrypto / postgis / timescaledb / timescaledb-columnstore）→
  它们是「架构讲解 + SQL 示例」，**改名或降级标注**，不要挂着 `deep-dive` 的名字；
- 12 篇装/配/跑/Docker/运维教程（编译 5 篇、集群搭建 5 篇、SQL 速查若干）→ 资料区；
- 84 篇早期草稿 → 资料区，标「草稿」；
- 15 组重复 → 保留**新/长**的那篇，另一篇留在资料区并标注「旧版，见 <新篇>」；
- 6 篇 podcast `episode*` 的视频稿 → 留在资料区（front matter 的 `episode*` 键在
  契约白名单里，别丢）。

### 3.3 移出赛道（不进资料区）

| 东西 | 数量 | 去向 |
| --- | --- | --- |
| `L7/ai_coding/`（含 `逻辑复制支持DDLAI提示词.md` 这份**给 AI 的提示词**）、`sqlserver/`、`logical_parallel_apply/`、`pa_decode/` | 20 | `internal/` —— 这是 PolarDB/SQL Server 兼容项目的**设计文档与评审记录**，不是公开学习材料 |
| `macos安装mysql.md`、`taos基本使用.md`、`sql_test.md`、`polardb竞争力分析.md` | 4 | 移出 `docs/`（竞品营销稿直接删） |
| `L7/DDL.md`（讲的是 SQL 的 DDL 概念，与逻辑复制无关） | 1 | 移到工程/基础类赛道或删 |
| `L8/benchmarksql使用教程.md` | 1 | 资料区 |

### 3.4 移出后各段的体量（预估）

| 段 | 现在 | 移出后 | 其中主线 |
| --- | --- | --- | --- |
| L1 | 27 | ~14 | 2 |
| L2 | 16 | ~11 | 2 |
| L3 | 14 | ~10 | 2 |
| L4 | 9 | ~8 | 2 |
| L5 | 13 | ~5 | 2 |
| L6 | 21 | ~8 | 2 |
| L7 | 77 | ~30 | 2 |
| L8 | 30 | ~16 | 2 |
| **合计** | **207** | **~102（主线赛道）+ ~85（资料区）+ 20（internal）** | **16** |

---

## 四、实施分四个阶段

每个阶段独立可交付、独立可验收 —— 出问题可以停在任何一个阶段。

### 阶段 0：把地基抹平（不改内容，10 分钟）

1. 跑 `npm run sync`（= `sync-hexo.py` + `build-video-pages.py` + `build-learning-path.py` +
   `build-journey.py` + `build-publish-index.py`），把 pgvector 那 10 篇发出去；
2. 跑 `python3 tools/build-learning-path.py --check`，确认「语料对不上」消失；
3. 跑 `python3 -m pytest tests/ -q`，记下基线数字（当前 668 passed, 5 skipped）。

**验收**：`build-learning-path.py --check` 绿；`/learning/` 总览页出现 pgvector 卡片。

### 阶段 1：立赛道 + 策展（规则表 + 页面，1–2 天）

这一阶段**不搬一篇文件**，但让「体系」先立起来。

1. **`data/learning-path.json`**：把 `history.tracks` 里的 `postgresql` 条目**原样搬到
   `tracks`**（8 个阶段、`id`/`dir`/`title`/`goal`/`match` 全不改；`aliases: ["db-internals"]`
   保留 → `/learning/db-internals/` 的别名页继续有效）；在文件顶部 `note` 里追加一段
   带日期的变更说明；**顺手把 `history.summary` 里写死的「更早写下的**七条**赛道」改成六条**
   （它现在是字面量，不改就与规则表对不上）。

   > 为什么搬一个对象就够了：`classify()` 把 `tracks` 展平在前、`history.tracks` 在后，
   > 先命中先占位。postgresql 的 `track_match` 是 `source-tracks/postgresql/` + `video/`，
   > **与其它任何赛道都不重叠** —— 搬进 `tracks` 之后，215 篇的归属一篇不变，
   > permalink、发布幂等键、重定向表、迁移表**全部零改动**。
2. **`tools/build-learning-path.py`**：给 `stages[]` 增加一个可选的 `spine` 字段
   （列主线文章的 `path_prefix`），渲染时把主线文章**排在段首**并单独成节
   「主线章节」，其余列在「其它材料」下面。这是「体例可见」的关键 —— 现在的段页是
   纯字母序，主线章节和草稿并排躺着。
3. **`data/learning-path.json` 的 `stages[].spine`** 填 3.1 那张表的 16 篇。
4. **8 个层 `_index.md` + 根 `_index.md`**：改成 pgvector 那种结构 ——
   段页开头是「这一阶段的主线章节」表（`| # | 章节 | 回答什么问题 |`），
   然后才是延伸阅读与资料；根页加「这条线的读法」「版本坐标」两块。
5. **修链接**：根 `_index.md` 里 92 条 `.html` 形态链接改成相对链接或去掉
   （`permalink` 是日期段形态，`.html` 全是死链）；16 处 `/learning/postgresql/`
   因为赛道升级后**自动变活**，不用改。

**验收**：
- `/learning/postgresql/` 出现在首页赛道卡片里，8 段、每段主线两篇置顶；
- `build-learning-path.py --check` 绿；`pytest tests/ -q` 绿；
- 站内链接检查 0 死链（`tools/check-internal-links.py`）。

**顺带修好的两处**：
- `tools/build-learning-path.py` 里 `DEEP_DIVE_TRACK = "postgresql"` / `DEEP_DIVE_STAGE = "L7"`
  会**重新生效** —— 总览页「已经在写数据库内核」那一格，现在因为 postgresql 是历史赛道而
  退化成「从下面挑一条赛道」，提级后恢复成「直接进 PostgreSQL 源码内核的逻辑复制与流式」；
- `agent.md` / `README.md` 里的「7 条在持续更新 / 7 条历史」改成「8 / 6」
  （`tests/test_agent_structure.py::test_agent_md_counts_match_the_rules_table`
  硬断言这三个数字，改完必须绿）。

### 阶段 2：物理分流（搬家，2–3 天）

1. **新建 `docs/source-tracks/postgresql-notes/`**，把 3.2 里那 ~85 篇搬过去
   （`git mv`，保留原有 8 个层目录结构，**不重新分组** —— 重新分组是另一件事，
   一次只做一件）。
2. **`data/redirects.json`**：为每个搬走的文章加一条旧路径 → 新路径
   （`tools/migrate-tree.py` 的 `build_redirects()` 从搬运表推；**链式归并**要过一遍，
   别让旧 URL 指向一个这轮之后就不存在的中间地址）。
3. **`data/date-overrides.json`**：搬走的路径逐条换成新路径（不换的话 URL 的日期段
   会跳到「搬家那一天」）。
4. **`review/source-tracks/postgresql/**` 的 5 份审校记录**：跟着搬，
   并改掉每份开头那行「原文：docs/<路径>」（`tests/test_review_records.py` 会查这条路径
   真实存在）。
5. **`data/learning-path.json`**：新增 `postgresql-notes` 赛道条目（放 `history.tracks`，
   首页不占位 —— 这些文章本来就不再更新），8 个阶段的 `dir`/`match` 指向新路径；
   `track_match` 用 `source-tracks/postgresql-notes/` 前缀（**注意结尾的斜杠**，
   否则会误吃 `source-tracks/postgresql/`）。
6. **`themes/matery/source/css/tech.css`**：给 `postgresql-notes` 加
   `.lane-card--postgresql-notes` 与 `.archive-card--postgresql-notes` 两条配色
   （postgresql 自己的 `#00796b` 保留）。
7. **`data/journey.json`**：`postgresql/L1…L8` 保持不动；新增的 notes 阶段**不入成长路线**
   （历史赛道的阶段本来就不在成长路线里 —— 加进去就要改 `tests/test_journey_path.py`
   的 71 这个字面量）。

**验收**：
- `build-learning-path.py --check` 绿，兜底 0 篇；
- 重定向表里每条目标都在 `docs/` 里真实存在；
- `tools/check-internal-links.py`：母稿侧相对链接失败数 ≤ 搬家前基线；
- `npm run sync && npx hexo generate` 通得过。

### 阶段 3：内容升级（把主线补成 pgvector 那一档，1–2 周，写作量最大）

主线 16 篇 + 延伸阅读里挑 12–20 篇，按 pgvector 体例改造。**体例清单**（pgvector 10 篇
的共同形状）：

1. front matter **只有 `description`**（≤150 字，`tests/test_content_contract.py` 盯着）；
   标题 = 正文第一个 H1（`sync-hexo.py` 取 H1 并从正文里删掉）。
2. H1 之后紧跟「编写人 / 编写内容 / 编写时间」三列表（`编写内容` 是 sync 生成 description
   的兜底来源）。
3. 开头引用块四件事：**本文是 L<n> 阶段的第 X 篇** + 同阶段下一篇 / 上一阶段两篇的相对链接、
   **版本坐标**、**本文不讨论什么**、**这里只回答一件事**。
4. **版本坐标统一**：现在 14 章的版本是散的（01 说「PG 18 已默认走 meson」、06 说
   「PostgreSQL 17」、13 没写）。选一个统一的锚点（建议 `REL_17_STABLE` 或 `REL_18`，
   写清源码树路径 + `git describe` + HEAD 短 sha + commit subject + 核对日期），
   在**赛道页、段页、文章头、文章末尾「引用」引言**四处重复（pgvector 就是这么做的）。
5. **节号沿全线连续**（pgvector 是 1.x → 10.x 一路排下来，不是每篇从 1 开始）。
   14 章现在就是 `01.x`…`14.x`，天然连续；新增的 2 篇插进去要重排受影响章的节号 ——
   **这是阶段 3 里唯一有技术风险的动作**，建议单开一个 commit。
6. 每条关于代码的断言前面给 `路径:行号范围`，代码块是上游原文摘录。
7. 结尾两节固定：**`## 边界与小结`**（本文只讲 X + 带链接的排除清单 + 「N 条带走的」）
   和 **`## 引用`**（`| 事实 | 出处 |` 两列表）。
8. 表格承重，ASCII 版面图代替 mermaid（pgvector 全线 mermaid 数量 = 0）。
9. **事实快照 + 守卫**：源码不在仓库里，CI 读不到，所以要像
   `data/pgvector-opclasses.json` + `tests/test_pgvector_track.py` 那样，
   提交一份**手抄的**事实快照（如 `data/postgresql-rmgr.json`：21 个 RMGR、
   WAL 记录类型、`XLogRecord` 字段偏移、GUC 默认值）+ `tests/test_postgresql_track.py`
   逐格比对文章里的表格与快照。原则：**守卫阈值不能从被测代码 import**。

**验收**：
- 16 篇主线文全部满足 1–8；每篇 ≥20 处 `路径:行号`；
- `python3 tools/check-content-contract.py docs/` 绿；
- `python3 tools/review-check.py docs/source-tracks/postgresql --json` 无新增 warn；
- `python3 -m pytest tests/ -q` 绿。

### 阶段 4：清理与收尾（1–2 天）

1. 20 篇内部设计文档 → `internal/`（`docs/src/test/**`、`unpacked/` 那 95 个 OOXML 文件
   按 `review/specs/2026-11-26-learning-path-tree-design.md` §9 的先例一并移出）；
2. 4 篇跑题文章移出 `docs/`；
3. 重复簇在资料区里加「旧版 → 新版」标注（**不自动合并**，合并是审校的事）；
4. `aiv/人格规范.md` §3.1 能力地图表里的篇数（记着「PostgreSQL 内核机制 … 207 篇」）、
   `agent.md` §3.3 / `README.md` 的赛道/阶段计数、`review/scope/` 台账、`data/README.md`
   （顺带补上它至今漏列的 `pgvector-opclasses.json`）—— 一起改。
   `docs/.../aiv/人格规范.md` 是 `aiv/人格规范.md` 的逐字节副本，两份都要改。

---

## 五、接线清单（阶段 1–2 汇总）

| # | 文件 | 动作 |
| --- | --- | --- |
| 1 | `data/learning-path.json` | `postgresql` 从 `history.tracks` 搬到 `tracks`；`stages[].spine`；新增 `postgresql-notes`；顶部 `note` 追加变更说明 |
| 2 | `tools/build-learning-path.py` | 支持 `stages[].spine`（主线置顶 + 其余折叠/分组） |
| 3 | `data/journey.json` | 主线 8 个阶段**不动**；notes 阶段不入成长路线 |
| 4 | `data/date-overrides.json` | 搬走的 ~85 篇换成新路径 |
| 5 | `data/redirects.json` | ~85 条新重定向 + 链式归并 |
| 6 | `docs/source-tracks/postgresql/**/_index.md`（9 个） | 按 pgvector 结构重写（主线表 / 延伸阅读 / 版本坐标 / 读法） |
| 7 | `docs/source-tracks/postgresql-notes/**` | 新建（`git mv` 搬入） |
| 8 | `review/source-tracks/postgresql/**`（5 份） | 跟着搬 + 改「原文：」路径 |
| 9 | `themes/matery/source/css/tech.css` | `.lane-card--postgresql-notes` / `.archive-card--postgresql-notes` |
| 10 | `tests/test_journey_path.py:123` | 阶段数字面量 **71 不变**（postgresql 的 8 个阶段从历史搬到当前，notes 的 8 个阶段进历史 —— 一出一进，总数还是 71） |
| 11 | `agent.md:103`、`README.md`（98 / 121-122 / 130-141 / 385 行） | 「7 条在持续更新 / 7 条历史赛道」→ **8 / 6**；「14 条赛道 / 71 个阶段」不变。`tests/test_agent_structure.py` 硬断言前两个数字 |
| 12 | `review/scope/<date>-*.md` | 记一笔范围与篇数变化 |
| 13 | `data/postgresql-*.json` + `tests/test_postgresql_track.py` | 事实快照与守卫 |
| 14 | `aiv/人格规范.md`（+ 副本） | 能力地图的篇数 |

---

## 六、代价与已知风险

| 代价 / 风险 | 说明 | 处置 |
| --- | --- | --- |
| **~85 篇文章换 URL** | 搬进资料区，permalink 变 | `data/redirects.json` 机器生成 + 「每条目标必须存在」的验收 |
| **778 处节号引用不能乱动** | 14 章互相引 `N.M` | 阶段 1–2 完全不碰章号与节号；阶段 3 里重排节号单独一个 commit |
| **两处补写** | L6 进阶文（复制槽）、L7 起步文（逻辑复制端到端）要按新体例改写 | 原料都在仓库里，是改体例不是从零写 |
| **版本坐标统一是一次校准** | 现在 14 章版本不一（PG 17 / PG 18 / 无） | 选一个锚点，逐章复核行号；这是阶段 3 最花时间的部分 |
| **重定向表与旧表链式归并** | 老重定向的目标如果这轮也搬了，会指向中间地址 | 搬运表生成后先归并旧表，再写新表 |
| **首页多一张卡片** | postgresql 回到活跃赛道 | 这是这次的目标本身；notes 放历史赛道，不占首页 |
| **阶段数不变，但两个计数要改** | 71 阶段一出一进不变；「8 条在持续更新 / 6 条历史」变了 | 改 `agent.md:103` 与 `README.md` 四处（`tests/test_agent_structure.py` 硬断言） |
| **`history.summary` 写死「七条」** | 提级后历史赛道只剩六条 | 改 `data/learning-path.json` 的 `history.summary` |

---

## 七、不做的事

- **不删任何一篇文章**（除了 4 篇跑题与 20 篇内部设计文档 —— 它们本来就不是学习材料）。
- **不重排 14 章的章号与节号**（理由见 §四 阶段 3 第 5 条与 §六）。
- **不自动合并重复文章**（合并是审校台账的事，标注「旧版」就够）。
- **不改文章正文一个字**（搬家与改体例是两件事；阶段 3 只动那 16 篇主线文）。
- **不动散文里的历史路径描述**（那是历史快照）。
- **不改 8 个阶段的 id 与目录名**（journey.json 零漂移）。

---

## 八、验收清单（数字，不是感觉）

| 项 | 现在 | 目标 |
| --- | --- | --- |
| PostgreSQL 在 `learning-path.json` 里的位置 | `history.tracks` | `tracks`（首页卡片 + `/learning/postgresql/` 一级页） |
| 主线赛道文章数 | — | **16 篇主线**（8 段 × 起步文/进阶文）+ ~102 篇延伸与参考 |
| 资料区 | — | ~85 篇，独立赛道 `postgresql-notes` |
| 移出赛道 | — | 20 篇内部设计文档 → `internal/`；4 篇跑题 → 移出 `docs/` |
| 每段主线文章数 | 0（无标注） | 每段恰好 2（起步文 + 进阶文） |
| 达到「函数名 + 行号」标准的主线文 | 0 | **16/16**（每篇 ≥20 处 `路径:行号`） |
| 主线文有版本坐标 | 0/14 | **16/16**（赛道页/段页/文章头/引用引言 四处一致） |
| 主线文有「边界与小结」+「引用」 | 0/14 | **16/16** |
| 段页形态 | 全量字母序平铺 | 主线章节置顶 + 延伸阅读 + 资料分区 |
| `fallback_stage` 吸收 | 0 篇 | **仍为 0 篇** |
| 赛道计数 | 7 当前 / 7 历史 | **8 当前 / 6 历史**（总数 14 条赛道 / 71 阶段不变） |
| `data/learning-path.json` 的 `history.summary` | 写死「七条」 | 改成六条 |
| 站内死链 | 根 `_index.md` 92 条 `.html` 形态 | **0** |
| 重定向条目 | 602 | ~687，且**每条目标真实存在** |
| `build-learning-path.py --check` | **红**（pgvector 未同步） | **绿** |
| `pytest tests/ -q` | 668 passed / 5 skipped | 全绿 |

---

## 相关文档

- [把 `docs/` 的物理目录重排成学习路径的镜像](2026-11-26-learning-path-tree-design.md)
  —— 上一轮的方向：目录树 = 学习路径的镜像，规则表退化成「一条 `path_prefix` 对一个阶段」
- [内容分类与结构重构](../plans/2026-11-17-内容分类与结构重构.md)
- [分类不是导航，学习路径才是](../../docs/source-tracks/platform-meta/L4-info-architecture/category-restructure-and-learning-path.md)
