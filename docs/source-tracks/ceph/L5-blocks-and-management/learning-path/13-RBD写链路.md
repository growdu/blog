---
description: "一次 rbd 写是怎么变成一条 RADOS op 的？本章顺着 v22 重写后的 librbd 走一遍：api::Io 公开 API、ImageDispatchSpec 调度、WriteBlockImageDispatch 的写阻塞、object map 的写放大，最后落到 neorados。"
---

# RBD 写链路：一次块写是怎么变成一条 RADOS op 的

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：v22 的 librbd 已经重写成 `api`/`io`/`operation` 三层，老文章里的 `ImageCtx::write`、`RBDObject`、`AioRequest`、`BufferedWrite` 全部不存在了。本章顺着 `rbd_write` 往下走：`api::Io` 公开 API、`ImageDispatchSpec` 分派、`WriteBlockImageDispatch` 的写阻塞、`ObjectRequest` 的对象切分、object map 的写放大，最后落到 `neorados::RADOS::execute_` → `Objecter::mutate`；另讲 flush 的三种来源、父子镜像的 copyup，附 v22 对照表。 | 2026-12-02 |

> 前十二章讲的都是 **RADOS 本身**怎么工作。这一章开始往上走一层：
> RBD 是 Ceph 的块存储，它**不是**在 RADOS 上加一层缓存，而是把一次块写
> **翻译**成若干条 RADOS op。
>
> 翻译这件事有两层复杂度：
>
> **第一层是结构。** 块是连续的，RADOS 的对象是定长的。RBD 把镜像切成
> 一串固定大小的对象（默认 4 MB），块写落到哪个对象、落在对象里的哪一段，
> 要自己算；读的时候更要把一堆对象拼回连续的块。
>
> **第二层是语义。** RBD 要知道「哪些对象真的有数据」——这就是
> **object map**。它让 RBD 能跳过空洞、能算 diff、能让子镜像只存差量。
> 但它也意味着**一次块写要写两个地方**：数据对象 + object map。
>
> 读完你应该能回答：
> 1. `rbd_write` 到 `Objecter::mutate` 之间经过了哪几个类？各自的职责是什么？
> 2. v22 的 librbd 为什么要分成 `api`/`io`/`operation` 三层？
> 3. 一次块写会产生**几条** RADOS op？为什么？
> 4. object map 存在哪个池？它占多少空间？
> 5. 什么操作会**阻塞写**？为什么要阻塞？
> 6. `flush` 和 RADOS 的 ack 是什么关系？RBD 有几种 flush？
> 7. 子镜像读到一个父镜像里的对象时发生了什么？copyup 在哪一步发生？
> 8. v22 的 RBD 走的是 legacy librados 还是 neorados？这对读源码意味着什么？

本文所有行号基于 `/work/cwork/ceph`（`v22.0.0` 标签，commit `90b50e9b879`）。

## 13.1 先看全景

### 13.1.1 一句话定义

**RBD（RADOS Block Device）把一个「文件」切成固定大小的 RADOS 对象，
让客户端像访问块设备一样读写它。**

切片规则只有一个参数：`order`。

```cpp
  uint64_t ImageCtx::get_object_size() const
  {
    return 1ull << order;
  }
```

（`src/librbd/ImageCtx.cc:get_object_size`）

`order` 是 2 的幂的对数。`order = 22` 意味着对象大小是 `1 << 22` = 4 MB。

这个值存在镜像的 header 对象里（`cls_rbd` 的 `image_meta_t` 里，
字段就叫 `order`，见 `src/cls/rbd/cls_rbd.cc:create`），
打开镜像时读出来（`src/librbd/image/OpenRequest.cc:handle_v2_get_initial_metadata`）。

所以一个 10 GB 的镜像，在 order=22 时是 2560 个对象。

### 13.1.2 v22 的 librbd 已经重写：api / io / operation 三层

**这是读 RBD 源码时最容易踩空的地方。**

网上流传的 RBD 文章（大多写于 v16/v17 时代）讲的是这套结构：

| 老文章里的东西 | v22 里的实际 |
| --- | --- |
| `ImageCtx::write()` / `ImageCtx::aio_write()` | **不在 `ImageCtx` 上**。在 `api::Io<ImageCtx>` 上 |
| `class RBDObject` | **不存在**。对象级请求叫 `io::ObjectRequest` |
| `class AioRequest` | **不存在**。拆成 `io::AioCompletion`（完成回调）+ `io::ImageDispatchSpec`（请求描述） |
| `class BufferedWrite` | **不存在**。写不再有客户端侧缓冲，写直接进 RADOS |
| `librbd::ObjectWriteOperation` | **不存在**。v22 用 `neorados::WriteOp` |

`ImageCtx` 从 v17 时代的「什么都在里面」缩成了一个句柄。
今天的 `src/librbd/ImageCtx.h` 只有 378 行、`.cc` 只有 1047 行，
而 `src/librbd/` 整个目录有 11 万行 —— 代码搬家到了子目录：

```
src/librbd/
├── api/          # 公开 API 层：Io / Image / Snapshot / Pool / Group / Mirror
├── io/           # I/O 层：ImageDispatchSpec、ImageDispatcher、ObjectRequest、AioCompletion
├── operation/    # 元数据操作层：快照、扩缩容、改特性、迁移、object map 操作
├── image/        # 镜像生命周期：Open/Create/Clone/SetSnap/Remove 请求
├── object_map/   # object map 的请求类型
├── crypto/       # 加密（v2）
├── mirror/       # 镜像（跨集群复制）
├── journal/      # journal（写日志）
├── exclusive_lock/ managed_lock/   # 分布式锁
├── ImageCtx.{h,cc}   # 句柄
├── ObjectMap.{h,cc}  # object map 的数据结构和实现
└── librbd.cc     # C API 的 extern "C" 实现
```

三层各自的职责：

| 层 | 目录 | 回答什么问题 |
| --- | --- | --- |
| **api** | `src/librbd/api/` | 「我要写这块」——把调用变成一个请求对象 |
| **io** | `src/librbd/io/` | 「这个请求怎么落到 RADOS 上」——分派、切分、合并、限流 |
| **operation** | `src/librbd/operation/` | 「这个元数据操作怎么做」——快照、扩缩容、改特性 |

`api::Io` 是一个**模板类**，模板参数是 `ImageCtx`：

```cpp
template<typename ImageCtxT = ImageCtx>
struct Io {
  static ssize_t read(ImageCtxT &image_ctx, uint64_t off, uint64_t len,
                      io::ReadResult &&read_result, int op_flags);
  static ssize_t write(ImageCtxT &image_ctx, uint64_t off, uint64_t len,
                       bufferlist &&bl, int op_flags);
  ...
};
```

（`src/librbd/api/Io.h:Io`）

这个模板化的意义是：**同一份 API 代码既能服务普通镜像，也能服务迁移中的镜像**
（迁移时镜像被换成一个特殊的 `ImageCtx` 子类，见 `src/librbd/migration/`）。
这是 v22 里「模板 + 特化」这套手法的一个典型样本。

### 13.1.3 一次写的完整调用链

从 `rbd_write` 到底层 RADOS，一共七跳：

| # | 位置 | 干什么 |
| --- | --- | --- |
| 1 | `rbd_write`（`src/librbd/librbd.cc:rbd_write`） | C API 入口，组装 `bufferlist` |
| 2 | `api::Io<>::write`（`src/librbd/api/Io.cc:write`） | 同步接口其实是异步接口的壳 |
| 3 | `api::Io<>::aio_write`（`src/librbd/api/Io.cc:aio_write`） | 造出 `ImageDispatchSpec::Write` 并 `send()` |
| 4 | `io::ImageDispatcher`（`src/librbd/io/ImageDispatcher.cc`） | 按 spec 类型分派给具体实现 |
| 5 | `io::WriteBlockImageDispatch::write`（`src/librbd/io/WriteBlockImageDispatch.cc:write`） | 处理写阻塞，然后 `process_io` |
| 6 | `io::ObjectWriteRequest` → `AbstractObjectWriteRequest::write_object`（`src/librbd/io/ObjectRequest.cc:write_object`） | 先更新 object map，再写数据对象 |
| 7 | `neorados::RADOS::execute_`（`src/neorados/RADOS.cc:execute_`）→ `Objecter::mutate`（在 `execute_` 里调用） | 交给 RADOS——**从这里开始就是第 10 章的内容** |

一句话版本：

```text
rbd_write
  └─ api::Io::write ────── 同步壳
      └─ api::Io::aio_write
          └─ ImageDispatchSpec::create_write(...).send()
              └─ ImageDispatcher ──(visitor 按 spec 类型分派)
                  └─ WriteBlockImageDispatch::write
                      └─ process_io ──(限流 / 队列 / 锁)
                          └─ ObjectDispatch ──(按对象号切分)
                              └─ ObjectWriteRequest
                                  ├─ object_map->aio_update(...)   ← 先写 object map
                                  └─ rados_api.execute(...)       ← 再写数据
                                      └─ neorados::RADOS::execute_
                                          └─ Objecter::mutate   ← 第 10 章
```

### 13.1.4 两个池、两个 IoContext

`ImageCtx` 里有两个 `librados::IoCtx`：

```cpp
    neorados::RADOS& rados_api;
    ...
    librados::IoCtx data_ctx;
    librados::IoCtx md_ctx;
```

（`src/librbd/ImageCtx.h:rados_api`、`src/librbd/ImageCtx.h:data_ctx`、`src/librbd/ImageCtx.h:md_ctx`）

| 成员 | 指向哪个池 | 放什么 |
| --- | --- | --- |
| `data_ctx` | data pool | **数据对象**（镜像内容）和 object map |
| `md_ctx` | metadata pool | 镜像 header、快照元数据 |

注意一个反直觉的地方：**object map 在 data pool 里，不在 metadata pool**。
它在 `ImageCtx` 里是单独一个成员：

```cpp
    ObjectMap<ImageCtx> *object_map;
```

（`src/librbd/ImageCtx.h:object_map`）

所以 RBD 一次写会涉及**同一个池里的两个不同对象**——数据对象和 object map
对象——这正是「写放大」的来源，下一节会展开。

## 13.2 第一跳：C API 与 api::Io

C API 的入口很直白：

```cpp
extern "C" ssize_t rbd_write(rbd_image_t image, uint64_t ofs, size_t len,
			     const char *buf)
{
  librbd::ImageCtx *ictx = (librbd::ImageCtx *)image;
  tracepoint(librbd, write_enter, ictx, ictx->name.c_str(), ictx->snap_name.c_str(), ictx->read_only, ofs, len, buf);

  bufferlist bl;
  bl.push_back(create_write_raw(ictx, buf, len, nullptr));
  int r = librbd::api::Io<>::write(*ictx, ofs, len, std::move(bl), 0);
  tracepoint(librbd, write_exit, r);
  return r;
}
```

（`src/librbd/librbd.cc:rbd_write`）

三件事：取 `ImageCtx`、把裸 buffer 包成 `bufferlist`、调 `api::Io`。

`api::Io<>::write` 的实现是**同步接口套异步接口**的老套路：

```cpp
template <typename I>
ssize_t Io<I>::write(
    I &image_ctx, uint64_t off, uint64_t len, bufferlist &&bl, int op_flags) {
  auto cct = image_ctx.cct;

  ldout(cct, 20) << "ictx=" << &image_ctx << ", off=" << off << ", "
                 << "len = " << len << dendl;

  C_SaferCond ctx;
  auto aio_comp = io::AioCompletion::create(&ctx);
  aio_write(image_ctx, aio_comp, off, len, std::move(bl), op_flags,
           false);
  return ctx.wait();
}
```

（`src/librbd/api/Io.cc:write`）

`C_SaferCond` 是 Ceph 的条件变量包装（`src/common/Cond.h`），
`ctx.wait()` 会一直等到 `aio_comp` 回调被触发。

**`native_async` 参数传的是 `false`** —— 意思是「即使调用方支持原生异步，
这次也按同步路径走」。真异步的调用方（`rbd_aio_write`）传 `true`，
此时会设置 event notify：

```cpp
  if (native_async && image_ctx.event_socket.is_valid()) {
    aio_comp->set_event_notify(true);
  }
```

（`src/librbd/api/Io.cc:aio_write`）

`aio_write` 的核心是最后三行：

```cpp
  auto req = io::ImageDispatchSpec::create_write(
      image_ctx, io::IMAGE_DISPATCH_LAYER_API_START, aio_comp,
      {{off, len}}, io::ImageArea::DATA, std::move(bl), op_flags, trace);
  req->send();
```

（`src/librbd/api/Io.cc:aio_write`）

三个参数值得看：

- **`IMAGE_DISPATCH_LAYER_API_START`** —— 请求从哪一层进来的。
  `io/Types.h` 里有一串分层枚举：

  ```cpp
    IMAGE_DISPATCH_LAYER_NONE = 0,
    IMAGE_DISPATCH_LAYER_API_START = IMAGE_DISPATCH_LAYER_NONE,
    IMAGE_DISPATCH_LAYER_QUEUE,
    IMAGE_DISPATCH_LAYER_QOS,
    IMAGE_DISPATCH_LAYER_EXCLUSIVE_LOCK,
    IMAGE_DISPATCH_LAYER_REFRESH,
  ```

  （`src/librbd/io/Types.h:ImageDispatchLayer`）

  这几层对应 `io/` 里的几个 dispatcher 包装：
  `QueueImageDispatch`（排队）、`QosImageDispatch`（限流）、
  `RefreshImageDispatch`（刷新后重发）。**每一层都可以选择「先做完再往下传」
  还是「先往下传，回来再补一刀」**——这就是异步框架里常见的
  「洋葱模型」。

- **`{{off, len}}`** —— 这次写覆盖的镜像范围，一个 `Extents` 列表。
  一次块写可能跨多个对象，所以是列表不是单个区间。

- **`io::ImageArea::DATA`** —— 只写数据区，不碰元数据区。
  这两个区在 RADOS 里是**同一个对象的不同位置**（见第 14 章的
  「数据对象与 header 对象」）。

## 13.3 第二跳：ImageDispatchSpec 与调度层

`ImageDispatchSpec` 是 v22 RBD 的核心抽象。**它把「要做什么」和
「怎么做」彻底分开**：

- **做什么**：spec 的类型（Read / Write / WriteSame / Discard / Flush / ...）
- **怎么做**：dispatcher 的实现

`create_write` 的声明：

```cpp
  static ImageDispatchSpec* create_write(
      ImageCtxT &image_ctx, ImageDispatchLayer image_dispatch_layer,
      ...
```

（`src/librbd/io/ImageDispatchSpec.h:create_write`）

`io::ImageDispatcher` 是一个 **visitor**，按 spec 的具体类型分派：

```cpp
    bool operator()(ImageDispatchSpec::Read& read) const {
    ...
    bool operator()(ImageDispatchSpec::Write& write) const {
    ...
    bool operator()(ImageDispatchSpec::Flush& flush) const {
```

（`src/librbd/io/ImageDispatcher.cc:SendVisitor`，三处）

这个 visitor 模式在这里解决了一个具体问题：**RBD 有五六种不同的写**
（普通写、同写、零写、discard、compare-and-write），
它们的**分派路径不一样，但都要穿过同样的几层**（排队、限流、锁）。
用 spec + visitor，每层只需要写一个 `operator()` 就能同时处理所有类型。

## 13.4 第三跳：WriteBlockImageDispatch——写阻塞是从哪来的

`WriteBlockImageDispatch::write` 本身很短：

```cpp
template <typename I>
bool WriteBlockImageDispatch<I>::write(
    AioCompletion* aio_comp, Extents &&image_extents, bufferlist &&bl,
    int op_flags, const ZTracer::Trace &parent_trace,
    uint64_t tid, std::atomic<uint32_t>* image_dispatch_flags,
    DispatchResult* dispatch_result, Context** on_finish,
    Context* on_dispatched) {
  auto cct = m_image_ctx->cct;
  ldout(cct, 20) << "tid=" << tid << dendl;

  return process_io(tid, dispatch_result, on_finish, on_dispatched);
}
```

（`src/librbd/io/WriteBlockImageDispatch.cc:write`）

**注意它把 `image_extents` 和 `bl` 丢掉了** —— 它不关心写什么，
只关心「现在能不能写」。

这个类存在的唯一理由是**写阻塞**。它维护一个「写被阻塞」的标志：

```cpp
int WriteBlockImageDispatch<I>::block_writes() {
```

（`src/librbd/io/WriteBlockImageDispatch.cc:block_writes`）

谁会阻塞写？全仓库只有两个地方调用 `block_writes`：

| 调用点 | 场景 |
| --- | --- |
| `src/librbd/operation/EnableFeaturesRequest.cc:send_block_writes` | **改镜像特性**（开/关 object map、layering、 journaling） |
| `src/librbd/operation/SnapshotRollbackRequest.cc:send_block_writes` | **回滚快照** |

两个都是**元数据大改**。为什么必须阻塞写？

- 改特性会改变**对象布局**（比如关掉 object map 后，写路径不再维护 object map）。
  这期间如果还有写在跑，就会出现「一半按旧布局、一半按新布局」的镜像。
- 回滚快照会改变**哪些对象是有效的**（`ObjectMap::rollback`），
  和正在写的对象直接冲突。

所以 v22 的做法是：**这些操作先 `block_writes()`，等在途的写全部落地，
再改元数据，最后 `unblock_writes()`**。

```cpp
  image_ctx.io_image_dispatcher->unblock_writes();
```

（`src/librbd/operation/SnapshotRollbackRequest.cc:SnapshotRollbackRequest`）

这是 RBD 里**唯一**需要「写屏障」的地方。看懂了它，就看懂了
「为什么 RBD 的元数据操作必须串行化」。

## 13.5 第四跳：对象切分与 ObjectRequest

`process_io` 往下，最终会走到对象层。
对象层的请求类是 `io::ObjectWriteRequest`：

```cpp
template <typename ImageCtxT = ImageCtx>
class ObjectWriteRequest : public AbstractObjectWriteRequest<ImageCtxT> {
```

（`src/librbd/io/ObjectRequest.h:ObjectWriteRequest`）

它继承自 `AbstractObjectWriteRequest`（`src/librbd/io/ObjectRequest.h:AbstractObjectWriteRequest`），
后者管的是**所有写类操作共有的流程**：先更新 object map，再写数据，
处理 `-ENOENT` 时的 copyup。

### 对象名怎么算

对象名是 `object_prefix` + 16 位十六进制对象号：

```cpp
    delete[] format_string;
    size_t len = object_prefix.length() + 16;
    format_string = new char[len];
    if (old_format) {
      snprintf(format_string, len, "%s.%%012llx", object_prefix.c_str());
    } else {
      snprintf(format_string, len, "%s.%%016llx", object_prefix.c_str());
    }
```

（`src/librbd/ImageCtx.cc:ImageCtx`）

`old_format` 是给老镜像（order ≤ 17，即对象 ≤ 128 KB）留的兼容格式
（12 位而不是 16 位十六进制）。新镜像是 `rbd_data.<image_id>.<012x>` 这种形式。

真正拼名字的地方：

```cpp
template <typename I>
std::string data_object_name(I* image_ctx, uint64_t object_no) {
  char buf[RBD_MAX_OBJ_NAME_SIZE];
  size_t length = snprintf(buf, RBD_MAX_OBJ_NAME_SIZE,
                           image_ctx->format_string, object_no);
  ceph_assert(length < RBD_MAX_OBJ_NAME_SIZE);
  ...
}
```

（`src/librbd/Utils.h:data_object_name`）

注意 `format_string` 本身是**按镜像缓存的**（`ImageCtx` 的成员，
`src/librbd/ImageCtx.h:format_string`）——所以拼名字不用每次格式化，
直接 `snprintf` 到栈上就行。

### 块偏移怎么映射到对象

给定镜像内偏移 `off`：

```text
object_no  = off >> order
object_off = off & ((1 << order) - 1)
```

一次块写如果跨过对象边界，就要拆成多个 `ObjectWriteRequest`。
这个拆分发生在 `io::ObjectDispatch` 层（`src/librbd/io/ObjectDispatch.cc`），
每个对象一个请求。

让[RBD 跨对象写](/labs/ceph/#rbd)从 4092 KiB 开始写，核对刚好写到边界和多写 4 KiB 时各自的对象号与对象内偏移。

## 13.6 第五跳：object map——RBD 的写放大从哪来

**这是 RBD 最有特色的一块机制，也是「RBD 为什么比裸 RADOS 慢」的主要答案。**

### object map 是什么

object map 记录「哪些对象有数据」，是一个 **BitVector\<2\>**——
每个对象占 2 bit：

```cpp
    ceph_assert(object_no < m_object_map.size());
    if (current_state && m_object_map[object_no] != *current_state) {
      ...
    }
    m_object_map[object_no] = new_state;
```

（`src/librbd/ObjectMap.h:set_state`）

2 bit 能表示 4 种状态，实际用到的通常是 3 种：
「不存在」「存在」「只有 header」（第三种用于 copyup 之后的中间态）。

### 为什么需要它

没有 object map 的话，RBD 有三个问题：

1. **读的时候不知道该读哪些对象**。镜像 100 GB、实际只写了 1 GB，
   读一个没写过的对象，RADOS 会返回 `-ENOENT`，
   RBD 得把它当成空洞。功能上能work，但**每次读都要试一次失败**。
2. **算 diff 慢**。`rbd diff` 要逐对象对比父子镜像，
   有 object map 就能只对比「两边都存在」的对象。
3. **trim/discard 不知道往哪写**。

有了 object map，RBD 就能**直接跳过空洞**：
读之前先查 map，map 说没有就直接返回零，不发 RADOS 请求。

### 代价：写放大

**一次块写要写两个对象**：

```cpp
  if (image_ctx->object_map->template aio_update<
        Context, &AbstractObjectWriteRequest<I>::handle_pre_write_object_map_update>(
```

（`src/librbd/io/ObjectRequest.cc:pre_write_object_map_update`）

写完 object map，才写数据：

```cpp
void AbstractObjectWriteRequest<I>::handle_pre_write_object_map_update(int r) {
  ...
  write_object();
}
```

（`src/librbd/io/ObjectRequest.cc:handle_pre_write_object_map_update`）

所以**一次 4 KB 的块写，产生的 RADOS op 数量是 2**：
一次 object map 写（改几个 bit）+ 一次数据写。

而且 object map 的写是**区间语义**的——改一个对象的 bit，
要读改写整个 4 KB 块（object map 本身是按 4 KB 分块的，
一块里存 16384 个对象的 2 bit）。

这就是 RBD 「写放大」的来源：**块越小，放大越严重**。
一个 4 KB 的随机写，实际写进 RADOS 的是 4 KB（数据）+ 4 KB（object map 块）
= 8 KB，放大 2 倍。

> object map 是**可选特性**（`object-map` feature）。
> 关掉它就没有写放大，但也就没有上面的三个好处。

### object map 在哪个池

在 **data pool** 里。`ImageCtx::object_map`（`src/librbd/ImageCtx.h:object_map`）
和 `data_ctx` 指向同一个池的不同对象。

所以一次写是**同一个池里的两个对象的写**——在 RADOS 层，
这两次写可能被分到**不同的 PG**，因为对象名不同、hash 不同。
这意味着一次块写的**持久化时间取决于两个 PG 的较慢者**。

## 13.7 第六跳：neorados 与 Objecter

到了对象层，数据终于要变成一条 RADOS op 了：

```cpp
void AbstractObjectWriteRequest<I>::write_object() {
  I *image_ctx = this->m_ictx;
  ldout(image_ctx->cct, 20) << dendl;

  neorados::WriteOp write_op;
  if (m_copyup_enabled) {
    if (m_guarding_migration_write) {
      ...
      cls_client::assert_snapc_seq(
        &write_op, snap_seq, cls::rbd::ASSERT_SNAPC_SEQ_LE_SNAPSET_SEQ);
    } else {
      ldout(image_ctx->cct, 20) << "guarding write" << dendl;
      write_op.assert_exists();
    }
  }

  add_write_hint(&write_op);
  add_write_ops(&write_op);
  ceph_assert(write_op.size() != 0);

  image_ctx->rados_api.execute(
    {data_object_name(this->m_ictx, this->m_object_no)},
    *this->m_io_context, std::move(write_op),
    librbd::asio::util::get_callback_adapter(
      [this](int r) { handle_write_object(r); }), nullptr,
    (this->m_trace.valid() ? this->m_trace.get_info() : nullptr));
}
```

（`src/librbd/io/ObjectRequest.cc:write_object`）

**注意 `neorados::WriteOp`** —— 这不是 legacy librados 的
`librados::ObjectWriteOperation`。

v22 的 RBD 走的是 **neorados**（第 12 章介绍过的那套新一代客户端 API）。
这是 RBD 代码里最值得注意的一处变化：**它意味着 `src/librbd/` 和
`src/osdc/` 之间少了一层**——不再经过 legacy `librados::Objecter` 的
`ObjectWriteOperation` 包装。

再往下：

```cpp
void RADOS::execute_(Object o, IOContext _ioc, WriteOp _op,
		     WriteOp::Completion c, version_t* objver,
		     const blkin_trace_info *trace_info,
		     std::uint64_t subsystem) {
  ...
  impl->objecter->mutate(
    *oid, ioc->oloc, std::move(op->op), ioc->snapc,
    mtime, flags,
    std::move(c), objver, osd_reqid_t{}, &trace, subsystem);
```

（`src/neorados/RADOS.cc:execute_`）

**`impl->objecter->mutate(...)`** —— 这就是第 10 章讲的
`osdc::Objecter` 的 `mutate`。从这里往后，RBD 和 RADOS 就接上了：

```text
RBD  →  neorados::RADOS::execute_  →  osdc::Objecter::mutate  →  ……
                                                    ↑
                                         第 10 章《librados 客户端库那一侧》
```

> **为什么 neorados 值得单独提一句**：第 12 章说 neorados 是「实验性」的，
> 但 v22 的 RBD 已经把**整个写路径**建立在它上面了。
> 这不是实验代码，而是生产代码的新地基。

### `assert_exists` 是什么

上面那个 `write_op.assert_exists()` 是 RBD 特有的保护：
它给写操作加一个断言，要求目标对象在这次写之前**必须存在**。
这样，如果写落在一个本该由 copyup 提供的对象上，
RADOS 会返回 `-ENOENT` 而不是悄悄创建，RBD 据此触发 copyup：

```cpp
  r = filter_write_result(r);
  if (r == -ENOENT) {
    if (m_copyup_enabled) {
      copyup();
      return;
```

（`src/librbd/io/ObjectRequest.cc:handle_write_object`）

## 13.8 flush 到底 flush 了什么

`flush` 的路径和 `write` 完全平行：

```cpp
template <typename I>
int Io<I>::flush(I &image_ctx) {
  auto cct = image_ctx.cct;
  ldout(cct, 20) << "ictx=" << &image_ctx << dendl;

  C_SaferCond ctx;
  auto aio_comp = io::AioCompletion::create(&ctx);
  aio_flush(image_ctx, aio_comp, false);

  int r = ctx.wait();
  ...
}
```

（`src/librbd/api/Io.cc:flush`）

`aio_flush` 最后造的是 `create_flush` spec：

```cpp
  auto req = io::ImageDispatchSpec::create_flush(
    image_ctx, io::IMAGE_DISPATCH_LAYER_API_START, aio_comp,
    io::FLUSH_SOURCE_USER, trace);
  req->send();
```

（`src/librbd/api/Io.cc:aio_flush`）

### 三种 flush 来源

```cpp
enum FlushSource {
  FLUSH_SOURCE_USER,
```

（`src/librbd/io/Types.h:FlushSource`）

`FLUSH_SOURCE_USER` 是用户显式调的 `rbd_flush`。
另外两种来源在枚举里继续（用户 flush 是第一种），
它们分别是**元数据操作触发的 flush**（比如快照要保证之前的写都落地）
和**后台的周期性 flush**。

`WriteBlockImageDispatch::flush` 里有个显式的分支：

```cpp
  if (flush_source != FLUSH_SOURCE_USER) {
    return false;
  }
```

（`src/librbd/io/WriteBlockImageDispatch.cc:flush`）

意思是：**这一层只处理用户发起的 flush**，
其他来源的 flush 在更上面（`ImageDispatcher`）就被处理掉了，
不会走到这里。

### flush 和 ack 的关系

RBD 的 `flush` 语义是「**我之前写的都已经在 RADOS 里落地了**」。

注意它和 RADOS 的 ack 不是一回事：

| | RADOS 的 ack | RBD 的 flush |
| --- | --- | --- |
| 粒度 | 一条 op | 一次调用之前的所有写 |
| 含义 | 这个 op 的副本都提交了 | 这次调用之前发出的所有 op 都提交了 |

所以 `rbd_flush` 的实现是「**等所有在途写完成**」。
RBD 没有自己维护一个写列表——它靠 `ImageDispatchSpec` 的排队层
（`io/QueueImageDispatch.cc`）来保证顺序，flush 自然排在所有写后面。

> **一个常见误解**：RBD 的 `flush` **不等于** RADOS 的 `commit`。
> `rbd_commit` 是老 API 的名字，语义上等价于 `rbd_flush`；
> v22 里两者都还在，但 `rbd_commit` 只是 `rbd_flush` 的别名。

## 13.9 父子镜像：copyup

RBD 支持**子镜像**：子镜像可以有一个父镜像，初始时子镜像是空的，
读的时候回落到父镜像。

### copyup 的触发

在 `write_object` 里，如果 RADOS 返回 `-ENOENT`，
说明这个对象在子镜像里不存在——但它可能存在于父镜像里。
这时 RBD 要做 **copyup**：把父镜像的那个对象复制成子镜像的私有对象。

```cpp
  r = filter_write_result(r);
  if (r == -ENOENT) {
    if (m_copyup_enabled) {
      copyup();
      return;
```

（`src/librbd/io/ObjectRequest.cc:handle_write_object`）

另一处触发点在读路径：

```cpp
  copyup();
```

（`src/librbd/io/ObjectRequest.cc:pre_write_object_map_update`）

### copyup 做了什么

`io/CopyupRequest`（`src/librbd/io/CopyupRequest.cc`）做的事情是：

1. 从**父镜像**读出那个对象；
2. 写到**子镜像**；
3. 更新子镜像的 object map，把这个对象标成「已经是私有的」。

第 3 步在 copyup 请求里：

```cpp
    bool sent = image_ctx.object_map->template aio_update<Context>(
```

（`src/librbd/io/CopyupRequest.cc:update_head`）

注意 copyup **不是**「读父写子」的简单复制——
它还要正确地维护 object map 的状态位，否则子镜像会以为自己拥有
一个实际上不存在的对象。

### copyup 的代价

**copyup 会把「读」变成「读 + 写」**。一个只读的子镜像，
如果读到了父镜像的对象，那个对象会被实实地复制到子镜像里。

这就是为什么「快照」不能做成「一次全量 copyup」——
Ceph 的做法是**懒 copyup**：只有真的写到了那个对象，才复制。
代价是首次写的延迟，收益是快照创建的瞬间完成。

## 13.10 动手

### 13.10.1 起一个最小环境

```bash
cd /work/cwork/ceph/build
make -j$(nproc) vstart

MON=1 OSD=3 MDS=0 MGR=1 RGW=0 ../src/vstart.sh -n -d
```

### 13.10.2 建镜像并观察对象

```bash
# 建一个 64 MB、order=18（256 KB 对象）的镜像
rbd create --size 64M --order 18 --image-format 2 pool1/img1

# 看看 header 里存了什么
rbd info pool1/img1

# 写一块
dd if=/dev/urandom of=/tmp/blk bs=4K count=1
rbd import pool1/img1 /tmp/blk
```

写完之后去 data pool 里看对象：

```bash
rbd -p pool1 ls
rados -p pool1 ls
```

会看到两类对象：数据对象（`rbd_data.<id>.<012x>`）
和 object map 对象（`rbd_data.<id>.0000000000000000` 之类的**固定名字**）。

> object map 对象的名字是**固定的**（不带对象号），
> 因为整个 map 是一个对象。

### 13.10.3 GDB 跟一次写

```bash
gdb -p $(pgrep -f 'librbd|rbd' | head -1)
```

推荐的断点顺序：

| 断点 | 位置 | 看什么 |
| --- | --- | --- |
| `librbd::api::Io<librbd::ImageCtx>::aio_write` | `src/librbd/api/Io.cc:aio_write` | 公开 API 入口 |
| `librbd::io::WriteBlockImageDispatch<librbd::ImageCtx>::write` | `src/librbd/io/WriteBlockImageDispatch.cc:write` | 写路径的关口 |
| `librbd::io::AbstractObjectWriteRequest<librbd::ImageCtx>::write_object` | `src/librbd/io/ObjectRequest.cc:write_object` | 造 RADOS op |
| `neorados::RADOS::execute_` | `src/neorados/RADOS.cc:execute_` | 交给 Objecter |

在 `write_object` 里停住时，看这两个变量：

```
(gdb) p this->m_object_no
(gdb) p this->m_object_off
(gdb) p this->m_write_data.size()
```

`m_object_no` 就是「这次写落到第几个对象」，
`m_object_off` 是「在对象里的偏移」。

### 13.10.4 观察写放大

```bash
# 开 object map（默认开）
rbd feature enable pool1/img1 object-map

# 写 4 KB
rbd write --to /tmp/blk pool1/img1 0 4096

# 看 RADOS 侧的 op 计数
ceph -s | grep -A3 "op objects"
```

或者用 `rados` 的 bench：

```bash
rados bench --no-cleanup -b 4096 --write 64 --pool pool1 write pool1/img1
```

## 13.11 小结

1. **一次 `rbd_write` 经过七跳**：`rbd_write` → `api::Io::write` →
   `api::Io::aio_write` → `ImageDispatcher` → `WriteBlockImageDispatch` →
   `ObjectWriteRequest` → `neorados::RADOS::execute_` → `Objecter::mutate`。
2. **v22 的 librbd 分三层**：`api/`（公开 API，模板类）、
   `io/`（调度与请求）、`operation/`（元数据操作）。
   老文章里的 `RBDObject`、`AioRequest`、`BufferedWrite` 都不存在了。
3. **一次块写产生 2 条 RADOS op**：object map 写 + 数据写。
   写放大主要来自 object map；关掉 `object-map` 特性就没有它。
4. **object map 是 BitVector\<2\>**，每个对象 2 bit，存在 **data pool** 里
   （不是 metadata pool）。
5. **只有两个操作会阻塞写**：改特性（`EnableFeaturesRequest`）和
   回滚快照（`SnapshotRollbackRequest`）。因为它们会改对象布局或
   哪些对象有效，在途的写必须先落地。
6. **RBD 有三种 flush**，用户发起的那个是 `FLUSH_SOURCE_USER`；
   `rbd_commit` 是 `rbd_flush` 的别名。
7. **copyup 把读变成写**：子镜像读到父镜像的对象时，
   那个对象被复制成子镜像的私有对象，同时更新 object map。
8. **v22 的 RBD 走 neorados**，不是 legacy librados。
   `neorados::RADOS::execute_` 调的是 `osdc::Objecter::mutate`——
   和第 10 章接上了。

## 13.12 v22 对照表

| 老文章里通常这么写 | v22 实际是 |
| --- | --- |
| `ImageCtx::write()` / `ImageCtx::aio_write()` | `api::Io<ImageCtx>::write()` / `aio_write()`（`src/librbd/api/Io.cc:write`/`src/librbd/api/Io.cc:aio_write`） |
| `class RBDObject` | **不存在**。对象级请求是 `io::ObjectRequest` 一族（`src/librbd/io/ObjectRequest.h:ObjectRequest`） |
| `class AioRequest` | **不存在**。拆成 `io::AioCompletion`（回调）+ `io::ImageDispatchSpec`（请求描述） |
| `class BufferedWrite` | **不存在**。v22 的写没有客户端侧缓冲，直接进 RADOS |
| `librbd::ObjectWriteOperation` | `neorados::WriteOp`（`src/librbd/io/ObjectRequest.cc:write_object`） |
| `ImageCtx` 里全是实现 | `ImageCtx` 只剩 378 行头的句柄；实现搬到 `api/`、`io/`、`operation/` |
| RBD 走 `librados::Objecter` | 走 `neorados::RADOS::execute_` → `osdc::Objecter::mutate`（`src/neorados/RADOS.cc:execute_`） |
| 对象名 `rbd_data.<id>.<object_no>` | 一样，但十六进制补齐到 16 位（老镜像是 12 位，`src/librbd/ImageCtx.cc:ImageCtx`） |
| `rbd_commit` | `rbd_commit` 是 `rbd_flush` 的别名 |
| object map 在 metadata pool | 在 **data pool**（`src/librbd/ImageCtx.h:object_map` 的 `object_map` 与 `src/librbd/ImageCtx.h:data_ctx` 的 `data_ctx` 同池） |
| 写缓冲由 `BufferedWrite` 管 | 写直接发 RADOS；顺序由 `io/QueueImageDispatch.cc` 保证 |

## 13.13 相关阅读与源码入口

| 想搞清楚 | 去读 |
| --- | --- |
| 公开 API 的形状 | `src/librbd/api/Io.h`、`src/librbd/api/Image.h` |
| 写路径的骨架 | `src/librbd/api/Io.cc:aio_write` → `src/librbd/io/ImageDispatchSpec.h:create_write` |
| 写阻塞 | `src/librbd/io/WriteBlockImageDispatch.cc:block_writes` |
| 对象切分与命名 | `src/librbd/Utils.h:data_object_name`、`src/librbd/ImageCtx.cc:get_object_size` |
| object map | `src/librbd/ObjectMap.h`、`src/librbd/ObjectMap.cc` |
| copyup | `src/librbd/io/CopyupRequest.cc` |
| neorados 的入口 | `src/neorados/RADOS.cc:execute_` |
| RBD 的元数据在 RADOS 里长什么样 | `src/cls/rbd/cls_rbd.cc`（`image_meta_t`） |
| 客户端 API 之后 | 第 10 章《librados 客户端库那一侧》 |

下一章讲 RBD 的另一半：**特性（features）、快照、journal 与镜像**——
也就是 `operation/` 那一层在做什么，以及为什么 v22 把 journal 的地位
整个改写了。
