---
description: "上游表同步不执行任何用户 DDL:协议里没有 DDL 消息,本地表必须预先存在。拆 REL_18_7 tablesync 全流程——订阅 DDL 写台账拉起 worker、copy 的快照合同与持久槽、握手状态机,以及 DDL 在 copy 前/中/catchup 三个窗口相遇时的真实后果。"
tldr: "DDL 不在表同步的任何一步执行:建表是订阅前的事,能触发同步的只有订阅自己的 DDL。tablesync worker 全程只做数据搬运和目录台账;DDL 与同步只在三个窗口相遇,各有各的后果。"
difficulty: 3
---

# 表同步：DDL 在哪一步执行

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,以「DDL 在表同步的哪一步执行」为线索,对 REL_18_7 tablesync.c 做全流程拆解,覆盖入口台账、copy 快照合同、握手状态机与三个 DDL 窗口 | 2026-12-16 |

> 订阅刚加了一张新表,第一反应往往是找「它建表的语句在哪执行的」——把 tablesync.c 翻一遍会扑空:那里面根本没有 DDL。本文回答三个问题:表同步的入口是谁、tablesync worker 全程真正执行了什么、以及 DDL 与表同步每一次相遇发生在哪个窗口、后果是什么。前置:
>
> - [订阅端 apply 与 DDL 同步：远端事务怎么在本地重放](./learning-path/23-subscription-apply-and-ddl-sync.md)——表同步两阶段的状态机概览在那篇 §9-15,本文不再重复状态定义,只往 worker 内部与 DDL 交互处深挖
> - [锁层级：三级锁与八级锁全景](../../L05-access-transam/postgresql-lock-levels/index.html)——本文 §5 的「互堵」分析用那张八级冲突矩阵
> - [锁与一致性：apply 端的接缝](../../L05-access-transam/postgresql-lock-consistency-apply/index.html)——apply 侧锁语义的姊妹篇,本文是其视角在 tablesync 上的延伸

## 0. 钩子:找「建表语句」会扑空

一个自然的想象:订阅发布端有表 `t`,订阅端把 `t` 同步过来——那订阅端的 `CREATE TABLE t` 一定是 tablesync worker 执行的,不然数据往哪放?打开 `src/backend/replication/logical/tablesync.c`(REL_18_7,1827 行)从头读到尾,会发现这个想象落空了:文件里没有任何建表、改表、删表的执行代码,连 `ProcessUtility` 都没出现。tablesync worker 干的全部事情是:把发布端的数据搬过来、把进度记到台账里。

**这不是缺失,是设计**。逻辑复制协议(`LogicalRepMsgType`)的十九种消息里没有 DDL,发布端也不会把 `CREATE TABLE` 写进逻辑解码输出——上游的契约是:**本地表必须预先存在,建表是订阅者在订阅/刷新之前自己完成的事**(用 pg_dump/restore、手工执行,或未来某个 DDL 同步系统)。主线章的「上游现状:协议里没有 DDL 消息」一节已把协议层证据钉死,本文不重复;仓库里三份 DDL 同步设计稿也都把「tablesync worker 不处理 DDL」写成了硬决策(§6)。

**一句话主旨**:能触发表同步的 DDL 只有「订阅自己的 DDL」(CREATE/ALTER SUBSCRIPTION 写台账),表自身的 DDL 与表同步只会在三个窗口相遇——copy 前(表不存在/schema 不匹配,同步失败)、copy 中(两端互堵)、catchup 中(化身 apply 后照常重放行变更,遇到 schema 漂移报错循环)——每个窗口的后果都能在源码里对上号。

**读者起点**:知道订阅/发布的基本概念,读过主线章 23 的状态机概览(INIT→DATASYNC→FINISHEDCOPY→SYNCWAIT→CATCHUP→SYNCDONE→READY,不落盘的只有 SYNCWAIT/CATCHUP)。不需要读过 tablesync.c。

---

## 1. 入口:订阅 DDL 写台账,拉起的是数据搬运工

表同步的起点确实是一条 DDL,但不是表的 DDL,是**订阅的 DDL**。`CREATE SUBSCRIPTION`(或 `ALTER SUBSCRIPTION ... REFRESH PUBLICATION` / `ADD PUBLICATION`)在订阅端做三件事:连发布端校验 publication、`fetch_table_list` 从发布端目录抓表清单、把每张表写进 `pg_subscription_rel` 台账,初始状态由 `copy_data` 决定(`src/backend/commands/subscriptioncmds.c:753-777`):

```c
// src/backend/commands/subscriptioncmds.c:753-777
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

`copy_data=true`(默认)→ `INIT`,这条台账行就是 tablesync worker 的「工单」。REFRESH 路径同理,只是多了增量判断:表已在台账里就不重复登记(`src/backend/commands/subscriptioncmds.c:941-950`):

```c
// src/backend/commands/subscriptioncmds.c:941-950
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

注意这一层的职责边界:DDL(订阅命令)只**登记**,不执行。执行是 apply worker 主循环里 `process_syncing_tables_for_apply` 的活——发现 `INIT` 状态的表、数一下空闲 worker 配额(`max_sync_workers_per_subscription`,默认 2)、拉起 TablesyncWorkerMain。

这套「DDL 改台账 → apply worker 消费台账 → 拉 worker」的链路,[DDL 同步：apply worker 怎么跟上 DML](../../L14-replication-logical/postgresql-logical-replication-ddl-trigger-apply-worker/index.html)在 PG17+Babelfish 的推演视角下正面写过(它假设 DDL 复制已启用,与本文的 REL_18_7 实测视角互补);分区表场景的同一链路见[分区表：逻辑复制的全链路](../../L14-replication-logical/postgresql-logical-replication-with-partitioned-tables/index.html)。

把入口钉成一句话:**订阅 DDL 是表同步唯一的 DDL 触发点;它写的是台账,不是表**。

---

## 2. copy 阶段:tablesync worker 真正执行的清单

`LogicalRepSyncTableStart`(tablesync.c)是 worker 的第一阶段。把它的每一步按「执行了什么」分类,清单会很短:两类**目录写入**、一次**数据搬运**,外加若干锁与权限检查。逐段过。

### 2.1 起步:台账说了算

worker 一进来先读台账决定自己要不要干活(`src/backend/replication/logical/tablesync.c:1334-1340`):

```c
// src/backend/replication/logical/tablesync.c:1334-1340
	/* Check the state of the table synchronization. */
	StartTransactionCommand();
	relstate = GetSubscriptionRelState(MyLogicalRepWorker->subid,
									   MyLogicalRepWorker->relid,
									   &relstate_lsn);
	CommitTransactionCommand();
```

状态已是 `SYNCDONE`/`READY`/`UNKNOWN`(比如 REFRESH 刚把这张表从台账里摘掉)→ 直接退出;否则进入 copy 或恢复半路状态。

### 2.2 重入:崩溃恢复的两条路径

tablesync 是长活,大表 copy 几小时不稀奇,所以「干到一半死了再活过来」是常态路径,源码里显式处理了两种半途状态(`src/backend/replication/logical/tablesync.c:1394-1408`):

```c
// src/backend/replication/logical/tablesync.c:1394-1408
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

`DATASYNC` = copy 没干完就死了。上次的槽可能还挂在发布端占着 WAL,重入先把它删掉、整个 copy 从头再来——copy 本身无副作用(纯读发布端 + 单事务写本地,回滚即无痕),重跑是安全解。`FINISHEDCOPY` 则反过来:copy 已完成、只是收尾前死了,数据已经落库,**绝不能重搬**——直接捡起上次的 origin 进度续跑(`src/backend/replication/logical/tablesync.c:1409-1428`):

```c
// src/backend/replication/logical/tablesync.c:1409-1428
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
```

这两条恢复路径成立的前提,是 §2.3 那两类目录写入:**状态与进度都在订阅端的目录里持久着,重入的 worker 从目录恢复现场**。

### 2.3 worker 真正的「类 DDL」操作:两类目录写入

tablesync worker 在订阅端执行的、最接近 DDL 的东西,是两次目录操作——注意都是**目录行的 DML**,不是 DDL:

第一类,更新台账 `pg_subscription_rel` 的行(置 `DATASYNC`、之后 `FINISHEDCOPY`、`SYNCDONE`)。写台账前要按固定锁序拿订阅对象的共享锁和 `pg_subscription_rel` 的行级写锁(`src/backend/catalog/pg_subscription.c:320-347`):

```c
// src/backend/catalog/pg_subscription.c:320-347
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

第二类,给自己建 replication origin 记录——`replorigin_create` 会在 `pg_replication_origin` **目录表里插一行**,这是表同步过程中货真价实的目录写入。源码特意把它和共享内存里的 origin 设置拆成两个事务,防回滚不一致(`src/backend/replication/logical/tablesync.c:1436-1455`):

```c
// src/backend/replication/logical/tablesync.c:1436-1455
	/*
	 * Update the state, create the replication origin, and make them visible
	 * to others.
	 */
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
```

所以对 §0 那个问题,半个修正版的答案是:tablesync worker 在订阅端**确实写目录**(台账行、origin 行),但**不碰用户表的结构**。建表不在清单里。

### 2.4 契约落地:本地表必须已经存在

目录写入之后,worker 要打开它要搬运的目标表——这一行就是「表必须预先存在」契约的落地执行点(`src/backend/replication/logical/tablesync.c:1462-1468`):

```c
// src/backend/replication/logical/tablesync.c:1462-1468
	/*
	 * Use a standard write lock here. It might be better to disallow access
	 * to the table while it's being synchronized. But we don't want to block
	 * the main apply process from working and it has to open the relation in
	 * RowExclusiveLock when remapping remote relation id to local one.
	 */
	rel = table_open(MyLogicalRepWorker->relid, RowExclusiveLock);
```

两个信息都在这段注释里。其一,**本地表不存在,`table_open` 直接报错**:worker 进 `PG_CATCH` 上报订阅错误后退出,apply worker 等一个 `wal_retrieve_retry_interval` 再拉一次——「报错→重启→再报错」的循环,直到有人把表建出来。

其二,**锁只拿 `RowExclusiveLock`**:注释明说了理由——拿强锁固然能让同步期间没人动表,但会挡住 leader apply worker(它做远端表 ID 到本地表的映射重开时也要拿这个锁)。**「同步期间不挡增量 apply」的优先级高于「隔离同步窗口」**,这是理解 §5 两端互堵现象的钥匙:PG 自己选了不互斥,冲突留给八级矩阵去仲裁。

### 2.5 发布端:快照合同与持久槽

连接发布端后,worker 开一个显式事务再建槽——这两个动作的先后顺序就是数据一致性的合同(`src/backend/replication/logical/tablesync.c:1485-1493`):

```c
// src/backend/replication/logical/tablesync.c:1485-1493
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

三个点值得逐字读:

1. **`BEGIN READ ONLY ISOLATION LEVEL REPEATABLE READ` 先行**(1480 附近),槽建在这个事务里:copy 的快照与槽的一致性点(catalog 快照)天然对齐,「copy 看到的世界 == catchup 从哪个 LSN 开始的世界」,不丢不重。这是表同步数据一致性的真正来源,靠的是事务快照,**不是任何锁**。
2. **`false /* permanent */`——槽是持久的**,不是临时的。PG 16 起 tablesync 槽改为持久,就是为了扛 §2.2 的崩溃重入(临时槽会话一断就没了,`FINISHEDCOPY` 恢复路径会失去坐标);代价是每张同步中的表在发布端占一个真槽、压着 WAL,直到 `SYNCDONE` 才显式删掉(§3)。主线章旧稿里「临时逻辑槽」的说法已随本文改齐。
3. 槽名由 `ReplicationSlotNameForTablesync` 生成:`pg_<订阅OID>_sync_<表OID>_<system_identifier>`,带 system id 防跨集群撞名。

### 2.6 本地写入:COPY 流水线的两端

copy 本身是「发布端 COPY OUT → 本地 COPY FROM」的一条流水线。发布端命令由 `copy_table` 按表形态拼装:普通表无行过滤 → `COPY tbl (cols) TO STDOUT`;有行过滤或分区父表 → `COPY (SELECT ... WHERE f1 OR f2 ...) TO STDOUT`;PG16+ 开 binary → 加 `WITH (FORMAT binary)`(主线章已列)。

拼命令前,worker 先向发布端目录做了一轮**schema 快照**查询——`fetch_remote_table_info` 拿 oid/replident/relkind、列清单、行过滤谓词、生成列信息,第一发就是查 `pg_class`(`src/backend/replication/logical/tablesync.c:843-854`):

```c
// src/backend/replication/logical/tablesync.c:843-854
	/* First fetch Oid and replica identity. */
	initStringInfo(&cmd);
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

本地端不走协议消息,而是把读到的字节流喂给真正的 COPY FROM 机器——`BeginCopyFrom` 挂一个读回调,`CopyFrom` 走普通批量插入路径(索引维护、去重、WAL 全都按本地写入的标准语义来),写完关闭(`src/backend/replication/logical/tablesync.c:1276-1284`):

```c
// src/backend/replication/logical/tablesync.c:1276-1284
	cstate = BeginCopyFrom(pstate, rel, NULL, NULL, false, copy_read_data, attnamelist, options);

	/* Do the copy */
	(void) CopyFrom(cstate);
	EndCopyFrom(cstate);

	logicalrep_rel_close(relmapentry, NoLock);
}
```

回调 `copy_read_data` 就是那条流水线的传输侧:从 walreceiver 连接收字节、凑不够就等 socket 可读,等待事件是 `LogicalSyncData`(`src/backend/replication/logical/tablesync.c:801-812`):

```c
// src/backend/replication/logical/tablesync.c:801-813
		/*
		 * Wait for more data or latch.
		 */
		(void) WaitLatchOrSocket(MyLatch,
								 WL_SOCKET_READABLE | WL_LATCH_SET |
								 WL_TIMEOUT | WL_EXIT_ON_PM_DEATH,
								 fd, 1000L, WAIT_EVENT_LOGICAL_SYNC_DATA);

		ResetLatch(MyLatch);
	}

	return bytesread;
}
```

这段值得停留一下,因为它是「表同步期间订阅端在干嘛」的底层实相:**一个长事务里的批量 COPY FROM**,本地表持着 RowExclusiveLock,写的是普通堆元组。它不是 apply,没有协议消息的逐条分发,也没有冲突检测——数据对不对,全押在 §2.5 的快照合同上。

---

## 3. 握手:SYNCWAIT 到 READY,台账是唯一真源

copy 完成、`FINISHEDCOPY` 落账后,worker 把共享内存状态置成 `SYNCWAIT`,然后睡等 leader 发话(`src/backend/replication/logical/tablesync.c:239-246`):

```c
// src/backend/replication/logical/tablesync.c:239-246
		CHECK_FOR_INTERRUPTS();

		/*
		 * Done if already in correct state.  (We assume this fetch is atomic
		 * enough to not give a misleading answer if we do it with no lock.)
		 */
		if (MyLogicalRepWorker->relstate == expected_state)
			return true;
```

leader 的 apply worker 每条消息提交后跑 `process_syncing_tables_for_apply`,发现 `SYNCWAIT` 就把它翻成 `CATCHUP` 并把追赶坐标取两者较大值——sync 可能已经跑到 leader 前面,不能往回拨(`src/backend/replication/logical/tablesync.c:536-548`):

```c
// src/backend/replication/logical/tablesync.c:536-549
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

sync worker 追到坐标点,自己置 `SYNCDONE`、删发布端槽、删 origin(`src/backend/replication/logical/tablesync.c:310-320` 与 `:328-345`):

```c
// src/backend/replication/logical/tablesync.c:310-320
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
// src/backend/replication/logical/tablesync.c:328-345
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

删槽必须放在状态落账**之后**——注释说得很直白:万一后面出错要回滚,槽不能已经被删掉。持久槽(§2.5)在这里显式退场,`missing_ok=false` 保证删不掉就报错,不留「订阅删了槽还在、WAL 永远压着」的尾巴。

最后一步 `SYNCDONE → READY` 由 apply worker 完成:追赶坐标过了就置 READY、顺手把 tablesync 独立的 origin 也删掉。这里有一段值得逐字的注释——apply worker 在这条路径上的加锁顺序,**与订阅 DDL 命令(`AlterSubscription_refresh`)同序**,目的写明是防死锁(`src/backend/replication/logical/tablesync.c:498-519`):

```c
// src/backend/replication/logical/tablesync.c:498-519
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

这条注释是「表同步 × DDL」在源码里的又一座桥:同一个订阅上,用户随时可能发 `ALTER SUBSCRIPTION ... REFRESH`(重算表清单、摘掉不再发布的表、删状态与 origin),而 apply worker 正在同一批目录上做 READY 收尾——两个写方,锁序一致才不会互相锁死。§5.4 回来看这条线。

---

## 4. DDL 的三个窗口:相遇的后果逐个对号

理论准备好了:同步期间执行 DDL,不是「有没有」的问题,而是「在哪个窗口、撞在哪把锁/哪份快照上」。按时间轴分三个窗口。

### 4.1 窗口一:copy 之前——契约的两种违约

**违约一,表不存在。** §2.4 的 `table_open` 报 `relation does not exist`,worker 上报错误退出,apply worker 按 `wal_retrieve_retry_interval` 重拉,无限循环直到表被建出来。上游没有任何机制替你建表——这正是 DDL 同步系统要填的坑(§6)。

**违约二,表存在但结构与发布端不一致。** copy 用的列清单来自发布端目录快照(§2.6 的 `fetch_remote_table_info`),本地 `BeginCopyFrom` 按列名映射;本地缺列/多了生成列,映射阶段直接报错(`src/backend/replication/logical/relation.c:253-268`):

```c
// src/backend/replication/logical/relation.c:254-268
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

`missing replicated column(s)` 是表同步失败日志里最常见的错误码之一;上游的处理方式永远是「报错等人工」——schema 对齐又是建表者(或 DDL 同步系统)的责任。

### 4.2 窗口二:copy 进行中——两端的互堵

copy 是个长事务,它持有的锁决定了 DDL 与它的相遇方式,两端各堵各的:

**发布端**:copy 事务里那条 `COPY t TO STDOUT` 持有表上的 `ACCESS SHARE` 直到事务结束(整个 copy 时长)。此时任何 `ALTER TABLE`/`DROP`(`ACCESS EXCLUSIVE`)都要排队——**发一条 DDL,要等这张表搬完**;反过来如果 DDL 先拿到锁,copy 的读也会堵在后面。大表同步窗口里随手 ALTER,是表同步期间最常见的队头阻塞事故,矩阵解释就是锁层级篇 §5.1 的 AE 与 AS 那一格,只是这次持有方是几个小时的长事务。catalog 操作同样受限:copy 事务内发布端拿的是 REPEATABLE READ 快照,DDL 的 catalog 变更对它不可见,但锁冲突一点不少。

**订阅端**:copy 事务持本地表 `RowExclusiveLock`(§2.4)。本地 `ALTER TABLE`(AE)排在 copy 事务后面,同样要等整个 copy;`TRUNCATE`、`DROP` 同理。而 `INSERT/UPDATE/DELETE`(RX)与 copy **不冲突**——这就是注释里「不挡 apply worker」的同款选择:同步窗口内业务写可以继续,它们会进 WAL,由 catchup 阶段重放,不会丢。

**槽是兜底**:不管堵成什么样,持久槽和 origin 坐标都在,位置不丢。最坏的结果是慢,不是错。

### 4.3 窗口三:catchup——化身 apply,照常重放

copy 完成后,worker 并不变身结束,而是直接换上 apply 的全套机械(`src/backend/replication/logical/tablesync.c:1721-1744`):

```c
// src/backend/replication/logical/tablesync.c:1721-1743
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
```

`start_apply` 就是 apply worker 的主入口——从槽的一致性点开始,走同一条解码→分发→执行的路径。这个窗口里 DDL 的两种遭遇:

**行变更照常重放**,包括看起来「不该出现」的:`TRUNCATE`。如果发布端在 copy 快照之后、catchup 期间清空了表,catchup 会把这条 TRUNCATE 照样执行——刚搬完的数据被清空,后续变更再灌新的。语义仍然一致(终态等于发布端按序执行的结果),但监控上会看到「同步完了表怎么是空的」的假警报,根因在这里。

**DDL 依然没有消息承载**。发布端窗口内 `ALTER TABLE ADD COLUMN` 会改变后续行变更的模样,RELATION 消息带来新 schema,worker 重映射后发现本地缺列——又是 §4.1 那个 `missing replicated column`,报错、重试、循环。**schema 漂移在表同步窗口内不会自动愈合**,与稳态 apply 的行为一致。

### 4.4 另一个方向:订阅侧 DDL 与同步并存

窗口划分是按时间轴走的,还有一类 DDL 不看时间轴:**订阅自己的 DDL 随时可能进来**。`ALTER SUBSCRIPTION ... REFRESH PUBLICATION` 会重算表清单——不再发布的表被摘台账、删 origin;正在同步的表若幸存,状态原样保留,同步继续。§3 那段「与 DDL 命令同锁序」的注释就是为这类并发准备的:READY 收尾与 REFRESH 都在动 `pg_subscription_rel` 和 origin 目录,锁序一致所以死锁检测器永远用不上。而 §2.1 的 UNKNOWN 早退,正是「同步 worker 干活干到一半,表被 REFRESH 摘了」的出口——worker 不需要知道谁改了台账,台账说没活干就走。

---

## 5. DDL 同步系统里,表同步排在哪

回到本文的问题起源:如果要让订阅端自动执行对应表的 DDL(建表),它应该插进上面这套流程的哪里?仓库里的设计稿已经把决策做完了,结论与上游源码严丝合缝:

**建表由 apply worker 按事务序执行,不在 tablesync 阶段做。**[逻辑复制支持DDL概要设计](../ai_coding/逻辑复制支持DDL概要设计.md)的执行时机一节钉死:DDL 必须在远端事务上下文内按序执行——远端 BEGIN → DDL#1 → DML → COMMIT,「schema 先到位再 apply 同事务元组」。建表是复制流里的一条 DDL 消息,和它所在的那个事务走同一条 apply 路径;[Apply Worker：与客户端执行差在哪](../../L14-replication-logical/postgresql-apply-vs-client-dml/index.html)拆过这条路径的执行环境。

**tablesync worker 一律不处理 DDL——三份设计稿一致**。概要设计 §10.3 的理由回到 §0:初始表同步的语义就是 copy table data,不是重放 schema change;让 tablesync 顺手执行 DDL 会把「数据搬运工」变成「第二个 apply worker」,顺序、幂等、错误策略全要重做一遍。

**由此推出的时序依赖**:DDL 通道先建表,tablesync 才有表可搬——DDL 重放的重试与幂等必须考虑「这张表的 DDL 可能已经执行过」的状态。[DDL 同步：Replay 框架设计](../../L14-replication-logical/逻辑解码DDL-Replay框架设计/index.md)给了落地路线:不靠 `IF NOT EXISTS`(它只保证不报错、不保证结构一致),靠错误码映射——`duplicate table` 视为「已存在」,再校验结构兼容性。这与上游「表已存在 → `AddSubscriptionRelState` 报错 → DDL 幂等自己做」的处置是同一个形状。

**系统表同步第一版不碰 tablesync**。[逻辑复制支持同步系统表概要设计](../ai_coding/逻辑复制支持同步系统表概要设计.md)的白名单方案明确:同步系统表只放开增量 DML 重放,若 publication 含白名单系统表且 `copy_data=true`,在 relation sync 初始化附近直接报错拒绝——理由是系统表的初始一致性比增量重放难一个量级,第一版宁可不做。

一张表总结本文的答案:

| 问题 | 答案 | 落点 |
| --- | --- | --- |
| 表同步执行 DDL 吗 | 不执行。协议无 DDL 消息,worker 无执行代码 | tablesync.c 全文;主线章「上游现状」节 |
| 什么 DDL 触发表同步 | 订阅自己的:CREATE/ALTER SUBSCRIPTION 写 INIT 台账 | `subscriptioncmds.c:753-777`、`941-950` |
| worker 动过的「结构」 | 只有目录:台账行 + origin 行,都是 DML | `tablesync.c:1436-1455`、`pg_subscription.c:320-347` |
| 本地表谁建 | 订阅者(restore/手工/未来的 DDL 同步) | `tablesync.c:1462-1468` 的 table_open 契约 |
| DDL 与 copy 相撞 | 发布端 AE 等 copy 的 AS 长事务;订阅端 AE 等 copy 的 RX 事务;槽兜底不丢位置 | `tablesync.c:1462-1468`、`1485-1493` |
| DDL 与 catchup 相撞 | TRUNCATE 照常重放;schema 漂移报错循环,不自动愈合 | `tablesync.c:1721-1744`、`relation.c:253-268` |
| 订阅 DDL 与同步并存 | REFRESH 摘表删 origin;锁序与 READY 收尾同序防死锁 | `tablesync.c:498-519`、`1334-1340` |

---

## 6. 核心机制总结

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| 表同步的工单从哪来 | `pg_subscription_rel` 的 INIT 行,由订阅 DDL 写入 | `subscriptioncmds.c:757`、`944-946` |
| worker 起步读什么 | 台账状态:SYNCDONE/READY/UNKNOWN 早退 | `tablesync.c:1334-1340` |
| 崩溃怎么续 | DATASYNC=删槽重搬;FINISHEDCOPY=跳 copy 续 origin | `tablesync.c:1394-1408`、`1409-1428` |
| worker 写过哪些目录 | 台账行(各状态)+ `pg_replication_origin` 行 | `tablesync.c:1436-1455`、`pg_subscription.c:320-347` |
| 本地写入走什么路径 | `BeginCopyFrom` + `CopyFrom` + 读回调,普通 COPY FROM 机器 | `tablesync.c:1276-1284`、`801-812` |
| 数据一致性靠什么 | 发布端 REPEATABLE READ 事务 + 槽的 `CRS_USE_SNAPSHOT`,靠快照不靠锁 | `tablesync.c:1485-1493` |
| 槽是临时的吗 | 持久(`temporary=false`),SYNCDONE 才删;PG16 起改持久扛重入 | `tablesync.c:1491`、`335-345` |
| 为什么不拿强锁 | 同步期间不能挡 leader apply 的增量重映射 | `tablesync.c:1462-1468` 注释 |
| READY 收尾为何提 DDL | 与 `AlterSubscription_refresh` 同锁序,防两个目录写方死锁 | `tablesync.c:498-519` |
| catchup 用哪套机器 | `start_apply`,与 apply worker 同一条重放路径 | `tablesync.c:1721-1744` |
| 窗口内 TRUNCATE 会怎样 | 照常重放,copy 数据清空后由后续变更重灌 | `tablesync.c:1721-1744` + apply 路径 |
| DDL 同步系统把建表放哪 | apply worker 按事务序执行;tablesync 只搬数据 | 设计稿:概要设计 §10.2/10.3 |

---

## 7. 结尾:带走的产物与下一篇

带走三样:**一句钉死的结论**——DDL 不在表同步的任何一步执行,能触发表同步的只有订阅自己的 DDL,它写的台账不是表;**一份 worker 执行清单**——两类目录写入 + 一条 COPY 流水线 + 快照合同,再无其他;**一张 DDL 相遇地图**——copy 前(契约违约,报错循环)、copy 中(两端互堵,槽兜底)、catchup(照常重放,漂移不愈合),外加订阅侧 REFRESH 的锁序共存。

顺着读:表同步状态机的全貌与 `should_apply_changes_for_rel` 的衔接在主线章[订阅端 apply 与 DDL 同步：远端事务怎么在本地重放](./learning-path/23-subscription-apply-and-ddl-sync.md);「DDL 之后怎么拉起 tablesync」在[DDL 同步：apply worker 怎么跟上 DML](../../L14-replication-logical/postgresql-logical-replication-ddl-trigger-apply-worker/index.html)(PG17+Babelfish 推演视角);分区表同步的特有处理(父表 `ONLY` 拷贝、分区子表各自同步)在[分区表：逻辑复制的全链路](../../L14-replication-logical/postgresql-logical-replication-with-partitioned-tables/index.html);catchup 阶段重放的那套机器为什么能保序,在[ReorderBuffer：事务与变更流的绑定](../../L14-replication-logical/postgresql-logical-replication-reorderbuffer-transaction/index.html);§4 的互堵分析用的八级矩阵在[锁层级：三级锁与八级锁全景](../../L05-access-transam/postgresql-lock-levels/index.html),apply 侧锁语义在[锁与一致性：apply 端的接缝](../../L05-access-transam/postgresql-lock-consistency-apply/index.html)。
