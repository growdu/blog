---
description: "扩展怎么被插进 PostgreSQL：dlopen 装载与 PG_MODULE_MAGIC 的 ABI 校验、fmgr 调用约定、三十余个 hook 的全局单指针机制，以及 CREATE EXTENSION 读 control 文件跑脚本、用 pg_depend 记账。锚定 REL_18_7。"
tldr: "扩展三层接入内核：装载层 dlopen 加 ABI 校验；能力层要么写目录、要么挂 hook；生命周期层由 CREATE EXTENSION 跑版本化脚本并用 pg_depend 记账。"
difficulty: 3
---

# 扩展机制：hook、类型系统与 CREATE EXTENSION

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。扩展的三层接入：dlopen 装载与 `PG_MODULE_MAGIC` 的 ABI 校验、fmgr 调用约定与 `PG_FUNCTION_INFO_V1`、hook 清单与全局单指针取舍、类型系统扩展（`CREATE TYPE` 与操作符类）、`CREATE EXTENSION` 的 control 文件 / 脚本执行 / 依赖记账。源码锚定 REL_18_7（`/work/ai/cwork/postgres-rel18_7`） | 2026-12-11 |

> 这一章是「PostgreSQL 源码内核」L17 阶段的主线章。前面的深潜篇把
> `pg_stat_statements`、`pgvector`、`pgcrypto` 一个个拆开看，但它们**为什么
> 能装进内核**这个问题，一直没人正面回答。
>
> 读完这一章，你应该能回答：一个 `.so` 文件是怎么变成 PostgreSQL 里一个
> 可用的类型、一条 `CREATE FUNCTION`、一个索引操作符类的？扩展之间互相踩
> 脚时，踩的是哪一行？以及——`DROP EXTENSION` 凭什么能把你建的那一堆表、
> 函数、索引全部收走。
>
> 配套源码：REL_18_7（`/work/ai/cwork/postgres-rel18_7`）。行号一律以这棵树为准。

## 1 三层接入：扩展在 PostgreSQL 里的三张面孔

一个扩展想在 PostgreSQL 里做事，能走的路有三条，它们在源码里落在**完全
不同的目录**：

| 层 | 载体 | 谁在管 | 典型扩展点 | 源码落点 |
| --- | --- | --- | --- | --- |
| 装载层 | `.so` 共享库 | `dfmgr.c` | `dlopen` + `PG_MODULE_MAGIC` + `_PG_init` | `src/backend/utils/fmgr/dfmgr.c:internal_load_library` |
| 能力层 | hook 函数指针 / 目录表 | 编译进内核的全局变量 + 系统目录 | `planner_hook`、`ExecutorStart_hook`；`pg_type` / `pg_opclass` / `pg_am` | `src/backend/optimizer/plan/planner.c:planner_hook`、`src/include/catalog/pg_type.h:CATALOG` |
| 生命周期层 | `.control` + 版本化 `.sql` | `extension.c` | `CREATE EXTENSION` / `ALTER EXTENSION UPDATE` / `DROP EXTENSION` | `src/backend/commands/extension.c:CreateExtension` |

三层之间不是并列关系，而是**递进关系**：装载层回答「代码怎么进来」，能力层
回答「进来之后能改什么」，生命周期层回答「改出来的东西怎么记账和回收」。

```mermaid
flowchart TD
    subgraph L1["第一层：装载"]
        A1["后端首次需要某个 C 函数<br/>load_external_function()"]
        A2["internal_load_library()<br/>dlopen(RTLD_NOW|RTLD_GLOBAL)"]
        A3["dlsym 找 Pg_magic_func<br/>比对 Pg_magic_struct"]
        A4["_PG_init()<br/>装 hook、定义 GUC"]
        A1 --> A2 --> A3 --> A4
    end
    subgraph L2["第二层：能力"]
        B1["hook 路径<br/>全局单指针 xxx_hook"]
        B2["目录路径<br/>pg_type / pg_opclass / pg_am"]
        B3["pg_proc(prolang=internal)<br/>C 函数注册"]
        A4 --> B1
        A4 --> B2
    end
    subgraph L3["第三层：生命周期"]
        C1["CREATE EXTENSION"]
        C2["读 ext.control<br/>解析_extension_control_file()"]
        C3["执行 ext--ver.sql<br/>execute_extension_script()"]
        C4["pg_extension 元组<br/>+ pg_depend 成员记录"]
        C1 --> C2 --> C3 --> C4
        C5["DROP EXTENSION CASCADE<br/>RemoveExtensionById()"]
        C4 --> C5
    end
    B2 --> C3
    B3 --> C3
```

注意这张图里**没有箭头**从装载层直接指向生命周期层。`.so` 文件和 `.control`
文件是两回事：`pg_stat_statements` 既有 `pg_stat_statements.so`，也有
`pg_stat_statements.control` 和 `pg_stat_statements--1.12.sql`。前者进内存，
后者进目录。

## 2 二进制装载：dlopen、`PG_MODULE_MAGIC` 与 `_PG_init`

### 1 入口：谁在什么时候去 dlopen

后端**不会**在启动时把所有 `.so` 都加载进来。装载发生在**第一次真的要用
这个库里的函数**的时候。入口是 `load_external_function()`，
`src/backend/utils/fmgr/dfmgr.c:load_external_function`：

```c
// src/backend/utils/fmgr/dfmgr.c:94-138
void *
load_external_function(const char *filename, const char *funcname,
					   bool signalNotFound, void **filehandle)
{
	char	   *fullname;
	void	   *lib_handle;
	void	   *retval;

	/*
	 * For extensions with hardcoded '$libdir/' library names, we strip the
	 * prefix to allow the library search path to be used. This is done only
	 * for simple names (e.g., "$libdir/foo"), not for nested paths (e.g.,
	 * "$libdir/foo/bar").
	 *
	 * For nested paths, 'expand_dynamic_library_name' directly expands the
	 * '$libdir' macro, so we leave them untouched.
	 */
	if (strncmp(filename, "$libdir/", 8) == 0)
	{
		if (first_dir_separator(filename + 8) == NULL)
			filename += 8;
	}

	/* Expand the possibly-abbreviated filename to an exact path name */
	fullname = expand_dynamic_library_name(filename);

	/* Load the shared library, unless we already did */
	lib_handle = internal_load_library(fullname);

	/* Return handle if caller wants it */
	if (filehandle)
		*filehandle = lib_handle;

	/* Look up the function within the library. */
	retval = dlsym(lib_handle, funcname);

	if (retval == NULL && signalNotFound)
		ereport(ERROR,
				(errcode(ERRCODE_UNDEFINED_FUNCTION),
				 errmsg("could not find function \"%s\" in file \"%s\"",
						funcname, fullname)));

	pfree(fullname);
	return retval;
}
```

三个细节值得盯：

1. **`$libdir/` 前缀会被剥掉**（`dfmgr.c:load_external_function`）。剥掉之后，库名走
   `dynamic_library_path` 的搜索规则；不剥的话，`$libdir/foo` 会被当成
   嵌套路径直接展开，只能落在 `pkglibdir` 里。`btree_gin.control` 里写的
   `module_pathname = '$libdir/btree_gin'` 之所以能工作，靠的就是这一步。
2. **库名展开**在 `expand_dynamic_library_name()`，`src/backend/utils/fmgr/dfmgr.c:expand_dynamic_library_name`。
   带斜杠的路径走 `substitute_path_macro(name, "$libdir", pkglib_path)`
   （`dfmgr.c:expand_dynamic_library_name`）；不带斜杠的走 `find_in_path()`，按 `dynamic_library_path`
   逐个目录找，最后再补一次 `DLSUFFIX`。
3. **函数符号找不到时报错**，而不是返回 NULL 让你后面崩——`signalNotFound`
   为真时直接 `ereport(ERROR)`。

还有一条更严格的通道：`load_file()`（`src/backend/utils/fmgr/dfmgr.c:load_file`）。
它不查函数，只把库加载进来，用于 `shared_preload_libraries` 这类
「只加载不调用」的场景。传 `restricted = true` 时，库名必须以
`$libdir/plugins/` 开头且后面不能有目录分隔符——
`check_restricted_library_name()`，`src/backend/utils/fmgr/dfmgr.c:check_restricted_library_name`。

### 2 `internal_load_library()`：去重、dlopen、magic 校验

真正的装载在 `internal_load_library()`，`src/backend/utils/fmgr/dfmgr.c:internal_load_library`。
它做四件事：查重、dlopen、校验 magic 块、调 `_PG_init`。

```c
// src/backend/utils/fmgr/dfmgr.c:244-299
		file_scanner->handle = dlopen(file_scanner->filename, RTLD_NOW | RTLD_GLOBAL);
		if (file_scanner->handle == NULL)
		{
			load_error = dlerror();
			free(file_scanner);
			/* errcode_for_file_access might not be appropriate here? */
			ereport(ERROR,
					(errcode_for_file_access(),
					 errmsg("could not load library \"%s\": %s",
							libname, load_error)));
		}

		/* Check the magic function to determine compatibility */
		magic_func = (PGModuleMagicFunction)
			dlsym(file_scanner->handle, PG_MAGIC_FUNCTION_NAME_STRING);
		if (magic_func)
		{
			const Pg_magic_struct *magic_data_ptr = (*magic_func) ();

			/* Check ABI compatibility fields */
			if (magic_data_ptr->len != sizeof(Pg_magic_struct) ||
				memcmp(&magic_data_ptr->abi_fields, &magic_data,
					   sizeof(Pg_abi_values)) != 0)
			{
				/* copy data block before unlinking library */
				Pg_magic_struct module_magic_data = *magic_data_ptr;

				/* try to close library */
				dlclose(file_scanner->handle);
				free(file_scanner);

				/* issue suitable complaint */
				incompatible_module_error(libname, &module_magic_data.abi_fields);
			}

			/* Remember the magic block's location for future use */
			file_scanner->magic = magic_data_ptr;
		}
		else
		{
			/* try to close library */
			dlclose(file_scanner->handle);
			free(file_scanner);
			/* complain */
			ereport(ERROR,
					(errmsg("incompatible library \"%s\": missing magic block",
							libname),
					 errhint("Extension libraries are required to use the PG_MODULE_MAGIC macro.")));
		}

		/*
		 * If the library has a _PG_init() function, call it.
		 */
		PG_init = (PG_init_t) dlsym(file_scanner->handle, "_PG_init");
		if (PG_init)
			(*PG_init) ();
```

几个要点：

- **`RTLD_NOW | RTLD_GLOBAL`**（`dfmgr.c:internal_load_library`）。`RTLD_NOW` 表示符号缺失
  立刻报错，不要留到运行期；`RTLD_GLOBAL` 让库里的符号进入全局符号表，
  这样扩展 A 可以调用扩展 B 导出的函数。
- **查重有两层**。先按**路径字符串**比；比不上再
  `stat()` 拿 `st_dev` / `st_ino`，用 `SAME_INODE` 比。为什么要比第二层？
  因为同一个 `.so` 可以通过不同路径（符号链接）被引用，两次 dlopen 同一个
  inode 会导致 `_PG_init` 跑两遍、hook 装两遍。**同一进程内一个库只装一次**，
  这条规则是后面讲 hook 覆盖时的前提。
- **magic 块缺失就报错**。错误提示很直白：
  「Extension libraries are required to use the PG_MODULE_MAGIC macro.」
- **`_PG_init()` 是可选的**。有就调，没有就跳过。
  它是扩展**唯一**的「装载回调」——hook 装在这里，GUC 定义在这里，
  共享内存申请也在这里。

### 3 `PG_MODULE_MAGIC`：为什么非有不可

`PG_MODULE_MAGIC` 展开成一个导出的函数 `Pg_magic_func`，返回一块描述
「这个库是为哪个 ABI 编的」的结构体。定义在
`src/include/fmgr.h:version`：

```c
//  src/include/fmgr.h:473-492
/* Definition of the values we check to verify ABI compatibility */
typedef struct
{
	int			version;		/* PostgreSQL major version */
	int			funcmaxargs;	/* FUNC_MAX_ARGS */
	int			indexmaxkeys;	/* INDEX_MAX_KEYS */
	int			namedatalen;	/* NAMEDATALEN */
	int			float8byval;	/* FLOAT8PASSBYVAL */
	char		abi_extra[32];	/* see pg_config_manual.h */
} Pg_abi_values;

/* Definition of the magic block structure */
typedef struct
{
	int			len;			/* sizeof(this struct) */
	Pg_abi_values abi_fields;	/* see above */
	/* Remaining fields are zero unless filled via PG_MODULE_MAGIC_EXT */
	const char *name;			/* optional module name */
	const char *version;		/* optional module version */
} Pg_magic_struct;
```

宏本身：

```c
// src/include/fmgr.h:525-536
#define PG_MAGIC_FUNCTION_NAME Pg_magic_func
#define PG_MAGIC_FUNCTION_NAME_STRING "Pg_magic_func"

#define PG_MODULE_MAGIC \
extern PGDLLEXPORT const Pg_magic_struct *PG_MAGIC_FUNCTION_NAME(void); \
const Pg_magic_struct * \
PG_MAGIC_FUNCTION_NAME(void) \
{ \
	static const Pg_magic_struct Pg_magic_data = PG_MODULE_MAGIC_DATA(.name = NULL); \
	return &Pg_magic_data; \
} \
extern int no_such_variable
```

为什么需要它？因为 **C 的 ABI 不稳定**。`Pg_abi_values` 里那几项都是
「编译期可配置、且一旦配错就会炸」的参数：

| 字段 | 含义 | 配错的后果 |
| --- | --- | --- |
| `version` | PostgreSQL 主版本号 | 结构体布局整个对不上 |
| `funcmaxargs` | `FUNC_MAX_ARGS` | 函数参数数组大小不一致 |
| `indexmaxkeys` | `INDEX_MAX_KEYS` | 索引元组结构不一致 |
| `namedatalen` | `NAMEDATALEN` | `NameData` 大小不一致，符号名被截断 |
| `float8byval` | `FLOAT8PASSBYVAL` | `double` 是按值传还是按引用传 |
| `abi_extra` | 手工配置的 ABI 附加标记 | 由使用者自己定义语义 |

前五项由 `PG_MODULE_ABI_DATA` 宏自动填（`src/include/fmgr.h:PG_MODULE_ABI_DATA`），
最后一项由 `pg_config_manual.h` 里的 `FMGR_ABI_EXTRA` 决定。

**校验逻辑**在 `dfmgr.c:internal_load_library`：`len` 必须等于 `sizeof(Pg_magic_struct)`，
且 `abi_fields` 必须与服务器自己的 `magic_data` **逐字节相同**
（`memcmp`）。不满足就走 `incompatible_module_error()`，
`src/backend/utils/fmgr/dfmgr.c:incompatible_module_error`，它按差异类型给出四种不同的错误：

| 情形 | 消息 |
| --- | --- |
| 主版本不同 | `incompatible library "...": version mismatch` |
| `abi_extra` 不同 | `incompatible library "...": ABI mismatch` |
| 其它字段不同 | 逐项列出 `FUNC_MAX_ARGS` / `INDEX_MAX_KEYS` / `NAMEDATALEN` / `FLOAT8PASSBYVAL` 的差异 |
| 结构体长度或填充不同 | `magic block mismatch` + `Magic block has unexpected length or padding difference.` |

**这里有个常见的误解**：`.so` 的文件名带版本号（`foo-1.2.so`）并不能替代
magic 块。文件名是发行版打包时的事，magic 块是**编译时**写进二进制的
事实。两者对不上时，以 magic 块为准。

要带上模块名和版本，用 `PG_MODULE_MAGIC_EXT`（`src/include/fmgr.h:PG_MODULE_MAGIC_EXT`）。
`contrib/pg_stat_statements/pg_stat_statements.c:PG_MODULE_MAGIC_EXT` 就是这么写的：

```c
// contrib/pg_stat_statements/pg_stat_statements.c:74-77
PG_MODULE_MAGIC_EXT(
					.name = "pg_stat_statements",
					.version = PG_VERSION
);
```

注意 `PG_MODULE_MAGIC_EXT` **一个模块只能有一处**。因为它定义的是一个
同名导出函数 `Pg_magic_func`，写两遍就是重复符号。`src/include/fmgr.h`
的注释专门提了这件事。

### 4 `_PG_init()`：装载之后的第一件事

`_PG_init` 的声明在 `src/include/fmgr.h:_PG_init`（`extern PGDLLEXPORT void
_PG_init(void);`）。它做三件事：装 hook、定义 GUC、申请共享内存。

`pg_stat_statements` 的 `_PG_init` 开头有个很有代表性的判断，
`contrib/pg_stat_statements/pg_stat_statements.c:_PG_init`：

```c
//  contrib/pg_stat_statements/pg_stat_statements.c:384-396
void
_PG_init(void)
{
	/*
	 * In order to create our shared memory area, we have to be loaded via
	 * shared_preload_libraries.  If not, fall out without hooking into any of
	 * the main system.  (We don't throw error here because it seems useful to
	 * allow the pg_stat_statements functions to be created even when the
	 * module isn't active.  The functions must protect themselves against
	 * being called then, however.)
	 */
	if (!process_shared_preload_libraries_in_progress)
		return;
```

`process_shared_preload_libraries_in_progress` 这个标志由后端在
`process_shared_preload_libraries()` 里置位，
`src/backend/utils/init/miscinit.c:process_shared_preload_libraries`：

```c
// src/backend/utils/init/miscinit.c:1899-1911
/*
 * process any libraries that should be preloaded at postmaster start
 */
void
process_shared_preload_libraries(void)
{
	process_shared_preload_libraries_in_progress = true;
	load_libraries(shared_preload_libraries_string,
				   "shared_preload_libraries",
				   false);
	process_shared_preload_libraries_in_progress = false;
	process_shared_preload_libraries_done = true;
}
```

**这个标志是扩展作者判断「我现在处于 postmaster 早期启动阶段」的唯一
途径**。需要共享内存的扩展靠它决定是申请内存还是干脆不干活——因为
`CREATE EXTENSION pg_stat_statements` 会触发一次 `dlopen`，而此时后端
早已过了共享内存初始化阶段，再申请就晚了。

## 3 fmgr 协议：`PG_FUNCTION_INFO_V1` 与 C 函数的调用约定

### 5 一个 C 函数怎么变成 `CREATE FUNCTION`

SQL 侧写的是：

```sql
CREATE FUNCTION gin_btree_consistent(internal, int2, anyelement, int4, internal, internal)
RETURNS bool
AS 'MODULE_PATHNAME'
LANGUAGE C STRICT IMMUTABLE;
```

这句 SQL 落在 `contrib/btree_gin/btree_gin--1.0.sql:gin_btree_consistent`：

```sql
# contrib/btree_gin/btree_gin--1.0.sql:6-9
CREATE FUNCTION gin_btree_consistent(internal, int2, anyelement, int4, internal, internal)
RETURNS bool
AS 'MODULE_PATHNAME'
LANGUAGE C STRICT IMMUTABLE;
```

拆开看：`AS 'MODULE_PATHNAME'` 里的 `MODULE_PATHNAME` 会被扩展脚本执行器
替换成 control 文件里的 `module_pathname` 值（`$libdir/btree_gin`）；
`LANGUAGE C` 表示 `prolang` 指向 `internal` 这个伪语言；`prosrc` 存 C 函数
的**符号名**，`probin` 存**库名**。

这三个字段在 `src/include/catalog/pg_proc.h` 里：

- `prolang`：`pg_proc.h:CATALOG`，`Oid prolang BKI_DEFAULT(internal) BKI_LOOKUP(pg_language);`
- `prosrc`：`CATALOG()`，`text prosrc BKI_FORCE_NOT_NULL;`
- `probin`：`CATALOG()`，`text probin BKI_DEFAULT(_null_);`

`CREATE FUNCTION` 走的是 `fmgr_c_validator()`，`src/backend/catalog/pg_proc.c:fmgr_c_validator`。
它在**函数还没进 `pg_proc`** 的时候就先去加载库、验证信息记录，
`pg_proc.c:fmgr_c_validator`：

```c
	(void) load_external_function(probin, prosrc, true, &libraryhandle);
	(void) fetch_finfo_record(libraryhandle, prosrc);
```

所以 `CREATE FUNCTION ... LANGUAGE C` 如果符号名写错、或者忘了写
`PG_FUNCTION_INFO_V1`，会在 `CREATE` 的当场就报错，而不是等到第一次调用。

### 6 `PG_FUNCTION_INFO_V1`：它到底生成了什么

`src/include/fmgr.h:PG_FUNCTION_INFO_V1`：

```c
// src/include/fmgr.h:423-432
#define PG_FUNCTION_INFO_V1(funcname) \
extern PGDLLEXPORT Datum funcname(PG_FUNCTION_ARGS); \
extern PGDLLEXPORT const Pg_finfo_record * CppConcat(pg_finfo_,funcname)(void); \
const Pg_finfo_record * \
CppConcat(pg_finfo_,funcname) (void) \
{ \
	static const Pg_finfo_record my_finfo = { 1 }; \
	return &my_finfo; \
} \
extern int no_such_variable
```

它做两件事：

1. 生成函数自己的 `extern` 声明（`Datum funcname(PG_FUNCTION_ARGS)`），
   免得你再写一遍。
2. 生成一个**信息函数** `pg_finfo_<funcname>`，返回
   `Pg_finfo_record{ api_version = 1 }`。

那个 `api_version` 是**调用约定版本号**。C 函数的调用约定会变（比如 PG 9.1
改过一次 `PG_FUNCTION_ARGS` 的传参方式），这个数字就是版本标记。服务端
在 `fetch_finfo_record()` 里检查它：

```c
// src/backend/utils/fmgr/fmgr.c:454-474
const Pg_finfo_record *
fetch_finfo_record(void *filehandle, const char *funcname)
{
	char	   *infofuncname;
	PGFInfoFunction infofunc;
	const Pg_finfo_record *inforec;

	infofuncname = psprintf("pg_finfo_%s", funcname);

	/* Try to look up the info function */
	infofunc = (PGFInfoFunction) lookup_external_function(filehandle,
														  infofuncname);
	if (infofunc == NULL)
	{
		ereport(ERROR,
				(errcode(ERRCODE_UNDEFINED_FUNCTION),
				 errmsg("could not find function information for function \"%s\"",
						funcname),
				 errhint("SQL-callable functions need an accompanying PG_FUNCTION_INFO_V1(funcname).")));
		return NULL;			/* silence compiler */
	}
```

注意 `psprintf("pg_finfo_%s", funcname)`（`fmgr.c:fetch_finfo_record`）——信息函数的名字是
**按约定拼出来的**。这解释了为什么 `PG_FUNCTION_INFO_V1` 必须紧挨着函数
定义写：它生成的符号名由函数名决定。

`fetch_finfo_record()` 被调用两次：`CREATE FUNCTION` 时的
`fmgr_c_validator()`（`pg_proc.c:fmgr_c_validator`），以及第一次真正调用时的
`fmgr_info_C_lang()`，`src/backend/utils/fmgr/fmgr.c:fmgr_info_C_lang`：

```c
// src/backend/utils/fmgr/fmgr.c:385-390
		/* Look up the function itself */
		user_fn = load_external_function(probinstring, prosrcstring, true,
										 &libraryhandle);

		/* Get the function information record (real or default) */
		inforec = fetch_finfo_record(libraryhandle, prosrcstring);
```

第二次调用之后，`user_fn` 和 `inforec` 会被缓存进 C 函数的哈希表
（`lookup_C_func()`，`fmgr.c:fmgr_info_C_lang`），后续调用不再走 `dlsym`。

### 7 调用约定本身：`PG_FUNCTION_ARGS`

`PG_FUNCTION_ARGS` 展开成 `FunctionCallInfo fcinfo`，
`src/include/fmgr.h:PG_FUNCTION_ARGS`。扩展里写的函数体长这样：

```c
PG_FUNCTION_INFO_V1(my_func);

Datum
my_func(PG_FUNCTION_ARGS)
{
    int32 arg = PG_GETARG_INT32(0);
    PG_RETURN_INT32(arg + 1);
}
```

要点：

- 参数从 `fcinfo` 里取，个数用 `PG_NARGS()`（`src/include/fmgr.h:PG_NARGS`）
  判断——可变参数函数（`VARIADIC`）的 `nargs` 是负数。
- 返回值用 `PG_RETURN_*` 系列宏。返回 `Datum`，而 `Datum` 只是一个
  机器字：定长类型按值传，变长类型传的是指向 `varlena` 的指针。
  **这正是 `Pg_abi_values` 里 `float8byval` 那一项存在的理由**——
  同样的 `Datum`，在 `FLOAT8PASSBYVAL` 为真和为假两种编译配置下，
  语义完全不同。

### 8 PG 18 新增的函数级 hook：`fmgr_hook`

PG 18 给 fmgr 加了一对 hook，`src/include/fmgr.h:FmgrHookEventType`：

```c
// src/include/fmgr.h:841-857
typedef enum FmgrHookEventType
{
	FHET_START,
	FHET_END,
	FHET_ABORT,
} FmgrHookEventType;

typedef bool (*needs_fmgr_hook_type) (Oid fn_oid);

typedef void (*fmgr_hook_type) (FmgrHookEventType event,
								FmgrInfo *flinfo, Datum *arg);

extern PGDLLIMPORT needs_fmgr_hook_type needs_fmgr_hook;
extern PGDLLIMPORT fmgr_hook_type fmgr_hook;

#define FmgrHookIsNeeded(fn_oid)							\
	(!needs_fmgr_hook ? false : (*needs_fmgr_hook)(fn_oid))
```

它在函数调用的三个点上触发，`src/backend/utils/fmgr/fmgr.c`：

| 事件 | 触发点 | 语义 |
| --- | --- | --- |
| `FHET_START` | `fmgr.c:fmgr_security_definer` | 函数即将执行 |
| `FHET_ABORT` | 同上 | 函数因错误中止（`PG_CATCH` 里） |
| `FHET_END` | 同上 | 函数正常返回后 |

```c
// src/backend/utils/fmgr/fmgr.c:769-774
	if (fcache->configNames != NIL)
		AtEOXact_GUC(true, save_nestlevel);
	if (OidIsValid(fcache->userid))
		SetUserIdAndSecContext(save_userid, save_sec_context);
	if (fmgr_hook)
		(*fmgr_hook) (FHET_END, &fcache->flinfo, &fcache->arg);
```

`needs_fmgr_hook` 是一个**过滤器**：返回 false 的函数 OID 完全不进 hook。
这是 PG 18 为了避免「所有函数调用都走一遍 hook」而加的性能闸门。

## 4 hook 清单：全局单指针与分层视图

### 9 hook 是什么

hook 是编译进内核的**全局函数指针**。内核在关键位置写成：

```c
// src/backend/tcop/utility.c:513-525
	/*
	 * We provide a function hook variable that lets loadable plugins get
	 * control when ProcessUtility is called.  Such a plugin would normally
	 * call standard_ProcessUtility().
	 */
	if (ProcessUtility_hook)
		(*ProcessUtility_hook) (pstmt, queryString, readOnlyTree,
								context, params, queryEnv,
								dest, qc);
	else
		standard_ProcessUtility(pstmt, queryString, readOnlyTree,
								context, params, queryEnv,
								dest, qc);
```

三段式：**判空 → 调 hook → 否则走标准实现**。扩展把自己的函数指针塞进
`ProcessUtility_hook`，并在需要时调用 `standard_ProcessUtility()` 把活
转交回内核。

### 10 全量清单（按插入层分组）

下面这张表是 REL_18_7 里 `extern PGDLLIMPORT ..._hook` 声明的完整清单，
按「插入到内核的哪一层」分组。**每一行都标了全局变量的定义处和实际调用点**。

| 层 | hook 变量 | 全局定义 | 调用点 | 能插手什么 |
| --- | --- | --- | --- | --- |
| 解析 | `post_parse_analyze_hook` | `src/backend/parser/analyze.c:post_parse_analyze_hook` | `src/backend/parser/analyze.c:parse_analyze_fixedparams` | 改写 `Query` 树、加 `RangeTblEntry` |
| 规划 | `planner_hook` | `src/backend/optimizer/plan/planner.c:planner_hook` | `src/backend/optimizer/plan/planner.c:planner` | 接管整个规划过程 |
| 规划 | `create_upper_paths_hook` | `src/backend/optimizer/plan/planner.c:create_upper_paths_hook` | `src/backend/optimizer/plan/planner.c:grouping_planner` | 给 GROUP BY / ORDER BY / DISTINCT / 窗口这类上层关系加路径 |
| 规划 | `set_rel_pathlist_hook` | `src/backend/optimizer/path/allpaths.c:set_rel_pathlist_hook` | `src/backend/optimizer/path/allpaths.c:set_rel_pathlist` | 替换某个关系的基础路径集 |
| 规划 | `set_join_pathlist_hook` | `src/backend/optimizer/path/joinpath.c:set_join_pathlist_hook` | `src/backend/optimizer/path/joinpath.c:add_paths_to_joinrel` | 替换某个连接的路径集 |
| 规划 | `join_search_hook` | `src/backend/optimizer/path/allpaths.c:join_search_hook` | `src/backend/optimizer/path/allpaths.c:make_rel_from_joinlist` | 接管 join 搜索算法 |
| 规划 | `get_relation_info_hook` | `src/backend/optimizer/util/plancat.c:get_relation_info_hook` | `src/backend/optimizer/util/plancat.c:get_relation_info` | 改写 `RelOptInfo`（表/索引的统计口径） |
| 规划 | `get_relation_stats_hook` | `src/backend/utils/adt/selfuncs.c:get_relation_stats_hook` | `src/backend/utils/adt/selfuncs.c:examine_simple_variable` | 伪造关系统计信息 |
| 规划 | `get_index_stats_hook` | `src/backend/utils/adt/selfuncs.c:get_index_stats_hook` | `src/backend/utils/adt/selfuncs.c:examine_variable` | 伪造索引统计信息 |
| 规划 | `get_attavgwidth_hook` | `src/backend/utils/cache/lsyscache.c:get_attavgwidth_hook` | `src/backend/utils/cache/lsyscache.c:get_attavgwidth` | 伪造列宽 |
| 执行 | `ExecutorStart_hook` | `src/backend/executor/execMain.c:ExecutorStart_hook` | `src/backend/executor/execMain.c:ExecutorStart` | 执行器启动时插自定义节点 |
| 执行 | `ExecutorRun_hook` | `src/backend/executor/execMain.c:ExecutorRun_hook` | `src/backend/executor/execMain.c:ExecutorRun` | 接管执行循环 |
| 执行 | `ExecutorFinish_hook` | `src/backend/executor/execMain.c:ExecutorFinish_hook` | `src/backend/executor/execMain.c:ExecutorFinish` | 执行收尾 |
| 执行 | `ExecutorEnd_hook` | `src/backend/executor/execMain.c:ExecutorEnd_hook` | `src/backend/executor/execMain.c:ExecutorEnd` | 执行器销毁 |
| 执行 | `ExecutorCheckPerms_hook` | `src/backend/executor/execMain.c:ExecutorCheckPerms_hook` | `src/backend/executor/execMain.c:ExecCheckPermissions` | 改写权限检查结果 |
| 执行 | `fmgr_hook` / `needs_fmgr_hook` | `src/include/fmgr.h:needs_fmgr_hook` | `src/backend/utils/fmgr/fmgr.c:fmgr_security_definer` | 函数进入 / 退出 / 中止 |
| 工具命令 | `ProcessUtility_hook` | `src/backend/tcop/utility.c:ProcessUtility_hook` | `src/backend/tcop/utility.c:ProcessUtility` | 拦截 `CREATE` / `ALTER` / `DROP` 等 utility 命令 |
| 目录 | `object_access_hook` | `src/backend/catalog/objectaccess.c:object_access_hook` | `src/backend/catalog/objectaccess.c:RunObjectPostCreateHook` | 感知对象的创建 / 删除 / 截断 / 改属主 |
| 共享内存 | `shmem_request_hook` | `src/backend/utils/init/miscinit.c:shmem_request_hook` | `src/backend/utils/init/miscinit.c:process_shmem_requests` | postmaster 启动时追加共享内存请求 |
| 共享内存 | `shmem_startup_hook` | `src/backend/storage/ipc/ipci.c:shmem_startup_hook` | `src/backend/storage/ipc/ipci.c:AttachSharedMemoryStructs` | 附加并初始化自己的共享内存 |
| 日志 | `emit_log_hook` | `src/backend/utils/error/elog.c:emit_log_hook` | `src/backend/utils/error/elog.c:EmitErrorReport` | 重定向日志输出 |
| EXPLAIN | `ExplainOneQuery_hook` | `src/backend/commands/explain.c:ExplainOneQuery_hook` | `src/backend/commands/explain.c:ExplainOneQuery` | 改写 `EXPLAIN` 的整体输出 |
| EXPLAIN | `explain_per_plan_hook` | `src/backend/commands/explain.c:explain_per_plan_hook` | `src/backend/commands/explain.c:ExplainOnePlan` | 每条计划节点追加说明 |
| EXPLAIN | `explain_per_node_hook` | `src/backend/commands/explain.c:explain_per_node_hook` | `src/backend/commands/explain.c:ExplainNode` | 每个节点追加说明 |
| EXPLAIN | `explain_get_index_name_hook` | `src/backend/commands/explain.c:explain_get_index_name_hook` | `src/backend/commands/explain.c:explain_get_index_name` | 改写索引名的显示 |
| EXPLAIN | `explain_validate_options_hook` | `src/backend/commands/explain_state.c:explain_validate_options_hook` | `src/backend/commands/explain_state.c:ParseExplainOptionList` | 自定义 `EXPLAIN` 选项的校验 |
| 认证 | `check_password_hook` | `src/backend/commands/user.c:check_password_hook` | `src/backend/commands/user.c:CreateRole` | 接管口令校验 |
| 认证 | `ClientAuthentication_hook` | `src/backend/libpq/auth.c:ClientAuthentication_hook` | `src/backend/libpq/auth.c:ClientAuthentication` | 接管客户端认证状态机 |
| 行级安全 | `row_security_policy_hook_permissive` | `src/backend/rewrite/rowsecurity.c:row_security_policy_hook_permissive` | `src/backend/rewrite/rowsecurity.c:get_policies_for_relation` | 放宽或收紧 RLS 策略 |

> **注意**：这 30 个 hook 全部是**单个全局指针**。没有链表，没有优先级，
> 没有「按名字注册」的机制。想挂 hook，只能覆盖那个指针。

### 11 分层视图

```mermaid
flowchart TD
    subgraph PRE["解析层"]
        H1["post_parse_analyze_hook"]
    end
    subgraph PLAN["规划层"]
        H2["planner_hook"]
        H3["create_upper_paths_hook"]
        H4["set_rel_pathlist_hook"]
        H5["set_join_pathlist_hook"]
        H6["join_search_hook"]
        H7["get_relation_info_hook"]
        H8["get_relation_stats_hook"]
        H9["get_index_stats_hook"]
    end
    subgraph EXEC["执行层"]
        H10["ExecutorStart_hook"]
        H11["ExecutorRun_hook"]
        H12["ExecutorFinish_hook"]
        H13["ExecutorEnd_hook"]
        H14["ExecutorCheckPerms_hook"]
        H15["fmgr_hook"]
    end
    subgraph UTIL["工具命令层"]
        H16["ProcessUtility_hook"]
        H17["object_access_hook"]
    end
    subgraph BOOT["进程启动层"]
        H18["shmem_request_hook"]
        H19["shmem_startup_hook"]
        H20["process_shared_preload_libraries_in_progress"]
    end
    PRE --> PLAN --> EXEC
    PLAN --> UTIL
    BOOT -.->|"后端启动即装好"| PLAN
    BOOT -.->|"后端启动即装好"| EXEC
    BOOT -.->|"后端启动即装好"| UTIL
```

### 12 单指针的取舍：覆盖、链式与装载顺序

**问题**：hook 是单指针，两个扩展都装同一个 hook，后装的把先装的覆盖了。
`pg_stat_statements` 的解法是**链式保存**：

```c
// contrib/pg_stat_statements/pg_stat_statements.c:467-488
	/*
	 * Install hooks.
	 */
	prev_shmem_request_hook = shmem_request_hook;
	shmem_request_hook = pgss_shmem_request;
	prev_shmem_startup_hook = shmem_startup_hook;
	shmem_startup_hook = pgss_shmem_startup;
	prev_post_parse_analyze_hook = post_parse_analyze_hook;
	post_parse_analyze_hook = pgss_post_parse_analyze;
	prev_planner_hook = planner_hook;
	planner_hook = pgss_planner;
	prev_ExecutorStart = ExecutorStart_hook;
	ExecutorStart_hook = pgss_ExecutorStart;
	prev_ExecutorRun = ExecutorRun_hook;
	ExecutorRun_hook = pgss_ExecutorRun;
	prev_ExecutorFinish = ExecutorFinish_hook;
	ExecutorFinish_hook = pgss_ExecutorFinish;
	prev_ExecutorEnd = ExecutorEnd_hook;
	ExecutorEnd_hook = pgss_ExecutorEnd;
	prev_ProcessUtility = ProcessUtility_hook;
	ProcessUtility_hook = pgss_ProcessUtility;
}
```

规律很清楚：**先把旧指针存进 `prev_xxx`，再把自己的挂上去**。挂上之后，
自己的函数里要先调 `prev_xxx`，再干自己的活，最后把控制权交回去。

这个模式有两处容易写错：

1. **顺序反了**。写成 `shmem_request_hook = pgss_shmem_request;`
   再 `prev_shmem_request_hook = shmem_request_hook;`，存下来的就是**自己**，
   调 `prev_*` 就是无限递归。
2. **忘了在 `_PG_init` 里装**。`pg_stat_statements` 的 `_PG_init` 开头就
   有一道 `if (!process_shared_preload_libraries_in_progress) return;`
   的闸门——没进 `shared_preload_libraries` 的库，`_PG_init` 会被
   `CREATE EXTENSION` 触发一次，此时装 hook 就晚了（后端已经过了共享内存
   初始化，而且 hook 装在当前会话里也没用）。

**装载顺序**由谁决定？由 `shared_preload_libraries` 里字符串的顺序决定。
`process_shared_preload_libraries()`（`miscinit.c:process_shared_preload_libraries`）按顺序
`load_libraries()`，每个库的 `_PG_init` 依次执行。所以：

- `shared_preload_libraries = 'a, b'` ⇒ `a._PG_init` 先跑，`a` 的 hook
  在内层，`b` 的 hook 在外层；
- 谁先谁后决定了**链式调用的嵌套顺序**：后装的扩展在钩子里被先调用，
  它再调 `prev_*` 时才轮到先装的扩展。

**取舍**很明确：单指针机制实现简单、调用开销接近零（一次判空加一次间接
调用），代价是扩展之间必须**约定好顺序**并且自己写链式代码。PG 18 的
`fmgr_hook` 加了 `needs_fmgr_hook` 过滤器，也是在这条路上继续做减法——
让 hook 更便宜，才敢让更多扩展去挂。

## 5 类型系统扩展：`CREATE TYPE`、操作符类与 I/O 函数

### 13 为什么类型扩展必须进目录

类型不是代码，是**数据**。一个类型的定义要回答的问题是：它占多少字节、
怎么和别的类型比较、怎么在磁盘上存、怎么在文本格式里打印和解析、
怎么算选择性。这些答案必须对**所有后端**一致，所以只能放进系统目录，
而不是藏在某个 `.so` 里。

`pg_type` 里和扩展关系最紧的是 I/O 函数，`src/include/catalog/pg_type.h:CATALOG`：

```c
// src/include/catalog/pg_type.h:128-149
	/*
	 * I/O conversion procedures for the datatype.
	 */

	/* text format (required) */
	regproc		typinput BKI_ARRAY_DEFAULT(array_in) BKI_LOOKUP(pg_proc);
	regproc		typoutput BKI_ARRAY_DEFAULT(array_out) BKI_LOOKUP(pg_proc);

	/* binary format (optional) */
	regproc		typreceive BKI_ARRAY_DEFAULT(array_recv) BKI_LOOKUP_OPT(pg_proc);
	regproc		typsend BKI_ARRAY_DEFAULT(array_send) BKI_LOOKUP_OPT(pg_proc);

	/*
	 * I/O functions for optional type modifiers.
	 */
	regproc		typmodin BKI_DEFAULT(-) BKI_LOOKUP_OPT(pg_proc);
	regproc		typmodout BKI_DEFAULT(-) BKI_LOOKUP_OPT(pg_proc);

	/*
	 * Custom ANALYZE procedure for the datatype (0 selects the default).
	 */
	regproc		typanalyze BKI_DEFAULT(-) BKI_ARRAY_DEFAULT(array_typanalyze) BKI_LOOKUP_OPT(pg_proc);
```

| 字段 | 必填？ | 干什么 |
| --- | --- | --- |
| `typinput` | 必填 | 文本 → 内部表示 |
| `typoutput` | 必填 | 内部表示 → 文本 |
| `typreceive` / `typsend` | 可选 | 二进制格式的收发，用于二进制 COPY 和逻辑复制 |
| `typmodin` / `typmodout` | 可选 | 类型修饰符（`varchar(32)` 里的那个 32）的进出 |
| `typanalyze` | 可选 | 自定义 `ANALYZE` 采集统计信息 |

**文本格式的 I/O 函数是必填的**，因为 `pg_dump`、客户端协议、错误信息里的
类型显示全靠它。一个类型只有二进制 I/O 而没有文本 I/O，连
`pg_dump` 都跑不起来。

`CREATE TYPE` 的入口是 `DefineType()`，`src/backend/commands/typecmds.c:DefineType`。
创建**基础类型**要求超级用户权限，`typecmds.c:DefineType`：

```
				 errmsg("must be superuser to create a base type")));
```

这个限制有实质原因：基础类型要定义存储表示和 I/O 函数，
`LANGUAGE C` 的 I/O 函数意味着**要加载并执行任意 C 代码**。

### 14 操作符类：把类型接到索引方法上

类型本身没有用——得能排序、能比较、能建索引。连接类型和索引方法的是
**操作符类**（opclass）。

`DefineOpClass()` 在 `src/backend/commands/opclasscmds.c:DefineOpClass`。它做的第一件
事是去查索引方法的「接口说明书」：

```c
// src/backend/commands/opclasscmds.c:370-389
	/* Get necessary info about access method */
	tup = SearchSysCache1(AMNAME, CStringGetDatum(stmt->amname));
	if (!HeapTupleIsValid(tup))
		ereport(ERROR,
				(errcode(ERRCODE_UNDEFINED_OBJECT),
				 errmsg("access method \"%s\" does not exist",
						stmt->amname)));

	amform = (Form_pg_am) GETSTRUCT(tup);
	amoid = amform->oid;
	amroutine = GetIndexAmRoutineByAmId(amoid, false);
	ReleaseSysCache(tup);

	maxOpNumber = amroutine->amstrategies;
	/* if amstrategies is zero, just enforce that op numbers fit in int16 */
	if (maxOpNumber <= 0)
		maxOpNumber = SHRT_MAX;
	maxProcNumber = amroutine->amsupport;
	optsProcNumber = amroutine->amoptsprocnum;
	amstorage = amroutine->amstorage;
```

`amroutine` 的类型是 `IndexAmRoutine`，`src/include/access/amapi.h:IndexAmRoutine`：

```c
//  src/include/access/amapi.h:226-244
/*
 * API struct for an index AM.  Note this must be stored in a single palloc'd
 * chunk of memory.
 */
typedef struct IndexAmRoutine
{
	NodeTag		type;

	/*
	 * Total number of strategies (operators) by which we can traverse/search
	 * this AM.  Zero if AM does not have a fixed set of strategy assignments.
	 */
	uint16		amstrategies;
	/* total number of support functions that this AM uses */
	uint16		amsupport;
	/* opclass options support function number or 0 */
	uint16		amoptsprocnum;
	/* does AM support ORDER BY indexed column's value? */
	bool		amcanorder;
```

`amstrategies` 决定操作符编号的上限，`amsupport` 决定支持函数编号的上限。
`btree_gin` 给 GIN 加 `int2` 的操作符类时，就得按 GIN 的这两个数字来编号。

一个完整的操作符类声明长这样，
`contrib/btree_gin/btree_gin--1.0.sql:int2_ops`：

```sql
# contrib/btree_gin/btree_gin--1.0.sql:26-35
CREATE OPERATOR CLASS int2_ops
DEFAULT FOR TYPE int2 USING gin
AS
    OPERATOR        1       <,
    OPERATOR        2       <=,
    OPERATOR        3       =,
    OPERATOR        4       >=,
    OPERATOR        5       >,
    FUNCTION        1       btint2cmp(int2,int2),
    FUNCTION        2       gin_extract_value_int2(int2, internal),
```

注意 `OPERATOR 1 <` 这种写法：**策略编号（1~5）对应 GIN 的策略语义**，
`FUNCTION 1 btint2cmp` 是支持函数。`pg_opclass` 里存的是
`opcintype`（操作符类针对的类型，`src/include/catalog/pg_opclass.h:CATALOG`）
和 `opcdefault`（是不是该类型的默认操作符类，`pg_opclass.h:CATALOG`）；
真正的操作符和函数分别落在 `pg_amop` 和 `pg_amproc` 里。

**创建操作符类同样要求超级用户**，`opclasscmds.c:DefineOpClass`。理由写在上面的
注释里：内核没有办法校验你给的这一组操作符和
函数是否自洽，而索引机制调用这些函数时**不做权限检查**。

### 15 三种「非 hook」的扩展点对比

| 扩展点 | 载体 | 注册方式 | 内核怎么找到它 | 能不能被两个扩展同时用 |
| --- | --- | --- | --- | --- |
| 类型 | `pg_type` + `pg_proc` | `CREATE TYPE` | 按类型 OID 查目录 | 能，各管各的类型 |
| 操作符类 | `pg_opclass` / `pg_amop` / `pg_amproc` | `CREATE OPERATOR CLASS` | 按 `(AM, 类型)` 查目录 | 能，不同类型可各建一个 |
| 索引 AM | `pg_am` + `IndexAmRoutine` | `CREATE ACCESS METHOD` | 按 AM OID 查 `amhandler` | 一个 AM 只能有一个 handler |
| FDW | `pg_foreign_data_wrapper` + `FdwRoutine` | `CREATE FOREIGN DATA WRAPPER` | 按 FDW OID 查 `fdwhandler` | 一个 FDW 只能有一个 handler |

前两行是**多租户**的：目录里可以有很多个操作符类，谁也不覆盖谁。
后两行是**单槽位**的：一个索引访问方法、一个 FDW，只能有一个实现者。

`FdwRoutine` 的结构在 `src/include/foreign/fdwapi.h:FdwRoutine`：

```c
// src/include/foreign/fdwapi.h:204-215
typedef struct FdwRoutine
{
	NodeTag		type;

	/* Functions for scanning foreign tables */
	GetForeignRelSize_function GetForeignRelSize;
	GetForeignPaths_function GetForeignPaths;
	GetForeignPlan_function GetForeignPlan;
	BeginForeignScan_function BeginForeignScan;
	IterateForeignScan_function IterateForeignScan;
	ReScanForeignScan_function ReScanForeignScan;
	EndForeignScan_function EndForeignScan;
```

**对比 hook**：FDW 是「**注册式**」的——你把一整套函数指针填进
`FdwRoutine`，内核按 FDW 名字找到你的 handler，再从 handler 里取对应的
函数指针。而 hook 是「**抢占式**」的——你直接改写内核里的全局指针。

注册式的代价是要写一整套固定接口，回报是**多个扩展互不干扰**。
抢占式的代价是**单槽位**，回报是**灵活**——你可以插在内核流程的任意位置，
而不只是几个预留好的接口。

## 6 `CREATE EXTENSION` 生命周期

### 16 control 文件：扩展的身份证

`CREATE EXTENSION btree_gin` 的第一步是找 `btree_gin.control`。这个文件
用**和 `postgresql.conf` 同一个解析器**来读（`ParseConfigFp()`，
`src/backend/commands/extension.c:parse_extension_control_file`）。

`pg_stat_statements` 的 control 文件只有四行，
`contrib/pg_stat_statements/pg_stat_statements.control`：

```
# contrib/pg_stat_statements/pg_stat_statements.control:1-5
# pg_stat_statements extension
comment = 'track planning and execution statistics of all SQL statements executed'
default_version = '1.12'
module_pathname = '$libdir/pg_stat_statements'
relocatable = true
```

解析结果填进 `ExtensionControlFile` 结构，
`src/backend/commands/extension.c:ExtensionControlFile`：

```c
// src/backend/commands/extension.c:87-106
typedef struct ExtensionControlFile
{
	char	   *name;			/* name of the extension */
	char	   *basedir;		/* base directory where control and script
								 * files are located */
	char	   *control_dir;	/* directory where control file was found */
	char	   *directory;		/* directory for script files */
	char	   *default_version;	/* default install target version, if any */
	char	   *module_pathname;	/* string to substitute for
									 * MODULE_PATHNAME */
	char	   *comment;		/* comment, if any */
	char	   *schema;			/* target schema (allowed if !relocatable) */
	bool		relocatable;	/* is ALTER EXTENSION SET SCHEMA supported? */
	bool		superuser;		/* must be superuser to install? */
	bool		trusted;		/* allow becoming superuser on the fly? */
	int			encoding;		/* encoding of the script file, or -1 */
	List	   *requires;		/* names of prerequisite extensions */
	List	   *no_relocate;	/* names of prerequisite extensions that
								 * should not be relocated */
} ExtensionControlFile;
```

| 字段 | 作用 | 典型取值 |
| --- | --- | --- |
| `default_version` | 不指定 `VERSION` 时装哪个版本 | `'1.12'` |
| `module_pathname` | 脚本里 `MODULE_PATHNAME` 的替换值 | `'$libdir/pg_stat_statements'` |
| `relocatable` | 允许 `ALTER EXTENSION ... SET SCHEMA` | `true` |
| `superuser` | 只有超级用户能装 | 默认 `true` |
| `trusted` | 非超级用户也能装（装时临时提权） | `true`（`pg_trgm` 就是） |
| `schema` | 固定安装 schema（与 `relocatable` 互斥） | `'public'` |
| `requires` | 依赖的其它扩展 | `['vector']` |
| `comment` | 写进 `pg_description`，`pg_available_extensions` 里能看到 | 任意文本 |

**`relocatable` 和 `schema` 互斥**：`extension.c:parse_extension_control_file` 会报
「parameter \"schema\" cannot be specified when \"relocatable\" is true」。
道理很直白——一个可以随时搬家的扩展，不能钉死在某个 schema 里。

### 17 脚本命名与执行

脚本文件名有固定的两种形态，`get_extension_script_filename()`，
`src/backend/commands/extension.c:get_extension_script_filename`：

```c
// src/backend/commands/extension.c:605-625
static char *
get_extension_script_filename(ExtensionControlFile *control,
							  const char *from_version, const char *version)
{
	char	   *result;
	char	   *scriptdir;

	scriptdir = get_extension_script_directory(control);

	result = (char *) palloc(MAXPGPATH);
	if (from_version)
		snprintf(result, MAXPGPATH, "%s/%s--%s--%s.sql",
				 scriptdir, control->name, from_version, version);
	else
		snprintf(result, MAXPGPATH, "%s/%s--%s.sql",
				 scriptdir, control->name, version);

	pfree(scriptdir);

	return result;
}
```

- `btree_gin--1.0.sql`：初次安装脚本。
- `btree_gin--1.0--1.1.sql`：从 1.0 升到 1.1 的增量脚本。

`CREATE EXTENSION` 的主流程在 `CreateExtensionInternal()`，
`src/backend/commands/extension.c:CreateExtensionInternal`。它读 control 文件、解析版本、
决定 schema、装前置扩展，最后写 `pg_extension` 元组并执行脚本，
`extension.c:CreateExtensionInternal`：

```c
// src/backend/commands/extension.c:2106-2129
	/*
	 * Insert new tuple into pg_extension, and create dependency entries.
	 */
	address = InsertExtensionTuple(control->name, extowner,
								   schemaOid, control->relocatable,
								   versionName,
								   PointerGetDatum(NULL),
								   PointerGetDatum(NULL),
								   requiredExtensions);
	extensionOid = address.objectId;

	/*
	 * Apply any control-file comment on extension
	 */
	if (control->comment != NULL)
		CreateComments(extensionOid, ExtensionRelationId, 0, control->comment);

	/*
	 * Execute the installation script file
	 */
	execute_extension_script(extensionOid, control,
							 NULL, versionName,
							 requiredSchemas,
							 schemaOid, schemaName);
```

脚本执行的核心是 `execute_sql_string()`（`extension.c:execute_sql_string`）——它把整个
脚本当成一个 SQL 字符串交给 `pg_parse_query()`，
然后一条一条执行。

这里有一个硬限制：**扩展脚本里不能有事务控制语句**。
`src/backend/commands/extension.c:execute_sql_string`：

```c
// src/backend/commands/extension.c:1138-1153
			else
			{
				if (IsA(stmt->utilityStmt, TransactionStmt))
					ereport(ERROR,
							(errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
							 errmsg("transaction control statements are not allowed within an extension script")));

				ProcessUtility(stmt,
							   sql,
							   false,
							   PROCESS_UTILITY_QUERY,
							   NULL,
							   NULL,
							   dest,
							   NULL);
			}
```

`BEGIN` / `COMMIT` / `ROLLBACK` 都不行。原因是整个扩展安装本身就跑在
一个事务里，脚本再控制事务，内核就没法保证「要么全装上，要么全没装」。

**脚本执行时的环境**由 `execute_extension_script()` 布置，
`extension.c:execute_extension_script` 开头这段管权限：

```c
// src/backend/commands/extension.c:1297-1338
execute_extension_script(Oid extensionOid, ExtensionControlFile *control,
						 const char *from_version,
						 const char *version,
						 List *requiredSchemas,
						 Oid schemaOid,
						 const char *schemaName)
{
	bool		switch_to_superuser = false;
	char	   *filename;
	Oid			save_userid = 0;
	int			save_sec_context = 0;
	int			save_nestlevel;
	StringInfoData pathbuf;
	ListCell   *lc;
	ListCell   *lc2;

	/*
	 * Enforce superuser-ness if appropriate.  We postpone these checks until
	 * here so that the control flags are correctly associated with the right
	 * script(s) if they happen to be set in secondary control files.
	 */
	if (control->superuser && !superuser())
	{
		if (extension_is_trusted(control))
			switch_to_superuser = true;
		else if (from_version == NULL)
			ereport(ERROR,
					(errcode(ERRCODE_INSUFFICIENT_PRIVILEGE),
					 errmsg("permission denied to create extension \"%s\"",
							control->name),
					 control->trusted
					 ? errhint("Must have CREATE privilege on current database to create this extension.")
					 : errhint("Must be superuser to create this extension.")));
		else
			ereport(ERROR,
					(errcode(ERRCODE_INSUFFICIENT_PRIVILEGE),
					 errmsg("permission denied to update extension \"%s\"",
							control->name),
					 control->trusted
					 ? errhint("Must have CREATE privilege on current database to update this extension.")
					 : errhint("Must be superuser to update this extension.")));
	}
```

这里出现了 `trusted` 的语义差别：

- `superuser = true` 且 `trusted = false`：**只有超级用户**能装。
- `superuser = true` 且 `trusted = true`：**普通用户**也能装，但脚本执行
  时会临时切到超级用户身份（`SetUserIdAndSecContext(BOOTSTRAP_SUPERUSERID, ...)`，
  `extension.c:execute_extension_script`）。
- `superuser = false`：任何有建扩展权限的用户都能装，脚本以**调用者身份**执行。

`trusted` 的代价是脚本里能做的事变多了，所以内核额外做了两件事：
一是脚本执行期间把 `search_path` 收紧到「目标 schema + 前置扩展的 schema
+ `pg_temp`」（`extension.c:execute_extension_script`），二是对每个 schema 加锁。

```c
//  src/backend/commands/extension.c:1440-1454
	appendStringInfoString(&pathbuf, ", pg_temp");

	(void) set_config_option("search_path", pathbuf.data,
							 PGC_USERSET, PGC_S_SESSION,
							 GUC_ACTION_SAVE, true, 0, false);

	/*
	 * Set creating_extension and related variables so that
	 * recordDependencyOnCurrentExtension and other functions do the right
	 * things.  On failure, ensure we reset these variables.
	 */
	creating_extension = true;
	CurrentExtensionObject = extensionOid;
	PG_TRY();
	{
```

`creating_extension = true` 是**整个依赖记账机制的总开关**——
下一节讲。

### 18 记账：`pg_extension` 与 `pg_depend`

装完之后，`pg_extension` 里有一行记录，结构在
`src/include/catalog/pg_extension.h:CATALOG`：

```c
// src/include/catalog/pg_extension.h:29-45
CATALOG(pg_extension,3079,ExtensionRelationId)
{
	Oid			oid;			/* oid */
	NameData	extname;		/* extension name */
	Oid			extowner BKI_LOOKUP(pg_authid); /* extension owner */
	Oid			extnamespace BKI_LOOKUP(pg_namespace);	/* namespace of
														 * contained objects */
	bool		extrelocatable; /* if true, allow ALTER EXTENSION SET SCHEMA */

#ifdef CATALOG_VARLEN			/* variable-length fields start here */
	/* extversion may never be null, but the others can be. */
	text		extversion BKI_FORCE_NOT_NULL;	/* extension version name */
	Oid			extconfig[1] BKI_LOOKUP(pg_class);	/* dumpable configuration
													 * tables */
	text		extcondition[1];	/* WHERE clauses for config tables */
#endif
} FormData_pg_extension;
```

但光有这一行不够。**扩展创建的每一个对象**（表、函数、类型、索引……）
都得记一笔账，记在 `pg_depend` 里，依赖类型是 `DEPENDENCY_EXTENSION`。

依赖类型的枚举在 `src/include/catalog/dependency.h:DependencyType`：

```c
// src/include/catalog/dependency.h:31-40
typedef enum DependencyType
{
	DEPENDENCY_NORMAL = 'n',
	DEPENDENCY_AUTO = 'a',
	DEPENDENCY_INTERNAL = 'i',
	DEPENDENCY_PARTITION_PRI = 'P',
	DEPENDENCY_PARTITION_SEC = 'S',
	DEPENDENCY_EXTENSION = 'e',
	DEPENDENCY_AUTO_EXTENSION = 'x',
} DependencyType;
```

记账的入口是 `recordDependencyOnCurrentExtension()`，
`src/backend/catalog/pg_depend.c:recordDependencyOnCurrentExtension`：

```c
// src/backend/catalog/pg_depend.c:205-256
void
recordDependencyOnCurrentExtension(const ObjectAddress *object,
								   bool isReplace)
{
	/* Only whole objects can be extension members */
	Assert(object->objectSubId == 0);

	if (creating_extension)
	{
		ObjectAddress extension;

		/* Only need to check for existing membership if isReplace */
		if (isReplace)
		{
			Oid			oldext;

			/*
			 * Side note: these catalog lookups are safe only because the
			 * object is a pre-existing one.  In the not-isReplace case, the
			 * caller has most likely not yet done a CommandCounterIncrement
			 * that would make the new object visible.
			 */
			oldext = getExtensionOfObject(object->classId, object->objectId);
			if (OidIsValid(oldext))
			{
				/* If already a member of this extension, nothing to do */
				if (oldext == CurrentExtensionObject)
					return;
				/* Already a member of some other extension, so reject */
				ereport(ERROR,
						(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
						 errmsg("%s is already a member of extension \"%s\"",
								getObjectDescription(object, false),
								get_extension_name(oldext))));
			}
			/* It's a free-standing object, so reject */
			ereport(ERROR,
					(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
					 errmsg("%s is not a member of extension \"%s\"",
							getObjectDescription(object, false),
							get_extension_name(CurrentExtensionObject)),
					 errdetail("An extension is not allowed to replace an object that it does not own.")));
		}

		/* OK, record it as a member of CurrentExtensionObject */
		extension.classId = ExtensionRelationId;
		extension.objectId = CurrentExtensionObject;
		extension.objectSubId = 0;

		recordDependencyOn(object, &extension, DEPENDENCY_EXTENSION);
	}
}
```

三个要点：

1. **`if (creating_extension)`**（`pg_depend.c:recordDependencyOnCurrentExtension`）——不在扩展安装过程中
   创建的对象，不记扩展成员关系。这条判断让 `CREATE TABLE` 这类普通
   DDL 完全不受扩展机制影响。
2. **不能抢别人的对象**。如果目标对象已经属于
   别的扩展，报错；如果它是个「自由对象」（不属于任何扩展），
   `CREATE OR REPLACE` 也不许把它收编——报错信息写得很直白：
   「An extension is not allowed to replace an object that it does not own.」
3. **成员关系记在 `pg_depend`**，不在 `pg_extension` 里。这正是
   `DROP EXTENSION` 能一把收走全部对象的原理。

### 19 `DROP EXTENSION`：靠依赖基础设施回收

删除的实现短得出奇，`src/backend/commands/extension.c:RemoveExtensionById`：

```c
//  src/backend/commands/extension.c:2403-2411
/*
 * Guts of extension deletion.
 *
 * All we need do here is remove the pg_extension tuple itself.  Everything
 * else is taken care of by the dependency infrastructure.
 */
void
RemoveExtensionById(Oid extId)
{
```

**「All we need do here is remove the pg_extension tuple itself.」**
——真正干活的是依赖基础设施：`performDeletion()`
（`src/backend/catalog/dependency.c:performDeletion`）沿着 `pg_depend` 找到所有
`DEPENDENCY_EXTENSION` 记录，一层层递归删除成员对象。

依赖类型分派在 `src/backend/catalog/dependency.c:findDependentObjects` 附近：

```c
		case DEPENDENCY_EXTENSION:
			...
				PERFORM_DELETION_SKIP_EXTENSIONS
```

而删到 `pg_extension` 自己时，会转回
`src/backend/catalog/dependency.c:doDeletion`：

```c
		case ExtensionRelationId:
			RemoveExtensionById(object->objectId);
			break;
```

这里有个保护：`RemoveExtensionById()` 会拒绝删除**正在被修改**的扩展，
`extension.c:RemoveExtensionById`：

```
	if (extId == CurrentExtensionObject)
		ereport(ERROR,
				(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
				 errmsg("cannot drop extension \"%s\" because it is being modified",
						get_extension_name(extId))));
```

这条是为了防止 `pg_depend` 里出现指向已删除 `pg_extension` OID 的悬空记录
——比如扩展脚本里写了 `DROP EXTENSION 自己`。

`ALTER EXTENSION ... ADD/DROP OBJECT` 则走
`ExecAlterExtensionContentsStmt()`（`extension.c:ExecAlterExtensionContentsStmt`），加成员时写
`DEPENDENCY_EXTENSION`（`extension.c:ExecAlterExtensionContentsRecurse`），去成员时调
`deleteDependencyRecordsForClass()`。

### 20 `ALTER EXTENSION UPDATE`：版本路径

从旧版本升到新版本，要跑一串增量脚本。选哪一串由
`identify_update_path()`（`extension.c:identify_update_path`）和
`find_update_path()`（`extension.c:find_update_path`）决定——后者是个**最短路径
（Dijkstra）**算法：在「版本 - 脚本」构成的图上找一条从旧版本到新版本
的最短路径。

`ExecAlterExtensionStmt()`（`extension.c:ExecAlterExtensionStmt`）里的流程，
`ExecAlterExtensionStmt()`：

```c
// src/backend/commands/extension.c:3666-3679
	/*
	 * Identify the series of update script files we need to execute
	 */
	updateVersions = identify_update_path(control,
										  oldVersionName,
										  versionName);

	/*
	 * Update the pg_extension row and execute the update scripts, one at a
	 * time
	 */
	ApplyExtensionUpdates(extensionOid, control,
						  oldVersionName, updateVersions,
						  NULL, false, false);
```

`ApplyExtensionUpdates()`（`extension.c:ApplyExtensionUpdates`）**一个脚本一个脚本地跑**，
每跑一个就更新一次 `pg_extension.extversion` 和依赖关系。这样做是有意的
——源码里的注释说得很清楚：

> This might be more work than necessary, but it ensures that old update
> scripts don't break if newer versions have different control parameters.

（`extension.c:ApplyExtensionUpdates`）

**版本漂移的坑就出在这里**：如果 `1.0--1.1.sql` 这个增量脚本依赖某个只
在 1.1 版 control 文件里才有的配置，跳版本升级（1.0 直接装 1.2）就会出问题。
所以扩展作者通常要提供**每一对相邻版本**之间的脚本。

### 21 生命周期全景

```mermaid
stateDiagram-v2
    [*] --> 未安装: 文件在磁盘上<br/>control + sql
    未安装 --> 安装中: CREATE EXTENSION name
    安装中 --> 已安装: 脚本执行完<br/>pg_extension 有行
    安装中 --> 未安装: 出错 → 事务回滚
    已安装 --> 升级中: ALTER EXTENSION UPDATE TO v2
    升级中 --> 已安装: 增量脚本跑完<br/>extversion 更新
    升级中 --> 已安装: 出错 → 事务回滚
    已安装 --> 已安装: ALTER EXTENSION ADD/DROP OBJECT<br/>改 pg_depend
    已安装 --> 卸载中: DROP EXTENSION [CASCADE]
    卸载中 --> [*]: 依赖基础设施删光成员<br/>pg_extension 行删除
```

```mermaid
sequenceDiagram
    participant U as 用户
    participant PG as backend
    participant EXT as extension.c
    participant DEP as pg_depend.c
    U->>PG: CREATE EXTENSION btree_gin
    PG->>EXT: CreateExtension() extension.c:2224
    EXT->>EXT: read_extension_control_file() extension.c:831
    EXT->>EXT: get_extension_script_filename() extension.c:606
    EXT->>EXT: execute_extension_script() extension.c:1297
    EXT->>EXT: set search_path, creating_extension = true
    EXT->>EXT: execute_sql_string() extension.c:1048
    EXT->>DEP: 每次建对象 → recordDependencyOnCurrentExtension() pg_depend.c:206
    DEP->>DEP: recordDependencyOn(DEPENDENCY_EXTENSION) pg_depend.c:254
    EXT->>EXT: InsertExtensionTuple() extension.c:2322
    EXT-->>PG: ObjectAddress
    PG-->>U: CREATE EXTENSION
```

## 7 扩展机制之间的关系

PostgreSQL 里「能往内核里加东西」的路不止一条，容易混。做个对照：

| 机制 | 目录表 | 载体 | 谁来实现 | 覆盖风险 |
| --- | --- | --- | --- | --- |
| C 函数 | `pg_proc`（`prolang=internal`） | `.so` + `PG_FUNCTION_INFO_V1` | 扩展作者 | 无（每个函数一条记录） |
| 类型 | `pg_type` | `CREATE TYPE` + I/O 函数 | 扩展作者 | 无 |
| 操作符类 | `pg_opclass` / `pg_amop` / `pg_amproc` | `CREATE OPERATOR CLASS` | 扩展作者 | 无 |
| 索引 AM | `pg_am` | `CREATE ACCESS METHOD` + `IndexAmRoutine` | 扩展作者 | 有（一个 AM 一个 handler） |
| FDW | `pg_foreign_data_wrapper` | `CREATE FOREIGN DATA WRAPPER` + `FdwRoutine` | 扩展作者 | 有（一个 FDW 一个 handler） |
| 过程语言 | `pg_language` | `CREATE TRUSTED LANGUAGE` + `language_handler` | 扩展作者 | 有（一个语言一个 handler） |
| hook | 无（编译进内核的全局变量） | `.so` + `_PG_init` | 扩展作者 | 高（全局单指针） |

### 22 过程语言：也是一种扩展

`CREATE LANGUAGE` 走 `CreateProceduralLanguage()`，
`src/backend/commands/proclang.c:CreateProceduralLanguage`。它做两件事校验：调用者必须是超级用户
（`proclang.c:CreateProceduralLanguage`），handler 函数必须返回 `language_handler` 类型
：

```c
//  src/backend/commands/proclang.c:60-79
	/*
	 * Check permission
	 */
	if (!superuser())
		ereport(ERROR,
				(errcode(ERRCODE_INSUFFICIENT_PRIVILEGE),
				 errmsg("must be superuser to create custom procedural language")));

	/*
	 * Lookup the PL handler function and check that it is of the expected
	 * return type
	 */
	Assert(stmt->plhandler);
	handlerOid = LookupFuncName(stmt->plhandler, 0, NULL, false);
	funcrettype = get_func_rettype(handlerOid);
	if (funcrettype != LANGUAGE_HANDLEROID)
		ereport(ERROR,
				(errcode(ERRCODE_WRONG_OBJECT_TYPE),
				 errmsg("function %s must return type %s",
						NameListToString(stmt->plhandler), "language_handler")));
```

语言本身记在 `pg_language` 里，
`src/include/catalog/pg_language.h:CATALOG`：

```c
// src/include/catalog/pg_language.h:29-45
CATALOG(pg_language,2612,LanguageRelationId)
{
	Oid			oid;			/* oid */

	/* Language name */
	NameData	lanname;

	/* Language's owner */
	Oid			lanowner BKI_DEFAULT(POSTGRES) BKI_LOOKUP(pg_authid);

	/* Is a procedural language */
	bool		lanispl BKI_DEFAULT(f);

	/* PL is trusted */
	bool		lanpltrusted BKI_DEFAULT(f);

	/* Call handler, if it's a PL */
```

`lanpltrusted` 就是 SQL 里的 `TRUSTED`：`CREATE TRUSTED LANGUAGE`
表示非超级用户也能创建该语言写的函数（函数以**调用者**身份执行）。
`lanplcallfoid` 指向 `language_handler`——一个「解析并执行这个语言里一段
源码」的 C 函数。

**语言和扩展是同一个生命周期机制的两面**：`CREATE EXTENSION plpgsql`
装的正是 `CREATE TRUSTED LANGUAGE plpgsql` 这条语句（PL 是内置的，
不需要 `.so`；PL/Python 之类的就需要 `.so`）。

### 23 扩展装扩展

control 文件里的 `requires` 字段声明前置扩展。安装时内核会：

1. 对每个前置扩展调 `get_required_extension()`（`extension.c:get_required_extension`），
   它会**检测循环依赖**——A 依赖 B、B 依赖 A
   会被当场拒绝。
2. 前置扩展的 schema 也被加进脚本执行的 `search_path`。
3. 前置扩展与当前扩展之间建立 `DEPENDENCY_AUTO_EXTENSION` 关系
   （`getAutoExtensionsOfObject()`，`pg_depend.c:getAutoExtensionsOfObject`）。

### 24 `pg_available_extensions`：从磁盘到视图

「有哪些扩展可以装」这个信息**不在目录里**，它是每次现查磁盘得到的。
`pg_available_extensions()` 函数在 `src/backend/commands/extension.c:pg_available_extensions`，
它扫描 `Extension_control_path` 下的所有 `.control` 文件。视图定义在
`src/backend/catalog/system_views.sql:pg_available_extensions`：

```sql
# src/backend/catalog/system_views.sql:403-415
CREATE VIEW pg_available_extensions AS
    SELECT E.name, E.default_version, X.extversion AS installed_version,
           E.comment
      FROM pg_available_extensions() AS E
           LEFT JOIN pg_extension AS X ON E.name = X.extname;

CREATE VIEW pg_available_extension_versions AS
    SELECT E.name, E.version, (X.extname IS NOT NULL) AS installed,
           E.superuser, E.trusted, E.relocatable,
           E.schema, E.requires, E.comment
      FROM pg_available_extension_versions() AS E
           LEFT JOIN pg_extension AS X
             ON E.name = X.extname AND E.version = X.extversion;
```

左边是「磁盘上有什么」（函数现查），右边是「数据库里装了什么」
（`pg_extension` 表）。`LEFT JOIN` 把两者拼起来——所以
`pg_available_extensions` 里的 `installed_version` 为 NULL，就表示这个扩展
**在这个数据库里没装**。

## 8 怎么验证

三条可复现的实验，都能在一台装了 PG 18 的机器上跑起来。

**实验一：看装载过程。**

```bash
# 打开动态库的加载日志
log_min_messages = debug1
```

然后 `CREATE EXTENSION btree_gin;`，日志里会出现
`executing extension script for "btree_gin" version '1.0'`
（`extension.c:execute_extension_script`）。配合 `strace -e trace=openat` 能直接看到
`dlopen` 打开了哪个 `.so`。

**实验二：验证 magic 块的作用。**

```bash
# 用错误的宏编译一个空库
cat > bad.c <<'EOF'
#include "postgres.h"
PG_FUNCTION_INFO_V1(bad);
Datum bad(PG_FUNCTION_ARGS) { PG_RETURN_NULL(); }
EOF
# 注释掉 PG_MODULE_MAGIC 后重新编译并装载
```

装载时的错误就是 `dfmgr.c:internal_load_library` 那句
「incompatible library \"...\": missing magic block」。

**实验三：观察依赖记账。**

```sql
CREATE EXTENSION btree_gin;
-- 看扩展成员
SELECT c.relname, d.deptype
  FROM pg_depend d
  JOIN pg_class c ON c.oid = d.objid
 WHERE d.refclassid = 'pg_extension'::regclass
   AND d.refobjid = (SELECT oid FROM pg_extension WHERE extname = 'btree_gin');
```

`deptype = 'e'` 的那些就是扩展成员。`DROP EXTENSION btree_gin` 之后
它们全部消失，而 `pg_depend` 里的这些行也随之消失——这就是
`DEPENDENCY_EXTENSION` 的实际含义。

## 9 坑点速查表

| 现象 | 根因 | 定位点 | 处理方向 |
| --- | --- | --- | --- |
| `incompatible library "...": missing magic block` | 扩展没写 `PG_MODULE_MAGIC` | `dfmgr.c:internal_load_library` | 在 `.c` 文件里加宏；一个模块只能有一处 |
| `incompatible library "...": version mismatch` | `.so` 是给另一个大版本编的 | `dfmgr.c:incompatible_module_error` | 用当前大版本重新编译 |
| `incompatible library "...": magic block mismatch` | `FUNC_MAX_ARGS` / `NAMEDATALEN` 等编译配置不同 | 同上 | 统一编译配置（同一套 `pg_config`） |
| `could not find function information for function "..."` | 忘了写 `PG_FUNCTION_INFO_V1` | `fmgr.c:fetch_finfo_record` | 在函数定义前加宏 |
| `could not find function "..." in file "..."` | `prosrc` 写的符号名和 C 函数名不一致 | `dfmgr.c:load_external_function` | 检查 `AS 'MODULE_PATHNAME', '符号名'` 的符号名 |
| 扩展装了但功能没生效 | `_PG_init` 提前 return 了 | `pg_stat_statements.c:_PG_init` | 需要 `shared_preload_libraries` 的扩展必须预加载 |
| 两个扩展互相覆盖 | hook 是全局单指针 | 同上 | 链式保存 `prev_xxx`，并约定 `shared_preload_libraries` 顺序 |
| hook 里调 `prev_xxx` 栈溢出 | 存 `prev_xxx` 的顺序反了 | 同上 | 先存旧值，再挂自己 |
| `transaction control statements are not allowed within an extension script` | 脚本里写了 `BEGIN` / `COMMIT` | `extension.c:execute_sql_string` | 删掉事务控制语句 |
| 升级扩展时报「对象不属于这个扩展」 | 之前手工改过扩展里的对象 | `pg_depend.c:recordDependencyOnCurrentExtension` | 用 `ALTER EXTENSION ... ADD OBJECT` 重新纳管 |
| `DROP EXTENSION` 报错说有依赖 | 有对象依赖扩展里的东西 | `dependency.c:findDependentObjects` | 先删依赖对象，或用 `CASCADE` |
| 装了扩展但 `pg_type` 里找不到类型 | 类型建在了别的 schema | `extension.c:execute_extension_script` 的 search_path | 检查扩展的 schema 设置 |

## 10 常见误区

**误区一：「`CREATE EXTENSION` 就是执行一个 SQL 脚本」。**
脚本执行只是**最后一步**。在它之前还有读 control 文件、解析版本、决定
schema、装前置扩展、写 `pg_extension` 元组、布置 `search_path`、切换
用户身份。在它之后还有依赖记账。

**误区二：「`.so` 的文件名带版本号就够了」。**
文件名是打包的事，magic 块是编译进二进制的事实。校验以 magic 块为准，
`dfmgr.c:internal_load_library`。

**误区三：「hook 是可以叠加的」。**
每个 hook 只有一个全局指针。两个扩展装同一个 hook，后装的覆盖先装的，
先装的那个函数从此再也不会被调用——除非你自己写了链式代码。

**误区四：「扩展里的对象是扩展的一部分」。**
只有通过 `recordDependencyOnCurrentExtension()` 记了账的才是。
在扩展脚本之外手工建的对象不属于扩展，`DROP EXTENSION` 不会动它
（反过来说，它也可能挡着扩展的删除）。

**误区五：「`DROP EXTENSION` 会删掉扩展的文件」。**
它只删数据库里的对象。`$libdir` 下的 `.so` 和 `.control` 文件还在磁盘上，
`pg_available_extensions` 里也还看得到这个扩展。

**误区六：「`CREATE EXTENSION` 可以放在事务里随便回滚」。**
它**可以**在事务里跑，出错也**会**回滚（脚本里禁止事务控制语句正是为了
这个）。但如果脚本里有非事务性的副作用（写文件、发网络请求），回滚不会
撤销那些副作用。

**误区七：「`ALTER EXTENSION UPDATE` 就是跑最新的增量脚本」。**
不是。它跑的是从当前版本到目标版本的**最短路径**（`find_update_path()`
用 Dijkstra，`extension.c:find_update_path`）。跳版本升级时中间版本的一些对象变更
不会发生。

## 11 反模式

- **在 `_PG_init` 里直接改 hook，不保存旧值**。这是最常见也最致命的写法：
  它会静默地废掉别的扩展，而且症状极难定位——表现为「另一个扩展突然不工作了」。
- **把扩展的初始化逻辑写在 `CREATE FUNCTION` 触发的路径上**。
  `CREATE FUNCTION` 会 `dlopen` 你的库并调 `_PG_init`，但那时后端可能
  已经过了共享内存初始化阶段。需要共享内存就用
  `shared_preload_libraries` + `shmem_request_hook`。
- **在扩展脚本里用 `CREATE OR REPLACE` 覆盖不属于扩展的对象**。
  内核会拒绝（`pg_depend.c:recordDependencyOnCurrentExtension`），而且这个拒绝是刻意的安全设计。
- **手写 `ALTER EXTENSION ... ADD OBJECT` 脚本却不同步更新
  `ext--version.sql`**。升级时新装的用户拿到的是新脚本，手工升级的用户
  拿到的是增量脚本——两边不一致。
- **用 `SECURITY DEFINER` 函数但不设 `search_path`**。扩展里的函数如果以
  定义者身份执行，`search_path` 没收紧就可能被劫持。内核在扩展脚本执行时
  特意收紧了 `search_path`（`extension.c:execute_extension_script`），你自己写的
  `SECURITY DEFINER` 函数也该照做。

## 12 源码引用索引

| 主题 | 文件:行 | 说明 |
| --- | --- | --- |
| 装载入口 | `src/backend/utils/fmgr/dfmgr.c:load_external_function` | `load_external_function()` |
| 只加载不查符号 | `src/backend/utils/fmgr/dfmgr.c:load_file` | `load_file()` |
| 符号查找 | `src/backend/utils/fmgr/dfmgr.c:lookup_external_function` | `lookup_external_function()` |
| 装载核心 | `src/backend/utils/fmgr/dfmgr.c:internal_load_library` | `internal_load_library()` |
| 查重（同 inode） | 同上 | `SAME_INODE` 比较 |
| dlopen | 同上 | `RTLD_NOW \| RTLD_GLOBAL` |
| magic 校验 | 同上 | `memcmp` 比对 `Pg_abi_values` |
| 缺 magic 报错 | 同上 | 提示用 `PG_MODULE_MAGIC` |
| `_PG_init` 调用 | 同上 | 扩展的装载回调 |
| 不兼容报错 | `src/backend/utils/fmgr/dfmgr.c:incompatible_module_error` | `incompatible_module_error()` |
| 库名展开 | `src/backend/utils/fmgr/dfmgr.c:expand_dynamic_library_name` | `expand_dynamic_library_name()` |
| 受限库名检查 | `src/backend/utils/fmgr/dfmgr.c:check_restricted_library_name` | 只允许 `$libdir/plugins/` |
| ABI 字段定义 | `src/include/fmgr.h:version` | `Pg_abi_values` / `Pg_magic_struct` |
| magic 宏 | `src/include/fmgr.h:PG_MODULE_MAGIC` | `PG_MODULE_MAGIC` |
| magic 宏（带名） | `src/include/fmgr.h:PG_MODULE_MAGIC_EXT` | `PG_MODULE_MAGIC_EXT` |
| 函数信息宏 | `src/include/fmgr.h:PG_FUNCTION_INFO_V1` | `PG_FUNCTION_INFO_V1` |
| 调用约定 | `src/include/fmgr.h:PG_FUNCTION_ARGS` | `PG_FUNCTION_ARGS` |
| 函数级 hook | `src/include/fmgr.h:FmgrHookEventType` | `fmgr_hook` / `needs_fmgr_hook` |
| C 函数解析 | `src/backend/utils/fmgr/fmgr.c:fmgr_info_C_lang` | `fmgr_info_C_lang()` |
| 信息记录获取 | `src/backend/utils/fmgr/fmgr.c:fetch_finfo_record` | `fetch_finfo_record()` |
| C 函数校验器 | `src/backend/catalog/pg_proc.c:fmgr_c_validator` | `fmgr_c_validator()` |
| 扩展 control 结构 | `src/backend/commands/extension.c:ExtensionControlFile` | `ExtensionControlFile` |
| control 解析 | `src/backend/commands/extension.c:parse_extension_control_file` | `parse_extension_control_file()` |
| 脚本文件名 | `src/backend/commands/extension.c:get_extension_script_filename` | `get_extension_script_filename()` |
| 脚本执行 | `src/backend/commands/extension.c:execute_sql_string` | `execute_sql_string()` |
| 事务控制禁令 | 同上 | 扩展脚本里不能用 `BEGIN` |
| 权限与 trusted | `src/backend/commands/extension.c:execute_extension_script` | `execute_extension_script()` |
| search_path 收紧 | 同上 | 目标 schema + 前置 schema + `pg_temp` |
| 安装主流程 | `src/backend/commands/extension.c:CreateExtensionInternal` | `CreateExtensionInternal()` |
| 元组插入 | `src/backend/commands/extension.c:InsertExtensionTuple` | `InsertExtensionTuple()` |
| 前置扩展 | `src/backend/commands/extension.c:get_required_extension` | `get_required_extension()` |
| 版本路径 | `src/backend/commands/extension.c:find_update_path` | `find_update_path()`（Dijkstra） |
| 升级执行 | `src/backend/commands/extension.c:ApplyExtensionUpdates` | `ApplyExtensionUpdates()` |
| 删除扩展 | `src/backend/commands/extension.c:RemoveExtensionById` | `RemoveExtensionById()` |
| 成员增删 | `src/backend/commands/extension.c:ExecAlterExtensionContentsStmt` | `ExecAlterExtensionContentsStmt()` |
| 可用扩展视图 | `src/backend/catalog/system_views.sql:pg_available_extensions` | `pg_available_extensions` |
| 依赖类型枚举 | `src/include/catalog/dependency.h:DependencyType` | `DEPENDENCY_EXTENSION` |
| 成员记账 | `src/backend/catalog/pg_depend.c:recordDependencyOnCurrentExtension` | `recordDependencyOnCurrentExtension()` |
| 扩展目录表 | `src/include/catalog/pg_extension.h:CATALOG` | `pg_extension` |
| 类型 I/O 函数 | `src/include/catalog/pg_type.h:CATALOG` | `typinput` / `typoutput` 等 |
| 操作符类 | `src/include/catalog/pg_opclass.h:CATALOG` | `opcintype` |
| 索引 AM 接口 | `src/include/access/amapi.h:IndexAmRoutine` | `IndexAmRoutine` |
| FDW 接口 | `src/include/foreign/fdwapi.h:FdwRoutine` | `FdwRoutine` |
| 过程语言 | `src/include/catalog/pg_language.h:CATALOG` | `pg_language` |
| 语言创建 | `src/backend/commands/proclang.c:CreateProceduralLanguage` | `CreateProceduralLanguage()` |
| 类型创建 | `src/backend/commands/typecmds.c:DefineType` | `DefineType()` |
| 操作符类创建 | `src/backend/commands/opclasscmds.c:DefineOpClass` | `DefineOpClass()` |
| utility hook | `src/backend/tcop/utility.c:ProcessUtility_hook` | `ProcessUtility_hook` |
| 规划 hook | `src/backend/optimizer/plan/planner.c:planner_hook` | `planner_hook` |
| 执行 hook | `src/backend/executor/execMain.c:ExecutorStart_hook` | 五个 Executor hook |
| 预加载处理 | `src/backend/utils/init/miscinit.c:process_shared_preload_libraries` | `process_shared_preload_libraries()` |
| 共享内存请求 | `src/backend/utils/init/miscinit.c:process_shmem_requests` | `shmem_request_hook` |
| 链式 hook 范例 | `contrib/pg_stat_statements/pg_stat_statements.c:_PG_init` | `prev_xxx` 模式 |
| control 文件范例 | `contrib/pg_stat_statements/pg_stat_statements.control` | 四行搞定 |
| 扩展脚本范例 | `contrib/btree_gin/btree_gin--1.0.sql:gin_btree_consistent` | `MODULE_PATHNAME` 用法 |
| 内置函数表 | `src/include/utils/fmgrtab.h:foid` | `FmgrBuiltin`，编译期生成 |

## 13 核心机制总结

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| `.so` 怎么进内存 | `dlopen(RTLD_NOW\|RTLD_GLOBAL)`，同 inode 只装一次 | `dfmgr.c:internal_load_library` |
| 怎么防止版本不匹配的库进来 | `PG_MODULE_MAGIC` 导出 `Pg_magic_func`，比对 `Pg_abi_values` | `fmgr.h:PG_MODULE_MAGIC`、`internal_load_library` |
| 扩展的「初始化」在哪 | `_PG_init()`，由 `internal_load_library()` 调用 | `internal_load_library` |
| C 函数怎么变成 `CREATE FUNCTION` | `pg_proc` 的 `prolang`/`prosrc`/`probin` + `PG_FUNCTION_INFO_V1` | `pg_proc.h:CATALOG`、`fmgr.h:PG_FUNCTION_INFO_V1` |
| 信息记录找不到时报什么错 | 「could not find function information for function ...」 | `fmgr.c:fetch_finfo_record` |
| hook 是什么 | 编译进内核的**全局单指针**函数变量 | `utility.c:ProcessUtility_hook`、`planner.c:planner_hook` |
| 两个扩展抢同一个 hook 会怎样 | 后装的覆盖先装的；除非自己链式保存 `prev_xxx` | `pg_stat_statements.c:_PG_init` |
| 扩展点分几类 | 目录表（多租户）与 handler/hook（单槽位） | `pg_type.h`、`amapi.h`、`fdwapi.h` |
| 类型为什么必须进目录 | I/O 函数、存储宽度、比较语义要对所有后端一致 | `pg_type.h:CATALOG` |
| 操作符类怎么接上索引方法 | 读 AM 的 `IndexAmRoutine` 拿到策略与支持函数编号上限 | `opclasscmds.c:DefineOpClass` |
| `CREATE EXTENSION` 干了什么 | 读 control → 解析版本 → 定 schema → 装前置 → 写 `pg_extension` → 跑脚本 | `extension.c:CreateExtensionInternal` |
| 扩展脚本能干什么、不能干什么 | 能建对象、不能控制事务 | `extension.c:execute_sql_string` |
| 扩展成员怎么记 | `pg_depend` 的 `DEPENDENCY_EXTENSION` | `pg_depend.c:recordDependencyOnCurrentExtension` |
| `DROP EXTENSION` 怎么删光 | 删 `pg_extension` 元组，其余交给依赖基础设施 | `extension.c:RemoveExtensionById`、`dependency.c:performDeletion` |
| 升级走哪条路径 | 版本图上的最短路径，逐个执行增量脚本 | `extension.c:find_update_path`、`extension.c:ApplyExtensionUpdates` |

## 14 同系列前后文

- 上一篇：[进阶特性](../../L06-access-index/learning-path/10-advanced-topics.md)
  —— 进阶特性讲完，看扩展机制怎么把它们挂进 PG 的执行路径。
- 下一篇：[列存与 cstore_fdw](../../L18-foreign/learning-path/14-column-store.md)
  —— 扩展机制讲完，看查询怎么被推到别的引擎去执行。
- 延伸：[索引通用层与 AM 框架](../../L06-access-index/learning-path/20-index-am-framework.md)
  —— `IndexAmRoutine` 的底座，操作符类就是往它上面挂的。
- 延伸：[查询执行全景](../../L10-executor/learning-path/03-query-pipeline.md)
  —— `ExecutorStart_hook` 这组执行期 hook 的所在阶段。
- 深潜：[pg_stat_statements 源码深潜](../pg-stat-statements-deep-dive/index.md)
  —— 本章 hook 链式模式的那个真实案例。

## 15 参考资料

- PostgreSQL 官方文档：
  [Chapter 36. Packaging Related Objects into Extensions](https://www.postgresql.org/docs/18/extend-extensions.html)、
  [Chapter 36.2. Extension Installation](https://www.postgresql.org/docs/18/extend-extensions.html)、
  [CREATE EXTENSION](https://www.postgresql.org/docs/18/sql-createextension.html)、
  [ALTER EXTENSION](https://www.postgresql.org/docs/18/sql-alterextension.html)、
  [C-Language Functions](https://www.postgresql.org/docs/18/xfunc-c.html)
- 源码树：REL_18_7（`/work/ai/cwork/postgres-rel18_7`）
- 官方文档里的扩展章节给的是**使用契约**——`control` 文件有哪些字段、
  脚本怎么命名、`pg_depend` 怎么记账。想要知道「为什么 `DROP EXTENSION`
  不用自己遍历成员」，得回到 `src/backend/catalog/dependency.c:performDeletion` 看
  `performDeletion()`。
