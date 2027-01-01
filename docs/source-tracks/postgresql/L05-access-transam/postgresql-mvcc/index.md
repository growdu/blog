---
description: "想象一下，你正坐在一家 24 小时营业的自助图书馆里。顾客们进进出出，有人想改书里的一段话，有人想删掉某一页。如果每改一次都要把整本书收回柜台、贴上封条、再发出去，那这家图书馆基本就瘫痪了。"
---
# MVCC：一条数据的分身术

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿，结合 PostgreSQL 17 源码 | 2026-08-20 |
| growdu | 2026-12-24 复查升级至深稿基准：锚点全部重核到 REL_18_7，关键路径改逐字源码块，补可见性判定分支、快照与 xmax/xmin 时序、提示位 LSN 互锁三张 mermaid；纠正可见性文件位置、死元组判定方向、HOT 与冻结的实现方式四处旧说法 | 2026-12-24 |

> 本文是「MVCC 与事务」阶段「MVCC 与可见性」分块的一篇。配套源码版本：PostgreSQL 18.7（REL_18_7，本机 `/work/ai/cwork/postgres-rel18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`），文中行号全部按这棵树核过。同阶段相关篇目：
>
> - [事务：BEGIN 到 COMMIT 的双层世界](./postgresql-transaction-lifecycle/index.html)——XID 怎么分配、提交按什么次序收尾；本文只回答一行数据对谁可见
> - [锁层级：三级锁与八级锁全景](./postgresql-lock-levels/index.html)——「读不阻塞写」的另一半：PG 的读为什么几乎不上锁
> - [行锁：4 种锁模式与 MultiXact](./postgresql-row-lock-deep-dive/index.html)——xmax 除了记删除者，还能记「只锁不杀」的持锁人，那篇按锁模式展开
> - [RUNNING_XACTS：快照字段的演化](./postgresql-running-xacts-snapshot/index.html)——同一组 xmin/xmax/xip 字段，在逻辑复制里演化出另一套语义

想象一下，你正坐在一家 24 小时营业的自助图书馆里。顾客们进进出出，有人想改书里的一段话，有人想删掉某一页。如果每改一次都要把整本书收回柜台、贴上封条、再发出去，那这家图书馆基本就瘫痪了。

数据库面对的是同一个问题，而且更尖锐：一个报表查询要跑十分钟，这十分钟里所有 UPDATE 都排队等它；反过来，UPDATE 改到一半的行，并发 SELECT 又可能读到改了一半的状态。靠锁把读写串起来，两个方向都得付代价。

PostgreSQL 的解法是：数据从不原地修改。每次 UPDATE 都另写一个新版本，旧行原样留在磁盘上；每个读操作领到一张快照，照着快照挑一个属于自己时刻的版本。这就是 MVCC（Multi-Version Concurrency Control，多版本并发控制）——一行数据同时挂着多个分身，各归各的读者。

本文回答四个问题：① 快照是什么、它从哪来；② 一行数据可不可见按什么步骤判定；③ UPDATE/DELETE 之后磁盘上留下了什么；④ 提示位、combo CID、冻结各解决什么收尾问题。读者起点：你会写 SQL，知道事务「要么全做、要么全不做」，不需要先读事务生命周期那篇；读完能带走的产物是文末那张「现象 → 先看哪里」速查表。

判定本体与快照的源码落点先交代清楚。可见性规则的全部分支在 `src/backend/access/heap/heapam_visibility.c`；快照的获取与回收在 `src/backend/utils/time/snapmgr.c`；快照内容从 `src/backend/storage/ipc/procarray.c` 的 `GetSnapshotData` 来。

老读者若记得 tqual.c，那是 PG 12 之前的名字——2019 年它整体并进了 heapam_visibility.c，utils/time 目录今天只剩 snapmgr.c 和 combocid.c 两个执行单元。

---

## 为什么我们需要 MVCC

MVCC 之前的主流思路是两阶段锁（2PL）：读加共享锁（S），写加排他锁（X），读写互斥。代价是「只要有人握笔，别人连看都不行」——读要等写释放锁，写也要等读释放锁，一个长报表能把整张表锁到天荒地老。

MVCC 把读写拆成两条独立路径：写的人造一个新版本，不碰旧版本；读的人拿一张快照，照着快照读，不受任何人干扰。读不阻塞写，写也不阻塞读——这句口号的物理基础，就是磁盘上同时存在多个版本。下一个问题自然出现：这些版本怎么记「谁生的、谁杀的」。

---

## 版本而非锁：多版本的字面意思

一行数据 `users(id, name)`，`id=1` 叫 Alice，它可能经历这些变更：

```text
时刻 t1：Alice 提交 INSERT     id=1, name='Alice'    （版本 v1）
时刻 t2：Bob 改名并提交        v1 仍在（被废弃）+ v2: name='Bob'（新写入）
时刻 t3：Carol 删掉这一行      v1、v2 都还在磁盘上，只是不再对新快照可见
```

注意 v1、v2 在 t3 之后都还在磁盘上。它们没有被删掉，只是被打上了「不再可见」的状态——这就是「多版本」三个字的字面意思。

由此引出两个问题：一行数据怎么记下「我是谁生的、谁把我干掉的」；一个事务怎么决定哪个版本对它可见。答案分别在元组头和快照里。

---

## 元组头：t_xmin、t_xmax、t_cid

每一条堆表记录的最前面是一小段元数据，叫 tuple header。它不存用户数据，只回答「这条记录的来龙去脉」。字段定义在 `src/include/access/htup_details.h:HeapTupleFields`：

```c
/* src/include/access/htup_details.h:122-132 */
typedef struct HeapTupleFields
{
	TransactionId t_xmin;		/* inserting xact ID */
	TransactionId t_xmax;		/* deleting or locking xact ID */

	union
	{
		CommandId	t_cid;		/* inserting or deleting command ID, or both */
		TransactionId t_xvac;	/* old-style VACUUM FULL xact ID */
	}			t_field3;
} HeapTupleFields;
```

四个字段各管一件事：t_xmin 记插入者；t_xmax 记删除或锁定者，0 即 InvalidTransactionId（「还没人动过」）；t_cid 是命令号，与 t_xvac 共用同一块 4 字节；t_ctid 平时指向自己，被 UPDATE 后改指新版本。

`t_infomask` 是一个 uint16 标志位。与可见性直接相关的六个位定义在 `src/include/access/htup_details.h:HEAP_XMIN_COMMITTED`：

```c
/* src/include/access/htup_details.h:228-233 */
#define HEAP_XMIN_COMMITTED		0x0100	/* t_xmin committed */
#define HEAP_XMIN_INVALID		0x0200	/* t_xmin invalid/aborted */
#define HEAP_XMIN_FROZEN		(HEAP_XMIN_COMMITTED|HEAP_XMIN_INVALID)
#define HEAP_XMAX_COMMITTED		0x0400	/* t_xmax committed */
#define HEAP_XMAX_INVALID		0x0800	/* t_xmax invalid/aborted */
#define HEAP_XMAX_IS_MULTI		0x1000	/* t_xmax is a MultiXactId */
```

前两位是同一事务的两种结局，所以 `HEAP_XMIN_FROZEN` 直接定义为两者之和（0x0300）——一个「永远可见」的合成状态，冻结一节会用到。`HEAP_XMAX_IS_MULTI` 位涉及行锁的多人共享，展开在行锁篇。

---

## 一个元组的一生：插入、删除、更新

建一张贯穿全文的示例表：

```sql
CREATE TABLE account (
    id      int PRIMARY KEY,
    name    text,
    balance int
);

INSERT INTO account VALUES (1, 'Alice', 100);
```

### 插入：xmax 留空的初始状态

假设这条 INSERT 由 XID=100 执行。元组头由 `heap_prepare_insert` 初始化，关键几行在 `src/backend/access/heap/heapam.c:heap_prepare_insert`：

```c
/* src/backend/access/heap/heapam.c:2316-2324 */
	tup->t_data->t_infomask &= ~(HEAP_XACT_MASK);
	tup->t_data->t_infomask2 &= ~(HEAP2_XACT_MASK);
	tup->t_data->t_infomask |= HEAP_XMAX_INVALID;
	HeapTupleHeaderSetXmin(tup->t_data, xid);
	if (options & HEAP_INSERT_FROZEN)
		HeapTupleHeaderSetXminFrozen(tup->t_data);

	HeapTupleHeaderSetCmin(tup->t_data, cid);
	HeapTupleHeaderSetXmax(tup->t_data, 0); /* for cleanliness */
```

此刻磁盘上那一行是：t_xmin=100、t_xmax=0、t_infomask 带 HEAP_XMAX_INVALID。

两点值得留意。插入者自己只写 xmin 和 cid，不打任何「已提交」标；HEAP_XMIN_COMMITTED 要等第一个读者来打。t_xmax=0 配上 HEAP_XMAX_INVALID，意思是「没被任何人删除」。

### 删除：原地改一个 xmax

事务 XID=200 执行 `DELETE FROM account WHERE id = 1;`。heap_delete 在临界区里只改元组头，源码在 `src/backend/access/heap/heapam.c:heap_delete`：

```c
/* src/backend/access/heap/heapam.c:3127-3136 */
	/* store transaction information of xact deleting the tuple */
	tp.t_data->t_infomask &= ~(HEAP_XMAX_BITS | HEAP_MOVED);
	tp.t_data->t_infomask2 &= ~HEAP_KEYS_UPDATED;
	tp.t_data->t_infomask |= new_infomask;
	tp.t_data->t_infomask2 |= new_infomask2;
	HeapTupleHeaderClearHotUpdated(tp.t_data);
	HeapTupleHeaderSetXmax(tp.t_data, new_xmax);
	HeapTupleHeaderSetCmax(tp.t_data, cid, iscombo);
	/* Make sure there is no forward chain link in t_ctid */
	tp.t_data->t_ctid = tp.t_self;
```

没有「抹掉」这回事：写 xmax、写 cmax、t_ctid 指回自己，三步完事。用户数据一个字节没动。XID=200 提交后，这行就是一条对绝大多数新快照不可见的死元组，物理空间要等 VACUUM 回收。

### 更新：版本链的诞生

事务 XID=300 执行 `UPDATE account SET balance = 200 WHERE id = 1;`。heap_update 做两件事。先把新版本的元组头备好，`src/backend/access/heap/heapam.c:heap_update`：

```c
/* src/backend/access/heap/heapam.c:3876-3882 */
	newtup->t_data->t_infomask &= ~(HEAP_XACT_MASK);
	newtup->t_data->t_infomask2 &= ~(HEAP2_XACT_MASK);
	HeapTupleHeaderSetXmin(newtup->t_data, xid);
	HeapTupleHeaderSetCmin(newtup->t_data, cid);
	newtup->t_data->t_infomask |= HEAP_UPDATED | infomask_new_tuple;
	newtup->t_data->t_infomask2 |= infomask2_new_tuple;
	HeapTupleHeaderSetXmax(newtup->t_data, xmax_new_tuple);
```

然后在同一个临界区里插入新版本并改写旧版本，`src/backend/access/heap/heapam.c:heap_update`：

```c
/* src/backend/access/heap/heapam.c:4270-4283 */
	RelationPutHeapTuple(relation, newbuf, heaptup, false); /* insert new tuple */

	/* Clear obsolete visibility flags, possibly set by ourselves above... */
	oldtup.t_data->t_infomask &= ~(HEAP_XMAX_BITS | HEAP_MOVED);
	oldtup.t_data->t_infomask2 &= ~HEAP_KEYS_UPDATED;
	/* ... and store info about transaction updating this tuple */
	Assert(TransactionIdIsValid(xmax_old_tuple));
	HeapTupleHeaderSetXmax(oldtup.t_data, xmax_old_tuple);
	oldtup.t_data->t_infomask |= infomask_old_tuple;
	oldtup.t_data->t_infomask2 |= infomask2_old_tuple;
	HeapTupleHeaderSetCmax(oldtup.t_data, cid, iscombo);

	/* record address of new tuple in t_ctid of old one */
	oldtup.t_data->t_ctid = heaptup->t_self;
```

旧版本写上 xmax=300，t_ctid 指向新版本——版本链就此成形：

```text
┌──────────────────────┐    t_ctid     ┌──────────────────────┐
│ v1 (0,1)             │ ────────────► │ v2 (0,4)             │
│ xmin=100, xmax=300   │               │ xmin=300, xmax=0     │
│ balance=100          │               │ balance=200          │
└──────────────────────┘               └──────────────────────┘
```

「UPDATE 等于 DELETE+INSERT」这句老话在物理层是真的：旧行标死、新行另写，只是在用户看来像原地改。上面跳过的 HOT 分支（4253-4268 打 `HeapTupleSetHotUpdated` / `HeapTupleSetHeapOnly` 标）意味着索引可以不跟着动，机制在 HOT 一节展开。

---

## 快照：每个事务眼中的世界

版本链有了，下一个问题：一个事务怎么决定哪一版对它可见。PG 的答案是快照。核心字段定义在 `src/include/utils/snapshot.h:SnapshotData`：

```c
/* src/include/utils/snapshot.h:153-183（节选，省略了字段之间的注释） */
	TransactionId xmin;			/* all XID < xmin are visible to me */
	TransactionId xmax;			/* all XID >= xmax are invisible to me */

	/*
	 * note: all ids in xip[] satisfy xmin <= xip[i] < xmax
	 */
	TransactionId *xip;
	uint32		xcnt;			/* # of xact ids in xip[] */

	TransactionId *subxip;
	int32		subxcnt;		/* # of xact ids in subxip[] */

	CommandId	curcid;			/* in my xact, CID < curcid are visible */
```

翻译成时间轴上的一个窗口：

```text
          ◄──── 这个快照能看到的世界 ────►
──┬──────────┬─────────────────┬───────────┬──────► XID
   │ 已结束   │  正在跑的事务    │ 已分配但  │
   │ 的老事务 │  (收进 xip[])   │ 未提交    │
   └──────────┴─────────────────┴──────xmax
              ↑
             xmin

  xmin = 还在跑的最小 XID(比它小的都已结束)
  xmax = latestCompletedXid + 1
```

xmin 不是「已提交区间的起点」，而是「还在跑的最小 XID」。比 xmin 小的 XID 要么已提交、要么已回滚，可以用区间直接判；落在 [xmin, xmax) 之间的，才需要逐个查 xip 数组。

这两个值由 `GetSnapshotData` 算出，全程握着 ProcArrayLock 共享锁。xmax 定死为 latestCompletedXid 加一，xmin 从 xmax 起往下压，再把在跑 XID 收进 xip，`src/backend/storage/ipc/procarray.c:GetSnapshotData`：

```c
/* src/backend/storage/ipc/procarray.c:2247-2324（节选，省略了锁与重用路径） */
	/* xmax is always latestCompletedXid + 1 */
	xmax = XidFromFullTransactionId(latest_completed);
	TransactionIdAdvance(xmax);
	Assert(TransactionIdIsNormal(xmax));

	/* initialize xmin calculation with xmax */
	xmin = xmax;

	/* take own xid into account, saves a check inside the loop */
	if (TransactionIdIsNormal(myxid) && NormalTransactionIdPrecedes(myxid, xmin))
		xmin = myxid;
	...
	/*
	 * Skip over backends doing logical decoding which manages xmin
	 * separately (check below) and ones running LAZY VACUUM.
	 */
	statusFlags = allStatusFlags[pgxactoff];
	if (statusFlags & (PROC_IN_LOGICAL_DECODING | PROC_IN_VACUUM))
		continue;

	if (NormalTransactionIdPrecedes(xid, xmin))
		xmin = xid;

	/* Add XID to snapshot. */
	xip[count++] = xid;
```

logical decoding 的进程自己管 xmin，LAZY VACUUM 通常不分配 XID，都不进 xip。扫描结束后 xmin/xmax/xcnt/curcid 一次性写回快照（`src/backend/storage/ipc/procarray.c:GetSnapshotData`）。

curcid 是同一事务内部的「语句号」，它让快照能区分「本事务更早语句写的」与「本条语句刚开始后才写的」，可见性判定一节会看到它上岗。快照拍完之后，「某个 XID 对它来说算不算在跑」由 `XidInMVCCSnapshot` 回答，住在 `src/backend/utils/time/snapmgr.c:XidInMVCCSnapshot`：

```c
/* src/backend/utils/time/snapmgr.c:1905-1961（节选，省略了恢复期与溢出分支） */
	/* Any xid < xmin is not in-progress */
	if (TransactionIdPrecedes(xid, snapshot->xmin))
		return false;
	/* Any xid >= xmax is in-progress */
	if (TransactionIdFollowsOrEquals(xid, snapshot->xmax))
		return true;
	...
	if (!snapshot->suboverflowed)
	{
		/* we have full data, so search subxip */
		if (pg_lfind32(xid, snapshot->subxip, snapshot->subxcnt))
			return true;
	}
	...
	if (pg_lfind32(xid, snapshot->xip, snapshot->xcnt))
		return true;
```

三段式：先做区间判定淘汰大多数 XID，再查子事务数组，最后查顶层 xip。返回 true 的含义是「还在跑」——可见性判定里，插入者「还在跑」意味着不可见，删除者「还在跑」反而意味着旧行还活着。

---

## 可见性判定：HeapTupleSatisfiesMVCC 的分支全景

扫描到一行时，执行器把元组和快照一起交给 `HeapTupleSatisfiesVisibility`。它是个按 `snapshot->snapshot_type` 分发的入口（`src/backend/access/heap/heapam_visibility.c:HeapTupleSatisfiesVisibility`）。

普通查询走 SNAPSHOT_MVCC，逻辑复制解码走 HISTORIC_MVCC，VACUUM 走 NON_VACUUMABLE，另有 SELF/ANY/TOAST/DIRTY 四种特殊快照。

普通查询落到 `HeapTupleSatisfiesMVCC`。它的骨架是两道闸门：先过「插入者提交了吗」，再过「删除者提交了吗」。

第一道闸门里，本事务自己写的行单独处理（`src/backend/access/heap/heapam_visibility.c:HeapTupleSatisfiesMVCC`）：xmin 是自己的 XID 时改看命令号，`HeapTupleHeaderGetCmin(tuple) >= snapshot->curcid` 即「插入发生在本条扫描开始之后」，判不可见；否则可见。

curcid 在这里上岗——「本条语句开始前插入的行，本条语句看得见」，语句级自见的物理实现。

别人插入的行走快照判定，`src/backend/access/heap/heapam_visibility.c:HeapTupleSatisfiesMVCC`：

```c
/* src/backend/access/heap/heapam_visibility.c:1063-1074 */
		else if (XidInMVCCSnapshot(HeapTupleHeaderGetRawXmin(tuple), snapshot))
			return false;
		else if (TransactionIdDidCommit(HeapTupleHeaderGetRawXmin(tuple)))
			SetHintBits(tuple, buffer, HEAP_XMIN_COMMITTED,
						HeapTupleHeaderGetRawXmin(tuple));
		else
		{
			/* it must have aborted or crashed */
			SetHintBits(tuple, buffer, HEAP_XMIN_INVALID,
						InvalidTransactionId);
			return false;
		}
```

顺序很讲究：先问「还在跑吗」（查内存里的快照数组），再问「提交了吗」（查 pg_xact）。反过来的话，刚提交的事务可能被误判成崩溃。这个次序约束写在文件头注释里（`src/backend/access/heap/heapam_visibility.c`），文件头同时声明了：MVCC 快照用 XidInMVCCSnapshot 替代 IsInProgress，其余逻辑一致。

还有一个容易漏掉的分支：提示位已经标了「已提交」的行，仍要再过一次快照窗口，`src/backend/access/heap/heapam_visibility.c:HeapTupleSatisfiesMVCC`：

```c
/* src/backend/access/heap/heapam_visibility.c:1076-1082 */
	else
	{
		/* xmin is committed, but maybe not according to our snapshot */
		if (!HeapTupleHeaderXminFrozen(tuple) &&
			XidInMVCCSnapshot(HeapTupleHeaderGetRawXmin(tuple), snapshot))
			return false;		/* treat as still in progress */
	}
```

「已提交」是全库事实，「可见」是快照私事。别的会话打上的提示位，挡不住本快照把已提交的插入者继续当成「在跑」。

第一道闸门过了，说明插入者对我而言已完成。第二道闸门看 xmax：xmax 无效（从没人动过，或删它的事务回滚了）与「只锁不杀」（`HEAP_XMAX_IS_LOCKED_ONLY`，SELECT FOR UPDATE 之类，见行锁篇）都直接判活，对应 `heapam_visibility.c:HeapTupleSatisfiesMVCC` 的两个提前返回。

剩下的是真正的删除判定，单 xmax 的路径在 `src/backend/access/heap/heapam_visibility.c:HeapTupleSatisfiesMVCC`：

```c
/* src/backend/access/heap/heapam_visibility.c:1119-1153 */
	if (!(tuple->t_infomask & HEAP_XMAX_COMMITTED))
	{
		if (TransactionIdIsCurrentTransactionId(HeapTupleHeaderGetRawXmax(tuple)))
		{
			if (HeapTupleHeaderGetCmax(tuple) >= snapshot->curcid)
				return true;	/* deleted after scan started */
			else
				return false;	/* deleted before scan started */
		}

		if (XidInMVCCSnapshot(HeapTupleHeaderGetRawXmax(tuple), snapshot))
			return true;

		if (!TransactionIdDidCommit(HeapTupleHeaderGetRawXmax(tuple)))
		{
			/* it must have aborted or crashed */
			SetHintBits(tuple, buffer, HEAP_XMAX_INVALID,
						InvalidTransactionId);
			return true;
		}

		/* xmax transaction committed */
		SetHintBits(tuple, buffer, HEAP_XMAX_COMMITTED,
					HeapTupleHeaderGetRawXmax(tuple));
	}
	else
	{
		/* xmax is committed, but maybe not according to our snapshot */
		if (XidInMVCCSnapshot(HeapTupleHeaderGetRawXmax(tuple), snapshot))
			return true;		/* treat as still in progress */
	}

	/* xmax transaction committed */

	return false;
```

「杀我的人还在跑，我就还活着；提交了，我才真的死了」——这就是 MVCC 读写不互斥的全部秘密。把两道闸门画成分支图：

```mermaid
flowchart TB
    A["扫描到一条元组"] --> B{"xmin 提示位已标提交?"}
    B -->|"否,是当前事务"| C{"cmin ≥ curcid?"}
    B -->|"否,别人的行"| D{"xmin 在 xip 里?"}
    B -->|"是"| E{"未冻结且在 xip?"}
    C -->|"是"| F["不可见"]
    C -->|"否"| G["进入 xmax 闸门"]
    D -->|"在"| F
    D -->|"不在,已提交"| H["打 XMIN_COMMITTED 标"]
    D -->|"不在,已中止"| I["打 XMIN_INVALID 标,不可见"]
    E -->|"是"| F
    E -->|"否"| G
    H --> G
    G --> J{"xmax 无效或只锁?"}
    J -->|"是"| K["可见"]
    J -->|"否"| L{"删除者在 xip 或未提交?"}
    L -->|"是"| K
    L -->|"否"| M["不可见"]
```

整个判定没有一次加锁等待，读操作最重的动作只是查一张内存数组加一次 pg_xact 查询。

---

## 例子：一行数据在两个事务之间

让两个会话同时动一行数据，走一遍上面的分支。会话 1 先拍快照，会话 2 并发执行（拿到 XID=508）：

```sql
-- 会话 1
BEGIN;
SELECT pg_snapshot_xmin(pg_current_snapshot());
-- 示意值:xmin=500, xmax=510, xip={505, 508}
-- 会话 2（拿到 XID=508）
BEGIN;
UPDATE account SET balance = 200 WHERE id = 1;
-- 旧行 v1 写上 xmax=508,新行 v2 的 xmin=508,尚未提交
```

会话 1 此刻读这行，判定过程是：

```text
  快照: {xmin=500, xmax=510, xip=[505, 508]},v1: xmin=100, xmax=508

  第一步:xmin=100 < 500 → XidInMVCCSnapshot(100)=false(早已结束)
  第二步:xmax=508,500 ≤ 508 < 510 且 508 ∈ xip
         → XidInMVCCSnapshot(508)=true → 删除者「还在跑」
  → 返回 true:v1 对我可见,balance=100
```

> 500、510、{505, 508} 都是示意值，实际取决于你库里当时的并发。现场看真实值：`SELECT pg_current_snapshot();`

会话 2 提交之后，508 置位 pg_xact。会话 1 若是 Read Committed，下一条语句重拍快照，508 已不在新的 xip 里，v1 当场变死，读出 v2 的 200。若会话 1 是 Repeatable Read，快照不动，508 对它来说永远是「快照时刻还在跑」，v1 一直可见。两种结局的差别只在一件事：快照换不换。

---

## 隔离级别：快照换新的频率

四种 SQL 隔离级别的常量按 0-3 编号（`src/include/access/xact.h:XACT_READ_UNCOMMITTED`），内核真正区分的只有两档，`src/include/access/xact.h:IsolationUsesXactSnapshot`：

```c
/* src/include/access/xact.h:51-52 */
#define IsolationUsesXactSnapshot() (XactIsoLevel >= XACT_REPEATABLE_READ)
#define IsolationIsSerializable() (XactIsoLevel == XACT_SERIALIZABLE)
```

源码注释说得直白：内核实现三档隔离语义，≥ RR 的两档每事务一张快照，其余每条语句一张。Read Uncommitted 这个名字 PG 也收（GUC 枚举里有它，`guc_tables.c:isolation_level_options`），但没有任何分支给它特殊待遇——数值 0 落进「每语句一张」的档位，行为与 Read Committed 一致。

快照换不换的判决点在 `GetTransactionSnapshot`，`src/backend/utils/time/snapmgr.c:GetTransactionSnapshot`：

```c
/* src/backend/utils/time/snapmgr.c:315-337 */
		if (IsolationUsesXactSnapshot())
		{
			/* First, create the snapshot in CurrentSnapshotData */
			if (IsolationIsSerializable())
				CurrentSnapshot = GetSerializableTransactionSnapshot(&CurrentSnapshotData);
			else
				CurrentSnapshot = GetSnapshotData(&CurrentSnapshotData);
			/* Make a saved copy */
			CurrentSnapshot = CopySnapshot(CurrentSnapshot);
			FirstXactSnapshot = CurrentSnapshot;
			/* Mark it as "registered" in FirstXactSnapshot */
			FirstXactSnapshot->regd_count++;
			pairingheap_add(&RegisteredSnapshots, &FirstXactSnapshot->ph_node);
		}
		else
			CurrentSnapshot = GetSnapshotData(&CurrentSnapshotData);

		FirstSnapshotSet = true;
		return CurrentSnapshot;
	}

	if (IsolationUsesXactSnapshot())
		return CurrentSnapshot;
```

RR 与 Serializable 的第一张快照被 `CopySnapshot` 拷贝出来挂进注册表，此后每次调用原样返回；RC 每次都重新调 `GetSnapshotData`。

默认级别由 `default_transaction_isolation` 决定，缺省值是 `XACT_READ_COMMITTED`（`src/backend/utils/misc/guc_tables.c:ConfigureNamesEnum`）。两种策略的差别放在一次并发里看：

```mermaid
sequenceDiagram
    autonumber
    participant S1 as 会话1(读者)
    participant S2 as 会话2(写者,XID=508)
    participant P as pg_xact
    S1->>S1: 拍快照 {xmin=500, xmax=510, xip=[505,508]}
    S2->>S2: UPDATE:旧行 xmax=508,新行 xmin=508
    S1->>S1: 读旧行:508 ∈ xip → 删除者「在跑」→ 见 v1
    S2->>P: COMMIT,508 置位
    S1->>S1: RC:重拍快照,508 不在新 xip → 见 v2
    S1->>S1: RR:快照不动,508 仍算「在跑」→ 仍见 v1
    Note over S1,P: 可见性的裁决基准永远是「快照那一刻」,不是「现在」
```

RR 靠「一张永不换的快照」防住脏读、不可重复读与幻读，代价是不加间隙锁；Serializable 在 RR 之上加 SSI，用谓词锁跟踪读写依赖。两者的加锁面在锁层级篇展开。

---

## 死元组判定：VACUUM 的回收标准

UPDATE/DELETE 越多，磁盘上不可见的版本越多。一行经历五次 UPDATE 之后，版本链 v1 ←─t_ctid─ v2 ←─ … ←─ v5 里前四个全部不可见，只有 v5 活着。

VACUUM 负责回收，但它不能回收任何「还有人看」的版本——判定用的不是 MVCC 快照，而是 `HeapTupleSatisfiesVacuum`，`src/backend/access/heap/heapam_visibility.c:HeapTupleSatisfiesVacuum`：

```c
/* src/backend/access/heap/heapam_visibility.c:1170-1190 */
HTSV_Result
HeapTupleSatisfiesVacuum(HeapTuple htup, TransactionId OldestXmin,
						 Buffer buffer)
{
	TransactionId dead_after = InvalidTransactionId;
	HTSV_Result res;

	res = HeapTupleSatisfiesVacuumHorizon(htup, buffer, &dead_after);

	if (res == HEAPTUPLE_RECENTLY_DEAD)
	{
		Assert(TransactionIdIsValid(dead_after));

		if (TransactionIdPrecedes(dead_after, OldestXmin))
			res = HEAPTUPLE_DEAD;
	}
	else
		Assert(!TransactionIdIsValid(dead_after));

	return res;
}
```

分工明确：`HeapTupleSatisfiesVacuumHorizon` 判「这个元组的删除者是谁」，把删除者 XID 写进 dead_after；外包一层再对比地平线。删除者已提交的行先判 RECENTLY_DEAD，落点在 `src/backend/access/heap/heapam_visibility.c:HeapTupleSatisfiesVacuumHorizon`：

```c
/* src/backend/access/heap/heapam_visibility.c:1422-1423 */
	*dead_after = HeapTupleHeaderGetRawXmax(tuple);
	return HEAPTUPLE_RECENTLY_DEAD;
```

方向别记反：`TransactionIdPrecedes(dead_after, OldestXmin)` 是 dead_after < OldestXmin 才转 DEAD——删除者比「所有还在跑的事务里最老的那个」更老，才说明没有任何在跑事务还能看见它。

OldestXmin 由 `vacuum_get_cutoffs` 取得（`src/backend/commands/vacuum.c:vacuum_get_cutoffs` 调 `GetOldestNonRemovableTransactionId`，后者按表类型在 `procarray.c:GetOldestNonRemovableTransactionId` 汇总各路地平线）。

一个拖了半小时的长事务，会把 OldestXmin 钉在半小时前，期间所有死元组都停在 RECENTLY_DEAD，表膨胀就是这么来的。

---

## HOT：同页 UPDATE 可以不动索引

每次 UPDATE 都新写一行，索引项指向旧 TID，岂不是所有索引都要重写？PG 的优化叫 HOT（Heap-Only Tuples）：新版本落在同一页、且索引列没被修改时，索引完全不用动，读者顺着旧行的 t_ctid 就能找到新版。决策点在 `heap_update`，`src/backend/access/heap/heapam.c:heap_update`：

```c
/* src/backend/access/heap/heapam.c:4133-4142 */
	if (newbuf == buffer)
	{
		/*
		 * Since the new tuple is going into the same page, we might be able
		 * to do a HOT update.  Check if any of the index columns have been
		 * changed.
		 */
		if (!bms_overlap(modified_attrs, hot_attrs))
		{
			use_hot_update = true;
```

两个条件缺一不可：新元组与旧元组同页（newbuf == buffer），且修改的属性不与任何索引列重叠（hot_attrs 是所有索引覆盖的属性集）。跨页了，或者改了索引列，就只能走完整路径、更新全部索引。

---

## 怎么亲眼看到版本链

前面讲的 xmin/xmax/提示位都是图上的符号。用 pageinspect 把真实字节抠出来：

```sql
CREATE EXTENSION pageinspect;

-- 第 0 页上的每个元组:lp 是行指针,t_ctid 是版本链入口
-- t_infomask 按 2 的幂读:256=XMIN_COMMITTED, 1024=XMAX_COMMITTED,
-- 768(256+512)=XMIN_FROZEN
SELECT lp, t_xmin, t_xmax, t_ctid, t_infomask,
       (t_infomask & 256)  <> 0 AS xmin_committed,
       (t_infomask & 1024) <> 0 AS xmax_committed,
       (t_infomask & 768)  = 768 AS xmin_frozen
  FROM heap_page_items(get_raw_page('account', 0));
```

对照提示位定义逐位核对即可。顺带一个易错点：`heap_page_items` 返回的 t_xmin/t_xmax 是 32 位 xid，喂给 `pg_xact_status` 要显式转成 xid8——`pg_xact_status(t_xmin::xid8)`，PG 13 起它只收 xid8，两者之间没有隐式转换。

---

## 提示位：给判定结果打缓存

回到判定的代码，`SetHintBits` 反复出现。它的实现只有二十行，`src/backend/access/heap/heapam_visibility.c:SetHintBits`：

```c
/* src/backend/access/heap/heapam_visibility.c:113-132 */
static inline void
SetHintBits(HeapTupleHeader tuple, Buffer buffer,
			uint16 infomask, TransactionId xid)
{
	if (TransactionIdIsValid(xid))
	{
		/* NB: xid must be known committed here! */
		XLogRecPtr	commitLSN = TransactionIdGetCommitLSN(xid);

		if (BufferIsPermanent(buffer) && XLogNeedsFlush(commitLSN) &&
			BufferGetLSNAtomic(buffer) < commitLSN)
		{
			/* not flushed and no LSN interlock, so don't set hint */
			return;
		}
	}

	tuple->t_infomask |= infomask;
	MarkBufferDirtyHint(buffer, true);
}
```

动机很直接：判定最重的一步是查 pg_xact（事务提交日志）。查过一次，结论就该留在元组头上，下次扫到直接看 t_infomask，pg_xact 都不用碰。

```mermaid
flowchart LR
    A["读到元组,提示位未标"] --> B{"XidInMVCCSnapshot<br/>判定已不在跑?"}
    B -->|"否"| C["不可见,结束(在跑或待定)"]
    B -->|"是"| D["TransactionIdDidCommit<br/>查 pg_xact"]
    D -->|"已中止"| E["置 XMIN_INVALID<br/>这个标永远可以打"]
    D -->|"已提交"| F{"提交记录已落盘?<br/>LSN 互锁"}
    F -->|"未落盘"| G["暂不打标<br/>下次重判"]
    F -->|"已落盘"| H["SetHintBits 置位<br/>MarkBufferDirtyHint"]
    H --> I["后续读者直接看 t_infomask<br/>不再查 pg_xact"]
```

图里那道 LSN 互锁是提示位的纪律所在。函数上方的注释（`src/backend/access/heap/heapam_visibility.c`）写明了约束：只有确认提交记录先于数据页落盘，才允许打「已提交」标——读者可能只握着共享锁，没法推页面的 LSN，只能靠「提交 LSN ≤ 页面 LSN」判断顺序；条件不满足就放弃打标，等下一次读再试。

打标本身是写共享缓冲区的动作（MarkBufferDirtyHint），推迟到不得不查 pg_xact 的时刻才做，避免给热点页平添写放大。回滚那一侧没有这个约束：中止状态永远可以立即打标，崩溃恢复本来就把「没有提交记录」当回滚处理。

---

## 同事务边插边删：combo CID

t_cid 只有 4 字节，却要同时回答「谁插的（cmin）」和「谁删的（cmax）」。多数时候两者只用其一，直接共存即可；但同一个事务里先 INSERT 再 DELETE 同一行，两个字段就打架了。

PG 的解法叫 combo CID，机制在 `src/backend/utils/time/combocid.c` 顶部注释里讲得很清楚（`src/backend/utils/time/combocid.c`）：给这种行发一个「组合命令号」，cmin/cmax 的真实值记在后端私有数组里，事务结束即弃。

需要 combo 的判决在 `HeapTupleHeaderAdjustCmax`（删除路径必经），`src/backend/utils/time/combocid.c:HeapTupleHeaderAdjustCmax`：

```c
/* src/backend/utils/time/combocid.c:152-175 */
void
HeapTupleHeaderAdjustCmax(const HeapTupleHeaderData *tup,
						  CommandId *cmax,
						  bool *iscombo)
{
	/*
	 * If we're marking a tuple deleted that was inserted by (any
	 * subtransaction of) our transaction, we need to use a combo command id.
	 * Test for HeapTupleHeaderXminCommitted() first, because it's cheaper
	 * than a TransactionIdIsCurrentTransactionId call.
	 */
	if (!HeapTupleHeaderXminCommitted(tup) &&
		TransactionIdIsCurrentTransactionId(HeapTupleHeaderGetRawXmin(tup)))
	{
		CommandId	cmin = HeapTupleHeaderGetCmin(tup);

		*cmax = GetComboCommandId(cmin, *cmax);
		*iscombo = true;
	}
	else
	{
		*iscombo = false;
	}
}
```

判定的形状是一条两叉路：删除的行不是自己插的，t_cid 直接存 cmax；是自己（含子事务）插的，`GetComboCommandId` 登记一组 (cmin, cmax) 映射、返回一个 combo 号，t_cid 存 combo 并置上 HEAP_COMBOCID 位（0x0020）。

此后 `HeapTupleHeaderGetCmin`/`GetCmax` 按 combo 查映射数组还原真实值。combo CID 只对生成它的事务有意义，所以映射数组放在 TopTransactionContext，事务一结束连数组带哈希表一起清空（AtEOXact_ComboCid）——别的会话永远不需要读 cmin/cmax，它们只看提示位和 pg_xact。

---

## 冻结：让老 XID 退出比较

XID 是 32 位、模 2^32 循环比较的。一个老事务的 xmin 距当前 XID 超过 2^31（约 21 亿）时，比较语义会让它反过来显得「来自未来」，可见性判定整个乱掉。所以 VACUUM 有冻结这道工序：把老到没人再看的元组的 xmin 标成「永久可见」，从此不再参与 XID 比较。三个保留 XID 的常量在 `transam.h:InvalidTransactionId`：

```c
/* src/include/access/transam.h:31-33 */
#define InvalidTransactionId		((TransactionId) 0)
#define BootstrapTransactionId		((TransactionId) 1)
#define FrozenTransactionId			((TransactionId) 2)
```

常见旧说法是「冻结把 xmin 改写成 2」——现代冻结不这么干。`heap_prepare_freeze_tuple` 只决定「哪些字段要动」，动作是打 HEAP_XMIN_FROZEN 位、xmin 原值保留，`src/backend/access/heap/heapam.c:heap_prepare_freeze_tuple`：

```c
/* src/backend/access/heap/heapam.c:7500-7535（节选，省略了 xmax 侧的对称逻辑） */
		/* Will set freeze_xmax flags in freeze plan below */
		freeze_xmax = TransactionIdPrecedes(xid, cutoffs->OldestXmin);
		...

	if (freeze_xmin)
	{
		Assert(!xmin_already_frozen);

		frz->t_infomask |= HEAP_XMIN_FROZEN;
	}
```

freeze_xmin 的条件是 xmin 已老于 OldestXmin。真正的字段改写发生在 `heap_execute_freeze_tuple`（`src/include/access/heapam.h:heap_execute_freeze_tuple`）：

```c
/* src/include/access/heapam.h:441-453 */
heap_execute_freeze_tuple(HeapTupleHeader tuple, HeapTupleFreeze *frz)
{
	HeapTupleHeaderSetXmax(tuple, frz->xmax);

	if (frz->frzflags & XLH_FREEZE_XVAC)
		HeapTupleHeaderSetXvac(tuple, FrozenTransactionId);

	if (frz->frzflags & XLH_INVALID_XVAC)
		HeapTupleHeaderSetXvac(tuple, InvalidTransactionId);

	tuple->t_infomask = frz->t_infomask;
	tuple->t_infomask2 = frz->t_infomask2;
}
```

xmin 本身不被覆盖，被置成 FrozenTransactionId 的是 t_xvac——那是 pre-9.0 旧式 VACUUM FULL 迁移标记的特例路径。冻结哪些行由 FreezeLimit 决定，算法在 `src/backend/commands/vacuum.c:vacuum_get_cutoffs`：

```c
/* src/backend/commands/vacuum.c:1203-1209 */
	/* Compute FreezeLimit, being careful to generate a normal XID */
	cutoffs->FreezeLimit = nextXID - freeze_min_age;
	if (!TransactionIdIsNormal(cutoffs->FreezeLimit))
		cutoffs->FreezeLimit = FirstNormalTransactionId;
	/* FreezeLimit must always be <= OldestXmin */
	if (TransactionIdPrecedes(cutoffs->OldestXmin, cutoffs->FreezeLimit))
		cutoffs->FreezeLimit = cutoffs->OldestXmin;
```

冻结拖不得：全库最老的未冻结 XID 一旦逼近回卷边界，autovacuum 会被强制拉起做 anti-wraparound 清扫，再拖下去整个库拒收新事务。那套「四道限」的推算与停摆次序在事务生命周期篇展开，本文只负责判定侧：冻结后的行，第一道闸门里 `HeapTupleHeaderXminFrozen` 为真，直接越过 XID 比较。

---

## 总结：三种视角看同一行

MVCC 的机制全部围绕一行数据的三个视角：元组的视角——我是谁生的（t_xmin），被谁杀的（t_xmax），我的下一代在哪（t_ctid）；快照的视角——拍照那一刻，谁已结束（< xmin），谁还在跑（xip 里），谁的语句号在我之前（curcid）；回收的视角——还有没有任何在跑事务能看见这个旧版本（OldestXmin 地平线）。

四个收尾机制各补一块短板：提示位是视角 1 与视角 2 之间的缓存，HOT 是版本链对索引的豁免，combo CID 是 4 字节 t_cid 的复用方案，冻结是把视角 1 的比较彻底退役的终局手段。代价也一一对应：版本永远先写后删，表膨胀要靠 VACUUM；长事务钉住 OldestXmin，回收就得等；XID 空间有限，冻结拖不得。

---

## 速查表：现象 → 先看哪里

| 现象 | 先看哪里 | 源码落点 |
| --- | --- | --- |
| RC 下同一查询两次结果行数不同 | 每条语句重拍快照，事务级分支不生效 | `snapmgr.c:GetTransactionSnapshot` |
| RR 下仍读到旧版本 | 快照被 CopySnapshot 固定，后提交一律不可见 | 同上 |
| 刚提交的数据读不到 | 提交者还在快照 xip 里，判「在跑」 | `snapmgr.c:XidInMVCCSnapshot` |
| 表膨胀、VACUUM 收不掉 | 长事务钉住 OldestXmin，RECENTLY_DEAD 转不成 DEAD | `heapam_visibility.c:HeapTupleSatisfiesVacuum` |
| UPDATE 后索引变慢 | 跨页或索引列变更，没走 HOT | `heapam.c:heap_update` |
| 同事务边插边删后 cmin/cmax 不对 | t_cid 已合并为 combo CID，查后端映射数组 | `combocid.c:HeapTupleHeaderAdjustCmax` |
| 老表的 relfrozenxid 推不动 | 冻结只打 HEAP_XMIN_FROZEN 位，xmin 原值保留 | `heapam.c:heap_prepare_freeze_tuple` |
| pg_xact 查询频繁 | 提示位迟迟没打上，查 LSN 互锁是否长期拒绝 | `heapam_visibility.c:SetHintBits` |

理解了快照怎么拍、可见性怎么判，下一篇看 [RUNNING_XACTS：快照字段的演化](./postgresql-running-xacts-snapshot/index.html)就顺下来了：同一组 xmin/xmax/xip 字段在逻辑复制里被重新定义，那是快照概念的第二次生命。

想先补事务本身的收尾次序，回看 [事务：BEGIN 到 COMMIT 的双层世界](./postgresql-transaction-lifecycle/index.html)。

## 参考资料

- PostgreSQL 18.7 源码（REL_18_7，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）：`heapam_visibility.c`（全部可见性判定分支，tqual.c 的现代后继）、`utils/time/snapmgr.c`（快照获取与注册）、`storage/ipc/procarray.c`（`GetSnapshotData` 与回收地平线）、`utils/time/combocid.c`、`access/heap/heapam.c`（元组头改写、HOT、冻结）
- 《PostgreSQL 15 内部原理》，Egor Rogov
- [PostgreSQL Documentation — Concurrency Control](https://www.postgresql.org/docs/current/mvcc.html)
