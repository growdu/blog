---
description: "Redis Cluster 在这棵 unstable 树里被拆成 cluster.c、cluster_legacy.c、cluster_asm.c 三层。本文讲清 16384 个槽位怎么算、shard 是什么、MOVED 与 ASK 的区别，以及 PFAIL 与 FAIL 两级故障判定。"
---

# Redis Cluster：槽位、重定向与故障检测

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | Redis Cluster 的三层文件布局、16384 个槽位与 keyHashSlot 计算链路、shard 与 slot 的关系、nodes.conf 与节点 flags、MOVED/ASK 重定向、PFAIL/FAIL 两级故障判定、故障转移与槽位修复、跨槽多键限制。 | 2026-12-03 |

> 上一章把复制链路走完了。这一章跨到**集群**：一条 key 到底落在哪个节点上，是谁决定的。
>
> 读完之后你应该能回答：
>
> 1. 一个 key 的槽位（hash slot）是怎么算出来的？`CLUSTER KEYSLOT` 背后是哪一个函数？
> 2. MOVED 和 ASK 到底差在哪？为什么槽位正在迁移时不能直接回 MOVED？
> 3. PFAIL 和 FAIL 是什么关系？「我以为它挂了」和「大家以为它挂了」分别对应哪一行代码？
> 4. 网文里说的「Redis 8 引入 namespaces」在这棵树里成立吗？
>
> 本文**不讨论**：
>
> - **Sentinel**：主从切换的状态机是第 14 章的内容，本文只讲 Cluster 自己的故障检测与选主；
> - **ASM（原子槽位迁移）的状态机**：`src/cluster_asm.c` 有 4223 行，本文只讲清它在这套架构里的位置；
> - **主从复制的链路细节**：见第 12 章《复制链路：从 PSYNC 到增量》。
>
> 本文所有行号基于 `/work/ai/cwork/redis`，分支 `unstable`，
> `git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55f`，
> 核对时间：2026-12-04。
>
> **版本号为什么是 `255.255.255`**：`src/version.h:REDIS_VERSION` 是 unstable 分支的占位符，
> 真实发布号在切稳定分支时人工改写。认准 `git describe --tags` 的结果，
> 别拿 `INFO` 里的 `redis_version` 当版本。

## 13.1 这棵树的文件布局变了

这一节回答：**读者按网文里的文件名去这棵树里找，会不会找错？**

会，而且不止一处。Redis 7.x 里集群代码几乎全在一个巨大的 `src/cluster.c` 里；这棵树把它拆成了四个文件，分工是「公共层 / 机制层 / 迁移层 / 统计层」：

| 文件 | 行数 | 职责 | 头注释出处 |
| --- | --- | --- | --- |
| `src/cluster.c` | 2524 | 所有集群实现共用的部分，外加**真实的客户端侧逻辑**（`getNodeByQuery`、`clusterRedirectClient`） | `src/cluster.c` |
| `src/cluster_legacy.c` | 6816 | 经典 cluster bus 机制的实现（gossip、nodes.conf、故障转移） | `src/cluster_legacy.c` |
| `src/cluster_asm.c` | 4223 | ASM = Atomic Slot Migration，原子槽位迁移 | `src/cluster_asm.h` |
| `src/cluster_slot_stats.c` | 381 | 每槽位用量统计（`CLUSTER SLOT-STATS`） | `src/cluster_slot_stats.c:clusterSlotStatsCommand` |

三个头注释逐字抄下来：

```c
// src/cluster.c:15-19
/*
 * cluster.c contains the common parts of a clustering
 * implementation, the parts that are shared between
 * any implementation of Redis clustering.
 */
```

```c
// src/cluster_legacy.c:15-18
/*
 * cluster_legacy.c contains the implementation of the cluster API that is
 * specific to the standard, Redis cluster-bus based clustering mechanism.
 */
```

```c
// src/cluster_asm.h:1-2
/* cluster_asm.h -- Atomic slot migration implementation for cluster
 *
```

这三段注释合起来说明了这棵树重构的意图：**集群是一个框架，cluster bus 只是框架的一种实现**。`src/cluster.h:clusterInit` 有一段注释 `/* functions requiring mechanism specific implementations */`，挂着 `clusterInit`、`clusterCron` 这些「必须由具体机制实现」的函数；`src/cluster.h:getNodeByQuery` 挂着 `/* functions with shared implementations */`，下面是 `getNodeByQuery`、`clusterRedirectClient` 这些「不管哪种机制都一样」的函数。

所以新文件名的含义是：**`cluster_legacy.c` = 老的（经典的）那套实现；`cluster.c` = 与实现无关的那层**。名字里的 "legacy" 不是「过时」，是「原有」。

两个新文件是这棵树里**最新**的集群子系统：

- **`src/cluster_asm.c`**：原子槽位迁移。命令层面新增了 `CLUSTER MIGRATION`（`src/commands.def`，since 8.4.0）、`CLUSTER SYNCSLOTS`（`src/commands.def`，**命令名里没有连字符**，since 8.4.0）、`CLUSTER TRIMSLOTS`（`src/commands.def`，since 8.4.0）。13.7.1 节专门讲。
- **`src/cluster_slot_stats.c`**：每槽位用量统计，命令是 `CLUSTER SLOT-STATS`（`src/commands.def`，since 8.2.0）。统计类型枚举 `slotStatType` 在 `src/cluster_slot_stats.c:slotStatType`，排序用的临时结构 `slotStatForSort` 在 `src/cluster_slot_stats.c:slotStatForSort`。开关 `cluster-slot-stats-enabled`（`src/config.c:static_configs`）**默认 0**，而且它不是布尔而是**位标志**：`CLUSTER_SLOT_STATS_CPU` / `_NET` / `_MEM`（`src/server.h:CLUSTER_SLOT_STATS_CPU`），可选值 `no` / `yes` / `cpu` / `net` / `mem`（`src/config.c:cluster_slot_stats_enum`）。被统计的原始数据是每槽位的 `kvstoreDictMetadata`（`src/server.h:alloc_size`：alloc_size / cpu_usec / network_bytes_in / network_bytes_out），回复里的字段名在 `src/cluster_slot_stats.c:addReplySlotStat`。

> 一个容易搞错的点：**`cluster_slot_stats.c` 不产出任何 INFO section**。`INFO` 的 cluster 段只有一行 `cluster_enabled`（`src/server.c:genRedisInfoString`）；要看槽位统计得用 `CLUSTER SLOT-STATS` 命令。

### 与网文 / 7.x 的差异

| 网文 / 7.x 的说法 | 本树实测 | 出处 |
| --- | --- | --- |
| 集群代码都在 `src/cluster.c` | 拆成 `cluster.c` / `cluster_legacy.c` / `cluster_asm.c` / `cluster_slot_stats.c` | `src/cluster.c` |
| 头文件叫 `src/redisCluster.h` | **该文件不存在**；常量在 `src/cluster.h`，节点结构体在 `src/cluster_legacy.h` | `src/cluster.h:CLUSTER_SLOTS` |
| `clusterCron` 在 `src/cluster.c` | 在 `src/cluster_legacy.c` | `src/cluster_legacy.c:clusterCron` |
| `clusterNode` 结构体在 `src/cluster.h` | 在 `src/cluster_legacy.h` | `src/cluster_legacy.h:_clusterNode` |
| 「Redis 8 引入 namespaces，槽位数随 namespace 变化」 | **不成立**：全树 0 命中，本树仍是全局 16384 槽位；新概念是 **shard** | `CLUSTER_SLOTS` |
| `clusterUpdateSlotsWithSlaves` / `clusterManualFailover` / `clusterStartFailover` | 全部**不存在**，实际是 `clusterUpdateSlots` / `clusterHandleManualFailover` / `clusterSendMFStart` | 见 13.7 |
| `clusterCommandLegacy` | **不存在**；分派靠 `clusterCommand` 的 strcasecmp 链 + `clusterCommandSpecial` | `src/cluster.c:clusterCommand`、`src/cluster_legacy.c:clusterCommandSpecial` |

> 一个常见的坑：`src/cluster.c` 不是「薄抽象层」。它同时含客户端逻辑。找 `getNodeByQuery` 要去 `src/cluster.c:getNodeByQuery`，别在 `src/cluster_legacy.c` 里翻。

## 13.2 16384 个槽位

这一节回答：**16384 这个数字定义在哪？一条 key 到槽位的计算链路是什么？**

常量都在 `src/cluster.h` 顶部：

```c
// src/cluster.h:22-29
#define CLUSTER_SLOT_MASK_BITS 14 /* Number of bits used for slot id. */
#define CLUSTER_SLOTS (1<<CLUSTER_SLOT_MASK_BITS) /* Total number of slots in cluster mode, which is 16384. */
#define CLUSTER_SLOT_MASK ((unsigned long long)(CLUSTER_SLOTS - 1)) /* Bit mask for slot id stored in LSB. */
#define INVALID_CLUSTER_SLOT (-1) /* Invalid slot number. */
#define CLUSTER_CROSSSLOT  (-2)
#define CLUSTER_OK 0            /* Everything looks ok */
#define CLUSTER_FAIL 1          /* The cluster can't work */
#define CLUSTER_NAMELEN 40      /* sha1 hex length */
```

`CLUSTER_SLOTS` 是 `1<<14`，即 16384。注意 `CLUSTER_SLOT_MASK` 这个宏定义了，但 `keyHashSlot` 里**没有用它**，而是硬编码了 `& 0x3FFF`（等价于 16383）—— 这是这棵树里一处历史遗留的小不一致。

### key → slot 的完整计算链路

链路一共四跳，全在 `src/cluster.h` 里，是一个 `static inline`：

```c
// src/cluster.h:60-79
static inline unsigned int keyHashSlot(const char *key, int keylen) {
    int s, e; /* start-end indexes of { and } */

    for (s = 0; s < keylen; s++)
        if (key[s] == '{') break;

    /* No '{' ? Hash the whole key. This is the base case. */
    if (likely(s == keylen)) return crc16(key,keylen) & 0x3FFF;

    /* '{' found? Check if we have the corresponding '}'. */
    for (e = s+1; e < keylen; e++)
        if (key[e] == '}') break;

    /* No '}' or nothing between {} ? Hash the whole key. */
    if (e == keylen || e == s+1) return crc16(key,keylen) & 0x3FFF;

    /* If we are here there is both a { and a } on its right. Hash
     * what is in the middle between { and }. */
    return crc16(key+s+1,e-s-1) & 0x3FFF;
}
```

拆开看：**找第一个 `{`**→ 没有 `{` 就整串做 CRC16→ 找到 `{` 再找 `}`，没有 `}` 或 `{}` 为空仍整串做→ 有非空 `{...}` 就只对花括号中间那一段做（`src/cluster.h:keyHashSlot`）→ 最后取 CRC16 结果的低 14 位（`& 0x3FFF`）得到槽位号。

CRC16 的实现是查表法，表是 file-static 的 `crc16tab`（`src/crc16.c:crc16tab`），函数在 `crc16()`。`src/crc16.c:crc16` 的注释说得很清楚：这是 CCITT 标准，实际是 **XMODEM CRC-16**，对 `"123456789"` 的输出是 `31C3`。

> **全树没有 `crc16_table` 这个 extern 符号**，网文里引用它会编译不过。

### hash tag：让多个 key 落进同一个槽

`keyHashSlot` 的第 3、4 步就是 **hash tag** 机制：`{user1000}.profile` 和 `{user1000}.settings` 只哈希 `user1000` 这一段，所以必然同槽。这是「多键命令在集群里能跑」的唯一办法，13.8 节会回到这里。

### 命令与 slot → node

`CLUSTER KEYSLOT <key>` 是内联在 `clusterCommand` 里的，没有独立函数（`src/cluster.c:clusterCommand`）。槽位号本身的范围校验在 `getSlotOrReply`，越界回 `Invalid or out of range slot`（`src/cluster.c:getSlotOrReply`）。

槽位到节点的映射是**一张数组**，不是哈希表：`server.cluster->slots[CLUSTER_SLOTS]`（`src/cluster_legacy.h:slots`），查询函数 `getNodeBySlot` 在 `src/cluster_legacy.c:getNodeBySlot`，直接返回 `server.cluster->slots[slot]`。

于是「key 落在哪个节点」的完整链路是：`key` → `keyHashSlot()`（`src/cluster.h:keyHashSlot`）→ `crc16() & 0x3FFF`（`src/crc16.c:crc16`）→ `slot ∈ [0, 16384)` → `getNodeBySlot(slot)`（`src/cluster_legacy.c:getNodeBySlot`）→ `server.cluster->slots[slot]`（`src/cluster_legacy.h:slots`）→ `clusterNode`。

## 13.3 这棵树的新概念：shard（分片）

这一节回答：**网文里说的「Redis 8 引入 namespaces」在这棵树里成立吗？**

**不成立。** 全树 grep 的结果是：

- `src/` 里 `namespace` 只有 6 处命中，全部无关（`src/crcspeed.c`、`src/keymeta.h`、`src/lzfP.h`、`tlsConfigure()`、`src/tls.c:tlsConfigure`、`src/tls.c:configureServerSSLContext`）；
- `CLUSTER_NAMESPACE` 这类标识符：**0 命中**；
- 槽位数仍是全局 16384，`src/cluster.h:CLUSTER_SLOTS` 一行没变。

网文里「Redis 8 引入 namespaces + 每个 namespace 一套槽位」的说法，在 `/work/ai/cwork/redis` 这棵树上**没有任何代码支撑**。本树对应的新概念是 **shard（分片）**。

### shard 是什么

shard 是**节点的分组**：一个主节点 + 它的所有副本构成一个 shard。shard 有自己的 ID（`shard_id`，40 字节十六进制，和 node id 同长）。

- `src/cluster_legacy.h:ctime` — `char shard_id[CLUSTER_NAMELEN]; /* shard id, hex string, sha1-size */`
- `src/cluster_legacy.h:shards` — `dict *shards; /* Hash table of shard_id -> list (of nodes) structures */`

命令层面有两个新入口：`CLUSTER MYSHARDID` 和 `CLUSTER SHARDS`，分派在 `src/cluster.c:clusterCommand`，帮助文本在 `clusterCommandHelp()` 和 `src/cluster.c:clusterCommandHelp`。

`CLUSTER MYSHARDID` 的实现只有八行：

```c
// src/cluster.c:904-911
void clusterCommandMyShardId(client *c) {
    char *sid = clusterNodeGetShardId(getMyClusterNode());
    if (sid) {
        addReplyBulkCBuffer(c,sid, CLUSTER_NAMELEN);
    } else {
        addReplyError(c, "No shard ID yet");
    }
}
```

`CLUSTER SHARDS` 的实现在 `src/cluster.c:clusterCommandShards`，遍历 `clusterGetShardIterator()`，对每个 shard 输出「槽位区间 + 主节点 + 副本集合」。

### shard 与 slot 的关系

这是最容易搞混的一对。对照表：

| | slot（槽位） | shard（分片） |
| --- | --- | --- |
| 是什么 | 一个数字，0–16383 | 一组节点（1 主 + N 副本） |
| 全局唯一吗 | 是，全集群共用一张 16384 的表 | 是，每个 shard 有一个 40 字节 shard id |
| 存在哪 | `server.cluster->slots[]`，`src/cluster_legacy.h:slots` | `server.cluster->shards` 字典，`src/cluster_legacy.h:shards` |
| 怎么分 | key 的 CRC16 低 14 位决定 | 实现/运维决定，一组节点一个 shard |
| 一对多关系 | 一个 slot 属于**恰好一个**节点 | 一个 shard 的主节点持有**一批** slot |
| 查询命令 | `CLUSTER KEYSLOT` | `CLUSTER MYSHARDID`、`CLUSTER SHARDS` |

一句话：**slot 决定「key 归谁」，shard 决定「节点怎么编队」。** shard 并没有改变槽位的分配规则 —— 仍然是全局 16384 个槽位。

shard id 会写进 `nodes.conf`，作为 aux 字段：

- `src/cluster_legacy.c:auxFieldHandlers` — `{"shard-id", auxShardIdSetter, auxShardIdGetter, auxShardIdPresent},`
- `src/cluster_legacy.c:clusterLoadConfig` — 加载 `nodes.conf` 时副本**继承主节点的 shard_id**（`memcpy(n->shard_id, master->shard_id, CLUSTER_NAMELEN)`），所以一个 shard 在文件里是「主 + 若干副本共享同一个 shard id」；
- `clusterLoadConfig()` — 老版本生成的 `nodes.conf` 里没有 shard_id，代码会补上。

另外，`src/cluster_legacy.c:getMyShardSlotCount` 的 `getMyShardSlotCount()` 返回的是**主节点**的 `numslots` —— 因为副本自己不持有槽位。

## 13.4 节点与 nodes.conf

这一节回答：**节点的状态存在哪？`CLUSTER NODES` 那行输出是怎么拼出来的？**

### clusterNode 结构体与 flags

节点结构体在 `src/cluster_legacy.h:_clusterNode`，与本文相关的字段：

| 字段 | 位置 | 含义 |
| --- | --- | --- |
| `char name[CLUSTER_NAMELEN]` | `src/cluster_legacy.h:ctime` | 节点 ID，40 字节 SHA1 十六进制 |
| `char shard_id[CLUSTER_NAMELEN]` | 同上 | 所属 shard 的 ID |
| `int flags` | 同上 | 见下 |
| `unsigned char slots[CLUSTER_SLOTS/8]` | `src/cluster_legacy.h:configEpoch` | 位图：本节点持有哪些槽位 |
| `clusterNode **slaves` / `clusterNode *slaveof` / `list *fail_reports` | `src/cluster_legacy.h:numslaves`、`src/cluster_legacy.h:fail_reports` | 副本数组 / 主节点指针 / 报告过它故障的节点列表 |

flags 定义在 `src/cluster_legacy.h`，**不在 `src/cluster.h`**：

```c
// src/cluster_legacy.h:59-79
#define CLUSTER_NODE_MASTER 1     /* The node is a master */
#define CLUSTER_NODE_SLAVE 2      /* The node is a slave */
#define CLUSTER_NODE_PFAIL 4      /* Failure? Need acknowledge */
#define CLUSTER_NODE_FAIL 8       /* The node is believed to be malfunctioning */
#define CLUSTER_NODE_MYSELF 16    /* This node is myself */
#define CLUSTER_NODE_HANDSHAKE 32 /* We have still to exchange the first ping */
#define CLUSTER_NODE_NOADDR   64  /* We don't know the address of this node */
#define CLUSTER_NODE_MEET 128     /* Send a MEET message to this node */
#define CLUSTER_NODE_MIGRATE_TO 256 /* Master eligible for replica migration. */
#define CLUSTER_NODE_NOFAILOVER 512 /* Slave will not try to failover. */
#define CLUSTER_NODE_EXTENSIONS_SUPPORTED 1024 /* This node supports extensions. */
#define CLUSTER_NODE_NULL_NAME "\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000\000"

#define nodeIsMaster(n) ((n)->flags & CLUSTER_NODE_MASTER)
#define nodeIsSlave(n) ((n)->flags & CLUSTER_NODE_SLAVE)
#define nodeInHandshake(n) ((n)->flags & CLUSTER_NODE_HANDSHAKE)
#define nodeHasAddr(n) (!((n)->flags & CLUSTER_NODE_NOADDR))
#define nodeTimedOut(n) ((n)->flags & CLUSTER_NODE_PFAIL)
#define nodeFailed(n) ((n)->flags & CLUSTER_NODE_FAIL)
#define nodeCantFailover(n) ((n)->flags & CLUSTER_NODE_NOFAILOVER)
#define nodeSupportsExtensions(n) ((n)->flags & CLUSTER_NODE_EXTENSIONS_SUPPORTED)
```

其中 `CLUSTER_NODE_PFAIL`（4）和 `CLUSTER_NODE_FAIL`（8）是 13.6 节的主角；`CLUSTER_NODE_NOFAILOVER`（512）表示该副本不参与故障转移。

> **不存在 `CLUSTER_NODE_NOFLAGOVERRIDE`** —— 网文里出现这个名字，说明作者在写「不存在的东西」。

### nodes.conf 的读写

`nodes.conf` 就是 `CLUSTER NODES` 输出的持久化版本 —— `src/cluster_legacy.c:clusterSaveConfig` 一句话说清：`/* Cluster node configuration is exactly the same as CLUSTER NODES output. */`

**读**：`clusterLoadConfig`（`src/cluster_legacy.c:clusterLoadConfig`）。要点：

- `src/cluster_legacy.c:clusterLoadConfig` — 每行缓冲区按 `1024+CLUSTER_SLOTS*128` 分配，因为一行里可能带上万个槽位；
- `clusterLoadConfig()` — 用 `sdssplitargs` 切分，**不是 sscanf**；
- `clusterLoadConfig()` — 普通节点行至少 8 个字段，少于 8 个直接报错；
- `clusterLoadConfig()` — 第二列格式是 `ip:port[@cport][,hostname][,aux=val]*]`，用 `sdssplitlen` 按逗号切 aux 字段。

flags 列的解析就是一张字符串表：`myself` / `master` / `slave` / `fail?` / `fail` / `handshake` / `noaddr` / `nofailover`，逐个 `strcasecmp` 比对后置位；`noflags` 忽略其它标志；出现表里没有的字符串直接 `serverPanic("Unknown flag in redis cluster config file")`（`src/cluster_legacy.c:clusterLoadConfig`）。

注意 `fail?` 与 `fail` 的区别，就是 PFAIL 与 FAIL 的区别 —— **文件里的一个问号就是一级判定**。

**写**：`clusterSaveConfig`。要点是「先写临时文件再 rename」的原子替换 —— `clusterSaveConfig()` 把 `CLUSTER NODES` 描述拼上 `vars currentEpoch ... lastVoteEpoch ...`，`clusterSaveConfig()` 生成带 pid 和时间戳的临时文件名，`src/cluster_legacy.c:clusterSaveConfig` 用 `rename()` 原子替换。`src/cluster_legacy.c:clusterLockConfig` 的 `clusterLockConfig` 用 flock 加锁，避免多个实例同时写。

### CLUSTER NODES 输出格式

格式串由 `clusterGenNodeDescription`（`src/cluster_legacy.c:clusterGenNodeDescription`）拼出来：

```c
// src/cluster_legacy.c:5632-5645
sds clusterGenNodeDescription(client *c, clusterNode *node, int tls_primary) {
    int j, start;
    sds ci;
    int port = clusterNodeClientPort(node, tls_primary);

    /* Node coordinates */
    ci = sdscatlen(sdsempty(),node->name,CLUSTER_NAMELEN);
    ci = sdscatfmt(ci," %s:%i@%i",
        node->ip,
        port,
        node->cport);
    if (sdslen(node->hostname) != 0) {
        ci = sdscatfmt(ci,",%s", node->hostname);
    }
```

各列含义：

| 列 | 含义 | 出处 |
| --- | --- | --- |
| 1 | 节点 ID（40 字节 hex） | `src/cluster_legacy.c:clusterGenNodeDescription` |
| 2 | `ip:port@bus-port[,hostname]` | 同上 |
| 3 | flags（逗号分隔） | `src/cluster_legacy.c:representClusterNodeFlags` |
| 4 | master id，无主为 `-` | `clusterGenNodeDescription` |
| 5-8 | ping sent / pong received / config epoch / link 状态 | `clusterGenNodeDescription` |
| 9+ 与末 | 槽位（`123` 或区间 `0-5460`）与迁移标记 `[123->-<nodeid>]` / `[123-<-<nodeid>]` | `clusterGenNodeDescription` |

flags 列的字符串表在 `src/cluster_legacy.c:redisNodeFlagsTable`，只有八个：`myself` / `master` / `slave` / `fail?` / `fail` / `handshake` / `noaddr` / `nofailover`。

## 13.5 MOVED 与 ASK

在[槽迁移](/labs/redis/#cluster)里让一个键先于槽主变更而移动。哪一次重试应该携带 ASKING，哪一次应该更新本地槽表？

这一节回答：**客户端拿到 `-MOVED` 和 `-ASK` 该怎么办？两者差在哪？**

这是读者最容易搞混的一对。**一句话区别**：

> **MOVED = 这个槽位永久归另一个节点了，你以后都去那里。**
> **ASK = 这个槽位正在迁移中，这一条命令临时去那边，但归属还没变。**

### 服务端怎么决定回哪个

决定点在 `getNodeByQuery`（`src/cluster.c:getNodeByQuery`；声明在 `src/cluster.h:getNodeByQuery`，属共享实现）。三个关键分支：

**（1）迁移中、且本节点缺 key → ASK**

```c
// src/cluster.c:1478-1487
    if (migrating_slot && missing_keys) {
        /* If we have keys but we don't have all keys, we return TRYAGAIN */
        if (existing_keys) {
            if (error_code) *error_code = CLUSTER_REDIR_UNSTABLE;
            return NULL;
        } else {
            if (error_code) *error_code = CLUSTER_REDIR_ASK;
            return getMigratingSlotDest(slot);
        }
    }
```

注意「一部分 key 有、一部分没有」时回的是 **TRYAGAIN**（`CLUSTER_REDIR_UNSTABLE`），不是 ASK —— 因为多键命令没法拆开分发给两个节点。

**（2）导入中、且客户端带了 ASKING → 本地服务**（`src/cluster.c:getNodeByQuery`）。**ASKING** 是客户端在发真正命令之前必须先发的一条命令，它让目标节点知道「这条命令是重定向过来的临时请求」。

**（3）基础情形：槽位归别人 → MOVED**（`src/cluster.c:getNodeByQuery`）：`if (n != myself && error_code) *error_code = CLUSTER_REDIR_MOVED;`

### 重定向串的格式

所有重定向串都在 `clusterRedirectClient`（`src/cluster.c:clusterRedirectClient`）里产生。MOVED/ASK 那段：

```c
// src/cluster.c:1553-1561
    } else if (error_code == CLUSTER_REDIR_MOVED ||
               error_code == CLUSTER_REDIR_ASK)
    {
        /* Report TLS ports to TLS client, and report non-TLS port to non-TLS client. */
        int port = clusterNodeClientPort(n, shouldReturnTlsInfo());
        addReplyErrorSds(c,sdscatprintf(sdsempty(),
                                        "-%s %d %s:%d",
                                        (error_code == CLUSTER_REDIR_ASK) ? "ASK" : "MOVED",
                                        hashslot, clusterNodePreferredEndpoint(n), port));
```

格式是 `-<MOVED|ASK> <slot> <host>:<port>`。**全树只有这一处产生 MOVED/ASK 字面量**（`src/cluster.c:clusterRedirectClient`），加上三个消费者：`cliReadReply()`、`src/redis-cli.c:cliReadReply`、`src/redis-benchmark.c:readHandler`。

### redis-cli 怎么处理

`redis-cli -c` 开启集群模式后，收到 MOVED/ASK 会自动重连并重发。识别逻辑内联在 `cliReadReply` 里（`src/redis-cli.c:cliReadReply`）：它用 `strchr`/`strrchr` 拆出 slot 号与 host:port，然后置两个标志位：

```c
// src/redis-cli.c:2413-2416
        config.cluster_reissue_command = 1;
        if (!strncmp(reply->str,"ASK ",4)) {
            config.cluster_send_asking = 1;
        }
```

标志位定义在 `src/redis-cli.c:config`。注意 **`cluster_send_asking` 只有 ASK 才置位**，MOVED 不置。

ASK 的特殊处理是：重连之后先发一条 `ASKING`，再发真正的命令 —— `cliSendAsking` 在 `src/redis-cli.c:cliSendAsking`，注释写得很清楚：`* In cluster, if server replies ASK, we will redirect to a different node. Before sending the real command, we need to send ASKING command first. *`

重发的循环在 `src/redis-cli.c:issueCommandRepeat`：`cluster_reissue_command` 为真就 `continue` 回到循环开头，重连、发 ASKING、再发命令。

> 顺带一提：**`redis-cli` 不处理 TRYAGAIN 和 CLUSTERDOWN**（在 `src/redis-cli.c` 里 grep 这两个串是 0 命中），遇到会当普通错误打出来。

## 13.6 故障检测：PFAIL 与 FAIL

这一节回答：**一个节点怎么知道另一个节点挂了？「我以为它挂了」和「大家以为它挂了」在代码里差在哪？**

### 两级判定

| | PFAIL（Possibly Fail） | FAIL |
| --- | --- | --- |
| 判定者 | **单个节点的主观判断** | **多数节点（quorum）达成一致** |
| 触发条件 | 本节点超过 `cluster-node-timeout` 没收到回应 | 收集到的故障报告数 ≥ `size/2 + 1` |
| 是否广播 | 不广播 | 广播 `CLUSTERMSG_TYPE_FAIL` |
| 能否触发选主 | 不能 | 能 |

### 第一级：PFAIL，在 clusterCron 里

`clusterCron` 在 `src/cluster_legacy.c:clusterCron`，由 `src/server.c:serverCron` 在 `run_with_period(100)` 里调用。PFAIL 判定在这里：

```c
// src/cluster_legacy.c:5116-5131
        mstime_t node_delay = (ping_delay < data_delay) ? ping_delay :
                                                          data_delay;

        if (node_delay > server.cluster_node_timeout) {
            /* Timeout reached. Set the node as possibly failing if it is
             * not already in this state. */
            if (!(node->flags & (CLUSTER_NODE_PFAIL|CLUSTER_NODE_FAIL))) {
                node->flags |= CLUSTER_NODE_PFAIL;
                update_state = 1;
                if (clusterNodeIsMaster(myself) && server.cluster->size == 1) {
                    markNodeAsFailingIfNeeded(node);                    
                } else {
                    serverLog(LL_DEBUG,"*** NODE %.40s possibly failing", node->name);
                }
            }
        }
```

两个细节值得注意：`node_delay` 取 `ping_delay` 和 `data_delay` 的**较小者** —— 因为 cluster bus 链路同时跑业务数据，收到数据也算活着；单主集群（`server.cluster->size == 1`）没有别人可以商量，直接升级成 FAIL。

### 第二级：PFAIL → FAIL，需要 quorum

升级在 `markNodeAsFailingIfNeeded`：

```c
// src/cluster_legacy.c:1942-1960
void markNodeAsFailingIfNeeded(clusterNode *node) {
    int failures;
    int needed_quorum = (server.cluster->size / 2) + 1;

    if (!nodeTimedOut(node)) return; /* We can reach it. */
    if (nodeFailed(node)) return; /* Already FAILing. */

    failures = clusterNodeFailureReportsCount(node);
    /* Also count myself as a voter if I'm a master. */
    if (clusterNodeIsMaster(myself)) failures++;
    if (failures < needed_quorum) return; /* No weak agreement from masters. */

    serverLog(LL_NOTICE,
        "Marking node %.40s (%s) as failing (quorum reached).", node->name, node->human_nodename);

    /* Mark the node as failing. */
    node->flags &= ~CLUSTER_NODE_PFAIL;
    node->flags |= CLUSTER_NODE_FAIL;
    node->fail_time = mstime();
```

- quorum 是 `size/2 + 1`（多数派），`markNodeAsFailingIfNeeded()`；主节点自己也算一票（`src/cluster_legacy.c:markNodeAsFailingIfNeeded`）；
- 升级后 `clusterSendFail(node->name)` 广播出去，其他节点收到后也置上 FAIL 标志（`src/cluster_legacy.c:clusterProcessPacket`）；
- 节点恢复后由 `clearNodeFailureIfNeeded`（`src/cluster_legacy.c:clearNodeFailureIfNeeded`）撤销。

### 超时阈值：cluster-node-timeout

服务端配置名是 **`cluster-node-timeout`**，默认值 **15000 毫秒**：

- `src/config.c:static_configs` — `createLongLongConfig("cluster-node-timeout", NULL, MODIFIABLE_CONFIG, 0, LLONG_MAX, server.cluster_node_timeout, 15000, INTEGER_CONFIG, NULL, NULL),`

> **不存在 `cluster-timeout` 这个服务端配置名。** `cluster-timeout` 只是 `redis-cli` 的命令行选项（`src/redis-cli.c:parseOptions`），服务端读的是 `cluster-node-timeout`。

这个值还被当成别的用途：`src/cluster_legacy.c:clusterHandleSlaveFailover` 里，故障转移的投票超时是 `cluster_node_timeout * 2`，但**下限是 2000 毫秒**（`auth_retry_time` 又是它的两倍）。

### 集群整体状态：CLUSTER_OK / CLUSTER_FAIL

节点级判定之外还有集群级状态，由 `clusterUpdateState`（`src/cluster_legacy.c:clusterUpdateState`）计算，两个决定因素：

1. **槽位是否全覆盖**（`src/cluster_legacy.c:clusterUpdateState`）：`server.cluster_require_full_coverage` 打开时，遍历 16384 个槽位，只要有槽位没绑定或绑定在 FAIL 节点上，状态就是 FAIL；
2. **是否处于少数派**：可达主节点数 `< (size/2 + 1)` 时状态为 FAIL。

状态落定在 `src/cluster_legacy.c:clusterUpdateState`，会打日志 `Cluster state changed: ok/fail`。

**状态只有两个值**：`CLUSTER_OK`（0）和 `CLUSTER_FAIL`（1），定义在 `src/cluster.h:CLUSTER_OK`。**没有 `CLUSTER_DOWN` 常量** —— down 是用 `CLUSTER_FAIL` + 错误串 `-CLUSTERDOWN ...` 表达的。

`cluster-require-full-coverage` 默认开启（`src/config.c:static_configs`）。

## 13.7 故障转移与槽位修复

这一节回答：**主节点挂了之后、副本怎么顶上？槽位怎么跟着搬？**

### 自动故障转移

驱动函数是 `clusterHandleSlaveFailover`，前置条件写在 `src/cluster_legacy.c:clusterHandleSlaveFailover`：我是副本；我的主被标成 FAIL（或这是一次手动故障转移）；没有设置 `cluster-replica-no-failover`；我的主持有槽位（`numslots != 0`）。

副本选谁：按复制 offset 排名，函数是 `clusterGetSlaveRank`。`src/cluster_legacy.c:clusterGetSlaveRank` 的注释说明：offset 更好的副本更可能当选。拿到票之后 `clusterFailoverReplaceYourMaster`（`src/cluster_legacy.c:clusterFailoverReplaceYourMaster`）把自己提升为主。

### 手动故障转移：CLUSTER FAILOVER

命令实现在 `src/cluster_legacy.c:clusterCommandSpecial`，有三个模式：

```c
// src/cluster_legacy.c:6551-6567
    } else if (!strcasecmp(c->argv[1]->ptr,"failover") &&
               (c->argc == 2 || c->argc == 3))
    {
        /* CLUSTER FAILOVER [FORCE|TAKEOVER] */
        int force = 0, takeover = 0;

        if (c->argc == 3) {
            if (!strcasecmp(c->argv[2]->ptr,"force")) {
                force = 1;
            } else if (!strcasecmp(c->argv[2]->ptr,"takeover")) {
                takeover = 1;
                force = 1; /* Takeover also implies force. */
            } else {
                addReplyErrorObject(c,shared.syntaxerr);
                return 1;
            }
        }
```

| 模式 | 语义 | 代码位置 |
| --- | --- | --- |
| 不带参数 | 优雅切换：先和主对齐 offset，再切 | `src/cluster_legacy.c:clusterCommandSpecial` |
| `FORCE` | 强制切换，不与主协商 offset | 同上 |
| `TAKEOVER` | 接管：直接生成新 config epoch、抢占主节点的槽位并广播 | 同上 |

前置检查：只能发给副本（`You should send CLUSTER FAILOVER to a replica`）；不知道自己的主；主已挂但没加 FORCE（`src/cluster_legacy.c:clusterCommandSpecial`）。

优雅模式的时限是 `CLUSTER_MF_TIMEOUT` = 5000 毫秒（`src/cluster_legacy.h:CLUSTER_MF_TIMEOUT`），设置在 `clusterCommandSpecial()`。流程状态机是 `clusterHandleManualFailover`（`src/cluster_legacy.c:clusterHandleManualFailover`）：副本把自己的复制 offset 追平到主暂停写时宣布的 offset，才允许开始切；追平之前一直是 `mf_master_offset == -1`，直接返回。优雅模式第一步是给主发 `MFSTART` 消息，`clusterSendMFStart` 在 `src/cluster_legacy.c:clusterSendMFStart`，调用点 `src/cluster_legacy.c:clusterCommandSpecial`。

### 槽位修复

故障转移完成后，新主节点要**接管主节点原来的槽位**。这个动作由 `clusterUpdateSlots` 完成：

```c
// src/cluster_legacy.c:5912-5931
void clusterUpdateSlots(client *c, unsigned char *slots, int del) {
    int j;
    for (j = 0; j < CLUSTER_SLOTS; j++) {
        if (slots[j]) {
            int retval;
                
            /* If this slot was set as importing we can clear this
             * state as now we are the real owner of the slot. */
            if (server.cluster->importing_slots_from[j])
                server.cluster->importing_slots_from[j] = NULL;

            /* Cancel any ASM task that overlaps with the slot. */
            clusterAsmCancelBySlot(j, "slots configuration updated");

            retval = del ? clusterDelSlot(j) :
                           clusterAddSlot(myself,j);
            serverAssertWithInfo(c,NULL,retval == C_OK);
        }
    }
}
```

- `del` 为真表示**删除**槽位（旧的分配），为假表示**添加**槽位（新的分配）；
- 槽位归属的配置版本由 `clusterUpdateSlotsConfigWith`（`src/cluster_legacy.c:clusterUpdateSlotsConfigWith`）随 cluster bus 消息广播出去，让所有节点一致；
- 一旦槽位配置变了，和这些槽位重叠的 ASM 任务会被取消（`src/cluster_legacy.c:clusterUpdateSlots`）。

配套的三个函数：`clusterAddSlot`（`src/cluster_legacy.c:clusterAddSlot`）、`clusterDelSlot`（`src/cluster_legacy.c:clusterDelSlot`）、`clusterMoveNodeSlots`（`src/cluster_legacy.c:clusterMoveNodeSlots`）。

> 网文里常被点名的 `clusterUpdateSlotsWithSlaves` 在这棵树里**不存在**。

## 13.8 集群下的多键限制

这一节回答：**为什么 `MSET a b` 在集群里报 `-CROSSSLOT`？这个检查在代码里发生在哪里？**

### 错误串的产生点

全树只有一处（`src/cluster.c:clusterRedirectClient`）：

```c
// src/cluster.c:1541-1541
        addReplyError(c,"-CROSSSLOT Keys in request don't hash to the same slot");
```

### 判定函数

`extractSlotFromKeysResult`（`src/cluster.c:extractSlotFromKeysResult`，声明在 `src/cluster.h:extractSlotFromKeysResult`，属共享实现）：

```c
// src/cluster.c:1225-1241
int extractSlotFromKeysResult(robj **argv, getKeysResult *keys_result) {
    if (keys_result->numkeys == 0 || !server.cluster_enabled)
        return INVALID_CLUSTER_SLOT;

    int first_slot = INVALID_CLUSTER_SLOT;
    for (int j = 0; j < keys_result->numkeys; j++) {
        robj *this_key = argv[keys_result->keys[j].pos];
        int this_slot = (int)keyHashSlot((char*)this_key->ptr, sdslen(this_key->ptr));

        if (first_slot == INVALID_CLUSTER_SLOT)
            first_slot = this_slot;
        else if (first_slot != this_slot) {
            return CLUSTER_CROSSSLOT;
        }
    }
    return first_slot;
}
```

返回 `CLUSTER_CROSSSLOT`（-2，定义在 `src/cluster.h:CLUSTER_CROSSSLOT`）就说明跨槽了。

### 完整的调用链

`processCommand` → `preprocessCommand`（`src/server.c:preprocessCommand`）先调 `extractKeysAndSlot`（`src/db.c:extractKeysAndSlot`），里面最终走到 `extractSlotFromKeysResult`；返回 `CLUSTER_CROSSSLOT` 时置标记位 `CLIENT_READ_CROSS_SLOT`（= 16，定义在 `src/server.h:CLIENT_READ_CROSS_SLOT`）并把 slot 重置为 `INVALID_CLUSTER_SLOT`。`getNodeByQuery` 里还有第二道保险：`getNodeByQuery()` 的快速路径，以及 `src/cluster.c:getNodeByQuery` 的在线判定。

### 为什么是槽位而不是节点来决定归属

这是本节最值得想清楚的一点。因为**槽位是可以随时搬家的，节点不是**。

| | 槽位（slot） | 节点（node） |
| --- | --- | --- |
| 数量 | 固定 16384 个 | 随时增减 |
| 归属 | 会随扩缩容 / reshard 改变 | 节点本身有 id，身份稳定 |
| 客户端能否预知 | **能**：算 CRC16 就能算出来 | 不能：得先查拓扑才知道谁活着 |

如果用「节点」来定位 key，客户端必须先做一次拓扑查询才能确定往哪发 —— 这等于给每一次 `GET` 加了一次前置 RPC。而用槽位，客户端**纯本地计算**就能知道 key 属于哪个槽位；至于「这个槽位现在归哪个节点」，由一次 MOVED 重定向来纠正（重定向是偶发的、一次性的）。

这正是 Redis Cluster 用「槽位间接层」而不是「直接路由到节点」的全部理由。代价就是**同槽约束**：一个命令涉及多个 key 时，它们必须落在同一个槽位，否则一个节点没法原子地处理它们。

### 客户端怎么绕过

只有一条路：**hash tag**。用 `{...}` 把相关 key 包起来，让它们哈希到同一段内容，从而同槽：

```
{user1000}:profile
{user1000}:settings
```

`keyHashSlot` 只哈希 `{user1000}` 这一段，所以两者必然同槽。`src/cluster.h:keyHashSlot` 的注释也说了，hash tag 的设计意图正是「force certain keys to be in the same node」。

顺带一个细节：`patternHashSlot` 在模式串里遇到 `*`、`?`、`[` 或转义符 `\` 时**返回 -1**，因为无法静态推断它匹配哪些槽位（注释在 `src/cluster.c:patternHashSlot`）。

## 13.9 本章要点回顾

### 关键要点

1. **集群代码被拆成四层**：`cluster.c`（共用 + 客户端逻辑）、`cluster_legacy.c`（cluster bus 实现）、`cluster_asm.c`（原子槽位迁移）、`cluster_slot_stats.c`（每槽位统计）；`src/cluster.h:clusterInit` 与 `src/cluster.h:getNodeByQuery` 把「机制相关」和「共用」两类函数分开声明。
2. **槽位仍是全局 16384 个**（`src/cluster.h:CLUSTER_SLOTS`），计算链路是 `keyHashSlot`（`src/cluster.h:keyHashSlot`）→ `crc16`（`src/crc16.c:crc16`）→ `& 0x3FFF` → `getNodeBySlot`（`src/cluster_legacy.c:getNodeBySlot`）。
3. **网文的「Redis 8 引入 namespaces」在这棵树里不成立**：`namespace` 在 `src/` 里只有 6 处无关命中；本树的新概念是 **shard**（`src/cluster.c:clusterCommandMyShardId`、`src/cluster.c:clusterCommandShards`），shard 是节点分组，槽位分配规则没变。
4. **节点状态存在 flags 里**（`src/cluster_legacy.h:CLUSTER_NODE_MASTER`），`nodes.conf` 与 `CLUSTER NODES` 输出格式完全相同，写入走「临时文件 + rename」原子替换（`src/cluster_legacy.c:clusterSaveConfig`）。
5. **MOVED 与 ASK 的区别是「永久」与「临时」**：MOVED 表示槽位永久换主，ASK 只对这一条命令有效，且客户端必须先发 `ASKING`（`src/redis-cli.c:cliSendAsking`）。
6. **故障判定分两级**：PFAIL 是单节点主观超时（`src/cluster_legacy.c:clusterCron`），FAIL 需要多数派 `size/2 + 1`（`markNodeAsFailingIfNeeded()`、`src/cluster_legacy.c:markNodeAsFailingIfNeeded`），靠 `clusterSendFail` 广播。
7. **超时阈值是 `cluster-node-timeout`，默认 15000 毫秒**（`src/config.c:static_configs`）；不存在 `cluster-timeout` 这个服务端配置名。
8. **集群状态只有 CLUSTER_OK / CLUSTER_FAIL 两个值**（`src/cluster.h:CLUSTER_OK`），down 用 `-CLUSTERDOWN` 错误串表达，没有 `CLUSTER_DOWN` 常量。
9. **跨槽多键被拒是因为槽位会搬家而节点不会**：客户端本地算得出槽位、算不出节点，MOVED 负责纠正拓扑；代价就是多键必须同槽，办法是 hash tag。

## 13.10 接下来

- **第 14 章**《Sentinel：主从切换的状态机》：本文讲的 Cluster 故障转移是「副本 + cluster bus 投票」；Sentinel 是另一套 —— 独立进程盯着主从，靠 `quorum` 决定是否切换。两者都叫「切主」，机制完全不同。

> **一条纪律**：集群问题排查的第一现场永远是 `CLUSTER NODES`。看两列：
> 一列是 **flags**（`fail?` 还是 `fail`），告诉你这是 PFAIL 还是已经确认的 FAIL；
> 另一列是**槽位区间**，告诉你数据到底在谁手上。
> `CLUSTER NODES` 一行里就能同时回答「谁挂了」和「谁的槽位没人接」。

## 引用

本文涉及的结构体、宏与函数，均取自 Redis 源码
（`/work/ai/cwork/redis`，分支 `unstable`，
`git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55f`，
核对时间：2026-12-04）：

| 事实 | 出处 |
| --- | --- |
| `cluster.c` / `cluster_legacy.c` / `cluster_asm.h` 的定位注释 | `src/cluster.c`、`src/cluster_legacy.c`、`src/cluster_asm.h` |
| 「机制相关函数」与「共用函数」两组声明 | `src/cluster.h:clusterInit`、`src/cluster.h:getNodeByQuery` |
| `CLUSTER_SLOTS` = 16384、重定向错误码等常量 | `src/cluster.h:CLUSTER_SLOT_MASK_BITS`、`src/cluster.h:CLUSTER_REDIR_NONE` |
| `keyHashSlot` 的 hash tag 规则 | `src/cluster.h:keyHashSlot` |
| `crc16` 查表实现与 XMODEM 说明 | `src/crc16.c:crc16` |
| `CLUSTER KEYSLOT`、槽位范围校验、`patternHashSlot` | `src/cluster.c:clusterCommand`、`src/cluster.c:getSlotOrReply`、`src/cluster.c:patternHashSlot` |
| 槽位 → 节点的直接数组查表与 `clusterNode` 结构体 | `src/cluster_legacy.c:getNodeBySlot`、`src/cluster_legacy.h:_clusterNode`、`src/cluster_legacy.h:slots` |
| 节点 flags 与判定宏 | `src/cluster_legacy.h:CLUSTER_NODE_MASTER` |
| `CLUSTER MYSHARDID` / `CLUSTER SHARDS` 与命令分派 | `src/cluster.c:clusterCommandMyShardId`、`src/cluster.c:clusterCommandShards`、`clusterCommand` |
| shard id 持久化、副本继承主节点、主节点槽位数 | `src/cluster_legacy.c:auxFieldHandlers`、`src/cluster_legacy.c:clusterLoadConfig`、`src/cluster_legacy.c:getMyShardSlotCount` |
| `clusterLoadConfig` 入口与解析方式 | `clusterLoadConfig` |
| `nodes.conf` flags 列解析（`fail?` / `fail`） | `clusterLoadConfig` |
| `clusterSaveConfig`、原子 rename 与输出格式同 `CLUSTER NODES` | `src/cluster_legacy.c:clusterSaveConfig` |
| `clusterGenNodeDescription`、flags 字符串表、槽位列与迁移标记 | `src/cluster_legacy.c:clusterGenNodeDescription`、`src/cluster_legacy.c:redisNodeFlagsTable` |
| `getNodeByQuery` 声明与实现位置 | `getNodeByQuery`、`src/cluster.c:getNodeByQuery` |
| 迁移中缺 key → ASK / TRYAGAIN | `getNodeByQuery` |
| 导入中带 ASKING → 本地服务；基础情形 → MOVED | `getNodeByQuery` |
| `clusterRedirectClient` 与 MOVED/ASK 错误串格式 | `src/cluster.c:clusterRedirectClient` |
| redis-cli 识别 MOVED/ASK、置重发标志、ASKING 前置与重发循环 | `src/redis-cli.c:cliReadReply`、`src/redis-cli.c:cluster_reissue_command`、`src/redis-cli.c:cliSendAsking`、`src/redis-cli.c:issueCommandRepeat` |
| `clusterCron` 位置与调用点 | `src/cluster_legacy.c:clusterCron`、`src/server.c:serverCron` |
| PFAIL 判定（超时置位） | `clusterCron` |
| `markNodeAsFailingIfNeeded` 与 quorum | `src/cluster_legacy.c:markNodeAsFailingIfNeeded` |
| `cluster-node-timeout` 默认 15000 毫秒与故障转移投票超时 | `src/config.c:static_configs`、`src/cluster_legacy.c:clusterHandleSlaveFailover` |
| `clusterUpdateState` 与槽位全覆盖 / 少数派判定 | `src/cluster_legacy.c:clusterUpdateState` |
| `CLUSTER FAILOVER` 实现与前置检查 | `src/cluster_legacy.c:clusterCommandSpecial` |
| 手动故障转移状态机、`CLUSTER_MF_TIMEOUT`、`clusterSendMFStart` | `src/cluster_legacy.c:clusterHandleManualFailover`、`src/cluster_legacy.h:CLUSTER_MF_TIMEOUT`、`src/cluster_legacy.c:clusterSendMFStart` |
| `clusterUpdateSlots` 增删槽位并取消 ASM 任务 | `src/cluster_legacy.c:clusterUpdateSlots` |
| `clusterHandleSlaveFailover` 前置条件与副本排名 | `clusterHandleSlaveFailover`、`src/cluster_legacy.c:clusterGetSlaveRank` |
| `extractSlotFromKeysResult` 跨槽判定与预处理链 | `src/cluster.c:extractSlotFromKeysResult`、`src/server.h:CLIENT_READ_CROSS_SLOT`、`src/server.c:preprocessCommand`、`src/db.c:extractKeysAndSlot` |
