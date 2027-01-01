---
description: "以一条 CREATE TABLE 为样本走完 DDL 对象名的解析链：RangeVar 三个字段、search_path 的 OID 化与双层缓存、创建与查找两套策略，直到 pg_class 元组、8KB 页与磁盘文件。"
---

# search_path：一条 DDL 的解析与落盘

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 基于 PostgreSQL 18.7 源码（本机 `/work/ai/cwork/postgres-rel18_7`，文中引用的行号与代码块全部按这棵树核验）梳理一条 `CREATE TABLE` 的完整链路：对象名怎么变成 `RangeVar`、`search_path` 怎么变成一张 OID 列表、创建与查找为什么是两套策略、解析结果怎么一路写进 `pg_class` 的页、WAL 与磁盘文件 | 2026-12-13 |

`CREATE TABLE orders (id int);`

这条语句只有五个词，后端却要在其中回答两个问题：

1. `orders` 归哪个 schema？——它没写 schema 限定名，答案藏在 `search_path` 里；
2. 这个「归」最终变成了磁盘上的什么东西？

多数材料停在第一个问题的门口：`search_path` 是个字符串，读完就走了。
但字符串不参与决策——真正参与决策的是一张**惰性计算的 OID 列表**，
它按（路径字符串，角色）缓存、被目录变更广播打断、创建和查找走的是
两套不同的挑选规则。而第二个问题的答案更让人意外：
这条 DDL 的最终产物里，**磁盘文件几乎是空的**——一个 8KB 的页都还没有，
真正记录「orders 这个表存在、它属于哪个 schema」的，是另一张表
（`pg_class`）里的一行元组，连同它自己的一页文件和一条 WAL 记录。

本文假设你已经会写 `CREATE TABLE`、看过 `SHOW search_path` 的输出，
知道 `pg_class`、`pg_namespace` 是系统目录（system catalog）；
不需要读过 catalog 模块的代码。文中每一处引用都给出 `文件:行号`，
代码块与源码逐字一致。

---

## 一、对象名只有三种形态，落在 RangeVar 的三个字段

语法层先给结论：PostgreSQL 里任何对象名的合法写法只有三种——
`rel`、`schema.rel`、`db.schema.rel`（最后一种只允许当前数据库，
写了别的一律报错）。文法把这些区分吃干净之后，
剩下的工作都交给同一个结构：

```c
// src/backend/parser/gram.y:17309-17318
qualified_name:
			ColId
				{
					$$ = makeRangeVar(NULL, $1, @1);
				}
			| ColId indirection
				{
					$$ = makeRangeVarFromQualifiedName($1, $2, @1, yyscanner);
				}
		;
```

`indirection` 是点号链：一个点就是 `schema.rel`，两个点就是 `db.schema.rel`。
两种形态都收敛到 `makeRangeVar*`，产出 `RangeVar`
（文法定义在 `src/backend/parser/gram.y`，`makeRangeVar` 的三个参数
分别是 catalog、schema、对象名）：

```c
// src/include/nodes/primnodes.h:72-96
typedef struct RangeVar
{
	NodeTag		type;

	/* the catalog (database) name, or NULL */
	char	   *catalogname;

	/* the schema name, or NULL */
	char	   *schemaname;

	/* the relation/sequence name */
	char	   *relname;

	/* expand rel by inheritance? recursively act on children? */
	bool		inh;

	/* see RELPERSISTENCE_* in pg_class.h */
	char		relpersistence;

	/* table alias & optional column aliases */
	Alias	   *alias;

	/* token location, or -1 if unknown */
	ParseLoc	location;
} RangeVar;
```

`CREATE TABLE` 的产生式把 `RangeVar` 装进 `CreateStmt`，
顺手把 `CREATE TEMP TABLE` 里的 TEMP 折进 `relpersistence` 字段
（`src/backend/parser/gram.y:makeNode`）：

```c
// src/backend/parser/gram.y:3612-3630
CreateStmt:	CREATE OptTemp TABLE qualified_name '(' OptTableElementList ')'
			OptInherit OptPartitionSpec table_access_method_clause OptWith
			OnCommitOption OptTableSpace
				{
					CreateStmt *n = makeNode(CreateStmt);

					$4->relpersistence = $2;
					n->relation = $4;
					n->tableElts = $6;
					n->inhRelations = $8;
					n->partspec = $9;
					n->ofTypename = NULL;
					n->constraints = NIL;
					n->accessMethod = $10;
					n->options = $11;
					n->oncommit = $12;
					n->tablespacename = $13;
					n->if_not_exists = false;
					$$ = (Node *) n;
```

三种写法与字段的对应关系：

| SQL 写法 | catalogname | schemaname | 后续解析方式 |
| --- | --- | --- | --- |
| `orders` | NULL | NULL | 走 `search_path`，按位置挑 |
| `sales.orders` | NULL | `sales` | 不走路径，直接查 `sales` |
| `mydb.sales.orders` | `mydb` | `sales` | 先比数据库名，不等就报错 |

```mermaid
flowchart LR
    A1["orders"] --> R1["RangeVar<br/>schemaname=NULL<br/>relname=orders"]
    A2["sales.orders"] --> R2["RangeVar<br/>schemaname=sales<br/>relname=orders"]
    A3["mydb.sales.orders"] --> R3["RangeVar<br/>catalogname=mydb<br/>schemaname=sales"]
    R1 --> B1["遍历 search_path"]
    R2 --> B2["精确查一个 schema"]
    R3 --> B3["先比数据库名"]
```

值得注意的字段是 `relpersistence`：它决定「临时表特例」是否生效，
后面第四节会看到，它的值可以反过来被解析过程改写
（`CREATE TEMP TABLE` 省略 `pg_temp.` 前缀时，解析会把命中的
临时 schema 再写回这个字段）。

---

## 二、CREATE TABLE 的语义分析发生在 ProcessUtility 里

第一个容易被直觉带偏的地方：`CREATE TABLE` 这类 utility 语句
**不做** DML 那套「parse analysis → planner」的流水线。

`transformStmt()` 的 switch 只处理可优化的语句
（`src/backend/parser/analyze.c:transformStmt` 的那些 case），
utility 语句落到 default 分支，被原样包进一条 `CMD_UTILITY` 的 Query。

名字解析要访问系统目录、要查 ACL、还可能顺手创建临时 schema——
这些都要求「已经在事务里、已经能读目录」。所以解析被推迟到
`ProcessUtility` 内部。`ProcessUtilitySlow()` 的 switch 撞到
`T_CreateStmt` 时才调真正的语义分析：

```c
// src/backend/tcop/utility.c:1136-1144
			case T_CreateStmt:
			case T_CreateForeignTableStmt:
				{
					List	   *stmts;
					RangeVar   *table_rv = NULL;

					/* Run parse analysis ... */
					stmts = transformCreateStmt((CreateStmt *) parsetree,
												queryString);
```

`transformCreateStmt()`（`src/backend/parser/parse_utilcmd.c:transformCreateStmt`）
做的第一件事就是解析创建位置：

```c
// src/backend/parser/parse_utilcmd.c:179-190
	/*
	 * Look up the creation namespace.  This also checks permissions on the
	 * target namespace, locks it against concurrent drops, checks for a
	 * preexisting relation in that namespace with the same name, and updates
	 * stmt->relation->relpersistence if the selected namespace is temporary.
	 */
	setup_parser_errposition_callback(&pcbstate, pstate,
									  stmt->relation->location);
	namespaceid =
		RangeVarGetAndCheckCreationNamespace(stmt->relation, NoLock,
											 &existing_relid);
	cancel_parser_errposition_callback(&pcbstate);
```

这段注释一口气列了四件事：解析 namespace、查权限、锁住防并发删除、
检查同名冲突。全文链路是：

```mermaid
sequenceDiagram
    participant P as gram.y 原始树
    participant U as ProcessUtilitySlow
    participant T as transformCreateStmt
    participant N as RangeVarGetAndCheckCreationNamespace
    participant R as DefineRelation
    participant H as heap_create_with_catalog
    P->>U: CreateStmt(RangeVar: relname=orders)
    U->>T: transformCreateStmt
    T->>N: 解析创建 schema + 权限 + 锁
    N-->>T: namespaceid, existing_relid
    T-->>U: 展开后的语句清单
    U->>R: DefineRelation(cstmt)
    R->>H: heap_create_with_catalog
    H-->>U: 表的 OID
```

从这里开始，`namespaceid` 就是这条 DDL 的「schema 答案」——
一个 `Oid`，不再是字符串。它怎么算出来的，是接下来两节的内容。

---

## 三、search_path 怎么变成一张 OID 列表

### 3.1 GUC 只是文本，赋值钩子只做一件事

`search_path` 在 GUC 表里的定义
（`src/backend/utils/misc/guc_tables.c:ConfigureNamesString`）：

```c
// src/backend/utils/misc/guc_tables.c:4516-4525
	{
		{"search_path", PGC_USERSET, CLIENT_CONN_STATEMENT,
			gettext_noop("Sets the schema search order for names that are not schema-qualified."),
			NULL,
			GUC_LIST_INPUT | GUC_LIST_QUOTE | GUC_EXPLAIN | GUC_REPORT
		},
		&namespace_search_path,
		"\"$user\", public",
		check_search_path, assign_search_path, NULL
	},
```

默认值是 `"$user", public`。`SET search_path = ...` 之后发生什么？
`assign_search_path` 的答案出人意料地轻：

```c
// src/backend/catalog/namespace.c:4737-4752
assign_search_path(const char *newval, void *extra)
{
	/* don't access search_path during bootstrap */
	Assert(!IsBootstrapProcessingMode());

	/*
	 * We mark the path as needing recomputation, but don't do anything until
	 * it's needed.  This avoids trying to do database access during GUC
	 * initialization, or outside a transaction.
	 *
	 * This does not invalidate the search path cache, so if this value had
	 * been previously set and no syscache invalidations happened,
	 * recomputation may not be necessary.
	 */
	baseSearchPathValid = false;
}
```

只把 `baseSearchPathValid` 置为 false。真正的计算发生在**下一次
有人要解析名字**的时候——这就是「惰性」：`SHOW search_path` 永远
不会触发目录访问。

### 3.2 recomputeNamespacePath：一代缓存

计算入口是 `recomputeNamespacePath()`
（`src/backend/catalog/namespace.c:recomputeNamespacePath`）：

```c
// src/backend/catalog/namespace.c:4315-4367
recomputeNamespacePath(void)
{
	Oid			roleid = GetUserId();
	bool		pathChanged;
	const SearchPathCacheEntry *entry;

	/* Do nothing if path is already valid. */
	if (baseSearchPathValid && namespaceUser == roleid)
		return;

	entry = cachedNamespacePath(namespace_search_path, roleid);

	if (baseCreationNamespace == entry->firstNS &&
		baseTempCreationPending == entry->temp_missing &&
		equal(entry->finalPath, baseSearchPath))
	{
		pathChanged = false;
	}
	else
	{
		MemoryContext oldcxt;
		List	   *newpath;

		pathChanged = true;

		/* Must save OID list in permanent storage. */
		oldcxt = MemoryContextSwitchTo(TopMemoryContext);
		newpath = list_copy(entry->finalPath);
		MemoryContextSwitchTo(oldcxt);

		/* Now safe to assign to state variables. */
		list_free(baseSearchPath);
		baseSearchPath = newpath;
		baseCreationNamespace = entry->firstNS;
		baseTempCreationPending = entry->temp_missing;
	}

	/* Mark the path valid. */
	baseSearchPathValid = true;
	namespaceUser = roleid;

	/* And make it active. */
	activeSearchPath = baseSearchPath;
	activeCreationNamespace = baseCreationNamespace;
	activeTempCreationPending = baseTempCreationPending;

	/*
	 * Bump the generation only if something actually changed.  (Notice that
	 * what we compared to was the old state of the base path variables.)
	 */
	if (pathChanged)
		activePathGeneration++;
}
```

两层缓存各管一件事：

| 状态 | 内容 | 失效条件 |
| --- | --- | --- |
| `SearchPathCache` 哈希表 | 按（路径文本，角色 OID）缓存的最终 OID 列表 | 目录变更广播 |
| `baseSearchPathValid` 标志 | 当前会话拿到的列表还作不作数 | GUC 重设、目录广播、角色切换 |

`activePathGeneration` 只在列表真的变了时递增——外层的执行器
（比如缓存了搜索路径的 prepared statement）靠它判断要不要重新解析。

### 3.3 文本变 OID：三个特例分支

`preprocessNamespacePath()` 把路径文本拆成名字列表再逐个换 OID
（`src/backend/catalog/namespace.c:preprocessNamespacePath` 起）。三个分支里，
两个是字符串特例——`$user` 和 `pg_temp` 在 `pg_namespace`
里并不叫这两个名字：

```c
// src/backend/catalog/namespace.c:4155-4195
		if (strcmp(curname, "$user") == 0)
		{
			/* $user --- substitute namespace matching user name, if any */
			HeapTuple	tuple;

			tuple = SearchSysCache1(AUTHOID, ObjectIdGetDatum(roleid));
			if (HeapTupleIsValid(tuple))
			{
				char	   *rname;

				rname = NameStr(((Form_pg_authid) GETSTRUCT(tuple))->rolname);
				namespaceId = get_namespace_oid(rname, true);
				ReleaseSysCache(tuple);
				if (OidIsValid(namespaceId) &&
					object_aclcheck(NamespaceRelationId, namespaceId, roleid,
									ACL_USAGE) == ACLCHECK_OK)
					oidlist = lappend_oid(oidlist, namespaceId);
			}
		}
		else if (strcmp(curname, "pg_temp") == 0)
		{
			/* pg_temp --- substitute temp namespace, if any */
			if (OidIsValid(myTempNamespace))
				oidlist = lappend_oid(oidlist, myTempNamespace);
			else
			{
				/* If it ought to be the creation namespace, set flag */
				if (oidlist == NIL)
					*temp_missing = true;
			}
		}
		else
		{
			/* normal namespace reference */
			namespaceId = get_namespace_oid(curname, true);
			if (OidIsValid(namespaceId) &&
				object_aclcheck(NamespaceRelationId, namespaceId, roleid,
								ACL_USAGE) == ACLCHECK_OK)
				oidlist = lappend_oid(oidlist, namespaceId);
		}
	}
```

三个分支共同的过滤条件是 `ACL_USAGE`：不存在、或者当前角色
没有 USAGE 权限的 schema，直接从列表里消失——不报错。
`search_path` 里写一个不存在的 schema 是合法的，
合法的原因就是这一行 `get_namespace_oid(curname, true)`（missing_ok）。

### 3.4 finalNamespacePath：去重、前插、记下创建位

显式列表加工完，`finalNamespacePath()`
（`src/backend/catalog/namespace.c:finalNamespacePath`）做最后一道整形：

```c
// src/backend/catalog/namespace.c:4214-4253
finalNamespacePath(List *oidlist, Oid *firstNS)
{
	List	   *finalPath = NIL;
	ListCell   *lc;

	foreach(lc, oidlist)
	{
		Oid			namespaceId = lfirst_oid(lc);

		if (!list_member_oid(finalPath, namespaceId))
		{
			if (InvokeNamespaceSearchHook(namespaceId, false))
				finalPath = lappend_oid(finalPath, namespaceId);
		}
	}

	/*
	 * Remember the first member of the explicit list.  (Note: this is
	 * nominally wrong if temp_missing, but we need it anyway to distinguish
	 * explicit from implicit mention of pg_catalog.)
	 */
	if (finalPath == NIL)
		*firstNS = InvalidOid;
	else
		*firstNS = linitial_oid(finalPath);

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

	return finalPath;
}
```

三个动作，顺序敏感：

1. 去重 + 跑一遍搜索钩子（扩展可以在这里剔除元素）；
2. **在**前插之前**记下 `*firstNS`——显式列表的第一个成员**。
   这个变量就是「默认创建 schema」的原始候选；
3. `pg_catalog` 和临时 schema 前插到队首（不查权限）——
   它们保证内建函数、内建类型总是可见，但不参与 `firstNS`。

`pg_catalog`、`pg_toast`、`public` 三个 schema 不是运行时创建的，
initdb 引导数据里就写死了 OID
（`src/include/catalog/pg_namespace.dat`）：

```c
// src/include/catalog/pg_namespace.dat:15-24
{ oid => '11', oid_symbol => 'PG_CATALOG_NAMESPACE',
  descr => 'system catalog schema',
  nspname => 'pg_catalog', nspacl => '_null_' },
{ oid => '99', oid_symbol => 'PG_TOAST_NAMESPACE',
  descr => 'reserved schema for TOAST tables',
  nspname => 'pg_toast', nspacl => '_null_' },
# update dumpNamespace() if changing this descr
{ oid => '2200', oid_symbol => 'PG_PUBLIC_NAMESPACE',
  descr => 'standard public schema',
  nspname => 'public', nspowner => 'pg_database_owner', nspacl => '_null_' },
```

`pg_namespace` 的行结构本身只有四列
（`src/include/catalog/pg_namespace.h:CATALOG`）：`oid`、`nspname`、
`nspowner`、`nspacl`。

名字到 OID 的换算走 `NAMESPACENAME` 这个 syscache
（`src/include/catalog/pg_namespace.h:NamespaceCreate` 的 `MAKE_SYSCACHE`，
底层是 `pg_namespace_nspname_index` 唯一索引）。

### 3.5 目录一变，缓存就作废

`InitializeSearchPath()` 在后端起来时注册四个 syscache 回调
（`src/backend/catalog/namespace.c:InitializeSearchPath`）：
`NAMESPACEOID`、`AUTHOID`、`AUTHMEMROLEMEM`、`DATABASEOID`。

任何一个触发，回调只做一件事
（`src/backend/catalog/namespace.c:InvalidationCallback`）：

```c
// src/backend/catalog/namespace.c:4820-4829
InvalidationCallback(Datum arg, int cacheid, uint32 hashvalue)
{
	/*
	 * Force search path to be recomputed on next use, also invalidating the
	 * search path cache (because namespace names, ACLs, or role names may
	 * have changed).
	 */
	baseSearchPathValid = false;
	searchPathCacheValid = false;
}
```

所以「别的会话里有人 `CREATE SCHEMA` / `ALTER ROLE` / `GRANT`」
都会让本会话的下一次名字解析重新算一遍。第六节会回到这个机制——
它同样是「其他会话什么时候能看到新表」的答案。

```mermaid
flowchart TB
    A["search_path 文本<br/>#quot;$user#quot;, public"] --> B["SplitIdentifierString 拆名"]
    B --> C1{"$user"}
    B --> C2{"pg_temp"}
    B --> C3{"普通名字"}
    C1 --> D1["按角色名查 pg_namespace"]
    C2 --> D2["已初始化→myTempNamespace<br/>未初始化→temp_missing 标记"]
    C3 --> D3["NAMESPACENAME syscache 查 OID"]
    D1 --> E{"存在且 USAGE 通过?"}
    D3 --> E
    E -- 否 --> F["静默丢弃"]
    E -- 是 --> G["oidlist 去重 + 钩子过滤"]
    G --> H["firstNS = 显式第一项"]
    G --> I["前插 pg_catalog / temp"]
    H --> J["activeCreationNamespace"]
    I --> K["activeSearchPath: OID 列表"]
```

---

## 四、创建方向：第一个「能建」的 schema

拿一张就绪的 OID 列表，`CREATE TABLE` 怎么选 schema？
`RangeVarGetCreationNamespace()`
（`src/backend/catalog/namespace.c:RangeVarGetCreationNamespace`）给出了全部规则：

```c
// src/backend/catalog/namespace.c:653-710
Oid
RangeVarGetCreationNamespace(const RangeVar *newRelation)
{
	Oid			namespaceId;

	/*
	 * We check the catalog name and then ignore it.
	 */
	if (newRelation->catalogname)
	{
		if (strcmp(newRelation->catalogname, get_database_name(MyDatabaseId)) != 0)
			ereport(ERROR,
					(errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
					 errmsg("cross-database references are not implemented: \"%s.%s.%s\"",
							newRelation->catalogname, newRelation->schemaname,
							newRelation->relname)));
	}

	if (newRelation->schemaname)
	{
		/* check for pg_temp alias */
		if (strcmp(newRelation->schemaname, "pg_temp") == 0)
		{
			/* Initialize temp namespace */
			AccessTempTableNamespace(false);
			return myTempNamespace;
		}
		/* use exact schema given */
		namespaceId = get_namespace_oid(newRelation->schemaname, false);
		/* we do not check for USAGE rights here! */
	}
	else if (newRelation->relpersistence == RELPERSISTENCE_TEMP)
	{
		/* Initialize temp namespace */
		AccessTempTableNamespace(false);
		return myTempNamespace;
	}
	else
	{
		/* use the default creation namespace */
		recomputeNamespacePath();
		if (activeTempCreationPending)
		{
			/* Need to initialize temp namespace */
			AccessTempTableNamespace(true);
			return myTempNamespace;
		}
		namespaceId = activeCreationNamespace;
		if (!OidIsValid(namespaceId))
			ereport(ERROR,
					(errcode(ERRCODE_UNDEFINED_SCHEMA),
					 errmsg("no schema has been selected to create in")));
	}

	/* Note: callers will check for CREATE rights when appropriate */

	return namespaceId;
}
```

四条分支，对应四种写法：

| 写法 | 走哪条 | 落点 |
| --- | --- | --- |
| `CREATE TABLE sales.orders` | 精确分支：`get_namespace_oid` | 指定的 schema（不查 USAGE，只要求它存在） |
| `CREATE TABLE pg_temp.orders` | `pg_temp` 别名 | 当前会话的临时 schema |
| `CREATE TEMP TABLE orders` | persistence 分支 | 临时 schema |
| `CREATE TABLE orders` | 默认分支 | `activeCreationNamespace`——即 `firstNS` |

默认分支就是「未限定名 + 非临时」的主流场景：
创建位置 = 显式路径的第一个成员。

注意这个落点**不是** `activeSearchPath` 的第一个成员——
`pg_catalog` 和 temp 是隐式前插的，不进 `firstNS`。
这就是为什么默认配置下普通用户 `CREATE TABLE` 落在 `public` 而不是
`pg_catalog`。

反过来，如果有人显式把 `pg_temp` 写进 `search_path`
（比如 `SET search_path = pg_temp, public`），`firstNS` 就是临时
schema——未限定名的 `CREATE TABLE` 会悄悄变成临时表，
这是注释里「nominally wrong if temp_missing」承认的既定行为。

`no schema has been selected to create in` 这个经典报错就出自
`src/backend/catalog/namespace.c:RangeVarGetCreationNamespace`：显式列表为空
（全部被 ACL 过滤掉）时，`firstNS` 是 `InvalidOid`。

权限检查不在这一层。`RangeVarGetAndCheckCreationNamespace()`
（`src/backend/catalog/namespace.c:RangeVarGetAndCheckCreationNamespace` 起）在拿到候选之后
做 `ACL_CREATE` 检查并加锁：

```c
// src/backend/catalog/namespace.c:769-795
	for (;;)
	{
		AclResult	aclresult;

		inval_count = SharedInvalidMessageCounter;

		/* Look up creation namespace and check for existing relation. */
		nspid = RangeVarGetCreationNamespace(relation);
		Assert(OidIsValid(nspid));
		if (existing_relation_id != NULL)
			relid = get_relname_relid(relation->relname, nspid);
		else
			relid = InvalidOid;

		/*
		 * In bootstrap processing mode, we don't bother with permissions or
		 * locking.  Permissions might not be working yet, and locking is
		 * unnecessary.
		 */
		if (IsBootstrapProcessingMode())
			break;

		/* Check namespace permissions. */
		aclresult = object_aclcheck(NamespaceRelationId, nspid, GetUserId(), ACL_CREATE);
		if (aclresult != ACLCHECK_OK)
			aclcheck_error(aclresult, OBJECT_SCHEMA,
						   get_namespace_name(nspid));
```

`for (;;)` 是失效重试循环：`SharedInvalidMessageCounter` 记下查找开始时
已处理过的失效消息数，如果取锁期间又来了一批（别的会话正在删这个
schema 或建同名表），整个查找重新来一遍，直到「答案稳定」才返回。

同时它已经替上层查好了 `existing_relid`——`transformCreateStmt` 拿它
实现 `IF NOT EXISTS`（同名表存在时发 NOTICE 并返回空清单，
`src/backend/parser/parse_utilcmd.c:transformCreateStmt`）。

入口处又把 `RangeVarGetAndCheckCreationNamespace()` 跑了一遍
（`src/backend/commands/tablecmds.c:DefineRelation`）。重复解析不是浪费：
第二次解析发生在列定义、继承、分区都展开完之后，此时再锁一次
namespace、再校验一遍 persistence，中间这条 DDL 可能等过锁。

显式分支（对象名带 schema）：

```mermaid
flowchart LR
    A["对象名带 schemaname"] --> B{"名字是 pg_temp?"}
    B -- 是 --> T1["初始化并返回<br/>临时 schema"]
    B -- 否 --> D["get_namespace_oid<br/>NAMESPACENAME syscache"]
    D --> E{"schema 存在?"}
    E -- 否 --> X0["报错 UNDEFINED_SCHEMA"]
    E -- 是 --> J["ACL_CREATE 检查<br/>+ 锁 schema"]
```

默认分支（未限定名）：

```mermaid
flowchart LR
    A["未限定名且非 TEMP"] --> F["recomputeNamespacePath"]
    F --> G{"activeTempCreationPending?"}
    G -- 是 --> T1["初始化并返回<br/>临时 schema"]
    G -- 否 --> H["activeCreationNamespace<br/>= firstNS"]
    H --> I{"OID 有效?"}
    I -- 否 --> X1["报错: no schema has been<br/>selected to create in"]
    I -- 是 --> J["ACL_CREATE 检查<br/>+ 锁 schema"]
```

---

## 五、查找方向：第一个「可见」的对象

同一份路径，另一套策略管查找。`ALTER TABLE orders ...`、
`DROP TABLE orders`、`SELECT * FROM orders` 里的未限定名走
`RangeVarGetRelidExtended()`（`src/backend/catalog/namespace.c:RangeVarGetRelidExtended`），
它的三分支在 `RangeVarGetRelidExtended()`：

```c
// src/backend/catalog/namespace.c:525-540
		else if (relation->schemaname)
		{
			Oid			namespaceId;

			/* use exact schema given */
			namespaceId = LookupExplicitNamespace(relation->schemaname, missing_ok);
			if (missing_ok && !OidIsValid(namespaceId))
				relId = InvalidOid;
			else
				relId = get_relname_relid(relation->relname, namespaceId);
		}
		else
		{
			/* search the namespace path */
			relId = RelnameGetRelid(relation->relname);
		}
```

未限定名的查找在 `RelnameGetRelid()`
（`src/backend/catalog/namespace.c:RelnameGetRelid`）：

```c
// src/backend/catalog/namespace.c:884-903
Oid
RelnameGetRelid(const char *relname)
{
	Oid			relid;
	ListCell   *l;

	recomputeNamespacePath();

	foreach(l, activeSearchPath)
	{
		Oid			namespaceId = lfirst_oid(l);

		relid = get_relname_relid(relname, namespaceId);
		if (OidIsValid(relid))
			return relid;
	}

	/* Not found in path */
	return InvalidOid;
}
```

循环体短得像伪代码：沿 `activeSearchPath` 逐个 schema 问
「这个 schema 里有没有叫这个名字的关系」，第一个命中即返回。
底层是一次 syscache 查询（`src/backend/utils/cache/lsyscache.c:get_relname_relid`）：

```c
// src/backend/utils/cache/lsyscache.c:2186-2192
Oid
get_relname_relid(const char *relname, Oid relnamespace)
{
	return GetSysCacheOid2(RELNAMENSP, Anum_pg_class_oid,
						   PointerGetDatum(relname),
						   ObjectIdGetDatum(relnamespace));
}
```

`RELNAMENSP` 的底层索引就是 `pg_class` 上的
`(relname, relnamespace)` 唯一索引（`src/include/catalog/pg_class.h:DECLARE_UNIQUE_INDEX`）：

```c
// src/include/catalog/pg_class.h:158-163
DECLARE_UNIQUE_INDEX_PKEY(pg_class_oid_index, 2662, ClassOidIndexId, pg_class, btree(oid oid_ops));
DECLARE_UNIQUE_INDEX(pg_class_relname_nsp_index, 2663, ClassNameNspIndexId, pg_class, btree(relname name_ops, relnamespace oid_ops));
DECLARE_INDEX(pg_class_tblspc_relfilenode_index, 3455, ClassTblspcRelfilenodeIndexId, pg_class, btree(reltablespace oid_ops, relfilenode oid_ops));

MAKE_SYSCACHE(RELOID, pg_class_oid_index, 128);
MAKE_SYSCACHE(RELNAMENSP, pg_class_relname_nsp_index, 128);
```

「表名 + schema OID → 表 OID」之所以能一次索引命中，
是因为 `pg_class` 从建库那天起就为它备好了这根索引。
缓存未命中时才真正扫索引，命中与未命中都以 syscache 条目缓存。

两套策略放在一起对照：

|  | 查找（ALTER/DROP/SELECT） | 创建（CREATE） |
| --- | --- | --- |
| 候选集 | `activeSearchPath`（含隐式前插的 pg_catalog/temp） | 显式列表（`firstNS`） |
| 挑选规则 | 第一个**存在同名对象**的 schema | 第一个 schema，之后查 ACL_CREATE |
| 都不中 | `relation "..." does not exist` | `no schema has been selected to create in` |
| 显式限定 | `LookupExplicitNamespace` 查 USAGE 后精确找 | 只要求 schema 存在 |

另一个细节：查找分支里显式限定名先过 `LookupExplicitNamespace()`
（`src/backend/catalog/namespace.c:LookupExplicitNamespace`），它要求当前角色对目标 schema
有 USAGE 权限。

创建分支显式限定名却「不查 USAGE」——注释原话是
`/* we do not check for USAGE rights here! */`（见第四节引用）。
创建只关心 CREATE 权限，USAGE 对建表没有意义。

```mermaid
sequenceDiagram
    participant A as ALTER TABLE orders
    participant R as RangeVarGetRelidExtended
    participant P as RelnameGetRelid
    participant S as RELNAMENSP syscache
    A->>R: RangeVar(relname=orders, schemaname=NULL)
    R->>P: 未限定名
    P->>P: recomputeNamespacePath()
    loop 逐个 activeSearchPath 成员
        P->>S: get_relname_relid(orders, nspOid)
        S-->>P: 命中则返回 OID / 未命中继续
    end
    P-->>R: 首个命中的表 OID
    R->>R: LockRelationOid + 失效重试循环
    R-->>A: 稳定的表 OID
```

---

## 六、解析结果进目录：pg_class 行的诞生

`namespaceid` 拿到手，一路传到 `heap_create_with_catalog()`
（`src/backend/catalog/heap.c:heap_create_with_catalog`，调用点
`src/backend/commands/tablecmds.c:DefineRelation`）。这个函数把
「schema 答案」写成三样东西：一行 `pg_class` 元组、
一行 `pg_type` 元组、一组磁盘文件。

先做名字冲突的终审（`src/backend/catalog/heap.c:heap_create_with_catalog`）：

```c
// src/backend/catalog/heap.c:1486-1490
	existing_relid = get_relname_relid(relname, relnamespace);
	if (existing_relid != InvalidOid)
		ereport(ERROR,
				(errcode(ERRCODE_DUPLICATE_TABLE),
				 errmsg("relation \"%s\" already exists", relname)));
```

注意这次用的还是 `get_relname_relid`——第五节那个查找函数。
创建路径的前半程「选 schema」、后半程「查重名」，用的都是同一根
`RELNAMENSP` 索引。

接着分配 OID。这里有个微妙的设计：表的 `pg_class` OID 直接
当作物理文件名用（`src/backend/catalog/heap.c:heap_create_with_catalog`）：

```c
// src/backend/catalog/heap.c:1524-1528
	if (!OidIsValid(relid))
	{
		/* Use binary-upgrade override for pg_class.oid and relfilenumber */
		if (IsBinaryUpgrade)
		{
```

正常路径下走的是 `relid = GetNewRelFileNumber(reltablespace, pg_class_desc, relpersistence)`
（`src/backend/catalog/heap.c:heap_create_with_catalog`，函数本体在 `src/backend/catalog/catalog.c:GetNewRelFileNumber`）。
这个函数在挑号时同时避开 `pg_class` 已用 OID 与磁盘上已存在的文件名——
它构造的 relpath 会真的去检查文件是否撞名。

`heap_create()`（`src/backend/catalog/heap.c:heap_create`）随后做两件事。

第一件是 relcache 侧：`RelationBuildLocalRelation()`
（`src/backend/catalog/heap.c:heap_create`）把 `relnamespace` 等字段
写进内存里的 `rd_rel`——这份内存结构正是后面元组数据的来源。
第二件是存储侧的 `create_storage` 分支：

```c
// src/backend/catalog/heap.c:385-395
	if (create_storage)
	{
		if (RELKIND_HAS_TABLE_AM(rel->rd_rel->relkind))
			table_relation_set_new_filelocator(rel, &rel->rd_locator,
											   relpersistence,
											   relfrozenxid, relminmxid);
		else if (RELKIND_HAS_STORAGE(rel->rd_rel->relkind))
			RelationCreateStorage(rel->rd_locator, relpersistence, true);
		else
			Assert(false);
	}
```

普通堆表走 `table_relation_set_new_filelocator`（表的 AM 回调），
最终都进 `RelationCreateStorage()`
（`src/backend/catalog/storage.c:RelationCreateStorage`）：

```c
// src/backend/catalog/storage.c:150-172
	srel = smgropen(rlocator, procNumber);
	smgrcreate(srel, MAIN_FORKNUM, false);

	if (needs_wal)
		log_smgrcreate(&srel->smgr_rlocator.locator, MAIN_FORKNUM);

	/*
	 * Add the relation to the list of stuff to delete at abort, if we are
	 * asked to do so.
	 */
	if (register_delete)
	{
		PendingRelDelete *pending;

		pending = (PendingRelDelete *)
			MemoryContextAlloc(TopMemoryContext, sizeof(PendingRelDelete));
		pending->rlocator = rlocator;
		pending->procNumber = procNumber;
		pending->atCommit = false;	/* delete if abort */
		pending->nestLevel = GetCurrentTransactionNestLevel();
		pending->next = pendingDeletes;
		pendingDeletes = pending;
	}
```

三个要点：

1. `smgrcreate` 让存储管理器建出主文件（main fork）；
2. `log_smgrcreate` 先把「我要建这个文件」写进 WAL——
   崩溃恢复时重放才知道有这个文件；
3. `pendingDeletes` 登记 `atCommit = false`：**事务回滚时删掉文件**。
   「DDL 事务性」在文件系统这一层就是这么兑现的。

文件路径由 `GetRelationPath()` 拼出
（`src/common/relpath.c:GetRelationPath`）：

```c
// src/common/relpath.c:160-174
	else if (spcOid == DEFAULTTABLESPACE_OID)
	{
		/* The default tablespace is {datadir}/base */
		if (procNumber == INVALID_PROC_NUMBER)
		{
			if (forkNumber != MAIN_FORKNUM)
			{
				sprintf(rp.str, "base/%u/%u_%s",
						dbOid, relNumber,
						forkNames[forkNumber]);
			}
			else
				sprintf(rp.str, "base/%u/%u",
						dbOid, relNumber);
		}
```

`base/<数据库 OID>/<relfilenumber>`——三段式路径。

文件在 `mdcreate()`（`src/backend/storage/smgr/md.c:mdcreate`）里
以 `O_CREAT | O_EXCL` 打开。
O_EXCL 保证「同一个文件名不会被建两次」——这正是
`GetNewRelFileNumber` 挑号时避开撞名的原因。

元组侧，`InsertPgClassTuple()`
（`src/backend/catalog/heap.c:AddNewRelationTuple`）把 relcache 里那份
`rd_rel` 展开成 `pg_class` 的一行。与本文主题直接相关的一行是：

```c
// src/backend/catalog/heap.c:1214-1237
InsertPgClassTuple(Relation pg_class_desc,
				   Relation new_rel_desc,
				   Oid new_rel_oid,
				   Datum relacl,
				   Datum reloptions)
{
	Form_pg_class rd_rel = new_rel_desc->rd_rel;
	Datum		values[Natts_pg_class];
	bool		nulls[Natts_pg_class];
	HeapTuple	tup;

	/*
	 * Sanity-check RELKIND_HAS_ROWTYPE, quite likely to detect any
	 * mismatches.
	 */
	Assert(RELKIND_HAS_ROWTYPE(rd_rel->relkind) == (rd_rel->reltype != InvalidOid));

	/* This is a tad tedious, but way cleaner than what we used to do... */
	memset(values, 0, sizeof(values));
	memset(nulls, false, sizeof(nulls));

	values[Anum_pg_class_oid - 1] = ObjectIdGetDatum(new_rel_oid);
	values[Anum_pg_class_relname - 1] = NameGetDatum(&rd_rel->relname);
	values[Anum_pg_class_relnamespace - 1] = ObjectIdGetDatum(rd_rel->relnamespace);
```

第三节的解析结果就在这里落进列值：

`rd_rel->relnamespace` 是 `RelationBuildLocalRelation` 塞进去的那个 OID，
`values[Anum_pg_class_relnamespace - 1]` 把它装进元组。
`pg_class` 的列定义里这个字段的注释恰如其分
（`src/include/catalog/pg_class.h:CATALOG`）：

```c
// src/include/catalog/pg_class.h:40-41
	/* OID of namespace containing this class */
	Oid			relnamespace BKI_DEFAULT(pg_catalog) BKI_LOOKUP(pg_namespace);
```

元组成形后走目录写入的统一入口 `CatalogTupleInsert()`
（`src/backend/catalog/indexing.c:CatalogTupleInsert`）：

```c
// src/backend/catalog/indexing.c:221-245
/*
 * CatalogTupleInsert - do heap and indexing work for a new catalog tuple
 *
 * Insert the tuple data in "tup" into the specified catalog relation.
 *
 * This is a convenience routine for the common case of inserting a single
 * tuple in a system catalog; it inserts a new heap tuple, keeping indexes
 * current.  Avoid using it for multiple tuples, since opening the indexes
 * and building the index info structures is moderately expensive.
 * (Use CatalogTupleInsertWithInfo in such cases.)
 */
void
CatalogTupleInsert(Relation heapRel, HeapTuple tup)
{
	CatalogIndexState indstate;

	CatalogTupleCheckConstraints(heapRel, tup);

	indstate = CatalogOpenIndexes(heapRel);

	simple_heap_insert(heapRel, tup);

	CatalogIndexInsert(indstate, tup, TU_All);
	CatalogCloseIndexes(indstate);
}
```

`simple_heap_insert` 是一次普通的堆插入，`CatalogIndexInsert`
顺带把 `pg_class` 的三根索引全部更新——包括
`pg_class_relname_nsp_index`。闭环在这里合上：
第五节查找靠的索引，第六节写入时同步维护。下一个会话
`SELECT * FROM orders` 之所以能命中，物理基础就是这一步。

文件侧——OID 先变成一个空文件：

```mermaid
flowchart LR
    A["namespaceid: 选定的 schema OID"] --> B["heap_create_with_catalog"]
    B --> C1["重名终审<br/>get_relname_relid"]
    C1 --> C2["GetNewRelFileNumber<br/>OID = 未来文件名"]
    C2 --> E["heap_create"]
    E --> F2["RelationCreateStorage<br/>smgrcreate + WAL<br/>+ pendingDeletes"]
    F2 --> G1["mdcreate<br/>O_CREAT|O_EXCL<br/>base/dbOid/relfilenumber"]
```

元组侧——OID 变成 pg_class 里的一行：

```mermaid
flowchart LR
    A["namespaceid: 选定的 schema OID"] --> F1["RelationBuildLocalRelation<br/>rd_rel.relnamespace 写入内存"]
    F1 --> H["InsertPgClassTuple<br/>values relnamespace<br/>= rd_rel.relnamespace"]
    H --> I["CatalogTupleInsert"]
    I --> J1["simple_heap_insert<br/>堆元组进页"]
    I --> J2["CatalogIndexInsert<br/>含 pg_class_relname_nsp_index"]
```

---

## 七、最终存储：一行元组、一页、一个文件、一条 WAL

`simple_heap_insert` 落到 `heap_insert()`
（`src/backend/access/heap/heapam.c:heap_insert`）。选页在
`RelationGetBufferForTuple()`（`src/backend/access/heap/hio.c:RelationGetBufferForTuple`）：
新表没有任何页，`P_NEW` 分配第 0 块，缓冲区管理器发现文件是空的，
调 `smgrextend` 把文件扩出一个 8KB 块。

目录表插入随后进入 WAL 关键区
（`src/backend/access/heap/heapam.c:heap_insert`）：

```c
// src/backend/access/heap/heapam.c:2178-2206
		uint8		info = XLOG_HEAP_INSERT;
		int			bufflags = 0;

		/*
		 * If this is a catalog, we need to transmit combo CIDs to properly
		 * decode, so log that as well.
		 */
		if (RelationIsAccessibleInLogicalDecoding(relation))
			log_heap_new_cid(relation, heaptup);

		/*
		 * If this is the single and first tuple on page, we can reinit the
		 * page instead of restoring the whole thing.  Set flag, and hide
		 * buffer references from XLogInsert.
		 */
		if (ItemPointerGetOffsetNumber(&(heaptup->t_self)) == FirstOffsetNumber &&
			PageGetMaxOffsetNumber(page) == FirstOffsetNumber)
		{
			info |= XLOG_HEAP_INIT_PAGE;
			bufflags |= REGBUF_WILL_INIT;
		}

		xlrec.offnum = ItemPointerGetOffsetNumber(&heaptup->t_self);
		xlrec.flags = 0;
		if (clear_all_visible)
			xlrec.flags |= XLH_INSERT_ALL_VISIBLE_CLEARED;
		if (options & HEAP_INSERT_SPECULATIVE)
			xlrec.flags |= XLH_INSERT_IS_SPECULATIVE;
		Assert(ItemPointerGetBlockNumber(&heaptup->t_self) == BufferGetBlockNumber(buffer));
```

对目录表多做了两件事：`log_heap_new_cid`（combo CID，服务逻辑解码），
以及逻辑解码需要时把完整元组塞进 WAL 记录。最终
`XLogInsert(RM_HEAP_ID, XLOG_HEAP_INSERT)` 出一条记录，
页面的 LSN 更新为这条记录的位置。

页与元组的物理形态由两个结构定死。页头
（`src/include/storage/bufpage.h:PageHeaderData`）：

```c
// src/include/storage/bufpage.h:159-172
typedef struct PageHeaderData
{
	/* XXX LSN is member of *any* block, not only page-organized ones */
	PageXLogRecPtr pd_lsn;		/* LSN: next byte after last byte of xlog
								 * record for last change to this page */
	uint16		pd_checksum;	/* checksum */
	uint16		pd_flags;		/* flag bits, see below */
	LocationIndex pd_lower;		/* offset to start of free space */
	LocationIndex pd_upper;		/* offset to end of free space */
	LocationIndex pd_special;	/* offset to start of special space */
	uint16		pd_pagesize_version;
	TransactionId pd_prune_xid; /* oldest prunable XID, or zero if none */
	ItemIdData	pd_linp[FLEXIBLE_ARRAY_MEMBER]; /* line pointer array */
} PageHeaderData;
```

元组头（`src/include/access/htup_details.h:HeapTupleHeaderData`）：

```c
// src/include/access/htup_details.h:167-205
struct HeapTupleHeaderData
{
	union
	{
		HeapTupleFields t_heap;
		DatumTupleFields t_datum;
	}			t_choice;

	/*
	 * Current TID of this or newer tuple.
	 *
	 * During speculative insertions, a speculative insertion token is stored
	 * instead.
	 *
	 * If the tuple is a versioned datum tuple, ip_posid is set to
	 * VersionedDatumOffsetNumber and the high 32 bits of the version number
	 * are stored in ip_blkid.  The low 32 bits are stored in datum_typmod,
	 * see also the comment there.
	 */
	ItemPointerData t_ctid;

	/* Fields below here must match MinimalTupleData! */

#define FIELDNO_HEAPTUPLEHEADERDATA_INFOMASK2 2
	uint16		t_infomask2;	/* number of attributes + various flags */

#define FIELDNO_HEAPTUPLEHEADERDATA_INFOMASK 3
	uint16		t_infomask;		/* various flag bits, see below */

#define FIELDNO_HEAPTUPLEHEADERDATA_HOFF 4
	uint8		t_hoff;			/* sizeof header incl. bitmap, padding */

	/* ^ - 23 bytes - ^ */

#define FIELDNO_HEAPTUPLEHEADERDATA_BITS 5
	bits8		t_bits[FLEXIBLE_ARRAY_MEMBER];	/* bitmap of NULLs */

	/* MORE DATA FOLLOWS AT END OF STRUCT */
};
```

`t_xmin`/`t_xmax`/`t_cid` 藏在 `t_choice.t_heap` 里
（`src/include/access/htup_details.h:HeapTupleFields`）：
这行 `pg_class` 元组和其他任何表的数据一样受 MVCC 管辖——
它的可见性由插入事务的提交状态决定。

把这条链收拢成一张终态图：

```mermaid
flowchart LR
    subgraph M["内存（共享缓冲区）"]
        B["pg_class 的第 0 页<br/>PageHeaderData + ItemIdData<br/>+ pg_class 元组"]
    end
    subgraph F["数据目录"]
        C1["base/&lt;dbOid&gt;/&lt;pg_class 的 relfilenumber&gt;<br/>元组所在的文件"]
        C2["base/&lt;dbOid&gt;/&lt;orders 的 relfilenumber&gt;<br/>orders 自己的空主文件"]
    end
    subgraph W["pg_wal"]
        D1["XLOG_SMGR_CREATE: 建了 orders 的文件"]
        D2["XLOG_HEAP_INSERT: pg_class 新增一行<br/>relnamespace = 第三节的答案"]
    end
    B --> C1
    C2 -.空文件.-> B
    D1 --> C2
    D2 --> B
```

读这张图的正确顺序是问三个问题：

1. 「orders 属于哪个 schema」的答案存在哪？
   ——`pg_class` 第 0 页里那行元组的 `relnamespace` 列；
2. orders 的数据以后写到哪？
   ——`base/<dbOid>/<relfilenumber>`，此刻是 0 字节数据的空壳
   （确切说是一个空的 8KB 块，等待第一行数据）；
3. 崩溃后这两样东西怎么复原？
   ——重放 `pg_wal` 里的 `XLOG_SMGR_CREATE` 与 `XLOG_HEAP_INSERT`。

还有一条看不见的线：事务提交前，别的后端按名字查 `orders` 一无所获
——`get_relname_relid` 读到的那份 `pg_class` 快照里没有这行（MVCC）；

提交后，提交后，`CatalogIndexInsert` 维护的索引把新行
暴露出去，同时失效消息广播出去，其他后端的 relcache/syscache
按需重建。回滚则由两个机制兜底：`pendingDeletes` 删掉磁盘文件，
元组本身因事务中止而天然不可见。

---

## 八、取舍：为什么不在 parse 阶段解析名字

本文第二节提到 CREATE TABLE 的名字解析被推迟到 `ProcessUtility`。
这不是偷懒，是四个约束共同决定的：

1. 临时 schema 按需创建。`search_path` 首项指向 `pg_temp`、
   且本会话还没用过临时表时，解析会触发 `NamespaceCreate()`
   （`src/backend/catalog/pg_namespace.c:NamespaceCreate` 起，
   建行走的就是第六节的 `CatalogTupleInsert`，见
   `NamespaceCreate()`）外加一次
   `CommandCounterIncrement`。往原始树里塞副作用是解析层
   明确不做的事。
2. 解析需要目录访问。`get_namespace_oid`、ACL 检查、
   syscache 全都要求「事务里、有快照」。GUC 赋值阶段连数据库
   都还没连上，所以 `assign_search_path` 只能立个失效标志
   （第三节的源码注释明说了这个顾虑）。
3. 查找与创建的策略不同。同一份 OID 列表，查找挑「第一个可见的」，
   创建挑「第一个能建的」。策略必须等语句的语义（CREATE 还是
   DROP）确定之后才能选——原始树阶段两者长得一模一样。
4. search_path 是会话态，不是 SQL 文本的一部分。同一条
   `CREATE TABLE orders` 在两个会话里解析结果可以不同，
   把解析绑在文本上反而是错的。这个性质在需要跨会话复现解析
   结果的场合（并行 worker、逻辑复制）被显式建模成
   `SearchPathMatcher`（`src/backend/catalog/namespace.c:SetTempNamespaceState`
   的 `GetSearchPathMatcher`）——把 OID 列表连同
   `addTemp`/`addCatalog` 标志一起搬走。

---

## 九、带走一张速查表

| 想看什么 | 去哪 |
| --- | --- |
| 对象名的文法收敛 | `src/backend/parser/gram.y`（`qualified_name`） |
| `RangeVar` 结构 | `src/include/nodes/primnodes.h:RangeVar` |
| utility 语句的延迟解析 | `src/backend/tcop/utility.c:ProcessUtilitySlow`（`case T_CreateStmt`） |
| 创建 namespace 的总入口 | `src/backend/parser/parse_utilcmd.c:transformCreateStmt`（`transformCreateStmt`） |
| `search_path` GUC 与默认值 | `src/backend/utils/misc/guc_tables.c:ConfigureNamesString` |
| `recomputeNamespacePath`：路径的惰性重算 | `src/backend/catalog/namespace.c:recomputeNamespacePath` |
| `preprocessNamespacePath`：文本到 OID 的三个分支 | `src/backend/catalog/namespace.c:preprocessNamespacePath` |
| `finalNamespacePath`：隐式前插与 `firstNS` | `src/backend/catalog/namespace.c:finalNamespacePath` |
| `RangeVarGetCreationNamespace`：创建方向的选点 | `src/backend/catalog/namespace.c:RangeVarGetCreationNamespace` |
| `RangeVarGetAndCheckCreationNamespace`：权限与失效重试 | `src/backend/catalog/namespace.c:RangeVarGetAndCheckCreationNamespace` |
| `RelnameGetRelid`：查找方向的选点 | `src/backend/catalog/namespace.c:RelnameGetRelid` |
| `get_relname_relid`：名字+schema 查 OID | `src/backend/utils/cache/lsyscache.c:get_relname_relid` |
| `InsertPgClassTuple`：`pg_class` 行的落库 | `src/backend/catalog/heap.c:InsertPgClassTuple` |
| `CatalogTupleInsert`：目录元组统一入口 | `src/backend/catalog/indexing.c:CatalogTupleInsert` |
| `RelationCreateStorage`：存储文件创建与回滚登记 | `src/backend/catalog/storage.c:RelationCreateStorage` |
| `GetRelationPath`：文件路径三段式 | `src/common/relpath.c:GetRelationPath` |
| `heap_insert`：元组进页与 WAL | `src/backend/access/heap/heapam.c:heap_insert` |

下一篇顺着这条链往上走一层：其他后端怎么把 `pg_class` 那行元组
读进自己的缓存、又靠什么失效广播保持一致。

[系统目录：一切皆表与两套缓存](../learning-path/17-catalog-caches.md)
回答的正是这个问题。

想从「对象类型与归属」的横切面再看一遍
（哪些对象有自己的 namespace、哪些继承父对象），
读 [search_path：名称解析与对象归属](../postgresql-schema-search-path/index.md)。
