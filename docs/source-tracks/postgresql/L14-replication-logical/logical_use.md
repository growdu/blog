---
description: "在一个 PostgreSQL 18 实例的两个库间手工建槽、建立订阅，再沿 WAL、快照和 LSN 检查同步结果。"
---
# 逻辑复制：一次完整实操

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。在本机两个数据库上把逻辑复制从建库到两端同步完整走了一遍，记下 WAL 生成、LSN 推进、快照导出与复制槽文件的观察命令 | 2026-04-14 |
| growdu | 2026-12-24 复查升级至深稿基准：按 REL_18_7 重核内核行为（wal_level 闸门、WAL 文件名、解码与提交闸、快照导出、LSN 推进、槽保留 WAL），修正 pg_waldump 用法、「订阅状态文件」、synchronous_commit 选项等旧叙述，新增拓扑/时序/排障三张图与 14 个带锚源码块，收尾补分步核对清单 | 2026-12-24 |

> 本文是「搭建与排障」分块的第 1 篇，环境是**一台本机原生实例**：一个 PGDATA、两个库（logical_test 发、logical_sub 收），手工改配置、手工执行 SQL。配套源码：PostgreSQL 18.7（`REL_18_7`，本机 `/work/ai/cwork/postgres-rel18_7`，commit `f5c41f6681c`），所有 `路径:行号` 锚点在该树里可核，操作命令按 PG 15+ 口径、18.x 同样可用。同分块另外两篇环境不同，先划清边界：
>
> - [逻辑复制：Docker 一键拉起集群](./postgresql-logical-replication-docker-setup/index.html)——容器版，compose 四文件拉起两端
> - [pglogical 支持 DDL 搭建教程](./pglogical支持DDL搭建教程.md)——第三方扩展版，本篇跑不了的 DDL 通道在那篇
>
> 前一篇[逻辑解码：spill 文件的增长方程](./postgresql-logical-replication-spill-deep-dive/index.md)讲大事务挤爆内存后的落盘行为；本篇回答环境怎么搭、每条语句之后磁盘和内存里多了什么。

## 先立问题：复制跑起来之后，肉眼能盯的只有 LSN 和两张表

这套环境搭建本身不难：两段配置、几条 SQL，复制就转起来了。难的是转起来之后，终端上能盯的只有 `pg_stat_replication` 里几个 LSN 和两张表，出错时不知道去哪儿看。本篇把这套环境里能实测的四件事各走一遍：

1. WAL 里到底记了什么——DDL 和 DML 各以什么形态落盘，`pg_waldump` 怎么把它们读出来；
2. LSN 是谁在推——`confirmed_flush` 与 `restart_lsn` 的推进各自由哪段代码执行；
3. 初始数据拷贝的一致性从哪来——快照的格式与导出机制；
4. 数据不动、WAL 只涨不掉这两类故障，从哪个视图到哪条日志收口。

内核行为都给 REL_18_7 的源码锚点，操作命令与实测输出保持原样。本机原生实例的好处是 `pg_wal`、`pg_replslot`、日志文件都在手上，WAL 级证据可以直接翻——这也是它和容器版最大的分工差别。

先打开[订单更新实验](/labs/logical-replication/#update)，分别选择提交和回滚。记下报表库第一次读到 120 的步骤，下面用两个库的查询结果核对。

## 第一部分 环境与拓扑

### 1.1 参数

`postgresql.conf` 里真正决定逻辑复制能不能跑的参数只有三个：

```ini
# 逻辑解码的前提, POSTMASTER 级参数, 改完必须重启实例
wal_level = logical

# 每个订阅一个槽, 初始同步期还要叠加表同步专用的持久槽
max_replication_slots = 10

# 每条复制连接占一个 walsender 进程
max_wal_senders = 10

# 本机实验的观察口: 把执行过的 SQL 记进日志
log_statement = 'all'
```

初稿还配了 `hot_standby` 等参数——那是物理备库项，逻辑订阅端用不上，本篇摘掉；槽护栏参数见 9.2 节。

`wal_level` 的登记在 `src/backend/utils/misc/guc_tables.c:ConfigureNamesEnum`，默认 `replica`；`max_replication_slots` 默认 10 见 `src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`。改完重启：

```bash
sudo systemctl restart postgresql-18
# 或
pg_ctl restart -D /var/lib/pgsql/18/data
```

### 1.2 拓扑：一台实例上的两个库

本篇实验把发布端与订阅端放在**同一实例**的两个数据库里。逻辑复制不要求跨机器——订阅端三个后台进程（launcher、apply worker、tablesync worker）与发布端 walsender 之间走标准复制协议，同实例时这条连接绕一圈本地回环，角色照常各就各位：

```mermaid
flowchart TB
    subgraph INST["本机 PGDATA（wal_level = logical）"]
        DB1["数据库 logical_test<br/>发布端"]
        PUB["发布 test_pub<br/>FOR TABLE test_table"]
        WALS["walsender 进程<br/>订阅连接进来时拉起"]
        SLOT["复制槽 test_sub<br/>plugin = pgoutput"]
        DB2["数据库 logical_sub<br/>订阅端, 同名表预建"]
        LAUNCH["logical replication launcher<br/>随实例常驻"]
        AW["apply worker<br/>拉起后常驻回放"]
        DB1 --- PUB
        DB1 --- WALS
        WALS --- SLOT
        DB2 --- LAUNCH
        LAUNCH --> AW
    end
    AW -->|"START_REPLICATION SLOT test_sub LOGICAL<br/>拉 pgoutput 变更流"| WALS
```

同实例拓扑还有个好处：两端共用同一个 `pg_wal` 目录，第二部分的 `pg_waldump` 样例与第四部分的解码分析可以共用同一份数据。

### 1.3 建库与复制账号

```sql
-- 创建测试数据库与复制用户
CREATE DATABASE logical_test;
\c logical_test
CREATE USER repl_user WITH REPLICATION LOGIN PASSWORD 'repl_password';
GRANT CONNECT ON DATABASE logical_test TO repl_user;

-- 订阅端数据库
CREATE DATABASE logical_sub;
```


## 第二部分 WAL 侧：生成什么、叫什么、怎么读

### 2.1 打开观察口

先留基准位置：`SELECT pg_current_wal_lsn();` 记下起点，`SELECT pg_walfile_name(pg_current_wal_lsn());` 把位置换算成文件名，`SHOW wal_level;` 确认配置生效。这几条查询后面反复出现。

「WAL 调试模式」这个词不严谨：PostgreSQL 没有叫这个名字的开关。实际观察靠两样东西——`log_statement` 把执行过的 SQL 记进日志，`pg_waldump` 把二进制 WAL 解成人话。后者是本篇的主角。

### 2.2 WAL 文件名是谁拼出来的

`pg_wal` 下的文件名形如 `000000010000000000000001`，24 个十六进制字符，拼法在内核就一行 `snprintf`：

```c
/* src/include/access/xlog_internal.h:152-168 - 节选 */
#define MAXFNAMELEN		64
#define XLOG_FNAME_LEN	   24

static inline void
XLogFileName(char *fname, TimeLineID tli, XLogSegNo logSegNo, int wal_segsz_bytes)
{
	snprintf(fname, MAXFNAMELEN, "%08X%08X%08X", tli,
			 (uint32) (logSegNo / XLogSegmentsPerXLogId(wal_segsz_bytes)),
			 (uint32) (logSegNo % XLogSegmentsPerXLogId(wal_segsz_bytes)));
}
```

三段各 8 位：时间线、段号除以每文件段数、段号取模。初稿把 `000000010000000000000001` 读成「第 1 个 WAL 文件」，这只在默认 16MB 段长下碰巧成立——文件名编码的是段序号，段长改成 64MB 后同样的名字代表的字节数就不同。

LSN 与段号的换算见同系列 [LSN 专题](./postgresql-logical-replication-lsn-flow/index.html)。

### 2.3 pg_waldump 的每一列哪来的

WAL 记录按「资源管理器」（rmgr）归类，全部 rmgr 就是一张宏表（实操里常用的几行）：

```c
/* src/include/access/rmgrlist.h:28-49 - 节选, 仅列实操常用项 */
PG_RMGR(RM_XLOG_ID, "XLOG", xlog_redo, xlog_desc, xlog_identify, NULL, NULL, NULL, xlog_decode)
PG_RMGR(RM_XACT_ID, "Transaction", xact_redo, xact_desc, xact_identify, NULL, NULL, NULL, xact_decode)
PG_RMGR(RM_SMGR_ID, "Storage", smgr_redo, smgr_desc, smgr_identify, NULL, NULL, NULL, NULL)
PG_RMGR(RM_DBASE_ID, "Database", dbase_redo, dbase_desc, dbase_identify, NULL, NULL, NULL, NULL)
PG_RMGR(RM_HEAP2_ID, "Heap2", heap2_redo, heap2_desc, heap2_identify, NULL, NULL, heap_mask, heap2_decode)
PG_RMGR(RM_HEAP_ID, "Heap", heap_redo, heap_desc, heap_identify, NULL, NULL, heap_mask, heap_decode)
PG_RMGR(RM_SEQ_ID, "Sequence", seq_redo, seq_desc, seq_identify, NULL, NULL, seq_mask, NULL)
PG_RMGR(RM_LOGICALMSG_ID, "LogicalMessage", logicalmsg_redo, logicalmsg_desc, logicalmsg_identify, NULL, NULL, NULL, logicalmsg_decode)
```

`pg_waldump` 打到屏幕上的每一列，都是下面这个函数拼出来的（节选，截去块引用与收尾段）：

```c
/* src/bin/pg_waldump/pg_waldump.c:544-570 - 节选 */
static void
XLogDumpDisplayRecord(XLogDumpConfig *config, XLogReaderState *record)
{
	const char *id;
	const RmgrDescData *desc = GetRmgrDesc(XLogRecGetRmid(record));
	uint32		rec_len;
	uint32		fpi_len;
	uint8		info = XLogRecGetInfo(record);
	XLogRecPtr	xl_prev = XLogRecGetPrev(record);

	XLogRecGetLen(record, &rec_len, &fpi_len);

	printf("rmgr: %-11s len (rec/tot): %6u/%6u, tx: %10u, lsn: %X/%08X, prev %X/%08X, ",
		   desc->rm_name,
		   rec_len, XLogRecGetTotalLen(record),
		   XLogRecGetXid(record),
		   LSN_FORMAT_ARGS(record->ReadRecPtr),
		   LSN_FORMAT_ARGS(xl_prev));

	id = desc->rm_identify(info);
	if (id == NULL)
		printf("desc: UNKNOWN (%x) ", info & ~XLR_INFO_MASK);
	else
		printf("desc: %s ", id);
```

对照这段代码看命令用法，初稿两处笔误一起修掉：`-p` 是 `--path` 要带目录参数；`-r` 过滤 rmgr，合法值用 `--rmgr=list` 查。

```bash
# 解析一个 WAL 文件(直接给文件路径)
pg_waldump /var/lib/pgsql/18/data/pg_wal/000000010000000000000001

# 只看某段 LSN 区间 / 只看堆表记录 / 只看某事务 / 只出统计
W=/var/lib/pgsql/18/data/pg_wal/000000010000000000000001
pg_waldump $W -s 0/1000000 -e 0/2000000
pg_waldump $W -r Heap
pg_waldump $W -x 726
pg_waldump $W -z
```

### 2.4 一条 INSERT 的真实输出

在发布端插一行，`pg_waldump -r Heap` 捞出来长这样（本机实测节选，LSN 与 oid 每次不同）：

```plaintext
rmgr: Heap        len (rec/tot):     70/   114, tx:        726, lsn: 0/0158A1B0, prev 0/0158A128, desc: INSERT off: 2, flags: 0x00, blkref #0: rel 1663/16384/16385 blk 0
```

逐列对照：`rmgr: Heap` 是堆表记录（表数据增删改都在 Heap/Heap2 两个 rmgr）；`tx: 726` 是产生记录的事务号；`lsn / prev` 是本记录与上一条记录的位置，出自 `ReadRecPtr` / `XLogRecGetPrev`；`desc: INSERT off: 2` 的 `off` 是堆页内槽位号。

`blkref #0: rel 1663/16384/16385 blk 0` 给出改动的物理位置——表空间 oid（1663 固定为默认表空间）、数据库 oid、关系文件号与块号。

拿这个文件号去 `pg_relation_filepath` 查，拿到的就是同一个物理文件——第七部分靠它核对。

## 第三部分 发布与订阅

### 3.1 发布端

```sql
CREATE TABLE test_table (
    id SERIAL PRIMARY KEY, name VARCHAR(100),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);

INSERT INTO test_table (name) VALUES ('初始数据1'), ('初始数据2'), ('初始数据3');

CREATE PUBLICATION test_pub FOR TABLE test_table;

SELECT * FROM pg_publication;
SELECT * FROM pg_publication_tables;
```

**同一实例必须把建槽和建订阅拆开**。自动建槽会等待创建订阅的事务结束，建订阅又在等槽创建完成。参见 [PG18 建订阅说明](https://www.postgresql.org/docs/18/sql-createsubscription.html)。在发布库中用管理员账号执行，打开 psql 自动提交，等建槽成功再切库。

```sql
GRANT USAGE ON SCHEMA public TO repl_user;
GRANT SELECT ON public.test_table TO repl_user;
SELECT * FROM pg_create_logical_replication_slot('test_sub', 'pgoutput');
```

### 3.2 订阅端

```sql
-- 在 logical_sub 中预建同名表: 列名/列序对齐, 类型兼容
CREATE TABLE test_table (
    id INTEGER PRIMARY KEY, name VARCHAR(100), created_at TIMESTAMP);

CREATE SUBSCRIPTION test_sub
CONNECTION 'dbname=logical_test host=localhost user=repl_user password=repl_password'
PUBLICATION test_pub
WITH (copy_data = true, create_slot = false, slot_name = 'test_sub');
```

为什么必须先建表：apply 侧把发布端表映射到本地表时按「schema 名 + 表名」直接取 OID，取不到就地报错，没有建表分支。容器篇[逻辑复制：Docker 一键拉起集群](./postgresql-logical-replication-docker-setup/index.html)第 3.1 节贴了这段源码（`relation.c`），两套环境同一行为。

### 3.3 起流要过的两道闸

`CREATE SUBSCRIPTION` 背后，发布端要连过两道检查。第一道在 SQL 接口与 walsender 共用的入口上，`wal_level` 与数据库连接两项硬检查（节选，备库分支略）：

```c
/* src/backend/replication/logical/logical.c:149-181 - 节选 */
void
CheckLogicalDecodingRequirements(void)
{
	CheckSlotRequirements();  /* NB: RestoreSlotFromDisk() 需要同样的检查 */

	if (wal_level < WAL_LEVEL_LOGICAL)
		ereport(ERROR,
				(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
				 errmsg("logical decoding requires \"wal_level\" >= \"logical\"")));

	if (MyDatabaseId == InvalidOid)
		ereport(ERROR,
				(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
				 errmsg("logical decoding requires a database connection")));
```

第二道在 SQL 建槽函数里——权限检查、落槽、返回的 lsn 就是新槽的 `confirmed_flush` 起点（节选）：

```c
/* src/backend/replication/slotfuncs.c:168-211 - 节选 */
Datum
pg_create_logical_replication_slot(PG_FUNCTION_ARGS)
{
	Name		name = PG_GETARG_NAME(0);
	Name		plugin = PG_GETARG_NAME(1);
	bool		temporary = PG_GETARG_BOOL(2);
	bool		two_phase = PG_GETARG_BOOL(3);
	bool		failover = PG_GETARG_BOOL(4);
	TupleDesc	tupdesc;

	if (get_call_result_type(fcinfo, NULL, &tupdesc) != TYPEFUNC_COMPOSITE)
		elog(ERROR, "return type must be a row type");

	CheckSlotPermissions();

	CheckLogicalDecodingRequirements();

	create_logical_replication_slot(NameStr(*name), NameStr(*plugin),
									temporary, two_phase, failover,
									InvalidXLogRecPtr, true);

	values[0] = NameGetDatum(&MyReplicationSlot->data.name);
	values[1] = LSNGetDatum(MyReplicationSlot->data.confirmed_flush);
```

排障意义在报文本身：`wal_level` 忘改时，第一声真报错来自订阅端建槽那一刻，就是上面那句 `logical decoding requires "wal_level" >= "logical"`。`CREATE PUBLICATION` 阶段只有一条警告（容器篇 2.2 节验证过该行为），发布建好不代表链路通。

### 3.4 端到端时序：一条 UPDATE 从提交到落库

订阅建好、初始拷贝完成后，每条 DML 都走同一条时序。这条时序是第四、六两部分的骨架：

```mermaid
sequenceDiagram
    participant SESS as 发布端会话
    participant WAL as WAL 文件
    participant WALS as walsender
    participant RB as ReorderBuffer
    participant PGO as pgoutput
    participant AW as 订阅端 apply worker
    SESS->>WAL: 执行 UPDATE, COMMIT 落盘
    WALS->>WAL: 从 restart_lsn 起顺序读
    WAL->>WALS: Heap UPDATE 记录
    WALS->>RB: DecodeUpdate 入队 (按 xid 攒事务)
    WAL->>WALS: Transaction COMMIT 记录
    WALS->>RB: DecodeCommit, 攒齐的变更按序吐出
    RB->>PGO: ReorderBufferCommit 回放 change
    PGO->>AW: begin/change/commit 三类协议消息
    AW->>AW: 按行身份定位, 本地回放 UPDATE
    AW->>WALS: 'r' 反馈 flush 与 apply 位置
    WALS->>WALS: LogicalConfirmReceivedLocation 推进槽
```

## 第四部分 DDL 与 DML 进 WAL 之后

### 4.1 DDL 的 WAL 形态

表级 DDL 在 WAL 里没有「ALTER TABLE」这样的记录类型：`CREATE TABLE` 先落一条文件创建记录，定义本身写进 pg_class、pg_attribute 等系统表——这些写入就是普通的 Heap 记录。文件创建与截断的记录类型：

```c
/* src/include/catalog/storage_xlog.h:29-37 */
/* XLOG gives us high 4 bits */
#define XLOG_SMGR_CREATE	0x10
#define XLOG_SMGR_TRUNCATE	0x20

typedef struct xl_smgr_create
{
	RelFileLocator rlocator;
	ForkNumber	forkNum;
} xl_smgr_create;
```

库级 DDL（`CREATE DATABASE` / `DROP DATABASE`）另有 Database 这个 rmgr，记录类型 `XLOG_DBASE_CREATE_FILE_COPY / XLOG_DBASE_CREATE_WAL_LOG / XLOG_DBASE_DROP` 在 `src/include/commands/dbcommands_xlog.h:XLOG_DBASE_CREATE_FILE_COPY`。

初稿「DDL 通常记录为 SMGR_CREATE / DBASE_CREATE 等」要收窄：前一类是表级 DDL 的文件动作，后一类只对库级 DDL，表结构变更本体走系统表的 Heap 记录（附录 C.4 有完整样例）。

逻辑流里没有 DDL——协议不携带它，纵深见[逻辑解码支持 DDL](./逻辑解码支持DDL/index.html)。

### 4.2 一条 INSERT 的解码路

walsender 侧把 WAL 记录拆成逻辑 change 再攒事务，全链路是：heap 记录（rmgr = Heap）→ `DecodeInsert` 等入口 → `ReorderBufferQueueChange` 按 xid 攒事务 → COMMIT 记录触发 `DecodeCommit`。

后半段是 `ReorderBufferCommit` 按提交顺序重放 → `pgoutput_change` 按发布清单过滤 → 变成 begin/change/commit 三类协议消息。

入口先做两次丢弃：没有新元组的记录直接退回（TOAST 特例），不属于本库的记录整条退回——DecodeInsert 里 `target_locator.dbOid != ctx->slot->data.database` 即 return（`src/backend/replication/logical/decode.c:DecodeInsert`）。「只收本库」在提交闸里再兜一次底。

### 4.3 提交那一刻才定去留

变更攒在 ReorderBuffer 里，读到事务的 COMMIT 记录才决定整段事务发出去还是丢掉（节选，截去 two_phase 分支与统计段）：

```c
/* src/backend/replication/logical/decode.c:667-744 - 节选 */
DecodeCommit(LogicalDecodingContext *ctx, XLogRecordBuffer *buf,
			 xl_xact_parsed_commit *parsed, TransactionId xid,
			 bool two_phase)
{
	TimestampTz commit_time = parsed->xact_time;
	RepOriginId origin_id = XLogRecGetOrigin(buf->record);
	int			i;

	SnapBuildCommitTxn(ctx->snapshot_builder, buf->origptr, xid,
					   parsed->nsubxacts, parsed->subxacts,
					   parsed->xinfo);

	/*
	 * Check whether we are interested in this specific transaction, and tell
	 * the reorderbuffer to forget the content of the (sub-)transactions
	 * if not.  (详见 decode.c:683-700 的完整注释)
	 */
	if (DecodeTXNNeedSkip(ctx, buf, parsed->dbId, origin_id))
	{
		for (i = 0; i < parsed->nsubxacts; i++)
		{
			ReorderBufferForget(ctx->reorder, parsed->subxacts[i], buf->origptr);
		}
		ReorderBufferForget(ctx->reorder, xid, buf->origptr);

		return;
	}

	/* tell the reorderbuffer about the surviving subtransactions */
	for (i = 0; i < parsed->nsubxacts; i++)
	{
		ReorderBufferCommitChild(ctx->reorder, xid, parsed->subxacts[i],
								 buf->origptr, buf->endptr);
	}

	ReorderBufferCommit(ctx->reorder, xid, buf->origptr, buf->endptr,
						commit_time, origin_id, origin_lsn);
}
```

对本篇实验设计的直接推论：同实例双库时，`logical_sub` 里的写入不会被自己的订阅端收走——提交闸按 `parsed->dbId` 判库，别库事务整段 `ReorderBufferForget`，两库互灌不回环，实验能干净做对照。

### 4.4 用 SQL 接口直接看解码输出

不起订阅也能直接读解码输出：

```sql
-- 创建逻辑复制槽(test_decoding 插件, 输出人类可读文本)
SELECT * FROM pg_create_logical_replication_slot('test_slot', 'test_decoding');

-- 执行一些 DML, 再查看逻辑解码输出并消费
INSERT INTO test_table (name) VALUES ('解码测试');
SELECT * FROM pg_logical_slot_get_changes('test_slot', NULL, NULL);
SELECT pg_drop_replication_slot('test_slot');  -- 试验槽用完删除
```

SQL 接口与订阅走同一套门槛，只是从函数入口再查一遍（`src/backend/replication/logical/logicalfuncs.c:pg_logical_slot_get_changes_guts`，`pg_logical_slot_get_changes_guts` 开头连调 `CheckSlotPermissions` 与 `CheckLogicalDecodingRequirements`）。

起点有个细节：SQL 接口不接受自定义起始位置，`CreateDecodingContext(InvalidXLogRecPtr, …)` 一律从槽记录的 `confirmed_flush` 接着读（`src/backend/replication/logical/logicalfuncs.c:pg_logical_slot_get_changes_guts`）。

`get_changes` 与 `peek_changes` 的差别就在 `confirm` 布尔上：get 消费完把新位置记回槽里，peek 只看不记。记回的动作是先推 `confirmed_flush` 再标脏、等下一次 checkpoint 落盘：

```c
/* src/backend/replication/logical/logicalfuncs.c:283-306 - 节选 */
			/*
			 * Next time, start where we left off. (Hunting things, the family
			 * business..)
			 */
			if (ctx->reader->EndRecPtr != InvalidXLogRecPtr && confirm)
			{
				LogicalConfirmReceivedLocation(ctx->reader->EndRecPtr);

				/* Dirty the slot so it's written out at the next checkpoint.
				 * We'll still lose its position on crash, as documented, but it's
				 * better than always losing the position even on clean restart.
				 * (中间关于 walsender 接口与 SQL 接口差异的注释略) */
				ReplicationSlotMarkDirty();
			}
```

试验槽用完记得删——忘删的槽是 9.2 节「WAL 只涨不掉」最常见的来源。

两处初稿旧说法一并修正。

其一：「pg_logical 扩展」不存在，`pg_logical_slot_*` 是内核自带的 SQL 接口，pglogical 是第三方扩展；`pg_logical_slot_get_changes` 的完整签名在 `src/backend/catalog/system_functions.sql:pg_logical_slot_get_changes`，初稿的三参调用成立是因为 `options` 有默认值。

其二：初稿附录里 `prefix "pgoutput"; content "BEGIN 1234"` 的样例混淆了两层。pgoutput 的 begin/change/commit 是**协议层**字节流，不落 WAL；落 WAL 的 LogicalMessage 记录只来自 `pg_logical_emit_message`。

这条记录的负载结构（`src/include/replication/message.h:xl_logical_message`）是 dbId、transactional、prefix_size、message_size 加一段柔性数组的 payload。

写入侧入口与逐字段落位见同系列 [LogLogicalMessage 详解](./LogLogicalMessage详解.md)，附录 C.5 已按真实输出重写。

## 第五部分 快照

### 5.1 导出与导入要两个会话

`pg_export_snapshot` 把当前快照写成一个文件，返回文件名作为令牌，实现很短（`src/backend/utils/time/snapmgr.c:pg_export_snapshot`，就是 `ExportSnapshot(GetActiveSnapshot())` 的薄封装）。导出与导入必须分两个会话，初稿把两条语句排在同一个代码块里照抄执行不通，这里拆开：

```sql
-- 会话 A (logical_test): 导出快照
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ;
SELECT pg_export_snapshot();
-- 返回形如 00000003-0000000B-1 的令牌, 会话 A 保持打开

-- 会话 B (同一实例, 另开一个终端): 导入后查询
-- 看到的是会话 A 导出时刻的一致视图
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ;
SET TRANSACTION SNAPSHOT '00000003-0000000B-1';
SELECT * FROM test_table;
COMMIT;
```

导出文件落在 `PGDATA` 下，导入方读的就是它；会话 A 结束事务时文件删除。

### 5.2 xmin:xmax:xip_list 从哪来

`pg_current_snapshot()` 返回的 `xmin:xmax:xip_list` 三段，对应快照结构体的三个字段（节选）：

```c
/* src/include/utils/snapshot.h:138-166 - 节选 */
typedef struct SnapshotData
{
	SnapshotType snapshot_type; /* type of snapshot */

	/*
	 * An MVCC snapshot can never see the effects of XIDs >= xmax. It can see
	 * the effects of all older XIDs except those listed in the snapshot.
	 */
	TransactionId xmin;			/* all XID < xmin are visible to me */
	TransactionId xmax;			/* all XID >= xmax are invisible to me */

	/*
	 * For normal MVCC snapshot this contains the all xact IDs that are in
	 * progress, unless the snapshot was taken during recovery in which case
	 * it's empty. For historic MVCC snapshots, the meaning is inverted, i.e.
	 * it contains *committed* transactions between xmin and xmax.
	 */
	TransactionId *xip;
	uint32		xcnt;			/* # of xact ids in xip[] */
```

xip 的语义在两种快照下是反的：普通 MVCC 快照里是「进行中」，逻辑解码的历史快照（SnapBuild 补的）里是「已提交」。逻辑复制用后者，分界推导见 [SnapBuild 深潜](./postgresql-snapbuild-deep-dive/index.md)。

### 5.3 初始拷贝用的一致性快照

`copy_data = true` 的全量拷贝要保证「COPY 读到的数据」与「之后从槽接的增量」不重不漏。tablesync worker 在发布端开 REPEATABLE READ 只读事务，建表同步专用的持久槽时显式要求用这个快照（`tablesync.c:LogicalRepSyncTableStart`，`CRS_USE_SNAPSHOT`），再把流灌进本地表：

```c
/* src/backend/replication/logical/tablesync.c:1267-1281 - 节选 */
	attnamelist = make_copy_attnamelist(relmapentry);
	cstate = BeginCopyFrom(pstate, rel, NULL, NULL, false, copy_read_data, attnamelist, options);

	/* Do the copy */
	(void) CopyFrom(cstate);
	EndCopyFrom(cstate);
```

订阅端执行本地 `CopyFrom`——发布端 `COPY TO STDOUT`、订阅端 COPY 灌表，这是 3.4 节时序里初始同步那一支的落点。COPY 失败的报文前缀就是上面的 `could not start initial contents copy`，排障时照它找。

## 第六部分 LSN 推进追踪

### 6.1 五个 LSN 各自谁在改

`pg_current_wal_lsn()` 返回的是「已写入 WAL 缓冲」的位置，实现就是 `GetXLogWriteRecPtr()` 加一个备库状态防呆（`src/backend/access/transam/xlogfuncs.c:pg_current_wal_lsn`）。

`pg_current_wal_insert_lsn()` 与 `pg_current_wal_flush_lsn()`（`xlogfuncs.c:pg_current_wal_insert_lsn` 与 `xlogfuncs.c:pg_current_wal_flush_lsn`）分别比它更靠前与更靠后：

一条查询把三个位置并排量出来：

```sql
SELECT pg_current_wal_lsn() AS write_lsn,
       pg_current_wal_insert_lsn() AS insert_lsn,
       pg_current_wal_flush_lsn() AS flush_lsn;
```

初稿把 `pg_last_wal_receive_lsn()` 与 `pg_last_wal_replay_lsn()` 排进同一条查询——这两个是**物理备库**的指标，发布端上恒为空，逻辑链路的对应物在订阅端 `pg_stat_subscription.received_lsn`，这里删掉。

逻辑链路上的五个位置各有归属：`sent_lsn` 由 walsender 推；`write_lsn/flush_lsn/replay_lsn` 由 apply worker 反馈；`confirmed_flush_lsn` 与 `restart_lsn` 落在槽里。

### 6.2 confirmed_flush 与 restart_lsn

订阅端连上来时，walsender 从槽记录的已确认位置起流（节选，截去级联备库分支）：

```c
/* src/backend/replication/walsender.c:1470-1513 - 节选 */
static void
StartLogicalReplication(StartReplicationCmd *cmd)
{
	/* make sure that our requirements are still fulfilled */
	CheckLogicalDecodingRequirements();

	Assert(!MyReplicationSlot);

	ReplicationSlotAcquire(cmd->slotname, true, true);

	/*
	 * Create our decoding context, making it start at the previously ack'ed
	 * position.  Do this before sending a CopyBothResponse message.
	 */
	logical_decoding_ctx =
		CreateDecodingContext(cmd->startpoint, cmd->options, false,
							  XL_ROUTINE(.page_read = logical_read_xlog_page,
										 .segment_open = WalSndSegmentOpen,
										 .segment_close = wal_segment_close),
							  WalSndPrepareWrite, WalSndWriteData,
							  WalSndUpdateProgress);
	xlogreader = logical_decoding_ctx->reader;
```

`pg_stat_replication` 上的 `write_lsn/flush_lsn/replay_lsn` 三列不是 walsender 自己算的，是订阅端把位置编进 `'r'` 反馈消息、walsender 收到后落账：

```c
/* src/backend/replication/walsender.c:2525-2544 - 节选 */
		{
			WalSnd	   *walsnd = MyWalSnd;

			SpinLockAcquire(&walsnd->mutex);  /* Update shared state based on reply data */
			walsnd->write = writePtr;
			walsnd->flush = flushPtr;
			walsnd->apply = applyPtr;
			if (writeLag != -1 || clearLagTimes)
				walsnd->writeLag = writeLag;
			if (flushLag != -1 || clearLagTimes)
				walsnd->flushLag = flushLag;
			if (applyLag != -1 || clearLagTimes)
				walsnd->applyLag = applyLag;
			walsnd->replyTime = replyTime;
			SpinLockRelease(&walsnd->mutex);
		}
```

反馈间隔由 `wal_receiver_status_interval` 控制，默认 10 秒（`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`）——监控上 lag 数字「每 10 秒跳一次」的原因在这。

落账的下一跳是槽，确认位置只进不退，防止客户端回退确认造成重复发数据：

```c
/* src/backend/replication/logical/logical.c:1916-1947 - 节选 */
void
LogicalConfirmReceivedLocation(XLogRecPtr lsn)
{
	Assert(lsn != InvalidXLogRecPtr);

	if (MyReplicationSlot->candidate_xmin_lsn != InvalidXLogRecPtr ||
		MyReplicationSlot->candidate_restart_valid != InvalidXLogRecPtr)
	{
		SpinLockAcquire(&MyReplicationSlot->mutex);

		/*
		 * Prevent moving the confirmed_flush backwards, as this could lead to
		 * data duplication issues caused by replicating already replicated
		 * changes.  (完整注释见源码 logical.c:1932-1945)
		 */
		if (lsn > MyReplicationSlot->data.confirmed_flush)
			MyReplicationSlot->data.confirmed_flush = lsn;
```

同函数后半段处理 `catalog_xmin` 与 `restart_lsn` 的候选值落账；restart_lsn 由解码器在确认之后申请推进（`src/backend/replication/logical/logical.c:LogicalIncreaseRestartDecodingForSlot`），订阅端停机时它停在原地——9.2 节「WAL 只涨不掉」的根源在这。

### 6.3 事务与 LSN 实验

事务占多大 WAL 可以直接量：

```sql
BEGIN;
SELECT pg_current_wal_lsn() AS lsn_before_insert \gset
INSERT INTO test_table (name) VALUES ('事务测试1');
SELECT pg_current_wal_lsn() AS lsn_before_commit \gset
COMMIT;
SELECT pg_current_wal_lsn() AS lsn_after_commit \gset

SELECT pg_wal_lsn_diff(:'lsn_after_insert', :'lsn_before_insert') AS insert_wal,
       pg_wal_lsn_diff(:'lsn_after_commit', :'lsn_before_commit') AS commit_wal;
```

`\gset` 的变量只在同一个 psql 会话里有效——初稿第八部分步骤 7 把它带进了新起的 psql 进程，那个用法拿不到值，8.2 节已改写成 shell 变量。

## 第七部分 文件级追踪

### 7.1 pg_wal 目录与表文件

`ls -la $PGDATA/pg_wal/` 看文件与总量（`du -sh`），`psql -c "SELECT pg_walfile_name(pg_current_wal_lsn());"` 定位当前文件。文件名按 2.2 节的三段构成读；归档状态在 `pg_wal/archive_status/` 下的同名 `.ready/.done` 标记。表的物理位置按 oid 对账：

```sql
SELECT pg_relation_filepath('test_table'),
       pg_relation_size('test_table'),
       pg_total_relation_size('test_table');

SELECT relname, relfilenode, relpages FROM pg_class
WHERE relname = 'test_table';
```

### 7.2 槽文件与插件

初稿这一节列了「订阅状态文件 `pg_subscription/<sub_oid>/state`」——这个文件不存在。订阅注册在**系统表** pg_subscription 里，不走文件；真正落盘的状态文件是复制槽的：

```bash
# 复制槽状态文件(槽的 confirmed_flush / catalog_xmin 落在这里)
cat /var/lib/pgsql/18/data/pg_replslot/test_slot/state
# 输出插件(内核自带 pgoutput; test_decoding 是 contrib 的可加载插件)
ls -la /usr/pgsql-15/lib/ | grep -E '(pgoutput|test_decoding)'
```

槽文件在每次 checkpoint 后更新——4.4 节 `ReplicationSlotMarkDirty()` 注释说的就是这件事。

## 第八部分 完整实验走场

### 8.1 准备与监控脚本

实验前先把日志参数补齐（1.1 的 `log_statement` 之外再加 `log_connections` / `log_disconnections` / `log_replication_commands`，建议 `log_line_prefix = '%m [%p] %q%u@%d '`），改完 `sudo systemctl restart postgresql-18`。

```sql
-- 重建两库, 换一张实验表
DROP DATABASE IF EXISTS logical_test;
DROP DATABASE IF EXISTS logical_sub;
CREATE DATABASE logical_test;
CREATE DATABASE logical_sub;

\c logical_test
CREATE TABLE experiment_table (
    id SERIAL PRIMARY KEY, operation_type VARCHAR(50),
    operation_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP, data JSONB);

CREATE PUBLICATION experiment_pub FOR TABLE experiment_table;
```

监控脚本 `monitor_replication.sh`，两端行数与槽位置每 2 秒刷一轮：

```bash
#!/bin/bash
while true; do
    clear; echo "=== 逻辑复制监控 $(date) ==="
    psql -d logical_test -c \
      "SELECT slot_name, active, restart_lsn, confirmed_flush_lsn FROM pg_replication_slots;"
    psql -d logical_test -c \
      "SELECT application_name, state, sent_lsn, write_lsn, flush_lsn, replay_lsn FROM pg_stat_replication;"
    psql -d logical_test -c "SELECT count(*) FROM experiment_table;"
    psql -d logical_sub -c "SELECT count(*) FROM experiment_table;" 2>/dev/null || echo "订阅端表未就绪"
    sleep 2
done
```

### 8.2 操作与观察

```sql
-- 步骤 1-2: 记录起点, 执行 DDL 并量出 WAL 尺寸
SELECT pg_current_wal_lsn() AS start_lsn \gset
ALTER TABLE experiment_table ADD COLUMN ddl_marker BOOLEAN DEFAULT FALSE;
SELECT pg_current_wal_lsn() AS end_lsn \gset
SELECT pg_wal_lsn_diff(:'end_lsn', :'start_lsn') AS ddl_wal_size;

-- 步骤 3: 批量 DML
INSERT INTO experiment_table (operation_type, data, ddl_marker)
SELECT 'INSERT', jsonb_build_object('value', i, 'timestamp', now()), true
FROM generate_series(1, 100) AS i;
UPDATE experiment_table SET operation_type = 'UPDATE' WHERE id % 10 = 0;
DELETE FROM experiment_table WHERE id % 20 = 0;
```

```sql
-- 仍在 logical_test，自动提交
GRANT SELECT ON public.experiment_table TO repl_user;
SELECT * FROM pg_create_logical_replication_slot('experiment_sub', 'pgoutput');
-- 步骤 4: 订阅端建表并创建订阅
\c logical_sub
CREATE TABLE experiment_table (
    id INTEGER PRIMARY KEY, operation_type VARCHAR(50),
    operation_time TIMESTAMP, data JSONB, ddl_marker BOOLEAN);

CREATE SUBSCRIPTION experiment_sub
CONNECTION 'dbname=logical_test host=localhost user=repl_user password=repl_password'
PUBLICATION experiment_pub
WITH (copy_data = true, create_slot = false, slot_name = 'experiment_sub');

-- 回发布端监控槽推进
\c logical_test
SELECT slot_name, confirmed_flush_lsn,
       pg_wal_lsn_diff(pg_current_wal_lsn(), confirmed_flush_lsn) AS lag_bytes
FROM pg_replication_slots;
```

```bash
# 步骤 5: 解析实验区间的 WAL (shell 变量跨会话传 LSN)
START_LSN=$(psql -d logical_test -t -A -c "SELECT pg_current_wal_lsn();")
# ……执行上述步骤 2-4 的 SQL……
END_LSN=$(psql -d logical_test -t -A -c "SELECT pg_current_wal_lsn();")
WAL_FILE=$(psql -d logical_test -t -A -c "SELECT pg_walfile_name('${START_LSN}');")
pg_waldump /var/lib/pgsql/18/data/pg_wal/${WAL_FILE} -s "${START_LSN}" \
  -e "${END_LSN}" > experiment_wal_dump.txt
head -100 experiment_wal_dump.txt
```

```sql
-- 步骤 6: 两端一致性比对 (分别执行, \c 不能拼进 UNION)
\c logical_test
SELECT 'publisher' AS src, count(*) FROM experiment_table;
\c logical_sub
SELECT 'subscriber' AS src, count(*) FROM experiment_table;
-- 再各取 LIMIT 10 的明细抽查同 id 行是否一致
```

初稿步骤 8 把两端的 `SELECT ... UNION ALL` 用 `\c` 拼在一条语句里——`\c` 是 psql 元命令，切库后前半条语句已被截断，这条 SQL 根本跑不通；上面拆成两次查询。

### 8.3 观察到的五个结果

1. DDL 只在本端生效：`ALTER TABLE` 产生的 WAL 是 Storage 建文件加系统表 Heap 记录，逻辑流里没有它，订阅端表结构要自己改；
2. DML 逐事务复制：ReorderBuffer 按 xid 攒齐、提交闸放行后才整体下发，订阅端按提交顺序看到事务；
3. LSN 逐事务推进：`confirmed_flush_lsn` 随 apply 反馈前移，`pg_wal_lsn_diff` 出来的 lag 在静默期归零；
4. 初始拷贝走一致性快照：`copy_data = true` 的全量与增量衔接不重不漏（5.3 节）；
5. 文件变化可对账：WAL 文件按段长滚动，槽状态文件在 checkpoint 后更新。

## 第九部分 排障判定与调优

### 9.1 判定分支图

故障有层次：先连接，再初始拷贝，再数据面，再磁盘。本机原生实例的判定树如下（容器环境的同名故障走 [Docker 篇第 7 节](./postgresql-logical-replication-docker-setup/index.html)，分支骨架一致，修法换成容器操作）：

```mermaid
flowchart TB
    ROOT["复制出问题: 先看哪张视图"] --> Q1{"订阅端日志与<br/>pg_subscription"}
    Q1 -->|"建槽报 logical decoding<br/>requires wal_level"| F1["wal_level 没生效: POSTMASTER 参数<br/>改完必须重启实例"]
    Q1 -->|"could not start initial<br/>contents copy"| F2["初始拷贝失败: 同名表没建<br/>或列对不上 (5.3 节)"]
    Q1 -->|"无报错但数据不动"| Q2{"发布端 pg_replication_slots<br/>active 与 confirmed_flush"}
    Q2 -->|"active = f"| F3["订阅端断了: 日志查 wal_receiver_timeout<br/>或订阅被 DISABLE"]
    Q2 -->|"active = t 但<br/>confirmed_flush 不动"| F4["解码停住: 槽在攒 WAL<br/>用 pg_waldump 看卡在哪段"]
    Q2 -->|"confirmed_flush 正常推进"| F5["数据到了但没生效: 表不在发布清单<br/>或改的是 DDL"]
    ROOT --> Q3{"pg_wal 只涨不掉?"}
    Q3 -->|"是"| F6["查 max_slot_wal_keep_size<br/>与失效槽日志 (9.2 节)"]
```

### 9.2 WAL 只涨不掉

复制槽钉住 `restart_lsn`，发布端就不能回收其后的 WAL——检查点回收前先算全槽要求的最老位置（节选，截去持久槽 `last_saved_restart_lsn` 细分）：

```c
/* src/backend/replication/slot.c:1234-1288 - 节选 */
void
ReplicationSlotsComputeRequiredLSN(void)
{
	int			i;
	XLogRecPtr	min_required = InvalidXLogRecPtr;

	LWLockAcquire(ReplicationSlotControlLock, LW_SHARED);
	for (i = 0; i < max_replication_slots; i++)
	{
		ReplicationSlot *s = &ReplicationSlotCtl->replication_slots[i];

		if (!s->in_use)
			continue;

		SpinLockAcquire(&s->mutex);
		restart_lsn = s->data.restart_lsn;
		invalidated = s->data.invalidated != RS_INVAL_NONE;
		SpinLockRelease(&s->mutex);

		/* invalidated slots need not apply */
		if (invalidated)
			continue;

		if (restart_lsn != InvalidXLogRecPtr &&
			(min_required == InvalidXLogRecPtr ||
			 restart_lsn < min_required))
			min_required = restart_lsn;
	}
	LWLockRelease(ReplicationSlotControlLock);
```

可见的那条护栏是 `max_slot_wal_keep_size`——默认 -1 不设上限（`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`），超限后槽被标失效；连接层的硬超时 `wal_sender_timeout` 默认 60 秒（`guc_tables.c:ConfigureNamesInt`）。

槽失效时日志按原因给出三种报文之一（`src/backend/replication/slot.c:ReportSlotInvalidation`：`The slot's restart_lsn … exceeds the limit` / `The slot conflicted with xid horizon` / `The slot's idle time … exceeds`）。

槽一旦失效，订阅要重建——测试环境建议配 `max_slot_wal_keep_size` 兜底，生产想清楚再动：

```sql
SELECT slot_name, active, restart_lsn, confirmed_flush_lsn,
       pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)) AS wal_retained
FROM pg_replication_slots;
SELECT pg_drop_replication_slot('test_slot');  -- 不再需要的槽及时删
```

### 9.3 延迟与中断

延迟用 `pg_wal_lsn_diff(pg_current_wal_lsn(), sent_lsn)` 与 `pg_wal_lsn_diff(sent_lsn, replay_lsn)` 两段差值衡量。

延迟大的三条归因，按 3.4 节时序对号：发布端产生太快（WAL 攒住）、解码发送慢（槽的 confirmed_flush 不动）、apply 慢（订阅端负载，看 `pg_stat_subscription`）。断开后 apply worker 自动重连，重连期间 `active = f`。

### 9.4 监控视图与一处参数勘误

把判定收进一张视图，lag 分级：

```sql
CREATE VIEW replication_monitor AS
SELECT application_name, state,
       pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn) AS lag_bytes,
       CASE WHEN pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn) > 100 * 1024 * 1024 THEN 'CRITICAL'
            WHEN pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn) > 10 * 1024 * 1024  THEN 'WARNING'
            ELSE 'OK' END AS lag_status
FROM pg_stat_replication;
```

PG18 支持订阅参数 `synchronous_commit`，默认值为 `off`。它控制订阅 worker 的提交行为。建订阅会话的 SET 只影响该会话，无法替代订阅配置。

## 第十部分 分步核对清单

按顺序执行，每步一条可判定的观察值；任何一步不符，回 9.1 判定图找分支。

| 步 | 动作 | 预期观察 |
| --- | --- | --- |
| 1 | `postgresql.conf` 设 `wal_level = logical`，重启 | `SHOW wal_level;` 返回 `logical` |
| 2 | 建 logical_test / logical_sub 两库与 repl_user | 两库可连，用户带 `REPLICATION` |
| 3 | logical_test 建表、灌种子数据、`CREATE PUBLICATION` | `pg_publication_tables` 有一行 |
| 4 | logical_sub 预建同名表（列名/列序对齐） | `\d test_table` 与发布端列一致 |
| 5 | logical_sub `CREATE SUBSCRIPTION ... copy_data = true` | 检查 `pg_subscription_rel` 是否到 r |
| 6 | 发布端查 `pg_replication_slots` | 槽存在，`active = t`，`plugin = pgoutput` |
| 7 | 订阅端查 `test_table` | 种子数据齐，行数与发布端一致 |
| 8 | 发布端 INSERT 一行，2 秒后订阅端查 | 订阅端可见同 id 行 |
| 9 | 发布端 `ALTER TABLE ADD COLUMN`，订阅端查 | 订阅端结构不变（DDL 不复制） |
| 10 | 发布端查 `pg_replication_slots` 的 lag | 静默数秒后归零 |

第 5 步没有 NOTICE 就回 3.3 两道闸看报文；第 8 步数据不动回判定图 Q2；第 9 步是预期行为，不是故障。

## 下一站

本机环境跑通之后，两件事顺手接下去。一是搬进容器：[逻辑复制：Docker 一键拉起集群](./postgresql-logical-replication-docker-setup/index.html)用 compose 四文件把同样的拓扑一键拉起，`pg_subscription_rel` 状态机与排障判定在那篇成了独立手册。

二是让 DDL 也进流：[pglogical 支持 DDL 搭建教程](./pglogical支持DDL搭建教程.md)接 pglogical 扩展开 DDL 通道。

理解了 3.4 节那条时序，这两篇的每一步操作都能对上源码位置。

## 附录 A 常用命令速查

```sql
-- WAL 位置
SELECT pg_current_wal_lsn();
SELECT pg_walfile_name(pg_current_wal_lsn());
SELECT pg_wal_lsn_diff('0/152B8B0', '0/152B8A0');

-- 复制状态
SELECT * FROM pg_replication_slots;
SELECT * FROM pg_stat_replication;
SELECT * FROM pg_publication_tables;

-- 解码试验
SELECT * FROM pg_create_logical_replication_slot('test_slot', 'test_decoding');
SELECT * FROM pg_logical_slot_get_changes('test_slot', NULL, NULL);
SELECT pg_drop_replication_slot('test_slot');

-- 快照与表文件
SELECT pg_current_snapshot();
SELECT pg_export_snapshot();
SELECT pg_relation_filepath('table_name');
SELECT pg_relation_size('table_name');
```

## 附录 C pg_waldump 排查样例集

以下样例按 REL_18_7 的 desc 函数拼法整理（`rmgr` 名与 `desc` 文本都能对上 2.3 节的 rmgr 表与各 `*desc.c`），LSN 与 oid 为示意值。

### C.1 INSERT

```plaintext
rmgr: Heap        len (rec/tot):     70/   114, tx:        726, lsn: 0/0158A1B0, prev 0/0158A128, desc: INSERT off: 2, flags: 0x00, blkref #0: rel 1663/16384/16385 blk 0
```

`off: 2` 是页内槽位号；`flags: 0x00` 无特殊标记（HOT 链、推测插入等会置位）。初稿样例里的「tuple data: 2 columns」字段不存在——pg_waldump 不解码元组内容，只给块引用。

### C.2 UPDATE 与 DELETE

```plaintext
rmgr: Heap        len (rec/tot):    135/   179, tx:        727, lsn: 0/0158A240, prev 0/0158A1B0, desc: UPDATE old_xmax: 0, old_off: 2, old_infobits: [], flags: 0x00, new_xmax: 0, new_off: 7, blkref #0: rel 1663/16384/16385 blk 0
rmgr: Heap        len (rec/tot):     59/   103, tx:        728, lsn: 0/0158A300, prev 0/0158A240, desc: DELETE xmax: 728, off: 3, infobits: [KEYS_UPDATED], flags: 0x00, blkref #0: rel 1663/16384/16385 blk 0
```

UPDATE 的新旧槽位号都在 desc 里，HOT 更新时 `desc` 名换成 `HOT_UPDATE`；DELETE 只有旧槽位与打标信息，UPDATE 后紧跟 DELETE 的键值时 `infobits` 带 `KEYS_UPDATED`。

### C.3 COMMIT

```plaintext
rmgr: Transaction len (rec/tot):     34/    34, tx:        726, lsn: 0/0158A340, prev 0/0158A300, desc: COMMIT 2026-08-31 08:59:26.799086+00
```

提交记录只有事务号与提交时间戳（子事务/失效消息等可选段没有就不打印）。初稿样例里的 `commit_ts:` 独立行不存在。

### C.4 CREATE TABLE

```plaintext
rmgr: Storage      len (rec/tot):     42/    42, tx:        730, lsn: 0/0158A380, prev 0/0158A340, desc: CREATE  base/16384/16390

rmgr: Heap        len (rec/tot):     90/    90, tx:        730, lsn: 0/0158A3C8, prev 0/0158A380, desc: INSERT off: 8, flags: 0x00, blkref #0: rel 1663/16384/1259 blk 0

rmgr: Heap        len (rec/tot):     85/    85, tx:        730, lsn: 0/0158A420, prev 0/0158A3C8, desc: INSERT off: 1, flags: 0x00, blkref #0: rel 1663/16384/1249 blk 0
```

三段一组：Storage 建数据文件（desc 直接打印相对路径）、Heap 往 pg_class（relfilenode 1259）插定义、Heap 往 pg_attribute（1249）插列定义。

初稿写的 `desc: SMGR_CREATE rel 1663/…` 与 `rel 1663/1262/1259` 都不对：identify 给的名字是 `CREATE`，pg_class 的块引用三段是表空间/本库 oid/1259。

### C.5 逻辑消息

```plaintext
rmgr: LogicalMessage len (rec/tot):     53/    53, tx:        731, lsn: 0/0158A460, prev 0/0158A420, desc: MESSAGE transactional, prefix "monitor"; payload (13 bytes): 48 65 6C 6C 6F 2C 20 77 6F 72 6C 64 21
```

来源是 `pg_logical_emit_message('monitor', 'Hello, world!', true)`。非事务消息 `tx: 0` 且不随事务回滚；payload 按 hex 打印。pgoutput 的变更消息不走这条记录——那是复制协议的字节流，见 4.4 节的两层区分。


## 实验结束后释放槽

在 logical_sub 中对实际创建的订阅分别执行 `DROP SUBSCRIPTION experiment_sub;` 和 `DROP SUBSCRIPTION test_sub;`，保持发布端可达。在 logical_test 中查询 `pg_replication_slots` 确认订阅槽已删除。独立解码用的 test_slot 或建订阅失败后残留的槽，确认属于本次实验且无人消费后，再用 `pg_drop_replication_slot` 清理。
