---
description: "v22 的 RBD 元数据层怎么工作？本章讲特性位（features）的四组语义与开启链路、快照创建的七步与 object map 快照、journal 的十态状态机与 replay、镜像的 promote/demote，附 v22 对照表。"
---

# RBD 的元数据层：特性位、快照、journal 与镜像

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：上一章讲数据怎么从块变成 RADOS op，这一章讲元数据——特性位（features）的十二个位与四组语义（INCOMPATIBLE / RW_INCOMPATIBLE / MUTABLE / DISABLE_ONLY）、开启一个特性的完整链路（先 block_writes 再改 header）、快照创建的七步与 RADOS 侧 `cls_rbd::snapshot_add`、object map 的快照、journal 的十态状态机与二十种事件、replay 怎么重放、镜像的 promote/demote 与 journal tag 的关系；另讲 v22 里 `Features.h` 只剩 16 行这件怪事，附 v22 对照表。 | 2026-12-02 |

> 上一章讲的是**数据**怎么从一次块写变成一条 RADOS op。
> 这一章讲**元数据**——那些不写数据、只描述「这个镜像长什么样」的东西。
>
> 四个主角：
>
> | 主角 | 回答什么问题 |
> | --- | --- |
> | **特性位**（features） | 这个镜像能做哪些事？哪些事一旦开启就回不去了？ |
> | **快照**（snapshot） | 某个时刻的镜像长什么样？怎么回到那一刻？ |
> | **journal** | 「我做过什么」记在哪？换个人接手怎么重放？ |
> | **镜像**（mirroring） | 怎么把镜像复制到另一个集群？主备怎么切换？ |
>
> 读完你应该能回答：
> 1. RBD 有几个特性位？每个位管什么？默认开哪几个？
> 2. 「可以动态开关」和「不可逆」的区别由哪几个宏划定？
> 3. 开一个特性（比如 journaling）会依次做哪几步？**为什么要先 block_writes**？
> 4. 创建快照要写几个地方？**为什么快照要先阻塞写**？
> 5. 快照在 RADOS 层到底存了什么？为什么它不占数据空间？
> 6. journal 记的是什么？二十种事件分别管什么？
> 7. journal 的十态状态机是怎么走的？`REPLAYING` 到底在干什么？
> 8. 镜像的 promote / demote 是干什么的？**为什么 demote 必须有 journal**？

本文所有行号基于 `/work/cwork/ceph`（`v22.0.0` 标签，commit `90b50e9b879`，2026-10-28）。

## 14.1 先看全景

### 14.1.1 一句话定义

**RBD 的元数据就是「关于这个镜像的一切描述」，它几乎全部存在一个 RADOS
对象里——header 对象，外加它的一个 omap。**

header 对象的键是 `rbd_id.<image_id>`（v22 的 image_id 是 16 位十六进制补齐，
见 `src/librbd/ImageCtx.cc:ImageCtx`）。header 里装的是 `cls_rbd::image_meta_t`：

```cpp
struct image_meta_t {
  ...
  uint64_t features=0;
  ...
};
```

（`src/cls/rbd/cls_rbd_types.h:encode`）

除了 `features`，这个结构体还装镜像大小、`order`（对象大小是 2 的幂）、
父镜像信息、快照列表、时间戳等等。**上一章说的「打开镜像时把 order 读出来」，
读的就是这个对象。**

header 对象旁边挂着一个 omap，里面是两类键值：

| omap 键 | 装什么 |
| --- | --- |
| `snapshot_<16 位十六进制 snap_id>` | 每个快照的详细记录（大小、时间戳、是否 protected） |
| `rbd_children` | 子镜像列表 |

快照键的前缀常量在 `src/cls/rbd/cls_rbd.cc:RBD_SNAP_KEY_PREFIX`，生成函数在
`src/cls/rbd/cls_rbd.cc:key_from_snap_id`：

```cpp
static void key_from_snap_id(snapid_t snap_id, string *out)
{
  ostringstream oss;
  oss << RBD_SNAP_KEY_PREFIX
      << std::setw(16) << std::setfill('0') << std::hex << snap_id;
  *out = oss.str();
}
```

注意 `setw(16)`：**快照 id 在 key 里是补齐到 16 位的十六进制**，
所以 `rbd omap ls` 出来的 key 长度一致，可以直接按字典序排。

### 14.1.2 四个主角都在改同一份 header

这是本章最重要的一张表。**四个主角看起来是四件事，实际上是同一份元数据的
四个侧面**：

| 主角 | 改 header 的哪个字段 | 还改别的地方吗 |
| --- | --- | --- |
| 特性位 | `features` | 开 journaling 会**多出一个对象**；开 object map 会**多写一个对象** |
| 快照 | `snaps` 列表 | omap 里加一条 `snapshot_xxx`；object map 也要记一笔 |
| journal | 不改 header | **独立对象** `rbd_journal.<image_id>`，默认在数据池 |
| 镜像 | 不改 header | omap 里的镜像状态；**要求开 journaling** |

这张表解释了本章后面所有的「为什么这里要阻塞写」：**凡是会改变「一个对象
属于哪个快照」这件事的操作，都必须先把写停下来**，否则就有一个对象
在「快照前」和「快照后」之间说不清属于哪边。

### 14.1.3 v22 的一件怪事：`Features.h` 只剩 16 行

老文章里 `src/librbd/Features.h` 是特性处理的大本营。v22 里它被掏空了：

```cpp
namespace librbd {

  std::string rbd_features_to_string(uint64_t features,
				     std::ostream *err);
  uint64_t rbd_features_from_string(const std::string& value,
				    std::ostream *err);

} // librbd
```

（`src/librbd/Features.h:rbd_features_to_string`，整个文件 16 行）

真正干活的是 `src/librbd/Features.cc`，它只做一件事：**名字 ↔ 位的双向转换**。

为什么单独拆出来？因为 v22 的 librbd 把「特性」这件事拆成了两块：

- **转换**（Features.cc）：纯函数，跟 ImageCtx 无关，可以单独测；
- **操作**（`operation/EnableFeaturesRequest.cc`）：真正改镜像的请求。

老文章把这两块混在一起讲，所以你找不到「开特性」到底走哪条路。

## 14.2 特性位

### 14.2.1 十二个位

定义在 `src/include/rbd/features.h:RBD_FEATURE_LAYERING`：

```c
#define RBD_FEATURE_LAYERING            (1ULL<<0)
#define RBD_FEATURE_STRIPINGV2          (1ULL<<1)
#define RBD_FEATURE_EXCLUSIVE_LOCK      (1ULL<<2)
#define RBD_FEATURE_OBJECT_MAP          (1ULL<<3)
#define RBD_FEATURE_FAST_DIFF           (1ULL<<4)
#define RBD_FEATURE_DEEP_FLATTEN        (1ULL<<5)
#define RBD_FEATURE_JOURNALING          (1ULL<<6)
#define RBD_FEATURE_DATA_POOL           (1ULL<<7)
#define RBD_FEATURE_OPERATIONS          (1ULL<<8)
#define RBD_FEATURE_MIGRATING           (1ULL<<9)
#define RBD_FEATURE_NON_PRIMARY         (1ULL<<10)
#define RBD_FEATURE_DIRTY_CACHE         (1ULL<<11)
```

每个位管一件事：

| 位 | 名字 | 管什么 | 默认开 |
| --- | --- | --- | --- |
| 0 | `layering` | 父子镜像的分层（子镜像只存差量） | ✅ |
| 1 | `striping` | 一个逻辑对象拆成多个条带对象 | ❌ |
| 2 | `exclusive-lock` | 客户端独占锁，防止两个写者打架 | ✅ |
| 3 | `object-map` | 记录「哪些对象有数据」，用于 diff / copyup / 稀疏支持 | ✅ |
| 4 | `fast-diff` | 基于 object map 的增量比较 | ✅ |
| 5 | `deep-flatten` | 把子镜像的差量拍平进父镜像 | ✅ |
| 6 | `journaling` | 记录操作日志，支持重放与镜像 | ❌ |
| 7 | `data-pool` | 数据和元数据分池存放 | ❌ |
| 8 | `operations` | 记录「操作历史」，用于崩溃后恢复 | ❌ |
| 9 | `migrating` | 迁移中的中间状态 | ❌ |
| 10 | `non-primary` | 非主副本镜像（镜像场景） | ❌ |
| 11 | `dirty-cache` | 客户端脏缓存标记 | ❌ |

默认集是五个（`src/include/rbd/features.h:RBD_FEATURES_DEFAULT`）：

```c
#define RBD_FEATURES_DEFAULT             (RBD_FEATURE_LAYERING | \
                                         RBD_FEATURE_EXCLUSIVE_LOCK | \
                                         RBD_FEATURE_OBJECT_MAP | \
                                         RBD_FEATURE_FAST_DIFF | \
                                         RBD_FEATURE_DEEP_FLATTEN)
```

**默认集里没有 journaling、没有 operations。** 也就是说默认镜像**不能**
做 RBD 镜像，也**不能**在客户端崩溃后自动恢复未落盘的操作。

### 14.2.2 名字 ↔ 位的映射

转换表在 `src/librbd/Features.cc:RBD_FEATURE_MAP`，是一张 `std::map<std::string, uint64_t>`：

```cpp
static const std::map<std::string, uint64_t> RBD_FEATURE_MAP = {
  {RBD_FEATURE_NAME_LAYERING, RBD_FEATURE_LAYERING},
  ...
};
```

表后面还跟了一条**编译期守卫**（`src/librbd/Features.cc:RBD_FEATURES_ALL`）：

```cpp
static_assert((RBD_FEATURE_DIRTY_CACHE << 1) > RBD_FEATURES_ALL,
	      "new RBD feature added");
```

意思是：**如果你新增了一个位，必须同时把它加进 `RBD_FEATURES_ALL`**，
否则编译就过不去。这条守卫挡住的是「加了位但忘了加进全集」这种
最典型的兼容性事故。

`rbd_features_from_string`（`src/librbd/Features.cc:rbd_features_from_string`）支持两种输入：

- **数字**：直接当位掩码解析，但会把 `RBD_FEATURES_ALL` 之外的位丢掉
  （`src/librbd/Features.cc:rbd_features_from_string`），还会把 `RBD_FEATURES_INTERNAL | RBD_FEATURES_MUTABLE_INTERNAL`
  这两个内部位**强制清零**——用户不能手工指定它们；
- **名字列表**：逗号分隔，逐个查表（`src/librbd/Features.cc:RBD_FEATURE_MAP`）。

还有一个容易被忽略的分支（`src/librbd/Features.cc:rbd_features_from_string`）：

```cpp
  // empty string means default features
  if (!value.size()) {
    return RBD_FEATURES_DEFAULT;
  }
```

**传空串 = 用默认集。** 所以 `rbd create --image-format 2`（不给
`--image-features`）拿到的是默认五件套，而不是 0。

### 14.2.3 四组宏：哪些能改，哪些不能

这是特性位最核心的语义。`src/include/rbd/features.h` 里有四组：

**① 不兼容组**（`src/include/rbd/features.h:RBD_FEATURES_INCOMPATIBLE`）：

```c
#define RBD_FEATURES_INCOMPATIBLE       (RBD_FEATURE_LAYERING       | \
                                         RBD_FEATURE_STRIPINGV2     | \
                                         RBD_FEATURE_DATA_POOL      | \
                                         RBD_FEATURE_DIRTY_CACHE)
```

这一组的意思是：**看不懂这个位的客户端，完全不能访问这个镜像**（读也不行）。

**② 读写不兼容组**（`src/include/rbd/features.h:RBD_FEATURES_RW_INCOMPATIBLE`）：在①的基础上再加
`EXCLUSIVE_LOCK`、`OBJECT_MAP`、`FAST_DIFF`、`DEEP_FLATTEN`、`JOURNALING`、
`OPERATIONS`、`MIGRATING`、`NON_PRIMARY`。

意思是：**老客户端能读，但不能写**。比如老客户端看不懂 object map，
但它写的对象位置仍然算得对，所以读没问题；写就不行了（写完它的 object map
对不上）。

**③ 可变组**（`src/include/rbd/features.h:RBD_FEATURES_MUTABLE`）：

```c
#define RBD_FEATURES_MUTABLE            (RBD_FEATURE_EXCLUSIVE_LOCK | \
                                         RBD_FEATURE_OBJECT_MAP     | \
                                         RBD_FEATURE_FAST_DIFF      | \
                                         RBD_FEATURE_JOURNALING     | \
                                         RBD_FEATURE_NON_PRIMARY    | \
                                         RBD_FEATURE_DIRTY_CACHE)
```

**这一组才是可以 `rbd feature enable` 的。** 注意 `LAYERING`、
`STRIPINGV2`、`DATA_POOL` **不在**里面——**层级和条带是镜像创建时定死的，
终身不可改**。

**④ 只可关组**（`src/include/rbd/features.h:RBD_FEATURES_DISABLE_ONLY`）：

```c
#define RBD_FEATURES_DISABLE_ONLY       (RBD_FEATURE_DEEP_FLATTEN)
```

`deep-flatten` 只能关不能开——它的作用是「把子镜像拍平」，一旦拍平就
没有「再分层」的必要了。

> **一句话总结**：特性位分两种——**创建时定死的**（层级、条带、分池）
> 和 **运行期可调的**（object map、journaling、exclusive lock）。
> 可调的这批还分「开了就影响别人读」和「开了只影响自己写」两档。

### 14.2.4 开启一个特性的完整链路

以 `rbd feature enable image journaling` 为例，走的是
`src/librbd/operation/EnableFeaturesRequest.cc`。这条链子有 **11 步**：

| 步 | 函数 | 位置 | 干什么 |
| --- | --- | --- | --- |
| 1 | `send_op` | `src/librbd/operation/EnableFeaturesRequest.cc:send_op` | 入口，记事件 |
| 2 | `send_prepare_lock` | `src/librbd/operation/EnableFeaturesRequest.cc:send_prepare_lock` | 拿 image 的独占锁 |
| 3 | `send_block_writes` | `src/librbd/operation/EnableFeaturesRequest.cc:send_block_writes` | **阻塞写** |
| 4 | `send_get_mirror_mode` | `src/librbd/operation/EnableFeaturesRequest.cc:send_get_mirror_mode` | 问镜像当前是不是非主副本 |
| 5 | `send_create_journal` | `src/librbd/operation/EnableFeaturesRequest.cc:send_create_journal` | **建 journal 对象** |
| 6 | `send_update_flags` | `src/librbd/operation/EnableFeaturesRequest.cc:send_update_flags` | 更新内存里的 flag |
| 7 | `send_set_features` | `src/librbd/operation/EnableFeaturesRequest.cc:send_set_features` | **写 header 的 features 字段** |
| 8 | `send_create_object_map` | `src/librbd/operation/EnableFeaturesRequest.cc:send_create_object_map` | 建 object map（如果开了这个位） |
| 9 | `send_enable_mirror_image` | `src/librbd/operation/EnableFeaturesRequest.cc:send_enable_mirror_image` | 往镜像状态里加一条 |
| 10 | `send_notify_update` | `src/librbd/operation/EnableFeaturesRequest.cc:send_notify_update` | 通知 watcher |

第 7 步是真正落盘的地方（`src/librbd/operation/EnableFeaturesRequest.cc:send_set_features`）：

```cpp
void EnableFeaturesRequest<I>::send_set_features() {
  ...
  librados::ObjectWriteOperation op;
  librbd::cls_client::set_features(&op, m_new_features, m_features_mask);

  using klass = EnableFeaturesRequest<I>;
  librados::AioCompletion *comp =
    create_rados_callback<klass, &klass::handle_set_features>(this);
  int r = image_ctx.md_ctx.aio_operate(image_ctx.header_oid, comp, &op);
```

注意是 `image_ctx.md_ctx`——**写的是元数据池里的 header 对象**，
而且用的是 `aio_operate`，不是同步的 `operate`。

第 5 步建 journal 的入口在 `src/librbd/Journal.cc:create`：

```cpp
int Journal<I>::create(librados::IoCtx &io_ctx, const std::string& image_id,
                       const std::string& object_pool) {
```

`object_pool` 为空时，journal 对象落在**数据池**里。判定逻辑在
`src/librbd/journal/CreateRequest.cc:get_pool_id`：

```cpp
template<typename I>
void CreateRequest<I>::get_pool_id() {
  if (m_object_pool.empty()) {
    create_journal();
    return;
  }
  librados::Rados rados(m_ioctx);
  IoCtx data_ioctx;
  int r = rados.ioctx_create(m_object_pool.c_str(), data_ioctx);
```

### 14.2.5 为什么要先 block_writes

第 3 步的 `block_writes` 不是形式主义。**特性位的变更会改变「一次写要写
哪些对象」，所以必须先让在途的写全部落地，再改元数据。**

具体到 journaling：开了 journaling 之后，写路径会多记一条 journal entry。
如果一边有写按「不开 journal」的规则在跑、一边把 flag 改成「开 journal」，
就会出现**有些写有 journal 记录、有些没有**——重放时数据就不一致了。

同样的道理适用于 object map：开了 object map 之后每次写都要更新 map，
半途切换会丢 map 的增量。

写阻塞的实现和上一章讲的 `WriteBlockImageDispatch` 是同一套机制
（`src/librbd/io/ImageDispatcher.cc`），这里不再重复。

### 14.2.6 特性位的实际配置入口

命令行上对应的是：

```bash
# 建镜像时指定
rbd create --image-features layering,exclusive-lock,object-map,fast-diff,deep-flatten \
  --size 1G pool/image

# 运行期开关（只有 MUTABLE 里的才行）
rbd feature enable pool/image journaling
rbd feature disable pool/image deep-flatten

# 查
rbd info pool/image | grep features
```

`rbd feature enable` 走到 `rbd_features_from_string`（`src/librbd/Features.cc:rbd_features_from_string`）
解析出目标位掩码，再走 `EnableFeaturesRequest` 落盘。

## 14.3 快照

### 14.3.1 快照到底存了什么

先说结论：**RBD 快照是「纯元数据」的，不拷数据。**

它存的是：
1. header 的 `snaps` 列表里加一条（snap_id、size、时间戳）；
2. omap 里加一条 `snapshot_<16 位 hex>`，装详细信息；
3. object map（如果开了）里加一条快照记录。

数据本身**一个字节都没动**。真正决定「某个对象属于哪个快照」的，是**对象
名字里的 snap 字段**——这和 RADOS 自己的快照语义一样（见第 08 章）。

所以快照的边际成本是 O(1)：创建一个 1 TB 镜像的快照，秒级完成，不占额外空间。

### 14.3.2 创建快照的七步

实现在 `src/librbd/operation/SnapshotCreateRequest.cc`：

| 步 | 函数 | 位置 | 干什么 |
| --- | --- | --- | --- |
| 1 | `send_op` | `src/librbd/operation/SnapshotCreateRequest.cc:send_op` | 入口 |
| 2 | `send_suspend_requests` | `src/librbd/operation/SnapshotCreateRequest.cc:send_suspend_requests` | 挂起正在进行的请求 |
| 3 | `send_suspend_aio` | `src/librbd/operation/SnapshotCreateRequest.cc:send_suspend_aio` | **阻塞写**（`block_writes`） |
| 4 | `send_allocate_snap_id` | `src/librbd/operation/SnapshotCreateRequest.cc:send_allocate_snap_id` | 分配 snap_id |
| 5 | `send_create_snap` | `src/librbd/operation/SnapshotCreateRequest.cc:send_create_snap` | **写 header**：`cls_client::snapshot_add` |
| 6 | （同 5 的回调里） | `src/librbd/operation/SnapshotCreateRequest.cc:send_create_object_map` | **写 object map**：`object_map->snapshot_add` |
| 7 | （结束时） | `src/librbd/operation/SnapshotCreateRequest.cc:send_notify_unquiesce` | **解除写阻塞**（`unblock_writes`） |

第 5 步是真正落盘的地方（`src/librbd/operation/SnapshotCreateRequest.cc:send_create_snap`）：

```cpp
template <typename I>
void SnapshotCreateRequest<I>::send_create_snap() {
  ...
  // save current size / parent info for creating snapshot record in ImageCtx
  m_size = image_ctx.size;
  m_parent_info = image_ctx.parent_md;

  librados::ObjectWriteOperation op;
  if (image_ctx.old_format) {
    cls_client::old_snapshot_add(&op, m_snap_id, m_snap_name);
  } else {
    cls_client::snapshot_add(&op, m_snap_id, m_snap_name, m_snap_namespace);
  }
```

**注意 `image_ctx.md_ctx.aio_operate(image_ctx.header_oid, ...)`**——
快照记录写在 header 对象里，也就是**元数据池**。

### 14.3.3 RADOS 侧：`cls_rbd::snapshot_add` 做了什么

`cls_rbd` 是 RBD 的对象类（object class）。它的 `snapshot_add` 做的事是：

1. 把快照信息写进 header 的 `snaps` 列表；
2. 在 omap 里写一条 `snapshot_<hex>`。

快照 id 的 key 生成就是前面那个 `key_from_snap_id`（`src/cls/rbd/cls_rbd.cc:key_from_snap_id`）。

**这一步是 RADOS 侧的写**，也就是说创建快照会真的产生一条 RADOS op，
落到元数据池的 header 对象上。

### 14.3.4 object map 的快照

如果开了 `object-map` 特性，第 6 步还要给 object map 也记一笔快照。
入口在 `src/librbd/ObjectMap.cc:snapshot_add`：

```cpp
void ObjectMap<I>::snapshot_add(uint64_t snap_id, Context *on_finish) {
  ceph_assert(ceph_mutex_is_locked(m_image_ctx.image_lock));
  ceph_assert((m_image_ctx.features & RBD_FEATURE_OBJECT_MAP) != 0);
  ceph_assert(snap_id != CEPH_NOSNAP);
  ...
  object_map::SnapshotCreateRequest *req =
    new object_map::SnapshotCreateRequest(m_image_ctx, &m_lock, &m_object_map,
                                          snap_id, ctx);
  req->send();
}
```

删快照走 `ObjectMap<I>::snapshot_remove`（`src/librbd/ObjectMap.cc:snapshot_remove`），
声明在 `src/librbd/ObjectMap.h:ObjectMap`。

object map 为什么要单独记快照？因为 object map 记录的是「**这个对象在第几
号快照之前有数据**」。没有这个信息，父子镜像的 copyup 就不知道该把哪个
版本的数据拷上来。

### 14.3.5 快照为什么要阻塞写

回到本章开头那张表的逻辑。**快照是一个「时间分界线」**：分界线之前写入的
对象属于分界线之前，之后的属于之后。

如果写和快照并发，有可能出现：

```
T0: 写 W 开始，目标对象 O
T1: 快照创建完成，snap_id = 100
T2: W 完成，O 的内容是「T1 之后」的数据
```

这时 O 到底算「快照前」还是「快照后」？说不清。

所以快照必须先 `block_writes`（第 3 步 `send_suspend_aio`，
`src/librbd/operation/SnapshotCreateRequest.cc:send_suspend_aio`，`block_writes` 就在它里面调）：

```cpp
template <typename I>
void SnapshotCreateRequest<I>::send_suspend_aio() {
  ...
  image_ctx.io_image_dispatcher->block_writes(create_context_callback<
    ...
```

等所有在途的写落地、新的写被挡住，才去分配 snap_id、写 header。

**这也是 RBD 快照比 RADOS 快照更「重」的原因**：RADOS 快照不需要阻塞
（它的映射是懒的），RBD 快照需要。

### 14.3.6 回滚快照

回滚走 `src/librbd/operation/SnapshotRollbackRequest.cc`。它的做法**不是
「把数据拷回去」**，而是：

1. 把当前状态（作为父镜像）保留下来；
2. 把对象映射指回快照那一刻的状态。

所以回滚会**产生一个子镜像**，并且会触发 copyup——回滚后写入的块，
数据要重新写一遍。

「改特性」和「回滚快照」是 RBD 里仅有的两个**会阻塞写**的元数据操作
（见上一章 13.4 节的结论）。

### 14.3.7 打开镜像时的快照处理

打开一个带快照的镜像时，客户端要重建「当前处于哪个快照」的上下文。
这条路径在 `src/librbd/image/SetSnapRequest.cc`：

| 步 | 函数 | 位置 |
| --- | --- | --- |
| 1 | `send_init_exclusive_lock` | `src/librbd/image/SetSnapRequest.cc:send_init_exclusive_lock` |
| 2 | `send_block_writes` | `src/librbd/image/SetSnapRequest.cc:send_block_writes`（`block_writes` 就在它里面） |
| 3 | `send_refresh_parent` | `src/librbd/image/SetSnapRequest.cc:send_refresh_parent` |
| 4 | `send_open_object_map` | `src/librbd/image/SetSnapRequest.cc:send_open_object_map` |
| 5 | `send_finalize_refresh_parent` | `src/librbd/image/SetSnapRequest.cc:send_finalize_refresh_parent` |

`SetSnapRequest` 的名字里的 "SetSnap" 就是「把客户端的当前快照上下文
设置成某个快照」——客户端连接时通常要 `--snap` 指定挂到哪个快照上。

## 14.4 journal

### 14.4.1 为什么需要 journal

RBD 默认**不记操作日志**。这意味着：

- 客户端崩了，没落盘的操作**就丢了**（这是正常的块设备语义）；
- 你**没法把一个镜像的操作历史重放给另一个客户端**。

journal 补的就是第二条。它把「这个镜像上发生过的操作」按顺序记进一个
独立的 RADOS 对象（`rbd_journal.<image_id>`），任何持有 journal 的客户端
都可以**重放**这段历史。

journal 有三个用途：

1. **崩溃恢复**（配合 `operations` 特性）：客户端重连后重放未确认的操作；
2. **RBD 镜像**：非主副本把主副本的操作重放过来；
3. **一致性检查**：`rbd journal replay` 之类。

### 14.4.2 十态状态机

journal 客户端本身是个状态机，定义在 `src/librbd/Journal.h:State`：

```cpp
  enum State {
    STATE_UNINITIALIZED,
    STATE_INITIALIZING,
    STATE_REPLAYING,
    STATE_FLUSHING_RESTART,
    STATE_RESTARTING_REPLAY,
    STATE_FLUSHING_REPLAY,
    STATE_READY,
    STATE_STOPPING,
    STATE_CLOSING,
    STATE_CLOSED
  };
```

头文件里还画了一张 ASCII 状态图（`src/librbd/Journal.h:Journal`），
主干是：

```
UNINITIALIZED ---> INITIALIZING ---> REPLAYING ------> FLUSHING ---> READY
```

几个关键状态的含义：

| 状态 | 含义 |
| --- | --- |
| `UNINITIALIZED` | 刚构造出来，还没建 journaler |
| `INITIALIZING` | 在建 journaler（连上 journal 对象、拿 tag） |
| `REPLAYING` | **正在重放历史**——这时还没准备好接收新写 |
| `FLUSHING` | 重放完了，在把重放产生的结果刷下去 |
| `READY` | 正常工作 |
| `STOPPING` | 开始收尾 |
| `CLOSED` | 关掉了 |

状态迁移靠 `transition_state`（`src/librbd/Journal.h:transition_state`）。

### 14.4.3 记的是什么：二十种事件

journal 记的每条事件都有一个类型号，枚举在 `src/librbd/journal/Types.h:EventType`：

```cpp
enum EventType : uint32_t {
  EVENT_TYPE_AIO_DISCARD           = 0,
  EVENT_TYPE_AIO_WRITE             = 1,
  EVENT_TYPE_AIO_FLUSH             = 2,
  EVENT_TYPE_OP_FINISH             = 3,
  EVENT_TYPE_SNAP_CREATE           = 4,
  EVENT_TYPE_SNAP_REMOVE           = 5,
  EVENT_TYPE_SNAP_RENAME           = 6,
  EVENT_TYPE_SNAP_PROTECT          = 7,
  EVENT_TYPE_SNAP_UNPROTECT        = 8,
  EVENT_TYPE_SNAP_ROLLBACK         = 9,
  EVENT_TYPE_RENAME                = 10,
  EVENT_TYPE_RESIZE                = 11,
  EVENT_TYPE_FLATTEN               = 12,
  EVENT_TYPE_DEMOTE_PROMOTE        = 13,
  EVENT_TYPE_SNAP_LIMIT            = 14,
  EVENT_TYPE_UPDATE_FEATURES       = 15,
  EVENT_TYPE_METADATA_SET          = 16,
  EVENT_TYPE_METADATA_REMOVE       = 17,
  EVENT_TYPE_AIO_WRITESAME         = 18,
  EVENT_TYPE_AIO_COMPARE_AND_WRITE = 19,
};
```

**注意第 0-3 号**：discard、write、flush、以及一个 `OP_FINISH`。

- `OP_FINISH` 记的是「这个操作完成了」——它的作用是让重放端知道
  **哪些操作可以往前推进**（没有它的确认，重放端不知道某个写是否已完成）；
- 第 4-9 号全是**快照相关**——因为快照会改变「对象属于哪个版本」，
  必须精确重放；
- 第 13 号 `DEMOTE_PROMOTE` 是镜像主备切换；
- 第 15 号 `UPDATE_FEATURES` 说明**开/关特性本身也要记**——否则重放端
  会在特性位不一致的情况下重放。

每种事件都有自己的结构体，比如 `AioDiscardEvent`（`src/librbd/journal/Types.h:AioDiscardEvent`）：

```cpp
struct AioDiscardEvent {
  static const EventType TYPE = EVENT_TYPE_AIO_DISCARD;

  uint64_t offset = 0;
  uint64_t length = 0;
  uint32_t discard_granularity_bytes = 0;
```

### 14.4.4 replay 怎么重放

重放实现在 `src/librbd/journal/Replay.cc`。主循环是
`Replay<I>::process`（`src/librbd/journal/Replay.cc:process`），它按事件类型
分派到一堆重载的 `handle_event`：

| 事件 | 处理函数 | 位置 |
| --- | --- | --- |
| discard | `handle_event(const journal::AioDiscardEvent &)` | `src/librbd/journal/Replay.cc:handle_event` |
| write | `handle_event(const journal::AioWriteEvent &)` | 同上 |
| flush | `handle_event(const journal::AioFlushEvent &)` | 同上 |
| writesame | `handle_event(const journal::AioWriteSameEvent &)` | 同上 |
| compare-and-write | `handle_event(const journal::AioCompareAndWriteEvent &)` | 同上 |
| op finish | `handle_event(const journal::OpFinishEvent &)` | 同上 |
| snap create | `handle_event(const journal::SnapCreateEvent &)` | 同上 |
| ... |  |  |
| demote/promote | `handle_event(const journal::DemotePromoteEvent &)` | `handle_event` |
| update features | `handle_event(const journal::UpdateFeaturesEvent &)` | `handle_event` |
| 未知事件 | `handle_event(const journal::UnknownEvent &)` | `handle_event` |

**最后那个 `UnknownEvent` 很重要**：如果新版本客户端往 journal 里写了
一个老版本不认识的��件类型，老版本**不能崩**，要能跳过。所以每个事件
类型都带 `TYPE` 常量，重放端按已知类型匹配，匹配不上就走 UnknownEvent。

重放的推进控制靠 `replay_op_ready`（`src/librbd/journal/Replay.cc:replay_op_ready`）：
重放端一次只放行一个操作，等它完成再放下一个——否则重放会和正常写入
乱序。

### 14.4.5 tag 与 policy：谁有权写

journal 不是「谁都能写」的。每个客户端往 journal 里写的时候要带一个
**tag**（标签），用来标识「这段操作是谁做的」。

规则由 **policy** 决定。v22 自带的策略是 `StandardPolicy`，实现在
`src/librbd/journal/StandardPolicy.cc:allocate_tag_on_lock`：

```cpp
template<typename I>
void StandardPolicy<I>::allocate_tag_on_lock(Context *on_finish) {
  ceph_assert(m_image_ctx->journal != nullptr);

  if (!m_image_ctx->journal->is_tag_owner()) {
    lderr(m_image_ctx->cct) << "local image not promoted" << dendl;
    m_image_ctx->op_work_queue->queue(on_finish, -EPERM);
    return;
  }

  m_image_ctx->journal->allocate_local_tag(on_finish);
}
```

**没被 promote 的镜像直接 `-EPERM`。** 这就是「journaling 特性是镜像的
前置条件」的代码依据。

`journal/` 目录下和 tag 相关的请求还有：

| 文件 | 干什么 |
| --- | --- |
| `CreateRequest.cc` | 建 journal 对象（决定放哪个池） |
| `OpenRequest.cc` | 打开 journal、拿 tag |
| `ResetRequest.cc` | 重置 journal（`Journal::reset`，`src/librbd/Journal.cc:reset`） |
| `RemoveRequest.cc` | 删 journal（`Journal::remove`，`src/librbd/Journal.cc:remove`） |
| `DemoteRequest.cc` / `PromoteRequest.cc` | 主备切换 |
| `ObjectDispatch.cc` | 把写操作转成 journal 事件 |
| `Policy.h` / `StandardPolicy.cc` | tag 分配策略 |

## 14.5 镜像（mirroring）

### 14.5.1 三层结构

RBD 镜像不是「一个功能」，是**三层**：

| 层 | 对象 | 说明 |
| --- | --- | --- |
| **peer** | 集群对 | 两个集群之间的一对镜像关系（`rbd mirror pool peer`） |
| **image** | 集群内的镜像 | 一个镜像指定了它要镜像到哪些 peer |
| **snapshot** | 快照级镜像 | 只镜像某些快照（`mirror/snapshot/` 子目录） |

源码上，第一层和第二层在 `src/librbd/mirror/`，第三层在
`src/librbd/mirror/snapshot/`。

`mirror/` 里的请求文件一眼能看出功能面：

```
DemoteRequest.cc      DisableRequest.cc     EnableRequest.cc
GetInfoRequest.cc     GetStatusRequest.cc   GetUuidRequest.cc
ImageRemoveRequest.cc ImageStateUpdateRequest.cc
PromoteRequest.cc
```

### 14.5.2 promote / demote

这是镜像里最核心的一对操作。

- **promote**：把本地镜像提升为**主**（primary），之后本地可以写；
- **demote**：把本地镜像降级为**非主**（non-primary），之后本地**不能写**，
  只能接收从主那边重放过来的操作。

镜像的状态是三值的（`src/librbd/mirror/Types.h:PromotionState`）：

```cpp
enum PromotionState {
  PROMOTION_STATE_UNKNOWN,
  PROMOTION_STATE_PRIMARY,
  PROMOTION_STATE_NON_PRIMARY,
  PROMOTION_STATE_ORPHAN
};
```

`ORPHAN` 是「孤儿」——**既不是主，也没有配对的主**。这通常意味着
主集群没了，或者网络断了太久，对端认为自己是孤儿而本地也联系不上对端。

**非主副本能做什么**：它靠 journal 把主副本的操作重放过来。demote 的时候
必须做两件事：

1. 把当前状态 flush 到 journal 的末尾（否则会丢操作）；
2. 记一条 `EVENT_TYPE_DEMOTE_PROMOTE` 事件。

对应的请求在 `src/librbd/mirror/PromoteRequest.cc`，链路是
`handle_get_info` → `handle_promote`（`src/librbd/mirror/PromoteRequest.cc:handle_promote`）；降级在
`src/librbd/mirror/DemoteRequest.cc`。

### 14.5.3 `GetInfo` 查什么

`GetInfoRequest`（`src/librbd/mirror/GetInfoRequest.cc`）是镜像信息查询，
它按顺序问四样东西：

| 步 | 函数 | 位置 | 问什么 |
| --- | --- | --- | --- |
| 1 | `handle_get_mirror_image` | `src/librbd/mirror/GetInfoRequest.cc:handle_get_mirror_image` | 这个镜像的镜像配置是什么 |
| 2 | `handle_get_journal_tag_owner` | `src/librbd/mirror/GetInfoRequest.cc:handle_get_journal_tag_owner` | **journal 的 tag 归谁**（谁是主） |
| 3 | `handle_get_snapcontext` | `src/librbd/mirror/GetInfoRequest.cc:handle_get_snapcontext` | 当前快照上下文 |
| 4 | `handle_get_snapshots` | `src/librbd/mirror/GetInfoRequest.cc:handle_get_snapshots` | 有哪些快照 |

第 2 步是重点：**tag owner 就是主副本**。所以判断「谁是主」不需要额外的
心跳，journal 里记着。

`ImageStateUpdateRequest`（`src/librbd/mirror/ImageStateUpdateRequest.cc`）
负责把镜像状态的变化写回元数据。

### 14.5.4 快照级镜像

`src/librbd/mirror/snapshot/` 里是快照级镜像：

```
CreatePrimaryRequest.cc    CreateNonPrimaryRequest.cc
DemoteRequest.cc           PromoteRequest.cc
GetImageStateRequest.cc    RemoveImageStateRequest.cc
SetImageStateRequest.cc    UnlinkPeerRequest.cc
WriteImageStateRequest.cc  ImageMeta.cc
```

快照级镜像解决的是「我只想要某些快照的副本，不想整个镜像同步」的需求。
主副本在创建快照时会把这个快照登记到 peer 侧，非主副本再针对性地拉取。

## 14.6 动手

### 14.6.1 建一个最小环境

```bash
# 造一个单 OSD 的集群（已有集群跳过）
cephadm bootstrap --single-host-defaults --mon-ip <本机 IP>

# 建池
ceph osd pool create rbd 32 32
ceph osd pool application enable rbd rbd
```

### 14.6.2 看清 header 里有什么

```bash
rbd create --size 1G --image-features layering,exclusive-lock,object-map,fast-diff,deep-flatten \
  rbd/img1

# header 的原始内容
rbd -p rbd dump rbd.img1 | head -40
```

`dump` 出来是 `image_meta_t` 的编码。看 `features` 字段：
默认应该是 `layering,exclusive-lock,object-map,fast-diff,deep-flatten`。

### 14.6.3 特性位的四种分类

```bash
# 可变组：能开
rbd feature enable rbd/img1 journaling

# 层级是创建时定死的，开不了
rbd feature enable rbd/img1 layering
# → Error: feature 'layering' cannot be enabled

# 不兼容组：老客户端连读都读不了
rbd feature enable rbd/img1 data-pool

# 查当前
rbd info rbd/img1 | grep -i feature
```

### 14.6.4 开 journaling 前后看对象变化

```bash
# 开之前
rbd -p rbd ls | sort

rbd feature enable rbd/img1 journaling

# 开之后：多了一个 rbd_journal.img1 对象
rbd -p rbd ls | sort

# journal 对象在哪个池？
ceph osd df rbd
```

**journal 对象默认落在数据池**——上面 `get_pool_id` 里 `m_object_pool.empty()`
那个分支就是干这个的。

### 14.6.5 快照：看它不占空间

```bash
rbd snap create rbd/img1@snap1

# 快照在 header 和 omap 里
rbd -p rbd omap ls rbd.img1
# snapshot_0000000000000001

rbd -p rbd du rbd/img1
# 1 GiB   （快照没让占用变成 2 GiB）

# 数据对象的名字里带 snap 字段
rbd -p rbd ls | head
```

### 14.6.6 用 GDB 跟一次快照创建

```bash
gdb --args rbd -p rbd snap create rbd/img1@snap2
(gdb) set pagination off
(gdb) b librbd::operation::SnapshotCreateRequest<librbd::ImageCtx>::send_create_snap
(gdb) run
(gdb) bt
```

栈上你会看到 `send_op` → `send_suspend_requests` → `send_suspend_aio` →
`send_allocate_snap_id` → `send_create_snap` 这条链，和第 14.3.2 节的
七步表一一对应。

### 14.6.7 看 journal 里的事件

```bash
# journal 是一个普通的 RADOS 对象，用 rados 导出
rados -p rbd get rbd_journal.img1 /tmp/journal.bin
ls -l /tmp/journal.bin
```

二进制不好读，但大小能说明问题：**journal 的体积约等于操作日志的体积**，
写得多就长得快。

## 14.7 小结

本章的四件事，按「改不改 header」分成两类：

**改 header 的：**

- **特性位**是 12 个 bit 的集合，按兼容性分四组：
  `INCOMPATIBLE`（老客户端连读都不行）、`RW_INCOMPATIBLE`（能读不能写）、
  `MUTABLE`（可动态开关）、`DISABLE_ONLY`（只能关）。
  层级、条带、分池是**创建时定死**的，不在 `MUTABLE` 里。
- **快照**是纯元数据的：header 的 `snaps` 列表 + omap 的 `snapshot_<hex>` 键
  （前缀常量 `src/cls/rbd/cls_rbd.cc:RBD_SNAP_KEY_PREFIX`）+ object map 的快照记录。
  数据一个字节都不拷，所以边际成本 O(1)。

**不改 header 的：**

- **journal** 是独立的 RADOS 对象 `rbd_journal.<image_id>`，默认在数据池。
  客户端有十态状态机（`src/librbd/Journal.h:State`），核心是
  `REPLAYING` → `FLUSHING` → `READY`。记 20 种事件
  （`src/librbd/journal/Types.h:EventType`），其中 `OP_FINISH` 用来推进重放，
  `UPDATE_FEATURES` 用来保证重放端特性位一致，未知类型走 `UnknownEvent`
  跳过而不是崩。
- **镜像**是三层：peer / image / snapshot。`promote` / `demote` 靠
  journal tag 判定谁是主（`src/librbd/mirror/Types.h:PromotionState`）。
  **没被 promote 的镜像写不了**——`StandardPolicy::allocate_tag_on_lock`
  直接返回 `-EPERM`（`src/librbd/journal/StandardPolicy.cc:allocate_tag_on_lock`）。

**贯穿全章的一条线索**：凡是要改变「一个对象属于哪个快照」或「一次写要写
哪些对象」的操作，都必须先 `block_writes`。开特性、创建快照、回滚快照，
三者都要阻塞写，原因都是同一个。

下一章（[15 MGR 管理面：模块、balancer 与观测](15-MGR管理面.md)）
从 RBD 往上走一层：Ceph 的**管理面**长什么样。
MGR 是集群的「大脑」——它跑 Python 模块，做 balancer、dashboard、告警、
编排这些事。

## 14.8 v22 对照表

| 老文章里通常这么写 | v22（本树）实际是 |
| --- | --- |
| `librbd/Features.h` 是特性处理的核心 | **只剩 16 行**，只有两个字符串转换函数声明（`src/librbd/Features.h:rbd_features_to_string`） |
| 特性位在 `ImageCtx` 里处理 | 走 `operation/EnableFeaturesRequest.cc` 那条 11 步链路 |
| `rbd feature enable` 直接改 header | 先 `block_writes`（`EnableFeaturesRequest.cc:send_block_writes`），再改（`EnableFeaturesRequest.cc:send_set_features`） |
| 特性位只有「开/关」两态 | **四组**：INCOMPATIBLE / RW_INCOMPATIBLE / MUTABLE / DISABLE_ONLY |
| 可以随时给镜像加 `layering` | **不行**。层级、条带、`data-pool` 不在 `RBD_FEATURES_MUTABLE` 里 |
| `--image-features` 不给就是 0 | **给空串等于默认集**（`Features.cc:rbd_features_from_string`），默认五件套 |
| 特性名可以随便写，错了忽略 | 名字解析走 `RBD_FEATURE_MAP`（`Features.cc:RBD_FEATURE_MAP`），未知名会告警（`rbd_features_from_string`） |
| 加了特性位忘了加进全集，没人管 | 有 `static_assert` 守着（`Features.cc:RBD_FEATURES_ALL`） |
| 快照要拷贝数据 | **不拷**。只改 header 的 snaps + omap 一条键 |
| 快照键是 `snap_<id>` | 是 `snapshot_<16 位十六进制>`，前缀见 `src/cls/rbd/cls_rbd.cc:RBD_SNAP_KEY_PREFIX` |
| 快照不需要阻塞写 | **要**。`send_suspend_aio` 先 `block_writes`（`src/librbd/operation/SnapshotCreateRequest.cc:send_suspend_aio`） |
| 快照是同步操作 | 走 `aio_operate`，异步（`aio_operate` 调用在 `src/librbd/operation/SnapshotCreateRequest.cc:send_create_snap`） |
| 旧格式镜像用 `old_snapshot_add` | 还在，但是 if/else 的另一支（同上） |
| object map 的快照是自动的 | 要显式调 `ObjectMap::snapshot_add`（`ObjectMap.cc`） |
| journal 是 RADOS 事务日志 | **是独立对象** `rbd_journal.<image_id>`，默认在数据池 |
| journal 记的是数据块 | 记的是**操作事件**，20 种类型（`journal/Types.h`） |
| journal 可以随便重放 | 要按 tag 校验主备；非主镜像重放要 `-EPERM`（`StandardPolicy.cc`） |
| 重放遇到不认识的事件会崩 | 走 `UnknownEvent` 跳过（`journal/Replay.cc`） |
| RBD 镜像是「主备」两态 | 三态 + 孤儿：PRIMARY / NON_PRIMARY / ORPHAN（`mirror/Types.h`） |
| 判断谁是主靠心跳 | 靠 **journal 的 tag owner**（`mirror/GetInfoRequest.cc`） |
| RBD 镜像需要单独的服务 | 是 `rbd-mirror` 进程，但**客户端侧的镜像状态逻辑在 librbd 里**（`src/librbd/mirror/`） |
| 快照级镜像是新功能 | `src/librbd/mirror/snapshot/` 一整个子目录 |

## 14.9 相关阅读与源码入口

**特性位**

- `src/include/rbd/features.h` — 12 个位、4 组兼容性宏（全文 90 行，必读）
- `src/librbd/Features.cc` — 名字 ↔ 位映射、`static_assert` 守卫
- `src/librbd/Features.h` — v22 里只剩 16 行
- `src/librbd/operation/EnableFeaturesRequest.cc` — 开特性的 11 步链路
- `src/cls/rbd/cls_rbd_types.h` — `image_meta_t`，header 的内存布局

**快照**

- `src/librbd/operation/SnapshotCreateRequest.cc` — 创建快照七步
- `src/librbd/operation/SnapshotRollbackRequest.cc` — 回滚
- `src/librbd/image/SetSnapRequest.cc` — 打开镜像时的快照上下文
- `src/librbd/ObjectMap.cc:snapshot_remove` — object map 的快照增删
- `src/cls/rbd/cls_rbd.cc:RBD_SNAP_KEY_PREFIX`、`src/cls/rbd/cls_rbd.cc:key_from_snap_id` — 快照 omap 键的生成

**journal**

- `src/librbd/Journal.h` — 十态状态机（`src/librbd/Journal.h:Journal` 状态图、`src/librbd/Journal.h:State` 枚举）
- `src/librbd/journal/Types.h` — 20 种事件类型
- `src/librbd/journal/Replay.cc` — 重放主循环与各事件处理
- `src/librbd/journal/StandardPolicy.cc` — tag 分配策略
- `src/librbd/journal/CreateRequest.cc:get_pool_id` — journal 对象放哪个池
- `src/librbd/Journal.cc:create`/`src/librbd/Journal.cc:remove`/`src/librbd/Journal.cc:reset` — create / remove / reset

**镜像**

- `src/librbd/mirror/Types.h` — `PromotionState`
- `src/librbd/mirror/PromoteRequest.cc`、`DemoteRequest.cc`
- `src/librbd/mirror/GetInfoRequest.cc` — 查镜像信息（含 tag owner）
- `src/librbd/mirror/snapshot/` — 快照级镜像

**相关章节**

- [13 RBD 写链路：一次块写是怎么变成一条 RADOS op 的](13-RBD写链路.md) —
  上一章，讲数据路径
- [08 RADOS 对象语义：omap、快照、xattr、watch/notify](../../L3-object-semantics/learning-path/08-RADOS对象语义.md) —
  RADOS 自己的快照语义，跟 RBD 快照对比着看
- [15 MGR 管理面：模块、balancer 与观测](15-MGR管理面.md) — 下一章
