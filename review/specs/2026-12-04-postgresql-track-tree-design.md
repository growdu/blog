# 设计：把 PostgreSQL 赛道重排成一棵多叉树

日期：2026-12-04
状态：待批准
作者：growdu × MCode
取代：`review/specs/2026-12-03-postgresql-learning-path-extraction.md` 的「阶段划分」部分

---

## 〇、一句话结论

**现在这条赛道有两套互相打架的坐标系，所以「关系」无从表达。**

阶段是按**主题**分的（L1 起步 / L2 存储 / L7 逻辑复制…），而真正的阅读顺序是
按**一条连续主线**编的（`01 编译` → `14 列存`）。两套坐标系交叉且顺序错位
（03 在 L3、10 在 L8、12/13 横跨 L6/L7），于是：

- 读者看到的是「按主题堆料」，不是「一条能走下去的线」；
- 阶段体量严重失衡（L7 有 **77 篇**，L4 只有 **9 篇**）—— 阶段是按「有多少
  现成素材」分的，不是按「学习线该走多远」分的；
- 主线 14 篇本身是一本连贯教材，但**没有一篇声明前驱/后继**，全赛道 207 篇
  里只有 17 篇提到前后关系；
- 8 个阶段的目录页各自手写「主线 / 延伸阅读 / 其它材料 / 下一阶段」，互不
  感知 —— 关系断裂的根源就在这里。

**方案 = 把赛道重排成「12 个一级阶段（按 PG 内核模块划）→ 2~4 个子阶段 →
文章」的多叉树，叶子只有三种角色（主线 / 专题 / 素材），主线顺序由规则表
显式声明并在页面上渲染成「上一篇 / 下一篇」，目录页改为生成。**

这不是推翻 12-03 那份 spec —— 它的**阶段 1（复线 + spine 机制 + 段目录页体例）**
已经落地并被上游采纳，本设计是在它之上继续：**把 8 个阶段拆成 12 个、补出子阶段
层、把「主线两篇」的隐含约定变成显式声明、把目录页从手写改成生成。**

---

## 一、事实基线（2026-12-04 实测）

### 1.1 规模与分布

| 事实 | 数值 | 怎么测的 |
| --- | --- | --- |
| 文章数 | **207 篇**（另 9 个 `_index.md` 入库） | `find docs/source-tracks/postgresql -name '*.md' ! -name '_index.md'` |
| 总字节 | **5 570 031 B ≈ 5.32 MB** | 同上 `cat \| wc -c` |
| 一级阶段 | 8 个 | `ls docs/source-tracks/postgresql/` |
| 最厚阶段 | **L7 逻辑复制 77 篇（37%）** | 逐阶段计数 |
| 最薄阶段 | **L4 事务 9 篇** | 同上 |
| 单篇体量跨度 | **99 B ~ 144 207 B**（三个数量级） | `wc -c` 排序 |
| 体量分档 | 空壳(<500B) **13** / 短文(0.5–3KB) **32** / 中(3–20KB) **81** / 长(>20KB) **81** | 脚本统计（去掉 front matter 与代码块） |

### 1.2 两套坐标的错位（主线 14 篇 vs 阶段归属）

主线 14 篇带 `01`~`14` 编号，是一本连续教材。它们的物理位置：

| 编号 | 标题 | 所在阶段 |
| --- | --- | --- |
| 01 | 编译调试与代码布局 | L1 |
| 02 | 进程架构与生命周期 | L1 |
| 03 | 查询管线全景 | **L3** |
| 04 | 存储抽象层 SMGR | **L2** |
| 05 | 缓冲区管理 | **L2** |
| 06 | 堆表与 MVCC | **L4** |
| 07 | B-Tree 索引 | **L3** |
| 08 | 事务、锁与并发 | **L4** |
| 09 | WAL 与恢复 | L5 |
| 10 | 进阶特性 | **L8** |
| 11 | 崩溃恢复深入 | L5 |
| 12 | 物理复制深入 | L6 |
| 13 | 逻辑复制深入 | L7 |
| 14 | 列存与 cstore_fdw | **L8** |

编号顺序与阶段顺序**系统性错位**：03 在 L3 但 04/05 在 L2；10 在 L8 但
11/12 在 L5/L6。读者按阶段读会得到「L2 读完 L3 再倒回 L2」的错觉。

### 1.3 关系表达：几乎为零

| 事实 | 数值 | 怎么测的 |
| --- | --- | --- |
| 主线 14 篇里声明了「上一篇/下一篇」的 | **0 篇** | grep「上一篇/下一篇/前一节/下一节」 |
| 全赛道提到前后关系的文章 | **17 篇 / 207**（8%） | 同上 |
| 主线篇内部交叉引用 | 778 处 `N.M` 形式 + 5 处「第 N 章」 | grep（12-03 spec 记录） |

### 1.4 重复与空壳（本次实测，非估计）

| 类别 | 数量 | 方法与结果 |
| --- | --- | --- |
| 完全同文 | **0 组** | 去掉 front matter + 归一空白后 MD5 比对 |
| 归一后前 400 字相同 | **0 组** | 同上 |
| TF-IDF 余弦 ≥ 0.50 | **3 组** | 去代码块后取词，剔除 df<2，`cos ≥ 0.50` |
| 空壳（<500 B） | **13 篇** | 见 §四 |

3 组高相似：

| 相似度 | 文章对 | 处置 |
| --- | --- | --- |
| 0.605 | `pa_decode/概要设计说明书-v2.md` ↔ `pa_decode/概要设计说明书.md` | 留 v2，删 v1 |
| 0.570 | `L6/详解完整恢复及基于时间点的恢复.md` ↔ `L5/PostgreSQL 时间线解析.md` | 留前者（更完整），删后者 |
| 0.547 | `L8/cstore-fdw-deep-dive` ↔ `L8/citus-columnar-deep-dive` | 两者主题不同，**不删**，降级为素材层 |

### 1.5 非上游内容 41 篇（按用户决定：**不删，降级为素材层**）

| 类别 | 篇数 | 字节 | 例子 |
| --- | --- | --- | --- |
| 内部设计 / 概要设计 | **22** | 294 KB | `ai_coding/` 8、`sqlserver/` 6、`logical_parallel_apply/` 3、`pa_decode/` 3 |
| 分支 / 竞品源码解读 | **10** | 196 KB | openGauss 并行解码、PolarDB 逻辑解码、Babelfish 适配 |
| 选型 / 对比 / 历史 | **9** | 223 KB | `database-selection-dimensions`、`postgresql-history`、`polardb竞争力分析` |
| 其余（PG 上游源码解读为主） | **152** | 3 189 KB | 主赛道内容 |

### 1.6 改造面（哪些地方会被牵动）

| 事实 | 影响 |
| --- | --- |
| 生成器 `classify()` 是**两级扁平**：`stages` 是平铺 list，阶段互斥贪心分配，**无 children 概念** | 多叉树必须改生成器 |
| 规则表只有 `match` / `spine` 两个键 | 需新增 `children` / `tier` / `prev`+`next` |
| `data/journey.json` 硬引用 `postgresql/L1`…`L8` | 阶段 id 变更必须同步 |
| 阶段 `_index.md` 是**入库手写**（9 个） | 改为生成，需新建目录页生成机制 |
| `spine` 规则用 `path_exact` 精确到文件 | 跨阶段拆分主线时不能靠前缀匹配 |
| `data/redirects.json` + `write_redirects()` 已存在 | 旧 URL 兼容有现成路 |

---

## 二、目标形态

### 2.1 一级阶段：8 → 12，按内核模块划

不按「有多少素材」分，按 **PostgreSQL 的模块/功能**分，让每阶段体量均衡
（现为 9~77）。下表是**按路径逐篇归位后实测**的结果：

| 新阶段 | 主题 | 素材来源（现 8 阶段的拆解） | 篇数 |
| --- | --- | --- | --- |
| **L1** 起步与代码布局 | 编译调试、进程架构、代码结构 | L1 的起步/架构部分（含 postmaster 解析、initdb、pg_ctl） | 15 |
| **L2** 存储引擎：文件与页 | SMGR、页布局、关系文件、FSM | L2 的存储部分（file/、pgsql_storage、FSM、知乎页布局） | 6 |
| **L3** 存储引擎：内存与缓冲 | 共享内存、buffer pool、本地内存 | L2 的 mm/、共享内存、buffer manager | 7 |
| **L4** 目录与元数据 | catalog、syscache、快照、命名空间 | L2 的 catalog-*/toast + L3 的 read-catalog/syscache + L1 的命名空间 2 篇 | 7 |
| **L5** 查询管线与执行器 | 解析、计划、执行、分区、触发器 | L3 的管线/执行部分 | 9 |
| **L6** 索引 | B-tree、hash、GiST、可见性 | L3 的索引/分区部分 | 3 |
| **L7** 事务、MVCC 与并发 | 堆表、快照、行锁、latch、并行 | L4 全部 9 篇 | 9 |
| **L8** WAL 与恢复 | WAL 记录、checkpoint、崩溃恢复、时间线 | L5 全部 13 篇 | 13 |
| **L9** 流复制与高可用 | 主备、复制槽、时间线、故障切换 | L6 全部 21 篇 | 21 |
| **L10** 逻辑复制 | 解码、订阅、并行 apply | L7 全部 77 篇 | 77 |
| **L11** 扩展与插件机制 | 扩展 API、钩子、类型系统、IO 调优 | L8 的扩展部分（citus/postgis/timescaledb/pgcrypto 等）+ injection-points | 16 |
| **L12** 性能剖析与选型 | flame graph、pgbench、列存、竞品/选型 | L8 的性能/列存部分 + L1 的选型/历史 9 篇 | 18 |
| | | **归位小计** | **201** |

加上待删的 4 篇空壳与 2 篇跑题（§四），恰为 **207 篇**。

原 L7 的 77 篇整体进 L10（逻辑复制确实是这条线上最厚的一块），原 L2 的 16 篇
拆进 L2 / L3 / L4，原 L3 的 14 篇拆进 L4 / L5 / L6 —— 这就是「集群」这类新
阶段的落点。

> 注：L10 的 77 篇仍远大于其它阶段，是**素材客观分布**决定的（逻辑复制是这条
> 线上最厚的一块，且其中 22 篇是内部设计稿、10 篇是分支解读）。批次二实施时
> 若发现能进一步切出「DDL 同步」「并行 apply」「解码实现」等子阶段，L10 可再
> 拆一分为二 —— 这是多叉树设计的价值：拆一级不够就再拆一级。

### 2.2 二级：子阶段

每个一级阶段下建 **2~4 个子阶段**，形成多叉树（最深两层）：

```
L7 事务、MVCC 与并发
├── MVCC 与可见性      → postgresql-mvcc / running-xacts-snapshot / transaction-lifecycle
├── 锁机制            → row-lock / row-lock-deep-dive / partition-handling
└── 并发原语          → latch-mechanism / parallel-worker
```

### 2.3 叶子只有三种角色 —— 这就是「关系梳理清楚」的落点

| 角色 | 含义 | 规则表表达 | 页面呈现 |
| --- | --- | --- | --- |
| **主线** | 有序的连续阅读，有前驱/后继 | `spine` + `prev`/`next` | 置顶；渲染「上一篇 / 下一篇」 |
| **专题** | 独立深潜，可单独读 | `match` | 「延伸阅读」区 |
| **素材** | 零散 / 短文 / 草稿 / 外部来源 | `match` + `tier: material` | 「其它材料」区，标注来源与状态 |

主线 14 篇**全部保留**，是这套树的骨架。它们按新顺序分布：

```
01 编译调试与代码布局      L1
02 进程架构与生命周期      L1
04 存储抽象层 SMGR        L2
05 缓冲区管理             L3      ← 原 L2，因内存单独成阶段而移到 L3
03 查询管线全景           L5      ← 编号在前，但主题属于查询
07 B-Tree 索引            L6
06 堆表与 MVCC            L7
08 事务、锁与并发         L7
09 WAL 与恢复             L8
11 崩溃恢复深入           L8
12 物理复制深入           L9
13 逻辑复制深入           L10
10 进阶特性               L11
14 列存与 cstore_fdw      L12
```

主线顺序**按主题依赖**而非旧编号：旧的 03（查询管线）依赖存储层，所以在
04/05 之后；旧的 10（进阶特性）依赖前面几乎全部，放在 L11。

### 2.4 关系如何表达

主线顺序**不再靠文件名前缀隐含**，改为规则表显式声明：

```json
"spine": [
  {"path_exact": "source-tracks/postgresql/L1-getting-started/learning-path/01-build-and-codebase",
   "next": "source-tracks/postgresql/L1-getting-started/learning-path/02-process-architecture"},
  {"path_exact": "source-tracks/postgresql/L1-getting-started/learning-path/02-process-architecture",
   "next": "source-tracks/postgresql/L5-query-pipeline/learning-path/03-query-pipeline"}
]
```

生成器据此渲染「上一篇 / 下一篇」导航条，并加一道守卫：**主线链必须首尾
相接、无断链、无环、每篇恰好一个前驱与一个后继（首篇无前驱、末篇无后继）**。

这正是当前 14 篇完全缺失的东西：链条是显式的、可校验的、可渲染的。

### 2.5 目录页从手写改为生成

现状：8 个 `_index.md` 各自手写四段结构，改一个阶段要人工改 8 处，
彼此不感知 → 关系必然断裂。

改为**生成器产出**（每个一级阶段与子阶段一个目录页），内容自动含：

1. 本段目标（来自规则表 `goal`）
2. 主线章节表（带「上一篇/下一篇」）
3. 子阶段入口（多叉树的下一层）
4. 延伸阅读（专题层）
5. 其它材料（素材层，标注来源）
6. 上一阶段 / 下一阶段（同级导航）

手工策展只保留在规则表里 —— **一处可改**。

---

## 三、数据模型改动

### 3.1 规则表新增键

```json
{
  "id": "postgresql",
  "title": "PostgreSQL 源码内核",
  "track_match": [{"path_prefix": "source-tracks/postgresql/"}],
  "stages": [
    {
      "id": "L7",
      "title": "事务、MVCC 与并发",
      "goal": "隔离级别到底靠什么实现，行锁在哪一层加上去的",
      "match": [{"path_prefix": "source-tracks/postgresql/L7-transaction-mvcc/"}],
      "spine": [ ... ],
      "children": [
        {
          "id": "L7.1",
          "title": "MVCC 与可见性",
          "match": [{"path_exact": "..."}],
          "spine": [...]
        }
      ]
    }
  ]
}
```

新增键：`children`（子阶段数组）、`tier`（文章角色：spine/topic/material）、
`prev` / `next`（主线显式链接）。

### 3.2 生成器改动

| 改动点 | 现状 | 改成 |
| --- | --- | --- |
| `classify()` | 阶段平铺 list，互斥贪心 | 递归：阶段 → 子阶段 → 文章 |
| `all_track_specs()` | 返回 track spec | 保持，children 由 spec 递归读 |
| `_track_data()` | 输出 stages 扁平数组 | 输出树形结构（保留 `stages` 扁平索引供 journey 用，另加 `tree`） |
| `render_track()` | 渲染阶段列表 | 渲染多叉树，递归出子阶段区块 |
| 新增 | — | `render_stage_page()`：生成阶段/子阶段目录页 |
| 新增 | — | 主线链完整性校验（首尾相接、无环、无断链） |

### 3.3 journey 与其它接线

| 文件 | 动作 |
| --- | --- |
| `data/journey.json` | `postgresql/L1..L8` → 新的 12 个阶段 id（`p4` 走进内核、`p5` 深水区重新分配） |
| `data/date-overrides.json` | 搬家的文章换路径 |
| `data/redirects.json` | 每篇旧路径 → 新路径的重定向 |
| `data/learning-path.json` | 阶段规则全面重写 |
| `tools/build-learning-path.py` | 见 §3.2 |
| `docs/source-tracks/postgresql/**/_index.md` | 手写目录页 → 生成物（从入库改为生成） |
| `tests/test_learning_path.py` | 新增：多叉树一致性、主线链完整性、层级归属唯一 |
| `tests/test_agent_structure.py` | 阶段数面量随层数变化 |
| `tests/test_journey_path.py` | 阶段数面量随层数变化 |
| `README.md` / `agent.md` | 赛道数、阶段数、篇数 |
| `review/scope/…` | 范围台账记一笔 |

---

## 四、清理清单（只删确定的）

按用户决定：**只删确定无价值的，其余降级为素材层。**

### 4.1 空壳（<500 B，13 篇）

指向别处、内容在别处的跳转条目，删掉无损失：

```
L1-getting-started/pg_complie_and_run.md          (468 B)
L1-getting-started/postgresql启动流程.md          (218 B)
L1-getting-started/postgresql源码编译.md          (376 B)
L1-getting-started/使用meson编译pg.md             (271 B)
L2-storage-engine/mm/pg_page.md                   (14 B)
L2-storage-engine/pg源码对象管理.md                (206 B)
L5-wal-and-recovery/Checkpoint.md                 (15 B)
L6-replication-ha/pg_logic_decode.md              (21 B)
L6-replication-ha/pg_slot.md                      (11 B)
L6-replication-ha/repmgr实现原理.md                (192 B)
L7-logical-replication/ai_coding/逻辑复制支持ddl ai配置流程.md  (7 B)
L7-logical-replication/sqlserver/逻辑复制同步ddl适配bbf面临的挑战.md  (322 B)
L8-extensions-perf/pgsql扩展.md                   (490 B)
```

> 注：`L1/使用meson编译pg.md` 等被主线 01 明确引用（「旧文档记的是 PG 16 之前的
> 写法」）—— 删除时需同步改主线 01 的那句引用。

### 4.2 跑题（2 篇，内容根本不是 PostgreSQL）

| 删除 | 理由 |
| --- | --- |
| `L8-extensions-perf/macos安装mysql.md` | 讲的是**装 MySQL**，与本赛道无关 |
| `L8-extensions-perf/taos基本使用.md` | 讲的是 **TDengine**（taosd），与本赛道无关 |

### 4.3 重复（3 组中的 2 处）

| 删除 | 保留 | 依据 |
| --- | --- | --- |
| `pa_decode/概要设计说明书.md` | `pa_decode/概要设计说明书-v2.md` | 余弦 0.605，v2 是新版 |
| `L5/PostgreSQL 时间线解析.md` | `L6/详解完整恢复及基于时间点的恢复.md` | 余弦 0.570，后者更完整 |

`cstore-fdw` ↔ `citus-columnar`（0.547）主题不同，**不删**，降级素材层。

### 4.4 不删的

41 篇非上游内容（内部设计 / 分支解读 / 选型对比）**全部保留**，降级为
素材层并在页面上标注来源（openGauss / PolarDB / 内部设计稿 / 转载）。

### 4.5 清理总量

**删 17 篇**（13 空壳 + 2 跑题 + 2 重复），**降级 41 篇为素材层**，其余
149 篇按主线 / 专题重新归位。删除后赛道剩 **190 篇**。

---

## 五、实施分两批

### 批次一：地基 + 试点（先做）

1. **改生成器**：新增 `children` / `tier` / `prev`+`next` 支持；递归分类；
   主线链完整性校验；阶段目录页生成。
2. **改规则表**：先把 **L1–L4** 四个阶段按新结构写入（12 阶段中的 4 个），
   验证形态。
3. **清理**：删 §4.1 + §4.2 的 15 篇；同步改主线 01 的引用。
4. **接线**：`data/redirects.json` 补旧路径重定向；`journey.json` 同步；
   README / agent.md / 阶段数面量更新。
5. **守卫**：新增多叉树一致性、主线链完整性、层级归属唯一三道测试。

**验收**：L1–L4 的阶段页正确渲染多叉树；主线链无断链；旧 URL 可访问；
全量测试绿。

### 批次二：铺开剩余 8 个阶段

L5–L12 逐个迁移，重复批次一的规则改写 + 接线 + 验证；每阶段一个提交。

### 每阶段的提交纪律

- 每个阶段一个 commit，commit 消息写清「迁了什么、为什么」
- 每个 commit 配套单元测试 + 集成测试，且测试通过
- **commit 自包含**：在只含该 commit 的干净检出上独立跑通全部测试
- 提交前全量扫 U+FFFD（本次新增/修改的所有文件）
- 不 `amend` / `reset --soft` 已推提交

---

## 六、代价与风险

| 风险 | 缓解 |
| --- | --- |
| **旧 URL 失效** | `data/redirects.json` 全量补旧路径；`write_redirects()` 已有机制 |
| **journey 守卫红** | 「每个阶段恰好归到一期」的断言在阶段 id 变更时必红 —— 同步改 journey 与面量 |
| **主线顺序变更引发争议** | 顺序按主题依赖重排（旧编号不再代表顺序），需在文档里说明「编号是历史标识，顺序看 `spine`」 |
| **阶段目录页从入库改为生成** | 生成物不入库 —— 需确认 CI 与本地构建链一致（`source/`、`public/` 本就 gitignore） |
| **规则表膨胀** | 207 篇逐条写 `path_exact` 很啰嗦 —— 用 `path_prefix` 兜住子目录，只对同前缀重名的用 `path_exact` |
| **删除不可逆** | 删前逐篇确认；先在 PR 里列出清单 |

---

## 七、不做的事

- 不改文章正文（除主线 01 的失效引用外）
- 不重写主线 14 篇的内容与体例（那是另一轮内容升级的事）
- 不动 `docs/` 以外的赛道（dpdk / pgvector / llm-dev 等）
- 不删那 41 篇非上游内容（只降级）
- 不引入新的前端框架或主题机制（沿用 matery 现有卡片/分区样式）

---

## 八、验收清单（数字，不是感觉）

| 项 | 目标 |
| --- | --- |
| 一级阶段数 | 12 |
| 子阶段数 | 28~36 |
| 叶子层级 | 2 层（阶段 → 子阶段 → 文章） |
| 阶段体量 | 3~77 篇（L10 逻辑复制最厚，必要时再拆一级） |
| 清理后总篇数 | **190**（207 − 17） |
| 其中主线 / 专题 / 素材 | 149 / — / 41 |
| 主线链完整性 | 14 篇首尾相接，无断链无环（守卫钉死） |
| 主线声明前后关系 | 14/14 篇（现为 0/14） |
| 删除篇数 | 17（13 空壳 + 2 跑题 + 2 重复） |
| 旧 URL 可访问 | 190/190（重定向全覆盖） |
| 目录页 | 全部生成，手写目录页清零 |
| 全量测试 | 绿 |

---

## 相关文档

- `review/specs/2026-12-03-postgresql-learning-path-extraction.md` —— 本设计的
  前身。它的阶段 1（复线 + spine + 段目录页体例）已落地；本设计取代它的
  「阶段划分」与「资料区」两节。
- `data/learning-path.json` —— 规则表
- `tools/build-learning-path.py` —— 生成器
- `docs/source-tracks/postgresql/` —— 赛道内容
