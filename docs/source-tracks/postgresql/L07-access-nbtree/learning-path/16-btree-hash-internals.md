---
description: "B-tree 的内部维护与 Hash 索引实现：页内有序数组、high key 与 pivot 元组、元页与快速根、分裂的 WAL 与并发、唯一索引的等待语义、VACUUM 回收，以及 Hash 的桶映射、分裂与并发模型。锚定 REL_18_7 源码。"
tldr: "B-tree 的分裂靠右链与 high key 划定边界，页级内容锁让并发写互不阻塞；Hash 索引的插入靠元页排他锁串行化，桶分裂本身不碰元页。"
difficulty: 4
---

# B-tree 的分裂与并发、Hash 索引的实现

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。B-tree 内部维护（页面结构、插入与分裂、页内有序数组、元页与快速根、并发控制、唯一索引、删除与 VACUUM）与 Hash 索引实现（桶映射、四类页、分裂、并发模型），并逐条核对「PG 18 的 hash 索引是否支持并发写」。源码锚定 REL_18_7（`/work/ai/cwork/postgres-rel18_7`） | 2026-12-11 |

> 这一章是「PostgreSQL 源码内核」L07 阶段的主线章。上一条线
> [B-Tree 索引](../../L06-access-index/learning-path/07-btree-index.md) 讲的是
> B-tree 的**访问路径**——键怎么落到页上、怎么被二分找到；这一章讲的是它的
> **内部维护**——页放不下怎么办、并发时读者怎么不被挡住、删除的元组谁来收，
> 外加一个几乎被遗忘的 access method：Hash 索引。
>
> 版本边界：全部行号以 REL_18_7 为准。PG 18 与 PG 10 之前的 Hash 差异很大，
> 涉及历史的地方我会标出提交号，你可以自己 `git log` 复核。
>
> 读完这一章，你应该能回答：一次 B-tree 分裂到底写了几个页、几条 WAL？
> 读者在分裂期间为什么不被锁住？`_bt_check_unique()` 在两个并发事务插同一
> 个键时谁等谁？索引为什么会膨胀？以及——PG 18 的 Hash 索引到底能不能并发写？

## 1 一个 B-tree 页面由什么拼起来

PostgreSQL 的索引页和堆页用的是同一套页格式：`src/include/storage/bufpage.h`
里的 `PageHeaderData`。索引页只是多了一段「special space」，专门放索引自己的
控制信息。

```mermaid
flowchart TB
    subgraph PAGE["一个 8KB 的索引页"]
        direction TB
        PH["PageHeaderData<br/>pd_lower / pd_upper / pd_special / pd_pagesize_version"]
        LP["行指针数组 ItemIdData[]<br/>从 pd_lower 起，向下生长"]
        FREE["空闲空间<br/>(pd_lower 与 pd_upper 之间)"]
        DATA["索引元组区<br/>从 pd_upper 起，向下生长"]
        SP["Special Space<br/>BTP 特殊区"]
    end
    PH --> LP
    LP --> FREE
    FREE --> DATA
    DATA --> SP
```

四个区域的分工：

| 区域 | 位置 | 放什么 | 谁来改 |
| --- | --- | --- | --- |
| `PageHeaderData` | 页首 24 字节 | `pd_lower`（行指针数组末尾）、`pd_upper`（元组区末尾）、`pd_special`（special 区起点） | 每次增删元组都动 |
| 行指针数组 | `pd_lower` 往下 | 每个 `ItemIdData` 记录一个元组的偏移与长度 | `PageAddItemExtended()` |
| 元组区 | `pd_upper` 往上 | `IndexTuple` 本体 | 插入时写，删除时可能只改行指针 |
| Special 区 | `pd_special` 起 | `BTPageOpaqueData`（16 字节） | 分裂、标记半死等 |

Special 区里的东西是 B-tree 自己的私货，定义在
`src/include/access/nbtree.h:BTPageOpaqueData`：

```c
// src/include/access/nbtree.h:63-85
typedef struct BTPageOpaqueData
{
	BlockNumber btpo_prev;		/* left sibling, or P_NONE if leftmost */
	BlockNumber btpo_next;		/* right sibling, or P_NONE if rightmost */
	uint32		btpo_level;		/* tree level --- zero for leaf pages */
	uint16		btpo_flags;		/* flag bits, see below */
	BTCycleId	btpo_cycleid;	/* vacuum cycle ID of latest split */
} BTPageOpaqueData;

typedef BTPageOpaqueData *BTPageOpaque;

#define BTPageGetOpaque(page) ((BTPageOpaque) PageGetSpecialPointer(page))

/* Bits defined in btpo_flags */
#define BTP_LEAF		(1 << 0)	/* leaf page, i.e. not internal page */
#define BTP_ROOT		(1 << 1)	/* root page (has no parent) */
#define BTP_DELETED		(1 << 2)	/* page has been deleted from tree */
#define BTP_META		(1 << 3)	/* meta-page */
#define BTP_HALF_DEAD	(1 << 4)	/* empty, but still in tree */
#define BTP_SPLIT_END	(1 << 5)	/* rightmost page of split group */
#define BTP_HAS_GARBAGE (1 << 6)	/* page has LP_DEAD tuples (deprecated) */
#define BTP_INCOMPLETE_SPLIT (1 << 7)	/* right sibling's downlink is missing */
#define BTP_HAS_FULLXID	(1 << 8)	/* contains BTDeletedPageData */
```

注意 PG 18 的旗标名是 `BTP_*` 前缀，**不是** `BTREE_*`。
`BTREE_MAGIC`、`BTREE_VERSION` 是元页里的常量，而页旗标叫
`BTP_LEAF`、`BTP_ROOT`、`BTP_DELETED`、`BTP_META`、`BTP_HALF_DEAD`、
`BTP_SPLIT_END`、`BTP_HAS_GARBAGE`、`BTP_INCOMPLETE_SPLIT`、
`BTP_HAS_FULLXID`。

读老文章时看到 `BTREE_DELETED` 要留意——那是老名字，
PG 18 的树里没有这个符号。

`btpo_flags` 的判定宏在 `src/include/access/nbtree.h:P_LEFTMOST`：

```c
// src/include/access/nbtree.h:219-229
#define P_LEFTMOST(opaque)		((opaque)->btpo_prev == P_NONE)
#define P_RIGHTMOST(opaque)		((opaque)->btpo_next == P_NONE)
#define P_ISLEAF(opaque)		(((opaque)->btpo_flags & BTP_LEAF) != 0)
#define P_ISROOT(opaque)		(((opaque)->btpo_flags & BTP_ROOT) != 0)
#define P_ISDELETED(opaque)		(((opaque)->btpo_flags & BTP_DELETED) != 0)
#define P_ISMETA(opaque)		(((opaque)->btpo_flags & BTP_META) != 0)
#define P_ISHALFDEAD(opaque)	(((opaque)->btpo_flags & BTP_HALF_DEAD) != 0)
#define P_IGNORE(opaque)		(((opaque)->btpo_flags & (BTP_DELETED|BTP_HALF_DEAD)) != 0)
#define P_HAS_GARBAGE(opaque)	(((opaque)->btpo_flags & BTP_HAS_GARBAGE) != 0)
#define P_INCOMPLETE_SPLIT(opaque)	(((opaque)->btpo_flags & BTP_INCOMPLETE_SPLIT) != 0)
#define P_HAS_FULLXID(opaque)	(((opaque)->btpo_flags & BTP_HAS_FULLXID) != 0)
```

`btpo_prev` / `btpo_next` 是左右兄弟链；`btpo_level` 是层号（叶页为 0）；
`btpo_cycleid` 记的是「最近一次分裂时的 vacuum cycle id」，VACUUM 靠它判断
一个页是不是在自己这一轮里被切开过。

顺带说一句：网上和旧文档里常提到的 `_bt_splitlock` 这个符号，在 PG 18 的
`src/backend/access/nbtree/` 与 `src/include/access/nbtree.h` 里**不存在**
（grep 零命中）。B-tree 的分裂并发靠的是「页级内容锁 + 右链 + high key」，
不是一把全局分裂锁。后面 7 节会把机制讲清楚。

## 2 叶页与内部页：pivot 元组与下行链接

同一种页结构，装的东西不一样。

| 维度 | 叶页（`BTP_LEAF`） | 内部页 |
| --- | --- | --- |
| 存的元组 | 键 + heap TID，指向真实堆元组 | pivot 元组：分隔键 + 下行链接（downlink） |
| `btpo_level` | 0 | ≥1 |
| 有 high key 吗 | 有（非最右页） | 有（非最右页） |
| 键值对语义 | 键 → TID | 键 → 子页号，**不存键值对** |

内部节点为什么不存键值对？因为内部节点只负责**导航**。它需要回答的只有
一个问题：「比 K 大的第一个键在哪一页」。所以它只需要一个分隔键加一个子页号。
nbtree 自己的 README 把它叫作 pivot 元组，定义在
`src/backend/access/nbtree/README`：

```text
# src/backend/access/nbtree/README:31-40
Lehman and Yao talk about alternating "separator" keys and downlinks in
internal pages rather than tuples or records.  We use the term "pivot"
tuple to refer to tuples which don't point to heap tuples, that are used
only for tree navigation.  All tuples on non-leaf pages and high keys on
leaf pages are pivot tuples.  Since pivot tuples are only used to represent
which part of the key space belongs on each page, they can have attribute
values copied from non-pivot tuples that were deleted and killed by VACUUM
some time ago.  A pivot tuple may contain a "separator" key and downlink,
just a separator key (i.e. the downlink value is implicitly undefined), or
just a downlink (i.e. all attributes are truncated away).
```

注意「内部页的所有元组、叶页的 high key 都是 pivot 元组」这句。pivot 元组
可能只带分隔键、也可能只带下行链接（属性全被截断），因为它只需要表达
「哪一段键空间归哪个页」。

另外，pivot 元组里可以出现「早就被 VACUUM 杀掉的元组」残留的键值——
它只用来定位，不参与业务语义。

## 3 插入路径：从 _bt_doinsert 到 _bt_insertonpg

一次插入的骨架是：

1. `_bt_doinsert()`（`src/backend/access/nbtree/nbtinsert.c:_bt_doinsert`）——入口，
   负责去重准备与唯一性检查的调度；
2. `_bt_search_insert()`（`nbtinsert.c:_bt_search_insert`）——从根往下找插入位置；
3. `_bt_check_unique()`（`nbtinsert.c:_bt_check_unique`）——唯一索引的并发检查（9 节）；
4. `_bt_findinsertloc()`（`nbtinsert.c:_bt_findinsertloc`）——定位到具体页与页内偏移；
5. `_bt_insertonpg()`（`nbtinsert.c:_bt_insertonpg`）——真正落盘，必要时分裂。

分裂的触发点非常朴素——页里放不下了就分：

```c
// src/backend/access/nbtree/nbtinsert.c:1210-1218
	if (PageGetFreeSpace(page) < itemsz)
	{
		Buffer		rbuf;

		Assert(!split_only_page);

		/* split the buffer into left and right halves */
		rbuf = _bt_split(rel, heaprel, itup_key, buf, cbuf, newitemoff, itemsz,
						 itup, origitup, nposting, postingoff);
```

`PageGetFreeSpace(page)` 已经把行指针那 8 字节扣掉了，所以这个比较同时
覆盖了元组本体和行指针两笔开销。

分裂之后走 `_bt_insert_parent()`（`nbtinsert.c:_bt_insert_parent`）把新页挂到父页；
如果父页也放不下，父页再分裂，这就是分裂的递归。整条流程可以画成两张图。

第一张是**下降与落盘**：

```mermaid
flowchart TD
    A["_bt_doinsert()<br/>nbtinsert.c:102"] --> B["_bt_search_insert()<br/>nbtinsert.c:317"]
    B --> C{"唯一索引？"}
    C -->|是| D["_bt_check_unique()<br/>nbtinsert.c:408"]
    C -->|否| E["_bt_findinsertloc()<br/>nbtinsert.c:815"]
    D --> E
    E --> F["_bt_insertonpg()<br/>nbtinsert.c:1105"]
    F --> G{"PageGetFreeSpace 够？"}
    G -->|够| H["_bt_pgaddtup()<br/>nbtinsert.c:2630<br/>写元组 + WAL"]
    G -->|不够| I["进入分裂"]
```

第二张是**分裂的递归**：

```mermaid
flowchart TD
    I["_bt_split()<br/>nbtinsert.c:1467"] --> J["_bt_findsplitloc()<br/>nbtsplitloc.c:129"]
    J --> K["写左页 + 右页<br/>1 条 XLOG_BTREE_SPLIT"]
    K --> L["_bt_insert_parent()<br/>nbtinsert.c:2099"]
    L --> M{"父页放得下？"}
    M -->|放得下| N["挂下行链接"]
    M -->|放不下| I
    N --> O["_bt_finish_split()<br/>nbtinsert.c:2241"]
```

注意最后一步 `_bt_finish_split()`：分裂时父页可能还没来得及挂好下行链接，
这期间左页会被打上 `BTP_INCOMPLETE_SPLIT` 标志，读者会把它当成「缺下行
链接」处理，而不是误判成「这页被删了」。

## 4 分裂的产物：左页、右页与 high key

在[B-tree 页分裂](/labs/postgresql/#btree)里盯住分裂前记下的下行链接。父页还没有新入口，查找 50 和 60 的读者分别会走到哪一页？

分裂把一页变成两页，并把中间那个键「提」到父页当分隔键。

| 位置 | 装什么 |
| --- | --- |
| 左页 | 较小的那些元组 + 一枚 high key |
| 右页 | 较大的那些元组（+ 若是内部页，也带 high key） |
| 父页 | 新增一个 pivot 元组：分隔键 + 右页的下行链接 |

**high key 是本页键空间的上界**。它不是元组数据的副本，而是一枚只用于比较的
pivot 元组，存在页内偏移 1（`P_HIKEY`）的位置；最右页没有 high key，
因为它没有上界。

那左页的 high key 到底是「最后一个元组的副本」还是「右页第一个元组的副本」？
PG 的选择值得注意，注释写在 `src/backend/access/nbtree/nbtinsert.c:_bt_split`：

```c
// src/backend/access/nbtree/nbtinsert.c:1598-1617
	/*
	 * The high key for the new left page is a possibly-truncated copy of
	 * firstright on the leaf level (it's "firstright itself" on internal
	 * pages; see !isleaf comments below).  This may seem to be contrary to
	 * Lehman & Yao's approach of using a copy of lastleft as the new high key
	 * when splitting on the leaf level.  It isn't, though.
	 *
	 * Suffix truncation will leave the left page's high key fully equal to
	 * lastleft when lastleft and firstright are equal prior to heap TID (that
	 * is, the tiebreaker TID value comes from lastleft).  It isn't actually
	 * necessary for a new leaf high key to be a copy of lastleft for the L&Y
	 * "subtree" invariant to hold.  It's sufficient to make sure that the new
	 * leaf high key is strictly less than firstright, and greater than or
	 * equal to (not necessarily equal to) lastleft.  In other words, when
	 * suffix truncation isn't possible during a leaf page split, we take
	 * L&Y's exact approach to generating a new high key for the left page.
	 * (Actually, that is slightly inaccurate.  We don't just use a copy of
	 * lastleft.  A tuple with all the keys from firstright but the max heap
	 * TID from lastleft is used, to avoid introducing a special case.)
	 */
```

结论：**叶页分裂时，左页 high key 取 `firstright` 的截断副本**（能做后缀
截断就截断，不能截断就退回 L&Y 的做法：拿 `firstright` 的全部键配上
`lastleft` 的最大 heap TID）。内部页分裂时不能截断，直接用 `firstright`
本身——因为内部页的 high key 必须和父页的分隔键严格对应。

后缀截断的实现是 `_bt_truncate()`（`src/backend/access/nbtree/nbtutils.c:_bt_truncate`）：
把两个相邻元组相同前缀之后的不同部分砍掉，只保留区分它们所必需的最小属性。
这一步能明显缩小 pivot 元组，也就缩小了内部页。

**为什么内部节点只存分隔键**：因为内部节点只需要回答「键落在哪个子页」。
存下界 + 下行链接就够，存键值对是浪费空间，而且值一变就要更新内部节点，
把并发写放大。取舍的代价是：内部页的键空间一旦移动，就得连着改父页的
分隔键——这正是 PG 禁止「跨父节点合并页」的原因（`src/backend/access/nbtree/README`）。

## 5 页内有序数组：二分查找与数组搬移

页内元组不是链表，是**按偏移递增的紧凑数组**，行指针数组也按偏移递增。
两条性质合起来，才能做二分。

`src/backend/access/nbtree/nbtsearch.c:_bt_binsrch` 是二分本体：

```c
// src/backend/access/nbtree/nbtsearch.c:396-408
	while (high > low)
	{
		OffsetNumber mid = low + ((high - low) / 2);

		/* We have low <= mid < high, so mid points at a real slot */

		result = _bt_compare(rel, key, page, mid);

		if (result >= cmpval)
			low = mid + 1;
		else
			high = mid;
	}
```

内部页上二分的结果是「最后一个小于给定键的元组下标」：

```c
// src/backend/access/nbtree/nbtsearch.c:451-453
	Assert(low > P_FIRSTDATAKEY(opaque));

	return OffsetNumberPrev(low);
```

**为什么不用链表**：链表插入是 O(1)，查找是 O(n)；有序数组插入要搬移元素，
但查找是 O(log n)，而且页内元素数有上界（`BTMaxItemSize` 限制单条索引项
不超过约页的三分之一，见 `src/include/access/nbtree.h:BTMaxItemSize`），搬移成本
有天花板。索引页天然查找远多于插入，所以数组是更划算的一边。

插入时的搬移在 `src/backend/storage/page/bufpage.c:PageAddItemExtended`：

```c
// src/backend/storage/page/bufpage.c:326-328
	if (needshuffle)
		memmove(itemId + 1, itemId,
				(limit - offsetNumber) * sizeof(ItemIdData));
```

`memmove` 把行指针整体右移一格，新行指针落在 `offsetNumber` 处。**元组
本体不动**——它待在 `pd_upper` 那边自己的位置上，靠行指针指过去。这就是
「行指针 + 元组区」两段式布局的全部意义：插入新键不搬元组，只搬 8 字节
的行指针；删除更省，只把行指针标成 `LP_DEAD`。

| 操作 | 移动了什么 | 复杂度 |
| --- | --- | --- |
| 插入 | 行指针数组右移一格 | O(槽位数) |
| 删除（普通 DELETE） | 只改行指针状态 | O(1) |
| 删除（VACUUM） | 行指针状态 + 物理搬移回收空间 | O(页内剩余项数) |

## 6 元页：根在哪、版本号与快速根

元页固定是 0 号页（`BTREE_METAPAGE`），内容是 `BTMetaPageData`，
定义在 `src/include/access/nbtree.h:BTMetaPageData`：

```c
// src/include/access/nbtree.h:104-120
typedef struct BTMetaPageData
{
	uint32		btm_magic;		/* should contain BTREE_MAGIC */
	uint32		btm_version;	/* nbtree version (always <= BTREE_VERSION) */
	BlockNumber btm_root;		/* current root location */
	uint32		btm_level;		/* tree level of the root page */
	BlockNumber btm_fastroot;	/* current "fast" root location */
	uint32		btm_fastlevel;	/* tree level of the "fast" root page */
	/* remaining fields only valid when btm_version >= BTREE_NOVAC_VERSION */

	/* number of deleted, non-recyclable pages during last cleanup */
	uint32		btm_last_cleanup_num_delpages;
	/* number of heap tuples during last cleanup (deprecated) */
	float8		btm_last_cleanup_num_heap_tuples;

	bool		btm_allequalimage;	/* are all columns "equalimage"? */
} BTMetaPageData;
```

版本常量在 `src/include/access/nbtree.h:BTREE_METAPAGE`：

```c
// src/include/access/nbtree.h:149-153
#define BTREE_METAPAGE	0		/* first page is meta */
#define BTREE_MAGIC		0x053162	/* magic number in metapage */
#define BTREE_VERSION	4		/* current version number */
#define BTREE_MIN_VERSION	2	/* minimum supported version */
#define BTREE_NOVAC_VERSION	3	/* version with all meta fields set */
```

| 版本 | 含义 |
| --- | --- |
| `BTREE_VERSION` = 4 | PG 18 当前写出的版本 |
| `BTREE_NOVAC_VERSION` = 3 | 引入了 VACUUM 统计字段的版本 |
| `BTREE_MIN_VERSION` = 2 | 当前支持的最低版本 |

「根页在哪」有两个答案，这是 B-tree 里最容易被绕晕的地方：

- `btm_root` —— **真根**。只有当根页需要分裂、树长高一层时才会变。
- `btm_fastroot` —— **快速根**。树的**最右路径**上的那个页，它总是当前
  有效的根。

在 PG 的 B-tree 里，树是「不平衡但有序」的：绝大多数分裂只发生在叶子层，
树的高度很少变。为了让每次查找都少走一层，PG 维护了「最右路径」的概念，
`btm_fastroot` 指向这条路径上当前有效的根。

`_bt_getroot()`（`src/backend/access/nbtree/nbtpage.c:_bt_getroot`）会先试缓存：

```c
// src/backend/access/nbtree/nbtpage.c:361-400
	if (rel->rd_amcache != NULL)
	{
		metad = (BTMetaPageData *) rel->rd_amcache;
		/* We shouldn't have cached it if any of these fail */
		Assert(metad->btm_magic == BTREE_MAGIC);
		Assert(metad->btm_version >= BTREE_MIN_VERSION);
		Assert(metad->btm_version <= BTREE_VERSION);
		Assert(!metad->btm_allequalimage ||
			   metad->btm_version > BTREE_NOVAC_VERSION);
		Assert(metad->btm_root != P_NONE);

		rootblkno = metad->btm_fastroot;
		Assert(rootblkno != P_NONE);
		rootlevel = metad->btm_fastlevel;

		rootbuf = _bt_getbuf(rel, rootblkno, BT_READ);
		rootpage = BufferGetPage(rootbuf);
		rootopaque = BTPageGetOpaque(rootpage);

		/*
		 * Since the cache might be stale, we check the page more carefully
		 * here than normal.  We *must* check that it's not deleted. If it's
		 * not alone on its level, then we reject too --- this may be overly
		 * paranoid but better safe than sorry.  Note we don't check P_ISROOT,
		 * because that's not set in a "fast root".
		 */
		if (!P_IGNORE(rootopaque) &&
			rootopaque->btpo_level == rootlevel &&
			P_LEFTMOST(rootopaque) &&
			P_RIGHTMOST(rootopaque))
		{
			/* OK, accept cached page as the root */
			return rootbuf;
		}
		_bt_relbuf(rel, rootbuf);
		/* Cache is stale, throw it away */
		if (rel->rd_amcache)
			pfree(rel->rd_amcache);
		rel->rd_amcache = NULL;
	}
```

这段是并发下最容易出错的地方之一：缓存的 `btm_fastroot` 可能已经过期。
所以校验了三件事——页没被删（`P_IGNORE`）、层号对得上、并且它同时是最左
和最右页（独占一层）。任何一条不满足就丢弃缓存，回到元页重来。

新根页建立时（`_bt_newlevel()`，`src/backend/access/nbtree/nbtinsert.c:_bt_newlevel`）
四个字段一起写：

```c
// src/backend/access/nbtree/nbtinsert.c:2507-2519
	/* set btree special data */
	rootopaque = BTPageGetOpaque(rootpage);
	rootopaque->btpo_prev = rootopaque->btpo_next = P_NONE;
	rootopaque->btpo_flags = BTP_ROOT;
	rootopaque->btpo_level =
		(BTPageGetOpaque(lpage))->btpo_level + 1;
	rootopaque->btpo_cycleid = 0;

	/* update metapage data */
	metad->btm_root = rootblknum;
	metad->btm_level = rootopaque->btpo_level;
	metad->btm_fastroot = rootblknum;
	metad->btm_fastlevel = rootopaque->btpo_level;
```

`btm_root` 和 `btm_fastroot` 在这一刻相等——因为树的**真根**恰好也是
**最右路径**的起点。之后如果只有左子树分裂，根不变，最右路径可能变，
于是 `btm_fastroot` 会与 `btm_root` 分家。

## 7 并发控制：读者为什么不被分裂挡住

B-tree 用的是 Lehman & Yao 算法（1981）。PG 的
`src/backend/access/nbtree/README` 开头就点明了：

```text
# src/backend/access/nbtree/README:6-12
This directory contains a correct implementation of Lehman and Yao's
high-concurrency B-tree management algorithm (P. Lehman and S. Yao,
Efficient Locking for Concurrent Operations on B-Trees, ACM Transactions
on Database Systems, Vol 6, No. 4, December 1981, pp 650-670).  We also
use a simplified version of the deletion logic described in Lanin and
Shasha (V. Lanin and D. Shasha, A Symmetric Concurrent B-Tree Algorithm,
Proceedings of 1986 Fall Joint Computer Conference, pp 380-389).
```

L&Y 相对经典 B-tree 加了两样东西：**右链指针**和 **high key**。
`src/backend/access/nbtree/README` 讲清了它们的作用：

```text
# src/backend/access/nbtree/README:17-29
Compared to a classic B-tree, L&Y adds a right-link pointer to each page,
to the page's right sibling.  It also adds a "high key" to each page, which
is an upper bound on the keys that are allowed on that page.  These two
additions make it possible to detect a concurrent page split, which allows
the tree to be searched without holding any read locks (except to keep a
single page from being modified while reading it).

When a search follows a downlink to a child page, it compares the page's
high key with the search key.  If the search key is greater than the high
key, the page must've been split concurrently, and you must follow the
right-link to find the new page containing the key range you're looking
for.  This might need to be repeated, if the page has been split more than
once.
```

翻译成工程语言：

| L&Y 概念 | PG 里的落地 | 解决什么问题 |
| --- | --- | --- |
| 右链 | `btpo_next` | 分裂后从旧页一步跳到新页 |
| high key | 页内偏移 1 的 pivot 元组 | 判断「我要的键已经不在本页了」 |
| 无读锁查找 | 读锁只保证「读这一页时它不被改」 | 读者不必跟写者互相排队 |

查找时先拿**共享**内容锁读页，比对 high key；如果搜索键比 high key 大，
说明这页在我看的时候被切开了，就顺着右链往右走。实现就是
`_bt_moveright()`（`src/backend/access/nbtree/nbtsearch.c:_bt_moveright`）：

```c
// src/backend/access/nbtree/nbtsearch.c:279-319
	for (;;)
	{
		page = BufferGetPage(buf);
		opaque = BTPageGetOpaque(page);

		if (P_RIGHTMOST(opaque))
			break;

		/*
		 * Finish any incomplete splits we encounter along the way.
		 */
		if (forupdate && P_INCOMPLETE_SPLIT(opaque))
		{
			BlockNumber blkno = BufferGetBlockNumber(buf);

			/* upgrade our lock if necessary */
			if (access == BT_READ)
			{
				_bt_unlockbuf(rel, buf);
				_bt_lockbuf(rel, buf, BT_WRITE);
			}

			if (P_INCOMPLETE_SPLIT(opaque))
				_bt_finish_split(rel, heaprel, buf, stack);
			else
				_bt_relbuf(rel, buf);

			/* re-acquire the lock in the right mode, and re-check */
			buf = _bt_getbuf(rel, blkno, access);
			continue;
		}

		if (P_IGNORE(opaque) || _bt_compare(rel, key, page, P_HIKEY) >= cmpval)
		{
			/* step right one page */
			buf = _bt_relandgetbuf(rel, buf, opaque->btpo_next, access);
			continue;
		}
		else
			break;
	}
```

注意两个细节：

- `P_IGNORE(opaque)` —— 页被删或半死时也往右走；
- `forupdate && P_INCOMPLETE_SPLIT(opaque)` —— 写路径遇到「未完成分裂」
  会把锁升级成写锁并调用 `_bt_finish_split()` 把父页的下行链接补上。

**读者会被阻塞多久？** 严格说：读者在读一个页的时候，该页的共享内容锁会
挡住并发写者；写者要改这一页必须等读者放手。但读者不会**等待**写者——
它只读自己那一页，读完就放。一个查找通常只锁住沿途的几个页，而且是
逐个加、逐个放。

**锁粒度**：B-tree 用的是缓冲池的内容锁（`LWLock`），不是页级或表级
的自定义锁。`_bt_getbuf()`（`src/backend/access/nbtree/nbtpage.c:_bt_getbuf`）
负责取缓冲，`_bt_lockbuf()`（`nbtpage.c:_bt_lockbuf`）负责按 `BT_READ` /
`BT_WRITE` 加内容锁。整棵树没有一把「B-tree 大锁」，并发能力来自
「一个页一个锁」。

并发分裂的时序大致是这样：

```mermaid
sequenceDiagram
    participant W as 写者 W
    participant L as 左页
    participant R as 右页（新页）
    participant Rd as 读者 R
    W->>L: LockBuffer(L, EXCLUSIVE)
    W->>R: LockBuffer(R, EXCLUSIVE)
    W->>L: 写左半 + high key
    W->>R: 写右半
    W->>W: XLogInsert(XLOG_BTREE_SPLIT) 1 条记录
    W->>L: 置 BTP_INCOMPLETE_SPLIT
    W->>R: btpo_prev = L, L.btpo_next = R
    W-->>Rd: 读者只拿共享锁，不等写者
    Rd->>L: 读左页，比较 high key
    Rd->>L: 搜索键 > high key ⇒ 页被切开过
    Rd->>R: 沿 btpo_next 走到右页
    W->>W: _bt_insert_parent() 挂下行链接
    W->>L: 清 BTP_INCOMPLETE_SPLIT
```

读者的动作全是「发现不对就往右挪」，不会失败、不会拿到撕裂的数据。
**取舍**：L&Y 的代价是树不会自动合并页（PG 干脆不合并），删除后空间
可能留在原地，这就有了后面的索引膨胀问题。

## 8 一次分裂写了几个页、几条 WAL

这是最容易被问倒的问题。答案取决于分裂的是叶页还是内部页。

分裂涉及**四个**缓冲（左页、右页、原右兄弟、父页），但只写**一条**
WAL 记录。代码在 `src/backend/access/nbtree/nbtinsert.c:_bt_split`：

```c
// src/backend/access/nbtree/nbtinsert.c:1966-1990
	/* XLOG stuff */
	if (RelationNeedsWAL(rel))
	{
		xl_btree_split xlrec;
		uint8		xlinfo;
		XLogRecPtr	recptr;

		xlrec.level = ropaque->btpo_level;
		/* See comments below on newitem, orignewitem, and posting lists */
		xlrec.firstrightoff = firstrightoff;
		xlrec.newitemoff = newitemoff;
		xlrec.postingoff = 0;
		if (postingoff != 0 && origpagepostingoff < firstrightoff)
			xlrec.postingoff = postingoff;

		XLogBeginInsert();
		XLogRegisterData(&xlrec, SizeOfBtreeSplit);

		XLogRegisterBuffer(0, buf, REGBUF_STANDARD);
		XLogRegisterBuffer(1, rbuf, REGBUF_WILL_INIT);
		/* Log original right sibling, since we've changed its prev-pointer */
		if (!isrightmost)
			XLogRegisterBuffer(2, sbuf, REGBUF_STANDARD);
		if (!isleaf)
			XLogRegisterBuffer(3, cbuf, REGBUF_STANDARD);
```

`XLogRegisterBuffer` 的槽位含义：

| 槽位 | 缓冲 | 何时注册 |
| --- | --- | --- |
| 0 | 左页（`buf`） | 总是，`REGBUF_STANDARD`（保留旧镜像） |
| 1 | 右页（`rbuf`） | 总是，`REGBUF_WILL_INIT`（整页重建） |
| 2 | 原右兄弟（`sbuf`） | 仅当分裂的不是最右页（要改它的 `prev` 指针） |
| 3 | 父页（`cbuf`） | 仅当分裂的是内部页（要挂下行链接） |

所以：

| 分裂类型 | 触及的页数 | WAL 记录数 |
| --- | --- | --- |
| 叶页分裂 | 3（左、右、原右兄弟） | 1 |
| 叶页分裂（最右页） | 2（左、右） | 1 |
| 内部页分裂 | 4（左、右、原右兄弟、父页） | 1 |

nbtree 的 WAL 记录家族集中在 `src/backend/access/nbtree/nbtxlog.c`：

| 记录 | 函数 | 行号 |
| --- | --- | --- |
| 插入 | `btree_xlog_insert()` | `src/backend/access/nbtree/nbtxlog.c:btree_xlog_insert` |
| 分裂 | `btree_xlog_split()` | `src/backend/access/nbtree/nbtxlog.c:btree_xlog_split` |
| 去重（posting list 合并） | `btree_xlog_dedup()` | `src/backend/access/nbtree/nbtxlog.c:btree_xlog_dedup` |
| 删除 | `btree_xlog_delete()` | `src/backend/access/nbtree/nbtxlog.c:btree_xlog_delete` |
| 标半死 | `btree_xlog_mark_page_halfdead()` | `src/backend/access/nbtree/nbtxlog.c:btree_xlog_mark_page_halfdead` |
| 摘链 | `btree_xlog_unlink_page()` | `src/backend/access/nbtree/nbtxlog.c:btree_xlog_unlink_page` |
| 新根 | `btree_xlog_newroot()` | `src/backend/access/nbtree/nbtxlog.c:btree_xlog_newroot` |

怎么验证？看 `pg_waldump`，一条分裂记录会带上 2~4 个 block id。

## 9 唯一索引：_bt_check_unique 的等待语义

唯一索引的难点不在「查一遍有没有重复」，而在「两个并发事务同时插同一个
键」。PG 的解法是：先做一次**无锁预检**，真的有冲突才升级到带等待的
精确检查。

`_bt_check_unique()` 在 `src/backend/access/nbtree/nbtinsert.c:_bt_check_unique`。它分三档：

| 返回 | 含义 | 后续动作 |
| --- | --- | --- |
| `false` | 没找到冲突 | 插入继续 |
| `true` | 找到了已提交的冲突行 | 报唯一约束违例 |
| `xwait` | 找到了**未提交**的冲突行 | 等待那个事务的 XID 结束 |

等待语义的关键在于「等的是 XID，不是等一个锁」。`nbtinsert.c:_bt_check_unique`
那一段返回 `xwait`，把冲突行的事务号交给上层，由上层去
`WaitForLockers`/`XactWait` 那一套去等。**取舍**：等 XID 比等行级锁更
粗，但避免了「两个事务互相等对方」的死锁——因为等的是单向的。

PG 靠把 heap TID 当成键的**隐式 tiebreaker** 来保证 B-tree 里键的唯一性
（`src/backend/access/nbtree/README`）。这带来一个副作用：**即使
表里有逻辑重复行，B-tree 的键也永远不重复**，所以并发插入不会在页内
撞上同一条记录。

死锁的另一半来自 `_bt_insert_parent()`：它要在父页插入分隔键，而父页
可能被别人锁着。这里靠的是「子页先分裂、父页后改」的顺序，加上
`_bt_lock_subtree_parent()`（`src/backend/access/nbtree/nbtpage.c:_bt_lock_subtree_parent`）
在必要时反向走一遍树。**验证**办法：打开
`log_lock_waits = on`，复现两个事务同时插同一唯一键，看 `pg_locks` 里的
等待关系。

## 10 删除与 VACUUM：延迟删除、半死页与索引膨胀

索引里的删除和堆里的删除**不是同一时刻**发生的。

堆表的 `DELETE` 只在堆元组上打墓碑；索引里的对应元组要等 VACUUM 才被
真正清掉。原因有两个：

1. 别的快照还得能看见那一行，索引里也得留着它的入口；
2. 清索引元组要拿页的内容锁，DELETE 事务不该为此排队。

于是索引里会积累「死元组」。VACUUM 通过 `amvacuumcleanup` 一类的回调
来清理它们。清理的粒度分两层：

| 层 | 谁做 | 做什么 |
| --- | --- | --- |
| 元组级 | `_bt_delitems_vacuum()`（`src/backend/access/nbtree/nbtpage.c:_bt_delitems_vacuum`） | 把死元组的行指针标 `LP_DEAD`，或直接从页里搬走 |
| 页级 | `_bt_pagedel()`（`nbtpage.c:_bt_pagedel`） | 整个页空了就把这个页摘掉 |

页级删除是**两阶段**的，`src/backend/access/nbtree/README` 讲得很细：

1. 第一阶段：把页从父页摘掉下行链接，同时给它打上 `BTP_HALF_DEAD`。
   此时页还挂在左右兄弟链上，但搜索会忽略它（`P_IGNORE`）并往右走。
2. 第二阶段：把半死页从兄弟链上摘掉，标记 `BTP_DELETED`，页进入 FSM
   等待复用。

两个状态的区别值得记一下：

| 状态 | 含义 | 搜索行为 | 空间 |
| --- | --- | --- | --- |
| `BTP_HALF_DEAD` | 已从父页摘掉，但还在兄弟链上 | 忽略并右移 | 暂时占着 |
| `BTP_DELETED` | 已从兄弟链摘掉 | 完全不可见 | 可进 FSM 复用 |

`src/backend/access/nbtree/README` 的原文：

```text
# src/backend/access/nbtree/README:247-259
Deleting a leaf page is a two-stage process.  In the first stage, the page
is unlinked from its parent, and marked as half-dead.  The parent page must
be found using the same type of search as used to find the parent during an
insertion split.  We lock the target and the parent pages, change the
target's downlink to point to the right sibling, and remove its old
downlink.  This causes the target page's key space to effectively belong to
its right sibling.  (Neither the left nor right sibling pages need to
change their "high key" if any; so there is no problem with possibly not
having enough space to replace a high key.)  At the same time, we mark the
target page as half-dead, which causes any subsequent searches to ignore it
and move right (or left, in a backwards scan).  This leaves the tree in a
similar state as during a page split: the page has no downlink pointing to
it, but it's still linked to its siblings.
```

**索引膨胀**就是这么来的：

- B-tree 不做页合并（合并要把数据搬来搬去，可能让反向扫描漏掉数据，
  `src/backend/access/nbtree/README` 明说了这个取舍）；
- DELETE 不物理清索引，VACUUM 才清；
- HOT 更新能救一部分——只要被改的列不在任何索引里，堆页原地更新，
  索引一个都不用动。判定逻辑在
  `src/backend/access/heap/heapam.c:heap_update`：

```c
// src/backend/access/heap/heapam.c:4133-4154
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

			/*
			 * If none of the columns that are used in hot-blocking indexes
			 * were updated, we can apply HOT, but we do still need to check
			 * if we need to update the summarizing indexes, and update those
			 * indexes if the columns were updated, or we may fail to detect
			 * e.g. value bound changes in BRIN minmax indexes.
			 */
			if (bms_overlap(modified_attrs, sum_attrs))
				summarized_update = true;
		}
	}
```

`bms_overlap(modified_attrs, hot_attrs)` 为假时，`use_hot_update` 置真。
**验证**：看 `pg_stat_all_tables` 的 `n_tup_hot_upd`；如果它接近 0 而
`n_tup_upd` 很大，说明更新涉及的列在索引里，索引会跟着一起膨胀。

还有一条与 VACUUM 相关的元页逻辑：删掉的页多了以后，清理的收益才划算。
`_bt_vacuum_needs_cleanup()`（`src/backend/access/nbtree/nbtpage.c:_bt_vacuum_needs_cleanup`）
在 `_bt_vacuum_needs_cleanup()` 定了阈值：

```c
// src/backend/access/nbtree/nbtpage.c:210-220
	/*
	 * Trigger cleanup in rare cases where prev_num_delpages exceeds 5% of the
	 * total size of the index.  We can reasonably expect (though are not
	 * guaranteed) to be able to recycle this many pages if we decide to do a
	 * btvacuumscan call during the ongoing btvacuumcleanup.  For further
	 * details see the nbtree/README section on placing deleted pages in the
	 * FSM.
	 */
	if (prev_num_delpages > 0 &&
		prev_num_delpages > RelationGetNumberOfBlocks(rel) / 20)
		return true;
```

删掉的页超过索引总页数的 5%（`/ 20`）才触发一次专门清理。

## 11 Hash 索引（一）：桶到页的映射与四类页

Hash 索引和 B-tree 是两套完全不同的思路：它不做有序比较，而是把键哈希成
一个 32 位值，再映射到一个桶号。

映射分两步：

1. 哈希值 → 桶号（`_hash_hashkey2bucket()`，
   `src/backend/access/hash/hashutil.c:_hash_hashkey2bucket`）：

```c
// src/backend/access/hash/hashutil.c:124-135
Bucket
_hash_hashkey2bucket(uint32 hashkey, uint32 maxbucket,
					 uint32 highmask, uint32 lowmask)
{
	Bucket		bucket;

	bucket = hashkey & highmask;
	if (bucket > maxbucket)
		bucket = bucket & lowmask;

	return bucket;
}
```

2. 桶号 → 物理块号（`BUCKET_TO_BLKNO` 宏，
   `src/include/access/hash.h:BUCKET_TO_BLKNO`）：

```c
#define BUCKET_TO_BLKNO(metap,B) \
		((BlockNumber) ((B) + ((B) ? (metap)->hashm_spares[_hash_spareindex((B)+1)-1] : 0)) + 1)
```

`hashm_spares[]` 记的是「每个分裂点之前预留了多少页」，所以桶号到块号
之间不是恒等映射。

Hash 索引的页有四种，`doc/src/sgml/hash.sgml` 说的是官方口径：

```text
# doc/src/sgml/hash.sgml:116-122
 <para>
  There are four kinds of pages in a hash index: the meta page (page zero),
  which contains statically allocated control information; primary bucket
  pages; overflow pages; and bitmap pages, which keep track of overflow
  pages that have been freed and are available for re-use. For addressing
  purposes, bitmap pages are regarded as a subset of the overflow pages.
 </para>
```

| 页类型 | 旗标 | 作用 |
| --- | --- | --- |
| 元页 | `LH_META_PAGE` | 第 0 页，存 `HashMetaPageData` |
| 主桶页 | `LH_BUCKET_PAGE` | 桶链的第一页 |
| 溢出页 | `LH_OVERFLOW_PAGE` | 桶装不下时挂的链 |
| 位图页 | `LH_BITMAP_PAGE` | 记已释放的溢出页，可复用 |

旗标定义在 `src/include/access/hash.h:LH_UNUSED_PAGE`：

```c
// src/include/access/hash.h:53-64
#define LH_UNUSED_PAGE			(0)
#define LH_OVERFLOW_PAGE		(1 << 0)
#define LH_BUCKET_PAGE			(1 << 1)
#define LH_BITMAP_PAGE			(1 << 2)
#define LH_META_PAGE			(1 << 3)
#define LH_BUCKET_BEING_POPULATED	(1 << 4)
#define LH_BUCKET_BEING_SPLIT	(1 << 5)
#define LH_BUCKET_NEEDS_SPLIT_CLEANUP	(1 << 6)
#define LH_PAGE_HAS_DEAD_TUPLES (1 << 7)

#define LH_PAGE_TYPE \
	(LH_OVERFLOW_PAGE | LH_BUCKET_PAGE | LH_BITMAP_PAGE | LH_META_PAGE)
```

页的特殊区是 `HashPageOpaqueData`（`src/include/access/hash.h:HashPageOpaqueData`）：

```c
// src/include/access/hash.h:77-84
typedef struct HashPageOpaqueData
{
	BlockNumber hasho_prevblkno;	/* see above */
	BlockNumber hasho_nextblkno;	/* see above */
	Bucket		hasho_bucket;	/* bucket number this pg belongs to */
	uint16		hasho_flag;		/* page type code + flag bits, see above */
	uint16		hasho_page_id;	/* for identification of hash indexes */
} HashPageOpaqueData;
```

`hasho_prevblkno` 这个字段在两种页上含义不同：溢出页上它是链上的前驱
块号；**主桶页上它存的是「上次分裂时的 `hashm_maxbucket`」**。这个约定
是元页缓存失效检测的关键——见 12 节。

```mermaid
flowchart LR
    K["键 (Datum)"] --> H["_hash_datum2hashkey()<br/>hashutil.c:82<br/>32 位哈希值"]
    H --> B["_hash_hashkey2bucket()<br/>hashutil.c:124<br/>highmask / lowmask"]
    B --> M["BUCKET_TO_BLKNO()<br/>hash.h:39<br/>+ hashm_spares[]"]
    M --> P1["主桶页<br/>LH_BUCKET_PAGE"]
    P1 --> P2["溢出页 1<br/>LH_OVERFLOW_PAGE"]
    P2 --> P3["溢出页 2<br/>LH_OVERFLOW_PAGE"]
```

**代价**：桶只能存等值的键，所以哈希索引的键必须**全等**才能命中；它
只能建单列索引、不支持唯一约束（`doc/src/sgml/hash.sgml`）。
而且因为哈希不保序，Hash 索引**不提供顺序扫描**——`hash.c:hashhandler` 的
`amconsistentordering = false` 就是这个意思。

## 12 Hash 索引（二）：分裂策略与并发模型

### 分裂的触发

哈希表没有「页放不下就分裂」的即时机制。它靠一个**全局计数**决定何时扩容：

`_hash_doinsert()`（`src/backend/access/hash/hashinsert.c:_hash_doinsert`）在插入元组前，
先给元页加**排他锁**，把 `hashm_ntuples` 加一，再判断是否该扩容。
`_hash_doinsert()`：

```c
// src/backend/access/hash/hashinsert.c:192-211
	/*
	 * Write-lock the metapage so we can increment the tuple count. After
	 * incrementing it, check to see if it's time for a split.
	 */
	LockBuffer(metabuf, BUFFER_LOCK_EXCLUSIVE);

	/* Do the update.  No ereport(ERROR) until changes are logged */
	START_CRIT_SECTION();

	/* found page with enough space, so add the item here */
	itup_off = _hash_pgaddtup(rel, buf, itemsz, itup, sorted);
	MarkBufferDirty(buf);

	/* metapage operations */
	metap = HashPageGetMeta(metapage);
	metap->hashm_ntuples += 1;

	/* Make sure this stays in sync with _hash_expandtable() */
	do_expand = metap->hashm_ntuples >
		(double) metap->hashm_ffactor * (metap->hashm_maxbucket + 1);
```

判据是 `hashm_ntuples > hashm_ffactor * (hashm_maxbucket + 1)`——即
「每桶平均元组数超过目标填充因子」。触发后走 `_hash_expandtable()`
（`src/backend/access/hash/hashpage.c:_hash_expandtable`）。

### 桶分裂

扩容不是把一个桶拆成两个，而是给出一个**新的桶号空间**：新桶号
`hashm_maxbucket + 1`，旧桶号用 `lowmask` 折回来。分两步：

1. 先把旧桶里的一部分元组**迁移**到新桶（`_hash_splitbucket()`，
   `src/backend/access/hash/hashpage.c:_hash_splitbucket`）；
2. 再收尾（`_hash_finish_split()`，`hashpage.c:_hash_finish_split`）。

迁移这一步很讲究：它必须拿到旧桶和**新桶**两边的清理锁。代码在
`src/backend/access/hash/hashpage.c:_hash_expandtable`：

```c
// src/backend/access/hash/hashpage.c:686-694
	new_bucket = metap->hashm_maxbucket + 1;

	old_bucket = (new_bucket & metap->hashm_lowmask);

	start_oblkno = BUCKET_TO_BLKNO(metap, old_bucket);

	buf_oblkno = _hash_getbuf_with_condlock_cleanup(rel, start_oblkno, LH_BUCKET_PAGE);
	if (!buf_oblkno)
		goto fail;
```

拿不到清理锁就放弃这次分裂（`goto fail`），下一次插入再试。
**取舍**：这里宁可放弃也不阻塞扫描——代价是扩容可能推迟。

### 并发模型：清理锁

Hash 索引的并发控制规则写在 `src/backend/access/hash/README`，
这是官方口径：

```text
# src/backend/access/hash/README:142-165
Lock Definitions
----------------

Concurrency control for hash indexes is provided using buffer content
locks, buffer pins, and cleanup locks.   Here as elsewhere in PostgreSQL,
cleanup lock means that we hold an exclusive lock on the buffer and have
observed at some point after acquiring the lock that we hold the only pin
on that buffer.  For hash indexes, a cleanup lock on a primary bucket page
represents the right to perform an arbitrary reorganization of the entire
bucket.  Therefore, scans retain a pin on the primary bucket page for the
bucket they are currently scanning.  Splitting a bucket requires a cleanup
lock on both the old and new primary bucket pages.  VACUUM therefore takes
a cleanup lock on every bucket page in order to remove tuples.  It can also
remove tuples copied to a new bucket by any previous split operation, because
the cleanup lock taken on the primary bucket page guarantees that no scans
which started prior to the most recent split can still be in progress.  After
cleaning each page individually, it attempts to take a cleanup lock on the
primary bucket page in order to "squeeze" the bucket down to the minimum
possible number of pages.

To avoid deadlocks, we must be consistent about the lock order in which we
lock the buckets for operations that requires locks on two different buckets.
We choose to always lock the lower-numbered bucket first.  The metapage is
only ever locked after all bucket locks have been taken.
```

拆开讲：

| 机制 | 语义 |
| --- | --- |
| 内容锁（content lock） | 保护单页内容，标准 buffer 锁 |
| pin | 防止页被换出 |
| **清理锁（cleanup lock）** | 排他内容锁 **+** 确认自己是该页唯一持有 pin 的会话 |

对 Hash 来说，清理锁的含义被放大成「**有权重组整个桶**」。因为一个桶
由主桶页加一串溢出页组成，重组要动的不止一页。

规则三条：

1. 扫描期间在主桶页上保留一个 pin —— 所以扫描没走完，桶就不能被重组；
2. 分裂要同时拿旧桶和新桶的清理锁；
3. **锁顺序：永远先锁编号小的桶；元页只在所有桶锁都拿到之后才锁。**

这三条合起来就是一个不会死锁的全局锁序。举一个能复现的场景：

```sql
-- 会话 A
BEGIN;
SELECT * FROM t WHERE k = 1;   -- 拿到桶 7 的 pin，扫描中
-- 会话 B
INSERT INTO t VALUES (2);       -- 触发扩容 → 想拿桶 7 的清理锁 → 拿不到
-- 结论：B 放弃本次分裂，插入照常完成，不报错
```

**元页缓存**：为了不让每次查找都去锁元页，PG 10 起每个 backend 在
relcache 里缓存一份元页副本（`src/backend/access/hash/hashpage.c:_hash_getcachedmetap`
的 `_hash_getcachedmetap()`）。

怎么知道缓存过期了？靠 11 节说的 `hasho_prevblkno` 约定：主桶页上
记着「上次分裂时的 `hashm_maxbucket`」，如果它比缓存里的
`hashm_maxbucket` 还大，说明缓存过期了。判定在
`src/backend/access/hash/hashpage.c:_hash_getbucketbuf_from_hashkey`。

## 13 「PG 18 的 hash 索引不支持并发写」——逐条核对后的结论

这个说法在流传，但**源码不支持它**。我把核对过程摆出来，你可以自己复现。

**第一步：PG 18 到底改了什么？** 对比 REL_17_STABLE 与 REL_18_STABLE 的
hash 目录：

```bash
git -C /work/ai/cwork/postgres-rel18_7 diff \
    origin/REL_17_STABLE origin/REL_18_STABLE -- \
    src/backend/access/hash/ src/include/access/hash.h
```

结果是：只有 `(char *)` 强制转换的清理、`INJECTION_POINT` 签名调整、
`hashvalidate.c` 的整理，以及 **AM API 的通用化**（新增 `amcanhash`、
`amconsistentequality`、`amconsistentordering`、`amtranslatestrategy`、
`amtranslatecmptype`）。**没有一行改动触及并发模型**。

**第二步：PG 18 的 hash 提交历史说了什么？**

```bash
git -C /work/ai/cwork/postgres-rel18_7 log \
    origin/REL_17_STABLE..origin/REL_18_STABLE -- src/backend/access/hash/
```

命中的是三个修复：一个 redo 读取撕裂主桶页的 bug、一个桶分裂的缓冲 pin
泄漏、一个扫描在桶分裂进行中启动的 bug。**全是 bug 修复，不是能力阉割。**

**第三步：并发模型是什么时候改的？** 是 **PG 10**，
提交 `6d46f4783ef`「Improve hash index bucket split behavior」（Robert Haas，
2016-11-30）。

在那之前，Hash 索引用 lmgr 的页级锁（`LockPage` / `ConditionalLockPage` /
`UnlockPage`，老代码里的 `_hash_getlock()` / `_hash_try_getlock()` /
`_hash_droplock()`），元页也没有缓存。这次改动把它换成了现在的
「内容锁 + pin + 清理锁」三件套，并加了 relcache 元页缓存。

同一批还有 `c11453ce0ae`「hash: Add write-ahead logging support」，
也就是 **Hash 索引的 WAL 支持是 PG 10 才有的**。

**结论**：

| 命题 | 判定 |
| --- | --- |
| PG 18 的 hash 索引不支持并发写 | **不成立**。PG 18 没有引入这条限制 |
| PG 18 改变了 hash 索引的并发模型 | **不成立**。并发模型在 PG 10 就换过了 |
| Hash 索引曾经没有 WAL | **成立**（PG 10 之前） |
| Hash 索引的写是串行的 | **部分成立**，见下 |

那「写是串行的」怎么理解？因为每次插入都要给**元页**加排他锁来更新
`hashm_ntuples`（`src/backend/access/hash/hashinsert.c:_hash_doinsert`），而扩容时
还要在元页排他锁下干活（`src/backend/access/hash/hashpage.c:_hash_expandtable`）。
**所有 hash 写入在元页上串行化**——这就是并发写的瓶颈所在。

**那为什么社区还是用 B-tree？** 答案在能力位里，不在写并发上。
`src/backend/access/hash/hash.c:hashhandler`：

```c
// src/backend/access/hash/hash.c:65-86
	amroutine->amcanorder = false;
	amroutine->amcanorderbyop = false;
	amroutine->amcanhash = true;
	amroutine->amconsistentequality = true;
	amroutine->amconsistentordering = false;
	amroutine->amcanbackward = true;
	amroutine->amcanunique = false;
	amroutine->amcanmulticol = false;
	amroutine->amoptionalkey = false;
	amroutine->amsearcharray = false;
	amroutine->amsearchnulls = false;
	amroutine->amstorage = false;
	amroutine->amclusterable = false;
	amroutine->ampredlocks = true;
	amroutine->amcanparallel = false;
	amroutine->amcanbuildparallel = false;
	amroutine->amcaninclude = false;
	amroutine->amusemaintenanceworkmem = false;
	amroutine->amsummarizing = false;
	amroutine->amparallelvacuumoptions =
		VACUUM_OPTION_PARALLEL_BULKDEL;
	amroutine->amkeytype = INT4OID;
```

| 能力位 | hash | btree | 后果 |
| --- | --- | --- | --- |
| `amcanunique` | false | true | 不能做唯一约束、主键 |
| `amcanmulticol` | false | true | 不能建复合索引 |
| `amcaninclude` | false | true | 不能 `INCLUDE` 覆盖列 |
| `amcanparallel` | false | true | 不能并行建索引 |
| `amconsistentordering` | false | true | 不提供顺序扫描 |
| `amcanorder` | false | true | 不能用 `ORDER BY` 走索引 |

再加上：hash 索引**只存哈希值不存键**（`doc/src/sgml/hash.sgml`
说的 lossy scan），扫描要回表逐行验证；扩容是**前台**做的
（`doc/src/sgml/hash.sgml`）；空闲页能回收但**整体不会缩**
（`doc/src/sgml/hash.sgml`）。

**适用场景的取舍**：哈希索引适合「等值点查 + 大批量写入 + 不需要排序和
唯一性」的场景，比如只做 `WHERE hash_col = $1` 的日志类表。它的价值在于
**索引更小、插入更快**（不用比较、不用维护有序结构）。但 PG 的 Hash 索引
在 PG 18 也没能翻盘，社区实践基本倒向 B-tree。

## 14 坑点速查表

| 现象 | 根因 | 定位点 | 处理方向 |
| --- | --- | --- | --- |
| 索引体积比表还大 | DELETE 不清索引、VACUUM 不合并页、随机写导致页分裂留碎片 | `nbtpage.c:_bt_delitems_vacuum`（`_bt_delitems_vacuum`）、`src/backend/access/nbtree/README`（不合并页的理由） | 定期 `REINDEX`；`fillfactor` 调低到 70~80 减少页分裂 |
| VACUUM 跑很久 | 删掉的页超过索引 5% 才触发专门清理 | `nbtpage.c:_bt_vacuum_needs_cleanup` | 调 `vacuum_cost_delay`；大表用 `pg_repack` |
| HOT 更新没生效 | 被改的列在某个索引里 | `heapam.c:heap_update`（`bms_overlap`） | 看 `pg_stat_all_tables.n_tup_hot_upd`；索引多时考虑 `REINDEX` |
| `ON CONFLICT` 卡住 | 撞上未提交事务，等的是对方 XID | `nbtinsert.c:_bt_check_unique`（返回 `xwait`）、`nodeModifyTable.c:ExecInsert`（投机插入锁） | 缩短事务；`log_lock_waits` 观察 |
| 唯一约束偶尔报错重试 | 同上，两边同时插 | `_bt_check_unique`（`_bt_check_unique`） | 业务层做重试 |
| hash 索引插入变慢 | 元页排他锁串行化所有写入 + 扩容在前台 | `hashinsert.c:_hash_doinsert`、`hashpage.c:_hash_expandtable` | 批量预建；调大 `hash_mem_multiplier` 减少扩容 |
| hash 索引越来越大 | 空闲溢出页可回收但桶不缩 | `doc/src/sgml/hash.sgml` | 定期 `REINDEX` |
| 找不到 `BTREE_DELETED` 符号 | PG 18 改名了 | `src/include/access/nbtree.h:BTP_DELETED`（`BTP_DELETED`） | 用 `BTP_*` |
| 找不到 `_bt_splitlock` | 这个符号在 PG 18 不存在 | `src/include/access/nbtree.h` 全文无此名 | 分裂并发靠右链 + high key，不是全局锁 |
| 想给 B-tree 加 Bloom 过滤 | PG 18 的 nbtree 没有 Bloom；BRIN 有 `*_bloom_ops` 操作类，`contrib/bloom` 是独立 AM | `src/include/catalog/pg_opclass.dat`（`bytea_bloom_ops`）、`contrib/bloom/bloom--1.0.sql:bloom` | BRIN 用 bloom 操作类；独立 bloom AM 用 `USING bloom` |

## 15 常见误区

1. 「B-tree 分裂要加一把全局分裂锁」——没有 `_bt_splitlock` 这个东西，
   并发靠页级内容锁、右链和 high key。
2. 「内部节点里存着完整的键值对」——存的是 pivot 元组：分隔键 + 下行链接，
   见 `src/backend/access/nbtree/README`。
3. 「页内元组是链表」——是按偏移递增的紧凑数组，行指针数组也是，二分
   靠的是这两条性质。
4. 「`btm_root` 就是根页」——它是真根；查找用的常是 `btm_fastroot`
   （最右路径上的有效根），见 `nbtpage.c:_bt_getroot`。
5. 「PG 18 的 hash 索引不支持并发写」——核对下来不成立，见 13 节。
6. 「hash 索引不能并发写是因为桶分裂」——桶分裂是局部的；真正的全局串行
   点是每次插入都要锁元页。
7. 「DELETE 会立刻把索引项删掉」——不会，索引项的清理由 VACUUM 负责。
8. 「B-tree 索引里的键必须是唯一的」——逻辑上可以重复，heap TID 是隐式
   tiebreaker，见 `src/backend/access/nbtree/README`。
9. 「PG 18 的 B-tree 支持 Bloom 过滤加速插入」——没有。PG 18 的 bloom 是
   BRIN 的操作类和 `contrib/bloom` 这个独立 AM。

## 16 反模式

- 用 Hash 索引承载需要唯一约束或需要 `ORDER BY` 走索引的表——能力位直接
  把你挡在门外（`hash.c:hashhandler`）。
- 把 `ON CONFLICT` 当成「反正会重试」——它等的是别人的 XID，事务越长
  等得越久。
- 指望 B-tree 自己回收空间——它不合并页；空间回收靠 VACUUM + FSM 复用，
  想彻底瘦身只能 `REINDEX`。
- 靠调高 `fillfactor` 来「少分裂」——`fillfactor` 是页的目标填充率，
  调高会让页更快填满、更多分裂；想减少分裂应该**调低**。
- 在插入路径上依赖 `INSERT ... ON CONFLICT` 的幂等性却不设事务边界——
  并发下只能保证「不产生重复行」，不能保证「只成功一次」。

## 17 源码引用索引

| 主题 | 文件:行号 | 说明 |
| --- | --- | --- |
| 页特殊区与旗标 | `src/include/access/nbtree.h:BTPageOpaqueData` | `BTPageOpaqueData` 与 `BTP_*` |
| 页状态判定宏 | `src/include/access/nbtree.h:P_LEFTMOST` | `P_LEFTMOST` / `P_IGNORE` 等 |
| 元页结构 | `src/include/access/nbtree.h:BTMetaPageData` | `BTMetaPageData` |
| 版本常量 | `src/include/access/nbtree.h:BTREE_METAPAGE` | `BTREE_VERSION` = 4 |
| 单项大小上限 | `src/include/access/nbtree.h:BTMaxItemSize` | `BTMaxItemSize` |
| 填充因子 | `src/include/access/nbtree.h:BTREE_MIN_FILLFACTOR` | 默认 90 / 内部页 70 |
| 页内偏移约定 | `src/include/access/nbtree.h:P_HIKEY` | `P_HIKEY` / `P_FIRSTKEY` |
| 插入入口 | `src/backend/access/nbtree/nbtinsert.c:_bt_doinsert` | `_bt_doinsert()` |
| 分裂触发点 | `src/backend/access/nbtree/nbtinsert.c:_bt_insertonpg` | 空间不够就分 |
| 左页 high key 的取法 | `src/backend/access/nbtree/nbtinsert.c:_bt_split` | 截断副本 vs L&Y 回退 |
| 分裂的 WAL | 同上 | 1 条记录，2~4 个缓冲 |
| 新根与元页更新 | `src/backend/access/nbtree/nbtinsert.c:_bt_newlevel` | `btm_root` / `btm_fastroot` |
| 收尾未完成分裂 | `src/backend/access/nbtree/nbtinsert.c:_bt_finish_split` | `_bt_finish_split()` |
| 父页插入 | `src/backend/access/nbtree/nbtinsert.c:_bt_insert_parent` | `_bt_insert_parent()` |
| 二分查找 | `src/backend/access/nbtree/nbtsearch.c:_bt_binsrch` | `_bt_binsrch()` |
| 内部页二分返回 | 同上 | 取前驱 |
| 右移（并发分裂处理） | `src/backend/access/nbtree/nbtsearch.c:_bt_moveright` | `_bt_moveright()` |
| 快速根缓存与校验 | `src/backend/access/nbtree/nbtpage.c:_bt_getroot` | `_bt_getroot()` |
| 清理触发阈值 5% | `src/backend/access/nbtree/nbtpage.c:_bt_vacuum_needs_cleanup` | `_bt_vacuum_needs_cleanup()` |
| 索引元组级清理 | `src/backend/access/nbtree/nbtpage.c:_bt_delitems_vacuum` | `_bt_delitems_vacuum()` |
| 页级删除 | `src/backend/access/nbtree/nbtpage.c:_bt_pagedel` | `_bt_pagedel()` |
| 标半死 | `src/backend/access/nbtree/nbtpage.c:_bt_mark_page_halfdead` | `_bt_mark_page_halfdead()` |
| 摘链 | `src/backend/access/nbtree/nbtpage.c:_bt_unlink_halfdead_page` | `_bt_unlink_halfdead_page()` |
| 后缀截断 | `src/backend/access/nbtree/nbtutils.c:_bt_truncate` | `_bt_truncate()` |
| 分裂点计算 | `src/backend/access/nbtree/nbtsplitloc.c:_bt_findsplitloc` | `_bt_findsplitloc()` |
| WAL 记录家族 | `src/backend/access/nbtree/nbtxlog.c:btree_xlog_split` | insert/split/delete/halfdead/unlink/newroot |
| L&Y 算法说明 | `src/backend/access/nbtree/README` | 算法出处 |
| 右链与 high key | `src/backend/access/nbtree/README` | 无锁查找的基础 |
| pivot 元组定义 | `src/backend/access/nbtree/README` | 内部节点不存键值对 |
| 叶页两阶段删除 | `src/backend/access/nbtree/README` | half-dead → deleted |
| 不合并页的理由 | `src/backend/access/nbtree/README` | 索引膨胀的根源 |
| 行指针搬移 | `src/backend/storage/page/bufpage.c:PageAddItemExtended` | `memmove` |
| HOT 判定 | `src/backend/access/heap/heapam.c:heap_update` | `bms_overlap` |
| ON CONFLICT 流程 | `src/backend/executor/nodeModifyTable.c:ExecInsert` | 投机插入 |
| hash 页类型旗标 | `src/include/access/hash.h:LH_UNUSED_PAGE` | `LH_*` |
| hash 页特殊区 | `src/include/access/hash.h:HashPageOpaqueData` | `HashPageOpaqueData` |
| hash 元页结构 | `src/include/access/hash.h:HashMetaPageData` | `HashMetaPageData` |
| 桶号映射 | `src/backend/access/hash/hashutil.c:_hash_hashkey2bucket` | `_hash_hashkey2bucket()` |
| 桶→块号宏 | `src/include/access/hash.h:BUCKET_TO_BLKNO` | `BUCKET_TO_BLKNO` |
| hash 能力位 | `src/backend/access/hash/hash.c:hashhandler` | 为什么社区不用 hash |
| hash 插入的元页锁 | `src/backend/access/hash/hashinsert.c:_hash_doinsert` | 全局串行点 |
| hash 扩容拿清理锁 | `src/backend/access/hash/hashpage.c:_hash_expandtable` | 拿不到就放弃 |
| hash 锁定义 | `src/backend/access/hash/README` | 清理锁与锁序 |
| hash 元页缓存 | `src/backend/access/hash/hashpage.c:_hash_getcachedmetap` | `_hash_getcachedmetap()` |
| hash 四类页 | `doc/src/sgml/hash.sgml` | 官方口径 |

## 18 核心机制总结

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| 页里怎么找一条元组？ | 页内按偏移递增的紧凑数组 + 二分 | `nbtsearch.c:_bt_binsrch`、`bufpage.c:PageAddItemExtended` |
| 什么时候分裂？ | `PageGetFreeSpace(page) < itemsz` | `nbtinsert.c:_bt_insertonpg` |
| 分裂后左页的 high key 是什么？ | `firstright` 的截断副本；不能截断时退回 L&Y 的构造 | `nbtinsert.c:_bt_split` |
| 内部节点为什么不存键值对？ | 它只负责导航，pivot 元组 = 分隔键 + 下行链接 | `src/backend/access/nbtree/README` |
| 根页在哪？ | 真根 `btm_root`；查找多用快速根 `btm_fastroot` | `nbtree.h:BTMetaPageData`、`nbtpage.c:_bt_getroot` |
| 读者在分裂期间会被挡住吗？ | 不会。读共享内容锁，靠 high key 判断、顺右链右移 | `nbtsearch.c:_bt_moveright`、`src/backend/access/nbtree/README` |
| 一次分裂写几条 WAL？ | 1 条；触及 2~4 个缓冲 | `_bt_split` |
| 并发插同一个唯一键谁等谁？ | 等对方 XID（单向），不是等行锁 | `nbtinsert.c:_bt_check_unique` |
| 索引项什么时候真删？ | VACUUM 的元组级清理；页级删除是两阶段的 | `nbtpage.c:_bt_delitems_vacuum`、`src/backend/access/nbtree/README` |
| 索引为什么会膨胀？ | 不合并页 + DELETE 不清索引 + HOT 失效 | `src/backend/access/nbtree/README`、`heapam.c:heap_update` |
| hash 怎么定位？ | 哈希值 → 桶号 → 块号；溢出页挂链 | `hashutil.c:_hash_hashkey2bucket`、`hash.h:BUCKET_TO_BLKNO` |
| hash 的并发怎么控制？ | 内容锁 + pin + 清理锁；小桶先锁，元页最后 | `src/backend/access/hash/README` |
| PG 18 的 hash 能并发写吗？ | 能；PG 18 未改并发模型，真正的全局串行点是元页锁 | `hashinsert.c:_hash_doinsert`、`hashpage.c:_hash_expandtable` |

## 19 同系列前后文

- 上一篇：[B-Tree 索引](../../L06-access-index/learning-path/07-btree-index.md)
  —— B-tree 的分裂与并发、Hash 索引的实现。
- 下一篇：[堆表与 MVCC](../../L04-access-heap/learning-path/06-heap-and-mvcc.md)
  —— 索引内部讲完，回到底层堆表与 MVCC。
- 延伸：[索引通用层与 AM 框架](../../L06-access-index/learning-path/20-index-am-framework.md)
  —— handler 表与扫描 API 那一半，本章不重复。
- 延伸：[索引进阶话题](../../L06-access-index/learning-path/10-advanced-topics.md)
- 配套：[锁与并发](../../L05-access-transam/learning-path/08-locks-and-concurrency.md)
  —— buffer 内容锁之外的锁层次。
- 配套：[WAL 与恢复](../../L09-xlog/learning-path/09-wal-and-recovery.md)
  —— 上面那些 `btree_xlog_*` 记录怎么被 redo。

## 20 参考资料

- 官方文档：<https://www.postgresql.org/docs/18/indexes-types.html>
  （索引类型对比）、<https://www.postgresql.org/docs/18/sql-createindex.html>
- 官方文档：<https://www.postgresql.org/docs/18/sql-insert.html>
  （`ON CONFLICT` 语义）
- 源码树：`/work/ai/cwork/postgres-rel18_7`，REL_18_7
- `src/backend/access/nbtree/` —— B-tree 实现，本章主体
- `src/backend/access/nbtree/README` —— L&Y 算法与删除算法的官方说明
- `src/backend/access/hash/` —— Hash 索引实现
- `src/backend/access/hash/README` —— Hash 的锁定义与元页缓存
- `doc/src/sgml/hash.sgml` —— Hash 索引的官方说明
- 论文：Lehman & Yao, *Efficient Locking for Concurrent Operations on
  B-Trees*, ACM TODS 6(4), 1981, pp 650-670
- 论文：Lanin & Shasha, *A Symmetric Concurrent B-Tree Algorithm*,
  Proc. 1986 Fall Joint Computer Conference, pp 380-389
- 提交 `6d46f4783ef`（PG 10，Hash 索引桶分裂行为改造）、
  `c11453ce0ae`（PG 10，Hash 索引加 WAL）
