# PostgreSQL 合集兼容性系列规划

> 状态：规划稿（2026-12-15，第二版——主题从「国产兼容」改为「PostgreSQL 兼容性」：对象为 Oracle / SQL Server / MySQL 与 PG 自身），待确认后按批次落地。  
> 范围：postgresql 合集新增一个系列（L21）。本文只做规划，不动 `data/learning-path.json`、不建目录、不写文章。

## 1. 为什么开这个系列

「把别家的数据库换成 PostgreSQL」是迁移工程里最大的一块，而且每家源库都有一条自己的路：

- **Oracle → PG**：语法机制级改写（PL/SQL→plpgsql、ROWNUM、CONNECT BY），工具是 ora2pg，增量靠 LogMiner/CDC；
- **SQL Server → PG**：可以**不改应用**——Babelfish 在 PG 上架了一层 TDS 协议兼容，SQL Server 驱动直接连，T-SQL 大部分照跑；
- **MySQL → PG**：方言差（反引号、auto_increment、ON DUPLICATE KEY），工具是 pgloader，增量靠 binlog；
- **PG → PG**：升级、搬迁、割接，逻辑复制是零停机的标准答案。

站上已有的内容只覆盖外围：L20 的三库 DDL 两篇讲的是「语句清单与语法表面」（选型视角），异构同步一篇讲工具**原理**。这个系列补的是**工程与兼容机制**：「真要迁，语法差在哪、工具怎么用、增量怎么追、割接怎么切」。SQL Server 一支的锚是 Babelfish 这类兼容层技术，不是语法对照表。

## 2. 与既有内容的边界

| 既有内容 | 它讲的 | 新系列的分工 |
| --- | --- | --- |
| L20 三库 DDL 两篇（语法差异全景 / 异同盘点） | PG/Oracle/SQL Server 的**语句清单**与语法表面 | 不重复；新系列从语句层下沉到**机制层**（PL/SQL、T-SQL、存储过程怎么落 PG），引用不展开 |
| L20 异构数据库数据同步（四种方式与工具） | 工具**原理**与选型矩阵 | 新系列讲**每家源库的具体链路**：LogMiner/binlog/CDC 到 PG 的落地 |
| L14/L15 逻辑复制与订阅端 apply | PG 内核**机制**源码（解码、重组、apply、DDL 同步问题域） | 新系列讲**工程剧本**：逻辑复制当割接工具、全量+增量衔接 |
| L12 DDL 全链路 | PG 内部一条 DDL 怎么走 | 兼容层文章的「落源码」出口，结尾指路 |
| L20 分区实战 | 分区逐语句对照 | 语法差异类文章按需引用 |

一句话：**既有内容是「是什么、为什么、选哪个」，新系列是「怎么迁过去」。**

## 3. 系列定位

| 项 | 值 |
| --- | --- |
| 合集 | postgresql（不动合集结构，只加系列） |
| 系列 id | `L21`（末尾追加；两位写法；不重编号） |
| 目录 | `docs/source-tracks/postgresql/L21-compat/` |
| 标题 | 兼容性与迁移 |
| 目标（goal 草案） | 能把 Oracle、SQL Server、MySQL 的一份 schema 与流量落到 PostgreSQL：兼容层用得上、语法差算得出、增量追得上、割接切得稳 |
| 主线 | 不进 25 章主线链，`spine: []`，与 L20 同为链外系列 |
| 归期 | p5（深水区），与 L20 同期 |
| 版本坐标 | PG 18（REL_18_7）为 PG 侧基准；Babelfish/ora2pg/pgloader/Debezium 等每篇锚定写作时核过的官方版本，不凭印象写 |

迁移矩阵（系列覆盖的主路径，「重点」四柱落在每个单元里）：

| 源 | 语法差异（改写量） | 数据迁移（全量） | 异构同步（增量） | 备注 |
| --- | --- | --- | --- | --- |
| Oracle | ✅ 机制对照（篇 2） | ✅ ora2pg（篇 3） | ✅ LogMiner/GoldenGate→CDC（篇 4） | 改写派的主力场景 |
| SQL Server | ✅ Babelfish 兼容面（篇 5，**应用可以不改**） | ✅ Babelfish 迁移路径含 Compass 评估（篇 5） | ✅ CDC/复制→Debezium（篇 6） | 兼容层派的主力场景 |
| MySQL | ✅ 方言差逐类清单（篇 7） | ✅ pgloader 等（篇 7/9） | ✅ binlog→CDC（篇 8） | binlog 生态最成熟 |
| PG | —（同构） | — | — | 逻辑复制割接（篇 11） |

## 4. 系列骨架：一个起步文 + 三个「按源库」子阶段 + 一个「通用工程」子阶段

原始四个重点（语法差异 / 数据迁移 / 异构数据库 / 逻辑复制）按上面的矩阵拆进各源库子阶段，「逻辑复制」与横向方法论收进通用工程子阶段。子阶段用 L20 的 children 模式（learning-path.json 的 `children` 里逐篇 `path_exact`，系列页按 `stage_id` 分层）。

### L21.0 版图与路线（起步文，独立子阶段）

| # | 标题草案 | 回答什么问题 |
| --- | --- | --- |
| 1 | 兼容性版图：四家怎么落到 PG | 面对 Oracle / SQL Server / MySQL 的一份存量，迁 PG 有哪几条路（兼容层 / 机制改写 / 工具转换 / CDC 割接），各自的成本结构。**起步文**，给全系列当地图 |

### L21.1 Oracle 兼容

**子阶段目标**：能把一份 Oracle 应用与数据落到 PG，算得出改写量、追得上增量。

| # | 标题草案 | 回答什么问题 | 要点 |
| --- | --- | --- | --- |
| 2 | Oracle 迁 PG：机制对照清单 | Oracle 特有机制逐类在 PG 里怎么落 | ROWNUM→LIMIT/OFFSET、CONNECT BY→WITH RECURSIVE、PL/SQL→plpgsql（包/包变量/自治事务/DDL 隐式提交）、DBMS_* 包与 orafce、对象类型、序列加触发器的旧式自增→identity、dual。与 L20 两篇分工：语句清单在那边，机制级在这边 |
| 3 | ora2pg：从评估报告到导库 | 事实标准工具怎么用 | 评估报告每个数字怎么读（对象数/LOC/兼容度）、类型映射与转换配置、导出导入、与 pgloader 的分工 |
| 4 | Oracle 增量到 PG：LogMiner 与 CDC 链路 | Oracle 当源的增量怎么追 | LogMiner/XStream/GoldenGate 的现实约束、Debezium Oracle connector 的先决条件、到 PG 的落地拓扑 |

### L21.2 SQL Server 兼容（Babelfish）

**子阶段目标**：能判断一份 SQL Server 应用能不能走 Babelfish 路线，并说清这条路线的边界。

| # | 标题草案 | 回答什么问题 | 要点 |
| --- | --- | --- | --- |
| 5 | Babelfish：SQL Server 应用直接上 PG | 不改应用的迁移路线长什么样、边界在哪 | TDS 协议兼容层架构（PG fork + 扩展）、T-SQL 支持面（batch/临时表/过程/触发器/sys.* catalog）、Compass 评估打分、迁移路径、边界清单（未覆盖的 T-SQL、版本对应）。**本系列的名片篇** |
| 6 | SQL Server 增量到 PG：CDC 与复制链路 | 不走 Babelfish 时，SQL Server 当源的增量怎么追 | SQL Server CDC（change tables）与事务复制的先决条件、Debezium SQL Server connector、到 PG 的落地拓扑 |

### L21.3 MySQL 兼容

**子阶段目标**：能把一份 MySQL 应用与数据落到 PG，方言差心里有数。

| # | 标题草案 | 回答什么问题 | 要点 |
| --- | --- | --- | --- |
| 7 | MySQL 迁 PG：方言差逐类清单 | MySQL 应用改 PG，逐类要动什么 | 反引号与标识符大小写、auto_increment→identity/sequence、ON DUPLICATE KEY→ON CONFLICT、ENGINE/CHARSET 子句、GROUP_CONCAT→string_agg、日期函数、隐式类型转换行为差异、unsigned、json 类型差 |
| 8 | MySQL 增量到 PG：binlog 与 CDC 链路 | MySQL 当源的增量怎么追 | binlog（ROW 格式）协议、Debezium/Flink CDC MySQL connector、全量+增量衔接（offset/gtid）、pgloader 的 MySQL 通道 |

### L21.4 迁移工程与逻辑复制（通用）

**子阶段目标**：跨源库通用的工程方法：全量怎么搬、搬完怎么证、割接怎么切。

| # | 标题草案 | 回答什么问题 | 要点 |
| --- | --- | --- | --- |
| 9 | 全量迁移工程：评估、转换与导入 | 跨源库通用的全量流程与工具 | 流程编排（评估→转换→导入→校验）、类型映射方法论、大表切分、字符集与排序规则、各家官方工具一句话定位（工具细节在各源库篇） |
| 10 | 迁移对账：怎么证明迁对了 | 迁完之后拿什么证据说「没错」 | 行数对账、checksum、抽样比对、双跑窗口、割接与回滚预案 |
| 11 | 逻辑复制割接：零停机剧本 | 在线迁移的最后一段怎么走 | 全量 + publication/subscription 追平 + 切流的完整时序、PG→PG（升级/搬迁）；机制源码不重复（L14/L15），引用 |

### P2（按需追加）

| # | 标题草案 | 回答什么问题 |
| --- | --- | --- |
| 12 | Babelfish 深挖：T-SQL 在 PG 里怎么跑 | T-SQL 文本怎么变成 PG 里可执行的东西（parser/兼容层/内核改动）；要不要做源码级（先克隆 babelfish-for-postgresql 仓库、纳入源码引用闸门），写作时定 |
| 13 | 逻辑复制搬不动的东西与补齐方案 | DDL、序列、大对象、无主键表的 gap 清单与每条补法 |

共 13 篇：11 篇核心 + 2 篇 P2。

## 5. 落地批次

| 批次 | 内容 | 交付物 |
| --- | --- | --- |
| 一 | 系列接线 + 起步文 | learning-path.json L21 + 目录页 + 知识树 + 归期 + 数字字面量 + 台账 + 篇 1，一个 commit |
| 二 | L21.1 Oracle | 机制对照（篇 2）+ ora2pg（篇 3）+ LogMiner/CDC（篇 4） |
| 三 | L21.2 SQL Server | Babelfish（篇 5）+ CDC 链路（篇 6） |
| 四 | L21.3 MySQL | 方言差（篇 7）+ binlog/CDC（篇 8） |
| 五 | L21.4 通用 | 全量工程（篇 9）+ 对账（篇 10）+ 割接剧本（篇 11） |
| 六 | P2 | Babelfish 深挖（篇 12）+ gap 清单（篇 13），按需 |

每篇文章落地时的接线（L20 的教训直接沿用）：`learning-path.json` **两处** path_exact（stage 级 + 对应 child）→ commit → capture-dates → amend → `npm run sync` → bootstrap 派生 documents → validate → 一并 amend。

## 6. 系列接线清单（批次一的八处）

1. `data/learning-path.json`：`stages` 追加 L21（id/dir/title/goal，`match` 用 `path_prefix` 指到 `L21-compat/`）+ 四个 `children`（match 用逐篇 `path_exact`，先只登记起步文一篇，后续逐篇补）；顶部 `note` 追加一笔结构变更。
2. `docs/source-tracks/postgresql/L21-compat/_index.md`：新建系列目录页（title/description/cascade.categories/tags）。
3. 知识树：跑 bootstrap 派生 `content/series/postgresql-L21.json`（含子阶段）并刷新 `collections/postgresql.json` 的 `series_order`（策展字段保留）；`documents/postgresql-L21.json` 随起步文派生。不手写。
4. `data/journey.json`：`postgresql/L21` 归入 p5。
5. `data/date-overrides.json`：起步文日期，commit 后 capture-dates、amend 收同一笔。
6. 系列数字字面量：`agent.md` 与 `README.md` 里的「N 个系列」、`tests/test_journey_path.py` 的 `len(stages)` 断言，随实况 +1（批次一落地时基线是 130 → 131；pytorch 批次已把基线从 129 推到 130）。
7. `review/scope/` 台账：`sync-review-scope.py` 整表重算（新系列目录页进桶 1，文章进桶 5）。
8. 跑测试：`build-journey --check` + `build-knowledge validate --check-coverage` + `pytest tests/ -q`。

另有两处顺手改：合集入口 `docs/source-tracks/postgresql/_index.md` 的系列清单加 L21 一行；配色**不动**（系列复用合集配色）。

## 7. 待核验事实清单（写每篇前逐条过）

规划里的能力描述按公开常识写的，**落笔前必须逐条对官方文档/官方仓库核验**，核不出可靠来源的不写：

- Babelfish：当前版本与对应的上游 PG 版本、T-SQL 支持面现状（哪些 batch/对象类型/sys 视图）、Compass 工具的现状与评估口径、Aurora 专属与开源版的能力差（篇 5/12 的地基）；
- ora2pg：当前版本、评估报告口径、类型映射默认表（篇 3）；
- pgloader：对 MySQL / MSSQL 源的支持现状与限制（篇 3/8/9）；
- Debezium：Oracle（LogMiner/XStream 两套 connector）、SQL Server（CDC 读取）、MySQL（binlog）三个 connector 的先决条件与已知限制（篇 4/6/8）；
- Oracle 侧：LogMiner 的许可要求（GoldenGate/XStream 的 license 现实）、DDL 追踪能力（篇 4）；
- SQL Server 侧：CDC 与事务复制的开启条件、版本要求（篇 6）；
- MySQL 侧：binlog ROW 格式与 gtid 的要求（篇 8）；
- orafce：函数覆盖面与版本（篇 2）；
- Flink CDC 与 DataX 对上述源库的 connector 现状（篇 9 按需）。

## 8. 不做的事

- **不展开国产库**：openGauss/KES/DM/OceanBase 不进这个系列的篇目；国产 PG 系在割接剧本（篇 11）里最多一句带过（它们兼容 PG 协议，所以剧本通用）。国产兼容若将来要成文，另立系列再议；
- 不写云厂商产品操作手册（Aurora 控制台/DMS 控制台点哪里）——讲机制与开源工具，不讲产品操作；
- 不展开 PG 自身的性能调优与高可用——那是 L19 与复制系列的地盘；
- 不动 25 章主线链与既有 permalink；
- 不在 L20/L14/L15 既有文章里扩写——新系列自成一体，交叉点用链接。
