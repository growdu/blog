---
description: "面对 Oracle、SQL Server、MySQL 三家存量，迁到 PostgreSQL 各有哪条路：Babelfish 走兼容层、Oracle 走机制改写、MySQL 走工具转换，增量统一 CDC，割接统一逻辑复制——四条路的成本结构与选法。"
tldr: "迁 PG 不是一条路是四条：应用动不了上 Babelfish 兼容层；Oracle 机制改写、ora2pg 当评估器；MySQL 方言差加 binlog CDC；PG 自身用逻辑复制零停机割接。选路三问：应用动得了吗、窗口有多少、评估做了没。"
difficulty: 2
---

# 兼容性版图：四家怎么落到 PG

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。四条迁移路线的版图与选路判据：兼容层（Babelfish）、机制改写（Oracle→PG）、工具转换（MySQL→PG）、同构割接（PG→PG），附四家矩阵与三件通用事。PostgreSQL 18（REL_18_7）为 PG 侧基准；Babelfish/ora2pg/pgloader/Debezium 按官方公开文档口径概述，细节在各篇落地时逐版本锚定 | 2026-12-15 |

> 本文是「兼容性与迁移」系列的起步文，给全系列当地图：不进内核源码，PG 侧机制需要落锚处引主线章；工具与兼容层按官方公开文档概述，各篇展开时再逐版本锚定。

## 0. 同一个词，四条路

「明年把数据库迁到 PG」——这句话在四个团队耳朵里是完全不同的工程：

- Oracle 团队听到的是**改写**：PL/SQL 怎么变成 plpgsql，`ROWNUM`、`CONNECT BY`、几十个 `DBMS_*` 包一个个对过去；
- SQL Server 的应用负责人听到的是**驱动**：`.NET`/JDBC 的 TDS 连接串要不要换——而 Babelfish 给出的答案是「可以不换」；
- MySQL 团队听到的是**方言**：反引号、`auto_increment`、`ON DUPLICATE KEY`，一张清单改下去；
- PG 团队听到的是**割接**：源和目标本来就是 PG，问题只剩「怎么不停机换过去」。

同一个词，四条成本结构完全不同的路。迁移评估的第一件事不是挑工具，是把「走哪条路」定下来——选错了路，后面每一步都在为它买单。这篇把四条路摊开：每条路改什么、贵在哪、用什么工具、这个系列哪几篇展开它。

**一句话主旨**：迁 PG 的路线由「应用动得了吗」和「停机窗口有多少」两个问题决定——应用动不了走兼容层（Babelfish），动得了走改写（Oracle 机制对照 / MySQL 方言清单，工具是 ora2pg 与 pgloader），窗口不够就用 CDC 追增量、用逻辑复制做零停机割接；四条路共用三件通用事：全量搬运、迁移对账、割接时序。

**读者起点**：你至少管着其中一家的存量库，会写基本的 SQL，知道「schema」「增量同步」这些词指什么。不需要读过 PG 源码——需要落源码的地方，本文直接给你主线章的链接。

## 1. 四条路：谁走、改什么、贵在哪

| 路线 | 谁走 | 应用改什么 | 成本大头 | 代表工具 |
| --- | --- | --- | --- | --- |
| 兼容层 | SQL Server → PG | 基本不改 | T-SQL 兼容度评估、边界内的坑 | Babelfish（评估用 Compass） |
| 机制改写 | Oracle → PG | schema + 存储过程 + SQL | PL/SQL→plpgsql、机制级差异的改写工时 | ora2pg（评估 + 转换） |
| 工具转换 | MySQL → PG | SQL 方言 + 少量应用 | 方言差清单、全量导库后的验证 | pgloader + binlog CDC |
| 同构割接 | PG → PG | 什么都不改 | 割接编排、回滚预案 | 逻辑复制 |

### 1.1 兼容层：应用不改，PG 在底下装成 SQL Server

Babelfish 是 AWS 开源的 PG 兼容层（Aurora PostgreSQL 的 SQL Server 兼容能力与开源上游同源）：在 PostgreSQL 上架一层 **TDS 协议端点**，SQL Server 的驱动照旧连上来，T-SQL 的批处理、临时表、存储过程大部分照跑，连 `sys.*` 那套目录视图都给了一部分。

它的价值不是「T-SQL 写得比 plpgsql 好」，而是**把改写成本从工程里挪走了**：应用代码一行不动，风险集中在「我的 T-SQL 到底有多少被兼容」这一个问题上——所以这条路的第一步永远是评估打分（Compass 工具），评估报告就是这条路的工时单。边界同样清楚：兼容面之外的 T-SQL（部分系统功能、跨库操作、某些锁提示语义）要么改写、要么留在旁边那台真 SQL Server 上。

这一条在本系列后续的 Babelfish 一篇里展开：兼容面怎么评、边界在哪、迁移路径怎么走。

### 1.2 机制改写：Oracle 的难，难在机制不在语法

Oracle → PG 的语法差异是**表层**的。真正吃工时的是**机制层**：PL/SQL 的包与包变量、自治事务、DDL 隐式提交，在 PG 里各自有各自的落法；`ROWNUM` 分页、`CONNECT BY` 层级查询要换成 `LIMIT/OFFSET` 与 `WITH RECURSIVE` 的等价改写。

语句清单 L20 的两篇已经列过：[语法差异全景](../../L20-ecosystem/postgresql-vs-oracle-sqlserver-ddl/index.md)与[异同盘点](../../L20-ecosystem/postgresql-vs-oracle-sqlserver-ddl-inventory/index.md)。

改写是逐类对照的机械活，但量大——所以这条路的评估器（ora2pg 的评估报告）同样是第一步。增量同步用 Oracle 侧的日志挖掘（LogMiner，或商业的 GoldenGate/XStream——许可现实在对应篇里说清）接 Debezium 到 PG。

### 1.3 工具转换：MySQL 的难，难在散

MySQL → PG 没有机制级的鸿沟，但方言差**散**：标识符大小写、自增、冲突写入、日期函数、隐式类型转换——单条都不难，散在几百个 SQL 文件里就难。pgloader 能把全量数据连同大部分类型映射搬过去；增量靠 binlog（Debezium/Flink CDC 的 MySQL connector 是最成熟的一档）。这条路的成本大头不在工具，在**验证**：搬完之后怎么证明行为一致。

### 1.4 同构割接：源和目标都是 PG

升级大版本、搬迁机房、分库合并——源和目标都是 PG 时，schema 与应用零改动，全部成本集中在**时序**上：全量灌完、逻辑复制追平增量、挑窗口切流、留好回滚。这是四条路里唯一「没有改写」的一条，也是最考验编排的一条。

## 2. 选路三问

把四条路放进一个决策顺序里，三个问题问完，路就定了：

1. **应用代码动得了吗？**——动不了（供应商锁定、无源码、回归窗口为零），只有兼容层一条路（Babelfish）；动得了，才有改写路线的资格。这一问筛掉的路最多。
2. **停机窗口有多少？**——有维护窗口且数据量灌得完，全量导库 + 窗口内割接就够；没有窗口，增量同步（CDC）+ 零停机割接是必选项，工程复杂度上一个台阶。
3. **评估做了吗？**——每条路都有自己的评估器：Babelfish 用 Compass 打分，Oracle 用 ora2pg 报告，MySQL 过一遍方言清单。评估报告就是工时单，没做过评估就承诺工期，是在给未来的自己挖坑。

三问都答完还剩的选项，按团队技能栈挑：有 T-SQL 资产就优先保它（兼容层），有 PL/SQL 重写能力就机制改写，纯数据搬运就工具转换。

## 3. 四家矩阵：四个重点落在哪

本系列要写的四根柱子（语法差异 / 数据迁移 / 异构同步 / 逻辑复制割接），在每个源库上的落位：

| 源 | 语法差异 | 全量迁移 | 增量同步 | 割接 |
| --- | --- | --- | --- | --- |
| SQL Server | Babelfish 的 T-SQL 支持面（兼容层替你做了大半） | Babelfish 迁移路径 + Compass 评估 | SQL Server CDC → Debezium | 与 PG 侧通用 |
| Oracle | 机制级对照（PL/SQL、ROWNUM、CONNECT BY……） | ora2pg 全流程 | LogMiner / GoldenGate → Debezium | 与 PG 侧通用 |
| MySQL | 方言差逐类清单 | pgloader | binlog → Debezium / Flink CDC | 与 PG 侧通用 |
| PG | 无（同构） | 逻辑复制 Initial Sync | 逻辑复制增量 | 零停机割接剧本 |

增量同步这一列，工具是各家源库自己的（CDC 能力长在源上）；割接这一列，工具是 PG 自己的（逻辑复制长在目标上）——这也是为什么本系列按源库分子阶段、割接收在最后的通用子阶段。

## 4. 三件跨路线的通用事

不管走哪条路，有三件事谁都躲不掉，它们构成本系列的通用子阶段：

- **全量与增量的衔接**：全量导库是快照，增量是快照之后的流水，两者必须在某个一致点上接上——接不好就是丢数据或重复数据（衔接点的原理，L20 那篇[异构同步](../../L20-ecosystem/heterogeneous-db-sync-approaches-and-tools/index.md)讲过，这里讲落地）。
- **迁移对账**：搬完要有证据说「没错」——行数、checksum、抽样、双跑，对不上就别谈割接。
- **割接时序**：切流的那一刻，写流量停在哪、读流量何时换、回滚开关怎么留，全是时间问题。

## 5. 取舍：为什么按路线写版图、按源库分章

选路的第一问是「应用动得了吗」，不是「源库是谁」——所以这篇按路线组织。但展开细节时按源库分章更顺：工具链是按源库长的（ora2pg 只懂 Oracle，binlog 只在 MySQL 这边），CDC 的先决条件也是源库自己的。于是这个系列的骨架是「一个版图 + 三个源库章 + 一个通用章」，版图负责选路，源库章负责每条路的细节，通用章负责大家都躲不掉的三件事。

## 6. 结尾：带走的产物与下一篇

带走三样：四条路的成本结构表（§1）、选路三问（§2）、四家矩阵（§3）。选完路，接着读哪篇按源库定：

- SQL Server 存量：Babelfish 路线在本系列后续文章展开；
- Oracle 存量：先读机制对照，再过 ora2pg；
- MySQL 存量：方言清单加 binlog 链路；
- 已上站的深读随时可看：语句清单与语法表面在 L20 的[三库 DDL 全景](../../L20-ecosystem/postgresql-vs-oracle-sqlserver-ddl/index.md)与[异同盘点](../../L20-ecosystem/postgresql-vs-oracle-sqlserver-ddl-inventory/index.md)，同步工具原理在[异构数据库数据同步](../../L20-ecosystem/heterogeneous-db-sync-approaches-and-tools/index.md)，逻辑复制的内核机制在主线章[逻辑复制：为什么需要，怎么工作](../../L14-replication-logical/learning-path/13-logical-replication.md)，一条 DDL 在 PG 内部怎么走完在[DDL 的全链路](../../L12-commands/learning-path/19-ddl-execution-path.md)。

理解了四条路的成本结构，后面每一篇都是其中一条路的展开。
