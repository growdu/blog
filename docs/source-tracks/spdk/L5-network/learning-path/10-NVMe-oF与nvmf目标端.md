---
description: "SPDK 27.01 的 NVMe-oF 目标端是怎么搭起来的：tgt、subsystem、namespace、qpair 四层对象各管什么，transport 怎么做成可插拔的方法表，TCP 传输如何落到 socket 抽象层，一次读请求怎么从 socket 走到 bdev 再走回来。"
---

# NVMe-oF：把一块盘变成一个服务

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：这棵树里没有网卡层这件事、目标端的四层对象、transport 插件化的方法表与注册表、TCP 落到 socket 抽象层的那一层、一次 NVMe/TCP 读请求的完整路径、nvmf 的 JSON-RPC 控制面、以及 nvmf 子系统怎么挂进子系统框架。 | 2026-12-07 |

> 这是「SPDK 源码内核」合集 L5 系列的进阶文。
>
> 上一篇（[socket 抽象层：SPDK 的网络出口](./09-socket抽象层与网络出口.md)）讲的是 SPDK 的网络出口怎么抽象。
> 这一篇往上走一层：**NVMe-oF** —— 怎么把一块盘变成一个网络服务。
>
> 读完之后你应该能回答：
> 1. **这棵 SPDK 树里为什么找不到任何网卡驱动？** NVMe/TCP 的包到底是谁收的？
> 2. `spdk_nvmf_tgt` / `spdk_nvmf_subsystem` / `spdk_nvmf_ns` / `spdk_nvmf_qpair` 四者是什么从属关系？
> 3. `struct spdk_nvmf_transport_ops` 是一张什么样的表？**加一个新传输要改多少代码？**
> 4. 一次 NVMe/TCP 读请求从 socket 走到 bdev 再走回 socket，经过哪几个函数？
> 5. `nvmf_create_target` / `nvmf_create_subsystem` / `nvmf_subsystem_add_ns` 分别改了哪一层对象？

本文所有行号基于 `/work/ai/cwork/spdk`（`VERSION` = `27.01.0-pre`，commit `5e718baec`）。

## 10.1 先说一件反直觉的事：这棵树里没有网卡层

按老习惯，你要在 SPDK 里找网卡驱动，大概会去 `module/` 下面翻。翻不到。

```
$ ls module/
accel  bdev  blob  env_dpdk  event  fsdev  keyring  scheduler  sock  vfu_device

$ ls module/event/subsystems/
accel  bdev  fsdev  iobuf  iscsi  keyring  nbd  nvmf  scheduler  scsi
  sock  ublk  vfu_tgt  vhost_blk  vhost_scsi  vmd  xlio
```

**没有 eth，没有 nic，没有 ipoib**，整棵树里也没有 `drivers/` 目录。那 SPDK 怎么收包？分两层说：

1. **网卡驱动在 DPDK 那一侧**，不在 SPDK 里。`dpdk/` 是 SPDK 的 git submodule，在这棵工作树里**是空的**（没 checkout）。
2. **但 SPDK 自己给出的网络出口不是网卡，是 socket。** `module/sock/` 下面有四个实现：`posix`（内核 TCP socket，默认）、`uring`（用 io_uring 收发，socket 还是内核的）、`xlio`（SPDK 自己的用户态 TCP 协议栈，`lib/xlio/`）、`error`（故意失败的桩实现，测试用）。

> **所以 NVMe/TCP 传输（`lib/nvmf/tcp.c`）压根不碰网卡**，它建在这层 socket 抽象层（`lib/sock/sock.c`）之上；RDMA 传输（`lib/nvmf/rdma.c`）是另一条路，走 verbs，不经过 socket。
>
> **这一条是本篇最有价值的信息**：你在 `lib/nvmf/` 里追 NVMe/TCP 的数据流，追到头只会看到 `spdk_sock_recv()`、`spdk_sock_readv()`，**看不到任何网卡寄存器**。「用户态网卡」那一层不在 SPDK 里，在 DPDK 里；SPDK 自己给出的抽象是**字节流 socket**。

## 10.2 NVMe-oF 是什么，SPDK 站在哪一边

**NVMe-oF 就是把 NVMe 协议原样搬到网络上。** host 那边看到的还是一台 NVMe 控制器，只是它跑在别人的机器上，中间的介质从 PCIe 换成了 TCP / RDMA / FC。

SPDK 在这条路上有**两个角色**，代码分得很开：

| 角色 | 干什么 | 代码在哪 | 核心对象 |
| --- | --- | --- | --- |
| **目标端**（target） | 把本地 bdev 暴露成一个网络上的 NVMe 设备 | `lib/nvmf/` | `struct spdk_nvmf_tgt` |
| **发起端**（initiator） | 作为 host 去连远端的 NVMe-oF 设备 | `lib/nvme/` | `struct spdk_nvme_ctrlr` |

发起端那一侧就是 L3 章讲的 SPDK NVMe 驱动 —— `struct spdk_nvme_transport_ops` 里有 PCIe、TCP、RDMA 三种传输（`lib/nvme/nvme_pcie.c:SPDK_NVME_TRANSPORT_REGISTER`、`lib/nvme/nvme_tcp.c:SPDK_NVME_TRANSPORT_REGISTER`、`lib/nvme/nvme_rdma.c:SPDK_NVME_TRANSPORT_REGISTER`）。**同一个 host 进程可以既当发起端又当目标端。**

27.01 里 nvmf 这一层改过名，老文章引的名字经常对不上：`spdk_nvmf_target` → `struct spdk_nvmf_tgt`（`lib/nvmf/nvmf_internal.h:spdk_nvmf_tgt`），`spdk_nvmf_namespace` → `struct spdk_nvmf_ns`（`lib/nvmf/nvmf_internal.h:spdk_nvmf_ns`），`spdk_nvmf_target_get_ns()` → `nvmf_ctrlr_get_ns()`（`lib/nvmf/nvmf_internal.h:nvmf_ctrlr_get_ns`）。还有一个更坑的：**`spdk_nvmf_ctrlr` 和 `spdk_nvme_ctrlr` 是两个完全不同的东西。** 前者在 `lib/nvmf/nvmf_internal.h:spdk_nvmf_ctrlr`，是**目标端**这边 host 侧的一个「会话」；后者在 `lib/nvme/nvme_internal.h:spdk_nvme_ctrlr`，是**发起端**这边的一台 NVMe 控制器。源码给前者的注释说得很直白：*"This structure represents an NVMe-oF controller, which is like a 'session' in networking terms."*

## 10.3 目标端的四层对象

**target**（`spdk_nvmf_tgt`）是一个实例，下面挂若干 transport、若干 subsystem、若干 poll group；**subsystem**（`spdk_nvmf_subsystem`）是一个 NQN，下面挂 namespace 和 host；**namespace**（`spdk_nvmf_ns`）是一个 NSID，挂一块 bdev；**qpair**（`spdk_nvmf_qpair`）是一条连接，横切上面三层。

### 10.3.1 target 与 namespace

`struct spdk_nvmf_tgt`（`lib/nvmf/nvmf_internal.h:spdk_nvmf_tgt`，节选）：

```
// lib/nvmf/nvmf_internal.h:100-137（节选）
struct spdk_nvmf_tgt {
	char					name[NVMF_TGT_NAME_MAX_LENGTH];
	...
	struct subsystem_tree			subsystems;

	TAILQ_HEAD(, spdk_nvmf_transport)	transports;
	TAILQ_HEAD(, spdk_nvmf_poll_group)	poll_groups;
	TAILQ_HEAD(, spdk_nvmf_referral)	referrals;
	...
};
```

`transports` / `poll_groups` / `referrals` 三个是 TAILQ，`subsystems` 是一棵 **RB 树**（按 NQN 排序，查找用二分）。创建入口是 `spdk_nvmf_tgt_create()`（`lib/nvmf/nvmf.c:spdk_nvmf_tgt_create`），它同时把自己注册成一个 io_device（`lib/nvmf/nvmf.c:nvmf_tgt_create_poll_group`），**每个核调一次 `nvmf_tgt_create_poll_group()` 就多一个 poll group** —— 这就是「一个核一个线程，各管各的连接」的落点。namespace 那一层（`struct spdk_nvmf_ns`，`lib/nvmf/nvmf_internal.h:spdk_nvmf_ns`）的关键字段只有几个：`nsid`、`anagrpid`、`subsystem`（指回上层）、**`bdev` 和 `desc`**、以及 `hosts`（哪些 host 能看见这个 namespace）和 `always_visible`。**`bdev` 和 `desc` 是这一层跟存储打交道的全部**：namespace 就是「一块 bdev + 一个 NSID」的绑定关系。namespace 不挂在 target 上，挂在 **subsystem** 上，而且 subsystem 里用**数组**存它们 —— `struct spdk_nvmf_ns **ns`（`lib/nvmf/nvmf_internal.h:spdk_nvmf_subsystem`），**按 NSID 直接索引**，查一个 namespace 是 O(1)，不需要遍历。

### 10.3.2 qpair：连接维度

`struct spdk_nvmf_qpair`（`include/spdk/nvmf_transport.h:spdk_nvmf_qpair`）里面装着 `transport`（哪种传输）、`ctrlr`（CONNECT 之后才有）、`group`（哪个 poll group）、`outstanding`（在途请求的 TAILQ）。**qpair 不挂在 subsystem 上** —— 一个 host 可能连多个 subsystem，一个连接在 CONNECT 命令之前也不知道自己要连哪个 NQN。所以 `ctrlr` 字段在收到 CONNECT 之前是空的。

### 10.3.3 一张图

```
spdk_nvmf_tgt（一个 target 实例）
├─ transports ── TAILQ，每个传输一份
│   └─ spdk_nvmf_transport
│       ├─ ops ─────► spdk_nvmf_transport_ops（方法表）
│       └─ listeners ─ TAILQ，监听地址
├─ subsystems ── RB 树（按 NQN 排序）
│   └─ spdk_nvmf_subsystem（一个 NQN）
│       ├─ ns[] ──── 按 nsid 索引的指针数组
│       │   └─ spdk_nvmf_ns ─ bdev + desc / hosts
└─ poll_groups ─ TAILQ，一个核一个线程
    └─ spdk_nvmf_poll_group ─ tgroups / sgroups[]
```

**qpair 横切上面的三层**：一条连接属于某个 transport、某个 poll group，CONNECT 之后才知道自己属于哪个 subsystem。

## 10.4 transport 插件化：本文的主线

这是 nvmf 这一层最漂亮的设计。**加一种新的 NVMe-oF 传输（FC、UB、whatever），需要改多少代码？** 答案是：**一个 `.c` 文件 + 一张方法表 + 一行注册宏，核心逻辑一行不动。**

### 10.4.1 方法表：`struct spdk_nvmf_transport_ops`

`include/spdk/nvmf_transport.h:spdk_nvmf_transport_ops`。整张表有 30 多个回调，挑关键的看：

| 回调 | 行号 | 作用 |
| --- | ---: | --- |
| `name` | `include/spdk/nvmf_transport.h:name` | 传输名（`"TCP"` / `"RDMA"`） |
| `type` | `include/spdk/nvmf_transport.h:type` | 对应 `enum spdk_nvme_transport_type` |
| `create` / `destroy` | `include/spdk/nvmf_transport.h:create` / `include/spdk/nvmf_transport.h:destroy` | 建 / 拆一个 transport 实例 |
| `listen` | `include/spdk/nvmf_transport.h:listen` | **在某个地址上开始监听** |
| `poll_group_poll` | `include/spdk/nvmf_transport.h:poll_group_poll` | **轮询这个组（收包在这里）** |
| `req_free` | `include/spdk/nvmf_transport.h:req_free` | 释放请求，不回响应 |
| `req_complete` | `include/spdk/nvmf_transport.h:req_complete` | **请求完成，把响应发回 host** |

**「收包」和「回包」被抽象成了 `poll_group_poll` 和 `req_complete`** —— 这正好是一个 socket 程序的形状：不停地 poll 读，收到就干活，干完写回去。

### 10.4.2 注册宏

```
// include/spdk/nvmf_transport.h:790-794
#define SPDK_NVMF_TRANSPORT_REGISTER(name, transport_ops) \
static void __attribute__((constructor)) _spdk_nvmf_transport_register_##name(void) \
{ \
	spdk_nvmf_transport_register(transport_ops); \
}
```

**`__attribute__((constructor))`** —— 构造函数。进程一加载这个 `.o`，这个函数就被自动调用。**不需要谁去「初始化传输列表」**，链接进来的每个传输自己会登记。

### 10.4.3 注册表

`lib/nvmf/transport.c`。注册表本体就是一个 TAILQ：

```
// lib/nvmf/transport.c:22-28
struct nvmf_transport_ops_list_element {
	struct spdk_nvmf_transport_ops			ops;
	TAILQ_ENTRY(nvmf_transport_ops_list_element)	link;
};

TAILQ_HEAD(nvmf_transport_ops_list, nvmf_transport_ops_list_element)
g_spdk_nvmf_transport_ops = TAILQ_HEAD_INITIALIZER(g_spdk_nvmf_transport_ops);
```

注册函数 `spdk_nvmf_transport_register()`（`lib/nvmf/transport.c:spdk_nvmf_transport_register`，节选）：

```
// lib/nvmf/transport.c:42-63（节选）
void
spdk_nvmf_transport_register(const struct spdk_nvmf_transport_ops *ops)
{
	struct nvmf_transport_ops_list_element *new_ops;

	if (nvmf_get_transport_ops(ops->name) != NULL) {
		SPDK_ERRLOG("Double registering nvmf transport type %s.\n", ops->name);
		assert(false);
		return;
	}
	...
	TAILQ_INSERT_TAIL(&g_spdk_nvmf_transport_ops, new_ops, link);
}
```

**重复注册会直接 `assert(false)`** —— 同名传输只允许一个。查表函数 `nvmf_get_transport_ops()`（`lib/nvmf/transport.c:nvmf_get_transport_ops`）按名字线性扫，**大小写不敏感**（`strcasecmp`）—— 所以 RPC 里的 `trtype` 写 `"tcp"` 或 `"TCP"` 都行。

### 10.4.4 TCP 和 RDMA 各自在哪注册

TCP 的方法表在 `lib/nvmf/tcp.c:spdk_nvmf_transport_tcp`（节选）：

```
// lib/nvmf/tcp.c:3922-3954（节选）
const struct spdk_nvmf_transport_ops spdk_nvmf_transport_tcp = {
	.name = "TCP",
	.type = SPDK_NVME_TRANSPORT_TCP,
	.create = nvmf_tcp_create,
	.destroy = nvmf_tcp_destroy,

	.listen = nvmf_tcp_listen,
	.stop_listen = nvmf_tcp_stop_listen,

	.poll_group_create = nvmf_tcp_poll_group_create,
	.poll_group_poll = nvmf_tcp_poll_group_poll,
	...
	.req_free = nvmf_tcp_req_free,
	.req_complete = nvmf_tcp_req_complete,
	...
};
```

注册就在下一行；RDMA 的注册在 `lib/nvmf/rdma.c:SPDK_NVMF_TRANSPORT_REGISTER`：

```
// lib/nvmf/tcp.c:3956-3956
SPDK_NVMF_TRANSPORT_REGISTER(tcp, &spdk_nvmf_transport_tcp);
```

```
// lib/nvmf/rdma.c:5191-5191
SPDK_NVMF_TRANSPORT_REGISTER(rdma, &spdk_nvmf_transport_rdma);
```

对照这两张表，差别很有意思：**「可选」是真的可选**。TCP 没有 `cdata_init`（IDENTIFY 数据是固定的），RDMA 有，就自己填；TCP 有 `subsystem_add_host`，RDMA 没有；RDMA 有 `poll_group_dump_stat`，TCP 没有。**表里不填就是 NULL，通用代码会判空。**

### 10.4.5 加一个新传输要改多少代码

现在可以回答开头那个问题了。假设要加一个 FC 传输（这棵树里其实**已经有**了，`lib/nvmf/fc.c`，但它要 `CONFIG_FC=y` 才编）：写一份 `struct spdk_nvmf_transport_ops`、实现里面的回调、加一行 `SPDK_NVMF_TRANSPORT_REGISTER(fc, &fc_ops);`，最后把 `.c` 加进 `lib/nvmf/Makefile` 的 `C_SRCS`。**核心逻辑一行不动。** target、subsystem、namespace、poll group、JSON-RPC 全都不知道「FC」这个传输的存在。

看 `lib/nvmf/Makefile` 就明白 FC 是怎么被「加进来」的（`lib/nvmf/Makefile`，节选）：

```
// lib/nvmf/Makefile:12-48（节选）
C_SRCS = ctrlr.c ctrlr_discovery.c ctrlr_bdev.c \
	 subsystem.c nvmf.c nvmf_rpc.c transport.c tcp.c \
	 stubs.c mdns_server.c

C_SRCS-$(CONFIG_RDMA) += rdma.c
...
ifeq ($(CONFIG_FC),y)
C_SRCS += fc.c fc_ls.c
```

**默认编进来的只有 TCP。** RDMA 要 `--enable-rdma`，FC 要 `--with-fc`，vfio-user 要 `--with-vfio-user`。没打开的传输，那个文件根本不参与编译，`SPDK_NVMF_TRANSPORT_REGISTER` 也就不会执行。

> **这是「编译期裁剪」而不是「运行期加载」**：SPDK 的传输是静态链接进进程的，不是插件。想要 FC，得重新编译。

## 10.5 TCP 传输怎么落到 socket 层

nvmf 的 TCP 传输**不直接碰 socket API**，它调的是 `lib/sock/sock.c` 的抽象接口。`nvmf_tcp_listen()`（`lib/nvmf/tcp.c:nvmf_tcp_listen`）里建监听 socket：

```
// lib/nvmf/tcp.c:1066-1074（节选）
	port->listen_sock = spdk_sock_listen(trid->traddr, trsvcid_int, &opts);
	if (port->listen_sock == NULL) {
		SPDK_ERRLOG("spdk_sock_listen(%s, %d) failed: %s (%d)\n",
			    spdk_strerror(errno), errno);
		...
	}
```

`spdk_sock_listen()` 在 `lib/sock/sock.c:spdk_sock_listen`，它要做的第一件事是**挑一个实现** —— 从 `g_net_impls` 这条 STAILQ（`lib/sock/sock.c:g_net_impls`）里按名字找（`lib/sock/sock.c:STAILQ_FOREACH_FROM`）：没指定 `impl_name` 就用默认实现，然后 `STAILQ_FOREACH_FROM` 线性扫过去比对名字。**跟 nvmf 的 transport 注册表一模一样的套路** —— 一个链表 + 一个 register 函数 + 一个构造函数宏：

```
// include/spdk_internal/sock_module.h:136-147（节选）
#define SPDK_NET_IMPL_REGISTER(name, impl) \
static void __attribute__((constructor)) net_impl_register_##name(void) \
{ \
	spdk_net_impl_register(impl); \
}
...
#define SPDK_NET_IMPL_REGISTER_DEFAULT(name, impl) \
	spdk_net_impl_register(impl); \
	spdk_sock_set_default_impl(SPDK_STRINGIFY(name)); \
}
```

`posix` 用的是 `SPDK_NET_IMPL_REGISTER_DEFAULT`（`module/sock/posix/posix.c:SPDK_NET_IMPL_REGISTER_DEFAULT`），所以它是默认实现；`ssl`、`uring`、`xlio`、`error` 走普通注册。接受连接在 `nvmf_tcp_port_accept()`（`lib/nvmf/tcp.c:nvmf_tcp_port_accept`）：

```
// lib/nvmf/tcp.c:1532-1549（节选）
static uint32_t
nvmf_tcp_port_accept(struct spdk_nvmf_tcp_port *port)
{
	struct spdk_sock *sock;
	...
	for (i = 0; i < NVMF_TCP_MAX_ACCEPT_SOCK_ONE_TIME; i++) {
		sock = spdk_sock_accept(port->listen_sock);
		...
		nvmf_tcp_handle_connect(port, sock);
	}
```

`spdk_sock_accept()` 在 `lib/sock/sock.c:spdk_sock_accept`，它转手就调了 `sock->net_impl->accept(sock)` —— **又是那张方法表**。新连接最后交给 `spdk_nvmf_tgt_new_qpair()`（`lib/nvmf/nvmf.c:spdk_nvmf_tgt_new_qpair`），由它挑一个 poll group 放进去。

> **到这里「TCP 传输 → socket 层」的链条就完整了**：
> `nvmf_tcp_listen` → `spdk_sock_listen` → `spdk_net_impl::listen`（posix 或 uring）；
> `nvmf_tcp_port_accept` → `spdk_sock_accept` → `spdk_net_impl::accept`。
>
> socket 抽象层本身（posix / uring / xlio 三个实现怎么写的、怎么跟 reactor 配合）是上一篇的内容，这里点到为止。

## 10.6 一次 NVMe/TCP 读请求怎么走

从 host 发一个 READ 到数据回到 host，一共经过**两个状态机 + 一层协议分发**。

### 10.6.1 第一步：socket 收包 → PDU

`nvmf_tcp_sock_process()`（`lib/nvmf/tcp.c:nvmf_tcp_sock_process`）是一个 recv 状态机，状态在 `enum nvme_tcp_pdu_recv_state` 里：`AWAIT_PDU_READY`（拿一个空闲 PDU）、`AWAIT_PDU_CH`（读公共头）、`AWAIT_PDU_PSH`（读专属头）、`AWAIT_REQ`（头齐了，认命令）、`AWAIT_PDU_BUF`（等缓冲区）、`AWAIT_PDU_PAYLOAD`（读写数据段）。关键几行（节选）：

```
// lib/nvmf/tcp.c:2639-2661（节选）
		case NVME_TCP_PDU_RECV_STATE_AWAIT_PDU_CH:
			if (spdk_unlikely(tqpair->state == NVMF_TCP_QPAIR_STATE_INITIALIZING)) {
				return rc;
			}

			rc = nvmf_tcp_read_data(tqpair,
						sizeof(struct spdk_nvme_tcp_common_pdu_hdr) - pdu->ch_valid_bytes,
						(void *)&pdu->hdr.common + pdu->ch_valid_bytes);
```

读满公共头之后调 `nvmf_tcp_pdu_ch_handle()`（`lib/nvmf/tcp.c:nvmf_tcp_pdu_ch_handle`），再读专属头，然后 `nvmf_tcp_pdu_psh_handle()`（`lib/nvmf/tcp.c:nvmf_tcp_pdu_psh_handle`）。头都齐了，状态转到 `AWAIT_REQ`，在那里调 `nvmf_tcp_capsule_cmd_hdr_handle()`（`lib/nvmf/tcp.c:nvmf_tcp_capsule_cmd_hdr_handle`）。

### 10.6.2 第二步：PDU → 请求

`nvmf_tcp_capsule_cmd_hdr_handle()`（`lib/nvmf/tcp.c:nvmf_tcp_capsule_cmd_hdr_handle`）分配一个 `spdk_nvmf_tcp_req`，然后交给请求状态机 `nvmf_tcp_req_process()`（`lib/nvmf/tcp.c:nvmf_tcp_req_process`）。请求状态机的第一个状态是 `TCP_REQUEST_STATE_NEW`，**NVMe 命令就是在这里从 PDU 里抠出来的**：

```
// lib/nvmf/tcp.c:3111-3112
			/* copy the cmd from the receive pdu */
			tcp_req->cmd = tqpair->pdu_in_progress->hdr.capsule_cmd.ccsqe;
```

**READ 命令要往 host 发数据**，所以需要先有缓冲区。缓冲区到手之后状态转成 `TCP_REQUEST_STATE_READY_TO_EXECUTE`，那里统一调 `spdk_nvmf_request_exec()`（`lib/nvmf/tcp.c:spdk_nvmf_request_exec`）。

### 10.6.3 第三步：分发到 IO 队列

`spdk_nvmf_request_exec()`（`lib/nvmf/ctrlr.c:spdk_nvmf_request_exec`）做三路分发：

```
// lib/nvmf/ctrlr.c:5967-5973
	if (spdk_unlikely(req->cmd->nvmf_cmd.opcode == SPDK_NVME_OPC_FABRIC)) {
		status = nvmf_ctrlr_process_fabrics_cmd(req);
	} else if (spdk_unlikely(nvmf_qpair_is_admin_queue(qpair))) {
		status = nvmf_ctrlr_process_admin_cmd(req);
	} else {
		status = nvmf_ctrlr_process_io_cmd(req);
	}
```

`SPDK_NVME_OPC_FABRIC` 走 `nvmf_ctrlr_process_fabrics_cmd()`（CONNECT / DISCONNECT，**连接建立走这里**）；admin 队列（qid == 0）走 `nvmf_ctrlr_process_admin_cmd()`；其它走 `nvmf_ctrlr_process_io_cmd()`。

### 10.6.4 第四步：找 namespace

`nvmf_ctrlr_process_io_cmd()`（`lib/nvmf/ctrlr.c:nvmf_ctrlr_process_io_cmd`）里，第一件事就是 `nvmf_ctrlr_get_ns(ctrlr, nsid)`（`lib/nvmf/ctrlr.c:nvmf_ctrlr_get_ns`）：

```
// lib/nvmf/nvmf_internal.h:626-633
static inline struct spdk_nvmf_ns *
nvmf_ctrlr_get_ns(struct spdk_nvmf_ctrlr *ctrlr, uint32_t nsid)
{
	struct spdk_nvmf_subsystem *subsystem = ctrlr->subsys;
	struct spdk_nvmf_ns *ns = _nvmf_subsystem_get_ns(subsystem, nsid);

	return ns && nvmf_ctrlr_ns_is_visible(ctrlr, nsid) ? ns : NULL;
}
```

**它做两件事**：从 subsystem 的数组里按 NSID 取 ns；检查这个 namespace 对这个 controller **可见不可见**（`nvmf_ctrlr_ns_is_visible()`）。**「可见性」是 nvmf 的一等概念** —— `nvmf_ns_add_host` 这个 RPC 干的就是给某个 host 授权看某个 namespace。

### 10.6.5 第五步：落到 bdev

找到 ns 之后取出 bdev、desc 和 io channel（`lib/nvmf/ctrlr.c:nvmf_ctrlr_process_io_cmd`），opcode 分派（`lib/nvmf/ctrlr.c:SPDK_NVME_OPC_READ`）里 READ 走 `nvmf_bdev_ctrlr_read_cmd()`（`lib/nvmf/ctrlr_bdev.c:nvmf_bdev_ctrlr_read_cmd`）。它先查 LBA 越界、再查 SGL 长度，然后：

```
// lib/nvmf/ctrlr_bdev.c:464-468
	assert(!spdk_nvmf_request_using_zcopy(req));

	rc = spdk_bdev_readv_blocks_ext(desc, ch, spdk_nvmf_request_get_iov(req), req->iovcnt,
					start_lba, num_blocks,
					nvmf_bdev_ctrlr_complete_cmd, req, &opts);
```

**这一步就进 bdev 了** —— `spdk_bdev_readv_blocks_ext()` 是 L4 章讲的那个入口。

### 10.6.6 第六步：完成，回到 socket

bdev 完成回调是 `nvmf_bdev_ctrlr_complete_cmd()`（`lib/nvmf/ctrlr_bdev.c:nvmf_bdev_ctrlr_complete_cmd`），它把状态填进 completion，再调 `spdk_nvmf_request_complete(req)`。后者（`lib/nvmf/ctrlr.c:spdk_nvmf_request`）**不直接完成**，它把完成动作投递到 poll group 所在的线程：

```
// lib/nvmf/ctrlr.c:5795-5802
spdk_nvmf_request_complete(struct spdk_nvmf_request *req)
{
	struct spdk_nvmf_qpair *qpair = req->qpair;

	spdk_thread_exec_msg(qpair->group->thread, _nvmf_request_complete, req);

	return 0;
}
```

`_nvmf_request_complete()`（`lib/nvmf/ctrlr.c:_nvmf_request_complete`）跑在那个线程上，最后落到 `nvmf_transport_req_complete()`（`lib/nvmf/transport.c:nvmf_transport_req_complete`）：

```
// lib/nvmf/transport.c:789-792
nvmf_transport_req_complete(struct spdk_nvmf_request *req)
{
	req->qpair->transport->ops->req_complete(req);
}
```

**这就是方法表里的 `req_complete`。** TCP 传输的实现是 `nvmf_tcp_req_complete()`（`lib/nvmf/tcp.c:nvmf_tcp_req_complete`），它把请求状态机从 `EXECUTING` 推到 `EXECUTED`，然后再调一次 `nvmf_tcp_req_process()` —— **数据这时才写回 socket**。

### 10.6.7 整条链

```
host ──NVMe/TCP PDU──► nvmf_tcp_sock_process()
   ▼ nvmf_tcp_capsule_cmd_hdr_handle()
   ▼ nvmf_tcp_req_process()
   ▼ spdk_nvmf_request_exec()
   ▼ nvmf_ctrlr_process_io_cmd()
   ▼   nvmf_ctrlr_get_ns()  查 ns + 查可见性
   ▼ nvmf_bdev_ctrlr_read_cmd()
   ▼   spdk_bdev_readv_blocks_ext()
   ▼ （bdev 层）── 完成 ──► nvmf_bdev_ctrlr_complete_cmd()
   ▼   spdk_nvmf_request_complete() → 投递到 poll group 线程
   ▼ _nvmf_request_complete()
   ▼   nvmf_transport_req_complete() → ops->req_complete → nvmf_tcp_req_complete()
```

## 10.7 控制面：nvmf 的 JSON-RPC

目标端的配置全靠 JSON-RPC。方法定义在 `lib/nvmf/nvmf_rpc.c`，用 `SPDK_RPC_REGISTER` 宏注册（`include/spdk/rpc.h:SPDK_RPC_REGISTER`）：

```
// include/spdk/rpc.h:118-122
#define SPDK_RPC_REGISTER(method, func, state_mask) \
static void __attribute__((constructor(1000))) rpc_register_##func(void) \
{ \
	spdk_rpc_register_method(method, func, state_mask); \
}
```

**又是构造函数** —— 和 transport 注册一个套路。按层次看这几个关键方法：

| 方法 | 行号 | 改的是哪一层 |
| --- | ---: | --- |
| `nvmf_create_target` | `lib/nvmf/nvmf_rpc.c:rpc_nvmf_create_target` | 建 `spdk_nvmf_tgt` |
| `nvmf_create_transport` | `lib/nvmf/nvmf_rpc.c:rpc_nvmf_create_transport` | 建 transport（按名字查表） |
| `nvmf_create_subsystem` | `lib/nvmf/nvmf_rpc.c:rpc_nvmf_create_subsystem` | 建 subsystem（NQN） |
| `nvmf_subsystem_add_ns` | `lib/nvmf/nvmf_rpc.c:rpc_nvmf_subsystem_add_ns` | 加 namespace |
| `nvmf_ns_add_host` | `lib/nvmf/nvmf_rpc.c:rpc_nvmf_ns_add_host` | 授权某个 host 看某个 ns |

**顺序是固定的**：先 `nvmf_create_transport`，再 `nvmf_create_target`，再 `nvmf_create_subsystem`，最后 `nvmf_subsystem_add_ns`。namespace 必须挂在某个 bdev 上，没有 bdev 就没有 namespace。`nvmf_create_transport` 的实现关键就一行（`lib/nvmf/nvmf_rpc.c:rpc_nvmf_create_transport`）：`spdk_nvmf_transport_create_async(req->trtype, &opts, ...)`。**`req->trtype` 就是传输表里那个 `name`** —— RPC 里传的字符串（`"TCP"` / `"RDMA"`）拿去 `nvmf_get_transport_ops()` 里查表。**传输没编进来就查不到**，会直接报 `Transport type '%s' unavailable.`（`lib/nvmf/transport.c:nvmf_get_transport_ops`）。还有一组是**子系统级别的配置**，在 `module/event/subsystems/nvmf/nvmf_rpc.c` 里：`nvmf_set_max_subsystems`、`nvmf_set_config`、`nvmf_set_crdt`。`SPDK_RPC_STARTUP` 表示**只能在启动阶段调**，`SPDK_RPC_RUNTIME` 表示运行期也能调。

> **完整的 JSON-RPC 控制面（怎么连、怎么发、返回值长什么样）是 L6 阶段第一篇的内容。** 这一节只讲 nvmf 这条线上的方法有哪些。

## 10.8 nvmf 子系统怎么挂进子系统框架

L1 章讲过：27.01 用的是**子系统框架**（`SPDK_SUBSYSTEM_REGISTER` + 依赖声明），老的 `spdk_module_register` 已经没了。

nvmf 的目标端子系统在 `module/event/subsystems/nvmf/nvmf_tgt.c`，注册在文件末尾：

```
// module/event/subsystems/nvmf/nvmf_tgt.c:979-991（节选）
static struct spdk_subsystem g_spdk_subsystem_nvmf = {
	.name = "nvmf",
	.init = nvmf_subsystem_init,
	...
};

SPDK_SUBSYSTEM_REGISTER(g_spdk_subsystem_nvmf)
SPDK_SUBSYSTEM_DEPEND(nvmf, bdev)
SPDK_SUBSYSTEM_DEPEND(nvmf, keyring)
SPDK_SUBSYSTEM_DEPEND(nvmf, sock)
SPDK_SUBSYSTEM_DEPEND(nvmf, accel)
SPDK_SUBSYSTEM_DEPEND(nvmf, iobuf)
```

**五条依赖**：`bdev`（namespace 底下就是 bdev）、`keyring`（DH-HAP 认证要查密钥）、**`sock`（TCP 传输建在 socket 抽象层上）**、`accel`、`iobuf`（请求的数据缓冲区来自 iobuf）。框架靠这些依赖排出初始化顺序：`bdev` / `sock` / `iobuf` 都得先于 `nvmf` 起来。宏本身在 `include/spdk/init.h:SPDK_SUBSYSTEM_REGISTER`，展开就是一个 `__attribute__((constructor))`。

nvmf 子系统的 init 是 `nvmf_subsystem_init()`（`module/event/subsystems/nvmf/nvmf_tgt.c:nvmf_subsystem_init`），它不干活，只是把状态机踢起来；真正的活儿在 `nvmf_tgt_advance_state()`（`module/event/subsystems/nvmf/nvmf_tgt.c:nvmf_tgt_advance_state`）：

```
NVMF_TGT_INIT_NONE
   ↓ NVMF_TGT_INIT_CREATE_TARGET      ← spdk_nvmf_tgt_create()
   ↓ NVMF_TGT_INIT_CREATE_POLL_GROUPS ← 每个核建一个 poll group
   ↓ NVMF_TGT_INIT_START_SUBSYSTEMS   ← spdk_nvmf_subsystem_start()
   ↓ NVMF_TGT_RUNNING
```

**建 target 那一步**在 `module/event/subsystems/nvmf/nvmf_tgt.c:spdk_nvmf_tgt_create`：`spdk_nvmf_tgt_create()` 加上 `nvmf_add_discovery_subsystem()`。**注意：这里只建了 target 和 discovery subsystem**，真正的 NVMe 存储 subsystem 要等 JSON-RPC 的 `nvmf_create_subsystem` 才建。

## 10.9 本章要点回顾

1. **这棵 SPDK 树里没有任何网卡驱动**。`module/` 下只有 `sock`，`dpdk/` 是没 checkout 的子模块。SPDK 的网络出口是**字节流 socket**。
2. **socket 抽象层（`lib/sock/sock.c`）有 4 个实现**：`posix`（默认，内核 socket）、`uring`、`xlio`（用户态 TCP 栈）、`error`。NVMe/TCP 建在它之上；RDMA 走 verbs，不经过 socket。
3. **27.01 里 nvmf 改过名**：`spdk_nvmf_target` → `spdk_nvmf_tgt`，`spdk_nvmf_namespace` → `spdk_nvmf_ns`。**`spdk_nvmf_ctrlr`（目标端的会话）和 `spdk_nvme_ctrlr`（发起端的控制器）是两个东西。**
4. **目标端四层**：tgt（实例）→ subsystem（NQN）→ ns（NSID + bdev），外加**横切的 qpair**（一条连接）。ns 存在 subsystem 的**数组**里，按 NSID 索引，查找 O(1)。
5. **`struct spdk_nvmf_transport_ops` 是 transport 插件化的核心**：30 多个回调，涵盖 listen / poll / req_complete 全部生命周期。**加一个新传输 = 一张表 + 一行注册宏，核心逻辑一行不动。**
6. **注册用构造函数宏**（`SPDK_NVMF_TRANSPORT_REGISTER` / `SPDK_NET_IMPL_REGISTER` / `SPDK_RPC_REGISTER` / `SPDK_SUBSYSTEM_REGISTER`）—— 全是同一个套路：**链接进来就自动登记**。
7. **传输是编译期裁剪的**，不是运行期插件。`lib/nvmf/Makefile` 里 RDMA / FC / vfio-user 各有各的开关。
8. **一次 NVMe/TCP 读请求**：两个状态机（`nvmf_tcp_sock_process` 收 PDU、`nvmf_tcp_req_process` 处理请求）→ `spdk_nvmf_request_exec` 分发 → `nvmf_ctrlr_get_ns` 查 ns 并查可见性 → `spdk_bdev_readv_blocks_ext` → 完成后经 `ops->req_complete` 写回 socket。

## 10.10 接下来

- **L6 阶段第一篇**
  [应用层与 JSON-RPC 控制面](../../L6-production/learning-path/11-应用层与JSON-RPC控制面.md)：
  上一节列的那些 `nvmf_*` 方法，怎么在 unix socket 上真的发出去、返回值长什么样、
  怎么用脚本把一个 target 从零搭起来。
