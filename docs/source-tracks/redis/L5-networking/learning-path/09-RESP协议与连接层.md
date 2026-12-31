---
description: "RESP2/RESP3 类型标记与 HELLO 3 协商、命令解析路径、addReply 回复原语、输出缓冲三种形态与 client-output-buffer-limit、connection 抽象层、CLIENT_* 状态位、阻塞与 pubsub 共存。"
---

# RESP 协议与连接层

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 从 RESP2/RESP3 的类型标记讲起，一路走到字节如何变成 argv、回复如何拼出来、输出缓冲为什么会让内存涨、connection 抽象层如何挡住 socket/tls/unix 差异、客户端状态位与阻塞/pubsub 的共存。每一条结论都带可核对的 `file:line`。 | 2026-12-03 |

> **读完这篇你能回答这 5 个问题：**
>
> 1. RESP2 和 RESP3 到底差在哪几个字节？服务端怎么知道该用哪一套 —— 是靠客户端发命令，还是靠客户端版本？
> 2. 一条 `SET foo bar` 从 socket 字节流到 `argv[0..2]`，中间经过了哪几个函数？inline 协议为什么还存在，它的安全边界在哪？
> 3. `src/resp_parser.c` 到底是「请求解析器」还是「回复解析器」？为什么它里面找不到 RESP2/RESP3 枚举？
> 4. 客户端不读数据，为什么 Redis 的内存会一路涨？输出缓冲的三种形态分别是什么，默认上限是多少？
> 5. 一个连接上既有 `SUBSCRIBE` 又有普通命令，Redis 怎么区分？阻塞命令（`BLPOP`）又是怎么和普通请求共存的？
>
> **本文不讨论什么：**
>
> - **事件循环本身与 IO 多线程**（`src/ae.c` / `src/iothread.c`）：本文只讲「字节怎么进来、回复怎么出去」，多路复用和线程模型留给 [10 事件循环与 IO 多线程](./10-事件循环与IO多线程.md)。
> - **命令的查找、鉴权与执行**：`processCommand()` 之后的事见第 08 篇。
> - **持久化与复制**：输出缓冲的副本共享机制只点到为止，复制链路见第 11、12 篇。
>
> 本文所有行号基于 `/work/ai/cwork/redis`，分支 `unstable`，
> `git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55fc`，
> 核对时间：2026-12-04。
>
> **版本号为什么是 `255.255.255`**：`src/version.h:REDIS_VERSION` 是 unstable 分支的占位符，
> 真实发布号在切稳定分支时人工改写。认准 `git describe --tags` 的结果，
> 别拿 `INFO` 里的 `redis_version` 当版本。

## 9.1 RESP 是什么

这一节回答「RESP 是什么、RESP2 和 RESP3 差在哪、协议版本是怎么谈定的」。

RESP（REdis Serialization Protocol）是一种**二进制安全**的行协议：每种数据类型由一个首字节标记，后面跟长度或内容，全部以 `\r\n` 结尾。它同时是「人类可读」的 —— 你用 `redis-cli` 手敲也能看懂服务器回了什么。

RESP2 有 5 种类型。RESP3 在这 5 种之外加了 9 种，类型标记一共有 14 个：

| 类型标记 | 含义 | 编码方式 | RESP2 | RESP3 |
| --- | --- | --- | --- | --- |
| `+` | 简单字符串 | `+OK\r\n`，内容不得含 CR/LF | 有 | 有 |
| `-` | 错误 | `-ERR unknown command\r\n`，`ERR` 是错误码 | 有 | 有 |
| `:` | 整数 | `:1000\r\n` | 有 | 有 |
| `$` | Bulk String | `$3\r\nfoo\r\n`；长度 `-1` 表示 null | 有 | 有 |
| `*` | 数组 | `*2\r\n$3\r\nfoo\r\n:1\r\n`；`-1` 表示 null array | 有 | 有 |
| `%` | Map | `%2\r\n$3\r\nfoo\r\n:1\r\n$3\r\nbar\r\n:2\r\n` | 无 | 有 |
| `~` | Set | `~2\r\n$3\r\nfoo\r\n$3\r\nbar\r\n` | 无 | 有 |
| `_` | Null | `_\r\n` | 无 | 有 |
| `#` | Boolean | `#t\r\n` / `#f\r\n` | 无 | 有 |
| `,` | Double | `,3.14\r\n` | 无 | 有 |
| `(` | Big Number | `(3492890328409238509324850943850943825024385\r\n` | 无 | 有 |
| `=` | Verbatim String | `=10\r\ntxt:hello world` | 无 | 有 |
| `\|` | Attribute | `\|1\r\n$4\r\nttl\r\n:3600\r\n` | 无 | 有 |
| `>` | Push | `>3\r\n$7\r\nmessage\r\n$3\r\nfoo\r\n$5\r\nhello\r\n` | 无 | 有 |

**协议版本是「协商」出来的，不是「猜」出来的。** 服务端不猜客户端能力；它默认按 RESP2 回话，只有客户端显式发 `HELLO 3`，服务端才把这个连接的回复格式切到 RESP3。

切换点在 `helloCommand()`（`src/networking.c:helloCommand`）：`HELLO` 的第一个参数是协议版本，只接受 2 和 3：

```c
// src/networking.c:5114-5117
        if (ver < 2 || ver > 3) {
            addReplyError(c,"-NOPROTO unsupported protocol version");
            return;
        }
```

真正生效的是 `src/networking.c:helloCommand` 那一行 `if (ver) c->resp = ver;`。`c->resp` 是客户端结构体上的一个整数字段（`src/server.h:resp`，注释写着 `RESP protocol version. Can be 2 or 3.`），服务端所有 `addReply*` 函数都靠它决定输出前缀。

新连接的默认值来自配置项 `client-default-resp`（`src/config.c:static_configs`），默认 **2**，范围 2–3，且是 `IMMUTABLE_CONFIG`。另外 `createClient()` 里在没有 `LOG_REQ_RES` 编译开关时直接写死 `c->resp = 2`（`src/networking.c:createClient`）。

**老客户端完全不受影响**：不发 `HELLO` 的客户端，`c->resp` 一直是 2，服务端走 RESP2 分支；而且 RESP2 分支不是「报错」，而是**降级**（例如 map 变成扁平数组，详见 9.4）。这就是为什么 Redis 7 引入 RESP3 时不需要客户端配合升级。

## 9.2 一条命令是怎么被解析出来的

这一节回答「一串字节是怎么变成 `argv[]` 的」，并说清 inline 协议为什么还存在、它的安全边界在哪。

整条路径是：`readQueryFromClient()`（`src/networking.c:readQueryFromClient`）读字节 → 追加进 `c->querybuf` → `processInputBuffer()`（`src/networking.c:processInputBuffer`）分派到 `processInlineBuffer()`（`src/networking.c:processInlineBuffer`，inline 协议）或 `processMultibulkBuffer()`（`src/networking.c:processMultibulkBuffer`，RESP 协议）→ `processCommandAndResetClient()`（`src/networking.c:processCommandAndResetClient`）。

### 9.2.1 分派点：第一个字节是不是 `*`

`processInputBuffer()` 是一个大循环：只要 `querybuf` 里还有未消费的字节，就继续解析。循环开头有几道「立即中止」的检查（`CLIENT_BLOCKED`、`CLIENT_PENDING_COMMAND`、`CLIENT_CLOSE_AFTER_REPLY` 等），然后进入内层解析循环。

分派就发生在内层循环里 —— 只看 `querybuf` 当前字节是不是 `*`：

```c
// src/networking.c:3896-3906
        while (parse_more && c->pending_cmds.ready_len < lookahead &&
               c->querybuf && c->qb_pos < sdslen(c->querybuf))
        {
            /* Determine request type when unknown. */
            if (!c->reqtype) {
                if (c->querybuf[c->qb_pos] == '*') {
                    c->reqtype = PROTO_REQ_MULTIBULK;
                } else {
                    c->reqtype = PROTO_REQ_INLINE;
                }
            }
```

两个常量定义在 `src/server.h:PROTO_REQ_INLINE`：`PROTO_REQ_INLINE 1` 与 `PROTO_REQ_MULTIBULK 2`。

注意 `c->reqtype` 是**粘住**的：一旦判定成某一种类型，后续同一条连接上的命令都按同一种解析。这不是 bug —— 一个客户端不会在同一个连接上混用两种协议。

### 9.2.2 inline 协议：为了兼容 telnet 手敲命令

inline 协议就是「一行一条命令」，用空格分隔参数 —— 比如在 telnet 里敲一行 `PING`，服务器回一行 `+OK`。

`redis-cli` 走的是 RESP 协议，所以 inline 协议只在你手敲、或用 `nc` 调试时才出现。它之所以还留着，是因为几十年前 Redis 出生时根本没有别的客户端，telnet 是标准调试手段；删掉它会破坏一大批运维习惯。

代价是**安全边界必须收紧**。`processInlineBuffer()` 的实现（节选）：

```c
// src/networking.c:3277-3299
    /* Search for end of line */
    newline = strchr(c->querybuf+c->qb_pos,'\n');

    /* Nothing to do without a \r\n */
    if (newline == NULL) {
        if (sdslen(c->querybuf)-c->qb_pos > PROTO_INLINE_MAX_SIZE) {
            pcmd->read_error = CLIENT_READ_TOO_BIG_INLINE_REQUEST;
        }
        return C_ERR;
    }

    /* Handle the \r\n case. */
    if (newline != c->querybuf+c->qb_pos && *(newline-1) == '\r')
        newline--, linefeed_chars++;

    /* Split the input buffer up to the \r\n */
    querylen = newline-(c->querybuf+c->qb_pos);
    aux = sdsnewlen(c->querybuf+c->qb_pos,querylen);
    argv = sdssplitargs(aux,&argc);
    sdsfree(aux);
    if (argv == NULL) {
        pcmd->read_error = CLIENT_READ_UNBALANCED_QUOTES;
        return C_ERR;
```

从这段代码能读出 inline 的全部限制：

| 限制 | 触发条件 | 错误码 | 出处 |
| --- | --- | --- | --- |
| 单行长度上限 64KB | 缓冲区里找不到 `\n` 且已超长 | `CLIENT_READ_TOO_BIG_INLINE_REQUEST` | `src/networking.c:processInlineBuffer` |
| 引号必须配对 | `sdssplitargs()` 解析失败 | `CLIENT_READ_UNBALANCED_QUOTES` | 同上 |
| 一条命令只能一行 | 第一个 `\n` 之后的内容留给下一条命令 | — | 同上 |
| 主从复制链路禁用 | 主库收到主节点的 inline 命令 | `CLIENT_READ_MASTER_USING_INLINE_PROTOCOL` | `processInlineBuffer`、`src/networking.c:handleClientReadError` |

`PROTO_INLINE_MAX_SIZE` 定义在 `src/server.h:PROTO_INLINE_MAX_SIZE`，值是 `(1024*64)`。

最后一条尤其值得注意：复制链路上的 inline 命令会被当成「流损坏」（日志里写的是 `Master using the inline protocol. Desync?`），直接断开。理由很实在 —— 复制协议是机器对机器的，容错率为零。

### 9.2.3 RESP 路径：processMultibulkBuffer

`processMultibulkBuffer()` 解析 `*<元素数>\r\n` 开头的一批 bulk。函数头注释（`src/networking.c:processMultibulkBuffer`）明确写了这个函数**只在** `processInputBuffer()` 判定为 RESP 格式时才被调用。

它逐层做了这些校验：

| 校验 | 错误码 | 出处 |
| --- | --- | --- |
| 元素个数上限 `INT_MAX` | `CLIENT_READ_INVALID_MULTIBUCK_LENGTH` | `src/networking.c:processMultibulkBuffer` |
| 未认证时元素个数 ≤ 10 | `CLIENT_READ_UNAUTH_MBULK_COUNT` | 同上 |
| 单个 bulk 长度 ≤ `server.proto_max_bulk_len` | `CLIENT_READ_INVALID_BUCK_LENGTH` | 同上 |
| 未认证时单个 bulk ≤ 16384 | `CLIENT_READ_UNAUTH_BUCK_LENGTH` | 同上 |
| 长度串本身过长 | `CLIENT_READ_TOO_BIG_BUCK_COUNT_STRING` | 同上 |
| 参数必须以 `$` 开头 | `CLIENT_READ_EXPECTED_DOLLAR` | 同上 |

错误码常量集中在 `src/server.h:CLIENT_READ_TOO_BIG_INLINE_REQUEST`。

「未认证时限制更严」这个设计在 `processInputBuffer()` 开头有一句注释解释（`src/networking.c:processInputBuffer`）：未认证连接的 `lookahead` 被强制设为 1，因为 `AUTH` 会影响后续命令的处理方式，多路解析未认证命令容易出岔子。

还有一个和内存有关的常量：`PROTO_MBULK_BIG_ARG`（`src/server.h:PROTO_MBULK_BIG_ARG`）= 32KB。单个参数超过它时，`readQueryFromClient()` 不再把它塞进 `querybuf`，而是单独 `malloc` 一块（`src/networking.c:readQueryFromClient`），避免为一个巨大参数把整个查询缓冲撑爆。

## 9.3 这棵树换了新的 RESP 解析器

这一节回答「`src/resp_parser.c` 到底是干什么的」，并且要点名三个**在这棵树里根本不存在**的名字。

先给结论：**`src/resp_parser.c` 是「回复」解析器，不是「请求」解析器。** 它解析的是 Redis **返回**给调用方的数据，服务的对象是 `RM_Call`（模块 API）和 Lua 的 `redis.call()`。

文件头注释（`src/resp_parser.c`）说得很直白：

> A RESP parser for parsing replies returned by RM_Call or Lua's 'redis.call()'.
>
> NOTE: This parser is designed to only handle replies generated by Redis itself. It does not perform many required validations and thus NOT SAFE FOR PARSING USER INPUT.

**最后那句是重点**：这个解析器不做输入校验，绝不能拿去解析客户端发来的数据。请求解析走的是完全不同的代码路径（9.2 节那套）。

### 9.3.1 入口是 parseReply，用回调而不是枚举

```c
// src/resp_parser.c:187-206
/* Parse a reply pointed to by parser->curr_location. */
int parseReply(ReplyParser *parser, void *p_ctx) {
    switch (parser->curr_location[0]) {
        case '$': return parseBulk(parser, p_ctx);
        case '+': return parseSimpleString(parser, p_ctx);
        case '-': return parseError(parser, p_ctx);
        case ':': return parseLong(parser, p_ctx);
        case '*': return parseArray(parser, p_ctx);
        case '~': return parseSet(parser, p_ctx);
        case '%': return parseMap(parser, p_ctx);
        case '#': return parseBool(parser, p_ctx);
        case ',': return parseDouble(parser, p_ctx);
        case '_': return parseNull(parser, p_ctx);
        case '(': return parseBigNumber(parser, p_ctx);
        case '=': return parseVerbatimString(parser, p_ctx);
        case '|': return parseAttributes(parser, p_ctx);
        default: if (parser->callbacks.error) parser->callbacks.error(p_ctx);
    }
    return C_ERR;
}
```

入口按**首字节**分派到 13 个 `parseXxx()` 函数，每个函数做完自己的活就调**用户注册的回调**。回调结构体 `ReplyParserCallbacks` 定义在 `src/resp_parser.h:ReplyParserCallbacks`，一共 19 个函数指针：

| 回调 | 何时触发 |
| --- | --- |
| `simple_str_callback` / `error_callback` / `long_callback` | 读到 `+` / `-` / `:` |
| `bulk_string_callback` / `null_bulk_string_callback` | 读到 `$`（长度为 -1 时走 null） |
| `array_callback` / `null_array_callback` / `set_callback` / `map_callback` | 读到 `*` / `*`（长度为 -1） / `~` / `%` |
| `bool_callback` / `double_callback` / `null_callback` | 读到 `#` / `,` / `_` |
| `big_number_callback` / `verbatim_string_callback` / `attribute_callback` | 读到 `(` / `=` / `\|` |
| `error` | 遇到不认识的类型标记 |

**没有枚举**。所以在这个树里 grep `RESP2`、`RESP3`、`respGetReplyType`、`respParse` 是零命中 —— 不是行号写错了，是这些东西压根不存在。

### 9.3.2 集合类型的「续解析」由调用方负责

这是 `parseReply` 设计和普通递归下降解析器最大的区别。`array_callback` / `set_callback` / `map_callback` / `attribute_callback` 的签名里带着 `struct ReplyParser *parser`（`src/resp_parser.h:array_callback`、`src/resp_parser.h:set_callback`、`src/resp_parser.h:map_callback`、`src/resp_parser.h:attribute_callback`），头文件注释（`src/resp_parser.h:ReplyParserCallbacks`）解释了这意味着什么：

> These callbacks need to continue parsing by calling parseReply a number of times, according to the supplied length.

也就是说：解析器读到 `*3\r\n` 时，只告诉你「接下来有 3 个元素」，**然后就把控制权交给你**；你自己决定要不要再调一次 `parseReply()` 解析第 1 个元素、解析完再调一次解析第 2 个……整个过程是单遍、无栈、由调用方驱动的。

解析器本身只有两个字段（`src/resp_parser.h:ReplyParser`）：一个游标 `curr_location`，一整个回调表。

### 9.3.3 RESP2/RESP3 在哪里区分

不在解析器里，在**回复生成端**。`c->resp` 字段（`src/server.h:resp`）被每一个 `addReply*` 函数读：

```c
// src/networking.c:1291-1327
void addReplyMapLen(client *c, long length) {
    int prefix = c->resp == 2 ? '*' : '%';
    if (c->resp == 2) length *= 2;
    addReplyAggregateLen(c,length,prefix);
}

void addReplySetLen(client *c, long length) {
    int prefix = c->resp == 2 ? '*' : '~';
    addReplyAggregateLen(c,length,prefix);
}

void addReplyAttributeLen(client *c, long length) {
    serverAssert(c->resp >= 3);
    addReplyAggregateLen(c,length,'|');
}

void addReplyPushLen(client *c, long length) {
    serverAssert(c->resp >= 3);
    serverAssertWithInfo(c, NULL, c->flags & CLIENT_PUSHING);
    addReplyAggregateLen(c,length,'>');
}

void addReplyNull(client *c) {
    if (c->resp == 2) {
        addReplyProto(c,"$-1\r\n",5);
    } else {
        addReplyProto(c,"_\r\n",3);
    }
}

void addReplyBool(client *c, int b) {
    if (c->resp == 2) {
        addReply(c, b ? shared.cone : shared.czero);
    } else {
        addReplyProto(c, b ? "#t\r\n" : "#f\r\n",4);
    }
}
```

这一段是全文最值得反复看的地方：**每个原语都要回答两个问题** —— RESP3 用什么标记，RESP2 用什么标记等价物。RESP2 没有 map，map 就退化成「长度翻倍的数组」（`length *= 2`）；RESP2 没有布尔，布尔就退化成 `:1\r\n` / `:0\r\n`；RESP2 没有 null，null 就退化成 `$-1`。

`addReplyAttributeLen()` 和 `addReplyPushLen()` 更狠 —— 它们直接 `serverAssert(c->resp >= 3)`。RESP2 连接上根本到不了这里。

## 9.4 回复是怎么拼出来的

这一节回答「命令实现该怎么写回复」。

所有回复最终都收敛到两个函数：`addReplyProto()`（`src/networking.c:addReplyProto`，最底层，什么字节都往里塞）和 `addReply()`（`src/networking.c:addReply`，按 `robj` 的编码分派）。再往下才是缓冲区管理（9.5 节）。两者的第一行都是 `if (_prepareClientToWrite(c) != C_OK) return;` —— 先确认这个客户端还允许写，再动缓冲区。

### 9.4.1 原语对照表

命令实现里最常用的十几个原语（都在 `src/networking.c`）：

| 原语 | RESP2 输出 | RESP3 输出 | 什么时候用 |
| --- | --- | --- | --- |
| `addReplyBulk(c, obj)` | `$<len>\r\n<bytes>\r\n` | 同左 | 回一个二进制安全的字符串对象 |
| `addReplyBulkCBuffer(c, p, len)` | 同上 | 同上 | 回一段 C 缓冲区；**payload 按引用传，不拷贝** |
| `addReplyBulkCString(c, s)` | 同上 | 同上 | 回一个 C 字符串常量；`s` 为 NULL 时自动变成 null |
| `addReplyBulkSds(c, s)` | 同上 | 同上 | 回一个 sds，**函数会接管并释放它** |
| `addReplyLongLong(c, ll)` | `:<ll>\r\n` | 同左 | 回整数；0 和 1 走共享对象 |
| `addReplyDouble(c, d)` | `$<len>\r\n<数字>\r\n` | `,<数字>\r\n` | 回浮点数 |
| `addReplyBool(c, b)` | `:1\r\n` / `:0\r\n` | `#t` / `#f` | 回布尔 |
| `addReplyNull(c)` | `$-1\r\n` | `_\r\n` | 回一个 null 值 |
| `addReplyNullArray(c)` | `*-1\r\n` | `_\r\n` | 回一个 null 数组 |
| `addReplyArrayLen(c, len)` | `*<len>\r\n` | 同左 | **数组开始**，后面跟 len 个元素 |
| `addReplyMapLen(c, len)` | `*<len*2>\r\n` | `%<len>\r\n` | **map 开始**，后面跟 len 对键值 |
| `addReplySetLen(c, len)` | `*<len>\r\n` | `~<len>\r\n` | **set 开始** |
| `addReplyAttributeLen(c, len)` | 不支持（断言失败） | `\|<len>\r\n` | **attribute 开始**，RESP3 专有 |
| `addReplyPushLen(c, len)` | 不支持（断言失败） | `><len>\r\n` | **push 开始**，RESP3 专有 |
| `addReplyVerbatim(c, s, len, ext)` | `$<len>\r\n<s>\r\n` | `=<len>\r\n<ext>:<s>\r\n` | 回带格式标记的字符串，`ext` 是 3 字符扩展名 |
| `addReplyStatus(c, s)` | `+<s>\r\n` | 同左 | 回状态行（`OK`、`PONG`） |
| `addReplyError(c, err)` | `-<err>\r\n` | 同左 | 回错误；不带错误码时自动补 `-ERR ` |
| `addReplyProto(c, s, len)` | 原样字节 | 原样字节 | 兜底：自己拼协议 |

三个需要额外留意的细节：

1. **`addReplyBulkCBuffer` 不拷贝 payload**。它的注释（`src/networking.c:addReplyBulkCBuffer`）写得很清楚：把 `$<len>\r\n` 头在栈上拼好，然后把「头 + payload + 尾部 CRLF」三段当成一个批次追加；payload 是**按引用**交出去的，不复制到临时缓冲区。代价是调用方必须保证 payload 在回复发出之前有效。
2. **`addReplyMapLen` 在 RESP2 下长度翻倍**（`src/networking.c:addReplyMapLen`），因为 RESP2 客户端只认数组，map 只能摊平成 `[k1,v1,k2,v2,...]`。
3. **`addReplyBulkSds` 接管 sds 的所有权**（`src/networking.c:addReplyBulkSds`），传进去就别再 `sdsfree` 了。

### 9.4.2 一个完整的例子：`HELLO 3` 的回复

`helloCommand()` 的回复就是一个现成的 RESP3 map（`src/networking.c:helloCommand` 起）：

```c
// src/networking.c:5174-5184
    addReplyMapLen(c,6 + !server.sentinel_mode);

    ADD_REPLY_BULK_CBUFFER_STRING_CONSTANT(c,"server");
    ADD_REPLY_BULK_CBUFFER_STRING_CONSTANT(c,"redis");

    ADD_REPLY_BULK_CBUFFER_STRING_CONSTANT(c,"version");
    ADD_REPLY_BULK_CBUFFER_STRING_CONSTANT(c,REDIS_VERSION);

    ADD_REPLY_BULK_CBUFFER_STRING_CONSTANT(c,"proto");

    addReplyLongLong(c,c->resp);
```

注意最后一句 `addReplyLongLong(c, c->resp)` —— **服务器在回复里告诉你它现在按哪个协议说话**。这就是「协商」的完整闭环：客户端发 `HELLO 3` → 服务器切到 RESP3 → 服务器在回复里回一个 `proto: 3` 字段。

## 9.5 输出缓冲：三种形态

这一节回答「回复在内存里长什么样」以及「为什么客户端不读数据，Redis 内存就会涨」。

### 9.5.1 三种形态

一个客户端的输出回复有三种物理形态，按「先来先占」的顺序出现：

| 形态 | 位置 | 容量 | 何时使用 |
| --- | --- | --- | --- |
| **固定静态缓冲** | `c->buf` + `c->bufpos` | 固定 16KB | 回复总量 ≤ 16KB 时，全部塞在这里，**零额外分配** |
| **可变大缓冲** | `list` 的**最后一个** `clientReplyBlock` | 按需 `zrealloc` | 静态缓冲满了，新数据先尝试追加到 list 尾块 |
| **链式块** | `list *reply` | 无上限 | 尾块也放不下时，新开一个块挂到 list 尾部 |

静态缓冲在 `createClient()` 里一次性分配：`c->buf = zmalloc_usable(PROTO_REPLY_CHUNK_BYTES, &c->buf_usable_size);`（`src/networking.c:createClient`）。`PROTO_REPLY_CHUNK_BYTES` 定义在 `src/server.h:PROTO_REPLY_CHUNK_BYTES`，值是 `(16*1024)`。

往静态缓冲写的代码（`src/networking.c:_addReplyPayloadToBuffer`）：

```c
// src/networking.c:477-496
static size_t _addReplyPayloadToBuffer(client *c, const void *payload, size_t len, uint8_t payload_type) {
    /* If there already are entries in the reply list, we cannot
     * add anything more to the static buffer. */
    if (listLength(c->reply) > 0) return 0;

    size_t available = c->buf_usable_size - c->bufpos;
    size_t reply_len = min(available, len);
    if (c->buf_encoded) {
        if (!tryAddPayload(c, c->buf, &c->bufpos, c->buf_usable_size, payload_type, payload, len))
            return 0;
        reply_len = len;
    } else {
        memcpy(c->buf + c->bufpos, payload, reply_len);
        c->bufpos+=reply_len;
    }

    /* We update the buffer peak after appending the reply to the buffer */
    if (c->buf_peak < (size_t)c->bufpos) c->buf_peak = (size_t)c->bufpos;
    return reply_len;
}
```

第一行就是关键规则：**只要 list 里已经有东西了，静态缓冲就作废**，后续数据全部进 list。这也解释了为什么静态缓冲能省掉大量分配 —— 一条命令的完整回复（`+OK\r\n` 之类）几乎总是能一次塞进 16KB。

list 里的节点类型定义在 `src/server.h:clientReplyBlock`：

```c
// src/server.h:1210-1216
/* This structure is used in order to represent the output buffer of a client,
 * which is actually a linked list of blocks like that, that is: client->reply. */
typedef struct clientReplyBlock {
    size_t size, used;
    char buf_encoded;
    char buf[];
} clientReplyBlock;
```

新块至少按 `PROTO_REPLY_CHUNK_BYTES`（16KB）分配（`src/networking.c:_addReplyPayloadToList`）；尾块用完之后，`trimReplyUnusedTailSpace()` 会尝试把「剩余空闲超过 1/4 且已用部分小于 16KB」的尾块 `zrealloc` 缩小（`src/networking.c:trimReplyUnusedTailSpace`）—— 这是「可变大缓冲」那一种形态的来龙去脉。

客户端侧的字段（`src/server.h:client`）：

| 字段 | 含义 |
| --- | --- |
| `list *reply` | 回复块链表 |
| `unsigned long long reply_bytes` | list 里所有块的字节总数 |
| `unsigned long long reply_bytes_shared` | 其中与键空间对象共享、不独占的字节 |
| `unsigned long long reply_bytes_unshared` | 纯属于本客户端的字节 |
| `list *deferred_reply_errors` | 模块线程安全上下文用的延迟错误 |

### 9.5.2 写出去：writeToClient 与 clientHasPendingReplies

「还有没有没写出去的东西」由 `clientHasPendingReplies()` 判断（`src/networking.c:clientHasPendingReplies`）。对普通客户端，判据只有一行：

```c
// src/networking.c:1663-1664
static inline int _clientHasPendingRepliesNonSlave(client *c) {
    return c->bufpos || listLength(c->reply);
```

对副本客户端走 `_clientHasPendingRepliesSlave()`（`src/networking.c:_clientHasPendingRepliesSlave`），因为副本的数据走全局共享复制缓冲，不走自己的 `c->buf` / `c->reply`。

真正的写操作是 `writeToClient()`（`src/networking.c:writeToClient`），开头几行：

```c
// src/networking.c:2971-2977
int writeToClient(client *c, int handler_installed) {
    if (!(c->io_flags & CLIENT_IO_WRITE_ENABLED)) return C_OK;
    /* Update the number of writes of io threads on server */
    atomicIncr(IOThreads[c->running_tid].io_writes_processed, 1);

    ssize_t nwritten = 0, totwritten = 0;
    const int is_slave = clientTypeIsSlave(c);
```

函数体分成两支：副本客户端走 `_writeToClientSlave()`，其余走 `_writeToClientNonSlave()`，两边都是「循环写，直到没有待发数据」——副本那一支还特意注释了「尽量多发，否则复制缓冲会无限膨胀」。

调用方有两处：写事件回调 `sendReplyToClient()`（`src/networking.c:sendReplyToClient`，内部就一句 `writeToClient(c,1);`），以及 beforeSleep 阶段的 `handleClientsWithPendingWrites()`（`src/networking.c:handleClientsWithPendingWrites`，在 `beforeSleep()` 和 `src/server.c:beforeSleep` 被调用）。后者是「回复已经在缓冲区里，但还没装上可写事件」的那批客户端 —— 装事件 handler 要一次 syscall，能省一次是一次。

### 9.5.3 默认无上限：client-output-buffer-limit

**这是「客户端不读 → 内存涨」的根源。** 默认配置在这棵树里是（`src/config.c:clientBufferLimitsDefaults`）：

```c
// src/config.c:184-188
clientBufferLimitsConfig clientBufferLimitsDefaults[CLIENT_TYPE_OBUF_COUNT] = {
    {0, 0, 0}, /* normal */
    {1024*1024*256, 1024*1024*64, 60}, /* slave */
    {1024*1024*32, 1024*1024*8, 60}  /* pubsub */
};
```

三个字段依次是 `{hard_limit_bytes, soft_limit_bytes, soft_limit_seconds}`（结构体定义在 `src/server.h:clientBufferLimitsConfig`）。读法：

| 客户端类别 | 硬上限 | 软上限 | 软上限持续时间 |
| --- | --- | --- | --- |
| **普通客户端** | **0（无上限）** | **0（无上限）** | — |
| 副本 | 256MB | 64MB | 60 秒 |
| Pub/Sub | 32MB | 8MB | 60 秒 |

**普通客户端的输出缓冲默认没有任何上限。** `closeClientOnOutputBufferLimitReached()`（`src/networking.c:closeClientOnOutputBufferLimitReached`）里的判定是「硬上限非 0 且已用 ≥ 硬上限」或「软上限非 0 且已用 ≥ 软上限且持续够久」；普通客户端两个上限都是 0，所以永远不成立。

这意味着：一个只 `SUBSCRIBE` 而从不读消息的客户端（RESP2 的 pubsub 客户端尤其容易踩），或者一个发了个 `KEYS *` 拿到一百万条记录却卡住不读的客户端，Redis 会**一直给它攒内存**，直到 `maxmemory` 触发淘汰或者 OOM。要防这个，线上常见做法是显式设置：

```
client-output-buffer-limit normal 0 0 0
client-output-buffer-limit pubsub 32mb 8mb 60
```

顺带说清三个阈值的区别：**硬上限**是「立刻断开」，**软上限**是「持续超过 N 秒才断开」（给客户端一个自己回头的机会）。判定代码在 `src/networking.c:checkClientOutputBufferLimits`。

## 9.6 连接层：一层抽象挡住了 socket 差异

这一节回答「TCP / TLS / Unix socket 三种连接，Redis 是怎么用一套代码同时支持它们的」。

### 9.6.1 类型名与实现名的错位

连接类型的**名字**是字符串常量，定义在 `src/connection.h:CONN_TYPE_SOCKET`：

```c
// src/connection.h:40-43
#define CONN_TYPE_SOCKET            "tcp"
#define CONN_TYPE_UNIX              "unix"
#define CONN_TYPE_TLS               "tls"
#define CONN_TYPE_MAX               8           /* 8 is enough to be extendable */
```

**但每个实现文件里的静态变量叫 `CT_Socket` / `CT_TLS` / `CT_Unix`** —— 也就是说「类型名」和「类型变量名」对不上：

| 协议 | 连接类型字符串 | `ConnectionType` 变量 | 实现文件 |
| --- | --- | --- | --- |
| TCP | `CONN_TYPE_SOCKET` = `"tcp"` | `CT_Socket` | `src/socket.c:CT_Socket` |
| TLS | `CONN_TYPE_TLS` = `"tls"` | `CT_TLS` | `src/tls.c:CT_TLS` |
| Unix socket | `CONN_TYPE_UNIX` = `"unix"` | `CT_Unix` | `src/unix.c:CT_Unix` |

这个错位很容易坑人：你在 `src/socket.c` 里 grep `CT_Socket` 能找到 3 处（`CT_Socket` 的前置声明、`src/socket.c:connCreateSocket` 的赋值、`src/socket.c:CT_Socket` 的定义），但 grep `CONN_TYPE_SOCKET` 在 `src/socket.c` 里**零命中** —— 因为 `socket.c` 用的是结构体变量，而不是那个字符串宏。写模块或者改连接层时，这两套名字必须分清。

### 9.6.2 ConnectionType 是一张函数表

`ConnectionType`（`src/connection.h:ConnectionType`）是一个纯函数指针结构体，每种连接类型填一张表。核心字段：

| 字段组 | 成员 | 用途 |
| --- | --- | --- |
| 基本信息 | `get_type` | 返回上面那个字符串常量 |
| 生命周期 | `init` / `cleanup` / `configure` | 注册时自动调 `init`（`src/connection.c:connTypeRegister`） |
| 事件 | `ae_handler` / `accept_handler` | 挂到 ae 上的回调 |
| 地址 | `addr` / `is_local` | 取对端地址、判断是否本地 |
| 建立 | `conn_create` / `conn_create_accepted` / `connect` / `blocking_connect` / `accept` / `shutdown` / `close` | 生命周期 |
| IO | `write` / `writev` / `read` / `set_write_handler` / `set_read_handler` / `get_last_error` / `sync_write` / `sync_read` / `sync_readline` | 收发 |
| 事件循环 | `unbind_event_loop` / `rebind_event_loop` | 客户端在主线程和 IO 线程之间迁移时用 |
| 杂项 | `has_pending_data` / `process_pending_data` / `get_peer_cert` / `get_peer_username` / `set_verify_name` | TLS 证书、部分读等 |

`struct connection`（`src/connection.h:connection`）本身很薄：一个 `ConnectionType *type` 指针、一堆状态字段、三个回调指针（`conn_handler` / `write_handler` / `read_handler`）和一个 `struct aeEventLoop *el`。

上层通过 `src/connection.h` 里的内联包装调用，不需要碰 vtable：

| 包装函数 | 说明 |
| --- | --- |
| `connCreate(el, ct)` | 转发到 `ct->conn_create(el)` |
| `connCreateAccepted(el, ct, fd, priv)` | 转发到 `ct->conn_create_accepted` |
| `connAccept(conn, handler)` | 转发到 `ct->accept` |
| `connRead(conn, buf, len)` | 转发到 `ct->read` |
| `connWrite(conn, data, len)` | 转发到 `ct->write` |
| `connClose(conn)` | 转发到 `ct->close` |
| `connSetReadHandler(conn, func)` | 转发到 `ct->set_read_handler` |
| `connSetWriteHandler(conn, func)` | 转发到 `ct->set_write_handler` |
| `connGetType(conn)` | 转发到 `ct->get_type` |

`connRead()` 上面的注释（`src/connection.h:connRead`）交代了语义：行为和 `read(2)` 一样，可能短读；返回 0 表示连接已关闭，返回 -1 表示出错，**调用方不要依赖 errno**，要判断状态请用 `connGetState()`。

### 9.6.3 三种实现各写了一张表

以 TCP 为例，`connCreateSocket()` 分配一个 `connection`，然后 `conn->type = &CT_Socket`（`src/socket.c:connCreateSocket`）把类型指到自己的表上。

`CT_Socket` 的整张表在 `src/socket.c:CT_Socket`，其中 `.read = connSocketRead`、`.write = connSocketWrite`、`.accept = connSocketAccept`、`.set_read_handler = connSocketSetReadHandler`。`connSocketSetReadHandler()` 内部调 `aeCreateFileEvent(conn->el, conn->fd, AE_READABLE, conn->type->ae_handler, conn)`（`src/socket.c:connSocketSetReadHandler`），把底层 fd 挂进 ae 事件循环 —— 这就是「连接抽象层」和「事件循环」唯一的接缝。

TLS 的表在 `CT_TLS` 起，`.conn_create = connCreateTLS`（`src/tls.c:CT_TLS`）；`connCreateTLS()` 内部把 `conn->c.type = &CT_TLS`（`src/tls.c:createTLSConnection`）。

Unix socket 的表在 `src/unix.c:CT_Unix` 起，特殊之处在于它**大量复用 TCP 的实现**：`connUnixEventHandler()` 直接转发给 `connectionTypeTcp()->ae_handler`（`src/unix.c:connUnixEventHandler`），`connUnixAddr()` 转发给 TCP 的 addr 实现（`src/unix.c:connUnixAddr`）。因为 Unix domain socket 本来就是本机通信，不需要 TLS 那套。

注册顺序在 `connTypeInitialize()`：先注册 socket，再注册 TLS（可能因为没编 TLS 而失败），最后注册 Unix（`src/connection.c:connTypeInitialize`，注释说明要放在最后，这样 Unix 的 listener 初始化在 TCP 和 TLS 之后）。

## 9.7 客户端状态机

这一节回答「一个客户端在 Redis 眼里有哪些状态位、这些位谁设谁清」。

### 9.7.1 CLIENT_* 位标志

客户端的标志位是一个 `uint64_t`（`uint64_t flags;`，`src/server.h:flags`），完整定义在 `src/server.h:CLIENT_SLAVE`。挑常用的一批：

| 标志 | 值 | 含义 |
| --- | --- | --- |
| `CLIENT_SLAVE` | `1<<0` | 这是一个副本连接 |
| `CLIENT_MASTER` | `1<<1` | 这是一个主库连接 |
| `CLIENT_MULTI` | `1<<3` | 处于 MULTI 事务上下文 |
| `CLIENT_BLOCKED` | `1<<4` | 正在阻塞等待中（BLPOP 等） |
| `CLIENT_CLOSE_AFTER_REPLY` | `1<<6` | 回完这条就关连接 |
| `CLIENT_UNBLOCKED` | `1<<7` | 刚被唤醒，在 `server.unblocked_clients` 里排队 |
| `CLIENT_UNIX_SOCKET` | `1<<11` | 通过 Unix domain socket 连入 |
| `CLIENT_PUBSUB` | `1<<18` | 处于 Pub/Sub 模式 |
| `CLIENT_PENDING_WRITE` | `1<<21` | 有待发数据，但写事件 handler 还没装上 |
| `CLIENT_REPLY_OFF` | `1<<22` | 不给这个客户端发回复 |
| `CLIENT_PENDING_COMMAND` | `1<<30` | 已有解析完成、待执行的命令 |
| `CLIENT_TRACKING` | `1ULL<<31` | 开启了客户端缓存（tracking） |
| `CLIENT_PROTOCOL_ERROR` | `1ULL<<39` | 协议错误 |
| `CLIENT_DENY_BLOCKING` | `1ULL<<41` | 不允许阻塞（MULTI / Lua / RM_Call / AOF 客户端） |
| `CLIENT_PUSHING` | `1ULL<<46` | 正在推送通知 |

后三个值得单独说明：

- **`CLIENT_PUSHING`**（`src/server.h:CLIENT_PUSHING`）的注释是 `This client is pushing notifications.`。它是 RESP3 push 消息的守门标志：发 push 前必须置上，`addReplyPushLen()` 里还有一条 `serverAssertWithInfo(c, NULL, c->flags & CLIENT_PUSHING)`（`src/networking.c:addReplyPushLen`）。**注意这棵树里没有 `CLIENT_PUSH`** —— 网上旧文章写的名字在这棵树里 grep 不到。
- **`CLIENT_BLOCKED`**（`src/server.h:CLIENT_BLOCKED`）：置上之后，客户端的查询缓冲**不再被解析**，只是继续累积；等解除阻塞后统一处理（`src/blocked.c:blockClient` 的注释说得很清楚）。
- **`CLIENT_DENY_BLOCKING`**（`src/server.h:CLIENT_DENY_BLOCKING`）：在 MULTI、Lua、RM_Call、AOF 客户端里自动打开。

在 32 位标志用完之后，Redis 干脆开了第二组 IO 专用标志（`src/server.h:CLIENT_IO_READ_ENABLED`，注释头是 `/* Client flags for client IO */`）：`CLIENT_IO_READ_ENABLED`、`CLIENT_IO_WRITE_ENABLED`、`CLIENT_IO_PENDING_COMMAND`、`CLIENT_IO_REUSABLE_QUERYBUFFER`、`CLIENT_IO_CLOSE_ASAP`、`CLIENT_IO_PENDING_CRON`、`CLIENT_IO_COMPRESSION_ENABLED`。

标志到字符的渲染（比如 `CLIENT LIST` 里看到的那个 `P`、`x`、`b`）在 `catClientInfoString()`（`src/networking.c:catClientInfoString`）里逐个 if，例如 `CLIENT_PUBSUB` → `'P'`，`CLIENT_MULTI` → `'x'`，`CLIENT_BLOCKED` → `'b'`，`CLIENT_TRACKING` → `'t'`。

### 9.7.2 生命周期函数

| 函数 | 位置 | 干什么 |
| --- | --- | --- |
| `createClient(conn)` | `src/networking.c:createClient` | 分配 client，装读事件 handler，分配 16KB 静态缓冲 |
| `unlinkClient(c)` | `src/networking.c:unlinkClient` | 从各个全局链表里摘掉 |
| `freeClient(c)` | `src/networking.c:freeClient` | 同步释放 |
| `freeClientAsync(c)` | `src/networking.c:freeClientAsync` | 排队异步释放 |
| `freeClientsInAsyncFreeQueue()` | `src/networking.c:freeClientsInAsyncFreeQueue` | 排空异步释放队列 |
| `resetClientQbufState(c)` | `src/networking.c:resetClientQbufState` | 清空查询缓冲状态 |
| `resetClient(c, num_pcmds_to_free)` | `src/networking.c:resetClient` | 把客户端恢复到「刚建好」的状态（复用连接时） |

`createClient()` 里最关键的几行（`src/networking.c:createClient`）：

```c
// src/networking.c:133-139
    if (conn) {
        connEnableTcpNoDelay(conn);
        if (server.tcpkeepalive)
            connKeepAlive(conn,server.tcpkeepalive);
        connSetReadHandler(conn, readQueryFromClient);
        connSetPrivateData(conn, c);
    }
```

**读事件 handler 是在这里装上的** —— `connSetReadHandler(conn, readQueryFromClient)` 把 9.2 节那条解析路径接到了 ae 事件循环上。`connSetPrivateData(conn, c)` 则让 `readQueryFromClient()` 能通过 `connGetPrivateData(conn)` 拿回客户端。

`freeClientAsync()` 的存在理由写在它上方的注释里（`src/networking.c:freeClientAsync`）：有些地方不能当场释放客户端（比如正在处理它的回调里），只能排队到 beforeSleep 的安全时机再释放。

### 9.7.3 客户端超时表

阻塞命令需要超时。实现是一棵 **rax 基数树**（`rax *clients_timeout_table;`，`src/server.h:clients_timeout_table`），键是「超时时刻 + 客户端 id」打包出来的二进制串。

| 函数 | 行号 | 作用 |
| --- | --- | --- |
| `addClientToTimeoutTable(c)` | `src/timeout.c:addClientToTimeoutTable` | 超时为 0（永久阻塞）时**不入表**，其余插入 |
| `removeClientFromTimeoutTable(c)` | `src/timeout.c:removeClientFromTimeoutTable` | 提前解除阻塞时移除 |
| `handleBlockedClientsTimeout()` | `src/timeout.c:handleBlockedClientsTimeout` | beforeSleep 时扫表，把超时的客户端叫醒 |

用 rax 而不是链表/哈希表，是因为**键自带顺序**：扫的时候从头开始，遇到第一个「还没到时间」的就可以 `break`（`src/timeout.c:handleBlockedClientsTimeout`）。这是有序结构换来的 O(1) 级「找出所有已超时项」。

`addClientToTimeoutTable()` 在 `blockClient()` 里被调用（`src/blocked.c:blockClient`），解除阻塞时在 `unblockClient()` 里被移除（`src/blocked.c:unblockClient`）。

## 9.8 阻塞命令与 pubsub

这一节回答「一个连接上既有订阅又有普通命令，Redis 怎么处理」，以及「阻塞命令是怎么挂起和唤醒的」。

### 9.8.1 阻塞命令：挂起与唤醒

阻塞类型枚举在 `src/server.h:blocking_type`（`BLOCKED_NONE`、`BLOCKED_LIST`、`BLOCKED_WAIT`、`BLOCKED_WAITAOF`、`BLOCKED_MODULE`、`BLOCKED_STREAM`、`BLOCKED_ZSET`、`BLOCKED_POSTPONE` 等）。

`blockForKeys()` 是「客户端等某个 key 有数据」这条路径的入口：

```c
// src/blocked.c:405-412
    if (!(c->flags & CLIENT_REEXECUTING_COMMAND)) {
        /* If the client is re-processing the command, we do not set the timeout
         * because we need to retain the client's original timeout. */
        c->bstate.timeout = timeout;
    }

    for (j = 0; j < numkeys; j++) {
        /* If the key already exists in the dictionary ignore it. */
```

它同时在**两个方向**登记，这是理解整件事的关键：

| 方向 | 数据结构 | 位置 |
| --- | --- | --- |
| 客户端 → key | `c->bstate.keys` | `src/blocked.c:blockForKeys` |
| key → 客户端 | `c->db->blocking_keys`（dict，value 是 client 链表） | 同上 |

然后 `blockClient(c, btype)`（`src/blocked.c:blockClient`）置上 `CLIENT_BLOCKED`、记下 `bstate.btype`、把客户端加进超时表。

唤醒的完整链路是：数据结构侧写入 key → `signalKeyAsReady()`（`src/blocked.c:signalKeyAsReady`）把 `readyList` 推进 `server.ready_keys` → beforeSleep 里的 `blockedBeforeSleep()`（`src/blocked.c:blockedBeforeSleep`）调 `handleClientsBlockedOnKeys()`（`src/blocked.c:handleClientsBlockedOnKeys`）→ `handleClientsBlockedOnKey(rl)`（`src/blocked.c:handleClientsBlockedOnKey`）→ `unblockClientOnKey()`（`src/blocked.c:unblockClientOnKey`）→ `processUnblockedClients()`（`src/blocked.c:processUnblockedClients`）。

**注意函数名**：这棵树里是 `handleClientsBlockedOnKeys`（复数 Keys，`src/blocked.c:handleClientsBlockedOnKeys`）和 `handleClientsBlockedOnKey`（单数 Key，`src/blocked.c:handleClientsBlockedOnKey`），**没有** `processClientsBlockedOnKeys`。

`handleClientsBlockedOnKeys()` 里有一个重入保护（`src/blocked.c:handleClientsBlockedOnKeys` 的 `static int in_handling_blocked_clients`）：处理过程中如果又触发了新的 ready key，要等这一轮结束再处理下一轮，避免无限递归破坏公平性。

`handleClientsBlockedOnKey()` 按**先阻塞先服务**的顺序遍历等待者，每处理一个就 `listRotateHeadToTail(clients)`（`src/blocked.c:handleClientsBlockedOnKey`）把队首转到队尾 —— 这样如果某个客户端重新阻塞，它就排到后面去了，不会饿死别人。

### 9.8.2 Pub/Sub：订阅状态下能干什么

订阅命令是 `subscribeCommand()`（`src/pubsub.c:subscribeCommand`）等。订阅成功后客户端会被打上 `CLIENT_PUBSUB` 标志（`markClientAsPubSub()`，`src/pubsub.c:markClientAsPubSub`，置位并计数）。

**「一个连接上既有订阅又有普通命令」怎么处理？** 答案分两种协议版本：

| 协议版本 | 订阅状态下的命令限制 | 出处 |
| --- | --- | --- |
| **RESP2** | 只允许 `PING`、`SUBSCRIBE`、`SSUBSCRIBE`、`UNSUBSCRIBE`、`SUNSUBSCRIBE`、`PSUBSCRIBE`、`PUNSUBSCRIBE`、`QUIT`、`RESET`；其它一律拒绝 | `src/server.c:processCommand` |
| **RESP3** | **没有限制**，可以执行任意命令 | 同上 |

RESP2 的限制是历史包袱：RESP2 没有 push 类型，订阅消息和命令回复在同一个通道上，如果允许执行普通命令，客户端就分不清哪个是消息哪个是回复。RESP3 有了独立的 push 类型（`>`），所以这个限制被取消 —— `src/server.c:processCommand` 的注释写得很清楚：`With RESP3 there are no limits.`

还有一个细节：RESP2 下 `PING` 的回复格式也不一样。`src/server.c:pingCommand` 起，`CLIENT_PUBSUB && c->resp == 2` 时 `PING` 回的是 `["pong", ""]` 这样的两元素数组（为了让老客户端能把订阅消息和 PING 回复区分开），而 RESP3 下就是普通的 `+PONG`。

发布消息的路径（`src/pubsub.c`）：

| 函数 | 作用 |
| --- | --- |
| `publishCommand` | `PUBLISH` 命令入口 |
| `pubsubPublishMessage` | 按类型分发给 internal |
| `pubsubPublishMessageInternal` | 真正遍历订阅者 |
| `addReplyPubsubMessage` | 给订阅者发一条消息 |
| `addReplyPubsubPatMessage` | 给模式订阅者发消息（多带 pattern 字段） |

`pubsubPublishMessageInternal()` 的核心循环（`src/pubsub.c:pubsubPublishMessageInternal`）：

```c
// src/pubsub.c:728-737
    de = kvstoreDictFind(*type.serverPubSubChannels, slot, channel);
    if (de) {
        dict *clients = dictGetVal(de);
        dictEntry *entry;
        dictIterator iter;

        dictInitIterator(&iter, clients);
        while ((entry = dictNext(&iter)) != NULL) {
            client *c = dictGetKey(entry);
            addReplyPubsubMessage(c,channel,message,*type.messageBulk);
```

`addReplyPubsubMessage()` 里有个小机关（`src/pubsub.c:addReplyPubsubMessage`）：它会临时置上 `CLIENT_PUSHING`，RESP2 下用普通数组头 `shared.mbulkhdr[3]`，RESP3 下用 `addReplyPushLen(c, 3)`（真正的 `>` push），发完再把 `CLIENT_PUSHING` 清掉。

### 9.8.3 push 消息为什么会被推迟

如果一个客户端正订阅着某个频道，同时又执行 `PUBLISH` 发到那个频道，那么这条消息本来会插在命令回复的中间，客户端就解析乱了。Redis 的处理办法是**推迟**：

- `_addReplySegmentsToBufferOrList()` 里检测到「当前客户端正在执行命令、且有 `CLIENT_PUSHING` 标志、且当前命令不是 SUBSCRIBE 家族」（`src/networking.c:_addReplySegmentsToBufferOrList`），就把这条消息塞进 `server.pending_push_messages`（`src/server.h:pending_push_messages`）。
- 命令回复写完之后再冲刷：`src/server.c:afterCommandEx`，注释说得很清楚 —— `only when we are not in nested call. So the messages are not interleaved with transaction response.`

**这个树里没有 `replyBlocked` / `clientBlockForPush` 之类的函数** —— push 走的是延迟队列，不是阻塞。

## 9.9 名字对不上：一份速查表

这一节集中列出**网上旧文章里常见、但在这棵树里根本不存在（或改了名）的标识符**。这一节的价值在于：你可以直接照着表跳到正确的位置，不必再 grep 一遍。

| 你要找的名字 | 这棵树里的实际对应物 | 出处 |
| --- | --- | --- |
| `respParse` | **不存在**。回复解析入口是 `parseReply(ReplyParser *, void *)` | `src/resp_parser.c:parseReply` |
| RESP2 / RESP3 类型枚举 | **不存在**。协议版本存在 `client->resp` 整数字段上 | `src/server.h:io_flags` |
| `respGetReplyType` | **不存在**。类型由 19 个回调表达 | `src/resp_parser.h:ReplyParserCallbacks` |
| `processInput` | `processInputBuffer(client *c)` | `src/networking.c:processInputBuffer` |
| `processClientsBlockedOnKeys` | `handleClientsBlockedOnKeys(void)` | `src/blocked.c:handleClientsBlockedOnKeys` |
| `blockClientForKeys` | `blockForKeys(client *c, int btype, robj **keys, ...)` | `src/blocked.c:blockForKeys` |
| `serveClientsBlockedOnList` | `handleClientsBlockedOnKey(readyList *rl)` | `src/blocked.c:handleClientsBlockedOnKey` |
| `CLIENT_PUSH` | `CLIENT_PUSHING (1ULL<<46)` | `src/server.h:CLIENT_PUSHING` |
| `clientReplyList` | `list *reply` | `src/server.h:bulklen` |
| `clientReplyLiteral` | **不存在**（全 `src/` 零命中） | — |
| `writeToClientWithBuffer` | `writeToClient(client *c, int handler_installed)` | `src/networking.c:writeToClient` |
| `CT_Socket` / `CT_TLS` 当**类型名**用 | 类型名是 `CONN_TYPE_SOCKET` / `CONN_TYPE_TLS` 等字符串宏；`CT_Socket`/`CT_TLS` 是各实现文件里的静态变量 | `src/connection.h:CONN_TYPE_SOCKET`、`src/socket.c:CT_Socket`、`src/tls.c:CT_TLS` |
| `freeClientAsyncFreeQueue` | `freeClientsInAsyncFreeQueue(void)` | `src/networking.c:freeClientsInAsyncFreeQueue` |
| `clientFlagTable` / `getClientFlagsString` | `catClientInfoString(sds s, client *client)` | `src/networking.c:catClientInfoString` |
| `replyBlocked` / `clientBlockForPush` / `blockForPush` | **不存在**。push 走 `server.pending_push_messages` 延迟队列 | `src/server.h:pending_push_messages`、`src/server.c:afterCommandEx` |
| `CLIENT_PAUSE` | **不存在**于客户端标志表 | `src/server.h:CLIENT_SLAVE` |
| `io_threads_ops` / `IO_THREADS_OP_*` | **不存在**。本树是全新 IO 线程设计 | 见第 10 篇 |
| `handleClientsWithPendingWritesUsingIOThreads` | `handleClientsWithPendingWrites(void)` + `sendPendingClientsToIOThreads(void)` | `src/networking.c:handleClientsWithPendingWrites`、`src/iothread.c:sendPendingClientsToIOThreads` |

另外两个容易搞混但不是「不存在」的：

- **`src/resp_parser.c` 是回复解析器，不是请求解析器**。想看请求解析，请看 `processInputBuffer()`（`src/networking.c:processInputBuffer`）。
- **`src/threads_mngr.c` 不是线程池**，它是「用 `SIGUSR2` 信号在多个线程上执行一个回调」的 API（`src/threads_mngr.h:ThreadsManager_runOnThreads`），当前唯一调用方是 DEBUG 的栈回溯（`src/debug.c:writeStacktraces`）。它跟 IO 线程没关系。

## 9.10 本章要点回顾

### 关键要点

1. **RESP3 不是猜出来的，是 `HELLO 3` 谈出来的**：服务端默认按 RESP2 回话，只有客户端显式发 `HELLO 3` 才切换（`src/networking.c:helloCommand`），协议版本存在 `client->resp` 字段上（`src/server.h:io_flags`）。
2. **RESP2 到 RESP3 是降级而不是报错**：map 摊平成双倍长的数组（`src/networking.c:addReplyMapLen`）、布尔变成 `:1\r\n`/`:0\r\n`（`src/networking.c:addReplyBool`）、null 变成 `$-1`（`src/networking.c:addReplyNull`），所以老客户端完全不受影响。
3. **请求解析和回复解析是两套完全独立的代码**：请求走 `processInputBuffer()`（`src/networking.c:processInputBuffer`），回复走 `parseReply()`（`src/resp_parser.c:parseReply`）—— 后者是给 `RM_Call` 和 Lua 用的，文件头注释明说它 **NOT SAFE FOR PARSING USER INPUT**。
4. **`src/resp_parser.c` 里没有 RESP2/RESP3 枚举**，只有 19 个回调（`src/resp_parser.h:ReplyParserCallbacks`）；集合类型的续解析由调用方反复调 `parseReply()` 完成，不存在栈式回溯。
5. **inline 协议是给 telnet 手敲命令用的**，它有硬边界：单行 64KB（`PROTO_INLINE_MAX_SIZE`，`src/server.h:PROTO_INLINE_MAX_SIZE`）、引号必须配对、且**复制链路上一律拒绝**（`src/networking.c:processInlineBuffer`）。
6. **输出缓冲有三种形态**：16KB 固定静态缓冲（`src/networking.c:createClient`）→ 可 `zrealloc` 的尾块（`src/networking.c:trimReplyUnusedTailSpace`）→ `list *reply` 链式块（`src/server.h:bulklen`）；一旦 list 非空，静态缓冲就作废（`src/networking.c:_addReplyPayloadToBuffer`）。
7. **普通客户端的输出缓冲默认无上限**（`{0, 0, 0}`，`src/config.c:clientBufferLimitsDefaults`），副本是 256MB 硬 / 64MB 软、Pub/Sub 是 32MB 硬 / 8MB 软 —— 「客户端不读 → 内存涨」的根源就在这里，要防必须显式配 `client-output-buffer-limit`。
8. **连接类型有两套名字**：协议名是 `CONN_TYPE_SOCKET`/`CONN_TYPE_TLS`/`CONN_TYPE_UNIX` 字符串宏（`src/connection.h:CONN_TYPE_SOCKET`），实现变量却叫 `CT_Socket`/`CT_TLS`/`CT_Unix`（`src/socket.c:CT_Socket`、`src/tls.c:CT_TLS`、`src/unix.c:CT_Unix`）。
9. **阻塞与订阅各有各的隔离机制**：阻塞靠 `CLIENT_BLOCKED` 标志 + 超时表 rax（`src/server.h:clients_timeout_table`）；Pub/Sub 在 RESP2 下只允许 9 个命令，RESP3 下无限制（`src/server.c:processCommand`）。

## 9.11 接下来

下一篇 [10 事件循环与 IO 多线程](./10-事件循环与IO多线程.md) 接着本文往下走：本文把一个客户端的**连接**讲清楚了 —— socket 上的字节怎么变成命令、命令的回复怎么变成字节。但**谁**来调用 `readQueryFromClient()`、**谁**来决定什么时候该读什么时候该写、`read(2)` / `write(2)` 是在哪个线程上发的，这些都在事件循环那一层。

下一篇会回答：

- `aeEventLoop` 和四种多路复用后端（epoll / kqueue / select / evport）是怎么选优先级、怎么挂 fd 的；
- `beforeSleep` / `afterSleep` 在每一轮循环里各干了什么；
- 这棵树的 IO 线程是**怎么把客户端在主线程和 IO 线程之间来回搬**的（和 Redis 7 的「三态枚举 + 派发任务」完全不是一回事）；
- `sendPendingClientsToIOThreads()` 与 `processClientsOfAllIOThreads()` 这一对交接函数。

## 引用

本文涉及的结构体、宏与函数，均取自 Redis 源码
（`/work/ai/cwork/redis`，分支 `unstable`，
`git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55fc`，
核对时间：2026-12-04）：

| 事实 | 出处 |
| --- | --- |
| `client->resp` 字段（RESP 版本只能是 2 或 3） | `src/server.h:io_flags` |
| `HELLO` 命令：版本校验、切换 `c->resp`、回一个 RESP3 map | `src/networking.c:helloCommand` |
| `client-default-resp` 配置，默认 2 | `src/config.c:static_configs` |
| 请求类型常量与协议常量 | `src/server.h:PROTO_REQ_INLINE`、`src/server.h:PROTO_IOBUF_LEN` |
| `readQueryFromClient()` 读事件回调，读入 querybuf 后调 `processInputBuffer` | `src/networking.c:readQueryFromClient` |
| `processInputBuffer()` 解析循环、请求类型分派点、未认证连接的 lookahead 限制 | `src/networking.c:processInputBuffer` |
| `processInlineBuffer()`：单行 64KB 上限与引号配对检查 | `src/networking.c:processInlineBuffer`、`src/server.h:PROTO_INLINE_MAX_SIZE` |
| 主从链路拒绝 inline 协议 | `processInlineBuffer`、`src/networking.c:handleClientReadError` |
| `processMultibulkBuffer()`、调用前提注释、元素个数与单个 bulk 长度限制 | `src/networking.c:processMultibulkBuffer` |
| `CLIENT_READ_*` 错误码定义 | `src/server.h:CLIENT_READ_TOO_BIG_INLINE_REQUEST` |
| `resp_parser.c` 文件头注释：只解析 Redis 自己的回复，不安全 | `src/resp_parser.c` |
| `parseReply()` 按首字节分派到 13 个解析函数 | `src/resp_parser.c:parseReply` |
| `ReplyParserCallbacks` 的 19 个回调、`ReplyParser` 结构体与集合回调的续解析约定 | `src/resp_parser.h:ReplyParserCallbacks`、`src/resp_parser.h:ReplyParser` |
| 回复原语的底层入口 `addReplyProto()` / `addReply()` | `src/networking.c:addReplyProto`、`src/networking.c:addReply` |
| bulk 系列原语与 `addReplyBulkCBuffer()` 按引用传 payload | `src/networking.c:addReplyBulk`、`src/networking.c:addReplyBulkCBuffer`、`src/networking.c:addReplyBulkCString`、`src/networking.c:addReplyBulkSds` |
| 长度前缀原语与 RESP2 降级分支 | `src/networking.c:addReplyArrayLen`、`src/networking.c:addReplyMapLen` |
| 标量原语（LongLong / Double / Null / Bool / Verbatim / Status / Error） | `src/networking.c:addReplyLongLong`、`src/networking.c:addReplyDouble`、`src/networking.c:addReplyNull`、`src/networking.c:addReplyBool`、`src/networking.c:addReplyVerbatim`、`src/networking.c:addReplyStatus`、`src/networking.c:addReplyError` |
| `clientReplyBlock` 与客户端输出缓冲字段 | `src/server.h:clientReplyBlock`、`src/server.h:client` |
| 静态 16KB 缓冲的分配与「list 非空即弃用静态缓冲」 | `src/networking.c:createClient`、`src/networking.c:_addReplyPayloadToBuffer` |
| list 块：新块至少 16KB、尾块 `zrealloc` 收缩 | `src/networking.c:_addReplyPayloadToList`、`src/networking.c:trimReplyUnusedTailSpace` |
| 写路径：`clientHasPendingReplies()` / `writeToClient()` / 写事件回调 / 延迟写队列 | `src/networking.c:clientHasPendingReplies`、`src/networking.c:_clientHasPendingRepliesNonSlave`、`src/networking.c:writeToClient`、`src/networking.c:sendReplyToClient`、`src/networking.c:handleClientsWithPendingWrites` |
| 输出缓冲三类客户端的默认上限与软/硬限判定 | `src/config.c:clientBufferLimitsDefaults`、`src/server.h:clientBufferLimitsConfig`、`src/networking.c:closeClientOnOutputBufferLimitReached`、`src/networking.c:checkClientOutputBufferLimits` |
| 连接抽象：`CONN_TYPE_*` 字符串常量、`ConnectionType` 表、`struct connection` | `src/connection.h:CONN_TYPE_SOCKET`、`src/connection.h:ConnectionType`、`src/connection.h:connection` |
| 连接内联封装（Create / Accept / Read / Write / Close / SetReadHandler） | `src/connection.h:connCreate`、`src/connection.h:connCreateAccepted`、`src/connection.h:connAccept`、`src/connection.h:connRead`、`src/connection.h:connWrite`、`src/connection.h:connClose`、`src/connection.h:connSetReadHandler` |
| 三种连接类型的实现变量与注册顺序 | `src/socket.c:CT_Socket`、`src/tls.c:CT_TLS`、`src/unix.c:CT_Unix`、`src/connection.c:connTypeRegister`、`src/connection.c:connTypeInitialize` |
| `CLIENT_*` 位标志全表与 `CLIENT_PUSHING` | `src/server.h:CLIENT_SLAVE`、`src/server.h:CLIENT_PUSHING` |
| 客户端 IO 专用标志组、`catClientInfoString()` 与客户端生命周期函数 | `src/server.h:CLIENT_IO_READ_ENABLED`、`src/networking.c:catClientInfoString`、`createClient`、`src/networking.c:freeClient`、`src/networking.c:freeClientAsync`、`src/networking.c:freeClientsInAsyncFreeQueue`、`src/networking.c:resetClient` |
| 客户端超时表 rax 与三个操作函数 | `src/server.h:clients_timeout_table`、`src/timeout.c:addClientToTimeoutTable`、`src/timeout.c:removeClientFromTimeoutTable`、`src/timeout.c:handleBlockedClientsTimeout` |
| `blockClient()` 与 `blockForKeys()` 的双向登记 | `src/blocked.c:blockClient`、`src/blocked.c:blockForKeys` |
| `handleClientsBlockedOnKeys()` / `handleClientsBlockedOnKey()` / `blockedBeforeSleep()` | `src/blocked.c:handleClientsBlockedOnKeys`、`src/blocked.c:handleClientsBlockedOnKey`、`src/blocked.c:blockedBeforeSleep` |
| Pub/Sub 发布路径、`markClientAsPubSub()` 与 `addReplyPubsubMessage()` 的 RESP2/RESP3 分支 | `src/pubsub.c:publishCommand`、`src/pubsub.c:pubsubPublishMessage`、`src/pubsub.c:pubsubPublishMessageInternal`、`src/pubsub.c:markClientAsPubSub`、`src/pubsub.c:addReplyPubsubMessage` |
| RESP2 下订阅客户端的命令白名单、`PING` 特例回复与 push 消息的推迟/冲刷 | `src/server.c:processCommand`、`src/server.c:pingCommand`、`src/networking.c:_addReplySegmentsToBufferOrList`、`src/server.h:pending_push_messages`、`src/server.c:afterCommandEx` |
| `src/threads_mngr.h` 是信号回调 API 而非线程池；`unstable` 分支版本号占位符 | `src/threads_mngr.h:ThreadsManager_runOnThreads`、`src/version.h:REDIS_VERSION` |
