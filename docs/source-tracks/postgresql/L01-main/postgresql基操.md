---
description: "postgresql基本操作与基本对象：从 psql 连库、查数据库 OID、定位表文件到看懂 oid→relfilenode→文件路径这条链，每条命令背后发生了什么源码机制、什么时候用、踩什么坑。"
---
# postgresql基本操作与基本对象

- postgresql是一个C/S架构的大型软件，提供数据存储索引和查询的功能。postgresql分为客户端和服务端，客户端叫作psql，或者其他语言基于odbc，jdbc，libpq开发的客户端程序，服务端叫作postgres，需要监听ip和端口，通过tcp网络协议与客户端进行通信。

- 在网络通信之上，采用sql作为数据通信协议，支持增删改查。sql针对的是结构化数据，因而要先有数据结构，这里其实就是表。为了对表进行隔离，由将表划分到不同的数据库里。

- 客户端和服务端通信需要验证，验证采用用户名和密码的方式。

- 因而客户端想要访问数据需要服务器ip、服务器端口、用户名、密码、数据库名称，而要取出一条数据，则还需要表名称、sql语句

这篇讲的是「基操」——但每条命令背后其实都有一层源码机制在撑着。
  
比如 `pg_relation_filepath('student')` 返回的 `base/16384/16387` 不是随便拼出来的字符串，它由 `relpath()` 宏展开成 `GetRelationPath()` 的 sprintf 拼装，而 `16387` 这个数字既可能是 OID 也可能是 relfilenode，两者会分家。
  
本文针对 PostgreSQL 18.x（源码 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`），所有行号都在该源码树上核过。

适用规模：单机/小集群的日常运维与开发调试，用 psql 直连。不适用于讨论分布式协议、流复制、逻辑复制解码 —— 那些属于另一批文章。

## postgresql外部对象

对于客户端来说，通过库-->表-->sql的方式操作数据。

- 数据库
  
  一个postgres可以有多个数据库，数据库是表的集合，数据库名称是客户端访问的标识之一。

- 表
  
  结构相同的数据放在一起就是一张表，表有多行多列。（一般表的列数在创建表时确定，行数则会不断增加或减少。）表的数据最终会写入到文件里。

- 视图
  
  视图是表的一部分在内存中的缓存，并不会写入文件。

> 订正一处：原文说视图是「内存中的缓存」，这在 PG 18 里并不准确。视图确实不占数据文件，但它的**定义**是持久化在系统目录里的 —— `CREATE VIEW` 会调用 `StoreViewQuery()`（`src/backend/commands/view.c:StoreViewQuery`），后者走 `DefineViewRules()`（`src/backend/commands/view.c:DefineViewRules`）把查询树写成一条名为 `_RETURN` 的重写规则存进 `pg_rewrite`（规则名常量见 `src/include/rewrite/rewriteSupport.h:ViewSelectRuleName`）。所以视图不是内存里的临时物，而是「一条存在目录里的查询」。

数据最终以表的形式写入到文件里，每一个数据库有一个目录，每一张表是一个文件或多个文件（表的数据小于1gb时是一个文件，大于1gb会按照1gb文件拆分）。

而对于服务端来说则根据oid-->文件的方式来操作数据。

- oid
  
  每个数据库都有自己的oid，不同数据库的oid不同。
  
  每张表都有自己的oid，相同数据库的表的oid不同。

- 文件
  
  每个数据库以oid为名创建目录，每张表在数据库oid目录下以oid创建文件。

这里要补一个原文没提、但踩坑频率很高的区分：**OID ≠ relfilenode**。OID 是对象在目录里的身份标识，relfilenode 是它的物理文件名；两者创建时通常相等，但 `TRUNCATE`、`VACUUM FULL`、`CLUSTER` 之后 relfilenode 会变而 OID 不变。

## oid 到文件路径：这条链是怎么拼出来的

服务端并不直接用 OID 拼路径，而是先查系统目录 `pg_class`，拿到 `reltablespace` / `relfilenode` / `relpersistence`，再拼成 `RelFileLocator`。

`pg_relation_filepath()` 的实现就是这条链的标准示范（`src/backend/utils/adt/dbsize.c:pg_relation_filepath`）：

```c
// src/backend/utils/adt/dbsize.c:972-1000
pg_relation_filepath(PG_FUNCTION_ARGS)
{
	Oid			relid = PG_GETARG_OID(0);
	HeapTuple	tuple;
	Form_pg_class relform;
	RelFileLocator rlocator;
	ProcNumber	backend;
	RelPathStr	path;

	tuple = SearchSysCache1(RELOID, ObjectIdGetDatum(relid));
	if (!HeapTupleIsValid(tuple))
		PG_RETURN_NULL();
	relform = (Form_pg_class) GETSTRUCT(tuple);

	if (RELKIND_HAS_STORAGE(relform->relkind))
	{
		/* This logic should match RelationInitPhysicalAddr */
		if (relform->reltablespace)
			rlocator.spcOid = relform->reltablespace;
		else
			rlocator.spcOid = MyDatabaseTableSpace;
		if (rlocator.spcOid == GLOBALTABLESPACE_OID)
			rlocator.dbOid = InvalidOid;
		else
			rlocator.dbOid = MyDatabaseId;
		if (relform->relfilenode)
			rlocator.relNumber = relform->relfilenode;
		else					/* Consult the relation mapper */
			rlocator.relNumber = RelationMapOidToFilenumber(relid,
```

注意两个分支：`relfilenode` 非零就直接用；为零则回落到 relation mapper（`src/backend/utils/cache/relmapper.c:RelationMapOidToFilenumber` 的 `RelationMapOidToFilenumber()`）—— 这套映射主要服务于 initdb 早期建的那批系统表。

真正拼路径的是 `GetRelationPath()`（`src/common/relpath.c:GetRelationPath`），`relpath()` 宏（`src/include/common/relpath.h:relpath`）是它的包装：

```c
// src/common/relpath.c:143-161
GetRelationPath(Oid dbOid, Oid spcOid, RelFileNumber relNumber,
				int procNumber, ForkNumber forkNumber)
{
	RelPathStr	rp;

	if (spcOid == GLOBALTABLESPACE_OID)
	{
		/* Shared system relations live in {datadir}/global */
		Assert(dbOid == 0);
		Assert(procNumber == INVALID_PROC_NUMBER);
		if (forkNumber != MAIN_FORKNUM)
			sprintf(rp.str, "global/%u_%s",
					relNumber, forkNames[forkNumber]);
		else
			sprintf(rp.str, "global/%u",
					relNumber);
	}
	else if (spcOid == DEFAULTTABLESPACE_OID)
	{
```

从这段能读出三条规律，正好对应原文「文件」那一节的简化说法：

| 场景 | 路径形态 | 源码分支 |
| --- | --- | --- |
| 默认表空间、普通表 | `base/<dbOid>/<relNumber>` | `spcOid == DEFAULTTABLESPACE_OID` |
| 全局表空间 | `global/<relNumber>` | `spcOid == GLOBALTABLESPACE_OID` |
| 自定义表空间 | `pg_tblspc/<spcOid>/PG_18_<catver>/<dbOid>/<relNumber>` | 最后一个 else 分支 |
| 临时表 | `base/<dbOid>/t<procNumber>_<relNumber>` | `procNumber != INVALID_PROC_NUMBER` |

fork（分叉文件）的后缀由 `forkNames[]` 决定（`src/common/relpath.c:forkNames`）：主 fork 无后缀，FSM 是 `_fsm`，可见性映射是 `_vm`，init fork 是 `_init`。所以 `base/16384/16387` 旁边还会出现 `base/16384/16387_fsm` 和 `base/16384/16387_vm`。

### 1GB 拆分是怎么发生的

原文说「大于1gb会按照1gb文件拆分」是对的，机制在 `RELSEG_SIZE`。`src/include/pg_config.h.in` 的注释说得很直白：

> RELSEG_SIZE is the maximum number of blocks allowed in one disk file. Thus, the maximum size of a single file is RELSEG_SIZE * BLCKSZ; relations bigger than that are divided into multiple files.

默认取 1GB：`meson.build` 把 `segsize` 选项（`meson_options.txt` 默认值为 1，单位 GB）写进 `RELSEG_SIZE`；configure 路径同理，见 `configure.ac` 的算式。

超出之后不是「一个大文件里再分」，而是**一串带序号的独立文件**：`configure.ac`、`16387.1`、`16387.2`。拼装这串后缀的地方在 `src/backend/storage/smgr/md.c:mdunlinkfork`：

```c
// src/backend/storage/smgr/md.c:430-438
	{
		MdPathStr	segpath;
		BlockNumber segno;

		for (segno = 1;; segno++)
		{
			sprintf(segpath.str, "%s.%u", path.str, segno);

			if (!RelFileLocatorBackendIsTemp(rlocator))
```

`.1`、`.2` 是**文件后缀**，不是目录。这也是为什么直接在文件系统里 `ls` 一个大表目录会看到一串数字 —— 别把它当成不同的表。

### 坑：OID 会和文件名分家

这是基操里最容易踩的一个。`TRUNCATE` 一张表时，服务端会新建一个空文件并把 relfilenode 指过去：

```c
// src/backend/commands/tablecmds.c:2244-2250
			 * Need the full transaction-safe pushups.
			 *
			 * Create a new empty storage file for the relation, and assign it
			 * as the relfilenumber value. The old storage file is scheduled
			 * for deletion at commit.
			 */
			RelationSetNewRelfilenumber(rel, rel->rd_rel->relpersistence);
```

`RelationSetNewRelfilenumber()` 换掉的是 `pg_class.relfilenode`，`pg_class.oid` 原封不动。所以 `TRUNCATE` 之后再查文件名，数字变了：

```sql
-- truncate 之前
SELECT oid, relfilenode, relname FROM pg_class WHERE relname = 'student';
   oid   | relfilenode | relname
---------+-------------+----------
   16387 |       16387 | student

TRUNCATE student;

-- truncate 之后：oid 不变，relfilenode 换了
SELECT oid, relfilenode, relname FROM pg_class WHERE relname = 'student';
   oid   | relfilenode | relname
---------+-------------+----------
   16387 |       16420 | student
```

取舍：`pg_relation_filepath()` 永远给当前真实路径（它每次都现查 `pg_class`），而 `pg_relation_filenode()`（`src/backend/utils/adt/dbsize.c:pg_relation_filenode`）给的是 relfilenode 本身。
  
做备份/巡检脚本时**不要**把 OID 硬编码进脚本 —— 用 `pg_relation_filepath()` 现算，或查 `relfilenode`。

## 基操

下面这份清单是原版的价值所在，逐条补上「背后发生了什么、什么时候用、踩什么坑」。

### 如何定位student表存储在什么位置

  先用psql连接到数据库。
  
  ```sql
  test=#
  test=# SELECT pg_relation_filepath('student');
   pg_relation_filepath
  ----------------------
   base/16384/16387
  (1 row)
  
  test=#
  ```

  背后：走 `pg_relation_filepath()`（`src/backend/utils/adt/dbsize.c:pg_relation_filepath`），查 `pg_class` 拿到 relfilenode，再由 `GetRelationPath()` 拼成 `base/<dbOid>/<relNumber>`。
  
  什么时候用：怀疑「数据到底写到哪个文件了」「磁盘占用涨在哪个对象上」「备份脚本要拷哪些文件」时。
  
  坑：返回的是**相对 `$PGDATA`** 的路径，不是绝对路径；要拼绝对路径得自己加前缀。视图这类无存储的对象返回 NULL（`RELKIND_HAS_STORAGE()` 为假，见 `src/include/catalog/pg_class.h:RELKIND_HAS_STORAGE`）。

### 如何查找数据库对应的oid

  ```shell
  --注意大小写敏感，要用小写
  test=# select oid,datname from pg_database where datname='test';
    oid  | datname
  -------+---------
   16384 | test
  (1 row)
  ```
  
  背后：`pg_database` 是一张系统表，「数据库」在 PG 里其实是目录，OID 就是目录名 `base/16384`。
  
  什么时候用：找 `base/` 下的目录名；确认某个库是不是模板库；核对 `pg_database.oid` 与磁盘目录是否一致。
  
  坑：`datname` 大小写敏感，`'Test'` 匹配不到 `'test'` —— 原文特意标注了这点，因为 PostgreSQL 会把未加引号的标识符折叠成小写。

### 如何查找数据库有多少张表

  ```sql
  test=# \d
  test=# \d+
  ```
  
  背后：psql 的 `\d` 是**客户端**命令，不是 SQL。`exec_command_d()`（`src/bin/psql/command.c:exec_command_d`）解析参数后转给 `describeTableDetails()`；不带参数时列出当前 schema 下的对象。
  
  真正的元数据查询走 `pg_catalog` 里那套视图（`pg_class` / `pg_attribute` / `pg_index`），`listTables()` 的入口在 `src/bin/psql/describe.c:listTables`。
  
  什么时候用：`\d` 看当前 search_path 下的表和视图；`\d+` 额外给出索引、约束、注释、存储参数等。
  
  坑：`\d` 只看 **search_path** 里能看到的对象，不加参数时不含系统表。要看全库用 `information_schema.tables` 或直接查 `pg_class`。

### 补充几条真正有用的基操

- 看数据库 OID 与磁盘目录对得上不对：

  ```sql
  SELECT oid, datname, dattablespace FROM pg_database ORDER BY oid;
  ```

- 看表的物理身份（OID / relfilenode / 表空间）：

  ```sql
  SELECT c.oid, c.relfilenode, c.relname, c.relkind,
         t.spcname AS tablespace,
         pg_relation_filepath(c.oid) AS filepath
  FROM pg_class c
  LEFT JOIN pg_tablespace t ON t.oid = c.reltablespace
  WHERE c.relname = 'student';
  ```

- 看一个对象到底占了多少磁盘（含 TOAST 与索引）：

  ```sql
  SELECT pg_size_pretty(pg_total_relation_size('student'));
  ```

  坑：`pg_relation_size()` 只算主 fork，不含 TOAST 和索引；`pg_total_relation_size()` 才是全量。两个数差得远，通常差在 TOAST 上 —— 大字段多的表尤其明显。

- 看一个数据库在磁盘上有多大：

  ```sql
  SELECT pg_size_pretty(pg_database_size('test'));
  ```

- 看视图的定义（证明它确实是一条存在目录里的查询）：

  ```sql
  SELECT pg_get_viewdef('student_view'::regclass, true);
  ```

  背后：视图定义存在 `pg_rewrite` 里，`pg_get_viewdef()` 把它反解出来。

- 确认当前连的是哪个库、哪个后端进程：

  ```sql
  SELECT current_database(), current_user, pg_backend_pid();
  ```

  `pg_backend_pid()` 是排查问题的利器：拿它去 `ps` 里找对应的 backend 进程，看它卡在什么上。

### 连接参数：客户端到服务端的那一段

原文说「客户端想要访问数据需要服务器ip、服务器端口、用户名、密码、数据库名称」。这五个参数最终由 libpq 拼成一条连接串发给服务端。

psql 侧：`src/bin/psql/startup.c:main` 调 `PQconnectdbParams()`，传的 keyword 数组就是 host / port / user / password / dbname。

服务端侧：连接被 accept 之后，postmaster fork 出一个 backend，backend 走 `ProcessStartupPacket()`（`src/backend/tcop/backend_startup.c:ProcessStartupPacket`）读启动包，再做 HBA 检查与认证。
  
HBA 判定在 `check_hba()`（`src/backend/libpq/hba.c:check_hba`），认证方法选择在 `hba_getauthmethod()`（`src/backend/libpq/hba.c:hba_getauthmethod`），实际认证在 `ClientAuthentication()`。

链路简化成一条：

```
psql → PQconnectdbParams → TCP/Unix Socket → postmaster accept
     → fork backend → ProcessStartupPacket → check_hba → ClientAuthentication
     → InitPostgres → PostgresMain → 等待查询
```

坑：**密码不是认证的唯一方式**。本地连接常常走 `peer`（Unix Socket 上核对操作系统用户名）或 `trust`（明文放行），根本用不上密码；反过来 `scram-sha-256` 则必须给密码。原文「验证采用用户名和密码的方式」在本地场景下会误导人 —— 真正决定走哪条路的是 `pg_hba.conf`。

## 怎么验证这套说法成立

**校验一：确认 `pg_relation_filepath` 的输出和磁盘对得上。**

```sql
SELECT pg_relation_filepath('student');
```
```shell
ls -l "$PGDATA"/base/16384/16387
```
两个路径必须能对上。对不上，优先怀疑你查的库不是你以为的那个库（`current_database()`），或者表在自定义表空间里（那就该看 `pg_tblspc/` 而不是 `base/`）。

**校验二：确认 OID 与 relfilenode 的分家行为。**

```sql
SELECT oid, relfilenode FROM pg_class WHERE relname = 'student';
TRUNCATE student;
SELECT oid, relfilenode FROM pg_class WHERE relname = 'student';
```
OID 不变、relfilenode 变，即为预期。若两者始终相同，说明这张表没被 TRUNCATE 过，或者你查的是索引/视图（无存储）。

**校验三：确认 fork 文件真的存在。**

```sql
SELECT pg_relation_filepath('student') || '_fsm';
```
FSM 和 VM 是独立文件。如果 `ls` 目录只看到 `16387` 一个文件，说明这张表还没大到需要维护 FSM/VM，或者可见性映射被关掉了（`enable_indexscan` 之类的参数不影响这个，但 autovacuum 的行为会）。

**校验四：确认视图不占数据文件但有定义。**

```sql
SELECT pg_relation_filepath('student_view');  -- 应为 NULL
SELECT pg_get_viewdef('student_view'::regclass, true);  -- 应有内容
```

**校验五：确认连接走的是哪种认证。**

看服务端日志里的 `connection authorized for user xxx from ...` 一行，或者查 `pg_hba_file_rules`：

```sql
SELECT line_number, type, database, user_name, address, auth_method
FROM pg_hba_file_rules ORDER BY line_number;
```
这条能直接回答「我明明配了密码为什么还要输」这类问题。

## 取舍与代价

**取舍一：用 `pg_relation_filepath()` 现算，还是缓存路径。**

现算的好处是永远准确（TRUNCATE/VACUUM FULL 后自动跟随），代价是每次都要查一次 `pg_class`。
  
在巡检脚本里批量跑几百次时会有可观的系统目录访问开销。替代方案是缓存 OID→路径映射，但必须自己处理失效 —— 不建议，除非表数量大到系统目录访问确实是瓶颈。

**取舍二：直接读文件，还是走 SQL 接口。**

绕过 SQL 直接 `cat` 数据文件当然快，但会绕过 MVCC、绕过共享缓冲区、绕过权限检查，读到的是「磁盘上的那一瞬间」，可能和任何事务的视图都不一致。
  
官方推荐的是 `pg_read_binary_file()` 这类受控接口，实现在 `genfile.c:pg_read_binary_file_common` 的 `pg_read_binary_file_common()`，还要过 `pg_read_server_files` 角色权限检查（见同文件 `convert_and_check_filename` 的说明）。
  
日常运维用 `pg_relation_filepath()` + 常规工具就够了；只有在做数据恢复级别的取证时才值得上受控接口。

**取舍三：连接用 Unix Socket 还是 TCP。**

Unix Socket 走本机文件系统权限，不经过网络栈，延迟更低也不占端口；TCP 跨机器时是唯一选择。当本机也在跑别的服务时，`listen_addresses` 配成 `localhost` 比留 `*` 更稳妥 —— 前者只开回环，后者把 5432 暴露到所有网卡。

## 小结

- 客户端视角是「库 → 表 → SQL」，服务端视角是「OID → 目录 → 文件」，两套命名通过 `pg_class` 这张系统表对齐。
- `pg_relation_filepath()` 的实现链是：`pg_class` 查询 → `RelFileLocator` → `GetRelationPath()` 的 sprintf，结果形如 `base/<dbOid>/<relNumber>`。
- 超过 1GB 会拆成 `16387`、`16387.1`、`16387.2` 一串独立文件，不是子目录。
- **OID 和 relfilenode 会分家**：`TRUNCATE`、`VACUUM FULL` 之后 relfilenode 变、OID 不变，脚本里别硬编码 OID。
- 视图不占数据文件（`pg_relation_filepath()` 返回 NULL），但定义持久化在 `pg_rewrite` 里，不是内存缓存。
- 认证方式由 `pg_hba.conf` 决定，不一定是密码；`pg_hba_file_rules` 是查这个的正解。
