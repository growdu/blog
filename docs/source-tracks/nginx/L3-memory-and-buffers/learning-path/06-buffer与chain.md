---
description: "buffer 怎么描述一段数据、chain 怎么把 buf 串起来、请求体如何被读成一条链、输出链如何写出去，以及临时文件缓冲在什么时候出现。行号基于 nginx 1.31.11 实测。"
---

# buffer 与 chain

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：ngx_buf_t 的两组指针与标记位、ngx_chain_t 的结构与回收、请求体从 socket 到 filter 链再到 save_filter 的路径、输出链的 as-is 与 copy 两条分支、writev 的 iovec 合并规则，以及两条落盘路径。 | 2026-12-04 |

> 上一章讲了内存怎么切出来，这一章讲**切出来的内存怎么装数据**。nginx 的
> 数据单位是 **buffer（下称 buf）**，多个 buf 用 **chain** 串起来。
>
> 这篇只做一件事：把一段数据在 nginx 里的完整旅程走一遍——
> **从 socket 读进来，到 `writev()` 写出去，中间怎么被装进 buf、串成链。**
> 这篇的问题里最该先想明白的是：**nginx 为什么要在 buf 之上再加一层 chain，
> 而不是直接用 buf 数组？**
>
> 读完之后你应该能回答：
> 1. buf 是什么？`ngx_buf_t` 里那两组指针各管什么？
> 2. chain 是什么？为什么 nginx 要多一层 chain，而不是直接用 buf 数组？
> 3. 请求体是怎么从 socket 被读成一条 chain 的？中间经过哪几个 filter？
> 4. 输出链是怎么写出去的？什么时候会退化成 memcpy？
> 5. 临时文件缓冲在什么情况下出现？请求体和上游响应两条路径有什么不同？

行号基于 `/work/ai/cwork/nginx`，版本 **nginx 1.31.11**（mainline，HEAD `e76b6746c`）。

## 6.1 buffer：一段数据的容器

### 6.1.1 两组指针

`ngx_buf_t` 是描述「一段数据」的核心结构（`src/core/ngx_buf.h:ngx_buf_s`），里面有
**两组**指针：

```c
// src/core/ngx_buf.h:20-30
struct ngx_buf_s {
    u_char          *pos;
    u_char          *last;
    off_t            file_pos;
    off_t            file_last;

    u_char          *start;         /* start of buffer */
    u_char          *end;           /* end of buffer */
    ngx_buf_tag_t    tag;
    ngx_file_t      *file;
    ngx_buf_t       *shadow;
```

- **`start` / `end` 是内存的边界** —— buf 挂在哪段内存上，分配完就不动了。
- **`pos` / `last` 是数据的边界** —— 有效数据到哪了。

**关键点：数据可以不在 `start`/`end` 之间。** 一个 buf 可以指向别的内存，
`pos`/`last` 指哪都行，只要 `last >= pos` —— 这就是零拷贝转发的基础。

buf 也能表示文件里的数据（`file_pos`/`file_last` 加句柄 `file`）；同一时刻
要么内存要么文件，`ngx_buf_size()` 判断走哪边：

```c
// src/core/ngx_buf.h:136-138
#define ngx_buf_size(b)                                                      \
    (ngx_buf_in_memory(b) ? (off_t) ((b)->last - (b)->pos):                  \
                            ((b)->file_last - (b)->file_pos))
```

`ngx_buf_in_memory(b)` 是三个标记位的或运算（`src/core/ngx_buf.h:ngx_buf_in_memory`）：
`temporary`（自己的内存，可改）、`memory`（来自缓存或只读区，不可改）、
`mmap`（mmap 来的，不可改）。

### 6.1.2 标记位与 shadow

`ngx_buf_t` 里剩下的字段大半是标记位（`src/core/ngx_buf.h:ngx_buf_s`）：

| 标记 | 含义 |
| --- | --- |
| `temporary` / `memory` / `mmap` | 内容在内存里，且是否可写 |
| `in_file` | 内容在文件里（配合 `file_pos`/`file_last`） |
| `flush` | 这个 buf 后面要立刻冲出去 |
| `sync` | 要同步写（`write()` 而不是 `writev()`） |
| `last_buf` | 这是最后一块数据 |
| `last_in_chain` | 这是链上最后一个 buf |

`shadow` 是 buf 的「影子」：同一个 buf 的两种视图。一个 buf 既有文件视图
又有内存视图时，`shadow` 指向另一个 buf，后者用 `last_shadow` 标记自己是影子。

典型用户是 SSI 过滤器（SSI = Server Side Includes，服务端包含）：
文件 buf 被 SSI 指令替换成内存内容，原文件 buf 成影子。

`ngx_create_temp_buf()`（`src/core/ngx_buf.c:ngx_create_temp_buf`）是创建 buf 的标准做法：
先 `ngx_calloc_buf()` 拿清零结构体，再分配内存摆好指针 —— 注意 `pos` 和 `last`
**都等于 `start`**，刚建好时里面没有数据：

```c
// src/core/ngx_buf.c:38-44
    b->pos = b->start;
    b->last = b->start;
    b->end = b->last + size;
    b->temporary = 1;

    return b;
}
```

> **坑**：`ngx_alloc_buf()` / `ngx_calloc_buf()`（`src/core/ngx_buf.h:ngx_calloc_buf`）
> **只分配结构体，不分配数据内存**。`ngx_calloc_buf()` 出来的 buf，`start`/`end`
> 全是 NULL，往 `pos` 写就是段错误。要连内存一起分配就用 `ngx_create_temp_buf()`。

## 6.2 chain：把 buf 串起来

### 6.2.1 只有两个字段

`ngx_chain_t` 简单得让人意外（`src/core/ngx_buf.h:ngx_chain_s`）：

```c
// src/core/ngx_buf.h:59-62
struct ngx_chain_s {
    ngx_buf_t    *buf;
    ngx_chain_t  *next;
};
```

```
   ngx_chain_t                ngx_buf_t
  +-------------+         +---------------------+
  | buf -------+-------->| pos    | last       |
  | next ------+--.       | file_pos| file_last |
  +-------------+  |       | start  | end        |
                   `------>| tag / file / shadow |
                          | next chain node ...  |
```

**一个 buf 指针 + 一个 next 指针，就是一条链。** 为什么不用数组？

因为 buf 的**长度是可变的**：可能装 4KB，也可能装 0 字节，也可能装整个文件。
数组得给每个元素固定大小的结构；链表则每个 buf 独立分配、独立长度，还能把
「文件里的数据」和「内存里的数据」混在同一条链上。

链上还有两个特殊成员：`ngx_chain_t **free`（空闲链表）和 `ngx_chain_t **busy`
（已用链表），挂在 `ngx_http_request_body_t` 里（`src/http/ngx_http_request.h:ngx_http_request_body_t`）：
`bufs` 是攒好的请求体，`free` 是回收站，`busy` 是处理中、暂不能回收的。

### 6.2.2 分配与回收：free 链表

`ngx_alloc_chain_link()`（`src/core/ngx_buf.c:ngx_alloc_chain_link`）是典型的「先看回收站，
没有再分配」：取 `pool->chain` 这个**空闲链表**的头，没有才 `ngx_palloc` 新的。
回收是 `ngx_free_chain()`（`src/core/ngx_buf.h:ngx_free_chain`），一个宏。

批量回收在 `ngx_chain_update_chains()`（`src/core/ngx_buf.c:ngx_chain_update_chains`）：把 `out`
链接到 `busy` 链尾，再遍历 `busy`，把**长度为 0 的 buf** 重置成空的
（`pos = last = start`），扔回 `free` 链表。

注意遍历开头的 `tag` 检查（`src/core/ngx_buf.c:ngx_chain_update_chains`）：`tag` 是**归属标记**，
确认这个 buf 是不是本模块的。不匹配的链节直接 free 掉 —— 这是防止**跨 pool
复用**的保险栓：它会被挂到 `pool->chain` 上，下一个使用者可能来自完全不同的
请求。

## 6.3 请求体：怎么被读成一条链

### 6.3.1 入口与缓冲尺寸

请求体从 `ngx_http_read_client_request_body()`
（`src/http/ngx_http_request_body.c:ngx_http_read_client_request_body`）开始，第一件事是决定**读缓冲多大**：

```c
// src/http/ngx_http_request_body.c:191-199
    } else {
        size = clcf->client_body_buffer_size;
    }

    rb->buf = ngx_create_temp_buf(r->pool, size);
    if (rb->buf == NULL) {
        rc = NGX_HTTP_INTERNAL_SERVER_ERROR;
        goto done;
    }
```

规则很直接（`src/http/ngx_http_request_body.c:ngx_http_read_client_request_body`）：不是 chunked 且
剩余长度 `rb->rest` 比缓冲区小，就把缓冲区缩到刚好装下剩余数据，读多少要
多少；否则用 `client_body_buffer_size`（默认 16KB，见
`src/http/ngx_http_core_module.c:ngx_http_core_postconfiguration`）。

chunked 是 HTTP 的分块传输编码（`Transfer-Encoding: chunked`）——
请求头里不写总长度，每个块自带长度，客户端读到末尾才结束。所以它长度未知，
只能用固定大小的缓冲区。

**注意 `rb->buf` 是一个 buf，不是链。** 它是读请求体时反复复用的那块内存
—— 数据先堆在这一个 buf 里，再被 filter 链切到真正的链上。

**读循环**在 `ngx_http_do_read_client_request_body()`
（`src/http/ngx_http_request_body.c:ngx_http_do_read_client_request_body`）：读进 `rb->buf` → 塞进一条
单节点的链 → 交给 filter 链，每读满一块就交一次。

这里的 filter 链是 nginx 处理请求体的一串过滤器：数据先过 length_filter 或
chunked_filter，再过 save_filter 落到 `rb->bufs`。6.3.2 展开。

两个要点：`size = rb->buf->end - rb->buf->last` 是**剩余空间**，
`rest = rb->rest - (rb->buf->last - rb->buf->pos)` 是**还欠多少**，两者取小，
所以永远读不满一块就停。

读完后 `rb->buf` 会被**重置**（`src/http/ngx_http_request_body.c:ngx_http_do_read_client_request_body`），
下一轮接着用同一块内存 —— **这就是为什么它不需要是链。**

### 6.3.2 三个 filter

`ngx_http_request_body_filter()`（`src/http/ngx_http_request_body.c:ngx_http_request_body_filter`）
是分发器：

```c
// src/http/ngx_http_request_body.c:991-1000
static ngx_int_t
ngx_http_request_body_filter(ngx_http_request_t *r, ngx_chain_t *in)
{
    if (r->headers_in.chunked) {
        return ngx_http_request_body_chunked_filter(r, in);

    } else {
        return ngx_http_request_body_length_filter(r, in);
    }
}
```

- **length_filter**（`src/http/ngx_http_request_body.c:ngx_http_request_body_length_filter`）：普通请求。
  按 `rb->rest` 切分输入链，切一块就往 `rb->bufs` 尾部挂一个新 buf。新 buf 的
  `start`/`pos`/`last`/`end` 直接抄自输入 buf，**只改 `pos` 切点** ——
  这就是「零拷贝」：请求体数据从没被复制过。
- **chunked_filter**（`src/http/ngx_http_request_body.c:ngx_http_request_body_chunked_filter`）：处理
  `Transfer-Encoding: chunked`，额外解析 chunk 长度行。
- **save_filter**（`src/http/ngx_http_request_body.c:ngx_http_request_body_save_filter`）：链的终点。

### 6.3.3 save_filter：链的终点

save_filter 干两件事：把链整理进 `rb->bufs`，以及决定要不要落盘。

整理链的部分（`src/http/ngx_http_request_body.c:ngx_http_request_body_save_filter`）非常朴素 —— 给每个
输入 buf 配一个链节（`ngx_alloc_chain_link()`），挂到 `rb->bufs` 尾巴上，
`tl->buf = cl->buf; *ll = tl; ll = &tl->next;` 三行就完事。

落盘的部分在后面（`src/http/ngx_http_request_body.c:ngx_http_request_body_save_filter`）：如果
`rb->rest` 还大于 0（数据没收完）或者开了 `client_body_in_file_only`，就调
`ngx_http_write_request_body()` 把请求体写进临时文件，之后 `rb->bufs` 里挂的
是一个**文件 buf**：

```c
// src/http/ngx_http_request_body.c:1391-1398
            ngx_memzero(b, sizeof(ngx_buf_t));

            b->in_file = 1;
            b->file_last = rb->temp_file->file.offset;
            b->file = &rb->temp_file->file;

            rb->bufs = cl;
        }
```

`in_file = 1` 意味着**同一个 buf 结构，现在描述的是文件里的数据**，
`ngx_buf_size()` 会自动改走 `file_last - file_pos` 那条路。

## 6.4 输出：链怎么写出去

### 6.4.1 ngx_output_chain：两条分支

`ngx_output_chain()`（`src/core/ngx_output_chain.c:ngx_output_chain`）是输出的总入口，
它遍历输入链，对每个 buf 问一句：**能直接用吗？**

判断函数是 `ngx_output_chain_as_is()`（`src/core/ngx_output_chain.c:ngx_output_chain_as_is`）：

```c
// src/core/ngx_output_chain.c:297-305
    if (ctx->need_in_memory && !ngx_buf_in_memory(buf)) {
        return 0;
    }

    if (ctx->need_in_temp && (buf->memory || buf->mmap)) {
        return 0;
    }

    return 1;
```

于是有**两条分支**：

- **as-is（零拷贝）**：buf 内容符合要求，就**直接把链节挂到输出链上**，一个
  字节都不复制。
- **copy（复制）**：不符合要求，就 `memcpy` 到一块自己的内存里
  （`ngx_output_chain_copy_buf()`，`src/core/ngx_output_chain.c:ngx_output_chain_copy_buf`），或
  从文件读出来（`ngx_read_file()`，`src/os/unix/ngx_files.c:ngx_write_file`）。

### 6.4.2 ngx_chain_writer：最后一段路

输出链攒好了，交给 `ngx_chain_writer()`
（`src/core/ngx_output_chain.c:ngx_chain_writer`），它做最后一件事：把链交给连接的
`send_chain` 回调（`src/core/ngx_output_chain.c:send_chain`）。

unix 上 `c->send_chain` 就是 `ngx_writev_chain()`
（`src/os/unix/ngx_writev_chain.c:ngx_writev_chain`），它把链**转成 iovec 数组**，然后
一次 `writev()` 写出去。

iovec 是 `writev()` 的参数结构：一个「内存地址 + 长度」的组合，
一组 iovec 就是一次 `writev()` 能写出去的多个片段。

转换函数 `ngx_chain_to_iovec()`（`src/os/unix/ngx_files.c:ngx_chain_to_iovec`）的合并规则
是**地址连续**：

```c
// src/os/unix/ngx_files.c:366-380
        size = cl->buf->last - cl->buf->pos;

        if (prev == cl->buf->pos) {
            iov->iov_len += size;

        } else {
            if (n == vec->nalloc) {
                break;
            }

            iov = &vec->iovs[n++];

            iov->iov_base = (void *) cl->buf->pos;
            iov->iov_len = size;
        }
```

`prev` 记着上一个 iovec 结尾的地址，等于当前 buf 的 `pos` 就说明两块内存
挨着，可合并成一个 iovec（`iov_len` 直接加）；不连续就新开一个。

这个规则有实际意义：**请求体链上的 buf 常常是连续的一段内存**（length_filter
只是切指针，没换内存），合并后 iovec 数量大幅下降，一次 `writev()` 就写完。

只写出五个字节时，链首一定移动了吗？在[短写与输出链](/labs/nginx/#chain)里改动 A 的长度，检查 B 的 pos 是否跟着变化。

## 6.5 临时文件缓冲：什么时候出现

### 6.5.1 两条落盘路径

**请求体落盘**由 `client_body_in_file_only` 控制
（`src/http/ngx_http_core_module.c:ngx_http_update_location_config`）：打开它就设
`r->request_body_in_file_only = 1`，请求体**从头到尾只走文件**。

落盘在 `ngx_http_write_request_body()`（`src/http/ngx_http_request_body.c:ngx_http_write_request_body`）：
懒创建 `ngx_temp_file_t`，第一次写时才建文件，之后用
`ngx_write_chain_to_temp_file()`（`src/core/ngx_file.c:ngx_write_chain_to_temp_file`）写入。

**上游响应落盘**是另一套机制，由 `proxy_buffering` 和
`proxy_max_temp_file_size` 控制，代码在 `src/event/ngx_event_pipe.c` —— 那里
把上游读到的 buf 一边转发给下游、一边写进临时文件：

```c
// src/event/ngx_event_pipe.c:268-277
            } else if (p->cacheable
                       || p->temp_file->offset < p->max_temp_file_size)
            {

                /*
                 * if it is allowed, then save some bufs from p->in
                 * to a temporary file, and add them to a p->out chain
                 */

                rc = ngx_event_pipe_write_chain_to_temp_file(p);
```

条件是 **`p->cacheable || p->temp_file->offset < p->max_temp_file_size`**：
要么这个响应**根本不该缓存**（`cacheable` 为假说明是 `no-cache` 之类响应），
那就随便写；要么临时文件还没超过 `proxy_max_temp_file_size`。

### 6.5.2 两条路径的对比

| | 请求体落盘 | 上游响应落盘 |
| --- | --- | --- |
| 触发条件 | `client_body_in_file_only` 打开 | `proxy_buffering on` 且超出内存缓冲 |
| 实现位置 | `ngx_http_request_body.c` | `ngx_event_pipe.c` |
| 文件怎么用 | `rb->bufs` 换成**文件 buf** | 内存 buf 链与文件 buf 链**并存** |
| 谁消费 | `r->request_body`（转给上游） | 下游客户端 |

一句话：**请求体是「二选一」（要么内存要么文件），上游响应是「两者都有」** ——
内存里放前面一段，后面的在文件里，用 `in_file` 标记区分。

## 6.6 小结

- **`ngx_buf_t` 有两组指针**：`start`/`end` 是内存边界，`pos`/`last` 是数据
  边界；数据还可以来自文件，`ngx_buf_size()`（`src/core/ngx_buf.h:ngx_buf_size`）
  自动在两者间选。
- **`ngx_chain_t` 只有两个字段**（`src/core/ngx_buf.h:ngx_chain_s`），但 buf 长度可变、
  还能混装内存和文件数据，链表比数组更合适。
- **请求体的路径**：socket → `rb->buf`（一块复用内存）→ filter 链（length /
  chunked）→ save_filter → `rb->bufs`。length_filter 只改 `pos` 切点，
  **不复制**。
- **输出的路径**：`ngx_output_chain()` 判断能不能零拷贝，能就挂链，不能就
  `memcpy`；`ngx_chain_writer()` 交给 `writev`，`ngx_chain_to_iovec()` 把
  **地址连续**的 buf 合并成一个 iovec。
- **临时文件缓冲有两条独立路径**：请求体（`client_body_in_file_only`，二选一）
  与上游响应（`proxy_buffering`，并存）。

## 6.7 排查清单：数据出问题先看什么

| 现象 | 先看什么 | 本文哪一节 |
| --- | --- | --- |
| 请求体内容乱码或串了 | length_filter 切的是不是只改了 `pos` 切点 | 6.3.2 |
| 读大文件时内存暴涨 | `client_body_in_file_only` 有没有开 | 6.5.1 |
| 临时文件涨得比预期快 | `proxy_max_temp_file_size` 和 `proxy_buffering` 怎么配的 | 6.5.1 |
| 上游响应被截断 | `rb->bufs` 里挂的是内存 buf 还是文件 buf | 6.5.2 |
| 写出去的响应很碎 | buf 的地址是不是连续的（决定 iovec 能不能合并） | 6.4.2 |
| 段错误发生在刚建好的 buf 上 | 是不是用了 `ngx_alloc_buf()` 而没分配数据内存 | 6.1.1 |

## 6.8 下一篇

下一阶段 L4「配置与查找」：内存切出来、数据也串好了，接下来 nginx 怎么把
一份配置文件变成一棵查找树 —— `server` 与 `location` 到底是怎么被匹配上的。

继续读：[指令解析](../../L4-configuration/learning-path/07-指令解析.md)

## 参考资料

- 源码树：`/work/ai/cwork/nginx`（nginx 1.31.11，HEAD `e76b6746c`）
- buffer 与 chain：`src/core/ngx_buf.h`、`src/core/ngx_buf.c`
- 请求体：`src/http/ngx_http_request_body.c`、`src/http/ngx_http_request.h`
- 输出链：`src/core/ngx_output_chain.c`、`src/os/unix/ngx_writev_chain.c`、
  `src/os/unix/ngx_files.c`；临时文件：`src/event/ngx_event_pipe.c`
