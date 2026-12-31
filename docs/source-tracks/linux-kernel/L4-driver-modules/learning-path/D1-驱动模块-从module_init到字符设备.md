---
description: "驱动模块是怎么进内核的：.ko 的 ELF 形状、insmod 到 module_init 的链路、module_init 的两个定义与 initcall 排序、模块状态机、符号导出与 GPL 约束、模块参数、卸载的引用计数，以及字符设备的 major/minor、cdev。行号基于 v7.4 树。"
---

# D1 驱动模块：从 module_init 到字符设备

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：`.ko` 的 ELF 段与 modpost 生成的 `__this_module`、`insmod` 到 `module_init` 的十步链路、`module_init` 的两个定义与 initcall 分级排序、`enum module_state` 的四个状态、`EXPORT_SYMBOL` 与 GPL-only 约束、`module_param` 到 `/sys/module/<name>/parameters/` 的读写路径、引用计数与 `rmmod` 失败的三种原因、`dev_t` 主次设备号、`alloc_chrdev_region` 与 `register_chrdev_region`、`cdev_init` / `cdev_add` / `cdev_del` 的分工、devtmpfs 自动建节点与 `/proc/devices`，最后给一个最小字符设备模块和动手清单。 | 2026-12-06 |

> 目标：把「一个驱动是怎么变成 `.ko` 的」「`insmod` 之后内核到底做了什么」「我的模块为什么
> `rmmod` 不掉」「字符设备的 `/dev/xxx` 节点是哪来的」这四件事，拆到函数与结构体字段这一层。
> 读完你应该能回答：
> `insmod foo.ko` 这条命令，从用户态到 `module_init` 被调用，中间经过哪几个系统调用和哪几个内核函数？
> `module_init()` 这个宏在 `include/linux/module.h` 里为什么有**两个**定义，各自服务于什么场景？
> 为什么一个模块明明 `dmesg` 里报了错，`rmmod` 还是卸不掉它？
> `cdev_init` 和 `cdev_add` 到底差在哪一步，漏掉哪一个会怎样？
>
> 本文所有行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`，
> `git describe` 为 `v7.4-rc3-149-g666539eecdf4`）。
> 前面几章读的是内核**自己**怎么工作；这一章往下走一层，读内核怎么把**驱动**装进来、
> 又怎么跟**设备**说话。

## D1.1 全景：一条命令背后的十步

先把整条链路摆出来。这一章讲的东西串起来是这样一条路径，分两张图：
第一张从源码走到符号解析，第二张从模块成形走到设备节点出现。

```mermaid flowchart TD
    A["源码 foo.c<br/>obj-m += foo.o"] --> B["foo.o + foo.mod.o<br/>scripts/Makefile.modfinal:ld_ko_o"]
    B --> C["foo.ko<br/>ELF: .modinfo / __versions / __param"]
    C --> D["insmod foo.ko<br/>userspace"]
    D --> E["finit_module(fd,args,flags)<br/>kernel/module/main.c:finit_module"]
    E --> F["load_module(info,uargs,flags)<br/>kernel/module/main.c:load_module"]
    F --> G["simplify_symbols<br/>kernel/module/main.c:simplify_symbols"]
    G --> H["resolve_symbol<br/>kernel/module/main.c:resolve_symbol"]
```

符号解析完，模块才真正成形，接着走到 init 函数和字符设备注册：

```mermaid flowchart TD
    H["resolve_symbol<br/>kernel/module/main.c:resolve_symbol"] --> I["complete_formation<br/>kernel/module/main.c:complete_formation"]
    I --> J["do_init_module<br/>kernel/module/main.c:do_init_module"]
    J --> K["do_one_initcall(mod->init)<br/>init/main.c:do_one_initcall"]
    K --> L["alloc_chrdev_region<br/>fs/char_dev.c:alloc_chrdev_region"]
    L --> M["cdev_init / cdev_add<br/>fs/char_dev.c"]
    M --> N["device_create → devtmpfs_create_node<br/>drivers/base/core.c:device_add"]
```

这两张图里最值得注意的一条线是 `E → F → J`：用户态只有一次系统调用，内核侧却要走完
「ELF 校验 → 符号解析 → 重定位 → 状态迁移 → 调用 init」这一整条流水线；
任何一步失败，用户态拿到的都是一个负 errno。

## D1.2 `.ko` 是什么：一个被特殊约定过的 ELF 文件

### D1.2.1 先把目录挂进构建

`.ko` 是编译产物，不是源文件。要让一个目录参与内核构建，最基本的动作是在那个目录里
放一个 `Makefile`，写上 `obj-m`：

```makefile
# 这个目录会被 Kbuild 当作「可加载模块目录」处理
obj-m := mydev.o

# 或者按配置项决定进内核还是变模块
obj-$(CONFIG_MYDEV) += mydev.o
```

`obj-$(CONFIG_FOO) += foo.o` 这种写法在内核树里到处都是，比如 `kernel/Makefile:CONFIG_MULTIUSER`：

```makefile
# kernel/Makefile:15-16
obj-$(CONFIG_MULTIUSER)	+= groups.o
obj-$(CONFIG_VHOST_TASK)	+= vhost_task.o
```

注意 `kernel/Makefile` 开头那一大坨 `obj-y` —— 那是**编进内核本体**的，
和 `obj-m` 是两回事：

| 写法 | 产物 | 加载时机 | 典型用途 |
| --- | --- | --- | --- |
| `obj-y += foo.o` | 直接进 `vmlinux` | 开机 `do_initcalls()` | 核心子系统的必备代码 |
| `obj-m += foo.o` | 独立 `foo.ko` | 用户态 `insmod` | 可以按需装卸的驱动 |
| `obj-$(CONFIG_X) += foo.o` | 取决于配置 | 取决于配置 | 同一份代码两种命运 |

`obj-$(CONFIG_X)` 的好处是**一份源码、两种编译结果**：配置打开就编进内核，
配置关掉就编成模块。驱动代码可以同时满足「发行版要预置」和「我本地要调试」两种需求，
不用维护两棵树。

Kbuild 怎么把这个 `obj-m` 展开成实际的编译目标，在 `scripts/Makefile.build` 里：

```makefile
# scripts/Makefile.build:49-51
# When an object is listed to be built compiled-in and modular,
# only build the compiled-in version
obj-m := $(filter-out $(obj-y),$(obj-m))
```

这行是在处理「同一个 `.o` 既在 `obj-y` 又在 `obj-m`」的情况 —— 只编进内核那一份。
接着是子目录的展开：

```makefile
# scripts/Makefile.build:69-73
ifdef need-modorder
obj-m := $(patsubst %/,%/modules.order, $(filter %/, $(obj-y)) $(obj-m))
else
obj-m := $(filter-out %/, $(obj-m))
endif
```

`obj-m` 里如果写的是目录名 `foo/`，会被替换成 `foo/modules.order` —— 一个记录
「这个目录下有哪些模块、顺序如何」的清单文件。真正生成它的规则在
`scripts/Makefile.build:cmd_gen_order`：

```makefile
# scripts/Makefile.build:510-511
$(obj)/modules.order: $(obj-m) FORCE
	$(call if_changed,gen_order)
```

`modules.order` 是模块加载顺序的依据。内核在启动时会按这个顺序把预置模块
一个个塞进去，保证依赖在前、依赖者在后。

最后 `scripts/Makefile.build:addprefix` 给所有目标加上目录前缀：

```makefile
# scripts/Makefile.build:117-117
obj-m		:= $(addprefix $(obj)/, $(obj-m))
```

### D1.2.2 外部模块：不用重编整个内核

改一行驱动代码就重编整个内核是折磨。内核为此提供了一条「外部模块」的路：
在源码树之外放一个目录，用 `make M=` 指过去。

```makefile
# Makefile:131-135
# Use make M=dir or set the environment variable KBUILD_EXTMOD to specify the
# directory of external module to build. Setting M= takes precedence.
ifeq ("$(origin M)", "command line")
  KBUILD_EXTMOD := $(M)
endif
```

`M=` 优先于环境变量 `KBUILD_EXTMOD`（`Makefile:KBUILD_EXTMOD` 把它 export 出去）。
于是在你自己的模块目录里：

```makefile
# Makefile（放在你的外部模块目录里）
obj-m := mydev.o
```

编译：

```bash
make -C /lib/modules/$(uname -r)/build M=$(pwd) modules
```

`-C` 切到**已装内核**的构建目录（`/lib/modules/<版本>/build` 通常是指向
`/usr/src/linux-headers-<版本>` 的符号链接），`M=` 告诉它「我这是个外部模块目录」，
`modules` 目标走 `scripts/Makefile.modfinal`。

这里有个工程上的取舍要说清楚：外部模块是拿**当前运行内核**的头文件编译的，
所以它只能跟那个内核版本配套。`vermagic` 不匹配时内核会拒绝加载
（`kernel/module/main.c:check_modinfo`）：

```c
// kernel/module/main.c:2669-2673
	} else if (!same_magic(modmagic, vermagic, info->index.vers)) {
		pr_err("%s: version magic '%s' should be '%s'\n",
		       info->name, modmagic, vermagic);
		return -ENOEXEC;
	}
```

`vermagic` 里编码了内核版本、SMP、preempt 模型、编译器版本这些东西。
它存在 `.modinfo` 段里，由 modpost 生成，作用就是**防止你把为内核 A 编的模块
塞进内核 B**。历史上这个检查救过无数人 —— 一个模块里的结构体布局和另一个内核
对不上，插进去就是内核崩溃，而崩溃现场往往毫无线索。`vermagic` 是在崩溃之前
唯一能拦住你的东西。

### D1.2.3 `.ko` 的内部：几个有特殊含义的 ELF 段

`.ko` 是个普通的可重定位 ELF 文件（`ET_REL`），但内核给它约定了几个段。
每个段承担一项「让内核在运行时能问出点什么」的职责：

| 段名 | 谁生成 | 内核用它干什么 | 相关代码位置 |
| --- | --- | --- | --- |
| `.modinfo` | `MODULE_INFO` 宏 | 存 license / author / description / vermagic 等文本 | `include/linux/moduleparam.h:MODULE_INFO` |
| `__versions` | modpost | 记录本模块用到的每个外部符号的 CRC | `scripts/mod/modpost.c:add_versions` |
| `__ksymtab` | `EXPORT_SYMBOL` | 本模块**导出**的符号表 | `include/linux/export-internal.h:__KSYMTAB` |
| `__kcrctab` | modpost | 导出符号的版本 CRC | `include/linux/export-internal.h:SYMBOL_CRC` |
| `__kflagstab` | modpost | 导出符号的标志位（GPL-only 等） | `include/linux/export-internal.h:SYMBOL_FLAGS` |
| `__param` | `module_param` 宏 | 本模块的参数表 | `include/linux/moduleparam.h:__module_param_call` |
| `.gnu.linkonce.this_module` | modpost | 一个 `struct module` 静态实例 | `scripts/mod/modpost.c:__this_module` |

加载器在 `kernel/module/main.c:find_module_sections` 一次性把这些段找出来：

```c
// kernel/module/main.c:2682-2689
static int find_module_sections(struct module *mod, struct load_info *info)
{
	mod->kp = section_objs(info, "__param",
			       sizeof(*mod->kp), &mod->num_kp);
	mod->syms = section_objs(info, "__ksymtab",
				 sizeof(*mod->syms), &mod->num_syms);
	mod->crcs = section_addr(info, "__kcrctab");
	mod->flagstab = section_addr(info, "__kflagstab");
```

看这段代码就知道：`struct module` 里那几个字段（`kp` / `num_kp` / `syms` / `crcs` /
`flagstab` / `num_syms`）不是内核自己填的，而是**直接指向模块 ELF 里的段**。
换句话说，模块把自己的表摊开，内核拿指针指着。这比内核再复制一份省内存，
也避免了「内核的副本和模块里的原件不一致」这类问题。

链接器脚本 `scripts/module.lds.S` 决定这些段最终落在 `.ko` 的什么位置：

```c
// scripts/module.lds.S:9-19
SECTIONS {
	/DISCARD/ : {
		*(.discard)
		*(.discard.*)
		*(.export_symbol)
		*(.no_trim_symbol)
	}

	__ksymtab		0 : ALIGN(8) { *(SORT(___ksymtab+*)) }
	__kcrctab		0 : ALIGN(4) { *(SORT(___kcrctab+*)) }
	__kflagstab		0 : ALIGN(1) { *(SORT(___kflagstab+*)) }
```

注意 `/DISCARD/` 里丢掉了 `.export_symbol`。这个段是编译期给 modpost 看的
「我导出了哪些符号、什么 license」，链接成 `.ko` 时就可以扔了 ——
但**不能扔在编译期**，因为 modpost 正是靠它生成 `__ksymtab` 和 `Module.symvers`。
典型的「构建期元数据」：活在 `.o` 里，死在 `.ko` 里。

### D1.2.4 `__this_module`：模块自己的身份证

`.ko` 里还有一个非常特殊的段：`.gnu.linkonce.this_module`。它是 modpost
为每个模块生成的一个 `struct module` 的静态实例：

```c
// scripts/mod/modpost.c:1872-1882
	buf_printf(b, "__visible struct module __this_module\n");
	buf_printf(b, "__section(\".gnu.linkonce.this_module\") = {\n");
	buf_printf(b, "\t.name = KBUILD_MODNAME,\n");
	if (mod->has_init)
		buf_printf(b, "\t.init = init_module,\n");
	if (mod->has_cleanup)
		buf_printf(b, "#ifdef CONFIG_MODULE_UNLOAD\n"
			      "\t.exit = cleanup_module,\n"
			      "#endif\n");
	buf_printf(b, "\t.arch = MODULE_ARCH_INIT,\n");
	buf_printf(b, "};\n");
```

这一小段代码解释了一个关键问题：**内核怎么知道该调用哪个 init 函数？**
答案是 —— 不是内核「知道」，而是模块**自己说**。

modpost 在生成这段代码时，
已经通过符号表认出了 `init_module` 和 `cleanup_module` 这两个符号
（`scripts/mod/modpost.c:handle_symbol` 附近），于是把它们的地址填进 `struct module` 的
`init` / `exit` 指针。

内核加载时把这段内存搬进最终位置（`kernel/module/main.c:move_module`），
`struct module` 的 `init` 字段就自动指向了驱动写的那个函数。内核只管在恰当的
时机调用 `mod->init`（`kernel/module/main.c:do_init_module`），至于「哪个函数」，
是模块在编译期就写死在数据段里的。

这就是为什么 `module_init()` 这个宏在**可加载模块**场景下必须造出一个
名字恰好叫 `init_module` 的符号：modpost 靠这个名字去认领。

## D1.3 从 `insmod` 到 `module_init`

### D1.3.1 用户态：`insmod` 只是个 `finit_module` 的封装

`insmod` 这个命令本身是 util-linux 里的一个很薄的壳。它打开 `.ko` 文件，
然后调 `finit_module(2)`。内核侧对应的系统调用在 `kernel/module/main.c:finit_module`：

```c
// kernel/module/main.c:3835-3852
SYSCALL_DEFINE3(finit_module, int, fd, const char __user *, uargs, int, flags)
{
	int err = may_init_module();
	if (err)
		return err;

	pr_debug("finit_module: fd=%d, uargs=%p, flags=%i\n", fd, uargs, flags);

	if (flags & ~(MODULE_INIT_IGNORE_MODVERSIONS
		      |MODULE_INIT_IGNORE_VERMAGIC
		      |MODULE_INIT_COMPRESSED_FILE))
		return -EINVAL;

	CLASS(fd, f)(fd);
	if (fd_empty(f))
		return -EBADF;
	return idempotent_init_module(fd_file(f), uargs, flags);
}
```

`finit_module` 传的是**文件描述符**，比老式的 `init_module`（传整块内存）省事：
内核可以直接用 `kernel_read_file` 把文件读进来，不用先 `copy_from_user` 搬一大块。

`insmod` 走的是 `finit_module`；`init_module`（`kernel/module/main.c:init_module`）
是历史接口，现在基本没人用了。

`flags` 里那几个 `MODULE_INIT_IGNORE_*` 是给 `modprobe --force` 用的后门：
强制忽略版本与 vermagic 不匹配。内核会因此给模块打上污点标记
（`TAINT_FORCED_RMMOD`），让用户知道自己干了什么。

### D1.3.2 内核侧：`load_module` 的十步

两个系统调用最后都汇进 `load_module`（`kernel/module/main.c:load_module`）。
这是整个模块机制的中枢，把一个 ELF 文件变成一个活着的 `struct module`：

```c
// kernel/module/main.c:3452-3458
static int load_module(struct load_info *info, const char __user *uargs,
		       int flags)
{
	struct module *mod;
	bool module_allocated = false;
	long err = 0;
	char *args = NULL, *after_dashes;
```

它做的事按顺序是：

**第一步，签名校验。** `module_sig_check`（`kernel/module/main.c:module_sig_check`）。
如果内核开了 `CONFIG_MODULE_SIG`，模块必须带有效签名。这一步放在最前面是刻意的 ——
注释里写得很清楚：签名检查只需要 `info->len`，不需要解析任何节，
这样「一个损坏的模块」在还没被解析之前就被拦下了。

**第二步，ELF 结构校验。** `elf_validity_cache_copy`（`kernel/module/main.c:elf_validity_cache_copy`）。
检查 ELF 头、各个节是不是唯一、`.gnu.linkonce.this_module` 的大小是不是
恰好等于当前内核的 `sizeof(struct module)`。

这个检查非常值得注意。`struct module` 里嵌着 `atomic_t refcnt`、
各种函数指针、内核自己才知道含义的字段。如果模块是为**另一个**内核编的，
这个结构体的大小和布局都可能不同，硬用下去等于把错误的指针当成函数指针调用。
所以内核直接拒绝：

```c
// kernel/module/main.c:2172-2176
		if (shdr->sh_size != sizeof(struct module)) {
			pr_err("module %s: .gnu.linkonce.this_module section size must match the kernel's built struct module size at run time\n",
				info->name ?: "(missing .modinfo section or name field)");
			return -ENOEXEC;
		}
```

**第三步，分配内存并搬运。** `layout_and_allocate`（`kernel/module/main.c:layout_and_allocate`）。
计算每个节要占多大、按什么顺序排（代码在前、只读数据、数据、bss），
分配内存，把 `.ko` 里的内容搬过去。

这一步在硬件上对应的是：模块的代码最终要跑在**可执行内存**里。
x86 上有 NX 位，x86_64 上有 `CONFIG_STRICT_KERNEL_RWX`，
内核必须显式把代码段映射成可执行、数据段映射成不可执行。

`module_enable_rodata_ro` / `module_enable_data_nx` / `module_enable_text_rox`
这三个调用（`kernel/module/main.c:complete_formation`）就是在做这件事。
模块代码和内核代码一样，要享受同一套内存保护策略。

**第四步，占位并查重。** `add_unformed_module`（`kernel/module/main.c:add_unformed_module`）。
把模块挂进全局链表，同时设状态：

```c
// kernel/module/main.c:3316-3323
static int add_unformed_module(struct module *mod)
{
	int err;

	mod->state = MODULE_STATE_UNFORMED;

	mutex_lock(&module_mutex);
	err = module_patient_check_exists(mod->name, FAIL_DUP_MOD_LOAD);
```

为什么要这么早就进链表？因为要**防重入**。两个进程同时 `insmod` 同一个模块，
第二个必须失败而不是把第一个的内存踩了。同时，这个「占位」的状态让
`find_module` 之类的查询能看见它，避免同一份模块被加载两次。

**第五步，初始化引用计数。** `module_unload_init`（`kernel/module/main.c:module_unload_init`）：

```c
// kernel/module/main.c:660-678
#define MODULE_REF_BASE	1

/* Init the unload section of the module. */
static int module_unload_init(struct module *mod)
{
	/*
	 * Initialize reference counter to MODULE_REF_BASE.
	 * refcnt == 0 means module is going.
	 */
	atomic_set(&mod->refcnt, MODULE_REF_BASE);

	INIT_LIST_HEAD(&mod->source_list);
	INIT_LIST_HEAD(&mod->target_list);

	/* Hold reference count during initialization. */
	atomic_inc(&mod->refcnt);

	return 0;
}
```

引用计数初值是 1（`MODULE_REF_BASE`），初始化期间再加 1；
`refcnt == 0` 意味着「正在卸载」。这个编码方式很省事 ——
判断「能不能卸」就是判断计数是不是只剩那个 base。

**第六步，找节并解析 modinfo。** `find_module_sections`（`kernel/module/main.c:find_module_sections`）
把 `__param` / `__ksymtab` 等段的地址挂到 `struct module` 上。

`setup_modinfo`（`kernel/module/main.c:setup_modinfo`）从 `.modinfo` 里读出 license、author 等字段。

**第八步，符号解析。** `simplify_symbols`（`kernel/module/main.c:simplify_symbols`）。
这是整个流程里最核心的一步。模块里的外部符号在 `.ko` 里是**未定义**的
（`SHN_UNDEF`），它们的真实地址要在运行时从内核或者别的模块里查：

```c
// kernel/module/main.c:1579-1596
		case SHN_UNDEF:
			ksym = resolve_symbol_wait(mod, info, name);
			/* Ok if resolved.  */
			if (ksym && !IS_ERR(ksym)) {
				sym[i].st_value = kernel_symbol_value(ksym);
				break;
			}

			/* Ok if weak or ignored.  */
			if (!ksym &&
			    (ELF_ST_BIND(sym[i].st_info) == STB_WEAK ||
			     ignore_undef_symbol(info->hdr->e_machine, name)))
				break;

			ret = PTR_ERR(ksym) ?: -ENOENT;
			pr_warn("%s: Unknown symbol %s (err %d)\n",
				mod->name, name, ret);
			break;
```

这就是「加载一个模块」在硬件意义上的核心动作：把一份**带空洞的可执行代码**
的空洞全部填上，让它变成一份能跑的完整程序。链接器在编译期填的是同一个洞，
只不过那会儿填的是编译时的地址；运行时填的是**当前的**地址，
因为模块是动态插入的，别的模块可能还没加载。

顺带一提，这一步也是模块之间依赖关系的建立点 —— 解析一个符号的同时，
内核会给符号的**属主模块**加一次引用（`ref_module`，`kernel/module/main.c:ref_module`），
并把「谁依赖谁」记到双向链表里。

**第九步，重定位。** `apply_relocations`（`kernel/module/main.c:apply_relocations`）。
ELF 里除了符号地址，还有各种重定位项：`.text` 里的相对跳转、
数据段里的绝对地址引用。`.ko` 是 `ET_REL`，所有地址都是相对于节的偏移，
必须逐条修正。

**第十步，成型 + 调用 init。** `complete_formation`（`kernel/module/main.c:complete_formation`）
把状态推到 `COMING`，然后 `do_init_module`（`kernel/module/main.c:do_init_module`）
真正调用驱动的初始化函数。

### D1.3.3 `do_init_module`：init 到底是怎么被调用的

```c
// kernel/module/main.c:3130-3155
	do_mod_ctors(mod);
	/* Start the module */
	if (mod->init != NULL)
		ret = do_one_initcall(mod->init);
	if (ret < 0) {
		/*
		 * -EEXIST is reserved by [f]init_module() to signal to userspace that
		 * a module with this name is already loaded. Use something else if the
		 * module itself is returning that.
		 */
		if (ret == -EEXIST)
			ret = -EBUSY;

		goto fail_free_freeinit;
	}
	if (ret > 0)
		pr_warn("%s: init suspiciously returned %d, it should follow 0/-E convention\n",
			mod->name, ret);

	/* Now it's a first class citizen! */
	mod->state = MODULE_STATE_LIVE;
	blocking_notifier_call_chain(&module_notify_list,
				     MODULE_STATE_LIVE, mod);

	/* Delay uevent until module has finished its init routine */
	kobject_uevent(&mod->mkobj.kobj, KOBJ_ADD);
```

几个细节：

- `do_one_initcall` 是 `init/main.c:do_one_initcall` 的那个函数，**编进内核**的启动流程里，
  也用来跑内核自身的 initcall。模块的 init 走的是同一条路，所以模块 init
  里那些「不能睡眠」「不能有 preempt 计数不平衡」的约束跟内核 initcall 完全一样。
  `do_one_initcall` 会在返回后检查 preempt 计数和中断状态，
  不平衡就 `WARN`。
- init 返回值必须遵守 **0 / 负 errno** 约定。返回正数会被警告
  （上面那句 `init suspiciously returned %d`）；返回 `-EEXIST` 会被改写成
  `-EBUSY`，因为 `-EEXIST` 是系统调用保留给「模块已存在」的。
- **状态变 `LIVE` 是在 init 成功之后**。init 返回负数就跳到 `fail` 分支，
  把状态设成 `GOING` 然后释放内存。
- `kobject_uevent` 被**刻意延后**到 init 之后。uevent 会触发 udev，
  udev 可能立刻去 `open()` 你的设备节点 —— 如果这时候 init 还没做完，
  用户态就能碰到一个半成品设备。

## D1.4 `module_init` 的两个定义，以及 initcall 怎么排序

这是本章最容易被搞混、也最值得掰开讲的一段。

### D1.4.1 两个定义，分别在 89 行和 131 行

`include/linux/module.h` 里 `module_init` 出现了两次，因为在 `#ifndef MODULE`
的两边各有一份：

```c
// include/linux/module.h:89
#define module_init(x)	__initcall(x);
```

```c
// include/linux/module.h:130-136
/* Each module must use one module_init(). */
#define module_init(initfn)					\
	static inline initcall_t __maybe_unused __inittest(void)		\
	{ return initfn; }					\
	int init_module(void) __copy(initfn)			\
		__attribute__((alias(#initfn)));		\
	___ADDRESSABLE(init_module, __initdata);
```

**89 行那个是「编进内核」的版本。** 它把函数指针放进 `.initcall6.init` 节，
链接器脚本把这些节收集起来，开机时由 `do_initcalls()` 统一按顺序调用。
这个场景下不需要 `init_module` 这个名字 —— 内核自己知道该调哪个函数指针。

**131 行那个是「编成可加载模块」的版本。** 它干了两件事：

1. 造一个 `initcall_t` 类型的桩函数 `__inittest`，让类型检查能过 ——
   这样 `module_init` 的参数必须是 `int (*)(void)`，写错了编译器会报。
2. 造一个符号名叫 **`init_module`** 的函数，它是真正的 init 函数（或者是它的别名）
   通过 `__attribute__((alias))` 挂上来的。

`__attribute__((alias))` 的语义是：「这个符号和另一个符号是同一个东西」。
所以 `init_module` 和驱动的 `mydev_init` 是同一个地址。modpost 在扫符号表时
看到 `init_module`，就知道这个模块有 init 函数，并且知道它是谁。

同理 `module_exit`（`include/linux/module.h:module_exit`）造出 `cleanup_module`：

```c
// include/linux/module.h:138-144
/* This is only required if you want to be unloadable. */
#define module_exit(exitfn)					\
	static inline exitcall_t __maybe_unused __exittest(void)		\
	{ return exitfn; }					\
	void cleanup_module(void) __copy(exitfn)		\
		__attribute__((alias(#exitfn)));		\
	___ADDRESSABLE(cleanup_module, __exitdata);
```

`module_exit` 是**可选的**。只写 `module_init` 不写 `module_exit` 的模块
仍然能加载，但卸不掉 —— `kernel/module/main.c:delete_module` 有这个检查：

```c
// kernel/module/main.c:858-866
	/* If it has an init func, it must have an exit func to unload */
	if (mod->init && !mod->exit) {
		forced = try_force_unload(flags);
		if (!forced) {
			/* This module can't be removed */
			ret = -EBUSY;
			goto out;
		}
	}
```

### D1.4.2 那为什么不用 `__attribute__((constructor))`？

C 语言的 constructor 特性看起来更省事：写个 `__attribute__((constructor))`，
链接器自动在 `main()` 之前调用。内核为什么不用？

**第一，顺序不可控。** constructor 的执行顺序依赖链接顺序，
不同工具链、不同链接脚本的结果可能不一样。内核里有一大堆模块之间有严格的
初始化依赖关系（先有总线，才能有设备；先有时钟，才能有串口），
需要一套**明确的、可分级的**顺序机制。

initcall 就是这套机制。`include/linux/init.h:device_initcall` 定义了各级：

```c
// include/linux/init.h:306-311
#define device_initcall(fn)		__define_initcall(fn, 6)
#define device_initcall_sync(fn)	__define_initcall(fn, 6s)

#define late_initcall(fn)		__define_initcall(fn, 7)
#define late_initcall_sync(fn)		__define_initcall(fn, 7s)

#define __initcall(fn) device_initcall(fn)
```

一共八个等级：`pure` / `core` / `postcore` / `arch` / `subsys` / `fs` / `device` / `late`。
名字直接告诉你这一级的语义：`pure` 只初始化静态构造不了的变量、不依赖任何别的东西；
`fs` 是文件系统；`device` 是设备；`late` 是最后。

**第二，需要能失败。** 内核 initcall 返回负 errno 会让启动失败或者降级，
内核能据此决定「这个功能不可用，但系统还能跑」。constructor 没有返回值，
失败了没人知道。

**第三，需要和链接器脚本配合。** initcall 节的顺序不是靠链接顺序定的，
而是靠 `include/asm-generic/vmlinux.lds.h:INIT_CALLS` 的链接脚本：

```c
// include/asm-generic/vmlinux.lds.h:982-994
#define INIT_CALLS							\
		__initcall_start = .;					\
		KEEP(*(.initcallearly.init))				\
		INIT_CALLS_LEVEL(0)					\
		INIT_CALLS_LEVEL(1)					\
		INIT_CALLS_LEVEL(2)					\
		INIT_CALLS_LEVEL(3)					\
		INIT_CALLS_LEVEL(4)					\
		INIT_CALLS_LEVEL(5)					\
		INIT_CALLS_LEVEL(rootfs)				\
		INIT_CALLS_LEVEL(6)					\
		INIT_CALLS_LEVEL(7)					\
		__initcall_end = .;
```

注意每个 `INIT_CALLS_LEVEL(level)` 展开成
`KEEP(*(.initcall##level##.init))` 和 `KEEP(*(.initcall##level##s.init))`。
`KEEP` 是必须的：链接器会做死代码消除，不 `KEEP` 的节会被丢掉。

`include/linux/init.h:__define_initcall` 那一节的注释解释了为什么：

> Initcalls are run by placing pointers in initcall sections that the kernel iterates at runtime. The linker can do dead code / data elimination and remove that completely, so the initcall sections have to be marked as KEEP() in the linker script.

**第四，可回收。** init 相关的内存（`MOD_INIT_TEXT` / `MOD_INIT_DATA` /
`MOD_INIT_RODATA`）在 init 跑完后是可以释放的 —— 初始化代码用完就没用了，
留着白占内存。

`do_init_module` 里把它们的地址记在 `freeinit` 里，
`do_free_init`（`kernel/module/main.c:do_free_init`）在 `synchronize_rcu()` 之后才真正释放，
确保没有 CPU 还在跑里面的代码。

constructor 做不到这件事：链接器把 `.init_array` 放在固定位置，没人告诉内核
「这块内存可以回收了」。

### D1.4.3 initcall 是怎么被调用的

`init/main.c:initcall_levels` 定义了每一级的起止位置：

```c
// init/main.c:1439-1461
static initcall_entry_t *initcall_levels[] __initdata = {
	__initcall0_start,
	__initcall1_start,
	__initcall2_start,
	__initcall3_start,
	__initcall4_start,
	__initcall5_start,
	__initcall6_start,
	__initcall7_start,
	__initcall_end,
};

/* Keep these in sync with initcalls in include/linux/init.h */
static const char *initcall_level_names[] __initdata = {
	"pure",
	"core",
	"postcore",
	"arch",
	"subsys",
	"fs",
	"device",
	"late",
};
```

这八个指针是链接脚本里的符号。链接脚本按 `INIT_CALLS` 宏的顺序摆放各个节，
于是这些符号的**内存顺序**就是 initcall 的**执行顺序**。这是典型的
「用数据布局表达控制流」—— 没有运行时排序，没有额外数据结构，代价只是一段链接脚本。

`do_initcalls`（`init/main.c:do_initcalls`）在 `do_basic_setup` 里被调用
（`init/main.c:do_basic_setup`），逐级遍历。

## D1.5 模块状态机：四个状态，五个迁移点

`include/linux/module.h:module_state` 的 `enum module_state` 只有**四个**值：

```c
// include/linux/module.h:306-311
enum module_state {
	MODULE_STATE_LIVE,	/* Normal state. */
	MODULE_STATE_COMING,	/* Full formed, running module_init. */
	MODULE_STATE_GOING,	/* Going away. */
	MODULE_STATE_UNFORMED,	/* Still setting it up. */
};
```

| 状态 | 含义 | 进入点 | 离开点 |
| --- | --- | --- | --- |
| `UNFORMED` | 刚进链表，结构还没填完 | `add_unformed_module`，`kernel/module/main.c:add_unformed_module` | `complete_formation` → `COMING` |
| `COMING` | 结构完整，init 正在跑或即将跑 | `complete_formation`，`kernel/module/main.c:complete_formation` | init 成功 → `LIVE`；失败 → `GOING` |
| `LIVE` | 正常服役中 | `do_init_module`，`kernel/module/main.c:do_init_module` | 开始卸载 → `GOING` |
| `GOING` | 正在走完生命周期 | `try_stop_module`，`kernel/module/main.c:try_stop_module` | `free_module` 里回到 `UNFORMED` 再摘链 |

这个状态机存在的理由，跟「谁在用我」这个问题直接相关。

`UNFORMED` 期间模块**不能被使用**。`find_symbol` 在遍历模块链表时会跳过它们
（`kernel/module/main.c:find_symbol`）：

```c
// kernel/module/main.c:425-426
		if (mod->state == MODULE_STATE_UNFORMED)
			continue;
```

因为这时候模块的符号表还没解析完、重定位还没做完，
你要是能拿到它的符号地址，那个地址是无效的。

`COMING` 是个很微妙的中间态。`kernel/module/main.c:complete_formation` 的注释解释了它存在的理由：

```c
// kernel/module/main.c:3362-3366
	/*
	 * Mark state as coming so strong_try_module_get() ignores us,
	 * but kallsyms etc. can see us.
	 */
	mod->state = MODULE_STATE_COMING;
```

也就是说：**别人可以「看见」这个模块，但还不能「抓住」它**。
`kallsyms` 要能列出它的符号（调试器要用），
但 `try_module_get` 不能成功（因为它的 init 可能失败）。

`try_module_get` 的实现正好利用了这个：

```c
// include/linux/module.h:609-617
static inline bool module_is_live(struct module *mod)
{
	return mod->state != MODULE_STATE_GOING;
}

static inline bool module_is_coming(struct module *mod)
{
        return mod->state == MODULE_STATE_COMING;
}
```

注意 `module_is_live` 的定义是「**不是** `GOING`」而不是「**是** `LIVE`」。
这是个刻意的宽松写法 —— 处于 `UNFORMED` 和 `COMING` 的模块也被认为 live，
因为它们马上就要 live 了，先让它们被人抓住，总比 unload 到一半才发现
有人在用要好。

`GOING` 则是终态前的标志。`module_flags` 会给它加个 `-` 号
（`kernel/module/main.c:module_flags`），`lsmod` 里就能看到一个正在消失的模块。

`kernel/module/main.c:show_initstate` 有一份人类可读的状态输出：

```c
// kernel/module/main.c:1009-1021
	switch (mk->mod->state) {
	case MODULE_STATE_LIVE:
		state = "live";
		break;
	case MODULE_STATE_COMING:
		state = "coming";
		break;
	case MODULE_STATE_GOING:
		state = "going";
		break;
	default:
		BUG();
	}
```

`/sys/module/<name>/initstate` 就是读这个。

## D1.6 符号、依赖与 modinfo

### D1.6.1 `EXPORT_SYMBOL` 到底做了什么

```c
// include/linux/export.h:89-94
#define EXPORT_SYMBOL(sym)		_EXPORT_SYMBOL(sym, "")
#define EXPORT_SYMBOL_GPL(sym)		_EXPORT_SYMBOL(sym, "GPL")
#define EXPORT_SYMBOL_NS(sym, ns)	__EXPORT_SYMBOL(sym, "", ns)
#define EXPORT_SYMBOL_NS_GPL(sym, ns)	__EXPORT_SYMBOL(sym, "GPL", ns)

#define EXPORT_SYMBOL_FOR_MODULES(sym, mods) __EXPORT_SYMBOL(sym, "GPL", "module:" mods)
```

只有 `EXPORT_SYMBOL` 和 `EXPORT_SYMBOL_GPL` 的差别是一个字符串：`""` 还是 `"GPL"`。
展开到最底层是 `include/linux/export.h:___EXPORT_SYMBOL`：

```c
// include/linux/export.h:33-39
#define ___EXPORT_SYMBOL(sym, license, ns...)		\
	.section ".export_symbol","a"		ASM_NL	\
	__export_symbol_##sym:			ASM_NL	\
		.asciz license			ASM_NL	\
		.ascii ns "\0"			ASM_NL	\
		__EXPORT_SYMBOL_REF(sym)	ASM_NL	\
	.previous
```

它把「符号名 + license + namespace」写进 `.export_symbol` 段。
modpost 扫 `.o` 文件时读这个段（`scripts/mod/modpost.c:parse_elf`），
生成三样东西：

1. `__ksymtab` —— 符号表本身（名字 + 地址 + namespace）
2. `__kcrctab` —— 每个符号的 CRC
3. `__kflagstab` —— 每个符号的标志位（GPL-only 就是其中一个）

同时把所有模块的导出符号汇总成 `Module.symvers`，供后续模块链接时查表。

`Module.symvers` 的格式在 `scripts/mod/modpost.c:write_dump`：

```c
// scripts/mod/modpost.c:2242-2245
			buf_printf(&buf, "0x%08x\t%s\t%s\tEXPORT_SYMBOL%s\t%s\n",
				   sym->crc, sym->name, mod->name,
				   sym->is_gpl_only ? "_GPL" : "",
				   sym->namespace);
```

倒数第二列是 `EXPORT_SYMBOL` 或 `EXPORT_SYMBOL_GPL` —— **GPL 属性被写进了一个
纯文本文件**。这是 modpost 记录 license 的方式。

### D1.6.2 GPL-only：不是形式主义

`include/linux/module_symbol.h:ksym_flags` 定义了标志位：

```c
// include/linux/module_symbol.h:6-8
enum ksym_flags {
	KSYM_FLAG_GPL_ONLY	= 1 << 0,
};
```

内核在解析符号时会检查它：

```c
// kernel/module/main.c:387-394
	sym_flags = *(syms->flagstab + (sym - syms->start));
	if (!fsa->gplok && (sym_flags & KSYM_FLAG_GPL_ONLY))
		return false;

	fsa->owner = owner;
	fsa->crc = symversion(syms->crcs, sym - syms->start);
	fsa->sym = sym;
	fsa->license = (sym_flags & KSYM_FLAG_GPL_ONLY) ? GPL_ONLY : NOT_GPL_ONLY;
```

`gplok` 来自模块的 license 是否 GPL 兼容。`include/linux/license.h:license_is_gpl_compatible`：

```c
// include/linux/license.h:5-13
static inline int license_is_gpl_compatible(const char *license)
{
	return (strcmp(license, "GPL") == 0
		|| strcmp(license, "GPL v2") == 0
		|| strcmp(license, "GPL and additional rights") == 0
		|| strcmp(license, "Dual BSD/GPL") == 0
		|| strcmp(license, "Dual MIT/GPL") == 0
		|| strcmp(license, "Dual MPL/GPL") == 0);
}
```

只有这六种写法算 GPL 兼容。别的（比如 `"Proprietary"`）会被
`module_license_taint_check`（`kernel/module/main.c:module_license_taint_check`）打上
`TAINT_PROPRIETARY_MODULE` 污点，并且**不能使用 GPL-only 的导出符号**。

而 GPL-only 的符号，只能被 GPL 兼容的模块引用。这不是形式主义：
GPL-only 符号通常意味着「这个函数用到了 GPL 保护的数据结构或者内部约定」，
让专有模块用它们，等于绕过授权。

`resolve_symbol` 里有个细节：

```c
// kernel/module/main.c:1294-1295
	if (fsa.license == GPL_ONLY)
		mod->using_gplonly_symbols = true;
```

用了 GPL-only 符号的模块，会被记一笔到 `struct module` 的
`using_gplonly_symbols` 字段（`include/linux/module.h:module`）。
这个标记会让模块在 `/sys/module/<name>/` 下多暴露一些信息，
让用户和发行版知道「这个模块跟内核核心贴得很近」。

### D1.6.3 依赖关系：从符号到引用

模块 A 用到了模块 B 导出的符号，加载 A 时内核会：

1. 在 `resolve_symbol`（`kernel/module/main.c:resolve_symbol`）里找到符号，
   同时知道它属于 B
2. `ref_module(mod, fsa.owner)`（`kernel/module/main.c:ref_module`）给 B 加引用
3. `add_module_usage`（`kernel/module/main.c:add_module_usage`）把「A 依赖 B」记进双向链表：

```c
// kernel/module/main.c:700-714
static int add_module_usage(struct module *a, struct module *b)
{
	struct module_use *use;

	pr_debug("Allocating new usage for %s.\n", a->name);
	use = kmalloc_obj(*use, GFP_ATOMIC);
	if (!use)
		return -ENOMEM;

	use->source = a;
	use->target = b;
	list_add(&use->source_list, &b->source_list);
	list_add(&use->target_list, &a->target_list);
	return 0;
}
```

`b->source_list` 是「谁依赖我」，`a->target_list` 是「我依赖谁」。
这个双向结构让两个方向的问题都能快速回答：
「B 能不能卸？」（看 `source_list` 空不空）、
「A 要不要一起卸？」（看 `target_list`）。

对应到 `struct module`（`include/linux/module.h:module`）：

```c
// include/linux/module.h:559-569
#ifdef CONFIG_MODULE_UNLOAD
	/* What modules depend on me? */
	struct list_head source_list;
	/* What modules do I depend on? */
	struct list_head target_list;

	/* Destruction function. */
	void (*exit)(void);

	atomic_t refcnt;
#endif
```

`/sys/module/<name>/holders/` 目录下就是 `source_list` 的 sysfs 投影 ——
每个依赖它的模块一个软链。

### D1.6.4 modinfo：`MODULE_LICENSE` 这些宏怎么变成 `modinfo` 输出

这些宏的定义在 `include/linux/module.h`：

| 宏 | 位置 | 展开成 |
| --- | --- | --- |
| `MODULE_LICENSE(_license)` | `include/linux/module.h:MODULE_LICENSE` | `MODULE_FILE MODULE_INFO(license, _license)` |
| `MODULE_AUTHOR(_author)` | `include/linux/module.h:MODULE_AUTHOR` | `MODULE_INFO(author, _author)` |
| `MODULE_DESCRIPTION(_description)` | `include/linux/module.h:MODULE_DESCRIPTION` | `MODULE_INFO(description, _description)` |
| `MODULE_VERSION(_version)` | `include/linux/module.h:MODULE_VERSION` | `MODULE_INFO(version, _version)` |

`MODULE_INFO` 展开后（`include/linux/moduleparam.h:MODULE_INFO`）：

```c
// include/linux/moduleparam.h:33-39
#define MODULE_INFO(tag, info)					  \
	static_assert(						  \
		sizeof(info) - 1 == __builtin_strlen(info),	  \
		"MODULE_INFO(" #tag ", ...) contains embedded NUL byte"); \
	static const char __UNIQUE_ID(modinfo)[]			  \
		__used __section(".modinfo") __aligned(1)		  \
		= __MODULE_INFO_PREFIX __stringify(tag) "=" info
```

每个宏在 `.modinfo` 段里放一个字符串，格式是 `tag=value`。
所以 `MODULE_LICENSE("GPL")` 最终在 `.modinfo` 里就是一行 `license=GPL`。

用户态的 `modinfo` 命令就是直接读这个段 —— 它不加载模块，只解析 ELF。
`insmod` 的时候，内核用 `get_modinfo`（`kernel/module/main.c:get_modinfo`）
从 `.modinfo` 里按 tag 取值：

```c
// kernel/module/main.c:1176-1179
static char *get_modinfo(const struct load_info *info, const char *tag)
{
	return get_next_modinfo(info, tag, NULL);
}
```

`get_next_modinfo`（`kernel/module/main.c:get_next_modinfo`）就是在那段文本里找
`tag=` 开头的行。

顺便说，`MODULE_LICENSE` 的第三个用途是**兼容性检查**：`check_modinfo` 拿模块的
license 跟 `license_is_gpl_compatible` 对照，不兼容就打污点
（`kernel/module/main.c:module_license_taint_check`）。

所以 `MODULE_LICENSE("GPL")` 不只是「声明」，
它是**功能性的**：不写或者写错，模块就用不了 GPL-only 的符号，
还会让整个内核被标记为 tainted。

## D1.7 模块参数：把旋钮交给用户

### D1.7.1 宏怎么展开

`module_param` 的定义在 `include/linux/moduleparam.h:module_param`：

```c
// include/linux/moduleparam.h:139-140
#define module_param(name, type, perm)				\
	module_param_named(name, name, type, perm)
```

最终落到 `module_param_named`（`include/linux/moduleparam.h:module_param_named`）：

```c
// include/linux/moduleparam.h:162-165
#define module_param_named(name, value, type, perm)			   \
	param_check_##type(name, &(value));				   \
	module_param_cb(name, &param_ops_##type, &value, perm);		   \
	__MODULE_PARM_TYPE(name, #type)
```

三件事：

1. `param_check_##type` —— 一个**编译期**的类型检查。
   比如 `param_check_int` 会检查你传进来的变量是不是 `int`。
   这是模板元编程在 C 里的典型用法：靠宏拼接出带类型检查的函数。
2. `module_param_cb` —— 生成一组 `get` / `set` 回调，绑定到这个变量上。
3. `__MODULE_PARM_TYPE` —— 往 `.modinfo` 里写一条 `parmtype=name:type`，
   供 `modinfo` 显示参数类型。

`module_param_cb` 最终走到 `include/linux/moduleparam.h:__module_param_call` 这个「根本宏」：

```c
// include/linux/moduleparam.h:299-306
#define __module_param_call(prefix, name, ops, arg, perm, level, flags)	\
	static_assert(sizeof(""prefix) - 1 <= __MODULE_NAME_LEN);	\
	static const char __param_str_##name[] = prefix #name;		\
	static struct kernel_param __moduleparam_const __param_##name	\
	__used __section("__param")					\
	__aligned(__alignof__(struct kernel_param))			\
	= { __param_str_##name, THIS_MODULE, ops,			\
	    VERIFY_OCTAL_PERMISSIONS(perm), level, flags, { arg } }
```

一个 `struct kernel_param`（`include/linux/moduleparam.h:kernel_param`）被放进 `__param` 段：

```c
// include/linux/moduleparam.h:82-94
struct kernel_param {
	const char *name;
	struct module *mod;
	const struct kernel_param_ops *ops;
	const u16 perm;
	s8 level;
	u8 flags;
	union {
		void *arg;
		const struct kparam_string *str;
		const struct kparam_array *arr;
	};
};
```

`perm` 是八进制权限位，跟文件权限一个意思：`0644` 表示属主可读写、其他人只读。
`VERIFY_OCTAL_PERMISSIONS` 会在你写错（比如写成十进制 644）时给出警告。

### D1.7.2 从命令行到变量

`insmod foo.ko size=32` 里的 `size=32`，一路是这样传下来的：

```
insmod foo.ko size=32
  → finit_module(fd, "size=32", 0)         kernel/module/main.c:3835
    → load_module(info, uargs, flags)      kernel/module/main.c:3452
      → parse_args(...)                    kernel/module/main.c:3579
        → parse_one(...)                   kernel/params.c:117
          → params[i].ops->set(val, ...)   kernel/params.c:143
```

`load_module` 里的调用在 `kernel/module/main.c:load_module`：

```c
// kernel/module/main.c:3579-3581
	after_dashes = parse_args(mod->name, args, mod->kp, mod->num_kp,
				  -32768, 32767, mod,
				  unknown_module_param_cb);
```

`parse_args`（`kernel/params.c:parse_args`）负责把 `"size=32 size2=64"` 这种字符串
切成一个个 `名=值` 对，交给 `parse_one`（`kernel/params.c:parse_one`）。
`parse_one` 在模块的参数表里线性查找，找到后调它的 `set` 回调：

```c
// kernel/params.c:130-149
		for (i = 0; i < num_params; i++) {
			if (parameq(param, params[i].name)) {
				if (params[i].level < min_level
				    || params[i].level > max_level)
					return 0;
				/* No one handled NULL, so do it here. */
				if (!val &&
				    !(params[i].ops->flags & KERNEL_PARAM_OPS_FL_NOARG))
					return -EINVAL;
				pr_debug("handling %s with value '%s'\n", param,
					val ? val : "no-arg");
				kernel_param_lock(params[i].mod);
				if (param_check_unsafe(&params[i]))
					err = params[i].ops->set(val, &params[i]);
				else
					err = -EPERM;
				kernel_param_unlock(params[i].mod);
				return err;
			}
		}
```

注意 `kernel_param_lock` —— 参数的读写要加锁。因为参数随时可能通过
sysfs 被改，而同时 init 函数正在读它。加锁的粒度是**每个模块一把锁**
（`struct module` 里的 `param_lock`，`include/linux/module.h:module`）。

`param_check_unsafe`（`kernel/params.c:param_check_unsafe`）在这里出现，作用是：如果参数被标了
`KERNEL_PARAM_FL_UNSAFE`（比如硬件参数），运行时修改它会给内核打上
`TAINT_USER` 污点。这是内核对「允许用户改硬件相关设置」的风险控制。

### D1.7.3 sysfs 路径：`/sys/module/<name>/parameters/`

参数创建 sysfs 文件的代码在 `kernel/params.c:add_sysfs_param` 的 `add_sysfs_param`：

```c
// kernel/params.c:634-643
	BUG_ON(!kp->perm);

	if (!mk->mp) {
		/* First allocation. */
		mk->mp = kzalloc_obj(*mk->mp);
		if (!mk->mp)
			return -ENOMEM;
		mk->mp->grp.name = "parameters";
		/* NULL-terminated attribute array. */
		mk->mp->grp.attrs = kzalloc_obj(mk->mp->grp.attrs[0]);
```

组名叫 `"parameters"`，挂在模块的 kobject 下面。模块的 kobject 在
`/sys/module/` 下，所以完整路径就是 `/sys/module/<name>/parameters/<param>`。

真正把文件建出来的是 `module_param_sysfs_setup`（`kernel/params.c:module_param_sysfs_setup`）：

```c
// kernel/params.c:702-724
int module_param_sysfs_setup(struct module *mod,
			     const struct kernel_param *kparam,
			     unsigned int num_params)
{
	int i, err;
	bool params = false;

	for (i = 0; i < num_params; i++) {
		if (kparam[i].perm == 0)
			continue;
		err = add_sysfs_param(&mod->mkobj, &kparam[i], kparam[i].name);
		if (err) {
			free_module_param_attrs(&mod->mkobj);
			return err;
		}
		params = true;
	}

	if (!params)
		return 0;

	/* Create the param group. */
	err = sysfs_create_group(&mod->mkobj.kobj, &mod->mkobj.mp->grp);
```

`perm == 0` 的参数被跳过 —— 那是「存在但不对外暴露」的参数，
只服务于内核内部（比如内核自身的 `async_probe`，`kernel/module/main.c:async_probe`）。

`module_param_sysfs_setup` 是从 `mod_sysfs_setup`（`kernel/module/sysfs.c:mod_sysfs_setup`）
调的：

```c
// kernel/module/sysfs.c:371-385
	err = mod_sysfs_init(mod);
	if (err)
		goto out;

	mod->holders_dir = kobject_create_and_add("holders", &mod->mkobj.kobj);
	if (!mod->holders_dir) {
		err = -ENOMEM;
		goto out_unreg;
	}

	err = module_param_sysfs_setup(mod, kparam, num_params);
	if (err)
		goto out_unreg_holders;

	err = module_add_modinfo_attrs(mod);
```

`/sys/module/` 这个目录本身由 `kset_create_and_add("module", ...)` 创建
（`kernel/params.c:param_sysfs_init`）。`holders` 目录和 `parameters` 目录是兄弟。

读写的实现：

```c
// kernel/params.c:563-576
static ssize_t param_attr_show(const struct module_attribute *mattr,
			       struct module_kobject *mk, char *buf)
{
	int count;
	const struct param_attribute *attribute = to_param_attr(mattr);

	if (!attribute->param->ops->get)
		return -EPERM;

	kernel_param_lock(mk->mod);
	count = attribute->param->ops->get(buf, attribute->param);
	kernel_param_unlock(mk->mod);
	return count;
}
```

写路径 `param_attr_store`（`kernel/params.c:param_attr_store`）多一道检查：
如果参数是 `unsafe` 的（硬件参数），sysfs 写入会被拒绝（返回 `-EPERM`），
只有 `insmod` 时通过命令行传才允许。

于是有了两条不同的入口：

| 入口 | 路径 | 允许改 unsafe 参数？ |
| --- | --- | --- |
| 命令行 | `insmod foo.ko hwparam=1` | 允许（但打污点） |
| sysfs | `echo 1 > /sys/module/foo/parameters/hwparam` | 拒绝（`-EPERM`） |

### D1.7.4 `module_param_string` 和 `MODULE_PARM_DESC`

字符串参数要单独一套，因为它不是「一个指针指向一块内存」，
而是「一块固定大小的缓冲区 + 长度」：

```c
// include/linux/moduleparam.h:385-391
#define module_param_string(name, string, len, perm)			\
	static const struct kparam_string __param_string_##name		\
		= { len, string };					\
	__module_param_call(MODULE_PARAM_PREFIX, name,			\
			    &param_ops_string,				\
			    .str = &__param_string_##name, perm, -1, 0);\
	__MODULE_PARM_TYPE(name, "string")
```

注释里说得很清楚：「This actually copies the string when it's set (unlike type charp)」。
`charp` 类型传的是指针，用户态给的值会**指到用户进程的空间**，
驱动要用 `copy_from_user` 自己拷。

`module_param_string` 则是内核在 `set` 时
直接把字符串拷进你给的缓冲区，缓冲区大小你自己定。

参数说明用 `MODULE_PARM_DESC`（`include/linux/moduleparam.h:MODULE_PARM_DESC`）：

```c
// include/linux/moduleparam.h:44-47
/* One for each parameter, describing how to use it.  Some files do
   multiple of these per line, so can't just use MODULE_INFO. */
#define MODULE_PARM_DESC(_parm, desc) \
	MODULE_INFO(parm, #_parm ":" desc)
```

它往 `.modinfo` 写 `parm=size:缓冲区大小`，`modinfo foo.ko` 就能显示出来。

## D1.8 卸载：为什么 `rmmod` 说不

### D1.8.1 引用计数

`try_module_get` 和 `module_put` 在 `kernel/module/main.c:try_module_get`：

```c
// kernel/module/main.c:938-973
void __module_get(struct module *module)
{
	if (module) {
		atomic_inc(&module->refcnt);
		trace_module_get(module, _RET_IP_);
	}
}
EXPORT_SYMBOL(__module_get);

bool try_module_get(struct module *module)
{
	bool ret = true;

	if (module) {
		/* Note: here, we can fail to get a reference */
		if (likely(module_is_live(module) &&
			   atomic_inc_not_zero(&module->refcnt) != 0))
			trace_module_get(module, _RET_IP_);
		else
			ret = false;
	}
	return ret;
}
EXPORT_SYMBOL(try_module_get);

void module_put(struct module *module)
{
	int ret;

	if (module) {
		ret = atomic_dec_if_positive(&module->refcnt);
		WARN_ON(ret < 0);	/* Failed to put refcount */
		trace_module_put(module, _RET_IP_);
	}
}
EXPORT_SYMBOL(module_put);
```

三个函数对应三种语义：

- `__module_get` —— **无条件**加引用。调用者必须保证模块不可能正在被卸载。
- `try_module_get` —— 检查 `module_is_live` 并且计数非零才加。
  **返回 false 表示模块正在消失**，调用者必须处理这个失败。
- `module_put` —— 减引用。`atomic_dec_if_positive` 保证不会减到负数。

最典型的使用者是文件操作的 `owner` 字段。`include/linux/fs.h:set`：

```c
// include/linux/fs.h:2360-2363
#define fops_get(fops) ({						\
	const struct file_operations *_fops = (fops);			\
	(((_fops) && try_module_get((_fops)->owner) ? (_fops) : NULL));	\
})
```

`struct file_operations` 的第一个字段是 `owner`（`include/linux/fs.h:file_operations`）。
每次 `open()` 字符设备，`chrdev_open`（`fs/char_dev.c:chrdev_open`）都会
`fops_get(p->ops)` 拿一次引用，`release` 时 `fops_put` 放掉。

这就是为什么「有人打开了你的设备节点」会导致模块卸不掉。

### D1.8.2 `delete_module` 的三道关卡

```c
// kernel/module/main.c:816-856
SYSCALL_DEFINE2(delete_module, const char __user *, name_user,
		unsigned int, flags)
{
	struct module *mod;
	char name[MODULE_NAME_LEN];
	char buf[MODULE_FLAGS_BUF_SIZE];
	int ret, len, forced = 0;

	if (!capable(CAP_SYS_MODULE) || modules_disabled)
		return -EPERM;

	len = strncpy_from_user(name, name_user, MODULE_NAME_LEN);
	if (len == 0 || len == MODULE_NAME_LEN)
		return -ENOENT;
	if (len < 0)
		return len;

	audit_log_kern_module(name);

	if (mutex_lock_interruptible(&module_mutex) != 0)
		return -EINTR;

	mod = find_module(name);
	if (!mod) {
		ret = -ENOENT;
		goto out;
	}

	if (!list_empty(&mod->source_list)) {
		/* Other modules depend on us: get rid of them first. */
		ret = -EWOULDBLOCK;
		goto out;
	}

	/* Doing init or already dying? */
	if (mod->state != MODULE_STATE_LIVE) {
		/* FIXME: if (force), slam module count damn the torpedoes */
		pr_debug("%s already dying\n", mod->name);
		ret = -EBUSY;
		goto out;
	}
```

三道关卡：

| 关卡 | 检查 | 失败 errno | 用户看到的现象 |
| --- | --- | --- | --- |
| 1 | `source_list` 非空（别人依赖它） | `-EWOULDBLOCK` | 先卸依赖它的模块 |
| 2 | `state != LIVE`（正在加载或正在卸载） | `-EBUSY` | 等一下再来 |
| 3 | `init && !exit`（只进不出） | `-EBUSY` | 补上 `module_exit` |

`rmmod` 报的那句「Module nvidia is in use」就是用户态工具把
「内核说这个模块还在被人用」这件事翻译成人话。注意内核返回的是**两个不同的 errno**：
`source_list` 非空返回 `-EWOULDBLOCK`，状态不对返回 `-EBUSY`。
`rmmod` 只能拿到 errno，无法区分得更细，所以两种情况给用户看的是同一句话。

### D1.8.3 `try_stop_module`：真正的引用计数判断

过了上面三道关卡之后，还有最后一道 —— 引用计数：

```c
// kernel/module/main.c:784-797
static int try_stop_module(struct module *mod, int flags, int *forced)
{
	/* If it's not unused, quit unless we're forcing. */
	if (try_release_module_ref(mod) != 0) {
		*forced = try_force_unload(flags);
		if (!(*forced))
			return -EWOULDBLOCK;
	}

	/* Mark it as dying. */
	mod->state = MODULE_STATE_GOING;

	return 0;
}
```

`try_release_module_ref`（`kernel/module/main.c:try_release_module_ref`）尝试把引用计数减掉
那个 `MODULE_REF_BASE`：

```c
// kernel/module/main.c:769-782
/* Try to release refcount of module, 0 means success. */
static int try_release_module_ref(struct module *mod)
{
	int ret;

	/* Try to decrement refcnt which we set at loading */
	ret = atomic_sub_return(MODULE_REF_BASE, &mod->refcnt);
	BUG_ON(ret < 0);
	if (ret)
		/* Someone can put this right now, recover with checking */
		ret = atomic_add_unless(&mod->refcnt, MODULE_REF_BASE, 0);

	return ret;
}
```

减完之后如果**还剩**引用，说明有人（打开的文件、正在跑的异步任务）
还抓着这个模块，卸载必须放弃。

`atomic_add_unless` 这个原子操作很讲究：它检查「当前值是不是我期望的那个」，
是的话才加回去。整个「减 → 检查 → 必要时加回」是一个**原子的状态转换**，
不会出现「检查的时候是 0，加回去的时候变成 1 了」的竞态。

`try_force_unload`（`kernel/module/main.c:try_force_unload`）是 `rmmod -f` 的后门：

```c
// kernel/module/main.c:755-761
static inline int try_force_unload(unsigned int flags)
{
	int ret = (flags & O_TRUNC);
	if (ret)
		add_taint(TAINT_FORCED_RMMOD, LOCKDEP_NOW_UNRELIABLE);
	return ret;
}
```

强行卸载会打上 `TAINT_FORCED_RMMOD` 污点，并被记录下来。
`CONFIG_MODULE_FORCE_UNLOAD` 没打开时，`try_force_unload` 直接返回 0（`kernel/module/main.c:try_force_unload`），
强制卸载根本不存在。

### D1.8.4 为什么 workqueue / RCU / timer 必须在卸载前排干

模块的代码段是从内核里 `alloc` 出来的普通内存。卸载 = 释放这块内存。
如果还有 CPU 正在执行模块里的代码，释放之后那段内存可能被别的分配拿走，
CPU 一取指令就跳到随机地址 —— 直接是内核崩溃（而且是那种 `dmesg` 里什么都看不出来的崩溃）。

内核用三种机制来防这件事：

**RCU。** `free_module` 里在把模块从链表摘掉之后要 `synchronize_rcu()`
（`kernel/module/main.c:free_module`）：

```c
// kernel/module/main.c:1457-1465
		/* Now we can delete it from the lists */
		mutex_lock(&module_mutex);
		/* Unlink carefully: kallsyms could be walking list. */
		list_del_rcu(&mod->list);
		mod_tree_remove(mod);
		/* Remove this module from bug list, this uses list_del_rcu */
		module_bug_cleanup(mod);
		/* Wait for RCU synchronizing before releasing mod->list and buglist. */
		synchronize_rcu();
```

`synchronize_rcu()` 保证所有正在读这个模块的 CPU 都走完了读侧临界区。
这是内核里最经典的「延迟回收」：不阻塞，而是等一个 grace period。

**kobject 的引用计数。** sysfs 目录的销毁要等最后一个引用者放手。
`kernel/module/sysfs.c:module`：

```c
// kernel/module/sysfs.c:323-330
static void mod_kobject_put(struct module *mod)
{
	DECLARE_COMPLETION_ONSTACK(c);

	mod->mkobj.kobj_completion = &c;
	kobject_put(&mod->mkobj.kobj);
	wait_for_completion(&c);
}
```

`kobject_put` 之后模块的 kobject 可能还没真的释放（有人在 sysfs 上做慢操作）。
`wait_for_completion(&c)` 等到 `module_kobj_release`（`kernel/params.c:module_kobj_release`）
里的 `complete(mk->kobj_completion)` 被调用。

**workqueue 和 timer。** 这两个是驱动自己必须处理的。
内核**不会**替你把驱动创建的工作项排干 —— 因为内核不知道你注册了什么。
所以 `module_exit` 里的标准写法是：

```c
static void __exit mydev_exit(void)
{
	cancel_delayed_work_sync(&mydev->work);
	del_timer_sync(&mydev->timer);
	...
}
```

用 `_sync` 版本的 API：它们会**等**到正在跑的工作项结束。
用非 `_sync` 版本（比如 `cancel_delayed_work`）就可能留下一个正在跑的工作项，
它的代码段随后被释放。

这是驱动开发里最常见的崩溃原因之一，而且极难复现 ——
「卸载模块时偶发 oops」十有八九是这里。

## D1.9 字符设备：`/dev/xxx` 是怎么长出来的

### D1.9.1 `dev_t` 与主次设备号

字符设备的身份是一个 `dev_t`，一个整数，编码了主设备号和次设备号。
编码方式在 `include/linux/kdev_t.h:MAJOR`：

```c
// include/linux/kdev_t.h:10-12
#define MAJOR(dev)	((unsigned int) ((dev) >> MINORBITS))
#define MINOR(dev)	((unsigned int) ((dev) & MINORMASK))
#define MKDEV(ma, mi)	(((dev_t)(ma) << MINORBITS) | (mi))
```

`MINORBITS` 是 20（`include/linux/kdev_t.h:MINORBITS`），所以次设备号占低 20 位，
主设备号占高位。这是纯位运算，`MAJOR` / `MINOR` / `MKDEV` 全是宏。

在硬件层面，主次设备号的概念对应的是「设备控制器号 + 控制器上的通道号」。
ISA 时代的显卡就是典型：主设备号对应「VGA 控制器」，次设备号对应
「控制器上的第几块板子」。这种编码方式一直保留到了今天，
哪怕 PCI 设备的物理拓扑已经完全不一样了 —— 这是一层历史包袱。

`include/linux/fs.h` 里的 `imajor` / `iminor`（`include/linux/fs.h:imajor`）
是从 `struct inode` 取出主次号：

```c
// include/linux/fs.h:1177-1185
static inline unsigned iminor(const struct inode *inode)
{
	return MINOR(inode->i_rdev);
}

static inline unsigned imajor(const struct inode *inode)
{
	return MAJOR(inode->i_rdev);
}
```

`i_rdev` 是「设备号」，区别于 `i_dev`（「所在文件系统的设备号」）。

### D1.9.2 `register_chrdev_region` vs `alloc_chrdev_region`

这两个函数经常被搞混，但它们的差别是根本性的：

**`register_chrdev_region` —— 静态注册已知的号段。**
`fs/char_dev.c:register_chrdev_region`：

```c
// fs/char_dev.c:197-220
int register_chrdev_region(dev_t from, unsigned count, const char *name)
{
	struct char_device_struct *cd;
	dev_t to = from + count;
	dev_t n, next;

	for (n = from; n < to; n = next) {
		next = MKDEV(MAJOR(n)+1, 0);
		if (next > to)
			next = to;
		cd = __register_chrdev_region(MAJOR(n), MINOR(n),
			       next - n, name);
		if (IS_ERR(cd))
			goto fail;
	}
	return 0;
fail:
	to = n;
	for (n = from; n < to; n = next) {
		next = MKDEV(MAJOR(n)+1, 0);
		kfree(__unregister_chrdev_region(MAJOR(n), MINOR(n), next - n));
	}
	return PTR_ERR(cd);
}
```

号是你指定的。经典场景是 `/dev/mem`、`/dev/kmem` 这些**历史号段**
—— 它们从 2.6 内核之前就存在，设备号的分配是写死在 ABI 里的，
换号就意味着老的用户态程序全废。

**`alloc_chrdev_region` —— 动态分配。** `fs/char_dev.c:alloc_chrdev_region`：

```c
// fs/char_dev.c:233-242
int alloc_chrdev_region(dev_t *dev, unsigned baseminor, unsigned count,
			const char *name)
{
	struct char_device_struct *cd;
	cd = __register_chrdev_region(0, baseminor, count, name);
	if (IS_ERR(cd))
		return PTR_ERR(cd);
	*dev = MKDEV(cd->major, cd->baseminor);
	return 0;
}
```

注意它传给 `__register_chrdev_region` 的 major 是 **0**，意思是「你帮我挑一个」。
挑中的号通过 `*dev` 返回给调用者。

这个「0 表示动态分配」的约定在 `__register_chrdev_region` 里落地
（`fs/char_dev.c:__register_chrdev_region`）：

```c
// fs/char_dev.c:124-130
	if (major == 0) {
		ret = find_dynamic_major();
		if (ret < 0) {
			pr_err("CHRDEV \"%s\" dynamic allocation region is full\n",
			       name);
			return ERR_PTR(ret);
		}
```

`find_dynamic_major`（`fs/char_dev.c:find_dynamic_major`）从预留的动态号段里找一个没被占用的。
动态号段有两段，边界在 `include/linux/fs.h:CHRDEV_MAJOR_DYN_END`：

```c
// include/linux/fs.h:2630-2631
/* Marks the bottom of the first segment of free char majors */
#define CHRDEV_MAJOR_DYN_END 234
```

第一段是 0-233，第二段是 234-511。两段的存在是历史原因：
早期 `alloc_chrdev_region` 只能分配 0-233，后来 Linux 2.6 之后要支持
超过 256 个主设备号（动态主设备号本身就要 12 位），于是加了一段。
中间的 234 之所以空出来，是因为要给静态注册的号段留位置。

**该用哪个？** 新写的驱动几乎总是用 `alloc_chrdev_region` ——
让内核分配号段，你只管用返回值。`register_chrdev_region` 只在两种情况下用：
1. 你的设备号是**历史 ABI 的一部分**，不能改（`/dev/mem` 那种）；
2. 你需要**固定**号段，比如多个驱动之间要约定一个号段。

### D1.9.3 `cdev_init` / `cdev_add` / `cdev_del`：三个不同的函数

这三个是初学者最容易搞混的 trio。分工是：

| 函数 | 干什么 | 位置 |
| --- | --- | --- |
| `cdev_init` | 初始化 `struct cdev` 结构体本身（清零、挂 fops、初始化 kobject） | `fs/char_dev.c:cdev_init` |
| `cdev_add` | 把这个 `cdev` **注册到系统**（挂进设备号映射表） | `fs/char_dev.c:cdev_add` |
| `cdev_del` | 从系统**注销** | `fs/char_dev.c:cdev_del` |

`cdev_init` 的实现非常短：

```c
// fs/char_dev.c:657-663
void cdev_init(struct cdev *cdev, const struct file_operations *fops)
{
	memset(cdev, 0, sizeof *cdev);
	INIT_LIST_HEAD(&cdev->list);
	kobject_init(&cdev->kobj, &ktype_cdev_default);
	cdev->ops = fops;
}
```

它**只是填结构体**，不碰任何全局状态。所以它可以失败吗？不能，它返回 `void`。
如果你在这一步之前忘了初始化，`cdev->ops` 是野指针，
后面 `open()` 一进来就跳飞。

`cdev_add` 才是真正「让内核知道有这个设备」：

```c
// fs/char_dev.c:478-497
int cdev_add(struct cdev *p, dev_t dev, unsigned count)
{
	int error;

	p->dev = dev;
	p->count = count;

	if (WARN_ON(dev == WHITEOUT_DEV)) {
		error = -EBUSY;
		goto err;
	}

	error = kobj_map(cdev_map, dev, count, NULL,
			 exact_match, exact_lock, p);
	if (error)
		goto err;

	kobject_get(p->kobj.parent);

	return 0;
```

`kobj_map` 把这个 `cdev` 挂进 `cdev_map` —— 一张按主设备号分桶（`MAJOR(dev) % 255`）、
桶内按号段长度升序排的表（`drivers/base/map.c:kobj_map`、`36-63`）。
挂进去之后，用户态 `open("/dev/mydev")` 才找得到对应的 `file_operations`。

**漏掉 `cdev_add` 的后果**：`/proc/devices` 里能看到你的名字（因为
`alloc_chrdev_region` 登记了号段），但 `open("/dev/mydev")` 会返回
`-ENXIO` —— 节点在，但没人应答。这是最常见的「驱动加载了但设备打不开」。

同一 major 换 minor，open 拿到的 fops 变不变？[设备号到 fops](/labs/linux-kernel/#chrdev)把三种登记情况放在一起。

`cdev_del` 是注销：

```c
// fs/char_dev.c:600-604
void cdev_del(struct cdev *p)
{
	cdev_unmap(p->dev, p->count);
	kobject_put(&p->kobj);
}
```

注意 `cdev_del` 的注释（`fs/char_dev.c:cdev_del`）：

> NOTE: This guarantees that cdev device will no longer be able to be opened, however any cdevs already open will remain and their fops will still be callable even after cdev_del returns.

也就是说，`cdev_del` 之后**新开的**文件打不开了，但**已经打开的**还能继续用。
这正是模块卸载顺序要求的：必须先 `cdev_del`（挡住新的 open），
再等已有的文件全部关闭（`owner` 的引用计数归零），最后才能卸载模块。

`struct cdev` 的定义在 `include/linux/cdev.h:cdev`：

```c
// include/linux/cdev.h:14-21
struct cdev {
	struct kobject kobj;
	struct module *owner;
	const struct file_operations *ops;
	struct list_head list;
	dev_t dev;
	unsigned int count;
} __randomize_layout;
```

### D1.9.4 `struct file_operations`：驱动暴露给用户态的接口

`include/linux/fs.h:file_operations`：

```c
// include/linux/fs.h:1923-1940
struct file_operations {
	struct module *owner;
	fop_flags_t fop_flags;
	loff_t (*llseek) (struct file *, loff_t, int);
	ssize_t (*read) (struct file *, char __user *, size_t, loff_t *);
	ssize_t (*write) (struct file *, const char __user *, size_t, loff_t *);
	ssize_t (*read_iter) (struct kiocb *, struct iov_iter *);
	ssize_t (*write_iter) (struct kiocb *, struct iov_iter *);
	int (*iopoll)(struct kiocb *kiocb, struct io_comp_batch *,
			unsigned int flags);
	int (*iterate_shared) (struct file *, struct dir_context *);
	__poll_t (*poll) (struct file *, struct poll_table_struct *);
	long (*unlocked_ioctl) (struct file *, unsigned int, unsigned long);
	long (*compat_ioctl) (struct file *, unsigned int, unsigned long);
	int (*mmap) (struct file *, struct vm_area_struct *);
	int (*open) (struct inode *, struct file *);
	int (*flush) (struct file *, fl_owner_t id);
	int (*release) (struct inode *, struct file *);
```

关键的几个回调：

| 回调 | 什么时候被调 | 用户态对应 |
| --- | --- | --- |
| `open` | 每次 `open()` | `open(2)` |
| `read` | 每次 `read()` | `read(2)` |
| `write` | 每次 `write()` | `write(2)` |
| `unlocked_ioctl` | `ioctl()` | `ioctl(2)` |
| `mmap` | `mmap()` | 把设备内存映射到用户空间 |
| `release` | `close()` | `close(2)` |

**`owner` 字段是模块生命周期的关键。** 它指向拥有这些 fops 的模块。
每次 `open()`，`chrdev_open`（`fs/char_dev.c:chrdev_open`）都会：

```c
// fs/char_dev.c:406-416
	ret = -ENXIO;
	fops = fops_get(p->ops);
	if (!fops)
		goto out_cdev_put;

	replace_fops(filp, fops);
	if (filp->f_op->open) {
		ret = filp->f_op->open(inode, filp);
		if (ret)
			goto out_cdev_put;
	}
```

`fops_get`（`include/linux/fs.h:fops_get`）里就是 `try_module_get((_fops)->owner)`。
所以 `owner` 填 `THIS_MODULE`，模块就不会在有文件打开时被卸掉。
**忘了填 `owner`**，模块就可能在 `open()` 之后被卸载，
那个文件描述符再一读就跳到已释放的内存上。

`read` / `write` 回调的参数里有 `char __user *` —— 说明这些缓冲区在**用户空间**。
驱动必须用 `copy_to_user` / `copy_from_user` 来搬数据，
不能直接解引用。这是内核和用户空间的边界，也是内存安全的关键。

`mmap` 回调则是把**设备的物理内存**直接映射到用户进程。
在硬件层面，`mmap` 是把设备的一段物理地址区间挂进进程的页表，
用户态的指针访问会直接变成对设备的内存访问 —— 这就是为什么
GPU、网卡这类设备的性能瓶颈常常在「DMA 缓冲区映射」上。

### D1.9.5 devtmpfs：节点是怎么自动出现的

字符设备有了号段，`/dev/mydev` 这个**文件**还得有人建。
传统做法是 udev 收到 uevent 后，根据 `/etc/udev/rules.d/` 里的规则
调 `mknod`。但内核其实自带了一个更简单的机制：**devtmpfs**。

`drivers/base/devtmpfs.c:devtmpfs_create_node`：

```c
// drivers/base/devtmpfs.c:179-204
int devtmpfs_create_node(struct device *dev)
{
	const char *tmp = NULL;
	struct req req;

	if (!thread)
		return 0;

	req.mode = 0;
	req.uid = GLOBAL_ROOT_UID;
	req.gid = GLOBAL_ROOT_GID;
	req.name = device_get_devnode(dev, &req.mode, &req.uid, &req.gid, &tmp);
	if (!req.name)
		return -ENOMEM;

	if (req.mode == 0)
		req.mode = 0600;
	if (is_blockdev(dev))
		req.mode |= S_IFBLK;
	else
		req.mode |= S_IFCHR;

	req.dev = dev;

	return devtmpfs_submit_req(&req, tmp);
}
```

它被 `device_add` 调用（`drivers/base/core.c:device_add`）：

```c
// drivers/base/core.c:3728-3738
	if (MAJOR(dev->devt)) {
		error = device_create_file(dev, &dev_attr_dev);
		if (error)
			goto DevAttrError;

		error = device_create_sys_dev_entry(dev);
		if (error)
			goto SysEntryError;

		devtmpfs_create_node(dev);
	}
```

注意条件 `if (MAJOR(dev->devt))` —— **主设备号非零**才建节点。
这意味着：**光 `alloc_chrdev_region` 是不够的**，
你还得有一个 `struct device`（通常通过 `class_create` + `device_create`）
挂到内核的设备模型里，节点才会自动出现。

这条链路是：

```
class_create("mydev")
  → device_create(class, NULL, mydev_dev, NULL, "mydev")
    → device_add()
      → devtmpfs_create_node(dev)
        → devtmpfs_submit_req()  把请求丢给 devtmpfsd 线程
          → devtmpfsd()  在 devtmpfs 文件系统里建节点
```

`devtmpfs_submit_req`（`drivers/base/devtmpfs.c:devtmpfs_submit_req`）把请求挂到链表上，
`wake_up_process(thread)` 唤醒内核线程 `kdevtmpfs`（`drivers/base/devtmpfs.c:devtmpfs_init`）：

```c
// drivers/base/devtmpfs.c:485-494
static int __ref devtmpfsd(void *p)
{
	int err = devtmpfs_setup(p);

	complete(&setup_done);
	if (err)
		return err;
	devtmpfs_work_loop();
	return 0;
}
```

为什么要绕这一圈，用一个专门的线程？因为建节点要进文件系统，
可能睡、可能做 I/O —— 不能在 `device_add` 的上下文里直接做。
这是内核里非常典型的「把可能阻塞的操作丢给专门的线程」的做法。

节点名字由 `device_get_devnode`（`drivers/base/core.c:device_get_devnode`）决定 ——
`class` 可以提供名字，设备名也可以提供，最后才用 `dev_name(dev)`。

**这就解释了为什么有些驱动加载了但 `/dev` 下没有节点**：
它只做了 `alloc_chrdev_region` + `cdev_add`，没有 `class_create` + `device_create`。

### D1.9.6 `/proc/devices`：内核怎么报告号段

`/proc/devices` 由 `fs/proc/devices.c` 提供：

```c
// fs/proc/devices.c:9-27
static int devinfo_show(struct seq_file *f, void *v)
{
	int i = *(loff_t *) v;

	if (i < CHRDEV_MAJOR_MAX) {
		if (i == 0)
			seq_puts(f, "Character devices:\n");
		chrdev_show(f, i);
	}
#ifdef CONFIG_BLOCK
	else {
		i -= CHRDEV_MAJOR_MAX;
		if (i == 0)
			seq_puts(f, "\nBlock devices:\n");
		blkdev_show(f, i);
	}
#endif
	return 0;
}
```

`chrdev_show`（`fs/char_dev.c:chrdev_show`）遍历 `chrdevs` 哈希表：

```c
// fs/char_dev.c:52-62
void chrdev_show(struct seq_file *f, off_t offset)
{
	struct char_device_struct *cd;

	mutex_lock(&chrdevs_lock);
	for (cd = chrdevs[major_to_index(offset)]; cd; cd = cd->next) {
		if (cd->major == offset)
			seq_printf(f, "%3d %s\n", cd->major, cd->name);
	}
	mutex_unlock(&chrdevs_lock);
}
```

注意它遍历的是 `chrdevs` —— 也就是 `alloc_chrdev_region` /
`register_chrdev_region` 登记的**号段表**，不是 `cdev_map`（`cdev` 表）。
所以：

- `/proc/devices` 里有你的名字 = 号段登记成功了
- `/proc/devices` 里有但设备打不开 = `cdev_add` 没做或者失败了

这是排查「设备打不开」时的第一个分叉点。

## D1.10 一个完整的最小字符设备模块

下面这个模块是**示意代码**（不是从源码树抄的），但结构是真实驱动的标准骨架。
它做四件事：申请号段、注册 cdev、建 class 和 device、提供一个 `read` 回调。

```c
// SPDX-License-Identifier: GPL-2.0
#include <linux/module.h>
#include <linux/kernel.h>
#include <linux/fs.h>
#include <linux/cdev.h>
#include <linux/init.h>
#include <linux/device.h>

#define MYDEV_NAME   "mydev"
#define MYDEV_MINOR  0

static dev_t mydev_dev;
static struct cdev mydev_cdev;
static struct class *mydev_class;

/* 一个可以被命令行和 sysfs 改的参数 */
static int mydev_size = 32;
module_param(mydev_size, int, 0644);
MODULE_PARM_DESC(mydev_size, "缓冲区大小（字节）");

/* read() 的返回值 */
static const char mydev_msg[] = "hello from mydev\n";

static int mydev_open(struct inode *inode, struct file *filp)
{
	return 0;
}

static int mydev_release(struct inode *inode, struct file *filp)
{
	return 0;
}

static ssize_t mydev_read(struct file *filp, char __user *buf,
			  size_t count, loff_t *ppos)
{
	size_t len = sizeof(mydev_msg) - 1;

	if (*ppos >= len)
		return 0;
	if (count < len - *ppos)
		len = count;
	if (copy_to_user(buf, mydev_msg + *ppos, len))
		return -EFAULT;
	*ppos += len;
	return len;
}

static const struct file_operations mydev_fops = {
	.owner = THIS_MODULE,
	.open = mydev_open,
	.release = mydev_release,
	.read = mydev_read,
};

static int __init mydev_init(void)
{
	int ret;

	/* 1. 让内核分配一个主设备号 */
	ret = alloc_chrdev_region(&mydev_dev, MYDEV_MINOR, 1, MYDEV_NAME);
	if (ret)
		return ret;

	/* 2. 初始化 cdev 结构体 */
	cdev_init(&mydev_cdev, &mydev_fops);
	mydev_cdev.owner = THIS_MODULE;

	/* 3. 注册到系统 */
	ret = cdev_add(&mydev_cdev, mydev_dev, 1);
	if (ret)
		goto err_unregister;

	/* 4. 建 class 和 device，devtmpfs 会自动建 /dev/mydev */
	mydev_class = class_create(MYDEV_NAME);
	if (IS_ERR(mydev_class)) {
		ret = PTR_ERR(mydev_class);
		goto err_cdev_del;
	}
	device_create(mydev_class, NULL, mydev_dev, NULL, MYDEV_NAME);

	pr_info("mydev: major=%d minor=%d\n",
		MAJOR(mydev_dev), MINOR(mydev_dev));
	return 0;

err_cdev_del:
	cdev_del(&mydev_cdev);
err_unregister:
	unregister_chrdev_region(mydev_dev, 1);
	return ret;
}

static void __exit mydev_exit(void)
{
	device_destroy(mydev_class, mydev_dev);
	class_destroy(mydev_class);
	cdev_del(&mydev_cdev);
	unregister_chrdev_region(mydev_dev, 1);
	pr_info("mydev: unloaded\n");
}

module_init(mydev_init);
module_exit(mydev_exit);

MODULE_LICENSE("GPL");
MODULE_AUTHOR("you");
MODULE_DESCRIPTION("最小字符设备示例");
MODULE_VERSION("1.0");
```

对应的 Makefile：

```makefile
obj-m := mydev.o
```

编译和加载：

```bash
# 在模块源码目录里
make -C /lib/modules/$(uname -r)/build M=$(pwd) modules

# 加载
sudo insmod ./mydev.ko mydev_size=64
dmesg | tail -1          # 应该看到 "mydev: major=xxx minor=0"

# 看看号段在不在
cat /proc/devices | grep mydev

# 节点在不在
ls -l /dev/mydev

# 读一下
cat /dev/mydev

# 看看参数
cat /sys/module/mydev/parameters/mydev_size
echo 128 | sudo tee /sys/module/mydev/parameters/mydev_size

# 模块信息
modinfo ./mydev.ko
lsmod | grep mydev

# 卸载
sudo rmmod mydev
```

### D1.10.1 这个骨架里每一行的必要性

| 代码 | 漏了会怎样 |
| --- | --- |
| `alloc_chrdev_region` | 拿不到号段，`cdev_add` 无从下手 |
| `cdev_init` | `cdev->ops` 是野指针，`open()` 崩 |
| `cdev_add` | 号段在但 `open()` 返回 `ENXIO` |
| `cdev->owner = THIS_MODULE` | 有文件打开时模块能被卸掉 → 野指针跳转 |
| `class_create` + `device_create` | `/dev/mydev` 节点不会自动出现 |
| `module_exit` | 模块永远卸不掉（`init && !exit` → `-EBUSY`） |
| `unregister_chrdev_region` | 号段泄漏，下次 `alloc` 拿到别的号 |
| `MODULE_LICENSE("GPL")` | 不能用 GPL-only 符号；内核被 taint |

这八条是「最小可用驱动」和「能过 code review 的驱动」之间的全部差距。

## D1.11 动手：自己验证一遍

这一节给的是**能在自己机器上跑**的步骤。不需要写代码也能验证前三条。

### D1.11.1 看看现成的模块长什么样

任何一台跑着 Linux 的机器都有模块。看一个：

```bash
# 找一个模块
ls /lib/modules/$(uname -r)/kernel/ | head

# modinfo：这就是 modpost 生成的 .modinfo 段被解析的结果
modinfo /lib/modules/$(uname -r)/kernel/char/mem.ko
```

`modinfo` 的输出里会看到 `license=`, `author=`, `description=`,
`version=`, `vermagic=`, `depends=`, `parm=`, `parmtype=`。
这些全是 `.modinfo` 段里的 `tag=value` 行 —— 6.6.4 那套机制。

`depends=` 那一行值得多看一眼：它来自 modpost 记录的符号依赖关系。
一个模块依赖另一个模块，通常是因为它用了对方的导出符号。

### D1.11.2 直接读 ELF 段

```bash
# .modinfo 段的内容，一行一个 tag=value
readelf -p .modinfo /lib/modules/$(uname -r)/kernel/char/mem.ko

# 段表概览：__ksymtab / __kcrctab / __param / __versions / .modinfo 都在
readelf -S /lib/modules/$(uname -r)/kernel/char/mem.ko | less

# 导出符号
nm /lib/modules/$(uname -r)/kernel/char/mem.ko | grep ' T ' | head
```

你会看到 `.modinfo` 是一个 `PROGBITS` 段，内容是纯文本。
`__ksymtab` 是 `PROGBITS`（一串指针），`__param` 也是。
这印证了 6.2.3 讲的「这些段是内核和模块之间的约定」。

### D1.11.3 验证号段与节点

```bash
# 字符设备号段
cat /proc/devices

# 某个号段的详细信息
cat /proc/devices | head -30

# /dev 下有哪些字符设备节点
ls -l /dev | head -30

# 某个节点的号
ls -l /dev/null /dev/zero
```

`ls -l /dev` 的输出里，`c` 开头的（字符设备）后面那对数字就是
`主设备号, 次设备号`。把它跟 `/proc/devices` 对一下，
就能确认这个节点属于哪个驱动。

```bash
# /dev/tty 对应哪个驱动？读它的 uevent
cat /sys/class/tty/tty0/uevent
cat /sys/class/tty/tty0/dev      # 主:次
```

### D1.11.4 观察一个模块的完整生命周期

```bash
# 当前加载了哪些
lsmod | head

# 某个模块的详细状态
cat /sys/module/<模块名>/initstate       # live / coming / going
cat /sys/module/<模块名>/refcnt          # 引用计数
ls /sys/module/<模块名>/holders/         # 谁依赖它
ls /sys/module/<模块名>/parameters/      # 它的参数
cat /sys/module/<模块名>/taint            # 污点标记
```

`refcnt` 这个文件由 `kernel/module/main.c:module_attribute` 提供，
读的就是 `module_refcount`（`kernel/module/main.c:module_refcount`）。

**动手验证引用计数**：找一个字符设备，打开它，然后看 refcnt 变化。

```bash
# 终端 1
cat /sys/module/<模块名>/refcnt

# 终端 2：打开一个设备节点，保持不关
exec 3< /dev/<设备节点>
cat /sys/module/<模块名>/refcnt     # 应该变大了

# 终端 2：关掉
exec 3<&-
cat /sys/module/<模块名>/refcnt     # 应该回来了
```

这一步做完，你就理解了 6.8 那一节说的「为什么有文件打开时模块卸不掉」。

### D1.11.5 读懂 `rmmod` 的失败

```bash
sudo rmmod <模块名>
```

失败了别慌，对着 errno 查：

| 现象 | errno | 根因 | 怎么办 |
| --- | --- | --- | --- |
| `Module xxx is in use` | `-EWOULDBLOCK` | 有别的模块依赖它 | 先卸依赖它的模块（看 `holders/`） |
| `Module xxx is in use` | `-EBUSY` | 有文件正打开着 | 关掉那些文件（`lsof /dev/xxx`） |
| `Module xxx is in use` | `-EBUSY` | 模块正在加载 / 正在卸载 | 等一下再试 |
| `Module xxx is in use` | `-EBUSY` | 有 `module_init` 没 `module_exit` | 改代码 |
| `No such file or directory` | `-ENOENT` | 模块名写错 / 模块不存在 | `lsmod` 核对名字 |
| `Operation not permitted` | `-EPERM` | 不是 root，或 `modules_disabled` | 用 sudo |

`lsof` 那一行特别有用：

```bash
# 谁开着我的设备
sudo lsof /dev/<设备节点>

# 谁依赖这个模块
ls /sys/module/<模块名>/holders/
```

`holders/` 非空 → 有模块依赖，必须先卸那些模块。
`lsof` 有输出 → 有文件打开着，关掉就行。

还有一种「卸不掉」不是内核拒绝，而是**卸载时内核崩了**。
那通常是 `module_exit` 里没排干 workqueue / timer。
崩溃信息一般在 `dmesg` 的最后几行。

### D1.11.6 下次遇到 X，先看哪里

| 现象 | 先看 |
| --- | --- |
| `insmod` 报 `Invalid module format` | `dmesg` 里的 `version magic` / `struct module size` 报错（`kernel/module/main.c:check_modinfo`、`kernel/module/main.c:elf_validity_cache_index_mod`） |
| `insmod` 报 `Unknown symbol` | `dmesg` 里的 `Unknown symbol xxx`（`kernel/module/main.c:simplify_symbols`）；是依赖模块没装，还是 GPL 不兼容 |
| `insmod` 报 `Key was rejected by service` | 模块签名不对，或没开 `CONFIG_MODULE_SIG` 的强制校验 |
| 模块加载了但 `/proc/devices` 里没有 | `alloc_chrdev_region` 没调，或者 `__register_chrdev_region` 失败了 |
| `/proc/devices` 里有但设备打不开 | `cdev_add` 没调或失败；查 `dmesg` 里的 `cdev_add` 错误 |
| 设备能打开但没有节点 | 缺 `class_create` + `device_create` |
| 节点存在但 `open` 返回 `ENXIO` | `cdev_add` 的号段和 `alloc_chrdev_region` 拿到的号对不上 |
| `rmmod` 说 in use | 先看 `holders/` 和 `lsof` |
| 卸载时内核崩 | `module_exit` 里 workqueue / timer 没排干 |
| `modinfo` 显示的 license 不对 | `MODULE_LICENSE` 宏漏了或者写错了 |

## D1.12 小结

这一章把「模块」这件事从编译一直讲到字符设备。串起来的线索是：

**编译期**，Kbuild 用 `obj-m` 把目录挂进构建，modpost 扫 `.o` 生成符号表与参数表，
并写出 `.gnu.linkonce.this_module` —— 那个 `struct module` 里已经填好了
`init` 和 `exit` 的地址。

**加载期**，`insmod` → `finit_module` → `load_module` 走十步，每一步失败
都是一个负 errno；最后 `do_init_module` 调 `mod->init`，成功则状态变 `LIVE`。

**`module_init` 的两个定义**是这个设计的关键：`include/linux/module.h:module_init`
在 `#ifndef MODULE` 下那份是编进内核的版本，走 initcall 分级；`#else` 那份是可加载模块的版本。

后者靠 `__attribute__((alias))` 造出名为 `init_module` 的符号，
让 modpost 能认出它、让 `.gnu.linkonce.this_module` 能填上函数指针。

用 initcall 而不是 `__attribute__((constructor))`，
是为了拿到**分级顺序**、**可返回的错误码**、**链接脚本控制**和**内存可回收**这四样东西。

**状态机**只有四态（`LIVE` / `COMING` / `GOING` / `UNFORMED`）：
`UNFORMED` 的模块符号还没解析完不能被用，`COMING` 的模块别人看得见但抓不住，
`GOING` 的模块正在消失。

**卸载**卡在三道关卡上：`source_list` 非空（有人依赖）、状态不是 `LIVE`、
有 init 没 exit；再加上最后的引用计数检查。`rmmod` 报的那句
「Module nvidia is in use」，内核侧对应的是 `-EWOULDBLOCK` 和 `-EBUSY` 两个 errno。

**字符设备**这边要分清四组东西：
`alloc_chrdev_region`（动态要号）vs `register_chrdev_region`（静态登记已知号）、
`cdev_init`（填结构体）vs `cdev_add`（注册到系统）vs `cdev_del`（注销）。

`/proc/devices`（看号段表）vs `/dev/xxx`（看节点）。

节点本身是 devtmpfs 通过 `device_add` → `devtmpfs_create_node` 自动建的，
前提是驱动建了 class 和 device。

## D1.13 下一章

下一章是 **[D2 设备模型：驱动是怎么被绑到设备上的](D2-设备模型-驱动绑定与probe是怎么被调用的.md)**。
先回 [学习路线](../../L1-getting-started/linux源码学习之路.md) 看全貌。

这一章把驱动写完了、模块也加载了，但**板子上那块硬件还没被认领** ——
`insmod` 成功只说明代码进了内核，不代表它开始工作。

下一章讲设备模型：
`kobject` / `device` / `driver` / `bus` / `class` 这五个角色怎么组织，
设备怎么被枚举出来，驱动和设备凭什么能对上号（`alias=` 匹配），
`probe` 在什么时机被调用，以及 `-EPROBE_DEFER` 怎么把依赖顺序理顺。

读完下一章，你的驱动才算真正拿到了那块硬件。
