---
description: "一条 write() 调用怎么被旁路成一条协议记录：kprobe enter/ret 两段式怎么凑齐字节数、fd 怎么走 task_struct 找到 socket、L7 协议推断的三段 tail call 怎么绕开 4096 条指令上限、数据怎么经 per-CPU perf event 与 getppid 定时冲刷送到用户态。行号锚定 deepflow v7.2.4-7。"
---

# Socket 追踪：从系统调用到环形缓冲

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 第 02 章。拆 `socket_trace.bpf.c` 的主干：系统调用钩子清单、enter/ret 两段式的参数接力、`get_socket_from_fd` 的 fd→socket 推导、`process_data` 的门卫逻辑、三段 tail call 的协议推断与 80 槽缓存、per-CPU perf event 出口与 getppid 定时冲刷。文中所有行号锚定 `/work/ai/cwork/deepflow`（`git describe` = `v7.2.4-7-gaaa3feb8c`），核对时间 2026-12-18。 | 2026-12-18 |

> 01 章画了地图：`kernel/` 里跑程序，`user/` 管装载。这一章走进主程序
> `socket_trace.bpf.c`（3846 行），跟着一次 `write()` 走完全程。
>
> 读完之后你应该能回答：
> 1. 一共挂了多少个系统调用钩子，为什么每个都是 enter/ret 成对出现？
> 2. kprobe 拿到的只有寄存器，fd 是怎么一步步变成内核 `socket *` 的？
> 3. HTTP/MySQL/Redis 十几种协议，靠一段 BPF 程序怎么认出来的？
> 4. 抓到的数据走什么通道出去，为什么还需要一个 `getppid` 的钩子？

本文行号基于 `/work/ai/cwork/deepflow`（`git describe` =
`v7.2.4-7-gaaa3feb8c`）。行号漂移了以对应符号的搜索结果为准。

## 2.1 钩子全景：一个系统调用，两个锚点

主程序挂的钩子覆盖了 socket 读写与生命周期的全家族
（钩子都在 `kernel/socket_trace.bpf.c`）：

| 系统调用 | 入口 KPROG | 返回 KRETPROG |
| --- | --- | --- |
| write | `ksys_write` / `sys_write` | `ksys_write` / `sys_write` |
| read | `ksys_read` / `sys_read` | `ksys_read` / `sys_read` |
| sendto | `__sys_sendto` / `sys_sendto` | `__sys_sendto` / `sys_sendto` |
| recvfrom | `__sys_recvfrom` / `sys_recvfrom` | `__sys_recvfrom` / `sys_recvfrom` |
| sendmsg / sendmmsg | `__sys_sendmsg` / `__sys_sendmmsg` | `__sys_sendmsg` / `__sys_sendmmsg` |
| recvmsg / recvmmsg | `__sys_recvmsg` / `__sys_recvmmsg` | `__sys_recvmsg` / `__sys_recvmmsg` |
| writev / readv | `sys_writev`、`do_writev` / `sys_readv`、`do_readv` | 各自带 ret 版 |

同一符号在两个方向各挂一次：入口宏 `kernel/include/bpf_base.h:KPROG` 把 `F`
展开成 `df_K_##F`，返回宏 `KRETPROG` 展开成 `df_KR_##F`。

生命周期类单独一组：`__close_fd`（fd 关闭，清 map）、`__sys_socket`（socket 创建，
只挂返回）、`__sys_accept4`（连接接受，只挂返回）、`__sys_connect`（主动连接，
只挂入口）。读写类钩子都成对出现的原因在下一节——**入口拿参数，出口拿结果**，
两段各拿一半。

## 2.2 enter/ret 两段式：参数接力靠一张 map

kprobe 在函数入口只能拿到**参数**（还没发生 I/O），字节数要等返回才有。
所以模式固定：入口探针把参数存进 map，返回探针取回来补上结果。
写侧的入口逻辑 `do_sys_enter_write()`：

```c
// kernel/socket_trace.bpf.c:2051-2066
static __inline int do_sys_enter_write(int fd, const char *buf)
{
	__u64 id = bpf_get_current_pid_tgid();
	struct data_args_t write_args = {};
	write_args.source_fn = SYSCALL_FUNC_WRITE;
	write_args.fd = fd;
	write_args.buf = buf;
	write_args.enter_ts = bpf_ktime_get_ns();
	__u64 conn_key = gen_conn_key_id((__u64) (id >> 32), (__u64) fd);
	struct socket_info_s *socket_info_ptr =
	    socket_info_map__lookup(&conn_key);
	write_args.tcp_seq =
	    get_tcp_write_seq(fd, &write_args.sk, socket_info_ptr);
	active_write_args_map__update(&id, &write_args);
	return 0;
}
```

键是 `bpf_get_current_pid_tgid()`（tgid<<32|pid）——同一时刻同一进程
只有一次系统调用在途，返回时用同一个键取回。返回侧只补一件事：

```c
// kernel/socket_trace.bpf.c:2111-2114
KRETPROG(ksys_write) (struct pt_regs *ctx) {
	ssize_t bytes_count = PT_REGS_RC(ctx);
	return do_sys_exit_write((void *)ctx, bytes_count);
}
```

`PT_REGS_RC` 是系统调用的返回值（写了多少字节），加上入口存的
buf 指针与时间戳，处理所需的全部材料就齐了。承载接力的是三张 hash：

```c
// kernel/socket_trace.bpf.c:149-157（节选）
BPF_HASH(active_write_args_map, __u64, struct data_args_t, MAP_MAX_ENTRIES_DEF, FEATURE_FLAG_SOCKET_TRACER)

// read() syscall's input argument.
// Key is {tgid, pid}.
BPF_HASH(active_read_args_map, __u64, struct data_args_t, MAP_MAX_ENTRIES_DEF, FEATURE_FLAG_SOCKET_TRACER)

// socket_info_map, 这是个hash表，用于记录socket信息，
// Key is {pid + fd}. value is struct socket_info_s
BPF_HASH(socket_info_map, __u64, struct socket_info_s, MAP_MAX_ENTRIES_DEF, FEATURE_FLAG_SOCKET_TRACER)
```

`socket_info_map` 的键换成 `{pid + fd}`——生命周期跨多次系统调用
（连接级信息缓存在这里，`gen_conn_key_id()` 的拼接方式见
`kernel/include/socket_trace.h:gen_conn_key_id`）。

在[系统调用字节计数](/labs/ebpf/#accounting)里，让申请写入的 8 KiB 只完成 3 KiB。再去掉入口记录，区分没有写入与无法配对。

## 2.3 从 fd 到 socket：顺着 task_struct 走一遍

kprobe 手里只有 fd 这个整数，内核态没有现成的「fd → socket」函数可调
（BPF 程序不能随便调内核函数），所以自己推：
`get_socket_from_fd()`（`kernel/include/task_struct_utils.h:get_socket_from_fd`）
沿着进程描述符表走：

```c
// kernel/include/task_struct_utils.h:196-215（节选）
static __inline void *get_socket_from_fd(int fd_num,
					 struct member_fields_offset *offset)
{
	struct task_struct *task = (struct task_struct *)bpf_get_current_task();
	void *file = NULL;
#ifdef LINUX_VER_KFUNC
	int files_off, fdt_off;
	files_off = (int)((uintptr_t)
			  __builtin_preserve_access_index
			  (&((struct task_struct *)0)->files));
	fdt_off = (int)((uintptr_t)
			__builtin_preserve_access_index
			(&((struct files_struct *)0)->fdt));
	file = get_socket_file_addr_with_check(task, fd_num, files_off, fdt_off);
#else
	file =
	    get_socket_file_addr_with_check(task, fd_num,
					    offset->task__files_offset,
					    offset->
					    struct_files_struct_fdt_offset);
#endif
```

路径是 `task_struct → files → fdt → fd 数组 → file → private_data`，
最后那个 `private_data` 就是 `struct socket *`。

两个分支对应两种内核版本策略：`LINUX_VER_KFUNC` 用 CO-RE
（`__builtin_preserve_access_index` 让 relocation 按当前内核的字段偏移解析），
老内核退回「运行期量出偏移」。

`members_offset` 那张 per-CPU map（01 章地图里的
`kernel/socket_trace.bpf.c:members_offset`）存的就是这些偏移，由用户态启动时探测填入。
**结构体偏移在内核版本间会变**，这是整个探针里最大的版本敏感点。

## 2.4 门卫：process_data 的五道检查

材料齐了先别急着读数据——`process_data()`
（`kernel/socket_trace.bpf.c:process_data`）按顺序过五道检查：

1. 参数有效性；
2. `members_offset` 就绪（`offset->ready`）；
3. `get_socket_from_fd` 拿到 socket；
4. `is_tcp_udp_data()` 判定协议族（TCP/UDP/UNIX，非 socket 的普通文件
   I/O 走另一条 I/O 事件分支）；
5. `init_conn_info()` 填连接五元组。

之后还有两个**端口维度的开关**：

```c
// kernel/socket_trace.bpf.c:1924-1934（节选）
	struct kprobe_port_bitmap *bypass = kprobe_port_bitmap__lookup(&k1);
	if (bypass) {
		if (is_set_bitmap(bypass->bitmap, conn_info->tuple.dport) ||
		    is_set_bitmap(bypass->bitmap, conn_info->tuple.num)) {
			return -1;
		}
	}

	struct kprobe_port_bitmap *allow = kprobe_port_bitmap__lookup(&k0);
	if (allow) {
		if (is_set_bitmap(allow->bitmap, conn_info->tuple.dport) ||
		    is_set_bitmap(allow->bitmap, conn_info->tuple.num)) {
			conn_info->protocol = PROTO_CUSTOM;
		}
	}
```

`kernel/socket_trace.bpf.c:kprobe_port_bitmap`（01 章提过的那张 `MAP_ARRAY`）两张各管一件事：**bypass** 按端口直接丢
（用户明确不想看的端口），**allow** 按端口直接定性 `PROTO_CUSTOM`
（用户明确认得的私有协议端口，跳过推断）。配置从用户态写进 map，
数据面零改动。

## 2.5 协议推断：三段 tail call，绕开 4096 条指令

十几种协议的识别逻辑塞不进一个 BPF 程序——Linux 5.2 之前
单程序上限 4096 条指令。代码里那幅 ASCII 图就是答案：

```c
// kernel/include/protocol_inference.h:24-34（节选）
 * Due to the limitation of 4096 eBPF instructions in Linux kernels below version 5.2,
 * the protocol inference logic can easily exceed this limit when more protocols are added.
 * To address this issue, the protocol inference logic has been split into three separate programs.
 * The updated workflow is as follows:
 *
 * [openssl Uprobe] --
 *                   |
 *                  \|/
 * [syscall Kprobe/tracepoint] --> [protocol inference 2] --> [protocol inference 3] --> [data submission] --> [data output]
 *       |                                                                                                       /|\
 *       |                                                                                                        |
 *       |----- general file I/O -----> [I/O event handling] ------------------------------------------------------
```

入口程序做第一段推断（`infer_l7_class_1`），认不出就 `bpf_tail_call`
跳进「protocol inference 2」，再认不出跳第三段，认出了走 data submission。

第一段的入口（`kernel/socket_trace.bpf.c:infer_l7_class_1`，节选）：
认不出时返回 `INFER_CONTINUE`（接力往下），认出返回 `INFER_FINISH`，
异常返回 `INFER_TERMINATE`：

```c
// kernel/socket_trace.bpf.c:823-841（节选）
infer_l7_class_1(struct ctx_info_s *ctx,
		 struct conn_info_s *conn_info,
		 enum traffic_direction direction,
		 const struct data_args_t *args,
		 size_t count, __u8 sk_type,
		 const struct process_data_extra *extra)
{
	if (conn_info == NULL) {
		return INFER_TERMINATE;
	}

	int err_code;
	struct protocol_message_t inferred_protocol =
	    infer_protocol_1(ctx, args, count, conn_info, sk_type, extra, &err_code);
	if (err_code == -1)
		return INFER_TERMINATE;
	if (inferred_protocol.protocol == PROTO_UNKNOWN &&
	    inferred_protocol.type == MSG_UNKNOWN) {
		conn_info->protocol = PROTO_UNKNOWN;
		return INFER_CONTINUE;
	}
```

跳转目的地登记在 `kernel/socket_trace.bpf.c:progs_jmp_kp_map` / `progs_jmp_tp_map` 两张
`BPF_MAP_TYPE_PROG_ARRAY` ——
kp/tp 各一套，对应 kprobe 与 tracepoint 两种挂载形态。

真正的推断从复制 32 字节样本开始（`infer_protocol_1`，
定义在 `kernel/include/protocol_inference.h:infer_protocol_1`）：
`bpf_probe_read_user` 把用户态 buf 的前 32 字节拉进内核、TLS 按端口
前置过滤（避免把 TLS 流量误判成 MQTT/DUBBO，注释原话）。

然后查**协议缓存**——同一个连接认出一次协议就记住，后续数据不再重复推断：

```c
// kernel/include/protocol_inference.h:4542-4555（节选）
	if (cache_key < PROTO_INFER_CACHE_SIZE) {
		struct proto_infer_cache_t *p;
		p = proto_infer_cache_map__lookup(&cache_key);
		if (p == NULL)
			goto infer_aborted;
		// https://stackoverflow.com/questions/70750259/bpf-verification-error-when-trying-to-extract-sni-from-tls-packet
		__u8 this_proto = p->protocols[(__u16) pid];
		switch (this_proto) {
		case PROTO_HTTP1:
			if ((inferred_message.type =
			     infer_http_message(infer_buf, count,
						conn_info)) != MSG_UNKNOWN) {
				inferred_message.protocol = PROTO_HTTP1;
				return inferred_message;
			}
			break;
```

缓存 80 槽（`PROTO_INFER_CACHE_SIZE`，`kernel/socket_trace.bpf.c:PROTO_INFER_CACHE_SIZE`），
槽位从 pid 派生。

switch 里每个 case 一个 `infer_<协议>_message()`
——HTTP1/REDIS/MQTT/AMQP/NATS/PULSAR/DUBBO/DNS/MYSQL/KAFKA……
全是「特征字节 + 结构校验」的朴素写法，`kernel/include/protocol_inference.h`
一个文件装了全部协议的识别逻辑。

## 2.6 数据出口：per-CPU perf event 与 getppid 冲刷

认出协议的数据走 `__data_submit()`，最终从 per-CPU perf event 数组
`socket_data`（`MAP_PERF_EVENT`，`kernel/socket_trace.bpf.c:socket_data`）出去。
出口处有个值得记的细节——**长度加一绕过老内核校验**：

```c
// kernel/socket_trace.bpf.c:3180-3191
	if (buf_size < sizeof(*v_buff) && buf_size > 0) {
		/*
		 * Use 'buf_size + 1' instead of 'buf_size' to circumvent
		 * (Linux 4.14.x) length checks.
		 */
		bpf_perf_event_output(ctx, &NAME(socket_data),
				      BPF_F_CURRENT_CPU, v_buff, buf_size + 1);
	} else {
		bpf_perf_event_output(ctx, &NAME(socket_data),
				      BPF_F_CURRENT_CPU, v_buff,
				      sizeof(*v_buff));
	}
```

普通 I/O 事件即时输出；但**攒在缓冲里的协议数据不能每字节一报**
（perf event 太贵），攒到一批要有人定时推一把。推的手段很有想象力：
挂一个 `getppid` 的 kprobe——这个系统调用便宜、极少失败，
一些周期任务（监控探活之类）会规律地调它，于是它被当成了**免费的心跳**：

```c
// kernel/socket_trace.bpf.c:3824-3835（节选）
#ifdef SUPPORTS_KPROBE_ONLY
#if defined(__x86_64__)
KPROG(__x64_sys_getppid) (struct pt_regs *ctx) {
#else
KPROG(__arm64_sys_getppid) (struct pt_regs *ctx) {
#endif
	return push_socket_data((void *)ctx);
}

KPROG(sys_getppid) (struct pt_regs *ctx) {
	return push_socket_data((void *)ctx);
}
#else
```

`push_socket_data()` 在每次心跳里检查缓冲的积攒时长
（`PERIODIC_PUSH_DELAY_TIME_NS`，超时统计还会记进 `trace_stats_map`），
到点就把整缓冲 `bpf_perf_event_output` 推给用户态。
x86_64/arm64 两套符号名与 01 章讲的「4.17 前后系统调用改名」是同一个兼容套路。

## 2.7 一条数据的完整旅程

把全章收成一条线（图中符号都在 `kernel/socket_trace.bpf.c`，
另注明者除外）：

```text
write(fd, buf, count)
  └─ KPROG(sys_write) ── 存参数 ──▶ active_write_args_map
        └─ ret: KRETPROG(sys_write) ── 补字节数 ──▶ process_data
              ├─ get_socket_from_fd（task_struct_utils.h）→ socket
              ├─ 端口 bypass/allow（kprobe_port_bitmap）
              ├─ infer_l7_class_1 ─ 认不出 ─ tail_call ─▶ 推断 2/3（progs_jmp_kp_map）
              │                                              └─ 协议缓存（protocol_inference.h 的 proto_infer_cache_map）
              └─ 认出 ─▶ __data_submit ─▶ perf event「socket_data」（finalize_data_output 输出）
                    └─ user/socket.c 收事件 ──▶ Rust ebpf_l7_callback（agent/src/ebpf_dispatcher.rs，见 01 章 §1.6）
```

对照这张图读源码，任何一个环节都能按符号直接跳进去。

## 2.8 下一步

- **03 章**：[语言级追踪：uprobe 与 TLS 明文](./03-语言级追踪-uprobe与TLS明文.md)
  —— OpenSSL 的 ELF 符号解析与 3.2 结构体改版检测、Go 的偏移表与
  寄存器 ABI 分界、goroutine 归因，明文怎么汇入同一条推断链。
- 在这之前可以先把 `socket_trace.bpf.c` 按 2.7 的图通读一遍——
  03 章的 uprobe 侧会反复引用这里定义的 maps 与事件结构。
