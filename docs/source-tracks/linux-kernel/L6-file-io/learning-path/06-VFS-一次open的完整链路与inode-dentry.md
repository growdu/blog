---
description: "一次 openat 从系统调用入口到 struct file 落地，要穿过哪些函数与结构体？本文按 v7.4 源码树拆开 VFS 的六个核心结构体、路径解析的快慢两段、dentry 缓存、super_block 与挂载、fd 表、权限与打开标志，行号可逐条核对。"
---

# VFS：一次 `open` 的完整链路与 inode/dentry

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：六个核心结构体（file / inode / dentry / super_block / file_operations / path+nameidata）各自负责什么；路径解析怎么分成 RCU 快路径与 ref-walk 慢路径；dentry 缓存为什么让第二次 open 变快、硬链接为什么一个 inode 对应多个 dentry；super_block 怎么实例化、挂载点怎么进命名空间的 mount tree；fd 表在哪、怎么扩容；`may_open` / `inode_permission` 与 LSM hook 的落点；以及 strace、GDB、`/proc/<pid>/fdinfo` 三种动手手段。 | 2026-12-06 |

> 目标：把「一次 open 到底发生了什么」拆到函数与结构体字段这一层。读完你应该能回答：
> 路径字符串在哪一步被切成一段段「目录项」，又在哪一步被哈希进 dcache？
> 为什么第二次 open 同一个文件快得多 —— 快在哪个函数？
> `open` 返回的那个整数到底存在哪张表里，这张表挂在什么结构体上？
> 硬链接为什么能让两个不同路径指向同一个文件 —— dentry 和 inode 是什么关系？
> `O_APPEND` 和 `O_TRUNC` 是在哪一步真正生效的？
>
> 本文所有行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`，
> `git describe` 为 `v7.4-rc3-149-g666539eecdf4`）。
> 上一章讲调度；这一章进入文件系统。

## 6.1 全景：一次 open 从用户态走到文件系统

先把整条路铺开，再逐段拆。整条链分两张图看：第一张从用户态走到 `path_openat`，
第二张是 `path_openat` 内部从查 inode 一路到把 fd 返回给用户态。

```mermaid
flowchart TD
    A["用户态 openat()<br/>libc → syscall 指令"] --> B["__x64_sys_openat<br/>fs/open.c:1460"]
    B --> C["do_sys_open → do_sys_openat2<br/>fs/open.c:1446 / fs/open.c:1434"]
    C --> D["build_open_flags<br/>fs/open.c:1227"]
    D --> E["getname_flags：拷成 struct filename<br/>fs/namei.c:228"]
    E --> F["do_file_open<br/>fs/namei.c:5035"]
    F --> G["path_openat<br/>fs/namei.c:4996"]
```

进了 `path_openat` 之后，路分成「查 inode」和「造 file」两支：

```mermaid
flowchart TD
    G["path_openat<br/>fs/namei.c:4996"]
    G --> H["path_init + link_path_walk<br/>fs/namei.c:2683 / fs/namei.c:2584"]
    H --> I["lookup_fast：RCU 快速查 dcache<br/>fs/namei.c:1849"]
    H --> J["lookup_open → d_alloc_parallel → i_op->lookup<br/>fs/namei.c:4437 / fs/namei.c:4479"]
    G --> K["do_open<br/>fs/namei.c:4796"]
    K --> L["may_open → inode_permission<br/>fs/namei.c:4237 / fs/namei.c:628"]
    L --> M["vfs_open_consume → do_dentry_open<br/>fs/open.c:1124 / fs/open.c:939"]
    M --> N["f_op->open 或 i_op->atomic_open<br/>ext4 等具体文件系统"]
    M --> O["FD_ADD：分配 fd、装进 fd 表<br/>include/linux/file.h:220 / fs/file.c:646"]
    O --> P["返回 fd 给用户态"]
```

这两张图里有三个岔口值得先记住：

| 岔口 | 位置 | 分什么 |
| --- | --- | --- |
| RCU 路径 / ref-walk 路径 | `do_file_open`（`fs/namei.c:do_file_open`） | 第一次用 `LOOKUP_RCU` 试，走不动就退回非 RCU 重来 |
| dcache 命中 / 未命中 | `open_last_lookups`（`fs/namei.c:open_last_lookups`） | 命中走 `lookup_fast_for_open`，未命中才走 `lookup_open` 去问文件系统 |
| 已存在 / 要新建 | `lookup_open`（`fs/namei.c:lookup_open`） | 有 `O_CREAT` 且文件不存在时交给 `i_op->atomic_open` 或 `create` |

**一句话概括整条链**：用户态给的只是一段路径字符串和一个标志位；内核把它切成一段段名字，
一段段名字去 dcache 里查（查不到就问具体文件系统），最终落成一个 `struct inode`；
然后 VFS 拿这个 inode 造出一个 `struct file`，再把这个 file 装进本进程的 fd 表，
把 fd 号返回给用户态。

**路径解析解决「哪个 inode」，file 构造解决「怎么用它」，fd 表解决「用户态怎么再找到它」。**

> **注意**：老文章里 `open` 的入口常写成 `do_filp_open()`，这棵树里**没有这个函数**。
> 现在是 `do_file_open()`（`fs/namei.c:do_file_open`）和 `do_file_open_root()`（`fs/namei.c:do_file_open_root`）。
> 改名只发生在函数名上：**函数体里的局部变量还叫 `filp`**（`do_file_open`），
> `struct file` 本身也还是 `struct file`（`include/linux/fs.h:file`）——
> 这是一次「去掉 `filp` 缩写」的局部改名，不是类型体系的重构。

## 6.2 六个核心结构体

VFS 的复杂度几乎全部来自「一个路径要同时表达三件事」：
**名字是什么**（dentry）、**这个东西是什么**（inode）、**这次打开怎么用它**（file）。
把这三个拆开之后，剩下三个结构体分别负责「挂载点与文件系统」（super_block + path）、
「具体怎么读写」（file_operations）和「解析过程的状态」（nameidata）。

### 6.2.1 `struct path`：路径 = 挂载点 + 目录项

`struct path` 只有两个字段，是整棵 VFS 里最小的结构体，也是「路径」这个概念的正式定义：

```c
// include/linux/path.h:8-11
struct path {
	struct vfsmount *mnt;
	struct dentry *dentry;
} __randomize_layout;
```

`mnt` 指向 `struct vfsmount`（挂载点），`dentry` 指向 `struct dentry`（目录项）。
两者必须**成对**出现 —— 同一个 dentry 在不同挂载点上可见性可以不同，
所以内核从不单独传一个 dentry 表示「路径」，一律传 `struct path`。
`f_path`、`nd->path`、`nd->root` 全是这个二元组。

`struct vfsmount`（`include/linux/mount.h:vfsmount`）也只有四个字段：

根 dentry、所属 super_block、标志位，以及 `mnt_idmap` —— 后者是这棵树里
idmapped mount 的载体，权限检查时一路传下去的 `const struct mnt_idmap *idmap`
就是从 `mnt_idmap()`（`include/linux/mount.h:mnt_idmap`）取出来的。

### 6.2.2 `struct file`：一次打开的「会话状态」

`struct file`（`include/linux/fs.h:file`）代表**一次打开**。同一个文件被打开两次，
就有两个 `struct file`，各有各的 `f_pos`（读写位置）、`f_flags`、`f_op`。

```c
// include/linux/fs.h:1258-1280
struct file {
	spinlock_t			f_lock;
	fmode_t				f_mode;
	const struct file_operations	*f_op;
	struct address_space		*f_mapping;
	void				*private_data;
	struct inode			*f_inode;
	unsigned int			f_flags;
	unsigned int			f_iocb_flags;
	const struct cred		*f_cred;
	struct fown_struct		*f_owner;
	/* --- cacheline 1 boundary (64 bytes) --- */
	union {
		const struct path	f_path;
		struct path		__f_path;
	};
	union {
		/* regular files (with FMODE_ATOMIC_POS) and directories */
		struct mutex		f_pos_lock;
		/* pipes */
		u64			f_pipe;
	};
	loff_t				f_pos;
```

几个关键字段：

| 字段 | 位置 | 是什么 |
| --- | --- | --- |
| `f_path` | `include/linux/fs.h:f_path` | 这个 file 对应的 `struct path`（挂载点 + dentry） |
| `f_inode` | `include/linux/fs.h:f_inode` | 指向 `struct inode` |
| `f_op` | `include/linux/fs.h:f_op` | 指向 `struct file_operations` |
| `f_mode` | `include/linux/fs.h:f_mode` | `FMODE_READ` / `FMODE_WRITE` / `FMODE_OPENED` 等状态位 |
| `f_flags` | `include/linux/fs.h:f_flags` | 用户传的 `O_*` 标志 |
| `f_iocb_flags` | `include/linux/fs.h:f_iocb_flags` | 派生标志（`IOCB_APPEND` / `IOCB_DIRECT` 等），见 6.7 |
| `f_pos` | `include/linux/fs.h:f_pos` | 当前读写偏移 |
| `f_ref` | `include/linux/fs.h:f_ref` | 引用计数（`file_ref_t`） |

`f_path` 与 `f_inode` **不是冗余**：`f_path.dentry->d_inode` 是「通过这条路径看到的 inode」，
`f_inode` 是「打开那一刻拿到的 inode」。

`file_dentry()`（`include/linux/fs.h:file_dentry`）
里直接 `WARN_ON_ONCE` 断言两者一致 —— overlayfs 当年用「假路径」把两者拆开，
那套 hack 已被内核判为「不该存在」。

### 6.2.3 `struct inode`：文件系统里的那个「文件本体」

`struct inode`（`include/linux/fs.h:inode`）是**文件本体**：权限、大小、时间戳、链接数、
所在文件系统，以及一整套操作回调。它最要紧的字段：

| 字段 | 位置 | 是什么 |
| --- | --- | --- |
| `i_mode` | `include/linux/fs.h:i_mode` | 类型 + 权限位（`S_IFREG` / `S_IFDIR` …） |
| `i_uid` / `i_gid` | `include/linux/fs.h:i_uid` | 属主与属组 |
| `i_op` | `include/linux/fs.h:i_op` | `struct inode_operations`：查找、创建、改属性 |
| `i_sb` | `include/linux/fs.h:i_sb` | 所属 `struct super_block` |
| `i_mapping` | `include/linux/fs.h:i_mapping` | 页缓存（下一章的主题） |
| `i_ino` | `include/linux/fs.h:i_ino` | inode 号（同一文件系统内唯一） |
| `i_nlink` | `include/linux/fs.h:i_nlink` | 硬链接数 |
| `i_size` | `include/linux/fs.h:i_size` | 文件大小 |
| `i_hash` | `include/linux/fs.h:i_hash` | 挂进 inode 哈希表，供 `find_inode` 查找 |
| `i_fop` | `include/linux/fs.h:i_fop` | 这个 inode 用哪套 `file_operations` |

`i_fop` 是从 `i_op->default_file_ops` 挪过来的（`include/linux/fs.h:inode` 的注释还留着旧名）。
它决定了「这个 inode 被 open 之后，`f_op` 会指向哪张函数表」。

### 6.2.4 `struct dentry`：名字与 inode 的绑定

`struct dentry`（`include/linux/dcache.h:dentry`）是「**某个目录下的某个名字**」：

```c
// include/linux/dcache.h:93-112
struct dentry {
	/* RCU lookup touched fields */
	unsigned int d_flags;		/* protected by d_lock */
	seqcount_spinlock_t d_seq;	/* per dentry seqlock */
	struct hlist_bl_node d_hash;	/* lookup hash list */
	struct dentry *d_parent;	/* parent directory */
	union {
	struct qstr __d_name;		/* for use ONLY in fs/dcache.c */
	const struct qstr d_name;
	};
	struct inode *d_inode;		/* Where the name belongs to - NULL is
					 * negative */
	union shortname_store d_shortname;
	/* --- cacheline 1 boundary (64 bytes) was 32 bytes ago --- */

	/* Ref lookup also touches following */
	const struct dentry_operations *d_op;
	struct super_block *d_sb;	/* The root of the dentry tree */
	unsigned long d_time;		/* used by d_revalidate */
	void *d_fsdata;			/* fs-specific data */
```

| 字段 | 位置 | 是什么 |
| --- | --- | --- |
| `d_parent` | `include/linux/dcache.h:d_parent` | 父目录的 dentry |
| `d_name` | `include/linux/dcache.h:d_name` | 名字（`struct qstr`：长度 + 哈希 + 指针） |
| `d_inode` | `include/linux/dcache.h:d_inode` | 指向 inode；**为 NULL 表示这是个负 dentry** |
| `d_hash` | `include/linux/dcache.h:d_hash` | 挂进 dcache 哈希桶 |
| `d_seq` | `include/linux/dcache.h:d_seq` | seqlock，RCU 路径读 dentry 时用它做一致性校验 |
| `d_op` | `include/linux/dcache.h:d_op` | 这套 dentry 的操作回调（`d_revalidate` 等） |
| `d_sb` | `include/linux/dcache.h:d_sb` | 所属 super_block |
| `d_lockref` | `include/linux/dcache.h:d_lockref` | 锁 + 引用计数 |
| `d_alias` | `include/linux/dcache.h:d_alias` | inode 的别名链表（硬链接在这里串起来） |

**dentry 与 inode 是多对一。** 一个 inode 可以有多个 dentry —— 这正是硬链接的机制：
`/usr/bin/gcc` 和 `/usr/bin/cc` 是两个不同的 dentry（名字不同），
但指向同一个 inode（`i_ino` 相同、`i_nlink` 为 2）。

反过来，**一个 dentry 只能指向一个 inode**。
所以「按路径找文件」和「按 inode 认文件」是两件事：前者走 dcache，后者走 inode 哈希表。

「负 dentry」（`d_inode == NULL`）是「查过、确认不存在」的缓存。
它避免了「每次 open 一个不存在的文件都去问磁盘」，
但也带来一个坑：负 dentry 的存在不代表文件永远不存在，
所以 NFS 这类网络文件系统要用 `d_revalidate` 确认它是否仍然有效（见 6.4）。

### 6.2.5 `struct super_block`：一个文件系统的实例

`struct super_block`（`include/linux/fs/super_types.h:super_block`）代表「某个文件系统的某个实例」。
挂载一个分区就有一个 super_block；同一文件系统类型挂两次（bind mount 或挂两个分区），
就有两个。

```c
// include/linux/fs/super_types.h:142-165
struct super_block {
	struct list_head			s_list;		/* Keep this first */
	dev_t					s_dev;		/* search index; _not_ kdev_t */
	struct super_dev			s_super_dev;	/* claim on s_dev */
	unsigned char				s_blocksize_bits;
	unsigned long				s_blocksize;
	loff_t					s_maxbytes;	/* Max file size */
	struct file_system_type			*s_type;
	const struct super_operations		*s_op;
	const struct dquot_operations		*dq_op;
	const struct quotactl_ops		*s_qcop;
	const struct export_operations		*s_export_op;
	unsigned long				s_flags;
	unsigned long				s_iflags;	/* internal SB_I_* flags */
	unsigned long				s_magic;
	struct dentry				*s_root;
	struct rw_semaphore			s_umount;
	refcount_t				s_passive;
	atomic_t				s_active;
#ifdef CONFIG_SECURITY
	void					*s_security;
#endif
	const struct xattr_handler		*const *s_xattr;
#ifdef CONFIG_FS_ENCRYPTION
```

| 字段 | 位置 | 是什么 |
| --- | --- | --- |
| `s_type` | `include/linux/fs/super_types.h:s_type` | `struct file_system_type`（ext4、tmpfs …） |
| `s_op` | `include/linux/fs/super_types.h:s_op` | `struct super_operations`（挂载、卸载、statfs 等） |
| `s_root` | `include/linux/fs/super_types.h:s_root` | 这个 super_block 的根 dentry |
| `s_flags` | `include/linux/fs/super_types.h:s_flags` | `SB_RDONLY` / `SB_ACTIVE` / `SB_BORN` 等状态位 |
| `s_umount` | `include/linux/fs/super_types.h:s_umount` | 卸载锁 |
| `s_bdev` | `include/linux/fs/super_types.h:s_bdev` | 底层块设备（内存文件系统为 NULL） |

### 6.2.6 `struct file_operations`：具体文件系统怎么读写

VFS 不认识 ext4，也不认识 tmpfs。它只认识这张函数表（`include/linux/fs.h:file_operations`）：

| 回调 | 位置 | 干什么 |
| --- | --- | --- |
| `->open` | `include/linux/fs.h:open` | open 时文件系统唯一能插手的地方：设备初始化、pipe 准备 |
| `->read` / `->read_iter` | `include/linux/fs.h:read`、`include/linux/fs.h:read_iter` | 读路径 |
| `->write` / `->write_iter` | `include/linux/fs.h:write`、`include/linux/fs.h:write_iter` | 写路径（L2-architecture 的 [§1.6](../../L2-architecture/learning-path/01-整体架构与一次系统调用的完整链路.md) 与 §1.11 讲过 write 的完整链路与调用链表） |
| `->iterate_shared` | `include/linux/fs.h:iterate_shared` | 目录遍历（`readdir`） |
| `->mmap` | `include/linux/fs.h:mmap` | 建立映射 |
| `->flush` / `->release` | `include/linux/fs.h:flush`、`include/linux/fs.h:release` | close 时收尾 |
| `->show_fdinfo` | `include/linux/fs.h:show_fdinfo` | 决定 `/proc/<pid>/fdinfo` 里多出来的几行 |

`struct inode_operations`（`include/linux/fs.h:inode_operations`）是另一张表，管的是「目录项与 inode 的转换」：

`->lookup`（`include/linux/fs.h:inode_operations`）问文件系统「这个目录里有没有这个名字」，
`->get_link`（`inode_operations`）读符号链接的目标，
`->atomic_open`（`inode_operations`）把「查找 + 创建 + 打开」合成一次原子操作。

> **注意**：这棵树里 `struct file_operations` 开头多了一个 `fop_flags_t fop_flags`
> （`include/linux/fs.h:file_operations`），用 `FOP_*` 常量（`include/linux/fs.h:FOP_BUFFER_RASYNC` 起）
> 声明「支持异步 buffered 读」「支持同步缺页」这类能力。
> 老文章里 `struct file_operations` 的第一个字段是 `owner`（模块引用），
> 现在 `owner` 还在（`file_operations`），但后面插了 `fop_flags`。

### 6.2.7 `struct nameidata`：路径解析的状态机

路径解析的状态放在 `struct nameidata`（`fs/namei.c:nameidata`）。注意它**定义在 .c 文件里**
（不是头文件），因为它是 VFS 内部的私有结构。

```c
// fs/namei.c:734-757
struct nameidata {
	struct path	path;
	struct qstr	last;
	struct path	root;
	struct inode	*inode; /* path.dentry.d_inode */
	unsigned int	flags, state;
	unsigned	seq, next_seq, m_seq, r_seq;
	enum last_type	last_type;
	unsigned	depth;
	int		total_link_count;
	struct saved {
		struct path link;
		struct delayed_call done;
		const char *name;
		unsigned seq;
	} *stack, internal[EMBEDDED_LEVELS];
	struct filename	*name;
	const char *pathname;
	struct nameidata *saved;
	unsigned	root_seq;
	int		dfd;
	vfsuid_t	dir_vfsuid;
	umode_t		dir_mode;
} __randomize_layout;
```

| 字段 | 位置 | 是什么 |
| --- | --- | --- |
| `path` | `fs/namei.c:path` | 当前的挂载点 + 目录项 |
| `last` | `fs/namei.c:last` | 当前正在处理的这一段名字（长度 + 哈希 + 指针） |
| `root` | `fs/namei.c:root` | 路径起点（`openat2` 的 `RESOLVE_IN_ROOT` 用它） |
| `inode` | `fs/namei.c:inode` | `path.dentry.d_inode` 的缓存，省一次解引用 |
| `flags` | `fs/namei.c:nameidata` | `LOOKUP_*` 标志位 |
| `stack` | 同上 | 符号链接展开时的栈（深度上限 `MAXSYMLINKS` = 40） |
| `total_link_count` | `fs/namei.c:total_link_count` | 一共跟了多少个符号链接 |
| `dfd` | `fs/namei.c:dfd` | `openat` 的第一个参数（目录 fd） |

`nd->last` 的类型值得注意：它现在是 `struct qstr`（**长度 + 哈希 + 名字指针**），
不是「一段还没切开的字符串」。

也就是说，**路径字符串是在 `link_path_walk` 里被逐段切开的**，
每切一段就立刻算出它的哈希值填进 `nd->last` —— 后面的 dcache 查询直接用这个哈希，
不用重新扫一遍字符串。这是「第二次 open 快得多」的第一层原因（见 6.4）。

## 6.3 路径解析：一次 open 分成几段

路径解析的主循环在 `link_path_walk`（`fs/namei.c:link_path_walk`），
它做的事情可以概括成「切一段 → 查一段 → 跳一段」：

```c
// fs/namei.c:2584-2680
static int link_path_walk(const char *name, struct nameidata *nd)
{
	int depth = 0; // depth <= nd->depth
	int err;

	nd->last_type = LAST_ROOT;
	nd->flags |= LOOKUP_PARENT;
	if (IS_ERR(name))
		return PTR_ERR(name);
	if (*name == '/') {
		do {
			name++;
		} while (unlikely(*name == '/'));
	}
	if (unlikely(!*name)) {
		nd->dir_mode = 0; // short-circuit the 'hardening' idiocy
		return 0;
	}

	/* At this point we know we have a real path component. */
	for(;;) {
		const struct mnt_idmap *idmap;
		const char *link;
		unsigned long lastword;

		idmap = mnt_idmap(nd->path.mnt);
		err = may_lookup(idmap, nd);
		if (unlikely(err))
			return err;

		nd->last.name = name;
		name = hash_name(nd, name, &lastword);

		switch(lastword) {
		case LAST_WORD_IS_DOTDOT:
			nd->last_type = LAST_DOTDOT;
			nd->state |= ND_JUMPED;
			break;

		case LAST_WORD_IS_DOT:
			nd->last_type = LAST_DOT;
			break;

		default:
			nd->last_type = LAST_NORM;
			nd->state &= ~ND_JUMPED;

			struct dentry *parent = nd->path.dentry;
			if (unlikely(parent->d_flags & DCACHE_OP_HASH)) {
				err = parent->d_op->d_hash(parent, &nd->last);
				if (err < 0)
					return err;
			}
		}

		if (!*name)
			goto OK;
		/*
		 * If it wasn't NUL, we know it was '/'. Skip that
		 * slash, and continue until no more slashes.
		 */
		do {
			name++;
		} while (unlikely(*name == '/'));
		if (unlikely(!*name)) {
OK:
			/* pathname or trailing symlink, done */
			if (likely(!depth)) {
				nd->dir_vfsuid = i_uid_into_vfsuid(idmap, nd->inode);
				nd->dir_mode = nd->inode->i_mode;
				nd->flags &= ~LOOKUP_PARENT;
				return 0;
			}
			/* last component of nested symlink */
			name = nd->stack[--depth].name;
			link = walk_component(nd, 0);
		} else {
			/* not the last component */
			link = walk_component(nd, WALK_MORE);
		}
		if (unlikely(link)) {
			if (IS_ERR(link))
				return PTR_ERR(link);
			/* a symlink to follow */
			nd->stack[depth++].name = name;
			name = link;
			continue;
		}
		if (unlikely(!d_can_lookup(nd->path.dentry))) {
			if (nd->flags & LOOKUP_RCU) {
				if (!try_to_unlazy(nd))
					return -ECHILD;
			}
			return -ENOTDIR;
		}
	}
}
```

逐句看：

1. **`may_lookup(idmap, nd)`**（`fs/namei.c:may_lookup`）——检查当前目录有没有 `+x` 权限。
   没有执行权限，连「列出里面有什么」都不允许，更别说往下走。
2. **`hash_name(nd, name, &lastword)`**（`fs/namei.c:hash_name`）——把路径切出一段，
   同时算出长度和哈希，填进 `nd->last`，顺带识别 `.` 与 `..`。
   **这一步就是「路径字符串被切成 dentry 名」的确切位置。**

   ```c
   // fs/namei.c:2470-2482
   	a = load_unaligned_zeropad(name);
   	b = a ^ REPEAT_BYTE('/');
   	if (has_zero(a, &adata, &constants) | has_zero(b, &bdata, &constants)) {
   		adata = prep_zero_mask(a, adata, &constants);
   		bdata = prep_zero_mask(b, bdata, &constants);
   		mask = create_zero_mask(adata | bdata);
   		a &= zero_bytemask(mask);
   		*lastword = a;
   		len = find_zero(mask);
   		nd->last.hash = fold_hash(a, y);
   		nd->last.len = len;
   		return name + len;
   	}
   ```

   一次按机器字长读 8 个字节（`load_unaligned_zeropad`），用位技巧同时找出
   「串尾的 NUL」和「路径分隔符 `/`」的位置（`has_zero` / `find_zero`），
   一趟就切出一段的名字，**哈希也在同一趟里算完**（`fold_hash`）。
   这就是为什么路径解析本身不是瓶颈：**切名字和算哈希是一次操作，不是一遍字符串扫描。**

3. **`walk_component(nd, WALK_MORE)`**（`fs/namei.c:walk_component`）——拿这一段名字去 dcache 里查。
4. 查出来的是符号链接，就**把链接目标压进 `nd->stack`，从目标重新开始**，
   最多跟 40 层（`include/linux/namei.h:MAXSYMLINKS`）。

`path_openat`（`fs/namei.c:path_openat`）是这段流程的总调度：

```c
// fs/namei.c:4996-5033
static struct file *path_openat(struct nameidata *nd,
			const struct open_flags *op, unsigned flags)
{
	struct file *file;
	int error;

	file = alloc_empty_file(op->open_flag, current_cred());
	if (IS_ERR(file))
		return file;

	if (unlikely(file->f_flags & __O_TMPFILE)) {
		error = do_tmpfile(nd, flags, op, file);
	} else if (unlikely(file->f_flags & O_PATH)) {
		error = do_o_path(nd, flags, file);
	} else {
		const char *s = path_init(nd, flags);
		while (!(error = link_path_walk(s, nd)) &&
		       (s = open_last_lookups(nd, file, op)) != NULL)
			;
		if (!error)
			error = do_open(nd, file, op);
		terminate_walk(nd);
	}
	if (likely(!error)) {
		if (likely(file->f_mode & FMODE_OPENED))
			return file;
		WARN_ON(1);
		error = -EINVAL;
	}
	fput_close(file);
	if (error == -EOPENSTALE) {
		if (flags & LOOKUP_RCU)
			error = -ECHILD;
		else
			error = -ESTALE;
	}
	return ERR_PTR(error);
}

```

注意这个 `while` 循环的形状：`link_path_walk` 处理**除最后一段以外**的所有段；
`open_last_lookups` 处理**最后一段**。

如果最后一段是符号链接，
`open_last_lookups` 会返回一个新的路径字符串（非 NULL），于是循环再跑一轮 `link_path_walk`。
**这就是「一次路径解析分成几段」的准确答案：分成「中间段」和「最后一段」两类，
最后一段若是符号链接会触发新一轮解析。**

### 6.3.1 快路径：RCU 查 dcache

`lookup_fast`（`fs/namei.c:lookup_fast`）是 RCU 模式下的快速查找：

```c
// fs/namei.c:1849-1896
static struct dentry *lookup_fast(struct nameidata *nd)
{
	struct dentry *dentry, *parent = nd->path.dentry;
	int status = 1;

	/*
	 * Rename seqlock is not required here because in the off chance
	 * of a false negative due to a concurrent rename, the caller is
	 * going to fall back to non-racy lookup.
	 */
	if (nd->flags & LOOKUP_RCU) {
		dentry = __d_lookup_rcu(parent, &nd->last, &nd->next_seq);
		if (unlikely(!dentry)) {
			if (!try_to_unlazy(nd))
				return ERR_PTR(-ECHILD);
			return NULL;
		}

		/*
		 * This sequence count validates that the parent had no
		 * changes while we did the lookup of the dentry above.
		 */
		if (read_seqcount_retry(&parent->d_seq, nd->seq))
			return ERR_PTR(-ECHILD);

		status = d_revalidate(nd->inode, &nd->last, dentry, nd->flags);
		if (likely(status > 0))
			return dentry;
		if (!try_to_unlazy_next(nd, dentry))
			return ERR_PTR(-ECHILD);
		if (status == -ECHILD)
			/* we'd been told to redo it in non-rcu mode */
			status = d_revalidate(nd->inode, &nd->last,
					      dentry, nd->flags);
	} else {
		dentry = __d_lookup(parent, &nd->last);
		if (unlikely(!dentry))
			return NULL;
		status = d_revalidate(nd->inode, &nd->last, dentry, nd->flags);
	}
	if (unlikely(status <= 0)) {
		if (!status)
			d_invalidate(dentry);
		dput(dentry);
		return ERR_PTR(status);
	}
	return dentry;
}
```

要点：

- RCU 模式下用 `__d_lookup_rcu()`（`fs/dcache.c:__d_lookup_rcu`）——**完全不加锁**，
  靠 seqlock（`d_seq`）事后校验。并发 rename 可能造成「假阴性」（漏查），
  但不会造成「假阳性」（查错），所以漏查时退回慢路径重来就对了。
- 非 RCU 模式下用 `__d_lookup()`（`fs/dcache.c:__d_lookup`）。
- 两条路都要过 `d_revalidate()`（`fs/namei.c:d_revalidate`）——
  问文件系统「这个缓存条目还作数吗」。ext4 这类本地文件系统不做重验证，
  NFS 这类网络文件系统必须做，否则会拿到已被删除的 inode。

### 6.3.2 慢路径：问文件系统

`lookup_fast` 没查到（或重验证失败），就落到 `lookup_open`（`fs/namei.c:lookup_open`）。
open 的**最后一段**走的是它自己那条路：`d_lookup`→ `d_alloc_parallel`
→ `d_revalidate`→ `dir_inode->i_op->lookup`→ `d_lookup_done`，
里面**没有** `lookup_slow`。`lookup_slow`（`fs/namei.c:lookup_slow`）→ `__lookup_slow`（`fs/namei.c:__lookup_slow`）
服务的是路径的**中间段**（`walk_component`，`fs/namei.c:reserve_stack`）：

```c
// fs/namei.c:1899-1933
static struct dentry *__lookup_slow(const struct qstr *name,
				    struct dentry *dir,
				    unsigned int flags)
{
	struct dentry *dentry, *old;
	struct inode *inode = dir->d_inode;

	/* Don't go there if it's already dead */
	if (unlikely(IS_DEADDIR(inode)))
		return ERR_PTR(-ENOENT);
again:
	dentry = d_alloc_parallel(dir, name);
	if (IS_ERR(dentry))
		return dentry;
	if (unlikely(!d_in_lookup(dentry))) {
		int error = d_revalidate(inode, name, dentry, flags);
		if (unlikely(error <= 0)) {
			if (!error) {
				d_invalidate(dentry);
				dput(dentry);
				goto again;
			}
			dput(dentry);
			dentry = ERR_PTR(error);
		}
	} else {
		old = inode->i_op->lookup(inode, dentry, flags);
		d_lookup_done(dentry);
		if (unlikely(old)) {
			dput(dentry);
			dentry = old;
		}
	}
	return dentry;
}
```

慢路径干三件事：

1. `d_alloc_parallel(dir, name)`（`fs/dcache.c:d_alloc_parallel`）——分配一个 dentry 并挂上哈希。
   函数名里的 `parallel` 指「并发查找同一目录同一名字时，只有一个线程去问文件系统，
   其它线程等它」——`d_in_lookup()` 为真表示「别人正在查」。
2. `d_revalidate()` ——还是先问一次缓存能不能用。
3. `inode->i_op->lookup(inode, dentry, flags)` ——**真正问文件系统**，
   ext4 的实现在 `fs/ext4/namei.c`。

### 6.3.3 RCU 失败怎么办：三级降级

`do_file_open`（`fs/namei.c:do_file_open`）是「重试策略」的所在地：

```c
// fs/namei.c:5035-5052
struct file *do_file_open(int dfd, struct filename *pathname,
		const struct open_flags *op)
{
	struct nameidata nd;
	int flags = op->lookup_flags;
	struct file *filp;

	if (IS_ERR(pathname))
		return ERR_CAST(pathname);
	set_nameidata(&nd, dfd, pathname, NULL);
	filp = path_openat(&nd, op, flags | LOOKUP_RCU);
	if (unlikely(filp == ERR_PTR(-ECHILD)))
		filp = path_openat(&nd, op, flags);
	if (unlikely(filp == ERR_PTR(-ESTALE)))
		filp = path_openat(&nd, op, flags | LOOKUP_REVAL);
	restore_nameidata();
	return filp;
}
```

| 尝试 | 标志 | 什么时候退回 |
| --- | --- | --- |
| 第一次 | `LOOKUP_RCU` | 遇到 `-ECHILD`（RCU 模式走不下去了） |
| 第二次 | 无 | 遇到 `-ESTALE`（缓存过期，需要重验证） |
| 第三次 | `LOOKUP_REVAL` | 强制所有 dentry 重验证 |

这三级重试机制是老文章里没有的。老文章通常只说「RCU 模式失败就退回普通模式」，
实际上还有一个 `LOOKUP_REVAL` 的第三档。

### 6.3.4 最后一段：`open_last_lookups`

```c
// fs/namei.c:4741-4791
static const char *open_last_lookups(struct nameidata *nd,
		   struct file *file, const struct open_flags *op)
{
	int open_flag = op->open_flag;
	struct dentry *dentry;
	const char *res;

	nd->flags |= op->intent;

	if (nd->last_type != LAST_NORM) {
		if (nd->depth)
			put_link(nd);
		return handle_dots(nd, nd->last_type);
	}

	/* We _can_ be in RCU mode here */
	dentry = lookup_fast_for_open(nd, open_flag);
	if (IS_ERR(dentry))
		return ERR_CAST(dentry);

	if (likely(dentry))
		goto finish_lookup;

	if (!(open_flag & O_CREAT)) {
		if (WARN_ON_ONCE(nd->flags & LOOKUP_RCU))
			return ERR_PTR(-ECHILD);
	} else {
		if (nd->flags & LOOKUP_RCU) {
			if (!try_to_unlazy(nd))
				return ERR_PTR(-ECHILD);
		}
	}

	dentry = lookup_open(nd, file, op);
	if (IS_ERR(dentry))
		return ERR_CAST(dentry);

	if (file->f_mode & (FMODE_OPENED | FMODE_CREATED)) {
		dput(nd->path.dentry);
		nd->path.dentry = dentry;
		return NULL;
	}

finish_lookup:
	if (nd->depth)
		put_link(nd);
	res = step_into(nd, WALK_TRAILING, dentry);
	if (unlikely(res))
		nd->flags &= ~(LOOKUP_OPEN|LOOKUP_CREATE|LOOKUP_EXCL);
	return res;
}
```

它先试 `lookup_fast_for_open`（`fs/namei.c:lookup_fast_for_open`）——
这是专为 `open` 场景裁剪过的快速查找，处理 `O_CREAT`、`O_EXCL`、末尾带斜杠这些特殊情况。
没命中才走 `lookup_open`（慢路径 + 可能创建文件）。

## 6.4 dentry 缓存：为什么第二次 open 快得多

### 6.4.1 dcache 是什么

dcache 是内核的**名字缓存**：一张全局哈希表，把 `(父目录 dentry, 名字)` 映射到 `dentry`。
哈希桶在 `d_hash()`（`fs/dcache.c:d_hash`），表是 `dentry_hashtable`
（同文件）。dentry 通过 `d_hash`（`include/linux/dcache.h:dentry`）挂进桶。

`__d_lookup_rcu`（`fs/dcache.c:__d_lookup_rcu`）是查这张表的核心：
拿 `nd->last.hash_len` 算出桶，在桶里遍历 `d_hash` 链表，
逐个比对 `d_parent`、`d_name.hash_len`、以及名字内容。
**关键点：哈希值是在路径解析阶段（`hash_name`）就算好的**，
所以查表时不需要再扫一遍路径字符串。

### 6.4.2 为什么第二次快

| 步骤 | 第一次 open | 第二次 open |
| --- | --- | --- |
| 切名字、算哈希 | 一样 | 一样 |
| 查 dcache | **未命中** | **命中** |
| 问文件系统 | 要（`i_op->lookup`，可能读磁盘） | 不需要 |
| 权限检查 | 一样 | 一样 |
| 造 `struct file` | 一样 | 一样 |

命中之后 `lookup_fast` 直接返回，全程不碰磁盘。
**dentry 缓存把「一次目录项查找」从「一次 I/O」降到了「一次哈希」。**

第二次 open 一定不问磁盘吗？[dentry 缓存命中](/labs/linux-kernel/#lookup)把存在、不存在、要重验证三种情况放在一起。
这也是为什么「反复 open 同一个文件」比「open 一千个不同文件」快得多 ——
后者每次都要走慢路径，而 dcache 的容量有限（dentry 太多会被回收，见下）。

### 6.4.3 `d_revalidate`：缓存不一定作数

`d_revalidate` 是 `fs/namei.c:d_revalidate` 的一个静态内联函数：

```c
// fs/namei.c:1037-1044
static inline int d_revalidate(struct inode *dir, const struct qstr *name,
			       struct dentry *dentry, unsigned int flags)
{
	if (unlikely(dentry->d_flags & DCACHE_OP_REVALIDATE))
		return dentry->d_op->d_revalidate(dir, name, dentry, flags);
	else
		return 1;
}
```

返回值有三种：`> 0` 表示缓存有效；`= 0` 表示缓存无效，**把它作废**（`d_invalidate`）后重查；
`< 0` 表示出错。

本地文件系统（ext4、tmpfs）不需要重验证：内核自己知道磁盘上的状态。
网络文件系统（NFS、FUSE、CIFS）必须重验证：别的客户端可能刚把文件删了。

### 6.4.4 作废与回收：`d_invalidate` 与 `dentry_kill`

`d_invalidate`（`fs/dcache.c:d_invalidate`）把一个 dentry 从 dcache 里摘掉：

```c
// fs/dcache.c:1914-1948
void d_invalidate(struct dentry *dentry)
{
	bool had_submounts = false;
	unsigned seq;
	spin_lock(&dentry->d_lock);
	if (d_unhashed(dentry)) {
		spin_unlock(&dentry->d_lock);
		return;
	}
	__d_drop(dentry);
	spin_unlock(&dentry->d_lock);

	/* Negative dentries can be dropped without further checks */
	if (!dentry->d_inode)
		return;

	/* wait for a d_set_mounted() that saw us hashed to set its flag */
	do {
		seq = read_seqbegin(&d_set_mounted_lock);
	} while (read_seqretry(&d_set_mounted_lock, seq));

	shrink_dcache_parent(dentry);
	for (;;) {
		struct dentry *victim = NULL;
		d_walk(dentry, &victim, find_submount);
		if (!victim) {
			if (had_submounts)
				shrink_dcache_parent(dentry);
			return;
		}
		had_submounts = true;
		detach_mounts(victim);
		dput(victim);
	}
}
```

它先在锁里 `__d_drop(dentry)`（从哈希表摘除）；负 dentry 到此为止（没有 inode 就没有子树要收缩）；
对正 dentry，它等 `d_set_mounted_lock` 那一轮 seqlock 结束。

然后先 `shrink_dcache_parent(dentry)`（`fs/dcache.c:dentry`）收缩父目录的子树，
再一轮轮地 `d_walk()` 找出挂在它下面的子挂载、`detach_mounts()` 摘掉，
摘到过的还要再收缩一次父目录。**摘链和收缩是分开的：先让 dentry 从 dcache 里消失，
再回收它的子树。**

真正的**驱逐**（内存回收）是 `dentry_kill`（`fs/dcache.c:dentry_kill`）干的：
它把 dentry 标记为 dead，从哈希表摘除，从 inode 的别名链表摘除，
通知文件系统（`d_op->d_prune`），最后才释放内存。

> **注意**：老文章常写 `shrink_dcache_forget()`，这个函数**在这棵树里不存在**
> （全树搜不到）。现在的分工是：`d_invalidate()` 负责「作废并摘链」，
> `dentry_kill()` 负责「驱逐一个 dentry」，`shrink_dcache_parent()` /
> `shrink_dcache_tree()` 负责「批量收缩一棵树」，
> `shrink_dcache_sb()`（`fs/dcache.c:shrink_dcache_sb`）负责「按 super_block 收缩」。
> 另外 `d_alloc_anchor()` 也不存在了，取而代之的是
> `d_alloc_parallel()`（`fs/dcache.c:d_alloc_parallel`）和 `d_alloc_trylock()`（`include/linux/dcache.h:d_alloc_trylock`）。

### 6.4.5 硬链接：多个 dentry 指向一个 inode

```text
/usr/bin/gcc  ──┐
                 ├──► 同一个 struct inode（i_ino = 12345，i_nlink = 2）
/usr/bin/cc   ──┘
```

两个 dentry 的 `d_parent` 相同（都在 `/usr/bin` 下），`d_name` 不同（`gcc` / `cc`），
但 `d_inode` 指向同一个 inode。

它们通过 inode 的 `i_dentry` 别名链表
（`include/linux/fs.h:inode`）串起来，链表节点就是 dentry 里的 `d_alias`
（`include/linux/dcache.h:dentry`）。

推论有三条：

1. **`stat` 两个路径得到相同的 `i_ino`** —— 这就是「硬链接是同一个文件」的判据。
2. **删除其中一个链接不影响另一个** —— `unlink` 只减少 `i_nlink`，
   `i_nlink` 归零才真正删除 inode。
3. **open 两个链接得到两个不同的 `struct file`**（两次独立的查找），
   但它们的 `f_inode` 相同，共享同一份页缓存（`i_mapping`）。

符号链接则完全不同：符号链接**自己就是一个 inode**（`S_IFLNK`），
内容是目标路径字符串。解析符号链接要走 `i_op->get_link`（`include/linux/fs.h:inode_operations`），
所以符号链接会打断 dcache 的快速路径。

## 6.5 super_block 与挂载

### 6.5.1 super_block 怎么被实例化

挂载的核心链路是：

```text
mount(2)                       fs/namespace.c:4540
 └─ do_mount                   fs/namespace.c:4341
     └─ do_new_mount           fs/namespace.c:3939
         └─ do_new_mount_fc    fs/namespace.c:3906
             └─ fc_mount      fs/namespace.c:1280
                 ├─ vfs_get_tree        fs/super.c:1870
                 │   └─ fc->ops->get_tree(fc)
                 │       └─ get_tree_super   fs/super.c:1347
                 │           └─ sget_fc    fs/super.c:811
                 └─ vfs_create_mount     fs/namespace.c:1260
```

`sget_fc`（`fs/super.c:sget_fc`）是「找或建一个 super_block」：
它遍历该文件系统类型已挂载的实例列表（`fs_supers` 链表），用 `test` 回调比对；
命中就复用（`grab_super`），没命中就 `alloc_super` 新建一个。
**这是「同一个设备挂两次会共享一个 super_block」的机制来源。**

`get_tree_super`（`fs/super.c:get_tree_super`）在上面套了一层：拿到 super_block 后，
如果它还没有根（`!sb->s_root`），就调 `fill_super` 让具体文件系统把它填满
（ext4 的在 `fs/ext4/super.c`），并置上 `SB_ACTIVE`。

`vfs_get_tree`（`fs/super.c:vfs_get_tree`）在最后调 `super_wake(sb, SB_BORN)`，
把 super_block 从「半构造」推进到「已诞生」状态，随后调 `security_sb_set_mnt_opts()`
（`vfs_get_tree`）让 LSM 过一遍挂载选项。

> **注意**：老文章讲挂载时写的是 `sget()` + 文件系统自己的 `->get_tree` 回调。
> 这棵树里 `sget()` 这个函数**没有了**，被拆成了：
> `sget_fc()`（`fs/super.c:sget_fc`，通用版）、
> `get_tree_super()`（`fs/super.c:get_tree_super`，匿名 super_block）、
> `get_tree_keyed()`（`fs/super.c:get_tree_keyed`，按 key 复用）、
> `get_tree_nodev()`（`fs/super.c:get_tree_nodev`，nodev 文件系统）。
> `sget_dev()`（`fs/super.c:sget_dev`）还在，但只是 `get_tree_keyed` 的一个包装。

### 6.5.2 挂载点：`struct vfsmount`

`vfs_create_mount`（`fs/namespace.c:vfs_create_mount`）造出挂载点：

```c
// fs/namespace.c:1260-1277
struct vfsmount *vfs_create_mount(struct fs_context *fc)
{
	struct mount *mnt;

	if (!fc->root)
		return ERR_PTR(-EINVAL);

	mnt = alloc_vfsmnt(fc->source);
	if (!mnt)
		return ERR_PTR(-ENOMEM);

	if (fc->sb_flags & SB_KERNMOUNT)
		mnt->mnt.mnt_flags = MNT_INTERNAL;

	setup_mnt(mnt, fc->root);

	return &mnt->mnt;
}
```

注意返回的是 `&mnt->mnt` —— 真正的 `struct mount`（`fs/mount.h:mount`）
**内嵌**了一个 `struct vfsmount`。这是命名空间能同时表达「挂载点」和「挂载树节点」的原因。

### 6.5.3 mount tree 与命名空间

`struct mount`（`fs/mount.h:mount`）里有 `mnt_parent`（父挂载）、`mnt_mountpoint`（挂载点 dentry）、
`mnt_mounts` / `mnt_child`（子挂载双向链表）、`mnt`（内嵌的 `struct vfsmount`）。

一个命名空间（`struct mnt_namespace`，`fs/mount.h:mnt_namespace`）持有一棵 mount tree：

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

**mount tree 是一棵红黑树**（`ns->mounts`），按挂载点的路径序排布。
查找「某个 dentry 上有没有挂载点」时在这棵树里找，而不是遍历链表。

这一层跟 `open` 的关系是：路径解析每走一段，都要检查「这一段是不是一个挂载点」，
是的话就要切换 `nd->path.mnt`。所以 **`struct path` 的 `mnt` 字段在一次路径解析过程中会变多次** ——
从根挂载点出发，穿过 `/home`、`/home/user` 可能各切一次。

## 6.6 文件描述符与 fd 表

`open` 返回的那个整数，不在任何文件系统结构体里 —— 它是**本进程的 fd 表的下标**。

### 6.6.1 两层结构：`files_struct` 与 `fdtable`

`struct files_struct`（`include/linux/fdtable.h:files_struct`）挂在 `task_struct->files` 上，
代表「一个进程的打开文件集合」。它分两半：

```c
// include/linux/fdtable.h:38-57
struct files_struct {
  /*
   * read mostly part
   */
	atomic_t count;
	bool resize_in_progress;
	wait_queue_head_t resize_wait;

	struct fdtable __rcu *fdt;
	struct fdtable fdtab;
  /*
   * written part on a separate cache line in SMP
   */
	spinlock_t file_lock ____cacheline_aligned_in_smp;
	unsigned int next_fd;
	unsigned long close_on_exec_init[1];
	unsigned long open_fds_init[1];
	unsigned long full_fds_bits_init[1];
	struct file __rcu * fd_array[NR_OPEN_DEFAULT];
};
```

`struct fdtable`（`include/linux/fdtable.h:fdtable`）是真正装 `struct file *` 的表：

```c
// include/linux/fdtable.h:26-33
struct fdtable {
	unsigned int max_fds;
	struct file __rcu **fd __counted_by_ptr(max_fds);      /* current fd array */
	unsigned long *close_on_exec;
	unsigned long *open_fds;
	unsigned long *full_fds_bits;
	struct rcu_head rcu;
};
```

四个细节：

1. **`fdt` 是 RCU 指针，`fdtab` 是内嵌的兜底表。** 小 fd 数量时用 `fdtab`，
   扩容后 `fdt` 指向新的堆上表。这是「扩容时不需要停住所有进程」的关键。
2. **`open_fds` 是一级位图**，一个 bit 对应一个 fd，记录它是否被占用。
   **`full_fds_bits` 是二级位图**，一个 bit 对应 `open_fds` 里的一个 `unsigned long`
   单元，置位表示「这一整组 64 个 fd 全被占满了」。
   `find_next_fd()`（`fs/file.c:find_next_fd`）先用 `find_next_zero_bit()` 在当前这一组里找空洞，
   找不到就用 `full_fds_bits` 整组整组地跳过 —— **这就是为什么 fd 表放大到几千上万之后，
   分配一个 fd 依然是 O(1) 级别的位运算，而不是扫数组**。
3. **`close_on_exec` 是另一张独立的位图**，承载 `FD_CLOEXEC` 的语义：
   `__set_open_fd()`（`fs/file.c:__set_open_fd`）在置 `open_fds` 的同时顺手调
   `__set_close_on_exec()`，两张表始终一致。
4. **`NR_OPEN_DEFAULT` = `BITS_PER_LONG`**（64 位机上就是 64），对应内联的 `fd_array[64]`。

### 6.6.2 分配一个 fd：`alloc_fd` 与 `expand_files`

```c
// fs/file.c:646-689
static int alloc_fd(unsigned start, unsigned end, unsigned flags)
{
	struct files_struct *files = current->files;
	unsigned int fd;
	int error;
	struct fdtable *fdt;

	spin_lock(&files->file_lock);
repeat:
	fdt = files_fdtable(files);
	fd = start;
	if (fd < files->next_fd)
		fd = files->next_fd;

	if (likely(fd < fdt->max_fds))
		fd = find_next_fd(fdt, fd);

	/*
	 * N.B. For clone tasks sharing a files structure, this test
	 * will limit the total number of files that can be opened.
	 */
	error = -EMFILE;
	if (unlikely(fd >= end))
		goto out;

	if (unlikely(fd >= fdt->max_fds)) {
		error = expand_files(files, fd);
		if (error < 0)
			goto out;

		goto repeat;
	}

	if (start <= files->next_fd)
		files->next_fd = fd + 1;

	__set_open_fd(fd, fdt, flags & O_CLOEXEC);
	error = fd;
	VFS_BUG_ON(rcu_access_pointer(fdt->fd[fd]) != NULL);

out:
	spin_unlock(&files->file_lock);
	return error;
}
```

逻辑很直白：

1. 从 `files->next_fd`（上次分配到的位置）开始找；
2. 用 `find_next_fd()` 在 `open_fds` 位图里找下一个空洞；
3. 超过 `end`（通常是 `RLIMIT_NOFILE`）就返回 `-EMFILE`；
4. 超过 `fdt->max_fds` 就调 `expand_files()` 扩容，然后**回到 `repeat` 重新来一遍**。

`expand_files`（`fs/file.c:expand_files`）是扩容路径：它分配一个更大的 `fdtable`，
把旧表的内容拷过去，用 `rcu_assign_pointer` 把 `files->fdt` 指过去，
旧的靠 `rcu_head` 延迟释放。**读侧不需要加锁**（RCU），写侧靠 `files->file_lock`。

装进表里的动作是 `fd_install`（`fs/file.c:fd_install`）。

这棵树里 `open` 的收尾用了一个新宏 `FD_ADD`（`include/linux/file.h:FD_ADD`），
它把「分配 fd」和「安装 file」合成一步，`do_sys_openat2`（`fs/open.c:do_sys_openat2`）最后一行就是它：

```c
// fs/open.c:1443-1443
	return FD_ADD(how->flags, do_file_open(dfd, name, &op));
```

老文章里这两步是分开写的（`get_unused_fd()` 然后 `fd_install()`），
中间有一段「fd 已分配但还没装 file」的窗口期 —— 那段时间里这个 fd 号是「占用但打不开」的。

`FD_ADD` 用一个带 `__cleanup` 的 `struct fd_prepare` 守卫把这段窗口收窄了：
先在守卫的初始化里分配 fd（`get_unused_fd_flags()`，失败时 fd 为负、
`file` 置 NULL），再由 `fd_publish()`（`include/linux/file.h:fd_publish`）调 `fd_install()` 装表。

中途任何一条 `return` 路径都会触发 `__cleanup` 把 fd 还回去。

**这也是「为什么 `open` 失败时不会漏 fd」的新答案**：
以前要靠调用点自己记得 `put_unused_fd()`，现在交给编译器的 cleanup 机制。

### 6.6.3 `/proc/<pid>/fd` 与 `fdinfo`

`/proc/<pid>/fd/` 是一个目录，readdir 的实现是 `proc_readfd_common`（`fs/proc/fd.c:proc_readfd_common`），
它从 `ctx->pos` 开始逐个 fd 调 `fget_task_next()`（`fs/file.c:fget_task_next`）。

后者在 RCU 读侧里顺着 `fdt->fd[]` 找下一个非空的槽位，
再为这个 fd 号生成一个 dentry（名字就是十进制的 fd 号）。
**注意它扫的是整个 fd 数组而不是 `open_fds` 位图** —— fd 号很稀疏时，
`/proc/<pid>/fd` 的 readdir 会有明显的空洞。

`/proc/<pid>/fdinfo/<fd>` 的内容在 `fs/proc/fd.c:seq_show`：

```c
// fs/proc/fd.c:57-60
	seq_printf(m, "pos:\t%lli\nflags:\t0%o\nmnt_id:\t%i\nino:\t%llu\n",
		   (long long)file->f_pos, f_flags,
		   real_mount(file->f_path.mnt)->mnt_id,
		   file_inode(file)->i_ino);
```

四个字段的含义：

| 字段 | 含义 |
| --- | --- |
| `pos` | `file->f_pos`，当前读写偏移 |
| `flags` | `file->f_flags`，用户传的 `O_*` 标志（八进制） |
| `mnt_id` | 挂载点编号（`real_mount(mnt)->mnt_id`），同一个挂载点的 fd 相同 |
| `ino` | `file_inode(file)->i_ino`，inode 号 |

如果文件系统实现了 `->show_fdinfo`（`include/linux/fs.h:file_operations`），
后面还会追加该文件系统自己的行。

**`mnt_id` 那一行是排查「这个 fd 到底来自哪个挂载点」的关键** ——
比如同一个 inode 号在 `/proc` 和 `/sys` 下都出现时，靠 `mnt_id` 区分。

## 6.7 权限与打开标志

### 6.7.1 `may_open`：能不能以这个模式打开

`may_open`（`fs/namei.c:may_open`）在 `do_open`（`fs/namei.c:do_open`）里被调用，
位置在「路径已经解析完成、但 `struct file` 还没造好」之间。

```c
// fs/namei.c:4237-4294
static int may_open(const struct mnt_idmap *idmap, const struct path *path,
		    int acc_mode, int flag)
{
	struct dentry *dentry = path->dentry;
	struct inode *inode = dentry->d_inode;
	int error;

	if (!inode)
		return -ENOENT;

	switch (inode->i_mode & S_IFMT) {
	case S_IFLNK:
		return -ELOOP;
	case S_IFDIR:
		if (acc_mode & MAY_WRITE)
			return -EISDIR;
		if (acc_mode & MAY_EXEC)
			return -EACCES;
		break;
	case S_IFBLK:
	case S_IFCHR:
		if (!may_open_dev(path))
			return -EACCES;
		fallthrough;
	case S_IFIFO:
	case S_IFSOCK:
		if (acc_mode & MAY_EXEC)
			return -EACCES;
		flag &= ~O_TRUNC;
		break;
	case S_IFREG:
		if ((acc_mode & MAY_EXEC) && path_noexec(path))
			return -EACCES;
		break;
	default:
		VFS_BUG_ON_INODE(!IS_ANON_FILE(inode), inode);
	}

	error = inode_permission(idmap, inode, MAY_OPEN | acc_mode);
	if (error)
		return error;

	/*
	 * An append-only file must be opened in append mode for writing.
	 */
	if (IS_APPEND(inode)) {
		if  ((flag & O_ACCMODE) != O_RDONLY && !(flag & O_APPEND))
			return -EPERM;
		if (flag & O_TRUNC)
			return -EPERM;
	}

	/* O_NOATIME can only be set by the owner or superuser */
	if (flag & O_NOATIME && !inode_owner_or_capable(idmap, inode))
		return -EPERM;

	return 0;
}
```

它按文件类型分情况：

| 类型 | 规则 |
| --- | --- |
| `S_IFLNK` | 直接 `-ELOOP`（符号链接不能作为最终目标被打开） |
| `S_IFDIR` | 不能以写方式打开（`-EISDIR`）；不能以执行方式打开（`-EACCES`） |
| `S_IFBLK` / `S_IFCHR` | `may_open_dev()`（`fs/namei.c:may_open_dev`）检查挂载点有没有 `MNT_NODEV`、super_block 有没有 `SB_I_NODEV`（`include/linux/fs/super_types.h:SB_I_NODEV`），有就 `-EACCES`；也不能 exec |
| `S_IFIFO` / `S_IFSOCK` | 不能 exec；**顺带把 `O_TRUNC` 清掉** |
| `S_IFREG` | 要 exec 的话挂载点不能带 `noexec` |

然后是通用检查 `inode_permission(idmap, inode, MAY_OPEN | acc_mode)`，
以及两条特殊规则：

- **append-only 文件**（`IS_APPEND(inode)`，即 `chattr +a`）必须以 `O_APPEND` 打开，
  且不能带 `O_TRUNC`，否则 `-EPERM`。
- **`O_NOATIME`** 只有属主或特权用户能设，否则 `-EPERM`。

### 6.7.2 `inode_permission`：传统权限位 + ACL + LSM

`inode_permission`（`fs/namei.c:inode_permission`）分四层：

| 层 | 做什么 |
| --- | --- |
| `sb_permission()`（`fs/namei.c:sb_permission`） | super_block 级：只读文件系统上写操作返回 `-EROFS` |
| 不可变检查 | `IS_IMMUTABLE(inode)`（`chattr +i`）的 inode 不给写权限 |
| `do_inode_permission()`（`fs/namei.c:do_inode_permission`） | inode 级：优先走 `i_op->permission`，否则 `generic_permission()`（`fs/namei.c:generic_permission`）走 rwx 位 |
| `devcgroup_inode_permission()` | 设备 cgroup（`/sys/fs/cgroup/devices`）限制 |
| `security_inode_permission()` | LSM 钩子 |

`do_inode_permission` 里有个缓存位：

```c
// fs/namei.c:581-590
	if (unlikely(!(inode->i_opflags & IOP_FASTPERM))) {
		if (likely(inode->i_op->permission))
			return inode->i_op->permission(idmap, inode, mask);

		/* This gets set once for the inode lifetime */
		spin_lock(&inode->i_lock);
		inode->i_opflags |= IOP_FASTPERM;
		spin_unlock(&inode->i_lock);
	}
	return generic_permission(idmap, inode, mask);
```

**没有自定义 `->permission` 的 inode，第一次检查完就打个 `IOP_FASTPERM` 标记，
以后直接走 `generic_permission` 的快速路径。** 这是路径解析性能的一小部分来源 ——
每个目录项都要查一次权限。

### 6.7.3 LSM 钩子：这棵树里叫什么

VFS 通过 `security_*` 系列函数调用 LSM（SELinux、AppArmor、Landlock 等）。open 路径上涉及的钩子：

| 钩子 | 声明 | 在 open 链上的调用点 |
| --- | --- | --- |
| `security_inode_permission` | `include/linux/security.h:security_inode_permission` | `inode_permission` 末尾（`fs/namei.c:inode_permission`） |
| `security_file_open` | `include/linux/security.h:security_file_open` | `do_dentry_open`（`fs/open.c:do_dentry_open`） |
| `security_file_post_open` | `include/linux/security.h:security_file_post_open` | `do_open`（`fs/namei.c:do_open`） |
| `security_path_mknod` | `include/linux/security.h:security_path_mknod` | `may_o_create`（`fs/namei.c:may_o_create`） |
| `security_sb_set_mnt_opts` | `include/linux/security.h:security_sb_set_mnt_opts`（实现在 `security/security.c:security_sb_set_mnt_opts`） | `vfs_get_tree`（`fs/super.c:vfs_get_tree`） |
| `security_sb_kern_mount` | `include/linux/security.h:security_sb_kern_mount`（实现在 `security/security.c:security_sb_kern_mount`） | `do_new_mount_fc`（`fs/namespace.c:do_new_mount_fc`） |

`security_file_open` 的实现就三行（`security/security.c:security_file_open`）：

```c
// security/security.c:2759-2762
int security_file_open(struct file *file)
{
	return call_int_hook(file_open, file);
}
```

`call_int_hook` 遍历已注册的 LSM；一个 LSM 都没注册时，
`security_file_open` 在 `include/linux/security.h:security_file_open` 就是一个直接返回 0 的内联函数 ——
**没配 SELinux 的机器上，LSM 这一层是零开销的**。

`security_file_post_open`（`security/security.c:security_file_post_open`）的注释说明了它的用途：
「需要看到文件内容才能做决定的 LSM 用它」。

### 6.7.4 `O_APPEND` 与 `O_TRUNC` 在哪一步生效

这是两件不同的事，容易混。

**`O_TRUNC` 在 `do_open`（`fs/namei.c:do_open`）里生效**：

```c
// fs/namei.c:4831-4865
	do_truncate = false;
	acc_mode = op->acc_mode;
	if (file->f_mode & FMODE_CREATED) {
		/* Don't check for write permission, don't truncate */
		open_flag &= ~O_TRUNC;
		acc_mode = 0;
	} else if (d_is_reg(nd->path.dentry) && open_flag & O_TRUNC) {
		error = mnt_want_write(nd->path.mnt);
		if (error)
			return error;
		/*
		 * A dedicated reference is needed because after the call to
		 * vfs_open_consume() we no longer own the reference in nd->path.mnt
		 * while we need to undo write acess below.
		 */
		mnt = mntget(nd->path.mnt);
		do_truncate = true;
	}
	error = may_open(idmap, &nd->path, acc_mode, open_flag);
	if (!error && !(file->f_mode & FMODE_OPENED))
		error = vfs_open_consume(&nd->path, file);
	if (!error)
		error = security_file_post_open(file, op->acc_mode);
	if (!error && do_truncate)
		error = handle_truncate(idmap, file);
	if (unlikely(error > 0)) {
		WARN_ON(1);
		error = -EINVAL;
	}
	if (do_truncate) {
		mnt_drop_write(mnt);
		mntput(mnt);
	}
	return error;
}
```

顺序是：**先拿挂载点的写权限 → 权限检查 → 打开文件 → LSM 后置检查 → 最后才真正截断**。
截断放在最后，是为了「权限不够就不该有任何副作用」。
`handle_truncate`（`fs/namei.c:handle_truncate`）还会调 `security_file_truncate()` 这个 LSM 钩子。

**`O_APPEND` 不在 open 时生效，它是个「每次写都追加」的属性。**

这棵树里没有 `FMODE_APPEND` 这个标志位了 —— 标志被转换成了 `IOCB_APPEND`
（`iocb_flags()`，`include/linux/fs.h:iocb_flags`），存在 `f->f_iocb_flags` 里
（`fs/open.c:do_dentry_open` 就是那句 `f->f_iocb_flags = iocb_flags(f);`）。

于是**每次写 I/O 的时候**，构造 `kiocb` 会把 `f_iocb_flags` 拷进 `ki_flags`
（`init_sync_kiocb()`，`include/linux/fs.h:init_sync_kiocb`），
`kiocb->ki_flags` 上就带着 `IOCB_APPEND`。

真正「把写位置定到文件末尾」的地方是 `generic_write_checks_count()`
（`fs/read_write.c:generic_write_checks_count`）：

```c
// fs/read_write.c:1730-1731
	if (iocb->ki_flags & IOCB_APPEND)
		iocb->ki_pos = i_size_read(inode);
```

**注意这一步在写之前**：也就是说，`O_APPEND` 保证的是「定位到末尾」与「写入」
之间不夹别人的写，而不是「打开时就把位置钉在末尾」——
后者是 `f_pos` 的语义，与 `O_APPEND` 无关。

> **注意**：`f->f_flags &= ~(O_CREAT | O_EXCL | O_NOCTTY | O_TRUNC | __O_REGULAR);`
> 这一行（`fs/open.c:do_dentry_open`）是 v7.x 的写法：**open 成功后，这些一次性标志被清掉**，
> 所以 `/proc/<pid>/fdinfo` 里看到的 `flags` **不含** `O_TRUNC` 和 `O_CREAT`。
> 老内核保留这些标志，看 fdinfo 时容易误判。

## 6.8 动手

### 6.8.1 用 strace 跟一次 open

```bash
# 只跟 openat，看系统调用层面的往返
strace -e trace=openat -o /tmp/open.strace ls -l /etc/passwd
cat /tmp/open.strace
```

输出长这样：

```text
openat(AT_FDCWD, "/etc/passwd", O_RDONLY|O_CLOEXEC) = 3
```

三个可读的信息：`AT_FDCWD` 表示相对路径基于当前工作目录；
`O_RDONLY|O_CLOEXEC` 是用户传的标志（`O_CLOEXEC` 通常是 libc 加的）；返回值 `3` 是 fd 号。

要看内核侧走了哪条路，可以再跟栈：

```bash
strace -k -e trace=openat ls -l /etc/passwd
```

栈里会看到 `do_file_open` → `path_openat` → `link_path_walk` → `lookup_fast`
（或者 `lookup_slow` → `ext4_lookup`）。**看到 `lookup_fast` 就说明 dcache 命中了，
看到 `lookup_slow` 就说明没命中** —— 这是最直接的「第二次 open 快得多」的现场证据。

### 6.8.2 用 GDB 跟一次 open

先按 [L2-architecture §1.12](../../L2-architecture/learning-path/01-整体架构与一次系统调用的完整链路.md)
的办法编一个带调试信息的内核、起 QEMU、连上 gdbserver
（那节讲的是「跟一次 `write`」，环境是同一套）。然后：

```gdb
(gdb) break path_openat
(gdb) break lookup_fast
(gdb) break do_open
(gdb) continue
```

| 断点 | 位置 | 看什么 |
| --- | --- | --- |
| `path_openat` | `fs/namei.c:file` | `nd->pathname`、`op->open_flag`、`file->f_flags` |
| `link_path_walk` | `fs/namei.c:link_path_walk` | `nd->last.name`、`nd->last.len`、`nd->last.hash` |
| `lookup_fast` | `fs/namei.c:dentry` | 返回的 `dentry`；`nd->flags & LOOKUP_RCU` 是否为真 |
| `lookup_slow` | `fs/namei.c:handle_mounts` | 说明 dcache 未命中，接下来会调 `i_op->lookup` |
| `open_last_lookups` | `fs/namei.c:trailing_slashes` | 走的是 `lookup_fast_for_open` 还是 `lookup_open` |
| `do_open` | `fs/namei.c:do_open` | `acc_mode`、`do_truncate` 是否为真 |
| `may_open` | `fs/namei.c:may_open` | `acc_mode`、`flag` |
| `do_dentry_open` | `fs/open.c:do_dentry_open` | `f->f_op`、`f->f_mode`、`f->f_iocb_flags` |
| `alloc_fd` | `fs/file.c:alloc_fd` | 分配到的 fd 号、`fdt->max_fds` |

看 dcache 命中的具体过程：

```gdb
(gdb) break lookup_fast
(gdb) commands
> silent
> printf "lookup_fast: parent=%pd last=%s len=%u rcu=%d\n", \
    nd->path.dentry, nd->last.name, nd->last.len, !!(nd->flags & 0x100)
> continue
> end
```

`LOOKUP_RCU` 的值是 `BIT(8)` = `0x100`（`include/linux/namei.h:LOOKUP_RCU`）。
`nd->last.name` 是**还没被 NUL 截断的指针**（长度在 `nd->last.len` 里），
所以别指望 `printf %s` 能打对 —— 长度要配合 `nd->last.len` 一起看。

### 6.8.3 看 fd 与 fdinfo

```bash
# 打开一个文件，然后看它落在 fd 表的哪
exec 7< /etc/passwd
ls -l /proc/$$/fd/7
cat /proc/$$/fdinfo/7
```

`fdinfo` 的输出：

```text
pos:	0
flags:	0100000
mnt_id:	29
ino:	131089
```

逐行：`pos: 0` 是刚打开、还没读；`flags: 0100000` 是八进制的 `O_LARGEFILE`
（`0x8000`，也就是 `1 << 15`）—— 64 位系统上内核会强制带上这个标志
（`fs/open.c:do_sys_openat2` 的 `flags |= O_LARGEFILE;`）。

注意这里**没有** `O_CLOEXEC`，因为 `exec 7<` 打开的 fd 不会自动带 `O_CLOEXEC`；
`mnt_id` 是挂载点编号；`ino` 是 inode 号。

想看 `mnt_id` 对应哪个挂载点：

```bash
cat /proc/self/mountinfo | awk '{print $1, $5}'
```

**两个不同的路径指向同一个 inode**（硬链接）时，`ino` 会相同、`mnt_id` 也相同，
但 fd 号不同 —— 因为它们是两个不同的 dentry、两次独立的 open。

### 6.8.4 观察 dcache 命中与未命中

```bash
# 先打开一次，把 dentry 塞进 dcache
cat /etc/hosts > /dev/null
# 再打开一次，应该命中
strace -k -e trace=openat cat /etc/hosts
```

对比栈：第一次会看到 `lookup_slow`（或 `ext4_lookup`），第二次通常只剩 `lookup_fast`。

也可以直接看 dcache 的大小：

```bash
# 当前 dentry 数量（需要 root）
grep dentry /proc/sys/fs/dentry-state
```

`/proc/sys/fs/dentry-state` 的六个字段来自 `struct dentry_stat_t`（`fs/dcache.c:dentry_stat_t`），
依次是：

| 字段 | 含义 |
| --- | --- |
| `nr_dentry` | 当前已分配的 dentry 总数 |
| `nr_unused` | 其中没被使用的（空闲待回收）数量 |
| `age_limit` | dentry 的年龄上限（秒），默认 45；超过这个岁数的 dentry 会被优先回收 |
| `want_pages` | 回收器希望释放的页数 |
| `nr_negative` | 负 dentry 的数量（查过、确认不存在） |
| `dummy` | 保留字段，当前不用 |

这是观察「dcache 满了会开始驱逐」最直接的办法：看 `nr_dentry` 涨到多大、
`age_limit` 有没有被调低，就知道内核在什么时候开始加大回收力度。

## 6.9 小结

1. **一次 open 是三段拼接**：路径解析（`link_path_walk` + `open_last_lookups`）解决
   「哪个 inode」；`do_dentry_open`（`fs/open.c:do_dentry_open`）解决「这个 inode 怎么用」
   （填充 `struct file`、调 `f_op->open`、过 LSM）；`FD_ADD` / `alloc_fd`
   （`fs/file.c:alloc_fd`）解决「用户态怎么再找到它」。
2. **路径字符串是在 `hash_name`（`fs/namei.c:hash_name`）里被切成一段段的**，
   每切一段就顺手算出哈希填进 `nd->last`；查 dcache 时直接用这个哈希。
3. **第二次 open 快，靠的是 `lookup_fast`（`fs/namei.c:lookup_fast`）命中 dcache**，
   全程不碰磁盘。命中与否在 strace 的内核栈里一眼能看出来。
4. **dentry 与 inode 是多对一**：硬链接让多个 dentry 指向同一个 inode，
   所以两个路径 `stat` 出来 `i_ino` 相同，但 open 出来是两个不同的 `struct file`。
5. **权限分三层**：`may_open`（`fs/namei.c:may_open`）管类型相关的规则，
   `inode_permission`（`fs/namei.c:inode_permission`）管 rwx 位、ACL、不可变属性，
   LSM 管策略。`O_TRUNC` 在 `do_open` 最后才真正截断，
   `O_APPEND` 则是转成 `IOCB_APPEND` 每次写都生效。

## 6.10 v7.4 变化对照表

网上讲 VFS 的文章绝大多数写于 4.x / 5.x 时代，有的停在 6.x 早期。
这棵树是 **v7.4.0-rc3**，下面这些老说法**已经不成立**：

| 老文章里的说法 | 这棵树里的实际情况 |
| --- | --- |
| `do_filp_open()` 是 open 的入口 | 改名 `do_file_open()`（`fs/namei.c:do_file_open`）+ `do_file_open_root()`（`fs/namei.c:do_file_open_root`）；**全树再无 `do_filp_open` 这个符号**（只剩 `tools/perf/builtin-ftrace.c:do_filp_open` 起的注释里提到过它） |
| `d_alloc_anchor()` 分配 dentry | 函数**不存在**；现在是 `d_alloc_parallel()`（`fs/dcache.c:d_alloc_parallel`）与 `d_alloc_trylock()`（`include/linux/dcache.h:d_alloc_trylock`） |
| `shrink_dcache_forget()` 回收 dentry | 函数**不存在**；驱逐走 `dentry_kill()`（`fs/dcache.c:dentry_kill`），作废走 `d_invalidate()`（`fs/dcache.c:d_invalidate`），批量收缩走 `shrink_dcache_parent()`（`fs/dcache.c:shrink_dcache_parent`） |
| `sget()` 拿 super_block | VFS 里**再无 `sget()` 这个函数**（只剩 `drivers/scsi/qedi` 里一个同前缀的无关函数）；拆成 `sget_fc()`（`fs/super.c:sget_fc`）、`get_tree_super()`（`fs/super.c:get_tree_super`）、`get_tree_keyed()`（`fs/super.c:get_tree_keyed`）、`get_tree_nodev()`（`fs/super.c:get_tree_nodev`） |
| `struct super_block` 在 `include/linux/fs.h` | 搬到了 `include/linux/fs/super_types.h:super_block`；`include/linux/fs.h` 里**搜不到**这个结构体定义 |
| `struct nameidata` 在 `include/linux/namei.h` | 定义在 `fs/namei.c:nameidata`（`.c` 文件里，是 VFS 私有结构）；且 `nd->last` 现在是 `struct qstr`（含长度 + 哈希），不再是「未切开的字符串指针」 |
| `file->f_mode & FMODE_APPEND` 判断追加写 | `FMODE_APPEND` **不存在**；`O_APPEND` 被转成 `IOCB_APPEND` 存进 `f->f_iocb_flags`（`include/linux/fs.h:IOCB_APPEND`、`fs/open.c:do_dentry_open`） |
| `inode_permission(inode, mask)` | 签名变成 `inode_permission(const struct mnt_idmap *, struct inode *, int)`（`fs/namei.c:inode_permission`）；多出来的 idmap 来自 idmapped mount |
| `security_file_open` 是唯一的 open LSM 钩子 | 还有 `security_file_post_open`（`security/security.c:security_file_post_open`），在 `do_open` 里、截断之前调用（`fs/namei.c:do_open`） |
| `d_revalidate()` 是 dcache.c 里的导出函数 | 它是 `fs/namei.c:d_revalidate` 的静态内联函数；`d_revalidate` 本身只是 `struct dentry_operations` 的一个回调（`include/linux/dcache.h:dentry_operations`） |
| `struct file_operations` 第一个字段是 `owner` | 现在第二个字段是 `fop_flags_t fop_flags`（`include/linux/fs.h:file_operations`），声明异步 buffered I/O 等能力；`->iterate` 改名 `->iterate_shared`（`include/linux/fs.h:iterate_shared`） |
| `struct dentry` 里的 `d_iname` 是 `char[]` | 现在是 `union shortname_store d_shortname`（`include/linux/dcache.h:dentry`），宏 `d_iname` 指向它的 `.string` 成员（`include/linux/dcache.h:d_iname`） |
| open 成功后 `f_flags` 里还留着 `O_TRUNC` / `O_CREAT` | `do_dentry_open` 收尾时清掉：`f->f_flags &= ~(O_CREAT | O_EXCL | O_NOCTTY | O_TRUNC | __O_REGULAR);`（`fs/open.c:f_flags`） |
| `get_unused_fd()` 与 `fd_install()` 是两步 | 现在有 `FD_ADD` 宏（`include/linux/file.h:FD_ADD`）把分配与安装合成一步，`do_sys_openat2` 最后一行就是它（`fs/open.c:do_sys_openat2`） |
| RCU 路径失败只退回普通模式一次 | 现在是三级：`LOOKUP_RCU` → 无标志 → `LOOKUP_REVAL`（都在 `do_file_open` 里） |

**读老文章的心法**：VFS 的**大框架**（inode / dentry / super_block / file 四件套、
dcache 缓存、fd 表）从 2.6 时代到今天没变过，这部分老文章仍然可信。

真正会踩空的是**函数名和结构体位置**：这棵树里 VFS 经历了
「去 `filp` 化」「`sget` 拆成 `sget_fc`」「`struct super_block` 拆文件」
「`nameidata` 私有化」「`FMODE_APPEND` 退役」等一系列改动。

读这棵树时先认四处：`path_openat`（`fs/namei.c:path_openat`）、`lookup_fast`（`fs/namei.c:lookup_fast`）、
`do_dentry_open`（`fs/open.c:do_dentry_open`）、`alloc_fd`（`fs/file.c:alloc_fd`）；

看到 `do_filp_open`、`d_alloc_anchor`、`shrink_dcache_forget`、`sget`、`FMODE_APPEND`
就当是老文章。

## 6.11 下一章

下一章是 **[07 页缓存与回写：为什么「写完了」不等于「落盘了」](07-页缓存与回写-写完了不等于落盘.md)**。
先回 [学习路线](../../L1-getting-started/linux源码学习之路.md) 看全貌。

这一章我们把 `open` 走到了「文件对象造好了、fd 交到用户态」。
但数据还在内存里 —— `struct file` 的 `f_mapping` 指向的页缓存里，
此刻可能只有几 KB 的脏数据。下一步要问的是：

- 一次 `write` 之后，数据在内存的哪个结构体里？
- 脏页是谁、在什么时机刷到磁盘的？
- `fsync`、`fdatasync`、`O_SYNC`、`O_DSYNC` 各自保证了什么？
- `mm/filemap.c` 里的 `generic_perform_write` 具体做了什么？

读完下一章，你就能回答「我的程序说写完了，为什么 `poweroff` 之后文件没了」这类问题。
