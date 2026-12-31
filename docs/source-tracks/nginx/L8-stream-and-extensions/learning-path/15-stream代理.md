---
description: "nginx 的 stream 子系统为什么不是一个 http 模块：它有自己的一套 phase 引擎与 session 结构，proxy 怎么把字节搬过去，UDP 怎么代理，proxy_protocol 藏在哪儿。行号基于 1.31.11 实测。"
---

# stream 代理

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：stream 作为独立子系统的边界、自己的 phase 引擎与 session 结构、proxy 的四段流程、UDP 代理的计数语义、proxy_protocol 的两个方向、round robin 的加权挑选。 | 2026-12-04 |

> 前十四章都在 `src/http/` 里打转。这一章换一条路：`src/stream/`。
>
> nginx 常被说成「一个 HTTP 服务器」。这句话只对了一半 —— 同一个二进制里还塞着一整套 TCP
> 代理，它有**自己的 phase 引擎**、**自己的 session 结构**、**自己的上游选择算法**，但复用了
> `core/` 和 `event/`。
>
> 读完之后你应该能回答：
> 1. TCP 代理和 HTTP 代理的差别到底落在哪一层？为什么 stream 没有 `location`、也没有 `header`？
> 2. `ngx_stream_core_run_phases()` 跑的是哪几个 phase？和 HTTP 的 phase 引擎是同一套代码吗？
> 3. UDP 代理是怎么做的？和 TCP 代理共用哪些代码、分岔在哪些判断上？
> 4. `proxy_protocol` 在源码里有几个入口？分别在哪个文件、哪个函数？
> 5. stream 的 round robin 和 HTTP 的 round robin 是一份代码吗？

本文行号基于 `/work/ai/cwork/nginx`，版本 **nginx 1.31.11**（mainline，HEAD `e76b6746c`）。

## 15.1 为什么 stream 是另一个子系统

### 15.1.1 三层边界：core / event / stream

`src/stream/` 里的 27 个 `.c` 文件，复用 `src/core/`（内存、配置、日志、连接）和
`src/event/`（事件循环），但**不碰 `src/http/` 的任何一行**。

硬证据是模块类型常量：
HTTP 的是 `NGX_HTTP_MODULE`（`src/http/ngx_http_config.h:NGX_HTTP_MODULE`），stream 的是
`NGX_STREAM_MODULE`（`src/stream/ngx_stream.h:NGX_STREAM_MODULE`）：

```c
// src/stream/ngx_stream.h:315-315
#define NGX_STREAM_MODULE       0x4d525453     /* "STRM" */
```

`0x4d525453` 是 `"STRM"` 四个 ASCII 字节。模块类型决定了 `ngx_count_modules()` 怎么给
模块编号、`ngx_stream_block()` 怎么遍历、哪些指令能被识别 —— **「不是 http 模块」这句话，
在类型常量这一层就落实了。**

### 15.1.2 自己的 phase 引擎

HTTP 的 phase 引擎住在 `src/http/ngx_http.c`，stream 的住在 `src/stream/ngx_stream.c`
—— 两份独立的实现。枚举在 `src/stream/ngx_stream.h:ngx_stream_phases`：

```c
// src/stream/ngx_stream.h:85-91
    NGX_STREAM_POST_ACCEPT_PHASE = 0,
    NGX_STREAM_PREACCESS_PHASE,
    NGX_STREAM_ACCESS_PHASE,
    NGX_STREAM_SSL_PHASE,
    NGX_STREAM_PREREAD_PHASE,
    NGX_STREAM_CONTENT_PHASE,
    NGX_STREAM_LOG_PHASE
```

七个 phase，往里注册的东西各不相同：

| phase | stream 里的模块（注册点） | 干什么 |
| --- | --- | --- |
| POST_ACCEPT | `ngx_stream_realip_module`（`src/stream/ngx_stream_realip_module.c:ngx_stream_realip_init`） | 连接刚建好，改写源地址 |
| PREACCESS | `ngx_stream_limit_conn_module`（`src/stream/ngx_stream_limit_conn_module.c:ngx_stream_limit_conn_init`）、`ngx_stream_set_module`（`src/stream/ngx_stream_set_module.c:ngx_stream_set_init`） | 限连接数、算变量 |
| ACCESS | `ngx_stream_access_module`（`src/stream/ngx_stream_access_module.c:ngx_stream_access_init`） | allow / deny |
| SSL | `ngx_stream_ssl_module`（`src/stream/ngx_stream_ssl_module.c:ngx_stream_ssl_init`） | TLS 握手 |
| PREREAD | `ngx_stream_ssl_preread_module` | **偷看**客户端第一段字节 |
| CONTENT | `ngx_stream_proxy_handler`（来自每个 `server{}` 的 `cscf->handler`） | 真正的转发逻辑 |
| LOG | `ngx_stream_log_module`（`src/stream/ngx_stream_log_module.c:ngx_stream_log_init`） | 收尾写日志 |

除 CONTENT 外，其余 phase 的模块都在 `postconfiguration` 里注册。

`ngx_stream_init_phases()`（`src/stream/ngx_stream.c:ngx_stream_init_phases`）给除 CONTENT 外的六个 phase
各建一个 handler 数组。

`ngx_stream_init_phase_handlers()`（`src/stream/ngx_stream.c:ngx_stream_init_phase_handlers`）再把它们
压成一条**扁平链表**。

细节在于 **CONTENT phase 被特殊
对待**：它不进链表，单独占一个位置，checker 是 `ngx_stream_core_content_phase`；
其余 phase 全部共用 `ngx_stream_core_generic_phase`。

跑起来的样子在 `src/stream/ngx_stream_core_module.c:ngx_stream_core_run_phases`：`while` 循环里不断取
`ph[s->phase_handler].checker`，把 `s` 和 `&ph[s->phase_handler]` 交给它，返回 `NGX_OK`
就收工，否则下标自动前进。

也就是说 `s->phase_handler` 是一个**整数下标**，不是函数指针：
引擎的工作方式是「算出下一格的下标，然后跳过去」，而不是「回调链」。这和 HTTP 的
`ngx_http_core_run_phases()` 结构完全一样 —— **但那是两份代码**。

### 15.1.3 自己的 session 结构

HTTP 的核心状态挂在 `ngx_http_request_t` 上，stream 的挂在
`ngx_stream_session_t` 上（`src/stream/ngx_stream.h:ngx_stream_session_s`）：

```c
// src/stream/ngx_stream.h:261-266
struct ngx_stream_session_s {
    uint32_t                       signature;         /* "STRM" */
    ngx_connection_t              *connection;
    off_t                          received;
```

对比 HTTP 的 `ngx_http_request_t`，stream session 里**根本没有**
`headers_in` / `headers_out` / `method` / `uri` / `request_body`。

per-server 的配置结构也
一样（`src/stream/ngx_stream.h:ngx_stream_core_srv_conf_t`）—— 有 `handler`、`server_names`、`resolver`，
**但没有 location 树、没有 header 列表、没有 upstream 数组**。`handler` 那一个函数指针
就是全部：content phase 拿到它，调一下，完事。

> **一个坑**：在 `stream{}` 里写 `location /foo { }`，nginx 会报
> `unknown directive "location"`。这不是 bug，是设计：TCP 流里没有 URL。stream 版的
> 「路由」靠 `server_name`（配合 SNI 或 preread 提取的地址），见
> `ngx_stream_find_virtual_server()`（`src/stream/ngx_stream_core_module.c:ngx_stream_find_virtual_server`）。

## 15.2 TCP 代理和 HTTP 代理的差别落在哪一层

一句话：**差别落在「协议语义」层，不在「字节搬运」层**。字节搬运两边几乎一样 ——
都是从 socket 读一块、写一块。差别全在读进来之后要做什么：

| 维度 | HTTP 代理 | stream 代理 |
| --- | --- | --- |
| 输入单位 | 一个请求（method + URI + headers + body） | 一段字节，没有边界 |
| 路由 | `location` 树 + `server_name` 虚拟主机 | 只有 `server_name`（可为空） |
| 请求头 | `proxy_set_header` 增删改（`src/http/modules/ngx_http_proxy_module.c:ngx_http_proxy_commands`） | **不存在** |
| 响应头 | 要解析、要改写、要算长度 | **不存在** |
| 缓冲 | 请求体、响应体各有缓冲，可能落盘 | 固定 `proxy_buffer_size` 的环形缓冲 |
| 复用 | keepalive + HTTP/1.1 pipeline | TCP 连接一一对应，`proxy_half_close` 控制半关闭 |
| 失败重试 | `proxy_next_upstream` 按状态码重试 | `proxy_next_upstream` 连接失败重试 |

stream 里根本没有「消息头」这个概念。可以把 stream proxy 想成一根**焊死的管子**：
客户端写进去多少字节，就原样从上游读出来多少字节。但 nginx 确实有一个模块能读客户端的头 —— `ngx_stream_ssl_preread_module`，它在 PREREAD
phase 里**偷看**第一段字节而不消费它。

PREREAD phase 的 checker
（`src/stream/ngx_stream_core_module.c:ngx_stream_core_preread_phase`）先看 `c->read->timedout`（超时就跳过），
再在没设定时器时把读事件交给 handler 跑一次。

注意 `c->buffer` —— preread 读到的数据**不会被丢弃**，proxy 之后会把它一起发给上游
（`src/stream/ngx_stream_proxy_module.c:ngx_stream_proxy_init_upstream` 附近那段 `stream proxy add preread buffer`）。

> **一个坑**：preread 会**占住**这条连接直到 `preread_timeout`（默认 30 秒，
> `src/stream/ngx_stream_core_module.c:ngx_stream_core_merge_srv_conf`）。如果你的上游协议不是「客户端一定先说话」，
> preread 会直接超时 —— 它只在明确知道客户端先发字节时才该用。

## 15.3 proxy 的四段流程

`proxy_pass` 的处理函数 `ngx_stream_proxy_pass()`
（`src/stream/ngx_stream_proxy_module.c:ngx_stream_proxy_pass`）干了一件关键事：

```c
// src/stream/ngx_stream_proxy_module.c:2766-2770
    cscf = ngx_stream_conf_get_module_srv_conf(cf, ngx_stream_core_module);
    cscf->handler = ngx_stream_proxy_handler;
    value = cf->args->elts;
```

**`cscf->handler = ngx_stream_proxy_handler`** —— 这就是「stream 的 proxy 和 HTTP 的
proxy 最像的地方」：content phase 拿到一个函数指针然后调用它，HTTP 那边对应的是
`ngx_http_proxy_handler`。

```
  handler                 connect               init_upstream          process
  ------                  -------               --------------          -------
  分配 upstream            ngx_event_connect_    TCP_NODELAY / TLS /    字节泵
  分配缓冲                peer() 建 TCP          插 PROXY 头           （两个方向）
  决定连哪儿              挂 connect_timeout     换掉两个 handler
  域名? -> 解析
```

**第一段 `ngx_stream_proxy_handler()`**（`src/stream/ngx_stream_proxy_module.c:ngx_stream_proxy_handler`）
做三件事：分配 `ngx_stream_upstream_t` 挂到 `s->upstream`；分配**一块**缓冲
（`proxy_buffer_size`，默认 16K）作为双向转发的中转站；

决定往哪儿连 —— 走 `upstream{}`
块（由 round robin 挑 peer），还是 `proxy_pass` 里直接写的 IP:端口（直接
`ngx_event_connect_peer()`）。

写的是**域名**时还要先解析，走 `ngx_resolve_start()`
（`src/stream/ngx_stream_proxy_module.c:ngx_stream_proxy_handler`）：起一个解析上下文，`ctx->handler` 挂上
`ngx_stream_proxy_resolve_handler`，`ctx->data = s`；

返回 `NGX_NO_RESOLVER` 就是
「没配 resolver」，直接以 500 收场。

**第二段 `ngx_stream_proxy_connect()`**（`src/stream/ngx_stream_proxy_module.c:ngx_stream_proxy_connect`）：
先把 `c->log->action` 置成 `connecting to upstream`，再把 `u->connected` 清零、
`u->proxy_protocol` 抄自配置。

`u->state` 是 `ngx_stream_upstream_state_t` 数组的一个元素
—— **每连接一次上游就往里塞一条**，记 connect_time / first_byte_time / response_time。
真正的连接动作是 `ngx_event_connect_peer()`，返回四种结果：

| 返回 | 含义 | 处理 |
| --- | --- | --- |
| `NGX_OK` | 立刻连上了 | 直接进 `init_upstream` |
| `NGX_AGAIN` | 正在连，等可写事件 | 挂 `ngx_stream_proxy_connect_handler`，加 `connect_timeout` 定时器 |
| `NGX_DECLINED` | 这个 peer 挂了 | `ngx_stream_proxy_next_upstream()` 换下一个 |
| `NGX_BUSY` | 所有 peer 都满了 | 报 `no live upstreams`，返回 502 |

**第三段 `ngx_stream_proxy_init_upstream()`**（`src/stream/ngx_stream_proxy_module.c:ngx_stream_proxy_init_upstream`）
连上之后做三件事：设 `TCP_NODELAY`（如果 `tcp_nodelay on`）；开了 `proxy_ssl` 就做 TLS
握手；

开了 `proxy_protocol` 就**在第一个业务字节之前**插一个 PROXY 头。

第一件事是
`TCP_NODELAY`（`src/stream/ngx_stream_proxy_module.c:ngx_stream_proxy_init_upstream`）：`pc->type == SOCK_STREAM && cscf->tcp_nodelay` 时调
`ngx_tcp_nodelay(pc)`，失败就直接 `ngx_stream_proxy_next_upstream(s)` 换下一个 peer。

PROXY 头的写出在同一个函数的后半段（`src/stream/ngx_stream_proxy_module.c:ngx_proxy_protocol_write`）：`ngx_proxy_protocol_write()` 出 v1 格式，
`ngx_proxy_protocol_v2_write()` 出 v2 格式，写完塞进 `u->upstream_out` 链表的**最前面**，
所以一定排在业务数据前面。

**第四段 `ngx_stream_proxy_process()`**（`src/stream/ngx_stream_proxy_module.c:ngx_stream_proxy_process`）
是真正搬字节的地方，它的签名是
`ngx_stream_proxy_process(s, from_upstream, do_write)` ——
**同一个函数处理两个方向**，靠 `from_upstream` 参数分岔：

| `from_upstream` | `src` | `dst` | 缓冲 | 计数器 |
| --- | --- | --- | --- | --- |
| 0（客户端来的） | `c`（客户端） | `pc`（上游） | `u->downstream_buf` | `u->requests` |
| 1（上游来的） | `pc`（上游） | `c`（客户端） | `u->upstream_buf` | `u->responses` |

这个「双向共用一段代码」的设计，就是 stream proxy 的全部精髓：**它没有 HTTP 那种
「读请求 → 生成响应」的语义，只有一个字节泵**。

事件回调是
`ngx_stream_proxy_process_connection()`（`src/stream/ngx_stream_proxy_module.c:ngx_stream_proxy_process_connection`）。

`from_upstream` 从 `ev->write` 推出来 ——
`ngx_stream_proxy_downstream_handler()` 传 `ev->write`，
`ngx_stream_proxy_upstream_handler()` 传 `!ev->write`。

这两个 handler 的落点分别是
`src/stream/ngx_stream_proxy_module.c:ngx_stream_proxy_downstream_handler` 与
`src/stream/ngx_stream_proxy_module.c:ngx_stream_proxy_upstream_handler`。

## 15.4 UDP 代理是怎么做的

UDP 的支持**不在 stream 模块里单独实现**，而是同一份 proxy 代码在
`c->type == SOCK_DGRAM` 时走另一条路。开启方式是 `listen ... udp`
（`src/stream/ngx_stream_core_module.c:ngx_stream_core_listen`）：把监听 socket 换成 `SOCK_DGRAM`。

连接建立时的收发函数也跟着换（`src/event/ngx_event_connect.c:ngx_event_connect_peer`）：
`c->recv = ngx_udp_recv`，并置 `c->need_flush_buf = 1` —— UDP 没有「攒够再发」的语义，
每读到一个 datagram 就是一条完整的消息。

UDP 没有连接，也没有「流结束」，所以 stream 给它加了两个计数型指令 ——

| 指令 | 含义 | 默认 |
| --- | --- | --- |
| `proxy_requests` | 期望发出去的请求包数 | 0（不限） |
| `proxy_responses` | 每个请求期望收到的响应包数 | 0（不限） |

它们在 `src/stream/ngx_stream_proxy_module.c:ngx_stream_proxy_commands` 里
注册，结束条件写在
`ngx_stream_proxy_test_finalize()`（`src/stream/ngx_stream_proxy_module.c:ngx_stream_proxy_test_finalize`）：

```c
// src/stream/ngx_stream_proxy_module.c:2161-2172
        if (pscf->requests && u->requests < pscf->requests) {
            return NGX_DECLINED;
        }
        if (pscf->requests) {
            ngx_delete_udp_connection(c);
        }
        if (pscf->responses == NGX_MAX_INT32_VALUE
            || u->responses < pscf->responses * u->requests)
        {
            return NGX_DECLINED;
```

逻辑很清楚：**发够了 `requests` 个包、并且收到了 `responses × requests` 个响应包，才算完**。
收不满就一直挂着，直到超时（`src/stream/ngx_stream_proxy_module.c:ngx_stream_proxy_process_connection`）：超时了但
**响应数已经够** —— 那就算成功，安静收场。

那行 `udp timed out` 日志会打出包数和字节数，
是排查 UDP 代理问题时的第一现场。

> **一个坑**：UDP 上不能开 `proxy_protocol`，配置期就会拒
> （`src/stream/ngx_stream_core_module.c:ngx_stream_core_listen`）：`"proxy_protocol" parameter is
> incompatible with "udp"`。原因很实在 —— PROXY protocol 是**面向连接**的协议，它假设
> 后面跟着一个字节流；UDP 是无连接的，「这个包属于哪个客户端」本身就没有答案。
> 想给 UDP 传递客户端地址，得自己在应用层做。

## 15.5 proxy_protocol 在哪儿

PROXY protocol 有**两个方向**，源码里落在**两个不同的文件**。

**方向一：读**（nginx 当客户端，从上游那里读），即 `listen ... proxy_protocol;`。
配置解析在 `src/stream/ngx_stream_core_module.c:ngx_stream_core_listen`，挂在 `lsopt`（监听选项）上，
最终落到 `addr_conf->proxy_protocol`。

连接建立时，
`ngx_stream_init_connection()`（`src/stream/ngx_stream_handler.c:ngx_stream_init_connection`）会检查它并
**把读事件的 handler 换掉**：

```c
// src/stream/ngx_stream_handler.c:183-188
    if (addr_conf->proxy_protocol) {
        c->log->action = "reading PROXY protocol";
        rev->handler = ngx_stream_proxy_protocol_handler;
        if (!rev->ready) {
```

注意这是**在 session 正式初始化之前**发生的 —— 等
`ngx_stream_proxy_protocol_handler()`（`src/stream/ngx_stream_handler.c:ngx_stream_proxy_protocol_handler`）读完那行头，
才转交棒给 `ngx_stream_session_handler()`，再由它调 `ngx_stream_core_run_phases()`。

这个函数用 `MSG_PEEK` 读 —— **只看不吃**：peek 出来看清头长什么样，确认了再真的 `recv`
掉。这是 TCP 协议实现里少见的一处「先验后吃」。

**方向二：写**（nginx 当服务端，往上游写），即 `proxy_protocol on;`（或 `v2`）。

指令定义在
`src/stream/ngx_stream_proxy_module.c:ngx_stream_proxy_commands`，取值集合是
`ngx_stream_proxy_protocol_versions` —— 三个（`src/stream/ngx_stream_proxy_module.c:ngx_stream_proxy_protocol_versions`）：`off` / `on`（v1）/ `v2`。

| 方向 | 配置写法 | 源码位置 | 干什么 |
| --- | --- | --- | --- |
| 读 | `listen 80 proxy_protocol;` | `src/stream/ngx_stream_core_module.c:ngx_stream_core_listen`；处理在 `src/stream/ngx_stream_handler.c:ngx_stream_init_connection`、`src/stream/ngx_stream_handler.c:ngx_stream_proxy_protocol_handler` | 从 TCP 流头部摘出原始客户端地址 |
| 写 | `proxy_protocol on;` | `src/stream/ngx_stream_proxy_module.c:ngx_stream_proxy_commands`；写出在 `src/stream/ngx_stream_proxy_module.c:ngx_stream_proxy_init_upstream` | 往上游发一个 PROXY 头，告诉上游「真正的客户端是谁」 |

这两个方向**必须成对**：nginx 从上游读 PROXY 头，往上游转发时就得写 PROXY 头，否则链路
中间断了一截，上游会一直等一个永远不来的头。

> **一个坑**：`proxy_protocol_timeout` 默认 30 秒
> （`src/stream/ngx_stream_core_module.c:ngx_stream_core_merge_srv_conf`）。客户端连上但不说话，
> nginx 会一直等那行头。

## 15.6 轮询：stream 的 round robin

stream 的上游选择器**独立于 HTTP**，住在 `src/stream/ngx_stream_upstream_round_robin.c`。

`ngx_stream_upstream_init_round_robin_peer()`
（`src/stream/ngx_stream_upstream_round_robin.c:ngx_stream_upstream_init_round_robin_peer`）给每个 session 分配一份 `rrp`
（round robin peer data），并挂上三个回调：`peer.get` / `peer.free` / `peer.notify`。

`rrp->tried` 是一个**位图**，记录本次连接已经试过哪些 peer —— `proxy_next_upstream`
换 peer 时靠它跳过已经试过的；peer 超过 8 个时位图才另行分配。

真正挑 peer 的是
`ngx_stream_upstream_get_peer()`（`src/stream/ngx_stream_upstream_round_robin.c:ngx_stream_upstream_get_peer`）：

```c
// src/stream/ngx_stream_upstream_round_robin.c:733-745
    {
        n = i / (8 * sizeof(uintptr_t));
        m = (uintptr_t) 1 << i % (8 * sizeof(uintptr_t));
        if (rrp->tried[n] & m) {
            continue;
        }
        if (peer->down) {
            continue;
        }
        if (peer->max_fails
```

四道过滤：**试过的 → 标记 down 的 → 熔断中的（max_fails）→ 满载的（max_conns）**。
过滤完的候选者里，谁的 `current_weight` 大谁上；选完之后
`best->current_weight -= total` 把权重「还回去」。这是标准的**平滑加权轮询**
（nginx 的 `weight` 指令在 stream 里同样有效）：

```
peer A weight=3, peer B weight=1
一轮：A(+3) B(+1) total=4 → A 赢（3>1）→ A.current = 3-4 = -1
二轮：A(-1+3=2) B(+1=2) total=3 → A 赢（2=2，但 A 先被比较到，> 不成立则 B）
```

> **一个坑**：`effective_weight` 会**慢慢**涨回 `weight`（上面那段
> `if (peer->effective_weight < peer->weight) peer->effective_weight++;`）。所以刚重启
> 时各 peer 的有效权重未必已经收敛，短时间内看到的分布可能不均匀。

和 HTTP 的 round robin **不是一份代码**：

| | HTTP | stream |
| --- | --- | --- |
| 文件 | `src/http/ngx_http_upstream_round_robin.c` | `src/stream/ngx_stream_upstream_round_robin.c` |
| 挑选函数 | `ngx_http_upstream_get_round_robin_peer` | `ngx_stream_upstream_get_round_robin_peer` |
| 数据结构 | `ngx_http_upstream_rr_peer_data_t` | `ngx_stream_upstream_rr_peer_data_t` |

连函数名都改了一个词，其余逻辑几乎逐行对应 —— nginx 的「每个子系统自带一套」风格，
在这一处体现得最直白。

## 15.7 小结

- **stream 是独立子系统**，不是 http 的模块：模块类型常量
  （`src/stream/ngx_stream.h:NGX_STREAM_MODULE`）、phase 引擎（`src/stream/ngx_stream.c:ngx_stream_init_phase_handlers`）、session
  结构（`src/stream/ngx_stream.h:ngx_stream_session_s`）、上游选择器全是自己一套，复用的只有 `core/` 和
  `event/`。

- **TCP 代理和 HTTP 代理的差别在协议语义层**：没有 location、没有 header、没有请求响应
  之分。字节搬运那部分是共用的思路，代码各写一份。
- **phase 引擎是扁平链表 + 整数下标**。

七个 phase，只有 CONTENT 和 PREREAD 有专属
  checker，其余共用 `ngx_stream_core_generic_phase`。
- **proxy 的四段**：`handler`（准备）→ `connect`（连上游）→ `init_upstream`（握手 /
  插 PROXY 头）→ `process`（字节泵）。

`process()` 一个函数用 `from_upstream` 参数处理
  两个方向。
- **UDP 靠计数收尾**：`proxy_requests` / `proxy_responses`，收不满就等到超时；UDP 与
  `proxy_protocol` 互斥。

- **PROXY protocol 有两个方向、两处落点**：读在 `src/stream/ngx_stream_handler.c:ngx_stream_init_connection`，
  写在 `src/stream/ngx_stream_proxy_module.c:ngx_stream_proxy_init_upstream`。
- **round robin 是加权平滑算法**：四道过滤 + `current_weight` 记账。

## 15.8 排查清单：stream 代理出问题先看什么

| 现象 | 先看什么 | 本文哪一节 |
| --- | --- | --- |
| `stream{}` 里写 `location` 报 unknown directive | 设计如此，TCP 流里没有 URL，靠 `server_name` 路由 | 15.1.3 |
| `unknown directive "proxy_protocol" parameter is incompatible with "udp"` | UDP 与 proxy_protocol 互斥 | 15.4 |
| preread 一直接连但没数据 | preread 会占住连接直到 `preread_timeout`（默认 30 秒） | 15.2 |
| 上游一直等一个头 | `proxy_protocol` 两个方向必须成对 | 15.5 |
| 客户端连上不说话，nginx 干等 | `proxy_protocol_timeout` 默认 30 秒 | 15.5 |
| UDP 代理没等到响应就结束 | `proxy_requests` / `proxy_responses` 的计数语义 | 15.4 |
| 转发大流量时 worker 卡住 | stream 的 `proxy_buffer_size` 默认只有 16K | 15.3 |
| 连接上游失败但没换下一个 | `proxy_next_upstream` 只在连接失败时重试 | 15.3 |
| 各后端流量看起来不均匀 | `effective_weight` 是慢慢涨回 `weight` 的 | 15.6 |
| 改了配置想立刻看效果 | reload 后各 peer 的权重未必已经收敛 | 15.6 |

## 15.9 下一篇

下一篇讲 **DNS、日志与编译期选项**：域名解析为什么在 nginx 里是个异步状态机、日志怎么
写出去、以及模块是怎么被编译进你这个二进制的。

继续读：[DNS、日志与编译期选项](./16-DNS日志与编译期选项.md)

## 参考资料

- 源码树：`/work/ai/cwork/nginx`（nginx 1.31.11，HEAD `e76b6746c`）
- 上一章：[14 文件缓存](../../L7-static-files-and-cache/learning-path/14-文件缓存.md)
- 官方文档：[stream module](https://nginx.org/en/docs/ngx_stream_module.html)、
  [ngx_stream_proxy_module](https://nginx.org/en/docs/ngx_stream_proxy_module.html)、
  [PROXY protocol](https://www.haproxy.org/download/2.5/doc/proxy-protocol.txt)
- 关键落点：`src/stream/` 下的 `ngx_stream.h`、`ngx_stream.c`、
  `ngx_stream_core_module.c`、`ngx_stream_handler.c`、`ngx_stream_proxy_module.c`、
  `ngx_stream_upstream_round_robin.c`