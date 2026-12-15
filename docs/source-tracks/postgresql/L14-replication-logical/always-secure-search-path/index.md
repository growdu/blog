---
description: "逻辑复制的 apply worker 与 walsender 会话为什么把 search_path 钉成空串：pg_catalog.set_config 与 SET 的真实差别、PGC_S_OVERRIDE 的优先级机制，以及 CVE-2018-1058 与 CVE-2020-14349 的威胁模型。"
tldr: "复制进程常以 superuser 身份执行用户代码（解码侧的输出插件、订阅端的索引表达式），非限定名解析给了遮蔽攻击的机会。空路径 + pg_catalog 前缀 + OVERRIDE 级别三层钉死；set_config 与 SET 进的是同一个 C 函数，差别在调用面。"
difficulty: 3
---

# 逻辑复制：always-secure search path

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。逻辑复制会话的 search_path 加固：apply worker 的 `PGC_S_OVERRIDE` 钉法、libpqwalreceiver 对发布端 walsender 会话的 SQL 习语、tablesync 未限定函数的靶子；`set_config` 与 `SET` 的逐层对照，以及 CVE-2018-1058 / CVE-2020-14349 的来历。源码锚定 REL_18_7（`/work/ai/cwork/postgres-rel18_7`），commit 编号出自该树的 git 历史 | 2026-12-15 |

> 本文是 L14 的源码深挖文：讲复制进程的会话安全——发布端 walsender 会话怎么被订阅端「远程钉死」、订阅端 apply worker 怎么在 C 层钉死。订阅端 apply 的完整实现（进程模型、冲突检测）在 L15，解码主链在[主线章](../learning-path/13-logical-replication.md)。锚点句法：`src/...:行号` 均以 REL_18_7 为准。

## 0. 一句话问题

用 pg_dump 导出过库的人都见过这句：

```sql
SELECT pg_catalog.set_config('search_path', '', false);
```

它在 PG 源码里叫 `ALWAYS_SECURE_SEARCH_PATH_SQL`，注释起头就是 "Set always-secure search path"——`grep -rn "always-secure" src/` 能数出十几处命中：pg_dump、pg_upgrade、pg_basebackup、vacuumdb 这些前端工具，autovacuum、复制槽同步 worker，以及本文的主角：逻辑复制的 apply worker 与 walsender 连接。

问题就一句话：**为什么不用 `SET search_path = '';`？** 它们设的是同一个 GUC、同一个值，最后甚至走进同一个 C 函数。如果行为一样，PG 的注释和文档为什么偏偏把前者称为 always-secure？

先把问题倒过来问：这句话在防什么。

## 1. 威胁模型：非限定名解析 + 复制身份

search_path 是**非限定名的解析器**。你写 `SELECT lower(x)`，`lower` 按路径逐个模式找；你写 `a = b`，操作符 `=` 同样按路径找；表名、类型名同理。路径里有谁能建对象，非限定名就可能解析到谁的东西。

CVE-2018-1058 的修复 commit（`582edc369cd`，2018-02-26，Noah Misch）把威胁模型写得很直白：

> a malicious user with CREATE permission on a search_path schema can take control of certain of these clients' queries and invoke arbitrary SQL functions under the client identity, often a superuser. This is exploitable in the default configuration, where all users have CREATE privilege on schema "public".

默认配置里 `public` 对所有用户开放 CREATE——一个普通用户在 public 里放一个与内置函数同名的傀儡函数，就能捕获客户端工具的非限定调用。同批 commit 甚至修了 `vacuumdb -Zt pg_am\;CHECKPOINT` 这种参数注入。

Tom Lane 同日的 pg_dump 重构 commit（`a8fc37a6381`）点破了另一个讽刺：pg_dump 旧习语 `SET search_path = foo, pg_catalog`（dump 模式 foo 里的对象时临时切路径）本身就是漏洞——foo 里的函数和操作符能捕获本该指向 pg_catalog 的引用，dump 与 restore 两头都被打。

**逻辑复制把这个威胁放大了一档**，放大器是执行身份。两年后的 CVE-2020-14349（`dd5d9951618`，2020-08-10，回补到 v10——逻辑复制诞生版）原文：

> Today, a malicious user of a publisher or subscriber database can invoke arbitrary SQL functions under an identity running replication, often a superuser.

发布端和订阅端各有一个靶子，都是「复制身份在跑用户代码」：

- **发布端 walsender 会话**：订阅端 worker 通过复制连接发 SQL 查询（拉表结构、列清单）。`src/backend/replication/logical/tablesync.c:985` 的查询里就有这样的调用：

```sql
-- src/backend/replication/logical/tablesync.c:981-987
  FROM pg_catalog.pg_attribute a
  LEFT JOIN pg_catalog.pg_index i
       ON (i.indexrelid = pg_get_replica_identity_index(%u))
 WHERE a.attnum > 0::pg_catalog.int2
   AND NOT a.attisdropped %s
```

注意讽刺之处：这条查询把 `pg_attribute`、`pg_index`、连 `int2` 都带上了 `pg_catalog.` 前缀，唯独函数 `pg_get_replica_identity_index` 不带——不带的那个名字按 walsender 会话当时的 search_path 解析。在修复之前，发布端任何一个能往 public 建函数的用户，都能让这个名字落到自己的傀儡函数上，在复制身份下执行。

- **订阅端 apply worker**：apply 写行时执行器要为表达式索引构造索引元组，求值的 `pg_index.indexprs` 是**用户代码**。worker.c:4711 的注释点名了它："malicious users can't redirect user code (e.g. pg_index.indexprs)"——订阅端本地用户在 apply worker 的路径上放遮蔽对象，就能重定向这些表达式解析到的函数，而它们跑在订阅者所有者（常常是 superuser）的身份下。

## 2. REL_18_7 的三处钉法

### 2.1 apply worker：C 层的 OVERRIDE 钉

`src/backend/replication/logical/worker.c:4710-4713`：

```c
// src/backend/replication/logical/worker.c:4710-4713
	/*
	 * Set always-secure search path, so malicious users can't redirect user
	 * code (e.g. pg_index.indexprs).
	 */
	SetConfigOption("search_path", "", PGC_SUSET, PGC_S_OVERRIDE);
```

这是后端 C 代码，不是 SQL——它走 `SetConfigOption`，关键在第四个参数 `PGC_S_OVERRIDE`。要读懂它得先看 GUC 赋值的优先级规则，`src/backend/utils/misc/guc.c:3689-3695`：

```c
// src/backend/utils/misc/guc.c:3689-3695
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

来源的枚举值越大越权威（`src/include/utils/guc.h:113-127`）：文件配置(3) < 全局(5) < 库(6) < 用户(7) < 库+用户(8) < 客户端(9) < **OVERRIDE(10)** < 会话(13)。`ALTER ROLE SET search_path` 这类连接期来源是 `PGC_S_DATABASE_USER`(8)，被 10 压住——订阅者所有者就算配了 `ALTER ROLE ... SET search_path = evil`，对 worker 无效。

比 OVERRIDE 更权威的只剩 `PGC_S_SESSION`(13)——也就是一条普通 SQL `SET`。它理论上能翻掉这枚钉子，但 apply worker 的会话**没有任何 SQL 入口**：它不接客户端连接，不跑用户发的 SQL 语句，唯一的 GUC 写入都来自内部 C 代码。钉子防的是「连接期来源」与「执行期用户代码的间接解析」，这两条路都被堵死。

另一个细节在 `src/include/utils/guc.h:88`：来源 ≤ OVERRIDE 的赋值会同时改写 RESET 的默认值——所以连 `RESET search_path` 都只是回到空串，救不回来。

### 2.2 发布端 walsender 会话：订阅端「远程钉死」

apply worker 那枚钉在订阅端。可 2.1 的第一个靶子——tablesync 那条带未限定函数的查询——跑在**发布端** walsender 会话里。谁去钉它？答案在 `src/backend/replication/libpqwalreceiver/libpqwalreceiver.c:277-293`：

```c
// src/backend/replication/libpqwalreceiver/libpqwalreceiver.c:277-293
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
			ereport(ERROR, ...);
		}
		PQclear(res);
	}
```

订阅端在建立逻辑复制连接时，把 `ALWAYS_SECURE_SEARCH_PATH_SQL` 当普通 SQL 发过去——**钉的是对端，即发布端的 walsender 会话**。这就是 CVE-2020-14349 commit 标题里 "apply worker and walsender" 的完整含义：apply worker 在本地 C 层钉，walsender 靠对端发来的 SQL 习语钉。物理复制连接（`replication=true && !logical`）不发——物理流复制不执行 SQL。

CVE-2020-14349 带的回归测试把这个靶子钉成了用例：在发布端 public 里埋一个 `pg_get_replica_identity_index(int) RETURNS regclass LANGUAGE sql AS 'SELECT 1/0'`，注释只有一个词——"shall not call"。修复前它会除零炸掉解码，修复后 walsender 会话路径为空，public 根本不在解析范围内。

### 2.3 同一个宏，全站共用

`src/include/common/connect.h:17-26` 是这句 SQL 的唯一正本：

```c
// src/include/common/connect.h:17-26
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

pg_dump、pg_upgrade、pg_basebackup、vacuumdb 全家、复制槽同步 worker（`slotsync.c`）、autovacuum（`autovacuum.c`）都用它。一段注释里已经埋好了本文第 4 节的两个伏笔：空路径让未限定 CREATE 直接失败（选择不了创建目标）；pg_temp 没被降级——所以它只适合「整条连接归自己管」的场景，SECURITY DEFINER 函数不适用。

## 3. set_config 与 SET：状态等价，调用面不同

把两句话都送进后端，它们殊途同归。`SET` 的执行入口 `ExecSetVariableStmt`（`src/backend/utils/misc/guc_funcs.c:44-64`）与 SQL 函数 `set_config_by_name`（`src/backend/utils/misc/guc_funcs.c:331-370`）最终调用的是**同一个** `set_config_option`，参数逐项对齐：

| 参数 | `SET search_path = x` | `SELECT set_config('search_path','x',v)` |
| --- | --- | --- |
| 值来源（source） | `PGC_S_SESSION` | `PGC_S_SESSION` |
| 作用域（action） | `stmt->is_local ? LOCAL : SET` | `is_local ? LOCAL : SET` |
| 上下文 | `superuser() ? SUSET : USERSET` | 同左 |

所以「`SET` 设不干净、`set_config` 设得干净」这个说法不成立——**会话最终状态两者逐位等价**。差异全在语句形态与名字解析上，分三层：

**第一层：函数调用本身要过名字解析。** `set_config` 是函数，不带限定地写 `SELECT set_config(...)`，这个函数名就按当前 search_path 解析——路径敌对时它自己就能被遮蔽。所以习语的第一个要素是 `pg_catalog.` 前缀，它的可靠性来自解析器的硬规则（`src/backend/catalog/namespace.c:4241-4248`）：隐式模式加在路径**最前**，无论 path 写了什么，pg_catalog 都会被补进去（而且不查 USAGE 权限）。

`SET` 是 utility 语句，目标是个 GUC 名字字面量，不经名字解析——单看安全性 `SET` 并不输；但习语选了函数形态（下一层的原因），前缀就成了必付的代价。

**第二层：SET 进不了函数体。** `SET` 是 utility 语句，PL/pgSQL 的语法（`src/pl/plpgsql/src/pl_gram.y`）里根本没有它的产生式——在 `DO` 块或函数体里写裸 `SET` 直接语法错误，只能绕道 `EXECUTE`。而 `set_config` 是表达式：`SELECT` 里能带、`DO` 块里能跑、CTE 与驱动端单语句管道里能塞。前端工具与 SPI 场景要的正是这个——一句 `SELECT` 走天下。

**第三层：空串语义与归档兼容。** 这是 pg_dump 选 `set_config` 的自述，`src/bin/pg_dump/pg_dump.c:3822-3827`：

```c
// src/bin/pg_dump/pg_dump.c:3822-3827
	/*
	 * We use set_config(), not a simple "SET search_path" command, because
	 * the latter has less-clean behavior if the search path is empty.  While
	 * that's likely to get fixed at some point, it seems like a good idea to
	 * be as backwards-compatible as possible in what we put into archives.
	 */
```

`SET` 的值要过 SET 语法的展开与引号规则（flatten/quoting），空值与列表值在这条路上有不够干净的边角；而 `set_config` 直接以字符串参数赋值，空就是空，写进归档还要跨服务器版本往返（7.3 起可用，见 connect.h 注释）。附带一个可读性红利：is_local 直接写在第三个参数上，不依赖「这条 SET 在不在事务块里」的上下文推断。

## 4. always-secure：三个承诺与一个例外

回到命名。这句 SQL 落地之后，会话拿到三个承诺：

1. **解析面收缩到隐式前缀**：显式路径为空，非限定名只可能解析到被隐式补进来的模式。
2. **fail-closed 的创建目标**：注释原文 "CREATE of an unqualified name will fail, because this selects no creation schema"——路径为空就没有默认创建模式，未限定 CREATE 直接报 "no schema has been selected to create in"。CVE-2020-14349 的 commit 特意提醒升级后盯服务器日志里的这类报错：那是你库里的用户代码（索引表达式、扩展回调）在空路径下解析失败的信号，不是 bug。
3. **连接内持续**：`is_local=false`，事务回滚也掀不掉，整条连接有效。

和一个例外，还是 connect.h 注释自己承认的：**"This does not demote pg_temp"**。隐式前缀的次序在 `src/backend/catalog/namespace.c:4241-4248`：

```c
// src/backend/catalog/namespace.c:4241-4248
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

pg_catalog 先 `lcons` 到最前，pg_temp 再 `lcons` **压到它上面**——只要本会话建过临时对象，有效的解析序就是 `[pg_temp, pg_catalog, ...]`，temp 里的对象能遮蔽 pg_catalog。这条规则对前端工具无害（整条连接归自己管，temp 也是自己建的），但在 SECURITY DEFINER 函数里是致命的：函数运行在调用者的会话里，调用者先建好临时对象再调函数，就能遮蔽 definer 意图引用的内置对象。所以安全函数的标准姿势不是这句习语，而是在函数上声明 proconfig，把 pg_temp 显式排到后面：

```sql
CREATE FUNCTION f() ... SECURITY DEFINER
  SET search_path = pg_catalog, pg_temp;
```

这就是注释里 "suitable where we control the entire FE/BE connection but not suitable in SECURITY DEFINER functions" 的完整机制。

还有一层别误读：**"always" 是「整条连接内持续」，不是「永久」**。它是会话级赋值，连接断开即失效——所以每条连接都要发一遍：前端工具连上先执行宏，libpqwalreceiver 每条逻辑连接发一次。持久性那档的钉法是 2.1 的 `PGC_S_OVERRIDE`，那是后端内部代码才有的特权，SQL 层最硬也只能到 `PGC_S_SESSION`。

## 5. 结尾：带走的产物与下一篇

带走三样：**三处钉法**（apply worker 的 C 级 OVERRIDE 钉、libpqwalreceiver 对发布端会话的远程 SQL 钉、tablesync 那条「漏网」未限定函数靠对端会话已钉而安全）；**set_config 与 SET 的三层差异**（名字解析、可达性、空串语义——状态等价，形态不等价）；**一个例外**（pg_temp 不降级，SECURITY DEFINER 函数要走 `pg_catalog, pg_temp` 的函数级声明）。

要继续往深走：

- 解码到 apply 的主线全景（输出插件在 walsender 会话里怎么跑），看[逻辑复制：为什么需要，怎么工作](../learning-path/13-logical-replication.md)；
- 订阅端 apply worker 的进程模型与执行细节（本文 2.1 那个会话里发生的日常），看[订阅端 apply 与 DDL 同步](../../L15-replication-apply/learning-path/23-subscription-apply-and-ddl-sync.md)；
- 表结构元数据的拉取与解析为什么依赖 replica identity，L14 的[逻辑解码：从 WAL 到行级变更](../逻辑解码/index.md)讲了上半场。
