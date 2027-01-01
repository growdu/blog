---
description: "对照 PostgreSQL 18.7 源码拆解流复制的三层保活机制：walsender 的 wal_sender_timeout、walreceiver 的 wal_receiver_timeout，以及 TCP 层 keepalive，并给出大数据量下心跳超时拆链的成因分析与调参取舍。"
---
# 流复制心跳超时问题

本文拆解流复制的三层保活机制，并回答一个具体问题：为什么 walreceiver 在大批量收 WAL 时会回不了心跳，进而被 walsender 判定超时拆链。

## 基本概念

- walsender 主库数据发送进程
- walreceiver 备库数据接收进程

## 问题现象

在当前流复制过程中，当walreceiver进程在收到大量数据报文时会出现walsender因keepalive心跳报文超时而导致流复制断开。

### 原因分析

当数据报文较多时，walreceiver可能因收包或写入时间过长而导致回复keepalive报文不及时。

### 期望表现

当数据报文较多，walreceiver卡在处理数据报文时，仍然能回复心跳。

## 三个层次的心跳，不要混在一起谈

这是本文要先说清的一点：**「keepalive」这个词在 PG 18 里指的是三套互不相干的机制**，混起来谈必然得出错误结论。

| 层次 | 谁在管 | 参数 | 管什么 |
| --- | --- | --- | --- |
| 应用层（主库侧） | `walsender` | `wal_sender_timeout` | 主库等备库回话的耐心 |
| 应用层（备库侧） | `walreceiver` | `wal_receiver_timeout`、`wal_receiver_status_interval` | 备库等主库说话的耐心 + 状态回报节奏 |
| 传输层 | 内核 TCP 栈 | `tcp_keepalives_idle` / `_interval` / `_count` | TCP 连接本身是否还活着 |

原文只描述了第一层。本文把三层都拆开，并逐层对上 PG 18 的源码位置。

本文针对 PostgreSQL 18.x（源码树 `REL_18_7`）。**版本边界很重要**：原文贴的那段 walreceiver 收包代码里用的 `last_recv_timestamp` 和 `ping_sent` 两个变量，在 PG 18 里已经被重构掉了。

（原文写的是 `last_recv_timestamp = GetCurrentTimestamp(); ping_sent = false;`，PG 18 里其实是 `WalRcvComputeNextWakeup(WALRCV_WAKEUP_TERMINATE, now)` 这套 wakeup 数组。）

这个重构是 2022 年 Thomas Munro 的提交 `05a7be93558`「Suppress useless wakeups in walreceiver」做的，动机是**别再每秒醒 10 次去查超时条件**。

## keepalive机制分析

流复制的大致流程如下：

1. 主库启动，主库监听相应的端口，并等待备库的连接；
2. 备库启动，并与主库监听的端口建立tcp连接，与主库同步wal日志状态，并发送流复制请求；
3. 主备库建立连接后便开始数据传输，在数据传输的同时，主库会定时发送keepalive来检查备库的状态，备库收到keepalive报文后需进行回复；主库在超时时间内收到keepalive的回复后会重新计算下一次心跳报文的发送时间，若主库未在超时时间内收到keepalive回复报文则认为备库处理超时，会进行拆链；

### walsender心跳发送机制

walsender通过wal_sender_timeout确认keepalive超时时间，默认为60s。其生效机制如下：

1. 若收到walreceiver回复的报文，不论是keepalive报文还是数据文本，均会更新last_reply_time;
2. 当last_reply_time与当前时间间隔达到wal_sender_timeout的一半时（默认为30s），walsender会发送keepalive报文；
3. 当last_reply_time与当前时间间隔达到wal_sender_timeout值时，walsender认为walreceiver处理超时，将会断开流复制；

这三步在 PG 18 里对应三个具体位置。

**参数与状态变量。** `wal_sender_timeout` 是 `PGC_USERSET` 级的 GUC，默认 60000 毫秒（`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`）。进程内的实际值在 `src/backend/replication/walsender.c:wal_sender_timeout`。

真正决定超时的是两个静态变量（`src/backend/replication/walsender.c:last_processing`）：

```c
/* Timestamp of last ProcessRepliesIfAny(). */
static TimestampTz last_processing = 0;

/*
 * Timestamp of last ProcessRepliesIfAny() that saw a reply from the
 * standby. Set to 0 if wal_sender_timeout doesn't need to be active.
 */
static TimestampTz last_reply_timestamp = 0;

/* Have we sent a heartbeat message asking for reply, since last reply? */
static bool waiting_for_ping_response = false;
// src/backend/replication/walsender.c:177-187
```

`last_processing` 是「上次处理输入的时间」，`last_reply_timestamp` 是「上次**真的收到备库回复**的时间」。超时判定用的是**后者**。

**第一步：收到回复就重置。** `ProcessRepliesIfAny()` 在收到底层报文后置位 `received`，函数末尾统一更新时间戳（`src/backend/replication/walsender.c:ProcessRepliesIfAny`）：

```c
	/*
	 * Save the last reply timestamp if we've received at least one reply.
	 */
	if (received)
	{
		last_reply_timestamp = last_processing;
		waiting_for_ping_response = false;
	}
// src/backend/replication/walsender.c:2377-2384
```

注意 `received` 在收到 `CopyData`（备库的 `r` 状态回报）和 `CopyDone` 时都会置真——**不只是 keepalive 的应答**，任何一条备库报文都能刷新这个时间戳。这正是原文第一条说的「不论是 keepalive 报文还是数据文本」。

**第二步：一半超时后发 keepalive。** `WalSndKeepaliveIfNecessary()`（`src/backend/replication/walsender.c:WalSndKeepaliveIfNecessary`）：

```c
	if (wal_sender_timeout <= 0 || last_reply_timestamp <= 0)
		return;

	if (waiting_for_ping_response)
		return;

	/*
	 * If half of wal_sender_timeout has lapsed without receiving any reply
	 * from the standby, send a keep-alive message to the standby requesting
	 * an immediate reply.
	 */
	ping_time = TimestampTzPlusMilliseconds(last_reply_timestamp,
											wal_sender_timeout / 2);
	if (last_processing >= ping_time)
	{
		WalSndKeepalive(true, InvalidXLogRecPtr);

		/* Try to flush pending output to the client */
		if (pq_flush_if_writable() != 0)
			WalSndShutdown();
	}
// src/backend/replication/walsender.c:4197-4217
```

keepalive 报文本身在 `WalSndKeepalive()` 里构造（`src/backend/replication/walsender.c:WalSndKeepalive`）：

```c
static void
WalSndKeepalive(bool requestReply, XLogRecPtr writePtr)
{
	elog(DEBUG2, "sending replication keepalive");

	/* construct the message... */
	resetStringInfo(&output_message);
	pq_sendbyte(&output_message, 'k');
	pq_sendint64(&output_message, XLogRecPtrIsInvalid(writePtr) ? sentPtr : writePtr);
	pq_sendint64(&output_message, GetCurrentTimestamp());
	pq_sendbyte(&output_message, requestReply ? 1 : 0);

	/* ... and send it wrapped in CopyData */
	pq_putmessage_noblock('d', output_message.data, output_message.len);

	/* Set local flag */
	if (requestReply)
		waiting_for_ping_response = true;
}
// src/backend/replication/walsender.c:4165-4183
```

**第三步：整个超时后拆链。** `WalSndCheckTimeOut()`（`src/backend/replication/walsender.c:WalSndCheckTimeOut`）：

```c
static void
WalSndCheckTimeOut(void)
{
	TimestampTz timeout;

	/* don't bail out if we're doing something that doesn't require timeouts */
	if (last_reply_timestamp <= 0)
		return;

	timeout = TimestampTzPlusMilliseconds(last_reply_timestamp,
										  wal_sender_timeout);

	if (wal_sender_timeout > 0 && last_processing >= timeout)
	{
		/*
		 * Since typically expiration of replication timeout means
		 * communication problem, we don't send the error message to the
		 * standby.
		 */
		ereport(COMMERROR,
				(errmsg("terminating walsender process due to replication timeout")));

		WalSndShutdown();
	}
}
// src/backend/replication/walsender.c:2810-2834
```

有一处容易看漏的细节：`WalSndCheckTimeOut()` 比的是 `last_processing`，**不是** `last_reply_timestamp`。

`last_processing` 每次进 `ProcessRepliesIfAny()` 都会刷新。所以「超时」的准确含义是：**从上次收到备库回复到现在，整个 walsender 有整整 `wal_sender_timeout` 都没能再从 socket 上读进任何东西**。

这就把问题的根因指出来了：如果 walsender 一直在往 socket 缓冲区里写、而 socket 写不进去（备库读得慢），那它可能**根本进不去 `ProcessRepliesIfAny()`**，因为写路径被阻塞了。`last_processing` 不刷新，超时判定就成立。

walsender 侧还有一处配套逻辑：`WalSndComputeSleeptime()`（`src/backend/replication/walsender.c:WalSndComputeSleeptime`）决定主循环睡多久。它把睡醒时间对齐到「下一次该发 keepalive 的时刻」和「超时时刻」两者中较早的一个：

```c
	if (wal_sender_timeout > 0 && last_reply_timestamp > 0)
	{
		TimestampTz wakeup_time;

		/*
		 * At the latest stop sleeping once wal_sender_timeout has been
		 * reached.
		 */
		wakeup_time = TimestampTzPlusMilliseconds(last_reply_timestamp,
												  wal_sender_timeout);

		/*
		 * If no ping has been sent yet, wakeup when it's time to do so.
		 * WalSndKeepaliveIfNecessary() wants to send a keepalive once half of
		 * the timeout passed without a response.
		 */
		if (!waiting_for_ping_response)
			wakeup_time = TimestampTzPlusMilliseconds(last_reply_timestamp,
													  wal_sender_timeout / 2);

		/* Compute relative time until wakeup. */
		sleeptime = TimestampDifferenceMilliseconds(now, wakeup_time);
	}
// src/backend/replication/walsender.c:2771-2793
```

### walreceiver心跳发送机制

- 收到心跳报文

  walreceiver收到心跳报文后，会立马回复心跳报文，且不存在写入操作。

- 收到数据报文

  walreceiver收到数据报文后，会在将socket的buffer缓冲区内的数据接收处理完成后回复reply报文，wlasender收到这种报文回复后同样可以重置walsender的last_reply_time;

- 主动发送reply报文

  当walreceiver在wal_receiver_timeout/2时间内没有收到walsender的心跳报文或者数据报文，walreceiver也会主动发送reply报文，并需要walsender回复。

  同样的walreceiver在wal_receiver_timeout时间内没有收到walsender的心跳报文或者数据报文，walreceiver会认为walsender超时而断开连接。

这三条在 PG 18 里分别对应 `walreceiver.c` 的三个位置。

**参数。** `wal_receiver_timeout` 默认 60000 毫秒，`wal_receiver_status_interval` 默认 10 秒，两个都是 `PGC_SIGHUP` 级（`ConfigureNamesInt` 和 `src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`）。

前者管「多久没听到主库就放弃」，后者管「多久主动回报一次状态」。

**walreceiver 侧的四类唤醒时刻。** PG 18 用一个 `wakeup[]` 数组统一管理（枚举定义在 `src/backend/replication/walreceiver.c:WalRcvWakeupReason`）：

```c
	WALRCV_WAKEUP_TERMINATE,
	WALRCV_WAKEUP_PING,
	WALRCV_WAKEUP_REPLY,
	WALRCV_WAKEUP_HSFEEDBACK,
#define NUM_WALRCV_WAKEUPS (WALRCV_WAKEUP_HSFEEDBACK + 1)
// src/backend/replication/walreceiver.c:127-131
```

四个时刻的计算全在 `WalRcvComputeNextWakeup()`（`src/backend/replication/walreceiver.c:WalRcvComputeNextWakeup`）：

```c
	switch (reason)
	{
		case WALRCV_WAKEUP_TERMINATE:
			if (wal_receiver_timeout <= 0)
				wakeup[reason] = TIMESTAMP_INFINITY;
			else
				wakeup[reason] = TimestampTzPlusMilliseconds(now, wal_receiver_timeout);
			break;
		case WALRCV_WAKEUP_PING:
			if (wal_receiver_timeout <= 0)
				wakeup[reason] = TIMESTAMP_INFINITY;
			else
				wakeup[reason] = TimestampTzPlusMilliseconds(now, wal_receiver_timeout / 2);
			break;
		case WALRCV_WAKEUP_HSFEEDBACK:
			if (!hot_standby_feedback || wal_receiver_status_interval <= 0)
				wakeup[reason] = TIMESTAMP_INFINITY;
			else
				wakeup[reason] = TimestampTzPlusSeconds(now, wal_receiver_status_interval);
			break;
		case WALRCV_WAKEUP_REPLY:
			if (wal_receiver_status_interval <= 0)
				wakeup[reason] = TIMESTAMP_INFINITY;
			else
				wakeup[reason] = TimestampTzPlusSeconds(now, wal_receiver_status_interval);
			break;
			/* there's intentionally no default: here */
	}
// src/backend/replication/walreceiver.c:1397-1424
```

对照原文的三条：

| 原文说法 | PG 18 实现 | 位置 |
| --- | --- | --- |
| 收到心跳报文后立马回复 | 处理 `'k'` 报文时，如果 `replyRequested` 为真立刻回 | `src/backend/replication/walreceiver.c:XLogWalRcvProcessMsg` |
| 收到数据报文处理完成后回复 | 收包循环结束后 `XLogWalRcvSendReply(false, false)` | `src/backend/replication/walreceiver.c:WalReceiverMain` |
| `wal_receiver_timeout/2` 没消息就主动发 reply | `WALRCV_WAKEUP_PING` 到了就 `requestReply = true` | 同上 |
| `wal_receiver_timeout` 没消息就断开 | `WALRCV_WAKEUP_TERMINATE` 到了直接 `ereport(ERROR)` | 同上 |

**收心跳报文后立刻回。** `XLogWalRcvProcessMsg()` 的 `'k'` 分支（`src/backend/replication/walreceiver.c:XLogWalRcvProcessMsg`）：

```c
		case 'k':				/* Keepalive */
			{
				StringInfoData incoming_message;

				hdrlen = sizeof(int64) + sizeof(int64) + sizeof(char);
				if (len != hdrlen)
					ereport(ERROR,
							(errcode(ERRCODE_PROTOCOL_VIOLATION),
							 errmsg_internal("invalid keepalive message received from primary")));

				/* initialize a StringInfo with the given buffer */
				initReadOnlyStringInfo(&incoming_message, buf, hdrlen);

				/* read the fields */
				walEnd = pq_getmsgint64(&incoming_message);
				sendTime = pq_getmsgint64(&incoming_message);
				replyRequested = pq_getmsgbyte(&incoming_message);

				ProcessWalSndrMessage(walEnd, sendTime);

				/* If the primary requested a reply, send one immediately */
				if (replyRequested)
					XLogWalRcvSendReply(true, false);
				break;
			}
// src/backend/replication/walreceiver.c:939-963
```

有个细节要说准：**不是每条 keepalive 都会触发回复**，只有 `replyRequested` 字节为 1 时才回。

主库侧发 keepalive 有两种：`WalSndKeepalive(false, ...)`（普通保活，不要回复）和 `WalSndKeepalive(true, ...)`（主动 ping，要求立刻回话，见 `src/backend/replication/walsender.c:WalSndKeepaliveIfNecessary`）。

要分清的是：**刷新 `last_reply_timestamp` 的是「备库发来的任何一条报文」**，而不是 keepalive 本身。备库每隔 `wal_receiver_status_interval` 主动发的状态回报、每批数据处理完发的 reply，都会刷新它。

keepalive 的作用只是「制造一次即时的回话机会」——普通保活不要求回，主动 ping 才要求。

### walreceiver报文接收回复及其实现

（原文写的是 `last_recv_timestamp = GetCurrentTimestamp(); ping_sent = false;`，PG 18 里其实是 `WalRcvComputeNextWakeup()` 这套 wakeup 数组；下面贴的是 PG 18 的实际代码，位置 `walreceiver.c:WalReceiverMain`。）

```c
				/* See if we can read data immediately */
				len = walrcv_receive(wrconn, &buf, &wait_fd);
				if (len != 0)
				{
					/*
					 * Process the received data, and any subsequent data we
					 * can read without blocking.
					 */
					for (;;)
					{
						if (len > 0)
						{
							/*
							 * Something was received from primary, so adjust
							 * the ping and terminate wakeup times.
							 */
							now = GetCurrentTimestamp();
							WalRcvComputeNextWakeup(WALRCV_WAKEUP_TERMINATE,
													now);
							WalRcvComputeNextWakeup(WALRCV_WAKEUP_PING, now);
							XLogWalRcvProcessMsg(buf[0], &buf[1], len - 1,
												 startpointTLI);
						}
						else if (len == 0)
							break;
						else if (len < 0)
						{
							ereport(LOG,
									(errmsg("replication terminated by primary server"),
									 errdetail("End of WAL reached on timeline %u at %X/%X.",
											   startpointTLI,
											   LSN_FORMAT_ARGS(LogstreamResult.Write))));
							endofwal = true;
							break;
						}
						len = walrcv_receive(wrconn, &buf, &wait_fd);
					}

					/* Let the primary know that we received some data. */
					XLogWalRcvSendReply(false, false);

					/*
					 * If we've written some records, flush them to disk and
					 * let the startup process and primary server know about
					 * them.
					 */
					XLogWalRcvFlush(false, startpointTLI);
				}
// src/backend/replication/walreceiver.c:530-577
```

**这段代码就是问题的现场。** 注意 `for (;;)` 循环的边界：它只在 `walrcv_receive()` 返回 0（socket 上暂时没数据了）时跳出。

循环体里每次都调 `XLogWalRcvProcessMsg()`，而 WAL 数据报文的处理路径会**同步写盘**（`XLogWalRcvWrite()` 里的 `pg_pwrite`，见 `src/backend/replication/walreceiver.c:XLogWalRcvWrite`）。

也就是说：**只要 socket 上一直有数据可读，这个循环就一直转下去，`XLogWalRcvSendReply()` 那行就永远轮不到执行。** 备库在忙于写 WAL 的时候，确实回不了心跳。

更要命的是，循环结束后紧接着的 `XLogWalRcvFlush(false, startpointTLI)` 还要做一次 `fsync`（`src/backend/replication/walreceiver.c:XLogWalRcvFlush` 的 `issue_xlog_fsync()`）。fsync 慢的时候，从「循环结束」到「回复真正发出」之间还有一段不可控的延迟。

不过 PG 18 里有一个救命机制：**`'k'` 报文是在循环体内部处理的**（`XLogWalRcvProcessMsg()` 的 `'k'` 分支），而 `XLogWalRcvProcessMsg()` 是每收到一条报文就调一次。

所以即使外层循环在连转，主库发来的 keepalive 只要进了 socket buffer，walreceiver 就会在**下一轮循环**里立刻处理它并回话——不必等整个循环结束。

这就是原文「期望表现」的技术依据。代价是：keepalive 必须排在 WAL 数据报文的**后面**才能被读到（TCP 是有序字节流），如果 socket buffer 里堆了一堆 WAL 数据，keepalive 前面那坨数据还是得先写完盘。

### 备库侧的终止与 ping

walreceiver 侧的两种超时判定，都在主循环的 `WL_TIMEOUT` 分支里（`src/backend/replication/walreceiver.c:WalReceiverMain`）：

```c
					/*
					 * Check if time since last receive from primary has
					 * reached the configured limit.
					 */
					now = GetCurrentTimestamp();
					if (now >= wakeup[WALRCV_WAKEUP_TERMINATE])
						ereport(ERROR,
								(errcode(ERRCODE_CONNECTION_FAILURE),
								 errmsg("terminating walreceiver due to timeout")));

					/*
					 * If we didn't receive anything new for half of receiver
					 * replication timeout, then ping the server.
					 */
					if (now >= wakeup[WALRCV_WAKEUP_PING])
					{
						requestReply = true;
						wakeup[WALRCV_WAKEUP_PING] = TIMESTAMP_INFINITY;
					}

					XLogWalRcvSendReply(requestReply, requestReply);
					XLogWalRcvSendHSFeedback(false);
// src/backend/replication/walreceiver.c:651-672
```

`WALRCV_WAKEUP_TERMINATE` 到点直接 `ereport(ERROR)`，备库进程退出，连接断开。`WALRCV_WAKEUP_PING` 到点则发一条**要求回复**的报文，同时把 PING 时刻推到无穷大（避免重复发）。

备库主动 ping 之后，主库收到这条 `r` 报文，`ProcessRepliesIfAny()` 里 `received` 置真，`last_reply_timestamp` 就刷新了。**所以只要备库还能发报文，主库的 keepalive 超时就不会触发**——这就是为什么 `wal_receiver_timeout` 通常要设得比 `wal_sender_timeout` 略大一点。

## TCP 层 keepalive：第三层

前两层都是 PG 自己实现的协议。第三层是操作系统 TCP 栈的 keepalive，它探测的是**连接本身**是否还活着，与 PG 的 WAL 语义毫无关系。

**服务端（主库侧）** 的开关是三个 GUC（`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`）：`tcp_keepalives_idle`、`tcp_keepalives_interval`、`tcp_keepalives_count`，默认全是 0，含义是「用系统默认值」。

它们在 `pq_init()` 里被套用到 socket 上（`src/backend/libpq/pqcomm.c:pq_init`）：

```c
		/*
		 * Also apply the current keepalive parameters.  If we fail to set a
		 * parameter, don't error out, because these aren't universally
		 * supported.  (Note: you might think we need to reset the GUC
		 * variables to 0 in such a case, but it's not necessary because the
		 * show hooks for these variables report the truth anyway.)
		 */
		(void) pq_setkeepalivesidle(tcp_keepalives_idle, port);
		(void) pq_setkeepalivesinterval(tcp_keepalives_interval, port);
		(void) pq_setkeepalivescount(tcp_keepalives_count, port);
		(void) pq_settcpusertimeout(tcp_user_timeout, port);
// src/backend/libpq/pqcomm.c:265-275
```

`SO_KEEPALIVE` 本身是无条件打开的（`src/backend/libpq/pqcomm.c:pq_init`）。`pq_init()` 是所有后端进程的公共入口（`src/backend/tcop/backend_startup.c:BackendInitialize`），所以**walsender 作为后端进程，它的 socket 默认就带 TCP keepalive**。

**客户端（备库侧）** 走的是 libpq 的连接参数，不是 GUC。libpq 支持 `keepalives`、`keepalives_idle`、`keepalives_interval`、`keepalives_count` 四个连接参数（`fe-connect.c:PQconninfoOptions`），默认值分别是无（等价于开启）、10、10、10。

它们在 `connectOptions2()` 里被套用到 socket（`src/interfaces/libpq/fe-connect.c:PQconnectPoll`）：

```c
						int			usekeepalives = useKeepalives(conn);
						int			err = 0;

						if (usekeepalives < 0)
						{
							/* error is already reported */
							err = 1;
						}
						else if (usekeepalives == 0)
						{
							/* Do nothing */
						}
#ifndef WIN32
						else if (setsockopt(conn->sock,
											SOL_SOCKET, SO_KEEPALIVE,
											(char *) &on, sizeof(on)) < 0)
						{
							libpq_append_conn_error(conn, "%s(%s) failed: %s",
													"setsockopt",
													"SO_KEEPALIVE",
													SOCK_STRERROR(SOCK_ERRNO, sebuf, sizeof(sebuf)));
							err = 1;
						}
						else if (!setKeepalivesIdle(conn)
								 || !setKeepalivesInterval(conn)
								 || !setKeepalivesCount(conn))
							err = 1;
// src/interfaces/libpq/fe-connect.c:3395-3421
```

walreceiver 用 libpq 连主库，连接串来自 `primary_conninfo`。**所以要让 TCP keepalive 生效，得改 `primary_conninfo` 里的 `keepalives_idle` 等参数**，而不是改主库上的 GUC（主库 GUC 管的是主库**接受**的那一侧）。

三层机制的排查方向完全不同：

| 现象 | 该看哪一层 |
| --- | --- |
| 主库日志报 `terminating walsender process due to replication timeout` | 应用层，`wal_sender_timeout` |
| 备库日志报 `terminating walreceiver due to timeout` | 应用层，`wal_receiver_timeout` |
| 两端日志都干净，但 TCP 连接莫名断在中间设备上 | 传输层，TCP keepalive / 中间设备超时 |

## 怎么复现与验证

**先确认超时确实来自 keepalive。** 主库日志里搜这两条：

```shell
grep -E "terminating walsender process due to replication timeout" postgresql.log
```

备库日志里搜：

```shell
grep -E "terminating walreceiver due to timeout" postgresql.log
```

**再看两边的时间戳差。** `pg_stat_replication` 里有 `reply_time` 列（视图定义在 `src/backend/catalog/system_views.sql`）：

```sql
SELECT application_name,
       state,
       sent_lsn,
       write_lsn,
       flush_lsn,
       replay_lsn,
       reply_time,
       now() - reply_time AS reply_age
  FROM pg_stat_replication;
```

`reply_age` 持续逼近 `wal_sender_timeout` 就是危险信号。

**打开 DEBUG2 看 keepalive 收发。** walsender 侧发 keepalive 时会打 `sending replication keepalive`（`src/backend/replication/walsender.c:WalSndKeepalive`）。

备库侧处理 `'k'` 报文时会更新 `lastMsgReceiptTime`（`src/backend/replication/walreceiver.c:ProcessWalSndrMessage`）。把日志级别调到 `DEBUG2` 就能看到节奏。

**在备库上看 walreceiver 的状态。** `pg_stat_wal_receiver` 视图（`src/backend/catalog/system_views.sql`）里有 `last_msg_send_time`、`last_msg_receipt_time`、`status`、`slot_name` 这些列：

```sql
SELECT status, sender_host, sender_port, slot_name,
       last_msg_send_time, last_msg_receipt_time,
       latest_end_lsn, latest_end_time
  FROM pg_stat_wal_receiver;
```

`status = streaming` 才算正常。

**用 gdb 直接看 walsender 的静态变量。** `last_reply_timestamp` 和 `last_processing` 是文件级静态变量，符号在：

```shell
gdb -p <walsender_pid> -batch \
  -ex 'p last_reply_timestamp' \
  -ex 'p last_processing' \
  -ex 'p wal_sender_timeout'
```

两个时间戳一减，就是「距上次收到备库回复过了多久」。这个差值逼近 `wal_sender_timeout` 时，拆链就快到了。

**确认 socket 层没有丢包。** 用 `tcpdump` 看 keepalive 报文和 RST：

```shell
tcpdump -i any -n 'port 5432 and (tcp[tcpflags] & tcp-rst != 0)'
```

## 取舍与代价

**调大 `wal_sender_timeout` 是最简单的办法，但它有代价。** 备库真挂了的话，拆链会推迟同样长的时间，备库上的连接也一直占着 `max_wal_senders` 的一个名额。对备库数量多的集群，这是实打实的资源占用。

**备库侧先超时其实是好事。** 备库的 `wal_receiver_timeout` 一旦触发，备库主动断开并重连；主库的 `wal_sender_timeout` 触发则是主库单方面断链。前者对应用层更友好。所以常见做法是让 `wal_receiver_timeout` 略大于 `wal_sender_timeout`，让**备库先动**，主库最后才拆。

对比一下两种配法：

| 配置 | 主库先断还是备库先断 | 适用场景 |
| --- | --- | --- |
| `wal_sender_timeout` < `wal_receiver_timeout` | 主库先断 | 想让主库快速释放 walsender 名额 |
| `wal_receiver_timeout` < `wal_sender_timeout` | 备库先断（推荐） | 备库能自主重连、想减少主库侧资源占用 |

**`wal_receiver_status_interval` 调小能缩短故障发现时间，但增加报文量。** 它默认 10 秒。备库要主动回报状态时会带上写/刷/回放位置，间隔调到 1 秒意味着报文频率涨 10 倍。

**关掉超时是危险选项。** `wal_sender_timeout = 0` 会让 `WalSndCheckTimeOut()` 直接跳过判定（`src/backend/replication/walsender.c:WalSndCheckTimeOut` 的 `wal_sender_timeout > 0` 条件）。

好处是拆链彻底消失，坏处是**备库真死掉时主库会一直挂着这条连接**，WAL 会持续堆积直到磁盘满。

可以用 `wal_sender_timeout=0` 配 `idle_replication_slot_timeout` 或复制槽监控来代替，但那时你要自己承担检测责任。

**TCP keepalive 不是替代品。** 它探测的是连接可达性，探测周期通常是小时级（系统默认 `tcp_keepalives_idle` 往往是 7200 秒）。它解决不了「连接还在但数据传不动」的场景。

## 坑与校验

1. **`wal_sender_timeout` 是 `PGC_USERSET`，能改，但要小心。** GUC 定义在 `src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`，默认 60000 毫秒。它是**每个 walsender 连接各自生效**的，不同连接可以有不同值——所以「改了参数没用」往往是改在了没生效的那个实例上。

2. **`wal_receiver_timeout` 和 `wal_receiver_status_interval` 是 `PGC_SIGHUP`**，改完要 `pg_ctl reload`，不用重启（`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`）。

3. **备库端的 GUC 改错地方是最常见的坑。** `wal_receiver_timeout` 要改在**备库**上（它是备库的 walreceiver 读的），改在主库上没有任何作用。

4. **别把 `wal_receiver_timeout` 设成 0 之外的小值。** 设成 0 是「禁用超时」（`WalRcvComputeNextWakeup()` 里 `wal_receiver_timeout <= 0` 时把时刻设成 `TIMESTAMP_INFINITY`）。设成比如 5000 毫秒则会在网络稍有抖动时直接 `ereport(ERROR)` 断链，比默认值危险得多。

5. **`hot_standby_feedback` 影响 `WALRCV_WAKEUP_HSFEEDBACK` 的计算。** 它是 `PGC_SIGHUP`（`src/backend/utils/misc/guc_tables.c:ConfigureNamesBool`），默认 `false`。关掉它时 `WALRCV_WAKEUP_HSFEEDBACK` 被设成 `TIMESTAMP_INFINITY`，备库不再主动发 hot standby feedback。

6. **`waiting_for_ping_response` 会抑制重复 ping。** 主库发出要求回复的 keepalive 后，这个标志置真（`src/backend/replication/walsender.c:WalSndKeepalive`），在收到回复前 `WalSndKeepaliveIfNecessary()` 会直接 return（`src/backend/replication/walsender.c:WalSndKeepaliveIfNecessary`）。所以**一轮超时判定里只会发一次主动 ping**，不会变成 ping 风暴。

7. **大 WAL 报文会放大写盘延迟。** walreceiver 写 WAL 是同步 `pg_pwrite`（`src/backend/replication/walreceiver.c:XLogWalRcvWrite`），循环结束后还要 `fsync`。备库磁盘慢时，这两段延迟直接吃掉心跳窗口。排查时先看备库的 `pg_stat_io` 里 WAL 写的耗时。

8. **确认复制槽没有卡住。** 主库上 `pg_replication_slots` 的 `wal_status` 列如果长期是 `reserved` 或 `extended`，说明备库很久没推进了。用 `pg_stat_replication_slots` 配合 `pg_replication_slots` 一起看。

9. **`wal_sender_timeout` 超时的日志是 `COMMERROR`，不是 `FATAL`。** 错误文本是 `terminating walsender process due to replication timeout`，而且源码注释明确说 *we don't send the error message to the standby*（`src/backend/replication/walsender.c:WalSndCheckTimeOut`）——所以**备库侧看不到这个错误**，只看到连接被断。别因为备库日志「什么错都没有」就以为备库没问题。

10. **`wal_sender_timeout` 和 `wal_receiver_timeout` 不是同一个量纲上的对称设计。** 主库侧判的是「距上次**收到备库回复**」，备库侧判的是「距上次**收到主库任何东西**」。语义不同，调参时别拿同一个值往两边套。

## 小结

PG 18 的流复制保活是三层：主库的 `wal_sender_timeout` 等备库回话、备库的 `wal_receiver_timeout` 等主库说话、TCP 栈的 keepalive 探连接活性。

原文描述的「walreceiver 忙于处理数据报文时回不了心跳」，根因在 `src/backend/replication/walreceiver.c:WalReceiverMain` 那个收包循环：它在 socket 一直有数据可读时不会退出，而写 WAL 是同步的。

PG 18 的缓解手段是 `'k'` 报文在循环体内被即时处理，主库主动 ping（`WalSndKeepalive(true, ...)`）能穿透堆积的 WAL 数据。

排查这类问题的顺序是：先看主库日志有没有 `terminating walsender process due to replication timeout`，再看 `pg_stat_replication` 的 `reply_time` 落后多少，最后用 gdb 看 `last_reply_timestamp` 和 `last_processing` 的差值。

调参上优先让 `wal_receiver_timeout` 略小于 `wal_sender_timeout`，让备库先断先重连，而不是把两边都放大。
