---
description: "复制链路是 Redis 里最绕的一段协议。本文按源码把副本连上主节点、握手、PSYNC、全量与增量、积压缓冲区、升主这一整条链路走一遍，并标出这棵树相对 7.x 多出来的东西。"
---

# 复制链路：从 PSYNC 到增量

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 把副本连上主节点之后的整条链路拆开：握手状态机、REPLCONF 的能力协商、PSYNC 与 replication ID 的语义、全量同步的两种形态、增量流怎么编码和分发、积压缓冲区的结构与回收、副本怎么升主，以及这棵树新加的 RDB channel 复制、复制流压缩和原子槽位迁移。 | 2026-12-04 |

> 这一章回答六个问题：
> 1. 副本连上主节点之后，握手到底按什么顺序走？状态机在哪儿？
> 2. `REPLCONF` 都有哪些选项，主节点拿它们做什么？
> 3. `PSYNC <replid> <offset>` 的两个参数是什么语义？什么情况下主节点会拒绝部分重同步？
> 4. 全量同步的 RDB 走磁盘还是走 socket？diskless 到底「less」了什么？
> 5. 增量同步的字节从哪来、怎么编码、怎么发出去？积压缓冲区是什么结构？
> 6. 这棵树相对 7.x，复制链路上多了哪些东西？
>
> 本文不讨论：RDB 与 AOF 的持久化细节（见 11 章）、
> Redis Cluster 的槽位划分与故障检测（见 13 章）、
> Sentinel 与集群 HA 的选主流程（见 14 章）。
>
> 本文所有行号基于 `/work/ai/cwork/redis`，分支 `unstable`，
> `git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55f`，
> 核对时间：2026-12-04。
>
> **版本号为什么是 `255.255.255`**：`src/version.h:REDIS_VERSION` 是 unstable 分支的占位符，
> 真实发布号在切稳定分支时人工改写。认准 `git describe --tags` 的结果，
> 别拿 `INFO` 里的 `redis_version` 当版本。

## 12.1 复制是什么：两个角色，三段流程

Redis 的复制是**单向**的：实例要么是主节点（master），要么是副本（replica）。
副本只读；主节点每执行一次写，就翻译成一份字节流推给所有副本。
角色判定看 `server.masterhost` 是否为空：

```c
// src/server.c:7237-7240
        info = sdscatprintf(info,
            "# Replication\r\n"
            "role:%s\r\n",
            server.masterhost == NULL ? "master" : "slave");
```

挂上来的副本客户端带 `CLIENT_SLAVE` 标志（`src/server.h:CLIENT_SLAVE`），
主节点遍历 `server.slaves` 链表时据此判断。

| 阶段 | 谁主导 | 走什么 | 本章小节 |
| --- | --- | --- | --- |
| 建立连接 | 副本 | TCP connect | 12.2 |
| 握手协商 | 副本 | PING / AUTH / REPLCONF | 12.2、12.3 |
| 传数据 | 主节点 | PSYNC 之后是数据流 | 12.4 – 12.7 |

握手全部在 `syncWithMaster()`（`src/replication.c:syncWithMaster`）里，是副本侧的一个状态机；
主节点侧对应 `syncCommand()`（`src/replication.c:syncCommand`）。

**贯穿全章的一个事实**：复制是**异步**的。主节点写完就返回客户端，不等副本确认。
副本何时追上，是另一套机制（`WAIT`、`REPLCONF ACK`），12.11 单独讲。

## 12.2 握手：repl_state 状态机

副本连上主节点后不会立刻发 PSYNC。先确认「对面是活的、我是谁、我有什么能力」。
这个过程由 `server.repl_state` 驱动，是一个**有序**的枚举：

```c
// src/server.h:574-591
    REPL_STATE_NONE = 0,            /* No active replication */
    REPL_STATE_CONNECT,             /* Must connect to master */
    REPL_STATE_CONNECTING,          /* Connecting to master */
    /* --- Handshake states, must be ordered --- */
    REPL_STATE_RECEIVE_PING_REPLY,  /* Wait for PING reply */
    REPL_STATE_SEND_HANDSHAKE,      /* Send handshake sequence to master */
    REPL_STATE_RECEIVE_AUTH_REPLY,  /* Wait for AUTH reply */
    REPL_STATE_RECEIVE_PORT_REPLY,  /* Wait for REPLCONF reply */
    REPL_STATE_RECEIVE_IP_REPLY,    /* Wait for REPLCONF reply */
    REPL_STATE_RECEIVE_REQ_REPLY,   /* Wait for REPLCONF reply */
    REPL_STATE_RECEIVE_CLIENT_COMP, /* Wait for CLIENT_COMP reply */
    REPL_STATE_RECEIVE_CAPA_REPLY,  /* Wait for REPLCONF reply */
    REPL_STATE_SEND_PSYNC,          /* Send PSYNC */
    REPL_STATE_RECEIVE_PSYNC_REPLY, /* Wait for PSYNC reply */
    /* --- End of handshake states --- */
    REPL_STATE_TRANSFER,        /* Receiving .rdb from master */
    REPL_STATE_CONNECTED,       /* Connected to master */
} repl_state;
```

枚举的顺序不是随便排的。`slaveIsInHandshakeState()`（`src/replication.c:slaveIsInHandshakeState`）
靠**数值区间**判断「当前还在握手中」：下界 `REPL_STATE_RECEIVE_PING_REPLY`，
上界 `REPL_STATE_RECEIVE_PSYNC_REPLY`。所以往枚举中间插状态是安全的，
但只能插在这两个之间。`replicationCron()` 的超时判断直接依赖这个区间
（`src/replication.c:replicationCron`）：握手阶段超过 `repl-timeout` 就断开重连。

第一个动作是 PING。副本发完 PING 就把状态推进到「等 PONG」：

```c
// src/replication.c:3191-3198
        connSetReadHandler(conn, syncWithMaster);
        connSetWriteHandler(conn, NULL);
        server.repl_state = REPL_STATE_RECEIVE_PING_REPLY;
        /* Send the PING, don't check for errors at all, we have the timeout
         * that will take care about this. */
        err = sendCommand(conn,"PING",NULL);
        if (err) goto write_error;
        return;
```

拿到 PONG 之后进 `REPL_STATE_SEND_HANDSHAKE`，一口气把 AUTH、REPLCONF 全发出去。

**握手为什么先发 PING？** 不是保活（保活是主节点定期 ping 副本，见 12.11），
而是为了**确认对端真在按协议应答**。非阻塞 connect 之后 socket 可能「连上了但对端
马上要关」，发个 PING 打一发能立刻暴露问题。

## 12.3 REPLCONF：副本向主节点报什么

`REPLCONF` 是握手阶段唯一的信息交换命令，形式是**键值对**。
`replconfCommand()`（`src/replication.c:replconfCommand`）先检查参数个数必须是奇数，
保证每个选项都有对应的值：

```c
// src/replication.c:1491-1494
    if ((c->argc % 2) == 0) {
        /* Number of arguments must be odd to make sure that every
         * option has a corresponding value. */
        addReplyErrorObject(c,shared.syntaxerr);
```

副本侧先报端口，好让主节点的 INFO 能列出副本地址（`src/replication.c:syncWithMaster`）；
`ip-address` 只在配了 `replica-announce-ip` 时才发（`src/config.c:static_configs`），
典型场景是副本在 NAT 后面，需要向主节点报真实可达地址。

紧接着是能力声明：

```c
// src/replication.c:3292-3300
        /* Inform the master of our (slave) capabilities.
         *
         * EOF: supports EOF-style RDB transfer for diskless replication.
         * PSYNC2: supports PSYNC v2, so understands +CONTINUE <new repl ID>.
         *
         * The master will ignore capabilities it does not understand. */
        err = sendCommand(conn,"REPLCONF",
                          "capa","eof","capa","psync2",
                          server.repl_rdb_channel ? "capa" : NULL, "rdb-channel-repl", NULL);
```

最后那个三元的怪写法值得看一眼：`server.repl_rdb_channel` 为真时参数列表是
`capa rdb-channel-repl`；为假时 `NULL` 把后面的 `rdb-channel-repl` 一起吞掉——
`sendCommand` 遇 NULL 就停止拼参数。

主节点侧解析 `capa` 的那段：

```c
// src/replication.c:1517-1522
        } else if (!strcasecmp(c->argv[j]->ptr,"capa")) {
            /* Ignore capabilities not understood by this master. */
            if (!strcasecmp(c->argv[j+1]->ptr,"eof"))
                c->slave_capa |= SLAVE_CAPA_EOF;
            else if (!strcasecmp(c->argv[j+1]->ptr,"psync2"))
                c->slave_capa |= SLAVE_CAPA_PSYNC2;
```

**主节点会忽略自己不认识的 capa**（注释写得很明确）。这让新旧版本可以互通：
老副本不会发 `rdb-channel-repl`，新主节点自然不会启用 RDB channel 模式。

**`capa` 是能力（我支持什么），`req` 是要求（我想要什么）**。
两个位掩码存在副本客户端的 `c->slave_capa` 和 `c->slave_req`
（`src/server.h:replid`）。能力位是 `SLAVE_CAPA_EOF`、`SLAVE_CAPA_PSYNC2`、
`SLAVE_CAPA_RDB_CHANNEL_REPL`（`src/server.h:SLAVE_CAPA_NONE`）；请求位多了
`SLAVE_REQ_RDB_CHANNEL`、`SLAVE_REQ_RDB_NO_COMPRESS`、`SLAVE_REQ_RDB_NO_CHECKSUM`
（`src/server.h:SLAVE_REQ_NONE`）。

后两个是**新加的**，`src/server.h:SLAVE_REQ_NONE` 的注释特意说明它们是「hint 而不是硬性
要求」——副本不落盘时，压缩和校验和就是纯粹的 CPU 开销，所以请求关掉：

```c
// src/replication.c:3271-3277
        no_compress_checksum = 0;
        if (useDisklessLoad()) {
            no_compress_checksum = 1;
            err = sendCommand(conn, "REPLCONF", "rdb-no-compress", "1",
                                    "rdb-no-checksum", "1", NULL);
            if (err) goto write_error;
        }
```

| 选项 | 方向 | 含义 |
| --- | --- | --- |
| `listening-port` | 副本 → 主 | 副本端口，供 INFO 展示 |
| `ip-address` | 副本 → 主 | NAT 后的真实地址 |
| `capa eof` | 副本 → 主 | 支持 EOF 格式的 RDB 流式接收 |
| `capa psync2` | 副本 → 主 | 认得 `+CONTINUE <replid>` |
| `capa rdb-channel-repl` | 副本 → 主 | 支持 RDB channel 全量同步 |
| `rdb-no-compress` / `rdb-no-checksum` | 副本 → 主 | diskless 加载时请求关掉压缩/校验和 |
| `compression` | 副本 → 主 | 请求复制流压缩（12.8） |
| `ack` / `fack` | 副本 → 主 | 报告已应用 / 已 fsync 的 offset |
| `getack` | 主 → 副本 | 立刻回一个 ACK（给 `WAIT` 用） |

`ack` / `fack` 的处理：

```c
// src/replication.c:1567-1571
            if (offset > c->repl_ack_off)
                c->repl_ack_off = offset;
            if (c->argc > j+3 && !strcasecmp(c->argv[j+2]->ptr,"fack")) {
                if ((getLongLongFromObject(c->argv[j+3], &offset) != C_OK))
                    return;
```

`ack` 只有副本能发（`CLIENT_SLAVE` 检查），而且**单调递增**：
只有比已记录值大的 offset 才会更新。这是 12.11 算延迟的基础。

## 12.4 PSYNC 与 replication ID / offset

把[PSYNC 续传](/labs/redis/#psync)的已处理偏移停在 98，然后向右挪一格。主节点需要提供的第一个字节变了，结果也就不同了。

握手完成后副本发 PSYNC，格式是 `PSYNC <replid> <offset>`：

```c
// src/replication.c:2988-2996
        if (server.cached_master) {
            psync_replid = server.cached_master->replid;
            snprintf(psync_offset,sizeof(psync_offset),"%lld", server.cached_master->reploff+1);
            serverLog(LL_NOTICE,"Trying a partial resynchronization (request %s:%s).", psync_replid, psync_offset);
        } else {
            serverLog(LL_NOTICE,"Partial resynchronization not possible (no cached master)");
            psync_replid = "?";
            memcpy(psync_offset,"-1",3);
        }
```

三个要点：

1. **`psync_offset` 是 `reploff + 1`**。副本告诉主节点「我已经处理到 X，
   请从 X+1 开始给我」。加一是因为 offset 语义是「下一个字节的位置」。
2. **`?` 是「我不知道」**。副本第一次连、或者缓存的主节点信息丢了，
   就发 `? -1`，等于强行要求全量（`src/replication.c:slaveTryPartialResynchronization`）。
3. **`FAILOVER` 是第五个参数**，只在主节点正在做故障转移时才带（12.9 展开）。

**replication ID 是什么？** 40 个十六进制字符（`CONFIG_RUN_ID_SIZE` = 40，
`src/server.h:CONFIG_RUN_ID_SIZE`），标识「一段复制历史的血统」。主节点手里有**两个**：

```c
// src/server.h:2568-2571
    char replid[CONFIG_RUN_ID_SIZE+1];  /* My current replication ID. */
    char replid2[CONFIG_RUN_ID_SIZE+1]; /* replid inherited from master*/
    long long master_repl_offset;   /* My current replication offset */
    long long second_replid_offset; /* Accept offsets up to this for replid2. */
```

`replid` 是当前的，`replid2` 是「上一段历史的 ID」，只在
`second_replid_offset` 之前有效。为什么需要两个，12.10 讲。

主节点侧的判断在 `masterTryPartialResynchronization()`（`src/replication.c:masterTryPartialResynchronization`），
第一步查 ID：

```c
// src/replication.c:1040-1043
    if (strcasecmp(master_replid, server.replid) &&
        (strcasecmp(master_replid, server.replid2) ||
         psync_offset > server.second_replid_offset))
    {
```

ID 对得上，还要看**数据在不在**。第二步查积压缓冲区：

```c
// src/replication.c:1067-1070
    if (!server.repl_backlog ||
        psync_offset < server.repl_backlog->offset ||
        psync_offset > (server.repl_backlog->offset + server.repl_backlog->histlen))
    {
```

`repl_backlog->offset` 是缓冲区里**最老**的那个字节的位置，
`histlen` 是缓冲区里**总共有**多少字节。副本要的 offset 必须落在
`[offset, offset + histlen]` 区间内，否则退回全量同步。

两关都过，就走部分重同步：

```c
// src/replication.c:1092-1096
    if (c->slave_capa & SLAVE_CAPA_PSYNC2) {
        buflen = snprintf(buf,sizeof(buf),"+CONTINUE %s\r\n", server.replid);
    } else {
        buflen = snprintf(buf,sizeof(buf),"+CONTINUE\r\n");
    }
```

`+CONTINUE` 后面带 replid 是 PSYNC2 的特性：不带的话副本不知道主节点是不是
换过 ID，得自己猜。

两关没过就退化成全量。副本侧解析 `+FULLRESYNC`：

```c
// src/replication.c:3054-3057
            memcpy(server.master_replid, replid, offset-replid-1);
            server.master_replid[CONFIG_RUN_ID_SIZE] = '\0';
            server.master_initial_offset = strtoll(offset,NULL,10);
            serverLog(LL_NOTICE,"Full resync from master: %s:%lld",
```

`+FULLRESYNC <replid> <offset>` 里的 offset 是**全量数据的起点**。
副本把它记成 `master_initial_offset`，以后断线重连就用
`replid:offset+1` 去请求部分重同步。

## 12.5 全量同步：disk-backed 与 diskless

全量同步要传一份完整数据集。传法有两条路：

| 方式 | RDB 落盘吗 | 谁写 socket | 配置 |
| --- | --- | --- | --- |
| disk-backed | 是 | 主进程从管道读再转发 | `repl-diskless-sync no` |
| diskless | 否 | fork 出的子进程直接写 | `repl-diskless-sync yes`（默认） |

选择逻辑在 `startBgsaveForReplication()`（`src/replication.c:startBgsaveForReplication`）：

```c
// src/replication.c:1154-1156
    socket_target = (server.repl_diskless_sync || req & SLAVE_REQ_RDB_MASK) && (mincapa & SLAVE_CAPA_EOF);
    /* `SYNC` should have failed with error if we don't support socket and require a filter, assert this here */
    serverAssert(socket_target || !(req & SLAVE_REQ_RDB_MASK));
```

三个条件缺一不可：`repl_diskless_sync` 为真（默认 1，见 `src/config.c:static_configs`）；
或者这次要的是**过滤后的 RDB**（`SLAVE_REQ_RDB_MASK`，比如只传函数不传数据）——
这时**强制**走 socket，否则会把磁盘上的快照文件覆盖成过滤版；
副本还必须支持 `capa eof` —— 老副本不认 EOF 格式的流式 RDB。

**diskless 的「less」是「不落盘」，不是「不 fork」。** fork 照做，
只是子进程把 RDB 字节直接写进 socket。`rdbSaveToSlavesSockets()`
（`src/rdb.c:rdbSaveToSlavesSockets`）里 fork 之后的分支：

```c
// src/rdb.c:5674-5681
        if (rdb_channel) {
            rioInitWithConnset(&rdb, conns, numconns);
        } else {
            rioInitWithFd(&rdb,rdb_pipe_write);
            /* Close the reading part, so that if the parent crashes, the child
             * will get a write error and exit. */
            close(server.rdb_pipe_read);
        }
```

非 RDB channel 模式下，子进程写管道、主进程转发给副本；
RDB channel 模式下（`rdb_channel` 为真），子进程直接持有副本的连接，
用 `rioInitWithConnset()`（`src/rio.h:rioInitWithConnset`）一次写多个连接。

副本那边怎么收，取决于 `repl-diskless-load`：

```c
// src/config.c:120-125
configEnum repl_diskless_load_enum[] = {
    {"disabled", REPL_DISKLESS_LOAD_DISABLED},
    {"on-empty-db", REPL_DISKLESS_LOAD_WHEN_DB_EMPTY},
    {"swapdb", REPL_DISKLESS_LOAD_SWAPDB},
    {"flushdb", REPL_DISKLESS_LOAD_ALWAYS},
    {NULL, 0}
```

四个常量分别是 `REPL_DISKLESS_LOAD_DISABLED` / `_WHEN_DB_EMPTY` /
`_SWAPDB` / `_ALWAYS`（`src/server.h:REPL_DISKLESS_LOAD_DISABLED`）。

`disabled` 是默认值（`src/config.c:static_configs`）—— 默认还是落盘。
`on-empty-db` 只在本地库为空时才走 diskless；`swapdb` 会把旧库换个名字、
加载完再换回来；`flushdb` 是**无条件**走 diskless。

判定逻辑：

```c
// src/replication.c:2277-2278
    int enabled = server.repl_diskless_load == REPL_DISKLESS_LOAD_ALWAYS || server.repl_diskless_load == REPL_DISKLESS_LOAD_SWAPDB ||
           (server.repl_diskless_load == REPL_DISKLESS_LOAD_WHEN_DB_EMPTY && dbTotalServerKeyCount()==0);
```

**模块检查是个硬约束**：diskless 加载期间如果出错，旧数据已经被清了。
所以除非是 `ALWAYS`（用户明确表示「随便」），否则模块必须能处理读错误。

`flushdb` / `REPL_DISKLESS_LOAD_ALWAYS` 是**这棵树新增的**，
7.4.12 只有 `DISABLED` / `WHEN_DB_EMPTY` / `SWAPDB` 三个值。

全量同步收尾是 `+FULLRESYNC <replid> <offset>`（`src/replication.c:replicationSetupSlaveForFullResync`），
告诉副本「新历史的起点」，副本好记下来下次断线用。

## 12.6 增量同步：replicationFeedSlaves

全量同步完成后，主节点每执行一个写命令，就把它**原样**转发给所有副本。
入口是 `propagateNow()` 里的 `replicationFeedSlaves()`
（`src/server.c:propagateNow`）。`replicationFeedSlaves()`（`src/replication.c:replicationFeedSlaves`）开头决定了很多事：

```c
// src/replication.c:686-691
    if (server.masterhost != NULL) return;

    /* If current client is marked as master, we will proxy the command stream
     * to our slaves instead of replicating them, that also happens when being
     * in atomic slot migration. */
    if (server.current_client && server.current_client->flags & CLIENT_MASTER) return;
```

**副本自己不做编码，它只是转发。** 一级副本从主节点收到的字节流，
原封不动地塞给它的副本。这样整条链路上所有副本的 replid、offset 都一样，
断线重连时任何一层都能直接跟最上层对齐。

编码 RESP 数组的部分（`src/replication.c:replicationFeedSlaves`）：

```c
// src/replication.c:757-762
        if (argv[j]->encoding == OBJ_ENCODING_INT) {
            len = ll2string(aux, sizeof(aux), (long)argv[j]->ptr);
            replBufWriterAppend(&wr, aux, len);
        } else {
            replBufWriterAppend(&wr, argv[j]->ptr, objlen);
        }
```

这是**手写 RESP**，不是走 `addReply()`。原因很直接：复制流的数据量是客户端
写命令的好几个数量级，走通用回复路径的函数调用开销扛不住。

这棵树用一个专门的批量写接口 `replBufWriter`：

```c
// src/replication.c:499-505
typedef struct replBufWriter {
    listNode *start_node;  /* First repl buffer block written to. */
    size_t start_pos;      /* Byte offset within start_node where writing began. */
    size_t total_len;      /* Total bytes written across all writes. */
    int new_blocks;        /* Number of new blocks allocated during this stream. */
    replBufBlock *tail;    /* Current tail block. */
} replBufWriter;
```

整个命令只开一个 writer，最后统一结算：

```c
// src/replication.c:617-618
    server.master_repl_offset += wr->total_len;
    server.repl_backlog->histlen += wr->total_len;
```

`master_repl_offset` 和 `histlen` 都在这里加。**复制 offset 是按字节算的，
不是按命令算的**——一条 `SET key <1MB value>` 能把 offset 顶上去一兆多。

## 12.7 复制积压缓冲区

全量同步贵。Redis 的解法是**环形缓冲区**：主节点把发给副本的字节流**同时**
存一份在内存里。新副本来的时候，如果它要的 offset 还在缓冲区内，
就不用全量，直接从缓冲区切一段发过去。

缓冲区不是一份独立内存，它是**全局复制缓冲区的一个消费者**：

```c
// src/server.h:1504-1510
    listNode *ref_repl_buf_node; /* Referenced node of replication buffer blocks,
                                  * see the definition of replBufBlock. */
    size_t unindexed_count;      /* The count from last creating index block. */
    rax *blocks_index;           /* The index of recorded blocks of replication
                                  * buffer for quickly searching replication
                                  * offset on partial resynchronization. */
    long long histlen;           /* Backlog actual data length */
```

**全局复制缓冲区**是一条链表，每个块是：

```c
// src/server.h:1257-1264
typedef struct replBufBlock {
    int refcount;           /* Number of replicas or repl backlog using. */
    long long id;           /* The unique incremental number. */
    long long repl_offset;  /* Start replication offset of the block. */
    size_t size;            /* Capacity of the buf in bytes */
    size_t used;            /* Count of written bytes */
    char buf[];
} replBufBlock;
```

关键在 `refcount`：**一个块可以同时被 backlog 和多个副本引用**。
每个副本客户端存着 `ref_repl_buf_node`（它当前读到哪一块）和
`ref_block_pos`（块内读到哪一字节），写 socket 时直接从块里读：

```c
// src/networking.c:2950-2954
    /* If we fully sent the object on head, go to the next one. */
    listNode *next = listNextNode(c->ref_repl_buf_node);
    if (next && c->ref_block_pos == o->used) {
        o->refcount--;
        ((replBufBlock *)(listNodeValue(next)))->refcount++;
```

这就是「共享缓冲区」的实现：**字节只存一份**，
发给每个副本时各自维护读指针。

缓冲区初始化在 `createReplicationBacklog()`（`src/replication.c:createReplicationBacklog`）：
`histlen` 归零，`offset` 设为 `master_repl_offset+1`（下一个字节的位置）。

**链表很长时找 offset 怎么办？** 用 rax 树做稀疏索引，每 64 个块插一个
（`REPL_BACKLOG_INDEX_PER_BLOCKS` = 64，`src/server.h:REPL_BACKLOG_INDEX_PER_BLOCKS`）：
`createReplicationBacklogIndex()`（`src/replication.c:createReplicationBacklogIndex`）每满 64 块就往
rax 里插一条「offset → 链表节点」的映射。

**回收是增量的**。`incrementalTrimReplicationBacklog()`（`src/replication.c:incrementalTrimReplicationBacklog`）
每次最多裁 `REPL_BACKLOG_TRIM_BLOCKS_PER_CALL`（64，`src/server.h:REPL_BACKLOG_TRIM_BLOCKS_PER_CALL`）个块，
裁的时候要盯着引用计数：

```c
// src/replication.c:442-445
        listNode *first = listFirst(server.repl_buffer_blocks);
        serverAssert(first == server.repl_backlog->ref_repl_buf_node);
        replBufBlock *fo = listNodeValue(first);
        if (fo->refcount != 1) break;
```

**`refcount != 1` 就停手**：说明还有副本正卡在这块上，裁了就发不出去了。
宁可缓冲区超一点（`histlen > repl_backlog_size`），也要尽量保住部分重同步的机会。

缓冲区大小 `repl-backlog-size` 默认 1MB（`src/config.c:static_configs`），
`repl-backlog-ttl` 默认一小时——
一小时之内没有任何副本，主节点就把 backlog 释放掉（并换掉 replid）。

## 12.8 这棵树的新东西

网文里讲复制，基本停在 7.x 的水平。这棵树相对 7.4.12 加了不少东西，
下面几件是**源码里能查到的**。

### RDB channel 复制

这是最大的变化。设计意图写在 `src/replication.c:rdbChannelSendHandshake` 的注释里：

```c
// src/replication.c:3814-3818
 *   The main benefit of the rdb channel replication is streaming incoming
 *   commands in parallel to the RDB delivery. This approach shifts replication
 *   stream buffering to the replica and reduces load on master. We do this by
 *   opening another connection for RDB delivery. The main channel on replica
 *   will be receiving replication stream while rdb channel is receiving the RDB.
```

一句话：**副本开两条连接**。主通道收命令流，RDB 通道收 RDB 数据，
两边并行，缓冲压力从主节点挪到副本。

流程上，副本握手时报 `capa rdb-channel-repl`，主节点发现不能部分重同步时
回一个 `+RDBCHANNELSYNC <clientid>`：

```c
// src/replication.c:1341-1345
                /* Send +RDBCHANNELSYNC with client id so we can associate replica connections on master.*/
                len = snprintf(buf, sizeof(buf), "+RDBCHANNELSYNC %llu\r\n",
                               (unsigned long long) c->id);
                if (connWrite(c->conn, buf, strlen(buf)) != len)
                    freeClientAsync(c);
```

副本拿到 clientid 之后，**再开一条连接**发给主节点，把 clientid 报回去：

```c
// src/replication.c:3927-3930
    *err = sendCommand(conn, "REPLCONF", "capa", "eof", "rdb-only", "1",
                       "rdb-channel", "1", "main-ch-client-id", cid,
                       "listening-port", buf,
                       server.slave_announce_ip ? "ip-address" : NULL,
```

副本侧为此多出两个状态：

```c
// src/server.h:633-636
#define SLAVE_STATE_WAIT_RDB_CHANNEL 11 /* Main channel of replica is connected,
                                         * we are waiting rdbchannel connection to start delivery.*/
#define SLAVE_STATE_SEND_BULK_AND_STREAM 12 /* Main channel of a replica which uses rdb channel replication.
                                             * Sending RDB file and replication stream in parallel. */
```

因为副本在主节点看来是**两条连接**，主节点数副本个数时不能数两次：

```c
// src/replication.c:133-139
    listRewind(server.slaves,&li);
    while ((ln = listNext(&li))) {
        client *replica = listNodeValue(ln);
        if (!replicationCheckHasMainChannel(replica))
            count++;
    }
    return count;
```

这个函数被 INFO 的 `connected_slaves` 用（`src/server.c:genRedisInfoString`）。

整个功能的开关是 `repl-rdb-channel`：

```c
// src/config.c:4215-4216
    createBoolConfig("repl-diskless-sync", NULL, DEBUG_CONFIG | MODIFIABLE_CONFIG, server.repl_diskless_sync, 1, NULL, NULL),
    createBoolConfig("repl-rdb-channel", NULL, MODIFIABLE_CONFIG | HIDDEN_CONFIG, server.repl_rdb_channel, 1, NULL, NULL),
```

默认开，但是 `HIDDEN_CONFIG`——不写进配置文件、不出现在 `CONFIG GET` 的默认输出里。

### 复制流压缩

这棵树支持压缩复制流。配置在编译期开关下：

```c
// src/config.c:4351-4354
#ifdef USE_COMPRESSION
    createIntConfig("repl-compression", NULL, IMMUTABLE_CONFIG, 0, 22, server.repl_compression, 0, INTEGER_CONFIG, NULL, NULL),
    createIntConfig("repl-compression-max-latency", NULL, MODIFIABLE_CONFIG, 0, INT_MAX, server.compression_max_latency, 100, INTEGER_CONFIG, NULL, NULL), /* 100ms */
#endif
```

`USE_COMPRESSION` 由 `src/Makefile:FINAL_CFLAGS` 定义（`-DUSE_COMPRESSION=1`）。
没编译进来的时候，配置项直接不存在——不是「设了不生效」，是根本没有这个参数。
`setReplCompression()`（`src/replication.c:setReplCompression`）里能看到这个分支。

压缩要走 IO 线程，得先问一句「这条连接配不配得上」：
`canUseReplCompression()`（`src/replication.c:canUseReplCompression`）检查
`server.io_threads_num > 1` 且客户端类型在允许列表里。
协商是双向的：副本发 `REPLCONF compression <level>`，
主节点要么接受（而且**要求级别完全一致**）要么拒绝：

```c
// src/replication.c:1541-1547
                    serverLog(LL_NOTICE, "Client #%llu request for replication "
                            "compression rejected. Compression levels differ.",
                            (unsigned long long)c->id);
                    c->compression_level = 0;
                    addReplyErrorFormat(c, "Requested level %ld differs from master's level: %d",
                                        level, server.repl_compression);
                    return;
```

**级别必须一致**，不一致直接报错。主节点自己的级别由第一个副本定，
后来的副本必须跟着走。

### 原子槽位迁移（ASM）

`src/cluster_asm.c` 是**这棵树新增的文件**（7.4.12 里没有）。
它把 RDB channel 复用来传槽位快照，迁移流程写在文件头的注释里：

```c
// src/cluster_asm.c:38-42
 * 7. Config updated atomically via cluster bus
 *    (All nodes learn: slots 0-100 now belong to Node B)
 *
 * 8. SOURCE trims migrated keys (background or active)
 *    (Node A deletes keys from slots 0-100 since it no longer owns them)
```

这就是为什么会出现 `SLAVE_REQ_SLOTS_SNAPSHOT`（`src/server.h:SLAVE_REQ_SLOTS_SNAPSHOT`）
和 `+SLOTSSNAPSHOT` 应答（`src/replication.c:replicationSetupSlaveForFullResync`）。
快照本身是用 RESTORE 命令的格式写的（`slotSnapshotSaveRio()`，
`src/cluster_asm.c:slotSnapshotSaveRio`）。

**这一块跟复制链路共用机制**，所以放在本章讲；Cluster 本身在 13 章。

### 顺手记一笔：没有分片复制

网文里偶尔出现「Redis 8 支持分片复制 / shard replication」的说法。
在这棵树里搜不到：`src/` 下没有任何 `replshard` / `repl_shard` / `shard_repl`
标识符，`shard_id` 只出现在 `src/cluster_legacy.c` 里，指的是 Cluster 的**节点分片**。
主从复制仍然是「一个主节点带一批副本」的经典形态。

## 12.9 副本怎么变成主节点：REPLICAOF 与 FAILOVER

有两条路：**人工**（`REPLICAOF NO ONE`）和**自动**（`FAILOVER`）。

`REPLICAOF` 的实现是 `replicaofCommand()`（`src/replication.c:replicaofCommand`）。
前置检查有两个：**集群模式下不行**（Cluster 自己管复制），
**故障转移进行中也不行**。

`REPLICAOF NO ONE` 走 `replicationUnsetMaster()`（`src/replication.c:replicationUnsetMaster`）：

```c
// src/replication.c:3725-3729
    shiftReplicationId();
    /* Disconnecting all the slaves is required: we need to inform slaves
     * of the replication ID change (see shiftReplicationId() call). However
     * the slaves will be able to partially resync with us, so it will be
     * a very fast reconnection. */
```

`FAILOVER` 是自动故障转移。**它不是新命令**——
`src/commands/failover.json` 写着 `"since": "6.2.0"`。

命令入口是 `failoverCommand()`（`src/replication.c:failoverCommand`）。

`clusterAllowFailoverCmd()`（`src/cluster_legacy.c:clusterAllowFailoverCmd`）在集群模式下会拦下
（集群的故障转移走 Sentinel 或 Cluster 自己的机制）。

故障转移的状态机：

```c
// src/server.h:615-621
/* The state of an in progress coordinated failover */
typedef enum {
    NO_FAILOVER = 0,        /* No failover in progress */
    FAILOVER_WAIT_FOR_SYNC, /* Waiting for target replica to catch up */
    FAILOVER_IN_PROGRESS    /* Waiting for target replica to accept
                             * PSYNC FAILOVER request. */
} failover_state;
```

推进者是 `updateFailoverStatus()`（`src/replication.c:updateFailoverStatus`），
由 `replicationCron()` 每秒调一次（`src/replication.c:replicationCron`）。
它要找一个**已经追平**的副本：

```c
// src/replication.c:5649-5654
                /* We are now failing over to this specific node */
                server.target_replica_host = zstrdup(replicaaddr);
                server.target_replica_port = replica->slave_listening_port;
                break;
            }
        }
```

**`repl_ack_off == master_repl_offset` 是严格的相等**，不是「>=」。
必须一模一样才算追平。

选定之后：

```c
// src/replication.c:5657-5660
    /* We've found a replica that is caught up */
    if (replica && (replica->repl_ack_off == server.master_repl_offset)) {
        server.failover_state = FAILOVER_IN_PROGRESS;
        serverLog(LL_NOTICE,
```

**这一步很巧**：主节点没有「把角色传过去」，它只是**让自己变成那个副本的副本**
（`replicationSetMaster`）。那个副本收到带 `FAILOVER` 的 PSYNC，就把自己提升为主：

```c
// src/replication.c:1252-1257
            sds client = catClientInfoString(sdsempty(),c);
            serverLog(LL_NOTICE,
                "MASTER MODE enabled (failover request from '%s')",client);
            sdsfree(client);
        } else {
            addReplyError(c, "PSYNC FAILOVER replid must match my replid.");
```

**`PSYNC FAILOVER replid must match my replid`** —— 副本要校验 PSYNC 里带的
replid 跟自己当前的一致，不一致就拒绝。这是防止「A 提升了自己，
B 还在用老 replid 请求」这种竞态。

## 12.10 复制 ID 与故障转移

12.9 提到副本升主时会调 `shiftReplicationId()`。第一步是把当前 ID 挪进 `replid2`：

```c
// src/replication.c:2163-2164
void shiftReplicationId(void) {
    memcpy(server.replid2,server.replid,sizeof(server.replid));
```

第二步是划定旧 ID 的有效期，顺便换一个新的当前 ID：

```c
// src/replication.c:2172-2173
    server.second_replid_offset = server.master_repl_offset+1;
    changeReplicationId();
```

`changeReplicationId()`（`src/replication.c:changeReplicationId`）换一个全新的当前 ID，
`clearReplicationId2()`（`src/replication.c:clearReplicationId2`）作废旧的第二个 ID。

**为什么要两个 replid？** 场景是这样：

1. 主节点 A 的 replid 是 `X`，副本 B 跟着 A。
2. A 挂了，B 被提升为主节点。B 现在的历史还是 A 的历史，
   所以 B 把 `X` 存进 `replid2`，自己生成新的 `replid` = `Y`。
3. C 原来也是 A 的副本，它现在要连 B。C 手里记着的还是 `X` 和某个 offset。
4. B 收到 `PSYNC X <offset>`，发现 `X` 等于自己的 `replid2`，
   并且 offset 在 `second_replid_offset` 以内 —— **接受部分重同步**。

这就是 `second_replid_offset` 的意义：**给旧身份划一条有效期**。
`replid2` 只在 `second_replid_offset` 之前算有效，
过了这个 offset，说明那段历史已经不在 backlog 里了，不能再认。

反过来说，`shiftReplicationId()` 是**保留**旧 ID 当 `replid2`，
场景是「我继承了主节点的历史，现在我要自己开一段新的」；
而从零开始建 backlog 时（`createReplicationBacklogIfNeeded()`，
`src/replication.c:createReplicationBacklogIfNeeded`），旧历史直接作废。

INFO 里能看到这些字段：

```c
// src/server.c:7356-7360
            "master_failover_state:%s\r\n", getFailoverStateString(),
            "master_replid:%s\r\n", server.replid,
            "master_replid2:%s\r\n", server.replid2,
            "master_repl_offset:%lld\r\n", server.master_repl_offset,
            "second_repl_offset:%lld\r\n", server.second_replid_offset,
```

`master_replid` 和 `master_replid2` 都暴露出来了，`second_repl_offset`
就是 `second_replid_offset`。查一次 INFO 就能看出「当前副本还能不能部分重同步」。

## 12.11 复制延迟怎么量

「延迟」在这棵树里有两个口径：**字节差**和**时间差**。

**字节差**最直接：主节点的 `master_repl_offset` 减去副本的 `slave_repl_offset`。
副本侧的 `slave_repl_offset` 取自 master 客户端的 `reploff`
（`src/server.c:genRedisInfoString`），也就是「我已经应用到哪了」。

**时间差**是 `lag`。副本回报 `REPLCONF ACK <offset>`，主节点记下
`c->repl_ack_time`（`src/replication.c:replconfCommand`），用「现在减最后一次 ACK 的时间」当 lag：

```c
// src/server.c:7344-7351
                if (slave->replstate == SLAVE_STATE_ONLINE)
                    lag = time(NULL) - slave->repl_ack_time;

                info = sdscatprintf(info,
                    "slave%d:ip=%s,port=%d,state=%s,"
                    "offset=%lld,lag=%ld,io-thread=%d\r\n",
                    slaveid,slaveip,slave->slave_listening_port,state,
                    slave->repl_ack_off, lag, slave->tid);
```

**这个 `lag` 是「多久没收到 ACK 了」，不是「落后了多少字节」。**
一个副本落后 100MB 但每秒都在 ACK，它的 lag 依然是 0。
要看字节差得自己算 `master_repl_offset - slave_repl_offset`。

`io-thread=%d` 是这棵树新加的字段，7.4.12 的 `slave%d` 行里没有。

**副本什么时候发 ACK？** 靠主节点催。主节点的 `replicationCron()`
会定期往副本发 PING，副本收到后回 ACK：

```c
// src/replication.c:5204-5208
        if (!manual_failover_in_progress) {
            ping_argv[0] = shared.ping;
            replicationFeedSlaves(server.slaves, -1,
                ping_argv, 1);
        }
```

间隔由 `repl-ping-replica-period` 控制，默认 10 秒
（`src/config.c:static_configs`，旧名 `repl-ping-slave-period`）。

注意 `replicationCron()` 里这个 PING 的触发条件带
`server.repl_stream_lastio + server.repl_ping_slave_period`：
**如果最近刚发过复制流，就不用再发 PING**。有写入的时候复制流本身就是保活。

发 ACK 的是副本侧这个函数：

```c
// src/replication.c:4684-4688
        addReplyArrayLen(c,send_fack ? 5 : 3);
        addReplyBulkCString(c,"REPLCONF");
        addReplyBulkCString(c,"ACK");
        addReplyBulkLongLong(c,c->reploff);
        if (send_fack) {
```

`ACK` 报的是 `reploff`（已应用到哪），
`FACK` 报的是 `fsynced_reploff`（已 fsync 到 AOF 到哪）。
`fsynced_reploff` 是 `-1` 时说明没有 AOF，不发 FACK。

**`WAIT` 命令靠 ACK 实现同步复制**。主节点要数「有几个副本已经确认到某个 offset」，
`replicationCountAcksByOffset()`（`src/replication.c:replicationCountAcksByOffset`）遍历
`server.slaves`，只数 `SLAVE_STATE_ONLINE` 且 `repl_ack_off >= offset` 的副本。

**只数 `SLAVE_STATE_ONLINE` 的副本**，还在加载 RDB 的不算。
这也是 `WAIT` 的语义：至少 N 个副本**已经应用**了该命令（不是 fsync）。

另外 `min-replicas-to-write` / `min-replicas-max-lag` 用的是**时间差**口径：

```c
// src/replication.c:4878-4882
        time_t lag = server.unixtime - slave->repl_ack_time;

        if (slave->replstate == SLAVE_STATE_ONLINE &&
            lag <= server.repl_min_slaves_max_lag) good++;
    }
```

`repl_min_slaves_max_lag` 默认 10 秒（`src/config.c:static_configs`），
`repl_min_slaves_to_write` 默认 0（不限制）。

## 12.12 与网文 / 7.x 的差异

下表每一行都在树里比对过（7.x 一侧以树内 `7.4.12` tag 为准）。

| 位置 | 教科书（7.x） | 这棵树（unstable） | 出处 |
| --- | --- | --- | --- |
| 全量同步通道 | 单连接：RDB 与命令流串行 | **RDB channel：副本开两条连接，RDB 与命令流并行** | `src/replication.c:rdbChannelSendHandshake` |
| `repl-rdb-channel` | 7.4.12 无此配置 | **新增，HIDDEN，默认 1** | `src/config.c:static_configs` |
| 复制流压缩 | 7.4.12 无此配置 | **新增，且必须 `USE_COMPRESSION` 编译** | `static_configs`、`src/Makefile:FINAL_CFLAGS` |
| `repl-diskless-load` 的取值 | disabled / on-empty-db / swapdb 三档 | **多一档 `flushdb`（= `REPL_DISKLESS_LOAD_ALWAYS`）** | `src/config.c:repl_diskless_load_enum`、`src/server.h:REPL_DISKLESS_LOAD_ALWAYS` |
| REPLCONF 请求项 | listening-port / ip-address / capa | **多了 `rdb-no-compress`、`rdb-no-checksum`、`compression`** | `src/replication.c:syncWithMaster` |
| `SLAVE_REQ_*` 位 | NONE / EXCLUDE_DATA / EXCLUDE_FUNCTIONS | **多了 RDB_CHANNEL、NO_COMPRESS、NO_CHECKSUM** | `src/server.h:SLAVE_REQ_NONE` |
| 握手状态机 | 9 个 `REPL_STATE_*` | **多了 `REPL_STATE_RECEIVE_REQ_REPLY`、`REPL_STATE_RECEIVE_CLIENT_COMP`** | `src/server.h:REPL_STATE_RECEIVE_AUTH_REPLY` |
| 副本状态机 | 6 个 `SLAVE_STATE_*` | **多了 `SLAVE_STATE_WAIT_RDB_CHANNEL`、`SLAVE_STATE_SEND_BULK_AND_STREAM`** | `src/server.h:SLAVE_STATE_WAIT_RDB_CHANNEL` |
| 副本数量 | `INFO` 里 slave 行的条数 | RDB channel 下两条连接算一个副本，用 `replicationLogicalReplicaCount()` | `src/replication.c:replicationLogicalReplicaCount`、`src/server.c:genRedisInfoString` |
| `slave%d` 行 | ip/port/state/offset/lag | **多一个 `io-thread=%d`** | `genRedisInfoString` |
| `INFO replication` 字段 | 老面孔 | **多 `replica_full_sync_buffer_size` / `_peak` / `master_client_io_thread`** | `genRedisInfoString` |
| 复制流写出 | 逐条 `feedReplicationBuffer()` | **换成批量 `replBufWriter`，一次结算 offset** | `src/replication.c:replBufWriter` |
| 原子槽位迁移 | 7.4.12 无 `src/cluster_asm.c` | **新增整套 ASM，复用 RDB channel 传槽位快照** | `src/cluster_asm.c` |
| `FAILOVER` 命令 | 6.2.0 引入 | **不是新东西**；本树的新处是它与 RDB channel / ASM 的配合 | `src/commands/failover.json` |
| 分片复制 | 有说 Redis 8 支持 shard replication | **这棵树里没有**任何分片复制实现 | `src/` 下无 `replshard` 标识符 |

顺带一提，有几条网文说法**在这棵树里是对的**，别一并当成错的：
握手第一个命令确实是 PING（7.4.12 也一样，`src/replication.c:syncWithMaster`），
`repl-diskless-sync` 默认确实是 1（`src/config.c:static_configs`），
`repl-backlog-size` 默认确实是 1MB，
`repl-backlog-ttl` 默认确实是 3600 秒，
`replica-read-only` 默认是 1，
`slave_read_repl_offset` 这个 INFO 字段 7.4.12 也有（不是新增）。

## 12.13 本章要点回顾

### 关键要点

1. **复制链路三段**：连接 → 握手 → 传数据。副本侧全部由 `syncWithMaster()`（`src/replication.c:syncWithMaster`）的状态机驱动，主节点侧是 `syncCommand()`（`src/replication.c:syncCommand`）。
2. **`repl_state` 是有序枚举**，`slaveIsInHandshakeState()` 靠数值区间判断握手中（`src/replication.c:slaveIsInHandshakeState`）；新状态只能插在 `RECEIVE_PING_REPLY` 和 `RECEIVE_PSYNC_REPLY` 之间。
3. **握手第一个命令是 PING**，目的是确认对端真在按协议应答。REPLCONF 是键值对，参数数必须奇数；主节点**忽略自己不认识的 capa**（`src/replication.c:replconfCommand`），这是新旧版本互通的前提。
4. **`capa` 是能力（我支持什么），`req` 是要求（我想要什么）**，两个位掩码存在 `c->slave_capa` / `c->slave_req`（`src/server.h:replid`）。`SLAVE_REQ_RDB_NO_COMPRESS` / `NO_CHECKSUM` 是新加的，注释说它们是 hint 不是硬要求（`src/server.h:SLAVE_REQ_NONE`）。
5. **PSYNC 请求的是 `replid:offset+1`**；`?` 加 `-1` 表示「我不知道，强制全量」（`src/replication.c:slaveTryPartialResynchronization`）。
6. **部分重同步要过两关**：ID 要匹配 `replid` 或 `replid2`（且 offset 在 `second_replid_offset` 内），offset 要落在 backlog 区间 `[offset, offset+histlen]` 内。`+CONTINUE` 带 replid 是 PSYNC2 的能力（`src/replication.c:masterTryPartialResynchronization`）。
7. **diskless 的「less」是「不落盘」，不是「不 fork」**。子进程照样 fork，只是直接往 socket 写（`src/rdb.c:rdbSaveToSlavesSockets`）。选择条件见 `src/replication.c:startBgsaveForReplication`。
8. **`repl-diskless-load` 多了一档 `flushdb`**（`REPL_DISKLESS_LOAD_ALWAYS`），7.4.12 只有三档。diskless 加载默认**是关的**（`src/config.c:static_configs`）。
9. **复制是异步的，offset 按字节算**。`replBufWriterEnd()` 里 `master_repl_offset += wr->total_len`（`src/replication.c:replBufWriterEnd`），一条 1MB 的 SET 能顶掉一百万。
10. **副本不重新编码，只转发**。`replicationFeedSlaves()` 在 `server.masterhost != NULL` 时直接 return（`src/replication.c:replicationFeedSlaves`），保证整条链路的 replid、offset 一致。
11. **积压缓冲区不是独立内存**，是全局复制缓冲区的一个消费者，靠 `replBufBlock.refcount` 与副本共享同一份字节（`src/server.h:replBacklog`、`src/server.h:replBufBlock`）。
12. **backlog 裁剪看 refcount**：`refcount != 1` 说明还有副本卡在这块上，宁可超 `repl_backlog_size` 也不裁（`src/replication.c:incrementalTrimReplicationBacklog`）。裁剪是增量的，一次最多 64 块。
13. **RDB channel 复制是这棵树的新东西**：副本开两条连接，命令流和 RDB 并行（`src/replication.c:rdbChannelSendHandshake`）。副本因此在主节点看来是两条连接，所以要用 `replicationLogicalReplicaCount()` 去重（`src/replication.c:replicationLogicalReplicaCount`）。
14. **`repl-rdb-channel` 默认开但是 `HIDDEN_CONFIG`**；`capa rdb-channel-repl` 还要求 `repl_diskless_sync` 同时为真。
15. **副本升主要过 replid 这一关**：`shiftReplicationId()` 把当前 ID 挪进 `replid2`、`second_replid_offset = master_repl_offset+1`，让旧副本还能部分重同步（`src/replication.c:shiftReplicationId`）。`FAILOVER` 时副本还会校验 PSYNC 里的 replid 必须跟自己一致。
16. **`INFO` 里的 `lag` 是「多久没收到 ACK」**，不是字节差；字节差要自己用 `master_repl_offset - slave_repl_offset` 算（`src/server.c:genRedisInfoString`）。`FAILOVER` 不是新命令（`src/commands/failover.json` 是 6.2.0）。

## 12.14 接下来

下一篇 [13 Redis Cluster：槽位、重定向与故障检测](../../L7-cluster-and-ha/learning-path/13-RedisCluster槽位与重定向.md) 往集群走。

本章讲的是**一个主节点和它的副本之间**怎么传数据：握手、PSYNC、
全量、增量、积压缓冲区、升主。下一篇讲**多个主节点之间**怎么切分数据：
16384 个槽位怎么分、MOVED / ASK 怎么重定向、节点之间怎么互相发现。

12.8 提到的原子槽位迁移（ASM）正好搭上这条线——它把「全量传一份数据」
从「主从复制」搬到了「槽位迁移」，用同样的 RDB channel 把槽位快照推给目标节点。

## 引用

本文涉及的结构体、宏、函数与配置项，均取自 Redis 源码
（`/work/ai/cwork/redis`，分支 `unstable`，
`git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55f`，
核对时间：2026-12-04）：

| 事实 | 出处 |
| --- | --- |
| 角色判定：`masterhost == NULL` 即主节点 | `src/server.c:genRedisInfoString` |
| `slaveIsInHandshakeState()` 用数值区间判握手中 | `src/replication.c:slaveIsInHandshakeState` |
| 握手第一枪：PING | `src/replication.c:syncWithMaster` |
| REPLCONF 参数个数必须是奇数 | `src/replication.c:replconfCommand` |
| `capa` 的解析（不认识的忽略） | 同上 |
| `SLAVE_REQ_*` 位定义（含 NO_COMPRESS 注释） | `src/server.h:SLAVE_REQ_NONE` |
| 副本请求关掉压缩与校验和 | `syncWithMaster` |
| 副本发起 PSYNC（`?` -1 的来路） | `src/replication.c:slaveTryPartialResynchronization` |
| 部分重同步的 ID 检查 | `src/replication.c:masterTryPartialResynchronization` |
| 部分重同步的 backlog 区间检查 | 同上 |
| `+CONTINUE` 的发出 | 同上 |
| `+RDBCHANNELSYNC` 的发出 | `src/replication.c:syncCommand` |
| `rdbSaveToSlavesSockets()` 的 fork 分支 | `src/rdb.c:rdbSaveToSlavesSockets` |
| `propagateNow()` 调 `replicationFeedSlaves()` | `src/server.c:propagateNow` |
| 复制流的 RESP 手工编码 | `src/replication.c:replicationFeedSlaves` |
| `replBufWriter` 结构 | `src/replication.c:replBufWriter` |
| 副本从共享块读数据写 socket | `src/networking.c:_writeToClientSlave` |
| backlog 的 rax 稀疏索引（每 64 块一个） | `src/replication.c:createReplicationBacklogIndex` |
| `incrementalTrimReplicationBacklog()` 的 refcount 判断 | `src/replication.c:incrementalTrimReplicationBacklog` |
| RDB channel 的设计说明 | `src/replication.c:rdbChannelSendHandshake` |
| RDB channel 握手（rdb-only / rdb-channel / main-ch-client-id） | 同上 |
| `SLAVE_STATE_*` 与两个新增状态 | `src/server.h:SLAVE_STATE_WAIT_RDB_CHANNEL` |
| `repl-rdb-channel`（HIDDEN，默认 1） | `src/config.c:static_configs` |
| `USE_COMPRESSION` 的编译定义 | `src/Makefile:FINAL_CFLAGS` |
| 压缩级别必须一致的协商逻辑 | `replconfCommand` |
| `replicaofCommand()` 的集群检查 | `src/replication.c:replicaofCommand` |
| `replicationUnsetMaster()` 里的 shiftReplicationId | `src/replication.c:replicationUnsetMaster` |
| `failover_state` 枚举 | `src/server.h:failover_state` |
| 故障转移时选定目标副本 | `src/replication.c:updateFailoverStatus` |
| 故障转移进入 IN_PROGRESS 并反转角色 | 同上 |
| `shiftReplicationId()` | `src/replication.c:shiftReplicationId` |
| `replid` / `replid2` / offset 字段 | `src/server.h:replid` |
| INFO 里的 replid 与 backlog 字段 | `genRedisInfoString` |
| `slave%d` 行（含 `io-thread=`） | `genRedisInfoString` |
| 主节点 ping 副本的周期判断 | `src/replication.c:replicationCron` |
| `replicationSendAck()` 发 ACK / FACK | `src/replication.c:replicationSendAck` |
| `repl-backlog-size` 默认 1MB | `static_configs` |
| `repl-backlog-ttl` 默认 1 小时 | `static_configs` |
| `repl-diskless-sync` 默认 1 | `static_configs` |
| `FAILOVER` 命令的引入版本 | `src/commands/failover.json` |
