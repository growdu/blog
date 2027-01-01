---
description: "逻辑复制的 apply worker 与 walsender 会话为什么把 search_path 钉成空串：pg_catalog.set_config 与 SET 的真实差别、PGC_S_OVERRIDE 的优先级机制，以及 CVE-2018-1058 与 CVE-2020-14349 的威胁模型。"
tldr: "复制进程常以 superuser 身份执行用户代码（解码侧的输出插件、订阅端的索引表达式），非限定名解析给了遮蔽攻击的机会。空路径 + pg_catalog 前缀 + OVERRIDE 级别三层钉死；set_config 与 SET 进的是同一个 C 函数，差别在调用面。"
difficulty: 3
---

# 逻辑复制：always-secure search path

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。逻辑复制会话的 search_path 加固：apply worker 的 `PGC_S_OVERRIDE` 钉法、libpqwalreceiver 对发布端 walsender 会话的 SQL 习语、tablesync 未限定函数的靶子；`set_config` 与 `SET` 的逐层对照，以及 CVE-2018-1058 / CVE-2020-14349 的来历。源码锚定 REL_18_7（`/work/ai/cwork/postgres-rel18_7`），commit 编号出自该树的 git 历史 | 2026-12-15 |
| growdu | 2026-12-23 复查重写至深稿基准：补齐三层钉的完整证据链（apply worker 三类 worker 共用的 C 级 OVERRIDE 钉、libpqwalreceiver 的远程 SQL 钉与 `!replication \|\| logical` 演化、连接参数里的 GUC 钉），新增 `RestrictSearchPath` 与 pg_temp 对照、proconfig 生效机制、CVE-2026-14661 的连接选项面、四张图与收尾速查表；修正六处漂移锚点 | 2026-12-23 |

> 本文是 L14 的源码深挖文：讲复制进程的会话安全——发布端 walsender 会话怎么被订阅端「远程钉死」、订阅端 apply worker 怎么在 C 层钉死。订阅端 apply 的完整实现（进程模型、冲突检测）在 L15，解码主链在[主线章](../learning-path/13-logical-replication.md)。锚点句法：`src/...:行号` 均以 REL_18_7 为准。

## 0. 问题立在这里

apply 进程一进初始化就把 search_path 置成空串：

```c
// src/backend/replication/logical/worker.c:4710-4714
	/*
	 * Set always-secure search path, so malicious users can't redirect user
	 * code (e.g. pg_index.indexprs).
	 */
	SetConfigOption("search_path", "", PGC_SUSET, PGC_S_OVERRIDE);
```

这是后端 C 代码，不是 SQL。订阅者所有者用 `ALTER ROLE ... SET search_path` 配好的路径压不住它，`RESET search_path` 也回不去，`SHOW search_path` 只会看到空串。同一句空串，前端工具却发的是 SQL——`SELECT pg_catalog.set_config('search_path', '', false)`。

这句 SQL 的唯一正本在 `src/include/common/connect.h:ALWAYS_SECURE_SEARCH_PATH_SQL` 的宏 `ALWAYS_SECURE_SEARCH_PATH_SQL` 里。在 REL_18_7 的 `src/` 下 `grep -rn "always-secure"` 有 14 处命中。

宏本体被 12 个文件引用：pg_dump、pg_upgrade、pg_basebackup、scripts 全家、autovacuum、槽同步 worker、libpqwalreceiver。

问题立起来：apply 会话的 search_path 到底是不是攻击面、钉子钉在哪几层、每层堵住哪条路、什么还没堵住。

另一个问题跟着立起来：同样的空串，为什么后端 C 代码走 `SetConfigOption`，前端工具偏要发一条 `set_config` 而不写 `SET search_path = ''`——两个东西设的是同一个 GUC、最后进的是同一个 C 函数，形态差别在哪。

本文按攻击面 → 逐层加固 → CVE 来历与修复 → 遗留风险推演，源码全部锚定 REL_18_7。

## 1. 攻击面：非限定名解析 × 复制身份

search_path 是非限定名的解析器。你写 `SELECT lower(x)`，`lower` 按路径逐个模式找；你写 `a = b`，操作符 `=` 同样按路径找；表名、类型名同理。路径里有谁能建对象，非限定名就可能解析到谁的东西——名字解析本身不校验「你想找的是谁」，只按路径次序找第一个匹配。

CVE-2018-1058 的修复 commit（`582edc369cd`，2018-02-26，Noah Misch）把威胁模型写得很直白：

> a malicious user with CREATE permission on a search_path schema can take control of certain of these clients' queries and invoke arbitrary SQL functions under the client identity, often a superuser. This is exploitable in the default configuration, where all users have CREATE privilege on schema "public".

默认配置里 `public` 对所有用户开放 CREATE。一个普通用户在 public 里放一个与内置函数同名的假函数，就能捕获客户端工具的非限定调用，而工具多半跑在 superuser 身份下。攻击者不需要任何特权漏洞，只需要「被调用」这一个机会。

### 1.1 靶子一：发布端 walsender 会话

逻辑复制建立连接后，订阅端 worker 通过复制连接向发布端发 SQL：拉表 Oid、列清单、行过滤表达式。这些查询由 C 代码拼出来，跑在发布端的 walsender 会话里。`src/backend/replication/logical/tablesync.c:fetch_remote_table_info` 的列清单查询：

```c
// src/backend/replication/logical/tablesync.c:982-989
	appendStringInfo(&cmd,
					 "  FROM pg_catalog.pg_attribute a"
					 "  LEFT JOIN pg_catalog.pg_index i"
					 "       ON (i.indexrelid = pg_get_replica_identity_index(%u))"
					 " WHERE a.attnum > 0::pg_catalog.int2"
					 "   AND NOT a.attisdropped %s"
					 "   AND a.attrelid = %u"
					 " ORDER BY a.attnum",
```

注意这条查询的限定情况：表 `pg_attribute`、`pg_index` 连类型 `int2` 都带上了 `pg_catalog.` 前缀，唯独函数 `pg_get_replica_identity_index` 不带。

不带的那个名字按 walsender 会话当时的 search_path 解析——修复之前，发布端任何一个能往 public 建函数的用户，都能让这个名字落到自己的同名函数上，在复制身份下执行。

同类调用不止一处。行过滤表达式的拉取查询（`src/backend/replication/logical/tablesync.c:fetch_remote_table_info`）里，`pg_get_expr` 与 `pg_get_publication_tables` 同样未限定：

```c
// src/backend/replication/logical/tablesync.c:1085-1092
		appendStringInfo(&cmd,
						 "SELECT DISTINCT pg_get_expr(gpt.qual, gpt.relid)"
						 "  FROM pg_publication p,"
						 "  LATERAL pg_get_publication_tables(p.pubname) gpt"
						 " WHERE gpt.relid = %u"
						 "   AND p.pubname IN ( %s )",
						 lrel->remoteid,
						 pub_names->data);
```

C 代码作者会漏掉某个前缀，这不是疏忽能归零的——修复的思路因此不是「把所有名字都补全限定」，而是直接清空会话的解析范围。

### 1.2 靶子二：订阅端 apply worker 会话

订阅端这边的靶子不是 C 代码拼的查询，而是执行期间跑起来的用户代码。apply 写行时要构造索引元组，`pg_index.indexprs` 里存的索引表达式、生成的列、订阅表上的触发器都会在 apply worker 的会话里执行——这个会话的身份是订阅者所有者，实践中常常是 superuser。

`src/backend/replication/logical/worker.c:InitializeLogRepWorker` 点名了保护对象："malicious users can't redirect user code"。表达式树的函数结点存的是 OID，但调到的 PL/pgSQL 函数体里若是非限定 SQL，名字照样按当前 search_path 在执行期解析。

apply 的执行链可以直接在源码里看到：`ExecSimpleRelationInsert`（`src/backend/executor/execReplication.c:ExecSimpleRelationInsert`）先跑 BEFORE ROW 触发器，再插元组、建索引项。触发器体、索引表达式、生成列都在这条链上执行。

### 1.3 攻击面地图

两个会话、两条解析路，汇到同一个执行身份上：

```mermaid
flowchart TB
    A["订阅端普通用户<br/>CREATE on public / pg_temp 可用"]:::attacker
    A -->|建同名假函数| P["发布端 public<br/>pg_get_replica_identity_index(...) 假身"]:::shadow
    A -->|建同名假函数| S["订阅端 public / pg_temp<br/>遮蔽对象"]:::shadow

    subgraph PUB["发布端 walsender 会话"]
        Q1["tablesync 拼的 SQL<br/>未限定函数名"]:::query
        R1["名字解析<br/>search_path 逐模式找"]:::parse
    end

    subgraph SUB["订阅端 apply worker 会话"]
        Q2["触发器体 / 索引表达式<br/>执行期非限定 SQL"]:::query
        R2["名字解析<br/>search_path 逐模式找"]:::parse
    end

    P -.->|被解析命中| R1
    S -.->|被解析命中| R2
    Q1 --> R1
    Q2 --> R2
    R1 --> ID["复制身份执行<br/>常为 superuser"]:::ident
    R2 --> ID

    classDef attacker fill:#fef9c3,stroke:#a16207,color:#000
    classDef shadow fill:#fce7f3,stroke:#be185d,color:#000
    classDef query fill:#dbeafe,stroke:#1d4ed8,color:#000
    classDef parse fill:#f1f5f9,stroke:#475569,color:#000
    classDef ident fill:#dcfce7,stroke:#15803d,color:#000
```

地图上每一条「被解析命中」的虚线，都是下文某层钉子要剪断的线。

## 2. 第一层钉：apply worker 的 C 级 OVERRIDE

### 2.1 钉在哪、谁被钉

钉子不在 `ApplyWorkerMain` 里，而在三类 worker 共用的初始化函数里：

```c
// src/backend/replication/logical/worker.c:4689-4697
/*
 * Common initialization for leader apply worker, parallel apply worker and
 * tablesync worker.
 *
 * Initialize the database connection, in-memory subscription and necessary
 * config options.
 */
void
InitializeLogRepWorker(void)
```

到达这里的入口有三条：

- leader apply worker 的 `ApplyWorkerMain`（`src/backend/replication/logical/worker.c:ApplyWorkerMain`）与 tablesync worker 的 `TablesyncWorkerMain`（`src/backend/replication/logical/tablesync.c:TablesyncWorkerMain`）都先调 `SetupApplyOrSyncWorker`
- 并行 apply worker 的 `ParallelApplyWorkerMain` 直接调（`src/backend/replication/logical/applyparallelworker.c:ParallelApplyWorkerMain`）

所以 PG 16 的并行 apply、初始表同步的 tablesync worker，会话路径同样为空。

`SetConfigOption` 是个薄壳，四个参数直译过去：

```c
// src/backend/utils/misc/guc.c:4331-4337
void
SetConfigOption(const char *name, const char *value,
				GucContext context, GucSource source)
{
	(void) set_config_option(name, value, context, source,
							 GUC_ACTION_SET, true, 0, false);
}
```

### 2.2 优先级：来源枚举压出的秩序

GUC 每次赋值都带两个等级：context（谁能设）与 source（从哪来的）。来源的枚举在 `src/include/utils/guc.h:PGC_S_DEFAULT`：

```c
// src/include/utils/guc.h:111-127
typedef enum
{
	PGC_S_DEFAULT,				/* hard-wired default ("boot_val") */
	PGC_S_DYNAMIC_DEFAULT,		/* default computed during initialization */
	PGC_S_ENV_VAR,				/* postmaster environment variable */
	PGC_S_FILE,					/* postgresql.conf */
	PGC_S_ARGV,					/* postmaster command line */
	PGC_S_GLOBAL,				/* global in-database setting */
	PGC_S_DATABASE,				/* per-database setting */
	PGC_S_USER,					/* per-user setting */
	PGC_S_DATABASE_USER,		/* per-user-and-database setting */
	PGC_S_CLIENT,				/* from client connection request */
	PGC_S_OVERRIDE,				/* special case to forcibly set default */
	PGC_S_INTERACTIVE,			/* dividing line for error reporting */
	PGC_S_TEST,					/* test per-database or per-user setting */
	PGC_S_SESSION,				/* SET command */
} GucSource;
```

枚举值越大越权威。优先级的裁决在 `set_config_option` 里，`src/backend/utils/misc/guc.c:set_config_option`：

```c
// src/backend/utils/misc/guc.c:3673-3698
	/*
	 * Should we set reset/stacked values?	(If so, the behavior is not
	 * transactional.)	This is done either when we get a default value from
	 * the database's/user's/client's default settings or when we reset a
	 * value to its default.
	 */
	makeDefault = changeVal && (source <= PGC_S_OVERRIDE) &&
		((value != NULL) || source == PGC_S_DEFAULT);

	/*
	 * Ignore attempted set if overridden by previously processed setting.
	 * However, if changeVal is false then plow ahead anyway since we are
	 * trying to find out if the value is potentially good, not actually use
	 * it. Also keep going if makeDefault is true, since we may want to set
	 * the reset/stacked values even if we can't set the variable itself.
	 */
	if (record->source > source)
	{
		if (changeVal && !makeDefault)
		{
			elog(DEBUG3, "\"%s\": setting ignored because previous source is higher priority",
				 record->name);
			return -1;
		}
		changeVal = false;
	}
```

已生效值的来源（`record->source`）比新赋值的来源大，这次赋值就被丢弃。apply worker 用 `PGC_S_OVERRIDE`（第 10 位）钉，而连接期的来源最高只到 `PGC_S_DATABASE_USER`（第 8 位）——`ALTER DATABASE`/`ALTER ROLE ... SET` 走的就是 8。

10 压住 8：订阅者所有者就算配了 `ALTER ROLE ... SET search_path = evil`，worker 启动时照样拿到空串。

比 OVERRIDE 更权威的只剩枚举尾部的 `PGC_S_SESSION`（第 13 位）——一条普通 SQL `SET`。它理论上能翻掉这枚钉子，但 apply worker 的会话没有任何 SQL 入口：不接客户端连接，不跑用户发的语句，会话内唯一的 GUC 写入都来自内部 C 代码。

### 2.3 连 RESET 都救不回来

guc.h 的枚举注释上有一句容易被略过的话，`src/include/utils/guc.h`：

```c
// src/include/utils/guc.h:82-89
/*
 * The following type records the source of the current setting.  A
 * new setting can only take effect if the previous setting had the
 * same or lower level.  (E.g, changing the config file doesn't
 * override the postmaster command line.)  Tracking the source allows us
 * to process sources in any convenient order without affecting results.
 * Sources <= PGC_S_OVERRIDE will set the default used by RESET, as well
 * as the current value.
```

来源 ≤ OVERRIDE 的赋值会同时改写 RESET 要回退到的默认值。对照 `src/backend/utils/misc/guc.c:set_config_option` 里的 `makeDefault` 表达式：`source <= PGC_S_OVERRIDE` 时 `changeVal` 为真就置 `makeDefault`，赋值除了改当前值还写 `reset_val`。

于是 worker 会话里哪怕跑出一条 `RESET search_path`，回退目标也已经是空串。

### 2.4 这层钉的演化史

这枚钉 2020 年随 CVE-2020-14349（`dd5d9951618`）落在 `ApplyWorkerMain` 里，只有 leader apply worker 被钉。

2023-08-03 的重构 commit `02c1b64fb15`（Amit Kapila）把初始化抽成共用函数并改名 `InitializeLogRepWorker`，注释里写明三类 worker 共用——钉子随函数覆盖面扩大，今天三类 worker 都在空路径下执行。

钉的位置和覆盖面一样是演化出来的，读 REL_18_7 的代码时别按 2020 年的修复版面去理解它。

## 3. 第二层钉：发布端 walsender 会话的远程钉

### 3.1 订阅端替对端发 SQL

第一层的钉在订阅端本地。可 1.1 节的第一个靶子——tablesync 那条带未限定函数的查询——跑在发布端 walsender 会话里，订阅端代码碰不到发布端的 C 层。谁去钉它？答案在连接建立代码里，`src/backend/replication/libpqwalreceiver/libpqwalreceiver.c:libpqrcv_connect`：

```c
// src/backend/replication/libpqwalreceiver/libpqwalreceiver.c:277-296
	/*
	 * Set always-secure search path for the cases where the connection is
	 * used to run SQL queries, so malicious users can't get control.
	 */
	if (!replication || logical)
	{
		PGresult   *res;

		res = libpqsrv_exec(conn->streamConn,
							ALWAYS_SECURE_SEARCH_PATH_SQL,
							WAIT_EVENT_LIBPQWALRECEIVER_RECEIVE);
		if (PQresultStatus(res) != PGRES_TUPLES_OK)
		{
			PQclear(res);
			*err = psprintf(_("could not clear search path: %s"),
							pchomp(PQerrorMessage(conn->streamConn)));
			goto bad_connection;
		}
		PQclear(res);
	}
```

订阅端在建立连接时把宏展开的 SQL 当普通语句发过去，钉的是对端——发布端 walsender 会话。`walrcv_connect` 的调用参数决定了谁走到这里。

apply worker（`src/backend/replication/logical/worker.c:run_apply_worker`）与 tablesync worker（`tablesync.c:LogicalRepSyncTableStart`）都以 `replication=true, logical=true` 连接，命中 `logical` 分支。

槽同步 worker 用 `replication=false` 连接（`src/backend/replication/logical/slotsync.c:ReplSlotSyncWorkerMain`），命中 `!replication` 分支。

不发的那一类是物理流复制：`replication=true, logical=false`。物理复制连接只传 WAL 字节，不执行 SQL，没有解析面可钉。条件写成 `!replication || logical` 而不是 `logical`，正是为了把「会跑 SQL 的连接」全部圈进来。

### 3.2 时序

```mermaid
sequenceDiagram
    participant W as 订阅端 apply worker
    participant L as libpqwalreceiver
    participant S as 发布端 walsender 会话

    W->>L: walrcv_connect(conninfo, replication=true, logical=true)
    L->>S: libpqsrv_connect_params（replication=database）
    S-->>L: 连接建立
    L->>S: SELECT pg_catalog.set_config('search_path', '', false)
    Note over S: 会话 search_path = ''<br/>source = PGC_S_SESSION
    S-->>L: PGRES_TUPLES_OK
    Note over L: 失败则 goto bad_connection，连接不建
    W->>S: tablesync 查询（pg_get_replica_identity_index ...）
    Note over S: 未限定名只在 pg_catalog 解析<br/>public 假函数够不着
```

这条时序里有个值得停一下的细节：远程钉失败的后果是**连接建不起来**——`goto bad_connection`。订阅端宁可不同步，也不接受一个路径未知的发布端会话。钉子的失败模式是关断，不是降级。

### 3.3 把靶子钉成测试用例

CVE-2020-14349 带的回归测试把 1.1 节的靶子变成了断言，`src/test/subscription/t/001_rep_changes.pl:safe_psql`：

```perl
# src/test/subscription/t/001_rep_changes.pl:22-25
$node_publisher->safe_psql(
	'postgres',
	"CREATE FUNCTION public.pg_get_replica_identity_index(int)
	 RETURNS regclass LANGUAGE sql AS 'SELECT 1/0'");    # shall not call
```

发布端 public 里埋一个与系统函数同名、函数体是除零的假函数，注释只有一个词：shall not call。修复前它会在 walsender 会话里被解析命中，除零炸掉表同步；修复后 walsender 会话路径为空，public 根本不在解析范围内，这个用例到今天还在跑。

## 4. 第三层钉：连接参数里的 GUC

walsender 会话上还有第三处被订阅端远程设置的东西，不在 connect.h 宏里，而在连接参数里。`src/backend/replication/libpqwalreceiver/libpqwalreceiver.c:libpqrcv_connect`：

```c
// src/backend/replication/libpqwalreceiver/libpqwalreceiver.c:218-230
			/*
			 * Force assorted GUC parameters to settings that ensure that the
			 * publisher will output data values in a form that is unambiguous
			 * to the subscriber.  (We don't want to modify the subscriber's
			 * GUC settings, since that might surprise user-defined code
			 * running in the subscriber, such as triggers.)  This should
			 * match what pg_dump does.
			 */
			opt = libpqrcv_get_option_from_conninfo(conninfo, "options");
			options_val = psprintf("%s -c datestyle=ISO -c intervalstyle=postgres -c extra_float_digits=3",
								   (opt == NULL) ? "" : opt);
			keys[++i] = "options";
			vals[i] = options_val;
```

逻辑复制连接通过启动包的 `options` 参数，把 `datestyle`、`intervalstyle`、`extra_float_digits` 强制成确定的值，保证发布端输出的数据格式对订阅端无歧义。

注释里那句 "This should match what pg_dump does" 点明了同一个习语：客户端替服务端会话定 GUC，pg_dump 对归档格式这么做，订阅端对解码输出这么做。

这一层钉的不是安全而是格式，但它暴露了同一个攻击面：连接字符串本身就是往对端会话塞参数的入口。

2026 年的 CVE-2026-14661（修复 commit `780809ba636`，2026-11-09，Jacob Champion）正落在这里——订阅与 dblink 的连接选项此前只查密码一项，PG 18 新增的 `sslkeylogfile` 与 `oauth_*` 参数可以被相对低权限的用户塞进连接串。

修复在 `walrcv_connect` 里加了选项校验（`src/backend/replication/libpqwalreceiver/libpqwalreceiver.c:libpqrcv_connect`），白名单外的选项直接拒绝：

```c
// src/include/libpq/libpq-be-fe-helpers.h:70-83
static inline void
libpqsrv_check_proxy_conninfo_opts(const PQconninfoOption *opts)
{
	const PQconninfoOption *opt;

	for (opt = opts; opt->keyword != NULL; opt++)
	{
		if (opt->val != NULL && !libpqsrv_is_valid_proxy_option(opt->keyword))
			ereport(ERROR,
					errcode(ERRCODE_INSUFFICIENT_PRIVILEGE),
					errmsg("permission denied to set connection option \"%s\"",
						   opt->keyword));
	}
}
```

search_path 的时代，攻击者借的是「名字解析」这个入口；连接选项的时代，攻击者借的是「连接串」这个入口。入口换了，防御形状没换：都在连接建立时收紧，宁可建不起来。

### 4.1 三层钉法收拢成一张图

```mermaid
flowchart TB
    subgraph L1["第一层 · 订阅端本地 C 钉"]
        A1["InitializeLogRepWorker<br/>worker.c:4714"]:::layer1
        A2["SetConfigOption<br/>PGC_S_OVERRIDE"]:::layer1
        A3["挡住：ALTER ROLE 连接期来源<br/>RESET 回空串"]:::block1
    end

    subgraph L2["第二层 · 发布端远程 SQL 钉"]
        B1["libpqrcv_connect<br/>libpqwalreceiver.c:281-296"]:::layer2
        B2["发 ALWAYS_SECURE_SEARCH_PATH_SQL<br/>set_config · PGC_S_SESSION"]:::layer2
        B3["挡住：tablesync 查询里的<br/>未限定函数落进 public"]:::block1
    end

    subgraph L3["第三层 · 连接参数钉"]
        C1["conninfo options<br/>libpqwalreceiver.c:229-230"]:::layer3
        C2["启动包强制 datestyle 等 GUC"]:::layer3
        C3["管格式不管安全<br/>入口由 780809ba636 校验"]:::block2
    end

    A1 --> A2 --> A3
    B1 --> B2 --> B3
    C1 --> C2 --> C3
    A3 -.->|空白路径| FINAL["未限定名只剩<br/>pg_catalog（与可能的 pg_temp）"]:::final
    B3 -.-> FINAL
    C3 -.-> FINAL

    classDef layer1 fill:#dcfce7,stroke:#15803d,color:#000
    classDef layer2 fill:#dbeafe,stroke:#1d4ed8,color:#000
    classDef layer3 fill:#fef9c3,stroke:#a16207,color:#000
    classDef block1 fill:#fce7f3,stroke:#be185d,color:#000
    classDef block2 fill:#f1f5f9,stroke:#475569,color:#000
    classDef final fill:#e0e7ff,stroke:#4338ca,color:#000
```

三层的钉法强度并不相同：第一层有 `PGC_S_OVERRIDE` 这种 SQL 层到不了的来源，连 `RESET` 都只能回空串；第二、三层落在 `PGC_S_SESSION`——SQL 层最硬的来源，但同一会话里再来的 `SET` 能翻掉它，所以每条连接建立时都要重新发一遍。

## 5. 同一个宏，全站共用

### 5.1 宏本体

`src/include/common/connect.h:ALWAYS_SECURE_SEARCH_PATH_SQL` 是这句 SQL 的唯一正本，注释把能力边界全说完了：

```c
// src/include/common/connect.h:16-26
/*
 * This SQL statement installs an always-secure search path, so malicious
 * users can't take control.  CREATE of an unqualified name will fail, because
 * this selects no creation schema.  This does not demote pg_temp, so it is
 * suitable where we control the entire FE/BE connection but not suitable in
 * SECURITY DEFINER functions.  This is portable to PostgreSQL 7.3, which
 * introduced schemas.  When connected to an older version from code that
 * might work with the old server, skip this.
 */
#define ALWAYS_SECURE_SEARCH_PATH_SQL \
	"SELECT pg_catalog.set_config('search_path', '', false);"
```

三个承诺和一个例外都在这段注释里：空路径让未限定 CREATE 直接失败（选不出创建目标）；pg_temp 不被降级；可移植到 7.3（引入 schema 的版本）；只适合「整条连接归自己管」的场景，SECURITY DEFINER 函数不适用。例外那半句留到第 8 节展开。

12 个引用文件里，复制一侧的三处都贴过了（libpqwalreceiver、slotsync、下节的 autovacuum 是后端 C 钉）。

前端工具侧的引用集中在连接函数里，都是连上第一条语句就发宏：

- pg_dump：`src/bin/pg_dump/connectdb.c:ConnectDatabase`
- pg_upgrade：`src/bin/pg_upgrade/task.c:upgrade_task_create`
- scripts 全家：`src/fe_utils/connect_utils.c:connectDatabase`、`src/bin/scripts/common.c:appendQualifiedRelation`
- pg_basebackup 一族：`src/bin/pg_basebackup/streamutil.c:GetConnection`

### 5.2 复制族内的另外两处后端钉

槽同步 worker 是后端进程，走 C 级钉，`src/backend/replication/logical/slotsync.c:ReplSlotSyncWorkerMain`：

```c
// src/backend/replication/logical/slotsync.c:1548-1556
	/*
	 * Set always-secure search path, so malicious users can't redirect user
	 * code (e.g. operators).
	 *
	 * It's not strictly necessary since we won't be scanning or writing to
	 * any user table locally, but it's good to retain it here for added
	 * precaution.
	 */
	SetConfigOption("search_path", "", PGC_SUSET, PGC_S_OVERRIDE);
```

注释自己承认「并不严格必要」——本地不扫用户表。防护仍然保留，理由是防患。这枚钉保护的字面对象是「operators」：槽同步虽然不跑用户表达式，但任何被调函数内部的非限定调用都会过路径。

autovacuum worker 是同一枚钉的另一个用户，`src/backend/postmaster/autovacuum.c:AutoVacWorkerMain`：

```c
// src/backend/postmaster/autovacuum.c:1464-1470
	/*
	 * Set always-secure search path, so malicious users can't redirect user
	 * code (e.g. pg_index.indexprs).  (That code runs in a
	 * SECURITY_RESTRICTED_OPERATION sandbox, so malicious users could not
	 * take control of the entire autovacuum worker in any case.)
	 */
	SetConfigOption("search_path", "", PGC_SUSET, PGC_S_OVERRIDE);
```

括号里的那半句值得读：索引表达式求值本身跑在 `SECURITY_RESTRICTED_OPERATION` 沙箱里，攻击者拿不到整个 worker——所以 autovacuum 的钉是双保险，不是唯一防线。对比之下，apply worker 的执行链没有这层沙箱（第 1.2 节的 `ExecSimpleRelationInsert` 跑触发器、建索引都在明面上），钉子就是唯一防线。

### 5.3 前端工具的版本底线

pg_basebackup 一族连接旧服务器时的处理有另一条边界，`src/bin/pg_basebackup/streamutil.c:GetConnection`：

```c
// src/bin/pg_basebackup/streamutil.c:217-224
	/*
	 * Set always-secure search path, so malicious users can't get control.
	 * The capacity to run normal SQL queries was added in PostgreSQL 10, so
	 * the search path cannot be changed (by us or attackers) on earlier
	 * versions.
	 */
	if (dbname != NULL && PQserverVersion(tmpconn) >= 100000)
	{
```

服务器版本低于 10 就跳过——不是忘了钉，是旧服务器没有执行普通 SQL 的能力，「我们与攻击者」都改不了它的路径。钉这条习语的适用范围是逐步扩大的，connect.h 注释里 "skip this" 那句说的就是这种场景。

### 5.4 服务端自己的变体：把 pg_temp 排到最后

宏钉的是空串，而服务端内部有一枚不同的钉：`src/backend/utils/misc/guc.c:GUC_SAFE_SEARCH_PATH` 定义了 `GUC_SAFE_SEARCH_PATH "pg_catalog, pg_temp"`：

```c
// src/backend/utils/misc/guc.c:70-74
/*
 * Safe search path when executing code as the table owner, such as during
 * maintenance operations.
 */
#define GUC_SAFE_SEARCH_PATH "pg_catalog, pg_temp"
```

维护操作（索引构建、ANALYZE、VACUUM）在以表所有者身份执行代码前调用 `RestrictSearchPath`，`src/backend/utils/misc/guc.c:RestrictSearchPath`：

```c
// src/backend/utils/misc/guc.c:2245-2251
void
RestrictSearchPath(void)
{
	if (!IsBootstrapProcessingMode())
		set_config_option("search_path", GUC_SAFE_SEARCH_PATH, PGC_USERSET,
						  PGC_S_SESSION, GUC_ACTION_SAVE, true, 0, false);
}
```

三个差别值得对着看。第一，值不是空串而是 `pg_catalog, pg_temp`——pg_temp 被显式排到最后，宏做不到的事它做到了。

第二，来源是 `PGC_S_SESSION` 加 `GUC_ACTION_SAVE`：调用栈内生效、返回时恢复，不是会话级永久赋值。

第三，调用方是 `index.c`、`analyze.c`、`vacuum.c` 这类维护代码，`grep -rn "RestrictSearchPath" src/backend` 有十几处命中；复制 apply 链上没有它——apply worker 靠的是第一层钉。

## 6. set_config 与 SET：同一个 C 函数，两条调用路

### 6.1 两条路的源码

`SET` 是 utility 语句，执行入口 `ExecSetVariableStmt`，`src/backend/utils/misc/guc_funcs.c:ExecSetVariableStmt`：

```c
// src/backend/utils/misc/guc_funcs.c:56-67
	switch (stmt->kind)
	{
		case VAR_SET_VALUE:
		case VAR_SET_CURRENT:
			if (stmt->is_local)
				WarnNoTransactionBlock(isTopLevel, "SET LOCAL");
			(void) set_config_option(stmt->name,
									 ExtractSetVariableArgs(stmt),
									 (superuser() ? PGC_SUSET : PGC_USERSET),
									 PGC_S_SESSION,
									 action, true, 0, false);
			break;
```

`set_config` 是 SQL 函数，实现在同一个文件，`src/backend/utils/misc/guc_funcs.c:set_config_by_name`：

```c
// src/backend/utils/misc/guc_funcs.c:362-368
	/* Note SET DEFAULT (argstring == NULL) is equivalent to RESET */
	(void) set_config_option(name,
							 value,
							 (superuser() ? PGC_SUSET : PGC_USERSET),
							 PGC_S_SESSION,
							 is_local ? GUC_ACTION_LOCAL : GUC_ACTION_SET,
							 true, 0, false);
```

两条路的实参逐项对齐，全部相同：

| 参数 | `SET search_path = x` | `SELECT set_config('search_path','x',v)` |
| --- | --- | --- |
| 值来源（source） | `PGC_S_SESSION` | `PGC_S_SESSION` |
| 作用域（action） | `is_local ? LOCAL : SET` | `is_local ? LOCAL : SET` |
| 上下文（context） | `superuser() ? SUSET : USERSET` | 同左 |

所以「`SET` 设不干净、`set_config` 设得干净」这个说法不成立——会话最终状态两者逐位等价，都进 `set_config_option`，来源都是 `PGC_S_SESSION`。差异全在语句形态与名字解析上，分三层。

### 6.2 三层差异

第一层：函数调用本身要过名字解析。`set_config` 是函数，不带限定地写 `SELECT set_config(...)`，这个函数名就按当前 search_path 解析——路径敌对时它自己就能被同名假函数接住。所以习语的第一个要素是 `pg_catalog.` 前缀。它的可靠性来自解析器的硬规则，`namespace.c:finalNamespacePath`：

```c
// src/backend/catalog/namespace.c:4240-4250
	/*
	 * Add any implicitly-searched namespaces to the list.  Note these go on
	 * the front, not the back; also notice that we do not check USAGE
	 * permissions for these.
	 */
	if (!list_member_oid(finalPath, PG_CATALOG_NAMESPACE))
		finalPath = lcons_oid(PG_CATALOG_NAMESPACE, finalPath);

	if (OidIsValid(myTempNamespace) &&
		!list_member_oid(finalPath, myTempNamespace))
		finalPath = lcons_oid(myTempNamespace, finalPath);
```

隐式模式加在路径最前（`lcons`），而且不查 USAGE 权限。无论 path 写了什么，pg_catalog 都会被补进去——`pg_catalog.set_config` 因此在敌对路径下也能解析到系统目录里的那个实现。`SET` 是 utility 语句，目标是个 GUC 名字字面量，不经名字解析，单看这一层 `SET` 并不输。

第二层：可达性。`SET` 进不了 PL/pgSQL 的函数体——语法里没有它的产生式，`DO` 块里写裸 `SET` 直接语法错误，只能绕道 `EXECUTE`。`set_config` 是表达式：`SELECT` 里能带、`DO` 块里能跑、CTE 与驱动端单语句管道里能塞。

函数体内真正被支持的做法是函数声明上的 proconfig 子句，运行时由 `fmgr_security_definer` 应用，`src/backend/utils/fmgr/fmgr.c:fmgr_security_definer`：

```c
// src/backend/utils/fmgr/fmgr.c:713-727
	forthree(lc1, fcache->configNames,
			 lc2, fcache->configHandles,
			 lc3, fcache->configValues)
	{
		GucContext	context = superuser() ? PGC_SUSET : PGC_USERSET;
		GucSource	source = PGC_S_SESSION;
		GucAction	action = GUC_ACTION_SAVE;
		char	   *name = lfirst(lc1);
		config_handle *handle = lfirst(lc2);
		char	   *value = lfirst(lc3);

		(void) set_config_with_handle(name, handle, value,
									  context, source, GetUserId(),
									  action, true, 0, false);
	}
```

proconfig 的赋值同样是 `PGC_S_SESSION` 来源，但 action 是 `GUC_ACTION_SAVE`——调用栈内生效、返回即恢复。注意来源 13 大于 OVERRIDE 的 10：函数 proconfig 理论上能压过 apply worker 那枚钉，代价是这段生效范围严格限于函数调用期间。

第三层：空串语义与归档兼容。这是 pg_dump 选 `set_config` 的自述，`src/bin/pg_dump/pg_dump.c:dumpSearchPath`：

```c
// src/bin/pg_dump/pg_dump.c:3821-3826
	/*
	 * We use set_config(), not a simple "SET search_path" command, because
	 * the latter has less-clean behavior if the search path is empty.  While
	 * that's likely to get fixed at some point, it seems like a good idea to
	 * be as backwards-compatible as possible in what we put into archives.
	 */
```

`SET` 的值要过 `flatten_set_variable_args` 的展开与引号规则（`GUC_LIST_QUOTE` 的列表值就在这条路上），空值与列表值在这条路里有不够干净的边角；`set_config` 直接以字符串参数赋值，空就是空。

写进归档的内容还要跨服务器版本往返（PostgreSQL 7.3 起可用，见 5.1 节 connect.h 注释）。附带一个可读性红利：`is_local` 直接写在第三个参数上，不依赖「这条 SET 在不在事务块里」的上下文推断。

### 6.3 对照图

```mermaid
flowchart LR
    subgraph SETPATH["SET 路径"]
        U1["SET search_path = x<br/>utility 语句"]:::sql
        U2["ExecSetVariableStmt<br/>guc_funcs.c:62"]:::code
        U3["ExtractSetVariableArgs<br/>值经 flatten 展开"]:::code
    end

    subgraph FNPATH["set_config 路径"]
        F1["SELECT pg_catalog.set_config(...)<br/>SQL 函数"]:::sql
        F0["函数名按 search_path 解析<br/>pg_catalog. 前缀护住"]:::warn
        F2["set_config_by_name<br/>guc_funcs.c:363"]:::code
    end

    U1 --> U2 --> U3
    F1 --> F0 --> F2
    U3 --> C["set_config_option<br/>source = PGC_S_SESSION<br/>context = superuser ? SUSET : USERSET"]:::core
    F2 --> C
    C --> G["GUC 生效<br/>会话最终状态逐位等价"]:::ok

    classDef sql fill:#dbeafe,stroke:#1d4ed8,color:#000
    classDef code fill:#f1f5f9,stroke:#475569,color:#000
    classDef warn fill:#fef9c3,stroke:#a16207,color:#000
    classDef core fill:#fce7f3,stroke:#be185d,color:#000
    classDef ok fill:#dcfce7,stroke:#15803d,color:#000
```

两条路殊途同归，分岔点全在**进 C 函数之前**：函数名要不要过解析、值要不要过展开、语句能不能出现在当前位置。

## 7. 两个 CVE 的来历与修复

### 7.1 2018：先把客户端钉上

CVE-2018-1058（`582edc369cd`，2018-02-26，Noah Misch）动了 24 个文件：autovacuum 两个入口加 C 级钉，pg_dump/pg_upgrade/pg_rewind/scripts 全家的连接函数发宏。commit 说明里还有一个具体的注入样例：

> The --table arguments of src/bin/scripts clients have been lax; for example, "vacuumdb -Zt pg_am\;CHECKPOINT" performed a checkpoint. That now fails, but for now, "vacuumdb -Zt 'pg_am(amname);CHECKPOINT'" still performs a checkpoint.

工具的 `--table` 参数没有收紧，`pg_am\;CHECKPOINT` 能把分号后的语句一起送进服务端。修复路径是让 `regclassin` 在空路径下解释参数，把表名先变成限定名（`src/bin/scripts/common.c` 的注释记着这套做法），再拼进语句。

同日 Tom Lane 的 `a8fc37a6381` 点破了另一个讽刺：pg_dump 旧习语 `SET search_path = foo, pg_catalog`（dump 模式 foo 里的对象时临时切路径）本身就是漏洞——

> functions and operators in schema "foo" could capture references meant to refer to pg_catalog entries, both in the queries issued by pg_dump and those issued during the subsequent restore run.

这一轮把 pg_dump 改成全程不再动态切路径，CREATE 命令一律写限定名，归档版本号随之升级。

用户态代码（`pg_index.indexprs`、`pg_extension_config_dump()`）里若有非限定名，升级后会报 "does not exist" 或 "no schema has been selected to create in"——commit 原文就提醒升级后盯服务器日志里的这两类报错。

报错的出处可以直接看代码，`src/backend/catalog/namespace.c:RangeVarGetCreationNamespace`：

```c
// src/backend/catalog/namespace.c:700-704
		namespaceId = activeCreationNamespace;
		if (!OidIsValid(namespaceId))
			ereport(ERROR,
					(errcode(ERRCODE_UNDEFINED_SCHEMA),
					 errmsg("no schema has been selected to create in")));
```

空路径下没有默认创建模式，`activeCreationNamespace` 无效，未限定 CREATE 直接报错。这类日志是「库里的用户代码在空路径下解析失败」的信号，不是 bug。

### 7.2 2020：复制链路补进来

两年后 CVE-2020-14349（`dd5d9951618`，2020-08-10，Noah Misch）把同一套钉法补进逻辑复制——apply worker 的 C 级钉与 walsender 的远程 SQL 钉都是这个 commit 加的，回补到 v10（逻辑复制的诞生版本）。commit 原文给出威胁模型：

> Today, a malicious user of a publisher or subscriber database can invoke arbitrary SQL functions under an identity running replication, often a superuser.

与 2018 年那句话对照，变的只有执行身份：客户端工具换成了复制进程。修复本身很小（3 个文件、27 行），但后续演化不断。

钉子随 `02c1b64fb15` 覆盖到并行 apply 与 tablesync worker；远程钉的条件随 `b3f6b14cf48`（2024-02-29）从 `if (logical)` 放宽到 `!replication || logical`，把槽同步连接也圈进来。

两个 CVE 相隔两年，同一作者、同一句修复习语——复制链路是这条加固线上最后一个补上的环节。

### 7.3 2026：入口换成连接串

第 4 节的 CVE-2026-14661 是这条线的第三个节点。它不碰 search_path，但攻的是同一个模式——「订阅端替对端会话设定环境」的入口。

连接选项校验（`780809ba636`）之后，`walrcv_connect` 对 `primary_conninfo` 留了一个例外（`src/backend/replication/libpqwalreceiver/libpqwalreceiver.c:libpqrcv_connect`）：物理复制的 `PrimaryConnInfo` 仍允许任意参数，因为那归 DBA 管。

三个 CVE 连起来看，这条加固线的方法论没变：收紧入口，宁可失败。

## 8. 还剩什么没防住

### 8.1 pg_temp 不被降级

connect.h 注释自己承认的例外："This does not demote pg_temp"。机制在 6.2 节引过的 `finalNamespacePath` 里：pg_temp 在 pg_catalog 之后又 `lcons` 了一次，压到最前。

只要本会话建过临时对象（`myTempNamespace` 有效），有效的解析序就是 `[pg_temp, pg_catalog, ...]`，temp 里的对象能遮蔽 pg_catalog。空路径挡不住它，因为 temp 不靠路径次序进解析——它是隐式前置的。

这条规则对前端工具无害：整条连接归自己管，temp 也是自己建的。在 SECURITY DEFINER 函数里就不一样了：函数跑在调用者的会话里，调用者先建好临时对象再调函数，就能遮蔽 definer 意图引用的内置对象。所以安全函数的标准姿势不是这句宏，而是函数声明上的 proconfig：

```sql
CREATE FUNCTION f() ... SECURITY DEFINER
  SET search_path = pg_catalog, pg_temp;
```

proconfig 的生效机制就是 6.2 节的 `fmgr_security_definer`：`PGC_S_SESSION` 来源、`GUC_ACTION_SAVE` 作用域。它把 pg_temp 显式排到最后，且只在函数调用期间生效——5.4 节的 `RestrictSearchPath` 用的是同一个形状。

### 8.2 SQL 层的天花板与 apply 会话的现实

SQL 层最硬的来源只有 `PGC_S_SESSION`（13）。比 13 更高的来源不存在，但 13 本身能翻 OVERRIDE 的钉：会话里任何一条 `SET` 都赢。apply worker 的会话没有 SQL 入口，可它执行用户代码——触发器体里的 SQL 就在会话里跑，理论上能把路径改回去。

这层现实不构成新的升级通道：触发器本来就跑在订阅者所有者身份下，改路径不给它新增权限；钉子要防的是那些「作者与执行者不是同一人」的代码路径，比如发布端定义的索引表达式在订阅端求值。

攻击者自己写的触发器，等价于已经拿到了那个会话的执行权——那是另一个问题（订阅者所有者与表所有者的权限分离），search_path 不是它的解。

### 8.3 没被钉到的会话

宏只覆盖「代码替你连」的场景。自己手工 `pg_create_logical_replication_slot()` 的普通 SQL 会话、psql、pgbench 都不在名单里——psql 是交互工具，连接期路径由用户自己定，文档的立场就是留给用户。谁连上、谁执行，谁就该自己发一遍宏；这是习语的边界，不是它的缺陷。

## 9. 速查表与下一篇

把全文的攻击面与钉法收进一张表，读的时候可以对着源码逐行核：

| 会话 | 钉在哪 | 钉法 | 防住什么 | 遗留风险 |
| --- | --- | --- | --- | --- |
| 订阅端 leader / 并行 apply / tablesync worker | `worker.c`，`InitializeLogRepWorker` 内 | C 级 `SetConfigOption`，`PGC_S_OVERRIDE` | `ALTER ROLE` 连接期来源、执行期间接解析；`RESET` 只回空串 | 会话内用户代码（触发器）理论上可 `SET` 翻钉，但无新增权限可拿 |
| 发布端 walsender 会话（逻辑复制连接） | `libpqwalreceiver.c:libpqrcv_connect`，订阅端连接时发宏 | 远程 SQL，`set_config`，`PGC_S_SESSION` | tablesync 查询里未限定函数（`pg_get_replica_identity_index` 等）落不到 public 假函数 | 只对订阅端发起的连接生效 |
| 发布端会话（槽同步连接） | 同上，`!replication` 分支（2024-02 `b3f6b14cf48` 起覆盖） | 远程 SQL | 槽同步期间对端会话的运算符重定向 | 同上 |
| 发布端会话的输出格式 | `libpqrcv_connect`，conninfo `options` 强制 GUC | 启动包参数 | `datestyle` 等格式歧义，非安全钉 | 连接选项曾是升级入口，2026 年 `780809ba636` 起校验白名单 |
| autovacuum worker | `autovacuum.c:AutoVacWorkerMain` | C 级 `PGC_S_OVERRIDE` | 索引表达式求值时的重定向（另有 `SECURITY_RESTRICTED_OPERATION` 沙箱双保险） | pg_temp 不降级；`SECURITY DEFINER` 场景须用函数级 proconfig（见 8.1） |
| 前端工具（pg_dump 全家） | 各连接函数发宏（`connectdb.c:ConnectDatabase` 等 8 处） | 远程 SQL | 工具身份（常 superuser）被同名函数捕获 | `SECURITY DEFINER` 场景不适用，须用函数级 proconfig |

理解了这六行的钉法分布，顺着知识树往下就是 L14.1 的下一组——事务重组：ReorderBuffer 怎么把零散变更拼回事务，看[逻辑复制：事务重组与 ReorderBuffer](../postgresql-logical-replication-reorderbuffer-transaction/index.md)。

其余三个方向按需取。解码主链——3.2 节那张时序里 apply worker 的另一端——在[逻辑复制：为什么需要，怎么工作](../learning-path/13-logical-replication.md)。

订阅端 apply worker 的进程模型与执行细节在 L15 的[订阅端 apply 与 DDL 同步](../../L15-replication-apply/learning-path/23-subscription-apply-and-ddl-sync.md)。

表结构元数据的拉取与解析为什么依赖 replica identity，L14 的[逻辑解码：从 WAL 到行级变更](../逻辑解码/index.md)讲了上半场。
