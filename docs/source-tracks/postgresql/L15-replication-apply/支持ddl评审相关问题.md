---
description: "逻辑复制环境下的 DDL 评审：发布端 DDL 会自动打到订阅端，所以 DDL 必须先评审。这篇讲清评审要卡住哪几点（锁表时间、大表重写代价、跨版本兼容、订阅端对象已存在）、评审流程怎么接进发布流程、以及评审通过但订阅端仍失败时怎么兜底。"
---
# 支持ddl评审相关问题

逻辑复制环境下，源库的 DDL 会自动打到订阅端 —— 也就是说，一条没经人脑子的 `ALTER` 就能把订阅端改坏。DDL 评审就是为这条链路设的门禁。

本文针对 PostgreSQL 18.x（源码树 `REL_18_7`）。**边界要先说清楚**：PG 18 上游既没有 DDL 复制，也没有 DDL 评审，本文讲的是**要自己实现这套机制时，PG 提供了哪些钩子、必须卡住哪些点**。

## 需求

1. 一个DDL需要多个事务，比如在线建分区；
2. 性能问题；（发布性能较低，流式发布）
3. 用户接口跟产品确认；（用户接口清单，ddl同步范围），table和others的清单列出；
4. publication决定发布什么，subscription决定apply什么；
5. 确认pg_replicate_ddl_command是否需要？是否有必要的使用场景？
6. 并发DDL，影响的边界；（靠锁？参考pg truncate）
7. 冲突处理（暂不处理，人工介入）
8. 工具对异构数据库是怎么处理--》冲突自动处理策略
9. 重点说明：核心机制是依赖对象名，不是靠oid？带来的问题说清楚。
10. 性能：DDL和DML有一个依赖关系，DDL流式如何处理
11. 潜在需求：apply DDL转换为在线DDL
12. CSN快照 问题解决
13. pg_publication字段是否可以复用？--》不可以--〉要做升级
14. 字段名怎么命名参考现有字段。--》名字风格
15. 滚动升级需要找升级对齐
16. 备份恢复是否会有影响--〉是否拷贝新增的表
17. 已有缺陷问题需要兼顾，用户层面的问题需要确认是否是需求？（历史TAPD）
18. 定性能指标--》整体的逻辑复制的性能影响（对DML）
19. 把others细分，比如增加all；

下面进行具体分析
### 跨事务DDL

复杂特性，暂不支持。

### 性能问题

之前反馈G100发布性能较低，可以考虑流式发布，将在设计文档中详细描述。

后续会量化性能指标，明确对整体的逻辑复制的性能影响（主要是DML）。
### 用户接口确认

与产品进一步确定核对，确认pg_replicate_ddl_command是否需要。

后期转测前会提供用户接口清单，ddl同步范围。

ddl的取值没有other选项，做具体的分类，包括able,function,type,tablespace,all等。

### 并发DDL

继续分析调研影响的边界；（靠锁？参考pg truncate），但本次需求不考虑实现，后续再迭代完善。

### 冲突处理

1. 暂不处理，人工介入；
2. 工具对异构数据库是怎么处理--》冲突自动处理策略
3. 重点说明：核心机制是依赖对象名，不是靠oid所带来的问题；（待补充）
### 在线DDL

在线DDL属于复杂特性，暂不支持。
### TPAD问题梳理

目前看没有有价值的需求问题，大部分为实现问题，待进一步确认。

主要考虑 CSN快照 问题解决。
### 滚动升级

待确认
### 备份恢复

待确认。

## 设计

上面 19 个待确认项可以收敛成三个问题：**评审要卡住哪些点、评审流程怎么接进发布流程、评审通过但订阅端仍然失败时怎么兜底。**

下面按 PG 18 的真实源码位置逐条回答。评审器要拦的每一条，都能落到一个具体的函数或常量上。

## 评审要卡住的第一件事：锁表时间

锁级别不需要自己判断，PG 里有唯一真相来源：`AlterTableGetLockLevel()`（`src/backend/commands/tablecmds.c:4630`）。它把每种子命令映射到锁模式。

会重写堆的子命令一律要 `AccessExclusiveLock`：

```c
// src/backend/commands/tablecmds.c:4643-4653
		switch (cmd->subtype)
		{
				/*
				 * These subcommands rewrite the heap, so require full locks.
				 */
			case AT_AddColumn:	/* may rewrite heap, in some cases and visible
								 * to SELECT */
			case AT_SetAccessMethod:	/* must rewrite heap */
			case AT_SetTableSpace:	/* must rewrite heap */
			case AT_AlterColumnType:	/* must rewrite heap */
				cmd_lockmode = AccessExclusiveLock;
```

（`src/backend/commands/tablecmds.c:4653`）

另一组是「对并发 SELECT 可见」的变更，同样要 `AccessExclusiveLock`：

```c
// src/backend/commands/tablecmds.c:4678-4687
				 * Subcommands that may be visible to concurrent SELECTs
				 */
			case AT_DropColumn: /* change visible to SELECT */
			case AT_AddColumnToView:	/* CREATE VIEW */
			case AT_DropOids:	/* used to equiv to DropColumn */
			case AT_EnableAlwaysRule:	/* may change SELECT rules */
			case AT_EnableReplicaRule:	/* may change SELECT rules */
			case AT_EnableRule: /* may change SELECT rules */
			case AT_DisableRule: /* may change SELECT rules */
				cmd_lockmode = AccessExclusiveLock;
```

（`src/backend/commands/tablecmds.c:4687`）

评审要点就一句：**这条 DDL 是不是要 `AccessExclusiveLock`，目标表多大，是不是在业务高峰执行。**

`AccessExclusiveLock` 会阻塞所有读请求。对一张十亿行的表，这就是一次全表停写。

评审流程里必须带上超时约束。PG 的 `lock_timeout` 在 PG 18 里走的是统一超时框架，不是单独的定时器：

```c
// src/backend/storage/lmgr/proc.c:1390-1401
		if (LockTimeout > 0)
		{
			EnableTimeoutParams timeouts[2];

			timeouts[0].id = DEADLOCK_TIMEOUT;
			timeouts[0].type = TMPARAM_AFTER;
			timeouts[0].delay_ms = DeadlockTimeout;
			timeouts[1].id = LOCK_TIMEOUT;
			timeouts[1].type = TMPARAM_AFTER;
			timeouts[1].delay_ms = LockTimeout;
			enable_timeouts(timeouts, 2);
		}
```

（`src/backend/storage/lmgr/proc.c:1390`）

超时触发的是一个查询取消中断，处理函数是 `LockTimeoutHandler()`（`src/backend/utils/init/postinit.c:1382`）。

## 评审要卡住的第二件事：重写代价

不是所有 `ADD COLUMN` 都重写。PG 11 起 `ADD COLUMN ... DEFAULT` 走「快速默认值」，只在默认值算不出来时才退化成重写：

```c
// src/backend/commands/tablecmds.c:8164-8169
				 * Failed to use missing mode.  We have to do a table rewrite
				 * to install the value --- unless it's a virtual generated
				 * column.
				 */
				if (colDef->generated != ATTRIBUTE_GENERATED_VIRTUAL)
					tab->rewrite |= AT_REWRITE_DEFAULT_VAL;
```

（`src/backend/commands/tablecmds.c:8169`）

重写原因只有四个取值：

```c
// src/include/commands/event_trigger.h:40-43
#define AT_REWRITE_ALTER_PERSISTENCE	0x01
#define AT_REWRITE_DEFAULT_VAL			0x02
#define AT_REWRITE_COLUMN_REWRITE		0x04
#define AT_REWRITE_ACCESS_METHOD		0x08
```

（`src/include/commands/event_trigger.h:40`）

PG 甚至为「表被重写」专门留了 event trigger 钩子，评审器可以直接挂上去：

```c
// src/backend/commands/tablecmds.c:5997-6000
			if (parsetree)
				EventTriggerTableRewrite((Node *) parsetree,
										 tab->relid,
										 tab->rewrite);
```

（`src/backend/commands/tablecmds.c:5998`）

钩子实现是 `EventTriggerTableRewrite()`（`src/backend/commands/event_trigger.c:1011`），它把 `reason` 透传给事件触发器函数，SQL 侧可以用 `pg_event_trigger_table_rewrite_reason()` 取到。

**评审要点：`reason` 非零就意味着整表重写，必须人工确认。** 这比自己猜「哪些 DDL 会重写」可靠得多。

重写本身的过程是：`ATRewriteTables()`（`src/backend/commands/tablecmds.c:5872`）建新堆（`make_new_heap()`，同文件 `:6018`），再由 `ATRewriteTable()`（`src/backend/commands/tablecmds.c:6162`）扫全表搬数据。

最后一步是 `finish_heap_swap()` 换文件 —— 旧堆的文件被换到新堆名下。

改列类型必然重写，判断入口是 `ATColumnChangeRequiresRewrite()`（`src/backend/commands/tablecmds.c:15331`）。

## 评审要卡住的第三件事：跨版本的对象兼容性

订阅端版本可能低于发布端。三类不兼容各有各的报错点。

**对象类型不存在。** `relkind` 的取值列表在 `src/include/catalog/pg_class.h:167` 起。新版本才有的对象类型，订阅端根本没有对应的 relkind。

**函数签名不匹配。** 发布端建了个三参数的函数，订阅端只有两参数的版本，重放时报 `function %s does not exist`（`src/backend/commands/functioncmds.c:713`）。

**类型不存在。** 报错点是 `type %s does not exist`（`src/backend/commands/functioncmds.c:280`）。

PG 自己在订阅端就有版本协商逻辑可以直接抄。`fetch_table_list()`（`src/backend/commands/subscriptioncmds.c:2262`）先问对端版本号，再决定发什么查询：

```c
// src/backend/commands/subscriptioncmds.c:2269-2270
	int	server_version = walrcv_server_version(wrconn);
	bool	check_columnlist = (server_version >= 150000);
```

（`src/backend/commands/subscriptioncmds.c:2269`）

**评审要点：这条 DDL 用到的对象、类型、函数签名，在订阅端的版本里存在吗。** 最省事的做法是维护一份「订阅端版本 → 支持的对象清单」。

## 评审要卡住的第四件事：订阅端对象已存在怎么办

这是需求里最容易漏的一条：订阅端可能已经有这张表，而且列还不一样。

订阅端已有同名对象时，直接重放 `CREATE TABLE` 会直接报错：

```c
// src/backend/catalog/heap.c:1486-1489
	existing_relid = get_relname_relid(relname, relnamespace);
	if (existing_relid != InvalidOid)
		ereport(ERROR,
				(errcode(ERRCODE_DUPLICATE_TABLE),
```

（`src/backend/catalog/heap.c:1489`）

订阅端列比发布端少时，逻辑复制侧也会报错：

```c
// src/backend/replication/logical/relation.c:259-268
	if (!bms_is_empty(missingatts))
		ereport(ERROR,
				errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
				errmsg_plural("logical replication target relation \"%s.%s\" is missing replicated column: %s",
							  "logical replication target relation \"%s.%s\" is missing replicated columns: %s",
							  bms_num_members(missingatts),
							  remoterel->nspname,
							  remoterel->relname,
							  logicalrep_get_attrs_str(remoterel,
													   missingatts)));
```

（`src/backend/replication/logical/relation.c:259`）

所以评审必须先分清订阅端是**空库**还是**已有库**：

| 订阅端状态 | 评审要问的 | 重放策略 |
| --- | --- | --- |
| 空库，表不存在 | 这条 DDL 依赖哪些前置对象 | 直接执行 |
| 已有库，表存在且列一致 | 两端结构是否真的一致 | 跳过（幂等） |
| 已有库，表存在但列不同 | 差在哪几列，方向是什么 | 对齐后 ALTER，或人工介入 |

**评审要点：跳过还是对齐，必须在评审阶段就定下来，不能留到重放时临时决定。**

## 评审流程怎么接进发布流程

三个可选的挂点，各有取舍。

**发布端 `ProcessUtility_hook` 拦截。** 钩子变量在 `src/backend/tcop/utility.c:70`，调用点在同文件 `:518`。DDL 执行前拦下来，命中黑名单直接 `ereport(ERROR)`。这是**唯一能真正拒绝**一条 DDL 的挂点。

**发布端 event trigger 拦截。** `EventTriggerDDLCommandStart()`（`src/backend/commands/event_trigger.c:725`）在命令执行**之前**触发，调用点在 `src/backend/tcop/utility.c:1116`。触发器函数抛错就能把这条 DDL 挡下来。

它拿到的是对象地址和对象类型，但**拿不到锁级别和重写原因** —— 那两个要到 `table_rewrite` 阶段（`EventTriggerTableRewrite()`，`src/backend/commands/event_trigger.c:1011`）才知道，而那时语句已经在执行了。

所以 event trigger 能拦「对象不合规」，不能拦「代价过高」。

**订阅端过滤。** 在 apply worker 里，DDL 重放前做规则过滤。这是最后一道防线，只在订阅端生效，发布端毫不知情。

现实里三者配合：**发布端静态检查（锁级别、重写、版本兼容）+ 订阅端兜底过滤 + 大改动双人复核。**

评审流程和发布流程的结合点，最自然的位置就是发布流水里 —— DDL 走和代码变更一样的门禁：写 DDL 的人提交，评审人过，过完才执行。

PG 18 上游没有这套机制，全部要自己写。但钩子是现成的。

## 评审清单长什么样

把上面四个卡点落成一张可以直接填的表：

| 检查项 | 怎么判定 | 判定依据 |
| --- | --- | --- |
| 锁级别 | 是否 `AccessExclusiveLock` | `AlterTableGetLockLevel()` |
| 是否重写 | event trigger 的 rewrite reason 是否非零 | `AT_REWRITE_*` 四个取值 |
| 重写代价 | 目标表行数 × 扫描吞吐 | 表统计信息 |
| 版本兼容 | 用到的对象/类型/函数在订阅端版本是否存在 | 版本协商清单 |
| 订阅端对象状态 | 表是否存在、列是否一致 | `get_relname_relid()` + 列映射检查 |
| 并发影响 | 同类 DDL 是否有并发执行 | `lock_timeout` 兜底 |
| 影响面 | 是否在白名单发布范围内 | 发布/订阅的配置 |

清单里最难自动化的是「重写代价」那一行 —— 它需要表规模信息，而 DDL 执行前拿到的行数估计可能过期。

## 评审通过但订阅端仍然失败：怎么兜底

评审只能降低概率，不能消灭失败。三种典型失败，三种兜底。

**一，订阅端执行 DDL 报错**（对象冲突、权限不足、版本不兼容）。apply worker 会停在那个 LSN 上 —— **不会跳过、不会继续**。订阅端的进度从这里看：

```sql
-- 订阅端：确认卡在哪个 LSN
SELECT subname, worker_type, received_lsn, latest_end_lsn, last_msg_receipt_time
FROM pg_stat_subscription;
```

视图定义在 `src/backend/catalog/system_views.sql:979`。

兜底手段是人工跳过那个事务：

```sql
-- 订阅端：跳过出问题的那个事务
ALTER SUBSCRIPTION sub SKIP (lsn = '0/16B3748');
```

这条路径的实现是 `ALTER_SUBSCRIPTION_SKIP` 分支（`src/backend/commands/subscriptioncmds.c:1548`）。它会先校验 LSN 大于 origin 的当前位置，再写进 `pg_subscription.subskiplsn`。

apply worker 侧由 `maybe_start_skipping_changes()`（`src/backend/replication/logical/worker.c:4938`）识别并跳过。

跳过的代价是那一批数据永久丢失，所以必须在跳过之前把订阅端的表结构手工补齐。

**二，DDL 成功但后续 DML 失败**。典型症状是 DML 报「missing replicated column」。原因是订阅端的列映射是缓存的，DDL 改列之后没重建。兜底是让发布端在 DDL 之后重发一次 RELATION 消息。

**三，DDL 与 DML 顺序错乱**。这是「跨事务 DDL 暂不支持」的真实原因：reorder buffer 按事务提交 LSN 排序，DDL 事务和 DML 事务谁先提交谁先到订阅端，跨事务时顺序不受控。

除了人工介入，还可以让订阅在出错时**自动停掉**而不是无限重试刷日志。开关是 `subdisableonerr`：

```c
// src/include/catalog/pg_subscription.h:68-69
	bool		subdisableonerr;	/* True if a worker error should cause the
									 * subscription to be disabled */
```

（`src/include/catalog/pg_subscription.h:68`）

数据冲突另有一套机制，冲突类型是枚举：

```c
// src/include/replication/conflict.h:31-34
typedef enum
{
	/* The row to be inserted violates unique constraint */
	CT_INSERT_EXISTS,
```

（`src/include/replication/conflict.h:31`）

## 取舍：评审拦在哪一侧

| 方案 | 发布端可见 | 能拒绝 DDL | 维护成本 | 适用场景 |
| --- | --- | --- | --- | --- |
| A：发布端 `ProcessUtility_hook` 拦截 | 是 | 能 | 中，要维护黑名单 | 发布端可控、DDL 种类少 |
| B：发布端 event trigger 拦截 | 是 | 能（抛错即中止） | 中，要写触发器函数 | 拦对象不合规的 DDL |
| C：订阅端规则过滤 | 否 | 不能 | 中，要维护订阅端规则 | 异构目标、多订阅端 |

推荐 A + B + C 三层：A 负责挡住危险 DDL，B 负责留痕，C 负责最后一道防线。

代价是发布端多一个钩子、多一份规则集要跟 PG 版本同步。

## 跨版本与滚动升级怎么对

需求第 13、15 条问的是「pg_publication 字段能不能复用」「滚动升级怎么对齐」。

答案是**不能复用**。PG 的目录结构由 `CATALOG_VERSION_NO` 标识：

```c
// src/include/catalog/catversion.h:60
#define CATALOG_VERSION_NO	202506291
```

（`src/include/catalog/catversion.h:60`）

任何往 `pg_publication` / `pg_subscription` 加字段的改动，都要动这个版本号，**并且要处理旧版本节点的升级路径** —— 新字段的默认值必须对旧节点有意义，或者旧节点读新字段时必须能容忍。

这就是「滚动升级需要找升级对齐」的技术含义：发布端和订阅端可以差版本，但**新增字段的语义必须在两个版本上同时成立**。

另一个容易忽略的点：订阅端重建时要不要拷贝「新增的表」（需求第 16 条）。答案取决于订阅创建时的 `copy_data` 选项。表同步逻辑在 `src/backend/replication/logical/tablesync.c`，实际搬数据的函数是 `copy_table()`（同文件 `:1143`）。

## CSN 快照（需求第 12 条）

CSN 是 GaussDB 内核（G100 那条线，openGauss 血统）用来替代 XID 的事务提交序号，需求里提到的主要是「快照怎么用 CSN 表达」。

openGauss 侧的接口是现成的：`GetCSNGTM()`（`src/gausskernel/storage/access/transam/gtm_single.cpp:119`）向 GTM 取下一个 CSN。

单机模式下则退化成本地实现 `GetCSNByCLog()`（`src/gausskernel/storage/access/transam/transam.cpp:64`），它直接查 CLOG 判断事务是提交还是回滚。

CSN 解决的是「逻辑解码拿不到全局单调事务序号」的问题 —— 快照需要一个全局一致的提交顺序，XID 不满足，CSN 满足。

## 怎么验证：把评审清单逐条跑一遍

**验证锁级别这条。** 先占住锁，再看 DDL 的反应：

```sql
-- 会话 A：占住表
BEGIN;
LOCK TABLE t IN ACCESS EXCLUSIVE MODE;
```

```sql
-- 会话 B：DDL 会被挡住
SET lock_timeout = '3s';
ALTER TABLE t ADD COLUMN c int;
```

输出是 `ERROR: canceling statement due to lock timeout`。这正是评审清单里「超时兜底」那项要验的行为。

看谁占着锁：

```sql
SELECT locktype, relation::regclass, mode, granted, pid
FROM pg_locks WHERE relation = 't'::regclass;
```

**验证重写代价这条。** 挂一个 `table_rewrite` 事件触发器观察 rewrite reason。

事件名 `table_rewrite` 在 `src/backend/commands/event_trigger.c:150` 校验；触发器函数必须返回 `event_trigger` 类型（检查在 `src/backend/commands/event_trigger.c:201`），所以要自己包一层：

```sql
CREATE OR REPLACE FUNCTION trg_rewrite_reason() RETURNS event_trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE NOTICE 'rewrite reason = %', pg_event_trigger_table_rewrite_reason();
END;
$$;

CREATE EVENT TRIGGER trg_rewrite
ON table_rewrite
EXECUTE FUNCTION trg_rewrite_reason();
```

`pg_event_trigger_table_rewrite_reason()` 只能在触发器上下文里调用，返回 `int4`（定义见 `src/include/catalog/pg_proc.dat:11575`）。

对一张有百万行的表做 `ALTER TABLE t ALTER COLUMN c TYPE text;`，触发器会拿到 `reason = 4`（`AT_REWRITE_COLUMN_REWRITE`）。拿到 0 就说明这条 DDL 不重写。

**验证订阅端对象已存在这条。** 在订阅端先建同名表，再重放 `CREATE TABLE`，会得到：

```
ERROR:  relation "t" already exists
```

这条错误的产生位置是 `src/backend/catalog/heap.c:1489`。

**验证兜底路径这条。** 制造一个订阅端必然失败的 DDL（比如对一张不存在的表加列），然后观察：

```sql
-- 订阅端：看它停在哪个 LSN
SELECT subname, received_lsn, latest_end_lsn FROM pg_stat_subscription;
```

再执行 `ALTER SUBSCRIPTION sub SKIP (lsn = '...')`，确认订阅恢复推进。

## 小结

DDL 评审不是流程上的形式，是**有具体源码依据的技术门禁**：

- 锁级别看 `AlterTableGetLockLevel()`，重写代价看 event trigger 的 rewrite reason。
- 跨版本兼容看订阅端版本，PG 自己在 `fetch_table_list()` 里就是这么做的。
- 订阅端对象已存在要分「空库 / 已有库 / 列不一致」三种情况定策略。
- 兜底靠 `pg_stat_subscription` 定位、`ALTER SUBSCRIPTION ... SKIP` 跳过、`subdisableonerr` 停订阅。

把评审清单写成上面那张表，每一列都能落到 PG 18 的一个函数或常量上，才算能自动化。
