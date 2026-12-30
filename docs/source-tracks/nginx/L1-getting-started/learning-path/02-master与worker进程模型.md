---
description: "nginx 的 master 与 worker 各干什么？为什么 worker 数通常等于 CPU 核数？reload 时旧 worker 怎么优雅退场、服务为什么不断？worker 崩了谁来兜底？行号基于 1.31.11 实测。"
---

# master 与 worker 进程模型

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：master 与 worker 的职责边界、fork 链路、worker 数量与核数的关系、reload 时旧 worker 的退场、worker 崩溃后的收割与重启。 | 2026-12-04 |

> 上一章把「树长什么样」说清楚了。这一章回答另一个问题：
> **这棵树跑起来之后，是一个进程还是一群进程？**
>
> nginx 的复杂度都压在一个决定上 —— **谁来处理请求，谁来管进程**。
> 这个决定一旦想清楚，reload 为什么不断、worker 数为什么等于核数、
> master 崩了为什么要拉起整组，都会连成一条线。
>
> 这篇只做一件事：把「master 决定、worker 执行」这条分工讲透。
> **为什么 nginx 不能一个进程把活干完？** 答案是把「处理请求」和
> 「看管进程」拆开之后，可用性才绑得住。
>
> 读完之后你应该能回答：
> 1. master 到底做什么、worker 到底做什么？为什么 master 不能处理请求？
> 2. 为什么 worker 数通常等于 CPU 核数？`auto` 是怎么算出核数的？
> 3. reload 时旧 worker 怎么退场？服务为什么一秒都没断？
> 4. worker 崩了，是谁发现、谁负责拉起新 worker？
> 5. SIGQUIT、SIGTERM、SIGHUP、SIGWINCH 分别落到哪个函数上？

本文所有行号基于 `/work/ai/cwork/nginx`，版本是 **nginx 1.31.11**（mainline，HEAD `e76b6746c`）。

## 2.1 一台机器，两种角色

```
              ┌────────────────────────────┐
              │  master (pid 1000)         │
              │  读配置 / 管信号 / 不干活    │
              └─────────────┬──────────────┘
                            │ fork() × N
        ┌───────────────────┼───────────────────┐
   ┌────▼─────┐       ┌─────▼────┐       ┌──────▼────┐
   │ worker 0 │       │ worker 1 │       │ worker 2  │
   │ accept() │       │ accept() │       │ accept()  │
   │ 跑事件循环│       │ 跑事件循环│       │ 跑事件循环 │
   └──────────┘       └──────────┘       └───────────┘
        ▲                   ▲                   ▲
        └───────────────────┴───────────────────┘
                  共享同一个 listening socket
```

每个 worker 都是 master `fork()` 出来的**同构副本** —— 同一份配置、同一个 listening fd、同一块共享内存，但各自跑一份独立的事件循环。

（`fork()` 是 POSIX 的系统调用：子进程拿到父进程内存的一份**副本**，两边此后各改各的、互不影响。nginx 用它一次性复制出「配置已解析好、socket 已打开」的运行时，省掉每个 worker 重新解析配置的开销。）

角色不靠「进程名」区分，而是一个全局变量 `ngx_process`（`src/os/unix/ngx_process_cycle.h:ngx_process`）。它只有五个取值，也就是 nginx 的五种角色标签（`src/os/unix/ngx_process_cycle.h:NGX_PROCESS_SINGLE`）：

| 取值 | 是什么角色 | 在哪定下来 |
| --- | --- | --- |
| `SINGLE` | 单进程模式（不 fork worker） | `src/core/nginx.c:NGX_PROCESS_SINGLE` |
| `MASTER` | master 主进程 | `src/core/nginx.c:NGX_PROCESS_MASTER` |
| `SIGNALLER` | `nginx -s` 派出来送信号的那个进程 | `src/core/nginx.c:NGX_PROCESS_SIGNALLER` |
| `WORKER` | worker | `src/os/unix/ngx_process_cycle.c:NGX_PROCESS_WORKER` |
| `HELPER` | cache manager / cache loader | `src/os/unix/ngx_process_cycle.c:NGX_PROCESS_HELPER` |

`main()` 收尾处就是分叉点：

```c
// src/core/nginx.c:399-404
    if (ngx_process == NGX_PROCESS_SINGLE) {
        ngx_single_process_cycle(cycle);

    } else {
        ngx_master_process_cycle(cycle);
    }
```

| 事项 | master | worker |
| --- | --- | --- |
| 读配置文件 | ✅ 每次 reload 重读 | ❌ 继承解析结果 |
| 打开 listening socket | ✅（`ngx_init_cycle()` 里） | ❌ 只继承 fd |
| `accept()` 新连接 / 跑事件循环 | ❌ | ✅ |
| 收 SIGHUP / USR2 | ✅ | ❌ 忽略 |
| 收 QUIT / TERM / WINCH | ✅ | ✅ 含义不同 |
| `waitpid()` 收割子进程 / 拉起 worker | ✅ | ❌ |

> **master 和 worker 往同一个 error.log 写**，靠的是 `O_APPEND`（`src/os/unix/ngx_files.h:NGX_FILE_APPEND`）—— 内核保证每次 `write()` 原子地追加到文件末尾，所以多进程并发写不会互相踩，落盘那一下在 `src/core/ngx_log.c:ngx_log_error_core`。
>
> **nginx 没有「日志写进程」** —— 这点和 Apache 的 prefork 模型不一样，后面讲 worker 为什么不自己 fork 时会用到。

### 2.1.1 master 为什么不能处理请求

**第一，master 的主循环根本不是事件循环。** `ngx_master_process_cycle()` 主体是一个 `for ( ;; )`，只做三件事：处理上轮留下的标志位、`waitpid()` 收割子进程、然后 `sigsuspend()` 睡过去（`src/os/unix/ngx_process_cycle.c:sigsuspend`）。

它不 `epoll_wait`、不 `accept`、不碰任何连接。

**第二，master 是唯一的信号处理者，必须随时能被打断。** master 一进来就把管理类信号全部屏蔽掉（`src/os/unix/ngx_process_cycle.c:ngx_master_process_cycle`），然后在 `sigsuspend(&set)` 里「临时解除屏蔽地睡」，醒来先处理信号再继续。

（`sigsuspend()` 是 POSIX 的一个特别机制：它**临时**把先前屏蔽的信号恢复成未屏蔽状态再睡。所以「屏蔽」不是永久的——它挡的是信号处理函数在关键代码里被打断；而 `sigsuspend()` 这一睡，恰恰是专门用来「等着被信号叫醒」的。）

这个设计的前提是：**master 的全部工作量都是可中断的短操作**。一旦让它去读磁盘、写 socket、处理一个慢请求，「随时响应 SIGTERM」这个保证就没了。

**第三，master 崩了 = 整台服务器完蛋。** master 也在处理请求的话，一个请求里的 bug 就能直接干掉整个服务；worker 崩了只是少一个进程，master 会立刻补一个。**把「处理请求」和「看管进程」放进同一个进程，等于把可用性绑在一起。**

### 2.1.2 worker 为什么不能自己 fork

一句话：**worker 是「执行者」，不是「管理者」。**

1. **只有 master 知道全局状态。** 新的 worker 必须拿到一份**一致的**配置快照。master 在 `ngx_init_cycle()`（`src/core/ngx_cycle.c:ngx_init_cycle`）里解析完配置、打开 socket、分配共享内存之后才 fork —— worker 手里只有继承来的内存副本，没有「重新解析配置」的能力。

2. **子进程的收养关系只有 master 有。** master 用一张 `ngx_processes[]` 表记住每个子进程（`src/os/unix/ngx_process.h:ngx_spawn_proc_pt`），表里有 pid、退出状态、channel fd，还有 `respawn` / `just_spawn` / `exiting` / `exited` 四个标志位。worker 自己 fork 出孙进程，master 根本不知道它的存在 —— 孙进程崩了没人收割。

3. **master 才是信号的分发中枢。** master 给每个子进程建了一条 `socketpair`（`src/os/unix/ngx_process.c:socketpair`），这条通道上跑的是**命令**（`NGX_CMD_QUIT` / `NGX_CMD_TERMINATE` / `NGX_CMD_REOPEN`，见 `src/os/unix/ngx_process_cycle.h:NGX_CMD_REOPEN`），不是裸信号。命令可以携带参数、可以确认送达，而信号会丢。

   （`socketpair()` 是 POSIX 的「双向管道」：一次拿到两个彼此相连的 fd，往一个里写、另一个就能读到，两个方向都走得通。nginx 用它替代信号来给 worker 下命令。）

> **一句话总结**：master 负责「**决定**」，worker 负责「**执行**」。能做决定的进程必须保持简单、可靠、随时可中断；能崩溃的进程必须可以随便崩、崩了有人补。

## 2.2 启动链路：从 main() 到第一个 worker

```
main()
 ├─ ngx_init_cycle(&init_cycle)      解析配置、开 socket   src/core/nginx.c:300
 ├─ ngx_process = NGX_PROCESS_MASTER                    src/core/nginx.c:347
 ├─ ngx_init_signals(cycle->log)                        src/core/nginx.c:352
 └─ ngx_master_process_cycle(cycle)                     src/core/nginx.c:403
      ├─ sigprocmask() 屏蔽管理类信号   src/os/unix/ngx_process_cycle.c:99
      ├─ ngx_start_worker_processes()  src/os/unix/ngx_process_cycle.c:130
      │    └─ ngx_spawn_process() → fork()   src/os/unix/ngx_process.c:186
      └─ for( ;; ) { sigsuspend(); ... }   src/os/unix/ngx_process_cycle.c:139
```

**fork 发生在 `ngx_init_cycle()` 之后**，所以每个 worker 拿到的都是一份已经成型的运行时。

真正的分家在 `ngx_spawn_process()`（`src/os/unix/ngx_process.c:ngx_spawn_process`）：父进程那一支继续 fork 下一个，子进程那一支调 `proc(cycle, data)` —— 也就是 `ngx_worker_process_cycle()`，它在子进程里 `for ( ;; )` 跑事件循环，**永远不会返回**。

`type` 参数决定「这个 worker 崩了要不要拉起来」（`src/os/unix/ngx_process.c:ngx_spawn_process`）：`NGX_PROCESS_RESPAWN` 是 `respawn=1, just_spawn=0`，`NGX_PROCESS_JUST_RESPAWN` 是 `respawn=1, just_spawn=1`。

> **坑**：`NGX_PROCESS_JUST_RESPAWN` 不是「更快地 spawn」，而是「**这次 spawn 出来的进程，第一次广播信号时要跳过**」。名字里的 JUST 指的是「刚刚」，不是「仅仅」。这个标志是 reload 不断服务的关键。

## 2.3 worker 数量：为什么通常等于 CPU 核数

`worker_processes auto` 走的是 `ngx_ncpu`（`src/core/nginx.c:ngx_set_worker_processes`）：

```c
// src/core/nginx.c:1637-1639
    if (ngx_strcmp(value[1].data, "auto") == 0) {
        ccf->worker_processes = ngx_ncpu;
        return NGX_CONF_OK;
```

`ngx_ncpu` 来自系统调用 `sysconf(_SC_NPROCESSORS_ONLN)`（`src/os/unix/ngx_posix_init.c:ngx_os_init`）。

**为什么是核数？** 因为一个 nginx worker 是单线程的，整个请求处理跑在一个事件循环里，一个线程在一个时刻只能占一个核。

所以「想要 N 个核的吞吐，就必须有 N 个 worker」—— **worker 数是并行度，不是连接数**。

> **坑（最容易踩的一个）**：`worker_processes auto` **不是默认值**，默认值是 **1**（`src/core/nginx.c:ngx_core_module_init_conf`）。很多人在压测时发现「8 核机器只有 1 个 worker 在跑」，原因就是配置文件里根本没写 `worker_processes`；反过来，写了 `worker_processes 4` 但机器只有 2 核，就会多出 2 个进程抢时间片，通常也不划算。

另一个相关的坑是 `accept_mutex`。多个 worker 抢同一个 listening socket 会引发「惊群」：一个连接进来，所有阻塞在 `accept()` 的 worker 都被唤醒。

nginx 的老办法是加一把互斥锁。它什么时候生效，看 `src/event/ngx_event.c:ngx_event_process_init` —— `master && worker_processes > 1 && accept_mutex` 三个条件同时满足才开，而默认值是 **0（关）**（`src/event/ngx_event.c:ngx_event_core_init_conf`）。

> **为什么默认关掉？** 1.11.3 之后有了 `SO_REUSEPORT`：每个 worker 有自己独立的 listening socket，内核直接把连接派给某个 socket，从根上消除惊群。没有 `SO_REUSEPORT` 的平台（BSD、某些内核）才需要 `accept_mutex on`。顺带记住：**`accept_mutex` 只在 `worker_processes > 1` 时才有意义。**

还有一个容易忽略的量：`worker_connections` 是每个 worker 的上限，不是每个 nginx 实例的。

连接表在 worker 里分配（`src/event/ngx_event.c:ngx_event_process_init`），所以一台机器的连接上限 ≈ `worker_processes × worker_connections`，**文件描述符上限**要按这个乘积去配 `worker_rlimit_nofile`。

## 2.4 reload：旧 worker 怎么退场，服务为什么不断

（reload 指给 master 发 `SIGHUP`，让它重读一遍配置、平滑换掉一批 worker。
线上改配置走的就是这条路。）

这是整个模型里最漂亮的一段。把时间轴画出来：

```
 运维        master               worker(旧)      worker(新)
  │            │                      │              │
  │─SIGHUP────▶│ ngx_reconfigure=1     │              │
  │            │ 重读配置→fork 新 worker┼────────────▶│ 启动中
  │            │ ngx_msleep(100)       │              │
  │            │ 广播 QUIT（只发旧的）──▶│ 关 listening │
  │            │                      │ 存量跑完→exit │
  ▼      服务全程不断 ← 新 worker 从 fork 出来就在 accept
```

### 2.4.1 第一步：信号只置标志位

SIGHUP 到达 master，**信号处理函数里只做一件事：置一个标志** —— `ngx_reconfigure = 1`，附带一句日志 `", reconfiguring"`（`src/os/unix/ngx_process.c:ngx_signal_handler`）。置完标志**什么都不做就返回**，重活儿留给主循环，这就是「信号处理函数必须短」的落地方式。

### 2.4.2 第二步：重读配置 → fork 新 worker → 广播 QUIT

主循环醒来看到 `ngx_reconfigure`，就重读配置（`ngx_init_cycle(cycle)`，注意传的是**当前 cycle** 而不是 `NULL`；新的 `ngx_cycle_t` 会把旧的存成 `old_cycle`）。

然后 fork 新 worker、睡 100 毫秒、最后广播 QUIT —— 全在 `src/os/unix/ngx_process_cycle.c:ngx_master_process_cycle`：

```c
// src/os/unix/ngx_process_cycle.c:253-265
            ngx_cycle = cycle;
            ccf = (ngx_core_conf_t *) ngx_get_conf(cycle->conf_ctx,
                                                   ngx_core_module);
            ngx_start_worker_processes(cycle, ccf->worker_processes,
                                       NGX_PROCESS_JUST_RESPAWN);
            ngx_start_cache_manager_processes(cycle, 1);

            /* allow new processes to start */
            ngx_msleep(100);

            live = 1;
            ngx_signal_worker_processes(cycle,
                                        ngx_signal_value(NGX_SHUTDOWN_SIGNAL));
```

**顺序是这里的关键**：**新 worker 先起来**（`NGX_PROCESS_JUST_RESPAWN`）→ `ngx_msleep(100)` 给它时间 accept → **然后**才广播 QUIT 让旧 worker 退场。顺序反了服务就会断 —— 先杀旧 worker，新 worker 还没 accept，这中间的空档里客户端连进来直接被 `RST`。

### 2.4.3 第三步：服务为什么一秒都没断

**（一）listening socket 的 fd 被复用，不是重新 bind。**

`ngx_init_cycle()` 处理旧 listening socket 的逻辑在 `src/core/ngx_cycle.c:ngx_init_cycle`：按 type 和 sockaddr 逐一比对，匹配上就直接把旧 fd 搬过来（`nls[n].fd = ls[i].fd;`）。

**fd 编号不变，内核里的那个 socket 也不变** —— 所以 `accept` 队列里已经排队等着的那批连接，reload 前后是同一条队列，**一个都没丢**。这是「服务不断」最物理的原因。

**（二）新旧 worker 有重叠期。** 新 worker 已经 accept 起来了，老 worker 才开始收摊，两个 worker 同时服务一段时间，然后老的一批退场。

### 2.4.4 第四步：旧 worker 的优雅退场

master 广播 QUIT 用的是 `ngx_signal_worker_processes()`（`src/os/unix/ngx_process_cycle.c:ngx_signal_worker_processes`）。

它**不直接发信号**，而是把信号翻译成 channel 命令（`src/os/unix/ngx_process_cycle.c:ngx_signal_worker_processes`）：QUIT → `NGX_CMD_QUIT`、TERM → `NGX_CMD_TERMINATE`、USR1 → `NGX_CMD_REOPEN`。命令走的是那条 `socketpair`，比裸信号可靠 —— 信号会丢，命令不会。

**它怎么保证「只发给旧的」？** 靠 `just_spawn` 标志（`src/os/unix/ngx_process_cycle.c:ngx_signal_worker_processes`）：刚 fork 出来的新 worker 带 `just_spawn = 1`，第一次广播时**被跳过**、标志清零，下次就正常参与了；老 worker 的 `just_spawn` 早就是 0，所以它们**都**收到 QUIT。

**worker 收到 QUIT 之后干什么**，在 `src/os/unix/ngx_process_cycle.c:ngx_worker_process_cycle`：

```c
// src/os/unix/ngx_process_cycle.c:764-771
            if (!ngx_exiting) {
                ngx_exiting = 1;
                ngx_set_shutdown_timer(cycle);
                ngx_close_listening_sockets(cycle);
                ngx_close_idle_connections(cycle);
                ngx_event_process_posted(cycle, &ngx_posted_events);
            }
        }
```

拆开看是三件事：`ngx_close_listening_sockets(cycle)` 不再 accept 新连接（`src/core/ngx_connection.c:ngx_close_listening_sockets`）、`ngx_close_idle_connections(cycle)` 掐掉空闲的 keep-alive 连接（`src/core/ngx_connection.c:ngx_close_idle_connections`）。

而**存量连接继续跑** —— 已经开始的请求一个都不打断。

**它什么时候真的退出？** 在事件循环里轮询（`src/os/unix/ngx_process_cycle.c:ngx_event_no_timers_left`）：`ngx_exiting` 为真时检查 `ngx_event_no_timers_left()`（`src/event/ngx_event_timer.c:ngx_event_no_timers_left`）。

它在定时器红黑树里找还有没有「不可取消」的定时器：有就返回 `NGX_AGAIN` 继续跑，全清了才返回 `NGX_OK`，worker 才 exit。

> **坑一：`ngx_msleep(100)` 是个假设。** 新 worker 的启动时间不受 master 控制 —— 要加载动态模块、要建连接表、要 mmap 共享内存。机器负载高的时候，100 毫秒**可能不够**，于是会出现「老 worker 已经关掉 listening socket，新 worker 还没开始 accept」的窗口，短暂的连接被拒。nginx 官方的建议是：**不要用 reload 做高危变更**，该用 `USR2` 做二进制热升级（新旧两组 worker 完全并行）。
>
> **坑二：存量连接可能拖住老 worker 很久。** 一个跑了几小时的 WebSocket 或大文件下载，能让老 worker 一直退不出去。这时靠 `worker_shutdown_timeout` 兜底 —— 它在 `ngx_set_shutdown_timer()`（`src/core/ngx_cycle.c:ngx_set_shutdown_timer`）里起了个定时器，超时就强制退。默认值是 0，也就是**不设上限、一直等**（`src/core/nginx.c:ngx_core_module_init_conf`），生产环境通常会配一个 `worker_shutdown_timeout 30s;`

## 2.5 worker 崩了，谁来负责

答案：**master 负责。** 流程是「信号 → 收割 → 重启」，分三步：

1. **收到信号。** 内核给 master 发 SIGCHLD，信号处理函数只置一个标志
   `ngx_reap = 1`（`src/os/unix/ngx_process.c:ngx_signal_handler`）——又是「信号处理函数里
   只置标志」，重活儿留给主循环。
2. **收割。** master 主循环醒来调 `ngx_reap_children(cycle)`
   （`src/os/unix/ngx_process_cycle.c:ngx_master_process_cycle`），里面 `waitpid(-1, &status, WNOHANG)`
   拿到 pid（`src/os/unix/ngx_process.c:ngx_process_get_status`），在 `ngx_processes[]` 里找到槽位、
   标记 `exited = 1`。
3. **重启。** 条件满足就 `ngx_spawn_process()` 原地重新拉起，slot 复用。

真正决定「要不要重拉」的地方在 `ngx_reap_children()`（`src/os/unix/ngx_process_cycle.c:ngx_reap_children`）：

```c
// src/os/unix/ngx_process_cycle.c:615-618
            if (ngx_processes[i].respawn
                && !ngx_processes[i].exiting
                && !ngx_terminate
                && !ngx_quit)
```

四个条件要同时成立才重启：

| 条件 | 意思 |
| --- | --- |
| `respawn` | 这类进程允许重启（worker 可以，cache loader 不行） |
| `!exiting` | 不是正在优雅退场中 |
| `!ngx_terminate` | master 没在整体快速退出 |
| `!ngx_quit` | master 没在整体优雅退出 |

> **坑：退出码 2 表示「别拉我了」。** `src/os/unix/ngx_process.c:ngx_process_get_status` 里，worker 以退出码 2 结束时会打 `exited with fatal code 2 and cannot be respawned`，并把 `respawn` 标志清零 —— master 从此不再拉起它。nginx 里 `exit(2)` 表示「配置错误、初始化失败，重启也没用」，比如 `ngx_worker_process_init()` 里 `setuid()` 失败就是 `exit(2)`（`src/os/unix/ngx_process_cycle.c:setuid`）。**权限配错了，重启一万次还是错**，所以干脆不重启。看到那条日志，要去查配置，不是查 worker。

### 2.5.1 worker 收到的信号

worker 的信号处理是 master 的另一个分支，在 `src/os/unix/ngx_process.c:ngx_signal_handler`：

```c
// src/os/unix/ngx_process.c:412-421
        case ngx_signal_value(NGX_NOACCEPT_SIGNAL):
            if (!ngx_daemonized) {
                break;
            }
            ngx_debug_quit = 1;
            /* fall through */
        case ngx_signal_value(NGX_SHUTDOWN_SIGNAL):
            ngx_quit = 1;
            action = ", shutting down";
            break;
```

两个要点。

**第一个是 WINCH 在两边含义不同。** 在 worker 里，`SIGWINCH`（`NGX_NOACCEPT_SIGNAL`）被置成 `ngx_debug_quit`，然后 fall through 到 `ngx_quit = 1` —— 也就是说 worker 收到 WINCH 会**优雅退场**。

而在 master 里，WINCH 是「停止 accept 新连接」（`src/os/unix/ngx_process_cycle.c:ngx_master_process_cycle`）。**同一个信号，两边含义不同**，这是最容易记混的一处。

**第二个是 SIGHUP 在 worker 里被明确忽略** —— 重载是 master 的事。

worker 收到 TERM 走的是 `ngx_terminate = 1`（`src/os/unix/ngx_process.c:ngx_signal_handler`），在事件循环里立刻 `ngx_worker_process_exit()`（`src/os/unix/ngx_process_cycle.c:ngx_worker_process_exit`）—— **不等存量连接**。这是「快速退出」和「优雅退出」的分水岭。

### 2.5.2 信号速查表

信号常量在 `src/core/ngx_config.h:NGX_SHUTDOWN_SIGNAL`：`NGX_SHUTDOWN_SIGNAL`=QUIT、`NGX_TERMINATE_SIGNAL`=TERM、`NGX_NOACCEPT_SIGNAL`=WINCH、`NGX_RECONFIGURE_SIGNAL`=HUP。

| 信号 | master 收到 | worker 收到 | 常用命令 |
| --- | --- | --- | --- |
| `SIGHUP` | `ngx_reconfigure=1` → 重读配置、换 worker | **忽略** | `nginx -s reload` |
| `SIGQUIT` | `ngx_quit=1` → 全员优雅退场 | `ngx_quit=1` → 存量跑完再退 | `nginx -s quit` |
| `SIGTERM` | `ngx_terminate=1` → 快退，超时 SIGKILL | `ngx_terminate=1` → 立刻退 | `nginx -s stop` |
| `SIGWINCH` | `ngx_noaccept=1` → 停止 accept | `ngx_debug_quit=1` → 优雅退场 | 少用 |
| `SIGUSR1` | `ngx_reopen=1` → 重开日志 | `ngx_reopen=1` → 重开日志 | `nginx -s reopen` |
| `SIGUSR2` | `ngx_change_binary=1` → 换二进制 | **忽略** | `nginx -s upgrade` |
| `SIGCHLD` | `ngx_reap=1` → 收割子进程 | — | — |

> **注意 `SIGQUIT` 和 `SIGTERM` 的差别在 worker 也成立**：`quit` 等存量连接跑完，`stop` 立刻砍断。生产上做优雅下线用 `QUIT`，用 `TERM` 的话正在传的文件会被截断。

### 2.5.3 master 崩了怎么办

master 没有守护者。**worker 不会自动接管 master 的角色** —— 它们只是孤儿进程，继续跑手里的活，但再也没人收割它们、再也没人给它们发 QUIT。所以生产环境必须用 systemd 之类的东西盯着 nginx：

```
[Service]
ExecStart=/usr/sbin/nginx -g "daemon off;"
ExecReload=/bin/kill -s HUP $MAINPID
Restart=always
```

`Restart=always` 是必须的 —— 它盯的是 master 进程，master 崩了，systemd 会把它连同整组 worker 拉起。

> **坑：`-g "daemon off;"` 别忘了写。** 不写的话 master 会 fork 一次然后父进程退出，systemd 盯着的那个 PID 直接就没了，`Restart=always` 变成无限重启。

## 2.6 小结

- nginx 是 **master + N 个 worker**：master 读配置、管信号、管进程，worker accept 连接、跑事件循环、处理请求。分叉点在 `src/core/nginx.c:main`，角色由全局变量 `ngx_process` 标记。
- **master 不能处理请求**：主循环是 `sigsuspend()`（只等信号），管理类信号全被屏蔽、需要随时可中断；更不要说 master 崩了整台服务就完蛋。
- **worker 不能自己 fork**：只有 master 掌握配置快照、子进程表（`ngx_processes[]`）和 channel 通道；master 才是信号的真正分发者。
- **worker 数 = 核数**，因为 worker 是单线程事件循环，一个 worker 只占一个核，`auto` 走 `sysconf(_SC_NPROCESSORS_ONLN)`。**但默认值是 1，不是 auto**（`src/core/nginx.c:ngx_core_module_init_conf`）。
- **reload 不断服务**靠三件事：listening fd 复用（`src/core/ngx_cycle.c:ngx_init_cycle`）、新 worker 先起旧 worker 后退（`ngx_msleep(100)`）、`just_spawn` 标志保证 QUIT 只发给老 worker（`src/os/unix/ngx_process_cycle.c:ngx_signal_worker_processes`）。
- **worker 崩了 master 负责**：SIGCHLD → `ngx_reap` → `ngx_reap_children()` → 条件满足就 `ngx_spawn_process()` 原地拉起。**退出码 2 是「别拉我」**（`src/os/unix/ngx_process.c:ngx_process_get_status`）。

## 2.7 排查清单：进程模型出问题时先看什么

| 现象 | 先看什么 | 本文哪一节 |
| --- | --- | --- |
| reload 后偶尔有连接被拒 | 新 worker 有没有在 100ms 内起来开始 accept | 2.4.2 |
| 优雅退出退不出去 | `worker_shutdown_timeout` 配了没有；存量是不是长连接 | 2.4.4 |
| worker 崩了没被拉起 | 退出码是不是 2；日志里有没有 `cannot be respawned` | 2.5 |
| CPU 跑满但吞吐上不去 | `worker_processes` 是不是还停在默认的 1 | 2.3 |
| 连接数到顶就报 too many open files | `worker_processes × worker_connections` 有没有超过 `worker_rlimit_nofile` | 2.3 |

## 2.8 下一篇

下一篇讲[事件模型](../../L2-event-model/learning-path/03-epoll与事件循环.md)：
worker 里那个 `for ( ;; )` 到底怎么醒、怎么跑、怎么睡 ——
`ngx_process_events_and_timers()` 往下就是 epoll 了。

## 参考资料

- 源码树：`/work/ai/cwork/nginx`（nginx 1.31.11，HEAD `e76b6746c`）
- 官方文档：[Core module](https://nginx.org/en/docs/ngx_core_module.html) 的 `worker_processes` / `worker_connections` / `worker_shutdown_timeout`
- 进程模型相关源码：`src/core/nginx.c`、`src/os/unix/ngx_process.c`、`src/os/unix/ngx_process_cycle.c`、`src/os/unix/ngx_process.h`、`src/core/ngx_cycle.c`
