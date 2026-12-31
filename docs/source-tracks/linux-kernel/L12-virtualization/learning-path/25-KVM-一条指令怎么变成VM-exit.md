---
description: "KVM 怎么把 guest 里的一条指令变成一次 VM exit：三个 ioctl 各自建了什么、vCPU 为什么就是一个线程、vcpu_enter_guest 进 guest 前后各做了什么、VMX 退出原因码怎么分派、MMIO 为什么必须退回 QEMU，以及为什么绝大多数指令根本不退出。"
---

# KVM：一条指令怎么变成 VM exit

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | KVM 建机的三个 ioctl（`KVM_CREATE_VM` / `KVM_CREATE_VCPU` / `KVM_RUN`）各自在内核里建了什么对象、vCPU 为什么就是 QEMU 的一个线程、`vcpu_enter_guest` 进 guest 前后那两半、VMX 退出原因码经 `kvm_vmx_exit_handlers` 的分派、VMCS 里最该看懂的几个字段、MMIO 为什么要退回 QEMU 补完、以及大部分指令为什么不退出。全部行号对着 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`）核过。 | 2026-12-07 |

> 目标：把「虚拟机里跑一条指令，中间到底发生了什么」拆到函数和字段这一层。读完你应该能回答：
>
> - QEMU 打开 `/dev/kvm` 之后，那三个 ioctl 各自在内核里建了什么？
> - 为什么说 vCPU 就是一个线程？内核里哪个字段记着这件事？
> - `KVM_RUN` 进去之后，`vcpu_enter_guest` 在进 guest 之前和出 guest 之后各做了什么？
> - CPU 退出 guest 时给出的那个 32 位原因码，是怎么被分派到具体处理函数的？
> - 一条读写设备寄存器的指令，为什么必须退出到 QEMU 才能完成？
> - 为什么 guest 里绝大部分指令不会退出？
>
> 行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`）。

## 25.1 先划边界

这篇只讲 x86 上的 KVM，并且只讲 Intel VMX 那条路径（`arch/x86/kvm/vmx/`）。AMD SVM 的骨架一样，字段名字不同，不在这里展开。

也不讲嵌套虚拟化（L0/L1/L2 那三层 vmcs12/vmcs02）。第 25.9 节的分派表里能看到 `handle_vmx_instruction` 被挂在十几个退出原因上，那是嵌套才走的分支。

设备侧（virtio、vhost）留给第 27 篇；内存侧（EPT、大页、MMU notifier）留给第 26 篇。这篇只解决一件事：**一条指令从 guest 里跑起来，到它可能变成一次 VM exit，中间经过了哪些函数**。

一个反直觉的起点：VM exit 不是「出错」。它是硬件和 hypervisor 之间唯一的对话通道。guest 里跑得顺的指令一条都不退出，退出本身才是要付钱的事 —— 一次 exit 大约几百到上千个周期。所以 KVM 的大部分工程努力，方向都是**让更少的指令退出**。

## 25.2 三个 ioctl 建出一台虚拟机

QEMU 启动时先 `open("/dev/kvm")`，然后按顺序做三件事，每一件都对应一个 ioctl。

三个 ioctl 的编号在 `include/uapi/linux/kvm.h` 里：`KVM_CREATE_VM`（`include/uapi/linux/kvm.h:KVM_CREATE_VM`）、`KVM_CREATE_VCPU`、`KVM_RUN`。API 版本从 2.6 时代定死成 12 后没再变过（`include/uapi/linux/kvm.h:KVM_API_VERSION`）。

`/dev/kvm` 这个 fd 上的 ioctl 只有四个分支：

```c
// virt/kvm/kvm_main.c:5640-5672
static long kvm_dev_ioctl(struct file *filp,
			  unsigned int ioctl, unsigned long arg)
{
	int r = -EINVAL;

	switch (ioctl) {
	case KVM_GET_API_VERSION:
		if (arg)
			goto out;
		r = KVM_API_VERSION;
		break;
	case KVM_CREATE_VM:
		r = kvm_dev_ioctl_create_vm(arg);
		break;
	case KVM_CHECK_EXTENSION:
		r = kvm_vm_ioctl_check_extension_generic(NULL, arg);
		break;
	case KVM_GET_VCPU_MMAP_SIZE:
		if (arg)
			goto out;
		r = PAGE_SIZE;     /* struct kvm_run */
#ifdef CONFIG_X86
		r += PAGE_SIZE;    /* pio data page */
#endif
#ifndef __KVM_NO_MMIO
		r += PAGE_SIZE;    /* coalesced mmio ring page */
#endif
		break;
	default:
		return kvm_arch_dev_ioctl(filp, ioctl, arg);
	}
out:
	return r;
```

`KVM_GET_VCPU_MMAP_SIZE` 值得记住：它告诉你 `mmap` 一个 vCPU fd 时要映射多大。x86 上是三页 —— `struct kvm_run` 一页、PIO 数据页一页、合并 MMIO 环一页。这个返回值是 QEMU 算 `kvm_run` 里那些偏移（比如 `io.data_offset`）的依据。

### KVM_CREATE_VM：建一个 struct kvm

`KVM_CREATE_VM` 不返回指针，返回一个 fd：

```c
// virt/kvm/kvm_main.c:5595-5618
static int kvm_dev_ioctl_create_vm(unsigned long type)
{
	char fdname[ITOA_MAX_LEN + 1];
	int r, fd;
	struct kvm *kvm;
	struct file *file;

	fd = get_unused_fd_flags(O_CLOEXEC);
	if (fd < 0)
		return fd;

	snprintf(fdname, sizeof(fdname), "%d", fd);

	kvm = kvm_create_vm(type, fdname);
	if (IS_ERR(kvm)) {
		r = PTR_ERR(kvm);
		goto put_fd;
	}

	file = anon_inode_getfile(__stringify(KVM_DEV_NAME) "-vm", &kvm_vm_fops, kvm, O_RDWR);
	if (IS_ERR(file)) {
		r = PTR_ERR(file);
		goto put_kvm;
	}
```

`anon_inode_getfile` 造出来的匿名 inode 文件，挂的是 `kvm_vm_fops`。所以「一台虚拟机」在内核里的实体就是 `struct kvm` 加上一个 fd —— 后续所有 VM 级 ioctl（建 vCPU、设内存槽、绑中断）都从这个 fd 进来。

`kvm_create_vm` 里做的事情，可以按「谁管什么」分成几组：

```c
// virt/kvm/kvm_main.c:1117-1166
static struct kvm *kvm_create_vm(unsigned long type, const char *fdname)
{
	struct kvm *kvm = kvm_arch_alloc_vm();
	struct kvm_memslots *slots;
	int r, i, j;

	if (!kvm)
		return ERR_PTR(-ENOMEM);

	KVM_MMU_LOCK_INIT(kvm);
	mmgrab(current->mm);
	kvm->mm = current->mm;
	kvm_eventfd_init(kvm);
	mutex_init(&kvm->lock);
	mutex_init(&kvm->irq_lock);
	mutex_init(&kvm->slots_lock);
	mutex_init(&kvm->slots_arch_lock);
	spin_lock_init(&kvm->mn_invalidate_lock);
	rcuwait_init(&kvm->mn_memslots_update_rcuwait);
	xa_init(&kvm->vcpu_array);
#ifdef CONFIG_KVM_VM_MEMORY_ATTRIBUTES
	xa_init_flags(&kvm->mem_attr_array, XA_FLAGS_ACCOUNT);
#endif

	INIT_LIST_HEAD(&kvm->gpc_list);
	spin_lock_init(&kvm->gpc_lock);

	INIT_LIST_HEAD(&kvm->devices);
	kvm->max_vcpus = KVM_MAX_VCPUS;

	BUILD_BUG_ON(KVM_MEM_SLOTS_NUM > SHRT_MAX);

	/*
	 * Force subsequent debugfs file creations to fail if the VM directory
	 * is not created (by kvm_create_vm_debugfs()).
	 */
	kvm->debugfs_dentry = ERR_PTR(-ENOENT);

	snprintf(kvm->stats_id, sizeof(kvm->stats_id), "kvm-%d",
		 task_pid_nr(current));

	r = -ENOMEM;
	if (init_srcu_struct(&kvm->srcu))
		goto out_err_no_srcu;
	if (init_srcu_struct(&kvm->irq_srcu))
		goto out_err_no_irq_srcu;

	r = kvm_init_irq_routing(kvm);
	if (r)
		goto out_err_no_irq_routing;
```

三处值得停下来看。

`mmgrab(current->mm)` + `kvm->mm = current->mm`：虚拟机**认的是创建它的那个进程的地址空间**。这条约束在后面会变成一道硬检查 —— 换个进程来调 vCPU 的 ioctl 直接返回 `-EIO`（第 25.3 节）。

`xa_init(&kvm->vcpu_array)`：vCPU 用 xarray 存，不是数组也不是链表。`kvm_vcpu_on_spin` 做定向让出时要轮询所有 vCPU（第 27 篇），xarray 让这件事不用持锁。

`snprintf(kvm->stats_id, ..., "kvm-%d", task_pid_nr(current))`：统计项的 id 直接用创建者 PID。你在 `perf kvm stat` 或者 `/sys/kernel/debug/kvm/<pid>-<fd>/` 里看到的那个数字，就是这一行算出来的。

### KVM_CREATE_VCPU：建一个 struct kvm_vcpu

VM fd 上的 `KVM_CREATE_VCPU` 带一个 vCPU id 进去：

```c
// virt/kvm/kvm_main.c:4285-4312
	vcpu = kmem_cache_zalloc(kvm_vcpu_cache, GFP_KERNEL_ACCOUNT);
	if (!vcpu) {
		r = -ENOMEM;
		goto vcpu_decrement;
	}

	vcpu->vcpu_idx = -1;

	BUILD_BUG_ON(sizeof(struct kvm_run) > PAGE_SIZE);
	page = alloc_page(GFP_KERNEL_ACCOUNT | __GFP_ZERO);
	if (!page) {
		r = -ENOMEM;
		goto vcpu_free;
	}
	vcpu->run = page_address(page);

	kvm_vcpu_init(vcpu, kvm, id);

	r = kvm_arch_vcpu_create(vcpu);
	if (r)
		goto vcpu_free_run_page;

	if (kvm->dirty_ring_size) {
		r = kvm_dirty_ring_alloc(kvm, &vcpu->dirty_ring,
					 id, kvm->dirty_ring_size);
		if (r)
			goto arch_vcpu_destroy;
	}
```

`vcpu->run` 就是那个和用户态共享的 `struct kvm_run` 页 —— 前面 `KVM_GET_VCPU_MMAP_SIZE` 报出来的大小，就是为了 mmap 这一页。QEMU 拿到 vCPU fd 之后第一件事就是 `mmap` 它，之后每次 `KVM_RUN` 返回，QEMU 读的就是这一页里的 `exit_reason` 和那个联合体。

`kvm_arch_vcpu_create` 在 x86 上要建的东西相当多（`x86.c:kvm_arch_vcpu_create`）：寄存器缓存、guest 的 FPU 状态、MMU 上下文、本地 APIC、PIO 数据页、MCE bank、指令模拟上下文、PMU，最后调 `kvm_x86_call(vcpu_create)` 落到 VMX 那层去 `alloc_loaded_vmcs`。

`alloc_loaded_vmcs` 里有一行容易被忽略：

```c
// arch/x86/kvm/vmx/vmx.c:3095-3125
int alloc_loaded_vmcs(struct loaded_vmcs *loaded_vmcs)
{
	loaded_vmcs->vmcs = alloc_vmcs(false);
	if (!loaded_vmcs->vmcs)
		return -ENOMEM;

	vmcs_clear(loaded_vmcs->vmcs);

	loaded_vmcs->shadow_vmcs = NULL;
	loaded_vmcs->hv_timer_soft_disabled = false;
	loaded_vmcs->cpu = -1;
	loaded_vmcs->launched = 0;

	if (cpu_has_vmx_msr_bitmap()) {
		loaded_vmcs->msr_bitmap = (unsigned long *)
				__get_free_page(GFP_KERNEL_ACCOUNT);
		if (!loaded_vmcs->msr_bitmap)
			goto out_vmcs;
		memset(loaded_vmcs->msr_bitmap, 0xff, PAGE_SIZE);
	}

	memset(&loaded_vmcs->host_state, 0, sizeof(struct vmcs_host_state));
	memset(&loaded_vmcs->controls_shadow, 0,
		sizeof(struct vmcs_controls_shadow));

	return 0;

out_vmcs:
	free_loaded_vmcs(loaded_vmcs);
	return -ENOMEM;
}
```

MSR 位图整页填 `0xff`。在 VMX 里，位图里置 1 表示「访问这个 MSR 要退出」。全 1 意味着**默认所有 MSR 访问都退出**，KVM 之后只把少数几个白名单 MSR（TSC、APIC 相关、x2APIC 那几个）清成 0。这和第 25.12 节要讲的「让更少的东西退出」是同一件事的两面：先全拦，再逐个放行。

`loaded_vmcs->launched = 0` 也要记住。第一次进 guest 用 `VMLAUNCH`，之后每次都是 `VMRESUME` —— 这个标志就是给 `__vmx_vcpu_run` 分辨这两种指令用的。

### 一张图看完

```mermaid
flowchart TD
  A["QEMU: open(/dev/kvm)"] --> B["KVM_CREATE_VM<br/>kvm_dev_ioctl_create_vm"]
  B --> C["struct kvm<br/>memslots / irq routing / eventfd / MMU notifier"]
  C --> D["VM fd<br/>anon_inode_getfile + kvm_vm_fops"]
  D --> E["KVM_CREATE_VCPU<br/>kvm_vm_ioctl_create_vcpu"]
  E --> F["struct kvm_vcpu + struct kvm_run 页"]
  F --> G["vCPU fd<br/>mmap 出 kvm_run，再调 KVM_RUN"]
  G --> H["vcpu_enter_guest<br/>VMLAUNCH / VMRESUME"]
```

## 25.3 vCPU 就是一个线程

`kvm_vm_ioctl_create_vcpu` 建完 `struct kvm_vcpu` 之后**没有**创建内核线程。这是读 KVM 代码最容易误会的一点：内核里没有一个「vCPU 线程」。

真正跑 guest 的是 **QEMU 自己起的那个 pthread**。它拿到 vCPU fd，循环调 `KVM_RUN`；每次 `KVM_RUN` 在内核里待多久，guest 就跑多久。vCPU 和线程的绑定关系记在 `vcpu->pid` 里：

```c
// virt/kvm/kvm_main.c:4545-4576
	switch (ioctl) {
	case KVM_RUN: {
		struct pid *oldpid;
		r = -EINVAL;
		if (arg)
			goto out;

		/*
		 * Note, vcpu->pid is primarily protected by vcpu->mutex. The
		 * dedicated r/w lock allows other tasks, e.g. other vCPUs, to
		 * read vcpu->pid while this vCPU is in KVM_RUN, e.g. to yield
		 * directly to this vCPU
		 */
		oldpid = vcpu->pid;
		if (unlikely(oldpid != task_pid(current))) {
			/* The thread running this VCPU changed. */
			struct pid *newpid;

			r = kvm_arch_vcpu_run_pid_change(vcpu);
			if (r)
				break;

			newpid = get_task_pid(current, PIDTYPE_PID);
			write_lock(&vcpu->pid_lock);
			vcpu->pid = newpid;
			write_unlock(&vcpu->pid_lock);

			put_pid(oldpid);
		}
		vcpu->wants_to_run = !READ_ONCE(vcpu->run->immediate_exit__unsafe);
		r = kvm_arch_vcpu_ioctl_run(vcpu);
		vcpu->wants_to_run = false;
```

三件事。

第一，`vcpu->pid` 只在「跑这个 vCPU 的线程换了」的时候更新，注释里那句 `/* The thread running this VCPU changed. */` 就是全部含义。KVM 不在乎你是哪个线程，只在乎「当前进来的这个线程是不是上次那个」。所以理论上你可以让一个线程池轮流跑同一个 vCPU，只是没人这么干。

第二，`kvm_arch_vcpu_run_pid_change` 在 x86 上是个空函数。`include/linux/kvm_host.h:kvm_arch_vcpu_run_pid_change` 那个 `#ifdef __KVM_HAVE_VCPU_RUN_PID_CHANGE` 只有 arm64 和 s390 打开，x86 走 `#else` 分支直接 `return 0`。

也就是说 x86 上换线程纯粹是换 `vcpu->pid` 这个记账字段，没有架构状态要搬。

第三，`vcpu->wants_to_run` 取自 `kvm_run` 里那个 `immediate_exit` 标志。这个字段在 v7.4 里被改名成 `immediate_exit__unsafe`，用 `HINT_UNSAFE_IN_KVM` 宏包了一层（`include/uapi/linux/kvm.h:HINT_UNSAFE_IN_KVM`）。

那个宏名的意思是「用户态能改它，而内核读它的时候没有任何同步保护，所以别把它当成可信输入」。

QEMU 在另一个线程里把它置 1，正在 guest 里跑的这个 vCPU 下一轮循环就会退出来。这是 QEMU 实现 `qemu_system_shutdown_request` 之类「立刻把 vCPU 叫醒」的基础。

再看 ioctl 入口最前面那两行：

```c
// virt/kvm/kvm_main.c:4511-4521
static long kvm_vcpu_ioctl(struct file *filp,
			   unsigned int ioctl, unsigned long arg)
{
	struct kvm_vcpu *vcpu = filp->private_data;
	void __user *argp = (void __user *)arg;
	int r;
	struct kvm_fpu *fpu = NULL;
	struct kvm_sregs *kvm_sregs = NULL;

	if (vcpu->kvm->mm != current->mm || vcpu->kvm->vm_dead)
		return -EIO;
```

`vcpu->kvm->mm != current->mm` 就是第 25.2 节那条 `mmgrab` 的回报：**vCPU fd 不能跨进程用**。fork 一个子进程去调 `KVM_RUN`，拿到的是 `-EIO`。

这条检查存在的原因不是洁癖。KVM 的 MMU notifier 挂在 `kvm->mm` 上，guest 内存的回收全靠这个 mm 的 `mmu_notifier` 回调；换一个 mm 进来，notifier 就对不上了。

## 25.4 KVM_RUN 进门：vcpu_load 与 vcpu_put

`kvm_vcpu_ioctl` 最后落到 `kvm_arch_vcpu_ioctl_run`：

```c
// arch/x86/kvm/x86.c:8961-8977
int kvm_arch_vcpu_ioctl_run(struct kvm_vcpu *vcpu)
{
	struct kvm_queued_exception *ex = &vcpu->arch.exception;
	struct kvm_run *kvm_run = vcpu->run;
	u64 sync_valid_fields;
	int r;

	r = kvm_mmu_post_init_vm(vcpu->kvm);
	if (r)
		return r;

	vcpu_load(vcpu);
	kvm_sigset_activate(vcpu);
	kvm_run->flags = 0;
	kvm_load_guest_fpu(vcpu);

	kvm_vcpu_srcu_read_lock(vcpu);
```

`vcpu_load` 是每个 vCPU 上 CPU 之前必走的一步：

```c
// virt/kvm/kvm_main.c:173-181
void vcpu_load(struct kvm_vcpu *vcpu)
{
	int cpu = get_cpu();

	__this_cpu_write(kvm_running_vcpu, vcpu);
	preempt_notifier_register(&vcpu->preempt_notifier);
	kvm_arch_vcpu_load(vcpu, cpu);
	put_cpu();
}
```

三件事。`kvm_running_vcpu` 是个 per-CPU 变量，记着「这个 CPU 上现在跑的是哪个 vCPU」。

`preempt_notifier_register` 让 KVM 在 vCPU 线程被抢占时能收到通知，这直接连到第 27 篇的 `kvm_steal_time_set_preempted`。

`kvm_arch_vcpu_load` 才是真正切换架构状态的地方。

注意 `get_cpu()` / `put_cpu()` 只是关抢占，不是绑核。vCPU 线程完全可以在两次 `KVM_RUN` 之间被调度器搬到另一个核上 —— 每次进来都重新 `vcpu_load` 就是为了兜住这件事。

## 25.5 vcpu_run：那个 for(;;)

`kvm_arch_vcpu_ioctl_run` 把状态同步完之后调 `vcpu_run`，这是整个 KVM 的主循环：

```c
// arch/x86/kvm/x86.c:8711-8758
static int vcpu_run(struct kvm_vcpu *vcpu)
{
	int r;

	vcpu->run->exit_reason = KVM_EXIT_UNKNOWN;

	for (;;) {
		/*
		 * If another guest vCPU requests a PV TLB flush in the middle
		 * of instruction emulation, the rest of the emulation could
		 * use a stale page translation. Assume that any code after
		 * this point can start executing an instruction.
		 */
		vcpu->arch.at_instruction_boundary = false;
		if (kvm_vcpu_running(vcpu)) {
			r = vcpu_enter_guest(vcpu);
		} else {
			r = vcpu_block(vcpu);
		}

		if (r <= 0)
			break;

		kvm_clear_request(KVM_REQ_UNBLOCK, vcpu);
		if (kvm_xen_has_pending_events(vcpu))
			kvm_xen_inject_pending_events(vcpu);

		if (kvm_cpu_has_pending_timer(vcpu))
			kvm_inject_pending_timer_irqs(vcpu);

		if (dm_request_for_irq_injection(vcpu) &&
			kvm_vcpu_ready_for_interrupt_injection(vcpu)) {
			r = 0;
			vcpu->run->exit_reason = KVM_EXIT_IRQ_WINDOW_OPEN;
			++vcpu->stat.request_irq_exits;
			break;
		}

		if (__xfer_to_guest_mode_work_pending()) {
			kvm_vcpu_srcu_read_unlock(vcpu);
			r = kvm_xfer_to_guest_mode_handle_work(vcpu);
			kvm_vcpu_srcu_read_lock(vcpu);
			if (r)
				return r;
		}
	}

	return r;
```

这个循环的语义要读准：`r > 0` 表示「刚才那次 exit 已经在内核里处理完了，可以再进 guest」。所以绝大多数 VM exit —— EPT violation 补页表、MSR 读写模拟、PIO 转发 —— 都在内核里就地消化，然后循环回去，**根本不会返回用户态**。

只有两种情况会 `break`：一是 `r <= 0`（出错，或者需要用户态介入，比如 MMIO）；二是 QEMU 请求注入中断而 guest 此刻正好开着中断窗口 —— 这时候必须退回用户态，因为注入哪条中断是 QEMU 说了算。

`vcpu_block` 那一支是 halt-polling 的战场，第 27 篇专门讲。

## 25.6 进 guest 之前：vcpu_enter_guest 的前半

`vcpu_enter_guest`（`arch/x86/kvm/x86.c:vcpu_enter_guest`）是 KVM 里最长的函数之一，但它的结构很规整：**先处理完所有待办请求，再切状态，再进 guest**。

函数开头先过一遍 `kvm_request_pending`。KVM 的跨 vCPU 通信全靠这套 request 位（`KVM_REQ_TLB_FLUSH`、`KVM_REQ_MMU_FREE_OBSOLETE_ROOTS`、`KVM_REQ_VM_DEAD`……）。

理由很朴素：vCPU 正在 guest 里跑的时候没法被打断，只能等它下次退出。所以「另一个 vCPU 改了 EPT」这类事，先置位，再由目标 vCPU 在自己的入口处消化。

真正进 guest 前的最后一段：

```c
// arch/x86/kvm/x86.c:8330-8349
	r = kvm_mmu_reload(vcpu);
	if (unlikely(r)) {
		goto cancel_injection;
	}

	preempt_disable();

	kvm_x86_call(prepare_switch_to_guest)(vcpu);

	/*
	 * Disable IRQs before setting IN_GUEST_MODE.  Posted interrupt
	 * IPI are then delayed after guest entry, which ensures that they
	 * result in virtual interrupt delivery.
	 */
	local_irq_disable();

	/* Store vcpu->apicv_active before vcpu->mode.  */
	smp_store_release(&vcpu->mode, IN_GUEST_MODE);

	kvm_vcpu_srcu_read_unlock(vcpu);
```

顺序是硬讲究的。`kvm_mmu_reload` 换 MMU 根（切 memslot、换 shadow root 之后要重装 CR3/EPTP），`preempt_disable()` 之后不能再被调度走。

`prepare_switch_to_guest` 换掉 host 的某些 MSR 与寄存器状态，然后 `local_irq_disable()` 关中断 —— 关中断之后才能把 `vcpu->mode` 置成 `IN_GUEST_MODE`。

为什么关中断和置 mode 的先后这么重要？注释给了答案。

如果先置 mode 再关中断，一个 posted interrupt IPI 可能在中间插进来。那时候 KVM 已经对外宣称「我在 guest 里」，但实际还没进去，结果这条中断会被当成虚拟中断投给 guest —— 而它本来是给 host 的。

`smp_store_release` 也在这里配合：让别的 CPU 看到 `IN_GUEST_MODE` 时，`apicv_active` 一定已经是新值。

## 25.7 真正的 VMLAUNCH 在哪

`vcpu_enter_guest` 里那个 `for (;;)` 包着的调用才是硬件入口：

```c
// arch/x86/kvm/x86.c:8436-8458
	for (;;) {
		/*
		 * Assert that vCPU vs. VM APICv state is consistent.  An APICv
		 * update must kick and wait for all vCPUs before toggling the
		 * per-VM state, and responding vCPUs must wait for the update
		 * to complete before servicing KVM_REQ_APICV_UPDATE.
		 */
		WARN_ON_ONCE((kvm_vcpu_apicv_activated(vcpu) != kvm_vcpu_apicv_active(vcpu)) &&
			     (kvm_get_apic_mode(vcpu) != LAPIC_MODE_DISABLED));

		exit_fastpath = kvm_x86_call(vcpu_run)(vcpu, run_flags);
		if (likely(exit_fastpath != EXIT_FASTPATH_REENTER_GUEST))
			break;

		if (kvm_lapic_enabled(vcpu))
			kvm_x86_call(sync_pir_to_irr)(vcpu);

		if (unlikely(kvm_vcpu_exit_request(vcpu))) {
			exit_fastpath = EXIT_FASTPATH_EXIT_HANDLED;
			break;
		}

		run_flags = 0;
```

`kvm_x86_call(vcpu_run)` 在 VMX 上是 `vmx_vcpu_run`，它最后调 `vmx_vcpu_enter_exit`：

```c
// arch/x86/kvm/vmx/vmx.c:7319-7355
static noinstr void vmx_vcpu_enter_exit(struct kvm_vcpu *vcpu,
					unsigned int flags)
{
	struct vcpu_vmx *vmx = to_vmx(vcpu);

	guest_state_enter_irqoff();

	vmx_l1d_flush(vcpu);

	vmx_disable_fb_clear(vmx);

	if (vcpu->arch.cr2 != native_read_cr2())
		native_write_cr2(vcpu->arch.cr2);

	vmx->fail = __vmx_vcpu_run(vmx, flags);

	vcpu->arch.cr2 = native_read_cr2();
	kvm_clear_available_registers(vcpu, VMX_REGS_LAZY_LOAD_SET);

	vmx->idt_vectoring_info = 0;

	vmx_enable_fb_clear(vmx);

	if (unlikely(vmx->fail)) {
		vmx->vt.exit_reason.full = EXIT_REASON_UNDEFINED;
		goto out;
	}

	vmx->vt.exit_reason.full = vmcs_read32(VM_EXIT_REASON);
	if (likely(!vt_get_exit_reason(vcpu).failed_vmentry))
		vmx->idt_vectoring_info = vmcs_read32(IDT_VECTORING_INFO_FIELD);

	vt_handle_nmi(vcpu);

out:
	guest_state_exit_irqoff();
}
```

这个函数是 `noinstr` 的 —— 进去之后不能被 ftrace、不能被 kprobe、不能被中断打断，因为此刻 host 的寄存器状态是「半切换」的。

`__vmx_vcpu_run` 是那段手写汇编，它按 `loaded_vmcs->launched` 决定用 `VMLAUNCH` 还是 `VMRESUME`。它返回之后，第一件事就是 `vmcs_read32(VM_EXIT_REASON)` 把原因码读出来存进 `vmx->vt.exit_reason.full`。

`EXIT_FASTPATH_REENTER_GUEST` 这条路也值得知道：有些 exit（比如 preemption timer 到期、posted interrupt 到达）在 `vmx_vcpu_run` 里就被就地处理了，处理完直接 `VMRESUME`，连 `vcpu_enter_guest` 的后半都不用走。这条快速路径是 v7.4 里明确成型的优化。

## 25.8 出 guest 之后：先 irqoff，再 handle_exit

出了汇编，回到 `vcpu_enter_guest` 的后半：

```c
// arch/x86/kvm/x86.c:8493-8509
	vcpu->arch.last_vmentry_cpu = vcpu->cpu;
	vcpu->arch.last_guest_tsc = kvm_read_l1_tsc(vcpu, rdtsc());

	vcpu->mode = OUTSIDE_GUEST_MODE;
	smp_wmb();

	kvm_load_xfeatures(vcpu, false);

	/*
	 * Sync xfd before calling handle_exit_irqoff() which may
	 * rely on the fact that guest_fpu::xfd is up-to-date (e.g.
	 * in #NM irqoff handler).
	 */
	if (vcpu->arch.xfd_no_write_intercept)
		fpu_sync_guest_vmexit_xfd_state();

	kvm_x86_call(handle_exit_irqoff)(vcpu);
```

`vcpu->mode` 回到 `OUTSIDE_GUEST_MODE`，和进 guest 时那个 `smp_store_release` 配对。`handle_exit_irqoff` 处理那些必须在关中断状态下做完的事（外部中断、pending 的 NMI、xfd 相关的 #NM）。

然后才是重量级的 `handle_exit`：

```c
// arch/x86/kvm/x86.c:8550-8571
	/*
	 * Call this to ensure WC buffers in guest are evicted after each VM
	 * Exit, so that the evicted WC writes can be snooped across all cpus
	 */
	smp_mb__after_srcu_read_lock();

	/*
	 * Profile KVM exit RIPs:
	 */
	if (unlikely(prof_on == KVM_PROFILING &&
		     !vcpu->arch.guest_state_protected)) {
		unsigned long rip = kvm_rip_read(vcpu);
		profile_hit(KVM_PROFILING, (void *)rip);
	}

	if (unlikely(vcpu->arch.tsc_always_catchup))
		kvm_make_request(KVM_REQ_CLOCK_UPDATE, vcpu);

	if (vcpu->arch.apic_attention)
		kvm_lapic_sync_from_vapic(vcpu);

	r = kvm_x86_call(handle_exit)(vcpu, exit_fastpath);
```

`prof_on == KVM_PROFILING` 这一段是给 `perf kvm stat` 用的：把每次 exit 的 guest RIP 喂给 profile 点，这样 `perf kvm stat live` 才能画出「这次 exit 是从 guest 哪条指令出来的」。排查性能问题时，第一步就是跑它。

## 25.9 退出原因码怎么分派

硬件给的退出原因是一个 32 位字段，低 16 位是「基本原因码」，最高位是「VM entry 失败」标志：

```c
// arch/x86/kvm/vmx/common.h:13-34
union vmx_exit_reason {
	struct {
		u32	basic			: 16;
		u32	reserved16		: 1;
		u32	reserved17		: 1;
		u32	reserved18		: 1;
		u32	reserved19		: 1;
		u32	reserved20		: 1;
		u32	reserved21		: 1;
		u32	reserved22		: 1;
		u32	reserved23		: 1;
		u32	reserved24		: 1;
		u32	reserved25		: 1;
		u32	bus_lock_detected	: 1;
		u32	enclave_mode		: 1;
		u32	smi_pending_mtf		: 1;
		u32	smi_from_vmx_root	: 1;
		u32	reserved30		: 1;
		u32	failed_vmentry		: 1;
	};
	u32 full;
};
```

`basic` 之外那些位（bus lock、enclave、SMI）只有在 `basic == 0`（也就是 `EXIT_REASON_EXCEPTION_NMI` 那类特殊情况）时才有意义，日常读到 `basic` 就够了。

分派本身在 `vmx_handle_exit` 的尾巴上：

```c
// arch/x86/kvm/vmx/vmx.c:6793-6820
	if (exit_fastpath != EXIT_FASTPATH_NONE)
		return 1;

	if (exit_reason.basic >= kvm_vmx_max_exit_handlers)
		goto unexpected_vmexit;
#ifdef CONFIG_MITIGATION_RETPOLINE
	if (exit_reason.basic == EXIT_REASON_MSR_WRITE)
		return kvm_emulate_wrmsr(vcpu);
	else if (exit_reason.basic == EXIT_REASON_MSR_WRITE_IMM)
		return handle_wrmsr_imm(vcpu);
	else if (exit_reason.basic == EXIT_REASON_PREEMPTION_TIMER)
		return handle_preemption_timer(vcpu);
	else if (exit_reason.basic == EXIT_REASON_INTERRUPT_WINDOW)
		return handle_interrupt_window(vcpu);
	else if (exit_reason.basic == EXIT_REASON_EXTERNAL_INTERRUPT)
		return handle_external_interrupt(vcpu);
	else if (exit_reason.basic == EXIT_REASON_HLT)
		return kvm_emulate_halt(vcpu);
	else if (exit_reason.basic == EXIT_REASON_EPT_MISCONFIG)
		return handle_ept_misconfig(vcpu);
#endif

	exit_handler_index = array_index_nospec((u16)exit_reason.basic,
						kvm_vmx_max_exit_handlers);
	if (!kvm_vmx_exit_handlers[exit_handler_index])
		goto unexpected_vmexit;

	return kvm_vmx_exit_handlers[exit_handler_index](vcpu);
```

这段代码里有两个设计。

`#ifdef CONFIG_MITIGATION_RETPOLINE` 那一串 `if-else` 看着多余 —— 反正下面有表查。存在的理由是 retpoline。

间接调用（`kvm_vmx_exit_handlers[index](vcpu)`）在开了 retpoline 的机器上要走一遍 retpoline 序列，比直接调用贵得多。而 MSR 写、preemption timer、外部中断、HLT 这几个是最热的退出原因，值得为它们各写一条直接调用。

编译时用宏决定要不要展开，运行时零成本。

`array_index_nospec` 是 Spectre v1 的防护：`basic` 是从 VMCS 读出来的、攻击者可控的值，直接当下标可能诱导投机执行去读数组外的内存。

它把下标钳在数组边界内（`kvm_vmx_max_exit_handlers` 是 `ARRAY_SIZE`，定义在 `arch/x86/kvm/vmx/vmx.c:kvm_vmx_max_exit_handlers`）。后面还有一次 `static_assert(EXIT_REASON_UNDEFINED >= ARRAY_SIZE(...))`，保证数组覆盖了所有合法原因码。

那张表本身有 57 项（`arch/x86/kvm/vmx/vmx.c:vmx_get_msr_imm_reg`），开头长这样：

```c
// arch/x86/kvm/vmx/vmx.c:6311-6326
static int (*kvm_vmx_exit_handlers[])(struct kvm_vcpu *vcpu) = {
	[EXIT_REASON_EXCEPTION_NMI]           = handle_exception_nmi,
	[EXIT_REASON_EXTERNAL_INTERRUPT]      = handle_external_interrupt,
	[EXIT_REASON_TRIPLE_FAULT]            = handle_triple_fault,
	[EXIT_REASON_NMI_WINDOW]	      = handle_nmi_window,
	[EXIT_REASON_IO_INSTRUCTION]          = handle_io,
	[EXIT_REASON_CR_ACCESS]               = handle_cr,
	[EXIT_REASON_DR_ACCESS]               = handle_dr,
	[EXIT_REASON_CPUID]                   = kvm_emulate_cpuid,
	[EXIT_REASON_MSR_READ]                = kvm_emulate_rdmsr,
	[EXIT_REASON_MSR_WRITE]               = kvm_emulate_wrmsr,
	[EXIT_REASON_INTERRUPT_WINDOW]        = handle_interrupt_window,
	[EXIT_REASON_HLT]                     = kvm_emulate_halt,
	[EXIT_REASON_INVD]		      = kvm_emulate_invd,
	[EXIT_REASON_INVLPG]		      = handle_invlpg,
	[EXIT_REASON_RDPMC]                   = kvm_emulate_rdpmc,
```

用指定初始化器（`[EXIT_REASON_X] = handler`）而不是按顺序列，是为了**让原因码和槽位一一对应**，不用维护「第 n 个下标对应哪个原因」。表里没填的槽位是 NULL，落到 `unexpected_vmexit` 去 dump VMCS。

注意表尾那几项：`EXIT_REASON_SEAMCALL` / `EXIT_REASON_TDCALL` 指向 `handle_tdx_instruction`，`EXIT_REASON_BUS_LOCK` 指向 `vt_handle_bus_lock_vmexit`。

这说明 v7.4 的这张表已经是 VMX 与 TDX 共用的结构。相关的公共部分被抽到了 `arch/x86/kvm/vmx/common.h`，退出原因也改名叫 `union vmx_exit_reason`、存进 `vcpu->vt`。

## 25.10 VMCS：最该看懂的几个字段

VMCS 是硬件和 KVM 之间的那份约定：KVM 往里写「guest 该怎么跑、host 出事时去哪」，硬件往里写「刚才为什么退出」。字段是按 32 位编码索引的，定义在 `arch/x86/include/asm/vmx.h`：

```c
// arch/x86/include/asm/vmx.h:336-336
	VM_EXIT_REASON                  = 0x00004402,
```

```c
// arch/x86/include/asm/vmx.h:374-374
	EXIT_QUALIFICATION              = 0x00006400,
```

```c
// arch/x86/include/asm/vmx.h:391-391
	GUEST_RIP                       = 0x0000681e,
```

```c
// arch/x86/include/asm/vmx.h:286-286
	GUEST_PHYSICAL_ADDRESS          = 0x00002400,
```

```c
// arch/x86/include/asm/vmx.h:257-257
	EPT_POINTER                     = 0x0000201a,
```

编码规则值得记一下：`0x0000xxxx` 是控制类字段，`0x00002xxx` 是 64 位控制字段（EPTP 在这儿），`0x00004xxx` 是只读字段（`VM_EXIT_REASON`、`VM_INSTRUCTION_ERROR`）。

`0x00006xxx` 是 guest 状态，`0x00006c14`（`HOST_RSP`）往上是 host 状态。记住「4 开头是只读、6 开头是状态」这两条，看汇编时就不容易迷路。

日常读 KVM 代码，四个字段最该盯住：

- `VM_EXIT_REASON`：为什么退出，第 25.9 节已经讲完。
- `EXIT_QUALIFICATION`：补充信息。IO 退出时它编码了端口号、位宽、方向；EPT violation 时它编码了「是读还是写、是取指还是数据、有没有 GVA」；CR 访问时它编码了哪个 CR、什么操作。几乎每个 `handle_*` 函数的第一行都是读它。
- `GUEST_RIP`：guest 停在哪条指令上。它是 KVM 判断「要不要跳过这条指令」的依据（`kvm_skip_emulated_instruction`）。
- `GUEST_PHYSICAL_ADDRESS`：EPT violation 时硬件给的出错地址，第 26 篇的核心输入。

KVM 对这些字段的读取是**惰性**的：

```c
// arch/x86/kvm/vmx/common.h:97-111
static __always_inline union vmx_exit_reason vt_get_exit_reason(struct kvm_vcpu *vcpu)
{
	return to_vt(vcpu)->exit_reason;
}

static __always_inline unsigned long vt_get_exit_qual(struct kvm_vcpu *vcpu)
{
	struct vcpu_vt *vt = to_vt(vcpu);

	if (!kvm_register_test_and_mark_available(vcpu, VCPU_REG_EXIT_INFO_1) &&
	    !WARN_ON_ONCE(is_td_vcpu(vcpu)))
		vt->exit_qualification = vmcs_readl(EXIT_QUALIFICATION);

	return vt->exit_qualification;
}
```

`VM_EXIT_REASON` 在 `vmx_vcpu_enter_exit` 里无条件读（每次 exit 都要用），`EXIT_QUALIFICATION` 则等到真有人问才读。

`kvm_register_test_and_mark_available` 那套是 v7.4 的寄存器缓存机制：每个 vCPU 有一组「可用寄存器」位图，读过一次就标上，下次直接用缓存值。`VMREAD` 在真实硬件上不便宜，能省一次是一次。

## 25.11 MMIO 为什么必须退回 QEMU

现在可以把「一条读写设备寄存器的指令」走完整了。

guest 里执行 `mov %eax, 0xfe000000`（假设这是虚拟网卡的一个寄存器），硬件发现这个 guest 物理地址在 EPT 里没有映射，触发 EPT violation 退出。第 26 篇会讲 KVM 怎么补页表；这里只说补不上的一种：这块地址落在一个 memslot 里，但它是**设备内存**，不是 RAM。

KVM 试过建映射、发现建不了（memslot 标了 `KVM_MEMSLOT_INVALID` 或者是 MMIO 区域），就退到指令模拟器。模拟器走到 `emulator_read_write`，发现目标不是普通内存：

```c
// arch/x86/kvm/x86.c:5245-5268
	rc = emulator_read_write_onepage(addr, val, bytes, exception,
					 vcpu, ops);
	if (rc != X86EMUL_CONTINUE)
		return rc;

	if (!vcpu->mmio_nr_fragments)
		return X86EMUL_CONTINUE;

	vcpu->mmio_needed = 1;
	vcpu->mmio_cur_fragment = 0;
	vcpu->mmio_is_write = ops->write;

	kvm_prepare_emulated_mmio_exit(vcpu, &vcpu->mmio_fragments[0]);

	/*
	 * For MMIO reads, stop emulating and immediately exit to userspace, as
	 * KVM needs the value to correctly emulate the instruction.  For MMIO
	 * writes, continue emulating as the write to MMIO is a side effect for
	 * all intents and purposes.  KVM will still exit to userspace, but
	 * after completing emulation (see the check on vcpu->mmio_needed in
	 * x86_emulate_instruction()).
	 */
	return ops->write ? X86EMUL_CONTINUE : X86EMUL_IO_NEEDED;
}
```

这段注释把读和写的区别说清楚了：**读必须立刻退回用户态**，因为后续指令的模拟需要那个返回值；**写可以先把这条指令模拟完**（写只是个副作用），然后再退。两种情况最后都要退，但读是「卡住」，写是「顺手做完再走」。

退回之前，KVM 把这次访问打包进 `kvm_run`：

```c
// arch/x86/kvm/x86.h:855-870
static inline void __kvm_prepare_emulated_mmio_exit(struct kvm_vcpu *vcpu,
						    gpa_t gpa, unsigned int len,
						    const void *data,
						    bool is_write)
{
	struct kvm_run *run = vcpu->run;

	KVM_BUG_ON(len > 8, vcpu->kvm);

	run->mmio.len = len;
	run->mmio.is_write = is_write;
	run->exit_reason = KVM_EXIT_MMIO;
	run->mmio.phys_addr = gpa;
	if (is_write)
		memcpy(run->mmio.data, data, len);
}
```

`len > 8` 那条 `KVM_BUG_ON` 就是为什么 `struct kvm_run` 里 `mmio.data` 只有 8 字节：一次 MMIO 访问最多 8 字节（一个 64 位寄存器）。更长的访问（比如 16 字节的 SSE 指令）会被拆成多个 fragment，一趟一趟退出。

QEMU 在用户态看到 `exit_reason == KVM_EXIT_MMIO`，去自己的设备模型里找 `phys_addr` 对应的设备，把数据写进去（或者读出来填进 `run->mmio.data`），然后再调一次 `KVM_RUN`。内核这边接着跑：

```c
// arch/x86/kvm/x86.c:8880-8922
static int complete_emulated_mmio(struct kvm_vcpu *vcpu)
{
	struct kvm_run *run = vcpu->run;
	struct kvm_mmio_fragment *frag;
	unsigned len;

	if (KVM_BUG_ON(!vcpu->mmio_needed, vcpu->kvm))
		return -EIO;

	/* Complete previous fragment */
	frag = &vcpu->mmio_fragments[vcpu->mmio_cur_fragment];
	len = min(8u, frag->len);
	if (!vcpu->mmio_is_write)
		memcpy(frag->data, run->mmio.data, len);

	if (frag->len <= 8) {
		/* Switch to the next fragment. */
		frag++;
		vcpu->mmio_cur_fragment++;
	} else {
		if (WARN_ON_ONCE(frag->data == &frag->val))
			return -EIO;

		/* Go forward to the next mmio piece. */
		frag->data += len;
		frag->gpa += len;
		frag->len -= len;
	}

	if (vcpu->mmio_cur_fragment >= vcpu->mmio_nr_fragments) {
		vcpu->mmio_needed = 0;

		/* FIXME: return into emulator if single-stepping.  */
		if (vcpu->mmio_is_write)
			return 1;
		vcpu->mmio_read_completed = 1;
		return complete_emulated_io(vcpu);
	}

	kvm_prepare_emulated_mmio_exit(vcpu, frag);
	vcpu->arch.complete_userspace_io = complete_emulated_mmio;
	return 0;
}
```

所以一次 MMIO 读至少是**两次用户态往返**（KVM_RUN 出去、QEMU 填数据、KVM_RUN 进来）。这就是为什么 virtio 要把设备寄存器访问换成共享内存环 —— 第 27 篇的整篇都在绕开这条路径。

有一类设备不需要退到 QEMU：内核里已经实现了的虚拟设备（本地 APIC、IOAPIC、vPMU）。它们注册在 `kvm_io_bus` 上，`vcpu_mmio_write` 先问它们：

```c
// arch/x86/kvm/x86.c:4783-4804
			   void *__v)
{
	const void *v = __v;
	int handled = 0;
	int n;

	trace_kvm_mmio(KVM_TRACE_MMIO_WRITE, len, addr, __v);

	do {
		n = min(len, 8);
		if (!(lapic_in_kernel(vcpu) &&
		      !kvm_iodevice_write(vcpu, &vcpu->arch.apic->dev, addr, n, v))
		    && kvm_io_bus_write(vcpu, KVM_MMIO_BUS, addr, n, v))
			break;
		handled += n;
		addr += n;
		len -= n;
		v += n;
	} while (len);

	return handled;
}
```

这个 `do-while` 循环在处理「一次访问跨了 8 字节边界」的情况：每次最多处理 8 字节，处理完往后挪。`kvm_io_bus_write` 返回非 0 表示「这条总线上没人认这个地址」，于是 `break` —— 这时候才轮到 MMIO 退出那套机制。

## 25.12 为什么大部分指令不退出

回到开头那个问题：exit 很贵，所以 KVM 拼命减少它。手段全在 `vmx_exec_control` 和 `vmx_secondary_exec_control` 这两个函数里 —— 它们决定 VMCS 里那些「什么该拦」的控制位。

```c
// arch/x86/kvm/vmx/vmx.c:4651-4693
static u32 vmx_exec_control(struct vcpu_vmx *vmx)
{
	u32 exec_control = vmcs_config.cpu_based_exec_ctrl;

	/*
	 * Not used by KVM, but fully supported for nesting, i.e. are allowed in
	 * vmcs12 and propagated to vmcs02 when set in vmcs12.
	 */
	exec_control &= ~(CPU_BASED_RDTSC_EXITING |
			  CPU_BASED_USE_IO_BITMAPS |
			  CPU_BASED_MONITOR_TRAP_FLAG |
			  CPU_BASED_PAUSE_EXITING);

	/* INTR_WINDOW_EXITING and NMI_WINDOW_EXITING are toggled dynamically */
	exec_control &= ~(CPU_BASED_INTR_WINDOW_EXITING |
			  CPU_BASED_NMI_WINDOW_EXITING);

	if (vmx->vcpu.arch.switch_db_regs & KVM_DEBUGREG_WONT_EXIT)
		exec_control &= ~CPU_BASED_MOV_DR_EXITING;

	if (!cpu_need_tpr_shadow(&vmx->vcpu))
		exec_control &= ~CPU_BASED_TPR_SHADOW;

#ifdef CONFIG_X86_64
	if (exec_control & CPU_BASED_TPR_SHADOW)
		exec_control &= ~(CPU_BASED_CR8_LOAD_EXITING |
				  CPU_BASED_CR8_STORE_EXITING);
	else
		exec_control |= CPU_BASED_CR8_STORE_EXITING |
				CPU_BASED_CR8_LOAD_EXITING;
#endif
	/* No need to intercept CR3 access or INVPLG when using EPT. */
	if (enable_ept)
		exec_control &= ~(CPU_BASED_CR3_LOAD_EXITING |
				  CPU_BASED_CR3_STORE_EXITING |
				  CPU_BASED_INVLPG_EXITING);
	if (kvm_mwait_in_guest(vmx->vcpu.kvm))
		exec_control &= ~(CPU_BASED_MWAIT_EXITING |
				CPU_BASED_MONITOR_EXITING);
	if (kvm_hlt_in_guest(vmx->vcpu.kvm))
		exec_control &= ~CPU_BASED_HLT_EXITING;
	return exec_control;
}
```

一句一句读，每一行都是「一条不该退出的指令」：

- `CPU_BASED_RDTSC_EXITING`：guest 读 TSC 不退出。KVM 靠 `kvm_read_l1_tsc` 换算偏移（第 25.8 节那次 `rdtsc()` 就是它），不需要每次拦下来。
- `CPU_BASED_USE_IO_BITMAPS`：不用 IO 位图，端口访问一律拦下，交给 `handle_io`。为什么不用位图？因为 KVM 想拦的端口很少（少数几个 PIO 设备），位图反而要维护两页内存；而且 `handle_io` 里的 `kvm_fast_pio` 很快。
- `CPU_BASED_CR3_LOAD_EXITING` / `STORE_EXITING` / `INVLPG_EXITING`：开了 EPT 就全放掉。guest 自己的页表切换不需要 KVM 参与 —— 这是 EPT 相对 shadow page table 最大的收益，第 26 篇会展开。
- `CPU_BASED_HLT_EXITING`：取决于 `kvm_hlt_in_guest`。guest 的 `hlt` 可以直接在硬件里执行（不退出），也可以拦下来走 KVM 的 halt-polling（第 27 篇）。默认拦，因为拦下来 KVM 才知道「这个 vCPU 闲了，可以把 CPU 让给别人」。
- `CPU_BASED_PAUSE_EXITING`：同理，默认拦 —— PAUSE 退出是 PLE（pause-loop exiting）机制的一部分，用来打破自旋锁死等。

`handle_io` 是少数必须拦的：

```c
// arch/x86/kvm/vmx/vmx.c:5596-5615
static int handle_io(struct kvm_vcpu *vcpu)
{
	unsigned long exit_qualification;
	int size, in, string;
	unsigned port;

	exit_qualification = vt_get_exit_qual(vcpu);
	string = (exit_qualification & 16) != 0;

	++vcpu->stat.io_exits;

	if (string)
		return kvm_emulate_instruction(vcpu, 0);

	port = exit_qualification >> 16;
	size = (exit_qualification & 7) + 1;
	in = (exit_qualification & 8) != 0;

	return kvm_fast_pio(vcpu, size, port, in);
}
```

`EXIT_QUALIFICATION` 在 IO 退出时的编码是：bit 16 起是端口号，bit 0-2 是位宽减一，bit 3 是方向（1 = in），bit 4 是「是不是字符串指令」（`rep ins/outs`）。字符串指令不能走 `kvm_fast_pio`（它一次只搬一个值），只能整条指令丢给模拟器。

第二级控制里还有几个开关：

```c
// arch/x86/kvm/vmx/vmx.c:4785-4797
	if (!enable_ept) {
		exec_control &= ~SECONDARY_EXEC_ENABLE_EPT;
		exec_control &= ~SECONDARY_EXEC_EPT_VIOLATION_VE;
		enable_unrestricted_guest = 0;
	}
	if (!enable_unrestricted_guest)
		exec_control &= ~SECONDARY_EXEC_UNRESTRICTED_GUEST;
	if (kvm_pause_in_guest(vmx->vcpu.kvm))
		exec_control &= ~SECONDARY_EXEC_PAUSE_LOOP_EXITING;
	if (!kvm_vcpu_apicv_active(vcpu))
		exec_control &= ~(SECONDARY_EXEC_APIC_REGISTER_VIRT |
				  SECONDARY_EXEC_VIRTUAL_INTR_DELIVERY);
	exec_control &= ~SECONDARY_EXEC_VIRTUALIZE_X2APIC_MODE;
```

`SECONDARY_EXEC_APIC_REGISTER_VIRT` + `VIRTUAL_INTR_DELIVERY` 是 APICv：guest 读写 APIC 寄存器、收发中断都不退出，硬件直接投递虚拟中断。这是 vCPU 数量上去之后最关键的一项优化 —— 没有它，每个中断都要走一次 exit。

`SECONDARY_EXEC_PAUSE_LOOP_EXITING` 是 PLE，`kvm_pause_in_guest` 为真时关掉 —— 典型场景是 vCPU 被 pin 在物理核上、并且只有一个 vCPU，那就没必要为 PAUSE 退出。

把这些合起来，结论就清楚了：**guest 里跑的是普通用户态代码时，一条指令都不会退出**。退出只发生在四类边界上：内存（EPT violation）、设备（IO/MMIO）、特权指令与 MSR、时钟与中断。KVM 的工作就是把这四类里能就地解决的都在内核里解决掉。

## 25.13 v7.4 相对老文章的改动

| 老文章里通常这么写 | 现在（本树 `v7.4.0-rc3`）实际是 |
| --- | --- |
| `arch/x86/kvm/kvm_main.c` | 通用部分早搬到了 `virt/kvm/kvm_main.c`，`arch/x86/kvm/` 只剩架构相关 |
| `srcu_read_lock(&kvm->srcu)` / `srcu_read_unlock` | 换成 `kvm_vcpu_srcu_read_lock(vcpu)` / `kvm_vcpu_srcu_read_unlock(vcpu)`（`include/linux/kvm_host.h:kvm_vcpu`），把 idx 存进 vCPU |
| `struct kvm_run` 里是 `immediate_exit` | 字段名变成 `immediate_exit__unsafe`，外面套了 `HINT_UNSAFE_IN_KVM()`（`include/uapi/linux/kvm.h:HINT_UNSAFE_IN_KVM`） |
| `vmx->exit_reason` | 抽到 `struct vcpu_vt`（`arch/x86/kvm/vmx/common.h`），类型是 `union vmx_exit_reason`，VMX 与 TDX 共用 |
| 退出分派直接查表 `kvm_vmx_exit_handlers[exit_reason](vcpu)` | 中间插了一段 `#ifdef CONFIG_MITIGATION_RETPOLINE` 的直接调用，给最热的七个原因绕开 retpoline |
| `vcpu->pid` 只有一个 `struct pid *` | 多了 `vcpu->pid_lock` 读写锁，让别的 vCPU 能在本 vCPU 跑在 `KVM_RUN` 里时读它（定向让出要用） |
| 进 guest 前后散着 `local_irq_disable()` | 收进 `guest_state_enter_irqoff()` / `guest_state_exit_irqoff()`，`vmx_vcpu_enter_exit` 整体标成 `noinstr` |
| 退出处理只有 `handle_exit` | 拆成 `handle_exit_irqoff`（关中断下做）和 `handle_exit`（开中断后做）两段 |
| `VM_EXIT_REASON` 直接读 VMCS | 原因码进 `vmx->vt.exit_reason.full`，`EXIT_QUALIFICATION` 走 `vt_get_exit_qual` 惰性读 + 寄存器可用位图 |

## 25.14 下一章

这一篇把「指令 → exit → 分派 → 回到 guest」这条主循环走通了。但有一条分支我们只提了一句就放过了：EPT violation。guest 访问一个还没映射的 guest 物理地址时，KVM 到底怎么补上那层映射？为什么开了 EPT 之后 guest 改自己的页表不再需要退出？

这两件事是第 26 篇的全部内容。

下一篇：[26 EPT 与内存虚拟化](./26-EPT与内存虚拟化.md)
