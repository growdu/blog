---
description: "SPDK 的应用层就是 app/ 目录里的一堆小程序，控制面则是一套跑在 Unix domain socket 上的 JSON-RPC 2.0。这篇讲一次 RPC 请求怎么走完全程、方法怎么注册、状态机怎么管，以及 27.01 里 schema 驱动的那套新变化。行号基于 27.01.0-pre。"
---

# 应用层与 JSON-RPC 控制面

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：app/ 目录里有哪些应用、JSON-RPC 控制面长什么样、一次请求的完整链路、SPDK_RPC_REGISTER 与状态机、allowlist，以及 27.01 的 schema 驱动 RPC。 | 2026-12-07 |

> 这是「SPDK 源码内核」合集 L6 系列的起步文。
>
> 上一篇（[socket 抽象层：SPDK 的网络出口](../../L5-network/learning-path/09-socket抽象层与网络出口.md)）
> 讲的是**数据面**的网络出口。
> 这一篇讲**控制面** —— 你怎么让一个跑着的 SPDK 进程听你的话。
>
> 读完之后你应该能回答：
> 1. `app/` 目录里都是些什么程序？
> 2. SPDK 的 RPC 服务器跑在什么上面？为什么它不用第 09 章那套 socket 抽象层？
> 3. 一个 JSON-RPC 请求从 socket 到业务函数，中间经过哪几个函数？
> 4. `SPDK_RPC_STARTUP` 和 `SPDK_RPC_RUNTIME` 两个状态是什么意思？
> 5. 27.01 的 RPC 为什么突然多了一个 `schema/schema.yaml`？

本文所有行号基于 `/work/ai/cwork/spdk`（`VERSION` = `27.01.0-pre`，
commit `5e718baec`）。

## 11.1 `app/` 目录：一堆互不相干的小程序

先纠正一个常见的印象：**SPDK 不是「一个程序加一堆插件」**。

`app/` 底下是 **13 个目录，其中 12 个是各自独立、各自有 `main()` 的可执行文件**
（外加一个 fio 的 plugin）：

| 程序 | 干什么 |
| --- | --- |
| `nvmf_tgt` | **NVMe-oF 目标端** —— 把本地盘变成一个网络服务 |
| `iscsi_tgt` | iSCSI 目标端 |
| `spdk_tgt` | 传统的 SCSI target（vhost-scsi 那套） |
| `spdk_dd` | 裸盘的 `dd`：拷盘、刷盘、坏块测试 |
| `spdk_lspci` | 列出 PCI 设备（SPDK 视角的 `lspci`） |
| `spdk_nvme_discover` | NVMe-oF 发现客户端 |
| `spdk_nvme_identify` | 读 NVMe Identify 空间 |
| `spdk_nvme_perf` | NVMe 性能测试 |
| `spdk_top` | 基于 ncurses 的实时监控面板 |
| `vhost` | vhost-user 后端 |
| `trace` | 抓 trace |
| `trace_record` | 把 trace 文件转成可读格式 |
| `fio/` | **fio 的 plugin 模式** —— 让 fio 直接跑在 SPDK 上 |

**每个程序都是同一套骨架**：

```c
	spdk_app_opts_init(&opts, sizeof(opts));
	rc = spdk_app_parse_args(argc, argv, &opts, "", g_cmdline_opts, parse_args, usage);
	rc = spdk_app_start(&opts, dd_run, NULL);
	spdk_app_fini();
```

这四行在 [第 02 章](../../L1-getting-started/learning-path/02-初始化全流程.md) 那一节已经拆过一遍了。
这里补一句 `app/spdk_dd/spdk_dd.c` 里的细节：
`main()`（`app/spdk_dd/spdk_dd.c:main`）里依次是 `spdk_app_opts_init()`（`app/spdk_dd/spdk_dd.c:spdk_app_opts_init`）、
`spdk_app_parse_args()`（`app/spdk_dd/spdk_dd.c:spdk_app_parse_args`）、`spdk_app_start()`（`app/spdk_dd/spdk_dd.c:spdk_app_start`）。
`spdk_dd` 的命令行参数表 `g_cmdline_opts` 是自己写的，
通过 `spdk_app_parse_args()` 的第 4 个参数传进去。

还有两行值得看：

```c
	opts.name = "spdk_dd";
	opts.reactor_mask = "0x1";
```

（`app/spdk_dd/spdk_dd.c:main`）——
**`reactor_mask` 直接写死在代码里**，这个程序只用一个核。
还有 `opts.rpc_addr = NULL;`——
**`spdk_dd` 干脆不要 RPC 服务器**。
它是个一次性的拷贝工具，不需要控制面。

> **为什么 `fio` 在 `app/` 下面？**
> 因为 `fio` 的 plugin 模式**不是一个能独立运行的程序** ——
> 它是一个被 fio 加载的 `.so`（`app/fio/bdev/fio_plugin.c`）。
> SPDK 把它放在 `app/` 里，是因为从用户的角度看，
> 「用 fio 压测 SPDK」就是一个应用。
> 但从构建的角度看，它是个库。
> **「`app/` 目录 = 可执行文件」这个规律，在 fio 这里破了个例。**

## 11.2 控制面：Unix domain socket 上的 JSON-RPC 2.0

SPDK 的控制面是 **JSON-RPC 2.0**，默认监听一个 **Unix domain socket**：

```c
#define SPDK_DEFAULT_RPC_ADDR "/var/tmp/spdk.sock"
```

（`include/spdk/init.h:SPDK_DEFAULT_RPC_ADDR`）

命令行可以改：

```
 -r, --rpc-socket <path>   RPC listen address (default /var/tmp/spdk.sock)
     --no-rpc-server       skip RPC server initialization. This option ignores '--rpc-socket' value.
```

（`lib/event/app.c:usage`）

为什么是 Unix socket 而不是 TCP？

1. **不用配端口号** —— 不会跟别的服务撞端口。
2. **靠文件权限做访问控制** —— socket 文件的属主和权限就是准入门槛。
3. **同机最常见的用法** —— 管理脚本和目标端跑在同一台机器上。

TCP 也支持（`spdk_jsonrpc_client_tcp.c` 那套），但默认走 Unix socket。

### 11.2.1 顺手看一眼锁文件机制

Unix socket 路径有个老问题：**上次进程被 `kill -9` 了，socket 文件还留在那儿**，
下次启动就 `bind` 不上去。

SPDK 的解法是加一个 `.lock` 文件（`lib/rpc/rpc.c:spdk_rpc_server_listen`）：

```c
	rc = snprintf(server->lock_path, sizeof(server->lock_path), "%s.lock",
		      server->listen_addr_unix.sun_path);
	...
	server->lock_fd = open(server->lock_path, O_RDWR | O_CREAT, 0600);
	...
	rc = flock(server->lock_fd, LOCK_EX | LOCK_NB);
	if (rc != 0) {
		SPDK_ERRLOG("RPC Unix domain socket path %s in use. Specify another.\n",
			    server->listen_addr_unix.sun_path);
		goto ret;
	}

	/*
	 * Since we acquired the lock, it is safe to delete the Unix socket file
	 * if it still exists from a previous process.
	 */
	unlink(server->listen_addr_unix.sun_path);
```

**`flock` 是内核级的进程锁** —— 进程一死，锁自动释放。
所以「socket 文件还在」不再等于「有人在用」。
拿到锁之后，SPDK 才敢 `unlink()` 掉那个可能存在的旧 socket 文件。

> 这是个很小但很典型的细节：
> **凡是「用文件存在性表示资源占用」的设计，都要配一个内核级的锁。**
> 否则第一次异常退出之后，服务就再也起不来了。

## 11.3 RPC 服务器不走 socket 抽象层

[第 09 章](../../L5-network/learning-path/09-socket抽象层与网络出口.md) 讲的 `spdk_sock` 抽象层，
看起来正好适合干「监听一个 socket、收连接、收数据」这活。

**但 RPC 服务器没用它。**

`lib/jsonrpc/jsonrpc_server_tcp.c:spdk_jsonrpc_server_listen`：

```c
// lib/jsonrpc/jsonrpc_server_tcp.c:10-65
struct spdk_jsonrpc_server *
spdk_jsonrpc_server_listen(int domain, int protocol,
			   struct sockaddr *listen_addr, socklen_t addrlen,
			   spdk_jsonrpc_handle_request_fn handle_request)
{
	struct spdk_jsonrpc_server *server;
	int rc, val, i;

	server = calloc(1, sizeof(struct spdk_jsonrpc_server));
	if (server == NULL) {
		return NULL;
	}

	TAILQ_INIT(&server->free_conns);
	TAILQ_INIT(&server->conns);

	for (i = 0; i < SPDK_JSONRPC_MAX_CONNS; i++) {
		TAILQ_INSERT_TAIL(&server->free_conns, &server->conns_array[i], link);
	}

	server->handle_request = handle_request;

	server->sockfd = socket(domain, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, protocol);
	if (server->sockfd < 0) {
		SPDK_ERRLOG("socket() failed\n");
		free(server);
		return NULL;
	}

	val = 1;
	rc = setsockopt(server->sockfd, SOL_SOCKET, SO_REUSEADDR, &val, sizeof(val));
	if (rc != 0) {
		SPDK_ERRLOG("could not set SO_REUSEADDR sock option: %s\n", spdk_strerror(errno));
		close(server->sockfd);
		free(server);
		return NULL;
	}

	rc = bind(server->sockfd, listen_addr, addrlen);
	if (rc != 0) {
		SPDK_ERRLOG("could not bind JSON-RPC server: %s\n", spdk_strerror(errno));
		close(server->sockfd);
		free(server);
		return NULL;
	}

	rc = listen(server->sockfd, 512);
	if (rc != 0) {
		SPDK_ERRLOG("listen() failed, errno = %d\n", errno);
		close(server->sockfd);
		free(server);
		return NULL;
	}

	return server;
}
```

**是裸的 `socket()` / `bind()` / `listen()` / `accept()`。**
整个 `lib/jsonrpc/` 目录里没有一处 `spdk_sock`。

为什么？

1. **时序问题**。RPC 服务器在**所有子系统之前**起来
   （[第 02 章](../../L1-getting-started/learning-path/02-初始化全流程.md) 讲的十四步里，
   RPC 是第 14 步 bootstrap 时第一件干的事）。
   那会儿 `sock` 子系统还没初始化，
   `spdk_sock_group_create()` 这类调用根本不能用。
2. **控制面不能有「实现可替换」这种花活**。
   数据面要支持 posix / uring / xlio 三种实现，
   因为要压性能；
   控制面只要一个稳的、能被 `flock` 管住的本地 socket。
3. **控制面必须是「SPDK 起来之前就能连上」的** ——
   出问题的时候，你要能连上去查状态。

> **这是一条很好的分界线**：
>
> | | 数据面 | 控制面 |
> | --- | --- | --- |
> | 用什么 | `spdk_sock` 抽象层 | 裸 POSIX socket |
> | 谁能替换实现 | posix / uring / xlio | 换不了 |
> | 什么时候起来 | 各子系统初始化时 | **第一个** |
> | 出问题时的价值 | 性能 | **可诊断性** |
>
> **数据面负责快，控制面负责能修。**

## 11.4 一次请求的完整链路

从客户端发出到业务函数返回，中间是一条固定的路：

```
客户端（scripts/rpc.py）
   │  JSON over Unix domain socket
   ▼
jsonrpc_server_conn_recv()
   │
   ▼
jsonrpc_parse_request()
   │  spdk_json_parse() 解析出完整的 JSON 值
   ▼
parse_single_request()
   │  拆出 method / params / id
   ▼
jsonrpc_server_handle_request()
   │
   ▼
jsonrpc_handler()
   │  查方法表、判状态
   ▼
rpc_bdev_get_bdevs()
   │  业务逻辑
   ▼
spdk_jsonrpc_begin_result() / spdk_jsonrpc_end_result()
   │
   ▼
jsonrpc_server_send_response() → 客户端
```

### 11.4.1 第一站：解析

`jsonrpc_parse_request()`（`lib/jsonrpc/jsonrpc_server.c:jsonrpc_parse_request`）：

```c
// lib/jsonrpc/jsonrpc_server.c:519-599
int
jsonrpc_parse_request(struct spdk_jsonrpc_server_conn *conn, const void *json, size_t size)
{
	struct spdk_jsonrpc_request *request;
	ssize_t rc;
	size_t len;
	void *end = NULL;

	/* Check to see if we have received a full JSON value. It is safe to cast away const
	 * as we don't decode in place. */
	rc = spdk_json_parse((void *)json, size, NULL, 0, &end, 0);
	if (rc == SPDK_JSON_PARSE_INCOMPLETE) {
		return 0;
	}

	request = jsonrpc_alloc_request(conn);
	if (request == NULL) {
		SPDK_DEBUGLOG(rpc, "Out of memory allocating request\n");
		return -1;
	}

	len = end - json;
	request->recv_buffer = malloc(len + 1);
	if (request->recv_buffer == NULL) {
		SPDK_ERRLOG("Failed to allocate buffer to copy request (%zu bytes)\n", len + 1);
		jsonrpc_free_request(request);
		return -1;
	}

	memcpy(request->recv_buffer, json, len);
	request->recv_buffer[len] = '\0';

	jsonrpc_log(request->recv_buffer, "request: ");

	if (rc > 0 && rc <= SPDK_JSONRPC_MAX_VALUES) {
		request->values_cnt = rc;
		request->values = malloc(request->values_cnt * sizeof(request->values[0]));
		if (request->values == NULL) {
			SPDK_ERRLOG("Failed to allocate buffer for JSON values (%zu bytes)\n",
				    request->values_cnt * sizeof(request->values[0]));
			jsonrpc_free_request(request);
			return -1;
		}
	}

	if (rc <= 0 || rc > SPDK_JSONRPC_MAX_VALUES) {
		SPDK_DEBUGLOG(rpc, "JSON parse error\n");
		jsonrpc_server_handle_error(request, SPDK_JSONRPC_ERROR_PARSE_ERROR);

		/*
		 * Can't recover from parse error (no guaranteed resync point in streaming JSON).
		 * Return an error to indicate that the connection should be closed.
		 */
		return -1;
	}

	/* Decode a second time now that there is a full JSON value available. */
	rc = spdk_json_parse(request->recv_buffer, size, request->values, request->values_cnt, &end,
			     SPDK_JSON_PARSE_FLAG_DECODE_IN_PLACE);
	if (rc < 0 || rc > SPDK_JSONRPC_MAX_VALUES) {
		SPDK_DEBUGLOG(rpc, "JSON parse error on second pass\n");
		jsonrpc_server_handle_error(request, SPDK_JSONRPC_ERROR_PARSE_ERROR);
		return -1;
	}

	assert(end != NULL);

	if (request->values[0].type == SPDK_JSON_VAL_OBJECT_BEGIN) {
		parse_single_request(request, request->values);
	} else if (request->values[0].type == SPDK_JSON_VAL_ARRAY_BEGIN) {
		/* Batch request - handle according to JSON-RPC 2.0 spec */
		if (jsonrpc_process_batch_array(request) != 0) {
			return -1;
		}
	} else {
		SPDK_DEBUGLOG(rpc, "top-level JSON value was not array or object\n");
		jsonrpc_server_handle_error(request, SPDK_JSONRPC_ERROR_INVALID_REQUEST);
	}

	return len;
}
```

**注意它解析了两次。**

第一次 `spdk_json_parse()` 不带 `SPDK_JSON_PARSE_FLAG_DECODE_IN_PLACE`，
只用来判断「收全了没有」：

```c
	rc = spdk_json_parse((void *)json, size, NULL, 0, &end, 0);
	if (rc == SPDK_JSON_PARSE_INCOMPLETE) {
		return 0;
	}
```

流式协议下，一个 JSON 请求可能分多次 `recv()` 才到齐。
**没到齐就返回 0，等下一轮。**

到了齐之后，把数据拷进 `request->recv_buffer`（这是**唯一一份副本**，
之后所有解析都基于它），然后第二次带
`SPDK_JSON_PARSE_FLAG_DECODE_IN_PLACE` 解析 —— 原地解码，
省掉一次内存拷贝。

**JSON-RPC 2.0 的 batch（数组）也支持**：

```c
	if (request->values[0].type == SPDK_JSON_VAL_OBJECT_BEGIN) {
		parse_single_request(request, request->values);
	} else if (request->values[0].type == SPDK_JSON_VAL_ARRAY_BEGIN) {
		/* Batch request - handle according to JSON-RPC 2.0 spec */
		if (jsonrpc_process_batch_array(request) != 0) {
			return -1;
		}
	}
```

### 11.4.2 第二站：拆包

`parse_single_request()`（`lib/jsonrpc/jsonrpc_server.c:parse_single_request`）：

```c
// lib/jsonrpc/jsonrpc_server.c:84-131
static void
parse_single_request(struct spdk_jsonrpc_request *request, const struct spdk_json_val *values)
{
	struct jsonrpc_request req = {};
	const struct spdk_json_val *params = NULL;

	if (spdk_json_decode_object(values, jsonrpc_request_decoders,
				    SPDK_COUNTOF(jsonrpc_request_decoders),
				    &req)) {
		goto invalid;
	}

	if (req.version && (req.version->type != SPDK_JSON_VAL_STRING ||
			    !spdk_json_strequal(req.version, "2.0"))) {
		goto invalid;
	}

	if (!req.method || req.method->type != SPDK_JSON_VAL_STRING) {
		goto invalid;
	}

	if (req.id) {
		if (req.id->type == SPDK_JSON_VAL_STRING ||
		    req.id->type == SPDK_JSON_VAL_NUMBER ||
		    req.id->type == SPDK_JSON_VAL_NULL) {
			request->id = req.id;
		} else  {
			goto invalid;
		}
	}

	if (req.params) {
		/* null json value is as if there were no parameters */
		if (req.params->type != SPDK_JSON_VAL_NULL) {
			if (req.params->type != SPDK_JSON_VAL_ARRAY_BEGIN &&
			    req.params->type != SPDK_JSON_VAL_OBJECT_BEGIN) {
				goto invalid;
			}
			params = req.params;
		}
	}

	jsonrpc_server_handle_request(request, req.method, params);
	return;

invalid:
	jsonrpc_server_handle_error(request, SPDK_JSONRPC_ERROR_INVALID_REQUEST);
}
```

它做的是 **JSON-RPC 2.0 的规范检查**：

| 检查 | 不符合怎么办 |
| --- | --- |
| `jsonrpc` 字段 | 缺了也能过（SPDK 不强制） |
| `jsonrpc` 必须是 `"2.0"` | `INVALID_REQUEST` |
| `method` 必须是字符串 | `INVALID_REQUEST` |
| `id` 必须是字符串 / 数字 / null | `INVALID_REQUEST` |
| `params` 必须是数组或对象 | `INVALID_REQUEST` |

**`params` 是 `null` 的话当作「没有参数」**——
这是 JSON-RPC 2.0 规范里的说法。

### 11.4.3 第三站：查表 + 判状态

`jsonrpc_handler()`（`lib/rpc/rpc.c:jsonrpc_handler`）：

```c
// lib/rpc/rpc.c:103-145
static void
jsonrpc_handler(struct spdk_jsonrpc_request *request,
		const struct spdk_json_val *method,
		const struct spdk_json_val *params)
{
	struct spdk_rpc_method *m;

	assert(method != NULL);

	m = _get_rpc_method(method);
	if (m == NULL) {
		spdk_jsonrpc_send_error_response(request, SPDK_JSONRPC_ERROR_METHOD_NOT_FOUND, "Method not found");
		return;
	}

	if (m->is_alias_of != NULL) {
		if (m->is_deprecated && !m->deprecation_warning_printed) {
			SPDK_WARNLOG("RPC method %s is deprecated.  Use %s instead.\n", m->name, m->is_alias_of->name);
			m->deprecation_warning_printed = true;
		}
		m = m->is_alias_of;
	}

	if ((m->state_mask & g_rpc_state) == g_rpc_state) {
		m->func(request, params);
	} else {
		if (g_rpc_state == SPDK_RPC_STARTUP) {
			spdk_jsonrpc_send_error_response_fmt(request,
							     SPDK_JSONRPC_ERROR_INVALID_STATE,
							     "Method may only be called after "
							     "framework is initialized "
							     "using framework_start_init RPC.");
		} else {
			spdk_jsonrpc_send_error_response_fmt(request,
							     SPDK_JSONRPC_ERROR_INVALID_STATE,
							     "Method may only be called before "
							     "framework is initialized. "
							     "Use --wait-for-rpc command line "
							     "parameter and then issue this RPC "
							     "before the framework_start_init RPC.");
		}
	}
}
```

**这就是「控制面」真正起作用的地方**：

1. `_get_rpc_method()` 按名字查方法表；
   查不到 → `METHOD_NOT_FOUND`；
   **查到了但不在 allowlist 里 → 也当查不到**（`rpc_is_allowed()` 返回 NULL）。
2. 如果查到的其实是**废弃别名**，打一条警告，然后转到真身。
3. **判状态**：

```c
	if ((m->state_mask & g_rpc_state) == g_rpc_state) {
		m->func(request, params);
	} else {
```

`state_mask` 是**位掩码**，可以同时包含两个状态：

```c
#define SPDK_RPC_STARTUP	0x1
#define SPDK_RPC_RUNTIME	0x2
```

（`include/spdk/rpc.h:SPDK_RPC_STARTUP`、`include/spdk/rpc.h:SPDK_RPC_RUNTIME`）

- `SPDK_RPC_STARTUP` —— 只在启动期可用。
- `SPDK_RPC_RUNTIME` —— 只在运行期可用。
- `SPDK_RPC_STARTUP | SPDK_RPC_RUNTIME` —— 什么时候都能用。

**状态不对时的错误消息是专门写过的**，它直接告诉你该怎么办：

```c
		if (g_rpc_state == SPDK_RPC_STARTUP) {
			spdk_jsonrpc_send_error_response_fmt(request,
							     SPDK_JSONRPC_ERROR_INVALID_STATE,
							     "Method may only be called after "
							     "framework is initialized "
							     "using framework_start_init RPC.");
```

（`lib/rpc/rpc.c:jsonrpc_handler`）

## 11.5 方法注册：`SPDK_RPC_REGISTER`

方法不是「启动时一个个注册」的 —— 还是**构造函数**。

`include/spdk/rpc.h:SPDK_RPC_REGISTER`：

```c
// include/spdk/rpc.h:109-128
#define SPDK_RPC_STARTUP	0x1
#define SPDK_RPC_RUNTIME	0x2

/* Give SPDK_RPC_REGISTER a higher execution priority than
 * SPDK_RPC_REGISTER_ALIAS_DEPRECATED to ensure all of the RPCs are registered
 * before we try registering any aliases.  Some older versions of clang may
 * otherwise execute the constructors in a different order than
 * defined in the source file (see issue #892).
 */
#define SPDK_RPC_REGISTER(method, func, state_mask) \
static void __attribute__((constructor(1000))) rpc_register_##func(void) \
{ \
	spdk_rpc_register_method(method, func, state_mask); \
}

#define SPDK_RPC_REGISTER_ALIAS_DEPRECATED(method, alias) \
static void __attribute__((constructor(1001))) rpc_register_##alias(void) \
{ \
	spdk_rpc_register_alias_deprecated(#method, #alias); \
}
```

**`constructor(1000)` 里的优先级 1000 是个细节，值得看一眼头文件的注释**：

> Give SPDK_RPC_REGISTER a higher execution priority than
> SPDK_RPC_REGISTER_ALIAS_DEPRECATED to ensure all of the RPCs are registered
> before we try registering any aliases. Some older versions of clang may
> otherwise execute the constructors in a different order than
> defined in the source file (see issue #892).

**别名必须晚于正主注册**，否则别名找不到它指向的方法。
C 标准不保证同一编译单元里多个构造函数的执行顺序，
所以这里用 `constructor(1000)` / `constructor(1001)` 显式排序。

注册本体在 `lib/rpc/rpc.c:spdk_rpc_register_method`：

```c
// lib/rpc/rpc.c:223-246
void
spdk_rpc_register_method(const char *method, spdk_rpc_method_handler func, uint32_t state_mask)
{
	struct spdk_rpc_method *m;

	m = _get_rpc_method_raw(method);
	if (m != NULL) {
		SPDK_ERRLOG("duplicate RPC %s registered...\n", method);
		g_rpcs_correct = false;
		return;
	}

	m = calloc(1, sizeof(struct spdk_rpc_method));
	assert(m != NULL);

	m->name = strdup(method);
	assert(m->name != NULL);

	m->func = func;
	m->state_mask = state_mask;

	/* TODO: use a hash table or sorted list */
	SLIST_INSERT_HEAD(&g_rpc_methods, m, slist);
}
```

注意两点：

1. **重名会被当场拒掉**：

```c
	m = _get_rpc_method_raw(method);
	if (m != NULL) {
		SPDK_ERRLOG("duplicate RPC %s registered...\n", method);
		g_rpcs_correct = false;
		return;
	}
```

`g_rpcs_correct` 会被后面的 `spdk_rpc_verify_methods()`
（`lib/rpc/rpc.c:spdk_rpc_verify_methods`）检查 —— 启动时校验一遍，
有问题就打日志。

2. **方法表是一条 `SLIST` 单链表**，
   查找是线性的：

```c
	/* TODO: use a hash table or sorted list */
	SLIST_INSERT_HEAD(&g_rpc_methods, m, slist);
```

**这个 TODO 还没做。** 方法多了以后，每次请求都要过一遍链表。
不过 RPC 的 QPS 跟数据面比是可以忽略的，所以一直没人动它。

### 11.5.1 一个真实的方法长什么样

`lib/bdev/bdev_rpc.c:rpc_bdev_get_bdevs` 的 `bdev_get_bdevs`，
是这一代 SPDK RPC 的标准写法：

```c
// lib/bdev/bdev_rpc.c:709-754
static void
rpc_bdev_get_bdevs(struct spdk_jsonrpc_request *request,
		   const struct spdk_json_val *params)
{
	struct rpc_bdev_get_bdevs_ctx req = {};
	struct spdk_bdev_open_async_opts opts = {};
	struct spdk_json_write_ctx *w;
	int rc;

	if (params && spdk_json_decode_object(params, rpc_bdev_get_bdevs_decoders,
					      SPDK_COUNTOF(rpc_bdev_get_bdevs_decoders),
					      &req)) {
		SPDK_ERRLOG("spdk_json_decode_object failed\n");
		spdk_jsonrpc_send_error_response(request, SPDK_JSONRPC_ERROR_INTERNAL_ERROR,
						 "spdk_json_decode_object failed");
		free_rpc_bdev_get_bdevs(&req);
		return;
	}

	if (req.name) {
		opts.size = sizeof(opts);
		opts.timeout_ms = req.timeout;

		rc = spdk_bdev_open_async(req.name, false, dummy_bdev_event_cb, NULL, &opts,
					  rpc_bdev_get_bdev_cb, request);
		if (rc != 0) {
			SPDK_ERRLOG("spdk_bdev_open_async failed for '%s': rc=%d\n", req.name, rc);
			spdk_jsonrpc_send_error_response(request, rc, spdk_strerror(-rc));
		}

		free_rpc_bdev_get_bdevs(&req);
		return;
	}

	free_rpc_bdev_get_bdevs(&req);

	w = spdk_jsonrpc_begin_result(request);
	spdk_json_write_array_begin(w);

	spdk_for_each_bdev(w, rpc_dump_bdev_info);

	spdk_json_write_array_end(w);

	spdk_jsonrpc_end_result(request, w);
}
SPDK_RPC_REGISTER("bdev_get_bdevs", rpc_bdev_get_bdevs, SPDK_RPC_RUNTIME)
```

**照着这个模板写一个新方法，五步：**

1. `struct rpc_<方法名>_ctx req = {};` —— **这个结构体是自动生成的**
   （见 11.8 节），你只管用。
2. `spdk_json_decode_object(params, rpc_<方法名>_decoders, ...)` ——
   把 JSON 参数解进 `req`。**解出来的是联合体，某个字段用了就
   `free_rpc_<方法名>(&req)`。**
3. 干活。
4. `spdk_jsonrpc_begin_result(request)` 拿到写缓冲的 ctx。
5. `spdk_jsonrpc_end_result(request, w)` 收尾发送。

出错的时候用 `spdk_jsonrpc_send_error_response()`。
**注意整个流程里没有 `return` 之后忘记释放的坑** ——
错误分支里也老老实实调了 `free_rpc_bdev_get_bdevs(&req)`。

## 11.6 状态机：STARTUP 和 RUNTIME

状态是什么时候切的？

[第 02 章](../../L1-getting-started/learning-path/02-初始化全流程.md) 里说过：`app_subsystem_init_done()`
（`lib/event/app.c:app_subsystem_init_done`）里两句：

```c
	spdk_rpc_set_allowlist(g_spdk_app.rpc_allowlist);
	spdk_rpc_set_state(SPDK_RPC_RUNTIME);
```

（`lib/event/app.c:app_subsystem_init_done`）

于是整个生命周期分成两段：

```
       spdk_app_start()
              │
              ├─ RPC 服务器起来 ──────────────► 状态 = SPDK_RPC_STARTUP
              │                                   │
              │        （可以调 STARTUP 方法）      │
              │                                   │
              ├─ 各子系统初始化完成                │
              │                                   │
              └─ app_subsystem_init_done() ─────► 状态 = SPDK_RPC_RUNTIME
                                                  │
                                        （可以调 RUNTIME 方法）
```

**为什么要有这个状态？**

因为**有些方法在子系统还没起来的时候调用会直接崩**。
比如 `bdev_get_bdevs` —— bdev 层还没初始化，
链表是空的甚至还没建。

### 11.6.1 `--wait-for-rpc`：把两段再切开

`--wait-for-rpc` 模式（`lib/event/app.c:app_do_spdk_subsystem_init`）让进程起来之后
**什么都不提供**，直到你调 `framework_start_init`：

```c
SPDK_RPC_REGISTER("framework_start_init", rpc_framework_start_init, SPDK_RPC_STARTUP)
```

（`lib/event/app.c:rpc_framework_start_init`）

这个方法的状态是 `SPDK_RPC_STARTUP` ——
**它只能在启动期调**。

正常模式下这个方法调了也没用（因为启动期已经过了，
状态已经是 RUNTIME，方法被状态机挡住）。
**这正是状态机设计的精髓：同一个方法，在不同时刻有不同的可用性，
而可用性由一个位掩码统一表达，不需要额外的分支逻辑。**

### 11.6.2 allowlist：谁能调哪些方法

`spdk_rpc_set_allowlist()`（`lib/rpc/rpc.c:spdk_rpc_set_allowlist`）设一个方法名白名单。
不在白名单里的方法，`_get_rpc_method()` 直接返回 `NULL` ——
**在客户端看来，这个方法根本不存在**。

这个开关是**给「不想暴露太多攻击面」的场景准备的**：
比如对外提供一个只做转发服务的实例，
用 allowlist 把控制面砍到只剩必要的几个方法。

## 11.7 应用怎么被驱动：poller

RPC 服务器不是一个独立的线程 —— **它挂在 app 线程的一个 poller 上**。

`lib/init/rpc.c:rpc_subsystem_poll_servers`：

```c
// lib/init/rpc.c:28-40
static int
rpc_subsystem_poll_servers(void *arg)
{
	struct init_rpc_server *init_server;

	STAILQ_FOREACH(init_server, &g_init_rpc_servers, link) {
		if (init_server->active) {
			spdk_rpc_server_accept(init_server->server);
		}
	}

	return SPDK_POLLER_BUSY;
}
```

注册的地方在 `spdk_rpc_initialize()`（`lib/init/rpc.c:spdk_rpc_initialize`）：

```c
	STAILQ_INSERT_TAIL(&g_init_rpc_servers, init_server, link);
	if (g_rpc_poller == NULL) {
		/* Register a poller to periodically check for RPCs */
		g_rpc_poller = SPDK_POLLER_REGISTER(rpc_subsystem_poll_servers, NULL, RPC_SELECT_INTERVAL);
	}
```

`RPC_SELECT_INTERVAL` 是 **4000 微秒（4 毫秒）**（`lib/init/rpc.c:init_rpc_server`）。

**所以 SPDK 的 RPC 是 4 毫秒级延迟的** —— 不是 busy-poll，
是一个 4ms 周期的定时器。

> **这是一个要记住的性能事实。**
> SPDK 的数据面是零拷贝、轮询、亚微秒级的；
> 但控制面是 4 毫秒一poll 的定时器。
>
> **别用 RPC 去跑数据面的活。**
> 一次 `bdev_read` 通过 RPC 触发，光是这个 4ms 就够了 ——
> 那不是控制面该干的事。

`spdk_rpc_server_pause()` / `spdk_rpc_server_resume()`
（`lib/init/rpc.c:spdk_rpc_server_pause`、`lib/init/rpc.c:spdk_rpc_server_resume`）只是把 `init_server->active` 这个标志翻一翻，
poller 里看一眼标志决定要不要 poll。

## 11.8 27.01 的大变化：schema 驱动的 RPC

这一节是 27.01 跟前代差别最大的地方之一。

老文章里写「给 SPDK 加一个 RPC 方法」，流程是：

1. 写 `struct rpc_xxx_ctx`；
2. 写 `spdk_json_decode_object` 的 decoder 数组；
3. 写 `spdk_json_write_object_begin` 之类的序列化代码；
4. 写 `free_rpc_xxx()`；
5. 在 `scripts/rpc.py` 里加一个 CLI 子命令。

**五步，全是手工的，而且改漏一处就前后对不上。**

27.01 里，这五步**全部由一个 YAML 文件生成**：

```
schema/schema.yaml          5707 行，所有 RPC 方法的描述
```

方法长这样（`schema/schema.yaml:bdev_get_bdevs`）：

```c
// schema/schema.yaml:1386-1394
  - name: bdev_get_bdevs
    description: Get information about block devices (bdevs).
    params:
      - name: name
        type: string
        description: Block device name
      - name: timeout
        type: uint64
        description: Time (ms) to wait for a bdev with specified name to appear
```

`scripts/genrpc.py` 读这个 schema，生成三样东西：

| 生成物 | 目标 | 谁用 |
| --- | --- | --- |
| `include/spdk_internal/rpc_autogen.h` | C 侧 decoder 和 free 函数 | C 代码 |
| `python/spdk/rpc/` | Python CLI | `scripts/rpc.py` |
| `doc/jsonrpc.md` | 文档 | 人 |

构建规则在 `include/Makefile`：

```make
$(SPDK_ROOT_DIR)/include/spdk_internal/rpc_autogen.h: $(SPDK_ROOT_DIR)/scripts/genrpc.py $(SPDK_ROOT_DIR)/schema/schema.yaml $(SPDK_ROOT_DIR)/include/spdk_internal/rpc_autogen.h.jinja2
	$(Q)$(SPDK_ROOT_DIR)/scripts/genrpc.py --schema $(SPDK_ROOT_DIR)/schema/schema.yaml --rpcs > $@.tmp && \
```

**这份 schema 同时是「单一事实来源」** ——
`scripts/genrpc.py` 里还有一堆 `lint_*` 函数
（`lint_c_code`、`lint_example_coverage`、`lint_json_examples`……），
专门检查：

- C 代码里 `SPDK_RPC_REGISTER` 的方法名**必须出现在 schema 里**；
- schema 里的方法**必须**在 C 代码里注册；
- C 代码里的别名**必须**和 schema 里的别名一致；
- 每个方法**必须**有一份 JSON 示例。

```python
        if name not in schema_methods:
            raise ValueError(f"In file {path}: RPC name '{name}' does not appear in schema. Update schema or exception list")
```
（`scripts/genrpc.py:lint_c_code`）

> **这一套的意义不只是「少写代码」。**
>
> 它把「文档 / CLI / C 实现」三样东西**绑在了一起** ——
> 以前改一个 RPC 的参数类型，要改四个地方，漏一个就前后不一致；
> 现在改 schema 一个地方，生成器保证另外三处跟上。
>
> **这是 27.01 里 SPDK 工程化程度提升的一个缩影**：
> 老代码里到处是 `TODO`，新代码里到处是 schema 和 lint。

## 11.9 客户端：`scripts/rpc.py`

平时敲的命令行长这样：

```
$ scripts/rpc.py bdev_get_bdevs
$ scripts/rpc.py bdev_create -b Nvme0n1 -c 1000000
$ scripts/rpc.py -s /var/run/my.sock bdev_get_bdevs
```

`scripts/rpc.py` 是个 argparse 的前端，
真正的活儿在 `python/spdk/rpc/` 里：

| 模块 | 干什么 |
| --- | --- |
| `client.py` | JSONRPCClient / JSONRPCDryRunClient / JSONRPCGoClient |
| `cmd_parser.py` | 把 CLI 参数翻译成 JSON-RPC 的 `params` |
| `helpers.py` | 方法名补全等辅助 |

**`--dry-run` 这个模式值得试一下**：

```python
from spdk.rpc.client import JSONRPCClient, JSONRPCDryRunClient, JSONRPCException, JSONRPCGoClient
```
（`scripts/rpc.py:JSONRPCClient`）

`JSONRPCDryRunClient` **不真的发请求**，只把要发的 JSON 打出来。
调脚本的时候先 `--dry-run` 看一眼要发什么，比直接打过去看报错快得多。

## 11.10 配置文件：`--json`

除了 RPC，SPDK 还能用 JSON 配置文件启动：

```
nvmf_tgt --json config.json
```

这条路径走的是 `spdk_subsystem_load_config()`
（`include/spdk/init.h:spdk_subsystem_load_config`），**在所有子系统初始化之前**，
按 schema 的定义把配置灌进去。

配置文件的处理代码在 `lib/init/json_config.c`，
里面也提到了 `framework_start_init`（`lib/init/json_config.c:subsystem_init_done`）——
**`--json` 和 `--wait-for-rpc` 可以配合使用**：
先用 JSON 配好一部分，再通过 RPC 触发启动。

## 11.11 要点回顾

1. `app/` 下是 **12 个独立程序**（fio 的 plugin 是例外，它是个 `.so`）。
   骨架永远是 `spdk_app_opts_init` → `spdk_app_parse_args` →
   `spdk_app_start` → `spdk_app_fini`。
2. 控制面是 **JSON-RPC 2.0 over Unix domain socket**，
   默认路径 `/var/tmp/spdk.sock`（`include/spdk/init.h:SPDK_DEFAULT_RPC_ADDR`）。
3. **RPC 服务器不走 `spdk_sock` 抽象层**，用的是裸 POSIX socket
   （`lib/jsonrpc/jsonrpc_server_tcp.c:spdk_jsonrpc_server_listen`）。
   因为它必须在所有子系统之前起来，而且控制面要的是可诊断性不是性能。
4. 一次请求：`jsonrpc_parse_request()` → `parse_single_request()` →
   `jsonrpc_handler()` → 业务函数。
   **JSON 解析了两次**：第一次判断收全了没有，第二次原地解码。
5. 方法注册靠 `SPDK_RPC_REGISTER`（`include/spdk/rpc.h:SPDK_RPC_REGISTER`），
   **构造函数 + `constructor(1000)` 优先级**，保证别名晚于正主注册。
6. 状态机就两个状态：`SPDK_RPC_STARTUP`（`0x1`）和 `SPDK_RPC_RUNTIME`（`0x2`），
   方法的 `state_mask` 是位掩码，可以两个都要。
7. RPC 由 **4 毫秒周期的 poller** 驱动（`lib/init/rpc.c:init_rpc_server`）。
   **控制面不是数据面，别拿它跑 IO。**
8. 27.01 的 RPC 是 **schema 驱动的**：`schema/schema.yaml` 一份文件，
   `scripts/genrpc.py` 生成 C decoder、Python CLI 和文档，
   并且用 lint 强制三边一致。

## 11.12 接下来

- **12 章**：[性能调优与分层排查](./12-性能调优与分层排查.md) ——
  一次「IO 慢」的问题，怎么从初始化、内存注册、队列深度、
  设备本身四层一层层往下查。

> **一条纪律**：控制面是用来**问问题**的，不是用来**干活**的。
>
> 「盘认出来了没」「队列深度够不够」「NUMA 对不对」
> ——这些问题走 RPC，一秒问几次都行。
>
> 但「帮我把这 1GB 拷过去」这种活，
> 应该写进 `app/` 里的程序，或者用 fio，
> **不要用 RPC 绕一圈。**
