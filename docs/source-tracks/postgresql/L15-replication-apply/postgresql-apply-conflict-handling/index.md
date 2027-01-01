---
description: "区分目标行缺失、来源不同、唯一约束冲突和锁等待，沿订单事务判断哪些行会提交。"
tldr: "先看日志里的操作类型。唯一键冲突使事务失败，缺行跳过当前行，来源不同仍尝试执行，行锁等待要查阻塞者。"
difficulty: 3
---

# apply 冲突：七类遭遇与三层处置

> [打开 PG18 实验台 · 比较缺行与主键重复](/labs/logical-replication/#conflict)

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,拆 REL_18_7 逻辑复制 apply 与订阅端本地 DML/DDL 冲突的发现点与处置分层,结合 conflict.c、worker.c 与执行器源码 | 2026-12-16 |
| growdu | 2026-12-23 复查重写至深稿基准:改判例形状,七类逐类给判定源码、计数列、处置与复现法;新增 3 张图、17 个带锚源码块,补仲裁索引不认延迟约束、SKIP 的 LSN 取自 ERROR CONTEXT、冲突计数先于回滚三个机制 | 2026-12-23 |

> 订阅端日志里,有的冲突只是一条 LOG,复制照跑;有的直接把 apply worker 打死,重启循环到天亮。为什么同样是冲突,处置完全不同?本文把「复制流的 DML 撞上订阅端自己的 DML 或 DDL」的全部遭遇按源码对号。前置:
>
> - [订阅端 apply 与 DDL 同步：远端事务怎么在本地重放](../learning-path/23-subscription-apply-and-ddl-sync.md)，先看第 11 节的三个冲突场景。
> - [Apply Worker：与客户端执行差在哪](../../L14-replication-logical/postgresql-apply-vs-client-dml/index.html)——apply 走普通执行器的路径拆解,本文的冲突都发生在那条路径上
> - [锁与一致性：apply 端的接缝](../../L05-access-transam/postgresql-lock-consistency-apply/index.html)——apply 的锁语义与死锁检测,本文 §5 的等待分析用那篇的框架

## 先看一笔失败的订单

业务库把订单 1 的金额从 80 改到 120，报表库却报 `insert_exists`。如果发布规则是 `amount >= 100`，这行刚进入发布范围。发布端可以把 UPDATE 转成 INSERT。报表库若已有同键行，应用时就会碰到主键冲突。

[先推演这条消息](/labs/logical-replication/#filter)，再看[行过滤与字节实验](../../L14-replication-logical/逻辑复制源码分析.md)。

把第二笔订单也放进同一个事务，先更新订单 2，再处理订单 1。猜一猜，订单 2 会不会保留下来？[切换缺行和主键重复](/labs/logical-replication/#conflict)，试着用下面的表解释结果。

| 现场 | PG18 处理 | 订单 2 的结果 | 应核对的证据 |
| --- | --- | --- | --- |
| 更新或删除找不到旧行 | 报告 missing，跳过这一行 | 无其他错误时会提交 | 缺行计数、目标表、过滤规则 |
| 找到旧行，检测到来源不同 | 报告 origin_differs，继续尝试更新或删除 | 无其他错误时会提交 | 来源、提交时间跟踪、业务写入权限 |
| 插入或更新违反唯一约束 | ERROR，整个本地事务回滚 | 同时回滚 | 日志中的关系、键值和事务结束位置 |
| 行仍被其他事务锁住 | 先等待，解除后重新判断 | 尚无结论 | 阻塞进程、等待事件 |
| 新列在目标表中不存在 | 映射失败 | 同时回滚 | 两端表定义、列清单与 DDL 顺序 |

`LOG` 表示报告级别。判断有没有执行 DML，要继续读调用方在报告之后走了哪条分支。来源不同的检测依赖提交时间戳信息。若未记录这些信息，来源差异计数为零也不能证明没有本地写入。

判定发生在哪、七类从哪生出来,先看分支图:

```mermaid
flowchart TB
    MSG["apply 消息进执行器"] --> KIND{"消息类型"}
    KIND -- "INSERT" --> INS["simple_table_tuple_insert<br/>+ ExecInsertIndexTuples"]
    KIND -- "UPDATE / DELETE" --> FIND{"replica identity<br/>能找到本地行?"}
    FIND -- "没找到" --> MISS["update_missing / delete_missing<br/>LOG 并跳过此行"]
    FIND -- "找到" --> ORG{"本行 xmin 的 origin<br/>≠ 本次会话 origin?"}
    ORG -- "不同" --> ODD["update_origin_differs /<br/>delete_origin_differs<br/>LOG 并计数"]
    ORG -- "相同或判不了" --> EXEC["照常执行更新/删除"]
    ODD --> EXEC
    INS --> UNIQ{"插索引时撞上<br/>非延迟唯一索引?"}
    EXEC --> UNIQ2{"改出的新值撞上<br/>其他唯一索引?"}
    UNIQ -- "是" --> UEX["insert_exists<br/>ERROR 中断"]
    UNIQ2 -- "是" --> UEX2["update_exists /<br/>multiple_unique_conflicts<br/>ERROR 中断"]
```

读图时沿找到行的路径走到底。来源差异本身允许后续操作，但一次 UPDATE 仍可能违反另一个唯一约束。

## 1. 判决机械:一个出口、一个枚举、两套账

### 1.1 上报出口:先记账,再定级

七类冲突殊途同归到同一个出口 `ReportApplyConflict`(`src/backend/replication/logical/conflict.c:ReportApplyConflict`):

```c
/* src/backend/replication/logical/conflict.c:102-131 */
void
ReportApplyConflict(EState *estate, ResultRelInfo *relinfo, int elevel,
					ConflictType type, TupleTableSlot *searchslot,
					TupleTableSlot *remoteslot, List *conflicttuples)
{
	Relation	localrel = relinfo->ri_RelationDesc;
	StringInfoData err_detail;

	initStringInfo(&err_detail);

	/* Form errdetail message by combining conflicting tuples information. */
	foreach_ptr(ConflictTupleInfo, conflicttuple, conflicttuples)
		errdetail_apply_conflict(estate, relinfo, type, searchslot,
								 conflicttuple->slot, remoteslot,
								 conflicttuple->indexoid,
								 conflicttuple->xmin,
								 conflicttuple->origin,
								 conflicttuple->ts,
								 &err_detail);

	pgstat_report_subscription_conflict(MySubscription->oid, type);

	ereport(elevel,
			errcode_apply_conflict(type),
			errmsg("conflict detected on relation \"%s.%s\": conflict=%s",
				   get_namespace_name(RelationGetNamespace(localrel)),
				   RelationGetRelationName(localrel),
				   ConflictTypeNames[type]),
			errdetail_internal("%s", err_detail.data));
}
```

三个动作按序发生:errdetail 拼出冲突双方的键值与本行事务信息;`pgstat_report_subscription_conflict` 按类型计数(`ReportApplyConflict()`);最后以调用方传入的 elevel 发日志(`conflict.c:ReportApplyConflict`)。计数发生在 ereport 之前,这个顺序后面要用到。

计数不会被事务回滚吞掉:订阅统计的 pending 项挂在 TopMemoryContext(`src/backend/utils/activity/pgstat.c:pgstat_prep_pending_entry`),回滚路径不清理它。

所以一次 insert_exists 中断,confl_insert_exists 与 apply_error_count 两个账各记一笔——后者在 worker 的 catch 里上报(`worker.c`,全文见 §2)。

### 1.2 七类从哪来:枚举即正本

类型集合的正本是一个枚举,连「哪些还没做」都写在注释里(`src/include/replication/conflict.h:CONFLICT_NUM_TYPES`):

```c
/* src/include/replication/conflict.h:22-61 */
/*
 * Conflict types that could occur while applying remote changes.
 *
 * This enum is used in statistics collection (see
 * PgStat_StatSubEntry::conflict_count and
 * PgStat_BackendSubEntry::conflict_count) as well, therefore, when adding new
 * values or reordering existing ones, ensure to review and potentially adjust
 * the corresponding statistics collection codes.
 */
typedef enum
{
	/* The row to be inserted violates unique constraint */
	CT_INSERT_EXISTS,

	/* The row to be updated was modified by a different origin */
	CT_UPDATE_ORIGIN_DIFFERS,

	/* The updated row value violates unique constraint */
	CT_UPDATE_EXISTS,

	/* The row to be updated is missing */
	CT_UPDATE_MISSING,

	/* The row to be deleted was modified by a different origin */
	CT_DELETE_ORIGIN_DIFFERS,

	/* The row to be deleted is missing */
	CT_DELETE_MISSING,

	/* The row to be inserted/updated violates multiple unique constraint */
	CT_MULTIPLE_UNIQUE_CONFLICTS,

	/*
	 * Other conflicts, such as exclusion constraint violations, involve more
	 * complex rules than simple equality checks. These conflicts are left for
	 * future improvements.
	 */
} ConflictType;

#define CONFLICT_NUM_TYPES (CT_MULTIPLE_UNIQUE_CONFLICTS + 1)
```

两个细节值得圈出来:注释明说统计收集与枚举锁步,新增类型必须同步统计代码;末尾注释把排除约束(exclusion constraint)这类没法用等值判断的冲突留给未来——七类是全部,不是子集。

日志里 `conflict=` 后面的名字来自 `ConflictTypeNames[]`(`src/backend/replication/logical/conflict.c:ConflictTypeNames`),与枚举一一对应。

### 1.3 计数列:七列加两个错误列

计数落进 `pg_stat_subscription_stats`,每类一列,视图定义在 `src/backend/catalog/system_views.sql:pg_stat_get_subscription_stats`:

```sql
# src/backend/catalog/system_views.sql:1384-1399
CREATE VIEW pg_stat_subscription_stats AS
    SELECT
        ss.subid,
        s.subname,
        ss.apply_error_count,
        ss.sync_error_count,
        ss.confl_insert_exists,
        ss.confl_update_origin_differs,
        ss.confl_update_exists,
        ss.confl_update_missing,
        ss.confl_delete_origin_differs,
        ss.confl_delete_missing,
        ss.confl_multiple_unique_conflicts,
        ss.stats_reset
    FROM pg_subscription as s,
         pg_stat_get_subscription_stats(s.oid) as ss;
```

列序与枚举序完全一致;`apply_error_count` 与 `sync_error_count` 是另两本账,分别记 apply worker 与 tablesync worker 的失败。「撞上」记 confl 列,「中断进重启循环」记 error 列——一次唯一键事故两笔都有,观察时别把 confl 列为零当成「没出过事」。

### 1.4 errcode 双轨

每类冲突还带一个 SQLSTATE(`src/backend/replication/logical/conflict.c:errcode_apply_conflict`):

```c
/* src/backend/replication/logical/conflict.c:167-185 */
static int
errcode_apply_conflict(ConflictType type)
{
	switch (type)
	{
		case CT_INSERT_EXISTS:
		case CT_UPDATE_EXISTS:
		case CT_MULTIPLE_UNIQUE_CONFLICTS:
			return errcode(ERRCODE_UNIQUE_VIOLATION);
		case CT_UPDATE_ORIGIN_DIFFERS:
		case CT_UPDATE_MISSING:
		case CT_DELETE_ORIGIN_DIFFERS:
		case CT_DELETE_MISSING:
			return errcode(ERRCODE_T_R_SERIALIZATION_FAILURE);
	}

	Assert(false);
	return 0;					/* silence compiler warning */
}
```

唯一键三类使用 23505。缺行和来源差异的报告使用 40001。结合日志级别和操作类型判断事务结果，不能仅凭错误码决定重试。

### 1.5 分型对照

七类沿着「elevel → errcode → 计数列 → 处置」的分岔,一张图收拢:

```mermaid
flowchart LR
    subgraph enum["ConflictType(conflict.h)"]
        E1["insert_exists"]
        E2["update_exists"]
        E3["multiple_unique_conflicts"]
        E4["update_origin_differs"]
        E5["update_missing"]
        E6["delete_origin_differs"]
        E7["delete_missing"]
    end
    subgraph code["errcode(conflict.c:167-185)"]
        C1["23505<br/>unique_violation"]
        C2["40001<br/>t_r_serialization_failure"]
    end
    subgraph act["处置"]
        A1["ERROR:回滚+重启循环<br/>人工改数据 / SKIP / disable_on_error"]
        A2{"LOG 并计数后<br/>找到了行吗？"}
        A2 -->|找到| A3["继续尝试 DML"]
        A2 -->|没找到| A4["跳过该行并核对数据"]
    end
    E1 --> C1
    E2 --> C1
    E3 --> C1
    E4 --> C2
    E5 --> C2
    E6 --> C2
    E7 --> C2
    C1 --> A1
    C2 --> A2
```

## 2. 判例一:insert_exists,先插后查,ERROR 收场

判定源码在执行器的 INSERT 路径(`src/backend/executor/execReplication.c:ExecSimpleRelationInsert`):

```c
/* src/backend/executor/execReplication.c:675-704 */
		/* OK, store the tuple and create index entries for it */
		simple_table_tuple_insert(resultRelInfo->ri_RelationDesc, slot);

		conflictindexes = resultRelInfo->ri_onConflictArbiterIndexes;

		if (resultRelInfo->ri_NumIndices > 0)
			recheckIndexes = ExecInsertIndexTuples(resultRelInfo,
												   slot, estate, false,
												   conflictindexes ? true : false,
												   &conflict,
												   conflictindexes, false);

		/*
		 * Checks the conflict indexes to fetch the conflicting local row and
		 * reports the conflict. We perform this check here, instead of
		 * performing an additional index scan before the actual insertion and
		 * reporting the conflict if any conflicting rows are found. This is
		 * to avoid the overhead of executing the extra scan for each INSERT
		 * operation, even when no conflict arises, which could introduce
		 * significant overhead to replication, particularly in cases where
		 * conflicts are rare.
		 *
		 * XXX OTOH, this could lead to clean-up effort for dead tuples added
		 * in heap and index in case of conflicts. But as conflicts shouldn't
		 * be a frequent thing so we preferred to save the performance
		 * overhead of extra scan before each insertion.
		 */
		if (conflict)
			CheckAndReportConflict(resultRelInfo, estate, CT_INSERT_EXISTS,
								   recheckIndexes, NULL, slot);
```

注释把取舍写死了:不在插入前做预扫描,而是先把元组插进去,插索引时撞上唯一键再回头取证。理由是冲突罕见,每条 INSERT 先做一次额外索引扫描太贵;代价是冲突发生时堆和索引里已经留下半截元组,等后续清理。

取证与定级由 `CheckAndReportConflict` 完成(`src/backend/executor/execReplication.c:CheckAndReportConflict`):

```c
/* src/backend/executor/execReplication.c:597-628 */
static void
CheckAndReportConflict(ResultRelInfo *resultRelInfo, EState *estate,
					   ConflictType type, List *recheckIndexes,
					   TupleTableSlot *searchslot, TupleTableSlot *remoteslot)
{
	List	   *conflicttuples = NIL;
	TupleTableSlot *conflictslot;

	/* Check all the unique indexes for conflicts */
	foreach_oid(uniqueidx, resultRelInfo->ri_onConflictArbiterIndexes)
	{
		if (list_member_oid(recheckIndexes, uniqueidx) &&
			FindConflictTuple(resultRelInfo, estate, uniqueidx, remoteslot,
							  &conflictslot))
		{
			ConflictTupleInfo *conflicttuple = palloc0_object(ConflictTupleInfo);

			conflicttuple->slot = conflictslot;
			conflicttuple->indexoid = uniqueidx;

			GetTupleTransactionInfo(conflictslot, &conflicttuple->xmin,
									&conflicttuple->origin, &conflicttuple->ts);

			conflicttuples = lappend(conflicttuples, conflicttuple);
		}
	}

	/* Report the conflict, if found */
	if (conflicttuples)
		ReportApplyConflict(estate, resultRelInfo, ERROR,
							list_length(conflicttuples) > 1 ? CT_MULTIPLE_UNIQUE_CONFLICTS : type,
							searchslot, remoteslot, conflicttuples);
```

它遍历仲裁索引,把撞上的本地行连同事务信息打包上报;elevel 是硬编码的 ERROR(626 行)。同时撞多个唯一索引时升级成 `CT_MULTIPLE_UNIQUE_CONFLICTS` 单独上报(627 行)——第三类就是这么来的。

哪些索引有资格当仲裁者,规则在 `InitConflictIndexes`(`src/backend/replication/logical/conflict.c:InitConflictIndexes`):

```c
/* src/backend/replication/logical/conflict.c:137-162 */
void
InitConflictIndexes(ResultRelInfo *relInfo)
{
	List	   *uniqueIndexes = NIL;

	for (int i = 0; i < relInfo->ri_NumIndices; i++)
	{
		Relation	indexRelation = relInfo->ri_IndexRelationDescs[i];

		if (indexRelation == NULL)
			continue;

		/* Detect conflict only for unique indexes */
		if (!relInfo->ri_IndexRelationInfo[i]->ii_Unique)
			continue;

		/* Don't support conflict detection for deferrable index */
		if (!indexRelation->rd_index->indimmediate)
			continue;

		uniqueIndexes = lappend_oid(uniqueIndexes,
									RelationGetRelid(indexRelation));
	}

	relInfo->ri_onConflictArbiterIndexes = uniqueIndexes;
}
```

只有唯一且不可延迟(indimmediate)的索引入列。延迟唯一约束(DEFERRABLE)不当裁判——它撞车时报的是普通唯一违例,不产生 conflict 日志,也不进 confl_* 计数。这个冷知识能解释一类「明明撞了键,日志里却没有 conflict=」的现象。

ERROR 抛出后的后果链在 `start_apply` 的 catch(`src/backend/replication/logical/worker.c:start_apply`):

```c
/* src/backend/replication/logical/worker.c:4543-4576 */
void
start_apply(XLogRecPtr origin_startpos)
{
	PG_TRY();
	{
		LogicalRepApplyLoop(origin_startpos);
	}
	PG_CATCH();
	{
		/*
		 * Reset the origin state to prevent the advancement of origin
		 * progress if we fail to apply. Otherwise, this will result in
		 * transaction loss as that transaction won't be sent again by the
		 * server.
		 */
		replorigin_reset(0, (Datum) 0);

		if (MySubscription->disableonerr)
			DisableSubscriptionAndExit();
		else
		{
			/*
			 * Report the worker failed while applying changes. Abort the
			 * current transaction so that the stats message is sent in an
			 * idle state.
			 */
			AbortOutOfAnyTransaction();
			pgstat_report_subscription_error(MySubscription->oid, !am_tablesync_worker());

			PG_RE_THROW();
		}
	}
	PG_END_TRY();
}
```

`replorigin_reset` 是其中最要紧的一行:失败时不推进 origin 进度,这个事务才会在重连后重发,数据不丢。之后 worker 退出、launcher 拉起重放——同一个事务再撞再死,重启循环,直到有人处置。

`disableonerr` 开着时订阅自动停用(`worker.c`),循环到此为止;apply_error_count 也在这条 catch 里加一(`worker.c`)。

### DETAIL 怎么读

insert 类冲突的 DETAIL 拼装分支(`src/backend/replication/logical/conflict.c:errdetail_apply_conflict`):

```c
/* src/backend/replication/logical/conflict.c:220-245 */
			if (localts)
			{
				if (localorigin == InvalidRepOriginId)
					appendStringInfo(&err_detail, _("Key already exists in unique index \"%s\", modified locally in transaction %u at %s."),
									 get_rel_name(indexoid),
									 localxmin, timestamptz_to_str(localts));
				else if (replorigin_by_oid(localorigin, true, &origin_name))
					appendStringInfo(&err_detail, _("Key already exists in unique index \"%s\", modified by origin \"%s\" in transaction %u at %s."),
									 get_rel_name(indexoid), origin_name,
									 localxmin, timestamptz_to_str(localts));

				/*
				 * The origin that modified this row has been removed. This
				 * can happen if the origin was created by a different apply
				 * worker and its associated subscription and origin were
				 * dropped after updating the row, or if the origin was
				 * manually dropped by the user.
				 */
				else
					appendStringInfo(&err_detail, _("Key already exists in unique index \"%s\", modified by a non-existent origin in transaction %u at %s."),
									 get_rel_name(indexoid),
									 localxmin, timestamptz_to_str(localts));
			}
			else
				appendStringInfo(&err_detail, _("Key already exists in unique index \"%s\", modified in transaction %u."),
								 get_rel_name(indexoid), localxmin);
```

本行的来源有三种描述:modified locally(本地事务写的)、modified by origin "xxx"(别的复制源写的)、modified by a non-existent origin(origin 已被删)。多级复制排障时,origin 名是第一线索。还有一条退化路径:commit timestamp 拿不到时,DETAIL 只剩事务号(243-245 行)。

DETAIL 里的键值行还有一个静默规则:当前用户对涉及的列没有查看权限时,值描述直接省略(`src/backend/replication/logical/conflict.c` 的函数注释)。日志里看不到行内容,先查权限再怀疑代码。

复现法(两端同名表已订阅):

```sql
-- 1. 订阅端本地插一行,发布端没有:INSERT INTO t VALUES (1, 'local');
-- 2. 发布端插同一主键:INSERT INTO t VALUES (1, 'remote');
-- 3. apply 立即报 ERROR conflict=insert_exists;事务回滚,worker 退出
--    重启,同一事务反复撞,直到处置。
-- 计数:confl_insert_exists 加一,apply_error_count 加一。
```

处置:删掉或改掉本地冲突行让重放通过;或 SKIP 该事务(§7);或开 disable_on_error 停订阅慢慢查。

## 3. 判例二:update_exists 与 multiple_unique_conflicts

UPDATE 撞的不是「用来找行」的那个索引,而是改出的新值撞上表上其他的唯一索引。判定点在 `ExecSimpleRelationUpdate` 的执行段:改完堆元组、插索引时撞上(`src/backend/executor/execReplication.c:ExecSimpleRelationUpdate`)。

随后进与 INSERT 完全相同的 `CheckAndReportConflict`,类型换成 `CT_UPDATE_EXISTS`,elevel 一样硬编码 ERROR。

与 INSERT 的差别只在取证材料:UPDATE 的调用带 searchslot——用来找行的旧行,搜索键在有 oldtup 时取旧行(`worker.c`)。

DETAIL 因此比 INSERT 多一行 replica identity 旧值(`src/backend/replication/logical/conflict.c:build_tuple_value_details` 的 searchslot 分支)。

multiple_unique_conflicts 不是独立遭遇,是同一时刻撞了多个仲裁索引的升级打包。复现法:表上建两把唯一索引,发布端 UPDATE 一行让新值同时撞两把——日志只有一条,类型是 multiple_unique_conflicts。处置与后果同判例一:回滚、重启循环、两笔计数各加一。

## 4. 同样报告 LOG，为什么有时覆盖、有时跳过？

UPDATE/DELETE 先用 replica identity 索引找本地行,处置全部落在「找到/没找到」两个分支上(`src/backend/replication/logical/worker.c:apply_handle_update_internal`):

```c
/* src/backend/replication/logical/worker.c:2703-2761 */
	found = FindReplTupleInLocalRel(edata, localrel, relmapentry,
									remoteslot, &localslot);

	/*
	 * Tuple found.
	 *
	 * Note this will fail if there are other conflicting unique indexes.
	 */
	if (found)
	{
		/*
		 * Report the conflict if the tuple was modified by a different
		 * origin.
		 */
		if (GetTupleTransactionInfo(localslot, &conflicttuple.xmin,
									&conflicttuple.origin, &conflicttuple.ts) &&
			conflicttuple.origin != replorigin_session_origin)
		{
			TupleTableSlot *newslot;

			/* Store the new tuple for conflict reporting */
			newslot = table_slot_create(localrel, &estate->es_tupleTable);
			slot_store_data(newslot, relmapentry, newtup);

			conflicttuple.slot = localslot;

			ReportApplyConflict(estate, relinfo, LOG, CT_UPDATE_ORIGIN_DIFFERS,
								remoteslot, newslot,
								list_make1(&conflicttuple));
		}

		/* Process and store remote tuple in the slot */
		oldctx = MemoryContextSwitchTo(GetPerTupleMemoryContext(estate));
		slot_modify_data(remoteslot, localslot, relmapentry, newtup);
		MemoryContextSwitchTo(oldctx);

		EvalPlanQualSetSlot(&epqstate, remoteslot);

		InitConflictIndexes(relinfo);

		/* Do the actual update. */
		TargetPrivilegesCheck(relinfo->ri_RelationDesc, ACL_UPDATE);
		ExecSimpleRelationUpdate(relinfo, estate, &epqstate, localslot,
								 remoteslot);
	}
	else
	{
		TupleTableSlot *newslot = localslot;

		/* Store the new tuple for conflict reporting */
		slot_store_data(newslot, relmapentry, newtup);

		/*
		 * The tuple to be updated could not be found.  Do nothing except for
		 * emitting a log message.
		 */
		ReportApplyConflict(estate, relinfo, LOG, CT_UPDATE_MISSING,
							remoteslot, newslot, list_make1(&conflicttuple));
	}
```

找到行且 origin 不同:记 `CT_UPDATE_ORIGIN_DIFFERS`(LOG),然后照样执行更新。这是全篇最反直觉的一处:「冲突」被记录了,但没有任何仲裁——谁后到谁覆盖,顺序就是 apply 顺序,复制流的写入顺序即发布端提交顺序。

没找到行:记 `CT_UPDATE_MISSING`(LOG),注释明说 "Do nothing except for emitting a log message"——直接返回,连执行都不执行。订阅端本地删掉这行、TRUNCATE 清了表,发布端的 UPDATE 到这里静默跳过。

DELETE 侧形状完全一样:找到且 origin 不同,LOG 照删(`worker.c`);没找到,LOG 跳过(`worker.c`)。

### origin 判定的原料

「origin 不同」的判定原料是本地行的 xmin 加提交时间戳(`src/backend/replication/logical/conflict.c:GetTupleTransactionInfo`):

```c
/* src/backend/replication/logical/conflict.c:61-85 */
bool
GetTupleTransactionInfo(TupleTableSlot *localslot, TransactionId *xmin,
						RepOriginId *localorigin, TimestampTz *localts)
{
	Datum		xminDatum;
	bool		isnull;

	xminDatum = slot_getsysattr(localslot, MinTransactionIdAttributeNumber,
								&isnull);
	*xmin = DatumGetTransactionId(xminDatum);
	Assert(!isnull);

	/*
	 * The commit timestamp data is not available if track_commit_timestamp is
	 * disabled.
	 */
	if (!track_commit_timestamp)
	{
		*localorigin = InvalidRepOriginId;
		*localts = 0;
		return false;
	}

	return TransactionIdGetCommitTsData(*xmin, localts, localorigin);
}
```

`track_commit_timestamp` 关闭时直接返回 false,调用方的 if 不成立,连 LOG 都不发——origin-differs 两类整类失明,只剩 missing 两类还在记。所以关掉这个参数的订阅,pg_stat_subscription_stats 里 origin_differs 两列恒为零,那是配置决定的,不是没出事。

### 找行用什么机械

找行入口 `FindReplTupleInLocalRel` 的分叉(`src/backend/replication/logical/worker.c:FindReplTupleInLocalRel`):

```c
/* src/backend/replication/logical/worker.c:2959-2998 */
	if (OidIsValid(localidxoid))
	{
#ifdef USE_ASSERT_CHECKING
		Relation	idxrel = index_open(localidxoid, AccessShareLock);

		if (relmapentry->idxisreplident)
		{
			/*
			 * We cannot assert this is still the replica identity or primary
			 * key. DROP INDEX CONCURRENTLY and REINDEX CONCURRENTLY clear
			 * indisvalid and indisreplident without conflicting with our
			 * RowExclusiveLock, so GetRelationIdentityOrPK() may no longer
			 * return it. Unique and non-partial is what the scan actually
			 * relies on, and no DDL can take those away.
			 */
			Assert(idxrel->rd_index->indisunique);
			Assert(heap_attisnull(idxrel->rd_indextuple,
								  Anum_pg_index_indpred, NULL));
		}
		else
		{
			/* Otherwise every match is compared, so we need a whole row. */
			Assert(relmapentry->remoterel.replident == REPLICA_IDENTITY_FULL);
			Assert(IsIndexUsableForReplicaIdentityFull(idxrel,
													   relmapentry->attrmap));
		}
		index_close(idxrel, AccessShareLock);
#endif

		found = RelationFindReplTupleByIndexExt(localrel, localidxoid,
												relmapentry->idxisreplident,
												LockTupleExclusive,
												remoteslot, *localslot);
	}
	else
		found = RelationFindReplTupleSeq(localrel, LockTupleExclusive,
										 remoteslot, *localslot);

	return found;
}
```

有 replica identity(或主键)索引走索引扫描,且索引就是 replica identity 本身时连逐列比较都省掉(skipduplicates,`execReplication.c:RelationFindReplTupleByIndex`);没有索引就退化为顺序扫描——REPLICA IDENTITY FULL 的表走这条路,找行成本随表大小线性涨。

分区表多一套同款上报:更新经路由落到别的分区后,missing 与 origin-differs 记在叶子分区名下(`worker.c`、`worker.c`)。日志里的关系名是分区名,不是发布端写的父表名,排障时别找错对象。

等值语义还有一个细节:逐列比较把双方都为 NULL 的列视为相等(`src/backend/executor/execReplication.c:tuples_equal`),丢弃列与生成列不参与比较。FULL 下找行判断的是「逻辑上同一行」,不是字节级相同。

复现法:订阅端本地 DELETE 一行(或 TRUNCATE 整表),发布端再 UPDATE/DELETE 同一行——LOG conflict=update_missing,复制继续,confl_update_missing 加一。

复现 origin_differs:track_commit_timestamp 开着,订阅端本地 UPDATE 一行,发布端再 UPDATE 同一行——LOG 一条,更新照常覆盖。

## 5. 判例四:行锁等待,不算冲突的相遇

这一类根本不产生冲突记录:apply 的 UPDATE/DELETE 按索引找本地行时,撞上本地未提交事务锁着的行——等。扫描在脏快照语义下进行,发现行被锁就等锁持有事务结束再从头重试(`src/backend/executor/execReplication.c:RelationFindReplTupleByIndexExt`):

```c
/* src/backend/executor/execReplication.c:242-288 */
		xwait = TransactionIdIsValid(snap.xmin) ?
			snap.xmin : snap.xmax;

		/*
		 * If the tuple is locked, wait for locking transaction to finish and
		 * retry.
		 */
		if (TransactionIdIsValid(xwait))
		{
			XactLockTableWait(xwait, NULL, NULL, XLTW_None);
			goto retry;
		}

		/* Found our tuple and it's not locked */
		found = true;
		break;
	}

	/* Found tuple, try to lock it in the lockmode. */
	if (found)
	{
		TM_FailureData tmfd;
		TM_Result	res;

		PushActiveSnapshot(GetLatestSnapshot());

		res = table_tuple_lock(rel, &(outslot->tts_tid), GetActiveSnapshot(),
							   outslot,
							   GetCurrentCommandId(false),
							   lockmode,
							   LockWaitBlock,
							   0 /* don't follow updates */ ,
							   &tmfd);

		PopActiveSnapshot();

		if (should_refetch_tuple(res, &tmfd))
			goto retry;
	}

	index_endscan(scan);

	/* Don't release lock until commit. */
	index_close(idxrel, NoLock);

	return found;
}
```

`XactLockTableWait` 挂在事务锁上;拿到行后 `table_tuple_lock` 以 LockTupleExclusive 锁定再执行。观察特征:pg_stat_activity 里是 `wait_event_type='Lock'`、`wait_event='transactionid'`,健康状态。

重试若因行被并发改掉而发生,走 `should_refetch_tuple`,打 LOG "concurrent update, retrying"(`src/backend/executor/execReplication.c:should_refetch_tuple`)。

这条 LOG 的 errcode 同样是 40001,但不经过 ReportApplyConflict,不进 confl_* 计数——日志里见到 40001 不一定是七类冲突,先看消息文本。

等待成环才是事故:本地事务反过来等 apply 持有的东西(订阅端唯一键、并行 apply 的 stream/xact 锁),环闭合后 `DeadLockCheck` 在 deadlock_timeout 后踢掉一员。

apply 被踢走 §2 的重启循环,本地会话被踢收到 deadlock detected。判断依据不是冲突日志,是等待图;并行 apply 的两把会话锁另见[并行 Apply：lock_stream 死锁防护](../../L14-replication-logical/postgresql-apply-parallel-lock-stream/index.html)。

等待图与行锁等待的框架在[锁与一致性：apply 端的接缝](../../L05-access-transam/postgresql-lock-consistency-apply/index.html)拆过,本文 §5 用的就是那篇的框架,不重复。

复现法:订阅端开一个事务 UPDATE 某行不提交,发布端再 UPDATE 同一行——apply 会话停在 transactionid 等待上,本地事务提交后 apply 立即继续,无任何日志。

## 6. 第七类之外的相遇:本地 DDL,不进七类账,进重启循环

DDL 相撞不走 ReportApplyConflict,confl_* 七列里没有它们的位置。但杀伤面更大:全部以 ERROR 收场,走重启循环,且多数不自愈。

机械是关系映射重建:apply 每次开表都经过 `logicalrep_rel_open`,先探测本地 DDL 是否动过映射(`logicalrep_rel_open()`),判定失效后按名字重建(`src/backend/replication/logical/relation.c:logicalrep_rel_open`):

```c
/* src/backend/replication/logical/relation.c:398-423 */
	if (!entry->localrelvalid)
	{
		Oid			relid;
		TupleDesc	desc;
		MemoryContext oldctx;
		int			i;
		Bitmapset  *missingatts;
		Bitmapset  *generatedattrs = NULL;

		/* Release the no-longer-useful attrmap, if any. */
		if (entry->attrmap)
		{
			free_attrmap(entry->attrmap);
			entry->attrmap = NULL;
		}

		/* Try to find and lock the relation by name. */
		relid = RangeVarGetRelid(makeRangeVar(remoterel->nspname,
											  remoterel->relname, -1),
								 lockmode, true);
		if (!OidIsValid(relid))
			ereport(ERROR,
					(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
					 errmsg("logical replication target relation \"%s.%s\" does not exist",
							remoterel->nspname, remoterel->relname)));
		entry->localrel = table_open(relid, NoLock);
```

三种结局都出在这段。其一,DROP 掉订阅表:按名字找不到,报 `logical replication target relation ... does not exist`(`relation.c`),永不自愈,除非把表建回来或摘出 publication。

其二,ALTER TABLE 改列:表还在,列映射重建,缺列报 `missing replicated column`(`src/backend/replication/logical/relation.c:logicalrep_report_missing_or_gen_attrs`),不兼容的生成列同函数报另一条。

其三,改名:按远端名字能对上就重建成功,改成别的名字就掉进第一种结局。

UPDATE/DELETE 开工前还有两道前置检查,撞上同样 ERROR。一道查表是否可更新:发布端没送 replica identity 列报一条(`worker.c`),本地既无 replica identity 也无主键报另一条(`worker.c`)。

另一道查发布侧行过滤列、列清单、生成列是否被 replica identity 覆盖(`src/backend/executor/execReplication.c:CheckCmdReplicaIdentity`)。本地把 replica identity 改成 NOTHING,后一道在上游解码阶段就断。

静默面也在这段代码里:找行断言的注释(§4 代码块,`worker.c`)写明 DROP INDEX CONCURRENTLY 与 REINDEX CONCURRENTLY 不和 apply 的 RowExclusiveLock 冲突,能把 replica identity 索引标记失效——映射重建时换一个索引,可能退回顺序扫描。行照样找到,处置不变,找行成本悄悄变了。

计数口径:以上全部只进 apply_error_count(它们在 §2 的 catch 里上报),confl_* 不动。看盘时 confl 列干净,不代表没出过 DDL 事故。

## 7. 处置出口:四条路怎么走

出口一,等:行锁等待全自动,要做的只有确认等待不成环(§5)。

出口二,改本地数据:唯一键卡死的根治法。删掉或改掉冲突行,重放自然通过,复制自愈。

出口三,SKIP。机制从订阅目录里的 subskiplsn 开始(`src/backend/replication/logical/worker.c:skip_xact_finish_lsn` 的机制注释):

```c
/* src/backend/replication/logical/worker.c:315-331 */
/*
 * We enable skipping all data modification changes (INSERT, UPDATE, etc.) for
 * the subscription if the remote transaction's finish LSN matches the subskiplsn.
 * Once we start skipping changes, we don't stop it until we skip all changes of
 * the transaction even if pg_subscription is updated and MySubscription->skiplsn
 * gets changed or reset during that. Also, in streaming transaction cases (streaming = on),
 * we don't skip receiving and spooling the changes since we decide whether or not
 * to skip applying the changes when starting to apply changes. The subskiplsn is
 * cleared after successfully skipping the transaction or applying non-empty
 * transaction. The latter prevents the mistakenly specified subskiplsn from
 * being left. Note that we cannot skip the streaming transactions when using
 * parallel apply workers because we cannot get the finish LSN before applying
 * the changes. So, we don't start parallel apply worker when finish LSN is set
 * by the user.
 */
static XLogRecPtr skip_xact_finish_lsn = InvalidXLogRecPtr;
#define is_skipping_changes() (unlikely(!XLogRecPtrIsInvalid(skip_xact_finish_lsn)))
```

三个工程细节都在注释里:跳过是事务粒度的,一旦开始就跳完整个事务;subskiplsn 在成功跳过或应用了任何非空事务后被清掉,防止写错 LSN 空等;并行 worker 在流开始时还不知道 finish LSN。如果已设置跳过位置，`pa_can_start` 会阻止为该事务启动并行 worker。

跳过的开关在事务开始时比对:apply_handle_begin 拿着事务的 finish LSN 调 `maybe_start_skipping_changes`(`worker.c`),匹配则置位并打 LOG "logical replication starts skipping transaction at LSN ..."(`worker.c`)。

各消息 handler 开头的 `is_skipping_changes()` 置位后直接返回,INSERT 的在 `worker.c`;提交时清掉目录里的 subskiplsn(`worker.c`)。

目标 LSN 从哪来?ERROR 的 CONTEXT 行。apply 的错误回调把远端事务的 finish LSN 拼进 CONTEXT(`src/backend/replication/logical/worker.c:apply_error_callback`):

```c
/* src/backend/replication/logical/worker.c:5085-5102 */
	if (errarg->rel == NULL)
	{
		if (!TransactionIdIsValid(errarg->remote_xid))
			errcontext("processing remote data for replication origin \"%s\" during message type \"%s\"",
					   errarg->origin_name,
					   logicalrep_message_type(errarg->command));
		else if (XLogRecPtrIsInvalid(errarg->finish_lsn))
			errcontext("processing remote data for replication origin \"%s\" during message type \"%s\" in transaction %u",
					   errarg->origin_name,
					   logicalrep_message_type(errarg->command),
					   errarg->remote_xid);
		else
			errcontext("processing remote data for replication origin \"%s\" during message type \"%s\" in transaction %u, finished at %X/%X",
					   errarg->origin_name,
					   logicalrep_message_type(errarg->command),
					   errarg->remote_xid,
					   LSN_FORMAT_ARGS(errarg->finish_lsn));
	}
```

处理唯一键事故的完整取值链:读 ERROR 下面的 CONTEXT 行,拿 `finished at %X/%X` 的值,填进 `ALTER SUBSCRIPTION ... SKIP (lsn = '...')`。

SKIP 还有一道前置校验:给的 LSN 必须大于 origin 当前进度,否则直接报错(`src/backend/commands/subscriptioncmds.c:AlterSubscription`):

```c
/* src/backend/commands/subscriptioncmds.c:1555-1577 */
				/*
				 * If the user sets subskiplsn, we do a sanity check to make
				 * sure that the specified LSN is a probable value.
				 */
				if (!XLogRecPtrIsInvalid(opts.lsn))
				{
					RepOriginId originid;
					char		originname[NAMEDATALEN];
					XLogRecPtr	remote_lsn;

					ReplicationOriginNameForLogicalRep(subid, InvalidOid,
													   originname, sizeof(originname));
					originid = replorigin_by_name(originname, false);
					remote_lsn = replorigin_get_progress(originid, false);

					/* Check the given LSN is at least a future LSN */
					if (!XLogRecPtrIsInvalid(remote_lsn) && opts.lsn < remote_lsn)
						ereport(ERROR,
								(errcode(ERRCODE_INVALID_PARAMETER_VALUE),
								 errmsg("skip WAL location (LSN %X/%X) must be greater than origin LSN %X/%X",
										LSN_FORMAT_ARGS(opts.lsn),
										LSN_FORMAT_ARGS(remote_lsn))));
				}
```

出口四,disable_on_error:订阅参数置真后,任何 apply 错误直接停用订阅(`worker.c`),重启循环换成显式停机,适合「事故比延迟更贵」的场景。

先区分等待、缺行、来源差异和会使事务失败的错误。

```mermaid
flowchart TB
    HIT["apply 撞上冲突"] --> WHAT{"事实类型"}
    WHAT -- "行锁等待" --> W1["等待本地事务结束<br/>pg_stat_activity: transactionid<br/>无需处置"]
    WHAT -- "缺行" --> W2["跳过该行，核对两端数据"]
    WHAT -- "来源差异" --> W5["继续尝试 DML，核对覆盖风险"]
    WHAT -- "唯一键三型" --> W3["ERROR,事务回滚<br/>worker 重启循环"]
    WHAT -- "DDL 相撞" --> W4["ERROR:关系不存在/<br/>缺列/无 replica identity"]
    W3 --> H1{"人工处置"}
    H1 -- "改本地数据" --> H1a["删改冲突行,重放自愈"]
    H1 -- "跳过该事务" --> H2["ALTER SUBSCRIPTION SKIP<br/>LSN 取自 ERROR CONTEXT<br/>的 finished at"]
    H1 -- "止损优先" --> H3["disable_on_error = true<br/>循环换成停机"]
    H2 --> H4["subskiplsn 落目录<br/>BEGIN 时比对 finish LSN<br/>跳过成功即清"]
    W4 --> H5["建回表/补列/恢复 RI<br/>无自动愈合"]
```

## 8. 速查表:冲突类型 × 判定源码 × 计数列 × 处置

| 冲突类型 | 判定源码 | 计数列 | 处置 |
| --- | --- | --- | --- |
| insert_exists | `execReplication.c:ExecSimpleRelationInsert`(先插后查)→ `execReplication.c:CheckAndReportConflict`(ERROR) | confl_insert_exists | 中断进重启循环;改本地行或 SKIP(§7) |
| update_exists | `execReplication.c:ExecSimpleRelationUpdate` → 同上 | confl_update_exists | 同上 |
| multiple_unique_conflicts | `CheckAndReportConflict`(撞多个仲裁索引时升级) | confl_multiple_unique_conflicts | 同上 |
| update_origin_differs | `worker.c`(找到行,origin 不同) | confl_update_origin_differs | LOG 后尝试更新，核查本地写入来源 |
| update_missing | `worker.c`(找不到行,跳过) | confl_update_missing | LOG 跳过;查订阅端本地写入源 |
| delete_origin_differs | `worker.c` | confl_delete_origin_differs | LOG 后照常删除 |
| delete_missing | `worker.c` | confl_delete_missing | LOG 跳过 |

非冲突类事故对照(都不进 confl 列):

| 现象 | 源码落点 | 记在哪 | 处置 |
| --- | --- | --- | --- |
| 本地 DROP 订阅表 | `relation.c` | apply_error_count | 建回表或摘出 publication |
| 列缺失/不兼容生成列 | `relation.c` | apply_error_count | 对齐 schema,无自动愈合 |
| 无 replica identity 可更新 | `worker.c` | apply_error_count | ALTER TABLE 设置 replica identity |
| 行过滤/列清单不被 RI 覆盖 | `execReplication.c:CheckCmdReplicaIdentity` | apply_error_count | 对齐发布定义或 RI |
| 行锁等待 | `execReplication.c:RelationFindReplTupleByIndexExt` | 无账 | 无需处置 |
| CONCURRENTLY 换掉找行索引 | `worker.c` | 无账 | 观察找行成本 |

日志解读两条:`conflict=` 后的类型名对上表;DETAIL 的键信息分四段——冲突键值、existing local row、remote row、replica identity 旧值,缺哪段通常是权限(§2 的静默规则)而不是没有。

统计入口:`pg_stat_subscription_stats` 的七列 confl_* 与 apply_error_count 分开看,前者记「撞上过」,后者记「中断过」;一次唯一键事故两边都有,一次 DDL 事故只有后者。

## 9. 下一篇

七类判例走完,回到全库视角:这些遭遇全部发生在[逻辑复制：一条 UPDATE 的全库之旅](./postgresql-logical-replication-one-update-tour/index.html)的第七站(apply)上——那篇从 WAL 一路走到 apply,把这七个判例放回七站地图里看,链路就完整了;它的闸 5(约束)留下的展开,正是本文这七节。

相关阅读:七类冲突的类型表与「记账不仲裁」的定性在主线章[订阅端 apply 与 DDL 同步：远端事务怎么在本地重放](./learning-path/23-subscription-apply-and-ddl-sync.md) §11。

apply 执行环境与 REPLICA IDENTITY FULL 的找行退化在[Apply Worker：与客户端执行差在哪](../../L14-replication-logical/postgresql-apply-vs-client-dml/index.html)。

初值阶段的冲突相遇见[表同步：DDL 在哪一步执行](./postgresql-tablesync-ddl-timing/index.html);行锁等待点挂的 xmax 机械在[行锁：4 种锁模式与 MultiXact](../../L05-access-transam/postgresql-row-lock-deep-dive/index.html)。
