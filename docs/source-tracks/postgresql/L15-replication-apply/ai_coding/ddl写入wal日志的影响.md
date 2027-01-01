---
title: "DDL 的 WAL 开销与兼容性评估"
description: "区分原生 DDL 写入和扩展额外记录的消息，分别评估表重写、WAL 增量和兼容风险。"
---
# DDL 的 WAL 开销与兼容性评估

评估一次加列的成本，先分开算两笔账。原生 ALTER TABLE 本身会修改系统目录，某些操作还会重写表。若扩展再记录可重放的命令，就多出一笔消息成本。请在相同数据量、相同检查点条件下比较两组 WAL 增量，下文的估算不能直接当作生产容量。

先补两个前提，免得后面看岔：

* 全文按 **PG 18.x** 写（源码 `REL_18_7`，`~/cwork/postgres`），文中每个 `path:line` 都能 `sed -n` 当场核到。
* 视角是 **AI 编码场景下的运维**。AI 生成的迁移脚本 DDL 更频繁、更不可预测 —— 它会反复改表结构、加索引、改类型，而且常常不评估锁表时间。

本文回答的是两件事：**PG 18 原生 DDL 往 WAL 里到底写了什么**，以及这些写入在物理复制、逻辑解码、归档、checkpoint 上会怎样放大。

适用边界也说明白：讨论的是**已存在的 PG 18 内核行为**，以及**我们要新增的 DDL 复制功能**该怎么设计。前者能在生产库直接观测，后者是设计建议，要自己评估。

---

# 一、结论（先说清楚）

## ✅ 1. WAL 不会“失控暴增”，但会**可控增加**

* 增量主要来自 **DDL SQL 文本 / payload**
* 对 OLTP 场景影响 **非常小**
* 对 DDL-heavy 场景需要优化（可控）

（原文写的是 DDL SQL 文本 / payload —— 那说的是**我们自己新增的那条 `XLOG_LOGICAL_MESSAGE`**；PG 18 原生 DDL 的 WAL 主要不是 SQL 文本，而是**系统目录的行变更**，量级完全不一样，第二节展开。）

原生 DDL 的 WAL 量级，先看这张总表（PG 18，库存在本地 SSD）：

| DDL 语句 | 是否重写表 | WAL 量级 | 阻塞写入？ |
| --- | --- | --- | --- |
| `ADD COLUMN`（无默认值） | 否 | 几条 catalog 行 | 否 |
| `ADD COLUMN ... DEFAULT <常量>`（PG 11+） | 否 | 几条 catalog 行 + 一个 missing value | 否 |
| `ADD COLUMN ... DEFAULT <volatile>` | **是** | ≈ 整表大小 | 否（但锁全表） |
| `ALTER COLUMN ... TYPE` | **通常是** | ≈ 整表大小 | 否（但锁全表） |
| `CREATE INDEX` | 否 | ≈ 索引大小 | **是** |
| `CREATE INDEX CONCURRENTLY` | 否 | ≈ 索引大小，分多事务 | 否 |
| `DROP COLUMN` | 否 | 几条 catalog 行 | 否 |
| `CREATE TABLE` | — | 几十条 catalog 行 | 否 |

一句话：**DDL 的 WAL 量由「它改了多少行」决定，不由「SQL 有多长」决定。**

---

## ✅ 2. 不会破坏 WAL 兼容性（前提：用现有机制）

如果你用的是：

```c
LogLogicalMessage(..., RM_LOGICALMSG_ID)
```

👉 那么：

> ✔ WAL 格式完全兼容
> ✔ crash recovery 不受影响
> ✔ 旧版本不会崩（只是忽略 message）

---

# 二、WAL 是否会暴增（深入分析）

---

## 1️⃣ 你到底往 WAL 里多写了什么？

你新增的是：

```
XLOG_LOGICAL_MESSAGE
  prefix = "pg_ddl"
  payload = LogicalDDLCommand（二进制）
```

👉 本质：

> **每个 DDL 多一条 WAL record**

---

### 但 PG 18 原生 DDL 走的完全是另一条路

原生 DDL **没有**「DDL 记录」这种 rmgr 记录。它写进 WAL 的是**一串系统目录的行变更**。

一次 `CREATE TABLE` 的调用链大致是：

* `standard_ProcessUtility`（`src/backend/tcop/utility.c:standard_ProcessUtility`）
* `DefineRelation`（`src/backend/commands/tablecmds.c:DefineRelation`）
* `heap_create_with_catalog`（`src/backend/catalog/heap.c:heap_create_with_catalog`）
* `CatalogTupleInsert`（`src/backend/catalog/indexing.c:CatalogTupleInsert`）

`CatalogTupleInsert` 才是 WAL 的真正来源 —— 它往系统目录的堆里插一行，同时把行塞进该目录的各个索引：

```c
// src/backend/catalog/indexing.c:232-245
void
CatalogTupleInsert(Relation heapRel, HeapTuple tup)
{
	CatalogIndexState indstate;

	CatalogTupleCheckConstraints(heapRel, tup);

	indstate = CatalogOpenIndexes(heapRel);

	simple_heap_insert(heapRel, tup);

	CatalogIndexInsert(indstate, tup, TU_All);
	CatalogCloseIndexes(indstate);
}
```

索引那一路最终走到 `index_insert`（`src/backend/access/index/indexam.c:index_insert`），再交给具体 am 的 `aminsert`：

```c
// src/backend/access/index/indexam.c:213-234
index_insert(Relation indexRelation,
			 Datum *values,
			 bool *isnull,
			 ItemPointer heap_t_ctid,
			 Relation heapRelation,
			 IndexUniqueCheck checkUnique,
			 bool indexUnchanged,
			 IndexInfo *indexInfo)
{
	RELATION_CHECKS;
	CHECK_REL_PROCEDURE(aminsert);

	if (!(indexRelation->rd_indam->ampredlocks))
		CheckForSerializableConflictIn(indexRelation,
									   (ItemPointer) NULL,
									   InvalidBlockNumber);

	return indexRelation->rd_indam->aminsert(indexRelation, values, isnull,
											 heap_t_ctid, heapRelation,
											 checkUnique, indexUnchanged,
											 indexInfo);
}
```

以 btree 为例，每插一个索引元组就写一条 `XLOG_BTREE_INSERT_LEAF`：

```c
// src/backend/access/nbtree/nbtinsert.c:1312-1328
		if (RelationNeedsWAL(rel))
		{
			xl_btree_insert xlrec;
			xl_btree_metadata xlmeta;
			uint8		xlinfo;
			XLogRecPtr	recptr;
			uint16		upostingoff;

			xlrec.offnum = newitemoff;

			XLogBeginInsert();
			XLogRegisterData(&xlrec, SizeOfBtreeInsert);

			if (isleaf && postingoff == 0)
			{
				/* Simple leaf insert */
				xlinfo = XLOG_BTREE_INSERT_LEAF;
```

👉 所以一条 `ALTER TABLE ADD COLUMN` 的 WAL 量，取决于**它改了多少 catalog 行、改了哪些 catalog 表**（`pg_class` / `pg_attribute` / `pg_index` / `pg_depend` …），而不是取决于 DDL 语句本身有多长。

> **注意别混两条路**：`src/backend/catalog/indexing.c` 只服务**系统目录**；普通业务表的索引插入走 `src/backend/executor/execIndexing.c:ExecInsertIndexTuples` 的 `ExecInsertIndexTuples` → `src/backend/access/index/indexam.c:index_insert` 的 `index_insert`。

---

### PG 18 里真正为 DDL 准备的专用 rmgr 记录只有三条

它们只覆盖**建库/删库**这一件事，跟表级 DDL 无关：

```c
// src/include/commands/dbcommands_xlog.h:20-23
/* record types */
#define XLOG_DBASE_CREATE_FILE_COPY		0x00
#define XLOG_DBASE_CREATE_WAL_LOG		0x10
#define XLOG_DBASE_DROP					0x20
```

`CREATE DATABASE` 走 WAL_LOG 策略时写一条 `XLOG_DBASE_CREATE_WAL_LOG`（`dbcommands.c:CreateDirAndVersionFile`），随后每个数据块各写一条。FILE_COPY 策略则只留一条总记录，备库靠它还原关系（`xlogprefetcher.c:XLogPrefetcherNextBlock`）。

---

## 2️⃣ 单条 DDL 大小估算

假设：

```sql
CREATE TABLE t1 (
  id int,
  name text
);
```

payload 大致：

| 项 | 大小 |
| --- | --- |
| header | ~40B |
| pubids | ~8B |
| command_tag | ~16B |
| normalized_sql | ~80~200B |
| object_identity | ~32B |

👉 合计：

```
≈ 150B ~ 400B
```
---

## 3️⃣ 对比 WAL 本身大小

一个普通 INSERT：

```
heap_insert WAL ≈ 50B ~ 200B
```
一个 UPDATE：

```
≈ 100B ~ 300B
```
---

👉 结论：

> 一条 DDL ≈ 几条 DML WAL 的量级

---

## 4️⃣ 关键点：DDL 频率极低

现实生产：

| 类型 | QPS |
| --- | --- |
| INSERT/UPDATE | 1000 ~ 100万/s |
| DDL | 0 ~ 1/s（甚至更低） |
---

👉 所以：

```
WAL 增量 ≈ 忽略不计（绝大多数场景）
```

⚠️ **AI 场景要打个折扣**：人手写的迁移脚本一天跑一次；AI 辅助的迭代会把「改表结构」变成**分钟级甚至秒级**的日常操作。这不改变单条 DDL 的量级，但把频率抬了 2~3 个数量级，累积到 WAL 保留窗口上就看得见了。

---

## 5️⃣ 真正可能膨胀的场景

只有两种情况需要警惕：

---

### ❗场景1：自动化系统疯狂 DDL

例如：

```
每秒 CREATE TABLE / DROP TABLE
```
👉 会产生：

```
DDL WAL ≈ 300B * N
```
---

### ❗场景2：超长 SQL

```sql
CREATE TABLE t (... 500列 ...)
```
👉 SQL 本身可能：

```
10KB+
```

---

👉 但注意：

这本来就已经存在：

```
log_statement = ddl
```
也会记录类似大小

---

### ❗场景3：`CREATE INDEX`（不加 CONCURRENTLY）

这是原生 DDL 里 WAL 量最大的日常操作。索引构建把**每一个索引元组**都写一遍 WAL（`XLOG_BTREE_INSERT_LEAF`），再加上页分裂记录，所以 WAL 量大致等于索引大小。

更糟的是它持 `SHARE` 锁，**整段时间阻塞 INSERT/UPDATE/DELETE**。写放大和锁等待一起来。锁模式的分叉就在一行里（`src/backend/commands/indexcmds.c:DefineIndex`）：`concurrent ? ShareUpdateExclusiveLock : ShareLock`。

### ❗场景4：`ALTER COLUMN ... TYPE` 与 volatile 默认值

这两种会触发**整表重写**，WAL 量 ≈ 新堆文件大小。判定点在 `ATColumnChangeRequiresRewrite`（`src/backend/commands/tablecmds.c:ATColumnChangeRequiresRewrite`），命中就置上重写标志：

```c
// src/backend/commands/tablecmds.c:15190-15193
			tab->newvals = lappend(tab->newvals, newval);
			if (ATColumnChangeRequiresRewrite(transform, attnum))
				tab->rewrite |= AT_REWRITE_COLUMN_REWRITE;
		}
```

而 `ATRewriteTables` 只在标志非零时才真去建新堆、搬数据：

```c
// src/backend/commands/tablecmds.c:5921-5923
		if (tab->rewrite > 0 && tab->relkind != RELKIND_SEQUENCE)
		{
			/* Build a temporary relation and copy data */
```

---

### ⚠️ 版本差异：`ADD COLUMN` 带默认值

这是最容易被 AI 脚本踩的一个坑。**PG 11 起**，带**非 volatile** 默认值的 `ADD COLUMN` 改成了元数据操作 —— 默认值存到 `pg_attribute.attmissingval`，表数据一行都不用动，WAL 也就几乎为零。

源码里的判定长这样（`src/backend/commands/tablecmds.c:ATExecAddColumn`）：

```c
				/*
				 * Attempt to skip a complete table rewrite by storing the
				 * specified DEFAULT value outside of the heap.  This is only
				 * allowed for plain relations and non-generated columns, and the
				 * default expression can't be volatile (stable is OK).  Note that
				 * contain_volatile_functions deems CoerceToDomain immutable, but
				 * here we consider that coercion to a domain with constraints is
				 * volatile; else it might fail even when the table is empty.
				 */
				if (rel->rd_rel->relkind == RELKIND_RELATION &&
					!colDef->generated &&
					!has_domain_constraints &&
					!contain_volatile_functions((Node *) defval))
				{
					EState	   *estate;
					ExprState  *exprState;
```

走不了这条路时，就退化成整表重写：

```c
// src/backend/commands/tablecmds.c:8164-8170
					 * Failed to use missing mode.  We have to do a table rewrite
					 * to install the value --- unless it's a virtual generated
					 * column.
					 */
					if (colDef->generated != ATTRIBUTE_GENERATED_VIRTUAL)
						tab->rewrite |= AT_REWRITE_DEFAULT_VAL;
				}
```

👉 **版本要点**：

| 版本 | `ADD COLUMN ... DEFAULT 常量` | WAL / 锁表时间 |
| --- | --- | --- |
| PG 10 及以前 | **整表重写** | WAL ≈ 整表，锁全表 |
| PG 11+ | 元数据操作 | WAL ≈ 0，锁只一瞬 |

所以 AI 写的迁移脚本如果跑在老实例上，同一句 `ALTER TABLE ... ADD COLUMN ... DEFAULT 0` 的代价差着几个数量级。**评估脚本前先确认目标实例的大版本**。

---

# 三、如何控制 WAL 增长（优化建议）

---

## ✅ 优化1：不要无脑存原 SQL

你现在设计：

```
query_string
normalized_sql
```
👉 建议：

| 字段 | 是否必须 |
| --- | --- |
| normalized_sql | ✅ 必须 |
| query_string | ❌ 可选（debug用） |

---

👉 可以加参数：

```
ddl_include_query = off
```

---

## ✅ 优化2：压缩 payload（可选）

可以：

```c
pglz_compress(payload)
```
👉 对长 SQL 效果很好：

```
10KB → 2KB
```

---

## ✅ 优化3：结构化替代 SQL（高级优化）

未来可以：

```json
{
  "type": "CREATE_TABLE",
  "columns": [...]
}
```
👉 比 SQL 小很多

---

## ✅ 优化4：原生侧能控的三件事

上面三条是控制**我们自己新增的那条记录**。原生 DDL 的 WAL 量，只能从「别让它做大」入手：

| 手段 | 代价 | 替代方案对比 |
| --- | --- | --- |
| 大表建索引用 `CREATE INDEX CONCURRENTLY` | 多几遍扫描，耗时更长 | 不加 CONCURRENTLY 会阻塞写入，代价更大 |
| 把 `ALTER COLUMN TYPE` 拆成分批 + 新列切换 | 脚本复杂，要处理双写 | 一次性重写省事但锁全表 |
| `ADD COLUMN` 默认值只用常量或 stable 表达式 | 表达式能力受限 | volatile 默认值必然触发重写 |

**取舍**：CONCURRENTLY 不是免费的 —— 它要等所有可能持有旧快照的事务退出，事务多的时候它会等很久。但它是唯一不阻塞写入的选项，这个对比没有悬念。

---

# 四、WAL 兼容性问题（重点）

---

## 1️⃣ 你有没有改变 WAL 格式？

👉 没有 ❗（关键）

你使用：

```c
RM_LOGICALMSG_ID
XLOG_LOGICAL_MESSAGE
```
这是 PostgreSQL 已存在的 WAL record 类型：

```c
PG_RMGR(RM_LOGICALMSG_ID, "LogicalMessage", ...)
```

---

👉 意味着：

| 项 | 结果 |
| --- | --- |
| WAL 格式 | ✅ 不变 |
| redo | ✅ 不受影响 |
| pg_waldump | ✅ 可识别 |
| 旧版本 | ✅ 可跳过 |

---

## 2️⃣ crash recovery 是否受影响？

不会。

因为：

```c
logicalmsg_redo(...) { /* no-op */ }
```
👉 说明：

> 这种 WAL record **不参与物理恢复**

---

## 3️⃣ 旧版本兼容性

假设：

* 主库：你改过（支持DDL复制）
* 备库：旧版本

---

👉 行为：

```
WAL → 备库
遇到 XLOG_LOGICAL_MESSAGE
→ 忽略
```

---

✔ 不会崩
✔ 不会错误恢复
✔ 只是丢失DDL复制能力

---

## 4️⃣ replication protocol 兼容性

你新增：

```
'D' message
```

---

👉 必须做：

```
proto_version >= N
```
否则：

👉 老 subscriber 收到未知 message 会报错

---

👉 正确做法：

```
START_REPLICATION ... (proto_version=5, ddl=on)
```

---

## 5️⃣ 原生 DDL 的兼容性边界（容易被忽略的一条）

原生 DDL 的 WAL 是**标准 heap WAL + 各 am 的标准 WAL**，不引入任何新 rmgr，所以格式兼容性完全由**主备大版本一致**保证。

但反过来说：**主备跨大版本做流复制本来就不被支持**，DDL 不是额外风险；反过来，物理复制的备库会忠实地重放主库的 catalog 变更 —— 主库 `ADD COLUMN` 之后备库的 `pg_attribute` 也多一行，两边始终一致。

> 这是物理复制相对逻辑复制的一个隐性优势：DDL 在物理复制里是**免费搭车**的，不需要我们额外设计任何东西。

---

# 五、真正的风险点（你必须注意）

---

## ❗1. WAL 膨胀不是最大问题

真正风险是：

```
logical slot retention
```

---

### 场景：

* subscriber 挂了
* slot 卡住
* WAL 无法 recycle

---

👉 现在：

```
WAL = DML + DDL
```

---

👉 你的 DDL 会：

* 延长 WAL 生命周期
* 但不是主要因素（DML 才是）

---

## ❗2. 超大 DDL 导致 WAL segment 膨胀

极端：

```sql
CREATE TABLE t (... 10000 columns ...)
```
👉 payload = 100KB+

---

👉 会导致：

* WAL segment 快速切换
* replication lag

---

👉 解决：

```
max_ddl_message_size
```

---

## ❗3. 逻辑复制 replay 风险（比 WAL 更重要）

不是 WAL 问题，而是：

```
DDL replay 失败 → 停订阅
```

---

## ❗4. 物理复制：DDL 大 WAL 量 → 复制延迟

流复制要把 WAL 原样推给备库。DDL 期间 WAL 产生速率突增，备库的 apply 速度追不上，`pg_stat_replication` 的 `write_lag` / `flush_lag` / `replay_lag` 就会明显抬高。

更要命的是连锁反应：WAL 涨得快 → 触发 checkpoint → checkpoint 要写全部脏页 → 备库回放变慢 → 延迟进一步放大。

`max_wal_size` 决定 checkpoint 的触发距离（`src/backend/access/transam/xlog.c:CalculateCheckpointSegments`）：

```c
// src/backend/access/transam/xlog.c:2169-2196
static void
CalculateCheckpointSegments(void)
{
	double		target;

	/*-------
	 * Calculate the distance at which to trigger a checkpoint, to avoid
	 * exceeding max_wal_size_mb. This is based on two assumptions:
	 *
	 * a) we keep WAL for only one checkpoint cycle (prior to PG11 we kept
	 *    WAL for two checkpoint cycles to allow us to recover from the
	 *    secondary checkpoint if the first checkpoint failed, though we
	 *    only did this on the primary anyway, not on standby. Keeping just
	 *    one checkpoint simplifies processing and reduces disk space in
	 *    many smaller databases.)
	 * b) during checkpoint, we consume checkpoint_completion_target *
	 *	  number of segments consumed between checkpoints.
	 *-------
	 */
	target = (double) ConvertToXSegs(max_wal_size_mb, wal_segment_size) /
		(1.0 + CheckPointCompletionTarget);

	/* round down */
	CheckPointSegments = (int) target;

	if (CheckPointSegments < 1)
		CheckPointSegments = 1;
}
```

---

## ❗5. 归档：archive_command 跟不上就积压

归档是**单进程串行**的。DDL 把 WAL 产生速率顶上去后，archiver 搬不过来，`pg_wal` 里的 `.ready` 文件就会堆积。

机制上，`XLogArchiveNotify`（`src/backend/access/transam/xlogarchive.c:XLogArchiveNotify`）只是创建 `.ready` 标记，真正的搬运在 archiver 进程里：

```c
// src/backend/access/transam/xlogarchive.c:443-450
void
XLogArchiveNotify(const char *xlog)
{
	char		archiveStatusPath[MAXPGPATH];
	FILE	   *fd;

	/* insert an otherwise empty file called <XLOG>.ready */
	StatusFilePath(archiveStatusPath, xlog, ".ready");
```

归档落后不会直接阻塞主库写入，但归档没搬完的 WAL 段就不能回收，磁盘会一路涨。

WAL 到底要保留多少，由 `KeepLogSeg`（`src/backend/access/transam/xlog.c:KeepLogSeg`）同时考虑三件事：复制槽的需求、`max_slot_wal_keep_size` 的上限、`wal_keep_size` 的兜底：

```c
// src/backend/access/transam/xlog.c:8038-8052
		/* but, keep at least wal_keep_size if that's set */
		if (wal_keep_size_mb > 0)
		{
			uint64		keep_segs;

			keep_segs = ConvertToXSegs(wal_keep_size_mb, wal_segment_size);
			if (currSegNo - segno < keep_segs)
			{
				/* avoid underflow, don't go below 1 */
				if (currSegNo <= keep_segs)
					segno = 1;
				else
					segno = currSegNo - keep_segs;
			}
		}
```

👉 所以 DDL 顶高 WAL 速率，等于**同时顶高了 `wal_keep_size` 的实际占用和复制槽的保留需求**。备库一旦断连，回放延迟就会把这个保留窗口撑大。

---

## ❗6. checkpoint 与 I/O 写放大

catalog 本身很小，catalog 变更的脏页也少 —— 真正的写放大来自**整表重写**（`ALTER COLUMN TYPE`、volatile 默认值）：重写会产出一个全新的堆文件，全量脏页要在下一个 checkpoint 落盘。

还有全页写（full-page writes）这一层：checkpoint 之后某页的第一次修改要把整个 8KB 页面写进 WAL。DDL 紧跟在 checkpoint 之后改 catalog 页时，每页就是 8KB 的 WAL。

⚠️ **坑**：checkpoint 记录本身紧跟一次 `XLogFlush`（`src/backend/access/transam/xlog.c:CreateCheckPoint`），所以 checkpoint 时刻会同步刷盘。DDL 把 checkpoint 触发点提前，等于把「同步刷盘」也提前了 —— 对延迟敏感的 OLTP，体感比 WAL 字节数更明显。

---

## ❗7. 长事务阻塞 vacuum 与逻辑解码（最隐蔽的一条）

逻辑复制**不复制 DDL**（另见同合集 `逻辑解码支持DDL/index.md`）。pgoutput 的变更回调只处理行变更（`src/backend/replication/logical/logical.c:change_cb_wrapper` → `src/backend/replication/pgoutput/pgoutput.c:pgoutput_change`）。

但 DDL 期间的事务如果很长，会**从另一条路**卡住整条链路：

1. 解码快照的 `xmin` 取自 `builder->xmin`（`src/backend/replication/logical/snapbuild.c:SnapBuildBuildSnapshot`）：

```c
// src/backend/replication/logical/snapbuild.c:402-406
	Assert(TransactionIdIsNormal(builder->xmin));
	Assert(TransactionIdIsNormal(builder->xmax));

	snapshot->xmin = builder->xmin;
	snapshot->xmax = builder->xmax;
```

2. 这个 xmin 被推给复制槽（`LogicalIncreaseXminForSlot`，`src/backend/replication/logical/logical.c:LogicalIncreaseXminForSlot`），再由 `ReplicationSlotsComputeRequiredXmin`（`src/backend/replication/slot.c:ReplicationSlotsComputeRequiredXmin`）汇总进 ProcArray：

```c
// src/backend/storage/ipc/procarray.c:1789-1793
	h->slot_xmin = procArray->replication_slot_xmin;
	h->slot_catalog_xmin = procArray->replication_slot_catalog_xmin;

	for (int index = 0; index < arrayP->numProcs; index++)
	{
```

3. 槽的 `restart_lsn` 因此无法推进 → WAL 无限堆积（`src/backend/replication/slotfuncs.c:pg_create_physical_replication_slot`）。

4. 同时 vacuum 也回收不了死元组。VACUUM 的 `OldestXmin` 就是这个 horizon（`src/backend/commands/vacuum.c:vacuum`）：

```c
// src/backend/commands/vacuum.c:1152-1154
	cutoffs->OldestXmin = GetOldestNonRemovableTransactionId(rel);

	Assert(TransactionIdIsNormal(cutoffs->OldestXmin));
```

`GetOldestNonRemovableTransactionId` 的实现在 `src/backend/storage/ipc/procarray.c:GetOldestNonRemovableTransactionId`，它取的是所有 PGPROC 里最老的那个 xmin —— 一个长事务就能把整条线顶住。

⚠️ **别指望内存参数兜底**。解码端确实有 `logical_decoding_work_mem` 这道闸，超限后 reorder buffer 会把最大的事务 spill 到磁盘（`reorderbuffer.c:ReorderBufferCheckMemoryLimit` 的 `ReorderBufferCheckMemoryLimit`）。

但那解决的是「内存够不够」，不是「哪些事务还能被解码」。解码能推进到哪，由最老的 base snapshot 的 xmin 决定（`ReorderBufferGetOldestXmin`，`src/backend/replication/logical/reorderbuffer.c:ReorderBufferGetOldestXmin`）—— 那才是长事务真正卡住的地方。

👉 结论：**一条卡住不放的 DDL 事务，代价不只是它自己那点 WAL，而是把 vacuum、解码、WAL 回收三条链路一起冻住。**

---

# 六、总结一句话

👉 你的方案在 WAL 层面的影响是：

```
✔ 增加 WAL（但很小）
✔ 不改变 WAL 格式
✔ 不影响 crash recovery
✔ 不影响物理复制
✔ 对 logical slot 有轻微压力（但可控）
```

---

# 七、最终建议（非常关键）

如果你要上线这个功能，我建议你必须加这 4 个保护：

---

## ✅ 1. WAL 控制参数

```
max_ddl_message_size
ddl_include_query = off
```

---

## ✅ 2. payload 压缩（建议）

---

## ✅ 3. proto_version gating

---

## ✅ 4. publication 限制

一期只允许：

```
table + index
```

---

## 📋 让 AI 生成 DDL 时必须遵守的清单

AI 写迁移脚本的通病是**只看语法对不对，不看锁和 WAL**。下面每一条都对应一个具体的内核机制，让 AI 生成的脚本必须逐条自查。

### 1. `ADD COLUMN` 的默认值只用常量或 stable 表达式

**机制**：`contain_volatile_functions` 判定（`src/backend/commands/tablecmds.c:ATExecAddColumn`）。volatile 默认值（如 `random()`）走不了 missing value 路径，直接触发整表重写。

**代价**：PG 10 及以前，连常量默认值都会重写整表。

### 2. `ALTER COLUMN ... TYPE` 必须评估重写代价

**机制**：`ATColumnChangeRequiresRewrite`（`src/backend/commands/tablecmds.c:ATColumnChangeRequiresRewrite`）命中就置 `AT_REWRITE_COLUMN_REWRITE`，进而整表重写。

**做法**：先在同规模影子表上跑一次并计时，别直接上生产。

### 3. 大表建索引用 `CONCURRENTLY`

**机制**：非并发建索引持 `SHARE` 锁阻塞写入；并发版分三阶段、每阶段独立事务（`src/backend/commands/indexcmds.c:DefineIndex`）：

```c
// src/backend/commands/indexcmds.c:1735-1741
	/*
	 * Commit this transaction to make the indisready update visible.
	 */
	CommitTransactionCommand();
	StartTransactionCommand();

	/* Tell concurrent index builds to ignore us, if index qualifies */
```

**代价**：CONCURRENTLY 要等所有可能持有旧快照的事务退出，慢是正常的；但它不阻塞写入，这个取舍值得。

### 4. 每个 DDL 单独一个事务，不要整个脚本包在一个事务里

**机制**：事务越长，`xmin` 顶得越久，vacuum 与逻辑解码越受阻（`src/backend/storage/ipc/procarray.c:ComputeXidHorizons`）。

**代价**：包在一个事务里虽然原子性好，但一次失败全部回滚，而且 WAL 会在最后一次性提交。

### 5. 大表迁移分批

**机制**：`ALTER TABLE` 持 `ACCESS EXCLUSIVE` 锁（`src/backend/commands/tablecmds.c:RemoveRelations`），整表重写期间读写全被挡住。

**做法**：按主键范围切批，每批单独提交。

### 6. 试错式修改会成倍放大 WAL

**机制**：每次 DDL（包括 `DROP`）都是独立事务，每次都写一份 catalog 行变更 WAL。AI 反复改表结构，WAL 就反复翻倍。

**做法**：在影子环境验证到稳定，再上生产；不要在生产上试错。

### 7. 上线前先确认目标实例的大版本

**机制**：`ADD COLUMN ... DEFAULT` 在 PG 11 前后行为不同（见第二节的版本表）。

### 8. 给 AI 的迁移脚本加「锁表时间上限」这一条硬约束

**机制**：整表重写 + `ACCESS EXCLUSIVE` 锁 = 业务停摆。清单里前七条是「怎么做」，这一条是「不许做」—— 超过预估时长就中止并告警。

---

## 🔍 怎么验证（别靠猜）

```sql
-- 1. 看 WAL 到底涨了多少：DDL 前记下基线，DDL 后再记一次
SELECT wal_bytes, wal_records, wal_fpi FROM pg_stat_wal;

-- 2. 看归档有没有积压：archived_count 追不上 last_archived_wal 就是积压
SELECT archived_count, failed_count, last_archived_wal, last_archived_time
FROM pg_stat_archiver;

-- 3. 看复制槽的 WAL 保留状态：wal_status 出现 reserved/lost 就是危险信号
SELECT slot_name, wal_status, safe_wal_size, restart_lsn
FROM pg_replication_slots;
```

```shell
# 4. 看物理复制的三个 lag
psql -Atc "select application_name, write_lag, flush_lag, replay_lag
           from pg_stat_replication"

# 5. 看这条 DDL 到底往 WAL 里写了哪些 rmgr 的记录：
#    先用第 1 步的基线定位 LSN 区间，再用 pg_waldump 逐条看
pg_waldump -p "$PGDATA/pg_wal" -s 0/16B3C50 -e 0/16B3D80 | head -40
```

👉 **校验的关键**：第 1 步的 `wal_bytes` 差值，就是你这次 DDL 的真实 WAL 代价 —— 比任何估算都准。把它作为 AI 迁移脚本的**回归基线**：同一个脚本跑两次，差值超过阈值就告警。

第 5 步的 `pg_waldump` 是 PG 自带的命令行工具（源码 `src/bin/pg_waldump/pg_waldump.c`），不是 SQL 函数 —— 想看「这条 DDL 写了什么」，只能从 WAL 文件里 dump。

---

# 八、如果你要更深入（下一步）

我可以帮你继续做两个非常关键的点：

---

## 👉 1. pgoutput 如何发送 DDL（完整实现）

包括：

* prefix 匹配
* 转成 'D' message
* proto negotiation

---

## 👉 2. apply worker 如何执行DDL（最复杂部分）

包括：

* 事务顺序
* 幂等处理
* 错误恢复
* search_path 问题

---

# 九、小结：四条能带走的结论

1. **PG 18 的原生 DDL 在 WAL 里是 catalog 行变更**，不是「一条 DDL 记录」。SQL 文本有多长，决定不了它的 WAL 有多大。
2. **DDL 的 WAL 量由「它改了多少行」决定**：`ADD COLUMN`（PG 11+、非 volatile 默认值）几乎为 0；`CREATE INDEX` ≈ 索引大小；整表重写 ≈ 表大小。
3. **物理复制与归档是按字节受影响的**：大 WAL 量直接推高复制延迟、归档积压，以及 `wal_keep_size` 和复制槽的保留需求。
4. **长事务是真正的隐形杀手**：它会同时冻住 vacuum、逻辑解码和 WAL 回收三条链路 —— 代价远超它自己那点 WAL。

对应的行动项就是第七节那份清单。**交给 AI 生成迁移脚本时，要逐条核对机制，而不是只核对语法。**
