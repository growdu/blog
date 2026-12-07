---
description: "SPDK 27.01 的 NVMe 驱动怎么组织的：一个控制器、admin 队列对和若干 IO 队列对、doorbell 在哪、poll group 是什么、以及和 2023 年前那套 API 名字上的差别。行号基于 27.01.0-pre。"
---

# 05 NVMe 控制器与队列对

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：控制器对象与状态机、qpair 抽象（admin 与 IO 合并）、doorbell 地址怎么算、tracker 与 PRP/SGL 的关系、poll group 是什么、以及 27.01 里改名的那几个老 API。 | 2026-12-07 |

> 这是「SPDK 源码内核」赛道 L3 阶段的起步文。
>
> 上一篇（[无锁底座](../../L2-runtime/learning-path/04-ring与mempool.md)）讲的是队列和内存从哪来。
> 这一篇讲**协议栈这一层**：一个 NVMe 控制器在 SPDK 里长什么样，
> 队列对（qpair）是什么，doorbell 在哪。
>
> 读完之后你应该能回答：
> 1. `spdk_nvme_ctrlr` 和 `spdk_nvme_qpair` 是什么关系？
> 2. **admin 队列和 IO 队列在 27.01 里是同一个结构体吗？**
> 3. doorbell 地址是怎么算出来的？为什么 SQ 是偶数、CQ 是奇数？
> 4. poll group 是干什么的？
> 5. **`spdk_nvme_request` 和 `spdk_nvme_sq` 这两个名字去哪了？**

本文所有行号基于 `/work/ai/cwork/spdk`（`VERSION` = `27.01.0-pre`，
commit `5e718baec`）。

## 5.1 先看一遍名字的变化

27.01 对 NVMe 这一层的 API 做了一次**相当彻底的重命名**。
网上（和本站在 2024 年前后写的文章）引的还是老名字：

| 老名字（≤ 2023） | 27.01 里是什么 | 在哪 |
| --- | --- | --- |
| `spdk_nvme_request` | **`struct nvme_request`** | `lib/nvme/nvme_internal.h:314` |
| `spdk_nvme_sq` / `spdk_nvme_admin_sq` | **`struct spdk_nvme_qpair`**（两者合一） | `lib/nvme/nvme_internal.h:500` |
| `spdk_nvme_poll_tracker` | **没了** —— 换成 poll group 模型 | `lib/nvme/nvme_poll_group.c` |
| `spdk_nvme_ctrlr_process_io` | **没了** | — |
| `spdk_nvme_ctrlr_process_admin` | **`spdk_nvme_ctrlr_process_admin_completions`** | `lib/nvme/nvme_ctrlr.c:5222` |

**`struct nvme_request` 去掉了 `spdk_` 前缀**，这意味着它变成了**内部结构体**
—— 不再是公开 API。老代码里 `struct spdk_nvme_request *req;` 全部要改。

**admin 队列和 IO 队列合并成一个 `spdk_nvme_qpair`** 是这一版最大的结构变化 ——
以前 admin 队列是个独立的 `spdk_nvme_admin_sq`，字段都不一样
（`admin_sqid`、`sqid` 挂在 request 上）。现在：

> **队列的身份不再挂在 request 上，而是挂在 qpair 上。**
> `struct nvme_request` 里只有一个 `struct spdk_nvme_qpair *qpair` 指针
> （`lib/nvme/nvme_internal.h:356`）。

## 5.2 控制器：`struct spdk_nvme_ctrlr`

`lib/nvme/nvme_internal.h:1111`。这个结构体很大（几百行），
但真正要记的是**冷热分区**。

### 5.2.1 热数据（IO 路径上要碰的）

| 字段 | 行号 | 说明 |
| --- | ---: | --- |
| `uint64_t flags` | `:1114` | 控制器特性标志 |
| `int state` | `:1116` | 状态机当前状态 |
| `uint32_t ioccsz_bytes` | `:1119` | I/O 队列条目大小 |
| `uint32_t page_size` | `:1122` | PRP 页大小 |
| `uint16_t max_sges` | `:1127` | 最大 SGL 段数 |
| `bool is_resetting` / `is_failed` | `:1129-1130` | 复位 / 失败标志 |

源码里有一段注释明确标出了这个分界：

```c
// lib/nvme/nvme_internal.h:1111-1116
struct spdk_nvme_ctrlr {
	/* Hot data (accessed in I/O path) starts here. */
	/** Controller support flags */
	uint64_t			flags;

	int				state;
```

（`lib/nvme/nvme_internal.h:1111-1116`）

### 5.2.2 冷数据（初始化时用一次）

| 字段 | 行号 | 说明 |
| --- | ---: | --- |
| `RB_HEAD(nvme_ns_tree, spdk_nvme_ns) ns` | `:1155` | 命名空间树 |
| `uint16_t cntlid` | `:1157` | 控制器 ID |
| `struct spdk_nvme_transport_id trid` | `:1161` | 传输层身份（PCIe / TCP / RDMA） |
| `union spdk_nvme_cap_register cap` | `:1169` | **CAP 寄存器** |
| `union spdk_nvme_vs_register vs` | `:1170` | **VS 寄存器**（版本号） |
| `uint32_t min_page_size` | `:1189` | CAP 里的 MPSMIN 换算出来的 |
| `pthread_mutex_t ctrlr_lock` | `:1199` | 控制器级锁 |
| `struct spdk_nvme_qpair *adminq` | **`:1201`** | **admin 队列对（唯一一个）** |
| `uint32_t *shadow_doorbell` | `:1214` | **doorbell 影子副本** |
| `uint32_t *eventidx` | `:1216` | event index 寄存器 |
| `struct spdk_nvme_ctrlr_data cdata` | `:1219` | IDENTIFY CONTROLLER 数据 |
| `struct spdk_bit_array *free_io_qids` | `:1224` | 空闲的 IO QID 位图 |
| `TAILQ_HEAD(, spdk_nvme_qpair) active_io_qpairs` | `:1225` | 活着的 IO 队列对 |

**`adminq` 只有一个**（`:1201`）—— 这跟老结构里 admin 队列独立存在是对应的，
只是现在统一成了同一个类型。

### 5.2.3 PCIe 扩展

`struct nvme_pcie_ctrlr`（`lib/nvme/nvme_pcie_internal.h:28`）
是 PCIe 传输对控制器的扩展：

| 字段 | 行号 | 说明 |
| --- | ---: | --- |
| `volatile struct spdk_nvme_registers *regs` | `:32` | **MMIO 寄存器基址** |
| `uint64_t regs_size` | `:35` | 映射长度 |
| `uint32_t doorbell_stride_u32` | `:69` | **doorbell 步长** |
| `struct spdk_pci_device *devhandle` | `:72` | PCI 设备句柄 |
| `volatile uint32_t *doorbell_base` | `:77` | **doorbell 区基址** |

## 5.3 队列对：`struct spdk_nvme_qpair`

`lib/nvme/nvme_internal.h:500`。这是 27.01 的核心抽象 ——
**admin 队列和 IO 队列都是它**。

### 5.3.1 结构

| 字段 | 行号 | 说明 |
| --- | ---: | --- |
| `struct spdk_nvme_ctrlr *ctrlr` | `:501` | 属于哪个控制器 |
| `uint16_t id` | `:503` | **QID**（队列 ID） |
| `uint8_t qprio: 2` | `:505` | 优先级 |
| `uint8_t state: 3` | `:507` | 队列状态 |
| `uint16_t queue_depth` | `:538` | 当前队列深度 |
| `enum spdk_nvme_transport_type trtype` | `:540` | 走哪种传输 |
| `uint32_t num_outstanding_reqs` | `:542` | 在途请求数 |
| `STAILQ_HEAD(, nvme_request) free_req` | `:544` | **空闲请求对象** |
| `STAILQ_HEAD(, nvme_request) queued_req` | `:545` | **排队等待的请求** |
| `const struct spdk_nvme_transport *transport` | `:547` | 传输层实现 |
| `struct spdk_nvme_transport_poll_group *poll_group` | `:552` | 归属的 poll group |
| `struct nvme_request *reserved_req` | `:565` | **专用于 FABRIC CONNECT 的那一个请求** |

### 5.3.2 状态机

`enum nvme_qpair_state`（`lib/nvme/nvme_internal.h:448`）：

```
NVME_QPAIR_DISCONNECTED
NVME_QPAIR_DISCONNECTING
NVME_QPAIR_CONNECTING
NVME_QPAIR_CONNECTED
NVME_QPAIR_ENABLING
NVME_QPAIR_ENABLED
NVME_QPAIR_DESTROYING
```

**`NVME_QPAIR_ENABLED` 是提交 IO 的前提。**
`_nvme_qpair_submit_request()`（`lib/nvme/nvme_qpair.c:1119`）里：

```c
// lib/nvme/nvme_qpair.c:1209-1218
	if (spdk_likely(nvme_qpair_get_state(qpair) == NVME_QPAIR_ENABLED) ||
	    (req->cmd.opc == SPDK_NVME_OPC_FABRIC &&
	     nvme_qpair_get_state(qpair) == NVME_QPAIR_CONNECTING)) {
		rc = nvme_transport_qpair_submit_request(qpair, req);
	} else {
		/* The controller is being reset - queue this request and
		 *  submit it later when the reset is completed.
		 */
		return -EAGAIN;
	}
```

（`lib/nvme/nvme_qpair.c:1209-1218`）

**两个例外**：

1. **FABRIC 命令在 CONNECTING 状态下也放行** ——
   因为正是这条命令（CONNECT）把状态推到 CONNECTED。
2. **其它状态下返回 `-EAGAIN`** ——
   上层 `nvme_qpair_submit_request()`（`:1257`）收到 `-EAGAIN` 会把请求
   挂到 `qpair->queued_req` 上，**返回 0**（成功）。
   **对调用者来说「排队」和「提交」是一样的成功。**

> **这条设计值得记住**：复位期间不丢请求，也不报错，
> 只是排队。请求什么时候真正出去，取决于状态机。

### 5.3.3 请求对象：`struct nvme_request`

`lib/nvme/nvme_internal.h:314`：

| 字段 | 行号 | 说明 |
| --- | ---: | --- |
| `struct spdk_nvme_cmd cmd` | `:315` | **NVMe 命令本身（64 字节）** |
| `uint8_t retries` | `:317` | 重试次数 |
| `uint8_t timed_out: 1` | `:319` | 超时标志 |
| `uint8_t queued: 1` | `:324` | 是否在排队 |
| `uint16_t num_children` | `:342` | **拆分出来的子请求数** |
| `struct nvme_payload payload` | `:347` | SGL 或 IOV |
| `spdk_nvme_cmd_cb cb_fn` | `:352` | 完成回调 |
| `void *cb_arg` | `:353` | 回调参数 |
| `struct spdk_nvme_qpair *qpair` | `:356` | **属于哪个队列对** |
| `uint64_t submit_tick` | `:362` | 提交时刻（超时检测用） |
| `children` / `child_tailq` / `parent` | `:392` / `:397` / `:403` | 拆分请求的父子关系 |

**注意 `num_children`（`:342`）和 `:392-403` 的父子链表** ——
这是 27.01 新增的**请求拆分**支持：
一个逻辑请求超过设备单次传输上限时，会被拆成几个子请求发出去，
父请求等所有子请求完成才回调。

**老结构里的 `admin_sqid` / `sqid` 字段没有了** ——
队列身份统一由 `req->qpair` 携带。

## 5.4 PCIe 的实现：doorbell 在哪

### 5.4.1 寄存器从哪来

BAR0 映射在 `nvme_pcie_ctrlr_allocate_bars()`（`lib/nvme/nvme_pcie.c:771`）：

```c
// lib/nvme/nvme_pcie.c:786-788
	pctrlr->regs = (volatile struct spdk_nvme_registers *)addr;
	pctrlr->regs_size = size;
	pctrlr->doorbell_base = (volatile uint32_t *)&pctrlr->regs->doorbell[0].sq_tdbl;
```

（`lib/nvme/nvme_pcie.c:786-788`）

**只有 BAR0。** 其它 BAR 是 CMB / PMR 用的。

`struct spdk_nvme_registers`（`include/spdk/nvme_spec.h:534`）
是 NVMe 规范定义的寄存器布局：

| 偏移 | 寄存器 | 位置 |
| ---: | --- | --- |
| 0x00 | CAP（控制器能力） | `include/spdk/nvme_spec.h:536` |
| 0x08 | VS（版本） | |
| 0x0C | INTMS / 0x10 INTC | 中断掩码 / 触发 |
| 0x14 | CC（控制器配置） | |
| 0x1C | CSTS（控制器状态） | |
| 0x24 | AQA（admin 队列属性） | |
| 0x28 | ASQ（admin SQ 基址） | |
| 0x30 | ACQ（admin CQ 基址） | |
| 0x38+ | CMB 相关 | |
| 0xE00+ | PMR 相关 | |

这些偏移不是「文档里写着」—— 源码里有一排静态断言在核对：

```c
// include/spdk/nvme_spec.h:618-620
SPDK_STATIC_ASSERT(0x00 == offsetof(struct spdk_nvme_registers, cap),
		   "Incorrect register offset");
SPDK_STATIC_ASSERT(0x08 == offsetof(struct spdk_nvme_registers, vs), "Incorrect register offset");
```

（`include/spdk/nvme_spec.h:618-620`）

CAP 寄存器的结构在 `include/spdk/nvme_spec.h:61`：
`union spdk_nvme_cap_register`，8 字节。里面几个字段值得记：

| 位域 | 行号 | 含义 |
| --- | ---: | --- |
| `mqes: 16` | `:65` | **最大队列条目数** |
| `cqr: 1` | `:68` | 是否要求连续队列 |
| `ams: 2` | `:71` | 仲裁机制 |
| `to: 8` | `:76` | 超时 |
| `dstrd: 4` | `:79` | **doorbell 步长** |
| `mpsmin: 4` | `:92` | 最小内存页大小 |

### 5.4.2 doorbell 地址的算法

这是这一章最该记住的一段。`nvme_pcie_qpair_construct()`
（`lib/nvme/nvme_pcie_common.c:124`）里：

```c
// lib/nvme/nvme_pcie_common.c:230-231
	pqpair->sq_tdbl = pctrlr->doorbell_base + (2 * qpair->id + 0) * pctrlr->doorbell_stride_u32;
	pqpair->cq_hdbl = pctrlr->doorbell_base + (2 * qpair->id + 1) * pctrlr->doorbell_stride_u32;
```

（`lib/nvme/nvme_pcie_common.c:230-231`）

拆开看：

```
doorbell_base + (2 * qid + 0) * stride   →  SQ doorbell（偶数位）
doorbell_base + (2 * qid + 1) * stride   →  CQ doorbell（奇数位）
```

**为什么是这个公式**：NVMe 规范规定，
**每个队列对（QID）占两个 doorbell 位置 —— 先 SQ 后 CQ**。
QID 0 占位置 0（SQ）和 1（CQ），QID 1 占位置 2（SQ）和 3（CQ）……
所以 SQ 是偶数、CQ 是奇数。

**步长单位是 4 字节**（`doorbell_stride_u32`），
由 CAP 寄存器的 `dstrd` 字段决定（控制器可以设成 4 或 8 字节对齐）。

> **实践含义**：QID 是**连续的**，所以 doorbell 地址也是连续的。
> 这就是为什么 NVMe 控制器通常挂在自己的 PCIe 核上 ——
> 一条 QID 挨着一条 QID，doorbell 写在同一块内存里。

### 5.4.3 影子 doorbell

`nvme_pcie_qpair_ring_sq_doorbell()`（`lib/nvme/nvme_pcie_internal.h:248`）：

```c
// lib/nvme/nvme_pcie_internal.h:260-274
	if (spdk_unlikely(pqpair->flags.has_shadow_doorbell)) {
		pqpair->stat->sq_shadow_doorbell_updates++;
		need_mmio = nvme_pcie_qpair_update_mmio_required(
				    pqpair->sq_tail,
				    pqpair->shadow_doorbell.sq_tdbl,
				    pqpair->shadow_doorbell.sq_eventidx);
	}

	if (spdk_likely(need_mmio)) {
		spdk_wmb();
		pqpair->stat->sq_mmio_doorbell_updates++;
		g_thread_mmio_ctrlr = pctrlr;
		spdk_mmio_write_4(pqpair->sq_tdbl, pqpair->sq_tail);
		g_thread_mmio_ctrlr = NULL;
	}
```

（`lib/nvme/nvme_pcie_internal.h:260-274`）

三个要点：

1. **`spdk_wmb()` 在 MMIO 写之前** ——
   保证命令内容已经写进 SQ 内存，doorbell 写出去之后设备才看得到。
   **顺序反了设备会读到垃圾命令。**
2. **影子 doorbell** ——
   如果 SQ 尾指针没变（说明设备可能还没处理完上一批），
   就不重复写 MMIO。**PCIe 的 MMIO 写是很贵的操作**（要走 PCIe 事务层）。
   判断逻辑在 `nvme_pcie_qpair_update_mmio_required()`（`:224`）。
3. **CQ doorbell 同理**，在 `nvme_pcie_qpair_ring_cq_doorbell()`（`:277`）：

   ```c
// lib/nvme/nvme_pcie_internal.h:292-297
   	if (spdk_likely(need_mmio)) {
   		pqpair->stat->cq_mmio_doorbell_updates++;
   		g_thread_mmio_ctrlr = pctrlr;
   		spdk_mmio_write_4(pqpair->cq_hdbl, pqpair->cq_head);
   		g_thread_mmio_ctrlr = NULL;
   	}
   ```

   （`lib/nvme/nvme_pcie_internal.h:292-297`）

   **这个写的是 `cq_head` 而不是 `cq_tail`** ——
   因为 CQ 是**生产者（设备）写、消费者（SPDK）读**，
   所以门铃值是「我已经读到哪儿了」。

> **SQ 写 tail、CQ 写 head** —— 这两个别搞混。

## 5.5 tracker：命令和请求之间的桥

`struct nvme_tracker`（`lib/nvme/nvme_pcie_internal.h:82`）：

| 字段 | 行号 | 说明 |
| --- | ---: | --- |
| `struct nvme_request *req` | `:85` | **对应的软件请求** |
| `uint16_t cid` | `:86` | **命令 ID**（硬件用来匹配） |
| `spdk_nvme_cmd_cb cb_fn` | `:92` | 完成回调 |
| `void *cb_arg` | `:93` | 回调参数 |
| `uint64_t prp_sgl_bus_addr` | `:95` | PRP / SGL 的总线地址 |
| `union { uint64_t prp[...]; struct spdk_nvme_sgl_descriptor sgl[...]; } u` | `:99-102` | **PRP 列表或 SGL 就地放在 tracker 里** |

**`sizeof(struct nvme_tracker) == 4096`**（静态断言在 `:108`）——
正好一个页。

**为什么 tracker 要有 PRP/SGL 的空间**：因为 NVMe 命令里的 PRP 指针
必须指向**设备能直接访问的物理内存**，而这个内存必须是**连续的**。
把 PRP 列表直接嵌在 tracker 里（tracker 数组是一次性连续分配的），
就保证了连续性 —— **不用额外分配、不用额外注册**。

`nvme_pcie_qpair_construct()`（`lib/nvme/nvme_pcie_common.c:124`）里：

```c
// lib/nvme/nvme_pcie_common.c:239-240
	pqpair->tr = spdk_zmalloc(num_trackers * sizeof(*tr), sizeof(*tr), NULL,
				  SPDK_ENV_NUMA_ID_ANY, SPDK_MALLOC_SHARE | SPDK_MALLOC_DMA);
```

（`lib/nvme/nvme_pcie_common.c:239-240`）

**一次分配，所有 tracker 连续** —— 就是为了这个。

tracker 有两个链表（`lib/nvme/nvme_pcie_internal.h:138-139`）：

```c
// lib/nvme/nvme_pcie_internal.h:138-139
	TAILQ_HEAD(, nvme_tracker)	free_tr;
	TAILQ_HEAD(nvme_outstanding_tr_head, nvme_tracker)	outstanding_tr;
```

**空闲的 tracker 数量 = 能同时在途的请求数上限。**
`num_trackers = pqpair->num_entries - pqpair->max_completions_cap`
（`lib/nvme/nvme_pcie_common.c:158`），
而 `max_completions_cap` 又被 `num_entries / 4` 压了一档（`:155`），
上下限分别是 `NVME_MIN_COMPLETIONS` 和 `NVME_MAX_COMPLETIONS`（`:156-157`）。

## 5.6 poll group：一次能处理多少设备

`struct spdk_nvme_poll_group`（`lib/nvme/nvme_internal.h:583`）：

| 字段 | 行号 | 说明 |
| --- | ---: | --- |
| `struct spdk_nvme_accel_fn_table accel_fn_table` | `:585` | 硬件加速函数表 |
| `STAILQ_HEAD(, spdk_nvme_transport_poll_group) tgroups` | `:586` | 各传输层的子组 |
| `bool in_process_completions` | `:587` | **重入保护** |
| `bool enable_interrupts` | `:588` | 中断模式开关 |
| `struct spdk_fd_group *fgrp` | `:591` | 中断模式的 fd 组 |

`struct spdk_nvme_transport_poll_group`（`:598`）：

| 字段 | 行号 | 说明 |
| --- | ---: | --- |
| `const struct spdk_nvme_transport *transport` | `:600` | 哪种传输 |
| `STAILQ_HEAD(, spdk_nvme_qpair) connected_qpairs` | `:601` | **连着的队列对** |
| `STAILQ_HEAD(, spdk_nvme_qpair) disconnected_qpairs` | `:602` | 断开的 |
| `bool has_err_reqs` | `:608` | 有没有待处理的错误请求 |

### 5.6.1 poll group 是干什么的

**问题**：一个应用线程要同时管 4 块盘，每块盘 8 个队列对 = 32 个队列对。
每轮都要挨个去问一遍「有没有完成」吗？

**poll group 的做法**：把同一类传输的队列对归到一个组里，
一次调用就把整组都轮一遍。

`spdk_nvme_poll_group_process_completions()`
（`lib/nvme/nvme_poll_group.c:386`）：

```c
// lib/nvme/nvme_poll_group.c:401-409
	STAILQ_FOREACH(tgroup, &group->tgroups, link) {
		int64_t local_completions;

		if (spdk_unlikely(tgroup->has_err_reqs)) {
			nvme_transport_poll_group_process_error_reqs(tgroup);
		}

		local_completions = nvme_transport_poll_group_process_completions(tgroup, completions_per_qpair,
				    disconnected_qpair_cb);
```

（`lib/nvme/nvme_poll_group.c:401-409`）

**这就是「一次 poll 一批设备」的意思** ——
而不是每个设备单独注册一个 poller。

### 5.6.2 重入保护

```c
// lib/nvme/nvme_poll_group.c:396-399
	if (spdk_unlikely(group->in_process_completions)) {
		return 0;
	}
	group->in_process_completions = true;
```

（`lib/nvme/nvme_poll_group.c:396-399`）

**为什么需要**：完成回调里可能会再去提交新请求，
新请求可能立刻完成并再次回调 poll group。
没有这个标志就会无限递归。

函数末尾把它清掉（`:420`）。

### 5.6.3 中断模式

`spdk_nvme_poll_group_get_fd_group()`（`include/spdk/nvme.h:3219`）
暴露 poll group 的 fd 组。

**中断模式下**（`enable_interrupts == true`），
设备用 MSI-X 通知，reactor 阻塞在 `epoll_wait` 上（03 章讲的
`reactor_interrupt_run()`，`lib/event/reactor.c:944`），
有中断才醒过来处理 completion。

**轮询模式下**则是 reactor 每轮都主动调
`spdk_nvme_poll_group_process_completions()`。

> **两种模式的取舍**：轮询延迟低但费 CPU；中断省 CPU 但延迟高。
> SPDK 的默认是**轮询** —— 因为它假设你在用独占核。

## 5.7 控制器状态机

`enum nvme_ctrlr_state`（`lib/nvme/nvme_internal.h:734`）。
这个状态机**有 60 多个状态**，但主干就这几步：

```
INIT_DELAY
   ↓
CONNECT_ADMINQ          ← 连上 admin 队列
   ↓
READ_VS / READ_CAP      ← 读版本和能力寄存器
   ↓
CHECK_EN                ← 看控制器当前是不是 enable 的
   ↓
DISABLE_WAIT_FOR_READY_1 → SET_EN_0 → DISABLE_WAIT_FOR_READY_0
   ↓
DISABLED → ENABLE → ENABLE_WAIT_FOR_CC → ENABLE_WAIT_FOR_READY_1
   ↓
RESET_ADMIN_QUEUE
   ↓
IDENTIFY / WAIT_FOR_IDENTIFY
   ↓
CONFIGURE_AER
   ↓
... → READY
```

状态名字到字符串的映射在 `nvme_ctrlr_state_string()`
（`lib/nvme/nvme_ctrlr.c:1513`）—— **排查卡住时先看这行日志**，
它会直接告诉你卡在哪个状态。

### 5.7.1 CAP 寄存器读出来的三件事

`nvme_ctrlr_init_cap()`（`lib/nvme/nvme_ctrlr.c:5021`）：

```c
// lib/nvme/nvme_ctrlr.c:5023-5030
	if (ctrlr->cap.bits.ams & SPDK_NVME_CAP_AMS_WRR) {
		ctrlr->flags |= SPDK_NVME_CTRLR_WRR_SUPPORTED;
	}

	ctrlr->min_page_size = 1u << (12 + ctrlr->cap.bits.mpsmin);

	/* For now, always select page_size == min_page_size. */
	ctrlr->page_size = ctrlr->min_page_size;
```

（`lib/nvme/nvme_ctrlr.c:5023-5030`）

三件事：

1. **仲裁机制**（AMS）—— 设备支不支持加权轮询
2. **内存页大小**（MPSMIN/MPS）—— 决定 PRP 的页大小
3. **最大队列数**（MQES）—— **IO 队列大小不能超过 `mqes + 1`**：

   ```c
// lib/nvme/nvme_ctrlr.c:5043
   	ctrlr->opts.io_queue_size = spdk_min(ctrlr->opts.io_queue_size, ctrlr->cap.bits.mqes + 1u);
   ```

   （`lib/nvme/nvme_ctrlr.c:5043`）

**最后这条是硬约束**：`--io-qsize` 设大了会被自动截断到设备支持的上限。

## 5.8 传输层抽象

27.01 里 NVMe 驱动是**传输无关**的。

`struct spdk_nvme_transport_ops`（`include/spdk/nvme.h:4860`）是一张
约 40 个回调的表。挑几个关键的：

| 回调 | 行号 | 作用 |
| --- | ---: | --- |
| `ctrlr_construct` | `:4865` | 构造控制器 |
| `ctrlr_scan` | `:4869` | 扫描设备 |
| `ctrlr_enable` | `:4873` | 使能控制器 |
| `ctrlr_get_reg_4/8` | `:4881` / `:4883` | 读寄存器 |
| `ctrlr_create_io_qpair` | `:4915` | 建 IO 队列对 |
| `ctrlr_connect_qpair` | `:4920` | 连接队列对 |
| **`qpair_submit_request`** | `:4928` | **提交请求** |
| **`qpair_process_completions`** | `:4932` | **处理完成** |
| `qpair_get_fd` | `:4938` | 中断模式的 fd |
| `poll_group_create` | `:4942` | 建 poll group |
| `poll_group_process_completions` | `:4944` | 轮询整组 |

注册用构造函数宏：

```c
// include/spdk/nvme.h:4986-4990
#define SPDK_NVME_TRANSPORT_REGISTER(name, transport_ops) \
static void __attribute__((constructor)) _spdk_nvme_transport_register_##name(void) \
{ \
	spdk_nvme_transport_register(transport_ops); \
}
```

（`include/spdk/nvme.h:4986-4990`）

用起来就是一行：

```c
// lib/nvme/nvme_pcie.c:1170-1170
SPDK_NVME_TRANSPORT_REGISTER(pcie, &pcie_ops);
```

（`lib/nvme/nvme_pcie.c:1170`）

已注册的传输：

| 传输 | 文件 | 注册位置 |
| --- | --- | --- |
| PCIe | `lib/nvme/nvme_pcie.c` | `:1170` |
| TCP | `lib/nvme/nvme_tcp.c` | `:3332` |
| RDMA | `lib/nvme/nvme_rdma.c` | `:4269` |

**通用分发在 `lib/nvme/nvme_transport.c`**（1023 行）：

- `spdk_nvme_transport_register()`（`:86`）—— 注册表
- `nvme_transport_qpair_submit_request()`（`:678`）—— 分发到具体传输
- `nvme_transport_qpair_process_completions()`（`:692`）
- `nvme_transport_poll_group_process_completions()`（`:792`）

## 5.9 一张图

```
        struct spdk_nvme_ctrlr                （一个物理/逻辑控制器）
        ├── adminq          （唯一的 admin 队列对，QID=0）
        ├── io_qpair[1]     ┐
        ├── io_qpair[2]     ├─ struct spdk_nvme_qpair
        └── io_qpair[N]     ┘   ├── id (QID)
                              ├── state (ENABLED 才收 IO)
                              ├── free_req   (STAILQ)
                              ├── queued_req (STAILQ)
                              └── poll_group
                                    │
                                    └── struct spdk_nvme_transport_poll_group
                                         └── connected_qpairs (STAILQ)
                                              ├── qpair 1
                                              └── qpair 2

   PCIe 专属：
        struct nvme_pcie_ctrlr
        ├── regs        → BAR0 的 MMIO
        └── doorbell_base
             ├── + (2*qid+0)*stride → SQ doorbell（写 tail）
             └── + (2*qid+1)*stride → CQ doorbell（写 head）

        struct nvme_pcie_qpair
        ├── cmd[]   （SQ，NVMe 命令）
        ├── cpl[]   （CQ，完成项）
        ├── tr[]    （tracker，含内嵌 PRP/SGL，4096 字节一个）
        ├── free_tr / outstanding_tr
        └── sq_tdbl / cq_hdbl
```

## 5.10 本章要点回顾

1. **`spdk_nvme_request` → `struct nvme_request`（内部结构体）**；
   **`spdk_nvme_sq` / `spdk_nvme_admin_sq` → 统一的 `struct spdk_nvme_qpair`**
2. **队列身份挂在 qpair 上，不在 request 上**
3. **qpair 状态不是 ENABLED 就返回 `-EAGAIN`**，上层转成排队
4. **doorbell 地址 = `base + (2*qid + 0/1) * stride`**，
   SQ 偶数、CQ 奇数；**SQ 写 tail，CQ 写 head**
5. **写 SQ doorbell 前必须有 `spdk_wmb()`**
6. **tracker 里内嵌 PRP/SGL**，一个 tracker 正好 4096 字节，
   一次连续分配保证设备能直接访问
7. **poll group 把同传输的队列对归组**，
   `spdk_nvme_poll_group_process_completions()` 一次轮一整组
8. **CAP 的 MQES 决定 IO 队列大小上限**，`--io-qsize` 会被自动截断
9. **27.01 的 NVMe 驱动是传输无关的**，`spdk_nvme_transport_ops` 一张表打天下

## 5.11 接下来

- **06 章**：[一次 NVMe 读请求的完整路径](./06-一次NVMe读请求的完整路径.md) ——
  从 bdev 发出的读，到 doorbell 写出去，到 CQ 回收，
  一条链路走到底，每一步对应哪个文件哪一行。
