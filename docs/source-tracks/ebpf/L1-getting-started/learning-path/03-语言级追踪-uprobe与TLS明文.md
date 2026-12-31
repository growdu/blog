---
description: "加密层之下的明文怎么被旁路：uprobe 与 kprobe 的分野、OpenSSL 路线的 ELF 符号解析与 3.2 结构体改版检测、Go 路线的偏移表与寄存器 ABI 分界（1.17/1.18）、goroutine 归因，以及两条路线怎么汇入 02 章的同一条推断链。行号锚定 deepflow v7.2.4-7。"
---

# 语言级追踪：uprobe 与 TLS 明文

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 第 03 章。读 uprobe 侧的三个程序与两个用户态模块：OpenSSL 路线（ELF 符号解析、`SSL_write/SSL_read` 的 buf 即明文、3.2 结构体改版检测）与 Go 路线（`.go.buildinfo` 版本探测、运行时偏移表、寄存器/栈两代调用约定、goroutine 归因），以及两条路线怎么以不同 `DATA_SOURCE` 汇入 02 章的同一条协议推断链。文中所有行号锚定 `/work/ai/cwork/deepflow`（`git describe` = `v7.2.4-7-gaaa3feb8c`），核对时间 2026-12-18。 | 2026-12-18 |

> 02 章的链路挂在系统调用上，看到的是**加密后的字节**。
> TLS 流量要拿明文，得往上层走一步——挂进加密函数自己：
> OpenSSL 的 `SSL_write/SSL_read`，Go 的 `crypto/tls.Conn` 读写方法。
> 这就是 uprobe：**挂用户态地址**的探针。
>
> 读完之后你应该能回答：
> 1. uprobe 和 kprobe 的机制差别在哪，「找到地址」为什么是 uprobe 侧最大的工程？
> 2. OpenSSL 的明文从哪两个参数来，OpenSSL 3.2 的结构体改版怎么兼容？
> 3. Go 的方法符号不在 ELF 符号表里，DeepFlow 靠什么找到挂载点？
> 4. goroutine 的读写怎么归因到「同一条请求」？

本文行号基于 `/work/ai/cwork/deepflow`（`git describe` =
`v7.2.4-7-gaaa3feb8c`）。行号漂移了以对应符号的搜索结果为准。

## 3.1 uprobe 与 kprobe：挂地址，不挂名字

机制上的差别一句话：kprobe 挂在**内核符号**上（`KPROG(sys_write)` 的
section 名就是挂载点），uprobe 挂在**用户态进程的一个绝对地址**上。

地址要探针自己找：用户态逐进程解析 ELF、算出函数入口、再把探针注册上去
（`user/tracer.c:exec_attach_uprobe` 最终落到
`user/probe.c:program__attach_uprobe`）。

代价与收益都从这里来：地址是按**进程**挂的（pid + 二进制路径 + 偏移），
所以每个目标进程都要单独解析一遍；但 buf 参数是**函数级**的——
`SSL_write` 的第二个参数就是加密前的明文，协议推断不用再猜。

## 3.2 OpenSSL 路线：符号在 ELF 里

OpenSSL 是动态库，`SSL_write/SSL_read` 是导出符号——用 libelf 遍历
符号表就能拿到地址。挂载清单在 `user/ssl_tracer.c:symbols` 起，
每对函数登记 enter/ret 两个探针：

```c
// user/ssl_tracer.c:32-44（节选）
static struct symbol symbols[] = {
	{
		.type = OPENSSL_UPROBE,
		.symbol = "SSL_write",
		.probe_func = UPROBE_FUNC_NAME(openssl_write_enter),
		.is_probe_ret = false,
	},
	{
		.type = OPENSSL_UPROBE,
		.symbol = "SSL_write",
		.probe_func = UPROBE_FUNC_NAME(openssl_write_exit),
		.is_probe_ret = true,
	},
```

地址解析在 `user/symbol.c`：`find_sym()` 回调比对符号名，
遍历走 `bcc_elf_foreach_sym()`；非 PIE 的 `ET_EXEC`
还要按 program header 把虚拟地址换算成文件偏移。

## 3.3 明文从哪来：buf 就是参数

`SSL_write(SSL *ssl, const void *buf, int num)` 的三个参数，
在入口探针里就是三个寄存器
（`kernel/openssl.bpf.c:openssl_write_enter`）：

```c
// kernel/openssl.bpf.c:130-144
UPROG(openssl_write_enter) (struct pt_regs *ctx)
{
	void *ssl = (void *)PT_REGS_PARM1(ctx);
	int fd = get_fd_from_openssl_ssl(ssl);
	__u64 id = bpf_get_current_pid_tgid();
	struct ssl_ctx_struct ssl_ctx = {
		.fd = fd,
		.buf = (void *)PT_REGS_PARM2(ctx),
		.num = (int)PT_REGS_PARM3(ctx),
		.tcp_seq = get_tcp_write_seq(fd, NULL, NULL),
	};
	ssl_ctx_map__update(&id, &ssl_ctx);
	return 0;
}
```

`buf` 指向的就是**加密前**的明文。返回探针拿到实际写出的字节数，
组装成 `data_args_t` 交给 `process_data()`——注意
`extra.source = DATA_SOURCE_OPENSSL_UPROBE`：uprobe 抓的明文
汇入的正是 02 章拆过的那条推断链，协议识别照常工作：

```c
// kernel/openssl.bpf.c:167-178（节选）
	struct process_data_extra extra = {
		.vecs = false,
		.source = DATA_SOURCE_OPENSSL_UPROBE,
		.is_go_process = false,
	};

	ssl_ctx_map__delete(&id);
	active_write_args_map__update(&id, &write_args);
	if (!process_data((struct pt_regs *)ctx, id, T_EGRESS, &write_args,
			  size, &extra)) {
#if !defined(LINUX_VER_KFUNC) && !defined(LINUX_VER_5_2_PLUS)
		bpf_tail_call(ctx, &NAME(progs_jmp_kp_map),
			      PROG_DATA_SUBMIT_KP_IDX);
```

数据来源是个显式枚举（`kernel/include/common.h:process_data_extra_source`）：
`DATA_SOURCE_SYSCALL` / `GO_TLS_UPROBE` / `GO_HTTP2_UPROBE` /
`OPENSSL_UPROBE` / `GO_HTTP2_DATAFRAME_UPROBE`。

同一条数据链，来源打标，用户态据此区分「这次抓的是密文管道还是明文内容」。

## 3.4 OpenSSL 3.2 的暗礁：结构体改版

`get_fd_from_openssl_ssl()`（`kernel/openssl.bpf.c:get_fd_from_openssl_ssl`）要从 `SSL *`
里挖出 fd——路径是 `ssl → rbio → bio → fd`，而 `rbio` 的偏移
**OpenSSL 3.2 前后不一样**。函数头那段注释把检测逻辑写得非常清楚：

```c
// kernel/openssl.bpf.c:47-60（节选）
	 * Explanation for distinguishing OpenSSL 'SSL' structure versions:
	 *
	 * 1. Before OpenSSL 3.2:
	 *    - The SSL object is of type 'struct ssl_st', with the first 4 bytes
	 *      representing the protocol version.
	 *    - The version value is typically >= 0x0300 (e.g., TLS1.0 = 0x0301).
	 *    - The 'rbio' member is located at offset 0x10.
	 *
	 * 2. OpenSSL 3.2 and later:
	 *    - The SSL object is actually 'struct ssl_connection_st', where the first
	 *      4 bytes represent a type identifier.
```

判别式：读 `SSL *` 的头 4 个字节，`>= 0x0300` 是老结构（协议版本号
驻留头部，`rbio` 在 `0x10`）；`<= 2` 是 3.2 的新结构
（`ssl_connection_st`，头 4 字节是类型标识，`rbio` 在 `0x48/0x50`）。
**用数据自身的值域区分结构体版本**——这个技巧在所有「 opaque 结构体
偏移探测」场景里都值得抄。

## 3.5 Go 路线：没有符号，只有偏移

Go 的方法不走 ELF 导出符号表，`crypto/tls.(*Conn).Write` 的地址
没法用 3.2 的办法拿。DeepFlow 的做法分三步。

**第一步，认出版本是哪个 Go**：读 ELF 的 `.go.buildinfo` 段，
偏移 `0x21` 处直接 `sscanf("go%d.%d")`
（`user/go_tracer.c:fetch_go_elf_version`，节选）：

```c
// user/go_tracer.c:415-424（节选）
	char *buf;
	int num;
	static const int go_version_offset = 0x21;
	if (data->d_size > go_version_offset) {
		buf = info + go_version_offset;
		num = sscanf(buf, "go%d.%d", &go_ver->major, &go_ver->minor);
		go_ver->revision = 0;
		if (num == 2) {
			res = true;
			goto exit;
		}
	}
```

**第二步，按版本查偏移表**：Go 结构体的字段偏移随版本漂移，
`user/go_tracer.c:offsets` 起一张表列出每个目标字段的默认偏移与版本修正
——`runtime.g` 的 `goid` 默认在 `152`，`crypto/tls.Conn` 的
`conn` 字段各版本各有其值（表按 Go 版本逐行给出）。

**第三步，挂上去之后靠偏移读参数**。Go 的调用约定还分两代——
`is_register_based_call()`（`kernel/uprobe_base.bpf.c:is_register_based_call`）
以版本为界：x86_64 上 **Go 1.17** 起（arm64 上 1.18 起）参数走寄存器，
老版本走栈。

入口探针两个分支都写了
（`kernel/go_tls.bpf.c:go_tls_write_enter`，节选）：

```c
// kernel/go_tls.bpf.c:71-100（节选）
UPROG(go_tls_write_enter) (struct pt_regs *ctx)
{
	DEFINE_DBG_DATA(dbg_data);
	submit_debug(1, 0, 0);
	struct tls_conn c = {};
	struct tls_conn_key key = {};
	__u64 id = bpf_get_current_pid_tgid();
	pid_t pid = id >> 32;

	struct ebpf_proc_info *info = bpf_map_lookup_elem(&proc_info_map, &pid);
	if (!info) {
		submit_debug(1, 1, 0);
		return 0;
	}

	c.sp = (void *)PT_REGS_SP(ctx);

	if (is_register_based_call(info)) {
		c.fd = get_fd_from_tcp_or_tls_conn_interface((void *)
							     PT_GO_REGS_PARM1
							     (ctx), info);
		c.buffer = (char *)PT_GO_REGS_PARM2(ctx);
	} else {
		void *conn;
		bpf_probe_read_user(&conn, sizeof(conn), (void *)(c.sp + 8));
		c.fd = get_fd_from_tcp_or_tls_conn_interface(conn, info);
		bpf_probe_read_user(&c.buffer, sizeof(c.buffer),
				    (void *)(c.sp + 16));
	}
```

寄存器宏在 `kernel/include/bpf_base.h:PT_GO_REGS_PARM1`：
`PT_GO_REGS_PARM1(x)` x86_64 是 `rax`、arm64 是 `regs[0]`——
Go 自己的寄存器分配，与 C ABI 的 `rdi/rsi` **不是**一回事。
`c.buffer` 指向的同样是加密前明文（`tls.Conn.Write` 的入参）。

## 3.6 goroutine 归因：请求是协程的，线程不是

Go 把 goroutine 调度到任意线程上，`pid_tgid`（线程）不等于请求的归属者。

`get_current_goroutine()`（`kernel/uprobe_base.bpf.c:get_current_goroutine`）从
`goroutines_map`（线程 → goid，由运行时事件维护）拿当前协程号，
读写事件以 `{tgid, goid}` 为键关联起来
（`kernel/go_tls.bpf.c:tls_conn_map` 就是这个键形）。

归因还有一层修正：一次请求可能跨多个协程接力，直接记「当前协程」会断链。

`get_rw_goid()`（`kernel/uprobe_base.bpf.c:get_rw_goid` 起）的注释把规则
讲得很直白——找一个**能代表这次请求**的祖先协程：条件一是它近期
有过 socket 读写，条件二是它的所有祖先都不满足条件一；
找不到就把自己登记为代表。

HTTP/2 那条线（`kernel/go_http2.bpf.c:go_http2ClientConn_writeHeader` 等
ClientConn/ServerConn 的 Header 读写四个 uprobe）就依赖这套协程归因把 header 与数据帧连起来。

## 3.7 两条路线，一条链

收成一张对照表：

| | OpenSSL 路线 | Go 路线 |
| --- | --- | --- |
| 挂载点来源 | ELF 导出符号（`bcc_elf_foreach_sym`） | `.go.buildinfo` 版本 + 偏移表 |
| 明文位置 | `SSL_write` 的 `buf` 参数 | `tls.Conn.Write` 的 `buf` 参数 |
| 参数怎么读 | C ABI：`PT_REGS_PARM1-3` | 两代调用约定：寄存器（1.17+）或栈偏移 |
| 归因键 | `{pid_tgid}`（线程） | `{tgid, goid}`（协程） |
| 汇入点 | 同一条 `process_data()` 链，`DATA_SOURCE` 打标 | 同左 |

两条路线的明文最终都变成 `data_args_t`，走进 02 章拆过的
`process_data()`——协议推断、端口开关、perf event 出口全部复用。
**uprobe 只解决「拿到明文」，「看懂明文」仍然走同一条路**，
这是这棵树分层最清楚的地方。

## 3.8 下一步

- **04 章**：[持续采样：火焰图数据从哪来](./04-持续采样-火焰图数据从哪来.md)
  —— perf_event 周期采样、栈哈希成 id 留在内核、A/B 双缓冲与
  DWARF 尾调用，火焰图数据的完整来路。
- 读 03 章前可以先对照一个自己的 Go 进程试挂一遍：
  `go_tracer.c` 的偏移表是否覆盖你的 Go 版本，决定了这条路通不通。
