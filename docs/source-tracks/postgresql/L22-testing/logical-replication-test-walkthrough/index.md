---
description: "拿一个虚构但典型的逻辑复制需求（订阅端冲突自动跳过）走一遍完整的配测试流程：先拆行为选引擎，再逐站写用例——regress 管 SQL 面、subscription TAP 管端到端剧本，isolation 与 modules 为什么零份额，以及跑核与提交形态。"
tldr: "需求进来先拆行为再选引擎：选项的 SQL 面进 regress（subscription.sql 的形状），冲突跳过的端到端语义进 subscription TAP（拓扑、冲突制造、wait_for_log、计数断言），生效时序靠 poll_query_until 而非 sleep。isolation 与 modules 零份额也是答案的一部分。"
difficulty: 3
---

# 实战：给一个逻辑复制需求配测试

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。以一个虚构的逻辑复制需求（订阅端冲突自动跳过）为主线走一遍配测试的完整流程：行为拆解与引擎选择、regress 的 SQL 面份额、subscription TAP 的端到端剧本（全部样板取自 REL_18_7 真实测试文件）、跑核顺序与提交形态。需求是虚构的，文中每一件测试基建与每一处行号锚点都是真的（2026-12-22 改稿：开头保留需求单子，但把证据落到 029_on_error.pl 的 `test_skip_lsn` 原文与 035_conflicts.pl 的拓扑原文上；补一段新 TAP 文件的骨架示意与一张引擎路由图；结尾改成「从需求到 commit 的六步清单」，删去开头那两段模板件） | 2026-12-22 |
| growdu | 2026-12-23 重写至深稿基准：沿需求 R 主线把行为 A/B/C/D 逐段推成完整走场——补内核侧证据（apply 错误缝 start_apply、skip 语义注释块、生效链失效重读、begin 处消费 final_lsn）、行为 B 端到端时序图、生效时序图、从需求到 commit 的流程图，跑核段展开成 prove_check 实录（日志落点、超时预算、先红一次） | 2026-12-23 |

> 本文是这一系列的收官实战。前四篇各拆一套引擎，这一篇把它们合起来用一次：需求进来，从拆行为到组提交走完。

## 需求 R：把手动跳过变成自动跳过

需求 R 是虚构的——树上没有这个功能。它要做的事是：给订阅端加一个选项，检测到 apply 冲突时自动跳过冲突事务并继续复制，替代现在的手动流程。

为什么拿它当标本？因为它的**现状**在树里全看得见。

今天订阅端撞上冲突（比如发布端 UPDATE 的键在本地已存在），apply worker 停下来，运维要手动走一圈：翻订阅端日志找到错误事务的结束 LSN、`ALTER SUBSCRIPTION ... SKIP (lsn = ...)` 跳过、再恢复订阅。

这圈手工活的完整剧本，树里的测试 `029_on_error.pl` 每一步都在教。

而「after」世界的地基也在树里：冲突日志是结构化的，`src/backend/replication/logical/conflict.c:ReportApplyConflict` 那句 `conflict detected on relation ... conflict=<类型>` 就是它的格式。

每类冲突还有独立计数——`pg_stat_subscription_stats` 的 `confl_insert_exists` 这类列，`src/test/subscription/t/026_stats.pl` 在断言它们。

自动跳过要接的那道缝，也看得见。apply worker 的主循环包在一对 `PG_TRY` / `PG_CATCH` 里，apply 出错全部汇到这里：

```c
// src/backend/replication/logical/worker.c:4544-4576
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

apply 失败只有两个去处：`disableonerr` 开着就禁用订阅并退出；否则上报错误统计后重抛，worker 进程由 launcher 重启再试。错误不会自己变成「跳过」——手动 SKIP 存在的理由就在这一段。

需求 R 做的事，就是把这条错误路径上多加一个去处：冲突事务按 LSN 识别、整事务跳过、复制继续。它接的代码只有一小段，但它的测试要覆盖的面大得多：选项进不进得了目录、生效要等多久、跳过是不是整事务、跳完之后复制还转不转。

这就是为什么配测试的第一步是拆行为。下面从现状出发，把 R 拆成四段，逐段配上引擎与用例。

## 现状一：手动跳过的剧本

`src/test/subscription/t/029_on_error.pl:test_skip_lsn` 的 `test_skip_lsn` 子例程，把「翻日志 → 抠 LSN → 执行 SKIP → 验证复制恢复」写成了一段可复制的代码：

```perl
# src/test/subscription/t/029_on_error.pl:24-39
	# Wait until a conflict occurs on the subscriber.
	$node_subscriber->poll_query_until('postgres',
		"SELECT subenabled = FALSE FROM pg_subscription WHERE subname = 'sub'"
	);

	# Get the finish LSN of the error transaction, mapping the expected
	# ERROR with its CONTEXT when retrieving this information.
	my $contents = slurp_file($node_subscriber->logfile, $offset);
	$contents =~
	  qr/conflict detected on relation "public.tbl".*\n.*DETAIL:.* Key already exists in unique index "tbl_pkey", modified by .*origin.* transaction \d+ at .*\n.*Key \(i\)=\(\d+\); existing local row .*; remote row .*\n.*CONTEXT:.* for replication target relation "public.tbl" in transaction \d+, finished at ([[:xdigit:]]+\/[[:xdigit:]]+)/m
	  or die "could not get error-LSN";
	my $lsn = $1;

	# Set skip lsn.
	$node_subscriber->safe_psql('postgres',
		"ALTER SUBSCRIPTION sub SKIP (lsn = '$lsn')");
```

四个动作各有一处要点，每一处都指向树里的具体一行：

| 动作 | 落点 | 具体做什么 |
| --- | --- | --- |
| 等订阅停 | `src/test/subscription/t/029_on_error.pl:test_skip_lsn` | 轮询 `pg_subscription.subenabled`，等它变成 FALSE |
| 抠 LSN | 同上 | `slurp_file` 从上一个偏移量读订阅端日志，正则抓 `finished at <LSN>`（正则本体在 同上） |
| 执行 SKIP | 同上 | 发 `ALTER SUBSCRIPTION sub SKIP (lsn = '...')`；同上 再发一句 `ALTER SUBSCRIPTION sub ENABLE` 把订阅重新打开 |
| 验证恢复 | 同上 | 轮询 `subskiplsn = '0/0'`；同上 用 `wait_for_log` 等日志里出现「skipping transaction at LSN」；同上 在发布端插一条不冲突的数据；同上 等复制追上；同上 数订阅端的行数 |

这四步是 R 的「before」世界。值得注意的是剧本怎么被复用：同一个 `test_skip_lsn` 在这个文件里被调了三次，覆盖三条 apply 路径。普通事务一次——发布端插一行撞上订阅端已有的键：

```perl
# src/test/subscription/t/029_on_error.pl:139-147
$node_publisher->safe_psql(
	'postgres',
	qq[
BEGIN;
INSERT INTO tbl VALUES (1, NULL);
COMMIT;
]);
test_skip_lsn($node_publisher, $node_subscriber,
	"(2, NULL)", "2", "test skipping transaction");
```

两阶段一次（`src/test/subscription/t/029_on_error.pl`）：`UPDATE` 后 `PREPARE TRANSACTION` 再 `COMMIT PREPARED`，错误发生在提交预备事务时。

流式一次（`src/test/subscription/t/029_on_error.pl:safe_psql`）：一万行数据把发布端 64kB 的 `logical_decoding_work_mem` 撑爆，错误发生在 spool 重放时。

剧本不挑 apply 路径，因为三种路径的错误最后都汇进同一个 `PG_CATCH`。这给 R 立了一条覆盖面底线：自动跳过的用例至少要给普通事务一个，两阶段与流式各配一个，否则测的只是三条路径里的一条。

这个剧本还顺手定义了「恢复」的判据：`subskiplsn` 清零、日志出现 `completed skipping transaction`、非冲突数据落地、行数对上。自动跳过会省掉前两步里的人工环节，后两步原样保留——它们就是行为 B 断言的底稿。

## 现状二：冲突怎么造

冲突不需要任何钩子就能确定性地造出来。`src/test/subscription/t/035_conflicts.pl` 的开头就是标准拓扑：

```perl
# src/test/subscription/t/035_conflicts.pl:14-22
# Create a publisher node
my $node_publisher = PostgreSQL::Test::Cluster->new('publisher');
$node_publisher->init(allows_streaming => 'logical');
$node_publisher->start;

# Create a subscriber node
my $node_subscriber = PostgreSQL::Test::Cluster->new('subscriber');
$node_subscriber->init;
$node_subscriber->start;
```

发布端 `init(allows_streaming => 'logical')`，订阅端普通 init（`src/test/subscription/t/035_conflicts.pl:init`）。两边建同构表：发布端在 `safe_psql`，订阅端在 `src/test/subscription/t/035_conflicts.pl:safe_psql`。

发布端 `CREATE PUBLICATION`，订阅端 `CREATE SUBSCRIPTION`（`src/test/subscription/t/035_conflicts.pl:safe_psql`），然后等初始同步完成——`wait_for_subscription_sync`。

制造冲突的配方在 `src/test/subscription/t/035_conflicts.pl:safe_psql`，三步走完：

```perl
# src/test/subscription/t/035_conflicts.pl:62-76
# Insert data in the publisher table
$node_publisher->safe_psql('postgres',
	"INSERT INTO conf_tab VALUES (1,1,1);");

# Insert data in the subscriber table
$node_subscriber->safe_psql('postgres',
	"INSERT INTO conf_tab VALUES (2,2,2), (3,3,3), (4,4,4);");

##################################################
# Test multiple_unique_conflicts due to INSERT
##################################################
my $log_offset = -s $node_subscriber->logfile;

$node_publisher->safe_psql('postgres',
	"INSERT INTO conf_tab VALUES (2,3,4);");
```

订阅端先插三行，发布端再推一行同键不同值的。键 2 两边都有，apply 撞键必然失败，冲突类型与冲突内容完全确定。读日志之前先记下当前文件长度（`src/test/subscription/t/035_conflicts.pl:logfile` 的 `-s logfile`），偏移量从这里起算——这是防读到旧日志的固定动作。

## 现状三：冲突长什么样

冲突发生时，订阅端日志里打出来的是结构化文本。035 的断言正则把格式一行行列全了：

```perl
# src/test/subscription/t/035_conflicts.pl:78-87
# Confirm that this causes an error on the subscriber
$node_subscriber->wait_for_log(
	qr/conflict detected on relation \"public.conf_tab\": conflict=multiple_unique_conflicts.*
.*Key already exists in unique index \"conf_tab_pkey\".*
.*Key \(a\)=\(2\); existing local row \(2, 2, 2\); remote row \(2, 3, 4\).*
.*Key already exists in unique index \"conf_tab_b_key\".*
.*Key \(b\)=\(3\); existing local row \(3, 3, 3\); remote row \(2, 3, 4\).*
.*Key already exists in unique index \"conf_tab_c_key\".*
.*Key \(c\)=\(4\); existing local row \(4, 4, 4\); remote row \(2, 3, 4\)./,
	$log_offset);
```

一条 INSERT 撞了三个唯一索引，日志把三条冲突逐一列全。写出这个形状的函数在 conflict.c：

```c
// src/backend/replication/logical/conflict.c:102-131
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

`errmsg` 的格式串就是 `conflict detected on relation ... conflict=%s`，`%s` 从类型名表里取：

```c
// src/backend/replication/logical/conflict.c:26-34
static const char *const ConflictTypeNames[] = {
	[CT_INSERT_EXISTS] = "insert_exists",
	[CT_UPDATE_ORIGIN_DIFFERS] = "update_origin_differs",
	[CT_UPDATE_EXISTS] = "update_exists",
	[CT_UPDATE_MISSING] = "update_missing",
	[CT_DELETE_ORIGIN_DIFFERS] = "delete_origin_differs",
	[CT_DELETE_MISSING] = "delete_missing",
	[CT_MULTIPLE_UNIQUE_CONFLICTS] = "multiple_unique_conflicts"
};
```

类型全集是七个，定义在 `src/include/replication/conflict.h:CT_INSERT_EXISTS`。枚举注释里有一句要紧的话：这个枚举同时用在统计收集里，加值或换序时必须同步改统计代码。

换句话讲，日志格式与计数列是同一套枚举的两面。统计那一面在视图定义里看得最全：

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

七类冲突七列，外加 apply/sync 两个错误计数。这就是行为 B 计数断言的落点——026 那篇讲过的 `confl_insert_exists` 就是其中一列。

还有一个配置细节值得记：029 的订阅端把 `track_commit_timestamp` 打开（`src/test/subscription/t/029_on_error.pl`），因为冲突 DETAIL 里的「modified by ... origin ... transaction」依赖提交时间戳数据。

conflict.c 的 `GetTupleTransactionInfo` 注释写明关掉时拿不到（`src/backend/replication/logical/conflict.c:GetTupleTransactionInfo`）。抄样板时少配这一项，日志断言的正则就得跟着改。

## 拆行为，选引擎

R 拆成四段行为，逐段过选型表：

```mermaid
flowchart TB
    R["需求 R：订阅端冲突自动跳过"] --> A["行为 A<br/>选项的 SQL 面"]
    R --> B["行为 B<br/>跳过的端到端语义"]
    R --> C["行为 C<br/>参数生效时序"]
    R --> D["行为 D<br/>跳过的原子性"]
    A --> AR["regress<br/>sql/subscription.sql 加段落"]
    B --> BT["subscription TAP<br/>t/ 下开新文件"]
    C --> BT
    D --> BT
```

**行为 A——选项的 SQL 面。** `CREATE/ALTER SUBSCRIPTION ... WITH (skip_conflicts = ...)` 的解析、权限、事务块限制、非法取值的报错。这是「一条语句跑下去服务器答应什么」——regress 的地界。

**行为 B——跳过的端到端语义。** 冲突发生 → 自动跳过 → 复制继续 → 后续事务不丢。这横跨两个实例、要等 apply worker 这个后台进程干活——TAP 的地界，落进 `src/test/subscription/` 这棵套件。

**行为 C——参数生效时序。** 选项变更要落到**正在运行**的 apply worker 上。它涉及并发，但先想清楚是不是 isolationtester 的那类并发：isolationtester 驱动的是同一实例上的受控会话，靠阻塞判定与排列驱动交错；apply worker 是不可受控的后台进程，不吃 spec 也不吃排列。

模型对不上，就是零份额——并发面仍在 TAP 里，靠轮询断言生效。

**行为 D——跳过的原子性。** 跳过必须推进到**整个冲突事务**的结束 LSN，不能半事务。这段听起来要注入点，实际上不用：冲突本身就是确定性可制造的。**能从外部确定性制造的失败，不需要往内核里装钩子**——modules 零份额。

零份额是判断的结果，不是省事。同一棵套件里就有反例：`032_subscribe_use_index.pl` 为了钉住 apply 内部一个外部造不出的窗口，真用了注入点。挂载点 `apply-update-before-open-indices` 在订阅端 attach 成 `wait` 模式，apply worker 停在打开索引前等放行：

```perl
# src/test/subscription/t/032_subscribe_use_index.pl:655-666
# Let the worker take the index and stop before opening the relation's
# indexes.  The point is attached server-wide: the apply worker is not a
# session this test can attach anything in.
$node_subscriber->safe_psql('postgres',
	"SELECT injection_points_attach('apply-update-before-open-indices', 'wait')"
);
$node_publisher->safe_psql('postgres',
	"UPDATE test_dropri SET y = 99 WHERE x = 7");
$node_subscriber->wait_for_event(
	'logical replication apply worker',
	'apply-update-before-open-indices');
```

那段代码要等的是「worker 拿到索引、还没打开关系索引」之间的窗口，注释直说 apply worker 不是一个测试能 attach 的会话——SQL 从外面撞不进那个时序，注入点是唯一的入口。R 的失败面（键冲突）从外部一条 INSERT 就能确定性造出，判据用不上注入点。

结论是：modules 的入场券按行为发，不按目录发。同一棵套件，032 进了，R 不进。

四段合起来：主战场 subscription TAP（B、C、D），regress 小额（A），isolation 与 modules 零额。四套引擎只有两套进场，是这道选型题的正确答案。

## 行为 A：regress 拿的那一份

树里 `src/test/regress/sql/subscription.sql` 就是行为 A 的现成形状：它测的全是 SQL 面——角色权限、语法错误、事务块限制、非法选项组合，一行真正的复制都不碰。

非法选项组合那一段长这样：

```sql
# src/test/regress/sql/subscription.sql:53-60
-- fail - invalid option combinations
CREATE SUBSCRIPTION regress_testsub2 CONNECTION 'dbname=regress_doesnotexist' PUBLICATION testpub WITH (connect = false, copy_data = true);
CREATE SUBSCRIPTION regress_testsub2 CONNECTION 'dbname=regress_doesnotexist' PUBLICATION testpub WITH (connect = false, enabled = true);
CREATE SUBSCRIPTION regress_testsub2 CONNECTION 'dbname=regress_doesnotexist' PUBLICATION testpub WITH (connect = false, create_slot = true);
CREATE SUBSCRIPTION regress_testsub2 CONNECTION 'dbname=regress_doesnotexist' PUBLICATION testpub WITH (slot_name = NONE, enabled = true);
CREATE SUBSCRIPTION regress_testsub2 CONNECTION 'dbname=regress_doesnotexist' PUBLICATION testpub WITH (slot_name = NONE, enabled = false, create_slot = true);
CREATE SUBSCRIPTION regress_testsub2 CONNECTION 'dbname=regress_doesnotexist' PUBLICATION testpub WITH (slot_name = NONE);
CREATE SUBSCRIPTION regress_testsub2 CONNECTION 'dbname=regress_doesnotexist' PUBLICATION testpub WITH (slot_name = NONE, enabled = false);
```

给 `skip_conflicts` 写用例，就是往这份文件加段落，形状照抄邻居。现有 SKIP 选项的三句 SQL 面已经躺在文件里（`src/test/regress/sql/subscription.sql`），R 的新选项就挨着它加：

```sql
# src/test/regress/sql/subscription.sql:134-143
-- ok
ALTER SUBSCRIPTION regress_testsub SKIP (lsn = '0/12345');

\dRs+

-- ok - with lsn = NONE
ALTER SUBSCRIPTION regress_testsub SKIP (lsn = NONE);

-- fail
ALTER SUBSCRIPTION regress_testsub SKIP (lsn = '0/0');
```

期望文件里对应着三样东西：`\dRs+` 表里多一列 Skip LSN、`lsn = NONE` 静默通过、`0/0` 报错。看 `src/test/regress/expected/subscription.out` 的原文：

```text
# src/test/regress/expected/subscription.out:203-215
ALTER SUBSCRIPTION regress_testsub SKIP (lsn = '0/12345');
\dRs+
                                                                                                                     List of subscriptions
      Name       |           Owner           | Enabled |     Publication     | Binary | Streaming | Two-phase commit | Disable on error | Origin | Password required | Run as owner? | Failover | Synchronous commit |           Conninfo           | Skip LSN
-----------------+---------------------------+---------+---------------------+--------+-----------+------------------+------------------+--------+-------------------+---------------+----------+--------------------+------------------------------+----------
 regress_testsub | regress_subscription_user | f       | {testpub2,testpub3} | f      | parallel  | d                | f                | any    | t                 | f             | f        | off                | dbname=regress_doesnotexist2 | 0/12345
(1 row)

-- ok - with lsn = NONE
ALTER SUBSCRIPTION regress_testsub SKIP (lsn = NONE);
-- fail
ALTER SUBSCRIPTION regress_testsub SKIP (lsn = '0/0');
ERROR:  invalid WAL location (LSN): 0/0
```

这段期望值得多看一眼：`Skip LSN` 是 `\dRs+` 视图里的一列，`0/0` 的报错文案是 `invalid WAL location (LSN): 0/0`（`src/test/regress/expected/subscription.out`，在引文末行之后）。报错是从选项解析里抛出来的，解析代码在 `parse_subscription_options`：

```c
// src/backend/commands/subscriptioncmds.c:333-359
		else if (IsSet(supported_opts, SUBOPT_LSN) &&
				 strcmp(defel->defname, "lsn") == 0)
		{
			char	   *lsn_str = defGetString(defel);
			XLogRecPtr	lsn;

			if (IsSet(opts->specified_opts, SUBOPT_LSN))
				errorConflictingDefElem(defel, pstate);

			/* Setting lsn = NONE is treated as resetting LSN */
			if (strcmp(lsn_str, "none") == 0)
				lsn = InvalidXLogRecPtr;
			else
			{
				/* Parse the argument as LSN */
				lsn = DatumGetLSN(DirectFunctionCall1(pg_lsn_in,
													  CStringGetDatum(lsn_str)));

				if (XLogRecPtrIsInvalid(lsn))
					ereport(ERROR,
							(errcode(ERRCODE_INVALID_PARAMETER_VALUE),
							 errmsg("invalid WAL location (LSN): %s", lsn_str)));
			}

			opts->specified_opts |= SUBOPT_LSN;
			opts->lsn = lsn;
		}
```

选项白名单、重复选项报错、`lsn = NONE` 当复位处理、非法 LSN 报错——行为 A 要钉的每一件事都在这一段里。R 的新选项照这里的样子加一个分支，每条报错文案逐字核准，它将来就是用户看到的东西。

行为 A 在 regress 里的边界也要说清：pg_regress 是单实例世界，没有「发布端加订阅端」的拓扑；更要命的是 apply worker 是异步后台进程，产出不可逐字节比对。把异步行为塞进逐字节期望，等于把上一篇好不容易钉死的世界重新打湿。

## 行为 B：subscription TAP 的端到端剧本

端到端用例落进 `src/test/subscription/t/`，一个新文件。下面这段是**示意**——需求 R 的新 TAP 文件骨架，树里没有这个文件，抄的时候要从 `035_conflicts.pl` 的形状出发：

```perl
# 这是示意：需求 R 的新 TAP 文件骨架，树里没有这个文件
use strict;
use warnings FATAL => 'all';
use PostgreSQL::Test::Cluster;
use PostgreSQL::Test::Utils;
use Test::More;

# 1. 拓扑：发布端 + 订阅端（抄 035 的开头）
my $publisher = PostgreSQL::Test::Cluster->new('publisher');
$publisher->init(allows_streaming => 'logical');
$publisher->start;
my $subscriber = PostgreSQL::Test::Cluster->new('subscriber');
$subscriber->init;
$subscriber->start;

# 2. 制造冲突：订阅端先插同键数据，发布端再推一行同键不同值
$subscriber->safe_psql('postgres', "INSERT INTO conf_tab VALUES (2,2,2)");
my $log_offset = -s $subscriber->logfile;
$publisher->safe_psql('postgres', "INSERT INTO conf_tab VALUES (2,3,4)");

# 3. 断言 worker 没停：等日志、等订阅仍 enabled、等冲突计数 +1
$subscriber->wait_for_log(
    qr/conflict detected on relation "public.conf_tab"/, $log_offset);

# 4. 断言复制继续：发布端插一条非冲突行，订阅端收得到
$publisher->safe_psql('postgres', "INSERT INTO conf_tab VALUES (9,9,9)");
$publisher->wait_for_catchup('sub');
```

整条用例的时序，三泳道画出来是这样：

```mermaid
sequenceDiagram
    autonumber
    participant P as 发布端
    participant W as apply worker
    participant T as 测试进程

    T->>T: 起两个节点 建同构表
    T->>P: CREATE PUBLICATION
    T->>T: CREATE SUBSCRIPTION 后等初始同步
    T->>T: 订阅端预插同键行 记日志偏移量
    P->>P: INSERT 同键不同值
    P->>W: 发出该事务的变更
    W->>W: apply 撞唯一索引
    W->>W: R 的自动跳过路径 接着处理后续事务
    T->>W: wait_for_log 等冲突日志
    T->>W: poll_query_until 等订阅仍 enabled
    T->>W: poll_query_until 等冲突计数 +1
    P->>P: INSERT 一条不冲突的行
    W->>W: 正常 apply
    T->>P: wait_for_catchup
    T->>W: 数订阅端行数
```

骨架每一段都有树里的现成样板：拓扑抄 035 的开头，制造冲突抄 `src/test/subscription/t/035_conflicts.pl`，等日志抄 `src/test/subscription/t/035_conflicts.pl:wait_for_log`（实现是 `src/test/perl/PostgreSQL/Test/Cluster.pm:wait_for_log`）。

`wait_for_log` 的实现值得整段读一遍，它的偏移量语义决定断言怎么写：

```perl
# src/test/perl/PostgreSQL/Test/Cluster.pm:3498-3520
sub wait_for_log
{
	my ($self, $regexp, $offset) = @_;
	$offset = 0 unless defined $offset;

	my $max_attempts = 10 * $PostgreSQL::Test::Utils::timeout_default;
	my $attempts = 0;

	while ($attempts < $max_attempts)
	{
		my $log =
		  PostgreSQL::Test::Utils::slurp_file($self->logfile, $offset);

		return $offset + length($log) if ($log =~ m/$regexp/);

		# Wait 0.1 second before retrying.
		usleep(100_000);

		$attempts++;
	}

	croak "timed out waiting for match: $regexp";
}
```

三个要点。返回值是**当前日志总长**——029 里 `src/test/subscription/t/029_on_error.pl:test_skip_lsn` 那个 `$offset = $node_subscriber->wait_for_log(...)` 赋值就是在接链：下一次日志断言从这次的末尾接着看，不会重复扫旧内容。

重试间隔 0.1 秒，上限是 `10 * timeout_default`。超时不返回假，直接 `croak` 让用例死在那——日志断言失败没有中间态。

查询面轮询是另一件工具。`poll_query_until`（`src/test/perl/PostgreSQL/Test/Cluster.pm:poll_query_until`）的循环体长这样：

```perl
# src/test/perl/PostgreSQL/Test/Cluster.pm:2700-2722
	my $max_attempts = 10 * $PostgreSQL::Test::Utils::timeout_default;
	my $attempts = 0;

	while ($attempts < $max_attempts)
	{
		my $result = IPC::Run::run $cmd,
		  '<' => \$query,
		  '>' => \$stdout,
		  '2>' => \$stderr;

		chomp($stdout);
		chomp($stderr);

		if ($stdout eq $expected && $stderr eq '')
		{
			return 1;
		}

		# Wait 0.1 second before retrying.
		usleep(100_000);

		$attempts++;
	}
```

它跑 psql、拿 stdout 与期望值做字符串比对，期望值不传时默认 `'t'`（`src/test/perl/PostgreSQL/Test/Cluster.pm:poll_query_until`）——所以样板里的查询都写成 `SELECT 条件` 的布尔形。

超时上限同一个来源：`timeout_default` 默认 180 秒（`src/test/perl/PostgreSQL/Test/Utils.pm`），环境变量 `PG_TEST_TIMEOUT_DEFAULT` 可调。慢机器上放宽的是这个预算，不是把等待次数写死。

断言有三组。第一组**日志**，同上。第二组**计数**——026 的现成形状是「等 apply 错误与冲突计数同时出现」：

```perl
# src/test/subscription/t/026_stats.pl:95-105
	# Wait for the subscriber to report both an apply error and an
	# insert_exists conflict.
	$node_subscriber->poll_query_until(
		$db,
		qq[
	SELECT apply_error_count > 0 AND confl_insert_exists > 0
	FROM pg_stat_subscription_stats
	WHERE subname = '$sub_name'
	])
	  or die
	  qq(Timed out while waiting for apply error and insert_exists conflict for subscription '$sub_name');
```

多列一起断言时，026 把结果整行比字符串（`src/test/subscription/t/026_stats.pl:safe_psql`），期望写成 `t|t|t|t|t`：

```perl
# src/test/subscription/t/026_stats.pl:143-156
# Apply errors, sync errors, and conflicts are > 0 and stats_reset timestamp is NULL
is( $node_subscriber->safe_psql(
		$db,
		qq(SELECT apply_error_count > 0,
	sync_error_count > 0,
	confl_insert_exists > 0,
	confl_delete_missing > 0,
	stats_reset IS NULL
	FROM pg_stat_subscription_stats
	WHERE subname = '$sub1_name')
	),
	qq(t|t|t|t|t),
	qq(Check that apply errors, sync errors, and conflicts are > 0 and stats_reset is NULL for subscription '$sub1_name'.)
);
```

R 的世界里计数断言要翻过来：worker **不停**（`subenabled` 保持 TRUE，与 `src/test/subscription/t/029_on_error.pl:test_skip_lsn` 那句「等订阅已停」形成精确对照），同时冲突计数照样 +1——跳过是行为，不是隐身。多列断言在这里正合适：一行 `t|t|t` 同时钉住「没停、照冲突、照计数」三件事。

第三组**复制继续**：发布端随后插一条非冲突行，轮询订阅端查到它。R 的用例把这套判据接在自动跳过后面——跳过之后的世界必须继续转，这是这类功能最容易漏测的部分。

## 行为 C：参数生效的时序

现有 SKIP 的参数处理在 `AlterSubscription()` 的 `ALTER_SUBSCRIPTION_SKIP` 分支，`AlterSubscription()` 只按 `SUBOPT_LSN` 解析选项，`subscriptioncmds.c:AlterSubscription` 那句注释写明当时只认 LSN——R 加的新选项走的是同一条 ALTER 路径。

这个分支比「写个目录字段」多一步校验，值得整段读：

```c
// src/backend/commands/subscriptioncmds.c:1548-1577
		case ALTER_SUBSCRIPTION_SKIP:
			{
				parse_subscription_options(pstate, stmt->options, SUBOPT_LSN, &opts);

				/* ALTER SUBSCRIPTION ... SKIP supports only LSN option */
				Assert(IsSet(opts.specified_opts, SUBOPT_LSN));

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

给定的 LSN 必须大于复制 origin 已推进的位置，否则报错。这条校验本身就是行为 A 的一句用例素材——不过它守的是 LSN 语义，行为 C 关心的是另一件事：ALTER 发出之后，**运行中**的 worker 何时按新参数行事。

生效链路走的是失效消息。ALTER 提交，`pg_subscription` 的目录更新让相关 syscache 失效；apply worker 在两个空闲点消费失效消息并重读订阅。

一处是 apply 循环里没在处理事务时（`src/backend/replication/logical/worker.c:LogicalRepApplyLoop`），另一处是每个事务提交的收尾处（`apply_handle_commit_internal`）。两处都调用 `maybe_reread_subscription`，把 `MySubscription` 换成重读后的新值。

新的 `skiplsn` 在哪里被消费？答案是下一条 BEGIN 消息：

```c
// src/backend/replication/logical/worker.c:1001-1019
static void
apply_handle_begin(StringInfo s)
{
	LogicalRepBeginData begin_data;

	/* There must not be an active streaming transaction. */
	Assert(!TransactionIdIsValid(stream_xid));

	logicalrep_read_begin(s, &begin_data);
	set_apply_error_context_xact(begin_data.xid, begin_data.final_lsn);

	remote_final_lsn = begin_data.final_lsn;

	maybe_start_skipping_changes(begin_data.final_lsn);

	in_remote_transaction = true;

	pgstat_report_activity(STATE_RUNNING, NULL);
}
```

发布端在 BEGIN 消息里带上该事务的结束 LSN（`final_lsn`），worker 在这一行对上 `subskiplsn` 就进入跳过状态。整条链画出来：

```mermaid
sequenceDiagram
    autonumber
    participant OPS as 运维会话
    participant SUB as 订阅端实例
    participant W as apply worker
    participant P as 发布端

    OPS->>SUB: ALTER SUBSCRIPTION sub SKIP (lsn = ...)
    SUB->>SUB: 校验 LSN 写入 subskiplsn
    SUB->>W: syscache 失效消息
    W->>W: 事务间隙消费失效消息 重读订阅
    P->>W: BEGIN 携带 final_lsn
    W->>W: final_lsn 命中 subskiplsn 进入跳过
    W->>W: 丢弃变更到 COMMIT 日志 completed skipping
    W->>W: 清 subskiplsn
```

测试要钉的就是这张图的时间属性：ALTER 之后，最迟从哪个事务起，worker 必须按新参数行事。写法是老规矩——条件驱动的等待。改动选项后 `poll_query_until` 轮询某个可观测面，等条件成立再断言下游行为。

可观测面要挑得准。`subskiplsn` 在 `pg_subscription` 里可以直接查，它反映的是目录已更新；但「worker 已重读」没有直接信号，间接判据是日志。

029 用的就是 `src/test/subscription/t/029_on_error.pl:test_skip_lsn` 那条 `completed skipping transaction` 日志。行为 C 的用例以日志为界：日志没出现，就还不能断言下游行为。

固定 sleep 在这里比在别处更危险——apply worker 的反应时间横跨数量级。失效消息的消费点在事务间隙，事务来得快慢不由测试控制，`sleep 1` 要么浪费、要么不够。

## 行为 D：跳过的原子性

这是 R 最值得多写一个用例的地方。跳过的语义树里有一段现成的权威注释，就在 skip 状态变量的头顶上：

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

这段注释把测试要钉的每条语义都列全了，一共四条。

第一，**一旦开始跳，跳满整个事务**——中途改订阅、清 `subskiplsn` 都不停。原子性的正语义。

第二，流式事务里**照常接收、照常 spool**，跳过只作用于 apply 阶段。也就是说流式事务的用例要能区分「没收到」与「收到但没 apply」。

第三，`subskiplsn` 在**成功跳完**或**正常 apply 完一个非空事务**后清掉。后半个条件防的是配错 LSN 的残留——配了一个永远不出现的 LSN，下一个正常事务会把它带走。

第四，**parallel apply worker 下流式事务跳不了**，因为拿不到事务开始前的 finish LSN；所以设了 skip LSN 时索性不起并行 worker。R 的用例要么把 `streaming` 关掉，要么为 parallel 模式补一个对应用例——这四条里每一条都是一行断言。

入口函数把「怎么进入跳过」写得很直白：

```c
// src/backend/replication/logical/worker.c:4937-4959
static void
maybe_start_skipping_changes(XLogRecPtr finish_lsn)
{
	Assert(!is_skipping_changes());
	Assert(!in_remote_transaction);
	Assert(!in_streamed_transaction);

	/*
	 * Quick return if it's not requested to skip this transaction. This
	 * function is called for every remote transaction and we assume that
	 * skipping the transaction is not used often.
	 */
	if (likely(XLogRecPtrIsInvalid(MySubscription->skiplsn) ||
			   MySubscription->skiplsn != finish_lsn))
		return;

	/* Start skipping all changes of this transaction */
	skip_xact_finish_lsn = finish_lsn;

	ereport(LOG,
			errmsg("logical replication starts skipping transaction at LSN %X/%X",
				   LSN_FORMAT_ARGS(skip_xact_finish_lsn)));
}
```

每个远端事务的 BEGIN 都要过这道检查，不命中就快速返回。收尾在提交处：

```c
// src/backend/replication/logical/worker.c:2274-2304
static void
apply_handle_commit_internal(LogicalRepCommitData *commit_data)
{
	if (is_skipping_changes())
	{
		stop_skipping_changes();

		/*
		 * Start a new transaction to clear the subskiplsn, if not started
		 * yet.
		 */
		if (!IsTransactionState())
			StartTransactionCommand();
	}

	if (IsTransactionState())
	{
		/*
		 * The transaction is either non-empty or skipped, so we clear the
		 * subskiplsn.
		 */
		clear_subscription_skip_lsn(commit_data->commit_lsn);

		/*
		 * Update origin state so we can restart streaming from correct
		 * position in case of crash.
		 */
		replorigin_session_origin_lsn = commit_data->end_lsn;
		replorigin_session_origin_timestamp = commit_data->committime;

		CommitTransactionCommand();
```

失败注入不需要模块，但**边界断言要自己想到**。「跳过多少」的语义只有用多事务序列才能钉住：发布端连发三个事务——第一个制造冲突、第二三个是干净事务。用例断言：冲突被跳过、订阅端最终三行里有两行落地、缺失的恰是冲突事务的那些行。骨架是示意，树里没有这个文件：

```perl
# 这是示意：行为 D 的三事务序列用例骨架，树里没有这个文件
# 1. 第一个事务：撞键，应被整体跳过
$publisher->safe_psql('postgres',
    "INSERT INTO conf_tab VALUES (2,3,4)");    # 订阅端已有 a=2

# 2. 第二三个事务：干净事务，必须照常落地
$publisher->safe_psql('postgres', "INSERT INTO conf_tab VALUES (5,5,5)");
$publisher->safe_psql('postgres', "INSERT INTO conf_tab VALUES (6,6,6)");

# 3. 等复制追上后断言：跳过的是整个冲突事务，不是它的某一条语句
$publisher->wait_for_catchup('sub');
my $rows = $subscriber->safe_psql('postgres',
    "SELECT a FROM conf_tab ORDER BY a");
is($rows, qq(1
5
6), 'conflicting txn skipped whole, clean txns applied');
```

如果实现成了「跳过冲突语句」，第二个事务里与冲突行相干的语句也会跟着丢，`$rows` 的断言立刻翻红。一个用例只测「冲突行不见了」是抓不住这个错的。

用例还要覆盖注释里的第三条：跳完后 `subskiplsn` 必须清零（轮询 `subskiplsn = '0/0'`，形状抄 `src/test/subscription/t/029_on_error.pl:test_skip_lsn`）。这一步是「跳过完成」的目录侧信号，与日志侧的 `completed skipping transaction` 互补。

## 跑核：单跑一个文件，把输出读回来

单文件调试用 `PROVE_TESTS`：在 `src/test/subscription/` 目录下

```
make check PROVE_TESTS='t/035_conflicts.pl'
```

只跑指定脚本，临时实例照旧全套起停。这个开关是构建系统内建的支持，`prove_check` 的定义在 `src/Makefile.global.in`：

```make
# src/Makefile.global.in:492-504
define prove_check
echo "# +++ tap check in $(subdir) +++" && \
rm -rf '$(CURDIR)'/tmp_check && \
$(MKDIR_P) '$(CURDIR)'/tmp_check && \
cd $(srcdir) && \
   TESTLOGDIR='$(CURDIR)/tmp_check/log' \
   TESTDATADIR='$(CURDIR)/tmp_check' \
   $(with_temp_install) \
   PGPORT='6$(DEF_PGPORT)' top_builddir='$(CURDIR)/$(top_builddir)' \
   PG_REGRESS='$(CURDIR)/$(top_builddir)/src/test/regress/pg_regress' \
   share_contrib_dir='$(abs_top_builddir)/tmp_install$(datadir)/$(datamoduledir)' \
   $(PROVE) $(PG_PROVE_FLAGS) $(PROVE_FLAGS) $(if $(PROVE_TESTS),$(PROVE_TESTS),t/*.pl)
endef
```

最后那行的 `$(if $(PROVE_TESTS),...)` 就是开关本体：设了就跑指定文件，没设就扫全目录。`subscription` 套件自己的挂接只有一行——`src/test/subscription/Makefile:check` 的 `check:` 目标调 `$(prove_check)`：

```make
# src/test/subscription/Makefile:16-23
EXTRA_INSTALL = contrib/hstore \
	src/test/modules/injection_points

export with_icu
export enable_injection_points

check:
	$(prove_check)
```

顺手注意 `EXTRA_INSTALL` 那两行：这棵套件把 injection_points 扩展装进了临时实例——032 那个用例的依赖就在这里喂。新 TAP 文件若不依赖扩展，什么都不用加；若依赖，加进这份清单。

跑完之后证据在两处。TAP 的落点是 `tmp_check/log`（`TESTLOGDIR` 指定的目录）：prove 的终端输出折成一行状态，脚本自己的输出与各节点日志都在这个目录下，怎么读归 TAP 那篇的排查表。

行为 B 的用例要多看一样——订阅端日志（`tmp_check/log/` 下订阅节点的 `.log`）：冲突与跳过的每一行都在里面。日志断言超时的时候，先去那里确认冲突到底打没打出来。

regress 侧的证据是另一套：`results/` 与 `regression.diffs`，读法在 pg_regress 那篇。

定稿前慢机器重跑三轮——订阅套件的 flaky 几乎全在等待条件上：写窄了，断言等不齐，偶发红；写宽了，该红的没红，回归被盖住。三轮重跑抓的是第一类；第二类要靠「先红一次」。

先红一次的办法很具体：把内核里自动跳过的命中条件临时改成恒不命中，再跑新用例——`wait_for_log` 等不到跳过日志而超时，`subenabled` 的断言翻红，计数断言停在 0。一个从没红过的测试什么都没证明；红过、再转绿，这份用例才算跟它要抓的 bug 见过面。

## 从需求到 commit 的六步清单

把上面四段行为与跑核收拢，从需求进来到 commit 落树的完整路径是：

```mermaid
flowchart TB
    S0["需求进来"] --> S1["拆行为<br/>SQL 面 / 端到端 / 时序 / 原子性"]
    S1 --> S2["过选型表定引擎<br/>零份额也是结论"]
    S2 --> S3["找同类样板抄骨架<br/>拓扑 等待 日志 断言各有出处"]
    S3 --> S4["写用例<br/>等待写成条件 边界断言想全"]
    S4 --> S5["跑核<br/>PROVE_TESTS 单跑 读日志核准输出"]
    S5 --> S6["先红一次再转绿"]
    S6 --> S7["commit<br/>用例与实现同一笔进树"]
```

1. **拆行为，逐段标出行为类型。** R 拆成 A/B/C/D 四段，每段问一句「这是 SQL 面、端到端语义、并发时序，还是原子性」。
2. **过选型表，定下每段的引擎。** A 进 regress，B/C/D 进 subscription TAP；isolation 与 modules 零份额。零份额要给出判据，像「失败面能否从外部确定性制造」这样能落的一句话。
3. **找同类样板，把骨架抄对。** 拓扑抄 `src/test/subscription/t/035_conflicts.pl:new`，等待抄 `src/test/subscription/t/029_on_error.pl:test_skip_lsn`，日志抄 `src/test/subscription/t/029_on_error.pl:new`；连配置也要抄——`track_commit_timestamp` 这类开关影响日志内容。
4. **把等待写成条件，把边界断言想全。** 固定 sleep 一律换成 `poll_query_until`；「跳过多少」用多事务序列钉住，不靠单条用例。
5. **跑核一次，把输出逐行核准。** `make check PROVE_TESTS='t/<新文件>.pl'`，读 `tmp_check/log` 下订阅端日志，核准每行输出再定稿——期望核准的手艺，从 regress 一路用到这里。
6. **让它先红一次，再让它转绿。** 注释掉内核里的跳过逻辑再跑 TAP 用例——日志断言应该超时、订阅未停的断言应该翻红。

这份清单能迁移到任何复制类需求：变的只是拆出来的行为类型，流程原样可用。

读完这一篇，四套引擎的版图就合上了：regress 管 SQL 语句层的期望比对，isolation 管交错下的并发行为，TAP 管工具与集群拓扑，modules 给前三套递上够到内核内部的钩子。

版图的社区侧还没展开：一个补丁发到邮件列表后，cfbot 怎么跑它、flaky 怎么被标记与处理、测试进主线要过哪道门槛——那是系列 P2 篇目（社区 CI 与补丁的测试门槛）的内容，等它落地再续。

往前翻：[test modules：测试自用的内核设施](../testing-modules-facilities/index.md) 讲的是钩子从哪来；从[测试引擎版图](../testing-engine-map/index.md)读起，是这一段的入口。
