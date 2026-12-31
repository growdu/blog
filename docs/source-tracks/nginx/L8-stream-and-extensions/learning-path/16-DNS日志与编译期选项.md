---
description: "nginx 的名字怎么变成 IP：解析器为什么是异步状态机、DNS 报文怎么被拆成地址、日志怎么缓冲落盘、模块又是怎么被编译进来的。行号基于 1.31.11 实测。"
---

# DNS、日志与编译期选项

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：解析器的异步状态机与 DNS 报文解析、日志的缓冲区与落盘路径、编译期模块选择与 objs/ngx_modules.c 的来历。 | 2026-12-04 |

> 这一章收尾，把三件**横切**的事放在一起看：名字怎么变成 IP、字怎么变成日志、
> 模块怎么变成二进制。三者有一个共同点：**都不是在请求处理的主路径上同步完成的**。
>
> 读完之后你应该能回答：
> 1. nginx 解析域名是同步还是异步？如果是异步，状态存在哪儿？
> 2. DNS 响应报文是怎么被拆成一个 sockaddr 的？
> 3. 一条日志从产生到落盘，经过了哪几个缓冲区？什么时候会真的 write？
> 4. 一个模块要怎样才能进到你的二进制里？

本文所有行号基于 `/work/ai/cwork/nginx`，版本 **nginx 1.31.11**
（mainline，HEAD `e76b6746c`）。

## 16.1 名字怎么变成 IP：两条完全不同的路

| | 配置期 | 运行期 |
| --- | --- | --- |
| 谁在解析 | `ngx_inet_resolve_host()` | `ngx_resolve_name()` |
| 底层 | libc 的 `getaddrinfo()` | nginx 自己发的 DNS 报文 |
| 同步还是异步 | **同步阻塞** | **异步状态机** |
| 代码位置 | `src/core/ngx_inet.c:ngx_inet_resolve_host` | `src/core/ngx_resolver.c:ngx_resolve_name` |

配置期这条路的核心只有一句 `getaddrinfo()`（`src/core/ngx_inet.c:getaddrinfo`）：
拿到地址就返回，拿不到就报 `host not found`（`src/core/ngx_inet.c:ngx_inet_resolve_host`）。
它**阻塞**。在配置期可以接受 —— 这一刻 nginx 还没开始服务，没有并发要照顾。

但有两个后果：**启动慢**（配置里几十个域名就慢几十次），
**结果写死**（解析到的 IP 被存进 upstream 的 peer 列表，DNS 后面改了 nginx 不知道）。

> **一个坑**：`getaddrinfo()` 走 libc 的解析器，会用 nscd / mDNS / hosts；
> nginx 自己那套 resolver 只认 UDP/TCP 上的真 DNS 报文。两套行为可能不一致 ——
> 这就是「hosts 里配了但 nginx 还是解析不出来」的来源。

运行期如果目标是 **IP 字面量**（`proxy_pass http://10.0.0.1;`），根本不需要解析 ——
`ngx_inet_addr()`（`src/core/ngx_inet.c:ngx_inet_addr`）把点分十进制转成 `in_addr_t`，
返回 `INADDR_NONE` 表示「不是 IPv4 字面量」，`ngx_resolve_start()` 用它做快路径判断。

## 16.2 运行期为什么必须是异步的

**nginx 是事件驱动的，一个 worker 同时管着成千上万条连接。**
解析一个域名要阻塞 3 秒，这 3 秒里这个 worker 什么都干不了。
所以运行期的解析被设计成一个**状态机**：发起 → 记下状态 → 干别的去 → 报文回来 → 回调收尾。
状态存在两个结构体里。

**`ngx_resolver_ctx_t`**（`src/core/ngx_resolver.h:ngx_resolver_ctx_s`）是一次解析请求的上下文：

```c
// src/core/ngx_resolver.h:197-201
struct ngx_resolver_ctx_s {
    ngx_resolver_ctx_t       *next;
    ngx_resolver_t           *resolver;
    ngx_resolver_node_t      *node;
```

**`ngx_resolver_node_t`**（`src/core/ngx_resolver.h:ngx_resolver_node_t`）是一个域名对应的缓存节点，
关键字段 `rn->waiting` 是
**正在等这个域名的所有 ctx 挂成的链表**。

```
   ctx（一次请求）              rn（一个域名）
   ├─ name        要解析的名字   ├─ query      已经发出的 DNS 查询包
   ├─ handler     回调           ├─ naddrs     解析出来的地址数
   ├─ state       当前状态       └─ waiting ──► ctx 链表（等待者）
   └─ node ──────────────►                  └──► ctx->next 串成链表
```

### 16.2.1 发起与查缓存

`ngx_resolve_start()`（`src/core/ngx_resolver.c:ngx_resolve_start`）第一段是**快路径** ——
`temp->name` 本身就是个 IPv4 字面量时，直接塞进 ctx 并返回，`ctx->quick = 1`，
**根本不发 DNS 报文**。

resolver 没配 `resolver` 时
返回 `NGX_NO_RESOLVER`，调用方据此报「no resolver defined」。

`ngx_resolve_name()`（`src/core/ngx_resolver.c:ngx_resolve_name`）是入口，它调
`ngx_resolve_name_locked()`（`src/core/ngx_resolver.c:ngx_resolve_name_locked`），
后者在**名字互斥锁**保护下查 rbtree 缓存，有三种结果：

**① 命中且有效** → 直接回调 `ctx->handler(ctx)`，返回 `NGX_OK`
（`src/core/ngx_resolver.c:ngx_resolve_name_locked`）。

**② 命中但正在等**（别人已经发过查询了）→ **挂到等待链表上**：
`last->next = rn->waiting; rn->waiting = ctx;`
（`src/core/ngx_resolver.c:ngx_resolve_name_locked`）。这就是 `rn->waiting` 的用处：
10 个连接同时要连同一个域名，只有 1 个 DNS 报文，另外 9 个挂起等结果。

**③ 没命中** → 新建 rn、构造查询包、发出去，把 ctx 挂进等待链：

```c
// src/core/ngx_resolver.c:911-914
    rn->waiting = ctx;
    ctx->state = NGX_AGAIN;
    ctx->async = 1;
```

注意后两行：`ctx->state = NGX_AGAIN; ctx->async = 1;`。
**`NGX_AGAIN` 就是「还没完，等回调」** —— `ngx_resolve_name()` 把它翻译成 `NGX_OK`
返回（`src/core/ngx_resolver.c:ngx_resolve_name`），调用方于是知道「解析没当场完成，回调已经挂上了」。

### 16.2.2 发包、收包、拆包

查询包是 `ngx_resolver_create_name_query()`（`src/core/ngx_resolver.c:ngx_resolver_create_name_query`）
手工拼的 —— nginx 不依赖任何 DNS 库：`"www.example.com"` 被编码成
`"\3www\7example\3com\0"`，标准的 DNS 长度前缀标签格式；
`ident` 是随机数，用来把响应和请求对上。

发包在 `ngx_resolver_send_query()`（`src/core/ngx_resolver.c:ngx_resolver_send_query`），
`rn->tcp` 决定走 TCP 还是 UDP，默认 UDP，被截断（TC 位）时改走 TCP。

响应**异步到达**，触发读事件，处理函数是 `ngx_resolver_udp_read()`
（`src/core/ngx_resolver.c:ngx_resolver_udp_read`），把报文交给 `ngx_resolver_process_response()`
（`src/core/ngx_resolver.c:ngx_resolver_process_response`）。

后者先剥 DNS 头部 —— 头部字段是**大端**的，
所以代码里到处是 `(response->xxx_hi << 8) + response->xxx_lo`；

剥完按类型分派：
A/AAAA 走 `ngx_resolver_process_a()`，SRV 走 `ngx_resolver_process_srv()`，
PTR 走 `ngx_resolver_process_ptr()`（分派点在 `src/core/ngx_resolver.c:ngx_resolver_process_ptr`）。

### 16.2.3 两遍扫描：从报文到地址

`ngx_resolver_process_a()`（`src/core/ngx_resolver.c:ngx_resolver_process_a`）
分两遍扫描应答区：**第一遍数地址，第二遍取地址**。
第一遍认出 A 记录、校验长度是 4、再 `naddrs++`。

第二遍把 4 字节的网络序地址转成主机序：

```c
// src/core/ngx_resolver.c:2373-2377
            if (type == NGX_RESOLVE_A) {
                addr[j] = htonl(((uint32_t) buf[i] << 24) + (buf[i + 1] << 16)
                                + (buf[i + 2] << 8) + (buf[i + 3]));
```

`htonl()` 在这里是**反着用的**：报文里的地址是网络序，
而 `rn->u.addrs` 存的是主机序的 `in_addr_t`。

> **为什么扫两遍**：A 记录是**变长**的 —— 一个应答里可能混着 A、AAAA、CNAME
> 等不同类型的记录，每条长度不一样。第一遍先数清楚有几个 A 记录，
> 才好一次性分配 `naddrs * sizeof(in_addr_t)` 的空间（`src/core/ngx_resolver.c:ngx_resolver_process_a`）。

地址拿到后，resolver 把挂在 `rn->waiting` 上的所有 ctx 依次唤醒
（`src/core/ngx_resolver.c:ngx_resolver_process_a`），对每个 ctx 调 `ctx->handler(ctx)` ——
就是调用方当初挂上的回调。

以 stream proxy 为例，挂的是
`ngx_stream_proxy_resolve_handler`（挂载点在 `src/stream/ngx_stream_proxy_module.c:ngx_stream_proxy_resolve_handler`）。
解析完成后 `rn->valid` 被设成 `now + ttl`（`src/core/ngx_resolver.c:ngx_resolver_process_a`），
这个节点就进了 rbtree 缓存。

### 16.2.4 超时也是同一个出口

DNS 服务器要是不回，就靠定时器。

`ngx_resolver_set_timeout()`
（`src/core/ngx_resolver.c:ngx_resolver_set_timeout`）给每个 ctx 挂一个定时器。

到点触发 `ngx_resolver_timeout_handler()`（`src/core/ngx_resolver.c:ngx_resolver_timeout_handler`）：
它把 `ctx->state` 置成 `NGX_RESOLVE_TIMEDOUT`，然后照样调 `ctx->handler(ctx)`。

超时也走 `ctx->handler(ctx)` —— **和成功路径同一个出口**：
成功、超时、失败、缓存命中，四条路对调用方是同一个形状。

```
  worker                        resolver                 DNS 服务器
   │ resolve_name(ctx) ─────────►│ 查 rbtree → 未命中 → 建 rn
   │                             │ send_query() ─────────────►│
   │ ◄── NGX_OK（其实是 AGAIN）    │          响应报文 ─────────►│
   │ ... 处理别的连接去 ...        │ ◄─────────────────────────────┤
   │                             │ process_a → 得到地址 → 唤醒 waiting
   │ ◄── ctx->handler(ctx) ───────┤
   │ 继续连上游
```

> **一个坑**：resolver 有**自己的**缓存，和 upstream 的连接缓存是两回事。
> 它缓存的是「域名 → IP」，TTL 到了就重新查（`ngx_resolver_expire()`，
> `src/core/ngx_resolver.c:ngx_resolver_expire`）。所以 DNS 记录改了 nginx 要等 TTL 到期才生效。

## 16.3 日志怎么写出去

| | error log | access log |
| --- | --- | --- |
| 谁写 | `ngx_log_error()` | `ngx_http_log_handler()` |
| 内容 | 内部错误与诊断信息 | 每个请求一行 |
| 缓冲 | **无**，直接 write | **有**，按文件缓冲 |
| 代码位置 | `src/core/ngx_log.c:ngx_log_error_core` | `src/http/modules/ngx_http_log_module.c:ngx_http_log_handler` |

### 16.3.1 错误日志：一次 write

`ngx_log_error()` 是个宏（`src/core/ngx_log.h:ngx_log_error`）：

```c
// src/core/ngx_log.h:88-89
#define ngx_log_error(level, log, ...)                                        \
    if ((log)->log_level >= level) ngx_log_error_core(level, log, __VA_ARGS__)
```

先比级别 —— 级别不够就**连格式化都不做**。这是热路径上的重要优化：
debug 关着的时候，一行 `ngx_log_debug0()` 只是几次整数比较。

真正的活儿在 `ngx_log_error_core()`（`src/core/ngx_log.c:ngx_log_error_core`），
它在**栈上**拼一条完整消息 —— `errstr` 是栈上 2048 字节的缓冲
（`NGX_MAX_ERROR_STR`，`src/core/ngx_log.h:NGX_MAX_ERROR_STR`）：

```c
// src/core/ngx_log.c:110-113
    u_char      *p, *last, *msg;
    ssize_t      n;
    ngx_uint_t   wrote_stderr, debug_connection;
    u_char       errstr[NGX_MAX_ERROR_STR];
```

拼完直接 write。`ngx_write_fd()` 就是一层薄薄的 `write()` 包装，
**error log 没有缓冲**，一条一条落盘。
两个细节：`log->writer` 非空时不走文件（`src/core/ngx_log.c:ngx_log_error_core`），这是给 syslog 留的钩子；

磁盘满了（`ENOSPC`）时记下 `disk_full_time`，**接下来一秒内跳过所有写入**
（`src/core/ngx_log.c:ngx_log_error_core`）—— 否则磁盘满会让 nginx 卡死在写日志上。

> **为什么 error log 不缓冲**：它本来就是异常路径上的低频输出。
> 而且它的内容经常是**排查问题的唯一线索** —— 如果也缓冲在内存里，
> nginx 被 OOM kill 的时候，最后那几行最关键的错误就丢了。

级别定义在 `src/core/ngx_log.h:NGX_LOG_EMERG`，从 `NGX_LOG_EMERG`（1）到 `NGX_LOG_DEBUG`（8）。

debug 还分**子系统**：`NGX_LOG_DEBUG_CORE`、`NGX_LOG_DEBUG_EVENT`、
`NGX_LOG_DEBUG_HTTP`、`NGX_LOG_DEBUG_STREAM`（`src/core/ngx_log.h:NGX_LOG_DEBUG_CORE`）。

它们是位掩码，可以叠加 —— `debug_connection core event http stream;` 能同时开四个。

`ngx_log_open_default()`（`src/core/ngx_log.c:ngx_log_open_default`）在配置解析完之后给 cycle 装一个
默认的 error log；`ngx_log_redirect_stderr()`（`src/core/ngx_log.c:ngx_log_redirect_stderr`）把 stderr 重定向
过去 —— `daemon` 化之后 master 的启动期消息也能落到文件里。

### 16.3.2 access log：先量长度，再决定缓冲区

`ngx_http_log_handler()`（`src/http/modules/ngx_http_log_module.c:ngx_http_log_handler`）是 HTTP 的
LOG phase 处理器。它的关键设计是：**每个请求的行长事先算一遍**：

```c
// src/http/modules/ngx_http_log_module.c:304-308
        len = 0;
        op = log[l].format->ops->elts;
        for (i = 0; i < log[l].format->ops->nelts; i++) {
            if (op[i].len == 0) {
                len += op[i].getlen(r, op[i].data);
```

`op[i].getlen` 就是 `ngx_http_log_variable_getlen()`
（`src/http/modules/ngx_http_log_module.c:ngx_http_log_variable_getlen`）。

`ngx_http_log_escape(NULL, ...)` 传 NULL 进去，表示「**只算长度不真转义**」，
最后返回 `value->len + len * 3`
（`src/http/modules/ngx_http_log_module.c:ngx_http_log_variable_getlen`）。

算完长度才决定往哪写，首选是**文件自己的缓冲区**（`src/http/modules/ngx_http_log_module.c:ngx_http_log_handler`）：
这一行装不下就先写走旧的，
再把 `buffer->pos` 拨回 `buffer->start` 接着写。

注意 `ngx_add_timer(buffer->event, buffer->flush)`
（`src/http/modules/ngx_http_log_module.c:ngx_http_log_handler`）：
**缓冲区满了或者定时器到期，才真正 write**。

这就是 `access_log ... buffer=64k flush=1s;` 两个参数的作用 ——
`buffer=` 定缓冲区大小（`src/http/modules/ngx_http_log_module.c:ngx_http_log_set_log`），
`flush=` 定定时器周期。

如果这一行**比整个缓冲区还大**，缓冲区分不开，就退回到每个请求单独 `ngx_pnalloc`
一块内存，直接写（`src/http/modules/ngx_http_log_module.c:ngx_http_log_handler`）。

`ngx_http_log_flush()`（`src/http/modules/ngx_http_log_module.c:ngx_http_log_flush`）是真正落盘那一步，
写完把 `buffer->pos` 拨回 `buffer->start`，缓冲区复用。

### 16.3.3 stream 的 access log 是一份拷贝

stream 侧有一份**几乎完全一样**的实现 `ngx_stream_log_handler()`
（`src/stream/ngx_stream_log_module.c:ngx_stream_log_handler`）。

| | HTTP | stream |
| --- | --- | --- |
| 入口 | `ngx_http_log_handler()` | `ngx_stream_log_handler()` |
| 变量长度 | `ngx_http_log_variable_getlen()` | `ngx_stream_log_variable_getlen()` |
| 落盘 | `ngx_http_log_write()` | `ngx_stream_log_write()` |
| 刷新 | `ngx_http_log_flush()` | `ngx_stream_log_flush()` |

**两份代码，不是复用**。跟第 15 章讲的 round robin 一样 —— nginx 在 HTTP 和 stream
之间**不共享业务逻辑**，只共享 core 和 event。

> **一个坑**：access log 开 `buffer=` 之后，**日志不再是实时落盘的**。
> 你 `tail -f` 看到的东西可能延迟一个 flush 周期。
> 排查问题时觉得「日志怎么少了几条」，多半是这个原因。

## 16.4 编译期选项：模块怎么进到二进制里

第 01 章搭过台子，这里把链路收完整。**一个模块要进到二进制里，得闯三关**：

```
  auto/options ──► STREAM=YES         （决定开不开）
  auto/modules ──► ngx_module_name     （决定编哪些 .c）
  auto/make    ──► objs/ngx_modules.c  （决定链接谁、怎么初始化）
  ngx_modules[] ──► ngx_init_modules()
```

**第一关 `auto/options`**：`--with-stream` 在 `auto/options:STREAM` 被翻译成 `STREAM` 变量，
默认值是 `STREAM=NO` —— **不写 `--with-stream`，整个 stream
子系统根本不会被编译**。

这跟「配了 `stream {}` 块但启动报 unknown directive」是同一件事。

**第二关 `auto/modules`**：`auto/modules:STREAM_MODULES` 开始是 stream 的全部 ——

```c
# auto/modules:1121-1128
if [ $STREAM != NO ]; then
    STREAM_MODULES=
    STREAM_DEPS=
    STREAM_INCS=
    ngx_module_type=STREAM
    ngx_module_libs=
    ngx_module_link=YES
```

这段 shell 干三件事：列出模块**名字**（`ngx_module_name`，决定 `objs/ngx_modules.c`
里 `extern` 哪些符号）、列出**源文件**（`ngx_module_srcs`，决定哪些 `.c` 被编译）、
`. auto/module` 把这些变量交给 `auto/module` 处理。

**第三关 `auto/make`**：`auto/make:ngx_modules_c` 开始生成 `objs/ngx_modules.c` ——

```c
# auto/make:521-527
    for mod in $ngx_module_modules
    do
        echo "extern ngx_module_t  $mod;"         >> $ngx_modules_c
    done
    echo                                          >> $ngx_modules_c
    echo 'ngx_module_t *ngx_modules[] = {'        >> $ngx_modules_c
```

它为每个模块 `extern` 一个声明，再拼出 `ngx_modules[]` 数组，声明在
`src/core/ngx_module.h:ngx_modules`：

```c
// src/core/ngx_module.h:278-281
extern ngx_module_t  *ngx_modules[];
extern ngx_uint_t     ngx_max_module;
extern char          *ngx_module_names[];
```

**这个数组是编译期定死的**。二进制里有什么模块，`ngx_modules[]` 里就有什么，
一条不多一条不少。运行时 `ngx_count_modules()` 给每个模块编号，
`ngx_init_modules()` 按顺序调它们的 `init_module` 钩子。

模块结构体 `ngx_module_t` 定义在 `src/core/ngx_module.h:ngx_module_s`，`type` 字段区分模块种类
（`NGX_HTTP_MODULE`、`NGX_STREAM_MODULE`、`NGX_MAIL_MODULE`），`ctx` 指向该模块自己的
配置结构，`commands` 是它的指令表。

第 01 章说过「`init_module` 在 reload 时也会跑」——
所以 `ngx_init_modules()` 每次加载配置后都要重来一遍。

| 阶段 | 产物 | 作用 |
| --- | --- | --- |
| `auto/options` | shell 变量 | 决定开不开 |
| `auto/modules` | 变量 + `objs/ngx_auto_config.h` 里的宏 | 决定编哪些、哪些宏可用 |
| `auto/make` | `objs/Makefile`、`objs/ngx_modules.c` | 决定链接谁、怎么初始化 |
| 运行时 | `ngx_modules[]` | 按序调 `init_module` |


> **一个坑**：动态模块（`--with-stream=dynamic`）走另一条路 ——
> `auto/modules` 里对应的 `ngx_module_link=$STREAM` 会被 `auto/module`
> 改成生成 `.so` 而不是链进主程序。动态模块的指令**必须先 `load_module` 才能用**。

## 16.5 小结

- **名字解析分两段**：配置期借 libc 的 `getaddrinfo()`（同步阻塞，
  `src/core/ngx_inet.c:ngx_inet_resolve_host`）；运行期自己发 DNS 报文（异步）。

- **运行期的解析是状态机**：状态存在 `ngx_resolver_ctx_t`（一次请求）
  和 `ngx_resolver_node_t`（一个域名）里，多个请求靠 `rn->waiting` 链表汇成一个
  DNS 查询。成功、超时、失败、缓存命中，走的都是同一个出口 `ctx->handler(ctx)`。

- **DNS 报文是自己拆的**：`ngx_resolver_process_response()` 剥头，
  `ngx_resolver_process_a()` 扫两遍应答区（先数地址再取地址），
  `htonl()` 把网络序转回主机序。
- **两种日志，两条路**：error log 在栈上拼好直接 write（无缓冲）；

  access log 先用 `getlen` 算出行长再写进文件缓冲区，缓冲区满了或
  `flush=` 定时器到点才落盘。

- **模块是编译期选出来的**：`auto/options` 定开关，
  `auto/modules` 定源文件，`auto/make` 生成 `objs/ngx_modules.c`，
  最终落到 `ngx_modules[]` 这个编译期定死的数组。

## 16.6 排查清单：解析、日志、编译三类问题先看什么

| 现象 | 先看什么 | 本文哪一节 |
| --- | --- | --- |
| hosts 里配了但 nginx 解析不出来 | 配置期走 libc、运行期走 nginx 自己的 resolver，两套行为可能不一致 | 16.1 |
| 改了 DNS 记录 nginx 不生效 | 运行期的结果被写死进 peer 列表，或 resolver 缓存要等 TTL | 16.1、16.2.4 |
| 域名解析把 worker 卡住几秒 | 配置期 `getaddrinfo()` 是同步阻塞的 | 16.1 |
| 报 "no resolver defined" | 没配 `resolver` 指令 | 16.2.1 |
| 一个域名并发查询打出很多 DNS 包 | 缓存没命中时会新建 rn，`rn->waiting` 只在同一域名上合并 | 16.2.1 |
| 启动报 "unknown directive" | 编译时没开对应子系统（`STREAM=NO`） | 16.4 |
| 动态模块的指令不认 | 动态模块必须先 `load_module` | 16.4 |
| `tail -f` 看不到刚发生的请求 | access log 开 `buffer=` 后不再实时落盘 | 16.3.3 |
| 日志少了几条 | 同上，延迟一个 flush 周期 | 16.3.3 |
| error log 把磁盘写满后 nginx 卡住 | 满盘时 nginx 会跳过一秒内的写入，是保护不是 bug | 16.3.1 |
| 看不到 debug 日志 | debug 是按子系统的位掩码，要显式指定 | 16.3.1 |

## 16.7 这一系列读到这里

这是 nginx 源码内核合集的最后一篇。十六篇串下来，覆盖的是一条完整的链路：

- **编译期**：01 编译与代码地图、16 编译期选项
- **进程与事件**：02 master 与 worker、03 epoll、04 连接管理
- **内存**：05 内存池与 slab、06 buffer 与 chain
- **配置**：07 指令解析、08 server 与 location 的查找
- **请求处理**：09 请求解析、10 HTTP/2 与 HTTP/3
- **反代**：11 upstream 与轮询、12 连接池与调度算法
- **静态文件**：13 sendfile、14 文件缓存
- **扩展**：15 stream 代理、16 DNS 与日志

想回头查某个具体机制，按上面的分组翻；想先看整体骨架，读 01 和 16。

## 参考资料

- 源码树：`/work/ai/cwork/nginx`（nginx 1.31.11，HEAD `e76b6746c`）
- 相关章节：[15 stream 代理](./15-stream代理.md)、
  [01 编译与代码地图](../../L1-getting-started/learning-path/01-编译与代码地图.md)
- 官方文档：
  [ngx_core_module.html](https://nginx.org/en/docs/ngx_core_module.html)、
  [ngx_http_core_module.html](https://nginx.org/en/docs/ngx_http_core_module.html)
- 构建脚本：`auto/options`、`auto/modules`、`auto/make`、`auto/module`