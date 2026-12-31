---
description: "RDB 是二进制快照，AOF 是增量日志（base 段默认是 RDB）。这棵树里 RDB 版本号是 17，过期时间写进 key 元数据而不是独立的 expires 表；AOF 用 manifest 把 base 和 incr 串起来。本文讲两者的磁盘格式、fork 快照、fsync 策略与启动加载。"
---

# RDB 与 AOF：数据怎么落到盘上

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 把「数据怎么落到盘上」拆成两半来答：RDB 那一半讲磁盘格式（magic 头、aux 字段、opcode、末尾的 CRC64）、一条 key 怎么被序列化、fork 出来的子进程怎么拿到一致视图、复制时怎么不落盘直接走 socket；AOF 那一半讲命令流怎么写、怎么 fsync、重写期间新命令去哪了、manifest 怎么把 base 和 incr 串成一条链。 | 2026-12-04 |

> 这一章回答六个问题：
> 1. RDB 文件里到底有什么？magic 头、aux 字段、opcode、末尾的 CRC64 分别是什么？
> 2. 一个带 TTL 的 key 写进 RDB 时，过期时间写在哪儿？为什么过期时间不再是一张独立的表？
> 3. BGSAVE 的 fork 为什么不会把主线程卡死？copy-on-write 的代价在哪儿，Redis 怎么压它？
> 4. 全量同步能不能不落盘？`repl-diskless-sync` 打开之后数据是怎么从子进程流到 replica 的 socket 的？
> 5. AOF 里存的是什么？`appendfsync` 三档各自的代价是什么？fsync 为什么要在 BIO 线程里做？
> 6. AOF 重写期间执行的新命令去哪了？重写完成后 manifest 怎么变成新的一份？
>
> 本文不讨论：复制握手与 PSYNC 增量（见 12 章）、RDB 内部每种对象的紧凑编码细节
> （见 06 章）、模块的持久化钩子（见 15 章）、`BACKUP` 命令族与 `preload-file`
> 的完整语义（这两样是 8.10 才引入的，本文只在涉及启动加载时点到为止）。
>
> 本文所有行号基于 `/work/ai/cwork/redis`，分支 `unstable`，
> `git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55f`，
> 核对时间：2026-12-04。
>
> **版本号为什么是 `255.255.255`**：`src/version.h:REDIS_VERSION` 是 unstable 分支的占位符，
> 真实发布号在切稳定分支时人工改写。认准 `git describe --tags` 的结果。

## 11.1 两条路：快照与日志

持久化要解决的是一个很具体的问题：**进程重启后，内存里的东西怎么找回来**。
Redis 给了两条完全不同的路。

| | RDB | AOF |
| --- | --- | --- |
| 存的是什么 | 某一时刻的数据**快照** | 从某一时刻起的**命令流** |
| 文件格式 | 自定义的二进制 | RESP 协议文本（或 RDB 前导 + RESP） |
| 写盘时机 | 定时（`save` 阈值）或手动 `BGSAVE` | 每条写命令后追加 |
| 一次写盘的数据量 | 全量 | 增量（一条命令） |
| 崩溃后的数据 | 丢到上次快照为止 | 取决于 `appendfsync` 档位 |
| 恢复方式 | 读文件反序列化 | 重放命令 |
| 文件可读性 | 人读不了 | 人能读（`redis-check-aof` 能改） |

**最容易被讲错的一句话是「开了 AOF 就不会丢数据」。**

丢不丢数据取决于 `appendfsync`，不取决于开没开 AOF：

| `appendfsync` | 语义 | 崩溃最多丢 |
| --- | --- | --- |
| `no` | 只 `write()`，落盘交给操作系统 | 可能丢最近几秒；进程被 kill -9 时整个页缓存都可能丢 |
| `everysec`（默认） | 后台线程每秒 fsync 一次 | 约 1 秒 |
| `always` | 每条命令都 fsync | 理论上不丢（fsync 失败时进程直接 `exit(1)`） |

三档的枚举在 `src/server.h:AOF_FSYNC_NO`：

```c
// src/server.h:698-701
/* Append only defines */
#define AOF_FSYNC_NO 0
#define AOF_FSYNC_ALWAYS 1
#define AOF_FSYNC_EVERYSEC 2
```

`always` 那一档的狠劲在于：**fsync 失败 Redis 不降级，直接退出**（见 11.8 节）。

**另一个常见误解是「RDB 和 AOF 二选一」。** 实际上 AOF 的 base 文件
**默认就是 RDB 格式**（`aof-use-rdb-preamble` 默认 yes，见 `src/config.c:static_configs`），
真实形态是这样的：

```
appendonlydir/
├── appendonly.aof.manifest     ← manifest：谁在前谁在后，全在这
├── appendonly.aof.1.base.rdb   ← BASE：RDB 二进制快照
├── appendonly.aof.1.incr.aof   ← INCR：RESP 命令流
└── appendonly.aof.2.incr.aof
```

11.10 节会把 manifest 这套东西拆开讲。

## 11.2 RDB 的磁盘格式

RDB 是自定义的二进制格式，整份文件从头到尾是这样一串东西：

```
"REDIS" + 4 位版本号
aux 字段若干（redis-ver、redis-bits、ctime、used-mem ...）
数据（按 db 分区，每个 db 一段）
RDB_OPCODE_EOF
8 字节 CRC64
```

版本号在 `src/rdb.h:RDB_VERSION`：**这棵树是 17**。这个数字和 `redis_version` 没关系，
11.12 节会把它和几个历史版本排在一起看。

### 11.2.1 写出端：`rdbSaveRio`

整个 RDB 的骨架在 `rdbSaveRio()` 里，开头几行是关键（`src/rdb.c:rdbSaveRio`）：

```c
// src/rdb.c:2164-2168
        rdb->update_cksum = rioGenericUpdateChecksum;
    snprintf(magic,sizeof(magic),"REDIS%04d",RDB_VERSION);
    if (rdbWriteRaw(rdb,magic,9) == -1) goto werr;
    if (rdbSaveInfoAuxFields(rdb,rdbflags,rsi) == -1) goto werr;
    if (!(req & SLAVE_REQ_RDB_EXCLUDE_DATA) && rdbSaveModulesAux(rdb, REDISMODULE_AUX_BEFORE_RDB) == -1) goto werr;
```

**magic 只写 9 个字节。** `magic` 数组是 10 字节，但 `snprintf` 写的是
`"REDIS%04d"` —— 5 个字符加 4 位数字，末尾的 `\0` 不写，读取端也只读 9 字节。

**CRC64 是流式算的，不是最后回读一遍。** `rdb->update_cksum` 被设成
`rioGenericUpdateChecksum`（`src/rio.c:rioGenericUpdateChecksum`），它挂在 rio 的写入路径上：

```c
// src/rio.c:644-646
void rioGenericUpdateChecksum(rio *r, const void *buf, size_t len) {
    r->cksum = crc64(r->cksum,buf,len);
}
```

也就是说每写一块数据就顺手更新一次校验和，**不需要为了算校验和再过一遍数据**。
`rdbchecksum` 默认开（`src/config.c:static_configs`）；关掉的话 `cksum` 恒为 0，
读取端会跳过校验（11.6 节讲）。

文件末尾写 EOF opcode 和校验和（`src/rdb.c:rdbSaveRio`）：

```c
// src/rdb.c:2193-2199
    if (rdbSaveType(rdb,RDB_OPCODE_EOF) == -1) goto werr;

    /* CRC64 checksum. It will be zero if checksum computation is disabled, the
     * loading code skips the check in this case. */
    cksum = rdb->cksum;
    memrev64ifbe(&cksum);
    if (rioWrite(rdb,&cksum,8) == 0) goto werr;
```

### 11.2.2 aux 字段：把「这份快照是怎么来的」写进文件里

aux 字段是 RDB 头部的一堆「键 值」对，用 opcode `250` 标记。
`rdbSaveInfoAuxFields()`（`src/rdb.c:rdbSaveInfoAuxFields`）写的是
`redis-ver` / `redis-bits` / `ctime` / `used-mem`，另外还有
`repl-stream-db` / `repl-id` / `repl-offset`（**只在全量同步时才写**，
是 replica 续传的依据，12 章），以及 `aof-base` —— 后者标明这份 RDB
是不是当作 AOF 前导写的，正是 11.10 节 base/incr 结构的来源。

### 11.2.3 opcode：RDB 的指令集

RDB 里的「指令」是单字节。特殊 opcode 定义在 `src/rdb.h:RDB_OPCODE_KEY_NOEVICT`：

```c
// src/rdb.h:104-111
#define RDB_OPCODE_KEY_NOEVICT 241  /* Per-key attribute: bless NO-EVICT. No payload; presence flags the key. */
#define RDB_OPCODE_HASH_TEMPLATE 242 /* One hash template record. */
#define RDB_OPCODE_KEY_META   243   /* Key metadata (module metadata classes). */
#define RDB_OPCODE_SLOT_INFO  244   /* Individual slot info, such as slot id and size (cluster mode only). */
#define RDB_OPCODE_FUNCTION2  245   /* function library data */
#define RDB_OPCODE_FUNCTION_PRE_GA   246   /* old function library data for 7.0 rc1 and rc2 */
#define RDB_OPCODE_MODULE_AUX 247   /* Module auxiliary data. */
#define RDB_OPCODE_IDLE       248   /* LRU idle time. */
```

`241` 到 `255` 是保留给「特殊指令」的。**小于 241 的值是对象类型**
（`RDB_TYPE_STRING` = 0 一直到 `RDB_TYPE_GCRA` = 36，见 `src/rdb.h:RDB_TYPE_STRING`），
判定函数 `rdbIsObjectType()`（`src/rdb.h:rdbIsObjectType`）把 `src/rdb.h:__RDB_H` 跳过了 ——
那是当年 `RDB_TYPE_HASH_ZIPMAP` 留下的空洞。

### 11.2.4 长度编码：一堆长度怎么省字节

RDB 里所有长度都用同一套变长编码（`rdbSaveLen()`，`src/rdb.c:rdbSaveLen`）：
**高 2 位是编码类型，低 6 位（或后续字节）是值**。四档分别是
6 bit（≤63，1 字节）、14 bit（≤16383，2 字节）、32 bit（≤2^32-1，5 字节）、
64 bit（≤2^64-1，9 字节）。

**一个 key 的长度、字符串的长度、集合的元素个数，全走这一套。**
这意味着 RDB 里没有「固定长度的整数」这种东西 —— 哪怕是 hash 的字段数量，
也是变长的。这和 AOF 的 RESP 文本形成鲜明对比（RESP 里的整数是十进制 ASCII）。

## 11.3 一条 key 怎么写进 RDB

RDB 的写入单位是「一个 db 里的一批 key」。`rdbSaveDb()` 逐个遍历，
对每个 key 调 `rdbSaveKeyValuePair()`。**关键在取 TTL 的那一行**
（`src/rdb.c:rdbSaveDb`）：

```c
// src/rdb.c:2112-2113
        expire = kvobjGetExpire(kv);
        if (server.memory_tracking_enabled)
```

**过期时间不是从某张独立的表里查出来的 —— 它就挂在 key 自己的对象上。**
这棵树里 key 是一个 `kvobj`，value 和 TTL 元数据打包在同一个对象里（见 05 章）。

### 11.3.1 过期时间写在 key 前面

`rdbSaveKeyValuePair()` 的写法是「先把附属属性写出来，再写 type/key/value」
（`src/rdb.c:rdbSaveKeyValuePair`）：

```c
// src/rdb.c:1819-1822
    if (expiretime != -1) {
        if (rdbSaveType(rdb,RDB_OPCODE_EXPIRETIME_MS) == -1) return -1;
        if (rdbSaveMillisecondTime(rdb,expiretime) == -1) return -1;
    }
```

主体紧随其后（`src/rdb.c:rdbSaveKeyValuePair`）：先 `rdbSaveObjectType()`，
再 `rdbSaveStringObject()` 写 key，最后 `rdbSaveObject()` 写 value。
于是一个带 TTL 的 key 在文件里的布局是：

```
RDB_OPCODE_EXPIRETIME_MS  <8 字节毫秒时间戳>
RDB_OPCODE_IDLE           <变长>          ← 只有开了 LRU 策略才有
RDB_OPCODE_FREQ           <1 字节>        ← 只有开了 LFU 策略才有
RDB_TYPE_STRING           <变长 key> <变长 value>
```

**`RDB_OPCODE_EXPIRETIME`（秒精度，253）只读不写。**
`src/rdb.h:RDB_OPCODE_EXPIRETIME` 定义了它，`src/rdb.c:rdbLoadTime` 的注释也写明了
「This is only used to load old databases」—— 整个源码树里它只出现在
定义、加载路径（`src/rdb.c:rdbLoadRioWithLoadingCtxInternal`）和 `src/redis-check-rdb.c:redis_check_rdb`，
写出路径从来不碰它。这和网文里的说法差一截：**RDB 里没有一张
「过期时间表」了**，TTL 是跟着 key 走的。

### 11.3.2 落盘的两个系统调用

RDB 写完之后要落盘。`rdbSaveInternal()` 的收尾（`src/rdb.c:rdbSaveInternal`）：

```c
// src/rdb.c:2274-2275
    if (fflush(fp)) { err_op = "fflush"; goto werr; }
    if (fsync(fileno(fp))) { err_op = "fsync"; goto werr; }
```

注意这里用的是**裸 `fsync()`**，不是 `redis_fsync()`。而 AOF 的 fsync
在 Linux 上走的是 `fdatasync()`（`src/config.h:redis_fsync`）——
RDB 要的是「文件内容 + 元数据一起落盘」，因为它靠 `rename()` 做原子替换，
目录项也得同步。

**原子性靠 rename，不靠写。** `rdbSave()` 先写 `temp-<pid>.rdb`，
成功了才 rename（`src/rdb.c:rdbSave`），rename 之后还要
`fsyncFileDir(filename)` 把目录项也刷下去。
**任何时刻 `dump.rdb` 要么是上一份完整的，要么是这一份完整的。**

## 11.4 RDB 的快照靠 fork：copy-on-write 的代价

BGSAVE 的实现是 `rdbSaveBackground()`（`src/rdb.c:rdbSaveBackground`）。核心就是 fork
：

```c
// src/rdb.c:2361-2367
    if ((childpid = redisFork(CHILD_TYPE_RDB)) == 0) {
        int retval;

        /* Child */
        redisSetProcTitle("redis-rdb-bgsave");
        redisSetCpuAffinity(server.bgsave_cpulist);
        retval = rdbSave(req, filename,rsi,rdbflags);
```

**fork 之后父子共享同一份物理内存。** 子进程只读地遍历它，
父进程继续正常服务、写命令、改数据 —— 写的那一页被内核复制一份，
这就是 copy-on-write（CoW）。

**CoW 的代价是内存，不是时间。** fork 本身对大进程来说是 O(1) 的
（不复制页表），但子进程读一遍数据的过程中，如果父进程同时在写，
那些被写的页会被复制 —— 一份 8G 的数据集，BGSAVE 期间写入 1G，
实际内存峰值就可能是 9G。

Redis 的对策是**让子进程主动把不打算改的页交还给内核**。
`redisFork()` 的子进程分支里调了 `dismissMemoryInChild()`
（`src/server.c:redisFork`），干的事是：对那些子进程**永远不会再碰**的内存块
调 `madvise(MADV_DONTNEED)`，内核把干净的页直接丢掉 ——
**既不触发 CoW，也不占着物理内存**。

具体到对象级别是 `dismissObject()`（`src/object.c:dismissObject`）：

```c
// src/object.c:889-894
    if (server.thp_enabled) return;

    /* Currently we use zmadvise_dontneed only when we use jemalloc with Linux.
     * so we avoid these pointless loops when they're not going to do anything. */
#if defined(USE_JEMALLOC) && defined(__linux__)
    if (o->refcount != 1) return;
```

两个 early return 值得注意：**`server.thp_enabled` 为真时整个 dismiss
机制直接关掉**（透明大页和 `MADV_DONTNEED` 冲突）；
**`o->refcount != 1` 时跳过**（这个对象还被别处引用着，交还出去会出问题）。

RDB 写的时候，每写完一个 key 就顺手试一次（`src/rdb.c:rdbSaveDb`），
条件是 `dump_size > server.page_size/2` —— **小于半页的对象不值得遍历**，
遍历本身的 CPU 开销比省下来的内存还贵。

还有一处是**释放哈希表的桶数组**：`dismissKvstoreBucketsMemory()`
把 dict 的桶数组 madvise 掉。子进程只遍历不插入，桶数组不会被改 ——
不 CoW 也不占内存。`server.db[dbid].expires` 这张表的桶数组也一并释放
（`src/server.c:dismissMemoryInChild`，注释说得很清楚：「expire times are embedded in
key objects」）—— 这句话又一次确认了 TTL 不在独立的表里。

## 11.5 复制时的全量同步：不落盘的 diskless

网文里常说「replica 全量同步就是 master 生成一份 dump.rdb 然后传过去」。
**在这棵树里默认不是这样。** `repl-diskless-sync` 的默认值是 `1`
（`src/config.c:static_configs`），diskless 模式下 master **不生成磁盘文件**，
fork 出来的子进程直接把 RDB 字节流写进 socket。

### 11.5.1 怎么知道流到哪儿了：EOF marker

走 socket 有个问题：TCP 是流式的，接收方不知道数据什么时候结束。
Redis 的办法是在数据前后各写一段随机标记（`src/rdb.c:rdbSaveRioWithEOFMark`）：

```c
// src/rdb.c:2220-2227
    startSaving(RDBFLAGS_REPLICATION);
    getRandomHexChars(eofmark,RDB_EOF_MARK_SIZE);
    if (error) *error = 0;
    if (rioWrite(rdb,"$EOF:",5) == 0) goto werr;
    if (rioWrite(rdb,eofmark,RDB_EOF_MARK_SIZE) == 0) goto werr;
    if (rioWrite(rdb,"\r\n",2) == 0) goto werr;
    if (rdbSaveRio(req,rdb,error,RDBFLAGS_REPLICATION,rsi) == C_ERR) goto werr;
    if (rioWrite(rdb,eofmark,RDB_EOF_MARK_SIZE) == 0) goto werr;
```

前缀是 `$EOF:<40 个随机十六进制字符>\r\n`，后缀就是那 40 个字符本身
（`RDB_EOF_MARK_SIZE` = 40）。接收方一直读，**读到和前缀一样的 40 字节
就说明 RDB 主体结束了**。注意这段函数**只加前后缀，RDB 主体还是
`rdbSaveRio()` 写的** —— 格式和普通 RDB 完全一样，只是外面套了个壳。

### 11.5.2 子进程为什么不能直接写 socket

TLS 的会话状态在父进程里。子进程如果直接往 TLS socket 写，
父进程接管时就断了。所以走了一条**管道中转**（`src/rdb.c:rdbSaveToSlavesSockets`）：

```c
// src/rdb.c:5619-5625
        /* Before to fork, create a pipe that is used to transfer the rdb bytes to
         * the parent, we can't let it write directly to the sockets, since in case
         * of TLS we must let the parent handle a continuous TLS state when the
         * child terminates and parent takes over. */
        if (anetPipe(pipefds, O_NONBLOCK, 0) == -1) return C_ERR;
        server.rdb_pipe_read = pipefds[0]; /* read end */
        rdb_pipe_write = pipefds[1]; /* write end */
```

子进程往管道写，**父进程读出来往 socket 写**。TLS 的加密解密全在父进程。

顺带一提，`SLAVE_REQ_RDB_NO_COMPRESS` / `SLAVE_REQ_RDB_NO_CHECKSUM`
可以让子进程关掉压缩和校验和来省 CPU（`src/rdb.c:rdbSaveToSlavesSockets`），
**父进程的配置不受影响** —— 这是子进程里的临时修改。

## 11.6 RDB 的读取

读取的入口是 `rdbLoadRio()`。第一步是校验 magic 和版本号
（`src/rdb.c:rdbLoadRioWithLoadingCtxInternal`）：

```c
// src/rdb.c:4986-4994
    if (memcmp(buf,"REDIS",5) != 0) {
        serverLog(LL_WARNING,"Wrong signature trying to load DB from file");
        return C_ERR;
    }
    rdbver = atoi(buf+5);
    if (rdbver < 1 || rdbver > RDB_VERSION) {
        serverLog(LL_WARNING,"Can't handle RDB format version %d",rdbver);
        return C_ERR;
    }
```

**版本号检查是单向的：只接受 ≤ 当前版本的。** 所以旧版本 Redis 写的 RDB
新版本能读，新版本写的旧版本读不了 —— 这就是为什么 `RDB_VERSION` 每次
不兼容变更都要 +1（`src/rdb.h:RDB_VERSION` 的注释也这么说）。
`rdbver` 贯穿整个加载过程，用来决定某些 opcode 的解释方式。

### 11.6.1 类型分派：一个 while 循环读 opcode

加载的主体是一个大循环，每轮读一个 opcode。**关键在于 opcode 是
「先于 key」的属性，而不是 key 的一部分。** 过期时间的处理
（`src/rdb.c:rdbLoadRioWithLoadingCtxInternal`）：

```c
// src/rdb.c:5016-5024
            kvSpecAddMeta(&spec, KEY_META_ID_EXPIRE, expiretime);
            if (rioGetReadError(rdb)) goto eoferr;
            continue; /* Read next opcode. */
        } else if (type == RDB_OPCODE_EXPIRETIME_MS) {
            /* EXPIRETIME_MS: milliseconds precision expire times introduced
             * with RDB v3. Like EXPIRETIME but no with more precision. */
            expiretime = rdbLoadMillisecondTime(rdb,rdbver);
            kvSpecAddMeta(&spec, KEY_META_ID_EXPIRE, expiretime);
            if (rioGetReadError(rdb)) goto eoferr;
```

`continue` 的意思是：**这个 opcode 不是 key 的类型，继续读下一个**。
读到真正的对象类型时才往下走。

`kvSpecAddMeta(&spec, KEY_META_ID_EXPIRE, expiretime)` 是关键的一步 ——
**TTL 被塞进 `kvSpec`**，也就是「这个 key 的属性描述符」。
`kvSpec` 的定义在 `src/server.h:kvSpec`：

```c
// src/server.h:100-107
typedef struct kvSpec {
    uint8_t no_evict;
    /*** keymeta: ***/
    uint16_t numMeta;
    uint16_t metabits;
    /* Metadata is stored from the end backward, lowest class ID last. */
    uint64_t meta[KEY_META_ID_MAX];
} kvSpec;
```

**8 个槽位，class ID 0 预留给 EXPIRE**
（`src/keymeta.h:KEY_META_ID_EXPIRE`：`#define KEY_META_ID_EXPIRE 0 /* Must be first */`），
其余 7 个给模块用（`src/keymeta.h:KEY_META_ID_MAX`：`KEY_META_ID_MAX 8`）。
`meta[]` 数组存的是「值的容器」—— 小值内联，大值存指针。

于是「RDB 里没有独立的过期时间表」这件事就有了完整的因果链：
**写出**时 `kvobjGetExpire(kv)` 取到 TTL，编码成 `EXPIRETIME_MS` opcode；
**读取**时 `kvSpecAddMeta(&spec, KEY_META_ID_EXPIRE, t)` 把 TTL 塞回 `kvSpec`；
**落地**时 `spec` 变成新 kvobj 的一部分 —— key 从头到尾都带着自己的过期时间。

### 11.6.2 校验和：读到文件末尾才比对

CRC64 读的时候也是流式算的，校验发生在读完 EOF opcode 之后
（`src/rdb.c:rdbLoadRioWithLoadingCtxInternal`）。三个「不校验」的口子：`rdbchecksum no`
（写的时候关的）、`loading-skip-checksum yes`（读的时候跳过）、
`skip-checksum-validation`（模块加载期间临时关）。**其中 `cksum == 0`
是「写的时候没开校验」的信号，不是错误** —— 这一条很容易被误读成文件损坏。

## 11.7 AOF 的形态：命令流

AOF 记的是**命令**，不是数据。每条写命令执行完，Redis 把这条命令
按 RESP 协议序列化，追加到 AOF 缓冲区。

### 11.7.1 一条命令长什么样

`catAppendOnlyGenericCommand()`（`src/aof.c:catAppendOnlyGenericCommand`）是标准的 RESP
数组格式：`buf[0] = '*'`，然后是十进制的参数个数，再逐个写
`$<长度>\r\n<内容>\r\n`。`SET foo bar` 落盘就是
`*3\r\n$3\r\nSET\r\n$3\r\nfoo\r\n$3\r\nbar\r\n`。

**和 RDB 的对比很清楚：RDB 里所有长度都是变长二进制；AOF 里长度是
十进制 ASCII 文本。** AOF 更大，但人能读，`redis-check-aof` 也能改。

### 11.7.2 SELECT：什么时候才写

AOF 是命令流，命令要指明自己在哪个 db。`feedAppendOnlyFile()`
（`src/aof.c:feedAppendOnlyFile`）只在**目标 db 和上一次不一样**时才插一条
`SELECT`，然后更新 `server.aof_selected_db`。函数末尾那句注释是个要点：
**AOF 里的命令和复制流里传播的命令是同一种东西**，不需要额外的翻译层。

### 11.7.3 缓冲区与刷盘

命令先进 `server.aof_buf`（内存 sds），**在回到事件循环之前才刷盘**
（`src/aof.c:feedAppendOnlyFile`）。注释里那句「before the client will get a positive
reply」是语义上的承诺：**客户端收到 `+OK` 的时候，这条命令已经在 AOF 缓冲里了**。

同一个 `if` 的另一半是 `AOF_WAIT_REWRITE` —— 重写期间的状态，11.9 节讲。

### 11.7.4 加载：把命令当客户端请求执行

AOF 的加载不是「反序列化数据」，而是**造一个假客户端，把命令一条条喂进去**。
解析时以 `#` 开头的是**注解行**（比如 `aof-timestamp-enabled` 打开时写的
时间戳注解），直接跳过；其余按 `*<argc>` 读，参数个数不对就报格式错
（`src/aof.c:loadSingleAppendOnlyFile`）。

假客户端由 `createAOFClient()` 创建（`src/aof.c:createAOFClient`），
它带 `CLIENT_DENY_BLOCKING` 标志并且 `replstate` 被设成
`SLAVE_STATE_WAIT_BGSAVE_START` —— 后者是为了让 Redis **不给它发回复**。

## 11.8 AOF 的 fsync 策略

用[RDB 与 AOF](/labs/redis/#persistence)对比两次 everysec 掉电。两次 write 都成功，区别在于掉电前后台同步走到了哪里。

AOF 的写入分两步：`write()` 把数据交给内核，然后 `fsync()` 让内核
把它真正落到盘上。第二步才是「数据安全」的边界。

### 11.8.1 `redis_fsync`：Linux 上是 fdatasync

`src/config.h:redis_fsync`：

```c
// src/config.h:144-151
/* Define redis_fsync to fdatasync() in Linux and fsync() for all the rest */
#if defined(__linux__)
#define redis_fsync(fd) fdatasync(fd)
#elif defined(__APPLE__)
#define redis_fsync(fd) fcntl(fd, F_FULLFSYNC)
#else
#define redis_fsync(fd) fsync(fd)
#endif
```

三个平台三种实现：Linux 用 `fdatasync()`（只刷数据不刷元数据，省时间），
macOS 用 `fcntl(fd, F_FULLFSYNC)`（真正的全盘同步），其他平台退回 `fsync()`。

**注意 RDB 的收尾用的是裸 `fsync()`（`src/rdb.c:rdbSaveInternal`），不是这个宏** ——
两者的语义要求不一样。

### 11.8.2 `always`：失败就退出

`always` 档的实现在 `src/aof.c:flushAppendOnlyFile`，关键那几行是：

```c
// src/aof.c:1649-1654
         * AOF (see comment next to the exit(1) after write error above). */
        if (redis_fsync(server.aof_fd) == -1) {
            serverLog(LL_WARNING,"Can't persist AOF for fsync error when the "
              "AOF fsync policy is 'always': %s. Exiting...", strerror(errno));
            exit(1);
        }
```

**fsync 失败 → `exit(1)`。** 不是降级，不是打日志继续跑。
逻辑很直白：如果连 fsync 都失败了还继续服务，这个实例在攒一个
「客户端以为写成功了、其实迟早会丢」的状态 —— 那比直接死掉更糟。
而且这个 fsync 是**在主线程里同步做的**，每条命令一次，这是 `always` 慢的根本原因。

### 11.8.3 `everysec`：交给 BIO 线程

`everysec` 档（`src/aof.c:flushAppendOnlyFile`）：

```c
// src/aof.c:1660-1666
    } else if (server.aof_fsync == AOF_FSYNC_EVERYSEC &&
               server.mstime - server.aof_last_fsync >= 1000) {
        if (!sync_in_progress) {
            aof_background_fsync(server.aof_fd);
            server.aof_last_incr_fsync_offset = server.aof_last_incr_size;
        }
        server.aof_last_fsync = server.mstime;
```

**每秒最多提交一次 fsync 任务**，而且 `sync_in_progress` 保证同时只有
一个 fsync 在飞。fsync 本身在 BIO 线程里做（`aof_background_fsync()`
调 `bioCreateFsyncJob()`，`src/aof.c:aof_background_fsync`）。

**这就是 `everysec` 那一秒的来源**：fsync 在后台跑，主线程每 1000ms
检查一次「上一次 fsync 是不是已经超过 1 秒了」，是就再提交一个。
如果后台 fsync 还没做完（`sync_in_progress`），这次就跳过 —— 所以
实际间隔可能大于 1 秒。

还有一个「fsync 拖太久」的兜底（`src/aof.c:flushAppendOnlyFile`）：磁盘忙的时候，
Redis 会先「不等 fsync 直接写」，最多忍 2 秒；超过 2 秒就打日志
`Asynchronous AOF fsync is taking too long` 并把 `server.aof_delayed_fsync` 加一。
这时候数据在页缓存里，进程被 kill 不会丢（内核还有数据），但机器断电会丢。

## 11.9 AOF 重写：为什么需要它

AOF 只增不减。每条写命令都追加一行，删掉一个 1GB 的 value 也只是
追加一条 `DEL`。跑上几个月，AOF 会有几百 GB，**加载时间线性增长**。

重写（`BGREWRITEAOF`）的思路是：**把当前数据集翻译成「等价的命令序列」，
写进一个新文件**。比如一个 1GB 的 value 会被写成一条 `SET key <1GB>`，
但如果这个 value 被删了，重写后的文件里就**根本没有它**。

### 11.9.1 重写产出的是什么

两种模式，由 `aof-use-rdb-preamble` 决定（`src/aof.c:rewriteAppendOnlyFile`）：

```c
// src/aof.c:3279-3287
    startSaving(RDBFLAGS_AOF_PREAMBLE);

    if (server.aof_use_rdb_preamble) {
        int error;
        if (rdbSaveRio(SLAVE_REQ_NONE,&aof,&error,RDBFLAGS_AOF_PREAMBLE,NULL) == C_ERR) {
            errno = error;
            goto werr;
        }
    } else {
```

**默认走 RDB 那条路** —— 也就是说 base 文件是二进制快照，不是命令流。
关掉这个开关才会走 `rewriteAppendOnlyFileRio()`，逐个 key 翻译成命令：
**每种数据类型翻译成对应的「恢复命令」**（`rewriteObject()`，
`src/aof.c:rewriteObject`）—— string → `SET`，list → `RPUSH`，set → `SADD`，
zset → `ZADD`，hash → `HSET`，stream → `XADD`。加载时这些命令重放出来的
数据和原来等价。

TTL 单独翻译成一条 `PEXPIREAT`（`src/aof.c:rewriteObject`）：
`rioWriteBulkLongLong(r,expiretime)` 写的是**绝对毫秒时间戳**，
而不是相对毫秒的 `PEXPIRE` —— **重放多少次结果都一样**，这是幂等的关键。

### 11.9.2 重写期间的新命令去哪了

这是整个 AOF 设计里最绕的地方。答案是：**去一个新的 INCR 文件**。

`rewriteAppendOnlyFileBackground()` 的顺序是：**先把缓冲区刷干净 →
确认刷干净了（否则拒绝重写）→ 开一个新的 INCR 文件**。
那个「缓冲区没刷干净就拒绝重写」的检查很有意思
（`src/aof.c:rewriteAppendOnlyFileBackground`）：

```c
// src/aof.c:3368-3375
        serverLog(LL_WARNING,
            "Can't flush the AOF buffer to disk. Background AOF rewrite aborted.");
        server.aof_lastbgrewrite_status = C_ERR;
        /* Count it as a failure so that scheduled / automatic rewrites back
         * off via aofRewriteLimited() instead of retrying on every cron tick
         * while the write error persists. */
        server.stat_aofrw_consecutive_failures++;
        return C_ERR;
```

注释（同函数上一段）解释了原因：**缓冲区里残留的命令已经反映在子进程
即将拍的那个快照里了**，如果现在换文件，这些命令会在新 INCR 里再写一遍，
加载时**重放两次**。

`openNewIncrAofForAppend()`（`src/aof.c:openNewIncrAofForAppend`）根据 AOF 状态分两种：
`AOF_WAIT_REWRITE` 时用**临时** incr 文件（等重写成功后再改名并入 manifest），
`AOF_ON` 时用**正式的**新 incr 文件；而正式文件是先把 manifest 复制一份
（`aofManifestDup()`）再改，改完才原子换指针。三种 AOF 状态在
`src/server.h:AOF_OFF`：`AOF_OFF`（没开）、`AOF_ON`（正常）、
`AOF_WAIT_REWRITE`（刚 `CONFIG SET appendonly yes`，还在等第一次重写完成）。

`feedAppendOnlyFile()` 里的写入条件正是这个状态机（`src/aof.c:feedAppendOnlyFile`）：
**注意 `AOF_WAIT_REWRITE` 那半边还要求 `child_type == CHILD_TYPE_AOF`** ——
只有重写子进程真的起来了，临时 INCR 文件才在写。

### 11.9.3 重写完成后：manifest 换新

子进程退出后 `backgroundRewriteDoneHandler()` 接手（`src/aof.c:backgroundRewriteDoneHandler`），
之后的顺序是：取新 BASE 文件名（旧的降级成 HISTORY）→ rename 临时文件
→ 临时 INCR 也改名 → 旧的 INCR 标成 HISTORY → 持久化 manifest →
删 HISTORY 文件。**注意「Dup a temporary aof_manifest」这个模式** ——
所有改动先在副本上做，成功了才原子换指针（`backgroundRewriteDoneHandler()`：
`aofManifestFreeAndUpdate(temp_am)`）。**manifest 从不处于「改了一半」的状态。**

### 11.9.4 重写失败会怎样

重写失败**不会丢数据**：旧的 base + incr 还在 manifest 里，继续用。
Redis 只是把失败次数记下来，连续失败超过阈值就退避
（`aofRewriteLimited()`，`src/aof.c:aofRewriteLimited`），
退避是**指数增长**的（`next_delay_minutes * 2`，封顶在
`AOF_REWRITE_LIMIT_MAX_MINUTES`，见 `aofRewriteLimited()`）。

## 11.10 多段 AOF：manifest 与文件组织

这棵树里 **AOF 不是一个文件**，而是一个目录里的若干文件，
外加一个描述它们关系的 manifest。

### 11.10.1 三种文件类型

文件分三类，`src/aof.c` 的注释是这么说的：

| 类型 | 记号 | 内容 | 数量 |
| --- | --- | --- | --- |
| BASE | `b` | 上次重写时的快照（默认是 RDB 格式） | 至多 1 个，永远排第一 |
| INCR | `i` | 上次成功重写之后的所有写命令 | 0 到多个，有序 |
| HISTORY | `h` | 已被新 base 取代的旧文件 | 多个，重写成功后删除 |

类型枚举和文件描述结构在 `src/server.h:aof_file_type`：

```c
// src/server.h:2110-2119
    AOF_FILE_TYPE_INCR  = 'i', /* INCR file */
} aof_file_type;

typedef struct {
    sds           file_name;  /* file name */
    long long     file_seq;   /* file sequence */
    aof_file_type file_type;  /* file type */
    long long     start_offset;  /* the start replication offset of the file */
    long long     end_offset;    /* the end replication offset of the file */
} aofInfo;
```

**`start_offset` / `end_offset` 是这棵树新增的字段**（7.0 的 manifest
没有它们，8.0 才加上，见 11.12 节）。它们记的是**这个文件对应的复制偏移量**
区间 —— 有了它才能把本地 AOF 和复制流对齐。

### 11.10.2 manifest 长什么样

manifest 是纯文本，一行一个文件，格式是「键 值 键 值 ...」。
五种键定义在 `src/aof.c:AOF_MANIFEST_KEY_FILE_NAME`：

```c
// src/aof.c:87-92
/* AOF manifest key. */
#define AOF_MANIFEST_KEY_FILE_NAME   "file"
#define AOF_MANIFEST_KEY_FILE_SEQ    "seq"
#define AOF_MANIFEST_KEY_FILE_TYPE   "type"
#define AOF_MANIFEST_KEY_FILE_STARTOFFSET "startoffset"
#define AOF_MANIFEST_KEY_FILE_ENDOFFSET   "endoffset"
```

序列化由 `aofInfoFormat()` 完成（`src/aof.c:aofInfoFormat`），写出的顺序是固定的
**BASE → HISTORY → INCR**（`src/aof.c:getAofManifestAsString`）。一个真实的样子：

```
file appendonly.aof.1.base.rdb seq 1 type b startoffset 0 endoffset 1000
file appendonly.aof.2.incr.aof seq 2 type i startoffset 1001 endoffset 5000
```

读的时候是严格解析（`src/aof.c:aofLoadManifestFromFile`）：

```c
// src/aof.c:330-336
        for (int i = 0; i < argc; i += 2) {
            if (!strcasecmp(argv[i], AOF_MANIFEST_KEY_FILE_NAME)) {
                ai->file_name = sdsnew(argv[i+1]);
                if (!pathIsBaseName(ai->file_name)) {
                    err = "File can't be a path, just a filename";
                    goto loaderr;
                }
```

**`pathIsBaseName` 这个检查是有安全含义的**：文件名不能带路径，
否则一个恶意构造的 manifest 就能让 Redis 读目录外的文件。

### 11.10.3 manifest 的原子更新

manifest 是整个 AOF 的「目录」，**它坏了整个 AOF 就废了**。
所以它的更新走的是「临时文件 + fsync + rename + fsync 目录」
（`src/aof.c:writeAofManifestFileToDir`）：

```c
// src/aof.c:593-596

    if (rename(tmp_am_filepath, am_filepath) != 0) {
        serverLog(LL_WARNING,
            "Error trying to rename the temporary manifest file %s into %s: %s",
            tmp_am_filepath, am_filepath, strerror(errno));
```

**和 RDB 的落盘套路一模一样**（`rdbSave()` 的 rename + `src/rdb.c:rdbSave`
的 `fsyncFileDir`）—— 同一个模式在 Redis 里到处出现：**先写临时文件，
fsync，rename，再 fsync 目录**。

## 11.11 启动时怎么选：loadDataFromDisk

Redis 启动时从哪儿恢复数据？决策在 `loadDataFromDisk()`（`src/server.c:loadDataFromDisk`），
优先级是三级的：`preload-file`（8.10 新增）→ 显式指定，**覆盖其他一切**；
AOF 开着且有文件 → 加载 AOF；否则 → 加载 RDB。

第二级和第三级的分叉（`src/server.c:loadDataFromDisk`）：

```c
// src/server.c:8163-8169
    if (!loaded && server.aof_state == AOF_ON) {
        int ret = loadAppendOnlyFiles(server.aof_manifest);
        if (ret == AOF_FAILED || ret == AOF_OPEN_ERR)
            exit(1);
        if (ret != AOF_NOT_EXIST) {
            serverLog(LL_NOTICE, "DB loaded from append only file: %.3f seconds", (float)(ustime()-start)/1000000);
            loaded = 1;
```

**AOF 开着就走 AOF，RDB 被完全忽略 —— 即使 `dump.rdb` 存在。**
这就是「开了 AOF 之后 RDB 就不起作用了」的准确含义。

RDB 分支里有一处容易漏掉的细节（`src/server.c:loadDataFromDisk`）：

```c
// src/server.c:8175-8179
        if (iAmMaster()) {
            /* Master may delete expired keys when loading, we should
             * propagate expire to replication backlog. */
            createReplicationBacklog();
            rdb_flags |= RDBFLAGS_FEED_REPL;
```

**master 加载数据时会删掉已经过期的 key，这个删除动作要传播给 replica**
（`RDBFLAGS_FEED_REPL`）。不这么做的话，master 加载后数据集和 replica
就对不上了。

### 11.11.1 AOF 的加载顺序：base 先，incr 后

`loadAppendOnlyFiles()` 按 manifest 里的顺序加载：**BASE 先，然后是 INCR**。
base 的加载（`src/aof.c:loadAppendOnlyFiles`）：

```c
// src/aof.c:2216-2223
    /* Load BASE AOF if needed. */
    if (am->base_aof_info) {
        serverAssert(am->base_aof_info->file_type == AOF_FILE_TYPE_BASE);
        aof_name = (char*)am->base_aof_info->file_name;
        updateLoadingFileName(aof_name);
        base_size = getAppendOnlyFileSize(aof_name, NULL);
        last_file = ++aof_num == total_num;
        start = ustime();
```

**「截断的文件如果不是最后一个，就是致命错误」** —— 这条规则同样适用于
incr 文件（`src/aof.c:loadAppendOnlyFiles`）。道理很清楚：**中间的文件被截断，
说明后面的 incr 是在一个不完整的基础上继续写的，重放出来的数据是错的**。
只有最后一个文件可以截断。

### 11.11.2 启动时开 AOF：空数据集也要造个 base

`openAof()` 会检查：如果 manifest 里既没有 base 也没有 incr
（**全新的空数据集**），**强制创建一个 base 文件**
（`src/aof.c:aofOpenIfNeededOnServerStart`）：

```c
// src/aof.c:757-764
    size_t incr_aof_len = listLength(server.aof_manifest->incr_aof_list);
    if (!server.aof_manifest->base_aof_info && !incr_aof_len) {
        sds base_name = getNewBaseFileNameAndMarkPreAsHistory(server.aof_manifest);
        sds base_filepath = makePath(server.aof_dirname, base_name);
        if (rewriteAppendOnlyFile(base_filepath) != C_OK) {
            exit(1);
        }
        sdsfree(base_filepath);
```

这保证了 manifest 从一开始就是「base + incr」的形态，
**BASE 至多一个、永远排第一**这条不变量始终成立。

然后打开最后一个 incr 文件（`src/aof.c:aofOpenIfNeededOnServerStart`）：`open()` 的 flags 里
`O_APPEND` 是必须的，有 incr 就在后面接着写，没有 incr（`incr_aof_len == 0`）
才额外加 `O_TRUNC` 清掉残留；打不开就直接 `exit(1)`。

**启动时 AOF 的这三个文件（base、最后一个 incr、manifest）都必须就位，
Redis 才能进入正常服务。**

### 11.11.3 运行时打开 AOF

`CONFIG SET appendonly yes` 走 `startAppendOnly()`（`src/aof.c:startAppendOnly`）：
**状态先变成 `AOF_WAIT_REWRITE`，然后才触发重写。** 在重写子进程起来之前，
写命令进的是**临时 incr 文件**（`src/aof.c:openNewIncrAofForAppend`），
等重写成功了才改名入 manifest。

「有别的后台任务在跑」或「正在事务里」这两种情况下，
重写会被推迟（`aof_rewrite_scheduled = 1`），**但 AOF 状态已经是
`AOF_WAIT_REWRITE` 了** —— 数据不会因为重写没开始而丢。

## 11.12 与网文 / 7.x 的差异

下面每一条都在这棵树里核对过。左列是常见网文说法，右列是这棵树的实际。

| 位置 | 常见说法 | 这棵树（8.12-m02） |
| --- | --- | --- |
| RDB 版本号 | 「RDB 版本一直是 9/10」 | **17**（`src/rdb.h:RDB_VERSION`）。7.0=10，7.2=11，7.4~8.4=12，8.6=13，8.8=14，8.10=15，8.12=17 |
| RDB 里的过期时间 | 「RDB 里有一张 expires 表」 | **没有**。TTL 是 opcode（`EXPIRETIME_MS`），跟着 key 走。`db->expires` 只剩一个索引用途 |
| `EXPIRETIME`（秒）opcode | 「RDB 会写秒精度的过期时间」 | **只读不写**。写出路径只有 `EXPIRETIME_MS`（`src/rdb.c:rdbSaveKeyValuePair`） |
| AOF 的形态 | 「AOF 是一个文件，里面是命令」 | **一个目录 + 一个 manifest**。base / incr / history 三类文件（`src/aof.c`） |
| AOF 前导 | 「AOF 就是命令流」 | **默认 base 是 RDB 二进制**（`aof-use-rdb-preamble` 默认 1，`src/config.c:static_configs`）。只有 incr 是命令流 |
| AOF 重写期间的命令 | 「重写期间新命令写进老 AOF」 | **写进新的 incr 文件**，老文件留给子进程拍快照（`src/aof.c:rewriteAppendOnlyFileBackground`） |
| 全量同步 | 「master 生成 dump.rdb 传过去」 | **默认不落盘**（`repl-diskless-sync` 默认 1，`static_configs`），子进程经管道把 RDB 字节流写给父进程 |
| 全量同步的结束标志 | 「靠 RDB 的 EOF opcode 判断结束」 | **靠 `$EOF:<40 字节随机串>` 前后标记**（`src/rdb.c:rdbSaveRioWithEOFMark`） |
| `appendfsync always` | 「每次 fsync 失败就打个警告」 | **直接 `exit(1)`**（`src/aof.c:flushAppendOnlyFile`） |
| `everysec` 的 1 秒 | 「每条命令都检查是不是超过 1 秒」 | **每次刷盘时检查**，且 fsync 在 BIO 线程；fsync 没做完就跳过这次（同上） |
| fsync 的实现 | 「一律 `fsync()`」 | **Linux 上是 `fdatasync()`**，macOS 是 `fcntl(F_FULLFSYNC)`（`src/config.h:redis_fsync`）。RDB 收尾反而用裸 `fsync()` |
| fork 的代价 | 「fork 会复制整个内存，很慢」 | fork 本身 O(1)。代价是 CoW，Redis 用 `madvise(MADV_DONTNEED)` 把不碰的页交还内核来压（`src/object.c:dismissObject`） |
| manifest 是不是新的 | 「多段 AOF 是新版本才有的」 | **7.0 就有了**。这棵树新增的是 `startoffset`/`endoffset`（8.0）和 `BACKUP` 命令族、`preload-file`（8.10） |
| RDB 的新 opcode | 「opcode 最高到 255 且很久没变」 | 241 `KEY_NOEVICT`（8.12 新增）、242 `HASH_TEMPLATE`（8.10）、243 `KEY_META`（8.6）都是近几个版本加的 |

## 11.13 本章要点回顾

### 关键要点

1. RDB 是某一时刻的数据快照，AOF 是从某时刻起的命令流。
   **「开了 AOF 就不丢数据」是错的** —— 丢不丢取决于 `appendfsync` 档位：
   `no` / `everysec`（默认，丢约 1 秒）/ `always`。
2. RDB 文件的骨架是：9 字节 magic（`REDIS` + 4 位版本号）、若干 aux 字段、
   按 db 分区的数据、EOF opcode、8 字节 CRC64。magic 只写 9 字节，
   `snprintf` 的 `\0` 不落盘。
3. 这棵树的 `RDB_VERSION` 是 **17**（`src/rdb.h:RDB_VERSION`）。版本号检查是单向的
   —— 只接受 ≤ 当前版本的 RDB，所以不兼容变更必须 +1。
4. CRC64 是**流式算的**：写的时候挂在 rio 的写入回调上，
   读的时候同样流式累计，**不需要为了校验和再过一遍数据**。
   写时关掉校验的话，文件末尾的 cksum 是 0，读端据此跳过校验。
5. RDB 里**没有独立的过期时间表**。TTL 通过 `RDB_OPCODE_EXPIRETIME_MS`
   这个 opcode 写在 key 前面，读回来塞进 `kvSpec` 的 `KEY_META_ID_EXPIRE` 槽。
   秒精度的 `RDB_OPCODE_EXPIRETIME` **只读不写**。
6. RDB 的原子性靠「写临时文件 → fsync → rename → fsync 目录」，
   不靠写本身。任何时刻 `dump.rdb` 要么是上一份完整的，要么是这一份完整的。
7. BGSAVE 的 fork 本身是 O(1) 的，真正的代价是 **copy-on-write**：
   父进程写的页会被复制一份。Redis 用 `dismissObject()` /
   `dismissKvstoreBucketsMemory()` 把子进程不碰的内存
   `madvise(MADV_DONTNEED)` 掉，既不 CoW 也不占物理内存。
   开了透明大页（THP）时这套机制整个失效。
8. 全量同步**默认不落盘**（`repl-diskless-sync` 默认 1）。子进程把 RDB
   字节流经**管道**写给父进程（TLS 会话状态在父进程里），
   前后各加一段 `$EOF:<40 字节随机十六进制>` 标记来界定数据边界。
9. AOF 存的是 **RESP 格式的命令**（长度是十进制 ASCII），
   和 RDB 的变长二进制长度是两套完全不同的编码。
   AOF 加载靠一个假客户端把命令当请求执行。
10. `appendfsync always` 的 fsync 在主线程同步做，**失败直接 `exit(1)`** ——
    不降级、不继续服务。`everysec` 的 fsync 在 BIO 线程里做，
    磁盘太忙时会先「不等 fsync 直接写」，最多忍 2 秒。
11. `redis_fsync` 在 Linux 上是 `fdatasync()`、macOS 上是
    `fcntl(F_FULLFSYNC)`。**RDB 收尾用的是裸 `fsync()`**，因为它靠 rename
    做原子替换，目录项也要同步。
12. AOF 重写把数据集翻译成等价命令（string → `SET`、TTL → `PEXPIREAT`，
    用绝对时间戳保证幂等）。重写期间的新命令**写进新的 incr 文件**，
    老文件留给子进程拍快照。
13. 重写前会检查 `server.aof_buf` 是否刷干净了 —— 没刷干净就拒绝重写，
    否则那些命令会在新文件里再写一遍，**加载时重放两次**。
14. 多段 AOF = 一个目录 + 一个 manifest。文件分 BASE（至多 1 个，永远排第一）、
    INCR（0 到多个）、HISTORY（重写成功后删除）三类。
    manifest 的更新走「临时文件 → fsync → rename → fsync 目录」。
15. 启动时的优先级是 `preload-file` > AOF > RDB。**AOF 开着就完全不看 RDB**。
    中间的文件被截断是致命错误，只有最后一个文件可以截断。
16. AOF 有三个状态：`AOF_OFF` / `AOF_ON` / `AOF_WAIT_REWRITE`。
    运行时打开 AOF 时状态先变成 `AOF_WAIT_REWRITE`，
    期间的写命令进**临时 incr 文件**，重写成功后才改名入 manifest。

## 11.14 接下来

这一章把「数据怎么落到盘上」讲完了。但落盘只是持久化的一半 ——
另一半是**这些数据怎么从 master 传到 replica**。接下来的问题是：

- replica 起来之后，怎么向 master 要数据？`PSYNC` 握手的每一步在做什么？
- master 发的是完整的 RDB，还是从某个偏移量开始的增量命令流？
- replica 断线重连，master 手上还有没有它需要的增量？**复制积压缓冲区**
  是怎么撑住这段空窗的？
- 如果积压缓冲区被覆盖了，replica 只能重新全量同步 —— 这期间写命令
  积压在哪里？

这些是 [12 复制链路：从 PSYNC 到增量](./12-复制链路从PSYNC到增量.md) 的内容。
那一章会接着本树的 `replid` / `repl-offset`（本树 RDB aux 字段里带的
那两个，见 11.2.2 节）往下讲。

## 引用

本文涉及的结构体、宏与函数，均取自 Redis 源码
（`/work/ai/cwork/redis`，分支 `unstable`，
`git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55f`，
核对时间：2026-12-04）：

| 事实 | 出处 |
| --- | --- |
| `appendfsync` 三档的枚举值（AOF_FSYNC_NO 0 / ALWAYS 1 / EVERYSEC 2） | `src/server.h:AOF_FSYNC_NO` |
| `aof-use-rdb-preamble` 默认 yes，即 AOF 的 base 文件默认是 RDB 格式 | `src/config.c:static_configs` |
| `repl-diskless-sync` 默认 1，即全量同步默认不落盘 | 同上 |
| `rdbchecksum` 默认 yes | 同上 |
| 当前 RDB 格式版本号是 17；不兼容变更才 +1 | `src/rdb.h:RDB_VERSION` |
| RDB 对象类型编号范围（0 起，36 为 GCRA，8 是空洞） | `src/rdb.h:RDB_TYPE_STRING` |
| `rdbIsObjectType()` 判定对象类型 | `src/rdb.h:rdbIsObjectType` |
| 特殊 opcode 定义（241-255，含 KEY_NOEVICT / HASH_TEMPLATE / KEY_META） | `src/rdb.h:RDB_OPCODE_KEY_NOEVICT` |
| 秒精度 `RDB_OPCODE_EXPIRETIME`（253）的定义 | `src/rdb.h:RDB_OPCODE_EXPIRETIME` |
| `RDB_OPCODE_EXPIRETIME` 只用于加载旧库，写出路径不用 | `src/rdb.c:rdbLoadTime` |
| `redis-check-rdb` 也只按加载语义处理 `RDB_OPCODE_EXPIRETIME` | `src/redis-check-rdb.c:redis_check_rdb` |
| RDB 头部写 magic（`REDIS%04d`，9 字节）并挂上 CRC64 回调 | `src/rdb.c:rdbSaveRio` |
| RDB 末尾写 EOF opcode 和 8 字节 CRC64 | 同上 |
| aux 字段写入（redis-ver / redis-bits / ctime / used-mem / repl-* / aof-base） | `src/rdb.c:rdbSaveInfoAuxFields` |
| CRC64 是流式累计（rio 写入回调） | `src/rio.c:rioGenericUpdateChecksum` |
| RDB 长度编码的 6/14/32/64 bit 四档 | `src/rdb.c:rdbSaveLen` |
| 一条 key 的 TTL 从 `kvobjGetExpire()` 取，挂在 key 对象上 | `src/rdb.c:rdbSaveDb` |
| 写出时过期时间用 `RDB_OPCODE_EXPIRETIME_MS` | `src/rdb.c:rdbSaveKeyValuePair` |
| 写出顺序：先附属属性，再 type / key / value | 同上 |
| RDB 落盘收尾：`fflush` + 裸 `fsync()`（不是 `redis_fsync`） | `src/rdb.c:rdbSaveInternal` |
| RDB 通过 rename 原子替换旧文件 | `src/rdb.c:rdbSave` |
| rename 之后还要 `fsyncFileDir()` 同步目录项 | 同上 |
| `rdbSaveBackground()` 是 BGSAVE 的入口 | `src/rdb.c:rdbSaveBackground` |
| BGSAVE 子进程里 fork 后调用 `rdbSave()` | 同上 |
| RDB 写每个 key 后按 `page_size/2` 阈值尝试 dismiss | `rdbSaveDb` |
| fork 子进程调用 `dismissMemoryInChild()` 释放不碰的内存 | `src/server.c:redisFork` |
| `dismissObject()` 用 madvise 交还内存，THP 开启时直接返回 | `src/object.c:dismissObject` |
| `dismissKvstoreBucketsMemory()` 释放 kvstore 的桶数组 | `src/server.c:dismissKvstoreBucketsMemory` |
| 子进程释放 expires kvstore 的桶数组（TTL 已内嵌在 key 对象里） | `src/server.c:dismissMemoryInChild` |
| 加载 RDB 时校验 magic 和版本号（只接受 ≤ 当前版本） | `src/rdb.c:rdbLoadRioWithLoadingCtxInternal` |
| 加载端处理 `EXPIRETIME` / `EXPIRETIME_MS`，塞进 `kvSpec` | 同上 |
| `kvSpec` 结构：8 个元数据槽，class 0 预留给 EXPIRE | `src/server.h:kvSpec` |
| `KEY_META_ID_EXPIRE` 是 0，且必须排第一 | `src/keymeta.h:KEY_META_ID_EXPIRE` |
| `KEY_META_ID_MAX` 是 8 | `src/keymeta.h:KEY_META_ID_MAX` |
| 读完后比对 CRC64；cksum 为 0 表示写时关了校验，不是损坏 | `rdbLoadRioWithLoadingCtxInternal` |
| diskless 复制用 `$EOF:<40 字节随机串>` 前后标记界定边界 | `src/rdb.c:rdbSaveRioWithEOFMark` |
| 非 TLS 通道时用管道中转，子进程不直接写 socket | `src/rdb.c:rdbSaveToSlavesSockets` |
| 子进程可临时关掉压缩和校验和，不影响父进程配置 | 同上 |
| AOF 命令的 RESP 序列化 | `src/aof.c:catAppendOnlyGenericCommand` |
| AOF 在目标 db 变化时才写 SELECT | `src/aof.c:feedAppendOnlyFile` |
| AOF 命令先进内存缓冲，回事件循环前才刷盘 | 同上 |
| AOF 加载靠假客户端；注解行以 `#` 开头被跳过 | `src/aof.c:loadSingleAppendOnlyFile` |
| `createAOFClient()`：假客户端不阻塞、不收回复 | `src/aof.c:createAOFClient` |
| `redis_fsync`：Linux 用 fdatasync，macOS 用 fcntl(F_FULLFSYNC) | `src/config.h:redis_fsync` |
| `always` 档 fsync 失败直接 `exit(1)` | `src/aof.c:flushAppendOnlyFile` |
| `everysec` 档每秒最多提交一次后台 fsync | 同上 |
| fsync 交给 BIO 线程（`bioCreateFsyncJob`） | `src/aof.c:aof_background_fsync` |
| 磁盘忙时最多等 2 秒就跳过 fsync 直接写 | `flushAppendOnlyFile` |
| AOF 重写时 base 用 RDB 格式还是命令流，由 `aof-use-rdb-preamble` 决定 | `src/aof.c:rewriteAppendOnlyFile` |
| `rewriteObject()` 把 string 翻译成 SET | `src/aof.c:rewriteObject` |
| 重写时 TTL 翻译成绝对时间的 `PEXPIREAT` | 同上 |
| 重写前必须把 AOF 缓冲刷干净，否则拒绝重写（否则会重放两次） | `src/aof.c:rewriteAppendOnlyFileBackground` |
| manifest 副本改好后原子换指针 | `src/aof.c:backgroundRewriteDoneHandler` |
| `AOF_WAIT_REWRITE` 期间写命令进临时 incr 文件 | `src/aof.c:openNewIncrAofForAppend` |
| 重写连续失败时指数退避（翻倍并封顶） | `src/aof.c:aofRewriteLimited` |
| AOF 三种文件类型（BASE / INCR / HISTORY）的语义 | `src/aof.c` |
| manifest 的五种键（file / seq / type / startoffset / endoffset） | `src/aof.c:AOF_MANIFEST_KEY_FILE_NAME` |
| `aofInfoFormat()` 的输出格式 | `src/aof.c:aofInfoFormat` |
| manifest 写出顺序：BASE → HISTORY → INCR | `src/aof.c:getAofManifestAsString` |
| manifest 解析：严格校验，文件名不允许带路径 | `src/aof.c:aofLoadManifestFromFile` |
| manifest 原子更新：临时文件 → fsync → rename → fsync 目录 | `src/aof.c:writeAofManifestFileToDir` |
| 启动时 AOF 优先于 RDB | `src/server.c:loadDataFromDisk` |
| master 加载 RDB 时要先建复制积压缓冲区并传播 expire | 同上 |
| `loadDataFromDisk()` 是启动加载的入口 | 同上 |
| AOF 加载顺序：base 先、incr 后 | `src/aof.c:loadAppendOnlyFiles` |
| 中间的 AOF 文件被截断是致命错误，只有最后一个可以截断 | 同上 |
| 空数据集启动时强制创建 base 文件 | `src/aof.c:aofOpenIfNeededOnServerStart` |
| 打开 incr 文件用 `O_APPEND`，新文件加 `O_TRUNC` | 同上 |
| `startAppendOnly()`：状态先变 `AOF_WAIT_REWRITE` 再触发重写 | `src/aof.c:startAppendOnly` |
| AOF 三种状态（OFF / ON / WAIT_REWRITE） | `src/server.h:AOF_OFF` |
| `aofInfo` 结构，含 `start_offset` / `end_offset` | `src/server.h:aof_file_type` |
| unstable 分支的版本号是占位符 `255.255.255` | `src/version.h:REDIS_VERSION` |
| RDB 版本号演进：7.0=10、7.2=11、7.4~8.4=12、8.6=13、8.8=14、8.10=15、8.12=17 | `git show <tag>:src/rdb.h`（7.0.0 / 7.2.0 / 7.4.0 / 8.0.0 / 8.4.8 / 8.6.0 / 8.8.0 / 8.10.0 / 8.12.0） |
| manifest 在 7.0.0 就已存在 | `git show 7.0.0:src/aof.c` |
| `startoffset` / `endoffset` 是 8.0.0 新增，7.0.0 没有 | `git show 7.0.0:src/aof.c`、`git show 8.0.0:src/aof.c` |
| `preload-file` 是 8.10.0 新增 | `git show 7.0.0:src/config.c`、`git show 8.10.0:src/config.c` |
| opcode 241 `KEY_NOEVICT` 是 8.12.0 新增，242 是 8.10.0，243 是 8.6.0 | `git show 8.6.0:src/rdb.h`、`git show 8.10.0:src/rdb.h`、`git show 8.12.0:src/rdb.h` |
| 7.0.0 的 `rdbSaveDb` 会单独保存 `db->expires` 的大小（7.0 时期 expires 是独立 dict） | `git show 7.0.0:src/rdb.c` |
