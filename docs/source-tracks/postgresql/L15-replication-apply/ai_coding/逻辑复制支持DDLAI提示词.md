---
description: "用 AI 辅助生成 DDL 时，提示词必须约束幂等、顺序、事务边界三条硬要求，DDL 才能正确走通逻辑复制的 DDL 通道。每条约束都锚到 PG 18 的真实机制与源码位置，附提示词模板、逐条理由和可复现的验证手段。"
---
# 逻辑复制支持DDLAI提示词

这篇回答一个很具体的问题：让 AI 写迁移 DDL 的时候，提示词里必须写清哪些约束，产出的 DDL 才能被复制系统正确消费？

不是「什么是逻辑复制」，也不是提示词合集。逻辑复制对 DDL 的要求只有三条硬约束——幂等、顺序、事务边界——每一条都落在 PostgreSQL 的具体代码路径上。把机制翻译成提示词条款，提示词才有依据，否则只是咒语。

本文针对 PostgreSQL 18.x（源码 `REL_18_7`，commit `f5c41f6`）。前半部分保留这套 DDL 通道的设计稿（publication/subscription 的 `ddl` 选项、`pg_publication_sync` 系统表、`Q` 消息），后半部分是提示词侧的约束推导与验证手段。

## 需求

逻辑复制需要支持自动同步DDL。

逻辑复制当前仅支持同步DML，为了提升用户使用体验和增强逻辑同步功能。

### publication

原来的publication用户接口：

```sql
CREATE PUBLICATION name
    [ FOR ALL TABLES
      | FOR publication_object [, ... ] ]
    [ WITH ( publication_parameter [= value] [, ... ] ) ]

where publication_object is one of:

    TABLE table_and_columns [, ... ]
    TABLES IN SCHEMA { schema_name | CURRENT_SCHEMA } [, ... ]

and table_and_columns is:

    [ ONLY ] table_name [ * ] [ ( column_name [, ... ] ) ] [ WHERE ( expression ) ]
```
需要增加ddl选项，接口变更为：

```sql
CREATE PUBLICATION name
    [ FOR ALL TABLES
      | FOR publication_object [, ... ] ]
    [ WITH ( publication_parameter [= value] [, ... ], ddl [ = value] [, ... ]) ]

where publication_object is one of:

    TABLE table_and_columns [, ... ]
    TABLES IN SCHEMA { schema_name | CURRENT_SCHEMA } [, ... ]

and table_and_columns is:

    [ ONLY ] table_name [ * ] [ ( column_name [, ... ] ) ] [ WHERE ( expression ) ]
```
其中，ddl可取的值如下：

- table
- index
- type
- function
- domain
- trigger
- view
- rule
- schema
- extension
- all

其中table 和index在for table，for table in schema，for all tables下都生效，而function、domain、trigger、view、rule、schema、extension、all只在for all tables下生效，需要在实现时进行限制。

如果publication是FOR TABLE或FOR TABLES IN SCHEMA，ddl选项只能包含table和index。如果用户指定了function等类型，应该报错。

manual则是需要用户手动执行命令同步ddl，不会自动同步。应该提供一个函数如pg_sync_ddl(ddl)来手动触发同步。

### subscription

原来的接口为：

```sql
CREATE SUBSCRIPTION subscription_name
    CONNECTION 'conninfo'
    PUBLICATION publication_name [, ...]
    [ WITH ( subscription_parameter [= value] [, ... ] ) ]
```
同样的增加ddl选项，接口变更为：

```sql
CREATE SUBSCRIPTION subscription_name
    CONNECTION 'conninfo'
    PUBLICATION publication_name [, ...]
    [ WITH ( subscription_parameter [= value] [, ... ], ddl [ = value] [, ... ] ) ]
```
ddl的取值范围与publication一致。publication用于控制发布，subscription用于控制是否订阅。

subscription在订阅时需要确定publication是否存在对应的发布，不存在需要报错。

## 设计实现

整体设计原则：

采用记录客户端ddl的query_string到新建的系统表pg_publication_sync，逻辑同步时如果开启了ddl同步，就把pg_publication_sync当作普通表使用dml同步过去。在该表中会记录ddl的原始字符串，订阅端收到后可以重新执行。

pg_publication_sync表的定义如下：

| 字段 | 类型 | 描述 |
| --- | --- | --- |
| lsn | lsn | 写入这个记录时，lsn位置，用于定时删除不需要的记录（做个函数清理pg_publication_sync表里不需要的信息: select pg_publication_sync_prune() ,由用户手动执行） |
| timestamp | timestamp | with time zone	事件上发生的时间 |
| message_type | char | 消息类型，'A' 表示新增对象、'D'表示删除对象、'Q' DDL SQL信息，其它类型按需要扩展 |
| message_data | text | 事件详细信息，根据message_type按需要定义即可 |
| namespace | text | 当前search_path |
| publication | text[] | publication列表，需要根据这个列表过滤数据 |
| ddl_type | text[] | 记录ddl的类型，订阅端需要根据这个字段对比本端的ddl类型，确认是否需要apply |
| target_table | text | 该ddl对应的table，如果是非table类的ddl，为null，主要是根据target table来确定该行记录是否需要发布 |
| message_extra | json | 事件的额外信息，json格式，必选字段：版本、语法模式。其它可选参数按需添加：如一些特殊参数、大小写敏感等 |

### 提取ddl

可以完全参照log_statement=dll的实现（详见：check_log_statement），parseTree里会记录stmt对应的SQL文本，在query_string里的位置：standard_ProcessUtility的入参pstmt、queryString，得到DDL的原始SQL。

### 发布DDL

在standard_ProcessUtility中isCompleteQuery设置为true后发布DDL。即往pg_publication_sync中新增表。

1. 发布ddl消息message_type=‘Q’

```json
{
    "message_type": "Q",
    "namespace": "[mynsp,public,pg_catalog]",   --当前环境namespace
    "publication": "[pub1,pub2]",   --满足上面规则的publicaton
    "message_data": "CREATE TABLE t1(id int) ", --原始SQL
    "message_extra": "版本、语法模式、关键参数",   --apply时使用的必要的额外信息，json格式，按需添加
}

```
2.发步同步消息（message_type=‘A/D’）

```json
{
    "message_type": "A",     --A表示新增，D表示删除（只有这种情况需要message_type='D'的消息）
    "publication": "[pub1,pub2]",  --被添加或者删除的pg_publication_rel.prpubid，且publication.ddl里有table类型
    "message_data": " {schema='nsp', table_name='tbl'} "  --新增的表对象，可以用json格式
}

```
pg_publication_sync需要跟随DML发布。

所有ddl都需要发布Q消息，A/D消息是用于发布变更，A消息细节可以参考：AlterSubscription_refresh,D消息可以参考AlterSubscription_refresh。

### 如何解码

发布端在发送数据时，需要解析wal日志，在读取到pg_publication_sync表数据时，需要把pg_publication_sync的行数据取出来，并进行过滤匹配。
以普通表的方式发送到订阅端。
需要注意的是，发布端在解码时会把系统表排除，需要根据pg_publication_sync的oid把这个表在解码流程中放行。

### 如何apply

订阅端在收到pg_publication_sync表的数据时需要进行特殊处理，识别到ddl消息后，将message_data提取出来执行。

订阅端直接复用DML的apply woker，然后按顺序解析执行就行，需要注意的是table sync worker不能处理DDL消息。

订阅端通过解析表名是pg_publication_sync来识别ddl同步，当发现是这张表时，就需要执行ddl同步逻辑。

## 让 AI 产出「能被复制系统正确消费」的 DDL

设计稿里的 `Q` 消息把 DDL 的**原始 SQL 文本**送到订阅端，订阅端再把它当普通语句执行一遍。这条链路对 DDL 文本有硬性要求，要求来自消费端的机制，不是风格偏好。

### 约束从哪来：三条硬要求

#### 幂等：订阅端的对象可能已经存在

重放的前提是「同一条 DDL 可能被执行不止一次」。表同步阶段（`LogicalRepSyncTableStart`，`src/backend/replication/logical/tablesync.c:LogicalRepSyncTableStart`）已经在订阅端建好目标表，apply worker 只负责增量；DDL 通道失败重试时，订阅端可能已经执行了一半。

PG 18 里三种「幂等写法」的语义完全不同：

| 写法 | PG 18 的实际行为 | 后果 |
| --- | --- | --- |
| `CREATE TABLE IF NOT EXISTS` | 整条语句被丢弃 | 不报错，但两边 schema 可能不一致 |
| `DROP TABLE IF EXISTS` + `CREATE TABLE` | 重建 | 幂等，但订阅端数据没了 |
| 先探测存在性再决定 | 幂等且可控 | 提示词必须显式要求 |

`CREATE TABLE IF NOT EXISTS` 的关键在 `src/backend/parser/parse_utilcmd.c:transformCreateStmt`：

```c
// src/backend/parser/parse_utilcmd.c:196-211
	if (stmt->if_not_exists && OidIsValid(existing_relid))
	{
		/*
		 * If we are in an extension script, insist that the pre-existing
		 * object be a member of the extension, to avoid security risks.
		 */
		ObjectAddress address;

		ObjectAddressSet(address, RelationRelationId, existing_relid);
		checkMembershipInCurrentExtension(&address);

		/* OK to skip */
		ereport(NOTICE,
				(errcode(ERRCODE_DUPLICATE_TABLE),
				 errmsg("relation \"%s\" already exists, skipping",
						stmt->relation->relname)));
```

注意最后的 `return NIL`——整条 CREATE 语句变成了空操作，而不是「按 IF NOT EXISTS 语义补齐缺失部分」。所以「加 IF NOT EXISTS 就幂等了」只对了一半：它保证的是**不报错**，不是**结果一致**。

另外两条的机制一样：`DROP TABLE IF EXISTS` 走 `src/backend/commands/tablecmds.c:AlterTableNamespace`，对象不存在时发一条 NOTICE 就返回。

`ALTER TABLE ... ADD COLUMN IF NOT EXISTS` 走 `src/backend/commands/tablecmds.c:check_for_column_name_collision`，列已存在时同样只是跳过。三者都只保证「不报错」。

提示词因此要写的是「幂等策略三选一并显式声明」，而不是「所有 DDL 加 IF NOT EXISTS」。

#### 顺序：依赖由 WAL 记录顺序和提交顺序决定

DDL 与 DML 的相对顺序不由语句文本决定，由 WAL 决定。发布端在 `ReorderBufferProcessTXN`（`src/backend/replication/logical/reorderbuffer.c:ReorderBufferProcessTXN`）里按 WAL 记录顺序遍历一个事务内的 change：

```c
// src/backend/replication/logical/reorderbuffer.c:2269-2270
		ReorderBufferIterTXNInit(rb, txn, &iterstate);
		while ((change = ReorderBufferIterTXNNext(rb, iterstate)) != NULL)
```

跨事务则由提交顺序决定：`ReorderBufferCommit`（`src/backend/replication/logical/reorderbuffer.c:ReorderBufferCommit`）要等提交记录到了才把整个事务 replay 出去。

两条推论：

- 依赖关系写在**不同事务**里，顺序只能靠提交顺序保证；中间任何一步失败，订阅端停在半截状态，而发布端已经继续往下走了。
- 依赖关系写在**同一个事务**里，发布端是一个事务，订阅端也是一个事务，要么全成功要么全回滚。

这就是提示词里「有依赖的 DDL 和 DML 必须放进同一个事务」的第一性理由。

#### 事务边界：一个远端事务对应一个本地事务

订阅端 apply worker 的事务边界很明确。`begin_replication_step`（`src/backend/replication/logical/worker.c:begin_replication_step`）在第一个 change 到来时才开事务，之后一直复用：

```c
// src/backend/replication/logical/worker.c:504-508
	if (!IsTransactionState())
	{
		StartTransactionCommand();
		maybe_reread_subscription();
	}
```

直到远端 COMMIT 到达，`apply_handle_commit_internal`（`src/backend/replication/logical/worker.c:apply_handle_commit_internal`）才提交：

```c
// src/backend/replication/logical/worker.c:2289-2304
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

于是 DDL 与 DML 在同一个远端事务里，订阅端就在同一个本地事务里；被拆成两个事务，依赖断裂，而且逻辑复制没有补偿机制。

这里有一条必须写进提示词的硬约束：**`CREATE INDEX CONCURRENTLY` 不能在事务块里执行**。

```c
// src/backend/tcop/utility.c:1464-1466
					if (stmt->concurrent)
						PreventInTransactionBlock(isTopLevel,
												  "CREATE INDEX CONCURRENTLY");
```

DDL 通道是在 apply worker 的事务里重放 SQL 文本的，所以任何 `CREATE INDEX CONCURRENTLY` 到订阅端必然报 `CREATE INDEX CONCURRENTLY cannot run inside a transaction block`。这不是 AI 写错了，是通道形态决定的。

### 提示词要约束的具体写法

下面是七类必须写进提示词的约束，每条都给出机制依据。

| # | 提示词要求 | 机制依据 |
| --- | --- | --- |
| 1 | 对象名 schema 限定（`public.orders`，不是 `orders`） | apply worker 把 `search_path` 清空（`src/backend/replication/logical/worker.c:InitializeLogRepWorker`）；未限名的 `CREATE TABLE` 会命中 `no schema has been selected to create in`（`src/backend/catalog/namespace.c:RangeVarGetCreationNamespace`） |
| 2 | 索引 DDL 不进复制通道 | `CREATE INDEX` 取 ShareLock 阻塞写入（`src/backend/commands/indexcmds.c:DefineIndex`），`CONCURRENTLY` 取 ShareUpdateExclusiveLock（`src/backend/tcop/utility.c:ProcessUtilitySlow`）却不能在事务块里跑 |
| 3 | `ALTER COLUMN TYPE` 单独一个批次 | `ATExecAlterColumnType`（`src/backend/commands/tablecmds.c:ATExecAlterColumnType`）触发 `AT_REWRITE_COLUMN_REWRITE`（`src/backend/commands/tablecmds.c:ATPrepAlterColumnType`）→ `ATRewriteTable`（`src/backend/commands/tablecmds.c:ATRewriteTable`），全程持 AccessExclusiveLock（`src/backend/commands/tablecmds.c:AlterTableGetLockLevel`） |
| 4 | `ADD COLUMN` 带默认值要注明条件 | PG 11+ 快默认走 `StoreAttrMissingVal`（`src/backend/commands/tablecmds.c:ATExecAddColumn`）不重写表；volatile 默认值与生成列会退回 `AT_REWRITE_DEFAULT_VAL`。但 ADD COLUMN 仍持 AccessExclusiveLock（`AlterTableGetLockLevel`） |
| 5 | `TRUNCATE` 不进复制通道 | 原生逻辑复制已经会复制 TRUNCATE（`src/backend/replication/pgoutput/pgoutput.c:pgoutput_truncate`、`src/backend/replication/logical/worker.c:apply_handle_truncate`），受 publication 的 `pubtruncate` 控制（`src/include/catalog/pg_publication.h:CATALOG`）；DDL 通道再重放一次就是二次 truncate |
| 6 | 不在 DDL 里混入扩展、函数体、事件触发器 | 扩展的控制文件和脚本来自**订阅端本地**的 `extension` 目录（`src/backend/commands/extension.c:find_extension_control_filename`），订阅端没装就没有；函数体还依赖扩展版本与 `search_path` |
| 7 | 单次变更规模受控 | 超出 `logical_decoding_work_mem`（`src/backend/replication/logical/reorderbuffer.c:logical_decoding_work_mem`）后 reorder buffer 会把事务溢写磁盘（`ReorderBufferCheckMemoryLimit`，`src/backend/replication/logical/reorderbuffer.c:ReorderBufferCheckMemoryLimit`），DDL 与 DML 挤在同一条 WAL 流上，延迟直接叠加 |

#### 1. schema 限定不是风格问题

apply worker 初始化时把 `search_path` 置空：

```c
// src/backend/replication/logical/worker.c:4710-4714
	/*
	 * Set always-secure search path, so malicious users can't redirect user
	 * code (e.g. pg_index.indexprs).
	 */
	SetConfigOption("search_path", "", PGC_SUSET, PGC_S_OVERRIDE);
```

这是安全设置，注释写得很清楚：防止恶意用户把 `pg_index.indexprs` 指到别处。但副作用是——DDL 通道重放的 SQL 文本如果没写 schema，会直接失败：

```c
// src/backend/catalog/namespace.c:702-704
			ereport(ERROR,
					(errcode(ERRCODE_UNDEFINED_SCHEMA),
					 errmsg("no schema has been selected to create in")));
```

容易混淆的是，**发布端**的 parser 会把未限定的名字补成 schema 限定（`src/backend/parser/parse_utilcmd.c:transformCreateStmt` 的注释说明了原因）。但那只作用于发布端的执行，DDL 通道传的是**原始 SQL 文本**，订阅端重新解析时用的是它自己那个空 `search_path`。两边不是一回事。

#### 2. 索引：锁和事务块，两个要求互相打架

`DefineIndex`（`src/backend/commands/indexcmds.c:DefineIndex`）取锁的代码就一行：

```c
// src/backend/commands/indexcmds.c:684-684
	lockmode = concurrent ? ShareUpdateExclusiveLock : ShareLock;
```

`ShareLock` 与 `RowExclusiveLock` 冲突，所以非并发 `CREATE INDEX` 会挡住 INSERT/UPDATE/DELETE（读不受影响）；`ShareUpdateExclusiveLock` 不挡读写。锁的代价对比在 `src/backend/tcop/utility.c:ProcessUtilitySlow` 是同一套口径。

但换成 `CONCURRENTLY` 之后，事务块限制跳出来咬人：`PreventInTransactionBlock`（`src/backend/tcop/utility.c:ProcessUtilitySlow`）。DDL 通道天然在事务内重放，所以结论不是「提示词要求用 CONCURRENTLY」，而是：

- 索引 DDL **不进复制通道**，发布端单独执行、订阅端单独执行；
- 提示词要求把索引语句单独标注出来，交给人工或流水线在通道外处理；
- 通道内如果非要建索引，只能用非并发版本，代价是阻塞写入——那就得放在低峰窗口。

`DROP INDEX CONCURRENTLY` 同理（`src/backend/tcop/utility.c:ExecDropStmt`）。

#### 3. `ALTER COLUMN TYPE` 的代价

`ATExecAlterColumnType`（`src/backend/commands/tablecmds.c:ATExecAlterColumnType`）本身只改元数据，是否重写整张表由 `ATColumnChangeRequiresRewrite`（`src/backend/commands/tablecmds.c:ATColumnChangeRequiresRewrite`）判断：

```c
// src/backend/commands/tablecmds.c:15191-15192
		if (ATColumnChangeRequiresRewrite(transform, attnum))
			tab->rewrite |= AT_REWRITE_COLUMN_REWRITE;
```

一旦判定要重写，就走 `ATRewriteTable`（`src/backend/commands/tablecmds.c:ATRewriteTable`）——整表复制加换文件。

而 `ALTER TABLE` 子命令的默认锁级别里，`AT_AlterColumnType` 被单独列为「会重写堆」的一类，直接给 AccessExclusiveLock（`src/backend/commands/tablecmds.c:AlterTableGetLockLevel`）。

所以提示词要写的是：类型变更单独成批、单独评估表规模、明确不在高峰期执行；不要和 DML 混在同一个事务里，否则重写时间全算进复制延迟。

#### 4. `ADD COLUMN` 的版本差异：快默认有前提

PG 11 起 `ADD COLUMN ... DEFAULT x` 走「快默认」，默认值存到 `pg_attribute.attmissingval`（`src/include/catalog/pg_attribute.h:CATALOG`），不重写表。代码在 `ATExecAddColumn` 里：

```c
// src/backend/commands/tablecmds.c:8152-8158
				if (!missingIsNull)
				{
					StoreAttrMissingVal(rel, attribute->attnum, missingval);
					/* Make the additional catalog change visible */
					CommandCounterIncrement();
					has_missing = true;
				}
```

但这个优化有前提：普通表、非生成列、无 domain 约束、默认值表达式不含 volatile 函数。任何一个不满足，就退回复写路径：

```c
// src/backend/commands/tablecmds.c:8163-8169
				/*
				 * Failed to use missing mode.  We have to do a table rewrite
				 * to install the value --- unless it's a virtual generated
				 * column.
				 */
				if (colDef->generated != ATTRIBUTE_GENERATED_VIRTUAL)
					tab->rewrite |= AT_REWRITE_DEFAULT_VAL;
```

而且无论走哪条路，`ALTER TABLE` 默认都要 AccessExclusiveLock（`src/backend/commands/tablecmds.c:AlterTableGetLockLevel`）——锁的持有时间短，但不是「不锁表」。

提示词里如果写「ADD COLUMN 带默认值不会锁表」，那是错的。正确写法是「PG 11+ 通常不重写表，但仍取 ACCESS EXCLUSIVE 锁；默认值含 volatile 函数时会退回整表重写」。

#### 5. `TRUNCATE`：原生复制已经会复制

常见误解是「TRUNCATE 不产生逐行 DML，所以逻辑复制不会复制它」。PG 18 里不是这样：TRUNCATE 有独立的消息类型。

发布端是 `pgoutput_truncate`（`src/backend/replication/pgoutput/pgoutput.c:pgoutput_truncate`），订阅端是 `apply_handle_truncate`（`src/backend/replication/logical/worker.c:apply_handle_truncate`）。

开关是 publication 的 `pubtruncate`（`src/include/catalog/pg_publication.h:CATALOG`）。

所以 TRUNCATE 的真正风险是**重复**：原生 DML 通道复制一遍，DDL 通道再重放一遍原始 SQL，订阅端就被 truncate 两次。提示词要求把 TRUNCATE 从 DDL 里摘出去，不是为了「让它能被复制」，而是为了「别被复制两遍」。

### AI 特有的四个风险

前三条约束对人和 AI 一样成立，但 AI 生成 DDL 的失败模式和人不一样。

**风险一：一次性给全量迁移脚本。** AI 倾向于输出「建库 + 建表 + 建索引 + 灌数据」一整份脚本。这在复制链路上有两个问题：一是规模远超单次变更的合理边界，二是把不可回滚的 DDL 和可回滚的 DML 混在一起，一旦某步失败，整批重来的代价极高。提示词要写明「一次只产出 N 张表的变更」。

**风险二：回滚重来。** AI 修正错误的方式往往是「再执行一遍修正后的脚本」，而不是「先撤销再执行」。同一批 DDL 反复执行，WAL 量、复制延迟、审计日志成倍放大；如果 DDL 不是幂等的，还会在订阅端撞上「已存在」的冲突。提示词要写明「修改前先给撤销脚本，且撤销脚本同样要 schema 限定和幂等」。

**风险三：不评估锁表时间。** AI 会给出 `ALTER TABLE ... ALTER COLUMN TYPE` 这种语法上完全正确的语句，但不会告诉你它可能重写整表并持锁到提交。提示词必须把「表规模 × 重写代价」写进产出要求，让 AI 在输出里附上评估。

**风险四：把 DDL 和 DML 拆成多个事务。** 这一点反直觉但很关键：AI 常觉得「DDL 一条事务、DML 一条事务」更清晰，实际上这正好破坏了复制链路的原子性。DDL 与依赖它的 DML 在同一个事务里，在复制里恰恰是**对的**——发布端和订阅端都把它当作一个事务处理。提示词要明确「有依赖的 DDL 与 DML 放在同一个 BEGIN ... COMMIT 块里，不要拆」。

### 提示词模板与逐条理由

下面是可以直接用的提示词片段，每条后面跟理由和源码位置。

```text
你在为一个启用了逻辑复制 DDL 通道的 PostgreSQL 18 数据库生成变更脚本。

硬性要求：
1. 所有对象名必须带 schema 限定，写 public.orders 而不是 orders。
   理由：订阅端 apply worker 的 search_path 被置空，未限名的 CREATE 会失败。
2. 一次只产出不超过 20 张表的变更。
   理由：超出 logical_decoding_work_mem 后事务会溢写磁盘，复制延迟直接叠加。
3. 有依赖关系的 DDL 与 DML 必须写在同一个 BEGIN ... COMMIT 里。
   理由：发布端与订阅端都按远端事务边界整体应用，拆开就没有原子性。
4. 索引语句单独列在脚本末尾的「不在复制通道内执行」小节里。
   理由：CREATE INDEX CONCURRENTLY 不能在事务块里跑，而 DDL 通道在事务内重放。
5. ALTER COLUMN TYPE 单独成一个批次，并给出表规模与重写代价评估。
   理由：该子命令可能重写整表，并全程持 ACCESS EXCLUSIVE 锁。
6. ADD COLUMN 带默认值时说明默认值表达式是否 volatile。
   理由：volatile 默认值会退回整表重写路径。
7. 不用 TRUNCATE，清空数据请用 DELETE。
   理由：原生逻辑复制已经会复制 TRUNCATE，DDL 通道再发一次就是重复 truncate。
8. 不要 CREATE EXTENSION，也不要在 DDL 里 CREATE FUNCTION。
   理由：扩展的控制文件和脚本在订阅端本地，函数体还依赖扩展版本。
9. 幂等策略必须显式声明：IF NOT EXISTS / IF EXISTS / 先探测存在性，三选一。
   理由：IF NOT EXISTS 只保证不报错，不保证两边 schema 一致。
10. 附带一份撤销脚本，同样满足以上约束。
    理由：AI 的修正方式是重跑而不是先撤销，不给撤销脚本就会把 WAL 和审计噪声翻倍。
```

对照表：

| 条款 | 约束的是 | 机制依据 |
| --- | --- | --- |
| 1 | schema 限定 | `src/backend/replication/logical/worker.c:InitializeLogRepWorker`、`src/backend/catalog/namespace.c:RangeVarGetCreationNamespace` |
| 2 | 变更规模 | `src/backend/replication/logical/reorderbuffer.c:logical_decoding_work_mem`、`src/backend/replication/logical/reorderbuffer.c:ReorderBufferCheckMemoryLimit` |
| 3 | 事务边界 | `src/backend/replication/logical/worker.c:begin_replication_step`、`src/backend/replication/logical/worker.c:apply_handle_commit_internal` |
| 4 | 索引出通道 | `src/backend/tcop/utility.c:ProcessUtilitySlow`、`src/backend/commands/indexcmds.c:DefineIndex` |
| 5 | 类型变更重写 | `src/backend/commands/tablecmds.c:ATExecAlterColumnType`、`src/backend/commands/tablecmds.c:ATRewriteTable`、`src/backend/commands/tablecmds.c:AlterTableGetLockLevel` |
| 6 | 快默认前提 | `src/backend/commands/tablecmds.c:ATExecAddColumn` |
| 7 | TRUNCATE 去重 | `src/backend/replication/pgoutput/pgoutput.c:pgoutput_truncate`、`src/backend/replication/logical/worker.c:apply_handle_truncate` |
| 8 | 扩展前置 | `src/backend/commands/extension.c:find_extension_control_filename`、`src/backend/commands/extension.c:CreateExtension` |
| 9 | 幂等语义 | `src/backend/parser/parse_utilcmd.c:transformCreateStmt`、`src/backend/commands/tablecmds.c:AlterTableNamespace` |
| 10 | 回滚重来 | `src/backend/replication/logical/reorderbuffer.c:ReorderBufferCommit`（提交顺序）、`src/backend/replication/logical/reorderbuffer.c:ReorderBufferProcessTXN`（事务内顺序） |

### 怎么验证 DDL 真的走通了

DDL 通道跑通了没有，不能只看「没报错」。四步：

**第一步，看解码流里有没有 DDL 消息。** 在发布端用 `pg_logical_slot_peek_changes`（`src/backend/replication/logical/logicalfuncs.c:pg_logical_slot_peek_changes`）读一眼：

```sql
SELECT lsn, xid, data
FROM pg_logical_slot_peek_changes('my_slot', NULL, NULL);
```

peek 版本不消费数据（`confirm = false`，见 `pg_logical_slot_get_changes_guts`，`src/backend/replication/logical/logicalfuncs.c:pg_logical_slot_get_changes_guts`），可以反复看。

**第二步，对照两边的 publication / subscription 状态。** 发布端看 `pg_publication` 里 `ddl` 选项的实际取值。

订阅端看 `pg_stat_subscription`（`src/backend/catalog/system_views.sql`）的 `received_lsn` 与 `latest_end_lsn` 是否在推进，以及 `pg_subscription_rel` 里各表的状态。

**第三步，在订阅端查对象是否真的按预期建出来了。** 关键不是「表在不在」，而是「结构对不对」：`CREATE TABLE IF NOT EXISTS` 会让整条语句变成空操作，订阅端可能有一张列完全不同的旧表。对比两侧 `pg_attribute` 的列名、类型与 `attnotnull`，比对比 `\d+` 更可靠。

**第四步，在测试订阅端真跑一遍。** DDL 通道的错误都是「到订阅端才炸」的类型——发布端一切正常，订阅端 apply worker 因为缺表、缺 schema、缺扩展而报错退出。

订阅被置为 disabled 只发生在 `disable_on_err` 为真时（`src/backend/replication/logical/worker.c:start_apply`），默认是 false，worker 重启后继续重试。所以要有第二个订阅端专门做灰度。

订阅端缺对象时报的错很具体：`logical replication target relation "%s.%s" does not exist`（`src/backend/replication/logical/relation.c:logicalrep_rel_open`）。

它来自 `RangeVarGetRelid`（`src/backend/replication/logical/relation.c:logicalrep_rel_open`）。见到这条，先怀疑表同步没跑完，或者 DDL 通道建表失败。

### 取舍与代价

- **幂等 vs 一致性**：`IF NOT EXISTS` 换来的是不报错，代价是可能掩盖 schema 漂移。想要一致就得让 DDL 显式收敛（比如 `DROP` 加 `CREATE`），代价是订阅端数据丢失。
- **CONCURRENTLY vs 复制通道**：并发建索引对在线业务友好，但对事务块敏感，天然和复制通道冲突。结论不是二选一，而是把索引挪出通道。
- **DDL 通道 vs 事件触发器**：本文只讨论「把 DDL 当消息传过去重放」这条路。另一条路是在订阅端用事件触发器捕获——`src/backend/tcop/utility.c:ProcessUtilitySlow` 把 `queryString` 和 `stmt_location` / `stmt_len` 传下去，DDL 原文就在这两个参数里——这条路不占复制槽，但两端要各自维护一套触发器逻辑。
- **大变更 vs 复制延迟**：拆小能压延迟，但拆多了就丢掉了「DDL 与 DML 同事务」的原子性。实际取舍是按依赖分组拆，而不是按张数拆。

### 坑与校验

1. `CREATE TABLE IF NOT EXISTS` 不是「对齐」，是「跳过」（`src/backend/parser/parse_utilcmd.c:transformCreateStmt` 末尾的 `return NIL`）。
2. `ADD COLUMN` 带默认值不一定不重写表（`src/backend/commands/tablecmds.c:ATExecAddColumn` 的 else 分支）。
3. `ALTER COLUMN TYPE` 不一定重写，但一旦重写就是 ACCESS EXCLUSIVE 全程（`src/backend/commands/tablecmds.c:AlterTableGetLockLevel`）。
4. `CREATE INDEX CONCURRENTLY` 在复制通道里必然失败（`src/backend/tcop/utility.c:ProcessUtilitySlow`）。
5. `TRUNCATE` 会被复制，别重复发（`src/backend/replication/pgoutput/pgoutput.c:pgoutput_truncate`）。
6. 未限定 schema 的 DDL 在订阅端会失败（`src/backend/replication/logical/worker.c:InitializeLogRepWorker`）。
7. 系统表进不了 publication：`is_publishable_class`（`src/backend/catalog/pg_publication.c:is_publishable_class`）要求 `relid >= FirstNormalObjectId` 且不是 catalog。设计稿里 `pg_publication_sync` 要参与 DML 发布，就绕不开这一关——这正是原设计里「需要根据 pg_publication_sync 的 oid 把这个表在解码流程中放行」那句的现实含义。

### 小结

提示词约束不是风格偏好，是三条机制的投影：幂等来自「对象可能已存在」，顺序来自「WAL 记录顺序与提交顺序」，事务边界来自「apply worker 一个远端事务开一个本地事务」。把这三条机制的失效方式写成条款，AI 产出的 DDL 才能被复制系统正确消费；而每一条都能在 PostgreSQL 18 的源码里指到具体行号——这才是提示词有依据的意思。

## 主要工作事项

1.用户接口适配；
2.系统表实现；
3.发布端适配；
4.订阅端适配；
5.编译构建；
6.测试用例编写；
7.测试验证；
8.测试报告输出；
