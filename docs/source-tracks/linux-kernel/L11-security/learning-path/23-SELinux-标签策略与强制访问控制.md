---
description: "SELinux 怎么把标签、策略和一次判定串起来：context 的四个字段与 SID、标签写进 xattr 的时机、avtab 与 access vector、为什么必须有 AVC、v6.16 之后的每任务 AVD 缓存、域转换，以及一条 avc: denied 怎么读。"
---

# SELinux：标签、策略与强制访问控制

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | SELinux 在 LSM 栈里的位置、security context 的四个字段与 SID 的存储位置、标签写入 xattr 的时机与三条分支、avtab / access vector 与 `security_compute_av`、AVC 与 v6.16 新增的每任务 AVD 缓存、permissive 与 neveraudit、`execve` 的域转换、一条 `avc: denied` 记录的字段含义与策略定位方法、容器场景下内核提供的三块机制。全部行号对着 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`）核过。 | 2026-12-07 |

> 目标：把「SELinux 到底在判什么」拆到结构体和函数这一层。读完你应该能回答：
>
> - 一个标签在内核里是什么、存在哪、什么时候被算出来？
> - 一次 `open` 在 SELinux 这层经过哪些函数，两层缓存分别在什么位置？
> - 策略里一条 `allow` 规则是怎么变成一个位图的，为什么需要 AVC？
> - `execve` 之后进程的域为什么会变，需要哪几条权限？
> - 拿到一条 `avc: denied`，怎么读、怎么在策略里定位？
>
> 行号基于 /work/ai/cwork/linux-v7.4-rc3（Linux v7.4.0-rc3）。

## 23.1 SELinux 站在 LSM 的哪一层

SELinux 不是内核里一个可选的加固开关，它是 LSM 栈里的一个 major LSM。上一篇说的那张 static call 表里，SELinux 一个人占掉一大半槽位。

```c
// security/selinux/hooks.c:8036-8045
/* SELinux requires early initialization in order to label
   all processes and objects when they are created. */
DEFINE_LSM(selinux) = {
	.id = &selinux_lsmid,
	.flags = LSM_FLAG_LEGACY_MAJOR | LSM_FLAG_EXCLUSIVE,
	.enabled = &selinux_enabled_boot,
	.blobs = &selinux_blob_sizes,
	.init = selinux_init,
	.initcall_device = selinux_initcall,
};
```

`LSM_FLAG_LEGACY_MAJOR | LSM_FLAG_EXCLUSIVE` 这两个标志决定了两件事。legacy major 让 `security=` 这个老启动参数还能选中它；exclusive 让它不能和 AppArmor、SMACK、Tomoyo 同时进栈。

所以「LSM 栈」在实践中是「一个 major LSM + 一堆小 LSM」，不是任意叠加。选了 SELinux 就选不了 AppArmor。

`.initcall_device = selinux_initcall` 则是 v6.19 之后的结构：SELinux 把初始化拆成了两段。

```c
// security/selinux/initcalls.c:15-21
int __init selinux_initcall(void)
{
	int rc = 0, rc_tmp = 0;

	rc_tmp = init_sel_fs();
	if (!rc && rc_tmp)
		rc = rc_tmp;
```

`selinux_init` 在 LSM 框架的 `.init` 里跑完标签基础设施；`selinux_initcall` 挂到 `device_initcall`（`lsm_init.c:security_initcall_device`），负责注册 selinuxfs 和网络标签子系统。老文章里 SELinux 的初始化全在 `selinux_init` 一个函数里，现在分开了。

## 23.2 标签长什么样：一个 context 的四个字段

最基础的东西：一个 SELinux 标签（security context）在内核里就是一个 `struct context`。

```c
// security/selinux/ss/context.h:24-35
/*
 * A security context consists of an authenticated user
 * identity, a role, a type and a MLS range.
 */
struct context {
	u32 user;
	u32 role;
	u32 type;
	u32 len; /* length of string in bytes */
	struct mls_range range;
	char *str; /* string representation if context cannot be mapped. */
};
```

四个字段：user、role、type、range。写成字符串就是 `system_u:object_r:etc_t:s0` 这种四段式。

日常排障里你真正关心的通常只有第三段 type——`etc_t`、`shadow_t`、`httpd_t`，策略里的 allow 规则几乎都是按 type 写的。

注意内核里存的不是这个字符串，而是四个 u32（MLS range 是个结构体）。字符串只在两个边界上出现：从 xattr 读进来、往 audit 日志写出去。

## 23.3 标签存在哪：每个内核对象上的一个 SID

SID（Security Identifier）是一个 u32，指向 sidtab 里的一个 `struct context`。内核对象上存的就是 SID。

```c
// security/selinux/include/objsec.h:38-45
struct cred_security_struct {
	u32 osid; /* SID prior to last execve */
	u32 sid; /* current SID */
	u32 exec_sid; /* exec SID */
	u32 create_sid; /* fscreate SID */
	u32 keycreate_sid; /* keycreate SID */
	u32 sockcreate_sid; /* fscreate SID */
} __randomize_layout;
```

cred 上的 SID 跟着 `struct cred` 走，所以 `setuid`、`execve` 换 cred 就换标签。`osid` 记的是上一次 `execve` 之前的 SID。

```c
// security/selinux/include/objsec.h:72-80
struct inode_security_struct {
	struct inode *inode; /* back pointer to inode object */
	struct list_head list; /* list of inode_security_struct */
	u32 task_sid; /* SID of creating task */
	u32 sid; /* SID of this object */
	u16 sclass; /* security class of this object */
	unsigned char initialized; /* initialization flag */
	spinlock_t lock;
};
```

inode 上的标签有三个关键字段：`sid` 是对象自己的标签，`sclass` 是对象类别（`file` / `dir` / `lnk_file` …），`task_sid` 是创建它的进程的 SID。

`initialized` 是个三态枚举。文件系统在策略加载之前就被 mount 时，标签会停在 `LABEL_PENDING`，等 `selinux_complete_init` 再补。

```c
// security/selinux/include/objsec.h:82-87
struct file_security_struct {
	u32 sid; /* SID of open file description */
	u32 fown_sid; /* SID of file owner (for SIGIO) */
	u32 isid; /* SID of inode at the time of file open */
	u32 pseqno; /* Policy seqno at the time of file open */
};
```

file 上的标签是打开文件描述符的标签，不是 inode 的。`isid` 和 `pseqno` 记的是 open 那一刻的 inode 标签与策略序号。

SELinux 用这两个字段判断「后来标签或策略变了没有，要不要重新校验」。`selinux_file_open`（`security/selinux/hooks.c:selinux_file_open`）就是把它们存下来的地方。

这些结构体都不是 `inode->i_security` 的全部内容——上一篇讲过 blob 共享：

```c
// security/selinux/include/objsec.h:215-221
static inline struct inode_security_struct *
selinux_inode(const struct inode *inode)
{
	if (unlikely(!inode->i_security))
		return NULL;
	return inode->i_security + selinux_blob_sizes.lbs_inode;
}
```

`selinux_blob_sizes.lbs_inode` 是 SELinux 在共享 blob 里分到的偏移量。所有 LSM 的私有数据排在同一个指针后面。

## 23.4 SID 与字符串怎么互转

```c
// security/selinux/ss/sidtab.h:77-105
struct sidtab {
	/*
	 * lock-free read access only for as many items as a prior read of
	 * 'count'
	 */
	union sidtab_entry_inner roots[SIDTAB_MAX_LEVEL + 1];
	/*
	 * access atomically via {READ|WRITE}_ONCE(); only increment under
	 * spinlock
	 */
	u32 count;
	/* access only under spinlock */
	struct sidtab_convert_params *convert;
	bool frozen;
	spinlock_t lock;

#if CONFIG_SECURITY_SELINUX_SID2STR_CACHE_SIZE > 0
	/* SID -> context string cache */
	u32 cache_free_slots;
	struct list_head cache_lru_list;
	spinlock_t cache_lock;
#endif

	/* index == SID - 1 (no entry for SECSID_NULL) */
	struct sidtab_isid_entry isids[SECINITSID_NUM];

	/* Hash table for fast reverse context-to-sid lookups. */
	DECLARE_HASHTABLE(context_to_sid, SIDTAB_HASH_BITS);
};
```

sidtab 是个按 SID 索引的数组（`index == SID - 1`），外加一张 context→SID 的哈希表做反向查找。SID 1 固定是 `SECINITSID_UNLABELED`，SID 2 是 `SECINITSID_KERNEL`。

```c
// security/selinux/ss/services.c:1439-1443
int security_sid_to_context(u32 sid, char **scontext, u32 *scontext_len)
{
	return security_sid_to_context_core(sid, scontext,
					    scontext_len, false, false);
}
```

```c
// security/selinux/ss/services.c:1647-1651
int security_context_str_to_sid(const char *scontext, u32 *sid, gfp_t gfp)
{
	return security_context_to_sid(scontext, strlen(scontext),
				       sid, gfp);
}
```

`security_sid_to_context` 有 `_force` 和 `_inval` 两个变体，区别在于「策略里查不到这个 context 时是报错还是照样输出字符串」。

audit 路径上用的是 `_inval`（`security/selinux/avc.c:avc_audit_post_callback`）。这就是为什么 `avc: denied` 记录里有时会多出 `srawcon=` 和 `trawcon=` 两个字段。

## 23.5 标签什么时候被写进 xattr

磁盘上的标签存在扩展属性里：

```c
// include/uapi/linux/xattr.h:64-65
#define XATTR_SELINUX_SUFFIX "selinux"
#define XATTR_NAME_SELINUX XATTR_SECURITY_PREFIX XATTR_SELINUX_SUFFIX
```

`security.selinux` 这个 xattr 由 `security_inode_init_security` 钩子填进去：

```c
// security/selinux/hooks.c:2978-3022
static int selinux_inode_init_security(struct inode *inode, struct inode *dir,
				       const struct qstr *qstr,
				       struct xattr *xattrs, int *xattr_count)
{
	const struct cred_security_struct *crsec = selinux_cred(current_cred());
	struct superblock_security_struct *sbsec;
	struct xattr *xattr;
	u32 newsid, clen;
	u16 newsclass;
	int rc;
	char *context;

	sbsec = selinux_superblock(dir->i_sb);

	if (!selinux_initialized() ||
	    !(sbsec->flags & SBLABEL_MNT))
		return -EOPNOTSUPP;

	newsid = crsec->create_sid;
	newsclass = inode_mode_to_security_class(inode->i_mode);
	rc = selinux_determine_inode_label(crsec, dir, qstr, newsclass, &newsid);
	if (rc)
		return rc;

	/* Possibly defer initialization to selinux_complete_init. */
	if (sbsec->flags & SE_SBINITIALIZED) {
		struct inode_security_struct *isec = selinux_inode(inode);
		isec->sclass = newsclass;
		isec->sid = newsid;
		isec->initialized = LABEL_INITIALIZED;
	}

	xattr = lsm_get_xattr_slot(xattrs, xattr_count);
	if (xattr) {
		rc = security_sid_to_context_force(newsid,
						   &context, &clen);
		if (rc)
			return rc;
		xattr->value = context;
		xattr->value_len = clen;
		xattr->name = XATTR_SELINUX_SUFFIX;
	}

	return 0;
}
```

关键是 `selinux_determine_inode_label`：新文件的标签不是「父目录的标签」，而是算出来的。

```c
// security/selinux/hooks.c:1832-1857
/*
 * Determine the label for an inode that might be unioned.
 */
static int
selinux_determine_inode_label(const struct cred_security_struct *crsec,
				 struct inode *dir,
				 const struct qstr *name, u16 tclass,
				 u32 *_new_isid)
{
	const struct superblock_security_struct *sbsec =
						selinux_superblock(dir->i_sb);

	if ((sbsec->flags & SE_SBINITIALIZED) &&
	    (sbsec->behavior == SECURITY_FS_USE_MNTPOINT)) {
		*_new_isid = sbsec->mntpoint_sid;
	} else if ((sbsec->flags & SBLABEL_MNT) &&
		   crsec->create_sid) {
		*_new_isid = crsec->create_sid;
	} else {
		const struct inode_security_struct *dsec = inode_security(dir);
		return security_transition_sid(crsec->sid,
					       dsec->sid, tclass,
					       name, _new_isid);
	}

	return 0;
```

三条分支的优先级：

1. 挂载点行为是 `SECURITY_FS_USE_MNTPOINT`（也就是 `mount -o context=...`）→ 用挂载点标签，整个文件系统所有对象同一个标签。
2. cred 上有 `create_sid`（`setfscreatecon()` 设过）→ 用它。
3. 否则走 `security_transition_sid`，查策略里的 type_transition 和 filename_trans 规则。

第 3 条是「为什么 `/etc/shadow` 在 `etc_t` 目录里却是 `shadow_t`」的答案：策略里有一条按文件名匹配的 transition 规则。

## 23.6 一次 open 在 SELinux 这层看到什么

VFS 的 `MAY_READ|MAY_WRITE|MAY_EXEC|MAY_APPEND` 掩码先被翻译成 SELinux 的权限位：

```c
// security/selinux/hooks.c:2017-2042
static inline u32 file_mask_to_av(int mode, int mask)
{
	u32 av = 0;

	if (!S_ISDIR(mode)) {
		if (mask & MAY_EXEC)
			av |= FILE__EXECUTE;
		if (mask & MAY_READ)
			av |= FILE__READ;

		if (mask & MAY_APPEND)
			av |= FILE__APPEND;
		else if (mask & MAY_WRITE)
			av |= FILE__WRITE;

	} else {
		if (mask & MAY_EXEC)
			av |= DIR__SEARCH;
		if (mask & MAY_WRITE)
			av |= DIR__WRITE;
		if (mask & MAY_READ)
			av |= DIR__READ;
	}

	return av;
}
```

文件和目录走的是两套权限名：`MAY_EXEC` 对文件是 `FILE__EXECUTE`，对目录是 `DIR__SEARCH`。这也是策略里 `allow ... dir search` 和 `allow ... file execute` 不能互相替代的原因。

```c
// security/selinux/hooks.c:3264-3318
static int selinux_inode_permission(const struct mnt_idmap *idmap,
				    struct inode *inode, int requested)
{
	int mask;
	u32 perms;
	u32 sid = current_sid();
	struct task_security_struct *tsec;
	struct inode_security_struct *isec;
	struct avdc_entry *avdc;
	struct av_decision avd, *avdp = &avd;
	int rc, rc2;
	u32 audited, denied;

	mask = requested & (MAY_READ|MAY_WRITE|MAY_EXEC|MAY_APPEND);

	/* No permission to check.  Existence test. */
	if (!mask)
		return 0;

	tsec = selinux_task(current);
	if (task_avdcache_permnoaudit(tsec, sid))
		return 0;

	isec = inode_security_rcu(inode, requested & MAY_NOT_BLOCK);
	if (IS_ERR(isec))
		return PTR_ERR(isec);
	perms = file_mask_to_av(inode->i_mode, mask);

	rc = task_avdcache_search(tsec, isec, &avdc);
	if (likely(!rc)) {
		/* Cache hit. */
		avdp = &avdc->avd;
		denied = perms & ~avdp->allowed;
		if (unlikely(denied) && enforcing_enabled() &&
			!(avdp->flags & AVD_FLAGS_PERMISSIVE))
			rc = -EACCES;
	} else {
		/* Cache miss. */
		rc = avc_has_perm_noaudit(sid, isec->sid, isec->sclass,
					  perms, 0, avdp);
		task_avdcache_update(tsec, isec, avdp);
	}

	audited = avc_audit_required(perms, avdp, rc,
				     (requested & MAY_ACCESS) ?
				     FILE__AUDIT_ACCESS : 0, &denied);
	if (likely(!audited))
		return rc;

	rc2 = audit_inode_permission(inode, perms, audited, denied, rc);
	if (rc2)
		return rc2;

	return rc;
}
```

这就是上一篇 `security_inode_permission` 里 SELinux 那个钩子的实现。开头有两个提前返回：`mask` 为 0（只是存在性测试）直接放行；`task_avdcache_permnoaudit` 命中也直接放行。

然后是两层缓存：先查每任务的 AVD 缓存（23.9），miss 才进 `avc_has_perm_noaudit`。最后 `avc_audit_required` 决定要不要写 audit 记录。

`audit_inode_permission` 不是 SELinux 的函数，它是 audit 子系统用来把 inode 记进当前 syscall 上下文的（`kernel/audit.h:audit_context` 的 `target_ref`）。SELinux 把 `perms` / `audited` / `denied` 一起交给它。

## 23.7 策略：avtab 与 access vector

```c
// security/selinux/ss/policydb.h:297-304

	/* type -> attribute reverse mapping */
	struct ebitmap *type_attr_map_array;

	struct ebitmap policycaps;

	struct ebitmap permissive_map;

	struct ebitmap neveraudit_map;
```

`type_attr_map_array` 是 type → attribute 的展开位图。策略里写 `allow domain file_type:file read;` 这种带 attribute 的规则时，内核不存「attribute 到 type 的展开」，而是每次判定时把 source / target 两个 type 的 attribute 位图取并集，再去 avtab 里查。

```c
// security/selinux/ss/services.c:620-641
static void context_struct_compute_av(struct policydb *policydb,
				      struct context *scontext,
				      struct context *tcontext,
				      u16 tclass,
				      struct av_decision *avd,
				      struct extended_perms *xperms)
{
	struct constraint_node *constraint;
	struct role_allow *ra;
	struct avtab_key avkey;
	struct avtab_node *node;
	struct class_datum *tclass_datum;
	struct ebitmap *sattr, *tattr;
	struct ebitmap_node *snode, *tnode;
	unsigned int i, j;

	avd->allowed = 0;
	avd->auditallow = 0;
	avd->auditdeny = 0xffffffff;
	if (xperms) {
		memset(xperms, 0, sizeof(*xperms));
	}

```

`avd->auditdeny` 初始值是 `0xffffffff`（全审计），只有策略里显式写了 `dontaudit` 才会把对应位清掉。`auditallow` 相反，初始 0，只有 `auditallow` 规则才置位。

```c
// security/selinux/ss/services.c:653-676
	 */
	avkey.target_class = tclass;
	avkey.specified = AVTAB_AV | AVTAB_XPERMS;
	sattr = &policydb->type_attr_map_array[scontext->type - 1];
	tattr = &policydb->type_attr_map_array[tcontext->type - 1];
	ebitmap_for_each_positive_bit(sattr, snode, i) {
		ebitmap_for_each_positive_bit(tattr, tnode, j) {
			avkey.source_type = i + 1;
			avkey.target_type = j + 1;
			for (node = avtab_search_node(&policydb->te_avtab,
						      &avkey);
			     node;
			     node = avtab_search_node_next(node, avkey.specified)) {
				if (node->key.specified == AVTAB_ALLOWED)
					avd->allowed |= node->datum.u.data;
				else if (node->key.specified == AVTAB_AUDITALLOW)
					avd->auditallow |= node->datum.u.data;
				else if (node->key.specified == AVTAB_AUDITDENY)
					avd->auditdeny &= node->datum.u.data;
				else if (xperms && (node->key.specified & AVTAB_XPERMS))
					services_compute_xperms_drivers(xperms, node);
			}

			/* Check conditional av table for additional permissions */
```

这段循环是双层 ebitmap 遍历：source type 的每个 attribute × target type 的每个 attribute 各查一次 avtab，把 `AVTAB_ALLOWED` / `AVTAB_AUDITALLOW` / `AVTAB_AUDITDENY` 三种节点分别累加进 `avd`。

这就是为什么 `security_compute_av` 不便宜，也是 AVC 存在的全部理由。

双层循环之后还有一步 constraint 检查（`security/selinux/ss/services.c:context_struct_compute_av`），MLS 的 `mls_trusted_object` 之类约束就是在这里把 `avd->allowed` 里的位抹掉的。

判定结果的结构很小：

```c
// security/selinux/include/security.h:240-247
#define SEL_VEC_MAX 32
struct av_decision {
	u32 allowed;
	u32 auditallow;
	u32 auditdeny;
	u32 seqno;
	u32 flags;
};

```

`allowed` 是允许位，`auditallow` / `auditdeny` 决定审计，`seqno` 是策略版本，`flags` 里放 permissive 和 neveraudit。`SEL_VEC_MAX = 32` 限定了一个 class 最多 32 个权限。

## 23.8 为什么必须有 AVC

一次 `open("/a/b/c/d")` 在路径查找阶段会逐个分量调 `inode_permission`，每次都要问 SELinux「当前域能不能 search 这个目录」。

这意味着一次 open 至少 4 到 5 次判定。如果每次都去跑上面那个双层 ebitmap 循环加 avtab 哈希查找，代价不可接受。

所以有 AVC（Access Vector Cache）：

```c
// security/selinux/avc.c:48-60
struct avc_entry {
	u32			ssid;
	u32			tsid;
	u16			tclass;
	struct av_decision	avd;
	struct avc_xperms_node	*xp_node;
};

struct avc_node {
	struct avc_entry	ae;
	struct hlist_node	list; /* anchored in avc_cache->slots[i] */
	struct rcu_head		rhead;
};
```

```c
// security/selinux/avc.c:126-129
static inline u32 avc_hash(u32 ssid, u32 tsid, u16 tclass)
{
	return av_hash(ssid, tsid, (u32)tclass, (u32)(AVC_CACHE_SLOTS - 1));
}
```

缓存键是 `(ssid, tsid, tclass)` 三元组，哈希到 `AVC_CACHE_SLOTS = 1 << CONFIG_SECURITY_SELINUX_AVC_HASH_BITS` 个桶（`security/selinux/avc.c:AVC_CACHE_SLOTS`）。

```c
// security/selinux/avc.c:1149-1178
inline int avc_has_perm_noaudit(u32 ssid, u32 tsid,
				u16 tclass, u32 requested,
				unsigned int flags,
				struct av_decision *avd)
{
	u32 denied;
	struct avc_node *node;

	if (WARN_ON(!requested)) {
		/* Provide a deny-all, audit-all decision to the caller. */
		*avd = (struct av_decision){ .auditdeny = 0xffffffff };
		return -EACCES;
	}

	rcu_read_lock();
	node = avc_lookup(ssid, tsid, tclass);
	if (unlikely(!node)) {
		rcu_read_unlock();
		return avc_perm_nonode(ssid, tsid, tclass, requested,
				       flags, avd);
	}
	denied = requested & ~node->ae.avd.allowed;
	memcpy(avd, &node->ae.avd, sizeof(*avd));
	rcu_read_unlock();

	if (unlikely(denied))
		return avc_denied(ssid, tsid, tclass, requested, 0, 0, 0,
				  flags, avd);
	return 0;
}
```

`avc_has_perm_noaudit` 是热路径：RCU 读锁下查哈希表，命中就算 `requested & ~node->ae.avd.allowed`；miss 才进 `avc_perm_nonode` → `security_compute_av` 并把结果插回缓存。

`WARN_ON(!requested)` 是 v7.3 的改动（`8861db305103`）。调用方没请求任何权限时，内核给一个「全拒 + 全审计」的判定返回，而不是把 `denied` 算成 0 悄悄放行。

`avc_denied` 决定拒绝之后到底返回不返回错误：

```c
// security/selinux/avc.c:991-1014
static noinline void avc_compute_av(u32 ssid, u32 tsid, u16 tclass,
				    struct av_decision *avd,
				    struct avc_xperms_node *xp_node)
{
	INIT_LIST_HEAD(&xp_node->xpd_head);
	security_compute_av(ssid, tsid, tclass, avd, &xp_node->xp);
	avc_insert(ssid, tsid, tclass, avd, xp_node);
}

static noinline int avc_denied(u32 ssid, u32 tsid, u16 tclass, u32 requested,
			       u8 driver, u8 base_perm, u8 xperm,
			       unsigned int flags, struct av_decision *avd)
{
	if (flags & AVC_STRICT)
		return -EACCES;

	if (enforcing_enabled() &&
	    !(avd->flags & AVD_FLAGS_PERMISSIVE))
		return -EACCES;

	avc_update_node(AVC_CALLBACK_GRANT, requested, driver, base_perm,
			xperm, ssid, tsid, tclass, avd->seqno, NULL, flags);
	return 0;
}

```

两个例外：策略标了 permissive 的域，或者全局 `enforcing=0`。这两种情况下仍然 `avc_update_node(AVC_CALLBACK_GRANT, ...)` 把权限补进缓存，但返回 0——也就是「记一笔、放行」。

`AVC_STRICT` 是给 `avc_has_perm_noaudit` 的另一个标志：带上它就无条件拒绝，不看 permissive。SELinux 内部只在少数地方用，比如 `selinux_file_ioctl` 里判定扩展权限时。

## 23.9 v6.16 之后的第二层缓存：每任务 AVD 缓存

老文章（停在 5.x / 6.1 的那些）只讲 AVC。v6.16 加了一层更靠前的缓存，直接放在 `task_struct` 的 blob 里：

```c
// security/selinux/include/objsec.h:47-56
struct task_security_struct {
#define TSEC_AVDC_DIR_SIZE (1 << 2)
	struct {
		u32 sid; /* current SID for cached entries */
		u32 seqno; /* AVC sequence number */
		unsigned int dir_spot; /* dir cache index to check first */
		struct avdc_entry dir[TSEC_AVDC_DIR_SIZE]; /* dir entries */
		bool permissive_neveraudit; /* permissive and neveraudit */
	} avdcache;
} __randomize_layout;
```

只有 4 个槽（`TSEC_AVDC_DIR_SIZE = 1 << 2`），而且只缓存目录——注释写得很直白：`focused on path walk optimization, only cache directories`。路径查找时访问的目录高度重复，这个缓存是冲它来的。

```c
// security/selinux/hooks.c:3188-3225
/**
 * task_avdcache_search - Search the task's AVD cache
 * @tsec: the task's security state
 * @isec: the inode to search for in the cache
 * @avdc: matching avd cache entry returned to the caller
 *
 * Search @tsec for a AVD cache entry that matches @isec and return it to the
 * caller via @avdc.  Returns 0 if a match is found, negative values otherwise.
 */
static inline int task_avdcache_search(struct task_security_struct *tsec,
				       struct inode_security_struct *isec,
				       struct avdc_entry **avdc)
{
	int orig, iter;

	/* focused on path walk optimization, only cache directories */
	if (isec->sclass != SECCLASS_DIR)
		return -ENOENT;

	if (unlikely(current_sid() != tsec->avdcache.sid ||
		     tsec->avdcache.seqno != avc_policy_seqno())) {
		task_avdcache_reset(tsec);
		return -ENOENT;
	}

	orig = iter = tsec->avdcache.dir_spot;
	do {
		if (tsec->avdcache.dir[iter].isid == isec->sid) {
			/* cache hit */
			tsec->avdcache.dir_spot = iter;
			*avdc = &tsec->avdcache.dir[iter];
			return 0;
		}
		iter = (iter - 1) & (TSEC_AVDC_DIR_SIZE - 1);
	} while (iter != orig);

	return -ENOENT;
}
```

命中条件是 `isid` 相等，并且 `tsec->avdcache.sid` / `seqno` 和当前一致。进程自己换了域、或者策略重新加载，都会整体 reset。

查找用 `dir_spot` 做起点、环形回退，等于把最近命中的槽挪到前面，是一个 4 槽的 LRU 近似。

```c
// security/selinux/hooks.c:3227-3253
/**
 * task_avdcache_update - Update the task's AVD cache
 * @tsec: the task's security state
 * @isec: the inode associated with the cache entry
 * @avd: the AVD to cache
 *
 * Update the AVD cache in @tsec with the @avd info associated
 * with @isec.
 */
static inline void task_avdcache_update(struct task_security_struct *tsec,
					struct inode_security_struct *isec,
					struct av_decision *avd)
{
	int spot;

	/* focused on path walk optimization, only cache directories */
	if (isec->sclass != SECCLASS_DIR)
		return;

	/* update cache */
	spot = (tsec->avdcache.dir_spot + 1) & (TSEC_AVDC_DIR_SIZE - 1);
	tsec->avdcache.dir_spot = spot;
	tsec->avdcache.dir[spot].isid = isec->sid;
	tsec->avdcache.dir[spot].avd = *avd;
	tsec->avdcache.permissive_neveraudit =
		(avd->flags == (AVD_FLAGS_PERMISSIVE|AVD_FLAGS_NEVERAUDIT));
}
```

更新时把新条目写到 `dir_spot + 1`，顺手记下 `permissive_neveraudit`。这个布尔是给下面这个快速通道用的：

```c
// security/selinux/include/objsec.h:58-64
static inline bool task_avdcache_permnoaudit(struct task_security_struct *tsec,
					     u32 sid)
{
	return (tsec->avdcache.permissive_neveraudit &&
		sid == tsec->avdcache.sid &&
		tsec->avdcache.seqno == avc_policy_seqno());
}
```

一个域如果同时是 permissive 和 neveraudit，那它的所有判定既不影响结果也不产生日志，直接 `return 0`。`selinux_inode_permission` 开头那次检查就是它。

顺带一提：v6.18 把原来的 `task_security_struct` 改名成了 `cred_security_struct`（`75f72fe289a7`），新名字的 `task_security_struct` 只剩 `avdcache`。

所以老文章里 `tsec->sid` 这个写法在 v7.4 里已经不存在了，`current_sid()` 现在从 cred 里读（`security/selinux/include/objsec.h:current_sid`）。

把两层缓存和三条提前返回放在一起，一次目录权限判定的完整路径是下面这张图：

```mermaid
flowchart TD
  A["selinux_inode_permission"] --> B{"mask 为 0 或 permissive_neveraudit"}
  B -- 是 --> Z["直接 return 0"]
  B -- 否 --> C{"每任务 AVD 缓存命中"}
  C -- 命中 --> E["算 denied 位"]
  C -- miss --> D{"AVC 哈希表命中"}
  D -- 命中 --> E
  D -- miss --> F["security_compute_av 并写回 AVC"]
  F --> E
  E --> G["avc_audit_required 决定是否记日志"]
```

注意 miss 路径上 `security_compute_av` 是唯一的重活，而它同时会被写回 AVC 和每任务 AVD 缓存，所以一次 miss 之后后续判定都走快路径。

同一个 shadow_t 文件，第二次判定还查策略吗？[两层缓存与一次判定](/labs/linux-kernel/#selinux)里换主体域再试。

## 23.10 permissive 与 neveraudit：三个层次的开关

```c
// security/selinux/ss/services.c:1153-1163
	/* permissive domain? */
	if (ebitmap_get_bit(&policydb->permissive_map, scontext->type))
		avd->flags |= AVD_FLAGS_PERMISSIVE;

	/* neveraudit domain? */
	if (ebitmap_get_bit(&policydb->neveraudit_map, scontext->type))
		avd->flags |= AVD_FLAGS_NEVERAUDIT;

	/* both permissive and neveraudit => allow */
	if (avd->flags == (AVD_FLAGS_PERMISSIVE|AVD_FLAGS_NEVERAUDIT))
		goto allow;
```

两个位图都是按 source type 查的。permissive 是「这个域不强制」，neveraudit 是「这个域不写日志」。两个都置位时直接 `goto allow`，把 `avd->allowed` 填成全 1。

全局开关是另一回事：

```c
// security/selinux/include/security.h:124-128
#ifdef CONFIG_SECURITY_SELINUX_DEVELOP
static inline bool enforcing_enabled(void)
{
	return READ_ONCE(selinux_state.enforcing);
}
```

`CONFIG_SECURITY_SELINUX_DEVELOP` 关掉之后 `enforcing_enabled()` 恒为 true。permissive 域还在，但全局 `setenforce 0` 这条路没了——发行版的生产内核常这么编。

```c
// security/selinux/avc.c:1212-1216
u32 avc_policy_seqno(void)
{
	/* Writers hold notif_lock; readers only sample the sequence number. */
	return READ_ONCE(selinux_avc.avc_cache.latest_notif);
}
```

`avc_policy_seqno` 用 `READ_ONCE` 读 `latest_notif`。v7.3 修了这里的数据竞争（`1ca924044bf0`）：写者持 `notif_lock`，读者只采样。

因为有了这条约定，`avc_has_perm_noaudit` 在 RCU 读锁下比较 `node->ae.avd.seqno` 才是安全的，缓存条目不会在读者手里被改掉。

## 23.11 域转换：execve 之后进程为什么换了标签

```c
// security/selinux/ss/services.c:1966-1972
int security_transition_sid(u32 ssid, u32 tsid, u16 tclass,
			    const struct qstr *qstr, u32 *out_sid)
{
	return security_compute_sid(ssid, tsid, tclass,
				    AVTAB_TRANSITION,
				    qstr ? qstr->name : NULL, out_sid, true);
}
```

```c
// security/selinux/ss/services.c:1857-1895
	/* Set the type.
	 * Look for a type transition/member/change rule.
	 */
	avkey.source_type = scontext->type;
	avkey.target_type = tcontext->type;
	avkey.target_class = tclass;
	avkey.specified = specified;
	avnode = avtab_search_node(&policydb->te_avtab, &avkey);

	/* If no permanent rule, also check for enabled conditional rules */
	if (!avnode) {
		node = avtab_search_node(&policydb->te_cond_avtab, &avkey);
		for (; node; node = avtab_search_node_next(node, specified)) {
			if (node->key.specified & AVTAB_ENABLED) {
				avnode = node;
				break;
			}
		}
	}

	/* If a permanent rule is found, use the type from
	 * the type transition/member/change rule. Otherwise,
	 * set the type to its default values.
	 */
	if (avnode) {
		newcontext.type = avnode->datum.u.data;
	} else if (cladatum && cladatum->default_type == DEFAULT_SOURCE) {
		newcontext.type = scontext->type;
	} else if (cladatum && cladatum->default_type == DEFAULT_TARGET) {
		newcontext.type = tcontext->type;
	} else {
		if ((tclass == policydb->process_class) || sock) {
			/* Use the type of process. */
			newcontext.type = scontext->type;
		} else {
			/* Use the type of the related object. */
			newcontext.type = tcontext->type;
		}
	}
```

新 type 的来源分三档：avtab 里有 `type_transition` 规则就用规则里的 type；没有就按 class 的 `default_type`；再没有，process 类回落到 source type（进程保持原域），文件类回落到 target type（继承父目录标签）。

`filename_compute_type`（`security/selinux/ss/services.c:filename_compute_type`）是第四档：带 `objname` 的调用会再查一次按文件名匹配的 transition 规则。

```c
// security/selinux/hooks.c:2393-2437
	if (old_crsec->exec_sid) {
		new_crsec->sid = old_crsec->exec_sid;
		/* Reset exec SID on execve. */
		new_crsec->exec_sid = 0;

		/* Fail on NNP or nosuid if not an allowed transition. */
		rc = check_nnp_nosuid(bprm, old_crsec, new_crsec);
		if (rc)
			return rc;
	} else {
		/* Check for a default transition on this program. */
		rc = security_transition_sid(old_crsec->sid,
					     isec->sid, SECCLASS_PROCESS, NULL,
					     &new_crsec->sid);
		if (rc)
			return rc;

		/*
		 * Fallback to old SID on NNP or nosuid if not an allowed
		 * transition.
		 */
		rc = check_nnp_nosuid(bprm, old_crsec, new_crsec);
		if (rc)
			new_crsec->sid = old_crsec->sid;
	}

	ad.type = LSM_AUDIT_DATA_FILE;
	ad.u.file = bprm->file;

	if (new_crsec->sid == old_crsec->sid) {
		rc = avc_has_perm(old_crsec->sid, isec->sid, isec->sclass,
				  FILE__EXECUTE_NO_TRANS, &ad);
		if (rc)
			return rc;
	} else {
		/* Check permissions for the transition. */
		rc = avc_has_perm(old_crsec->sid, new_crsec->sid,
				  SECCLASS_PROCESS, PROCESS__TRANSITION, &ad);
		if (rc)
			return rc;

		rc = avc_has_perm(new_crsec->sid, isec->sid, isec->sclass,
				  FILE__ENTRYPOINT, &ad);
		if (rc)
			return rc;
```

`selinux_bprm_creds_for_exec` 从 `security/selinux/hooks.c:selinux_bprm_creds_for_exec` 开始，这里是它的判定部分。三步权限检查，顺序不能换：

1. 老域 → 新域，`PROCESS__TRANSITION`；
2. 新域 → 可执行文件，`FILE__ENTRYPOINT`。

如果 SID 没变，走的是 `FILE__EXECUTE_NO_TRANS`。所以「同一域内 exec」和「跨域 exec」在策略里是两条不同的规则，很多「exec 报 Permission denied」的排查就卡在这里。

`check_nnp_nosuid` 是 `no_new_privs` 和 nosuid 挂载的兜底：过渡不允许时退回老 SID 而不是直接失败，保证 NNP 不会被用来绕过域隔离。

## 23.12 一条 avc: denied 怎么读

```c
// security/selinux/avc.c:655-688
static void avc_audit_pre_callback(struct audit_buffer *ab, void *a)
{
	struct common_audit_data *ad = a;
	struct selinux_audit_data *sad = ad->selinux_audit_data;
	u32 av = sad->audited, perm;
	const char *const *perms;
	u32 i;

	audit_log_format(ab, "avc:  %s ", sad->denied ? "denied" : "granted");

	if (av == 0) {
		audit_log_format(ab, " null");
		return;
	}

	perms = secclass_map[sad->tclass-1].perms;

	audit_log_format(ab, " {");
	i = 0;
	perm = 1;
	while (i < (sizeof(av) * 8)) {
		if ((perm & av) && perms[i]) {
			audit_log_format(ab, " %s", perms[i]);
			av &= ~perm;
		}
		i++;
		perm <<= 1;
	}

	if (av)
		audit_log_format(ab, " 0x%x", av);

	audit_log_format(ab, " } for ");
}

```

`{ }` 里的权限名是从 `secclass_map`（`security/selinux/include/classmap.h:secclass_map`）里按位取出来的。这就是为什么同一个 `tclass=file` 的记录里可能出现 `read`、`write`、`open`、`execute`——它们是同一位图的不同位。

```c
// security/selinux/avc.c:696-751
static void avc_audit_post_callback(struct audit_buffer *ab, void *a)
{
	struct common_audit_data *ad = a;
	struct selinux_audit_data *sad = ad->selinux_audit_data;
	char *scontext = NULL;
	char *tcontext = NULL;
	const char *tclass = NULL;
	u32 scontext_len;
	u32 tcontext_len;
	int rc;

	rc = security_sid_to_context(sad->ssid, &scontext,
				     &scontext_len);
	if (rc)
		audit_log_format(ab, " ssid=%d", sad->ssid);
	else
		audit_log_format(ab, " scontext=%s", scontext);

	rc = security_sid_to_context(sad->tsid, &tcontext,
				     &tcontext_len);
	if (rc)
		audit_log_format(ab, " tsid=%d", sad->tsid);
	else
		audit_log_format(ab, " tcontext=%s", tcontext);

	tclass = secclass_map[sad->tclass-1].name;
	audit_log_format(ab, " tclass=%s", tclass);

	if (sad->denied)
		audit_log_format(ab, " permissive=%u", sad->result ? 0 : 1);

	trace_selinux_audited(sad, scontext, tcontext, tclass);
	kfree(tcontext);
	kfree(scontext);

	/* in case of invalid context report also the actual context string */
	rc = security_sid_to_context_inval(sad->ssid, &scontext,
					   &scontext_len);
	if (!rc && scontext) {
		if (scontext_len && scontext[scontext_len - 1] == '\0')
			scontext_len--;
		audit_log_format(ab, " srawcon=");
		audit_log_n_untrustedstring(ab, scontext, scontext_len);
		kfree(scontext);
	}

	rc = security_sid_to_context_inval(sad->tsid, &scontext,
					   &scontext_len);
	if (!rc && scontext) {
		if (scontext_len && scontext[scontext_len - 1] == '\0')
			scontext_len--;
		audit_log_format(ab, " trawcon=");
		audit_log_n_untrustedstring(ab, scontext, scontext_len);
		kfree(scontext);
	}
}
```

`scontext`、`tcontext`、`tclass`、`permissive=` 四个字段在 `avc_audit_post_callback` 里拼出来。`srawcon=` 和 `trawcon=` 只在 context 解析失败时才出现。

```c
// security/selinux/include/avc.h:64-100
static inline u32 avc_audit_required(u32 requested,
				     const struct av_decision *avd, int result,
				     u32 auditdeny, u32 *deniedp)
{
	u32 denied, audited;

	if (avd->flags & AVD_FLAGS_NEVERAUDIT)
		return 0;

	denied = requested & ~avd->allowed;
	if (unlikely(denied)) {
		audited = denied & avd->auditdeny;
		/*
		 * auditdeny is TRICKY!  Setting a bit in
		 * this field means that ANY denials should NOT be audited if
		 * the policy contains an explicit dontaudit rule for that
		 * permission.  Take notice that this is unrelated to the
		 * actual permissions that were denied.  As an example lets
		 * assume:
		 *
		 * denied == READ
		 * avd.auditdeny & ACCESS == 0 (not set means explicit rule)
		 * auditdeny & ACCESS == 1
		 *
		 * We will NOT audit the denial even though the denied
		 * permission was READ and the auditdeny checks were for
		 * ACCESS
		 */
		if (auditdeny && !(auditdeny & avd->auditdeny))
			audited = 0;
	} else if (result)
		audited = denied = requested;
	else
		audited = requested & avd->auditallow;
	*deniedp = denied;
	return audited;
}
```

`avc_audit_required` 决定这条判定到底要不要写日志。`dontaudit` 的语义比较绕，注释里那个例子值得读一遍：它判的是 `auditdeny && !(auditdeny & avd->auditdeny)`，也就是「除了显式 dontaudit 的位之外，被拒的权限都要审计」。

一条典型记录：

```text
type=AVC msg=audit(1733550000.123:456): avc:  denied  { read } for  pid=1234 comm="cat" name="shadow" dev="sda1" ino=1234 scontext=unconfined_u:system_r:unconfined_t:s0 tcontext=system_u:object_r:shadow_t:s0 tclass=file permissive=0
```

读法：`unconfined_t` 这个域对 `shadow_t` 这个 file 类型的对象请求 `read`，策略不允许，且当前不是 permissive。`permissive=0` 只在 `sad->denied` 非零时才打印。

定位到策略：

```bash
# 这条 allow 规则存在吗
sesearch -A -s unconfined_t -t shadow_t -c file -p read

# 谁被允许了
sesearch -A -t shadow_t -c file -p read

# 让 auditd 把同一个 comm 的记录聚起来
ausearch -m AVC -c cat -ts recent
```

`sesearch` 和 `ausearch` 来自 setools 与 audit 包，是用户态工具，不在这棵树里。内核这边能给你的入口是 23.14 里的 `/sys/fs/selinux/access`。

## 23.13 容器里的 SELinux 标签

先说清楚一件事：`container_t`、`spc_t` 这些标签不在这棵内核树里（我在 `security/` 和 `Documentation/` 下 grep 过，一个都没有）。它们来自 container-selinux 和 docker 打包的策略文件。内核只提供机制。

内核提供的机制有三块。

第一块是挂载点标签。

```c
// security/selinux/hooks.c:1048-1077
	switch (token) {
	case Opt_context:
		if (opts->context_sid || opts->defcontext_sid)
			goto err;
		dst_sid = &opts->context_sid;
		break;
	case Opt_fscontext:
		if (opts->fscontext_sid)
			goto err;
		dst_sid = &opts->fscontext_sid;
		break;
	case Opt_rootcontext:
		if (opts->rootcontext_sid)
			goto err;
		dst_sid = &opts->rootcontext_sid;
		break;
	case Opt_defcontext:
		if (opts->context_sid || opts->defcontext_sid)
			goto err;
		dst_sid = &opts->defcontext_sid;
		break;
	default:
		WARN_ON(1);
		return -EINVAL;
	}
	rc = security_context_str_to_sid(s, dst_sid, GFP_KERNEL);
	if (rc)
		pr_warn("SELinux: security_context_str_to_sid (%s) failed with errno=%d\n",
			s, rc);
	return rc;
```

`context=`、`fscontext=`、`rootcontext=`、`defcontext=` 四个挂载选项在这里被解析成 SID。注意 `context=` 和 `defcontext=` 互斥（一起给会 `goto err`）——前者覆盖整个文件系统，后者只影响新创建对象。

第二块是 overlayfs 的 copy-up。

```c
// security/selinux/hooks.c:3720-3738
static int selinux_inode_copy_up(struct dentry *src, struct cred **new)
{
	struct lsm_prop prop;
	struct cred_security_struct *crsec;
	struct cred *new_creds = *new;

	if (new_creds == NULL) {
		new_creds = prepare_creds();
		if (!new_creds)
			return -ENOMEM;
	}

	crsec = selinux_cred(new_creds);
	/* Get label from overlay inode and set it in create_sid */
	selinux_inode_getlsmprop(d_inode(src), &prop);
	crsec->create_sid = prop.selinux.secid;
	*new = new_creds;
	return 0;
}
```

容器镜像层的文件第一次被写时，overlayfs 要把它复制到 upper 层。SELinux 在这里把上层 inode 的标签塞进 `create_sid`，让新文件继承它。

紧接着的 `selinux_inode_copy_up_xattr`（`security/selinux/hooks.c:selinux_inode_copy_up_xattr`）把 lower 层带来的 `security.selinux` xattr 丢掉（返回 `-ECANCELED`），避免旧标签盖掉刚算出来的。

第三块是 backing file 复核。

```c
// security/selinux/include/objsec.h:89-99
struct backing_file_security_layer {
	struct path path; /* this layer's real path */
	u32 mounter_sid; /* SID of the mounter that opened it */
	u32 fd_sid; /* SID of its open file description */
};

struct backing_file_security_struct {
	u32 uf_sid; /* top-level user file fsec->sid */
	u32 layer_count; /* number of intermediate backing files */
	struct backing_file_security_layer *layers;
};
```

v7.1 之后，overlayfs 上被 mmap 的文件会在 `mprotect()` 时逐层重新校验中间 backing file（`82544d36b172`、`78fc54b934bf`）。这个结构体记录每一层的 `path`、挂载者 SID 和 fd SID，就是给「容器里改 mprotect 权限」这类路径兜底。

还有一点值得单独说：audit 的控制面只认初始 user namespace。

```c
// kernel/audit.c:1076-1088
	/* Only support initial user namespace for now. */
	/*
	 * We return ECONNREFUSED because it tricks userspace into thinking
	 * that audit was not configured into the kernel.  Lots of users
	 * configure their PAM stack (because that's what the distro does)
	 * to reject login if unable to send messages to audit.  If we return
	 * ECONNREFUSED the PAM stack thinks the kernel does not have audit
	 * configured in and will let login proceed.  If we return EPERM
	 * userspace will reject all logins.  This should be removed when we
	 * support non init namespaces!!
	 */
	if (current_user_ns() != &init_user_ns)
		return -ECONNREFUSED;
```

容器里没有独立的 audit 规则视图，规则下发和日志汇聚都在宿主机。所以排查容器 SELinux 问题得去宿主机看 `ausearch`，在容器里是找不到那条 `avc: denied` 的。

## 23.14 动手

```bash
# 当前进程和文件的标签
id -Z
ls -Z /etc/shadow
ps -eZ | head

# 全局开关与策略版本
cat /sys/fs/selinux/enforce
cat /sys/fs/selinux/policyvers
```

`/sys/fs/selinux/enforce` 的读实现很短：

```c
// security/selinux/selinuxfs.c:120-129
static ssize_t sel_read_enforce(struct file *filp, char __user *buf,
				size_t count, loff_t *ppos)
{
	char tmpbuf[TMPBUFLEN];
	ssize_t length;

	length = scnprintf(tmpbuf, TMPBUFLEN, "%d",
			   enforcing_enabled());
	return simple_read_from_buffer(buf, count, ppos, tmpbuf, length);
}
```

写路径（`security/selinux/selinuxfs.c:sel_write_enforce`）要求 `SECURITY__SETENFORCE` 权限，而且每次翻转都会写一条 `AUDIT_MAC_STATUS` 记录并 `avc_ss_reset(0)` 清掉 AVC。所以切 enforcing 之后的第一批判定会慢一下。

直接问内核要一次判定结果，不做任何实际操作：

```bash
printf 'unconfined_t shadow_t file' > /sys/fs/selinux/access
# 输出形如：ffffffff ffffffff 0 0 1 0
#           allowed auditallow auditdeny seqno flags
```

```c
// security/selinux/selinuxfs.c:778-824
static ssize_t sel_write_access(struct file *file, char *buf, size_t size)
{
	char *scon = NULL, *tcon = NULL;
	u32 ssid, tsid;
	u16 tclass;
	struct av_decision avd;
	ssize_t length;

	length = avc_has_perm(current_sid(), SECINITSID_SECURITY,
			      SECCLASS_SECURITY, SECURITY__COMPUTE_AV, NULL);
	if (length)
		goto out;

	length = -ENOMEM;
	scon = kzalloc(size + 1, GFP_KERNEL);
	if (!scon)
		goto out;

	length = -ENOMEM;
	tcon = kzalloc(size + 1, GFP_KERNEL);
	if (!tcon)
		goto out;

	length = -EINVAL;
	if (sscanf(buf, "%s %s %hu", scon, tcon, &tclass) != 3)
		goto out;

	length = security_context_str_to_sid(scon, &ssid, GFP_KERNEL);
	if (length)
		goto out;

	length = security_context_str_to_sid(tcon, &tsid, GFP_KERNEL);
	if (length)
		goto out;

	security_compute_av_user(ssid, tsid, tclass, &avd);

	length = scnprintf(buf, SIMPLE_TRANSACTION_LIMIT,
			  "%x %x %x %x %u %x",
			  avd.allowed, 0xffffffff,
			  avd.auditallow, avd.auditdeny,
			  avd.seqno, avd.flags);
out:
	kfree(tcon);
	kfree(scon);
	return length;
}

```

注意它用的是 `security_compute_av_user`，不走 AVC，也不走每任务 AVD 缓存。所以这是看「策略本身怎么写」的最干净入口。

v7.4 里 `/sys/fs/selinux/policy` 和 `status` 两个节点被标成不可变：

```c
// security/selinux/selinuxfs.c:1813-1822
static void sel_mark_immutable(struct dentry *root, const char *name)
{
	struct qstr q = QSTR(name);
	struct dentry *dentry = try_lookup_noperm(&q, root);

	if (!IS_ERR_OR_NULL(dentry)) {
		d_inode(dentry)->i_flags |= S_IMMUTABLE;
		dput(dentry);
	}
}
```

```c
// security/selinux/selinuxfs.c:1863-1864
	sel_mark_immutable(sb->s_root, "status");
	sel_mark_immutable(sb->s_root, "policy");
```

配合 `c6ce4378f20a`（拒绝以可写方式打开 policy 文件），selinuxfs 现在对这两个节点的写路径是整条封死的。老脚本里 `cp policy /sys/fs/selinux/load` 之后顺手 `chmod` 之类的做法会直接失败。

## 23.15 小结

- 标签在内核里是 `struct context`（user / role / type / range），对象上只存 u32 的 SID。
- 新对象的标签在 `security_inode_init_security` 里算，三条分支：挂载点标签 → `create_sid` → 策略 transition 规则。
- 判定结果是 `struct av_decision`，只有 5 个 u32。
- 策略判定本身（双层 ebitmap × avtab）太贵，所以有 AVC；v6.16 之后路径查找还有一层每任务 4 槽的目录 AVD 缓存。
- permissive、neveraudit、全局 enforcing 是三个不同层次的开关，作用域分别是域、域、全局。
- `execve` 换域需要 `PROCESS__TRANSITION` 和 `FILE__ENTRYPOINT` 两条 allow。
- 一条 `avc: denied` 的四个关键字段：`scontext`、`tcontext`、`tclass`、`{ perms }`。

## 23.16 v7.4 相对老文章的改动

| 改动 | 老文章（多为 4.x / 5.x） | v7.4-rc3 |
| --- | --- | --- |
| 判定缓存 | 只有 AVC 一层 | v6.16 加了每任务 AVD 缓存（`task_avdcache_*`，只缓存目录，4 槽） |
| 任务安全结构 | `task_security_struct` 里有 `sid` | v6.18 改名 `cred_security_struct`；新的 `task_security_struct` 只剩 `avdcache` |
| 初始化 | 都在 `selinux_init` | v6.19 拆出 `security/selinux/initcalls.c`，selinuxfs 与网络标签注册挂到 `device_initcall` |
| `avc_has_perm_noaudit` | `requested == 0` 时静默放行 | v7.3 起 `WARN_ON` 并返回全拒全审计判定（`8861db305103`） |
| AVC 序号 | `latest_notif` 普通读 | v7.3 改为 `READ_ONCE`，明确「写者持锁、读者采样」（`1ca924044bf0`） |
| xperms 审计 | 不看 neveraudit | v7.4-rc1 起 `avc_xperms_audit_required()` 检查 neveraudit（`7e3e23305d13`） |
| selinuxfs | `policy` / `status` 可写打开 | v7.4-rc1 标记 `S_IMMUTABLE`，并拒绝可写打开 policy（`8be71e1ba093`、`c6ce4378f20a`） |
| overlayfs | copy-up 只继承 xattr | v7.1 起 backing file 逐层复核 mprotect（`82544d36b172`） |
| 策略加载校验 | 宽松 | v7.4 一整批 load 期校验：permissive / neveraudit type、role / user 位图越界、重复符号值、class 权限值覆盖 |

## 23.17 下一章

密钥、加密和审计这三块在 SELinux 之外：keyring 负责把密钥放进内核并管住生命周期，crypto API 负责算法实现的选择与复用，audit 负责把一次系统调用变成可查询的记录。

三者之间有实际的接缝——`ALG_SET_KEY_BY_KEY_SERIAL` 让 AF_ALG 直接用 keyring 里的密钥，SELinux 的 `key` 类权限又决定谁能往 keyring 里放东西。

这一站到此结束。下一站进入虚拟化：[25 KVM：一条指令怎么变成 VM exit](../../L12-virtualization/learning-path/25-KVM-一条指令怎么变成VM-exit.md)。
