---
description: "黎哥， 目前apply的流程基本跑通了。但是在做的过程中发现使用新增系统表这种方式总感觉比较奇怪，侵入性修改很严重。 然后后面我又查了下资料和社区的讨论，发现社区之前就预留了写逻辑日志的接口LogLogicalMessage，可以直接利用LogLogicalMessage来写入自定义的wal日志，…"
---
# DDL 同步：从系统表到逻辑消息

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。apply 流程跑通后复盘 DDL 载体：新增系统表为什么侵入性重、社区预留的 LogLogicalMessage 接口怎么用、社区结构化 DDL 讨论走到了哪一步 | 2026-07-03 |
| growdu | 2026-12-24 复查重写至深稿基准：三条候选通路逐条对 REL_18_7 源码取证（RelationIsLogicallyLogged 与 IsCatalogRelationOid 的 OID 区间判定、heapam 的 NEW_CID 写入、DecodeInsert 的无元组闸门、user_catalog_table 的真实位置），新增发布配置查询路径图、EventTrigger 捕获通路图、LogLogicalMessage 整链时序图与结尾速查表；把「树里已有的通路」与「设计要补的零件」逐段分开，私有分支符号（ddl_with_wal / ddl_with_catalog / apply_publication_sync_message_q）逐个声明搜证结果 | 2026-12-24 |

> 本文是 L14.3「DDL 同步链路」的第 5 篇。上一篇[《DDL 同步：列清单与列映射的边界》](指定列同步对逻辑复制支持DDL的影响.md)把镜头压到列级，收尾留了个问题：捕获通道本身为什么从「新增系统表」换成 LogLogicalMessage——本篇就回答它。下一篇[《DDL 同步：架构与顺序保证》](ddl同步架构.md)把捕获、编码、传输、解码、重放五道关口拼成完整架构。锚点句法 `src/...:行号` 以 REL_18_7（commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`，树内已核）为准。

黎哥，

apply 的流程基本跑通了。但在做的过程中发现使用新增系统表这种方式总感觉比较奇怪，侵入性修改很严重。

后面查了资料和社区的讨论，发现社区之前就预留了写逻辑日志的接口 LogLogicalMessage，可以直接利用它把自定义内容写进 WAL，并且天生就集成到了逻辑复制的流程里。

内网提交了两版代码，分支分别是 ddl_with_wal 和 ddl_with_catalog。按目前的实现和修改来看，写 WAL 这种方式更好一点，与 PG 更契合，侵入性修改更小。

上面这封信就是本文的全部线索。本文要回答的问题是：**DDL 到底走哪条通路进逻辑复制？** 一句话答案：新增系统表死在两道按 OID 判定的闸门上；用户表加 user_catalog_table 只买到「读得到」，发布语义全要自建；LogLogicalMessage 是树里现成的、五段俱全的直连通道。

先立证据边界。REL_18_7 树里搜不到 `pubddl`、`publish_ddl`、`LOGICAL_REP_MSG_DDL`，本系列前几篇逐个搜过；私有分支 `ddl_with_wal`、`ddl_with_catalog` 与符号 `apply_publication_sync_message_q` 只存在于内网实现。

这些符号 REL_18_7 与 openGauss 两棵树里都没有——按本系列惯例声明搜证结果。凡讲「设计怎么接」的小节都标了设计性质。

读这篇的台阶：至少跑过一次 CREATE PUBLICATION 加 CREATE SUBSCRIPTION，知道 walsender 与 apply worker 各自做什么。逻辑解码的总体框架（快照构建、reorder buffer、输出插件）在本系列主链路那几篇里铺过，本篇不再展开。

## 一、三条候选通路，先摆清楚

DDL 要进逻辑复制，可选的载体只有三类。摆在一起看，选择就不是品味问题，而是硬约束问题：

| 通路 | 载体 | 现状（REL_18_7 已核） |
| --- | --- | --- |
| A：新增系统表 | initdb 期创建、OID 钉死的新 catalog | 变更不带逻辑元组数据，发布端校验也拒收——两道闸都过不去 |
| B：用户表 + user_catalog_table | 普通用户表存 DDL 记录，reloption 开 user_catalog_table | 变更可解码、解码快照可读；发布语义、过滤、保序全要自建——pglogical 的做法 |
| C：LogLogicalMessage | 通用逻辑消息直写 WAL | 树里现成：写入、解码、入队、输出、分派五段全有实现，只差订阅端语义 |

一句话版本：通路 A 的死因在 §二逐行钉死，通路 B 是 pglogical 花一整个扩展的代价换来的活法，通路 C 对应原信那句「天生就集成到了逻辑复制的流程里」。

## 二、通路 A 为什么死：两道按 OID 判定的闸门

### 2.1 先看宏：两个「catalog 判定」管的事不一样

逻辑解码对 catalog 的处理散在两个宏里，分工完全不同（`src/include/utils/rel.h:RelationIsAccessibleInLogicalDecoding`）：

```c
/* src/include/utils/rel.h:699-725 */
/*
 * RelationIsAccessibleInLogicalDecoding
 *		True if we need to log enough information to have access via
 *		decoding snapshot.
 */
#define RelationIsAccessibleInLogicalDecoding(relation) \
	(XLogLogicalInfoActive() && \
	 RelationNeedsWAL(relation) && \
	 (IsCatalogRelation(relation) || RelationIsUsedAsCatalogTable(relation)))

/*
 * RelationIsLogicallyLogged
 *		True if we need to log enough information to extract the data from the
 *		WAL stream.
 *
 * We don't log information for unlogged tables (since they don't WAL log
 * anyway), for foreign tables (since they don't WAL log, either),
 * and for system tables (their content is hard to make sense of, and
 * it would complicate decoding slightly for little gain). Note that we *do*
 * log information for user defined catalog tables since they presumably are
 * interesting to the user...
 */
#define RelationIsLogicallyLogged(relation) \
	(XLogLogicalInfoActive() && \
	 RelationNeedsWAL(relation) && \
	 (relation)->rd_rel->relkind != RELKIND_FOREIGN_TABLE &&	\
	 !IsCatalogRelation(relation))
```

`RelationIsAccessibleInLogicalDecoding` 管的是「解码过程能不能读这张表」：命中时 heapam 会补写 NEW_CID 记录（`heapam.c:heap_insert`，§2.3），历史快照因此能做 timetravel。

`RelationIsLogicallyLogged` 管的是「变更本身带不带元组数据」。注释写得很直白：系统表的内容 hard to make sense of，干脆不记。关键差别在 catalog 那一项的符号——前者「或上它」，后者「排除它」：catalog 变更在 WAL 里有痕迹（cid 映射），没有内容。

顺带钉一个前提：这两个宏都先看 `XLogLogicalInfoActive()`——`wal_level >= WAL_LEVEL_LOGICAL` 才生效（`src/include/access/xlog.h:XLogLogicalInfoActive`）。wal_level 不够时连讨论的余地都没有。

### 2.2 catalog 是 OID 区间，不是名字

「系统表」的判定不看表名，看 OID 是不是 initdb 期钉死的（`src/backend/catalog/catalog.c:IsCatalogRelationOid`）：

```c
/* src/backend/catalog/catalog.c:120-137 */
bool
IsCatalogRelationOid(Oid relid)
{
	/*
	 * We consider a relation to be a system catalog if it has a pinned OID.
	 * This includes all the defined catalogs, their indexes, and their TOAST
	 * tables and indexes.
	 *
	 * This rule excludes the relations in information_schema, which are not
	 * integral to the system and can be treated the same as user relations.
	 * (Since it's valid to drop and recreate information_schema, any rule
	 * that did not act this way would be wrong.)
	 *
	 * This test is reliable since an OID wraparound will skip this range of
	 * OIDs; see GetNewObjectId().
	 */
	return (relid < (Oid) FirstUnpinnedObjectId);
}
```

这条判定对通路 A 是两头堵。initdb 之后新建的表，OID 从 FirstUnpinnedObjectId 之后分配，永远进不了 catalog 区间——「新增系统表」造出来的其实是一张普通用户表。

反过来，真想把新表钉进 pinned 区间，得改 bootstrap 进程、动 initdb 的 catalog 定义，这正是原信「侵入性修改很严重」的出处。而且真钉进去了，2.1 节的两道宏立刻把它过滤干净。

### 2.3 写入侧与解码侧各有一道闸

catalog 变更写 WAL 时只补 cid 映射，不带行数据（`src/backend/access/heap/heapam.c:heap_insert`）：

```c
/* src/backend/access/heap/heapam.c:2181-2186 */
		/*
		 * If this is a catalog, we need to transmit combo CIDs to properly
		 * decode, so log that as well.
		 */
		if (RelationIsAccessibleInLogicalDecoding(relation))
			log_heap_new_cid(relation, heaptup);
```

正常插入要带元组数据，条件在 `heapam.c:heap_insert`——`RelationIsLogicallyLogged` 为真才置 `XLH_INSERT_CONTAINS_NEW_TUPLE`，catalog 表走不进这个分支。

解码侧拿到 INSERT 记录，第一件事就是查这个标志（`src/backend/replication/logical/decode.c:DecodeInsert`）：

```c
/* src/backend/replication/logical/decode.c:913-918 */
	/*
	 * Ignore insert records without new tuples (this does happen when
	 * raw_heap_insert marks the TOAST record as HEAP_INSERT_NO_LOGICAL).
	 */
	if (!(xlrec->flags & XLH_INSERT_CONTAINS_NEW_TUPLE))
		return;
```

两道闸是配套的：写入侧不置标志，解码侧见不到标志就丢弃。「把 DDL 存进新增系统表」解码器什么也收不到——不是被谁刻意拦下，是 WAL 里根本没有可解的内容。

### 2.4 user_catalog_table 到底开了什么

原信开头第二条笔记说 pglogical 用的是用户表加 `user_catalog_table=true`。这个 reloption 的实现只有一处宏（`src/include/utils/rel.h:RelationIsUsedAsCatalogTable`）：

```c
/* src/include/utils/rel.h:392-401 */
/*
 * RelationIsUsedAsCatalogTable
 *		Returns whether the relation should be treated as a catalog table
 *		from the pov of logical decoding.  Note multiple eval of argument!
 */
#define RelationIsUsedAsCatalogTable(relation)	\
	((relation)->rd_options && \
	 ((relation)->rd_rel->relkind == RELKIND_RELATION || \
	  (relation)->rd_rel->relkind == RELKIND_MATVIEW) ? \
	 ((StdRdOptions *) (relation)->rd_options)->user_catalog_table : false)
```

它只出现在 2.1 节第一个宏里（`rel.h:RelationIsAccessibleInLogicalDecoding`），作用是把用户表临时当成「解码快照可读」的表。换句话说，user_catalog_table 买到的是 timetravel——解码过程中能用历史快照查询这张表的内容，pglogical 解码时查自己的复制集配置靠的就是这个。

它买不到的是发布语义。用户表本身不受 2.2 节的 OID 过滤，变更默认带元组数据；但把这张表当 DDL 载体，捕获、解析、过滤、保序全要自己实现。这就是通路 B 要付的工程代价，也是原信觉得「奇怪」的另一半原因——不是改不动内核，是要在内核外重造一条 DDL 的处理链。

三类表在两道宏下的行为收进一张表：

| 表类型 | AccessibleInLogicalDecoding | LogicallyLogged | 变更可解码 | 快照可读 |
| --- | --- | --- | --- | --- |
| 真 catalog（pinned OID） | 是 | 否 | 否（无元组） | 是（timetravel） |
| 用户表 + user_catalog_table | 是 | 是 | 是 | 是（timetravel） |
| 普通用户表 | 否 | 是 | 是 | 否 |

中间一行与最后一行的差别只有「快照可读」一列。通路 B 与 pglogical 的差距就在这一列：不 timetravel，解码中途就读不到自己的配置表。

## 三、系统表视角：发布配置存在哪、怎么查

排查 DDL 复制问题的第一步往往不是看代码，是查系统表：这张发布到底圈了哪些表、哪些列。查询的通路如下：

```mermaid
flowchart TB
    Q["排查：这张发布发什么"] --> V1["pg_publication_tables 视图<br/>system_views.sql:381"]
    Q --> V2["pg_publication_rel 原始行<br/>pg_publication_rel.h:29"]
    V1 --> F1["pg_get_publication_tables()<br/>LATERAL 展开每个发布"]
    F1 --> F2["is_publishable_class()<br/>pg_publication.c:134"]
    F2 --> R1["relkind + OID 区间 + 持久性"]
    V2 --> R2["prattrs 列清单（int2vector）"]
    R1 --> O1["结论：catalog 表发不出去"]
    R2 --> O2["结论：列清单与行过滤分开存"]
```

这张图里每一层都是观测点。先把可发布性的判定钉住（`src/backend/catalog/pg_publication.c:is_publishable_class`）：

```c
/* src/backend/catalog/pg_publication.c:134-142 */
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

四条判据里两条是 OID 区间：`IsCatalogRelationOid` 排除 pinned 段，`relid >= FirstNormalObjectId` 排除保留段。通路 A 想借发布这条路，一样被掐在这里。

列清单不存发布主表，存关联表（`src/include/catalog/pg_publication_rel.h:CATALOG`）：

```c
/* src/include/catalog/pg_publication_rel.h:29-38 */
CATALOG(pg_publication_rel,6106,PublicationRelRelationId)
{
	Oid			oid;			/* oid */
	Oid			prpubid BKI_LOOKUP(pg_publication); /* Oid of the publication */
	Oid			prrelid BKI_LOOKUP(pg_class);	/* Oid of the relation */

#ifdef	CATALOG_VARLEN			/* variable-length fields start here */
	pg_node_tree prqual;		/* qualifications */
	int2vector	prattrs;		/* columns to replicate */
#endif
```

`prattrs` 是上一篇的主角：指定列同步的 attnum 数组。`prqual` 是行过滤表达式。DDL 复制上线之后，列清单是发布端唯一会随 ALTER TABLE 自动变化的配置——观测它就是观测「DDL 改了什么」。

视图层把两张表拼成对外口径（`src/backend/catalog/system_views.sql`）：

```sql
# src/backend/catalog/system_views.sql:381-395
CREATE VIEW pg_publication_tables AS
    SELECT
        P.pubname AS pubname,
        N.nspname AS schemaname,
        C.relname AS tablename,
        ( SELECT array_agg(a.attname ORDER BY a.attnum)
          FROM pg_attribute a
          WHERE a.attrelid = GPT.relid AND
                a.attnum = ANY(GPT.attrs)
        ) AS attnames,
        pg_get_expr(GPT.qual, GPT.relid) AS rowfilter
    FROM pg_publication P,
         LATERAL pg_get_publication_tables(P.pubname) GPT,
         pg_class C JOIN pg_namespace N ON (N.oid = C.relnamespace)
    WHERE C.oid = GPT.relid;
```

注意列名是经 `pg_attribute` 反查的，视图输出的是「当时」的列名。DDL 到了订阅端但发布端列名已改的窗口期里，同一张视图两端查出的结果可以不一致——排查列问题时的常见坑。

服务端实际圈表不走视图，走 `GetPublicationRelations()`（`src/backend/catalog/pg_publication.c:GetPublicationRelations`）扫 `pg_publication_rel` 的索引。

每个命中行再经 `GetPubPartitionOptionRelations()` 补齐分区子表并排序去重。schema 级发布另有 `GetPublicationSchemas()`（`pg_publication.c:GetPublicationSchemas`）与 `pg_publication_schema` 目录。

排查用的查询收在一处，都是现成命令：

```sql
-- 表级清单与列清单（prattrs 是 attnum 数组）
SELECT (SELECT pubname FROM pg_publication WHERE oid=prpubid) AS pubname, prrelid::regclass, prattrs, prqual
FROM pg_publication_rel;

-- 对外口径：视图直接给列名
SELECT * FROM pg_publication_tables WHERE pubname = 'ddl_pub';

-- 可发布性判定（SQL 版的 is_publishable_class）
SELECT pg_relation_is_publishable('t'::regclass);
```

## 四、DDL 事件的捕获通路：EventTrigger 三段式

通路 C 只解决「怎么送出去」，解决不了「从哪抓」。抓 DDL 的现成机制是 event trigger，执行位置在 ProcessUtility 最外层：

```mermaid
flowchart LR
    P["ProcessUtility<br/>utility.c:1116"] --> S["ddl_command_start<br/>event_trigger.c:725"]
    S --> E["执行 DDL 本体"]
    E --> C["收集 CollectedCommand<br/>commandList 累积:1723"]
    E --> N["ALTER TABLE 子命令<br/>AlterTableStart:1761"]
    N --> C
    C --> D["ddl_command_end<br/>event_trigger.c:776"]
    D --> F["pg_event_trigger_ddl_commands()<br/>event_trigger.c:2075"]
    F --> G["设计：deparse 后发射"]
```

入口藏在 standard_ProcessUtility 的开头：`needCleanup = isCompleteQuery && EventTriggerBeginCompleteQuery()`（`src/backend/tcop/utility.c:standard_ProcessUtility`）——子命令不算完整查询，event trigger 只在完整查询边界上工作。

随后在 PG_TRY 里 `if (isCompleteQuery) EventTriggerDDLCommandStart(parsetree)`（`utility.c:ProcessUtilitySlow`），收集状态装在 TRY 块里，出错也能拆掉。`EventTriggerQueryState` 是 commandList 的起点。

ddl_command_start 阶段只决定「有哪些触发器要跑」，真正把命令记下来的是执行后的收集动作（`src/backend/commands/event_trigger.c:EventTriggerDDLCommandStart`）：

```c
/* src/backend/commands/event_trigger.c:751-770 */
	runlist = EventTriggerCommonSetup(parsetree,
									  EVT_DDLCommandStart,
									  "ddl_command_start",
									  &trigdata, false);
	if (runlist == NIL)
		return;

	/* Run the triggers. */
	EventTriggerInvoke(runlist, &trigdata);

	/* Cleanup. */
	list_free(runlist);

	/*
	 * Make sure anything the event triggers did will be visible to the main
	 * command.
	 */
	CommandCounterIncrement();
}
```

这段是 EventTriggerDDLCommandStart 的后半；前半在 `event_trigger.c:EventTriggerDDLCommandStart`，单用户模式或 `event_triggers=off` 时直接返回。触发器跑完还垫了一次 CommandCounterIncrement——触发器自己改的 catalog 要对主命令可见。

收集动作是逐条登记（`src/backend/commands/event_trigger.c:EventTriggerCollectSimpleCommand`）：

```c
/* src/backend/commands/event_trigger.c:1722-1750 */
void
EventTriggerCollectSimpleCommand(ObjectAddress address,
								 ObjectAddress secondaryObject,
								 Node *parsetree)
{
	MemoryContext oldcxt;
	CollectedCommand *command;

	/* ignore if event trigger context not set, or collection disabled */
	if (!currentEventTriggerState ||
		currentEventTriggerState->commandCollectionInhibited)
		return;

	oldcxt = MemoryContextSwitchTo(currentEventTriggerState->cxt);

	command = palloc(sizeof(CollectedCommand));

	command->type = SCT_Simple;
	command->in_extension = creating_extension;

	command->d.simple.address = address;
	command->d.simple.secondaryObject = secondaryObject;
	command->parsetree = copyObject(parsetree);

	currentEventTriggerState->commandList = lappend(currentEventTriggerState->commandList,
													command);

	MemoryContextSwitchTo(oldcxt);
}
```

`CollectedCommand` 里同时存了 ObjectAddress 和原始 parse tree——地址回答「对象是谁」，语法树回答「要重放出什么」。设计要的 deparse 素材，这里已经齐了。

ALTER TABLE 是例外，不走 SimpleCommand：先 `EventTriggerAlterTableStart()`（`event_trigger.c:EventTriggerAlterTableStart`）挂起一个 `SCT_AlterTable` 容器，收尾才整体入 commandList。

中间每个子命令经 `EventTriggerCollectAlterTableSubcmd()`（`event_trigger.c:EventTriggerCollectAlterTableSubcmd`）记进 `subcmds`。结构化 DDL 方案里最值钱的 `subcommands[]` 模型，树里已经长成这个形状。

覆盖面有个先天边界：`EventTriggerSupportsObjectType()` 的 switch 里，OBJECT_DATABASE、OBJECT_TABLESPACE、OBJECT_ROLE、OBJECT_PARAMETER_ACL 四类全局对象一律返回 false。

OBJECT_EVENT_TRIGGER 也不支持——event trigger 不套 event trigger。做 DDL 复制设计时这几类要另走通道，社区材料把「event trigger 只覆盖子集」列为捕获路线的短板。

做 DDL 复制设计时这几类要另走通道——社区材料把「event trigger 只覆盖子集」列为捕获路线的短板，根子就在这个 switch。

出口是 `pg_event_trigger_ddl_commands()`（`event_trigger.c:pg_event_trigger_ddl_commands`）：只允许在事件触发器函数体内调用，把 commandList 逐条转成对象身份与命令标签输出。设计上「捕获 → 发射」的中间态就是它。

三段式到此说全：ddl_command_start 圈定触发器 → DDL 本体执行、收集器逐条登记 → ddl_command_end 消费 commandList。捕获到的对象是内存里的 CollectedCommand，离 WAL 还差一次发射。

## 五、从系统表到逻辑消息：LogLogicalMessage 一条链

原信里「天生就集成到了逻辑复制的流程里」这句话，值得用整条链验一遍。发射端（`src/backend/replication/logical/message.c:LogLogicalMessage`）：

```c
/* src/backend/replication/logical/message.c:42-72 */
XLogRecPtr
LogLogicalMessage(const char *prefix, const char *message, size_t size,
				  bool transactional, bool flush)
{
	xl_logical_message xlrec;
	XLogRecPtr	lsn;

	/*
	 * Force xid to be allocated if we're emitting a transactional message.
	 */
	if (transactional)
	{
		Assert(IsTransactionState());
		GetCurrentTransactionId();
	}

	xlrec.dbId = MyDatabaseId;
	xlrec.transactional = transactional;
	/* trailing zero is critical; see logicalmsg_desc */
	xlrec.prefix_size = strlen(prefix) + 1;
	xlrec.message_size = size;

	XLogBeginInsert();
	XLogRegisterData(&xlrec, SizeOfLogicalMessage);
	XLogRegisterData(prefix, xlrec.prefix_size);
	XLogRegisterData(message, size);

	/* allow origin filtering */
	XLogSetRecordFlags(XLOG_INCLUDE_ORIGIN);

	lsn = XLogInsert(RM_LOGICALMSG_ID, XLOG_LOGICAL_MESSAGE);
```

记录类型是专用的 RM_LOGICALMSG_ID，载荷是任意字节。设计上 DDL 的 deparse 结果从 message 参数进，prefix 当路由标签用；非事务消息可按 flush 强制落盘（`message.c:LogLogicalMessage`）。

消息头只有五个字段（`src/include/replication/message.h:xl_logical_message`）：

```c
/* src/include/replication/message.h:20-30 */
typedef struct xl_logical_message
{
	Oid			dbId;			/* database Oid emitted from */
	bool		transactional;	/* is message transactional? */
	Size		prefix_size;	/* length of prefix */
	Size		message_size;	/* size of the message */
	/* payload, including null-terminated prefix of length prefix_size */
	char		message[FLEXIBLE_ARRAY_MEMBER];
} xl_logical_message;

#define SizeOfLogicalMessage	(offsetof(xl_logical_message, message))
```

对照社区草案里的 `xl_logical_ddl_message`（dbId、relid、cmdtype、payload），树里这个通用头比它少 relid 和 cmdtype 两个字段。这就是 §七要补的设计增量——不是重造通道，是给头加字段。

SQL 出口是 `pg_logical_emit_message()`（`src/backend/replication/logical/logicalfuncs.c:pg_logical_emit_message_bytea`）：

```c
/* src/backend/replication/logical/logicalfuncs.c:364-379 */
/*
 * SQL function for writing logical decoding message into WAL.
 */
Datum
pg_logical_emit_message_bytea(PG_FUNCTION_ARGS)
{
	bool		transactional = PG_GETARG_BOOL(0);
	char	   *prefix = text_to_cstring(PG_GETARG_TEXT_PP(1));
	bytea	   *data = PG_GETARG_BYTEA_PP(2);
	bool		flush = PG_GETARG_BOOL(3);
	XLogRecPtr	lsn;

	lsn = LogLogicalMessage(prefix, VARDATA_ANY(data), VARSIZE_ANY_EXHDR(data),
							transactional, flush);
	PG_RETURN_LSN(lsn);
}
```

这条函数是设计原型期最好用的工具：不改一行内核就能验消息在下游每一站的表现。回归测试里也是这么用的（`src/bin/pg_waldump/t/001_basic.pl:pg_logical_emit_message`）。

整条链的时序收进一张图：

```mermaid
sequenceDiagram
    participant S as "发布端会话"
    participant L as "LogLogicalMessage"
    participant W as "WAL：RM_LOGICALMSG_ID"
    participant D as "walsender：logicalmsg_decode"
    participant R as "ReorderBuffer"
    participant O as "pgoutput_message"
    participant A as "apply worker"
    S->>L: 事务内发射 prefix + payload
    L->>W: XLOG_LOGICAL_MESSAGE，返回 LSN
    W->>D: 读到记录，过四道过滤
    D->>R: 入队 REORDER_BUFFER_CHANGE_MESSAGE
    R->>O: COMMIT 按 LSN 回调 message
    O->>A: 'M' 帧（messages=on 才发）
    Note over A: apply_dispatch 空 case，丢弃
```

解码端第一道闸（`src/backend/replication/logical/decode.c:logicalmsg_decode`）：

```c
/* src/backend/replication/logical/decode.c:596-613 */
	if (info != XLOG_LOGICAL_MESSAGE)
		elog(ERROR, "unexpected RM_LOGICALMSG_ID record type: %u", info);

	ReorderBufferProcessXid(ctx->reorder, XLogRecGetXid(r), buf->origptr);

	/* If we don't have snapshot, there is no point in decoding messages */
	if (SnapBuildCurrentState(builder) < SNAPBUILD_FULL_SNAPSHOT)
		return;

	message = (xl_logical_message *) XLogRecGetData(r);

	if (message->dbId != ctx->slot->data.database ||
		FilterByOrigin(ctx, origin_id))
		return;

	if (message->transactional &&
		!SnapBuildProcessChange(builder, xid, buf->origptr))
		return;
```

四道过滤依次是：记录类型、快照就绪、数据库与 origin、事务归属。注意 transactional 消息走的是 `SnapBuildProcessChange`——与 DML 变更同一条入队规则，这就是保序的来源。

入队分支按 transactional 分叉（`src/backend/replication/logical/reorderbuffer.c:ReorderBufferQueueMessage`）：

```c
/* src/backend/replication/logical/reorderbuffer.c:873-902 */
void
ReorderBufferQueueMessage(ReorderBuffer *rb, TransactionId xid,
						  Snapshot snap, XLogRecPtr lsn,
						  bool transactional, const char *prefix,
						  Size message_size, const char *message)
{
	if (transactional)
	{
		MemoryContext oldcontext;
		ReorderBufferChange *change;

		Assert(xid != InvalidTransactionId);

		/*
		 * We don't expect snapshots for transactional changes - we'll use the
		 * snapshot derived later during apply (unless the change gets
		 * skipped).
		 */
		Assert(!snap);

		oldcontext = MemoryContextSwitchTo(rb->context);

		change = ReorderBufferAllocChange(rb);
		change->action = REORDER_BUFFER_CHANGE_MESSAGE;
		change->data.msg.prefix = pstrdup(prefix);
		change->data.msg.message_size = message_size;
		change->data.msg.message = palloc(message_size);
		memcpy(change->data.msg.message, message, message_size);

		ReorderBufferQueueChange(rb, xid, lsn, change, false);
```

事务性消息进 `ReorderBufferQueueChange`，和 INSERT/UPDATE 排同一条队，回滚即随事务消失。

非事务性消息不走队，带着快照立即回调（函数头注释，`reorderbuffer.c:ReorderBufferQueueMessage`）。DDL 设计选前者——DDL 要的回滚语义与提交序，正好是这条分支自带的。

提交时按 LSN 顺序分派：ReorderBufferProcessTXN 里 `case REORDER_BUFFER_CHANGE_MESSAGE`（`reorderbuffer.c:ReorderBufferProcessTXN`）调 `ReorderBufferApplyMessage()`（`reorderbuffer.c:ReorderBufferApplyMessage`）。

change 原样递给输出插件 `pgoutput_message()`（`src/backend/replication/pgoutput/pgoutput.c:pgoutput_message`），开头是这样的：

```c
/* src/backend/replication/pgoutput/pgoutput.c:1721-1730 */
static void
pgoutput_message(LogicalDecodingContext *ctx, ReorderBufferTXN *txn,
				 XLogRecPtr message_lsn, bool transactional, const char *prefix, Size sz,
				 const char *message)
{
	PGOutputData *data = (PGOutputData *) ctx->output_plugin_private;
	TransactionId xid = InvalidTransactionId;

	if (!data->messages)
		return;
```

第一道就是 `if (!data->messages) return;`——内置输出插件默认不发消息。事务性消息在发送前还要补一条 BEGIN（`pgoutput.c:pgoutput_message`），保证订阅端看到的事务边界完整。

开关来自订阅端选项解析：parse_output_parameters 认到 `messages` 键就置 `data->messages`（`src/backend/replication/pgoutput/pgoutput.c:parse_output_parameters`）。

通路 C 从发布端到订阅端只需要一个动作：CREATE SUBSCRIPTION 时带上 `WITH (messages = on)`，REL_18_7 上这个选项是齐的。

最后一站在 apply worker，是个空 case（`src/backend/replication/logical/worker.c:apply_dispatch`）：

```c
/* src/backend/replication/logical/worker.c:3457-3464 */
		case LOGICAL_REP_MSG_MESSAGE:

			/*
			 * Logical replication does not use generic logical messages yet.
			 * Although, it could be used by other applications that use this
			 * output plugin.
			 */
			break;
```

注释说得客气：「内置逻辑复制还没有用通用逻辑消息」。对 DDL 设计而言，这个空 case 就是全部剩余工作量——把消息解出来，按 prefix 分派，接上重放执行单元。链路其它段落一句代码都不用补。

协议字节层面，pgoutput 调 `logicalrep_write_message()` 封成 `'M'` 类型帧。设计若要专用 DDL 帧而不是复用 'M'，改的就是这一层——社区草案的 `XLOG_LOGICAL_DDL_MESSAGE` 对应的就是这个位置。

用法先在会话里验一遍，transactional 参数决定走哪条分支，flush 只对非事务消息生效：

```sql
-- 事务性消息：跟事务走，回滚即消失，COMMIT 时按序到达
BEGIN;
SELECT pg_logical_emit_message(true, 'ddl_sync',
       'ALTER TABLE t ADD COLUMN c int');
ROLLBACK;  -- 订阅端什么都收不到

-- 非事务性消息：walsender 读到即发，不等提交
SELECT pg_logical_emit_message(false, 'ddl_sync', 'hello', true);
```

## 六、catalog 快照的边界：解码器眼中的世界

链路走完了，还剩最后一个问题：既然 catalog 变更在 WAL 里有 NEW_CID 痕迹，解码器为什么不能自己把 DDL「读」出来？答案在快照构建器的能力边界（`src/backend/replication/logical/snapbuild.c`）：

```c
/* src/backend/replication/logical/snapbuild.c:40-59 */
 * One complexity of doing this is that to e.g. handle mixed DDL/DML
 * transactions we need Snapshots that see intermediate versions of the
 * catalog in a transaction. During normal operation this is achieved by using
 * CommandIds/cmin/cmax. The problem with that however is that for space
 * efficiency reasons, the cmin and cmax are not included in WAL records. We
 * cannot read the cmin/cmax from the tuple itself, either, because it is
 * reset on crash recovery. Even if we could, we could not decode combocids
 * which are only tracked in the original backend's memory. To work around
 * that, heapam writes an extra WAL record (XLOG_HEAP2_NEW_CID) every time a
 * catalog row is modified, which includes the cmin and cmax of the
 * tuple. During decoding, we insert the ctid->(cmin,cmax) mappings into the
 * reorder buffer, and use them at visibility checks instead of the cmin/cmax
 * on the tuple itself. Check the reorderbuffer.c's comment above
 * ResolveCminCmaxDuringDecoding() for details.
 *
 * To facilitate all this we need our own visibility routine, as the normal
 * ones are optimized for different usecases.
 *
 * To replace the normal catalog snapshots with decoding ones use the
 * SetupHistoricSnapshot() and TeardownHistoricSnapshot() functions.
```

这段注释是「混合 DDL/DML 事务」的官方说明：解码要给事务内每一步配上正确的 catalog 可见性，靠 NEW_CID 里的 cmin/cmax 映射。能力到「看得对」为止——快照回答的是「这一步执行时 catalog 长什么样」。

回答不了的是「变了什么」。NEW_CID 只带 cid 映射，不带旧行新行；快照能查到「当时每行谁可见」，查不到「这条 ALTER 改了什么参数」。要跨端重放 DDL，语义只能自己塞进消息载荷——这正是通路 C 存在的理由。

快照构建器对 DDL 的另一处影响是保留策略。`SnapBuildCommitTxn()` 在提交时检查事务有没有 catalog 变更（`snapbuild.c:SnapBuildCommitTxn`），命中的进 committed 集合、推高 builder 的 xmax。

这条链的终点落在复制槽的 catalog_xmin 上——catalog 修改事务持有的行版本不允许被 VACUUM 掉。解码期间另一个会话正拿着大 DDL 事务时，槽位膨胀的出处就在这。

边界结论收拢成一句：catalog 快照让解码器「读得对」任何时刻的 catalog 形态；让解码器「知道 DDL 内容」的只有消息载荷。两条能力别混着设计——快照负责解释环境，消息负责搬运语义。

## 七、设计段：把三段接起来（设计性质，非实现）

本节起是设计推演，不是 REL_18_7 已有实现。前面验过的通路是树的现状，这里给的是把它们接起来的最小方案，供原信两版私有分支对表。

### 7.1 内部模型

捕获侧（event trigger）与发射侧（LogLogicalMessage）之间的内部表示，建议沿用树里已有的 CollectedCommand 形状，再补发布语义：

```
DDLRecord（设计示意：CollectedCommand 的发布语义投影）
  - dbid / xid / lsn            ← 消息头已有 dbId；xid 由事务性消息自带
  - object_class / identity     ← CollectedCommand.d.simple.address
  - command_type / tag          ← CreateCommandTag(parsetree)
  - subcommands[]               ← SCT_AlterTable 的 d.alterTable.subcmds
  - prattrs / prqual            ← 发布端列清单与行过滤（pg_publication_rel）
  - if_not_exists / cascade     ← parse tree 可取
  - original_sql                ← 仅审计用
```

关键判断：`subcommands[]` 不用发明。ALTER TABLE 的子命令收集树里已经做成 SCT_AlterTable 容器（§四），设计要做的只是把它原样装进载荷。

### 7.2 两条路线

| 路线 | 做法 | 适用 |
| --- | --- | --- |
| A：轻量版 | event trigger 收集 → 原始 SQL 编进 LogLogicalMessage → 订阅端 SPI 重放 | 同构两端、受控发布，工程量最小；私有分支 ddl_with_wal 走的这条路 |
| B：结构化版 | deparse 成规范化结构 → 消息头加 cmdtype/relid → 专用 record → 订阅端按语义执行 | 异构目标、schema mapping、按对象过滤；对应社区草案方向 |

路线 A 的致命边界上一篇踩过：原始 SQL 只能整条重放，没法只复制 `DROP TABLE table_pub, table_unpub` 里的一半。路线 B 的增量在消息头（§五的 relid/cmdtype 字段）与解码端分派。

### 7.3 社区方向与两条没走通的路

社区讨论（wiki 与邮件列表，见文末参考资料）近年收拢的方向可压缩成五步：捕获（inline 或 event trigger）→ 规范化/去解析 → 可发布性过滤 → 专用 WAL 记录 → 订阅端语义 apply。本篇验过的树内积木，正好覆盖第一、二步的底座。

另一条思路是 catalog 直接复制——把 pg_class、pg_attribute、pg_type 的变更当 DML 发。这条在 2.1 节已被宏判死：三张表都是 pinned OID，变更永远不带元组数据。

原信里 ddl_with_catalog 分支后续排查「DDL 未执行」时定位到 apply worker 的 `apply_publication_sync_message_q`，该符号只在私有分支里，REL_18_7 与 openGauss 树里都搜不到——按本系列惯例声明搜证结果。

### 7.4 设计要守的三条树内约束

1. transactional 消息随事务回滚消失（`reorderbuffer.c:ReorderBufferQueueMessage` 分支）——DDL 重放必须容忍「订阅端看不到已回滚的 DDL」；
2. `data->messages` 关着时输出插件整段跳过（`pgoutput.c:pgoutput_message`）——订阅选项是发布端的隐形依赖；
3. event trigger 不覆盖全局对象（`event_trigger.c:EventTriggerSupportsObjectType`）——`CREATE DATABASE` 这类语句在捕获层就要分流。

## 八、速查表与下一篇

排查 DDL 复制问题时，先查系统表，再对回通路环节：

| 问题 | 系统表观测点 | 通路环节 |
| --- | --- | --- |
| DDL 为什么没进逻辑流 | `pg_class` OID 是否在 pinned 区间；`pg_relation_is_publishable()` 返回 | `RelationIsLogicallyLogged`（`rel.h:RelationIsLogicallyLogged`）与 `is_publishable_class`（`pg_publication.c:is_publishable_class`） |
| 发布到底圈了哪些表和列 | `pg_publication_tables` 视图；`pg_publication_rel.prattrs` | `GetPublicationRelations`（`pg_publication.c:GetPublicationRelations`） |
| DDL 事件有没有被收集 | `pg_event_trigger` 列表；`pg_event_trigger_ddl_commands()` 输出 | `EventTriggerCollectSimpleCommand`（`event_trigger.c:EventTriggerCollectSimpleCommand`） |
| 消息有没有写进 WAL | `pg_logical_emit_message()` 返回的 LSN；`pg_waldump` 看 rmgr LOGICALMSG | `LogLogicalMessage`（`message.c:LogLogicalMessage`） |
| 消息发没发到订阅端 | 订阅参数 messages=on；walsender 日志 | `pgoutput_message`（`pgoutput.c:pgoutput_message`） |
| 订阅端收到却没反应 | apply worker 日志；`pg_stat_subscription` | `apply_dispatch` 空 case（`worker.c`） |
| 解码期间槽位膨胀 | `pg_replication_slots.catalog_xmin` | `SnapBuildCommitTxn`（`snapbuild.c:SnapBuildCommitTxn`） |
| 两端表结构对不上 | 两端各查 `pg_publication_tables` 对比 | DDL 载荷重放环节（设计，worker.c 空 case 待补） |

理解了「从系统表到逻辑消息」这条通路，下一篇把整条 DDL 复制链拼成完整架构——捕获、编码、传输、解码、重放五道关口各自落在哪段代码、DDL 与 DML 的顺序保证从哪来，看[《DDL 同步：架构与顺序保证》](ddl同步架构.md)。

## 参考资料

1. [Logical replication of DDLs — PostgreSQL wiki](https://wiki.postgresql.org/wiki/Logical_replication_of_DDLs)
2. [RE: Support logical replication of DDLs — pgsql-hackers 邮件](https://www.postgresql.org/message-id/OS0PR01MB571684CBF660D05B63B4412C94AB9%40OS0PR01MB5716.jpnprd01.prod.outlook.com)
3. [Re: Support logical replication of DDLs — pgsql-hackers 邮件](https://www.postgresql.org/message-id/CAHut%2BPv9vPbUQc0fzrKmDkKOsS_bj-hup_E%2BsLHNEX%2B6F%2BSY5Q%40mail.gmail.com)
