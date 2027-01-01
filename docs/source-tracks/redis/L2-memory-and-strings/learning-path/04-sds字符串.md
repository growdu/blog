---
description: "Redis 为什么不用 char* 存字符串？本文拆开 sds 的五种头、类型选择阈值与贪心扩容的完整过程，说明长度 O(1)、二进制安全、内存自动记账这三件事是怎么同时做到的。"
---

# sds：为什么 Redis 不用 char*

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 深挖文。逐字抄 sds 的五种头与「flags 字节在末尾、`s[-1]` 即 flags」的布局约定；拆开 `sdsReqType` 的五个阈值，以及本仓库「阈值扣掉 header 大小」这一与上游不同的改动；完整走一遍 `_sdsMakeRoomFor` 的贪心扩容，区分 type 不变走 realloc、type 变了走 malloc+memcpy 两条路；列出 sds 常用 API 的用途与行号；说明 sds 的内存经由 `sdsalloc.h` 直接落在 zmalloc 上、自动计入 `used_memory`；最后给出 `struct redisObject` 的位域布局与 `OBJ_*` / `OBJ_ENCODING_*` 常量表。 | 2026-12-03 |

> 读完这一篇，你应该能回答这 4 个问题：
> 1. Redis 里一个字符串的内存长什么样？`sds` 指针指向哪，头部藏在哪？
> 2. `sdshdr8/16/32/64` 按什么阈值选？为什么这个仓库的阈值和网上流传的不一样？
> 3. `APPEND` 一次之后，sds 怎么把缓冲区撑大的？为什么有时 `realloc` 有时 `malloc`？
> 4. sds 占的内存会计进 `INFO memory` 的 `used_memory` 吗？
>
> **本文不讨论**：sds 之外的紧凑编码（listpack / quicklist / intset）与编码转换阈值——
> 那是本合集 L3 系列第 06 篇的事；键空间怎么组织（kvstore / dict）是 L3 系列第 05 篇；
> 分配器与内存记账本身是 L2 阶段第 03 篇《zmalloc：Redis 怎么记自己的内存》。
> 本文只解决一件事：**Redis 为什么不直接用 `char*` 存字符串，以及 sds 怎么解决的。**
>
> 本文所有行号基于 `/work/ai/cwork/redis`，分支 `unstable`，
> `git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55f`，
> 核对时间：2026-12-04。
>
> **版本号为什么是 `255.255.255`**：`src/version.h:REDIS_VERSION` 是 unstable 分支的占位符，
> 真实发布号在切稳定分支时人工改写。认准 `git describe --tags` 的结果，
> 别拿 `INFO` 里的 `redis_version` 当版本。

## 4.1 char* 的三个毛病

这一节回答：**Redis 如果直接用 `char *` 存字符串，会在哪些地方翻车？**

`char *` 不是不能存字符串——它只是把「长度」完全甩给了调用方。
而 Redis 的字符串接口既要知道长度，又要能装任意字节，还要能高效地拼接。
这三件事凑不到一块儿。

**毛病一：长度要 O(n) 现算。** 拿到一个 `char *` 想知道它有多长，只能 `strlen()` 从头扫到尾。
Redis 里每个 key、每个 value 都是字符串，`sdsnew()` 的第一件事就是现算：

```c
// src/sds.c:210-213
sds sdsnew(const char *init) {
    size_t initlen = (init == NULL) ? 0 : strlen(init);
    return sdsnewlen(init, initlen);
}
```

**毛病二：二进制不安全。** C 字符串约定 `\0` 是终止符，一切「长度」都等于
「第一个 `\0` 之前的字节数」。但 `SETRANGE`、`SETBIT`、`APPEND` 都把值当字节串处理，
于是 `setrangeCommand` 拿到的值是这样的：

```c
// src/t_string.c:575-579
void setrangeCommand(client *c) {
    int64_t oldLen = -1, newLen;
    long offset;
    sds value = c->argv[3]->ptr;
    const size_t value_len = sdslen(value);
```

注意它用的是 `sdslen(value)` 而不是 `strlen(value)`——值里带 `\0` 时，
`strlen` 会少算一大截，后面 `memcpy` 的长度就错了。

**毛病三：扩容要自己 realloc，而且容易忘记。** `realloc` 有两个坑：
失败时返回 `NULL` 而**不会**释放原块；返回的指针可能已经变了，
所以 `char *p = realloc(p, n);` 是错的写法——赋值前 `p` 已经悬垂。
忘了检查返回值就是内存泄漏，写错了就是 use-after-free。

### 三个毛病 ↔ Redis 的三个真实需求

| `char*` 的毛病 | 具体表现 | Redis 的真实需求 | sds 的解法 |
| --- | --- | --- | --- |
| 长度 O(n) 现算 | 每次都要 `strlen()` 全扫 | `APPEND` 要 O(1) 拿到当前长度 | 头里存 `len` 字段，`sdslen()` 读一次就够 |
| 二进制不安全 | `\0` 终止，内容被截断 | `SETRANGE` / `SETBIT` 要写任意字节 | 长度独立于内容；仍以 `\0` 收尾，但 `\0` 不参与长度计算 |
| 扩容靠自觉 | `realloc` 返回 `NULL` 忘了检查就泄漏 | `APPEND` 要摊还 O(1) 增长 | `sdsMakeRoomFor()` 统一处理，并带贪心扩容 |

这张表就是 sds 存在的全部理由。而 sds 的类型定义只有一行——
`typedef char *sds;`（`src/sds.h:sds`）：**sds 本身就是一个 `char *`**，
指向字符串第一个字节，和普通 C 字符串完全兼容（所以 `printf("%s", s)` 能用）。
区别只在于：**这个指针往前退一步，是一个隐藏的头部**，里面存着长度、可用空间和类型号。

## 4.2 sds 的五种头

这一节回答：**sds 指针指向哪里？头部有几个字节？类型号存在哪？**

五种头，逐字抄：

```c
// src/sds.h:26-55
/* Note: sdshdr5 is never used, we just access the flags byte directly.
 * However is here to document the layout of type 5 SDS strings. */
struct __attribute__ ((__packed__)) sdshdr5 {
    unsigned char flags; /* 3 lsb of type, and 5 msb of string length */
    char buf[];
};
struct __attribute__ ((__packed__)) sdshdr8 {
    uint8_t len; /* used */
    uint8_t alloc; /* excluding the header and null terminator */
    unsigned char flags; /* 3 lsb of type, 5 unused bits */
    char buf[];
};
struct __attribute__ ((__packed__)) sdshdr16 {
    uint16_t len; /* used */
    uint16_t alloc; /* excluding the header and null terminator */
    unsigned char flags; /* 3 lsb of type, 5 unused bits */
    char buf[];
};
struct __attribute__ ((__packed__)) sdshdr32 {
    uint32_t len; /* used */
    uint32_t alloc; /* excluding the header and null terminator */
    unsigned char flags; /* 3 lsb of type, 5 unused bits */
    char buf[];
};
struct __attribute__ ((__packed__)) sdshdr64 {
    uint64_t len; /* used */
    uint64_t alloc; /* excluding the header and null terminator */
    unsigned char flags; /* 3 lsb of type, 5 unused bits */
    char buf[];
};
```

三件事必须记住：

1. **每个头都以 `flags` 字节结尾**，且 `flags` 紧贴 `buf` 的前面，是 header 的最后一个字节。
2. **sds 指针指向 `buf` 的第一个字节**，也就是字符串内容的起始处。
3. 因此 **`s[-1]` 就是 `flags`**——往回退一个字节就拿到了类型号：

```c
// src/sds.h:68-71
static inline unsigned char sdsType(sds s) {
    unsigned char flags = s[-1];
    return flags & SDS_TYPE_MASK;
}
```

`flags` 的低 3 bit 是 type，高 5 bit 在 TYPE_8 及以上是空的、在 TYPE_5 上被用来存长度。
类型常量与指针偏移宏：

```c
// src/sds.h:57-66
#define SDS_TYPE_5  0
#define SDS_TYPE_8  1
#define SDS_TYPE_16 2
#define SDS_TYPE_32 3
#define SDS_TYPE_64 4
#define SDS_TYPE_MASK 7
#define SDS_TYPE_BITS 3
#define SDS_HDR_VAR(T,s) struct sdshdr##T *sh = (void*)((s)-(sizeof(struct sdshdr##T)));
#define SDS_HDR(T,s) ((struct sdshdr##T *)((s)-(sizeof(struct sdshdr##T))))
#define SDS_TYPE_5_LEN(s) (((unsigned char)(s[-1])) >> SDS_TYPE_BITS)
```

`SDS_HDR_VAR(T,s)` 是全文最巧的一行：它从 sds 指针**往回退一整个 header 的大小**，
就得到头部的地址。这个减法总是准，因为 sds 指针永远指向 `buf` 开头，而 header 大小
完全由 type 决定（3、5、9、17 字节）。`SDS_HDR` 是同样计算的表达式版本（不引入局部变量）。

### 一个 sdshdr8 的内存布局

```
   内存地址递增 →
   +-------+---------+---------+-------------------+--------+
   |  len  |  alloc  |  flags  | 'h' 'e' 'l' 'l' 'o' |  '\0'  |
   +-------+---------+---------+-------------------+--------+
    1 byte   1 byte    1 byte      5 bytes          1 byte
     ^         ^          ^                          ^
     |         |          |                          +-- s[len]，隐式结尾的 '\0'
     |         |          +-- s[-1]：flags 字节，低 3 bit 是 type
     |         +-- sh->alloc：已分配字节数（不含头、不含 '\0'）
     +-- sh->len：已使用字节数
   s  ────────────────────────────────► 指向 'h' 那一格（= buf 起点）
   sh = s - sizeof(struct sdshdr8) ───► 指向 len 那一格（= 头部起点）
```

注意 `flags` 在头的**最后**而不是最前——这跟「头部紧贴 buf 前面」是一致的：
`sds` 指针往回退 1 字节正好落在 `flags` 上，往回退 3 字节正好落在 `len` 上。

五种头的长度差异（全都是 `__attribute__ ((__packed__))`，不 padding）：

| 类型 | 头部字节数 | len 字段 | alloc 字段 | flags 字段 | 合计 |
| --- | --- | --- | --- | --- | --- |
| `SDS_TYPE_5` | 1 | 藏在 flags 高 5 bit | 无 | 1 | 1 |
| `SDS_TYPE_8` | 3 | 1 | 1 | 1 | 3 |
| `SDS_TYPE_16` | 5 | 2 | 2 | 1 | 5 |
| `SDS_TYPE_32` | 9 | 4 | 4 | 1 | 9 |
| `SDS_TYPE_64` | 17 | 8 | 8 | 1 | 17 |

## 4.3 类型是怎么选的

这一节回答：**一个给定长度的字符串，应该用哪一种头？阈值是怎么算出来的？**

选类型的函数是 `sdsReqType()`。它上面那段注释是本文最重要的一个「和网文对不上」的点——
**本仓库的阈值额外扣掉了头部大小**，上游 Redis 只看字符串长度：

```c
// src/sds.c:26-43
/* Returns the minimum SDS type required to store a string of the given length.
 * 
 * Previously, the SDS type was determined solely by the logical string
 * length, ignoring header size, which could lead to inconsistencies. If the 
 * allocated buffer was larger than the maximum size supported by a type, `alloc` 
 * would be truncated, creating a mismatch between `alloc` and the actual buffer size.
 */
char sdsReqType(size_t string_size) {
    if (string_size < 1 << 5) return SDS_TYPE_5;
    if (string_size <= (1 << 8) - sizeof(struct sdshdr8) - 1) return SDS_TYPE_8;
    if (string_size <= (1 << 16) - sizeof(struct sdshdr16) - 1) return SDS_TYPE_16;
#if (LONG_MAX == LLONG_MAX)
    if (string_size <= (1ll << 32) - sizeof(struct sdshdr32) - 1) return SDS_TYPE_32;
    return SDS_TYPE_64;
#else
    return SDS_TYPE_32;
#endif
}
```

注释说得很直接：以前只按逻辑长度定类型，可分配器（jemalloc）可能返回比请求更大的缓冲区，
`alloc` 字段会被截断，于是「header 里记的 alloc」和「实际缓冲区大小」对不上。
扣掉头之后，`alloc` 记录的是「buf 里能放多少字节」，和 `len` 是同一个坐标系，不会溢出。
另外注意阈值从 `<` 变成了 `<=`，而且减去了 `sizeof(header)` 和 `1`（那个 `1` 是给隐式 `\0` 留的）。
实际阈值（按上表的 header 大小算）：

| 类型 | 头部大小 | 本树阈值（上界） | 上游阈值（上界） | 差 |
| --- | --- | --- | --- | --- |
| `SDS_TYPE_5` | 1 | 31 | 31 | 0 |
| `SDS_TYPE_8` | 3 | 252 | 255 | 3 |
| `SDS_TYPE_16` | 5 | 65530 | 65535 | 5 |
| `SDS_TYPE_32` | 9 | 4294967286 | 4294967295 | 9 |
| `SDS_TYPE_64` | 17 | 无上界 | 无上界 | 0 |

还有一个配套函数 `sdsTypeMaxSize()`（`src/sds.c:sdsTypeMaxSize`），给出「某类型最多能管多大的 buf」。
它和 `sdsReqType` 的阈值**故意不一样**：`sdsTypeMaxSize` 是「这个类型的 `alloc` 字段
最大能记多少」，所以是 `(1<<8)-1 = 255`；`sdsReqType` 是「整个字符串（含头和 `\0`）
在多大以内还能用这个类型」，所以要减掉头部。两者中间隔着一条「升级」通道：
分配器实际给的缓冲区如果比请求的还大，就可能撑爆当前类型的 `alloc` 字段，
这时要把类型往上抬一级——

```c
// src/sds.c:75-83
static inline int adjustTypeIfNeeded(char *type, int *hdrlen, size_t bufsize) {
    size_t usable = bufsize - *hdrlen - 1;
    if (*type != SDS_TYPE_5 && usable > sdsTypeMaxSize(*type)) {
        *type = sdsReqType(usable);
        *hdrlen = sdsHdrSize(*type);
        return 1;
    }
    return 0;
}
```

`bufsize` 是分配器给的**真实**可用字节数（不是我们请求的数量），
`usable = bufsize - hdrlen - 1` 是扣掉头部和 `\0` 之后真正能装内容的字节数。
如果它超过了当前类型的上限，就把 `type` 和 `hdrlen` 一起改掉，返回 1 表示「类型被改过」。

## 4.4 一次扩容的完整过程

打开[SDS 追加](/labs/redis/#sds)，让字符串只剩四字节空位。追加 4 和 5 字节，分别需要多少新容量？

这一节回答：**`APPEND` 之后，sds 到底做了什么？什么时候 `realloc`，什么时候 `malloc`？**

核心函数是 `_sdsMakeRoomFor()`，逐字抄：

```c
// src/sds.c:278-337
sds _sdsMakeRoomFor(sds s, size_t addlen, int greedy) {
    void *sh, *newsh;
    size_t avail = sdsavail(s);
    size_t len, newlen, reqlen;
    char type, oldtype = sdsType(s);
    int hdrlen;
    size_t bufsize, usable;
    int use_realloc;

    /* Return ASAP if there is enough space left. */
    if (avail >= addlen) return s;

    len = sdslen(s);
    sh = (char*)s-sdsHdrSize(oldtype);
    reqlen = newlen = (len+addlen);
    assert(newlen > len);   /* Catch size_t overflow */
    if (greedy == 1) {
        if (newlen < SDS_MAX_PREALLOC)
            newlen *= 2;
        else
            newlen += SDS_MAX_PREALLOC;
    }

    type = sdsReqType(newlen);

    /* Don't use type 5: the user is appending to the string and type 5 is
     * not able to remember empty space, so sdsMakeRoomFor() must be called
     * at every appending operation. */
    if (type == SDS_TYPE_5) type = SDS_TYPE_8;

    hdrlen = sdsHdrSize(type);
    assert(hdrlen + newlen + 1 > reqlen);  /* Catch size_t overflow */
    use_realloc = (oldtype == type);
    if (use_realloc) {
        newsh = s_realloc_usable(sh, hdrlen + newlen + 1, &bufsize, NULL);
        if (newsh == NULL) return NULL;
        s = (char*)newsh + hdrlen;
        if (adjustTypeIfNeeded(&type, &hdrlen, bufsize)) {
            memmove((char *)newsh + hdrlen, s, len + 1);
            s = (char *)newsh + hdrlen;
            s[-1] = type;
            sdssetlen(s, len);
        }
    } else {
        /* Since the header size changes, need to move the string forward,
         * and can't use realloc */
        newsh = s_malloc_usable(hdrlen + newlen + 1, &bufsize);
        if (newsh == NULL) return NULL;
        adjustTypeIfNeeded(&type, &hdrlen, bufsize);
        memcpy((char*)newsh+hdrlen, s, len+1);
        s_free(sh);
        s = (char*)newsh+hdrlen;
        s[-1] = type;
        sdssetlen(s, len);
    }
    usable = bufsize - hdrlen - 1;
    assert(type == SDS_TYPE_5 || usable <= sdsTypeMaxSize(type));
    sdssetalloc(s, usable);
    return s;
}
```

公共入口只有一个，贪心模式是默认——`sdsMakeRoomFor()`（`src/sds.c:sdsMakeRoomFor`）
就是 `_sdsMakeRoomFor(s, addlen, 1)`；另有一个 `sdsMakeRoomForNonGreedy()` 走
`greedy = 0`（`src/sds.c:sdsMakeRoomForNonGreedy`）。

### 逐步拆解

| 步骤 | 做了什么 |
| --- | --- |
| 1 | `avail = sdsavail(s)`（= `alloc - len`）。够用就 `return s`，指针一动不动 |
| 2 | `newlen = len + addlen`，然后贪心扩容：`newlen < SDS_MAX_PREALLOC`（1 MB，`src/sds.h:SDS_MAX_PREALLOC`）就 `newlen *= 2`，否则 `newlen += SDS_MAX_PREALLOC` |
| 3 | `type = sdsReqType(newlen)` 重新选型；`TYPE_5` 提升成 `TYPE_8`（TYPE_5 没有 `alloc` 字段，记不住空闲空间） |
| 4 | `use_realloc = (oldtype == type)`，**这一个比较决定了后面走哪条路** |
| 5a | 类型没变：`s_realloc_usable()` 原地撑大；再跑一次 `adjustTypeIfNeeded()` 兜底 |
| 5b | 类型变了：`s_malloc_usable()` 新分配 + `memcpy` 搬 `len+1` 字节 + `s_free()` 释放旧块 |
| 6 | `sdssetalloc(s, usable)`，把真实可用字节数写回头部 |

### 两条分支，画出来看

```
 情况 A：oldtype == type（use_realloc = 1）—— 头部大小不变，可以原地扩
     旧块                          新块（同一块内存，被撑大）
   +--------+------------------+   +--------+------------------------+
   | hdr8   | "hello"          |──►| hdr8   | "hello"                |
   +--------+------------------+   +--------+------------------------+
      sh ──┘                                   └── sh（地址可能变）

 情况 B：oldtype != type（use_realloc = 0）—— 头部大小变了，buf 偏移量跟着变
     旧块                                  新块
   +--------+------------------+         +---------+---------------------+
   | hdr8   | "hello"          │  memcpy │ hdr16  | "hello"               |
   +--------+------------------+  ─────►  +---------+---------------------+
      sh ──┘  s_free(旧块)                     sh ──┘  s = newsh + hdrlen
```

**为什么类型变了就不能 `realloc`？** 因为 `realloc` 保持的是**块首地址**不变，
而 sds 的 `s = newsh + hdrlen` 里 `hdrlen` 变了：`sdshdr8` 是 3 字节、`sdshdr16` 是 5 字节，
同一个 `newsh` 加上不同的偏移会指向不同的位置。更根本的是，旧块里的数据是在
`oldtype` 的坐标系下（`len` 字段只有 1 字节），搬过去要重解释，所以必须 `memcpy`。

**为什么每次扩容都要重新选类型？** 因为 `alloc` 字段的宽度跟着类型走。
`sdshdr8` 的 `alloc` 只有 1 字节，最大 255；如果一个字符串长到 1000 字节还留在
`sdshdr8` 上，`alloc` 字段就会溢出——`sdssetalloc()` 里那个 `switch` 会把 1000 截成 232。
所以「类型」不是「创建时定一次就完事」，而是**每次扩容都按新的目标长度重新算**。
**贪心扩容是为了摊还 O(1)**：`newlen *= 2` 意味着 n 次、每次 1 字节的 `APPEND`，
总扩容次数是 O(log n) 而不是 O(n)。`SDS_MAX_PREALLOC` 是 1 MB（`src/sds.h:SDS_MAX_PREALLOC`）：
小于 1 MB 翻倍，超过 1 MB 就每次固定加 1 MB，避免大字符串翻倍导致的内存尖峰。

## 4.5 sds 的常用操作

这一节回答：**日常写代码会用到哪些 sds 函数，各自干什么、代码在哪？**

**创建。** `sdsnewlen()` 是底层入口（`src/sds.c:sdsnewlen`）：给定长度创建，
长度由调用方说了算，所以二进制安全。`sdsnew()` 则从一个 C 字符串创建，内部现算长度
（就是 4.1 开头那段代码）。

**拼接。** `sdscatlen()` 是最常用的一个，也是最典型的「二进制安全」实现——
用 `memcpy` 而不是 `strcpy`，用 `sdslen` 而不是 `strlen`：

```c
// src/sds.c:534-543
sds sdscatlen(sds s, const void *t, size_t len) {
    size_t curlen = sdslen(s);

    s = sdsMakeRoomFor(s,len);
    if (s == NULL) return NULL;
    memcpy(s+curlen, t, len);
    sdssetlen(s, curlen+len);
    s[curlen+len] = '\0';
    return s;
}
```

注意 `sdssetlen(s, curlen+len)`：长度是**显式记账**的，不是靠扫描出来的。
这就是 4.1 里「长度 O(1)」的兑现。

`sdscatfmt()`（`src/sds.c:sdscatfmt`）是 printf 风格的拼接，但它**只支持一个子集**的格式符。
函数体一上来就按「格式串长度的两倍」预留缓冲区：

```c
// src/sds.c:680-687
    /* To avoid continuous reallocations, let's start with a buffer that
     * can hold at least two times the format string itself. It's not the
     * best heuristic but seems to work in practice. */
    s = sdsMakeRoomFor(s, strlen(fmt)*2);
    va_start(ap,fmt);
    f = fmt;    /* Next format specifier byte to process. */
    i = initlen; /* Position of the next byte to write to dest str. */
    while(*f) {
```

支持的格式符写在 `src/sds.c:sdscatfmt`：`%s`（C 字符串）、`%S`（sds 字符串）、
`%i` / `%I`（有符号整型）、`%u` / `%U`（无符号整型）、`%%`（字面量 `%`）。

**释放。**

```c
// src/sds.c:221-231
void sdsfree(sds s) {
    if (s == NULL) return;
    if (sdsType(s) == SDS_TYPE_5) {
        /* TYPE_5 has no alloc field so sdsAllocSize() returns the requested
         * size which may not match the actual allocation, so not suitable for
         * s_free_with_size(). */
        s_free(sdsAllocPtr(s));
    } else {
        s_free_with_size(sdsAllocPtr(s), sdsAllocSize(s));
    }
}
```

**这里的 TYPE_5 特判是重点。** 注释已经解释得很清楚：TYPE_5 没有 `alloc` 字段，
所以 `sdsAllocSize()` 只能返回「请求的大小」，不一定等于实际分配的大小。
而 `s_free_with_size()`（底层是 jemalloc 的 `sdallocx`）要求你给的 size 必须准确，
否则 jemalloc 会算错 size class。所以 TYPE_5 只能走普通的 `s_free()`，交给分配器自己查大小。

### 函数速查表

| 函数 | 用途 | 行号 |
| --- | --- | --- |
| `sdsnewlen(init, initlen)` | 按长度创建，二进制安全 | `src/sds.c:sdsnewlen` |
| `sdsnew(init)` | 从 C 字符串创建（内部 `strlen`） | `src/sds.c:sdsnew` |
| `sdsempty()` / `sdsdup(s)` | 空串 / 深拷贝 | `src/sds.c:sdsempty`、`src/sds.c:sdsdup` |
| `sdscatlen(s, t, len)` | 追加二进制安全的字节串 | `src/sds.c:sdscatlen` |
| `sdscat(s, t)` / `sdscatsds(s, t)` | 追加 C 字符串 / 另一个 sds | `src/sds.c:sdscat`、`src/sds.c:sdscatsds` |
| `sdscatfmt(s, fmt, ...)` | printf 风格拼接（格式符子集） | `src/sds.c:sdscatfmt` |
| `sdsfree(s)` | 释放（TYPE_5 走特判） | `src/sds.c:sdsfree` |
| `sdsMakeRoomFor(s, addlen)` | 预留空间，贪心扩容 | `src/sds.c:sdsMakeRoomFor` |
| `sdsRemoveFreeSpace(s, would_regrow)` | 收缩掉尾部空闲区 | `src/sds.c:sdsRemoveFreeSpace` |
| `sdslen(s)` / `sdsavail(s)` | O(1) 取长度 / 剩余空间 | `src/sds.h:sdslen`、`src/sds.h:sdsavail` |
| `sdsAllocSize(s)` / `sdsAllocPtr(s)` | 总占用字节 / 真实分配块指针 | `src/sds.h:sdsAllocSize`、`src/sds.c:sdsAllocPtr` |
| `sdsType(s)` / `sdsHdrSize(type)` | O(1) 取类型号 / 头部字节数 | `src/sds.h:sdsType`、`src/sds.h:sdsHdrSize` |

## 4.6 sds 与 zmalloc 的关系

这一节回答：**sds 占的内存，Redis 自己知不知道？**

sds 表面上有一套自己的分配器接口（`s_malloc` / `s_realloc` / `s_free`），
但打开 `src/sdsalloc.h` 就明白了——它们全是 zmalloc 的宏别名：

```c
// src/sdsalloc.h:25-35
#define s_malloc zmalloc
#define s_realloc zrealloc
#define s_trymalloc ztrymalloc
#define s_tryrealloc ztryrealloc
#define s_free zfree
#define s_free_with_size zfree_with_size
#define s_malloc_usable zmalloc_usable
#define s_realloc_usable zrealloc_usable
#define s_trymalloc_usable ztrymalloc_usable
#define s_tryrealloc_usable ztryrealloc_usable
#define s_free_usable zfree_usable
```

（这一组宏是给「把 sds 单独链出去用」的场合准备的——`src/sds.h:sds_malloc` 的注释说明了这一点：
「Sometimes the program SDS is linked to, may use a different set of allocators」。）

**结论：sds 没有第二本账。** sds 的每一次分配走的都是 `zmalloc`，
而 `zmalloc` 的记账就是 `used_memory` 的来源：`zmalloc_used_memory()`
（`src/zmalloc.c:zmalloc_used_memory`）把各线程记账槽求和，`INFO memory` 里的 `used_memory`
取的就是这个返回值（`genRedisInfoString()` 调它，`src/server.c:genRedisInfoString` 输出 `used_memory:%zu`）。
所以**每一个 sds 的每一个字节都已经在 `used_memory` 里了**，
不存在「sds 内存没被统计」这种坑。

那如果想知道某个 sds 到底占了多少字节（含分配器的内部碎片）呢？
`sdsZmallocSize()`（`src/networking.c:sdsZmallocSize`）就是干这个的：它先调
`sdsAllocPtr()`（`src/sds.c:sdsAllocPtr`）退回真正的分配块首地址，再交给 `zmalloc_size()`
（在 jemalloc 下就是 `je_malloc_usable_size()`），问的是「分配器实际给了我多少字节」。
这跟 `sdsAllocSize()`（`src/sds.h:sdsAllocSize`，按 header 里的 `alloc` 字段算）不是一回事：
后者是「我打算用多少」，前者是「我实际占了多少」。
第 03 篇《zmalloc：Redis 怎么记自己的内存》讲的就是这套账。

## 4.7 sds 之上：redisObject 与 kvobj

这一节回答：**字符串在 Redis 里到底挂在什么东西下面？**

sds 只是「值」。Redis 里一个 key 对应的完整对象是 `struct redisObject`，
`ptr` 字段指向真正的值（对字符串类型来说就是 sds）。

**先纠正一个网文常见错误**：在**本仓库**里，`struct redisObject` 的定义
**不在 `src/server.h`，而在 `src/object.h`**。`src/server.h:RedisModuleKeyOptCtx` 只有一行前向声明
`struct redisObject;`——按上游 8.x 的习惯去 `src/server.h` 里找，会扑空。

```c
// src/object.h:104-116
struct redisObject {
    unsigned type:4;
    unsigned encoding:5;
    unsigned refcount : OBJ_REFCOUNT_BITS;
    unsigned iskvobj : 1;   /* 1 if this struct serves as a kvobj base */
    
    /* metabits and lru are Relevant only when iskvobj is set: */     
    unsigned metabits :8;  /* Bitmap of metadata (+expiry) attached to this kvobj */
    unsigned lru:LRU_BITS; /* LRU time (relative to global lru_clock) or
                            * LFU data (least significant 8 bits frequency
                            * and most significant 16 bits access time). */
    void *ptr;
};
```

同一个结构体有两个 typedef：`robj`（通用对象）和 `kvobj`（键值对象基座），
分别在 `src/object.h:robj` 和 `src/object.h:kvobj`。

### 位域布局

```
   struct redisObject（gcc / x86-64，小端，位域从低位往高位分配）
   byte 0     byte 1     byte 2   byte 3  byte 4   byte 5   byte 6   byte 7
   +---------+---------+--------+-------+-------+-------+-------+-------+
   |type (4) |encoding(5)| refcount (22 bits，跨 byte 1~3) |iskvobj|  ...
   | 0..3    |  4..8    |           9..30                |  31   |
   +---------+---------+--------+-------+-------+-------+-------+-------+
   |   metabits (8)    |   lru (24 bits，跨 byte 5~7)    |  ....  |
   +------------------+----------------------------------+----------+
   |                    ptr（void *，8 字节）               |
   +---------------------------------------------------------+----------+
   合计：4+5+22+1+8+24 = 64 bit = 8 字节（位域）+ 8 字节指针 = 16 字节
```

各字段的宽度都有对应的宏（`src/object.h:LRU_BITS`）：

| 字段 | 位宽 | 宏 | 含义 |
| --- | --- | --- | --- |
| `type` | 4 | — | 对象类型，取值 `OBJ_*`（`src/server.h:OBJ_STRING`） |
| `encoding` | 5 | — | 内部编码，取值 `OBJ_ENCODING_*`（`src/object.h:OBJ_ENCODING_RAW`） |
| `refcount` | 22 | `OBJ_REFCOUNT_BITS`（`src/object.h:OBJ_REFCOUNT_BITS`） | 引用计数 |
| `iskvobj` | 1 | — | 1 表示这块内存是 kvobj 的基座 |
| `metabits` | 8 | `OBJ_NUM_KVMETA_BITS`（`src/object.h:OBJ_NUM_KVMETA_BITS`） | 挂在这个 kvobj 上的元数据位图（含过期时间） |
| `lru` | 24 | `LRU_BITS`（`src/object.h:LRU_BITS`） | LRU 时间或 LFU 数据 |

4 + 5 + 22 + 1 + 8 + 24 = 64，正好占满 8 字节，再加一个 `void *ptr` 就是 16 字节——
和 `src/object.h:kvobj` 注释里画的 `| serverObject | 16 bytes |` 对得上。

### 类型常量与编码常量

`OBJ_*` 定义在 `src/server.h`（注意：不在 `src/object.h`），
`src/server.h:OBJ_STRING` 给出全部取值：

| 类型 | 值 | 类型 | 值 |
| --- | --- | --- | --- |
| `OBJ_STRING` | 0 | `OBJ_HASH` | 4 |
| `OBJ_LIST` | 1 | `OBJ_MODULE` | 5 |
| `OBJ_SET` | 2 | `OBJ_STREAM` | 6 |
| `OBJ_ZSET` | 3 | `OBJ_ARRAY` | 7 |
| — | — | `OBJ_BITMAP` | 8 |

`OBJ_ENCODING_*` 则定义在 `src/object.h:OBJ_ENCODING_RAW`，一共 17 个取值（`RAW` 到 `BITMAP_ROARING`）。
`type` 是「用户视角的类型」，`encoding` 是「内部怎么存」，两者正交——
一个 `type` 可以有多种 `encoding`。跟 sds 直接相关的有三个：

| 编码 | 含义 | 和 sds 的关系 |
| --- | --- | --- |
| `OBJ_ENCODING_RAW` | 原始表示 | `ptr` 就是一个独立分配的 sds |
| `OBJ_ENCODING_EMBSTR` | 内嵌 sds | 小字符串直接内嵌在 `robj` 后面，省一次分配 |
| `OBJ_ENCODING_INT` | 整数编码 | 不是字符串了，`ptr` 存的是 `long long` |

`OBJ_ENCODING_EMBSTR` 是 sds 和 `robj` 咬合得最紧的地方：长度 ≤ 44 的字符串会被内嵌进
`robj` 本身（`src/object.c` 的 `createEmbeddedStringObject`），此时 `robj` 后面紧跟着的就是
一个 `sdshdr8`——因为内嵌要求头部大小固定，所以 embstr **永远是 TYPE_8**，
`src/object.c:decrRefCount` 有断言 `serverAssert(sdsType(o->ptr) == SDS_TYPE_8);` 守着。

### kvobj：把 key 也内嵌进来

`iskvobj` 为 1 时，`metabits` 和 `lru` 才有意义——它们描述的是「这个键值对」的元数据
（比如过期时间），而不是「值」的元数据。`src/object.h:kvobj` 的注释画了 kvobj 的完整布局：

- `robj` 本体（16 字节）；
- 紧跟其后 1 个字节 `kvbits`（额外的元数据位）；
- 再往后是内嵌的 key（一个 sds）；
- 再往后是内嵌的 value（小字符串时）。

也就是说，**在 kvobj 模式下，key 本身也是一个 sds**——和 value 走的是同一套类型选择、
同一套扩容逻辑。本文的 sds 知识到这里直接复用到 key 上。

## 4.8 本章要点回顾

### 关键要点

1. `sds` 就是 `char *`（`src/sds.h:sds`），指向字符串第一个字节；头部在指针**前面**，
   `s[-1]` 是 `flags` 字节（`src/sds.h:sdsType`），`flags` 低 3 bit 是类型号（`src/sds.h:SDS_TYPE_MASK`）。
2. 五种头 `sdshdr5/8/16/32/64` 的大小分别是 1、3、5、9、17 字节，都是 `__packed__` 的，
   没有 padding（`src/sds.h:sdshdr5`）。
3. **本仓库的 `sdsReqType()` 阈值和上游不一样**：它减去了头部大小和 1 字节的 `\0`，
   所以 TYPE_8 的上界是 252 而不是 255（原因见 `src/sds.c:sdsReqType` 的注释）。
4. 类型不是「创建时定一次」——每次扩容都按新的目标长度重新 `sdsReqType()`，
   否则 `alloc` 字段（宽度随类型变化）会被截断。
5. `use_realloc = (oldtype == type)` 是扩容的分水岭（`src/sds.c:_sdsMakeRoomFor`）：类型没变走
   `s_realloc_usable` 原地扩；类型变了必须 `s_malloc_usable` + `memcpy` 搬数据 + 释放旧块。
6. 贪心扩容（`newlen *= 2`，上限 `SDS_MAX_PREALLOC` = 1 MB，`src/sds.h:SDS_MAX_PREALLOC`）
   是 `APPEND` 能摊还 O(1) 的原因。
7. `sdsfree()` 对 TYPE_5 走特判（`src/sds.c:sdsfree`）：TYPE_5 没有 `alloc` 字段，
   `sdsAllocSize()` 给不出真实分配大小，不能喂给 `s_free_with_size()`。
8. sds 的分配器就是 zmalloc（`src/sdsalloc.h:s_malloc`），
   所以 sds 的内存自动计入 `used_memory`，**没有第二本账**。
9. 本仓库里 `struct redisObject` 定义在 `src/object.h:redisObject`（不是 `src/server.h`），
   位域 4+5+22+1+8+24 = 64 位，加一个 `void *ptr` 共 16 字节；
   `OBJ_*` 在 `src/server.h:OBJ_STRING`，`OBJ_ENCODING_*` 在 `src/object.h:OBJ_ENCODING_RAW`。

## 4.9 接下来

下一站是本合集 L3 系列第 05 篇《kvstore 与 dict：键空间怎么组织》。

本文把「一个字符串值」拆到了字节级别，但还没回答「key 和 value 是怎么被组织起来放进哈希表的」。
第 05 篇会接着往下走：`server.db[j].keys` 是一个 `kvstore`（`src/kvstore.c`），
它把 `dict` 包在外面做多 db 分片；`dict` 里的 key 是 sds，value 是 `robj *`——
本文讲的 sds 内存布局，正好就是那张哈希表的 key 的内存布局。

带着一个问题进去：**Redis 明明是单线程主循环，为什么要在 dict 外面再包一层 kvstore？**
答案跟本文的 sds 直接相关——因为 key 的长度是已知的（O(1)），
才能在多个 db 之间按 key 的哈希槽做快速定位。

## 引用

本文涉及的结构体、宏与函数，均取自 Redis 源码
（`/work/ai/cwork/redis`，分支 `unstable`，
`git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55f`，
核对时间：2026-12-04）：

| 事实 | 出处 |
| --- | --- |
| `sds` 的类型定义 `typedef char *sds;` | `src/sds.h:sds` |
| 五种头部结构体 `sdshdr5/8/16/32/64` | `src/sds.h:sdshdr5` |
| 类型常量 `SDS_TYPE_*`、`SDS_TYPE_MASK`、`SDS_TYPE_BITS` | `src/sds.h:SDS_TYPE_5` |
| 指针偏移宏 `SDS_HDR_VAR` / `SDS_HDR` | `src/sds.h:SDS_HDR_VAR` |
| `sdsType()` 从 `s[-1]` 取类型号 | `src/sds.h:sdsType` |
| `sdslen()` / `sdsavail()` | `src/sds.h:sdslen`、`src/sds.h:sdsavail` |
| `sdsAllocSize()` / `sdsHdrSize()` | `src/sds.h:sdsAllocSize`、`src/sds.h:sdsHdrSize` |
| `SDS_MAX_PREALLOC` = 1 MB | `src/sds.h:SDS_MAX_PREALLOC` |
| 阈值扣掉头部大小的原因注释 | `src/sds.c:sdsReqType` |
| `sdsReqType()` 类型选择 | 同上 |
| `sdsTypeMaxSize()` / `adjustTypeIfNeeded()` | `src/sds.c:sdsTypeMaxSize`、`src/sds.c:adjustTypeIfNeeded` |
| `sdsnewlen()` / `sdsnew()` / `sdsempty()` / `sdsdup()` | `src/sds.c:sdsnewlen`、`src/sds.c:sdsnew`、`src/sds.c:sdsempty`、`src/sds.c:sdsdup` |
| `sdsfree()` 与 TYPE_5 特判 | `src/sds.c:sdsfree` |
| `_sdsMakeRoomFor()` 扩容全过程 | `src/sds.c:_sdsMakeRoomFor` |
| `sdsMakeRoomFor()` / `sdsMakeRoomForNonGreedy()` / `sdsRemoveFreeSpace()` | `src/sds.c:sdsMakeRoomFor`、`src/sds.c:sdsMakeRoomForNonGreedy`、`src/sds.c:sdsRemoveFreeSpace` |
| `sdsAllocPtr()` | `src/sds.c:sdsAllocPtr` |
| `sdscatlen()` / `sdscat()` / `sdscatsds()` | `src/sds.c:sdscatlen`、`src/sds.c:sdscat`、`src/sds.c:sdscatsds` |
| `sdscatfmt()` 与支持的格式符 | `src/sds.c:sdscatfmt` |
| sds 分配器到 zmalloc 的宏映射 | `src/sdsalloc.h:s_malloc` |
| `zmalloc_used_memory()` / `sdsZmallocSize()` | `src/zmalloc.c:zmalloc_used_memory`、`src/networking.c:sdsZmallocSize` |
| `struct redisObject` 位域定义 / `robj`、`kvobj` typedef | `src/object.h:redisObject`、`src/object.h:robj`、`src/object.h:kvobj` |
| kvobj 内存布局注释 | `kvobj` |
| `LRU_BITS` / `OBJ_NUM_KVMETA_BITS` / `OBJ_REFCOUNT_BITS` | `src/object.h:LRU_BITS` |
| `OBJ_ENCODING_*` 编码常量 | `src/object.h:OBJ_ENCODING_RAW` |
| `OBJ_*` 类型常量 | `src/server.h:OBJ_STRING` |
| `struct redisObject` 在 server.h 只有前向声明 | `src/server.h:RedisModuleKeyOptCtx` |
| `setrangeCommand()` 用 `sdslen` 取长度 | `src/t_string.c:setrangeCommand` |
| embstr 断言恒为 TYPE_8 | `src/object.c:decrRefCount` |
