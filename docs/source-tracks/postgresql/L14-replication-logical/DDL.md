---
description: "逻辑复制里的 DDL 难题：PostgreSQL 原生逻辑复制只复制 DML 不复制 DDL。本文对照 PG 18 源码讲清协议为什么没有 DDL 消息、订阅端为什么必须先手工建 schema，以及 pglogical、PolarDB、openGauss 各方案怎么补这块。"
---
# DDL 同步：协议里为什么没有 DDL

本文回答一个在逻辑复制赛道上最容易被忽略的问题：DDL 到底会不会跟着复制流过去？答案是不会，而且这件事有四层源码上的原因。

数据定义语言（DDL）是SQL（结构化查询语言）的一部分，它用于定义、管理和控制数据库的结构和元素。

DDL允许数据库管理员、开发人员和其他用户创建、修改和删除数据库对象，如表、索引、视图等。

数据定义语言（DDL）是SQL的一个子集，主要用于定义和管理数据库结构，包括以下方面：

 - 表的创建：DDL允许您创建新表，指定表的列、数据类型、约束条件等。
 
 - 表的修改：您可以使用DDL来修改现有表的结构，例如添加新列、删除列、修改列的数据类型等。
 
 - 表的删除：DDL允许您删除不再需要的表，从而释放数据库资源。
 
 - 索引的创建和删除：索引是用于加快数据检索速度的数据结构，DDL可以用来创建和删除索引。
 
 - 视图的创建和删除：DDL允许您创建虚拟表，这些表是从一个或多个实际表中派生出来的。
 
 - 约束条件的定义：您可以使用DDL来定义表中的约束条件，如主键、外键、唯一约束等，以保持数据的完整性和一致性。
 
 - 模式的管理：DDL还允许您管理数据库中的模式，模式是数据库对象的逻辑容器。

以上是 DDL 的一般分类。但放在**逻辑复制**这条赛道上，DDL 有个绕不开的硬约束：**PostgreSQL 原生逻辑复制不复制 DDL**。

本文针对 PostgreSQL 18.x（源码 `REL_18_7`）讨论。结论先给：订阅端的 schema 必须由你自己保证，DDL 不会顺着复制流过去。

## 逻辑复制里的 DDL：为什么原生方案不传 DDL

### 1\. 协议层面：消息类型表里就没有 DDL

逻辑复制的 wire protocol 定义在 `src/include/replication/logicalproto.h`，全部消息类型就这 20 个：

```c
// src/include/replication/logicalproto.h:57-78
typedef enum LogicalRepMsgType
{
	LOGICAL_REP_MSG_BEGIN = 'B',
	LOGICAL_REP_MSG_COMMIT = 'C',
	LOGICAL_REP_MSG_ORIGIN = 'O',
	LOGICAL_REP_MSG_INSERT = 'I',
	LOGICAL_REP_MSG_UPDATE = 'U',
	LOGICAL_REP_MSG_DELETE = 'D',
	LOGICAL_REP_MSG_TRUNCATE = 'T',
	LOGICAL_REP_MSG_RELATION = 'R',
	LOGICAL_REP_MSG_TYPE = 'Y',
	LOGICAL_REP_MSG_MESSAGE = 'M',
	LOGICAL_REP_MSG_BEGIN_PREPARE = 'b',
	LOGICAL_REP_MSG_PREPARE = 'P',
	LOGICAL_REP_MSG_COMMIT_PREPARED = 'K',
	LOGICAL_REP_MSG_ROLLBACK_PREPARED = 'r',
	LOGICAL_REP_MSG_STREAM_START = 'S',
	LOGICAL_REP_MSG_STREAM_STOP = 'E',
	LOGICAL_REP_MSG_STREAM_COMMIT = 'c',
	LOGICAL_REP_MSG_STREAM_ABORT = 'A',
	LOGICAL_REP_MSG_STREAM_PREPARE = 'p',
} LogicalRepMsgType;
```

`INSERT` / `UPDATE` / `DELETE` / `TRUNCATE` 是数据变更，`RELATION` / `TYPE` 是关系与类型的描述信息。**没有任何一个代表「建表」「加列」「改类型」的成员。**

`LOGICAL_REP_MSG_RELATION` 常被误解成 schema 同步——它其实只是「这条 DML 属于哪张表、表长什么样」的元数据，作用域仅限这张被改的表。

openGauss 的逻辑解码协议同样如此，`src/gausskernel/storage/replication/logical/proto.cpp` 里 BEGIN 消息的写法：

```cpp
// src/gausskernel/storage/replication/logical/proto.cpp:44-55
void logicalrep_write_begin(StringInfo out, ReorderBufferTXN *txn)
{
    pq_sendbyte(out, 'B'); /* BEGIN */

    /* fixed fields */
    pq_sendint64(out, txn->final_lsn);
    pq_sendint64(out, txn->commit_time);
    pq_sendint64(out, txn->xid);
    if (t_thrd.walsender_cxt.isUseSnapshot) {
        pq_sendint64(out, txn->csn);
    }
}
```

整个 `proto.cpp` 里能 `pq_sendbyte(out, '...')` 出去的字节只有 `B C O I N U O K D R Y S` 这一串，同样没有 DDL 的位置。

### 2\. 插件层面：输出插件只有 change / truncate / message 三个回调

即使有人写一个新输出插件，框架也没给 DDL 留口子。`src/include/replication/output_plugin.h` 的回调表是定死的：

```c
// src/include/replication/output_plugin.h:218-225
	LogicalDecodeStartupCB startup_cb;
	LogicalDecodeBeginCB begin_cb;
	LogicalDecodeChangeCB change_cb;
	LogicalDecodeTruncateCB truncate_cb;
	LogicalDecodeCommitCB commit_cb;
	LogicalDecodeMessageCB message_cb;
	LogicalDecodeFilterByOriginCB filter_by_origin_cb;
	LogicalDecodeShutdownCB shutdown_cb;
```

有 `change_cb`（行级增删改）、`truncate_cb`（截断）、`message_cb`（逻辑消息），**没有 `ddl_cb`**。想传 DDL，插件作者得自己改协议、改框架，那已经不是插件了。

逻辑解码的分发入口在 `src/backend/replication/logical/decode.c`，它按 WAL 记录的 resource manager 派发：

```c
// src/backend/replication/logical/decode.c:113-122
	rmgr = GetRmgr(XLogRecGetRmid(record));

	if (rmgr.rm_decode != NULL)
		rmgr.rm_decode(ctx, &buf);
	else
	{
		/* just deal with xid, and done */
		ReorderBufferProcessXid(ctx->reorder, XLogRecGetXid(record),
								buf.origptr);
	}
```

只有 `RM_HEAP_ID` / `RM_HEAP2_ID` / `RM_XACT_ID` / `RM_XLOG_ID` / `RM_STANDBY_ID` / `RM_LOGICALMSG_ID` 这几个 rmgr 实现了 `rm_decode`。**DDL 在 WAL 里不是独立记录类型**，它是往 `pg_class`、`pg_attribute` 这些系统目录里写行。

### 3\. 目录层面：DDL 的痕迹落在系统目录上，而系统目录不可发布

`CREATE TABLE` 在 WAL 里表现为：向 `pg_class` 插一行、向 `pg_attribute` 插若干行、一条事务提交记录，外加一条 catalog invalidation。

解码器确实会看到这些 heap insert，但发布环节会把它们挡掉。`is_publishable_class()`（`src/backend/catalog/pg_publication.c:134`）：

```c
// src/backend/catalog/pg_publication.c:134-142
static bool
is_publishable_class(Oid relid, Form_pg_class reltuple)
{
	return (reltuple->relkind == RELKIND_RELATION ||
			reltuple->relkind == RELKIND_PARTITIONED_TABLE) &&
		!IsCatalogRelationOid(relid) &&
		reltuple->relpersistence == RELPERSISTENCE_PERMANENT &&
		relid >= FirstNormalObjectId;
}
```

`!IsCatalogRelationOid(relid)` 这一条把系统目录整个排除在外。`pgoutput_change()` 在入口处就调用 `is_publishable_relation()` 一票否决（`src/backend/replication/pgoutput/pgoutput.c:1496`）。

于是链条闭合了：**DDL → 写系统目录 → 系统目录不可发布 → 订阅端永远看不到**。这不是没实现，是设计上就不打算通过逻辑复制传 DDL。

### 4\. 订阅端：本地表必须先存在，而且按名字找

即便前面都过了，订阅端还有一道硬门槛。apply worker 拿到一条 DML 后，要用**远端的名字**去开本地表：

```c
// src/backend/replication/logical/relation.c:414-428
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
		entry->localreloid = relid;

		/* Check that the relation can be replicated into. */
		CheckSubscriptionTargetRel(entry->localreloid,
								   remoterel->nspname, remoterel->relname);
```

注意是 `makeRangeVar(remoterel->nspname, remoterel->relname, -1)`——**按 schema 名 + 表名**去本地找，不按 OID 找。跨库场景下 OID 本来就对不上，按名字找是唯一可行的办法。

找不到就报 `logical replication target relation "public.t1" does not exist`，整条复制流卡住。这就是「订阅端必须先建好 schema」最直接的证据。

### 5\. 顺带一提：`pg_logical_emit_message` 在原生订阅端是死的

很多人第一反应是「那我用 `pg_logical_emit_message()` 把 DDL 文本塞进 WAL 里传过去」。这条路在原生逻辑复制上走不通。

apply worker 收到 `LOGICAL_REP_MSG_MESSAGE` 时的处理是：

```c
// src/backend/replication/logical/worker.c:3457-3464
		case LOGICAL_REP_MSG_MESSAGE:

			/*
			 * Logical replication does not use generic logical messages yet.
			 * Although, it could be used by other applications that use this
			 * output plugin.
			 */
			break;
```

直接 `break`，什么都不做。逻辑消息对 `pg_logical_slot_get_changes()` 这类消费者（Debezium、PolarDB 的解码器）是有用的，对原生 apply worker 没用。

## 社区与下游方案怎么补上这块

既然原生方案不做，就得靠外围补。常见的有三条路。

### pglogical：换掉整个输出插件

pglogical 不复用 `pgoutput`，而是自带一套输出插件与订阅端实现，把 DDL 作为独立消息类型加进自己的协议。

代价是两端都得装 pglogical 扩展（发布端 `pglogical.create_node()`，订阅端 `pglogical.create_subscription()`），不能再用原生 `CREATE PUBLICATION` / `CREATE SUBSCRIPTION`。

好处是 DDL 会跟着复制流走，且能保证 DDL 与 DML 的先后顺序。坑在于版本必须严格对齐，且和原生订阅不能混用。

### PolarDB：在解码层加 DDL 解码

PolarDB 的思路是扩展逻辑解码本身——在解码器里识别 DDL 并额外产出 DDL 事件，而不是改复制协议。

这条路的好处是**下游消费者（通常是同步工具）不用改协议**，坏处是它绑死在 PolarDB 自己的内核分支上，PG 社区版本没有对应能力。

### openGauss：DDL replay 框架

openGauss 走的是另一条路：把 DDL 的「回放」做成独立框架——先从主库把 DDL 记下来，再在订阅端按序回放。

这类方案的共同难点是**顺序**：主库先 `ALTER TABLE ADD COLUMN` 再 `INSERT`，订阅端必须先加列再插数据，否则 apply 报列不存在。

openGauss 核心的逻辑解码协议（前面那个 `proto.cpp`）同样没有 DDL 消息，说明 DDL replay 是叠在协议之外的独立层，而不是改了协议本身。

## 运维实践：订阅端先手工建 schema

原生方案下唯一稳妥的做法，是把 DDL 当成一条独立的变更流程来管。

### 步骤一：发布端建表，照抄一份到订阅端

```sql
-- 发布端
CREATE TABLE public.orders (
    id      bigserial PRIMARY KEY,
    amount numeric(12,2) NOT NULL,
    note   text
);
```

```sql
-- 订阅端：手工建一张结构完全一致的表
CREATE TABLE public.orders (
    id      bigserial PRIMARY KEY,
    amount numeric(12,2) NOT NULL,
    note   text
);
```

关键是**列顺序、类型精度、NULL 约束都要一致**。订阅端多一列少一列，apply worker 建的 attrmap 就会对不上。

### 步骤二：建发布与订阅

```sql
-- 发布端
CREATE PUBLICATION orders_pub FOR TABLE public.orders;
```

```sql
-- 订阅端（表已存在）
CREATE SUBSCRIPTION orders_sub
  CONNECTION 'host=primary port=5432 dbname=app user=repl'
  PUBLICATION orders_pub
  WITH (copy_data = true);
```

`copy_data = true` 会做一次初始全量拷贝。它要求本地表已经存在——`src/backend/commands/subscriptioncmds.c:216` 处解析这个选项，默认值同样是 `true`（`src/backend/commands/subscriptioncmds.c:148`）。

如果订阅端表已经有数据、只想接增量，把 `copy_data` 关掉：`WITH (copy_data = false)`。

### 步骤三：加列时的顺序

生产上加列最常见。**先在订阅端加列，再在发布端加列**：

```sql
-- 订阅端先执行
ALTER TABLE public.orders ADD COLUMN note text;
-- 发布端再执行
ALTER TABLE public.orders ADD COLUMN note text;
```

反过来的话，发布端已经在写 `note` 列了，订阅端 apply 时会直接报错停下。

### 步骤四：校验

看订阅端有没有正常 apply：

```sql
-- 订阅端
SELECT subname, subenabled, subslotname FROM pg_subscription;
```

看复制位置差多少：

```sql
-- 发布端
SELECT application_name, state, sent_lsn, replay_lsn FROM pg_stat_replication;
```

看订阅端 apply 报了什么错：

```sql
-- 订阅端
SELECT * FROM pg_stat_subscription;
SELECT * FROM pg_stat_subscription_stats;
```

`pg_stat_subscription` 里的 `latest_end_lsn` 和 `pg_stat_replication` 里的 `replay_lsn` 对不上，就说明 apply 卡住了。

## DDL 分类速查：每类 DDL 在复制里的含义

下面按前面的分类逐个给出 SQL 写法，并标注它在逻辑复制里的表现。

### 表的创建

```sql
CREATE TABLE public.t1 (
    id    integer NOT NULL,
    label text
);
```

**复制含义**：不会复制。订阅端必须手工建同名表，否则 apply 报 `logical replication target relation "public.t1" does not exist`。

### 表的修改

#### 添加列

```sql
ALTER TABLE public.t1 ADD COLUMN created_at timestamptz DEFAULT now();
```

**复制含义**：不会复制。新列在发布端有默认值、在订阅端没有时，两边行为会分叉。要么两边都手工加，要么用 pglogical 这类带 DDL 的方案。

#### 修改列

```sql
ALTER TABLE public.t1 ALTER COLUMN label TYPE varchar(200);
```

**复制含义**：不会复制。类型不一致时 apply worker 会在做类型转换时报错。

#### 删除列

```sql
ALTER TABLE public.t1 DROP COLUMN note;
```

**复制含义**：不会复制。删列在发布端先做、订阅端后做，中间的 DML 会因为列数不匹配而报错。

### 表的删除

```sql
DROP TABLE public.t1;
```

**复制含义**：不会复制。发布端删表后，订阅端如果还在收这张表的 DML，`logicalrep_rel_open()` 会因为本地找不到表而报错。

### 索引的创建和删除

#### 创建索引

```sql
CREATE INDEX idx_t1_label ON public.t1 (label);
```

**复制含义**：不会复制，但通常无影响——索引只是查询加速，订阅端自己建一份即可。

#### 删除索引

```sql
DROP INDEX public.idx_t1_label;
```

**复制含义**：不会复制，也通常无影响。

### 视图的创建和删除

#### 创建视图

```sql
CREATE VIEW public.v1 AS SELECT id, label FROM public.t1;
```

**复制含义**：不会复制。视图不参与发布（`is_publishable_class()` 要求 `relkind` 是普通表或分区表），但订阅端如果要提供等价视图，得自己建。

#### 删除视图

```sql
DROP VIEW public.v1;
```

**复制含义**：不会复制。

### 约束条件的定义

#### 主键约束

```sql
ALTER TABLE public.t1 ADD CONSTRAINT t1_pkey PRIMARY KEY (id);
```

**复制含义**：约束本身不复制，但它会影响 DML 的复制效果。发布端有主键、订阅端没有时，UPDATE / DELETE 的旧行定位方式不同，可能导致 apply 报错或行为不一致。两边保持一致。

#### 外键约束

```sql
ALTER TABLE public.t1
  ADD CONSTRAINT t1_ord_fk FOREIGN KEY (order_id) REFERENCES public.orders(id);
```

**复制含义**：不复制。订阅端如果没有同样的外键，脏数据不会被拦；如果有，DML 的应用顺序可能触发约束冲突（先插子表还是先插父表）。

#### 唯一约束

```sql
ALTER TABLE public.t1 ADD CONSTRAINT t1_label_uniq UNIQUE (label);
```

**复制含义**：不复制。唯一约束直接决定 UPDATE 能不能成功，两边不一致就会出现「发布端成功、订阅端失败」的分裂。

#### 检查约束

```sql
ALTER TABLE public.t1
  ADD CONSTRAINT t1_amount_chk CHECK (amount >= 0);
```

**复制含义**：不复制。检查约束在订阅端可能把本来合法的 DML 拒掉。

### 模式管理

#### 创建模式

```sql
CREATE SCHEMA app;
```

**复制含义**：不会复制。订阅端必须先有同名 schema，否则 apply worker 按名字开表时会失败。

#### 修改模式

```sql
ALTER SCHEMA app RENAME TO app_old;
```

**复制含义**：不会复制，而且这个操作很危险——改名后发布端和订阅端的表名对不上，apply 直接停。

#### 删除模式

```sql
DROP SCHEMA app CASCADE;
```

**复制含义**：不会复制，等价于订阅端把相关表全删了，之后所有 DML 都会失败。

### DDL与DML的区别

- DML（data manipulation language）是对数据内容进行操作的语言，它的最小操作单位是行；

- DDL（data definition language）是对数据对象和对象属性进行操作的语言，它的操作会改变表结构，表类型等等数据属性，但是不会改变数据内容。

放到逻辑复制里，这两者的差别变成了一个工程问题：**DML 有复制流，DDL 没有**。于是所有涉及 DDL 的流程都得外挂一条「手工同步 schema」的通道。

## 取舍与代价

| 方案 | DDL 是否复制 | 代价 | 适用场景 |
| --- | --- | --- | --- |
| 原生逻辑复制 | 否 | 需要自己管 schema 同步 | DDL 极少、schema 稳定的库 |
| pglogical | 是 | 两端都得装扩展，不能混用原生订阅 | 需要 DDL 自动跟随 |
| PolarDB DDL 解码 | 是 | 绑定 PolarDB 内核 | 已在用 PolarDB 的场景 |
| openGauss DDL replay | 是 | 独立框架，要管 DDL/DML 顺序 | 已在用 openGauss 的场景 |
| 逻辑复制 + 手工 DDL | 否 | 流程繁琐，但可控、可审计 | 变更频率低、合规要求高 |

**取舍**：原生逻辑复制 + 手工 DDL 的最大优势是「没有隐藏行为」——复制流里只有 DML，出问题时的排查路径很短。代价是每次改表都要走两遍。

带 DDL 的方案省事，但把 DDL 的执行从「人看得见的 SQL」变成了「复制流里的一条消息」，出错时的排查成本反而更高。

## 坑与校验清单

1. **以为 `CREATE SUBSCRIPTION` 会把表建出来**。不会。`CREATE SUBSCRIPTION` 只建 publication 的映射和复制槽，不会把发布端的 schema 搬到订阅端。
2. **以为 `RELATION` 消息会同步表结构**。不会。它只描述「当前这条 DML 属于哪张表」，不承担 schema 同步职责。
3. **先在发布端加列、再在订阅端加列**。中间窗口里发布端已经在写新列，订阅端 apply 会报错。顺序要反过来。
4. **两边列顺序不一致**。attrmap 是按列序号建的，顺序不一致会静默写错列——这是最难查的一类问题。
5. **以为 `pg_logical_emit_message()` 能传 DDL**。原生订阅端收到 `LOGICAL_REP_MSG_MESSAGE` 直接忽略，源码注释写得很清楚。
6. **视图、索引、约束不在发布范围内**。`is_publishable_class()` 只认普通表和分区表，订阅端想要等价对象得自己建。
7. **两边约束不一致**。唯一约束、外键、检查约束直接决定 DML 能不能落库，不一致会出现「一边成功一边失败」。
8. **验证要落到 LSN 上**。光看 `pg_stat_subscription` 的 `latest_end_lsn` 不够，要和发布端 `pg_stat_replication` 的 `replay_lsn` 对比，确认复制流在推进。

## 小结

原生逻辑复制不传 DDL，不是没做，而是四层设计共同决定的：协议消息类型表里没有 DDL、输出插件回调表里没有 DDL 钩子、DDL 的 WAL 痕迹落在不可发布的系统目录上、订阅端按名字找本地表。

结论落到运维上就一句话：**订阅端的 schema 由你自己负责**。建表、加列、改类型、删表、schema 改名，全部要在两边各做一次，顺序是订阅端先行。

需要自动化的话，pglogical、PolarDB 的 DDL 解码、openGauss 的 DDL replay 框架各有各的适用边界，选型时先确认三件事：两端版本是否必须对齐、DDL 与 DML 的顺序由谁保证、失败时能不能查到足够的信息。

# reference

 1. https://cloud.tencent.com/developer/article/2339378
 2. https://developer.aliyun.com/article/533987

延伸阅读（本仓库同合集）：

- [ddl同步架构](ddl同步架构.md)
- [pg15逻辑复制支持DDL](pg15逻辑复制支持DDL.md)
- [逻辑解码支持DDL](逻辑解码支持DDL/index.md)
- [postgresql-logical-replication-end-to-end](postgresql-logical-replication-end-to-end/index.md)
- [postgresql-logical-replication-catalog-visibility](postgresql-logical-replication-catalog-visibility/index.md)
