---
platforms:
  - toutiao
description: "PostgreSQL 18 逻辑复制的数据面全链路：从 WAL 记录、logical decoding 解码、pgoutput 组装复制协议消息，到订阅端 apply worker 落库；重点讲清事务原子性、顺序保证、快照阻塞与冲突检测四条一致性边界。"
---

# postgresql逻辑复制(DML)

postgresql逻辑复制采用发布者订阅者模式，并且发布者和订阅者之间是多对多的关系。

本文讲清**增量 DML 从源库 WAL 到订阅端落库的完整路径**，以及这条路径上的四条一致性边界：事务原子性、顺序保证、快照与长事务的阻塞、冲突检测。目标是看完能自己定位「数据为什么没过去 / 为什么晚了 / 为什么冲突了」。

逻辑复制架构如下所示：

![](./logical_frame.svg)

逻辑复制的总架构，包含存量数据的复制、增量数据的复制。CREATE SUBSCRIPTION时，可以请求全量的数据。发布端接收和回复COPY数据。

本文针对 PostgreSQL 18.x（源码 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）讲**数据面**：一条 INSERT/UPDATE/DELETE 从源库 WAL 走到订阅端落库的完整路径。所有 `path:行号` 锚点都在该源码树里可核。

边界先说清楚：本文只讲**增量 DML 的复制路径**。DDL 不在这条路径上（原生 logical decoding 解不出 DDL，另一篇文章单独讲）；物理复制、逻辑复制的存量同步（COPY）只在必要处点到为止。

## Publication

发布端创建，指定要发布什么给下游，目标是单个表或者一些表（指定shema下的表、所有表）。可以限制要发布什么行为：insert/update/delete/truncate，默认全部行为都发送。

```sql
CREATE PUBLICATION name
    [ FOR ALL TABLES
      | FOR publication_object [, ... ] ]
    [ WITH ( publication_parameter [= value] [, ... ] ) ]
```
-  发布全部表（包括新建的表）
- 发布单个表
- 发布指定schema下的表（也包括新创建的表）

发布时要下发哪些行为，由 `PublicationActions` 这个结构承载，就四个布尔位：`pubinsert` / `pubupdate` / `pubdelete` / `pubtruncate`，定义在 `src/include/catalog/pg_publication.h:78`。

## Subscription

订阅端创建，指定要对哪个或哪些publication发起订阅。

```sql
CREATE SUBSCRIPTION subscription_name
    CONNECTION 'conninfo'
    PUBLICATION publication_name [, ...]
    [ WITH ( subscription_parameter [= value] [, ... ] ) ]
```
subscription_parameter: 
  - create_slot：是否在源端创建logical replication slot
  - slot_name：使用源端已有的slot
  - binary：发布端直接以binary格式发送存量数据，无需转换成具体的类型。要求该数据类型必须定义send/receive函数。
  - copy_data：是否拷贝全量数据
  - streaming：默认为false：代表发布端解析到完整事务commit/abort后，才会发送到订阅端。
              假如decode过程中，事务内存超过logical_decoding_work_mem配置，会存储在本地临时文件；

        on：代表发布端无需解析到完整事务，在内存超出logical_decoding_work_mem配置时，
        选择最大的事务发送到订阅端（不管此事务是否提交），此事务称为stream事务。
        订阅端将收到的内容存在本地临时文件，在收到commit或abort时，将事务提交或回滚。

        parallel： 在streaming=on的基础上，订阅端会使用leader apply worker接收到内容，
        再交由paralle apply worker或者leader apply worker自己apply。

  - synchronous_commit：与物理复制的synchronous_commit一样。
  - two_phase：二阶段提交事务的优化，无需等到commit再发送数据，在prepare阶段就可以发送。
  - origin：标识subscription的源头，下文双向逻辑复制会详解

（原文写的是 streaming 默认 false。PG 18 里订阅参数的实际取值是字符 `'f'` / `'t'` / `'p'`，对应 `LOGICALREP_STREAM_OFF` / `_ON` / `_PARALLEL`，定义在 `src/include/catalog/pg_subscription.h:165`；语义与上面一致。）

每个publication可以有多个subscription，每个subscription也可以订阅多个publication。每个subscription都必须使用一个logical replication slot，主要用来记录订阅端复制的进度，也就是LSN。

订阅状态存储在pg_stat_subscription视图中。

## 逻辑复制流程解析

### Replication launcher

Replication launcher是PG的background worker，PG启动后就常驻下来，这个进程会周期性检查pg_subscription表，并为每个订阅启动一个Apply worker。

```shell
dys@localhost bin]$ ps -ef | grep postgres
dys      1201049       1  0 3月08 ?       00:00:09 /work/cwork/postgresql/debug/bin/postgres -D /home/dys/data
dys      1201050 1201049  0 3月08 ?       00:00:00 postgres: checkpointer 
dys      1201051 1201049  0 3月08 ?       00:00:00 postgres: background writer 
dys      1201053 1201049  0 3月08 ?       00:00:00 postgres: walwriter 
dys      1201054 1201049  0 3月08 ?       00:00:00 postgres: autovacuum launcher 
dys      1201055 1201049  0 3月08 ?       00:00:00 postgres: pglogical supervisor 
dys      1201056 1201049  0 3月08 ?       00:00:00 postgres: logical replication launcher
```

launcher 侧真正干活的是 `logicalrep_worker_launch()`，在 `src/backend/replication/logical/launcher.c:310`：它按 subscription 逐个拉起 apply worker / tablesync worker / parallel apply worker，并维护 worker 的生命周期与唤醒。

### apply worker

每个subscription对应一个Apply worker。Apply worker既负责启动Tablesync worker拷贝存量数据，又负责消费增量数据。

![alt text](./image-8.png)

apply worker 的主循环是 `LogicalRepApplyLoop()`（`src/backend/replication/logical/worker.c:3612`），入口函数是 `ApplyWorkerMain()`（`src/backend/replication/logical/worker.c:4852`）。

它从 walsender 拿到复制流字节后，逐条交给 `apply_dispatch()` 分发。

### Tablesync worker

Tablesync worker是由Apply worker调度的，每个Tablesync worker都只负责唯一一个表的存量数据同步。

Tablesync worker和Apply worker整体工作流程如下图所示。这里我们简单地了解：Apply worker轮询所有未同步的表，启动Tablesync worker去同步，并促使Tablesync worker经过7个状态。

![alt text](./image-9.png)

### 数据复制流程

每个Tablesync worker都会为表创建一个slot（下图的copy slot），加上subscription对应的slot，所有slot按LSN递增的顺序，如下图所示：

![alt text](./image-10.png)

Table sync worker会做以下几个事情：

1. 开启repeatable read事务，状态更新为STATE_INIT。
2. 创建logical replication slot（即下图的T1 copy slot），参数传递USE_SNAPSHOT，该参数的含义为当slot到达SNAPBUILD_CONSISTENT状态后，会产生一个snapshot，此快照被设置为当前事务的快照。
3. libpq执行COPY TO STDOUT，本地通过CopyFrom函数接收copy存量数据，状态更新为STATE_DATASYNC

![alt text](./image-11.png)

真正执行 COPY 的是 `copy_table()`（`src/backend/replication/logical/tablesync.c:1143`）。存量数据走的是 libpq 的 COPY 协议，与增量数据完全不是一条路——增量数据走的是 logical replication 协议，两者不共用帧格式。

## 如何逻辑解码（从WAL到数据）

### 逻辑解码整体流程

所有逻辑解码流程发生在Walsender进程中，Walsender进程读取WAL，使用rmgr模块解析，解析好后放入内存中的ReorderBuffer，在每次解析到commit/abort时，将对应的事务通过预先设定的plugin逻辑解析和输出（当subscription的streaming选项设成on或parallel，无需等到commit）。

下图事务tx中的S、I、D、C等代表逻辑解码时不同的动作，S代表事务开始，C代表事务提交，只有提交的事务才有可能发送到下游。

![alt text](./image-12.png)

这句话对应源码里的两个阶段：**解码阶段**把 WAL 记录变成 `ReorderBufferChange`，**输出阶段**把 change 交给 output plugin 变成协议字节。两阶段之间隔着 ReorderBuffer，这是理解整条链路的关键。

### 阶段一：WAL 里到底记了什么

一条 `INSERT` 在源库最终落成两类 WAL 记录：

- **数据行记录**：RM_HEAP_ID / RM_HEAP2_ID 的 `XLOG_HEAP_INSERT`，由 `XLogRegisterData()`（`src/backend/access/transam/xloginsert.c:364`）把 `xl_heap_insert` 结构与 tuple 数据一起写进 WAL。UPDATE 会同时带 old tuple（取决于 replica identity），DELETE 只带 old tuple。
- **事务提交记录**：RM_XACT_ID 的 `XLOG_XACT_COMMIT`，由 `RecordTransactionCommit()`（`src/backend/access/transam/xact.c:1316`）写出，里面带 top xid、subxid 列表、提交时间戳、以及 catalog invalidation 消息。

**关键点：WAL 里记的是存储操作，不是原始 SQL。** `ALTER TABLE` 在 WAL 里体现为一串对系统表的 heap 变更加上一条提交记录，不存在「一条 DDL 记录」这种东西。这是理解「为什么原生逻辑复制带不了 DDL」的根，也是另一篇文章的主题。

在 `wal_level = logical` 下，heap 记录会额外携带足够反解出逻辑修改的信息：new tuple 全量、old tuple（或主键）、以及 tuple 的 header 位标记。

### 阶段二：logical decoding 怎么把 WAL 读成 change

解码入口是 `LogicalDecodingProcessRecord()`（`src/backend/replication/logical/decode.c:88`）。它按 rmgr 分派：

- RM_XLOG_ID 交给 `xlog_decode()`
- RM_XACT_ID 交给 `xact_decode()`
- RM_HEAP_ID 交给 `heap_decode()`
- RM_HEAP2_ID 交给 `heap2_decode()`
- RM_STANDBY_ID 交给 `standby_decode()`，只处理 standby 相关记录，对增量数据面无直接影响

heap 记录最终落到 `DecodeInsert()`（`src/backend/replication/logical/decode.c:901`）这一类函数上。它的动作非常朴素：解析出 tuple 数据、分配一个 `ReorderBufferChange`、设置 `change->action = REORDER_BUFFER_CHANGE_INSERT`、塞进 ReorderBuffer：

```c
// src/backend/replication/logical/decode.c:900-951
static void
DecodeInsert(LogicalDecodingContext *ctx, XLogRecordBuffer *buf)
{
	Size		datalen;
	char	   *tupledata;
	Size		tuplelen;
	XLogReaderState *r = buf->record;
	xl_heap_insert *xlrec;
	ReorderBufferChange *change;
	RelFileLocator target_locator;

	xlrec = (xl_heap_insert *) XLogRecGetData(r);

	/*
	 * Ignore insert records without new tuples (this does happen when
	 * raw_heap_insert marks the TOAST record as HEAP_INSERT_NO_LOGICAL).
	 */
	if (!(xlrec->flags & XLH_INSERT_CONTAINS_NEW_TUPLE))
		return;

	/* only interested in our database */
	XLogRecGetBlockTag(r, 0, &target_locator, NULL, NULL);
	if (target_locator.dbOid != ctx->slot->data.database)
		return;

	/* output plugin doesn't look for this origin, no need to queue */
	if (FilterByOrigin(ctx, XLogRecGetOrigin(r)))
		return;

	change = ReorderBufferAllocChange(ctx->reorder);
	if (!(xlrec->flags & XLH_INSERT_IS_SPECULATIVE))
		change->action = REORDER_BUFFER_CHANGE_INSERT;
	else
		change->action = REORDER_BUFFER_CHANGE_INTERNAL_SPEC_INSERT;
	change->origin_id = XLogRecGetOrigin(r);

	memcpy(&change->data.tp.rlocator, &target_locator, sizeof(RelFileLocator));

	tupledata = XLogRecGetBlockData(r, 0, &datalen);
	tuplelen = datalen - SizeOfHeapHeader;

	change->data.tp.newtuple =
		ReorderBufferAllocTupleBuf(ctx->reorder, tuplelen);

	DecodeXLogTuple(tupledata, datalen, change->data.tp.newtuple);

	change->data.tp.clear_toast_afterwards = true;

	ReorderBufferQueueChange(ctx->reorder, XLogRecGetXid(r), buf->origptr,
							 change,
							 xlrec->flags & XLH_INSERT_ON_TOAST_RELATION);
}
```

注意这里有三道过滤：`XLH_INSERT_CONTAINS_NEW_TUPLE` 决定这条记录有没有可解码的 tuple；`dbOid` 决定是不是当前 slot 所属数据库；`FilterByOrigin()`（`src/backend/replication/logical/decode.c:574`）决定这个 origin 的变更要不要发给当前订阅者。第三道是双向复制不形成回环的关键。

**Change 里没有列信息。** change 只带 tuple 字节与 relocator，列名、类型、replica identity 全靠解码时读系统表还原——这就是为什么必须有快照。

### 阶段三：Snapshot Builder

slot刚创建好时，是不能直接给下游消费的，需要由Snapshot Builder模块建立到一个SNAPBUILD_CONSISTENT的状态。

开启逻辑复制后（wal_level = logical），WAL中会多记录一些信息，UPDATE SQL会记录old tuple和new tuple，DELETE SQL会记录old tuple，只是都以二进制形式存储，需要元数据做基础，才能解析出来。

如果没有系统表做元数据，是无法从二进制中反解出逻辑修改的。因此，逻辑解码的过程中要访问系统表，就需要先构建访问系统表的事务快照，然后带着快照去读系统表。注意：快照是持久化到磁盘的。

Snapshot Builder 的状态机在 `src/include/replication/snapbuild.h:43` 定义：`SNAPBUILD_FULL_SNAPSHOT = 1` 是「能解码 heap 记录了」，`SNAPBUILD_CONSISTENT = 2` 是「找到了一个一致点，可以对外服务」。

中间还隔着 `SNAPBUILD_STARTED`（只看到过自己写的）——在这个状态下连 heap 记录都不解，因为看不到别的会话的提交。

构建快照的函数是 `SnapBuildBuildSnapshot()`（`src/backend/replication/logical/snapbuild.c:366`），它的做法是：拿 `RUNNING_XACTS` 记录里的所有在跑事务，加上 `oldestXmin` 与 `nextXid`，拼出一个 MVCC 快照。

这个过程由 `SnapBuildProcessRunningXacts()`（`src/backend/replication/logical/snapbuild.c:1176`）驱动。

**一致性边界的第一个坑就在这里。** 快照是按「快照时刻」构造的，不是按「每个事务各自的时刻」。所以同一个订阅里，先提交的旧事务可能因为看到的是快照之外的 catalog 而解不出来。

PG 的处理方式是：给每个事务分配一个 base snapshot（`ReorderBufferSetBaseSnapshot()`，`src/backend/replication/logical/reorderbuffer.c:3445`），并用 combo CID 机制处理同一事务内 DDL/DML 混合的可见性。

### 阶段四：ReorderBuffer —— 事务在内存里的样子

ReorderBuffer 是整个解码器的内存中枢。它的职责是：**把同一事务的 WAL 记录按 LSN 顺序攒成一个事务对象，等 commit 到了再整体吐出去。**

`ReorderBufferProcessTXN()`（`src/backend/replication/logical/reorderbuffer.c:2214`）是吐事务的函数。它的主干逻辑是：

1. `ReorderBufferBuildTupleCidHash()` —— 建立 (relfilenode, ctid) → (cmin, cmax) 的映射。
2. `SetupHistoricSnapshot()` —— 把快照装上。
3. 开一个内部事务（`BeginInternalSubTransaction` 或 `StartTransactionCommand`）—— 因为解码要读系统表、要用 syscache，而 syscache 要 heavyweight lock；顺带借「禁止分配 xid」来保证解码器自己不写库。
4. 调 `rb->begin(rb, txn)` 发 BEGIN。
5. 遍历该事务所有 change，逐个调 `rb->apply_change(rb, txn, relation, change)`。
6. 调 `rb->commit(rb, txn, commit_lsn)` 发 COMMIT。

内存不够怎么办？`ReorderBufferCheckMemoryLimit()`（`src/backend/replication/logical/reorderbuffer.c:4025`）在每次入队后检查 ReorderBuffer 总量是否超过 `logical_decoding_work_mem`。

`logical_decoding_work_mem` 默认 64MB，单位 KB，见 `src/backend/utils/misc/guc_tables.c:2613`。超了就挑最大的事务吐出去（streaming 模式下就是 stream 事务）。

**取舍点**：非 streaming 模式下，超限的代价不是「提前发」，而是**这个事务必须等到 commit 才发**，于是大事务会一直占着 ReorderBuffer 的内存配额，拖慢甚至阻塞其他事务的解码。

所以 `streaming = on` 不是「加速开关」，是「大事务场景下的必要选项」。

### 阶段五：output plugin —— change 变协议字节

到这一步才有插件介入。插件接口定义在 `src/include/replication/output_plugin.h:216` 的 `OutputPluginCallbacks` 结构里。

回调包括 `begin_cb` / `change_cb` / `truncate_cb` / `commit_cb` / `message_cb`，以及一整套 `stream_*_cb` 用于 streaming 模式。

解码器不直接调插件回调，而是过一层 wrapper。`change_cb_wrapper()` 在 `src/backend/replication/logical/logical.c:1215` 附近。

它负责把 error context、write_location 这些状态补齐，然后才调 `ctx->callbacks.change_cb(ctx, txn, relation, change)`。

内置插件有两个：

- **pgoutput**：复制协议的标准实现，也就是逻辑复制真正用的那个。`pgoutput_change()` 在 `src/backend/replication/pgoutput/pgoutput.c:1482`。
- **test_decoding**：给人看的文本输出，在 `contrib/test_decoding/test_decoding.c:65`（`pg_decode_change`）。

pgoutput 的 `change_cb` 做三件事：查表是否可发布（`is_publishable_relation`）、查这次动作是否被 publication 允许（`relentry->pubactions.pubinsert` 等）、把 tuple 塞进 slot。

然后调 `logicalrep_write_insert()`（`src/backend/replication/logical/proto.c:403`）。

```c
// src/backend/replication/logical/proto.c:402-420
void
logicalrep_write_insert(StringInfo out, TransactionId xid, Relation rel,
						TupleTableSlot *newslot, bool binary,
						Bitmapset *columns,
						PublishGencolsType include_gencols_type)
{
	pq_sendbyte(out, LOGICAL_REP_MSG_INSERT);

	/* transaction ID (if not valid, we're not streaming) */
	if (TransactionIdIsValid(xid))
		pq_sendint32(out, xid);

	/* use Oid as relation identifier */
	pq_sendint32(out, RelationGetRelid(rel));

	pq_sendbyte(out, 'N');		/* new tuple follows */
	logicalrep_write_tuple(out, rel, newslot, binary, columns,
						   include_gencols_type);
}
```

注意协议里传的是**关系 OID**，不是表名。订阅端要靠 `LOGICAL_REP_MSG_RELATION` 消息先拿到「远端 OID → 列名/类型/哪些列是 replica identity」的映射，才能解 tuple。

这个映射由 `logicalrep_rel_open()`（`src/backend/replication/logical/relation.c:349`）维护。

**这就是「publisher 和 subscriber 必须 schema 完全一致」的机械原因**：协议传的是 OID 和按位置排的列值，订阅端按自己 catalog 的列顺序解码。两边 schema 不一致 = 解出来的是错的列值，而不是报错。这是最容易踩的坑之一。

### 阶段六：订阅端 apply worker 落库

订阅端拿到的是复制协议字节流，`apply_dispatch()`（`src/backend/replication/logical/worker.c:3406`）按第一个字节分派：

- `LOGICAL_REP_MSG_BEGIN` → `apply_handle_begin()`
- `LOGICAL_REP_MSG_COMMIT` → `apply_handle_commit()`
- `LOGICAL_REP_MSG_INSERT` → `apply_handle_insert()`
- `LOGICAL_REP_MSG_UPDATE` → `apply_handle_update()`
- `LOGICAL_REP_MSG_DELETE` → `apply_handle_delete()`
- `LOGICAL_REP_MSG_TRUNCATE` → `apply_handle_truncate()`
- `LOGICAL_REP_MSG_RELATION` → `apply_handle_relation()`
- `LOGICAL_REP_MSG_MESSAGE` → **直接忽略**

`LOGICAL_REP_MSG_MESSAGE` 被忽略这件事很关键：它说明通用 logical message（`pg_logical_emit_message`）虽然能走通解码和输出，但在标准逻辑复制订阅端不会被执行。第三方方案（比如把 DDL 编成 message 传过去）要生效，就必须在订阅端另做一条执行路径，而不是指望原生 apply worker。

`apply_handle_insert()`（`src/backend/replication/logical/worker.c:2405`）的落库过程是：读关系 ID → `logicalrep_rel_open()` 打开本地表 → 建 executor state → 把远端 tuple 塞进 slot。

若是分区表走 `apply_handle_tuple_routing()` 路由到具体分区，否则 `ExecOpenIndices` + `apply_handle_insert_internal()` 直接插。

## 四条一致性边界

前面走完了一条 INSERT 的全链路。现在回到这轮扩写最想讲清楚的部分：**复制不是「逐行复制」，它是「逐事务复制」**。由此派生出四条边界。

### 边界一：事务原子性 —— 订阅端是整事务 apply 的

非 streaming 模式下，一个源事务对应订阅端的一次本地事务：收到 BEGIN 时开本地事务，收到所有 change 后收到 COMMIT 才提交。

**这就是原子性的来源。** 源端事务回滚了，订阅端也会回滚；源端提交了，订阅端那批 change 要么全进要么全不进。中间状态对外不可见。

代价是**延迟**：订阅端的可见性要等到源端 commit 之后。源端事务跑 10 分钟，订阅端就 10 分钟看不到这批数据。对「读己之写」类需求，逻辑复制做不到同步复制那样。

streaming 模式下这个保证还在，但实现变了：change 先落到订阅端本地临时文件，收到 commit 才 apply，中途收到 abort 就把临时文件扔掉。**原子性保住了，延迟没保住**——streaming 的卖点正是「未提交的大事务也能开始传」，所以在 streaming 模式下订阅端看到的是「更早开始、但可能白做」的数据。

### 边界二：顺序保证 —— 源端的提交顺序

源端事务按提交顺序（commit LSN 顺序）被逐个吐出，订阅端按收到的顺序 apply。所以**同一张表上的变更顺序被保留**。

但注意：这是**提交顺序**，不是语句顺序。两个并发事务 T1、T2 改同一行，最终顺序由谁先 commit 决定，与谁先发出 UPDATE 语句无关。如果业务逻辑依赖语句顺序，逻辑复制从根上就不保证。

跨表的总顺序也是有的（整个 slot 是一条流），但这带来一个实际的性能取舍：所有订阅共享同一条流的顺序，无法并行 apply 互不相干的表。

除非用 `streaming = parallel`，让 parallel apply worker 按表分片并行（`LogicalParallelApplyLoop()`，`src/backend/replication/logical/applyparallelworker.c:734`），这时**同表内**仍然保序，**跨表**就可能乱序了。

### 边界三：快照与长事务 —— 解码被阻塞的样子

这是最反直觉的一条：**订阅端不消费，源端的 WAL 就会被卡住保留。**

机制是这样的：

1. slot 保存两个 horizon：`xmin`（数据 horizon）与 `catalog_xmin`（catalog tuple 的 horizon），定义在 `src/include/replication/slot.h` 的 `ReplicationSlotPersistentData`。
2. slot 一旦创建，它就把自己的 `catalog_xmin` 顶到「当前最老的可能还在跑的事务」的位置。于是这些事务提交之前，vacuum 不能回收它们改过的旧版本行。
3. 结果是：**源端任何一个长事务（比如忘了提交的 idle-in-transaction 事务）都能让 slot 的 catalog_xmin 一直卡住，导致 vacuum 无法回收，系统表和用户表的膨胀都停不下来。**

这是逻辑复制最常见的生产事故。检查方法：

```sql
-- 发布端：看 slot 的 horizon 和最老的事务
SELECT slot_name, plugin, xmin, catalog_xmin,
       restart_lsn, confirmed_flush_lsn
FROM pg_replication_slots
WHERE slot_type = 'logical';

-- 发布端：找长事务
SELECT pid, state, xact_start, now() - xact_start AS duration,
       left(query, 80)
FROM pg_stat_activity
WHERE xact_start IS NOT NULL AND state <> 'idle'
ORDER BY xact_start LIMIT 10;
```

`xmin` / `catalog_xmin` 一直不动 + `pg_replication_slots` 的 `wal_status` 报警，基本就是长事务在作祟。

另一个相关的边界是**解码内存**：`logical_decoding_work_mem` 满了会触发 spill 或 stream 事务，但 spill 出的是「整个事务」，不是「半个事务」。所以一个大事务会整体撑爆内存配额。

### 边界四：冲突 —— 订阅端已经有那行了怎么办

冲突的定义（PG 18 文档 `doc/src/sgml/logical-replication.sgml:1746` 那一节）：订阅端应用变更时，本地状态与远端变更的前提不符。

PG 18 在 `src/backend/replication/logical/conflict.c` 里定义了 7 种冲突类型（`src/include/replication/conflict.h`）：

| 冲突类型 | 触发条件 |
| --- | --- |
| `insert_exists` | 要插入的主键在本地已存在 |
| `update_origin_differs` | 要更新的行在本地被**另一个 origin** 改过 |
| `update_exists` | 更新后的新值违反本地唯一约束 |
| `update_missing` | 要更新的行在本地不存在 |
| `delete_origin_differs` | 要删的行在本地被另一个 origin 改过 |
| `delete_missing` | 要删的行在本地不存在 |
| `multiple_unique_conflicts` | 一次变更同时违反多个唯一约束 |

注意 `update_origin_differs` 的判定依据是 **origin 不同**，不是「值不同」：如果本地那行是本订阅自己写的（origin 相同），不算冲突。这正是双向复制不会自己跟自己打架的机制。

冲突的检测与上报在 `ReportApplyConflict()`（`src/backend/replication/logical/conflict.c:103`）：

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

**PG 18 的现状要讲清楚**：冲突被**检测并上报**（进 `pg_stat_subscription_stats` 的冲突计数，日志里也有），但没有「自动跳过 / 自动覆盖」的策略参数。

`CREATE SUBSCRIPTION` 在 PG 18 里没有 `on_conflict` 这类选项（`src/include/catalog/pg_subscription.h` 里没有对应字段），冲突默认导致该订阅的 apply worker 报错停止，需要人工介入。

这一点常被误解。PG 18 给了你「看清冲突」的能力，没给你「自动解决冲突」的能力。

绕开冲突的常见做法是：把带冲突的表排除在 publication 之外、或者用 `publish = 'insert, update'` 之类缩小动作范围、或者在订阅端建唯一约束时留出足够空间。

### 四条边界汇总

| 边界 | 保证什么 | 代价 / 风险 |
| --- | --- | --- |
| 事务原子性 | 订阅端整事务 apply | 提交前不可见，延迟等于源端事务时长 |
| 顺序保证 | 源端提交顺序被保留 | 不是语句顺序；parallel 模式跨表会乱 |
| 快照 / 长事务 | 解码能读到一致的 catalog | 长事务卡住 slot horizon → vacuum 停摆 → 膨胀 |
| 冲突 | 同 origin 的自改不算冲突 | 跨 origin 冲突会**停掉**订阅，PG 18 无自动解决策略 |

## 怎么观察、怎么验证

### 用 SQL 接口直接看解码结果

不需要搭订阅就能看到解码器眼里的东西。`pg_logical_slot_peek_changes()` 与 `pg_logical_slot_get_changes()` 的区别就是「看不看」与「看并消费」：

```sql
-- 发布端
SELECT * FROM pg_logical_slot_peek_changes('my_slot', NULL, NULL);
```

- `pg_logical_slot_peek_changes()` 在 `src/backend/replication/logical/logicalfuncs.c:340`
- `pg_logical_slot_get_changes()` 在 `src/backend/replication/logical/logicalfuncs.c:331`
- 两者共享实现 `pg_logical_slot_get_changes_guts()`（`src/backend/replication/logical/logicalfuncs.c:99`），靠 `confirm` 参数区分

**校验技巧**：用 `peek` 反复看同一个 slot，输出应该完全一样；如果每查一次结果就变了，说明你误用了 `get`——它会推进 slot 位置，订阅端就丢数据了。这是排查「订阅端数据莫名少一段」的第一站。

另外 `pg_logical_slot_get_changes_guts()` 里的 `binary` 参数决定返回文本还是二进制，和 `CREATE SUBSCRIPTION ... WITH (binary = ...)` 是两回事：前者是 SQL 函数的返回格式，后者是订阅端表数据的传输格式。

### 用 test_decoding 看解码层的中间态

`test_decoding` 插件输出的是「解码器看到的 change」，比 pgoutput 少一层协议封装，适合排查「到底解出来了没有」：

```sql
SELECT plugin FROM pg_create_logical_replication_slot('debug_slot', 'test_decoding');
SELECT * FROM pg_logical_slot_peek_changes('debug_slot', NULL, NULL);
```

如果 test_decoding 能看到、`pgoutput` 看不到，那问题在 publication 过滤或动作配置，不在 WAL。

### 用 pg_stat_subscription 看 apply 端

```sql
-- 订阅端
SELECT subname, received_lsn, latest_end_lsn,
       latest_end_time, apply_error
FROM pg_stat_subscription;
```

`received_lsn` 停了而 `latest_end_lsn` 追不上 = apply worker 卡住或报错。`apply_error` 有值就直接看错误。

冲突计数看 `pg_stat_subscription_stats`：

```sql
SELECT subname, conflicts_detected
FROM pg_stat_subscription_stats;
```

### 用 WAL 工具确认「WAL 里到底有什么」

```shell
# 看某个 LSN 附近的 WAL 记录类型
pg_waldump -s 0/1000000 -n 20 pg_wal/000000010000000000000001
```

看到 `rmgr: Heap2` / `Transaction` 才说明 DML 真的写进 WAL 了；只有 `Heap2` 没有 `Transaction` 说明事务没提交，逻辑复制也不会发。

### 端到端跑通

```sql
-- 发布端
CREATE PUBLICATION pub FOR TABLE t;
-- 订阅端
CREATE SUBSCRIPTION sub CONNECTION 'host=pub port=5432 dbname=app user=repl'
  PUBLICATION pub WITH (copy_data = false, streaming = parallel);
```

`copy_data = false` 让首次订阅只走增量，方便单独观察增量链路；确认增量没问题后再单独验证存量同步。

## 取舍与代价

**逻辑复制 vs 物理复制**

物理复制传的是数据页，订阅端是备库：延迟低、DDL 自动跟随、不能按表按列过滤、不能跨版本大版本升级、要占一份完整存储。逻辑复制传的是行变更：可以按表按列过滤、可以做异构、跨大版本相对容易，但要自己管 schema 一致性、长事务会拖住源端 vacuum。

**逻辑复制 vs 双向复制**

双向复制靠 origin 机制避免回环：每个订阅有自己的 origin（`CREATE SUBSCRIPTION ... WITH (origin = '...')`），源端发现变更的 origin 就是自己时直接过滤掉（`FilterByOrigin()`，`src/backend/replication/logical/decode.c:574`）。

代价是**冲突检测成为日常运维负担**，因为现在有两条写入路径。

**pgoutput vs 第三方插件**

原生 pgoutput 稳、协议标准、支持并行 apply，但不传 DDL。第三方插件（pglogical、PolarDB 扩展等）能补 DDL，代价是引入非标准协议或非标准行为，升级时得跟着插件走。

**streaming vs 非 streaming**

非 streaming 简单、原子性直观，但大事务会顶爆内存并拖慢整个 slot。streaming 解开大事务的内存瓶颈，代价是订阅端要落临时文件、且 abort 的事务做了无用功。

## 坑与校验清单

1. **schema 必须一致**。协议传 OID + 按位置排的列值，不一致不会报错，只会解出错的列值。校验办法：订阅端 `SELECT count(*)` 对比发布端，再抽查几行的值分布，而不是只看行数。

2. **别用 `pg_logical_slot_get_changes()` 排查问题**。它会消费 slot。要反复看就用 `peek`。

3. **长事务是头号生产事故**。发布端定期查 `pg_replication_slots` 的 `xmin` / `catalog_xmin`，配合 `pg_stat_activity` 找长事务。

4. **UPDATE / DELETE 需要 replica identity**。没有主键也没有唯一约束时，PG 默认只把「被改列的旧值」放进 WAL，订阅端可能定位不到行；此时 UPDATE/DELETE 会报错或产生冲突。建 `REPLICA IDENTITY FULL` 或加主键。校验：

   ```sql
   SELECT relname, relreplident
   FROM pg_class WHERE relname = 't';
   -- relreplident: 'd'=default 'f'=full 'i'=index 'n'=nothing
   ```

5. **不要在订阅端做本地写入**。本地写会制造 origin 不同的行，下一轮就可能触发 `update_origin_differs` 冲突。要本地写就用独立的表或独立的复制通道。

6. **确认 publication 的动作范围**。默认 `publish` 是 `insert, update, delete, truncate`，但如果你建 publication 时改了，`pubupdate` 为假时源端的 UPDATE 在解码阶段就被丢掉了，订阅端根本收不到——不是延迟，是没有。

7. **分区表的路由**。发布端改的是分区父表，订阅端若分区结构不一致，`apply_handle_tuple_routing()` 会失败。

8. **`pg_stat_subscription` 的 `latest_end_lsn` 才是真实进度**。`received_lsn` 只说明「收到了」，不代表「落库了」。

## 小结

逻辑复制的数据面可以概括成一条流水线：**WAL 里的存储操作 → ReorderBuffer 里攒成事务 → output plugin 变成协议字节 → 订阅端 apply worker 变成本地行**。

四个中间形态各解决一个问题：WAL 记录提供真相，ReorderBuffer 提供事务边界，output plugin 提供可配置过滤，apply worker 提供落地。四条一致性边界——原子性、顺序、快照、冲突——全部是这条流水线的自然推论，而不是额外保证。

理解了这个核心机制，剩下的都是配置问题：replica identity、publication 动作集、streaming 模式、以及对长事务的监控。

# reference

1.http://mysql.taobao.org/monthly/2025/03/01/
2. PostgreSQL 18 源码 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`
3. PostgreSQL 官方文档 `logical-replication.sgml`、`logicaldecoding.sgml`（随源码 `doc/src/sgml/`）
