---
description: "显存有哪几种、TTM 怎么管 placement 与换页、GEM 怎么把 buffer 交给用户态、GPU 页表项每一位的含义、PRIME/dma-buf 怎么让两个进程共用同一块显存。行号基于 v7.4 树。"
---

# G3 显存与 GEM：GPU 内存怎么被分配、映射与共享

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 显存的三种物理形态（VRAM / GTT / 系统内存）、TTM 的 placement 与换页机制、GEM 的对象与句柄模型、amdgpu 的 VRAM/GTT manager、GPU 页表的建立与页表项每一位、PRIME/dma-buf 的导入导出、显存耗尽时的连锁反应，外加一份排查手册。 | 2026-12-06 |

> 目标：把「显存明明有 8G，为什么程序还报 out of memory」「一块 buffer 怎么在两个进程之间共享」「GPU 上那个『地址』到底是什么」这三件事，拆到内核函数、结构体字段和页表项的每一位。
> 读完你应该能回答：显存不够时内核到底做了什么？GTT 是什么、为什么需要它？GPU 为什么不能直接用 CPU 的页表？`drm_gem_object` 里 handle 和 name 有什么区别？dma-buf 共享到底是共享了数据还是共享了句柄？
>
> 本文所有行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`，`git describe` 为 `v7.4-rc3-149-g666539eecdf4`）。
> 上一篇（G2）讲 DRM 框架本身：设备怎么注册、ioctl 怎么进来。这一篇顺着 ioctl 往下走，落到「内存」这一层。

## G3.1 先把三种内存分清楚

在讲代码之前，得先在硬件上把这三块内存分开。搞混这三个概念，后面所有的 API 名字都会变得莫名其妙。

| 名字 | 物理上是什么 | 谁能用 | 内核里对应谁 |
| --- | --- | --- | --- |
| **VRAM**（显存） | 焊在显卡上的独立 DRAM，有自己的容量、位宽和控制器 | GPU 原生访问；CPU 只能通过 BAR 窗口访问其中「可见」的那一段 | `TTM_PL_VRAM`，由 `amdgpu_vram_mgr` 管 |
| **GTT**（Graphics Translation Table） | **不是一个内存池**，而是 GPU 地址空间里一块「指向系统内存」的窗口 | GPU 访问；CPU 通过 DMA 地址访问同一批物理页 | `TTM_PL_TT`，由 `amdgpu_gtt_mgr` 管 |
| **系统内存普通页** | 内核页分配器给出来的普通 4K 页 | CPU 直接访问；GPU 通过 GTT 页表间接访问 | `TTM_PL_SYSTEM` |

必须先澄清一句上一篇留下的伏笔：**VRAM 和 BAR 不是一回事**。

- **VRAM** 是显存本体：显卡上真实的一整片 DRAM，容量是 `adev->gmc.real_vram_size`。
- **BAR** 是 CPU 侧看到的一段 MMIO 窗口：PCIe 把 VRAM 的一部分（或全部，取决于硬件）映射到 CPU 的物理地址空间，CPU 通过 `ioremap_wc()` 拿到指针去访问它。

所以「显存不够了能不能用系统内存顶上」这个问题，答案分两层：

1. **数据层面**：能。GPU 有一套自己的页表机制，可以把系统内存的物理页登记进 GPU 页表，让 GPU 的着色器直接读写它们。这套机制的载体就是 GTT。
2. **CPU 可达性层面**：不一定。CPU 只有在 BAR 覆盖的那段 VRAM（`visible_vram_size`）里才能直接读写；GTT 里的系统内存虽然 CPU 有物理页，但 GPU 写完之后 CPU 要看到新值，需要靠内存屏障和 fence 同步，不是「映射过去就天然一致」。

GPU 页表之所以必须存在，根子也在这里：**GPU 是一个独立指令流里的独立执行单元，它不认识 CPU 的 CR3**。CPU 页表是给 CPU 的 MMU 用的，格式、权限位、TLB 刷新语义都是 CPU 私有的。GPU 要访问内存，就必须有自己的翻译机制和自己的 TLB。

这也是「显存不足时可以拿系统内存顶上」的**硬件前提**：GPU 的 MMU（AMD 叫 GMC，Graphics Memory Controller）必须支持多级页表，且页表项能指向「非显存」的物理地址。

amdgpu 里这件事的入口是 `amdgpu_ttm_tt_pde_flags()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_ttm.c:amdgpu_ttm_tt_pde_flags`）—— 它把「这个 buffer 现在在系统内存里」这件事翻译成一个页表项标志位 `AMDGPU_PTE_SYSTEM`。

> 顺带说清 GTT 名字的来历：它本来是 **Graphics Address Translation Table**，指 GPU 里那张「GART」（Graphics Address Relocation Table）—— 一张由驱动用软件维护的、指向系统内存的二级页表。在老架构里 GART 是一张固定大小的硬件表；后来 GPU 有了自己的多级页表，GART 就退化成了「GTT 窗口」这个概念。amdgpu 里 `adev->gmc.gart_size` 是 GART 表的大小，`adev->gmc.gart_size >> PAGE_SHIFT` 正好是 GTT 的页数（`drivers/gpu/drm/amd/amdgpu/amdgpu_gtt_mgr.c:amdgpu_gtt_mgr_init`）。

## G3.2 全景：一次显存分配到底经过哪几层

先看整条链路，后面逐段拆。链路太长，分三张图摆。

第一张是「请求」这一段：从用户态 ioctl 一路走到 TTM 决定这个 BO 要校验。

```mermaid
flowchart TD
    A[用户态 ioctl<br/>AMDGPU_GEM_CREATE] --> B[amdgpu_gem_create_ioctl<br/>amdgpu_gem.c]
    B --> C[amdgpu_gem_object_create<br/>amdgpu_gem.c]
    C --> D[amdgpu_bo_create_user<br/>amdgpu_object.c]
    D --> E[amdgpu_bo_create<br/>amdgpu_object.c]
    E --> F[amdgpu_bo_placement_from_domain<br/>amdgpu_object.c]
    F --> G[ttm_bo_init_reserved<br/>ttm_bo.c]
    G --> H[ttm_bo_validate<br/>ttm_bo.c]
```

第二张是「落到哪」这一段：TTM 按 placement 找到对应的 manager，物理资源在这里真正分配出来。

```mermaid
flowchart TD
    I[ttm_bo_alloc_resource<br/>ttm_bo.c] --> J[ttm_bo_alloc_at_place<br/>ttm_bo.c]
    J --> K[ttm_resource_alloc<br/>ttm_resource.c]
    K --> L{manager 的 alloc 回调}
    L -->|TTM_PL_VRAM| M[amdgpu_vram_mgr_new<br/>amdgpu_vram_mgr.c]
    L -->|TTM_PL_TT| N[amdgpu_gtt_mgr_new<br/>amdgpu_gtt_mgr.c]
    L -->|TTM_PL_SYSTEM| O[ttm_tt_create / ttm_pool_alloc<br/>ttm_tt.c]
```

第三张是「让 GPU 能访问它」这一段：不管物理资源落在哪个 manager，最后都要登记进 GPU 页表，再回到用户态的 handle。

```mermaid
flowchart TD
    P[GPU 页表：amdgpu_vm_ptes_update<br/>amdgpu_vm_pt.c] --> Q[amdgpu_gmc_set_pte_pde<br/>amdgpu_gmc.c]
    Q --> R[drm_gem_handle_create<br/>drm_gem.c]
    R --> S[用户态拿到 handle]
```

这三张图里最值得注意的一点：**「分配一块 buffer」和「让 GPU 能访问它」是两件事**。前者是 TTM 的事（拿到一块物理资源），后者是页表的事（把物理资源登记进某个地址空间）。中间还要经过一次「搬移」——资源可能在分配时落在系统内存，也可能后来被换进 VRAM。

## G3.3 TTM：一个跨厂商的内存管理器框架

### G3.3.1 为什么需要 TTM

GPU 内存的分配有两个特点，让它没法直接用内核的页分配器：

1. **有多个"地方"**。同一块 buffer 的数据，可能在显存里，也可能在系统内存里，还可能正在从一边搬到另一边。这不是「一个对象的一段内存」，而是「同一个对象的多个可能落点」。
2. **搬运有代价**。在显存和系统内存之间搬 100MB，是一次真正的 GPU 拷贝（blit），要占带宽、要等 fence。

所以内核需要一个抽象：**buffer object（BO）是逻辑实体，resource 是它当前的物理落点，manager 是管理某一类落点的后端**。TTM（Translation Table Manager）就是这套抽象，代码在 `drivers/gpu/drm/ttm/`。

TTM 本身不含任何硬件知识，它只定义「placement（落点）」和「怎么在落点之间搬」。具体的 VRAM 分配器、GART 绑定、blit 都由驱动提供回调。

### G3.3.2 placement：BO 可以放在哪

落点由 `ttm_place` 描述：

```c
// include/drm/ttm/ttm_placement.h:83-88
struct ttm_place {
	uint64_t	fpfn;
	uint64_t	lpfn;
	uint32_t	mem_type;
	uint32_t	flags;
};
```

- `fpfn` / `lpfn`：允许放置的**首/末页帧号范围**。这是 amdgpu 里限制「这个 buffer 只能放在可见 VRAM 里」或者「只能放在某个 XCP 分区里」的机制。
- `mem_type`：哪一种内存，取值见下面这组常量。
- `flags`：这一组 placement 的行为修饰。

```c
// include/drm/ttm/ttm_placement.h:51-71
#define TTM_PL_SYSTEM           0
#define TTM_PL_TT               1
#define TTM_PL_VRAM             2
#define TTM_PL_PRIV             3

/*
 * TTM_PL_FLAG_TOPDOWN requests to be placed from the
 * top of the memory area, instead of the bottom.
 */

#define TTM_PL_FLAG_CONTIGUOUS  (1 << 0)
#define TTM_PL_FLAG_TOPDOWN     (1 << 1)

/* For multihop handling */
#define TTM_PL_FLAG_TEMPORARY   (1 << 2)

/* Placement is never used during eviction */
#define TTM_PL_FLAG_DESIRED	(1 << 3)

/* Placement is only used during eviction */
#define TTM_PL_FLAG_FALLBACK	(1 << 4)
```

这四个 `mem_type` 的语义差别，值得逐个说清楚：

| `mem_type` | 含义 | 谁的 manager |
| --- | --- | --- |
| `TTM_PL_SYSTEM` | 系统内存，**不受 TTM 控制**。注释里写得很清楚：「Buffers placed in TTM_PL_SYSTEM are considered under TTMs control and can be」后面紧跟着一段解释——意思是放在这里的 buffer 实际上是「不受 TTM 管理」的，驱动要自己保证 CPU/GPU 同步 | `ttm_sys_manager`，通用实现 |
| `TTM_PL_TT` | **Translation Table** 内存：普通系统页，但被 TTM 组织成一张可被 GPU 翻译的表。这就是 GTT 的落点 | `amdgpu_gtt_mgr` |
| `TTM_PL_VRAM` | 显卡上的显存 | `amdgpu_vram_mgr` |
| `TTM_PL_PRIV` | 驱动私有内存，语义由驱动自己定 | 驱动自定义 |

两个 flags 值得单独拎出来，因为它们直接对应「显存不够时怎么退让」这个行为：

- `TTM_PL_FLAG_FALLBACK`：这个落点**只在换页（eviction）时用**，正常分配时不碰。
- `TTM_PL_FLAG_DESIRED`：这个落点**只在换页时不用**，正常分配时优先用。

amdgpu 正是用这两个位实现「优先填显存，显存不够就退到 GTT」的策略。在 `amdgpu_bo_placement_from_domain()` 里，当 GTT 只是 VRAM 的备选时，代码会打上 `TTM_PL_FLAG_FALLBACK`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_object.c:158-173
	if (domain & AMDGPU_GEM_DOMAIN_GTT) {
		places[c].fpfn = 0;
		places[c].lpfn = 0;
		places[c].mem_type =
			abo->flags & AMDGPU_GEM_CREATE_PREEMPTIBLE ?
			AMDGPU_PL_PREEMPT : TTM_PL_TT;
		places[c].flags = 0;
		/*
		 * When GTT is just an alternative to VRAM make sure that we
		 * only use it as fallback and still try to fill up VRAM first.
		 */
		if (abo->tbo.resource && !(adev->flags & AMD_IS_APU) &&
		    domain & abo->preferred_domains & AMDGPU_GEM_DOMAIN_VRAM)
			places[c].flags |= TTM_PL_FLAG_FALLBACK;
		c++;
	}
```

### G3.3.3 BO 与 resource：逻辑实体和物理落点

`ttm_buffer_object` 是逻辑实体：

```c
// include/drm/ttm/ttm_bo.h:101-138
struct ttm_buffer_object {
	struct drm_gem_object base;

	/*
	 * Members constant at init.
	 */
	struct ttm_device *bdev;
	enum ttm_bo_type type;
	uint32_t page_alignment;
	void (*destroy) (struct ttm_buffer_object *);

	/*
	* Members not needing protection.
	*/
	struct kref kref;

	/*
	 * Members protected by the bo::resv::reserved lock.
	 */
	struct ttm_resource *resource;
	struct ttm_tt *ttm;
	bool deleted;
	struct ttm_lru_bulk_move *bulk_move;
	unsigned priority;
	unsigned pin_count;

	/**
	 * @delayed_delete: Work item used when we can't delete the BO
	 * immediately
	 */
	struct work_struct delayed_delete;

	/**
	 * @sg: external source of pages and DMA addresses, protected by the
	 * reservation lock.
	 */
	struct sg_table *sg;
};
```

关键字段：

| 字段 | 含义 |
| --- | --- |
| `base` | **它同时是一个 GEM object**。TTM BO 是建立在 GEM 之上的，这是「GPU 内存」能统一管理的关键 |
| `resource` | **当前落在哪儿**。为 NULL 表示还没分配 |
| `ttm` | 当 `mem_type` 是 `TTM_PL_TT`/`TTM_PL_SYSTEM` 时，指向那张「页数组 + DMA 地址」的翻译表 |
| `priority` | LRU 优先级，越低越容易被换出 |
| `pin_count` | 被 pin 住（不许换出）的计数。显示扫描缓冲不能被换走，就靠它 |

而 `ttm_resource` 描述「一次具体分配」：

```c
// include/drm/ttm/ttm_resource.h:264-278
struct ttm_resource {
	unsigned long start;
	size_t size;
	uint32_t mem_type;
	uint32_t placement;
	struct ttm_bus_placement bus;
	struct ttm_buffer_object *bo;

	struct dmem_cgroup_pool_state *css;

	/**
	 * @lru: Least recently used list, see &ttm_resource_manager.lru
	 */
	struct ttm_lru_item lru;
};
```

`start` 是这个资源在它所属 manager 的地址空间里的起点（比如 VRAM 里的偏移、或 GTT 窗口里的页号）；`bus` 记录它在 CPU 总线上怎么访问（`addr`/`offset`/`is_iomem`/`caching`）。

一个 BO 反复搬动时，`resource` 会被换掉，但 `ttm_buffer_object` 本身不变——这就是「TTM 负责数据放置，驱动负责地址空间」的分界。

`ttm_resource_init()`（`drivers/gpu/drm/ttm/ttm_resource.c:ttm_resource_init`）做两件事：填好 resource 字段，然后**把它挂到 manager 的 LRU 链表上并累加 `man->usage`**。这个 `usage` 就是「这个 manager 现在用了多少字节」，是判断显存是否吃紧的唯一依据。

```c
// drivers/gpu/drm/ttm/ttm_resource.c:340-364
void ttm_resource_init(struct ttm_buffer_object *bo,
                       const struct ttm_place *place,
                       struct ttm_resource *res)
{
	struct ttm_resource_manager *man;

	res->start = 0;
	res->size = bo->base.size;
	res->mem_type = place->mem_type;
	res->placement = place->flags;
	res->bus.addr = NULL;
	res->bus.offset = 0;
	res->bus.is_iomem = false;
	res->bus.caching = ttm_cached;
	res->bo = bo;

	man = ttm_manager_type(bo->bdev, place->mem_type);
	spin_lock(&bo->bdev->lru_lock);
	if (ttm_resource_unevictable(res, bo))
		list_add_tail(&res->lru.link, &bo->bdev->unevictable);
	else
		list_add_tail(&res->lru.link, &man->lru[bo->priority]);
	man->usage += res->size;
	spin_unlock(&bo->bdev->lru_lock);
}
```

注意 `man->usage += res->size` 这一行：**manager 的用量统计是在资源初始化时加的，销毁时减**（`ttm_resource_fini()`，`drivers/gpu/drm/ttm/ttm_resource.c:ttm_resource_fini`）。后面 amdgpu 判断「显存够不够」用的就是它。

### G3.3.4 分配路径：ttm_bo_init_reserved → ttm_bo_validate

这棵树里 TTM 的入口已经重构成 `ttm_bo_init_reserved()` / `ttm_bo_init_validate()`（老名字 `ttm_bo_init` / `ttm_bo_allocate` 已经拆掉了）：

```c
// drivers/gpu/drm/ttm/ttm_bo.c:1184-1204
int ttm_bo_init_reserved(struct ttm_device *bdev, struct ttm_buffer_object *bo,
			 enum ttm_bo_type type, struct ttm_placement *placement,
			 uint32_t alignment, struct ttm_operation_ctx *ctx,
			 struct sg_table *sg, struct dma_resv *resv,
			 void (*destroy) (struct ttm_buffer_object *))
{
	int ret;

	kref_init(&bo->kref);
	bo->bdev = bdev;
	bo->type = type;
	bo->page_alignment = alignment;
	bo->destroy = destroy;
	bo->pin_count = 0;
	bo->sg = sg;
	bo->bulk_move = NULL;
	if (resv)
		bo->base.resv = resv;
	else
		bo->base.resv = &bo->base._resv;
	atomic_inc(&ttm_glob.bo_count);
```

它本身**不分配内存**，只是把 BO 的字段填好、把资源锁准备好，然后调 `ttm_bo_validate()`。真正的分配在 `ttm_bo_validate()` 里。

`ttm_bo_validate()`（`drivers/gpu/drm/ttm/ttm_bo.c:ttm_bo_validate`）的逻辑是：

1. 如果 `placement->num_placement == 0`，说明调用方想「把 backing store 扔掉」，走 `ttm_bo_pipeline_gutting()`；
2. 否则检查当前 resource 是否已经兼容（`ttm_resource_compatible()`）——兼容就直接返回，不用搬；
3. `bo->pin_count` 非零则拒绝（pin 住的 BO 不许搬）；
4. 调 `ttm_bo_alloc_resource()` 拿一块新的 resource；
5. 调 `ttm_bo_handle_move_mem()` 把数据搬过去（这一步才会真正 blit）。

`ttm_bo_alloc_resource()` 是「按 placement 列表逐个尝试」的地方：

```c
// drivers/gpu/drm/ttm/ttm_bo.c:976-1000
	for (i = 0; i < placement->num_placement; ++i) {
		const struct ttm_place *place = &placement->placement[i];
		struct ttm_bo_alloc_state alloc_state = {};
		struct ttm_resource_manager *man;

		man = ttm_manager_type(bdev, place->mem_type);
		if (!man || !ttm_resource_manager_used(man))
			continue;

		if (place->flags & (force_space ? TTM_PL_FLAG_DESIRED :
				    TTM_PL_FLAG_FALLBACK))
			continue;

		ret = ttm_bo_alloc_at_place(bo, place, force_space, res,
					    &alloc_state);

		if (ret == -ENOSPC) {
			dmem_cgroup_uncharge(alloc_state.charge_pool, bo->base.size);
			dmem_cgroup_pool_state_put(alloc_state.limit_pool);
			continue;
		} else if (ret == -EBUSY) {
			ret = ttm_bo_evict_alloc(bdev, man, place, bo, ctx,
						 ticket, res, &alloc_state);

			dmem_cgroup_pool_state_put(alloc_state.limit_pool);
```

三个返回值语义完全不同，这是 TTM 分配逻辑的核心：

| 返回值 | 含义 | 后续动作 |
| --- | --- | --- |
| `0` | 成功 | 直接用 |
| `-ENOSPC` | 这个落点真的满了，**换下一个落点也没用**（换落点也满了） | `continue`，试下一个 placement |
| `-EBUSY` | 这个落点满了，但**可以通过换出别的 BO 来腾地方** | 走 `ttm_bo_evict_alloc()` 强制腾地方 |

这个区分很重要：**`-ENOSPC` 意味着「这条路彻底堵死」，`-EBUSY` 意味着「这条路要靠挤掉别人才能走通」**。对应到用户态的体验就是：显存满时，程序要么悄悄降级到 GTT（慢，但能跑），要么直接失败。

再往下一层，`ttm_bo_alloc_at_place()`（`drivers/gpu/drm/ttm/ttm_bo.c:ttm_bo_alloc_at_place`）最终会调到 `ttm_resource_alloc()`（`drivers/gpu/drm/ttm/ttm_resource.c:ttm_resource_alloc`），后者再调到具体 manager 的 `alloc` 回调：

- `TTM_PL_VRAM` → `amdgpu_vram_mgr_new()`
- `TTM_PL_TT` → `amdgpu_gtt_mgr_new()`
- `TTM_PL_SYSTEM` → `ttm_sys_manager` 的实现

### G3.3.5 换页（eviction）：显存不够时把谁踢出去

换页的核心是 `ttm_bo_evict()`：

```c
// drivers/gpu/drm/ttm/ttm_bo.c:358-410
static int ttm_bo_evict(struct ttm_buffer_object *bo,
			struct ttm_operation_ctx *ctx)
{
	struct ttm_resource *evict_mem;
	struct ttm_placement placement;
	struct ttm_place hop;
	int ret = 0;

	memset(&hop, 0, sizeof(hop));

	dma_resv_assert_held(bo->base.resv);

	placement.num_placement = 0;
	bo->bdev->funcs->evict_flags(bo, &placement);

	if (!placement.num_placement) {
		ret = ttm_bo_wait_ctx(bo, ctx);
		if (ret)
			return ret;

		/*
		 * Since we've already synced, this frees backing store
		 * immediately.
		 */
		return ttm_bo_pipeline_gutting(bo);
	}

	ret = ttm_bo_mem_space(bo, &placement, &evict_mem, ctx);
	if (ret) {
		if (ret != -ERESTARTSYS) {
			pr_err("Failed to find memory space for buffer 0x%p eviction\n",
			       bo);
			ttm_bo_mem_space_debug(bo, &placement);
		}
		goto out;
	}

	do {
		ret = ttm_bo_handle_move_mem(bo, evict_mem, true, ctx, &hop);
		if (ret != -EMULTIHOP)
			break;

		ret = ttm_bo_bounce_temp_buffer(bo, ctx, &hop);
	} while (!ret);

	if (ret) {
		ttm_resource_free(bo, &evict_mem);
		if (ret != -ERESTARTSYS && ret != -EINTR)
			pr_err("Buffer eviction failed\n");
	}
out:
	return ret;
}
```

读法：

1. `bo->bdev->funcs->evict_flags(bo, &placement)`：**由驱动决定「这个 BO 可以被换到哪里去」**。amdgpu 的实现在 `amdgpu_evict_flags()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_ttm.c:amdgpu_evict_flags`）。如果驱动返回「没有可去的落点」，那就只能把 backing store 扔掉（`ttm_bo_pipeline_gutting()`）——数据没了，但至少不占显存。
2. `ttm_bo_mem_space()` 给这个被踢的 BO 找一个新家（通常是系统内存）。
3. `ttm_bo_handle_move_mem()` 真正搬数据。这里面有一个「多跳（multihop）」的概念：有些硬件不能直接从 VRAM 跳到系统页，必须借道一块临时的中间缓冲（VRAM→VRAM 临时块→系统内存）。驱动返回 `-EMULTIHOP` 表示「我需要中转」，TTM 就会先 `ttm_bo_bounce_temp_buffer()` 腾一块临时地方，再重试。

**谁被踢？** manager 维护了一条按优先级分组的 LRU 链表（`ttm_resource_manager.lru[TTM_MAX_BO_PRIORITY]`，见 `include/drm/ttm/ttm_resource.h:ttm_resource_manager`）。

`ttm_bo_evict_first()`（`drivers/gpu/drm/ttm/ttm_bo.c:ttm_bo_evict_first`）从链表头取一个：

```c
// drivers/gpu/drm/ttm/ttm_bo.c:454-484
	spin_lock(&bdev->lru_lock);
	ttm_resource_cursor_init(&cursor, man);
	res = ttm_resource_manager_first(&cursor);
	ttm_resource_cursor_fini(&cursor);
	if (!res) {
		ret = -ENOENT;
		goto out_no_ref;
	}
	bo = res->bo;
	if (!ttm_bo_get_unless_zero(bo))
		goto out_no_ref;
	mem_type = res->mem_type;
	spin_unlock(&bdev->lru_lock);
	ret = ttm_bo_reserve(bo, ctx->interruptible, ctx->no_wait_gpu, NULL);
	if (ret)
		goto out_no_lock;
	if (!bo->resource || bo->resource->mem_type != mem_type)
		goto out_bo_moved;

	if (bo->deleted) {
		ret = ttm_bo_wait_ctx(bo, ctx);
		if (!ret)
			ttm_bo_cleanup_memtype_use(bo);
	} else {
		ret = ttm_bo_evict(bo, ctx);
	}
out_bo_moved:
	dma_resv_unlock(bo->base.resv);
out_no_lock:
	ttm_bo_put(bo);
	return ret;
```

两个工程细节：

- `ttm_bo_reserve()` 之前要拿 reservation 锁——因为被踢的 BO 可能正被 GPU 使用，必须等 GPU 用完（fence）才能搬。
- `if (!bo->resource || bo->resource->mem_type != mem_type) goto out_bo_moved;` —— 取出 LRU 头之后到真正操作之前，BO 可能已经被别人搬走了，这时候直接放弃，不重复搬。这是典型的「乐观取用 + 校验」写法。

被 pin 住的 BO（`pin_count > 0`）不会进 LRU，而是进 `bdev->unevictable` 链表（见 `ttm_resource_init()` 里那段 `ttm_resource_unevictable()` 判断）。显示扫描缓冲、MMIO ring 这些必须固定位置的内存就是靠 pin 住的。

### G3.3.6 ttm_pool：系统内存页的缓存属性池

`TTM_PL_TT` / `TTM_PL_SYSTEM` 用的系统页不是随便从 buddy 拿的。GPU 访问系统内存有两种模式：

- **cacheable（`ttm_cached`）**：GPU 的 L2 与 CPU 的 L2 一致性由硬件 snoop 机制维护。快，但要求平台支持。
- **write-combined（`ttm_write_combined`）**：GPU 写内存直接写到内存，不进 cache。适合「大块顺序写」，读会慢。
- **uncached（`ttm_uncached`）**：完全不 cache。

`ttm_pool` 就是按 (NUMA 节点 × 缓存属性 × order) 维护的页池，`struct ttm_pool`（`include/drm/ttm/ttm_pool.h:ttm_pool`）里是 `caching[TTM_NUM_CACHING_TYPES].orders[NR_PAGE_ORDERS]` 这样一个二维数组。

缓存属性的切换用 x86 的 `set_pages_array_wc()` / `set_pages_array_uc()`：

```c
// drivers/gpu/drm/ttm/ttm_pool.c:269-288
static int ttm_pool_apply_caching(struct ttm_pool_alloc_state *alloc)
{
#ifdef CONFIG_X86
	unsigned int num_pages = alloc->pages - alloc->caching_divide;

	if (!num_pages)
		return 0;

	switch (alloc->tt_caching) {
	case ttm_cached:
		break;
	case ttm_write_combined:
		return set_pages_array_wc(alloc->caching_divide, num_pages);
	case ttm_uncached:
		return set_pages_array_uc(alloc->caching_divide, num_pages);
	}
#endif
	alloc->caching_divide = alloc->pages;
	return 0;
}
```

这里用到了 x86 的 PAT（Page Attribute Table）机制——同一批物理页，可以在 cacheable / write-combined / uncached 之间切换，靠的是改页表里的 PAT 位而不是搬数据。这也是为什么 TTM 要自己维护池子而不是直接用 buddy：缓存属性是「这一批页」的属性，buddy 不提供。

顺便注意 `alloc->caching_divide` 这个设计：**前一部分页保持原属性，后一部分页切到目标属性**。这是为了减少 PAT 切换的开销——一个 buffer 里可能只有一小段需要 WC 属性，没必要整批都切。

### G3.3.7 amdgpu 怎么挂到 TTM 上

TTM 的 device 层是 `ttm_device_init()`（`drivers/gpu/drm/ttm/ttm_device.c:ttm_device_init`），它做三件事：建 workqueue、初始化页池、把自己挂到全局链表。

然后各个 manager 通过 `ttm_set_driver_manager()` 注册自己。amdgpu 的注册顺序在 `amdgpu_ttm_init()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_ttm.c:amdgpu_ttm_init`）里：

1. `ttm_device_init()` —— 建立 TTM 设备；
2. `amdgpu_ttm_pools_init()` —— 初始化 WC/UC/DMA32 页池；
3. `amdgpu_vram_mgr_init()` —— 注册 VRAM manager；
4. 算 GTT 大小，然后 `amdgpu_gtt_mgr_init()` —— 注册 GTT manager；
5. 各种片上内存池（DOORBELL / MMIO_REMAP / PREEMPT / GDS / GWS / OA / NPA）。

GTT 大小怎么定的，值得单独看一眼，因为它是「显存不够时能用多少系统内存」的开关：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_ttm.c:2225-2244
	/* Cap GTT so that it does not exceed total physical RAM. */
	if (adev->flags & AMD_IS_APU) {
		u64 phys_ram = (u64)totalram_pages() << PAGE_SHIFT;

		if (gtt_size > phys_ram) {
			gtt_size = phys_ram;
			dev_info(adev->dev,
				 "Capping GTT to %uM to not exceed available system memory\n",
				 (unsigned int)(gtt_size / (1024 * 1024)));
		}
	}

	/* Initialize GTT memory pool */
	r = amdgpu_gtt_mgr_init(adev, gtt_size);
	if (r) {
		dev_err(adev->dev, "Failed initializing GTT heap.\n");
		return r;
	}
	dev_info(adev->dev, " %uM of GTT memory ready.\n",
		 (unsigned int)(gtt_size / (1024 * 1024)));
```

GTT 的默认大小来自 TTM 的 `pages_limit` 模块参数（`ttm_tt_pages_limit()`，`drivers/gpu/drm/ttm/ttm_tt.c:ttm_tt_pages_limit`）。`gttsize=` 这个 amdgpu 自己的模块参数已经标记为 deprecated。

GTT manager 本身：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_gtt_mgr.c:379-395
int amdgpu_gtt_mgr_init(struct amdgpu_device *adev, uint64_t gtt_size)
{
	struct amdgpu_gtt_mgr *mgr = &adev->mman.gtt_mgr;
	struct ttm_resource_manager *man = &mgr->manager;

	man->use_tt = true;
	man->func = &amdgpu_gtt_mgr_func;

	ttm_resource_manager_init(man, &adev->mman.bdev, gtt_size);

	drm_mm_init(&mgr->mm, 0, adev->gmc.gart_size >> PAGE_SHIFT);
	spin_lock_init(&mgr->lock);

	ttm_set_driver_manager(&adev->mman.bdev, TTM_PL_TT, &mgr->manager);
	ttm_resource_manager_set_used(man, true);
	return 0;
}
```

`man->use_tt = true` 是关键的一行：它告诉 TTM「这个 manager 的资源需要一个 `ttm_tt` 翻译表」。`ttm_tt` 里存的就是「一串物理页 + 一串对应的 DMA 地址」，GPU 通过 GART 表就能找到它们。

## G3.4 GEM：用户态看到的那个「buffer」

### G3.4.1 drm_gem_object 里有什么

TTM 的 BO 是内核内部概念。用户态要申请一块 GPU 内存、拿一个整数句柄、把它 mmap 进自己的地址空间、能把它导出给别人——这整套是 **GEM（GPU Execution Memory）** 提供的。

GEM 的核心结构体是 `drm_gem_object`：

```c
// include/drm/drm_gem.h:298-355
	struct kref refcount;

	/**
	 * @handle_count:
	 *
	 * This is the GEM file_priv handle count of this object.
	 *
	 * Each handle also holds a reference. Note that when the handle_count
	 * drops to 0 any global names (e.g. the id in the flink namespace) will
	 * be cleared.
	 *
	 * Protected by &drm_device.object_name_lock.
	 */
	unsigned handle_count;

	/**
	 * @dev: DRM dev this object belongs to.
	 */
	struct drm_device *dev;

	/**
	 * @filp:
	 *
	 * SHMEM file node used as backing storage for swappable buffer objects.
	 * GEM also supports driver private objects with driver-specific backing
	 * storage (contiguous DMA memory, special reserved blocks). In this
	 * case @filp is NULL.
	 */
	struct file *filp;

	/**
	 * @vma_node:
	 *
	 * Mapping info for this object to support mmap. Drivers are supposed to
	 * allocate the mmap offset using drm_gem_create_mmap_offset(). The
	 * offset itself can be retrieved using drm_vma_node_offset_addr().
	 *
	 * Memory mapping itself is handled by drm_gem_mmap(), which also checks
	 * that userspace is allowed to access the object.
	 */
	struct drm_vma_offset_node vma_node;

	/**
	 * @size:
	 *
	 * Size of the object, in bytes.  Immutable over the object's
	 * lifetime.
	 */
	size_t size;

	/**
	 * @name:
	 *
	 * Global name for this object, starts at 1. 0 means unnamed.
	 * Access is covered by &drm_device.object_name_lock. This is used by
	 * the GEM_FLINK and GEM_OPEN ioctls.
	 */
	int name;
```

逐个解释：

| 字段 | 是什么 | 为什么需要它 |
| --- | --- | --- |
| `refcount` | 引用计数，归零就销毁 | 同一个对象可能被多个 handle、多个 mmap、多个 dma-buf 引用 |
| `handle_count` | **这个对象在多少个 `drm_file`（进程）里有句柄** | 归零时全局 name 会被清掉 |
| `filp` | shmem 文件，作为「可换出 buffer」的后备存储 | shmem 天生就是可换出的，mmap 语义现成 |
| `vma_node` | mmap 偏移管理 | 用户态 mmap 一个整数偏移，内核靠它找到对应对象 |
| `size` | 大小，创建后不变 | |
| `name` | **全局名字**，从 1 开始，0 表示没命名 | 给 `GEM_FLINK`/`GEM_OPEN` 用 |
| `dma_buf` | 关联的 dma-buf | PRIME 共享用 |
| `resv` | reservation 对象 | 和 GPU 的同步（fence）绑定 |

两个初始化函数值得区分：

- `drm_gem_object_init()`（`drivers/gpu/drm/drm_gem.c:drm_gem_object_init`）——**shmem 后备**的通用 GEM，给不需要专用内存的驱动用；
- `drm_gem_private_object_init()`（`drivers/gpu/drm/drm_gem.c:drm_gem_private_object_init`）——**驱动私有**的通用 GEM，驱动自己管后备存储。

amdgpu 用的是后者——`amdgpu_bo_create()` 里调的是 `drm_gem_private_object_init()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_object.c:drm_gem_private_object_init`），因为它的后备存储是 VRAM/GTT，不是 shmem：

```c
// drivers/gpu/drm/drm_gem.c:219-239
void drm_gem_private_object_init(struct drm_device *dev,
				 struct drm_gem_object *obj, size_t size)
{
	BUG_ON((size & (PAGE_SIZE - 1)) != 0);

	obj->dev = dev;
	obj->filp = NULL;

	kref_init(&obj->refcount);
	obj->handle_count = 0;
	obj->size = size;
	mutex_init(&obj->gpuva.lock);
	dma_resv_init(&obj->_resv);
	if (!obj->resv)
		obj->resv = &obj->_resv;

	drm_gem_gpuva_init(obj);

	drm_vma_node_reset(&obj->vma_node);
	INIT_LIST_HEAD(&obj->lru_node);
}
```

### G3.4.2 handle 与 name：两套完全不同的编号

这是最容易搞混的一对概念：

| | **handle** | **name** |
| --- | --- | --- |
| 作用域 | **每个 `drm_file`（进程）一份** | **整个设备一份** |
| 存在哪 | `file_priv->object_idr`（一个 IDR） | `dev->object_name_idr`（一个 IDR） |
| 谁分配 | `drm_gem_handle_create()` | `GEM_FLINK` ioctl 触发 |
| 用途 | 进程内引用这块 buffer | 跨进程「按名字」找到同一块 buffer |

`drm_gem_handle_create_tail()` 是两者的交汇点：

```c
// drivers/gpu/drm/drm_gem.c:482-528
drm_gem_handle_create_tail(struct drm_file *file_priv,
			   struct drm_gem_object *obj,
			   u32 *handlep)
{
	struct drm_device *dev = obj->dev;
	u32 handle;
	int ret;

	WARN_ON(!mutex_is_locked(&dev->object_name_lock));

	drm_gem_object_handle_get(obj);

	/*
	 * Get the user-visible handle using idr.  Preload and perform
	 * allocation under our spinlock.
	 */
	idr_preload(GFP_KERNEL);
	spin_lock(&file_priv->table_lock);

	ret = idr_alloc(&file_priv->object_idr, NULL, 1, 0, GFP_NOWAIT);

	spin_unlock(&file_priv->table_lock);
	idr_preload_end();

	mutex_unlock(&dev->object_name_lock);
	if (ret < 0)
		goto err_unref;

	handle = ret;

	ret = drm_vma_node_allow(&obj->vma_node, file_priv);
	if (ret)
		goto err_remove;

	if (obj->funcs->open) {
		ret = obj->funcs->open(obj, file_priv);
		if (ret)
			goto err_revoke;
	}

	/* mirrors drm_gem_handle_delete to avoid races */
	spin_lock(&file_priv->table_lock);
	obj = idr_replace(&file_priv->object_idr, obj, handle);
	WARN_ON(obj != NULL);
	spin_unlock(&file_priv->table_lock);
	*handlep = handle;
	return 0;
```

几个值得注意的设计：

1. `idr_alloc(&file_priv->object_idr, NULL, ...)` —— **先占位（NULL），最后才 `idr_replace()` 填入真正的对象**。这样在 `obj->funcs->open()` 回调执行期间，这个 handle 还没有真正指向对象，避免回调里重入查找拿到半成品。
2. `drm_vma_node_allow()` —— 只有「被允许的 `drm_file`」才能 mmap 这个对象，这是 DRM 的基本安全模型。
3. `obj->funcs->open()` —— 驱动在这里挂上自己的 per-file 状态。amdgpu 的 `open` 回调（`drivers/gpu/drm/amd/amdgpu/amdgpu_gem.c:amdgpu_gem_object_open`）会把这个 BO 加进进程的 `amdgpu_vm`，也就是「让它进入这个进程的 GPU 地址空间」。

而 `name` 的分配在 `GEM_FLINK` ioctl 里：

```c
// drivers/gpu/drm/drm_gem.c:962-982
	mutex_lock(&dev->object_name_lock);
	/* prevent races with concurrent gem_close. */
	if (obj->handle_count == 0) {
		ret = -ENOENT;
		goto err;
	}

	if (!obj->name) {
		ret = idr_alloc(&dev->object_name_idr, obj, 1, 0, GFP_KERNEL);
		if (ret < 0)
			goto err;

		obj->name = ret;
	}

	args->name = (uint64_t) obj->name;
	ret = 0;

err:
	mutex_unlock(&dev->object_name_lock);
	drm_gem_object_put(obj);
```

**关键点**：`handle` 是进程私有的，`name` 是设备全局的。所以「进程 A 把 buffer 告诉进程 B」这件事有两种做法：

- 用 **name**（flink）：A 调 `GEM_FLINK` 拿到一个全局名字，B 调 `GEM_OPEN` 拿名字换 handle。同一个设备才行。
- 用 **dma-buf fd**：A 导出一个 fd，B 导入。可以跨设备、跨驱动。这就是下一节要讲的 PRIME。

### G3.4.3 obj_ops：GEM 的驱动回调表

GEM 本身不碰硬件，具体动作都通过 `drm_gem_object_funcs` 派发：

```c
// include/drm/drm_gem.h:75-101
struct drm_gem_object_funcs {
	/**
	 * @free:
	 *
	 * Deconstructor for drm_gem_objects.
	 *
	 * This callback is mandatory.
	 */
	void (*free)(struct drm_gem_object *obj);

	/**
	 * @open:
	 *
	 * Called upon GEM handle creation.
	 *
	 * This callback is optional.
	 */
	int (*open)(struct drm_gem_object *obj, struct drm_file *file);

	/**
	 * @close:
	 *
	 * Called upon GEM handle release.
	 *
	 * This callback is optional.
	 */
	void (*close)(struct drm_gem_object *obj, struct drm_file *file);
```

amdgpu 的实现：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_gem.c:414-424
const struct drm_gem_object_funcs amdgpu_gem_object_funcs = {
	.free = amdgpu_gem_object_free,
	.open = amdgpu_gem_object_open,
	.close = amdgpu_gem_object_close,
	.export = amdgpu_gem_prime_export,
	.vmap = drm_gem_ttm_vmap,
	.vunmap = drm_gem_ttm_vunmap,
	.mmap = amdgpu_gem_object_mmap,
	.vm_ops = &amdgpu_gem_vm_ops,
	.handle_free = amdgpu_gem_object_handle_free
};
```

各个回调的语义：

| 回调 | 什么时候被调 | amdgpu 干什么 |
| --- | --- | --- |
| `free` | 引用计数归零 | 注销 HMM、销毁 TTM BO |
| `open` | 创建 handle 时 | 把 BO 加进进程的 `amdgpu_vm`，做 fence 校验 |
| `close` | handle 释放时 | 从 VM 里摘掉 |
| `export` | PRIME 导出时 | 转成 `amdgpu_dmabuf_ops` 的 dma-buf |
| `vmap`/`vunmap` | dma-buf vmap | 走 `ttm_bo_vmap()` |
| `mmap` | 用户态 mmap | 转 `drm_gem_ttm_mmap()` |
| `vm_ops` | mmap 之后缺页 | `amdgpu_gem_fault()` |

`free` 的实现很简洁——GEM 只管引用计数，真正释放交给驱动：

```c
// drivers/gpu/drm/drm_gem.c:1158-1168
void
drm_gem_object_free(struct kref *kref)
{
	struct drm_gem_object *obj =
		container_of(kref, struct drm_gem_object, refcount);

	if (WARN_ON(!obj->funcs->free))
		return;

	obj->funcs->free(obj);
}
```

## G3.5 amdgpu 的具体实现

### G3.5.1 amdgpu_bo：TTM BO 的 amdgpu 扩展

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_object.h:103-131
struct amdgpu_bo {
	/* Protected by tbo.reserved */
	u32				preferred_domains;
	u32				allowed_domains;
	struct ttm_place		placements[AMDGPU_BO_MAX_PLACEMENTS];
	struct ttm_placement		placement;
	struct ttm_buffer_object	tbo;
	struct ttm_bo_kmap_obj		kmap;
	u64				flags;
	/* per VM structure for page tables and with virtual addresses */
	struct amdgpu_vm_bo_base	*vm_bo;
	/* Constant after initialization */
	struct amdgpu_bo		*parent;

#ifdef CONFIG_MMU_NOTIFIER
	struct mmu_interval_notifier	notifier;
#endif
	struct kgd_mem                  *kfd_bo;

	/*
	 * For GPUs with spatial partitioning, xcp partition number, -1 means
	 * any partition. For other ASICs without spatial partition, always 0
	 * for memory accounting.
	 */
	int8_t				xcp_id;

	/* UALink Handle low 64 bits*/
	u64				ualink_handle_lo;
};
```

几个字段的分工：

- `tbo` —— 内嵌的 TTM BO，它同时就是一个 `drm_gem_object`（`tbo.base`）。
- `placements[]` / `placement` —— **这个 BO 允许待在哪些地方**。amdgpu 把它存在 BO 内部而不是每次现算，因为不同 BO 的 flag 不同（要不要 CPU 可访问、要不要连续）。
- `kmap` —— 内核侧映射（`ttm_bo_kmap_obj`），用于内核访问这块 buffer。
- `vm_bo` —— **per-VM 的映射信息**。同一个 BO 可以被多个进程的 VM 映射到不同的 GPU 虚拟地址，`vm_bo` 是个数组（`struct amdgpu_bo_vm` 里是 `entries[]`）。
- `parent` —— 常量指针，指向「页表 BO 之类不能被独立释放的东西」。
- `xcp_id` —— 多 XCC（计算分区）GPU 上的分区号。

### G3.5.2 domain → placement：用户态的「我要显存」怎么变成 TTM 的落点

amdgpu 有自己的一套 domain 概念（用户态 ioctl 里用的），要翻译成 TTM 的 placement。翻译函数是 `amdgpu_bo_placement_from_domain()`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_object.c:112-148
void amdgpu_bo_placement_from_domain(struct amdgpu_bo *abo, u32 domain)
{
	struct amdgpu_device *adev = amdgpu_ttm_adev(abo->tbo.bdev);
	struct ttm_placement *placement = &abo->placement;
	struct ttm_place *places = abo->placements;
	u64 flags = abo->flags;
	u32 c = 0;

	if (domain & AMDGPU_GEM_DOMAIN_VRAM) {
		unsigned int visible_pfn = adev->gmc.visible_vram_size >> PAGE_SHIFT;
		int8_t mem_id = KFD_XCP_MEM_ID(adev, abo->xcp_id);

		if (adev->gmc.mem_partitions && mem_id >= 0) {
			places[c].fpfn = adev->gmc.mem_partitions[mem_id].range.fpfn;
			/*
			 * memory partition range lpfn is inclusive start + size - 1
			 * TTM place lpfn is exclusive start + size
			 */
			places[c].lpfn = adev->gmc.mem_partitions[mem_id].range.lpfn + 1;
		} else {
			places[c].fpfn = 0;
			places[c].lpfn = 0;
		}
		places[c].mem_type = TTM_PL_VRAM;
		places[c].flags = 0;

		if (flags & AMDGPU_GEM_CREATE_CPU_ACCESS_REQUIRED)
			places[c].lpfn = min_not_zero(places[c].lpfn, visible_pfn);
		else
			places[c].flags |= TTM_PL_FLAG_TOPDOWN;

		if (abo->tbo.type == ttm_bo_type_kernel &&
		    flags & AMDGPU_GEM_CREATE_VRAM_CONTIGUOUS)
			places[c].flags |= TTM_PL_FLAG_CONTIGUOUS;

		c++;
	}
```

这段代码信息密度很高，逐条拆：

- **`visible_pfn`**：`visible_vram_size >> PAGE_SHIFT`，即「BAR 窗口覆盖的那部分 VRAM 的页数」。这是**显存本体和 BAR 窗口的交汇点**——CPU 能直接摸到的 VRAM 只有这么多。
- **CPU_ACCESS_REQUIRED 时**：`places[c].lpfn = min_not_zero(places[c].lpfn, visible_pfn)` —— 把可放置范围**限制在可见区**。为什么？因为程序要求 CPU 能访问，CPU 只能通过 BAR 访问可见 VRAM，放在不可见的显存里 CPU 就摸不到（除非再做一次 CPU 侧映射，那很贵）。
- **否则**：`TTM_PL_FLAG_TOPDOWN` —— 从显存顶部往下分配。**这是显存管理的一条重要经验**：显示相关的小 buffer 通常需要放在可见区（顶部），把大块数据放在下面（底部），避免大 buffer 把可见区占满导致显示无处安放。
- **VRAM_CONTIGUOUS**：`TTM_PL_FLAG_CONTIGUOUS` —— 要求物理连续。DMA 引擎需要连续地址时用。

### G3.5.3 VRAM manager：把显存当 buddy 分配器用

VRAM manager 的核心是 `amdgpu_vram_mgr_new()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_vram_mgr.c:amdgpu_vram_mgr_new`）。它用 DRM 的 **buddy 分配器**（`drm_buddy`）管理整块 VRAM：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_vram_mgr.c:461-494
	lpfn = (u64)place->lpfn << PAGE_SHIFT;
	if (!lpfn || lpfn > man->size)
		lpfn = man->size;

	fpfn = (u64)place->fpfn << PAGE_SHIFT;

	max_bytes = adev->gmc.mc_vram_size;
	if (tbo->type != ttm_bo_type_kernel)
		max_bytes -= AMDGPU_VM_RESERVED_VRAM;

	if (bo->flags & AMDGPU_GEM_CREATE_VRAM_CONTIGUOUS) {
		pages_per_block = ~0ul;
	} else {
#ifdef CONFIG_TRANSPARENT_HUGEPAGE
		pages_per_block = HPAGE_PMD_NR;
#else
		/* default to 2MB */
		pages_per_block = 2UL << (20UL - PAGE_SHIFT);
#endif
		pages_per_block = max_t(u32, pages_per_block,
					tbo->page_alignment);
	}

	vres = kzalloc_obj(*vres);
	if (!vres)
		return -ENOMEM;

	ttm_resource_init(tbo, place, &vres->base);

	/* bail out quickly if there's likely not enough VRAM for this BO */
	if (ttm_resource_manager_usage(man) > max_bytes) {
		r = -ENOSPC;
		goto error_fini;
	}
```

几个工程决策：

- **`pages_per_block` 默认 2MB**（或 hugepage 尺寸）。VRAM 分配用 2MB 粒度是为了减少 buddy 的碎片和分配开销。`AMDGPU_GEM_CREATE_VRAM_CONTIGUOUS` 时用 `~0ul`，意思是「一个巨大的块」，交给 buddy 做连续分配。
- **`max_bytes -= AMDGPU_VM_RESERVED_VRAM`**：给内核自己预留的 VRAM（页表、ring、fence 等）留出空间，这些不能被用户态抢走。
- **提前 bail out**：用 `ttm_resource_manager_usage(man) > max_bytes` 快速判断显存已经用超了，直接返回 `-ENOSPC`，避免进入 buddy 分配器的慢路径。

VRAM manager 还有一套 sysfs 内存统计：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_vram_mgr.c:209-218
static DEVICE_ATTR(mem_info_vram_total, S_IRUGO,
		   amdgpu_mem_info_vram_total_show, NULL);
static DEVICE_ATTR(mem_info_vis_vram_total, S_IRUGO,
		   amdgpu_mem_info_vis_vram_total_show,NULL);
static DEVICE_ATTR(mem_info_vram_used, S_IRUGO,
		   amdgpu_mem_info_vram_used_show, NULL);
static DEVICE_ATTR(mem_info_vis_vram_used, S_IRUGO,
		   amdgpu_mem_info_vis_vram_used_show, NULL);
static DEVICE_ATTR(mem_info_vram_vendor, S_IRUGO,
		   amdgpu_mem_info_vram_vendor, NULL);
```

排查显存问题的时候，`mem_info_vram_total` 和 `mem_info_vram_used` 这两个是第一时间要看的东西（见 G3.9 节）。

### G3.5.4 GTT manager：只管地址空间，不管页

GTT manager 的实现和 VRAM manager 完全不同。看 `amdgpu_gtt_mgr_new()`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_gtt_mgr.c:138-181
static int amdgpu_gtt_mgr_new(struct ttm_resource_manager *man,
			      struct ttm_buffer_object *tbo,
			      const struct ttm_place *place,
			      struct ttm_resource **res)
{
	struct amdgpu_gtt_mgr *mgr = to_gtt_mgr(man);
	uint32_t num_pages = PFN_UP(tbo->base.size);
	struct ttm_range_mgr_node *node;
	int r;

	node = kzalloc_flex(*node, mm_nodes, 1);
	if (!node)
		return -ENOMEM;

	ttm_resource_init(tbo, place, &node->base);
	if (!(place->flags & TTM_PL_FLAG_TEMPORARY) &&
	    ttm_resource_manager_usage(man) > man->size) {
		r = -ENOSPC;
		goto err_free;
	}

	if (place->lpfn) {
		spin_lock(&mgr->lock);
		r = drm_mm_insert_node_in_range(&mgr->mm, &node->mm_nodes[0],
						num_pages, tbo->page_alignment,
						0, place->fpfn, place->lpfn,
						DRM_MM_INSERT_BEST);
		spin_unlock(&mgr->lock);
		if (unlikely(r))
			goto err_free;

		node->base.start = node->mm_nodes[0].start;
	} else {
		node->mm_nodes[0].start = 0;
		node->mm_nodes[0].size = PFN_UP(node->base.size);
		node->base.start = AMDGPU_BO_INVALID_OFFSET;
	}

	*res = &node->base;
	return 0;

err_free:
	ttm_resource_fini(man, &node->base);
	kfree(node);
```

注意函数注释里那句 "Dummy, allocate the node but no space for it yet."——**GTT manager 不分配任何物理页**。它只做一件事：在 GART 表的空间里给这个 BO 分配一段**虚拟页号区间**。

物理页是后来才有的：`ttm_bo_handle_move_mem()` 发现新落点 `use_tt == true` 时，会先 `ttm_tt_create()` 建翻译表、`ttm_bo_populate()` 填页，然后再调驱动的 bind 回调把页登记进 GART。

这个 bind 回调是 `amdgpu_ttm_backend_bind()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_ttm.c:amdgpu_ttm_backend_bind`），它最终调 `amdgpu_gart_bind()`，把「一串 DMA 地址」写进 GART 表：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_ttm.c:912-930
static void amdgpu_ttm_gart_bind(struct amdgpu_device *adev,
				 struct ttm_buffer_object *tbo,
				 uint64_t flags)
{
	struct amdgpu_bo *abo = ttm_to_amdgpu_bo(tbo);
	struct ttm_tt *ttm = tbo->ttm;
	struct amdgpu_ttm_tt *gtt = ttm_to_amdgpu_ttm_tt(ttm);

	if (amdgpu_bo_encrypted(abo))
		flags |= AMDGPU_PTE_TMZ;

	if (abo->flags & AMDGPU_GEM_CREATE_CP_MQD_GFX9) {
		amdgpu_ttm_gart_bind_gfx9_mqd(adev, ttm, flags);
	} else {
		amdgpu_gart_bind(adev, gtt->offset, ttm->num_pages,
				 gtt->ttm.dma_address, flags);
	}
	gtt->bound = true;
}
```

**这就是 GTT 的硬件本体**：GART 表里的一串条目，把 GART 虚拟页号映射到物理地址。GPU 拿着一个 GART 地址，就能在 GART 表里查到它指向哪个物理页。

所以「GTT 不是一块内存」这句话的物理含义是：**GTT 是一段 GPU 虚拟地址区间，它指向的是系统内存的物理页**。用户在 GTT 里分配 1GB，指的是「GART 表里给我划 1GB 的地址段，实际物理页按需从 buddy 拿」。

### G3.5.5 CPU 侧映射

CPU 要访问一块 buffer，有三条路：

**路径一：内核访问**——`amdgpu_bo_kmap()`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_object.c:835-862
int amdgpu_bo_kmap(struct amdgpu_bo *bo, void **ptr)
{
	void *kptr;
	long r;

	if (bo->flags & AMDGPU_GEM_CREATE_NO_CPU_ACCESS)
		return -EPERM;

	r = dma_resv_wait_timeout(bo->tbo.base.resv, DMA_RESV_USAGE_KERNEL,
				  false, MAX_SCHEDULE_TIMEOUT);
	if (r < 0)
		return r;

	kptr = amdgpu_bo_kptr(bo);
	if (kptr) {
		if (ptr)
			*ptr = kptr;
		return 0;
	}

	r = ttm_bo_kmap(&bo->tbo, 0, PFN_UP(bo->tbo.base.size), &bo->kmap);
	if (r)
		return r;

	if (ptr)
		*ptr = amdgpu_bo_kptr(bo);

	return 0;
```

`ttm_bo_kmap()` 会按 buffer 当前所在的位置选不同的映射方式：系统内存用 `vmap`/`kmap`，VRAM 用 `ioremap`（因为 VRAM 在 PCI 空间里，不能用普通映射）。

`amdgpu_bo_kptr()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_object.c:amdgpu_bo_kptr`）最后调 `ttm_kmap_obj_virtual()` 拿到地址。

**路径二：用户态 mmap**——`amdgpu_gem_object_mmap()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_gem.c:amdgpu_gem_object_mmap`）转给 `drm_gem_ttm_mmap()`（`drivers/gpu/drm/drm_gem_ttm_helper.c:drm_gem_ttm_mmap`）。

后者调 `ttm_bo_mmap_obj()` 建立 VMA。

**路径三：用户态 mmap 后第一次访问**——缺页，走 `amdgpu_gem_fault()`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_gem.c:120-154
static vm_fault_t amdgpu_gem_fault(struct vm_fault *vmf)
{
	struct ttm_buffer_object *bo = vmf->vma->vm_private_data;
	struct drm_device *ddev = bo->base.dev;
	vm_fault_t ret;
	int idx;

	ret = ttm_bo_vm_reserve(bo, vmf);
	if (ret)
		return ret;

	if (drm_dev_enter(ddev, &idx)) {
		pm_runtime_get_noresume(ddev->dev);

		ret = amdgpu_bo_fault_reserve_notify(bo);
		if (ret) {
			drm_dev_exit(idx);
			goto unlock;
		}

		ret = ttm_bo_vm_fault_reserved(vmf, vmf->vma->vm_page_prot,
					       TTM_BO_VM_NUM_PREFAULT);

		pm_runtime_put_noidle(ddev->dev);
		drm_dev_exit(idx);
	} else {
		ret = ttm_bo_vm_dummy_page(vmf, vmf->vma->vm_page_prot);
	}
	if (ret == VM_FAULT_RETRY && !(vmf->flags & FAULT_FLAG_RETRY_NOWAIT))
		return ret;

unlock:
	dma_resv_unlock(bo->base.resv);
	return ret;
}
```

`ttm_bo_vm_fault_reserved()` 的关键行为：**如果 buffer 当前在 VRAM 里，缺页时把它搬到 GTT/系统内存**，这样 CPU 才能通过普通页表访问。这一步就是「GPU 正在用的数据被搬到 CPU 能看见的地方」——很慢，所以 TTM 尽量避免（这就是 `TTM_PL_FLAG_TOPDOWN` 那套策略的动机之一）。

## G3.6 GPU 的地址空间与页表

### G3.6.1 为什么 GPU 需要自己的页表

三个理由：

1. **GPU 不认识 CPU 的 CR3**。CPU 页表的格式、权限位、TLB 刷新方式都是 CPU 架构私有的。
2. **地址空间隔离**。多个进程同时用 GPU，每个进程需要自己的地址空间，否则一个进程能读另一个进程的显存。GPU 的硬件提供了 **VMID（Virtual Machine ID）** 这种机制：每个 VMID 对应一张页表根，硬件在进程切换时切页表根。
3. **GPU 页表可以做 CPU 页表做不到的事**。比如一段映射可以是「GPU 可写、CPU 不可写」，或者「不 cache 的 write-combined」，或者「访问它会触发 GPU page fault 让驱动去补页」（这正是 GPU page fault 的基础）。

在 amdgpu 里，地址空间的主体是 `amdgpu_vm`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_vm.h:323-345
	/* contains the page directory */
	struct amdgpu_vm_bo_base     root;
	struct dma_fence	*last_update;

	/* Scheduler entities for page table updates */
	struct drm_sched_entity	immediate;
	struct drm_sched_entity	delayed;

	/* Last TLB seq/fence */
	atomic64_t		tlb_seq;
	struct dma_fence	*last_seq_flush;
	atomic64_t		kfd_last_flushed_seq;
	uint64_t		tlb_fence_context;
	struct dma_fence	*last_tlb_inv;

	/* How many times we had to re-generate the page tables */
	uint64_t		generation;

	/* Last unlocked submission to the scheduler entities */
	struct dma_fence	*last_unlocked;

	unsigned int		pasid;
	struct amdgpu_vmid	*reserved_vmid[AMDGPU_MAX_VMHUBS];
```

- `root` —— **页表根（Page Directory）**，本身也是一个 BO。GPU 硬件里有一个寄存器指向它。
- `immediate` / `delayed` —— 页表更新的调度实体。页表更新可以走 GPU（SDMA 引擎直接写页表内存）也可以走 CPU。`use_cpu_for_update` 决定走哪条。走 CPU 的前提是页表 BO 本身在 CPU 可访问的地方（大 BAR 系统才可能）。
- `tlb_seq` —— TLB 刷新序号。改完页表必须刷 TLB，否则硬件还用旧翻译。这个序号用来保证「刷 TLB 的命令排在页表更新之后」。
- `generation` —— 页表重建计数器。GPU reset 或 VRAM 丢失后页表要重建，这时号加一，让用户态知道之前的命令提交作废了。

### G3.6.2 页表是怎么建起来的

`amdgpu_vm_init()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_vm.c:amdgpu_vm_init`）在最后建页表根：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_vm.c:2666-2694
	r = amdgpu_vm_pt_create(adev, vm, adev->vm_manager.root_level,
				false, &root, xcp_id);
	if (r)
		goto error_free_delayed;

	root_bo = amdgpu_bo_ref(&root->bo);
	r = amdgpu_bo_reserve(root_bo, true);
	if (r) {
		amdgpu_bo_unref(&root_bo);
		goto error_free_delayed;
	}

	amdgpu_vm_bo_base_init(&vm->root, vm, root_bo);
	r = dma_resv_reserve_fences(root_bo->tbo.base.resv, 1);
	if (r)
		goto error_free_root;

	r = amdgpu_vm_pt_clear(adev, vm, root, false);
	if (r)
		goto error_free_root;

	r = amdgpu_vm_create_task_info(vm);
	if (r)
		dev_dbg(adev->dev, "Failed to create task info for VM\n");

	amdgpu_bo_unreserve(vm->root.bo);
	amdgpu_bo_unref(&root_bo);

	return 0;
```

注意 **页表根本身是一个 `TTM_PL_VRAM` 的 BO**——`amdgpu_vm_pt_create()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_vm_pt.c:amdgpu_vm_pt_create`）里：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_vm_pt.c:456-466
	bp.size = amdgpu_vm_pt_size(adev, level);
	bp.byte_align = AMDGPU_GPU_PAGE_SIZE;

	if (!adev->gmc.is_app_apu)
		bp.domain = AMDGPU_GEM_DOMAIN_VRAM;
	else
		bp.domain = AMDGPU_GEM_DOMAIN_GTT;

	bp.domain = amdgpu_bo_get_preferred_domain(adev, bp.domain);
	bp.flags = AMDGPU_GEM_CREATE_VRAM_CONTIGUOUS |
		AMDGPU_GEM_CREATE_CPU_GTT_USWC;
```

**页表必须放在 GPU 能高速访问的地方**，所以页表 BO 本身是显存里的连续块。这带来一个有意思的自举：GPU 的页表存放在显存里，而显存本身又需要通过页表访问。这个矛盾由硬件的「页表根寄存器直接给物理地址」解决——根页表的地址是直接写进寄存器的，不需要翻译。

`amdgpu_vm_pt_clear()` 把根页表清零（所有 PDE 无效），这样任何未映射的地址访问都会触发 GPU page fault，而不是读到垃圾。

### G3.6.3 页表项是怎么写进去的

这一层的函数名在这棵树里跟老版本不同了。老版本是 `amdgpu_vm_set_pt_entry()`；现在拆成了：

- `amdgpu_vm_ptes_update()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_vm_pt.c:amdgpu_vm_ptes_update`）—— 处理一段地址范围的 PTE；
- `amdgpu_vm_pde_update()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_vm_pt.c:amdgpu_vm_pde_update`）—— 更新上一级目录项；
- `amdgpu_vm_pt_alloc()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_vm_pt.c:amdgpu_vm_pt_alloc`）—— 按需分配中间层页表。

真正把一个 64 位值写进页表内存的，是 `amdgpu_vm_cpu_update()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_vm_cpu.c:amdgpu_vm_cpu_update`）：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_vm_cpu.c:74-110
static int amdgpu_vm_cpu_update(struct amdgpu_vm_update_params *p,
				struct amdgpu_bo_vm *vmbo, uint64_t pe,
				uint64_t addr, unsigned count, uint32_t incr,
				uint64_t flags)
{
	unsigned int i;
	uint64_t value;
	long r;

	r = dma_resv_wait_timeout(vmbo->bo.tbo.base.resv, DMA_RESV_USAGE_KERNEL,
				  true, MAX_SCHEDULE_TIMEOUT);
	if (r < 0)
		return r;

	pe += (unsigned long)amdgpu_bo_kptr(&vmbo->bo);

	trace_amdgpu_vm_set_ptes(pe, addr, count, incr, flags, p->immediate);

	if (!p->pages_addr && p->override_pte)
		amdgpu_gmc_override_vm_pte_flags(p->adev, p->vm, addr, &flags);

	for (i = 0; i < count; i++) {
		u64 oflags = flags;

		value = p->pages_addr ?
			amdgpu_vm_map_gart(p->pages_addr, addr) :
			addr;

		if (p->pages_addr && p->override_pte)
			amdgpu_gmc_override_vm_pte_flags(p->adev, p->vm, value, &oflags);

		amdgpu_gmc_set_pte_pde(p->adev, (void *)(uintptr_t)pe,
				       i, value, oflags);
		addr += incr;
	}
	return 0;
}
```

`pe` 是页表里的**字节偏移**，`amdgpu_bo_kptr()` 拿到页表 BO 的 CPU 虚拟地址，两者相加就是目标页表项的地址。

注意 `p->pages_addr` 这个分支：如果有 `pages_addr`，说明目标物理地址不是直接给定的，而是要从 GART 里查（这就是 GTT 的情况——GTT 的页号要先过 GART 表变成物理地址）。查表的函数是 `amdgpu_vm_map_gart()`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_vm.c:980-993
uint64_t amdgpu_vm_map_gart(const dma_addr_t *pages_addr, uint64_t addr)
{
	uint64_t result;

	/* page table offset */
	result = pages_addr[addr >> PAGE_SHIFT];

	/* in case cpu page size != gpu page size*/
	result |= addr & (~PAGE_MASK);

	result &= 0xFFFFFFFFFFFFF000ULL;

	return result;
}
```

最后落地的那一行 `writeq()` 在 `amdgpu_gmc_set_pte_pde()`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_gmc.c:170-185
int amdgpu_gmc_set_pte_pde(struct amdgpu_device *adev, void *cpu_pt_addr,
				uint32_t gpu_page_idx, uint64_t addr,
				uint64_t flags)
{
	void __iomem *ptr = (void *)cpu_pt_addr;
	uint64_t value;

	/*
	 * The following is for PTE only. GART does not have PDEs.
	*/
	value = addr & adev->gmc.pte_addr_mask;
	value |= flags;
	writeq(value, ptr + (gpu_page_idx * 8));

	return 0;
}
```

**这就是「页表项每一位」的物理落点**：一个 64 位字，低位是标志位，高位是物理地址（`pte_addr_mask` 是掩码，不同 ASIC 不同）。`ptr + gpu_page_idx * 8` —— 页表项 8 字节一个，索引直接乘 8。

### G3.6.4 页表项的每一位

标志位定义在 `drivers/gpu/drm/amd/amdgpu/amdgpu_vm.h:AMDGPU_PTE_VALID`：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_vm.h:57-70
#define AMDGPU_PTE_VALID	(1ULL << 0)
#define AMDGPU_PTE_SYSTEM	(1ULL << 1)
#define AMDGPU_PTE_SNOOPED	(1ULL << 2)

/* RV+ */
#define AMDGPU_PTE_TMZ		(1ULL << 3)

/* VI only */
#define AMDGPU_PTE_EXECUTABLE	(1ULL << 4)

#define AMDGPU_PTE_READABLE	(1ULL << 5)
#define AMDGPU_PTE_WRITEABLE	(1ULL << 6)

#define AMDGPU_PTE_FRAG(x)	((x & 0x1fULL) << 7)
```

这几个位的语义（结合 `amdgpu_ttm_tt_pde_flags()` 的实际用法）：

| 位 | 名字 | 含义 |
| --- | --- | --- |
| bit 0 | `VALID` | 这一项是有效的。**清零就是「映射不存在」**——GPU 访问这个地址会触发 page fault |
| bit 1 | `SYSTEM` | **目标在系统内存里，而不是显存里**。这是 GTT 存在的直接标志：设了它，GPU 知道要按「系统内存」的属性去访问（走 PCIe、可能 uncached） |
| bit 2 | `SNOOPED` | **可以被 snoop**——GPU 写这个地址时，CPU 的 cache 会被通知失效（或者反过来说，这个地址在 GPU 侧是 cacheable 且与 CPU cache 一致的）。**不设它就是「no-snoop」**：GPU 的写不会 invalidate CPU 的 cache，GPU 侧走 write-combined / uncached 路径 |
| bit 3 | `TMZ` | 加密内存（Trust Zone）。RV+ 引入 |
| bit 4 | `EXECUTABLE` | 允许作为指令执行（VI 架构上用到） |
| bit 5 | `READABLE` | 可读 |
| bit 6 | `WRITEABLE` | 可写 |
| bit 7-11 | `FRAG` | **fragment size**：把页粒度从 4KB 放大到 `1 << (12 + frag)`，且这一段**物理上必须连续**。硬件 L1 TLB 可以只存一条 PTE 就覆盖整个 fragment，TLB 压力大时吞吐提升明显 |

FRAG 这一位的细节在 `amdgpu_vm_pte_fragment()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_vm_pt.c:amdgpu_vm_pte_fragment`）的注释里写得很清楚：

MC 的 L1 TLB 支持可变大小的页，fragment 字段非零时粒度从 4KB 变成 `1 << (12 + frag)`，**fragment 范围内的所有 PTE 共用同一组标志位，且假定物理连续**；

L2 TLB 把小 fragment 和大 fragment 分到两个不对称的分区里，大 fragment 缓存大得多，所以驱动尽量用大的 fragment——前提是用户态把虚拟地址和分配大小都按 fragment 尺寸对齐。

值得注意的是源码里的两个约束：`params->pages_addr` 非零时直接 `*frag = 0`（**系统内存的页不连续，用不了 fragment**）；Vega10 之前 fragment 只影响 L1，之后 L2 直接由 walker 喂入小/大/巨型页。

`snoop` 这个词在 GPU 语境下的准确含义要从代码里读出来。`amdgpu_ttm_tt_pde_flags()` 是决定这些位的唯一入口：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_ttm.c:1447-1477
uint64_t amdgpu_ttm_tt_pde_flags(struct ttm_tt *ttm, struct ttm_resource *mem)
{
	uint64_t flags = 0;

	if (mem && mem->mem_type != TTM_PL_SYSTEM)
		flags |= AMDGPU_PTE_VALID;

	if (mem && (mem->mem_type == TTM_PL_TT ||
		    mem->mem_type == AMDGPU_PL_DOORBELL ||
		    mem->mem_type == AMDGPU_PL_PREEMPT ||
		    mem->mem_type == AMDGPU_PL_MMIO_REMAP)) {
		flags |= AMDGPU_PTE_SYSTEM;

		if (ttm && ttm->caching == ttm_cached)
			flags |= AMDGPU_PTE_SNOOPED;
	}

	if (mem && mem->mem_type == TTM_PL_VRAM) {
		if (mem->bo) {
			struct amdgpu_device *adev = amdgpu_ttm_adev(mem->bo->bdev);

			if (amdgpu_virt_vram_is_spm(adev))
				flags |= AMDGPU_PTE_SYSTEM;
		}

		if (mem->bus.caching == ttm_cached)
			flags |= AMDGPU_PTE_SNOOPED;
	}

	return flags;
}
```

读出来的结论很明确：

- **`AMDGPU_PTE_SYSTEM` 的判据是「内存类型」**：`TTM_PL_TT`（GTT，系统内存）、DOORBELL、PREEMPT、MMIO_REMAP 这些**本来就在系统内存/PCI 空间**的落点，一律置 SYSTEM；VRAM 正常情况下不置（GPU 访问显存是本地访问，不走 PCIe），**只有 SPM（Special Purpose Memory）场景例外**——SPM 把部分系统内存映射给 GPU 用，此时要置 SYSTEM。
- **`AMDGPU_PTE_SNOOPED` 的判据是「缓存属性」**：只有当这块内存被标记为 `ttm_cached` 时才置 snoop。也就是说：**snoop = 这一页在 GPU 侧是 cacheable 的，且与 CPU 的 cache 保持一致性**。不置 snoop 意味着 GPU 用 uncached / write-combined 方式访问——**GPU 写完 CPU 立刻读会拿到旧值**，除非有 fence 加内存屏障。

这个设计的现实约束是：GPU 走 PCIe 访问系统内存时，PCIe 写通常是 posted write，不保证 CPU 能立刻看到。

让 GPU 走 uncached 路径可以避免 GPU 侧缓存 PCIe 流量；让 CPU 侧走 uncached（WC/UC）可以避免 CPU 缓存里的旧数据。

**两边都 uncached 就不需要 snoop 机制**——这就是 `ttm_write_combined` 这个缓存属性存在的理由。

对应的 PTE 标志计算在 `amdgpu_ttm_tt_pte_flags()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_ttm.c:amdgpu_ttm_tt_pte_flags`），它加上读写权限：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_ttm.c:1488-1500
uint64_t amdgpu_ttm_tt_pte_flags(struct amdgpu_device *adev, struct ttm_tt *ttm,
				 struct ttm_resource *mem)
{
	uint64_t flags = amdgpu_ttm_tt_pde_flags(ttm, mem);

	flags |= adev->gart.gart_pte_flags;
	flags |= AMDGPU_PTE_READABLE;

	if (!amdgpu_ttm_tt_is_readonly(ttm))
		flags |= AMDGPU_PTE_WRITEABLE;

	return flags;
}
```

`adev->gart.gart_pte_flags` 是「GART 本身的那张表需要什么标志」——因为 GART 表是 GPU 用 DMA 写的表，它得是 GPU 可写的。

> **一个常见误解要澄清**：「snooped」不等于「CPU 能立刻看到 GPU 的写」。snooped 说的是 **GPU 侧的 cache 与 CPU 侧一致**（GPU 的写会 invalidate CPU 的 cache）。GPU 写完 CPU 立刻读到旧值，是 **posted write + CPU cache 没被 invalidate** 的问题——snooped 恰恰是用来解决这个的。no-snoop 的场景（GPU uncached 访问系统内存）才需要 CPU 侧也用 uncached 访问（WC/UC），靠内存屏障而不是 cache 一致性协议来同步。

### G3.6.5 VMID：地址空间隔离的实现

页表解决了「GPU 虚拟地址 → 物理地址」，但**多个进程怎么同时用 GPU 而不互相踩**？

答案是 VMID（Virtual Machine ID）。硬件里有一个寄存器指向「当前页表根」，VMID 就是这个寄存器的高位编号：VMID 不同 → 页表根不同 → 地址空间不同。

amdgpu 的 VMID 管理器在 `amdgpu_vmid_mgr_init()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_ids.c:amdgpu_vmid_mgr_init`）：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_ids.c:672-692
void amdgpu_vmid_mgr_init(struct amdgpu_device *adev)
{
	unsigned i, j;

	amdgpu_vmid_uq_mask_init(adev);

	for (i = 0; i < AMDGPU_MAX_VMHUBS; ++i) {
		struct amdgpu_kq_vmid_mgr *id_mgr =
			&adev->vm_manager.id_mgr[i];

		mutex_init(&id_mgr->lock);
		INIT_LIST_HEAD(&id_mgr->ids_lru);

		/* skip over VMID 0, since it is the system VM */
		for_each_set_bit(j, id_mgr->vmid_mask, AMDGPU_NUM_VMID) {
			amdgpu_vmid_reset(adev, i, j);
			amdgpu_sync_create(&id_mgr->ids[j].active);
			list_add_tail(&id_mgr->ids[j].list, &id_mgr->ids_lru);
		}
	}
}
```

几个细节：

- **VMID 0 是 system VM**，专门给内核使用（页表更新、copy blit 等都不属于任何用户进程）。循环从 `vmid_mask` 里跳过 0。
- **`AMDGPU_NUM_VMID` 是 16**（`drivers/gpu/drm/amd/amdgpu/amdgpu_ids.h:AMDGPU_NUM_VMID`）。所以**一块卡最多同时支持 16 个用户地址空间**。
- **每个 VM hub 一套独立的 VMID 池**（`AMDGPU_MAX_VMHUBS` = 13）。因为 GFX、MMHUB、SDMA 各有自己的 VMID 空间和页表根寄存器。`struct amdgpu_vmid`（`drivers/gpu/drm/amd/amdgpu/amdgpu_ids.h:amdgpu_vmid`）里的 `pd_gpu_addr` 就是「这个 VMID 的页表根物理地址」。

16 这个数字在实践中是个硬约束：开了太多应用/容器，每个进程一个 VMID，VMID 就会耗尽。amdgpu 的做法是给 VMID 做 LRU，闲置的可以被回收（`ids_lru` 那条链表就是干这个的）。

## G3.7 共享显存：PRIME 与 dma-buf

### G3.7.1 为什么需要「共享」

典型场景：一个游戏引擎把渲染好的帧缓冲交给显示合成器（另一个进程），或者把纹理从 Vulkan 传给 OpenGL。**两个进程要用同一块物理内存**，但它们各自有自己的 `/dev/dri/renderD128` 打开句柄、自己的 handle 空间、自己的地址空间。

DRM 提供了两套机制：

| 机制 | 能否跨设备 | 能否跨 API | 机制 |
| --- | --- | --- | --- |
| **GEM flink**（`GEM_FLINK`/`GEM_OPEN`） | 不能 | 能 | 全局 name |
| **PRIME / dma-buf** | 能 | 能 | 传 fd |

PRIME 是主流做法。它的核心洞察是：**dma-buf 是内核里的一个通用抽象，专门用来在「可能属于不同设备」的对象之间共享同一块物理内存**。GPU buffer、摄像头 buffer、USB 控制器 buffer 都能导出成 dma-buf。

### G3.7.2 导出：GEM object → dma-buf

导出流程：

```
用户态：ioctl(DRM_IOCTL_PRIME_HANDLE_TO_FD, {handle, flags})
  → drm_prime_handle_to_fd_ioctl()      drm_prime.c:533
    → drm_gem_prime_handle_to_fd()      drm_prime.c:510
      → drm_gem_prime_handle_to_dmabuf() drm_prime.c:431
        → export_and_register_object()  drm_prime.c:375
          → obj->funcs->export(obj, flags)
            → amdgpu_gem_prime_export()  amdgpu_dma_buf.c:415
              → drm_gem_prime_export()   drm_prime.c:916
```

`drm_gem_prime_export()` 是通用实现：

```c
// drivers/gpu/drm/drm_prime.c:916-931
struct dma_buf *drm_gem_prime_export(struct drm_gem_object *obj,
				     int flags)
{
	struct drm_device *dev = obj->dev;
	struct dma_buf_export_info exp_info = {
		.exp_name = KBUILD_MODNAME, /* white lie for debug */
		.owner = dev->driver->fops->owner,
		.ops = &drm_gem_prime_dmabuf_ops,
		.size = obj->size,
		.flags = flags,
		.priv = obj,
		.resv = obj->resv,
	};

	return drm_gem_dmabuf_export(dev, &exp_info);
}
```

注意 `.priv = obj` —— **dma-buf 对象里直接存着 GEM object 的指针**。这就是「同一设备内导入」能走捷径的原因（下面会看到）。

amdgpu 覆盖了 `export` 回调，因为导出 dma-buf 前需要先把 buffer「固定住」：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_dma_buf.c:415-442
struct dma_buf *amdgpu_gem_prime_export(struct drm_gem_object *gobj,
					int flags)
{
	struct amdgpu_bo *bo = gem_to_amdgpu_bo(gobj);
	struct dma_buf *buf;
	struct ttm_operation_ctx ctx = {
		.interruptible = true,
		.no_wait_gpu = true,
		/* We opt to avoid OOM on system pages allocations */
		.gfp_retry_mayfail = true,
		.allow_res_evict = false,
	};
	int ret;

	if (amdgpu_ttm_tt_get_usermm(bo->tbo.ttm) ||
	    bo->flags & AMDGPU_GEM_CREATE_VM_ALWAYS_VALID)
		return ERR_PTR(-EPERM);

	ret = ttm_bo_setup_export(&bo->tbo, &ctx);
	if (ret)
		return ERR_PTR(ret);

	buf = drm_gem_prime_export(gobj, flags);
	if (!IS_ERR(buf))
		buf->ops = &amdgpu_dmabuf_ops;

	return buf;
}
```

`ttm_bo_setup_export()` 的作用是**把这个 BO 迁移到一个「导出友好」的位置**（通常是系统内存，因为 dma-buf 的接收方不一定是 GPU，它可能要用 CPU 去读写）。同时禁止换出（`allow_res_evict = false`）——导出的内存不能被搬走。

最后 `buf->ops = &amdgpu_dmabuf_ops` 把 dma-buf 的操作表换成 amdgpu 自己的（提供 `pin`/`unpin`/`map`/`unmap` 的 amdgpu 实现）。

### G3.7.3 导入：dma-buf → GEM object

```c
// drivers/gpu/drm/drm_prime.c:968-1020
struct drm_gem_object *drm_gem_prime_import_dev(struct drm_device *dev,
					    struct dma_buf *dma_buf,
					    struct device *attach_dev)
{
	struct dma_buf_attachment *attach;
	struct sg_table *sgt;
	struct drm_gem_object *obj;
	int ret;

	if (drm_gem_is_prime_exported_dma_buf(dev, dma_buf)) {
		/*
		 * Importing dmabuf exported from our own gem increases
		 * refcount on gem itself instead of f_count of dmabuf.
		 */
		obj = dma_buf->priv;
		drm_gem_object_get(obj);
		return obj;
	}

	if (!dev->driver->gem_prime_import_sg_table)
		return ERR_PTR(-EINVAL);

	attach = dma_buf_attach(dma_buf, attach_dev);
	if (IS_ERR(attach))
		return ERR_CAST(attach);

	get_dma_buf(dma_buf);

	sgt = dma_buf_map_attachment_unlocked(attach, DMA_BIDIRECTIONAL);
	if (IS_ERR(sgt)) {
		ret = PTR_ERR(sgt);
		goto fail_detach;
	}

	obj = dev->driver->gem_prime_import_sg_table(dev, attach, sgt);
	if (IS_ERR(obj)) {
		ret = PTR_ERR(obj);
		goto fail_unmap;
	}

	obj->import_attach = attach;
	obj->resv = dma_buf->resv;

	return obj;

fail_unmap:
	dma_buf_unmap_attachment_unlocked(attach, sgt, DMA_BIDIRECTIONAL);
fail_detach:
	dma_buf_detach(dma_buf, attach);
	dma_buf_put(dma_buf);

	return ERR_PTR(ret);
}
```

这里有两条完全不同的路：

**路 A：同设备导入**（`drm_gem_is_prime_exported_dma_buf()` 为真）——直接拿 `dma_buf->priv` 那个 GEM object，加个引用就返回。**没有任何数据复制，也没有任何新的页表**。这块内存本来就在显存里，导入方只需要在自己的 VM 里给它建个 GPU 虚拟地址映射。

**路 B：跨设备导入**——要走完整的 dma-buf 流程：

1. `dma_buf_attach()` —— 导入方的设备「附加」到这个 dma-buf 上，建立两者的 peer 关系；
2. `dma_buf_map_attachment_unlocked()` —— 拿到导出方提供的 **scatter-gather 表**，里面是「物理页 → DMA 地址」的映射；
3. `gem_prime_import_sg_table()` —— 驱动用这个 sg 表建自己的 GEM object；
4. `obj->import_attach = attach; obj->resv = dma_buf->resv;` —— **把 fence（reservation）对象也共享过来**。

最后一句是同步的关键：**导入方和导出方共享同一个 `dma_resv`**，所以任何一方的 fence 等待都会等住另一方的操作，跨设备的 CPU/GPU 同步才能正确工作。

amdgpu 的导入实现同构：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_dma_buf.c:601-649
struct drm_gem_object *amdgpu_gem_prime_import(struct drm_device *dev,
					       struct dma_buf *dma_buf)
{
	struct dma_buf_attachment *attach;
	struct drm_gem_object *obj;

	if (dma_buf->ops == &amdgpu_dmabuf_ops) {
		obj = dma_buf->priv;
		if (obj->dev == dev) {
			/*
			 * Importing dmabuf exported from out own gem increases
			 * refcount on gem itself instead of f_count of dmabuf.
			 */
			drm_gem_object_get(obj);
			return obj;
		} else {
			struct ttm_resource *mem = gem_to_amdgpu_bo(obj)->tbo.resource;
			/* NPA DMA-buf can only be imported on the same device. */
			if (mem && mem->mem_type == AMDGPU_PL_NPA)
				return ERR_PTR(-EPERM);
		}
	}

	obj = amdgpu_dma_buf_create_obj(dev, dma_buf);
	if (IS_ERR(obj))
		return obj;

	attach = dma_buf_dynamic_attach(dma_buf, dev->dev,
					&amdgpu_dma_buf_attach_ops, obj);
	if (IS_ERR(attach)) {
		drm_gem_object_put(obj);
		return ERR_CAST(attach);
	}

	/*
	 * The PREEMPT domain is only correct when the attachment actually
	 * resolves to P2P access, in which case the import lives in the
	 * exporter's VRAM and consumes no host GTT pages.  Without P2P the
	 * import is staged in system memory and must count against the GTT
	 * budget normally, so drop AMDGPU_GEM_CREATE_PREEMPTIBLE again.  The
	 * BO is not published yet, so clearing the flag here is race-free.
	 */
	if (!attach->peer2peer)
		gem_to_amdgpu_bo(obj)->flags &= ~AMDGPU_GEM_CREATE_PREEMPTIBLE;

	get_dma_buf(dma_buf);
	obj->import_attach = attach;
	return obj;
}
```

这里有个很实际的细节：**「同设备」是按 `obj->dev == dev` 判断的，不是按 `dma_buf->ops` 判断**。因为 amd 和 intel 的驱动都用 dma-buf，`ops == &amdgpu_dmabuf_ops` 只说明「导出方是 amdgpu」，导出方和导入方可以不是同一块卡。

而 `attach->peer2peer` 决定跨设备访问是不是「直接 P2P」：如果是，导入方的 buffer 实际留在导出方的 VRAM 里，导入方只是在自己的 GTT 里映射了它，不额外消耗系统内存；如果不是 P2P，数据要经过系统内存中转，就要占 GTT 预算。

### G3.7.4 「导出/导入」搬运的是句柄，不是数据

这一点必须写准，因为它决定了性能预期。

**同设备共享时**：进程 A 导出、进程 B 导入，全程**零拷贝**。

B 拿到的 GEM object 就是 A 的那个（同一个 `drm_gem_object`），数据在显存里的同一块物理页。

B 要访问，只需要在**自己的 `amdgpu_vm` 里**给这块 BO 建一个新的 GPU 虚拟地址映射（`amdgpu_vm_bo_map()`，`drivers/gpu/drm/amd/amdgpu/amdgpu_vm.c:amdgpu_vm_bo_map`），并往自己的页表里写 PTE。

「各自有一套句柄」的意思是：

| | 进程 A | 进程 B |
| --- | --- | --- |
| GEM handle | `file_priv->object_idr` 里的 id | 自己的 idr 里的另一个 id |
| GEM object | **同一个 `drm_gem_object`** | **同一个** |
| GPU 虚拟地址 | A 的 VM 里的某个地址 | B 的 VM 里的**另一个**地址 |
| 页表 | A 的 `amdgpu_vm` | B 的 `amdgpu_vm` |
| 物理页 | **同一批** | **同一批** |

所以「共享显存」的准确含义是：**共享物理页，不共享地址空间**。两个进程的 GPU 虚拟地址可以完全不同，指向同一块物理内存。

**跨设备时**：数据可能需要搬运（通过 PCIe P2P 或系统内存中转），但这由 dma-buf 的 `peer2peer` 协商结果决定，不是 PRIME 机制本身强制拷贝。

**跨 API（Vulkan ↔ OpenGL）为什么能共享**：因为 Vulkan 和 OpenGL 都跑在同一个 DRM 驱动上，用的是同一套 GEM/TTM 抽象。

Vulkan 创建一个 buffer，导出成 dma-buf；OpenGL 用 `eglImageTargetRenderbufferStorage` / `GL_OES_EGL_image` 导入这个 dma-buf。

**两边看到的是同一个 `drm_gem_object`，同一个物理页**。

这也解释了为什么 Vulkan 的 `VK_EXT_external_memory_fd` 和 OpenGL 的 `GL_OES_EGL_image` 是配套的：它们都是 dma-buf 的胶水层。

## G3.8 显存不够时的连锁反应

把前面几节的碎片拼起来，「显存不足」在 Linux 里是一条完整的因果链：

### G3.8.1 第一步：分配返回 -EBUSY，触发换页

`ttm_bo_alloc_at_place()` 拿到的 `-ENOSPC` 会被转成 `-EBUSY`（`drivers/gpu/drm/ttm/ttm_bo.c:ttm_bo_alloc_at_place`），`ttm_bo_alloc_resource()` 看到 `-EBUSY` 就调 `ttm_bo_evict_alloc()`，去 LRU 上找牺牲品。

### G3.8.2 第二步：换页本身也可能失败

被踢的 BO 要搬到新落点。如果连「给被踢的 BO 找新家」都做不到（系统内存也满了），就会打日志：

```c
// drivers/gpu/drm/ttm/ttm_bo.c:385-393
	ret = ttm_bo_mem_space(bo, &placement, &evict_mem, ctx);
	if (ret) {
		if (ret != -ERESTARTSYS) {
			pr_err("Failed to find memory space for buffer 0x%p eviction\n",
			       bo);
			ttm_bo_mem_space_debug(bo, &placement);
		}
		goto out;
	}
```

以及搬移失败时的：

```c
// drivers/gpu/drm/ttm/ttm_bo.c:403-407
	if (ret) {
		ttm_resource_free(bo, &evict_mem);
		if (ret != -ERESTARTSYS && ret != -EINTR)
			pr_err("Buffer eviction failed\n");
	}
```

这两条是**排查显存问题最值得先 grep 的日志**。

### G3.8.3 第三步：退到 GTT

如果 VRAM 满了但 GTT 还能用，`amdgpu_bo_placement_from_domain()` 里给 GTT 打上的 `TTM_PL_FLAG_FALLBACK` 会让 TTM 在换页路径上选择 GTT。这就是「显存不足时用系统内存顶上」在代码里的确切落点。

amdgpu 的 `amdgpu_gem_create_ioctl()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_gem.c:amdgpu_gem_create_ioctl`）里还有一层**用户态层面的重试**：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_gem.c:508-524
retry:
	r = amdgpu_gem_object_create(adev, size, args->in.alignment,
				     initial_domain,
				     flags, ttm_bo_type_device, resv, &gobj, fpriv->xcp_id + 1);
	if (r && r != -ERESTARTSYS) {
		if (flags & AMDGPU_GEM_CREATE_CPU_ACCESS_REQUIRED) {
			flags &= ~AMDGPU_GEM_CREATE_CPU_ACCESS_REQUIRED;
			goto retry;
		}

		if (initial_domain == AMDGPU_GEM_DOMAIN_VRAM) {
			initial_domain |= AMDGPU_GEM_DOMAIN_GTT;
			goto retry;
		}
		DRM_DEBUG("Failed to allocate GEM object (%llu, %d, %llu, %d)\n",
				size, initial_domain, args->in.alignment, r);
	}
```

两段降级策略：

1. 分配失败且要求 CPU 可访问 → **去掉 CPU 可访问要求**重试（因为「必须在可见 VRAM 里」这个约束很严格，去掉之后可以放进不可见显存）；
2. 还是失败 → **把 GTT 加进 domain** 重试（先要显存，不行就接受 GTT）。

这个顺序是刻意的：**先保「在显存里」，再保「CPU 能直接访问」**。因为 GPU 跑得快，而 CPU 直接访问慢。

### G3.8.4 第四步：彻底失败，用户态收到 -ENOMEM

所有落点都试过还是不行，`ttm_bo_validate()` 会把 `-ENOSPC` 翻译成 `-ENOMEM`：

```c
// drivers/gpu/drm/ttm/ttm_bo.c:1134-1137
	/* For backward compatibility with userspace */
	if (ret == -ENOSPC)
		return bo->bdev->alloc_flags & TTM_ALLOCATION_PROPAGATE_ENOSPC ?
		       ret : -ENOMEM;
```

**为什么翻译？** 因为老的用户态（和老的驱动）只认 `-ENOMEM` 表示「显存不够」，不认 `-ENOSPC`（那是块设备「没空间」的传统 errno）。这是内核里典型的历史包袱——用 `TTM_ALLOCATION_PROPAGATE_ENOSPC` 保留新语义。

所以用户态看到的 `ENOMEM` 到底是「系统内存不够」还是「显存不够」，从 errno 上分不出来。**要区分只能看 dmesg 和 debugfs。**

### G3.8.5 第五步：GPU OOM 与进程被杀

还有一种情况是「显存分配成功了，但 GPU 执行时发现内存不足」——GPU page fault 找不到映射，或者内存控制器报 out-of-memory。amdgpu 的 page fault 处理会打日志（`amdgpu_vm_fault_info` 相关），最终可能导致：

- GPU 被 reset（`amdgpu_device_reset()`），此时该卡上所有进程的命令提交都作废，`amdgpu_vm_generation()` 变化，用户态的 `VK_ERROR_DEVICE_LOST` 就是这么来的；
- 或者内核 OOM killer 出手——如果 GPU 驱动的内存统计被算进 cgroup 的 memory limit，GPU 内存吃紧会导致整个 cgroup 被 OOM kill。

后者在容器场景里特别容易踩：cgroup 里限制的是「进程内存」，但 GPU 显存的占用是通过 `dmem_cgroup`（device memory cgroup）单独管理的，两套计费。

## G3.9 排查手册

按「先看什么、多久看一次」的顺序排：

### G3.9.1 显存总量与用量（sysfs，最快）

```bash
# VRAM 总量（字节）
cat /sys/class/drm/card0/device/mem_info_vram_total
# CPU 可见的那部分 VRAM（BAR 窗口覆盖的）
cat /sys/class/drm/card0/device/mem_info_vis_vram_total
# 已用的 VRAM
cat /sys/class/drm/card0/device/mem_info_vram_used
# 已用的可见 VRAM
cat /sys/class/drm/card0/device/mem_info_vis_vram_used
# GTT 总量 / 已用
cat /sys/class/drm/card0/device/mem_info_gtt_total
cat /sys/class/drm/card0/device/mem_info_gtt_used
```

这些节点由 `drivers/gpu/drm/amd/amdgpu/amdgpu_vram_mgr.c:mem_info_vram_total` 和 `drivers/gpu/drm/amd/amdgpu/amdgpu_gtt_mgr.c:mem_info_gtt_total` 这两组 `DEVICE_ATTR` 注册。

**`mem_info_vis_vram_used` 接近 `mem_info_vis_vram_total` 是显示问题的第一嫌疑**——可见区被占满，新来的显示 buffer 就没地方放。

### G3.9.2 内核日志

```bash
dmesg | grep -i -E "amdgpu|ttm|gtt"
```

重点看这几类：

| 日志 | 含义 |
| --- | --- |
| `Failed to find memory space for buffer 0x... eviction` | 被踢的 BO 连新家都找不到——系统内存也紧张（`ttm_bo.c:ttm_bo_evict`） |
| `Buffer eviction failed` | 换页搬移失败 |
| `Failed to allocate GEM object (...)` | 驱动层分配彻底失败（`amdgpu_gem.c:amdgpu_gem_create_ioctl`，DEBUG 级别） |
| `Failed initializing GTT heap` / `Failed initializing VRAM heap` | 初始化阶段就缺内存 |
| `Capping GTT to %uM to not exceed available system memory` | GTT 被截断到物理内存上限（`amdgpu_ttm.c:amdgpu_ttm_init`） |
| `Out of memory` + `amdgpu` | GPU 侧 OOM |
| `GPU fault` / `page fault` | GPU 访问了没映射的地址 |

### G3.9.3 每个进程的 buffer 明细（debugfs）

```bash
cat /sys/kernel/debug/dri/0/amdgpu_gem_info
```

这个节点由 `amdgpu_debugfs_gem_init()`（`drivers/gpu/drm/amd/amdgpu/amdgpu_gem.c:amdgpu_debugfs_gem_init`）创建。

内容是按进程分组列出每个 GEM 对象的 id 和详细信息（`amdgpu_bo_print_info()`，`drivers/gpu/drm/amd/amdgpu/amdgpu_object.c:amdgpu_bo_print_info`）。

**「哪个进程吃掉了显存」这个问题，答案在这个文件里。**

```bash
# 页表映射情况
cat /sys/kernel/debug/dri/0/vm_pagetable_info
# VM 信息
cat /sys/kernel/debug/dri/0/amdgpu_vm_info
```

### G3.9.4 主动触发换页

```bash
# 强制把能换的 buffer 换出（写 1 触发）
echo 1 > /sys/kernel/debug/dri/0/amdgpu_evict_vram
echo 1 > /sys/kernel/debug/dri/0/amdgpu_evict_gtt
```

节点由 `drivers/gpu/drm/amd/amdgpu/amdgpu_debugfs.c:amdgpu_debugfs_init` 注册（`amdgpu_evict_vram` / `amdgpu_evict_gtt` 各一次 `debugfs_create_file()`）。**这是验证「是不是显存不足导致程序变慢」的最快手段**：换完之后程序明显变快，说明它之前在显存不足的环境里挣扎。

### G3.9.5 CMA 与 GPU 的关系

```bash
grep -i cma /proc/meminfo
```

`CmaTotal` / `CmaFree` 来自 `fs/proc/meminfo.c:meminfo_proc_show`：

```c
// fs/proc/meminfo.c:154-158
#ifdef CONFIG_CMA
	show_val_kb(m, "CmaTotal:       ", totalcma_pages);
	show_val_kb(m, "CmaFree:        ",
		    global_zone_page_state(NR_FREE_CMA_PAGES));
#endif
```

**CMA（Contiguous Memory Allocator）和 GPU 的关系，需要说准**：

- CMA 是内核的一个**通用**连续内存分配器。它在启动时预留一片物理内存，只能整块整块地分配/释放。
- 任何驱动调用 `dma_alloc_coherent()` / `dma_alloc_attrs()` 时，默认的 DMA ops 会先尝试 `dma_alloc_contiguous()`（`kernel/dma/ops_helpers.c:dma_alloc_contiguous`、`kernel/dma/direct.c:__dma_direct_alloc_pages`），那里会去 CMA 要内存：

```c
// kernel/dma/contiguous.c:415-444
struct page *dma_alloc_contiguous(struct device *dev, size_t size, gfp_t gfp)
{
#ifdef CONFIG_DMA_NUMA_CMA
	int nid = dev_to_node(dev);
#endif

	/* CMA can be used only in the context which permits sleeping */
	if (!gfpflags_allow_blocking(gfp))
		return NULL;
	if (dev->cma_area)
		return cma_alloc_aligned(dev->cma_area, size, gfp);
	if (size <= PAGE_SIZE)
		return NULL;

#ifdef CONFIG_DMA_NUMA_CMA
	if (nid != NUMA_NO_NODE && !(gfp & (GFP_DMA | GFP_DMA32))) {
		struct cma *cma = dma_contiguous_numa_area[nid];
		struct page *page;
		if (cma) {
			page = cma_alloc_aligned(cma, size, gfp);
			if (page)
				return page;
		}
	}
#endif
	if (!dma_contiguous_default_area)
		return NULL;

	return cma_alloc_aligned(dma_contiguous_default_area, size, gfp);
}
```

注意这个函数的签名是 `struct device *dev`——**它接受的是通用设备，不是 DRM 设备**。

而且里面有一条重要约束：`size <= PAGE_SIZE` 直接返回 NULL——**一页大小的分配根本不走 CMA**，因为单页内的地址天然连续，没必要浪费 CMA 内存。

函数体里 `if (dev->cma_area)` 说明**设备专属的 CMA 区域优先**，其次是 per-NUMA CMA，最后才回落到全局默认 CMA。

- **amdgpu 的显存（VRAM）不走 CMA**。VRAM 是显卡自己的 DRAM，用 DRM buddy 分配器管理（`amdgpu_vram_mgr_new()`）。
- 但 **amdgpu 的部分系统内存分配走 DMA API**，会间接触达 CMA。例如 IH（中断处理）ring：

```c
// drivers/gpu/drm/amd/amdgpu/amdgpu_ih.c:65-66
		ih->ring = dma_alloc_coherent(adev->dev, ih->ring_size + 8,
					      &dma_addr, GFP_KERNEL);
```

- 还有一类驱动（intel 的 i915 早期实现、部分嵌入式 GPU）把「显存」直接做成系统内存里的连续块（GGEM），那种实现下 CMA 就是显存的来源。

所以排查时的判据是：**`CmaFree` 很低 + GPU 分配失败**，说明问题出在「GPU 需要连续系统内存」这条路上；**`CmaFree` 正常 + GPU 分配失败**，说明问题出在 VRAM 容量或者 GART/GTT 上，跟 CMA 无关。

顺带一提，TTM 的 GTT 池在设备不支持 64 位 DMA 时会走 DMA32 池（`TTM_ALLOCATION_POOL_USE_DMA32`，见 `amdgpu_ttm_init()`，`drivers/gpu/drm/amd/amdgpu/amdgpu_ttm.c:amdgpu_ttm_init`），DMA32 的 4G 以下限制也可能逼着驱动去用 CMA。

### G3.9.6 常用命令速查

```bash
# 1. 驱动在不在、模块参数是什么
lsmod | grep -i amdgpu
cat /proc/cmdline | grep -i amdgpu
modinfo amdgpu | head -40

# 2. 显存总量/用量
cat /sys/class/drm/card0/device/mem_info_vram_total
cat /sys/class/drm/card0/device/mem_info_vram_used

# 3. BAR 配置（上一篇的内容，这里用来对照可见 VRAM）
lspci -vv -s <slot> | grep -i -E "memory|bar"

# 4. 内核日志
dmesg | grep -i -E "amdgpu|ttm|gtt"

# 5. 每个进程的 buffer
cat /sys/kernel/debug/dri/0/amdgpu_gem_info

# 6. 系统内存
grep -i -E "cma|commit" /proc/meminfo

# 7. cgroup 层面的 GPU 内存限制（dmem cgroup）
cat /sys/fs/cgroup/memory.stat | grep -i -E "vram|gtt"
```

## G3.10 动手：亲手看一次显存分配

如果你手边有 AMD 显卡（没有的话读代码也行），下面这一串能把前面讲的东西全部对上：

**第一步，看驱动认了多少显存。**

```bash
dmesg | grep -i -E "amdgpu.*VRAM|amdgpu.*GTT"
```

输出里应该能看到类似 `8192M of VRAM memory ready` 和 `32768M of GTT memory ready`。**GTT 通常比 VRAM 大得多**——因为它是系统内存的窗口。注意这行 `Capping GTT to ...` 只在 APU 上出现。

**第二步，确认 BAR 窗口和可见 VRAM 的关系。**

```bash
lspci -vv -s $(lspci | grep -i vga | cut -d' ' -f1) | grep -A2 "Memory at"
cat /sys/class/drm/card0/device/mem_info_vis_vram_total
```

**可见 VRAM 应该等于 BAR 的大小**（APU 除外）。如果 `mem_info_vis_vram_total` 是 0 或者很小，说明这块卡没开「大 BAR」，CPU 只能摸到 256MB 左右的显存——这时候 `AMDGPU_GEM_CREATE_CPU_ACCESS_REQUIRED` 的 buffer 会被挤到很小的可见区里。

**第三步，分配一块显存并观察。**

用 `drm_info`（`drm-tools`）或者自己写个小程序调 `AMDGPU_GEM_CREATE`。分配完立刻看：

```bash
cat /sys/class/drm/card0/device/mem_info_vram_used
cat /sys/kernel/debug/dri/0/amdgpu_gem_info | head -30
```

`amdgpu_gem_info` 里每个进程下面会列出它持有的 buffer。**把这里的 id 和用户态拿到的 handle 对上**，你就亲眼看到了「handle → GEM object → BO → resource」这条链。

**第四步，测试换页。**

```bash
# 分配一大块显存占满
# 然后：
echo 1 > /sys/kernel/debug/dri/0/amdgpu_evict_vram
dmesg | tail -20
```

如果显存被换出，你会看到 `amdgpu` 的换页日志；再看 `mem_info_vram_used` 会下降，`mem_info_gtt_used` 会上升。**这就是「显存不足时用系统内存顶上」在你机器上的样子。**

**第五步，验证共享是零拷贝。**

```bash
# 进程 A 导出 fd
export DISPLAY=:0
# 用 x11 相关工具或自己写程序导出
# 进程 B 导入后，在两边都看：
cat /sys/kernel/debug/dri/0/amdgpu_gem_info
```

如果两边看到的是**同一个 GEM object**（同样的物理页、同样的 VRAM 偏移），那就是零拷贝；如果显存用量翻倍了，说明走了拷贝路径。

---

## G3.11 小结与落点

这一篇的核心链条是：

```
TTM（放哪儿） → GEM（用户态怎么引用） → amdgpu（具体怎么实现）
                                        → 页表（GPU 怎么找到它） → dma-buf（怎么共享）
```

下次遇到具体问题，按这个顺序查：

| 症状 | 先看哪里 |
| --- | --- |
| 「显存不够」 | `mem_info_vram_used` vs `mem_info_vram_total`；`dmesg \| grep -i ttm` |
| 「程序跑得特别慢，像是显存不够」 | `echo 1 > /sys/kernel/debug/dri/0/amdgpu_evict_vram` 前后对比 |
| 「只有一小块显存可用」 | `mem_info_vis_vram_total` vs `mem_info_vram_total`（BAR 是不是小 BAR） |
| 「CPU 访问显存很慢 / 数据不一致」 | 查 `AMDGPU_PTE_SNOOPED` / `AMDGPU_PTE_SYSTEM` 的判定（`amdgpu_ttm_tt_pde_flags()`，`drivers/gpu/drm/amd/amdgpu/amdgpu_ttm.c:amdgpu_ttm_tt_pde_flags`） |
| 「两个进程共享显存是不是拷贝了」 | `amdgpu_gem_info` 里看是不是同一个 GEM object；`drm_gem_prime_import_dev()` 的 `drm_gem_is_prime_exported_dma_buf()` 分支（`drivers/gpu/drm/drm_prime.c:drm_gem_is_prime_exported_dma_buf`） |
| 「GPU 地址空间不够用 / VMID 耗尽」 | `AMDGPU_NUM_VMID` = 16（`drivers/gpu/drm/amd/amdgpu/amdgpu_ids.h:AMDGPU_NUM_VMID`） |
| 「系统内存也不够」 | `/proc/meminfo` 的 `CmaFree`、`MemAvailable`；`kernel/dma/contiguous.c:dma_alloc_contiguous` 的 CMA 路径 |

## G3.12 下一章

下一章是 **[G4 命令提交与调度：一次 GPU 任务是怎么下发的](G4-命令提交与调度-一次GPU任务是怎么下发的.md)**。
先回 [学习路线](../../L1-getting-started/linux源码学习之路.md) 看全貌。

这一章解决的是「显存从哪来」，下一章解决「活怎么干」：用户态把一串命令
包进 ring buffer、敲一下 doorbell，内核的 `drm_sched` 怎么排队列、
怎么把命令包翻译成硬件能懂的格式、中断回来之后 fence 怎么告诉用户态「这批活干完了」。

读完下一章，显存和命令就接上了 —— 那是 GPU 这条线真正跑起来的样子。
