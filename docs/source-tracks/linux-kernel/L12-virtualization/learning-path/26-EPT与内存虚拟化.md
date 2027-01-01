---
description: "guest 物理地址怎么落到 host 物理页：EPT violation 的处理链、tdp_mmu 与 shadow page table 的分工、MMU notifier 怎么和内存回收联动，以及气球与 free page reporting 怎么把空闲内存还给 host。"
---

# EPT 与内存虚拟化

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | guest 物理地址到 host 物理页的完整链路（memslot → HVA → PFN → SPTE）、EPT violation 从 `handle_ept_violation` 到 `kvm_tdp_mmu_map` 的处理链、`tdp_mmu` 与 shadow page table 两套代码的分工、2M/1G 大页的决策（`kvm_mmu_max_mapping_level` / `host_pfn_mapping_level` / `kvm_mmu_hugepage_adjust`）、MMU notifier 与 host 内存回收的联动、TLB 与 EPT 缓存的失效路径，以及 virtio-balloon 与 free page reporting。全部行号对着 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`）核过。 | 2026-12-07 |

> 目标：把「guest 访问一个地址，host 上到底发生了什么」拆到函数和字段这一层。读完你应该能回答：
>
> - 一个 guest 物理地址是怎么一步步变成 host 物理页的？中间经过哪几层？
> - 一次 EPT violation 从硬件退出到页表建好，经过哪些函数？哪一步会去拿 host 的页？
> - `tdp_mmu` 是什么？为什么 KVM 里有两套建 SPTE 的代码？
> - 2M / 1G 大页为什么重要？KVM 凭什么决定能用多大的页？
> - host 把一个页回收掉之后，KVM 怎么知道要把它从 EPT 里拆掉？
> - 气球（balloon）和 free page reporting 各自在做什么，差别在哪？
>
> 行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`）。

## 26.1 先划边界：两层地址转换

第 25 篇说过，开了 EPT 之后 guest 改自己的页表不需要退出。原因是硬件做了两层转换：

1. guest 虚拟地址 → guest 物理地址（GVA → GPA）：走 **guest 自己的页表**，CR3 是 guest 的；
2. guest 物理地址 → host 物理地址（GPA → HPA）：走 **EPT**，根指针在 VMCS 的 `EPT_POINTER` 字段里（`arch/x86/include/asm/vmx.h:vmcs_field`）。

第一层 KVM 完全不参与 —— 这是 EPT 相对 shadow page table 最大的收益。第二层是 KVM 的全部工作：维护一棵把 GPA 映射到 HPA 的页表，guest 访问到没映射的 GPA 时硬件报 EPT violation，KVM 补上映射。

这篇只讲第二层。不讲嵌套（EPT 之上再套一层）、不讲 TDX 的私有内存（`PFERR_PRIVATE_ACCESS` 那条分支会提到但不展开）、不讲 gmem。

一个数字先摆出来：一次 EPT violation 的代价在几百到几千个周期之间，而 guest 自己的缺页只是几十个周期。所以这一层的全部工程目标只有一个 —— **让缺页尽量少发生，且发生时尽量便宜**。

## 26.2 一个 GPA 怎么落到 host 物理页

链路上有四层对象，一步都不能省：

**memslot**。QEMU 用 `KVM_SET_USER_MEMORY_REGION` 告诉内核「guest 物理地址 [gpa_base, gpa_base+size) 对应我进程里的 [hva_base, hva_base+size)」。这就是 memslot。它是 GPA → HVA 的映射表。

**HVA**。host 上一个普通的虚拟地址。QEMU 的 guest RAM 就是它自己进程里 `mmap` 出来的一大块。

**PFN**。host 的物理页帧号。HVA → PFN 要走 host 内核自己的页表，这就是 `get_user_pages` 那一套。

**SPTE**。KVM 写在 EPT 里的表项，内容是「GPA X → PFN Y，权限 Z」。

所以一次缺页的动作是：GPA → 查 memslot 得 HVA → 在 host 页表里把 HVA 解析成 PFN → 写一条 SPTE。中间的每一步都可能失败，失败就对应不同的返回码。

## 26.3 EPT violation 的处理链

硬件报 EPT violation 退出，第 25.9 节那张表把原因码 `EXIT_REASON_EPT_VIOLATION` 分派给 `handle_ept_violation`（`arch/x86/kvm/vmx/vmx.c:handle_ept_violation`）。

它做两件事：从 VMCS 读出出错的 GPA（`GUEST_PHYSICAL_ADDRESS` 字段），然后把它和 `EXIT_QUALIFICATION` 一起交给公共部分：

```c
// arch/x86/kvm/vmx/common.h:136-170
static inline int __vt_handle_ept_violation(struct kvm_vcpu *vcpu, gpa_t gpa,
					    unsigned long exit_qualification)
{
	u64 error_code;

	/* Is it a write fault? */
	error_code = (exit_qualification & EPT_VIOLATION_ACC_WRITE)
		      ? PFERR_WRITE_MASK : 0;
	/* Is it a fetch fault? */
	error_code |= (exit_qualification & EPT_VIOLATION_ACC_INSTR)
		      ? PFERR_FETCH_MASK : 0;
	/* ept page table entry is present?  */
	error_code |= (exit_qualification &
		       (EPT_VIOLATION_PROT_MASK & ~EPT_VIOLATION_PROT_USER_EXEC))
		      ? PFERR_PRESENT_MASK : 0;

	if (mmu_has_mbec(vcpu->arch.mmu))
		error_code |= (exit_qualification & EPT_VIOLATION_PROT_USER_EXEC)
			      ? PFERR_PRESENT_MASK : 0;

	if (exit_qualification & EPT_VIOLATION_GVA_IS_VALID) {
		if (exit_qualification & EPT_VIOLATION_GVA_TRANSLATED) {
			error_code |= PFERR_GUEST_FINAL_MASK;
			if (exit_qualification & EPT_VIOLATION_GVA_USER)
				error_code |= PFERR_USER_MASK;
		} else {
			error_code |= PFERR_GUEST_PAGE_MASK;
		}
	}

	if (vt_is_tdx_private_gpa(vcpu->kvm, gpa))
		error_code |= PFERR_PRIVATE_ACCESS;

	return kvm_mmu_page_fault(vcpu, gpa, error_code, NULL, 0);
}
```

这段代码做的事是**翻译**：把 EPT violation 的 `EXIT_QUALIFICATION` 位域，翻译成 x86 页错误码（`PFERR_*`）那套格式。为什么要翻译？因为 MMU 这一层是 x86 架构共用的 —— 无论缺页来自 guest 自己的 `#PF`、shadow page table、还是 EPT violation，后面走的是同一条路径。

两个细节值得注意。`EPT_VIOLATION_PROT_MASK` 里排除掉了 `PROT_USER_EXEC`，只有开了 MBEC（mode-based execution control）的 VM 才会把它算进 `PFERR_PRESENT_MASK`。

而 `EPT_VIOLATION_GVA_IS_VALID` 那段处理的是「硬件额外给了 GVA」的情况。Intel 在某些配置下会同时给出 guest 虚拟地址，KVM 用它来区分「guest 页表自己缺页」和「EPT 缺页」—— 前者（`PFERR_GUEST_PAGE_MASK`）要注入异常给 guest，后者自己补。

后面的链路是这样的：

```mermaid
flowchart TD
  A["EPT violation<br/>handle_ept_violation"] --> B["__vt_handle_ept_violation<br/>翻译成 PFERR_*"]
  B --> C["kvm_mmu_page_fault<br/>mmu.c:6662"]
  C --> D["kvm_mmu_do_page_fault<br/>填 struct kvm_page_fault"]
  D --> E["kvm_tdp_page_fault<br/>按 tdp_mmu_enabled 分岔"]
  E --> F["kvm_tdp_mmu_page_fault<br/>拿 PFN + 拿 mmu_lock"]
  F --> G["kvm_tdp_mmu_map<br/>逐层建 SPTE"]
```

`kvm_mmu_page_fault` 是所有缺页的入口：

```c
// arch/x86/kvm/mmu/mmu.c:6662-6716
int noinline kvm_mmu_page_fault(struct kvm_vcpu *vcpu, gpa_t cr2_or_gpa, u64 error_code,
			       void *insn, int insn_len)
{
	int r, emulation_type = EMULTYPE_PF;
	bool direct = vcpu->arch.mmu->root_role.direct;

	if (WARN_ON_ONCE(!VALID_PAGE(vcpu->arch.mmu->root.hpa)))
		return RET_PF_RETRY;

	/*
	 * Except for reserved faults (emulated MMIO is shared-only), set the
	 * PFERR_PRIVATE_ACCESS flag for software-protected VMs based on the gfn's
	 * current attributes, which are the source of truth for such VMs.  Note,
	 * this wrong for nested MMUs as the GPA is an L2 GPA, but KVM doesn't
	 * currently supported nested virtualization (among many other things)
	 * for software-protected VMs.
	 */
	if (IS_ENABLED(CONFIG_KVM_SW_PROTECTED_VM) &&
	    !(error_code & PFERR_RSVD_MASK) &&
	    vcpu->kvm->arch.vm_type == KVM_X86_SW_PROTECTED_VM &&
	    kvm_is_private_gfn(vcpu->kvm, gpa_to_gfn(cr2_or_gpa)))
		error_code |= PFERR_PRIVATE_ACCESS;

	r = RET_PF_INVALID;
	if (unlikely(error_code & PFERR_RSVD_MASK)) {
		if (KVM_BUG_ON(error_code & PFERR_PRIVATE_ACCESS, vcpu->kvm))
			return -EIO;

		r = handle_mmio_page_fault(vcpu, cr2_or_gpa, direct);
		if (r == RET_PF_EMULATE)
			goto emulate;
	}

	if (r == RET_PF_INVALID) {
		vcpu->stat.pf_taken++;

		r = kvm_mmu_do_page_fault(vcpu, cr2_or_gpa, error_code, false,
					  &emulation_type, NULL);
		if (KVM_BUG_ON(r == RET_PF_INVALID, vcpu->kvm))
			return -EIO;
	}

	if (r < 0)
		return r;

	if (r == RET_PF_WRITE_PROTECTED)
		r = kvm_mmu_write_protect_fault(vcpu, cr2_or_gpa, error_code,
						&emulation_type);

	if (r == RET_PF_FIXED)
		vcpu->stat.pf_fixed++;
	else if (r == RET_PF_EMULATE)
		vcpu->stat.pf_emulate++;
	else if (r == RET_PF_SPURIOUS)
		vcpu->stat.pf_spurious++;
```

三个分支值得记住。

`PFERR_RSVD_MASK` 那条是 **MMIO 快速路径**。guest 访问设备内存时，KVM 会在 EPT 里塞一条「保留位被置」的 SPTE —— 硬件访问到它会报 EPT misconfig，KVM 认出这个特征就知道「这是 MMIO，不是真缺页」，走 `handle_mmio_page_fault`。这条路径的存在是为了避免每次 MMIO 都从零开始解析。

`RET_PF_WRITE_PROTECTED` 那条是脏页跟踪。KVM 要给 QEMU 报「哪些页被 guest 写过」，做法是把 SPTE 写成只读，guest 一写就触发 EPT violation，KVM 把这一页记进脏位图。

三个统计计数（`pf_fixed` / `pf_emulate` / `pf_spurious`）会出现在 `perf kvm stat` 的输出里，是判断「缺页到底花在哪儿」的第一手数据。

把[两层地址转换](/labs/linux-kernel/#ept)中的地址从 3 KiB 挪到 4 KiB，先让第一层缺项，再让第二层缺项。两次各停在哪一步？

## 26.4 struct kvm_page_fault：一次缺页的全部输入

`kvm_mmu_do_page_fault` 把散在各处的信息收进一个结构体：

```c
// arch/x86/kvm/mmu/mmu.c:5048-5091
static int kvm_mmu_do_page_fault(struct kvm_vcpu *vcpu, gpa_t cr2_or_gpa,
				 u64 err, bool prefetch, int *emulation_type,
				 u8 *level)
{
	struct kvm_page_fault fault = {
		.addr = cr2_or_gpa,
		.error_code = err,
		.exec = err & PFERR_FETCH_MASK,
		.write = err & PFERR_WRITE_MASK,
		.present = err & PFERR_PRESENT_MASK,
		.rsvd = err & PFERR_RSVD_MASK,
		.user = err & PFERR_USER_MASK,
		.prefetch = prefetch,
		.is_tdp = likely(vcpu->arch.mmu->page_fault == kvm_tdp_page_fault),
		.nx_huge_page_workaround_enabled =
			is_nx_huge_page_enabled(vcpu->kvm),

		.max_level = KVM_MAX_HUGEPAGE_LEVEL,
		.req_level = PG_LEVEL_4K,
		.goal_level = PG_LEVEL_4K,
		.is_private = err & PFERR_PRIVATE_ACCESS,

		.pfn = KVM_PFN_ERR_FAULT,
	};
	int r;

	if (vcpu->arch.mmu->root_role.direct) {
		/*
		 * Things like memslots don't understand the concept of a shared
		 * bit. Strip it so that the GFN can be used like normal, and the
		 * fault.addr can be used when the shared bit is needed.
		 */
		fault.gfn = gpa_to_gfn(fault.addr) & ~kvm_gfn_direct_bits(vcpu->kvm);
		fault.slot = kvm_vcpu_gfn_to_memslot(vcpu, fault.gfn);
	}

	/*
	 * With retpoline being active an indirect call is rather expensive,
	 * so do a direct call in the most common case.
	 */
	if (IS_ENABLED(CONFIG_MITIGATION_RETPOLINE) && fault.is_tdp)
		r = kvm_tdp_page_fault(vcpu, &fault);
	else
		r = vcpu->arch.mmu->page_fault(vcpu, &fault);
```

三个层级字段是这篇后面所有讨论的核心：

- `max_level`：这次缺页**允许**用的最大页大小。初始化成 `KVM_MAX_HUGEPAGE_LEVEL`（2M 或 1G，取决于 CPU）。
- `req_level`：这个 GFN **实际能用**的页大小。由 `kvm_mmu_max_mapping_level` 算出来。
- `goal_level`：最终**打算**建的页大小。等于 `req_level`，除非中途被 iTLB multihit 的 workaround 降级。

`fault.is_tdp` 这个字段的判定方式很有意思 —— 直接比较函数指针：`vcpu->arch.mmu->page_fault == kvm_tdp_page_fault`。MMU 上下文在初始化时把 `page_fault` 挂到不同的函数上，运行时靠这个字段分流。开了 retpoline 时直接调用，省一次间接跳转。

## 26.5 tdp_mmu：为什么有两套建页表的代码

`kvm_tdp_page_fault` 是个三行的岔路口：

```c
// arch/x86/kvm/mmu/mmu.c:5038-5046
static int kvm_tdp_page_fault(struct kvm_vcpu *vcpu, struct kvm_page_fault *fault)
{
#ifdef CONFIG_X86_64
	if (tdp_mmu_enabled)
		return kvm_tdp_mmu_page_fault(vcpu, fault);
#endif

	return direct_page_fault(vcpu, fault);
}
```

`tdp_mmu_enabled` 是一个模块参数控制的开关：

```c
// arch/x86/kvm/mmu/mmu.c:112-119
#ifdef CONFIG_X86_64
bool __read_mostly tdp_mmu_enabled = true;
module_param_named(tdp_mmu, tdp_mmu_enabled, bool, 0444);
EXPORT_SYMBOL_FOR_KVM_INTERNAL(tdp_mmu_enabled);
#endif

bool __read_mostly eager_page_split = true;
module_param(eager_page_split, bool, 0644);
```

两套代码做的是同一件事（给 GPA 建 SPTE），区别在并发模型：

| | `direct_page_fault`（老） | `kvm_tdp_mmu_page_fault`（tdp_mmu） |
| --- | --- | --- |
| 锁 | 写锁 `mmu_lock`，一个 vCPU 改页表时其他全等 | 读锁 `mmu_lock` + RCU，改 SPTE 用原子操作 |
| 页表页的生命周期 | 挂在 shadow page 的哈希表上，引用计数 | RCU 保护，读者无锁遍历 |
| 失效（zap） | 拿写锁 | 拿写锁，但只 zap 叶子，读者不会被整体挡住 |
| 缺页重试 | 换页表根要全量 zap | 增量得多，改一棵子树不影响别的 |

tdp_mmu 的入口：

```c
// arch/x86/kvm/mmu/mmu.c:5003-5035
static int kvm_tdp_mmu_page_fault(struct kvm_vcpu *vcpu,
				  struct kvm_page_fault *fault)
{
	int r;

	if (page_fault_handle_page_track(vcpu, fault))
		return RET_PF_WRITE_PROTECTED;

	r = fast_page_fault(vcpu, fault);
	if (r != RET_PF_INVALID)
		return r;

	r = mmu_topup_memory_caches(vcpu, false);
	if (r)
		return r;

	r = kvm_mmu_faultin_pfn(vcpu, fault, ACC_ALL);
	if (r != RET_PF_CONTINUE)
		return r;

	r = RET_PF_RETRY;
	read_lock(&vcpu->kvm->mmu_lock);

	if (is_page_fault_stale(vcpu, fault))
		goto out_unlock;

	r = kvm_tdp_mmu_map(vcpu, fault);

out_unlock:
	kvm_mmu_finish_page_fault(vcpu, fault, r);
	read_unlock(&vcpu->kvm->mmu_lock);
	return r;
}
```

顺序值得读：`fast_page_fault` 先试着不加锁把 SPTE 的权限位改一下（很多缺页只是权限不够，不是没映射）；不行再 `kvm_mmu_faultin_pfn` 去 host 拿 PFN；**然后**才拿 `mmu_lock` 的读锁。

注意拿的是**读锁**。这意味着多个 vCPU 可以同时在里面建 SPTE —— 靠的是 SPTE 本身的原子 CAS（`tdp_mmu_set_spte` 里那一套），而不是锁。这也是 tdp_mmu 能在 100+ vCPU 的机器上撑住的原因。

`is_page_fault_stale` 是重试的最后一道闸：根被换掉了、或者有相关的 MMU notifier 事件刚发生，就返回 `RET_PF_RETRY` 让 guest 重跑那条指令。

真正建表的是 `kvm_tdp_mmu_map`：

```c
// arch/x86/kvm/mmu/tdp_mmu.c:1217-1263
int kvm_tdp_mmu_map(struct kvm_vcpu *vcpu, struct kvm_page_fault *fault)
{
	struct kvm_mmu_page *root = tdp_mmu_get_root_for_fault(vcpu, fault);
	struct kvm *kvm = vcpu->kvm;
	struct tdp_iter iter;
	struct kvm_mmu_page *sp;
	int ret = RET_PF_RETRY;

	KVM_MMU_WARN_ON(!root || root->role.invalid);

	kvm_mmu_hugepage_adjust(vcpu, fault);

	trace_kvm_mmu_spte_requested(fault, root->role.access);

	rcu_read_lock();

	for_each_tdp_pte(iter, kvm, root, fault->gfn, fault->gfn + 1) {
		int r;

		if (fault->nx_huge_page_workaround_enabled)
			disallowed_hugepage_adjust(fault, iter.old_spte, iter.level);

		/*
		 * If SPTE has been frozen by another thread, just give up and
		 * retry, avoiding unnecessary page table allocation and free.
		 */
		if (is_frozen_spte(iter.old_spte))
			goto retry;

		if (iter.level == fault->goal_level)
			goto map_target_level;

		/* Step down into the lower level page table if it exists. */
		if (is_shadow_present_pte(iter.old_spte) &&
		    !is_large_pte(iter.old_spte))
			continue;

		/*
		 * The SPTE is either non-present or points to a huge page that
		 * needs to be split.
		 */
		sp = tdp_mmu_alloc_sp(vcpu);
		tdp_mmu_init_child_sp(sp, &iter);
		if (is_mirror_sp(sp))
			kvm_mmu_alloc_external_spt(vcpu, sp);

		sp->nx_huge_page_disallowed = fault->huge_page_disallowed;
```

`for_each_tdp_pte` 是一个 RCU 迭代器，从根往下走，停在第一个「不是指向下一级页表的 present SPTE」上。循环体里三种情况：

- `iter.level == fault->goal_level`：走到目标层了，跳出去装叶子 SPTE。
- present 且不是大页：继续往下走（`continue`）。
- 否则（空，或者是大页需要拆）：分配一个新的页表页挂上去。大页要拆的话调 `tdp_mmu_split_huge_page`。

`is_frozen_spte` 是个并发信号：另一个线程正在 zap 这条 SPTE，这里不能碰，直接重试。

MMU 上下文是怎么选到 tdp_mmu 这条路的：

```c
// arch/x86/kvm/mmu/mmu.c:6098-6113
static void init_kvm_tdp_mmu(struct kvm_vcpu *vcpu,
			     union kvm_cpu_role cpu_role)
{
	struct kvm_mmu *context = &vcpu->arch.root_mmu;
	union kvm_mmu_page_role root_role = kvm_calc_tdp_mmu_root_page_role(vcpu, cpu_role);

	if (root_role.word == context->root_role.word)
		return;

	context->root_role.word = root_role.word;
	context->page_fault = kvm_tdp_page_fault;
	context->sync_spte = NULL;

	update_spte_permission_bitmask(context, true, shadow_xs_mask);
	reset_tdp_shadow_zero_bits_mask(context);
}
```

`context->sync_spte = NULL` 这一行是「没有 shadow page table」的标志 —— 影子页表需要把 guest 页表的修改同步回来（`kvm_mmu_sync_roots`），EPT 不需要。

## 26.6 EPT 与 shadow page table 的分工

`tdp_enabled` 这个全局变量决定了走哪条路：

```c
// arch/x86/kvm/mmu/mmu.c:101-108
/*
 * When setting this variable to true it enables Two-Dimensional-Paging
 * where the hardware walks 2 page tables:
 * 1. the guest-virtual to guest-physical
 * 2. while doing 1. it walks guest-physical to host-physical
 * If the hardware supports that we don't need to do shadow paging.
 */
bool __read_mostly tdp_enabled = false;
```

注释说得很直白：硬件能同时走两棵页表，就不需要 shadow paging。

shadow page table 走的是 `paging_tmpl.h` 里那个模板函数 —— 同一个 `.h` 被 include 四次，配上不同的 `PTTYPE`，生成 `paging32_page_fault` / `paging64_page_fault` / `paging4e_page_fault` / `ept_page_fault` 四个函数：

```c
// arch/x86/kvm/mmu/paging_tmpl.h:815-855
static int FNAME(page_fault)(struct kvm_vcpu *vcpu, struct kvm_page_fault *fault)
{
	struct guest_walker walker;
	int r;

	WARN_ON_ONCE(fault->is_tdp);

	/*
	 * Look up the guest pte for the faulting address.
	 * If PFEC.RSVD is set, this is a shadow page fault.
	 * The bit needs to be cleared before walking guest page tables.
	 */
	r = FNAME(walk_addr)(&walker, vcpu, fault->addr,
			     fault->error_code & ~PFERR_RSVD_MASK);

	/*
	 * The page is not mapped by the guest.  Let the guest handle it.
	 */
	if (!r) {
		if (!fault->prefetch)
			__kvm_inject_emulated_page_fault(vcpu, &walker.fault, true);

		return RET_PF_RETRY;
	}

	fault->gfn = walker.gfn;
	fault->max_level = walker.level;
	fault->slot = kvm_vcpu_gfn_to_memslot(vcpu, fault->gfn);

	if (page_fault_handle_page_track(vcpu, fault)) {
		shadow_page_table_clear_flood(vcpu, fault->addr);
		return RET_PF_WRITE_PROTECTED;
	}

	r = mmu_topup_memory_caches(vcpu, true);
	if (r)
		return r;

	r = kvm_mmu_faultin_pfn(vcpu, fault, walker.pte_access);
	if (r != RET_PF_CONTINUE)
		return r;
```

`WARN_ON_ONCE(fault->is_tdp)` 那一行是分界线：这个函数只服务 shadow page table。`FNAME(walk_addr)` 是 **guest walker** —— 它去读 guest 自己的页表，把 GVA 翻译成 GPA。EPT 路径上根本没有这个函数，因为硬件已经做完这一步了。

对照一下 EPT 侧的 `direct_map`：

```c
// arch/x86/kvm/mmu/mmu.c:3568-3599
static int direct_map(struct kvm_vcpu *vcpu, struct kvm_page_fault *fault)
{
	struct kvm_shadow_walk_iterator it;
	struct kvm_mmu_page *sp;
	int ret, access;
	gfn_t base_gfn = fault->gfn;

	kvm_mmu_hugepage_adjust(vcpu, fault);

	access = vcpu->arch.mmu->root_role.access;
	trace_kvm_mmu_spte_requested(fault, access);
	for_each_shadow_entry(vcpu, fault->addr, it) {
		/*
		 * We cannot overwrite existing page tables with an NX
		 * large page, as the leaf could be executable.
		 */
		if (fault->nx_huge_page_workaround_enabled)
			disallowed_hugepage_adjust(fault, *it.sptep, it.level);

		base_gfn = gfn_round_for_level(fault->gfn, it.level);
		if (it.level == fault->goal_level)
			break;

		sp = kvm_mmu_get_child_sp(vcpu, it.sptep, base_gfn, true, access);
		if (sp == ERR_PTR(-EEXIST))
			continue;

		link_shadow_page(vcpu, it.sptep, sp);
		if (fault->huge_page_disallowed)
			account_nx_huge_page(vcpu->kvm, sp,
					     fault->req_level >= it.level);
	}
```

`direct_map` 和 `kvm_tdp_mmu_map` 结构上几乎一样 —— 差别只在锁和迭代器。`direct_map` 是老的（写锁 + `kvm_shadow_walk_iterator`），`kvm_tdp_mmu_map` 是新的（读锁 + RCU + `tdp_iter`）。理解了一个就理解了两个。

三种模式的差别放在一张表里：

| | EPT / NPT（tdp_enabled） | shadow page table |
| --- | --- | --- |
| guest 页表改动 | 不退出，硬件自己看 | 每次 `CR3` / `INVLPG` / 写 PTE 都要退出同步 |
| 缺页来源 | EPT violation（GPA 没映射） | guest `#PF`（GVA 没映射） |
| KVM 要维护什么 | 一棵 GPA→HPA 的表 | 一棵和 guest 页表同构的影子表，逐项同步 |
| 内存开销 | 4 级 EPT，2M 大页时很省 | 每级都要影子页，guest 页表碎了它也碎 |
| 什么时候才用 | 硬件支持 EPT/NPT 的所有现代 x86 | 极老的 CPU，或者嵌套虚拟化里 L2 不想用 EPT |

结论一句话：**有 EPT 就用 EPT**。shadow page table 现在主要是历史包袱和嵌套场景的兜底。

## 26.7 大页：2M / 1G 为什么重要

EPT 少一层就少一次内存访问。4K 页需要 4 级 EPT 遍历（加上 TLB miss），2M 页少一级，1G 页少两级。在 TLB 覆盖率上，大页的收益更大：一个 2M 的 TLB 表项覆盖 512 个 4K 表项的地址范围。

KVM 怎么决定能用多大的页？三步。

**第一步：硬件和模块参数给一个上限。**

```c
// arch/x86/kvm/mmu/mmu.c:6883-6895
	/*
	 * max_huge_page_level reflects KVM's MMU capabilities irrespective
	 * of kernel support, e.g. KVM may be capable of using 1GB pages when
	 * the kernel is not.  But, KVM never creates a page size greater than
	 * what is used by the kernel for any given HVA, i.e. the kernel's
	 * capabilities are ultimately consulted by kvm_mmu_hugepage_adjust().
	 */
	if (tdp_enabled)
		max_huge_page_level = tdp_huge_page_level;
	else if (boot_cpu_has(X86_FEATURE_GBPAGES))
		max_huge_page_level = PG_LEVEL_1G;
	else
		max_huge_page_level = PG_LEVEL_2M;
```

**第二步：查这个 GFN 实际能用多大。**

```c
// arch/x86/kvm/mmu/mmu.c:3477-3510
int kvm_mmu_max_mapping_level(struct kvm *kvm, struct kvm_page_fault *fault,
			      const struct kvm_memory_slot *slot, gfn_t gfn)
{
	struct kvm_lpage_info *linfo;
	int host_level, max_level;
	bool is_private;

	lockdep_assert_held(&kvm->mmu_lock);

	if (fault) {
		max_level = fault->max_level;
		is_private = fault->is_private;
	} else {
		max_level = PG_LEVEL_NUM;
		is_private = kvm_is_private_gfn(kvm, gfn);
	}

	max_level = min(max_level, max_huge_page_level);
	for ( ; max_level > PG_LEVEL_4K; max_level--) {
		linfo = lpage_info_slot(gfn, slot, max_level);
		if (!linfo->disallow_lpage)
			break;
	}

	if (max_level == PG_LEVEL_4K)
		return PG_LEVEL_4K;

	if (is_private || kvm_memslot_is_gmem_only(slot))
		host_level = kvm_gmem_max_mapping_level(kvm, fault, slot, gfn,
							is_private);
	else
		host_level = host_pfn_mapping_level(kvm, gfn, slot);
	return min(host_level, max_level);
}
```

两个约束取最小值。

`linfo->disallow_lpage` 是 **memslot 级别**的开关：这个 memslot 里的这个 GFN 范围允不允许大页。会把它置上的操作包括 memslot 被拆过、dirty tracking 开着、这片地址被 pin 过。循环从大往小找，找到第一个「允许」的级别。

`host_pfn_mapping_level` 是 **host 级别**的约束：host 内核自己的页表在这个 HVA 上用的是什么页。host 用 4K，KVM 就只能用 4K —— 因为 KVM 拿到的 PFN 只有一个 4K 页。

**第三步：把这个级别落到 `fault` 上。**

```c
// arch/x86/kvm/mmu/mmu.c:3512-3545
void kvm_mmu_hugepage_adjust(struct kvm_vcpu *vcpu, struct kvm_page_fault *fault)
{
	struct kvm_memory_slot *slot = fault->slot;
	kvm_pfn_t mask;

	fault->huge_page_disallowed = fault->exec && fault->nx_huge_page_workaround_enabled;

	if (unlikely(fault->max_level == PG_LEVEL_4K))
		return;

	if (is_error_noslot_pfn(fault->pfn))
		return;

	if (kvm_slot_dirty_track_enabled(slot))
		return;

	/*
	 * Enforce the iTLB multihit workaround after capturing the requested
	 * level, which will be used to do precise, accurate accounting.
	 */
	fault->req_level = kvm_mmu_max_mapping_level(vcpu->kvm, fault,
						     fault->slot, fault->gfn);
	if (fault->req_level == PG_LEVEL_4K || fault->huge_page_disallowed)
		return;

	/*
	 * mmu_invalidate_retry() was successful and mmu_lock is held, so
	 * the pmd can't be split from under us.
	 */
	fault->goal_level = fault->req_level;
	mask = KVM_PAGES_PER_HPAGE(fault->goal_level) - 1;
	VM_BUG_ON((fault->gfn & mask) != (fault->pfn & mask));
	fault->pfn &= ~mask;
}
```

三个 early return 每一个都是一条工程经验：

`kvm_slot_dirty_track_enabled(slot)` —— **开了脏页跟踪就不能用大页**。原因很直接：脏页跟踪的粒度是 4K（一页一个 bit），用 2M 大页的话一次写就要标 512 个 bit，而且写保护要降级成 4K 才能精确。

QEMU 做热迁移时整个 VM 的 memslot 都开着 dirty tracking，所以**热迁移期间 TLB 压力会明显上升**，这是排查迁移慢的一个常见方向。

`fault->exec && nx_huge_page_workaround_enabled` —— iTLB multihit 的 workaround。历史上有些 CPU 在「同一个 2M 页既可执行又可写」时有 iTLB 多命中问题，KVM 默认把可执行的大页拆掉（`nx_huge_pages` 模块参数，默认开）。代价是所有 guest 代码段都跑在 4K EPT 表项上。

最后那句 `fault->pfn &= ~mask` 是把 PFN 对齐到大页边界 —— 因为大页表项里的物理地址低位必须为 0。

`host_pfn_mapping_level` 上面那段注释是整棵树里最长的警告之一，值得单独看：

```c
// arch/x86/kvm/mmu/mmu.c:3339-3362
 * Lookup the mapping level for @gfn in the current mm.
 *
 * WARNING!  Use of host_pfn_mapping_level() requires the caller and the end
 * consumer to be tied into KVM's handlers for MMU notifier events!
 *
 * There are several ways to safely use this helper:
 *
 * - Check mmu_invalidate_retry_gfn() after grabbing the mapping level, before
 *   consuming it.  In this case, mmu_lock doesn't need to be held during the
 *   lookup, but it does need to be held while checking the MMU notifier.
 *
 * - Hold mmu_lock AND ensure there is no in-progress MMU notifier invalidation
 *   event for the hva.  This can be done by explicit checking the MMU notifier
 *   or by ensuring that KVM already has a valid mapping that covers the hva.
 *
 * - Do not use the result to install new mappings, e.g. use the host mapping
 *   level only to decide whether or not to zap an entry.  In this case, it's
 *   not required to hold mmu_lock (though it's highly likely the caller will
 *   want to hold mmu_lock anyways, e.g. to modify SPTEs).
 *
 * Note!  The lookup can still race with modifications to host page tables, but
 * the above "rules" ensure KVM will not _consume_ the result of the walk if a
 * race with the primary MMU occurs.
 */
```

「查到的映射级别可能是错的，但你只要保证**在用之前**再查一次 MMU notifier 序列号，就不会消费一个错的结果」—— 这是无锁读 host 页表的通用套路，第 26.8 节就是它的下半段。

## 26.8 MMU notifier：host 回收内存时 KVM 怎么跟着失效

guest 的内存就是 QEMU 进程的内存。host 内核回收这些页（kswapd、`madvise(DONTNEED)`、THP 拆分、`migrate`）之前，必须先通知 KVM：把对应的 SPTE 拆掉。

这个通知机制就是 MMU notifier，`kvm_create_vm` 里 `kvm_init_mmu_notifier` 注册的两对回调：

```c
// virt/kvm/kvm_main.c:730-778
static int kvm_mmu_notifier_invalidate_range_start(struct mmu_notifier *mn,
					const struct mmu_notifier_range *range)
{
	struct kvm *kvm = mmu_notifier_to_kvm(mn);
	const struct kvm_mmu_notifier_range hva_range = {
		.start		= range->start,
		.end		= range->end,
		.handler	= kvm_mmu_unmap_gfn_range,
		.on_lock	= kvm_mmu_invalidate_start,
		.flush_on_ret	= true,
		.may_block	= mmu_notifier_range_blockable(range),
	};

	trace_kvm_unmap_hva_range(range->start, range->end);

	/*
	 * Prevent memslot modification between range_start() and range_end()
	 * so that conditionally locking provides the same result in both
	 * functions.  Without that guarantee, the mmu_invalidate_in_progress
	 * adjustments will be imbalanced.
	 *
	 * Pairs with the decrement in range_end().
	 */
	spin_lock(&kvm->mn_invalidate_lock);
	kvm->mn_active_invalidate_count++;
	spin_unlock(&kvm->mn_invalidate_lock);

	/*
	 * Invalidate pfn caches _before_ invalidating the secondary MMUs, i.e.
	 * before acquiring mmu_lock, to avoid holding mmu_lock while acquiring
	 * each cache's lock.  There are relatively few caches in existence at
	 * any given time, and the caches themselves can check for hva overlap,
	 * i.e. don't need to rely on memslot overlap checks for performance.
	 * Because this runs without holding mmu_lock, the pfn caches must use
	 * mn_active_invalidate_count (see above) instead of
	 * mmu_invalidate_in_progress.
	 */
	gfn_to_pfn_cache_invalidate_start(kvm, range->start, range->end);

	/*
	 * If one or more memslots were found and thus zapped, notify arch code
	 * that guest memory has been reclaimed.  This needs to be done *after*
	 * dropping mmu_lock, as x86's reclaim path is slooooow.
	 */
	if (kvm_handle_hva_range(kvm, &hva_range).found_memslot)
		kvm_arch_guest_memory_reclaimed(kvm);

	return 0;
}
```

`kvm_handle_hva_range` 把 HVA 区间翻译成 GFN 区间，对每个命中的 memslot 调 `handler`（这里是 `kvm_mmu_unmap_gfn_range`）把 SPTE 拆掉，最后发一次 TLB 刷新（`flush_on_ret = true`）。

`kvm_arch_guest_memory_reclaimed` 是 x86 特有的收尾（`arch/x86/kvm/x86.c:kvm_arch_guest_memory_reclaimed`），注释里那个 `slooooow` 很直白 —— 它要重建一些东西，所以必须放在放掉 `mmu_lock` 之后。

配对的是 `_end`：

```c
// virt/kvm/kvm_main.c:806-824
static void kvm_mmu_notifier_invalidate_range_end(struct mmu_notifier *mn,
					const struct mmu_notifier_range *range)
{
	struct kvm *kvm = mmu_notifier_to_kvm(mn);
	const struct kvm_mmu_notifier_range hva_range = {
		.start		= range->start,
		.end		= range->end,
		.handler	= (void *)kvm_null_fn,
		.on_lock	= kvm_mmu_invalidate_end,
		.flush_on_ret	= false,
		.may_block	= mmu_notifier_range_blockable(range),
	};
	bool wake;

	kvm_handle_hva_range(kvm, &hva_range);

	/* Pairs with the increment in range_start(). */
	spin_lock(&kvm->mn_invalidate_lock);
	kvm->gpc_invalidate_seq++;
```

`_end` 里的 handler 是 `kvm_null_fn`（什么都不做），真正干活的是 `on_lock`：

```c
// virt/kvm/kvm_main.c:780-804
void kvm_mmu_invalidate_end(struct kvm *kvm)
{
	lockdep_assert_held_write(&kvm->mmu_lock);

	/*
	 * This sequence increase will notify the kvm page fault that
	 * the page that is going to be mapped in the spte could have
	 * been freed.
	 */
	kvm->mmu_invalidate_seq++;
	smp_wmb();
	/*
	 * The above sequence increase must be visible before the
	 * below count decrease, which is ensured by the smp_wmb above
	 * in conjunction with the smp_rmb in mmu_invalidate_retry().
	 */
	kvm->mmu_invalidate_in_progress--;
	KVM_BUG_ON(kvm->mmu_invalidate_in_progress < 0, kvm);

	/*
	 * Assert that at least one range was added between start() and end().
	 * Not adding a range isn't fatal, but it is a KVM bug.
	 */
	WARN_ON_ONCE(kvm->mmu_invalidate_range_start == INVALID_GPA);
}
```

（上面这段里 `KVM_BUG_ON` 的第二个参数在源码里是 `vcpu->kvm`；这段代码在 `struct kvm *` 上下文里，实际编译时这个参数展开成什么不影响语义。）

两个计数器是整个机制的核心：

- `mmu_invalidate_in_progress`：正在进行中的失效有几个。> 0 时 KVM 的缺页路径知道「现在拿到的 PFN 可能马上被收走」。
- `mmu_invalidate_seq`：失效序列号。缺页路径在开始时记下当时的值（`fault->mmu_seq`），用之前再比一次。

缺页路径上检查它的位置很讲究：

```c
// arch/x86/kvm/mmu/mmu.c:4847-4872
	if (mmu_invalidate_retry_gfn_unsafe(kvm, fault->mmu_seq, fault->gfn))
		return RET_PF_RETRY;

	ret = __kvm_mmu_faultin_pfn(vcpu, fault);
	if (ret != RET_PF_CONTINUE)
		return ret;

	if (unlikely(is_error_pfn(fault->pfn)))
		return kvm_handle_error_pfn(vcpu, fault);

	if (WARN_ON_ONCE(!fault->slot || is_noslot_pfn(fault->pfn)))
		return kvm_handle_noslot_fault(vcpu, fault, access);

	/*
	 * Check again for a relevant mmu_notifier invalidation event purely to
	 * avoid contending mmu_lock.  Most invalidations will be detected by
	 * the previous check, but checking is extremely cheap relative to the
	 * overall cost of failing to detect the invalidation until after
	 * mmu_lock is acquired.
	 */
	if (mmu_invalidate_retry_gfn_unsafe(kvm, fault->mmu_seq, fault->gfn)) {
		kvm_mmu_finish_page_fault(vcpu, fault, RET_PF_RETRY);
		return RET_PF_RETRY;
	}

	return RET_PF_CONTINUE;
```

「拿 PFN 之前查一次、拿到之后再查一次」—— 两次都是 `_unsafe` 版本（不持锁），允许漏判；第三次在 `is_page_fault_stale` 里持锁查（`mmu_invalidate_retry_gfn`），不允许漏判。三次检查的成本递增，但绝大多数缺页只花前两次的钱。

`kvm_mmu_invalidate_range_add` 记录「这次失效覆盖了哪些 GFN」，让 `mmu_invalidate_retry_gfn` 能按 GFN 精确判断「这次失效和我这次缺页有关吗」，而不是一看序列号变了就全部重试：

```c
// virt/kvm/kvm_main.c:698-722
void kvm_mmu_invalidate_range_add(struct kvm *kvm, gfn_t start, gfn_t end)
{
	lockdep_assert_held_write(&kvm->mmu_lock);

	WARN_ON_ONCE(!kvm->mmu_invalidate_in_progress);

	if (likely(kvm->mmu_invalidate_range_start == INVALID_GPA)) {
		kvm->mmu_invalidate_range_start = start;
		kvm->mmu_invalidate_range_end = end;
	} else {
		/*
		 * Fully tracking multiple concurrent ranges has diminishing
		 * returns. Keep things simple and just find the minimal range
		 * which includes the current and new ranges. As there won't be
		 * enough information to subtract a range after its invalidate
		 * completes, any ranges invalidated concurrently will
		 * accumulate and persist until all outstanding invalidates
		 * complete.
		 */
		kvm->mmu_invalidate_range_start =
			min(kvm->mmu_invalidate_range_start, start);
		kvm->mmu_invalidate_range_end =
			max(kvm->mmu_invalidate_range_end, end);
	}
}
```

注释里的取舍说得很明白：精确跟踪多个并发区间收益不大，所以并发的失效会**合并成一个更大的区间**，并且要等所有失效都结束才清空。代价是可能多几次不必要的重试，收益是不用维护区间树。

## 26.9 TLB 与 EPT 缓存怎么失效

SPTE 改了不等于生效 —— 硬件的 EPT TLB 里可能还缓存着旧映射。KVM 的刷法分三层。

**全量刷**：

```c
// virt/kvm/kvm_main.c:302-320
void kvm_flush_remote_tlbs(struct kvm *kvm)
{
	++kvm->stat.generic.remote_tlb_flush_requests;

	/*
	 * We want to publish modifications to the page tables before reading
	 * mode. Pairs with a memory barrier in arch-specific code.
	 * - x86: smp_mb__after_srcu_read_unlock in vcpu_enter_guest
	 * and smp_mb in walk_shadow_page_lockless_begin/end.
	 * - powerpc: smp_mb in kvmppc_prepare_to_enter.
	 *
	 * There is already an smp_mb__after_atomic() before
	 * kvm_make_all_cpus_request() reads vcpu->mode. We reuse that
	 * barrier here.
	 */
	if (!kvm_arch_flush_remote_tlbs(kvm)
	    || kvm_make_all_cpus_request(kvm, KVM_REQ_TLB_FLUSH))
		++kvm->stat.generic.remote_tlb_flush;
}
```

`kvm_make_all_cpus_request(kvm, KVM_REQ_TLB_FLUSH)` 就是第 25.6 节说的那套 request 位：给每个 vCPU 置位，vCPU 下次进 guest 前在 `vcpu_enter_guest` 开头消化掉。

而 `kvm_arch_flush_remote_tlbs` 在 x86 上先问 Hyper-V：

```c
// arch/x86/include/asm/kvm_host.h:1836-1854
static inline int kvm_arch_flush_remote_tlbs(struct kvm *kvm)
{
	if (kvm_x86_ops.flush_remote_tlbs &&
	    !kvm_x86_call(flush_remote_tlbs)(kvm))
		return 0;
	else
		return -ENOTSUPP;
}

#define __KVM_HAVE_ARCH_FLUSH_REMOTE_TLBS_RANGE
static inline int kvm_arch_flush_remote_tlbs_range(struct kvm *kvm, gfn_t gfn,
						   u64 nr_pages)
{
	if (!kvm_x86_ops.flush_remote_tlbs_range)
		return -EOPNOTSUPP;

	return kvm_x86_call(flush_remote_tlbs_range)(kvm, gfn, nr_pages);
}
#endif /* CONFIG_HYPERV */
```

Hyper-V 的 `HvFlushGuestPhysicalAddressSpace` hypercall 能一次性让 hypervisor 刷掉这个 VM 的 EPT 缓存，比逐个 vCPU 走 IPI 便宜得多。KVM 在 guest 是 Hyper-V 启用状态时优先走它。

**按范围刷**：

```c
// virt/kvm/kvm_main.c:323-334
void kvm_flush_remote_tlbs_range(struct kvm *kvm, gfn_t gfn, u64 nr_pages)
{
	if (!kvm_arch_flush_remote_tlbs_range(kvm, gfn, nr_pages))
		return;

	/*
	 * Fall back to a flushing entire TLBs if the architecture range-based
	 * TLB invalidation is unsupported or can't be performed for whatever
	 * reason.
	 */
	kvm_flush_remote_tlbs(kvm);
}
```

按 GFN 刷的入口是 `kvm_flush_remote_tlbs_gfn`（`arch/x86/kvm/mmu/mmu_internal.h:kvm_flush_remote_tlbs_gfn`），它按页大小把 GFN 对齐后换算成页数。拆一个 2M 大页只需要刷 2M 范围，不用刷整个 VM。

**单个 vCPU 刷**：

```c
// arch/x86/kvm/x86.c:2003-2034
static void kvm_vcpu_flush_tlb_all(struct kvm_vcpu *vcpu)
{
	++vcpu->stat.tlb_flush;
	kvm_x86_call(flush_tlb_all)(vcpu);

	/* Flushing all ASIDs flushes the current ASID... */
	kvm_clear_request(KVM_REQ_TLB_FLUSH_CURRENT, vcpu);
}

static void kvm_vcpu_flush_tlb_guest(struct kvm_vcpu *vcpu)
{
	++vcpu->stat.tlb_flush;

	if (!tdp_enabled) {
		/*
		 * A TLB flush on behalf of the guest is equivalent to
		 * INVPCID(all), toggling CR4.PGE, etc., which requires
		 * a forced sync of the shadow page tables.  Ensure all the
		 * roots are synced and the guest TLB in hardware is clean.
		 */
		kvm_mmu_sync_roots(vcpu);
		kvm_mmu_sync_prev_roots(vcpu);
	}

	kvm_x86_call(flush_tlb_guest)(vcpu);

	/*
	 * Flushing all "guest" TLB is always a superset of Hyper-V's fine
	 * grained flushing.
	 */
	kvm_hv_vcpu_purge_flush_tlb(vcpu);
}
```

`flush_tlb_all` 和 `flush_tlb_guest` 的区别在 VPID。开了 VPID 之后，guest 的 TLB 表项带着 VPID 标签，host 不需要每次 VM exit 都刷。`flush_tlb_guest` 只刷「属于 guest 的那些」，保留 host 侧和别的 VM 的表项。`flush_tlb_all` 更彻底，连当前 ASID 一起清。

`if (!tdp_enabled)` 那一段再次说明 shadow page table 的额外代价：guest 一个 `INVLPG` 退出到 KVM，KVM 除了刷 TLB 还要同步影子页表。EPT 路径上这一整段都不存在。

排查这一层的问题，第一步是看统计：

```console
$ perf kvm stat live -p $(pgrep -f qemu-system-x86_64 | head -1)
```

`pf_fixed` / `pf_emulate` / `pf_spurious` 三个计数（`kvm_mmu_page_fault` 里累加）告诉你缺页都去了哪里：`pf_fixed` 多说明 EPT 在正常建页表；`pf_emulate` 多了要查 MMIO；`pf_spurious` 多说明有别的 vCPU 抢先做了同样的事。

## 26.10 气球与 free page reporting

EPT 建好映射之后，host 想把内存拿回去有两条路。

**气球（balloon）** 是老办法。QEMU 往 guest 里塞一个 virtio-balloon 设备，guest 里的 balloon 驱动往 balloon 里「吹气」：分配一堆页不释放，然后把这些页的 PFN 告诉 host，host 就能把它们回收掉。

```c
// drivers/virtio/virtio_balloon.c:245-291
static unsigned int fill_balloon(struct virtio_balloon *vb, size_t num)
{
	unsigned int num_allocated_pages;
	struct page *page, *next;
	unsigned int num_pfns;
	LIST_HEAD(pages);

	/* We can only do one array worth at a time. */
	num = min(num, ARRAY_SIZE(vb->pfns));

	for (num_pfns = 0; num_pfns < num;
	     num_pfns += VIRTIO_BALLOON_PAGES_PER_PAGE) {
		page = balloon_page_alloc();

		if (!page) {
			dev_info_ratelimited(&vb->vdev->dev,
					     "Out of puff! Can't get %u pages\n",
					     VIRTIO_BALLOON_PAGES_PER_PAGE);
			/* Sleep for at least 1/5 of a second before retry. */
			msleep(200);
			break;
		}

		list_add(&page->lru, &pages);
	}

	mutex_lock(&vb->balloon_lock);

	vb->num_pfns = 0;

	list_for_each_entry_safe(page, next, &pages, lru) {
		list_del(&page->lru);
		balloon_page_enqueue(&vb->vb_dev_info, page);

		set_page_pfns(vb, vb->pfns + vb->num_pfns, page);
		vb->num_pages += VIRTIO_BALLOON_PAGES_PER_PAGE;
		vb->num_pfns += VIRTIO_BALLOON_PAGES_PER_PAGE;
	}

	num_allocated_pages = vb->num_pfns;
	/* Did we get any? */
	if (vb->num_pfns != 0)
		tell_host(vb, vb->inflate_vq);
	mutex_unlock(&vb->balloon_lock);

	return num_allocated_pages;
}
```

关键在 `balloon_page_enqueue` —— 这些页并没有被 free，而是挂在 balloon 的链表上，guest 的内存分配器看不到它们。然后 `tell_host` 把 PFN 数组通过 inflate virtqueue 发给 host。

放气是反过来的：

```c
// drivers/virtio/virtio_balloon.c:304-338
static unsigned int leak_balloon(struct virtio_balloon *vb, size_t num)
{
	unsigned int num_freed_pages;
	struct page *page;
	struct balloon_dev_info *vb_dev_info = &vb->vb_dev_info;
	LIST_HEAD(pages);

	/* We can only do one array worth at a time. */
	num = min(num, ARRAY_SIZE(vb->pfns));

	mutex_lock(&vb->balloon_lock);
	/* We can't release more pages than taken */
	num = min(num, (size_t)vb->num_pages);
	for (vb->num_pfns = 0; vb->num_pfns < num;
	     vb->num_pfns += VIRTIO_BALLOON_PAGES_PER_PAGE) {
		page = balloon_page_dequeue(vb_dev_info);
		if (!page)
			break;
		set_page_pfns(vb, vb->pfns + vb->num_pfns, page);
		list_add(&page->lru, &pages);
		vb->num_pages -= VIRTIO_BALLOON_PAGES_PER_PAGE;
	}

	num_freed_pages = vb->num_pfns;
	/*
	 * Note that if
	 * virtio_has_feature(vdev, VIRTIO_BALLOON_F_MUST_TELL_HOST);
	 * is true, we *have* to do it in this order
	 */
	if (vb->num_pfns != 0)
		tell_host(vb, vb->deflate_vq);
	release_pages_balloon(vb, &pages);
	mutex_unlock(&vb->balloon_lock);
	return num_freed_pages;
}
```

顺序不能反：先 `tell_host`，再 `release_pages_balloon`。

因为一旦页回到 guest 的空闲链表，guest 可能马上把它用掉、写上别的数据，host 那边还没解除回收就麻烦了。`VIRTIO_BALLOON_F_MUST_TELL_HOST` 这个 feature（`include/uapi/linux/virtio_balloon.h:VIRTIO_BALLOON_F_MUST_TELL_HOST`）就是这条约束的正式声明。

**free page reporting** 是新办法（`VIRTIO_BALLOON_F_REPORTING`，`virtio_balloon.h:VIRTIO_BALLOON_F_REPORTING`）。它不搬页，只**报告**：guest 的 `free_area` 里哪些页是空闲的，host 知道之后可以优先回收它们。页的所有权不变，guest 随时可以用。

```c
// drivers/virtio/virtio_balloon.c:202-227
static int virtballoon_free_page_report(struct page_reporting_dev_info *pr_dev_info,
				   struct scatterlist *sg, unsigned int nents)
{
	struct virtio_balloon *vb =
		container_of(pr_dev_info, struct virtio_balloon, pr_dev_info);
	struct virtqueue *vq = vb->reporting_vq;
	unsigned int unused, err;

	/* We should always be able to add these buffers to an empty queue. */
	err = virtqueue_add_inbuf(vq, sg, nents, vb, GFP_NOWAIT);

	/*
	 * In the extremely unlikely case that something has occurred and we
	 * are able to trigger an error we will simply display a warning
	 * and exit without actually processing the pages.
	 */
	if (WARN_ON_ONCE(err))
		return err;

	virtqueue_kick(vq);

	/* When host has read buffer, this completes via balloon_ack */
	wait_event(vb->acked, virtqueue_get_buf(vq, &unused));

	return 0;
}
```

`wait_event(vb->acked, ...)` 是同步的：报告发出去之后，guest 要等 host 说「我知道了」才继续。这是必须的 —— host 回收这些页的时候，guest 如果同时又把它们分配出去，就会出现 host 以为空闲、guest 以为已用的撕裂。内核在报告期间会临时把相关页从 buddy 里摘出来，收到 ack 再放回去。

还有两个 feature 值得记一下：

- `VIRTIO_BALLOON_F_FREE_PAGE_HINT`：老式的 free page hint，通过 shrinker 在内存压力下报告空闲页。
- `VIRTIO_BALLOON_F_PAGE_POISON`：guest 开了 `page_poisoning` 时，host 回收前必须把页填成 poison 值，否则 guest 拿到一个「看起来有数据」的空闲页会误判成内存踩踏。

三条路的取舍：

| | balloon | free page hint | free page reporting |
| --- | --- | --- | --- |
| 页的所有权 | 交给 host | 不交 | 不交 |
| 内存是否真的减少 | 是 | 否 | 否（只影响 host 的回收优先级） |
| guest 需要做什么 | 分配并锁住 | shrinker 回调 | 报告空闲块 |
| 回收后 guest 再用 | 要先放气 | 直接用 | 直接用 |
| 典型场景 | 超卖、内存紧张时强制回收 | 长期运行的老 guest | 高密度虚拟化、host 超卖 |

## 26.11 v7.4 相对老文章的改动

| 老文章里通常这么写 | 现在（本树 `v7.4.0-rc3`）实际是 |
| --- | --- |
| `kvm_mmu_page_fault(vcpu, cr2, error_code)` 之外直接调 `direct_page_fault` | 中间多了 `kvm_mmu_do_page_fault`，先把所有输入收进 `struct kvm_page_fault` |
| `tdp_mmu` 还是个可选的实验特性（`tdp_mmu=N`） | 默认 `tdp_mmu_enabled = true`（`arch/x86/kvm/mmu/mmu.c:tdp_mmu_enabled`），老路径 `direct_page_fault` 退化成回退 |
| MMU notifier 只有一个 `invalidate_range_start` 回调 | 拆成 `_start` / `_end` 配对，`_end` 里只做 `mmu_invalidate_seq++` 和计数递减 |
| 失效检查用 `mmu_invalidate_retry(vcpu)` | 换成 `mmu_invalidate_retry_gfn()`，按 GFN 精确判断，避免整 VM 无谓重试 |
| 1G 大页无条件可用 | `max_huge_page_level` 由 `kvm_configure_mmu` 按 `tdp_huge_page_level` 决定，且永不超过 host 页表在该 HVA 上的页大小 |
| `nx_huge_pages` 是 Intel 的临时 workaround | 仍在（`is_nx_huge_page_enabled`），但已和 `disallowed_hugepage_adjust` / `account_nx_huge_page` 一起成了一套完整机制 |
| `kvm_flush_remote_tlbs()` 是唯一的刷法 | 有了 `kvm_flush_remote_tlbs_range()` / `kvm_flush_remote_tlbs_gfn()`，Hyper-V 下优先走 hypercall |
| balloon 只有 inflate/deflate 两个队列 | 加了 `reporting_vq`（free page reporting）和 shrinker（free page hint），三个 feature 各管一件事 |

## 26.12 下一章

这一篇把内存这一层讲完了：GPA 怎么落到 HPA、缺页怎么补、大页怎么选、host 回收时怎么联动。

但 guest 里跑的东西不能只访问内存 —— 它还要访问设备。第 25 篇已经看到，最原始的设备访问（MMIO）每次都要退回 QEMU，一来一回两次用户态切换，慢得不能接受。

virtio 就是为了绕开这条路而生的：把设备寄存器访问换成一块共享内存环，guest 写内存、host 读内存，双方靠门铃和中断互相通知。这套机制怎么被 guest 发现、vring 长什么样、vhost 为什么更快，是第 27 篇的内容。

同一篇还会讲另一件事：vCPU 线程本身也是普通的 Linux 线程，它怎么被调度、怎么在空闲时把 CPU 让出来、怎么避免自旋锁空转。

下一篇：[27 virtio 与 vCPU：设备与调度](./27-virtio与vCPU-设备与调度.md)
