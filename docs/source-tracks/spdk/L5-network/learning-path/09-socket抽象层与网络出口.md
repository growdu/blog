---
description: "SPDK 27.01 的树里没有网卡层，它的网络出口是一套可替换的 socket 抽象层。这篇讲 spdk_net_impl 插件接口、sock_group 的轮询模型、两种接进事件循环的方式，以及 NVMe-oF 的 TCP 传输怎么吃这一层。行号基于 27.01.0-pre。"
---

# socket 抽象层：SPDK 的网络出口

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：先纠正「SPDK 有网卡层」这个前提，再讲 spdk_net_impl 插件接口、sock_group 的轮询模型、interrupt 模式、spdk_sock_request 的 iovec 内嵌，以及 NVMe-oF TCP 传输怎么吃这一层。 | 2026-12-07 |

> 这是「SPDK 源码内核」合集 L5 系列的起步文。
>
> 上一篇（[一次 NVMe 读请求的完整路径](../../L3-nvme/learning-path/06-一次NVMe读请求的完整路径.md)）
> 把「块设备 → 硬件」这条线走完了。
> 这一篇走**另一个方向**：从硬件往外走，走出这台主机，走到网络对端。
>
> 读完之后你应该能回答：
> 1. SPDK 27.01 的树里到底有没有网卡层？
> 2. `spdk_net_impl` 是什么？谁来实现它？树里有几个实现？
> 3. `spdk_sock_group` 和 `spdk_sock` 是什么关系？谁负责轮询？
> 4. socket 层是怎么接进 reactor 事件循环的？

本文所有行号基于 `/work/ai/cwork/spdk`（`VERSION` = `27.01.0-pre`，
commit `5e718baec`）。

## 9.1 先纠正一个前提：这棵树里没有网卡层

老文章里讲 SPDK，第一句往往是「SPDK 用用户态网卡收发包」。
这句话在 **DPDK 的语境里**是对的，在 **SPDK 27.01 的源码树里**是错的。

先看这棵树的顶层目录：

```
lib/
  accel  ae4dma  bdev  blob  conf  dma  env_dpdk  env_ocf  event
  fsdev  ftl  fuse_dispatcher  idxd  init  ioat  iscsi  json  jsonrpc
  keyring  log  lvol  mlx5  nbd  notify  ntb_amd  nvme  nvmf
  rdma  rdma_cm  rdma_utils  rpc  scsi  sock  thread  trace
  trace_parser  ublk  util  ut  ut_mock  vfio_user  vfu_tgt  vhost
  virtio  vmd  xlio
```

**没有 `eth/`，没有 `net/`，没有 `pmd/`。**
「用户态网卡」那一层在 DPDK 里（`dpdk/drivers/net/`），
SPDK 自己压根不碰网卡驱动。

那 SPDK 的网络出口是什么？是 **socket 抽象层**：

```
lib/sock/sock.c        ← 1527 行，抽象层本体
include/spdk/sock.h    ← 842 行，公开 API
module/sock/
  posix/               ← 2537 行，默认实现
  uring/               ← 2110 行，io_uring 实现
  xlio/                ← 1521 行，Intel XLIO 实现
  error/               ← 427 行，故障注入实现
```

这一层干的事，用一句话说清楚：

> **SPDK 不做网卡，它做 socket。
> 它的网络能力是把「一个普通 TCP 连接」包装成
> 「一个可以挂在 reactor 上被轮询的、可异步读写的对象」。**

这不是个小事。NVMe-oF 的 TCP 传输、iSCSI、NVMe/TCP initiator
全都建在这一层上 —— 它是 SPDK 里**唯一**的网络出口。

> **别被 `lib/mlx5/`、`lib/rdma/` 骗了。**
> 那两个是 **RDMA verbs** 封装（给 SPDK-RDMA 用），
> 不是网卡驱动，也不做收包发包。
> SPDK 的 NVMe-oF RDMA 传输走的是 SPDK-RDMA 那个独立项目。

## 9.2 插件接口：`struct spdk_net_impl`

抽象层的全部内容，就是一张**函数指针表**。
定义在 `include/spdk_internal/sock_module.h:spdk_net_impl`：

```c
// include/spdk_internal/sock_module.h:77-108
struct spdk_net_impl {
	const char *name;
	int (*init)(struct spdk_sock_initialize_opts *opts);

	int (*getaddr)(struct spdk_sock *sock, char *saddr, int slen, uint16_t *sport, char *caddr,
		       int clen, uint16_t *cport);
	const char *(*get_interface_name)(struct spdk_sock *sock);
	int32_t (*get_numa_id)(struct spdk_sock *sock);
	struct spdk_sock *(*connect)(const char *ip, int port, struct spdk_sock_opts *opts,
				     spdk_sock_connect_cb_fn cb_fn, void *cb_arg);
	struct spdk_sock *(*listen)(const char *ip, int port, struct spdk_sock_opts *opts);
	struct spdk_sock *(*accept)(struct spdk_sock *sock);
	int (*close)(struct spdk_sock_group_impl *group, struct spdk_sock *sock);
	ssize_t (*recv)(struct spdk_sock *sock, void *buf, size_t len);
	ssize_t (*readv)(struct spdk_sock *sock, struct iovec *iov, int iovcnt);
	ssize_t (*writev)(struct spdk_sock *sock, struct iovec *iov, int iovcnt);

	int (*recv_next)(struct spdk_sock *sock, void **buf, struct spdk_sock_buf_token **token);
	void (*writev_async)(struct spdk_sock *sock, struct spdk_sock_request *req);
	/* Required if get_memory_domain is implemented. */
	void (*writev_async_ext)(struct spdk_sock *sock, struct spdk_sock_request *req,
				 const struct spdk_sock_request_opts *opts);
	void (*readv_async)(struct spdk_sock *sock, struct spdk_sock_request *req);
	int (*flush)(struct spdk_sock *sock);

	int (*set_recvlowat)(struct spdk_sock *sock, int nbytes);
	int (*set_recvbuf)(struct spdk_sock *sock, int sz);
	int (*set_sendbuf)(struct spdk_sock *sock, int sz);

	bool (*is_ipv6)(struct spdk_sock *sock);
	bool (*is_ipv4)(struct spdk_sock *sock);
	bool (*is_connected)(struct spdk_sock *sock);
```

后半段是「组」相关的那一组回调：

```c
// include/spdk_internal/sock_module.h:110-128
	struct spdk_sock_group_impl *(*group_impl_get_optimal)(struct spdk_sock *sock,
			struct spdk_sock_group_impl *hint);
	struct spdk_sock_group_impl *(*group_impl_create)(void);
	int (*group_impl_add_sock)(struct spdk_sock_group_impl *group, struct spdk_sock *sock);
	int (*group_impl_remove_sock)(struct spdk_sock_group_impl *group, struct spdk_sock *sock);
	int (*group_impl_poll)(struct spdk_sock_group_impl *group, int max_events,
			       struct spdk_sock **socks);
	int (*group_impl_get_interruptfd)(struct spdk_sock_group_impl *group);
	int (*group_impl_close)(struct spdk_sock_group_impl *group);
	int (*group_impl_release_buf)(struct spdk_sock_group_impl *group, void *buf,
				      struct spdk_sock_buf_token *token);

	int (*get_opts)(struct spdk_sock_impl_opts *opts, size_t *len);
	int (*set_opts)(const struct spdk_sock_impl_opts *opts, size_t len);

	struct spdk_memory_domain *(*get_memory_domain)(struct spdk_sock *);

	STAILQ_ENTRY(spdk_net_impl) link;
};
```

这张表分成四堆：

| 一堆 | 干什么 | 代表回调 |
| --- | --- | --- |
| 生命周期 | 建立 / 销毁一个连接 | `connect`、`listen`、`accept`、`close` |
| 收发 | 搬字节 | `recv`、`readv`、`writev`、`writev_async`、`readv_async` |
| 属性 | 问 socket 是什么 | `getaddr`、`is_ipv4`、`is_ipv6`、`is_connected` |
| 组 | 轮询一批 socket | `group_impl_create`、`group_impl_poll`、`group_impl_get_interruptfd` |

**注意这是「多态」而不是「继承」。** C 里没有虚表，
SPDK 的做法是：定义一张函数指针表，每个实现填一张自己的表，
运行时按名字查表 —— 下面 9.3 节讲的注册机制就是这个。

## 9.3 注册：构造函数 + 一条全局链表

`lib/sock/sock.c:spdk_net_impl` 只有五行：

```c
// lib/sock/sock.c:1350-1354
spdk_net_impl_register(struct spdk_net_impl *impl)
{
	assert(impl->get_memory_domain == NULL || impl->writev_async_ext != NULL);
	STAILQ_INSERT_HEAD(&g_net_impls, impl, link);
}
```

`STAILQ_INSERT_HEAD` —— **后注册的排在链表头**。
全局链表就一条，定义在 `lib/sock/sock.c:g_net_impls`：

```c
static STAILQ_HEAD(, spdk_net_impl) g_net_impls = STAILQ_HEAD_INITIALIZER(g_net_impls);
```

那谁来调 `spdk_net_impl_register()`？答案是**构造函数**。
`include/spdk_internal/sock_module.h:SPDK_NET_IMPL_REGISTER`：

```c
// include/spdk_internal/sock_module.h:136-147
#define SPDK_NET_IMPL_REGISTER(name, impl) \
static void __attribute__((constructor)) net_impl_register_##name(void) \
{ \
	spdk_net_impl_register(impl); \
}

#define SPDK_NET_IMPL_REGISTER_DEFAULT(name, impl) \
static void __attribute__((constructor)) net_impl_register_default_##name(void) \
{ \
	spdk_net_impl_register(impl); \
	spdk_sock_set_default_impl(SPDK_STRINGIFY(name)); \
}
```

`__attribute__((constructor))` 意味着：
**这个函数在动态库被加载时（`dlopen` 阶段）自动跑。**
不需要谁显式去「初始化 socket 层」——
只要 `.so` 被链进去，实现就自己登记上了。

`posix` 这个默认实现就是这么注册的
（`module/sock/posix/posix.c:SPDK_NET_IMPL_REGISTER_DEFAULT`）：

```c
SPDK_NET_IMPL_REGISTER_DEFAULT(posix, &g_posix_net_impl);
```

`DEFAULT` 变体多做一件事：`spdk_sock_set_default_impl("posix")`。

> **这里有个跟 SPDK 其它模块不一致的地方，值得单独记一笔。**
>
> SPDK 27.01 的主线已经全面转向**子系统（subsystem）框架**：
> 模块靠 `SPDK_SUBSYSTEM_REGISTER` 声明自己，
> 靠 `SPDK_SUBSYSTEM_DEPEND` 声明依赖，
> 由 `spdk_subsystem_init()` 统一拓扑排序后初始化。
>
> 但 socket 层**没有走这条路**。
> `module/event/subsystems/sock/sock.c` 里确实有一个 `sock` 子系统，
> 但它只干两件事：
>
> 1. 调 `spdk_sock_initialize()`，把 `enable_interrupt_mode` 这个全局开关设好；
> 2. 读环境变量 `SPDK_SOCK_IMPL_DEFAULT`，覆盖默认实现
>    （`module/event/subsystems/sock/sock.c:sock_subsystem_init`）。
>
> **各实现本身的注册，仍然是构造函数干的活，不受子系统框架管。**
> 这是从老模块框架残留下来的形状。

## 9.4 树里到底有几个实现

把 `module/sock/` 摊开，加上 `posix.c` 里的两个，一共五个：

| 名字 | 在哪 | 干什么 | 怎么注册 |
| --- | --- | --- | --- |
| `posix` | `module/sock/posix/posix.c:g_posix_net_impl` | **默认实现**：普通 BSD socket + `epoll` | 构造函数，兼设默认 |
| `ssl` | `module/sock/posix/posix.c:g_ssl_net_impl` | 在 posix 之上套 TLS | 构造函数（`module/sock/posix/posix.c:SPDK_NET_IMPL_REGISTER`） |
| `uring` | `module/sock/uring/uring.c:g_uring_net_impl` | 用 **io_uring** 做收发 | 构造函数（`module/sock/uring/uring.c:net_impl_register_uring`） |
| `xlio` | `module/sock/xlio/xlio.c:g_xlio_net_impl` | Intel **XLIO** 高速 TCP | 构造函数（`module/sock/xlio/xlio.c:SPDK_NET_IMPL_REGISTER`） |
| `sock_error` | `module/sock/error/sock_error.c:sock_error_register_impl` | **故障注入**：故意让收发出错 | **运行期 RPC 注册** |

`posix` 的实现表长这样（`module/sock/posix/posix.c:g_posix_net_impl`）：

```c
// module/sock/posix/posix.c:2425-2455
static struct spdk_net_impl g_posix_net_impl = {
	.name		= "posix",
	.init		= posix_net_impl_init,
	.getaddr	= posix_sock_getaddr,
	.get_interface_name = posix_sock_get_interface_name,
	.get_numa_id	= posix_sock_get_numa_id,
	.connect	= posix_sock_connect,
	.listen		= posix_sock_listen,
	.accept		= posix_sock_accept,
	.close		= posix_sock_close,
	.recv		= posix_sock_recv,
	.readv		= posix_sock_readv,
	.writev		= posix_sock_writev,
	.writev_async	= posix_sock_writev_async,
	.flush		= posix_sock_flush,
	.set_recvlowat	= posix_sock_set_recvlowat,
	.set_recvbuf	= posix_sock_set_recvbuf,
	.set_sendbuf	= posix_sock_set_sendbuf,
	.is_ipv6	= posix_sock_is_ipv6,
	.is_ipv4	= posix_sock_is_ipv4,
	.is_connected	= posix_sock_is_connected,
	.group_impl_get_optimal	= posix_sock_group_impl_get_optimal,
	.group_impl_create	= posix_sock_group_impl_create,
	.group_impl_add_sock	= posix_sock_group_impl_add_sock,
	.group_impl_remove_sock = posix_sock_group_impl_remove_sock,
	.group_impl_poll	= posix_sock_group_impl_poll,
	.group_impl_get_interruptfd    = posix_sock_group_impl_get_interruptfd,
	.group_impl_close	= posix_sock_group_impl_close,
	.get_opts	= posix_sock_impl_get_opts,
	.set_opts	= posix_sock_impl_set_opts,
};
```

对着这张表能看出两件事：

1. **它几乎就是 `struct spdk_net_impl` 的全部字段** ——
   实现者要填的东西是固定的，抽象层不会偷偷加要求。
2. **posix 和 ssl 共用大部分回调**（`posix_sock_recv`、`posix_sock_writev`……），
   区别只在 connect/listen/accept —— 也就是**建连那一段**。
   TLS 是握手中的事，不是传数据的事。

### 9.4.1 `sock_error` 是个很特别的实现

前四个都是构造函数注册的，第五个不是。
`module/sock/error/sock_error.c:sock_error_register_impl`：

```c
// module/sock/error/sock_error.c:393-425
int
sock_error_register_impl(const char *base_impl_name)
{
	static bool registered = false;
	struct spdk_net_impl *base;

	if (registered) {
		return 0;
	}

	base = spdk_net_impl_get_by_name(base_impl_name);
	if (!base) {
		return -ENOTSUP;
	}
	g_base_impl = base;

	/* Init the net_impl here */
	g_error_net_impl = *base;
	g_error_net_impl.name = "sock_error";

	/* Override the callbacks we implement */
	g_error_net_impl.connect        = sock_error_connect;
	g_error_net_impl.recv           = sock_error_recv;
	g_error_net_impl.readv          = sock_error_readv;
	g_error_net_impl.writev         = sock_error_writev;
	g_error_net_impl.writev_async   = sock_error_writev_async;
	g_error_net_impl.flush          = sock_error_flush;

	spdk_net_impl_register(&g_error_net_impl);
	registered = true;

	return 0;
}
```

这段代码的思路很巧：

1. 先按名字查到一个已注册的实现（默认是 `posix`）；
2. **把它的函数指针表整张拷贝一份**（`g_error_net_impl = *base`）；
3. 只把 `connect`/`recv`/`readv`/`writev`/`writev_async`/`flush` 这几个
   换成自己的、会在合适时机返回错误的版本；
4. 名字改成 `sock_error`，再注册进去。

于是就有了「**用 posix 的实现，但让它按剧本出错**」这样的能力。

它的注册入口是 JSON-RPC（`module/sock/error/sock_error_rpc.c:rpc_sock_error_register`）：

```c
SPDK_RPC_REGISTER("sock_error_register", rpc_sock_error_register, SPDK_RPC_STARTUP)
```

注意状态是 `SPDK_RPC_STARTUP` —— **只能在启动期注册**。
运行期由 `sock_error_inject_error`（`module/sock/error/sock_error_rpc.c:rpc_sock_error_inject_error`）
下发「接下来第 N 次 write 失败 / 返回错误码 / 把数据改坏」这类指令。

> **这是 SPDK 里少见的「可编程的故障注入」**，
> 也是这一层最实用的一个副产品：
> 你可以用真实的 TCP 栈跑一遍完整的 NVMe-oF 目标端，
> 然后按剧本把某次读或写搞坏，验证客户端的行为。

### 9.4.2 `xlio` 的实现表比别家多两项

`module/sock/xlio/xlio.c:g_xlio_net_impl` 的表里有两个别家没有的回调：

```c
	.writev_async_ext = xlio_sock_writev_async_ext,
	...
	.get_memory_domain = xlio_sock_get_memory_domain,
```

`writev_async_ext` 用来带 memory domain 发数据，
`get_memory_domain` 用来把这个 socket 所在的内存域交出去
（DPDK 的 `rte_mempool` 域，可以直接喂给网卡做零拷贝）。

这两个字段是**绑定的** —— `lib/sock/sock.c:spdk_net_impl_register` 那行断言管的就是这件事：

```c
	assert(impl->get_memory_domain == NULL || impl->writev_async_ext != NULL);
```

**有内存域就必须有带 memory domain 的异步写**，否则数据可能没登记进
网卡能看见的那块内存里。

> XLIO 真正的库代码不在 SPDK 树里。
> `lib/xlio/xlio.c:xlio_load` 里 `dlopen("libxlio.so")` 从运行期加载，
> 路径由环境变量 `SPDK_XLIO_PATH` 指定；
> 没设这个变量，XLIO 就是关着的
> （`lib/xlio/xlio.c:spdk_xlio_init` 会打一行
> 「XLIO socket implementation is disabled」）。

## 9.5 `spdk_sock_group`：轮询的单元

`spdk_sock`（一个连接）和 `spdk_sock_group`（一批连接）的关系，
类比 NVMe 那边的 `qpair` 和 `poll_group`。

`spdk_sock_group_create()`（`lib/sock/sock.c:spdk_sock_group_create`）的骨架：

```c
// lib/sock/sock.c:1024-1069
	group = calloc(1, sizeof(*group));
	if (group == NULL) {
		return NULL;
	}

	group->ctx = SPDK_GET_FIELD(opts, ctx, NULL);
	group->rx_cb = rx_cb;

	STAILQ_INIT(&group->group_impls);

	if (g_init_opts.enable_interrupt_mode) {
		rc = spdk_fd_group_create(&group->fgrp);
		if (rc != 0) {
			free(group);
			return NULL;
		}
	}

	STAILQ_FOREACH_FROM(impl, &g_net_impls, link) {
		group_impl = impl->group_impl_create();
		if (group_impl != NULL) {
			STAILQ_INSERT_TAIL(&group->group_impls, group_impl, link);
			TAILQ_INIT(&group_impl->socks);
			group_impl->net_impl = impl;
			group_impl->group = group;

			if (g_init_opts.enable_interrupt_mode && impl->group_impl_get_interruptfd != NULL) {
				fd = impl->group_impl_get_interruptfd(group_impl);
				if (fd <= 0) {
					assert(false);
					spdk_sock_group_close(&group);
					return NULL;
				}

				rc = spdk_fd_group_add(group->fgrp, fd, _sock_fd_group_fn, NULL, impl->name);
				if (rc != 0) {
					assert(false);
					spdk_sock_group_close(&group);
					return NULL;
				}
			}
		}
	}

	return group;
}
```

**关键在那个 `STAILQ_FOREACH_FROM(impl, &g_net_impls, link)` 循环。**

建一个 group，会**给每个已注册的实现各建一个 group_impl**：

```
struct spdk_sock_group
  └─ group_impls（STAILQ）
       ├─ group_impl(posix)   ← 自己的一批 socket
       ├─ group_impl(ssl)
       ├─ group_impl(uring)
       └─ group_impl(xlio)
```

这带来一个直接后果：**你在 `opts.impl_name` 里选哪个实现，
决定了你的 socket 进哪个 group_impl**。
`spdk_sock_connect()`（`lib/sock/sock.c:spdk_sock_connect`）里选实现的逻辑是：

```c
// lib/sock/sock.c:663-667
	if (opts->impl_name) {
		impl_name = opts->impl_name;
	} else if (g_default_impl) {
		impl_name = g_default_impl->name;
	}
```

**没指定 `impl_name` 就用默认实现**（`posix`），
指定了就按名字在全局链表里找：

```c
// lib/sock/sock.c:674-678
	STAILQ_FOREACH_FROM(impl, &g_net_impls, link) {
		if (impl_name && strncmp(impl_name, impl->name, strlen(impl->name) + 1) == 0) {
			break;
		}
	}
```

找不到就返回 `NULL`（`lib/sock/sock.c:spdk_sock_connect`）。

找到实现之后，还要拿它在这个 group 里的那一份：

```c
	group_impl = spdk_sock_group_get_impl(opts->group, impl);
```

（`lib/sock/sock.c:spdk_sock_connect`）

`spdk_sock_group_get_impl()`（`lib/sock/sock.c:spdk_sock_group_get_impl`）
就是在这条 `group_impls` 链表里线性找一遍。

> **为什么一个 group 里要塞这么多实现的副本？**
> 因为 group 是**轮询单元**，而不同实现的轮询方式完全不同：
> posix 靠 `epoll`，uring 靠 io_uring 的完成队列，
> xlio 靠 XLIO 自己的事件回调。
> 抽象层不能假装它们一样，于是就各建各的。

### 9.5.1 谁来轮询

`spdk_sock_group_poll()`（`lib/sock/sock.c:spdk_sock_group_poll`）是这一层唯一的「干活」入口：

```c
// lib/sock/sock.c:1158-1187
sock_group_poll_count(struct spdk_sock_group *group, int max_events)
{
	struct spdk_sock_group_impl *group_impl = NULL;
	int rc, num_events = 0;

	if (max_events < 1) {
		return -EINVAL;
	}

	/*
	 * Only poll for up to 32 events at a time - if more events are pending,
	 *  the next call to this function will reap them.
	 */
	if (max_events > MAX_EVENTS_PER_POLL) {
		max_events = MAX_EVENTS_PER_POLL;
	}

	STAILQ_FOREACH_FROM(group_impl, &group->group_impls, link) {
		rc = sock_group_impl_poll_count(group_impl, group, max_events);
		if (rc < 0) {
			num_events = -1;
			SPDK_ERRLOG("group_impl_poll_count for net(%s) failed\n",
				    group_impl->net_impl->name);
		} else if (num_events >= 0) {
			num_events += rc;
		}
	}

	return num_events;
}
```

它在每个 group_impl 上调一次 `group_impl->net_impl->group_impl_poll()`，
拿到「哪些 socket 有数据了」的列表，然后**逐个回调 `group->rx_cb`**：

```c
// lib/sock/sock.c:1147-1152
	num_events = rc;
	for (i = 0; i < num_events; i++) {
		struct spdk_sock *sock = socks[i];
		assert(group->rx_cb != NULL);
		group->rx_cb(sock->cb_arg, group, sock);
	}
```
（回调在 `lib/sock/sock.c:sock_group_impl_poll_count`）

注意一次最多只取 32 个事件 ——
`MAX_EVENTS_PER_POLL` 定义在 `include/spdk_internal/sock_module.h:MAX_EVENTS_PER_POLL`。
这是为了**不让某个 group_impl 饿死其它实现**：
一轮里 posix 报了 32 个事件，uring 也还能轮到。

## 9.6 怎么接进事件循环：两种模式

`spdk_sock_group_poll()` 是个**主动轮询**函数 ——
谁调它，谁负责调。这在 SPDK 里有个标准答案：**poll group**。

但 SPDK 还有另一套机制：**interrupt 模式**。

### 9.6.1 模式一：主动轮询（poll group）

调用方自己在一个循环里反复调 `spdk_sock_group_poll()`。
NVMe-oF 的 TCP 传输就是这么干的（`lib/nvmf/tcp.c:nvmf_tcp_poll_group_poll`）：

```c
// lib/nvmf/tcp.c:3536-3554
nvmf_tcp_poll_group_poll(struct spdk_nvmf_transport_poll_group *group)
{
	struct spdk_nvmf_tcp_poll_group *tgroup;
	int rc;

	tgroup = SPDK_CONTAINEROF(group, struct spdk_nvmf_tcp_poll_group, group);

	if (spdk_unlikely(TAILQ_EMPTY(&tgroup->qpairs))) {
		return 0;
	}

	rc = spdk_sock_group_poll(tgroup->sock_group);
	if (spdk_unlikely(rc < 0)) {
		SPDK_ERRLOG("spdk_sock_group_poll() failed, sock_group=%p, rc %d: %s\n", tgroup->sock_group, rc,
			    spdk_strerror(-rc));
	}

	return rc;
}
```

这个 `nvmf_tcp_poll_group_poll` 挂在
`struct spdk_nvmf_transport_poll_group` 的 ops 上，
由 SPDK 的 poll group 框架在 reactor 里驱动。

### 9.6.2 模式二：中断（interrupt）

**思路是：不让 reactor 空转去 poll，而是让内核在 socket 有数据时把 reactor 叫醒。**

`lib/sock/sock.c:spdk_sock_group_get_interruptfd`：

```c
// lib/sock/sock.c:1469-1482
spdk_sock_group_get_interruptfd(struct spdk_sock_group *group)
{
	assert(group != NULL);

	if (!g_init_opts.enable_interrupt_mode) {
		return -ENOTSUP;
	}

	if (group->fgrp == NULL) {
		return -ENOTSUP;
	}

	return spdk_fd_group_get_fd(group->fgrp);
}
```

它返回的是 `spdk_fd_group` 的 fd。
`spdk_fd_group` 是 SPDK 对 `epoll` 的一层封装
（`include/spdk/fd_group.h`）——
一个 reactor 线程可以 `epoll_wait` 在它上面。

拿到 fd 之后，交给 SPDK 的中断机制。
`lib/nvmf/tcp.c:nvmf_tcp_create`：

```c
// lib/nvmf/tcp.c:864-876
	if (spdk_interrupt_mode_is_enabled()) {
		ttransport->intr = SPDK_INTERRUPT_REGISTER_FOR_EVENTS(spdk_sock_group_get_interruptfd(
					   ttransport->listen_sock_group),
				   SPDK_INTERRUPT_EVENT_IN | SPDK_INTERRUPT_EVENT_OUT, nvmf_tcp_accept,
				   &ttransport->transport);
		if (ttransport->intr == NULL) {
			SPDK_ERRLOG("Failed to register interrupt for listen socker sock group\n");
			spdk_sock_group_close(&ttransport->listen_sock_group);
			spdk_poller_unregister(&ttransport->accept_poller);
			free(ttransport);
			return NULL;
		}
	}
```

> **别把中断模式理解成「内核替 SPDK 干活」。**
>
> 中断 fd 只解决**「什么时候该醒」**这个问题。
> 醒来之后该收的数据还是得靠 `spdk_sock_group_poll()` 去取 ——
> 中断只负责唤醒 reactor，不负责搬数据。
>
> 这跟 NVMe 那边的 poll group interrupt 是一个道理：
> PCIe 的 MSI-X 把你叫醒，你还是得去读 CQ。

### 9.6.3 两种模式什么时候用

`enable_interrupt_mode` 这个开关决定 group 里要不要建 `spdk_fd_group`
（`lib/sock/sock.c:spdk_sock_group_create`）。默认值是 `true`（`lib/sock/sock.c:g_init_opts`）。

但它会被 `sock` 子系统改掉（`module/event/subsystems/sock/sock.c:sock_subsystem_init`）：

```c
	init_opts.enable_interrupt_mode = spdk_interrupt_mode_is_enabled();
```

**全局的中断模式开了，socket 层才开中断模式。**

## 9.7 收发：`spdk_sock_request` 与它的 iovec 内嵌技巧

同步收发很直白：

```c
ssize_t spdk_sock_recv(struct spdk_sock *sock, void *buf, size_t len);
ssize_t spdk_sock_readv(struct spdk_sock *sock, struct iovec *iov, int iovcnt);
ssize_t spdk_sock_writev(struct spdk_sock *sock, struct iovec *iov, int iovcnt);
```

异步发送就复杂一点，用的是 `struct spdk_sock_request`。
定义在 `include/spdk/sock.h:spdk_sock_request`：

```c
// include/spdk/sock.h:37-73
struct spdk_sock_request {
	/* When the request is completed, this callback will be called.
	 * On success, err will be:
	 *   - for writes: 0,
	 *   - for reads: number of bytes read.
	 * On failure: negative errno value.
	 */
	void	(*cb_fn)(void *cb_arg, int err);
	void				*cb_arg;

	/* These fields are used by the socket layer and should not be modified. */
	struct __sock_request_internal {
		TAILQ_ENTRY(spdk_sock_request)	link;

		/**
		 * curr_list is only used in DEBUG mode, but we include it in
		 * release builds too to ensure ABI compatibility between debug
		 * and release builds.
		 */
		void				*curr_list;

		uint32_t			offset;

		/* Last zero-copy sendmsg index. */
		uint32_t			zcopy_idx;

		/* Indicate if the whole req or part of it is pending zerocopy completion. */
		bool pending_zcopy;
	} internal;

	int				iovcnt;
	/* struct iovec			iov[]; */
};

SPDK_STATIC_ASSERT(sizeof(struct spdk_sock_request) == 64, "Incorrect size.");

#define SPDK_SOCK_REQUEST_IOV(req, i) ((struct iovec *)(((uint8_t *)req + sizeof(struct spdk_sock_request)) + (sizeof(struct iovec) * i)))
```

**这里有个 C 里的经典小把戏，值得停下来看两秒。**

`spdk_sock_request` 结构体的**最后没有 iovec 数组**，
只有一个注释掉的 `/* struct iovec iov[]; */`。
真正的 iovec 数组**紧跟在结构体后面**，由调用者一起分配。

取第 i 个 iovec 的宏是（`include/spdk/sock.h:SPDK_SOCK_REQUEST_IOV`）：

```c
#define SPDK_SOCK_REQUEST_IOV(req, i) ((struct iovec *)(((uint8_t *)req + sizeof(struct spdk_sock_request)) + (sizeof(struct iovec) * i)))
```

**指针算术**：从 `req` 的地址加上结构体大小，再加 `i * sizeof(struct iovec)`。

为什么这么干？头文件里的注释说得很清楚：

> A simpler implementation would be to place a 0-length array
> of struct iovec at the end of this request. However, embedding
> a structure that ends with a variable length array inside of
> another structure is a GNU C extension and not standard.

零长数组是 GNU 扩展，不是标准 C。
而 SPDK 要在 Windows 上编（`SPDK_SIZEOF`、ABI 兼容那一套都是为它准备的），
所以只能改成「指针算术 + 调用者自己多分配」。

代价是：**分配 req 的人必须自己算好空间**。
比如 NVMe-oF 的 TCP 传输在 `lib/nvmf/tcp.c` 里，
是按「PDU 大小 + 头部」一次性分配的。

`SPDK_STATIC_ASSERT(sizeof(struct spdk_sock_request) == 64, "Incorrect size.")`
（`include/spdk/sock.h:spdk_sock_request`）守着这个结构的 ABI ——
改结构体就得改这个数字。

### 9.7.1 两个请求队列

每个 socket 有两条请求队列（`struct spdk_sock` 里的
`queued_reqs` 和 `pending_reqs`）。它们的迁移规则写在
`include/spdk_internal/sock_module.h:spdk_sock_request_queue`：

```c
// include/spdk_internal/sock_module.h:149-181
static inline void
spdk_sock_request_queue(struct spdk_sock *sock, struct spdk_sock_request *req)
{
	assert(req->internal.curr_list == NULL);
	if (spdk_trace_tpoint_enabled(TRACE_SOCK_REQ_QUEUE)) {
		uint64_t len = 0;
		int i;

		for (i = 0; i < req->iovcnt; i++) {
			len += SPDK_SOCK_REQUEST_IOV(req, i)->iov_len;
		}
		spdk_trace_record(TRACE_SOCK_REQ_QUEUE, 0, len, (uintptr_t)req, (uintptr_t)req->cb_arg);
	}
	TAILQ_INSERT_TAIL(&sock->queued_reqs, req, internal.link);
#ifdef DEBUG
	req->internal.curr_list = &sock->queued_reqs;
#endif
	sock->queued_iovcnt += req->iovcnt;
}

static inline void
spdk_sock_request_pend(struct spdk_sock *sock, struct spdk_sock_request *req)
{
	assert(req->internal.curr_list == &sock->queued_reqs);
	spdk_trace_record(TRACE_SOCK_REQ_PEND, 0, 0, (uintptr_t)req, (uintptr_t)req->cb_arg);
	TAILQ_REMOVE(&sock->queued_reqs, req, internal.link);
	assert(sock->queued_iovcnt >= req->iovcnt);
	sock->queued_iovcnt -= req->iovcnt;
	TAILQ_INSERT_TAIL(&sock->pending_reqs, req, internal.link);
#ifdef DEBUG
	req->internal.curr_list = &sock->pending_reqs;
#endif
}
```

两个 inline 函数讲清了状态机：

| 队列 | 含义 | 谁在里面 |
| --- | --- | --- |
| `queued_reqs` | **还没发出去** | 排在发送队列里的请求 |
| `pending_reqs` | **已经发出去了，等完成** | 已交给内核、正在等回执的请求 |

`spdk_sock_request_queue()` 把请求放进 `queued_reqs`，
`sock->queued_iovcnt` 累加 iov 数量；
`spdk_sock_request_pend()` 把它**从 `queued_reqs` 摘出来**放进 `pending_reqs`，
`queued_iovcnt` 相应减掉。

**中间那次搬迁就是「发出去了」这个时刻。**

`sock->queued_iovcnt` 是限流用的：发送端根据它判断
「还有多少 iov 没发出去」，发满了就等着。

### 9.7.2 zero-copy 发送

`posix` 实现支持内核级零拷贝发送。
`module/sock/posix/posix.c:SPDK_ZEROCOPY` 是个编译期开关：

```c
#if defined(SO_ZEROCOPY) && defined(MSG_ZEROCOPY)
```

开了之后，socket 建的时候设 `SO_ZEROCOPY`
（`module/sock/posix/posix.c:posix_sock_init`），
发的时候带 `MSG_ZEROCOPY` 标志
（`module/sock/posix/posix.c:_sock_flush`）。

代价是**发送完成变成异步的**：
内核要等数据真的被网卡发出去，才通过错误队列回报。
所以有了 `pending_zcopy` 这个状态位，和 `_sock_check_zcopy()`
（`module/sock/posix/posix.c:_sock_check_zcopy`）去错误队列里捞回执。

> 这就是 `queued_reqs` / `pending_reqs` 两条队列存在的另一个理由：
> 零拷贝的请求在「已发送但未完成」这个状态上停留的时间，
> 比普通 `writev()` 长得多。

## 9.8 真实使用者：NVMe-oF 的 TCP 传输

这一层唯一「正经」的使用者，是 NVMe-oF 的 TCP 传输
（`lib/nvmf/tcp.c`）。把它的调用点串一遍：

| 干什么 | 调谁 | 在哪 |
| --- | --- | --- |
| 建一个 group（监听用） | `spdk_sock_group_create()` | `lib/nvmf/tcp.c:spdk_sock_group_create` |
| 监听 | `spdk_sock_listen()` | `lib/nvmf/tcp.c:spdk_sock_listen` |
| 收连接 | `spdk_sock_accept()` | `lib/nvmf/tcp.c` 的 accept 回调 |
| 发 PDU | `spdk_sock_writev_async()` | `lib/nvmf/tcp.c:spdk_sock_writev_async` |
| 冲刷 | `spdk_sock_flush()` | `lib/nvmf/tcp.c:spdk_sock_flush` |
| 收数据 | `spdk_sock_group_poll()` | `lib/nvmf/tcp.c:spdk_sock_group_poll` |
| 拿对端地址 | `spdk_sock_getaddr()` | `lib/nvmf/tcp.c:spdk_sock_getaddr` |
| 判地址族 | `spdk_sock_is_ipv4()` | `lib/nvmf/tcp.c:spdk_sock_is_ipv4` |
| 拿 NUMA id | `spdk_sock_get_numa_id()` | `lib/nvmf/tcp.c:spdk_sock_get_numa_id` |

画成一张图：

```
NVMe-oF TCP 传输（lib/nvmf/tcp.c）
   │
   │  spdk_sock_group_create()   →  group{ group_impl(posix), group_impl(uring), ... }
   │  spdk_sock_listen()          →  监听 socket
   │  spdk_sock_accept()          →  连接 socket
   │  spdk_sock_writev_async()    →  发 NVMe/TCP PDU
   ▼
抽象层（lib/sock/sock.c）
   │  按 impl_name 查表 → 转发给 impl 的函数指针
   ▼
实现层（module/sock/posix/posix.c）
   │  socket() / bind() / listen() / accept()
   │  sendmsg(MSG_ZEROCOPY) / recvmsg()
   │  epoll_wait
   ▼
内核 TCP 栈 → 网卡
```

**注意 NVMe/TCP 的 capsule 是有状态的**：
TCP 流没有消息边界，一个 PDU 可能被拆到好几个 `readv()` 里，
也可能好几个 PDU 挤在一次 `readv()` 里。
所以这一层之上还叠了一层「PDU 重组」逻辑 ——
那是 `lib/nvmf/tcp.c` 自己的事，不是 socket 层的事。

## 9.9 选实现、绑核、限速

### 9.9.1 怎么选实现

三个层次，从高到低：

1. **环境变量**：`SPDK_SOCK_IMPL_DEFAULT=uring`
   （`module/event/subsystems/sock/sock.c:sock_subsystem_init`）—— 改默认实现。
2. **每次连接**：`struct spdk_sock_opts` 里的 `impl_name` 字段
   （`include/spdk/sock.h:impl_name`）—— 这一个 socket 用别的实现。
3. **实现自己的开关**：`spdk_sock_impl_get_opts()` /
   `spdk_sock_impl_set_opts()`（`lib/sock/sock.c:spdk_sock_impl_get_opts`、`lib/sock/sock.c:spdk_sock_impl_set_opts`）
   —— 调 `posix` 特有的选项，比如缓冲区大小、是否开零拷贝。

`struct spdk_sock_impl_opts`（`include/spdk/sock.h:spdk_sock_impl_opts`）里的字段
大部分只对某些实现有意义，比如：

| 字段 | 谁认 |
| --- | --- |
| `recv_buf_size` / `send_buf_size` | posix、uring |
| `enable_zerocopy_send_server` / `_client` | posix |
| `enable_quickack` | posix、uring |
| `enable_placement_id` | posix、uring |

头文件里逐个字段都标了「Used by ...」—— **这是 SPDK 里少见的
把「谁认这个字段」写进公开头文件的做法**。

### 9.9.2 placement id：把 socket 钉在某个核上

`struct spdk_sock_opts` 之外，`struct spdk_sock_impl_opts` 里还有
`enable_placement_id`。开了之后，socket 可以带一个「placement id」，
用来表达「我要待在哪个 CPU 上」。

`lib/sock/sock.c` 里有一套 `spdk_sock_map` 机制
（`lib/sock/sock.c:spdk_sock_map_insert` 起）在维护 placement id → group_impl 的映射。

配套的查询函数是 `spdk_sock_get_optimal_sock_group()`
（`lib/sock/sock.c:spdk_sock_get_optimal_sock_group`）：

```c
	group_impl = sock->net_impl->group_impl_get_optimal(sock, hint_group_impl);
```

`hint` 是调用方给的偏好，`group_impl_get_optimal` 由各实现自己实现
（posix 的版本在 `module/sock/posix/posix.c` 里，
xlio 的在 `module/sock/xlio/xlio.c` 里）。

> **这件事的价值在于 NUMA。**
> 一个 socket 收的数据最终要喂给某块盘 —— 如果 socket 在 NUMA 0 的核上，
> 盘在 NUMA 1，那每次 IO 都要跨一次 NUMA。
> placement id 就是让「收数据的核」和「处理数据的核」尽量对上。

### 9.9.3 限流：连接超时和 ACK 超时

`struct spdk_sock_opts`（`include/spdk/sock.h:spdk_sock_opts`）里还有两个超时：

| 字段 | 含义 |
| --- | --- |
| `connect_timeout` | 建连多久算超时（毫秒，0 = 不限） |
| `ack_timeout` | 等 ACK 等多久，超了就**强行关连接**（毫秒，0 = 不限） |

`connect_timeout` 在 `spdk_sock_connect()` 里被检查过
（`lib/sock/sock.c:spdk_sock_connect`）：

```c
	if (opts_local.connect_timeout > INT_MAX) {
		SPDK_ERRLOG("connect_timeout opt cannot exceed INT_MAX\n");
		return NULL;
	}
```

> `ack_timeout` 是 NVMe-oF TCP 传输的心跳基础：
> 对端失联时，靠它把连接收掉，而不是让资源一直挂着。
> **「TCP 连接是可靠的」这个假设，在存储协议里不能全信** ——
> 机器被拔电的时候，内核不会给你发 FIN。

## 9.10 要点回顾

1. **SPDK 27.01 的树里没有网卡层**。网络出口是 `lib/sock/` 这一层 socket 抽象。
2. `struct spdk_net_impl`（`include/spdk_internal/sock_module.h:spdk_net_impl`）是插件接口，
   一张函数指针表，实现者填自己的表。
3. 注册靠 `__attribute__((constructor))`（`include/spdk_internal/sock_module.h:SPDK_NET_IMPL_REGISTER`），
   链到全局链表 `g_net_impls`（`lib/sock/sock.c:g_net_impls`）。
   **socket 层没有走 SPDK 27.01 的子系统框架** —— 这是一处旧形状的残留。
4. 五个实现：`posix`（默认）、`ssl`、`uring`、`xlio`、`sock_error`。
   前四个构造函数注册，最后一个运行期 RPC 注册。
5. `spdk_sock_group` 是**轮询单元**，内部**每个实现各有一个 group_impl**。
   `spdk_sock_group_poll()`（`lib/sock/sock.c:spdk_sock_group_poll`）是唯一的干活入口，
   一次最多 32 个事件（`include/spdk_internal/sock_module.h:MAX_EVENTS_PER_POLL`）。
6. 接进事件循环有两条路：**主动轮询**（poll group）和**中断**
   （`spdk_sock_group_get_interruptfd()`，`lib/sock/sock.c:spdk_sock_group_get_interruptfd`）。
   中断只负责「什么时候醒」，不负责搬数据。
7. `struct spdk_sock_request`（`include/spdk/sock.h:spdk_sock_request`）把 iovec 数组
   **内嵌在结构体后面**，用指针算术取 —— 因为零长数组是 GNU 扩展。
8. 每个 socket 两条队列：`queued_reqs`（没发）和 `pending_reqs`（发了没回）。
   零拷贝发送让请求在后者上停留很久。
9. 唯一正经的使用者是 NVMe-oF 的 TCP 传输（`lib/nvmf/tcp.c`）。

## 9.11 接下来

- **10 章**：[NVMe-oF 与 nvmf 目标端](./10-NVMe-oF与nvmf目标端.md) ——
  把一块盘变成一个网络服务，transport 怎么插件化，
  SPDK 的 NVMe/TCP initiator 又怎么反过来把它当客户端。
- **11 章**：[应用层与 JSON-RPC 控制面](../../L6-production/learning-path/11-应用层与JSON-RPC控制面.md) ——
  `app/` 目录里那些应用怎么跑起来，控制面怎么用。

> **一条纪律**：这一层几乎没有性能秘密 ——
> **能异步的地方别同步，能零拷贝的地方别拷贝，
> 能不跨 NUMA 就别跨。**
> `spdk_sock_writev_async()` 而不是 `spdk_sock_writev()`，
> `SO_ZEROCOPY` 而不是 `memcpy`，
> `placement_id` 而不是「随机一个核」——
> 这三件事决定了网络出口是不是瓶颈。
