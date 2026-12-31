---
description: "virtio 设备怎么被 guest 看到、vring 三个环的结构、kick 与 notify 怎么落到 ioeventfd 和 irqfd、vhost 为什么更快，以及 vCPU 线程怎么被调度：halt-polling、PAUSE-loop exiting 与定向让出。"
---

# virtio 与 vCPU：设备与调度

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | virtio-pci 的配置空间布局与 feature 协商（`struct virtio_pci_common_cfg` / `virtio_dev_probe` / `vp_finalize_features`）、split vring 的 desc/avail/used 三个环、guest 侧的 `virtqueue_add_split` 与 `virtqueue_kick_prepare_split`、kick 落到 ioeventfd 与 notify 落到 irqfd 的两半、vhost 与 vhost-user 的数据面，以及 vCPU 线程的调度：halt-polling、PAUSE-loop exiting、定向让出、preempted 通知。全部行号对着 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`）核过。 | 2026-12-07 |

> 目标：把「guest 里的网卡怎么把包发出去、vCPU 空闲时怎么把 CPU 让出来」拆到函数和字段这一层。读完你应该能回答：
>
> - guest 是怎么发现一块 virtio 设备、怎么知道它支持哪些 feature 的？
> - vring 的三个环分别由谁写、谁读？`avail->idx` 和 `used->idx` 的语义是什么？
> - 一次 kick 从 guest 写门铃到 host 处理完，中间经过哪些函数？为什么可以不退出到 QEMU？
> - host 写完 used ring 之后，guest 怎么被叫醒？irqfd 在这里做什么？
> - vhost 和 vhost-user 各自把哪一段搬出了 QEMU？
> - 一个空闲的 vCPU 线程到底在做什么？halt-polling、PLE、定向让出、preempted 通知分别在解决什么问题？
>
> 行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`）。

## 27.1 先划边界

第 25 篇说过，最原始的设备访问是 MMIO，每次都要退回 QEMU，一来一回两次用户态切换。virtio 的整个设计目的就是**让绝大多数设备交互只碰共享内存**。

这篇分两半。前半（27.2–27.7）讲设备：virtio 怎么被 guest 看到、vring 长什么样、kick/notify 两半怎么走、vhost 快在哪。后半（27.8–27.11）讲调度：vCPU 线程是普通 Linux 线程，它空闲时在干什么、被抢占时怎么办。

只讲 split vring（`struct vring` 那种三环结构）。packed vring 是另一种布局，字段不同，思路一样，不在这里展开。也不讲 virtio-fs、virtio-gpu 这些具体设备 —— 它们都只是换了 `virtio_driver` 的 `probe` 和 `feature_table`。

## 27.2 virtio 设备怎么被 guest 看到

virtio 有好几种传输（virtio-pci、virtio-mmio、virtio-ccw），x86 上几乎全是 virtio-pci。G1 那篇讲过 PCIe 枚举：设备有一份配置空间，驱动读 BAR、映射 MMIO、注册中断。virtio-pci 在这个基础上加了一层：**PCI 配置空间里放 capability，指向几个 MMIO 区域**，其中一个叫 common cfg。

common cfg 的布局是整个 virtio-pci 的接口定义：

```c
// include/uapi/linux/virtio_pci.h:159-182
struct virtio_pci_common_cfg {
	/* About the whole device. */
	__le32 device_feature_select;	/* read-write */
	__le32 device_feature;		/* read-only */
	__le32 guest_feature_select;	/* read-write */
	__le32 guest_feature;		/* read-write */
	__le16 msix_config;		/* read-write */
	__le16 num_queues;		/* read-only */
	__u8 device_status;		/* read-write */
	__u8 config_generation;		/* read-only */

	/* About a specific virtqueue. */
	__le16 queue_select;		/* read-write */
	__le16 queue_size;		/* read-write, power of 2. */
	__le16 queue_msix_vector;	/* read-write */
	__le16 queue_enable;		/* read-write */
	__le16 queue_notify_off;	/* read-only */
	__le32 queue_desc_lo;		/* read-write */
	__le32 queue_desc_hi;		/* read-write */
	__le32 queue_avail_lo;		/* read-write */
	__le32 queue_avail_hi;		/* read-write */
	__le32 queue_used_lo;		/* read-write */
	__le32 queue_used_hi;		/* read-write */
};
```

这份结构体值得逐段读，因为它是「设备长什么样」的全部答案。

**feature 协商**靠两组「选择器 + 数据」寄存器。feature 位数超过了 32 位，所以要分页读：

```c
// drivers/virtio/virtio_pci_modern_dev.c:397-411
void vp_modern_get_extended_features(struct virtio_pci_modern_device *mdev,
				     u64 *features)
{
	struct virtio_pci_common_cfg __iomem *cfg = mdev->common;
	int i;

	virtio_features_zero(features);
	for (i = 0; i < VIRTIO_FEATURES_BITS / 32; i++) {
		u64 cur;

		vp_iowrite32(i, &cfg->device_feature_select);
		cur = vp_ioread32(&cfg->device_feature);
		features[i >> 1] |= cur << (32 * (i & 1));
	}
}
```

先往 `device_feature_select` 写页号，再读 `device_feature` 拿到这一页的 32 个 bit。写回去用 `guest_feature_select` / `guest_feature`，对称。

协商的逻辑在通用层：

```c
// drivers/virtio/virtio.c:281-327
	/* We have a driver! */
	virtio_add_status(dev, VIRTIO_CONFIG_S_DRIVER);

	/* Figure out what features the device supports. */
	virtio_get_features(dev, device_features);

	/* Figure out what features the driver supports. */
	virtio_features_zero(driver_features);
	for (i = 0; i < drv->feature_table_size; i++) {
		unsigned int f = drv->feature_table[i];
		if (!WARN_ON_ONCE(f >= VIRTIO_FEATURES_BITS))
			virtio_features_set_bit(driver_features, f);
	}

	/* Some drivers have a separate feature table for virtio v1.0 */
	if (drv->feature_table_legacy) {
		driver_features_legacy = 0;
		for (i = 0; i < drv->feature_table_size_legacy; i++) {
			unsigned int f = drv->feature_table_legacy[i];
			if (!WARN_ON_ONCE(f >= 64))
				driver_features_legacy |= (1ULL << f);
		}
	} else {
		driver_features_legacy = driver_features[0];
	}

	if (virtio_features_test_bit(device_features, VIRTIO_F_VERSION_1)) {
		for (i = 0; i < VIRTIO_FEATURES_U64S; ++i)
			dev->features_array[i] = driver_features[i] &
						 device_features[i];
	} else {
		virtio_features_from_u64(dev->features_array,
					 driver_features_legacy &
					 device_features[0]);
	}

	/* When debugging, user may filter some features by hand. */
	virtio_debug_device_filter_features(dev);

	/* Transport features always preserved to pass to finalize_features. */
	for (i = VIRTIO_TRANSPORT_F_START; i < VIRTIO_TRANSPORT_F_END; i++)
		if (virtio_features_test_bit(device_features, i))
			__virtio_set_bit(dev, i);

	err = dev->config->finalize_features(dev);
	if (err)
		goto err;
```

协商规则只有一条：**取交集**。`driver_features & device_features`。设备声明的、驱动也认识的，才启用。

两个细节。`VIRTIO_F_VERSION_1` 决定走 64 位 feature 数组还是老的 u64 —— 老的 virtio 0.9 只有 64 个 feature 位。`VIRTIO_TRANSPORT_F_START` 到 `VIRTIO_TRANSPORT_F_END` 那一段是**传输层**的 feature（比如 `VIRTIO_RING_F_INDIRECT_DESC`），它们不由驱动决定，设备支持就一定启用。

写回去之后还要过传输层自己的关：

```c
// drivers/virtio/virtio_pci_modern.c:426-446
static int vp_finalize_features(struct virtio_device *vdev)
{
	struct virtio_pci_device *vp_dev = to_vp_device(vdev);
	u64 features = vdev->features;

	/* Give virtio_ring a chance to accept features. */
	vring_transport_features(vdev);

	/* Give virtio_pci a chance to accept features. */
	vp_transport_features(vdev, features);

	if (!__virtio_test_bit(vdev, VIRTIO_F_VERSION_1)) {
		dev_err(&vdev->dev, "virtio: device uses modern interface "
			"but does not have VIRTIO_F_VERSION_1\n");
		return -EINVAL;
	}

	if (vp_check_common_size(vdev))
		return -EINVAL;

	vp_modern_set_extended_features(&vp_dev->mdev, vdev->features_array);
```

modern 接口强制要求 `VIRTIO_F_VERSION_1`，否则直接报错。`vp_check_common_size` 检查 common cfg 区域够不够大 —— 设备实现得太小就拒绝。

**队列配置**也在这份结构体里。`queue_select` 选中第几个队列，然后 `queue_size` 读出队列深度（必须是 2 的幂），最后把三个环的地址写进去：

```c
// drivers/virtio/virtio_pci_modern_dev.c:593-607
void vp_modern_queue_address(struct virtio_pci_modern_device *mdev,
			     u16 index, u64 desc_addr, u64 driver_addr,
			     u64 device_addr)
{
	struct virtio_pci_common_cfg __iomem *cfg = mdev->common;

	vp_iowrite16(index, &cfg->queue_select);

	vp_iowrite64_twopart(desc_addr, &cfg->queue_desc_lo,
			     &cfg->queue_desc_hi);
	vp_iowrite64_twopart(driver_addr, &cfg->queue_avail_lo,
			     &cfg->queue_avail_hi);
	vp_iowrite64_twopart(device_addr, &cfg->queue_used_lo,
			     &cfg->queue_used_hi);
}
```

三个地址对应三个环：desc（描述符表）、avail（guest 填的可用环）、used（host 填的已用环）。这就是下一节的内容。

`queue_notify_off` 则是门铃的位置：

```c
// drivers/virtio/virtio_pci_modern_dev.c:708-734
void __iomem *vp_modern_map_vq_notify(struct virtio_pci_modern_device *mdev,
				      u16 index, resource_size_t *pa)
{
	u16 off = vp_modern_get_queue_notify_off(mdev, index);

	if (mdev->notify_base) {
		/* offset should not wrap */
		if ((u64)off * mdev->notify_offset_multiplier + 2
			> mdev->notify_len) {
			dev_warn(&mdev->pci_dev->dev,
				 "bad notification offset %u (x %u) "
				 "for queue %u > %zd",
				 off, mdev->notify_offset_multiplier,
				 index, mdev->notify_len);
			return NULL;
		}
		if (pa)
			*pa = mdev->notify_pa +
			      off * mdev->notify_offset_multiplier;
		return mdev->notify_base + off * mdev->notify_offset_multiplier;
	} else {
		return vp_modern_map_capability(mdev,
					       mdev->notify_map_cap, 2, 2,
					       off * mdev->notify_offset_multiplier, 2,
					       NULL, pa);
	}
}
```

每个队列的门铃在 notify 区域里的偏移 = `queue_notify_off * notify_offset_multiplier`。这个乘法因子是 virtio 1.0 引入的，用来让设备实现者自由安排门铃的排布（紧凑排或者每个队列对齐到 cache line）。

## 27.3 vring：三个环

split vring 由三块内存组成，全部由 guest 分配、host 只读写。

```c
// include/uapi/linux/virtio_ring.h:104-126
struct vring_desc {
	__virtio64 addr;
	__virtio32 len;
	__virtio16 flags;
	__virtio16 next;
};

struct vring_avail {
	__virtio16 flags;
	__virtio16 idx;
	__virtio16 ring[];
};

/* u32 is used here for ids for padding reasons. */
struct vring_used_elem {
	/* Index of start of used descriptor chain. */
	__virtio32 id;
	/* Total length of the descriptor chain which was used (written to) */
	__virtio32 len;
};

typedef struct vring_used_elem __attribute__((aligned(VRING_USED_ALIGN_SIZE)))
	vring_used_elem_t;
```

三个环的分工：

| 环 | 谁写 | 谁读 | 记什么 |
| --- | --- | --- | --- |
| desc | guest | host | 描述符表：地址、长度、标志、next |
| avail | guest | host | 「我新放了哪些描述符」，`idx` 单调递增 |
| used | host | guest | 「我处理完了哪些」，`idx` 单调递增 |

`desc` 表项的三个标志：

```c
// include/uapi/linux/virtio_ring.h:37-42
/* This marks a buffer as continuing via the next field. */
#define VRING_DESC_F_NEXT	1
/* This marks a buffer as write-only (otherwise read-only). */
#define VRING_DESC_F_WRITE	2
/* This means the buffer contains a list of buffer descriptors. */
#define VRING_DESC_F_INDIRECT	4
```

`F_NEXT` 把多个描述符串成一条链（比如一个 skb 的头部和负载）；`F_WRITE` 标记这块缓冲是给设备写的（收包时 guest 提供的接收缓冲）；`F_INDIRECT` 表示这个表项指向**另一张描述符表** —— 一次请求只需要消耗主表里一个槽位，链可以很长。这是 `VIRTIO_RING_F_INDIRECT_DESC`（`include/uapi/linux/virtio_ring.h:VIRTIO_RING_F_INDIRECT_DESC`）的意义。

两个方向的「别通知我」标志：

```c
// include/uapi/linux/virtio_ring.h:51-58
/* The Host uses this in used->flags to advise the Guest: don't kick me when
 * you add a buffer.  It's unreliable, so it's simply an optimization.  Guest
 * will still kick if it's out of buffers. */
#define VRING_USED_F_NO_NOTIFY	1
/* The Guest uses this in avail->flags to advise the Host: don't interrupt me
 * when you consume a buffer.  It's unreliable, so it's simply an
 * optimization.  */
#define VRING_AVAIL_F_NO_INTERRUPT	1
```

两个都是「优化建议，不可靠」—— 注释里写得很清楚，接收方不能依赖它来保证正确性，只能用它省掉通知。

更精细的版本是 `VIRTIO_RING_F_EVENT_IDX`（`include/uapi/linux/virtio_ring.h:VIRTIO_RING_F_EVENT_IDX`）：不再用整个标志位，而是在环尾放一个「事件索引」，精确表示「你处理到第几个再通知我」。这能显著减少中断次数 —— 比如 guest 一次发了 64 个包，只需要最后一个包处理完时中断一次。

## 27.4 guest 侧：add 与 kick

驱动要发数据时调 `virtqueue_add_split`。它的核心是最后几行：

```c
// drivers/virtio/virtio_ring.c:803-822
	/* Put entry in available array (but don't update avail->idx until they
	 * do sync). */
	avail = vq->split.avail_idx_shadow & (vq->split.vring.num - 1);
	vq->split.vring.avail->ring[avail] = cpu_to_virtio16(vq->vq.vdev, head);

	/* Descriptors and available array need to be set before we expose the
	 * new available array entries. */
	virtio_wmb(vq->weak_barriers);
	vq->split.avail_idx_shadow++;
	vq->split.vring.avail->idx = cpu_to_virtio16(vq->vq.vdev,
						vq->split.avail_idx_shadow);
	vq->num_added++;

	pr_debug("Added buffer head %i to %p\n", head, vq);
	END_USE(vq);

	/* This is very unlikely, but theoretically possible.  Kick
	 * just in case. */
	if (unlikely(vq->num_added == (1 << 16) - 1))
		virtqueue_kick(&vq->vq);
```

三步，顺序不能乱：先写 `avail->ring[avail]`（告诉 host「第 head 号描述符链可用」），然后 `virtio_wmb()` 保证这一步先于后面可见，最后才更新 `avail->idx`。

**`avail->idx` 是这条环的发布点** —— host 看到 `idx` 变了才知道有新东西。中间那个 `virtio_wmb` 就是为了让 host 读到新 `idx` 时，`ring[]` 里的内容一定已经写好。

`avail_idx_shadow` 是驱动自己维护的影子副本（避免每次都读共享内存里的 `idx`），`num_added` 记着「自上次 kick 以来加了多少个」，给 `virtqueue_kick_prepare_split` 用。

kick 分两半：

```c
// drivers/virtio/virtio_ring.c:848-875
static bool virtqueue_kick_prepare_split(struct vring_virtqueue *vq)
{
	u16 new, old;
	bool needs_kick;

	START_USE(vq);
	/* We need to expose available array entries before checking avail
	 * event. */
	virtio_mb(vq->weak_barriers);

	old = vq->split.avail_idx_shadow - vq->num_added;
	new = vq->split.avail_idx_shadow;
	vq->num_added = 0;

	LAST_ADD_TIME_CHECK(vq);
	LAST_ADD_TIME_INVALID(vq);

	if (vq->event) {
		needs_kick = vring_need_event(vring_read_split_avail_event(vq),
					      new, old);
	} else {
		needs_kick = !(vq->split.vring.used->flags &
					cpu_to_virtio16(vq->vq.vdev,
						VRING_USED_F_NO_NOTIFY));
	}
	END_USE(vq);
	return needs_kick;
}
```

「要不要 kick」的判断走两条路：协商了 `EVENT_IDX` 就用 `vring_need_event` 精确算（`new` 和 `old` 之间有没有跨过 host 写下的事件索引），否则看 host 有没有设 `VRING_USED_F_NO_NOTIFY`。

攒一个包和攒两个包，宿主都会被叫醒吗？在[要不要敲门铃](/labs/linux-kernel/#virtio)里改本批个数，并换一种宿主约定。

外面一层：

```c
// drivers/virtio/virtio_ring.c:3094-3143
bool virtqueue_kick_prepare(struct virtqueue *_vq)
{
	struct vring_virtqueue *vq = to_vvq(_vq);

	return VIRTQUEUE_CALL(vq, kick_prepare);
}
EXPORT_SYMBOL_GPL(virtqueue_kick_prepare);

/**
 * virtqueue_notify - second half of split virtqueue_kick call.
 * @_vq: the struct virtqueue
 *
 * This does not need to be serialized.
 *
 * Returns false if host notify failed or queue is broken, otherwise true.
 */
bool virtqueue_notify(struct virtqueue *_vq)
{
	struct vring_virtqueue *vq = to_vvq(_vq);

	if (unlikely(vq->broken))
		return false;

	/* Prod other side to tell it about changes. */
	if (!vq->notify(_vq)) {
		vq->broken = true;
		return false;
	}
	return true;
}
EXPORT_SYMBOL_GPL(virtqueue_notify);

/**
 * virtqueue_kick - update after add_buf
 * @vq: the struct virtqueue
 *
 * After one or more virtqueue_add_* calls, invoke this to kick
 * the other side.
 *
 * Caller must ensure we don't call this with other virtqueue
 * operations at the same time (except where noted).
 *
 * Returns false if kick failed, otherwise true.
 */
bool virtqueue_kick(struct virtqueue *vq)
{
	if (virtqueue_kick_prepare(vq))
		return virtqueue_notify(vq);
	return true;
}
```

把 kick 拆成 `prepare` 和 `notify` 两半是有原因的：前一半要持锁串行化（它在读改共享的 `num_added` 和 `avail_idx_shadow`），后一半只是往 MMIO 写一个值，不需要锁。高性能驱动会攒一批包，先 `prepare` 判断要不要 kick，要 kick 再统一 `notify` 一次。

`vq->notify` 在 virtio-pci 上就是 `vp_notify`：

```c
// drivers/virtio/virtio_pci_common.c:51-57
bool vp_notify(struct virtqueue *vq)
{
	/* we write the queue's selector into the notification register to
	 * signal the other end */
	iowrite16(vq->index, (void __iomem *)vq->priv);
	return true;
}
```

`vq->priv` 就是上一节 `vp_modern_map_vq_notify` 返回的那个地址。写 2 字节，值是队列号。这就是**门铃**。

如果协商了 `VIRTIO_F_NOTIFICATION_DATA`，门铃换成 `vp_notify_with_data`，写 4 字节、带上环索引（`drivers/virtio/virtio_pci_modern.c:vp_notify_with_data`）。

## 27.5 kick 那一半：门铃 → ioeventfd

guest 写门铃是一次 MMIO 写。KVM 认得这个地址：

```c
// virt/kvm/eventfd.c:806-816
ioeventfd_write(struct kvm_vcpu *vcpu, struct kvm_io_device *this, gpa_t addr,
		int len, const void *val)
{
	struct _ioeventfd *p = to_ioeventfd(this);

	if (!ioeventfd_in_range(p, addr, len, val))
		return -EOPNOTSUPP;

	eventfd_signal(p->eventfd);
	return 0;
}
```

这个函数在第 25.11 节讲过的 `kvm_io_bus` 上。guest 写门铃触发 EPT violation → KVM 查 MMIO bus → 命中 ioeventfd 设备 → `eventfd_signal` 唤醒一个等待者 → **直接返回 guest，不退回 QEMU**。

注册是 QEMU 通过 `KVM_IOEVENTFD` ioctl 做的：

```c
// virt/kvm/eventfd.c:862-913
static int kvm_assign_ioeventfd_idx(struct kvm *kvm,
				enum kvm_bus bus_idx,
				struct kvm_ioeventfd *args)
{

	struct eventfd_ctx *eventfd;
	struct _ioeventfd *p;
	int ret;

	eventfd = eventfd_ctx_fdget(args->fd);
	if (IS_ERR(eventfd))
		return PTR_ERR(eventfd);

	p = kzalloc_obj(*p, GFP_KERNEL_ACCOUNT);
	if (!p) {
		ret = -ENOMEM;
		goto fail;
	}

	INIT_LIST_HEAD(&p->list);
	p->addr    = args->addr;
	p->bus_idx = bus_idx;
	p->length  = args->len;
	p->eventfd = eventfd;

	/* The datamatch feature is optional, otherwise this is a wildcard */
	if (args->flags & KVM_IOEVENTFD_FLAG_DATAMATCH)
		p->datamatch = args->datamatch;
	else
		p->wildcard = true;

	mutex_lock(&kvm->slots_lock);

	/* Verify that there isn't a match already */
	if (ioeventfd_check_collision(kvm, p)) {
		ret = -EEXIST;
		goto unlock_fail;
	}

	kvm_iodevice_init(&p->dev, &ioeventfd_ops);

	ret = kvm_io_bus_register_dev(kvm, bus_idx, p->addr, p->length,
				      &p->dev);
	if (ret < 0)
		goto unlock_fail;

	kvm_get_bus(kvm, bus_idx)->ioeventfd_count++;
	list_add_tail(&p->list, &kvm->ioeventfds);

	mutex_unlock(&kvm->slots_lock);

	return 0;
```

`KVM_IOEVENTFD_FLAG_DATAMATCH` 是个可选优化：不设它就是通配（任何写到这段地址的值都算），设了就要求写入的值等于 `datamatch`。virtio 的门铃写的是队列号，用 datamatch 可以让一个地址范围服务多个队列。

整条 kick 路径画出来：

```mermaid
flowchart TD
  A["guest 驱动<br/>virtqueue_kick"] --> B["vp_notify<br/>iowrite16 写门铃"]
  B --> C["EPT violation<br/>KVM 查 MMIO bus"]
  C --> D["ioeventfd_write<br/>eventfd_signal"]
  D --> E["等待者被唤醒<br/>QEMU 或 vhost"]
  E --> F["读 avail 环<br/>处理请求"]
  F --> G["写 used 环<br/>vhost_add_used_and_signal"]
```

注意这条路上**没有一次用户态切换**（vhost 的情况下）。MMIO 写照样产生一次 EPT violation 和一次 exit，但 exit 在内核里就消化了 —— 这就是 virtio 相对纯 MMIO 设备快一个数量级的原因：MMIO 是每次访问都退回 QEMU，virtio 是每次 kick 只唤醒一个内核线程。

## 27.6 notify 那一半：used ring → irqfd

反方向：host 处理完请求，把描述符链的 id 写进 used 环，然后要通知 guest。

guest 侧等这个中断：

```c
// drivers/virtio/virtio_ring.c:3319-3347
irqreturn_t vring_interrupt(int irq, void *_vq)
{
	struct vring_virtqueue *vq = to_vvq(_vq);

	if (!more_used(vq)) {
		pr_debug("virtqueue interrupt with no work for %p\n", vq);
		return IRQ_NONE;
	}

	if (unlikely(vq->broken)) {
#ifdef CONFIG_VIRTIO_HARDEN_NOTIFICATION
		dev_warn_once(&vq->vq.vdev->dev,
			      "virtio vring IRQ raised before DRIVER_OK");
		return IRQ_NONE;
#else
		return IRQ_HANDLED;
#endif
	}

	/* Just a hint for performance: so it's ok that this can be racy! */
	if (vq->event)
		data_race(vq->event_triggered = true);

	pr_debug("virtqueue callback for %p (%p)\n", vq, vq->vq.callback);
	if (vq->vq.callback)
		vq->vq.callback(&vq->vq);

	return IRQ_HANDLED;
}
```

`more_used(vq)` 是第一道检查：读 `used->idx`，和驱动自己记的 `last_used_idx` 比。相等就说明这个中断是空的（可能是共享中断向量），返回 `IRQ_NONE`。

这个中断从哪来？host 侧写一个 eventfd，QEMU 用 `KVM_IRQFD` 把它绑到 guest 的一个中断号上：

```c
// virt/kvm/eventfd.c:203-242
irqfd_wakeup(wait_queue_entry_t *wait, unsigned mode, int sync, void *key)
{
	struct kvm_kernel_irqfd *irqfd =
		container_of(wait, struct kvm_kernel_irqfd, wait);
	__poll_t flags = key_to_poll(key);
	struct kvm_kernel_irq_routing_entry irq;
	struct kvm *kvm = irqfd->kvm;
	unsigned seq;
	int idx;
	int ret = 0;

	if (flags & EPOLLIN) {
		/*
		 * WARNING: Do NOT take irqfds.lock in any path except EPOLLHUP,
		 * as KVM holds irqfds.lock when registering the irqfd with the
		 * eventfd.
		 */
		u64 cnt;
		eventfd_ctx_do_read(irqfd->eventfd, &cnt);

		idx = srcu_read_lock(&kvm->irq_srcu);
		do {
			seq = read_seqcount_begin(&irqfd->irq_entry_sc);
			irq = irqfd->irq_entry;
		} while (read_seqcount_retry(&irqfd->irq_entry_sc, seq));

		/*
		 * An event has been signaled, inject an interrupt unless the
		 * irqfd is being deassigned (isn't active), in which case the
		 * routing information may be stale (once the irqfd is removed
		 * from the list, it will stop receiving routing updates).
		 */
		if (unlikely(!irqfd_is_active(irqfd)) ||
		    kvm_arch_set_irq_inatomic(&irq, kvm,
					      KVM_USERSPACE_IRQ_SOURCE_ID, 1,
					      false) == -EWOULDBLOCK)
			schedule_work(&irqfd->inject);
		srcu_read_unlock(&kvm->irq_srcu, idx);
		ret = 1;
	}
```

`kvm_arch_set_irq_inatomic` 尝试**在原子上下文里直接注入中断**。成功的话，guest 立刻在下次 VM entry 时收到中断；返回 `-EWOULDBLOCK` 说明注入不了（比如要跨 vCPU 发送 IPI，或者 APIC 状态不允许），就 `schedule_work` 丢给一个工作队列慢慢做。

这个「能立即注入就立即注入」是 irqfd 的关键 —— 它让 host 侧 `eventfd_signal` 的开销几乎等于一次虚拟中断投递，不需要 QEMU 参与。

`irqfd->irq_entry` 读的时候用 seqcount 保护，因为中断路由表可以被 `KVM_SET_GSI_ROUTING` 并发修改。

## 27.7 vhost：把数据面搬进内核

到上一节为止，kick 和 notify 都在内核里，但**读 avail 环、处理请求、写 used 环**这三步还在 QEMU 里。vhost 把这三步也搬进内核。

QEMU 通过 `/dev/vhost-net` 之类的字符设备，把两个 eventfd 交给内核：

```c
// drivers/vhost/vhost.c:2269-2291
	case VHOST_SET_VRING_KICK:
		if (copy_from_user(&f, argp, sizeof f)) {
			r = -EFAULT;
			break;
		}
		eventfp = f.fd == VHOST_FILE_UNBIND ? NULL : eventfd_fget(f.fd);
		if (IS_ERR(eventfp)) {
			r = PTR_ERR(eventfp);
			break;
		}
		if (eventfp != vq->kick) {
			pollstop = (filep = vq->kick) != NULL;
			pollstart = (vq->kick = eventfp) != NULL;
		} else
			filep = eventfp;
		break;
	case VHOST_SET_VRING_CALL:
		if (copy_from_user(&f, argp, sizeof f)) {
			r = -EFAULT;
			break;
		}
		ctx = f.fd == VHOST_FILE_UNBIND ? NULL : eventfd_ctx_fdget(f.fd);
		if (IS_ERR(ctx)) {
```

`VHOST_SET_VRING_KICK` 给的是「guest 敲门铃时那个 eventfd」，`VHOST_SET_VRING_CALL` 给的是「我处理完了要通知 guest 时那个 eventfd」。正好对应 27.5 和 27.6 两半，只是这次等待者从 QEMU 换成了内核里的 vhost 线程。

内核把 kick eventfd 挂到 poll 上：

```c
// drivers/vhost/vhost.c:197-209
void vhost_poll_init(struct vhost_poll *poll, vhost_work_fn_t fn,
		     __poll_t mask, struct vhost_dev *dev,
		     struct vhost_virtqueue *vq)
{
	init_waitqueue_func_entry(&poll->wait, vhost_poll_wakeup);
	init_poll_funcptr(&poll->table, vhost_poll_func);
	poll->mask = mask;
	poll->dev = dev;
	poll->wqh = NULL;
	poll->vq = vq;

	vhost_work_init(&poll->work, fn);
}
```

`fn` 是设备相关的回调，vhost-net 里是：

```c
// drivers/vhost/net.c:1306-1321
static void handle_tx_kick(struct vhost_work *work)
{
	struct vhost_virtqueue *vq = container_of(work, struct vhost_virtqueue,
						  poll.work);
	struct vhost_net *net = container_of(vq->dev, struct vhost_net, dev);

	handle_tx(net);
}

static void handle_rx_kick(struct vhost_work *work)
{
	struct vhost_virtqueue *vq = container_of(work, struct vhost_virtqueue,
						  poll.work);
	struct vhost_net *net = container_of(vq->dev, struct vhost_net, dev);

	handle_rx(net);
```

（两个 handler 挂在 `drivers/vhost/net.c:vhost_net_open` 那一行。）

处理完之后通知 guest：

```c
// drivers/vhost/vhost.c:3267-3320
static bool vhost_notify(struct vhost_dev *dev, struct vhost_virtqueue *vq)
{
	__u16 old, new;
	__virtio16 event;
	bool v;
	/* Flush out used index updates. This is paired
	 * with the barrier that the Guest executes when enabling
	 * interrupts. */
	smp_mb();

	if (vhost_has_feature(vq, VIRTIO_F_NOTIFY_ON_EMPTY) &&
	    unlikely(vq->avail_idx == vq->last_avail_idx))
		return true;

	if (!vhost_has_feature(vq, VIRTIO_RING_F_EVENT_IDX)) {
		__virtio16 flags;
		if (vhost_get_avail_flags(vq, &flags)) {
			vq_err(vq, "Failed to get flags");
			return true;
		}
		return !(flags & cpu_to_vhost16(vq, VRING_AVAIL_F_NO_INTERRUPT));
	}
	old = vq->signalled_used;
	v = vq->signalled_used_valid;
	new = vq->signalled_used = vq->last_used_idx;
	vq->signalled_used_valid = true;

	if (unlikely(!v))
		return true;

	if (vhost_get_used_event(vq, &event)) {
		vq_err(vq, "Failed to get used event idx");
		return true;
	}
	return vring_need_event(vhost16_to_cpu(vq, event), new, old);
}

/* This actually signals the guest, using eventfd. */
void vhost_signal(struct vhost_dev *dev, struct vhost_virtqueue *vq)
{
	/* Signal the Guest tell them we used something up. */
	if (vq->call_ctx.ctx && vhost_notify(dev, vq))
		eventfd_signal(vq->call_ctx.ctx);
}
EXPORT_SYMBOL_GPL(vhost_signal);

/* And here's the combo meal deal.  Supersize me! */
void vhost_add_used_and_signal(struct vhost_dev *dev,
			       struct vhost_virtqueue *vq,
			       unsigned int head, int len)
{
	vhost_add_used(vq, head, len);
	vhost_signal(dev, vq);
}
```

`vhost_notify` 是 `virtqueue_kick_prepare_split` 的镜像 —— 同一套 `EVENT_IDX` / `NO_INTERRUPT` 判断，只是方向相反。注意 `vhost_notify` 的返回值是「要不要通知」，它把判断和动作分开了：`vhost_signal` 才真正 `eventfd_signal`。

`VIRTIO_F_NOTIFY_ON_EMPTY` 那条是「环空了就通知」—— 收包场景下，guest 只有在没缓冲可用了才需要被叫醒。

**vhost-user** 走的是同一个思路但换了位置：数据面还是在内核之外（一个独立的 DPDK 进程，比如 DPDK 那一站讲的那种），但 vring 的内存直接 mmap 共享给它，kick/call 通过 eventfd 直接对接，QEMU 完全退出数据路径。差别在于：vhost 只能做内核里已经实现了的设备（net、scsi、vsock），vhost-user 可以做任意设备。

三条路径的代价对比：

| | 纯 QEMU | vhost | vhost-user |
| --- | --- | --- | --- |
| 数据面在哪 | QEMU 进程 | 内核 vhost 线程 | 独立的 DPDK 进程 |
| 一次请求的上下文切换 | 2 次（KVM→QEMU→KVM） | 0 次 | 0 次 |
| 设备种类 | 任意 | net / scsi / vsock | 任意 |
| 内存拷贝 | 通常 1 次 | 通常 0 次（零拷贝） | 0 次 |
| 调试难度 | 低 | 中 | 高 |

## 27.8 vCPU 线程怎么被调度：halt-polling

设备讲完了，另一半是 vCPU 自己。

第 25.3 节说过 vCPU 就是 QEMU 的一个线程。这个线程在 guest 执行 `hlt` 之后会做什么？最朴素的做法是 `schedule()` 让出 CPU，等中断来了再被唤醒。但一次 block + wakeup 的代价是几微秒 —— 如果 guest 只是短暂空闲（比如等一个很快的 I/O），这点开销比省下的 CPU 时间还贵。

halt-polling 就是「先原地转一会儿，转不到再真睡」：

```c
// virt/kvm/kvm_main.c:81-98
unsigned int __read_mostly halt_poll_ns = KVM_HALT_POLL_NS_DEFAULT;
module_param(halt_poll_ns, uint, 0644);
EXPORT_SYMBOL_FOR_KVM_INTERNAL(halt_poll_ns);

/* Default doubles per-vcpu halt_poll_ns. */
unsigned int __read_mostly halt_poll_ns_grow = 2;
module_param(halt_poll_ns_grow, uint, 0644);
EXPORT_SYMBOL_FOR_KVM_INTERNAL(halt_poll_ns_grow);

/* The start value to grow halt_poll_ns from */
unsigned int __read_mostly halt_poll_ns_grow_start = 10000; /* 10us */
module_param(halt_poll_ns_grow_start, uint, 0644);
EXPORT_SYMBOL_FOR_KVM_INTERNAL(halt_poll_ns_grow_start);

/* Default halves per-vcpu halt_poll_ns. */
unsigned int __read_mostly halt_poll_ns_shrink = 2;
module_param(halt_poll_ns_shrink, uint, 0644);
EXPORT_SYMBOL_FOR_KVM_INTERNAL(halt_poll_ns_shrink);
```

四个参数：全局上限、每次翻倍、从 10us 起步、每次减半。`halt_poll_ns = 0` 就彻底关掉 halt-polling。

主逻辑：

```c
// virt/kvm/kvm_main.c:3822-3848
void kvm_vcpu_halt(struct kvm_vcpu *vcpu)
{
	unsigned int max_halt_poll_ns = kvm_vcpu_max_halt_poll_ns(vcpu);
	bool halt_poll_allowed = !kvm_arch_no_poll(vcpu);
	ktime_t start, cur, poll_end;
	bool waited = false;
	bool do_halt_poll;
	u64 halt_ns;

	if (vcpu->halt_poll_ns > max_halt_poll_ns)
		vcpu->halt_poll_ns = max_halt_poll_ns;

	do_halt_poll = halt_poll_allowed && vcpu->halt_poll_ns;

	start = cur = poll_end = ktime_get();
	if (do_halt_poll) {
		ktime_t stop = ktime_add_ns(start, vcpu->halt_poll_ns);

		do {
			if (kvm_vcpu_check_block(vcpu) < 0)
				goto out;
			cpu_relax();
			poll_end = cur = ktime_get();
		} while (kvm_vcpu_can_poll(cur, stop));
	}

	waited = kvm_vcpu_block(vcpu);
```

那个 `do-while` 循环就是 halt-polling 本体：`cpu_relax()`（一条 `pause` 指令）空转，每轮检查一次「有没有东西要我处理」。有的话直接 `goto out` 回到 guest，**完全不 block**。

`kvm_vcpu_check_block` 是判断「我现在能不能睡」：

```c
// virt/kvm/kvm_main.c:3719-3737
static int kvm_vcpu_check_block(struct kvm_vcpu *vcpu)
{
	int ret = -EINTR;
	int idx = srcu_read_lock(&vcpu->kvm->srcu);

	if (kvm_arch_vcpu_runnable(vcpu))
		goto out;
	if (kvm_cpu_has_pending_timer(vcpu))
		goto out;
	if (signal_pending(current))
		goto out;
	if (kvm_check_request(KVM_REQ_UNBLOCK, vcpu))
		goto out;

	ret = 0;
out:
	srcu_read_unlock(&vcpu->kvm->srcu, idx);
	return ret;
}
```

四个条件里只要有一个成立就不能睡：vCPU 又有活干了、有待注入的定时器、线程收到了信号、有别的 vCPU 请求唤醒它。返回 `-EINTR` 表示「别等了」。

真睡走 `kvm_vcpu_block`：

```c
// virt/kvm/kvm_main.c:3744-3771
bool kvm_vcpu_block(struct kvm_vcpu *vcpu)
{
	struct rcuwait *wait = kvm_arch_vcpu_get_wait(vcpu);
	bool waited = false;

	vcpu->stat.generic.blocking = 1;

	preempt_disable();
	kvm_arch_vcpu_blocking(vcpu);
	prepare_to_rcuwait(wait);
	preempt_enable();

	for (;;) {
		set_current_state(TASK_INTERRUPTIBLE);

		if (kvm_vcpu_check_block(vcpu) < 0)
			break;

		waited = true;
		schedule();
	}

	preempt_disable();
	finish_rcuwait(wait);
	kvm_arch_vcpu_unblocking(vcpu);
	preempt_enable();

	vcpu->stat.generic.blocking = 0;
```

这是标准的 `TASK_INTERRUPTIBLE` + `schedule()` 循环，用 `rcuwait` 做等待队列（比 `wait_queue_head_t` 轻）。

回到 `kvm_vcpu_halt` 的后半段，是自适应调整：

```c
// virt/kvm/kvm_main.c:3857-3892
out:
	/* The total time the vCPU was "halted", including polling time. */
	halt_ns = ktime_to_ns(cur) - ktime_to_ns(start);

	/*
	 * Note, halt-polling is considered successful so long as the vCPU was
	 * never actually scheduled out, i.e. even if the wake event arrived
	 * after of the halt-polling loop itself, but before the full wait.
	 */
	if (do_halt_poll)
		update_halt_poll_stats(vcpu, start, poll_end, !waited);

	if (halt_poll_allowed) {
		/* Recompute the max halt poll time in case it changed. */
		max_halt_poll_ns = kvm_vcpu_max_halt_poll_ns(vcpu);

		if (!vcpu_valid_wakeup(vcpu)) {
			shrink_halt_poll_ns(vcpu);
		} else if (max_halt_poll_ns) {
			if (halt_ns <= vcpu->halt_poll_ns)
				;
			/* we had a long block, shrink polling */
			else if (vcpu->halt_poll_ns &&
				 halt_ns > max_halt_poll_ns)
				shrink_halt_poll_ns(vcpu);
			/* we had a short halt and our poll time is too small */
			else if (vcpu->halt_poll_ns < max_halt_poll_ns &&
				 halt_ns < max_halt_poll_ns)
				grow_halt_poll_ns(vcpu);
		} else {
			vcpu->halt_poll_ns = 0;
		}
	}

	trace_kvm_vcpu_wakeup(halt_ns, waited, vcpu_valid_wakeup(vcpu));
}
```

调参规则是一句话：**猜对了就加倍，猜错了就减半**。`halt_ns` 是这次从开始 halt 到被唤醒的总时间。短于当前 polling 时间说明「这次要是多转一会儿就不用睡了」，于是 `grow`；长于上限说明「转了也白转」，于是 `shrink`。

代价与收益要一起看：halt-polling 期间这个物理核被这个 vCPU 占着（`cpu_relax` 不让出 CPU），所以 vCPU 数量超过物理核时会互相抢。KVM 用 `kvm_vcpu_max_halt_poll_ns` 按「同一时刻有多少 vCPU 在 polling」动态压上限，vCPU 多了就把 polling 时间压短。

`halt_poll_ns` 是每个 vCPU 的独立状态（`vcpu->halt_poll_ns`），所以不同负载的 vCPU 会自己收敛到不同的值。

## 27.9 PAUSE-loop exiting

guest 里的自旋锁是另一个问题。vCPU A 拿着锁被抢占了，vCPU B 在另一个物理核上自旋等这把锁 —— 典型的 lock holder preemption。B 越转越久，A 却拿不到 CPU。

Intel 的 PLE（pause-loop exiting）就是硬件帮忙检测「你在 PAUSE 循环里转太久了」：

```c
// arch/x86/kvm/vmx/vmx.c:184-198
 * These 2 parameters are used to config the controls for Pause-Loop Exiting:
 * ple_gap:    upper bound on the amount of time between two successive
 *             executions of PAUSE in a loop. Also indicate if ple enabled.
 *             According to test, this time is usually smaller than 128 cycles.
 * ple_window: upper bound on the amount of time a guest is allowed to execute
 *             in a PAUSE loop. Tests indicate that most spinlocks are held for
 *             less than 2^12 cycles
 * Time is measured based on a counter that runs at the same rate as the TSC,
 * refer SDM volume 3b section 21.6.13 & 22.1.3.
 */
static unsigned int ple_gap = KVM_DEFAULT_PLE_GAP;
module_param(ple_gap, uint, 0444);

static unsigned int ple_window = KVM_VMX_DEFAULT_PLE_WINDOW;
module_param(ple_window, uint, 0444);
```

两个阈值：`ple_gap` 是「两次 PAUSE 之间隔多久算你在自旋」（实测通常小于 128 个周期），`ple_window` 是「允许你在 PAUSE 循环里转多久」（实测大部分自旋锁持有时间小于 2^12 个周期）。

两个都写到 VMCS 的 `PLE_GAP`（`arch/x86/include/asm/vmx.h:vmcs_field`）和 `PLE_WINDOW`字段里。硬件计数，超了就报 `EXIT_REASON_PAUSE_INSTRUCTION` 退出。

退出之后：

```c
// arch/x86/kvm/vmx/vmx.c:6126-6144（节选）
static int handle_pause(struct kvm_vcpu *vcpu)
{
	if (!kvm_pause_in_guest(vcpu->kvm))
		grow_ple_window(vcpu);

	/*
	 * Intel sdm vol3 ch-25.1.3 says: The "PAUSE-loop exiting"
	 * VM-exit control is ignored if CPL > 0. OTOH, KVM
	 * never set PAUSE_EXITING and just set PLE if supported,
	 * so the vcpu must be CPL=0 if it gets a PAUSE exit.
	 */
	kvm_vcpu_on_spin(vcpu, true);
	return kvm_skip_emulated_instruction(vcpu);
```

两件事：把窗口放大（下次允许转更久，`.19` 节讲的自适应），然后 `kvm_vcpu_on_spin` —— 试着把 CPU 让给别的 vCPU。

注释里那个 CPL 的说明值得注意：PLE 只在 CPL=0 时生效，所以能收到 PAUSE exit 说明这个 vCPU 在内核态自旋。这正好符合 lock holder preemption 的场景。

窗口的调整：

```c
// arch/x86/kvm/vmx/vmx.c:1481-1510
static void grow_ple_window(struct kvm_vcpu *vcpu)
{
	struct vcpu_vmx *vmx = to_vmx(vcpu);
	unsigned int old = vmx->ple_window;

	vmx->ple_window = __grow_ple_window(old, ple_window,
					    ple_window_grow,
					    ple_window_max);

	if (vmx->ple_window != old) {
		vmx->ple_window_dirty = true;
		trace_kvm_ple_window_update(vcpu->vcpu_id,
					    vmx->ple_window, old);
	}
}

static void shrink_ple_window(struct kvm_vcpu *vcpu)
{
	struct vcpu_vmx *vmx = to_vmx(vcpu);
	unsigned int old = vmx->ple_window;

	vmx->ple_window = __shrink_ple_window(old, ple_window,
					      ple_window_shrink,
					      ple_window);

	if (vmx->ple_window != old) {
		vmx->ple_window_dirty = true;
		trace_kvm_ple_window_update(vcpu->vcpu_id,
					    vmx->ple_window, old);
	}
```

和 halt-polling 一样是「加倍 / 减半」，只是这里由 `handle_pause` 里的 `kvm_vcpu_on_spin` 成功与否来驱动。`vmx->ple_window_dirty = true` 标记它需要重写 VMCS —— 真正写是在下次进 guest 之前。

## 27.10 定向让出

`kvm_vcpu_on_spin` 是 PLE 和 halt-polling 都会调的公共出口：

```c
// virt/kvm/kvm_main.c:4061-4129
void kvm_vcpu_on_spin(struct kvm_vcpu *me, bool yield_to_kernel_mode)
{
	int nr_vcpus, start, i, idx, yielded;
	struct kvm *kvm = me->kvm;
	struct kvm_vcpu *vcpu;
	int try = 3;

	nr_vcpus = atomic_read(&kvm->online_vcpus);
	if (nr_vcpus < 2)
		return;

	/* Pairs with the smp_wmb() in kvm_vm_ioctl_create_vcpu(). */
	smp_rmb();

	kvm_vcpu_set_in_spin_loop(me, true);

	/*
	 * The current vCPU ("me") is spinning in kernel mode, i.e. is likely
	 * waiting for a resource to become available.  Attempt to yield to a
	 * vCPU that is runnable, but not currently running, e.g. because the
	 * vCPU was preempted by a higher priority task.  With luck, the vCPU
	 * that was preempted is holding a lock or some other resource that the
	 * current vCPU is waiting to acquire, and yielding to the other vCPU
	 * will allow it to make forward progress and release the lock (or kick
	 * the spinning vCPU, etc).
	 *
	 * Since KVM has no insight into what exactly the guest is doing,
	 * approximate a round-robin selection by iterating over all vCPUs,
	 * starting at the last boosted vCPU.  I.e. if N=kvm->last_boosted_vcpu,
	 * iterate over vCPU[N+1]..vCPU[N-1], wrapping as needed.
	 *
	 * Note, this is inherently racy, e.g. if multiple vCPUs are spinning,
	 * they may all try to yield to the same vCPU(s).  But as above, this
	 * is all best effort due to KVM's lack of visibility into the guest.
	 */
	start = READ_ONCE(kvm->last_boosted_vcpu) + 1;
	for (i = 0; i < nr_vcpus; i++) {
		idx = (start + i) % nr_vcpus;
		if (idx == me->vcpu_idx)
			continue;

		vcpu = xa_load(&kvm->vcpu_array, idx);
		if (!READ_ONCE(vcpu->ready))
			continue;
		if (kvm_vcpu_is_blocking(vcpu) && !vcpu_dy_runnable(vcpu))
			continue;

		/*
		 * Treat the target vCPU as being in-kernel if it has a pending
		 * interrupt, as the vCPU trying to yield may be spinning
		 * waiting on IPI delivery, i.e. the target vCPU is in-kernel
		 * for the purposes of directed yield.
		 */
		if (READ_ONCE(vcpu->preempted) && yield_to_kernel_mode &&
		    !kvm_arch_dy_has_pending_interrupt(vcpu) &&
		    !kvm_arch_vcpu_preempted_in_kernel(vcpu))
			continue;

		if (!kvm_vcpu_eligible_for_directed_yield(vcpu))
			continue;

		yielded = kvm_vcpu_yield_to(vcpu);
		if (yielded > 0) {
			WRITE_ONCE(kvm->last_boosted_vcpu, idx);
			break;
		} else if (yielded < 0 && !--try) {
			break;
		}
	}
```

逻辑是从上次成功的那个 vCPU 开始轮询，找一个「可运行但当前没在跑」的 vCPU（很可能是被抢占的），把 CPU 让给它。注释里那句 `KVM has no insight into what exactly the guest is doing` 是整个机制的诚实声明：KVM 不知道 guest 在等什么，只能猜。

筛选条件有三层：必须 ready、不能在 block（除非它有定向让出的资格）、如果它被抢占了而且不在内核态就跳过（内核态才可能拿着锁）。

`try = 3` 限制失败次数 —— `kvm_vcpu_yield_to` 返回负数表示目标已经不在 CPU 上或者状态不对，连试三次都不行就放弃。

真正让出的动作：

```c
// virt/kvm/kvm_main.c:3960-3979
int kvm_vcpu_yield_to(struct kvm_vcpu *target)
{
	struct task_struct *task = NULL;
	int ret;

	if (!read_trylock(&target->pid_lock))
		return 0;

	if (target->pid)
		task = get_pid_task(target->pid, PIDTYPE_PID);

	read_unlock(&target->pid_lock);

	if (!task)
		return 0;
	ret = yield_to(task, 1);
	put_task_struct(task);

	return ret;
}
```

`target->pid` 就是第 25.3 节那个字段 —— vCPU 和线程的绑定关系在这里第一次被真正用上。`yield_to(task, 1)` 是调度器的接口：把 CPU 让给这个任务，必要时提升它的优先级。

`read_trylock(&target->pid_lock)` 失败就返回 0（不阻塞），因为这是在自旋路径上，不能等。

## 27.11 preempted 通知

定向让出要求 KVM 知道「哪个 vCPU 被抢占了」。第 25.4 节的 `preempt_notifier_register` 就是为这个准备的 —— vCPU 线程被调度器换出时，KVM 会收到通知。

更妙的是把这个信息**告诉 guest**。guest 里的自旋锁实现（`osq_lock`、MCS 锁）如果知道「我等的那个 vCPU 被抢占了」，可以直接睡下去而不是继续转：

```c
// arch/x86/kvm/x86.c:2626-2671
static void kvm_steal_time_set_preempted(struct kvm_vcpu *vcpu)
{
	struct gfn_to_hva_cache *ghc = &vcpu->arch.st.cache;
	struct kvm_steal_time __user *st;
	struct kvm_memslots *slots;
	static const u8 preempted = KVM_VCPU_PREEMPTED;
	gpa_t gpa = vcpu->arch.st.msr_val & KVM_STEAL_VALID_BITS;

	/*
	 * The vCPU can be marked preempted if and only if the VM-Exit was on
	 * an instruction boundary and will not trigger guest emulation of any
	 * kind (see vcpu_run).  Vendor specific code controls (conservatively)
	 * when this is true, for example allowing the vCPU to be marked
	 * preempted if and only if the VM-Exit was due to a host interrupt.
	 */
	if (!vcpu->arch.at_instruction_boundary) {
		vcpu->stat.preemption_other++;
		return;
	}

	vcpu->stat.preemption_reported++;
	if (!(vcpu->arch.st.msr_val & KVM_MSR_ENABLED))
		return;

	if (vcpu->arch.st.preempted)
		return;

	/* This happens on process exit */
	if (unlikely(current->mm != vcpu->kvm->mm))
		return;

	slots = kvm_memslots(vcpu->kvm);

	if (unlikely(slots->generation != ghc->generation ||
		     gpa != ghc->gpa ||
		     kvm_is_error_hva(ghc->hva) || !ghc->memslot))
		return;

	st = (struct kvm_steal_time __user *)ghc->hva;
	BUILD_BUG_ON(sizeof(st->preempted) != sizeof(preempted));

	if (!copy_to_user_nofault(&st->preempted, &preempted, sizeof(preempted)))
		vcpu->arch.st.preempted = KVM_VCPU_PREEMPTED;

	mark_page_dirty_in_slot(vcpu->kvm, ghc->memslot, gpa_to_gfn(ghc->gpa));
}
```

写的是 guest 的 **steal time 结构体**（`MSR_KVM_STEAL_TIME` 指向的一块 guest 内存）里的一个字节 `preempted`。guest 的 `pvqspinlock` 读到这个字节就改变策略。

`vcpu->arch.at_instruction_boundary` 这个判断很关键：只有退出发生在指令边界上、且不会触发指令模拟时，才能安全地标记「被抢占」。否则 guest 可能正执行到一半，你告诉它「你被抢占了」会误导它的锁实现。

调用点在 `vcpu_put` 里：

```c
// arch/x86/kvm/x86.c:2673-2700
void kvm_arch_vcpu_put(struct kvm_vcpu *vcpu)
{
	int idx;

	if (vcpu->preempted) {
		/*
		 * Assume protected guests are in-kernel.  Inefficient yielding
		 * due to false positives is preferable to never yielding due
		 * to false negatives.
		 */
		vcpu->arch.preempted_in_kernel = vcpu->arch.guest_state_protected ||
						 !kvm_x86_call(get_cpl_no_cache)(vcpu);

		/*
		 * Take the srcu lock as memslots will be accessed to check the gfn
		 * cache generation against the memslots generation.
		 */
		idx = srcu_read_lock(&vcpu->kvm->srcu);
		if (kvm_xen_msr_enabled(vcpu->kvm))
			kvm_xen_runstate_set_preempted(vcpu);
		else
			kvm_steal_time_set_preempted(vcpu);
		srcu_read_unlock(&vcpu->kvm->srcu, idx);
	}

	kvm_x86_call(vcpu_put)(vcpu);
	vcpu->arch.last_host_tsc = rdtsc();
}
```

`vcpu->preempted` 由 preempt notifier 置位。`preempted_in_kernel` 是给第 27.10 节那个筛选条件用的：只有「被抢占时在内核态」的 vCPU 才值得定向让出。

`copy_to_user_nofault` 用的是 nofault 版本 —— 写失败（guest 内存被换出）就直接放弃，不能在这里触发缺页。

观察这几个机制的统计：

```console
$ perf kvm stat live -p $(pgrep -f qemu-system-x86_64 | head -1)
$ cat /sys/kernel/debug/kvm/<pid>-<fd>/vcpu0/stats
```

`halt_wait_ns` / `halt_poll_success_ns` / `halt_poll_fail_ns` 告诉你 halt-polling 猜对还是猜错；`preemption_reported` / `preemption_other` 告诉你 preempted 通知发出去多少、因为不在指令边界被丢掉多少。

## 27.12 四套机制的分工

把后半部分放在一起，四套机制各管一段：

| 机制 | 解决什么 | 触发者 | 代价 |
| --- | --- | --- | --- |
| halt-polling | 短暂空闲时不值得 block | guest `hlt` | 占着物理核空转 |
| PLE | lock holder 被抢占 | 硬件检测到 PAUSE 循环超窗 | 一次 VM exit |
| 定向让出 | 知道该让给谁 | PLE / halt-polling 路径上的 `kvm_vcpu_on_spin` | 一次调度器 `yield_to` |
| preempted 通知 | 让 guest 自己别转了 | 调度器 preempt notifier | 一次写 guest 内存 |

它们是叠在一起的：guest `hlt` → halt-polling 空转 → 没等到 → 定向让出 → 真 block；guest 自旋 → PLE 超窗退出 → 窗口放大 + 定向让出 → 写 preempted 标记让 guest 改用睡眠锁。

一条经验：**vCPU 数量超过物理核时，这四套机制才真正开始干活**。vCPU 数量少于物理核时几乎没有抢占，halt-polling 猜对的概率很高，整套东西的收益有限。

## 27.13 v7.4 相对老文章的改动

| 老文章里通常这么写 | 现在（本树 `v7.4.0-rc3`）实际是 |
| --- | --- |
| virtio feature 协商读 `device_feature` 一个 32 位寄存器 | modern 接口用 `device_feature_select` 分页读 64 位（`vp_modern_get_extended_features`），协商走 `dev->features_array[]` |
| 门铃写一个固定的偏移 | 偏移 = `queue_notify_off * notify_offset_multiplier`，`notify_offset_multiplier` 由设备 capability 给（`vp_modern_map_vq_notify`） |
| kick 只有一个 `virtqueue_kick()` | 拆成 `virtqueue_kick_prepare()` / `virtqueue_notify()`，前者要串行、后者不用 |
| ioeventfd 注册用 `kzalloc(sizeof(*p))` | 用 `kzalloc_obj(*p, GFP_KERNEL_ACCOUNT)`，带内存记账 |
| `vring_interrupt` 直接调 callback | 先 `more_used()` 判空、`CONFIG_VIRTIO_HARDEN_NOTIFICATION` 下检查 DRIVER_OK 之前不应有中断 |
| PLE 窗口固定 | 每个 vCPU 独立自适应，`ple_window_grow` / `ple_window_shrink` / `ple_window_max` 三个模块参数 |
| 定向让出遍历 `kvm->vcpus[]` 数组 | vCPU 存在 xarray（`kvm->vcpu_array`）里，`xa_load` 取值 |
| preempted 通知只写 `steal_time.preempted` | 增加了 `preempted_in_kernel`（CPL 判定）给定向让出用，并区分 `preemption_reported` / `preemption_other` 两个统计 |

## 27.14 下一章

L12 到这里就结束了。三篇连起来是一条完整的链：第 25 篇是主循环（指令 → exit → 分派），第 26 篇是内存那一层（GPA → HPA），这一篇是设备与调度（virtio + vCPU 线程）。

这条链的终点是网络。virtio-net 是 vhost 最常用的设备，而 vhost-net 的报文最终还是要走 host 的协议栈 —— 那就是 `netfilter` 的钩子和 `conntrack` 的地盘：一次 `sendmsg` 出来，一个包要穿过几个钩子点、怎么被 conntrack 记住、状态怎么影响它能不能通过。

那是 L13 的第一篇。

下一篇：[28 netfilter 钩子与 conntrack](../../L13-network-datapath/learning-path/28-netfilter钩子与conntrack.md)
