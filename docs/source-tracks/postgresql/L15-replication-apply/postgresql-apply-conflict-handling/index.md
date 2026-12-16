---
description: "复制流 DML 与订阅端本地 DML/DDL 相撞,上游没有冲突解决系统:执行器就是冲突现场。拆 REL_18_7 七类冲突的发现点与三层处置——唯一键 ERROR 中断复制、行不符 LOG+跳过、行锁等待只是暂态;以及 relmap 重建、replica identity 前置、SKIP 出口与两套计数账。"
tldr: "七类冲突,三层处置:唯一键冲突 ERROR 打断事务走重启循环;行找不到/origin 不同 LOG+跳过+计数,复制继续;行锁等待是暂态不是冲突。本地 DDL 相撞走 relmap 重建与 missing column,人工出口是 SKIP。"
difficulty: 3
---

# apply 冲突：七类遭遇与三层处置

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,拆 REL_18_7 逻辑复制 apply 与订阅端本地 DML/DDL 冲突的发现点与处置分层,结合 conflict.c、worker.c 与执行器源码 | 2026-12-16 |

> 订阅端日志里,有的冲突只是一条 LOG,复制照跑;有的直接把 apply worker 打死,重启循环到天亮。为什么同样是冲突,处置完全不同?本文把「复制流的 DML 撞上订阅端自己的 DML 或 DDL」的全部遭遇按源码对号。前置:
>
> - [订阅端 apply 与 DDL 同步：远端事务怎么在本地重放](./learning-path/23-subscription-apply-and-ddl-sync.md)——七类冲突的类型表与「记账不仲裁」的定性在那篇 §11,本文不重复分类,专讲发现点与处置分层
> - [Apply Worker：与客户端执行差在哪](../../L14-replication-logical/postgresql-apply-vs-client-dml/index.html)——apply 走普通执行器的路径拆解,本文的冲突都发生在那条路径上
> - [锁与一致性：apply 端的接缝](../../L05-access-transam/postgresql-lock-consistency-apply/index.html)——apply 的锁语义与死锁检测,本文 §5 的等待分析用那篇的框架

## 0. 钩子:同样叫「冲突」,处置差着一个量级

先看两种真实日志。第一种,复制还在跑:

```text
LOG:  conflict detected on relation "public.t": conflict=update_missing
DETAIL:  Key (id)=(42) does not exist in the local relation.
```

第二种,复制直接死了:

```text
ERROR:  conflict detected on relation "public.t": conflict=insert_exists
DETAIL:  Key already exists in unique index "t_pkey", modified locally in
         transaction 88234 at 2026-12-16 10:23:41.512+08.
```

第一种,apply worker 记一条日志、跳过这条变更、计数器加一,事务继续;第二种,整个事务回滚、worker 退出、launcher 拉起来重试,同一个事务再撞再死,直到有人处理。**差别不是冲突大小,是冲突的「事实类型」**:第二种撞的是唯一键约束——执行器无法替你决定「插还是不插」,只能失败;第一种只是「行没找到」——跳过不破坏任何约束,log 完继续。

**一句话主旨**:上游没有冲突「解决」系统——apply 走的就是普通执行器,冲突是执行器撞上的**事实**(约束违例、行不存在、行被别的 origin 改过),REL_18_7 把七类事实分成三层处置:**唯一键三层→ERROR 中断复制;行不存在/origin 不同四类→LOG+跳过+计数,复制继续;本地 DML 撞行锁→等待,是暂态不是冲突**。订阅端本地 DDL 的相撞另有一条路径:relmap 重建与 replica identity 前置检查。

**读者起点**:读过主线章 §11 的七类冲突表(类型名、记账列),知道 apply 路径过执行器(apply-vs-client-dml 篇)。不需要读过 conflict.c。

---

## 1. 立场:执行器就是冲突现场

apply 的 INSERT/UPDATE/DELETE 最终落进 `ExecSimpleRelationInsert/Update/Delete`(apply-vs-client-dml 篇拆过这条路径),和你的应用写同一张表用的是同一套执行器机械。这个事实决定了上游冲突处理的总设计:**没有专门的冲突通道,冲突就是执行器运行时撞上的事实**。唯一约束冲突是索引维护时发现的,行不存在是 replica identity 索引扫描没找到的,行锁冲突是表访问方法等待时遇见的——三样东西在普通客户端 DML 里也会发生,apply 只是把它们**分类上报**。

上报的出口只有一个函数:`ReportApplyConflict`(`src/backend/replication/logical/conflict.c:112-130`):

```c
// src/backend/replication/logical/conflict.c:112-130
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
```

三个动作:errdetail 拼出冲突双方的关键值与本行的事务信息;**计数**(`pgstat_report_subscription_conflict`,进 `pg_stat_subscription_stats` 的 `confl_*` 列);然后以**调用方给的 elevel** 发日志。整篇文章的分野就在这个 `elevel` 上——谁在什么发现点传 `ERROR`、谁传 `LOG`,下面按层拆。

---

## 2. 第一层:撞唯一键,ERROR,复制中断

### 2.1 INSERT:先插后查

INSERT 的冲突检测不在插入前做预扫描,而是**先把元组插进去,插索引时撞上唯一键再回头取证**(`src/backend/executor/execReplication.c:675-704`):

```c
// src/backend/executor/execReplication.c:675-704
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

注释把取舍说死了:冲突罕见,为每条 INSERT 先做一次额外索引扫描太贵——**用冲突时的死元组清理成本,换无冲突时的零开销**。所以 INSERT 冲突发生时,堆和索引里已经留下了半截元组,等后续清理。

### 2.2 取证与上报:ERROR 收场

`CheckAndReportConflict` 干两件事:遍历冲突仲裁索引,把撞上的本地行**取出来**(细节见 §4 的锁语义),连同它的事务信息打包上报(`src/backend/executor/execReplication.c:597-628`):

```c
// src/backend/executor/execReplication.c:597-628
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

注意这里的 elevel 是**硬编码的 `ERROR`**——这是七类冲突里唯一写死 ERROR 的地方,同时撞多个唯一索引时升级为 `CT_MULTIPLE_UNIQUE_CONFLICTS` 单独上报。UPDATE 在执行阶段撞上**别的**唯一索引(不是用来找行的那个)走同款路径,类型是 `CT_UPDATE_EXISTS`。这两类加上 INSERT,就是「唯一键三层」。

errcode 也分两轨(`src/backend/replication/logical/conflict.c:168-187`):唯一键三类报 `ERRCODE_UNIQUE_VIOLATION`(23505),四类行不符报 `ERRCODE_T_R_SERIALIZATION_FAILURE`(40001)——后者是 PG17 全 ERROR 时代留下的编码,PG18 降级为 LOG 后保留了原 errcode。

### 2.3 失败后果:回滚、不推进、重启循环

ERROR 抛出后走 `start_apply` 的 catch(`src/backend/replication/logical/worker.c:4546-4561`):

```c
// src/backend/replication/logical/worker.c:4546-4562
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
```

`replorigin_reset` 是这里最要紧的一行:**失败时绝不推进 origin 进度**,否则这个事务不会重发,数据就真丢了。回滚之后 worker 退出、launcher 重新拉起,从头重放这个事务——再撞再死,形成重启循环,直到人工把本地冲突行处理掉、或用 `disableonerr` 让订阅自动停用。

---

## 3. 第二层:行不存在/origin 不同,LOG+跳过,复制继续

UPDATE/DELETE 先用 replica identity 索引找本地行,处置在「找到/没找到」两个分支上(`src/backend/replication/logical/worker.c:2703-2761`):

```c
// src/backend/replication/logical/worker.c:2703-2761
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

两个分支的处置都值得逐字看:

**找到行,但 origin 不同** → 记 `CT_UPDATE_ORIGIN_DIFFERS`(LOG),**然后照常执行更新**。这是全篇最反直觉的一处:「冲突」被记录了,但没有任何仲裁——谁后到谁覆盖,顺序就是 apply 顺序,复制流的写入顺序即发布端提交顺序(保序机制见[锁与一致性：apply 端的接缝](../../L05-access-transam/postgresql-lock-consistency-apply/index.html))。

origin 信息来自本地行 xmin 的 commit timestamp,**前提是 `track_commit_timestamp` 开着**——关掉就判不了 origin,连 LOG 都没有(`src/backend/replication/logical/conflict.c:74-84`):

```c
// src/backend/replication/logical/conflict.c:73-84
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
```

**行不存在** → 记 `CT_UPDATE_MISSING`(LOG),注释明说 "Do nothing except for emitting a log message"——**直接返回,连执行都不执行**。订阅端本地 DML 删掉了这行、TRUNCATE 清了表,发布端的 UPDATE 到这里就静默跳过。DELETE 的分支形状完全一样:找到且 origin 不同 → LOG 照删(`worker.c:2902`);没找到 → LOG 跳过(`src/backend/replication/logical/worker.c:2913-2921`):

```c
// src/backend/replication/logical/worker.c:2913-2921
	else
	{
		/*
		 * The tuple to be deleted could not be found.  Do nothing except for
		 * emitting a log message.
		 */
		ReportApplyConflict(estate, relinfo, LOG, CT_DELETE_MISSING,
							remoteslot, NULL, list_make1(&conflicttuple));
	}
```

分区表路径多了两处同款上报:更新经路由落到别的分区后找不到行/origin 不同,在分区上记 `CT_UPDATE_MISSING`/`CT_UPDATE_ORIGIN_DIFFERS`(`worker.c:3124`、`worker.c:3148`),语义与普通路径一致,只是冲突记在**实际落行的分区**名下。

所以「四类行不符」的处置总结成一句:**LOG 一条、计数加一、复制继续**——丢失的是这一条变更的应用,不是复制的连续性。

---

## 4. 记账与人工出口:两套账的边界

### 4.1 计数:七类各一列,但只记 LOG 到达的

`ReportApplyConflict` 里的 `pgstat_report_subscription_conflict` 按冲突类型计数,`pg_stat_subscription_stats` 视图每类一列(`confl_insert_exists`、`confl_update_missing`……),查询入口在 `src/backend/catalog/system_views.sql:1384-1399`。

**两套账的边界**在这步看清:唯一键三类虽然也走 `ReportApplyConflict`(§2.2),但它们以 ERROR 收场——事务回滚、worker 退出。冲突列数的是「上报过的冲突」,而唯一键冲突造成的**中断**另算在订阅错误的账里(`pgstat_report_subscription_error`,worker.c 重启路径上),订阅端还有 `apply_error_count`。所以「conflict 计数高」和「apply worker 反复重启」是两个不同的观察信号,别混用。

### 4.2 人工出口:ALTER SUBSCRIPTION SKIP

唯一键冲突卡死复制后,人工处置的现成出口是 `ALTER SUBSCRIPTION ... SKIP (lsn = '<事务结束 LSN>')`:订阅目录里存下目标 LSN(`subskiplsn`,重置入口在 `src/backend/commands/subscriptioncmds.c:1579-1580`),worker 把它装进内存并整事务跳过(`src/backend/replication/logical/worker.c:316-331`):

```c
// src/backend/replication/logical/worker.c:315-331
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

三个工程细节都在注释里:跳过是**事务粒度**的(一旦开始跳就跳完整个事务,中途改设置不打断);`subskiplsn` 在成功跳过**或**应用了任何非空事务后被清掉(防止写错 LSN 后永远空等);**并行 apply 下跳不了流式事务**——finish LSN 要到收尾才知道,所以设置了 skip 的订阅暂时不起并行 worker。跳过的入口检查就是各 apply handler 开头的 `is_skipping_changes()`(INSERT 的在 `worker.c:2421`)。

---

## 5. 第三层:与订阅端本地 DML 的相遇,等待不是冲突

前两层是「事实冲突」;第三层根本不产生冲突记录——apply 的 UPDATE/DELETE 按索引找本地行时,撞上本地未提交事务锁着的行,**等**。搜索在脏快照语义下做,发现行被锁就等锁持有事务结束再重试(`src/backend/executor/execReplication.c:242-256`):

```c
// src/backend/executor/execReplication.c:242-257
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
```

`XactLockTableWait` 挂在事务锁上——就是行锁篇拆的那套 xmax 等待机械;找到行后以 `LockTupleExclusive` 锁定再执行。这条等待边有两层后果:

- **暂态**:本地事务提交/回滚,apply 继续走,什么账都不记。你在 `pg_stat_activity` 看到的是 `wait_event_type='Lock'`、`wait_event='transactionid'`,这是健康的。
- **成环即事故**:等待的本地事务如果反过来在等 apply 持有的东西(订阅端唯一键、或并行 apply 的 stream/xact 锁),环闭合,`DeadLockCheck` 在 `deadlock_timeout` 后踢掉一员——apply worker 被踢就走 §2.3 的重启循环,本地会话被踢就收到 deadlock detected。等待图的可见性(哪些等待进了 lmgr)与并行 apply 的两把会话锁,在[锁与一致性：apply 端的接缝](../../L05-access-transam/postgresql-lock-consistency-apply/index.html)与[并行 Apply：lock_stream 死锁防护](../../L14-replication-logical/postgresql-apply-parallel-lock-stream/index.html)拆过,不重复。

一句话钉住:**本地 DML 与 apply 的行级相遇是等待(暂态),成环才是冲突(重启循环);判断依据不是冲突日志,是等待图**。

---

## 6. 与订阅端本地 DDL 的相遇:relmap 重建与前置检查

DDL 面的冲突走的是另一条机械:**关系缓存失效 → 映射重建**。apply 每次开本地表都经过 `logicalrep_rel_open`,它会先探测本地 DDL 是否动过自己的映射(`src/backend/replication/logical/relation.c:378-392`):

```c
// src/backend/replication/logical/relation.c:378-392
	if (entry->localrelvalid)
	{
		entry->localrel = try_table_open(entry->localreloid, lockmode);
		if (!entry->localrel)
		{
			/* Table was renamed or dropped. */
			entry->localrelvalid = false;
		}
		else if (!entry->localrelvalid)
		{
			/* Note we release the no-longer-useful lock here. */
			table_close(entry->localrel, lockmode);
			entry->localrel = NULL;
		}
	}
```

判定失效(表被改名/删除,或列结构变化触发的失效消息)后,按**名字**重建:重新找 OID、重开表、重建列映射(`src/backend/replication/logical/relation.c:398-423`):

```c
// src/backend/replication/logical/relation.c:398-423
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

订阅端本地 DDL 的三种结局都在这段机械里:

1. **DROP 掉了订阅表** → 按名字找不到 → `logical replication target relation ... does not exist`,ERROR,apply 走 §2.3 的重启循环——而且永不自愈,除非把表建回来或从 publication 摘掉。
2. **ALTER TABLE 改了列**(加列/删列/改类型) → 表还在,列映射重建;发布端 RELATION 消息带着新 schema 到达后,本地缺列就报 `missing replicated column`(表同步篇引过同一个报错函数 `relation.c:254-268`)——schema 漂移不会自动愈合,与稳态 apply 一致。
3. **改名但没删** → 按旧名字找不到就报错;按**远端名字**能对上就重建成功。注意重建是按 `remoterel.nspname/relname` 走的——订阅端把表改名成发布端名字以外的任何东西,都会掉进结局 1。

**replica identity 前置检查**是 DDL 相撞的另一种形态:UPDATE/DELETE 开工前,执行器先核对表当前的 replica identity 是否还支撑这条复制操作——发布端的行过滤列、列清单、生成列都要被它覆盖(`src/backend/executor/execReplication.c:889-903`):

```c
// src/backend/executor/execReplication.c:882-905
	if (cmd == CMD_UPDATE && !pubdesc.rf_valid_for_update)
		ereport(ERROR,
				(errcode(ERRCODE_INVALID_COLUMN_REFERENCE),
				 errmsg("cannot update table \"%s\"",
						RelationGetRelationName(rel)),
				 errdetail("Column used in the publication WHERE expression is not part of the replica identity.")));
	else if (cmd == CMD_UPDATE && !pubdesc.cols_valid_for_update)
		ereport(ERROR,
				(errcode(ERRCODE_INVALID_COLUMN_REFERENCE),
				 errmsg("cannot update table \"%s\"",
						RelationGetRelationName(rel)),
				 errdetail("Column list used by the publication does not cover the replica identity.")));
	else if (cmd == CMD_UPDATE && !pubdesc.gencols_valid_for_update)
		ereport(ERROR,
				(errcode(ERRCODE_INVALID_COLUMN_REFERENCE),
				 errmsg("cannot update table \"%s\"",
						RelationGetRelationName(rel)),
				 errdetail("Replica identity must not contain unpublished generated columns.")));
	else if (cmd == CMD_DELETE && !pubdesc.rf_valid_for_delete)
		ereport(ERROR,
				(errcode(ERRCODE_INVALID_COLUMN_REFERENCE),
				 errmsg("cannot delete from table \"%s\"",
						RelationGetRelationName(rel)),
				 errdetail("Column used in the publication WHERE expression is not part of the replica identity.")));
```

本地 `ALTER TABLE ... REPLICA IDENTITY NOTHING` 会让这条链在上游解码阶段就断;本地改索引、删唯一索引则在这段前置检查或索引扫描处暴露。

还有一个**静默面**,藏在一段断言注释里(`src/backend/replication/logical/worker.c:2966-2976`):

```c
// src/backend/replication/logical/worker.c:2966-2976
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
```

`DROP INDEX CONCURRENTLY`/`REINDEX CONCURRENTLY` 不与 apply 的 `RowExclusiveLock` 冲突——它们能在 apply 无感的情况下把 replica identity 索引标记为无效,映射重建时就会**换一个索引**(可能退回主键,甚至退化到顺序扫描)。行仍能找到,处置不变,但 apply 的找行成本悄悄变了。本地 DDL 对 apply 的影响,不总是报错,还有这种「无日志的性能降级」。

至于 DDL 的锁面(订阅端 `ALTER TABLE` 的 AE 与 apply 的 RX 互堵),那是矩阵与队头阻塞的领域,锁层级篇 §5.1 与表同步篇 §4.2 都拆过,一句话带过:**堵是暂态,等 DDL 完成 apply 继续;apply 的长事务反堵 DDL 也同理**。

---

## 7. 排查手册:七类遭遇一张表

| 冲突类型 | 发现点 | elevel | errcode | 复制是否继续 | 计数 |
| --- | --- | --- | --- | --- | --- |
| insert_exists | 插索引撞唯一键(§2.1) | ERROR | 23505 | 否,重启循环 | confl_insert_exists |
| update_exists | 更新撞别的唯一索引 | ERROR | 23505 | 否,重启循环 | confl_update_exists |
| multiple_unique_conflicts | 同时撞多个唯一索引 | ERROR | 23505 | 否,重启循环 | confl_multiple_unique_conflicts |
| update_origin_differs | 找到行,origin 不同(§3) | LOG | 40001 | 是,照常覆盖 | confl_update_origin_differs |
| update_missing | 找不到行 | LOG | 40001 | 是,跳过该条 | confl_update_missing |
| delete_origin_differs | 找到行,origin 不同 | LOG | 40001 | 是,照常删除 | confl_delete_origin_differs |
| delete_missing | 找不到行 | LOG | 40001 | 是,跳过该条 | confl_delete_missing |

非冲突类事故对照:本地 DROP 订阅表 → `target relation does not exist`(ERROR 循环,§6);schema 漂移 → `missing replicated column`(ERROR 循环);replica identity 不支撑 → `cannot update/delete table`(ERROR);行锁等待 → 无日志,看 `pg_stat_activity` 的 `transactionid` 等待(§5)。

日志解读两条:`conflict=` 后的类型名对应上表;DETAIL 里的关键信息是本行的**事务号、origin 名与提交时间**(`Key already exists ... modified by origin "xxx" in transaction %u at %s`)——origin 名能直接指认「这行是被哪个订阅/哪个节点写入的」,多级复制排障时是第一线索。统计入口 `pg_stat_subscription_stats` 的 `confl_*` 列与订阅错误计数分开看(§4.1 的两套账)。

处置速查:唯一键卡死 → 本地删/改冲突行,或 `ALTER SUBSCRIPTION ... SKIP (lsn=...)` 跳过该事务(注意 §4.2 的并行限制);missing 类噪音多 → 查订阅端是否有本地写入/TRUNCATE,根治办法是约束写入权而不是改复制参数;schema 漂移 → 对齐结构,无自动愈合。

---

## 8. 核心机制总结

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| 冲突上报的统一出口 | `ReportApplyConflict`:errdetail + 计数 + 调用方 elevel | `conflict.c:112-130` |
| elevel 谁定 | 唯一键三类硬编码 ERROR(§2.2);行不符四类调用方传 LOG | `execReplication.c:626`、`worker.c:2729/2759/2902/2919` |
| INSERT 冲突怎么发现 | 先插后查:插索引撞唯一键再回头取证 | `execReplication.c:675-704` |
| 撞多个唯一索引 | 升级 `multiple_unique_conflicts` 单独上报 | `execReplication.c:627` |
| ERROR 后复制为什么不丢数据 | `replorigin_reset` 不推进进度,事务会重发 | `worker.c:4546-4561` |
| 行找不到怎么处置 | LOG + 跳过 + 计数,注释 "Do nothing except log" | `worker.c:2755-2761`、`2913-2921` |
| origin 判定怎么来的 | 本行 xmin 的 commit timestamp,依赖 `track_commit_timestamp` | `conflict.c:74-84` |
| origin 不同谁赢 | 无仲裁,照常执行,后到覆盖 | `worker.c:2729-2746` |
| 分区路径的差异 | 两处额外上报,记在实际落行的分区名下 | `worker.c:3124`、`3148` |
| 人工跳过的机制 | `subskiplsn` → `skip_xact_finish_lsn`,事务粒度,成功即清 | `worker.c:316-331` |
| 与本地 DML 相撞 | 行锁等待(XactLockTableWait+重试),暂态;成环才死锁 | `execReplication.c:242-256` |
| 与本地 DDL 相撞 | relcache 失效 → 按名重建;DROP→ERROR,改列→missing column | `relation.c:378-392`、`398-423` |
| 静默降级 | DROP/REINDEX CONCURRENTLY 可无感换掉找行索引 | `worker.c:2966-2973` |
| errcode 双轨 | 唯一键 23505,行不符 40001(PG17 时代遗留) | `conflict.c:168-187` |

---

## 9. 结尾:带走的产物与下一篇

带走三样:**一张七类遭遇表**(§7,elevel/errcode/是否继续/计数四列对齐,拿日志直接查);**一句立场**——上游没有冲突解决系统,冲突是执行器事实,处置按事实分层(ERROR 中断/LOG 跳过/锁等待);**一条分界线**——本地 DML 的行级相遇是等待(暂态),本地 DDL 的相遇是重建(报错或降级),两者都不产生「冲突」日志,别拿 confl_* 计数判断它们。

顺着读:七类冲突的类型定义与「记账不仲裁」的定性在主线章[订阅端 apply 与 DDL 同步：远端事务怎么在本地重放](./learning-path/23-subscription-apply-and-ddl-sync.md) §11;apply 执行环境为什么与客户端不同(replica 闸门、触发器、跳过的 FK)与 REPLICA IDENTITY FULL 退化顺序扫描的找行逻辑在[Apply Worker：与客户端执行差在哪](../../L14-replication-logical/postgresql-apply-vs-client-dml/index.html);等待与死锁的等待图机制在[锁与一致性：apply 端的接缝](../../L05-access-transam/postgresql-lock-consistency-apply/index.html)与[并行 Apply：lock_stream 死锁防护](../../L14-replication-logical/postgresql-apply-parallel-lock-stream/index.html);行锁等待点挂的那套 xmax 机械在[行锁：4 种锁模式与 MultiXact](../../L05-access-transam/postgresql-row-lock-deep-dive/index.html);应用侧怎么追平 schema,见[订阅端 apply 与 DDL 同步：远端事务怎么在本地重放](./learning-path/23-subscription-apply-and-ddl-sync.md)的 DDL 同步各节。
