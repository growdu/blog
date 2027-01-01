---
description: "rte_mbuf 是 DPDK 最核心的数据结构，27.03 把它扁平化了 —— 老文章里的 rte_mbuf_core 与 rte_mbuf_seg 已经合并成一个。本文逐字段讲清布局、三个地址字段互斥的巧思、私有数据怎么挂，以及间接 mbuf 与分段链的区别。"
---

# mbuf：布局与生命周期

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：扁平化后的 `struct rte_mbuf` 逐字段解读、`buf_iova` 与 `next` 的互斥关系、私有数据的挂法、mbuf 池的创建、indirect mbuf 与分段链的差别。 | 2026-12-02 |

> mbuf 是 DPDK 里**最重要的一个数据结构**。每一个包、每一个描述符、
> 每一个协议栈层的上下文，最终都落在一个 `struct rte_mbuf` 上。
>
> 而在 27.03 里它被**扁平化**了 —— 这是本章要讲的第一件事。
>
> 读完之后你应该能回答：
> 1. `rte_mbuf_core` 和 `rte_mbuf_seg` 这两个结构体去哪了？
> 2. `buf_addr`、`buf_iova`、`next` 三个字段为什么不能同时有意义？
> 3. 私有数据（`priv_size`）挂在哪、怎么访问？
> 4. indirect mbuf 和分段链（chain）解决的是同一个问题吗？

本文所有行号基于 `/Users/growduduan/cwork/dpdk`（`27.03.0-rc0`）。

## 5.1 一处结构性变化：mbuf 被扁平化了

| | 18.11 ~ 22.11 | 26.11 / 27.03 |
| --- | --- | --- |
| 结构体 | `struct rte_mbuf_core` + `struct rte_mbuf_seg` | **合并成一个 `struct rte_mbuf`** |
| 定义位置 | `rte_mbuf_core.h` / `rte_mbuf.h` | `lib/mbuf/rte_mbuf_core.h:rte_mbuf` |
| 段之间的关系 | `mbuf_core` 末尾挂 `mbuf_seg` 数组 | `next` 指针直接挂在同一个结构里 |

```
$ grep -rn "struct rte_mbuf_core\|struct rte_mbuf_seg" ~/cwork/dpdk
（零命中）
```

**这两个结构体在 27.03 里不存在了。** 现在是：

```c
struct __rte_cache_aligned rte_mbuf {
	void *buf_addr;           /**< Virtual address of segment buffer. */
#if RTE_IOVA_IN_MBUF
	alignas(sizeof(rte_iova_t)) rte_iova_t buf_iova;
#else
	struct rte_mbuf *next;
#endif
	...
```

`lib/mbuf/rte_mbuf_core.h:rte_mbuf`。

> **注意文件名的迷惑性**：文件还叫 `rte_mbuf_core.h`，
> 但里面已经没有 `rte_mbuf_core` 这个结构体了。

## 5.2 逐字段读一遍

### 5.2.1 第一段：buffer 地址与 next

```c
void *buf_addr;           /**< Virtual address of segment buffer. */
#if RTE_IOVA_IN_MBUF
	alignas(sizeof(rte_iova_t)) rte_iova_t buf_iova;
#else
	struct rte_mbuf *next;
#endif
```

**这是整个结构里最巧的一处设计**，也是最容易看漏的一处。

| 编译选项 | 第一个 cache 行的第 2 个槽 | 含义 |
| --- | --- | --- |
| `RTE_IOVA_IN_MBUF=1` | `buf_iova` | 网卡 DMA 用的**物理地址** |
| `RTE_IOVA_IN_MBUF=0` | `next` | 下一个分段的指针 |

**同一个位置，两种用途，互斥。** 原因：

- 在 **IOVA 模式**下（网卡用物理地址 DMA），`buf_iova` 必须存在，
  否则每次 DMA 都要反查地址表
- 在 **纯 VA 模式**下，物理地址字段没意义，
  而 `next` 几乎每个 mbuf 都要用 —— 把它放在第一个 cache 行里，
  **遍历分段链时只需读一条 cache 行**

> **这解释了一件事**：为什么 DPDK 的 mbuf 在不同平台上的
> `sizeof(struct rte_mbuf)` 不一样。老文章里写死的 128 字节，
> 在 27.03 上已经不适用了 —— **别写死，用 `sizeof(struct rte_mbuf)`**。

### 5.2.2 第二段：rearm_data 与四个小字段

```c
union {
	uint64_t rearm_data[1];
	__extension__
	struct {
		uint16_t data_off;
		RTE_ATOMIC(uint16_t) refcnt;
		uint16_t nb_segs;
		uint16_t port;
	};
};
```

`lib/mbuf/rte_mbuf_core.h:rte_mbuf`。

这个 union 的注释写得很清楚：

> Next 8 bytes are initialised on Rx descriptor rearm, or on Rx when pulling packet from descriptor.

也就是说这 8 个字节在**两种时刻**被复用：

| 时刻 | 含义 |
| --- | --- |
| **网卡重装描述符时** | 存 `rearm_data` —— 要写回网卡的描述符内容 |
| **收包交付时** | 存 `data_off` / `refcnt` / `nb_segs` / `port` |

四个字段各自：

| 字段 | 含义 |
| --- | --- |
| `data_off` | 数据在 buffer 里的**偏移** —— 这就是「mbuf 头和数据是分开的」 |
| `refcnt` | 引用计数，支持 zero-copy 广播（同一个包发给多个队列） |
| `nb_segs` | 分段数，**只对链的第一个 mbuf 有意义** |
| `port` | 收包端口。注释里说 event eth Tx adapter 用这个字段指定出端口 |

### 5.2.3 其余字段

```c
uint64_t ol_flags;        /**< Offload features. */
```

`ol_flags` 是**卸载标志位**：这个包的校验和算没算、TSO 分段了没、
硬件加密了没。驱动和协议栈靠它协商谁负责哪一段工作。

剩下的字段（`lib/mbuf/rte_mbuf_core.h` 530 行往后）：

| 字段 | 含义 |
| --- | --- |
| Rx 字段 union | 长度、时间戳、校验和等，**只有收包方向有意义** |
| `pool` | 这个 mbuf 属于哪个 mempool |
| `next`（第二处） | 下一段（在 `RTE_IOVA_IN_MBUF=1` 时这里才是分段指针） |
| `dynfield1[9]` / `dynfield2` | **动态字段**，给软件栈按需扩展用 |
| `tx_offload` | 发送方向的卸载参数 |
| `shinfo` | 共享信息（硬件卸载结果的回填位置） |
| `priv_size` | 私有数据大小 |

## 5.3 私有数据：挂在 mbuf 后面

```c
static inline void *rte_mbuf_to_priv(struct rte_mbuf *m)
```

`lib/mbuf/rte_mbuf.h:rte_mbuf_to_priv`。实现很简单：

```c
return (void *)((char *)m + sizeof(struct rte_mbuf));
```

**私有数据紧跟在 mbuf 结构体后面** —— 这就是 `priv_size` 的意义：
建池时指定每个对象后面额外挂多少字节。

两级私有数据要分清：

| 级别 | 访问方式 | 作用域 | 锚点 |
| --- | --- | --- | --- |
| **pool 级** | `mbuf_pool_get_priv(mp)` | 整个池共享 | `lib/mbuf/rte_mbuf.h:rte_pktmbuf_pool_private`（`struct rte_pktmbuf_pool_private`） |
| **mbuf 级** | `rte_mbuf_to_priv(m)` | 单个 mbuf | `lib/mbuf/rte_mbuf.h:rte_mbuf_to_priv` |

```c
struct rte_pktmbuf_pool_private {
	uint16_t mbuf_data_room_size; /**< Size of data space in each mbuf. */
	uint16_t mbuf_priv_size;      /**< Size of private area in each mbuf. */
	uint32_t flags; /**< reserved for future use. */
};
```

`lib/mbuf/rte_mbuf.h:rte_pktmbuf_pool_private`。

> **实践**：驱动要往每个包上挂自己的上下文（比如 per-packet 的时间戳、
> 队列号），就用 mbuf 级私有数据，不要往 `ol_flags` 或 `dynfield` 里硬塞。

## 5.4 mbuf 池：三个 API 的关系

```c
rte_pktmbuf_pool_create()          lib/mbuf/rte_mbuf.h:809
  └─ rte_pktmbuf_pool_create_by_ops()   lib/mbuf/rte_mbuf.c:230
       ├─ rte_mempool_create()          ← 04 章的对象池
       └─ rte_pktmbuf_pool_init()
            └─ rte_mempool_obj_iter(mp, rte_pktmbuf_init, NULL)   rte_mbuf.c:275
```

`rte_pktmbuf_init()`（`lib/mbuf/rte_mbuf.c:rte_pktmbuf_init`）给每个对象做初始化，
其中最关键的一步是把 `buf_addr` 指向 mbuf 结构体**后面**的那块内存：

```c
priv_size = rte_pktmbuf_priv_size(mp);                       /* :88 */
mbuf_size = sizeof(struct rte_mbuf) + priv_size;             /* :89 */
buf_len = rte_pktmbuf_data_room_size(mp);                     /* :90 */
...
m->priv_size = priv_size;                                    /* :98 */
m->buf_addr = (char *)m + mbuf_size;                         /* :99 */
```

**这就是「mbuf 头和数据是一体的」的实现方式**：
`struct rte_mbuf` 后面紧跟着 `data_room`，`buf_addr` 指向它。

```
┌──────────────┬─────────────────┐
│ struct rte_mbuf │  data_room       │  ← buf_addr 指向这里
└──────────────┴─────────────────┘
```

> **为什么要这样**：一次分配同时拿到头和数据，**少一次指针跳转、少一次 cache miss**。
> 数据起始位置由 `data_off` 记录，所以头和数据的边界可以留出 headroom
> （给协议头用）和 tailroom（给协议尾用）。

### 5.4.1 两个尺寸常量

| 常量 | 值 | 在哪 | 说明 |
| --- | ---: | --- | --- |
| `RTE_MBUF_DEFAULT_DATAROOM` | 2048 | `lib/mbuf/rte_mbuf_core.h:RTE_MBUF_DEFAULT_DATAROOM` | 每个 mbuf 的数据区大小 |
| `RTE_MBUF_DEFAULT_BUF_SIZE` | 2048 + HEADROOM | `lib/mbuf/rte_mbuf_core.h:RTE_MBUF_DEFAULT_BUF_SIZE` | 数据区 + 预留的头部空间 |
| `RTE_PKTMBUF_HEADROOM` | 128 | **编译期选项** `pkt_mbuf_headroom`（`meson_options.txt:pkt_mbuf_headroom`、`config/meson.build:pkt_mbuf_headroom`） | 数据起点相对 buffer 起点的偏移 |

> **`RTE_PKTMBUF_HEADROOM` 是编译期常量，不是运行期参数**。
> 它由 meson 选项 `pkt_mbuf_headroom`（默认 128）写进生成的 `rte_config.h`。
> 想加大协议头预留空间（比如要塞很大的自定义头），要**重新编译 DPDK**。

而 `data_room_size` 现在是 `rte_pktmbuf_pool_create()` 的**入参**
（`lib/mbuf/rte_mbuf.h:rte_pktmbuf_pool_create`），建池时自己给。

## 5.5 两种「一个包有多段」

这是 mbuf 里最容易混淆的地方 —— **两个不同的机制，解决不同的问题**。

### 5.5.1 indirect mbuf：共享同一块数据

```c
static inline void rte_pktmbuf_attach(struct rte_mbuf *mi, struct rte_mbuf *m)
```

`lib/mbuf/rte_mbuf.h:rte_pktmbuf_attach`。核心动作：

```c
mi->ol_flags = m->ol_flags | RTE_MBUF_F_INDIRECT;
```

`lib/mbuf/rte_mbuf.h:rte_pktmbuf_attach`。

**场景**：一个包要转发给多个出口，但不想复制数据。

```mermaid
flowchart LR
    A["原始 mbuf<br/>buf_addr → 数据"] --> B["indirect mbuf #1<br/>buf_addr 同指数据"]
    A --> C["indirect mbuf #2<br/>buf_addr 同指数据"]
    A --> D["indirect mbuf #3<br/>buf_addr 同指数据"]
```

**特点**：
- 每个 indirect mbuf 有**自己的头**（自己的 `port`、`ol_flags`、私有数据）
- 但 `buf_addr` **指向同一块数据**
- 原始 mbuf 的 `refcnt` 决定数据什么时候真正释放

> **零拷贝广播**就是这么做的：改 `port` 就能把同一个包送到不同队列。

### 5.5.2 分段链：包本来就这么长

```c
static inline int rte_pktmbuf_chain(struct rte_mbuf *head, struct rte_mbuf *tail)
```

`lib/mbuf/rte_mbuf.h:rte_pktmbuf_chain`。

**场景**：一个包大于一个 buffer（比如 9000 字节的巨型帧，或者
TSO 之前的 jumbo），需要多个 buffer 拼起来。

**特点**：
- 每个分段是**独立的 mbuf**，各有自己的 `buf_addr`
- 用 `next` 指针串起来
- `nb_segs` 记在**链头**上

### 5.5.3 对照表

| | indirect mbuf | 分段链 |
| --- | --- | --- |
| 数据 | **共享**同一块 | **各自独立** |
| 头 | 各自独立 | 各自独立 |
| `next` 用在哪 | 不用于串数据 | **用于串分段** |
| `buf_addr` | 全部指向同一处 | 各自不同 |
| 解决什么 | **一个包发多处** | **一个包超过一个 buffer** |
| 谁计数 | `refcnt` | `nb_segs` |

> **库级没有「重组」函数**：scattered 包的重组是 **PMD 的责任**
> （比如 `i40e_recv_scattered_pkts`）。`rte_pktmbuf_chain()` 只是**挂链**，
> 它不会把两段数据复制到一起。

## 5.6 一个仍然在维护的老模块：ip_frag

很多人以为 `lib/ip_frag` 已经废弃了 —— **不是**。

```
$ grep -rn "Will be deprecated/removed in future DPDK releases" lib/ip_frag/rte_ip_frag.h
lib/ip_frag/rte_ip_frag.h:295
```

那行注释只是说**某个具体 API**（`rte_ipv6_frag_add` 一类）将来会去掉，
**模块本身在积极维护**：2024 年以来有一串安全修复
（overlapping / duplicate fragments、oversized datagram、IPv6 短包等，
commit `be972ccf05`、`87ca15b699`、`23fd984a5a`、`4a9ce38c89`）。

> IP 分片在网络设备里是真实需求（很多协议栈不处理分片）。
> 但要注意：**DPDK 的 ip_frag 是库级实现**，跟
> [数据面：DPDK · VPP](../../../dataplane/L4-testing/vpp-ip分片测试验证/index.md)
> 那条线里 VPP 的分片实现是两回事。

## 5.7 本章要点回顾

1. **`rte_mbuf_core` / `rte_mbuf_seg` 已经合并成 `struct rte_mbuf`**
   （`lib/mbuf/rte_mbuf_core.h:rte_mbuf`）
2. **`buf_iova` 与 `next` 互斥**（`#if RTE_IOVA_IN_MBUF`）：
   一个给 DMA 用，一个给分段链用，共享同一个 cache 行槽位
3. **第一段 8 字节被复用**：`rearm_data`（重装描述符时）↔
   `data_off`/`refcnt`/`nb_segs`/`port`（交付时）
4. **私有数据紧跟结构体**：`rte_mbuf_to_priv()`（`rte_mbuf.h:rte_mbuf_to_priv`）
5. **indirect ≠ 分段**：前者共享数据（零拷贝广播），后者拼接数据（大包）

## 5.8 接下来

- **06 章**：ethdev 与 PMD —— 一个包从网卡的接收描述符变成 mbuf 的完整路径，
  以 i40e 为例逐行读 `i40e_recv_pkts()`。
