---
description: "walreceiver 是备库上拉取 WAL 的独立进程。本文对着 PG 18.7 源码讲清它怎么被 startup 拉起、怎么从 socket 里抠出 WAL 与心跳、write/flush/apply 三个位置怎么算，以及保活超时该怎么观察和验证。"
---
# pg_walreceiver

walreceiver 是备库上那个专门负责「拉 WAL」的进程。它不 redo、也不回放，只做一件事：拿着主库的连接，把 WAL 字节流从 socket 里读出来落到本地的 `pg_wal`，同时把自己的进度回报给主库。

本文针对 **PostgreSQL 18.x**（源码 `REL_18_7`，commit `f5c41f6`），下面出现的每个行号都对着这棵树核过。范围限定在**物理流复制**这一条链路；逻辑复制的解码进程是另一套进程、另一套协议，不在本文范围内。

## 启动流程

### 启动receiver进程

```mermaid
graph TB
main-->PostmasterMain-->StartChildProcess-->fork_process-->AuxiliaryProcessMain-->WalReceiverMain
```

先说清楚「谁喊它起来」。walreceiver 不是自己冒出来的：startup 进程在归档回放追不上、需要改从流复制拿 WAL 时，调 `RequestXLogStreaming()`，把起始 LSN、时间线、连接串、槽名写进共享内存 `WalRcvData`，然后给 postmaster 发一个 `PMSIGNAL_START_WALRECEIVER` 信号。

postmaster 收到信号只是置个标志位，真正 fork 发生在 postmaster 主循环里：

```c
// src/backend/postmaster/postmaster.c:3799-3803
	if (CheckPostmasterSignal(PMSIGNAL_START_WALRECEIVER))
	{
		/* Startup Process wants us to start the walreceiver process. */
		WalReceiverRequested = true;
	}
```

标志位什么时候被消费？就在 `PMState` 状态机跑到 `PM_STARTUP` / `PM_RECOVERY` / `PM_HOT_STANDBY` 的分支里：

```c
// src/backend/postmaster/postmaster.c:3370-3382
	if (WalReceiverRequested)
	{
		if (WalReceiverPMChild == NULL &&
			(pmState == PM_STARTUP || pmState == PM_RECOVERY ||
			 pmState == PM_HOT_STANDBY) &&
			Shutdown <= SmartShutdown)
		{
			WalReceiverPMChild = StartChildProcess(B_WAL_RECEIVER);
			if (WalReceiverPMChild != 0)
				WalReceiverRequested = false;
			/* else leave the flag set, so we'll try again later */
		}
	}
```

注意这里 `WalReceiverPMChild == NULL` 这个前提：只要上一个 walreceiver 还没被回收，postmaster 就不再拉新的。源码注释解释了为什么宁可多拉一个也不漏拉——信号可能比 `waitpid` 先到。

`RequestXLogStreaming()` 本身不 fork，只往共享内存里塞参数：

```c
// src/backend/replication/walreceiverfuncs.c:246-261
RequestXLogStreaming(TimeLineID tli, XLogRecPtr recptr, const char *conninfo,
					 const char *slotname, bool create_temp_slot)
{
	WalRcvData *walrcv = WalRcv;
	bool		launch = false;
	pg_time_t	now = (pg_time_t) time(NULL);
	ProcNumber	walrcv_proc;

	/*
	 * We always start at the beginning of the segment. That prevents a broken
	 * segment (i.e., with no records in the first half of a segment) from
	 * being created by XLOG streaming, which might cause trouble later on if
	 * the segment is e.g archived.
	 */
	if (XLogSegmentOffset(recptr, wal_segment_size) != 0)
		recptr -= XLogSegmentOffset(recptr, wal_segment_size);
```

「总是从段首开始」这一条是有讲究的：流复制写出来的是整个段文件，如果从段中间开始写，段的前半截就是空的，将来归档或者被别的节点读到会出问题。

### 连接主库

```mermaid
graph TB
WalReceiverMain-->walrcv_connect-->libpqrcv_connect
```

PG 18 这里有个容易被旧资料带偏的变化：**libpq 相关实现已经不在 `walreceiverfuncs.c` 里了**。

（原文写的是 `walreceiverfuncs.c` 里的 `walrcv_connect` 与 `walrcv_identify_system`，PG 18 里其实是 `src/backend/replication/libpqwalreceiver/libpqwalreceiver.c`，通过动态加载 + 函数指针表接进来。）

walreceiver 启动后第一件事是把这个模块 `load_file` 进来：

```c
// src/backend/replication/walreceiver.c:272-275
	/* Load the libpq-specific functions */
	load_file("libpqwalreceiver", false);
	if (WalReceiverFunctions == NULL)
		elog(ERROR, "libpqwalreceiver didn't initialize correctly");
```

接进来的是一张函数指针表，`walrcv_connect` 只是其中一项：

```c
// src/backend/replication/libpqwalreceiver/libpqwalreceiver.c:99-117
static WalReceiverFunctionsType PQWalReceiverFunctions = {
	.walrcv_connect = libpqrcv_connect,
	.walrcv_check_conninfo = libpqrcv_check_conninfo,
	.walrcv_get_conninfo = libpqrcv_get_conninfo,
	.walrcv_get_senderinfo = libpqrcv_get_senderinfo,
	.walrcv_identify_system = libpqrcv_identify_system,
	.walrcv_server_version = libpqrcv_server_version,
	.walrcv_readtimelinehistoryfile = libpqrcv_readtimelinehistoryfile,
	.walrcv_startstreaming = libpqrcv_startstreaming,
	.walrcv_endstreaming = libpqrcv_endstreaming,
	.walrcv_receive = libpqrcv_receive,
	.walrcv_send = libpqrcv_send,
	.walrcv_create_slot = libpqrcv_create_slot,
	.walrcv_alter_slot = libpqrcv_alter_slot,
	.walrcv_get_dbname_from_conninfo = libpqrcv_get_dbname_from_conninfo,
	.walrcv_get_backend_pid = libpqrcv_get_backend_pid,
	.walrcv_exec = libpqrcv_exec,
	.walrcv_disconnect = libpqrcv_disconnect
};
```

业务代码里调 `walrcv_connect(...)`，实际被 `src/include/replication/walreceiver.h:walrcv_connect` 的宏改写成了 `WalReceiverFunctions->walrcv_connect(...)`。这么绕一层，是为了不让 server 直接链 libpq——后端进程不需要它。

真正建连的地方：

```c
// src/backend/replication/walreceiver.c:280-287
	/* Establish the connection to the primary for XLOG streaming */
	appname = cluster_name[0] ? cluster_name : "walreceiver";
	wrconn = walrcv_connect(conninfo, true, false, false, appname, &err);
	if (!wrconn)
		ereport(ERROR,
				(errcode(ERRCODE_CONNECTION_FAILURE),
				 errmsg("streaming replication receiver \"%s\" could not connect to the primary server: %s",
						appname, err)));
```

`appname` 这个变量名有点误导：它最终是传给 libpq 的 `fallback_application_name`，所以 **`primary_conninfo` 里显式写的 `application_name` 优先级更高**。这一点直接决定了 `synchronous_standby_names` 能不能匹配上这个备库。

建连之后还要做一次身份核对：`walrcv_identify_system()` 拿主库的 system identifier 和本机比对，不一致直接报错退出。这一步挡住的是「把备库接到了另一个集群」这种最容易被忽略的接线错误。

## wal_receiver整体流程

wal_receiver整体流程由三层循环组成，第一层循环使用launch机制，第二层和第三层则使用`for(;;)`实现。

PG 18 里这三层的行号是确定的：

| 层次 | 位置 | 职责 |
| --- | --- | --- |
| 第一层 | `src/backend/replication/walreceiver.c:WalReceiverMain` | 断线后重连并等待 startup 给新起点 |
| 第二层 | 同上 | 一次流复制的完整生命周期 |
| 第三层 | 同上 | 把 socket 里的数据一条条抠出来 |

需要订正原文的一处描述：原文说「第一层循环是控制循环，负责挂起和监听 socket 是否有数据到来」，但在 PG 18 里，**挂起与监听 socket 发生在第三层循环末尾**的 `WaitLatchOrSocket()` 里（`src/backend/replication/walreceiver.c:WalReceiverMain`）。

第一层真正干的是「重连 + 等新指令」，等指令靠的是 `WalRcvWaitForStartPosition()`（`src/backend/replication/walreceiver.c:WalRcvWaitForStartPosition`）。

第三层为什么必须存在？因为一次 `walrcv_receive()` 返回的往往只是一条 COPY 报文，而 socket buffer 里可能还压着好几条。必须把 buffer 抽干，才能进入后面的 flush 和 nap 逻辑。

### wal数据接收流程

```mermaid
graph TB
loop-->walrcv_receive-->XLogWalRcvProcessMsg-->ProcessWalSndrMessage-->|收到wal数据|XLogWalRcvWrite-->pg_pwrite-->loop
ProcessWalSndrMessage-->|收到心跳|XLogWalRcvSendReply-->loop
```

1. wal数据接收在walreceiver的第三层循环，通过循环调用`walrcv_receive`收取数据，当返回的数据长度小于等于0时退出；其中等于0时表示没有数据，小于0表示收包遇到错误；

   原文贴的这段循环来自更老的 PG 版本，里面用的 `last_recv_timestamp`、`ping_sent` 两个变量在 PG 18 里已经不存在了（超时改由 `WalRcvComputeNextWakeup()` 统一算）。PG 18 的实际代码是：

   ```c
   // src/backend/replication/walreceiver.c:538-566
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
   ```

   `len` 的三态语义没变：`> 0` 是拿到一条报文，`== 0` 是「暂时没有数据，去 nap」，`< 0` 是主库那边把 COPY 流关了。

2. 当收到数据后，会根据报文的第一个字节区分wal数据和心跳，并进行区别处理；

   `'w'` 是 WAL 报文，头部是三个 int64：数据起始 LSN、walEnd、发包时间：

   ```c
   // src/backend/replication/walreceiver.c:913-935
   	switch (type)
   	{
   		case 'w':				/* WAL records */
   			{
   				StringInfoData incoming_message;
   
   				hdrlen = sizeof(int64) + sizeof(int64) + sizeof(int64);
   				if (len < hdrlen)
   					ereport(ERROR,
   							(errcode(ERRCODE_PROTOCOL_VIOLATION),
   							 errmsg_internal("invalid WAL message received from primary")));
   
   				/* initialize a StringInfo with the given buffer */
   				initReadOnlyStringInfo(&incoming_message, buf, hdrlen);
   
   				/* read the fields */
   				dataStart = pq_getmsgint64(&incoming_message);
   				walEnd = pq_getmsgint64(&incoming_message);
   				sendTime = pq_getmsgint64(&incoming_message);
   				ProcessWalSndrMessage(walEnd, sendTime);
   
   				buf += hdrlen;
   				len -= hdrlen;
   ```

   原文贴的是 `appendBinaryStringInfo(&incoming_message, buf, hdrlen)`，PG 18 改成了 `initReadOnlyStringInfo()`——因为头部字段是**直接引用**调用方 buffer 的只读视图，不是拷贝，解析完立刻消费，省一次 memcpy。

   `'k'` 是心跳报文，头部是两个 int64 加一个字节（要不要回包）：

   ```c
   // src/backend/replication/walreceiver.c:936-963
   				XLogWalRcvWrite(buf, len, dataStart, tli);
   				break;
   			}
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
   ```

   如果是wal报文，则进行写入；如果是心跳报文需要进一步读取报文的最后一个字节是否为1，为1表示需要回复心跳报文。

   注意 `'w'` 报文里的 `sendTime` 是**主库发包时刻**，`ProcessWalSndrMessage()` 拿它跟本地收包时刻相减，得到的就是这条链路的单向传输延迟，DEBUG2 日志里会打出来。

3. 当一次数据收取结束后（socket的buffer中没有数据），此时walreceiver也需要进行回复，通知walsender收到了数据；

   ```c
   // src/backend/replication/walreceiver.c:568-569
   				/* Let the primary know that we received some data. */
   				XLogWalRcvSendReply(false, false);
   ```

   这个 `'r'` 报文是备库向主库汇报进度的地方，也是同步复制的握手基础：

   ```c
   // src/backend/replication/walreceiver.c:1213-1224
   	/* Construct a new message */
   	writePtr = LogstreamResult.Write;
   	flushPtr = LogstreamResult.Flush;
   	applyPtr = GetXLogReplayRecPtr(NULL);
   
   	resetStringInfo(&reply_message);
   	pq_sendbyte(&reply_message, 'r');
   	pq_sendint64(&reply_message, writePtr);
   	pq_sendint64(&reply_message, flushPtr);
   	pq_sendint64(&reply_message, applyPtr);
   	pq_sendint64(&reply_message, GetCurrentTimestamp());
   	pq_sendbyte(&reply_message, requestReply ? 1 : 0);
   ```

   一次报文把 write / flush / apply 三个位置全报上去，主库才能按 `synchronous_commit` 的档位挑对应的那一个去唤醒等待中的 backend。

4. 同时如果写入了数据，需要将数据flush到磁盘

   ```c
   // src/backend/replication/walreceiver.c:571-576
   				/*
   				 * If we've written some records, flush them to disk and
   				 * let the startup process and primary server know about
   				 * them.
   				 */
   				XLogWalRcvFlush(false, startpointTLI);
   ```

## 三个位置：write / flush / apply

这三个词在流复制里到处出现，含义必须分清，否则后面算同步复制时一定会错。

| 位置 | 在备库代表什么 | 谁能推进它 |
| --- | --- | --- |
| write | WAL 字节已经 `pg_pwrite` 进 `pg_wal` 段文件（可能还在 page cache） | `XLogWalRcvWrite()`，见 `src/backend/replication/walreceiver.c:XLogWalRcvWrite` |
| flush | 已经 `fsync` 到盘，掉电不丢 | `XLogWalRcvFlush()`，见 `src/backend/replication/walreceiver.c:XLogWalRcvFlush` |
| apply | startup 进程已经 redo 完，数据可见 | `GetXLogReplayRecPtr()`，由 startup 进程推进 |

关键差别在 flush：只有 flush 之后的数据，主库重启才一定还能给备库补上；write 位置的数据在主库 crash 后可能已经从 `pg_wal` 里被清掉了。

还有一个 PG 18 才有的细节：`XLogWalRcvWrite()` 写完之后额外更新了 `WalRcv->writtenUpto`（`src/backend/replication/walreceiver.c:XLogWalRcvWrite`），这是一个 `pg_atomic_uint64`，**不需要拿 spinlock 就能读**。

flush 位置则相反，要走 `walrcv->mutex` 更新 `flushedUpto`。这个区分对「备库还没 fsync，但主库已经看到 write 位置」的场景有直接影响。

## 保活与超时

walreceiver 有两个 GUC 撑着不让它静默死掉：

```c
// src/backend/utils/misc/guc_tables.c:2317-2337
	{
		{"wal_receiver_status_interval", PGC_SIGHUP, REPLICATION_STANDBY,
			gettext_noop("Sets the maximum interval between WAL receiver status reports to the sending server."),
			NULL,
			GUC_UNIT_S
		},
		&wal_receiver_status_interval,
		10, 0, INT_MAX / 1000,
		NULL, NULL, NULL
	},

	{
		{"wal_receiver_timeout", PGC_SIGHUP, REPLICATION_STANDBY,
			gettext_noop("Sets the maximum wait time to receive data from the sending server."),
			gettext_noop("0 disables the timeout."),
			GUC_UNIT_MS
		},
		&wal_receiver_timeout,
		60 * 1000, 0, INT_MAX,
		NULL, NULL, NULL
	},
```

默认值：`wal_receiver_status_interval = 10` 秒，`wal_receiver_timeout = 60` 秒。两个都是 `PGC_SIGHUP`，改完要 `pg_reload_conf()`，且只能在**备库**的 `postgresql.conf` 里设（`REPLICATION_STANDBY` 上下文）。

四个唤醒理由由一个统一的状态机算出来：

```c
// src/backend/replication/walreceiver.c:1394-1425
static void
WalRcvComputeNextWakeup(WalRcvWakeupReason reason, TimestampTz now)
{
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
}
```

四个理由分别是：到点就自杀（TERMINATE）、到点就 ping 主库要个回复（PING，**半个 timeout** 就发，留出一次 RTT 的余量）、发 hot standby feedback（HSFEEDBACK）、发常规状态回报（REPLY）。

TERMINATE 触发时的报错是 `terminating walreceiver due to timeout`，这条日志是排查「备库反复断连」的第一现场。

## 怎么观察与验证

最直接的是 `pg_stat_wal_receiver` 视图：

```sql
-- src/backend/catalog/system_views.sql:945-963
CREATE VIEW pg_stat_wal_receiver AS
    SELECT
            s.pid,
            s.status,
            s.receive_start_lsn,
            s.receive_start_tli,
            s.written_lsn,
            s.flushed_lsn,
            s.received_tli,
            s.last_msg_send_time,
            s.last_msg_receipt_time,
            s.latest_end_lsn,
            s.latest_end_time,
            s.slot_name,
            s.sender_host,
            s.sender_port,
            s.conninfo
    FROM pg_stat_get_wal_receiver() s
    WHERE s.pid IS NOT NULL;
```

可复现的观察步骤：

```shell
# 备库：看 walreceiver 是否活着、进度是否在推进
psql -c "SELECT pid, status, written_lsn, flushed_lsn, latest_end_lsn,
                last_msg_send_time, last_msg_receipt_time, slot_name
         FROM pg_stat_wal_receiver;"

# 备库：确认 GUC 的实际生效值（注意 wal_receiver_timeout 单位是毫秒）
psql -c "SELECT name, setting, unit, context
         FROM pg_settings
         WHERE name IN ('wal_receiver_timeout','wal_receiver_status_interval',
                        'hot_standby_feedback','primary_conninfo','primary_slot_name');"

# 主库：看这个 walsender 是不是同步备库，以及三个 LSN 的差距
psql -c "SELECT application_name, state, sync_state, sync_priority,
                sent_lsn, write_lsn, flush_lsn, replay_lsn,
                write_lag, flush_lag, replay_lag
         FROM pg_stat_replication;"
```

1. 在备库上 `SELECT * FROM pg_stat_wal_receiver;`，看 `written_lsn` 和 `flushed_lsn` 是否在推进。两者长时间相等说明备库很闲（或者 `fsync` 很快）；`written_lsn` 一直领先 `flushed_lsn` 且差距变大，说明备库磁盘扛不住了。

2. 对比 `latest_end_lsn`（主库声称已经产生到的位置）和 `flushed_lsn`（备库已经落盘的位置）。两者之差就是复制延迟的粗略量级。

3. 看 `last_msg_send_time` 与 `last_msg_receipt_time`：`receipt_time` 是备库收到主库报文的时刻，`send_time` 是主库发报文的时刻。两者之差是单向网络延迟；如果它长期接近 `wal_receiver_timeout / 2`，说明链路已经贴着超时线在跑。

4. 主库上看 `pg_stat_replication` 的 `write_lsn` / `flush_lsn` / `replay_lsn` 三列，分别对应备库回报的 write / flush / apply。`sync_state` 列显示这个 walsender 是不是同步备库。

5. 开 `log_min_messages = debug2` 后，walreceiver 会打 `sending write %X/%X flush %X/%X apply %X/%X`，能逐条看到回报报文的内容。

6. `ps` 里 walreceiver 的进程标题会显示 `streaming X/X`（`src/backend/replication/walreceiver.c:XLogWalRcvFlush`），一眼看出进度。

## 取舍与代价

**`wal_receiver_timeout` 调小 vs 调大**。调小（比如 10 秒）能让故障暴露更快，但一次网络抖动、一次主库 checkpoint 卡顿就可能把备库踢下线，重连又要重新建连、重新 IDENTIFY_SYSTEM、重新 START_REPLICATION。

调大（比如 300 秒）则会让「备库其实已经死了」这件事被掩盖很久，主库这边 `pg_stat_replication` 里的行还挂着，监控看不出来。

**`wal_receiver_status_interval` 调大 vs 调小**。这个值直接决定备库多久回报一次进度。它太小（比如 1 秒）时，`'r'` 报文频率变高，主库 walsender 的 CPU 开销上去了；太大（比如 60 秒）时，主库看到的复制延迟就变成分钟级的粗粒度，监控和告警都会失真。

**TCP keepalive vs `wal_receiver_timeout`**。这是两套独立的机制：TCP keepalive 探测的是「TCP 连接还在不在」，`wal_receiver_timeout` 探测的是「这条复制链路还有没有业务流量」。

链路卡死但 TCP 没断（比如中间设备黑洞了业务流量）时，keepalive 毫无作用，只有 `wal_receiver_timeout` 能把它救下来。反过来，连接真的断了的话 keepalive 会更快发现。

**`hot_standby_feedback` 开还是关**。这个参数不在 walreceiver 的 GUC 表里，但它决定了 `WALRCV_WAKEUP_HSFEEDBACK` 会不会被调度：关掉之后备库不再向主库反馈 `xmin`，主库的 vacuum 就不敢清理旧快照，可能导致主库表膨胀；开着则备库上的长查询会把主库的 vacuum 卡住。

**用不用复制槽**。带槽的好处是主库不会把备库还没收到的 WAL 删掉；代价是主库的 `pg_wal` 会一直涨，直到备库追上或者槽被 drop。不带槽则主库可以随意回收，备库一旦掉线超过 `wal_keep_size` 就只能靠归档或者重新做基础备份。选哪个取决于你对「备库掉线后还能不能自动追回」的容忍度。

## 常见坑

**`application_name` 对不上导致同步复制不生效**。`synchronous_standby_names = 'standby1'` 要求备库的 `application_name` 恰好是 `standby1`。

walreceiver 传的只是 `fallback_application_name`（`cluster_name` 或字面量 `"walreceiver"`），所以必须自己在 `primary_conninfo` 里写 `application_name=standby1`。

写错的话，主库 `pg_stat_replication` 里这行的 `sync_state` 会是 `async`，`synchronous_commit = on` 形同虚设。

**上游还没追上来时的等待**。级联复制里，下游备库的起点可能已经超过上游主库的 flush 位置，这时不能直接 START_REPLICATION。

PG 18 在 `src/backend/replication/walreceiver.c:WalReceiverMain` 起处理了这种情况：等上游追上来，并受 `wal_receiver_timeout` 约束，超时就报 `terminating walreceiver due to timeout while waiting for upstream to catch up`。

**临时复制槽的名字**。`primary_slot_name` 没配但开了 `wal_receiver_create_temp_slot` 时，walreceiver 会自己建一个叫 `pg_walreceiver_<pid>` 的临时槽（`src/backend/replication/walreceiver.c:WalReceiverMain`）。

这个槽随进程一起消失，所以它**不保留 WAL**——主库随时可以清理。用临时槽等于放弃了槽最主要的作用。

**以为 `pg_stat_wal_receiver` 有行就说明复制正常**。这行数据在 walreceiver 进程活着的时候一直存在，哪怕它已经卡住不再推进。必须同时看 `flushed_lsn` 是否在动。

## 小结

walreceiver 在 PG 18 里的核心机制可以拆成三段：postmaster 按标志位 fork 它，它用动态加载的 libpq 模块建连并进入三层循环，它把 WAL 写进段文件、fsync、再把 write/flush/apply 三个位置回报给主库。

`wal_receiver_timeout` 管的是「链路还有没有流量」，`wal_receiver_status_interval` 管的是「多久汇报一次进度」，`hot_standby_feedback` 管的是「要不要告诉主库我的 xmin」。

把这三个参数和 `pg_stat_wal_receiver`、`pg_stat_replication` 两张表对上，流复制接收端的行为基本就能解释清楚了。
