---
description: "客户端执行一条 INSERT 要过词法、语义、计划器十几道关卡,订阅端 apply 收到的却是协议字节流里的成品元组。本文按 REL_18_7 源码逐函数对照两条路径,并回答:靠触发器在 DML 里执行的 DDL,订阅端会不会跟着执行。"
tldr: "协议里没有 SQL:apply 跳过 parse/rewrite/plan,权限换成订阅身份,RLS 直接拒绝,语句级触发器与 FK 检查不发生;行触发器、CHECK、唯一索引照样执行,但先过 replica 角色这道启用闸门。"
difficulty: 3
---

# Apply Worker：与客户端执行差在哪

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,逐函数对照两条执行路径并分析 DML 触发 DDL 在订阅端的行为,结合 PostgreSQL 18.7(REL_18_7)源码 | 2026-12-09 |
| growdu | 2026-12-24 复查升级至深稿基准：新增两条写入路径对照、权限身份切换、触发器语义分支三张图,超长段全部拆分过 AIF-03,收尾补差异速查表并按系列位次接到行身份篇,锚点按 REL_18_7 重核,并修正两处小节指针 | 2026-12-24 |

> 本文是「PostgreSQL 逻辑复制系列」的 apply 执行模型专题。配套源码版本:PostgreSQL 18.7(REL_18_7,本机 `/work/ai/cwork/postgres-rel18_7`,commit `f5c41f6681c`)。同系列相关前文:
>
> - [postgresql逻辑复制(DML)](./postgresql逻辑复制-DML/index.html)——一条 DML 从 WAL 到订阅端落库的完整复制链路,本文只取其中「订阅端落库」一小段做纵深
> - [Worker 模型](./postgresql-logical-replication-worker-model/index.html)——apply worker / tablesync worker / parallel apply worker 的分工
> - [DDL 同步落定后 apply worker 如何接续 DML](./postgresql-logical-replication-ddl-trigger-apply-worker/index.html)——扩展了 DDL 复制之后,本文第 6 节讨论的「原生不做的事」该怎么补

## 0. 先立问题:同一句 UPDATE,两种执行

上一篇[进程模型三坐标](./postgresql-subscriber-process-model/index.html)把 apply worker 当进程看完了——它不是 backend,却开着事务、改着表。进程看完,接下来看它里面跑的一次写入;本文按 REL_18_7 源码逐函数对照这两条路径,先看两个真实现象。

同一句 `UPDATE t SET v = v + 1 WHERE id = 42`,客户端会话敲进 psql 是一种执行法,apply worker 从协议字节流里取出来装回表里是另一种执行法。差在哪？

同一个表,发布端和订阅端都建了 BEFORE INSERT 触发器,函数体里 `EXECUTE 'CREATE TABLE ...'` 自动建表。发布端插入一行,触发器开火,新表建出来了;订阅端 apply 把这行也接过去了——但触发器**一次都没跑**,新表也没建。

把触发器改成 `ENABLE ALWAYS`,订阅端触发器开始跑、DDL 也执行了,坑换了一个:函数里没写 schema 限定的表名在 apply worker 里直接报 `no schema has been selected to create in`,事务回滚,worker 重启,再报,再回滚,订阅卡死在同一个 LSN 上。

两个现象不是玄学,是同一个事实的两面:**订阅端 apply 一条 DML,和客户端执行一条 DML,走的是两条从入口到出口都不同的代码路径**。「触发器会不会跑」只是这条差异带里的一格。

**一句话主旨**:客户端的 INSERT 是「语句进来,系统把它变成行」;订阅端的 apply 是「行进来,系统把它装回去」——所有依赖「语句过程」的东西(解析、重写、计划、权限主体、语句级触发器、外键触发器)在 apply 路径上天然缺位。

反过来,只依赖「行和约束」的东西(行级触发器、CHECK、唯一索引、分区路由)照样发生,但都要先过 `session_replication_role = replica` 这道启用闸门。

**读者起点**:你知道逻辑复制的发布/订阅模型、apply worker 的存在、行级触发器怎么写。不需要读过本系列前面的解码篇。**读完你能拿到**:两条路径的逐函数对照表、一张「DML 触发 DDL 在订阅端会不会发生」的判定矩阵、以及想让订阅端 DDL 跟着 DML 走的部署清单。

---

## 1. 差别的根源:复制协议里没有 SQL

一切差异都从这里出发:发布端发给订阅端的不是 `INSERT INTO t VALUES (...)` 这样的文本,而是已经「消化完毕」的成品元组。pgoutput 组装的 INSERT 消息长这样:

```c
// src/backend/replication/logical/proto.c:403-420
logicalrep_write_insert(StringInfo out, TransactionId xid, Relation rel,
						TupleTableSlot *newslot, bool binary,
						Bitmapset *columns,
						PublishGencolsType include_gencols_type)
{
	pq_sendbyte(out, LOGICAL_REP_MSG_INSERT);

	/* transaction ID (if not valid, we're not streaming) */
	if (TransactionIdIsValid(xid))
		pq_sendint32(out, xid);

	/* use Oid as relation identifier */
	pq_sendint32(out, RelationGetRelid(rel));

	pq_sendbyte(out, 'N');		/* new tuple follows */
	logicalrep_write_tuple(out, rel, newslot, binary, columns,
						   include_gencols_type);
}
```

消息里只有三样东西:消息类型、关系 OID、一行按列排的值(`logicalrep_write_tuple()` 在 `src/backend/replication/logical/proto.c:logicalrep_write_tuple` 负责把每个值经类型输出函数变成文本,或按 `binary` 选项直接发二进制)。没有 SQL 文本,没有表达式,没有执行计划。

订阅端拿到 RELATION 消息后,靠「远端 OID → 本地表」的映射打开表。这个映射有个值得记住的细节:缓存条目按**远端 OID** 键控,但本地关系是按**名字**找的——`logicalrep_rel_open()`(`src/backend/replication/logical/relation.c:logicalrep_rel_open`)在映射失效重建时走的是 `RangeVarGetRelid`:

```c
// src/backend/replication/logical/relation.c:414-422
		/* Try to find and lock the relation by name. */
		relid = RangeVarGetRelid(makeRangeVar(remoterel->nspname,
											  remoterel->relname, -1),
								 lockmode, true);
		if (!OidIsValid(relid))
			ereport(ERROR,
					(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
					 errmsg("logical replication target relation \"%s.%s\" does not exist",
							remoterel->nspname, remoterel->relname)));
```

按名字、不按 OID,意味着订阅端自己新建的对象不需要和发布端 OID 对齐——这一点是第 6 节「触发器建表」场景能成立的前提。同样按名字对齐的还有列:attrmap 逐列用 `logicalrep_rel_att_by_name()` 匹配(`src/backend/replication/logical/relation.c:logicalrep_rel_open`),所以两边列名一致才是硬约束。

元组到达订阅端后,每个列值要用**本地**列的类型输入函数重新反序列化(`slot_store_data()`,`src/backend/replication/logical/worker.c:slot_store_data`),文本格式走 typinput:

```c
// src/backend/replication/logical/worker.c:826-836
			if (tupleData->colstatus[remoteattnum] == LOGICALREP_COLUMN_TEXT)
			{
				Oid			typinput;
				Oid			typioparam;

				getTypeInputInfo(att->atttypid, &typinput, &typioparam);
				slot->tts_values[i] =
					OidInputFunctionCall(typinput, colvalue->data,
										 typioparam, att->atttypmod);
				slot->tts_isnull[i] = false;
			}
```

这里有一层常被忽略的含义:**类型输入函数是订阅端唯一一条「自动执行的用户代码」**。如果某列是自定义基础类型,它的 typinput、以及 domain 的检查逻辑,会在每行 apply 时跑在订阅端——哪怕没有任何触发器。

没有语句,就没有语句的一生。下面先把客户端那条「语句的一生」摆出来做参照系。

---

## 2. 参照系:客户端 INSERT 走的路

客户端发来的 `INSERT` 在一个普通 backend 里走完整的 SQL 生命周期。入口是 `exec_simple_query()`(`exec_simple_query()`),词法语法解析由 `pg_parse_query()` 完成(`src/backend/tcop/postgres.c:exec_simple_query`),然后是分析与重写、计划两步:

```c
// src/backend/tcop/postgres.c:1187-1194
		else
			oldcontext = MemoryContextSwitchTo(MessageContext);

		querytree_list = pg_analyze_and_rewrite_fixedparams(parsetree, query_string,
															NULL, 0, NULL);

		plantree_list = pg_plan_queries(querytree_list, query_string,
										CURSOR_OPT_PARALLEL_OK, NULL);
```

对应四道工序,每道都可能改写你这条语句的语义:

1. **解析**:文法归约成 `InsertStmt`,此时还只有表名和表达式文本;
2. **分析**: `transformInsertStmt()`(`src/backend/parser/analyze.c:transformInsertStmt`)把名字解析成 OID、把 `DEFAULT` 用 `build_column_default()`(`src/backend/rewrite/rewriteHandler.c:build_column_default`)变成求值表达式,范围表、目标列定型;
3. **重写**:规则系统展开视图与规则——订阅端没有这一步,是第 5 节表格里「rules 不发生」的来源;
4. **计划**:`standard_planner()`(`src/backend/optimizer/plan/planner.c:standard_planner`)产出 ModifyTable 计划,决定分区裁剪、ON CONFLICT 的仲裁索引、JIT 与否。

执行期,`ExecutorStart` 先做权限检查(`ExecCheckPermissions()`,`src/backend/executor/execMain.c:ExecCheckPermissions`,主体是当前会话用户),然后 `ExecModifyTable` 在第一次被调用时点火语句级 BEFORE 触发器(`src/backend/executor/nodeModifyTable.c:ExecModifyTable`)。

逐行关卡在 `ExecInsert()`(`ExecInsert()`):分区路由(`ExecPrepareTupleRouting`,`src/backend/executor/nodeModifyTable.c:ExecPrepareTupleRouting`)、行级 BEFORE 触发器(`ExecInsert()`)、RLS 与视图的 WITH CHECK(`src/backend/executor/nodeModifyTable.c:ExecInsert`)、约束:

```c
// src/backend/executor/nodeModifyTable.c:1088-1095
		if (resultRelInfo->ri_WithCheckOptions != NIL)
			ExecWithCheckOptions(wco_kind, resultRelInfo, slot, estate);

		/*
		 * Check the constraints of the tuple.
		 */
		if (resultRelationDesc->rd_att->constr)
			ExecConstraints(resultRelInfo, slot, estate);
```

再往后是索引插入(ON CONFLICT 时是投机插入,`ExecInsert()`)、行级 AFTER 触发器(`ExecInsert()`)入队,语句收尾由 `fireASTriggers()`(`src/backend/executor/nodeModifyTable.c:fireASTriggers`)统一执行,最后还有 RETURNING(`src/backend/executor/nodeModifyTable.c:ExecInsert`)。

这条路径的关键性质,是和订阅端对照时要逐项看的:**有语句文本、有计划、有当前用户、有语句边界、FK 由触发器实时检查、每个表达式都在本会话求值**。两条路径摆在一起,apply 侧缺的那几格一眼可见:

```mermaid
flowchart LR
    subgraph CL["客户端 backend:语句的一生"]
        direction TB
        A1["exec_simple_query<br/>解析 + 分析 + 重写"] --> A2["standard_planner<br/>产出 ModifyTable 计划"]
        A2 --> A3["ExecModifyTable<br/>先点火语句级 BEFORE 触发器"]
        A3 --> A4["ExecInsert 逐行关卡<br/>BR 行级触发器 · RLS/WCO · 约束"]
        A4 --> A5["ExecutorFinish<br/>AS 触发器 + AFTER 行触发器统一执行"]
    end
    subgraph AW["apply worker:元组的装回"]
        direction TB
        B1["apply_dispatch<br/>按消息类型分发"] --> B2["logicalrep_rel_open<br/>远端 OID → 按名字开表"]
        B2 --> B3["SwitchToUntrustedUser<br/>切到表 owner"]
        B3 --> B4["ExecSimpleRelationInsert<br/>BR 行级触发器 · 约束 · 唯一索引"]
        B4 --> B5["每条变更结束<br/>立即清 AFTER 触发器队列"]
    end
```

图里没有画 RETURNING、投机插入与 FK 触发器——它们在 apply 路径上是整段缺位,不是换了个位置,第 5 节的差别清单逐项给依据。

---

## 3. 订阅端:apply worker 的运行环境先决定一半行为

apply worker 是一个 background worker,不是 psql 连进来的 backend。它初始化时钉死的两个会话级设置,几乎决定了第 6 节所有答案:

```c
// src/backend/replication/logical/worker.c:4701-4714
	/* Run as replica session replication role. */
	SetConfigOption("session_replication_role", "replica",
					PGC_SUSET, PGC_S_OVERRIDE);

	/* Connect to our database. */
	BackgroundWorkerInitializeConnectionByOid(MyLogicalRepWorker->dbid,
											  MyLogicalRepWorker->userid,
											  0);

	/*
	 * Set always-secure search path, so malicious users can't redirect user
	 * code (e.g. pg_index.indexprs).
	 */
	SetConfigOption("search_path", "", PGC_SUSET, PGC_S_OVERRIDE);
```

三行三个坑,先各说一句:

- **`session_replication_role = replica`**:触发器和规则按「复制会话」的规则过滤,普通 `ENABLED` 触发器不开火,外键检查整体跳过(依据见 6.2 节);
- **连接身份是订阅的 owner**(`MyLogicalRepWorker->userid`),不是某个客户端用户;
- **`search_path` 置空**:官方注释写得很直白——防恶意用户代码被重定向。pg_catalog 仍隐式在最前,但 `public` 等业务 schema 不在路径里,任何在 apply 期间执行的不带 schema 限定的 SQL 都会摔在这上面。

`synchronous_commit` 也在 `ApplyWorkerMain()`(`src/backend/replication/logical/worker.c:ApplyWorkerMain`)里按订阅参数覆写(`src/backend/replication/logical/worker.c:InitializeLogRepWorker`)。

主循环是 `LogicalRepApplyLoop()`(`src/backend/replication/logical/worker.c:LogicalRepApplyLoop`),每条协议消息经 `apply_dispatch()`(`src/backend/replication/logical/worker.c:apply_dispatch`)按类型分发。

### 3.1 事务骨架:BEGIN/COMMIT 消息对齐,每个变更是一个「步」

`apply_handle_begin()`(`src/backend/replication/logical/worker.c:apply_handle_begin`)只记录 final LSN,并不开事务;真正的事务在第一条变更到来时由 `begin_replication_step()` 惰性拉起:

```c
// src/backend/replication/logical/worker.c:499-513
static void
begin_replication_step(void)
{
	SetCurrentStatementStartTimestamp();

	if (!IsTransactionState())
	{
		StartTransactionCommand();
		maybe_reread_subscription();
	}

	PushActiveSnapshot(GetTransactionSnapshot());

	MemoryContextSwitchTo(ApplyMessageContext);
}
```

每条变更处理完,`end_replication_step()`(`src/backend/replication/logical/worker.c:end_replication_step`)做一次 `CommandCounterIncrement()`——**一条远端语句的所有行,在订阅端是逐行、逐 command id 地落库的**。

整个复制事务在收到 COMMIT 消息后由 `apply_handle_commit_internal()`(`apply_handle_commit_internal()`)一次提交(`apply_handle_commit_internal()` 的 `CommitTransactionCommand()`),然后 `store_flush_position()`(`src/backend/replication/logical/worker.c:apply_handle_commit_internal`)记录可反馈的落盘位置。

延迟约束触发器也在这里的提交路径被统一点火(`src/backend/access/transam/xact.c:CommitTransaction` 的 `AfterTriggerEndXact(true)`)。

所以事务语义对齐的是**远端事务**,不是远端语句:发布端一条 `INSERT ... SELECT 1000 行` 是一个语句,订阅端是 1000 次独立的落库步,共享一个事务。外部观察者(另一个会话)两边看到的可见性粒度也不同——订阅端整个远端事务提交前,一行都不可见。

---

## 4. 订阅端:一条 INSERT 的 apply 全流程

### 4.1 入口:按远端 OID 打开表、切身份

`apply_handle_insert()`(`apply_handle_insert()`)开头先处理两件旁路:`is_skipping_changes()`(`src/backend/replication/logical/worker.c:apply_handle_insert`,对应 `ALTER SUBSCRIPTION ... SKIP` 的跳过窗口)和 streaming 事务的分流。然后按远端 OID 打开本地表:

```c
// src/backend/replication/logical/worker.c:2427-2438
	relid = logicalrep_read_insert(s, &newtup);
	rel = logicalrep_rel_open(relid, RowExclusiveLock);
	if (!should_apply_changes_for_rel(rel))
	{
		/*
		 * The relation can't become interesting in the middle of the
		 * transaction so it's safe to unlock it.
		 */
		logicalrep_rel_close(rel, RowExclusiveLock);
		end_replication_step();
		return;
	}
```

接着是 apply 路径上最容易被忽视的一段——**身份切换**。订阅默认 `run_as_owner = false`(订阅参数,见 `doc/src/sgml/ref/create_subscription.sgml`),此时 apply worker 会把当前用户切成**目标表的 owner**,所有后续会执行的用户代码(触发器函数、约束表达式)都以表 owner 身份运行:

```c
// src/backend/replication/logical/worker.c:2440-2462
	/*
	 * Make sure that any user-supplied code runs as the table owner, unless
	 * the user has opted out of that behavior.
	 */
	run_as_owner = MySubscription->runasowner;
	if (!run_as_owner)
		SwitchToUntrustedUser(rel->localrel->rd_rel->relowner, &ucxt);

	/* Set relation for error callback */
	apply_error_callback_arg.rel = rel;

	/* Initialize the executor state. */
	edata = create_edata_for_relation(rel);
	estate = edata->estate;
	remoteslot = ExecInitExtraTupleSlot(estate,
										RelationGetDescr(rel->localrel),
										&TTSOpsVirtual);

	/* Process and store remote tuple in the slot */
	oldctx = MemoryContextSwitchTo(GetPerTupleMemoryContext(estate));
	slot_store_data(remoteslot, rel, &newtup);
	slot_fill_defaults(rel, estate, remoteslot);
	MemoryContextSwitchTo(oldctx);
```

`SwitchToUntrustedUser()` 在 `src/backend/utils/init/usercontext.c:SwitchToUntrustedUser`,同一套机制也用在 `COPY ... FROM` 的触发器路径(`src/backend/commands/tablecmds.c:ExecuteTruncateGuts`)。客户端路径没有这一步:执行谁就是谁。

### 4.2 一个「没有计划」的执行器状态

`create_edata_for_relation()`(`src/backend/replication/logical/worker.c:create_edata_for_relation`)手工拼出一个极简 executor state——注意这里**没有任何 Plan 节点**,范围表是一个手工造的单条 RTE:

```c
// src/backend/replication/logical/worker.c:655-668
	edata->estate = estate = CreateExecutorState();

	rte = makeNode(RangeTblEntry);
	rte->rtekind = RTE_RELATION;
	rte->relid = RelationGetRelid(rel->localrel);
	rte->relkind = rel->localrel->rd_rel->relkind;
	rte->rellockmode = AccessShareLock;

	addRTEPermissionInfo(&perminfos, rte);

	ExecInitRangeTable(estate, list_make1(rte), perminfos,
					   bms_make_singleton(1));

	edata->targetRelInfo = resultRelInfo = makeNode(ResultRelInfo);
```

RTE 的权限信息确实登记了(`addRTEPermissionInfo`,`src/backend/replication/logical/worker.c:create_edata_for_relation`),但**没有任何代码去检查它**——客户端的 `ExecCheckPermissions()` 只在 `ExecutorStart` 里被调用,而 apply 不走 `ExecutorStart`。

apply 有自己的权限关卡,在下面 4.3 的插入函数里,主体是被切换后的身份。每条变更还各自设置了 command id 与 AFTER 触发器队列:

```c
// src/backend/replication/logical/worker.c:687-690
	estate->es_output_cid = GetCurrentCommandId(true);

	/* Prepare to catch AFTER triggers. */
	AfterTriggerBeginQuery();
```

对应地,每条变更结束时 `finish_edata()`(`src/backend/replication/logical/worker.c:finish_edata`)会把非延迟的 AFTER 触发器队列清掉:

```c
// src/backend/replication/logical/worker.c:704-707
	EState	   *estate = edata->estate;

	/* Handle any queued AFTER triggers. */
	AfterTriggerEndQuery(estate);
```

这就是「apply 的 AFTER 行触发器**每条变更立即执行一次**,而客户端的 AFTER 行触发器推迟到语句末尾统一执行」的代码出处。单行 INSERT 两边无感;多行语句(一条 `INSERT ... SELECT` 一万行)两边触发器看到的执行时机完全不同。

### 4.3 权限与 RLS:TargetPrivilegesCheck

apply 的权限关卡是 `TargetPrivilegesCheck()`(`src/backend/replication/logical/worker.c:TargetPrivilegesCheck`),在真正落库前以**切换后的身份**(`GetUserId()`,即表 owner 或订阅 owner)检查对应 ACL;RLS 不是「绕过」,而是**直接拒绝**:

```c
// src/backend/replication/logical/worker.c:2372-2398
static void
TargetPrivilegesCheck(Relation rel, AclMode mode)
{
	Oid			relid;
	AclResult	aclresult;

	relid = RelationGetRelid(rel);
	aclresult = pg_class_aclcheck(relid, GetUserId(), mode);
	if (aclresult != ACLCHECK_OK)
		aclcheck_error(aclresult,
					   get_relkind_objtype(rel->rd_rel->relkind),
					   get_rel_name(relid));

	/*
	 * We lack the infrastructure to honor RLS policies.  It might be possible
	 * to add such infrastructure here, but tablesync workers lack it, too, so
	 * we don't bother.  RLS does not ordinarily apply to TRUNCATE commands,
	 * but it seems dangerous to replicate a TRUNCATE and then refuse to
	 * replicate subsequent INSERTs, so we forbid all commands the same.
	 */
	if (check_enable_rls(relid, InvalidOid, false) == RLS_ENABLED)
		ereport(ERROR,
				(errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
				 errmsg("user \"%s\" cannot replicate into relation with row-level security enabled: \"%s\"",
						GetUserNameFromId(GetUserId(), true),
						RelationGetRelationName(rel))));
}
```

客户端路径是「RLS 策略参与过滤」;apply 路径是「RLS 表干脆不让订阅写」。两边的身份链与权限关卡,对照着画成一张图:

```mermaid
flowchart TB
    subgraph CU["客户端 backend"]
        C1["身份:当前会话用户"] --> C2["ExecutorStart 一次<br/>ExecCheckPermissions"] --> C3["RLS:策略参与过滤<br/>违规行被 WCO 拦下"]
    end
    subgraph AW["apply worker"]
        A1["连接身份:订阅 owner"] --> A2{"run_as_owner"}
        A2 -->|"false(默认)"| A3["SwitchToUntrustedUser<br/>切到表 owner"]
        A2 -->|"true"| A5["保持订阅 owner"]
        A3 --> A6["TargetPrivilegesCheck<br/>逐变更查 ACL"] --> A7{"RLS 启用?"}
        A5 --> A6
        A7 -->|"是"| A8["ERROR:拒绝订阅写这张表"]
        A7 -->|"否"| A9["继续落库<br/>search_path = 空串"]
    end
```

图外还有一层对象资格检查:`CheckSubscriptionTargetRel()`(`src/backend/executor/execReplication.c:CheckSubscriptionTargetRel`)拒绝系统表和临时表,非普通表(`CheckSubscriptionRelkind`)也不行。

所以订阅端永远只有裸表可写,没有视图、没有 FDW(`apply_handle_insert_internal` 上方注释就挂着 `TODO: FDW support`,`src/backend/replication/logical/worker.c:apply_handle_insert_internal`)。

### 4.4 落库:ExecSimpleRelationInsert,与 ExecInsert 逐关卡对照

非分区表走 `ExecOpenIndices` + `apply_handle_insert_internal()`(`src/backend/replication/logical/worker.c:apply_handle_insert_internal`);分区表走 `apply_handle_tuple_routing()`(`apply_handle_tuple_routing()`,内部同样调 `ExecFindPartition`,`src/backend/replication/logical/worker.c:apply_handle_tuple_routing`)。最终都汇到这一个函数:

```c
// src/backend/replication/logical/worker.c:2508-2513
	Assert(relinfo->ri_onConflictArbiterIndexes == NIL);
	InitConflictIndexes(relinfo);

	/* Do the insert. */
	TargetPrivilegesCheck(relinfo->ri_RelationDesc, ACL_INSERT);
	ExecSimpleRelationInsert(relinfo, estate, remoteslot);
```

`ExecSimpleRelationInsert()`(`src/backend/executor/execReplication.c:ExecSimpleRelationInsert`)就是订阅端的 ExecInsert。它的关卡清单:

```c
// src/backend/executor/execReplication.c:649-673
	/* BEFORE ROW INSERT Triggers */
	if (resultRelInfo->ri_TrigDesc &&
		resultRelInfo->ri_TrigDesc->trig_insert_before_row)
	{
		if (!ExecBRInsertTriggers(estate, resultRelInfo, slot))
			skip_tuple = true;	/* "do nothing" */
	}

	if (!skip_tuple)
	{
		List	   *recheckIndexes = NIL;
		List	   *conflictindexes;
		bool		conflict = false;

		/* Compute stored generated columns */
		if (rel->rd_att->constr &&
			rel->rd_att->constr->has_generated_stored)
			ExecComputeStoredGenerated(resultRelInfo, estate, slot,
									   CMD_INSERT);

		/* Check the constraints of the tuple */
		if (rel->rd_att->constr)
			ExecConstraints(resultRelInfo, slot, estate);
		if (rel->rd_rel->relispartition)
			ExecPartitionCheck(resultRelInfo, slot, estate, true);
```

行级 BEFORE 触发器、stored 生成列重算、NOT NULL/CHECK、分区约束——**全都在**。之后是堆插入、索引插入与冲突检测,行级 AFTER 触发器收尾:

```c
// src/backend/executor/execReplication.c:702-717
		if (conflict)
			CheckAndReportConflict(resultRelInfo, estate, CT_INSERT_EXISTS,
								   recheckIndexes, NULL, slot);

		/* AFTER ROW INSERT Triggers */
		ExecARInsertTriggers(estate, resultRelInfo, slot,
							 recheckIndexes, NULL);

		/*
		 * XXX we should in theory pass a TransitionCaptureState object to the
		 * above to capture transition tuples, but after statement triggers
		 * don't actually get fired by replication yet anyway
		 */

		list_free(recheckIndexes);
	}
```

这段源码的 XXX 注释把第 5 节最重要的一行差异说死了:**语句级触发器在 apply 路径上根本不点火**——没有 `ExecBS*/ExecAS*`,连 transition tuples 都没有着落。文档同样明确(`doc/src/sgml/logical-replication.sgml`):apply 只执行行级触发器,唯一的例外是存量同步(第 6.3 节)。

UPDATE/DELETE 是同构的:BEFORE 行触发器、约束检查、`simple_table_tuple_update/delete`(`ExecSimpleRelationUpdate()`、`ExecSimpleRelationDelete()`)、AFTER 行触发器(`src/backend/executor/execReplication.c:ExecSimpleRelationUpdate`、`src/backend/executor/execReplication.c:ExecSimpleRelationDelete`)。

区别在定位行的办法——客户端按计划里的索引扫描找行,apply 按 **replica identity** 找:`FindReplTupleInLocalRel()`(`src/backend/replication/logical/worker.c:FindReplTupleInLocalRel`)先补一个 ACL_SELECT 检查。

然后走 `RelationFindReplTupleByIndexExt()`(`FindReplTupleInLocalRel()`,replica identity 索引),或退化到 `RelationFindReplTupleSeq()`(`src/backend/replication/logical/worker.c:FindReplTupleInLocalRel`,REPLICA IDENTITY FULL 的全表扫)。

### 4.5 冲突:客户端的 ON CONFLICT 在订阅端换了一副面孔

`InitConflictIndexes()`(`src/backend/replication/logical/conflict.c:InitConflictIndexes`)把表上**所有**非延迟唯一索引都登记成冲突仲裁索引:

```c
// src/backend/replication/logical/conflict.c:137-162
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

客户端的 `ON CONFLICT DO NOTHING` 是**语句声明的容错语义**,冲突行被跳过、事务继续;apply 的同名唯一索引冲突是**复制前提被打破**,走 `CheckAndReportConflict()` 上报 `insert_exists` 并以 ERROR 结束本事务(worker 退出重启,见 6.4 节)。

UPDATE/DELETE 也有对应的一套:`update_origin_differs` 按 origin 判定(`src/backend/replication/logical/worker.c:apply_handle_update_internal`),而 `update_missing`/`delete_missing` 只记 LOG 不中断——

```c
// src/backend/replication/logical/worker.c:2748-2761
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

客户端 UPDATE 匹配 0 行是「0 rows affected」的静默正常;订阅端同一件事是一条 conflict 日志外加数据面分叉。系列前文 `postgresql逻辑复制(DML)` 对冲突类型有完整清单,这里不再展开。

### 4.6 默认值与生成列:订阅端也求值,但求的是另一套

客户端 INSERT 的 `DEFAULT` 在分析阶段就变成了表达式,由计划的目标列表统一求值。订阅端规则不同:**远端发了值的列,一个表达式都不跑**——`slot_fill_defaults()`(`src/backend/replication/logical/worker.c:slot_fill_defaults`)开头就短路:

```c
// src/backend/replication/logical/worker.c:751-753
	/* We got all the data via replication, no need to evaluate anything. */
	if (num_phys_attrs == rel->remoterel.natts)
		return;
```

只有「订阅端有、远端没发」的列(远端删列没同步、列清单过滤等)才补本地默认值,而且这条表达式路径是完整的:`build_column_default` 拿表达式、过 `expression_planner`、`ExecInitExpr` 求值(`src/backend/replication/logical/worker.c:slot_fill_defaults`)。

生成列是反过来的:不管远端发不发,订阅端一律**本地重算**(`ExecComputeStoredGenerated`,见 4.4 第一块代码的 `src/backend/replication/logical/worker.c:create_edata_for_relation` 调用)。

还有一个只看协议才知道的差异:UPDATE 消息里发布端没变的 TOAST 大列标 `UNCHANGED`,订阅端保留本地旧值(`slot_modify_data()`,`src/backend/replication/logical/worker.c:slot_modify_data`)。

推论是**列级 UPDATE 触发器在订阅端的判定粒度也变了**:协议里没有「发布端到底改了哪几列」这个信息,apply 把「所有非 UNCHANGED 的远端列」都登记成 updatedCols(`apply_handle_update()`、`src/backend/replication/logical/worker.c:apply_handle_update`),`UPDATE OF col` 触发器可能比发布端触发得更宽。

---

## 5. 差别清单

把前四节收拢成一张表。按「订阅端缺什么 / 换了什么 / 留了什么」分三组。

### 5.1 订阅端整个不存在的阶段

| 环节 | 客户端路径 | apply 路径 | 后果 |
| --- | --- | --- | --- |
| SQL 解析 | `pg_parse_query`,`src/backend/tcop/postgres.c:exec_simple_query` | 无,消息里没有文本 | 语法错误在发布端就消耗掉了 |
| 分析/重写 | `transformInsertStmt`、规则系统展开 | 无 | 视图、rules 在订阅端不起作用(apply 写的永远是裸表) |
| 计划 | `standard_planner`,分区裁剪、ON CONFLICT 仲裁、JIT | 无,固定代码路径 | 没有坏计划,也没有好计划;`plan_cache_mode` 之类统统无关 |
| 语句级触发器 | BS/AS 都点火 | 不点火(见 `src/backend/replication/logical/worker.c:finish_edata` 的 XXX 注释与 `doc/src/sgml/logical-replication.sgml`) | **第 6 节最典型的 DML→DDL 不对称** |
| FK 触发器 | 插入/更新即检查 | 不点火(replica 角色整体关闭,见 6.2) | 订阅端 FK 只剩「视觉存在」,数据可能违反 FK |
| RETURNING | `ExecProcessReturning`,`src/backend/executor/nodeModifyTable.c:ExecInsert` | 无 | 协议里没有回传通道 |
| INSTEAD OF 触发器 | 视图上有效 | 无(apply 只写裸表) | 同上 |
| 投机插入 | ON CONFLICT 专用 | 无 | 唯一冲突直接走冲突上报 |

### 5.2 订阅端换了个做法的阶段

| 环节 | 客户端路径 | apply 路径 |
| --- | --- | --- |
| 权限主体 | 当前会话用户,`ExecutorStart` 里 `ExecCheckPermissions`(`src/backend/executor/execMain.c:ExecCheckPermissions`) | 表 owner(默认)/订阅 owner(`run_as_owner`),逐变更 `TargetPrivilegesCheck`(`src/backend/replication/logical/worker.c:TargetPrivilegesCheck`) |
| RLS | 策略参与过滤(WCO) | 直接拒绝(`TargetPrivilegesCheck`) |
| 定位行 | 计划选的索引扫描 | replica identity 索引或全表扫(`src/backend/replication/logical/worker.c:FindReplTupleInLocalRel`) |
| 唯一冲突 | 语句声明 ON CONFLICT 才容忍 | 所有非延迟唯一索引都是仲裁项(`src/backend/replication/logical/conflict.c:InitConflictIndexes`),冲突即上报 |
| UPDATE 0 行 | 静默正常 | `update_missing` 只记 LOG(`src/backend/replication/logical/worker.c:apply_handle_update_internal`),数据分叉不中断 |
| 分区路由 | `ExecPrepareTupleRouting` | `apply_handle_tuple_routing`(`src/backend/replication/logical/worker.c:apply_handle_tuple_routing`),同一套 `ExecFindPartition` |
| AFTER 行触发器时机 | 语句末尾统一执行 | 每条变更立即清队(`src/backend/replication/logical/worker.c:finish_edata`) |
| UPDATE 列级触发器 | 按真实修改列 | 按「远端发来且非 UNCHANGED 的列」(`src/backend/replication/logical/worker.c:apply_handle_update`) |
| 默认值 | 分析期表达式,逐行求值 | 仅远端没发的列补本地默认(`src/backend/replication/logical/worker.c:slot_fill_defaults`) |
| 生成列 | 计划目标列表求值 | 一律本地重算(`src/backend/executor/execReplication.c:ExecSimpleRelationInsert`) |
| 事务边界 | 用户语句/事务 | 远端事务,逐变更一个 command id(`src/backend/replication/logical/worker.c:end_replication_step`) |

### 5.3 订阅端照常发生、但都过同一道闸门的阶段

| 环节 | 两边一致的点 | 闸门 |
| --- | --- | --- |
| 行级 BEFORE/AFTER 触发器 | 真执行,可改元组/取消 | `session_replication_role = replica` 的启用过滤(6.2) |
| NOT NULL / CHECK | `ExecConstraints` 两边都调 | 无(不受触发器启用状态影响) |
| 分区约束 | `ExecPartitionCheck` 两边都调 | 无 |
| 唯一索引 | 索引插入时强制 | 无 |
| stored 生成列 | `ExecComputeStoredGenerated` 两边都调 | 无 |
| 表达式求值 | CHECK、分区 bound、默认值、触发器函数都在 apply 进程内跑 | 跑在 apply worker 的环境里(空 search_path、owner 身份) |

这张表的最后一行是第 6 节的全部基础:**订阅端不是「黑盒灌数据」,它跑真执行器,用户代码真的会执行**——问题只是「哪部分用户代码、以什么身份、在什么环境里执行」。

---

## 6. DML 触发 DDL 的场景:订阅端会不会跟着做

「DML 触发 DDL」在生产里最常见的形态不是裸 DDL,而是这几种:

1. **行级触发器函数里执行 DDL**:自动分区(pg_partman 风格的 BEFORE INSERT 建分区)、审计表按月建、TimescaleDB 类扩展的 chunk 创建(它的 `insert_blocker` 本质也是行级触发器);
2. **语句级触发器**里做批后处理建表/加分区;
3. **约束触发器(DEFERRABLE)**里延迟做 DDL;
4. **事件触发器**:DDL 真正执行时被通知——严格说它不是 DML 触发的,但常和前三者配套部署。

### 6.1 用户代码要进 apply,只有四条路

apply 进程会执行的用户代码,枚举起来就这几类:

- **行级触发器函数**(BEFORE/AFTER,含 WHEN 子句)——4.4 节已确认在调用链上;
- **约束表达式 / 分区 bound / 订阅端默认值 / stored 生成列**——4.4/4.6 节已确认在调用链上;
- **列类型的输入/接收函数**(4.1 节 typinput);
- **触发器函数里通过 SPI 再发起的 SQL**——这是本文的主角:PL/pgSQL 函数体里的 `EXECUTE 'CREATE TABLE ...'` 走 `SPI_execute()`(`src/backend/executor/spi.c:SPI_execute`),工具语句在 SPI 内部转交 `ProcessUtility()`(`src/backend/executor/spi.c:_SPI_execute_plan`),进 `standard_ProcessUtility()`(`src/backend/tcop/utility.c:standard_ProcessUtility`)的正常 DDL 通道。

第四条路说明一件关键事:**订阅端 apply 期间执行的 DDL 不是模拟出来的,它就是一次普通 DDL**,系统表照改、WAL 照写、失效消息照发。所以问题不在「DDL 能不能执行」,而在两个更前面的闸门:触发器开不开火、执行环境允不允许。

### 6.2 第一道闸门:触发器启用状态

apply worker 的 `session_replication_role = replica`(3 节)进入每个触发器的过滤函数 `TriggerEnabled()`(`src/backend/commands/trigger.c:TriggerEnabled`):

```c
// src/backend/commands/trigger.c:3502-3514
	/* Check replication-role-dependent enable state */
	if (SessionReplicationRole == SESSION_REPLICATION_ROLE_REPLICA)
	{
		if (trigger->tgenabled == TRIGGER_FIRES_ON_ORIGIN ||
			trigger->tgenabled == TRIGGER_DISABLED)
			return false;
	}
	else						/* ORIGIN or LOCAL role */
	{
		if (trigger->tgenabled == TRIGGER_FIRES_ON_REPLICA ||
			trigger->tgenabled == TRIGGER_DISABLED)
			return false;
	}
```

翻译成人话:默认创建的触发器(`tgenabled = 'O'`,只在 origin 会话开火)在 apply worker 里**一律不开火**;只有 `ENABLE ALWAYS`(`'A'`)和 `ENABLE REPLICA`(`'R'`)能过这道闸。

官方文档把这件事和 FK 一起说清了(`doc/src/sgml/config.sgml` 附近:replica 角色同时关闭所有外键检查;`doc/src/sgml/logical-replication.sgml`:订阅端默认触发器与规则都不开火,需要 `ENABLE TRIGGER`/`ENABLE RULE` 显式打开)。

这直接回答了开头第一个现象:**普通触发器里的 DDL,在订阅端连触发器都不会跑,DDL 自然不存在**。这不是 apply 的缺陷,是复制系统的自我保护——发布端已经跑过一遍的触发器副作用,再原样跑一遍通常是错的。

把 apply 会话里各类触发器的命运画成分支图,排查时按节点走:

```mermaid
flowchart TB
    IN["一条变更进入 apply 执行<br/>session_replication_role = replica"] --> G{"来的是哪类触发器"}
    G -->|"行级 BEFORE / AFTER"| TE{"TriggerEnabled:<br/>tgenabled 是什么"}
    TE -->|"O(origin)或 D(disabled)"| OFF["不开火<br/>默认 ENABLED 触发器全停在这"]
    TE -->|"A(always)或 R(replica)"| ON["开火:BR 可改元组或取消<br/>AR 每条变更立即执行"]
    G -->|"语句级 BS / AS"| NS["永不点火:apply 路径无调用点<br/>连 transition tuples 都没着落"]
    G -->|"FK 内部触发器"| FK["tgenabled = O<br/>过同一道闸:replica 会话不开火"]
    ON --> SPI["触发器函数里 SPI 再发起的 SQL<br/>就是一次普通 DDL"]
```

FK 那一格多说一句:外键在 PostgreSQL 里就是一组内部行级触发器,`CreateTrigger()` 的默认点火条件是 `TRIGGER_FIRES_ON_ORIGIN`(`src/backend/commands/trigger.c:CreateTrigger`),replica 角色关掉的不是某个专门开关,而是这道对所有触发器一视同仁的启用过滤。

### 6.3 判定矩阵:DML 触发 DDL 的六种形态

| # | 场景 | 发布端(普通会话) | 订阅端 apply | 依据 |
| --- | --- | --- | --- | --- |
| 1 | 默认行级触发器(`ENABLED`)里的 DDL | 执行 | **触发器不开火,DDL 不发生** | `TriggerEnabled` + replica 角色 |
| 2 | `ENABLE ALWAYS` 行级触发器里的 DDL | 执行 | **触发器开火,DDL 以表 owner 身份在 apply 事务内执行** | 4.4 调用链 + 6.4 环境细节 |
| 3 | `ENABLE REPLICA` 行级触发器里的 DDL | 不执行(普通会话被滤) | 执行 | 同上,且这是「只在订阅端做 DDL」的专用开关 |
| 4 | 语句级触发器里的 DDL | 执行 | **永远不发生**(与启用状态无关) | `src/backend/replication/logical/worker.c:finish_edata` XXX 注释 + apply 路径无 BS/AS 调用 |
| 5 | 约束触发器(DEFERRABLE)里的 DDL | 提交时执行 | 也要过启用闸门;过了闸的,在 apply 事务提交时统一执行(`src/backend/access/transam/xact.c:CommitTransaction`) | `TriggerEnabled` 同样过滤约束触发器 |
| 6 | 事件触发器 | DDL 执行时通知 | 订阅端 apply 自己不发 DDL,所以**只有订阅端本地(含触发器)执行的 DDL** 会触发它;门槛是 `event_triggers` 打开(`src/backend/commands/event_trigger.c:EventTriggerDDLCommandStart`) | `EventTriggerDDLCommandStart` 挂在 `ProcessUtility` 上(`src/backend/tcop/utility.c:ProcessUtilitySlow`) |

两个补充形态:

- **FK 的级联**:发布端 `ON DELETE CASCADE` 的级联删除已经物化成子表行变更,按行复制过去,不需要订阅端重放级联——订阅端的 FK 触发器在 replica 角色下本来也不开火(`doc/src/sgml/config.sgml`)。所以「级联」这类 DML 派生的结构化副作用,复制的是**结果**,不是过程;
- **存量同步(COPY)**:tablesync worker 走 `CopyFrom`(`src/backend/replication/logical/tablesync.c:copy_table` 调用;触发器点火见 `CopyFrom()` 的 BEFORE 行、`CopyFrom()` 的 AFTER 行、`src/backend/commands/copyfrom.c:CopyFrom` 的 AFTER 语句)。这是 apply 家族里唯一会碰语句级触发器的路径——文档明确初始同步「按 COPY 语义执行 INSERT 的行级与语句级触发器」(`doc/src/sgml/logical-replication.sgml`)——但每个触发器仍要过 `TriggerEnabled` 的 replica 过滤。也就是说:想让建表逻辑在存量阶段也跑,同样是 `ENABLE ALWAYS`。

结论一句话:**「DML 触发的 DDL」在订阅端不是被复制过去的,而是被订阅端本地重新执行的**——执行的是订阅端自己的触发器代码,过的是订阅端自己的闸门。两边结果是「恰好等价」,前提是订阅端把触发器、函数、schema 都对称地部署好了。

### 6.4 触发器开火之后:DDL 在 apply 里的六个执行细节

以场景 2(`ENABLE ALWAYS` 行级触发器建表)为例,DDL 真正跑起来时,这些细节决定它是「正常工作」还是「把订阅搞挂」:

**① 身份是表 owner。** 4.1 节的 `SwitchToUntrustedUser`(`src/backend/utils/init/usercontext.c:SwitchToUntrustedUser`)意味着 `CREATE TABLE` 检查的是表 owner 对目标 schema 的 CREATE 权限。表 owner 是超级用户时无事;owner 是普通角色时,发布端跑得通的函数在订阅端可能直接权限不足。

**② search_path 是空的。** 3 节的 `SetConfigOption("search_path", "", ...)` 让函数体里不带 schema 限定的 `CREATE TABLE audit_log` 直接报 `no schema has been selected to create in`。发布端靠会话 search_path 跑通的「裸名 DDL」在订阅端必摔。

防御写法只有一个:函数体内全部 schema 限定,或函数自带 `SET search_path`。另外注意,函数体里再发起的 DML/DDL 依然在 replica 会话里——嵌套 INSERT 不会点普通触发器,这是过滤函数按会话状态判定(`src/backend/commands/trigger.c:TriggerEnabled`)的自然推论。

**③ 原子性跟着复制事务走。** DDL 发生在 apply 事务内(`begin_replication_step` 拉起的那个事务),订阅端 COMMIT 时一起提交;apply 途中任何错误让事务回滚时,触发器建的表也一起回滚。这一点和发布端一致(发布端 DDL 也在用户事务里),是这套玩法能工作的根基。

**④ 时序要求:表必须先于它的第一行变更存在。** 6.1 节说过订阅端按**名字**找表(1 节)。发布端触发器建了新分区、新分区的行开始复制时,如果订阅端的同名表还没建出来,`logicalrep_rel_open()` 直接报目标关系不存在(`src/backend/replication/logical/relation.c:logicalrep_rel_open`),apply 事务失败。

BEFORE 行触发器在建行之前执行,天然满足时序;但**语句级触发器建的表做不到这一点**(订阅端根本不点火),这就是第 5 节说它是最典型不对称的原因。

**⑤ 目标表被 DDL 改了也没事。** 触发器里的 DDL 若动了正在 apply 的表(加列、建索引),relcache 失效消息会让 relmap 条目作废(`logicalrep_relmap_invalidate_cb`,`src/backend/replication/logical/relation.c:logicalrep_relmap_invalidate_cb`,注册于 `src/backend/replication/logical/relation.c:logicalrep_relmap_init`)。

下一次变更按名字重开表、重建 attrmap(`logicalrep_rel_open` 注释原话:「Rebuilds the Relcache mapping if it was invalidated by local DDL」,`src/backend/replication/logical/relation.c:logicalrep_rel_open`),旧映射不残留。

**⑥ 错误代价是 worker 重启循环。** apply 路径任何 ERROR(权限、search_path、约束、冲突都算)会终结当前事务并退出 worker,launcher 从最近确认位置重新拉起(`logicalrep_worker_launch()`,`src/backend/replication/logical/launcher.c:logicalrep_worker_launch`),重放同一批变更、再撞同一个错误。

订阅停在原地,发布端 slot 落后、WAL 保留开始累积——触发器里的 DDL 在 apply 里摔跤,摔法就是这一种:不是「跳过」,是「卡死」。

排查入口是 `pg_stat_subscription_stats` 的 `apply_error_count` 累计值与日志里的 error context(worker 会在错误回调里带上 relation、remote_attnum 等,见 `apply_error_callback_arg` 的维护,`src/backend/replication/logical/worker.c:apply_handle_insert`)。

---

## 7. 实践清单

**想让订阅端 DDL 跟着 DML 走**(自动分区、审计建表这类需求):

1. 触发器用 `ENABLE ALWAYS`(要在发布端和订阅端都跑)或 `ENABLE REPLICA`(只在订阅端跑,发布端换别的机制);
2. 函数体全部 schema 限定,或函数声明 `SET search_path`;别忘了 apply 会话里 `public` 不在路径上;
3. 确认目标 schema 对**表 owner** 有 CREATE 权限(`run_as_owner = false` 时执行身份是表 owner);
4. DDL 写成幂等(`CREATE TABLE IF NOT EXISTS`、先查后建),因为 apply 失败重放会把同一行再送进来一次;
5. 订阅端函数与发布端保持同一版本管理——两边触发的是各自的代码,不会自动同步函数体;
6. 上线前在订阅端单独跑一遍触发器函数,别让第一次真实流量当测试。

**想排查「apply 卡住不动」**:

```sql
-- 订阅端。结合两次采样的错误增量和日志定位事务。
SELECT w.subname, w.worker_type, w.pid, w.received_lsn,
       w.last_msg_receipt_time, e.apply_error_count, e.stats_reset
FROM pg_stat_subscription w
LEFT JOIN pg_stat_subscription_stats e USING (subid);

-- 发布端:确认是不是订阅端卡死导致 slot 落后
SELECT slot_name, active, restart_lsn, confirmed_flush_lsn, wal_status
FROM pg_replication_slots WHERE slot_type = 'logical';
```

日志里搜 `logical replication target relation` 可以直接定位「表还没建就来了行」这类时序问题;搜 `conflict` 定位唯一冲突。修复后如果需要跳过卡住的事务,用 `ALTER SUBSCRIPTION ... SKIP (lsn = ...)`,它的实现入口就在 4.1 节那条 `is_skipping_changes()` 分支里。

---

## 8. 速查表与下一篇

第 5 节的三组对照表、第 6.3 节的判定矩阵、第 7 节的部署与排查清单,加上下面这张速查表,是本文留下的可带走产物——排查订阅端行为时按行取答案:

| 疑问 | 一眼答案 | 源码落点 |
| --- | --- | --- |
| 这个触发器在订阅端开不开火? | 只看 tgenabled:O/D 不开火,A/R 开火 | `src/backend/commands/trigger.c:TriggerEnabled` |
| 语句级触发器为什么永远不跑? | apply 路径没有 BS/AS 调用点,连 transition tuples 都没着落 | `src/backend/executor/execReplication.c:ExecSimpleRelationInsert` |
| apply 以谁的身份执行用户代码? | 默认表 owner,`run_as_owner = true` 才是订阅 owner | `src/backend/utils/init/usercontext.c:SwitchToUntrustedUser` |
| 订阅端还查 FK 吗? | 不查:replica 角色让 O 型触发器全不开火,FK 在其中 | `doc/src/sgml/config.sgml` |
| 唯一冲突是报错还是跳过? | 所有非延迟唯一索引都是仲裁项,冲突即 ERROR | `src/backend/replication/logical/conflict.c:InitConflictIndexes` |
| 订阅卡在哪批变更上? | `pg_stat_subscription_stats.apply_error_count` + 日志 error context | `src/backend/replication/logical/worker.c:apply_handle_insert` |

下一篇顺着执行模型往深走一层:[行身份:REPLICA IDENTITY FULL 与等值比较](./postgresql-replica-identity-full/index.html)——本文 4.4 节一句带过的「apply 按 replica identity 找行」,在那篇里展开成完整的等值比较规则与退化路径。

`postgresql逻辑复制(DML)` 有这条 apply 路径在整个复制链路里的位置(解码、ReorderBuffer、协议),和本文一个管全景、一个管纵深。

[Worker 模型](./postgresql-logical-replication-worker-model/index.html) 里 parallel apply 按「不能并行的变更」划红线,本文第 6 节那把 `session_replication_role` 闸门就是最容易被遗忘的一把。

场景真的需要「DDL 本身被复制」时,原生协议给不了,出路在 [DDL 同步落定后 apply worker 如何接续 DML](./postgresql-logical-replication-ddl-trigger-apply-worker/index.html) 讨论的扩展方向。
