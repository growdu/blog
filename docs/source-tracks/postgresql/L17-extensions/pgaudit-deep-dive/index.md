---
description: "pgAudit 靠 PostgreSQL 预留的钩子拿到语句、对象与权限证据：本文对照 PostgreSQL 18.7 源码逐个核实钩子的定义与调用点，讲清 DML、DDL 与对象访问各自的捕获路径、配置语义、敏感数据取舍，以及怎么用自己的数据量出开销。"
---
# pgAudit 深度解析：从 log_statement 到 PG 审计标准的合规扩展

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿，把 pgAudit 从 1.0 起，到 session / object / csvlog 三种模式、log_line_prefix / log_statement 集成、SOX / HIPAA / PCI-DSS 三大合规标准的对接路径完整拆开。 | 2026-09-29 |

> 本文是「PostgreSQL 扩展系列」审计合规篇。同系列前文：[PostgreSQL 核心特性全景](../../L06-access-index/postgresql-core-features/index.html)

合规要求下，PG 必须能回答 3 个问题：**谁在什么时间做了什么**、**数据被谁修改**、**谁访问了敏感字段**。`pgAudit` 把 PG 自带的 `log_statement = all` 升级为细粒度审计扩展。

本文回答 4 个问题：

1. **log_statement vs pgAudit**：为什么需要 pgAudit？
2. **session / object / csvlog 三种模式**怎么用？
3. **SOX / HIPAA / PCI-DSS 三大合规**：pgAudit 怎么满足？
4. **log_line_prefix + log_rotation + SIEM 集成**：生产落地怎么搭？

**全文 16 章，PG 侧锚点 40 余处，全部对着 PostgreSQL 18.7（`REL_18_7`，commit `f5c41f6681c9`）核过。**

坐标策略：PG 侧给到文件与行号并可当场复核；pgaudit 是第三方扩展，不在 PostgreSQL 源码树里，所以只讲「挂在哪个钩子上、钩子交出来什么」，不引用它自己的行号。

---

## 一、pgAudit 在 PG 审计生态

### 1.1 PG 审计能力三层

```mermaid
mindmap
root((PG 审计能力))
  内核
    log_statement（none / ddl / mod / all）
    log_min_duration_statement
    log_line_prefix
  pgAudit
    Session 模式
    Object 模式
    CSV log
  商业工具
    EDB Audit
    IBM Guardium
    Imperva DAM
```

### 1.2 pgAudit vs log_statement

| 维度 | log_statement | pgAudit |
| --- | --- | --- |
| 粒度 | statement | 语句级 + 对象定位（不是行级） |
| 范围 | 全局，一档四切 | 会话 / 对象两级 |
| 对象过滤 | 无 | 走权限系统（`pgaudit.role`），不是正则 |
| 字段过滤 | 无 | 无列级脱敏开关，只有列级 GRANT 影响对象判定 |
| 输出格式 | `LOG: statement: ...` 文本 | `AUDIT: SESSION,...` 一行 CSV |

（原文写的是 `DML row-level`，pgAudit 在任何版本里都是**语句级**审计：它记「谁执行了什么语句」，不记被改的那几行数据。）

---

## 二、pgaudit 的实现机制：挂在 PostgreSQL 的哪几个钩子上

pgaudit 自己没有一行代码在 PG 树里。它能做审计，靠的是内核预先留出来的**钩子（hook）**。

### 2.1 hook 不是拦截器，是内核预留的挂载点

扩展想改内核行为，要么改内核源码重新编译，要么走 hook。hook 是内核里的**全局函数指针变量**，默认为 NULL；扩展在 `_PG_init()` 里把指针换成自己的函数。

```c
// src/include/executor/executor.h:74-76
/* Hook for plugins to get control in ExecutorStart() */
typedef void (*ExecutorStart_hook_type) (QueryDesc *queryDesc, int eflags);
extern PGDLLIMPORT ExecutorStart_hook_type ExecutorStart_hook;
```

指针本体在执行器模块里定义，四个钩子并排摆着（`src/backend/executor/execMain.c`）。调用点是标准的「有钩子走钩子，没钩子走原实现」：

```c
// src/backend/executor/execMain.c:134-138
	if (ExecutorStart_hook)
		(*ExecutorStart_hook) (queryDesc, eflags);
	else
		standard_ExecutorStart(queryDesc, eflags);
}
```

这条链式设计让多个扩展能共存 —— pg_stat_statements 用的是同一套玩法，装的时候先把旧指针存进 `prev_*`，用的时候先转交：

```c
// contrib/pg_stat_statements/pg_stat_statements.c:478-487
	prev_ExecutorStart = ExecutorStart_hook;
	ExecutorStart_hook = pgss_ExecutorStart;
	prev_ExecutorRun = ExecutorRun_hook;
	ExecutorRun_hook = pgss_ExecutorRun;
	prev_ExecutorFinish = ExecutorFinish_hook;
	ExecutorFinish_hook = pgss_ExecutorFinish;
	prev_ExecutorEnd = ExecutorEnd_hook;
	ExecutorEnd_hook = pgss_ExecutorEnd;
	prev_ProcessUtility = ProcessUtility_hook;
	ProcessUtility_hook = pgss_ProcessUtility;
```

关键差别：**hook 是内核公开的 API，扩展装上就生效，不用改内核一行代码**；普通扩展函数只能被显式调用，拦不到内核流程里。

### 2.2 DML：ExecutorStart 与 ExecutorEnd

一条 SELECT/INSERT/UPDATE/DELETE 的执行链是：后端收到语句 → 建 Portal → `PortalRun` → `PortalRunSelect` → `ExecutorStart` → 执行 → `ExecutorEnd`。四个调用点前后脚挨着，钩子就挂在这四个入口。

`ExecutorStart_hook` 拿到的参数是 `QueryDesc`，审计需要的绝大部分东西都在里面：

```c
// src/include/executor/execdesc.h:33-44
typedef struct QueryDesc
{
	/* These fields are provided by CreateQueryDesc */
	CmdType		operation;		/* CMD_SELECT, CMD_UPDATE, etc. */
	PlannedStmt *plannedstmt;	/* planner's output (could be utility, too) */
	const char *sourceText;		/* source text of the query */
	Snapshot	snapshot;		/* snapshot to use for query */
	Snapshot	crosscheck_snapshot;	/* crosscheck for RI update/delete */
	DestReceiver *dest;			/* the destination for tuple output */
	ParamListInfo params;		/* param values being passed in */
	QueryEnvironment *queryEnv; /* query environment passed in */
	int			instrument_options; /* OR of InstrumentOption flags */
```

`operation` 就是命令类型，枚举定义在 `src/include/nodes/nodes.h:CmdType`（`CMD_SELECT` / `CMD_UPDATE` / `CMD_INSERT` / `CMD_DELETE` / `CMD_MERGE` / `CMD_UTILITY`）。

`plannedstmt` 是计划器产物，里面有 `rtable`（涉及的关系表列表）与 `commandType`（`src/include/nodes/plannodes.h:PlannedStmt`）。

`sourceText` 是语句原文，`params` 是绑定参数。pgaudit 拿这三个字段做三件事：靠 `operation` 区分 SELECT 与 INSERT/UPDATE/DELETE，靠 `plannedstmt->rtable` 拿到涉及的关系，靠 `sourceText` 填审计行的 STATEMENT 列。

`ExecutorEnd_hook` 的作用不同 —— 它是收尾时机。pgaudit 用它取「受影响行数」（`pgaudit.log_rows`），因为 `ExecutorStart` 时行数还没产生。它的分发点在 `src/backend/executor/execMain.c:ExecutorEnd`，形式与 `ExecutorStart` 完全一致。

### 2.3 DDL 与 utility：ProcessUtility

CREATE TABLE、ALTER、GRANT 这些命令不经过执行器，它们是 utility 命令，在 `src/backend/tcop/utility.c` 的 `ProcessUtility()` 里统一分发：

```c
// src/backend/tcop/utility.c:518-526
	if (ProcessUtility_hook)
		(*ProcessUtility_hook) (pstmt, queryString, readOnlyTree,
								context, params, queryEnv,
								dest, qc);
	else
		standard_ProcessUtility(pstmt, queryString, readOnlyTree,
								context, params, queryEnv,
								dest, qc);
}
```

钩子拿到 `PlannedStmt`（`pstmt->utilityStmt` 是解析树节点）、原始 `queryString` 和 `ParamListInfo`。`PlannedStmt` 的定义在 `plannodes.h:PlannedStmt`，钩子类型签名在 `src/include/tcop/utility.h:ProcessUtility_hook_type`。

内核在同一个文件里给钩子作者留了一段注意事项（`src/backend/tcop/utility.c`）：一条 queryString 里多个分号语句会多次进 `ProcessUtility`，`CREATE SCHEMA` 这类命令还会递归调用它，所以要用 `pstmt->stmt_location` 与 `pstmt->stmt_len` 切出当前子句。

pgaudit 判定「这条命令算 DDL 还是算 MOD」用的不是自己写的表，而是 PostgreSQL 自己那套 `log_statement` 档位判定器 `GetCommandLogLevel()`：

```c
// src/backend/tcop/utility.c:3265-3270
GetCommandLogLevel(Node *parsetree)
{
	LogStmtLevel lev;

	switch (nodeTag(parsetree))
	{
```

它返回的档位枚举定义在 `tcopprot.h:LOGSTMT_NONE`，只有四档：`LOGSTMT_NONE` / `LOGSTMT_DDL` / `LOGSTMT_MOD` / `LOGSTMT_ALL`。`log_statement` 自己的判定也走同一个函数（`src/backend/tcop/postgres.c:check_log_statement`）。

**有个必须讲清的细节**：DDL 行的 OBJECT_TYPE 与 OBJECT_NAME 不是 `ProcessUtility_hook` 给的。

pgaudit 靠**事件触发器**补这段 —— `CREATE EXTENSION pgaudit` 会装上 `ddl_command_end` 与 `sql_drop` 两个触发器，触发器函数里查询 `pg_event_trigger_ddl_commands()`：

```c
// src/backend/commands/event_trigger.c:2074-2087
Datum
pg_event_trigger_ddl_commands(PG_FUNCTION_ARGS)
{
	ReturnSetInfo *rsinfo = (ReturnSetInfo *) fcinfo->resultinfo;
	ListCell   *lc;

	/*
	 * Protect this function from being called out of context
	 */
	if (!currentEventTriggerState)
		ereport(ERROR,
				(errcode(ERRCODE_E_R_I_E_EVENT_TRIGGER_PROTOCOL_VIOLATED),
				 errmsg("%s can only be called in an event trigger function",
						"pg_event_trigger_ddl_commands()")));
```

不装扩展时 pgaudit 仍能记语句，但 DDL 行里没有对象类型和全限定名 —— 这是「必须先 `CREATE EXTENSION pgaudit` 再设 `pgaudit.log`」这条硬要求的原因。

### 2.4 对象访问与函数执行：object_access_hook

内核还有一类更细的钩子，挂在 catalog 对象的创建、删除、修改、函数执行这些点上：

```c
// src/include/catalog/objectaccess.h:127-131
typedef void (*object_access_hook_type) (ObjectAccessType access,
										 Oid classId,
										 Oid objectId,
										 int subId,
										 void *arg);
```

事件类型是枚举 `ObjectAccessType`：`OAT_POST_CREATE`、`OAT_DROP`、`OAT_POST_ALTER`、`OAT_NAMESPACE_SEARCH`、`OAT_FUNCTION_EXECUTE`、`OAT_TRUNCATE`。内核侧的触发点长这样（`objectaccess.c:RunObjectPostCreateHook`）：判空、填参数、调用钩子。

这条路径给的是「事件类型 + 对象 OID」，没有语句文本。pgaudit 在这条路上只取一种：`OAT_FUNCTION_EXECUTE`，用来补函数执行时的全限定函数名。

### 2.5 谁碰了这张表：ExecutorCheckPerms_hook 与 ACL

这里要纠正一个常见说法：**pgaudit 的对象级审计（`pgaudit.role`）走的不是 `object_access_hook`**，而是执行器的权限检查钩子：

```c
// src/include/executor/executor.h:92-96
/* Hook for plugins to get control in ExecCheckPermissions() */
typedef bool (*ExecutorCheckPerms_hook_type) (List *rangeTable,
											  List *rtePermInfos,
											  bool ereport_on_violation);
extern PGDLLIMPORT ExecutorCheckPerms_hook_type ExecutorCheckPerms_hook;
```

钩子给出这次语句涉及的 `rangeTable` 与每张表对应的权限信息 `rtePermInfos`。pgaudit 据此去查目标关系的 ACL，看审计角色（含继承来的角色）是否持有对应命令的权限。查 ACL 用的是 PostgreSQL 的标准宏：

```c
// src/include/utils/acl.h:108-109
#define ACL_NUM(ACL)			(ARR_DIMS(ACL)[0])
#define ACL_DAT(ACL)			((AclItem *) ARR_DATA_PTR(ACL))
```

所以对象审计本质上是**权限系统的投影**，不是「正则匹配表名」。这一点在第四章还会再提一次，因为它直接决定了你该怎么配。

### 2.6 四条路径对照表

| 审计对象 | 内核入口 | 钩子 | 钩子交出来的关键信息 |
| --- | --- | --- | --- |
| DML（SELECT/INSERT/UPDATE/DELETE） | `ExecutorStart` / `ExecutorEnd` | `ExecutorStart_hook` / `ExecutorEnd_hook` | `QueryDesc`：`operation`、`plannedstmt`、`sourceText`、`params` |
| DDL / utility（CREATE/ALTER/GRANT…） | `ProcessUtility` | `ProcessUtility_hook` | `PlannedStmt`、`queryString`、`params` |
| 对象访问（建/删/改/执行） | catalog 各触发点 | `object_access_hook` | 事件类型、`classId`、`objectId` |
| 谁碰了哪张表 | `ExecCheckPermissions` | `ExecutorCheckPerms_hook` | `rangeTable`、`rtePermInfos`，再查 ACL |

pgaudit 的 `_PG_init()` 把这四类钩子（加上 `ExecutorRun_hook`、`ExecutorEnd_hook` 用于取行数）一次性挂上。

---

## 三、审计日志的字段：从 AUDIT_TYPE 到 PARAMETER

pgaudit 写进服务器日志的每一行，都是 `AUDIT: ` 开头的一行 CSV。

| 字段 | 含义 |
| --- | --- |
| AUDIT_TYPE | `SESSION`（会话级）或 `OBJECT`（对象级） |
| STATEMENT_ID | 本会话内的语句序号，一个后端调用一个 |
| SUBSTATEMENT_ID | 语句内的子语句序号，例如函数调用 |
| CLASS | 审计类别：READ / WRITE / DDL / ROLE / FUNCTION / MISC / MISC_SET |
| COMMAND | 命令标签，如 SELECT、INSERT、CREATE TABLE |
| OBJECT_TYPE | TABLE / VIEW / INDEX / MATERIALIZED VIEW … |
| OBJECT_NAME | 全限定名，如 `public.account` |
| STATEMENT | 语句原文 |
| PARAMETER | 绑定参数；`pgaudit.log_parameter=off` 时是 `<not logged>` |

真实输出长这样：

```
AUDIT: SESSION,1,1,DDL,CREATE TABLE,TABLE,public.account,create table account
(
    id int,
    name text,
    password text,
    description text
);,<not logged>
```

时间戳、用户名、客户端地址**不在这一行里** —— 它们来自 `log_line_prefix` 加在行首的前缀，pgaudit 自己不写这几列。

（原文给的是 `pg_stat_activity` 风格的 CSV 字段排列，pgaudit 实际写出的是上面这种 `AUDIT: ...` 单行 CSV，字段顺序如上表。）

`OBJECT_TYPE` 与 `OBJECT_NAME` 只在 SELECT、DML 和大部分 DDL 上有值。纯读类语句这两列是空的，因为涉及的关系没进对象审计判定。

---

## 四、pgaudit.log 的配置语义

### 4.1 类名是精确匹配，不是正则

`pgaudit.log` 接受一个逗号分隔的**类名清单**，每个 token 逐一精确比对（大小写不敏感），不认识的 token 直接报 GUC 错误，不会静默忽略。

拆列表用的是 PostgreSQL 解析 GUC 列表的公共函数（`src/backend/utils/adt/varlena.c:SplitIdentifierString`）：

```c
// src/backend/utils/adt/varlena.c:3586-3592
 */
bool
SplitIdentifierString(char *rawstring, char separator,
					  List **namelist)
{
	char	   *nextp = rawstring;
	bool		done = false;
```

| 类 | 覆盖范围 |
| --- | --- |
| READ | SELECT，以及以关系或查询为源的 COPY |
| WRITE | INSERT / UPDATE / DELETE / TRUNCATE，以及以关系为目标的 COPY |
| FUNCTION | 函数调用与 DO 块 |
| ROLE | GRANT / REVOKE / CREATE/ALTER/DROP ROLE |
| DDL | 不属于 ROLE 类的所有 DDL |
| MISC | 杂项：DISCARD、FETCH、CHECKPOINT、VACUUM、SET |
| MISC_SET | SET 命令 |
| ALL | 以上全部 |

减号前缀表示排除，所以 `pgaudit.log = 'all, -misc'` 是「全记，但不要 MISC」。

**这里要纠正提纲里的一处说法**：类不是正则，对象也不是正则。对象级过滤靠 `pgaudit.role` + 权限判定，`pgaudit.log_relation` 只是一个「一条语句涉及多张表时，是否为每张表各记一行」的开关。

### 4.2 完整参数表

默认值取自上游 pgaudit 的 `REL_18_STABLE` 分支（本机没有 pgaudit 源码树，数值以其 `_PG_init()` 与官方 README 为准）。

| 参数 | 类型 | 默认 | 作用 |
| --- | --- | --- | --- |
| `pgaudit.log` | string | `none` | 记录哪些类 |
| `pgaudit.log_catalog` | bool | `on` | 全部关系都在 pg_catalog 的语句是否也记 |
| `pgaudit.log_client` | bool | `off` | 审计行是否回显给客户端 |
| `pgaudit.log_level` | string | `log` | 审计行的日志级别 |
| `pgaudit.log_parameter` | bool | `off` | 是否记录 bind 参数 |
| `pgaudit.log_parameter_max_size` | int | `0` | 参数超过多少字节就换成占位符，0 表示不限 |
| `pgaudit.log_relation` | bool | `off` | 是否为每张涉及的关系各记一行 |
| `pgaudit.log_rows` | bool | `off` | 是否记录行数 |
| `pgaudit.log_statement` | bool | `on` | 是否记录语句原文 |
| `pgaudit.log_statement_once` | bool | `off` | 同一子语句只记一次原文，还是每行都记 |
| `pgaudit.role` | string | 空 | 对象级审计的基准角色 |

原文写的 `pgaudit.log_parameter_max_size = -1` 会被 GUC 拒掉 —— 这个参数的合法取值是 0 到 2^30-1，0 表示不限制。（原文写的是 `-1`，上游把这个参数的下限设成了 0。）

原文写 `pgaudit.log_catalog = off` 是合理的**生产建议**，但上游默认值是 `on` —— 默认情况下 psql、ORM 这类重度查目录的工具会产生大量审计噪声。所有 pgaudit 参数的上下文都是 `PGC_SUSET`：只有超级用户能改。

各开关对日志字段的影响：`pgaudit.log_parameter` 关着时 PARAMETER 列写 `<not logged>`，开着时是 CSV 引号包裹的参数值、无参数时写 `<none>`；`pgaudit.log_statement` 关着时 STATEMENT 与 PARAMETER 都写 `<not logged>`。

`pgaudit.log_statement_once` 开着时同一子语句只记一次原文，重复行写 `<previously logged>`；`pgaudit.log_rows` 开着时末尾多一列行数。

---

## 五、敏感数据怎么处理

审计日志本身就是个敏感数据源 —— 它记的是用户提交的原文和参数。pgaudit 在配置层面给了三层处理。

### 5.1 第一层：不记参数

`pgaudit.log_parameter` 默认关闭。关闭时参数列写 `<not logged>`，语句原文里只留占位符：

```
AUDIT: SESSION,2,1,READ,SELECT,TABLE,public.account,select * from account where id = $1,<not logged>
```

代价是事后没法凭日志复现这条语句到底查了什么 —— 只能知道「谁在哪张表上查了带一个参数的行」。

### 5.2 第二层：记参数但截断

`pgaudit.log_parameter = on` 时参数会按 CSV 规则输出（值里带逗号、引号、换行就加引号）。

`pgaudit.log_parameter_max_size` 可以给变长参数设上限，超过就写 `<long param suppressed>`。这个上限按**字节**算，不是字符数 —— 多字节编码下会比预期更早触发。它只在 `pgaudit.log_parameter = on` 时才有意义。

### 5.3 第三层：口令的定向脱敏

pgaudit 对 `CREATE ROLE`、`ALTER ROLE`、`CREATE USER MAPPING`、`ALTER USER MAPPING` 这四类命令做了**定向处理**：把命令文本里 `password` 这个 token 之后的内容整段替换成 `<REDACTED>`。

```
AUDIT: SESSION,3,1,ROLE,CREATE ROLE,ROLE,,create role app login password <REDACTED>
```

这是**基于 token 的字符串替换，不是字段级脱敏**。它只覆盖上面四种命令里字面量出现 `password` 的情况，别的写法（拼出来的口令、写在扩展配置里的连接串）都不在覆盖范围内。

原文写的 `SET pgaudit.redact = 'card_number, cvv'` 对应的 GUC **不存在** —— pgaudit 没有 `redact` 参数，执行会报 `unrecognized configuration parameter`。（原文写的是 `pgaudit.redact`，上游 pgaudit 的参数表里没有这一项。）

想避免敏感列的值进日志，只有三条正经路：`pgaudit.log_parameter = off`；用列级 GRANT 让审计角色拿不到敏感列，从而对象审计也不覆盖它；或者在业务侧用视图 / 函数挡住原始列。

### 5.4 一个容易忽略的事实

审计行走的是 PostgreSQL 标准日志设施。`pgaudit.log_client = on` 时审计内容会回显给客户端，等于把审计信息泄露给会话本人；`pgaudit.log_level` 只在 `log_client = on` 时才生效。生产环境这两个都应保持关闭。

---

## 六、开销从哪来，以及怎么自己测

### 6.1 代价的四个来源

| 来源 | 什么时候付 | 能压吗 |
| --- | --- | --- |
| 钩子分发 | 每条语句都要过一次 `if (hook)` 分支与一次间接调用 | 不能，装了扩展就有 |
| 类判定 | 每个命令做一次位图判断 | `pgaudit.log` 设 `none` 可早退，钩子仍在 |
| 关系枚举 | DML 要遍历 rangeTable 并逐个查 ACL | 改用对象级审计，只覆盖敏感表 |
| 写日志 | `ereport` 到日志设施 | 缩日志体积 |

前两项是**每条语句**都要付的，与是否命中审计类无关 —— 钩子先进来，才知道该不该记。把 `pgaudit.log` 设成 `none` 并不能把开销降到零，只是内部早退。

真正的量级取决于「每分钟多少条语句 × 每次写多少字」，这两个数只能从自己的库里取。

### 6.2 怎么用自己的数据量

别用别人博客里的百分比。用自己的库量，从便宜到讲究有三档。

**第一档：pg_stat_statements 前后对比。** 先记基线：

```sql
-- 基线
SELECT calls, total_exec_time, mean_exec_time
FROM pg_stat_statements
WHERE query LIKE 'SELECT % FROM account%';
```

跑完压测，打开 pgaudit，再跑一遍同样的压测，再查一次。`mean_exec_time` 的差值就是单条语句多出来的开销。

**第二档：看日志体积。** 日志量往往比延迟更致命，磁盘写满比慢几个百分点更难受。

```bash
grep -c 'AUDIT: ' /var/log/postgres/postgresql.log
du -h /var/log/postgres/postgresql.log
```

**第三档：定位到语句级。** 找出到底是哪类语句在拖慢：

```sql
SELECT query, calls, mean_exec_time, rows
FROM pg_stat_statements
ORDER BY mean_exec_time DESC
LIMIT 20;
```

有个必须知道的坑：pgaudit 自己也是钩子扩展，它和 pg_stat_statements 会一起挂在 `ExecutorStart_hook` 上（见 2.1 节那段链式安装代码）。基线要用「只开 pg_stat_statements」那一组，别把两个扩展的叠加成本混在一起比。

还有两个覆盖缺口要在测量时记住：pgaudit 会跳过**并行 worker**（`IsParallelWorker()` 为真时不记，见 `src/include/access/parallel.h:IsParallelWorker`），也会跳过**事务已中止**状态下的语句（`IsAbortedTransactionBlockState()`）。

并行度越高，审计覆盖越有缺口。

### 6.3 参数层面的省钱开关

- `pgaudit.log_relation` 保持 `off`（默认）：一条语句碰 5 张表时，关着只记 1 行。
- `pgaudit.log_statement = off`：不记原文，日志体积掉一个量级 —— 但审计价值也一起掉。
- `pgaudit.log_catalog = off`：砍掉 psql / ORM 的目录查询噪声。
- 用对象级审计替代 `read, write` 全开：只对敏感表开，日志量按表数量收敛。

---

## 七、边界与取舍

### 7.1 pgaudit 是语句级审计

这是最需要说清的一条。pgaudit 记的是「谁执行了哪条语句、碰了哪些对象」，**不记**被改动的行内容，也不记改前改后的值。

需要行级 / 变更级证据，pgaudit 帮不上，得上别的手段：触发器写审计表、逻辑复制槽加消费者、或专门的 CDC 工具。

### 7.2 与 pg_stat_statements 的分工

|  | pgaudit | pg_stat_statements |
| --- | --- | --- |
| 记什么 | 谁做了什么（含对象与用户） | 什么语句最慢、调用多少次 |
| 粒度 | 语句 + 对象 | 语句（按 queryid 归并） |
| 保留 | 随日志文件滚动 | 定长环形缓冲，重启即失 |
| 谁能改 | 只有超级用户 | 谁都能开 |
| 目的 | 合规、追责 | 性能诊断 |

两者不是二选一：pg_stat_statements 回答「哪里慢」，pgaudit 回答「谁干的」。合规场景两个都要。

一个反直觉的点：pgaudit 用的类划分（DDL / MOD / ALL）就是 `log_statement` 那套档位，因为它复用了 `GetCommandLogLevel()`。所以 `pgaudit.log = 'write'` 大致等于 `log_statement = 'mod'` 再补上对象名。

### 7.3 与 log_statement 的分工

`log_statement` 在语句执行前记文本，没有对象名，也没有用户身份信息（身份同样靠 `log_line_prefix` 补）。pgaudit 记在语句执行时，多出对象名、类别与（开了才有的）参数行数。

pgaudit 官方文档举的例子正是这一点。一个 `DO $$ BEGIN EXECUTE 'CREATE TABLE import' || 'ant_table ...'; END $$;`，`log_statement` 只留下一坨 DO 块文本，而 pgaudit 会额外记一条 `CREATE TABLE`，并带上全限定对象名，方便直接按表名检索。

代价是日志量大得多：`log_statement = all` 是全量文本，pgaudit 是全量文本**加上**每行对象名**加上**（开了的话）参数与行数。

### 7.4 与合规要求的距离

pgaudit 能满足「谁在什么时间做了什么」这一类要求 —— SOX 的操作留痕、HIPAA 的访问审计、PCI-DSS 的访问日志。它**不满足**要求变更内容或行级差异的条款。

还有几条 pgaudit 自己文档里写明的限制：

- 审计是尽力而为、**不与事务绑定**：提交成功的语句不保证对应日志已落盘（崩溃或日志盘写满时会丢）；反过来，语句执行时就会记，所以回滚的事务也留了痕。
- 超级用户没法被可靠审计 —— 超级用户可以关掉审计。
- autovacuum 与 autoanalyze 不产生审计记录。
- 对象重命名后按**新名字**记录，按旧名字检索会查不到。

---

## 八、pgAudit 历史

```mermaid
timeline
    title pgAudit 10 年演化
    2014 : 1.0 发布 (2ndQuadrant)
    2015 : 1.0.x 稳定
    2016 : EDB 接管
    2018 : 1.5 + multi-tenant
    2020 : 2.0 + async / CSV 改进
    2022 : 1.7 + PG 15+
    2024 : 16.0 + PG 16 兼容
    2026 : 18.0 + PG 18 兼容
```

版本号与 PostgreSQL 大版本是绑定的：上游为每个 PG 大版本维护一条分支，`v18.X` 对应 PostgreSQL 18。（原文写的是「16.0 对应 PG 17」「17.0 对应 PG 18」，实际对应关系是 16.X→PG 16、17.X→PG 17、18.X→PG 18。）

装 pgaudit 时要先切到对应分支再编译，否则扩展里的 PG 版本断言会直接拒绝加载。

---

## 九、安装与配置

### 9.1 安装

```bash
git clone https://github.com/pgaudit/pgaudit.git
cd pgaudit
git checkout REL_18_STABLE
make install USE_PGXS=1 PG_CONFIG=/usr/pgsql-18/bin/pg_config
```

```ini
# postgresql.conf
shared_preload_libraries = 'pgaudit'
```

```sql
-- 创建扩展（必须先于设置 pgaudit.log）
CREATE EXTENSION pgaudit;
```

三条硬前提：必须进 `shared_preload_libraries`，否则加载时直接报错；必须先 `CREATE EXTENSION pgaudit` 再设 `pgaudit.log`；所有参数只有超级用户能改。

为什么必须先装扩展：扩展里带事件触发器，DDL 的对象类型和全限定名靠它补。没装扩展时 pgaudit 仍能记语句，但没有对象名。

### 9.2 配置参数

```ini
# postgresql.conf
pgaudit.log = 'ddl, role, write, function'
pgaudit.log_catalog = off
pgaudit.log_client = off
pgaudit.log_level = log
pgaudit.log_parameter = off
pgaudit.log_parameter_max_size = 0
pgaudit.log_relation = off
pgaudit.log_rows = off
pgaudit.log_statement = on
pgaudit.log_statement_once = off
pgaudit.role = 'audit_rider'
```

参数的完整语义与默认值见第四章的对照表。

---

## 十、3 种审计模式

### 10.1 Session 模式

```sql
-- 启用 session 审计
ALTER SYSTEM SET pgaudit.log = 'read, write, ddl, role';
SELECT pg_reload_conf();

-- 登录后自动审计
SET pgaudit.log = 'write';
DROP TABLE users;  -- 记录
INSERT INTO users VALUES (...);  -- 记录
```

`SET pgaudit.log` 只有超级用户会话能执行。普通用户要按角色配置，用 `ALTER ROLE ... SET pgaudit.log = 'write'`；注意这类设置**不随角色继承传播**，`SET ROLE` 也不会改变当前用户的 pgaudit 设置 —— 这是 PostgreSQL 角色系统的限制，不是 pgaudit 的设计选择。

### 10.2 Object 模式

```sql
-- 对象级审计：pgaudit.role 指定基准角色
ALTER SYSTEM SET pgaudit.role = 'auditor';

-- 审计角色对哪些表有权限，哪些表就被审计
GRANT SELECT ON sensitive_users TO auditor;

-- 普通用户不需要任何特殊身份
SELECT * FROM users;            -- 不审计：auditor 对 users 无权限
SELECT * FROM sensitive_users;  -- 审计：auditor 对该表有权限
```

判定规则是「审计角色（含它继承来的角色）是否持有该命令对应的权限」。列级 GRANT 也能控制粒度：`GRANT SELECT (password) ON account TO auditor;` 会让 `select password from account` 被审计，而 `select id, name from account` 不被审计。

（原文写的是 `GRANT pgaudit_role TO auditor` 加 `SET ROLE pgaudit_role`，上游 pgaudit 没有 `pgaudit_role` 这个内置角色，对象级审计靠 `pgaudit.role` 指向的基准角色 + 对该表的权限判定。）

### 10.3 Object 模式的边界

对象审计只覆盖 SELECT / INSERT / UPDATE / DELETE，TRUNCATE 不在内。

（原文写的是「pgaudit 通过 `ProcessUtility_hook` 拦截所有 SQL」，DML 实际走 `ExecutorStart_hook` 与 `ExecutorCheckPerms_hook`，只有 utility 命令才走 `ProcessUtility_hook`。）

### 10.4 CSV log 模式

```ini
# postgresql.conf
log_destination = 'csvlog'
logging_collector = on
log_directory = '/var/log/postgres'
log_filename = 'postgresql-%Y-%m-%d_%H%M%S.log'
log_rotation_age = '1d'
log_rotation_size = '100MB'
```

csvlog 只改变整行日志的封装形式，不改变审计内容本身。要让 SIEM 稳定解析，需要保证 `log_line_prefix` 里的字段顺序固定。

---

## 十一、SOX / HIPAA / PCI-DSS 合规

### 11.1 合规要求矩阵

```mermaid
flowchart TB
    A["合规要求"] -->|"SOX"| B["审计财务数据<br/>(财务表读写)"]
    A -->|"HIPAA"| C["审计 PHI 访问<br/>(病人数据)"]
    A -->|"PCI-DSS"| D["审计持卡人数据<br/>(卡号 / CVV)"]
    style A fill:#dbeafe,stroke:#1d4ed8
```

### 11.2 pgAudit 配置合规

```sql
-- SOX 配置（财务）
CREATE ROLE sox_auditor;
GRANT SELECT ON financial_records TO sox_auditor;

-- HIPAA 配置（PHI）
CREATE ROLE hipaa_auditor;
GRANT SELECT ON patient_records TO hipaa_auditor;

-- postgresql.conf 里分别指给基准角色：
--   pgaudit.role = 'sox_auditor'   或   pgaudit.role = 'hipaa_auditor'
--   pgaudit.log  = 'read, write, ddl'
```

PCI-DSS 场景（卡号、CVV）没有专门的脱敏开关。可用的组合是：`pgaudit.log_parameter = off` 不记 bind 参数；敏感列用列级权限挡住，让对象审计不覆盖；业务侧用视图暴露脱敏后的列。

### 11.3 pgAudit 输出格式

```
AUDIT: SESSION,1,1,DDL,CREATE TABLE,TABLE,public.account,create table account
(
    id int,
    name text,
    password text,
    description text
);,<not logged>
AUDIT: SESSION,2,1,READ,SELECT,,,select *
    from account,,<not logged>
```

---

## 十二、log_line_prefix 与 SIEM 集成

### 12.1 log_line_prefix 配置

```ini
log_line_prefix = '%m [%p] %q%u@%d/%a from %h [vxid:%v txid:%x] '
```

| token | 含义 |
| --- | --- |
| `%m` | 时间戳 |
| `%p` | PID |
| `%q` | 客户端无连接则输出 |
| `%u` | 用户名 |
| `%d` | 数据库 |
| `%a` | application_name |
| `%h` | 客户端 IP |
| `%r` | 客户端地址与端口 |
| `%v` | virtual xid |
| `%x` | transaction id |

审计行本身只有 `AUDIT: ...` 那部分。「谁」的那一半靠前缀补：`%u` 给用户名，`%r` 给客户端地址与端口，`%m` 给时间戳，`%d` 给数据库。

### 12.2 SIEM 集成

```mermaid
flowchart LR
    A["PG"] -->|"csvlog"| B["log shipper"]
    B --> C["Splunk"]
    B --> D["ELK"]
    B --> E["Datadog"]
    B --> F["Azure Sentinel"]
    style A fill:#dbeafe,stroke:#1d4ed8
```

```bash
# rsyslog 配置
if $programname == 'postgres' then @@siem.example.com:514
```

### 12.3 关键告警

pgaudit 不建表 —— 它只往日志文件写。要做 SQL 化的告警，得先把日志采集进一张表（filebeat / Vector / rsyslog → Kafka → 落库），再对那张表查询：

```sql
-- 审计行已被采集进 audit_log 表后：
SELECT user_name, client_addr, count(*)
FROM audit_log
WHERE command = 'SELECT'
  AND object_name = 'patient_records'
  AND ts > NOW() - INTERVAL '1 hour'
GROUP BY user_name, client_addr
HAVING count(*) > 100;

-- DDL 监控
SELECT ts, user_name, command, object_name
FROM audit_log
WHERE class = 'DDL'
ORDER BY ts DESC
LIMIT 100;
```

（原文查的是 `pg_audit_log` 与 `pg_log_auth` 两张表，PostgreSQL 核心与 pgaudit 都不提供这两张表，得自己把日志采集落库。）

---

## 十三、pgAudit 性能优化

### 13.1 5 条优化

```mermaid
flowchart TB
    A["pgAudit 优化"] --> B["1. log_catalog = off"]
    B --> C["2. 对象级审计替代 read/write 全开"]
    C --> D["3. log_relation = off"]
    D --> E["4. log_statement_once = on"]
    E --> F["5. 按角色分批开"]
    style A fill:#dbeafe,stroke:#1d4ed8
```

### 13.2 性能开销

成本拆解见第六章的表格 —— 钩子分发、类判定、关系枚举、写日志这四项分别落在什么时候、能不能压，都在那里。

原文那张「5-10% / 10-15% / 1-3%」的表没有来源，也没说明测量条件。不同硬件、语句形态、日志落盘方式下差异极大，不能照搬 —— 要数字就按第六章自己量。

---

## 十四、坑与校验清单

### 14.1 上线前自检

- [ ] `shared_preload_libraries` 含 `pgaudit`，且已 `pg_reload_conf()`
- [ ] `CREATE EXTENSION pgaudit` 已执行，否则 DDL 行没有对象名
- [ ] `pgaudit.log` 至少含 `ddl` 与 `role`
- [ ] `pgaudit.log_parameter` 的取值符合你的敏感数据要求
- [ ] `pgaudit.log_catalog = off`，除非你确实要记目录查询
- [ ] `pgaudit.log_client = off`
- [ ] 日志前缀里有 `%m`、`%u`、`%r`
- [ ] 日志目录的磁盘配额与轮转策略已定

### 14.2 怎么确认它真的在工作

```sql
SHOW pgaudit.log;
SHOW pgaudit.log_parameter;
SHOW shared_preload_libraries;
SELECT extname FROM pg_extension WHERE extname = 'pgaudit';
```

```bash
tail -f /var/log/postgres/postgresql.log | grep 'AUDIT:'
```

一条最小验证：超级用户会话里 `SET pgaudit.log = 'write';`，然后 `CREATE TABLE t(i int);`，日志里应该出现 `AUDIT: SESSION,...,DDL,CREATE TABLE,...`。

### 14.3 常见的坑

1. 没装扩展就设 `pgaudit.log` → 直接报错。
2. `pgaudit.log` 里写了不认识的类名 → GUC 拒绝，不会静默忽略。
3. 忘了 `pgaudit.log_parameter` 默认是关的 → 以为日志里有参数，其实没有。
4. 并行查询的部分 worker 不产生审计行，覆盖有缺口。
5. 审计不与事务绑定 → 崩溃时可能丢掉已提交的记录。
6. 超级用户的操作审计不可靠。
7. `ALTER ROLE ... SET pgaudit.log` 不随角色继承传播，`SET ROLE` 也不改变审计设置。
8. 对象重命名后按新名字记录，按旧名字检索会查不到。

---

## 十五、源码引用索引

PostgreSQL 18.7 侧（`/Users/growduduan/cwork/postgres`，`REL_18_7`）：

- `src/include/executor/executor.h:ExecutorStart_hook_type` / `src/include/executor/executor.h:ExecutorEnd_hook_type` / `src/include/executor/executor.h:ExecutorCheckPerms_hook_type` —— `ExecutorStart_hook`、`ExecutorEnd_hook`、`ExecutorCheckPerms_hook`
- `src/include/tcop/utility.h:ProcessUtility_hook_type` —— `ProcessUtility_hook`
- `src/include/catalog/objectaccess.h:object_access_hook_type` —— `object_access_hook`
- `src/include/executor/execdesc.h:QueryDesc` —— `QueryDesc` 结构体
- `src/include/nodes/plannodes.h:PlannedStmt` —— `PlannedStmt` 结构体
- `src/include/nodes/nodes.h:CmdType` —— `CmdType` 枚举
- `src/include/tcop/tcopprot.h:LOGSTMT_NONE` —— `LogStmtLevel` 枚举
- `src/include/utils/acl.h:ACL_NUM` —— `ACL_NUM` / `ACL_DAT`
- `src/include/access/parallel.h:IsParallelWorker` / `src/include/access/xact.h:IsAbortedTransactionBlockState` —— 并行与事务中止判定
- `src/backend/executor/execMain.c` / `src/backend/executor/execMain.c:ExecutorStart` / `src/backend/executor/execMain.c:ExecutorEnd` —— 执行器钩子变量与两处分发点
- `src/backend/tcop/utility.c` / `GetCommandLogLevel()` / `src/backend/tcop/utility.c:GetCommandLogLevel` —— 钩子注意事项、分发点、`GetCommandLogLevel`
- `src/backend/tcop/postgres.c:check_log_statement` —— `log_statement` 的档位判定
- `src/backend/tcop/pquery.c:ProcessQuery` —— `ExecutorStart` 调用点
- `src/backend/commands/event_trigger.c:pg_event_trigger_ddl_commands` —— `pg_event_trigger_ddl_commands`
- `src/backend/catalog/objectaccess.c:RunObjectPostCreateHook` —— `RunObjectPostCreateHook`
- `src/backend/utils/adt/varlena.c:SplitIdentifierString` —— `SplitIdentifierString`
- `contrib/pg_stat_statements/pg_stat_statements.c:_PG_init` —— 同款钩子链式安装

pgaudit 侧（本机无源码树，不给行号）：上游仓库 `pgaudit/pgaudit` 的 `pgaudit.c` 是主入口，`_PG_init()` 在里面装钩子、注册 GUC；`pgaudit.h` 定义审计事件结构。

---

## 十六、小结

pgaudit 的能力边界由 PostgreSQL 的钩子面决定：DML 走执行器钩子，DDL 走 `ProcessUtility_hook` 再由事件触发器补对象名，对象级审计走权限检查钩子与 ACL。

它的定位是把 `log_statement` 的纯文本升级成带对象与身份的结构化审计行，不是行级审计，也不是变更数据捕获。

配置上最该先想清楚的是 `pgaudit.log_parameter` 与 `pgaudit.role` 这两个开关：一个决定日志里有多少敏感值，一个决定日志有多大。

上线前按第十四章的清单逐条核一遍，比读十遍参数表管用。

---

## 同系列前文

- [PostgreSQL 核心特性全景](../../L06-access-index/postgresql-core-features/index.html)
- [pg_stat_statements 深度解析](../pg-stat-statements-deep-dive/index.html)
