---
description: "LSM 怎么把安全检查挂到内核对象上：钩子声明、v7.4 把 hlist 换成 static call、一次 open 从路径查找到 security_file_open 的检查点、capability 与 user namespace 怎么界定 root，以及多个 LSM 怎么叠成一条栈。"
---

# LSM：一次系统调用的安全检查路径

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | LSM 框架的钩子机制（`security/`、`lsm_hook_defs.h`、v7.4 的 static call 改造）、一次 `open` 在路径查找与 `do_dentry_open` 上经过的安全检查点、`capable()` / `ns_capable()` 与 user namespace 对 root 的界定、多个 LSM 的栈式叠加与 blob 共享，以及 LSM 为什么只能在对象上打钩。全部行号对着 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`）核过。 | 2026-12-07 |

> 目标：把「内核里那些 `security_*` 函数到底在干什么」拆到函数与字段这一层。读完你应该能回答：
>
> - 一个 LSM 的钩子是怎么注册进内核的，`call_int_hook` 展开之后是什么？
> - 一次 `open()` 从路径查找到拿到 fd，中途被哪些安全检查点拦过？
> - `capable(CAP_SYS_ADMIN)` 和 `ns_capable(&init_user_ns, ...)` 差在哪，容器里的 root 为什么常常不是 root？
> - 多个 LSM 同时开着时，内核怎么把它们排成一条栈、怎么共享 `inode->i_security` 这个指针？
> - LSM 为什么不能自己拦一条系统调用？
>
> 行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`）。

## 22.1 先划边界：LSM 不是系统调用过滤器

很多人第一次接触 LSM（Linux Security Module）时，脑子里的模型是「一个可以拦系统调用的插件」。这个模型不对，而且会一直误导你。

LSM 框架提供的是**钩子（hook）**，钩子挂在**内核对象**上：inode、file、socket、task、cred、super_block、key……一共两百多个（`include/linux/lsm_hook_defs.h` 有 482 行，绝大多数是 `LSM_HOOK` 声明）。

VFS 在做一件事之前，先问一句「这些 LSM 有意见吗」。所以 LSM 的粒度是「**这次对某个对象的操作允许吗**」，不是「**这条系统调用允许吗**」。

想按系统调用号拦，用的是 seccomp（`kernel/seccomp.c`）；想在更外层拦，用的是 Syscall User Dispatch。这两个都在系统调用入口那一层，LSM 完全够不着 —— 第 22.10 节把这件事讲透。

一句话：**LSM 检查的是「谁对哪个对象做什么」，seccomp 检查的是「这条系统调用能不能进」**。

## 22.2 钩子是怎么声明的：一份列表生成所有东西

`include/linux/lsm_hook_defs.h` 是整个框架的唯一真相源。文件里全是这样的行：

```c
// include/linux/lsm_hook_defs.h:29-29
LSM_HOOK(int, 0, binder_set_context_mgr, const struct cred *mgr)
```

四元组：**返回类型、默认值、钩子名、参数列表**。默认值这一格是关键 —— 没有任何 LSM 注册这个钩子时，`security_binder_set_context_mgr()` 就返回它。

这份列表被反复 `#include`，每次配一个不同的 `LSM_HOOK` 宏定义，于是同一份文本生成了：

- `union security_list_options`（每个钩子的函数指针类型，`include/linux/lsm_hooks.h:security_list_options`）；
- `struct lsm_static_calls_table`（每个钩子一排 static call 槽位）；
- 每个 `security_<hook>()` 包装函数里那一行 `call_int_hook`；
- 每个钩子的默认值常量 `LSM_RET_DEFAULT(<hook>)`。

也就是说，**加一个钩子只改这一个文件**，包装函数和类型定义是宏展开出来的。

老文章里常说的 `struct security_hook_heads` —— 每个钩子一个 `hlist_head` 的那个结构 —— 在这棵树里**只剩注释**：

```c
// include/linux/lsm_hook_defs.h:18-29
 * The macro LSM_HOOK is used to define the data structures required by
 * the LSM framework using the pattern:
 *
 *	LSM_HOOK(<return_type>, <default_value>, <hook_name>, args...)
 *
 * struct security_hook_heads {
 *   #define LSM_HOOK(RET, DEFAULT, NAME, ...) struct hlist_head NAME;
 *   #include <linux/lsm_hook_defs.h>
 *   #undef LSM_HOOK
 * };
 */
LSM_HOOK(int, 0, binder_set_context_mgr, const struct cred *mgr)
```

注释还在，结构本身没了。这是 v7.4 最值得知道的一条改动，第 22.3 节讲它。

## 22.3 v7.4 的关键变化：钩子表从 hlist 换成了 static call

在 5.x / 6.x 的内核里，`security_hook_heads` 是每个钩子一条 `hlist_head` 链表，LSM 用 `security_add_hooks()` 把自己的回调挂上去；`call_int_hook` 用 `hlist_for_each_entry` 遍历链表。

遍历链表意味着每次安全检查都要走一遍指针跳转，还要做 RCU 保护。路径查找里每个目录项都要过一次 `inode_permission`，这条链在热路径上，代价不能忽略。

v7.4 把它换成了 **static call + static key**：

```c
// security/security.c:89-96
#define SECURITY_HOOK_ACTIVE_KEY(HOOK, IDX) security_hook_active_##HOOK##_##IDX

/*
 * Identifier for the LSM static calls.
 * HOOK is an LSM hook as defined in linux/lsm_hookdefs.h
 * IDX is the index of the static call. 0 <= NUM < MAX_LSM_COUNT
 */
#define LSM_STATIC_CALL(HOOK, IDX) lsm_static_call_##HOOK##_##IDX
```

每个钩子有 `MAX_LSM_COUNT` 个槽位，槽位下标 `IDX` 是第几个 LSM。

`MAX_LSM_COUNT` 是**编译期常量**，由 Kconfig 里开了哪几个 LSM 决定：

```c
// include/linux/lsm_count.h:112-127
#define MAX_LSM_COUNT			\
	COUNT_LSMS(			\
		CAPABILITIES_ENABLED	\
		SELINUX_ENABLED		\
		SMACK_ENABLED		\
		APPARMOR_ENABLED	\
		TOMOYO_ENABLED		\
		YAMA_ENABLED		\
		LOADPIN_ENABLED		\
		LOCKDOWN_ENABLED	\
		SAFESETID_ENABLED	\
		BPF_LSM_ENABLED		\
		LANDLOCK_ENABLED	\
		IMA_ENABLED		\
		EVM_ENABLED		\
		IPE_ENABLED)
```

`COUNT_LSMS` 是个变参计数宏：每个 `XXX_ENABLED` 要么展开成 `1,` 要么展开成空，最后数一数有几个 `1`。编译期就定下来了，没有运行时分配。

这条改动带来一个有意思的推论：**LSM 的数量上限是编译期定死的**。`security_add_hooks()` 找不到空槽位时会直接 `panic`：

```c
// security/lsm_init.c:362-380
 * security_add_hooks - Add a LSM's hooks to the LSM framework's hook lists
 * @hooks: LSM hooks to add
 * @count: number of hooks to add
 * @lsmid: identification information for the LSM
 *
 * Each LSM has to register its hooks with the LSM framework.
 */
void __init security_add_hooks(struct security_hook_list *hooks, int count,
			       const struct lsm_id *lsmid)
{
	int i;

	for (i = 0; i < count; i++) {
		hooks[i].lsmid = lsmid;
		if (lsm_static_call_init(&hooks[i]))
			panic("exhausted LSM callback slots with LSM %s\n",
			      lsmid->name);
	}
}
```

注意 `__init` —— 钩子只能在启动阶段注册，LSM **不能作为可加载模块动态挂载**。这一点从 2.6 时代就没变过。

真正把回调填进槽位的是 `lsm_static_call_init`：

```c
// security/lsm_init.c:338-359
 * lsm_static_call_init - Initialize a LSM's static calls
 * @hl: LSM hook list
 */
static int __init lsm_static_call_init(struct security_hook_list *hl)
{
	struct lsm_static_call *scall = hl->scalls;
	int i;

	for (i = 0; i < MAX_LSM_COUNT; i++) {
		/* Update the first static call that is not used yet */
		if (!scall->hl) {
			__static_call_update(scall->key, scall->trampoline,
					     hl->hook.lsm_func_addr);
			scall->hl = hl;
			static_branch_enable(scall->active);
			return 0;
		}
		scall++;
	}

	return -ENOSPC;
}

```

三件事：把函数地址写进 static call（`__static_call_update`）、记下这个槽位归谁（`scall->hl`）、打开对应的 static key（`static_branch_enable`）。第三件事是性能关键 —— 没开的 key 是一条 `nop` 指令，开销几乎为零。

## 22.4 call_int_hook：一次检查怎么变成一串调用

注册完成后，框架这一侧的宏长这样：

```c
// security/security.c:471-510
/*
 * Hook list operation macros.
 *
 * call_void_hook:
 *	This is a hook that does not return a value.
 *
 * call_int_hook:
 *	This is a hook that returns a value.
 */
#define __CALL_STATIC_VOID(NUM, HOOK, ...)				     \
do {									     \
	if (static_branch_unlikely(&SECURITY_HOOK_ACTIVE_KEY(HOOK, NUM))) {    \
		static_call(LSM_STATIC_CALL(HOOK, NUM))(__VA_ARGS__);	     \
	}								     \
} while (0);

#define call_void_hook(HOOK, ...)                                 \
	do {                                                      \
		LSM_LOOP_UNROLL(__CALL_STATIC_VOID, HOOK, __VA_ARGS__); \
	} while (0)


#define __CALL_STATIC_INT(NUM, R, HOOK, LABEL, ...)			     \
do {									     \
	if (static_branch_unlikely(&SECURITY_HOOK_ACTIVE_KEY(HOOK, NUM))) {  \
		R = static_call(LSM_STATIC_CALL(HOOK, NUM))(__VA_ARGS__);    \
		if (R != LSM_RET_DEFAULT(HOOK))				     \
			goto LABEL;					     \
	}								     \
} while (0);

#define call_int_hook(HOOK, ...)					\
({									\
	__label__ OUT;							\
	int RC = LSM_RET_DEFAULT(HOOK);					\
									\
	LSM_LOOP_UNROLL(__CALL_STATIC_INT, RC, HOOK, OUT, __VA_ARGS__);	\
OUT:									\
	RC;								\
})
```

`LSM_LOOP_UNROLL` 把 `__CALL_STATIC_INT` 复制 `MAX_LSM_COUNT` 份，每份的 `NUM` 是编译期字面量。所以 `call_int_hook(inode_permission, idmap, inode, mask)` 展开后是一段**直线代码**，没有循环、没有链表遍历。

三个细节值得记：

- **短路**：`R != LSM_RET_DEFAULT(HOOK)` 就 `goto OUT`。也就是说任何一个 LSM 返回了非默认值，后面的 LSM 就不再被调用。SELinux 拒绝之后，排在它后面的 LSM 根本看不到这次检查。
- **`unlikely`**：`static_branch_unlikely` 提示编译器这个 key 通常是关的。
- **默认值语义**：返回 `0` 表示放行。默认值就是 `0`，所以「所有 LSM 都不注册」等于「全部放行」。

对应的包装函数就是薄薄一层，比如：

```c
// security/security.c:1860-1866
int security_inode_permission(const struct mnt_idmap *idmap,
			      struct inode *inode, int mask)
{
	if (unlikely(IS_PRIVATE(inode)))
		return 0;
	return call_int_hook(inode_permission, idmap, inode, mask);
}
```

`IS_PRIVATE(inode)` 那条早退值得注意：内核内部使用的 inode（`fs/inode.c` 里标了 `I_PRIVATE`）不参与 LSM 检查。sysfs、debugfs 里的不少节点属于这一类。

## 22.5 一次 open 走过的检查点

第 06 篇把 `open` 的链路拆成了「路径解析 → `do_open` → `do_dentry_open` → `fd` 分配」。这里只在这条链上标出安全检查落在哪。

### 22.5.1 路径查找：每走一层目录都要过一次

路径解析每跨过一个目录，都要确认「能不能在这个目录里继续找下去」，也就是 MAY_EXEC。走的是 `may_lookup`（`fs/namei.c:may_lookup`），它调的是 `lookup_inode_permission_may_exec`（`fs/namei.c:lookup_inode_permission_may_exec`）：

```c
// fs/namei.c:683-705
static __always_inline int lookup_inode_permission_may_exec(const struct mnt_idmap *idmap,
	struct inode *inode, int mask)
{
	/*
	 * Lookup already checked this to return -ENOTDIR.  In rcu-walk that
	 * check looks at ->d_flags after ->d_seq had been validated, so it can
	 * see a dentry which went negative and then became a directory while
	 * nd->inode is still the old non-directory.  Any such walk fails the
	 * next ->d_seq check and gets redone in ref-walk.
	 */
	VFS_BUG_ON_INODE(!S_ISDIR(inode->i_mode) && !(mask & MAY_NOT_BLOCK), inode);
	VFS_BUG_ON((mask & ~MAY_NOT_BLOCK) != 0);

	mask |= MAY_EXEC;

	if (unlikely(!(inode->i_opflags & (IOP_FASTPERM | IOP_FASTPERM_MAY_EXEC))))
		return inode_permission(idmap, inode, mask);

	if (unlikely(((inode->i_mode & 0111) != 0111) || !no_acl_inode(inode)))
		return inode_permission(idmap, inode, mask);

	return security_inode_permission(idmap, inode, mask);
}
```

这里有一条针对 LSM 的**快路径**：如果这个目录对所有人都有 x 位（`(i_mode & 0111) == 0111`）、没有 ACL、并且文件系统标了 `IOP_FASTPERM_MAY_EXEC`，那就**跳过 rwx 位检查，只问 LSM**。

换句话说：一个 `drwxr-xr-x` 的目录，传统权限检查是白做的 —— 唯一可能拒绝你的只有 LSM。SELinux 在这条路上就会被问一次。

完整的 `inode_permission` 是四层，最后一层才是 LSM：

```c
// fs/namei.c:628-662
int inode_permission(const struct mnt_idmap *idmap,
		     struct inode *inode, int mask)
{
	int retval;

	retval = sb_permission(inode->i_sb, inode, mask);
	if (unlikely(retval))
		return retval;

	if (mask & MAY_WRITE) {
		/*
		 * Nobody gets write access to an immutable file.
		 */
		if (unlikely(IS_IMMUTABLE(inode)))
			return -EPERM;

		/*
		 * Updating mtime will likely cause i_uid and i_gid to be
		 * written back improperly if their true value is unknown
		 * to the vfs.
		 */
		if (unlikely(HAS_UNMAPPED_ID(idmap, inode)))
			return -EACCES;
	}

	retval = do_inode_permission(idmap, inode, mask);
	if (unlikely(retval))
		return retval;

	retval = devcgroup_inode_permission(inode, mask);
	if (unlikely(retval))
		return retval;

	return security_inode_permission(idmap, inode, mask);
}
```

顺序是固定的：**super_block 只读 → immutable → 文件系统自己的 permission / rwx 位 → 设备 cgroup → LSM**。LSM 永远排在最后。

这个顺序有个实际后果：传统权限先拒了，LSM 就看不到这次访问。排查「SELinux 为什么不记这条 denied」时，先确认前面几层没先把它拦掉。

普通用户和 root 写 0600 的文件，谁先被拒？[权限检查的先后](/labs/linux-kernel/#lsm)里再把 LSM 判成拒绝。

### 22.5.2 may_open：打开方式合不合法

找到最后一个分量之后，`may_open`（`fs/namei.c:may_open`）按文件类型检查打开标志，最后再问一次 `inode_permission`，这次带 `MAY_OPEN`：

```c
// fs/namei.c:4275-4277
	error = inode_permission(idmap, inode, MAY_OPEN | acc_mode);
	if (error)
		return error;
```

`MAY_OPEN` 传进 `inode_permission` 之后，本树里的内建 LSM 并不在 `inode_permission` 钩子里读它：SELinux 开头就把 `mask` 过滤成 `MAY_READ|MAY_WRITE|MAY_EXEC|MAY_APPEND`（`security/selinux/hooks.c:selinux_inode_permission`）。`FILE__OPEN` 来自另一条路 —— `selinux_file_open` 里的 `open_file_to_av`（`security/selinux/hooks.c:open_file_to_av`），由 `selinux_policycap_openperm()` 开关（第 23 篇会看到这张映射表）。

### 22.5.3 do_dentry_open：拿到 struct file 之后

`may_open` 过了之后才真正填 `struct file`。`do_dentry_open`（`fs/open.c:do_dentry_open`）里，LSM 钩子在文件系统自己的 `->open` **之前**：

```c
// fs/open.c:972-979
	if (WARN_ON(!f->f_op)) {
		error = -ENODEV;
		goto cleanup_all;
	}

	error = security_file_open(f);
	if (unlikely(error))
		goto cleanup_all;
```

`security_file_open` 的语义不是「再查一遍权限」，而是**把 open 时的标签存下来**，供之后的 `file_permission` 判断是否重校验。SELinux 的 `selinux_file_open`（`security/selinux/hooks.c:selinux_file_open`）就干这个：存 `isec->sid` 和当时的策略序号 `pseqno`。

再往后，`do_open` 里还有一个 `security_file_post_open`（`fs/namei.c:security_file_post_open`），它是 open **成功之后**的钩子，给需要读文件内容才能做决定的 LSM 用（比如 IPE、IMA）。

### 22.5.4 read / write：每次 IO 都要过

打开之后不等于放行。每次 `read`/`write` 之前，`rw_verify_area` 都会问一次：

```c
// fs/read_write.c:455-457
	ret = security_file_permission(file, mask);
	if (ret)
		return ret;
```

这才是热路径。SELinux 在这里做的是「策略变了没有 / 文件标签变了没有」的重校验，没变就直接放行（第 23.8 节）。

把四个检查点排成一条线：

```mermaid
flowchart TD
    A["openat() 进内核"] --> B["路径查找<br/>每个目录过 may_lookup"]
    B --> C["security_inode_permission<br/>fs/namei.c"]
    C --> D["may_open<br/>fs/namei.c"]
    D --> E["do_dentry_open → security_file_open<br/>fs/open.c"]
    E --> F["security_file_post_open<br/>fs/namei.c"]
    F --> G["read/write → rw_verify_area<br/>security_file_permission"]
```

## 22.6 capability：root 到底意味着什么

`uid == 0` 本身不授予任何权限。真正被检查的是**能力位**（capability），一共 41 个（`include/uapi/linux/capability.h`），`CAP_SYS_ADMIN` 是其中最常被提到的那个。

内核代码里判断「当前任务有没有某个能力」的入口是 `capable()`：

```c
// kernel/capability.c:413-416
bool capable(int cap)
{
	return ns_capable(&init_user_ns, cap);
}
```

它固定问的是 **init_user_ns** —— 宿主机的初始 user namespace。`ns_capable_common` 是公共部分：

```c
// kernel/capability.c:330-347
static bool ns_capable_common(struct user_namespace *ns,
			      int cap,
			      unsigned int opts)
{
	int capable;

	if (unlikely(!cap_valid(cap))) {
		pr_crit("capable() called with invalid cap=%u\n", cap);
		BUG();
	}

	capable = security_capable(current_cred(), ns, cap, opts);
	if (capable == 0) {
		current->flags |= PF_SUPERPRIV;
		return true;
	}
	return false;
}
```

三处细节：

- `security_capable` 是个 LSM 钩子。默认实现是 capabilities 模块的 `cap_capable`（`security/commoncap.c:cap_capable`），但 SELinux 可以再叠一层判断。
- 通过时打上 `PF_SUPERPRIV`。这个标志让 `/proc/<pid>/status` 里的 `CapEff` 之外多一个记账点，audit 也会用到。
- `opts` 有三个取值：`CAP_OPT_NONE`、`CAP_OPT_NOAUDIT`（不产生审计记录）、`CAP_OPT_INSETID`（在 setuid/setgroups 路径里用）。审计噪音就是靠这个控制的。

## 22.7 user namespace：root 的边界在哪一层

真正判定「有没有这个能力」的是 `cap_capable_helper`：

```c
// security/commoncap.c:68-106
static inline int cap_capable_helper(const struct cred *cred,
				     struct user_namespace *target_ns,
				     const struct user_namespace *cred_ns,
				     int cap)
{
	struct user_namespace *ns = target_ns;

	/* See if cred has the capability in the target user namespace
	 * by examining the target user namespace and all of the target
	 * user namespace's parents.
	 */
	for (;;) {
		/* Do we have the necessary capabilities? */
		if (likely(ns == cred_ns))
			return cap_raised(cred->cap_effective, cap) ? 0 : -EPERM;

		/*
		 * If we're already at a lower level than we're looking for,
		 * we're done searching.
		 */
		if (ns->level <= cred_ns->level)
			return -EPERM;

		/* 
		 * The owner of the user namespace in the parent of the
		 * user namespace has all caps.
		 */
		if ((ns->parent == cred_ns) && uid_eq(ns->owner, cred->euid))
			return 0;

		/*
		 * If you have a capability in a parent user ns, then you have
		 * it over all children user namespaces as well.
		 */
		ns = ns->parent;
	}

	/* We never get here */
}
```

这段循环是容器安全的核心，四条规则：

| 情形 | 结果 |
| --- | --- |
| 目标 ns 就是凭据所在的 ns | 看 `cred->cap_effective` 里有没有这一位 |
| 目标 ns 层级比凭据 ns 浅（`level` 更小） | 直接 `-EPERM` |
| 目标 ns 的父亲是凭据 ns，且凭据 euid 等于目标 ns 的 owner | 直接通过 |
| 以上都不是 | 往上走到父 ns 再判 |

关键在第三条：**你创建的 user namespace 里，你是全部能力的所有者**。这解释了为什么容器里 `unshare -U -r` 之后 `mount` 某些东西能成，但涉及 `init_user_ns` 的操作（比如 `mount` 真实块设备、`ioctl` 到真实设备）会失败 —— 那些路径检查的是 `capable()`，问的是 init_user_ns。

配套的是「能力只对你自己创建的 ns 有效」这个性质：容器里的 root 相对宿主机就是个普通用户。这不是靠额外检查实现的，而是 `cap_capable_helper` 往上走的循环自然得出的结论。

第 17 篇讲过 user namespace 怎么把 uid/gid 重新映射；这里补上另一半：**namespace 不只改视图，还改能力的作用域**。

## 22.8 多个 LSM 怎么叠成一条栈

内核可以同时编译进十几个 LSM。哪些真正启用、什么顺序，由两处决定：

- 编译期的 `CONFIG_LSM`（`security/Kconfig:LSM`），一个逗号分隔的有序列表；
- 启动参数 `lsm=`（`security/lsm_init.c:lsm_choose_lsm`），运行时覆盖；老参数 `security=` 还在（`security/lsm_init.c:lsm_choose_security`），但只用来选 legacy major LSM。

启用结果可以从 `/sys/kernel/security/lsm` 读到（`security/inode.c:securityfs_init` 创建，`security/inode.c:lsm_read` 处的 `lsm_read` 拼字符串）。

排序规则在 `lsm_order_parse`（`security/lsm_init.c:lsm_order_parse`）：`LSM_ORDER_FIRST`（只有 capabilities）→ 配置里列的 mutable LSM → legacy major → `LSM_ORDER_LAST`（integrity 那类）。

**但「能叠」不等于「随便叠」**。SELinux 声明了自己是排他的：

```c
// security/selinux/hooks.c:8038-8045
DEFINE_LSM(selinux) = {
	.id = &selinux_lsmid,
	.flags = LSM_FLAG_LEGACY_MAJOR | LSM_FLAG_EXCLUSIVE,
	.enabled = &selinux_enabled_boot,
	.blobs = &selinux_blob_sizes,
	.init = selinux_init,
	.initcall_device = selinux_initcall,
};
```

`LSM_FLAG_EXCLUSIVE` 在 `lsm_order_append`（`lsm_init.c:lsm_order_append`）里处理：已经有一个 exclusive LSM 时，后一个会被 `lsm_enabled_set(lsm, false)` 关掉。所以 SELinux 和 AppArmor、SMACK、Tomoyo **不能同时启用**，它们都是 major LSM。

能跟 SELinux 叠的是那些非排他的：Landlock、Yama、LoadPin、SafeSetID、Lockdown、IPE、BPF LSM、IMA/EVM。典型的生产配置是 SELinux + Yama + Lockdown + IMA。

因为排他性，一个实践上的结论：**「LSM 栈」在多数机器上其实是「一个 major LSM + 一堆小 LSM」**，不是十来个并列。

## 22.9 blob：多个 LSM 怎么共享一个指针

`struct inode` 里只有一个 `void *i_security`，`struct cred` 里只有一个 `void *security`，但 SELinux、IMA、IPE 都想往里放东西。解法是 **blob**：框架把所有 LSM 的私有数据拼成一块连续内存，每个 LSM 拿一个偏移。

每个 LSM 在 `DEFINE_LSM` 里报自己需要多大：

```c
// security/selinux/hooks.c:7639-7659
struct lsm_blob_sizes selinux_blob_sizes __ro_after_init = {
	.lbs_cred = sizeof(struct cred_security_struct),
	.lbs_task = sizeof(struct task_security_struct),
	.lbs_file = sizeof(struct file_security_struct),
	.lbs_backing_file = sizeof(struct backing_file_security_struct),
	.lbs_inode = sizeof(struct inode_security_struct),
	.lbs_ipc = sizeof(struct ipc_security_struct),
	.lbs_key = sizeof(struct key_security_struct),
	.lbs_msg_msg = sizeof(struct msg_security_struct),
#ifdef CONFIG_PERF_EVENTS
	.lbs_perf_event = sizeof(struct perf_event_security_struct),
#endif
	.lbs_sock = sizeof(struct sk_security_struct),
	.lbs_superblock = sizeof(struct superblock_security_struct),
	.lbs_xattr_count = SELINUX_INODE_INIT_XATTRS,
	.lbs_tun_dev = sizeof(struct tun_security_struct),
	.lbs_ib = sizeof(struct ib_security_struct),
	.lbs_bpf_map = sizeof(struct bpf_security_struct),
	.lbs_bpf_prog = sizeof(struct bpf_security_struct),
	.lbs_bpf_token = sizeof(struct bpf_security_struct),
};
```

启动时 `lsm_prepare`（`security/lsm_init.c:lsm_prepare`）调 `lsm_blob_size_update`：把每个 LSM 报的大小对齐、累加，再把算出来的偏移写回 `lbs_*` 字段。

所以同一个 `lbs_inode` 字段，初始化前是「我要多大」，初始化后是「我在哪」。偏移是 `lsm_blob_size_update` 最后一步 `*sz_req = offset` 写回去的。

分配就统一了：

```c
// security/security.c:203-223
 * lsm_blob_alloc - allocate a composite blob
 * @dest: the destination for the blob
 * @size: the size of the blob
 * @gfp: allocation type
 *
 * Allocate a blob for all the modules
 *
 * Returns 0, or -ENOMEM if memory can't be allocated.
 */
static int lsm_blob_alloc(void **dest, size_t size, gfp_t gfp)
{
	if (size == 0) {
		*dest = NULL;
		return 0;
	}

	*dest = kzalloc(size, gfp);
	if (*dest == NULL)
		return -ENOMEM;
	return 0;
}
```

`size == 0` 就把指针置 NULL —— 一个 LSM 都没开时，`cred->security` 干脆是 `NULL`，`inode->i_security` 也是。这条早退省掉了很多 `if (lsm_enabled)`。

性能上还有一层：inode / file 的 blob 走的是专用 `kmem_cache`（`lsm_inode_cache`、`lsm_file_cache`，在 `security_init` 里建），因为它们在热路径上分配；cred、task、socket 那些直接 `kzalloc`。

取自己那一段的方式是 `selinux_inode(inode)`（`security/selinux/include/objsec.h:selinux_inode`），本质是 `(struct inode_security_struct *)(inode->i_security + selinux_blob_sizes.lbs_inode)`。

## 22.10 为什么 LSM 只能在对象上打钩

回到 22.1 那个问题：为什么 LSM 不能自己拦一条系统调用？

看系统调用入口那一层做了什么：

```c
// include/linux/entry-common.h:96-115
	/* Do seccomp after ptrace, to catch any tracer changes. */
	if (work & SYSCALL_WORK_SECCOMP) {
		if (!__seccomp_permit_syscall())
			return false;
	}

	if (unlikely(work & SYSCALL_WORK_SYSCALL_TRACEPOINT))
		trace_syscall_enter(regs);

	/*
	 * The config check works around broken compilers which fail to
	 * eliminate the dead code in case of CONFIG_AUDITSYSCALL=n as they
	 * insist on creating a always false runtime condition based on
	 * audit_context() which returns NULL in that case. The explicit
	 * IS_ENABLED() check makes that madness go away.
	 */
	if (IS_ENABLED(CONFIG_AUDITSYSCALL) && unlikely(audit_context()))
		syscall_enter_audit(regs);

	return true;
```

入口处按 `syscall_work` 里的位分派：Syscall User Dispatch → rseq → ptrace → **seccomp** → tracepoint → **audit**。这里**没有任何 LSM 的位置**。

原因不是没人想到，而是**放不进去**：系统调用入口只拿得到寄存器，拿不到「你要操作的是哪个对象」。要判断 `open("/etc/shadow")` 允不允许，你得先做路径解析才知道目标 inode 是谁 —— 而路径解析本身已经在 LSM 的管辖之下了。

所以 LSM 只能反过来：VFS 在碰到对象时主动问。这样做还有两个好处：

- 覆盖**不经过系统调用**的路径。内核自己发起的操作（`kernel_read`、`vfs_write` 内部调用）同样会过 LSM 钩子，seccomp 完全看不到。
- 覆盖 io_uring。io_uring 的操作不产生系统调用，seccomp 拦不住，但 `security_file_permission` 照样会跑。

代价是 LSM 没法表达「这个进程完全不许调 `ptrace`」这类**按调用号**的策略 —— 那是 seccomp 的活。

## 22.11 动手：把 LSM 栈和检查点看清楚

### 22.11.1 看当前启用了哪些 LSM

```bash
# 启用的 LSM，按初始化顺序，逗号分隔
cat /sys/kernel/security/lsm

# 编译期默认值（需要内核配置）
grep CONFIG_LSM /boot/config-$(uname -r)
```

顺序有意义：`call_int_hook` 按槽位顺序调，先被问到的 LSM 先有机会拒绝。

### 22.11.2 看 capability 的实际状态

```bash
# 当前 shell 的四个能力集（十六进制位图）
grep -E '^Cap(Inh|Prm|Eff|Bnd|Amb)' /proc/self/status

# 解码成名字
capsh --decode=$(awk '/^CapEff/{print $2}' /proc/self/status)

# 容器里：对比宿主机和容器
docker run --rm --user 0:0 alpine grep CapEff /proc/self/status
```

容器里 `CapEff` 一般是 `00000000a80425fb` 之类 —— 只有十几个位，跟宿主机的 `000001ffffffffff` 差很远。这是「容器 root 不是 root」最直接的证据。

### 22.11.3 用 ftrace 抓安全检查

```bash
cd /sys/kernel/debug/tracing

# 打开 security 相关的 tracepoint
ls events/security/
echo 1 > events/security/security_inode_permission/enable
echo 1 > events/security/security_file_open/enable

# 看谁在查
cat trace_pipe &
```

跑一次 `cat /etc/passwd`，能看到成对的 `security_inode_permission` / `security_file_open`。

### 22.11.4 用 strace 确认检查点落在哪

```bash
# 只跟 openat，看系统调用层面的往返
strace -f -e trace=openat cat /etc/passwd 2>&1 | head -5
```

`strace` 只能看到系统调用，看不到内核内部的钩子。要看钩子，得用 22.11.3 的 ftrace 或者 kprobe：

```bash
# 在 security_file_open 上挂 kprobe
echo 'p:myprobe security_file_open file=+0($arg1):x64' > kprobe_events
echo 1 > events/kprobes/myprobe/enable
cat trace_pipe &
```

### 22.11.5 验证「LSM 排在最后」

```bash
# 一个 nobody 读不了的文件：传统权限先拒，LSM 根本不会被问
ls -l /etc/shadow
sudo -u nobody cat /etc/shadow
# 期望 EACCES；此时 SELinux 的 audit 日志里不会有这条记录
```

反过来，造一个 DAC 允许但 SELinux 拒绝的场景（`chcon` 换个标签），就会在审计日志里看到 `avc: denied`。这是第 23 篇的主线。

## 22.12 小结

LSM 框架只有三件事：**一份钩子声明**（`lsm_hook_defs.h`）、**一张编译期定长的 static call 表**（`security/security.c`）、**一块按偏移切分的 blob**（`lsm_blob_sizes`）。

一次 `open` 在这条链上被问四次：路径查找时每个目录一次 `security_inode_permission`、`may_open` 里带 `MAY_OPEN` 的一次、`do_dentry_open` 里的 `security_file_open`、以及成功之后的 `security_file_post_open`。

这四次之后，每次 `read`/`write` 还要再过一次 `security_file_permission`。

`capable()` 问的是 init_user_ns，`ns_capable()` 问的是指定的 ns。`cap_capable_helper` 沿着 user namespace 树往上走的那个循环，就是容器 root 的能力边界。

SELinux 这类 major LSM 声明了 `LSM_FLAG_EXCLUSIVE`，所以「LSM 栈」实际是「一个 major + 一堆小 LSM」。而 LSM 够不到系统调用入口 —— 那是 seccomp 和 audit 的位置。

## 22.13 v7.4 相对老文章的改动

网上讲 LSM 的中文材料大多停在 4.x / 5.x。下面这些是照着敲会敲不通的地方（逐条对着本树 grep 过）：

| 老文章里通常这么写 | 现在（本树 `v7.4.0-rc3`）实际是 |
| --- | --- |
| `struct security_hook_heads`，每个钩子一个 `hlist_head` | **结构没了**，只剩 `include/linux/lsm_hook_defs.h:hlist_head` 的注释；钩子表变成 `struct lsm_static_calls_table`（`include/linux/lsm_hooks.h:lsm_static_calls_table`） |
| `call_int_hook` 用 `hlist_for_each_entry_rcu` 遍历链表 | 用 `LSM_LOOP_UNROLL` 展开成 `MAX_LSM_COUNT` 段直线代码，每段一个 `static_call` + 一个 `static_key`（`security/security.c:__CALL_STATIC_INT`） |
| LSM 数量没有上限 | `MAX_LSM_COUNT` 是**编译期常量**（`include/linux/lsm_count.h:MAX_LSM_COUNT`），槽位用尽时 `security_add_hooks` 直接 `panic` |
| `security_add_hooks()` 挂在 `security/security.c` | 挪到了 `security/lsm_init.c:security_add_hooks`，初始化逻辑整体搬到 `security/lsm_init.c`（576 行） |
| 钩子注册用 `struct security_hook_list` 里的 `hlist_node` | `struct security_hook_list` 还在（`include/linux/lsm_hooks.h:security_hook_list`），但字段变成 `scalls` / `hook` / `lsmid`，`hlist_node` 没了 |
| `lsm_blob_sizes` 叫 `lsm_blob_sizes`、字段是 `lbs_*` | 名字和字段都还在（`include/linux/lsm_hooks.h:lsm_blob_sizes`），但新增了 `lbs_backing_file`、`lbs_bpf_token`、`lbs_ns`、`lbs_tun_dev` 等 |
| capability 检查函数是 `cap_capable()` | 还在（`security/commoncap.c:cap_capable`），但外层 `capable()` 系列现在整段包在 `#ifdef CONFIG_MULTIUSER` 里（`kernel/capability.c:warn_legacy_capability_use`、`include/linux/capability.h:CONFIG_MULTIUSER`） |
| `inode_permission` 的 LSM 钩子叫 `security_inode_permission()` | 名字没变，签名多了 `const struct mnt_idmap *idmap`（`fs/namei.c:security_inode_permission`）—— idmapped mount 之后加的 |
| 审计开关是 `TIF_SYSCALL_AUDIT` | 换成 `set_task_syscall_work(tsk, SYSCALL_AUDIT)`（`kernel/auditsc.c:audit_alloc`） |
| `security/lsm_audit.c:common_lsm_audit` 的 `common_lsm_audit` 直接拼 audit 记录 | 还在，但记录里的 LSM 上下文换成了按 ID 区分的 `struct lsm_prop`（`include/linux/security.h:lsm_prop`）（`kernel/audit.h:audit_context` 里的 `target_ref`），LSM 上下文改成按 ID 区分 |

> 这张表只是 LSM 这一层。SELinux 自己的变化见 [23 SELinux](./23-SELinux-标签策略与强制访问控制.md) 末尾那张表。

## 22.14 下一章

LSM 框架讲的是「钩子怎么挂上去」。但钩子只是骨架，真正把「谁对哪个对象做什么」变成一套可写、可审计的规则的是 SELinux —— 它给每个 inode 和每个进程贴了标签，再用一份编译好的策略去查。

理解了 `security_inode_permission` 排在 rwx 位之后、`call_int_hook` 一旦非默认值就短路，下一篇看 SELinux 怎么用这套机制就顺下来了。

下一篇：[23 SELinux：标签、策略与强制访问控制](./23-SELinux-标签策略与强制访问控制.md)
