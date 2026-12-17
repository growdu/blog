---
description: "在一台真跑的 PostgreSQL 18.7 上把三级锁与八级锁逐档演一遍:一条 UPDATE 的解剖、读挡 DDL、CIC 与写入共存、AE 排队插队拖住新读者、外键改键后插入被挡、死锁循环 1 秒被检测——每个实验都有 pg_locks 输出与 REL_18_7 源码落点。"
tldr: "三级是锁栈:自旋锁看不见、LWLock 微秒级、重量级锁才进 pg_locks;八级是第三级表锁的八个模式,每一档本文都给出真机会话实验——谁拿锁、谁被挡、等了几秒、源码哪一行在申请。行锁四种模式用两个外键案例对比着看。"
difficulty: 3
---

# 锁机制：三级与八级的现场对照

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,在一台真跑的 PostgreSQL 18.7 上逐级逐档重演锁行为,每个现场配 pg_locks 实拍与 REL_18_7 源码落点 | 2026-12-16 |

> 「锁机制」的机制面(锁栈怎么实现、冲突矩阵怎么编码、fastpath 与
> 排队规则)已有[锁层级：三级锁与八级锁全景](./postgresql-lock-levels/index.html)
> 一篇负责;本文负责另一半——**每一级、每一档,都给你一个真机会话
> 重演**:谁拿锁、`pg_locks` 长什么样、谁挡住谁、等了几秒。前置:
>
> - [锁层级：三级锁与八级锁全景](./postgresql-lock-levels/index.html)——三级锁栈与八级模式的源码全景,本文的实验在它给的框架里跑
> - [行锁：4 种锁模式与 MultiXact](./postgresql-row-lock-deep-dive/index.html)——行锁的 xmax/MultiXact 机制深挖,本文 §5 只拍它的现场
> - [共享内存：六个现场与源码对照](../../L03-storage/postgresql-shmem-scenes/index.html)——LWLock 与锁表都住在共享内存里,那篇拍了它们的出生

## 0. 钩子:一条 UPDATE 的解剖

先看一个最普通的写操作,事务里挂着未提交,此刻它的锁清单:

```sql
-- 会话 A
BEGIN; UPDATE t SET v = v + 1 WHERE id = 1;  -- 不提交
```

第三个会话里翻它的口袋:

```sql
SELECT locktype, mode, granted FROM pg_locks
WHERE pid = <A 的 pid> AND locktype NOT IN ('extension')
ORDER BY locktype;
```

```text
   locktype    |       mode       | granted
---------------+------------------+---------
 relation      | RowExclusiveLock | t
 relation      | RowExclusiveLock | t
 transactionid | ExclusiveLock    | t
 virtualxid    | ExclusiveLock    | t
(4 rows)
```

四行重量级锁:两张 relation(堆表 `t` 加它的主键索引,各一把
RowExclusive)、一个 transactionid(自己的事务号,Exclusive)、一个
virtualxid(本会话的虚拟事务号,Exclusive)。

但这只是**第三级**的账。这条语句在执行的一秒里,还动用了前两级
几十上百次——改元组前抢 buffer 的内容锁(LWLock)、在锁管理器的
分区锁下写哈希表(LWLock)、翻 ProcArray 时拿共享侧的自旋/LWLock
——它们一概不进 `pg_locks`。**一条 UPDATE 串起了三级,这就是
本文要逐级逐档走完的全部地图**。

## 1. 三级之第一级:自旋锁,一把你永远看不见的锁

自旋锁保护的临界区只有几条指令——改一个共享数组的计数、翻一个
标志位。它的实现是一行宏(展开自
`src/include/storage/s_lock.h:665`):

```c
// src/include/storage/s_lock.h:664-665
#define S_LOCK(lock) \
	(TAS(lock) ? s_lock((lock), __FILE__, __LINE__, __func__) : 0)
```

`TAS`(test-and-set)原子指令抢一下,抢不到就进 `s_lock` 原地转圈。
**它没有模式、没有队列、没有 pg_locks 条目、没有等待事件**——
设计如此:等一个自旋锁的时间尺度是纳秒,任何登记开销都比临界区
本身贵。

它这辈子只露一次脸,就是坏掉的时刻
（`src/backend/storage/lmgr/s_lock.c:89`):

```c
// src/backend/storage/lmgr/s_lock.c:89-90
	elog(PANIC, "stuck spinlock detected at %s, %s:%d",
		 func, file, line);
```

转圈超过时限(通常意味着持有人死在临界区里),进程组 PANIC,
postmaster 重启所有人。生产日志里见到 `stuck spinlock`,基本等于
「内核 bug 或硬件内存问题」,不是应用层能调的参数。所以本级的
「现场」只有这一条 PANIC 文案——**一把设计上不许你看见的锁**。

## 2. 三级之第二级:LWLock,微秒级的闸门

LWLock 保护「一小段代码对共享内存结构的访问」:改一个 buffer
头部、翻锁表的一个分区、读 ProcArray。共享/排他两种模式,睡眠
等待(`src/backend/storage/lmgr/lwlock.c:1180` 的
`LWLockAcquire`),释放方只唤醒不传锁。

它能看到吗?能,但要运气。每个 LWLock 等待都在
`pg_stat_activity` 里登记(`wait_event_type='LWLock'`),
`wait_event` 列给出锁名,取值表在
`src/backend/utils/activity/wait_event_names.txt:311` 起的
`WaitEventLWLock` 段。问题是 LWLock 等待通常只有微秒——快照
大概率错过。本合集[共享内存篇第三幕](../../L03-storage/postgresql-shmem-scenes/index.html)
的并行查询实验里拍到了四名 worker 同时等在 LWLock 上的现场;
本文重跑同一实验,工人这次等在的是:

```text
  pid   |  backend_type   | wait_event_type |    wait_event
--------+-----------------+-----------------+------------------
 105882 | parallel worker | IPC             | MessageQueueSend
 105883 | parallel worker | IPC             | MessageQueueSend
 105884 | parallel worker | IPC             | MessageQueueSend
```

这也顺带说明一件常被误解的事:`wait_event_type` 不是只有
`LWLock` 才算「锁相关」——`IPC/MessageQueueSend` 底层同样是
LWLock 在护队列,**等待事件是现象,锁是机制**,读
`pg_stat_activity` 要往 Mechanism 那一层再想一步。

二级里最常被点名的一把是 **BufferContent**:改元组前必须以排他
模式持有目标 buffer 的内容锁,接口是
`src/backend/storage/buffer/bufmgr.c:5623` 的 `LockBuffer`——
第一级与第二级的分工在这里看得最清楚:内容锁(LWLock)护住「改
页内字节」的几十条指令,页头标志位则由更底层的原子变量兜着。

## 3. 三级之第三级:重量级锁,pg_locks 的世界

从这级开始,锁有了「对象、模式、队列、生死、可见性」五件套:
保护的是可能跨语句跨事务的对象占有,所以必须排队(同一冲突组
先到先得)、必须死锁检测、必须对用户可见。§0 解剖的那四行、
以及后文八级实验里每一行 `granted = f`,全是它的条目。

两个少有人注意的细节。其一,**不是所有重量级锁都走主哈希表**:
SELECT 拿的 ACCESS SHARE 这类「极少冲突」的锁走 fastpath,
直接记在进程自己的数组里,只有冲突逼近时才下沉进共享哈希表;
自相冲突的 SHARE UPDATE EXCLUSIVE 无此待遇,源码注释把原因
写明了(`src/backend/storage/lmgr/lock.c:263-264`):

```c
// src/backend/storage/lmgr/lock.c:263-264
 * that rarely conflict.  Because ShareUpdateExclusiveLock is
 * self-conflicting, it can't use the fast-path mechanism; but it also does
```

其二,**第三级才有资格当法官**:死锁检测只在这一级存在(§6),
前两级根本没有「环」的概念——等待只有一线,转圈或睡信号量,
不存在相互等待图。

三级合起来一句话:**自旋锁赌纳秒,LWLock 赌微秒,重量级锁面对
秒——时间尺度决定一切**。下面进入八级,第三级的八个档位。

## 4. 八级逐档现场

先立规矩。八个模式定义在 `LOCKMODE` 枚举
(`src/include/storage/lock.h`),位掩码却留了 10 个槽
(`src/include/storage/lock.h:82-83`):

```c
// src/include/storage/lock.h:82-83
/* MAX_LOCKMODES cannot be larger than the # of bits in LOCKMASK */
#define MAX_LOCKMODES		10
```

八级之外还剩两个空位——这个枚举历史上加过锁级别,位掩码按
长期打算开的。冲突规则编码在 `src/backend/storage/lmgr/lock.c:65`
的 `LockConflicts` 数组,翻译成表就是(✕ = 冲突):

| 请求 \ 已持有 | AS | RS | RX | SUE | S | SRE | EX | AE |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| ACCESS SHARE | · | · | · | · | · | · | · | ✕ |
| ROW SHARE | · | · | · | · | · | · | ✕ | ✕ |
| ROW EXCLUSIVE | · | · | · | · | ✕ | ✕ | ✕ | ✕ |
| SHARE UPDATE EXCLUSIVE | · | · | · | ✕ | ✕ | ✕ | ✕ | ✕ |
| SHARE | · | · | ✕ | ✕ | ✕ | ✕ | ✕ | ✕ |
| SHARE ROW EXCLUSIVE | · | · | ✕ | ✕ | ✕ | ✕ | ✕ | ✕ |
| EXCLUSIVE | · | ✕ | ✕ | ✕ | ✕ | ✕ | ✕ | ✕ |
| ACCESS EXCLUSIVE | ✕ | ✕ | ✕ | ✕ | ✕ | ✕ | ✕ | ✕ |

背这张表不如记三个台阶:**读写分离(AS/RS 免疫彼此)、写写互斥
(RX 家族)、DDL 独占(AE 挡一切)**。以下八档,每档一个真机会话
实验。实验集群里 `t` 是一张两行小表,会话 A 持锁、B 撞上、
观察第三个会话快照。

### 4.1 ACCESS SHARE:最弱的一档,也能挡住 DDL

**谁拿**:一切对表的读取。`SELECT` 打开表就顺手续一把,入口统一
在开表(`src/backend/access/common/relation.c:47`):

```c
// src/backend/access/common/relation.c:40-48
 *		An error is raised if the relation does not exist.
 *
 *		NB: a "relation" is anything with a pg_class entry.  The caller is
 *		expected to check whether the relkind is something it can handle.
 * ----------------
 */
Relation
relation_open(Oid relationId, LOCKMODE lockmode)
{
```

**实验**:A 挂着一条只读事务,B 做 DDL:

```sql
-- A
BEGIN; SELECT 1 FROM t WHERE id = 1;  -- 持 AS,不提交
-- B
ALTER TABLE t ADD COLUMN c2 int;      -- 需要 AE
```

B 卡住,快照:

```text
 wait_event_type | wait_event |         query
-----------------+------------+----------------------------------
 Lock            | relation   | ALTER TABLE t ADD COLUMN c2 int;

   locktype    |        mode         | granted
---------------+---------------------+---------
 relation      | AccessExclusiveLock | f
```

等 A 提交,B 等了 **5.01 秒**。有一处容易看漏:AE 在 `pg_locks`
里已经登记为 `granted = f`——这个请求此刻在等待队列里,还没
真正握在 B 手上。任何查询打开表都要 AS,而 AS 只怕 AE——
「一条没提交的 SELECT 拖住一次 ALTER」,依据就这么两条。

### 4.2 ROW SHARE:读加锁,全矩阵最被宽容的模式

**谁拿**:`SELECT ... FOR UPDATE/FOR SHARE` 这类「读时锁行」,
表上拿 RS,行上另走 xmax(§5)。开表参数
`relation_open(..., RowShareLock)` 由执行器的 LockRows 节点带下。

**实验**与一个纠错现场。我先入为主地以为 SRE 挡 `FOR UPDATE`,
跑了:表被 SRE 持有时,`SELECT id FROM t WHERE id=2 FOR UPDATE`
**8 毫秒返回,畅通**。查矩阵才对:`RS` 行只有两个 ✕(EX、AE)
——**RS 是八级里最被宽容的模式,只怕 EXCLUSIVE 和 AE**。换成
EX 持表再跑:

```text
   locktype    |     mode      | granted
---------------+---------------+---------
 relation      | RowShareLock  | f
 virtualxid    | ExclusiveLock | t
```

`FOR UPDATE` 的表锁 `granted = f`,等了 **6.01 秒**。两条实验
放一起,RS 的生存空间一目了然:普通强锁不找读麻烦,只有
EXCLUSIVE/AE 连读加锁都拒。

### 4.3 ROW EXCLUSIVE:所有写数据语句的家

**谁拿**:INSERT/UPDATE/DELETE/MERGE。§0 解剖里那两行
RowExclusive 就是它(堆 + 索引各一把)。**RX 之间互不冲突**——
这张表可以被任意多个事务并发写,行与行的纠纷交给 xmax,这正是
PG 高并发的底盘。

**实验**:A 挂一个未提交写,B 建普通索引(需要 Share):

```text
   mode    | granted
-----------+---------
 ShareLock | f
```

B 等了 **4.01 秒**,A 提交才建起来。这就是「写挡建索引」的法律
依据——顺带看清一个不对称:普通 CREATE INDEX 挡写,而它自己的
表锁(Share)也怕写。

### 4.4 SHARE UPDATE EXCLUSIVE:软 DDL 的精妙档位

**谁拿**:VACUUM(非 FULL)、ANALYZE、`CREATE INDEX CONCURRENTLY`、
`VALIDATE CONSTRAINT`。它挡别的维护、挡 DDL,却**不挡业务写**。
一行源码把两种索引的分流写死了
（`src/backend/commands/indexcmds.c:684`):

```c
// src/backend/commands/indexcmds.c:680-684
	 * NB: If the lock strength here ever changes, code that is run by
	 * parallel workers under the control of certain particular ambuild
	 * functions will need to be updated, too.
	 */
	lockmode = concurrent ? ShareUpdateExclusiveLock : ShareLock;
```

VACUUM FULL 是否升级为 AE,同款分流在
`src/backend/commands/vacuum.c:2087-2093`。

**实验一(真实命令)**:对 220 MB 的表跑 `CREATE INDEX CONCURRENTLY`,
快照拍到它拿着两把锁干活:

```text
           mode           | granted
--------------------------+---------
 RowExclusiveLock         | t
 ShareUpdateExclusiveLock | t
```

**实验二(共存合影)**:SUE 持有期间,另一个事务的 INSERT 照样
`granted = t`:

```text
  pid   |           mode           | granted
--------+--------------------------+---------
 104999 | ShareUpdateExclusiveLock | t
 105000 | RowExclusiveLock         | t
```

两行同时 `granted = t`——**CIC 不挡写入,不是营销话术,是矩阵里
SUE 行没有 RX 的 ✕**。反面:同一实验里 ALTER 拿 AE,
`granted = f`,等了 **5.00 秒**。同一档锁,对写入宽、对维护和
DDL 狠(自相冲突,两个 CIC 也得串行),SUE 的设计意图在两组
输出里各自现形。

### 4.5 SHARE:普通 CREATE INDEX 的家

**谁拿**:不带 CONCURRENTLY 的 CREATE INDEX(4.3 的锚点行),
以及手工 `LOCK TABLE t IN SHARE MODE`。挡一切写,放一切读。

**实验**:A 持 SHARE;B 的 UPDATE 被挡
(`RowExclusiveLock granted = f`);C 的 SELECT 畅通。三件事
同帧验证,一张快照全齐——矩阵 Share 行的那串 ✕ 全是写家族。

### 4.6 SHARE ROW EXCLUSIVE:手工掌管的中间档

**谁拿**:内置命令几乎不用它(4.4 已见 REFRESH 的选择),它主要
活在手工场景:`LOCK TABLE t IN SHARE ROW EXCLUSIVE MODE`。
语义 = SHARE 加上自相冲突——批量改数前先筑墙,连另一个想筑墙的
也挡住。

**实验**:同 4.5 的三连(挡 UPDATE、放 SELECT)全部复现,外加
4.2 那个「FOR UPDATE 畅通」的对照——SRE 不挡 RS,只挡写和同行。

### 4.7 EXCLUSIVE:挡一切,只放纯读

**谁拿**:内置用户是 `REFRESH MATERIALIZED VIEW CONCURRENTLY`
(`src/backend/commands/matview.c:128`):

```c
// src/backend/commands/matview.c:127-128
	/* Determine strength of lock needed. */
	lockmode = stmt->concurrent ? ExclusiveLock : AccessExclusiveLock;
```

注意这行的分流:普通 REFRESH 直接 AE,CONCURRENTLY 降到
EX——**降的正是 AE 里「挡读」的那一档**。

**实验**:A 持 EX;SELECT 畅通;UPDATE 挡
(`RowExclusiveLock granted = f`);SELECT FOR UPDATE 也挡:

```text
   locktype    |     mode      | granted
---------------+---------------+---------
 relation      | RowShareLock  | f
```

等了 **6.01 秒**。EX 与 SRE 的分界线就在这一格:挡不挡
「读加锁」。批量导入想放任报表但拒绝任何人锁行,用 EX。

### 4.8 ACCESS EXCLUSIVE:DDL 大锁与排队插队

**谁拿**:ALTER/DROP/TRUNCATE/VACUUM FULL/普通 REFRESH。ALTER
的开表参数写得很直
（`src/backend/commands/tablecmds.c:1110-1112`):

```c
// src/backend/commands/tablecmds.c:1110-1112
	 * complaining about deadlock risks.
	 */
	rel = relation_open(relationId, AccessExclusiveLock);
```

PG **没有锁升级**:从第一条语句就按 AE 申请,不存在弱锁换强锁
的升级窗口。代价是 DDL 必须短——大表加列走 `NOT VALID` +
`VALIDATE` 两段、加索引用 CIC,工程手法都在缩 AE 期。

**实验(本篇最危险的一幕)**:A 挂只读事务;B 的 ALTER 在队列;
C **新开**一条普通 SELECT:

```text
  pid   |        mode         | granted
--------+---------------------+---------
 105352 | AccessShareLock     | t
 105353 | AccessExclusiveLock | f
 105362 | AccessShareLock     | f
```

三行同帧:A 的 AS 在锁上;B 的 AE 在队列;**C——一条什么都没
得罪的 SELECT——也在队列里**,`granted = f`,最终等了
**8.00 秒**才读到数。这就是 AE 的排队插队效应:一条排队的 DDL
能把新读者全堵在门外,生产事故里「DDL 挂了,整库跟着挂」的机理
就在这帧快照里。对策都在缩 AE 期,`lock_timeout` 是最后保险。

## 5. 行锁:四种模式,拿外键对比着看

表锁八级之下,行上另有四个模式,定义与 SQL 的对应关系源码注释
写得明明白白(`src/include/nodes/lockoptions.h:49-59`):

```c
// src/include/nodes/lockoptions.h:49-59
typedef enum LockTupleMode
{
	/* SELECT FOR KEY SHARE */
	LockTupleKeyShare,
	/* SELECT FOR SHARE */
	LockTupleShare,
	/* SELECT FOR NO KEY UPDATE, and UPDATEs that don't modify key columns */
	LockTupleNoKeyExclusive,
	/* SELECT FOR UPDATE, UPDATEs that modify key columns, and DELETE */
	LockTupleExclusive,
} LockTupleMode;
```

行锁与表锁最大的不同:**它平时住在元组头的 xmax 与提示位里,
不进 pg_locks**——重量级 tuple 锁条目只在真有争议时才现形。
拿外键拍正反两面。建 `parent(id PK, val)` 与
`child(pid REFERENCES parent)`:

**案例一:改非键列 vs 外键插入——共存,且零条目。**

```sql
-- A: UPDATE parent SET val = val + 1 WHERE id = 1;   (不提交)
-- B: INSERT INTO child VALUES (2, 1);               (不提交)
```

两句话各自成功;此刻 `pg_locks` 里 `locktype='tuple'` 的行数是
**0**。A 的更新按第三行注释拿的是 `NoKeyUpdate`(改的是 val,
没碰键),与外键检查要的 KeyShare 不冲突——但连一个锁条目都没
登记:整个检查靠元组头的 xmax 提示位完成,**重量级机器根本没
开机**。

**案例二:改键列 vs 外键插入——重量级锁现形。**

```sql
-- A: UPDATE parent SET id = 2 WHERE id = 1;   (不提交,改键!)
-- B: INSERT INTO child VALUES (3, 1);
```

B 卡住,快照:

```text
  pid   |   locktype    |     mode      | granted
--------+---------------+---------------+---------
 105684 | transactionid | ShareLock     | f
 105681 | transactionid | ExclusiveLock | t
 105684 | tuple         | AccessShareLock | t
```

B 在等 **A 的事务**(`wait_event_type = Lock, wait_event =
transactionid`),而不是在等「那一行」——改键更新让外键检查与
它构成真冲突,B 的等待以事务号为锚。外键检查的 SQL 长什么样,
源码注释自己写了(`src/backend/utils/adt/ri_triggers.c:396-414`),
拼串落点在 `src/backend/utils/adt/ri_triggers.c:450`:

```c
// src/backend/utils/adt/ri_triggers.c:450
			appendStringInfoString(&querybuf, " FOR KEY SHARE OF x");
```

行锁的申请入口统一在
`src/backend/access/heap/heapam.c:4794` 的 `heap_lock_tuple`。
生产启示就一句话:**更新父表非键列,业务无感;更新父表键列,
全库引用它的插入都要排队**——MySQL 系工程师迁过来时最容易被
这组行为惊讶。

## 6. 死锁:只有第三级能查出来

前两级等的是「一线」:自旋锁就一个持有人,LWLock 队列也没有
环的概念——它们都不会死锁。重量级锁面对的是多对象占有,环
可能出现,所以只有它配了检测器(`src/backend/storage/lmgr/deadlock.c:220`
的 `DeadLockCheck`)。策略是「先便宜后昂贵」:入队后睡满
`deadlock_timeout`(默认 1 秒)才做一次全图搜环
（`src/backend/storage/lmgr/proc.c:1371-1382` 的注释原文
「By delaying the check until we've waited for a bit」)。

经典 AB-BA 现场重演,A 拿行 1 想要行 2,B 拿行 2 想要行 1:

```text
ERROR:  deadlock detected
DETAIL:  Process 106152 waits for ShareLock on transaction 18835;
         blocked by process 106150.
Process 106150 waits for ShareLock on transaction 18836;
         blocked by process 106152.
HINT:  See server log for query details.
CONTEXT:  while updating tuple (0,14) in relation "t"
```

从 B 的第二次 UPDATE 到报错,约一秒——正是 `deadlock_timeout`
的值(SHOW 实拍为 `1s`)。读这份报错的姿势:DETAIL 里两行就是
**环本身**,双方 pid、被等的 transactionid、互相挡谁,一应俱全;
CONTEXT 给出案发现场的元组物理位置。被挑中的牺牲者回滚,赢家
若无其事继续——这就是前两级「死不了也查不了」与第三级「会死锁
但会破案」的最终分工。

## 7. 速查表

| 场景/档位 | 谁拿 | 本文实验锚点 |
| --- | --- | --- |
| 第一级 自旋锁 | 共享内存计数、标志位 | 只在 `stuck spinlock` PANIC 露脸(`s_lock.c:89`) |
| 第二级 LWLock | buffer 内容、锁表分区、ProcArray | 等待微秒级,快照难求;`LockBuffer`(`bufmgr.c:5623`) |
| 第三级 重量级 | 对象占有,事务寿命 | `pg_locks` 全部条目;死锁检测独占 |
| AS | 一切读 | 挡 ALTER 5.01s(§4.1) |
| RS | FOR UPDATE/FOR SHARE | 只怕 EX/AE;SRE 下 8ms 畅通(§4.2) |
| RX | INSERT/UPDATE/DELETE | 挡普通建索引 4.01s(§4.3) |
| SUE | VACUUM、CIC | 与 INSERT 共存、挡 ALTER 5.00s(§4.4) |
| SHARE | 普通 CREATE INDEX | 挡写放读(§4.5) |
| SRE | 手工批量临界区 | SHARE + 自相冲突(§4.6) |
| EXCLUSIVE | REFRESH MV CONCURRENTLY | 挡写挡行锁读,放纯读(§4.7) |
| AE | ALTER/DROP/TRUNCATE | 排队插队拖新读者 8.00s(§4.8) |
| 行锁 4 模式 | KEY SHARE/SHARE/NO KEY UPDATE/UPDATE | 外键两案例:非键共存零条目,改键排队(§5) |

如果只保留一个判断方法,我会选时间尺度:三级锁的一切差别——
忙等还是睡眠、要不要队列、能不能死锁检测——都是从「这次占有
预计持续多久」推出来的。八级只是第三级对表对象细分的刻度,行锁
则大部分时间根本不进 `pg_locks`。下次排查并发问题时,先分清
手里的事是哪级哪档,再决定是看 `pg_stat_activity` 还是
`pg_locks`,基本就不会迷路。

## 8. 相关阅读

- [锁层级：三级锁与八级锁全景](./postgresql-lock-levels/index.html)——机制正本:锁栈实现、冲突矩阵编码、fastpath 与排队规则
- [行锁：4 种锁模式与 MultiXact](./postgresql-row-lock-deep-dive/index.html)——xmax 与 MultiXact 的完整机制,本文 §5 的深挖版
- [共享内存：六个现场与源码对照](../../L03-storage/postgresql-shmem-scenes/index.html)——锁表与 LWLock 的家,那篇拍了它们的出生与户口
- [内存分配：六个现场与源码对照](../../L03-storage/postgresql-palloc-scenes/index.html)——私有内存的账本;长事务锁等待时,谁在吃内存
