---
description: "三库 DDL 语句清单盘点：先列三库逐字通用的相同语句，再按两库共有、同名不同义、同义不同名、一家独有四档列出不同语句，每档点名差异与迁移代价，末尾给统计总表与迁移评估顺序。"
tldr: "「对象×动词」的 21 个格子三家齐备；分叉藏在格子内部与格子之外：逐字通用 9 行免费，两库共有 12 行补实现，同名不同义 9 行补测试，同义不同名 10 行查表翻译，一家独有 21 条做方案。"
difficulty: 2
---

# PostgreSQL vs SQL Server vs Oracle：DDL 异同盘点

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。三库 DDL 语句面盘点：三库逐字通用清单、两库共有、同名不同义、同义不同名、一家独有五档对照，附统计总表与迁移评估的过滤顺序。PostgreSQL 18.7（REL_18_7）按源码树核对，SQL Server 2022 与 Oracle 19c（个别 23ai/2016+ 特性单独标注）按官方文档 | 2026-12-14 |

> 本文是「竞品对比与选型」系列的一篇语句清单稿，不进内核源码——PG 侧的行为在需要落锚处引 REL_18_7 源码树（`/work/ai/cwork/postgres-rel18_7`）与主线章，其余按官方文档。姊妹篇
> [PostgreSQL vs SQL Server vs Oracle：DDL 语法差异全景](./postgresql-vs-oracle-sqlserver-ddl/index.md)
> 已经把语法表面（大小写折叠、引号符号、schema 世界观）讲过一遍，本文只重复到「指路」为止，落在**语句清单**这一层：哪些语句三库相同、哪些不同、差异在哪一行。

## 0. 往后退一步：先盘库存，再动手

姊妹篇开头讲的是「同一份脚本三种死法」——炸在引号、炸在关键字。那是搬运一份已经存在的脚本时遇到的雷。这篇往后退一步，回答评估阶段的问题：要把一份 schema 从一家搬到另一家，工作量在哪几类语句上？

答案不能靠感觉，做法是盘库存：把三家的 DDL 语句面摊开，按「相同 → 不同」排成五档，每一档对应一种搬运代价：

| 档 | 判据 | 搬运代价 |
| --- | --- | --- |
| 三库逐字通用 | 同一句写法三家都认 | 免费 |
| 两库共有、第三家没有 | 语句在两家存在，第三家要用别的语句顶 | 补实现 |
| 同名不同义 | 语句名一样，行为不一样 | 补测试 |
| 同义不同名 | 做同一件事，动词或句式不一样 | 查表翻译 |
| 一家独有 | 另两家没有对应物 | 方案级重设计 |

**一句话主旨**：三库 DDL 的骨架——表、索引、视图、序列、模式、类型、用户七个对象族 × CREATE/ALTER/DROP 三个动词，21 个格子——是同一套 SQL 标准的骨架，三家一格不缺；真正的工作量藏在格子内部与格子之外：行为差 9 处、写法差 10 处，再加上三批各 7 条、只在一家存在的独门语句。

**读者起点**：你写过其中至少一家的建表、加索引、改表语句；语法表面为什么不同，姊妹篇讲过，这里直接用结论。读完你能拿到：五张分档表、一张统计总表、一份迁移评估的过滤顺序。

## 1. 盘点口径

先钉四条口径，后面每张表都建立在这四条上：

1. **什么算 DDL**：CREATE/ALTER/DROP 三族，加上 TRUNCATE、COMMENT、RENAME 这类对象定义与对象维护语句。GRANT/REVOKE 是 DCL，不进表——只提一句：基本形 `GRANT SELECT ON t TO u` 三家通用，权限模型的差异是另一篇文章的事。
2. **版本坐标**：PostgreSQL 18（REL_18_7）、SQL Server 2022、Oracle 19c。带 23ai、2016+ 这类标注的，说明行为在版本间挪过窝，搬脚本前先确认自己的版本。
3. **怎么数**：以「对象族 × 动词」的 21 个格子为骨干，格子里再按能力行细分——「改列类型」是一行，「加列」是另一行。第 4 节统计总表的数字，就是这几张表的行数加总。
4. **差异写到哪一层**：每行一句话点名差异，不展开；姊妹篇展开过的（临时表、事务纪律、物化视图刷新、分区实战）给链接不重复。

这篇按「档」排而不是按字母序排，取舍在评估动作本身：一次迁移评估就是一道过滤——先问「有没有对应物」（独有档，决定方案成不成立），再问「行为一样吗」（不同义档，决定测试规模），最后才轮到「动词怎么写」（不同名档，机械翻译）。相同的部分放最前，是因为它可以整块放行，不用逐行看。

先把 21 个格子的骨架亮出来，**这张骨架三库全齐**：

| 对象族 | CREATE | ALTER | DROP |
| --- | --- | --- | --- |
| 表 | 三库都有 | 三库都有——子命令最多、差异最大的语句（§3.1 第 3 行） | 三库都有 |
| 索引 | 三库都有，基本形逐字同（§2.1 第 3 行） | 三库都有（REBUILD/RENAME 各自长） | SQL Server 要 `ON t`，另两家不要（§3.1 第 6 行） |
| 视图 | 三库都有 | 改定义：SQL Server 有 `ALTER VIEW`；PG/Oracle 没有这条，靠 `CREATE OR REPLACE` 顶（§2.2 第 2 行） | 三库都有 |
| 序列 | 三库都有，核心子句逐字同（§2.1 第 5 行） | 三库都有 | 三库都有 |
| 模式（schema） | 三库都有——三种世界观，见姊妹篇 §3 | PG/SQL Server 有 `ALTER SCHEMA`；Oracle 没有这句——schema 即用户，动的是 `ALTER USER` | PG/SQL Server 有；Oracle 用 `DROP USER ... CASCADE` 连人带模式 |
| 类型 | 三库都有——但装的是三种东西（§3.1 第 4 行） | PG/Oracle 有 `ALTER TYPE`；SQL Server 只能删了重建 | 三库都有 |
| 用户/角色 | 三库都有——三种身份模型（§3.2 第 9 行） | 三库都有（`ALTER ROLE`/`ALTER USER`/`ALTER LOGIN`） | 三库都有 |

骨架之内，分叉发生在格子的内部；骨架之外，还有三批格子装不下的独门语句。下面按「相同 → 不同」过五张表。

## 2. 相同的（先列）

### 2.1 三库逐字通用：拿过来就能跑

这九行是三库 DDL 的公约数，基本形逐字相同，迁移时整块放行：

| # | 语句 | 三库共同写法 | 基本形之外要看的地方 |
| --- | --- | --- | --- |
| 1 | 建表的约束全家桶 | `NOT NULL`、`DEFAULT 常量`、`PRIMARY KEY`、`UNIQUE`、`CHECK (表达式)`、`FOREIGN KEY ... REFERENCES ...` 逐字通用；外键引用动作的**交集**是 `ON DELETE/UPDATE` 的 `CASCADE` / `SET NULL` / `NO ACTION` | `RESTRICT` 只有 PG 认，`SET DEFAULT` Oracle 不认；可延迟约束两库有一库没有（§2.2 第 7 行） |
| 2 | 后补命名约束 | `ALTER TABLE t ADD CONSTRAINT 名 CHECK/UNIQUE/FOREIGN KEY ...` 三家逐字同 | 「先挂上、回头验」三家都有、动词不同（§3.1 第 9 行） |
| 3 | 建索引基本形 | `CREATE [UNIQUE] INDEX i ON t (c ASC, d DESC)`——列清单与排序方向三家逐字同 | 表达式列/部分索引/INCLUDE 三家分岔（§2.2 第 8、9、12 行） |
| 4 | 建视图 | `CREATE VIEW v AS SELECT ...` | 定义替换的动词三家不同（§2.2 第 2 行） |
| 5 | 建序列核心子句 | `CREATE SEQUENCE s [START WITH n] [INCREMENT BY n] [MINVALUE ...] [MAXVALUE ...] [CACHE n] [CYCLE]` 核心子句三家逐字同 | 取值动词三家不同：`nextval('s')` / `s.NEXTVAL` / `NEXT VALUE FOR s`（姊妹篇 §4.5） |
| 6 | 删表基本形 | `DROP TABLE t`（单对象） | 依赖怎么处理三家三个答案（§3.1 第 2 行） |
| 7 | 删视图/删序列基本形 | `DROP VIEW v`、`DROP SEQUENCE s` | — |
| 8 | 清空表基本形 | `TRUNCATE TABLE t` | 事务纪律三家三态（§3.1 第 1 行） |
| 9 | 加列/删列基本形 | `ALTER TABLE t ADD c <类型>`（单列）、`ALTER TABLE t DROP COLUMN c` | 加列的锁与重写三家三态（§3.1 第 3 行） |

### 2.2 两库共有、第三家没有：写法一样，缺一家

第二档是「半通用」：两家之间就是同一句话，第三家要换语句顶上。值得先看分布——**PG 与 Oracle 的共同词汇最多**，12 行里占了 9 行；SQL Server 自成一套：

| # | 能力 | 通用写法（两库） | 缺的那家拿什么顶 |
| --- | --- | --- | --- |
| 1 | 对象注释 | `COMMENT ON TABLE t IS '...'`——PG、Oracle 逐字同（姊妹篇 §4.8） | SQL Server 没有 COMMENT 语句，注释住在扩展属性里，靠 `sp_addextendedproperty` 存（§3.3） |
| 2 | 视图定义替换 | `CREATE OR REPLACE VIEW`——PG、Oracle 同形 | SQL Server 用 `CREATE OR ALTER VIEW`（2016 SP1+；更老版本先 DROP） |
| 3 | 改列名 | `ALTER TABLE t RENAME COLUMN a TO b`——PG、Oracle 逐字同 | SQL Server 没有原生 DDL，用 `sp_rename`（§3.2 第 2 行） |
| 4 | 表转存（CTAS） | `CREATE TABLE t AS SELECT ...`——PG、Oracle 逐字同 | SQL Server 用 `SELECT ... INTO t FROM ...` |
| 5 | 表空间 | `CREATE TABLESPACE ...`——语句名两家同，装的东西不同：PG 是文件系统目录，Oracle 是数据文件容器 | SQL Server 没有这条语句，对位物是文件组 FILEGROUP（§3.3 第 2 行） |
| 6 | 同义词 | `CREATE SYNONYM s FOR 对象`——Oracle、SQL Server 都有 | PG 没有这条语句，用视图或 `search_path` 顶 |
| 7 | 可延迟约束 | `DEFERRABLE [INITIALLY DEFERRED]`——PG、Oracle 同形 | SQL Server 没有，延迟校验只能靠触发器变通 |
| 8 | 部分/过滤索引 | `CREATE INDEX i ON t (c) WHERE 谓词`——PG、SQL Server 同形 | Oracle 没有部分索引，用函数索引加 `CASE` 变通；SQL Server 侧谓词限制多（须确定性、不能含函数） |
| 9 | 覆盖列 | `CREATE INDEX i ON t (c) INCLUDE (d)`——PG（11+）、SQL Server 同形 | Oracle 没有 INCLUDE，只能组合索引或接受回表 |
| 10 | 物化视图 | `CREATE MATERIALIZED VIEW ... AS SELECT`——PG、Oracle 都有这条语句（刷新模型三家三态，姊妹篇 §4.4） | SQL Server 没有，对位物是索引视图——引擎实时维护，没有「刷新」概念 |
| 11 | 自增列（标准形） | `GENERATED ALWAYS/BY DEFAULT AS IDENTITY`——PG（10+）、Oracle（12c+）按 SQL 标准同形 | SQL Server 用自家列属性 `IDENTITY(seed, 增量)`（§3.2 第 3 行） |
| 12 | 函数索引 | `CREATE INDEX i ON t (lower(c))` 表达式列——PG、Oracle 逐字同 | SQL Server 不认表达式列，先造持久化计算列再索引它 |

## 3. 不同的（后列）

### 3.1 同名不同义：名字一样，行为不一样

这一档是迁移测试的靶区——语句能跑通，跑出来的行为不一样：

| # | 语句 | PostgreSQL | Oracle | SQL Server | 差异点 |
| --- | --- | --- | --- | --- | --- |
| 1 | `TRUNCATE TABLE` | 事务性：写在事务里可回滚；`RESTART IDENTITY` 重置序列、`CASCADE` 连清引用表、可一次清多张（姊妹篇 §4.6） | DDL，前后各隐式提交一次，回滚不了；回收站只收 DROP，救不了 TRUNCATE；`CASCADE` 连清带启用外键的子表 | 事务性，可回滚；最小日志；2016+ 可 `WITH (PARTITIONS (1,2))` 只清指定分区 | 同一句，「后悔药」三态 |
| 2 | `DROP TABLE` | 默认 `RESTRICT`：有依赖对象就拒绝，`CASCADE` 才连带删（视图、外键、序列、TOAST） | 被引用时拒绝，要 `CASCADE CONSTRAINTS` 才带走向它提外键的子表约束；**表进回收站**改名 `BIN$...`，可 `FLASHBACK TABLE ... TO BEFORE DROP` 捞回 | 被引用时拒绝，**没有级联选项**，必须先手动删外键；删了就是删了 | 依赖处理与误操作防护，三种设计 |
| 3 | `ADD COLUMN`（带默认值） | 拿全表 `AccessExclusive` 锁——PG 11 起常量默认值走**缺失值**机制免重写，但 `now()` 这类易变默认**仍要重写**（主线《DDL 的全链路：从命令分派到落盘》第 8/9 节） | 11g 起元数据级，默认值虚拟读，几乎瞬时 | 元数据级；默认值成为**命名约束对象**，不命名会生成随机名 | 「加列快不快」看默认值表达式，锁的宽度另说 |
| 4 | `CREATE TYPE` | 造**枚举、复合、范围**类型——给列用的数据类型 | 造**对象类型**——带方法、支持继承，面向对象那套 | 造别名类型（基类型改名）或表类型（表变量用） | 同一句，三家装的是三种东西 |
| 5 | `ALTER SYSTEM` | 写 `postgresql.auto.conf`，改的是**集群运行参数** | 改**实例参数**，`SCOPE = MEMORY/SPFILE/BOTH` 决定生效面 | 没有这条语句，`sp_configure` 顶上 | 同名语句，管的不是同一层参数 |
| 6 | `DROP INDEX` | `DROP INDEX i` | `DROP INDEX i` | `DROP INDEX i ON t`——索引名的作用域在表内，表名不能省 | 就差一个 `ON`，是脚本批改的高频雷 |
| 7 | 防御性 `IF EXISTS` | `DROP ... IF EXISTS` 全对象覆盖，`CREATE ... IF NOT EXISTS` 也有（姊妹篇 §4.7） | 19c 两样都没有，惯例是 PL/SQL 匿名块吞异常（23ai 起 DROP 侧补上） | `DROP ... IF EXISTS`（2016+）；CREATE 侧没有 `IF NOT EXISTS`，惯用 `IF NOT EXISTS (...) CREATE ...` | 同一个需求，三种覆盖面与三种惯用形 |
| 8 | 给自增列手工塞值 | `INSERT ... OVERRIDING SYSTEM VALUE`（标准，REL_18_7 `insert.sgml` 在案） | `GENERATED ALWAYS` 的列直接插报 `ORA-32795`，除非建列时就用 `BY DEFAULT` | `SET IDENTITY_INSERT t ON`（会话开关） | 数据搬运都要过的关，三把不同的钥匙 |
| 9 | 约束的「先加上、回头验」 | `ADD CONSTRAINT ... NOT VALID` 挂空标签，低峰 `VALIDATE CONSTRAINT` 补验——补验只拿 `SHARE UPDATE EXCLUSIVE`，不阻塞读写 | `ENABLE NOVALIDATE` 先挂不验，低峰 `ENABLE VALIDATE` 补验存量 | `WITH NOCHECK ADD` 加上但不验，且**不被优化器信任**；`WITH CHECK CHECK CONSTRAINT` 补验才恢复信任 | 同一目的三套子句，第二步的验证姿势与信任模型各不同 |

事务纪律（DDL 算不算事务）与临时表两处，姊妹篇 §5、§6 有完整表，这里不重复。

### 3.2 同义不同名：同一件事，三家三个动词

这一档是脚本翻译的查表区——工作量按行数算，机械但密集：

| # | 能力 | PostgreSQL | Oracle | SQL Server |
| --- | --- | --- | --- | --- |
| 1 | 改列类型 | `ALTER COLUMN ... TYPE 新类型 [USING 表达式]`——隐式换算不成立时 `USING` 必写 | `MODIFY (c 新类型)`——多数数值/字符互换隐式完成 | `ALTER COLUMN c 新类型`——列上挂着索引/主键/约束时直接拒绝，先拆后改（姊妹篇 §4.2） |
| 2 | 改表名/改列名 | `ALTER TABLE t RENAME TO 新名`、`RENAME COLUMN a TO b`——真 DDL，引用随目录走 | 同左；另有一条只管表的 `RENAME t TO 新名` | `sp_rename`——存储过程形态，**不更新任何引用** |
| 3 | 自增 | 标准形 `GENERATED ... AS IDENTITY`（10+）；方言 `serial` 仍在 | 标准形（12c+）；更早的年代是序列加触发器 | 列属性 `IDENTITY(1,1)`；独立序列 2012+ 才有 |
| 4 | 生成列/计算列 | `GENERATED ALWAYS AS (表达式) STORED`（12+，必须落盘）；18 起也有 VIRTUAL | 虚拟列 `c AS (表达式)`（11g+）——**只虚拟**，不落盘但可索引 | `c AS 表达式 [PERSISTED]`——落不落盘**可选** |
| 5 | 布尔列 | 原生 `boolean` | 没有，惯例 `NUMBER(1)` 或 `CHAR(1)` 加 CHECK（姊妹篇 §4.1） | `bit`（0/1/NULL） |
| 6 | 触发器 | 触发器只是壳，逻辑在函数里：`EXECUTE FUNCTION ...`（PG 11 前叫 EXECUTE PROCEDURE） | `BEFORE/AFTER/INSTEAD OF`，另有复合触发器；逻辑内联 PL/SQL | `AFTER/FOR/INSTEAD OF`；逻辑内联 T-SQL |
| 7 | 给 DDL 挂钩子 | `CREATE EVENT TRIGGER`（事件触发器，托付给函数） | `CREATE TRIGGER ... AFTER DDL ON SCHEMA/DATABASE` | `CREATE TRIGGER ... ON DATABASE/ALL SERVER FOR DDL_*` |
| 8 | 跨库引用 | FDW 四件套：`CREATE EXTENSION postgres_fdw` + `CREATE SERVER` + `CREATE USER MAPPING` + `CREATE FOREIGN TABLE` | `CREATE DATABASE LINK d CONNECT TO ... USING 'tns'`，之后 `SELECT * FROM t@d` | linked server：`sp_addlinkedserver`，四部名或 `OPENQUERY` |
| 9 | 身份模型 | `CREATE ROLE`——角色即用户，集群级，不分库 | `CREATE USER u IDENTIFIED BY ...`——用户即 schema，自带同名模式 | 两层：`CREATE LOGIN`（实例）+ `CREATE USER`（库） |
| 10 | 表的物理形态 | 无语句——堆表是唯一形态，`CLUSTER` 命令只是一次性重排（姊妹篇 §4.3） | `CREATE TABLE ... ORGANIZATION INDEX`（IOT，真索引组织） | `CREATE CLUSTERED INDEX`——聚集索引就是表本身 |

### 3.3 一家独有：另两家没有对应物

这一档是评估阶段最先要看的——这些语句在别家不是「写法不同」，是没有对应物，搬过去要重新设计，不是翻译。独有语句清单是三家架构取舍的直接投影：

**PostgreSQL 独有（7 条）**——共同主题：可扩展性是一等公民，外部世界进主语法。

| # | 语句 | 是什么 |
| --- | --- | --- |
| 1 | `CREATE EXTENSION` | 一条语句装进一包对象（类型、函数、操作符类）；另两家的对位物是安装脚本/安装程序，不是语句 |
| 2 | `CREATE DOMAIN` | 带约束的域类型，CHECK 内置在类型上；SQL Server 有个不带约束的表亲（`CREATE TYPE ... FROM`），Oracle 没有 |
| 3 | `CREATE COLLATION` | 排序规则做成对象；另两家在库级/实例级配置，不建对象 |
| 4 | `CREATE TEXT SEARCH CONFIGURATION/DICTIONARY/...` 一族 | 全文搜索的配置、字典、模板全是 DDL 对象，可组合可替换 |
| 5 | `CREATE FOREIGN DATA WRAPPER` / `CREATE SERVER` / `CREATE FOREIGN TABLE` / `IMPORT FOREIGN SCHEMA` | 外部数据包装器框架——跨库引用（§3.2 第 8 行）只是它的一类用途 |
| 6 | `CREATE PUBLICATION` / `CREATE SUBSCRIPTION` | 逻辑复制的两端都是一等 DDL；另两家的对位物在包/工具层（GoldenGate、复制功能），不在 CREATE 语句里 |
| 7 | `UNLOGGED` 表属性与 `ALTER TABLE ... SET LOGGED/UNLOGGED` | 整表不写 WAL 的开关。Oracle 有形近的 `NOLOGGING`——但语义不同：NOLOGGING 只省部分操作的 redo，UNLOGGED 是崩溃后整表清空，别望文生义 |

**Oracle 独有（7 条）**——共同主题：企业级的误操作防护与历史沉淀。

| # | 语句 | 是什么 |
| --- | --- | --- |
| 1 | `FLASHBACK TABLE t TO BEFORE DROP` 与 `PURGE` | 回收站的取件与销毁——DROP 不再是不可逆操作（§3.1 第 2 行） |
| 2 | `SELECT ... AS OF SCN/TIMESTAMP`、`FLASHBACK TABLE ... TO SCN` | 基于撤销数据的时间旅行，查询与表各自有语句 |
| 3 | `CREATE MATERIALIZED VIEW LOG` | 物化视图快速刷新的前提——基表上的变更流水账；PG 刷新走快照加并发刷，不需要这条 |
| 4 | `CREATE DATABASE LINK` | 跨库引用做成对象，`t@d` 直接用（§3.2 第 8 行） |
| 5 | `ALTER TABLE ... SET UNUSED COLUMN c` | 逻辑删列：列立刻不可见，目录行留着，低峰 `DROP UNUSED COLUMNS` 再物理清——大表改结构的独门缓冲 |
| 6 | `CREATE PROFILE` | 口令策略与资源限额做成对象，绑给用户 |
| 7 | `CREATE CLUSTER`（考古） | 上古的索引簇对象，与 PG 的 `CLUSTER` 命令**毫无关系**——后者只是把表按索引重排一遍的维护命令；新项目不要踩 |

**SQL Server 独有（7 条）**——共同主题：实例-库两层的世界与存储治理。

| # | 语句 | 是什么 |
| --- | --- | --- |
| 1 | `CREATE PARTITION FUNCTION` + `CREATE PARTITION SCHEME` | 分区拆成两个独立对象，建表时 `ON 方案 (列)` 挂上去；PG/Oracle 都是建表内联 `PARTITION BY`（展开见[分区实战](../../L07-access-nbtree/postgresql-vs-sqlserver-partitioning/index.md)） |
| 2 | `ALTER DATABASE ... ADD FILEGROUP` | 文件组：库内文件逻辑分组，`CREATE TABLE ... ON 文件组` 决定表放哪；PG/Oracle 的对位物是 TABLESPACE（§2.2 第 5 行） |
| 3 | `CREATE COLUMNSTORE INDEX` | 列存索引是一等 DDL；Oracle 的对位物是 `INMEMORY` 表属性（列式压缩内存池），PG 没有内核级列存 |
| 4 | `ALTER DATABASE ... SET READ_COMMITTED_SNAPSHOT ON` | 读提交快照是**库级 DDL 开关**；PG/Oracle 不用配——多版本天生开着，没有对应语句 |
| 5 | `sp_addextendedproperty` | 对象注释的家（§2.2 第 1 行） |
| 6 | `sp_rename` | 改名不走 ALTER，走存储过程，且不更新引用（§3.2 第 2 行） |
| 7 | `CREATE RULE` / `CREATE DEFAULT`（考古） | 2005 起标记弃用的老约束机制，老库里还能撞见，见到按 CHECK/DEFAULT 迁移 |

## 4. 统计总表

把五张表的行数加起来：

| 档 | 行数 | 分布 | 搬运代价 |
| --- | --- | --- | --- |
| 三库逐字通用 | 9 | 约束与基本形（§2.1） | 免费，整块放行 |
| 两库共有、第三家没有 | 12 | PG↔Oracle 9 行、PG↔SQL Server 2 行、Oracle↔SQL Server 1 行（§2.2） | 补第三家的实现 |
| 同名不同义 | 9 | 集中在行为差（§3.1） | 每行配一条测试 |
| 同义不同名 | 10 | 集中在动词差（§3.2） | 查表翻译，机械 |
| 一家独有 | 21 | PG 7、Oracle 7、SQL Server 7（§3.3） | 方案级重设计 |

两个读数值得多看一眼：

- **共同词汇的亲缘图**：两库共有的 12 行里 PG↔Oracle 占 9 行。PG 与 Oracle 共享 SQL 标准的血统，SQL Server 自成一套——从 Oracle 迁 PG，大多数语句是「查表翻译」；从 SQL Server 迁，更多是「补实现」。
- **代价分布不均匀**：21 行逐字与共有档是「放行与补」，19 行同名/同义差是「测与译」，21 条独有语句才是方案级问题。**评估顺序要倒过来走**：先过独有档（决定方案成不成立），再过同名不同义档（决定测试规模），最后逐字档直接放行。

## 5. 这份清单怎么用

一次迁移评估按四步走：

1. **过滤独有档**：对着 §3.3 把源库 schema 扫一遍（回收站、FILEGROUP、COLUMNSTORE、`t@d`……），每一处都是设计决策，不是改写。这一步决定项目能不能做、做多大。
2. **数同名不同义**：TRUNCATE、DROP、加列这些高频语句，行为差要配测试——尤其 PG 的 `RESTRICT`、Oracle 的 `CASCADE CONSTRAINTS`、SQL Server 的「先手删外键」这一组，漏了在半路炸。
3. **翻译同义不同名**：§3.2 按行查表即可，`MODIFY` / `ALTER COLUMN` / `sp_rename` 是高频三兄弟。
4. **放行逐字档**：§2.1 整块过，只盯它每行「基本形之外」那一列点名的例外。

清单的另一半用法是反向的：看懂一家**为什么**长成这样。PG 的独有语句全在说「扩展」，Oracle 的全在说「误操作防护」，SQL Server 的全在说「实例-库两层与存储治理」——语句清单是架构取舍的投影，选型时拿自家需求对这张清单，比看特性对比表更快。

## 6. 结尾：带走的产物与下一篇

带走四样：五张分档表（§2/§3，61 行语句对照）、一张统计总表（§4）、迁移评估的四步过滤顺序（§5）、以及一条判断——**三库 DDL 骨架同门，工作量藏在格子内部与格子之外：独有档决定方案，行为档决定测试，动词档决定翻译工时**。

下一篇按需取：

- 语句的表面为什么长那样（大小写、引号、符号、schema），看姊妹篇
  [PostgreSQL vs SQL Server vs Oracle：DDL 语法差异全景](./postgresql-vs-oracle-sqlserver-ddl/index.md)——两篇合起来是三库 DDL 的完整对照；
- 分区这一处差异要展开成实战的，看
  [PostgreSQL vs SQL Server 分区表实战](../../L07-access-nbtree/postgresql-vs-sqlserver-partitioning/index.md)；
- 想看这份清单里 PG 侧的语句落到源码哪里（`ProcessUtility` 的 switch、目录三原语、`pg_depend` 级联删除），看主线章
  [DDL 的全链路：从命令分派到落盘](../../L12-commands/learning-path/19-ddl-execution-path.md)。
