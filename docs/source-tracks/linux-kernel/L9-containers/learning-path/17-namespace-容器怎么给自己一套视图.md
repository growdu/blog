---
description: "namespace 到底改了内核的什么：nsproxy 里那组指针、ns_common 公共头、clone 时 create_new_namespaces 的复制顺序、unshare 与 setns 两条路、pid namespace 的多套号、capability 怎么绑到 user ns 上。"
---

# namespace：容器怎么给自己一套视图

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | namespace 全链路：`struct nsproxy` 里那组 namespace 指针和「线程组共享一个 nsproxy」的语义；`struct ns_common` 公共头与两级引用计数（内存引用 `__ns_ref` / 激活引用 `__ns_ref_active`）；`struct proc_ns_operations` 这个 vtable 怎么把八种 namespace 统一起来；`copy_namespaces` 与 `create_new_namespaces` 的复制顺序；`unshare(2)` 的标志位归一化；`setns(2)` 的 prepare/validate/commit 三段式；pid namespace 的 `struct pid.numbers[]` 与「PID 1 必须先创建」规则；mount namespace 的 `copy_tree` 深拷贝；net namespace 的 `setup_net`；user namespace 怎么把 capability 绑到新边界上；`/proc/<pid>/ns/*` 与 `listns(2)` 怎么观察；namespace 给不了资源限制这件事。 | 2026-12-07 |

> 目标：把「namespace 到底改了内核的什么」拆到字段与函数这一层。读完你应该能回答：
>
> - namespace 是怎么实现的？改的是哪个结构体？
> - 一个进程要换掉八种 namespace 里的三种，内核里多了几个对象？
> - `unshare(CLONE_NEWNS)` 为什么要连 `CLONE_FS` 一起加？
> - `setns(2)` 和 `unshare(2)` 的差别在哪？
> - 为什么容器里的进程看到自己是 1 号，而宿主机上看到的是几千号？
> - `chroot` 和 mount namespace 有什么区别？
> - 进入 user namespace 后拿到的 `CAP_SYS_ADMIN`，为什么在宿主机上不管用？
> - namespace 能限制内存和 CPU 吗？
>
> 行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`）。

## 17.1 namespace 是什么：换一套视图

前 16 篇读的东西，都是「一个进程看到的世界」。
这一篇换了个视角：**内核给谁看什么，可以按进程拆开**。

namespace 的官方定义是「系统资源的隔离实例」，落到代码上其实很朴素：
**每个 namespace 就是一份内核对象的副本，进程通过一组指针指向它们**。

八种 namespace：

| namespace | 隔离的是什么 | `CLONE_*` 标志位 |
| --- | --- | --- |
| pid | 进程号 | `CLONE_NEWPID` |
| mount | 挂载点视图 | `CLONE_NEWNS` |
| net | 网卡、路由、iptables | `CLONE_NEWNET` |
| uts | 主机名、domain name | `CLONE_NEWUTS` |
| ipc | SysV IPC、POSIX 消息队列 | `CLONE_NEWIPC` |
| user | uid/gid 映射、capability | `CLONE_NEWUSER` |
| time | 时钟偏移 | `CLONE_NEWTIME` |
| cgroup | cgroup 路径视图 | `CLONE_NEWCGROUP` |

标志位定义在 uapi 头里：

```c
// include/uapi/linux/sched.h:19-34
#define CLONE_THREAD	0x00010000	/* Same thread group? */
#define CLONE_NEWNS	0x00020000	/* New mount namespace group */
#define CLONE_SYSVSEM	0x00040000	/* share system V SEM_UNDO semantics */
#define CLONE_SETTLS	0x00080000	/* create a new TLS for the child */
#define CLONE_PARENT_SETTID	0x00100000	/* set the TID in the parent */
#define CLONE_CHILD_CLEARTID	0x00200000	/* clear the TID in the child */
#define CLONE_DETACHED		0x00400000	/* Unused, ignored */
#define CLONE_UNTRACED		0x00800000	/* set if the tracing process can't force CLONE_PTRACE on this clone */
#define CLONE_CHILD_SETTID	0x01000000	/* set the TID in the child */
#define CLONE_NEWCGROUP		0x02000000	/* New cgroup namespace */
#define CLONE_NEWUTS		0x04000000	/* New utsname namespace */
#define CLONE_NEWIPC		0x08000000	/* New ipc namespace */
#define CLONE_NEWUSER		0x10000000	/* New user namespace */
#define CLONE_NEWPID		0x20000000	/* New pid namespace */
#define CLONE_NEWNET		0x40000000	/* New network namespace */
#define CLONE_IO		0x80000000	/* Clone io context */
```

注意 `CLONE_NEWTIME` 不在这段里——它和 `CSIGNAL` 位重叠，只能给 `unshare`/`clone3` 用：

```c
// include/uapi/linux/sched.h:44-54
/*
 * cloning flags intersect with CSIGNAL so can be used with unshare and clone3
 * syscalls only:
 */
#define CLONE_NEWTIME	0x00000080	/* New time namespace */

/*
 * unshare flags share the bit space with clone flags but only apply to the
 * unshare syscall:
 */
#define UNSHARE_EMPTY_MNTNS 0x00100000 /* Unshare an empty mount namespace. */
```

## 17.2 nsproxy：一组 namespace 指针

每个任务有一组 namespace 指针，放在 `struct nsproxy` 里：

```c
// include/linux/nsproxy.h:16-42
/*
 * A structure to contain pointers to all per-process
 * namespaces - fs (mount), uts, network, sysvipc, etc.
 *
 * The pid namespace is an exception -- it's accessed using
 * task_active_pid_ns.  The pid namespace here is the
 * namespace that children will use.
 *
 * 'count' is the number of tasks holding a reference.
 * The count for each namespace, then, will be the number
 * of nsproxies pointing to it, not the number of tasks.
 *
 * The nsproxy is shared by tasks which share all namespaces.
 * As soon as a single namespace is cloned or unshared, the
 * nsproxy is copied.
 */
struct nsproxy {
	refcount_t count;
	struct uts_namespace *uts_ns;
	struct ipc_namespace *ipc_ns;
	struct mnt_namespace *mnt_ns;
	struct pid_namespace *pid_ns_for_children;
	struct net 	     *net_ns;
	struct time_namespace *time_ns;
	struct time_namespace *time_ns_for_children;
	struct cgroup_namespace *cgroup_ns;
};
```

这段注释比代码本身更值得读。三件事：

1. **pid namespace 是例外**——`nsproxy` 里只有 `pid_ns_for_children`（给子进程用的那个），
   本任务自己所在的 pid ns 要靠 `task_active_pid_ns()` 反查。
2. **`count` 数的是 nsproxy 的引用数，不是任务数。**
3. **线程组里所有线程共用一个 nsproxy；只要 clone/unshare 了任何一个 namespace，
   整个 nsproxy 就被复制一份。**

第 3 条是「为什么 `pthread_create` 很快」的原因之一：
`clone` 不带任何 `CLONE_NEW*` 时，直接 `get_nsproxy(old_ns)` 共享，不复制。

init 进程持有的那份：

```c
// kernel/nsproxy.c:34-52
struct nsproxy init_nsproxy = {
	.count			= REFCOUNT_INIT(1),
	.uts_ns			= &init_uts_ns,
#if defined(CONFIG_POSIX_MQUEUE) || defined(CONFIG_SYSVIPC)
	.ipc_ns			= &init_ipc_ns,
#endif
	.mnt_ns			= NULL,
	.pid_ns_for_children	= &init_pid_ns,
#ifdef CONFIG_NET
	.net_ns			= &init_net,
#endif
#ifdef CONFIG_CGROUPS
	.cgroup_ns		= &init_cgroup_ns,
#endif
#ifdef CONFIG_TIME_NS
	.time_ns		= &init_time_ns,
	.time_ns_for_children	= &init_time_ns,
#endif
};
```

`mnt_ns` 是 `NULL`——因为 init 的 mount namespace 要等根挂载建立之后才有。

## 17.3 ns_common：所有 namespace 的公共头

每种 namespace 的结构体长得都不一样，但它们**都把 `struct ns_common` 作为第一个成员**：

```c
// include/linux/ns/ns_common_types.h:111-124
struct ns_common {
	struct {
		refcount_t __ns_ref; /* do not use directly */
	} ____cacheline_aligned_in_smp;
	u32 ns_type;
	struct dentry *stashed;
	const struct proc_ns_operations *ops;
	unsigned int inum;
#ifdef CONFIG_SECURITY
	void *ns_security;
#endif
	struct ns_tree;
	struct rcu_head ns_rcu;
};
```

`to_ns_common()` 这个 `_Generic` 宏做类型擦除，把具体的 namespace 指针变回公共头。
`container_of` 反过来就能还原。

公共头里有几个新东西是 v7.4 才有的：

- `__ns_ref`——**内存引用计数**，namespace 对象还被人指着就不能释放。
- `struct ns_tree;`——匿名嵌入，把 namespace 挂进一棵全局的树。
- `inum`——namespace 的 inode 号，用户态 `readlink` 看到的那串数字就是它。

`NS_COMMON_INIT` 宏把这些字段一次性填好：

```c
// include/linux/ns_common.h:30-43
#define NS_COMMON_INIT(nsname)										\
{													\
	.ns_type			= ns_common_type(&nsname),					\
	.ns_id				= ns_init_id(&nsname),						\
	.inum				= ns_init_inum(&nsname),					\
	.ops				= to_ns_operations(&nsname),					\
	.stashed			= NULL,								\
	.__ns_ref			= REFCOUNT_INIT(1),						\
	.__ns_ref_active		= ATOMIC_INIT(1),						\
	.ns_unified_node.ns_list_entry	= LIST_HEAD_INIT(nsname.ns.ns_unified_node.ns_list_entry),	\
	.ns_tree_node.ns_list_entry	= LIST_HEAD_INIT(nsname.ns.ns_tree_node.ns_list_entry),		\
	.ns_owner_node.ns_list_entry	= LIST_HEAD_INIT(nsname.ns.ns_owner_node.ns_list_entry),	\
	.ns_owner_root.ns_list_head	= LIST_HEAD_INIT(nsname.ns.ns_owner_root.ns_list_head),		\
}
```

这里有个容易看漏的设计：**namespace 有两级引用计数**。

```c
// include/linux/ns_common.h:72-97
static __always_inline __must_check bool __ns_ref_put(struct ns_common *ns)
{
	if (is_ns_init_id(ns)) {
		VFS_WARN_ON_ONCE(__ns_ref_read(ns) != 1);
		VFS_WARN_ON_ONCE(__ns_ref_active_read(ns) != 1);
		return false;
	}
	if (refcount_dec_and_test(&ns->__ns_ref)) {
		VFS_WARN_ON_ONCE(__ns_ref_active_read(ns));
		return true;
	}
	return false;
}

static __always_inline __must_check bool __ns_ref_get(struct ns_common *ns)
{
	if (is_ns_init_id(ns)) {
		VFS_WARN_ON_ONCE(__ns_ref_read(ns) != 1);
		VFS_WARN_ON_ONCE(__ns_ref_active_read(ns) != 1);
		return true;
	}
	if (refcount_inc_not_zero(&ns->__ns_ref))
		return true;
	VFS_WARN_ON_ONCE(__ns_ref_active_read(ns));
	return false;
}
```

`__ns_ref` 是「还有人在内存里指着我」，
`__ns_ref_active` 是「我已经被装进某个 nsproxy 了」。
一个 namespace 对象可以还被 `setns` 的 fd 指着（内存引用 > 0），
但已经没有任何进程在用它了（激活引用 = 0）——
这时它不会出现在 `listns(2)` 的结果里，但内存还在。

### 17.3.1 proc_ns_operations：八种 namespace 的统一接口

八种 namespace 各写各的，但都提供同一组回调：

```c
// include/linux/proc_ns.h:17-25
struct proc_ns_operations {
	const char *name;
	const char *real_ns_name;
	struct ns_common *(*get)(struct task_struct *task);
	void (*put)(struct ns_common *ns);
	int (*install)(struct nsset *nsset, struct ns_common *ns);
	struct user_namespace *(*owner)(struct ns_common *ns);
	struct ns_common *(*get_parent)(struct ns_common *ns);
} __randomize_layout;
```

四个方法：

- `.get(task)`——从某个任务取出它所在的 namespace。
- `.put(ns)`——放引用。
- `.install(nsset, ns)`——**把 namespace 装进 nsproxy**，这是 `setns` 的落点。
- `.get_parent(ns)`——拿到上一层 namespace，只有 user namespace 实现了。

`.install` 这个回调是 v7.4 这棵树相对老版本最大的改动之一——
老版本里安装逻辑是硬编码在 `install_namespaces()` 里的一个长 `switch`，
现在下沉到了每种 namespace 自己的实现里。

## 17.4 clone 时怎么复制

`clone` 的调用链上有一处 `copy_namespaces`：

```c
// kernel/fork.c:2328-2346
	retval = copy_mm(clone_flags, p);
	if (retval)
		goto bad_fork_cleanup_signal;
	retval = copy_namespaces(clone_flags, p);
	if (retval)
		goto bad_fork_cleanup_mm;
	retval = copy_io(clone_flags, p);
	if (retval)
		goto bad_fork_cleanup_namespaces;
	retval = copy_thread(p, args);
	if (retval)
		goto bad_fork_cleanup_io;

	stackleak_task_init(p);

	if (pid != &init_struct_pid) {
		pid = alloc_pid(p->nsproxy->pid_ns_for_children, args->set_tid,
				args->set_tid_size);
		if (IS_ERR(pid)) {
```

注意 `alloc_pid(p->nsproxy->pid_ns_for_children, ...)`：
pid 的分配用的是**刚复制出来的** `pid_ns_for_children`。
子进程自己的 pid 号，是在分配的那一刻按新 pid namespace 算出来的。

### 17.4.1 copy_namespaces：先判断要不要复制

```c
// kernel/nsproxy.c:169-205
int copy_namespaces(u64 flags, struct task_struct *tsk)
{
	struct nsproxy *old_ns = tsk->nsproxy;
	struct user_namespace *user_ns = task_cred_xxx(tsk, user_ns);
	struct nsproxy *new_ns;

	if (likely(!(flags & (CLONE_NS_ALL & ~CLONE_NEWUSER)))) {
		if ((flags & CLONE_VM) ||
		    likely(old_ns->time_ns_for_children == old_ns->time_ns)) {
			get_nsproxy(old_ns);
			return 0;
		}
	} else if (!ns_capable(user_ns, CAP_SYS_ADMIN))
		return -EPERM;

	/*
	 * CLONE_NEWIPC must detach from the undolist: after switching
	 * to a new ipc namespace, the semaphore arrays from the old
	 * namespace are unreachable.  In clone parlance, CLONE_SYSVSEM
	 * means share undolist with parent, so we must forbid using
	 * it along with CLONE_NEWIPC.
	 */
	if ((flags & (CLONE_NEWIPC | CLONE_SYSVSEM)) ==
		(CLONE_NEWIPC | CLONE_SYSVSEM))
		return -EINVAL;

	new_ns = create_new_namespaces(flags, tsk, user_ns, tsk->fs);
	if (IS_ERR(new_ns))
		return  PTR_ERR(new_ns);

	if ((flags & CLONE_VM) == 0)
		timens_on_fork(new_ns, tsk);

	nsproxy_ns_active_get(new_ns);
	tsk->nsproxy = new_ns;
	return 0;
}
```

三条规则读出来：

1. **不带任何 `CLONE_NEW*`**（`CLONE_NEWUSER` 除外，它不换 nsproxy）→
   直接 `get_nsproxy(old_ns)` 共享，一行都不复制。
2. **要新建 namespace** → 必须 `ns_capable(user_ns, CAP_SYS_ADMIN)`，否则 `-EPERM`。
3. `CLONE_NEWIPC` 和 `CLONE_SYSVSEM` **互斥**——换 ipc namespace 后，
   旧的 undolist 就够不着了。

走共享路径时还有两个附加条件：`flags` 里带 `CLONE_VM`，
或者 `time_ns_for_children == time_ns`（说明没申请 `CLONE_NEWTIME`）。
前者是个加速判断——共享内存的线程本来就得共享 nsproxy。

### 17.4.2 create_new_namespaces：逐个复制

```c
// kernel/nsproxy.c:88-146
static struct nsproxy *create_new_namespaces(u64 flags,
	struct task_struct *tsk, struct user_namespace *user_ns,
	struct fs_struct *new_fs)
{
	struct nsproxy *new_nsp;
	int err;

	new_nsp = create_nsproxy();
	if (!new_nsp)
		return ERR_PTR(-ENOMEM);

	new_nsp->mnt_ns = copy_mnt_ns(flags, tsk->nsproxy->mnt_ns,
				      user_ns, new_fs);
	if (IS_ERR(new_nsp->mnt_ns)) {
		err = PTR_ERR(new_nsp->mnt_ns);
		goto out_ns;
	}

	new_nsp->uts_ns = copy_utsname(flags, user_ns, tsk->nsproxy->uts_ns);
	if (IS_ERR(new_nsp->uts_ns)) {
		err = PTR_ERR(new_nsp->uts_ns);
		goto out_uts;
	}

	new_nsp->ipc_ns = copy_ipcs(flags, user_ns, tsk->nsproxy->ipc_ns);
	if (IS_ERR(new_nsp->ipc_ns)) {
		err = PTR_ERR(new_nsp->ipc_ns);
		goto out_ipc;
	}

	new_nsp->pid_ns_for_children =
		copy_pid_ns(flags, user_ns, tsk->nsproxy->pid_ns_for_children);
	if (IS_ERR(new_nsp->pid_ns_for_children)) {
		err = PTR_ERR(new_nsp->pid_ns_for_children);
		goto out_pid;
	}

	new_nsp->cgroup_ns = copy_cgroup_ns(flags, user_ns,
					    tsk->nsproxy->cgroup_ns);
	if (IS_ERR(new_nsp->cgroup_ns)) {
		err = PTR_ERR(new_nsp->cgroup_ns);
		goto out_cgroup;
	}

	new_nsp->net_ns = copy_net_ns(flags, user_ns, tsk->nsproxy->net_ns);
	if (IS_ERR(new_nsp->net_ns)) {
		err = PTR_ERR(new_nsp->net_ns);
		goto out_net;
	}

	new_nsp->time_ns_for_children = copy_time_ns(flags, user_ns,
					tsk->nsproxy->time_ns_for_children);
	if (IS_ERR(new_nsp->time_ns_for_children)) {
		err = PTR_ERR(new_nsp->time_ns_for_children);
		goto out_time;
	}
	new_nsp->time_ns = get_time_ns(tsk->nsproxy->time_ns);

	return new_nsp;
```

复制顺序是固定的：**mnt → uts → ipc → pid → cgroup → net → time**。

每一类的复制函数都长一个样：

| namespace | 复制函数 | 不带标志位时 |
| --- | --- | --- |
| mount | `copy_mnt_ns` | `get_mnt_ns(ns)` |
| uts | `copy_utsname` | 返回旧 ns |
| ipc | `copy_ipcs` | `get_ipc_ns(ns)` |
| pid | `copy_pid_ns` | `get_pid_ns(ns)` |
| cgroup | `copy_cgroup_ns` | `get_cgroup_ns(old_ns)` |
| net | `copy_net_ns` | `get_net(old_net)` |
| time | `copy_time_ns` | `get_time_ns(old_ns)` |

「不带标志位就返回旧的」是统一的模式——这样 `clone` 一个普通进程时，
七个复制函数全部走快速路径。

失败时的回滚是**逆序**的，每个 `goto` 标签对应一个已经建好的 namespace：

```c
// kernel/nsproxy.c:148-163
out_time:
	put_net(new_nsp->net_ns);
out_net:
	put_cgroup_ns(new_nsp->cgroup_ns);
out_cgroup:
	put_pid_ns(new_nsp->pid_ns_for_children);
out_pid:
	put_ipc_ns(new_nsp->ipc_ns);
out_ipc:
	put_uts_ns(new_nsp->uts_ns);
out_uts:
	put_mnt_ns(new_nsp->mnt_ns);
out_ns:
	kmem_cache_free(nsproxy_cachep, new_nsp);
	return ERR_PTR(err);
}
```

## 17.5 unshare(2)：给自己换一套

`unshare` 的系统调用入口：

```c
// kernel/fork.c:3370-3373
SYSCALL_DEFINE1(unshare, unsigned long, unshare_flags)
{
	return ksys_unshare(unshare_flags);
}
```

`ksys_unshare` 里第一件事是**标志位归一化**：

```c
// kernel/fork.c:3259-3308
	/*
	 * If unsharing a user namespace must also unshare the thread group
	 * and unshare the filesystem root and working directories.
	 */
	if (unshare_flags & CLONE_NEWUSER)
		unshare_flags |= CLONE_THREAD | CLONE_FS;
	/*
	 * If unsharing vm, must also unshare signal handlers.
	 */
	if (unshare_flags & CLONE_VM)
		unshare_flags |= CLONE_SIGHAND;
	/*
	 * If unsharing a signal handlers, must also unshare the signal queues.
	 */
	if (unshare_flags & CLONE_SIGHAND)
		unshare_flags |= CLONE_THREAD;
	/*
	 * If unsharing namespace, must also unshare filesystem information.
	 */
	if (unshare_flags & UNSHARE_EMPTY_MNTNS)
		unshare_flags |= CLONE_NEWNS;
	if (unshare_flags & CLONE_NEWNS)
		unshare_flags |= CLONE_FS;

	/* No unsharing with overriden fs state */
	VFS_WARN_ON_ONCE(unshare_flags & (CLONE_NEWNS | CLONE_FS) &&
			 current->fs != current->real_fs);

	err = check_unshare_flags(unshare_flags);
	if (err)
		goto bad_unshare_out;
	/*
	 * CLONE_NEWIPC must also detach from the undolist: after switching
	 * to a new ipc namespace, the semaphore arrays from the old
	 * namespace are unreachable.
	 */
	if (unshare_flags & (CLONE_NEWIPC|CLONE_SYSVSEM))
		do_sysvsem = 1;
	err = unshare_fs(unshare_flags, &new_fs);
	if (err)
		goto bad_unshare_out;
	err = unshare_fd(unshare_flags, &new_fd);
	if (err)
		goto bad_unshare_cleanup_fs;
	err = unshare_userns(unshare_flags, &new_cred);
	if (err)
		goto bad_unshare_cleanup_fd;
	err = unshare_nsproxy_namespaces(unshare_flags, &new_nsproxy,
					 new_cred, new_fs);
	if (err)
```

四条强制规则：

| 你要 unshare | 内核会加上 | 为什么 |
| --- | --- | --- |
| `CLONE_NEWUSER` | `CLONE_THREAD \| CLONE_FS` | user ns 必须连线程组和 fs 一起换 |
| `CLONE_VM` | `CLONE_SIGHAND` | 共享地址空间就不能共享信号处理 |
| `CLONE_SIGHAND` | `CLONE_THREAD` | 信号处理要在线程组内一致 |
| `CLONE_NEWNS` | `CLONE_FS` | mount ns 和 `fs_struct` 必须同步换 |

`CLONE_NEWNS` 强制加 `CLONE_FS` 这条最常被问到：
`fs_struct` 存的是当前目录（`pwd`）和根目录（`root`），
换了挂载树却还留着旧的 cwd，路径解析就会串。

真正干活的是 `unshare_nsproxy_namespaces`：

```c
// kernel/nsproxy.c:211-243
int unshare_nsproxy_namespaces(unsigned long unshare_flags,
	struct nsproxy **new_nsp, struct cred *new_cred, struct fs_struct *new_fs)
{
	struct user_namespace *user_ns;
	u64 flags = unshare_flags;
	int err = 0;

	if (!(flags & (CLONE_NS_ALL & ~CLONE_NEWUSER)))
		return 0;

	user_ns = new_cred ? new_cred->user_ns : current_user_ns();
	if (!ns_capable(user_ns, CAP_SYS_ADMIN))
		return -EPERM;

	/*
	 * Convert the 32-bit UNSHARE_EMPTY_MNTNS (which aliases
	 * CLONE_PARENT_SETTID) to the unique 64-bit CLONE_EMPTY_MNTNS.
	 */
	if (flags & UNSHARE_EMPTY_MNTNS) {
		flags &= ~(u64)UNSHARE_EMPTY_MNTNS;
		flags |= CLONE_EMPTY_MNTNS;
	}

	*new_nsp = create_new_namespaces(flags, current, user_ns,
					 new_fs ? new_fs : current->fs);
	if (IS_ERR(*new_nsp)) {
		err = PTR_ERR(*new_nsp);
		goto out;
	}

out:
	return err;
}
```

三件事：

1. **一个 namespace 都不换就直接返回 0**——`unshare` 什么标志都不给时是空操作。
2. **要换就必须有 `CAP_SYS_ADMIN`**，而且是在**当前 user namespace** 里判的。
3. `UNSHARE_EMPTY_MNTNS` 是 32 位标志，会和 `CLONE_PARENT_SETTID` 撞位，
   这里把它转换成 64 位独有的 `CLONE_EMPTY_MNTNS`。

`create_new_namespaces` 造出一个新的 nsproxy，但**还没有挂到任务上**——
挂上去是 `ksys_unshare` 的最后一步：

```c
// kernel/nsproxy.c:245-261
void switch_task_namespaces(struct task_struct *p, struct nsproxy *new)
{
	struct nsproxy *ns;

	might_sleep();

	if (new)
		nsproxy_ns_active_get(new);

	task_lock(p);
	ns = p->nsproxy;
	p->nsproxy = new;
	task_unlock(p);

	if (ns)
		put_nsproxy(ns);
}
```

`switch_task_namespaces` 做三件事：给新 nsproxy 加激活引用、
在 `task_lock` 保护下换指针、放掉旧的引用。

整条 `unshare` 路径串起来是这样：

```mermaid
flowchart TD
    A["unshare(flags)<br/>标志位归一化"] --> B["unshare_nsproxy_namespaces"]
    B --> C{"有 CLONE_NEW* ?"}
    C -->|"否"| D["直接返回 0"]
    C -->|"是"| E["CAP_SYS_ADMIN 检查"]
    E --> F["create_new_namespaces"]
    F --> G["新 nsproxy<br/>还没挂上"]
    G --> H["switch_task_namespaces<br/>task->nsproxy 换指针"]
```

## 17.6 setns(2)：钻进别人的那套

`unshare` 是「造一套新的」，`setns` 是「装一套现成的」。
`setns` 的 fd 可以是：

- `/proc/<pid>/ns/<type>` 打开的 nsfs 文件；
- 一个 pidfd（配合 `flags` 一次性切多个 namespace）。

```c
// kernel/nsproxy.c:575-613
SYSCALL_DEFINE2(setns, int, fd, int, flags)
{
	CLASS(fd, f)(fd);
	struct ns_common *ns = NULL;
	struct nsset nsset = {};
	int err = 0;

	if (fd_empty(f))
		return -EBADF;

	if (proc_ns_file(fd_file(f))) {
		ns = get_proc_ns(file_inode(fd_file(f)));
		if (flags && (ns->ns_type != flags))
			err = -EINVAL;
		flags = ns->ns_type;
	} else if (!IS_ERR(pidfd_pid(fd_file(f)))) {
		err = check_setns_flags(flags);
	} else {
		err = -EINVAL;
	}
	if (err)
		goto out;

	err = prepare_nsset(flags, &nsset);
	if (err)
		goto out;

	if (proc_ns_file(fd_file(f)))
		err = validate_ns(&nsset, ns);
	else
		err = validate_nsset(&nsset, pidfd_pid(fd_file(f)));
	if (!err) {
		commit_nsset(&nsset);
		perf_event_namespaces(current);
	}
	put_nsset(&nsset);
out:
	return err;
}
```

这个函数是典型的 **prepare / validate / commit** 三段式：

### 17.6.1 prepare：准备目标

```c
// kernel/nsproxy.c:354-384
static int prepare_nsset(unsigned flags, struct nsset *nsset)
{
	struct task_struct *me = current;

	nsset->flags = flags;
	nsset->nsproxy = create_new_namespaces(0, me, current_user_ns(), me->fs);
	if (IS_ERR(nsset->nsproxy))
		return PTR_ERR(nsset->nsproxy);

	if (flags & CLONE_NEWUSER)
		nsset->cred = prepare_creds();
	else
		nsset->cred = current_cred();
	if (!nsset->cred)
		goto out;

	/* Only create a temporary copy of fs_struct if we really need to. */
	if (flags == CLONE_NEWNS) {
		nsset->fs = me->fs;
	} else if (flags & CLONE_NEWNS) {
		nsset->fs = copy_fs_struct(me->fs);
		if (!nsset->fs)
			goto out;
	}

	return 0;

out:
	put_nsset(nsset);
	return -ENOMEM;
}
```

注意 `create_new_namespaces(0, me, ...)`——**flags 传 0**。
意思是「一个都不新建，但每个都拿一份引用」。
新建出来的是一份**空壳 nsproxy**，只等着被 `install` 填内容。

`fs_struct` 只在真需要时才复制：
只换 mount ns 就直接复用，换别的才复制一份临时的。

### 17.6.2 validate：检查权限并安装

```c
// kernel/nsproxy.c:386-395
static inline int validate_ns(struct nsset *nsset, struct ns_common *ns)
{
	int ret;

	ret = security_namespace_install(nsset, ns);
	if (ret)
		return ret;

	return ns->ops->install(nsset, ns);
}
```

两道关卡：先过 LSM（`security_namespace_install`），
再调该 namespace 自己的 `.install`。

每种 namespace 的 `.install` 都要检查能力。以 pid namespace 为例：

```c
// kernel/pid_namespace.c:393-417
static int pidns_install(struct nsset *nsset, struct ns_common *ns)
{
	struct nsproxy *nsproxy = nsset->nsproxy;
	struct pid_namespace *active = task_active_pid_ns(current);
	struct pid_namespace *new = to_pid_ns(ns);

	if (!ns_capable(new->user_ns, CAP_SYS_ADMIN) ||
	    !ns_capable(nsset->cred->user_ns, CAP_SYS_ADMIN))
		return -EPERM;

	/*
	 * Only allow entering the current active pid namespace
	 * or a child of the current active pid namespace.
	 *
	 * This is required for fork to return a usable pid value and
	 * this maintains the property that processes and their
	 * children can not escape their current pid namespace.
	 */
	if (!pidns_is_ancestor(new, active))
		return -EINVAL;

	put_pid_ns(nsproxy->pid_ns_for_children);
	nsproxy->pid_ns_for_children = get_pid_ns(new);
	return 0;
}
```

三个约束：

1. 目标 ns 的 user ns 里要有 `CAP_SYS_ADMIN`。
2. 自己的 user ns 里也要有 `CAP_SYS_ADMIN`。
3. **只能进入当前 pid ns 或它的子孙**（`pidns_is_ancestor`）——
   不能往「父亲方向」爬。

第 3 条是为了保证「进程和它的子进程逃不出自己的 pid namespace」。

注意 `pidns_install` 改的是 `nsproxy->pid_ns_for_children`，
**不是**「自己所在的 pid ns」——你没法通过 `setns` 改变自己当前的 pid 号。

### 17.6.3 commit：不可回头

```c
// kernel/nsproxy.c:541-573
static void commit_nsset(struct nsset *nsset)
{
	unsigned flags = nsset->flags;
	struct task_struct *me = current;

#ifdef CONFIG_USER_NS
	if (flags & CLONE_NEWUSER) {
		/* transfer ownership */
		commit_creds(nsset_cred(nsset));
		nsset->cred = NULL;
	}
#endif

	/* We only need to commit if we have used a temporary fs_struct. */
	if ((flags & CLONE_NEWNS) && (flags & ~CLONE_NEWNS)) {
		set_fs_root(me->fs, &nsset->fs->root);
		set_fs_pwd(me->fs, &nsset->fs->pwd);
	}

#ifdef CONFIG_IPC_NS
	if (flags & CLONE_NEWIPC)
		exit_sem(me);
#endif

#ifdef CONFIG_TIME_NS
	if (flags & CLONE_NEWTIME)
		timens_commit(me, nsset->nsproxy->time_ns);
#endif

	/* transfer ownership */
	switch_task_namespaces(me, nsset->nsproxy);
	nsset->nsproxy = NULL;
}
```

`commit_nsset` 做五件事：

| 动作 | 条件 |
| --- | --- |
| `commit_creds` 换身份 | `CLONE_NEWUSER` |
| `set_fs_root`/`set_fs_pwd` 换根目录和 cwd | `CLONE_NEWNS` 且**还有别的标志** |
| `exit_sem` 脱离旧 ipc 的 undolist | `CLONE_NEWIPC` |
| `timens_commit` 提交时钟偏移 | `CLONE_NEWTIME` |
| `switch_task_namespaces` 换上新的 nsproxy | 总是 |

第二行的条件写成 `(flags & CLONE_NEWNS) && (flags & ~CLONE_NEWNS)`——
只有真的用了一份临时 `fs_struct` 时才需要改根目录。

`commit_nsset` 返回 `void`，**没有失败路径**。所以 `validate` 阶段必须把所有检查做完：
一旦进入 commit 就一路走到底，之前装好的东西不会回滚。

`setns` 的三段式串起来：

```mermaid
flowchart TD
    A["setns(fd, flags)"] --> B["get_proc_ns 或 pidfd_pid"]
    B --> C["prepare_nsset<br/>造空 nsproxy + 临时 fs"]
    C --> D["validate_ns<br/>LSM + ns->ops->install"]
    D --> E["commit_nsset<br/>换 cred / fs / ipc / nsproxy"]
```

## 17.7 pid namespace：一个进程好几个号

pid namespace 是最绕的一个，因为**「进程号」不是一个数字，而是一个数组**。

```c
// include/linux/pid.h:56-78
struct upid {
	int nr;
	struct pid_namespace *ns;
};

struct pid {
	refcount_t count;
	unsigned int level;
	spinlock_t lock;
	struct {
		u64 ino;
		struct rhash_head pidfs_hash;
		struct dentry *stashed;
		struct pidfs_attr *attr;
	};
	/* lists of tasks that use this pid */
	struct hlist_head tasks[PIDTYPE_MAX];
	struct hlist_head inodes;
	/* wait queue for pidfd notifications */
	wait_queue_head_t wait_pidfd;
	struct rcu_head rcu;
	struct upid numbers[];
};
```

`struct pid` 里的 `numbers[]` 是一个柔性数组，**每一层 pid namespace 一个槽位**。
`struct upid` 就是「某个 namespace 里的某个号」。

所以同一个进程：

| 视角 | 号 |
| --- | --- |
| 宿主机 pid ns | 4242 |
| 容器 pid ns | 1 |

在内核里是**同一个 `struct pid` 的两个 `upid` 槽位**，不是两个 pid 对象。

```mermaid
flowchart LR
    P["struct pid<br/>numbers[] 柔性数组"]
    P --> U0["numbers[0]<br/>宿主机 pid ns<br/>nr = 4242"]
    P --> U1["numbers[1]<br/>容器 pid ns<br/>nr = 1"]
    P --> U2["numbers[2]<br/>更内层 pid ns<br/>nr = 7"]
```

### 17.7.1 分配：从里往外一层层分配

```c
// kernel/pid.c:236-266
	for (tmp = ns, i = ns->level; i >= 0;) {
		int tid = set_tid[ns->level - i];

		if (tid) {
			nr = idr_alloc(&tmp->idr, NULL, tid,
				       tid + 1, GFP_ATOMIC);
			/*
			 * If ENOSPC is returned it means that the PID is
			 * alreay in use. Return EEXIST in that case.
			 */
			if (nr == -ENOSPC)

				nr = -EEXIST;
		} else {
			int pid_min = 1;
			/*
			 * init really needs pid 1, but after reaching the
			 * maximum wrap back to RESERVED_PIDS
			 */
			if (idr_get_cursor(&tmp->idr) > RESERVED_PIDS)
				pid_min = RESERVED_PIDS;

			/*
			 * Store a null pointer so find_pid_ns does not find
			 * a partially initialized PID (see below).
			 */
			nr = idr_alloc_cyclic(&tmp->idr, NULL, pid_min,
					      pid_max[ns->level - i], GFP_ATOMIC);
			if (nr == -ENOSPC)
				nr = -EAGAIN;
		}
```

这个循环从**最内层**（`ns->level`）开始往外走，
每一层在自己的 idr 里分配一个号，存进 `pid->numbers[i]`。

分配完一层之后还有一条硬规则：

```c
// kernel/pid.c:294-308
		pid->numbers[i].nr = nr;
		pid->numbers[i].ns = tmp;
		i--;
		retried_preload = false;

		/*
		 * PID 1 (init) must be created first.
		 */
		if (!READ_ONCE(tmp->child_reaper) && nr != 1) {
			retval = -EINVAL;
			goto out_free;
		}

		tmp = tmp->parent;
	}
```

**PID 1 必须先被创建。** 某一层如果还没有产生过 `child_reaper`（也就是这层
还没有 init 进程），那么这个层分配的**第一个**号必须是 1，否则 `-EINVAL`。

这就是容器里 PID 1 的由来：容器一创建，pid namespace 里还没有任何进程，
第一个进去的必须是 1 号。容器运行时把这个 1 号进程当 init，
它负责回收其他进程（`child_reaper` 字段记的就是它）。

### 17.7.2 查号

```c
// kernel/pid.c:542-553
pid_t pid_nr_ns(struct pid *pid, struct pid_namespace *ns)
{
	struct upid *upid;
	pid_t nr = 0;

	if (pid && ns && ns->level <= pid->level) {
		upid = &pid->numbers[ns->level];
		if (upid->ns == ns)
			nr = upid->nr;
	}
	return nr;
}
```

`pid_nr_ns(pid, ns)` 按 namespace 的 `level` 取出对应槽位。

「本任务所在的 pid namespace」是反查出来的：

```c
// kernel/pid.c:577-581
struct pid_namespace *task_active_pid_ns(struct task_struct *tsk)
{
	return ns_of_pid(task_pid(tsk));
}
EXPORT_SYMBOL_GPL(task_active_pid_ns);
```

`ns_of_pid(task_pid(tsk))`——直接取 `pid->numbers[pid->level].ns`，也就是最内层那个 namespace。

同一个进程，从宿主机、容器、更内层各查一次号，会得到什么？在[多层进程号](/labs/linux-kernel/#ns)里逐层试。

### 17.7.3 pid namespace 的层级上限

```c
// include/linux/pid_namespace.h:37-50
	struct task_struct *child_reaper;
	struct kmem_cache *pid_cachep;
	unsigned int level;
	int pid_max;
	struct pid_namespace *parent;
#ifdef CONFIG_BSD_PROCESS_ACCT
	struct fs_pin *bacct;
#endif
	struct user_namespace *user_ns;
	struct ucounts *ucounts;
	int reboot;	/* group exit code if this pidns was rebooted */
	struct ns_common ns;
	struct work_struct	work;
} __randomize_layout;
```

`level` 是层级，`parent` 是上一层。
`MAX_PID_NS_LEVEL` 定的是 32（`include/linux/pid_namespace.h:MAX_PID_NS_LEVEL`），
理由写在同文件的注释里：限制 `struct pid` 的大小。

创建时的检查：

```c
// kernel/pid_namespace.c:76-98
static struct pid_namespace *create_pid_namespace(struct user_namespace *user_ns,
	struct pid_namespace *parent_pid_ns)
{
	struct pid_namespace *ns;
	unsigned int level = parent_pid_ns->level + 1;
	struct ucounts *ucounts;
	int err;

	err = -EINVAL;
	if (!in_userns(parent_pid_ns->user_ns, user_ns))
		goto out;

	err = -ENOSPC;
	if (level > MAX_PID_NS_LEVEL)
		goto out;
	ucounts = inc_pid_namespaces(user_ns);
	if (!ucounts)
		goto out;

	err = -ENOMEM;
	ns = kmem_cache_zalloc(pid_ns_cachep, GFP_KERNEL);
	if (ns == NULL)
		goto out_dec;
```

三条：`in_userns` 必须在父 pid ns 的 user ns 里；
层级不能超过 32；namespace 数量有配额。

## 17.8 mount namespace：挂载树深拷贝

mount namespace 隔离的是**挂载点的可见性**。
在它里面 `mount` 一块盘，外面看不见；反过来也看不见。

### 17.8.1 copy_mnt_ns

```c
// fs/namespace.c:4407-4421
struct mnt_namespace *copy_mnt_ns(u64 flags, struct mnt_namespace *ns,
		struct user_namespace *user_ns, struct fs_struct *new_fs)
{
	struct mnt_namespace *new_ns;
	struct path old_root __free(path_put) = {};
	struct path old_pwd __free(path_put) = {};
	struct mount *p, *q;
	struct mount *old;
	struct mount *new;
	int copy_flags;

	if (likely(!(flags & CLONE_NEWNS))) {
		get_mnt_ns(ns);
		return ns;
	}
```

不带 `CLONE_NEWNS` 就共享（`get_mnt_ns`）。
带了就要真复制：

```c
// fs/namespace.c:4431-4450
	if (flags & CLONE_EMPTY_MNTNS)
		copy_flags = 0;
	else
		copy_flags = CL_COPY_UNBINDABLE | CL_EXPIRE;
	if (user_ns != ns->user_ns)
		copy_flags |= CL_SLAVE;

	if (flags & CLONE_EMPTY_MNTNS)
		new = clone_mnt(old, old->mnt.mnt_root, copy_flags);
	else
		new = copy_tree(old, old->mnt.mnt_root, copy_flags);
	if (IS_ERR(new)) {
		emptied_ns = new_ns;
		return ERR_CAST(new);
	}
	if (user_ns != ns->user_ns) {
		guard(mount_writer)();
		lock_mnt_tree(new);
	}
	new_ns->root = new;
```

`CLONE_EMPTY_MNTNS` 是 v6.2 之后加的：只要一个空白的 root，
不要继承来的那些挂载点——systemd 的 `RootDirectory=` 就用它。

跨 user namespace 时加 `CL_SLAVE`：新挂载树的传播性质要降级，
不能把宿主机的挂载事件传进来。

### 17.8.2 copy_tree：逐个 mount 复制

```c
// fs/namespace.c:2218-2232
struct mount *copy_tree(struct mount *src_root, struct dentry *dentry,
					int flag)
{
	struct mount *res, *src_parent, *src_root_child, *src_mnt,
		*dst_parent, *dst_mnt;

	if (!(flag & CL_COPY_UNBINDABLE) && IS_MNT_UNBINDABLE(src_root))
		return ERR_PTR(-EINVAL);

	if (!(flag & CL_COPY_MNT_NS_FILE) && is_mnt_ns_file(dentry))
		return ERR_PTR(-EINVAL);

	res = dst_mnt = clone_mnt(src_root, dentry, flag);
	if (IS_ERR(dst_mnt))
		return dst_mnt;

```

关键在 `clone_mnt`：它复制的是 `struct mount` 和 `struct vfsmount`，
**super_block 和 inode 是共享的**。
所以挂载一个已有文件系统的动作很便宜，多出来的只是挂载点本身。

遍历和复制在：

```c
// fs/namespace.c:2263-2287
			while (src_parent != src_mnt->mnt_parent) {
				src_parent = src_parent->mnt_parent;
				dst_mnt = dst_mnt->mnt_parent;
			}

			src_parent = src_mnt;
			dst_parent = dst_mnt;
			dst_mnt = clone_mnt(src_mnt, src_mnt->mnt.mnt_root, flag);
			if (IS_ERR(dst_mnt))
				goto out;
			lock_mount_hash();
			if (src_mnt->mnt.mnt_flags & MNT_LOCKED)
				dst_mnt->mnt.mnt_flags |= MNT_LOCKED;
			if (unlikely(flag & CL_EXPIRE)) {
				/* stick the duplicate mount on the same expiry
				 * list as the original if that was on one */
				if (!list_empty(&src_mnt->mnt_expire))
					list_add(&dst_mnt->mnt_expire,
						 &src_mnt->mnt_expire);
			}
			attach_mnt(dst_mnt, dst_parent, src_parent->mnt_mp);
			unlock_mount_hash();
		}
	}
	return res;
```

`attach_mnt(dst_mnt, dst_parent, src_parent->mnt_mp)` 把复制出来的 mount
挂到对应的父挂载点下面，保持原有的树形结构。

### 17.8.3 chroot 和 mount namespace 有什么区别

这是最常被问的一组。`chroot` 的实现：

```c
// fs/open.c:591-619
SYSCALL_DEFINE1(chroot, const char __user *, filename)
{
	struct path path;
	int error;
	unsigned int lookup_flags = LOOKUP_FOLLOW | LOOKUP_DIRECTORY;
	CLASS(filename, name)(filename);
retry:
	error = filename_lookup(AT_FDCWD, name, lookup_flags, &path, NULL);
	if (error)
		return error;

	error = path_permission(&path, MAY_EXEC | MAY_CHDIR);
	if (error)
		goto dput_and_out;

	error = -EPERM;
	if (!ns_capable(current_user_ns(), CAP_SYS_CHROOT))
		goto dput_and_out;
	error = security_path_chroot(&path);
	if (!error)
		set_fs_root(current->fs, &path);
dput_and_out:
	path_put(&path);
	if (retry_estale(error, lookup_flags)) {
		lookup_flags |= LOOKUP_REVAL;
		goto retry;
	}
	return error;
}
```

`chroot` 只做了一件事：`set_fs_root(current->fs, &path)`。

| | `chroot` | mount namespace |
| --- | --- | --- |
| 改什么 | 只改 `fs_struct` 的 root | 复制整棵挂载树 |
| 碰 `nsproxy` 吗 | 不碰 | 碰（`nsproxy->mnt_ns`） |
| 能看到新 mount 吗 | 不能 | 不能 |
| 能 `..` 逃出去吗 | **能**（受 `MNT_LOCKED` 限制） | 不能 |
| 权限 | `CAP_SYS_CHROOT` | `CAP_SYS_ADMIN` |

「能 `..` 逃出去」是 chroot 的经典漏洞：chroot 之后 `cd ..` 仍然能回到
真正的根目录（除非那些目录被 `MNT_LOCKED` 标记）。
mount namespace 没有这个问题，因为整个挂载树都是新的。

### 17.8.4 mount namespace 的结构体

```c
// fs/mount.h:13-35
struct mnt_namespace {
	struct ns_common	ns;
	struct mount *	root;
	struct {
		struct rb_root	mounts;		 /* Protected by namespace_sem */
		struct rb_node	*mnt_last_node;	 /* last (rightmost) mount in the rbtree */
		struct rb_node	*mnt_first_node; /* first (leftmost) mount in the rbtree */
	};
	struct user_namespace	*user_ns;
	struct ucounts		*ucounts;
	wait_queue_head_t	poll;
	u64			seq_origin; /* Sequence number of origin mount namespace */
	u64 event;
#ifdef CONFIG_FSNOTIFY
	__u32			n_fsnotify_mask;
	struct fsnotify_mark_connector __rcu *n_fsnotify_marks;
#endif
	struct hlist_head	mnt_visible_mounts; /* SB_I_USERNS_VISIBLE mounts */
	unsigned int		nr_mounts; /* # of mounts in the namespace */
	unsigned int		pending_mounts;
	refcount_t		passive; /* number references not pinning @mounts */
	bool			is_anon;
} __randomize_layout;
```

v7.4 里它已经从链表改成了 **rbtree**（`mounts` 那个匿名 struct），
`mnt_last_node`/`mnt_first_node` 是为了快速找到最左和最右。

## 17.9 net namespace：网卡、路由、iptables

net namespace 隔离的是网络栈的全部状态。
它的复制比别的 namespace 复杂，因为网络栈有一大堆 pernet 回调。

```c
// net/core/net_namespace.c:557-607
struct net *copy_net_ns(u64 flags,
			struct user_namespace *user_ns, struct net *old_net)
{
	struct ucounts *ucounts;
	struct net *net;
	int rv;

	if (!(flags & CLONE_NEWNET))
		return get_net(old_net);

	ucounts = inc_net_namespaces(user_ns);
	if (!ucounts)
		return ERR_PTR(-ENOSPC);

	net = net_alloc();
	if (!net) {
		rv = -ENOMEM;
		goto dec_ucounts;
	}

	preinit_net(net, user_ns);
	net->ucounts = ucounts;
	get_user_ns(user_ns);

	rv = ns_common_init(net);
	if (rv)
		goto put_userns_no_common;

	rv = down_read_killable(&pernet_ops_rwsem);
	if (rv < 0)
		goto put_userns;

	rv = setup_net(net);

	up_read(&pernet_ops_rwsem);

	if (rv < 0) {
put_userns:
		ns_common_free(net);
put_userns_no_common:
#ifdef CONFIG_KEYS
		key_remove_domain(net->key_domain);
#endif
		put_user_ns(user_ns);
		net_passive_dec(net);
dec_ucounts:
		dec_net_namespaces(ucounts);
		return ERR_PTR(rv);
	}
	return net;
}
```

五步：

1. `inc_net_namespaces`——加配额计数。
2. `net_alloc()`——分配 `struct net`。
3. `preinit_net(net, user_ns)`——设置 `net->user_ns`，**这个字段决定了权限判定的基准**。
4. `ns_common_init(net)`——初始化公共头。
5. `setup_net(net)`——在 `pernet_ops_rwsem` 读锁下跑一遍所有
   `pernet_operations` 的 `init` 回调。

第 5 步是新 netns 拥有一整套自己的 sysctl 和协议注册的原因。
`pernet_ops_rwsem` 是读锁，所以**多个 netns 可以并行创建**。

`net->user_ns` 很重要：netlink 判权限时用的是

```c
netlink_ns_capable(skb, net->user_ns, CAP_NET_ADMIN)
```

即「在这个 netns 所属的 user namespace 里有没有 `CAP_NET_ADMIN`」。
所以一个 user namespace 里创建的 netns，里面的进程天然有该 netns 的管理权。

## 17.10 user namespace：能力的边界

前面八种 namespace 里，user namespace 最特殊——
**它不改「看到什么」，它改「能做什么」**。

### 17.10.1 capability 绑定在 user ns 上

```c
// kernel/user_namespace.c:45-65
static void set_cred_user_ns(struct cred *cred, struct user_namespace *user_ns)
{
	/* Start with the same capabilities as init but useless for doing
	 * anything as the capabilities are bound to the new user namespace.
	 * The exec securebits grant nothing, they are restrictions the task
	 * placed on itself. Keep them and their locks.
	 */
	cred->securebits = SECUREBITS_DEFAULT |
		(cred->securebits & (SECURE_ALL_UNPRIVILEGED | SECURE_ALL_UNPRIVILEGED << 1));
	cred->cap_inheritable = CAP_EMPTY_SET;
	cred->cap_permitted = CAP_FULL_SET;
	cred->cap_effective = CAP_FULL_SET;
	cred->cap_ambient = CAP_EMPTY_SET;
	cred->cap_bset = CAP_FULL_SET;
#ifdef CONFIG_KEYS
	key_put(cred->request_key_auth);
	cred->request_key_auth = NULL;
#endif
	/* tgcred will be cleared in our caller bc CLONE_THREAD won't be set */
	cred->user_ns = user_ns;
}
```

进入新的 user namespace 后，进程的 capability 集合被重置成「全有」：
`cap_permitted`、`cap_effective`、`cap_bset` 全是 `CAP_FULL_SET`，
而 `cap_inheritable` 和 `cap_ambient` 被清成 `CAP_EMPTY_SET`——
新 user ns 不继承任何环境 capability。

`securebits` 也被重置成 `SECUREBITS_DEFAULT`，但保留了 `SECURE_ALL_UNPRIVILEGED`
那两位。源码注释说得很清楚：exec 相关的 securebits 不授予任何权限，
它们是任务自己给自己加的限制，所以原样留着。

但这个「全有」是**绑定在新 user ns 上的**。
判断能力时必须带上「在哪个 user ns 里」这个上下文：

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

`ns_capable_common` 把 `ns` 传给 LSM 的 `security_capable`。
`ns_capable(ns, cap)` 问的是「**在 ns 这个 user namespace 里**当前进程有没有 cap」。

所以容器里那个 root 的 `CAP_SYS_ADMIN`，
在宿主机的 user namespace 里**一文不值**。

这是容器安全的基石：容器里的 root 和宿主机的 root 不是一回事。

### 17.10.2 创建 user namespace 的几道闸

```c
// kernel/user_namespace.c:87-124
int create_user_ns(struct cred *new)
{
	struct user_namespace *ns, *parent_ns = new->user_ns;
	kuid_t owner = new->euid;
	kgid_t group = new->egid;
	struct ucounts *ucounts;
	int ret, i;

	ret = -ENOSPC;
	if (parent_ns->level > 32)
		goto fail;

	ucounts = inc_user_namespaces(parent_ns, owner);
	if (!ucounts)
		goto fail;

	/*
	 * Verify that we can not violate the policy of which files
	 * may be accessed that is specified by the root directory,
	 * by verifying that the root directory is at the root of the
	 * mount namespace which allows all files to be accessed.
	 */
	ret = -EPERM;
	if (current_chrooted())
		goto fail_dec;

	/* The creator needs a mapping in the parent user namespace
	 * or else we won't be able to reasonably tell userspace who
	 * created a user_namespace.
	 */
	ret = -EPERM;
	if (!kuid_has_mapping(parent_ns, owner) ||
	    !kgid_has_mapping(parent_ns, group))
		goto fail_dec;

	ret = security_create_user_ns(new);
	if (ret < 0)
		goto fail_dec;
```

四道检查：

1. 层级不能超过 32（`parent_ns->level > 32`）。
2. **不能在 chroot 过的进程里创建**（`current_chrooted()`）——
   否则 chroot 就能被用来绕过路径限制。
3. 创建者的 uid/gid **必须在父 user ns 里已经有映射**——
   否则没法在 procfs 里显示「是谁创建的」。
4. 过 LSM 的 `security_create_user_ns`。

第 3 条是 uid 映射表存在的原因：没有映射，进程在 procfs 里就没法被正确标识。

## 17.11 剩下四个小的

### 17.11.1 uts：主机名

```c
// include/linux/uts_namespace.h:11-16
struct uts_namespace {
	struct new_utsname name;
	struct user_namespace *user_ns;
	struct ucounts *ucounts;
	struct ns_common ns;
} __randomize_layout;
```

只有一个 `struct new_utsname`（nodename + domainname）。
复制就是 memcpy：

```c
// kernel/utsname.c:57-62
	ns->ucounts = ucounts;
	down_read(&uts_sem);
	memcpy(&ns->name, &old_ns->name, sizeof(ns->name));
	ns->user_ns = get_user_ns(user_ns);
	up_read(&uts_sem);
	ns_tree_add(ns);
```

### 17.11.2 ipc：SysV IPC 和 POSIX 消息队列

```c
// ipc/namespace.c:110-116
struct ipc_namespace *copy_ipcs(u64 flags,
	struct user_namespace *user_ns, struct ipc_namespace *ns)
{
	if (!(flags & CLONE_NEWIPC))
		return get_ipc_ns(ns);
	return create_ipc_ns(user_ns, ns);
}
```

不带 `CLONE_NEWIPC` 就共享。
`struct ipc_namespace` 里装着 `ids[3]`（sem/mq/msq 三套 id 数组）。

### 17.11.3 time：时钟偏移

```c
// kernel/time/namespace.c:134-141
struct time_namespace *copy_time_ns(u64 flags,
	struct user_namespace *user_ns, struct time_namespace *old_ns)
{
	if (!(flags & CLONE_NEWTIME))
		return get_time_ns(old_ns);

	return clone_time_ns(user_ns, old_ns);
}
```

`struct time_namespace` 只有一个 `struct time_offsets`。
它和 pid namespace 一样有「自己生效」和「给子进程用」两个槽位
（`nsproxy` 里的 `time_ns` 和 `time_ns_for_children`）。

### 17.11.4 cgroup：只改路径视图

```c
// include/linux/cgroup_namespace.h:7-12
struct cgroup_namespace {
	struct ns_common	ns;
	struct user_namespace	*user_ns;
	struct ucounts		*ucounts;
	struct css_set          *root_cset;
};
```

结构体小得可怜，只有一个 `root_cset`。
cgroup namespace **不改资源限制**，只改「看到的路径」：

```c
// kernel/cgroup/cgroup.c:2486-2492
int cgroup_path_ns_locked(struct cgroup *cgrp, char *buf, size_t buflen,
			  struct cgroup_namespace *ns)
{
	struct cgroup *root = cset_cgroup_from_root(ns->root_cset, cgrp->root);

	return kernfs_path_from_node(cgrp->kn, root->kn, buf, buflen);
}
```

`cset_cgroup_from_root(ns->root_cset, cgrp->root)` 算出「相对于本 namespace 根的路径」，
所以容器里 `/proc/self/cgroup` 看到的是 `/` 而不是 `/docker/abc123`。

但真正的限制在 cgroup 控制器里，跟 namespace 一点关系都没有。
第 18 篇会讲那边。

cgroup namespace 还有个「委派边界」的作用：

```c
// kernel/cgroup/cgroup.c:4414-4423
	/*
	 * If namespaces are delegation boundaries, disallow writes to
	 * files in an non-init namespace root from inside the namespace
	 * except for the files explicitly marked delegatable -
	 * eg. cgroup.procs, cgroup.threads and cgroup.subtree_control.
	 */
	if ((cgrp->root->flags & CGRP_ROOT_NS_DELEGATE) &&
	    !(cft->flags & CFTYPE_NS_DELEGATABLE) &&
	    ctx->ns != &init_cgroup_ns && ctx->ns->root_cset->dfl_cgrp == cgrp)
		return -EPERM;
```

开了 `CGRP_ROOT_NS_DELEGATE` 的 cgroup 根，
在非 init 的 cgroup namespace 里只能写那几个被标记成
`CFTYPE_NS_DELEGATABLE` 的文件（`cgroup.procs`、`cgroup.threads`、
`cgroup.subtree_control`）。

## 17.12 怎么观察

### 17.12.1 /proc/<pid>/ns/ 目录

这个目录的条目是一张表：

```c
// fs/proc/namespaces.c:15-40
static const struct proc_ns_operations *const ns_entries[] = {
#ifdef CONFIG_NET_NS
	&netns_operations,
#endif
#ifdef CONFIG_UTS_NS
	&utsns_operations,
#endif
#ifdef CONFIG_IPC_NS
	&ipcns_operations,
#endif
#ifdef CONFIG_PID_NS
	&pidns_operations,
	&pidns_for_children_operations,
#endif
#ifdef CONFIG_USER_NS
	&userns_operations,
#endif
	&mntns_operations,
#ifdef CONFIG_CGROUPS
	&cgroupns_operations,
#endif
#ifdef CONFIG_TIME_NS
	&timens_operations,
	&timens_for_children_operations,
#endif
};
```

一共 10 个条目：`net`、`uts`、`ipc`、`pid`、`pid_for_children`、
`user`、`mnt`、`cgroup`、`time`、`time_for_children`。

每个都是符号链接，`readlink` 出来的那串 `pid:[4026531836]` 是这样生成的：

```c
// fs/nsfs.c:370-383
int ns_get_name(char *buf, size_t size, struct task_struct *task,
			const struct proc_ns_operations *ns_ops)
{
	struct ns_common *ns;
	int res = -ENOENT;
	const char *name;
	ns = ns_ops->get(task);
	if (ns) {
		name = ns_ops->real_ns_name ? : ns_ops->name;
		res = snprintf(buf, size, "%s:[%u]", name, ns->inum);
		ns_ops->put(ns);
	}
	return res;
}
```

格式是 `%s:[%u]`，方括号里是 `ns->inum`。
`real_ns_name` 优先于 `name`——这就是为什么 `pid_for_children`
这个链接显示的是 `pid:[...]` 而不是 `pid_for_children:[...]`。

init namespace 的 inum 是写死的常量：

```c
// include/uapi/linux/nsfs.h:47-60
enum init_ns_ino {
	IPC_NS_INIT_INO		= 0xEFFFFFFFU,
	UTS_NS_INIT_INO		= 0xEFFFFFFEU,
	USER_NS_INIT_INO	= 0xEFFFFFFDU,
	PID_NS_INIT_INO		= 0xEFFFFFFCU,
	CGROUP_NS_INIT_INO	= 0xEFFFFFFBU,
	TIME_NS_INIT_INO	= 0xEFFFFFFAU,
	NET_NS_INIT_INO		= 0xEFFFFFF9U,
	MNT_NS_INIT_INO		= 0xEFFFFFF8U,
#ifdef __KERNEL__
	MNT_NS_ANON_INO		= 0xEFFFFFF7U,
	MNT_NS_INO_SPECIAL_MAX	= MNT_NS_ANON_INO,
#endif
};
```

`0xEFFFFFF8` 到 `0xEFFFFFFF`（十进制 4026531832 到 4026531839）。
非初始 namespace 的 inum 由 `proc_alloc_inum` 分配，从 `0xF0000000`
（4026531840）往上排：

```c
// fs/proc/generic.c:195-214
static DEFINE_IDA(proc_inum_ida);

#define PROC_DYNAMIC_FIRST 0xF0000000U

/*
 * Return an inode number between PROC_DYNAMIC_FIRST and
 * 0xffffffff, or zero on failure.
 */
int proc_alloc_inum(unsigned int *inum)
{
	int i;

	i = ida_alloc_max(&proc_inum_ida, UINT_MAX - PROC_DYNAMIC_FIRST,
			  GFP_KERNEL);
	if (i < 0)
		return i;

	*inum = PROC_DYNAMIC_FIRST + (unsigned int)i;
	return 0;
}
```

这个分配器住在 `fs/proc/generic.c` 里，但**它同时给 procfs 的 inode 和 namespace 的 inum 用**。
`__ns_common_init` 对非初始 namespace 就是调它：

```c
// kernel/nscommon.c:79-86
		ns->inum = inum;
	else
		ret = proc_alloc_inum(&ns->inum);
	if (ret)
		return ret;

	/* Allocate the id before the LSM hook so it can track the namespace by it. */
	__ns_tree_gen_id(ns, ns_id);
```

所以宿主机上 `readlink /proc/self/ns/pid` 看到
`pid:[4026531836]`（= `PID_NS_INIT_INO`），
容器里看到的会是 `402653xxxx` 里更大的那个号。

### 17.12.2 /proc/<pid>/status 里的多层 pid 视图

这是「一个进程多个号」最直接的证据：

```c
// fs/proc/array.c:207-220
#ifdef CONFIG_PID_NS
	seq_puts(m, "\nNStgid:");
	for (g = ns->level; g <= pid->level; g++)
		seq_put_decimal_ull(m, "\t", task_tgid_nr_ns(p, pid->numbers[g].ns));
	seq_puts(m, "\nNSpid:");
	for (g = ns->level; g <= pid->level; g++)
		seq_put_decimal_ull(m, "\t", task_pid_nr_ns(p, pid->numbers[g].ns));
	seq_puts(m, "\nNSpgid:");
	for (g = ns->level; g <= pid->level; g++)
		seq_put_decimal_ull(m, "\t", task_pgrp_nr_ns(p, pid->numbers[g].ns));
	seq_puts(m, "\nNSsid:");
	for (g = ns->level; g <= pid->level; g++)
		seq_put_decimal_ull(m, "\t", task_session_nr_ns(p, pid->numbers[g].ns));
#endif
```

`NSpid:` 那几行从**当前 procfs 实例所在 pid ns 的 level** 一直打到进程自己的 level。
在宿主机上读容器的 `/proc/<pid>/status`，会看到好几个号：

```
NSpid:  4242    1    7
```

依次是宿主、容器、再往里一层的号。

### 17.12.3 listns(2)：v7.4 新增的枚举接口

这棵树新增了一个系统调用：

```c
// kernel/nstree.c:751-780
SYSCALL_DEFINE4(listns, const struct ns_id_req __user *, req,
		u64 __user *, ns_ids, size_t, nr_ns_ids, unsigned int, flags)
{
	struct klistns klns __free(klistns_free) = {};
	const size_t maxcount = 1000000;
	struct ns_id_req kreq;
	ssize_t ret;

	if (flags)
		return -EINVAL;

	if (unlikely(nr_ns_ids > maxcount))
		return -EOVERFLOW;

	if (!access_ok(ns_ids, nr_ns_ids * sizeof(*ns_ids)))
		return -EFAULT;

	ret = copy_ns_id_req(req, &kreq);
	if (ret)
		return ret;

	ret = prepare_klistns(&klns, &kreq, ns_ids, nr_ns_ids);
	if (ret)
		return ret;

	if (kreq.user_ns_id)
		return do_listns_userns(&klns);

	return do_listns(&klns);
}
```

`listns` 按条件枚举系统里现存的 namespace，返回它们的 64 位 `ns_id`。
util-linux 的 `lsns` 就建立在这个接口上（再加上读 `/proc/<pid>/ns/*`）。

注意 `ns_id` 和 `inum` 是**两套编号**：
`inum` 是 procfs/nfs 用的 inode 号（32 位，会回收），
`ns_id` 是 namespace 树里的稳定 64 位标识。

### 17.12.4 lsns 和 nsenter 在用户态

这两个工具**不在内核树里**——它们是 util-linux 的用户态程序：

- `lsns` 走 `listns(2)` + 读 `/proc/<pid>/ns/*`；
- `nsenter` 走 `setns(2)`，fd 是从 `/proc/<pid>/ns/<type>` 打开的。

## 17.13 namespace 给不了什么

这一节是本篇最重要的一节。

namespace 解决的是**「看到什么」**。它解决不了**「用多少」**。

| 需求 | namespace 给得了吗 | 谁来给 |
| --- | --- | --- |
| 看到不同的 PID | 能 | `kernel/pid.c:alloc_pid` |
| 不同的 hostname | 能 | `kernel/utsname.c:clone_uts_ns` |
| 不同的挂载视图 | 能 | `fs/namespace.c:copy_mnt_ns` |
| 不同的网卡/路由 | 能 | `net/core/net_namespace.c:copy_net_ns` |
| 不同的 SysV IPC | 能 | `ipc/namespace.c:copy_ipcs` |
| 不同的时钟偏移 | 能 | `kernel/time/namespace.c:time_namespace` |
| **CPU 上限** | **不能** | cgroup 的 cpu 控制器 |
| **内存上限** | **不能** | cgroup 的 memory 控制器 |
| **IO 上限** | **不能** | cgroup 的 io 控制器 |
| **进程数上限** | **不能** | cgroup 的 pids 控制器 |
| **文件系统配额** | **不能** | cgroup + LSM |
| **权限/身份** | 不能单独给 | user ns + capability |

一句话总结：**namespace 管「看得见什么」，cgroup 管「能用多少」**。

容器需要两者配合才能真正成为一个隔离单元。
只做 namespace 不做 cgroup，容器里的进程照样能吃光宿主机所有内存。

## 17.14 动手

### 17.14.1 看自己处在哪些 namespace 里

```bash
# 列出当前 shell 的所有 namespace
ls -l /proc/self/ns/

# 输出形如
# lrwxrwxrwx 1 root root 0 Dec  7 03:10 mnt -> mnt:[4026531841]
# lrwxrwxrwx 1 root root 0 Dec  7 03:10 net -> net:[4026531992]
# lrwxrwxrwx 1 root root 0 Dec  7 03:10 pid -> pid:[4026531836]
```

对比两个进程的 namespace，inode 号不同的就是不在同一个 namespace 里：

```bash
# 找出和当前 shell 不共享 pid namespace 的进程
for p in /proc/[0-9]*; do
    a=$(readlink /proc/self/ns/pid)
    b=$(readlink $p/ns/pid 2>/dev/null) || continue
    [ "$a" != "$b" ] && echo "$p $(cat $p/comm 2>/dev/null)"
done
```

### 17.14.2 亲手造一个 namespace

```bash
# unshare 一个 pid namespace，然后在里面跑 ps
unshare --pid --fork --mount-proc ps aux

# 里面看到的 pid 全是从 1 开始的
# 退出后宿主机上的进程号不变
```

用 `unshare` 直接建一个 mount namespace 并在里面挂载：

```bash
# 在新 mount namespace 里挂一个 tmpfs，退出后宿主看不到
unshare -m sh -c 'mount -t tmpfs none /mnt && touch /mnt/only-here && ls /mnt'

# 宿主上 /mnt 里没有 only-here
ls /mnt
```

### 17.14.3 用 strace 看 unshare

```bash
strace -e trace=unshare,setns,clone,clone3 unshare --pid --fork --mount-proc true
```

输出里能看到 `unshare(CLONE_NEWPID|CLONE_FS)`，
以及内核在内部把 `CLONE_FS` 补进去。

### 17.14.4 setns：钻进别人的 namespace

```bash
# 进到某个进程的 pid namespace
nsenter -t <pid> -p -m -- ps aux

# 只进 mount namespace
nsenter -t <pid> -m -- ls /proc/self/ns
```

`nsenter` 打开 `/proc/<pid>/ns/<type>` 得到 fd，
再调 `setns(fd, 0)`——这正是 17.6 讲的那条路径。

### 17.14.5 写个小程序验证 pid 号

```c
/* nsdemo.c —— 编译：gcc -o nsdemo nsdemo.c */
#include <stdio.h>
#include <sched.h>
#include <unistd.h>
#include <sys/wait.h>

int main(void)
{
	pid_t p = fork();

	if (p == 0) {
		/* 子进程：新建一个 pid namespace */
		if (unshare(CLONE_NEWPID) < 0) {
			perror("unshare");
			return 1;
		}
		/* 注意：unshare(CLONE_NEWPID) 之后，本进程的 pid 不变，
		 * 变的是它未来的子进程。所以还要再 fork 一次。 */
		pid_t c = fork();
		if (c == 0) {
			printf("孙进程：我在新 pid ns 里的号是 %d\n", getpid());
			return 0;
		}
		waitpid(c, NULL, 0);
		return 0;
	}
	waitpid(p, NULL, 0);
	return 0;
}
```

跑起来：

```bash
./nsdemo
```

宿主机上 `ps` 能看到那个孙进程的号是几千号，
但它自己打印出来的是 `1`。

## 17.15 小结与落点

| 落点 | 一句话 |
| --- | --- |
| `nsproxy` | 一组 namespace 指针；线程组共享一份，换任何一个就整体复制 |
| `ns_common` | 所有 namespace 的公共头；带 `inum`、`ns_id` 和两级引用计数 |
| `proc_ns_operations` | 八种 namespace 的统一 vtable，`.install` 是 `setns` 的落点 |
| `copy_namespaces` | 不带 `CLONE_NEW*` 就共享；带了就要求 `CAP_SYS_ADMIN` |
| `create_new_namespaces` | 固定顺序 mnt→uts→ipc→pid→cgroup→net→time，失败逆序回滚 |
| `unshare` | 造一套新的；`CLONE_NEWNS` 强制连带 `CLONE_FS` |
| `setns` | prepare → validate → commit 三段；validate 阶段必须查完所有权限 |
| `pid ns` | `struct pid.numbers[]` 一层一个槽位；每层第一个进程必须是 1 号 |
| `mount ns` | `copy_tree` 逐个复制 mount，super_block 和 inode 共享 |
| `net ns` | `setup_net` 在 pernet 读锁下跑全部 pernet init 回调 |
| `user ns` | capability 绑定在 user ns 上；容器里的 root 不是宿主的 root |
| `chroot` | 只改 `fs_struct`，能 `..` 逃出去，不是 namespace |
| 边界 | namespace 管「看得见什么」，cgroup 管「能用多少」 |

三条容易记错的：

- **`setns` 改不了自己的 pid 号**，只能改 `pid_ns_for_children`（给子进程用的）。
- **mount namespace 和 chroot 不是一回事**：前者复制整棵树，后者只改一个指针。
- **user namespace 里的 `CAP_SYS_ADMIN` 在宿主机无效**——
  判能力时永远要带上「在哪个 user ns 里」。

## 17.16 v7.4 相对老文章的改动

这棵树把 namespace 栈重构过，老文章里的很多符号**已经不存在**。
逐条对照：

| 老版本的名字 | v7.4 实际 | 位置 |
| --- | --- | --- |
| `struct namespace` | `struct ns_common` | `include/linux/ns/ns_common_types.h:ns_common` |
| `install_namespaces` | `validate_ns` + `ns->ops->install` | `kernel/nsproxy.c:validate_ns` |
| `move_task_namespaces` | `switch_task_namespaces` | `kernel/nsproxy.c:switch_task_namespaces` |
| `nsget` | `ns_ref_get` / `__ns_ref_get` | `include/linux/ns_common.h:__ns_ref_get` |
| `copy_uts_ns` | `copy_utsname`（内部另有 `clone_uts_ns`） | `kernel/utsname.c:dec_uts_namespaces` |
| `copy_ipc_ns` | `copy_ipcs` | `ipc/namespace.c:dec_ipc_namespaces` |
| `clone_nsproxy` | `create_nsproxy` | `kernel/nsproxy.c:nsproxy` |
| `pid_for_task` | `find_task_by_pid_ns` / `get_task_pid` | `kernel/pid.c` |
| `struct mnt_namespace` 用链表 | 改成 rbtree | `fs/mount.h:mnt_namespace` |
| `fs/proc/net.c` | `fs/proc/proc_net.c` | — |
| `ipc/ipc_namespace.c` | `ipc/namespace.c` | — |
| `kernel/time_namespace.c` | `kernel/time/namespace.c` | — |

还多出来的新东西：

- `ns_id`——namespace 的 64 位稳定标识。
- `listns(2)`——枚举 namespace 的系统调用（`kernel/nstree.c:SYSCALL_DEFINE4`）。
- `ns_tree`——把所有 namespace 串成一棵全局树。
- `__ns_ref_active`——第二级引用计数，区分「内存里还在」和「还有人在用」。

另外 `struct ns_common` 从 `include/linux/ns_common.h` 挪到了
`include/linux/ns/ns_common_types.h`，`include/linux/ns_common.h` 里现在只剩宏和 inline。

## 17.17 下一章

namespace 读完了。它管的是「**看得见什么**」。

但一个容器要真的有用，还得管住「**能用多少**」：
CPU 用几个核、内存占多少、磁盘 IO 打多快、能开多少进程、
能创建多少个 cgroup。这些 namespace 一个都管不了。

那是 **cgroup** 的活儿。

下一篇：[18 cgroup：容器怎么给自己一套配额](./18-cgroup-容器怎么给自己一套配额.md)
