---
description: "上游表同步不执行任何用户 DDL:协议里没有 DDL 消息,本地表必须预先存在。拆 REL_18_7 tablesync 全流程——订阅 DDL 写台账拉起 worker、copy 的快照合同与持久槽、握手状态机,以及 DDL 在 copy 前/中/catchup 三个窗口相遇时的真实后果。"
tldr: "DDL 不在表同步的任何一步执行:建表是订阅前的事,能触发同步的只有订阅自己的 DDL。tablesync worker 全程只做数据搬运和目录台账;DDL 与同步只在三个窗口相遇,各有各的后果。"
difficulty: 3
---

# 表同步：DDL 在哪一步执行

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,以「DDL 在表同步的哪一步执行」为线索,对 REL_18_7 tablesync.c 做全流程拆解,覆盖入口台账、copy 快照合同、握手状态机与三个 DDL 窗口 | 2026-12-16 |
| growdu | 2026-12-23 复查重写至深稿基准:补状态常量与落盘/内存归属、worker 配额、权限与 RLS 前置关卡、崩溃恢复两出口、two_phase 待定等待、REFRESH 摘表全链证据;新增状态机/两侧协作/窗口时序三张图;收尾改窗口速查表并接上下一篇 | 2026-12-23 |

> 订阅刚加了一张新表,第一反应往往是找「它建表的语句在哪执行的」——把 tablesync.c 翻一遍会扑空:那里面根本没有 DDL。本文回答三个问题:表同步的入口是谁、tablesync worker 全程真正执行了什么、以及 DDL 与表同步每一次相遇发生在哪个窗口、后果是什么。前置:
>
> - [订阅端 apply 与 DDL 同步：远端事务怎么在本地重放](./learning-path/23-subscription-apply-and-ddl-sync.md)——表同步两阶段的状态机概览在那篇 §9-15,本文不再重复状态定义,只往 worker 内部与 DDL 交互处深挖
> - [锁层级：三级锁与八级锁全景](../../L05-access-transam/postgresql-lock-levels/index.html)——本文 §3 的「互堵」分析用那张八级冲突矩阵
> - [锁与一致性：apply 端的接缝](../../L05-access-transam/postgresql-lock-consistency-apply/index.html)——apply 侧锁语义的姊妹篇,本文是其视角在 tablesync 上的延伸

## 0. 问题:从 CREATE PUBLICATION 到追平,DDL 落进哪些窗口

先把问题立住。发布端 `CREATE PUBLICATION` 完成那一刻起,到订阅端所有表置 READY 之前,中间隔着整条表同步路径。大表 copy 数小时并不稀奇,这段时间里两端都可能有人执行 DDL。

本文的问题:DDL 落在哪些窗口里,各自出什么事。先给两个可以当场核对的事实。逻辑复制协议的消息类型枚举一共十九种,没有一种是 DDL(`src/include/replication/logicalproto.h:LogicalRepMsgType`);tablesync.c 全文 1827 行,没有一行执行 ProcessUtility,连建表语句的影子都没有。

所以上游的契约是:本地表必须预先存在,建表是订阅者在订阅之前自己完成的事——手工执行、pg_dump/restore,或未来某个 DDL 同步系统。主线章已把协议层证据钉死,本文不重复;仓库里三份 DDL 同步设计稿也都把「tablesync worker 不处理 DDL」写成硬决策(§7)。

于是「DDL 与表同步的相遇」按时间轴只有三个窗口:copy 之前、copy 进行中、catchup。另有一类不看时间轴的:订阅自己的 DDL(CREATE/ALTER SUBSCRIPTION),它随时可能进来。本文按窗口逐个走,每个窗口给状态机证据、时序图和后果。

读者起点:知道订阅/发布的基本概念,读过主线章 23 的状态机概览(INIT 到 READY 七态)。不需要读过 tablesync.c。

## 1. 台账:窗口的坐标系

表同步全程由一张台账驱动:`pg_subscription_rel`,每张订阅的表一行,`srsubstate` 记状态、`srsublsn` 记状态变更的远端 LSN。状态常量的定义连同那句关键的分组注释在目录头文件里:

```c
/* src/include/catalog/pg_subscription_rel.h:62-74 */
#define SUBREL_STATE_INIT		'i' /* initializing (sublsn NULL) */
#define SUBREL_STATE_DATASYNC	'd' /* data is being synchronized (sublsn
									 * NULL) */
#define SUBREL_STATE_FINISHEDCOPY 'f'	/* tablesync copy phase is completed
										 * (sublsn NULL) */
#define SUBREL_STATE_SYNCDONE	's' /* synchronization finished in front of
									 * apply (sublsn set) */
#define SUBREL_STATE_READY		'r' /* ready (sublsn set) */

/* These are never stored in the catalog, we only use them for IPC. */
#define SUBREL_STATE_UNKNOWN	'\0'	/* unknown state */
#define SUBREL_STATE_SYNCWAIT	'w' /* waiting for sync */
#define SUBREL_STATE_CATCHUP	'c' /* catching up with apply */
```

状态分两组。INIT/DATASYNC/FINISHEDCOPY/SYNCDONE/READY 五个落盘;UNKNOWN/SYNCWAIT/CATCHUP 三个只在共享内存里,注释写明 never stored in the catalog——它们只是 worker 之间握手的信号。

这个分组决定了崩溃恢复能靠什么:落盘的状态丢了能查出来,内存的状态丢了就重来一遍。也决定了排障先看哪里:任何时刻,`select srrelid, srsubstate from pg_subscription_rel` 都是表同步现场的第一手记录。

写入台账的是订阅自己的 DDL。`CREATE SUBSCRIPTION` 连上发布端校验 publication、抓表清单,按 copy_data 决定初始状态,一行一张表落账(`src/backend/commands/subscriptioncmds.c:CreateSubscription`):

```c
/* src/backend/commands/subscriptioncmds.c:753-777 */
			/*
			 * Set sync state based on if we were asked to do data copy or
			 * not.
			 */
			table_state = opts.copy_data ? SUBREL_STATE_INIT : SUBREL_STATE_READY;

			/*
			 * Get the table list from publisher and build local table status
			 * info.
			 */
			tables = fetch_table_list(wrconn, publications);
			foreach(lc, tables)
			{
				RangeVar   *rv = (RangeVar *) lfirst(lc);
				Oid			relid;

				relid = RangeVarGetRelid(rv, AccessShareLock, false);

				/* Check that the relation can be replicated into. */
				CheckSubscriptionTargetRel(relid, rv->schemaname,
										   rv->relname);

				AddSubscriptionRelState(subid, relid, table_state,
										InvalidXLogRecPtr, true);
			}
```

`copy_data=true`(默认)→ INIT;false → 直接 READY,这张表根本没有初始同步。REFRESH 路径同款,只多一道增量判断:表已在台账里(bsearch 命中)就不重复登记(`src/backend/commands/subscriptioncmds.c:AlterSubscription_refresh`):

```c
/* src/backend/commands/subscriptioncmds.c:941-950 */
			if (!bsearch(&relid, subrel_local_oids,
						 subrel_count, sizeof(Oid), oid_cmp))
			{
				AddSubscriptionRelState(sub->oid, relid,
										copy_data ? SUBREL_STATE_INIT : SUBREL_STATE_READY,
										InvalidXLogRecPtr, true);
				ereport(DEBUG1,
						(errmsg_internal("table \"%s.%s\" added to subscription \"%s\"",
										 rv->schemaname, rv->relname, sub->name)));
			}
```

消费台账的是 apply worker 的主循环:不在远端事务里的每一轮空闲都跑一遍 process_syncing_tables(`src/backend/replication/logical/worker.c:LogicalRepApplyLoop`),发现 INIT 且 worker 配额有空,就拉起一张表的 tablesync worker。

配额上限是 max_sync_workers_per_subscription,默认 2(`src/backend/replication/logical/launcher.c:max_sync_workers_per_subscription`);到顶时静默返回,下轮再试:

```c
/* src/backend/replication/logical/launcher.c:404-413 */
	/*
	 * We don't allow to invoke more sync workers once we have reached the
	 * sync worker limit per subscription. So, just return silently as we
	 * might get here because of an otherwise harmless race condition.
	 */
	if (is_tablesync_worker && nsyncworkers >= max_sync_workers_per_subscription)
	{
		LWLockRelease(LogicalRepWorkerLock);
		return false;
	}
```

这一节给后面所有窗口定好对应关系:窗口一对应台账停在 INIT/DATASYNC,窗口二对应 DATASYNC/FINISHEDCOPY,窗口三对应 SYNCWAIT/CATCHUP/SYNCDONE。全流程的状态机一张图收拢,边上标了每步的驱动方:

```mermaid
stateDiagram-v2
    state "INIT 'i'(落盘)" as INIT
    state "DATASYNC 'd'(落盘)" as DS
    state "FINISHEDCOPY 'f'(落盘)" as FC
    state "SYNCWAIT 'w'(仅内存)" as SW
    state "CATCHUP 'c'(仅内存)" as CU
    state "SYNCDONE 's'(落盘)" as SD
    state "READY 'r'(落盘)" as RD

    [*] --> INIT: 订阅 DDL 写台账
    INIT --> DS: tablesync worker 开 copy 事务
    DS --> DS: copy 中途崩溃:重入删槽重搬
    DS --> FC: copy 完成,数据与状态同事务落账
    FC --> SW: 共享内存置位,睡等 leader 发话
    SW --> CU: leader 在事务间隙翻状态,坐标取 Max
    CU --> SD: 追到坐标,落账并删发布端槽
    SD --> RD: apply 过坐标,置 READY 并删 origin
    RD --> [*]
```

两条边值得停一下。DATASYNC 的自环是崩溃重入,§4 展开;FC 到 SW 这一步不落盘——状态只在共享内存里翻转,台账上那行还停在 'f',等 apply worker 过了坐标才由它落成 's' 再落 'r'。

## 2. 窗口一:copy 之前——三道关卡

### 2.1 worker 起步:台账说了算

tablesync worker 一进来先读台账,决定自己要不要干活(`src/backend/replication/logical/tablesync.c:LogicalRepSyncTableStart`):

```c
/* src/backend/replication/logical/tablesync.c:1334-1340 */
	/* Check the state of the table synchronization. */
	StartTransactionCommand();
	relstate = GetSubscriptionRelState(MyLogicalRepWorker->subid,
									   MyLogicalRepWorker->relid,
									   &relstate_lsn);
	CommitTransactionCommand();
```

状态已是 SYNCDONE/READY/UNKNOWN(比如 REFRESH 刚把这张表摘出台账)→ 直接退出。UNKNOWN 早退正是「worker 干活干到一半,表被 REFRESH 摘了」的出口:worker 不需要知道谁改了台账,台账说没活干就走(§6)。

### 2.2 第一道关卡:表存在吗

目录写入之后,worker 要打开它要搬运的目标表(`src/backend/replication/logical/tablesync.c:LogicalRepSyncTableStart`):

```c
/* src/backend/replication/logical/tablesync.c:1460-1468 */
	StartTransactionCommand();

	/*
	 * Use a standard write lock here. It might be better to disallow access
	 * to the table while it's being synchronized. But we don't want to block
	 * the main apply process from working and it has to open the relation in
	 * RowExclusiveLock when remapping remote relation id to local one.
	 */
	rel = table_open(MyLogicalRepWorker->relid, RowExclusiveLock);
```

这段注释有两个信息。其一,本地表不存在,`table_open` 直接报错:worker 上报订阅错误后退出,台账停在 'd',apply worker 稍后重拉——循环到有人把表建出来为止。上游没有任何机制替你建表。

其二,锁只拿 RowExclusiveLock。注释明说了理由:强锁固然能隔离同步窗口,但会挡住 leader apply worker 重开表映射。同步期间不挡增量 apply 的优先级更高,这个选择在 §3 的互堵分析里还会回来。

重试的节奏源码也写明了。拉起同一张表的 worker 之前至少等一个 wal_retrieve_retry_interval(`src/backend/replication/logical/tablesync.c`):

```c
/* src/backend/replication/logical/tablesync.c:396-408 */
/*
 * Handle table synchronization cooperation from the apply worker.
 *
 * Walk over all subscription tables that are individually tracked by the
 * apply process (currently, all that have state other than
 * SUBREL_STATE_READY) and manage synchronization for them.
 *
 * If there are tables that need synchronizing and are not being synchronized
 * yet, start sync workers for them (if there are free slots for sync
 * workers).  To prevent starting the sync worker for the same relation at a
 * high frequency after a failure, we store its last start time with each sync
 * state info.  We start the sync worker for the same relation after waiting
 * at least wal_retrieve_retry_interval.
```

wal_retrieve_retry_interval 默认 5000ms(`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`),可在线调小让循环快一点,但调不掉循环本身——窗口一的出口只有人工。整套循环一张图:

```mermaid
flowchart TB
    MAIN["apply worker 主循环<br/>process_syncing_tables"] --> Q{"台账有 INIT<br/>且 worker 配额有空?"}
    Q -- "配额满(默认 2)" --> SKIP["静默返回<br/>下轮再看"]
    Q -- "有空" --> GO["拉起 tablesync worker<br/>先读台账(§2.1)"]
    GO --> CHK{"三道关卡<br/>表存在 / 列对齐 / 权限与 RLS"}
    CHK -- "全过" --> COPY["进 copy 事务(§3)"]
    CHK -- "卡住" --> ERR["worker 带错退出<br/>台账停在 'd'"]
    ERR --> RET["至少等 wal_retrieve_retry_interval<br/>默认 5000ms 再拉起"]
    RET --> MAIN
```

测试套件自己也按这个契约办事。`007_ddl.pl` 在 CREATE SUBSCRIPTION 之前,先在两端各建一遍表——套件从不指望订阅端表会被自动建出来(`src/test/subscription/t/007_ddl.pl`):

```perl
# src/test/subscription/t/007_ddl.pl:19-21
my $ddl = "CREATE TABLE test1 (a int, b text);";
$node_publisher->safe_psql('postgres', $ddl);
$node_subscriber->safe_psql('postgres', $ddl);
```

### 2.3 第二道关卡:列对得上吗

表存在还不够。copy 用的列清单来自发布端目录快照——fetch_remote_table_info 的第一发查询就是查 pg_class 拿 oid、relreplident、relkind(`src/backend/replication/logical/tablesync.c:fetch_remote_table_info`):

```c
/* src/backend/replication/logical/tablesync.c:845-854 */
	appendStringInfo(&cmd, "SELECT c.oid, c.relreplident, c.relkind"
						 "  FROM pg_catalog.pg_class c"
						 "  INNER JOIN pg_catalog.pg_namespace n"
						 "        ON (c.relnamespace = n.oid)"
						 " WHERE n.nspname = %s"
						 "   AND c.relname = %s",
					 quote_literal_cstr(nspname),
					 quote_literal_cstr(relname));
	res = walrcv_exec(LogRepWorkerWalRcvConn, cmd.data,
					  lengthof(tableRow), tableRow);
```

本地按列名映射,缺列或多了不兼容的生成列,映射阶段直接报错(`src/backend/replication/logical/relation.c:logicalrep_report_missing_or_gen_attrs`):

```c
/* src/backend/replication/logical/relation.c:254-268 */
static void
logicalrep_report_missing_or_gen_attrs(LogicalRepRelation *remoterel,
									   Bitmapset *missingatts,
									   Bitmapset *generatedatts)
{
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

`missing replicated column(s)` 是表同步失败日志里最常见的错误之一。测试套件对这条报错有逐字的断言:订阅端少建两列,REFRESH 之后等日志出现这句(`src/test/subscription/t/008_diff_schema.pl:safe_psql`):

```perl
# src/test/subscription/t/008_diff_schema.pl:129-134
$node_subscriber->safe_psql('postgres',
	"ALTER SUBSCRIPTION tap_sub REFRESH PUBLICATION");

$node_subscriber->wait_for_log(
	qr/ERROR: ( [A-Z0-9]+:)? logical replication target relation "public.test_tab3" is missing replicated columns: "b", "c"/,
	$offset);
```

上游的处理方式永远是报错等人工:schema 对齐是建表者的责任,窗口一不愈合结构差异。

### 2.4 第三道关卡:权限与 RLS

表在、列齐,还可能卡在写入资格上。copy 之前 worker 检查 INSERT 权限,再检查行级安全——COPY FROM 不吃 RLS 策略,非特权角色对开了 RLS 的表直接拒绝(`src/backend/replication/logical/tablesync.c:LogicalRepSyncTableStart`):

```c
/* src/backend/replication/logical/tablesync.c:1524-1543 */
	aclresult = pg_class_aclcheck(RelationGetRelid(rel), GetUserId(),
								  ACL_INSERT);
	if (aclresult != ACLCHECK_OK)
		aclcheck_error(aclresult,
					   get_relkind_objtype(rel->rd_rel->relkind),
					   RelationGetRelationName(rel));

	/*
	 * COPY FROM does not honor RLS policies.  That is not a problem for
	 * subscriptions owned by roles with BYPASSRLS privilege (or superuser,
	 * who has it implicitly), but other roles should not be able to
	 * circumvent RLS.  Disallow logical replication into RLS enabled
	 * relations for such roles.
	 */
	if (check_enable_rls(RelationGetRelid(rel), InvalidOid, false) == RLS_ENABLED)
		ereport(ERROR,
				(errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
				 errmsg("user \"%s\" cannot replicate into relation with row-level security enabled: \"%s\"",
						GetUserNameFromId(GetUserId(), true),
						RelationGetRelationName(rel))));
```

默认情况下 copy 以表属主身份执行(`src/backend/replication/logical/tablesync.c:LogicalRepSyncTableStart`,除非订阅写了 run_as_owner=false)。三道关卡合起来,窗口一的全部失败形态都是「报错、退出、隔 5 秒再来」,台账坐标不丢。

## 3. 窗口二:copy 进行中——一个长事务的两端

### 3.1 事务边界:两端各一个

copy 的两端各有一个事务。订阅端从 table_open 之前那个 StartTransactionCommand 起,到 FINISHEDCOPY 落账后的 CommitTransactionCommand 止(`src/backend/replication/logical/tablesync.c:LogicalRepSyncTableStart`),整个搬运装在一个本地事务里:

```c
/* src/backend/replication/logical/tablesync.c:1570-1576 */
	UpdateSubscriptionRelState(MyLogicalRepWorker->subid,
							   MyLogicalRepWorker->relid,
							   SUBREL_STATE_FINISHEDCOPY,
							   MyLogicalRepWorker->relstate_lsn,
							   false);

	CommitTransactionCommand();
```

发布端同样是一个显式事务:先发 BEGIN READ ONLY ISOLATION LEVEL REPEATABLE READ,再在这个事务里建槽——先后顺序就是数据一致性的合同(`src/backend/replication/logical/tablesync.c:LogicalRepSyncTableStart`):

```c
/* src/backend/replication/logical/tablesync.c:1470-1493 */
	/*
	 * Start a transaction in the remote node in REPEATABLE READ mode.  This
	 * ensures that both the replication slot we create (see below) and the
	 * COPY are consistent with each other.
	 */
	res = walrcv_exec(LogRepWorkerWalRcvConn,
					  "BEGIN READ ONLY ISOLATION LEVEL REPEATABLE READ",
					  0, NULL);
	if (res->status != WALRCV_OK_COMMAND)
		ereport(ERROR,
				(errcode(ERRCODE_CONNECTION_FAILURE),
				 errmsg("table copy could not start transaction on publisher: %s",
						res->err)));
	walrcv_clear_result(res);

	/*
	 * Create a new permanent logical decoding slot. This slot will be used
	 * for the catchup phase after COPY is done, so tell it to use the
	 * snapshot to make the final data consistent.
	 */
	walrcv_create_slot(LogRepWorkerWalRcvConn,
					   slotname, false /* permanent */ , false /* two_phase */ ,
					   MySubscription->failover,
					   CRS_USE_SNAPSHOT, origin_startpos);
```

三个点逐字读。其一,copy 看到的世界与槽的一致性点天然对齐:不丢不重,靠的是事务快照,不是任何锁。其二,`false /* permanent */`——槽是持久的,PG 16 起改持久扛崩溃重入(§4)。

持久的代价:每张同步中的表在发布端占一个真槽、压着 WAL,直到 SYNCDONE 才删。其三,槽名由订阅 OID、表 OID 与 system_identifier 拼成,防跨集群撞名(`src/backend/replication/logical/tablesync.c`)。

### 3.2 发布端被堵:DDL 排在 copy 后面

copy 在发布端就是一条普通 COPY TO STDOUT 语句,由 walsender 执行。它拿的锁与方向有关(`src/backend/commands/copy.c:DoCopy`):

```c
/* src/backend/commands/copy.c:113-125 */
	if (stmt->relation)
	{
		LOCKMODE	lockmode = is_from ? RowExclusiveLock : AccessShareLock;
		ParseNamespaceItem *nsitem;
		RTEPermissionInfo *perminfo;
		TupleDesc	tupDesc;
		List	   *attnums;
		ListCell   *cur;

		Assert(!stmt->query);

		/* Open and lock the relation, using the appropriate lock type. */
		rel = table_openrv(stmt->relation, lockmode);
```

`is_from=false` → ACCESS SHARE,持到 copy 事务结束——整个搬运时长。于是八级矩阵上那一格生效:任何 ALTER TABLE/DROP(ACCESS EXCLUSIVE)都得排队,发一条 DDL 要等这张表搬完。反过来 DDL 先拿到锁,copy 的读也堵在后面。

大表同步窗口里随手 ALTER,是表同步期间最常见的队头阻塞事故。catalog 变更一样受限:copy 事务是 REPEATABLE READ 快照,DDL 改的目录对它不可见,但锁冲突一点不少。八级冲突矩阵的解释见[锁层级：三级锁与八级锁全景](../../L05-access-transam/postgresql-lock-levels/index.html)。

### 3.3 订阅端被堵一半:RX 与 copy 并行

订阅端 copy 事务持本地表 RowExclusiveLock(§2.2 那段注释)。本地 ALTER TABLE/TRUNCATE/DROP(AE)排在 copy 后面,要等整个搬运;而 INSERT/UPDATE/DELETE(RX)与 copy 不冲突——这正是注释里「不挡 apply worker」的同款选择。

于是同步窗口内业务写可以继续:它们照常进 WAL,由 catchup 阶段重放,不会丢。这是窗口二最重要的不对称:AE 全堵,RX 畅通,槽和 origin 兜底,最坏的结果是慢,不是错。

### 3.4 本地写入:走普通 COPY FROM 路径

字节流到了订阅端,不走协议消息分发,而是喂给真正的 COPY FROM 执行器——BeginCopyFrom 挂一个读回调,CopyFrom 走普通批量插入路径(`src/backend/replication/logical/tablesync.c:copy_table`):

```c
/* src/backend/replication/logical/tablesync.c:1271-1283 */
	pstate = make_parsestate(NULL);
	(void) addRangeTableEntryForRelation(pstate, rel, AccessShareLock,
										 NULL, false, false);

	attnamelist = make_copy_attnamelist(relmapentry);
	cstate = BeginCopyFrom(pstate, rel, NULL, NULL, false, copy_read_data, attnamelist, options);

	/* Do the copy */
	(void) CopyFrom(cstate);
	EndCopyFrom(cstate);

	logicalrep_rel_close(relmapentry, NoLock);
}
```

索引维护、去重、WAL 全按本地写入的标准语义来。回调 copy_read_data 从 walreceiver 连接收字节,凑不够就等 socket 可读,等待事件登记为 LogicalSyncData(`src/backend/replication/logical/tablesync.c:copy_read_data`)。

所以「表同步期间订阅端在干嘛」的底层实相是:一个长事务里的批量 COPY FROM。它不是 apply,没有逐条分发,也没有冲突检测——数据对不对,全押在 §3.1 的快照合同上。两侧的分工一张图:

```mermaid
flowchart LR
    subgraph PUB["发布端(源侧)"]
        TX["BEGIN READ ONLY<br/>REPEATABLE READ"] --> SLOT["建持久槽<br/>CRS_USE_SNAPSHOT"]
        SLOT --> CPO["COPY t (cols) TO STDOUT<br/>表上持 ACCESS SHARE"]
    end
    subgraph SUB["订阅端(宿侧)"]
        LED["读台账 srsubstate"] --> OPEN["table_open 持<br/>RowExclusiveLock"]
        OPEN --> CPF["BeginCopyFrom + CopyFrom<br/>单事务批量插入"]
        CPF --> FIN["FINISHEDCOPY 与数据<br/>同一事务落账"]
    end
    CPO -->|"行数据字节流<br/>等待事件 LogicalSyncData"| CPF
```

## 4. 窗口二的恢复出口:崩溃与重入

### 4.1 'd' 半路死:删槽重搬

tablesync 是长活,「干到一半死了再活过来」是常态路径。台账停在 'd' 意味着 copy 没干完,上次的槽可能还挂在发布端占着 WAL,重入先把它删掉,整个 copy 从头再来(`src/backend/replication/logical/tablesync.c:LogicalRepSyncTableStart`):

```c
/* src/backend/replication/logical/tablesync.c:1394-1408 */
	if (MyLogicalRepWorker->relstate == SUBREL_STATE_DATASYNC)
	{
		/*
		 * We have previously errored out before finishing the copy so the
		 * replication slot might exist. We want to remove the slot if it
		 * already exists and proceed.
		 *
		 * XXX We could also instead try to drop the slot, last time we failed
		 * but for that, we might need to clean up the copy state as it might
		 * be in the middle of fetching the rows. Also, if there is a network
		 * breakdown then it wouldn't have succeeded so trying it next time
		 * seems like a better bet.
		 */
		ReplicationSlotDropAtPubNode(LogRepWorkerWalRcvConn, slotname, true);
	}
```

重搬为什么安全:copy 是纯读发布端加单事务写本地,回滚即无痕。§3.1 那个「数据与 FINISHEDCOPY 同事务落账」的设计在这里兑现——崩溃要么整体回滚回 'd',要么完整推进到 'f',不存在搬了一半的中间态。

### 4.2 'f' 死在收尾前:绝不重搬

反过来,台账停在 'f' 说明 copy 已完成、只是握手前死了,数据已经落库——重搬是灾难,源码直接捡起 origin 进度续跑(`src/backend/replication/logical/tablesync.c:LogicalRepSyncTableStart`):

```c
/* src/backend/replication/logical/tablesync.c:1409-1429 */
	else if (MyLogicalRepWorker->relstate == SUBREL_STATE_FINISHEDCOPY)
	{
		/*
		 * The COPY phase was previously done, but tablesync then crashed
		 * before it was able to finish normally.
		 */
		StartTransactionCommand();

		/*
		 * The origin tracking name must already exist. It was created first
		 * time this tablesync was launched.
		 */
		originid = replorigin_by_name(originname, false);
		replorigin_session_setup(originid, 0);
		replorigin_session_origin = originid;
		*origin_startpos = replorigin_session_get_progress(false);

		CommitTransactionCommand();

		goto copy_table_done;
	}
```

这两条恢复路径成立的前提,是状态与进度都持久在订阅端的目录里。worker 给自己建 replication origin 时,特意把「目录里插一行」和「共享内存里启用」拆成两个事务,防回滚不一致(`src/backend/replication/logical/tablesync.c:LogicalRepSyncTableStart`):

```c
/* src/backend/replication/logical/tablesync.c:1440-1457 */
	StartTransactionCommand();
	UpdateSubscriptionRelState(MyLogicalRepWorker->subid,
							   MyLogicalRepWorker->relid,
							   MyLogicalRepWorker->relstate,
							   MyLogicalRepWorker->relstate_lsn,
							   false);

	/*
	 * Create the replication origin in a separate transaction from the one
	 * that sets up the origin in shared memory. This prevents the risk that
	 * changes to the origin in shared memory cannot be rolled back if the
	 * transaction aborts.
	 */
	originid = replorigin_by_name(originname, true);
	if (!OidIsValid(originid))
		originid = replorigin_create(originname);

	CommitTransactionCommand();
```

写台账前的锁序也钉死在这里:订阅对象的共享锁加 pg_subscription_rel 的行级写锁,谁都不能跳(`src/backend/catalog/pg_subscription.c:UpdateSubscriptionRelState`):

```c
/* src/backend/catalog/pg_subscription.c:320-347 */
void
UpdateSubscriptionRelState(Oid subid, Oid relid, char state,
						   XLogRecPtr sublsn, bool already_locked)
{
	Relation	rel;
	HeapTuple	tup;
	bool		nulls[Natts_pg_subscription_rel];
	Datum		values[Natts_pg_subscription_rel];
	bool		replaces[Natts_pg_subscription_rel];

	if (already_locked)
	{
#ifdef USE_ASSERT_CHECKING
		LOCKTAG		tag;

		Assert(CheckRelationOidLockedByMe(SubscriptionRelRelationId,
										  RowExclusiveLock, true));
		SET_LOCKTAG_OBJECT(tag, InvalidOid, SubscriptionRelationId, subid, 0);
		Assert(LockHeldByMe(&tag, AccessShareLock, true));
#endif

		rel = table_open(SubscriptionRelRelationId, NoLock);
	}
	else
	{
		LockSharedObject(SubscriptionRelationId, subid, 0, AccessShareLock);
		rel = table_open(SubscriptionRelRelationId, RowExclusiveLock);
	}
```

所以对 §0 那个问题的半个修正答案是:tablesync worker 在订阅端确实写目录(台账行、origin 行),但都是目录行的 DML,不碰用户表的结构。建表不在清单里。

## 5. 窗口三:catchup——照 apply 重放

### 5.1 握手:两个 worker 在共享内存里传状态

copy 完成,worker 把共享内存状态置成 SYNCWAIT,睡等 leader 发话(`src/backend/replication/logical/tablesync.c:wait_for_worker_state_change`):

```c
/* src/backend/replication/logical/tablesync.c:239-246 */
		CHECK_FOR_INTERRUPTS();

		/*
		 * Done if already in correct state.  (We assume this fetch is atomic
		 * enough to not give a misleading answer if we do it with no lock.)
		 */
		if (MyLogicalRepWorker->relstate == expected_state)
			return true;
```

leader 在远端事务之外才会处理表同步:主循环里不在事务中时跑一遍(§1 的 `worker.c`),每条 commit 回调末尾也跑一遍(`src/backend/replication/logical/worker.c:apply_handle_commit`)。

发现 SYNCWAIT 就翻成 CATCHUP,追赶坐标取两者较大值——sync 可能已经跑到 leader 前面,不能往回拨(`src/backend/replication/logical/tablesync.c:process_syncing_tables_for_apply`):

```c
/* src/backend/replication/logical/tablesync.c:536-549 */
				/* Found one, update our copy of its state */
				SpinLockAcquire(&syncworker->relmutex);
				rstate->state = syncworker->relstate;
				rstate->lsn = syncworker->relstate_lsn;
				if (rstate->state == SUBREL_STATE_SYNCWAIT)
				{
					/*
					 * Sync worker is waiting for apply.  Tell sync worker it
					 * can catchup now.
					 */
					syncworker->relstate = SUBREL_STATE_CATCHUP;
					syncworker->relstate_lsn =
						Max(syncworker->relstate_lsn, current_lsn);
				}
```

握手全程不碰台账:SYNCWAIT 与 CATCHUP 都是内存态。这一段有一个容易忽略的时间效应——leader 忙着一个长事务时,握手只能等它出事务。SYNCWAIT 停留时间变长,先看 leader 在干嘛,再看同步本身。

### 5.2 化身 apply:同一套重放路径

追到坐标前,worker 改用 apply 的重放路径:起流,然后直接进 start_apply——apply worker 的主入口(`src/backend/replication/logical/tablesync.c:run_tablesync_worker`):

```c
/* src/backend/replication/logical/tablesync.c:1721-1744 */
static void
run_tablesync_worker()
{
	char		originname[NAMEDATALEN];
	XLogRecPtr	origin_startpos = InvalidXLogRecPtr;
	char	   *slotname = NULL;
	WalRcvStreamOptions options;

	start_table_sync(&origin_startpos, &slotname);

	ReplicationOriginNameForLogicalRep(MySubscription->oid,
									   MyLogicalRepWorker->relid,
									   originname,
									   sizeof(originname));

	set_apply_error_context_origin(originname);

	set_stream_options(&options, slotname, &origin_startpos);

	walrcv_startstreaming(LogRepWorkerWalRcvConn, &options);

	/* Apply the changes till we catchup with the apply worker. */
	start_apply(origin_startpos);
}
```

从槽的一致性点开始,走与 apply worker 同一条解码、分发、执行的路径。哪些变更由它重放、哪些被 leader 跳过,分界函数是 should_apply_changes_for_rel(`src/backend/replication/logical/worker.c:should_apply_changes_for_rel`):

```c
/* src/backend/replication/logical/worker.c:459-482 */
static bool
should_apply_changes_for_rel(LogicalRepRelMapEntry *rel)
{
	switch (MyLogicalRepWorker->type)
	{
		case WORKERTYPE_TABLESYNC:
			return MyLogicalRepWorker->relid == rel->localreloid;

		case WORKERTYPE_PARALLEL_APPLY:
			/* We don't synchronize rel's that are in unknown state. */
			if (rel->state != SUBREL_STATE_READY &&
				rel->state != SUBREL_STATE_UNKNOWN)
				ereport(ERROR,
						(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
						 errmsg("logical replication parallel apply worker for subscription \"%s\" will stop",
								MySubscription->name),
						 errdetail("Cannot handle streamed replication transactions using parallel apply workers until all tables have been synchronized.")));

			return rel->state == SUBREL_STATE_READY;

		case WORKERTYPE_APPLY:
			return (rel->state == SUBREL_STATE_READY ||
					(rel->state == SUBREL_STATE_SYNCDONE &&
					 rel->statelsn <= remote_final_lsn));
```

三个分支各管一类 worker。tablesync 只认自己那张表;leader(WORKERTYPE_APPLY)只 apply READY,或 SYNCDONE 且坐标已过。

非 READY 表的变更,leader 在 apply_handle_insert 等入口直接跳过(`src/backend/replication/logical/worker.c:apply_handle_insert`),留给 tablesync 自己去重放。

这是窗口三的关键分工:同一张表同一时刻只有一个执行单元在重放。copy 窗口里业务写进的 WAL,由 catchup 从槽坐标起补齐,最终与 leader 汇合。

窗口内的两种遭遇。行变更照常重放,包括看起来不该出现的 TRUNCATE:发布端在 copy 快照之后清空了表,catchup 会照样执行——刚搬完的数据被清空,后续变更再灌新的。终态仍然一致,但监控会看到「同步完了表怎么是空的」的假警报。

DDL 依然没有消息承载。窗口内 `ALTER TABLE ADD COLUMN` 改变后续行变更的模样,RELATION 消息带来新 schema,重映射后发现本地缺列——又是 §2.3 那个 missing replicated column。schema 漂移在表同步窗口内不会自动愈合,与稳态 apply 行为一致。

### 5.3 收尾:SYNCDONE 落账,槽当场退场

追到坐标,worker 自己置 SYNCDONE、落账,然后停流删槽(`src/backend/replication/logical/tablesync.c:process_syncing_tables_for_sync`):

```c
/* src/backend/replication/logical/tablesync.c:305-320 */
		MyLogicalRepWorker->relstate = SUBREL_STATE_SYNCDONE;
		MyLogicalRepWorker->relstate_lsn = current_lsn;

		SpinLockRelease(&MyLogicalRepWorker->relmutex);

		/*
		 * UpdateSubscriptionRelState must be called within a transaction.
		 */
		if (!IsTransactionState())
			StartTransactionCommand();

		UpdateSubscriptionRelState(MyLogicalRepWorker->subid,
								   MyLogicalRepWorker->relid,
								   MyLogicalRepWorker->relstate,
								   MyLogicalRepWorker->relstate_lsn,
								   false);
```

```c
/* src/backend/replication/logical/tablesync.c:328-345 */
		/*
		 * Cleanup the tablesync slot.
		 *
		 * This has to be done after updating the state because otherwise if
		 * there is an error while doing the database operations we won't be
		 * able to rollback dropped slot.
		 */
		ReplicationSlotNameForTablesync(MyLogicalRepWorker->subid,
										MyLogicalRepWorker->relid,
										syncslotname,
										sizeof(syncslotname));

		/*
		 * It is important to give an error if we are unable to drop the slot,
		 * otherwise, it won't be dropped till the corresponding subscription
		 * is dropped. So passing missing_ok = false.
		 */
		ReplicationSlotDropAtPubNode(LogRepWorkerWalRcvConn, syncslotname, false);
```

删槽必须放在状态落账之后:万一后面出错要回滚,槽不能已经被删掉。`missing_ok=false` 保证删不掉就报错,不留「订阅删了槽还在、WAL 永远压着」的尾巴。最后一步 SYNCDONE 到 READY 由 leader 完成:过坐标、删 origin、置 READY(`tablesync.c:process_syncing_tables_for_apply`):

```c
/* src/backend/replication/logical/tablesync.c:498-519 */
				 * Lock the subscription and origin in the same order as we
				 * are doing during DDL commands to avoid deadlocks. See
				 * AlterSubscription_refresh.
				 */
				LockSharedObject(SubscriptionRelationId, MyLogicalRepWorker->subid,
								 0, AccessShareLock);

				if (!rel)
					rel = table_open(SubscriptionRelRelationId, RowExclusiveLock);

				ReplicationOriginNameForLogicalRep(MyLogicalRepWorker->subid,
												   rstate->relid,
												   originname,
												   sizeof(originname));
				replorigin_drop_by_name(originname, true, false);

				/*
				 * Update the state to READY only after the origin cleanup.
				 */
				UpdateSubscriptionRelState(MyLogicalRepWorker->subid,
										   rstate->relid, rstate->state,
										   rstate->lsn, true);
```

这条注释是「表同步 × 订阅 DDL」在源码里的又一处交汇:同一订阅上用户随时可能发 REFRESH,而 leader 正在同一批目录上做收尾。两个写方,锁序一致才不会互相锁死——§6 回来看另一边。

### 5.4 谁在等 READY:two_phase 的 PENDING 关卡

READY 不只是终态,还是另一些机制的前置条件。订阅开了 two_phase=on 时,内核先按 tri-state 的 PENDING 起步,直到所有表都 READY 才真启用——apply worker 检测到全员 READY 就重启自己(`src/backend/replication/logical/worker.c:run_apply_worker`):

```c
/* src/backend/replication/logical/worker.c:4652-4657 */
	if (MySubscription->twophasestate == LOGICALREP_TWOPHASE_STATE_PENDING &&
		AllTablesyncsReady())
	{
		/* Start streaming with two_phase enabled */
		options.proto.logical.twophase = true;
		walrcv_startstreaming(LogRepWorkerWalRcvConn, &options);
```

判定函数 AllTablesyncsReady 就是查台账:有表且 table_states_not_ready 为空才返回真(`src/backend/replication/logical/tablesync.c:AllTablesyncsReady`)。

设计动机在 worker.c 头注释里:两阶段事务若在初始同步期间到达,apply 侧会跳过、tablesync 侧又可能收不到,只能整机制推迟到同步结束(`src/backend/replication/logical/worker.c`)。

所以订阅 two_phase=on 时,「同步没追平」的可见症状不止数据滞后:两阶段提交整体按 off 行为。这给出一个实用的等待姿势——查 `pg_subscription.subtwophasestate` 从 PENDING 变 ENABLED,等于查到了「所有表 READY」的那一刻。三个窗口的时序一张图收拢:

```mermaid
sequenceDiagram
    autonumber
    participant AW as apply worker(订阅端)
    participant TW as tablesync worker(订阅端)
    participant PUB as 发布端
    AW->>TW: 台账有 INIT,拉起 worker
    TW->>PUB: BEGIN READ ONLY REPEATABLE READ<br/>建持久槽(CRS_USE_SNAPSHOT)
    TW->>PUB: COPY t (cols) TO STDOUT
    Note over PUB: 窗口二:DDL 排进 ACCESS SHARE 后<br/>copy 结束才轮到它
    PUB-->>TW: 行数据字节流(快照一致)
    TW->>TW: FINISHEDCOPY 与数据同事务落账
    TW->>AW: 共享内存置 SYNCWAIT,睡等
    AW->>TW: 事务间隙翻成 CATCHUP<br/>坐标取两者较大值
    Note over TW: 窗口三:换上 start_apply 重放
    Note over PUB,TW: 窗口内 DDL:TRUNCATE 照常重放<br/>schema 漂移报错循环
    TW->>PUB: 追到坐标:SYNCDONE 落账
    TW->>PUB: 删自己的同步槽(missing_ok=false)
    AW->>AW: 过坐标置 READY,删 origin
```

## 6. 不看时间轴的相遇:订阅自己的 DDL

前三窗按时间轴走,还有一类 DDL 不看时间轴:ALTER SUBSCRIPTION REFRESH PUBLICATION 随时可能进来重算表清单。不再发布的表被摘台账,源码对这段并发写得极重(`src/backend/commands/subscriptioncmds.c:AlterSubscription_refresh`):

```c
/* src/backend/commands/subscriptioncmds.c:971-996 */
				/*
				 * Lock pg_subscription_rel with AccessExclusiveLock to
				 * prevent any race conditions with the apply worker
				 * re-launching workers at the same time this code is trying
				 * to remove those tables.
				 *
				 * Even if new worker for this particular rel is restarted it
				 * won't be able to make any progress as we hold exclusive
				 * lock on pg_subscription_rel till the transaction end. It
				 * will simply exit as there is no corresponding rel entry.
				 *
				 * This locking also ensures that the state of rels won't
				 * change till we are done with this refresh operation.
				 */
				if (!rel)
					rel = table_open(SubscriptionRelRelationId, AccessExclusiveLock);

				/* Last known rel state. */
				state = GetSubscriptionRelState(sub->oid, relid, &statelsn);

				sub_remove_rels[remove_rel_len].relid = relid;
				sub_remove_rels[remove_rel_len++].state = state;

				RemoveSubscriptionRel(sub->oid, relid);

				logicalrep_worker_stop(sub->oid, relid);
```

注释把两个 race 都堵了。其一,REFRESH 持 AE 期间,apply worker 重拉同一个表的 worker 也无害:worker 一进来读台账查不到这行(§2.1 的 UNKNOWN 早退),直接走人。其二,同步中的表若幸存,状态原样保留,同步继续。

摘表的收尾分两步走。origin 当场删(非 READY 才需要,missing_ok=true,因为 worker 侧可能并发删过了);同步槽却压到事务末尾才删——和 §5.3 的顺序理由一样,防中途出错回滚不掉(`src/backend/commands/subscriptioncmds.c:AlterSubscription_refresh`)。

REFRESH 与 READY 收尾之所以能共存,靠的是 §5.3 那段同锁序注释:两个写方都按「订阅共享锁 → pg_subscription_rel 行锁」的顺序拿,死锁检测器永远用不上。

## 7. DDL 同步系统里,表同步排在哪

回到本文的问题起源:要让订阅端自动执行建表,该插进这套流程的哪里。仓库里的设计稿已把决策做完,结论与上游源码对得上。

建表由 apply worker 按事务序执行,不在 tablesync 阶段做。[逻辑复制支持DDL概要设计](../ai_coding/逻辑复制支持DDL概要设计.md)的执行时机一节钉死:DDL 必须在远端事务上下文内按序执行——远端 BEGIN、DDL、DML、COMMIT,schema 先到位再 apply 同事务元组。

这条路径的执行环境在[Apply Worker：与客户端执行差在哪](../../L14-replication-logical/postgresql-apply-vs-client-dml/index.html)拆过。

tablesync 一律不处理 DDL,三份设计稿一致。理由回到 §0:初始同步的语义就是搬数据;让 tablesync 顺手执行 DDL,顺序、幂等、错误策略全要重做一遍。

由此推出的时序依赖:DDL 通道先建表,tablesync 才有表可搬——DDL 重放要自己处理幂等。

[DDL 同步：Replay 框架设计](../../L14-replication-logical/逻辑解码DDL-Replay框架设计/index.md)给的路线是不靠 IF NOT EXISTS(它只保证不报错、不保证结构一致),靠错误码映射:duplicate table 视为已存在,再校验结构兼容。

这与上游「表不存在就报错循环」的处置是同一个分工:结构问题留给 DDL 层,数据搬运只管搬。

系统表同步第一版不碰 tablesync。[逻辑复制支持同步系统表概要设计](../ai_coding/逻辑复制支持同步系统表概要设计.md)的白名单方案明确:只放开增量 DML 重放,若 publication 含白名单系统表且 copy_data=true,在 relation sync 初始化附近直接报错拒绝——系统表的初始一致性比增量重放难一个量级。

## 8. 窗口速查表

四个相遇面收成一张表:每个窗口订阅端停在哪个状态、会发生什么、靠什么信号判断它过没过。

| 窗口 | 订阅端状态 | 会发生什么 | 怎么等它过去 |
| --- | --- | --- | --- |
| copy 之前 | 'i' 或 'd' | 表不存在/缺列/权限与 RLS 卡住:worker 带错退出,隔 wal_retrieve_retry_interval(默认 5s)重拉,循环到人工介入 | 查 `pg_subscription_rel.srsubstate` 停在 'i'/'d' 且日志反复报错;把表建出来、对齐列、给权限才是出口 |
| copy 进行中 | 'd' | 发布端 AE 排进 copy 的 ACCESS SHARE 后;订阅端 AE 同理,RX 不受影响;槽与 origin 兜底,位置不丢 | 盯 `pg_stat_progress_copy` 两端各一条;别在窗口里发 AE;卡住先看是不是锁排队而不是同步死循环 |
| copy 完成,握手前 | 'f'(落账)→ 'w'(内存) | 崩溃也不重搬:'f' 续跑,'d' 重搬;SYNCWAIT 等 leader 出事务才翻 CATCHUP | srsubstate 停在 'f' 且 worker 不在:看 leader 是否陷在长事务;'w' 查不到,它只在共享内存 |
| catchup | 'c'(内存)→ 's'(落账) | 照常重放行变更:TRUNCATE 照做,漂移列报 missing replicated column 循环 | 等 leader 追平,srsubstate 变 's';two_phase=on 的订阅看 subtwophasestate 转 ENABLED 即全员 READY |
| 随时:订阅 DDL | 任意状态 | REFRESH 持 AE 摘表、停 worker、删 origin,槽压到事务尾删;幸存的表同步继续 | 不需要等——但确认要摘的表不在同步清单里;AE 期间新拉的 worker 会 UNKNOWN 早退 |

配合 §1 的状态机图用:图管状态怎么走,表管每个状态上 DDL 来了怎么办。监控侧只需记两处——台账(srsubstate)管订阅端,槽(pg_replication_slots)管发布端,其余状态都在内存里,重启即清零。

## 9. 下一篇

窗口走完,下一步看变更真正落进表之后的事:复制 DML 撞上本地写入的七类遭遇与三层处置,在[apply 冲突：七类遭遇与三层处置](./postgresql-apply-conflict-handling/index.html)——本文窗口三的报错循环只是它的初始值特例,稳态 apply 的判例在那篇展开。

读完冲突再看全景:从执行到 WAL、解码、传输、apply 的七站地图,在[逻辑复制：一条 UPDATE 的全库之旅](./postgresql-logical-replication-one-update-tour/index.html)。

主线章[订阅端 apply 与 DDL 同步：远端事务怎么在本地重放](./learning-path/23-subscription-apply-and-ddl-sync.md)收拢整条系列。

按需展开的支线:

- 「DDL 之后怎么拉起 tablesync」的推演视角在[DDL 同步：apply worker 怎么跟上 DML](../../L14-replication-logical/postgresql-logical-replication-ddl-trigger-apply-worker/index.html)
- 分区表的父表 ONLY 拷贝与子表各自同步在[分区表：逻辑复制的全链路](../../L14-replication-logical/postgresql-logical-replication-with-partitioned-tables/index.html)
- catchup 重放为什么能保序在[ReorderBuffer：事务与变更流的绑定](../../L14-replication-logical/postgresql-logical-replication-reorderbuffer-transaction/index.html)
- apply 侧锁语义的姊妹篇在[锁与一致性：apply 端的接缝](../../L05-access-transam/postgresql-lock-consistency-apply/index.html)
