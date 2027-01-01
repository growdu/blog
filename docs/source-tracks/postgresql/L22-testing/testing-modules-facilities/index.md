---
description: "src/test/modules 里约 48 个测试自用扩展的用途地图：注入与干预、行为模拟与替身、数据结构单元测试、工具面测试、新机制演练场五类，并以 injection_points 为例拆注入设施的生命周期与真实用例。"
tldr: "test modules 不是第五种测试引擎，是前三套引擎消费的设施。约 48 个扩展按用途分五类：注入干预（injection_points）、替身模拟（test_custom_rmgrs、worker_spi）、内部数据结构单元测试（test_rbtree 一族）、工具面测试（test_pg_dump）、新机制演练场（test_aio）。要够到内核的异常路径，先找现成挂载点。"
difficulty: 3
---

# test modules：测试自用的内核设施

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。`src/test/modules` 的用途地图：按「测试要什么」分五类盘点代表性扩展，深挖 injection_points 的生命周期（attach/run/wakeup/detach）与它在 recovery 套件里的真实用例，附「自己的测试要不要动 modules」的判断口径。PostgreSQL 18（REL_18_7）为基准，行号锚点核于本机源码树。（2026-12-22 改稿：开头换成「一个扩展怎么被装起来」，从 Makefile 与 SQL 面两段逐字源码切入；补五类设施的对照表与一张注入点生命周期图；结尾改成「该动 / 不该动 modules」的判断清单，删去开头那两段模板件） | 2026-12-22 |
| growdu | 2026-12-23 重写至深稿基准：开头改为「故意失败的测试」反直觉切入（GIN 不完整分裂的注入用例）；46 个子目录按自带测试形态计数并落成五类盘点表（含 src/test/perl 共享设施与条件编译挂载关系）；injection_points 注入链挖到源码级——SQL 面、动作字典、登记、触发查表、wait/wakeup 条件变量循环、set_local 退出清理逐段对上原文，附内核挂载点与测试 attach 的配对表；新增 4 张 mermaid 与 19 个源码块 | 2026-12-23 |

> 本文要拆掉一个误解：「test modules 是第五种测试引擎」。它不是引擎，是前三套引擎用的设施。前三篇各拆一套引擎，这一篇讲它们够不到的那一层——内核内部那些正常流程永远走不到的路径，怎么被测试够到。

## 故意失败的测试

先看一段树里的测试。GIN 索引的页分裂裂到一半进程死了，会留下「不完整分裂」的状态——生产环境里只有崩溃才造得出来，正常流程永远走不到。`src/test/modules/gin` 的用例要测的正是这个状态，它的造法是让内核自己失败：

```sql
# src/test/modules/gin/sql/gin_incomplete_splits.sql:117-123
SELECT injection_points_attach('gin-leave-leaf-split-incomplete', 'error');
select insert_until_fail(:next_i) as next_i
\gset
SELECT injection_points_detach('gin-leave-leaf-split-incomplete');

-- Verify that a scan works even though there's an incomplete split
select verify(:next_i);
```

第一行给内核的一个具名位置登记动作：走到那里就报错。第二行往索引里插数据，插到页分裂那一刻，内核在登记的位置当场报错——崩溃被一行 SQL 替代了。

detach 之后的 verify 把索引扫一遍：不完整分裂还在，扫描照常工作。再插几行，分裂补完，再扫。崩溃恢复路径完整走了一遍，全程没有真的崩溃。

这就是本文的反直觉结论：内核里正常流程走不到的路径，测试不是绕开它，是自己给自己开后门——把失败做成一行 SQL 的输入，位置、时机、动作全是参数。

这些门不是散落的补丁。REL_18_7 的 `src/backend` 里躺着 51 个不重名的挂载点、56 处调用行：43 处是「到点执行登记动作」的触发点，6 处是「内核问一句有没有人挂、据此改写自己行为」的查询点，其余 7 处是临界区专用的 LOAD/CACHED 变体。编译开关不开时，它们全部退化为空宏，零运行成本。

本文先盘点 46 个子目录的全景，再把 injection_points 这扇门从 SQL 面到内核触发链挖到源码级。

## 46 个子目录，先数清楚

`src/test/modules` 下有 46 个扩展子目录（`ls -d src/test/modules/*/` 的数；连 Makefile、meson.build 与 README 一共 49 个条目）。

它们不会出现在任何生产库里：`src/test/modules/README` 明说这些扩展不适合「真干活」，`src/test/modules/README` 还提醒顶层 `make installcheck-world` 不递归进这个目录。

它们与三套引擎的关系，`src/test/modules/README` 一句话点破：「Most extensions have their own pg_regress tests or isolationtester specs. Some are also used by tests elsewhere in the tree.」

大部分扩展自己带 regress 用例或 isolation 剧本，另一些被全树其他测试消费。按目录数一遍（REL_18_7 实测）：34 个带 `expected/`（regress 用例），3 个带 `specs/`（isolation 剧本），18 个带 `t/`（TAP 脚本）。

brin 与 injection_points 三样全带，另有 5 个带两样（commit_ts、delay_execution、test_extensions、test_pg_dump、test_slru），剩下 39 个只带一样。

所以「modules 是第五种测试引擎」立不住：扩展只是代码，被哪套引擎消费取决于测试怎么写。test_predtest 有 `sql/` 与 `expected/`，一副 regress 的形状；worker_spi 与 test_custom_rmgrs 各带 `t/`，是 TAP 套件；injection_points 三样全带。同一份代码三种吃法，引擎不变。

```mermaid
flowchart TB
    subgraph ENG["三套测试引擎（前三篇）"]
        RG["pg_regress"]
        IS["isolationtester"]
        TP["TAP + PostgreSQL::Test"]
    end
    subgraph MODS["src/test/modules 的 46 个子目录"]
        INJ["注入与干预 ×2"]
        SUB["替身与模拟 ×11"]
        DS["内部数据结构 ×12"]
        TOOL["工具与接口面 ×8"]
        NEW["新机制演练场 ×10"]
        IDX["索引回归件 ×3"]
    end
    PERL["src/test/perl 共享设施：8 个 .pm、6865 行"]
    K["内核：具名挂载点 · 钩子 · 内部 C API"]

    RG -- "34 个子目录带 expected/" --> MODS
    IS -- "3 个子目录带 specs/" --> MODS
    TP -- "18 个子目录带 t/" --> MODS
    TP --> PERL
    MODS --> K
```

设施层自己不跑测试：它给三套引擎提供位置、替身与入口，最终都落在内核上。`src/test/perl` 那一格是 TAP 侧的地基——不在 modules 里，但被 modules 的 TAP 用例照常调用。

## 五类设施，一张盘点表

盘点从实际子目录出发，46 个一个不落：

| 类别 | 个数 | 成员 | 它替测试解决了什么 |
| --- | --- | --- | --- |
| 注入与干预 | 2 | `injection_points`、`delay_execution` | 让内核在指定的行、指定的时机、按指定的方式失败或暂停 |
| 替身与模拟 | 11 | `test_custom_rmgrs`、`worker_spi`、`test_oat_hooks`、`test_rls_hooks`、`test_copy_callbacks`、`oauth_validator`、`dummy_index_am`、`dummy_seclabel`、`ssl_passphrase_callback`、`ldap_password_func`、`plsample` | 测试要一个按剧本行动的假想角色：自定义 WAL 资源管理器、后台进程、对象访问钩子、认证与标签提供者 |
| 内部数据结构 | 12 | `test_rbtree`、`test_radixtree`、`test_integerset`、`test_tidstore`、`test_lfind`、`test_bloomfilter`、`test_ginpostinglist`、`test_dsa`、`test_slru`、`test_shm_mq`、`typcache`、`test_predtest` | 绕过 SQL 层直接戳内部 C API |
| 工具与接口面 | 8 | `test_pg_dump`、`libpq_pipeline`、`test_extensions`、`test_escape`、`test_json_parser`、`test_regex`、`test_parser`、`test_ddl_deparse` | 覆盖一个组件的组合面与时序面 |
| 新机制演练场 | 10 | `test_aio`、`test_dsm_registry`、`test_custom_types`、`xid_wraparound`、`test_misc`、`test_cloexec`、`test_resowner`、`unsafe_tests`、`commit_ts`、`brin` | 新机制从第一天起就有测试跟着长 |
| 索引回归件 | 3 | `gin`、`hash`、`spgist_name_ops` | 索引子系统自带的回归件；gin 与 hash 靠注入点制造「不完整分裂」 |
| 共享设施 | 8 个 .pm | `src/test/perl` 的 Cluster、Utils、BackgroundPsql、RecursiveCopy、SimpleTee、AdjustDump、AdjustUpgrade、Kerberos | 不在 modules 里，是 TAP 侧被全树共享的地基 |

替身类的代表是 `test_custom_rmgrs`：它往内核注册一个自定义 WAL 资源管理器，ID 用实验位 RM_EXPERIMENTAL_ID（`src/test/modules/test_custom_rmgrs/test_custom_rmgrs.c:RM_TESTCUSTOMRMGRS_ID`），名字定在 `TESTCUSTOMRMGRS_NAME`。注册本身三行写完：

```c
/* src/test/modules/test_custom_rmgrs/test_custom_rmgrs.c:55-73 */
static const RmgrData testcustomrmgrs_rmgr = {
	.rm_name = TESTCUSTOMRMGRS_NAME,
	.rm_redo = testcustomrmgrs_redo,
	.rm_desc = testcustomrmgrs_desc,
	.rm_identify = testcustomrmgrs_identify
};

/*
 * Module load callback
 */
void
_PG_init(void)
{
	/*
	 * In order to create our own custom resource manager, we have to be
	 * loaded via shared_preload_libraries. Otherwise, registration will fail.
	 */
	RegisterCustomRmgr(RM_TESTCUSTOMRMGRS_ID, &testcustomrmgrs_rmgr);
}
```

注释把前提写明：必须经 shared_preload_libraries 装载，否则注册失败。要写自己的替身，这个文件就是最小清单——一个 RmgrData、一句注册、三个 redo/desc/identify 回调。

`worker_spi` 是后台进程的样板替身。worker 主循环在 `src/test/modules/worker_spi/worker_spi.c:worker_spi_main`，模块装载在 `_PG_init`，运行期注册动态后台 worker 在 `worker_spi_launch`。装几个、看它们把表里的行读走，后台进程的生死由测试全权控制。

数据结构类是最接近传统单元测试的一角。`src/test/modules/test_rbtree/test_rbtree.c:test_rb_tree` 起的 SQL 入口把红黑树的内部 API 一样样调过去：

```c
/* src/test/modules/test_rbtree/test_rbtree.c:503-516 */
test_rb_tree(PG_FUNCTION_ARGS)
{
	int			size = PG_GETARG_INT32(0);

	if (size <= 0 || size > MaxAllocSize / sizeof(int))
		elog(ERROR, "invalid size for test_rb_tree: %d", size);
	testleftright(size);
	testrightleft(size);
	testfind(size);
	testfindltgt(size);
	testleftmost(size);
	testdelete(size, Max(size / 10, 1));
	PG_RETURN_VOID();
}
```

同型的入口还有 test_lfind 的 `test_lfind8`（`src/test/modules/test_lfind/test_lfind.c:test_lfind8`）与 test_integerset 的 `test_integerset`（`src/test/modules/test_integerset/test_integerset.c:test_integerset`）。

四套引擎都够不到这一层——SQL 里没有对应语句，这些函数就是内核给自己开的单元测试口。

`test_dsa` 与 `test_slru` 各守一块更底层的地：动态共享内存的分配释放（`src/test/modules/test_dsa/test_dsa.c:test_dsa_basic`）与 SLRU 页的读写（`src/test/modules/test_slru/test_slru.c:test_slru_page_write`）。

工具面类里，test_pg_dump 用大量对象组合验证 dump 出的子集对不对；libpq_pipeline 钉 libpq 的流水线消息时序，`t/` 目录驱动、`traces/` 目录存对照。这类需求在 regress 里表达不了：对象选择是组合问题，消息时序不是逐字节期望能表达的。

演练场类的用法看 test_aio：810 行的 `test_aio.c` 暴露一批制造损坏的 SQL 函数（坏块头、坏校验和都是参数），`t/001_aio.pl` 据此驱动 AIO 路径按剧本出错。xid_wraparound 带 4 个 TAP 文件，把 wraparound 边界当常规用例跑。

## 挂载关系：条件编译与 NO_INSTALLCHECK

盘点完类别，看它们怎么被装起来。拿 injection_points 的 Makefile 说事，头十几行把一个扩展的骨架交代干净：

```make
# src/test/modules/injection_points/Makefile:3-14
MODULE_big = injection_points
OBJS = \
	$(WIN32RES) \
	injection_points.o \
	injection_stats.o \
	injection_stats_fixed.o \
	regress_injection.o
EXTENSION = injection_points
DATA = injection_points--1.0.sql
PGFILEDESC = "injection_points - facility for injection points"

REGRESS = injection_points hashagg portal_bind reindex_conc vacuum
```

`MODULE_big` 给出 .so 的名字，`EXTENSION` 与 `DATA` 把 SQL 脚本挂到 `CREATE EXTENSION` 上，`REGRESS` 列出这个扩展自带的 pg_regress 用例。往下还有 isolation 与 TAP 的登记：

```make
# src/test/modules/injection_points/Makefile:22-35
ISOLATION = basic \
	    inplace \
	    reindex_concurrently_deferred \
	    reindex_concurrently_toast \
	    syscache-update-pruned \
	    $(WAIT_CLEANUP_TST) \
	    heap_lock_update \
	    on_conflict_probe_window \
	    multixact-aborted-updater

TAP_TESTS = 1

# The injection points are cluster-wide, so disable installcheck
NO_INSTALLCHECK = 1
```

同一个扩展同时带 regress 用例、isolation 剧本与 TAP 脚本——三副面孔在一个 Makefile 里登记完。`NO_INSTALLCHECK = 1` 是必须的：注入点全实例共享，不能在已装实例上乱跑。

挂载本身有条件。父 Makefile 的基础清单是 40 个子目录（`src/test/modules/Makefile:SUBDIRS`），条件追加 6 个，其中 4 个挂在注入点开关下：

```make
# src/test/modules/Makefile:50-54
ifeq ($(enable_injection_points),yes)
SUBDIRS += injection_points gin hash typcache
else
ALWAYS_SUBDIRS += injection_points gin hash typcache
endif
```

注意 gin、hash、typcache 也在这一条里——它们的回归用例靠注入点制造失败（gin 的「不完整分裂」就是开头那一段）。

剩下两个：ssl_passphrase_callback 要求 OpenSSL 构建（`src/test/modules/Makefile:SUBDIRS`），ldap_password_func 要求构建带 LDAP 且 `PG_TEST_EXTRA` 里点了名（`src/test/modules/Makefile`）。

开关从哪来？meson 侧在 `meson.build` 把 `USE_INJECTION_POINTS` 绑到选项 `injection_points` 上，autoconf 侧对应 configure 的 `--enable-injection-points`，落到 `src/Makefile.global.in` 的变量。开了它，那 4 个子目录才进测试轮换。

```mermaid
flowchart TB
    TOP["src/test/modules/Makefile"]
    TOP -->|"无条件：SUBDIRS 第 8-47 行"| BASE["40 个基础子目录"]
    TOP -->|"enable_injection_points = yes"| INJG["injection_points · gin · hash · typcache"]
    TOP -->|"with_ssl = openssl"| SSL["ssl_passphrase_callback"]
    TOP -->|"PG_TEST_EXTRA 含 ldap"| LDAP["ldap_password_func"]
    INJG --> F["injection_points 三副面孔<br/>REGRESS 5 例 + ISOLATION 9 份 + TAP 1 个"]
    F --> NIC["NO_INSTALLCHECK = 1<br/>注入点全实例共享"]
```

## 单点深挖：injection_points 的注入链

这一节把「钩子从哪来、测试怎么按下去」讲到源码级。链路有五段：SQL 面、宏、登记、触发、等待。

### SQL 面：七个生命周期函数

扩展装起来之后，测试从 SQL 侧碰它。`injection_points--1.0.sql` 一共 11 个函数：7 个生命周期函数、3 个统计函数、1 个测试助手。生命周期函数全是一个形状：

```sql
# src/test/modules/injection_points/injection_points--1.0.sql:11-25
CREATE FUNCTION injection_points_attach(IN point_name TEXT,
    IN action text)
RETURNS void
AS 'MODULE_PATHNAME', 'injection_points_attach'
LANGUAGE C STRICT PARALLEL UNSAFE;

--
-- injection_points_load()
--
-- Load an injection point already attached.
--
CREATE FUNCTION injection_points_load(IN point_name TEXT)
RETURNS void
AS 'MODULE_PATHNAME', 'injection_points_load'
LANGUAGE C STRICT PARALLEL UNSAFE;
```

| 函数 | 行号 | 干什么 |
| --- | --- | --- |
| `injection_points_attach` | `injection_points--1.0.sql:injection_points_attach` | 登记：给具名位置配动作 |
| `injection_points_load` | `injection_points--1.0.sql:injection_points_load` | 显式把挂载点装进本进程缓存 |
| `injection_points_run` | `injection_points--1.0.sql:injection_points_run` | 立刻触发一次 |
| `injection_points_cached` | `injection_points--1.0.sql:injection_points_cached` | 只从本进程缓存触发 |
| `injection_points_wakeup` | `injection_points--1.0.sql:injection_points_wakeup` | 放行一个在 wait 的会话 |
| `injection_points_set_local` | `injection_points--1.0.sql:injection_points_set_local` | 之后 attach 的点只在本进程生效 |
| `injection_points_detach` | `injection_points--1.0.sql:injection_points_detach` | 卸载 |

全是 `LANGUAGE C`，实现在同一个 .c 文件。三个函数在 `injection_points--1.0.sql:injection_points_stats_numcalls`、`injection_points_stats_drop`、`…_fixed`；`removable_cutoff`（同文件）不是注入设施，是 isolation 剧本取可见性水位的助手。

这条 SQL 面就是「测试自用的内核设施」的分界线：测试写 SQL，内核在具名位置上按登记好的动作行事。

这些函数不只被 SQL 用例消费——isolationtester 也是一等消费者。扩展自带的 9 份剧本里，basic.spec 的开头把自我定位写得很直白：

```text
# src/test/modules/injection_points/specs/basic.spec:1-14
# Basic isolation test for injection points.
#
# This checks the interactions between wakeup, wait and detach.
# Feel free to use it as a template when implementing an isolation
# test with injection points.

setup
{
	CREATE EXTENSION injection_points;
}
teardown
{
	DROP EXTENSION injection_points;
}
```

「拿去当模板」——设施与引擎关系的注脚。剧本正文用两个会话编排 wait 与 wakeup 的交错：s1 attach 并执行一个 wait 点，s2 放行与卸载，三条 permutation 钉住「先等后放」「先卸后等」「放行扑空」（`basic.spec`）。wakeup 与 detach 的竞态被隔离测试钉成确定性用例。

### 门在内核里：一个宏、三种消费

内核侧的入口是一个宏：

```c
/* src/include/utils/injection_point.h:17-27 */
#ifdef USE_INJECTION_POINTS
#define INJECTION_POINT_LOAD(name) InjectionPointLoad(name)
#define INJECTION_POINT(name, arg) InjectionPointRun(name, arg)
#define INJECTION_POINT_CACHED(name, arg) InjectionPointCached(name, arg)
#define IS_INJECTION_POINT_ATTACHED(name) IsInjectionPointAttached(name)
#else
#define INJECTION_POINT_LOAD(name) ((void) name)
#define INJECTION_POINT(name, arg) ((void) name)
#define INJECTION_POINT_CACHED(name, arg) ((void) name)
#define IS_INJECTION_POINT_ATTACHED(name) (false)
#endif
```

挂载点是写死在内核代码里的具名位置：编译期就在，运行期按名字查表。宏的四种形态对应内核消费挂载点的三种方式：

| 形态 | 处数 | 内核在做什么 |
| --- | --- | --- |
| `INJECTION_POINT(name, arg)` | 43 | 到点执行登记的动作：报错、发通知、等待 |
| `IS_INJECTION_POINT_ATTACHED(name)` | 6 | 只问「有没有人挂了」，据此改写自身行为分支 |
| `INJECTION_POINT_LOAD` / `_CACHED` | 2 / 5 | 临界区专用：进临界区前装缓存，临界区内只读缓存 |

查询型的一个样本在 `src/backend/storage/ipc/standby.c:LogStandbySnapshot`：内核问一句 skip-log-running-xacts 有没有人挂，有人挂就跳过 running-xacts 日志记录的写入——注释写明这条记录可能把槽的 xmin 推前，测试要求跳过。

recovery 套件 035 的两处 attach（`src/test/recovery/t/035_standby_logical_decoding.pl:wait_until_vacuum_can_remove` 与 `injection_points_attach`）按的就是这个开关。挂的动作写什么都行——内核只看有没有人，登记的回调在这里根本不执行。

另一个样本是槽的空闲超时：`src/backend/replication/slot.c:DetermineSlotInvalidationCause` 处挂了 slot-timeout-inval 就立刻返回「超时失效」，044_invalidate_inactive_slots.pl 的 `ReplicationSlotOnDisk` 按它。等超时自然触发要以分钟计，注入让它在毫秒级发生。

LOAD 与 CACHED 成对出现的场景（multixact 与 commit 路径各一对，nodeAgg 三处 CACHED 前面都有预检）是机制层的展开，L16 那篇拆过，这里不重复。

### attach：动作字典与登记

模块侧的 attach 是整条链的起点。动作只有三种，按字符串查一张字典：

```c
/* src/test/modules/injection_points/injection_points.c:350-367 */
	if (strcmp(action, "error") == 0)
		function = "injection_error";
	else if (strcmp(action, "notice") == 0)
		function = "injection_notice";
	else if (strcmp(action, "wait") == 0)
		function = "injection_wait";
	else
		elog(ERROR, "incorrect action \"%s\" for injection point creation", action);

	if (injection_point_local)
	{
		condition.type = INJ_CONDITION_PID;
		condition.pid = MyProcPid;
	}

	pgstat_report_inj_fixed(1, 0, 0, 0, 0);
	InjectionPointAttach(name, "injection_points", function, &condition,
						 sizeof(InjectionPointCondition));
```

字典的三个值各对应一个导出的回调：injection_error 在 `injection_points.c:injection_error`，injection_notice 在 `injection_notice`，injection_wait 在 `injection_wait`。写错的动作当场报 incorrect action。

关键在最后那一行：登记的不是函数指针，是「库名 + 函数名」。库名固定为 injection_points，函数名按动作查表得出。把它变成可执行代码的是内核侧的 InjectionPointAttach——把名字、库、函数、私有数据写进共享内存的登记表。

登记表是一段定长数组，上限 128 个条目（`src/backend/utils/misc/injection_point.c:MAX_INJECTION_POINTS`），写操作拿排他 LWLock（锁名 InjectionPoint，登记在 `src/include/storage/lwlocklist.h`）。

每个条目带一个原子代数计数器，读侧靠它做无锁校验——那套协议归机制篇，见 L16 的展开。这里只记一句：登记进表之后，全实例的每个 backend 都能按名字查到它。

### 触发：查表、装载、执行

内核执行到具名位置就走这条函数：

```c
/* src/backend/utils/misc/injection_point.c:544-556 */
void
InjectionPointRun(const char *name, void *arg)
{
#ifdef USE_INJECTION_POINTS
	InjectionPointCacheEntry *cache_entry;

	cache_entry = InjectionPointCacheRefresh(name);
	if (cache_entry)
		cache_entry->callback(name, cache_entry->private_data, arg);
#else
	elog(ERROR, "Injection points are not supported by this build");
#endif
}
```

流程两步：先把共享内存里的登记刷进本进程缓存（第一次要按库名把 .so 装进来、按函数名找到回调，`src/backend/utils/misc/injection_point.c:injection_point_cache_load` 的 cache_load），再执行回调。没登记就什么也不做、直接穿过。

没挂载时查表为空、成本趋近零——这正是它敢埋进 xlog 这类热路径的前提。回调拿到三个参数：名字、登记时的私有数据、触发点传来的 arg；error 与 notice 用 arg 拼报错文案，wait 忽略它。

run 与 cached 的分工，扩展自带的 regress 用例有一段现成的演示——同一名点在「缓存里没有」「缓存里有了」两种状态下的行为差异：

```sql
# src/test/modules/injection_points/sql/injection_points.sql:52-59
-- Loading
SELECT injection_points_cached('TestInjectionLogLoad'); -- nothing in cache
SELECT injection_points_load('TestInjectionLogLoad'); -- nothing
SELECT injection_points_attach('TestInjectionLogLoad', 'notice');
SELECT injection_points_load('TestInjectionLogLoad'); -- nothing happens
SELECT injection_points_cached('TestInjectionLogLoad'); -- runs from cache
SELECT injection_points_cached('TestInjectionLogLoad', NULL); -- runs from cache
SELECT injection_points_cached('TestInjectionLogLoad', 'foobar'); -- runs from cache
```

六条语句的期望输出逐行标在注释里：attach 前两个动作都无声，attach 后 load 预热、cached 命中。缓存语义被钉进了期望文件，谁改坏这条分支，diff 会说话。

```mermaid
flowchart LR
    A["测试会话 attach('x', 'wait')"] --> B["动作字典查表<br/>wait 映射 injection_wait"]
    B --> C["内核 InjectionPointAttach<br/>写入共享内存登记表（上限 128）"]
    C --> D["其他 backend 执行到<br/>INJECTION_POINT('x')"]
    D --> E["InjectionPointRun<br/>刷缓存、执行回调"]
    E --> F["injection_wait<br/>注册等待事件，睡在条件变量上"]
    F --> G["测试会话 wakeup('x')<br/>计数器加一、广播"]
    G --> H["被挂起的 backend 放行<br/>继续走没走完的路径"]
```

### wait 与 wakeup：把窗口钉住

三个动作里只有 wait 会停住内核。它需要一份扩展自己的共享状态：一条条件变量、一组计数器、一组名字，并发等待上限 8 个（`src/test/modules/injection_points/injection_points.c:INJ_MAX_WAIT` 的 INJ_MAX_WAIT），整个结构定义在 `InjectionPointSharedState`。

拿到等待槽之后就睡在条件变量上，等计数器变化：

```c
/* src/test/modules/injection_points/injection_points.c:314-332 */
	/* And sleep.. */
	ConditionVariablePrepareToSleep(&inj_state->wait_point);
	PG_ENSURE_ERROR_CLEANUP(injection_wait_cleanup, Int32GetDatum(index));
	{
		for (;;)
		{
			uint32		new_wait_counts;

			SpinLockAcquire(&inj_state->lock);
			new_wait_counts = inj_state->wait_counts[index];
			SpinLockRelease(&inj_state->lock);

			if (old_wait_counts != new_wait_counts)
				break;
			ConditionVariableSleep(&inj_state->wait_point, injection_wait_event);
		}
		ConditionVariableCancelSleep();
	}
	PG_END_ENSURE_ERROR_CLEANUP(injection_wait_cleanup, Int32GetDatum(index));
```

睡前先注册一个以挂载点名字命名的自定义等待事件（`injection_points.c:injection_wait`，声明在 `src/include/utils/wait_event.h:WaitEventInjectionPointNew`）。这一步不是装饰：等待事件会出现在 pg_stat_activity 里，测试据此从外面看见「内核停在了哪个挂载点」。

放行的另一半在 wakeup 里：按名字找到等待槽，计数器加一，广播条件变量。

```c
/* src/test/modules/injection_points/injection_points.c:462-481 */
	/* First bump the wait counter for the injection point to wake up */
	SpinLockAcquire(&inj_state->lock);
	for (int i = 0; i < INJ_MAX_WAIT; i++)
	{
		if (strcmp(name, inj_state->name[i]) == 0)
		{
			index = i;
			break;
		}
	}
	if (index < 0)
	{
		SpinLockRelease(&inj_state->lock);
		elog(ERROR, "could not find injection point %s to wake up", name);
	}
	inj_state->wait_counts[index]++;
	SpinLockRelease(&inj_state->lock);

	/* And broadcast the change to the waiters */
	ConditionVariableBroadcast(&inj_state->wait_point);
```

找不到等待槽就报错——wakeup 一个没人在等的挂载点是不合法操作。两个会话、一个挂载点，就构成「精确窗口」：一个会话的内核停在指定行，另一个会话做完前置操作再放行。这是造「时序碰巧」类缺陷的正规手段。

### 两种初始化：preload 与 DSM

wait 需要那份共享状态，而共享内存钩子只在模块被预加载时才装上。没预加载时怎么办？结构定义处的注释写明了答案（`src/test/modules/injection_points/injection_points.c:InjectionPointSharedState`）：这份状态有两种初始化方式——随模块装载，或按需建一段命名 DSM。

四个 SQL 函数（load、wakeup、set_local、wait）入口都先查状态指针，空了就调 `injection_init_shmem` 现建一段。所以 attach、run、detach 这条主干不依赖预加载——回调按库名现装载，登记表在内核自己的共享内存里。

分水岭在 _PG_init：不是经 shared_preload_libraries 装载就直接返回（`src/test/modules/injection_points/injection_points.c:_PG_init`），GUC 与统计设施都不装。统计用例因此要显式预加载：

```perl
# src/test/modules/injection_points/t/001_stats.pl:23-29
$node->append_conf(
	'postgresql.conf', qq(
shared_preload_libraries = 'injection_points'
injection_points.stats = true
));
$node->start;
$node->safe_psql('postgres', 'CREATE EXTENSION injection_points;');
```

同一个 TAP 文件还断言了统计的生死：干净重启后计数还在，崩溃重启后归零（`src/test/modules/injection_points/injection_points.c:InjectionPointSharedState`）。注入设施自己也有可测的行为。

### set_local：把清理交给退出

并行跑的测试套件有一个现实问题：挂载点全实例共享，A 用例挂的 error 注入可能打断 B 用例。injection_points 给了一个进程级开关：

```c
/* src/test/modules/injection_points/injection_points.c:492-509 */
PG_FUNCTION_INFO_V1(injection_points_set_local);
Datum
injection_points_set_local(PG_FUNCTION_ARGS)
{
	/* Enable flag to add a runtime condition based on this process ID */
	injection_point_local = true;

	if (inj_state == NULL)
		injection_init_shmem();

	/*
	 * Register a before_shmem_exit callback to remove any injection points
	 * linked to this process.
	 */
	before_shmem_exit(injection_points_cleanup, (Datum) 0);

	PG_RETURN_VOID();
}
```

set_local 之后 attach 的点带一个 PID 条件——只有本进程触发它，别的会话从同一个位置穿过。运行时检查在 `src/test/modules/injection_points/injection_points.c:injection_point_allowed` 的 injection_point_allowed。

进程退出时的兜底在 `injection_points.c:injection_points_cleanup`：before_shmem_exit 的回调逐个 detach 本进程挂的点，顺手清掉统计条目。gin 的回归用例（`gin_incomplete_splits.sql`）开头先调 set_local 再挂注入，注释原话「for concurrency」。

### 同类的另一个：delay_execution 走钩子

注入与干预这一类还有一个成员。delay_execution 不用挂载点，走的是更老的一条路：planner_hook。它把规划完成后的时刻变成一个可控窗口——规划完，去拿一把 advisory lock，拿到再放：

```c
/* src/test/modules/delay_execution/delay_execution.c:55-68 */
	/* If enabled, delay by taking and releasing the specified lock */
	if (post_planning_lock_id != 0)
	{
		DirectFunctionCall1(pg_advisory_lock_int8,
							Int64GetDatum((int64) post_planning_lock_id));
		DirectFunctionCall1(pg_advisory_unlock_int8,
							Int64GetDatum((int64) post_planning_lock_id));

		/*
		 * Ensure that we notice any pending invalidations, since the advisory
		 * lock functions don't do this.
		 */
		AcceptInvalidationMessages();
	}
```

开关是一个 GUC（`delay_execution.post_planning_lock_id`，零值即禁用），装钩子的位置在 `_PG_init`（`src/test/modules/delay_execution/delay_execution.c:_PG_init`）。窗口的控制权交给测试：另一个会话先 `pg_advisory_lock` 占住锁，本会话规划就停在那里。

它自带的两份 isolation 剧本拿这个窗口测分区裁剪：s1 用它把 SELECT 卡在规划之后执行之前，s2 在窗口里挂上新分区——「规划时不存在、执行时已存在」的裁剪行为就这样被钉住（`src/test/modules/delay_execution/specs/partition-addition.spec:pg_advisory_lock`）。

两种造窗口的手段各有地盘：advisory lock 适合「卡在某条 SQL 的两个阶段之间」，注入点适合「卡在内核某一行的前后」。共通的是同一条纪律——时机必须是测试的输入，不是机器快慢的产物。

### 全链走一遍：046 的窗口

把五段接起来，看一个真实用例怎么按这条链。recovery 套件的 046_checkpoint_logical_slot.pl 测「检查点推进期间逻辑槽被 advance，槽的 restart_lsn 在崩溃重启后仍指向存在的 WAL 段」。

它需要一个窗口：检查点算完、旧 WAL 段还没删。内核恰好在那个位置留了一个触发点（`src/backend/access/transam/xlog.c:CreateCheckPoint`），测试侧的全部编排只有这几行：

```perl
# src/test/recovery/t/046_checkpoint_logical_slot.pl:75-88
my $checkpoint = $node->background_psql('postgres');
$checkpoint->query_safe(
	q(select injection_points_attach('checkpoint-before-old-wal-removal','wait'))
);
$checkpoint->query_until(
	qr/starting_checkpoint/,
	q(\echo starting_checkpoint
checkpoint;
\q
));

# Wait until the checkpoint stops right before removing WAL segments.
note('waiting for injection_point');
$node->wait_for_event('checkpointer', 'checkpoint-before-old-wal-removal');
```

attach 用 wait 动作，然后从后台会话发 CHECKPOINT，主会话用 wait_for_event 等内核真的停住。这个方法的实现就是轮询一条 SQL（`Cluster.pm:wait_for_event`）：等某个 backend_type 的 wait_event 变成指定名字——正是上文 wait 睡前注册的那个自定义等待事件。

```perl
# src/test/perl/PostgreSQL/Test/Cluster.pm:3245-3253
sub wait_for_event
{
	my ($self, $backend_type, $wait_event_name) = @_;

	$self->poll_query_until(
		'postgres', qq[
		SELECT count(*) > 0 FROM pg_stat_activity
		WHERE backend_type = '$backend_type' AND wait_event = '$wait_event_name'
	])
```

等待事件与挂载点共用一串名字，是这条链能从外面看见的关键。窗口打开后测试从容做被测操作，做完 wakeup，checkpointer 接着删旧段。时机不再靠运气：每一环都有名字可查。

```mermaid
sequenceDiagram
    autonumber
    participant T as TAP 主会话
    participant B as background_psql 会话
    participant C as checkpointer 进程
    participant S as 共享内存登记表

    B->>S: injection_points_attach('checkpoint-before-old-wal-removal', 'wait')
    Note over S: 登记：库名 injection_points<br/>回调 injection_wait
    B->>B: query_until 提示词出现<br/>发出 CHECKPOINT
    C->>S: 执行到 xlog.c 的触发点<br/>查表命中，执行 injection_wait
    Note over C: 注册等待事件（名字 = 挂载点名）<br/>睡在条件变量上
    T->>T: wait_for_event('checkpointer', ...) 轮询 pg_stat_activity
    Note over T: 窗口打开：旧 WAL 段还没删
    T->>T: 窗口内做被测操作（advance 逻辑槽等）
    T->>S: injection_points_wakeup('checkpoint-...')
    S->>C: wait_counts 加一、广播条件变量
    C->>C: 放行，继续删旧 WAL 段
```

同套件的 035 在提升场景用同一手法：先开后台 psql 会话（`src/test/recovery/t/035_standby_logical_decoding.pl`），再挂 promotion-after-wal-segment-cleanup 的 wait（`injection_points_attach`），提升后的那一瞬间就成了可控窗口。

内核挂载点与测试按点的配对，从树里能收出一张表：

| 挂载点 | 内核位置 | 测试怎么按 |
| --- | --- | --- |
| `checkpoint-before-old-wal-removal` | `src/backend/access/transam/xlog.c:CreateCheckPoint` | 046 `src/backend/access/transam/xlog.c` attach wait、`src/backend/access/transam/xlog.c:wal_consistency_checking_string` wakeup |
| `restartpoint-before-slot-invalidation` | `src/backend/access/transam/xlog.c:CreateRestartPoint` | 046 `src/backend/access/transam/xlog.c` attach wait、`src/backend/access/transam/xlog.c` wakeup |
| `promotion-after-wal-segment-cleanup` | `src/backend/access/transam/xlog.c:StartupXLOG` | 035 `src/backend/access/transam/xlog.c` attach wait、`src/backend/access/transam/xlog.c:ReserveXLogInsertLocation` wakeup |
| `skip-log-running-xacts` | `src/backend/storage/ipc/standby.c:LogStandbySnapshot` | 035 `src/backend/storage/ipc/standby.c`、`src/backend/storage/ipc/standby.c:ResolveRecoveryConflictWithBufferPin` attach |
| `slot-timeout-inval` | `src/backend/replication/slot.c:DetermineSlotInvalidationCause` | 044 `src/backend/replication/slot.c:ReplicationSlotOnDisk` attach |
| `gin-leave-leaf-split-incomplete` | `src/backend/access/gin/ginbtree.c:ginFinishSplit` | gin 回归 `src/backend/access/gin/ginbtree.c:ginFindLeafPage` attach error |
| `typecache-before-rel-type-cache-insert` | `src/backend/utils/cache/typcache.c:insert_rel_type_cache_if_needed` | typcache 回归 `src/backend/utils/cache/typcache.c` attach error |

## 判断清单：什么时候该动 modules

该动，三条判据：

1. 现有挂载点能覆盖你要的那一处。51 个挂载点覆盖了 WAL、复制、快照、SLRU、vacuum、索引重建、各类超时——`grep -rn 'INJECTION_POINT(' src/backend` 看一眼，有就 attach 完事，零内核改动。
2. 行为只能用 SQL 触发，且 SQL 触发不了的那一段正是你要测的。比如「WAL 写到一半磁盘满」——regress 与 isolation 都够不到，只能在这里下手。
3. 需要一个可编程的替身或一个内部数据结构的直接入口。两类在 `src/test/modules` 里都有现成骨架（worker_spi 的动态后台 worker、test_rbtree 的内部 API 直调），抄比新写便宜。

不该动，两种情况：

1. 行为本来就能用 SQL 表达。回到前三套引擎——regress、isolation、TAP 的世界已经够大，为「SQL 够得到的事」动内核不划算。取舍很直白：内核改动要走社区评审，扩展改动不用。
2. 只是想少写几行断言。开一个新扩展的维护成本最高：control 文件、SQL 面、C 代码、两套构建系统的注册一样不能少。`src/test/modules/test_custom_rmgrs/` 目录下那一套文件就是清单。能并进既有 module 的不新开。

一条纪律同样重要：modules 里的代码也要守规矩。它们随主线编译，编译不过、内存泄漏、平台不兼容，一样拦整个构建。「反正是测试代码」在这里不是免责牌。

injection_wait 连错误退出路径都处理了（PG_ENSURE_ERROR_CLEANUP 保证等待槽被清掉，`src/test/modules/injection_points/injection_points.c:injection_wait`），这正是守规矩的样子。

## 设施速查表

按「你想干什么」收一张速查表：

| 你要干什么 | 去哪 | 看什么 |
| --- | --- | --- |
| 在某个位置让它失败或停住 | `src/test/modules/injection_points/` | `grep -rn 'INJECTION_POINT(' src/backend` 选点，SQL 侧 attach |
| 造「不完整状态」验证恢复 | gin、hash 的回归用例 | `src/test/modules/gin/sql/gin_incomplete_splits.sql` |
| 要一个后台进程替身 | `src/test/modules/worker_spi/` | `worker_spi.c` 的 _PG_init 与 worker_spi_main |
| 往 WAL 里塞自定义记录 | `src/test/modules/test_custom_rmgrs/` | `test_custom_rmgrs.c:testcustomrmgrs_rmgr` 的注册三件 |
| 直接戳内部数据结构 | test_rbtree 一族 | 各自的 PG_FUNCTION_INFO_V1 入口 |
| 验 dump 的组合面 | `src/test/modules/test_pg_dump/` | `sql/` 建对象、`expected/` 对输出 |
| 钉 libpq 消息时序 | `src/test/modules/libpq_pipeline/` | `t/` 驱动、`traces/` 对照 |
| 注入机制往下挖 | L16 两篇专文 | 见下方链接 |

到这里，前三套引擎够不到的那一层拆完了：门在内核里（56 处调用、51 个名字），钥匙在 modules 里（46 个子目录），按法在测试里（attach 与 wakeup）。

机制层想继续往下挖——无锁协议、本地缓存、统计设施、自己加一个挂载点——去 L16 的[PostgreSQL 18 Injection Point 完整指南](../../L16-utils/postgresql-injection-points/index.md)。

把「够不到的路径」改造成可注入形态的三种模式，在同合集[用 Injection Point 测试无法到达的代码路径](../../L16-utils/postgresql-injection-points-test-unreachable/index.md)。

上一篇[TAP 与 PostgreSQL::Test](../tap-cluster-node-testing/index.md)停在这层的门口。

下一篇把四套引擎合起来用一次：[实战：给一个逻辑复制需求配测试](../logical-replication-test-walkthrough/index.md)。那道选型题里 modules 的份额为什么是零——「能从外部确定性制造的失败，不需要往内核里装钩子」——读完这一篇，你应该能自己推出那个答案。
