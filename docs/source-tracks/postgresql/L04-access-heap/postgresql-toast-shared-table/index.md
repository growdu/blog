---
description: "在一个真跑的 PostgreSQL 18.7 上验证「一张主表只有一张 TOAST 表」:reltoastrelid 的关联与为 0 的反例、一行两个大字段在 TOAST 表里的真实行、chunk_id 是 OID、每块 1996 字节、先压缩再外置的决策、分区表的每分区一张——全部对着 REL_18_7 源码落点。"
tldr: "一张主表最多一张 TOAST 表(无可 TOAST 列的表一张也没有);多个大字段、多行数据共用它,靠 chunk_id(OID)区分值、chunk_seq 区分块;写入时先压缩后外置,目标是整条元组缩到 TOAST_TUPLE_TARGET,不是逐字段判断;分区表每个分区各有一张。"
difficulty: 3
---

# TOAST：多列共用一张 TOAST 表

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿,在真机 PostgreSQL 18.7 上验证主表与 TOAST 表的一对一关联、chunk_id/chunk_seq 的组织方式与写入决策流,对照 REL_18_7 源码 | 2026-12-17 |

> TOAST 的字节级机制——四种 varlena header、18 字节外部指针的
> 逐字段拆解——已有[TOAST 机制源码级深度拆解](../postgresql-toast-deep-dive/index.html)
> 一篇负责,1800 行,是本合集的机制正本。这篇回答一个更具体的问题:
> **一张表有多个大字段时,TOAST 表里到底是什么样子**。所有实验都在
> 一台真跑的 18.7 上做,输出原样照录。前置:
>
> - [TOAST 机制源码级深度拆解](../postgresql-toast-deep-dive/index.html)——TOAST 指针的字节布局在它 §三,本文不再拆字节
> - [TOAST 与内核模块](../postgresql-toast-wal-logical-replication/index.html)——TOAST 对 WAL 和逻辑复制的额外动作
> - [读一行数据源码级深度拆解](../postgresql-read-a-row-deep-dive/index.html)——主表元组怎么被读出来,外置字段在哪一步被还原

## 0. 先立三个事实

实验从三个 SQL 开始,结论都写在输出里。

**事实一:关联就一条引用。**`pg_class.reltoastrelid` 指向 TOAST
表,没有别的登记(字段定义见
`src/include/catalog/pg_class.h:75`,默认值就是 0):

```sql
SELECT c.oid, c.relname, c.reltoastrelid, t.relname AS toast_table
FROM pg_class c LEFT JOIN pg_class t ON t.oid = c.reltoastrelid
WHERE c.relname = 'documents';
```

```text
  oid  |  relname  | reltoastrelid |  toast_table   | toast_ns
-------+-----------+---------------+----------------+----------
 65662 | documents |         65666 | pg_toast_65662 | pg_toast
```

TOAST 表的名字就是 `pg_toast_<主表oid>`,住在 `pg_toast` 命名空间。

**事实二:一张也没有的情况也存在。**没有任何可 TOAST 列的表,
`reltoastrelid` 是 0——「最多对应一张」的上限话里藏着这个零:

```text
  relname   | reltoastrelid
------------+---------------
 documents  |         65666
 plain_ints |             0
```

**事实三:唯一索引就是 `(chunk_id, chunk_seq)`。**TOAST 表不进
`pg_indexes` 视图(它在 pg_toast 命名空间,不是可见模式),要查得
走 `pg_index`:

```sql
SELECT pg_get_indexdef(indexrelid) FROM pg_index
WHERE indrelid = 'pg_toast.pg_toast_65662'::regclass;
```

```text
CREATE UNIQUE INDEX pg_toast_65662_index
  ON pg_toast.pg_toast_65662 USING btree (chunk_id, chunk_seq)
```

唯一索引也在同一函数里创建（`src/backend/catalog/toasting.c:321`
的 `index_create`),名字沿用 `pg_toast_<主表oid>_index`。这三件事
在源码里是一段代码建出来的:`src/backend/catalog/toasting.c:200-218`,
TOAST 表的三列在这里逐个注册
（`src/backend/catalog/toasting.c:205-214`,`chunk_id` 是 OID、
`chunk_seq` 是 int4、`chunk_data` 是 bytea),并且三列全部强制
`TYPSTORAGE_PLAIN`。注释里有一句著名的自我提醒
（`src/backend/catalog/toasting.c:222-225`):

```c
// src/backend/catalog/toasting.c:218-225
	/*
	 * Ensure that the toast table doesn't itself get toasted, or we'll be
	 * toast :-(.  This is essential for chunk_data because type bytea is
	 * toastable; hit the other two just to be sure.
	 */
	TupleDescAttr(tupdesc, 0)->attstorage = TYPSTORAGE_PLAIN;
	TupleDescAttr(tupdesc, 1)->attstorage = TYPSTORAGE_PLAIN;
	TupleDescAttr(tupdesc, 2)->attstorage = TYPSTORAGE_PLAIN;
```

TOAST 表绝不能被 TOAST,否则递归无解——所以三列全用最朴素的存储
方式。建表入口是 `NewRelationCreateToastTable`
（`src/backend/catalog/toasting.c:71`),CREATE TABLE 时由建表
流程顺手调用;`ALTER TABLE` 补建走 `AlterTableCreateToastTable`
（同文件 `:58`)。

## 1. 真机开箱:一行两个大字段,TOAST 表里长什么样

建一张两个大字段列的表,插入三行数据,每行故意用不同的「压缩
友好度」——这一步的取舍下文 §3 细说,先看结果:

```sql
INSERT INTO documents VALUES
  (1, repeat('A', 100000), decode(repeat('DEADBEEF', 12000), 'hex')),
  (2, repeat('B', 100000),
      (SELECT decode(string_agg(md5(random()::text), ''), 'hex')
       FROM generate_series(1, 6250))),            -- 约 100KB 真随机
  (3, (SELECT string_agg(md5(random()::text), '')
       FROM generate_series(1, 6250)), NULL);      -- 约 200KB 随机文本
```

三行各字段的**实际存储尺寸**(`pg_column_size`,按落盘形态计):

```text
 id | content_stored | image_stored
----+----------------+--------------
  1 |           1156 |          563
  2 |           1156 |       100000
  3 |         200000 |
```

此刻 TOAST 表的全部行:

```text
 chunk_id | chunk_seq | data_bytes
----------+-----------+------------
    65673 |         0 |       1996
    65673 |         1 |       1996
    ...（中间省略）...
    65673 |        50 |       1996
    65674 |         0 |       1996
    ...（中间省略）...
    65674 |       100 |      <末块,不满>
```

按 `chunk_id` 分组:

```text
 chunk_id | chunks | total_bytes | last_seq
----------+--------+-------------+----------
    65673 |     51 |      100000 |       50
    65674 |    101 |      200000 |       100
```

这组输出把草稿里的三个断言全部落到了实处,还附送两个草稿没有的
细节:

- **两个 chunk_id,来自两行数据的不同列**:65673 是行 2 的
  `image`(bytea,100 KB),65674 是行 3 的 `content`(text,
  200 KB)。同一张 TOAST 表,列不同、行不同,互不干扰——分区键
  就是 `(chunk_id, chunk_seq)` 那个唯一索引。
- **chunk_id 是 OID,不是普通序号**:取值 65673/65674 紧贴着
  `documents` 的 oid 65662,因为它就是从 TOAST 表自己的 OID
  空间里分配的(`src/backend/access/common/toast_internals.c:233-235`):

```c
// src/backend/access/common/toast_internals.c:232-235
		toast_pointer.va_valueid =
			GetNewOidWithIndex(toastrel,
							   RelationGetRelid(toastidxs[validIndex]),
							   (AttrNumber) 1);
```

- **每块 1996 字节**:`TOAST_MAX_CHUNK_SIZE` 在 8 KB 页的机器上
  就是这个数,公式在
  `src/include/access/heaptoast.h:84-89`——设计目标是每页
  放下 4 条满尺寸的 toast 元组
  (`EXTERN_TUPLES_PER_PAGE = 4`,
  `src/include/access/heaptoast.h:82`),改这个数需要 initdb。

## 2. 同一行,两个字段,两个 chunk_id

上面两行来自不同的行,「同一行两个大字段」的情况再补一帧——
插入行 4,`content` 和 `image` 都填不可压缩数据:

```text
 chunk_id | chunks | total
----------+--------+--------
    65675 |    101 | 200000    -- 行4 的 content
    65676 |     51 | 100000    -- 行4 的 image
```

一行,两个外置字段,TOAST 表里就是两个独立的 chunk_id、两组连续
的 `chunk_seq`。主表元组里,这两个字段各自持有一个 18 字节的
TOAST 指针,互不相干——指针里带着 TOAST 表 OID、chunk_id、原始
长度和存储方式,读的时候按指针逐个还原(字节布局见深度拆解篇
§三)。读取侧对使用者完全透明:

```sql
SELECT id, octet_length(content) AS content_logical,
       octet_length(image) AS image_logical
FROM documents WHERE id = 4;
-- 200000 | 100000   分毫不差地还原
```

还原的入口在 `src/backend/access/common/detoast.c:352` 的
`toast_fetch_datum`:按指针里的 chunk_id 把所有 `chunk_seq`
顺序读回、拼接;只取片段的读取(比如 `substr`)走切边路径
`toast_fetch_datum_slice`(`src/backend/access/common/detoast.c:405`),
不必整段捞回。

## 3. 先压缩,再谈外置:决策不是「超 2KB 就搬」

回到 §1 那三行数据——真正的戏肉在第一行。`repeat('A', 100000)`
原始 100 KB,落盘只有 **1156 字节**:lz4 把重复字符压垮了,压完
塞得进一条堆元组,于是它**根本没进 TOAST 表**(上面 TOAST 表的
全量行里没有它)。100 KB 的字段留在主表行内,以压缩形态存储。

这个实验我第一版设计错了——两列都用了 `repeat` 填充,结果
TOAST 表空空如也。但这个「失败」恰好成了 §3 最好的证物:**TOAST
的决策对象是整条元组的落盘尺寸,不是逐字段判断「超过 2KB 就搬
走」**。流程在
`src/backend/access/heap/heaptoast.c:96` 的
`heap_toast_insert_or_update` 里,大方向是:

1. 先对允许压缩的列做压缩(EXTENDED 列,默认的 text/bytea 都是),
   看整条元组能否缩到 `TOAST_TUPLE_TARGET` 附近;
2. 还超,才把「压缩后仍然大」的列移出线外,按
   `TOAST_MAX_CHUNK_SIZE` 切块写入 TOAST 表(入口 `src/backend/access/common/toast_internals.c:120`
的 `toast_save_datum`,每个值在它这里领 chunk_id);
3. MAIN 列(用户显式指定的「尽量留在行内」)只在最后关头才允许
   外置,阈值另有一档
   （`src/include/access/heaptoast.h:56-61`)。

`TOAST_TUPLE_TARGET` 的定义紧挨着它
（`src/include/access/heaptoast.h:44-50`):一页放 4 条元组
反推出来的尺寸,8 KB 页上约 2 KB。所以草稿里那张「content 压缩
到 5 KB 仍可能 Out-of-Line」的表要说一声:不完全对——压缩到
目标以内就**内联压缩存储**,外置是压缩救不回来时的手段,不是
大字段的默认待遇。

哪个列允许哪种处理,由列的存储策略决定,`pg_attribute.attstorage`
一个字母一列:默认建表 `content`/`image` 都是 `x`(EXTENDED,
压缩+允许外置):

```text
 attname | attstorage
---------+------------
 id      | p
 content | x
 image   | x
```

四个取值(p/e/x/m,定义在
`src/include/catalog/pg_type.h:307` 起)对应的命令是
`ALTER TABLE ... ALTER COLUMN ... SET STORAGE`,想强制某列永不
压缩用 `EXTERNAL`,永不外置用 `PLAIN`(塞不进页时会直接报错),
这四个档的完整行为表在深度拆解篇 §1.2。

## 4. 生命周期补笔:主表删行,TOAST 表跟着清

外置字段的生命周期挂在主行上。删掉行 4,它的两个 chunk_id
随之消失:

```sql
DELETE FROM documents WHERE id = 4;
SELECT count(*) FROM pg_toast.pg_toast_65662 WHERE chunk_id > 65674;
-- 0
```

清理动作在 `heap_toast_insert_or_update` 的兄弟函数
`heap_toast_delete`(`src/backend/access/heap/heaptoast.c:43`)里,
删除主元组时按指针逐个摘 chunk。UPDATE 同理:外置字段没变的行,
TOAST 侧不动;变了的字段,旧 chunk 删、新 chunk 写。所以「TOAST
表膨胀」的常见根源之一就是大字段的频繁小改——每改一次就是一轮
新的 chunk 写入,靠 autovacuum 慢慢回收。

## 5. 边界:分区表的「一对一」是按分区算的

「一张主表对应一张 TOAST 表」在分区表上要精确化:分区母表自己
**没有** TOAST 表,每个分区各有一张——数据最终住在分区里,TOAST
表跟着数据走:

```text
 relname | relkind | reltoastrelid
---------+---------+---------------
 partd   | p       |             0
 partd_1 | r       |         65683
```

`relkind = 'p'`(分区母表)`reltoastrelid` 为 0,分区
`partd_1` 是普通表(`r`),有自己的 65683。排查分区表的大字段
问题时,要去看每个分区的 TOAST 表,别在母表上找。

## 6. 草稿订正与源码地图

这篇以一份外部草稿为起点,照惯例把验证结果留档。草稿的主干
(一对一关联、chunk_id/chunk_seq 组织、指针结构)全部属实,五处
订正:

1. **「普通数据表最多对应一个 TOAST 表」要加两条**:没有可 TOAST
   列的表一张也没有(`reltoastrelid = 0`);分区母表没有,每分区
   各一张。
2. **「压缩到 5 KB 仍可能 Out-of-Line」不准确**:EXTENDED 策略
   下压到目标以内就内联压缩,实测 100 KB 的 `repeat('A')` 压到
   1156 字节后根本没进 TOAST 表。
3. **「根据 Tuple 大小决定」是对的,但机制要说全**:决策按整条
   元组的落盘尺寸逼近 `TOAST_TUPLE_TARGET`,不是逐字段过阈值。
4. **chunk_id 不只是「标识一个独立的 TOAST 值」**:它是从 TOAST
   表自己的 OID 空间经 `GetNewOidWithIndex` 分配的 OID
   （`toast_internals.c:233-235`),所以值会与主表 OID 同段。
5. **TOAST 表三列的出处**:建表代码在
   `src/backend/catalog/toasting.c:200-218`,唯一索引同文件
   后段创建,`pg_indexes` 看不到它,要查 `pg_index`。

草稿给的源码文件清单经核对全部属实,标上行号入口:

| 文件 | 入口 | 本文对应 |
| --- | --- | --- |
| `src/backend/catalog/toasting.c` | `NewRelationCreateToastTable` :71;建表 :200-218 | §0 |
| `src/backend/access/heap/heaptoast.c` | `heap_toast_insert_or_update` :96 | §3 |
| `src/backend/access/common/toast_internals.c` | `toast_save_datum`(chunk_id 分配 :233-235) | §1 |
| `src/backend/access/common/detoast.c` | `toast_fetch_datum` :352 | §2 |
| `src/include/access/heaptoast.h` | 目标与块尺寸常量 :44-89 | §3 |

## 7. 收尾

TOAST 表的设计其实非常克制:一张表、三列、一个唯一索引,加上
「值 = OID、块 = 序号」两个约定,就装下了一张主表所有行、所有
大列的外置需求。理解它的最快路径不是背机制,而是像本文这样建一张
表、塞两个大字段、把 `pg_toast.pg_toast_65662` 的行打出来看
——`chunk_id` 怎么分、`chunk_seq` 怎么排、删除怎么清账,一眼
就清楚了。

## 8. 相关阅读

- [TOAST 机制源码级深度拆解](../postgresql-toast-deep-dive/index.html)——机制正本:varlena 四种 header、18 字节指针的逐字段拆解、四种存储策略全表
- [TOAST 与内核模块](../postgresql-toast-wal-logical-replication/index.html)——TOAST 写入对 WAL 与逻辑复制的额外影响
- [读一行数据源码级深度拆解](../postgresql-read-a-row-deep-dive/index.html)——外置字段在读取路径的哪一步被还原
- [内存分配：六个现场与源码对照](../../L03-storage/postgresql-palloc-scenes/index.html)——TOAST 压缩与切块用的内存也走 palloc 那套上下文
