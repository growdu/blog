---
description: "一次 GPU 任务怎么从 ioctl 变成 GPU 能吃的命令包：AMDGPU_CS 的两趟解析、ring buffer 与 doorbell、PACKET3 与虚拟地址、drm_sched 排队、fence signal 与用户态等待，行号基于 v7.4 树。"
---

# G4 命令提交与调度：一次 GPU 任务是怎么下发的

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：`DRM_IOCTL_AMDGPU_CS` 的 uapi 结构与 chunk 分类、`amdgpu_cs_pass1`/`pass2` 两趟解析的真实分工、`struct amdgpu_ring` 的 rptr/wptr 与 GTT 里的 ring 内存、doorbell 写的是写指针、PACKET3 包头与 `PACKET3_INDIRECT_BUFFER`、虚拟地址到 GPU 页表的翻译、`drm_sched` 的 entity/rq/job 三层与依赖 fence 登记、`run_job` 回调到 `amdgpu_ib_schedule`、中断路径到 `dma_fence_signal`、用户态 `WAIT_CS`/`sync_file` 等待、KFD 的 AQL 与 PM4 队列，以及一页排查手册。 | 2026-12-06 |

> 目标：把「用户态交出一段活」到「GPU 真的把它算完并且通知回来」这整条链路拆到
> 函数、结构体字段和硬件寄存器这一层。读完你应该能回答：
>
> - 一次 `AMDGPU_CS` ioctl 到底在 CPU 上做了哪几趟遍历？为什么必须分两趟？
> - ring buffer 在显存还是内存里？`wptr` 和 `rptr` 分别归谁写？doorbell 里躺的是哪一个？
> - 命令包里写的地址是物理地址还是虚拟地址？谁来翻译？
> - 一个 job 从进队列到被 GPU 吃下去，中间被谁挡着？依赖 fence 在哪一步登记？
> - 「完成通知」是怎么从硬件走回用户态的？signal 端和 wait 端分别在哪？
>
> 本文所有行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`，
> `git describe` 为 `v7.4-rc3-149-g666539eecdf4`）。
> 上一篇讲 GPU 页表；这一篇接着讲「命令怎么进 GPU、GPU 怎么回话」。

## G4.1 全景：一次提交要闯过几道关

这一篇涉及的文件横跨三块：`amdgpu/`（AMDGPU 驱动本体）、`scheduler/`（DRM 通用调度器）、
`amdkfd/`（HSA 计算队列）。先把全景摊开，后面每节再往里钻。链路很长，分三张图摆。

第一张是「提交」这一段：用户态的一次 ioctl 进来，内核把 chunk 解析、校验、
锁定页表、登记依赖，最后把 job 交给调度器。

```mermaid
flowchart TD
    A["用户态 libdrm<br/>ioctl(DRM_IOCTL_AMDGPU_CS)<br/>include/uapi/drm/amdgpu_drm.h:68"] --> B["amdgpu_cs_ioctl<br/>drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c:1443"]
    B --> C["amdgpu_cs_pass1<br/>amdgpu_cs.c:185<br/>拷 chunk、校验、定 gang"]
    C --> D["amdgpu_cs_pass2<br/>amdgpu_cs.c:639<br/>语义解释：IB、依赖、syncobj"]
    D --> E["amdgpu_cs_parser_bos<br/>amdgpu_cs.c:884<br/>BO 迁移与页表锁定"]
    E --> F["amdgpu_cs_patch_ibs<br/>amdgpu_cs.c:1047<br/>把 IB 的 dword 搬进内核缓冲"]
    F --> G["amdgpu_cs_vm_handling<br/>amdgpu_cs.c:1121<br/>amdgpu_vm_update_pdes"]
    G --> H["amdgpu_cs_sync_rings<br/>amdgpu_cs.c:1219<br/>登记依赖 fence"]
```

第二张是「下发」这一段：job 被调度器取出来，amdgpu 把它写进 ring。

```mermaid
flowchart TD
    I["amdgpu_cs_submit<br/>amdgpu_cs.c:1296<br/>drm_sched_job_arm"] --> J["drm_sched_entity_push_job<br/>drivers/gpu/drm/scheduler/sched_entity.c:619"]
    J --> K["drm_sched_run_job_work<br/>drivers/gpu/drm/scheduler/sched_main.c:1014"]
    K --> L["amdgpu_job_run<br/>drivers/gpu/drm/amd/amdgpu/amdgpu_job.c:424"]
    L --> M["amdgpu_ib_schedule<br/>drivers/gpu/drm/amd/amdgpu/amdgpu_ib.c:120"]
    M --> N["amdgpu_ring_alloc<br/>amdgpu_ring.c:86<br/>预留 ring 空间"]
    N --> O["amdgpu_ring_emit_ib<br/>gfx_v12_0.c:4528<br/>写 PACKET3_INDIRECT_BUFFER"]
    O --> P["amdgpu_ring_commit<br/>amdgpu_ring.c:154<br/>mb() + set_wptr"]
```

第三张是「回话」这一段：敲完 doorbell 之后，GPU 执行、中断、fence 信号一路回到用户态。

```mermaid
flowchart TD
    Q["doorbell!<br/>gfx_v12_0.c:4467<br/>WDOORBELL64(wptr)"] --> R["GPU 取包执行"]
    R --> S["中断<br/>amdgpu_irq_handler<br/>amdgpu_irq.c:235"]
    S --> T["amdgpu_fence_process<br/>amdgpu_fence.c:207"]
    T --> U["dma_fence_signal<br/>amdgpu_fence.c:243"]
    U --> V["用户态 dma_fence_wait<br/>DRM_IOCTL_AMDGPU_WAIT_CS<br/>amdgpu_cs.c:1526"]
```

这三张图要盯住三处「换手」：

1. **用户态 → 内核态**：`amdgpu_cs_ioctl`（`drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c:amdgpu_cs_ioctl`）。
   这是唯一一次系统调用。后面 11.2–11.3 讲的「两趟」全在这一次调用**内部**。
2. **内核态 → 硬件**：`amdgpu_ring_commit`（`drivers/gpu/drm/amd/amdgpu/amdgpu_ring.c:amdgpu_ring_commit`）
   敲 doorbell。这之前的所有工作都只是在内存里搬字节。
3. **硬件 → 内核态 → 用户态**：IRQ → `amdgpu_fence_process` → `dma_fence_signal`
   → 用户态的 `dma_fence_wait` 返回。

## G4.2 用户态的入口：`DRM_IOCTL_AMDGPU_CS`

### G4.2.1 ioctl 与它的参数

ioctl 号定义在 `include/uapi/drm/amdgpu_drm.h:DRM_IOCTL_AMDGPU_CS`：

```c
#define DRM_IOCTL_AMDGPU_CS		DRM_IOWR(DRM_COMMAND_BASE + DRM_AMDGPU_CS, union drm_amdgpu_cs)
```

`DRM_AMDGPU_CS` 是 `0x04`（`include/uapi/drm/amdgpu_drm.h:DRM_AMDGPU_CS`）。驱动侧在
`drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:amdgpu_ioctls_kms` 注册：

```c
	DRM_IOCTL_DEF_DRV(AMDGPU_CS, amdgpu_cs_ioctl, DRM_AUTH|DRM_RENDER_ALLOW),
```

注意 `DRM_IOWR` —— 这个 ioctl 既读用户态参数，又回写结果。

参数是个 union，进出两个不同的结构体：

```c
// include/uapi/drm/amdgpu_drm.h:977-1001
struct drm_amdgpu_cs_chunk {
	__u32		chunk_id;
	__u32		length_dw;
	__u64		chunk_data;
};

struct drm_amdgpu_cs_in {
	/** Rendering context id */
	__u32		ctx_id;
	/**  Handle of resource list associated with CS */
	__u32		bo_list_handle;
	__u32		num_chunks;
	__u32		flags;
	/** this points to __u64 * which point to cs chunks */
	__u64		chunks;
};

struct drm_amdgpu_cs_out {
	__u64 handle;
};

union drm_amdgpu_cs {
	struct drm_amdgpu_cs_in in;
	struct drm_amdgpu_cs_out out;
};
```

`in.chunks` 指向用户空间里一个 `__u64` 数组，每个元素是一个 `struct drm_amdgpu_cs_chunk`
的**用户态地址**。`chunk_data` 又是一个用户态地址，指向该 chunk 的载荷。

`out.handle` 是返回给用户态的「提交句柄」（sequence number），后面用
`DRM_IOCTL_AMDGPU_WAIT_CS` 拿它去等完成。

### G4.2.2 chunk 分类：这棵树里只有九种

```c
// include/uapi/drm/amdgpu_drm.h:966-975
#define AMDGPU_CHUNK_ID_IB		0x01
#define AMDGPU_CHUNK_ID_FENCE		0x02
#define AMDGPU_CHUNK_ID_DEPENDENCIES	0x03
#define AMDGPU_CHUNK_ID_SYNCOBJ_IN      0x04
#define AMDGPU_CHUNK_ID_SYNCOBJ_OUT     0x05
#define AMDGPU_CHUNK_ID_BO_HANDLES      0x06
#define AMDGPU_CHUNK_ID_SCHEDULED_DEPENDENCIES	0x07
#define AMDGPU_CHUNK_ID_SYNCOBJ_TIMELINE_WAIT    0x08
#define AMDGPU_CHUNK_ID_SYNCOBJ_TIMELINE_SIGNAL  0x09
#define AMDGPU_CHUNK_ID_CP_GFX_SHADOW   0x0a
```

> **老文章里的名字在这棵树里已经不存在。** 网上（以及早几年的内核源码）常见的
> `AMDGPU_CS_CHUNK_KERN` / `AMDGPU_CS_CHUNK_IB` / `AMDGPU_CS_CHUNK_IMMEDIATE`
> 在本树里 grep 为空。2023 年那次 AMDGPU 命令提交路径重写把它们全部合并成了
> 上面这套 `AMDGPU_CHUNK_ID_*`。同理，`amdgpu_cs_build_cs`、`amdgpu_cs_copy_chunk`
> 这些函数在本树里也**不存在**——内核不再自己「构造」用户态的命令包。
> 这不是小事：它意味着**命令包的字节是用户态（Mesa）写的，内核只搬运**。
> 详见 11.5。

各 chunk 的语义：

| chunk_id | 载荷结构 | 干什么 |
| --- | --- | --- |
| `AMDGPU_CHUNK_ID_IB` | `struct drm_amdgpu_cs_chunk_ib`（`include/uapi/drm/amdgpu_drm.h:AMDGPU_CHUNK_ID_IB`） | 真正的命令流在哪：GPU 虚拟地址 + 字节数 + 投给哪个 IP/队列 |
| `AMDGPU_CHUNK_ID_FENCE` | `struct drm_amdgpu_cs_chunk_fence` | 用户态自己划一块内存当 fence，GPU 完成后往里写序号 |
| `AMDGPU_CHUNK_ID_DEPENDENCIES` | `struct drm_amdgpu_cs_chunk_dep` | 等别的上下文的 fence |
| `AMDGPU_CHUNK_ID_SYNCOBJ_IN/OUT` | `struct drm_amdgpu_cs_chunk_sem` | syncobj 的等/信号 |
| `AMDGPU_CHUNK_ID_BO_HANDLES` | `struct drm_amdgpu_bo_list_in` | 本次提交要用到的 BO 列表 |
| `AMDGPU_CHUNK_ID_SCHEDULED_DEPENDENCIES` | 同 DEPENDENCIES | 等「已被调度但未完成」的 fence（拿 `s_fence->scheduled`） |
| `AMDGPU_CHUNK_ID_SYNCOBJ_TIMELINE_WAIT/SIGNAL` | `struct drm_amdgpu_cs_chunk_syncobj` | timeline 语义的 syncobj |
| `AMDGPU_CHUNK_ID_CP_GFX_SHADOW` | `struct drm_amdgpu_cs_chunk_cp_gfx_shadow` | GFX 影子寄存器 / CSA / GDS 的虚拟地址 |

IB chunk 的载荷是整个提交的核心：

```c
// include/uapi/drm/amdgpu_drm.h:1031-1045
struct drm_amdgpu_cs_chunk_ib {
	__u32 _pad;
	/** AMDGPU_IB_FLAG_* */
	__u32 flags;
	/** Virtual address to begin IB execution */
	__u64 va_start;
	/** Size of submission */
	__u32 ib_bytes;
	/** HW IP to submit to */
	__u32 ip_type;
	/** HW IP index of the same type to submit to  */
	__u32 ip_instance;
	/** Ring index to submit to */
	__u32 ring;
};
```

`va_start` 是**虚拟地址**——这一点在 11.5 还会再出现，它是理解整条链路的关键。

## G4.3 内核侧的两趟：`amdgpu_cs_pass1` / `amdgpu_cs_pass2`

### G4.3.1 先把「两趟」这件事说准

网上（包括很多讲 AMDGPU 的博客）说的「两趟提交」是这么回事：**第一次** ioctl 让内核算一遍
「你这份命令要占多少 ring 空间」，用户态据此分配缓冲；**第二次** ioctl 再把命令内容
拷进去。这是老内核的做法。

**这棵树里不是这样。** `amdgpu_cs_ioctl` 一次系统调用，内部把 chunk 数组**遍历两遍**：

- 第一遍 `amdgpu_cs_pass1`（`drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c:amdgpu_cs_pass1`）：
  把 chunk 头和载荷从用户态拷进内核、逐个校验、决定这次提交涉及几个 entity、
  分配好 job 结构。
- 第二遍 `amdgpu_cs_pass2`（`drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c:amdgpu_cs_pass2`）：
  按 chunk 类型做**语义处理**——给 IB 分配缓冲、收集依赖 fence、收集 syncobj、
  记录影子寄存器地址。

两趟之间没有再回用户态。所以「用户态与内核两次往返」这个说法在本树里不成立；
真正的工程动机是另外两条，见 11.3.4。

### G4.3.2 第一趟：拷贝与校验

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c:185-212
static int amdgpu_cs_pass1(struct amdgpu_cs_parser *p,
			   union drm_amdgpu_cs *cs)
{
	struct amdgpu_fpriv *fpriv = p->filp->driver_priv;
	unsigned int num_ibs[AMDGPU_CS_GANG_SIZE] = { };
	struct amdgpu_vm *vm = &fpriv->vm;
	uint64_t *chunk_array;
	uint32_t uf_offset = 0;
	size_t size;
	int ret;
	int i;

	if (cs->in.flags)
		return -EINVAL;

	chunk_array = memdup_array_user(u64_to_user_ptr(cs->in.chunks),
					cs->in.num_chunks,
					sizeof(uint64_t));
	if (IS_ERR(chunk_array))
		return PTR_ERR(chunk_array);

	/* parser_fini() walks nchunks chunks, set it once they exist */
	p->chunks = kvmalloc_objs(struct amdgpu_cs_chunk, cs->in.num_chunks);
	if (!p->chunks) {
		ret = -ENOMEM;
		goto free_chunk;
	}
	p->nchunks = cs->in.num_chunks;
```

`memdup_array_user` 先把用户态那个 `__u64` 指针数组整体拷进内核——**用户态的指针数组
从此不再被信任**，后面每一项都用 `u64_to_user_ptr` + `copy_from_user` 重新读。

接着循环里对每个 chunk：`copy_from_user` 读 `struct drm_amdgpu_cs_chunk` 头
（`amdgpu_cs.c:vmemdup_array_user`），`vmemdup_array_user` 读载荷，
然后按 `chunk_id` 分派校验（`amdgpu_cs.c:amdgpu_cs_pass1`）。任何一项不合法就整次提交失败。

这一趟里最有信息量的是 IB chunk 的处理：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c:117-133
static int amdgpu_cs_p1_ib(struct amdgpu_cs_parser *p,
			   struct drm_amdgpu_cs_chunk_ib *chunk_ib,
			   unsigned int *num_ibs)
{
	int r;

	r = amdgpu_cs_job_idx(p, chunk_ib);
	if (r < 0)
		return r;

	if (num_ibs[r] >= amdgpu_ring_max_ibs(chunk_ib->ip_type))
		return -EINVAL;

	++(num_ibs[r]);
	p->gang_leader_idx = r;
	return 0;
}
```

`amdgpu_cs_job_idx`（`amdgpu_cs.c:amdgpu_cs_job_idx`）拿 `ip_type` / `ip_instance` / `ring` 找到
「这条命令要投给哪个 `drm_sched_entity`」，并把 entity 记进 `p->entities[]`。

如果这个 entity 已经在 `p->entities[]` 里，就复用；否则 gang 规模加一。
**gang 的规模、每个 entity 有几条 IB，到这一趟走完才知道。**

一趟的最后按这个统计分配 job（`amdgpu_cs.c:amdgpu_cs_pass1`）：

```c
		r = amdgpu_job_alloc(p->adev, vm, p->entities[i], vm,
				       num_ibs[i], p->filp->client_id,
				       GFP_KERNEL, &p->jobs[i]);
```

### G4.3.3 第二趟：语义解释

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c:639-690
static int amdgpu_cs_pass2(struct amdgpu_cs_parser *p)
{
	unsigned int ce_preempt = 0, de_preempt = 0;
	int i, r;

	for (i = 0; i < p->nchunks; ++i) {
		struct amdgpu_cs_chunk *chunk;

		chunk = &p->chunks[i];

		switch (chunk->chunk_id) {
		case AMDGPU_CHUNK_ID_IB:
			r = amdgpu_cs_p2_ib(p, chunk, &ce_preempt, &de_preempt);
			if (r)
				return r;
			break;
		case AMDGPU_CHUNK_ID_DEPENDENCIES:
		case AMDGPU_CHUNK_ID_SCHEDULED_DEPENDENCIES:
			r = amdgpu_cs_p2_dependencies(p, chunk);
			if (r)
				return r;
			break;
		case AMDGPU_CHUNK_ID_SYNCOBJ_IN:
			r = amdgpu_cs_p2_syncobj_in(p, chunk);
			if (r)
				return r;
			break;
		case AMDGPU_CHUNK_ID_SYNCOBJ_OUT:
			r = amdgpu_cs_p2_syncobj_out(p, chunk);
			if (r)
				return r;
			break;
		case AMDGPU_CHUNK_ID_SYNCOBJ_TIMELINE_WAIT:
			r = amdgpu_cs_p2_syncobj_timeline_wait(p, chunk);
			if (r)
				return r;
			break;
		case AMDGPU_CHUNK_ID_SYNCOBJ_TIMELINE_SIGNAL:
			r = amdgpu_cs_p2_syncobj_timeline_signal(p, chunk);
			if (r)
				return r;
			break;
		case AMDGPU_CHUNK_ID_CP_GFX_SHADOW:
			r = amdgpu_cs_p2_shadow(p, chunk);
			if (r)
				return r;
			break;
		}
	}

	return 0;
}
```

`amdgpu_cs_p2_ib`（`drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c:amdgpu_cs_p2_ib`）做三件事：检查这个 ring 能不能接用户提交

（`ring->no_user_submission`，`drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c:amdgpu_cs_p2_ib`）、检查 IB 长度有没有超出 PACKET3 的表达范围
（`amdgpu_cs_p2_ib`）、
给 IB 分配一块内核缓冲：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c:411-431
	if (chunk_ib->ib_bytes / 4 >
	    amdgpu_cs_ib_packet_size_max_dw(ring->funcs->type))
		return -EINVAL;

	ib = &job->ibs[job->num_ibs++];

	if (chunk_ib->flags & AMDGPU_IB_FLAG_PREAMBLE)
		job->preamble_status |= AMDGPU_PREAMBLE_IB_PRESENT;

	r =  amdgpu_ib_get(p->adev, vm, ring->funcs->parse_cs ?
			   chunk_ib->ib_bytes : 0,
			   AMDGPU_IB_POOL_DELAYED, ib);
	if (r) {
		drm_err(adev_to_drm(p->adev), "Failed to get ib !\n");
		return r;
	}

	ib->gpu_addr = chunk_ib->va_start;
	ib->length_dw = chunk_ib->ib_bytes / 4;
	ib->flags = chunk_ib->flags;
	return 0;
```

长度上限来自 `amdgpu_cs.c:AMDGPU_GFX_SDMA_IB_PACKET_SIZE_MAX_DW`：

```c
#define AMDGPU_GFX_SDMA_IB_PACKET_SIZE_MAX_DW	0xFFFFF
#define AMDGPU_MM_IB_PACKET_SIZE_MAX_DW		0x7FFFF0
```

`0xFFFFF` 是 20 bit——因为 `PACKET3_INDIRECT_BUFFER` 的长度字段只有 20 bit
（见 11.5）。这是一个典型的「命令包格式反过来约束 API」的硬件约束。

`amdgpu_cs_p2_dependencies`（`amdgpu_cs.c:amdgpu_cs_p2_dependencies`）则把「等谁」翻译成真正的
`dma_fence`，塞进 `p->sync`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c:470-480
		if (chunk->chunk_id == AMDGPU_CHUNK_ID_SCHEDULED_DEPENDENCIES) {
			struct drm_sched_fence *s_fence;
			struct dma_fence *old = fence;

			s_fence = to_drm_sched_fence(fence);
			fence = dma_fence_get(&s_fence->scheduled);
			dma_fence_put(old);
		}

		r = amdgpu_sync_fence(&p->sync, fence, GFP_KERNEL);
		dma_fence_put(fence);
```

`SCHEDULED_DEPENDENCIES` 和 `DEPENDENCIES` 的区别在于等的是
`drm_sched_fence.scheduled`（`include/drm/gpu_scheduler.h:drm_sched_fence`，
「已经被调度器接收、可以开始排队」）还是 `finished`（「硬件真的做完了」）。

### G4.3.4 为什么要分两趟

把上面读到的串起来，两趟的工程动机是清楚的：

1. **结构信息必须先于内容处理。** pass2 里 `amdgpu_cs_p2_ib` 要把 IB 挂到
   `job->ibs[job->num_ibs++]`，而 `job` 是在 pass1 里按 `num_ibs[i]` 分配的；
   `amdgpu_cs_p2_dependencies` 要拿到 `p->entities[]` 才能查 fence；
   `amdgpu_cs_p2_shadow` 要遍历 `p->gang_size` 个 job。
   这些结构信息只有把**全部** chunk 扫过一遍才完整。所以第一趟必须先跑完。
2. **原子性。** 一次提交要么整体成功，要么整体失败，不能出现「拷了一半」。
   pass1 是纯校验（只读用户内存，不碰硬件状态）；pass2 才真正分配资源
   （IB 缓冲、fence 引用、syncobj 引用）。把「可能失败的校验」和「有副作用的分配」
   分到两趟，错误处理就干净了：pass1 失败只需要 `kvfree` 一串 `kdata`。
3. **gang 语义。** 一次 ioctl 可能同时投给多个队列（比如 SI 之后的 CE/DE 双 IB，
   或者 GFX + Compute 联动）。gang leader 是谁、哪些 job 之间要互加依赖，
   都要等 pass1 把 `p->entities[]` 填满才能定。

### G4.3.5 「先算大小再拷内容」在这棵树里对应什么

老内核那种「先问大小」的思路并没有消失，只是换了个位置。现在它体现在
**ring 空间预留**这一步——在往 ring 里写任何东西之前，先算出这次要占多少 dword：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_ib.c:174-181
	alloc_size = ring->funcs->emit_frame_size + job->num_ibs *
		ring->funcs->emit_ib_size;

	r = amdgpu_ring_alloc(ring, alloc_size);
	if (r) {
		dev_err(adev->dev, "scheduling IB failed (%d).\n", r);
		return r;
	}
```

`amdgpu_ring_alloc`（`drivers/gpu/drm/amd/amdgpu/amdgpu_ring.c:amdgpu_ring_alloc`）把
`ring->count_dw` 设成这个预算，`ring->wptr_old` 记下旧位置。

之后每写一个 dword，`amdgpu_ring_write`（`drivers/gpu/drm/amd/amdgpu/amdgpu_ring.h:amdgpu_ring_write`）
都会 `ring->count_dw--`。如果写超了，`amdgpu_ring_commit` 会报：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_ring.c:154-159
void amdgpu_ring_commit(struct amdgpu_ring *ring)
{
	uint32_t count;

	if (ring->count_dw < 0)
		drm_err(adev_to_drm(ring->adev), "writing more dwords to the ring than expected!\n");
```

这就是「先算大小再拷内容」的现代形态：**算的是 ring 空间，不是命令包大小**。
命令包多大用户态已经通过 `ib_bytes` 告诉了内核。

## G4.4 Ring buffer：环形缓冲 + 双指针 + 一次 doorbell

### G4.4.1 ring 放在哪

`struct amdgpu_ring`（`drivers/gpu/drm/amd/amdgpu/amdgpu_ring.h:amdgpu_ring`）是驱动里
描述一条硬件队列的核心结构。关键字段：

| 字段 | 位置 | 含义 |
| --- | --- | --- |
| `ring_obj` | `drivers/gpu/drm/amd/amdgpu/amdgpu_ring.h:ring_obj` | ring 内存对应的 BO |
| `ring` | `drivers/gpu/drm/amd/amdgpu/amdgpu_ring.h:ring` | ring 内存的 CPU 映射地址（`uint32_t *`） |
| `wptr` | `drivers/gpu/drm/amd/amdgpu/amdgpu_ring.h:wptr` | 写指针（尾）：CPU 写到哪了 |
| `wptr_old` | `drivers/gpu/drm/amd/amdgpu/amdgpu_ring.h:wptr_old` | 上一次提交前的 wptr，reset 时用来回滚 |
| `rptr_offs` / `rptr_gpu_addr` / `rptr_cpu_addr` | `drivers/gpu/drm/amd/amdgpu/amdgpu_ring.h:rptr_offs`-`drivers/gpu/drm/amd/amdgpu/amdgpu_ring.h:rptr_cpu_addr` | 读指针（头）：硬件回写，驱动读 |
| `buf_mask` | `drivers/gpu/drm/amd/amdgpu/amdgpu_ring.h:buf_mask` | `(ring_size / 4) - 1`，把 wptr 压回环内 |
| `ptr_mask` | `drivers/gpu/drm/amd/amdgpu/amdgpu_ring.h:ptr_mask` | 64 位指针时是全 1，否则等于 `buf_mask` |
| `doorbell_index` / `use_doorbell` | `drivers/gpu/drm/amd/amdgpu/amdgpu_ring.h:doorbell_index`-`drivers/gpu/drm/amd/amdgpu/amdgpu_ring.h:use_doorbell` | doorbell 在 doorbell BAR 里的下标 |
| `wptr_offs` / `wptr_gpu_addr` / `wptr_cpu_addr` | `drivers/gpu/drm/amd/amdgpu/amdgpu_ring.h:wptr_offs`-`drivers/gpu/drm/amd/amdgpu/amdgpu_ring.h:wptr_cpu_addr` | 写指针在 writeback 区里的位置 |

ring 内存本身是**系统内存里的一个 BO**，域是 GTT：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_ring.c:341-355
	/* Allocate ring buffer */
	if (ring->ring_obj == NULL) {
		r = amdgpu_bo_create_kernel(adev, ring->ring_size + ring->funcs->extra_bytes,
					    PAGE_SIZE,
					    AMDGPU_GEM_DOMAIN_GTT,
					    &ring->ring_obj,
					    &ring->gpu_addr,
					    (void **)&ring->ring);
		if (r) {
			dev_err(adev->dev, "(%d) ring create failed\n", r);
			kvfree(ring->ring_backup);
			return r;
		}
		amdgpu_ring_clear_ring(ring);
	}
```

为什么是 GTT 而不是 VRAM？**因为 CPU 要往里写**。ring 是 CPU 生产、GPU 消费的队列，
必须落在 CPU 能直接写的内存里。GPU 通过 GTT 里的页表条目访问它——这正好接上上一篇
讲的 GPU 页表：ring 的 `gpu_addr` 是一段 **GPU 虚拟地址**。

ring 大小在 `amdgpu_ring.c:amdgpu_ring_init` 算定：

```c
		ring->ring_size = roundup_pow_of_two(max_dw * 4 * sched_hw_submission);
```

`sched_hw_submission` 默认是 2（`drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:amdgpu_sched_hw_submission`，
模块参数 `sched_hw_submission`），意思是硬件同一时刻能挂着几条未完成的提交。

### G4.4.2 双指针

`amdgpu_ring_write`（`drivers/gpu/drm/amd/amdgpu/amdgpu_ring.h:amdgpu_ring_write`）是所有写 ring
的函数的唯一出口：

```c
static inline void amdgpu_ring_write(struct amdgpu_ring *ring, uint32_t v)
{
	ring->ring[ring->wptr++ & ring->buf_mask] = v;
	ring->wptr &= ring->ptr_mask;
	ring->count_dw--;
}
```

`wptr++ & ring->buf_mask` 就是「环形」的实现：wptr 单调递增，取低位做下标，
超出 ring 末尾就绕回开头。

两个指针的分工：

- **wptr（尾 / write pointer）**：CPU 独占写。它指向「下一个要写的 dword」。
- **rptr（头 / read pointer）**：GPU 独占写。硬件消费命令时把 rptr 回写到
  `ring->rptr_cpu_addr` 指向的那块内存（writeback 区），驱动随时可以读它算出
  「ring 里还剩多少空间」。

一个完整的 `struct drm_sched_job` 在 ring 上占用的字节数就是
`wptr_new - wptr_old`，而「ring 空了没有」就是「rptr == wptr」。
`amdgpu_ring_get_dw_distance`（`amdgpu_ring.h:amdgpu_ring_get_dw_distance`）负责算这个差值，
并且正确处理环绕。

### G4.4.3 doorbell：写的是**写指针**

这是最容易搞错的一点。doorbell 不是「门铃计数器」，它是**一次把 tail 指针写回设备寄存器
（或 doorbell BAR）的 MMIO 写操作**。

新 ASIC（GFX12）的实现：

```c
// drivers/gpu/drm/amd/amdgpu/gfx_v12_0.c:4459-4474
static void gfx_v12_0_ring_set_wptr_gfx(struct amdgpu_ring *ring)
{
	struct amdgpu_device *adev = ring->adev;

	if (ring->use_doorbell) {
		/* XXX check if swapping is necessary on BE */
		atomic64_set((atomic64_t *)ring->wptr_cpu_addr,
			     ring->wptr);
		WDOORBELL64(ring->doorbell_index, ring->wptr);
	} else {
		WREG32_SOC15(GC, 0, regCP_RB0_WPTR,
			     lower_32_bits(ring->wptr));
		WREG32_SOC15(GC, 0, regCP_RB0_WPTR_HI,
			     upper_32_bits(ring->wptr));
	}
}
```

`WDOORBELL64` 展开成 `amdgpu_mm_wdoorbell64`（`drivers/gpu/drm/amd/amdgpu/amdgpu_doorbell.h:amdgpu_mm_wdoorbell64`，
实现在 `drivers/gpu/drm/amd/amdgpu/amdgpu_doorbell_mgr.c:amdgpu_mm_wdoorbell64`）。

往 doorbell BAR 的第 `doorbell_index` 个 qword 位置写 `ring->wptr`。

老 ASIC（GFX6）没有独立的 doorbell BAR，直接写 CP 寄存器：

```c
// drivers/gpu/drm/amd/amdgpu/gfx_v6_0.c:2316-2322
static void gfx_v6_0_ring_set_wptr_gfx(struct amdgpu_ring *ring)
{
	struct amdgpu_device *adev = ring->adev;

	WREG32(mmCP_RB0_WPTR, lower_32_bits(ring->wptr));
	(void)RREG32(mmCP_RB0_WPTR);
}
```

两处写的都是 `ring->wptr`——**写指针（tail）**，不是读指针。
`mmCP_RB0_WPTR` 这个寄存器名本身也说明了：WPTR = Write Pointer。

### G4.4.4 为什么是「环形缓冲 + 双指针 + 一次 doorbell」

这个组合是被硬件和软件两侧逼出来的：

- **必须是环形**：GPU 取命令的方式是「从 rptr 开始顺序取 dword，取到 wptr 就停」。
  它不能回头，也不能跳过——命令流有严格的先后语义。环形缓冲让「写指针无限增长、
  物理空间有限」这件事成立：`buf_mask` 一按就是绕回。
- **必须双指针**：只有一个指针的话，CPU 没法知道「我能不能继续写」。有了 rptr，
  CPU 才能算出剩余空间；有了 wptr，GPU 才知道「有多少新东西可吃」。
  更重要的是双指针允许**流水线**：GPU 消费第 N 批的时候，CPU 已经在写第 N+1 批。
- **必须一次 doorbell**：doorbell 是**通知**，不是**数据**。命令数据本身在 GTT 内存里，
  CPU 写完就完事。硬件只需要知道「新的尾巴在这儿」，就能自己去取。
  如果每写一个包就敲一次门，那一次几千 dword 的提交会产生几千次 MMIO 写，
  PCIe 事务数会爆掉。所以内核把所有包写完、插 NOP 对齐、执行一次内存屏障、
  然后**敲一次门**：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_ring.c:154-174
void amdgpu_ring_commit(struct amdgpu_ring *ring)
{
	uint32_t count;

	if (ring->count_dw < 0)
		drm_err(adev_to_drm(ring->adev), "writing more dwords to the ring than expected!\n");

	/* We pad to match fetch size */
	count = ring->funcs->align_mask + 1 -
		(ring->wptr & ring->funcs->align_mask);
	count &= ring->funcs->align_mask;

	if (count != 0)
		ring->funcs->insert_nop(ring, count);

	mb();
	amdgpu_ring_set_wptr(ring);

	if (ring->funcs->end_use)
		ring->funcs->end_use(ring);
}
```

`mb()` 是关键：它保证之前所有对 ring 内存的写**先于** doorbell 那次写对设备可见。
没有这个屏障，硬件可能先看到门铃、后看到命令。

`amdgpu_ring_undo`（`amdgpu_ring.c:amdgpu_ring_undo`）是这条路径的「后悔药」：
`ring->wptr = ring->wptr_old`，把写指针退回去。

## G4.5 命令包本身：PACKET3 与虚拟地址

### G4.5.1 包头格式

PM4 / PACKET3 的包头定义在 `drivers/gpu/drm/amd/amdgpu/cikd.h`：

```c
// drivers/gpu/drm/amd/amdgpu/cikd.h:216-231
#define CP_PACKET_GET_TYPE(h) (((h) >> 30) & 3)
#define CP_PACKET_GET_COUNT(h) (((h) >> 16) & 0x3FFF)
#define CP_PACKET0_GET_REG(h) ((h) & 0xFFFF)
#define CP_PACKET3_GET_OPCODE(h) (((h) >> 8) & 0xFF)
#define PACKET0(reg, n)	((PACKET_TYPE0 << 30) |				\
			 ((reg) & 0xFFFF) |			\
			 ((n) & 0x3FFF) << 16)
#define CP_PACKET2			0x80000000
#define		PACKET2_PAD_SHIFT		0
#define		PACKET2_PAD_MASK		(0x3fffffff << 0)

#define PACKET2(v)	(CP_PACKET2 | REG_SET(PACKET2_PAD, (v)))

#define PACKET3(op, n)	((PACKET_TYPE3 << 30) |				\
			 (((op) & 0xFF) << 8) |				\
			 ((n) & 0x3FFF) << 16)
```

也就是一个 dword 里挤了四样东西：

| 位 | 字段 | 含义 |
| --- | --- | --- |
| 31:30 | type | `PACKET_TYPE3` = 3（`drivers/gpu/drm/amd/amdgpu/cikd.h:PACKET_TYPE3`） |
| 29:16 | count | 这个包后面还有多少个 dword（14 bit） |
| 15:8 | opcode | 包类型（8 bit） |
| 7:0 | 保留 / 附加位 | 比如 `PACKET3_COMPUTE` 用 bit 1 标记是 compute 通道 |

opcode 常量从 `drivers/gpu/drm/amd/amdgpu/cikd.h:PACKET3_NOP`（= 0x10） 开始列：���
`PACKET3_DISPATCH_DIRECT` = 0x15、`PACKET3_COND_EXEC` = 0x22、`PACKET3_RELEASE_MEM` = 0x3A、
`PACKET3_INDIRECT_BUFFER` = 0x3F。

### G4.5.2 内核只写两种关键包

**这里有一个必须说清的事实：本树的内核不再生成 GFX 绘图命令。**
`amdgpu_emit_packet3`、`amdgpu_emit_wait_for_idle`、`amdgpu_emit_write_mm_registers`
这些函数在整棵树上 grep 为空。

原因是 AMDGPU 驱动早年做过一次大重构：
把「画一个三角形」翻译成命令包这件事，从内核搬到了用户态（Mesa 的 `amdgpu_shader_io`）。
内核现在只做三件事：**搬运用户的字节、盖上 VMID、敲 doorbell**。

内核真正要写的关键包是 `PACKET3_INDIRECT_BUFFER`——它告诉 CP「去这个地址取命令」：

```c
// drivers/gpu/drm/amd/amdgpu/gfx_v12_0.c:4528-4549
static void gfx_v12_0_ring_emit_ib_gfx(struct amdgpu_ring *ring,
				       struct amdgpu_job *job,
				       struct amdgpu_ib *ib,
				       uint32_t flags)
{
	unsigned vmid = AMDGPU_JOB_GET_VMID(job);
	u32 header, control = 0;

	header = PACKET3(PACKET3_INDIRECT_BUFFER, 2);

	control |= ib->length_dw | (vmid << 24);

	amdgpu_ring_write(ring, header);
	WARN_ON(ib->gpu_addr & 0x3); /* Dword align */
	amdgpu_ring_write(ring,
#ifdef __BIG_ENDIAN
		(2 << 0) |
#endif
		lower_32_bits(ib->gpu_addr));
	amdgpu_ring_write(ring, upper_32_bits(ib->gpu_addr));
	amdgpu_ring_write(ring, control);
}
```

四个 dword：包头（opcode 0x3F、count=2）、地址低 32 位、地址高 32 位、control。
`control` 里低 16 位是 IB 的 dword 长度（这就是 11.3.3 那个 20 bit 上限的由来，
实际用 16 位），bit 24 起是 VMID。

第二种是 `PACKET3_RELEASE_MEM`——这是「GPU 干完了，往这块内存写个序号」的包：

```c
// drivers/gpu/drm/amd/amdgpu/gfx_v12_0.c:4570-4584
static void gfx_v12_0_ring_emit_fence(struct amdgpu_ring *ring, u64 addr,
				     u64 seq, unsigned flags)
{
	bool write64bit = flags & AMDGPU_FENCE_FLAG_64BIT;
	bool int_sel = flags & AMDGPU_FENCE_FLAG_INT;

	/* RELEASE_MEM - flush caches, send int */
	amdgpu_ring_write(ring, PACKET3(PACKET3_RELEASE_MEM, 6));
	amdgpu_ring_write(ring, (PACKET3_RELEASE_MEM_GCR_SEQ |
				 PACKET3_RELEASE_MEM_GCR_GL2_WB |
				 PACKET3_RELEASE_MEM_CACHE_POLICY(3) |
				 PACKET3_RELEASE_MEM_EVENT_TYPE(CACHE_FLUSH_AND_INV_TS_EVENT) |
				 PACKET3_RELEASE_MEM_EVENT_INDEX(5)));
	amdgpu_ring_write(ring, (PACKET3_RELEASE_MEM_DATA_SEL(write64bit ? 2 : 1) |
				 PACKET3_RELEASE_MEM_INT_SEL(int_sel ? 2 : 0)));
```

它同时承担两件事：**刷缓存**（`GCR_GL2_WB`、`CACHE_FLUSH_AND_INV_TS_EVENT`）
和**发中断**（`INT_SEL`）。这就是完成通知的硬件起点。

### G4.5.3 shader binary 的地址怎么进命令包

按上面的分工，**shader binary 的地址是用户态写进 IB 的**，内核不解析 IB 内容。

对 GFX ring，IB 甚至不是内核的内存：`amdgpu_cs_p2_ib` 里
`amdgpu_ib_get(..., ring->funcs->parse_cs ? chunk_ib->ib_bytes : 0, ...)`。

GFX ring 的 `parse_cs` 为真，所以内核会分配一块 SA BO 并把用户态的 IB 拷进去
（`amdgpu_cs_patch_ibs`，`drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c:amdgpu_cs_patch_ibs`，里面那句
`memcpy(ib->ptr, kptr, ib->length_dw * 4)`）。

但 `ib->gpu_addr` 仍然被设成用户态给的 `va_start`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c:428-430
	ib->gpu_addr = chunk_ib->va_start;
	ib->length_dw = chunk_ib->ib_bytes / 4;
	ib->flags = chunk_ib->flags;
```

原因在硬件：CP 取 IB 时带着 VMID 走的是**虚拟地址**通道，翻译由 GPU 的页表硬件做。
所以 `va_start` 必须是这个 VM（用户进程的 GPUVM）里的合法虚拟地址。

### G4.5.4 接上一篇：虚拟地址 → 物理地址

`ib->gpu_addr`（`drivers/gpu/drm/amd/amdgpu/amdgpu_ring.h:amdgpu_ib`）是 GPU 虚拟地址。
GPU 拿到它之后，由 GART/UTCL2 里的页表把它翻译成物理地址。

内核在提交前必须保证**页表是最新的**，否则 GPU 会取到错误的物理页：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c:1199-1203
	r = amdgpu_vm_update_pdes(adev, vm, false);
	if (r)
		return r;

	r = amdgpu_sync_fence(&p->sync, vm->last_update, GFP_KERNEL);
```

`amdgpu_cs_vm_handling`（`amdgpu_cs.c:amdgpu_cs_vm_handling`）这一段做的事就是上一篇讲的那套：
`amdgpu_vm_clear_freed`、`amdgpu_vm_bo_update`（都在 `amdgpu_cs.c` 里）、
`amdgpu_vm_update_pdes`。

做完还要把「页表更新完成」这件事挂进
`p->sync`，这样 job 不会在页表生效前就跑。

最后把页表基址塞进 job：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c:1213-1213
		job->vm_pd_addr = amdgpu_gmc_pd_addr(vm->root.bo);
```

`vm_pd_addr` 就是上一篇讲的「这个 VM 的 GPU 页表根在物理内存里的地址」，
硬件靠它 + VMID 定位到正确的页表。

**一句话总结**：命令包里出现的所有地址都是虚拟地址；GPU 页表负责翻译；
内核的职责是在提交前保证那张表是新的。

## G4.6 调度器：`drm_sched`

### G4.6.1 三层结构

DRM 的 GPU 调度器（`drivers/gpu/drm/scheduler/`）抽象成三层：

| 层 | 结构 | 位置 | 是什么 |
| --- | --- | --- | --- |
| 调度器 | `struct drm_gpu_scheduler` | `include/drm/gpu_scheduler.h` | 一个硬件队列对应一个实例 |
| 运行队列 | `struct drm_sched_rq` | `include/drm/gpu_scheduler.h:drm_sched_rq` | 一个优先级档位对应一个 rq |
| 实体 | `struct drm_sched_entity` | `include/drm/gpu_scheduler.h` | 一个上下文（ctx）在某个队列上的一个入口 |
| 作业 | `struct drm_sched_job` | `include/drm/gpu_scheduler.h:drm_sched_job` | 一次提交 |

`struct drm_sched_rq`（`include/drm/gpu_scheduler.h:drm_sched_rq`）里的 `rb_tree_root`
是按 vruntime 排序的红黑树，`entities` 是链表，`head_prio` 记录队首优先级。

### G4.6.2 amdgpu 侧怎么建调度器

每个 ring 一个调度器，在 `amdgpu_device_init_schedulers`（`drivers/gpu/drm/amd/amdgpu/amdgpu_device.c:amdgpu_device_init_schedulers`）里创建：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_device.c:2298-2307
static int amdgpu_device_init_schedulers(struct amdgpu_device *adev)
{
	struct drm_sched_init_args args = {
		.ops = &amdgpu_sched_ops,
		.num_rqs = DRM_SCHED_PRIORITY_COUNT,
		.timeout_wq = adev->reset_domain->wq,
		.dev = adev->dev,
	};
	long timeout;
	int r, i;
```

`drm_sched_init`（`drivers/gpu/drm/scheduler/sched_main.c:drm_sched_init`）把这套参数收进去，
并给每个优先级建一个 `drm_sched_rq`。

超时时间按 IP 类型区分
（`amdgpu_device.c:amdgpu_device_init_schedulers`–：GFX 用 `adev->gfx_timeout`，
COMPUTE 用 `adev->compute_timeout`，SDMA 用 `adev->sdma_timeout`），
credit limit 用 `ring->num_hw_submission`。

驱动提供的回调在 `drivers/gpu/drm/amd/amdgpu/amdgpu_job.c:amdgpu_sched_ops`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_job.c:510-515
const struct drm_sched_backend_ops amdgpu_sched_ops = {
	.prepare_job = amdgpu_job_prepare_job,
	.run_job = amdgpu_job_run,
	.timedout_job = amdgpu_job_timedout,
	.free_job = amdgpu_job_free_cb
};
```

`prepare_job`（`amdgpu_job.c:amdgpu_job_prepare_job`）在 job 真正上硬件前做前置：拿 VMID
（`amdgpu_vmid_grab`）、处理 gang submit、处理隔离模式。

`run_job` 就是 11.3 讲的那个回调：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_job.c:424-458
static struct dma_fence *amdgpu_job_run(struct drm_sched_job *sched_job)
{
	struct amdgpu_ring *ring = to_amdgpu_ring(sched_job->sched);
	struct amdgpu_device *adev = ring->adev;
	struct dma_fence *fence = NULL, *finished;
	struct amdgpu_job *job;
	int r = 0;

	job = to_amdgpu_job(sched_job);
	finished = &job->base.s_fence->finished;

	trace_amdgpu_sched_run_job(job);

	/* Skip job if VRAM is lost and never resubmit gangs */
	if (job->generation != amdgpu_vm_generation(adev, job->vm) ||
	    (job->job_run_counter && job->gang_submit))
		dma_fence_set_error(finished, -ECANCELED);

	if (finished->error < 0) {
		dev_dbg(adev->dev, "Skip scheduling IBs in ring(%s)",
			ring->name);
	} else {
		r = amdgpu_ib_schedule(ring, job, &fence);
		if (r)
			dev_err(adev->dev,
				"Error scheduling IBs (%d) in ring(%s)", r,
				ring->name);
	}

	job->job_run_counter++;
	amdgpu_job_free_resources(job);

	fence = r ? ERR_PTR(r) : fence;
	return fence;
}
```

注意它的返回值语义：**`run_job` 返回的 fence 就是「硬件完成」的那个 fence**。

调度器会 `dma_fence_add_callback` 到它身上，等它 signal 时回调
`drm_sched_job_done`（`drivers/gpu/drm/scheduler/sched_main.c:drm_sched_job_done`），
把 job 的 `s_fence->finished` 也 signal 掉。

### G4.6.3 依赖 fence 的登记

job 的依赖存放在 `struct drm_sched_job.dependencies` 里，是个 xarray
（`include/drm/gpu_scheduler.h:drm_sched_job`）。

登记入口：

| 函数 | 位置 | 干什么 |
| --- | --- | --- |
| `drm_sched_job_add_dependency` | `drivers/gpu/drm/scheduler/sched_main.c:drm_sched_job_add_dependency` | 加一个 fence，**按 context 去重**（同一 context 只留最晚的那个） |
| `drm_sched_job_add_syncobj_dependency` | `drivers/gpu/drm/scheduler/sched_main.c:drm_sched_job_add_syncobj_dependency` | 加一个 syncobj 的 fence |
| `drm_sched_job_add_resv_dependencies` | `drivers/gpu/drm/scheduler/sched_main.c:drm_sched_job_add_resv_dependencies` | 把一个 `dma_resv` 上的所有 fence 都加上 |
| `drm_sched_job_add_implicit_dependencies` | `drivers/gpu/drm/scheduler/sched_main.c:drm_sched_job_add_implicit_dependencies` | 隐式依赖（BO 之间的读写序） |

amdgpu 侧走的是自己的同步收集器 `struct amdgpu_sync`，最后统一推进 job：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_sync.c:434-454
int amdgpu_sync_push_to_job(struct amdgpu_sync *sync, struct amdgpu_job *job)
{
	struct amdgpu_sync_entry *e;
	struct hlist_node *tmp;
	struct dma_fence *f;
	int i, r;

	hash_for_each_safe(sync->fences, i, tmp, e, node) {
		f = e->fence;
		if (dma_fence_is_signaled(f)) {
			amdgpu_sync_entry_free(e);
			continue;
		}

		dma_fence_get(f);
		r = drm_sched_job_add_dependency(&job->base, f);
		if (r)
			return r;
	}
	return 0;
}
```

**已经 signal 的 fence 直接丢掉**——这是性能关键：如果依赖已经满足，没必要再进依赖图。

`amdgpu_cs_sync_rings`（`amdgpu_cs.c:amdgpu_cs_sync_rings`）负责把所有来源的 fence 汇进 `p->sync`：
`amdgpu_ctx_wait_prev_fence`（等同一 ctx 的上一个 job）、`amdgpu_sync_resv`
（等 BO 上的 fence）、chunk 里带来的显式依赖。

### G4.6.4 依赖图怎么被解开

取出 job 的过程在 `drm_sched_entity_pop_job`（`drivers/gpu/drm/scheduler/sched_entity.c:drm_sched_entity_pop_job`）：

```c
// drivers/gpu/drm/scheduler/sched_entity.c:534-550
struct drm_sched_job *drm_sched_entity_pop_job(struct drm_sched_entity *entity)
{
	/* Helper to avoid dropping the reference while the entity lock is held,
	 * just to have some more robustness.
	 */
	struct dma_fence *prev_last_scheduled;
	struct drm_sched_job *sched_job;

	sched_job = drm_sched_entity_queue_peek(entity);
	if (!sched_job)
		return NULL;

	while ((entity->dependency =
			drm_sched_job_dependency(sched_job, entity))) {
		if (drm_sched_entity_add_dependency_cb(entity, sched_job))
			return NULL;
	}
```

`drm_sched_job_dependency`（`sched_entity.c:drm_sched_job_dependency`）逐个从 `job->dependencies` 里取 fence：
取到一个还没 signal 的，就把 job 挂起（`entity->dependency` 非空），
并在该 fence 上装回调；signal 之后回调再唤醒调度器。

「这个 entity 现在能不能出活」的判据在 `drivers/gpu/drm/scheduler/sched_internal.h:drm_sched_entity_is_ready`：

```c
static inline bool
drm_sched_entity_is_ready(struct drm_sched_entity *entity)
{
	if (!spsc_queue_count(&entity->job_queue))
		return false;

	if (READ_ONCE(entity->dependency))
		return false;

	return true;
}
```

### G4.6.5 挑选与执行

从最高优先级 rq 往下找：

```c
// drivers/gpu/drm/scheduler/sched_main.c:885-899
drm_sched_select_entity(struct drm_gpu_scheduler *sched)
{
	struct drm_sched_entity *entity = NULL;
	int i;

	/* Start with the highest priority.
	 */
	for (i = DRM_SCHED_PRIORITY_KERNEL; i < sched->num_rqs; i++) {
		entity = drm_sched_rq_select_entity(sched, sched->sched_rq[i]);
		if (entity)
			break;
	}

	return IS_ERR(entity) ? NULL : entity;
}
```

`drm_sched_rq_select_entity`（`drivers/gpu/drm/scheduler/sched_rq.c:drm_sched_rq_select_entity`）在 rq 的
红黑树上从最左（最小 vruntime）开始找第一个 ready 的 entity，并且检查 credit：

```c
// drivers/gpu/drm/scheduler/sched_rq.c:404-422
	spin_lock(&rq->lock);
	for (rb = rb_first_cached(&rq->rb_tree_root); rb; rb = rb_next(rb)) {
		struct drm_sched_entity *entity;

		entity = rb_entry(rb, struct drm_sched_entity, rb_tree_node);
		if (drm_sched_entity_is_ready(entity)) {
			/* If we can't queue yet, preserve the current entity in
			 * terms of fairness.
			 */
			if (!drm_sched_can_queue(sched, entity)) {
				spin_unlock(&rq->lock);
				return ERR_PTR(-ENOSPC);
			}

			reinit_completion(&entity->entity_idle);
			break;
		}
	}
	spin_unlock(&rq->lock);
```

`drm_sched_can_queue`（`sched_main.c:drm_sched_can_queue`）检查 credit 够不够：

```c
// drivers/gpu/drm/scheduler/sched_main.c:114-133
bool drm_sched_can_queue(struct drm_gpu_scheduler *sched,
			 struct drm_sched_entity *entity)
{
	struct drm_sched_job *s_job;

	s_job = drm_sched_entity_queue_peek(entity);
	if (!s_job)
		return false;

	/* If a job exceeds the credit limit, truncate it to the credit limit
	 * itself to guarantee forward progress.
	 */
	if (s_job->credits > sched->credit_limit) {
		dev_WARN(sched->dev,
			 "Jobs may not exceed the credit limit, truncate.\n");
		s_job->credits = sched->credit_limit;
	}

	return drm_sched_available_credits(sched) >= s_job->credits;
}
```

credit 是「硬件同时能挂几条未完成提交」的抽象。amdgpu 侧
`args.credit_limit = ring->num_hw_submission`（`amdgpu_device.c:amdgpu_device_init_schedulers`），
默认 2（`amdgpu_drv.c:amdgpu_sched_hw_submission`）。信用用完了就只能等前面的 job 走完。

真正执行在 workqueue 里：

```c
// drivers/gpu/drm/scheduler/sched_main.c:1014-1053
static void drm_sched_run_job_work(struct work_struct *w)
{
	struct drm_gpu_scheduler *sched =
		container_of(w, struct drm_gpu_scheduler, work_run_job);
	struct drm_sched_entity *entity;
	struct dma_fence *fence;
	struct drm_sched_fence *s_fence;
	struct drm_sched_job *sched_job;
	int r;

	/* Find entity with a ready job */
	entity = drm_sched_select_entity(sched);
	if (!entity) {
		/*
		 * Either no more work to do, or the next ready job needs more
		 * credits than the scheduler has currently available.
		 */
		return;
	}

	sched_job = drm_sched_entity_pop_job(entity);
	if (!sched_job) {
		complete_all(&entity->entity_idle);
		drm_sched_run_job_queue(sched);
		return;
	}

	s_fence = sched_job->s_fence;

	atomic_add(sched_job->credits, &sched->credit_count);
	drm_sched_job_begin(sched_job);

	trace_drm_sched_job_run(sched_job, entity);
	/*
	 * The run_job() callback must by definition return a fence whose
	 * refcount has been incremented for the scheduler already.
	 */
	fence = sched->ops->run_job(sched_job);
	complete_all(&entity->entity_idle);
	drm_sched_fence_scheduled(s_fence, fence);
```

而 job 是在 `amdgpu_cs_submit`（`amdgpu_cs.c:amdgpu_cs_submit`）末尾推进队列的：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c:1308-1309
	for (i = 0; i < p->gang_size; ++i)
		drm_sched_job_arm(&p->jobs[i]->base);
```

`drm_sched_job_arm`（`sched_main.c:drm_sched_job_arm`）给 job 装上 `s_fence`、选好 rq，
然后 `drm_sched_entity_push_job`（`sched_entity.c:drm_sched_entity_push_job`）把它推进 entity 的 SPSC 队列：

```c
// drivers/gpu/drm/scheduler/sched_entity.c:644-657
	spin_lock(&entity->lock);

	first = spsc_queue_push(&entity->job_queue, &sched_job->queue_node);

	/* first job wakes up scheduler */
	if (first) {
		struct drm_gpu_scheduler *sched;

		sched = drm_sched_rq_add_entity(entity, submit_ts);
		if (sched)
			drm_sched_wakeup(sched);
	}

	spin_unlock(&entity->lock);
```

`drm_sched_rq_add_entity`（`drivers/gpu/drm/scheduler/sched_rq.c:drm_sched_rq_add_entity`）把 entity
挂进 rq 的红黑树；`drm_sched_wakeup`（`sched_main.c:drm_sched_wakeup`）再把 run-job work 排上。

### G4.6.6 为什么渲染队列和计算队列要分开

这不是内核的偏好，是硬件事实：

| 维度 | GFX 队列 | Compute 队列 |
| --- | --- | --- |
| 硬件单元 | GRBM / PFP / CB / DB（`soc15_ih_clientid_name` 里的 CP/SH） | MEC（矩阵引擎） |
| doorbell | 独立下标（`AMDGPU_DOORBELL64_GFX_RING0` = 0x8b） | 独立下标（`AMDGPU_DOORBELL64_MEC_RING0` = 0x03 起） |
| 内核调度器 | 一个 `drm_gpu_scheduler` 实例 | 另一个实例 |
| 页表 | 同一个 VM，但队列各自的 `vm_hub` | 同上 |
| 超时参数 | `adev->gfx_timeout` | `adev->compute_timeout` |

分成两套调度器的直接好处：**互不阻塞**。一个进程的 GFX 提交卡住（比如等一个
还没到的 buffer），它的 Compute 提交照样能跑——只要用户没有显式用 syncobj 建立依赖。
如果只有一个队列，前面的 GFX job 一卡，后面的 compute job 全部排队等它，
GPU 的矩阵引擎就白扔了。

反过来说，如果用户确实需要「GFX 画完 compute 才知道结果」，就得用
`AMDGPU_CHUNK_ID_SYNCOBJ_IN/OUT` 显式声明依赖——**跨队列的顺序必须由用户显式表达，
内核不会替你猜**。

## G4.7 中断与完成：fence 的两端

### G4.7.1 中断怎么分发

顶层中断处理只有几行：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_irq.c:235-248
static irqreturn_t amdgpu_irq_handler(int irq, void *arg)
{
	struct drm_device *dev = (struct drm_device *) arg;
	struct amdgpu_device *adev = drm_to_adev(dev);
	irqreturn_t ret;

	ret = amdgpu_ih_process(adev, &adev->irq.ih);
	if (ret == IRQ_HANDLED)
		pm_runtime_mark_last_busy(dev->dev);

	amdgpu_ras_interrupt_fatal_error_handler(adev);

	return ret;
}
```

`amdgpu_ih_process`（`drivers/gpu/drm/amd/amdgpu/amdgpu_ih.c:amdgpu_ih_process`）遍历 IH ring，
对每个 entry 调 `amdgpu_irq_dispatch`（`drivers/gpu/drm/amd/amdgpu/amdgpu_irq.c:amdgpu_irq_dispatch`）：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_irq.c:522-547
void amdgpu_irq_dispatch(struct amdgpu_device *adev,
			 struct amdgpu_ih_ring *ih)
{
	u32 ring_index = ih->rptr >> 2;
	struct amdgpu_iv_entry entry;
	unsigned int client_id, src_id;
	struct amdgpu_irq_src *src;
	bool handled = false;
	int r;

	entry.ih = ih;
	entry.iv_entry = (const uint32_t *)&ih->ring[ring_index];

	/*
	 * timestamp is not supported on some legacy SOCs (cik, cz, iceland,
	 * si and tonga), so initialize timestamp and timestamp_src to 0
	 */
	entry.timestamp = 0;
	entry.timestamp_src = 0;

	amdgpu_ih_decode_iv(adev, &entry);

	trace_amdgpu_iv(ih - &adev->irq.ih, &entry);

	client_id = entry.client_id;
	src_id = entry.src_id;
```

分发靠两级索引：`client_id`（哪个 IP 块）+ `src_id`（该 IP 块内的哪个源），
找到 `struct amdgpu_irq_src`（`drivers/gpu/drm/amd/amdgpu/amdgpu_irq.h:amdgpu_irq_src`），
再调它的 `funcs->process`（`amdgpu_irq.h:amdgpu_irq_src_funcs`）。

GFX 的 EOP（End Of Packet）中断最终落到 `amdgpu_fence_process`：

```c
// drivers/gpu/drm/amd/amdgpu/gfx_v12_0.c:4924-4932
			for (i = 0; i < adev->gfx.num_gfx_rings; i++) {
				ring = &adev->gfx.gfx_ring[i];
				if ((ring->me == me_id) &&
				    (ring->pipe == pipe_id) &&
				    (ring->queue == queue_id)) {
					amdgpu_fence_process(ring);
					return 0;
				}
			}
```

用 `(me, pipe, queue)` 三元组匹配到具体的 ring——因为一个 GFX ring 可能被拆成
多个硬件队列（多 XCC 的 MI300 就是每个 XCC 一套）。

### G4.7.2 fence 的 signal 端

`amdgpu_fence_process`（`drivers/gpu/drm/amd/amdgpu/amdgpu_fence.c:amdgpu_fence_process`）是完成通知的核心：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_fence.c:207-249
bool amdgpu_fence_process(struct amdgpu_ring *ring)
{
	struct amdgpu_fence_driver *drv = &ring->fence_drv;
	struct amdgpu_device *adev = ring->adev;
	uint32_t seq, last_seq;

	do {
		last_seq = atomic_read(&ring->fence_drv.last_seq);
		seq = amdgpu_fence_read(ring);

	} while (atomic_cmpxchg(&drv->last_seq, last_seq, seq) != last_seq);

	if (timer_delete(&ring->fence_drv.fallback_timer) &&
	    seq != ring->fence_drv.sync_seq)
		amdgpu_fence_schedule_fallback(ring);

	if (unlikely(seq == last_seq))
		return false;

	last_seq &= drv->num_fences_mask;
	seq &= drv->num_fences_mask;

	do {
		struct dma_fence *fence, **ptr;

		++last_seq;
		last_seq &= drv->num_fences_mask;
		ptr = &drv->fences[last_seq];

		/* There is always exactly one thread signaling this fence slot */
		fence = rcu_dereference_protected(*ptr, 1);
		RCU_INIT_POINTER(*ptr, NULL);

		if (!fence)
			continue;

		dma_fence_signal(fence);
		dma_fence_put(fence);
		pm_runtime_put_autosuspend(adev_to_drm(adev)->dev);
	} while (last_seq != seq);

	return true;
}
```

链路是这样接起来的：

1. 提交时 `amdgpu_fence_emit`（`amdgpu_fence.c:amdgpu_fence_emit`）在 ring 里插一个
   `PACKET3_RELEASE_MEM`，内容是「把序号 seq 写到地址 X」，
   其中 X 是 `ring->fence_drv.gpu_addr`（fence 驱动在 writeback 区里划的一块）。
2. GPU 执行到这个包，把 seq 写进那块内存。
3. 中断到来，`amdgpu_fence_process` 读回这块内存（`amdgpu_fence_read`，
   `amdgpu_fence.c:amdgpu_fence_read`），和上次记的 `last_seq` 比。
4. 凡是 `seq` 覆盖到的 fence 槽位，逐个 `dma_fence_signal(fence)`。

**signal 端就是这里**：`dma_fence_signal`（`amdgpu_fence.c:dma_fence_signal`）把 fence 标记为
已触发，并唤醒所有等待者。

fence 对象本身由 `amdgpu_fence_emit` 初始化：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_fence.c:106-118
	struct dma_fence __rcu **ptr;
	uint32_t seq;

	fence = &af->base;
	af->ring = ring;

	seq = ++ring->fence_drv.sync_seq;
	dma_fence_init(fence, &amdgpu_fence_ops,
		       &ring->fence_drv.lock,
		       adev->fence_context + ring->idx, seq);

	amdgpu_ring_emit_fence(ring, ring->fence_drv.gpu_addr,
			       seq, flags | AMDGPU_FENCE_FLAG_INT);
```

`amdgpu_fence_ops`（`drivers/gpu/drm/amd/amdgpu/amdgpu_fence.c:amdgpu_fence_ops`）很薄——因为 signal 是驱动主动调
`dma_fence_signal` 的，fence 自己不需要轮询：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_fence.c:928-933
static const struct dma_fence_ops amdgpu_fence_ops = {
	.get_driver_name = amdgpu_fence_get_driver_name,
	.get_timeline_name = amdgpu_fence_get_timeline_name,
	.enable_signaling = amdgpu_fence_enable_signaling,
	.release = amdgpu_fence_release,
};
```

### G4.7.3 fence 的 wait 端

wait 端在**驱动内部**和**用户态**两个地方。

驱动内部：`dma_fence_wait(fence, true)` / `dma_fence_wait_timeout(fence, true, timeout)`。
比如 `amdgpu_cs_wait_ioctl`（`amdgpu_cs.c:amdgpu_cs_wait_ioctl`）：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c:1547-1556
	fence = amdgpu_ctx_get_fence(ctx, entity, wait->in.handle);
	if (IS_ERR(fence))
		r = PTR_ERR(fence);
	else if (fence) {
		r = dma_fence_wait_timeout(fence, true, timeout);
		if (r > 0 && fence->error)
			r = fence->error;
		dma_fence_put(fence);
	} else
		r = 1;
```

`amdgpu_ctx_get_fence`（`amdgpu_ctx.c:amdgpu_ctx_get_fence`）按
「ctx + entity + 序号」找回提交时创建的那个 fence。
`wait->in.handle` 就是 `amdgpu_cs_submit` 里返回的 `cs->out.handle`
（`amdgpu_cs.c:amdgpu_cs_submit`）。

用户态拿 fence 有三条路：

| 方式 | ioctl | 内核实现 |
| --- | --- | --- |
| 直接等一个提交 | `DRM_IOCTL_AMDGPU_WAIT_CS` | `amdgpu_cs_wait_ioctl`（`amdgpu_cs.c:amdgpu_cs_wait_ioctl`） |
| 等一批提交 | `DRM_IOCTL_AMDGPU_WAIT_FENCES` | `amdgpu_cs_wait_fences_ioctl`（`amdgpu_cs.c:amdgpu_cs_wait_fences_ioctl`） |
| 把 fence 变成 fd | `DRM_IOCTL_AMDGPU_FENCE_TO_HANDLE` | `amdgpu_cs_fence_to_handle_ioctl`（`amdgpu_cs.c:amdgpu_cs_fence_to_handle_ioctl`） |

最后一种最有用，因为它能把 fence 交给别的进程去等。`AMDGPU_FENCE_TO_HANDLE_GET_SYNC_FILE_FD`
走 sync_file：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c:1637-1653
	case AMDGPU_FENCE_TO_HANDLE_GET_SYNC_FILE_FD:
		fd = get_unused_fd_flags(O_CLOEXEC);
		if (fd < 0) {
			dma_fence_put(fence);
			return fd;
		}

		sync_file = sync_file_create(fence);
		dma_fence_put(fence);
		if (!sync_file) {
			put_unused_fd(fd);
			return -ENOMEM;
		}

		fd_install(fd, sync_file->file);
		info->out.handle = fd;
		return 0;
```

`sync_file` 是个「可 poll 的 fence」：用户态对它 `poll()`，fence 一 signal 就返回可读。
这也是 Vulkan / Wayland 合成器之间传递 GPU 同步的标准做法。

**两端要分清**：

| | 位置 | 谁调用 | 干什么 |
| --- | --- | --- | --- |
| signal | `amdgpu_fence.c:amdgpu_fence_process` | 驱动（中断上下文） | `dma_fence_signal(fence)` —— 硬件完成了 |
| wait | `amdgpu_cs.c:amdgpu_cs_wait_ioctl` 等 | 用户态 / 驱动 | `dma_fence_wait(fence, true)` —— 我要等它完成 |

硬件层面的「signal」是 `PACKET3_RELEASE_MEM` 把序号写进内存；
驱动层面的「signal」是 `dma_fence_signal()`；用户态层面的「wait」是
`dma_fence_wait()` / `poll(sync_file)`。三层，别搞混。

对照[GPU 作业依赖](/labs/linux-kernel/#fence)的两种时序。第 3 ms 到达的信号到底解除了前序依赖，还是表明本次任务已经执行完毕？

## G4.8 命令里地址写错了会怎样：GPU page fault

如果命令包里写的虚拟地址不合法，GPU 取指令或访存时会触发 page fault。
中断走到 GMC 的 fault 处理：

```c
// drivers/gpu/drm/amd/amdgpu/gmc_v10_0.c:147-150
	dev_err(adev->dev,
		"[%s] page fault (src_id:%u ring:%u vmid:%u pasid:%u)\n",
		entry->vmid_src ? "mmhub" : "gfxhub",
		entry->src_id, entry->ring_id, entry->vmid, entry->pasid);
```

对可恢复的 fault（retry fault），驱动会尝试补页表：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_gmc.c:590-595
		/* Try to handle the recoverable page faults by filling page
		 * tables
		 */
		if (amdgpu_vm_handle_fault(adev, entry->pasid, entry->vmid, node_id,
					   addr, entry->timestamp, write_fault))
			return 1;
```

`amdgpu_vm_handle_fault`（`drivers/gpu/drm/amd/amdgpu/amdgpu_vm.c:amdgpu_vm_handle_fault`）的策略分三种：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_vm.c:3123-3142
	addr /= AMDGPU_GPU_PAGE_SIZE;
	flags = adev->gmc.init_pte_flags |
		AMDGPU_PTE_VALID | AMDGPU_PTE_SNOOPED |
		AMDGPU_PTE_SYSTEM;

	if (is_compute_context) {
		/* Intentionally setting invalid PTE flag
		 * combination to force a no-retry-fault
		 */
		flags = AMDGPU_VM_NORETRY_FLAGS;
		value = 0;
	} else if (amdgpu_vm_fault_stop == AMDGPU_VM_FAULT_STOP_NEVER) {
		/* Redirect the access to the dummy page */
		value = adev->dummy_page_addr;
		flags |= AMDGPU_PTE_EXECUTABLE | AMDGPU_PTE_READABLE |
			 AMDGPU_PTE_WRITEABLE;
	} else {
		/* Let the hw retry silently on the PTE */
		value = 0;
	}
```

- **compute context**（KFD 的 SVM）：走 `svm_range_restore_pages` 重新映射宿主页。
- **`vm_fault_stop == NEVER`**：把访问重定向到 dummy page，程序能继续跑（读到垃圾），
  便于调试。`vm_fault_stop` 是模块参数（`drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c:vm_fault_stop`）。
- **其他**：让硬件静默重试，等内核补上映射。

补完 PTE 后要 `amdgpu_vm_update_range` + `amdgpu_vm_update_pdes` 让硬件看到新映射
（`amdgpu_vm.c:amdgpu_vm_handle_fault`–）。

## G4.9 KFD：HSA 计算队列与 AQL

### G4.9.1 amdgpu 与 KFD 的分工

KFD（`drivers/gpu/drm/amd/amdkfd/`）是 ROCm 的计算栈内核模块，amdgpu 是显示栈。
它们的关系是「同一个硬件，两个角色」：

| 职责 | 归谁 |
| --- | --- |
| 显存分配、BO、GPU 页表 | amdgpu（`struct amdgpu_vm`、`struct amdgpu_bo`） |
| 中断接收与分发 | amdgpu（`amdgpu_irq.c`），KFD 通过 `kgd2kfd_interrupt` 拿到一份 |
| doorbell BAR 的分配 | amdgpu（`amdgpu_doorbell.h`），KFD 拿到偏移 |
| 队列（MQD）的创建与销毁 | KFD |
| 调度策略、时间片、抢占 | KFD（`kfd_queue.c`） |
| SVM、GPU 直通内存 | KFD（`kfd_svm.c`） |

两者通过 `struct kfd2kgd_calls`（`drivers/gpu/drm/amd/include/kgd_kfd_interface.h:kfd2kgd_calls`）
这个函数表耦合。KFD 调 `kfd2kgd->hqd_load(...)` 让 amdgpu 真正把队列写进硬件寄存器；

amdgpu 调 `kgd2kfd_interrupt(...)`（`amdgpu_amdkfd.h:kfd_dev`）把中断转给 KFD。

### G4.9.2 KFD 怎么创建队列

用户态 `ioctl(/dev/kfd, AMDKFD_IOC_CREATE_QUEUE)`，
内核入口 `kfd_ioctl_create_queue`（`drivers/gpu/drm/amd/amdkfd/kfd_chardev.c:kfd_ioctl_create_queue`），
ioctl 表项在 `kfd_chardev.c:amdkfd_ioctls`。

参数结构体（`include/uapi/linux/kfd_ioctl.h:kfd_ioctl_create_queue_args`）：

```c
// include/uapi/linux/kfd_ioctl.h:73-93
struct kfd_ioctl_create_queue_args {
	__u64 ring_base_address;	/* to KFD */
	__u64 write_pointer_address;	/* to KFD */
	__u64 read_pointer_address;	/* to KFD */
	__u64 doorbell_offset;	/* from KFD */

	__u32 ring_size;		/* to KFD */
	__u32 gpu_id;		/* to KFD */
	__u32 queue_type;		/* to KFD */
	__u32 queue_percentage;	/* to KFD */
	__u32 queue_priority;		/* to KFD */
	__u32 queue_id;		/* from KFD */

	__u64 eop_buffer_address;	/* to KFD */
	__u64 eop_buffer_size;		/* to KFD */
	__u64 ctx_save_restore_address; /* to KFD */
	__u32 ctx_save_restore_size;	/* to KFD */
	__u32 ctl_stack_size;		/* to KFD */
	__u32 sdma_engine_id;		/* to KFD */
	__u32 metadata_ring_size;	/* to KFD */
};
```

注意 `ring_base_address`、`write_pointer_address`、`read_pointer_address`、
`doorbell_offset` 这几项：**用户态自己分配 ring 内存，自己持有 wptr/rptr，
自己敲 doorbell**。KFD 不做「内核替用户写命令」这套。

`set_queue_properties_from_user`（`kfd_chardev.c:kfd_ioctl_get_version`）把参数翻译成内部结构，
关键的两行：

```c
// drivers/gpu/drm/amd/amdkfd/kfd_chardev.c:350-353
	if (args->queue_type == KFD_IOC_QUEUE_TYPE_COMPUTE_AQL)
		q_properties->format = KFD_QUEUE_FORMAT_AQL;
	else
		q_properties->format = KFD_QUEUE_FORMAT_PM4;
```

### G4.9.3 AQL 与 PACKET3 的关系

这是 KFD 和显示栈最大的差别，也是最容易搞混的地方。

| | PM4 / PACKET3 | AQL |
| --- | --- | --- |
| 包长 | 变长，由包头的 count 字段决定 | 固定 64 字节 |
| 写指针单位 | dword | 64 字节包（slot） |
| 谁生成 | 用户态（Mesa / RADV） | 用户态（HIP runtime） |
| 典型用途 | 图形、通用计算 | 矩阵计算（ROCm） |

wptr 单位的差异体现在这一行：

```c
// drivers/gpu/drm/amd/amdkfd/kfd_mqd_manager_v11.c:199-200
	/* AQL write pointer counts in 64B packets, PM4/CP counts in dwords. */
	uint32_t wptr_shift = (p->format == KFD_QUEUE_FORMAT_AQL ? 4 : 0);
```

`wptr_shift = 4` 意味着 AQL 的 wptr 是以 16 为因数缩放的（因为一个 slot = 16 dword）。

AQL 队列还需要开启 slot-based wptr 和 queue full 通知：

```c
// drivers/gpu/drm/amd/amdkfd/kfd_mqd_manager_v11.c:255-259
	if (q->format == KFD_QUEUE_FORMAT_AQL) {
		/* GC 10 removed WPP_CLAMP from PQ Control */
		m->cp_hqd_pq_control |= CP_HQD_PQ_CONTROL__NO_UPDATE_RPTR_MASK |
				2 << CP_HQD_PQ_CONTROL__SLOT_BASED_WPTR__SHIFT |
				1 << CP_HQD_PQ_CONTROL__QUEUE_FULL_EN__SHIFT ;
```

`SLOT_BASED_WPTR` 的意思是：wptr 是「slot 编号」，硬件能直接算出 wptr*64 这个地址，
不需要软件再乘一次。这是为了让硬件的 AQL 取指路径更快。

关系可以这么总结：**PACKET3 是 CP 的指令集，AQL 是「定长化的 PACKET3 变体」**——
它借用同一套 CP 队列硬件，但把命令流格式换成了定长 slot，好让硬件和调度器
都能用位运算快速定位。两者都活在同一个 `drm_sched` 之外：KFD 自己管队列调度，
不走 amdgpu 那套 `drm_sched`。

### G4.9.4 共享显存与页表

KFD 的队列直接使用 `struct amdgpu_vm`：

```c
// drivers/gpu/drm/amd/amdkfd/kfd_queue.c:266-269
	vm = drm_priv_to_vm(pdd->drm_priv);
	err = amdgpu_bo_reserve(vm->root.bo, false);
	if (err)
		return err;
```

`vm->root.bo` 就是 amdgpu 的页表根 BO——KFD 用的 GPUVM 和显示栈用的 GPUVM
**是同一个页表体系**。这意味着一个进程的显示栈 buffer 和计算 buffer
可以共享同一批物理页，KFD 的 kernel dispatch（KIQ）也能直接引用它们。

队列地址本身也是 GPU 虚拟地址（`cp_hqd_pq_base_lo = q->queue_address >> 8`，
`kfd_mqd_manager_v11.c:update_mqd`）——和显示栈的 ring 一样，走 GPU 页表翻译。

## G4.10 一次任务的完整时序

```mermaid
sequenceDiagram
    participant U as 用户态 (Mesa/libdrm)
    participant K as 内核 amdgpu_cs_ioctl
    participant S as drm_sched
    participant R as ring (GTT 内存)
    participant G as GPU (CP/Shader)
    participant I as 中断处理
    participant F as dma_fence

    U->>K: ioctl(DRM_IOCTL_AMDGPU_CS)<br/>in: ctx_id, chunks[]
    K->>K: amdgpu_cs_pass1<br/>拷 chunk、校验、定 gang、分配 job
    K->>K: amdgpu_cs_pass2<br/>amdgpu_ib_get / 收集依赖 fence
    K->>K: amdgpu_cs_parser_bos<br/>BO 迁移 + 锁定
    K->>K: amdgpu_cs_patch_ibs<br/>memcpy IB 到内核缓冲
    K->>K: amdgpu_cs_vm_handling<br/>amdgpu_vm_update_pdes
    K->>K: amdgpu_cs_sync_rings<br/>amdgpu_sync_push_to_job<br/>→ drm_sched_job_add_dependency
    K->>K: amdgpu_cs_submit<br/>drm_sched_job_arm
    K->>S: drm_sched_entity_push_job<br/>spsc_queue_push
    S->>S: drm_sched_rq_add_entity<br/>→ drm_sched_wakeup
    Note over K: ioctl 返回，out.handle = seq
    S->>S: drm_sched_run_job_work<br/>(workqueue)
    S->>S: drm_sched_select_entity<br/>drm_sched_entity_pop_job
    S->>R: amdgpu_job_run → amdgpu_ib_schedule
    R->>R: amdgpu_ring_alloc (预留空间)
    R->>R: amdgpu_ring_emit_ib<br/>PACKET3_INDIRECT_BUFFER
    R->>R: amdgpu_ring_emit_fence<br/>PACKET3_RELEASE_MEM
    R->>R: amdgpu_ring_commit<br/>NOP 对齐 + mb()
    R->>G: doorbell! WDOORBELL64(wptr)
    Note over G: CP 按 VMID 取 IB<br/>页表翻译虚拟地址
    G->>G: 执行命令<br/>访存 / 画图 / 矩阵乘
    G->>G: RELEASE_MEM: 把 seq 写进 fence 地址
    G->>I: 中断 (EOP)
    I->>F: amdgpu_fence_process<br/>dma_fence_signal(fence)
    F-->>U: dma_fence_wait 返回<br/>(或 poll(sync_file) 可读)
```

## G4.11 排查手册

### G4.11.1 第一步：看内核日志

```bash
# 驱动加载与整体状态
dmesg | grep -i -E "amdgpu|AMD GPU"

# 提交相关的错误
dmesg | grep -i -E "amdgpu:.*(sched|IB|fence|ring)"

# GPU page fault
dmesg | grep -i -E "page fault|gfxhub|mmhub"

# 硬件错误 / RAS
dmesg | grep -i -E "ras|uncorrect|poison|ECC"

# 复位
dmesg | grep -i -E "GPU reset|GPU fault|amdgpu: timeout"
```

`drivers/gpu/drm/amd/amdgpu/amdgpu_ring.c:amdgpu_ring_commit` 那句 "writing more dwords to the ring than expected!" 是
**最典型的提交路径 bug 信号**——用户态给的命令比内核预留的空间大。

`dmesg` 里 page fault 的标准格式在 `Documentation/gpu/amdgpu/debugging.rst` 里有说明：

```
 [gfxhub0] no-retry page fault (src_id:0 ring:24 vmid:3 pasid:32777, for process glxinfo pid 2424 thread glxinfo:cs0 pid 2425)
   in page starting at address 0x0000800102800000 from IH client 0x1b (UTCL2)
 VM_L2_PROTECTION_FAULT_STATUS:0x00301030
```

文档里给了逐字段的解释：`PERMISSION_FAULTS` 的 bit 0 是「PTE 无效」、
bit 1 是「读位没置」、bit 2 是「写位没置」、bit 3 是「执行位没置」；
`RW` 0 是读、1 是写。

### G4.11.2 关于 Xid：先说清楚它在哪

**主线内核里没有 Xid 错误码表。** 在这棵树里 grep `Xid`（不区分大小写），
`drivers/gpu/drm/amd/` 下没有任何 Xid 编号表，`amdgpu_kms.c` 里也没有。
Xid 编号（13/31/62/63/64/…）来自 **amdgpu-pro 专有驱动**（out-of-tree），
它不在本仓库的源码基准里。

主线内核对应的机制是 **RAS（Reliability, Availability, Serviceability）**：

| 概念 | 位置 |
| --- | --- |
| 错误类型枚举 | `enum amdgpu_ras_error_type`（`drivers/gpu/drm/amd/amdgpu/amdgpu_ras.h:amdgpu_ras_error_type`）：`NONE` / `PARITY` / `SINGLE_CORRECTABLE` / `MULTI_UNCORRECTABLE` / `POISON` |
| GFX 子块枚举 | `enum amdgpu_ras_gfx_subblock`（`amdgpu_ras.h:amdgpu_ras_gfx_subblock`）：CPC / CPF / CPG / GDS / SPI / SQ / SQC / UTC… 几十个具体硬件单元 |
| 事件类型 | `enum ras_event_type`（`amdgpu_ras.h:ras_event_type`）：`FATAL` / `POISON_CREATION` / `POISON_CONSUMPTION` |
| 复位模式 | `AMDGPU_RAS_GPU_RESET_MODE2_RESET`（`amdgpu_ras.h:AMDGPU_RAS_GPU_RESET_MODE2_RESET`） |
| 中断里的致命错误处理 | `amdgpu_ras_interrupt_fatal_error_handler`（`amdgpu_irq.c:amdgpu_ras_interrupt_fatal_error_handler`） |

所以如果你在排查时看到「Xid 62」这类说法，那是专有驱动的编号；
在主线内核里对应的是 RAS 事件和 `gfxhub`/`mmhub` 的 fault 打印。
**本文不给出 Xid 编号表，因为源码基准里没有这张表。**

### G4.11.3 debugfs：主线里实际存在哪些文件

同样地，`amdgpu_sched_*` 和 `amdgpu_pm_*` 这两组 debugfs 文件**不在主线内核里**
（同样是专有驱动的功能）。主线里真实存在的是：

| 文件 | 创建位置 | 看什么 |
| --- | --- | --- |
| `/sys/kernel/debug/dri/0/amdgpu_fence_info` | `drivers/gpu/drm/amd/amdgpu/amdgpu_fence.c:amdgpu_debugfs_fence_init` | 每个 ring 的 last signaled / last emitted fence 序号 |
| `.../amdgpu_sa_info` | `drivers/gpu/drm/amd/amdgpu/amdgpu_ib.c:amdgpu_debugfs_sa_init` | 三个 IB 池（DELAYED / IMMEDIATE / DIRECT）的使用情况 |
| `.../amdgpu_gem_info` | `drivers/gpu/drm/amd/amdgpu/amdgpu_gem.c:amdgpu_debugfs_gem_init` | 所有 GEM 对象的内存分布 |
| `.../amdgpu_vm_info` | `drivers/gpu/drm/amd/amdgpu/amdgpu_debugfs.c:amdgpu_debugfs_init` | VM 的页表与地址空间布局 |
| `.../amdgpu_iomem` | `drivers/gpu/drm/amd/amdgpu/amdgpu_debugfs.c` | BAR 分配 |
| `.../amdgpu_benchmark` | 同上 | 写值触发 GPU 拷贝，测通路带宽 |
| `.../amdgpu_test_ib` | 同上 | 手动跑一次 IB 测试 |
| `.../amdgpu_preempt_ib` | 同上 | 手动触发抢占 |
| `.../amdgpu_gpu_recover` | 同上 | 手工触发 GPU 恢复 |
| `/sys/kernel/debug/ras/ras_ctrl` | `amdgpu_ras.c` | RAS 事件计数与控制 |

其中 `amdgpu_fence_info` 是排查提交问题最有用的一个——它直接告诉你
「哪个 ring 的 fence 卡在哪个序号」：

```
--- ring 0 (gfx) ---
Last signaled fence          0x0000002a
Last emitted                 0x0000002b
```

如果 `Last emitted` 一直涨而 `Last signaled` 不动，就是 GPU 没在干活——
要么命令包写错了，要么 GPU 卡死了。

### G4.11.4 tracepoint：把一次提交完整打出来

主线里有现成的 tracepoint：

| tracepoint | 定义位置 | 看什么 |
| --- | --- | --- |
| `amdgpu:amdgpu_cs_ioctl` | `drivers/gpu/drm/amd/amdgpu/amdgpu_trace.h:amdgpu_cs_ioctl` | 一次 ioctl 的全貌：chunk 列表、BO、fence |
| `amdgpu:amdgpu_cs` | 同上 | 单个 IB chunk 的内容 |
| `amdgpu:amdgpu_sched_run_job` | 同上 | job 真正上 ring 的时刻 |
| `amdgpu:amdgpu_iv` | 同上 | 每个中断向量 |
| `amdgpu:amdgpu_ib_pipe_sync` | 同上 | 什么时候插了 pipeline sync |
| `drm_sched:drm_sched_job_run` | `drivers/gpu/drm/scheduler/gpu_scheduler_trace.h:drm_sched_job_run` | 调度器挑中 job 的时刻 |

```bash
# 打开提交路径的 trace
echo 1 > /sys/kernel/debug/tracing/events/amdgpu/amdgpu_cs_ioctl/enable
echo 1 > /sys/kernel/debug/tracing/events/amdgpu/amdgpu_sched_run_job/enable
cat /sys/kernel/debug/tracing/trace_pipe

# 或者用 perf
perf trace -e amdgpu:amdgpu_cs_ioctl,amdgpu:amdgpu_sched_run_job -a
```

**排查思路**：如果 `amdgpu_cs_ioctl` 有记录但 `amdgpu_sched_run_job` 没有，
说明 job 卡在依赖 fence 或 credit 上（看 `drm_sched` 的 trace）；
如果 `amdgpu_sched_run_job` 有记录但 GPU 不动，
问题在 ring 或命令包本身（看 `amdgpu_fence_info`）。

## G4.12 这棵树 vs 老文章的差异对照表

网上讲 AMDGPU 命令提交的绝大多数文章基于 4.x/5.x 时代的内核，
那时内核自己生成 GFX 命令包。这棵树已经完全不同：

| 老文章里的说法 | 这棵树里的实际情况 |
| --- | --- |
| uapi 在 `amdgpu_dmabuf_ioctl.h` | 在 `include/uapi/drm/amdgpu_drm.h:drm_amdgpu_cs_chunk` 等结构 |
| `AMDGPU_CS_CHUNK_KERN` / `_IB` / `_IMMEDIATE` | **不存在**；改成 `AMDGPU_CHUNK_ID_*` 九种（`include/uapi/drm/amdgpu_drm.h:AMDGPU_CHUNK_ID_IB`） |
| `amdgpu_cs_build_cs` | **不存在**；命令包由用户态生成 |
| `amdgpu_cs_copy_chunk` 一族 | **不存在**；拷贝逻辑在 `amdgpu_cs_patch_ibs`（`drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c:amdgpu_cs_patch_ibs`） |
| 「两趟提交」= 两次 ioctl（先算大小再填内容） | **一次 ioctl**，内核内两趟遍历 chunk（`drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c:amdgpu_cs_pass1` / `drivers/gpu/drm/amd/amdgpu/amdgpu_cs.c:amdgpu_cs_pass2`） |
| `amdgpu_emit_packet3` / `amdgpu_emit_wait_for_idle` / `amdgpu_emit_write_mm_registers` | **不存在**（内核不再生成 GFX 命令） |
| `drm_sched_job_add` / `drm_sched_job_add_entity` | 改成 `drm_sched_job_arm`（`drivers/gpu/drm/scheduler/sched_main.c:drm_sched_job_arm`）+ `drm_sched_entity_push_job`（`drivers/gpu/drm/scheduler/sched_entity.c:drm_sched_entity_push_job`） |
| `drm_sched_run_job` / `drm_sched_process_job` 是驱动回调 | 回调只有 `run_job`（`drivers/gpu/drm/amd/amdgpu/amdgpu_job.c:amdgpu_job_run`）；`drm_sched_run_job_work`（`drivers/gpu/drm/scheduler/sched_main.c:drm_sched_run_job_work`）是内核 workqueue |
| `drm_sched_job_dependencies` 是一个链表 | 是 xarray（`include/drm/gpu_scheduler.h:drm_sched_job`） |
| `amdgpu_irq_process` 一族 | 改成 `amdgpu_ih_process`（`drivers/gpu/drm/amd/amdgpu/amdgpu_ih.c:amdgpu_ih_process`）+ `amdgpu_irq_dispatch`（`drivers/gpu/drm/amd/amdgpu/amdgpu_irq.c:amdgpu_irq_dispatch`）+ `amdgpu_irq_src` 回调表 |
| `amdgpu_irq_sched` | **不存在**；完成通知走 `amdgpu_fence_process`（`drivers/gpu/drm/amd/amdgpu/amdgpu_fence.c:amdgpu_fence_process`） |
| `amdgpu_vm_fault` 一族 | 改成 `amdgpu_vm_handle_fault`（`drivers/gpu/drm/amd/amdgpu/amdgpu_vm.c:amdgpu_vm_handle_fault`） |
| `amdgpu_fence_base` | `amdgpu_fence_ops`（`drivers/gpu/drm/amd/amdgpu/amdgpu_fence.c:amdgpu_fence_ops`）+ `amdgpu_fence_emit`（`drivers/gpu/drm/amd/amdgpu/amdgpu_fence.c:amdgpu_fence_emit`） |
| ring 在 VRAM | ring 在 **GTT**（`drivers/gpu/drm/amd/amdgpu/amdgpu_ring.c:amdgpu_ring_init`） |
| doorbell 是独立计数器 | doorbell 里放的是**写指针**（`drivers/gpu/drm/amd/amdgpu/gfx_v12_0.c:gfx_v12_0_ring_set_wptr_gfx`） |
| `amdgpu_sched.c` 里有 run_job 实现 | `drivers/gpu/drm/amd/amdgpu/amdgpu_sched.c:amdgpu_sched_ioctl` 只剩优先级覆盖 ioctl；`run_job` 仍是 `amdgpu_job_run`（位置同上） |
| Xid 错误码表在 `amdgpu_kms.c` | 主线**没有** Xid 表；对应机制是 RAS（`amdgpu_ras.h`） |
| `/sys/kernel/debug/dri/0/amdgpu_sched_*`、`amdgpu_pm_*` | 主线**没有**；实际有 `amdgpu_fence_info` / `amdgpu_sa_info` / `amdgpu_gem_info` / `amdgpu_vm_info` 等 |

**读老文章的心法**：AMDGPU 的命令提交路径在 2023 年做过一次**结构性重写**。
「内核构造命令包」这个前提整个消失了——现在内核是搬运工加门卫。

认三个新东西就不会迷路：`amdgpu_cs_chunk`（内核侧的 chunk 表示，
`drivers/gpu/drm/amd/amdgpu/amdgpu_cs.h:amdgpu_cs_chunk`）、`drm_sched_job_arm`、
`amdgpu_fence_process`。

## G4.13 动手

下面这些命令都能在装了 AMD 显卡的 Linux 机器上跑（需要 root 权限看 debugfs 和 trace）。

```bash
# 1. 确认驱动在位、卡是什么型号
lspci -nn | grep -i -E "vga|display|3d"
lsmod | grep amdgpu
cat /proc/driver/amdgpu/version        # 内核模块版本
modinfo amdgpu | head -20               # 参数列表（能看到 sched_hw_submission、vm_fault_stop）

# 2. 设备节点与渲染节点
ls -l /dev/dri/
cat /proc/devices | grep -i drm

# 3. 打开提交的 trace，然后跑一个图形负载
echo 1 > /sys/kernel/debug/tracing/events/amdgpu/amdgpu_cs_ioctl/enable
echo 1 > /sys/kernel/debug/tracing/events/amdgpu/amdgpu_sched_run_job/enable
echo 1 > /sys/kernel/debug/tracing/events/drm_sched/drm_sched_job_run/enable
# 另开一个终端跑 glxgears / vkcube / vulkaninfo
cat /sys/kernel/debug/tracing/trace_pipe | head -100
echo 0 > /sys/kernel/debug/tracing/events/amdgpu/amdgpu_cs_ioctl/enable

# 4. 看 fence 进度（提交卡住时最有用）
cat /sys/kernel/debug/dri/0/amdgpu_fence_info

# 5. 看 IB 池（提交空间不足时看这个）
cat /sys/kernel/debug/dri/0/amdgpu_sa_info

# 6. 看显存与 GPUVM 布局
cat /sys/kernel/debug/dri/0/amdgpu_gem_info | head -40
cat /sys/kernel/debug/dri/0/amdgpu_vm_info | head -40

# 7. 手工跑一次 IB 测试（验证命令通路是否正常）
echo 1 > /sys/kernel/debug/dri/0/amdgpu_test_ib
cat /sys/kernel/debug/dri/0/amdgpu_test_ib

# 8. 测通路带宽
echo 1 > /sys/kernel/debug/dri/0/amdgpu_benchmark

# 9. 看 doorbell BAR 布局（doorbell 到底在哪个偏移）
cat /sys/kernel/debug/dri/0/amdgpu_iomem | head -30

# 10. 制造一个 GPU page fault：让一个进程访问非法地址
#     （用 gdb 往随便一个 VRAM 映射里写一个坏指针）
dmesg | grep -i -E "page fault|gfxhub"

# 11. 打开 RAS 计数
cat /sys/kernel/debug/ras/ras_ctrl

# 12. KFD 侧（ROCm 机器）
ls /dev/kfd
cat /sys/class/kfd/kfd/topology/nodes/*/properties | head -30
```

**下次遇到问题的落点**：

| 症状 | 先看哪里 |
| --- | --- |
| 提交 ioctl 直接返回错误 | `amdgpu_cs_ioctl` 的返回码路径；`dmesg` 里 `amdgpu_cs` 关键字 |
| 提交成功但 GPU 不动 | `amdgpu_fence_info` 的 `Last emitted` vs `Last signaled`；`amdgpu_sched_run_job` tracepoint 有没有出现 |
| 偶发 GPU page fault | `dmesg` 的 page fault 段，按 `debugging.rst` 解释 `PERMISSION_FAULTS` 位 |
| "writing more dwords to the ring" | 用户态给的命令超出内核预算，看 `amdgpu_cs_ib_packet_size_max_dw`（`amdgpu_cs.c:amdgpu_cs_ib_packet_size_max_dw`） |
| 卡死 / 需要复位 | `amdgpu_gpu_recover` debugfs；`dmesg` 里的 "GPU reset" 和 RAS 事件 |
| 想知道命令长什么样 | `amdgpu:amdgpu_cs` tracepoint |

## G4.14 小结

这一章的核心是四句话：

1. **一次提交 = 一次 ioctl + 内核内两趟遍历。** `amdgpu_cs_ioctl`
   （`amdgpu_cs.c:amdgpu_cs_pass1`）先 `amdgpu_cs_pass1`拷 chunk、校验、算 gang 结构，
   再 `amdgpu_cs_pass2`做语义处理。分两趟是为了「结构先于内容」和
   「校验与副作用分离」，不是两次系统调用。
2. **ring 是 GTT 里的一块内存，双指针，一次 doorbell。** `wptr` CPU 写、`rptr` GPU 写；
   doorbell 里放的是**写指针**（`drivers/gpu/drm/amd/amdgpu/gfx_v12_0.c:gfx_v12_0_ring_set_wptr_gfx` 的 `WDOORBELL64(..., ring->wptr)`）。
   所有命令写完、`mb()` 屏障、敲一次门。
3. **命令包是用户态生成的，地址是虚拟地址。** 内核只写 `PACKET3_INDIRECT_BUFFER`
   和 `PACKET3_RELEASE_MEM`；shader 地址由 Mesa 写进 IB；GPU 页表负责把虚拟地址
   翻译成物理地址（接上一篇）。
4. **完成通知有三层，别混。** 硬件层：`PACKET3_RELEASE_MEM` 把序号写进内存；
   驱动层：`amdgpu_fence_process` → `dma_fence_signal`（`amdgpu_fence.c:dma_fence_signal`）；
   用户态层：`dma_fence_wait` / `poll(sync_file)`。

## G4.15 下一章

这一篇讲的是「把活交给 GPU」；下一篇（[G5](./G5-两条GPU驱动路线-amdgpu与NVIDIA专有驱动.md)）把镜头拉开，看清同一个 Linux 上
**GPU 驱动为什么有好几种形态**：树内的 DRM 开源路线（amdgpu / i915 / xe / nouveau）
与树外的厂商专有模块（`nvidia.ko`）各自长什么样、怎么选、怎么排。

「GPU 算错了怎么办」——一次 hang 是怎么被检测出来的、reset 的两种模式
（mode1 只重置队列、mode2 重置整个 GPU）、amdgpu 的 coredump 机制——
是这条线之后可以再往下挖的方向，但不在本阶段这几篇的范围里。

先回 [学习路线](../../L1-getting-started/linux源码学习之路.md) 看全貌。
