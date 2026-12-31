---
description: "一次 rados_write 怎么变成发往 OSD 的消息、又怎么变成用户手里的返回值？按 v22 源码讲清 librados 的分层：C API 与 C++ API 各自负责什么、RadosClient 与 IoCtxImpl 怎么分工、同步与异步路径在哪等待、错误码怎么回传、超时重试怎么触发。"
---

# librados：客户端库那一侧

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：librados 的五层结构、公开头文件与两个实现文件的分工、`RadosClient` 与 `IoCtxImpl` 的边界、一次写的完整调用链（25 步，带 file:line）、同步与异步两条交付路径、错误码的两套体系、超时与三条重试路径、客户端 OSDMap 缓存与在途 op 重算、对象定位为什么不用问 MON、读路径的副本选择、`librados_tp.cc` 在 v22 里只剩 LTTng 探针、neorados 与 librados 的关系。 | 2026-12-01 |

> 上一章讲的是 Messenger：一条消息怎么从一台机器跑到另一台机器。
> 这一章往回退一步，站在**发消息的那一侧**问：
> **用户调了一次 `rados_write()`，这中间到底发生了什么？**
>
> 这条链子长得比想象的长：
>
> ```text
> rados_write()
>   → IoCtxImpl::write()
>   → IoCtxImpl::operate()        ← 阻塞点在这
>   → Objecter::prepare_mutate_op()
>   → Objecter::op_submit()
>   → Objecter::_op_submit()      ← 算 PG、算目标 OSD
>   → Objecter::_send_op()
>   → MOSDOp → Messenger → OSD
>   ← MOSDOpReply
>   → Objecter::handle_osd_op_reply()
>   → Op::complete() → C_SafeCond::finish()
>   ← 条件变量唤醒 → operate() 返回
> ```
>
> 读完你应该能回答：
> 1. `librados.h` 和 `librados.hpp` 各自对外承诺了什么？`librados_c.cc` 和
>    `librados_cxx.cc` 为什么是两个文件？
> 2. `RadosClient` 和 `IoCtxImpl` 的职责边界在哪？同步版 `operate()` 阻塞在
>    哪一行，异步版把结果交回哪里？
> 3. OSD 返回 `-EBUSY`，这个数字怎么变成 `rados_write()` 的返回值？
>    `rados_osd_op_timeout` 到了、`-EAGAIN` 来了，各会发生什么？
> 4. 客户端怎么知道对象属于哪个 PG？这一步为什么不需要问 MON？

本文所有行号基于 `/work/cwork/ceph`（`v22.0.0` 标签，
commit `90b50e9b879`，2026-10-28）。

## 10.1 先看全景：客户端这一侧的五层

### 10.1.1 分层图

```mermaid
flowchart TD
    U["用户程序"] --> CXX["C++ API<br/>librados.hpp<br/>librados_cxx.cc"]
    U --> C["C API<br/>librados.h<br/>librados_c.cc"]
    CXX --> IO["IoCtxImpl<br/>一个池的上下文"]
    C --> IO
    IO --> RC["RadosClient<br/>一个集群的连接"]
    RC --> OB["Objecter<br/>消息收发与目标计算"]
    OB --> MS["Messenger<br/>上一章"]
    MS --> OSD["OSD"]
```

`src/librados/librados_c.cc` 有一段注释把这个结构画了出来：

```cpp
 * RadosClient and the related classes are the internal implementation of librados.
 * Above that layer sits the C API, found in include/rados/librados.h, and
 * the C++ API, found in include/rados/librados.hpp
 *
```

**C++ API 有时候是拿 C API 实现的**，两条公开路径最终都汇到 `RadosClient`。

### 10.1.2 三条关键点

| 关键点 | 一句话 |
| --- | --- |
| **公开头文件只有两个** | `src/include/rados/librados.h`（C）和 `src/include/rados/librados.hpp`（C++），其余都是内部实现 |
| **对象上下文和集群连接是分开的两层** | `RadosClient` 管连接，`IoCtxImpl` 管「哪个池、哪个快照、哪个命名空间」 |
| **真正的协议活儿在 `Objecter` 里** | `librados` 这一侧只负责把 API 变成 `Objecter::Op`，剩下的是 `src/osdc/` 的事 |

### 10.1.3 源码树地图

| 文件 | 干什么 |
| --- | --- |
| `src/include/rados/librados.h` | **C API 头文件** |
| `src/include/rados/librados.hpp` | **C++ API 头文件** |
| `src/librados/librados_c.cc` | C API 实现 |
| `src/librados/librados_cxx.cc` | C++ API 实现 |
| `src/librados/RadosClient.{h,cc}` | 集群级：连接、messenger、objecter |
| `src/librados/IoCtxImpl.{h,cc}` | 池级：快照、命名空间、断言版本 |
| `src/librados/ObjectOperationImpl.h` | `ObjectOperation` 的包装 |

注意 `src/librados/test/` **在这个树里不存在**。librados 的测试在 `src/test/librados/`。

## 10.2 公开头文件与两个实现文件

### 10.2.1 `librados.h`：C 侧的契约

`src/include/rados/librados.h` 是一份纯 C 头文件，开头就把 `extern "C"` 包起来（`src/include/rados/librados.h`）。

```c
#ifdef __cplusplus
extern "C" {
#endif
```
它对外承诺的东西可以分成五类：

| 类别 | 代表符号 | 位置 |
| --- | --- | --- |
| 集群生命周期 | `rados_create` / `rados_connect` / `rados_shutdown` | `librados.h:rados_shutdown` |
| 池上下文 | `rados_ioctx_create` / `rados_ioctx_create2` | `librados.h:rados_ioctx_create2` |
| 同步读写 | `rados_write` / `rados_read` | `librados.h:rados_write` / `librados.h:rados_read` |
| 复合操作 | `rados_write_op_create` / `rados_write_op_operate` | `librados.h:rados_write_op_t`（typedef） |
| 异步 | `rados_aio_write_op_operate` / `rados_aio_wait_for_complete` | `librados.h:rados_aio_write_op_operate` / `librados.h:rados_aio_wait_for_complete` |

所有句柄都是不透明指针（`librados.h:rados_t`、`librados.h:rados_ioctx_t`、`librados.h:rados_write_op_t`、`librados.h:rados_completion_t`）：

```c
typedef void *rados_t;            /* 一个集群 */
typedef void *rados_ioctx_t;      /* 一个池 */
typedef void *rados_write_op_t;   /* 一次复合写 */
typedef void *rados_completion_t; /* 一次异步请求 */
```
用不透明指针而不是结构体，是为了让 ABI 稳定：结构体布局变了，老程序链接新库也不会炸。C API 的返回值统一是 **负的 errno**。

`rados_create2` / `rados_ioctx_create2` 支持多集群，旧的一元版本只支持一个。C API 的实现在 `src/librados/librados_c.cc`：`rados_connect` 在 `LIBRADOS_C_API_BASE_DEFAULT`，`rados_ioctx_create` 在 `LIBRADOS_C_API_DEFAULT_F`。

### 10.2.2 `librados.hpp`：C++ 侧的契约

C++ API 用 **对象** 而不是句柄：用户持有的是 `librados::IoCtx`（`librados.hpp:IoCtx`），内部是 `IoCtxImpl`。

C++ API 还有一项 C API 没有的特性：所有版本号都包在一个 `inline namespace v14_2_0` 里（`librados.hpp:RadosClient`）。

C++ 侧暴露的主要类型：

| 类 | 位置 | 作用 |
| --- | --- | --- |
| `librados::Rados` | `librados.hpp:Rados` | 集群句柄 |
| `librados::IoCtx` | `librados.hpp:IoCtx` | 池上下文 |
| `librados::ObjectOperation` | `librados.hpp:ObjectOperation` | 复合操作的基类 |
| `librados::ObjectWriteOperation` | `librados.hpp:ObjectWriteOperation` | 写操作 |

### 10.2.3 `librados_c.cc` 与 `librados_cxx.cc` 为什么是两个文件

这个拆分不是审美偏好。commit `3730d106236`（"librados: move C++ APIs into librados_cxx.cc"）把 C++ API 从 `librados_c.cc` 里搬了出去。

拆分之后，C API 的符号用 `.symver` 打了版本戳。`src/librados/librados_c.cc:LIBRADOS_C_API_BASE` 是这一段：

```cpp
#define LIBRADOS_C_API_BASE(fn)               \
  extern __typeof (_##fn##_base) _##fn##_base __attribute__((__symver__ (#fn "@")))
#define LIBRADOS_C_API_BASE_DEFAULT(fn)       \
  extern __typeof (_##fn) _##fn __attribute__((__symver__ (#fn "@@")))
```
`@@` 是「默认版本」标记，`@` 是「基础版本」标记。所以 `rados_write` 这个符号在库里同时存在 `rados_write@` 和 `rados_write@@` 两个版本。

### 10.2.4 两个 `.cc` 各自的边界

| | `librados_c.cc` | `librados_cxx.cc` |
| --- | --- | --- |
| 实现的东西 | `rados_*` 全部 C 符号 | `librados::Rados` / `IoCtx` / `ObjectWriteOperation` 等类 |
| 内部结构 | 直接操作 `IoCtxImpl` / `RadosClient` | 多数方法转手调 `IoCtxImpl` |
| 头文件 | `librados.h` | `librados.hpp` |

C++ 侧转手调内部类的例子，复合写（`src/librados/librados_cxx.cc:operate`）：

```cpp
int librados::IoCtx::operate(const std::string& oid, librados::ObjectWriteOperation *o)
{
  object_t obj(oid);
  if (unlikely(!o->impl))
    return -EINVAL;
  return io_ctx_impl->operate(obj, &o->impl->o, (ceph::real_time *)o->impl->prt);
```
注意 `o->impl` 是 `ObjectOperationImpl`（`src/librados/ObjectOperationImpl.h:ObjectOperationImpl`）。

```cpp
struct ObjectOperationImpl {
  ::ObjectOperation o;
  ceph::real_time rt;
  ceph::real_time *prt = nullptr;
```
`::ObjectOperation` 住在 `src/osdc/Objecter.h:ObjectOperation`，是 Objecter 那一层的类型；`ObjectOperationImpl` 才是 librados 这一层的。

### 10.2.5 两个头文件的依赖方向

C 头文件里不能出现 C++ 类，所以 C 侧只能拿到 `void *`。C++ 侧则通过 `src/include/rados/librados.hpp` 里的 `inline namespace` 与 C 侧共用同一套 ABI。

```cpp
auto oimpl = static_cast<librados::ObjectOperationImpl*>(write_op);
```
**这就是「C API 和 C++ API 有时互相实现」的具体机制**：C++ 用户创建一个 `ObjectWriteOperation`，它内部是 `ObjectOperationImpl`，而 `ObjectOperationImpl` 继承自 `::ObjectOperation`。

## 10.3 `RadosClient` 与 `IoCtxImpl`：一个管连接，一个管上下文

### 10.3.1 `RadosClient` 手里有什么

`librados::RadosClient` 声明在 `src/librados/RadosClient.h:lock`，它同时是 `Dispatcher`（消息分发的末梢）和 `Entity`（名字服务的实体）。

关键成员：

| 成员 | 位置 | 干什么 |
| --- | --- | --- |
| `cct` | `RadosClient.h:librados` | 配置、日志、内存池、admin socket |
| `poolctx` | `RadosClient.h:poolctx` | **librados 自己的线程池** |
| `state` | `RadosClient.h:state` | `DISCONNECTED/CONNECTING/CONNECTED` |
| `monclient` | 同上 | 和 MON 说话：认证、订阅 osdmap |

`wait_for_osdmap`（`RadosClient.h:wait_for_osdmap`）是等 map 的入口，`create_ioctx` 在 `RadosClient.h:create_ioctx`。

`RadosClient` 还负责 **pool 名字到 pool id 的翻译**。`lookup_pool`（`RadosClient.cc:lookup_pool`）：

```cpp
int64_t librados::RadosClient::lookup_pool(const char *name)
{
  int r = wait_for_osdmap();
  ...
  int64_t ret = objecter->with_osdmap(std::mem_fn(&OSDMap::lookup_pg_pool_name),
                                 name);
  if (-ENOENT == ret) {
```
这说明 OSDMap 缓存在客户端是**真实存在**的，而且可能过期。`lookup_pool` 是**唯一**会为了一次 IO 去问 MON 的地方。

### 10.3.2 `IoCtxImpl` 手里有什么

`librados::IoCtxImpl` 声明在 `src/librados/IoCtxImpl.h:aio_write_list_lock`，是一个纯 struct：

```cpp
struct librados::IoCtxImpl {
  std::atomic<uint64_t> ref_cnt = { 0 };
  RadosClient *client = nullptr;
  int64_t poolid = 0;
  snapid_t snap_seq;
  ::SnapContext snapc;
  uint64_t assert_ver = 0;
  version_t last_objver = 0;
  object_locator_t oloc;
```
它是**一个池的上下文**。三类状态：

| 状态 | 成员 | 影响 |
| --- | --- | --- |
| **定位** | `poolid`、`oloc`（含 `nspace`） | 对象落到哪个 PG |
| **快照** | `snap_seq`、`snapc` | 读哪个版本、写是否允许 |
| **断言** | `assert_ver`、`last_objver` | cmpxattr / cmpext 的乐观锁 |

构造时把 pool id 塞进 `object_locator_t`（`IoCtxImpl.cc:hit_set_list`）：

```cpp
librados::IoCtxImpl::IoCtxImpl(RadosClient *c, Objecter *objecter,
			       int64_t poolid, snapid_t s)
  : client(c), poolid(poolid), snap_seq(s),
    oloc(poolid), aio_write_seq(0), objecter(objecter)
```
**`oloc` 是关键**：`object_locator_t` 同时带着 pool id、命名空间、可选的 hash 和可选的 key。

命名空间通过 `rados_ioctx_set_namespace` 设置（`src/librados/librados_c.cc:rados_ioctx_set_namespace`）：

```cpp
  librados::IoCtxImpl *ctx = (librados::IoCtxImpl *)io;
  if (nspace)
    ctx->oloc.nspace = nspace;
  else
    ctx->oloc.nspace = "";
```
C++ 侧对应 `librados::IoCtx::set_namespace`（`librados_cxx.cc:set_namespace`）。

### 10.3.3 分工总结

一句话：**`RadosClient` 决定「能不能发」，`IoCtxImpl` 决定「发什么」，`Objecter` 决定「发给谁」。**

| 问题 | 归谁 |
| --- | --- |
| 客户端叫什么名字、连哪个集群 | `RadosClient`（`cct`、认证） |
| 消息怎么发出去 | `RadosClient` → `Objecter` → `Messenger` |
| 池 id 是多少 | `RadosClient::lookup_pool`（借 `Objecter` 的 OSDMap） |
| 写的是哪个命名空间 | `IoCtxImpl::oloc.nspace` |

### 10.3.4 `connect()` 做了什么

`RadosClient::connect()`（`RadosClient.cc:connect`）是客户端的启动序列：

| 步骤 | 位置 | 说明 |
| --- | --- | --- |
| 1 | `RadosClient.cc:connect` | `MonClient mc_bootstrap` 拿 monmap 和配置 |
| 2 | 同上 | `poolctx.start(librados_thread_count)` **起线程池** |
| 3 | 同上 | `monclient.build_initial_monmap()` |
| 4 | 同上 | `Messenger::create_client_messenger(cct, "radosclient")` |
| 5 | 同上 | `set_default_policy(lossy_client(...))` |
| 6 | 同上 | `new Objecter(...)` |
| 7 | 同上 | `objecter->set_balanced_budget()` |
| 8 | 同上 | 挂 dispatcher |

第 8 步的挂载顺序就是消息分发的顺序：

```cpp
  messenger->add_dispatcher_head(&mgrclient);
  messenger->add_dispatcher_tail(objecter);
  messenger->add_dispatcher_tail(this);
```
**`Objecter` 是 tail dispatcher**：OSD 的回复先过 Objecter，Objecter 处理完（把 op 完成掉）才往上交。

第 7 步的 `set_honor_pool_migration()` 值得记一笔：池迁移期间，客户端要把 op 发到**源池**而不是目标池。

认证过了才能订阅 osdmap，这一步在 `MonClient::authenticate`（`RadosClient.cc:connect`）。

### 10.3.5 `create_ioctx` 与引用计数

`RadosClient::create_ioctx`（`RadosClient.cc:create_ioctx`）：

```cpp
int librados::RadosClient::create_ioctx(const char *name, IoCtxImpl **io)
{
  int64_t poolid = lookup_pool(name);
  if (poolid < 0) {
    return (int)poolid;
  }

```
新 ioctx 的快照是 `CEPH_NOSNAP`（head）。引用计数在 `IoCtxImpl.h:librados`：

```cpp
  void get() {
    ref_cnt++;
  }

  void put() {
    if (--ref_cnt == 0)
      delete this;
  }
```
C 侧的 `rados_ioctx_create`（`src/librados/librados_c.cc:rados_ioctx_create`）在返回前 `ctx->get()` 一次，把所有权交给调用者。

## 10.4 一次写的完整调用链

### 10.4.1 二十五步

表里 `librados_c.cc`、`IoCtxImpl.cc` 在 `src/librados/`，`Objecter.{h,cc}` 在 `src/osdc/`。

| # | 位置 | 说明 |
| ---: | --- | --- |
| 1 | `src/librados/librados_c.cc:rados_write` | `rados_write()` 入口，`len > UINT_MAX/2` 返回 `-E2BIG` |
| 2 | 同上 | 包成 `object_t oid(o)` 和 `bufferlist bl` |
| 3 | 同上 | `ctx->write(oid, bl, len, off)` |
| 4 | `IoCtxImpl.cc:write` | 进入 `IoCtxImpl::write`，建一个局部 `::ObjectOperation op` |
| 5 | 同上 | `op.write(off, mybl)` —— 此刻只是**本地结构体** |
| 6 | 同上 | `return operate(oid, &op, NULL)` |
| 7 | `IoCtxImpl.cc:operate` | 快照检查：`snap_seq != CEPH_NOSNAP` 直接 `-EROFS` |
| 8 | 同上 | `new C_SafeCond(mylock, cond, &done, &r)` —— **同步等待的锚点** |
| 9 | 同上 | `prepare_mutate_op(...)` 把 `ObjectOperation` 变成 `Objecter::Op` |
| 10 | 同上 | `objecter->op_submit(objecter_op)` |
| 11 | 同上 | **`cond.wait(l, [&done]{return done;})` —— 线程在这里睡** |
| 12 | `Objecter.h:mutate` | `prepare_mutate_op`：`new Op(...)`，带上 `CEPH_OSD_FLAG_WRITE` |
| 13 | `Objecter.cc:op_submit` | `op_submit` → `_op_submit_with_budget`（先过 in-flight 预算） |
| 14 | `Objecter.cc:_op_submit_with_budget` | 记 deadline：`op->timeout_deadline = now + osd_timeout` |
| 15 | `Objecter.cc:_op_submit` | `_op_submit`：算目标、拿会话 |
| 16 | 同上 | `_calc_target(&op->target, op->snapid)` —— **算 PG 和目标 OSD** |
| 17 | 同上 | `_get_session(op->target.osd, &s, sul)` 拿 OSD 会话 |
| 18 | 同上 | 分配 `op->tid = ++last_tid` |
| 19 | 同上 | `_session_op_assign(s, op)` 把 op 挂到会话上 |
| 20 | 同上 | `_maybe_arm_op_timeout(op)` 挂超时定时器 |
| 21 | 同上 | `_send_op(op)` |
| 22 | `Objecter.cc:_send_op` | `_prepare_osd_op`：`new MOSDOp(client_inc, op->tid, hobj, spgid, epoch, flags, features)` |
| 23 | 同上 | `op->session->con->send_message(m)` —— **消息上路** |
| 24 | `Objecter.cc:_calc_target` | OSD 回包 → `handle_osd_op_reply` |
| 25 | `Objecter.cc:complete_op_reply` | `complete_op_reply` → `Op::complete(...)` → `C_SafeCond::finish` → 唤醒第 11 步 |

第 12 步的 `Op` 构造函数在 `src/osdc/Objecter.h:Op`：

```cpp
    Op(const object_t& o, const object_locator_t& ol,  osdc_opvec&& _ops,
       int f, Context* fin, version_t *ov, ...) :
      target(o, ol, f),
      ops(std::move(_ops)),
      out_bl(ops.size(), nullptr),
```
`out_bl` / `out_rval` / `out_ec` 是**每个 op 一个槽**，复合操作里多个 op 的结果分别落到各自的槽里。

### 10.4.2 第 11 步：同步版到底阻塞在哪

`IoCtxImpl::operate` 的核心就这十行（`IoCtxImpl.cc:operate`）：

```cpp
  ceph::mutex mylock = ceph::make_mutex("IoCtxImpl::operate::mylock");
  ceph::condition_variable cond;
  bool done;
  int r;
  version_t ver;

  Context *oncommit = new C_SafeCond(mylock, cond, &done, &r);
  ...
  Objecter::Op *objecter_op = objecter->prepare_mutate_op(
    oid, oloc,
    *o, snapc, ut,
    flags | extra_op_flags,
```
**阻塞点是 `IoCtxImpl::wait_for_complete` 里的 `cond.wait`**。调用线程在这里睡着，直到 Objecter 在另一条线程上把 op 完成掉、调用 `finish()`。

`C_SafeCond` 定义在 `src/common/Cond.h:C_SafeCond`：

```cpp
class C_SafeCond : public Context {
  ceph::mutex& lock;
  ceph::condition_variable& cond;
  bool *done;
  int *rval;
public:
  void finish(int r) override {
    std::lock_guard l{lock};
```
注意 `finish()` 里**先加锁再置 `done`**：等待方在 `cond.wait` 返回后会去读 `done` 和 `rval`，所以这两个写入必须在锁的保护下。

### 10.4.3 `Objecter::Op` 的生命周期

`Objecter::Op` 定义在 `src/osdc/Objecter.h:Op`，是一个 `RefCountedObject`：

```mermaid
flowchart TD
    A["new Op<br/>Objecter.h:2052<br/>引用计数 1"] --> B["op_submit<br/>Objecter.cc:2511<br/>进 in-flight 预算"]
    B --> C["_op_submit<br/>Objecter.cc:2528<br/>分配 tid 挂到会话"]
    C --> D["handle_osd_op_reply<br/>Objecter.cc:4135<br/>从会话摘下来"]
    D --> E["complete_op_reply<br/>Objecter.cc:2511<br/>_finish_op 减引用"]
    E --> F["Op::complete<br/>Objecter.h:2052<br/>跑用户回调"]
```
1. **`Op` 是引用计数的**，所以 `op_submit` 之后调用者可以立刻释放自己的指针——引用计数保证 op 活到消息回来。
2. **`Op` 持有 `ObjectOperation` 的副本**，用户那边的 `bufferlist` 在提交之后就不重要了。

```cpp
    std::variant<OpComp, fu2::unique_function<OpSig>,
		 Context*> onfinish;
```
三种形态：`OpComp`（`boost::asio` 风格的完成回调）、`fu2::unique_function`（老式 lambda 回调）、`Context*`（Ceph 传统的 `Context` 虚接口）。

```cpp
      std::visit([ec, r, e](auto&& arg) {
		   if constexpr (std::is_same_v<std::decay_t<decltype(arg)>,
				 Context*>) {
		     arg->complete(r);
		   } else if constexpr (std::is_same_v<std::decay_t<decltype(arg)>,
				      fu2::unique_function<OpSig>>) {
		     std::move(arg)(ec);
		   } else {
		     auto ex = boost::asio::get_associated_executor(arg, e);
```

| `onfinish` 的实际类型 | 怎么交付 |
| --- | --- |
| `Context*` | `arg->complete(r)` —— 只传 int 返回值，**丢掉 error_code** |


**这一段是理解错误码传播的关键**：`Context*` 分支**丢掉了 error_code**，只留 int。所以走 `C_SafeCond` 的同步路径拿到的永远是 errno 形态。

### 10.4.4 从 `MOSDOp` 到 wire

`_prepare_osd_op`（`Objecter.cc:_prepare_osd_op`）把 `Op` 翻译成一条 `MOSDOp` 消息：

```cpp
  hobject_t hobj = op->target.get_hobj();
  auto m = new MOSDOp(client_inc, op->tid,
		      hobj, op->target.actual_pgid,
		      osdmap->get_epoch(),
		      flags, op->features);

```

| 字段 | 来源 | 意义 |
| --- | --- | --- |
| `op->tid` | `Objecter.cc:_op_submit` 分配 | 客户端自己的请求号，回复按它对表 |
| `op->target.actual_pgid` | `_calc_target` 算的 | **实际** PG（可能已经被 `ceph_stable_mod` 舍入过） |


`set_retry_attempt` 对应的客户端检查在 `Objecter.cc:_prepare_osd_op`：

```cpp
  if (m->get_retry_attempt() >= 0) {
    if (m->get_retry_attempt() != (op->attempts - 1)) {
      ldout(cct, 7) << __func__ << " ignoring reply from attempt "
		    << m->get_retry_attempt() << " ..." << dendl;
      sl.unlock();
```
**这是一个「重发后旧回复不能算数」的机制**：attempt 号自增，OSD 可能同时回两条，客户端只认最新那条。

## 10.5 同步与异步：同一个 op，两种交付方式

### 10.5.1 同步版：把自己变成一个 `Context`

同步版和异步版**共用同一套 Objecter 逻辑**，差别只在「谁当 `Context`」。

| | 同步 | 异步 |
| --- | --- | --- |
| `onfinish` 装的是 | `C_SafeCond`（`Objecter.h:Op` 分支） | `C_aio_Complete` |
| 谁在等 | 调用线程自己 `cond.wait` | 回调，或者调用线程 `rados_aio_wait_for_complete` |
| 返回值怎么拿 | `C_SafeCond::finish` 写进 `rval` | `C_aio_Complete::finish` 写进 `c->rval` |
| 结果形态 | 只有 int | int（读是字节数） |

op 完成时 `Op::complete` 调 `arg->complete(r)`（`Objecter.h:complete`），`Context::complete` 把 r 存进 `c->rval`。

### 10.5.2 异步版：`C_aio_Complete` 与引用计数

异步入口是 `IoCtxImpl::aio_operate`——`C_aio_Complete` 在 `src/librados/IoCtxImpl.cc:aio_operate_read` / `src/librados/IoCtxImpl.cc:aio_operate` / `src/librados/IoCtxImpl.cc:aio_read` 等处被构造：

```cpp
  Context *oncomplete = new C_aio_Complete(c);
  ...
  c->io = this;
  queue_aio_write(c);
  ...
  Objecter::Op *op = objecter->prepare_mutate_op(
    oid, oloc, *o, snap_context, ut, flags | extra_op_flags,
    oncomplete, &c->objver, osd_reqid_t(), &trace, otel_trace);
  ...
```

三件事值得注意：

1. **函数立刻返回 0**。返回 0 只表示「提交成功」，真正的结果要等回调或 `rados_aio_wait_for_complete`。
2. **引用计数**：`C_aio_Complete` 的构造会 `c->get()` 加引用，析构时减。
3. **`rval` 的含义随读写而变**。

`C_aio_Complete` 的构造（`IoCtxImpl.cc:C_aio_Complete`）会 `c->get()` 加引用，`finish(int)` 里减回去。

```cpp
void librados::IoCtxImpl::C_aio_Complete::finish(int r)
{
  c->lock.lock();
  // Leave an existing rval unless r != 0
  if (r)
    c->rval = r; // This clears the error set in C_ObjectOperation_scrub_ls::finish()
  c->complete = true;
  c->cond.notify_all();

  if (r == 0 && c->blp && c->blp->length() > 0) {
    if (c->out_buf && !c->blp->is_contiguous()) {
      c->rval = -ERANGE;
```
**读路径的 `rval` 语义和写路径不同**：读成功时 `rval` 是**读到的字节数**，写成功时 `rval` 是 0。

### 10.5.3 回调怎么回到用户线程

`finish` 里有这么一行：

```cpp
      boost::asio::defer(c->io->client->finish_strand, CB_AioComplete(c));
```
`finish_strand` 是 `RadosClient` 里的一个 `boost::asio::strand`，作用是**把回调串行化**：不同 op 的完成回调不会并发跑，用户自己的回调也就不会被并发调用。

| 问题 | 怎么解决 |
| --- | --- |
| 用户的回调不该在 IO 线程上跑 | `finish_strand` 把它挪到固定的执行器上 |
| 回调之间不该有数据竞争 | `strand` 保证同一时刻只有一个回调在跑 |

`CB_AioComplete::operator()`（`src/librados/AioCompletionImpl.h:CB_AioComplete`）是真正调用用户回调的地方。

**complete 与 safe 是两个不同的回调**，这是 RADOS 里容易混淆的概念：对写操作，客户端收到 OSD 的 ack 通过 complete 回来，而 safe 要等到所有副本都确认。

**但在 v22 的实现里，`AioCompletionImpl::wait_for_safe()` 直接 `return wait_for_complete()`（同文件），这一版 safe 已经退化成 complete。**

### 10.5.4 写序列表：`queue_aio_write`

RADOS 保证**同一个 ioctx 里的写按提交顺序生效**，靠 `IoCtxImpl` 里的一个 FIFO 列表实现。`queue_aio_write`（`src/librados/IoCtxImpl.cc:queue_aio_write`）在提交时把 op 挂到这个列表上。

`complete_aio_write`（`src/librados/IoCtxImpl.cc:complete_aio_write`）在 op 完成时调用，它把当前完成的序号传给等待者。

```cpp
    map<ceph_tid_t, std::list<AioCompletionImpl*> >::iterator waiters = aio_write_waiters.begin();
    while (waiters != aio_write_waiters.end()) {
      if (!aio_write_list.empty() &&
	aio_write_list.front()->aio_write_seq <= waiters->first) {
        // 还有更早的写没完成，不能唤醒
        break;
      }
      ...
```
**规则**：等待者要的是「序号 ≤ N 的写全部完成」，只有当队首（最老的未完成写）的序号也 ≤ N 时才唤醒。这个列表服务的是 `rados_aio_wait_for_write`。

### 10.5.5 `librados_tp.cc` 到底是什么

任务书里提到 `src/librados/librados_tp.cc` 的线程池。**在本树（v22.0.0）里那个文件总共 9 行**：

```cpp
#include "acconfig.h"

#ifdef WITH_LTTNG
#define TRACEPOINT_DEFINE
#define TRACEPOINT_PROBE_DYNAMIC_LINKAGE
#include "tracing/librados.h"
```
它只做一件事：**定义 LTTng 追踪点**。`tp` 是 tracepoint 的缩写，不是 thread pool。

真正的线程池是 `RadosClient::poolctx`，类型是 `ceph::async::io_context_pool`，在 `RadosClient::connect` 里启动。

```cpp
    ceph::async::io_context_pool poolctx;
    ...
    poolctx.start(librados_thread_count);
```
`librados_thread_count` 是配置项，默认值 2，定义在 `src/common/options/global.yaml.in`。

所以正确的说法是：**librados 有线程池，但不在 `librados_tp.cc` 里，而在 `RadosClient::poolctx`**。

### 10.5.6 C API 侧的异步接口

`rados_aio_wait_for_complete` 的实现就一行（`src/librados/librados_c.cc:rados_aio_wait_for_complete`）：

```cpp
  int wait_for_complete() {
    std::unique_lock l{lock};
    cond.wait(l, [this] { return complete; });
    return 0;
```
**注意它返回 0**。真正的结果在 `rados_aio_get_return_value` 里取。

```cpp
  rados_aio_wait_for_complete(c);
  int r = rados_aio_get_return_value(c);
  rados_aio_release(c);
```

## 10.6 错误码：两套体系并行

### 10.6.1 第一套：负 errno

**这是 librados 的对外契约**。所有 `rados_*` 函数返回 `int`，约定是 `0` 或正数表示成功，**负数是 errno 取负**。

| 返回值 | 含义 | 在哪产生 |
| --- | --- | --- |
| `0` | 成功 | `rados_write` 写成功 |
| `> 0` | 读到的字节数 | `rados_read` 读成功 |
| `< 0` | `-errno` | OSD 回的错误码原样搬运 |

### 10.6.2 第二套：`osdc_errc` + `boost::system::error_code`

内部（Objecter 及以上）用的是 `boost::system::error_code`。但 Ceph 的错误不是标准的 POSIX errno，而是一套自己的枚举 `osdc_errc`：

```cpp
enum class osdc_errc {
  pool_dne = 1,
  pool_exists,
  // Come the revolution, we'll just kill your program. Maybe.
  precondition_violated,
  not_supported,
  snapshot_exists,
  snapshot_dne,
  timed_out,
  pool_eio,
  handler_failed
};
```
九个值，注释很直白。配套的 `boost::system` 特化在 `src/osdc/error_code.h:is_error_code_enum`：

```cpp
namespace boost::system {
template<>
struct is_error_code_enum<::osdc_errc> {
  static const bool value = true;
};

template<>
struct is_error_condition_enum<::osdc_errc> {
```
第一行说「`osdc_errc` 可以隐式转成 `error_code`」，第二行说「`osdc_errc` **不能**隐式转成 `error_condition`」——所以 `make_error_code`（`src/osdc/error_code.h:make_error_code`）和 `make_error_condition` 是两条不同的路。

### 10.6.3 `osdc_error_category`：三张映射表

`osdc_error_category` 定义在 `src/osdc/error_code.cc:osdc_error_category`，继承自 `ceph::conv::error_category`。它内部维护三张映射表。

**表一：`message(ev)`——错误码到人话**（`src/osdc/error_code.cc:message`）：

```cpp
const char* osdc_error_category::message(int ev, char*,
					 std::size_t) const noexcept {
  if (ev == 0)
    return "No error";

  switch (static_cast<osdc_errc>(ev)) {
  case osdc_errc::pool_dne:
    return "Pool does not exist";
```
**表二：`default_error_condition(ev)`——错误码到通用类别**（`src/osdc/error_code.cc:default_error_condition`）：

| `osdc_errc` | 变成的 condition |
| --- | --- |
| `pool_dne` | `ceph::errc::does_not_exist` |
| `pool_exists` | `ceph::errc::exists` |
| `precondition_violated` | `bs::errc::invalid_argument` |
| `not_supported` | `bs::errc::operation_not_supported` |

**表三：`from_code(ev)`——错误码到 errno**（`src/osdc/error_code.cc:from_code`）：

```cpp
int osdc_error_category::from_code(int ev) const noexcept {
  switch (static_cast<osdc_errc>(ev)) {
  case osdc_errc::pool_dne:
    return -ENOENT;
  case osdc_errc::pool_exists:
    return -EEXIST;
  case osdc_errc::precondition_violated:
    return -EINVAL;
  case osdc_errc::not_supported:
    return -EOPNOTSUPP;
```
**表三就是两套体系的桥**。用户拿到 `-ENOENT`，内部一路走下来可能是 `osdc_errc::pool_dne` 或 `osdc_errc::snapshot_dne`，到这里被翻译成同一个 errno。

`equivalent`（`src/osdc/error_code.cc:equivalent`）还做了一件额外的事：让 `pool_dne` 同时等价于 `-ENOENT` 和 `-ENODEV`。

### 10.6.4 `osdcode`：从 errno 到 error_code

反方向的转换在 `src/osdc/Objecter.cc:osdcode`：

```cpp
inline bs::error_code osdcode(int r) {
  return (r < 0) ? bs::error_code(-r, osd_category()) : bs::error_code();
}
```
**`r < 0` 才转换**。OSD 回的是负 errno（`-ENOENT`），`osdcode(-ENOENT)` 得到 `error_code`。

这里的 `osd_category()` 是 `src/osd/error_code.h:osd_category` 里的**另一个**类别，不是 `osdc_error_category`。

| 类别 | 位置 | 表示 |
| --- | --- | --- |
| `osd_category()` | `src/osd/error_code.h:osd_category` | OSD 侧的 POSIX errno |
| `osdc_category()` | `src/osdc/error_code.h:osdc_category` | 客户端侧的 Ceph 枚举 |

两者都是负 errno 转过来的，但归属不同。

### 10.6.5 错误一路往回走

| 阶段 | 位置 | 错误形态 |
| --- | --- | --- |
| OSD 回包 | `Objecter.cc:_calc_target` | int（负 errno） |
| 转成 error_code | `Objecter.cc:osdcode` `osdcode()` | `error_code` |
| 完成 op | `Objecter.h:Op` `Op::complete` | 两者都有 |
| 交给用户 | 同上 `arg->complete(r)` | **只剩 int** |

**注意最后一行的信息损失**。`Op::complete` 的 `Context*` 分支只调 `arg->complete(r)`，error_code 到这一层就丢了。

- 走 `Context*`（同步 + `C_aio_Complete`）：用户只看到 int errno。
- 走 `fu2::unique_function` / `OpComp`：拿得到完整 error_code。

`neorados` 走的是后一条路，所以它的 API 能返回 `std::error_code`。

### 10.6.6 用户能看到什么

C++ API 侧还有一个细节：`librados::IoCtx::write` 抛异常吗？**不抛**。它返回 `int`。

## 10.7 超时与重试

### 10.7.1 先纠正两个不存在的配置项

任务书里问「`osd_op_timeout` / `osd_op_retry` 配置项在哪定义」。**本树里没有这两个配置项。**

我在 `/work/cwork/ceph` 的 `src/` 全树 grep 过这两个名字，除了 `rados_osd_op_timeout` 没有别的匹配。

真正存在的是这些：

| 配置项 | 位置 | 类型 | 默认 | 干什么 |
| --- | --- | --- | --- | --- |
| `rados_osd_op_timeout` | `global.yaml.in` | secs | **0** | 单个 op 从提交到超时的时限，0 = 不限 |
| `objecter_timeout` | `global.yaml.in` | float | **10** | in-flight op 多久算「laggy」，触发向 MON 查最新 map |
| `rados_mon_op_timeout` | `global.yaml.in` | secs | **0** | 客户端与 MON 的操作超时，0 = 不限 |
| `objecter_inflight_ops` | `global.yaml.in` | uint | 1024 | 同时在途的 op 上限 |
| `objecter_inflight_op_bytes` | `global.yaml.in` | size | 100 MB | 在途 op 的总字节上限 |

**「重试」在这个代码库里不是**一个配置项**，而是**三条独立的代码路径**。

### 10.7.2 op 超时：一个绝对时间点

超时不是「每次发送都重置的计时器」，而是一个**绝对 deadline**。

`Objecter::Op` 里的字段（`src/osdc/Objecter.h:Op`）：

```cpp
    std::optional<ceph::coarse_mono_time> timeout_deadline;
```
它在 `_op_submit_with_budget` 里设置（`src/osdc/Objecter.cc:_op_submit_with_budget`）：

```cpp
  if (osd_timeout > timespan(0)) {
    op->timeout_deadline = ceph::coarse_mono_clock::now() + osd_timeout;
```
注意 `if` 里的条件：默认 `rados_osd_op_timeout = 0`，`timeout_deadline` 是空的，**永远不超时**。

`src/osdc/Objecter.cc:_maybe_arm_op_timeout` 的注释说了三件事：deadline 在 in-flight 预算之后才起算；定时器等 tid 分配之后才挂；**tid 的顺序必须和发送顺序一致**。

定时器的挂载在 `_maybe_arm_op_timeout`（`src/osdc/Objecter.cc:add_op_to_splitop_session`）：

```cpp
void Objecter::_maybe_arm_op_timeout(Op *op)
{
  if (!op->timeout_deadline || op->tid == op->timeout_tid)
    return;
  if (op->ontimeout != 0)
    timer.cancel_event(op->ontimeout);	// stale: armed for a previous tid
```
**定时器捕获的是 tid，不是 op 指针**。重投路径清掉 `op->tid` 之后，旧事件指向一个 `op_cancel()` 找不到的 tid，op 会静悄悄地丢掉 deadline。所以每次重投都要把定时器**重新指向新 tid**。

超时触发后走 `op_cancel(tid, -ETIMEDOUT)`（`src/osdc/Objecter.cc:_maybe_arm_op_timeout`），把那个 tid 的 op 摘掉并以 `-ETIMEDOUT` 完成。**用户拿到的就是 `-ETIMEDOUT`**。

### 10.7.3 `objecter_timeout`：laggy 检测

这个不是「超时」，是「**这个 op 是不是卡住了**」的启发式判断。`Objecter::tick`（`src/osdc/Objecter.cc:tick`）：

```cpp
  // look for laggy requests
  auto cutoff = ceph::coarse_mono_clock::now();
  cutoff -= ceph::make_timespan(cct->_conf->objecter_timeout);  // timeout
```
`op->stamp` 是 op 挂在会话上的时间戳，超过 `objecter_timeout`（默认 10 秒）还没回就算 laggy。**它不会取消这个 op**，而是**去 MON 查最新的 OSDMap**：op 卡住最常见的原因是**集群刚发生了 PG 迁移或 OSD 重启**。

配置项描述写得很直白（`src/common/options/global.yaml.in`）：「Seconds before in-flight op is considered laggy and we query the Monitors for the latest OSDMap」。

### 10.7.4 三条重试路径

**路径一：`-EAGAIN` 重投。**OSD 回 `-EAGAIN` 表示「我现在忙，请重发」。处理在 `handle_osd_op_reply`（`src/osdc/Objecter.cc:handle_osd_op_reply`）：

```cpp
  if (rc == -EAGAIN && (op->target.flags & CEPH_OSD_FLAG_FAIL_ON_EAGAIN) == 0) {
    if (op->has_completion())
      num_in_flight--;
    _session_op_remove(s, op);
    sl.unlock();

    op->tid = 0;
    op->target.flags &= ~CEPH_OSD_FLAGS_DIRECT_READ;
```

重投前做了四件事：

| 动作 | 为什么 |
| --- | --- |
| `_session_op_remove(s, op)` | 从旧会话摘下来 |
| `op->tid = 0` | 让 `_op_submit` 分配**新 tid**，旧回复作废 |
| `op->target.pgid = pg_t()` | 清掉算好的 PG，重新算 |

**`op->tid = 0` 是整个重试机制的关键**。新 tid 意味着客户端可能同时收到两条回复，靠 `retry_attempt` 字段判断哪条有效（10.4.4）；定时器也要重新指向新 tid。

设了 `CEPH_OSD_FLAG_FAIL_ON_EAGAIN` 的读**不重投**，`-EAGAIN` 直接返回给用户。

**路径二：分层重定向（tiering）。**`rc == -EBUSY` 且 op 带 redirect 信息时走另一条路（`src/osdc/Objecter.cc:handle_osd_backoff` 附近）：

```cpp
		      op->tid = 0;
		      r.combine_with_locator(op->target.target_oloc,
					     op->target.target_oid.name);
		      op->target.flags |= (CEPH_OSD_FLAG_REDIRECTED |
					   CEPH_OSD_FLAG_IGNORE_CACHE |
					   CEPH_OSD_FLAG_IGNORE_OVERLAY);
```
这是**冷存储分层（tiering）**的路径：OSD 说「这个对象不在我这，往 xxx 那个 OSD 去拿」，客户端换掉 target 重新提交。

**路径三：`objecter_retry_writes_after_first_reply`。**这个配置（`global.yaml.in`，默认 false）让**写操作收到第一次回复后再发一次**（`src/osdc/Objecter.cc:complete_op_reply`）：

```cpp
  if (retry_writes_after_first_reply && op->attempts == 1 &&
      (op->target.flags & CEPH_OSD_FLAG_WRITE)) {
    ...
    _session_op_remove(s, op);
    sl.unlock();
```

三条路径的对比：

| 路径 | 触发 | 清 `op->tid` | 用途 |
| --- | --- | --- | --- |
| `-EAGAIN` 重投 | OSD 回 `-EAGAIN` | **是** | OSD 忙 |
| 分层重定向 | OSD 回 `-EBUSY` + redirect | **是** | 冷热分层 |
| 写完再发一次 | 配置开启 + 写 op | **否** | 防「OSD 回了假成功」 |

**只有前两条换 tid。**`src/osdc/Objecter.cc:_maybe_arm_op_timeout` 的注释明确说了这一点。

### 10.7.5 请求被挂起（blocked）与 pause 标志

「请求被挂起」在代码里叫 **paused**，不是 blocked。判断在 `target_should_be_paused`（`src/osdc/Objecter.cc:target_should_be_paused`）：

```cpp
bool Objecter::target_should_be_paused(op_target_t *t)
{
  const pg_pool_t *pi = osdmap->get_pg_pool(t->base_oloc.pool);
  bool pauserd = osdmap->test_flag(CEPH_OSDMAP_PAUSERD);
  bool pausewr = osdmap->test_flag(CEPH_OSDMAP_PAUSEWR);
  bool pausefull = t->respects_full() &&
    (_osdmap_full_flag() || _osdmap_pool_full(*pi));

```

四个挂起条件：

| 条件 | 含义 |
| --- | --- |
| `PAUSERD` | 全局暂停读 |
| `PAUSEWR` | 全局暂停写 |
| `FULL` 或池 full | 集群/池满了 |
| `osdmap->get_epoch() < epoch_barrier` | 客户端的 map 太旧，还没追上 barrier |

**第三个条件里的注释值得注意**：RWORDERED 的读也要等，因为写被暂停时读排在写后面，数据会「旧于」预期。

挂起的 op 在 `_op_submit` 里被识别（`src/osdc/Objecter.cc:_op_submit`）：

```cpp
  if (op->target.paused) {
    ldout(cct, 10) << " tid " << op->tid << " op " << op << " is paused"
		   << dendl;
    _maybe_request_map();
  } else if (!s->is_homeless()) {
```
**挂起的 op 不发出去**，但它**已经占着 tid 和会话**，等 OSDMap 更新到解除暂停的版本后被重发。

`honor_pool_full` 是一个可关的开关：`_osdmap_full_flag`（`src/osdc/Objecter.cc:_osdmap_full_flag`）里是 `osdmap->test_flag(CEPH_OSDMAP_FULL) && honor_pool_full`。

### 10.7.6 blocklist：把客户端自己踢出去

blocklist（老名字 blacklist）是 Ceph 的**客户端故障隔离机制**：把某个客户端地址从 OSD 上踢掉，让它重新建连、重新认证。客户端侧有两层。

第一层是 `Objecter::blocklist_self`（`src/osdc/Objecter.cc:blocklist_self`）：

```cpp
void Objecter::blocklist_self(bool set)
{
  vector<string> cmd;
  cmd.push_back("{\"prefix\":\"osd blocklist\", ");
  if (set)
    cmd.push_back("\"blocklistop\":\"add\",");
  else
```
它发一条 **MON 命令**（`MMonCommand`），前缀是 `osd blocklist`，不是直接跟 OSD 说。注释里承认了一个不精确之处：**只 blocklist 了第一个地址**。

第二层是 `RadosClient::blocklist_add`（`src/librados/RadosClient.cc:blocklist_add`），可以踢**别的**客户端，参数是地址和过期秒数。

**和「挂起」的关系**：两者是不同的机制，但方向相反。

| | 挂起（paused） | blocklist |
| --- | --- | --- |
| 谁决定的 | 客户端看 OSDMap 的 flag | MON 下命令给 OSD |
| 影响 | 这个 op 不发出去 | 那个客户端的所有连接被踢 |
| 解除条件 | 新 OSDMap 到达 | 客户端重连 |
| 作用范围 | 单个 op / 单个池 | 整个客户端地址 |

「挂起」是**客户端自己不动**，「blocklist」是**服务端把客户端赶走**。

在 `handle_osd_map` 里还有 `emit_blocklist_events`（`src/osdc/Objecter.cc:emit_blocklist_events`），客户端从 OSDMap 的增量里读出「我被 blocklist 了」的事件。

## 10.8 客户端的 OSDMap 缓存

### 10.8.1 客户端确实有一份 OSDMap

`Objecter` 里有一个成员 `std::unique_ptr<OSDMap> osdmap`。**客户端自己解一份完整的 OSDMap**，不是每次 IO 都问 MON。

这份 map 的更新走 MON 订阅。`Objecter::_maybe_request_map`（`src/osdc/Objecter.cc:_maybe_request_map`）：

```cpp
void Objecter::_maybe_request_map()
{
  // rwlock is locked
  int flag = 0;
  if (_osdmap_full_flag()
      || osdmap->test_flag(CEPH_OSDMAP_PAUSERD)
      || osdmap->test_flag(CEPH_OSDMAP_PAUSEWR)) {
    ldout(cct, 10) << "_maybe_request_map subscribing (continuous) to next "
```

**两种订阅模式的区别**在 `flag`：

| 模式 | 触发条件 | 含义 |
| --- | --- | --- |
| `CEPH_SUBSCRIBE_ONETIME` | 平常 | 拿到下一版 map 就不续订 |
| 持续订阅 | 有 FULL / PAUSERD / PAUSEWR | 每来一版都接着要 |

持续订阅的理由很实在：**集群处于 full 或 pause 状态时，下一版 map 极可能还带着这些 flag**，一次性订阅会漏掉解除的那一刻。

`sub_want` 是 `MonClient` 的模板内联函数（`src/mon/MonClient.h:MonClient`），只是往 `MonSub` 里记一笔「我要 osdmap，从 epoch X 开始」，真正的订阅消息由 `renew_subs` → `_renew_subs` 发给 MON。

### 10.8.2 `handle_osd_map`：增量还是全量

MON 推过来的 map 包在 `MOSDMap` 消息里。`Objecter::handle_osd_map`（`src/osdc/Objecter.cc:handle_osd_map`）拿到之后，**旧版本直接扔掉**。

```cpp
  if (m->get_last() <= osdmap->get_epoch()) {
    ldout(cct, 3) << "handle_osd_map ignoring epochs ["
		  << m->get_first() << "," << m->get_last()
		  << "] <= " << osdmap->get_epoch() << dendl;
  } else {
```

往前的处理是一个逐 epoch 的循环：

```cpp
	for (epoch_t e = osdmap->get_epoch() + 1;
	     e <= m->get_last();
	     e++) {

	if (osdmap->get_epoch() == e-1 &&
	    m->incremental_maps.count(e)) {
	  ldout(cct, 3) << "handle_osd_map decoding incremental epoch " << e
			<< dendl;
	  OSDMap::Incremental inc(m->incremental_maps[e]);
```

三种分支：

| 情况 | 处理 |
| --- | --- |
| 增量 map（`incremental_maps`） | `apply_incremental(inc)` 在旧 map 上打补丁 |
| 全量 map（`maps`） | 新建一个 `OSDMap`，`decode` 后整体替换 |
| 缺 epoch | `_maybe_request_map()` 再要一版 |

**增量优先**。只有增量链断了才退化成全量，`apply_incremental` 让客户端每版的解码成本与变化量成正比。

```cpp
	else {
	  if (e >= m->cluster_osdmap_trim_lower_bound) {
	    ldout(cct, 3) << "handle_osd_map requesting missing epoch "
			  << osdmap->get_epoch()+1 << dendl;
	    _maybe_request_map();
	    break;
	  }
	  ldout(cct, 3) << "handle_osd_map missing epoch "
```
**跳过的 map 记在 `skipped_map` 标志上**。这个标志后面会传给 `_scan_requests`，让在途 op **无条件重算并重发**。

### 10.8.3 `_scan_requests`：map 变了，在途 op 怎么办

`Objecter::_scan_requests`（`src/osdc/Objecter.cc:_scan_requests`）遍历**每一个会话的每一个在途 op**，重新算目标：

```cpp
    int r = _calc_target(&op->target, op->snapid);
    switch (r) {
    case RECALC_OP_TARGET_NO_ACTION:
      if (!skipped_map && !(force_resend_writes && op->target.respects_full()))
	break;
      // -- fall-thru --
    case RECALC_OP_TARGET_NEED_RESEND:
      _session_op_remove(op->session, op);
```
**这里调用的是同一个 `_calc_target`**——和 10.4.1 第 16 步算目标用的是同一个函数。区别只在返回值。

| 值 | 含义 | 动作 |
| --- | --- | --- |
| `NO_ACTION` | 目标没变 | 什么都不做 |
| `NEED_RESEND` | 目标变了 | 摘下来重发 |
| `POOL_DNE` | 池没了 | 取消 op，报错 |
| `OSD_DNE` | OSD 没了 | （linger/command 路径用） |
| `OSD_DOWN` | OSD 挂了 | （command 路径用） |
| `POOL_EIO` | 池 EIO | 取消 op，报错 |

**`NO_ACTION` 里那个 fall-thru 是有条件的**：只有 `skipped_map` 为真，或者「集群/池 full 且这个 op 认 full」时，才继续往下走重发。

### 10.8.4 重发的实现

`need_resend` 收集完毕后才真正重发，在 `handle_osd_map` 的尾段：

```cpp
  // resend requests
  for (auto p = need_resend.begin();
       p != need_resend.end(); ++p) {
    auto op = p->second;
    auto s = op->session;
    bool mapped_session = false;
    if (!s) {
      int r = _map_session(&op->target, op->snapid, &s, sul);
```
| 闸 | 判断 | 挡掉什么 |
| --- | --- | --- |
| `mapped_session` | 原来的会话没了，得重新映射 | 目标 OSD 变了 |
| `op->should_resend` | 这个 op 该不该重发 | 已经 ack 的 |
| `!is_homeless() && !paused` | 有真实会话且没被暂停 | 集群还在 pause |

**注意重发用的是 `_send_op(op)` 而不是 `_op_submit(op)`**。`_send_op` 不重新分配 tid、不重算目标、不过 in-flight 预算，它只是把 `MOSDOp` 再发一次——目标已经在 `_scan_requests` 里重算过了。

```cpp
  // make sure need_resend targets reflect latest map
  for (auto p = need_resend.begin(); p != need_resend.end(); ) {
    Op *op = p->second;
    if (op->target.epoch < osdmap->get_epoch()) {
      int r = _calc_target(&op->target, op->snapid);
      if (r == RECALC_OP_TARGET_POOL_DNE) {
```
`op->target.epoch` 记录的是**算这个目标时用的 map 版本**。如果它比当前 map 旧，说明算出来的目标可能是过期的，再算一次。

### 10.8.5 会话失效

```cpp
	  // osd down or addr change?
	  if (!osdmap->is_up(s->osd) ||
	      (s->con &&
	       s->con->get_peer_addrs() != osdmap->get_addrs(s->osd))) {
	    close_session(s);
	  }
```
**两个条件任一成立就关掉会话**：OSD 在 map 里已经不是 up，或者**连接的对端地址跟 map 里记的不一样**。后者是防「OSD 换了 IP 但客户端还连着老地址」。

### 10.8.6 map 从哪来：认证与订阅的先后

客户端拿到第一版 map 之前什么都干不了。`RadosClient::connect`（`src/librados/RadosClient.cc:connect`）里的顺序是：

1. `monclient.init()`（`src/librados/RadosClient.cc:connect`）——建连 MON
2. `monclient.authenticate(...)`——认证
3. `objecter->start()`——Objecter 启动，开始订阅 osdmap

**认证在订阅之前**。没认证过的客户端 MON 不会给它 osdmap。`MonClient::authenticate`（`src/mon/MonClient.h:authenticate`）里还会检查票据有效期（`_check_auth_rotating`，`src/mon/MonClient.h:_check_auth_rotating`）。

客户端侧读 map 的通用入口是 `Objecter::with_osdmap`，它持读锁取一份 map 快照：

```cpp
  int64_t ret = objecter->with_osdmap(std::mem_fn(&OSDMap::lookup_pg_pool_name),
                                 name);
```
凡是「读一下 map 里的某个池属性」的场景都走这个模板。

## 10.9 对象定位：客户端怎么算出 PG

### 10.9.1 三个输入

客户端算 PG 需要三样东西，全在 `object_locator_t` 里：

| 输入 | 成员 | 从哪来 |
| --- | --- | --- |
| 池 id | `oloc.pool` | `rados_ioctx_create` 时由 `lookup_pool` 解析 |
| 命名空间 | `oloc.nspace` | `rados_ioctx_set_namespace` |
| key（可选） | `oloc.key` | `rados_ioctx_set_key` |

对象名 `oid.name` 不在 locator 里，来自用户传的 `object_t`。

### 10.9.2 命名空间怎么参与 hash

核心在 `pg_pool_t::hash_key`（`src/osd/osd_types.cc:hash_key`）：

```cpp
uint32_t pg_pool_t::hash_key(const string& key, const string& ns) const
{
 if (ns.empty())
    return ceph_str_hash(object_hash, key.data(), key.length());
  int nsl = ns.length();
  int len = key.length() + nsl + 1;
  char buf[len];
  memcpy(&buf[0], ns.data(), nsl);
```
**命名空间和对象名被拼成一条字符串再 hash**，中间夹一个 `037`（ASCII 31，单元分隔符）。

这个分隔符的作用是**防止命名空间与对象名的边界被混淆**：

| 命名空间 | 对象名 | 拼出来的串 |
| --- | --- | --- |
| `a` | `bc` | `a\037bc` |
| `ab` | `c` | `ab\037c` |

如果直接用 `a` + `bc` = `abc`，那它和命名空间为空、对象名为 `abc` 就撞了。加了分隔符之后两者不同。

**但分隔符自己可以被用户塞进命名空间**。理论上用户可以构造出碰撞——代码没有对命名空间做字符检查，这是一个**实现上的取舍**：命名空间由应用自己定。

命名空间为空时**不加分隔符**，直接 hash 对象名。所以「空命名空间 + `abc`」和「命名空间 `a` + 对象名 `bc`」落在不同的 PG 上。

### 10.9.3 hash 函数本身

`object_hash` 是**池的属性**，存在 `pg_pool_t` 里（`src/osd/osd_types.h:pg_pool_t`）：

```cpp
  __u8 object_hash = 0;         ///< hash mapping object name to ps
```
取值是一个枚举，`ceph_str_hash`（`src/common/ceph_hash.cc:ceph_str_hash`）按它分发：

```cpp
unsigned ceph_str_hash(int type, const char *s, unsigned len)
{
	switch (type) {
	case CEPH_STR_HASH_LINUX:
		return ceph_str_hash_linux(s, len);
	case CEPH_STR_HASH_RJENKINS:
```
只有两种实现：**linux** 和 **rjenkins**。新池的默认值在 `src/mon/OSDMonitor.cc:prepare_new_pool`：

```cpp
  pi->object_hash = CEPH_STR_HASH_RJENKINS;
```
**这个属性影响对象落在哪个 PG，所以池建好之后不能改**——改了等于把池里所有对象重新洗牌。

### 10.9.4 从 hash 到 PG

hash 值叫 **ps（placement seed）**，不是 PG 号。中间还差一步。

`OSDMap::map_to_pg`（`src/osd/OSDMap.cc:object_locator_to_pg`）：

```cpp
  // calculate ps (placement seed)
  const pg_pool_t *pool = get_pg_pool(poolid);
  if (!pool)
    return -ENOENT;
  ps_t ps;
  if (!key.empty())
```
注意 `key` 优先于 `name`：**设了 key 就用 key 算，没设才用对象名**。这就是 `rados_ioctx_set_key` 的作用。

`object_locator_to_pg`（`src/osd/OSDMap.cc:make_object_layout`）再包一层，处理「用户直接指定了 hash」的情况：

```cpp
  if (loc.hash >= 0) {
    if (!get_pg_pool(loc.get_pool())) {
      return -ENOENT;
    }
    pg = pg_t(loc.hash, loc.get_pool());
```
`loc.hash >= 0` 表示用户用 `rados_ioctx_set_hash` 指定了 hash，那就不用算了，直接拿来当 ps。

**ps 是 32 位的全精度值，PG 号不是**。`pg_num` 通常远小于 2 的幂，所以要取模。`ceph_stable_mod`（`src/include/rados.h:ceph_stable_mod`）：

```c
static inline int ceph_stable_mod(int x, int b, int bmask)
{
	if ((x & bmask) < b)
		return x & bmask;
```
`bmask` 是 `2^n - 1`（`pg_num_mask`），`x & bmask` 是取低 n 位。小于 `b`（即 `pg_num`）就直接用，否则再取一次 `bmask >> 1`，**把高一位清掉**。

**为什么不能用普通的 `%`？** 取模的结果必须**稳定**：同一个对象名，在任何客户端、任何时间都必须落在同一个 PG 上。用位运算而不是 `%`，是为了让结果在不同编译器下完全一致。

`pg_pool_t::raw_hash_to_pg`（`src/osd/osd_types.cc:raw_hash_to_pg`）是同一件事的池级版本：

```cpp
uint32_t pg_pool_t::raw_hash_to_pg(uint32_t v) const
{
  return ceph_stable_mod(v, pg_num, pg_num_mask);
}
```

### 10.9.5 客户端的完整计算路径

| 步 | 位置 | 做什么 |
| --- | --- | --- |
| 1 | `Objecter.cc:_calc_target` | `osdmap->object_locator_to_pg(oid, oloc, pgid)` |
| 2 | `OSDMap.cc:object_locator_to_pg` | 有 `loc.hash` 就用它，否则 `map_to_pg` |
| 3 | `OSDMap.cc:map_to_pg` | `pool->hash_key(key 或 name, nspace)` |
| 4 | `osd_types.cc` | 拼 `nspace + '\037' + name`，`ceph_str_hash` |
| 5 | `ceph_hash.cc:ceph_str_hash` | 按 `object_hash` 选 linux 或 rjenkins |
| 6 | `map_to_pg` | 得到 ps，组成 `pg_t(ps, poolid)` |

第 7 步在 `Objecter::_calc_target`（`src/osdc/Objecter.cc:_calc_target`）里：

```cpp
    int ret = osdmap->object_locator_to_pg(t->target_oid, t->target_oloc,
                                           pgid);
    if (ret == -ENOENT) {
      t->osd = -1;
```
**`actual_pgid` 才是发给 OSD 的 PG**，`pgid` 是全精度的那个。10.4.4 的 `_prepare_osd_op` 里用的就是 `op->target.actual_pgid`。

### 10.9.6 为什么客户端不需要问 MON

回到任务书那个问题：**客户端为什么不用问 MON「这个对象在哪个 OSD」？**

因为 PG 到 OSD 的映射**完全由 CRUSH 决定，而 CRUSH 是确定性的**。给定（对象名、池属性、CRUSH map、OSD 集合、权重），这个映射是一个**纯函数**，客户端和 OSD 用的是同一套算法。

客户端本地有池的属性、CRUSH map、OSD 集合和权重——全都在 OSDMap 里，所以能自己算出 acting set 和 primary。

**MON 在客户端这里只做两件事**：

| 角色 | 做什么 |
| --- | --- |
| 分发 OSDMap | 把 CRUSH 变化、PG 迁移、池属性变化推给客户端 |
| 名字解析 | 把池名翻译成 pool id |

第 2 件事就是 `RadosClient::lookup_pool`（`src/librados/RadosClient.cc:lookup_pool`），它先查本地缓存，查不到才向 MON 要最新 map。**这是「为了 IO 去问 MON」的唯一入口。**

代价是：**客户端手里的 map 可能过期**。这就是 10.8 那一整套机制存在的原因。

### 10.9.7 客户端自己的 PG 映射缓存

`Objecter` 除了 OSDMap，还有一层自己的 PG 映射缓存。`pg_mapping_t`（`src/osdc/Objecter.h:pg_mapping_t`）：

```cpp
  struct pg_mapping_t {
    epoch_t epoch;
    std::vector<int> up;
    int up_primary;
    std::vector<int> acting;
```
存储结构是 `pool_id → 一串 pg_mapping_t`。**一个池下同一个 PG 会有多条记录，按 epoch 排**。

用它的代码在 `_calc_target`（`src/osdc/Objecter.cc:_map_session`）：

```cpp
  if (!lookup_pg_mapping(actual_pgid, osdmap->get_epoch(), &up, &up_primary,
                         &acting, &acting_primary)) {
    osdmap->pg_to_up_acting_osds(actual_pgid, &up, &up_primary,
                                 &acting, &acting_primary);
    pg_mapping_t pg_mapping(osdmap->get_epoch(),
```
**先查缓存，查不到才从 OSDMap 算，算完写回缓存。**缓存的 key 里带 epoch，所以 map 更新后旧的条目自然失效。

## 10.10 读路径与写路径的差别

### 10.10.1 三个 flag 决定读打到哪个 OSD

| flag | 值 | 含义 |
| --- | --- | --- |
| `CEPH_OSD_FLAG_BALANCE_READS` | `0x0100` | 在副本里**随机挑一个** |
| `CEPH_OSD_FLAG_LOCALIZE_READS` | `0x2000` | 挑**最近的一个**（按 CRUSH 距离） |
| `CEPH_OSD_FLAG_RWORDERED` | `0x4000` | 读要**排在并发写后面**（必须打 primary） |

定义在 `src/include/rados.h:CEPH_OSD_FLAG_EXEC` 和 `src/include/rados.h:CEPH_OSD_FLAG_IGNORE_CACHE`。`LOCALIZE_READS` 后面那行注释是「read from nearby replica, if any」。

### 10.10.2 配置项 `rados_replica_read_policy`

`rados_replica_read_policy`（`src/common/options/global.yaml.in`）的描述：

```
    Policy for determining which OSD in a PG acting set will receive read operations.
    If set to ``default``, each PG's primary OSD will always be used
```

三个取值：

| 取值 | 效果 | 对应 flag |
| --- | --- | --- |
| `default` | 一律打 primary | 无 |
| `balance` | 副本里随机挑 | `CEPH_OSD_FLAG_BALANCE_READS` |
| `localize` | 挑最近的副本 | `CEPH_OSD_FLAG_LOCALIZE_READS` |

默认是 `default`，也就是读全部打 primary。副本读要显式打开。

配置变更由 `Objecter::handle_conf_change`（`src/osdc/Objecter.cc:handle_conf_change`）接住：

```cpp
  if (changed.count("rados_replica_read_policy")) {
    auto read_policy = conf.get_val<std::string>("rados_replica_read_policy");
    if (read_policy == "localize") {
      extra_read_flags = CEPH_OSD_FLAG_LOCALIZE_READS;
    } else if (read_policy == "balance") {
```
`extra_read_flags` 是个 `std::atomic<int>`（`src/osdc/Objecter.h:Objecter`），因为改配置的线程和发 IO 的线程不是同一个。

被跟踪的配置项列表在 `Objecter::get_tracked_keys`（`src/osdc/Objecter.cc:get_tracked_keys`）：

```cpp
  return {
    "crush_location"s,
    "rados_mon_op_timeout"s,
    "rados_osd_op_timeout"s,
    "osd_min_split_replica_read_size"s,
```

### 10.10.3 flag 怎么合并进 op

`Objecter::get_read_flags`（`src/osdc/Objecter.h:prepare_read_op`）：

```cpp
  int get_read_flags(int flags) {
    int ret = flags | global_op_flags |
              extra_read_flags.load(std::memory_order_relaxed) |
              CEPH_OSD_FLAG_READ;

    // If the op is rwordered or a PG op, strip out the balanced and localized
```
1. **四个来源按位或**：`flags`（用户传的）、`global_op_flags`、`extra_read_flags`（配置来的）、`CEPH_OSD_FLAG_READ`。
2. **`RWORDERED` 和 `PGOP` 会把副本读 flag 剥掉**——这两种 op 必须由 primary 处理。
3. `global_op_flags` 由 `Objecter::add_global_op_flags` 设（`Objecter.h:add_global_op_flags`）。

### 10.10.4 选副本的实际代码

真正选 OSD 的代码在 `_calc_target` 尾部（`src/osdc/Objecter.cc:_recalc_linger_op_target`）：

```cpp
    t->used_replica = false;
    if (!(t->flags & CEPH_OSD_FLAG_FORCE_OSD) && (t->flags & (CEPH_OSD_FLAG_BALANCE_READS |
                     CEPH_OSD_FLAG_LOCALIZE_READS)) &&
        !is_write && pi->is_replicated() && t->acting.size() > 1) {
      int osd;
      ceph_assert(is_read && t->acting[0] == acting_primary);
      if (t->flags & CEPH_OSD_FLAG_BALANCE_READS) {
	int p = rand() % t->acting.size();
```
四个前置条件，全部满足才走副本读：

| 条件 | 含义 |
| --- | --- |
| 没设 `FORCE_OSD` | 用户没强制指定 OSD |
| 设了 `BALANCE_READS` 或 `LOCALIZE_READS` | 开了副本读 |
| `!is_write` | **这是读** |
| `pi->is_replicated() && t->acting.size() > 1` | **是复制池，且副本不止一个** |

第四条最关键：**EC 池不走这条路**，`is_replicated()` 为假时副本读由 EC 自己的分片逻辑处理。

`balance` 的实现是 `rand() % t->acting.size()`——**`acting[0]` 是 primary，但随机数照样可能选中它**。

```cpp
	  int locality = osdmap->crush->get_common_ancestor_distance(
		 cct, t->acting[i], crush_location);
```

**`get_common_ancestor_distance` 算的是「客户端和这个 OSD 在 CRUSH 树上最近公共祖先的距离」**。客户端位置来自 `crush_location`（`src/osdc/Objecter.h:Objecter`）。

**为什么写不能打副本？**副本的写入必须由 primary 排序，直接往副本写，版本就可能对不上。

这就是 `RWORDERED` 存在的理由：它表示「这个读要排在并发写之后看」，必须去 primary 拿最新的。

`respects_full()`（`src/osdc/Objecter.h:respects_full`）也说明了哪些 op 认 full 标志：

```cpp
    bool respects_full() const {
      return
	(flags & (CEPH_OSD_FLAG_WRITE | CEPH_OSD_FLAG_RWORDERED)) &&
	!(flags & (CEPH_OSD_FLAG_FULL_TRY | CEPH_OSD_FLAG_FULL_FORCE));
    }
```
**只有写和 RWORDERED 的读认 full 标志**，普通读不认。

### 10.10.5 大读会被拆开：`SplitOp`

超过一定阈值的读会被拆到多个 OSD 上并行执行。配置项 `osd_min_split_replica_read_size`（`global.yaml.in`），阈值常量在 `src/osdc/SplitOp.h:REPLICA_MIN_SPLIT_SIZE`：`REPLICA_MIN_SPLIT_SIZE = 4096`。

```cpp
  static inline constexpr uint64_t REPLICA_MIN_SPLIT_SIZE = 4096;
```

`Objecter::handle_conf_change` 里有断言：

```cpp
    ceph_assert(min_split_replica_read_size >= SplitOp::REPLICA_MIN_SPLIT_SIZE ||
                min_split_replica_read_size == 0);
```
`SplitOp` 的注释（`src/osdc/SplitOp.h:SplitOp`）把设计讲得很清楚：五个步骤，三个关键特性。

| 特性 | 说明 |
| --- | --- |
| 一致性保护 | **所有子操作看到同一个对象版本** |
| 自动回退 | 拆分不划算就退回普通路径 |

**「所有子操作看到同一个对象版本」**是它的核心约束：拆分出去的读必须基于同一个版本，否则拼起来的数据是撕裂的。

注释末尾那句「Currently optimized for read operations, with potential for future write support」也说明了它的边界。

两个实现：`ECSplitOp`（EC 池，按 k+m 分片）和 `ReplicaSplitOp`（复制池，按副本拆）。

### 10.10.6 写路径上的其它差别

| 方面 | 读 | 写 |
| --- | --- | --- |
| 快照 | 可以读任意快照 | **写快照直接 `-EROFS`**（`IoCtxImpl.cc:operate`） |
| 目标 OSD | primary 或副本 | 永远 primary |
| 认 full 标志 | 否 | 是 |
| 可拆并行 | 是（超过阈值） | 否 |
| `FLAG_RWORDERED` | 可以带 | 不适用 |
| 幂等性 | 是 | 否（重试要小心） |

### 10.10.7 客户端发的是「primary 还是副本」

`_prepare_osd_op` 里发给 OSD 的 `MOSDOp` 带的 `spgid` 是 `op->target.actual_pgid`，**完整的 PG 标识**，不是「OSD 编号」。

**OSD 收到消息后自己判断自己是不是 primary**。是 primary 就转发给副本，不是 primary（副本读）就直接服务这个读。

这就是「直接读」（direct read）：客户端直接跟副本 OSD 对话，绕开 primary。`CEPH_OSD_FLAGS_DIRECT_READ`（`src/include/rados.h:CEPH_OSD_FLAGS_DIRECT_READ`）定义了哪些 flag 组合算直接读。

```c
#define CEPH_OSD_FLAGS_DIRECT_READ (CEPH_OSD_FLAG_BALANCE_READS | CEPH_OSD_FLAG_LOCALIZE_READS | CEPH_OSD_FLAG_EC_DIRECT_READ)
```

## 10.11 客户端侧的其它能力

### 10.11.1 omap：对象自己的键值表

omap 是挂在**对象**上的一个小键值表，和对象数据存在同一个 PG 里。

C API 的 omap 写操作（`src/include/rados/librados.h`）：

| API | 干什么 |
| --- | --- |
| `rados_write_op_omap_set` / `_set2` | 批量设置 |
| `rados_write_op_omap_rm_keys` / `_rm_keys2` | 删几个 key |
| `rados_write_op_omap_rm_range2` | 按范围删 |

C API 的 omap 读操作：

| API | 干什么 |
| --- | --- |
| `rados_read_op_omap_get_vals` / `_get_vals2` | 取一批 key 的值 |
| `rados_read_op_omap_get_keys` / `_get_keys2` | 取 key 列表 |
| `rados_read_op_omap_get_vals_by_keys` / `_2` | 按 key 取值 |

这一组 API 全部是「操作构建」式的：它们不直接发 IO，而是往一个 `rados_write_op_t` / `rados_read_op_t` 上挂动作，挂完再一次性提交。

C++ API 在 `src/include/rados/librados.hpp`：

```cpp
    void omap_set(const std::map<std::string, bufferlist> &map);   // :480
    void omap_set_header(const bufferlist &bl);                     // :480
    void omap_clear();                                              // :480
    void omap_rm_keys(const std::set<std::string> &to_rm);          // :480
```
**C++ 侧的 `omap_set` 收 `std::map`，不接受批量数组**，而 C 侧收 `char **keys, char **vals`。

C API 的实现入口在 `src/librados/librados_c.cc:rados_write_op_omap_set`，最终落到 `ObjectOperationImpl::omap_set`。

omap 的服务端实现**不在 `src/librados/` 里**——它是一个 object class（`src/obj_class/`）在 OSD 上跑的。

### 10.11.2 快照

C API 的快照接口（`src/include/rados/librados.h`）：

| API | 实现入口 |
| --- | --- |
| `rados_ioctx_snap_create` | `src/librados/librados_c.cc:rados_ioctx_snap_create` |
| `rados_ioctx_snap_remove` | `src/librados/librados_c.cc:rados_ioctx_snap_remove` |
| `rados_ioctx_snap_rollback` | `src/librados/librados_c.cc:rados_ioctx_snap_rollback` |
| `rados_ioctx_snap_set_read` | `src/librados/librados_c.cc:rados_ioctx_snap_set_read` |

实现入口都在 `src/librados/librados_c.cc`。

快照的语义在客户端这一侧体现为 `IoCtxImpl` 的两个成员
（见 10.3.2）：`snap_seq` 和 `snapc`。
`rados_ioctx_snap_set_read` 把它们写进 `IoCtxImpl`。

**写快照是禁止的**，`IoCtxImpl.cc:operate` 返回 `-EROFS`。自管理快照的 write_ctx 是个例外。

### 10.11.3 watch / notify：对象级别的发布订阅

客户端可以「订阅某个对象的变化」，另一个客户端「通知这个对象」。

C API（`src/include/rados/librados.h`）：

| API | 干什么 |
| --- | --- |
| `rados_watch` | 老版订阅 |
| `rados_watch2` | 新版订阅（带 cookie 和错误回调） |
| `rados_watch3` | 更新版 |

回调类型（`librados.h:rados_watchcb_t`）：

```c
typedef void (*rados_watchcb_t)(uint8_t opcode, uint64_t ver, void *arg);
```

新版还加了错误回调（`librados.h:rados_watcherrcb_t`）：

```c
  typedef void (*rados_watcherrcb_t)(void *pre, uint64_t cookie, int err);
```
**这个错误回调是必需的**：订阅是长连接，OSD 可能重启、PG 可能迁移，客户端必须知道自己的订阅断了。

底层在 `Objecter` 这一侧。
`ObjectOperation` 的 watch 方法（`src/osdc/Objecter.h:ObjectOperation`）：

```cpp
  void watch(uint64_t cookie, __u8 op, uint32_t timeout = 0) {
    OSDOp& osd_op = add_op(CEPH_OSD_OP_WATCH);
    osd_op.op.watch.cookie = cookie;
    osd_op.op.watch.op = op;
```
**watch 也是一个 OSD op**——它跟读写 op 走同一条 `MOSDOp` 通道，但它不会完成，而是长期挂在 OSD 上。

**notify 需要等一个 ack**，所以有 `notify_ack`（`Objecter.h:notify_ack`）。A 发 notify，B 的 watch 回调收到，B 再回一个 ack，A 的 notify op 才完成。

**这个 ack 机制保证 notify 是可靠的**：如果 A 那边断了，B 会拿到错误而不是石沉大海。

列 watcher 走 `CEPH_OSD_OP_LIST_WATCHERS`（`Objecter.h:list_watchers`）。

### 10.11.4 列对象

`ListObjectImpl`（`src/librados/ListObjectImpl.h:ListObjectImpl`）是列表 API 的实现：

```cpp
struct ListObjectImpl {
  std::string nspace;
  std::string oid;
  std::string locator;
  ...
};
```
**它带 `locator`**——因为列出的是「定位器 + 对象名」，一个定位器下可能有多个对象。

迭代器 `NObjectIteratorImpl` 在同一个文件里，
有两个方法值得注意：

```cpp
    /// get current hash position of the iterator, rounded to the current pg
    uint32_t get_pg_hash_position() const;

```
**「rounded to the current pg」**——这跟 10.9.4 的 `ceph_stable_mod` 是同一回事：hash 位置取模到 PG 边界。

C API 的入口在 `src/librados/librados_c.cc:rados_create_cct`。

### 10.11.5 配置项体系

librados 用的是 Ceph 全局的那套配置框架。**`src/common/options/` 下没有一个单独的 `rados.yaml.in`**。

这个目录下的文件按服务对象分：`global` / `osd` / `mon` / `mgr` / `mds` / `mds-client` / `rbd` / `rgw` 等。

`global.yaml.in` 里 `rados_` 前缀的项只有五个：

| 配置项 | 默认值 |
| --- | --- |
| `rados_mon_op_timeout` | `0`（永不超时） |
| `rados_osd_op_timeout` | `0`（永不超时） |
| `rados_replica_read_policy` | `default`（只读 primary） |
| `rados_replica_read_policy_on_objclass` | `false` |
| `rados_tracing` | `false` |

任务书里写的「`src/common/options/*.yaml.in`」在这个树里指的就是 `global.yaml.in` 里那五个 `rados_` 前缀的项，外加 `objecter_` 前缀的四个。

配置项的读写 API 在 `src/librados/librados_c.cc`：`rados_conf_read_file`、`rados_conf_set`（`src/librados/librados_c.cc:rados_conf_set`）、`rados_conf_get`（`src/librados/librados_c.cc:rados_conf_get`）。

**这五个 `rados_` 项是 librados 自己的**。`objecter_` 前缀的四个控制的是 `Objecter` 的内部行为（超时、in-flight 预算、重试），它们对内核客户端同样生效，因为两边共用 `src/osdc/` 的代码。

有几件事**不在** librados 里，容易搞混：

| 东西 | 在哪 | 说明 |
| --- | --- | --- |
| `Filer` | `src/osdc/Filer.h:Filer` | **内核客户端**的文件接口封装，在 RADOS 之上 |
| `Journaler` | `src/osdc/Journaler.h:Journaler` | 内核客户端的日志 |
| `Striper` | `src/osdc/Striper.h:Striper` | 内核客户端的条带化 |

`Filer` / `Journaler` / `Striper` 是**内核客户端**（cephfs 的内核态那侧）在 RADOS 之上的封装。

但它们和 librados **共享 `src/osdc/` 这个目录**，这是读代码时最容易走错的地方。

### 10.11.6 两套客户端的关系

| 层 | 谁用 | 做什么 |
| --- | --- | --- |
| `librados` | 用户程序 | 对象 API |
| `Filer`/`Journaler`/`Striper` | 内核客户端 | 文件 API，底下还是对象 API |
| `Objecter` | 上面两者 | 对象到 OSD 的协议 |

**内核客户端并不走 librados**，它自己建 `Objecter`。`src/client/Client.h` 的成员（`src/client/Client.h:objecter`）就是一个 `Objecter*`。

```cpp
  Messenger *messenger;
  MonClient *monclient;
  Objecter  *objecter;
```
`Client` 的构造（`src/client/Client.h:Client`）也是直接收一个 `Objecter*`：

```cpp
  Client(Messenger *m, MonClient *mc, Objecter *objecter_);
```
还有一个 `StandaloneClient`（`src/client/Client.h:StandaloneClient`），注释写得很清楚：

```
 * Specialization of Client that manages its own Objecter instance
 * and handles init/shutdown of messenger/monclient
```
**两套客户端共用 `src/osdc/` 的 `Objecter`，但各有各的 `Objecter` 实例。**librados 的在 `RadosClient` 里，内核客户端的在 `Client` 里。

## 10.12 `neorados`：新一代客户端库

### 10.12.1 树里有，但只占很小一块

**`src/neorados/` 在本树里存在**。目录内容：

```
src/neorados/
├── CMakeLists.txt
├── RADOS.cc
├── RADOSImpl.cc
├── RADOSImpl.h
└── cls/
```
公开头文件在 `src/include/neorados/RADOS.hpp`（1900 多行），不在 `src/neorados/` 里。

这跟 librados 的布局一致：`src/include/rados/librados.hpp` 是公开头。

### 10.12.2 两条构建路径

`neorados::RADOS`（`src/include/neorados/RADOS.hpp:RADOS`）有两条造法。

**第一条：自己建一整套。** 用 `Builder`（`src/include/neorados/RADOS.hpp:Builder`）：

```cpp
  class Builder {
    std::optional<std::string> conf_files;
    std::optional<std::string> cluster;
    std::optional<std::string> name;
    std::optional<std::string> objecter_admin_socket_name;
    std::vector<std::pair<std::string, std::string>> configs;
    bool no_default_conf = false;
```
配置项有：conf 文件、集群名、客户端名、admin socket 名、额外的配置项键值对。

`build()`（`src/include/neorados/RADOS.hpp:build`）的签名是：

```cpp
    auto build(boost::asio::io_context& ioctx, CompletionToken&& token) {
```
**它返回的是一个 completion token，不是一个对象。**这是 neorados 和 librados 最大的 API 差别。

`RADOS::make_with_cct_`（`src/neorados/RADOS.cc:make_with_cct_`）：

```cpp
  try {
    auto r = std::make_shared<detail::NeoClient>(std::make_unique<detail::RADOS>(
        ioctx, std::move(cct), objecter_admin_socket_name));
    r->objecter->wait_for_osd_map([c = std::move(c),
                                   r = std::move(r)]() mutable {
      asio::dispatch(
          asio::append(std::move(c), bs::error_code{}, RADOS{std::move(r)}));
    });
  } catch (const bs::system_error& err) {
```
**构造完成的标志是「拿到第一版 OSDMap」。**即使 neorados 也得等 map。

**第二条：套在一个已有的 librados 客户端上。**
`RADOS::make_with_librados`（`src/include/neorados/RADOS.hpp:make_with_librados`）：

```cpp
  static RADOS make_with_librados(librados::Rados& rados);
```

实现只有一行（`src/neorados/RADOS.cc:make_with_librados`）：

```cpp
RADOS RADOS::make_with_librados(librados::Rados& rados) {
  return RADOS{std::make_shared<detail::RadosClient>(rados.client)};
}
```

### 10.12.3 内部有两套 detail

`src/neorados/RADOSImpl.h` 里有**两个名字很接近的类**：

| 类 | 位置 | 干什么 |
| --- | --- | --- |
| `neorados::detail::RADOS` | `RADOSImpl.h:RADOS` | **自己一整套**的那个（自带 Messenger/MonClient/MgrClient/Objecter） |
| `neorados::detail::RadosClient` | `RADOSImpl.h:RadosClient` | **套在 librados 上**的那个 |

`detail::RADOS`（`RADOSImpl.h:RADOS`）是个 `Dispatcher`：**它自带 `Objecter`**——跟内核客户端一个路子，不走 librados。

```cpp
class RADOS : public Dispatcher {
  friend ::neorados::RADOS;
  friend NeoClient;

  boost::asio::io_context& ioctx;
  ceph::intrusive_ptr<CephContext> cct;

```
自己建 `Objecter`，不走 librados。

`detail::RadosClient`（`RADOSImpl.h:RadosClient`）反过来：

```cpp
class RadosClient : public Client {
public:
  RadosClient(librados::RadosClient* rados_client)
    : Client(rados_client->poolctx, {rados_client->cct},
             rados_client->monclient, rados_client->objecter),
      rados_client(rados_client) {
  }

```
**它借用 librados 的 `RadosClient` 的四个部件**：`poolctx`（线程池）、`cct`、`monclient`、`objecter`。

基类 `Client`（`RADOSImpl.h:Client`）把这些统一起来：

```cpp
class Client : public std::enable_shared_from_this<Client> {
public:
  Client(boost::asio::io_context& ioctx,
         ceph::intrusive_ptr<CephContext> cct,
         MonClient& monclient, Objecter* objecter)
```
**`Client` 是两条路径的公共抽象**，`detail::RADOS` 那一侧靠 `NeoClient`（`RADOSImpl.h:NeoClient`）实现。

### 10.12.4 API 形状的差别

| 方面 | librados | neorados |
| --- | --- | --- |
| 错误 | `int`（负 errno） | `boost::system::error_code` |
| 构造 | 同步返回 | **异步**，返回 completion token |
| IO | 同步函数 + 回调两套 | **只有异步** |
| 线程池 | 自己有（`poolctx`） | **用调用方给的 `io_context`** |
| 版本 | `LIBRADOS_VERSION_CODE` | `RADOS::version()` → `{0, 0, 1}` |

`RADOS::version()`（`src/include/neorados/RADOS.hpp:version`）：

```cpp
  static constexpr std::tuple<uint32_t, uint32_t, uint32_t> version() {
    return {0, 0, 1};
  }
```
**版本号是 0.0.1**——这跟 librados 的 `LIBRADOS_VERSION_CODE`（`src/include/rados/librados.h:LIBRADOS_VERSION_CODE`）不是一个东西。

neorados 的类清单（`src/include/neorados/RADOS.hpp`）：

| 类 | 定义 |
| --- | --- |
| `Object` | `src/include/neorados/RADOS.hpp:Object` |
| `IOContext` | `src/include/neorados/RADOS.hpp:IOContext` |
| `Op` | `src/include/neorados/RADOS.hpp:Op` |
| `ReadOp` | `src/include/neorados/RADOS.hpp:ReadOp` |

`ReadOp` 和 `WriteOp` 都是 `Op` 的子类，**这跟 librados 的 `ObjectOperation` 是一个对应关系**。

`neorados::errc` 有自己的 `boost::system` 特化（枚举在 `src/include/neorados/RADOS.hpp:error_category`）。

### 10.12.5 状态

**neorados 目前是这个树里最不成熟的一块。**

几个可以观察到的信号：

1. `src/neorados/` 只有四个源文件，而 librados 有十几个。
2. `version()` 是 0.0.1。
3. 只有一个测试文件。

**它和 librados 的关系不是「取代」，而是「并存」**：`make_with_librados` 这个接口本身就说明了这一点。

### 10.12.6 什么时候该用哪个

| 场景 | 选哪个 |
| --- | --- |
| 已有 C 代码，要最小改动 | librados |
| 要写 C++，想用协程/异步 | neorados |
| 需要完整的 object class 支持 | librados |
| 需要 `std::error_code` 而不是 `int` | neorados |
| 已经在用 librados，想加协程 | neorados + `make_with_librados` |

**但这一章要提醒一句**：neorados 的文档和示例在 Ceph 仓库里很少，`src/include/neorados/RADOS.hpp` 的注释是主要的文档来源。

## 10.13 动手

### 10.13.1 一个最小可编译可运行的 C 程序

下面这个程序只用 C API，做四件事：建连接、建 ioctx、写一个对象、读回来。

```c
/* miniobj.c —— librados 最小示例 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <rados/librados.h>

#define POOL   "demo"
#define OID    "hello"
#define NS     "librados-ch10"

static void die(const char *what, int r)
{
  fprintf(stderr, "%s failed: %d (%s)\n", what, r, strerror(-r));
  exit(1);
}

int main(void)
{
  rados_t cluster;
  rados_ioctx_t io;
  int r;
  char buf[64];

  r = rados_create(&cluster, "ch10-demo");
  if (r < 0) die("rados_create", r);

  r = rados_conf_read_file(cluster, "/etc/ceph/ceph.conf");
  if (r < 0) die("rados_conf_read_file", r);

  r = rados_connect(cluster);
  if (r < 0) die("rados_connect", r);

  r = rados_ioctx_create(cluster, POOL, &io);
  if (r < 0) die("rados_ioctx_create", r);

  /* rados_ioctx_set_namespace 返回 void，没有错误码可查 */
  rados_ioctx_set_namespace(io, NS);

  r = rados_write(io, OID, "hello librados", 13, 0);
  if (r < 0) die("rados_write", r);
  printf("wrote %d bytes\n", r);

  memset(buf, 0, sizeof(buf));
  r = rados_read(io, OID, buf, sizeof(buf), 0);
  if (r < 0) die("rados_read", r);
  printf("read %d bytes: %s\n", r, buf);

  rados_ioctx_destroy(io);
  rados_shutdown(cluster);
  return 0;
}
```

编译与运行：

```bash
gcc -Wall -Wextra -o miniobj miniobj.c -lrados   # 或 $(pkg-config --cflags --libs librados)
./miniobj
```

这段代码在 v22 头上用 `gcc -Wall -Wextra` 编过，**零 warning**。跑起来需要一台真的 Ceph 集群；没有集群时它会在 `rados_conf_read_file` 那一步以 `-ENOENT` 退出，错误路径本身就是代码的一部分。

**需要先有一个叫 `demo` 的池**：`ceph osd pool create demo 8 8`。

每个返回值都要检查——librados 的约定是**负 errno**（10.6.1），所以 `strerror(-r)` 才是对的。

把 `NS` 改成空串再跑一次，同一个对象名会落到**不同的 PG**（按 10.9.2 的算法）。

### 10.13.2 GDB 断点表

按「一次写的完整调用链」排列，每一行都能直接 `break`：

| 断点 | 位置 | 看什么 |
| --- | --- | --- |
| `rados_write` | `src/librados/librados_c.cc:rados_write` | C API 入口，`len > UINT_MAX/2` 的检查 |
| `librados::IoCtxImpl::write` | `src/librados/IoCtxImpl.cc:write` | 局部 `ObjectOperation` 怎么攒出来的 |
| `librados::IoCtxImpl::operate` | `src/librados/IoCtxImpl.cc:operate` | 快照检查、`C_SafeCond` 的创建 |
| `librados::IoCtxImpl::operate_read` | `src/librados/IoCtxImpl.cc:operate_read` | 读路径的对应位置 |
| `librados::IoCtxImpl::aio_operate` | `src/librados/IoCtxImpl.cc:aio_operate` | 异步路径的入口 |
| `librados::IoCtxImpl::C_aio_Complete::finish` | `src/librados/IoCtxImpl.cc:C_aio_Complete` | 异步路径的落点 |
| `Objecter::prepare_mutate_op` | `src/osdc/Objecter.h:ObjectOperation` | `ObjectOperation` → `Objecter::Op` |

看 map 和定位的断点：

| 断点 | 位置 | 看什么 |
| --- | --- | --- |
| `Objecter::handle_osd_map` | `src/osdc/Objecter.cc:handle_osd_map` | 新 map 到达 |
| `Objecter::_scan_requests` | `src/osdc/Objecter.cc:_scan_requests` | 在途 op 逐个重算目标 |

**在 `_calc_target` 里最值得看的三个变量**：

```gdb
(gdb) print op->target.base_oloc
(gdb) print op->target.pgid
(gdb) print op->target.actual_pgid
(gdb) print op->target.osd
```
`base_oloc` 是用户给的定位器，`pgid` 是全精度的那个，`actual_pgid` 才是真正发出去的，`osd` 是最终落点。

`ceph_stable_mod`（`src/include/rados.h:ceph_stable_mod`）是 `static inline`，没有外部符号，在 gdb 里要直接看它的入参。

### 10.13.3 源码阅读顺序

| 步 | 读哪里 | 重点 |
| --- | --- | --- |
| 1 | `src/include/rados/librados.h` | 哪些是 opaque handle、哪些返回负 errno |
| 2 | `src/librados/librados_c.cc` 的 `rados_write`（`src/librados/librados_c.cc:rados_write`）、`rados_read`（`src/librados/librados_c.cc:rados_read`） | C API 的全部套路：tracepoint、errno 检查、类型转换 |
| 3 | `src/librados/IoCtxImpl.cc` 的 `write`（`src/librados/IoCtxImpl.cc:write`）、`operate`（`src/librados/IoCtxImpl.cc:operate`） | **同步等待**是怎么实现的 |
| 4 | 同文件的 `aio_operate`（`src/librados/IoCtxImpl.cc:aio_operate`）、`C_aio_Complete::finish`（`src/librados/IoCtxImpl.cc:C_aio_Complete`）+ `AioCompletionImpl.h` | **同步和异步的差别到这里就清楚了** |

### 10.13.4 真实存在的测试文件

`src/librados/test/` **在这个树里不存在**，测试在 `src/test/librados/`。

| 主题 | 文件 | 值得看的测试 |
| --- | --- | --- |
| 基础 IO | `src/test/librados/io.cc` | `SimpleWrite`（`src/test/librados/io.cc:SimpleWrite`）、`TooBig`（`src/test/librados/io.cc:TooBig`）、`ReadTimeout`（`src/test/librados/io.cc:ReadTimeout`）、`RoundTrip`（`src/test/librados/io.cc:RoundTrip`） |
| 异步 IO | `src/test/librados/aio.cc` | `SimpleWrite`（`src/test/librados/aio.cc:SimpleWrite`）、`WaitForSafe`（`src/test/librados/aio.cc:WaitForSafe`）、`RoundTrip`（`src/test/librados/aio.cc:RoundTrip`） |
| 异步 IO（C++） | `src/test/librados/aio_cxx.cc` | 60 个测试宏（57 个 `TEST` + 3 个 `TEST_P`） |
| omap | `src/test/librados/omap_cxx.cc` | `OmapSetAndWrite`（`src/test/librados/omap_cxx.cc:OmapSetAndWrite`）、`OmapGetVals`（`src/test/librados/omap_cxx.cc:OmapGetVals`）、`OmapGetKeys`（`src/test/librados/omap_cxx.cc:OmapGetKeys`）、`OmapCmp`（`src/test/librados/omap_cxx.cc:OmapCmp`） |

公共脚手架：

| 文件 | 干什么 |
| --- | --- |
| `src/test/librados/test.h` | 测试用的公共声明 |

`src/test/librados/test.cc` 里的 `create_pool` 值得读一遍，它是「怎么在测试里造一个可用的池」的样板。

```cpp
std::string create_pool(const std::string &pool_name, rados_t *cluster) {
  int ret = rados_pool_create(*cluster, pool_name.c_str());
  ...
  ret = rados_ioctx_create(*cluster, pool_name.c_str(), &ioctx);
```
最后那句 `rados_application_enable(ioctx, "rados", 1)` 容易被忽略：**测试池要显式打开 rados application**。

neorados 的测试只有一个文件：`src/test/neorados/test_neorados.cc`。

### 10.13.5 用测试当文档

上面的测试**每个都是一段可运行的说明书**。测试里有断言，断言就是规格说明。

比如 `src/test/librados/io.cc` 的 `ReadTimeout`：它把 `rados_osd_op_timeout` 配成 1 秒，然后检查超时返回后用户缓冲区的状态。

```cpp
    ASSERT_EQ(0, rados_conf_set(cluster, "rados_osd_op_timeout", "1"));
    ASSERT_EQ(0, rados_conf_set(cluster, "ms_inject_internal_delays", "2"));
    ...
```
这个测试还演示了一件容易踩坑的事：超时返回之后，用户缓冲区**可能已经被部分改写**。

超时的语义在 10.7.2 讲过：**读超时之后，那个 buffer 的内容不可信**。这条测试把它钉死了。

推荐三个起手测试：

| 顺序 | 测试 | 能验证本章的哪几节 |
| --- | --- | --- |
| 1 | `io.cc` `SimpleWrite` | 10.4（一次写的调用链）、10.9（对象定位） |
| 2 | `aio.cc` `SimpleWrite` | 10.5（同步 vs 异步） |

## 10.14 小结

1. **librados 有五层，公开头文件只有两个。**`src/include/rados/librados.h`（C）和 `src/include/rados/librados.hpp`（C++），往下是 `IoCtxImpl` → `RadosClient` → `Objecter`。

2. **同步和异步共用同一套 Objecter 逻辑，差别只在 `onfinish` 装的是谁。**同步装 `C_SafeCond`（阻塞在 `IoCtxImpl.cc:operate` 的 `cond.wait`），异步装 `C_aio_Complete`（回调走 `finish_strand`）。

3. **两套错误码体系并行，转换点是 `from_code` 和 `osdcode`。**对外是负 errno，内部是 `osdc_errc` + `boost::system::error_code`。

4. **超时是一个绝对 deadline，不是每次尝试重置的计时器。**`rados_osd_op_timeout` 默认 **0**（永不超时），定时器捕获的是 tid。

5. **客户端自己解一份完整 OSDMap，map 变了就重算在途 op。**`handle_osd_map`（`src/osdc/Objecter.cc:handle_osd_map`）优先用增量，漏过 map 就全部重发。

6. **客户端不需要问 MON 对象在哪个 OSD。**PG → OSD 的映射是 CRUSH 决定的纯函数，客户端手里有 CRUSH map 和池属性。

7. **读和写的目标 OSD 选择规则不同。**写永远打 primary；读可以打副本，但要 `pi->is_replicated()` 且副本数大于 1。

8. **`src/librados/librados_tp.cc` 里没有线程池。**全文 9 行，只定义 LTTng 探针。线程池是 `RadosClient::poolctx`。

## 10.15 v22 对照表

| 老文章里通常这么写 | v22（本树）实际是 |
| --- | --- |
| `osd_op_timeout` 控制 OSD 操作超时 | **没有这个配置项**。真实的是 `rados_osd_op_timeout`（`global.yaml.in`），**默认 0 = 永不超时** |
| `osd_op_retry` 控制重试 | **没有这个配置项**。重试是三条代码路径（`Objecter.cc:handle_osd_backoff` / `Objecter.cc:complete_op_reply` / `Objecter.cc:list_nobjects_seek`），不是开关 |
| `librados_tp.cc` 是 librados 的线程池 | **不是**。全文 9 行，只定义 LTTng 探针。线程池是 `RadosClient::poolctx`，由 `librados_thread_count` 控制（默认 2，`global.yaml.in`） |
| 公开头文件是 `include/rados/librados_c.h` 和 `librados.h` | **只有 `librados.h` 和 `librados.hpp`**。`src/include/rados/librados_c.h` 不存在；`src/librados/librados_c.h` 是内部头 |
| `osdc_errc` 在 `src/common/error_code.h` | 在 **`src/osdc/error_code.h`**（枚举 `src/osdc/error_code.h:osdc_errc`，特化 `src/osdc/error_code.h:is_error_code_enum`）。`src/common/error_code.h` 是另一套 |
| `osdcode()` 在 `src/common/error_code.h` | 在 **`src/osdc/Objecter.cc:osdcode`** |
| OSD 侧错误类别是 `osdc_category()` | 是 **`osd_category()`**，在 `src/osd/error_code.h:osd_category`。两个类别分工不同 |
| `librados` 有独立的 `rados.yaml.in` | **没有这个文件**。客户端配置项混在 `global.yaml.in` 里，`rados_` 前缀的只有五个（都在 `global.yaml.in`） |
| `rados_replica_read_policy` 默认是 balance 或随机 | **默认 `default`**，即读一律打 primary（`global.yaml.in`）。副本读要显式打开 |
| 超时定时器捕获 op 指针 | **捕获 tid**（`Objecter.cc:_maybe_arm_op_timeout`）。重投路径清掉 `op->tid`，靠重挂定时器来续命，deadline 本身不变 |
| 重试一律换新 tid | **三条路径里只有两条换**。`objecter_retry_writes_after_first_reply`（`Objecter.cc:handle_osd_op_reply`）保留 tid |
| `librados::IoCtx::operate` 收 `ObjectOperation*` | 收的是 **`ObjectWriteOperation*`**（`librados_cxx.cc:operate`） |
| `librados` 有 `src/librados/test/` 目录 | **没有**。测试在 **`src/test/librados/`**（42 个 `.cc` + 9 个头文件） |
| `rados_aio_wait_for_safe` 等到副本都确认 | **`AioCompletionImpl::wait_for_safe()` 直接 `return wait_for_complete()`**（`AioCompletionImpl.h:wait_for_safe`），这一版 safe 已退化成 complete |
| `Context::complete` 同时传出错码和 error_code | **`Context*` 分支只传 int**（`Objecter.h:complete`），`error_code` 被丢掉。走 `fu2::unique_function` 才拿得到完整 error_code |
| 客户端要问 MON 才知道对象在哪个 OSD | **不用问**。客户端自己解 OSDMap 并按 CRUSH 算；MON 只推 map 和解析池名 |
| 命名空间不影响对象位置 | **影响**。它和对象名用 `'\037'` 拼起来一起 hash（`osd_types.cc`） |
| 命名空间和对象名直接拼接 | **中间有 `'\037'` 分隔符**，防止 `a`+`bc` 与 `ab`+`c` 撞车 |
| librados 的 `write` 返回写入的字节数 | **返回 0**。读才返回字节数（`librados_c.cc:rados_write` vs `librados_c.cc:rados_read`） |
| `neorados` 取代了 `librados` | **并存**。`neorados::RADOS::version()` 是 `{0, 0, 1}`（`RADOS.hpp:version`），并提供 `make_with_librados`（`RADOS.hpp:make_with_librados`）让人渐进迁移 |
| `neorados` 是纯异步、不能复用 librados 的连接 | **能复用**。`detail::RadosClient`（`RADOSImpl.h:RadosClient`）直接借用 librados 的 `poolctx` / `cct` / `monclient` / `objecter` |
| `rados_write_op_omap_set` 收数组 | C API 收 `char **keys, char **vals`；**C++ 的 `ObjectOperation::omap_set` 收 `std::map`**（`librados.hpp:omap_set`） |
| `rados_ioctx_get_object_hash_position` / `rados_ioctx_get_pg_hash_position` | **这两个函数不存在**。真实的是 `rados_objects_list_get_pg_hash_position`（`librados.h:rados_objects_list_get_pg_hash_position`）和 `rados_nobjects_list_get_pg_hash_position`（`librados.h:rados_nobjects_list_get_pg_hash_position`） |
| `rados_connect` 的实现在 `RadosClient.cc` | 在 **`src/librados/librados_c.cc:rados_connect`**（`RadosClient.cc` 里是 `RadosClient::connect`） |
| `_recalc_op_target()` 是一个函数 | **不存在这个函数**。树里只有 `enum recalc_op_target_result`（`Objecter.h:recalc_op_target_result`）和 `Objecter::_recalc_linger_op_target`（`Objecter.cc:_recalc_linger_op_target`） |
| `set_retry_attempt` 在 `_prepare_osd_op` 的开头 | 在 **`Objecter.cc:_send_op`**（`_prepare_osd_op` 从 `Objecter.cc:_prepare_osd_op` 开始） |
| 内核客户端走 librados | **不走**。`src/client/Client.h:objecter` 自带一个 `Objecter`，与 librados 各有一份实例，共用 `src/osdc/` 的代码 |
| 读超时后用户的 buffer 一定没被动过 | **不一定**。`src/test/librados/io.cc` 的 `ReadTimeout` 专门验证了「返回之后缓冲区又被改了」 |

## 10.16 继续往下读

### 10.16.1 本章留下的三条线索

**线索一：客户端这一侧只有 `Objecter` 一个大管家。**`src/osdc/` 里的 `Filer`、`Journaler`、`Striper` 都不是 librados 的东西。

**线索二：`src/osdc/` 是 Ceph 客户端侧的公共层。**librados、neorados、内核客户端三套客户端共用这里的 `Objecter`、`SplitOp`、`error_code`。

**线索三：客户端的三个「本地决策」值得单独盯。**
这三处都不问 MON，靠本地状态决定：

| 决策 | 在哪 | 依据 |
| --- | --- | --- |
| 算 PG 和目标 OSD | `Objecter.cc:_calc_target` | 本地 OSDMap + CRUSH |
| 读打 primary 还是副本 | `Objecter.cc:Objecter` | `rados_replica_read_policy` |
| 这个 op 要不要重发 | `Objecter.cc:_scan_requests` | 新旧 OSDMap 的差异 |

**这三个决策合起来，就是「客户端为什么不用问 MON」的完整答案。**

### 10.16.2 下一章会接上什么

第 09 章讲完 Messenger，本章讲完客户端库这一侧，第 11 章会讲 RADOS 之上的两层封装：CephFS 与 RGW。

### 10.16.3 延伸阅读

| 主题 | 去哪读 |
| --- | --- |
| 一次写请求的完整链路 | [01 整体架构与一次写请求的完整链路](../../L2-architecture/learning-path/01-整体架构与一次写请求的完整链路.md) |
| 消息怎么在机器之间跑 | [09 Messenger 消息怎么在机器之间跑](./09-Messenger消息怎么在机器之间跑.md) |
| RADOS 对象的四个部分 | [08 RADOS 对象语义](../../L3-object-semantics/learning-path/08-RADOS对象语义.md) |
| 全景与学习顺序 | [Ceph 源码学习之路](../../L1-getting-started/ceph源码学习之路.md) |

---

上一章：[09 Messenger 消息怎么在机器之间跑](./09-Messenger消息怎么在机器之间跑.md)

下一章：[11 CephFS 与 RGW](../../L4-applications/learning-path/11-CephFS与RGW.md)
