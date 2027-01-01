---
description: "EVAL 怎么在 Lua 沙箱里跑、SCRIPT LOAD 与 FUNCTION LOAD 差在哪、模块怎么 dlopen 进来并把命令塞进命令表、模块内存怎么算进 used_memory、这棵树新加的 keymeta 元数据类又是什么。"
---

# 脚本与模块：Lua、FUNCTION 与 Module API

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 拆开三种扩展方式：EVAL 的三层分工与沙箱、脚本的原子性与超时、脚本缓存的 LRU、Redis Functions 的引擎抽象与持久化、Module API 的加载与命令注册、模块数据类型与内存计量，最后讲这棵树新加的 `keymeta` 框架。 | 2026-12-04 |

> 这一章回答五个问题：
> 1. **一次 EVAL 调用走了哪些函数？** `eval.c`、`script.c`、`script_lua.c` 怎么分工？
> 2. **Lua 沙箱能干什么、不能干什么？** 靠什么机制拦的？
> 3. **脚本跑太久会怎样？** `busy` 状态怎么起来的，`SCRIPT KILL` 能杀什么？
> 4. **模块怎么加载进来、怎么把命令交给 Redis？** 内存怎么算进 `used_memory`？
> 5. **这棵树里的 keymeta 框架是什么？** 元数据存哪儿、怎么持久化？
>
> 本文不讨论：命令从 socket 到执行的完整链路（见 08 章）、
> `INFO` 各 section 的完整字段表（见 16 章）、集群槽位与重定向（见 13 章）；
> 也不讨论 Lua 语言本身的语法，以及模块的编译、打包、签名 —— 那些是模块作者的事，
> 不是 Redis 内核的事。
>
> 本文所有行号基于 `/work/ai/cwork/redis`，分支 `unstable`，
> `git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55f`，
> 核对时间：2026-12-04。
>
> **版本号为什么是 `255.255.255`**：`src/version.h:REDIS_VERSION` 是 unstable 分支的占位符，
> 真实发布号在切稳定分支时人工改写。认准 `git describe --tags` 的结果，
> 别拿 `INFO` 里的 `redis_version` 当版本。

## 15.1 三种扩展方式，三种定位

网文里常说「Redis 可以用 Lua 脚本扩展」，这句话在这棵树里只对了一半。
这棵树里能扩展 Redis 的路子有三条，**能力边界、持久化语义、失败代价完全不同**：

| | Lua 脚本（EVAL） | Redis Functions（FCALL） | Module API |
| --- | --- | --- | --- |
| 载体 | 一段 Lua 源码 | 一个「库」，由若干函数组成 | 一个 `.so` 动态库 |
| 怎么装进去 | `EVAL` 现场编译，或 `SCRIPT LOAD` 预编译 | `FUNCTION LOAD` | `MODULE LOAD` / 启动参数 `loadmodule` |
| 能不能加新命令 | 不能 | 不能 | **能**（`RedisModule_CreateCommand`） |
| 沙箱 | 有（Lua 沙箱，见 15.3） | 有（同一套 Lua 沙箱） | **没有** —— 模块就是内核进程里的 C 代码 |
| 出错的代价 | 脚本报错，服务器活着 | 同左 | **可能直接崩掉整个进程** |
| 典型用途 | 原子地做几件事、限流、抢单 | 需要跨重启保留的复杂原子操作 | 新的数据结构、新的存储后端、可观测性探针 |

三条路的源码位置也是分开的：`src/eval.c`（EVAL / EVALSHA / SCRIPT 命令入口）、
`src/script.c`（运行上下文的准备与校验，两种脚本共用）、`src/script_lua.c`（Lua 虚拟机、
返回类型转换、`redis.*` API）、`src/functions.c` 与 `src/function_lua.c`（FUNCTION 命令与库）、
`src/module.c` 与 `src/redismodule.h`（模块加载、命令注册、数据类型、内存 API）、
`src/keymeta.h` 与 `src/keymeta.c`（key 元数据框架）。

**一句话概括边界**：Lua 和 Functions 改不了 Redis 的「词汇表」，
只能用它已有的命令；Module API 能改 —— 但它运行在核心里，没有沙箱兜底。
所以判断题很简单：**要加新命令或新数据结构，只能写模块；要原子编排已有命令，
写 Lua 或 Function 就够。**

## 15.2 一次 EVAL 调用走过的路

### 三层分工

先把三层说清楚，后面的细节才不会乱：

| 层 | 文件 | 职责 |
| --- | --- | --- |
| 命令层 | `src/eval.c` | 解析参数、算出函数名、查/建 Lua 函数、准备运行上下文、调用、收尾 |
| 上下文层 | `src/script.c` | `scriptRunCtx` 的准备与复位；**七道校验闸门**；超时中断；kill |
| 引擎层 | `src/script_lua.c` | Lua VM 的沙箱、reply 类型转换、`redis.call` 的实现、reply 回写 |

Functions 也走中间那层（`src/script.c`），只是最上面换成
`src/functions.c`、引擎换成 `src/function_lua.c`。**这是理解这一章的关键：
沙箱和校验是共享的，只有「怎么找到代码」和「代码从哪来」不一样。**

### 命令入口

`EVAL` 的命令处理函数很短：

```c
// src/eval.c:644-652
void evalCommand(client *c) {
    /* Explicitly feed monitor here so that lua commands appear after their
     * script command. */
    replicationFeedMonitors(c,server.monitors,c->db->id,c->argv,c->argc);
    if (!(c->flags & CLIENT_LUA_DEBUG))
        evalGenericCommand(c,0);
    else
        evalGenericCommandWithDebugging(c,0);
}
```

`evalGenericCommand(c, 0)` 的第二个参数 `evalsha` 是 0 表示「这次带的是源码」；
`EVALSHA` 走的是 `evalShaCommand`，传 1。这个标志决定了两件事：
源码要不要现场编译，以及要不要走脚本淘汰逻辑。

### 函数名：SHA1 与 Lua registry

脚本在 Lua 里被注册成一个**全局函数**，名字是 `f_` 加 40 位十六进制 SHA1。
这个名字是脚本在 Lua 侧的身份证，由 `evalCalcFunctionName()` 拼装
（`src/eval.c:evalCalcFunctionName`）：EVAL 传进来的是源码，现场算 SHA；EVALSHA 传进来的
就是 40 位 SHA，直接用（顺便转小写）。

拿到函数名之后，先去 Lua 的 registry 里查：

```c
// src/eval.c:590-600
    lua_getfield(lua, LUA_REGISTRYINDEX, funcname);
    if (lua_isnil(lua,-1)) {
        lua_pop(lua,1); /* remove the nil from the stack */
        /* Function not defined... let's define it if we have the
         * body of the function. If this is an EVALSHA call we can just
         * return an error. */
        if (evalsha) {
            lua_pop(lua,1); /* remove the error handler from the stack. */
            addReplyErrorObject(c, shared.noscripterr);
            return;
        }
```

EVALSHA 找不到函数就直接回 `-NOSCRIPT`（`shared.noscripterr`，
`src/server.c:createSharedObjects`）；EVAL 找不到就现场编译。

### 编译与注册

**注意 SHA1 覆盖的是脚本全文。** `luaCreateFunction()` 里算的是
`sha1hex(funcname+2, body->ptr, sdslen(body->ptr))`（`src/eval.c:luaCreateFunction`），
`sdslen(body->ptr)` 是**整个脚本体**的长度 —— 包括 shebang 那一行。
编译时虽然会跳过 shebang，但算 SHA 时不跳：
**改 shebang 也会改 SHA。**

编译、注册、登记字典三件事都在 `luaCreateFunction()` 里完成：


```c
// src/eval.c:484-497
    lua_setfield(lctx.lua, LUA_REGISTRYINDEX, funcname);

    /* We also save a SHA1 -> Original script map in a dictionary
     * so that we can replicate / write in the AOF all the
     * EVALSHA commands as EVAL using the original script. */
    luaScript *l = zcalloc(sizeof(luaScript));
    l->body = body;
    l->flags = script_flags;
    sds sha = sdsnewlen(funcname+2,40);
    l->node = luaScriptsLRUAdd(c, sha, evalsha);
    int retval = dictAdd(lctx.lua_scripts,sha,l);
    serverAssertWithInfo(c ? c : lctx.lua_client,NULL,retval == DICT_OK);
    lctx.lua_scripts_mem += sdsZmallocSize(sha) + getStringObjectSdsUsedMemory(body);
    incrRefCount(body);
```

`lua_setfield` 把函数挂进 Lua registry，`dictAdd(lctx.lua_scripts, sha, l)`
把脚本登记进 Redis 自己的字典。注释里那句「保存 SHA1 → 原始脚本的映射，好让复制和
AOF 把 EVALSHA 还原成 EVAL」是关键设计：脚本缓存本身不是持久化对象，但**原始脚本体**
要留着，否则副本和 AOF 里没法重放。

### shebang 与脚本标志

`evalExtractShebangFlags`（`src/eval.c:evalExtractShebangFlags`）解析脚本第一行的 `#!` 头：
确认引擎是 `#!lua`，清掉兼容模式标志，再把 `flags=` 后面的名字逐个查表。
查表用的名字定义在：

```c
// src/script.c:23-30
scriptFlag scripts_flags_def[] = {
    {.flag = SCRIPT_FLAG_NO_WRITES, .str = "no-writes"},
    {.flag = SCRIPT_FLAG_ALLOW_OOM, .str = "allow-oom"},
    {.flag = SCRIPT_FLAG_ALLOW_STALE, .str = "allow-stale"},
    {.flag = SCRIPT_FLAG_NO_CLUSTER, .str = "no-cluster"},
    {.flag = SCRIPT_FLAG_ALLOW_CROSS_SLOT, .str = "allow-cross-slot-keys"},
    {.flag = 0, .str = NULL}, /* flags array end */
};
```

**没写 shebang 的脚本会带上 `SCRIPT_FLAG_EVAL_COMPAT_MODE`**（`src/eval.c:evalExtractShebangFlags`）——
这是向后兼容模式，行为跟老版本 Redis 的 EVAL 完全一致（见 15.4）。
各个 flag 的位定义在 `src/script.h:SCRIPT_FLAG_NO_WRITES`。

### 脚本标志会改写命令标志

这是个容易被忽略但影响很大的机制：`EVAL` 命令在命令表里的标志是**静态**的
（`src/commands.def`），但脚本自己声明的 flag 会在**运行时**叠加上去。
`evalGetCommandFlags` 负责这件事（`src/eval.c:evalGetCommandFlags`），
而兼容模式在这里直接短路返回：

```c
// src/eval.c:419-425
        luaScript *l = dictGetVal(c->cur_script);
        script_flags = l->flags;
    }
    if (script_flags & SCRIPT_FLAG_EVAL_COMPAT_MODE)
        return cmd_flags;
    return scriptFlagsToCmdFlags(cmd_flags, script_flags);
}
```

映射规则在 `src/script.c:scriptFlagsToCmdFlags`，落到命令 flag 上是三条：

- 声明了 `no-writes` 的脚本**在命令层面就不带 `CMD_WRITE`** —— 集群路由、
  副本只读检查、持久化统计都会按只读命令对待；
- 没声明 `allow-oom` 且没声明 `no-writes` 的脚本会带上 `CMD_DENYOOM`，
  在 OOM 时被拒；
- `CMD_MAY_REPLICATE` 被清掉了 —— 因为脚本自己声明了写不写，比「可能复制」更精确。

## 15.3 Lua 沙箱：允许表加只读保护

沙箱的思路是**白名单**：默认全部禁止，只明确放行一部分。

### 四张表

```c
// src/script_lua.c:31-41
static char *libraries_allow_list[] = {
    "string",
    "cjson",
    "bit",
    "cmsgpack",
    "math",
    "table",
    "struct",
    "os",
    NULL,
};
```

```c
// src/script_lua.c:102-108
static char **allow_lists[] = {
    libraries_allow_list,
    redis_api_allow_list,
    lua_builtins_allow_list,
    lua_builtins_removed_after_initialization_allow_list,
    NULL,
};
```

四个允许表分别是：Lua 标准库、Redis API 表、Lua 内建函数、
「初始化时允许但立刻删除」的 `debug`。**`debug` 只在启动阶段存在** ——
`scriptingInit` 用它构造错误处理器（`src/eval.c:scriptingInit`），
构造完就把全局的 `debug` 置 nil，脚本里 `debug` 是 nil。

`deny_list`（`src/script_lua.c:deny_list`）是「明知道危险、且不需要额外警告」
的那几个：`dofile`、`loadfile`、`print`。
往全局表写一个既不在允许表也不在 deny 表的名字，会打一条 WARNING 日志。

**废弃 API 有专门的开关。** `newproxy`、`setfenv`、`getfenv` 走 `lua_builtins_deprecated`
另一条路 —— 只有 `lua-enable-deprecated-api` 打开才放行：

```c
// src/script_lua.c:1313-1323
    int deprecated = 0;
    if (!allowed) {
        char **c = lua_builtins_deprecated;
        for (; *c; ++c) {
            if (strcmp(*c, variable_name) == 0) {
                deprecated = 1;
                allowed = server.lua_enable_deprecated_api ? 1 : 0;
                break;
            }
        }
    }
```

这个配置在 `src/config.c:static_configs` 定义，**默认关闭且不可运行时修改**：
`IMMUTABLE_CONFIG` 意味着不能 `CONFIG SET`，`HIDDEN_CONFIG` 意味着 `CONFIG GET` 也看不到。

### 写全局表时的拦截

拦截点是一个 `__newindex` 元方法（`luaNewIndexAllowList`，
`src/script_lua.c:luaNewIndexAllowList`）。语义很特别：**不在允许表里的名字，
赋值时不会报错，也不会真的写进去**，只会打一条日志：

```c
// src/script_lua.c:1324-1339
    if (!allowed) {
        /* Search the value on the back list, if its there we know that it was removed
         * on purpose and there is no need to print a warning. */
        char **c = deny_list;
        for ( ; *c ; ++c) {
            if (strcmp(*c, variable_name) == 0) {
                break;
            }
        }
        if (!*c && !deprecated) {
            serverLog(LL_WARNING, "A key '%s' was added to Lua globals which is not on the globals allow list nor listed on the deny list.", redactLogCstr(variable_name));
        }
    } else {
        lua_rawset(lua, -3);
    }
    return 0;
```

`lua_rawset` 只在 allowed 分支里调用。换句话说，`x = 1` 在脚本里能跑，
`x` 的值是 nil，不会污染全局表。

### 读全局表时的拦截

写入被拦住了，读取也有对应的机制 —— `luaSetErrorMetatable` 给全局表挂了一个
`__index` 元方法，访问不存在的变量时直接抛错：


```c
// src/script_lua.c:1275-1280
void luaSetErrorMetatable(lua_State *lua) {
    lua_newtable(lua); /* push metatable */
    lua_pushcfunction(lua, luaProtectedTableError); /* push get error handler */
    lua_setfield(lua, -2, "__index");
    lua_setmetatable(lua, -2);
}
```

除了全局表，**所有从全局表可达的表都会被递归加上只读标记**，
连基本类型（string、number、boolean…）的元表也一样：

```c
// src/script_lua.c:1365-1376
    /* protect the current table */
    lua_enablereadonlytable(lua, -1, 1);

    lua_checkstack(lua, 2);
    lua_pushnil(lua); /* Use nil to start iteration. */
    while (lua_next(lua,-2)) {
        /* Stack now: table, key, value */
        if (lua_istable(lua, -1)) {
            luaSetTableProtectionRecursively(lua);
        }
        lua_pop(lua, 1);
    }
```

`scriptingInit` 在最后把这一整套保护装上（`src/eval.c:scriptingInit`）。

### `redis.*` 表里有什么

沙箱里唯一能操作 Redis 的入口是全局的 `redis` 表：

```c
// src/script_lua.c:1462-1470
    /* redis.call */
    lua_pushstring(lua,"call");
    lua_pushcfunction(lua,luaRedisCallCommand);
    lua_settable(lua,-3);

    /* redis.pcall */
    lua_pushstring(lua,"pcall");
    lua_pushcfunction(lua,luaRedisPCallCommand);
    lua_settable(lua,-3);
```

盘一下：`call`、`pcall`、`log.*`、`REDIS_VERSION_NUM`、`setresp`、`sha1hex`、
`error_reply`、`status_reply`、`set_repl` + 五个 `REPL_*` 常量、`acl_check_cmd`。
另外 `math.random` 和 `math.randomseed` 被**换成了 Redis 自己的实现**
（`src/script_lua.c:redis_math_random`），保证脚本的随机数可复现。

调试用的三个（`breakpoint`、`debug`、`replicate_commands`）不在这里 ——
它们在 `scriptingInit` 里注册（`src/eval.c:scriptingInit`），而且是 `CLIENT_LUA_DEBUG`
标记的客户端专用（`src/eval.c:evalCommand`）。

### 被禁掉的命令

命令层面的禁令靠 `CMD_NOSCRIPT` 标志 —— `scriptCall` 里会检查这个标志
（`src/script.c:scriptCall`），开关 `server.script_disable_deny_script` 默认是 0
（`src/eval.c:scriptingInit`）。`EVAL`、`EVALSHA`、`FCALL` 自己都带 `CMD_NOSCRIPT`
（`src/commands.def`、`src/commands.def`）—— **脚本里不能再调脚本**。

还有两类隐式禁令：**阻塞命令**（Lua 客户端创建时就被打上 `CLIENT_DENY_BLOCKING`，
`src/eval.c:scriptingInit`，所以 `BLPOP` 之类用不了），以及**不允许的全局变量**
（`KEYS` 和 `ARGV` 是调用时临时设置的，`src/script_lua.c:luaCallFunction`，脚本不能自己改）。

## 15.4 原子性、超时与 `busy` 状态

### 运行上下文

Lua 和 Functions 共用一个运行上下文结构：

```c
// src/script.h:40-59
/* runCtx flags */
#define SCRIPT_WRITE_DIRTY            (1ULL<<0) /* indicate that the current script already performed a write command */
#define SCRIPT_TIMEDOUT               (1ULL<<3) /* indicate that the current script timedout */
#define SCRIPT_KILLED                 (1ULL<<4) /* indicate that the current script was marked to be killed */
#define SCRIPT_READ_ONLY              (1ULL<<5) /* indicate that the current script should only perform read commands */
#define SCRIPT_ALLOW_OOM              (1ULL<<6) /* indicate to allow any command even if OOM reached */
#define SCRIPT_EVAL_MODE              (1ULL<<7) /* Indicate that the current script called from legacy Lua */
#define SCRIPT_ALLOW_CROSS_SLOT       (1ULL<<8) /* Indicate that the current script may access keys from multiple slots */
typedef struct scriptRunCtx scriptRunCtx;

struct scriptRunCtx {
    const char *funcname;
    client *c;
    client *original_client;
    int flags;
    int repl_flags;
    monotime start_time;
    int slot;
    int cluster_compatibility_check_slot;
};
```

两个 client 指针要分清：`c` 是**引擎用的假客户端**（执行命令用），
`original_client` 是**发起脚本的那个客户端**（记账、ACL、kill 判定用）。
`scriptGetClient()` 返回前者，`scriptGetCaller()` 返回后者
（`src/script.c:scriptGetClient`）。

### 准备阶段：前置检查

`scriptPrepareForRun` 在脚本真正跑之前先做一轮服务器状态检查
（`src/script.c:scriptPrepareForRun`）：集群模式不匹配、副本只读、磁盘错误、
最小副本数、OOM 状态……但**这些检查全被 `SCRIPT_FLAG_EVAL_COMPAT_MODE`
挡在门外**：

```c
// src/script.c:251-257
    } else {
        /* Special handling for backwards compatibility (no shebang eval[sha]) mode */
        if (running_stale) {
            addReplyErrorObject(caller, shared.masterdownerr);
            return C_ERR;
        }
    }
```

**没写 shebang 的脚本只检查 `running_stale` 一项，其余全部跳过** ——
老版本 Redis 就是这么宽松。这棵树**强烈建议加 shebang**：写了
`#!lua flags=no-writes` 之后，副本只读、磁盘错误、OOM、最小副本数这些检查才真正生效。

检查跑完，运行上下文按脚本声明的 flag 打标记（`src/script.c:scriptPrepareForRun`）。

### 执行阶段：七道闸门

脚本里每调一次 `redis.call`，都会走一遍 `scriptCall`：

```c
// src/script.c:641-660
    /* There are commands that are not allowed inside scripts. */
    if (!server.script_disable_deny_script && (cmd->flags & CMD_NOSCRIPT)) {
        *err = sdsnew("This Redis command is not allowed from script");
        goto error;
    }

    if (scriptVerifyAllowStale(c, err) != C_OK) {
        goto error;
    }

    if (scriptVerifyACL(c, err) != C_OK) {
        goto error;
    }

    if (scriptVerifyWriteCommandAllow(run_ctx, err) != C_OK) {
        goto error;
    }

    if (scriptVerifyOOM(run_ctx, err) != C_OK) {
        goto error;
```

七道闸门依次是：**参数个数**、`CMD_NOSCRIPT`、**stale 数据**、**ACL**、
**写命令许可**、**OOM**、**集群状态**。

「写命令许可」有个重要规则：**一旦脚本写过东西（`SCRIPT_WRITE_DIRTY`），
后续写命令就不再因服务器状态被拒** —— 已经改了一半，不能中途失败
（`src/script.c:scriptVerifyWriteCommandAllow`）。

### 超时：`busy` 状态怎么起来

超时的判据是 `server.busy_reply_threshold`：

```c
// src/config.c:4377-4377
    createLongLongConfig("busy-reply-threshold", "lua-time-limit", MODIFIABLE_CONFIG, 0, LONG_MAX, server.busy_reply_threshold, 5000, INTEGER_CONFIG, NULL, NULL),/* milliseconds */
```

**`lua-time-limit` 是 `busy-reply-threshold` 的旧名字**（第二个参数是别名），
默认 5000 毫秒。网文里只提 `lua-time-limit`，这棵树里新名字是前者。

超时检测挂在 Lua 的计数钩子上（`src/script_lua.c:luaCallFunction`），
每 10 万条指令查一次时间（`src/script.c:scriptInterrupt`）。
**脚本超时不会终止脚本**，只是把服务器推进「忙」状态：
`enterScriptTimedoutMode` 让事件循环重新跑起来，
于是**其他客户端的命令开始被拒**：

```c
// src/server.c:5096-5107
    if (isInsideYieldingLongCommand() && !(c->cmd->flags & CMD_ALLOW_BUSY)) {
        if (server.busy_module_yield_flags && server.busy_module_yield_reply) {
            rejectCommandFormat(c, "-BUSY %s", server.busy_module_yield_reply);
        } else if (server.busy_module_yield_flags) {
            rejectCommand(c, shared.slowmoduleerr);
        } else if (scriptIsEval()) {
            rejectCommand(c, shared.slowevalerr);
        } else {
            rejectCommand(c, shared.slowscripterr);
        }
        return C_OK;
    }
```

四种 `-BUSY` 消息（`src/server.c:createSharedObjects`）：

| 场景 | 错误消息 |
| --- | --- |
| EVAL 脚本超时 | `-BUSY Redis is busy running a script. You can only call SCRIPT KILL or SHUTDOWN NOSAVE.` |
| FUNCTION 超时 | `-BUSY Redis is busy running a script. You can only call FUNCTION KILL or SHUTDOWN NOSAVE.` |
| 模块 `RM_Yield` 中 | `-BUSY Redis is busy running a module command.` |

**注意前两条的措辞是反的**：`scriptIsEval()` 为真时提示 `SCRIPT KILL`，
为假（FUNCTION）时提示 `FUNCTION KILL` —— 变量名和消息内容是交叉的，读源码时别被带偏。

### 杀掉脚本

`scriptKill`（`src/script.c:scriptKill`）有四条限制：

1. 没有脚本在跑 → `-NOTBUSY`；
2. 脚本来自主节点的复制 → `-UNKILLABLE`；
3. **脚本已经写过数据** → `-UNKILLABLE`（杀了会留下半截状态）；
4. `SCRIPT KILL` 只能杀 EVAL，`FUNCTION KILL` 只能杀 Function。

第 3 条是重点，它单独占一段：

```c
// src/script.c:355-361
    if (curr_run_ctx->flags & SCRIPT_WRITE_DIRTY) {
        addReplyError(c,
                "-UNKILLABLE Sorry the script already executed write "
                        "commands against the dataset. You can either wait the "
                        "script termination or kill the server in a hard way "
                        "using the SHUTDOWN NOSAVE command.");
        return;
```

**只读脚本随便杀，写脚本一旦动过数据就杀不了。**

### 复位

`scriptResetRun`（`src/script.c:scriptResetRun`）在脚本跑完后收尾：去掉 MULTI 标记、
释放 HIMPORT 字段集、超时的话退出 busy 模式并 `unprotectClient`、
把 `curr_run_ctx` 置空。

## 15.5 脚本缓存：SHA1、字典与 LRU 淘汰

### 缓存结构

脚本缓存就是 `lctx.lua_scripts` 这一个字典：SHA1 → `luaScript`。
`luaScript` 里有三样东西：原始脚本体 `body`、解析出来的 `flags`、
以及 LRU 链表节点 `node`。

`SCRIPT LOAD` 走的是 `luaCreateFunction(c, c->argv[2], 1)`（`src/eval.c:scriptCommand`）。
第二个参数 `evalsha = 1` 在 `luaCreateFunction` 里**只**用来传给 `luaScriptsLRUAdd` ——
shebang 的解析是它内部自己做的。

### LRU 只对 EVAL 生效

这是最容易搞错的一点：

```c
// src/eval.c:545-561
#define LRU_LIST_LENGTH 500
listNode *luaScriptsLRUAdd(client *c, sds sha, int evalsha) {
    /* Script eviction only applies to EVAL, not SCRIPT LOAD. */
    if (evalsha) return NULL;

    /* Evict oldest. */
    while (listLength(lctx.lua_scripts_lru_list) >= LRU_LIST_LENGTH) {
        listNode *ln = listFirst(lctx.lua_scripts_lru_list);
        sds oldest = listNodeValue(ln);
        luaDeleteFunction(c, oldest);
        server.stat_evictedscripts++;
    }

    /* Add current. */
    listAddNodeTail(lctx.lua_scripts_lru_list, sha);
    return listLast(lctx.lua_scripts_lru_list);
}
```

`evalsha` 为真（`SCRIPT LOAD`）时**直接返回 NULL，不进 LRU 链表**。
源码注释说得很清楚：淘汰只针对「滥用 EVAL 每次生成新脚本」的行为，
`SCRIPT LOAD` 加载的脚本不会因为没被引用而消失（否则 `EVALSHA` 会莫名其妙失败）。

**上限是 500 个**（`LRU_LIST_LENGTH`）。淘汰时调 `luaDeleteFunction`
（`src/eval.c:luaDeleteFunction`），同时 `server.stat_evictedscripts++`，被淘汰的脚本从字典和
Lua registry 里一起删掉。

### 缓存的其它命令

`SCRIPT` 子命令在 `scriptCommand`（`src/eval.c:scriptCommand`）：`LOAD` 编译并返回 SHA1
（**不进 LRU**）、`EXISTS` 查 SHA、`FLUSH` 清空缓存、`KILL` 杀掉正在跑的 EVAL、
`DEBUG` 开关脚本调试器。

**缓存不是持久化的**：RDB 和 AOF 里存的是**脚本体**，加载时重新编译；
副本和 AOF 里的 `EVALSHA` 会被还原成 `EVAL`。

内存记账在 `lctx.lua_scripts_mem`，INFO 里对应 `used_memory_scripts_eval`
和 `number_of_cached_scripts`（`src/server.c:genRedisInfoString`）。

## 15.6 Redis Functions：库、注册与持久化

Functions 和 Lua 的最大区别是**它是持久化的、库结构的**。

### 引擎抽象

`src/functions.h` 定义了引擎接口。核心是 `create` 和 `call` 两个回调：

```c
// src/functions.h:48-59
    int (*create)(void *engine_ctx, functionLibInfo *li, sds code, size_t timeout, sds *err);

    /* Invoking a function, r_ctx is an opaque object (from engine POV).
     * The r_ctx should be used by the engine to interaction with Redis,
     * such interaction could be running commands, set resp, or set
     * replication mode
     */
    void (*call)(scriptRunCtx *r_ctx, void *engine_ctx, void *compiled_function,
            robj **keys, size_t nkeys, robj **args, size_t nargs);

    /* get current used memory by the engine */
    size_t (*get_used_memory)(void *engine_ctx);
```

**Redis 不关心引擎是什么语言** —— 只要能编译代码、能在 `scriptRunCtx` 里跑命令、
能报内存用量就行。这棵树只注册了一个引擎：Lua（`src/function_lua.c:luaEngineInitEngine`）。

引擎注册在 `src/functions.c:functionsRegisterEngine`。**每个引擎有自己的假客户端**（`ei->c`），
带 `CLIENT_DENY_BLOCKING | CLIENT_SCRIPT` 标志 —— 脚本里不能阻塞。

### 库的结构

一个库由两部分组成：**shebang 头**（声明引擎名和库名）+ **代码**。
`functionExtractLibMetaData` 解析头部，
`functionsCreateWithLibraryCtx` 是整个流程的主干（`src/functions.c:functionsCreateWithLibraryCtx`）：

```c
// src/functions.c:995-1009
    old_li = dictFetchValue(lib_ctx->libraries, md.name);
    if (old_li && !replace) {
        old_li = NULL;
        *err = sdscatfmt(sdsempty(), "Library '%S' already exists", md.name);
        goto error;
    }

    if (old_li) {
        libraryUnlink(lib_ctx, old_li);
    }

    new_li = engineLibraryCreate(md.name, ei, code);
    if (engine->create(engine->engine_ctx, new_li, md.code, timeout, err) != C_OK) {
        goto error;
    }
```

**失败时会把旧库重新 link 回去**（`libraryLink(lib_ctx, old_li)`，
`src/functions.c:functionsCreateWithLibraryCtx`）—— `FUNCTION LOAD REPLACE` 不会因为新库编译失败把旧库弄丢。

### 超时：500 毫秒

```c
// src/functions.c:16-16
#define LOAD_TIMEOUT_MS 500
```

`FUNCTION LOAD` 默认给引擎 500 毫秒的编译预算（`src/functions.c:functionLoadCommand`）。
`mustObeyClient(c)` 为真（主节点下发、AOF 重放）时**超时设为 0** ——
主节点让副本做的事不能因为超时被拒绝。

引擎侧的超时是用 Lua 的行钩子实现的（`src/function_lua.c:luaEngineLoadHook`）。
**500 毫秒是硬上限，不是建议值** —— 库太大（编译慢）会直接报 `FUNCTION LOAD timeout`。

### 注册函数

Lua 引擎里，函数是用 `redis.register_function` 注册的
（`src/function_lua.c:luaRegisterFunction`）。**它只能在 `FUNCTION LOAD` 时调用** —— 其它时候会报
`redis.register_function can only be called on FUNCTION LOAD command`。
参数有两种形式：位置参数（名字 + 回调）或命名参数表（`function_name` / `callback` /
`description` / `flags`），见 `src/function_lua.c:luaRegisterFunctionReadNamedArgs` 和 `src/function_lua.c:luaRegisterFunctionReadPositionalArgs`。

### 调用

```c
// src/functions.c:645-656
        return;
    }

    scriptRunCtx run_ctx;

    if (scriptPrepareForRun(&run_ctx, fi->li->ei->c, c, fi->name, fi->f_flags, ro) != C_OK)
        return;

    engine->call(&run_ctx, engine->engine_ctx, fi->function, c->argv + 3, numkeys,
                 c->argv + 3 + numkeys, c->argc - 3 - numkeys);
    scriptResetRun(&run_ctx);
}
```

**中间那几行跟 EVAL 几乎一模一样** —— 同一个 `scriptPrepareForRun`，
同一个 `scriptResetRun`。差别只有两点：函数按**名字**查（不是 SHA），
入口是 `engine->call` 而不是直接调 Lua 函数。

参数传递也不一样：**EVAL 的 `KEYS`/`ARGV` 是全局变量，Function 的 keys/args
是函数参数**（`src/script_lua.c:luaCallFunction` 里 `SCRIPT_EVAL_MODE` 决定走哪条路）。

### 持久化

Functions **进 RDB**（`src/rdb.c:rdbSaveFunctions`），**也进 AOF** —— AOF 重写时把每个库
写成一条 `FUNCTION LOAD` 命令（`src/aof.c:rewriteFunctions`）。

RDB 的操作码是 `RDB_OPCODE_FUNCTION2`（245，`src/rdb.h:RDB_OPCODE_FUNCTION2`），
`2` 后缀表示第二个版本（带库名的那种格式）。

### 与 EVAL 的逐项对比

| | EVAL / EVALSHA | FUNCTION / FCALL |
| --- | --- | --- |
| 标识 | SHA1（`f_<sha1>`） | **名字**（`mylib.myfunc`） |
| 组织 | 单个脚本 | **库**，库下多个函数 |
| shebang | 可选（无则进入兼容模式） | **必需**，且要声明 `name=` |
| 存活 | 进程内，重启即失 | **进 RDB 和 AOF** |
| 淘汰 | EVAL 触发的脚本会被 LRU 淘汰 | **不淘汰** |
| 参数 | `KEYS` / `ARGV` 全局变量 | keys/args 作为**函数参数** |
| 加载超时 | 无 | **500 毫秒** |
| kill | `SCRIPT KILL` | `FUNCTION KILL` |

## 15.7 Module API：模块怎么加载进来

### 动态库加载

`MODULE LOAD <path>` 的入口是 `moduleCommand`（`src/module.c:moduleCommand`），
最终走到 `moduleLoad`：

```c
// src/module.c:14146-14161
    handle = dlopen(path,RTLD_NOW|RTLD_LOCAL);
    if (handle == NULL) {
        serverLog(LL_WARNING, "Module %s failed to load: %s", path, dlerror());
        return C_ERR;
    }
    onload = (int (*)(void *, void **, int))(unsigned long) dlsym(handle,"RedisModule_OnLoad");
    if (onload == NULL) {
        dlclose(handle);
        serverLog(LL_WARNING,
            "Module %s does not export RedisModule_OnLoad() "
            "symbol. Module not loaded.",path);
        return C_ERR;
    }

    return moduleOnLoad(onload, path, handle, module_argv, module_argc, is_loadex, source);
}
```

四个要点：

1. **先 `stat` 检查可执行权限**（对 `.so` 来说意义不大，但源码里有）；
2. **`dlopen` 用 `RTLD_NOW | RTLD_LOCAL`** —— `RTLD_NOW` 表示符号缺失立刻报错，
   `RTLD_LOCAL` 表示模块符号不进全局命名空间；
3. **`dlsym` 找 `RedisModule_OnLoad`** —— 这是模块**唯一**必须的导出符号；
4. 找不到符号就 `dlclose` 回滚。

`dlsym` 拿到的是函数指针，直接转成 `int (*)(void *, void **, int)` 调用。

### 加载后的注册

```c
// src/module.c:14166-14183
    RedisModuleCtx ctx;
    moduleCreateContext(&ctx, NULL, REDISMODULE_CTX_TEMP_CLIENT); /* We pass NULL since we don't have a module yet. */
    if (onload((void*)&ctx,module_argv,module_argc) == REDISMODULE_ERR) {
        serverLog(LL_WARNING,
            "Module %s initialization failed. Module not loaded", path ? path : "(null)");
        if (ctx.module) {
            moduleUnregisterCleanup(ctx.module);
            moduleRemoveCateogires(ctx.module);
            moduleFreeModuleStructure(ctx.module);
        }
        moduleFreeContext(&ctx);
        if (handle) dlclose(handle);
        return C_ERR;
    }

    /* Redis module loaded! Register it. */
    dictAdd(modules,ctx.module->name,ctx.module);
    ctx.module->blocked_clients = 0;
```

**模块的 `OnLoad` 返回失败时，一切回滚**：`moduleUnregisterCleanup` 把已经注册的
命令、订阅、过滤器、配置全撤掉，`dlclose` 关掉动态库（`src/module.c:moduleUnregisterCleanup`）。

### `RedisModule_Init`：函数指针怎么交接

模块作者写的第一行通常是 `RedisModule_Init(ctx, "myname", 1, REDISMODULE_APIVER_1)`。
这个函数是**内联在头文件里的**（`src/redismodule.h:RedisModule_Init`）：

```c
// src/redismodule.h:1545-1553
static int RedisModule_Init(RedisModuleCtx *ctx, const char *name, int ver, int apiver) {
    void *getapifuncptr = ((void**)ctx)[0];
    RedisModule_GetApi = (int (*)(const char *, void *)) (unsigned long)getapifuncptr;
    REDISMODULE_GET_API(Alloc);
    REDISMODULE_GET_API(TryAlloc);
    REDISMODULE_GET_API(Calloc);
    REDISMODULE_GET_API(TryCalloc);
    REDISMODULE_GET_API(Free);
    REDISMODULE_GET_API(Realloc);
```

**交接机制很朴素**：`ctx` 的第一个字节被当成函数指针，`RedisModule_GetApi` 就是
「按名字取 API 函数指针」的取件窗口 —— `REDISMODULE_GET_API(name)` 展开成
`RedisModule_GetApi("RedisModule_" #name, ((void **)&RedisModule_ ## name))`
（`src/redismodule.h:REDISMODULE_GET_API`）。

所以模块头文件里的 `RedisModule_Alloc` 之类**全是函数指针变量**，不是函数
（`REDISMODULE_API` 声明的是指针类型，见 `src/redismodule.h:RedisModule_Alloc`）。模块初始化时
逐个按名字把内核里的实现填进来 —— **没有版本协商**。

**这意味着模块编译时链接的 `redismodule.h` 版本必须和运行时的内核匹配**：
头文件里有某个 API、内核没有，初始化就会失败。

## 15.8 模块怎么把命令交给 Redis

### 注册命令

```c
// src/module.c:1389-1399
    sds declared_name = sdsnew(name);
    RedisModuleCommand *cp = moduleCreateCommandProxy(ctx->module, declared_name, sdsdup(declared_name), cmdfunc, flags, firstkey, lastkey, keystep);
    cp->rediscmd->arity = cmdfunc ? -1 : -2; /* Default value, can be changed later via dedicated API */

    pauseAllIOThreads();
    serverAssert(dictAdd(server.commands, sdsdup(declared_name), cp->rediscmd) == DICT_OK);
    serverAssert(dictAdd(server.orig_commands, sdsdup(declared_name), cp->rediscmd) == DICT_OK);
    resumeAllIOThreads();

    cp->rediscmd->id = ACLGetCommandID(declared_name); /* ID used for ACL. */
    return REDISMODULE_OK;
```

**关键就是那两行 `dictAdd`** —— 模块命令直接进 `server.commands`，
跟内置命令在同一张表里。这是「模块能改 Redis 词汇表」的物理实现。

注意 `pauseAllIOThreads()` / `resumeAllIOThreads()` 包住字典写 ——
因为 IO 线程可能正在读命令表。

### 命令代理

`moduleCreateCommandProxy`（`src/module.c:moduleCreateCommandProxy`）造出的代理命令里，
最要紧的是这三行：

```c
// src/module.c:1420-1426
    cp->rediscmd = zcalloc(sizeof(*rediscmd));
    cp->rediscmd->declared_name = declared_name; /* SDS for module commands */
    cp->rediscmd->fullname = fullname;
    cp->rediscmd->group = COMMAND_GROUP_MODULE;
    cp->rediscmd->proc = RedisModuleCommandDispatcher;
    cp->rediscmd->flags = flags | CMD_MODULE;
    cp->rediscmd->module_cmd = cp;
```

**所有模块命令的 `proc` 都是同一个**：`RedisModuleCommandDispatcher`。
内核调用它，它再转调模块自己的函数：

```c
// src/module.c:1019-1026
void RedisModuleCommandDispatcher(client *c) {
    RedisModuleCommand *cp = c->cmd->module_cmd;
    RedisModuleCtx ctx;
    moduleCreateContext(&ctx, cp->module, REDISMODULE_CTX_COMMAND);

    ctx.client = c;
    cp->func(&ctx,(void**)c->argv,c->argc);
    moduleFreeContext(&ctx);
```

**模块命令有 `CMD_MODULE` 标志**（`src/module.c:moduleCreateCommandProxy`），
命令组是 `COMMAND_GROUP_MODULE` —— `COMMAND INFO` 里能看出来。
`arity` 默认是 -1 或 -2，也就是**不检查参数个数**，模块自己负责。

### 键空间通知

模块可以**订阅**键空间事件（`RM_SubscribeToKeyspaceEvents`，
`src/module.c:RM_SubscribeToKeyspaceEvents`），也可以**主动发出**键空间事件（`src/module.c:RM_NotifyKeyspaceEvent`）。

**`RM_NotifyKeyspaceEvent` 是给模块自己的逻辑键用的** —— 模块内部的索引结构
不在 Redis 的键空间里，想让订阅者知道它变了，就手动发一个事件。

**回调是同步执行的**（`src/module.c:RM_SubscribeToKeyspaceEvents`）：在里面改键空间是危险且不推荐的，
要在通知后做事，用 `RM_AddPostNotificationJob`。

### 长时间运行的模块命令

模块命令可能跑很久，模块可以主动让出事件循环（`src/module.c:RM_Yield`）。
**`RM_Yield` 和脚本超时是同一套「忙」机制的两个入口**：
它设上 `server.busy_module_yield_flags`，`processCommand` 就会开始拒命令
（`src/server.c:processCommand`）。区别是脚本超时由内核自动检测，模块得自己主动调。

`RM_Yield` 有节流：下次 yield 的时间是 `now + 1000000 / server.hz` 微秒 ——
大约一个事件循环周期，所以**不能靠频繁 yield 提高并发**。

模块线程安全调用（`REDISMODULE_CTX_THREAD_SAFE`）下，
`RM_Yield` 还要处理 GIL 的交接 —— 主线程可能在等模块线程让出。

## 15.9 模块自己的数据类型

### 注册

`RM_CreateDataType`（`src/module.c:RM_CreateDataType`）读的是一个**版本化的方法集**：
结构体第一个字段是版本号，内核按版本号决定读哪些回调——
v1 是基础四件套（`rdb_load` / `rdb_save` / `aof_rewrite` / `mem_usage` / `digest` / `free`），
v2 加 aux 字段，v3 加 `free_effort` / `unlink` / `copy` / `defrag`，v4 换成带上下文的新版回调，
v5 再加 `aux_save2`。

**`name` 必须是 9 个字符**，`encver` 在 0..1023（`src/module.c:moduleTypeEncodeId`）。
**名字被编成 64 位 ID**：9 个字符 × 6 位 = 54 位，低 10 位留给编码版本。
RDB 里存的就是这个 ID，加载时按 ID 找回是哪个模块的哪个类型。

### RDB 序列化

模块类型的值在 RDB 里存成一个特殊类型（`src/rdb.c:rdbSaveObject`）：

```c
// src/rdb.c:1731-1740
        if (retval == -1)
            io.error = 1;
        else
            io.bytes += retval;

        if (io.ctx) {
            moduleFreeContext(io.ctx);
            zfree(io.ctx);
        }
        return io.error ? -1 : (ssize_t)io.bytes;
```

**先写类型 ID，再写模块自己的表示，最后写一个 EOF 标记。**
加载时按 ID 找回模块类型，调用 `rdb_load`（`src/rdb.c:rdbLoadObject`）。

### AOF 重写：没有 `aof_rewrite` 就重写失败

```c
// src/aof.c:2937-2946
    /* The aof_rewrite callback is optional for a module data type. Calling it
     * when it is NULL would crash the child process performing the AOF
     * rewrite, so fail the rewrite with a clear error instead. */
    if (mt->aof_rewrite == NULL) {
        serverLog(LL_WARNING,
            "Can't rewrite the append only file: the module data type '%s' "
            "does not implement the aof_rewrite callback. Enable "
            "aof-use-rdb-preamble to rewrite the AOF for this data type.",
            mt->entity.name);
        return 0;
```

**`aof_rewrite` 是可选的，但缺了它 AOF 重写会失败** —— 不是崩溃，
是明确报错并提示改用 `aof-use-rdb-preamble`（用 RDB 前导包绕开）。
源码注释写得很清楚：宁可不重写，也不能让子进程崩。

### 内存用量回调

模块数据类型要报内存，得实现 `mem_usage` 或 `mem_usage2`
（`src/module.c:moduleGetMemUsage`）。**`mem_usage2` 优先于 `mem_usage`** ——
新版回调多了 key 和采样大小，能按需采样估算。

## 15.10 模块内存怎么算进 `used_memory`

### 分配接口

```c
// src/module.c:562-570
    /* Use 'zmalloc_usable()' instead of 'zmalloc()' to allow the compiler
     * to recognize the additional memory size, which means that modules can
     * use the memory reported by 'RM_MallocUsableSize()' safely. In theory this
     * isn't really needed since this API can't be inlined (not even for embedded
     * modules like TLS (we use function pointers for module APIs), and the API doesn't
     * have the malloc_size attribute, but it's hard to predict how smart future compilers
     * will be, so better safe than sorry. */
    return zmalloc_usable(bytes,NULL);
}
```

**关键在于 `zmalloc_usable` 而不是 `malloc`。** `zmalloc` 是 Redis 自己的分配器封装
（见 03 章），内存立刻进 `zmalloc_used_memory()`，也就是 `INFO memory` 里的 `used_memory`。

**所以模块用 `malloc` 分配的内存完全不进 `used_memory`** —— 既不参与 `maxmemory`
淘汰判断，`MEMORY USAGE` 也算不准。模块作者必须用 `RedisModule_Alloc` 系列 API。

同族的还有：

| API | 行为 |
| --- | --- |
| `RedisModule_Alloc` | 分配，失败则 panic |
| `RedisModule_TryAlloc` | 分配，失败返回 NULL |
| `RedisModule_Realloc` / `TryRealloc` | 重新分配 |
| `RedisModule_Free` | 释放 |
| `RedisModule_Strdup` | 字符串复制 |

### 查自己占了多少

模块想知道某次分配占了多少字节，调 `RM_MallocSize`（`src/module.c:RM_MallocSize`）。

**`RM_MallocSize` 与 `RM_MallocUsableSize` 的区别**：前者是「我们申请了多少」，
后者是「底层分配器实际给了多少」。`RM_Alloc` 特意用 `zmalloc_usable`，
就是为了让这两个值在编译期可推导 —— 模块 API 是函数指针，没法内联，但尽量保证语义一致。

针对特定类型的还有 `RM_MallocSizeString` / `RM_MallocSizeDict`
（`src/module.c:RM_MallocSizeString`），后者只算字典结构本身的开销，不含键值。

### 整体水位

```c
// src/module.c:12505-12509
float RM_GetUsedMemoryRatio(void){
    float level;
    getMaxmemoryState(NULL, NULL, NULL, &level);
    return level;
}
```

模块想知道「现在内存用了百分之多少」，调这个。返回值在 0..1 之间，
1 表示正好到 `maxmemory`，大于 1 表示超了。

**注意：没有 `RedisModule_UsedMemory` 这个 API** —— 网文里常见的那个名字在这棵树里不存在。
想拿「已用内存字节数」，只能用 `RedisModule_GetUsedMemoryRatio` 拿比例，或者自己记账。

### INFO 里怎么看模块内存

**没有单独的 `used_memory_modules` 字段** —— 模块内存混在 `used_memory` 里，
因为 `RM_Alloc` 就是 `zmalloc_usable`。

INFO memory 段里跟脚本/函数相关的字段是：

| 字段 | 含义 |
| --- | --- |
| `used_memory_vm_eval` / `used_memory_vm_functions` / `used_memory_vm_total` | EVAL 与 Functions 的 Lua VM 占用，及其和 |
| `used_memory_scripts_eval` / `used_memory_functions` / `used_memory_scripts` | 脚本缓存、库缓存，及其和 |
| `number_of_cached_scripts` | 缓存里的脚本数 |
| `number_of_functions` / `number_of_libraries` | 函数与库的数量 |

（见 `src/server.c:genRedisInfoString`。）

**`INFO modules` 段里没有内存字段** —— 它报的是版本、API 版本、过滤器数量、
依赖关系（`usedby` / `using`）、选项（`src/module.c:genModulesInfoString`）。
模块占了多少内存，只能从 `used_memory` 总额里看，或自己用
`RedisModule_MallocSize` 逐个统计。

## 15.11 模块与命令表：`commands.def` 是生成的，模块命令是动态的

### 内置命令：生成的

```c
// src/commands.def:1-4
/* Automatically generated by generate-command-code.py, do not edit. */


/* We have fabulous commands from
```

第一行就写着「自动生成，别手改」。生成规则在 Makefile 里：

```c
// src/Makefile:515-519
$(COMMANDS_DEF_FILENAME).def: commands/*.json ../utils/generate-command-code.py
	$(QUIET_GEN)$(PYTHON) ../utils/generate-command-code.py $(GEN_COMMANDS_FLAGS)

fmtargs.h: ../utils/generate-fmtargs.py
	$(QUITE_GEN)sed '/Everything below this line/,$$d' $@ > $@.tmp
```

源头是 `src/commands/*.json` —— 每个命令一个 JSON 文件，
`utils/generate-command-code.py` 把它们编译成 `commands.def`，
再由 `commands.c` 包进 `redisCommandTable[]`。

启动时把静态表灌进字典（`src/server.c:populateCommandTable`）：
两张字典：`server.commands`（受 `rename-command` 影响）和
`server.orig_commands`（不受影响）。

### 模块命令：运行时塞进去

模块命令**不走 JSON、不走代码生成**，而是运行时 `dictAdd` 进同一张表
（见 15.8 的 `RM_CreateCommand`）。所以：

- `COMMAND LIST` 里能看到模块命令，组是 `module`；
- `COMMAND INFO` 能查到它的 flags 和 arity；
- ACL 规则、集群路由对它一视同仁；
- **模块命令不能被 `rename-command` 改掉** —— `orig_commands` 里也有它，
  但那是给「原始名」用的。

### 一条命令进 `server.commands` 的完整路径

```
EVAL               → commands.def → commands.c → redisCommandTable[] → populateCommandTable() → server.commands
myscript.mycmd    → RedisModule_OnLoad → RM_CreateCommand() → moduleCreateCommandProxy() → dictAdd(server.commands)
```

**两条路最终汇到同一个 dict。** 这是模块能「加命令」的根本原因 ——
它加的就是一个 `struct redisCommand`，只是 `proc` 指向分派器而不是内核函数。

## 15.12 这棵树的新东西：keymeta 元数据框架

### 设计

`src/keymeta.h` 的文件头注释把整个框架说清楚了（`src/keymeta.h`）：
keymeta 是**给 key 挂元数据并维护它的框架** ——

- 全局最多注册 **8 个元数据类**，类 1..7 留给模块；
- 每个类有唯一的 ID 和名字，像模块数据类型名一样，但有自己的命名空间；
- 每个类提供一组覆盖 key 生命周期（copy、rename、unlink、free、持久化、碎片整理）
  的回调；
- 每个 key 最多带 8 个独立的元数据值，每个值对应一个类；
- 8 字节的槽位既可以放内联数据，也可以放指向更大结构的指针/句柄。

**这是这棵树相对 7.x 最大的结构性变化之一**：元数据从「TTL 专用」
变成了「通用框架」，模块终于可以往 key 上挂自己的东西。

### 八个类，类 0 给 TTL

```c
// src/keymeta.h:49-60
/* kvmeta - Metadata to be attached to kvobj */
#define KEY_META_ID_EXPIRE        0 /* Must be first */
/* IDs 1..7 are available for modules */
#define KEY_META_ID_MODULE_FIRST  1
#define KEY_META_ID_MODULE_LAST   7
#define KEY_META_ID_MAX           8

#define KEY_META_MAX_NUM_MODULES  (KEY_META_ID_MODULE_LAST - KEY_META_ID_MODULE_FIRST + 1)

#define KEY_META_MASK_NONE        0
#define KEY_META_MASK_MODULES     (((1U << KEY_META_MAX_NUM_MODULES) - 1) << KEY_META_ID_MODULE_FIRST)
#define KEY_META_MASK_EXPIRE      (1U << KEY_META_ID_EXPIRE)
```

**总共 8 个类，类 0 固定给过期时间，类 1..7 给模块** ——
也就是说**一个 Redis 实例最多同时有 7 个模块各占一个元数据类**。
类用完了，`RM_CreateKeyMetaClass` 就返回 -4。

### 存储：8 字节槽位排在 kvobj 前面

```c
// src/object.h:45-52
 * kvobj with metadata (+expiration)
 * ---------------------------------
 * Up to 8 metadata classes are supported, each storing one 8-byte field.
 * Class 0 is reserved for expiration time. Metadata blocks are placed before
 * the kvobj itself, in reverse class order.
 * 
 * Example of a key with expiration time (metabits=0b00000001):
 *     +--------------+--------------+----------+--------------------+
```

**元数据槽位排在 kvobj 之前**（低地址方向），逆类序排列。
每个槽位 8 字节。`kvobj` 里有一个字节的 `metabits` 位图，
标记哪些类有值。

槽位怎么定位？靠 `popcount`：

```c
// src/object.c:36-44
    
    uint32_t maskId = 1u << metaId;
    serverAssert(bits & maskId);
    
    /* Count set bits with lower IDs to get the compacted slot index. */
    uint32_t lowerMask = maskId - 1u;
    int metaSlot = __builtin_popcount(bits & lowerMask);
    return ((uint64_t *)kv) - metaSlot - 1;
}
```

**槽位是紧凑的** —— 只有实际用到的类才占位置，`popcount` 出来的序号直接就是
「往低地址数第几个 8 字节槽」。类 0（TTL）是特例，永远在 `kv - 1`，不需要数。

### 模块怎么用：注册一个类、往 key 上挂值

模块侧 API 在 `src/redismodule.h`。注册一个元数据类是 `RM_CreateKeyMetaClass`
（`src/module.c:RM_CreateKeyMetaClass`），**注册有时间和位置的限制**。返回值是错误码，不是句柄：

| 返回值 | 含义 |
| --- | --- |
| `-1` | 调用时机不对（不在 OnLoad、不在启动期、调试开关也没开） |
| `-2` | `confPtr` 是空的 |
| `-3` | 配置结构体版本号不对（`version` 为 0 或超过 `REDISMODULE_KEY_META_VERSION`） |
| `-4` | 7 个模块类槽位已经占满了 |
| `1`..`7` | 成功，返回类 ID（就是 `KEY_META_ID_MODULE_FIRST` 到 `LAST`） |

配置结构体是版本化的，版本号是 1（`RedisModuleKeyMetaClassConfig`，
`src/redismodule.h:RedisModuleKeyMetaClassConfig`）：

```c
// src/redismodule.h:1104-1111
 * See RM_CreateKeyMetaClass() documentation in module.c for detailed information. */
typedef struct RedisModuleKeyMetaClassConfig {
    uint64_t version;
#define REDISMODULE_META_ALLOW_IGNORE 0
    uint64_t flags;
    uint64_t reset_value;
    RedisModuleKeyMetaCopyFunc copy;
    RedisModuleKeyMetaRenameFunc rename;
```

**`reset_value` 是这套设计里最关键的字段**：它是「这个 key 上没有挂东西」的哨兵值。
内核只在元数据值 **不等于** `reset_value` 时才调用回调 —— 这一条同时解决了三件事：
不会重复 free、不会把哨兵写进 RDB/AOF、模块逻辑不用自己判断挂没挂过。

底层怎么分配类 ID（`src/keymeta.c:keyMetaClassCreate`），类名**必须是 4 个字符**，取自那套
64 字符表。内核会加上 `META-` 前缀变成 9 字符全名，再编码成整数
（`keyMetaClassEncode`，`src/keymeta.c:keyMetaClassEncode`）：

```c
// src/keymeta.c:94-100
    for (int j = 0; j < KM_FULLNAME_LEN; j++) {
        const char *p = strchr(keyMetaCharSet, fullname[j]);
        if (!p) return 0; /* Invalid character in name */
        unsigned long pos = p - keyMetaCharSet;
        encName9Chars = (encName9Chars << KM_ENC_CHAR_BITS) | pos;
        if (j >= KM_PREFIX_LEN) encName4chars = (encName4chars << KM_ENC_CHAR_BITS) | pos;
    }
```

每字符 6 bit，9 字符 54 bit，再加 10 bit 版本号 —— **和模块数据类型名的编码方式一样**
（`moduleTypeEncodeId`，`src/module.c:moduleTypeEncodeId`）。另外还有一个 32 位的「类规格」，
把 4 字符名（24 bit）、版本号（5 bit）、标志位（3 bit）塞进一个整数，用于 RDB 序列化。

### 往 key 上挂值

`RM_SetKeyMeta` 会走到底层的 `keyMetaSetMetadata`：

```c
// src/keymeta.c:866-877
    if (kv->metabits & (1u << id)) {
        *kvobjMetaRef(kv, id) = metadata;
        return kv;
    }

    /* We need to grow kv to add a new 8-byte metadata slot. */
    kv = keyMetaReallocKv(db, kv, kv->metabits | (1u << id));

    /* Set new metadata */
    *kvobjMetaRef(kv, id) = metadata;

    return kv;
```

**第一次挂上去要重新分配 kvobj**（`keyMetaReallocKv`），
所以 kvobj 的指针会变。模块 API 层用 `moduleKeyUpdateKv` 修正了句柄里的指针
（`src/module.c:RM_SetKeyMeta`）。

`RM_SetKeyMeta` 要求 key **以写模式打开**（`REDISMODULE_WRITE`）——
读模式下挂元数据直接返回 `REDISMODULE_ERR`。注释里明说：第一次挂类可能重新分配 key，
**同一 key 的其它打开句柄会失效**。

### 生命周期回调

模块要为每个类提供一组回调，覆盖 key 的生命周期。
内核在 `src/keymeta.c` 里逐个调用：

| 回调 | 什么时候调 | 源码位置 |
| --- | --- | --- |
| `copy` | `COPY`、`RESTORE`、持久化复制 | `src/keymeta.c:keyMetaOnCopy` |
| `rename` / `move` | `RENAME`、`MOVE`、跨 db 移动 | `src/keymeta.c:keyMetaOnRename`、`src/keymeta.c:keyMetaOnMove` |
| `unlink` | key 被逻辑删除或覆盖（值还没 free） | `src/keymeta.c:keyMetaOnUnlink` |
| `free` | kvobj 真正释放时 | `src/keymeta.c:keyMetaOnFree` |
| `rdb_save` / `rdb_load` / `aof_rewrite` | RDB 存取与 AOF 重写 | `src/keymeta.c:rdbLoadKeyMetadata` |

`copy` 的实现最能说明「回调是可选的」这件事（`src/keymeta.c:keyMetaOnCopy`）：
三个条件缺一不可 —— 值不等于 `reset_value`、类提供了 `copy` 回调、
回调返回真（返回假表示「这份元数据不要复制过去」）。
**没提供 `copy` 的类，元数据在 `COPY` 时会静默丢失**。

`unlink` 与 `free` 的分工写在注释里：

- `unlink` 跑在**值对象真正释放之前**，时机与 `moduleNotifyKeyUnlink()` 一致，
  让模块把 per-key 的元数据从外部索引上摘掉；
- `free` 跑在 kvobj 真正被释放时。

### 持久化：RDB_OPCODE_KEY_META

RDB 里的格式是「先元数据，后类型和值」。保存时用 **lazy header writing**：先把各个类的
数据写进一个临时缓冲区，统计有几个类**真的写了数据**，只有 `numClasses > 0` 才写
`RDB_OPCODE_KEY_META` 这个 opcode（`src/keymeta.c:rdbSaveKeyMetadata`）—— **一个字节都没写的类
不会出现在 RDB 里**，这个 opcode 本身（`src/rdb.h:RDB_OPCODE_KEY_META`，值 243）也不会出现：

```c
// src/keymeta.c:638-649
    if (numClasses == 0) {
        sdsfree(payload_rio.io.buffer.ptr);
        return 0;
    }

    /* Now write: [RDB_OPCODE_KEY_META][numClasses][payload] */
    if ((rdbSaveType(rdb, RDB_OPCODE_KEY_META) == -1) ||
        (rdbSaveLen(rdb, numClasses) == -1) ||
        (rdbWriteRaw(rdb, payload_rio.io.buffer.ptr, sdslen(payload_rio.io.buffer.ptr)) == -1))
    {
        goto error;
    }
```

加载侧的入口在 `rdbResolveKeyType`：

```c
// src/rdb.c:2477-2487
    if (*type == RDB_OPCODE_KEY_META) {
        /* Load key metadata from RDB */
        uint64_t numClasses;
        if ((numClasses = rdbLoadLen(rdb, NULL)) == RDB_LENERR) {
            return -1;
        }
        if (rdbLoadKeyMetadata(rdb, dbid, numClasses, spec) == -1) {
            return -1;
        }
        /* Read the actual object type after metadata */
        *type = rdbLoadObjectType(rdb);
```

注意这个函数名里的 "Resolve"：**元数据 opcode 出现在类型字节之前**，
所以加载器得先看到 `RDB_OPCODE_KEY_META`，把元数据读走，
才知道后面那个字节是真正的对象类型。

类没注册怎么办？看 `rdbLoadKeyMetadata` 的逻辑：类名对不上，
就看类规格里的 `ALLOW_IGNORE` 标志决定是跳过还是报错。
**这就是 `REDISMODULE_META_ALLOW_IGNORE`（`src/redismodule.h:REDISMODULE_META_ALLOW_IGNORE`）的用途** ——
一个「元数据可以丢失」的模块，在别的实例上没装它时数据不会读不回来。

AOF 侧走 `keyMetaOnAof`（`src/keymeta.c:keyMetaOnAof`），每个类调自己的 `aof_rewrite` 回调：

```c
// src/keymeta.c:666-676
    /* Iterate module metadata and invoke per-class aof_rewrite if provided */
    uint32_t mbits = kv->metabits >> KEY_META_ID_MODULE_FIRST;
    if (likely(mbits == 0)) return 1;

    int keyMetaId = KEY_META_ID_MODULE_FIRST;
    do {
        if (mbits & 1) {
            serverAssert(keyMetaClass[keyMetaId].state == CLASS_STATE_INUSE);

            uint64_t meta = *pMeta;
            if (meta != keyMetaClass[keyMetaId].conf.reset_value &&
```

**AOF 重写没有「懒写」机制** —— 每个挂着的类都会被问到一次，没提供 `aof_rewrite`
回调的类就等于「这个 key 的 AOF 重写会丢东西」。和 `RedisModule_CreateDataType` 那里
「没有 `aof_rewrite` 回调就重写失败」的规矩不同，这里是**静默跳过**。

**8 字节这个限制很实在**：想挂复杂结构，模块得自己用 `RedisModule_Alloc` 分配、
把指针或 ID 塞进这 8 字节，再自己在 `free` 回调里回收。框架只管「这个 key 上有一个
属于类 3 的 8 字节值」，不管那 8 字节是什么。

## 15.13 本章要点回顾

### 关键要点

1. **脚本的 SHA1 覆盖整个脚本体，包括 shebang 那一行**（`src/eval.c:luaCreateFunction`），
   编译时才跳过 shebang—— **改 shebang 会改 SHA**。
2. **没写 shebang 的脚本自动带上 `SCRIPT_FLAG_EVAL_COMPAT_MODE`**（`src/eval.c:evalExtractShebangFlags`），
   在 `evalGetCommandFlags` 里直接 return，**几乎所有前置检查都被跳过**
   （`src/script.c:scriptPrepareForRun`）。想让脚本受约束，就得写 `#!lua flags=...`。
3. **脚本声明的 flag 会在运行时改写命令 flag**（`src/script.c:scriptFlagsToCmdFlags`）：
   `no-writes` 去掉 `CMD_WRITE`，没声明 `allow-oom` 加上 `CMD_DENYOOM`，
   `CMD_MAY_REPLICATE` 一律被清掉。
4. **Lua 沙箱是四张允许表 + 一张拒绝表**（`src/script_lua.c:libraries_allow_list`），
   全局表用 `__newindex` 元方法拦截写入（`src/script_lua.c:luaNewIndexAllowList`）；
   `lua-enable-deprecated-api` 默认关闭。
5. **脚本缓存的字典里同时存着原始脚本体**，好让复制和 AOF 把 `EVALSHA` 还原成 `EVAL`。
6. **LRU 淘汰只对 `EVAL` 生效** —— `luaScriptsLRUAdd` 开头就是
   `if (evalsha) return NULL;`（`src/eval.c:luaScriptsLRUAdd`），上限 `LRU_LIST_LENGTH` 是 500。
7. **`FUNCTION LOAD` 有 500 毫秒的硬超时**（`src/functions.c:LOAD_TIMEOUT_MS`），跟脚本的
   `busy-reply-threshold`（默认 5000 毫秒，`src/config.c:static_configs`）是两套独立机制。
8. **Redis Functions 的库是持久的**：进 RDB（`RDB_OPCODE_FUNCTION2`，值 245，
   `src/rdb.h:RDB_OPCODE_FUNCTION2`），AOF 重写时写成 `FUNCTION LOAD`（`src/aof.c:rewriteFunctions`）；
   而 Lua 脚本**重启即失**。
9. **模块命令是运行时动态塞进命令表的**：`RM_CreateCommand` 造出代理命令，
   `moduleCreateCommandProxy` 把它 `dictAdd` 到 `server.commands`
   （`src/module.c:RM_CreateCommand`），所有模块命令共用一个 `RedisModuleCommandDispatcher`
   （`src/module.c:RedisModuleCommandDispatcher`）。`src/commands.def` 本身是生成的
   （`src/Makefile:COMMANDS_DEF_FILENAME`），跟模块命令没关系。
10. **模块内存必须走 `RedisModule_Alloc`**（内部是 `zmalloc_usable`，
    `src/module.c:RM_Alloc`），否则不进 `used_memory`。这棵树**没有**
    `RedisModule_UsedMemory` 这个 API，**也没有** `used_memory_modules` 这个 INFO 字段。
11. **模块数据类型没有 `aof_rewrite` 回调就会导致 AOF 重写失败**
    （`src/aof.c:rewriteModuleObject`）—— 硬失败，不是静默跳过。
12. **keymeta 是这棵树的新框架**：共 8 个元数据类，类 0 固定给 TTL，类 1..7 给模块
    （`src/keymeta.h:KEY_META_ID_EXPIRE`），**一个实例最多 7 个模块各占一个类**；槽位 8 字节、
    排在 kvobj 之前，序号靠 `__builtin_popcount` 算（`src/object.c:kvobjMetaRef`）；
    **`reset_value` 是「没挂东西」的哨兵**，内核只在值不等于它时才调回调。
13. **`SCRIPT KILL` 杀不了已经写过东西的脚本**（`src/script.c:scriptKill`）——
    一旦产生过写操作就返回 `UNKILLABLE`。

## 15.14 接下来

这一章讲的是「怎么给 Redis 加功能」。下一章讲**「加完功能之后，
线上出问题了怎么找」** —— 其实是同一件事的两半：

- **扩展给你的是能力边界**：Lua 沙箱能干什么、模块能改到哪一步、
  你的内存算不算进 `used_memory`。**不清楚边界就不知道该往哪边写**。
- **可观测给你的是定位手段**：脚本跑飞了、模块把内存吃满了、
  `used_memory` 涨了但不知道涨在哪 —— 这时候你需要的是
  `INFO memory` / `SLOWLOG` / `LATENCY` 这套工具，而不是源码。

衔接点有三处：**15.4 的 `busy` 状态**（脚本超时后客户端看到 `BUSY`，
下一章讲怎么用 `SLOWLOG` 和 `LATENCY` 定位是哪个脚本跑飞了）；
**15.10 的模块内存**（进了 `used_memory` 但没有单独的 section，
下一章 §16.2 讲 `used_memory_dataset` 怎么算出来的）；
**15.11 的动态命令表**（模块命令运行时进 `server.commands`，
`INFO commandstats` 里会出现它们，下一章 §16.5 讲字段口径）。

> **一条纪律**：扩展代码跑在核心里，**没有沙箱**。
> 所以模块的每一次上线都应该配好对应的可观测手段 ——
> 至少要知道它占了多少内存、它的命令被调了多少次、它有没有拖慢主线程。
> 这三件事恰好就是下一章的三节。

**[16 可观测与性能定位](./16-可观测与性能定位.md)**

## 引用

本文涉及的结构体、宏与函数，均取自 Redis 源码
（`/work/ai/cwork/redis`，分支 `unstable`，
`git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55f`，
核对时间：2026-12-04）：

| 事实 | 出处 |
| --- | --- |
| `sha1hex()`：脚本 SHA1 的计算 | `src/eval.c:sha1hex` |
| `evalCalcFunctionName()`：函数名 `f_<sha1>` 的拼装 | `src/eval.c:evalCalcFunctionName` |
| `evalExtractShebangFlags()`：解析 `#!lua flags=...` | `src/eval.c:evalExtractShebangFlags` |
| `evalGetCommandFlags()`：运行时叠加脚本 flag | `src/eval.c:evalGetCommandFlags` |
| `luaCreateFunction()`：编译、注册、进 Lua registry 与脚本字典 | `src/eval.c:luaCreateFunction` |
| SHA1 覆盖整个脚本体（含 shebang） | 同上 |
| 编译时跳过 shebang 保留换行 | 同上 |
| `luaDeleteFunction()`：脚本从字典中删除 | `src/eval.c:luaDeleteFunction` |
| `LRU_LIST_LENGTH` 与 `luaScriptsLRUAdd()`：LRU 只对 EVAL 生效 | `src/eval.c:luaScriptsLRUAdd` |
| 查 Lua registry，找不到时 EVALSHA 回 `-NOSCRIPT` | `src/eval.c:evalGenericCommand` |
| `evalCommand()`：命令入口 | `src/eval.c:evalCommand` |
| `scriptCommand()`：`SCRIPT LOAD` 等子命令 | `src/eval.c:scriptCommand` |
| `scripts_flags_def[]`：脚本 flag 名字表 | `src/script.c:scripts_flags_def` |
| `scriptGetClient()` / `scriptGetCaller()`：引擎客户端与调用者 | `src/script.c:scriptGetClient` |
| `scriptInterrupt()`：超时中断脚本 | `src/script.c:scriptInterrupt` |
| `scriptPrepareForRun()`：运行前的准备与检查 | `src/script.c:scriptPrepareForRun` |
| 兼容模式下只检查 `running_stale` | 同上 |
| `scriptResetRun()`：运行后的复位 | `src/script.c:scriptResetRun` |
| `scriptKill()`：SCRIPT KILL 的各种拒绝条件 | `src/script.c:scriptKill` |
| 写过数据的脚本不可 kill | 同上 |
| `scriptVerifyWriteCommandAllow()`：只读脚本的写检查 | `src/script.c:scriptVerifyWriteCommandAllow` |
| `scriptCall()`：执行阶段的七道闸门 | `src/script.c:scriptCall` |
| `scriptRunCtx` 结构体与运行标志 | `src/script.h:SCRIPT_WRITE_DIRTY` |
| Lua 沙箱的四张允许表与拒绝表 | `src/script_lua.c:libraries_allow_list` |
| `luaProtectedTableError()` / `luaSetErrorMetatable()` | `src/script_lua.c:luaProtectedTableError` |
| `luaNewIndexAllowList()`：写全局表的拦截 | `src/script_lua.c:luaNewIndexAllowList` |
| `lua-enable-deprecated-api` 的判断分支 | 同上 |
| `luaSetTableProtectionRecursively()`：只读表保护 | `src/script_lua.c:luaSetTableProtectionRecursively` |
| `luaRegisterRedisAPI()`：`redis.*` 表的注册 | `src/script_lua.c:luaRegisterRedisAPI` |
| `KEYS` / `ARGV` 全局变量的设置 | `src/script_lua.c:luaCallFunction` |
| `engine` 结构体：Functions 的引擎抽象 | `src/functions.h:engine` |
| `LOAD_TIMEOUT_MS` = 500 | `src/functions.c:LOAD_TIMEOUT_MS` |
| `fcallCommandGeneric()`：FCALL 的主流程 | `src/functions.c:fcallCommandGeneric` |
| `functionsCreateWithLibraryCtx()`：建库 | `src/functions.c:functionsCreateWithLibraryCtx` |
| 失败时把旧库 link 回去 | 同上 |
| `functionLoadCommand()`：FUNCTION LOAD | `src/functions.c:functionLoadCommand` |
| `luaRegisterFunction()` | `src/function_lua.c:luaRegisterFunction` |
| `RM_Alloc()` / `RM_TryAlloc()` 等内存接口 | `src/module.c:RM_Alloc` |
| `RedisModuleCommandDispatcher()`：模块命令的统一分发 | `src/module.c:RedisModuleCommandDispatcher` |
| `RM_MallocSize()` / `RM_MallocUsableSize()` | `src/module.c:RM_MallocSize` |
| `RM_MallocSizeString()` / `RM_MallocSizeDict()` | `src/module.c:RM_MallocSizeString` |
| `RM_GetUsedMemoryRatio()` | `src/module.c:RM_GetUsedMemoryRatio` |
| `RM_CreateCommand()`：注册模块命令 | `src/module.c:RM_CreateCommand` |
| `moduleCreateCommandProxy()`：命令代理的构造 | `src/module.c:moduleCreateCommandProxy` |
| 代理命令打上 `CMD_MODULE` 标志 | 同上 |
| `moduleUnregisterCleanup()` | `src/module.c:moduleUnregisterCleanup` |
| `moduleLoad()`：`dlopen` 与 `dlsym("RedisModule_OnLoad")` | `src/module.c:moduleLoad` |
| `moduleOnLoad()`：调用模块的 `RedisModule_OnLoad` | `src/module.c:moduleOnLoad` |
| `RM_CreateKeyMetaClass()`：注册元数据类 | `src/module.c:RM_CreateKeyMetaClass` |
| `RM_SetKeyMeta()`：往 key 上挂元数据 | `src/module.c:RM_SetKeyMeta` |
| `RM_CreateDataType()`：注册模块数据类型 | `src/module.c:RM_CreateDataType` |
| `RM_SubscribeToKeyspaceEvents()` | `src/module.c:RM_SubscribeToKeyspaceEvents` |
| `RedisModuleKeyMetaClassConfig` 结构体 | `src/redismodule.h:RedisModuleKeyMetaClassConfig` |
| `REDISMODULE_META_ALLOW_IGNORE` | `src/redismodule.h:REDISMODULE_META_ALLOW_IGNORE` |
| `RedisModule_Init()`：按名字取函数指针 | `src/redismodule.h:RedisModule_Init` |
| keymeta 框架的设计说明 | `src/keymeta.h` |
| `KEY_META_ID_*` 与掩码定义 | `src/keymeta.h:KEY_META_ID_EXPIRE` |
| `keyMetaClassCreate()`：注册一个类 | `src/keymeta.c:keyMetaClassCreate` |
| `keyMetaClassEncode()`：类名编码 | `src/keymeta.c:keyMetaClassEncode` |
| `keyMetaOnCopy()`：COPY 时的回调 | `src/keymeta.c:keyMetaOnCopy` |
| `keyMetaOnUnlink()`：逻辑删除时的回调 | `src/keymeta.c:keyMetaOnUnlink` |
| `keyMetaOnFree()`：真正释放时的回调 | `src/keymeta.c:keyMetaOnFree` |
| `rdbLoadKeyMetadata()`：加载元数据 | `src/keymeta.c:rdbLoadKeyMetadata` |
| `rdbSaveKeyMetadata()`：保存元数据（含格式说明） | `src/keymeta.c:rdbSaveKeyMetadata` |
| 懒写：只有写了数据的类才计数 | 同上 |
| `keyMetaSetMetadata()`：挂元数据 | `src/keymeta.c:keyMetaSetMetadata` |
| kvobj 元数据的内存布局注释 | `src/object.h:kvobj` |
| `RDB_OPCODE_KEY_META` = 243 | `src/rdb.h:RDB_OPCODE_KEY_META` |
| `RDB_OPCODE_FUNCTION2` = 245 | `src/rdb.h:RDB_OPCODE_FUNCTION2` |
| `rdbResolveKeyType()`：元数据 opcode 在类型字节之前 | `src/rdb.c:rdbResolveKeyType` |
| `rdbSaveFunctions()`：函数库的 RDB 保存 | `src/rdb.c:rdbSaveFunctions` |
| `EVAL` / `EVALSHA` / `FCALL` 等命令在命令表中的定义 | `src/commands.def` |
| `commands.def` 的生成规则 | `src/Makefile:COMMANDS_DEF_FILENAME` |
| `busy-reply-threshold`（别名 `lua-time-limit`），默认 5000 | `src/config.c:static_configs` |
| 共享的 busy 错误回复 | `src/server.c:createSharedObjects` |
| busy 状态下拒绝命令 | `src/server.c:processCommand` |
| `INFO memory` 段 | `src/server.c:genRedisInfoString` |
| unstable 分支的版本号占位符 | `src/version.h:REDIS_VERSION` |
