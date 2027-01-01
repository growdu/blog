---
description: "Sentinel 只做主从架构下的故障转移：它用 SDOWN/ODOWN 两级判定发现主节点挂了，达成 quorum 后选新主、发 SLAVEOF NO ONE 提升它，再让其余从节点改指向。"
---

# Sentinel：主从切换的状态机

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 逐行读 Sentinel 的两级下线判定（SDOWN / ODOWN）、quorum 语义、`sentinelSelectSlave` 的三档打分与六条过滤、故障转移状态机的七个阶段与 `SLAVEOF NO ONE` 的事务化发送，以及脑裂场景下 `min-replicas-to-write` 是怎么把老主的写请求拒掉的。 | 2026-12-03 |

> 引言：
>
> 1. 读完这篇你能回答：**Sentinel 到底管什么，不管什么？** 它和 Redis Cluster 的边界在哪？
> 2. **主观下线（SDOWN）和客观下线（ODOWN）差在哪？** 为什么 Sentinel 只有两级，而 Cluster 有 PFAIL / FAIL 两级加多数派？
> 3. **`quorum` 到底是什么？** 它管的是「判定主死了」还是「选出谁来切」？
> 4. **主节点挂了之后，Sentinel 是怎么把一个从节点扶上去的？** 每一步到底向谁发了什么命令？
> 5. **为什么新主选的是「复制偏移量最大」的那个？** 打分规则有哪几档，顺序是怎么定的？
> 6. **切主之后老主还在接受写怎么办？** `min-replicas-to-write` 是怎么把它的写请求拒掉的？
> 7. **Sentinel 自己是怎么知道别的 Sentinel 在哪、主换没换？** `__sentinel__:hello` 频道里跑的是什么？
>
> 本文不讨论：Redis Cluster 的 16384 槽位与 MOVED / ASK 重定向 —— 那是同合集 13 章
> 《Redis Cluster：槽位、重定向与故障检测》的内容；也不讨论复制链路本身（PSYNC、增量同步、
> `repl-backlog`），那是 L6 段第 12 章《复制链路：从 PSYNC 到增量》的主题。
> 本文只讲一件事：**一套主从架构，是怎么在主节点挂掉之后自己把拓扑翻过来的**。
>
> 本文所有行号基于 `/work/ai/cwork/redis`，分支 `unstable`，
> `git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55f`，
> 核对时间：2026-12-04。
>
> **版本号为什么是 `255.255.255`**：`src/version.h:REDIS_VERSION` 是 unstable 分支的占位符，
> 真实发布号在切稳定分支时人工改写。认准 `git describe --tags` 的结果，
> 别拿 `INFO` 里的 `redis_version` 当版本。

## 14.1 Sentinel 是什么，不是什么
这一节回答：看到「Sentinel」这个词，脑子里应该先装进哪几件事？

先说结论：**Sentinel 是一组独立的监控进程，不是数据节点。** 它不存 key，不转发命令，
不参与任何数据面的读写路径。它只做两件事：

1. 判断「我监控的这个主节点是不是挂了」；
2. 挂了的话，选一个从节点扶上去，并让其余节点改指向新主。

它**不做分片**。分片是 Redis Cluster 的活儿（16384 个哈希槽，`src/cluster.h:CLUSTER_SLOTS`）。
Sentinel 管的是「一个主 + 若干从」这一个数据组内部的切换。

| 维度 | 纯主从复制 | Redis Sentinel | Redis Cluster |
| --- | --- | --- | --- |
| 谁存数据 | 主节点 | 主节点（不变） | 每个槽的主节点 |
| 数据分片 | 无 | **无** | 有，16384 槽（`src/cluster.h:CLUSTER_SLOTS`） |
| 副本机制 | `REPLICAOF` | `REPLICAOF` | `REPLICAOF` |
| 主挂了自动切换 | 无，要手工 `REPLICAOF NO ONE` | **有** | 有 |
| 客户端怎么找到新主 | 自己改配置 | 查 Sentinel / 订阅 `+switch-master` | 收 `-MOVED` 自动重定向（`src/cluster.c:clusterRedirectClient`） |
| 需要中间件代理吗 | 需要 | 需要（Sentinel 只给地址，不代理流量） | 不需要 |
| 防脑裂的手段 | 人工 | quorum + leader 多数派选举 + `min-replicas-to-write` | config epoch + 多数派 |
| 扩容 | 手工加从节点 | 手工 | `CLUSTER MEET` + 槽迁移 |

所以选型的第一刀是：**数据量要不要超过单机能扛住？**

- 扛得住，只是要「主挂了别 downtime」→ Sentinel。
- 扛不住，要拆机器 → Cluster。
- 两个都要（既要分片又要高可用）→ Cluster 自带副本故障转移，Sentinel 在 Cluster 模式下
  是不用的。

### Sentinel 怎么知道「别人还在」

Sentinel 之间**不组 cluster bus**，它们靠一条普通的 Pub/Sub 频道认识彼此：
`__sentinel__:hello`（`src/sentinel.c:SENTINEL_HELLO_CHANNEL`）。

每个 Sentinel 在建立到被监控实例的 Pub/Sub 连接时，第一件事就是订阅这条频道：

```c
// src/sentinel.c:2638-2648
            /* Now we subscribe to the Sentinels "Hello" channel. */
            retval = redisAsyncCommand(link->pc,
                sentinelReceiveHelloMessages, ri, "%s %s",
                sentinelInstanceMapCommand(ri,"SUBSCRIBE"),
                SENTINEL_HELLO_CHANNEL);
            if (retval != C_OK) {
                /* If we can't subscribe, the Pub/Sub connection is useless
                 * and we can simply disconnect it and try again. */
                instanceLinkCloseConnection(link,link->pc);
                return;
            }
```

然后每隔 `sentinel_publish_period`（2000 ms，`src/sentinel.c:sentinel_publish_period`）向每个被监控实例
PUBLISH 一条 hello（`src/sentinel.c:sentinelSendPeriodicCommands`），内容是 8 个逗号分隔的字段：

```c
// src/sentinel.c:3203-3215
    /* Format and send the Hello message. */
    snprintf(payload,sizeof(payload),
        "%s,%d,%s,%llu," /* Info about this sentinel. */
        "%s,%s,%d,%llu", /* Info about current master. */
        announce_ip, announce_port, sentinel.myid,
        (unsigned long long) sentinel.current_epoch,
        /* --- */
        master->name,announceSentinelAddr(master_addr),master_addr->port,
        (unsigned long long) master->config_epoch);
    retval = redisAsyncCommand(ri->link->cc,
        sentinelPublishReplyCallback, ri, "%s %s %s",
        sentinelInstanceMapCommand(ri,"PUBLISH"),
        SENTINEL_HELLO_CHANNEL,payload);
```

字段含义在 `src/sentinel.c:sentinelProcessHelloMessage` 的注释里写死了：
`0=ip,1=port,2=runid,3=current_epoch,4=master_name,5=master_ip,6=master_port,7=master_config_epoch`。

两个要点：

- **hello 消息里带着「我看到的主节点地址 + 他的 config epoch」**。
  别的 Sentinel 收到后如果发现对方的 `config_epoch` 更大，就知道自己该换主了
  （`src/sentinel.c:sentinelProcessHelloMessage`），并发出 `+config-update-from` 和 `+switch-master`。
  这是 Sentinel 之间同步主地址的**唯一**路径。
- **Sentinel 自己不订阅 `+switch-master` 频道**。全文件只有一处 SUBSCRIBE，就是上面那段。
  `+switch-master` 是给**客户端**用的：客户端 `SUBSCRIBE +switch-master` 就能在切换时收到通知。
  事件频道名就是事件类型本身（`src/sentinel.c:sentinelEvent`）。

## 14.2 sentinel.conf 与启动方式
这一节回答：Sentinel 怎么跑起来？它的配置文件和普通 redis.conf 有什么不一样？

### 同一个二进制，三种模式

Sentinel 不是独立可执行文件，是 `redis-server` 的一个运行模式。源码里判定这件事的函数只有一处：

```c
// src/server.c:8103-8111
/* Returns 1 if there is --sentinel among the arguments or if
 * executable name contains "redis-sentinel". */
int checkForSentinelMode(int argc, char **argv, char *exec_name) {
    if (strstr(exec_name,"redis-sentinel") != NULL) return 1;

    for (int j = 1; j < argc; j++)
        if (!strcmp(argv[j],"--sentinel")) return 1;
    return 0;
}
```

它在 `main()` 里被调用（`src/server.c:main`），紧接着就初始化 Sentinel：

```c
// src/server.c:8572-8578
    /* We need to init sentinel right now as parsing the configuration file
     * in sentinel mode will have the effect of populating the sentinel
     * data structures with master nodes to monitor. */
    if (server.sentinel_mode) {
        initSentinelConfig();
        initSentinel();
    }
```

注意这个注释：**Sentinel 的配置是在解析配置文件的途中就被吃进数据结构的**。
所以顺序是「先 `initSentinelConfig()` → 再解析配置文件 → 再 `loadSentinelConfigFromQueue()`」，
后者在 `src/server.c:main`。

两个由此而来的细节：

- `initSentinelConfig()` 会把端口改成 `REDIS_SENTINEL_PORT`（26379）并**关掉 protected-mode**
  （`src/sentinel.c:initSentinelConfig`）。Sentinel 必须能被别的机器连上。
- 配置文件**必须存在且可写**，否则进程直接退出：

```c
// src/sentinel.c:528-541
/* This function is for checking whether sentinel config file has been set,
 * also checking whether we have write permissions. */
void sentinelCheckConfigFile(void) {
    if (server.configfile == NULL) {
        serverLog(LL_WARNING,
            "Sentinel needs config file on disk to save state. Exiting...");
        exit(1);
    } else if (access(server.configfile,W_OK) == -1) {
        serverLog(LL_WARNING,
            "Sentinel config file %s is not writable: %s. Exiting...",
            server.configfile,strerror(errno));
        exit(1);
    }
}
```

可写是硬要求：Sentinel 要把自己的 `myid`、`config-epoch`、`leader-epoch`、
已知副本列表写回文件，否则重启后一切从头再来。

启动命令是 `redis-server /etc/sentinel.conf --sentinel`（用法文本见 `src/server.c:usage`），
或者把可执行文件软链成 `redis-sentinel` 再直接跑。

### sentinel.conf 的关键字

sentinel.conf 里所有以 `sentinel ` 开头的行都被塞进一条队列，解析入口是
`sentinelHandleConfiguration()`（`src/sentinel.c:sentinelHandleConfiguration`）。注意它**不用 sscanf**，
全文件 `sscanf` 出现次数为 0，而是 `argv` + `strcasecmp` 逐条匹配：

| 关键字 | 参数个数 | 作用 | 出处 |
| --- | --- | --- | --- |
| `monitor` | 5 | 声明要监控的主：`monitor <name> <host> <port> <quorum>` | `src/sentinel.c:sentinelHandleConfiguration` |
| `down-after-milliseconds` | 3 | 多久没响应算下线 | 同上 |
| `failover-timeout` | 3 | 一次切换最多花多久 | 同上 |
| `parallel-syncs` | 3 | 同时向多少个副本发 `REPLICAOF` | 同上 |
| `notification-script` | 3 | 事件通知脚本 | 同上 |
| `client-reconfig-script` | 3 | 客户端重配置脚本 | 同上 |
| `auth-pass` / `auth-user` | 3 | 连主从用的凭据 | 同上 |
| `current-epoch` | 2 | 恢复状态用 | 同上 |
| `myid` | 2 | 本 Sentinel 的 runid | 同上 |
| `config-epoch` | 3 | 主节点的配置纪元 | 同上 |
| `leader-epoch` | 3 | 投票纪元 | 同上 |
| `known-replica` / `known-slave` | 4 | 已知副本 | 同上 |
| `known-sentinel` | 4 或 5 | 已知 Sentinel | 同上 |
| `announce-ip` / `announce-port` | 2 | 对外宣告地址 | 同上 |
| `master-reboot-down-after-period` | 3 | 主节点重启窗口 | 同上 |

匹配不上就返回 `"Unrecognized sentinel configuration statement."`（`src/sentinel.c:sentinelHandleConfiguration`）。

运行时也能改：`SENTINEL SET <name> <option> <value>`，实现在 `src/sentinel.c:sentinelSetCommand`，
它同样是「选项-值」对而不是子命令。

### 配置文件会被重写

这是 Sentinel 和普通 Redis 最大的行为差异：**Sentinel 会主动改写自己的配置文件**。

`rewriteConfigSentinelOption()`（`src/sentinel.c:rewriteConfigSentinelOption`）在 `CONFIG REWRITE` 时被调用
（触发点 `src/config.c:rewriteConfig`），它写出的行包括：

| 写出的行 | 出处 |
| --- | --- |
| `sentinel myid %s` | `src/sentinel.c:rewriteConfigSentinelOption` |
| `sentinel monitor %s %s %d %d` | 同上 |
| `sentinel down-after-milliseconds %s %ld` | 同上 |
| `sentinel failover-timeout %s %ld` | 同上 |
| `sentinel parallel-syncs %s %d` | 同上 |
| `sentinel config-epoch %s %llu` | 同上 |
| `sentinel leader-epoch %s %llu` | 同上 |
| `sentinel known-replica %s %s %d` | 同上 |
| `sentinel known-sentinel %s %s %d %s` | 同上 |
| `sentinel current-epoch %llu` | 同上 |

`down-after-milliseconds` 和 `failover-timeout` 只有在**不等于默认值**时才写出去
（`rewriteConfigSentinelOption()`、`src/sentinel.c:rewriteConfigSentinelOption`）。

推论很实用：**sentinel.conf 是机器生成物，不要手改，也不要纳进配置管理系统做模板化**，
因为你改的行可能下一次 `CONFIG REWRITE` 就被覆盖掉了。

## 14.3 状态机：S_DOWN / O_DOWN / SDOWN / ODOWN
这一节回答：Sentinel 怎么表达「这个节点的状态」？状态之间怎么转移？

### 先把名字对齐

网上流传的状态名和这棵树的源码对不上，这里必须先钉死：

| 常见说法 | 这棵树里的实际 | 说明 |
| --- | --- | --- |
| `SENTINEL_STATE_*` 枚举 | **不存在** | 状态常量分两套，见下 |
| `SRI_PFAIL` / `SRI_DISCONNECTED` | **不存在** | Sentinel 只有两级下线，没有 PFAIL |
| `SRI_S_DOWN` | 存在 | 主观下线位标志（`src/sentinel.c:SRI_S_DOWN`） |
| `SRI_O_DOWN` | 存在 | 客观下线位标志（`src/sentinel.c:SRI_O_DOWN`） |
| `SENTINEL_FAILOVER_STATE_*` | 存在 | 故障转移状态机的数值常量（`src/sentinel.c:SENTINEL_FAILOVER_STATE_NONE`） |

也就是说，**Sentinel 有两套完全不同的状态**，一套说「节点活着还是死了」，
一套说「切换进行到哪一步了」。混在一起读代码会非常痛苦。

### 第一套：实例级位标志

每个被监控的实例（主 / 从 / Sentinel 本身）是一个 `sentinelRedisInstance`，
它的状态用位标志表示：

```c
// src/sentinel.c:48-63
#define SRI_MASTER  (1<<0)
#define SRI_SLAVE   (1<<1)
#define SRI_SENTINEL (1<<2)
#define SRI_S_DOWN (1<<3)   /* Subjectively down (no quorum). */
#define SRI_O_DOWN (1<<4)   /* Objectively down (confirmed by others). */
#define SRI_MASTER_DOWN (1<<5) /* A Sentinel with this flag set thinks that
                                   its master is down. */
#define SRI_FAILOVER_IN_PROGRESS (1<<6) /* Failover is in progress for
                                           this master. */
#define SRI_PROMOTED (1<<7)            /* Slave selected for promotion. */
#define SRI_RECONF_SENT (1<<8)     /* SLAVEOF <newmaster> sent. */
#define SRI_RECONF_INPROG (1<<9)   /* Slave synchronization in progress. */
#define SRI_RECONF_DONE (1<<10)     /* Slave synchronized with new master. */
#define SRI_FORCE_FAILOVER (1<<11)  /* Force failover with master up. */
#define SRI_SCRIPT_KILL_SENT (1<<12) /* SCRIPT KILL already sent on -BUSY */
#define SRI_MASTER_REBOOT  (1<<13)   /* Master was detected as rebooting */
```

完整的状态转移表：

| 状态 | 标志 | 含义 | 置位条件 | 清除条件 | 出处 |
| --- | --- | --- | --- | --- | --- |
| **SDOWN** 主观下线 | `SRI_S_DOWN` | **本 Sentinel** 认为这个实例挂了 | ping 超过 `down_after_period`；或「我以为是主，它报告自己是从」超时；或主重启窗口超时 | 实例恢复响应 | `src/sentinel.c:sentinelCheckSubjectivelyDown` |
| **ODOWN** 客观下线 | `SRI_O_DOWN` | **够多 Sentinel** 都认为它挂了 | 自身已 SDOWN，且收到的「别人也认为它挂了」的报告数 ≥ `quorum` | 报告数掉到 quorum 以下 | `src/sentinel.c:sentinelCheckObjectivelyDown` |
| 别人也这么认为 | `SRI_MASTER_DOWN` | 另一个 Sentinel 回复「我也认为主挂了」 | 收到 `is-master-down-by-addr` 的肯定回复 | 对方回复否定，或超过 5 个 ask 周期没回复 | `src/sentinel.c:sentinelReceiveIsMasterDownReply`、`src/sentinel.c:sentinelAskMasterStateToOtherSentinels` |
| 切换进行中 | `SRI_FAILOVER_IN_PROGRESS` | 本 Sentinel 正在为这个主做故障转移 | `sentinelStartFailover()` | 中止或切换结束 | `src/sentinel.c:sentinelStartFailover`、`src/sentinel.c:sentinelAbortFailover` |
| 已被选为新主 | `SRI_PROMOTED` | 这个副本被选中要提升 | `sentinelFailoverSelectSlave()` | 中止切换时清掉 | `src/sentinel.c:sentinelFailoverSelectSlave`、`sentinelAbortFailover` |
| 改指向已发出 | `SRI_RECONF_SENT` | 已经对它发过 `SLAVEOF <新主>` | `sentinelFailoverReconfNextSlave()` | 同步完成或超时 | `src/sentinel.c:sentinelFailoverReconfNextSlave` |
| 改指向同步中 | `SRI_RECONF_INPROG` | 它正在跟新主同步 | INFO 回包发现 master 地址已变 | — | `src/sentinel.c:sentinelRefreshInstanceInfo` |
| 改指向完成 | `SRI_RECONF_DONE` | 它已经跟新主同步完了 | 复制链路状态为 UP | — | 同上 |
| 强制切换 | `SRI_FORCE_FAILOVER` | 用户用 `SENTINEL FAILOVER` 触发的 | `SENTINEL FAILOVER` 命令 | 切换结束 | `src/sentinel.c:sentinelCommand` |

### SDOWN：我的判断

SDOWN 的判定只有一处，`sentinelCheckSubjectivelyDown()`（`src/sentinel.c:sentinelCheckSubjectivelyDown`）：

```c
// src/sentinel.c:4786-4812
    /* Update the SDOWN flag. We believe the instance is SDOWN if:
     *
     * 1) It is not replying.
     * 2) We believe it is a master, it reports to be a slave for enough time
     *    to meet the down_after_period, plus enough time to get two times
     *    INFO report from the instance. */
    if (elapsed > ri->down_after_period ||
        (ri->flags & SRI_MASTER &&
         ri->role_reported == SRI_SLAVE &&
         mstime() - ri->role_reported_time >
          (ri->down_after_period+sentinel_info_period*2)) ||
          (ri->flags & SRI_MASTER_REBOOT && 
           mstime()-ri->master_reboot_since_time > ri->master_reboot_down_after_period))
    {
        /* Is subjectively down */
        if ((ri->flags & SRI_S_DOWN) == 0) {
            sentinelEvent(LL_WARNING,"+sdown",ri,"%@");
            ri->s_down_since_time = mstime();
            ri->flags |= SRI_S_DOWN;
        }
    } else {
        /* Is subjectively up */
        if (ri->flags & SRI_S_DOWN) {
            sentinelEvent(LL_WARNING,"-sdown",ri,"%@");
            ri->flags &= ~(SRI_S_DOWN|SRI_SCRIPT_KILL_SENT);
        }
    }
```

三个条件，注意第二个：

1. **不回复**：`elapsed > ri->down_after_period`。`elapsed` 优先用「上一次 ping 发出到现在」
   的时间，连接断了就用「最后一次可用到现在」（`src/sentinel.c:sentinelCheckSubjectivelyDown`）。
2. **角色对不上**：Sentinel 认为它是主，但它的 INFO 报告自己是从节点，并且持续了
   `down_after_period + 2 × info_period`（`sentinel_info_period` = 10000 ms，
   `src/sentinel.c:sentinel_info_period`）。这一条抓的是「主节点重启后回来变成了从节点」这种半死不活的场景。
3. **主重启窗口**：老主被切走后重启，Sentinel 会给它一个
   `master-reboot-down-after-period` 的宽限期（默认 0，即不宽限），避免刚起来又被切一次。

`+sdown` / `-sdown` 事件在置位 / 清位的瞬间发出（`sentinelCheckSubjectivelyDown()`、`src/sentinel.c:sentinelCheckSubjectivelyDown`）。

### ODOWN：大家的判断

ODOWN 的判定在 `sentinelCheckObjectivelyDown()`（`src/sentinel.c:sentinelCheckObjectivelyDown`）：

```c
// src/sentinel.c:4826-4838
    if (master->flags & SRI_S_DOWN) {
        /* Is down for enough sentinels? */
        quorum = 1; /* the current sentinel. */
        /* Count all the other sentinels. */
        dictInitIterator(&di, master->sentinels);
        while((de = dictNext(&di)) != NULL) {
            sentinelRedisInstance *ri = dictGetVal(de);

            if (ri->flags & SRI_MASTER_DOWN) quorum++;
        }
        dictResetIterator(&di);
        if (quorum >= master->quorum) odown = 1;
    }
```

**第一行是关键前提：自己必须先是 SDOWN**，否则连数都不数。
然后「自己这一票 + 别的 Sentinel 报告说它也认为主挂了的票数」≥ `quorum`，就是 ODOWN。

但这个 quorum 是**弱 quorum**，源码注释说得很清楚（`src/sentinel.c:sentinelCheckObjectivelyDown`）：
「ODOWN 只是一个弱 quorum，它只意味着在一个给定的时间范围内有足够多的 Sentinel
报告该实例不可达；但消息可能被延迟，所以对 N 个实例在同一时刻达成一致没有强保证。」

所以 ODOWN 不是「事实」，是「多个观察者在最近一个时间窗内的共识倾向」。

### quorum 管两件事，不是一件

这是最容易搞混的地方。`quorum` 有两个用途，判据完全不同：

| 用途 | 判据 | 出处 |
| --- | --- | --- |
| **判定主是否下线（ODOWN）** | 报告「主挂了」的 Sentinel 数 ≥ `quorum` | `src/sentinel.c:sentinelCheckObjectivelyDown` |
| **谁有资格执行切换（选 leader）** | 票数 ≥ **绝对多数**（`voters/2+1`）**且** 票数 ≥ `quorum` | `src/sentinel.c:sentinelGetLeader` |

也就是说：`quorum=2`、5 个 Sentinel 的情况下，2 个 Sentinel 就足以判定 ODOWN，
但**必须有 3 个 Sentinel 同意某个 leader，才能真的执行切换**。

```c
// src/sentinel.c:5039-5041
    /* Check what's the winner. For the winner to win, it needs two conditions:
     * 1) Absolute majority between voters (50% + 1).
     * 2) And anyway at least master->quorum votes. */
```

```c
// src/sentinel.c:5070-5072
    voters_quorum = voters/2+1;
    if (winner && (max_votes < voters_quorum || max_votes < master->quorum))
        winner = NULL;
```

`quorum` 调大 → 判定下线更保守（更晚切换、更不容易误切）；调小 → 更快切换，
但在大网络分区里更容易在少数派里单独切出个小集群。**这是 Sentinel 防脑裂的第一道闸。**

### 第二套：故障转移状态机

主被判定 ODOWN 之后，Sentinel 进入一个 7 状态的数值状态机。
常量在 `src/sentinel.c:SENTINEL_FAILOVER_STATE_NONE`：

```c
// src/sentinel.c:95-102
/* Failover machine different states. */
#define SENTINEL_FAILOVER_STATE_NONE 0  /* No failover in progress. */
#define SENTINEL_FAILOVER_STATE_WAIT_START 1  /* Wait for failover_start_time*/
#define SENTINEL_FAILOVER_STATE_SELECT_SLAVE 2 /* Select slave to promote */
#define SENTINEL_FAILOVER_STATE_SEND_SLAVEOF_NOONE 3 /* Slave -> Master */
#define SENTINEL_FAILOVER_STATE_WAIT_PROMOTION 4 /* Wait slave to change role */
#define SENTINEL_FAILOVER_STATE_RECONF_SLAVES 5 /* SLAVEOF newmaster */
#define SENTINEL_FAILOVER_STATE_UPDATE_CONFIG 6 /* Monitor promoted slave. */
```

对应的可读名字在 `sentinelFailoverStateStr()`（`src/sentinel.c:sentinelFailoverStateStr`）：
`none` / `wait_start` / `select_slave` / `send_slaveof_noone` / `wait_promotion` /
`reconf_slaves` / `update_config`。

| `failover_state` | 名字 | 这一步在干什么 | 处理函数 | 出处 |
| --- | --- | --- | --- | --- |
| 0 | `none` | 没有切换在进行 | — | `src/sentinel.c:SENTINEL_FAILOVER_STATE_NONE` |
| 1 | `wait_start` | 等自己被选为 leader | `sentinelFailoverWaitStart()` | `src/sentinel.c:sentinelFailoverWaitStart` |
| 2 | `select_slave` | 挑一个副本当新主 | `sentinelFailoverSelectSlave()` | `src/sentinel.c:sentinelFailoverSelectSlave` |
| 3 | `send_slaveof_noone` | 给它发 `SLAVEOF NO ONE` | `sentinelFailoverSendSlaveOfNoOne()` | `src/sentinel.c:sentinelFailoverSendSlaveOfNoOne` |
| 4 | `wait_promotion` | 等它的 INFO 报告角色变成 master | `sentinelFailoverWaitPromotion()` | `src/sentinel.c:sentinelFailoverWaitPromotion` |
| 5 | `reconf_slaves` | 让其余副本改指向新主 | `sentinelFailoverReconfNextSlave()` | `src/sentinel.c:sentinelFailoverReconfNextSlave` |
| 6 | `update_config` | 更新自己的监控表并发 `+switch-master` | `sentinelFailoverSwitchToPromotedSlave()` | `src/sentinel.c:sentinelFailoverSwitchToPromotedSlave` |

注意 **状态 6 不在状态机的 `switch` 里**——它由 `sentinelHandleDictOfRedisInstances()`
在遍历完所有实例后统一处理（`src/sentinel.c:sentinelHandleDictOfRedisInstances`），这样保证「整个字典遍历完再改配置」。

## 14.4 故障是怎么被发现的

试试[Sentinel 选举](/labs/redis/#sentinel)：五个节点里有两个同意下线，quorum 也设成 2。再多一票会改变哪一步？
这一节回答：从「主进程被 kill -9」到「Sentinel 知道主挂了」，中间发生了什么？

### 定时器

Sentinel 的心跳挂在 `serverCron()` 上，**每次 cron 都跑**，没有节流：

```c
// src/server.c:1835-1836
    /* Run the Sentinel timer if we are in sentinel mode. */
    if (server.sentinel_mode) sentinelTimer();
```

`serverCron()` 的频率是 `server.hz`，默认 10（`src/config.c:static_configs`），也就是每秒 10 次。

`sentinelTimer()` 本身只做四件事：

```c
// src/sentinel.c:5681-5686
void sentinelTimer(void) {
    sentinelCheckTiltCondition();
    sentinelHandleDictOfRedisInstances(sentinel.masters);
    sentinelRunPendingScripts();
    sentinelCollectTerminatedScripts();
    sentinelKillTimedoutScripts();
```

`sentinelHandleDictOfRedisInstances()`（`src/sentinel.c:sentinelHandleDictOfRedisInstances`）递归遍历
「master → 它的 slaves → 它的 sentinels」三层，每层都调 `sentinelHandleRedisInstance()`
（`src/sentinel.c:sentinelHandleRedisInstance`），后者对 master 做四件事：

```c
// src/sentinel.c:5613-5620
    /* Only masters */
    if (ri->flags & SRI_MASTER) {
        sentinelCheckObjectivelyDown(ri);
        if (sentinelStartFailoverIfNeeded(ri))
            sentinelAskMasterStateToOtherSentinels(ri,SENTINEL_ASK_FORCED);
        sentinelFailoverStateMachine(ri);
        sentinelAskMasterStateToOtherSentinels(ri,SENTINEL_NO_FLAGS);
    }
```

最后一行值得注意：**每一轮都会向其它 Sentinel 询问主节点的状态**（除非刚问过）。
询问用的命令是 `SENTINEL is-master-down-by-addr <ip> <port> <epoch> <runid>`：

```c
// src/sentinel.c:4930-4939
        /* Ask */
        ll2string(port,sizeof(port),master->addr->port);
        retval = redisAsyncCommand(ri->link->cc,
                    sentinelReceiveIsMasterDownReply, ri,
                    "%s is-master-down-by-addr %s %s %llu %s",
                    sentinelInstanceMapCommand(ri,"SENTINEL"),
                    announceSentinelAddr(master->addr), port,
                    sentinel.current_epoch,
                    (master->failover_state > SENTINEL_FAILOVER_STATE_NONE) ?
                    sentinel.myid : "*");
```

对方回 1 就置上 `SRI_MASTER_DOWN`，回 0 就清掉（`src/sentinel.c:sentinelReceiveIsMasterDownReply`）。
问询节流是 1 秒一次（`sentinel_ask_period`，`src/sentinel.c:sentinel_ask_period`），
超过 5 个周期没回复就把对方的票作废（`src/sentinel.c:sentinelAskMasterStateToOtherSentinels`）。

### 打散相位

`server.hz` 在 Sentinel 模式下是**随机**的：

```c
// src/sentinel.c:5688-5694
    /* We continuously change the frequency of the Redis "timer interrupt"
     * in order to desynchronize every Sentinel from every other.
     * This non-determinism avoids that Sentinels started at the same time
     * exactly continue to stay synchronized asking to be voted at the
     * same time again and again (resulting in nobody likely winning the
     * election because of split brain voting). */
    server.hz = CONFIG_DEFAULT_HZ + rand() % CONFIG_DEFAULT_HZ;
```

这是个很实际的细节：三个 Sentinel 如果严格同相位启动、严格同相位发问、
严格同相位投票，就可能一直平票，谁也当不上 leader。随机化频率把这种「同步投票」
的概率打散。

另外还有 TILT 模式：如果发现系统时钟跳变或进程被长时间阻塞（两次 cron 之间的时间差
异常），Sentinel 会进入 TILT，**只收集信息不做决策**，等 `sentinel_tilt_period`
（30 秒）过去再恢复（`src/sentinel.c:sentinelCheckTiltCondition`）。

### 相关配置在哪

这里要纠正一个常见的误解：**`down-after-milliseconds` 和 `failover-timeout` 不是
`CONFIG GET` 能读到的 server 级配置**，它们是 `sentinel.conf` 里**每个被监控主**一份的
指令，源码里在 `src/sentinel.c` 而不是 `src/config.c`。

| 配置 | 作用域 | 默认值 | 定义处 |
| --- | --- | --- | --- |
| `down-after-milliseconds` | 每个被监控的主 | 30000 ms | `src/sentinel.c:sentinel_default_down_after`、`src/sentinel.c:createSentinelRedisInstance` |
| `failover-timeout` | 每个被监控的主 | 180000 ms | `src/sentinel.c:sentinel_default_failover_timeout`、`createSentinelRedisInstance` |
| `parallel-syncs` | 每个被监控的主 | 1 | `src/sentinel.c:SENTINEL_DEFAULT_PARALLEL_SYNCS`、`createSentinelRedisInstance` |
| `quorum` | 每个被监控的主 | 无默认，`monitor` 时必须给 | `src/sentinel.c:sentinelHandleConfiguration` |
| `master-reboot-down-after-period` | 每个被监控的主 | 0（不宽限） | `createSentinelRedisInstance` |

哨兵每秒给每个实例发一次 PING（`ping_period = min(down_after_period, 1000)`，
`src/sentinel.c:sentinelSendPeriodicCommands`），INFO 的刷新周期是 10 秒，但在主已经 SDOWN 或副本已断链时
降到 1 秒。

### 什么条件下才真的开始切

`sentinelStartFailoverIfNeeded()`（`src/sentinel.c:sentinelStartFailoverIfNeeded`）列了三个条件：

```c
// src/sentinel.c:5183-5191
    /* We can't failover if the master is not in O_DOWN state. */
    if (!(master->flags & SRI_O_DOWN)) return 0;

    /* Failover already in progress? */
    if (master->flags & SRI_FAILOVER_IN_PROGRESS) return 0;

    /* Last failover attempt started too little time ago? */
    if (mstime() - master->failover_start_time <
        master->failover_timeout*2)
```

1. **必须 ODOWN**（不是 SDOWN）；
2. 没有切换在进行；
3. 上一次切换尝试距今超过 `failover_timeout × 2`（即 180s × 2 = 360s 的冷却期）。

第三条是防「切换完新主又挂了，又切一次，又挂」的抖动保护。

## 14.5 选新主：sentinelSelectSlave
这一节回答：候选副本有五个，凭什么挑这一个？

### 六条过滤条件

`sentinelSelectSlave()`（`src/sentinel.c:sentinelSelectSlave`）先过滤再排序：

```c
// src/sentinel.c:5287-5306
    while((de = dictNext(&di)) != NULL) {
        sentinelRedisInstance *slave = dictGetVal(de);
        mstime_t info_validity_time;

        if (slave->flags & (SRI_S_DOWN|SRI_O_DOWN)) continue;
        if (slave->link->disconnected) continue;
        if (mstime() - slave->link->last_avail_time > sentinel_ping_period*5) continue;
        if (slave->slave_priority == 0) continue;

        /* If the master is in SDOWN state we get INFO for slaves every second.
         * Otherwise we get it with the usual period so we need to account for
         * a larger delay. */
        if (master->flags & SRI_S_DOWN)
            info_validity_time = sentinel_ping_period*5;
        else
            info_validity_time = sentinel_info_period*3;
        if (mstime() - slave->info_refresh > info_validity_time) continue;
        if (slave->master_link_down_time > max_master_down_time) continue;
        instance[instances++] = slave;
    }
```

| # | 过滤条件 | 含义 | 出处 |
| --- | --- | --- | --- |
| 1 | 带 `SRI_S_DOWN` 或 `SRI_O_DOWN` | 它自己也挂了 | `src/sentinel.c:sentinelSelectSlave` |
| 2 | `link->disconnected` | 连不上 | 同上 |
| 3 | 超过 5 个 ping 周期没回复 | 响应太迟钝 | 同上 |
| 4 | `slave_priority == 0` | **人工标记「永不当主」** | 同上 |
| 5 | INFO 太旧 | 状态不明（主在 SDOWN 时宽限到 5 秒） | 同上 |
| 6 | `master_link_down_time` 超限 | 断链时间太长，数据可能已经落后太多 | 同上 |

第 6 条的阈值是 `(now - master->s_down_since_time) + down_after_period × 10`
（`src/sentinel.c:sentinelSelectSlave`）。源码作者自己在注释里承认这条是「black magic」
—— 意思是「主挂了这么久，从节点落后一点也认了」。

第 4 条是运维里最常用的一招：**把某个副本的 `replica-priority` 设成 0，
它就永远不会参与选主**，用来保护一个正在做慢查询或备份的节点。

### 三档打分

过滤完用 `qsort()` 排序，比较函数是 `compareSlavesForPromotion()`（`src/sentinel.c:compareSlavesForPromotion`）：

```c
// src/sentinel.c:5249-5269
    if ((*sa)->slave_priority != (*sb)->slave_priority)
        return (*sa)->slave_priority - (*sb)->slave_priority;

    /* If priority is the same, select the slave with greater replication
     * offset (processed more data from the master). */
    if ((*sa)->slave_repl_offset > (*sb)->slave_repl_offset) {
        return -1; /* a < b */
    } else if ((*sa)->slave_repl_offset < (*sb)->slave_repl_offset) {
        return 1; /* a > b */
    }

    /* If the replication offset is the same select the slave with that has
     * the lexicographically smaller runid. Note that we try to handle runid
     * == NULL as there are old Redis versions that don't publish runid in
     * INFO. A NULL runid is considered bigger than any other runid. */
    sa_runid = (*sa)->runid;
    sb_runid = (*sb)->runid;
    if (sa_runid == NULL && sb_runid == NULL) return 0;
    else if (sa_runid == NULL) return 1;  /* a > b */
    else if (sb_runid == NULL) return -1; /* a < b */
    return strcasecmp(sa_runid, sb_runid);
```

| 顺序 | 判据 | 方向 | 说明 | 出处 |
| --- | --- | --- | --- | --- |
| 1 | `slave_priority` | **越小越优先** | 0 直接在过滤阶段淘汰；默认 100（`src/sentinel.c:SENTINEL_DEFAULT_SLAVE_PRIORITY`） | `src/sentinel.c:compareSlavesForPromotion` |
| 2 | `slave_repl_offset` | **越大越优先** | 复制偏移量大 = 从主那里吃下的数据多 = 丢得少 | `compareSlavesForPromotion` |
| 3 | `runid` | **字典序小的优先** | 纯粹为了结果确定；`NULL` 视为最大 | `compareSlavesForPromotion` |

排序完取第一个（`src/sentinel.c:sentinelSelectSlave`）。

**这里最容易搞反的是优先级方向**：`replica-priority` 越小越优先（Redis 官方文档里
`replica-priority 100` 是默认值，运维习惯上给「更想要的机器」配更小的值）。
而复制偏移量是越大越好。两者在源码里是分开的两个判据，优先级高的先比。

## 14.6 切换的执行：sentinelStartFailover → sentinelFailover
这一节回答：从「决定要切」到「新主对外可用」，中间发了哪些命令？

### 第一步：起一个 epoch

`sentinelStartFailover()`（`src/sentinel.c:sentinelStartFailover`）：

```c
// src/sentinel.c:5158-5169
void sentinelStartFailover(sentinelRedisInstance *master) {
    serverAssert(master->flags & SRI_MASTER);

    master->failover_state = SENTINEL_FAILOVER_STATE_WAIT_START;
    master->flags |= SRI_FAILOVER_IN_PROGRESS;
    master->failover_epoch = ++sentinel.current_epoch;
    sentinelEvent(LL_WARNING,"+new-epoch",master,"%llu",
        (unsigned long long) sentinel.current_epoch);
    sentinelEvent(LL_WARNING,"+try-failover",master,"%@");
    master->failover_start_time = mstime()+rand()%SENTINEL_MAX_DESYNC;
    master->failover_state_change_time = mstime();
}
```

`current_epoch` 是**全局单调递增**的（`src/sentinel.c:initSentinel`），每次发起切换 +1。
这是 Sentinel 里唯一的「任期号」，用来防止上一轮的投票干扰这一轮
（投票条件 `master->leader_epoch < req_epoch && sentinel.current_epoch <= req_epoch`，
`src/sentinel.c:sentinelVoteLeader`）。

`failover_start_time` 被随机推迟最多 `SENTINEL_MAX_DESYNC`（1000 ms，`src/sentinel.c:SENTINEL_MAX_DESYNC`），
是为了让多个 Sentinel 的切换尝试错开。

### 第二步：选 leader

状态 1 `wait_start` 里做选举：拿到 leader 的是 `sentinelGetLeader()`（`src/sentinel.c:sentinelGetLeader`），
它统计各 Sentinel 投给谁（`sentinelGetLeader()` 会先调 `sentinelVoteLeader()` 自己投票，
`src/sentinel.c:sentinelVoteLeader`）。当选条件前面讲过：**绝对多数 + 不低于 quorum**。

没选上就等，超时（`min(election_timeout, failover_timeout)`，
`sentinel_election_timeout` = 10000 ms，`src/sentinel.c:sentinel_election_timeout`）就中止切换并发
`-failover-abort-not-elected`（`src/sentinel.c:sentinelFailoverWaitStart`）。

### 第三步：走状态机

主循环：

```c
// src/sentinel.c:5541-5563
void sentinelFailoverStateMachine(sentinelRedisInstance *ri) {
    serverAssert(ri->flags & SRI_MASTER);

    if (!(ri->flags & SRI_FAILOVER_IN_PROGRESS)) return;

    switch(ri->failover_state) {
        case SENTINEL_FAILOVER_STATE_WAIT_START:
            sentinelFailoverWaitStart(ri);
            break;
        case SENTINEL_FAILOVER_STATE_SELECT_SLAVE:
            sentinelFailoverSelectSlave(ri);
            break;
        case SENTINEL_FAILOVER_STATE_SEND_SLAVEOF_NOONE:
            sentinelFailoverSendSlaveOfNoOne(ri);
            break;
        case SENTINEL_FAILOVER_STATE_WAIT_PROMOTION:
            sentinelFailoverWaitPromotion(ri);
            break;
        case SENTINEL_FAILOVER_STATE_RECONF_SLAVES:
            sentinelFailoverReconfNextSlave(ri);
            break;
    }
}
```

**这个函数每个 cron 周期（每秒 10 次）都被调一次**，所以每个状态自己管超时、自己往前推。

### 第四步：提升新主（发 `SLAVEOF NO ONE`）

`sentinelFailoverSendSlaveOfNoOne()`（`src/sentinel.c:sentinelFailoverSendSlaveOfNoOne`）调用
`sentinelSendSlaveOf(promoted_slave, NULL)`。`addr` 传 NULL 就表示 `NO ONE`：

```c
// src/sentinel.c:5095-5124
    /* If host is NULL we send SLAVEOF NO ONE that will turn the instance
    * into a master. */
    if (!addr) {
        host = "NO";
        memcpy(portstr,"ONE",4);
    } else {
        host = announceSentinelAddr(addr);
        ll2string(portstr,sizeof(portstr),addr->port);
    }

    /* In order to send SLAVEOF in a safe way, we send a transaction performing
     * the following tasks:
     * 1) Reconfigure the instance according to the specified host/port params.
     * 2) Rewrite the configuration.
     * 3) Disconnect all clients (but this one sending the command) in order
     *    to trigger the ask-master-on-reconnection protocol for connected
     *    clients.
     *
     * Note that we don't check the replies returned by commands, since we
     * will observe instead the effects in the next INFO output. */
    retval = redisAsyncCommand(ri->link->cc,
        sentinelDiscardReplyCallback, ri, "%s",
        sentinelInstanceMapCommand(ri,"MULTI"));
    if (retval == C_ERR) return retval;
    ri->link->pending_commands++;

    retval = redisAsyncCommand(ri->link->cc,
        sentinelDiscardReplyCallback, ri, "%s %s %s",
        sentinelInstanceMapCommand(ri,"SLAVEOF"),
        host, portstr);
```

**发的是一个 MULTI 事务**，不是单条命令。完整的事务内容是：

| 序号 | 命令 | 作用 | 出处 |
| --- | --- | --- | --- |
| 1 | `MULTI` | 开事务 | `src/sentinel.c:sentinelSendSlaveOf` |
| 2 | `SLAVEOF NO ONE` 或 `SLAVEOF <host> <port>` | 改主从关系 | 同上 |
| 3 | `CONFIG REWRITE` | 落盘，别重启后丢 | 同上 |
| 4 | `CLIENT KILL TYPE normal` | 踢掉普通客户端，逼它们重连问新主 | 同上 |
| 5 | `CLIENT KILL TYPE pubsub` | 同上，踢 Pub/Sub 客户端 | 同上 |
| 6 | `EXEC` | 一次性生效 | 同上 |

第 4、5 步是这套设计里最漂亮的地方：**Sentinel 不代理连接，它通过踢客户端的方式
让客户端自己回来问「现在谁是主」**。客户端拿到的是 `-MASTERDOWN`，重连后问 Sentinel，
拿到新主地址。这也解释了为什么 Sentinel 方案几乎总要配一个代理层。

注意注释最后一句：**Sentinel 不检查这些命令的返回值**，它只看下一轮 INFO 里角色变了没
（`src/sentinel.c:sentinelFailoverSendSlaveOfNoOne`）。

### 第五步：让其它副本改指向

状态 5 `reconf_slaves` 里，`sentinelFailoverReconfNextSlave()`（`src/sentinel.c:sentinelFailoverReconfNextSlave`）
按 `parallel_syncs` 限制并发数，给每个没配好的副本发 `SLAVEOF <新主>`：

```c
// src/sentinel.c:5512-5519
        /* Send SLAVEOF <new master>. */
        retval = sentinelSendSlaveOf(slave,master->promoted_slave->addr);
        if (retval == C_OK) {
            slave->flags |= SRI_RECONF_SENT;
            slave->slave_reconf_sent_time = mstime();
            sentinelEvent(LL_NOTICE,"+slave-reconf-sent",slave,"%@");
            in_progress++;
        }
```

发出的还是同一个 `sentinelSendSlaveOf()`，只是这次 `addr` 非空，所以是
`SLAVEOF <host> <port>`。同样带 `CONFIG REWRITE` 和 `CLIENT KILL`。

副本的状态随后由 INFO 回包推动：`SRI_RECONF_SENT` → `SRI_RECONF_INPROG` →
`SRI_RECONF_DONE`（`src/sentinel.c:sentinelRefreshInstanceInfo`）。
发了超过 `sentinel_slave_reconf_timeout`（10000 ms，`src/sentinel.c:sentinel_slave_reconf_timeout`）还没动静的，
**直接当作已完成**（`src/sentinel.c:sentinelFailoverReconfNextSlave`），因为源码注释说了：
「Sentinel 之后会自己发现它配错了并修正」。

### 第六步：收尾

`sentinelFailoverDetectEnd()`（`src/sentinel.c:sentinelFailoverDetectEnd`）检查所有可达副本是否都已配好，
超时就强制结束并发 `+failover-end-for-timeout`，
然后发 `+failover-end` 并进入状态 6：

```c
// src/sentinel.c:5437-5441
    if (not_reconfigured == 0) {
        sentinelEvent(LL_WARNING,"+failover-end",master,"%@");
        master->failover_state = SENTINEL_FAILOVER_STATE_UPDATE_CONFIG;
        master->failover_state_change_time = mstime();
    }
```

状态 6 由 `sentinelFailoverSwitchToPromotedSlave()`（`src/sentinel.c:sentinelFailoverSwitchToPromotedSlave`）处理：

```c
// src/sentinel.c:5530-5539
void sentinelFailoverSwitchToPromotedSlave(sentinelRedisInstance *master) {
    sentinelRedisInstance *ref = master->promoted_slave ?
                                 master->promoted_slave : master;

    sentinelEvent(LL_WARNING,"+switch-master",master,"%s %s %d %s %d",
        master->name, announceSentinelAddr(master->addr), master->addr->port,
        announceSentinelAddr(ref->addr), ref->addr->port);

    sentinelResetMasterAndChangeAddress(master,ref->addr->hostname,ref->addr->port);
}
```

`sentinelResetMasterAndChangeAddress()`（`src/sentinel.c:sentinelResetMasterAndChangeAddress`）做两件关键事：

- 把主节点的名字保留、地址换成新主的地址（`src/sentinel.c:sentinelResetMasterAndChangeAddress`）；
- **把老主的地址塞进副本列表**，这样老主重新上线时
  Sentinel 知道它是老主，会把它改回从节点，而不是让它又当一次主。

最后 `sentinelFlushConfig()`（`src/sentinel.c:sentinelResetMasterAndChangeAddress`）把新状态写回配置文件。

### 事件一览

Sentinel 的所有事件都是通过 Pub/Sub 发布的，**频道名就是事件名**
（`src/sentinel.c:sentinelEvent`），消息体格式是 `"%s %s %s %d @ %s %s %d"`（带主上下文，
`sentinelEvent()`）或 `"%s %s %s %d"`（不带）。

| 事件 | 含义 | 出处 |
| --- | --- | --- |
| `+sdown` / `-sdown` | 主观下线 / 恢复 | `src/sentinel.c:sentinelCheckSubjectivelyDown` |
| `+odown` / `-odown` | 客观下线 / 恢复（带 `#quorum x/y`） | `src/sentinel.c:sentinelCheckObjectivelyDown` |
| `+new-epoch` | 发起了一轮新的切换任期 | `src/sentinel.c:sentinelStartFailover` |
| `+try-failover` | 开始尝试切换 | 同上 |
| `+vote-for-leader` | 我投给了谁 | `src/sentinel.c:sentinelVoteLeader` |
| `+elected-leader` | 我当选了 leader | `src/sentinel.c:sentinelFailoverWaitStart` |
| `-failover-abort-not-elected` | 选举超时，我放弃了 | 同上 |
| `-failover-abort-no-good-slave` | 没有合格候选，放弃 | `src/sentinel.c:sentinelFailoverSelectSlave` |
| `+failover-state-select-slave` | 进入选主阶段 | `sentinelFailoverWaitStart` |
| `+selected-slave` | 选定了某个副本 | `sentinelFailoverSelectSlave` |
| `+failover-state-send-slaveof-noone` | 进入提升阶段 | `sentinelFailoverSelectSlave` |
| `+promoted-slave` | 它已经变成主了 | `src/sentinel.c:sentinelRefreshInstanceInfo` |
| `+failover-state-wait-promotion` | 进入等待提升阶段 | `src/sentinel.c:sentinelFailoverSendSlaveOfNoOne` |
| `+failover-state-reconf-slaves` | 进入改指向阶段 | `sentinelRefreshInstanceInfo` |
| `+slave-reconf-sent` | 已给某副本发过 `SLAVEOF` | `src/sentinel.c:sentinelFailoverReconfNextSlave` |
| `+slave-reconf-sent-be` | 超时兜底补发 | `src/sentinel.c:sentinelFailoverDetectEnd` |
| `-slave-reconf-sent-timeout` | 发出后超时，视为已完成 | `sentinelFailoverReconfNextSlave` |
| `+slave-reconf-inprog` / `+slave-reconf-done` | 副本同步进度 | `sentinelRefreshInstanceInfo` |
| `+failover-end` | **切换结束** | `sentinelFailoverDetectEnd` |
| `+switch-master` | **主节点换了** | `src/sentinel.c:sentinelFailoverSwitchToPromotedSlave`、`src/sentinel.c:sentinelProcessHelloMessage` |
| `+config-update-from` | 从别的 Sentinel 的 hello 学到了新主 | `sentinelProcessHelloMessage` |
| `+slave` | 发现了一个新副本 | `src/sentinel.c:sentinelResetMasterAndChangeAddress`、`sentinelRefreshInstanceInfo` |
| `+monitor` / `-monitor` | 增删监控 | `src/sentinel.c:sentinelGenerateInitialMonitorEvents`、`src/sentinel.c:sentinelCommand` |

两处要特别点名，因为网上流传的名字不一样：

- 网上说的 `+failover-state-end`，这棵树里叫 **`+failover-end`**（`src/sentinel.c:sentinelFailoverDetectEnd`）。
- 网上说的 `+failover-state-*` 系列，这里确实是 `+failover-state-select-slave`、
  `+failover-state-send-slaveof-noone`、`+failover-state-wait-promotion`、
  `+failover-state-reconf-slaves` 四个，但**没有 `+failover-state-end`**。

## 14.7 脑裂与 min-replicas
这一节回答：网络分区把老主和副本隔开之后，老主凭什么还会接受写？怎么拦住它？

### 脑裂是怎么发生的

典型场景：

1. 主 `M` 和从 `S1` `S2` 之间网络分区；
2. `M` 看不到 `S1` `S2`，但客户端还能连上 `M`；
3. `S1` `S2` 看不到 `M`，但 Sentinel 之间互通，于是 Sentinel 在 `S1` `S2` 里选出一个新主 `M'`；
4. 现在 `M` 和 `M'` **同时接受写**。

Sentinel 侧的防线是 quorum + leader 多数派选举（前面讲过）：
如果少数派里的 Sentinel 凑不够 quorum，它们连 ODOWN 都判定不出来，更别说切换。
**但这挡不住老主自己**——老主进程活得好好的，它不知道自己是老主，它照常接受写。

拦住老主要靠**数据节点自己**的 `min-replicas-to-write`。

### 两个配置

| CONFIG GET 名 | 别名 | 默认值 | 出处 |
| --- | --- | --- | --- |
| `min-replicas-to-write` | `min-slaves-to-write` | **0**（不限制） | `src/config.c:static_configs` |
| `min-replicas-max-lag` | `min-slaves-max-lag` | **10 秒** | 同上 |

源码里的 server 字段还沿用 slave 命名：`server.repl_min_slaves_to_write`、
`server.repl_min_slaves_max_lag`、`server.repl_good_slaves_count`
（`src/server.h:repl_min_slaves_to_write`）。

### 怎么算「好副本」

`refreshGoodSlavesCount()`（`src/replication.c:refreshGoodSlavesCount`）遍历副本列表，
统计「在线**且**延迟在阈值内」的副本数：

```c
// src/replication.c:4872-4883
    if (!server.repl_min_slaves_to_write ||
        !server.repl_min_slaves_max_lag) return;

    listRewind(server.slaves,&li);
    while((ln = listNext(&li))) {
        client *slave = ln->value;
        time_t lag = server.unixtime - slave->repl_ack_time;

        if (slave->replstate == SLAVE_STATE_ONLINE &&
            lag <= server.repl_min_slaves_max_lag) good++;
    }
    server.repl_good_slaves_count = good;
```

延迟是**主节点视角**的：`server.unixtime - slave->repl_ack_time`，
也就是「副本上次回 ACK 距今多久」。副本每秒回一次 ACK（`repl-ping-replica-period`
默认 10 秒，`src/config.c:static_configs`），所以超过 10 秒没 ACK 就已经算「延迟超标」了。

这个计数在 `replicationCron()` 末尾刷新（`src/replication.c:replicationCron`），
也就是每秒一次。

### 什么时候拒绝写

判定函数：

```c
// src/replication.c:4886-4892
/* return true if status of good replicas is OK. otherwise false */
int checkGoodReplicasStatus(void) {
    return server.masterhost || /* not a primary status should be OK */
           !server.repl_min_slaves_max_lag || /* Min slave max lag not configured */
           !server.repl_min_slaves_to_write || /* Min slave to write not configured */
           server.repl_good_slaves_count >= server.repl_min_slaves_to_write; /* check if we have enough slaves */
}
```

第一个条件 `server.masterhost ||` 很重要：**自己是从节点时不做这个检查**——
从节点本来就不该写。

强制点在 `processCommand()` 里：

```c
// src/server.c:5009-5014
    /* Don't accept write commands if there are not enough good slaves and
     * user configured the min-slaves-to-write option. */
    if (is_write_command && !checkGoodReplicasStatus()) {
        rejectCommand(c, shared.noreplicaserr);
        return C_OK;
    }
```

返回给客户端的错误串是 `-NOREPLICAS Not enough good replicas to write.`
（`src/server.c:createSharedObjects`）。

除了命令入口，还有三处也要拦，否则能绕过：

| 路径 | 出处 |
| --- | --- |
| Lua 脚本执行前 | `src/script.c:scriptPrepareForRun` |
| `EVAL` 脚本准备阶段 | `src/script.c:scriptVerifyWriteCommandAllow` |
| 模块调用写命令 | `src/module.c:RM_Call` |

### 「写请求被拒」这个现象的完整成因

把两条线接起来，老主在分区后的行为是这样的：

1. 分区发生，`M` 看不到 `S1` `S2`，它们的 `repl_ack_time` 不再更新；
2. 超过 `min-replicas-max-lag`（默认 10 秒）后，`M` 的 `repl_good_slaves_count` 掉到 0；
3. `M` 开始拒绝所有写命令，返回 `-NOREPLICAS`；
4. 与此同时 Sentinel 那边 quorum 满足，在 `S1` `S2` 里选出新主 `M'`；
5. 客户端从 Sentinel 拿到新地址，读写打到 `M'`。

所以线上看到「老主突然开始报 `-NOREPLICAS`」**不是故障**，恰恰是防脑裂机制在正常工作。
反过来，如果你看到分区期间**两个主都在接受写**，那几乎一定是
`min-replicas-to-write` 没配（默认 0 = 不限制）。

一个容易忽略的细节：老主上这三个参数是**每个数据节点各自的配置**，
不是 Sentinel 管的。`min-replicas-to-write = 1` 是最常见的取值，
意思是「至少要有一个副本在 10 秒内确认过，否则我不写」。

## 14.8 Sentinel 与 Cluster 怎么选
| 维度 | Sentinel | Cluster |
| --- | --- | --- |
| **分片能力** | 无。单组主从，数据量上限 = 单机内存 | 有。16384 槽，可横跨多台机器 |
| **故障转移** | 有，主从之间切换 | 有，主副本之间切换（`src/cluster_legacy.c:clusterHandleSlaveFailover`） |
| **切换的判定** | quorum + leader 多数派 | config epoch + 多数派（同上） |
| **客户端复杂度** | 高。必须能问 Sentinel、必须处理 `-MASTERDOWN` 重连 | 低。收 `-MOVED` 自动重定向（`src/cluster.c:clusterRedirectClient`） |
| **要不要代理层** | 通常要 | 不要 |
| **扩缩容代价** | 加从节点：改配置 + `SENTINEL MONITOR`，代价小 | 扩容量要迁槽（`CLUSTER SETSLOT`），有在线迁移机制但代价大 |
| **跨键事务 / 多键操作** | 无限制（同一个主） | 同槽才行，`{hash tag}` 强制同槽（`src/cluster.h:keyHashSlot`） |
| **运维复杂度** | 简单。3 个 Sentinel 起一个 quorum=2 就够 | 高。要管槽分布、gossip、故障报告 |
| **适用规模** | 单个主从组，通常几百万 key 之内 | 横向扩展，几十台机器 |

一条实用的判断：

- **数据量能装进一台机器，且要的是「主挂了自动恢复」** → Sentinel。
- **数据量装不下，或者访问量单机扛不住** → Cluster。
- 已经有成熟的代理层（HAProxy 之类）并且会做主从拆分 → Sentinel 成本更低。
- 团队不想维护客户端的「问 Sentinel 再重连」逻辑 → Cluster。

一句话：**Sentinel 是「高可用」方案，Cluster 是「高可用 + 高容量」方案。**
用 Sentinel 扛单机内存上限，用 Cluster 突破它。

## 14.9 本章要点回顾
一次完整的故障转移，串起来是这样：

| 阶段 | 触发者 | 发生了什么 | 关键事件 | 出处 |
| --- | --- | --- | --- | --- |
| 1 | 每个 Sentinel | PING 超时超过 `down-after-milliseconds` | `+sdown` | `src/sentinel.c:sentinelCheckSubjectivelyDown` |
| 2 | 每个 Sentinel | 向其它 Sentinel 发 `SENTINEL is-master-down-by-addr` | — | `src/sentinel.c:sentinelAskMasterStateToOtherSentinels` |
| 3 | 票数够了 | 达到 `quorum`，判定 ODOWN | `+odown` | `src/sentinel.c:sentinelCheckObjectivelyDown` |
| 4 | leader 候选 | epoch+1，进入 `wait_start` 选举 | `+new-epoch`、`+try-failover` | `src/sentinel.c:sentinelStartFailover` |
| 5 | 当选的 leader | 绝对多数票 + 不低于 quorum | `+vote-for-leader`、`+elected-leader` | `src/sentinel.c:sentinelVoteLeader`、`src/sentinel.c:sentinelFailoverWaitStart` |
| 6 | leader | 六条过滤 + 三档打分选出新主 | `+selected-slave` | `src/sentinel.c:sentinelSelectSlave`、`src/sentinel.c:compareSlavesForPromotion` |
| 7 | leader | `MULTI`/`SLAVEOF NO ONE`/`CONFIG REWRITE`/`CLIENT KILL`/`EXEC` | `+failover-state-send-slaveof-noone` | `src/sentinel.c:sentinelSendSlaveOf` |
| 8 | leader | 等它的 INFO 报告角色变成 master | `+promoted-slave` | `src/sentinel.c:sentinelRefreshInstanceInfo` |
| 9 | leader | 给其余副本发 `SLAVEOF <新主>` | `+slave-reconf-sent` | `src/sentinel.c:sentinelFailoverReconfNextSlave` |
| 10 | leader | 全部配好（或超时强制结束） | `+failover-end` | `src/sentinel.c:sentinelFailoverDetectEnd` |
| 11 | leader | 更新监控表，老主降级为副本 | `+switch-master` | `src/sentinel.c:sentinelFailoverSwitchToPromotedSlave` |
| 12 | 其它 Sentinel | 从 hello 消息的 `config_epoch` 学到新主 | `+config-update-from`、`+switch-master` | `src/sentinel.c:sentinelProcessHelloMessage` |
| 13 | 老主 | 副本失联超过 `min-replicas-max-lag`，拒绝写 | `-NOREPLICAS` | `src/replication.c:refreshGoodSlavesCount`、`src/server.c:processCommand` |

### 关键要点

1. **Sentinel 只做主从架构下的故障转移，不做分片**；分片是 Cluster 的 16384 槽（`src/cluster.h:CLUSTER_SLOTS`）。选型第一刀是「数据量能不能装进单机」。
2. **Sentinel 模式由 `--sentinel` 参数或可执行名含 `redis-sentinel` 决定**（`src/server.c:checkForSentinelMode`），且配置文件必须存在**且可写**，否则直接退出（`src/sentinel.c:sentinelCheckConfigFile`）。
3. **Sentinel 会主动重写自己的配置文件**（`src/sentinel.c:rewriteConfigSentinelOption`），把 `myid`、`config-epoch`、`known-replica` 等状态写回去——所以 `sentinel.conf` 是机器生成物，不要手工维护。
4. **Sentinel 只有两级下线，没有 PFAIL**：主观下线 `SRI_S_DOWN`（`src/sentinel.c:SRI_S_DOWN`）是「我」认为它挂了，客观下线 `SRI_O_DOWN`（`src/sentinel.c:SRI_O_DOWN`）是「够多 Sentinel」都这么认为。ODOWN 的前提是自己先 SDOWN（`src/sentinel.c:sentinelCheckObjectivelyDown`）。
5. **`quorum` 管两件事，判据不同**：判定 ODOWN 只需报告数 ≥ quorum；真正执行切换还要 leader 拿到**绝对多数**且 ≥ quorum（`sentinelCheckObjectivelyDown()`、`src/sentinel.c:sentinelGetLeader`）。
6. **ODOWN 是弱 quorum**，源码注释明确说它只是「一个时间窗内的共识倾向」，不是强一致。
7. **故障转移状态机有 7 个状态**：`none` / `wait_start` / `select_slave` / `send_slaveof_noone` / `wait_promotion` / `reconf_slaves` / `update_config`（`src/sentinel.c:SENTINEL_FAILOVER_STATE_NONE`），由 `sentinelFailoverStateMachine()` 每 cron 推进一次（`src/sentinel.c:sentinelFailoverStateMachine`）。
8. **选新主是「六条过滤 + 三档打分」**：过滤掉 SDOWN/ODOWN、断链、5 个 ping 周期没回、`priority == 0`、INFO 太旧、断链超时（`src/sentinel.c:sentinelSelectSlave`）；打分顺序是 `slave_priority` 越小越优先 → `slave_repl_offset` 越大越优先 → runid 字典序小的优先（`src/sentinel.c:compareSlavesForPromotion`）。
9. **提升新主发的是一个 5 步 MULTI 事务**：`SLAVEOF NO ONE` + `CONFIG REWRITE` + 两次 `CLIENT KILL` + `EXEC`（`src/sentinel.c:sentinelSendSlaveOf`）。`CLIENT KILL` 是为了让客户端断开重连去问 Sentinel 新主在哪——Sentinel 自己不代理流量。
10. **Sentinel 之间同步主地址靠 hello 消息里的 `config_epoch`**，对方 epoch 更大就换主并发 `+switch-master`（`src/sentinel.c:sentinelProcessHelloMessage`）；Sentinel 自己**不订阅** `+switch-master` 频道，那是给客户端用的。
11. **网上流传的 `+failover-state-end` 在这棵树里叫 `+failover-end`**（`src/sentinel.c:sentinelFailoverDetectEnd`）；`+failover-state-*` 只有 select-slave / send-slaveof-noone / wait-promotion / reconf-slaves 四个。
12. **`min-replicas-to-write` 默认是 0（不限制）**，`min-replicas-max-lag` 默认 10 秒（`src/config.c:static_configs`）。不配就等于没有脑裂保护，老主在分区期间会照常接受写。
13. **老主开始报 `-NOREPLICAS` 是防脑裂在正常工作**，不是故障：副本失联超过 `min-replicas-max-lag` 后 `repl_good_slaves_count` 归零，写命令在 `processCommand()` 里被拒（`src/server.c:processCommand`、`src/replication.c:checkGoodReplicasStatus`）。

## 14.10 接下来
- **15 章**：《脚本与模块：Lua、FUNCTION 与 Module API》—— 怎么在不改内核的前提下
  给 Redis 加功能：`EVAL` 的沙箱与脚本缓存、`FUNCTION` 的持久化库、
  以及模块怎么注册自己的命令和数据类型。
- **13 章**：《Redis Cluster：槽位、重定向与故障检测》—— 本章讲的 quorum 和 leader 选举，
  在 Cluster 里换成了 config epoch 与多数派；槽位怎么分、客户端怎么跟着 MOVED 跑。
- **L6 第 12 章**：《复制链路：从 PSYNC 到增量》—— 本章反复提到的
  `slave_repl_offset`、`repl_ack_time`、`SLAVEOF` 背后的复制实现。
## 引用
本文涉及的结构体、宏与函数，均取自 Redis 源码
（`/work/ai/cwork/redis`，分支 `unstable`，
`git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55f`，
核对时间：2026-12-04）：

| 事实 | 出处 |
| --- | --- |
| `checkForSentinelMode()`：`--sentinel` 参数或可执行名含 `redis-sentinel` | `src/server.c:checkForSentinelMode` |
| `main()` 中设置 `server.sentinel_mode` | `src/server.c:main` |
| Sentinel 模式下的 `initSentinelConfig()` / `initSentinel()` 调用点 | 同上 |
| `initSentinelConfig()`：端口改 26379、关闭 protected-mode | `src/sentinel.c:initSentinelConfig` |
| `initSentinel()`：初始化 `sentinel.current_epoch` / `sentinel.masters` 等 | `src/sentinel.c:initSentinel` |
| `REDIS_SENTINEL_PORT` = 26379 | `src/sentinel.c:REDIS_SENTINEL_PORT` |
| `loadSentinelConfigFromQueue()` 调用点 | `main` |
| `sentinelCheckConfigFile()`：配置文件必须存在且可写 | `src/sentinel.c:sentinelCheckConfigFile` |
| `sentinelCheckConfigFile()` 调用点 | `main` |
| Sentinel 用法文本：`./redis-server /etc/sentinel.conf --sentinel` | `src/server.c:usage` |
| `sentinel` 配置指令的入队处理 | `src/config.c:loadServerConfigFromString` |
| `sentinelHandleConfiguration()`：argv + `strcasecmp` 逐条匹配，无 sscanf | `src/sentinel.c:sentinelHandleConfiguration` |
| `monitor` 指令解析与 quorum 校验 | 同上 |
| `down-after-milliseconds` 指令解析 | 同上 |
| `failover-timeout` 指令解析 | 同上 |
| 未识别的 Sentinel 配置语句报错 | 同上 |
| `SENTINEL SET` 命令实现 | `src/sentinel.c:sentinelSetCommand` |
| `rewriteConfigSentinelOption()`：写回 `myid` / `monitor` / epoch 等 | `src/sentinel.c:rewriteConfigSentinelOption` |
| `CONFIG REWRITE` 中调用 Sentinel 重写的触发点 | `src/config.c:rewriteConfig` |
| `sentinelFlushConfig()` | `src/sentinel.c:sentinelFlushConfig` |
| `SENTINEL_HELLO_CHANNEL` = `__sentinel__:hello` | `src/sentinel.c:SENTINEL_HELLO_CHANNEL` |
| 订阅 hello 频道（全文唯一一处 SUBSCRIBE） | `src/sentinel.c:sentinelReconnectInstance` |
| hello 消息的 8 个字段格式串 | `src/sentinel.c:sentinelSendHello` |
| hello 消息字段含义注释 | `src/sentinel.c:sentinelProcessHelloMessage` |
| `SRI_*` 实例位标志定义（SDOWN / ODOWN / RECONF 等） | `src/sentinel.c:SRI_MASTER` |
| `SENTINEL_FAILOVER_STATE_*` 故障转移状态机常量 | `src/sentinel.c:SENTINEL_FAILOVER_STATE_NONE` |
| `sentinelFailoverStateStr()`：状态的可读名字 | `src/sentinel.c:sentinelFailoverStateStr` |
| Sentinel 的时间常量（ping / info / ask / publish / tilt / election 等） | `src/sentinel.c:SENTINEL_PING_PERIOD` |
| `sentinelCheckSubjectivelyDown()`：SDOWN 判定 | `src/sentinel.c:sentinelCheckSubjectivelyDown` |
| SDOWN 的三个判定条件 | 同上 |
| `sentinelCheckObjectivelyDown()`：ODOWN 判定与 quorum 计数 | `src/sentinel.c:sentinelCheckObjectivelyDown` |
| ODOWN 是弱 quorum 的注释 | 同上 |
| `SRI_MASTER_DOWN` 的置位与清除 | `src/sentinel.c:sentinelReceiveIsMasterDownReply` |
| `sentinelAskMasterStateToOtherSentinels()`：跨 Sentinel 询问 | `src/sentinel.c:sentinelAskMasterStateToOtherSentinels` |
| `is-master-down-by-addr` 命令格式串 | 同上 |
| 他人报告过期作废（5 个 ask 周期） | 同上 |
| `sentinelGetLeader()`：leader 选举与绝对多数判据 | `src/sentinel.c:sentinelGetLeader` |
| `sentinelVoteLeader()`：投票条件 | `src/sentinel.c:sentinelVoteLeader` |
| `sentinelSelectSlave()`：候选副本筛选与排序 | `src/sentinel.c:sentinelSelectSlave` |
| 选主的六条过滤条件 | 同上 |
| `compareSlavesForPromotion()`：三档打分 | `src/sentinel.c:compareSlavesForPromotion` |
| `sentinelSendSlaveOf()`：`SLAVEOF` 的事务化发送 | `src/sentinel.c:sentinelSendSlaveOf` |
| `sentinelStartFailover()`：epoch+1、进入 wait_start | `src/sentinel.c:sentinelStartFailover` |
| `sentinelStartFailoverIfNeeded()`：三个启动条件 | `src/sentinel.c:sentinelStartFailoverIfNeeded` |
| `sentinelFailoverStateMachine()`：状态分派 | `src/sentinel.c:sentinelFailoverStateMachine` |
| `sentinelFailoverWaitStart()`：选举与 `-failover-abort-not-elected` | `src/sentinel.c:sentinelFailoverWaitStart` |
| `sentinelFailoverSelectSlave()`：`+selected-slave` | `src/sentinel.c:sentinelFailoverSelectSlave` |
| `sentinelFailoverSendSlaveOfNoOne()`：发 `SLAVEOF NO ONE` | `src/sentinel.c:sentinelFailoverSendSlaveOfNoOne` |
| `sentinelFailoverWaitPromotion()`：等待提升与超时 | `src/sentinel.c:sentinelFailoverWaitPromotion` |
| `sentinelFailoverDetectEnd()`：`+failover-end` 与超时强制结束 | `src/sentinel.c:sentinelFailoverDetectEnd` |
| `sentinelFailoverReconfNextSlave()`：改指向与并发限制 | `src/sentinel.c:sentinelFailoverReconfNextSlave` |
| `sentinelFailoverSwitchToPromotedSlave()`：`+switch-master` | `src/sentinel.c:sentinelFailoverSwitchToPromotedSlave` |
| `sentinelResetMasterAndChangeAddress()`：老主降级为副本 | `src/sentinel.c:sentinelResetMasterAndChangeAddress` |
| 从 hello 的 `config_epoch` 学到新主并发 `+switch-master` | `sentinelProcessHelloMessage` |
| `sentinelEvent()`：事件格式串与 Pub/Sub 发布（频道名 = 事件名） | `src/sentinel.c:sentinelEvent` |
| 副本同步状态推进 `RECONF_SENT` → `INPROG` → `DONE` | `src/sentinel.c:sentinelRefreshInstanceInfo` |
| `sentinelTimer()`：TILT 检查、实例遍历、脚本三件事 | `src/sentinel.c:sentinelTimer` |
| Sentinel 相位打散（随机 `server.hz`） | 同上 |
| `sentinelHandleRedisInstance()`：master 的四步处理 | `src/sentinel.c:sentinelHandleRedisInstance` |
| `sentinelHandleDictOfRedisInstances()`：递归三层与状态 6 的处理 | `src/sentinel.c:sentinelHandleDictOfRedisInstances` |
| `sentinelCheckTiltCondition()`：时钟跳变保护 | `src/sentinel.c:sentinelCheckTiltCondition` |
| PING / INFO / PUBLISH hello 的发送周期 | `src/sentinel.c:sentinelSendPeriodicCommands` |
| `min-replicas-to-write` / `min-replicas-max-lag` 的默认值 | `src/config.c:static_configs` |
| `refreshGoodSlavesCount()`：好副本计数与延迟判定 | `src/replication.c:refreshGoodSlavesCount` |
| `checkGoodReplicasStatus()`：放行条件 | `src/replication.c:checkGoodReplicasStatus` |
| `-NOREPLICAS` 错误串定义 | `src/server.c:createSharedObjects` |
| `processCommand()` 中拒绝写的强制点 | `src/server.c:processCommand` |
| Lua 脚本路径上的 `-NOREPLICAS` 检查 | `src/script.c:scriptPrepareForRun`、`src/script.c:scriptVerifyWriteCommandAllow` |
| 模块写命令路径上的 `-NOREPLICAS` 检查 | `src/module.c:RM_Call` |
| `serverCron()` 中每次都调用 `sentinelTimer()` | `src/server.c:serverCron` |
| `hz` 默认值 10 | `static_configs` |
| `repl-ping-replica-period` 默认 10 秒 | `static_configs` |
| `server.repl_min_slaves_to_write` / `_max_lag` / `_good_slaves_count` 字段 | `src/server.h:repl_min_slaves_to_write` |
