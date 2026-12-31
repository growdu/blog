---
description: "发包那一侧到底发生了什么：rte_eth_tx_burst 为什么几乎什么都不做、mbuf 的所有权在应用与驱动之间怎么交接、tx_free_thresh 怎么触发回收，以及 rte_eth_tx_done 这套老 API 为什么已经不存在了。以 i40e 为例逐行读。"
---

# 发送路径：tx 队列与 mbuf 所有权

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：`rte_eth_tx_burst()` 的真实开销、mbuf 所有权三段交接、`tx_free_thresh` / `tx_rs_thresh` 的回收机制、i40e 的六条 tx 路径、两套发送 API 的取舍，以及被上游删除的老接口清单。 | 2026-12-02 |

> 06 章讲了收包那一侧：一个包怎么从网卡的描述符变成 mbuf。
> 这一章讲**发出去的那一半** —— 而且它比收包更容易出事，
> 因为收包丢包是「少了一个包」，发包丢包往往是「泄漏了一批 mbuf」。
>
> 读完之后你应该能回答：
> 1. `rte_eth_tx_burst()` 返回以后，那个 mbuf 归谁？
> 2. mbuf 是什么时候被还回 mempool 的？谁来还？
> 3. 老文章里的 `rte_eth_tx_done()` 和 `rte_eth_tx_buffer_release()`，现在还在吗？
> 4. `tx_free_thresh` 调大调小，各有什么代价？

本文所有行号基于 `/Users/growduduan/cwork/dpdk`（`27.03.0-rc0`）。

> **本文不讨论**：mbuf 的字段布局（05 章）、网卡设备模型（06 章）、
> 硬件卸载的协议细节（11 章）、vdev 软件网卡（14 章）。

## 16.1 问题边界：发送比接收难在哪

接收侧的所有权很简单：**网卡把 mbuf 交给你**，你用完还回 mempool。

发送侧要反过来：mbuf 的所有权从应用**转移**给驱动。
但「转移」不是「交出去就不管了」—— 驱动最终还是要**把 mbuf 还回 mempool**，
只是还的时间点由驱动自己决定（网卡说「我发完了」才知道）。

于是发送侧的核心问题只有一个：

> **应用交给驱动的那些 mbuf，谁负责在什么时刻还回 mempool？**

答错了有两种后果：

- **泄漏**：mbuf 再也不还 → mempool 耗尽 → `rx_nombuf` 飙升 → 收包也开始丢。
- **提前归还**：还没发完就还了 → mempool 把这块内存给了别人 →
  网卡还在 DMA 这块内存 → 数据被改写 → **线上出现被篡改的包**。

第二种更可怕，因为它不会立刻暴露。

## 16.2 `rte_eth_tx_burst()`：和收包一样，几乎什么都不做

```c
static inline uint16_t
rte_eth_tx_burst(uint16_t port_id, uint16_t queue_id,
		 struct rte_mbuf **tx_pkts, uint16_t nb_pkts)
{
	struct rte_eth_fp_ops *p;
	void *qd;

	...
	/* fetch pointer to queue data */
	p = &rte_eth_fp_ops[port_id];
	qd = p->txq.data[queue_id];
	...
	return p->tx_pkt_burst(qd, tx_pkts, nb_pkts);
}
```

`lib/ethdev/rte_ethdev.h:rte_eth_tx_burst`（函数指针调用在同函数尾部）。

**和 `rte_eth_rx_burst()` 是同一个套路**（06 章）：
一层薄薄的转发，把队列数据指针交给驱动的 `tx_pkt_burst`。
热路径上的开销基本只有一次函数指针间接调用。

它和收包唯一的结构性差别是：**发包多了一个 prepare 回调**。

```c
static inline uint16_t
rte_eth_tx_prepare(uint16_t port_id, uint16_t queue_id,
		struct rte_mbuf **tx_pkts, uint16_t nb_pkts)
{
	struct rte_eth_fp_ops *p;
	void *qd;
	...
	return p->tx_pkt_prepare(qd, tx_pkts, nb_pkts);
}
```

声明与调用点都在 `lib/ethdev/rte_ethdev.h:rte_eth_tx_prepare`。

prepare 干的是「发之前的检查和改写」：校验 mbuf 合不合法、
按 offload 标志填硬件描述符需要的字段（IP 头长、TCP 头长、MSS……）。

> **为什么需要 prepare？**
> 因为不同网卡要的描述符格式不一样，但应用层看到的 mbuf 是一样的。
> prepare 就是「把通用 mbuf 翻译成这张卡要的描述符」的地方。
> 驱动如果不支持某个能力，`tx_pkt_prepare` 会被替换成
> `rte_eth_tx_pkt_prepare_dummy`（`lib/ethdev/ethdev_driver.c:rte_eth_tx_pkt_prepare_dummy`），
> 也就是什么都不做。

## 16.3 mbuf 所有权的三段交接

### 16.3.1 第一段：应用 → 驱动

头文件把这条契约写得很死：

```c
 * The rte_eth_tx_burst() function returns the number of packets it
 * actually sent. A return value equal to *nb_pkts* means that all packets
 * have been sent, and this is likely to signify that other output packets
 * could be immediately transmitted again. Applications that implement a
 * "send as many packets to transmit as possible" policy can check this
 * specific case and keep invoking the rte_eth_tx_burst() function until
 * a value less than *nb_pkts* is returned.
 *
 * It is the responsibility of the rte_eth_tx_burst() function to
 * transparently free the memory buffers of packets previously sent.
 * This feature is driven by the *tx_free_thresh* value supplied to the
 * rte_eth_dev_configure() function at device configuration time.
 * When the number of free Tx descriptors drops below this threshold, the
 * rte_eth_tx_burst() function must [attempt to] free the *rte_mbuf* buffers
 * of those packets whose transmission was effectively completed.
```

`lib/ethdev/rte_ethdev.h:rte_eth_tx_burst`。

拆成两句人话：

1. **返回值为 0 到 nb_pkts-1，说明发送队列满了**，剩下的包没发出去。
2. **发出去的 mbuf，释放责任在驱动**（`rte_eth_tx_burst()` 自己负责），
   触发条件是「可用描述符数低于 `tx_free_thresh`」。

### 16.3.2 第二段：驱动内部保存 mbuf 指针

驱动不能只发包，还得记住「这个描述符对应哪个 mbuf」，
这样等网卡说「发完了」才知道要还哪一个。

i40e 用的是**软件环（sw_ring）**：一个与硬件描述符环一一对应的数组，
每个槽位存着那个 mbuf 的指针。

```c
struct ci_tx_entry {
	struct rte_mbuf *mbuf;
	uint16_t next_id;
	uint32_t next_tso_id;
	...
};
```

`drivers/net/intel/common/tx.h:ci_tx_entry`（完整路径用这个）；
向量路径用更精简的 `struct ci_tx_entry_vec`（`drivers/net/intel/common/tx.h:ci_tx_entry_vec`，只有一个 mbuf 指针）。

i40e 的发送队列结构也在 `drivers/net/intel/common/tx.h`，
`tx_next_dd` 记录「下一个待检查的描述符」，
`nb_tx_free` 记录「还剩多少空闲描述符」（`drivers/net/intel/common/tx.h:tx_next_dd`、`drivers/net/intel/common/tx.h:nb_tx_free`）。

### 16.3.3 第三段：驱动 → mempool

网卡在描述符上打 **DD 位**（Descriptor Done）表示「这个描述符我处理完了」。
驱动定期扫一眼这个位，如果为 1，就把对应的 mbuf 还回 mempool。

i40e 的这段代码在共享头文件里：

```c
static __rte_always_inline int
ci_tx_free_bufs_vec(struct ci_tx_queue *txq, ci_desc_done_fn desc_done, bool ctx_descs)
{
	int nb_free = 0;
	struct rte_mbuf *free[IETH_VPMD_TX_MAX_FREE_BUF];
	struct rte_mbuf *m;

	/* check DD bits on threshold descriptor */
	if (!desc_done(txq, txq->tx_next_dd))
		return 0;

	const uint32_t n = txq->tx_rs_thresh >> ctx_descs;

	/* first buffer to free from S/W ring is at index
	 * tx_next_dd - (tx_rs_thresh - 1)
	 */
	struct ci_tx_entry_vec *txep = txq->sw_ring_vec;
	txep += (txq->tx_next_dd >> ctx_descs) - (n - 1);

	/* is fast-free enabled? */
	struct rte_mempool *mp =
			likely(txq->fast_free_mp != (void *)UINTPTR_MAX) ?
			txq->fast_free_mp :
			(txq->fast_free_mp = txep[0].mbuf->pool);

	if (mp != NULL && (n & 31) == 0) {
		static_assert(sizeof(*txep) == sizeof(struct rte_mbuf *),
				"txep array is not similar to an array of rte_mbuf pointers");
		rte_mbuf_raw_free_bulk(mp, (void *)txep, n);
		goto done;
	}
	...
done:
	/* buffers were freed, update counters */
	txq->nb_tx_free = (uint16_t)(txq->nb_tx_free + txq->tx_rs_thresh);
	txq->tx_next_dd = (uint16_t)(txq->tx_next_dd + txq->tx_rs_thresh);
	if (txq->tx_next_dd >= txq->nb_tx_desc)
		txq->tx_next_dd = (uint16_t)(txq->tx_rs_thresh - 1);

	return txq->tx_rs_thresh;
}
```

`drivers/net/intel/common/tx.h:ci_tx_free_bufs_vec`（批量释放的快路径在同一函数内）。

三个设计点：

| 点 | 说明 | 为什么 |
| --- | --- | --- |
| **一次还一批** | 每次还 `tx_rs_thresh` 个，不是逐个还 | 逐个还要逐个查 DD 位，慢 |
| **批量释放** | `rte_mbuf_raw_free_bulk()` 一次还 32 个 | 免去 per-object 的 refcnt 原子操作 |
| **快速路径条件** | `(n & 31) == 0` 才走 bulk | 批量释放要求 32 对齐，非对齐走慢路径 |

> **注意 `rte_mbuf_raw_free_bulk()` 和 `rte_pktmbuf_free()` 的区别**：
> 前者绕过引用计数直接还，前提是**你确定这个 mbuf 的引用计数是 1**。
> 发送路径上的 mbuf 一定是独占的，所以能走这条路；
> 但如果你在发送前又 `rte_pktmbuf_clone()` 了一份，就不能这么干。

### 16.3.4 整个交接过程画出来

前半段：交出去。

```mermaid
flowchart TD
    A["应用持有 mbuf"] --> B["rte_eth_tx_burst(port, q, pkts, n)"]
    B --> C["tx_pkt_prepare<br/>校验 + 填描述符字段"]
    C --> D["tx_pkt_burst<br/>写硬件描述符 + 存 mbuf 指针到 sw_ring"]
    D --> E{"返回值 == n ?"}
    E -->|是| F["全部发出去<br/>所有权已转移给驱动"]
    E -->|否| G["队列满<br/>返回实际发出的个数"]
    G --> H["应用自己处理没发出去的那些包<br/>（重试或释放）"]
```

后半段：收回来。

```mermaid
flowchart TD
    A["驱动内部：可用描述符数下降"] --> B{"nb_tx_free < tx_free_thresh ?"}
    B -->|否| C["继续发"]
    B -->|是| D["扫描 DD 位"]
    D --> E["已完成的 mbuf 批量还回 mempool"]
    E --> F["nb_tx_free 回升"]
```

六个包送进去只收了四个。切换[TX 所有权](/labs/dpdk/#tx)里的重试与释放，核对还有哪些编号由应用负责。

## 16.4 `tx_free_thresh` 与 `tx_rs_thresh`

### 16.4.1 两个阈值

```c
struct rte_eth_txconf {
	uint16_t tx_rs_thresh; /**< Drives the setting of RS bit on TXDs. */
	uint16_t tx_free_thresh; /**< Start freeing Tx buffers if there are
		...
};
```

`lib/ethdev/rte_ethdev.h:rte_eth_txconf`。

| 阈值 | 管什么 | 谁在用 |
| --- | --- | --- |
| `tx_rs_thresh` | 每隔多少个描述符打一个 **RS 位**（让网卡回一个完成通知） | 驱动 |
| `tx_free_thresh` | 可用描述符少于这个数时，**开始扫描并回收**已完成的 mbuf | 驱动 |

它们的约束写在头文件里：

```
 *   - The *tx_free_thresh* value indicates the [minimum] number of network
 *     buffers that must be free in the Tx ring...
 *   - The *tx_rs_thresh* value indicates the [minimum] number of transmit
 *     descriptors...
 *   - The *tx_rs_thresh* value should be less or equal then
 *     *tx_free_thresh* value, and both of them should be less then
 *     the size of the ring...
```

`lib/ethdev/rte_ethdev.h:rte_eth_tx_queue_setup`。

i40e 在建队列时把这条约束检查了一遍：

```c
	tx_free_thresh = (uint16_t)((tx_conf->tx_free_thresh) ?
		tx_conf->tx_free_thresh : DEFAULT_TX_FREE_THRESH);
	/* force tx_rs_thresh to adapt an aggressive tx_free_thresh */
	tx_rs_thresh = (DEFAULT_TX_RS_THRESH + tx_free_thresh > nb_desc) ?
		nb_desc - tx_free_thresh : DEFAULT_TX_RS_THRESH;

	if (tx_rs_thresh + tx_free_thresh > nb_desc) {
		PMD_INIT_LOG(ERR, "tx_rs_thresh + tx_free_thresh must not "
			...
	}
	...
	if (tx_free_thresh >= (nb_desc - 3)) {
		PMD_INIT_LOG(ERR, "tx_free_thresh must be less than the ..."
	}
	if (tx_rs_thresh > tx_free_thresh) {
		PMD_INIT_LOG(ERR, "... equal to tx_free_thresh. (tx_free_thresh=%u"
	}
```

`drivers/net/intel/i40e/i40e_rxtx.c:i40e_dev_tx_queue_setup`。

> **这三条检查是驱动层的护栏**：参数写错在 `rte_eth_tx_queue_setup()`
> 阶段就会失败，而不是等到跑起来才出怪问题。

### 16.4.2 触发点在哪

```c
	/**
	 * Begin scanning the H/W ring for done descriptors when the number
	 * of available descriptors drops below tx_free_thresh. For each done
	 * descriptor, free the associated buffer.
	 */
	if (txq->nb_tx_free < txq->tx_free_thresh)
		ci_tx_free_bufs_simple(txq);

	/* Use available descriptor only */
	nb_pkts = (uint16_t)RTE_MIN(txq->nb_tx_free, nb_pkts);
	if (unlikely(!nb_pkts))
		return 0;
```

`drivers/net/intel/common/tx_scalar.h:ci_xmit_burst_simple`。

**这一行是发送侧最重要的一行**：
`nb_pkts = RTE_MIN(txq->nb_tx_free, nb_pkts)` ——
空闲描述符不够就只发这么多，**这就是 `rte_eth_tx_burst()` 返回值小于传入值的根本原因**。

## 16.5 被上游删掉的老接口

这一节是给读老文章的人准备的。

| 老接口 | 状态 | 说明 |
| --- | --- | --- |
| `rte_eth_tx_done()` | **已删除** | 全树零命中 |
| `rte_eth_tx_buffer_release()` | **已删除** | 全树零命中（注意别和 `rte_eth_tx_buffer_init()` 混起来，后者还在） |
| `rte_eth_tx_done_cleanup()` | 还在 | `lib/ethdev/rte_ethdev.h:rte_eth_tx_done_cleanup`，实现在 `lib/ethdev/rte_ethdev.c:rte_eth_tx_done_cleanup` |

`rte_eth_tx_done_cleanup()` 是 20.02 引入的（`doc/guides/rel_notes/release_20_02.rst:rte_eth_tx_done_cleanup`），
它是「显式要求驱动清理已完成发送」的入口：

```c
RTE_EXPORT_SYMBOL(rte_eth_tx_done_cleanup)
int
rte_eth_tx_done_cleanup(uint16_t port_id, uint16_t queue_id, uint32_t free_cnt)
{
	struct rte_eth_dev *dev;
	int ret;

	RTE_ETH_VALID_PORTID_OR_ERR_RET(port_id, -ENODEV);
	dev = &rte_eth_devices[port_id];
	...
	if (dev->dev_ops->tx_done_cleanup == NULL)
		return -ENOTSUP;

	/* Call driver to free pending mbufs. */
	ret = dev->dev_ops->tx_done_cleanup(dev->data->tx_queues[queue_id], free_cnt);
	...
}
```

`lib/ethdev/rte_ethdev.c:rte_eth_tx_done_cleanup`。

i40e 的实现按当前生效的发送路径分派到三个版本：

```c
int
i40e_tx_done_cleanup(void *txq, uint32_t free_cnt)
{
	struct ci_tx_queue *q = (struct ci_tx_queue *)txq;
	struct rte_eth_dev *dev = &rte_eth_devices[q->port_id];
	struct i40e_adapter *ad =
		I40E_DEV_PRIVATE_TO_ADAPTER(dev->data->dev_private);

	if (ad->tx_simple_allowed) {
		if (ad->tx_vec_allowed)
			return i40e_tx_done_cleanup_vec(q, free_cnt);
		else
			return i40e_tx_done_cleanup_simple(q, free_cnt);
	} else {
		return i40e_tx_done_cleanup_full(q, free_cnt);
	}
}
```

`drivers/net/intel/i40e/i40e_rxtx.c:i40e_tx_done_cleanup`。

三个版本分别是：

| 版本 | 做什么 |
| --- | --- |
| `_full` | 沿 sw_ring 一格格走，把 mbuf 逐个 `rte_pktmbuf_free_seg()` 掉 |
| `_simple` | 按 `tx_rs_thresh` 成批调用 `ci_tx_free_bufs_simple()` |
| `_vec` | **直接返回 `-ENOTSUP`** —— 向量路径不支持显式清理 |

> **什么时候需要显式调用它？**
> 正常情况下不需要 —— 驱动在 `tx_burst` 里会自己回收。
> 但在**队列即将关闭**、或者**应用要统计还剩多少包在飞**的时候，
> 显式调用一次能立刻把状态收干净。
> 驱动不支持时返回 `-ENOTSUP`，所以调用方必须处理这个返回值。

## 16.6 两套发送 API

除了经典的 burst API，DPDK 27.03 里还有一套**带错误回调的缓冲发送 API**。

### 16.6.1 缓冲发送

```c
struct rte_eth_dev_tx_buffer {
	buffer_tx_error_fn error_callback;
	void *error_userdata;
	uint16_t size;           /**< Size of buffer for buffered Tx */
	uint16_t length;         /**< Number of packets in the array */
	/** Pending packets to be sent on explicit flush or when full */
	struct rte_mbuf *pkts[];
};
```

`lib/ethdev/rte_ethdev.h:rte_eth_dev_tx_buffer`。

配套接口：

| 接口 | 作用 |
| --- | --- |
| `rte_eth_tx_buffer_init()` | 初始化缓冲区 |
| `rte_eth_tx_buffer_set_err_callback()` | 注册「发不出去」的回调 |
| `rte_eth_tx_buffer()` | 缓冲一个包，等满了再发 |
| `rte_eth_tx_buffer_flush()` | 立即把缓冲的包发出去 |

flush 的实现把「发不出去」这件事处理得很干净：

```c
static inline uint16_t
rte_eth_tx_buffer_flush(uint16_t port_id, uint16_t queue_id,
		struct rte_eth_dev_tx_buffer *buffer)
{
	uint16_t sent;
	uint16_t to_send = buffer->length;

	if (to_send == 0)
		return 0;

	sent = rte_eth_tx_burst(port_id, queue_id, buffer->pkts, to_send);

	buffer->length = 0;

	/* All packets sent, or to be dealt with by callback below */
	if (unlikely(sent != to_send))
		buffer->error_callback(&buffer->pkts[sent],
				       (uint16_t)(to_send - sent),
				       buffer->error_userdata);

	return sent;
}
```

`lib/ethdev/rte_ethdev.h:rte_eth_tx_buffer_flush`。

**默认的回调是把发不出去的包直接还回 mempool**
（`rte_eth_tx_buffer_drop_callback`，`lib/ethdev/rte_ethdev.c:rte_eth_tx_buffer_drop_callback`），
也可以换成只计数的版本（`lib/ethdev/rte_ethdev.c:rte_eth_tx_buffer_count_callback`）。

> **这就是「队列满了怎么办」的官方答案**：
> 要么自己重试，要么注册回调。
> 千万别默默丢掉 —— 那会泄漏 mbuf。

## 16.7 i40e 的六条发送路径

i40e 把发送实现抽成了一张**路径表**：

```c
static const struct ci_tx_path_info i40e_tx_path_infos[] = {
	[I40E_TX_DEFAULT] = {
		.pkt_burst = i40e_xmit_pkts,
		.info = "Scalar",
		.features = {
			.tx_offloads = I40E_TX_SCALAR_OFFLOADS,
		},
		.pkt_prep = i40e_prep_pkts,
	},
	[I40E_TX_SCALAR_SIMPLE] = {
		.pkt_burst = i40e_xmit_pkts_simple,
		.info = "Scalar Simple",
		...
	},
#ifdef RTE_ARCH_X86
	[I40E_TX_AVX2] = {
		.pkt_burst = i40e_xmit_pkts_vec_avx2,
		.info = "Vector AVX2",
		...
	},
#ifdef CC_AVX512_SUPPORT
	[I40E_TX_AVX512] = { ... },
#endif
#elif defined(RTE_ARCH_ARM)
	[I40E_TX_NEON] = { ... },
#elif defined(RTE_ARCH_PPC_64)
	[I40E_TX_ALTIVEC] = { ... },
#endif
};
```

`drivers/net/intel/i40e/i40e_rxtx.c:i40e_tx_path_infos`。

**路径在驱动初始化时选一次**，不是运行时切换：

```c
	ad->tx_func_type = ci_tx_path_select(&req_features, &i40e_tx_path_infos[0],
				RTE_DIM(i40e_tx_path_infos), I40E_TX_DEFAULT, false);
	...
	dev->tx_pkt_burst = mbuf_check ? i40e_xmit_pkts_check :
				 i40e_tx_path_infos[ad->tx_func_type].pkt_burst;
	dev->tx_pkt_prepare = i40e_tx_path_infos[ad->tx_func_type].pkt_prep;
```

`drivers/net/intel/i40e/i40e_rxtx.c:i40e_set_tx_function`。

> **`mbuf_check` 是第三个选项**：打开后发包前会逐个检查 mbuf
> （`drivers/net/intel/i40e/i40e_rxtx.c:i40e_xmit_pkts_check`），检查内容包括
> mbuf 结构是否合法、`data_len` 是否超出上下限、`nb_segs` 是否超过硬件上限。
> **代价是每包都要检查，热路径上很贵** —— 它是调试开关，不是性能选项。

### 16.7.1 simple 路径：不做 offload

标量 simple 路径（`drivers/net/intel/i40e/i40e_rxtx.c:i40e_xmit_pkts_simple` → `ci_xmit_burst_simple`，
`drivers/net/intel/common/tx_scalar.h:ci_xmit_burst_simple`）填描述符时非常直接：

```c
	for (i = 0; i < mainpart; i += N_PER_LOOP) {
		for (j = 0; j < N_PER_LOOP; ++j)
			write_txd(txdp + i + j, rte_mbuf_data_iova(*(pkts + i + j)),
				CI_TX_DESC_DTYPE_DATA |
				((uint64_t)(CI_TX_DESC_CMD_DEFAULT << CI_TXD_QW1_CMD_S) |
				((uint64_t)(*(pkts + i + j))->data_len << CI_TXD_QW1_TX_BUF_SZ_S));
	}
```

`drivers/net/intel/common/tx_scalar.h:ci_tx_fill_hw_ring_simple`。

**没有 TSO、没有 checksum offload** —— 一个包一个描述符，长度直接写进去。
代价是 CPU 开销大，好处是行为简单、容易验证。

> **这是 debug 模式的好搭档**：出问题时把路径切到 simple，
> offload 一律关掉，能排除掉一大类「描述符填错」的怀疑。

## 16.8 发送侧的 offload 标志

mbuf 上有一批「发送 offload 请求」位，驱动按这些位决定怎么填描述符：

```c
#define RTE_MBUF_F_TX_OUTER_UDP_CKSUM     (1ULL << 41)
#define RTE_MBUF_F_TX_UDP_SEG	(1ULL << 42)
#define RTE_MBUF_F_TX_SEC_OFFLOAD	(1ULL << 43)
#define RTE_MBUF_F_TX_MACSEC        (1ULL << 44)
...
#define RTE_MBUF_F_TX_QINQ        (1ULL << 49)
#define RTE_MBUF_F_TX_TCP_SEG       (1ULL << 50)
#define RTE_MBUF_F_TX_IEEE1588_TMST (1ULL << 51)
#define RTE_MBUF_F_TX_L4_NO_CKSUM   (0ULL << 52)
#define RTE_MBUF_F_TX_TCP_CKSUM     (1ULL << 52)
#define RTE_MBUF_F_TX_SCTP_CKSUM    (2ULL << 52)
#define RTE_MBUF_F_TX_UDP_CKSUM     (3ULL << 52)
...
#define RTE_MBUF_F_TX_IP_CKSUM      (1ULL << 54)
#define RTE_MBUF_F_TX_IPV4          (1ULL << 55)
#define RTE_MBUF_F_TX_IPV6          (1ULL << 56)
#define RTE_MBUF_F_TX_VLAN          (1ULL << 57)
```

`lib/mbuf/rte_mbuf_core.h:RTE_MBUF_F_TX_OUTER_UDP_CKSUM`。

注意几个位是**互斥编码**而不是独立开关：

| 字段 | 编码方式 |
| --- | --- |
| L4 校验和 | 两位编码：0=不算、1=TCP、2=SCTP、3=UDP |
| 外层 IP 头 | 两位编码：1=IPv4、2=IPv6 |
| 隧道类型 | 四位编码：VXLAN / GRE / IPIP / GENEVE / MPLS-in-UDP / GTP / ESP |

> **踩坑点**：L4 校验和那两位是**同一组 bit**，
> 直接 `|=` 一个 `RTE_MBUF_F_TX_UDP_CKSUM` 会把 TCP 那位也置上。
> 正确做法是先清掉这两位再置。
> 12 章讲的 `/ethdev/xstats` 里那些 checksum 相关的错误计数，
> 有一半的根因就在这里。

## 16.9 工程取舍

### 16.9.1 `tx_free_thresh` 怎么调

| 取值 | 效果 | 代价 |
| --- | --- | --- |
| 小（比如 8） | 描述符一紧张就回收 | 频繁扫 DD 位，CPU 开销大；批量小，`bulk_free` 走不上快路径 |
| 大（比如 1024） | 攒够一批再回收 | 描述符被占住不发，**突发流量下更容易队列满** |
| 0 | 每次都扫（`DEFAULT_TX_FREE_THRESH` 兜底） | 最保守也最慢 |

> **经验值**：`tx_free_thresh` 取描述符环大小的一个**小比例**（10% 左右），
> 并且和 `tx_rs_thresh` 保持 `tx_rs_thresh ≤ tx_free_thresh`（驱动的硬检查）。
> 想要稳，就让 `tx_free_thresh` 略大于 `tx_rs_thresh` 的整数倍，
> 保证批量释放永远走 32 对齐的快路径。

### 16.9.2 两套发送 API 怎么选

| | burst API | tx buffer API |
| --- | --- | --- |
| 调用频次 | 每个包一次 | 攒一批一次 |
| 发不出去的包 | **调用方自己处理** | 错误回调自动处理 |
| 适合 | 高吞吐转发 | 少量包、要求不丢、或者需要统计丢弃 |
| 代价 | 要自己写重试/释放逻辑 | 多一层缓冲，延迟略高 |

> **推荐**：吞吐路径用 burst API，但要**严格处理返回值**；
> 「不能丢」的路径用 tx buffer API，把错误回调注册成「计数 + 释放」。
> 两条路都别忽略返回值。

### 16.9.3 要不要开 `mbuf_check`

它是**排障开关**，不是性能开关。
线上开着它等于每包做一遍检查；定位到问题之后再关掉。

## 16.10 踩坑与校验

### 坑 1：忽略了 `rte_eth_tx_burst()` 的返回值

返回值是「**实际发出去的个数**」，不是「成功」。
没发出去的那 `nb_pkts - sent` 个包，**所有权还在你手上**，
必须自己释放或重试。**校验办法**：统计返回值小于传入值的次数，
如果持续不为 0，说明队列长期是满的。

### 坑 2：以为驱动会还所有 mbuf

驱动只在**描述符环转回来**时才还。也就是说：
发送队列里有 N 个描述符被占着，就有 N 个 mbuf 在飞。
**校验办法**：`mempool` 的空闲对象数（12 章：`/mempool/info <池名>`，
注册在 `lib/mempool/rte_mempool.c:RTE_INIT`）与池子总大小对一下，
差值就是在飞的 mbuf 数。

### 坑 3：还在用 `rte_eth_tx_done()` / `rte_eth_tx_buffer_release()`

这两个函数在 27.03 里**不存在**（全树零命中）。
要显式清理就用 `rte_eth_tx_done_cleanup()`，并检查它的返回值
（驱动不支持时是 `-ENOTSUP`）。

### 坑 4：发送前动了 mbuf 的内容

```c
 * @note This function must not modify mbufs (including packets data)
 * unless the refcnt is 1.
 * An exception is the bonding PMD, which does not have "Tx prepare" support,
 * in this case, mbufs may be modified.
```

`lib/ethdev/rte_ethdev.h:rte_eth_tx_prepare`。

驱动在 `tx_burst` 里可能**异步**读 mbuf 的内容（写描述符、
DMA 之前的准备阶段）。你如果在这之后改数据，线上出去的就是改过的包。
**校验办法**：怀疑数据被改时，先关掉 offload、把路径切到 simple 复现。

### 坑 5：offload 位互相覆盖

见 16.8。**校验办法**：`/ethdev/xstats` 里 checksum 类的错误计数不为 0 时，
先查 mbuf 上的 offload 位是不是被错误地叠加了。

### 坑 6：多进程下的 tx 队列归属

secondary 进程**不能**往 primary 创建的 tx 队列发包 ——
队列的描述符环是 primary 的。**校验办法**：
`rte_eth_dev_configure()` 之前查 `rte_eth_process_type()`，
需要发包就在自己进程里建队列。

## 16.11 接下来

这一站到此结束。回头看整条线：

- **01–02** 环境与内存
- **03–04** 运行时地基
- **05–06** 报文的生命周期
- **07–09** 三种编程模型
- **10–11** 平台与卸载
- **12–13** 观测与定位
- **14–16** 把它跑起来

> **最后一条建议**：现在你应该能指着 DPDK 27.03 的源码，
> 说清一次收包和一次发包各自的完整路径了。
> 接下来最值钱的事不是继续读，而是**拿一段真实业务代码回来对照着看** ——
> 哪一行落在哪一层，哪里是热路径，哪里是可以在真机上测的。
