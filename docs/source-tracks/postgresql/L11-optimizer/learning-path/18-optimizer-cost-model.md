---
description: "优化器怎么把 Query 变成 Plan：RelOptInfo 与 Path 两套结构、候选路径从哪来、代价模型怎么算、add_path 凭什么淘汰路径，以及代价模型在哪里会失手。锚定 REL_18_7 源码。"
tldr: "RelOptInfo 描述关系，Path 描述方案，costsize.c 给方案标价，add_path 用支配关系淘汰，create_plan 把胜出的 Path 翻成 Plan 树。"
difficulty: 3
---

# 优化器：从 Query 到 Plan——代价模型、路径选择与连接算法

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。优化器主链路：RelOptInfo/Path、候选路径生成、代价模型、add_path 支配淘汰、PG 18 的两阶段连接代价、代价模型的失手边界。源码锚定 REL_18_7（`/work/ai/cwork/postgres-rel18_7`） | 2026-12-11 |

> 这一章是「PostgreSQL 源码内核」L11 阶段的主线章。优化器这个模块在源码里
> 占了 `src/backend/optimizer/` 一整个目录，但它最容易被读成「一个估算器」——
> 其实它的骨架是**数据结构 + 搜索策略**，代价函数只是骨架上的一个零件。
>
> 读完这一章，你应该能回答：一条 `SELECT` 提交之后，PG 究竟枚举了哪些候选
> 执行方案？它们各自怎么定价？定价靠什么假设？以及——为什么线上好好的表
> 突然改用全表扫描。
>
> 配套源码：REL_18_7（`/work/ai/cwork/postgres-rel18_7`）。行号一律以这棵树为准。

## 1 优化器到底在做什么

先把话说准。优化器**不生成**执行方案，它**挑选**执行方案。

执行方案有无穷多种：顺序扫描还是索引扫描、嵌套循环还是哈希连接、
要不要并行、要不要物化……把它们列出来是一个无限集合。优化器做的是：

1. 由**语法分析后的 `Query` 树**（语义层，带类型与 OID）出发；
2. 枚举一批**结构化的候选**（`Path`）；
3. 给每个候选估一个**代价**（`Cost`，一个浮点三元组）；
4. 按代价与其它维度做**支配淘汰**（`add_path`）；
5. 把胜出的那棵 `Path` 树翻成**可执行的 `Plan` 树**。

翻译成一句话：**优化器是一台「枚举—定价—淘汰」的机器**，枚举得不全会漏掉好
计划，定价不准会挑错计划。

入口只有一个函数，`src/backend/optimizer/plan/planner.c:planner`：

```c
// src/backend/optimizer/plan/planner.c:311-324
planner(Query *parse, const char *query_string, int cursorOptions,
		ParamListInfo boundParams)
{
	PlannedStmt *result;

	if (planner_hook)
		result = (*planner_hook) (parse, query_string, cursorOptions, boundParams);
	else
		result = standard_planner(parse, query_string, cursorOptions, boundParams);

	pgstat_report_plan_id(result->planId, false);

	return result;
}
```

两行值得看：`planner_hook` 是一个全局函数指针，装了它的扩展可以在规划前后
插手（`pg_hint_plan` 一类插件就是走这条路）；`standard_planner` 才是真正的
实现，它在 `src/backend/optimizer/plan/planner.c:standard_planner`。

## 2 两套结构：RelOptInfo 与 Path

优化器内部只有两个主角，理解它们之间的分工，后面所有代码都好读。

**`RelOptInfo`（关系）** —— 优化器眼中的「一个关系」。注意这里的「关系」比
SQL 里的表宽：一个基表是一个 `RelOptInfo`，两个表 join 之后的中间结果
**也是**一个 `RelOptInfo`，一个子查询也是。它是 `src/include/nodes/relation.h`
里的结构体。

**`Path`（方案）** —— 针对某个 `RelOptInfo` 的一个候选执行方案。`Path` 基类在
`src/include/nodes/pathnodes.h`，派生出 `SeqScanPath`、`IndexPath`、
`NestPath`、`HashPath`、`MergePath`、`GatherPath` 等等。

两者的关系是：`RelOptInfo` 持有 `pathlist`（它的候选方案列表），
`Path` 反过来指回 `parent`。

`RelOptInfo` 的初始化在 `src/backend/optimizer/util/relnode.c:build_simple_rel`，
这段代码把「一个关系有哪些槽位」摊开了——**槽位就是优化器要填的表格**：

```c
//  src/backend/optimizer/util/relnode.c:206-231
	rel = makeNode(RelOptInfo);
	rel->reloptkind = parent ? RELOPT_OTHER_MEMBER_REL : RELOPT_BASEREL;
	rel->relids = bms_make_singleton(relid);
	rel->rows = 0;
	/* cheap startup cost is interesting iff not all tuples to be retrieved */
	rel->consider_startup = (root->tuple_fraction > 0);
	rel->consider_param_startup = false;	/* might get changed later */
	rel->consider_parallel = false; /* might get changed later */
	rel->reltarget = create_empty_pathtarget();
	rel->pathlist = NIL;
	rel->ppilist = NIL;
	rel->partial_pathlist = NIL;
	rel->cheapest_startup_path = NULL;
	rel->cheapest_total_path = NULL;
	rel->cheapest_unique_path = NULL;
	rel->cheapest_parameterized_paths = NIL;
	rel->relid = relid;
	rel->rtekind = rte->rtekind;
	/* min_attr, max_attr, attr_needed, attr_widths are set below */
	rel->notnullattnums = NULL;
	rel->lateral_vars = NIL;
	rel->indexlist = NIL;
	rel->statlist = NIL;
	rel->pages = 0;
	rel->tuples = 0;
	rel->allvisfrac = 0;
```

注意 `rel->tuples`、`rel->pages` 初值是 0——它们要等统计信息填进来才有意义。
也注意 `cheapest_startup_path` / `cheapest_total_path` / `cheapest_unique_path`
这三个「最优槽」：优化器不只保留一条最优路径，而是**按用途分类**保留——
启动代价最小的、总代价最小的、能保证唯一性的。这三个槽位决定了后面
「参数化嵌套循环」能不能用上。

## 3 统计信息从哪来：关系规模估算

优化器的定价需要两个数：**这张表有多少行**（`rel->tuples`）与
**这张表占多少页**（`rel->pages`）。它们来自系统目录与 `pg_statistic`。

入口是 `src/backend/optimizer/util/plancat.c:get_relation_info`：

```c
//  src/backend/optimizer/util/plancat.c:117-130
get_relation_info(PlannerInfo *root, Oid relationObjectId, bool inhparent,
				  RelOptInfo *rel)
{
	Index		varno = rel->relid;
	Relation	relation;
	bool		hasindex;
	List	   *indexinfos = NIL;

	/*
	 * We need not lock the relation since it was already locked, either by
	 * the rewriter or when expand_inherited_rtentry() added it to the query's
	 * rangetable.
	 */
	relation = table_open(relationObjectId, NoLock);
```

`table_open` 走的是 **relcache**——正好落在「一切皆表」那条不变量上：优化器
读元数据的方式，和用户执行 `SELECT * FROM pg_class` 是同一套缓存。

拿到 `pg_class` 的行数与页数之后，还要算 **WHERE 条件过滤后还剩多少行**。
这一步在 `src/backend/optimizer/path/costsize.c:set_baserel_size_estimates`：

```c
//  src/backend/optimizer/path/costsize.c:5349-5368
set_baserel_size_estimates(PlannerInfo *root, RelOptInfo *rel)
{
	double		nrows;

	/* Should only be applied to base relations */
	Assert(rel->relid > 0);

	nrows = rel->tuples *
		clauselist_selectivity(root,
							   rel->baserestrictinfo,
							   0,
							   JOIN_INNER,
							   NULL);

	rel->rows = clamp_row_est(nrows);

	cost_qual_eval(&rel->baserestrictcost, rel->baserestrictinfo, root);

	set_rel_width(root, rel);
}
```

三个动作：**行数 × 选择率 = 结果行数**（`clamp_row_est` 把它夹在一个合理
区间内，防止 0 行或天文数字把计划带进沟里）；**条件求值代价**单独记到
`baserestrictcost`；**列宽**用来估输出行的大小。

`clauselist_selectivity` 在 `src/backend/optimizer/path/clausesel.c:clauselist_selectivity_ext`，
它内部用的是「独立假设」——**默认各个条件互相独立**，只有当目录里存在
扩展统计对象（`CREATE STATISTICS`）或者条件来自同一个等价类时，才会引入
相关性修正。这是后面讲「代价模型失手」时的一个大伏笔。

## 4 候选路径从哪来：路径生成

有了规模估算，优化器开始枚举候选。入口是 `set_rel_pathlist`，
`src/backend/optimizer/path/allpaths.c:set_rel_pathlist`：

```c
//  src/backend/optimizer/path/allpaths.c:473-520
set_rel_pathlist(PlannerInfo *root, RelOptInfo *rel,
				 Index rti, RangeTblEntry *rte)
{
	if (IS_DUMMY_REL(rel))
	{
		/* We already proved the relation empty, so nothing more to do */
	}
	else if (rte->inh)
	{
		/* It's an "append relation", process accordingly */
		set_append_rel_pathlist(root, rel, rti, rte);
	}
	else
	{
		switch (rel->rtekind)
		{
			case RTE_RELATION:
				if (rte->relkind == RELKIND_FOREIGN_TABLE)
				{
					/* Foreign table */
					set_foreign_pathlist(root, rel, rte);
				}
				else if (rte->tablesample != NULL)
				{
					/* Sampled relation */
					set_tablesample_rel_pathlist(root, rel, rte);
				}
				else
				{
					/* Plain relation */
					set_plain_rel_pathlist(root, rel, rte);
				}
				break;
			case RTE_SUBQUERY:
				/* Subquery --- fully handled during set_rel_size */
				break;
			case RTE_FUNCTION:
				/* RangeFunction */
				set_function_pathlist(root, rel, rte);
				break;
			case RTE_TABLEFUNC:
				/* Table Function */
				set_tablefunc_pathlist(root, rel, rte);
				break;
			case RTE_VALUES:
				/* Values list */
				set_values_pathlist(root, rel, rte);
				break;
```

这个 switch 是**「优化器支持哪些数据源」**的完整清单：普通表、外部表、
采样表、表函数、函数返回值、VALUES 列表、子查询。扩展想接入优化器，
就是在 `rtekind` 这一层加分支。

普通表走 `set_plain_rel_pathlist`，它会依次考虑：

- **顺序扫描**（`create_seqscan_paths`，`src/backend/optimizer/path/allpaths.c:set_base_rel_pathlists`
  附近的 `set_base_rel_pathlists` 会为每个基表准备这一步）；
- **索引扫描**（`create_index_paths`，`src/backend/optimizer/path/indxpath.c:create_index_paths`），
  它会遍历该关系上的**每一个索引**，为每一个索引构造多种路径形态：
  普通索引扫描、只读索引扫描（Index Only Scan）、位图堆扫描
  （Bitmap Heap Scan）、以及带参数的形式（参数化索引扫描）。

`create_index_paths` 之所以复杂，是因为它要处理**多种索引列组合**：
单列索引、多列索引的前缀组合、`WHERE` 条件里可用的索引、以及「索引扫描
只能带部分条件，剩余条件要回表过滤」这件事。剩下的条件叫 `qpquals`，
在 `cost_index` 里被单独计价（`src/backend/optimizer/path/costsize.c:cost_index` 附近）。

## 5 代价模型：给方案标价

在[选择率与扫描成本](/labs/postgresql/#cost)里找出计划翻转的第一个命中率。这里故意只保留页的代价，不能用它预测真实 EXPLAIN 数字。

代价是一个三元组（`src/include/nodes/primnodes.h` 里的 `Cost`）：

- `startup_cost`：**出第一行之前**要花的钱；
- `total_cost`：整个方案跑完要花的钱；
- `rows`：预计输出行数。

`startup` 与 `total` 分开，是因为「排序」和「哈希聚合」这类节点的
startup 很高但 total 未必高——一条 `LIMIT 10` 的查询要的是 startup 最小的
那个方案，而不是 total 最小的。

代价参数是一组 GUC，用户可调。默认值的定义在
`src/backend/utils/misc/guc_tables.c`：`seq_page_cost`（`guc_tables.c:ConfigureNamesReal`）、
`random_page_cost`、`cpu_tuple_cost`、
`cpu_index_tuple_cost`、`cpu_operator_cost`、
`parallel_setup_cost`、`effective_cache_size`（`guc_tables.c:ConfigureNamesInt`）、
`min_parallel_table_scan_size`。

**这组默认值隐含一个假设：数据在磁盘上，不在缓存里。** SSD 上把
`random_page_cost` 调到 1.1~2.0 是常见调优，本质就是修正这条假设。

### 1 顺序扫描的账

`src/backend/optimizer/path/costsize.c:cost_seqscan`：

```c
//  src/backend/optimizer/path/costsize.c:295-333
cost_seqscan(Path *path, PlannerInfo *root,
			 RelOptInfo *baserel, ParamPathInfo *param_info)
{
	Cost		startup_cost = 0;
	Cost		cpu_run_cost;
	Cost		disk_run_cost;
	double		spc_seq_page_cost;
	QualCost	qpqual_cost;
	Cost		cpu_per_tuple;

	/* Should only be applied to base relations */
	Assert(baserel->relid > 0);
	Assert(baserel->rtekind == RTE_RELATION);

	/* Mark the path with the correct row estimate */
	if (param_info)
		path->rows = param_info->ppi_rows;
	else
		path->rows = baserel->rows;

	/* fetch estimated page cost for tablespace containing table */
	get_tablespace_page_costs(baserel->reltablespace,
							  NULL,
							  &spc_seq_page_cost);

	/*
	 * disk costs
	 */
	disk_run_cost = spc_seq_page_cost * baserel->pages;

	/* CPU costs */
	get_restriction_qual_cost(root, baserel, param_info, &qpqual_cost);

	startup_cost += qpqual_cost.startup;
	cpu_per_tuple = cpu_tuple_cost + qpqual_cost.per_tuple;
	cpu_run_cost = cpu_per_tuple * baserel->tuples;
	/* tlist eval costs are paid per output row, not per tuple scanned */
	startup_cost += path->pathtarget->cost.startup;
	cpu_run_cost += path->pathtarget->cost.per_tuple * path->rows;
```

拆开看，顺序扫描的账是三笔：

1. **磁盘账**：`seq_page_cost × 页数`——扫过的每一页都要按顺序读一遍；
2. **CPU 账**：`cpu_tuple_cost × 元组数`——每扫一行都要付一次「拿到并丢掉它」的钱；
3. **条件账**：`qpqual_cost.per_tuple × 元组数`——每行都要判一次 WHERE 条件。

注意第二笔用的是 `baserel->tuples`（**扫描**的行数），第三笔的目标列表
代价用的是 `path->rows`（**输出**的行数）。**扫得多和出得多是两笔账**，
这是后面理解「为什么加了个 WHERE 反而更快」的钥匙。

### 2 索引扫描的账

索引扫描的账更复杂，因为它要算**随机访问堆页**的代价。核心是
`cost_index`（`src/backend/optimizer/path/costsize.c:cost_index`），它先问索引
访问方法要三个数（`cost_index()` 附近）：
要读多少索引页、要回表多少堆页、索引与堆的**相关性**（correlation）有多高。

「读多少堆页」用的是 **Mackert & Lohman 公式**，
`src/backend/optimizer/path/costsize.c:index_pages_fetched`：

```c
//  src/backend/optimizer/path/costsize.c:916-959
	/* T is # pages in table, but don't allow it to be zero */
	T = (pages > 1) ? (double) pages : 1.0;

	/* Compute number of pages assumed to be competing for cache space */
	total_pages = root->total_table_pages + index_pages;
	total_pages = Max(total_pages, 1.0);
	Assert(T <= total_pages);

	/* b is pro-rated share of effective_cache_size */
	b = (double) effective_cache_size * T / total_pages;

	/* force it positive and integral */
	if (b <= 1.0)
		b = 1.0;
	else
		b = ceil(b);

	/* This part is the Mackert and Lohman formula */
	if (T <= b)
	{
		pages_fetched =
			(2.0 * T * tuples_fetched) / (2.0 * T + tuples_fetched);
		if (pages_fetched >= T)
			pages_fetched = T;
		else
			pages_fetched = ceil(pages_fetched);
	}
	else
	{
		double		lim;

		lim = (2.0 * T * b) / (2.0 * T - b);
		if (tuples_fetched <= lim)
		{
			pages_fetched =
				(2.0 * T * tuples_fetched) / (2.0 * T + tuples_fetched);
		}
		else
		{
			pages_fetched =
				b + (tuples_fetched - lim) * (T - b) / T;
		}
		pages_fetched = ceil(pages_fetched);
	}
```

这个公式在说：**取回 `tuples_fetched` 行，随机访问会摸到多少个不同的页**。
它的核心洞察是「缓存够大时，取 N 行不会摸 N 个页」。具体地：

- 表能整个装进 `effective_cache_size`（`T <= b`）时，走第一个分支，
  命中 `2TN/(2T+N)`——取的行越多，越接近「每行一个页」（完全随机）；
- 装不下时，`b` 是这张表能分到的缓存份额，超出部分退化成完全随机访问，
  用 `b + (tuples_fetched - lim) * (T - b) / T` 线性外推。

`b` 的算法本身也值得看：它按**表的页数占全库页数的比例**去分
`effective_cache_size`。也就是说，**优化器假设所有表在抢同一块缓存**——
这是并发场景下的一个乐观假设。

### 3 位图扫描的账

Bitmap Heap Scan 的账结构不同：先把索引条件转成一张「位图」，再按位图去堆里
取行。所以它有独立的计价函数：`cost_bitmap_heap_scan`
（`src/backend/optimizer/path/costsize.c:cost_bitmap_heap_scan`）、`cost_bitmap_tree_node`
（`costsize.c:cost_bitmap_tree_node`）、`cost_bitmap_and_node`（`costsize.c:cost_bitmap_and_node`）、
`cost_bitmap_or_node`（`costsize.c:cost_bitmap_or_node`）。

位图扫描的杀手锏是**批量取行**：位图按页号排序，所以同一页上的行会挨着读，
这让 `random_page_cost` 的估算从「每行一页」降到「每页一次」。

## 6 挑选：add_path 的支配淘汰

候选生成完，进入挑选。核心函数 `add_path`，
`src/backend/optimizer/util/pathnode.c:add_path`：

```c
// src/backend/optimizer/util/pathnode.c:464-486
add_path(RelOptInfo *parent_rel, Path *new_path)
{
	bool		accept_new = true;	/* unless we find a superior old path */
	int			insert_at = 0;	/* where to insert new item */
	List	   *new_path_pathkeys;
	ListCell   *p1;

	/*
	 * This is a convenient place to check for query cancel --- no part of the
	 * planner goes very long without calling add_path().
	 */
	CHECK_FOR_INTERRUPTS();

	/* Pretend parameterized paths have no pathkeys, per comment above */
	new_path_pathkeys = new_path->param_info ? NIL : new_path->pathkeys;

	/*
	 * Loop to check proposed new path against old paths.  Note it is possible
	 * for more than one old path to be tossed out because new_path dominates
	 * it.
	 */
	foreach(p1, parent_rel->pathlist)
	{
```

两条注释藏着两个设计：

- `CHECK_FOR_INTERRUPTS()` —— `add_path` 是优化器里被调用得最频繁的函数，
  所以它成了检查查询取消（Ctrl-C）的天然位置；
- 「参数化路径没有 pathkeys」—— 带参数的路径依赖外层的值，它的排序属性
  不再是固定的，比较时必须假装两者都没有。

淘汰的规则是**支配（dominance）**：如果新路径在代价、排序属性、参数依赖
三个维度上都不比旧路径差，就用新的替换旧的。代价比较的规则在
`src/backend/optimizer/util/pathnode.c:compare_path_costs`：

```c
//  src/backend/optimizer/util/pathnode.c:72-115
compare_path_costs(Path *path1, Path *path2, CostSelector criterion)
{
	/* Number of disabled nodes, if different, trumps all else. */
	if (unlikely(path1->disabled_nodes != path2->disabled_nodes))
	{
		if (path1->disabled_nodes < path2->disabled_nodes)
			return -1;
		else
			return +1;
	}

	if (criterion == STARTUP_COST)
	{
		if (path1->startup_cost < path2->startup_cost)
			return -1;
		if (path1->startup_cost > path2->startup_cost)
			return +1;

		/*
		 * If paths have the same startup cost (not at all unlikely), order
		 * them by total cost.
		 */
		if (path1->total_cost < path2->total_cost)
			return -1;
		if (path1->total_cost > path2->total_cost)
			return +1;
	}
	else
	{
		if (path1->total_cost < path2->total_cost)
			return -1;
		if (path1->total_cost > path2->total_cost)
			return +1;

		/*
		 * If paths have the same total cost, order them by startup cost.
		 */
		if (path1->startup_cost < path2->startup_cost)
			return -1;
		if (path1->startup_cost > path2->startup_cost)
			return +1;
	}
	return 0;
}
```

三个细节：

1. **被禁用的节点优先出局**——`enable_seqscan`、`enable_nestloop` 这些 GUC
   不是把代价调高，而是直接把 `disabled_nodes` 加一，让它无论多便宜都排在
   别人后面。这解释了为什么 `SET enable_seqscan = off` 是「禁止」而不是
   「惩罚」。
2. **先比主指标，再比次指标**：比 startup 时以 total 为平局判据，反之亦然。
   两级比较避免了「启动快但总量大」和「启动慢但总量小」互相抵消。
3. **比较是严格小于/大于**，代价相等时返回 0，接着由 pathkeys 与参数依赖
   决定去留。

真正读懂 `add_path`，要记住的是它的**目标不是找出最优路径，而是维护一个
「帕累托前沿」**：每个保留的路径都在某个维度上不可被替代。所以
`pathlist` 里通常有好几条路径——一条总代价最小、一条启动代价最小、
一条带排序属性（供 merge join 用）。

## 7 连接：三种算法与 PG 18 的两阶段代价

两张表的连接有三种物理实现，对应三个 `Path` 类型与三个计价函数：

| 算法 | Path 类型 | 计价入口 | 前提 |
| --- | --- | --- | --- |
| 嵌套循环 | `NestPath` | `initial_cost_nestloop` / `final_cost_nestloop` | 无（最通用） |
| 哈希连接 | `HashPath` | `initial_cost_hashjoin` / `final_cost_hashjoin` | 内表可哈希（内存放得下） |
| 归并连接 | `MergePath` | `initial_cost_mergejoin` / `final_cost_mergejoin` | 两边都已按 join key 排序 |

PG 18 把每种算法的计价拆成了**两段**，这个拆分是本章最需要更新的认知。
`initial_cost_*` 先做**粗算**（用上下界），`final_cost_*` 在参数化路径
定型后再做**精算**。

嵌套循环的粗算在 `src/backend/optimizer/path/costsize.c:initial_cost_nestloop`：

```c
// src/backend/optimizer/path/costsize.c:3267-3305
initial_cost_nestloop(PlannerInfo *root, JoinCostWorkspace *workspace,
					  JoinType jointype,
					  Path *outer_path, Path *inner_path,
					  JoinPathExtraData *extra)
{
	int			disabled_nodes;
	Cost		startup_cost = 0;
	Cost		run_cost = 0;
	double		outer_path_rows = outer_path->rows;
	Cost		inner_rescan_start_cost;
	Cost		inner_rescan_total_cost;
	Cost		inner_run_cost;
	Cost		inner_rescan_run_cost;

	/* Count up disabled nodes. */
	disabled_nodes = enable_nestloop ? 0 : 1;
	disabled_nodes += inner_path->disabled_nodes;
	disabled_nodes += outer_path->disabled_nodes;

	/* estimate costs to rescan the inner relation */
	cost_rescan(root, inner_path,
				&inner_rescan_start_cost,
				&inner_rescan_total_cost);

	/* cost of source data */

	/*
	 * NOTE: clearly, we must pay both outer and inner paths' startup_cost
	 * before we can start returning tuples, so the join's startup cost is
	 * their sum.  We'll also pay the inner path's rescan startup cost
	 * multiple times.
	 */
	startup_cost += outer_path->startup_cost + inner_path->startup_cost;
	run_cost += outer_path->total_cost - outer_path->startup_cost;
	if (outer_path_rows > 1)
		run_cost += (outer_path_rows - 1) * inner_rescan_start_cost;

	inner_run_cost = inner_path->total_cost - inner_path->startup_cost;
	inner_rescan_run_cost = inner_rescan_total_cost - inner_rescan_start_cost;
```

账是这样算的：**外层扫一遍，内层每个外层行重扫一次**。所以内层的
「重新扫描代价」（rescan cost）被乘上了外层行数。

`cost_rescan`（`src/backend/optimizer/path/costsize.c:cost_rescan`）负责区分两种
内层路径：**能重扫的**（顺序扫描、索引扫描——索引扫描可以带参数重扫）
和**不能重扫的**（物化节点、哈希表——它们只能扫一遍，第二次起是白嫖）。
所以物化节点（`Material`）的价值就在这里：它把「不能重扫」变成
「能重扫但每次要付一次物化开销」。

哈希连接的粗算在 `src/backend/optimizer/path/costsize.c:initial_cost_hashjoin`，归并连接的
在 `src/backend/optimizer/path/costsize.c:initial_cost_mergejoin`。两者的账结构完全不同：

- **哈希连接**：建表（build）一次，探测（probe）每个外层行一次。
  代价高在 build 侧的一次性开销上，所以内表越大越不划算；
- **归并连接**：两边都必须是**有序流**，靠「归并」而不是靠「查找」来配对。
  这就是为什么 `PathKey` 在连接算法里如此重要。

### 4 参数化路径：嵌套循环的内层

嵌套循环的威力在于**内层可以带参数**。比如：

```sql
SELECT * FROM orders o JOIN users u ON u.id = o.user_id;
```

内层 `users` 的扫描可以带一个参数 `user_id = o.user_id`，变成
「拿一个具体的 id 去索引里点一次」。这就是 `RelOptInfo` 上
`ppilist`（参数化路径列表）与 `cheapest_parameterized_paths` 槽位的用途。

代价模型要处理这件事：带参数的内层路径，输出行数依赖参数值，
所以 `path->rows` 要用 `param_info->ppi_rows` 而不是 `baserel->rows`——
上面 `cost_seqscan` 里那两行 `if (param_info)` 分支就是在做这件事。

**参数化路径不能带排序属性**（`add_path` 里那句
`new_path->param_info ? NIL : new_path->pathkeys`），
因为外层的值没确定之前，内层的顺序无从谈起。

### 5 PathKey：排序要求变成约束

排序属性在 PG 里叫 **`PathKey`**，定义在
`src/include/nodes/pathnodes.h`，构造在
`src/backend/optimizer/path/pathkeys.c:make_pathkey_from_sortinfo`（`make_pathkey_from_sortinfo`）
与 `pathkeys.c:make_pathkey_from_sortop`（`make_pathkey_from_sortop`）。

`PathKey` 的核心是 **EquivalenceClass（等价类）**——一组被证明相等的
表达式。`a.id = b.user_id` 会让 `(a.id)` 与 `(b.user_id)` 落进同一个等价类，
于是「按 a.id 排序」和「按 b.user_id 排序」变成了同一个排序要求。

等价类的建立在 `src/backend/optimizer/path/equivclass.c:process_equivalence`
（`process_equivalence`）。它有两条产出路径：

- `generate_base_implied_equalities`（`equivclass.c:generate_base_implied_equalities`）——从基表的
  主键/唯一约束推出隐含等式（`a.id = a.id` 这种，以及唯一键蕴含的等式）；
- `generate_join_implied_equalities`（`equivclass.c:generate_join_implied_equalities`）——从连接条件
  推出跨表等式。

有了等价类，优化器能回答两个关键问题：

1. **这条路径是不是已经按我要的顺序排好了？**——`pathkeys_contained_in`
   （`pathkeys.c:pathkeys_contained_in`）；
2. **归并连接可行吗？**——两边的排序键能不能对上。

`get_cheapest_path_for_pathkeys`（`pathkeys.c:get_cheapest_path_for_pathkeys`）是「在满足某排序要求
的路径里挑最便宜的」这个操作的核心实现。

## 8 上层节点：分组、聚合、排序、窗口

join 之上是「上层规划」，由 `grouping_planner`
（`src/backend/optimizer/plan/planner.c:grouping_planner`）负责，它在
`src/backend/optimizer/path/allpaths.c` 的 `create_upper_paths` 一族里
为每个 upper rel 生成候选：

- **分组**：`GroupPath` / `AggPath` / `HashAggPath`——分组方式有
  排序分组、哈希分组、以及增量排序分组；
- **聚合**：`AggPath`（有序聚合省内存但要先排序）；
- **排序**：`SortPath`；
- **去重**：`UniquePath`；
- **窗口函数**：`WindowAggPath`；
- **集合操作**：`SetOpPath`（UNION/INTERSECT/EXCEPT）；
- **物化**：`MaterialPath`、`MemoizePath`。

排序与聚合的计价在 `src/backend/optimizer/path/costsize.c:cost_sort`
（`cost_sort`）与 `costsize.c:cost_agg`（`cost_agg`）；排序还有个变体
**增量排序**（`cost_incremental_sort`，`costsize.c:cost_incremental_sort`），
它利用「前几列已经有序」这个事实，只对后面几列排。

## 9 落地：create_plan 把 Path 翻成 Plan

挑选结束后，最优的 `Path` 树要变成可执行的 `Plan` 树。
入口 `src/backend/optimizer/plan/createplan.c:create_plan`：

```c
//  src/backend/optimizer/plan/createplan.c:341-353
create_plan(PlannerInfo *root, Path *best_path)
{
	Plan	   *plan;

	/* plan_params should not be in use in current query level */
	Assert(root->plan_params == NIL);

	/* Initialize this module's workspace in PlannerInfo */
	root->curOuterRels = NULL;
	root->curOuterParams = NIL;

	/* Recursively process the path tree, demanding the correct tlist result */
	plan = create_plan_recurse(root, best_path, CP_EXACT_TLIST);
```

`create_plan_recurse`（`createplan.c:create_plan_recurse`）按 Path 类型分派到
`create_scan_plan`（`createplan.c:create_scan_plan`）、`create_join_plan`（`createplan.c:create_join_plan`）、
`create_append_plan`（`createplan.c:create_append_plan`）等等。

翻译过程不是字段拷贝——**索引扫描要重写表达式**。原因：索引路径上存的是
「索引列的原始表达式」，但执行期要按查询里的表达式取值。这个重写由
`set_plan_refs`（`src/backend/optimizer/plan/setrefs.c:set_plan_refs`）完成，
索引扫描的版本是 `set_indexonlyscan_references`（`setrefs.c:set_indexonlyscan_references`）等。

**执行参数（Param）的编号**也在这一步定下来：`NestLoopParam` 会被分配
参数 ID，由内层节点持有。如果有参数没能落到某个计划节点上，
`create_plan` 会直接报错：

```c
//  src/backend/optimizer/plan/createplan.c:374-376
	/* Check we successfully assigned all NestLoopParams to plan nodes */
	if (root->curOuterParams != NIL)
		elog(ERROR, "failed to assign all NestLoopParams to plan nodes");
```

## 10 代价模型会失手：边界与坑

这一节是本章最实用的部分。代价模型的每个数字都建立在假设上，
假设偏了，计划就偏了。

### 6 统计信息缺失或过期

`pg_statistic` 里的直方图由 `ANALYZE` 产生。表刚灌完大量数据没跑 ANALYZE，
`rel->tuples` 就还是旧值——优化器会拿一个偏小的行数去算选择性，
选出「嵌套循环 + 索引点查」这种在小数据上快、在大数据上崩的计划。

`reltuples` 与 `relpages` 还有一个特殊之处：它们可以由 `VACUUM`/`ANALYZE`
更新，也可以在**插入行数达到阈值时**由 `CREATE INDEX` 或 `VACUUM` 顺带更新，
但**普通 INSERT 不会更新它们**——这是 PG 的一个经典反直觉点。

### 7 条件之间的相关性

`clauselist_selectivity` 默认各条件独立。两个高度相关的条件
（`x > 0 AND x < 1`）独立假设会严重低估选择率。补救手段是
`CREATE STATISTICS`（扩展统计对象），它把多列统计信息挂进
`pg_statistic_ext`，让优化器知道这几列相关。

### 8 缓存假设

三处假设值得单独点出来：

1. **所有表抢同一块缓存**——`index_pages_fetched` 里 `b` 的算法
   （`costsize.c:index_pages_fetched`）按页数比例分 `effective_cache_size`；
2. **缓存内容不变**——`random_page_cost` 假设随机访问会落盘，
   SSD 上这个假设直接错；
3. **并行 worker 之间不抢资源**——并行方案的代价把 CPU 成本按 worker 数平摊
   （`cost_seqscan` 末尾的 `parallel_divisor`），磁盘成本却不平摊。

### 9 参数化路径与通用计划

PREPARE 出来的语句有两条路：**通用计划**（generic plan）与
**定制计划**（custom plan）。定制计划在执行时用实际参数值重新规划，
代价更准，但每次都要付规划开销。PG 会在两者间做切换，切换时机由
`plan_cache_mode` 与 `custom_plan_tries` 控制——当通用计划的估算代价不再
明显高于定制计划时，就切到通用计划。

**这条机制是「同一条 SQL 有时快有时慢」的一个常见来源**：参数值变了，
走的可能就不是同一条路径。

### 10 代价模型里的 clamp

`clamp_row_est`（`src/backend/optimizer/path/costsize.c:clamp_row_est`）把行数估计
夹在一个区间内。这是必要的保护，但也意味着**极端倾斜的数据分布会被抹平**——
比如一列里 99.9% 的值相同，优化器看到的仍然是一个「均匀分布」的估计。

## 11 怎么验证：四种手段

| 手段 | 命令 | 能看到什么 | 代价 |
| --- | --- | --- | --- |
| 静态计划 | `EXPLAIN <query>` | 计划树、各节点估算行数与代价 | 不执行查询 |
| 实际执行 | `EXPLAIN ANALYZE <query>` | 真实行数、真实耗时，与估算并排对比 | 真跑一遍 |
| 计划追踪 | `EXPLAIN (ANALYZE, BUFFERS, VERBOSE)` | 缓冲命中/读取、每个节点的 I/O | 真跑一遍 |
| 计划文本 | `debug_print_plan = on` | 优化器内部的 Path 树 | 全局日志，噪声大 |

**读 `EXPLAIN ANALYZE` 的关键是盯「估算 vs 实际」的偏差**。
`EXPLAIN ANALYZE` 输出的每一行都有 `rows=...`（估算）与 `actual rows=...`
（实际）两列；两者差一个数量级，就是优化器判断错了的现场证据。

```sql
EXPLAIN (ANALYZE, BUFFERS)
SELECT count(*) FROM orders WHERE user_id = 42;
```

`BUFFERS` 给出的 `shared hit` / `shared read` 是判断「是不是 IO 瓶颈」
的硬证据——`hit` 高说明数据在缓存里，这时把 `random_page_cost` 调高
通常收益有限。

`auto_explain` 扩展（`contrib/auto_explain/`）能在不手工下 SQL 的情况下
把慢查询的计划记进日志，阈值可按 `auto_explain.log_min_duration` 调。

## 12 坑点速查表

| 现象 | 根因 | 定位点 | 处理方向 |
| --- | --- | --- | --- |
| 数据量涨上来后突然改走全表扫描 | `reltuples` 失真 → 行数估计暴涨 | `EXPLAIN` 里 `rows=` 与 `actual rows=` | 跑 `ANALYZE`；必要时调 `random_page_cost` |
| 明明有索引不用 | 索引扫描的估算代价高于顺序扫描 | `cost_index` vs `cost_seqscan` | 查选择率与相关性；`CREATE STATISTICS` |
| 多列过滤返回很少行却走了索引扫描 | 各条件独立假设低估了选择率 | `clauselist_selectivity` | `CREATE STATISTICS` 定义多列相关性 |
| 嵌套循环在生产上退化 | 参数化路径估算基于外层行数 | `initial_cost_nestloop` 的 `outer_path_rows` | 收集更准的统计信息；检查外层行数估计 |
| 计划每次都变 | 通用/定制计划切换 | `plan_cache_mode`、`custom_plan_tries` | 固定 `plan_cache_mode` 或提高 `custom_plan_tries` |
| 并行没被用上 | 并行安全性检查没过 | `planner.c:standard_planner` 的四项前置条件 | 去掉并行不安全函数；调 `min_parallel_table_scan_size` |
| 改 `enable_seqscan = off` 后计划更差 | 禁用是加 `disabled_nodes`，不是调代价 | `compare_path_costs` 首段 | 用 `SET LOCAL` 临时验证，不要写进配置 |
| 索引明明存在却没被考虑 | 索引部分失效（谓词不匹配、列类型不匹配） | `create_index_paths` 的匹配逻辑 | `REINDEX`；检查谓词是否被索引包含 |

## 13 常见误区

**误区一：「优化器会选出最优计划」。**
它只在**它能想到的候选**里选。候选集由 `set_rel_pathlist` 一族决定，
枚举不出来的方案（很多扩展的定制扫描方式）根本不在选项里。

**误区二：「`EXPLAIN` 里的 cost 是真实耗时」。**
那是**估算**，单位是 `cost` 这个抽象单位，不是毫秒。两棵树 cost 相差 10%
并不意味着一个快 10%。

**误区三：「关掉顺序扫描能让 PG 用索引」。**
`enable_seqscan = off` 是给顺序扫描加 `disabled_nodes`，代价模型里它
仍然参与竞争；被禁用的路径排在最后，在别的路径都被禁掉时它仍然会赢。

**误区四：「统计信息只需要 ANALYZE 一次」。**
`ANALYZE` 的结果有采样误差（默认采样 30000 行），
`default_statistics_target` 控制采样量；数据分布变化后需要重新分析。

**误区五：「索引扫描总比顺序扫描快」。**
小表上顺序扫描更快，而且往往快很多——优化器选顺序扫描常常是对的。

**误区六：「`EXPLAIN ANALYZE` 和 `EXPLAIN` 一样安全」。**
`EXPLAIN ANALYZE` 会**真的执行**语句。写错的 UPDATE 会被执行掉。

## 14 反模式

- **用 `enable_*` 参数治标**。`enable_nestloop = off` 这类设置是在跟优化器
  对抗，它会同时破坏其它本来正确的决策。真正的问题往往在统计信息上。
- **在应用里硬编码 `EXPLAIN` 的输出形状**。计划会随数据量、GUC、
  PG 小版本变化而变，写死等于埋雷。
- **为了「让 PG 用上索引」而盲目加索引**。索引不只是让优化器多一个选项，
  它还要付出写入代价、膨胀代价、VACUUM 代价。
- **只看 estimated cost 不看 actual**。`EXPLAIN` 不加 `ANALYZE` 时你看到
  的是优化器的自说自话。

## 15 源码引用索引

| 主题 | 文件:行 | 说明 |
| --- | --- | --- |
| 规划入口 | `src/backend/optimizer/plan/planner.c:planner` | `planner()`，hook 挂载点 |
| 规划主流程 | `src/backend/optimizer/plan/planner.c:standard_planner` | `standard_planner()` |
| 子查询规划 | `src/backend/optimizer/plan/planner.c:subquery_planner` | `subquery_planner()` |
| 上层规划 | `src/backend/optimizer/plan/planner.c:grouping_planner` | `grouping_planner()` |
| 关系对象 | `src/backend/optimizer/util/relnode.c:build_simple_rel` | `build_simple_rel()`，槽位初始化 |
| 目录读取 | `src/backend/optimizer/util/plancat.c:get_relation_info` | `get_relation_info()` |
| 路径生成 | `src/backend/optimizer/path/allpaths.c:set_rel_pathlist` | `set_rel_pathlist()` |
| 索引路径 | `src/backend/optimizer/path/indxpath.c:create_index_paths` | `create_index_paths()` |
| 路径淘汰 | `src/backend/optimizer/util/pathnode.c:add_path` | `add_path()` |
| 代价比较 | `src/backend/optimizer/util/pathnode.c:compare_path_costs` | `compare_path_costs()` |
| 顺序扫描计价 | `src/backend/optimizer/path/costsize.c:cost_seqscan` | `cost_seqscan()` |
| 索引扫描计价 | `src/backend/optimizer/path/costsize.c:cost_index` | `cost_index()` |
| 缓存命中估算 | `src/backend/optimizer/path/costsize.c:index_pages_fetched` | `index_pages_fetched()`，Mackert-Lohman |
| 行数夹取 | `src/backend/optimizer/path/costsize.c:clamp_row_est` | `clamp_row_est()` |
| 规模估算 | `src/backend/optimizer/path/costsize.c:set_baserel_size_estimates` | `set_baserel_size_estimates()` |
| 选择率 | `src/backend/optimizer/path/clausesel.c:clauselist_selectivity_ext` | `clauselist_selectivity()` |
| 嵌套循环计价 | `src/backend/optimizer/path/costsize.c:initial_cost_nestloop` | `initial_cost_nestloop()` |
| 哈希连接计价 | `src/backend/optimizer/path/costsize.c:initial_cost_hashjoin` | `initial_cost_hashjoin()` |
| 归并连接计价 | `src/backend/optimizer/path/costsize.c:initial_cost_mergejoin` | `initial_cost_mergejoin()` |
| 重新扫描计价 | `src/backend/optimizer/path/costsize.c:cost_rescan` | `cost_rescan()` |
| 等价类 | `src/backend/optimizer/path/equivclass.c:process_equivalence` | `process_equivalence()` |
| 排序键 | `src/backend/optimizer/path/pathkeys.c:make_pathkey_from_sortinfo` | `make_pathkey_from_sortinfo()` |
| 排序键包含 | `src/backend/optimizer/path/pathkeys.c:pathkeys_contained_in` | `pathkeys_contained_in()` |
| 计划生成 | `src/backend/optimizer/plan/createplan.c:create_plan` | `create_plan()` |
| 计划引用改写 | `src/backend/optimizer/plan/setrefs.c:set_plan_refs` | `set_plan_refs()` |
| 代价参数 | `src/backend/utils/misc/guc_tables.c:ConfigureNamesReal` | `seq_page_cost` 等 GUC 定义 |

## 16 核心机制总结

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| 优化器在干什么 | 枚举候选方案 → 定价 → 支配淘汰 → 翻译成 Plan | `planner.c:planner`、`planner.c:standard_planner` |
| 优化器的两个主角 | `RelOptInfo`（关系）与 `Path`（方案） | `relnode.c:build_simple_rel`、`pathnodes.h` |
| 候选从哪来 | `set_rel_pathlist` 一族，按 `rtekind` 分派 | `allpaths.c:set_rel_pathlist` |
| 代价是什么 | `startup_cost` / `total_cost` / `rows` 三元组 | `costsize.c:cost_seqscan` |
| 代价的输入 | `pg_class` 的行数页数 × 条件选择率 | `plancat.c:get_relation_info`、`costsize.c:set_baserel_size_estimates` |
| 怎么淘汰 | `add_path` 的支配关系，三维度（代价/排序键/参数） | `pathnode.c:add_path`、`pathnode.c:compare_path_costs` |
| 连接怎么选 | 嵌套循环/哈希/归并，各有前提与账 | `costsize.c:initial_cost_nestloop`、`costsize.c:initial_cost_hashjoin`、`costsize.c:initial_cost_mergejoin` |
| 参数化路径 | 内层带外层值的扫描，只能用于嵌套循环 | `cost_seqscan` 的 `param_info` 分支 |
| 排序从哪来 | `PathKey` + `EquivalenceClass` | `pathkeys.c:make_pathkey_from_sortinfo`、`equivclass.c:process_equivalence` |
| 怎么落地 | `create_plan` 递归翻译，`set_plan_refs` 改写表达式 | `createplan.c:create_plan`、`setrefs.c:set_plan_refs` |
| 什么时候会失手 | 统计过期、相关性被忽略、缓存假设偏差 | `clausesel.c:clauselist_selectivity_ext`、`costsize.c:index_pages_fetched` |
| 怎么验证 | `EXPLAIN ANALYZE` 对比估算与实际行数 | `guc_tables.c:ConfigureNamesReal` 一组 GUC 可现场调 |

## 17 同系列前后文

- 上一篇：[查询执行全景](../../L10-executor/learning-path/03-query-pipeline.md)
  —— 查询树怎么变成执行计划、代价又是怎么估出来的。
- 下一篇：[索引访问方法：AM 通用层与扫描接口](../../L06-access-index/learning-path/20-index-am-framework.md)
  —— 计划里的索引路径怎么被生成 —— 索引通用层与扫描接口。
- 延伸：[B-tree 的分裂与并发、Hash 索引](../../L07-access-nbtree/learning-path/16-btree-hash-internals.md)
  —— 被优化器挑中的索引，内部怎么工作。

## 18 参考资料

- PostgreSQL 官方文档：[Chapter 52. Overview of the Optimizer](https://www.postgresql.org/docs/18/planner-overview.html)、
  [Chapter 55. How the Planner Uses Statistics](https://www.postgresql.org/docs/18/planner-stats.html)、
  [Chapter 54. Query Planning](https://www.postgresql.org/docs/18/runtime-config-query.html)
- 源码树：REL_18_7（`/work/ai/cwork/postgres-rel18_7`）
- 扩展统计对象：[CREATE STATISTICS](https://www.postgresql.org/docs/18/sql-createstatistics.html)
- 官方文档里的优化器章节不是源码的替代品——它给的是**行为契约**，
  想知道「为什么选了它」，得回到 `costsize.c` 里看那笔账。
