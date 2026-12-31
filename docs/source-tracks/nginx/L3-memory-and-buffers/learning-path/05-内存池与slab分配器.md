---
description: "nginx 的内存几乎不还给系统：一块内存怎么被切成 pool、ngx_palloc 的三条路径、ngx_pfree 到底做什么，以及 slab 怎么在共享内存里分配小块对象。行号基于 1.31.11 实测。"
---

# 内存池与 slab 分配器

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：pool 与 slab 的分工、pool 的三条分配路径、ngx_pfree 为什么不是 free、cleanup 钩子的唯一用途、slab 的槽位与位图机制，以及 nginx 为什么宁可占着内存也不还给系统。 | 2026-12-04 |

> 这一章要回答一件反直觉的事：**nginx 几乎不把内存还给系统**。
>
> 很多服务器软件把「及时释放」当成美德，nginx 恰恰相反 —— 它一旦向系统
> 要了一块内存，就打算一直用着。这不是疏忽，是一整套设计：`pool` 管住
> 「一块内存活多久」，`slab` 管住「共享内存里怎么切小块」。
>
> 读完之后你应该能回答：
> 1. 一块内存是怎么被切成 pool 的？`ngx_pool_t` 里那几个字段各管什么？
> 2. `ngx_palloc()` 有几条完全不同的路径？各自什么条件下被选中？
> 3. `ngx_pfree()` 到底做什么？它为什么不是 `free()`？
> 4. slab 和 pool 是上下两级还是并列关系？slab 服务的是谁？
> 5. nginx 为什么宁可「泄漏」内存也不归还给系统？

行号基于 `/work/ai/cwork/nginx`，版本 **nginx 1.31.11**（mainline，HEAD `e76b6746c`）。

## 5.1 一块内存是怎么被切开的

### 5.1.1 ngx_pool_t：一个池子的骨架

pool 是 nginx 内存分配的**第一级**，全部状态就是这一个结构体
（`src/core/ngx_palloc.h:ngx_pool_s`）：

```c
// src/core/ngx_palloc.h:57-65
struct ngx_pool_s {
    ngx_pool_data_t       d;
    size_t                max;
    ngx_pool_t           *current;
    ngx_chain_t          *chain;
    ngx_pool_large_t     *large;
    ngx_pool_cleanup_t   *cleanup;
    ngx_log_t            *log;
};
```

| 字段 | 管什么 |
| --- | --- |
| `d` | 当前这一段的可用区间（`last` 已用到哪、`end` 到哪为止） |
| `max` | 单次分配的阈值：超过它就走「单独 malloc」那条路 |
| `current` | 当前正在切的那一段，分配时不从头扫 |
| `chain` | 回收的 `ngx_chain_t` 空闲链表 |
| `large` | 单独 malloc 出来的大块，销毁时逐个 free |
| `cleanup` | 销毁时要跑的回调链（关 fd、删临时文件） |

`d` 的类型是 `ngx_pool_data_t`（`src/core/ngx_palloc.h:ngx_pool_data_t`）：`last` 与
`end` 是这一段的两条水位线，`next` 把多段串起来，`failed` 记录这一段被
跳过几次。

大块单独挂在 `large` 链表上，节点是 `ngx_pool_large_t`
（`src/core/ngx_palloc.h:ngx_pool_large_s`），其中 `alloc` 是真正 `malloc` 出来的指针
—— 而这个结构体自己是从 pool 里分配的。

最底层的内存由 `ngx_memalign()` 拿（`src/os/unix/ngx_alloc.c:ngx_memalign`），
`free` 连包装都没有。

> **坑**：`posix_memalign()` 要求 **alignment 是 2 的幂，且是
> `sizeof(void*)` 的整数倍**，`ngx_memalign(3, 100, log)` 返回 `EINVAL`。
> nginx 里所有对齐参数都是 `NGX_POOL_ALIGNMENT`（16，
> `src/core/ngx_palloc.h:NGX_POOL_ALIGNMENT`）这类 2 的幂，所以永远不出事。

### 5.1.2 ngx_create_pool()：一上来就向系统要多少

建一个 pool 就是一次 `memalign` 加一堆初始化（`src/core/ngx_palloc.c:ngx_create_pool`）。

`p->d.last` 从 `sizeof(ngx_pool_t)` 开始 —— pool 结构体自己占头，剩下的
空间才是给用户分的。

`p->max` 被钳到 `NGX_MAX_ALLOC_FROM_POOL`（`src/core/ngx_palloc.h:NGX_MAX_ALLOC_FROM_POOL`），
值是 `ngx_pagesize - 1`（x86 上 4095）。意思是**再小的 pool，超过 4KB 的
单次分配也不走池内路径** —— 一页 4KB，超过这个尺寸用 bump 指针切就不划算。

默认 pool 是 16KB（`NGX_DEFAULT_POOL_SIZE`，`src/core/ngx_palloc.h:NGX_DEFAULT_POOL_SIZE`），
HTTP 请求的 pool 由 `request_pool_size` 决定，默认 **4096**
（`src/http/ngx_http_core_module.c:ngx_http_core_merge_srv_conf`）。

## 5.2 分配：两条岔口，三条路径

`ngx_palloc()` 本身很短（`src/core/ngx_palloc.c:ngx_palloc`）：

```c
// src/core/ngx_palloc.c:122-132
void *
ngx_palloc(ngx_pool_t *pool, size_t size)
{
#if !(NGX_DEBUG_PALLOC)
    if (size <= pool->max) {
        return ngx_palloc_small(pool, size, 1);
    }
#endif

    return ngx_palloc_large(pool, size);
}
```

两个岔口，底下却有三条路：small（切当前段）、block（新挂一段）、
large（单独 malloc）。`ngx_palloc_small()` 切不动时会掉进
`ngx_palloc_block()`，所以岔口是二，路径是三。

### 5.2.1 路径一：小块 —— ngx_palloc_small

核心在 `src/core/ngx_palloc.c:ngx_palloc_small`：

```c
// src/core/ngx_palloc.c:157-167
        m = p->d.last;

        if (align) {
            m = ngx_align_ptr(m, NGX_ALIGNMENT);
        }

        if ((size_t) (p->d.end - m) >= size) {
            p->d.last = m + size;

            return m;
        }
```

这就是 **bump 分配**：拿 `d.last` 当游标，够就往上推 `d.last = m + size`。
没有链表、没有空闲表，**O(1)，且不产生碎片**（碎片只留在最后一段的尾巴上）。

两个细节：`align` 决定要不要对齐到 `NGX_ALIGNMENT`（`ngx_palloc()` 传 1，
`ngx_pnalloc()` 传 0，见 `src/core/ngx_palloc.c:ngx_pnalloc`）；分配只前进
不后退，`p->d.last` 只增不减 —— 这是「不还给系统」最直接的体现。

### 5.2.2 路径二：新挂一段 —— ngx_palloc_block

当前段切不下了，`ngx_palloc_block()`（`src/core/ngx_palloc.c:ngx_palloc_block`）
会 `memalign` 一块**和原来一样大**的内存，当成 pool 的新一段挂上去。

新段大小 `psize` 取的是**第一段的大小**，不是这次要的 size。

挂新段时会把旧段的 `failed` 加一，**连续 4 次分配失败**（那段满了）
就把 `current` 游标挪到下一段。

### 5.2.3 路径三：大块 —— ngx_palloc_large

超过 `pool->max` 的分配不进池内，而是单独 `malloc` 出来挂到 `large`
链表上（完整实现 `src/core/ngx_palloc.c:ngx_palloc_large`）。

这里有个巧思：`large` 链表节点的 `alloc` 字段**为 NULL 表示「这一格空着」**
（`src/core/ngx_palloc.c:ngx_palloc_large`）—— `ngx_pfree()` 释放一个大块后会把
`alloc` 置 NULL 而不是摘链，下次再有大块分配就直接复用这个槽位。

链表前 4 个节点会被优先扫（`n++ > 3`），再往后就不看了 —— 免得链表太长
导致 O(n²)。

同族还有 `ngx_pcalloc()`（分配后清零，`src/core/ngx_palloc.c:ngx_pcalloc`）
和 `ngx_pmemalign()`（指定对齐，`src/core/ngx_palloc.c:ngx_pmemalign`）。

> **坑**：**`ngx_palloc()` 返回的内存不清零**。第一次用之前必须自己初始化，
> 否则会把别处的残留数据当成有效值 —— 这类 bug 表现为「某些请求才出错」。
> 要不清零就用 `ngx_pcalloc()`，要图性能就自己 memset。

## 5.3 释放：ngx_pfree 到底做什么

### 5.3.1 它不是 free

这是本章最容易搞错的一点。`ngx_pfree()`（`src/core/ngx_palloc.c:ngx_pfree`）：

```c
// src/core/ngx_palloc.c:282-293
    for (l = pool->large; l; l = l->next) {
        if (p == l->alloc) {
            ngx_log_debug1(NGX_LOG_DEBUG_ALLOC, pool->log, 0,
                           "free: %p", l->alloc);
            ngx_free(l->alloc);
            l->alloc = NULL;

            return NGX_OK;
        }
    }

    return NGX_DECLINED;
```

- 只扫 `large` 链表，因此只能释放「单独 malloc 出来的大块」。
- 池内的小块（`ngx_palloc_small` / `ngx_palloc_block` 切的）根本不在
  `large` 链表里，扫不到，返回 `NGX_DECLINED`。
- 它**不缩小 `d.last`**。哪怕它能释放，`d.last` 也只会在
  `ngx_reset_pool()`（`src/core/ngx_palloc.c:ngx_reset_pool`）里被重置。

一句话：**`ngx_pfree()` 是「大块提前退场」，不是「小块退场」。**

### 5.3.2 cleanup：唯一能「提前」释放的东西

既然小块不能单独释放，nginx 给了一条正路：注册一个回调。

`ngx_pool_cleanup_add()`（`src/core/ngx_palloc.c:ngx_pool_cleanup_add`）从 pool 里分配
一个 `ngx_pool_cleanup_t`（`src/core/ngx_palloc.h:ngx_pool_cleanup_s`）挂到 `p->cleanup`
链表头。

它只有三个字段：`handler`（回调，类型是 `ngx_pool_cleanup_pt`）、
`data`（回调的参数）、`next`（链表指针）。

`c->data` 通常挂着一个「装着 fd 和文件名的小结构」，回调拿它去关 fd、删文件。

清理是**后进先出**的：新的 `cleanup` 挂在链表头，销毁时从头遍历，
所以后注册的可能先跑。

销毁 pool 时这些回调会被逐个执行（`src/core/ngx_palloc.c:ngx_destroy_pool`）；
nginx 自带的例子是 `ngx_pool_cleanup_file` 和 `ngx_pool_delete_file`
（`src/core/ngx_palloc.c:ngx_pool_cleanup_file`）。

> **坑**：**fd 必须靠 cleanup 关**。如果你 `open()` 了一个文件却没注册
> cleanup，fd 会一直泄漏到 pool 销毁为止。请求级 pool 一秒能销毁上万个，
> fd 立刻就爆了。

### 5.3.3 ngx_destroy_pool()：一次全还

真正把内存还给系统的地方只有两个：`ngx_destroy_pool()` 和
`ngx_reset_pool()`。

销毁分两步（`src/core/ngx_palloc.c:ngx_destroy_pool`）：先把 `large` 链表上的大块
逐个 `ngx_free()` 掉，再把 pool 的每一段都 `ngx_free()` 掉。

中间那些小块（还在 `d.last` 以下的）随着整段一起被 free 掉了 ——
它们从来没有被单独管理过。

## 5.4 slab：共享内存里的那一层

### 5.4.1 为什么 pool 不够用

pool 解决的是「**一块内存活多久**」，它完全够用 —— 只要这块内存是
进程私有的。

但 nginx 有一类数据天生需要**多个 worker 共享**：`limit_req` 的限流计数节点、
`limit_conn` 的连接计数、upstream zone 的 peer 列表。

这些结构体在多个进程之间都要看得见、都要能改，只能 `mmap` 一块
`MAP_SHARED` 内存（`src/os/unix/ngx_shmem.c:ngx_shm_alloc`）。

> 共享内存区是长期存在的，不会随着某个请求结束而消失。所以「pool
> 那种一次性分配、整体释放」的模型在这儿不适用 —— 你需要的是**能单独分配、
> 也能单独释放小块对象**的分配器。slab 就是干这个的，**它和 pool 并列**：

```
   进程私有内存                 跨进程共享内存
  ngx_pool_t                   ngx_slab_pool_t
  生命周期作用域                固定大小的槽位
  一次性释放                    单块可释放
      │                             │
  ngx_palloc()                 ngx_slab_alloc()
 （请求/连接级内存）           （limit_req 等共享对象）
```

### 5.4.2 ngx_slab_pool_t 与三层结构

slab 的状态是 `ngx_slab_pool_t`（`src/core/ngx_slab.h:ngx_slab_pool_t`），页的描述符
是 `ngx_slab_page_t`（`src/core/ngx_slab.h:ngx_slab_page_s`），后者只有 `slab`、
`next`、`prev` 三个字段。slab 整体分三层：

| 层 | 是什么 | 怎么找 |
| --- | --- | --- |
| **slot**（槽位） | 一个 size 档位，比如「32 字节一档」 | `slots[slot].next` 串起该档的所有页 |
| **page**（页） | 一整个 4KB 的物理页，切成同一档的对象 | `ngx_slab_page_t` 数组描述 |
| **chunk**（块） | 页里切出来的最小单位，就是你 `alloc` 到的对象 | 页内位图标记占用 |

`slab` 这个字段身兼两职，看页处在什么状态而有不同含义。

页的类型用低 2 位标记（`src/core/ngx_slab.c:NGX_SLAB_PAGE`）：`NGX_SLAB_PAGE` 是整页节点，
属于空闲页链表；`NGX_SLAB_SMALL` / `NGX_SLAB_EXACT` / `NGX_SLAB_BIG` 表示
这页被切成了小块，对应三种位图布局。

分界由 `ngx_slab_sizes_init()`（`src/core/ngx_slab.c:ngx_slab_sizes_init`）定下。

`ngx_slab_max_size` = 一页的一半（2048 字节），**超过这个尺寸的请求直接按整页给**，
不走位图；`ngx_slab_exact_size` = 一页能塞下多少个「指针宽」的块（64 位下是 64），
这个尺寸的块恰好用一个 `uintptr_t` 的位图就能标记完。

`ngx_slab_init()`（`src/core/ngx_slab.c:ngx_slab_init`）是主体。

`pool->min_shift = 3` 在 `ngx_init_zone_pool()`（`src/core/ngx_cycle.c:ngx_init_zone_pool`）里设，
也就是最小块 8 字节。

slot 数量 `n = ngx_pagesize_shift - pool->min_shift`，即 9 个
档位：8、16、32、64、128、256、512、1024、2048 字节；剩下的空间按
`ngx_pagesize + sizeof(ngx_slab_page_t)` 为步长切成一页页，`pool->free`
是空闲页链表。

### 5.4.3 ngx_slab_alloc_locked()：三种尺寸走三条路

`ngx_slab_alloc()`（`src/core/ngx_slab.c:ngx_slab_alloc`）加锁后转给
`ngx_slab_alloc_locked()`。后者先分两条大路：**超大块（> 2048）走整页
路径** —— `ngx_slab_alloc_pages()` 一次给若干整页，块落在页首。

剩下的走槽位路径，先算 shift 和 slot（`src/core/ngx_slab.c:ngx_slab_alloc_locked`）：

```c
// src/core/ngx_slab.c:208-216
    if (size > pool->min_size) {
        shift = 1;
        for (s = size - 1; s >>= 1; shift++) { /* void */ }
        slot = shift - pool->min_shift;

    } else {
        shift = pool->min_shift;
        slot = 0;
    }
```

`shift` 是「块大小是 2 的 shift 次方」里的那个 shift。比如要 100 字节，
`shift` 算出来是 7（128 字节的档），`slot = shift - min_shift` 把它换算成
槽位下标。

然后在 `slots[slot].next` 指向的页里找空位 —— 但找空位的方式分三种
（`src/core/ngx_slab.c:ngx_slab_alloc_locked`），取决于 shift 和
`ngx_slab_exact_shift`（64 位下是 6）：

| 条件 | 页类型 | 位图放哪 |
| --- | --- | --- |
| `shift < exact_shift`（块 < 64 字节） | `NGX_SLAB_SMALL` | 页**开头**放一个 `uintptr_t` 数组当位图 |
| `shift == exact_shift`（块 = 64 字节） | `NGX_SLAB_EXACT` | 用 `page->slab` 这一个 `uintptr_t` 当位图 |
| `shift > exact_shift`（块 > 64 字节） | `NGX_SLAB_BIG` | 用 `page->slab` 的**高 32 位**当位图 |


三种布局的动机很实在：位图必须塞进 `page->slab` 这一个字段，或者放在
页头部不浪费数据空间。

三种分支长得几乎一样：找位图 → 扫位图找空位 → 置位 → 算地址。
**本质是位图的置位与复位**。

大块路径的 `ngx_slab_alloc_pages()`（`src/core/ngx_slab.c:ngx_slab_alloc_pages`）从空闲
页链表里划出连续的页；该链表**按大小降序**排列（`page->slab` 存这一段
连续页的数量），凑不出足够的连续页就返回 `NULL` 并打
`ngx_slab_alloc() failed: no memory`。

### 5.4.4 ngx_slab_free()：能单独释放

slab 和 pool 最大的差别在这里：`ngx_slab_free()`
（`src/core/ngx_slab.c:ngx_slab_free`）**真能单独释放一个块**：

```c
// src/core/ngx_slab.c:449-457
void
ngx_slab_free(ngx_slab_pool_t *pool, void *p)
{
    ngx_shmtx_lock(&pool->mutex);

    ngx_slab_free_locked(pool, p);

    ngx_shmtx_unlock(&pool->mutex);
}
```

`ngx_slab_free_locked()`（`src/core/ngx_slab.c:ngx_slab_free_locked`）先算出 p 在第几页，
再看那页的类型。

然后按类型分派：SMALL / EXACT / BIG 三种布局各自清对应的位，PAGE 类型则把
整页还回空闲链表（`src/core/ngx_slab.c:ngx_slab_free_locked`）；整页都空了还调
`ngx_slab_free_pages()`（`src/core/ngx_slab.c:ngx_slab_free_pages`）。

**而页被还回的是 slab 自己的空闲链表，不是系统** —— 底层那块 `mmap` 出来
的共享内存自始至终不还给内核。

> **坑**：slab 的块不是按 `size` 精确分配的，而是按 **2 的幂向上取整**。
> 你要 100 字节，它给你 128 字节的槽。所以 slab 适合「大小固定、结构已知」
> 的对象，不适合大小多变的对象 —— 那样会浪费一半空间。

## 5.5 为什么 nginx 几乎不把内存还给系统

**一、小块的分配成本远高于释放成本。** bump 分配是 `p->d.last = m + size`，
**一条指令**；而 `free()` 要去 malloc 的空闲链表里找、合并、可能触发
`brk`/`munmap` 系统调用。

**二、释放的收益远低于成本。** `free()` 一个小块通常不会把内存还给
操作系统 —— glibc 把它留在 arena（malloc 自己的内存池）里等着下次用；
除非 arena 空了才可能 `brk` 收缩，那步开销远大于「下次再 `malloc` 一次」。

**三、内存占用是有上界的，不是泄漏。** nginx 的内存被几个固定的池子框住：
cycle pool 覆盖整个进程，connection pool 一条连接 256 字节
（`src/event/ngx_event_accept.c:ngx_event_accept`），request pool 一个请求 4096 字节
（`src/http/ngx_http_core_module.c:ngx_http_core_merge_srv_conf`）。

每个请求的 pool 在请求结束时 `ngx_destroy_pool()` 一次，内存**确实**还给了
系统 —— 只是还的是「一整块」。

**四、碎片比占用更伤。** 零散地 `malloc` / `free` 会让堆长期运行后碎成一堆
拼不起来的碎片；bump 分配只留下「每段尾部一点浪费」，换来的是**每次分配
地址连续** —— 对 CPU cache 友好。

## 5.6 小结

- **两级分配器是并列的，不是上下级**：`pool` 管进程私有内存的**生命周期
  作用域**，slab 管共享内存里**小块对象的单独分配与释放**。
- `ngx_pool_t`（`src/core/ngx_palloc.h:ngx_pool_s`）里 `d` 是水位线、`max` 是
  阈值、`current` 是游标，`large` 挂大块，`cleanup` 挂析构钩子。
- `ngx_palloc()` 有三条路：**small**（bump 切当前段）、**block**（新挂一段
  同样大的内存）、**large**（单独 malloc + 挂链表）。
- **`ngx_pfree()` 不是 `free()`**：它只释放 `large` 链表上的大块，小块一律
  返回 `NGX_DECLINED`；池内小块唯一的「提前释放」手段是注册 cleanup 回调。
- slab 的三层是 **slot（尺寸档位）→ page（4KB 物理页）→ chunk（块）**，
  块大小按 **2 的幂**向上取整，占用状态记在三种不同位置的位图里。
- **nginx 宁可占着内存也不还给系统**：小块分配成本极低，释放几乎没有收益。

## 5.7 排查清单：内存出问题先看什么

| 现象 | 先看什么 | 本文哪一节 |
| --- | --- | --- |
| 某些请求才出错，值像是旧数据 | 是不是用了 `ngx_palloc()` 而不是 `ngx_pcalloc()` | 5.2.3 |
| fd 越用越多 | 有没有注册 cleanup 回调 | 5.3.2 |
| pool 明明销毁了，内存却不降 | 是不是有单独 `malloc` 出来的大块 | 5.3.1 |
| 共享内存里的计数不准 | slab 块是不是被重复释放了 | 5.4.4 |
| 要 100 字节却占了 128 | slab 按 2 的幂向上取整 | 5.4.4 |
| 内存只涨不回落 | 是不是压根没调 `ngx_destroy_pool()` | 5.3.3 |

## 5.8 下一篇

下一篇讲 **buffer 与 chain**：内存切出来之后，数据在 nginx 里是怎么被组织
和搬运的 —— 请求体怎么被读成一条链，输出链怎么写出去，临时文件缓冲在什么
时候出现。

继续读：[buffer 与 chain](./06-buffer与chain.md)

## 参考资料

- 源码树：`/work/ai/cwork/nginx`（nginx 1.31.11，HEAD `e76b6746c`）
- 分配器实现：`src/core/ngx_palloc.c`、`src/core/ngx_palloc.h`、
  `src/core/ngx_slab.c`、`src/core/ngx_slab.h`
- 系统封装：`src/os/unix/ngx_alloc.c`、`src/os/unix/ngx_shmem.c`
- slab 的使用者：`src/http/modules/ngx_http_limit_req_module.c`、
  `src/http/modules/ngx_http_limit_conn_module.c`
- 官方文档：[nginx 官方文档](https://nginx.org/en/docs/) 里
  `request_pool_size`、`connection_pool_size` 两条指令的说明
