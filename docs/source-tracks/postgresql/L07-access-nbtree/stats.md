---
description: "PostgreSQL 优化器统计信息深挖：ANALYZE 的两阶段采样与 Vitter 蓄水池算法、pg_statistic 里 MCV/直方图/相关性三类统计槽怎么算出来、规划器怎么消费，以及采样偏差与 n_distinct 高估这些坑。"
---

# PostgreSQL 统计信息：采样、统计槽与规划器

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 扩写：结合 PostgreSQL 18（`REL_18_7`）源码，拆开 `ANALYZE` 的采样与统计量计算链路 | 2026-12-06 |

PostgreSQL 里「统计信息」其实是两套东西：一套是给运维看的累积式统计（`pg_stat_activity`、`pg_stat_database` 这类视图），另一套是给优化器看的优化器统计信息（`pg_statistic` 里的 MCV 列表、直方图、相关性）。

这篇文章以第二套为主线：从 `ANALYZE` 的调用链出发，看样本怎么抽、统计量怎么算、怎么写进 `pg_statistic`，再回到规划器看它怎么用。全文针对 PostgreSQL 18（源码 `REL_18_7`，commit `f5c41f6`），文中每个 `path:line` 都能在 `~/cwork/postgres` 当场核到。

## 一、先分清两套统计信息

### 1.1 累积式统计：运维视角

这一套回答「数据库过去发生了什么」，是累计计数器。它由 `src/backend/utils/activity/pgstat.c` 维护在共享内存里，进程退出时由 checkpointer 落盘成 `pg_stat/pgstat.stat`，文件名常量定义在 `src/include/pgstat.h:PGSTAT_STAT_PERMANENT_FILENAME`。

> 原文写的是 `stats_temp_directory`，PG 18 里其实已经没有这个参数了。REL_14_0 的 `src/backend/utils/misc/guc.c` 里还能找到它，REL_15_0 起源码里已经没有了（只在 `release-15.sgml` 的发布说明里提到它的移除）—— 统计 collector 进程被取消后，统计量改成共享内存里的累积式结构，这个 GUC 就没必要留着了。

```text
设置存储临时统计数据的目录。这可以是一个相对于数据目录的路径或一个绝对路径。默认值是pg_stat_tmp。在一个基于 RAM 的文件系统上指明这个参数将降低物理 I/O 需求，并且提高性能。这个参数只能在postgresql.conf文件中或在服务器命令行上设置。
对超大容量数据库很有用；stats 临时目录可以设置为 RAMdisk 或其他高速资源（以可能丢失一些统计信息为代价），因为该文件每秒更新数百次。
```

上面这段是 PG 14 及以前的描述，留在这里做对照：它的前提是「有个后台进程不停往磁盘写统计文件」，而 PG 18 已经没有这个文件了。

### 1.2 优化器统计信息：本文重点

这一套叫 planner statistics，落在 `pg_statistic` 系统表里，一行对应 `(表 OID, 列号, 是否继承)` 三元组。它的直接消费者是选择性估算函数，也就是 `EXPLAIN` 里那些「预计行数」的来源。

本文的适用边界说清楚：只覆盖 PG 18 的**列级**统计信息；表级行数（`pg_class.reltuples`）由 VACUUM 维护，不在 `ANALYZE` 的职责内；多列统计信息（extended statistics）只在最后提一下。

## 二、ANALYZE 的调用链

`VACUUM` 和 `ANALYZE` 共用同一套命令框架。`src/backend/commands/vacuum.c` 里根据 `params->options` 决定要不要调 `analyze_rel()`：

```c
// src/backend/commands/vacuum.c:654-667
			{
				/*
				 * If using separate xacts, start one for analyze. Otherwise,
				 * we can use the outer transaction.
				 */
				if (use_own_xacts)
				{
					StartTransactionCommand();
					/* functions in indexes may want a snapshot set */
					PushActiveSnapshot(GetTransactionSnapshot());
				}

				analyze_rel(vrel->oid, vrel->relation, params,
							vrel->va_cols, in_outer_xact, bstrategy);
```

注意 `analyze_rel()` 传的是 `vrel->oid`，真正的表名解析在更早的阶段完成了。`analyze_rel()` 本身定义在 `src/backend/commands/analyze.c:analyze_rel`，它做三件事：按 `relkind` 决定采样函数、处理继承树、逐列计算统计量。

普通表和物化视图走内置的 `acquire_sample_rows()`（`src/backend/commands/analyze.c:acquire_sample_rows`）；分区表本身没有行，只递归处理子表；外表的采样函数由 FDW 插件提供。

真正干活的是 `do_analyze_rel()`。它的骨架是：

1. 逐列准备 `VacAttrStats`（`examine_attribute()`，读 `pg_attribute.attstattarget`）；
2. 按最「贪心」的列决定要采多少行（`targrows`）；
3. 采样（`acquirefunc`）；
4. 逐列调 `stats->compute_stats()` 钩子算统计量（`src/backend/commands/analyze.c:do_analyze_rel`）；
5. 写回 `pg_statistic`（`update_attstats()`）；
6. 建扩展统计对象（`BuildRelationExtStatistics()`，`src/backend/statistics/extended_stats.c:BuildRelationExtStatistics`）。

## 三、采样：两阶段 + Vitter 蓄水池

`acquire_sample_rows()` 定义在 `src/backend/commands/analyze.c:acquire_sample_rows`。它是两阶段的：

- 阶段一：随机挑若干**数据块**。用 `BlockSampler_Init()` 做块采样，块数上限就是 `targrows`。
- 阶段二：扫这些块，用 Jeff Vitter 的蓄水池算法（Algorithm R）从块里的行里再抽 `targrows` 行。

```c
// src/backend/commands/analyze.c:1226-1235
	/* Prepare for sampling block numbers */
	randseed = pg_prng_uint32(&pg_global_prng_state);
	nblocks = BlockSampler_Init(&bs, totalblocks, targrows, randseed);

	/* Report sampling block numbers */
	pgstat_progress_update_param(PROGRESS_ANALYZE_BLOCKS_TOTAL,
								 nblocks);

	/* Prepare for sampling rows */
	reservoir_init_selection_state(&rstate, targrows);
```

源码里那段注释把边界讲得很直白：每行进入最终样本的概率是相等的，但**不是每一种可能的样本组合概率相等**。对大表来说，样本覆盖的块数往往偏少 —— 这就是采样偏差的来源，属于已知且被接受的折中。

两个阶段是同时跑的：块采样器吐出块号，扫描器立刻读该块，行一到就喂给蓄水池。蓄水池满了以后，靠 `reservoir_get_next_S()` 算出「还要跳过多少行」，命中的行随机替换掉池子里的一行。

样本行是**按物理位置排序**返回的 —— 这一点后面算相关性时要用。

## 四、采样量 targrows 是怎么定的

`targrows` 取所有可分析列 `minrows` 的最大值，还要满足扩展统计对象的要求：

```c
// src/backend/commands/analyze.c:496-511
	targrows = 100;
	for (i = 0; i < attr_cnt; i++)
	{
		if (targrows < vacattrstats[i]->minrows)
			targrows = vacattrstats[i]->minrows;
	}
	for (ind = 0; ind < nindexes; ind++)
	{
		AnlIndexData *thisdata = &indexdata[ind];

		for (i = 0; i < thisdata->attr_cnt; i++)
		{
			if (targrows < thisdata->vacattrstats[i]->minrows)
				targrows = thisdata->vacattrstats[i]->minrows;
		}
	}
```

下限是 100，注释说明了原因：给 Vitter 算法留余量，避免溢出。

`minrows` 从哪来？在 `std_typanalyze()` 里，取决于列类型有没有 `<` 和 `=` 两个默认操作符：

```c
// src/backend/commands/analyze.c:1916-1919
	if (OidIsValid(eqopr) && OidIsValid(ltopr))
	{
		/* Seems to be a scalar datatype */
		stats->compute_stats = compute_scalar_stats;
```

有 `=` 和 `<` 就走 `compute_scalar_stats()`（标量直方图），只有 `=` 就走 `compute_distinct_stats()`。

两个都没有就只能走 `compute_trivial_stats()`，它只算空值率和平均宽度。三条路的 `minrows` 都是 `300 * attstattarget`（`src/backend/commands/analyze.c:compute_trivial_stats`）。

`src/backend/commands/analyze.c:do_analyze_rel` 这个系数来自 Chaudhuri/Motwani/Narasayya 那篇论文的推论，源码注释里直接抄了公式：取 f = 0.5、γ = 0.01、n = 10⁶ 时 `r = 305.82 * k`。

因为有对数项，样本量对表大小的依赖很弱 —— 10¹² 行的表用 300 倍的样本量，桶宽误差仍能控制在 0.66 以内（置信度 0.99）。

`attstattarget` 有两个来源：列级 `pg_attribute.attstattarget`，以及全局默认 `default_statistics_target`。

`ALTER TABLE ... ALTER COLUMN ... SET STATISTICS` 改的就是列级那个值，`ATExecSetStatistics()` 在 `src/backend/commands/tablecmds.c:ATExecSetStatistics`。

全局默认在 `src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`，默认 100，见 `src/backend/utils/misc/postgresql.conf.sample`。

列级值是 `-1` 表示「用全局默认」，`src/backend/utils/misc/postgresql.conf.sample` 表示「这一列不要统计」（`examine_attribute()` 直接返回 NULL 跳过这列），正数才生效。

## 五、pg_statistic 里到底存了什么

统计槽的种类由 `src/include/catalog/pg_statistic.h` 里的 `STATISTIC_KIND_*` 常量定义：

| stakind | 常量 | 含义 | 落在哪个数组 |
| --- | --- | --- | --- |
| 1 | `STATISTIC_KIND_MCV` | 最常见值列表（含出现频率） | `stavalues` + `stanumbers` |
| 2 | `STATISTIC_KIND_HISTOGRAM` | 等频直方图的边界值 | `stavalues` |
| 3 | `STATISTIC_KIND_CORRELATION` | 物理顺序与值顺序的相关系数 | `stanumbers` |
| 4 | `STATISTIC_KIND_MCELEM` | 最常见元素（数组、tsvector） | `stavalues` + `stanumbers` |
| 5 | `STATISTIC_KIND_DECHIST` | 每行去重元素个数的直方图 | `stanumbers` |
| 6 | `STATISTIC_KIND_RANGE_LENGTH_HISTOGRAM` | 区间长度直方图 | `stavalues` |
| 7 | `STATISTIC_KIND_BOUNDS_HISTOGRAM` | 区间上下界直方图 | `stavalues` |

其中 MCV 与直方图是标量列的主力。直方图槽的注释里藏着一个容易被忽略的细节：

```c
// src/include/catalog/pg_statistic.h:192-210
/*
 * A "histogram" slot describes the distribution of scalar data.  staop is
 * the OID of the "<" operator that describes the sort ordering, and stacoll
 * is the relevant collation.  (In theory more than one histogram could appear,
 * if a datatype has more than one useful sort operator or we care about more
 * than one collation.  Currently the collation will always be that of the
 * underlying column.)  stavalues contains M (>=2) non-null values that
 * divide the non-null column data values into M-1 bins of approximately equal
 * population.  The first stavalues item is the MIN and the last is the MAX.
 * stanumbers is not used and should be NULL.  IMPORTANT POINT: if an MCV
 * slot is also provided, then the histogram describes the data distribution
 * *after removing the values listed in MCV* (thus, it's a "compressed
 * histogram" in the technical parlance).  This allows a more accurate
 * representation of the distribution of a column with some very-common
 * values.  In a column with only a few distinct values, it's possible that
 * the MCV list describes the entire data population; in this case the
 * histogram reduces to empty and should be omitted.
 */
#define STATISTIC_KIND_HISTOGRAM  2
```

也就是说，如果同时有 MCV 槽，直方图描述的是**扣掉 MCV 之后**的分布（压缩直方图）。所以看到「直方图边界和实际数据的 min/max 对不上」，先确认 MCV 里是不是有更常见的值。

`update_attstats()`（`src/backend/commands/analyze.c:update_attstats`）负责把这些结构拼成 `pg_statistic` 的一行：

```c
// src/backend/commands/analyze.c:1686-1700
			nulls[i] = false;
			replaces[i] = true;
		}

		values[Anum_pg_statistic_starelid - 1] = ObjectIdGetDatum(relid);
		values[Anum_pg_statistic_staattnum - 1] = Int16GetDatum(stats->tupattnum);
		values[Anum_pg_statistic_stainherit - 1] = BoolGetDatum(inh);
		values[Anum_pg_statistic_stanullfrac - 1] = Float4GetDatum(stats->stanullfrac);
		values[Anum_pg_statistic_stawidth - 1] = Int32GetDatum(stats->stawidth);
		values[Anum_pg_statistic_stadistinct - 1] = Float4GetDatum(stats->stadistinct);
		i = Anum_pg_statistic_stakind1 - 1;
		for (k = 0; k < STATISTIC_NUM_SLOTS; k++)
		{
			values[i++] = Int16GetDatum(stats->stakind[k]); /* stakindN */
		}
```

`stakind1..5`、`staop1..5` 这些是定长数组，`pg_statistic` 一共只有 5 个槽位（`STATISTIC_NUM_SLOTS`）。这意味着一次 ANALYZE 最多填 5 类统计 —— 数组列同时要放 MCV、MCELEM、DECHIST 就得挤。

## 六、compute_scalar_stats：MCV、直方图、相关性

`compute_scalar_stats()` 在 `src/backend/commands/analyze.c:compute_scalar_stats`，是整个统计计算的核心。它先把样本里的值取出来排序，然后用同一份排序结果产出三种统计量：

- **MCV**：从高频值往低频排，`stanumbers` 存频率（占样本总行数的比例）。去重后样本里每个值只出现一次的话，这列不会有 MCV 槽。
- **直方图**：取排序后等距的 `attstattarget` 个点作为桶边界。源码里用增量法算下标，避免 `attstattarget` 很大时整数溢出。
- **相关性**：物理位置顺序与值顺序的皮尔逊相关系数，范围 −1 到 +1。

相关性那段代码值得单独看，因为它是「索引扫描 vs 顺序扫描」行数估算的输入：

```c
// src/backend/commands/analyze.c:2874-2888
			corr_xsum = ((double) (values_cnt - 1)) *
				((double) values_cnt) / 2.0;
			corr_x2sum = ((double) (values_cnt - 1)) *
				((double) values_cnt) * (double) (2 * values_cnt - 1) / 6.0;

			/* And the correlation coefficient reduces to */
			corrs[0] = (values_cnt * corr_xysum - corr_xsum * corr_xsum) /
				(values_cnt * corr_x2sum - corr_xsum * corr_xsum);

			stats->stakind[slot_idx] = STATISTIC_KIND_CORRELATION;
			stats->staop[slot_idx] = mystats->ltopr;
			stats->stacoll[slot_idx] = stats->attrcollid;
			stats->stanumbers[slot_idx] = corrs;
			stats->numnumbers[slot_idx] = 1;
			slot_idx++;
```

相关系数接近 +1 说明列的物理顺序和值顺序一致（典型的「按插入顺序递增的自增主键」），规划器据此认为索引扫描会按顺序返回行，从而愿意选更便宜的索引扫描。

## 七、n_distinct 是怎么估的

`stadistinct`（`pg_stats.n_distinct`）表示不同值的个数，正数是估计值，负数是「比例」语义（`-1` 表示近似唯一）。`compute_scalar_stats()` 里用了 IBM Research Report RJ 10025 的 Duj1 估计量：

```c
// src/backend/commands/analyze.c:2264-2282
			int			f1 = nonnull_cnt - summultiple;
			int			d = f1 + nmultiple;
			double		n = samplerows - null_cnt;
			double		N = totalrows * (1.0 - stats->stanullfrac);
			double		stadistinct;

			/* N == 0 shouldn't happen, but just in case ... */
			if (N > 0)
				stadistinct = (n * d) / ((n - f1) + f1 * n / N);
			else
				stadistinct = 0;

			/* Clamp to sane range in case of roundoff error */
			if (stadistinct < d)
				stadistinct = d;
			if (stadistinct > N)
				stadistinct = N;
			/* And round to integer */
			stats->stadistinct = floor(stadistinct + 0.5);
```

源码注释自己就承认了（XXX 这 usually 会造成 ndistinct 的严重高估）。原因在于：估计量假设「只出现一次的值个数 f1」能代表全体未见过的值。当表很大而样本相对很小时，`f1` 会被采样噪声放大，于是 `stadistinct` 被推到接近 `N`（全表行数）。

还有两个特例分支：样本里没有任何重复值时，直接判定这列近似唯一（`-1 * (1 - null_frac)`）；样本里每个值都出现多次、且没被 MCV 列表截断时，直接取 MCV 列表长度（典型场景是 boolean、enum 这类小值域列）。

## 八、规划器怎么消费这些统计

统计信息最终是通过 `pg_statistic` 的系统缓存被选择性估算函数取走的。`src/backend/utils/adt/selfuncs.c:examine_simple_variable` 处的代码就是入口：

```c
// src/backend/utils/adt/selfuncs.c:5744-5754
	else if (rte->rtekind == RTE_RELATION)
	{
		/*
		 * Plain table or parent of an inheritance appendrel, so look up the
		 * column in pg_statistic
		 */
		vardata->statsTuple = SearchSysCache3(STATRELATTINH,
											  ObjectIdGetDatum(rte->relid),
											  Int16GetDatum(var->varattno),
											  BoolGetDatum(rte->inh));
		vardata->freefunc = ReleaseSysCache;
```

取到的元组交给 `get_attstatsslot()`（`src/backend/utils/cache/lsyscache.c:get_attstatsslot`）解析成 `AttStatsSlot`，里面按 `stakind` 分门别类装好 MCV 列表、直方图边界和相关系数。选择性函数（比如 `scalarineqsel`、`eqsel`）再按需要挑用。

粗略的对应关系是：等值条件查 MCV，范围条件查直方图，代价估算查相关性，group by 的行数估算查 `stadistinct`。

## 九、怎么观察、怎么验证

### 9.1 看统计信息本身

```sql
SELECT schemaname, tablename, attname, null_frac, avg_width,
       n_distinct, most_common_vals, most_common_freqs,
       histogram_bounds, correlation
FROM pg_stats
WHERE tablename = 'orders'
ORDER BY attname;
```

`pg_stats` 是 `pg_statistic` 的友好视图，定义在 `src/backend/catalog/system_views.sql`。它把 `stakind1..5` 逐个 `CASE` 展开成人能读的列。

要直接看原始槽位：

```sql
SELECT starelid::regclass, staattnum, stainherit,
       stakind1, stakind2, stakind3, staop1, staop2, staop3
FROM pg_statistic
WHERE starelid = 'orders'::regclass;
```

### 9.2 看 ANALYZE 跑到哪一步了

```sql
SELECT pid, relid::regclass, phase, sample_blks_total, sample_blks_scanned
FROM pg_stat_progress_analyze;
```

视图定义在 `src/backend/catalog/system_views.sql`，`phase` 的取值依次是 `initializing` / `acquiring sample rows` / `computing statistics` / `computing extended statistics` / `finalizing analyze`。

### 9.3 验证统计是否够用

```sql
ALTER TABLE orders ALTER COLUMN status SET STATISTICS 1000;
ANALYZE orders;
EXPLAIN (ANALYZE, BUFFERS) SELECT * FROM orders WHERE status = 'paid';
```

对比改之前后的 `rows=` 估算值。如果估算与实际差一个数量级，先看 `pg_stats` 里的 `most_common_vals` 和 `correlation` 是否符合预期。

### 9.4 校验统计的新鲜度

```sql
SELECT relname, n_live_tup, n_mod_since_analyze
FROM pg_stat_user_tables
WHERE n_mod_since_analyze > 0.5 * n_live_tup;
```

`n_mod_since_analyze` 相对 `n_live_tup` 偏大，说明统计已经明显过期，此时优化器是在拿旧分布做估算。

## 十、取舍：把 statistics target 调大值不值

调大 `attstattarget` 的代价写在源码的论文注释里：样本量 `r = 300 * k`，所以 target 从 100 调到 1000，采样行数从 3 万涨到 30 万，ANALYZE 的耗时和 IO 都会明显上升。

| 方案 | 采样行数 | 直方图桶数 | 适用场景 |
| --- | --- | --- | --- |
| 默认（target 100） | ≈ 30000 | 100 | 大多数表，够用 |
| 调高（target 1000） | ≈ 300000 | 1000 | 数据倾斜严重、范围条件估偏 |
| 精确统计 | 全表 | 精确 | 小表，或必须精确的场景 |

替代方案是**扩展统计对象**：多列之间的相关性（dependencies）、多列 MCV、ndistinct 联合估算，都在 `src/backend/statistics/` 下实现。对「两个列一起过滤」的场景，创建 `CREATE STATISTICS` 通常比把 target 调高更划算，因为它是定向补信息，而不是全局加大采样量。

```sql
CREATE STATISTICS orders_status_region (dependencies, ndistinct)
ON status, region FROM orders;
ANALYZE orders;
```

## 十一、坑清单

1. **统计信息过期**：写多读少的表，`ANALYZE` 靠 autovacuum 触发，阈值是 `autovacuum_analyze_scale_factor`（默认 0.1）乘以行数加上 `autovacuum_analyze_threshold`（默认 50）。批量导入后手动 `ANALYZE` 一次是必要的。
2. **采样偏差**：源码注释明说样本覆盖的块数偏少。物理上分片存放的数据（比如按时间归档的老数据堆在一段连续块里）会让样本更偏。
3. **相关性失真**：CLUSTER 之后物理顺序变了，但统计信息没更新，相关系数还是老的，`EXPLAIN` 会给出过时的代价估算。`CLUSTER` 之后要重新 `ANALYZE`。
4. **`n_distinct` 高估**：见第七节，源码自己标了 XXX。列选择性估偏时别只盯着 histogram，先看 `n_distinct` 是不是离谱。
5. **`ATTRIBUTES` 类型不对称**：数组列会额外产出 MCELEM 和 DECHIST 槽（`src/backend/utils/adt/array_typanalyze.c:array_typanalyze`），而 `pg_statistic` 只有 5 个槽位，类型特殊的列容易把槽位占满。
6. **直方图是压缩过的**：有 MCV 槽时直方图不含 MCV 的值，对比数据 min/max 时别误判成统计错了。
7. **虚拟生成列不参与统计**：`examine_attribute()` 里 `ATTRIBUTE_GENERATED_VIRTUAL` 的列直接跳过。

## 小结

`ANALYZE` 的工作方式是「抽样 → 用可插拔的 `compute_stats` 钩子算统计量 → 写进 `pg_statistic`」。抽样本身是无偏的，但组合概率不均匀；统计量的数学部分（直方图、相关性、Duj1 估计量）都建立在这个样本上。

`pg_statistic` 只有 5 个槽位，MCV 和直方图共享同一批数据；规划器通过 `get_attstatsslot()` 拿到这些结构做选择性估算。于是所有「估算行数不准」的问题，最后都能追到两个源头：样本不够新，或者样本本身有偏。

## 附：监控视图与 pg_stat_statements 速查（原文保留）

下面是原文整理的运维向速查清单，保留在这里并订正了 PG 18 里已经变化的地方。

**1. 累积式统计的落盘目录**

> 原文写的是 `stats_temp_directory`，PG 18 里其实已经没有这个参数了（理由见 1.1 节）。

**2. 每连接 / 每进程一行的视图**

```
1.pg_stat_activity 每个服务进程一行,显示与那个进程的当前活动相关的信息，例如状态和当前状态和查询
2.pg_stat_replication 每一个WAL发送进程一行，显示有关到该发送进程连接的后备务器的复制的统计信息
3.pg_stat_wal_receiver 只有一行，显示来自WAL接收器所连接服务器的有关该接收器的统计信息
4.pg_stat_subscription 每个订阅至少一行，显示有关该订阅的工作者的信息
5. pg_stat_ssl 每个连接（常规的或者复制）一行，显示在这个连接上使用的ssl的信息
6.pg_stat_gssapi 每个连接（常规的或者复制）一行，显示关于gassapi加密或者验证的信息
7. pg_stat_progress_create_index 每个后台运行create index或reindex的后端都有一行，显示当前进度
8. pg_stat_progress_vacuum 每个后台运行VACUUM的后端（或者autovacuum工作进程）一行，显示当前进度
9. pg_stat_progress_cluster 每个后台运行CLUSTER或VACUUM FULL的后端一行，显示当前进度
```

（订正：原文写的是 `pg_stat_subscripition`，PG 18 里视图名是 `pg_stat_subscription`，见 `src/backend/catalog/system_views.sql`。）

**3. 库级 / 对象级累计视图**

```
1.pg_stat_archiver 只有一行．显示有关WAL归柽进程活动的统计信息
2. pg_stat_bgwriter 只有一行，显示有关后台写进程的活动的统计信息
3. pg_stat_checkpointer 只有一行，显示有关检查点进程的活动的统计信息
4. pg_stat_database 每个数据库一行，显示数据库范围的统计信息
5. pg_stat_database_conflicts 每个数据库一行：由于与后备服务器的复过程发生冲突而被取消的查询
6. pg_stat_all_tables 当前数据库中每个表一行，显示有关访问指定表的统计信息
7.pg_stat_xact_all_tables 计数动作只在当前事务内发生（还没有被包括在pg_stat_all_tables 和相关视图
   中）
8. pg_stat_all_indexes 当前数据库中的每个索引一行，显示与访问指定索引有关的统计信息
9. pg_statio_all_tables 当前数据岸中的每个表一行，显示有关在指定表上I/O的统计信息
10. pg_statio_all_indexes  当前数据库中的每个索引一行，显示与指定索引上的I/O有关的统计信息
11. pg_statio_all_sequences 当前数据岸中的每个列一行，显示与指定序列上的I/O有关的统计信息
12. pg_stat_user_functions 一个被跟踪的函数一行，显示与执行该函数有关的统计信息
```

（订正：原文写的是 `pg_stat_bgwritter`、`pg_statio_all_seauence`、`pg_stat_user_function`，PG 18 里分别是 `pg_stat_bgwriter`、`pg_statio_all_sequences`、`pg_stat_user_functions`。另外 PG 17 起多了一个 `pg_stat_checkpointer`。）

**4. pg_stat_statements**

```
pg_stat_statements.save = on
2. 查询
select queryid, substr(query,0,30) as query, parses, plans, calls, round(total_plan_time + total_exec_time) as times,rows from pg_stat_statements order by times desc;
3.清理
pg_stat_statements_reset
```

**5. 历史视角 vs 实时视角**

```
1. 通过pg_stat_database可以大概了解数据库的历史情况;pg_stat_statements模块提供一种跟踪执行统计服务器执行的所有SQL语句的手;
2. pg_stat_database更多的是关注历史数据，即过去的数据库状态；而pg_stat_statements关注的是实时数据，即数据库执行过程中的实时统计数据。
```

**6. pg_stat_activity**

```
1.可以通过pg_stat_activity查看正在执行的SQL；
2.属于实时统计信息；
3.使用PgBackendStatus数组存储
```

（PG 18 里 `PgBackendStatus` 定义在 `src/include/utils/backend_status.h:PgBackendStatus`，每个活跃后端在共享内存里占一份。）

**7. 开启 pg_stat_statements**

```
1.修改数据库配置，打开pg_stat_statements,重启数据库
shared_preload_libraries = 'pg_stat_statements'
pg_stat_statements.track_utility = on
pg_stat_statements.track = 'top'
pg_stat_statements.max = 5000
pg_stat_statements.save = on
2. 创建pg_stat_statements扩展
CREATE EXTENSION pg_stat_statements;
3.在数据库shell中根据相关条件查询pg_stat_statements视图，获取执行次数和执行时间
```

（订正：原文写的是 `shared_preload_libraries = 'liboracle_parser, pg_stats_statements'`，PG 18 里模块名是 `pg_stat_statements`。）

这些参数由 `pg_stat_statements.c:pg_stat_statements` 附近的 `DefineCustom*Variable` 注册，必须通过 `shared_preload_libraries` 加载，否则会报 `pg_stat_statements must be loaded via "shared_preload_libraries"`。

**8. 查资料的方法**

```
1.无；
2.寻求帮助的方法有：
 a. 求助公司相关模块的同事；
 b. 上网查阅资料，包括pg官网；
 c.阅读数据库手册；
 d.阅读开发者文档和源码
```
