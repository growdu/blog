---
description: "EVAL 怎么在 Lua 沙箱里跑、SCRIPT LOAD 与 FUNCTION LOAD 差在哪、模块怎么 dlopen 进来并把命令塞进命令表、模块内存怎么算进 used_memory、这棵树新加的 keymeta 元数据类又是什么。"
---

# 15 脚本与模块：Lua、FUNCTION 与 Module API

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 把三种扩展方式拆开讲清楚：EVAL 一次调用的完整路径（`eval.c` / `script.c` / `script_lua.c` 三层分工）、Lua 沙箱的三张允许表和只读保护、脚本的原子性与超时机制（`busy` 状态、`SCRIPT KILL`）、脚本缓存的 SHA1 与 LRU 淘汰、Redis Functions 的引擎抽象与持久化、Module API 的 `dlopen` 加载与命令注册、模块数据类型与内存计量，最后讲这棵树新加的 `keymeta` 元数据框架。 | 2026-12-04 |

> 这一章回答六个问题：
> 1. **Lua 脚本、Redis Functions、Module API 三种扩展方式各适合什么？** 边界在哪？
> 2. **一次 EVAL 调用到底走了哪些函数？** `eval.c`、`script.c`、`script_lua.c` 三份文件怎么分工？
> 3. **Lua 沙箱能干什么、不能干什么？** 哪些命令被禁、哪些全局变量被禁，是靠什么机制拦的？
> 4. **脚本跑太久会怎样？** `busy` 状态是怎么起来的，`SCRIPT KILL` 和 `FUNCTION KILL` 各自能杀什么？
> 5. **模块怎么把自己加载进来、怎么把命令交给 Redis？** 内存怎么算进 `used_memory`？
> 6. **这棵树里的 keymeta 元数据框架是什么？** 模块的元数据存哪儿、怎么持久化？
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
> **版本号为什么是 `255.255.255`**：`src/version.h:1` 是 unstable 分支的占位符，
> 真实发布号在切稳定分支时人工改写。认准 `git describe --tags` 的结果，
> 别拿 `INFO` 里的 `redis_version` 当版本。

## 15.1 三种扩展方式，三种定位

网文里常说「Redis 可以用 Lua 脚本扩展」，这句话在这棵树里只对了一半。
这棵树里能扩展 Redis 的路子有三条，**能力边界、持久化语义、失败代价完全不同**：

| | Lua 脚本（EVAL） | Redis Functions（FCALL） | Module API |
| --- | --- | --- | --- |
| 载体 | 一段 Lua 源码 | 一个「库」，由若干函数组成 | 一个 `.so` 动态库 |
| 怎么装进去 | `EVAL` 现场编译，或 `SCRIPT LOAD` 预编译 | `FUNCTION LOAD` | `MODULE LOAD` / 启动参数 `loadmodule` |
| 生命周期 | 进程内存里的脚本缓存，**重启即失** | **进 RDB、进 AOF**，重启还在 | 进 RDB（模块数据类型）、进 AOF |
| 能不能加新命令 | 不能 | 不能 | **能**（`RedisModule_CreateCommand`） |
| 能不能加新数据类型 | 不能 | 不能 | **能**（`RedisModule_CreateDataType`） |
| 能不能往 key 上挂元数据 | 不能 | 不能 | **能**（`RedisModule_CreateKeyMetaClass`） |
| 沙箱 | 有（Lua 沙箱，见 15.3） | 有（同一套 Lua 沙箱） | **没有** —— 模块就是内核进程里的 C 代码 |
| 出错的代价 | 脚本报错，服务器活着 | 同左 | **可能直接崩掉整个进程** |
| 典型用途 | 原子地做几件事、限流、抢单 | 需要跨重启保留的复杂原子操作 | 新的数据结构、新的存储后端、可观测性探针 |

三条路的源码位置也是分开的：

| 关注点 | 文件 |
| --- | --- |
| EVAL / EVALSHA / SCRIPT 命令的入口 | `src/eval.c` |
| 脚本运行上下文的准备与校验（两种脚本共用） | `src/script.c` |
| Lua 虚拟机、返回类型转换、`redis.*` API | `src/script_lua.c` |
| FUNCTION 命令、库的生命周期 | `src/functions.c` |
| Functions 的 Lua 引擎适配层 | `src/function_lua.c` |
| 模块加载、命令注册、数据类型、内存 API | `src/module.c` |
| 模块 API 的头文件（模块作者看到的那个） | `src/redismodule.h` |
| key 元数据框架 | `src/keymeta.h` / `src/keymeta.c` |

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
这个名字是脚本在 Lua 侧的身份证：

```c
// src/eval.c:99-114
void sha1hex(char *digest, char *script, size_t len) {
    SHA1_CTX ctx;
    unsigned char hash[20];
    char *cset = "0123456789abcdef";
    int j;

    SHA1Init(&ctx);
    SHA1Update(&ctx,(unsigned char*)script,len);
    SHA1Final(hash,&ctx);

    for (j = 0; j < 20; j++) {
        digest[j*2] = cset[((hash[j]&0xF0)>>4)];
        digest[j*2+1] = cset[(hash[j]&0xF)];
    }
    digest[40] = '\0';
}
```

**注意 SHA1 覆盖的是脚本全文。** `luaCreateFunction` 里算的是
`sha1hex(funcname+2, body->ptr, sdslen(body->ptr))`（`src/eval.c:454`），
`sdslen(body->ptr)` 是**整个脚本体**的长度 —— 包括 shebang 那一行。
编译时虽然会跳过 shebang（`src/eval.c:472`），但算 SHA 时不跳。
网文常说「SHA1 是对脚本正文算的」，在这棵树里不准确：
**改 shebang 也会改 SHA。**

函数名的拼装：

```c
// src/eval.c:298-319
static void evalCalcFunctionName(int evalsha, sds script, char *out_funcname) {
    /* We obtain the script SHA1, then check if this function is already
     * defined into the Lua state */
    out_funcname[0] = 'f';
    out_funcname[1] = '_';
    if (!evalsha) {
        /* Hash the code if this is an EVAL call */
        sha1hex(out_funcname+2,script,sdslen(script));
    } else {
        /* We already have the SHA if it is an EVALSHA */
        int j;
        char *sha = script;

        /* Convert to lowercase. We don't use tolower since the function
         * managed to always show up in the profiler output consuming
         * a non trivial amount of time. */
        for (j = 0; j < 40; j++)
            out_funcname[j+2] = (sha[j] >= 'A' && sha[j] <= 'Z') ?
                sha[j]+('a'-'A') : sha[j];
        out_funcname[42] = '\0';
    }
}
```

EVALSHA 传进来的是 40 位 SHA，函数名直接用它（顺便转小写）；
EVAL 传进来的是源码，算 SHA 得到名字。

### 编译与注册

拿到函数名之后，先去 Lua 的 registry 里查：

```c
// src/eval.c:586-610
    /* Push the pcall error handler function on the stack. */
    lua_getglobal(lua, "__redis__err__handler");

    /* Try to lookup the Lua function */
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
        if (luaCreateFunction(c, c->argv[1], evalsha) == NULL) {
            lua_pop(lua,1); /* remove the error handler from the stack. */
            /* The error is sent to the client by luaCreateFunction()
             * itself when it returns NULL. */
            return;
        }
        /* Now the following is guaranteed to return non nil */
        lua_getfield(lua, LUA_REGISTRYINDEX, funcname);
        serverAssert(!lua_isnil(lua,-1));
    }
```

EVALSHA 找不到函数就直接回 `-NOSCRIPT`（`shared.noscripterr`，
`src/server.c:2297`）；EVAL 找不到就现场编译。编译与注册的完整过程：

```c
// src/eval.c:447-504
sds luaCreateFunction(client *c, robj *body, int evalsha) {
    char funcname[43];
    dictEntry *de;
    uint64_t script_flags;

    funcname[0] = 'f';
    funcname[1] = '_';
    sha1hex(funcname+2,body->ptr,sdslen(body->ptr));

    if ((de = dictFind(lctx.lua_scripts,funcname+2)) != NULL) {
        return dictGetKey(de);
    }

    /* Handle shebang header in script code */
    ssize_t shebang_len = 0;
    sds err = NULL;
    if (evalExtractShebangFlags(body->ptr, &script_flags, &shebang_len, &err) == C_ERR) {
        if (c != NULL) {
            addReplyErrorSds(c, err);
        }
        return NULL;
    }

    /* Note that in case of a shebang line we skip it but keep the line feed to conserve the user's line numbers */
    if (luaL_loadbuffer(lctx.lua,(char*)body->ptr + shebang_len,sdslen(body->ptr) - shebang_len,"@user_script")) {
        if (c != NULL) {
            addReplyErrorFormat(c,
                "Error compiling script (new function): %s",
                lua_tostring(lctx.lua,-1));
        }
        lua_pop(lctx.lua,1);
        luaGC(lctx.lua, &gc_count);
        return NULL;
    }

    serverAssert(lua_isfunction(lctx.lua, -1));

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

    /* Perform GC after creating the script and adding it to the LRU list,
     * as script may be evicted during addition. */
    luaGC(lctx.lua, &gc_count);

    return sha;
}
```

三件事在这里完成：**编译**（`luaL_loadbuffer`）、**注册进 Lua registry**
（`lua_setfield`）、**登记进 Redis 自己的字典**（`dictAdd(lctx.lua_scripts, sha, l)`）。
注释里那句「保存 SHA1 → 原始脚本的映射，好让复制和 AOF 把 EVALSHA 还原成 EVAL」
是关键设计：脚本缓存本身不是持久化对象，但**原始脚本体**要留着，
否则副本和 AOF 里没法重放。

### shebang 与脚本标志

`evalExtractShebangFlags` 解析脚本第一行的 `#!` 头：

```c
// src/eval.c:326-400
int evalExtractShebangFlags(sds body, uint64_t *out_flags, ssize_t *out_shebang_len, sds *err) {
    ssize_t shebang_len = 0;
    uint64_t script_flags = SCRIPT_FLAG_EVAL_COMPAT_MODE;
    if (!strncmp(body, "#!", 2)) {
        int numparts,j;
        char *shebang_end = strchr(body, '\n');
        if (shebang_end == NULL) {
            if (err)
                *err = sdsnew("Invalid script shebang");
            return C_ERR;
        }
        shebang_len = shebang_end - body;
        sds shebang = sdsnewlen(body, shebang_len);
        sds *parts = sdssplitargs(shebang, &numparts);
        sdsfree(shebang);
        if (!parts || numparts == 0) {
            if (err)
                *err = sdsnew("Invalid engine in script shebang");
            sdsfreesplitres(parts, numparts);
            return C_ERR;
        }
        /* sdssplitargs decodes escapes in quoted arguments. Reject CR/LF in
         * every token before any of them can be included in an error reply. */
        for (j = 0; j < numparts; j++) {
            if (memchr(parts[j], '\r', sdslen(parts[j])) ||
                memchr(parts[j], '\n', sdslen(parts[j]))) {
                if (err)
                    *err = sdsnew("Invalid symbols in script shebang");
                sdsfreesplitres(parts, numparts);
                return C_ERR;
            }
        }
        /* Verify lua interpreter was specified */
        if (strcmp(parts[0], "#!lua")) {
            if (err)
                *err = sdscatfmt(sdsempty(), "Unexpected engine in script shebang: %s", parts[0]);
            sdsfreesplitres(parts, numparts);
            return C_ERR;
        }
        script_flags &= ~SCRIPT_FLAG_EVAL_COMPAT_MODE;
        for (j = 1; j < numparts; j++) {
            if (!strncmp(parts[j], "flags=", 6)) {
                sdsrange(parts[j], 6, -1);
                int numflags, jj;
                sds *flags = sdssplitlen(parts[j], sdslen(parts[j]), ",", 1, &numflags);
                for (jj = 0; jj < numflags; jj++) {
                    scriptFlag *sf;
                    for (sf = scripts_flags_def; sf->flag; sf++) {
                        if (!strcmp(flags[jj], sf->str)) break;
                    }
                    if (!sf->flag) {
                        if (err)
                            *err = sdscatfmt(sdsempty(), "Unexpected flag in script shebang: %s", flags[jj]);
                        sdsfreesplitres(flags, numflags);
                            sdsfreesplitres(parts, numparts);
                        return C_ERR;
                    }
                    script_flags |= sf->flag;
                }
                sdsfreesplitres(flags, numflags);
            } else {
                /* We only support function flags options for lua scripts */
                if (err)
                    *err = sdscatfmt(sdsempty(), "Unknown lua shebang option: %s", parts[j]);
                sdsfreesplitres(parts, numparts);
                return C_ERR;
            }
        }
        sdsfreesplitres(parts, numparts);
    }
    if (out_shebang_len)
        *out_shebang_len = shebang_len;
    *out_flags = script_flags;
    return C_OK;
}
```

可用的 flag 名字定义在 `src/script.c:23-30`：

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

**没写 shebang 的脚本会带上 `SCRIPT_FLAG_EVAL_COMPAT_MODE`** —— 这是向后兼容模式，
行为跟老版本 Redis 的 EVAL 完全一致（见 15.4）。这棵树里的 flag 位定义：

```c
// src/script.h:61-67
/* Scripts flags */
#define SCRIPT_FLAG_NO_WRITES        (1ULL<<0)
#define SCRIPT_FLAG_ALLOW_OOM        (1ULL<<1)
#define SCRIPT_FLAG_ALLOW_STALE      (1ULL<<2)
#define SCRIPT_FLAG_NO_CLUSTER       (1ULL<<3)
#define SCRIPT_FLAG_EVAL_COMPAT_MODE (1ULL<<4) /* EVAL Script backwards compatible behavior, no shebang provided */
#define SCRIPT_FLAG_ALLOW_CROSS_SLOT (1ULL<<5)
```

### 脚本标志会改写命令标志

这是个容易被忽略但影响很大的机制：`EVAL` 命令在命令表里的标志是**静态**的
（`src/commands.def:13667`），但脚本自己声明的 flag 会在**运行时**叠加上去。
`evalGetCommandFlags` 负责这件事：

```c
// src/eval.c:404-425
uint64_t evalGetCommandFlags(client *c, uint64_t cmd_flags) {
    char funcname[43];
    int evalsha = c->cmd->proc == evalShaCommand || c->cmd->proc == evalShaRoCommand;
    if (evalsha && sdslen(c->argv[1]->ptr) != 40)
        return cmd_flags;
    uint64_t script_flags;
    evalCalcFunctionName(evalsha, c->argv[1]->ptr, funcname);
    char *lua_cur_script = funcname + 2;
    c->cur_script = dictFind(lctx.lua_scripts, lua_cur_script);
    if (!c->cur_script) {
        if (evalsha)
            return cmd_flags;
        if (evalExtractShebangFlags(c->argv[1]->ptr, &script_flags, NULL, NULL) == C_ERR)
            return cmd_flags;
    } else {
        luaScript *l = dictGetVal(c->cur_script);
        script_flags = l->flags;
    }
    if (script_flags & SCRIPT_FLAG_EVAL_COMPAT_MODE)
        return cmd_flags;
    return scriptFlagsToCmdFlags(cmd_flags, script_flags);
}
```

映射规则：

```c
// src/script.c:156-173
uint64_t scriptFlagsToCmdFlags(uint64_t cmd_flags, uint64_t script_flags) {
    /* If the script declared flags, clear the ones from the command and use the ones it declared.*/
    cmd_flags &= ~(CMD_STALE | CMD_DENYOOM | CMD_WRITE);

    /* NO_WRITES implies ALLOW_OOM */
    if (!(script_flags & (SCRIPT_FLAG_ALLOW_OOM | SCRIPT_FLAG_NO_WRITES)))
        cmd_flags |= CMD_DENYOOM;
    if (!(script_flags & SCRIPT_FLAG_NO_WRITES))
        cmd_flags |= CMD_WRITE;
    if (script_flags & SCRIPT_FLAG_ALLOW_STALE)
        cmd_flags |= CMD_STALE;

    /* In addition the MAY_REPLICATE flag is set for these commands, but
     * if we have flags we know if it's gonna do any writes or not. */
    cmd_flags &= ~CMD_MAY_REPLICATE;

    return cmd_flags;
}
```

三个要点：

- 声明了 `no-writes` 的脚本**在命令层面就不带 `CMD_WRITE`** —— 集群路由、
  副本只读检查、持久化统计都会按只读命令对待；
- 没声明 `allow-oom` 且没声明 `no-writes` 的脚本会带上 `CMD_DENYOOM`，
  在 OOM 时被拒；
- `CMD_MAY_REPLICATE` 被清掉了 —— 因为脚本自己声明了写不写，比「可能复制」更精确。

## 15.3 Lua 沙箱：三张允许表加只读保护

沙箱的思路是**白名单**：默认全部禁止，只明确放行一部分。

### 四张表

```c
// src/script_lua.c:31-119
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

/* Redis Lua API globals */
static char *redis_api_allow_list[] = {
    "redis",
    "__redis__err__handler", /* error handler for eval, currently located on globals.
                                Should move to registry. */
    NULL,
};

/* Lua builtins */
static char *lua_builtins_allow_list[] = {
    "xpcall",
    "tostring",
    "setmetatable",
    "next",
    "assert",
    "tonumber",
    "rawequal",
    "collectgarbage",
    "getmetatable",
    "rawset",
    "pcall",
    "coroutine",
    "type",
    "_G",
    "select",
    "unpack",
    "gcinfo",
    "pairs",
    "rawget",
    "loadstring",
    "ipairs",
    "_VERSION",
    "load",
    "error",
    NULL,
};

/* Lua builtins which are deprecated for sandboxing concerns */
static char *lua_builtins_deprecated[] = {
    "newproxy",
    "setfenv",
    "getfenv",
    NULL,
};

/* Lua builtins which are allowed on initialization but will be removed right after */
static char *lua_builtins_removed_after_initialization_allow_list[] = {
    "debug", /* debug will be set to nil after the error handler will be created */
    NULL,
};

/* Those allow lists was created from the globals that was
 * available to the user when the allow lists was first introduce.
 * Because we do not want to break backward compatibility we keep
 * all the globals. The allow lists will prevent us from accidentally
 * creating unwanted globals in the future.
 *
 * Also notice that the allow list is only checked on start time,
 * after that the global table is locked so not need to check anything.*/
static char **allow_lists[] = {
    libraries_allow_list,
    redis_api_allow_list,
    lua_builtins_allow_list,
    lua_builtins_removed_after_initialization_allow_list,
    NULL,
};

/* Deny list contains elements which we know we do not want to add to globals
 * and there is no need to print a warning message form them. We will print a
 * log message only if an element was added to the globals and the element is
 * not on the allow list nor on the back list. */
static char *deny_list[] = {
    "dofile",
    "loadfile",
    "print",
    NULL,
};
```

四个允许表分别是：Lua 标准库、Redis API 表、Lua 内建函数、
「初始化时允许但立刻删除」的 `debug`。**`debug` 只在启动阶段存在** ——
`scriptingInit` 用它构造错误处理器（`src/eval.c:216-240`），
构造完就把全局的 `debug` 置 nil。所以脚本里 `debug` 是 nil。

`deny_list` 是「明知道危险、且不需要额外警告」的那几个：`dofile`、`loadfile`、`print`。
往全局表写一个既不在允许表也不在 deny 表的名字，会打一条 WARNING 日志。

**废弃 API 有专门的开关。** `newproxy`、`setfenv`、`getfenv` 三个从
`lua_builtins_deprecated` 走另一条路 —— 只有 `lua-enable-deprecated-api` 打开才放行：

```c
// src/script_lua.c:1310-1323
    int allowed = (*allow_l != NULL);
    /* If not explicitly allowed, check if it's a deprecated function. If so,
     * allow it only if 'lua_enable_deprecated_api' config is enabled. */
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

这个配置在 `src/config.c:4250` 定义，**默认关闭，且不可运行时修改**：

```c
// src/config.c:4250-4250
    createBoolConfig("lua-enable-deprecated-api", NULL, IMMUTABLE_CONFIG | HIDDEN_CONFIG, server.lua_enable_deprecated_api, 0, NULL, NULL),
```

`IMMUTABLE_CONFIG` 意味着只能改配置文件、不能 `CONFIG SET`；
`HIDDEN_CONFIG` 意味着 `CONFIG GET` 也看不到它。

### 写全局表时的拦截

拦截点是一个 `__newindex` 元方法：

```c
// src/script_lua.c:1282-1353
static int luaNewIndexAllowList(lua_State *lua) {
    int argc = lua_gettop(lua);
    if (argc != 3) {
        serverLog(LL_WARNING, "malicious code trying to call luaNewIndexAllowList with wrong arguments");
        luaL_error(lua, "Wrong number of arguments to luaNewIndexAllowList");
    }
    if (!lua_istable(lua, -3)) {
        luaL_error(lua, "first argument to luaNewIndexAllowList must be a table");
    }
    if (!lua_isstring(lua, -2) && !lua_isnumber(lua, -2)) {
        luaL_error(lua, "Second argument to luaNewIndexAllowList must be a string or number");
    }
    const char *variable_name = lua_tostring(lua, -2);
    /* check if the key is in our allow list */

    char ***allow_l = allow_lists;
    for (; *allow_l ; ++allow_l){
        char **c = *allow_l;
        for (; *c ; ++c) {
            if (strcmp(*c, variable_name) == 0) {
                break;
            }
        }
        if (*c) {
            break;
        }
    }

    int allowed = (*allow_l != NULL);
    /* If not explicitly allowed, check if it's a deprecated function. If so,
     * allow it only if 'lua_enable_deprecated_api' config is enabled. */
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
}

/* Set a metatable with '__newindex' function that verify that
 * the new index appears on our globals while list.
 *
 * The metatable is set on the table which located on the top
 * of the stack.
 */
void luaSetAllowListProtection(lua_State *lua) {
    lua_newtable(lua); /* push metatable */
    lua_pushcfunction(lua, luaNewIndexAllowList); /* push get error handler */
    lua_setfield(lua, -2, "__newindex");
    lua_setmetatable(lua, -2);
}
```

**注意这里的语义：不在允许表里的名字，赋值时不会报错，也不会真的写进去**
（`lua_rawset` 只在 allowed 分支里调用），只会打一条日志。
换句话说，`x = 1` 在脚本里能跑，`x` 的值是 nil，不会污染全局表。

### 读全局表时的拦截

写入被拦住了，读取也有对应的机制 —— `luaSetErrorMetatable` 给全局表挂了一个
`__index` 元方法，访问不存在的变量时直接抛错：

```c
// src/script_lua.c:1254-1280
static int luaProtectedTableError(lua_State *lua) {
    int argc = lua_gettop(lua);
    if (argc != 2) {
        serverLog(LL_WARNING, "malicious code trying to call luaProtectedTableError with wrong arguments");
        luaL_error(lua, "Wrong number of arguments to luaProtectedTableError");
    }
    if (!lua_isstring(lua, -1) && !lua_isnumber(lua, -1)) {
        luaL_error(lua, "Second argument to luaProtectedTableError must be a string or number");
    }
    const char *variable_name = lua_tostring(lua, -1);
    luaL_error(lua, "Script attempted to access nonexistent global variable '%s'", variable_name);
    return 0;
}

/* Set a special metatable on the table on the top of the stack.
 * The metatable will raise an error if the user tries to fetch
 * an un-existing value.
 *
 * The function assumes the Lua stack have a least enough
 * space to push 2 element, its up to the caller to verify
 * this before calling this function. */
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
// src/script_lua.c:1358-1383
void luaSetTableProtectionRecursively(lua_State *lua) {
    /* This protect us from a loop in case we already visited the table
     * For example, globals has '_G' key which is pointing back to globals. */
    if (lua_isreadonlytable(lua, -1)) {
        return;
    }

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

    /* protect the metatable if exists */
    if (lua_getmetatable(lua, -1)) {
        luaSetTableProtectionRecursively(lua);
        lua_pop(lua, 1); /* pop the metatable */
    }
}
```

`scriptingInit` 在最后把这一整套保护装上（`src/eval.c:245-255`）。

### `redis.*` 表里有什么

沙箱里唯一能操作 Redis 的入口是全局的 `redis` 表：

```c
// src/script_lua.c:1449-1539
void luaRegisterRedisAPI(lua_State* lua) {
    lua_pushvalue(lua, LUA_GLOBALSINDEX);
    luaSetAllowListProtection(lua);
    lua_pop(lua, 1);

    luaLoadLibraries(lua);

    lua_pushcfunction(lua,luaRedisPcall);
    lua_setglobal(lua, "pcall");

    /* Register the redis commands table and fields */
    lua_newtable(lua);

    /* redis.call */
    lua_pushstring(lua,"call");
    lua_pushcfunction(lua,luaRedisCallCommand);
    lua_settable(lua,-3);

    /* redis.pcall */
    lua_pushstring(lua,"pcall");
    lua_pushcfunction(lua,luaRedisPCallCommand);
    lua_settable(lua,-3);

    luaRegisterLogFunction(lua);

    luaRegisterVersion(lua);

    /* redis.setresp */
    lua_pushstring(lua,"setresp");
    lua_pushcfunction(lua,luaSetResp);
    lua_settable(lua,-3);

    /* redis.sha1hex */
    lua_pushstring(lua, "sha1hex");
    lua_pushcfunction(lua, luaRedisSha1hexCommand);
    lua_settable(lua, -3);

    /* redis.error_reply and redis.status_reply */
    lua_pushstring(lua, "error_reply");
    lua_pushcfunction(lua, luaRedisErrorReplyCommand);
    lua_settable(lua, -3);
    lua_pushstring(lua, "status_reply");
    lua_pushcfunction(lua, luaRedisStatusReplyCommand);
    lua_settable(lua, -3);

    /* redis.set_repl and associated flags. */
    lua_pushstring(lua,"set_repl");
    lua_pushcfunction(lua,luaRedisSetReplCommand);
    lua_settable(lua,-3);

    lua_pushstring(lua,"REPL_NONE");
    lua_pushnumber(lua,PROPAGATE_NONE);
    lua_settable(lua,-3);

    lua_pushstring(lua,"REPL_AOF");
    lua_pushnumber(lua,PROPAGATE_AOF);
    lua_settable(lua,-3);

    lua_pushstring(lua,"REPL_SLAVE");
    lua_pushnumber(lua,PROPAGATE_REPL);
    lua_settable(lua,-3);

    lua_pushstring(lua,"REPL_REPLICA");
    lua_pushnumber(lua,PROPAGATE_REPL);
    lua_settable(lua,-3);

    lua_pushstring(lua,"REPL_ALL");
    lua_pushnumber(lua,PROPAGATE_AOF|PROPAGATE_REPL);
    lua_settable(lua,-3);

    /* redis.acl_check_cmd */
    lua_pushstring(lua,"acl_check_cmd");
    lua_pushcfunction(lua,luaRedisAclCheckCmdPermissionsCommand);
    lua_settable(lua,-3);

    /* Finally set the table as 'redis' global var. */
    lua_setglobal(lua,REDIS_API_NAME);

    /* Replace math.random and math.randomseed with our implementations. */
    lua_getglobal(lua,"math");

    lua_pushstring(lua,"random");
    lua_pushcfunction(lua,redis_math_random);
    lua_settable(lua,-3);

    lua_pushstring(lua,"randomseed");
    lua_pushcfunction(lua,redis_math_randomseed);
    lua_settable(lua,-3);

    lua_setglobal(lua,"math");
}
```

盘一下：`call`、`pcall`、`log.*`、`REDIS_VERSION_NUM`、`setresp`、`sha1hex`、
`error_reply`、`status_reply`、`set_repl` + 五个 `REPL_*` 常量、
`acl_check_cmd`。另外 `math.random` 和 `math.randomseed` 被**换成了 Redis 自己的实现**
（`src/script_lua.c:1563`），保证脚本的随机数可复现。

调试用的三个（`breakpoint`、`debug`、`replicate_commands`）不在这里 ——
它们在 `scriptingInit` 里注册（`src/eval.c:196-214`），而且是 `CLIENT_LUA_DEBUG`
标记的客户端专用（`src/eval.c:648`）。

### 被禁掉的命令

命令层面的禁令靠 `CMD_NOSCRIPT` 标志。`scriptCall` 里会检查：

```c
// src/script.c:641-645
    /* There are commands that are not allowed inside scripts. */
    if (!server.script_disable_deny_script && (cmd->flags & CMD_NOSCRIPT)) {
        *err = sdsnew("This Redis command is not allowed from script");
        goto error;
    }
```

`server.script_disable_deny_script` 这个开关默认是 0（`src/eval.c:174`）。
`EVAL`、`EVALSHA`、`FCALL` 这几个命令自己都带 `CMD_NOSCRIPT`
（`src/commands.def:13667`、`src/commands.def:13671`）—— **脚本里不能再调脚本**。

另外还有两类隐式禁令：

- **阻塞命令**：Lua 客户端创建时就被打上 `CLIENT_DENY_BLOCKING`
  （`src/eval.c:242`），所以 `BLPOP` 之类在脚本里用不了；
- **不允许的全局变量**：`KEYS` 和 `ARGV` 是脚本调用时临时设置的全局变量
  （`src/script_lua.c:1680-1692`），脚本不能自己改。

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
（`src/script.c:112-120`）。

### 准备阶段：五道前置检查

`scriptPrepareForRun` 在脚本真正跑之前先做一轮服务器状态检查：

```c
// src/script.c:176-301
int scriptPrepareForRun(scriptRunCtx *run_ctx, client *engine_client, client *caller, const char *funcname, uint64_t script_flags, int ro) {
    serverAssert(!curr_run_ctx);
    int client_allow_oom = !!(caller->flags & CLIENT_ALLOW_OOM);

    int running_stale = server.masterhost &&
            server.repl_state != REPL_STATE_CONNECTED &&
            server.repl_serve_stale_data == 0;
    int obey_client = mustObeyClient(caller);

    if (!(script_flags & SCRIPT_FLAG_EVAL_COMPAT_MODE)) {
        if ((script_flags & SCRIPT_FLAG_NO_CLUSTER) && server.cluster_enabled) {
            addReplyError(caller, "Can not run script on cluster, 'no-cluster' flag is set.");
            return C_ERR;
        }

        /* Can't run script with 'non-cluster' flag as above when cluster is enabled. */
        if (script_flags & SCRIPT_FLAG_NO_CLUSTER) {
            server.stat_cluster_incompatible_ops++;
        }

        if (running_stale && !(script_flags & SCRIPT_FLAG_ALLOW_STALE)) {
            addReplyError(caller, "-MASTERDOWN Link with MASTER is down, "
                             "replica-serve-stale-data is set to 'no' "
                             "and 'allow-stale' flag is not set on the script.");
            return C_ERR;
        }

        if (!(script_flags & SCRIPT_FLAG_NO_WRITES)) {
            /* Script may perform writes we need to verify:
             * 1. we are not a readonly replica
             * 2. no disk error detected
             * 3. command is not `fcall_ro`/`eval[sha]_ro` */
            if (server.masterhost && server.repl_slave_ro && !obey_client) {
                addReplyError(caller, "-READONLY Can not run script with write flag on readonly replica");
                return C_ERR;
            }

            /* Deny writes if we're unable to persist. */
            int deny_write_type = writeCommandsDeniedByDiskError();
            if (deny_write_type != DISK_ERROR_TYPE_NONE && !obey_client) {
                if (deny_write_type == DISK_ERROR_TYPE_RDB)
                    addReplyError(caller, "-MISCONF Redis is configured to save RDB snapshots, "
                                     "but it's currently unable to persist to disk. "
                                     "Writable scripts are blocked. Use 'no-writes' flag for read only scripts.");
                else
                    addReplyErrorFormat(caller, "-MISCONF Redis is configured to persist data to AOF, "
                                           "but it's currently unable to persist to disk. "
                                           "Writable scripts are blocked. Use 'no-writes' flag for read only scripts. "
                                           "AOF error: %s", strerror(server.aof_last_write_errno));
                return C_ERR;
            }

            if (ro) {
                addReplyError(caller, "Can not execute a script with write flag using *_ro command.");
                return C_ERR;
            }

            /* Don't accept write commands if there are not enough good slaves and
             * user configured the min-slaves-to-write option. */
            if (!checkGoodReplicasStatus()) {
                addReplyErrorObject(caller, shared.noreplicaserr);
                return C_ERR;
            }
        }

        /* Check OOM state. the no-writes flag imply allow-oom. we tested it
         * after the no-write error, so no need to mention it in the error reply. */
        if (!client_allow_oom && server.pre_command_oom_state && server.maxmemory &&
            !(script_flags & (SCRIPT_FLAG_ALLOW_OOM|SCRIPT_FLAG_NO_WRITES)))
        {
            addReplyError(caller, "-OOM allow-oom flag is not set on the script, "
                                  "can not run it when used memory > 'maxmemory'");
            return C_ERR;
        }

    } else {
        /* Special handling for backwards compatibility (no shebang eval[sha]) mode */
        if (running_stale) {
            addReplyErrorObject(caller, shared.masterdownerr);
            return C_ERR;
        }
    }

    run_ctx->c = engine_client;
    run_ctx->original_client = caller;
    run_ctx->funcname = funcname;
    run_ctx->slot = caller->slot;
    run_ctx->cluster_compatibility_check_slot = caller->cluster_compatibility_check_slot;

    client *script_client = run_ctx->c;
    client *curr_client = run_ctx->original_client;

    /* Select the right DB in the context of the Lua client */
    selectDb(script_client, curr_client->db->id);
    script_client->resp = 2; /* Default is RESP2, scripts can change it. */

    /* If we are in MULTI context, flag Lua client as CLIENT_MULTI. */
    if (curr_client->flags & CLIENT_MULTI) {
        script_client->flags |= CLIENT_MULTI;
    }

    run_ctx->start_time = getMonotonicUs();

    run_ctx->flags = 0;
    run_ctx->repl_flags = PROPAGATE_AOF | PROPAGATE_REPL;

    if (ro || (!(script_flags & SCRIPT_FLAG_EVAL_COMPAT_MODE) && (script_flags & SCRIPT_FLAG_NO_WRITES))) {
        /* On fcall_ro or on functions that do not have the 'write'
         * flag, we will not allow write commands. */
        run_ctx->flags |= SCRIPT_READ_ONLY;
    }
    if (client_allow_oom || (!(script_flags & SCRIPT_FLAG_EVAL_COMPAT_MODE) && (script_flags & SCRIPT_FLAG_ALLOW_OOM))) {
        /* Note: we don't need to test the no-writes flag here and set this run_ctx flag,
         * since only write commands can are deny-oom. */
        run_ctx->flags |= SCRIPT_ALLOW_OOM;
    }

    if ((script_flags & SCRIPT_FLAG_EVAL_COMPAT_MODE) || (script_flags & SCRIPT_FLAG_ALLOW_CROSS_SLOT)) {
        run_ctx->flags |= SCRIPT_ALLOW_CROSS_SLOT;
    }

    /* set the curr_run_ctx so we can use it to kill the script if needed */
    curr_run_ctx = run_ctx;

    return C_OK;
}
```

**注意 `EVAL_COMPAT_MODE` 走的是另一个分支。** 没写 shebang 的脚本只检查
`running_stale` 一项，其余检查全部跳过 —— 老版本 Redis 的行为就是这么宽松。
这棵树**新写脚本强烈建议加 shebang**：加了 `#!lua flags=no-writes` 之后，
副本只读、磁盘错误、OOM、最小副本数这些检查才真正生效。

### 执行阶段：七道闸门

脚本里每调一次 `redis.call`，都会走一遍 `scriptCall`：

```c
// src/script.c:622-693
void scriptCall(scriptRunCtx *run_ctx, sds *err) {
    client *c = run_ctx->c;

    /* Setup our fake client for command execution. The script client can never
     * hold Pub/Sub subscriptions (SUBSCRIBE family is CMD_NOSCRIPT), so this
     * direct identity assignment needs no provenance stamping — assert the
     * invariant that keeps the flat-lazy owner model sound. */
    serverAssert(clientTotalPubSubSubscriptionCount(c) == 0);
    c->user = run_ctx->original_client->user;

    /* Process module hooks */
    moduleCallCommandFilters(c);

    struct redisCommand *cmd = lookupCommand(c->argv, c->argc);
    c->cmd = c->lastcmd = c->realcmd = cmd;
    if (scriptVerifyCommandArity(cmd, c->argc, err) != C_OK) {
        goto error;
    }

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
    }

    if (cmd->flags & CMD_WRITE) {
        /* signify that we already change the data in this execution */
        run_ctx->flags |= SCRIPT_WRITE_DIRTY;
    }

    if (scriptVerifyClusterState(run_ctx, c, run_ctx->original_client, err) != C_OK) {
        goto error;
    }

    scriptCheckClusterCompatibility(run_ctx, c);

    int call_flags = CMD_CALL_NONE;
    if (run_ctx->repl_flags & PROPAGATE_AOF) {
        call_flags |= CMD_CALL_PROPAGATE_AOF;
    }
    if (run_ctx->repl_flags & PROPAGATE_REPL) {
        call_flags |= CMD_CALL_PROPAGATE_REPL;
    }
    call(c, call_flags);
    serverAssert((c->flags & CLIENT_BLOCKED) == 0);

    if (server.fire_keyed_jobs_between_subcommands)
        firePerKeyJobsBetweenSubcommands();

    clusterSlotStatsInvalidateSlotIfApplicable(run_ctx);
    return;

error:
    afterErrorReply(c, *err, sdslen(*err), 0);
    incrCommandStatsOnError(cmd, ERROR_COMMAND_REJECTED);
}
```

七道闸门依次是：**参数个数**、`CMD_NOSCRIPT`、**stale 数据**、**ACL**、
**写命令许可**、**OOM**、**集群状态**。

其中「写命令许可」有个重要规则：**一旦脚本已经写过东西（`SCRIPT_WRITE_DIRTY`），
后续的写命令就不再因为服务器状态被拒** —— 因为已经改了一半，不能中途失败：

```c
// src/script.c:404-425
static int scriptVerifyWriteCommandAllow(scriptRunCtx *run_ctx, char **err) {

    /* A write command, on an RO command or an RO script is rejected ASAP.
     * Note: For scripts, we consider may-replicate commands as write commands.
     * This also makes it possible to allow read-only scripts to be run during
     * CLIENT PAUSE WRITE. */
    if (run_ctx->flags & SCRIPT_READ_ONLY &&
        (run_ctx->c->cmd->flags & (CMD_WRITE|CMD_MAY_REPLICATE)))
    {
        *err = sdsnew("Write commands are not allowed from read-only scripts.");
        return C_ERR;
    }

    /* The other checks below are on the server state and are only relevant for
     *  write commands, return if this is not a write command. */
    if (!(run_ctx->c->cmd->flags & CMD_WRITE))
        return C_OK;

    /* If the script already made a modification to the dataset, we can't
     * fail it on unpredictable error state. */
    if ((run_ctx->flags & SCRIPT_WRITE_DIRTY))
        return C_OK;
```

### 超时：`busy` 状态怎么起来

超时的判据是 `server.busy_reply_threshold`：

```c
// src/config.c:4377-4377
    createLongLongConfig("busy-reply-threshold", "lua-time-limit", MODIFIABLE_CONFIG, 0, LONG_MAX, server.busy_reply_threshold, 5000, INTEGER_CONFIG, NULL, NULL),/* milliseconds */
```

**`lua-time-limit` 是 `busy-reply-threshold` 的旧名字**（第二个参数是别名），
默认 5000 毫秒。网文里只提 `lua-time-limit`，这棵树里新名字是前者。

超时检测挂在 Lua 的计数钩子上（`src/script_lua.c:1669`），
每 10 万条指令查一次时间：

```c
// src/script.c:125-154
int scriptInterrupt(scriptRunCtx *run_ctx) {
    if (run_ctx->flags & SCRIPT_TIMEDOUT) {
        /* script already timedout
           we just need to process some events and return */
        processEventsWhileBlocked();
        return (run_ctx->flags & SCRIPT_KILLED) ? SCRIPT_KILL : SCRIPT_CONTINUE;
    }

    long long elapsed = elapsedMs(run_ctx->start_time);
    if (elapsed < server.busy_reply_threshold) {
        return SCRIPT_CONTINUE;
    }

    serverLog(LL_WARNING,
            "Slow script detected: still in execution after %lld milliseconds. "
                    "You can try killing the script using the %s command. Script name is: %s.",
            elapsed, (run_ctx->flags & SCRIPT_EVAL_MODE) ? "SCRIPT KILL" : "FUNCTION KILL", run_ctx->funcname);

    enterScriptTimedoutMode(run_ctx);
    /* Once the script timeouts we reenter the event loop to permit others
     * some commands execution. For this reason
     * we need to mask the client executing the script from the event loop.
     * If we don't do that the client may disconnect and could no longer be
     * here when the EVAL command will return. */
    protectClient(run_ctx->original_client);

    processEventsWhileBlocked();

    return (run_ctx->flags & SCRIPT_KILLED) ? SCRIPT_KILL : SCRIPT_CONTINUE;
}
```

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

四种 `-BUSY` 消息（`src/server.c:2297-2303`）：

| 场景 | 错误消息 |
| --- | --- |
| EVAL 脚本超时 | `-BUSY Redis is busy running a script. You can only call SCRIPT KILL or SHUTDOWN NOSAVE.` |
| FUNCTION 超时 | `-BUSY Redis is busy running a script. You can only call FUNCTION KILL or SHUTDOWN NOSAVE.` |
| 模块 `RM_Yield` 中 | `-BUSY Redis is busy running a module command.` |

**注意前两条的措辞是反的**：`scriptIsEval()` 为真时提示 `SCRIPT KILL`，
为假（FUNCTION）时提示 `FUNCTION KILL` —— 源码里 `shared.slowevalerr` 用的是
「SCRIPT KILL」，`shared.slowscripterr` 用的是「FUNCTION KILL」，变量名和消息内容
是交叉的。读源码时别被变量名带偏。

### 杀掉脚本

```c
// src/script.c:345-375
void scriptKill(client *c, int is_eval) {
    if (!curr_run_ctx) {
        addReplyError(c, "-NOTBUSY No scripts in execution right now.");
        return;
    }
    if (mustObeyClient(curr_run_ctx->original_client)) {
        addReplyError(c,
                "-UNKILLABLE The busy script was sent by a master instance in the context of replication and cannot be killed.");
        return;
    }
    if (curr_run_ctx->flags & SCRIPT_WRITE_DIRTY) {
        addReplyError(c,
                "-UNKILLABLE Sorry the script already executed write "
                        "commands against the dataset. You can either wait the "
                        "script termination or kill the server in a hard way "
                        "using the SHUTDOWN NOSAVE command.");
        return;
    }
    if (is_eval && !(curr_run_ctx->flags & SCRIPT_EVAL_MODE)) {
        /* Kill a function with 'SCRIPT KILL' is not allow */
        addReplyErrorObject(c, shared.slowscripterr);
        return;
    }
    if (!is_eval && (curr_run_ctx->flags & SCRIPT_EVAL_MODE)) {
        /* Kill an eval with 'FUNCTION KILL' is not allow */
        addReplyErrorObject(c, shared.slowevalerr);
        return;
    }
    curr_run_ctx->flags |= SCRIPT_KILLED;
    addReply(c, shared.ok);
}
```

四条限制：

1. 没有脚本在跑 → `-NOTBUSY`；
2. 脚本来自主节点的复制 → `-UNKILLABLE`（不能杀复制来的脚本）；
3. **脚本已经写过数据** → `-UNKILLABLE`（杀了会留下半截状态）；
4. `SCRIPT KILL` 只能杀 EVAL，`FUNCTION KILL` 只能杀 Function。

第 3 条是重点：**只读脚本随便杀，写脚本一旦动过数据就杀不了**。

### 复位

```c
// src/script.c:304-327
void scriptResetRun(scriptRunCtx *run_ctx) {
    serverAssert(curr_run_ctx);

    /* After the script done, remove the MULTI state. */
    run_ctx->c->flags &= ~CLIENT_MULTI;

    /* HIMPORT fieldsets are scoped to a single script invocation. */
    himportFieldsetsFree(run_ctx->c);

    if (scriptIsTimedout()) {
        exitScriptTimedoutMode(run_ctx);
        /* Restore the client that was protected when the script timeout
         * was detected. */
        unprotectClient(run_ctx->original_client);
    }

    run_ctx->slot = -1;
    run_ctx->cluster_compatibility_check_slot = -2;

    preventCommandPropagation(run_ctx->original_client);

    /*  unset curr_run_ctx so we will know there is no running script */
    curr_run_ctx = NULL;
}
```

## 15.5 脚本缓存：SHA1、字典与 LRU 淘汰

### 缓存结构

脚本缓存就是 `lctx.lua_scripts` 这一个字典：SHA1 → `luaScript`。
`luaScript` 里有三样东西：原始脚本体 `body`、解析出来的 `flags`、
以及 LRU 链表节点 `node`。

`SCRIPT LOAD` 走的是 `luaCreateFunction(c, c->argv[2], 1)`（`src/eval.c:731`），
第二个参数 `evalsha = 1`。**这个参数同时决定了两件事**：
不再现场走 `evalExtractShebangFlags`（因为 body 已经是编译好的？不，是因为
`luaCreateFunction` 内部自己会解析 shebang）—— 准确说，
`evalsha` 参数在 `luaCreateFunction` 里只用来传给 `luaScriptsLRUAdd`。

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

**上限是 500 个**（`LRU_LIST_LENGTH`）。淘汰时调 `luaDeleteFunction`，
同时 `server.stat_evictedscripts++`。

被淘汰的脚本从字典和 Lua registry 里一起删掉：

```c
// src/eval.c:510-529
void luaDeleteFunction(client *c, sds sha) {
    /* Delete the script from lua interpreter. */
    char funcname[43];
    funcname[0] = 'f';
    funcname[1] = '_';
    memcpy(funcname+2, sha, 40);
    funcname[42] = '\0';
    lua_pushnil(lctx.lua);
    lua_setfield(lctx.lua, LUA_REGISTRYINDEX, funcname);

    /* Delete the script from server. */
    dictEntry *de = dictUnlink(lctx.lua_scripts, sha);
    serverAssertWithInfo(c ? c : lctx.lua_client, NULL, de);
    luaScript *l = dictGetVal(de);
    /* We only delete `EVAL` scripts, which must exist in the LRU list. */
    serverAssert(l->node);
    listDelNode(lctx.lua_scripts_lru_list, l->node);
    lctx.lua_scripts_mem -= sdsZmallocSize(sha) + getStringObjectSdsUsedMemory(l->body);
    dictFreeUnlinkedEntry(lctx.lua_scripts, de);
}
```

### 缓存的其它命令

`SCRIPT` 子命令的实现在 `scriptCommand`（`src/eval.c:682-755`）：

| 子命令 | 行为 |
| --- | --- |
| `SCRIPT LOAD <script>` | 编译并返回 SHA1，**不进 LRU** |
| `SCRIPT EXISTS <sha>...` | 返回每个 SHA 是否在缓存里 |
| `SCRIPT FLUSH [ASYNC\|SYNC]` | 清空缓存 |
| `SCRIPT KILL` | 杀掉正在跑的 EVAL |
| `SCRIPT DEBUG [YES\|SYNC\|NO]` | 打开/关闭脚本调试器（单客户端） |

**缓存不是持久化的**：RDB 和 AOF 里存的是**脚本体**，
加载时重新编译；副本和 AOF 里的 `EVALSHA` 会被还原成 `EVAL`
（`luaCreateFunction` 的注释说明了这一点）。

内存记账在 `lctx.lua_scripts_mem`，INFO 里对应
`used_memory_scripts_eval` 和 `number_of_cached_scripts`（`src/server.c:6950-6951`）。

## 15.6 Redis Functions：库、注册与持久化

Functions 和 Lua 的最大区别是**它是持久化的、库结构的**。

### 引擎抽象

`src/functions.h` 定义了引擎接口：

```c
// src/functions.h:37-74
typedef struct engine {
    /* engine specific context */
    void *engine_ctx;

    /* Create function callback, get the engine_ctx, and function code
     * engine_ctx - opaque struct that was created on engine initialization
     * li - library information that need to be provided and when add functions
     * code - the library code
     * timeout - timeout for the library creation (0 for no timeout)
     * err - description of error (if occurred)
     * returns C_ERR on error and set err to be the error message */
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

    /* Return memory overhead for a given function,
     * such memory is not counted as engine memory but as general
     * structs memory that hold different information */
    size_t (*get_function_memory_overhead)(void *compiled_function);

    /* Return memory overhead for engine (struct size holding the engine)*/
    size_t (*get_engine_memory_overhead)(void *engine_ctx);

    /* free the given function */
    void (*free_function)(void *engine_ctx, void *compiled_function);

    /* Free the engine context. */
    void (*free_ctx)(void *engine_ctx);
} engine;
```

**核心是 `create` 和 `call` 两个回调。** Redis 不关心引擎是什么语言 ——
只要能编译代码、能在 `scriptRunCtx` 里跑命令、能报内存用量就行。
这棵树里只注册了一个引擎：Lua（`src/function_lua.c:428` 的 `luaEngineInitEngine`）。

引擎注册：

```c
// src/functions.c:407-427
int functionsRegisterEngine(const char *engine_name, engine *engine) {
    sds engine_name_sds = sdsnew(engine_name);
    if (dictFetchValue(engines, engine_name_sds)) {
        serverLog(LL_WARNING, "Same engine was registered twice");
        sdsfree(engine_name_sds);
        return C_ERR;
    }

    client *c = createClient(NULL);
    c->flags |= (CLIENT_DENY_BLOCKING | CLIENT_SCRIPT);
    engineInfo *ei = zmalloc(sizeof(*ei));
    *ei = (engineInfo ) { .name = engine_name_sds, .engine = engine, .c = c,};

    dictAdd(engines, engine_name_sds, ei);

    engine_cache_memory += zmalloc_size(ei) + sdsZmallocSize(ei->name) +
            zmalloc_size(engine) +
            engine->get_engine_memory_overhead(engine->engine_ctx);

    return C_OK;
}
```

**每个引擎有自己的假客户端**（`ei->c`），带 `CLIENT_DENY_BLOCKING | CLIENT_SCRIPT` 标志 ——
跟 EVAL 的假客户端是同一个思路：脚本里不能阻塞。

### 库的结构

一个库由两部分组成：**shebang 头**（声明引擎名和库名）+ **代码**。
`functionExtractLibMetaData` 解析头部，
`functionsCreateWithLibraryCtx` 是整个流程的主干：

```c
// src/functions.c:973-1046
sds functionsCreateWithLibraryCtx(sds code, int replace, sds* err, functionsLibCtx *lib_ctx, size_t timeout) {
    dictIterator iter;
    dictEntry *entry = NULL;
    functionLibInfo *new_li = NULL;
    functionLibInfo *old_li = NULL;
    functionsLibMetaData md = {0};
    if (functionExtractLibMetaData(code, &md, err) != C_OK) {
        return NULL;
    }

    if (functionsVerifyName(md.name)) {
        *err = sdsnew("Library names can only contain letters, numbers, or underscores(_) and must be at least one character long");
        goto error;
    }

    engineInfo *ei = dictFetchValue(engines, md.engine);
    if (!ei) {
        *err = sdscatfmt(sdsempty(), "Engine '%S' not found", md.engine);
        goto error;
    }
    engine *engine = ei->engine;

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

    if (dictSize(new_li->functions) == 0) {
        *err = sdsnew("No functions registered");
        goto error;
    }

    /* Verify no duplicate functions */
    dictInitIterator(&iter, new_li->functions);
    while ((entry = dictNext(&iter))) {
        functionInfo *fi = dictGetVal(entry);
        if (dictFetchValue(lib_ctx->functions, fi->name)) {
            /* functions name collision, abort. */
            *err = sdscatfmt(sdsempty(), "Function %s already exists", fi->name);
            dictResetIterator(&iter);
            goto error;
        }
    }
    dictResetIterator(&iter);

    libraryLink(lib_ctx, new_li);

    if (old_li) {
        engineLibraryFree(old_li);
    }

    sds loaded_lib_name = md.name;
    md.name = NULL;
    functionFreeLibMetaData(&md);

    return loaded_lib_name;

error:
    if (new_li) engineLibraryFree(new_li);
    if (old_li) libraryLink(lib_ctx, old_li);
    functionFreeLibMetaData(&md);
    return NULL;
}
```

**失败时会把旧库重新 link 回去**（`error:` 分支的 `libraryLink(lib_ctx, old_li)`）——
`FUNCTION LOAD REPLACE` 不会因为新库编译失败而把旧库弄丢。

### 超时：500 毫秒

```c
// src/functions.c:16-16
#define LOAD_TIMEOUT_MS 500
```

`FUNCTION LOAD` 默认给引擎 500 毫秒的编译预算：

```c
// src/functions.c:1053-1087
void functionLoadCommand(client *c) {
    int replace = 0;
    int argc_pos = 2;
    while (argc_pos < c->argc - 1) {
        robj *next_arg = c->argv[argc_pos++];
        if (!strcasecmp(next_arg->ptr, "replace")) {
            replace = 1;
            continue;
        }
        addReplyErrorFormat(c, "Unknown option given: %s", (char*)next_arg->ptr);
        return;
    }

    if (argc_pos >= c->argc) {
        addReplyError(c, "Function code is missing");
        return;
    }

    robj *code = c->argv[argc_pos];
    sds err = NULL;
    sds library_name = NULL;
    size_t timeout = LOAD_TIMEOUT_MS;
    if (mustObeyClient(c)) {
        timeout = 0;
    }
    if (!(library_name = functionsCreateWithLibraryCtx(code->ptr, replace, &err, curr_functions_lib_ctx, timeout)))
    {
        addReplyErrorSds(c, err);
        return;
    }
    /* Indicate that the command changed the data so it will be replicated and
     * counted as a data change (for persistence configuration) */
    server.dirty++;
    addReplyBulkSds(c, library_name);
}
```

`mustObeyClient(c)` 为真（主节点下发、AOF 重放）时**超时设为 0，即不超时** ——
主节点让副本做的事不能因为超时被拒绝。

引擎侧的超时是用 Lua 的行钩子实现的：

```c
// src/function_lua.c:68-79
static void luaEngineLoadHook(lua_State *lua, lua_Debug *ar) {
    UNUSED(ar);
    loadCtx *load_ctx = luaGetFromRegistry(lua, REGISTRY_LOAD_CTX_NAME);
    serverAssert(load_ctx); /* Only supported inside script invocation */
    uint64_t duration = elapsedMs(load_ctx->start_time);
    if (load_ctx->timeout > 0 && duration > load_ctx->timeout) {
        lua_sethook(lua, luaEngineLoadHook, LUA_MASKLINE, 0);

        luaPushError(lua,"FUNCTION LOAD timeout");
        luaError(lua);
    }
}
```

**500 毫秒是个硬上限，不是建议值。** 库太大（编译慢）会直接报
`FUNCTION LOAD timeout`。网文里很少提这个限制。

### 注册函数

Lua 引擎里，函数是用 `redis.register_function` 注册的：

```c
// src/function_lua.c:403-425
static int luaRegisterFunction(lua_State *lua) {
    registerFunctionArgs register_f_args = {0};

    loadCtx *load_ctx = luaGetFromRegistry(lua, REGISTRY_LOAD_CTX_NAME);
    if (!load_ctx) {
        luaPushError(lua, "redis.register_function can only be called on FUNCTION LOAD command");
        return luaError(lua);
    }

    if (luaRegisterFunctionReadArgs(lua, &register_f_args) != C_OK) {
        return luaError(lua);
    }

    sds err = NULL;
    if (functionLibCreateFunction(register_f_args.name, register_f_args.lua_f_ctx, load_ctx->li, register_f_args.desc, register_f_args.f_flags, &err) != C_OK) {
        luaRegisterFunctionArgsDispose(lua, &register_f_args);
        luaPushError(lua, err);
        sdsfree(err);
        return luaError(lua);
    }

    return 0;
}
```

**`redis.register_function` 只能在 `FUNCTION LOAD` 时调用** ——
其它时候会报 `redis.register_function can only be called on FUNCTION LOAD command`。
参数有两种形式：位置参数（名字 + 回调）或命名参数表
（`function_name` / `callback` / `description` / `flags`），
见 `src/function_lua.c:279` 和 `src/function_lua.c:361`。

### 调用

```c
// src/functions.c:619-656
static void fcallCommandGeneric(client *c, int ro) {
    /* Functions need to be fed to monitors before the commands they execute. */
    replicationFeedMonitors(c,server.monitors,c->db->id,c->argv,c->argc);

    robj *function_name = c->argv[1];
    dictEntry *de = c->cur_script;
    if (!de)
        de = dictFind(curr_functions_lib_ctx->functions, function_name->ptr);
    if (!de) {
        addReplyError(c, "Function not found");
        return;
    }
    functionInfo *fi = dictGetVal(de);
    engine *engine = fi->li->ei->engine;

    long long numkeys;
    /* Get the number of arguments that are keys */
    if (getLongLongFromObject(c->argv[2], &numkeys) != C_OK) {
        addReplyError(c, "Bad number of keys provided");
        return;
    }
    if (numkeys > (c->argc - 3)) {
        addReplyError(c, "Number of keys can't be greater than number of args");
        return;
    } else if (numkeys < 0) {
        addReplyError(c, "Number of keys can't be negative");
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
同一个 `scriptResetRun`。差别只有两点：函数是按**名字**查的（不是 SHA），
执行入口是 `engine->call` 而不是直接调 Lua 函数。

还有一个差别在参数传递方式上：**EVAL 的 `KEYS`/`ARGV` 是全局变量，
Function 的 keys/args 是作为函数参数传进去的**（`src/script_lua.c:1679-1697`
里 `SCRIPT_EVAL_MODE` 决定走哪条路）。

### 持久化

Functions **进 RDB**：

```c
// src/rdb.c:1987-2008
ssize_t rdbSaveFunctions(rio *rdb) {
    dict *functions = functionsLibGet();
    dictIterator iter;
    dictEntry *entry = NULL;
    ssize_t written = 0;
    ssize_t ret;

    dictInitIterator(&iter, functions);
    while ((entry = dictNext(&iter))) {
        if ((ret = rdbSaveType(rdb, RDB_OPCODE_FUNCTION2)) < 0) goto werr;
        written += ret;
        functionLibInfo *li = dictGetVal(entry);
        if ((ret = rdbSaveRawString(rdb, (unsigned char *) li->code, sdslen(li->code))) < 0) goto werr;
        written += ret;
    }
    dictResetIterator(&iter);
    return written;

werr:
    dictResetIterator(&iter);
    return -1;
}
```

**也进 AOF** —— AOF 重写时把每个库写成一条 `FUNCTION LOAD` 命令：

```c
// src/aof.c:2973-2991
static int rewriteFunctions(rio *aof) {
    dict *functions = functionsLibGet();
    dictIterator iter;
    dictEntry *entry = NULL;
    dictInitIterator(&iter, functions);
    while ((entry = dictNext(&iter))) {
        functionLibInfo *li = dictGetVal(entry);
        if (rioWrite(aof, "*3\r\n", 4) == 0) goto werr;
        char function_load[] = "$8\r\nFUNCTION\r\n$4\r\nLOAD\r\n";
        if (rioWrite(aof, function_load, sizeof(function_load) - 1) == 0) goto werr;
        if (rioWriteBulkString(aof, li->code, sdslen(li->code)) == 0) goto werr;
    }
    dictResetIterator(&iter);
    return 1;

werr:
    dictResetIterator(&iter);
    return 0;
}
```

RDB 的操作码是 `RDB_OPCODE_FUNCTION2`（245，`src/rdb.h:108`），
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
| 写标记 | shebang `flags=` | `redis.register_function` 的 `flags` |

## 15.7 Module API：模块怎么加载进来

### 动态库加载

`MODULE LOAD <path>` 的入口是 `moduleCommand`（`src/module.c:15487`），
最终走到 `moduleLoad`：

```c
// src/module.c:14133-14161
int moduleLoad(const char *path, void **module_argv, int module_argc, int is_loadex, configSource source) {
    int (*onload)(void *, void **, int);
    void *handle;

    struct stat st;
    if (stat(path, &st) == 0) {
        /* This check is best effort */
        if (!(st.st_mode & (S_IXUSR  | S_IXGRP | S_IXOTH))) {
            serverLog(LL_WARNING, "Module %s failed to load: It does not have execute permissions.", path);
            return C_ERR;
        }
    }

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

1. **先 `stat` 检查可执行权限**（虽然对 `.so` 来说这检查意义不大，但源码里有）；
2. **`dlopen` 用 `RTLD_NOW | RTLD_LOCAL`** —— `RTLD_NOW` 表示符号缺失立刻报错，
   `RTLD_LOCAL` 表示模块的符号不进全局命名空间（不污染宿主）；
3. **`dlsym` 找 `RedisModule_OnLoad`** —— 这是模块**唯一**必须的导出符号；
4. 找不到符号就 `dlclose` 回滚。

**模块必须导出 `RedisModule_OnLoad`，且它的地址必须是稳定的** ——
`dlsym` 拿到的是函数指针，直接转成 `int (*)(void *, void **, int)` 调用。

### 加载后的注册

```c
// src/module.c:14165-14200
int moduleOnLoad(int (*onload)(void *, void **, int), const char *path, void *handle, void **module_argv, int module_argc, int is_loadex, configSource source) {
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
    ctx.module->handle = handle;
    ctx.module->loadmod = zmalloc(sizeof(struct moduleLoadQueueEntry));
    ctx.module->loadmod->source = source;
    ctx.module->loadmod->path = sdsnew(path);
    ctx.module->loadmod->argv = module_argc ? zmalloc(sizeof(robj*)*module_argc) : NULL;
    ctx.module->loadmod->argc = module_argc;
    for (int i = 0; i < module_argc; i++) {
        ctx.module->loadmod->argv[i] = module_argv[i];
        incrRefCount(ctx.module->loadmod->argv[i]);
    }

    /* If module commands have ACL categories, recompute command bits
     * for all existing users once the modules has been registered. */
    if (ctx.module->num_commands_with_acl_categories) {
        ACLRecomputeCommandBitsFromCommandRulesAllUsers();
    }
    if (path) serverLog(LL_NOTICE,"Module '%s' loaded from %s",ctx.module->name,path);
```

**模块的 `OnLoad` 返回失败时，一切回滚**：
`moduleUnregisterCleanup` 把已经注册的命令、订阅、过滤器、配置全撤掉，
`dlclose` 关掉动态库（`src/module.c:14117-14127`）。

### `RedisModule_Init`：函数指针怎么交接

模块作者写的第一行通常是 `RedisModule_Init(ctx, "myname", 1, REDISMODULE_APIVER_1)`。
这个函数是**内联在头文件里的**（`src/redismodule.h:1545`）：

```c
// src/redismodule.h:1544-1562
static int RedisModule_Init(RedisModuleCtx *ctx, const char *name, int ver, int apiver) REDISMODULE_ATTR_UNUSED;
static int RedisModule_Init(RedisModuleCtx *ctx, const char *name, int ver, int apiver) {
    void *getapifuncptr = ((void**)ctx)[0];
    RedisModule_GetApi = (int (*)(const char *, void *)) (unsigned long)getapifuncptr;
    REDISMODULE_GET_API(Alloc);
    REDISMODULE_GET_API(TryAlloc);
    REDISMODULE_GET_API(Calloc);
    REDISMODULE_GET_API(TryCalloc);
    REDISMODULE_GET_API(Free);
    REDISMODULE_GET_API(Realloc);
    REDISMODULE_GET_API(TryRealloc);
    REDISMODULE_GET_API(Strdup);
    REDISMODULE_GET_API(CreateCommand);
    REDISMODULE_GET_API(GetCommand);
    REDISMODULE_GET_API(CreateSubcommand);
    REDISMODULE_GET_API(SetCommandInfo);
    REDISMODULE_GET_API(SetCommandACLCategories);
    REDISMODULE_GET_API(AddACLCategory);
    REDISMODULE_GET_API(SetModuleAttribs);
```

**交接机制很朴素**：`ctx` 的第一个字节被当成函数指针，`RedisModule_GetApi` 就是
「按名字取 API 函数指针」的取件窗口。`REDISMODULE_GET_API(name)` 宏展开成：

```c
// src/redismodule.h:1123-1124
#define REDISMODULE_GET_API(name) \
    RedisModule_GetApi("RedisModule_" #name, ((void **)&RedisModule_ ## name))
```

所以模块头文件里的 `RedisModule_Alloc` 之类**全是函数指针变量**，
不是函数（`REDISMODULE_API` 声明的是指针类型，见 `src/redismodule.h:1136`）。
模块初始化时逐个把内核里的实现填进来 —— **一个一个按名字取，没有版本协商**，
新 API 的引入靠 `REDISMODULE_GET_API` 的调用方自己判断版本。

**这意味着模块编译时链接的 `redismodule.h` 版本必须和运行时的内核匹配**：
头文件里有某个 API、内核没有，初始化就会失败。

## 15.8 模块怎么把命令交给 Redis

### 注册命令

```c
// src/module.c:1369-1400
int RM_CreateCommand(RedisModuleCtx *ctx, const char *name, RedisModuleCmdFunc cmdfunc, const char *strflags, int firstkey, int lastkey, int keystep) {
    if (!ctx->module->onload)
        return REDISMODULE_ERR;
    int64_t flags = strflags ? commandFlagsFromString((char*)strflags) : 0;
    if (flags == -1) return REDISMODULE_ERR;
    if ((flags & CMD_MODULE_NO_CLUSTER) && server.cluster_enabled)
        return REDISMODULE_ERR;

    /* We will encounter an error as above if cluster is enable */
    if (flags & CMD_MODULE_NO_CLUSTER)
        server.stat_cluster_incompatible_ops++;

    /* Check if the command name is valid. */
    if (!isCommandNameValid(name))
        return REDISMODULE_ERR;

    /* Check if the command name is busy. */
    if (lookupCommandByCString(name) != NULL)
        return REDISMODULE_ERR;

    sds declared_name = sdsnew(name);
    RedisModuleCommand *cp = moduleCreateCommandProxy(ctx->module, declared_name, sdsdup(declared_name), cmdfunc, flags, firstkey, lastkey, keystep);
    cp->rediscmd->arity = cmdfunc ? -1 : -2; /* Default value, can be changed later via dedicated API */

    pauseAllIOThreads();
    serverAssert(dictAdd(server.commands, sdsdup(declared_name), cp->rediscmd) == DICT_OK);
    serverAssert(dictAdd(server.orig_commands, sdsdup(declared_name), cp->rediscmd) == DICT_OK);
    resumeAllIOThreads();

    cp->rediscmd->id = ACLGetCommandID(declared_name); /* ID used for ACL. */
    return REDISMODULE_OK;
}
```

**关键就是那两行 `dictAdd`** —— 模块命令直接进 `server.commands`，
跟内置命令在同一张表里。这是「模块能改 Redis 词汇表」的物理实现。

注意 `pauseAllIOThreads()` / `resumeAllIOThreads()` 包住字典写 ——
因为 IO 线程可能正在读命令表。

### 命令代理

```c
// src/module.c:1409-1449
RedisModuleCommand *moduleCreateCommandProxy(struct RedisModule *module, sds declared_name, sds fullname, RedisModuleCmdFunc cmdfunc, int64_t flags, int firstkey, int lastkey, int keystep) {
    struct redisCommand *rediscmd;
    RedisModuleCommand *cp;

    /* Create a command "proxy", which is a structure that is referenced
     * in the command table, so that the generic command that works as
     * binding between modules and Redis, can know what function to call
     * and what the module is. */
    cp = zcalloc(sizeof(*cp));
    cp->module = module;
    cp->func = cmdfunc;
    cp->rediscmd = zcalloc(sizeof(*rediscmd));
    cp->rediscmd->declared_name = declared_name; /* SDS for module commands */
    cp->rediscmd->fullname = fullname;
    cp->rediscmd->group = COMMAND_GROUP_MODULE;
    cp->rediscmd->proc = RedisModuleCommandDispatcher;
    cp->rediscmd->flags = flags | CMD_MODULE;
    cp->rediscmd->module_cmd = cp;
    if (firstkey != 0) {
        cp->rediscmd->key_specs_num = 1;
        cp->rediscmd->key_specs = zcalloc(sizeof(keySpec));
        cp->rediscmd->key_specs[0].flags = CMD_KEY_FULL_ACCESS;
        if (flags & CMD_MODULE_GETKEYS)
            cp->rediscmd->key_specs[0].flags |= CMD_KEY_VARIABLE_FLAGS;
        cp->rediscmd->key_specs[0].begin_search_type = KSPEC_BS_INDEX;
        cp->rediscmd->key_specs[0].bs.index.pos = firstkey;
        cp->rediscmd->key_specs[0].find_keys_type = KSPEC_FK_RANGE;
        cp->rediscmd->key_specs[0].fk.range.lastkey = lastkey < 0 ? lastkey : (lastkey-firstkey);
        cp->rediscmd->key_specs[0].fk.range.keystep = keystep;
        cp->rediscmd->key_specs[0].fk.range.limit = 0;
    } else {
        cp->rediscmd->key_specs_num = 0;
        cp->rediscmd->key_specs = NULL;
    }
    populateCommandLegacyRangeSpec(cp->rediscmd);
    cp->rediscmd->microseconds = 0;
    cp->rediscmd->calls = 0;
    cp->rediscmd->rejected_calls = 0;
    cp->rediscmd->failed_calls = 0;
    return cp;
}
```

**所有模块命令的 `proc` 都是同一个**：`RedisModuleCommandDispatcher`。
内核调用它，它再转调模块自己的函数：

```c
// src/module.c:1019-1043
void RedisModuleCommandDispatcher(client *c) {
    RedisModuleCommand *cp = c->cmd->module_cmd;
    RedisModuleCtx ctx;
    moduleCreateContext(&ctx, cp->module, REDISMODULE_CTX_COMMAND);

    ctx.client = c;
    cp->func(&ctx,(void**)c->argv,c->argc);
    moduleFreeContext(&ctx);

    /* In some cases processMultibulkBuffer uses sdsMakeRoomFor to
     * expand the query buffer, and in order to avoid a big object copy
     * the query buffer SDS may be used directly as the SDS string backing
     * the client argument vectors: sometimes this will result in the SDS
     * string having unused space at the end. Later if a module takes ownership
     * of the RedisString, such space will be wasted forever. Inside the
     * Redis core this is not a problem because tryObjectEncoding() is called
     * before storing strings in the key space. Here we need to do it
     * for the module. */
    for (int i = 0; i < c->argc; i++) {
        /* Only do the work if the module took ownership of the object:
         * in that case the refcount is no longer 1. */
        if (c->argv[i]->refcount > 1)
            trimStringObjectIfNeeded(c->argv[i], 0);
    }
}
```

**模块命令有 `CMD_MODULE` 标志**（`src/module.c:1425`），
命令组是 `COMMAND_GROUP_MODULE` —— `COMMAND INFO` 里能看出来。
`arity` 默认是 -1 或 -2，也就是**不检查参数个数**，模块自己负责。

### 键空间通知

模块可以**订阅**键空间事件：

```c
// src/module.c:9689-9701
int RM_SubscribeToKeyspaceEvents(RedisModuleCtx *ctx, int types, RedisModuleNotificationFunc callback) {
    RedisModuleKeyspaceSubscriber *sub = zmalloc(sizeof(*sub));
    sub->module = ctx->module;
    sub->event_mask = types;
    sub->flags = REDISMODULE_NOTIFY_FLAG_NONE;
    sub->notify_callback = callback;
    sub->notify_callback_with_subkeys = NULL;
    sub->active = 0;

    listAddNodeTail(moduleKeyspaceSubscribers, sub);
    moduleUpdateKeyspaceSubscribersTypes();
    return REDISMODULE_OK;
}
```

也可以**主动发出**键空间事件：

```c
// src/module.c:10039-10046
int RM_NotifyKeyspaceEvent(RedisModuleCtx *ctx, int type, const char *event, RedisModuleString *key) {
    if (!ctx || !ctx->client)
        return REDISMODULE_ERR;
    if (keyedPostNotifBlocksNotification(ctx))
        return REDISMODULE_ERR;
    notifyKeyspaceEvent(type, (char *)event, key, ctx->client->db->id);
    return REDISMODULE_OK;
}
```

**`RM_NotifyKeyspaceEvent` 是给模块自己的逻辑键用的** ——
模块内部维护的键（比如模块自己的索引结构）不在 Redis 的键空间里，
但你想让订阅者（其它模块、或者 `notify-keyspace-events` 的客户端）知道它变了，
就手动发一个事件。

**回调是同步执行的**，源码注释里明确警告了
（`src/module.c:9676-9688`）：回调跑在 Redis 逻辑中间，
在里面改键空间是危险且不推荐的。要在通知后做事，用 `RM_AddPostNotificationJob`。

### 长时间运行的模块命令

模块命令可能跑很久，模块可以主动让出事件循环：

```c
// src/module.c:2517-2585
void RM_Yield(RedisModuleCtx *ctx, int flags, const char *busy_reply) {
    static int yield_nesting = 0;
    /* Avoid nested calls to RM_Yield */
    if (yield_nesting)
        return;
    yield_nesting++;

    long long now = getMonotonicUs();
    if (now >= ctx->next_yield_time) {
        /* In loading mode, there's no need to handle busy_module_yield_reply,
         * and busy_module_yield_flags, since redis is anyway rejecting all
         * commands with -LOADING. */
        if (server.loading) {
            /* Let redis process events */
            processEventsWhileBlocked();
        } else {
            const char *prev_busy_module_yield_reply = server.busy_module_yield_reply;
            server.busy_module_yield_reply = busy_reply;
            /* start the blocking operation if not already started. */
            if (!server.busy_module_yield_flags) {
                server.busy_module_yield_flags = BUSY_MODULE_YIELD_EVENTS;
                blockingOperationStarts();
                if (server.current_client)
                    protectClient(server.current_client);
            }
            if (flags & REDISMODULE_YIELD_FLAG_CLIENTS)
                server.busy_module_yield_flags |= BUSY_MODULE_YIELD_CLIENTS;

            /* Let redis process events */
            if (!pthread_equal(server.main_thread_id, pthread_self())) {
                /* If we are not in the main thread, we defer event loop processing to the main thread
                 * after the main thread enters acquiring GIL state in order to protect the event
                 * loop (ae.c) and avoid potential race conditions. */

                int acquiring;
                atomicGet(server.module_gil_acquiring, acquiring);
                if (!acquiring) {
                    /* If the main thread has not yet entered the acquiring GIL state,
                     * we attempt to wake it up and exit without waiting for it to
                     * acquire the GIL. This avoids blocking the caller, allowing them to
                     * continue with unfinished tasks before the next yield.
                     * We assume the caller keeps the GIL locked. */
                    if (write(server.module_pipe[1],"A",1) != 1) {
                        /* Ignore the error, this is best-effort. */
                    }
                } else {
                    /* Release the GIL, yielding CPU to give the main thread an opportunity to start
                     * event processing, and then acquire the GIL again until the main thread releases it. */
                    moduleReleaseGIL();
                    usleep(0);
                    moduleAcquireGIL();
                }
            } else {
                /* If we are in the main thread, we can safely process events. */
                processEventsWhileBlocked();
            }

            server.busy_module_yield_reply = prev_busy_module_yield_reply;
            /* Possibly restore the previous flags in case of two nested contexts
             * that use this API with different flags, but keep the first bit
             * (PROCESS_EVENTS) set, so we know to call blockingOperationEnds on time. */
            server.busy_module_yield_flags &= ~BUSY_MODULE_YIELD_CLIENTS;
        }

        /* decide when the next event should fire. */
        ctx->next_yield_time = now + 1000000 / server.hz;
    }
    yield_nesting--;
}
```

**`RM_Yield` 和脚本超时是同一套「忙」机制的两个入口**：
它设上 `server.busy_module_yield_flags`，`processCommand` 就会开始拒命令
（`src/server.c:5096`）。区别是脚本超时由内核自动检测，模块得自己主动调。

`RM_Yield` 有节流：下次 yield 的时间是 `now + 1000000 / server.hz` 微秒 ——
即大约一个事件循环周期，所以**不能靠频繁 yield 来提高并发**。

模块线程安全调用（`REDISMODULE_CTX_THREAD_SAFE`）下，
`RM_Yield` 还要处理 GIL 的交接 —— 主线程可能在等模块线程让出。

## 15.9 模块自己的数据类型

### 注册

```c
// src/module.c:7809-7881
moduleType *RM_CreateDataType(RedisModuleCtx *ctx, const char *name, int encver, void *typemethods_ptr) {
    if (!ctx->module->onload)
        return NULL;
    uint64_t id = moduleTypeEncodeId(name,encver);
    if (id == 0) return NULL;
    if (moduleTypeLookupModuleByName(name) != NULL) return NULL;

    long typemethods_version = ((long*)typemethods_ptr)[0];
    if (typemethods_version == 0) return NULL;

    struct typemethods {
        uint64_t version;
        moduleTypeLoadFunc rdb_load;
        moduleTypeSaveFunc rdb_save;
        moduleTypeRewriteFunc aof_rewrite;
        moduleTypeMemUsageFunc mem_usage;
        moduleTypeDigestFunc digest;
        moduleTypeFreeFunc free;
        struct {
            moduleTypeAuxLoadFunc aux_load;
            moduleTypeAuxSaveFunc aux_save;
            int aux_save_triggers;
        } v2;
        struct {
            moduleTypeFreeEffortFunc free_effort;
            moduleTypeUnlinkFunc unlink;
            moduleTypeCopyFunc copy;
            moduleTypeDefragFunc defrag;
        } v3;
        struct {
            moduleTypeMemUsageFunc2 mem_usage2;
            moduleTypeFreeEffortFunc2 free_effort2;
            moduleTypeUnlinkFunc2 unlink2;
            moduleTypeCopyFunc2 copy2;
        } v4;
        struct {
            moduleTypeAuxSaveFunc aux_save2;
        } v5;
    } *tms = (struct typemethods*) typemethods_ptr;

    moduleType *mt = zcalloc(sizeof(*mt));
    mt->entity.id = id;
    mt->entity.module = ctx->module;
    mt->rdb_load = tms->rdb_load;
    mt->rdb_save = tms->rdb_save;
    mt->aof_rewrite = tms->aof_rewrite;
    mt->mem_usage = tms->mem_usage;
    mt->digest = tms->digest;
    mt->free = tms->free;
    if (tms->version >= 2) {
        mt->aux_load = tms->v2.aux_load;
        mt->aux_save = tms->v2.aux_save;
        mt->aux_save_triggers = tms->v2.aux_save_triggers;
    }
    if (tms->version >= 3) {
        mt->free_effort = tms->v3.free_effort;
        mt->unlink = tms->v3.unlink;
        mt->copy = tms->v3.copy;
        mt->defrag = tms->v3.defrag;
    }
    if (tms->version >= 4) {
        mt->mem_usage2 = tms->v4.mem_usage2;
        mt->unlink2 = tms->v4.unlink2;
        mt->free_effort2 = tms->v4.free_effort2;
        mt->copy2 = tms->v4.copy2;
    }
    if (tms->version >= 5) {
        mt->aux_save2 = tms->v5.aux_save2;
    }
    memcpy(mt->entity.name,name,sizeof(mt->entity.name));
    listAddNodeTail(ctx->module->types,mt);
    return mt;
}
```

**方法集是版本化的**：结构体第一个字段是版本号，
内核按版本号决定读哪些回调。v1 是基础四件套（`rdb_load` / `rdb_save` /
`aof_rewrite` / `mem_usage` / `digest` / `free`），
v2 加 aux 字段，v3 加 `free_effort` / `unlink` / `copy` / `defrag`，
v4 换成带上下文的新版回调，v5 再加 `aux_save2`。

**`name` 必须是 9 个字符**，`encver` 在 0..1023：

```c
// src/module.c:7530-7546
uint64_t moduleTypeEncodeId(const char *name, int encver) {
    /* We use 64 symbols so that we can map each character into 6 bits
     * of the final output. */
    const char *cset = ModuleTypeNameCharSet;
    if (strlen(name) != 9) return 0;
    if (encver < 0 || encver > 1023) return 0;

    uint64_t id = 0;
    for (int j = 0; j < 9; j++) {
        const char *p = strchr(cset,name[j]);
        if (!p) return 0;
        unsigned long pos = p-cset;
        id = (id << 6) | pos;
    }
    id = (id << 10) | encver;
    return id;
}
```

**名字被编成 64 位 ID**：9 个字符 × 6 位 = 54 位，
低 10 位留给编码版本（`encver`）。RDB 里存的就是这个 ID，
加载时按 ID 找回是哪个模块的哪个类型。

### RDB 序列化

模块类型的值在 RDB 里存成一个特殊类型：

```c
// src/rdb.c:1715-1740
    } else if (o->type == OBJ_MODULE) {
        /* Save a module-specific value. */
        RedisModuleIO io;
        moduleValue *mv = o->ptr;
        moduleType *mt = mv->type;

        /* Write the "module" identifier as prefix, so that we'll be able
         * to call the right module during loading. */
        int retval = rdbSaveLen(rdb,mt->entity.id);
        if (retval == -1) return -1;
        moduleInitIOContext(&io, &mt->entity, rdb, key, dbid);
        io.bytes += retval;

        /* Then write the module-specific representation + EOF marker. */
        mt->rdb_save(&io,mv->value);
        retval = rdbSaveLen(rdb,RDB_MODULE_OPCODE_EOF);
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
加载时按 ID 找回模块类型，调用 `rdb_load`（`src/rdb.c:4642`）。

### AOF 重写：没有 `aof_rewrite` 就重写失败

```c
// src/aof.c:2933-2955
int rewriteModuleObject(rio *r, robj *key, robj *o, int dbid) {
    RedisModuleIO io;
    moduleValue *mv = o->ptr;
    moduleType *mt = mv->type;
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
    }
    moduleInitIOContext(&io, &mt->entity, r, key, dbid);
    mt->aof_rewrite(&io,key,mv->value);
    if (io.ctx) {
        moduleFreeContext(io.ctx);
        zfree(io.ctx);
    }
    return io.error ? 0 : 1;
}
```

**`aof_rewrite` 是可选的，但缺了它 AOF 重写会失败** —— 不是崩溃，
是明确报错并提示改用 `aof-use-rdb-preamble`（用 RDB 前导包绕开）。
这个设计在源码注释里写得很清楚：宁可不重写，也不能让子进程崩。

### 内存用量回调

```c
// src/module.c:13731-13744
size_t moduleGetMemUsage(robj *key, robj *val, size_t sample_size, int dbid) {
    moduleValue *mv = val->ptr;
    moduleType *mt = mv->type;
    size_t size = 0;
    /* We prefer to use the enhanced version. */
    if (mt->mem_usage2 != NULL) {
        RedisModuleKeyOptCtx ctx = {key, NULL, dbid, -1};
        size = mt->mem_usage2(&ctx, mv->value, sample_size);
    } else if (mt->mem_usage != NULL) {
        size = mt->mem_usage(mv->value);
    } 

    return size;
}
```

`mem_usage2` 优先于 `mem_usage` —— 新版回调多了 key 和采样大小，
能按需采样估算。

## 15.10 模块内存怎么算进 `used_memory`

### 分配接口

```c
// src/module.c:561-590
void *RM_Alloc(size_t bytes) {
    /* Use 'zmalloc_usable()' instead of 'zmalloc()' to allow the compiler
     * to recognize the additional memory size, which means that modules can
     * use the memory reported by 'RM_MallocUsableSize()' safely. In theory this
     * isn't really needed since this API can't be inlined (not even for embedded
     * modules like TLS (we use function pointers for module APIs), and the API doesn't
     * have the malloc_size attribute, but it's hard to predict how smart future compilers
     * will be, so better safe than sorry. */
    return zmalloc_usable(bytes,NULL);
}

/* Similar to RM_Alloc, but returns NULL in case of allocation failure, instead
 * of panicking. */
void *RM_TryAlloc(size_t bytes) {
    return ztrymalloc_usable(bytes,NULL);
}

/* Use like calloc(). Memory allocated with this function is reported in
 * Redis INFO memory, used for keys eviction according to maxmemory settings
 * and in general is taken into account as memory allocated by Redis.
 * You should avoid using calloc() directly. */
void *RM_Calloc(size_t nmemb, size_t size) {
    return zcalloc_usable(nmemb*size,NULL);
}

/* Similar to RM_Calloc, but returns NULL in case of allocation failure, instead
 * of panicking. */
void *RM_TryCalloc(size_t nmemb, size_t size) {
    return ztrycalloc_usable(nmemb*size,NULL);
}
```

**关键在于 `zmalloc_usable` 而不是 `malloc`。**
`zmalloc` 走的是 Redis 自己的分配器封装（见 03 章），
内存立刻进 `zmalloc_used_memory()`，也就是 `INFO memory` 里的 `used_memory`。

**所以模块用 `malloc` 分配的内存完全不进 `used_memory`** ——
它既不参与 `maxmemory` 的淘汰判断，`MEMORY USAGE` 也算不准。
模块作者必须用 `RedisModule_Alloc` 系列 API。

同族的还有：

| API | 行为 |
| --- | --- |
| `RedisModule_Alloc` | 分配，失败则 panic |
| `RedisModule_TryAlloc` | 分配，失败返回 NULL |
| `RedisModule_Calloc` / `TryCalloc` | 清零分配 |
| `RedisModule_Realloc` / `TryRealloc` | 重新分配 |
| `RedisModule_Free` | 释放 |
| `RedisModule_Strdup` | 字符串复制 |

### 查自己占了多少

```c
// src/module.c:12463-12480
/* For a given pointer allocated via RedisModule_Alloc() or
 * RedisModule_Realloc(), return the amount of memory allocated for it.
 * Note that this may be different (larger) than the memory we allocated
 * with the allocation calls, since sometimes the underlying allocator
 * will allocate more memory.
 */
size_t RM_MallocSize(void* ptr) {
    return zmalloc_size(ptr);
}

/* Similar to RM_MallocSize, the difference is that RM_MallocUsableSize
 * returns the usable size of memory by the module. */
size_t RM_MallocUsableSize(void *ptr) {
    /* It is safe to use 'zmalloc_usable_size()' to manipulate additional
     * memory space, as we guarantee that the compiler can recognize this
     * after 'RM_Alloc', 'RM_TryAlloc', 'RM_Realloc', or 'RM_Calloc'. */
    return zmalloc_usable_size(ptr);
}
```

**`RM_MallocSize` 与 `RM_MallocUsableSize` 的区别**：
前者是「我们申请了多少」，后者是「底层分配器实际给了多少」。
`RM_Alloc` 特意用 `zmalloc_usable` 就是为了让这两个值在编译期可推导 ——
注释里解释了原因：模块 API 是函数指针，没法内联，
但尽量保证语义一致。

还有几个针对特定类型的：

```c
// src/module.c:12482-12495
/* Same as RM_MallocSize, except it works on RedisModuleString pointers.
 */
size_t RM_MallocSizeString(RedisModuleString* str) {
    serverAssert(str->type == OBJ_STRING);
    return sizeof(*str) + getStringObjectSdsUsedMemory(str);
}

/* Same as RM_MallocSize, except it works on RedisModuleDict pointers.
 * Note that the returned value is only the overhead of the underlying structures,
 * it does not include the allocation size of the keys and values.
 */
size_t RM_MallocSizeDict(RedisModuleDict* dict) {
    return dict->alloc_size;
}
```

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

**注意：没有 `RedisModule_UsedMemory` 这个 API** ——
网文里常见的那个名字在这棵树里不存在。想拿「已用内存字节数」，
模块得用 `RedisModule_GetUsedMemoryRatio` 拿比例，或者自己记账。

### INFO 里怎么看模块内存

**没有单独的 `used_memory_modules` 字段。** 这棵树里模块内存是**混在
`used_memory` 里的**，因为 `RM_Alloc` 就是 `zmalloc_usable`。

INFO memory 段里跟脚本/函数相关的字段是：

| 字段 | 含义 |
| --- | --- |
| `used_memory_vm_eval` | EVAL 的 Lua VM 占用（`evalScriptsMemoryVM()`） |
| `used_memory_vm_functions` | Functions 的 Lua VM 占用（`functionsMemoryVM()`） |
| `used_memory_vm_total` | 上面两者之和 |
| `used_memory_scripts_eval` | EVAL 脚本缓存（源码 + 元数据） |
| `used_memory_functions` | Functions 库缓存 |
| `used_memory_scripts` | 上面两者之和 |
| `number_of_cached_scripts` | 缓存里的脚本数 |
| `number_of_functions` / `number_of_libraries` | 函数与库的数量 |

（见 `src/server.c:6892-6960`。）

模块本身的信息在 `INFO modules` 段，是一行一个模块：

```c
// src/module.c:14394-14417
sds genModulesInfoString(sds info) {
    dictIterator di;
    dictEntry *de;

    dictInitIterator(&di, modules);
    while ((de = dictNext(&di)) != NULL) {
        sds name = dictGetKey(de);
        struct RedisModule *module = dictGetVal(de);

        sds usedby = genModulesInfoStringRenderModulesList(module->usedby);
        sds using = genModulesInfoStringRenderModulesList(module->using);
        sds options = genModulesInfoStringRenderModuleOptions(module);
        info = sdscatfmt(info,
            "module:name=%S,ver=%i,api=%i,filters=%i,"
            "usedby=%S,using=%S,options=%S\r\n",
                name, module->ver, module->apiver,
                (int)listLength(module->filters), usedby, using, options);
        sdsfree(usedby);
        sdsfree(using);
        sdsfree(options);
    }
    dictResetIterator(&di);
    return info;
}
```

**INFO modules 段里没有内存字段** —— 它报的是版本、API 版本、过滤器数量、
依赖关系（`usedby` / `using`）、选项。模块占了多少内存，
只能从 `used_memory` 的总额里看，或者模块自己用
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

启动时把静态表灌进字典：

```c
// src/server.c:3622-3645
/* Populates the Redis Command Table dict from the static table in commands.c
 * which is auto generated from the json files in the commands folder. */
void populateCommandTable(void) {
    int j;
    struct redisCommand *c;

    for (j = 0;; j++) {
        c = redisCommandTable + j;
        if (c->declared_name == NULL)
            break;

        int retval1, retval2;

        c->fullname = sdsnew(c->declared_name);
        if (populateCommandStructure(c) == C_ERR)
            continue;

        retval1 = dictAdd(server.commands, sdsdup(c->fullname), c);
        /* Populate an additional dictionary that will be unaffected
         * by rename-command statements in redis.conf. */
        retval2 = dictAdd(server.orig_commands, sdsdup(c->fullname), c);
        serverAssert(retval1 == DICT_OK && retval2 == DICT_OK);
    }
}
```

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

`src/keymeta.h` 的文件头注释把整个框架说清楚了：

```c
// src/keymeta.h:1-29
/*
 * Key Metadata (keymeta)
 *
 * High-level idea
 * ----------------
 * keymeta is a framework for attaching & maintaining metadata to keys. 
 * 
 * - Up to 8 different metadata classes can be registered globally. First one
 *   is reserved for EXPIRE.
 * - Each class has a unique ID and name, like modules datat-types names, yet 
 *   it has its own namespace.
 * - Each key metadata class provides a set of callbacks for key lifecycle operations, 
 *   ensuring consistent handling across copy, rename, logical removal (unlink), 
 *   actual deallocation (free), persistence (RDB/AOF), and defragmentation. 
 * - Each key can carry up to 8 independent metadata values. Each value is related 
 *   to a specific metadata class. 
 * - The 8-byte slot can either hold inline data or a pointer/handle to a larger, 
 *   externally managed structure.
 *
 * Relation to other components
 * ----------------------------
 * - kvobj: 8 bits metabits field in kvobj is used to indicate active metadata.
 *   bit number corresponds to class ID. 
 * - Expiration: class ID 0 is reserved for TTL/expire; 
 * - Registration: redisServer.keyMetaClass[] stores registered classes. Modules
 *   register via keyMetaClassCreate (see redismodule.h) and may provide callbacks
 *   for persistence, copy/rename behavior, and lifecycle hooks (unlink/free).
 * - modules: modules can register metadata classes and provide callbacks.  
 */
```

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
// src/object.h:45-59
 * kvobj with metadata (+expiration)
 * ---------------------------------
 * Up to 8 metadata classes are supported, each storing one 8-byte field.
 * Class 0 is reserved for expiration time. Metadata blocks are placed before
 * the kvobj itself, in reverse class order.
 * 
 * Example of a key with expiration time (metabits=0b00000001):
 *     +--------------+--------------+----------+--------------------+
 *     | Expiry Time  | serverObject | kvbits   | sdshdr5 "mykey" \0 |
 *     | 8 byte       | 16 bytes     | 1 byte   | 1      +   5   + 1 |
 *     +--------------+--------------+----------+--------------------+
 *                    ^
 *                    +---- kvobjCreate() returns pointer here
 * 
 * Example with metadata of class1 and class3 attached (metabits=0b00001010):
```

**元数据槽位排在 kvobj 之前**（低地址方向），逆类序排列。
每个槽位 8 字节。`kvobj` 里有一个字节的 `metabits` 位图，
标记哪些类有值。

槽位怎么定位？靠 `popcount`：

```c
// src/object.c:29-44
/* Map a metadata ID (bit index) to its compacted slot number among set bits,
 * then return a pointer to that slot. Caller must ensure the ID bit is set. */
uint64_t *kvobjMetaRef(kvobj *kv, int metaId) {
    uint32_t bits = kv->metabits;

    /* Expiry is always the first metadata */
    if (likely(metaId == 0)) return ((uint64_t *)kv) - 1;
    
    uint32_t maskId = 1u << metaId;
    serverAssert(bits & maskId);
    
    /* Count set bits with lower IDs to get the compacted slot index. */
    uint32_t lowerMask = maskId - 1u;
    int metaSlot = __builtin_popcount(bits & lowerMask);
    return ((uint64_t *)kv) - metaSlot - 1;
}
```

**槽位是紧凑的** —— 只有实际用到的类才占位置，`popcount` 出来的序号
直接就是「往低地址数第几个 8 字节槽」。
类 0（TTL）是特例，永远在 `kv - 1`，不需要数。

### 模块怎么用：注册一个类、往 key 上挂值

模块侧看到的是 `src/redismodule.h` 里的 API。注册一个元数据类是
`RM_CreateKeyMetaClass`：

```c
// src/module.c:4690-4702
RedisModuleKeyMetaClassId RM_CreateKeyMetaClass(RedisModuleCtx *ctx,
                                                const char *metaname,
                                                int metaver,
                                                void *confPtr)
{
    RedisModuleKeyMetaClassId id;
    
    /* Allow registration during OnLoad, server startup, or when debug flag is set */
    int ctx_flags = RM_GetContextFlags(ctx);
    if (!ctx->module->onload &&
        !(ctx_flags & REDISMODULE_CTX_FLAGS_SERVER_STARTUP) &&
        !server.allow_keymeta_registration)
        return -1;
```

**注册有时间和位置的限制**：只能在 `RedisModule_OnLoad()` 里、服务启动期间，
或者开了调试开关时做。返回值是错误码，不是句柄：

| 返回值 | 含义 |
| --- | --- |
| `-1` | 调用时机不对（不在 OnLoad、不在启动期、调试开关也没开） |
| `-2` | `confPtr` 是空的 |
| `-3` | 配置结构体版本号不对（`version` 为 0 或超过 `REDISMODULE_KEY_META_VERSION`） |
| `-4` | 7 个模块类槽位已经占满了 |
| `1`..`7` | 成功，返回类 ID（就是 `KEY_META_ID_MODULE_FIRST` 到 `LAST`） |

配置结构体是版本化的，`src/redismodule.h` 里的版本号是 1：

```c
// src/redismodule.h:1102-1121
/* Key metadata class configuration structure.
 * Must be aligned with KeyMetaConfAllVersions in module.c.
 * See RM_CreateKeyMetaClass() documentation in module.c for detailed information. */
typedef struct RedisModuleKeyMetaClassConfig {
    uint64_t version;
#define REDISMODULE_META_ALLOW_IGNORE 0
    uint64_t flags;
    uint64_t reset_value;
    RedisModuleKeyMetaCopyFunc copy;
    RedisModuleKeyMetaRenameFunc rename;
    RedisModuleKeyMetaMoveFunc move;
    RedisModuleKeyMetaUnlinkFunc unlink;
    RedisModuleKeyMetaFreeFunc free;
    RedisModuleKeyMetaLoadFunc rdb_load;
    RedisModuleKeyMetaSaveFunc rdb_save;
    RedisModuleKeyMetaAOFRewriteFunc aof_rewrite;
    RedisModuleKeyMetaDefragFunc defrag;
    RedisModuleKeyMetaMemUsageFunc mem_usage;
    RedisModuleKeyMetaFreeEffortFunc free_effort;
} RedisModuleKeyMetaClassConfig;
```

**`reset_value` 是这套设计里最关键的一个字段**：它是「这个 key 上没有挂东西」
的哨兵值。内核只在元数据值 **不等于** `reset_value` 时才调用回调 ——
这就同时解决了三件事：不会重复 free、不会把哨兵写进 RDB/AOF、
模块逻辑不用自己判断「我到底挂没挂过」。

底层怎么分配类 ID：

```c
// src/keymeta.c:764-771
        /* Find free keyMetaId */
        for (int i = KEY_META_ID_MODULE_FIRST; i <= KEY_META_ID_MODULE_LAST; i++) {
            if (keyMetaClass[i].state == CLASS_STATE_FREE) {
                keyMetaId = i;
                break;
            }
        }
        if (keyMetaId == -1) return 0; /* no free keyMetaId */
```

类名有格式要求：**必须是 4 个字符**，取自
`ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-`
这套 64 字符表（和模块数据类型名同一套）。内核会加上 `META-` 前缀变成 9 字符全名，
再编码成整数：

```c
// src/keymeta.c:89-107
    /* Encode 9-char name into 64-bit entityId (module-style ID, 54 bits name
     * plus 10 bits version) */
    uint64_t encName9Chars = 0;
    /* Encode last 4-char into 32-bit serialized class ID (24b name + 5b version + 3b flags) */
    uint32_t encName4chars = 0;
    for (int j = 0; j < KM_FULLNAME_LEN; j++) {
        const char *p = strchr(keyMetaCharSet, fullname[j]);
        if (!p) return 0; /* Invalid character in name */
        unsigned long pos = p - keyMetaCharSet;
        encName9Chars = (encName9Chars << KM_ENC_CHAR_BITS) | pos;
        if (j >= KM_PREFIX_LEN) encName4chars = (encName4chars << KM_ENC_CHAR_BITS) | pos;
    }

    /* Encodes compact 32-bit RDB/DUMP serialized class Spec */
    *rdbEncodedValue = ((encName4chars << KM_VER_BITS) | metaver) << KM_FLAGS_BITS | (flags & KM_FLAGS_MASK);

    /* Encodes the 9-char name into 64-bit ID (compatible with moduleTypeEncodeId) */
    uint64_t entityId = (encName9Chars << KM_ENTITY_VER_BITS) | metaver;
    return entityId;
```

每字符 6 bit，9 字符 54 bit，再加 10 bit 版本号 —— **和模块数据类型名的编码方式一样**
（`moduleTypeEncodeId`，`src/module.c:7530-7546`）。
另外还有一个 32 位的「类规格」，把 4 字符名（24 bit）、版本号（5 bit）、
标志位（3 bit）塞进一个整数，专门用于 RDB 序列化。

### 往 key 上挂值

`RM_SetKeyMeta` 会走到底层的 `keyMetaSetMetadata`：

```c
// src/keymeta.c:858-878
kvobj *keyMetaSetMetadata(redisDb *db, kvobj *kv, KeyMetaClassId id, uint64_t metadata) {
    serverAssert(id >= KEY_META_ID_MODULE_FIRST && id <= KEY_META_ID_MODULE_LAST);

    /* Class must be active */
    if (keyMetaClass[id].state != CLASS_STATE_INUSE)
        return NULL;

    /* If metadata already attached, just update it in place. */
    if (kv->metabits & (1u << id)) {
        *kvobjMetaRef(kv, id) = metadata;
        return kv;
    }

    /* We need to grow kv to add a new 8-byte metadata slot. */
    kv = keyMetaReallocKv(db, kv, kv->metabits | (1u << id));

    /* Set new metadata */
    *kvobjMetaRef(kv, id) = metadata;

    return kv;
}
```

**第一次挂上去要重新分配 kvobj**（`keyMetaReallocKv`），
所以 kvobj 的指针会变。模块 API 层用 `moduleKeyUpdateKv` 修正了句柄里的指针：

```c
// src/module.c:4765-4777
int RM_SetKeyMeta(RedisModuleKeyMetaClassId id, RedisModuleKey *key, uint64_t metadata) {
    if ((!key) || !(key->mode & REDISMODULE_WRITE) || (key->kv == NULL))
        return REDISMODULE_ERR;

    kvobj *new_kv = keyMetaSetMetadata(key->db, key->kv, id, metadata);
    if (new_kv == NULL)
        return REDISMODULE_ERR;

    /* Update the key->kv pointer in case it was reallocated */
    moduleKeyUpdateKv(key, new_kv);

    return REDISMODULE_OK;
}
```

注意 `RM_SetKeyMeta` 要求 key 是**以写模式打开**的（`REDISMODULE_WRITE`）——
读模式下挂元数据直接返回 `REDISMODULE_ERR`。
而且注释里明说：第一次挂类可能重新分配 key，**同一 key 的其它打开句柄会失效**。

### 生命周期回调

模块要为每个类提供一组回调，覆盖 key 的生命周期。
内核在 `src/keymeta.c` 里逐个调用：

| 回调 | 什么时候调 | 源码位置 |
| --- | --- | --- |
| `copy` | `COPY`、`RESTORE`、持久化复制 | `src/keymeta.c:177-204` |
| `rename` | `RENAME` | `src/keymeta.c:207-241` |
| `move` | `MOVE`、跨 db 移动 | `src/keymeta.c:244-278` |
| `unlink` | key 被逻辑删除或覆盖（值还没 free） | `src/keymeta.c:291-319` |
| `free` | kvobj 真正释放时 | `src/keymeta.c:332-355` |
| `rdb_save` / `rdb_load` | RDB 存取 | `src/keymeta.c:554-657`、`src/keymeta.c:443-552` |
| `aof_rewrite` | AOF 重写 | `src/keymeta.c:660-694` |
| `defrag` | 内存碎片整理 | 声明了但内核暂未调用 |
| `mem_usage` / `free_effort` | 内存统计与回收 | 声明了但内核暂未调用 |

`copy` 的实现最能说明「回调是可选的」这件事：

```c
// src/keymeta.c:189-203
    int keyMetaId = KEY_META_ID_MODULE_FIRST;
    struct RedisModuleKeyOptCtx ctx = {srcKey, dstKey, srcDbId, dstDbId };
    do {
        if (mbits & 1) {
            serverAssert(keyMetaClass[keyMetaId].state == CLASS_STATE_INUSE);
            /* Copy metadata from kv to temporary storage spec */
            uint64_t tmpMeta = *pMeta--;
            if (tmpMeta != keyMetaClass[keyMetaId].conf.reset_value &&
                keyMetaClass[keyMetaId].conf.copy &&
                keyMetaClass[keyMetaId].conf.copy(&ctx, &tmpMeta))
                kvSpecAddMeta(spec, keyMetaId, tmpMeta);
        }
        mbits >>= 1;
        keyMetaId++;
    } while (mbits != 0);
```

三个条件缺一不可：值不等于 `reset_value`、类提供了 `copy` 回调、
回调返回真（返回假表示「这份元数据不要复制过去」）。
**没提供 `copy` 的类，元数据在 `COPY` 时会静默丢失** —— 这是模块作者要自己权衡的。

`unlink` 与 `free` 的分工写在注释里：

- `unlink` 跑在**值对象真正释放之前**，时机与 `moduleNotifyKeyUnlink()` 一致，
  主线程执行，让模块把 per-key 的元数据从外部索引上摘掉；
- `free` 跑在 kvobj 真正被释放时。

### 持久化：RDB_OPCODE_KEY_META

RDB 里的格式是「先元数据，后类型和值」：

```c
// src/keymeta.c:554-570
/* Save all key metadata to RDB using lazy header writing.
 * We accumulate class data (CLASS_SPEC + VALUE + EOF) in a temporary buffer,
 * counting classes that actually write data. Only if count > 0, we write the
 * opcode and NUM_CLASSES to RDB, followed by the accumulated payload.
 * This avoids writing RDB_OPCODE_KEY_META when no module writes any data.
 *
 * Format:
 *   1B: RDB_OPCODE_KEY_META
 *   ?B: NUM_CLASSES (count of classes that wrote data)
 *   For each class:
 *     4B: CLASS_SPEC (32-bit classSpecEncoded)
 *     ?B: VALUE (from rdb_save callback)
 *     1B: RDB_MODULE_OPCODE_EOF
 *     
  * Returns -1 on error, 0 on success.
 */
int rdbSaveKeyMetadata(rio *rdb, robj *key, kvobj *kv, int dbid) {
```

**「lazy header writing」是关键**：先把各个类的数据写进一个临时缓冲区，
统计有几个类**真的写了数据**，只有 `numClasses > 0` 才写
`RDB_OPCODE_KEY_META` 这个 opcode。
也就是说，**一个字节都没写的类不会出现在 RDB 里**，
`RDB_OPCODE_KEY_META`（`src/rdb.h:106`，值 243）这个 opcode 本身也不会出现。

最终写出去：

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
// src/rdb.c:2476-2492
int rdbResolveKeyType(rio *rdb, int *type, int dbid, kvSpec *spec) {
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
        if (*type == -1) {
            kvSpecCleanup(spec);
            return -1;
        }
    } else if (!rdbIsObjectType(*type)) {
```

注意这个函数名里的 "Resolve"：**元数据 opcode 出现在类型字节之前**，
所以加载器得先看到 `RDB_OPCODE_KEY_META`，把元数据读走，
才知道后面那个字节是真正的对象类型。

类没注册怎么办？看 `rdbLoadKeyMetadata` 的逻辑：类名对不上，
就看类规格里的 `ALLOW_IGNORE` 标志决定是跳过还是报错。
**这就是 `REDISMODULE_META_ALLOW_IGNORE`（`src/redismodule.h:1107`）的用途** ——
一个「元数据可以丢失」的模块，在别的实例上没装它时数据不会读不回来。

AOF 侧走 `keyMetaOnAof`，每个类调自己的 `aof_rewrite` 回调：

```c
// src/keymeta.c:660-676
int keyMetaOnAof(rio *r, robj *key, kvobj *kv, int dbid) {
    /* Skip builtin expire slot if present; no action needed for expire itself. */
    uint64_t *pMeta = ((uint64_t *)kv) - 1;
    if (kv->metabits & KEY_META_MASK_EXPIRE)
        pMeta--;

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

**AOF 重写没有「懒写」机制** —— 每个挂着的类都会被问到一次，
没提供 `aof_rewrite` 回调的类就等于「这个 key 的 AOF 重写会丢东西」。
和 `RedisModule_CreateDataType` 那里「没有 `aof_rewrite` 回调就重写失败」的规矩不同，
这里是**静默跳过**。

### 和模块数据类型的关系

对比一下 15.9 讲的模块数据类型：

| | 模块数据类型（`RM_CreateDataType`） | keymeta 元数据类（`RM_CreateKeyMetaClass`） |
| --- | --- | --- |
| 挂在哪 | 挂在 value 上，一个 key 一个值 | 挂在 **key** 上，与 value 类型无关 |
| 存什么 | 整个值对象 | 一个 8 字节的整数（`uint64_t`） |
| 能存指针吗 | 能，value 可以是任意结构 | 能，8 字节里放指针或句柄 |
| 几个类 | 每个模块一个类型名 | 全实例最多 7 个模块类 |
| RDB | `RDB_OPCODE_MODULE_2` | `RDB_OPCODE_KEY_META`（243） |
| 注册时机 | OnLoad 或启动期 | OnLoad、启动期、或调试开关打开时 |

**8 字节这个限制很实在**：想挂复杂结构，模块得自己用 `RedisModule_Alloc` 分配、
把指针或 ID 塞进这 8 字节，然后自己在 `free` 回调里回收。
框架只管「这个 key 上有一个属于类 3 的 8 字节值」，不管那 8 字节是什么。

## 15.13 本章要点回顾

### 关键要点

1. **脚本机制分三层**：`src/eval.c`（命令层）、`src/script.c`（运行上下文与校验层）、
   `src/script_lua.c`（Lua 引擎层）。Lua 脚本与 Redis Functions **共用中间那层**，
   所以沙箱和校验规则一致，差别只在「代码从哪来」。
2. **脚本的 SHA1 覆盖整个脚本体，包括 shebang 那一行**（`src/eval.c:454`），
   编译时才跳过 shebang（`src/eval.c:472`）。**改 shebang 会改 SHA**，
   「SHA1 是对脚本正文算的」这句话在这棵树里不成立。
3. **没写 shebang 的脚本自动带上 `SCRIPT_FLAG_EVAL_COMPAT_MODE`**（`src/eval.c:326-400`），
   它在 `evalGetCommandFlags` 里直接 return，**几乎所有前置检查都被跳过**（`src/eval.c:404-425`）。
   想让脚本受约束，就必须写 `#!lua flags=...`。
4. **脚本声明的 flag 会在运行时改写命令 flag**（`src/script.c:156-173`）：
   `no-writes` 会去掉 `CMD_WRITE`，没声明 `allow-oom` 会加上 `CMD_DENYOOM`，
   并且 `CMD_MAY_REPLICATE` 一律被清掉。
5. **Lua 沙箱是四张允许表 + 一张拒绝表**（`src/script_lua.c:31-119`），
   全局表用 `__newindex` 元方法拦截写入（`src/script_lua.c:1282-1353`）；
   `lua-enable-deprecated-api` 默认关闭，打开后部分保护会被绕过（`src/script_lua.c:1310-1323`）。
6. **脚本缓存存在 `lctx.lua_scripts` 字典里，键是 40 位 SHA**（`src/eval.c:586-610`）；
   字典里同时存着**原始脚本体**，好让复制和 AOF 把 `EVALSHA` 还原成 `EVAL`。
7. **LRU 淘汰只对 `EVAL` 生效，`SCRIPT LOAD` 不受影响** ——
   `luaScriptsLRUAdd` 开头就是 `if (evalsha) return NULL;`（`src/eval.c:545-561`），
   上限 `LRU_LIST_LENGTH` 是 500。
8. **`FUNCTION LOAD` 有 500 毫秒的硬超时**（`src/functions.c:16`），
   这跟脚本的 `busy-reply-threshold`（默认 5000 毫秒，`src/config.c:4377`）是两套独立机制。
9. **Redis Functions 的库是持久的**：进 RDB（`RDB_OPCODE_FUNCTION2`，值 245，`src/rdb.h:108`），
   AOF 重写时写成 `FUNCTION LOAD`（`src/aof.c:2973-2991`）；
   而 Lua 脚本**重启即失**，只有 RDB/AOF 里被重放的那些会重新出现。
10. **模块命令是运行时动态塞进命令表的**：`RM_CreateCommand` 造出一个代理命令，
    `moduleCreateCommandProxy` 把它 `dictAdd` 到 `server.commands`（`src/module.c:1369-1400`），
    所有模块命令共用一个 `RedisModuleCommandDispatcher`（`src/module.c:1019-1043`）。
    `src/commands.def` 本身是 `utils/generate-command-code.py` 生成的（`src/Makefile:515-516`），
    跟模块命令没关系。
11. **模块内存必须走 `RedisModule_Alloc`**（内部是 `zmalloc_usable`，`src/module.c:561-590`），
    否则不进 `used_memory`。这棵树**没有** `RedisModule_UsedMemory` 这个 API，
    **也没有** `used_memory_modules` 这个 INFO 字段 ——
    网文里「模块可以查自己占了多少内存」的说法在这棵树里不成立。
12. **模块数据类型没有 `aof_rewrite` 回调就会导致 AOF 重写失败**
    （`src/aof.c:2933-2955`），这是硬失败，不是静默跳过。
13. **keymeta 是这棵树的新框架**：共 8 个元数据类，类 0 固定给 TTL，
    类 1..7 给模块（`src/keymeta.h:49-60`），也就是**一个实例最多 7 个模块各占一个类**。
14. **元数据槽位是 8 字节，排在 kvobj 之前**，逆类序排列；
    `kvobj` 里一个字节的 `metabits` 位图标记哪些类有值，
    槽位序号靠 `__builtin_popcount` 算（`src/object.c:29-44`）——
    所以**只有真正挂过东西的类才占位置**。
15. **`reset_value` 是「没挂东西」的哨兵**：内核只在值不等于它时才调回调，
    这一条同时解决了重复 free、哨兵被写进 RDB/AOF、以及模块自己判断状态三个问题。
16. **RDB 里的元数据是懒写的**：只有真正写了数据的类才会被计数，
    一个类都没写就不写 `RDB_OPCODE_KEY_META` 这个 opcode（值 243，`src/rdb.h:106`）。
    但 AOF 重写没有这个机制，没提供 `aof_rewrite` 的类会被静默跳过。
17. **元数据 opcode 出现在对象类型字节之前**，所以加载器要先用
    `rdbResolveKeyType` 把元数据读走，才知道后面那个字节是什么类型（`src/rdb.c:2476-2492`）。
18. **`SCRIPT KILL` 杀不了已经写过东西的脚本**（`src/script.c:345-375`）：
    `scriptKill` 会检查脚本是否已经产生了写操作，一旦写过就返回
    `UNKILLABLE` —— 这是防止脚本被杀了但副作用已经发生。

## 15.14 接下来

这一章讲的是「怎么给 Redis 加功能」。下一章讲的是**「加完功能之后，
线上出问题了怎么找」** —— 听起来是两件事，其实是同一件事的两半：

- **扩展给你的是能力边界**：Lua 沙箱能干什么、模块能改到哪一步、
  你的内存算不算进 `used_memory`。上一章我们花了大篇幅讲这些边界，
  因为**不清楚边界就不知道该往哪边写**。
- **可观测给你的是定位手段**：脚本跑飞了、模块把内存吃满了、
  `used_memory` 涨了但不知道涨在哪 —— 这时候你需要的是
  `INFO memory` / `SLOWLOG` / `LATENCY` 这套工具，而不是源码。

具体的衔接点有三处：

1. **上一章 15.4 讲的 `busy` 状态** —— 脚本超时之后服务器会拒绝一部分命令，
   客户端看到的是 `BUSY` 错误。下一章会讲怎么用 `SLOWLOG` 和 `LATENCY`
   定位到底是哪个脚本、哪次调用跑飞了，以及 `LATENCY` 里
   `script` 事件是怎么采样的。
2. **上一章 15.10 讲的模块内存** —— 模块内存进了 `used_memory`，
   但**没有单独的 section**。下一章 §16.2 会讲
   `used_memory_dataset` 是怎么算出来的，以及怎么把模块内存从
   `used_memory_overhead` 里区分出来。
3. **上一章 15.11 讲的动态命令表** —— 模块命令运行时进 `server.commands`，
   所以 `INFO commandstats` 里会出现模块命令的统计。
   下一章 §16.5 会讲 `commandstats` 的字段口径。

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
| `sha1hex()`：脚本 SHA1 的计算 | `src/eval.c:99-114` |
| `evalCalcFunctionName()`：函数名 `f_<sha1>` 的拼装 | `src/eval.c:298-319` |
| `evalExtractShebangFlags()`：解析 `#!lua flags=...` | `src/eval.c:326-400` |
| `evalGetCommandFlags()`：运行时叠加脚本 flag | `src/eval.c:404-425` |
| `luaCreateFunction()`：编译、注册、进 Lua registry 与脚本字典 | `src/eval.c:447-504` |
| SHA1 覆盖整个脚本体（含 shebang） | `src/eval.c:454` |
| 编译时跳过 shebang 保留换行 | `src/eval.c:472` |
| `luaDeleteFunction()`：脚本从字典中删除 | `src/eval.c:510-529` |
| `LRU_LIST_LENGTH` 与 `luaScriptsLRUAdd()`：LRU 只对 EVAL 生效 | `src/eval.c:545-561` |
| `evalGenericCommand()`：EVAL 的主流程 | `src/eval.c:563-641` |
| 查 Lua registry，找不到时 EVALSHA 回 `-NOSCRIPT` | `src/eval.c:586-610` |
| `evalCommand()`：命令入口 | `src/eval.c:644-652` |
| `scriptCommand()`：`SCRIPT LOAD` 等子命令 | `src/eval.c:682-755` |
| `SCRIPT LOAD` 的实现位置 | `src/eval.c:731` |
| `scripts_flags_def[]`：脚本 flag 名字表 | `src/script.c:23-30` |
| `scriptGetClient()` / `scriptGetCaller()`：引擎客户端与调用者 | `src/script.c:112-120` |
| `scriptInterrupt()`：超时中断脚本 | `src/script.c:125-154` |
| `scriptFlagsToCmdFlags()`：脚本 flag 到命令 flag 的映射 | `src/script.c:156-173` |
| `scriptPrepareForRun()`：运行前的准备与检查 | `src/script.c:176-301` |
| `scriptResetRun()`：运行后的复位 | `src/script.c:304-327` |
| `scriptKill()`：SCRIPT KILL 的各种拒绝条件 | `src/script.c:345-375` |
| `scriptVerifyWriteCommandAllow()`：只读脚本的写检查 | `src/script.c:404-425` |
| `scriptCall()`：执行阶段的七道闸门 | `src/script.c:622-693` |
| `CMD_NOSCRIPT` 检查 | `src/script.c:641-645` |
| `scriptRunCtx` 结构体与运行标志 | `src/script.h:40-59` |
| `SCRIPT_FLAG_*` 定义 | `src/script.h:61-67` |
| Lua 沙箱的四张允许表与拒绝表 | `src/script_lua.c:31-119` |
| `luaProtectedTableError()` / `luaSetErrorMetatable()` | `src/script_lua.c:1254-1280` |
| `luaNewIndexAllowList()`：写全局表的拦截 | `src/script_lua.c:1282-1353` |
| `lua-enable-deprecated-api` 的判断分支 | `src/script_lua.c:1310-1323` |
| `luaSetTableProtectionRecursively()`：只读表保护 | `src/script_lua.c:1358-1383` |
| `luaRegisterRedisAPI()`：`redis.*` 表的注册 | `src/script_lua.c:1449-1539` |
| `redis_math_random()` | `src/script_lua.c:1563` |
| `luaCallFunction()`：真正调用 Lua 函数 | `src/script_lua.c:1659-1745` |
| 计数钩子的安装位置 | `src/script_lua.c:1669` |
| `KEYS` / `ARGV` 全局变量的设置 | `src/script_lua.c:1679-1697` |
| `luaMemory()`：Lua 引擎占用的内存 | `src/script_lua.c:1747` |
| `engine` 结构体：Functions 的引擎抽象 | `src/functions.h:37-74` |
| `LOAD_TIMEOUT_MS` = 500 | `src/functions.c:16` |
| `functionsRegisterEngine()` | `src/functions.c:407-427` |
| `fcallCommandGeneric()`：FCALL 的主流程 | `src/functions.c:619-656` |
| `functionsCreateWithLibraryCtx()`：建库 | `src/functions.c:973-1046` |
| `functionLoadCommand()`：FUNCTION LOAD | `src/functions.c:1053-1087` |
| `luaEngineCreate()` / `luaEngineCall()` | `src/function_lua.c:88-170` |
| `luaEngineLoadHook()` | `src/function_lua.c:68-79` |
| 函数的命名参数处理 | `src/function_lua.c:279` |
| 函数的位置参数处理 | `src/function_lua.c:361` |
| `luaRegisterFunction()` | `src/function_lua.c:403-425` |
| `luaEngineInitEngine()` | `src/function_lua.c:428` |
| `RM_Alloc()` / `RM_TryAlloc()` 等内存接口 | `src/module.c:561-590` |
| `RedisModuleCommandDispatcher()`：模块命令的统一分发 | `src/module.c:1019-1043` |
| `RM_NotifyKeyspaceEvent()` | `src/module.c:10039-10046` |
| `RM_MallocSize()` / `RM_MallocUsableSize()` | `src/module.c:12463-12480` |
| `RM_MallocSizeString()` / `RM_MallocSizeDict()` | `src/module.c:12482-12495` |
| `RM_GetUsedMemoryRatio()` | `src/module.c:12505-12509` |
| `RM_CreateCommand()`：注册模块命令 | `src/module.c:1369-1400` |
| `moduleGetMemUsage()` | `src/module.c:13731-13744` |
| `moduleCreateCommandProxy()`：命令代理的构造 | `src/module.c:1409-1449` |
| 代理命令打上 `CMD_MODULE` 标志 | `src/module.c:1425` |
| `moduleUnregisterCleanup()` | `src/module.c:14117-14127` |
| `moduleLoad()`：`dlopen` 与 `dlsym("RedisModule_OnLoad")` | `src/module.c:14133-14161` |
| `moduleOnLoad()`：调用模块的 `RedisModule_OnLoad` | `src/module.c:14165-14200` |
| `genModulesInfoString()`：模块信息字符串 | `src/module.c:14394-14417` |
| `moduleCommand()`：MODULE 子命令入口 | `src/module.c:15487` |
| `RM_Yield()`：模块命令让出主线程 | `src/module.c:2517-2585` |
| `RM_CreateKeyMetaClass()`：注册元数据类 | `src/module.c:4690-4702` |
| `RM_SetKeyMeta()`：往 key 上挂元数据 | `src/module.c:4765-4777` |
| `moduleTypeEncodeId()`：模块类型名的编码方式 | `src/module.c:7530-7546` |
| `RM_CreateDataType()`：注册模块数据类型 | `src/module.c:7809-7881` |
| 同步通知不能订阅的警告 | `src/module.c:9676-9688` |
| `RM_SubscribeToKeyspaceEvents()` | `src/module.c:9689-9701` |
| `RedisModuleKeyMetaClassConfig` 结构体 | `src/redismodule.h:1102-1121` |
| `REDISMODULE_META_ALLOW_IGNORE` | `src/redismodule.h:1107` |
| `REDISMODULE_KEY_META_VERSION` = 1 | `src/redismodule.h:51` |
| `REDISMODULE_GET_API` 宏 | `src/redismodule.h:1127-1128` |
| `RedisModule_Init()`：按名字取函数指针 | `src/redismodule.h:1544-1562` |
| `RedisModule_CreateKeyMetaClass` 等 keymeta API 声明 | `src/redismodule.h:1536-1539` |
| keymeta 框架的设计说明 | `src/keymeta.h:1-29` |
| 回调函数类型定义 | `src/keymeta.h:63-73` |
| `KEY_META_ID_*` 与掩码定义 | `src/keymeta.h:49-60` |
| `getModuleMetaBits()` | `src/keymeta.h:157-159` |
| `keyMetaClassCreate()`：注册一个类 | `src/keymeta.c:739-752` |
| 分配空闲类 ID | `src/keymeta.c:764-771` |
| `keyMetaClassEncode()`：类名编码 | `src/keymeta.c:89-107` |
| `keyMetaOnCopy()`：COPY 时的回调 | `src/keymeta.c:177-204` |
| `keyMetaOnRename()` | `src/keymeta.c:207-241` |
| `keyMetaOnMove()` | `src/keymeta.c:244-278` |
| `keyMetaOnUnlink()`：逻辑删除时的回调 | `src/keymeta.c:291-319` |
| `keyMetaOnFree()`：真正释放时的回调 | `src/keymeta.c:332-355` |
| `rdbLoadKeyMetadata()`：加载元数据 | `src/keymeta.c:443-552` |
| `rdbSaveKeyMetadata()`：保存元数据（含格式说明） | `src/keymeta.c:554-657` |
| 懒写：只有写了数据的类才计数 | `src/keymeta.c:638-649` |
| `keyMetaOnAof()`：AOF 重写时的回调 | `src/keymeta.c:660-694` |
| `keyMetaSetMetadata()`：挂元数据 | `src/keymeta.c:858-878` |
| `keyMetaReallocKv()`：kvobj 扩容 | `src/keymeta.c:809-853` |
| `kvobjMetaRef()`：槽位定位 | `src/object.c:29-44` |
| kvobj 元数据的内存布局注释 | `src/object.h:45-59` |
| `RDB_OPCODE_KEY_META` = 243 | `src/rdb.h:106` |
| `RDB_OPCODE_FUNCTION2` = 245 | `src/rdb.h:108` |
| 保存 key 元数据的调用点 | `src/rdb.c:1847-1851` |
| `rdbResolveKeyType()`：元数据 opcode 在类型字节之前 | `src/rdb.c:2476-2492` |
| 模块类型对象的 RDB 存取 | `src/rdb.c:1715-1740` |
| `rdbSaveFunctions()`：函数库的 RDB 保存 | `src/rdb.c:1987-2008` |
| 模块类型的 `rdb_load` 调用 | `src/rdb.c:4642` |
| `rewriteModuleObject()`：模块类型的 AOF 重写 | `src/aof.c:2933-2955` |
| `rewriteFunctions()`：函数库的 AOF 重写 | `src/aof.c:2973-2991` |
| `keyMetaOnAof()` 的调用点 | `src/aof.c:3146-3148` |
| `EVAL` / `EVALSHA` / `FCALL` 等命令在命令表中的定义 | `src/commands.def:13667-13672` |
| `commands.def` 的生成规则 | `src/Makefile:515-516` |
| `lua-enable-deprecated-api` 配置项 | `src/config.c:4250` |
| `busy-reply-threshold`（别名 `lua-time-limit`），默认 5000 | `src/config.c:4377` |
| `isInsideYieldingLongCommand()` | `src/server.c:860-862` |
| 共享的 busy 错误回复 | `src/server.c:2297-2303` |
| `populateCommandTable()`：命令表初始化 | `src/server.c:3622-3645` |
| busy 状态下拒绝命令 | `src/server.c:5096-5107` |
| `INFO memory` 段 | `src/server.c:6892-6960` |
| `CMD_MODULE` / `CMD_ALLOW_BUSY` / `CMD_SCRIPT_RUNNER` 标志 | `src/server.h:275`、`src/server.h:298`、`src/server.h:302` |
| `busy_reply_threshold` 等配置字段 | `src/server.h:2804-2807` |
| `server.allow_keymeta_registration` | `src/server.h:2418` |
| unstable 分支的版本号占位符 | `src/version.h:1` |
