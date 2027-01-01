---
description: "三库 DDL 语法差异全景:标识符大小写折叠方向、引号符号矩阵、$ # @ 的特殊含义、schema 的三种世界观,以及 CREATE/ALTER/INDEX/视图/序列/TRUNCATE 的逐语句差异表。"
tldr: "PG 裸名字折成小写、Oracle 折成大写、SQL Server 看排序规则;引号各有私货——双引号、[ ]、$$、N'';schema 在 Oracle 是用户、在 PG 靠 search_path、在 SS 是 dbo。"
difficulty: 2
---

# PostgreSQL vs SQL Server vs Oracle:DDL 语法差异全景——大小写、引号与特殊符号

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,三库 DDL 语法对照,标识符规则核对 PostgreSQL 18.7(REL_18_7)词法源码,SQL Server 2022 与 Oracle 19c 按官方文档 | 2026-12-10 |

> 本文是「竞品对比与选型」阶段的一篇语法对照稿,不进内核源码,只在标识符规则上引用了 PG 的词法实现来钉住行为。同阶段前文:
>
> - [PG "Don't Do This" 完整中文版](./pg-dont-do-this/index.html)——本文第 5 节「别用 char(n)」「别用 varchar(n) 当万能」这些结论的原始出处
> - [数据库选型的十一个维度](./database-selection-dimensions/index.html)——语法差异只是选型的一根轴,全景在那篇
> - 分区的逐语句对照(含 `PARTITION BY` 三库差异)本文不重复,看 [PostgreSQL vs SQL Server 分区表实战](../../L07-access-nbtree/postgresql-vs-sqlserver-partitioning/index.html)

## 0. 同一份脚本,三种死法

先看一个真实迁移现场的浓缩版。从 Oracle 导出了一份建表脚本,拿到 PostgreSQL 上跑,连炸三次:

```sql
-- 第一次:表建出来了,名字却是大写的
CREATE TABLE "USER_INFO" (
    "ID"        NUMBER(10) PRIMARY KEY,
    "STATUS"    VARCHAR2(32) DEFAULT 'ACTIVE'
);

-- 第二次:改列类型,PG 不认识 MODIFY
ALTER TABLE "USER_INFO" MODIFY ("STATUS" VARCHAR2(100));
-- ERROR:  syntax error at or near "("

-- 第三次:不带引号查,查不到
SELECT * FROM user_info;
-- ERROR:  relation "user_info" does not exist
```

第一处炸在**引号与大写**:Oracle 导出工具给每个标识符套上双引号,而 PG 的双引号是「从今往后按字面大小写、一个字符都不能差」的永久承诺——建出来的表叫 `USER_INFO`,不带引号写的 `user_info` 在 PG 眼里是另一个名字。

第二处炸在**关键字**:`MODIFY` 是 Oracle 的改列语法,PG 用 `ALTER COLUMN ... TYPE`,SQL Server 用 `ALTER COLUMN`(不带 TYPE 一词)。三库做同一件事,动词都不一样。

第三处不需要脚本出错就会发生:同样的库,SQL Server 上 `SELECT * FROM user_info` 反而**能查到** `USER_INFO`——因为默认排序规则下它的标识符比较不区分大小写。

这三个现场背后是三库对同一句 DDL 的三套世界观。本文把这套差异整理成三张矩阵(大小写、特殊符号、schema)和一张逐语句差异表,最后给每库一条「迁移前自查 SQL」。

**一句话主旨**:DDL 语法 90% 是 SQL 标准,三库都遵守;剩下 10%——标识符怎么折叠、引号认哪个符号、schema 是什么、`MODIFY` 还是 `ALTER COLUMN`、DDL 提交不提交——每一处都是迁移脚本的雷区,而且**每一处都能追溯到三库对「一个名字是什么」的不同回答**。

**读者起点**:你写过其中至少一家的建表语句,知道 SQL 标准里的 `CREATE TABLE`/`ALTER`/`INDEX` 长什么样。不需要三库都上手过。**读完你能拿到**:一张符号矩阵(双引号/中括号/反引号/`$`/`#`/`@` 谁认谁不认)、一张类型映射表、逐语句差异表、每库一条自查 SQL。

---

## 1. 大小写:三库对「裸名字」的三种处理

DDL 里 90% 的名字是裸写的(不带引号)。三库对裸名字的处理,构成了所有大小写问题的根源:

|  | PostgreSQL | Oracle | SQL Server |
| --- | --- | --- | --- |
| 裸标识符折叠 | **折成小写** | **折成大写** | **不折叠**,按书写原样存元数据 |
| `CREATE TABLE Foo` 后目录里的名字 | `foo` | `FOO` | `Foo` |
| 之后裸写 `foo` / `FOO` / `Foo` 能不能查到 | 都能(都折叠成 `foo`) | 都能(都折叠成 `FOO`) | 默认实例上都能(排序规则比较不分大小写) |
| 引号建名 `"Foo"` 之后,裸写 `Foo` | **查不到**(那是 `foo`) | **查不到**(那是 `FOO`) | 能(比较不分大小写) |

PG 的折叠不是文档描述,是词法层的硬行为。标识符进解析器就先转小写,`src/backend/parser/scansup.c:downcase_identifier`:

```c
// src/backend/parser/scansup.c:42-47
/*
 * a workhorse for downcase_truncate_identifier
 */
char *
downcase_identifier(const char *ident, int len, bool warn, bool truncate)
{
```

调用链上的函数名 `downcase_truncate_identifier` 把两件事都说全了:**折叠**之外还有**截断**——PG 的标识符上限 63 字节(`src/include/pg_config_manual.h:NAMEDATALEN` 的 `#define NAMEDATALEN 64`,减去结束符),超长时静默截到 63 字节并给一条 NOTICE;Oracle 12.2 起 128 字节(此前 30!),SQL Server 128 字符。Oracle 那个 30→128 的跳变本身就是一个迁移暗雷:老库里靠 30 字节上限约束的命名,在 PG 的 63 字节下反而可能**相撞**。

引号则把折叠彻底关掉。双引号里的名字从建库那一刻起就是字面值,永久敏感——这就是第 0 节第一炸的机制。`pg_dump` 导出的 PG 脚本里所有标识符都带双引号(哪怕是小写),这不为改大小写,只为防保留字冲突,无副作用;而 Oracle 工具导出的大写加引号版本,在 PG 上就埋了雷。

**三库再各补一条容易漏的**:

- PG 里**保留字当标识符**必须加引号(`"user"`, `"order"`, `"group"`),Oracle/SQL Server 同样有各自的保留字表,三份表不重合——`USER` 在 Oracle 是保留字、在 SQL Server 不是;`ORDER` 三家都是。
- Oracle 有个反直觉行为:双引号建出**小写**对象(`"foo"`)之后,这个对象不能再用裸名访问,也**没有**任何会话开关能救;唯一解法是别这么建。
- SQL Server 的排序规则是**库级可配**的,装库时选了 `_CS`(case-sensitive)后缀,裸标识符才开始分大小写——所以「SQL Server 不分大小写」这句话严格说只对默认排序规则成立。数据比较同理,下一小节。

### 1.1 数据的大小写:标识符之外,还有值

标识符只是第一层,值的比较三库也不一致:

- **PostgreSQL**:文本比较永远区分大小写(`'abc' = 'ABC'` 为假)。要不分大小写得显式上 `citext` 扩展、表达式索引 `lower(col)` 或 `COLLATE "C"`.
- **Oracle**:同样永远区分。`NLS_SORT`/`NLS_COMP` 只影响排序与比较的**语言规则**,不影响英文大小写;19c **没有列级 collation**,23ai 才引入 `COLLATE` 子句。
- **SQL Server**:完全由**排序规则**决定。`_CI_` 后缀(默认)下 `'abc' = 'ABC'` 为真,连带产生一个爆雷场景:**唯一约束/唯一索引把 `'abc'` 和 `'ABC'` 判为重复**,插入第二个直接冲突。从 PG/Oracle 迁过去的人在这里丢数据完整性,从 SQL Server 迁出来的人反过来发现「明明有唯一约束怎么两个大小写不同的都进来了」。

列级 collation 三家的写法也各不同:SQL Server `col varchar(10) COLLATE Japanese_CI_AS`,PG `col text COLLATE "ja_JP"`,Oracle 19c 没有这个子句(列级排序规则是 23ai 的新东西)。

---

## 2. 特殊符号矩阵:谁认哪个引号、`$`/`#`/`@` 都是什么

这一节正面回答引号与符号的问题。先给总矩阵,再逐个拆。

| 符号 | PostgreSQL | Oracle | SQL Server | 说明 |
| --- | --- | --- | --- | --- |
| `"双引号"` | ✅ 唯一的标识符引号 | ✅ 唯一的标识符引号 | ⚠️ 仅当 `QUOTED_IDENTIFIER ON`(主流驱动默认 ON,可被 SET 关掉) | SQL 标准的定界标识符 |
| `[中括号]` | ❌(`col[1]` 是数组下标) | ❌ | ✅ **永远可用**,不受任何 SET 影响 | T-SQL 私有扩展,SQL Server 的保险牌 |
| `` `反引号 `` | ❌ 语法错误 | ❌ | ❌ | **只有 MySQL/MariaDB** 认;三家都没有,MySQL 惯了的人最常踩 |
| `{大括号}` | ❌ | ⚠️ 仅作 `q'{}'` 替代引号的界符 | ❌ | 不是标识符引号,见下文 Oracle `q''` |
| `$`(标识符内) | ✅ 允许(不能打头) | ✅ 允许 | ✅ 允许 | 三库都认,但组合出的名字互相不通 |
| `#`(标识符内) | ❌ 裸写不允许 | ✅ 允许 | ✅ 允许 | 见下文 SQL Server 打头时的特殊含义 |
| `@` | ❌ | ❌(是 dblink 后缀) | ✅ 标识符内允许;**打头是变量** | 三种身份,见下文 |
| `$$`(PG) | ✅ dollar-quoting | ❌(用 `q''`) | ❌ | PG 函数体专用,见下文 |

### 2.1 双引号:标准答案,但 SQL Server 有开关

`"..."` 是 SQL 标准的定界标识符,PG 和 Oracle 无条件支持,行为一致(引号内字面大小写、可含空格与保留字)。SQL Server 的微妙在于双引号受**会话开关** `SET QUOTED_IDENTIFIER` 控制:ON 时是标识符引号,OFF 时双引号内容按**字符串字面量**解析——`CREATE TABLE "t1" ...` 在 OFF 的会话里直接报错(建表语句里冒出来一个字符串)。

现代栈(ADO.NET/ODBC/JDBC/SSMS)默认帮你把开关打开,所以大多数人从未见过 OFF;但老旧连接、某些 ETL 工具和手工 `SET` 过的会话会突然翻车。**在 SQL Server 上永远用中括号,双引号留给标准语法**——这也是微软文档自己的建议。

### 2.2 中括号:SQL Server 的保险牌,PG 里的另一个身份

`[Name With Space]` 在 T-SQL 里无条件下括号,不受 `QUOTED_IDENTIFIER` 影响,是 SQL Server 生成脚本与系统元数据(`sys.` 视图输出)的默认形态。**它是 T-SQL 私有的**,拿到 PG/Oracle 就是语法错误。

PG 这边有个容易被误伤的巧合:方括号在 PG 语法里是**数组下标**——`phone[1]` 会被解析成「取 phone 数组的第 1 个元素」。所以把 T-SQL 的 `UPDATE t SET [phone] = ...` 机械替换成 `UPDATE t SET [phone] = ...` 连报错都报不到点子上,PG 会去解释下标。迁移工具先做符号翻译(`[ ]` → `"`),再谈语义。

### 2.3 反引号与大括号:三库都没有,顺手认个亲戚

反引号 `` ` `` 是 MySQL/MariaDB 的标识符引号,**三库全都不认**。它是跨库脚本里最高频的语法错误来源——MySQL 惯了的人下意识反引号,PG 直接 `syntax error at or near "`"。大括号同理,没有哪家拿它当标识符引号;Oracle 的 `q'{...}'` 里它只是字符串替代引号的一种界符(见 2.6)。

### 2.4 `$`:标识符字符集与 dollar-quoting,两件事

`$` 在三库的身份完全不同,值得单独拆开。

**作为标识符组成部分**:`$` 在三库里都**允许出现在非首位置**——这是 Oracle 生态里大量对象名的来源(`V$SESSION`、`ORD_ORDER$OK` 这类内部命名),也是 Oracle → 别家迁移的著名雷点:

- **Oracle**:裸标识符允许字母开头的 `字母 数字 _ $ #` 组合,`$` `#` 都合法。`V$SESSION` 这类系统视图名字里的 `$` 是官方用法。
- **PostgreSQL**:裸标识符允许 `$`,但不能打头。这不是文档约定,是词法定义,`src/backend/parser/scan.l`:

```c
// src/backend/parser/scan.l:332-335
ident_start		[A-Za-z\200-\377_]
ident_cont		[A-Za-z\200-\377_0-9\$]

identifier		{ident_start}{ident_cont}*
```

`ident_cont` 里有 `\$`,而 `ident_start` 没有——**首字符不许 `$`,后续随便**,一行正则钉死了全部规则。所以 Oracle 的 `ORD$T1` 在 PG 上裸写就能建,反而在 SQL Server 上必须 `[ORD$T1]`。
- **SQL Server**:`$` 允许出现在后续字符里,裸写 `ord$t1` 合法;但 Oracle 风格的 `V$SESSION` 全大写加 `$` 在实际运维里通常还是套中括号图个安心。

`$` **打头**则三库都只认引号(`"$temp"`),裸写都不行。

**作为 PG 的字符串语法**:dollar-quoting(`$$...$$`,可带标签 `$fn$...$fn$`)是 PG 的独创,用于函数体这类含大量引号的文本,省掉所有转义:

```sql
CREATE FUNCTION audit_now() RETURNS timestamptz AS $$
BEGIN
    RETURN now();   -- 里面的单引号、双引号都不用转
END $$ LANGUAGE plpgsql;
```

词法上它是一条独立规则,`src/backend/parser/scan.l:quotes`:

```c
// src/backend/parser/scan.l:276-288
/* $foo$ style quotes ("dollar quoting")
 * The quoted string starts with $foo$ where "foo" is an optional string
 * in the form of an identifier, except that it may not contain "$",
 * and extends to the first occurrence of an identical string.
 * There is *no* processing of the quoted text.
 *
 * {dolqfailed} is an error rule to avoid scanner backup when {dolqdelim}
 * fails to match its trailing "$".
 */
dolq_start		[A-Za-z\200-\377_]
dolq_cont		[A-Za-z\200-\377_0-9]
dolqdelim		\$({dolq_start}{dolq_cont}*)?\$
dolqfailed		\${dolq_start}{dolq_cont}*
```

注释里那句「There is *no* processing of the quoted text」就是 dollar-quoting 的全部卖点:界内文本零处理。Oracle 与 SQL Server 都没有对应物——Oracle 存储过程体靠 `IS/AS ... END;` 天然闭合,不需要;T-SQL 靠 `AS BEGIN ... END`,也不需要。所以 dollar-quoting 是「PG 需要它」而不是「谁先进」:`LANGUAGE plpgsql AS $$...$$` 的函数体是一整段字符串字面量,不用 `$` 界符就得写 `E'...\'...'` 的地狱转义。

### 2.5 `#` 与 `@`:同一个符号,三份身份表

`#`:Oracle 允许出现在裸标识符的后续字符里(一些老系统对象带 `#`);SQL Server 同样允许,**但它打头时有保留含义**——`#t` 是本地临时表、`##t` 是全局临时表(第 7 节展开),所以建普通表千万别起 `#` 开头的名字;PG 的裸标识符**完全不允许** `#`(要加引号)。

`@`:SQL Server 里 `@` 打头是**变量与过程参数**(`@p INT`、`DECLARE @i INT`),`@@` 打头是全局状态(`@@ROWCOUNT`),标识符中间的 `@` 也合法;Oracle 里裸标识符**不含** `@`,因为 `@` 有自己的岗位——**dblink 后缀**(`SELECT * FROM t@remote_db`);PG 里 `@` 与标识符无关(裸写不合法),只在操作符里出现(`@>` 数组包含)。

### 2.6 字符串字面量三套写法

DDL 的 DEFAULT、CHECK 里有大量字符串,转义规则三库也有差异:

| 需求 | PostgreSQL | Oracle | SQL Server |
| --- | --- | --- | --- |
| 转义单引号 | `'don''t'` | `'don''t'` | `'don''t'` |
| Unicode 字面量 | 直接写 | `N'...'`(NVARCHAR2 用) | `N'...'`——**漏写 N 的中文进 varchar 列会变问号** |
| 含大量引号的文本 | `$$...$$` 或 `$tag$...$tag$` | `q'[It's]'`,界符可用 `[ ] { } ( ) < >` 或任意对称双字符 | 没有替代引号,只能翻倍单引号 |
| 反斜杠转义 | 默认**不转**(`standard_conforming_strings on`);老代码的 `E'\n'` 是显式转义串 | 不转 | 不转 |

最容易踩的是最后两格的交叉:Oracle 迁移过来的代码习惯用 `q'[...]'` 包大段文本,PG 上要换成 `$tag$...$tag$`;反过来 PG 函数体里的 `$$`,在 Oracle 里要换成 `q'[...]'`。

### 2.7 语句分隔与批处理:分号之外

分号三家通用,但**批边界**各家不同:psql 是 `;`(多语句函数体里靠 dollar-quoting 保住分号);SQL*Plus 里 `;` 提交语句、`/` 重新执行缓冲区(PL/SQL 块结尾**必须**跟一行 `/`);SSMS/sqlcmd 的 `GO` 是**客户端批分隔符**——它根本不是 T-SQL 语法,服务端收不到这个词,自写脚本解析器时要把 `GO` 当行首标记自己切批。

---

## 3. schema:三种世界观

「schema」在三库里是三个不同的东西,这是所有跨库设计讨论里误会最深的一处。

|  | PostgreSQL | Oracle | SQL Server |
| --- | --- | --- | --- |
| schema 是什么 | 库内**命名空间**,与角色解耦 | **就是用户**(`schema = user`,一一对应) | 库内命名空间,2005 起与登录用户解耦 |
| 默认 schema | `search_path` 里第一个(默认 `public`) | 自己的用户名 | 用户级 `DEFAULT_SCHEMA`(默认 `dbo`) |
| 裸建表落到哪 | `search_path` 首个可写 schema | 自己的 schema | 当前用户的 DEFAULT_SCHEMA |
| 换「当前 schema」 | `SET search_path TO app, public` | `ALTER SESSION SET CURRENT_SCHEMA = app` | `EXEC ('USE db; ...')` 或显式三段名 |
| 跨库查询 | ❌ 不支持(要 postgres_fdw/dblink) | ✅ `@dblink` 跨实例 | ✅ 三段名跨库、四段名跨实例(链接服务器) |
| 建法 | `CREATE SCHEMA app`(可内嵌 DDL 原子建) | `CREATE USER app IDENTIFIED BY ...` | `CREATE SCHEMA app AUTHORIZATION principal` |

三条展开:

**Oracle 的 schema 就是用户。** 建一个「schema」实际是建用户:`CREATE USER hr IDENTIFIED BY ***`,这个用户的对象全集就是 `hr` schema。`hr.employees` 里第一段不是「命名空间」而是「别人的用户名」。实践中还有一批公共别名(公共同义词 public synonym)把 `EMPLOYEES` 直接指到 `HR.EMPLOYEES`,让所有用户裸名访问——PG 没有公共同义词(要视图或 `search_path`),SQL Server 没有公共同义词(要视图),这是一对一迁移时最容易漏的设施。

**PG 的 schema 靠 search_path 活。** `"$user", public` 这个默认值的意思是:先找与当前**角色名**同名的 schema,再找 `public`。三个常用手法:`SET search_path TO app, public`(会话级)、`SET LOCAL search_path ...`(事务级)、`ALTER ROLE app_user SET search_path = app`(角色级,相当于把 SQL Server 的 DEFAULT_SCHEMA 钉在角色上)。

另外 PG 的 `CREATE SCHEMA app CREATE TABLE t(...)` 支持**内嵌 DDL 原子建整套对象**,Oracle/SQL Server 虽然语法上也留了这个口子,实际没人这么用。

**SQL Server 是四级地址。** `server.database.schema.object` 四段名一路跨到别的服务器(链接服务器);默认 schema 是**用户属性**(`CREATE USER r WITH DEFAULT_SCHEMA = app`),不设就落 `dbo`。Oracle 用户迁过来时,惯常映射是「一个 Oracle 用户 → 一个 SQL Server schema」,而不是「→ 一个数据库」——把 schema 映射成 database 会让跨 schema 查询变成跨库查询,权限体系全变形。

**PG 没有跨库查询**这件事值得加粗:三段名 `db.schema.table` 在 PG 里能解析,但那个 db 必须是当前连接的库,写别的库名直接报错。跨库只有 fdw/dblink 一条路。从 Oracle(`@dblink`)或 SQL Server(三/四段名)迁过来的架构,凡是依赖「一个实例里多个库互查」的设计,到 PG 都要重排成「一个库多 schema」。

---

## 4. 逐语句对照:同样的 DDL,三套写法

### 4.1 CREATE TABLE:类型、自增、默认值

**类型映射**(高频类型,迁移第一张要背的表):

| 语义 | PostgreSQL | Oracle | SQL Server |
| --- | --- | --- | --- |
| 整数 | `smallint / int / bigint / numeric` | `NUMBER(p,s)` 一统天下 | `smallint / int / bigint` |
| 定长小数 | `numeric(p,s)` | `NUMBER(p,s)` | `decimal(p,s)` / `numeric(p,s)` |
| 变长字符串 | `varchar(n)` / **`text`(无上限,首选)** | `VARCHAR2(n BYTE|CHAR)` | `varchar(n)` / `varchar(max)` |
| Unicode 字符串 | `text`(编码即 UTF-8,无双轨) | `NVARCHAR2(n)` | `nvarchar(n)` / `nvarchar(max)` |
| 定长字符串 | `char(n)`(空格补齐) | `CHAR(n BYTE|CHAR)` | `char(n)` |
| 日期 | `date`(只有日期) | **`DATE` 带时分秒** | `date`(2008+,只有日期) |
| 日期时间 | `timestamp` / `timestamptz` | `TIMESTAMP [WITH TIME ZONE]` | `datetime2` / `datetimeoffset` |
| 大文本/大二进制 | `text` / `bytea` | `CLOB` / `BLOB` | `varchar(max)` / `varbinary(max)` |
| 布尔 | **`boolean` 原生** | ❌ SQL 层没有(`NUMBER(1)` 或 `'Y'/'N'`) | `bit`(0/1/NULL) |

三行值得展开:

- **Oracle 的 `DATE` 带时分秒**,精度到秒,这是「Oracle DATE = 别家的 DATETIME」的经典错位;PG/SQL Server 的 `date` 只有日期。反向迁移(别家 → Oracle)时把 `date` 映射成 Oracle `DATE`,会把「只要日期」的语义改成「带 00:00:00 的时间」。
- **Oracle 的 `VARCHAR2(n)` 默认按字节算长度**(`BYTE` 语义),UTF-8 下一列中文能存几个字取决于字符集;`NVARCHAR2` 才按字符。PG/SQL Server 的 `varchar(n)` 按字符。这是中文系统迁移的高频数据截断事故。
- **布尔**:Oracle 的 SQL 层至今没有 `BOOLEAN` 列类型(只有 PL/SQL 里有),约定俗成 `NUMBER(1)` 加 CHECK;PG 原生 `boolean`;SQL Server `bit` 每行占 1 位(8 个一字节)但只有 0/1/NULL,不接受 `true/false` 字面量。

**自增主键,三套写法**:

```sql
-- PostgreSQL / Oracle 12c+(SQL 标准)
CREATE TABLE t (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, ...);
-- PostgreSQL 还各有两条私路:serial(老,隐式建序列)与 sequence + DEFAULT nextval
-- GENERATED BY DEFAULT AS IDENTITY 则允许手工插值

-- Oracle 追加:BY DEFAULT 允许插值;ALWAYS 下手工插值报 ORA-32795
-- 还有 DEFAULT ON NULL 糖(12c):列 DEFAULT ON NULL seq.NEXTVAL

-- SQL Server(私有语法)
CREATE TABLE t (id bigint IDENTITY(1,1) PRIMARY KEY, ...);
-- 手工插值要先 SET IDENTITY_INSERT t ON;插完记得 OFF
```

PG/Oracle 的 identity 是 SQL 标准语法,`ALWAYS`/`BY DEFAULT` 的语义两家一致;差异在**兜底插值**——SQL Server 必须开 `IDENTITY_INSERT`,Oracle `ALWAYS` 直接拒绝,PG `ALWAYS` 支持 `INSERT ... OVERRIDING SYSTEM VALUE` 显式越过。批量订正历史数据时,三家的钥匙都不在同一扇门上。

**DEFAULT 三家宽严不同**:PG 的 DEFAULT 可以是任何表达式(`now()`、`gen_random_uuid()`、子查询外的任意稳定函数);Oracle 12c 起支持 `seq.NEXTVAL` 与 PL/SQL 函数,还有 `DEFAULT ON NULL`;SQL Server 支持系统函数但**不允许**标量 UDF 进 DEFAULT。另外 SQL Server 不命名 DEFAULT 约束时会生成 `DF__t__col__5A1B...` 这样的随机名,后续 diff 工具会把两套环境判为「schema 不同」——**建表时显式 `CONSTRAINT df_t_col DEFAULT ...`** 是 SQL Server 侧的纪律。

**生成列**(computed column):PG 12 起 `GENERATED ALWAYS AS (expr) STORED`(18 起还有 VIRTUAL);Oracle 11g 起虚拟列(`GENERATED ALWAYS AS (expr)`,永远是虚拟的,不落盘);SQL Server 是 `(expr) PERSISTED` 可选。三家语法表层几乎一样,差别在存储语义——「落不落盘」各选了不同默认。

### 4.2 ALTER TABLE:一个动作三个动词

| 动作 | PostgreSQL | Oracle | SQL Server |
| --- | --- | --- | --- |
| 改列类型 | `ALTER TABLE t ALTER COLUMN c **TYPE** text **USING** c::text;` | `ALTER TABLE t **MODIFY** (c varchar2(100));` | `ALTER TABLE t **ALTER COLUMN** c nvarchar(100);` |
| 改列名 | `ALTER TABLE t RENAME COLUMN a TO b;` | `ALTER TABLE t RENAME COLUMN a TO b;` | ❌ `EXEC sp_rename 'dbo.t.a', 'b', 'COLUMN';` |
| 改表名 | `ALTER TABLE t RENAME TO t2;` | `ALTER TABLE t RENAME TO t2;` | ❌ `EXEC sp_rename 'dbo.t', 't2';` |
| 加列带默认值 | 11 起元数据级,瞬间完成 | 11g 起 NOT NULL+默认元数据级 | 一直元数据级 |
| 「先别锁表改约束」 | `ADD CONSTRAINT ... **NOT VALID**` + `VALIDATE CONSTRAINT` | ✅ `ENABLE NOVALIDATE` 先挂 + `ENABLE VALIDATE` 补验 | `WITH NOCHECK` + `WITH CHECK CHECK CONSTRAINT` |
| 暂时隐藏列 | ❌ | `SET UNUSED COLUMN`(不可逆,元数据摘除) | ❌ |

三处展开:

- **改类型是三家差异最大的 DDL**。PG 的 `USING` 子句指定旧值怎么换算(`ALTER COLUMN c TYPE bigint USING c::bigint`),没有隐式转换路径时**必须**写;Oracle 的 `MODIFY` 在多数数值/字符互换上隐式完成,缩类型时要求列值为空或能装下;SQL Server 的 `ALTER COLUMN` 最霸道——**列上挂着索引、主键、CHECK、DEFAULT 时直接拒绝**,必须先拆后改,改完重建。迁移脚本的工时主要烧在这一格。
- **改名这件事,SQL Server 至今没有原生 DDL**,靠 `sp_rename` 存储过程;而且 `sp_rename` **不更新任何引用**——视图、过程、统计信息里的旧名字照旧,系统还会给你一句「Caution: changing any part of an object name could break scripts」。PG/Oracle 的 RENAME 是真 DDL,依赖目录的引用(视图定义文本除外)随目录走。
- **「先挂后验」三家都有,动词不同**(分档清单见[DDL 异同盘点](./postgresql-vs-oracle-sqlserver-ddl-inventory/index.md)):PG 的 `NOT VALID` 加外键/CHECK 先挂空标签(毫秒级,不扫全表),业务低峰再 `VALIDATE CONSTRAINT`(只锁短窗验证存量);Oracle 的口子叫 `ENABLE NOVALIDATE`,补验一步是 `ENABLE VALIDATE`;SQL Server 的 `WITH NOCHECK` 形似,但语义是「加了但**永远不验证存量**,优化器还不信任它」,要 `WITH CHECK CHECK CONSTRAINT` 补验才恢复信任。

### 4.3 CREATE INDEX:函数索引、过滤索引与 INCLUDE 的三种答案

| 能力 | PostgreSQL | Oracle | SQL Server |
| --- | --- | --- | --- |
| 表达式/函数索引 | ✅ 原生:`ON t (lower(email))` | ✅ 函数索引(内部物化成隐藏虚拟列) | ❌ **没有**,变通:加计算列再索引 |
| 部分索引(`WHERE`) | ✅ 原生:`WHERE status = 'active'` | ❌(变通:函数索引 + case) | ✅ 过滤索引 `WHERE ...`(限制多:表达式须确定、不能含函数) |
| 覆盖列 `INCLUDE` | ✅ 11+ | ❌(把列全放进 key 即可) | ✅ `INCLUDE (col)`(key 只留查询列,覆盖列挂叶级) |
| 降序索引 | ✅ 真降序物理序 | ⚠️ `DESC` 关键字存在,实际物化成函数索引 | ✅ 多列键各带 `ASC/DESC` |
| 在线建 | ✅ `CREATE INDEX CONCURRENTLY`(不阻塞写,失败可能留下 INVALID 索引要 DROP 重来) | ✅ `ONLINE` 子句 | ✅ `WITH (ONLINE = ON)`(仅企业版) |
| 聚簇 | ❌ 堆表;`CLUSTER` 命令一次性按索引重排,不维持 | IOT(`ORGANIZATION INDEX`)真聚簇 | `CLUSTERED` 索引**就是表本身** |
| 隐藏索引 | ❌ | ✅ `INVISIBLE`(11g+) | ❌(禁用索引=不可用) |

这一格的深层差异是**表的物理形态**:SQL Server 的表默认就是一个聚簇索引(没有 CLUSTERED 索引时才是堆),Oracle 默认堆表但提供 IOT,PG 永远堆表、`CLUSTER` 只是拍一次快照式重排。讨论「哪个库的二级索引更快」时,物理形态不同是前置变量。

`CONCURRENTLY` 与 `ONLINE` 也不是同一件事:PG 的并发建索引走两阶段扫描,慢得多,且失败后留下 `INVALID` 索引占着写入开销,必须手动 DROP 重试;Oracle/SQL Server 的 ONLINE 在企业版里由引擎管理临时日志,语义更接近「换灯泡不拉电闸」。

### 4.4 视图与物化视图:一个功能,三种哲学

- **PostgreSQL**:`CREATE [OR REPLACE] VIEW`(基表不存在直接报错,没有 FORCE);物化视图 `CREATE MATERIALIZED VIEW ... WITH NO DATA` + `REFRESH MATERIALIZED VIEW [CONCURRENTLY]`——快照式全量刷新,`CONCURRENTLY` 要求 MV 上有唯一索引、刷新不阻塞读但更慢。没有自动刷新,增量刷新要装 pg_ivm 扩展。
- **Oracle**:`CREATE OR REPLACE [FORCE|NOFORCE] VIEW`——**FORCE 是独门**,基表不存在也把视图建出来(部署顺序解耦的神器);物化视图是三家里最成熟的:`REFRESH FAST/COMPLETE` + `ON COMMIT/ON DEMAND` + MV 日志增量维护,还能 `QUERY REWRITE` 让优化器自动改写走 MV。
- **SQL Server**:没有物化视图,对应物是**索引视图**(schema-bound 视图 + 唯一聚簇索引):由引擎**增量实时维护**,没有「刷新」概念;代价是 restriction 清单(SCHEMABINDING、表达式确定性、无外连接……),且查询默认不自动改写(企业版例外),要 `NOEXPAND` 提示。

一句话:**Oracle 的 MV 是「预计算+增量」**,**PG 的 MV 是「快照+手动刷」**,**SQL Server 的索引视图是「实时维护+强限制」**。同一个「加速聚合查询」的需求,三家给了三种维护模型,选错模型比选错库更伤。

### 4.5 序列:同名的三家,不同的钥匙

```sql
-- PostgreSQL
CREATE SEQUENCE s AS bigint START 1 INCREMENT 1 OWNED BY t.id;  -- OWNED BY:列没了序列自动没
SELECT nextval('s');

-- Oracle
CREATE SEQUENCE s START WITH 1 INCREMENT BY 1 CACHE 20;  -- 18c 起可加 SCALE/EXTEND 防页争用
SELECT s.NEXTVAL FROM dual;   -- 以及 12c+ 的 DEFAULT 列绑定

-- SQL Server
CREATE SEQUENCE s AS bigint START WITH 1 INCREMENT BY 1;
SELECT NEXT VALUE FOR s;      -- 关键字形态,不是函数
```

`OWNED BY` 是 PG 独有的生命周期绑定(列删序列亡);Oracle 的 `seq.NEXTVAL` 是属性访问(还要 `dual` 表托一把,PG/SQL Server 都不需要);SQL Server 用 `NEXT VALUE FOR` 关键字句式。三家都有 CACHE,Oracle 18c 的 `SCALE` 是为 RAC 防索引页争用加的,另外两家没有对应物。

### 4.6 TRUNCATE 与回收站

```sql
-- PostgreSQL:事务性!可以 BEGIN; TRUNCATE t; ROLLBACK;  还能多表+重置序列
TRUNCATE TABLE t1, t2 RESTART IDENTITY CASCADE;

-- Oracle:DDL,隐式提交,不可回滚;表进回收站(改名 BIN$...)可闪回
TRUNCATE TABLE t DROP STORAGE;
DROP TABLE t PURGE;              -- PURGE:绕过回收站直接清
FLASHBACK TABLE t TO BEFORE DROP; -- 从回收站捞回来

-- SQL Server:可包在显式事务里回滚;能精准清分区
TRUNCATE TABLE t WITH (PARTITIONS (1, 2));
```

三家的「删空一张表」不是一个事务概念:Oracle 的 TRUNCATE 是 DDL,**前后各隐式提交一次**,跑之前想清楚;SQL Server 的 TRUNCATE 允许在显式事务里,`ROLLBACK` 真的能救回;PG 的事务性最彻底——TRUNCATE 就是一张普通语句,而且唯一支持**多表一起清 + 联动重置序列 + CASCADE 处理外键引用**。回收站(PURGE/BIN$ 名称/FLASHBACK DROP)是 Oracle 独有的后悔药,PG/SQL Server 都没有对象级回收站。

### 4.7 IF EXISTS、OR REPLACE:防御性语法的覆盖面

| 语法 | PostgreSQL | Oracle | SQL Server |
| --- | --- | --- | --- |
| `DROP ... IF EXISTS` | ✅ 全对象覆盖 | ⚠️ 19c **没有**(23ai 起 DROP 支持 IF EXISTS);惯用匿名块吞异常 | ✅ 2016+ |
| `CREATE ... IF NOT EXISTS` | ✅ 表/schema/索引等 | ❌ 任何版本没有 | ❌(要 `IF NOT EXISTS (SELECT ...)` 过程式包) |
| `CREATE OR REPLACE` | ✅ 函数/视图(函数**不能改返回类型**,得 DROP 重建) | ✅ 函数/过程/视图(可改签名) | ⚠️ `CREATE **OR ALTER**`(2016 SP1+,仅过程/函数/视图/触发器) |
| 回收站/闪回 | ❌ | ✅ | ❌ |

Oracle 脚本里那套 `BEGIN EXECUTE IMMEDIATE 'DROP TABLE t'; EXCEPTION WHEN OTHERS THEN NULL; END; /` 的惯用块,就是没有 IF EXISTS 的年代产物;23ai 终于补上了 DROP 的 IF EXISTS,但 CREATE IF NOT EXISTS 依旧没有。PG 在防御性语法上覆盖最全,这也是「幂等部署脚本」在 PG 上最好写的原因。

### 4.8 注释:COMMENT ON 与扩展属性

PG 与 Oracle 一致:`COMMENT ON TABLE t IS '...'; COMMENT ON COLUMN t.c IS '...';`(注释存目录,`pg_dump` 会导出)。**SQL Server 没有 COMMENT ON**,注释走扩展属性:

```sql
EXEC sp_addextendedproperty @name = N'MS_Description',
     @value = N'资金表', @level0type = N'SCHEMA', @level0name = N'dbo',
     @level1type = N'TABLE',  @level1name = N'account';
```

工具链因此分叉:从 SQL Server 迁出时,得先写脚本把扩展属性翻译成 COMMENT,否则所有注释在目标库蒸发。

---

## 5. DDL 与事务:三家的提交纪律

|  | PostgreSQL | Oracle | SQL Server |
| --- | --- | --- | --- |
| DDL 能不能回滚 | ✅ 全部,与 DML 同一事务模型 | ❌ **每条 DDL 前后各隐式提交** | ✅ 显式事务内可回滚(个别系统过程例外) |
| 典型现场 | `BEGIN; ALTER TABLE ...; ROLLBACK;` 完全可逆 | 脚本第 50 行的 DDL 出错,前 49 行**已经提交** | `BEGIN TRAN; ... ALTER ...; ROLLBACK;` 可逆 |
| 自家例外 | `CREATE INDEX CONCURRENTLY` 不能进事务块 | — | — |

这格差异决定**发布脚本怎么写**。Oracle 的迁移脚本必须自带「每步可重入」设计(先查再改、匿名块吞异常),因为一步失败意味着之前已提交、之后没跑;PG 可以把整个 schema 变更包进一个事务,失败整体回滚,配合 `NOT VALID` 控制锁窗口;SQL Server 介于中间,DDL 可回滚但要自己管理 `XACT_ABORT`。PG 唯一的例外是 `CREATE INDEX CONCURRENTLY`——它自己管理多阶段提交,不许包事务,写部署脚本时要把这一步单独拎出来。

---

## 6. 临时表:三套世界观

|  | PostgreSQL | Oracle | SQL Server |
| --- | --- | --- | --- |
| 语法 | `CREATE TEMP TABLE t ...`(落 pg_temp schema) | `CREATE **GLOBAL** TEMPORARY TABLE` / 18c `PRIVATE TEMPORARY` | `CREATE TABLE **#t**` / `##t` |
| 表定义可见性 | 会话级(断开即没;`ON COMMIT DROP` 可更短) | GLOBAL:定义**永久存目录**,数据各会话私有;PRIVATE:定义也私有 | 会话/作用域级,出作用域自动删 |
| 数据生命周期 | 默认会话,可选 `ON COMMIT DELETE/PRESERVE ROWS` | `ON COMMIT DELETE ROWS`(默认)/`PRESERVE ROWS` | 会话结束或作用域退出 |
| 名字 | 普通名,进 pg_temp | GLOBAL 同名共享定义;PRIVATE 必须以 `ORA$PTT_` 打头 | `#` 打头是语法的一部分 |
| 存放位置 | 库内(通常放临时表空间) | 临时表空间 | **tempdb** 单独一套库 |

SQL Server 把临时性写进**名字**(`#t` 的 `#` 就是语法),Oracle 把它写进**关键字**(GLOBAL/PRIVATE),PG 写进**目标 schema**(pg_temp)。三套世界观在工具链上的投影:SQL Server 的 `#temp` 让存储过程可以无声明即用(还有 tempdb 争用这个经典性能话题);Oracle 的 GLOBAL TEMPORARY 定义永久存在,代码里直接裸名引用,但「定义在目录里」这件事经常让迁移工具把它当普通表搬走;PG 的 `CREATE TEMP TABLE` 是三家里唯一一个**权限上等价普通表**的——可以对临时表建索引、跑 ANALYZE、当普通表 join。

---

## 7. 迁移自查清单:每库一条审计 SQL

迁移前先量化雷区。三条 SQL 各自找出「会在别家炸掉」的名字(示意查询,按自家版本微调):

```sql
-- PostgreSQL:找出所有「裸写会变另一个名字」的对象(引号建的非小写名)
SELECT n.nspname, c.relname
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relname <> lower(c.relname)
  AND n.nspname NOT IN ('pg_catalog', 'information_schema');

-- Oracle:找出所有非大写对象名(引号建的小写/混合名,任何裸写都够不着)
SELECT object_name, object_type
FROM user_objects
WHERE object_name <> UPPER(object_name);

-- SQL Server:当前库排序规则,以及依赖它的列级 collation(唯一约束的雷在这)
SELECT name, collation_name FROM sys.databases WHERE database_id = DB_ID();
SELECT t.name AS table_name, c.name AS column_name, c.collation_name
FROM sys.columns c JOIN sys.tables t ON t.object_id = c.object_id
WHERE c.collation_name LIKE '%_CI_%';
```

再按人查四件事,每件对应正文的一节:

1. **大小写**:三库各跑上面的审计 SQL(§1);
2. **符号**:脚本里 grep `[ ]` `` ` `` `$` `@` `#`,对着 §2 的矩阵逐一判定;
3. **schema**:列出所有裸建表,确认目标库的落点(`search_path`/默认 schema/own schema),§3;
4. **事务边界**:Oracle 脚本搜「DDL 行之间有没有补偿逻辑」,§5。

---

## 8. 核心差异总表

| 维度 | PostgreSQL | Oracle | SQL Server | 迁移注意 |
| --- | --- | --- | --- | --- |
| 裸标识符折叠 | 小写 | 大写 | 不折叠(比较看 collation) | 引号建名永久敏感(§1) |
| 标识符引号 | `"..."` | `"..."` | `[...]`(稳妥)/`"..."`(开关) | MySQL 反引号三库都不认(§2) |
| 标识符长度 | 63 字节,超长截断+NOTICE | 128(12.2 前 30) | 128 | 老库 30 字节命名在 PG 可能相撞(§1) |
| `$` `#` `@` | `$` 允许非首;`#` `@` 不许 | `$` `#` 允许;`@` 是 dblink | `@` 打头变量、`#` 打头临时表 | §2.4-2.5 |
| 函数体引号 | `$$...$$` | `q'[...]'` | `BEGIN...END` | PG↔Oracle 互译(§2.4/2.6) |
| schema = | 命名空间+search_path | 用户 | 命名空间+DEFAULT_SCHEMA | PG 无跨库查询(§3) |
| 改列类型 | `ALTER COLUMN ... TYPE ... USING` | `MODIFY` | `ALTER COLUMN`(先拆约束) | 工时黑洞(§4.2) |
| 改名 | RENAME COLUMN/TO | RENAME COLUMN/TO | `sp_rename`(不更新引用) | §4.2 |
| 函数索引 | 原生 | 原生(隐藏虚拟列) | 计算列变通 | §4.3 |
| 部分索引 | `WHERE` | ❌ | 过滤索引(限制多) | §4.3 |
| 物化视图 | 快照+手动刷 | FAST/ON COMMIT 成熟增量 | 索引视图实时维护 | 三种维护模型(§4.4) |
| 自增 | `GENERATED AS IDENTITY`+`OVERRIDING` | 同标准+`DEFAULT ON NULL` | `IDENTITY(1,1)`+`IDENTITY_INSERT` | 兜底插值三把钥匙(§4.1) |
| TRUNCATE | 事务性、多表、RESTART IDENTITY | 隐式提交+回收站 | 可回滚、可清分区 | §4.6 |
| DROP IF EXISTS | ✅ 全覆盖 | 19c ❌(23ai 起 DROP 有) | 2016+ ✅ | Oracle 惯用匿名块(§4.7) |
| DDL 回滚 | ✅ | ❌ 隐式提交 | ✅ | 发布脚本设计(§5) |

---

## 9. 结尾:带走的产物与下一篇

带走四样:符号矩阵(§2,回答「双引号/中括号/反引号/大括号/`$`/`#`/`@` 各是什么身份」)、类型映射表(§4.1,重点盯 Oracle `DATE` 带时间、`VARCHAR2` 按字节、没有布尔列)、逐语句差异表(§4/§8,`MODIFY` vs `ALTER COLUMN` 与 `sp_rename` 是工时黑洞)、以及三条审计 SQL(§7)。

回头看,三库 90% 的 DDL 是同一门 SQL 标准的话,剩下 10% 的分歧全都锚在四个问题上:**一个名字怎么折叠、一个符号是什么身份、schema 是什么、DDL 算不算事务**。把这四个问题想清楚,剩下的语法差异只是查表功夫。

读完这份全景,顺着读两篇就能落到实战:[PG "Don't Do This" 完整中文版](./pg-dont-do-this/index.html)把本文类型表里 PG 侧的几个「首选/别用」展开成了完整清单;要继续往下钻两库的具体对垒,看 [PostgreSQL vs SQL Server 分区表实战](../../L07-access-nbtree/postgresql-vs-sqlserver-partitioning/index.html)——那篇把 `PARTITION BY` 的差异按步骤走了一遍。选型层面的横向比较(什么场景该选谁)在[数据库选型的十一个维度](./database-selection-dimensions/index.html)。
