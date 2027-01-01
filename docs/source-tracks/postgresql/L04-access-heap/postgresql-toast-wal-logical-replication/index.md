---
description: "TOAST 与普通表的五项行为差异(共享语义/可见性/MVCC 耦合/VACUUM 跟随/按需读取),以及对 WAL 与逻辑复制的内核影响:WAL 放大系数、pgoutput 的 'u' 标记、订阅端未变列取本地值。全部对 REL_18_7 源码。"
tldr: "TOAST 是主表的影子分身:未变大列跨版本共享 chunk 行(memcmp 指针即判定)。WAL 因此双面——变大列放大几十万条记录,不变则零成本;逻辑复制打 'u' 标记,订阅端未变列取本地值,updatedCols 因此不精确。"
difficulty: 3
---

# PostgreSQL TOAST 与内核模块:和普通表差在哪,以及它对 WAL、逻辑复制动了什么

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,TOAST 行为语义与 WAL/逻辑复制影响分析,结合 PostgreSQL 18.7(REL_18_7)源码 | 2026-12-10 |

> 本文与 [TOAST 机制源码级深度拆解](../postgresql-toast-deep-dive/index.html) 是分工关系:那篇负责**格式层**——varlena 四种 header、18 字节指针、四种 attstorage、压缩引擎,读到「一个值怎么被拆出去」为止;这篇从「拆出去之后」讲起:**TOAST 表和普通表的行为差在哪、这些差异如何传导到 WAL 与逻辑复制**。同阶段前文:
>
> - [读一行的全过程](./postgresql-read-a-row-deep-dive/index.html)——detoast 发生在行读出的哪一步,那篇有完整链路
> - [同一条 DML,订阅端 apply 和客户端执行差在哪](../../L14-replication-logical/postgresql-apply-vs-client-dml/index.html)——本文 §6 订阅端行为的前提
> - [WAL 记录类型完全指南](../../L09-xlog/postgresql-wal-record-types/index.html)——本文 §5 说「toast 行就是普通 heap 记录」,rmgr 层面在那篇

## 0. 三个现象,一个根源

先摆三个可以在自己库上复现的现象:

1. 给一张有 2GB bytea 大字段的表 `UPDATE` 那个大字段,WAL 瞬间暴涨几个 GB;而更新同一行的 `smallint` 备注列,WAL 几乎纹丝不动——**同一张表,两种 UPDATE,WAL 差了四个数量级**。
2. 逻辑复制订阅端抓包(或看 `pgoutput` 解码),UPDATE 消息里某些大列**根本没有值**,只有一个单字节的 `'u'`。
3. 某人手工清理了 `pg_toast.pg_toast_16418` 表,之后全库到处冒 `missing chunk number 0 for toast value ...`,所有带大字段的查询全炸。

三个现象互不相干?不——它们是同一个设计的三个侧面:**TOAST 不是一张「存大值的表」,而是主表的「影子分身」**。它的行没有独立的生命周期(§3),它的写入没有专属的 WAL 类型(§5),它的值在复制协议里可以被替换成一个标记(§6)。本文就把这三层逐一拆开。

**一句话主旨**:TOAST 的全部行为差异都源于一条机制——**大值被拆成 chunk 行存进影子表,主表元组里只留 18 字节指针,而指针是可以跨版本共享的**;共享语义解释了 WAL 的双面性(变大列放大、不变则免费),「主表版本持有指针」解释了 MVCC 与 VACUUM 的耦合,「指针即可判定未变」解释了逻辑复制为什么能只发一个 `'u'`。

**读者起点**:知道 TOAST 的存在、读过格式层深挖篇更好(没读也能跟上,本文不依赖 header 位图)。**读完你能拿到**:五项行为差异对照表、WAL 放大的定量账、逻辑复制 unchanged-toast 的端到端链路(发布端 → 协议 → 订阅端)、一张「哪些内核模块被 TOAST 摸过」的清单。

---

## 1. 为什么会有 TOAST:三句话

完整的动机与格式细节在深挖篇,这里只钉住三句因果,后面全部推论从这三句出发:

1. **页有上限**:块大小 BLCKSZ 默认 8KB,堆元组必须完整放进一个页,不许跨页;
2. **值没上限**:varlena 类型(text/bytea/jsonb/数组/numeric)理论可到 1GB;
3. **矛盾必须解**:要么允许跨页(改整个页/缓冲/恢复体系,代价不可接受),要么把放不下的部分**搬出去**——TOAST 选了后者:超限值切成 chunk 行,存进一张系统自动建的影子堆表(`pg_class.reltoastrelid` 指过去,`src/include/catalog/pg_class.h:CATALOG`),主表元组里只留指针。

关键量级:chunk 大小不是拍脑袋,是从「一页放得下 4 个 chunk 元组」倒推的(`src/include/access/heaptoast.h:EXTERN_TUPLES_PER_PAGE`):

```c
// src/include/access/heaptoast.h:70-89
/*
 * When we store an oversize datum externally, we divide it into chunks
 * containing at most TOAST_MAX_CHUNK_SIZE data bytes.  This number *must*
 * be small enough that the completed toast-table tuple (including the
 * ID and sequence fields and all overhead) will fit on a page.
 * The coding here sets the size on the theory that we want to fit
 * EXTERN_TUPLES_PER_PAGE tuples of maximum size onto a page.
 *
 * NB: Changing TOAST_MAX_CHUNK_SIZE requires an initdb.
 */
#define EXTERN_TUPLES_PER_PAGE	4	/* tweak only this */

#define EXTERN_TUPLE_MAX_SIZE	MaximumBytesPerTuple(EXTERN_TUPLES_PER_PAGE)

#define TOAST_MAX_CHUNK_SIZE	\
	(EXTERN_TUPLE_MAX_SIZE -							\
	 MAXALIGN(SizeofHeapTupleHeader) -					\
	 sizeof(Oid) -										\
	 sizeof(int32) -									\
	 VARHDRSZ)
```

8KB 页上 `TOAST_MAX_CHUNK_SIZE` 算出来约 1996 字节(去掉了元组头、chunk_id 的 Oid、chunk_seq 的 int32、varlena 头)。记住这个数,§5 的 WAL 账要用。**改这个宏要 initdb**——chunk 边界写进了物理格式,这是第一个「TOAST 影响内核」的证据:它的设计决定比普通表更难改。

---

## 2. TOAST 表 vs 普通表:五项行为差异

「TOAST 表也是堆表,凭什么说是影子分身?」逐项对照就清楚了。

### 2.1 结构:三列固定 schema,只有一个索引

普通表 schema 由用户定,想建几个索引建几个;TOAST 表固定三列(`chunk_id` OID、`chunk_seq` int32、`chunk_data` bytea),配唯一索引 `(chunk_id, chunk_seq)`,没有也没有必要有第二个索引——它只有一种访问模式:「按值取全部 chunk」。同一张用户表可以有任意多列被 TOAST,每列的每个值有自己的 `chunk_id`(一个 OID),所以 **chunk 行是「值的从属」,不是「行的从属」**——这是下面 2.2 共享语义的结构基础。

### 2.2 生命周期:行属于「值+版本组合」,可跨版本共享

这是与普通表**最本质**的区别。普通表 UPDATE 必写新元组版本,新版本与旧版本是两行,各自独立存在到 vacuum;TOAST 行不是——看内核怎么决定旧 chunk 行的去留(`src/backend/access/table/toast_helper.c:toast_tuple_init`):

```c
// src/backend/access/table/toast_helper.c:69-98
			/*
			 * If the old value is stored on disk, check if it has changed so
			 * we have to delete it later.
			 */
			if (att->attlen == -1 && !ttc->ttc_oldisnull[i] &&
				VARATT_IS_EXTERNAL_ONDISK(old_value))
			{
				if (ttc->ttc_isnull[i] ||
					!VARATT_IS_EXTERNAL_ONDISK(new_value) ||
					memcmp(old_value, new_value,
						   VARSIZE_EXTERNAL(old_value)) != 0)
				{
					/*
					 * The old external stored value isn't needed any more
					 * after the update
					 */
					ttc->ttc_attr[i].tai_colflags |= TOASTCOL_NEEDS_DELETE_OLD;
					ttc->ttc_flags |= TOAST_NEEDS_DELETE_OLD;
				}
				else
				{
					/*
					 * This attribute isn't changed by this update so we reuse
					 * the original reference to the old value in the new
					 * tuple.
					 */
					ttc->ttc_attr[i].tai_colflags |= TOASTCOL_IGNORE;
					continue;
				}
			}
```

判定就是一次 **18 字节指针的 memcmp**:新旧版本的指针逐字节相同(= 指向同一批 chunk 行)→ 新版本**复用原引用**,什么都不做;不同(= 列真的变了)→ 标记旧 chunk 行待删,收尾时删除(`src/backend/access/table/toast_helper.c:toast_tuple_cleanup` 的 `toast_delete_datum`)。

推论:UPDATE 一行时**只改小列**,大列的 chunk 行一个字节都不动,新旧版本指向同一批 chunk;普通表做不到这一点——它的未变列在新版本里也要**物理重写一份**(元组是整行存储的)。宽表 + 大字段 + 高频小列更新的场景里,TOAST 的这个语义是数量级的差异,§5 会把它落到 WAL 账上。

写入侧的入口负责「删旧建新」的对称操作(`src/backend/access/heap/heaptoast.c:heap_toast_insert_or_update`):

```c
// src/backend/access/heap/heaptoast.c:77-96
/* ----------
 * heap_toast_insert_or_update -
 *
 *	Delete no-longer-used toast-entries and create new ones to
 *	make the new tuple fit on INSERT or UPDATE
 *
 * Inputs:
 *	newtup: the candidate new tuple to be inserted
 *	oldtup: the old row version for UPDATE, or NULL for INSERT
 *	options: options to be passed to heap_insert() for toast rows
 * Result:
 *	either newtup if no toasting is needed, or a palloc'd modified tuple
 *	that is what should actually get stored
 *
 * NOTE: neither newtup nor oldtup will be modified.  This is a change
 * from the pre-8.1 API of this routine.
 * ----------
 */
HeapTuple
heap_toast_insert_or_update(Relation rel, HeapTuple newtup, HeapTuple oldtup,
```

注意签名里的 `oldtup`:UPDATE 路径传旧行进来(对比 `heapam.c:heap_prepare_insert` 的 INSERT 传 NULL),2.2 的 memcmp 共享判定才有依据。

### 2.3 可见性:没有 SQL 身份

普通表的行可以被 SELECT/WHERE/索引直查;TOAST 行:不在 search_path、没有用户可建的二级索引、`SELECT` 它们的 chunk 数据只有 superuser 强行 `pg_toast.pg_toast_XXXX` 才做得到(而且读出来是分片,不是逻辑值)。它暴露给 SQL 层的唯一形态是主表里的**逻辑值**——由 `detoast_attr` 在需要时取回重组(`src/backend/access/common/detoast.c:detoast_attr`):

```c
// src/backend/access/common/detoast.c:124-135
struct varlena *
detoast_attr(struct varlena *attr)
{
	if (VARATT_IS_EXTERNAL_ONDISK(attr))
	{
		/*
		 * This is an externally stored datum --- fetch it back from there
		 */
		attr = toast_fetch_datum(attr);
		/* If it's compressed, decompress it */
		if (VARATT_IS_COMPRESSED(attr))
		{
```

「按需」二字是重点:查询不涉及大列时零 detoast 成本;涉及且只取部分(如 `substring`)时还有按 chunk 范围的切片读(`heap_fetch_toast_slice`)。普通表的列没有这种「物理上延迟物化」的能力。

### 2.4 MVCC:行删不删,主表说了算

普通表行的死亡由 MVCC 规则决定:对所有快照不可见 + vacuum 清理,时间表归自己。TOAST 行**没有自己的可见性资格**——chunk 行头上有 xmin/xmax,但没有任何快照机制保证「旧版本的 chunk 还在」;真正的约定是:**只要还有主表元组版本持有指针,chunk 行就必须存在**。破坏约定的后果是那个著名报错(`src/backend/access/heap/heaptoast.c:heap_fetch_toast_slice`):

```c
// src/backend/access/heap/heaptoast.c:795-799
		ereport(ERROR,
				(errcode(ERRCODE_DATA_CORRUPTED),
				 errmsg_internal("missing chunk number %d for toast value %u in %s",
								 expectedchunk, valueid,
								 RelationGetRelationName(toastrel))));
```

所以「手工清 pg_toast」等于捅穿所有主表版本的指针——现象 3 的全部解释。也正因这个约定,VACUUM 被设计成**跟随主表**:vacuum 主表时顺带处理对应 TOAST 表(参数 `process_toast`,`src/backend/commands/vacuum.c:ExecVacuum`,默认开;autovacuum 同样成对跑)。普通表没有这种「 vacuum 成对跟随」的关系。

### 2.5 汇总对照表

| 维度 | 普通表 | TOAST 表 |
| --- | --- | --- |
| schema | 用户定义 | 固定三列 (chunk_id, chunk_seq, chunk_data) |
| 行的身份 | 逻辑行,用户可见 | 值的物理分片,SQL 层不可见 |
| 索引 | 任意多个 | 恰一个:(chunk_id, chunk_seq) 唯一索引 |
| UPDATE | 必写新元组版本,未变列也物理重写 | 未变列 memcmp 指针即共享,零物理复制 |
| 行的死亡 | 自己的 MVCC 时间表 | 主表版本全部不持指针后才能删 |
| VACUUM | 独立进行 | 跟随主表成对进行(process_toast) |
| 读成本 | 整行随页读出 | 按需 detoast,可切片;未选中则零成本 |
| 写放大 | 一条记录 | 1GB 值 ≈ 数十万条 chunk 记录(§5) |

---

## 3. 对 WAL 的影响:一纸账本

TOAST **没有专属的 WAL 资源管理器**。chunk 行的插入、删除就是普通的 heap insert/delete 记录——这意味着账很好算,也好很坏,取决于你做的是哪种操作。

**变大列(INSERT 大值 / UPDATE 大列的值)**:`heap_toast_insert_or_update` 把 1GB 的值按 ~1996 字节切成约 52.7 万个 chunk 行,每行一条 RM_HEAP insert 记录;若是 UPDATE 替换旧值,再加同等量级的 chunk delete(实际由 vacuum 兜底或即时删,视 `toast_delete_datum` 的时机)。主表那头只有一条 update 记录(18 字节指针版元组)。**WAL 放大系数 = chunk 数量级,几十万倍于主表记录**——这就是现象 1 前半句。顺带的二级效应:TOAST 表页同样产生 full-page image(checkpoint 后首次改页),放大再加一截。

**不变大列(UPDATE 只动小列)**:2.2 的 memcmp 命中 `TOASTCOL_IGNORE`,chunk 行零操作,主表一条记录。对比普通表的假想世界(如果没有 TOAST,宽行整行存储):每次小列更新也要物理重写整行,WAL 与页密度都会被大列拖垮。TOAST 在这里把「大列不变」的成本降到**指针级别**——现象 1 后半句。

**压缩的间接作用**:EXTENDED 策略下值先压缩再外置,chunk 里存的是压缩字节,WAL 记录的也是压缩字节——压缩率直接决定 WAL 放大的绝对量。这也是大字段列选 `lz4`/`pglz` 时必须算的一笔账:压缩省的不仅是磁盘,还有等比例的 WAL 与网络(逻辑复制同理,§6)。

一句话:**TOAST 让 WAL 的形状跟着「大列变不变」走,而不是跟着「行变不变」走**。容量规划与 WAL 归档预算里,带大字段的表要单独建模。

---

## 4. 对执行器与索引的连带(简短)

在进入逻辑复制前,把另外两个被摸过的模块快速过一遍:

- **索引**:B-tree 条目里**不会出现外置值**——索引插入前 detoast;超长索引键只能靠压缩(且有 `TOAST_INDEX_TARGET` 上限,`src/include/access/heaptoast.h:TOAST_INDEX_TARGET`),压不动就报 `index row size` 错误。这就是「大字段别建索引」的底层原因:不是慢,是物理放不下。
- **执行器与内存**:detoast 是**全量 palloc**——读一个 1GB 列就是一次 1GB 内存分配,`work_mem` 管不了它(它不是排序内存);表达式里对同一大值反复求值会反复 detoast(除非算子层缓存)。slice 读(`heap_fetch_toast_slice`)是 PG 给 `substring` 这类只取部分的函数开的口子,只拉需要的 chunk 区间。

---

## 5. 对逻辑复制的影响:unchanged-toast 端到端

这是 TOAST 影响最远的一个模块。问题:逻辑复制把「变更」从 WAL 解码再发给订阅端,UPDATE 的 new tuple 里那个 2GB 大列怎么办?把值原样发过去,带宽与解码内存都不可承受;不发,订阅端又必须知道「这列没变」。内核的答案是**三段式**:

### 5.1 发布端:外置即视为未变,打一个 'u'

pgoutput 组装 tuple 时,遇到「外置在盘上的 datum」直接替换成单字节标记(`src/backend/replication/logical/proto.c:logicalrep_write_tuple`):

```c
// src/backend/replication/logical/proto.c:812-821
		if (att->attlen == -1 && VARATT_IS_EXTERNAL_ONDISK(values[i]))
		{
			/*
			 * Unchanged toasted datum.  (Note that we don't promise to detect
			 * unchanged data in general; this is just a cheap check to avoid
			 * sending large values unnecessarily.)
			 */
			pq_sendbyte(out, LOGICALREP_COLUMN_UNCHANGED);
			continue;
		}
```

标记的定义(`src/include/replication/logicalproto.h:LOGICALREP_COLUMN_UNCHANGED`):

```c
// src/include/replication/logicalproto.h:97-97
#define LOGICALREP_COLUMN_UNCHANGED	'u'
```

注释里的「**cheap check**」值得逐字理解:内核**不承诺**检测所有未变数据——它只利用了 TOAST 指针的天然性质(§2.2:未变的列在新版本里保留原指针,所以「外置在盘上」几乎等价于「本事务没动它」)。三个推论:

- **inline 存放的大值**(EXTENDED 压缩后放得下的、或 PLAIN 策略列)不会被标记,照常全文发送——「大」和「外置」是两回事,协议只认后者;
- **EXPLICIT 外置列即使本次真变了**,新值也是新 chunk(新指针),发送端照发新值——'u' 只在「指针没换」时出现,语义安全;
- **INSERT 永远不带 'u'**:INSERT 没有旧行,一切值都是新写;只有 UPDATE(new tup 相对 old tup)才可能出现。

### 5.2 协议与解码端:'u' 就是终点

解码器(walsender 进程)**从不回头读 TOAST 表**——读主表的影子表要处理 MVCC 可见性与锁,而解码上下文两者都缺。协议层的处理就是把 'u' 原样送达(`src/backend/replication/logical/proto.c:logicalrep_read_tuple`):

```c
// src/backend/replication/logical/proto.c:890-892
			case LOGICALREP_COLUMN_UNCHANGED:
				/* we don't receive the value of an unchanged column */
				break;
```

这一段是 §6 结论的钥匙:**发布端不读、解码端不读、值不在网上传**。带大字段的表,UPDATE 复制的带宽成本被压到「变化的那些列」。

### 5.3 订阅端:未变列取本地值

apply worker 收到 UPDATE 后,把本地找到的旧行(`srcslot`)整行拷进新 slot,**远程消息里没出现的列就留着本地值**(`src/backend/replication/logical/worker.c:slot_modify_data`):

```c
// src/backend/replication/logical/worker.c:902-920
static void
slot_modify_data(TupleTableSlot *slot, TupleTableSlot *srcslot,
				 LogicalRepRelMapEntry *rel,
				 LogicalRepTupleData *tupleData)
{
	int			natts = slot->tts_tupleDescriptor->natts;
	int			i;

	/* We'll fill "slot" with a virtual tuple, so we must start with ... */
	ExecClearTuple(slot);

	/*
	 * Copy all the column data from srcslot, so that we'll have valid values
	 * for unreplaced columns.
	 */
	Assert(natts == srcslot->tts_tupleDescriptor->natts);
	slot_getallattrs(srcslot);
	memcpy(slot->tts_values, srcslot->tts_values, natts * sizeof(Datum));
	memcpy(slot->tts_isnull, srcslot->tts_isnull, natts * sizeof(bool));
```

注释原文「valid values **for unreplaced columns**」——'u' 列的最终归宿是**订阅端自己的现有值**,而且保留的还是它本地的 TOAST 指针(本地 chunk 行不动,连本地 TOAST 表都省了写入)。

### 5.4 连带效应:updatedCols 不精确

同一条 UPDATE 的处理里有一段注释,把协议层省略的代价写在了明面上(`src/backend/replication/logical/worker.c:apply_handle_update`):

```c
// src/backend/replication/logical/worker.c:2619-2626
	/*
	 * Populate updatedCols so that per-column triggers can fire, and so
	 * executor can correctly pass down indexUnchanged hint.  This could
	 * include more columns than were actually changed on the publisher
	 * because the logical replication protocol doesn't contain that
	 * information.  But it would for example exclude columns that only exist
	 * on the subscriber, since we are not touching those.
	 */
```

协议只传「值,或 'u',或 NULL」,不传「这条 UPDATE 在发布端改了哪几列」的位图;订阅端把所有非 'u' 列都记为「被更新」。后果:**订阅端的行级 UPDATE 触发器会开火(这没问题),但** `UPDATE OF col` **这种按列触发的触发器可能误触发**——发布端明明只改了 A 列,订阅端 B 列因为没被标 'u'(比如它是 inline 的小列)也会出现在 updatedCols 里。订阅端有按列触发器的人要把它记进运行手册。

### 5.5 汇总:复制链路上每一站的 TOAST 行为

| 站点 | 对 TOAST 做什么 | 源码 |
| --- | --- | --- |
| 发布端执行 UPDATE | 未变大列保留指针,零 chunk 操作 | `toast_helper.c:toast_tuple_init` |
| WAL | chunk 变化才有记录;'u' 场景零 TOAST WAL | §3 |
| 解码(walsender) | 不读 TOAST 表,外置值不展开 | `proto.c:logicalrep_write_tuple` |
| 网络协议 | 'u' 单字节替代整个值 | `logicalproto.h:LOGICALREP_COLUMN_UNCHANGED` |
| 订阅端 apply | 未变列取本地值,本地 chunk 行不动 | `worker.c` |
| 初拷贝(tablesync) | 不走协议标记,COPY 全量真值 | (复制初建路径) |

这张表顺带回答一个高频疑问:**为什么逻辑复制订阅端偶尔报「invalid memory alloc request size」这类大值错误?** 初拷贝与增量路径对大值的处理完全不同(COPY 直传 vs 协议标记),订阅端本地值损坏或行缺失时,'u' 语义会把本地值继续用下去——监控大字段表的数据一致性,不能只看 apply 有没有报错。

---

## 6. 对其他内核模块的扫描清单

| 模块 | TOAST 摸了哪里 | 一句话 |
| --- | --- | --- |
| 缓冲管理 | chunk 页挤占 buffer 池 | 大值扫描会把热页冲出共享缓冲 |
| VACUUM/autovacuum | 成对跟随主表(process_toast) | toast 表膨胀要查主表 autovacuum 参数 |
| 崩溃恢复 | chunk 记录无专属类型,按普通 heap 重放 | 无特殊恢复路径,但量大则恢复时间被拖长 |
| pg_upgrade/物理复制 | 物理格式原样搬运 | 感知不到 TOAST 存在 |
| 监控 | pg_toast 表藏在 pg_class(reltoastrelid) | 膨胀告警别漏了 pg_toast_% 前缀 |

---

## 7. 实践清单

**设计与容量**

1. 大字段列显式定 `STORAGE` 与压缩策略:`EXTERNAL`(省 CPU、切片友好)vs `EXTENDED`(省空间省 WAL,`lz4` 通常优于 `pglz`);压缩率 × chunk 数 = WAL/网络的真实预算(§3)。
2. 常更新的窄列与大字段列放同一张表没问题——这正是 TOAST 共享语义的红利场景;反过来,**高频更新大列本身**是 WAL 放大的根源,业务上避免整值替换(改用分段/追加模型)。
3. 监控把 `pg_toast.*` 纳入膨胀与磁盘告警,别只盯用户表(§6)。
4. 永远不要手工 DML `pg_toast` 表;`missing chunk number` 一旦出现,先比对 `pg_dump` 完整性再谈修复(§2.4)。

**逻辑复制**

5. 发布端大字段用 `EXTERNAL`+压缩,'u' 标记只在「外置+指针未变」时生效,inline 大值照发全量(§5.1)。
6. 订阅端有 `UPDATE OF col` 触发器的,意识到 updatedCols 可能偏宽(§5.4);按列精确触发不可依赖协议。
7. 订阅端本地大列值的一致性监控:增量 apply 永远信任本地未变值,'u' 不校验(§5.5);初拷贝后抽样比对大列哈希。
8. 复制身份(REPLICA IDENTITY)别设在大字段列上——旧行镜像同样走协议,大列作键等于每条 UPDATE 全量发它。

---

## 8. 核心机制总结

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| TOAST 为什么存在 | 页 8KB 上限 × varlena 1GB 上限,chunk 外置 | `src/include/access/heaptoast.h:EXTERN_TUPLES_PER_PAGE` |
| 和普通表最大的区别 | 未变大列跨版本共享 chunk 行(指针 memcmp) | `src/backend/access/table/toast_helper.c:toast_tuple_init` |
| 谁负责删旧 chunk | 值真变才标 `NEEDS_DELETE_OLD`,收尾删除 | `src/backend/access/table/toast_helper.c:toast_tuple_cleanup` |
| TOAST 行什么时候不能删 | 还有主表版本持指针;否则 missing chunk | `src/backend/access/heap/heaptoast.c:heap_fetch_toast_slice` |
| WAL 有专属记录类型吗 | 没有:chunk 就是普通 heap insert/delete | `src/backend/access/heap/heapam.c:heap_prepare_insert` / `src/backend/access/heap/heapam.c:heap_update` |
| WAL 双面性 | 变大列放大 ~chunk 数;不变则零成本 | §3,根子在共享语义 |
| 复制怎么不发大值 | 外置即打 'u',协议单字节替代 | `proto.c:logicalrep_write_tuple`、`logicalproto.h:LOGICALREP_COLUMN_UNCHANGED` |
| 订阅端 'u' 列的值哪来 | 本地现有行整行拷入,未替换列留本地 | `worker.c` |
| 为什么订阅端按列触发器可能误触发 | 协议不含「发布端改了哪列」位图 | `worker.c` |
| 索引为什么不存外置值 | 插入前 detoast,超长只能压缩 | `src/include/access/heaptoast.h:TOAST_INDEX_TARGET` |

---

## 9. 结尾:带走的产物与下一篇

带走三样:五项行为差异对照表(§2.5,核心是 memcmp 共享语义)、WAL 一纸账(§3,形状跟「大列变不变」走)、unchanged-toast 端到端链路(§5,发布端打标 → 协议单字节 → 订阅端取本地值)。

回头看三个开场现象,现在都有了出处:WAL 的四数量级波动是 chunk 记录的放大系数(§3);`'u'` 是发布端 18 字节指针的免费未变判定(§5.1);`missing chunk number` 是捅穿了「主表版本持指针」的约定(§2.4)。**TOAST 的每一个跨界行为,追到底都是同一个指针语义**——这也是把它称为「影子分身」而不是「大值仓库」的原因。

顺着读:格式层的完整拆解(varlena header、指针字段、压缩状态机)在[TOAST 机制源码级深度拆解](../postgresql-toast-deep-dive/index.html);detoast 在读行链路里的位置在[读一行的全过程](./postgresql-read-a-row-deep-dive/index.html);本文 §5 的订阅端行为,配合[订阅端 apply 与客户端执行差在哪](../../L14-replication-logical/postgresql-apply-vs-client-dml/index.html)食用更完整。
