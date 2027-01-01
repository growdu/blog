---
description: "一次 sendto 从系统调用走到网卡：socket 层、sk_buff、TCP/UDP 发送、netfilter 钩子、qdisc 与驱动逐层拆开，每处给出 v7.4.0-rc3 树里的真实行号。"
---

# 网络协议栈：一次 `sendto` 的完整链路

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：一次 `sendto` 的完整调用链（socket 层 → 传输层 → IP 层 → netfilter → qdisc → 驱动）、`struct socket` / `struct sock` / `struct msghdr` 与 socket 状态机、`sk_buff` 的几何与分配释放、`skb_copy` / `skb_clone` / `skb_split` 的区别、TCP 发送队列与 `tcp_write_xmit` 的交棒时机、UDP 与 IP 头的写出、netfilter 钩子与 conntrack 记账、qdisc 与 NAPI 的分工、收包路径，以及 `ss` / `tcpdump` / `/proc/net/tcp` / GDB 四种观测手段。行号全部基于 v7.4.0-rc3 树逐条核对。 | 2026-12-06 |

> 目标：把「一个包从用户态走到网卡」拆到函数与字段这一层。读完你应该能回答：
> `sendto` 之后，用户态的字节是在哪一步被拷进内核的、拷到了什么结构里？
> `sk_buff` 到底是什么？谁分配、谁释放、什么时候才真正释放？
> TCP 的发送和 UDP 的发送差别在哪？两者各自在哪个函数上「交棒」给 IP 层？
> 包是在哪一步被排进队列的？排进的是谁的队列？
> 一次 `sendto` 返回的时候，数据已经出网卡了吗？
>
> 本文所有行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`，
> `git describe` 为 `v7.4-rc3-149-g666539eecdf4`）。
> 上一章讲块层那条路；这一章讲网络这条 —— 同样是「用户态一次调用 → 内核 → 设备」，
> 骨架长得几乎一样，换的却是里面每一个零件。

## 9.1 全景：一次 `sendto` 要穿过七道门

一次 `sendto()` 和一次 `write()` 一样，只在开头用掉一次硬件陷阱：
`syscall` 指令触发中断，入口汇编把现场压成 `struct pt_regs`，
然后一路 C 代码走到设备侧（这条入口路径见
[01 整体架构与一次系统调用的完整链路](../../L2-architecture/learning-path/01-整体架构与一次系统调用的完整链路.md)）。

`sendto` 的系统调用号是 **44**（`arch/x86/entry/syscalls/syscall_64.tbl:sys_sendto`），
`socket` 是 41，`sendmsg` 是 46。

整条链分三段看：系统调用到 socket 层、传输层到 netfilter、IP 层到驱动。

```mermaid
flowchart TD
    A["sendto()<br/>net/socket.c:2286"] --> B["__sys_sendto<br/>net/socket.c:2248"]
    B --> C["__sock_sendmsg<br/>net/socket.c:813"]
    C --> D["sock_sendmsg_nosec<br/>net/socket.c:798"]
    D --> E["inet_sendmsg<br/>net/ipv4/af_inet.c:857"]
    E --> F["prot->sendmsg<br/>tcp_sendmsg / udp_sendmsg"]
```

进了 `prot->sendmsg` 才分 TCP / UDP 两条支线，两条最后都汇到 IP 层：

```mermaid
flowchart TD
    F["prot->sendmsg<br/>tcp_sendmsg / udp_sendmsg"]
    F --> G1["tcp_sendmsg_locked<br/>net/ipv4/tcp.c:1122"]
    F --> G2["udp_sendmsg<br/>net/ipv4/udp.c:1256"]
    G1 --> H["tcp_write_xmit<br/>net/ipv4/tcp_output.c:3028"]
    H --> I["ip_queue_xmit<br/>net/ipv4/ip_output.c:545"]
    G2 --> I
    I --> J["ip_local_out<br/>net/ipv4/ip_output.c:125"]
    J --> K["nf_hook(NF_INET_LOCAL_OUT)<br/>net/ipv4/ip_output.c:119"]
```

过了 netfilter 的 `LOCAL_OUT` 钩子，剩下的都是 IP 层往下交到设备：

```mermaid
flowchart TD
    K["nf_hook(NF_INET_LOCAL_OUT)<br/>net/ipv4/ip_output.c:119"] --> L["dst_output to ip_output<br/>net/ipv4/ip_output.c:427"]
    L --> M["ip_finish_output then neigh_output<br/>net/ipv4/ip_output.c:317"]
    M --> N["__dev_queue_xmit<br/>net/core/dev.c:4989"]
    N --> O["q->enqueue 排进 qdisc"]
    O --> P["dev_hard_start_xmit<br/>net/core/dev.c:4074"]
    P --> Q["ndo_start_xmit 驱动"]
```

七道门分别是：

| # | 门 | 谁把活接过去 | 这一层的核心数据结构 |
| --- | --- | --- | --- |
| 1 | 系统调用入口 | `do_syscall_64` | `struct pt_regs` |
| 2 | socket 层 | `inet_sendmsg` | `struct socket` / `struct sock` / `struct msghdr` |
| 3 | 传输层 | `tcp_sendmsg` / `udp_sendmsg` | `struct tcp_sock` / `struct udp_sock` |
| 4 | 包容器 | — | `struct sk_buff` |
| 5 | IP 层 | `ip_queue_xmit` → `ip_local_out` | `struct iphdr` / `struct rtable` |
| 6 | netfilter | `nf_hook` | `struct nf_hook_state` / `struct nf_hook_ops` |
| 7 | 设备层 | `__dev_queue_xmit` | `struct net_device` / `struct Qdisc` |

**这三张图里最该先记住的一点**：`sendto` 的数据要经过**两次**「排队」，
一次在内核协议栈内部（TCP 的发送队列），一次在设备侧（qdisc）。
真正把包交给网卡驱动的那一步（`ndo_start_xmit`）离用户态已经很远了。

### 9.1.1 与存储 I/O 那条路的对照

前面 06/07/08 三章走的是「用户态 `write` → VFS → 页缓存 → 块层 → 设备」这条路。
把两条路并排放，能看出内核的分层有多一致：

| 环节 | 存储 I/O（06/07/08） | 网络 I/O（本章） |
| --- | --- | --- |
| 用户态入口 | `write()` | `sendto()` |
| 内核里的包容器 | `struct folio`（页缓存） | `struct sk_buff` |
| 「排队」的结构 | inode 的脏页链表 + `bdi_writeback` | socket 的 `sk_write_queue` + qdisc |
| 排队的原因 | 后台回写（异步落盘） | 窗口/拥塞限制、网卡发送队列满 |
| 交给下一层的动作 | `submit_bio` | `dev_queue_xmit` |
| 下一层的描述符 | `struct bio`（页 + 偏移 + 长度） | `struct sk_buff`（头 + 链 + 尾） |
| 设备侧抽象 | `blk_mq` + `struct request` | `struct net_device` + `struct Qdisc` |
| 「做完了」的通知 | 块层中断 → 完成回调 → 唤醒等待者 | 网卡中断 → NAPI 轮询 → 协议栈处理 |
| 「一次调用不保证一次 IO」 | 一次 `write` 可能被切成多个 bio | 一次 `sendto` 可能被切成多个 skb（TCP）或一个（UDP） |
| 合并的粒度 | 相邻的页合并成一个 bio | 相邻的 skb 合并成一个 GSO 大包 |

**相同的骨架**是：用户态一次调用 → 一个「请求描述符」 → 一层层的排队 → 设备。
**不同的零件**是：存储路的容器是「页」，网络路的容器是「带头部预留和分片链的 skb」。

> **注意**：也有根本不同的地方 —— **存储路的 `write` 返回时数据还在内存里**（页缓存），
> 要等回写线程异步落盘；**网络路的 `sendto` 返回时，数据已经交给了 IP 层甚至网卡队列**，
> 但**不保证已经发出线缆**。TCP 尤其如此：`sendto` 返回只说明数据被拷进了
> socket 的发送队列并交给了 IP 层，之后还要等拥塞窗口、对端 ACK、重传计时器
> 这些异步机制推动。网络协议栈的「延迟落地」比存储栈更复杂。

## 9.2 socket 层：把 fd 变成一个「能发消息的对象」

### 9.2.1 `__sys_sendto`：第一件事是搬地址，第二件事是搬数据描述符

`sendto` 的入口在 `net/socket.c:__sys_sendto`，它把参数转交给 `__sys_sendto`
（`__sys_sendto`）。这段代码不长，但每一行都有讲究：

```c
// net/socket.c:2248-2284
int __sys_sendto(int fd, void __user *buff, size_t len, unsigned int flags,
		 struct sockaddr __user *addr,  int addr_len)
{
	struct socket *sock;
	struct sockaddr_storage address;
	int err;
	struct msghdr msg;

	err = import_ubuf(ITER_SOURCE, buff, len, &msg.msg_iter);
	if (unlikely(err))
		return err;

	CLASS(fd, f)(fd);
	if (fd_empty(f))
		return -EBADF;
	sock = sock_from_file(fd_file(f));
	if (unlikely(!sock))
		return -ENOTSOCK;

	msg.msg_name = NULL;
	msg.msg_control = NULL;
	msg.msg_controllen = 0;
	msg.msg_namelen = 0;
	msg.msg_ubuf = NULL;
	if (addr) {
		err = move_addr_to_kernel(addr, addr_len, &address);
		if (err < 0)
			return err;
		msg.msg_name = (struct sockaddr *)&address;
		msg.msg_namelen = addr_len;
	}
	flags &= ~MSG_INTERNAL_SENDMSG_FLAGS;
	if (sock->file->f_flags & O_NONBLOCK)
		flags |= MSG_DONTWAIT;
	msg.msg_flags = flags;
	return __sock_sendmsg(sock, &msg);
}
```

读法：

1. **`import_ubuf(ITER_SOURCE, buff, len, &msg.msg_iter)`** ——
   注意这里**没有 `copy_from_user`**。用户态的缓冲区没有被复制，
   只是被包成了一个 `struct iov_iter`（迭代器）挂在 `msg.msg_iter` 上。
   真正的拷贝发生在更下面（TCP 侧是 `skb_copy_to_page_nocache`，
   UDP 侧是 `ip_append_data`）。**这是一个重要区别**：
   `sendto` 的入口只搬「地址」，不搬「数据」。
2. **`CLASS(fd, f)(fd)`** —— 这是内核里的一个 cleanup 辅助宏，
   作用域结束时自动 `fput()` 掉 fd 对应的 `struct file`。
   整个系统调用期间 socket 是被 `struct file` 引用着的。
3. **`move_addr_to_kernel`** —— 把 `struct sockaddr` 从用户态搬进内核栈上的
   `struct sockaddr_storage address`，然后把 `msg.msg_name` 指过去。
4. **`msg.msg_flags = flags`** 之后交给 `__sock_sendmsg`。

> **注意**：`sendto` 的 `msg` 是**栈上局部变量**，`msg_iter` 里挂着用户指针。
> 所以在 `__sys_sendmsg`（`sendmsg`/`sendmmsg` 那一族）里，
> `msghdr` 是从用户态整个拷进来的，而 `iov` 数组会被转成迭代器
> （`net/socket.c:___sys_sendmsg` 的 `___sys_sendmsg`）。
> **老文章讲「`msghdr` 里有 `msg_iov` 和 `msg_iovlen` 两个字段」已经不成立** ——
> 这棵树里 `struct msghdr` 只有一个 `struct iov_iter msg_iter`
> （`include/linux/socket.h:msghdr`）。

### 9.2.2 `struct msghdr`：一个消息的描述符

`struct msghdr` 定义在 `include/linux/socket.h:msghdr`，关键字段：

| 字段 | 位置 | 是什么 |
| --- | --- | --- |
| `msg_name` / `msg_namelen` | `include/linux/socket.h:msg_name` | 对端地址（发送时是目的地，接收时是来源） |
| `msg_inq` | `include/linux/socket.h:msg_inq` | 输出用：队列里还剩多少字节 |
| `msg_iter` | `include/linux/socket.h:msg_iter` | **数据本体**：`struct iov_iter`，描述「字节从哪来、到哪去」 |
| `msg_control` | `include/linux/socket.h:msg_control` | 辅助数据（cmsg）缓冲区 |
| `msg_flags` | `include/linux/socket.h:msg_flags` | 收发方向上的标志位 |
| `msg_controllen` | `include/linux/socket.h:msg_controllen` | 辅助数据长度 |
| `msg_ubuf` | `include/linux/socket.h:msg_ubuf` | 零拷贝用的用户缓冲描述符 |

`struct iov_iter`（`include/linux/uio.h:iov_iter`）是内核表示「一段连续或多段内存」的统一抽象。
一次 `sendto` 里它一开始只描述用户态那块内存；到了 TCP/UDP 层，
同样的结构被用来描述「从用户内存往 skb 里填」。

### 9.2.3 `struct socket` 与 `struct sock`：两个不同的东西

这是新手最容易混的一处。**一个文件描述符背后有两层对象**：

`struct socket`（`include/linux/net.h:socket`）是「VFS 眼中的 socket」：

```c
// include/linux/net.h:192-204
struct socket {
	socket_state		state;

	short			type;

	unsigned long		flags;

	struct file		*file;
	struct sock		*sk;
	const struct proto_ops	*ops; /* Might change with MPTCP. */

	struct socket_wq	wq;
};
```

| 字段 | 是什么 |
| --- | --- |
| `state` | `socket_state` 枚举：连接状态 |
| `type` | `SOCK_STREAM` / `SOCK_DGRAM` / `SOCK_RAW` |
| `file` | 关联的 `struct file`（fd 的实体） |
| `sk` | 关联的 `struct sock`（协议栈实体） |
| `ops` | `struct proto_ops` 函数表，socket 层的动作入口 |

`struct sock`（`include/net/sock.h:sock`）才是协议栈的核心对象，
它同时也是「TCP 的」「UDP 的」「Unix 域套接字的」——
靠前面的 `struct sock_common`（`include/net/sock.h:sock_common`）里的
`skc_prot`（指向 `struct proto`）和 `skc_family` 区分。

> **注意**：**这棵树里 `include/linux/sock.h` 已经不存在了**，`struct sock` 搬到了
> **`include/net/sock.h:sock`**。而且 `struct sock` 自己也拆了：地址、端口、哈希、
> `skc_state`、`skc_prot` 这些「所有协议共用」的字段被抽进了 `struct sock_common`，
> `struct sock` 通过一堆 `#define sk_xxx __sk_common.skc_xxx` 的宏暴露它们。
> 所以你在 `struct sock` 的定义里**看不到 `sk_state` 这个字段**，
> 只能看到 `sock` 的那行宏。

`struct sock` 里和网络发送关系最大的几个字段：

| 字段 | 位置 | 是什么 |
| --- | --- | --- |
| `sk_wmem_alloc` | `include/net/sock.h:sk_wmem_alloc` | **发送队列已占用的字节数**（引用计数语义） |
| `sk_write_queue` | `include/net/sock.h:sk_write_queue` | **发送队列**：已经排好、等待发出的 skb 链表 |
| `sk_dst_cache` | `include/net/sock.h:sk_dst_cache` | 路由缓存：上次用的路由，避免每次重新查表 |
| `sk_sndbuf` | `include/net/sock.h:sk_sndbuf` | 发送缓冲区上限（`SO_SNDBUF`） |
| `sk_lock` | `include/net/sock.h:sk_lock` | socket 锁 |
| `sk_err` | `include/net/sock.h:sk_err` | 粘住的错误码，下次系统调用时返回给用户 |

### 9.2.4 socket 状态机：`TCP_ESTABLISHED` 这些常量在哪

socket 的状态是个小枚举，定义在 **`include/net/tcp_states.h`**：

```c
// include/net/tcp_states.h:12-28
enum {
	TCP_ESTABLISHED = 1,
	TCP_SYN_SENT,
	TCP_SYN_RECV,
	TCP_FIN_WAIT1,
	TCP_FIN_WAIT2,
	TCP_TIME_WAIT,
	TCP_CLOSE,
	TCP_CLOSE_WAIT,
	TCP_LAST_ACK,
	TCP_LISTEN,
	TCP_CLOSING,	/* Now a valid state */
	TCP_NEW_SYN_RECV,
	TCP_BOUND_INACTIVE, /* Pseudo-state for inet_diag */

	TCP_MAX_STATES	/* Leave at the end! */
};
```

**注意这个位置**：老文章几乎都写「`TCP_ESTABLISHED` 在 `include/uapi/linux/tcp.h`」。

在这棵树里，`include/uapi/linux/tcp.h` 只剩 `struct tcphdr` 了，状态枚举搬到了
内核内部的 `include/net/tcp_states.h:_LINUX_TCP_STATES_H` —— `TCP_LISTEN`、`TCP_CLOSE_WAIT` 这些也都搬了。

状态机本身是**用位图加速判断**的：同一份头文件里还有一组 `TCPF_*` 常量
（`include/net/tcp_states.h:TCP_ACTION_FIN` 的匿名枚举），
把每个状态对应成一个 `1 << TCP_xxx` 的位。

代码里于是可以写
`((1 << sk->sk_state) & ~(TCPF_ESTABLISHED | TCPF_CLOSE_WAIT))`
来判断「当前状态是不是这两个之一」（`net/ipv4/tcp.c:tcp_sendmsg_locked`），
一次位与就代替了两次比较。

### 9.2.5 分发：从 `sock_sendmsg` 到 `tcp_sendmsg`

`sock_sendmsg`（`net/socket.c:sock_sendmsg`）是给内核内部调用者用的导出符号，
它做的事情是「把 `msg_name` 复制一份到栈上，免得被下层改坏」。
真正的入口是 `__sock_sendmsg`（`net/socket.c:__sock_sendmsg`）：

```c
// net/socket.c:798-819
static inline int sock_sendmsg_nosec(struct socket *sock, struct msghdr *msg)
{
	int ret = INDIRECT_CALL_INET(READ_ONCE(sock->ops)->sendmsg, inet6_sendmsg,
				     inet_sendmsg, sock, msg,
				     msg_data_left(msg));
	if (unlikely(ret == -EIOCBQUEUED)) {
		DEBUG_NET_WARN_ON_ONCE(1);
		ret = -EIO;
	}

	if (trace_sock_send_length_enabled())
		call_trace_sock_send_length(sock->sk, ret, 0);
	return ret;
}

static int __sock_sendmsg(struct socket *sock, struct msghdr *msg)
{
	int err = security_socket_sendmsg(sock, msg,
					  msg_data_left(msg));

	return err ?: sock_sendmsg_nosec(sock, msg);
}
```

三个要点：

1. **`security_socket_sendmsg`** —— LSM（安全模块）的钩子。
   SELinux/AppArmor 在这里可以拒绝这次发送。**所有 socket 发送都会经过它**。
2. **`sock->ops->sendmsg`** —— `struct proto_ops`（`include/linux/net.h:proto_ops`）
   里的函数表。`SOCK_DGRAM`/`SOCK_STREAM` 的 IPv4 实现是 `inet_sendmsg`。
3. **`INDIRECT_CALL_INET`** —— 这是内核为了性能做的「间接调用优化」：
   编译器会为 `inet6_sendmsg` / `inet_sendmsg` 各生成一份特化副本，
   避免 C++ 风格的虚调用开销。这不是 C++，是内核手写的。

`inet_sendmsg`（`net/ipv4/af_inet.c:inet_sendmsg`）再往下一层分发到传输层：

```c
// net/ipv4/af_inet.c:857-868
int inet_sendmsg(struct socket *sock, struct msghdr *msg, size_t size)
{
	struct sock *sk = sock->sk;
	const struct proto *prot;

	if (unlikely(inet_send_prepare(sk)))
		return -EAGAIN;

	prot = READ_ONCE(sk->sk_prot);
	return INDIRECT_CALL_2(prot->sendmsg, tcp_sendmsg, udp_sendmsg,
			       sk, msg, size);
}
```

**`prot->sendmsg` 是一个函数指针**，它指向 `struct proto`（`include/net/sock.h:proto`）里的成员。
`sock` 创建时按类型填好：TCP socket 填 `tcp_sendmsg`，UDP socket 填 `udp_sendmsg`。
**这就是「TCP 的发送和 UDP 的发送从这里开始分道扬镳」的那一刀**。

## 9.3 `sk_buff`：内核里的「一个包」

### 9.3.1 它是什么：元数据 + 外挂的数据缓冲

`struct sk_buff`（`include/linux/skbuff.h:sk_buff`）是网络协议栈的核心数据结构。
最要紧的一点是：**`sk_buff` 本身不持有包数据**。
它是一份「元数据」，描述数据在哪儿、有多少、属于哪个 socket、要往哪发。

内核源码自己的注释把这张图画得很清楚：

```c
// include/linux/skbuff.h:741-777
/**
 * DOC: Basic sk_buff geometry
 *
 * struct sk_buff itself is a metadata structure and does not hold any packet
 * data. All the data is held in associated buffers.
 *
 * &sk_buff.head points to the main "head" buffer. The head buffer is divided
 * into two parts:
 *
 *  - data buffer, containing headers and sometimes payload;
 *    this is the part of the skb operated on by the common helpers
 *    such as skb_put() or skb_pull();
 *  - shared info (struct skb_shared_info) which holds an array of pointers
 *    to read-only data in the (page, offset, length) format.
 *
 * Optionally &skb_shared_info.frag_list may point to another skb.
 *
 * Basic diagram may look like this::
 *
 *                                  ---------------
 *                                 | sk_buff       |
 *                                  ---------------
 *     ,---------------------------  + head
 *    /          ,-----------------  + data
 *   /          /      ,-----------  + tail
 *  |          |      |            , + end
 *  |          |      |           |
 *  v          v      v           v
 *   -----------------------------------------------
 *  | headroom | data |  tailroom | skb_shared_info |
 *   -----------------------------------------------
 *                                 + [page frag]
 *                                 + [page frag]
 *                                 + [page frag]
 *                                 + [page frag]       ---------
 *                                 + frag_list    --> | sk_buff |
 *                                                     ---------
```

翻译一下这张图（图中 `[page frag]` 就是分片数组里的元素）：

- **`head`** —— 整个缓冲区的起点（`include/linux/skbuff.h:sk_buff`）。
- **`data`** —— 当前协议头开始的位置（`include/linux/skbuff.h:data`）。
- **`tail`** —— 有效数据的末尾（`sk_buff`）。
- **`end`** —— 缓冲区的末尾（`sk_buff`）。
- **`headroom`** = `data - head`，**`tailroom`** = `end - tail`。
- **`skb_shared_info`** —— 紧跟在 `end` 之后，是「分片数组」所在。

**头部预留（headroom）是这一节最实用的知识点**：每个协议层在把包往下传之前，
都要在包前面「挤」出自己的头。IP 层要挤 20 字节的 IP 头，
TCP 层要挤 20 字节的 TCP 头。skb 一开始就预留好了空间（`alloc_skb` 时算的），
所以每一层都不用「重新分配一个更大的缓冲区再拷一遍」——
只需要 `skb_push()` 把 `data` 指针往前挪。

`struct sk_buff` 里几个必须认识的字段：

| 字段 | 位置 | 是什么 |
| --- | --- | --- |
| `dev` | `include/linux/skbuff.h:dev` | 从哪个设备进来 / 要从哪个设备出去 |
| `len` | `include/linux/skbuff.h:sk_buff` | **总长度**（含分片） |
| `data_len` | 同上 | **分片里的数据总长** |
| `protocol` | `include/linux/skbuff.h:protocol` | 链路层协议号（网络序，`htons(ETH_P_IP)`） |
| `truesize` | `include/linux/skbuff.h:truesize` | 这个 skb 实际占用的内存（含缓冲） |
| `users` | `include/linux/skbuff.h:users` | 引用计数 |
| `cb` | 同上 | 48 字节的「每层私有」控制块 |
| `sk` | 同上 | 属于哪个 socket |

### 9.3.2 线性数据与分片：`len` 和 `data_len` 的关系

一个 skb 的数据可能放在两个地方：

1. **线性部分** —— 在 `head` 指向的那块连续内存里，从 `data` 到 `tail`。
2. **分片部分** —— 在 `struct skb_shared_info` 的 `frags[]` 数组里，
   每一项是「(page, offset, size)」三元组，指向内存页里的某一段。

于是：

```c
// include/linux/skbuff.h:2519-2527
static inline bool skb_is_nonlinear(const struct sk_buff *skb)
{
	return skb->data_len;
}

static inline unsigned int skb_headlen(const struct sk_buff *skb)
{
	return skb->len - skb->data_len;
}
```

**`skb->len` 是全量，`skb->data_len` 是分片那部分，`skb_headlen()` 是线性那部分。**
三个数满足 `len = headlen + data_len`。

> **注意**：`skb_is_nonlinear()` 这套判定逻辑本身没变，
> 但**「页」的处理方式已经全面 folio 化**。老文章里「skb 的分片就是 `struct page` 数组」
> 这句话在实现层面已经不准确了：分片数组还在（`struct skb_shared_info.frags`，
> `include/linux/skbuff.h:skb_shared_info`），但往分片里填数据的方式变了 ——
> TCP 发送侧用 `page_frag` 池（`struct page_frag`，`net/core/sock.c:page_frag` 的
> `sk_page_frag_refill`）+ `skb_copy_to_page_nocache`
> （`include/net/sock.h:skb_copy_to_page_nocache`），把用户数据**散着写进若干个页里**，
> 而不是先凑成一块连续内存再拷一次。
> 这就是为什么 TCP 发送路径上「小包合并」（coalesce）那么重要：
> 页是散着的，不合并就没法交给需要线性头的网卡。

### 9.3.3 `skb_copy`、`skb_clone`、`skb_split`：三件容易搞混的事

这三个函数长得像，做的事完全不同：

| 函数 | 位置 | 数据拷不拷 | 结构体拷不拷 | 用来干嘛 |
| --- | --- | --- | --- | --- |
| `skb_copy` | `net/core/skbuff.c:skb_alloc_rx_flag` | **全拷** | 拷 | 要改一份完全私有的副本 |
| `skb_clone` | `net/core/skbuff.c:skb_clone` | **不拷** | 只拷头 | 多个 skb 共享同一块数据 |
| `skb_split` | `net/core/skbuff.c:skb_split` | 不拷（共享） | 拆 | 把一个包切成两半 |

`skb_copy` 的实现：

```c
// net/core/skbuff.c:2183-2216
struct sk_buff *skb_copy(const struct sk_buff *skb, gfp_t gfp_mask)
{
	struct sk_buff *n;
	unsigned int size;
	int headerlen;

	if (!skb_frags_readable(skb))
		return NULL;

	if (WARN_ON_ONCE(skb_shinfo(skb)->gso_type & SKB_GSO_FRAGLIST))
		return NULL;

	headerlen = skb_headroom(skb);
	size = skb_end_offset(skb) + skb->data_len;
	n = __alloc_skb(size, gfp_mask,
			skb_alloc_rx_flag(skb), NUMA_NO_NODE);
	if (!n)
		return NULL;

	/* Set the data pointer */
	skb_reserve(n, headerlen);
	/* Set the tail pointer and length */
	skb_put(n, skb->len);

	if (unlikely(skb_copy_bits(skb, -headerlen, n->head,
				   headerlen + skb->len))) {
		DEBUG_NET_WARN_ON_ONCE(1);
		kfree_skb(n);
		return NULL;
	}

	skb_copy_header(n, skb);
	return n;
}
```

注意注释里那句：**「As by-product this function converts non-linear sk_buff to linear one」** ——
`skb_copy` 顺手把分片数据拉平成连续内存。这也是它贵的原因。

`skb_clone` 则相反，它只复制元数据和数据缓冲的引用：

```c
// net/core/skbuff.c:2103-2131
struct sk_buff *skb_clone(struct sk_buff *skb, gfp_t gfp_mask)
{
	struct sk_buff_fclones *fclones = container_of(skb,
						       struct sk_buff_fclones,
						       skb1);
	struct sk_buff *n;

	if (skb_orphan_frags(skb, gfp_mask))
		return NULL;

	if (skb->fclone == SKB_FCLONE_ORIG &&
	    refcount_read(&fclones->fclone_ref) == 1) {
		n = &fclones->skb2;
		refcount_set(&fclones->fclone_ref, 2);
		n->fclone = SKB_FCLONE_CLONE;
	} else {
		if (skb_pfmemalloc(skb))
			gfp_mask |= __GFP_MEMALLOC;

		n = kmem_cache_alloc(net_hotdata.skbuff_cache, gfp_mask);
		if (!n)
			return NULL;

		n->fclone = SKB_FCLONE_UNAVAILABLE;
	}

	return __skb_clone(n, skb);
}
EXPORT_SYMBOL(skb_clone);
```

**怎么判断「这个 skb 是不是被共享了」**：
不是靠某个布尔字段，而是**看引用计数**：

```c
// include/linux/skbuff.h:2100-2103
static inline int skb_shared(const struct sk_buff *skb)
{
	return refcount_read(&skb->users) != 1;
}
```

> **注意**：**老文章里的 `skb_shared_buf()` 函数在这棵树里不存在**。
> 全树搜不到这个名字。共享信息的落点是 `struct skb_shared_info`
> （`include/linux/skbuff.h:skb_shared_info`），共享与否的判断靠 `skb->users` 的引用计数
> （`skb_shared()`，`include/linux/skbuff.h:skb_shared`）。
> 顺带一提，`skb_shared_info` 这个名字现在只指「分片数组 + 硬件时间戳」，
> 跟「缓冲是否共享」已经没有关系了 —— 名字保留下来了，语义变了。

### 9.3.4 谁分配、谁释放

| 动作 | 谁做 | 在哪 |
| --- | --- | --- |
| 分配一个空 skb | `alloc_skb` / `netdev_alloc_skb` | `net/core/skbuff.c` |
| 分配带预留的头部 | `alloc_skb` 传入 `headroom` 参数 | `net/core/skbuff.c` |
| TCP 发送侧分配 | `tcp_stream_alloc_skb` | `net/ipv4/tcp.c`（`tcp_sendmsg_locked` 里调） |
| UDP 发送侧分配 | `ip_make_skb` | `net/ipv4/ip_output.c:ip_make_skb` |
| 释放 | `consume_skb`（丢给上层复用）/ `kfree_skb`（真释放） | `include/linux/skbuff.h` |

内存记账用的是 **`skb->truesize`**（`include/linux/skbuff.h:sk_buff`），
不是 `len` —— 因为一个 100 字节的 skb 可能占着 4KB 的页。
socket 的发送缓冲区用量统计走的是 `sk_wmem_alloc`（`include/net/sock.h:sock`），
它累加的也是 `truesize`。

## 9.4 TCP 发送：从「用户缓冲区」到「交给 IP 层」

### 9.4.1 两层壳：`tcp_sendmsg` 与 `tcp_sendmsg_locked`

`tcp_sendmsg`（`net/ipv4/tcp.c:tcp_sendmsg`）现在只是个加锁壳：

```c
// net/ipv4/tcp.c:1460-1470
int tcp_sendmsg(struct sock *sk, struct msghdr *msg, size_t size)
{
	int ret;

	lock_sock(sk);
	ret = tcp_sendmsg_locked(sk, msg, size);
	release_sock(sk);

	return ret;
}
EXPORT_SYMBOL(tcp_sendmsg);
```

**为什么拆成两个函数**？因为 TCP 发送路径上有好几处要在**已持有 socket 锁**
时再调「加锁版」内部函数（比如 `tcp_sendmsg_fastopen`）。
拆开后，`tcp_sendmsg_locked` 是导出的（`EXPORT_SYMBOL_GPL`，`net/ipv4/tcp.c:tcp_sendmsg_locked`），
MPTCP 之类的模块可以直接调它而不死锁。

> **注意**：老文章里「`tcp_sendmsg()` 是 TCP 发送的全部」已经不准确 ——
> 真正的实现搬到了 `tcp_sendmsg_locked`（`net/ipv4/tcp.c:tcp_sendmsg_locked`），
> `tcp_sendmsg` 只剩加锁和解锁。

### 9.4.2 主循环：往发送队列里塞 skb

`tcp_sendmsg_locked` 的主体是一个 `while (msg_data_left(msg))` 循环
（`net/ipv4/tcp.c:tcp_sendmsg_locked`）。每一轮做三件事：

1. **看能不能往当前这个 skb 里续写**（`net/ipv4/tcp.c:tcp_sendmsg_locked`）：
   `skb = tcp_write_queue_tail(sk)` 拿到发送队列尾部的 skb，
   如果它还没填满（`copy = size_goal - skb->len` 还大于 0），
   就直接往里塞 —— 这就是**小包合并**。
2. **不能续写就新开一个 skb**（`tcp_sendmsg_locked` 的 `new_segment:`）：
   `tcp_stream_alloc_skb` 分配一个新的 skb，`tcp_skb_entail` 挂到队列尾部。
3. **把用户数据拷进去**（`tcp_sendmsg_locked` 附近）。

拷贝这一步用的是 `skb_copy_to_page_nocache`：

```c
// net/ipv4/tcp.c:1320-1329
			copy = tcp_wmem_schedule(sk, copy);
			if (!copy)
				goto wait_for_space;

			err = skb_copy_to_page_nocache(sk, &msg->msg_iter, skb,
						       pfrag->page,
						       pfrag->offset,
						       copy);
			if (err)
				goto do_error;
```

**这里有三个设计要点**：

| 要点 | 说明 |
| --- | --- |
| `page_frag` 池 | `sk_page_frag_refill`（`net/core/sock.c:sk_page_frag_refill`）给 socket 配一批页，循环用，避免每次都去页分配器 |
| `tcp_wmem_schedule` | 按 `sk_wmem_alloc` 和 `sk_sndbuf` 决定这次能拷多少，防止撑爆发送缓冲区 |
| `nocache` | 写进去的页不进 CPU cache（马上要交给网卡），省一次缓存折腾 |

拷完之后是记账：

```c
// net/ipv4/tcp.c:1390-1392
		WRITE_ONCE(tp->write_seq, tp->write_seq + copy);
		TCP_SKB_CB(skb)->end_seq += copy;
		tcp_skb_pcount_set(skb, 0);
```

`write_seq` 是「已经交给用户态的字节数」，
它和 `snd_nxt`（已经发出去的）、`snd_una`（对端确认收到的）一起构成 TCP 的三个序号。

### 9.4.3 什么时候交棒给 IP 层

这是 TCP 发送里最关键的一个判断点。`tcp_sendmsg_locked` 的循环末尾：

```c
// net/ipv4/tcp.c:1401-1409
		if (skb->len < size_goal || (flags & MSG_OOB) || unlikely(tp->repair))
			continue;

		if (forced_push(tp)) {
			tcp_mark_push(tp, skb);
			__tcp_push_pending_frames(sk, mss_now, TCP_NAGLE_PUSH);
		} else if (skb == tcp_send_head(sk))
			tcp_push_one(sk, mss_now);
		continue;
```

读法：

- **`skb->len < size_goal`** —— 这个 skb 还没装满一个 MSS。
  不满一格就**不发**（Nagle 算法：等一等，看能不能和下一个包合并）。
- **装满了** —— 该把队首的 skb 发出去了。
- **`forced_push(tp)`** —— 强制立即发送（比如带 `MSG_MORE` 的包、
  或者延迟 ACK 相关的场景）。
- **`tcp_push_one`** —— 只发一个包（发送队列头那个）。

`tcp_push`（`net/ipv4/tcp.c:tcp_push`）最终会调 `__tcp_push_pending_frames`：

```c
// net/ipv4/tcp_output.c:3299-3312
void __tcp_push_pending_frames(struct sock *sk, unsigned int cur_mss,
			       int nonagle)
{
	/* If we are closed, the bytes will have to remain here.
	 * In time closedown will finish, we empty the write queue and
	 * all will be happy.
	 */
	if (unlikely(sk->sk_state == TCP_CLOSE))
		return;

	if (tcp_write_xmit(sk, cur_mss, nonagle, 0,
			   sk_gfp_mask(sk, GFP_ATOMIC)))
		tcp_check_probe_timer(sk);
}

```

`tcp_write_xmit`（`net/ipv4/tcp_output.c:tcp_write_xmit`）才是真正「把队列里的包推出去」的地方。
它逐个取发送队列的队首 skb，判断能不能发：

```c
// net/ipv4/tcp_output.c:3057-3083
	while ((skb = tcp_send_head(sk))) {
		unsigned int limit;
		int missing_bytes;

		if (unlikely(tp->repair) && tp->repair_queue == TCP_SEND_QUEUE) {
			/* "skb_mstamp_ns" is used as a start point for the retransmit timer */
			tp->tcp_wstamp_ns = tp->tcp_clock_cache;
			skb_set_delivery_time(skb, tp->tcp_wstamp_ns, SKB_CLOCK_MONOTONIC);
			list_move_tail(&skb->tcp_tsorted_anchor, &tp->tsorted_sent_queue);
			tcp_init_tso_segs(skb, mss_now);
			goto repair; /* Skip network transmission */
		}

		if (tcp_pacing_check(sk))
			break;

		cwnd_quota = tcp_cwnd_test(tp);
		if (!cwnd_quota) {
			if (push_one == 2)
				/* Force out a loss probe pkt. */
				cwnd_quota = 1;
			else
				break;
		}
		cwnd_quota = min(cwnd_quota, max_segs);
		missing_bytes = cwnd_quota * mss_now - skb->len;
		if (missing_bytes > 0)
```

三个门：

| 门 | 函数 | 含义 |
| --- | --- | --- |
| 发送节奏 | `tcp_pacing_check` | 是不是太快了（`sk_pacing_rate`，令牌桶） |
| 拥塞窗口 | `tcp_cwnd_test` | 在飞包数是不是超了 `cwnd` |
| 接收窗口 | `tcp_select_window` | 对端还收得下吗 |

超了就不发，把 skb 留在队列里等 ACK 推动。

### 9.4.4 交棒的最后一跳：`queue_xmit`

包从 TCP 层交给 IP 层，走的是一个函数指针：

```c
// net/ipv4/tcp_output.c:1772-1774
	err = INDIRECT_CALL_INET(icsk->icsk_af_ops->queue_xmit,
				 inet6_csk_xmit, ip_queue_xmit,
				 sk, skb, &inet->cork.fl);
```

`icsk_af_ops` 是「地址族操作表」，IPv4 的 TCP 实例在
`net/ipv4/tcp_ipv4.c:ipv4_specific` 把 `.queue_xmit = ip_queue_xmit` 填了进去。
所以 IPv4 的 TCP 包，最终是从 `ip_queue_xmit` 交出去的。

**这就是「TCP 与 UDP 的交棒点」**：

TCP 走 `tcp_write_xmit` → `__tcp_transmit_skb` → `queue_xmit` → `ip_queue_xmit`；
UDP 走 `udp_sendmsg` → `udp_send_skb` → `ip_send_skb` → `ip_local_out`。
两条路在 IP 层汇合，但 TCP 多了一层「发送队列 + 窗口 + 拥塞控制」。

### 9.4.5 小包合并与 GSO

TCP 发送有两个层次的「合并」：

| 层次 | 在哪 | 效果 |
| --- | --- | --- |
| skb 级合并 | `tcp_sendmsg_locked` 里往同一个 skb 续写 | 把多个小 `send` 塞进一个 skb |
| GSO 级合并 | `skb_shinfo(skb)->gso_segs` / `gso_size` | 把一个大 skb 在网卡侧切成多个 MSS 大小的帧 |

GSO（Generic Segmentation Offload）的意思是：**内核交给网卡一个「逻辑大包」，
网卡自己切成一堆 MSS 大小的帧**。这样 CPU 少干很多活。
GSO 的信息记在 `skb_shinfo(skb)->gso_segs`（段数）和 `gso_size`（每段多大）。

`tcp_write_xmit` 里 `max_segs = tcp_tso_segs(sk, mss_now)`
（`net/ipv4/tcp_output.c:tcp_write_xmit`）算的就是「这一轮最多能推多少个段」。
`__tcp_transmit_skb` 在填完 TCP 头后写：

```c
// net/ipv4/tcp_output.c:1761-1762
	skb_shinfo(skb)->gso_segs = tcp_skb_pcount(skb);
	skb_shinfo(skb)->gso_size = tcp_skb_mss(skb);
```

对端不支持 GSO、或者要过隧道（MTU 变小）时，GSO skb 会在
`ip_finish_output_gso`（`net/ipv4/ip_output.c:ip_finish_output_gso`）里被 `skb_gso_segment` 拆开。

### 9.4.6 拥塞控制：名字变了好几轮

「TCP 的拥塞控制在哪实现」这个问题，老文章的答案往往已经过时：

| 老文章里的说法 | 这棵树里的实际情况 |
| --- | --- |
| `tcp_cong_avoid()` 是拥塞控制入口 | **函数没了**。通用算法叫 `tcp_cong_avoid_ai`（`net/ipv4/tcp_cong.c:tcp_cong_avoid_ai`），每个算法各有自己的 `xxx_cong_avoid`（如 `cubictcp_cong_avoid`，`net/ipv4/tcp_cubic.c:cubictcp_cong_avoid`） |
| `tcp_cwnd` 直接在 `struct tcp_sock` 里 | 窗口大小由 `struct tcp_congestion_ops`（`include/net/tcp.h:tcp_congestion_ops`）提供，读取走 `tcp_snd_cwnd(tp)`（`include/net/tcp.h:tcp_sock`） |
| 默认是 Reno | 默认是 **CUBIC**（`net/ipv4/Kconfig:DEFAULT_TCP_CONG`） |

`struct tcp_congestion_ops` 就是网络版的「设备驱动表」：
每个拥塞控制算法注册一张表，内核在 `tcp_assign_congestion_control`
（`net/ipv4/tcp_cong.c:tcp_assign_congestion_control`）里把它挂到 `net->ipv4.tcp_congestion_control`。

换个拥塞控制算法不需要重编内核 —— `sysctl net.ipv4.tcp_congestion_control`
就是干这个的（`net/ipv4/sysctl_net_ipv4.c:proc_tcp_congestion_control`）。

## 9.5 UDP 与 IP 发送：把包变成「有 IP 头的报文」

UDP 的发送比 TCP 简单得多：**没有发送队列、没有窗口、没有拥塞控制、没有重传**。
一个 `sendto` 对应一个数据报。

### 9.5.1 `udp_sendmsg`：查路由、造 skb、写 UDP 头

`udp_sendmsg`（`net/ipv4/udp.c:udp_sendmsg`）的主线是：

1. **处理 cork**（`net/ipv4/udp.c:udp_sendmsg`）：如果 socket 被 cork 过（`MSG_MORE`），
   数据先攒着不发。
2. **解析目的地址**（`udp_sendmsg` 起）：`usin` 为空说明是 connected socket，
   直接用 `inet->inet_daddr` / `inet->inet_dport`。
3. **查路由**（`net/ipv4/udp.c:ip_route_output_flow` 的 `ip_route_output_flow`）：
   UDP 是无连接的，每次发送都可能要查路由表；
   connected socket 可以复用 `sk_dst_cache`。
4. **造 skb**（`udp_sendmsg`）：

```c
// net/ipv4/udp.c:1458-1467
	if (!corkreq) {
		struct inet_cork cork;

		skb = ip_make_skb(sk, fl4, ip_generic_getfrag, msg, ulen,
				  sizeof(struct udphdr), &ipc, &rt,
				  &cork, msg->msg_flags);
		err = PTR_ERR(skb);
		if (!IS_ERR_OR_NULL(skb))
			err = udp_send_skb(skb, fl4, &cork);
		goto out;
```

`ip_make_skb`（`net/ipv4/ip_output.c:ip_make_skb`）的内部是 `__ip_append_data` +
`__ip_make_skb`：先把 UDP 头（8 字节）预留出来当传输层头，
再把用户数据填进去。

5. **写 UDP 头并算校验和**（`udp_send_skb`，`net/ipv4/udp.c:udp_send_skb`）：

```c
// net/ipv4/udp.c:1126-1134
	/*
	 * Create a UDP header
	 */
	uh = udp_hdr(skb);
	uh->source = inet_sk(sk)->inet_sport;
	uh->dest = fl4->fl4_dport;
	/* Datagram length checked in udp_sendmsg. */
	udp_set_len_short(uh, len);
	uh->check = 0;
```

校验和有三条路（`net/ipv4/udp.c:udp_send_skb`）：

| 情况 | 做法 |
| --- | --- |
| `sk_no_check_tx` | 完全不算（`skb->ip_summed = CHECKSUM_NONE`） |
| `CHECKSUM_PARTIAL` | 交给网卡算（`udp4_hwcsum`，`net/ipv4/udp.c:udp4_hwcsum`） |
| 默认 | 软件算：`csum_tcpudp_magic`（含伪首部） |

**UDP 的校验和是可选的**（IPv4 下 `uh->check == 0` 表示不算），
但 TCP 的校验和是必须的 —— 这也是「UDP 更快」的原因之一。

6. **交给 IP 层**：`ip_send_skb`（`net/ipv4/ip_output.c:ip_send_skb`）→
   `ip_local_out`。

### 9.5.2 IP 层：写 IP 头 + netfilter

`ip_queue_xmit`（`net/ipv4/ip_output.c:ip_queue_xmit`）本身只有三行，
真正的工作在 `__ip_queue_xmit`（`net/ipv4/ip_output.c:__ip_queue_xmit`）：

```c
// net/ipv4/ip_output.c:506-517
	/* OK, we know where to send it, allocate and build IP header. */
	skb_push(skb, sizeof(struct iphdr) + (inet_opt ? inet_opt->opt.optlen : 0));
	skb_reset_network_header(skb);
	iph = ip_hdr(skb);
	*((__be16 *)iph) = htons((4 << 12) | (5 << 8) | (tos & 0xff));
	if (ip_dont_fragment(sk, &rt->dst) && !skb->ignore_df)
		iph->frag_off = htons(IP_DF);
	else
		iph->frag_off = 0;
	iph->ttl      = ip_select_ttl(inet, &rt->dst);
	iph->protocol = sk->sk_protocol;
	ip_copy_addrs(iph, fl4);
```

`skb_push` 就是「在前面挤出 20 字节给 IP 头」—— 靠的是预留的 headroom，
**不重新分配、不拷贝**。

IP 头写完后：

```c
	res = ip_local_out(net, sk, skb);
```

（`net/ipv4/ip_output.c:fl4`）

### 9.5.3 `ip_local_out` 与两个 netfilter 钩子

`ip_local_out`（`net/ipv4/ip_output.c:ip_local_out`）调 `__ip_local_out`（`net/ipv4/ip_output.c:__ip_local_out`），
后者是**发送路径上的第一个 netfilter 钩子**：

```c
// net/ipv4/ip_output.c:102-125
int __ip_local_out(struct net *net, struct sock *sk, struct sk_buff *skb)
{
	struct iphdr *iph = ip_hdr(skb);

	IP_INC_STATS(net, IPSTATS_MIB_OUTREQUESTS);

	iph_set_totlen(iph, skb->len);
	ip_send_check(iph);

	/* if egress device is enslaved to an L3 master device pass the
	 * skb to its handler for processing
	 */
	skb = l3mdev_ip_out(sk, skb);
	if (unlikely(!skb))
		return 0;

	skb->protocol = htons(ETH_P_IP);

	return nf_hook(NFPROTO_IPV4, NF_INET_LOCAL_OUT,
		       net, sk, skb, NULL, skb_dst_dev(skb),
		       dst_output);
}

int ip_local_out(struct net *net, struct sock *sk, struct sk_buff *skb)
```

注意 `nf_hook` 的最后一个参数是 `dst_output` —— 这是**「放行之后继续做什么」的回调**。
netfilter 的语义是：

> 如果没有任何钩子拦截，返回 1（放行），调用方接着执行 `dst_output`；
> 如果某个钩子返回了 verdict（`NF_ACCEPT` / `NF_DROP` / `NF_QUEUE` …），
> 包就在那一层被消费掉了，`okfn` **不会**被调用。

`dst_output`（`include/net/dst.h:dst_output`）是内联函数，
它走的是路由项里存的 `output` 函数指针：

```c
// include/net/dst.h:468-476
/* Output packet to network from transport.  */
static inline int dst_output(struct net *net, struct sock *sk, struct sk_buff *skb)
{
	return INDIRECT_CALL_INET(READ_ONCE(skb_dst(skb)->output),
				  ip6_output, ip_output,
				  net, sk, skb);
}

INDIRECT_CALLABLE_DECLARE(int ip6_input(struct sk_buff *));
```

IPv4 的 `dst->output` 就是 `ip_output`（`net/ipv4/ip_output.c:ip_output`）：

```c
// net/ipv4/ip_output.c:427-444
int ip_output(struct net *net, struct sock *sk, struct sk_buff *skb)
{
	struct net_device *dev, *indev = skb->dev;
	int ret_val;

	rcu_read_lock();
	dev = skb_dst_dev_rcu(skb);
	skb->dev = dev;
	skb->protocol = htons(ETH_P_IP);

	ret_val = NF_HOOK_COND(NFPROTO_IPV4, NF_INET_POST_ROUTING,
				net, sk, skb, indev, dev,
				ip_finish_output,
				!(IPCB(skb)->flags & IPSKB_REROUTED));
	rcu_read_unlock();
	return ret_val;
}
EXPORT_SYMBOL(ip_output);
```

**发送路径上一共两个 netfilter 钩子**：

| 钩子 | 位置 | 干什么 |
| --- | --- | --- |
| `NF_INET_LOCAL_OUT` | `net/ipv4/ip_output.c:output` | 包刚要离开本机 |
| `NF_INET_POST_ROUTING` | `net/ipv4/ip_output.c:ip_output` | 包已经选了路由，即将交给设备 |

`ip_output` 之后是 `ip_finish_output`（`net/ipv4/ip_output.c:ip_finish_output`），
它先跑 cgroup BPF 的 egress 钩子，然后进 `__ip_finish_output`（`net/ipv4/ip_output.c:__ip_finish_output`）：

```c
// net/ipv4/ip_output.c:307-314
	mtu = ip_skb_dst_mtu(sk, skb);
	if (skb_is_gso(skb))
		return ip_finish_output_gso(net, sk, skb, mtu);

	if (skb->len > mtu || IPCB(skb)->frag_max_size)
		return ip_fragment(net, sk, skb, mtu, ip_finish_output2);

	return ip_finish_output2(net, sk, skb);
```

三选一：**GSO 包**（交给网卡切）、**超 MTU 的包**（IP 分片）、
**普通包**（走 `ip_finish_output2`，`net/ipv4/ip_output.c:ip_finish_output2`）。

`ip_finish_output2` 最后调 `neigh_output`（`include/net/neighbour.h:neigh_output`）——
查 ARP 表、填以太头、然后 `dev_queue_xmit`。

### 9.5.4 IP 头的校验和

IP 头校验和只覆盖 IP 头本身（20 字节），不包含载荷。
计算在 `ip_send_check`（`net/ipv4/ip_output.c:ip_send_check`）：

```c
// net/ipv4/ip_output.c:95-100
void ip_send_check(struct iphdr *iph)
{
	iph->check = 0;
	iph->check = ip_fast_csum((unsigned char *)iph, iph->ihl);
}
EXPORT_SYMBOL(ip_send_check);
```

`ip_fast_csum` 是一个只做 16 位折叠累加的快速版本。
**注意它在 `__ip_local_out` 里就被调用了**（`net/ipv4/ip_output.c:output`），
也就是在 netfilter 的 `LOCAL_OUT` 钩子**之前**。

所以如果你用 iptables 改了 IP 头的某些字段（比如 TTL），
校验和就失效了 —— 内核不会重算。这也是为什么改 TTL 的规则要用
`--ttl-set` 配合内核的 checksum fixup 才能正常工作。

### 9.5.5 TCP 与 UDP 的发送路径对照

| 环节 | TCP | UDP |
| --- | --- | --- |
| 入口 | `tcp_sendmsg`（`net/ipv4/tcp.c:tcp_sendmsg`） | `udp_sendmsg`（`net/ipv4/udp.c:udp_sendmsg`） |
| 锁 | `lock_sock` / `release_sock` | 无锁快路（`net/ipv4/udp.c:release_sock`） |
| 发送队列 | `sk_write_queue`（`include/net/sock.h:sock`） | 无（cork 时才暂存） |
| 数据去向 | 拷进 `sk_write_queue` 里的 skb | 直接造一个 skb |
| 发送时机 | 由窗口/拥塞/Nagle 决定，可能延后 | 立刻发 |
| 分段 | 按 MSS 切，GSO 交给网卡 | 不切 |
| 校验和 | 必算，可硬件卸载 | 可选 |
| 可靠性 | 重传 + 拥塞控制 + 流量控制 | 无 |
| 交棒给 IP | `queue_xmit` → `ip_queue_xmit` | `ip_send_skb` → `ip_local_out` |

## 9.6 netfilter：包出发前的两道关卡

### 9.6.1 钩子点与优先级

netfilter 在 IPv4 上有五个钩子点：

| 钩子 | 什么时候 | 典型用途 |
| --- | --- | --- |
| `NF_INET_PRE_ROUTING` | 刚进栈、还没查路由 | 丢弃非法包、改包 |
| `NF_INET_LOCAL_IN` | 目标是本机 | INPUT 链 |
| `NF_INET_FORWARD` | 目标是别的机器 | FORWARD 链 |
| `NF_INET_LOCAL_OUT` | 本机发出 | OUTPUT 链 |
| `NF_INET_POST_ROUTING` | 已选路由 | 端口映射（DNAT/SNAT） |

钩子的实现是一个内联函数：

```c
// include/linux/netfilter.h:234-250
static inline int nf_hook(u_int8_t pf, unsigned int hook, struct net *net,
			  struct sock *sk, struct sk_buff *skb,
			  struct net_device *indev, struct net_device *outdev,
			  int (*okfn)(struct net *, struct sock *, struct sk_buff *))
{
	struct nf_hook_entries *hook_head = NULL;
	int ret = 1;

#ifdef CONFIG_JUMP_LABEL
	if (__builtin_constant_p(pf) &&
	    __builtin_constant_p(hook) &&
	    !static_key_false(&nf_hooks_needed[pf][hook]))
		return 1;
#endif

	rcu_read_lock();
	switch (pf) {
```

**最上面那三行是这一节最值得注意的**：内核用 **static key（跳转标签）**
做「钩子优化」。

如果某个网络命名空间里一个钩子都没注册，
`nf_hooks_needed[pf][hook]` 这个静态分支预测标志就是「关」的，
`nf_hook` 直接 `return 1` —— **一丁点额外开销都没有**。
一台没装任何防火墙的机器，netfilter 的开销几乎为零，就是靠这个。

### 9.6.2 钩子是怎么注册进来的

每个网络命名空间有一张自己的钩子表：

```c
// net/netfilter/core.c:781-805

static int __net_init netfilter_net_init(struct net *net)
{
	__netfilter_net_init(net->nf.hooks_ipv4, ARRAY_SIZE(net->nf.hooks_ipv4));
	__netfilter_net_init(net->nf.hooks_ipv6, ARRAY_SIZE(net->nf.hooks_ipv6));
#ifdef CONFIG_NETFILTER_FAMILY_ARP
	__netfilter_net_init(net->nf.hooks_arp, ARRAY_SIZE(net->nf.hooks_arp));
#endif
#ifdef CONFIG_NETFILTER_FAMILY_BRIDGE
	__netfilter_net_init(net->nf.hooks_bridge, ARRAY_SIZE(net->nf.hooks_bridge));
#endif
#ifdef CONFIG_PROC_FS
	net->nf.proc_netfilter = proc_net_mkdir(net, "netfilter",
						net->proc_net);
	if (!net->nf.proc_netfilter) {
		if (!net_eq(net, &init_net))
			pr_err("cannot create netfilter proc entry");

		return -ENOMEM;
	}
#endif
	net->nf.hook_base_seq = 1;
	net->nf.nat_hook_base_seq = 1;

	return 0;
}

```

注册走 `nf_register_net_hook`（`include/linux/netfilter.h:nf_register_net_hook`）。
**iptables 和 nftables 插进来的方式不一样**：

| 框架 | 注册点 | 代码位置 |
| --- | --- | --- |
| iptables（xtables） | `xt_hook_ops_alloc` 生成 `nf_hook_ops` 数组，再 `ipt_register_table` | `net/netfilter/x_tables.c:nf_hook_ops`、`net/ipv4/netfilter/iptable_filter.c:ipt_register_table` |
| nftables | 每个 base chain 一条 `nf_hook_ops` | `net/netfilter/nf_tables_api.c:nf_hook_ops` |

**优先级**：同一钩子点上可能有多个模块注册，靠优先级排序。
连接跟踪（conntrack）的优先级是 `NF_IP_PRI_CONNTRACK`，
nat 是 `NF_IP_PRI_NAT_SRC` / `NF_IP_PRI_NAT_DST`，
过滤表是 `NF_IP_PRI_FILTER`（`iptable_filter.c:packet_filter`）。

**优先级小的先跑**，所以 conntrack 一定在 filter 之前 ——
filter 要用连接跟踪的信息，必须等 conntrack 先记完账。

> **注意**：老文章写「iptables 的实现在 `net/ipv4/netfilter/ipt_filter.c`」——
> **文件已经改名成 `iptable_filter.c`**（`net/ipv4/netfilter/iptable_filter.c`），
> 而且表名从代码里的字面量搬到了 `xt_table` 模板结构里
> （`net/ipv4/netfilter/iptable_filter.c:packet_filter`）。
> `ip_tables.c` 还在，负责通用框架。

### 9.6.3 conntrack 在哪一步记账

连接跟踪表（`nf_conn`）要回答的问题是：
「这个五元组以前见过吗？见过的话，状态是什么？」

**发送方向的记账发生在 `NF_INET_LOCAL_OUT`**：

```c
// net/netfilter/nf_conntrack_proto.c:240-265
static const struct nf_hook_ops ipv4_conntrack_ops[] = {
	{
		.hook		= ipv4_conntrack_in,
		.pf		= NFPROTO_IPV4,
		.hooknum	= NF_INET_PRE_ROUTING,
		.priority	= NF_IP_PRI_CONNTRACK,
	},
	{
		.hook		= ipv4_conntrack_local,
		.pf		= NFPROTO_IPV4,
		.hooknum	= NF_INET_LOCAL_OUT,
		.priority	= NF_IP_PRI_CONNTRACK,
	},
	{
		.hook		= nf_confirm,
		.pf		= NFPROTO_IPV4,
		.hooknum	= NF_INET_POST_ROUTING,
		.priority	= NF_IP_PRI_CONNTRACK_CONFIRM,
	},
	{
		.hook		= nf_confirm,
		.pf		= NFPROTO_IPV4,
		.hooknum	= NF_INET_LOCAL_IN,
		.priority	= NF_IP_PRI_CONNTRACK_CONFIRM,
	},
};

```

`ipv4_conntrack_local`（`net/netfilter/nf_conntrack_proto.c:ipv4_conntrack_local`）会查表：
没见过就新建一条 `nf_conn` 并插进哈希表；
见过就更新状态（`SENT`、`ESTABLISHED`、`ASSURED` …）。

**记账点的选择很讲究**：conntrack 挂在 `LOCAL_OUT` 而不是 `POST_ROUTING`，
是因为 `LOCAL_OUT` 时包的目的地址还没被 NAT 改过 ——
**记账用的是「原始目的地址」**，这样回来的包（目的地址被改回去了）
才能匹配上同一条连接。如果挂在 `POST_ROUTING`，NAT 之后的地址就变了，
回包对不上。

`POST_ROUTING` 上挂的是 `nf_confirm`（`net/netfilter/nf_conntrack_proto.c:nf_confirm`），
负责在包真正发出去之后把连接状态确认（`ASSURED`）下来。

**这一节点到为止。** conntrack 内部怎么算超时、怎么打标签、
怎么和 NAT 联动，是另一篇文章的题目。

## 9.7 设备层：qdisc 与驱动

### 9.7.1 `dev_queue_xmit` 不是一个函数

先纠正一个几乎所有老文章都写错的地方：

**`dev_queue_xmit()` 在这棵树里是一个 `static inline` 函数**，
定义在 `include/linux/netdevice.h:sk_buff`：

```c
// include/linux/netdevice.h:3480-3486
int __dev_queue_xmit(struct sk_buff *skb, struct net_device *sb_dev);
int __dev_direct_xmit(struct sk_buff *skb, u16 queue_id);

static inline int dev_queue_xmit(struct sk_buff *skb)
{
	return __dev_queue_xmit(skb, NULL);
}
```

真正干活的是 `__dev_queue_xmit`（`net/core/dev.c:__dev_queue_xmit`）。

> **注意**：老文章说「`dev_queue_xmit()` 在 `net/core/dev.c` 里」——
> **不成立**。它在头文件里，是个薄包装。
> 而且它的**签名变了**：现在是 `__dev_queue_xmit(struct sk_buff *skb, struct net_device *sb_dev)`，
> 多了第二个参数 `sb_dev`（用于 L2 转发卸载场景）。

### 9.7.2 `__dev_queue_xmit` 做了什么

```c
// net/core/dev.c:4989-5006
int __dev_queue_xmit(struct sk_buff *skb, struct net_device *sb_dev)
{
	struct net_device *dev = skb->dev;
	struct netdev_queue *txq = NULL;
	enum skb_drop_reason reason;
	int cpu, rc = -ENOMEM;
	bool again = false;
	struct Qdisc *q;

	skb_reset_mac_header(skb);
	skb_assert_len(skb);

	if (unlikely(skb_shinfo(skb)->tx_flags &
		     (SKBTX_SCHED_TSTAMP | SKBTX_BPF)))
		__skb_tstamp_tx(skb, NULL, NULL, skb->sk, SCM_TSTAMP_SCHED);

	reason = qdisc_pkt_len_segs_init(skb);
	if (unlikely(reason)) {
```

流程：

1. `skb_reset_mac_header(skb)` —— 把 MAC 头指针复位（以太头还没填）。
2. `qdisc_pkt_len_segs_init(skb)` —— 按 GSO 段长算包长。
3. `rcu_read_lock_bh()` —— 关软中断（下面的锁不能被打断）。
4. `skb_update_prio(skb)` —— 按 skb 的优先级字段重算 qdisc 用的 `prio`。
5. **egress 分类**（`CONFIG_NET_EGRESS`）：tc egress + `nf_hook_egress`。
6. **选发送队列**：`txq = netdev_core_pick_tx(dev, skb, sb_dev)`（`net/core/dev.c:__dev_queue_xmit`），
   多队列网卡在这里按 CPU 哈希选队列。
7. **拿 qdisc**：`q = rcu_dereference_bh(txq->qdisc)`。
8. **入队**：

```c
// net/core/dev.c:5054-5060
	q = rcu_dereference_bh(txq->qdisc);

	trace_net_dev_queue(skb);
	if (q->enqueue) {
		rc = __dev_xmit_skb(skb, q, dev, txq);
		goto out;
	}
```

**「包是在哪一步被排进队列的」——答案就是这里**：`q->enqueue`。
`__dev_xmit_skb`（`net/core/dev.c:__dev_xmit_skb`）会调 `dev_qdisc_enqueue`
（`net/core/dev.c:dev_qdisc_enqueue` 的 `q->enqueue(skb, q, to_free)`）。

### 9.7.3 qdisc：网卡的「门口排队区」

qdisc（队列调度器）是包进网卡之前的那道闸门。它解决的是：
网卡只有一个（或几个）发送队列，如果 CPU 送包比网卡发包快，队列会溢出。
qdisc 负责**排队 + 整形 + 限速**。

**这棵树里的默认 qdisc 是 `pfifo_fast`**：

```c
// net/sched/sch_generic.c:37-37
const struct Qdisc_ops *default_qdisc_ops = &pfifo_fast_ops;
```

但这是可以在编译时换掉的（`net/sched/Kconfig:DEFAULT_NET_SCH`）：

```c
// net/sched/Kconfig:469-477
config DEFAULT_NET_SCH
	string
	default "pfifo_fast" if DEFAULT_PFIFO_FAST
	default "fq" if DEFAULT_FQ
	default "fq_codel" if DEFAULT_FQ_CODEL
	default "fq_pie" if DEFAULT_FQ_PIE
	default "sfq" if DEFAULT_SFQ
	default "pfifo_fast"
endif
```

运行期也能改：`qdisc_set_default`（`net/sched/sch_api.c:qdisc_set_default`），
对应 `sysctl net.core.default_qdisc`。

两个最该认识的 qdisc：

| qdisc | 位置 | 干什么 |
| --- | --- | --- |
| `fq_codel` | `net/sched/sch_fq_codel.c:fq_codel_qdisc_ops`（`.id = "fq_codel"`） | **Fair Queueing + CoDel**：按流哈希分流，每个流一个子队列，再用 CoDel 控制延迟 |
| `netem` | `net/sched/sch_netem.c:netem_qdisc_ops`（`.id = "netem"`） | 网络模拟器：加延迟、丢包、乱序、限速 |

**`netem` 是调试网络栈的利器**。比如在网卡出口挂一个 `netem`，
加上 100ms 延迟和 1% 丢包，就能立刻看出自己的应用对高延迟和丢包有多敏感：

```bash
# 在 eth0 出口加 100ms 延迟
tc qdisc add dev eth0 root netem delay 100ms
# 撤掉
tc qdisc del dev eth0 root
```

**`fq_codel` 为什么是很多发行版的默认**：它解决了 bufferbloat ——
传统 FIFO 队列在链路利用率打满时会把延迟推到几百毫秒，
`fq_codel` 通过主动丢包把队列维持在很浅的状态，从而把延迟压住。

### 9.7.4 从 qdisc 到网卡驱动

qdisc 排完队之后，调用 `sch_direct_xmit`（`net/sched/sch_generic.c:sch_direct_xmit`）
把包交给设备。如果队列空了，设备可能要求「立刻发」，
`__dev_xmit_skb` 里有这条快路径：

```c
// net/core/dev.c:4405-4425
		if (q->flags & TCQ_F_CAN_BYPASS && nolock_qdisc_is_empty(q) &&
		    qdisc_run_begin(q)) {
			/* Retest nolock_qdisc_is_empty() within the protection
			 * of q->seqlock to protect from racing with requeuing.
			 */
			if (unlikely(!nolock_qdisc_is_empty(q))) {
				rc = dev_qdisc_enqueue(skb, q, &to_free, txq);
				__qdisc_run(q);
				to_free2 = qdisc_run_end(q);

				goto free_skbs;
			}

			qdisc_bstats_cpu_update(q, skb);
			if (sch_direct_xmit(skb, q, dev, txq, NULL, true) &&
			    !nolock_qdisc_is_empty(q))
				__qdisc_run(q);

			to_free2 = qdisc_run_end(q);
			rc = NET_XMIT_SUCCESS;
			goto free_skbs;
```

`sch_direct_xmit` 最终调到 `dev_hard_start_xmit`（`net/core/dev.c:dev_hard_start_xmit`）：

```c
// net/core/dev.c:4074-4094
struct sk_buff *dev_hard_start_xmit(struct sk_buff *first, struct net_device *dev,
				    struct netdev_queue *txq, int *ret)
{
	struct sk_buff *skb = first;
	int rc = NETDEV_TX_OK;

	while (skb) {
		struct sk_buff *next = skb->next;

		skb_mark_not_on_list(skb);
		rc = xmit_one(skb, dev, txq, next != NULL);
		if (unlikely(!dev_xmit_complete(rc))) {
			skb->next = next;
			goto out;
		}

		skb = next;
		if (netif_tx_queue_stopped(txq) && skb) {
			rc = NETDEV_TX_BUSY;
			break;
		}
```

`xmit_one`（`net/core/dev.c:xmit_one`）调 `netdev_start_xmit`
（`include/linux/netdevice.h:netdev_start_xmit`），它最终落到驱动的
`dev->netdev_ops->ndo_start_xmit`（`include/linux/netdevice.h:net_device_ops`）。

**从这里开始就是「设备侧」了** —— PCIe 枚举、MMIO 映射、中断向量这些前置概念，
在 [G1 GPU 硬件与 PCIe 枚举：BAR、MMIO 与中断](../../L5-gpu-driver/learning-path/G1-GPU硬件与PCIe枚举-BAR-MMIO与中断.md)
那一篇讲得很细，这里不重复。网卡驱动做的事情无非是：

1. 把 skb 的数据写进网卡的 **TX 描述符环**（doorbell 一敲，网卡就知道有活了）；
2. 网卡 DMA 走 PCIe 把数据读走；
3. 发完之后网卡拉一根中断线，内核收到后回收这个 skb。

### 9.7.5 硬中断与软中断的分工

网络栈是内核里最典型的「中断下半部」用户：

| 阶段 | 上下文 | 能做什么 | 不能做什么 |
| --- | --- | --- | --- |
| 硬中断（网卡中断） | 关中断上下文 | 读网卡寄存器、确认中断、把包放进 ring | 不能睡眠、不能加阻塞锁 |
| NAPI poll | **软中断**（`NET_RX_SOFTIRQ`） | 批量取包、跑协议栈 | 不能睡眠 |
| `sendto` 路径 | **进程上下文** | 睡眠、分配内存、阻塞等待 | — |

**发送路径是进程上下文**（用户态 `sendto` 直接在那个进程里跑），
所以它可以睡眠、可以分配内存、可以等拥塞窗口。
**接收路径才是中断上下文**：硬中断只做「把包从网卡硬件搬到内存」，
真正的协议栈处理被推迟到软中断里批量做（`net/core/dev.c:napi_poll` 的 `napi_poll`）。

这个分工是「高吞吐 + 低延迟」的关键：
如果每收一个包就处理一次，中断开销会吃掉大部分 CPU 时间；
NAPI 的做法是「一次中断处理一批包」，用吞吐换延迟。

## 9.8 收包路径（简）：反着走一遍

收包是发送的镜像，但**入口是异步的**，所以链路更碎。

| # | 环节 | 位置 |
| --- | --- | --- |
| 1 | 网卡 DMA 把包写进 ring，敲中断 | 驱动 |
| 2 | 硬中断：确认中断、关中断、调度 NAPI | 驱动 + `napi_schedule` |
| 3 | 软中断：`napi_poll` 批量取包 | `net/core/dev.c:napi_poll` |
| 4 | 交给协议栈：`netif_receive_skb` | `net/core/dev.c:netif_receive_skb` |
| 5 | 分发：`__netif_receive_skb_core` 按 `skb->protocol` 找 `packet_type` | `net/core/dev.c:__netif_receive_skb_core` |
| 6 | IP 层：`ip_rcv` → `ip_rcv_finish` → `ip_local_deliver` | `net/ipv4/ip_input.c:ip_rcv` |
| 7 | 查表找到 socket：`tcp_v4_rcv` → `__inet_lookup_skb` | `net/ipv4/tcp_ipv4.c:tcp_v4_rcv` |
| 8 | 状态机：`tcp_v4_do_rcv` → `tcp_rcv_established` | `net/ipv4/tcp_ipv4.c:tcp_v4_do_rcv` |
| 9 | 入接收队列：`tcp_data_queue` → `__sock_queue_rcv_skb` | `net/core/sock.c:__sock_queue_rcv_skb` |
| 10 | 唤醒进程：`sock_def_readable` | `net/core/sock.c:sock_def_readable` |

第 5 步的「按协议号分发」是这样做的：每个协议注册一张 `struct packet_type`，
IPv4 的 TCP 是 `net_hotdata.tcp_protocol`（在 `net/ipv4/af_inet.c:inet_init` 通过
`inet_add_protocol` 注册，`net/ipv4/protocol.c:inet_add_protocol`）。

`__netif_receive_skb_core` 遍历 `ptype_all` 链表，
找到 `type == skb->protocol` 的那一项，调它的 `->func`：

```c
// net/core/dev.c:6439-6449
static int __netif_receive_skb_one_core(struct sk_buff *skb, bool pfmemalloc)
{
	struct net_device *orig_dev = skb->dev;
	struct packet_type *pt_prev = NULL;
	int ret;

	ret = __netif_receive_skb_core(&skb, pfmemalloc, &pt_prev);
	if (pt_prev)
		ret = INDIRECT_CALL_INET(pt_prev->func, ipv6_rcv, ip_rcv, skb,
					 skb->dev, pt_prev, orig_dev);
	return ret;
```

第 9 步 `__sock_queue_rcv_skb` 把 skb 挂进 `sk_receive_queue`，
然后第 10 步 `sock_def_readable` 唤醒阻塞在 `read()` 上的进程。

> **注意**：接收路径上**也有 netfilter 钩子**，
> 但那是另一篇文章（netfilter 详解）的内容，本章只关注发送路径。

## 9.9 观测与动手：四种办法看住这条链路

### 9.9.1 `ss`：看 socket 状态

```bash
ss -tan              # 所有 TCP 连接，数字格式
ss -tan state established
ss -tlan              # 带上本地地址
ss -ti                # 带内部信息（拥塞窗口、RTT 等）
```

| `ss -ti` 里的字段 | 意思 | 内核里的对应 |
| --- | --- | --- |
| `cubic` | 拥塞控制算法 | `net->ipv4.tcp_congestion_control` |
| `wscale` | 窗口缩放因子 | `tp->rx_opt.rcv_wscale` |
| `rto` | 重传超时 | `icsk->icsk_ack.rto` |
| `rtt` / `rttvar` | 平滑往返时间 | `tp->srtt` / `tp->rttvar` |
| `cwnd` | 拥塞窗口 | `tcp_snd_cwnd(tp)`（`include/net/tcp.h:tcp_sock`） |
| `mss` | 最大段长 | `tp->mss_cache` |
| `unacked` | 未确认的段数 | `tp->packets_out` |
| `bytes_sent` | 已发送字节 | `tp->bytes_sent` |

### 9.9.2 `/proc/net/tcp`：逐列读懂

`/proc/net/tcp` 的输出格式在 `tcp4_seq_show`（`net/ipv4/tcp_ipv4.c:tcp4_seq_show`）里：

```c
// net/ipv4/tcp_ipv4.c:2861-2872
static int tcp4_seq_show(struct seq_file *seq, void *v)
{
	struct tcp_iter_state *st;
	struct sock *sk = v;

	seq_setwidth(seq, TMPSZ - 1);
	if (v == SEQ_START_TOKEN) {
		seq_puts(seq, "  sl  local_address rem_address   st tx_queue "
			   "rx_queue tr tm->when retrnsmt   uid  timeout "
			   "inode");
		goto out;
	}
```

表头是：

```text
  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
```

逐列解释（对照 `get_tcp4_sock`，`net/ipv4/tcp_ipv4.c:get_tcp4_sock`）：

| 列 | 含义 | 说明 |
| --- | --- | --- |
| `sl` | socket 序号 | 内核遍历哈希表时的下标 |
| `local_address` | 本地地址 | **十六进制、大端**，`0100007F:1F90` = `127.0.0.1:8080` |
| `rem_address` | 对端地址 | 同上 |
| `st` | 状态 | 十六进制，**小端**：`01` = `ESTABLISHED`，`0A` = `LISTEN` |
| `tx_queue` | 未发送字节 | `tp->write_seq - tp->snd_una` |
| `rx_queue` | 未读字节 | `tp->rcv_nxt - tp->copied_seq` |
| `tr` | 重传计时器 | `0` 无、`1` 有重传、`2` keepalive、`4` TIME_WAIT |
| `tm->when` | 计时器剩余时间 | 毫秒 |
| `retrnsmt` | 当前重传次数 | `icsk->icsk_retransmits` |
| `uid` | 用户 ID | |
| `timeout` | 探测次数 | `icsk->icsk_probes_out` |
| `inode` | socket 的 inode 号 | 和 `ls -l /proc/<pid>/fd` 对得上 |

**地址的十六进制表示是最容易搞错的地方**：
`/proc/net/tcp` 里的地址是**按字节倒序**的十六进制。
`0100007F` 拆成字节是 `01 00 00 7F`，反过来读就是 `7F 00 00 01` = `127.0.0.1`。

### 9.9.3 `tcpdump`：抓一次 `sendto` 对应的报文

```bash
# 抓某个目的地址的 TCP 报文，带时间戳和包长
tcpdump -i any -nn 'tcp dst port 8080' -tttt -v

# 抓 UDP
tcpdump -i any -nn 'udp dst port 53'

# 存成 pcap 供 wireshark 分析
tcpdump -i eth0 -w /tmp/send.pcap 'host 10.0.0.5'
```

**一个常见误解**：`tcpdump` 抓到的包，和 `sendto` 的调用**不是一一对应**的。
TCP 侧会因为 Nagle、GSO、延迟 ACK 出现「一次 `sendto` 对应多个报文」
或者「多个 `sendto` 合成一个报文（offload 时）」。

**抓包位置也很讲究**：如果在网卡的出口抓，因为 GSO/TSO 卸载，
看到的可能是「一个 64KB 的大包」；在接收侧抓，才看得到真实的 MSS 大小的分段。
用 `ethtool -k eth0` 可以看网卡支持哪些卸载特性。

### 9.9.4 GDB：跟一次 `tcp_sendmsg`

```bash
gdb /work/ai/cwork/linux-v7.4-rc3/vmlinux
(gdb) target remote :1234
```

推荐的断点，按执行顺序排：

| 断点 | 位置 | 想看什么 |
| --- | --- | --- |
| `__sys_sendto` | `net/socket.c:__sys_sendto` | `len`、`addr`、`msg.msg_iter` 指向哪 |
| `inet_sendmsg` | `net/ipv4/af_inet.c:inet_sendmsg` | `sk->sk_prot->sendmsg` 指向谁（TCP 还是 UDP） |
| `tcp_sendmsg_locked` | `net/ipv4/tcp.c:tcp_sendmsg_locked` | `size`、`msg`、当前 socket 状态 |
| `tcp_write_xmit` | `net/ipv4/tcp_output.c:tcp_write_xmit` | `mss_now`、`push_one`、队列里有多少 skb |
| `ip_queue_xmit` | `net/ipv4/ip_output.c:ip_queue_xmit` | `skb->len`、`skb->protocol` |
| `__ip_local_out` | `net/ipv4/ip_output.c:__ip_local_out` | `iph->totlen`、TTL |
| `__dev_queue_xmit` | `net/core/dev.c:__dev_queue_xmit` | `skb->dev`、`txq`、qdisc 名字 |
| `xmit_one` | `net/core/dev.c:xmit_one` | 最后的 skb，`dev->name` |

几个好用的 gdb 命令：

```gdb
(gdb) p *sk                     # 整个 struct sock
(gdb) p sk->sk_write_queue      # 发送队列
(gdb) p sk->sk_wmem_alloc       # 已占用的发送缓冲
(gdb) p skb->len                # 包长
(gdb) p skb->truesize           # 实际占用
(gdb) p skb->protocol           # 协议号（网络序）
(gdb) p ((struct sock *)sk)->sk_state
```

**一个提醒**：`tcp_write_xmit` 在高频连接上会断得非常频繁。
建议加条件：

```gdb
(gdb) break tcp_write_xmit if sk->sk_state == 1
```

或者干脆用 ftrace 的 tracepoint：`trace_tcp_sendmsg_locked`
（`include/trace/events/tcp.h:tcp_sendmsg_locked`）就是专门为这件事准备的。

### 9.9.5 其它几个有用的观测点

| 工具 | 看什么 |
| --- | --- |
| `nstat -az \| grep -i ip` | IP 层计数器（`/proc/net/snmp`） |
| `ss -s` | 协议栈总览 |
| `ip -s link show eth0` | 网卡收发包数、丢包、错误 |
| `ethtool -S eth0` | 网卡驱动自己的统计（不同网卡差别很大） |
| `tc -s qdisc show dev eth0` | qdisc 队列长度、丢包数 |
| `cat /proc/net/softnet_stat` | 软中断的积压情况 |

**`/proc/net/softnet_stat` 是排查「网卡丢包」的第一站**：
如果某列的 `dropped` 或 `time_squeeze` 很大，说明软中断处理不过来，
包是在 `netif_receive_skb` 之前就被丢掉的（通常是 `netdev_max_backlog` 满了）。

## 9.10 小结

这一章的核心是五句话：

1. **一次 `sendto` 穿过七道门，但用户态的数据只被搬了一次。**
   入口 `__sys_sendto`（`net/socket.c:__sys_sendto`）只把地址搬进内核、
   把用户缓冲包装成 `iov_iter`；真正的字节拷贝发生在 TCP 的
   `skb_copy_to_page_nocache`（`net/ipv4/tcp.c:skb_copy_to_page_nocache`）
   或 UDP 的 `ip_make_skb`（`net/ipv4/ip_output.c:ip_make_skb`）里。

2. **`sk_buff` 是元数据，不是数据。** 数据在 `head`/`data`/`tail` 指的那块内存
   和分片数组里；`skb->len` 是总量，`skb->data_len` 是分片那部分。
   `skb_copy` 深拷贝、`skb_clone` 只拷头、`skb_split` 拆包（`net/core/skbuff.c:skb_copy`、
   `net/core/skbuff.c:skb_clone`、`net/core/skbuff.c:skb_split`）。

3. **TCP 和 UDP 在 `inet_sendmsg` 处分道扬镳，在 IP 层汇合。**
   TCP 走「发送队列 → 窗口/拥塞 → `tcp_write_xmit` → `queue_xmit`」，
   UDP 走「立刻造包 → `udp_send_skb` → `ip_send_skb`」。
   交棒给 IP 的那一下，TCP 是 `icsk_af_ops->queue_xmit`（`net/ipv4/tcp_output.c:__tcp_transmit_skb`），
   UDP 是 `ip_local_out`（`net/ipv4/ip_output.c:ip_local_out`）。

4. **包在两处排队：socket 的发送队列，和网卡的 qdisc。**
   真正入队在 `q->enqueue`（`net/core/dev.c:__dev_queue_xmit`），
   之后经 `sch_direct_xmit` → `dev_hard_start_xmit`（`net/core/dev.c:dev_hard_start_xmit`）
   → 驱动的 `ndo_start_xmit`。

5. **`sendto` 返回不等于数据出去了。** TCP 侧数据可能还压在发送队列里
   等窗口；UDP 侧包已经交给 IP 层甚至 qdisc，但网卡队列满时照样会丢。
   发送路径跑在进程上下文（可以睡眠），接收路径跑在硬中断 + NAPI 软中断里 ——
   这个不对称是网络栈所有设计取舍的根源。

## 9.11 v7.4 变化对照表

网上讲网络的文章绝大多数写于 4.x / 5.x / 6.x 早期。
这棵树是 **v7.4.0-rc3**，下面这些老说法**已经不成立**（或者位置全变了）：

| 老文章里的说法 | 这棵树里的实际情况 |
| --- | --- |
| `struct sock` 在 `include/linux/sock.h` | 在 **`include/net/sock.h:sock`**；`include/linux/sock.h` **不存在** |
| `struct sock` 里有 `sk_state`、`sk_daddr` 这些字段 | 它们被抽进了 **`struct sock_common`**（`include/net/sock.h:sock_common`），`struct sock` 用 `#define` 宏转出来 |
| `TCP_ESTABLISHED` 在 `include/uapi/linux/tcp.h` | 在 **`include/net/tcp_states.h:TCP_ESTABLISHED`**；uapi 头里只剩 `struct tcphdr` |
| `struct msghdr` 有 `msg_iov` / `msg_iovlen` | **没有了**；现在是 `struct iov_iter msg_iter`（`include/linux/socket.h:msghdr`） |
| `dev_queue_xmit()` 是 `net/core/dev.c` 里的函数 | 它是 **`include/linux/netdevice.h:dev_queue_xmit` 的 `static inline`**；真正干活的是 `__dev_queue_xmit`（`net/core/dev.c:__dev_queue_xmit`），签名多了 `sb_dev` 参数 |
| `ip_queue_xmit()` 直接调 `dev_queue_xmit` | 中间多了 `ip_local_out` → `nf_hook(NF_INET_LOCAL_OUT)` → `dst_output` → `ip_output` → `nf_hook(NF_INET_POST_ROUTING)` → `ip_finish_output` → `neigh_output`（`net/ipv4/ip_output.c:dst_output`、`net/ipv4/ip_output.c:ip_finish_output`、`net/ipv4/ip_output.c:neigh_output`） |
| `ip_finish_output()` 是 IP 输出的最后一步 | 它只是一层 **cgroup BPF egress** 包装；真正的发包在 `__ip_finish_output`（`net/ipv4/ip_output.c:__ip_finish_output`）→ `ip_finish_output2`（`net/ipv4/ip_output.c:ip_finish_output2`）→ `neigh_output` |
| `skb_shared_buf()` 判断缓冲是否共享 | **函数没了**，全树搜不到；现在是 `skb_shared()` 读 `skb->users` 引用计数（`include/linux/skbuff.h:skb_shared`） |
| `skb_shared_info` 存的是「共享缓冲」信息 | 它存的是**分片数组 + 硬件时间戳**（`include/linux/skbuff.h:skb_shared_info`），跟「是否共享」无关了 |
| `skb->dev` 是一个独立字段 | 它和 `dev_scratch` 挤在一个 union 里（`include/linux/skbuff.h:dev_scratch`），UDP 收包路径会借用这 8 字节 |
| `tcp_sendmsg()` 就是 TCP 发送的全部 | 拆成了加锁壳 `tcp_sendmsg`（`net/ipv4/tcp.c:tcp_sendmsg`）和真正的实现 `tcp_sendmsg_locked`（`net/ipv4/tcp.c:tcp_sendmsg_locked`） |
| `tcp_push_pending_frames()` 负责推送 | 拆成 `__tcp_push_pending_frames`（`net/ipv4/tcp_output.c:__tcp_push_pending_frames`）和 `tcp_push_one`（`net/ipv4/tcp_output.c:tcp_push_one`） |
| `tcp_cong_avoid()` 是拥塞控制入口 | **函数没了**；通用算法叫 `tcp_cong_avoid_ai`（`net/ipv4/tcp_cong.c:tcp_cong_avoid_ai`），各算法各有 `xxx_cong_avoid`（如 `cubictcp_cong_avoid`，`net/ipv4/tcp_cubic.c:cubictcp_cong_avoid`） |
| 默认拥塞控制是 Reno | 默认是 **CUBIC**（`net/ipv4/Kconfig:DEFAULT_TCP_CONG`） |
| iptables 的实现是 `net/ipv4/netfilter/ipt_filter.c` | 文件改名 **`iptable_filter.c`**；表名搬进 `xt_table` 模板（`net/ipv4/netfilter/iptable_filter.c:xt_table`） |
| conntrack 用一个 `nf_hook_ops` 注册 | 是 **`ipv4_conntrack_ops[]` 数组**（`net/netfilter/nf_conntrack_proto.c:ipv4_conntrack_ops`），`LOCAL_OUT` 上是 `ipv4_conntrack_local`（`net/netfilter/nf_conntrack_proto.c:ipv4_conntrack_local`） |
| `skb` 的分片就是 `struct page` 数组 | 分片数组还在，但**页处理已全面 folio 化**：TCP 发送侧改用 `page_frag` 池（`net/core/sock.c:page_frag`）+ `skb_copy_to_page_nocache`（`include/net/sock.h:skb_copy_to_page_nocache`） |
| `skb->cb` 是 48 字节控制块 | 仍然是（`include/linux/skbuff.h:cb`），但 `__tcp_transmit_skb` 发包前会把它 `memset` 掉（`net/ipv4/tcp_output.c:__tcp_transmit_skb`） |
| 默认 qdisc 是 `pfifo_fast` | **仍然是**（`net/sched/sch_generic.c:pfifo_fast_ops`），但可由 `CONFIG_DEFAULT_NET_SCH` 改成 `fq_codel` 等（`net/sched/Kconfig:DEFAULT_NET_SCH`） |

**读老文章的心法**：网络协议栈的**大框架**（socket → 传输层 → IP → netfilter → qdisc → 驱动）
二十年来基本没变，变的是三样东西：

**结构体的位置**（`sock.h` 搬家、
`msghdr` 换了数据描述符）、**函数名的分拆**（加锁壳和实现分开、
`tcp_push_pending_frames` 一分为二）、**页的处理方式**（folio 化）。
所以读的时候，把老文章当**路线图**用，把行号和函数名全部当**待核对项**。

## 9.12 这一章碰到过的锁

先回 [学习路线](../../L1-getting-started/linux源码学习之路.md) 看全貌。

这一章里其实已经碰到了好几把锁，只是没展开讲：

`__dev_queue_xmit` 的 `rcu_read_lock_bh()`（`net/core/dev.c:rcu_read_lock_bh`）、
qdisc 的 `qdisc_lock()`（同文件）、
TCP 的 `lock_sock`（`net/ipv4/tcp.c:tcp_sendmsg`）、
`sk_lock`（`include/net/sock.h:sock`）。
