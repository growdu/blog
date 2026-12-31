---
description: "SPDK 27.01 里的 ring 和 mempool 已经不是 SPDK 自己的数据结构了：它们住在 env 抽象层底下，底下就是 DPDK 的 rte_ring 和 rte_mempool。SPDK 自己写的那部分缓冲区管理是 iobuf。行号基于 27.01.0-pre。"
---

# 无锁底座：ring 与 mempool 住在哪

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：ring/mempool 迁到 env 层之后的样子、SPDK_RING_TYPE 三种模式的 flag 映射、mempool 的 cache_size 钳位、iobuf 这套 SPDK 自己写的两级缓冲池、以及「谁拥有内存」这条性能主线。 | 2026-12-07 |

> 上一篇（[线程与事件循环](./03-线程与事件循环.md)）讲的是「谁在跑这个回调」。
> 这一篇讲**回调里用的那些数据结构**——
> 队列从哪来、内存从哪来、还到哪去。
>
> 读完之后你应该能回答：
> 1. **`spdk_ring` 到底是 SPDK 的还是 DPDK 的？**
> 2. 三种 `SPDK_RING_TYPE` 分别对应什么并发场景？
> 3. mempool 的 `cache_size` 是怎么被钳住的，为什么？
> 4. SPDK 自己真正写的那个缓冲池是哪个，怎么工作？

本文所有行号基于 `/work/ai/cwork/spdk`（`VERSION` = `27.01.0-pre`，
commit `5e718baec`）。

## 4.1 先说一件让老文章读者吃惊的事

**这棵树里没有 `include/spdk/ring.h`，也没有 `lib/spdk_ring/`。**

```
$ find . -name 'ring*.c' -o -name 'ring*.h' | grep -v dpdk/
（零命中）
```

同理也没有 `include/spdk/mempool.h`、没有 `lib/spdk_mempool/`。

**SPDK 的 ring 和 mempool 已经被 DPDK 的 `rte_ring` / `rte_mempool` 取代**，
SPDK 只保留了一层薄薄的包装。

这层包装在 `env` 抽象层里：

| | 声明 | 实现 |
| --- | --- | --- |
| ring | `include/spdk/env.h:spdk_ring` | `lib/env_dpdk/env.c:spdk_ring_create` |
| mempool | `include/spdk/env.h:spdk_mempool` | `lib/env_dpdk/env.c:spdk_mempool_create_ctor` |

`include/spdk/env.h:spdk_ring` 只有一句：

```c
// include/spdk/env.h:686-686
struct spdk_ring;
```

**一个不透明的前向声明** —— 你连 `struct spdk_ring` 长什么样都看不到。

这跟 01、02 章讲的 `env` 抽象层是同一件事：
**底下换成 DPDK EAL 之后，上层的接口一行没改。**
ring 和 mempool 只是这个换法的又两个例子。

> **所以 DPDK 合集和 SPDK 合集在这里是连着的**：
> SPDK 的 ring 就是 DPDK 的 ring，
> SPDK 的 mempool 就是 DPDK 的 mempool。
> 想知道 ring 的头尾指针怎么推进、内存序怎么用，
> 去 [DPDK 合集](../../../dpdk/L2-runtime/learning-path/04-mempool与无锁队列.md) 那一篇。

## 4.2 ring：三种模式，三组 flag

### 4.2.1 类型

`include/spdk/env.h:spdk_ring_type`：

```c
// include/spdk/env.h:688-692
enum spdk_ring_type {
	SPDK_RING_TYPE_SP_SC,		/* Single-producer, single-consumer */
	SPDK_RING_TYPE_MP_SC,		/* Multi-producer, single-consumer */
	SPDK_RING_TYPE_MP_MC,		/* Multi-producer, multi-consumer */
};
```

**只有三种，没有 MP_SC 之外的单生产者多消费者组合。**
这是有意为之 —— 大多数场景要么单对单，要么多对一。

### 4.2.2 类型怎么变成 DPDK flag

`lib/env_dpdk/env.c:spdk_ring_create`：

```c
// lib/env_dpdk/env.c:391-416（节选）
struct spdk_ring *
spdk_ring_create(enum spdk_ring_type type, size_t count, int numa_id)
{
	char ring_name[64];
	static uint32_t ring_num = 0;
	unsigned flags = RING_F_EXACT_SZ;
	struct rte_ring *ring;

	switch (type) {
	case SPDK_RING_TYPE_SP_SC:
		flags |= RING_F_SP_ENQ | RING_F_SC_DEQ;
		break;
	case SPDK_RING_TYPE_MP_SC:
		flags |= RING_F_SC_DEQ;
		break;
	case SPDK_RING_TYPE_MP_MC:
		flags |= 0;
		break;
	default:
		return NULL;
	}
	...
	ring = rte_ring_create(ring_name, count, numa_id, flags);
```

三个要点：

1. **`RING_F_EXACT_SZ`** —— 队列长度就是你要的 `count`，
   **不向上取整到 2 的幂**。（DPDK 的 ring 要求 2 的幂才能用 mask 取模，
   这里开了 `EXACT_SZ` 就走另一条路。）
2. **单生产者 / 单消费者 = 免原子操作**。
   `RING_F_SP_ENQ` 让入队端不用 CAS，`RING_F_SC_DEQ` 让出队端不用 CAS。
   **这是 SPDK 里最重要的性能开关之一** ——
   能确定只有一个人写的队列，就别用原子指令。
3. **名字带 pid**：`ring_<counter>_<pid>`，
   方便在 DPDK 的内存统计里认出来。

### 4.2.3 enqueue / dequeue 也是批量的

```c
// lib/env_dpdk/env.c:435-447
size_t
spdk_ring_enqueue(struct spdk_ring *ring, void **objs, size_t count,
		  size_t *free_space)
{
	return rte_ring_enqueue_bulk((struct rte_ring *)ring, objs, count,
				     (unsigned int *)free_space);
}

size_t
spdk_ring_dequeue(struct spdk_ring *ring, void **objs, size_t count)
{
	return rte_ring_dequeue_burst((struct rte_ring *)ring, objs, count, NULL);
}
```

（`lib/env_dpdk/env.c:spdk_ring_enqueue` / `lib/env_dpdk/env.c:spdk_ring_dequeue`）

**注意是 `enqueue_bulk` / `dequeue_burst`**，不是一次一个。
这一点在 03 章已经出现过两次：消息队列一次取 8 条（`lib/thread/thread.c:SPDK_MSG_BATCH_SIZE`），
iobuf 一次取 32 个（`lib/thread/iobuf.c:IOBUF_BATCH_SIZE`）。

### 4.2.4 SPDK 里的 ring 都用哪种模式

| 用途 | 位置 | 模式 |
| --- | --- | --- |
| reactor 事件队列 | `lib/event/reactor.c:reactor_construct` | `MP_SC` |
| 线程消息队列 | `lib/thread/thread.c:spdk_thread_create` | `MP_SC` |
| iobuf 中心池 | `lib/thread/iobuf.c:iobuf_node_initialize` | `MP_MC` |

**为什么事件队列和消息队列都是 `MP_SC`**：
生产者是「从别的核投过来的」，可以是很多人；消费者只有 reactor 自己。
**只有消费者单线程，出队端就能免掉原子操作。**

**为什么 iobuf 池是 `MP_MC`**：所有核都可能往里放、也从里面取。

> **一个容易踩的坑**：如果你自己写模块，
> 记得 `SPDK_RING_TYPE_MP_SC` 意思是「**消费**只在一个线程」，
> 不是「生产只在一个线程」。
> 单消费者才是省原子操作的那一半。

## 4.3 mempool：SPDK 的接口，DPDK 的实现

### 4.3.1 API 面

`include/spdk/env.h:spdk_mempool`，主要几个：

| 函数 | 说明 |
| --- | --- |
| `spdk_mempool_create(name, count, ele_size, cache_size, numa_id)` | 建池 |
| `spdk_mempool_create_ctor(...)` | 带对象初始化回调的版本 |
| `spdk_mempool_get(mp)` | 取一个，**空则返回 NULL** |
| `spdk_mempool_get_bulk(mp, arr, count)` | 批量取 |
| `spdk_mempool_put(mp, ele)` | 还一个 |
| `spdk_mempool_put_bulk(...)` | 批量还 |
| `spdk_mempool_count(pool)` | **注意：这是「可用数」不是「总数」** |
| `spdk_mempool_lookup(name)` | 按名字查 |

`SPDK_MEMPOOL_DEFAULT_CACHE_SIZE`等于 `SIZE_MAX`，
意思是「你不用管，我自己算」。

### 4.3.2 cache_size 被钳住了

`lib/env_dpdk/env.c:spdk_mempool_create_ctor`：

```c
// lib/env_dpdk/env.c:193-200
	tmp = (count / 2) / rte_lcore_count();
	if (cache_size > tmp) {
		cache_size = tmp;
	}

	if (cache_size > RTE_MEMPOOL_CACHE_MAX_SIZE) {
		cache_size = RTE_MEMPOOL_CACHE_MAX_SIZE;
	}
```

**规则是「per-core 缓存加起来不能超过池子的一半」。**

为什么？因为 per-core cache 里的对象是**被某个核独占**的 ——
在缓存里的那一刻，其它核拿不到它。如果缓存太大，池子会「看起来满了」
但其实有一半躺在各核的私藏里，别的核要等缓存被换出去才能用。

> **这条规则的实践意义**：
> 你在日志里看到 mempool 报 `count == 0`（取不到对象），
> 但池子明明建得很大 —— **先去查是不是被 per-core cache 吃掉了**。

### 4.3.3 SPDK 里的两个 mempool

| 用途 | 建池位置 | 对象类型 |
| --- | --- | --- |
| 事件对象池 | `lib/event/reactor.c:spdk_reactors_init` | `struct spdk_event` |
| 消息对象池 | `lib/thread/thread.c:_thread_lib_init` | `struct spdk_msg` |

事件池的建法：

```c
// lib/event/reactor.c:285-289
	g_spdk_event_mempool = spdk_mempool_create(mempool_name,
			       EVENT_MSG_MEMPOOL_SIZE,
			       sizeof(struct spdk_event),
			       SPDK_MEMPOOL_DEFAULT_CACHE_SIZE,
			       SPDK_ENV_NUMA_ID_ANY);
```

对象本身（`include/spdk_internal/event.h:spdk_event`）：

```c
// include/spdk_internal/event.h:20-25
struct spdk_event {
	uint32_t lcore;
	spdk_event_fn fn;
	void *arg1;
	void *arg2;
};
```

**很小** —— 四个字段。事件对象是**一次性**的：
`spdk_event_call()` 塞进 ring，跑完立刻 `spdk_mempool_put_bulk()` 还回去
（`lib/event/reactor.c:event_queue_run_batch`）。

### 4.3.4 消息对象：本地缓存 + 中心池

消息比事件多一层优化。`spdk_thread_send_msg()`（`lib/thread/thread.c:spdk_thread_send_msg`）
优先从**发送方线程自己的** `msg_cache` 里拿：

```c
// lib/thread/thread.c:1432-1446（节选）
	if (local_thread != NULL) {
		if (local_thread->msg_cache_count > 0) {
			msg = SLIST_FIRST(&local_thread->msg_cache);
			SLIST_REMOVE_HEAD(&local_thread->msg_cache, link);
			local_thread->msg_cache_count--;
		}
	}
	if (msg == NULL) {
		msg = spdk_mempool_get(g_spdk_msg_mempool);
		...
	}
```

而 `spdk_thread_create()` 时会**预填** 1024 个
（`SPDK_MSG_MEMPOOL_CACHE_SIZE`，`include/spdk/thread.h:SPDK_MSG_MEMPOOL_CACHE_SIZE`）：

```c
// lib/thread/thread.c:572-572
	rc = spdk_mempool_get_bulk(g_spdk_msg_mempool, (void **)msgs, SPDK_MSG_MEMPOOL_CACHE_SIZE);
```

**效果是：稳态下 `spdk_thread_send_msg()` 完全不碰 mempool。**
一条消息从「别的线程发给我」到「我跑它」，中间没有一次全局池操作。

> **这条模式在后面还会出现**：NVMe 的 completion、nvmf 的 request，
> 都是「本地缓存 + 中心池」的两级结构。
> **看到 `spdk_mempool_get_bulk` 预填 + 本地 SLIST 缓存，就知道是同一个套路。**

## 4.4 SPDK 自己写的那个缓冲池：iobuf

前面两节讲的都是「SPDK 借了 DPDK 的东西」。
这一节讲 **SPDK 自己真正写的那块**。

**iobuf 是 SPDK 的缓冲区管理器**，在 `lib/thread/iobuf.c`（935 行），
声明在 `include/spdk/thread.h:spdk_iobuf_initialize` 那一段。

### 4.4.1 为什么需要它

mempool 解决的是「**固定大小**对象的分配」。
但存储数据的大小是不固定的 —— 一个 4KB 读、一个 1MB 读、
一个 scatter-gather 读，都不一样。

iobuf 的办法：**定两个档位**。

| | 小池 | 大池 |
| --- | --- | --- |
| 块大小 | 8 KB | 132 KB |
| 块数 | 8192 | 1024 |
| 常量 | `IOBUF_DEFAULT_SMALL_BUFSIZE`（`lib/thread/iobuf.c:IOBUF_DEFAULT_SMALL_BUFSIZE`） | `IOBUF_DEFAULT_LARGE_BUFSIZE` |

（默认值在 `lib/thread/iobuf.c:g_iobuf`）

**大池是 132 KB 不是 128 KB** —— 因为 NVMe 的一次最大传输是
128 KB + 4 KB 的 PRP 描述空间。

### 4.4.2 两级结构：中心池 + 每通道缓存

```
        每个 NUMA 节点一个 node
        ┌────────────────────────────────────┐
        │  small_pool  (MP_MC ring, 8192 个) │  ← 中心池
        │  large_pool  (MP_MC ring, 1024 个) │
        └────────────────────────────────────┘
              ▲                    ▲
              │ 批量取 32 个        │ 批量还 32 个
              │                    │
   ┌──────────┴──────────┐  ┌──────┴──────────────┐
   │ channel A 的缓存    │  │ channel B 的缓存     │  ← 每线程每通道
   │ (STAILQ，先进先出) │  │ (STAILQ)             │
   └─────────────────────┘  └─────────────────────┘
```

中心池是 `iobuf_node_initialize()`（`lib/thread/iobuf.c:iobuf_node_initialize`）建的：

```c
// lib/thread/iobuf.c:128-137（节选）
	node->small_pool = spdk_ring_create(SPDK_RING_TYPE_MP_MC, opts->small_pool_count,
					    numa_id);
	...
	node->small_pool_base = spdk_malloc(opts->small_bufsize * opts->small_pool_count,
					    IOBUF_ALIGNMENT, NULL, numa_id, SPDK_MALLOC_DMA);
```

注意 **`SPDK_MALLOC_DMA`** —— 这些缓冲区是**要交给设备做 DMA 的**，
所以必须分配成 DMA 可用的内存（4KB 对齐，`IOBUF_ALIGNMENT`）。

### 4.4.3 取：`spdk_iobuf_get()`

`lib/thread/iobuf.c:spdk_iobuf_get`：

```c
// lib/thread/iobuf.c:727-780（节选）
void *
spdk_iobuf_get(struct spdk_iobuf_channel *ch, uint64_t len,
	       struct spdk_iobuf_entry *entry, spdk_iobuf_get_cb cb_fn)
{
	struct spdk_iobuf_node_cache *cache;
	struct spdk_iobuf_pool_cache *pool;
	void *buf;

	cache = &ch->cache[0];

	assert(spdk_io_channel_get_thread(ch->parent) == spdk_get_thread());
	if (len <= cache->small.bufsize) {
		pool = &cache->small;
	} else {
		assert(len <= cache->large.bufsize);
		pool = &cache->large;
	}

	buf = (void *)STAILQ_FIRST(&pool->cache);
	if (buf) {
		STAILQ_REMOVE_HEAD(&pool->cache, stailq);
		...
		pool->stats.cache++;
	} else {
		struct spdk_iobuf_buffer *bufs[IOBUF_BATCH_SIZE];
		size_t sz, i;

		/* If we're going to dequeue, we may as well dequeue a batch. */
		sz = spdk_ring_dequeue(pool->pool, (void **)bufs, spdk_min(IOBUF_BATCH_SIZE,
				       spdk_max(pool->cache_size, 1)));
		if (sz == 0) {
			/* 取不到 → 挂到等待队列上，等别人还回来再回调 */
			if (entry) {
				STAILQ_INSERT_TAIL(pool->queue, entry, stailq);
				entry->module = ch->module;
				entry->cb_fn = cb_fn;
				pool->stats.retry++;
			}
			return NULL;
		}

		pool->stats.main++;
		for (i = 0; i < (sz - 1); i++) {
			STAILQ_INSERT_HEAD(&pool->cache, bufs[i], stailq);
			pool->cache_count++;
		}

		/* The last one is the one we'll return */
		buf = bufs[i];
	}

	return (char *)buf;
}
```

四个要点：

1. **先查本地缓存**（`STAILQ_FIRST(&pool->cache)`）—— 命中就是纯指针操作，
   无锁无原子。
2. **缓存空了批量取 32 个**（`IOBUF_BATCH_SIZE`，`lib/thread/iobuf.c:IOBUF_BATCH_SIZE`），
   留 31 个进缓存，返 1 个。
3. **取不到不阻塞、不失败，而是排队等回调**：
   `entry` 挂到 `pool->queue` 上，别人还缓冲区时调 `entry->cb_fn` 通知你。
   **这是异步接口的核心。**
4. **`assert(spdk_io_channel_get_thread(ch->parent) == spdk_get_thread())`**
   —— 必须在 channel 所属的线程上用。这是 03 章 io_channel 那个设计的兑现：
   **每个线程有自己的缓存，天然无竞争。**

### 4.4.4 还：`spdk_iobuf_put()`

`lib/thread/iobuf.c:spdk_iobuf_put`。对称的逻辑，但**多了一步：攒够一批再还**。

```c
// lib/thread/iobuf.c:818-834（节选）
		/* The cache size may exceed the configured amount. We always dequeue from the
		 * central pool in batches of known size, so wait until at least a batch
		 * has been returned to actually return the buffers to the central pool. */
		sz = spdk_min(IOBUF_BATCH_SIZE, pool->cache_size);
		if (pool->cache_count >= pool->cache_size + sz) {
			struct spdk_iobuf_buffer *bufs[IOBUF_BATCH_SIZE];
			...
			spdk_ring_enqueue(pool->pool, (void **)bufs, sz, NULL);
		}
```

**为什么要这么绕**：中心池的 ring 操作是跨核的（MP_MC），
一次操作的成本比本地 STAILQ 高得多。
攒够一批再一次性还，**把跨核操作摊薄了**。

### 4.4.5 统计：三个计数器

`struct spdk_iobuf_pool_stats`（`include/spdk/thread.h:spdk_iobuf_pool_stats`）：

| 计数器 | 含义 | 读它能看出什么 |
| --- | --- | --- |
| `cache` | 从本地缓存拿到的次数 | 高 = 本地缓存够用 |
| `main` | 从中心池拿的次数 | 高 = 本地缓存不够，批量补充频繁 |
| `retry` | **取不到、排进等待队列的次数** | **高 = 缓冲区不够用了** |

`retry` 是最有用的那个：**它不为 0 就说明池子偏小或者有内存泄漏。**

`spdk_iobuf_get_stats()`（`lib/thread/iobuf.c:spdk_iobuf_get_stats`）把这套统计报出来，
通过 RPC 可以查（见第 11 章）。

## 4.5 内存这件事，SPDK 分了三层

把上面这些拼起来，SPK 的内存模型是三层：

| 层 | 谁负责 | 干什么 |
| --- | --- | --- |
| **env 层** | `lib/env_dpdk/` | 巨页、DMA 映射、物理地址翻译 |
| **mempool** | DPDK `rte_mempool` | **固定大小**对象的批量分配 |
| **iobuf** | SPDK 自己 | **变长**数据缓冲区，两级池 + 异步等待 |

env 层那一层值得单独看一眼：

| API | 位置 | 干什么 |
| --- | --- | --- |
| `spdk_dma_malloc(size, align, unused)` | `include/spdk/env.h:spdk_dma_malloc` / `lib/env_dpdk/env.c:spdk_dma_malloc` | 分配 **DMA 可用**内存 |
| `spdk_memzone_reserve(name, len, numa_id, flags)` | `include/spdk/env.h:spdk_memzone_reserve` | 命名内存区 |
| `spdk_mem_register(vaddr, len)` | `include/spdk/env.h:spdk_mem_register` | **注册**给设备做 DMA |
| `spdk_vtophys(buf, size)` | `include/spdk/env.h:spdk_vtophys` | **虚地址 → 物理地址** |

`spdk_vtophys()` 的实现在 `lib/env_dpdk/memory.c:spdk_vtophys`，
最后一步是**把页内偏移加回去**：

```c
// lib/env_dpdk/memory.c:1936-1942（节选）
	paddr = spdk_mem_map_translate(g_vtophys_map, vaddr, size);
	mask = (paddr & VTOPHYS_4KB) ? MASK_4KB : MASK_2MB;
	return VTOPHYS_ADDR(paddr) + (vaddr & mask);
```

> **注意**：老文章里常见的 `spdk_env_get_iova()`、`spdk_env_dma_map()`
> **在 27.01 里都不存在**。
> 取而代之的是 `spdk_vtophys()` 和 `spdk_mem_map_translate()`。

## 4.6 一条主线：谁拥有内存

把 04 章的东西串起来，SPDK 的性能有一条贯穿的主线：

> **数据应该待在「干活的那个核」的内存上。**

三个层次：

| 层次 | 手段 | 在哪 |
| --- | --- | --- |
| **NUMA 节点** | `spdk_malloc(..., numa_id, SPDK_MALLOC_DMA)` | `lib/env_dpdk/env.c:spdk_malloc` |
| **每个核** | mempool 的 per-core cache | `lib/env_dpdk/env.c:spdk_mempool_create_ctor` |
| **每个线程** | iobuf 的 per-channel 缓存 | `lib/thread/iobuf.c:spdk_iobuf_get` |

**每一层都在做同一件事：让数据尽量待在离使用者最近的地方。**

这也解释了 02 章结尾那句话：
「SPDK 里几乎所有性能问题最后都落在两个地方 ——
**内存没分配在干活的那个核上**，或者**队列深度不够把硬件喂不饱**。」

## 4.7 本章要点回顾

1. **27.01 里没有 `spdk_ring` / `spdk_mempool` 这两个文件**——
   ring 声明在 `include/spdk/env.h:spdk_ring`，实现是 `lib/env_dpdk/env.c:spdk_ring_create`
   那一串 DPDK 包装
2. **只有三种 ring 模式**，单消费者那一侧才能免原子操作；
   SPDK 的事件队列和消息队列都是 `MP_SC`
3. **enqueue/dequeue 都是批量的**（bulk / burst）
4. **mempool 的 `cache_size` 被钳到「池子的一半 ÷ 核数」**
5. **消息对象有本地缓存**，稳态下完全不碰 mempool
6. **iobuf 是 SPDK 自己写的**：小池 8KB × 8192，大池 132KB × 1024，
   每 NUMA 节点一份中心池，每线程一份缓存
7. **`retry` 计数器不为 0 就是缓冲区不够用**
8. **三层内存模型**：env（NUMA）→ mempool（每核）→ iobuf（每线程）

## 4.8 接下来

- **05 章**：[NVMe 控制器与队列对](../../L3-nvme/learning-path/05-NVMe控制器与队列对.md) ——
  第三章的调度机制和第四章的队列，在存储协议栈上怎么落地。
- **06 章**：[一次 NVMe 读请求的完整路径](../../L3-nvme/learning-path/06-一次NVMe读请求的完整路径.md) ——
  从 doorbell 写到 CQ 回收，一条链路走到底。
