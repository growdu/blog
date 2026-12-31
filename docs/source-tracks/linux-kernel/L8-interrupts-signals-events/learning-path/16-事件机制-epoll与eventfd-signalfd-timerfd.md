---
description: "epoll 到底快在哪：注册一次、就绪链表攒着；epitem 挂在红黑树、就绪链表、被监听 fd 的等待队列三处；rdllist 与 ovflist 怎么配合无锁扫描；ET 与 LT 差在哪；eventfd、signalfd、timerfd 三个通知 fd。"
---

# 事件机制：epoll 与 eventfd、signalfd、timerfd

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 事件机制全链路：`poll`/`select` 每次调用重扫 fd 数组的代价在哪；`epoll_create1` 创建的 `struct eventpoll` 里到底有哪些字段；`struct epitem` 为什么同时挂在 rbtree、就绪链表和被监听 fd 的等待队列上；`epoll_ctl(ADD)` 的五步；`ep_poll_callback` 怎么把事件挂进就绪链表；`rdllist` 与 `ovflist` 两条链表如何配合无锁扫描；`epoll_wait` 的等待循环；ET 与 LT 在 `ep_deliver_event` 里的那一行差别；`EPOLLONESHOT` 怎么把 fd 暂时禁掉；`eventfd` 的 64 位计数器与 `EFD_SEMAPHORE`；`signalfd` 怎么把信号从 pending 队列摘走；`timerfd` 怎么用 hrtimer 造一个可读事件。 | 2026-12-07 |

> 目标：把「用户态怎么高效地等一堆事件」拆到字段与函数这一层。读完你应该能回答：
>
> - `poll` 和 `epoll` 的差别，究竟是「少扫了几次」还是「少注册了几次」？
> - 一个 fd 被 `epoll_ctl(ADD)` 之后，内核里多了哪几样东西？分别挂在谁身上？
> - 事件是怎么从「驱动说可读了」变成「`epoll_wait` 返回」的？中间经过几个队列？
> - ET 和 LT 的差别，在内核里到底体现在哪一行？
> - `EPOLLONESHOT` 是怎么实现的？为什么它不是靠一个独立的标志位？
> - `eventfd`、`signalfd`、`timerfd` 三个的共同点是什么？各自的状态存在哪个字段？
> - 为什么 `signalfd` 读到的信号，普通 signal handler 就收不到了？
>
> 行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`）。

## 16.1 先把话说清楚：这四个东西各是什么

「事件机制」这个词在内核里指好几件事，混着读会乱。这一站要读的是**用户态视角**的那一层：

| 名字 | 它是什么 | 状态存在哪 |
| --- | --- | --- |
| `poll`/`select` | 一次性等待 N 个 fd | 无状态，全在用户态数组里 |
| `epoll` | 常驻的等待集合 | `struct eventpoll` + 每个 fd 一个 `struct epitem` |
| `eventfd` | 一个能当 fd 用的 64 位计数器 | `ctx->count` |
| `signalfd` | 把待处理信号变成可读事件 | 信号的 pending 队列（内核原有） |
| `timerfd` | 把「过一会儿」变成可读事件 | `ctx->ticks` |

四个里有三个是 **fd**。它们和 socket、pipe 一样能塞进 `epoll`，
所以「等 socket 可读」和「等一个信号」可以放进同一个 `epoll_wait` 里等。

这一节的其余部分按这个顺序走：先看 `poll` 的代价（16.2），
再进 `epoll` 的数据结构（16.3），然后是完整链路（16.4 到 16.7），
接着是 ET/LT/ONESHOT 三个标志位（16.8、16.9），
最后是那三个 fd（16.10 到 16.12）。

## 16.2 poll 的代价：每次调用都要重扫一遍

`poll` 的系统调用把用户的 `struct pollfd` 数组搬进内核，
逐个调 `f_op->poll()` 问一遍「你现在有事件吗」，然后把没事件的那些 fd
挂进各自的等待队列，睡下。

`fs/select.c` 里的主循环长这样：

```c
// fs/select.c:902-968
	for (;;) {
		struct poll_list *walk;
		bool can_busy_loop = false;

		for (walk = list; walk != NULL; walk = walk->next) {
			struct pollfd * pfd, * pfd_end;

			pfd = walk->entries;
			pfd_end = pfd + walk->len;
			for (; pfd != pfd_end; pfd++) {
				__poll_t mask;
				/*
				 * Fish for events. If we found one, record it
				 * and kill poll_table->_qproc, so we don't
				 * needlessly register any other waiters after
				 * this. They'll get immediately deregistered
				 * when we break out and return.
				 */
				mask = do_pollfd(pfd, pt, &can_busy_loop, busy_flag);
				pfd->revents = mangle_poll(mask);
				if (mask) {
					count++;
					pt->_qproc = NULL;
					/* found something, stop busy polling */
					busy_flag = 0;
					can_busy_loop = false;
				}
			}
		}
		/*
		 * All waiters have already been registered, so don't provide
		 * a poll_table->_qproc to them on the next loop iteration.
		 */
		pt->_qproc = NULL;
		if (!count) {
			count = wait->error;
			if (signal_pending(current))
				count = -ERESTARTNOHAND;
		}
		if (count || timed_out)
			break;

		/* only if found POLL_BUSY_LOOP sockets && not out of time */
		if (can_busy_loop && !need_resched()) {
			if (!busy_start) {
				busy_start = busy_loop_current_time();
				continue;
			}
			if (!busy_loop_timeout(busy_start))
				continue;
		}
		busy_flag = 0;

		/*
		 * If this is the first loop and we have a timeout
		 * given, then we convert to ktime_t and set the to
		 * pointer to the expiry value.
		 */
		if (end_time && !to) {
			expire = timespec64_to_ktime(*end_time);
			to = &expire;
		}

		if (!poll_schedule_timeout(wait, TASK_INTERRUPTIBLE, to, slack))
			timed_out = 1;
	}
	return count;
```

看出代价在哪了吗：**这个 for 循环在每次唤醒后都会重跑一遍**。
一个 fd 从「不可读」变成「可读」，唤醒线程，线程醒来后又把所有 fd 重扫一遍。
N 个 fd 里只要有一个活跃，N 次 `f_op->poll()` 调用就省不掉。

`poll` 的第二个代价是**注册也要重复做**：每次 `poll` 调用都要把
所有 fd 重新挂一遍等待队列，睡下去之前挂一遍，醒来之后又挂一遍。

`epoll` 换了个思路：**注册一次，就绪状态自己攒着**。

## 16.3 epoll 的数据结构：一个容器加三份挂载

`epoll_create1` 返回的是一个匿名 inode 的 fd，它的 `private_data`
指向一个 `struct eventpoll`：

```c
// fs/eventpoll.c:295-327
struct eventpoll {
	/*
	 * This mutex is used to ensure that files are not removed
	 * while epoll is using them. This is held during the event
	 * collection loop, the file cleanup path, the epoll file exit
	 * code and the ctl operations.
	 */
	struct mutex mtx;

	/* Wait queue used by sys_epoll_wait() */
	wait_queue_head_t wq;

	/* Wait queue used by file->poll() */
	wait_queue_head_t poll_wait;

	/* List of ready file descriptors */
	struct list_head rdllist;

	/* Lock which protects rdllist and ovflist */
	spinlock_t lock;

	/* Protect switching between rdllist and ovflist */
	seqcount_spinlock_t seq;

	/* RB tree root used to store monitored fd structs */
	struct rb_root_cached rbr;

	/*
	 * This is a single linked list that chains all the "struct epitem" that
	 * happened while transferring ready events to userspace w/out
	 * holding ->lock.
	 */
	struct epitem *ovflist;
```

这个结构可以分三块看：

- `rbr`（`struct rb_root_cached`）——**红黑树**，存着「我监听了哪些 fd」。
- `rdllist` + `ovflist`——**两条就绪链表**，存着「现在哪些 fd 有事件」。
- `mtx` / `lock` / `seq`——三把锁，16.7 会专门讲它们的分工。

`epoll_create1` 的入口很短：

```c
// fs/eventpoll.c:2540-2551
SYSCALL_DEFINE1(epoll_create1, int, flags)
{
	return do_epoll_create(flags);
}

SYSCALL_DEFINE1(epoll_create, int, size)
{
	if (size <= 0)
		return -EINVAL;

	return do_epoll_create(0);
}
```

注意老接口 `epoll_create(size)`：那个 `size` 参数**只用来判正负**，
`size <= 0` 报 `-EINVAL`，否则直接丢掉。所以老代码里写
`epoll_create(1024)` 里的 1024 完全没有作用。

真正分配结构体的是 `ep_alloc`：

```c
// fs/eventpoll.c:1435-1457
static int ep_alloc(struct eventpoll **pep)
{
	struct eventpoll *ep;

	ep = kzalloc_obj(*ep);
	if (unlikely(!ep))
		return -ENOMEM;

	mutex_init(&ep->mtx);
	spin_lock_init(&ep->lock);
	seqcount_spinlock_init(&ep->seq, &ep->lock);
	init_waitqueue_head(&ep->wq);
	init_waitqueue_head(&ep->poll_wait);
	INIT_LIST_HEAD(&ep->rdllist);
	ep->rbr = RB_ROOT_CACHED;
	ep->ovflist = EP_UNACTIVE_PTR;	/* not scanning */
	ep->user = get_current_user();
	refcount_set(&ep->refcount, 1);

	*pep = ep;

	return 0;
}
```

`ep->ovflist = EP_UNACTIVE_PTR` 这一行是整个就绪链表状态机的起点，
16.6 讲。

### 16.3.1 一个被监听的 fd 对应一个 epitem

`struct epitem` 是「一次注册」的完整记录：

```c
// fs/eventpoll.c:252-288
struct epitem {
	union {
		/* RB tree node links this structure to the eventpoll RB tree */
		struct rb_node rbn;
		/* Used to free the struct epitem */
		struct rcu_head rcu;
	};

	/* Link on the owning eventpoll's ready list (ep->rdllist). */
	struct list_head rdllink;

	/*
	 * Link on the owning eventpoll's scan-overflow list (ep->ovflist),
	 * EP_UNACTIVE_PTR when not linked. See epi_on_ovflist() /
	 * epi_clear_ovflist() and the "Ready-list state machine" section
	 * in the top-of-file banner.
	 */
	struct epitem *ovflist_next;

	/* The file descriptor information this item refers to */
	struct epoll_key ffd;

	/* List containing poll wait queues */
	struct eppoll_entry *pwqlist;

	/* The "container" of this item */
	struct eventpoll *ep;

	/* List header used to link this item to the "struct file" items list */
	struct hlist_node fllink;

	/* wakeup_source used when EPOLLWAKEUP is set */
	struct wakeup_source __rcu *ws;

	/* The structure that describe the interested events and the source fd */
	struct epoll_event event;
};
```

四个字段值得停下来：

- `rbn`——挂进 `ep->rbr` 红黑树的节点。查「这个 fd 在不在集合里」靠它。
- `rdllink`——挂进 `ep->rdllist` 就绪链表的节点。就绪时用它。
- `pwqlist`——挂进**被监听 fd 自己的等待队列**的那些节点。
- `event`——用户注册的事件掩码和数据，原样存着。

`rbn` 和 `rcu` 放在一个 `union` 里：红黑树节点用完就 `kfree_rcu`，
两者不会同时活着，省下一条 cache line。

### 16.3.2 挂到别人等待队列上的那一节

`pwqlist` 指向的东西是 `struct eppoll_entry`：

```c
// fs/eventpoll.c:229-244
struct eppoll_entry {
	/* List header used to link this structure to the "struct epitem" */
	struct eppoll_entry *next;

	/* The "base" pointer is set to the container "struct epitem" */
	struct epitem *base;

	/*
	 * Wait queue item that will be linked to the target file wait
	 * queue head.
	 */
	wait_queue_entry_t wait;

	/* The wait queue head that linked the "wait" wait queue item */
	wait_queue_head_t *whead;
};
```

它是「epoll 在某个 fd 的等待队列上占的一个位置」。
`wait` 这个 `wait_queue_entry_t` 里装的唤醒函数就是 `ep_poll_callback`——
16.5 的主角。

所以一个 fd 被注册之后，内核里多了**三样**东西：

| 挂在哪 | 用什么挂 | 干什么用 |
| --- | --- | --- |
| `ep->rbr` 红黑树 | `epi->rbn` | 查重、删除时定位 |
| 被监听 fd 的等待队列 | `epi->pwqlist` 串起的一串 `eppoll_entry` | 有事件时回调 `ep_poll_callback` |
| `ep->rdllist` 就绪链表 | `epi->rdllink` | 事件就绪时挂进来，等着被取走 |

### 16.3.3 红黑树的排序键

红黑树按 `(file 指针, fd 号)` 排序。先比 `file *`：

```c
// fs/eventpoll.c:554-558
static inline int ep_cmp_ffd(struct epoll_key *p1, struct epoll_key *p2)
{
	return (p1->file > p2->file ? +1:
	        (p1->file < p2->file ? -1 : p1->fd - p2->fd));
}
```

为什么先比 `file *` 而不是先比 `fd`？因为同一个 fd 号在 `dup` 之后
会指向不同的 `file`，而同一个 `file` 可以被多个 fd 指到。
先比指针能保证「同一个 file 的多个 fd 挨在一起」，
`epoll_ctl(DEL)` 时按 fd 号精确删除才不会误伤。

## 16.4 epoll_ctl(ADD) 做了哪几步

系统调用入口：

```c
// fs/eventpoll.c:2765-2775
SYSCALL_DEFINE4(epoll_ctl, int, epfd, int, op, int, fd,
		struct epoll_event __user *, event)
{
	struct epoll_event epds;

	if (ep_op_has_event(op) &&
	    copy_from_user(&epds, event, sizeof(struct epoll_event)))
		return -EFAULT;

	return do_epoll_ctl(epfd, op, fd, &epds, false);
}
```

`ep_op_has_event(op)` 对 `EPOLL_CTL_DEL` 返回假——DEL 不带事件掩码，
所以不用从用户态拷贝。判断逻辑在 `include/linux/eventpoll.h:ep_op_has_event`。

往下走是真正干活的 `do_epoll_ctl_file`。它先做三道检查：

```c
// fs/eventpoll.c:2665-2691
	/* The target file descriptor must support poll */
	if (!file_can_poll(tf->file))
		return -EPERM;

	/* Check if EPOLLWAKEUP is allowed */
	if (ep_op_has_event(op))
		ep_take_care_of_epollwakeup(epds);

	/*
	 * The @f file must itself be an eventpoll, and we do not permit
	 * adding an epoll file descriptor inside itself.
	 */
	if (f == tf->file || !is_file_epoll(f))
		return -EINVAL;

	/*
	 * epoll adds to the wakeup queue at EPOLL_CTL_ADD time only,
	 * so EPOLLEXCLUSIVE is not allowed for a EPOLL_CTL_MOD operation.
	 * Also, nested exclusive wakeups are not supported.
	 */
	if (ep_op_has_event(op) && (epds->events & EPOLLEXCLUSIVE)) {
		if (op == EPOLL_CTL_MOD)
			return -EINVAL;
		if (op == EPOLL_CTL_ADD && (is_file_epoll(tf->file) ||
				(epds->events & ~EPOLLEXCLUSIVE_OK_BITS)))
			return -EINVAL;
	}
```

第一道 `file_can_poll(tf->file)`：被监听的 fd 必须有 `.poll` 方法，
否则返回 `-EPERM`。这就是为什么普通文件（磁盘上的文件）不能进 `epoll`。

接着按 op 分发：

```c
// fs/eventpoll.c:2703-2739
	epi = ep_find(ep, tf);

	error = -EINVAL;
	switch (op) {
	case EPOLL_CTL_ADD:
		if (!epi) {
			epds->events |= EPOLLERR | EPOLLHUP;
			error = ep_insert(&ctx, ep, epds, tf, full_check);
		} else
			error = -EEXIST;
		break;
	case EPOLL_CTL_DEL:
		if (epi) {
			/*
			 * The eventpoll itself is still alive: the refcount
			 * can't go to zero here.
			 */
			ep_remove(ep, epi);
			error = 0;
		} else {
			error = -ENOENT;
		}
		break;
	case EPOLL_CTL_MOD:
		if (epi) {
			if (!(epi->event.events & EPOLLEXCLUSIVE)) {
				epds->events |= EPOLLERR | EPOLLHUP;
				error = ep_modify(ep, epi, epds);
			}
		} else
			error = -ENOENT;
		break;
	}

	ep_ctl_unlock(&ctx, ep, full_check);
	return error;
}
```

`EPOLL_CTL_ADD` 分支里有两行容易看漏：

```c
epds->events |= EPOLLERR | EPOLLHUP;
```

内核**强行**把 `EPOLLERR` 和 `EPOLLHUP` 加进用户给的掩码。
所以你注册 `EPOLLIN` 一个位，实际生效的是 `EPOLLIN | EPOLLERR | EPOLLHUP`。
对端关闭连接时你会收到 `EPOLLHUP`，哪怕你从来没要过它。

现在进 `ep_insert`：

```c
// fs/eventpoll.c:1896-1974
static int ep_insert(struct ep_ctl_ctx *ctx, struct eventpoll *ep,
		     const struct epoll_event *event, struct epoll_key *tf,
		     int full_check)
{
	int error, pwake = 0;
	__poll_t revents;
	struct epitem *epi;
	struct ep_pqueue epq;
	struct eventpoll *tep = NULL;

	if (is_file_epoll(tf->file))
		tep = tf->file->private_data;

	lockdep_assert_irqs_enabled();

	epi = ep_alloc_epitem(ep, event, tf);
	if (IS_ERR(epi))
		return PTR_ERR(epi);

	error = ep_register_epitem(ctx, ep, epi, tep, full_check);
	if (error)
		return error;

	/* Reject the insert if the new link would create too many back-paths. */
	if (unlikely(full_check && reverse_path_check(ctx))) {
		ep_remove(ep, epi);
		return -EINVAL;
	}

	if (epi->event.events & EPOLLWAKEUP) {
		error = ep_create_wakeup_source(epi);
		if (error) {
			ep_remove(ep, epi);
			return error;
		}
	}

	/* Initialize the poll table using the queue callback */
	epq.epi = epi;
	init_poll_funcptr(&epq.pt, ep_ptable_queue_proc);

	/*
	 * Attach the item to the poll hooks and get current event bits.
	 * We can safely use the file* here because its usage count has
	 * been increased by the caller of this function. Note that after
	 * this operation completes, the poll callback can start hitting
	 * the new item.
	 */
	revents = ep_item_poll(epi, &epq.pt, 1);

	/* ep_ptable_queue_proc() signals allocation failure by clearing epq.epi. */
	if (unlikely(!epq.epi)) {
		ep_remove(ep, epi);
		return -ENOMEM;
	}

	/* Drop the new item onto the ready list if it is already ready. */
	spin_lock_irq(&ep->lock);

	ep_set_busy_poll_napi_id(epi);

	if (revents && !ep_is_linked(epi)) {
		list_add_tail(&epi->rdllink, &ep->rdllist);
		ep_pm_stay_awake(epi);

		if (waitqueue_active(&ep->wq))
			wake_up(&ep->wq);
		if (waitqueue_active(&ep->poll_wait))
			pwake++;
	}

	spin_unlock_irq(&ep->lock);

	/* We have to call this outside the lock */
	if (pwake)
		ep_poll_safewake(ep, NULL, 0);

	return 0;
}
```

拆开看是五步：

1. `ep_alloc_epitem` 分配 `epitem`，顺便查 `max_user_watches` 配额。
2. `ep_register_epitem` 把它挂进红黑树，并挂到被监听 fd 的 `f_ep` 链表上。
3. 建 `poll_table`，**这一步才会真的挂等待队列**。
4. `ep_item_poll` 立刻探一次当前状态——ADD 时 fd 可能已经可读了。
5. 探到就绪就挂进 `rdllist`，并唤醒等着的人。

第 4 步值得注意：`ep_item_poll` 会调用目标 fd 的 `f_op->poll()`，
而这个调用会把 `poll_table` 传下去，驱动在 `poll` 里调 `poll_wait()`
挂等待队列。第 3 步和第 4 步是**同一个调用**里完成的：

```c
// fs/eventpoll.c:1609-1634
static void ep_ptable_queue_proc(struct file *file, wait_queue_head_t *whead,
				 poll_table *pt)
{
	struct ep_pqueue *epq = container_of(pt, struct ep_pqueue, pt);
	struct epitem *epi = epq->epi;
	struct eppoll_entry *pwq;

	if (unlikely(!epi))	// an earlier allocation has failed
		return;

	pwq = kmem_cache_alloc(pwq_cache, GFP_KERNEL);
	if (unlikely(!pwq)) {
		epq->epi = NULL;
		return;
	}

	init_waitqueue_func_entry(&pwq->wait, ep_poll_callback);
	pwq->whead = whead;
	pwq->base = epi;
	if (epi->event.events & EPOLLEXCLUSIVE)
		add_wait_queue_exclusive(whead, &pwq->wait);
	else
		add_wait_queue(whead, &pwq->wait);
	pwq->next = epi->pwqlist;
	epi->pwqlist = pwq;
}
```

这里 `add_wait_queue_exclusive` 和 `add_wait_queue` 的区别，
只在 `EPOLLEXCLUSIVE` 标志位上（多把锁场景用）。

再看一眼 `ep_alloc_epitem` 里的配额检查：

```c
// fs/eventpoll.c:1821-1845
static struct epitem *ep_alloc_epitem(struct eventpoll *ep,
				      const struct epoll_event *event,
				      struct epoll_key *tf)
{
	struct epitem *epi;

	if (unlikely(percpu_counter_compare(&ep->user->epoll_watches,
					    max_user_watches) >= 0))
		return ERR_PTR(-ENOSPC);
	percpu_counter_inc(&ep->user->epoll_watches);

	epi = kmem_cache_zalloc(epi_cache, GFP_KERNEL);
	if (unlikely(!epi)) {
		percpu_counter_dec(&ep->user->epoll_watches);
		return ERR_PTR(-ENOMEM);
	}

	INIT_LIST_HEAD(&epi->rdllink);
	epi->ep = ep;
	epi->ffd = *tf;
	epi->event = *event;
	epi_clear_ovflist(epi);

	return epi;
}
```

`max_user_watches` 是**每个用户**（`ep->user`）的上限。超了返回 `-ENOSPC`，
不是 `-EMFILE`——因为不是 fd 耗尽，是 epoll 里的注册项耗尽。

这个上限不是固定常数，它在初始化时按机器内存算出来：

```c
// fs/eventpoll.c:3013-3023
static int __init eventpoll_init(void)
{
	struct sysinfo si;

	si_meminfo(&si);
	/*
	 * Allows top 4% of lomem to be allocated for epoll watches (per user).
	 */
	max_user_watches = (((si.totalram - si.totalhigh) / 25) << PAGE_SHIFT) /
		EP_ITEM_COST;
	BUG_ON(max_user_watches < 0);
```

即「低端内存的 4%」，再除以每个注册项的成本 `EP_ITEM_COST`
（一个 `epitem` 加一个 `eppoll_entry` 的大小）。
也可以直接看 `/proc/sys/fs/epoll/max_user_watches`。

## 16.5 事件怎么进就绪链表

驱动说「这个 fd 可读了」之后，最终会走到 `ep_poll_callback`。
它是 16.3.2 里那个 `wait_queue_entry_t` 里装的唤醒函数。

```c
// fs/eventpoll.c:1491-1500
static int ep_poll_callback(wait_queue_entry_t *wait, unsigned mode, int sync, void *key)
{
	int pwake = 0;
	struct epitem *epi = ep_item_from_wait(wait);
	struct eventpoll *ep = epi->ep;
	__poll_t pollflags = key_to_poll(key);
	unsigned long flags;
	int ewake = 0;

	spin_lock_irqsave(&ep->lock, flags);
```

`key_to_poll(key)` 把唤醒时传的 `void *key` 还原成事件位掩码。
唤醒方如果用 `wake_up_locked_poll(wqh, EPOLLIN)`，这里拿到的就是 `EPOLLIN`；
如果用普通的 `wake_up(wqh)`，`key` 是 `NULL`，`key_to_poll` 得到 0。

函数体分两段，先看**过滤**：

```c
// fs/eventpoll.c:1504-1520
	/*
	 * If the event mask does not contain any poll(2) event, we consider the
	 * descriptor to be disabled. This condition is likely the effect of the
	 * EPOLLONESHOT bit that disables the descriptor when an event is received,
	 * until the next EPOLL_CTL_MOD will be issued.
	 */
	if (!(epi->event.events & ~EP_PRIVATE_BITS))
		goto out_unlock;

	/*
	 * Check the events coming with the callback. At this stage, not
	 * every device reports the events in the "key" parameter of the
	 * callback. We need to be able to handle both cases here, hence the
	 * test for "key" != NULL before the event match test.
	 */
	if (pollflags && !(pollflags & epi->event.events))
		goto out_unlock;
```

第一道检查 `!(epi->event.events & ~EP_PRIVATE_BITS)`：
如果用户掩码里除了 `EPOLLONESHOT`/`EPOLLET` 这些私有位之外一个真实事件都没有，
说明这个 fd 被 `EPOLLONESHOT` 禁用了，直接返回。

第二道检查 `pollflags && !(pollflags & epi->event.events)`：
驱动报的事件**不在**用户订阅的掩码里，也不入队。
注意 `pollflags &&` 这个短路——`pollflags` 为 0 时（普通 `wake_up`）
**不做掩码过滤**，直接放行。这是 `signalfd` 之类不传 key 的场景。

再看**入队**：

```c
// fs/eventpoll.c:1522-1538
	/*
	 * If we are transferring events to userspace, we can hold no locks
	 * (because we're accessing user memory, and because of linux f_op->poll()
	 * semantics). All the events that happen during that period of time are
	 * chained in ep->ovflist and requeued later on.
	 */
	if (ep_is_scanning(ep)) {
		if (!epi_on_ovflist(epi)) {
			epi->ovflist_next = READ_ONCE(ep->ovflist);
			WRITE_ONCE(ep->ovflist, epi);
			ep_pm_stay_awake_rcu(epi);
		}
	} else if (!ep_is_linked(epi)) {
		/* In the usual case, add event to ready list. */
		list_add_tail(&epi->rdllink, &ep->rdllist);
		ep_pm_stay_awake_rcu(epi);
	}
```

`!ep_is_linked(epi)` 保证同一个 `epi` 不会重复挂在就绪链表上——
`ep_is_linked()` 就是判 `rdllink` 是否为空。

入队之后是唤醒：

```c
// fs/eventpoll.c:1540-1567
	/*
	 * Wake up ( if active ) both the eventpoll wait list and the ->poll()
	 * wait list.
	 */
	if (waitqueue_active(&ep->wq)) {
		if ((epi->event.events & EPOLLEXCLUSIVE) &&
					!(pollflags & POLLFREE)) {
			switch (pollflags & EPOLLINOUT_BITS) {
			case EPOLLIN:
				if (epi->event.events & EPOLLIN)
					ewake = 1;
				break;
			case EPOLLOUT:
				if (epi->event.events & EPOLLOUT)
					ewake = 1;
				break;
			case 0:
				ewake = 1;
				break;
			}
		}
		if (sync)
			wake_up_sync(&ep->wq);
		else
			wake_up(&ep->wq);
	}
	if (waitqueue_active(&ep->poll_wait))
		pwake++;
```

`wake_up(&ep->wq)` 唤醒的是**睡在 `epoll_wait` 上的那个线程**。

到这里，一次「驱动报告事件」到「线程被唤醒」就完成了。
但事件本身还在就绪链表上，得有人来取。

```mermaid
flowchart TD
    A["驱动报告可读"] --> B["ep_poll_callback"]
    B --> C{"正在扫描?"}
    C -->|"是"| D["ovflist (LIFO)"]
    C -->|"否"| E["rdllist (FIFO)"]
    D --> F["ep_done_scan 倒回 rdllist"]
    E --> G["wake_up(ep->wq)"]
    F --> G
```

## 16.6 两条就绪链表：rdllist 与 ovflist

这一节是 v7.4 这棵树里 `fs/eventpoll.c` 最值得读的部分。
文件开头有一大段自述，把状态机讲得很清楚：

```c
// fs/eventpoll.c:131-154
 * Ready-list state machine
 * ------------------------
 *
 * Readiness is tracked in two lists under ep->lock:
 *
 *   rdllist   - doubly-linked FIFO; the "current" ready list.
 *   ovflist   - singly-linked LIFO; used during a scan to catch
 *               events that arrive while rdllist is being iterated
 *               without ep->lock.
 *
 * Encoded in ep->ovflist:
 *   EP_UNACTIVE_PTR - no scan active; callback appends to rdllist.
 *   NULL            - scan active, no spill yet.
 *   pointer to epi  - scan active with spilled items (LIFO).
 *
 * Encoded in epi->ovflist_next:
 *   EP_UNACTIVE_PTR - epi is not on ovflist.
 *   otherwise       - next epi on ovflist (NULL at tail).
 *
 * ep_start_scan() flips "not scanning" to "scanning" and splices
 * rdllist into a caller-local scan_batch. ep_done_scan() drains ovflist
 * back to rdllist (list_add head-insert reverses LIFO to FIFO),
 * flips back to "not scanning", and re-splices any items the caller
 * left in scan_batch (e.g., level-triggered re-queues).
```

翻译成中文：

| 编码 | 含义 |
| --- | --- |
| `ep->ovflist == EP_UNACTIVE_PTR` | 没在扫描，事件直接进 `rdllist` |
| `ep->ovflist == NULL` | 在扫描，还没溢出 |
| `ep->ovflist == 某个 epi` | 在扫描，且有事件溢出到了这条 LIFO 单链表 |

为什么需要第二条链表？因为**拷贝到用户态时不能持锁**。
`ep_send_events` 要 `copy_to_user`，这可能触发缺页，可能睡。
这中间如果来新事件，总得有个地方放。

于是有了「扫描期」的概念。扫描开始：

```c
// fs/eventpoll.c:965-984
static void ep_start_scan(struct eventpoll *ep, struct list_head *scan_batch)
{
	/*
	 * Steal the ready list, and re-init the original one to the
	 * empty list. Also, set ep->ovflist to NULL so that events
	 * happening while looping w/out locks, are not lost. We cannot
	 * have the poll callback to queue directly on ep->rdllist,
	 * because we want the "sproc" callback to be able to do it
	 * in a lockless way.
	 */
	lockdep_assert_irqs_enabled();
	spin_lock_irq(&ep->lock);
	write_seqcount_begin(&ep->seq);

	list_splice_init(&ep->rdllist, scan_batch);
	ep_enter_scan(ep);

	write_seqcount_end(&ep->seq);
	spin_unlock_irq(&ep->lock);
}
```

`list_splice_init(&ep->rdllist, scan_batch)` 把就绪链表**整个偷走**，
放进一个函数局部变量 `scan_batch`（栈上的 `LIST_HEAD`）。
然后 `ep_enter_scan(ep)` 把 `ep->ovflist` 从 `EP_UNACTIVE_PTR` 改成 `NULL`。

此后 `ep_poll_callback` 发现 `ep_is_scanning(ep)` 为真，
就把事件挂到 `ovflist` 上，而不是 `rdllist`。

扫描结束：

```c
// fs/eventpoll.c:986-1034
static void ep_done_scan(struct eventpoll *ep,
			 struct list_head *scan_batch)
{
	struct epitem *epi, *nepi;

	spin_lock_irq(&ep->lock);
	/*
	 * During the time we spent inside the "sproc" callback, some
	 * other events might have been queued by the poll callback.
	 * We re-insert them inside the main ready-list here.
	 */
	for (nepi = READ_ONCE(ep->ovflist); (epi = nepi) != NULL; ) {
		nepi = epi->ovflist_next;
		epi_clear_ovflist(epi);
		/*
		 * Skip items that the caller already returned via @scan_batch
		 * -- the list_splice() below takes care of those.
		 */
		if (!ep_is_linked(epi)) {
			/*
			 * ovflist is LIFO; list_add() head-insert here
			 * reverses the iteration order into FIFO.
			 */
			list_add(&epi->rdllink, &ep->rdllist);
			ep_pm_stay_awake(epi);
		}
	}

	write_seqcount_begin(&ep->seq);

	/* Back out of scan mode; callbacks target ep->rdllist again. */
	ep_exit_scan(ep);

	/*
	 * Quickly re-inject items left on "scan_batch".
	 */
	list_splice(scan_batch, &ep->rdllist);

	write_seqcount_end(&ep->seq);

	__pm_relax(ep->ws);

	if (!list_empty(&ep->rdllist)) {
		if (waitqueue_active(&ep->wq))
			wake_up(&ep->wq);
	}

	spin_unlock_irq(&ep->lock);
}
```

三件事：

1. `ovflist` 上的事件倒回 `rdllist`（LIFO 变 FIFO，用的是 `list_add` 头插）。
2. `ep_exit_scan(ep)` 把 `ep->ovflist` 改回 `EP_UNACTIVE_PTR`。
3. `list_splice(scan_batch, &ep->rdllist)` 把调用方剩下的项塞回去。

第 3 步是 LT 模式的关键：投递完事件后没被拿走的 `epi`
还在 `scan_batch` 里（因为 `ep_deliver_event` 把它从 `rdllist` 摘了，
又重新 `list_add_tail` 回了 `rdllist`，那 `rdllist` 此时是空的）。
这里再 splice 一次，LT 的项就回到了就绪链表上。

`ep->seq` 这个 seqcount 保护的就是「`rdllist` 和 `ovflist` 之间的切换」。

## 16.7 epoll_wait：从就绪链表把事件捞回用户态

系统调用入口：

```c
// fs/eventpoll.c:2847-2854
SYSCALL_DEFINE4(epoll_wait, int, epfd, struct epoll_event __user *, events,
		int, maxevents, int, timeout)
{
	struct timespec64 to;

	return do_epoll_wait(epfd, events, maxevents,
			     ep_timeout_to_timespec(&to, timeout));
}
```

`ep_timeout_to_timespec` 把毫秒整数转成 `struct timespec64`。
`timeout` 是 `-1` 时表示无限等待。

真正干活的是 `ep_poll`：

```c
// fs/eventpoll.c:2270-2300
static int ep_poll(struct eventpoll *ep, struct epoll_event __user *events,
		   int maxevents, struct timespec64 *timeout)
{
	int res, timed_out = 0;
	bool eavail;
	u64 slack = 0;
	wait_queue_entry_t wait;
	ktime_t expires, *to = NULL;

	lockdep_assert_irqs_enabled();

	if (timeout && (timeout->tv_sec | timeout->tv_nsec)) {
		to = &expires;
		*to = timespec64_to_ktime(*timeout);
	} else if (timeout) {
		/*
		 * Avoid the unnecessary trip to the wait queue loop, if the
		 * caller specified a non blocking operation.
		 */
		timed_out = 1;
	}

	/*
	 * This call is racy: We may or may not see events that are being added
	 * to the ready list under the lock (e.g., in IRQ callbacks). For cases
	 * with a non-zero timeout, this thread will check the ready list under
	 * lock and will add to the wait queue.  For cases with a zero
	 * timeout, the user by definition should not care and will have to
	 * recheck again.
	 */
	eavail = ep_events_available(ep);
```

`timeout` 为 0（不阻塞）时直接设 `timed_out = 1`，
后面第一次循环就返回 0——**不睡**。

主循环：

```c
// fs/eventpoll.c:2302-2366
	while (1) {
		if (eavail) {
			res = ep_try_send_events(ep, events, maxevents);
			if (res)
				return res;
		}

		if (timed_out)
			return 0;

		eavail = ep_busy_loop(ep);
		if (eavail)
			continue;

		if (signal_pending(current))
			return -EINTR;

		/*
		 * Internally init_wait() uses autoremove_wake_function(),
		 * thus wait entry is removed from the wait queue on each
		 * wakeup. Why it is important? In case of several waiters
		 * each new wakeup will hit the next waiter, giving it the
		 * chance to harvest new event. Otherwise wakeup can be
		 * lost. This is also good performance-wise, because on
		 * normal wakeup path no need to call __remove_wait_queue()
		 * explicitly, thus ep->lock is not taken, which halts the
		 * event delivery.
		 *
		 * In fact, we now use an even more aggressive function that
		 * unconditionally removes, because we don't reuse the wait
		 * entry between loop iterations. This lets us also avoid the
		 * performance issue if a process is killed, causing all of its
		 * threads to wake up without being removed normally.
		 */
		init_wait(&wait);
		wait.func = ep_autoremove_wake_function;

		spin_lock_irq(&ep->lock);
		/*
		 * Barrierless variant, waitqueue_active() is called under
		 * the same lock on wakeup ep_poll_callback() side, so it
		 * is safe to avoid an explicit barrier.
		 */
		__set_current_state(TASK_INTERRUPTIBLE);

		/*
		 * Do the final check under the lock. ep_start/done_scan()
		 * plays with two lists (->rdllist and ->ovflist) and there
		 * is always a race when both lists are empty for short
		 * period of time although events are pending, so lock is
		 * important.
		 */
		eavail = ep_events_available(ep);
		if (!eavail)
			__add_wait_queue_exclusive(&ep->wq, &wait);

		spin_unlock_irq(&ep->lock);

		if (!eavail) {
			if (to)
				slack = select_estimate_accuracy(timeout);
			timed_out = !ep_schedule_timeout(to) ||
				!schedule_hrtimeout_range(to, slack,
							  HRTIMER_MODE_ABS);
		}
```

这个循环的骨架是：

1. 有事件就 `ep_try_send_events` 送给用户态，有返回就结束。
2. 超时了就返回 0。
3. 没事件就把自己挂进 `ep->wq`，然后 `schedule_hrtimeout_range` 睡下。

`__add_wait_queue_exclusive(&ep->wq, &wait)` 用的是 exclusive 队列，
所以多个线程等同一个 epoll 时，一次 `wake_up` 只唤醒一个——
这就是 16.5 里 `EPOLLEXCLUSIVE` 那段逻辑的用武之地。

投递这一段单独画出来是这样：

```mermaid
flowchart TD
    A["epoll_wait 醒来"] --> B["ep_start_scan 偷走 rdllist"]
    B --> C["ep_send_events"]
    C --> D["ep_deliver_event"]
    D --> E{"ET 还是 LT?"}
    E -->|"LT"| F["放回 rdllist"]
    E -->|"ET"| G["不放回"]
    F --> H["ep_done_scan"]
```

### 16.7.1 投递事件：ep_send_events 与 ep_deliver_event

`ep_send_events` 是「把就绪链表上的东西搬到用户数组」的主函数：

```c
// fs/eventpoll.c:2136-2187
static int ep_send_events(struct eventpoll *ep,
			  struct epoll_event __user *events, int maxevents)
{
	struct epitem *epi, *tmp;
	LIST_HEAD(scan_batch);
	poll_table pt;
	int res = 0;

	/*
	 * Always short-circuit for fatal signals to allow threads to make a
	 * timely exit without the chance of finding more events available and
	 * fetching repeatedly. The wakeup that got us here may have been the
	 * only one for the events on ->rdllist, so pass it on to the next
	 * waiter, as ep_done_scan() would have.
	 */
	if (fatal_signal_pending(current)) {
		spin_lock_irq(&ep->lock);
		if (!list_empty(&ep->rdllist))
			wake_up(&ep->wq);
		spin_unlock_irq(&ep->lock);
		return -EINTR;
	}

	init_poll_funcptr(&pt, NULL);

	mutex_lock(&ep->mtx);
	ep_start_scan(ep, &scan_batch);

	/*
	 * We can loop without lock because we are passed a task-private
	 * scan_batch; items cannot vanish while we hold ep->mtx.
	 */
	list_for_each_entry_safe(epi, tmp, &scan_batch, rdllink) {
		int delivered;

		if (res >= maxevents)
			break;

		delivered = ep_deliver_event(ep, epi, &pt, &events, &scan_batch);
		if (delivered < 0) {
			if (!res)
				res = delivered;
			break;
		}
		res += delivered;
	}

	ep_done_scan(ep, &scan_batch);
	mutex_unlock(&ep->mtx);

	return res;
}
```

`mutex_lock(&ep->mtx)` 是**可睡眠的互斥锁**，
因为下面要 `copy_to_user`；`ep->lock` 是 `spinlock_t`，
因为 `ep_poll_callback` 可能在硬中断上下文里跑。

注意 `ep_start_scan` 之后遍历的是 `scan_batch` 而不是 `ep->rdllist`——
这就是 16.6 说的「偷走就绪链表」。整个遍历过程**不持 `ep->lock`**，
因为 `scan_batch` 是调用者私有的。

单个事件的投递在 `ep_deliver_event`：

```c
// fs/eventpoll.c:2073-2134
static int ep_deliver_event(struct eventpoll *ep, struct epitem *epi,
			    poll_table *pt,
			    struct epoll_event __user **uevents,
			    struct list_head *scan_batch)
{
	struct epoll_event __user *next;
	struct wakeup_source *ws;
	__poll_t revents;

	/*
	 * Activate ep->ws before deactivating epi->ws to prevent
	 * triggering auto-suspend here (in case we reactivate epi->ws
	 * below).  Rearranging to delay the deactivation would let
	 * epi->ws drift out of sync with ep_is_linked().
	 */
	ws = ep_wakeup_source(epi);
	if (ws) {
		if (ws->active)
			__pm_stay_awake(ep->ws);
		__pm_relax(ws);
	}

	list_del_init(&epi->rdllink);

	/*
	 * Re-poll under ep->mtx so userspace cannot change the item
	 * out from under us. If no caller-requested events remain,
	 * @epi stays off the ready list; the poll callback will
	 * re-queue it when events next appear.
	 */
	revents = ep_item_poll(epi, pt, 1);
	if (!revents)
		return 0;

	next = epoll_put_uevent(revents, epi->event.data, *uevents);
	if (!next) {
		/*
		 * copy_to_user() faulted: put the item back so
		 * ep_done_scan() splices it onto rdllist for the next
		 * attempt.
		 */
		list_add(&epi->rdllink, scan_batch);
		ep_pm_stay_awake(epi);
		return -EFAULT;
	}
	*uevents = next;

	if (epi->event.events & EPOLLONESHOT) {
		epi->event.events &= EP_PRIVATE_BITS;
	} else if (!(epi->event.events & EPOLLET)) {
		/*
		 * Level-triggered: re-queue so the next epoll_wait()
		 * rechecks availability. We are the sole writer to
		 * rdllist here -- epoll_ctl() callers are locked out
		 * by ep->mtx, and the poll callback queues to ovflist
		 * during scans.
		 */
		list_add_tail(&epi->rdllink, &ep->rdllist);
		ep_pm_stay_awake(epi);
	}
	return 1;
}
```

这个函数是 ET/LT/ONESHOT 三个标志位**唯一**的分歧点，
16.8 和 16.9 展开讲。

真正写用户内存的是 `epoll_put_uevent`：

```c
// include/linux/eventpoll.h:93-105
static inline struct epoll_event __user *
epoll_put_uevent(__poll_t revents, __u64 data,
		 struct epoll_event __user *uevent)
{
	scoped_user_write_access_size(uevent, sizeof(*uevent), efault) {
		unsafe_put_user(revents, &uevent->events, efault);
		unsafe_put_user(data, &uevent->data, efault);
	}
	return uevent+1;

efault:
	return NULL;
}
```

`unsafe_put_user` 不做访问检查，检查在 `scoped_user_write_access_size` 里做。
写失败返回 `NULL`，`ep_deliver_event` 收到 `NULL` 会把 `epi` 放回链表。

### 16.7.2 ep_item_poll：真正去问驱动

投递前还要再问一次驱动「现在还事件吗」：

```c
// fs/eventpoll.c:1329-1349
static __poll_t ep_item_poll(const struct epitem *epi, poll_table *pt,
				 int depth)
{
	struct file *file = epi_fget(epi);
	__poll_t res;

	/*
	 * We could return EPOLLERR | EPOLLHUP or something, but let's
	 * treat this more as "file doesn't exist, poll didn't happen".
	 */
	if (!file)
		return 0;

	pt->_key = epi->event.events;
	if (!is_file_epoll(file))
		res = vfs_poll(file, pt);
	else
		res = __ep_eventpoll_poll(file, pt, depth);
	fput(file);
	return res & epi->event.events;
}
```

两个细节：

- `pt->_key = epi->event.events`——把用户订阅的掩码传给驱动。
  驱动可以用 `poll_requested_events()` 决定要不要顺手启动 DMA。
- `res & epi->event.events`——驱动报的事件要**再和用户掩码取一次交集**。

## 16.8 ET 与 LT：差别只有一行

事件掩码的定义全在 uapi 头里：

```c
// include/uapi/linux/eventpoll.h:30-42
/* Epoll event masks */
#define EPOLLIN		(__force __poll_t)0x00000001
#define EPOLLPRI	(__force __poll_t)0x00000002
#define EPOLLOUT	(__force __poll_t)0x00000004
#define EPOLLERR	(__force __poll_t)0x00000008
#define EPOLLHUP	(__force __poll_t)0x00000010
#define EPOLLNVAL	(__force __poll_t)0x00000020
#define EPOLLRDNORM	(__force __poll_t)0x00000040
#define EPOLLRDBAND	(__force __poll_t)0x00000080
#define EPOLLWRNORM	(__force __poll_t)0x00000100
#define EPOLLWRBAND	(__force __poll_t)0x00000200
#define EPOLLMSG	(__force __poll_t)0x00000400
#define EPOLLRDHUP	(__force __poll_t)0x00002000
```

`EPOLLET` 和 `EPOLLONESHOT` 是最高两位：

```c
// include/uapi/linux/eventpoll.h:65-69
/* Set the One Shot behaviour for the target file descriptor */
#define EPOLLONESHOT	((__force __poll_t)(1U << 30))

/* Set the Edge Triggered behaviour for the target file descriptor */
#define EPOLLET		((__force __poll_t)(1U << 31))
```

内核内部把「私有位」单独拎出来：

```c
// fs/eventpoll.c:211-224
/* Epoll private bits inside the event mask */
#define EP_PRIVATE_BITS (EPOLLWAKEUP | EPOLLONESHOT | EPOLLET | EPOLLEXCLUSIVE)

#define EPOLLINOUT_BITS (EPOLLIN | EPOLLOUT)

#define EPOLLEXCLUSIVE_OK_BITS (EPOLLINOUT_BITS | EPOLLERR | EPOLLHUP | \
				EPOLLWAKEUP | EPOLLET | EPOLLEXCLUSIVE)

/* Maximum number of nesting allowed inside epoll sets */
#define EP_MAX_NESTS 4

#define EP_MAX_EVENTS (INT_MAX / sizeof(struct epoll_event))

#define EP_UNACTIVE_PTR ((void *) -1L)
```

现在回答那个问题：**ET 和 LT 的差别在哪？**

答案：只在一个 `if` 的两个分支里。回看 16.7.1 的 `ep_deliver_event`：

```c
if (epi->event.events & EPOLLONESHOT) {
        epi->event.events &= EP_PRIVATE_BITS;
} else if (!(epi->event.events & EPOLLET)) {
        list_add_tail(&epi->rdllink, &ep->rdllist);
        ep_pm_stay_awake(epi);
}
```

- **LT（水平触发）**：投递完之后 `list_add_tail` 把 `epi` **放回就绪链表**。
  下次 `epoll_wait` 一定会再检查一遍。用户没读数据，fd 还可读，
  那它就一直被报出来。
- **ET（边缘触发）**：不放回。`epi` 离开就绪链表，
  只有**新的** `ep_poll_callback` 触发才会再入队。

内核里没有独立的 ET 代码路径，没有 `ep_et_xxx` 函数。
判断 ET 的地方全篇只有这一处。

| 情形 | 内核行为 |
| --- | --- |
| LT，fd 一直可读 | 每次 `epoll_wait` 都报 |
| ET，fd 一直可读 | 只在状态**变化**时报一次 |
| ET，fd 从不可读变可读 | 报一次 |
| ET，用户没读完数据 | 不再报（用户自己去读） |

ET 省下的正是 16.2 里说的那笔「重扫」开销——但代价是用户态
必须把 fd 的数据**读到 `EAGAIN`**，否则会漏掉事件。

## 16.9 EPOLLONESHOT：一次性的订阅

上面那段 `if` 的第一个分支就是 `EPOLLONESHOT`：

```c
epi->event.events &= EP_PRIVATE_BITS;
```

执行完之后，用户掩码里**只剩下私有位**（`EPOLLET`/`EPOLLONESHOT` 等）。
于是在 `ep_poll_callback` 里，第一道检查就把它挡掉了：

```c
if (!(epi->event.events & ~EP_PRIVATE_BITS))
        goto out_unlock;
```

所以 `EPOLLONESHOT` 的实现是：**复用用户掩码本身当禁用标志**，
没有额外的 `bool` 字段。要重新启用，得 `epoll_ctl(MOD)` 一次：

```c
// fs/eventpoll.c:1980-2007
static int ep_modify(struct eventpoll *ep, struct epitem *epi,
		     const struct epoll_event *event)
{
	int pwake = 0;
	poll_table pt;
	int error;

	lockdep_assert_irqs_enabled();

	init_poll_funcptr(&pt, NULL);

	/*
	 * Create the wakeup source before committing the new event mask.
	 * Leave the old mask and data unchanged if allocation fails.
	 */
	if ((event->events & EPOLLWAKEUP) && !ep_has_wakeup_source(epi)) {
		error = ep_create_wakeup_source(epi);
		if (error)
			return error;
	}

	/*
	 * Set the new event interest mask before calling f_op->poll();
	 * otherwise we might miss an event that happens between the
	 * f_op->poll() call and the new event set registering.
	 */
	epi->event.events = event->events; /* need barrier below */
	epi->event.data = event->data; /* protected by mtx */
```

`epi->event.events = event->events` 之后紧跟一个 `smp_mb()`。
这个屏障有两个作用，源码注释写得很清楚：把新掩码刷给别的 CPU（避免
`ep_poll_callback` 看不到），以及保证「改掩码」和「调 `f_op->poll()`」
之间不漏事件。

`EPOLLONESHOT` 的典型用法是「一个连接一个线程，处理完再重新武装」，
避免多个线程同时处理同一个 fd。

## 16.10 eventfd：一个能当 fd 用的 64 位计数器

`eventfd` 是最简单的那个：内核里只有一个计数器。

```c
// fs/eventfd.c:30-44
struct eventfd_ctx {
	struct kref kref;
	wait_queue_head_t wqh;
	/*
	 * Every time that a write(2) is performed on an eventfd, the
	 * value of the __u64 being written is added to "count" and a
	 * wakeup is performed on "wqh". If EFD_SEMAPHORE flag was not
	 * specified, a read(2) will return the "count" value to userspace,
	 * and will reset "count" to zero. The kernel side eventfd_signal()
	 * also, adds to the "count" counter and issue a wakeup.
	 */
	__u64 count;
	unsigned int flags;
	int id;
};
```

标志位很少：

```c
// include/uapi/linux/eventfd.h:7-9
#define EFD_SEMAPHORE (1 << 0)
#define EFD_CLOEXEC O_CLOEXEC
#define EFD_NONBLOCK O_NONBLOCK
```

`EFD_SEMAPHORE` 决定读的时候是「取走全部」还是「取走 1 个」。
创建：

```c
// fs/eventfd.c:379-398
static int do_eventfd(unsigned int count, int flags)
{
	struct eventfd_ctx *ctx __free(kfree) = NULL;

	/* Check the EFD_* constants for consistency.  */
	BUILD_BUG_ON(EFD_CLOEXEC != O_CLOEXEC);
	BUILD_BUG_ON(EFD_NONBLOCK != O_NONBLOCK);
	BUILD_BUG_ON(EFD_SEMAPHORE != (1 << 0));

	if (flags & ~EFD_FLAGS_SET)
		return -EINVAL;

	ctx = kmalloc_obj(*ctx);
	if (!ctx)
		return -ENOMEM;

	kref_init(&ctx->kref);
	init_waitqueue_head(&ctx->wqh);
	ctx->count = count;
	ctx->flags = flags;
```

### 16.10.1 读：全部取走还是只取 1

```c
// fs/eventfd.c:176-183
void eventfd_ctx_do_read(struct eventfd_ctx *ctx, __u64 *cnt)
{
	lockdep_assert_held(&ctx->wqh.lock);

	*cnt = ((ctx->flags & EFD_SEMAPHORE) && ctx->count) ? 1 : ctx->count;
	ctx->count -= *cnt;
}
EXPORT_SYMBOL_GPL(eventfd_ctx_do_read);
```

一行代码定了两种语义：

- 无 `EFD_SEMAPHORE`：`cnt = ctx->count`，然后 `count -= cnt` → **清零**。
- 有 `EFD_SEMAPHORE`：`cnt = 1`，然后 `count -= 1` → **信号量语义**。

`ctx->count` 为 0 时 `&& ctx->count` 短路，`cnt` 就是 0。

完整读路径：

```c
// fs/eventfd.c:214-245
static ssize_t eventfd_read(struct kiocb *iocb, struct iov_iter *to)
{
	struct file *file = iocb->ki_filp;
	struct eventfd_ctx *ctx = file->private_data;
	__u64 ucnt = 0;

	if (iov_iter_count(to) < sizeof(ucnt))
		return -EINVAL;
	spin_lock_irq(&ctx->wqh.lock);
	if (!ctx->count) {
		if ((file->f_flags & O_NONBLOCK) ||
		    (iocb->ki_flags & IOCB_NOWAIT)) {
			spin_unlock_irq(&ctx->wqh.lock);
			return -EAGAIN;
		}

		if (wait_event_interruptible_locked_irq(ctx->wqh, ctx->count)) {
			spin_unlock_irq(&ctx->wqh.lock);
			return -ERESTARTSYS;
		}
	}
	eventfd_ctx_do_read(ctx, &ucnt);
	current->in_eventfd = 1;
	if (waitqueue_active(&ctx->wqh))
		wake_up_locked_poll(&ctx->wqh, EPOLLOUT);
	current->in_eventfd = 0;
	spin_unlock_irq(&ctx->wqh.lock);
	if (unlikely(copy_to_iter(&ucnt, sizeof(ucnt), to) != sizeof(ucnt)))
		return -EFAULT;

	return sizeof(ucnt);
}
```

读出来是 **8 字节 `__u64`**。写进去也必须是 8 字节，否则 `-EINVAL`。
阻塞读在计数为 0 时睡在 `ctx->wqh` 上。

### 16.10.2 写：溢出怎么办

```c
// fs/eventfd.c:247-280
static ssize_t eventfd_write(struct file *file, const char __user *buf, size_t count,
			     loff_t *ppos)
{
	struct eventfd_ctx *ctx = file->private_data;
	ssize_t res;
	__u64 ucnt;

	if (count != sizeof(ucnt))
		return -EINVAL;
	if (copy_from_user(&ucnt, buf, sizeof(ucnt)))
		return -EFAULT;
	if (ucnt == ULLONG_MAX)
		return -EINVAL;
	spin_lock_irq(&ctx->wqh.lock);
	res = -EAGAIN;
	if (ULLONG_MAX - ctx->count > ucnt)
		res = sizeof(ucnt);
	else if (!(file->f_flags & O_NONBLOCK)) {
		res = wait_event_interruptible_locked_irq(ctx->wqh,
				ULLONG_MAX - ctx->count > ucnt);
		if (!res)
			res = sizeof(ucnt);
	}
	if (likely(res > 0)) {
		ctx->count += ucnt;
		current->in_eventfd = 1;
		if (waitqueue_active(&ctx->wqh))
			wake_up_locked_poll(&ctx->wqh, EPOLLIN);
		current->in_eventfd = 0;
	}
	spin_unlock_irq(&ctx->wqh.lock);

	return res;
}
```

`ucnt == ULLONG_MAX` 直接 `-EINVAL`。
会溢出（`ULLONG_MAX - ctx->count <= ucnt`）时：非阻塞返回 `-EAGAIN`，
阻塞则等。

注意 `EFD_SEMAPHORE` **对写侧没有任何影响**，
两种模式都是 `ctx->count += ucnt`。差别只在读。

### 16.10.3 什么时候可读

```c
// fs/eventfd.c:164-174
	count = READ_ONCE(ctx->count);

	if (count > 0)
		events |= EPOLLIN;
	if (count == ULLONG_MAX)
		events |= EPOLLERR;
	if (ULLONG_MAX - 1 > count)
		events |= EPOLLOUT;

	return events;
}
```

三个判断：

- `count > 0` → `EPOLLIN`（可读）
- `count == ULLONG_MAX` → `EPOLLERR`（溢出）
- `ULLONG_MAX - 1 > count` → `EPOLLOUT`（还能写）

### 16.10.4 内核侧也能加

```c
// fs/eventfd.c:56-79
void eventfd_signal_mask(struct eventfd_ctx *ctx, __poll_t mask)
{
	unsigned long flags;

	/*
	 * Deadlock or stack overflow issues can happen if we recurse here
	 * through waitqueue wakeup handlers. If the caller users potentially
	 * nested waitqueues with custom wakeup handlers, then it should
	 * check eventfd_signal_allowed() before calling this function. If
	 * it returns false, the eventfd_signal() call should be deferred to a
	 * safe context.
	 */
	if (WARN_ON_ONCE(current->in_eventfd))
		return;

	spin_lock_irqsave(&ctx->wqh.lock, flags);
	current->in_eventfd = 1;
	if (ctx->count < ULLONG_MAX)
		ctx->count++;
	if (waitqueue_active(&ctx->wqh))
		wake_up_locked_poll(&ctx->wqh, EPOLLIN | mask);
	current->in_eventfd = 0;
	spin_unlock_irqrestore(&ctx->wqh.lock, flags);
}
```

`eventfd_signal_mask` 是给驱动用的：加 1 并唤醒等待者。
它可以在不能睡眠的上下文里调用（比如中断处理程序）。

连续三次写入 1，不等于后面一定有三次成功读取。切换[eventfd 计数](/labs/linux-kernel/#eventfd)的信号量模式，核对第一次读完还剩多少。

## 16.11 signalfd：把信号变成 fd

`signalfd` 的状态比 `eventfd` 简单得多——它**什么都不存**：

```c
// fs/signalfd.c:41-43
struct signalfd_ctx {
	sigset_t sigmask;
};
```

只有一个掩码。信号本体还在内核原有的 pending 队列里。

### 16.11.1 信号到达时怎么通知

信号入队时会调 `signalfd_notify`：

```c
// include/linux/signalfd.h:19-23
static inline void signalfd_notify(struct task_struct *tsk, int sig)
{
	if (unlikely(waitqueue_active(&tsk->sighand->signalfd_wqh)))
		wake_up(&tsk->sighand->signalfd_wqh);
}
```

被唤醒的是 `sighand` 上的专属等待队列：

```c
// include/linux/sched/signal.h:22-27
struct sighand_struct {
	spinlock_t		siglock;
	refcount_t		count;
	wait_queue_head_t	signalfd_wqh;
	struct k_sigaction	action[_NSIG];
};
```

`signalfd_wqh` 挂在 `struct sighand_struct` 里，也就是**进程级**（线程组共享），
不是线程级。

### 16.11.2 什么时候可读

```c
// fs/signalfd.c:63-79
static __poll_t signalfd_poll(struct file *file, poll_table *wait)
{
	struct signalfd_ctx *ctx = file->private_data;
	__poll_t events = 0;
	sigset_t sigmask;

	poll_wait(file, &current->sighand->signalfd_wqh, wait);

	spin_lock_irq(&current->sighand->siglock);
	refine_sigmask(ctx, &sigmask);
	if (next_signal(&current->pending, &sigmask) ||
	    next_signal(&current->signal->shared_pending, &sigmask))
		events |= EPOLLIN;
	spin_unlock_irq(&current->sighand->siglock);

	return events;
}
```

注意检查了**两个** pending 队列：`current->pending`（本线程私有）
和 `current->signal->shared_pending`（线程组共享）。

`refine_sigmask` 会在掩码里强制加上 `SA_IMMUTABLE` 的信号：

```c
// fs/signalfd.c:51-61
static void refine_sigmask(struct signalfd_ctx *ctx, sigset_t *sigmask)
{
	struct k_sigaction *k = current->sighand->action;
	int n;

	*sigmask = ctx->sigmask;
	for (n = 1; n <= _NSIG; ++n, ++k) {
		if (k->sa.sa_flags & SA_IMMUTABLE)
			sigaddset(sigmask, n);
	}
}
```

`SIGKILL` 和 `SIGSTOP` 在创建时就被剔除（见下一节），
所以「不可被拦截」的信号不会被 signalfd 收走。

### 16.11.3 创建

```c
// fs/signalfd.c:267-296
static int do_signalfd4(int ufd, sigset_t *mask, int flags)
{
	/* Check the SFD_* constants for consistency.  */
	BUILD_BUG_ON(SFD_CLOEXEC != O_CLOEXEC);
	BUILD_BUG_ON(SFD_NONBLOCK != O_NONBLOCK);

	if (flags & ~(SFD_CLOEXEC | SFD_NONBLOCK))
		return -EINVAL;

	sigdelsetmask(mask, sigmask(SIGKILL) | sigmask(SIGSTOP));
	signotset(mask);

	if (ufd == -1) {
		int fd;
		struct signalfd_ctx *ctx __free(kfree) = NULL;

		ctx = kmalloc_obj(*ctx);
		if (!ctx)
			return -ENOMEM;

		ctx->sigmask = *mask;

		fd = FD_ADD(flags & O_CLOEXEC,
			    anon_inode_getfile_fmode(
				    "[signalfd]", &signalfd_fops, ctx,
				    O_RDWR | (flags & O_NONBLOCK), FMODE_NOWAIT));
		if (fd >= 0)
			retain_and_null_ptr(ctx);
		return fd;
	} else {
```

`sigdelsetmask(mask, sigmask(SIGKILL) | sigmask(SIGSTOP))`：
这两个信号**不能**被 signalfd 拦截，`signotset(mask)` 则把其余没要的位清掉。

有一个常见误解要澄清：**`do_signalfd4` 并不调用 `sigprocmask()`**。
它只是把掩码记在 `ctx->sigmask` 里。真正的「拦截」发生在 read 时——
signalfd 是把信号**从 pending 队列摘走**，而不是走普通的投递路径。

### 16.11.4 读：把信号摘走

```c
// fs/signalfd.c:167-210
static ssize_t signalfd_dequeue(struct signalfd_ctx *ctx, kernel_siginfo_t *info,
				int nonblock)
{
	enum pid_type type;
	DECLARE_WAITQUEUE(wait, current);
	sigset_t sigmask;
	ssize_t ret;

	spin_lock_irq(&current->sighand->siglock);
	refine_sigmask(ctx, &sigmask);
	ret = dequeue_signal(&sigmask, info, &type);
	switch (ret) {
	case 0:
		if (!nonblock)
			break;
		ret = -EAGAIN;
		fallthrough;
	default:
		spin_unlock_irq(&current->sighand->siglock);
		return ret;
	}

	add_wait_queue(&current->sighand->signalfd_wqh, &wait);
	for (;;) {
		set_current_state(TASK_INTERRUPTIBLE);
		ret = dequeue_signal(&sigmask, info, &type);
		if (ret != 0)
			break;
		if (signal_pending(current)) {
			ret = -ERESTARTSYS;
			break;
		}
		spin_unlock_irq(&current->sighand->siglock);
		schedule();
		spin_lock_irq(&current->sighand->siglock);
		refine_sigmask(ctx, &sigmask);
	}
	spin_unlock_irq(&current->sighand->siglock);

	remove_wait_queue(&current->sighand->signalfd_wqh, &wait);
	__set_current_state(TASK_RUNNING);

	return ret;
}
```

核心是 `dequeue_signal(&sigmask, info, &type)`：
它把匹配的信号**从 pending 队列里摘掉**。

这就是为什么 signalfd 读到的信号，普通 signal handler 就收不到了——
信号根本没走投递路径，被 signalfd 直接消费掉了。

一次 read 可以吐出多个 `struct signalfd_siginfo`：

```c
// fs/signalfd.c:217-243
static ssize_t signalfd_read_iter(struct kiocb *iocb, struct iov_iter *to)
{
	struct file *file = iocb->ki_filp;
	struct signalfd_ctx *ctx = file->private_data;
	size_t count = iov_iter_count(to);
	ssize_t ret, total = 0;
	kernel_siginfo_t info;
	bool nonblock;

	count /= sizeof(struct signalfd_siginfo);
	if (!count)
		return -EINVAL;

	nonblock = file->f_flags & O_NONBLOCK || iocb->ki_flags & IOCB_NOWAIT;
	do {
		ret = signalfd_dequeue(ctx, &info, nonblock);
		if (unlikely(ret <= 0))
			break;
		ret = signalfd_copyinfo(to, &info);
		if (ret < 0)
			break;
		total += ret;
		nonblock = 1;
	} while (--count);

	return total ? total: ret;
}
```

这个结构体固定 128 字节：

```c
// include/uapi/linux/signalfd.h:20-53
struct signalfd_siginfo {
	__u32 ssi_signo;
	__s32 ssi_errno;
	__s32 ssi_code;
	__u32 ssi_pid;
	__u32 ssi_uid;
	__s32 ssi_fd;
	__u32 ssi_tid;
	__u32 ssi_band;
	__u32 ssi_overrun;
	__u32 ssi_trapno;
	__s32 ssi_status;
	__s32 ssi_int;
	__u64 ssi_ptr;
	__u64 ssi_utime;
	__u64 ssi_stime;
	__u64 ssi_addr;
	__u16 ssi_addr_lsb;
	__u16 __pad2;
	__s32 ssi_syscall;
	__u64 ssi_call_addr;
	__u32 ssi_arch;

	/*
	 * Pad strcture to 128 bytes. Remember to update the
	 * pad size when you add new members. We use a fixed
	 * size structure to avoid compatibility problems with
	 * future versions, and we leave extra space for additional
	 * members. We use fixed size members because this strcture
	 * comes out of a read(2) and we really don't want to have
	 * a compat on read(2).
	 */
	__u8 __pad[28];
};
```

## 16.12 timerfd：把时间变成 fd

`timerfd` 的状态是一个「已经响过几次」的计数器加一个真正的定时器：

```c
// fs/timerfd.c:31-47
struct timerfd_ctx {
	union {
		struct hrtimer tmr;
		struct alarm alarm;
	} t;
	ktime_t tintv;
	ktime_t moffs;
	wait_queue_head_t wqh;
	u64 ticks;
	int clockid;
	short unsigned expired;
	short unsigned settime_flags;	/* to show in fdinfo */
	struct rcu_head rcu;
	struct list_head clist;
	spinlock_t cancel_lock;
	bool might_cancel;
};
```

`t` 是个 union：`CLOCK_REALTIME_ALARM`/`CLOCK_BOOTTIME_ALARM` 用 `alarm`，
其余用 `hrtimer`（第 15 篇讲过 hrtimer）。

定时器到期的回调：

```c
// fs/timerfd.c:58-65
static void __timerfd_triggered(struct timerfd_ctx *ctx)
{
	lockdep_assert_held(&ctx->wqh.lock);

	ctx->expired = 1;
	ctx->ticks++;
	wake_up_locked_poll(&ctx->wqh, EPOLLIN);
}
```

`ctx->ticks++` 记一次，`wake_up_locked_poll(&ctx->wqh, EPOLLIN)` 唤醒读者。

回调本身：

```c
// fs/timerfd.c:78-91
static enum hrtimer_restart timerfd_tmrproc(struct hrtimer *htmr)
{
	struct timerfd_ctx *ctx = container_of(htmr, struct timerfd_ctx,
					       t.tmr);
	timerfd_triggered(ctx);
	return HRTIMER_NORESTART;
}

static void timerfd_alarmproc(struct alarm *alarm, ktime_t now)
{
	struct timerfd_ctx *ctx = container_of(alarm, struct timerfd_ctx,
					       t.alarm);
	timerfd_triggered(ctx);
}
```

注意 `HRTIMER_NORESTART`——**周期定时器不在回调里重装**。
重装推迟到 read 的时候（下面会看到），源码注释写明了原因：
避免用户指定极短周期造成的 DoS。

### 16.12.1 创建与武装

```c
// fs/timerfd.c:424-451
SYSCALL_DEFINE2(timerfd_create, int, clockid, int, flags)
{
	struct timerfd_ctx *ctx __free(kfree) = NULL;
	int ret;

	/* Check the TFD_* constants for consistency.  */
	BUILD_BUG_ON(TFD_CLOEXEC != O_CLOEXEC);
	BUILD_BUG_ON(TFD_NONBLOCK != O_NONBLOCK);

	if ((flags & ~TFD_CREATE_FLAGS) ||
	    (clockid != CLOCK_MONOTONIC &&
	     clockid != CLOCK_REALTIME &&
	     clockid != CLOCK_REALTIME_ALARM &&
	     clockid != CLOCK_BOOTTIME &&
	     clockid != CLOCK_BOOTTIME_ALARM))
		return -EINVAL;

	if ((clockid == CLOCK_REALTIME_ALARM ||
	     clockid == CLOCK_BOOTTIME_ALARM) &&
	    !capable(CAP_WAKE_ALARM))
		return -EPERM;

	ctx = kzalloc_obj(*ctx);
	if (!ctx)
		return -ENOMEM;

	init_waitqueue_head(&ctx->wqh);
	spin_lock_init(&ctx->cancel_lock);
```

只允许 5 个 clockid，两个 ALARM 变体还需要 `CAP_WAKE_ALARM`。

武装定时器：

```c
// fs/timerfd.c:231-268
static int timerfd_setup(struct timerfd_ctx *ctx, int flags,
			 const struct itimerspec64 *ktmr)
{
	int clockid = ctx->clockid;
	enum hrtimer_mode htmode;
	ktime_t texp;

	htmode = (flags & TFD_TIMER_ABSTIME) ? HRTIMER_MODE_ABS: HRTIMER_MODE_REL;

	texp = timespec64_to_ktime(ktmr->it_value);
	ctx->expired = 0;
	ctx->ticks = 0;
	ctx->tintv = timespec64_to_ktime(ktmr->it_interval);

	if (isalarm(ctx)) {
		alarm_init(&ctx->t.alarm,
			   ctx->clockid == CLOCK_REALTIME_ALARM ?
			   ALARM_REALTIME : ALARM_BOOTTIME,
			   timerfd_alarmproc);
	} else {
		hrtimer_setup(&ctx->t.tmr, timerfd_tmrproc, clockid, htmode);
	}

	if (texp != 0) {
		if (flags & TFD_TIMER_ABSTIME)
			texp = timens_ktime_to_host(clockid, texp);
		if (isalarm(ctx))
			timerfd_alarm_start(ctx, texp, !(flags & TFD_TIMER_ABSTIME));
		else
			timerfd_hrtimer_start(ctx, texp, htmode);

		if (timerfd_canceled(ctx))
			return -ECANCELED;
	}

	ctx->settime_flags = flags & TFD_SETTIME_FLAGS;
	return 0;
}
```

`hrtimer_setup(&ctx->t.tmr, timerfd_tmrproc, clockid, htmode)`——
第 15 篇说过，v7.4 里是 `hrtimer_setup`，不是 `hrtimer_init`。

### 16.12.2 什么时候可读、读什么

```c
// fs/timerfd.c:284-298
static __poll_t timerfd_poll(struct file *file, poll_table *wait)
{
	struct timerfd_ctx *ctx = file->private_data;
	__poll_t events = 0;
	unsigned long flags;

	poll_wait(file, &ctx->wqh, wait);

	spin_lock_irqsave(&ctx->wqh.lock, flags);
	if (ctx->ticks)
		events |= EPOLLIN;
	spin_unlock_irqrestore(&ctx->wqh.lock, flags);

	return events;
}
```

`ctx->ticks` 非零就是 `EPOLLIN`。

读路径：

```c
// fs/timerfd.c:300-349
static ssize_t timerfd_read_iter(struct kiocb *iocb, struct iov_iter *to)
{
	struct file *file = iocb->ki_filp;
	struct timerfd_ctx *ctx = file->private_data;
	ssize_t res;
	u64 ticks = 0;

	if (iov_iter_count(to) < sizeof(ticks))
		return -EINVAL;

	spin_lock_irq(&ctx->wqh.lock);
	if (file->f_flags & O_NONBLOCK || iocb->ki_flags & IOCB_NOWAIT)
		res = -EAGAIN;
	else
		res = wait_event_interruptible_locked_irq(ctx->wqh, ctx->ticks);

	/*
	 * If clock has changed, we do not care about the
	 * ticks and we do not rearm the timer. Userspace must
	 * reevaluate anyway.
	 */
	if (timerfd_canceled(ctx)) {
		ctx->ticks = 0;
		ctx->expired = 0;
		res = -ECANCELED;
	}

	if (ctx->ticks) {
		unsigned int expired = ctx->expired;

		ticks = ctx->ticks;
		ctx->expired = 0;
		ctx->ticks = 0;

		/*
		 * If tintv != 0, this is a periodic timer that needs to be
		 * re-armed. We avoid doing it in the timer callback to avoid
		 * DoS attacks specifying a very short timer period.
		 */
		if (expired && ctx->tintv)
			ticks += timerfd_restart(ctx);
	}
	spin_unlock_irq(&ctx->wqh.lock);
	if (ticks) {
		res = copy_to_iter(&ticks, sizeof(ticks), to);
		if (!res)
			res = -EFAULT;
	}
	return res;
}
```

两处值得注意：

- `timerfd_canceled(ctx)`——时钟被改过（`settimeofday`）时返回 `-ECANCELED`，
  用户态必须重新评估。
- 周期定时器的重装在这里（`timerfd_restart`），不在回调里。

`timerfd_restart` 按类型分两路：

```c
// fs/timerfd.c:215-229
static u64 timerfd_hrtimer_restart(struct timerfd_ctx *ctx)
{
	/* -1 to account for ctx->ticks++ in __timerfd_triggered() */
	u64 ticks = hrtimer_forward_now(&ctx->t.tmr, ctx->tintv) - 1;

	timerfd_hrtimer_start(ctx, hrtimer_get_expires(&ctx->t.tmr), HRTIMER_MODE_ABS);
	return ticks;
}

static u64 timerfd_restart(struct timerfd_ctx *ctx)
{
	if (isalarm(ctx))
		return timerfd_alarm_restart(ctx);
	return timerfd_hrtimer_restart(ctx);
}
```

## 16.13 四个 fd 放在一起看

| | `eventfd` | `signalfd` | `timerfd` | socket |
| --- | --- | --- | --- | --- |
| 状态存哪 | `ctx->count` | pending 队列 | `ctx->ticks` | 协议栈 |
| 读出来是 | 8 字节 `__u64` | 128 字节 `siginfo` | 8 字节 `u64` | 字节流 |
| 会被信号打断吗 | 会（`-ERESTARTSYS`） | 会 | 会 | 会 |
| 事件位 | `EPOLLIN`/`EPOLLOUT`/`EPOLLERR` | `EPOLLIN` | `EPOLLIN` | 一堆 |

它们共同的点是：**都实现了 `f_op->poll`**，所以都能进 `epoll`。
内核里对应的 `.poll` 函数：

- `eventfd_poll`（`fs/eventfd.c:eventfd_poll`）
- `signalfd_poll`（`fs/signalfd.c:signalfd_poll`）
- `timerfd_poll`（`fs/timerfd.c:timerfd_poll`）

还有一个共同点：**三个的等待队列都在 `ctx` 自己的 `wqh` 上**，
只有 signalfd 例外——它挂的是 `current->sighand->signalfd_wqh`，
因为信号是进程级的。

## 16.14 动手：观察这些机制

### 16.14.1 看一个 epoll 里监听了什么

内核给每个 epoll fd 都提供了 `fdinfo`：

```c
// fs/eventpoll.c:1357-1377
static void ep_show_fdinfo(struct seq_file *m, struct file *f)
{
	struct eventpoll *ep = f->private_data;
	struct rb_node *rbp;

	mutex_lock(&ep->mtx);
	for (rbp = rb_first_cached(&ep->rbr); rbp; rbp = rb_next(rbp)) {
		struct epitem *epi = rb_entry(rbp, struct epitem, rbn);
		struct inode *inode = file_inode(epi->ffd.file);

		seq_printf(m, "tfd: %8d events: %8x data: %16llx "
			   " pos:%lli ino:%llx sdev:%x\n",
			   epi->ffd.fd, epi->event.events,
			   (long long)epi->event.data,
			   (long long)epi->ffd.file->f_pos,
			   inode->i_ino, inode->i_sb->s_dev);
		if (seq_has_overflowed(m))
			break;
	}
	mutex_unlock(&ep->mtx);
}
```

所以能直接看：

```bash
# 假设程序里有 epoll fd = 3
cat /proc/self/fdinfo/3
```

输出形如：

```
tfd:        4 events:       5 data:                0 pos:0 ino:1234 sdev:fd01
```

`events` 那列是**加上了 `EPOLLERR|EPOLLHUP` 之后**的最终掩码——
印证了 16.4 里那两行 `epds->events |= EPOLLERR | EPOLLHUP`。

### 16.14.2 看 eventfd 的计数

```bash
# eventfd fd = 5
cat /proc/self/fdinfo/5
```

`fs/eventfd.c:eventfd_show_fdinfo` 的 `eventfd_show_fdinfo` 会打出三行：
`eventfd-count`、`eventfd-id`、`eventfd-semaphore`。

### 16.14.3 写个小程序把三个 fd 塞进同一个 epoll

```c
/* evdemo.c —— 编译：gcc -o evdemo evdemo.c */
#include <stdio.h>
#include <string.h>
#include <unistd.h>
#include <sys/epoll.h>
#include <sys/eventfd.h>
#include <sys/signalfd.h>
#include <sys/timerfd.h>
#include <signal.h>

int main(void)
{
	int ep, efd, sfd, tfd;
	struct epoll_event ev, out[4];

	ep  = epoll_create1(0);
	efd = eventfd(0, 0);
	tfd = timerfd_create(CLOCK_MONOTONIC, 0);

	sigset_t mask;
	sigemptyset(&mask);
	sigaddset(&mask, SIGUSR1);
	sigprocmask(SIG_BLOCK, &mask, NULL);
	sfd = signalfd(-1, &mask, SFD_NONBLOCK);

	ev.events = EPOLLIN; ev.data.u64 = 1;
	epoll_ctl(ep, EPOLL_CTL_ADD, efd, &ev);
	ev.data.u64 = 2;
	epoll_ctl(ep, EPOLL_CTL_ADD, sfd, &ev);
	ev.data.u64 = 3;
	epoll_ctl(ep, EPOLL_CTL_ADD, tfd, &ev);

	/* 给 eventfd 加 1，让它可读 */
	uint64_t one = 1;
	if (write(efd, &one, sizeof(one)) != sizeof(one))
		return 1;

	int n = epoll_wait(ep, out, 4, 1000);
	printf("epoll_wait 返回 %d 个事件\n", n);
	for (int i = 0; i < n; i++)
		printf("  data=%lu events=0x%x\n",
		       (unsigned long)out[i].data.u64, out[i].events);

	close(tfd); close(sfd); close(efd); close(ep);
	return 0;
}
```

跑起来应该看到 1 个事件（eventfd 可读）。
再 `kill -USR1 <pid>` 就能看到第二个（signalfd）。

### 16.14.4 用 strace 看清系统调用

```bash
strace -f -e trace=epoll_create1,epoll_ctl,epoll_wait,eventfd2,signalfd4,timerfd_create,read,write ./evdemo
```

`strace` 的输出能直接对上前面讲的链路：
`epoll_create1` 之后是三次 `epoll_ctl(EPOLL_CTL_ADD)`，
然后 `epoll_wait` 阻塞，最后 `read` 从 eventfd 取走 8 字节。

### 16.14.5 用 strace 验证 ET 与 LT 的差别

```bash
# LT：写 8 字节，读走 8 字节，再写 8 字节……
strace -e trace=read,write -e read=8 ./evdemo
```

LT 模式下 `epoll_wait` 每次都返回；ET 模式下只在计数从 0 变正时返回一次。
把 `efd` 换成 `eventfd(0, EFD_SEMAPHORE)` 再跑一次，
能看出信号量模式下每次只取走 1。

## 16.15 小结与落点

这一站读下来的几条主线：

| 落点 | 一句话 |
| --- | --- |
| `poll` 的代价 | 每次调用重扫全部 fd、重复注册等待队列 |
| `epoll` 的做法 | 注册一次，事件自己进就绪链表攒着 |
| `epitem` 挂三处 | 红黑树（查重）、被监听 fd 的等待队列（收事件）、就绪链表（取事件） |
| `ep_poll_callback` | 过滤（掩码）→ 入队（`rdllist` 或 `ovflist`）→ 唤醒 `ep->wq` |
| 两条就绪链表 | `rdllist` FIFO 正常用，`ovflist` LIFO 兜住拷贝期间来的事件 |
| ET vs LT | `ep_deliver_event` 里一个 `if` 的两个分支，LT 放回 `rdllist`，ET 不放 |
| `EPOLLONESHOT` | 把用户掩码清成只剩私有位，靠掩码本身当禁用标志 |
| `eventfd` | `ctx->count`，读走全部（普通）或 1（`EFD_SEMAPHORE`） |
| `signalfd` | 不存信号，read 时用 `dequeue_signal` 从 pending 队列摘走 |
| `timerfd` | `ctx->ticks`，回调只记数，重装推迟到 read（防 DoS） |

三条要记住的取舍：

- **相比 `poll`，`epoll` 赢在「不用重复注册」**，不是「少扫几次 fd」。
  两者都要在返回前对每个 fd 调一次 `f_op->poll()`。
- **相比 LT，ET 省掉重复上报**，代价是用户态必须读到 `EAGAIN`。
- **相比自己用 signal handler，signalfd 把信号消费掉了**，
  handler 就收不到同一个信号——两者只能选一个。

## 16.16 v7.4 相对老文章的改动

这一站代码在 v7.4 这棵树里被重写过，和网上流传的老版本差别不小。逐条记下来：

| 老版本 | v7.4 | 出处 |
| --- | --- | --- |
| `ep_scan_ready_list` | 拆成 `ep_start_scan` + `ep_done_scan` | `fs/eventpoll.c:ep_start_scan`、`fs/eventpoll.c:ep_done_scan` |
| `epi->fd` + `epi->file` 两个字段 | 合并成 `epi->ffd`（`struct epoll_key`） | `include/linux/eventpoll.h:epoll_key` |
| `ep_send_events_proc` / `ep_send_events_helper` | 合并成 `ep_send_events` | `fs/eventpoll.c:ep_send_events` |
| 没有溢出链表 | 新增 `ovflist`（LIFO）承接扫描期事件 | `fs/eventpoll.c:ovflist` |
| 嵌套 epoll 靠 `ep_nested` 计数 | `EP_MAX_NESTS = 4` + 环路检测 | `fs/eventpoll.c:EP_MAX_NESTS` |
| 没有 `ns_id` 之类的接口 | 本版新增 `ns_id` / `listns(2)`（第 17 篇） | `include/linux/ns_common.h`、`kernel/nstree.c:SYSCALL_DEFINE4` |

另外 `fs/eventpoll.c` 开头新增了一大段自述（Overview / Locking /
Field protection / Ready-list state machine / Removal paths /
POLLFREE handshake），把并发规则写清楚了。
读 v7.4 的 epoll 代码，**先读那段注释**比直接啃函数省一半时间。

## 16.17 下一章

到这里，事件机制这条线读完了：

- 第 13 篇：硬件怎么把内核喊醒
- 第 14 篇：进程之间怎么打信号
- 第 15 篇：内核怎么知道现在几点
- 第 16 篇：用户态怎么高效地等一堆事件

四种「打断」读下来，指向的都是同一件事——**让某个任务现在停下来，换另一个上去**。
而这正是调度器（第 05 篇）一直在做的事。

接下来进入第 17 篇：**namespace**。
它讲的是另一类「隔离」——不是打断，而是**给进程换一套视图**：
换一套 PID、换一套挂载点、换一套网络设备、换一套主机名。
这是容器技术的地基。

下一篇：[17 namespace：容器怎么给自己一套视图](../../L9-containers/learning-path/17-namespace-容器怎么给自己一套视图.md)
