---
description: "nginx 的心脏长什么样：worker 的事件循环如何醒来、定时器怎么和 IO 事件共存、epoll 是水平触发还是边缘触发，以及 ngx_event_t 上每个标志位的真实含义。行号基于 1.31.11 实测。"
---

# epoll 与事件循环

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：worker 循环骨架、ngx_process_events_and_timers() 的七个步骤、rbtree 定时器与 epoll_wait 超时的共存、epoll 后端的注册与注销、一次 epoll_wait 返回后的分发路径、ngx_event_t 标志位逐个拆解。 | 2026-12-04 |

> nginx 不是「一个线程一个请求」，是**一个线程管成千上万条连接**。
> 所有请求的推进，最后都挂在同一个函数上：`ngx_process_events_and_timers()`。
>
> 这篇只做一件事：把这个函数拆开。
> **一个 worker 进程凭什么能同时管住上万条连接、还不漏掉超时任务？**
> 答案全在这一个函数里，而它本身只有几十行。本文按「什么时候醒、
> 醒来做什么」的顺序把它讲完——读完你就能自己去读 `src/event/ngx_event.c` 了。
>
> 读完之后你应该能回答：
> 1. worker 进程的主循环长什么样？一次迭代做了哪几件事？
> 2. 定时器没有独立的线程，它凭什么能准时把 worker 叫醒？
> 3. nginx 用的是 epoll 的水平触发还是边缘触发？哪条路径是例外？
> 4. `ngx_event_t` 上 `ready` / `active` / `timedout` / `delayed` 各是什么意思？
> 5. 一次 `epoll_wait()` 返回之后，事件是怎么派发到具体 handler 的？

本文所有行号基于 `/work/ai/cwork/nginx`，版本是 **nginx 1.31.11**
（mainline，HEAD `e76b6746c`）。

## 3.1 一个 worker 的主循环

master 只做三件事：读配置、fork worker、发信号。真正干活的是 worker，全部工作写在
`src/os/unix/ngx_process_cycle.c` 的 `ngx_worker_process_cycle()` 里，循环体短得
出奇（`src/os/unix/ngx_process_cycle.c:ngx_worker_process_cycle`）：

```c
// src/os/unix/ngx_process_cycle.c:749-751
        ngx_log_debug0(NGX_LOG_DEBUG_EVENT, cycle->log, 0, "worker cycle");

        ngx_process_events_and_timers(cycle);
```

**循环里只有一件事** —— 调用 `ngx_process_events_and_timers()`；退出、重开日志这些分支
都挂在循环体前后，不打断它。

```
  ngx_worker_process_cycle()      src/os/unix/ngx_process_cycle.c:740
           │ 每轮都调
           ▼
  ngx_process_events_and_timers() src/event/ngx_event.c:195
   ┌───────┼──────────────┐
 算超时   epoll_wait()   过期定时器
(查rbtree)  ←睡在这      (扫rbtree)
   └─────► 唤醒 ◄──────────┘
           ▼
      处理 IO 事件 ────► 处理超时事件
```

关键点：**worker 大部分时间睡在 `epoll_wait()` 里**。醒来的方式只有两种 ——
有 fd 可读/可写（内核唤醒），或者等待时间到了（该跑定时器了）。

## 3.2 骨架：`ngx_process_events_and_timers()` 的七步

函数名已经说明了职责：**处理事件 + 处理定时器**。前半段算出这次能睡多久
（`src/event/ngx_event.c:ngx_process_events_and_timers`），后半段是真正干活的部分：

```c
// src/event/ngx_event.c:252-264
    ngx_log_debug1(NGX_LOG_DEBUG_EVENT, cycle->log, 0,
                   "timer delta: %M", delta);

    ngx_event_process_posted(cycle, &ngx_posted_accept_events);

    if (ngx_accept_mutex_held) {
        ngx_shmtx_unlock(&ngx_accept_mutex);
    }

    ngx_event_expire_timers();

    ngx_event_process_posted(cycle, &ngx_posted_events);
}
```


| # | 做什么 | 为什么这么排 |
| --- | --- | --- |
| 1 | 查定时器树算睡眠时长 | 睡多久取决于最近的那个定时器（那棵树见 3.3） |
| 2 | 抢 accept mutex | 多 worker 共享监听 fd 时要排队 |
| 3 | 处理 next 队列，超时改成 0 | 有活要干就别睡了 |
| 4 | `ngx_process_events()` 去睡 | `epoll_wait()` 在这里 |
| 5 | 处理 accept 事件队列 | accept 单独一个队列，优先级高 |
| 6 | 释放 accept mutex | accept 做完就还锁 |
| 7 | 过期定时器 + 处理普通队列 | 收尾 |

表里有三个词第一次出现，先说清楚：

- **accept mutex（接收互斥锁）**：多个 worker 共享同一个监听 socket 时，
  同一时刻只让一个 worker 去 accept。没有这把锁，epoll 会把「有新连接」
  通知给**每个** worker，同一个连接被反复唤醒，唤醒量放大 N 倍。
- **next 队列**：`ngx_posted_events`——「这一轮先记下来、下一轮再处理」的
  事件暂存处。用它是为了把耗时的活（accept、SSL 握手）挪出主循环，
  别让正在睡觉的 worker 被拖住。
- **accept 队列**：同样是暂存队列，但只装 accept 事件，而且优先级更高
  （原因见 3.5.2）。

> **坑（很多二手资料都讲反了）**
>
> 常见说法是「nginx 先处理定时器，再处理 IO 事件」。**这不对。**
> 真实顺序是：**先查定时器（算睡眠时长）→ 睡 → 处理 IO → 最后过期定时器**。
>
> 「查」和「过期」是两回事：`ngx_event_find_timer()` 在**睡之前**跑，只回答
> 「最近的那个定时器还有多久到期」，答案就是 `epoll_wait()` 的超时参数；
> `ngx_event_expire_timers()` 在**醒之后**跑，才摘出到期的定时器、调 handler。
>
> 为什么过期放在 IO 之后？因为 IO 处理可能很慢（写文件、SSL 握手），放在后面，
> 这一轮 IO 结束就把**所有**已到期的定时器一次性收掉。

## 3.3 定时器：一棵红黑树，不是一个线程

nginx 没有 `timerfd`，没有 `timer_create`，没有独立的定时器线程。它的定时器
就是**一棵按到期时间排序的红黑树**，根在 `ngx_event_timer_rbtree`
（`src/event/ngx_event_timer.c:ngx_event_timer_rbtree`）。

树上的节点不是独立结构体，而是**内嵌在 `ngx_event_t` 里的
`ngx_rbtree_node_t`**（`src/event/ngx_event.h:ngx_event_s`）——一个连接本来就有
read/write 两个事件，定时器直接长在事件上，不要时整个事件一起释放。

### 3.3.1 挂上去与问「能睡多久」

`ngx_add_timer()` 是 `ngx_event_add_timer()` 的宏别名
（`src/event/ngx_event.h:ngx_add_timer`），本体是个 `static ngx_inline`。

它先算到期时刻 `key = ngx_current_msec + timer`，再和旧的到期时间比一比：
差值绝对值不到 `NGX_TIMER_LAZY_DELAY` 就**直接用旧的，不动树**
（`src/event/ngx_event_timer.h:ngx_event_add_timer`）。

`NGX_TIMER_LAZY_DELAY` 是 300 毫秒（`src/event/ngx_event_timer.h:NGX_TIMER_LAZY_DELAY`）。对绝大多数连接
来说「早 300ms 触发」和「晚 300ms 触发」没区别，但省掉了一次红黑树的删除加插入。
高并发短连接场景下这个优化很值钱。

反过来，「能睡多久」只有一句复杂度：红黑树的最小值就是最先到期的定时器
（`src/event/ngx_event_timer.c:ngx_event_find_timer`）。树空返回 `NGX_TIMER_INFINITE`
（永远阻塞在 `epoll_wait()` 里）；返回 0 表示**已经有过期的了**，
这次 `epoll_wait()` 超时参数是 0，**不睡，立刻回去干活**。

### 3.3.2 收掉

`ngx_event_expire_timers()`（`src/event/ngx_event_timer.c:ngx_event_expire_timers`）是一个 while
循环，把**所有**已到期的定时器在这一轮里清掉。摘出来之后做两件事：清 `timer_set`，
置 `timedout`，然后调 handler：

```c
// src/event/ngx_event_timer.c:90-94
        ev->timer_set = 0;

        ev->timedout = 1;

        ev->handler(ev);
```

**`ev->timedout = 1` 是唯一的信号**。handler 收到事件时先看 `timedout`，才知道「我是被
超时叫醒的」，而不是「有数据来了」。

在[事件循环与定时器](/labs/nginx/#timer)里固定 3 ms 收到事件。若回调本身要跑 4 ms，原定 5 ms 的超时处理最早能在什么时候开始？

## 3.4 epoll 后端：注册、注销、水平还是边缘

先把两个词说清楚，后面的代码才读得懂：

- **水平触发（LT，Level-Triggered）**：只要 socket 的接收缓冲区里**还有数据**，
  内核每次 `epoll_wait()` 都会告诉你「这个 fd 可读」。你读不干净，它就一直报。
- **边缘触发（ET，Edge-Triggered）**：只在**状态发生变化**的那一刻通知一次。
  比如缓冲区从 0 字节变成 100 字节，报一次；你读了 60 字节，缓冲区从 100 变成 40
  ——**不报**。

一句话记法：**水平触发是「现在还有货」，边缘触发是「刚刚进货了」。**

nginx 的主路径用水平触发。代价是同一批数据会被重复通知，收益是**不用自己
记账「上次读到哪了」**——水平触发下，只要缓冲区里还有东西，它就一定还会报。
边缘触发则要求你一次读到 `EAGAIN`，否则剩下的数据可能就永远不再通知你了。

`src/event/modules/ngx_epoll_module.c` 里有一排 `ngx_event_actions` 函数指针：
上层只认 `ngx_add_event()` 这种抽象动作，具体落到哪个系统调用由后端决定。

epoll 后端初始化时把这排指针装到全局
（`src/event/modules/ngx_epoll_module.c:ngx_epoll_init`），同时设好 `ngx_event_flags` ——
这几个 bit 是事件层的「方言表」（`src/event/ngx_event.h:NGX_USE_LEVEL_EVENT`）：

| 标志 | 值 | 含义 |
| --- | --- | --- |
| `NGX_USE_LEVEL_EVENT` | `0x01` | 过滤器要求「读/写干净」——select、poll |
| `NGX_USE_CLEAR_EVENT` | `0x04` | 通知一次就删，收到后要重新注册——kqueue、epoll |
| `NGX_USE_GREEDY_EVENT` | `0x20` | 必须一直读到 `EAGAIN` 为止——epoll |
| `NGX_USE_EPOLL_EVENT` | `0x40` | 后端是 epoll |

`NGX_USE_GREEDY_EVENT` 的实际影响在 `src/os/unix/ngx_recv.c:ngx_unix_recv`：读到的字节数
少于请求的字节数，**不**说明读空了 —— 只有 `EAGAIN` 能证明读空，所以 epoll 路径下
`rev->ready` 不会被清掉。

### 3.4.1 注册：`ngx_epoll_add_event()`

```c
// src/event/modules/ngx_epoll_module.c:606-612
    if (e->active) {
        op = EPOLL_CTL_MOD;
        events |= prev;

    } else {
        op = EPOLL_CTL_ADD;
    }
```

这里有个容易看漏的设计：**nginx 的 read / write 是两个独立的 `ngx_event_t`，
但 epoll 里一个 fd 只有一个注册项。**

所以 nginx 得自己记住「这个 fd 现在注册了哪些方向」——办法是看**对方**事件的
`active` 位：如果 `c->write->active` 为真，说明 fd 已经在 epoll 里了，
那就用 `EPOLL_CTL_MOD` 把新方向**并进去**（`events |= prev`）。

注册的事件掩码来自 `NGX_READ_EVENT` / `NGX_WRITE_EVENT`，在 epoll 平台上是
`EPOLLIN|EPOLLRDHUP` 和 `EPOLLOUT`（`src/event/ngx_event.h:NGX_READ_EVENT`）。

**注意里面没有 `EPOLLET`。** 也就是说 **nginx 的 epoll 主路径是水平触发**：
数据没读完，内核还会一直报，nginx 读一次处理不完，原样还回去即可。

`ee.data.ptr` 存的是**连接指针 | instance 位**
（`src/event/modules/ngx_epoll_module.c:ngx_epoll_add_event`），把指针塞进 `void *` 省掉了「fd →
connection」的一次查表；多出来的最低位是 `instance`，用来识别过期事件（见 3.5.1）。

注销走 `ngx_epoll_del_event()`（`src/event/modules/ngx_epoll_module.c:ngx_epoll_del_event`），
有一处**优化**。

关连接时内核本来就会把 fd 从 epoll 队列里摘掉，所以 nginx 不多做一次
`EPOLL_CTL_DEL` 系统调用，只把 `active` 位清掉。

### 3.4.2 唯一的边缘触发路径

上面说的 `ngx_epoll_add_event()` 是水平触发。但 nginx 还有另一个函数
`ngx_epoll_add_connection()`，走 `ngx_add_conn` 这条抽象动作
（`src/event/ngx_event.h:ngx_add_conn`）：

```c
// src/event/modules/ngx_epoll_module.c:703-706
    struct epoll_event  ee;

    ee.events = EPOLLIN|EPOLLOUT|EPOLLET|EPOLLRDHUP;
    ee.data.ptr = (void *) ((uintptr_t) c | c->read->instance);
```

**这里是边缘触发**（`EPOLLET`），而且读写一次性全注册。这条路径用在**主动连出去**
的连接上 —— 比如 nginx 反代后端时（`src/event/ngx_event_connect.c:ngx_event_connect_peer`）。
边缘触发只在状态变化时通知一次，所以必须一次把读和写都注册上，并假设「通知到了
就一定有事可做」。

> **坑**：别被 `NGX_USE_CLEAR_EVENT` 的注释误导 ——
> 那句「notifies only the changes and an initial
> level」描述的是 **kqueue 的 EV_CLEAR 语义**，被 epoll 借用了同一个 flag 名。
> 它对 epoll 的含义是「收到通知后需要重新注册」，与**触发模式**是两回事。

## 3.5 一次 `epoll_wait()` 返回之后发生了什么

`ngx_epoll_process_events()` 是后端的 `ngx_process_events()` 实现，先睡
（`src/event/modules/ngx_epoll_module.c:ngx_epoll_process_events`）：

| 情况 | `events` | nginx 怎么办 |
| --- | --- | --- |
| 正常 | > 0 | 进分发循环 |
| 超时 | 0 | 返回 `NGX_OK`，让上层去过期定时器 |
| 被信号打断 | -1 + `EINTR` | 记一条 INFO 日志，返回 `NGX_OK` |

**被信号打断不算错误** —— master 给 worker 发信号（reload、quit）时，`epoll_wait()`
就是这么醒来的。

### 3.5.1 先剔除过期事件

拿到 `event_list` 之后逐条处理，第一件事是**剔除过期事件**
（`src/event/modules/ngx_epoll_module.c:ngx_epoll_process_events`）：把 `data.ptr` 里的指针和
`instance` 位拆开。

如果 `c->fd == -1` 或者 `rev->instance` 和当初注册进去的那个对不上，
说明这条事件指向的是**已经被关掉的连接**，直接 `continue` 扔掉。

**为什么需要这道过滤？** `epoll_wait()` 一次返回 100 个事件，nginx 处理到第 3 个
时那个连接被关掉了、fd 也被 close 了，但 `event_list` 里第 50 条还指着它 ——
不去重，第 50 条就会被派发到**一个已经释放掉的连接上**，经典 use-after-free。

解法就是那个 `instance` 位：`ngx_get_connection()` 每次复用连接时把
`rev->instance` **取反**（`src/core/ngx_connection.c:ngx_get_connection`），注册时把当时的
instance 塞进指针最低位，派发时对比，**对不上就是过期事件，扔掉**。

### 3.5.2 再把事件派发出去

`EPOLLERR` / `EPOLLHUP` 不会单独触发 read/write handler，nginx 强行把它们并进
`EPOLLIN|EPOLLOUT`（`src/event/modules/ngx_epoll_module.c:ngx_epoll_process_events`）。

这样至少有一个活着的 handler 会被调用，它内部再 `getsockopt(SO_ERROR)`
拿真正的错误码。然后是读事件的派发
（`src/event/modules/ngx_epoll_module.c:ngx_epoll_process_events`）：

```c
// src/event/modules/ngx_epoll_module.c:891-902
            rev->ready = 1;
            rev->available = -1;

            if (flags & NGX_POST_EVENTS) {
                queue = rev->accept ? &ngx_posted_accept_events
                                    : &ngx_posted_events;

                ngx_post_event(rev, queue);

            } else {
                rev->handler(rev);
            }
```

写事件几乎一样（`src/event/modules/ngx_epoll_module.c:ngx_epoll_process_events`），同样要求
`&& wev->active`：**只有当前处于「已注册」状态的事件才会被派发**。这是水平触发
的必然要求 —— 一个 nginx 主动关掉读兴趣的连接，即使内核还报可读，
nginx 也不会去处理它。

`flags & NGX_POST_EVENTS` 什么时候是开的？看 `src/event/ngx_event.c:ngx_process_events_and_timers`：
多 worker 共享监听套接字时（`accept_mutex on`），一旦抢到锁就置上这个 flag，
于是所有事件**先入队、后统一处理**。

这么做是为了**公平**：抢到锁的 worker 先收集事件再挨个处理，处理完就放锁；
不排队的话它会一路同步处理完，别人只能干等。

入队之后由 `ngx_event_process_posted()`
（`src/event/ngx_event_posted.c:ngx_event_process_posted`）统一执行，它被调**两次** —— 一次处理
accept 队列，一次处理普通队列，分开是为了让 accept 优先。

## 3.6 `ngx_event_t`：一串标志位各是什么意思

前面几节反复出现 `rev->ready`、`wev->active`、`ev->timedout`——它们都是
`ngx_event_t` 上的位标志。这节把它们一次讲全。

事件层的核心结构体是 `ngx_event_t`（`src/event/ngx_event.h:ngx_event_s`），它只有一个
`void *data` 加上一堆位标志。

为什么全是位标志？因为 `ngx_event_t` 是**按数量预分配**的 ——
`worker_connections` 有多少就有多少个（`src/event/ngx_event.c:ngx_event_process_init`），
把状态压成 bit，内存才省得下来。关键标志逐个拆解：

| 标志 | 含义 | 谁写它 |
| --- | --- | --- |
| `active` | 这个方向已经注册进内核了 | `ngx_epoll_add_event()` / `del_event()` |
| `ready` | 上次读/写没读干净，可能还有数据 | 事件循环置 1，`ngx_recv()` 读到 `EAGAIN` 时清 0 |
| `timedout` | 这个事件是被定时器叫醒的 | `ngx_event_expire_timers()` 置 1 |
| `timer_set` | 这个事件在 rbtree 上挂了定时器 | `ngx_event_add_timer()` / `del_timer()` |
| `delayed` | 这次读写被主动推迟了 | 限速 / 延迟发送逻辑 |
| `eof` / `error` | 读到文件末尾 / 出错了 | IO 层 |
| `pending_eof` | 内核报告对端半关闭，但数据可能还没读完 | 见到 `EPOLLRDHUP` 时置 1 |
| `closed` | 这个 `ngx_event_t` 是空闲的、可以复用 | 初始化置 1，复用时清 0 |
| `instance` | 连接复用的代数，用来识别过期事件 | `ngx_get_connection()` 每次取反 |

> **坑：`ready` 不是「有数据」，是「上次没读完」**
>
> `ready = 1` 的准确含义是：**上次调用 `recv()` 之后，数据还没读到 `EAGAIN`**。
> 它是一个**残留状态**，不是一次性的通知。所以 handler 里要循环
> `while (rev->ready) { recv(); }`，直到 `recv()` 返回 `EAGAIN` 才清 0。
>
> 推论：`ready` 为 1 时 nginx **不需要**再把这个 fd 加回 epoll —— 水平触发下
> 数据还在内核缓冲区里，epoll 会继续报。`ngx_handle_read_event()` 里那句
> `if (!rev->active && !rev->ready)` 就是在表达这件事。

> **坑：`delayed` 不在 `ngx_handle_read_event()` 里**
>
> `delayed` 的语义是「**这次事件被推迟处理了**」，典型场景是限速：
> `src/http/ngx_http_write_filter_module.c:ngx_http_write_filter` 在超出 `limit_rate`
> 时把 `c->write->delayed = 1` 并挂一个定时器。
> 而 `ngx_handle_read_event()` **完全不看 `delayed`** —— 它只认 `active` 和 `ready`。
>
> `delayed` 真正起作用的地方在调用方，比如 `src/event/ngx_event_pipe.c:ngx_event_pipe`：
> 「如果这个事件被推迟了，就不要用常规的读超时去管它」——
> 推迟期间的超时由推迟它的那段逻辑自己负责。

## 3.7 `ngx_handle_read_event()`：什么时候把 fd 塞回 epoll

handler 处理完之后，往往要决定「还要不要继续监听这个方向」。这就是
`ngx_handle_read_event()` / `ngx_handle_write_event()` 的职责。epoll 分支
（`src/event/ngx_event.c:ngx_handle_read_event`）：

```c
// src/event/ngx_event.c:286-294
        if (!rev->active && !rev->ready) {
            if (ngx_add_event(rev, NGX_READ_EVENT, NGX_CLEAR_EVENT)
                == NGX_ERROR)
            {
                return NGX_ERROR;
            }
        }

        return NGX_OK;
```

**加上 `active` 判断**是 epoll 特有的。原因回到 `NGX_USE_CLEAR_EVENT`：这个 flag
的含义是「通知一次就清，得重新注册」。所以 kqueue 和 epoll 在这里一样 —— 只有在
**「没注册（`!active`）而且不 ready（说明确实想继续读）」**时才 add。

写方向多一个 `lowat`（`src/event/ngx_event.c:ngx_handle_write_event`），是「发送缓冲区剩余空间
小于 `lowat` 字节时不要急着写」的水位线。`send_lowat` 在 kqueue 上是
`NOTE_LOWAT`，epoll 没有对应实现。

epoll 路径下 `ngx_handle_read_event()` **永远不会**调用 `ngx_del_event()` ——
水平触发下数据没读完内核还会一直报，nginx 只需在 `rev->ready` 清 0 后**重新
add** 一次即可。

## 3.8 小结

- worker 的循环只有一件事：`ngx_process_events_and_timers()`（`src/event/ngx_event.c:ngx_process_events_and_timers`）。
- 一轮七步：算睡眠时长 → 抢 accept mutex → 处理 next 队列 → 睡 →
  处理 accept 队列 → 放锁 → 过期定时器 + 处理普通队列。
- **定时器不是「先处理」，是「先查询、后过期」**：查询决定 `epoll_wait()` 睡多久。
  定时器是一棵红黑树，节点内嵌在 `ngx_event_t` 里；`NGX_TIMER_LAZY_DELAY`
  （300ms）让小幅调整不必动树。
- **epoll 主路径是水平触发**；只有 `ngx_epoll_add_connection()` 是边缘触发。
- `EPOLLERR|EPOLLHUP` 被强行并进 `EPOLLIN|EPOLLOUT`，保证至少一个 handler 被调用；
  `instance` 位 + `ee.data.ptr` 拼指针，用来识别**过期事件**。
- `ready` 是「上次没读完」；`timedout` 是「被定时器叫醒的」；
  `delayed` 是「被主动推迟」，而它**不在** `ngx_handle_read_event()` 里。

## 3.9 排查清单：事件循环出问题时先看什么

想自己跟一遍循环：在 `src/os/unix/ngx_process_cycle.c` 的
`ngx_worker_process_cycle()` 打断点，看一次迭代里 `ngx_process_events_and_timers()`
被调用的顺序与它返回前后的日志。

事件循环的问题很少是「逻辑写错了」，多半是「某件事没人叫醒」。按这个顺序查：

| 现象 | 先看什么 | 本文哪一节 |
| --- | --- | --- |
| 定时器没按时跑 | 事件的 `timedout` 位有没有被置上 | 3.3.2 |
| 事件被丢掉 / 打到已释放的连接 | `rev->instance` 与注册时对不对得上 | 3.5.1 |
| 写出去的数据卡住不动 | `wev->delayed` 是不是被限速逻辑置上了 | 3.6 |
| 读事件反复被触发 | `rev->ready` 有没有在 `EAGAIN` 时清 0 | 3.6 |

## 3.10 下一篇

下一篇讲[连接管理](./04-连接管理.md)：连接是怎么被 accept 出来的、
connect 失败之后怎么重连、连接是怎么被关掉的、lingering close 是干什么的。

## 参考资料

- 源码树：`/work/ai/cwork/nginx`（nginx 1.31.11，HEAD `e76b6746c`）
- 关键文件：`src/event/ngx_event.c`（事件循环骨架）、`src/event/ngx_event.h`
  （`ngx_event_t` 与 `NGX_USE_*` 标志位）、`src/event/ngx_event_timer.c` 与
  `src/event/ngx_event_timer.h`（红黑树定时器）、`src/event/modules/ngx_epoll_module.c`
  （epoll 后端）、`src/os/unix/ngx_process_cycle.c`（worker 主循环）
