---
description: "对象类框架怎么给一个对象加上行为？本章拆开 cls_hello、cls_cas、cls_rbd 三个真实类，讲清 .so 怎么被装载、方法怎么注册、一次 CALL 怎么进到 OSD 里、事务边界画在哪；再讲 msgr2、crimson、kv/blk、neorados 各自在替换什么。"
---

# objclass / cls 与新架构

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：对象类框架的装载路径（`.so` 文件名、白名单、依赖、`dlopen`）、注册路径（`CLS_NAME`/`CLS_INIT`、RD/WR/PROMOTE 三个 flag、`cls_traits.hpp` 的类型化方法表）、调用路径（`CEPH_OSD_OP_CALL` 从客户端到 `method->exec`）、class 能看到的 API 全景（`src/osd/objclass.cc` 的 40 个胶水函数）、事务边界、gather 机制、`cls_hello`/`cls_cas`/`cls_rbd` 三个真实类逐行读透、`cls_*_ops.h` 的版本化编码约定，以及新架构方向（msgr2、crimson、kv/blk、neorados）各自替换掉了什么，最后给一份 v22 对照表。 | 2026-12-01 |

> 前面十一章讲的都是「Ceph 已经有的东西怎么工作」。这一章换两个方向：
>
> **第一个方向是往外长。** RADOS 只承诺「一个对象有数据、有 xattr、有 omap」，
> 可 `rbd` 需要在对象上挂一整套元数据，`rgw` 需要原子地改多个对象，
> CephFS 需要在目录上做分布式锁。这些都不该塞进 RADOS 的核心语义里，
> 于是 Ceph 在 OSD 里开了一扇门：**对象类（object class）**——
> 编译成 `.so` 的插件，被 OSD `dlopen` 进来，在对象的读写路径上执行。
>
> **第二个方向是换地基。** v22 里同时长着几样新东西：
> seastar 写的 crimson OSD、异步消息框架写出来的 msgr2、
> 从 BlueStore 里抽出来的 `kv` 和 `blk`、还有一套全新的客户端 API `neorados`。
> 它们各自要替换掉一段老代码，但都还没替换完。
>
> 读完你应该能回答：
> 1. 一个类从磁盘上的 `.so` 到能被 OSD 调用，中间经过哪几步？
> 2. `osd_class_load_list` 和 `osd_class_default_list` 有什么区别？
> 3. 客户端是怎么指定「调哪个类的哪个方法」的？这些信息在报文里占几个字节？
> 4. class 方法返回什么，客户端能看到什么？为什么写方法成功时必须返回 0 且不留输出？
> 5. RD / WR / PROMOTE 三个 flag 分别管什么？违反了会怎样？
> 6. class 里的写操作，什么时候才真正落盘？
> 7. `cls_cas` 到底解决什么问题？为什么它需要「读多个对象再一起决定」的能力？
> 8. v22 里 `msgr2`、`crimson`、`kv`、`blk`、`neorados` 各自在替换哪一块老代码？

本文所有行号基于 `/work/cwork/ceph`（`v22.0.0` 标签，
commit `90b50e9b879`，2026-10-28）。

## 12.1 先看全景

### 12.1.1 一句话定义

对象类是一个**跑在 OSD 进程里的插件**，它能：

- 拦截对某个对象的操作（`CEPH_OSD_OP_CALL`）；
- 在 OSD 的事务上下文里读写对象的数据、xattr、omap；
- 发起新的子操作，甚至调用别的类的方法；
- 整个过程落在**一次 PG 事务**里，要么全成，要么全不成。

它不能做的事也很明确：它不能绕过 PG 直接访问存储层，不能跨 PG 操作对象
（除非走 gather），不能在事务外提交数据。

### 12.1.2 一次 CALL 的完整链路

```mermaid
flowchart TD
    C["客户端 librados"] --> O["OSD 收到 CEPH_OSD_OP_CALL"]
    O --> H["ClassHandler::open_class"]
    H --> M["ClassData::get_method"]
    M --> E["method->exec"]
    E --> G["cls_cxx_xxx 胶水函数"]
    G --> B["PG 事务 / BlueStore"]
```

对应到代码，七个位置：

| 步骤 | 位置 | 说明 |
| --- | --- | --- |
| 客户端拼报文 | `src/osdc/Objecter.h:call` | `call(cname, method, indata)` 填 `CEPH_OSD_OP_CALL` |
| 报文里的类名 | `src/include/rados.h:ceph_osd_op` | `op.cls` 里三个 `__u8` + 一个 `__le32` |
| OSD 校验并预热 | `src/osd/osd_op_util.cc:set_from_op` | `OpInfo::set_from_op()` 提前把类打开、方法标志取出来 |
| 找到类 | `src/osd/ClassHandler.h:open_class` | `open_class()` |
| 找到方法 | `src/osd/ClassHandler.h:get_method` | `get_method()` |
| 真正调用 | `src/osd/PrimaryLogPG.cc:do_osd_ops` | `method->exec(...)` |
| class 能用的 API | `src/osd/objclass.cc` | 787 行，40 个胶水函数 |

### 12.1.3 三条线索

读完这一章，你应该把这三件事串起来：

1. **装载**是一个纯粹的插件机制：`dlopen` 一个 `.so`，读它的导出符号，
   调它的初始化函数，把方法表填进来。OSD 本身不知道也不关心这个类做什么。
2. **调用**是一条穿过 PG 事务的路径。class 的写操作和普通写操作
   落在**同一个事务**里，这是它原子性的来源。
3. **新架构**是在把这套插件机制连同它周围的一切重新写一遍：
   crimson 重写 OSD，msgr2 重写消息层，`kv`/`blk` 从 BlueStore 里抽出公共层，
   `neorados` 重写客户端 API，顺便把对象类的调用方式也类型化了。

## 12.2 装载：`.so` 怎么被拉进 OSD

### 12.2.1 类名怎么变成文件名

Ceph 约定：类名叫 `cas`，磁盘上的文件就叫 `libcls_cas.so`。这个约定写在
`src/osd/ClassHandler.cc:CLS_PREFIX`：

```cpp
#define CLS_PREFIX "libcls_"
```

拼路径的代码在 `src/osd/ClassHandler.cc:_load_class`：

```cpp
    snprintf(fname, sizeof(fname), "%s/" CLS_PREFIX "%s" CLS_SUFFIX,
	     cct->_conf->osd_class_dir.c_str(),
	     cls->name.c_str());
```

于是 `osd_class_dir` + `libcls_cas.so`。`osd_class_dir` 的默认值是
`{libdir}/rados-classes`（`src/common/options/osd.yaml.in`）：

```yaml
- name: osd_class_dir
  type: str
  level: advanced
  default: @CMAKE_INSTALL_FULL_LIBDIR@/rados-classes
  fmt_desc: The class path for RADOS class plug-ins.
```

`CLS_SUFFIX` 在同一个文件里定义，是 `.so`。所以类名 `cas`、
类名 `rbd`、类名 `rgw_gc`，对应的文件名分别是
`libcls_cas.so`、`libcls_rbd.so`、`libcls_rgw_gc.so`。

### 12.2.2 两个白名单

`ClassHandler` 里有两张白名单，作用完全不同：

| 配置项 | 作用 | 判定函数 |
| --- | --- | --- |
| `osd_class_load_list` | 决定一个类**能不能被加载** | `in_class_list(cname, ...)` |
| `osd_class_default_list` | 决定一个类**能不能被客户端调用** | 同上，结果存进 `ClassData::allowed` |

默认值一样（`src/common/options/osd.yaml.in`）：

```yaml
- name: osd_class_load_list
  default: cephfs hello journal lock log numops otp rbd refcount rgw rgw_gc timeindex
    user version cas cmpomap queue 2pc_queue fifo sem_set
- name: osd_class_default_list
  default: cephfs hello journal lock log numops otp rbd refcount rgw rgw_gc timeindex
    user version cas cmpomap queue 2pc_queue fifo sem_set
```

注意这两张表里**没有** `lua`、`sdk`。这意味着在默认配置下：

- `libcls_lua.so` 文件在磁盘上，但 OSD 拒绝加载它；
- `libcls_sdk.so` 同理。

要启用它们，得改配置：

```
[osd]
osd_class_load_list = *
osd_class_default_list = *
```

`*` 是通配。判定逻辑在 `src/osd/ClassHandler.cc:in_class_list`：

```cpp
bool ClassHandler::in_class_list(const std::string& cname,
    const std::string& list)
{
  std::istringstream ss(list);
  ...
  const std::vector<std::string> targets{cname, "*"};
  auto it = std::find_first_of(begin, end, targets.begin(), targets.end());
  return it != end;
}
```

白名单是**空白分隔**的一串名字，不是逗号分隔。这是个容易踩的坑。

`allowed` 这个标记在 `_get_class()` 里被算出来（`src/osd/ClassHandler.cc:_get_class`）：

```cpp
    cls->allowed = in_class_list(cname, cct->_conf->osd_class_default_list);
```

它最终会一路传到 op 的属性里：`osd_op_util.cc:set_from_op` 那行
`add_class(std::move(cname), std::move(mname), is_read, is_write, cls->allowed)`。
也就是说，**类名和方法名会跟着 op 一直传到 replication 层**，
下游据此知道「这个 op 走了哪个类」。

### 12.2.3 `dlopen` 与依赖

真正的装载在 `ClassHandler::_load_class()`（`src/osd/ClassHandler.cc:_load_class`）。
关键几步：

1. 拼出文件名，`dlopen(fname, RTLD_NOW)`（`src/osd/ClassHandler.cc:_load_class`）。
2. 找 `class_deps` 符号：

```cpp
    cls_deps = (cls_deps_t *(*)())dlsym(cls->handle, "class_deps");
```

`cls_deps_t` 的定义在 `src/objclass/objclass.h:cls_deps_t`：

```cpp
typedef struct {
	const char *name;
	const char *ver;
} cls_deps_t;
```

它是一个**以 `{NULL, NULL}` 结尾的数组**，每个元素声明一个依赖的类名。
如果有依赖，OSD 会递归地把依赖也加载进来；任何一个依赖加载失败，
当前类的状态就被置成 `CLASS_MISSING_DEPS`（`src/osd/ClassHandler.cc:_load_class`）。

3. 找 `__cls_init` 符号并调用（`src/osd/ClassHandler.cc:_load_class`）：

```cpp
  void (*cls_init)() = (void (*)())dlsym(cls->handle, "__cls_init");
  if (cls_init) {
    cls->status = ClassData::CLASS_INITIALIZING;
    cls_init();
  }
```

`__cls_init` 就是 `CLS_INIT(name)` 宏展开出来的东西（见 12.3.1）。
**注意它是在 `dlopen` 之后立刻调用的**，也就是类一装载就注册方法，
不需要等到第一次有人调用它。

### 12.2.4 启动时全量加载

OSD 启动时会把 `osd_class_dir` 整个目录扫一遍（`ClassHandler::open_all_classes()`，
`src/osd/ClassHandler.cc:open_all_classes`）：

```cpp
  DIR *dir = ::opendir(cct->_conf->osd_class_dir.c_str());
  ...
  while ((pde = ::readdir(dir))) {
    if (pde->d_name[0] == '.')
      continue;
    if (strlen(pde->d_name) > sizeof(CLS_PREFIX) - 1 + sizeof(CLS_SUFFIX) - 1 &&
	strncmp(pde->d_name, CLS_PREFIX, sizeof(CLS_PREFIX) - 1) == 0 &&
	strcmp(pde->d_name + strlen(pde->d_name) - (sizeof(CLS_SUFFIX) - 1), CLS_SUFFIX) == 0) {
```

只有文件名同时满足「以 `libcls_` 开头」和「以 `.so` 结尾」才会被当成一个类。
中间的类名是文件名去掉前缀和后缀。

这个函数由 `OSD` 在启动时调用，条件是 `osd_open_classes_on_start`
（`src/osd/OSD.cc:init`）：

```cpp
  if (cct->_conf->osd_open_classes_on_start) {
```

这个选项默认是 `true`（`src/common/options/osd.yaml.in`）。
关掉它的话，类就变成**懒加载**：第一次有人调它才 `dlopen`。

### 12.2.5 装载失败会怎样

`dlopen` 失败分两种情况（`src/osd/ClassHandler.cc:_load_class`）：

- 文件不存在：`stat` 失败，返回 `-ENOENT`，类状态置 `CLASS_MISSING`；
- 文件在但打不开（比如依赖的符号找不到）：返回 `-EIO`，日志里带上 `dlerror()`。

`_get_class()` 里如果类不在 `osd_class_load_list` 中，直接返回 `NULL`，
调用方拿到的是 `-EPERM`（`src/osd/ClassHandler.cc:_get_class`）：

```cpp
    if (check_allowed && !in_class_list(cname, cct->_conf->osd_class_load_list)) {
      ldout(cct, 0) << "_get_class not permitted to load " << cname << dendl;
      return NULL;
    }
```

`-EPERM` 会被原样透传给客户端，和 `-EINVAL` 区分开——这个区分是有意义的，
运维看到 `-EPERM` 就知道是白名单问题，不是代码 bug。

## 12.3 注册：一个类怎么交出自己的方法

### 12.3.1 三个宏

一个类 `.so` 想被 OSD 认出来，至少要提供三样东西，都在
`src/include/rados/objclass.h` 里：

```cpp
#define CLS_VER(maj,min) \
int __cls_ver__## maj ## _ ##min = 0; \
int __cls_ver_maj = maj; \
int __cls_ver_min = min;

#define CLS_NAME(name) \
int __cls_name__## name = 0; \
const char *__cls_name = #name;

#define CLS_INIT(name) \
CEPH_CLS_API void __cls_init()
```

（`src/include/rados/objclass.h:__cls_init`）

三个宏各自展开成**一个或几个 C 符号**：

| 宏 | 展开出的符号 | v22 里谁读它 |
| --- | --- | --- |
| `CLS_VER(1,0)` | `__cls_ver__1_0`、`__cls_ver_maj`、`__cls_ver_min` | **没有人** |
| `CLS_NAME(hello)` | `__cls_name__hello`、`__cls_name` | **没有人** |
| `CLS_INIT(hello)` | `__cls_init` | `ClassHandler::_load_class()` |

`__cls_init` 是唯一还活着的一个。`dlsym(cls->handle, "__cls_init")`
在 `src/osd/ClassHandler.cc:_load_class`。

`CLS_VER` 和 `CLS_NAME` 是历史包袱。老版本 Ceph 用 `__cls_ver_maj/min`
做过类的版本协商，用 `__cls_name` 核对「类自己声明的名字」和
「加载路径猜出来的名字」是否一致。在 v22 树上，
`grep -rn "__cls_ver" src/` 只命中宏定义本身，**没有任何一处读取它**。

这带来一个现实后果：**v22 没有类的 ABI 版本协商机制**。
一个类加载成功只说明它的 `.so` 能打开、符号能解析，
不说明它和 OSD 之间的结构布局是兼容的。

类里用到的 `cls_method_context_t` 其实是 `PrimaryLogPG::OpContext *`
（`src/osd/objclass.cc` 里到处在做这个强转），这是个**不带版本号的内部结构**。
所以类的兼容性靠的是「同一个 Ceph 版本编译」这条约定，
而不是运行时检查。

类名现在走的是另一条路：`CLS_INIT` 里显式调
`cls_register(ClassId::name, &h_class)`，名字是代码里写死的字符串常量，
不依赖任何导出符号。

### 12.3.2 `CLS_INIT` 里发生了什么

以 `cls_hello` 为例（`src/cls/hello/cls_hello.cc:CLS_INIT`）：

```cpp
CLS_INIT(hello)
{
  CLS_LOG(0, "loading cls_hello");

  cls_handle_t h_class;
  cls_method_handle_t h_say_hello;
  ...
  using namespace cls::hello;
  cls_register(ClassId::name, &h_class);
  ClassRegistrar<ClassId> cls(h_class);

  cls.register_cxx_method(method::say_hello, say_hello, &h_say_hello);
  ...
  cls_register_cxx_filter(h_class, "hello", hello_filter);
}
```

三步：

1. `cls_register(name, &h_class)`：把类登记到全局的 `ClassHandler`，
   拿到一个句柄。`ClassHandler::register_class()`（`src/osd/ClassHandler.cc:register_class`）
   有一句断言，检查当前状态必须是 `CLASS_INITIALIZING`——
   也就是**必须在 `__cls_init` 里注册**，事后补注册是不行的。
2. `ClassRegistrar<ClassId> cls(h_class)`：包一层 C++ 模板，
   让 `register_cxx_method` 能拿到方法的名字和 flag。
3. 逐个 `register_cxx_method`：把方法名、flag、函数指针登记进去。

`cls_hello` 注册了 9 个方法，外加一个 PGLS filter。

### 12.3.3 两种方法签名

对象类的方法有两种调用约定。

**C 版**（`src/objclass/objclass.h:cls_method_call_t`）：

```cpp
typedef int (*cls_method_call_t)(cls_method_context_t ctx,
				 char *indata, int datalen,
				 char **outdata, int *outdatalen);
```

**C++ 版**（`src/include/rados/objclass.h:cls_method_cxx_call_t`）：

```cpp
typedef int (*cls_method_cxx_call_t)(cls_method_context_t ctx,
    class ceph::buffer::list *inbl, class ceph::buffer::list *outbl);
```

差别在输入输出怎么传：C 版传裸指针加长度，输出要自己 `malloc`；
C++ 版直接用 `bufferlist`，输出往 `outbl` 里 append 就行。

`ClassHandler::ClassMethod` 把两者装进一个 `std::variant`
（`src/osd/ClassHandler.h:ClassMethod`）：

```cpp
    using func_t = std::variant<cls_method_cxx_call_t, cls_method_call_t>;
    func_t func;
```

派发在 `src/osd/ClassHandler.cc:exec`：

```cpp
int ClassHandler::ClassMethod::exec(cls_method_context_t ctx, bufferlist& indata, bufferlist& outdata)
{
  int ret = 0;
  std::visit([&](auto method) {
    using method_t = decltype(method);
    if constexpr (std::is_same_v<method_t, cls_method_cxx_call_t>) {
      // C++ call version
      ret = method(ctx, &indata, &outdata);
    } else if constexpr (std::is_same_v<method_t, cls_method_call_t>) {
      // C version
      char *out = nullptr;
      int olen = 0;
      ret = method(ctx, indata.c_str(), indata.length(), &out, &olen);
      if (out) {
        // assume *out was allocated via cls_alloc (which calls malloc!)
	ceph::buffer::ptr bp = ceph::buffer::claim_malloc(olen, out);
        outdata.push_back(bp);
      }
    }
```

C++ 版的 `outdata` 是 `bufferlist&`，输出走 `append`，
不需要手动释放；C 版要自己管内存，OSD 侧用 `claim_malloc` 接管。
**现在树里所有内置类都用 C++ 版**，C 版只是留着的兼容路径。

### 12.3.4 RD / WR / PROMOTE 三个 flag

每个方法注册时都要声明它会做什么。三个常量在
`src/include/rados/cls_flags.hpp:CLS_METHOD_RD`：

```cpp
constexpr int CLS_METHOD_RD      = 0x1; /// method executes read operations
constexpr int CLS_METHOD_WR      = 0x2; /// method executes write operations
constexpr int CLS_METHOD_PROMOTE = 0x8; /// method cannot be proxied to base tier
```

（`src/objclass/objclass.h:CLS_METHOD_PUBLIC` 里还有个 `CLS_METHOD_PUBLIC 0x4`，
注释直接写了 `/// unused`。）

| flag | 含义 | 违反的后果 |
| --- | --- | --- |
| `RD` | 方法会读对象已有状态 | 运行时 `-EIO` |
| `WR` | 方法会改对象 | 运行时 `-EIO` |
| `PROMOTE` | 方法不允许被代理到冷存储层 | 不能被 tiering 代理 |

运行时检查在 `src/osd/PrimaryLogPG.cc:do_osd_ops`：

```cpp
	if (ctx->num_read > prev_rd && !(flags & CLS_METHOD_RD)) {
	  derr << "method " << cname << "." << mname << " tried to read object but is not marked RD" << dendl;
	  result = -EIO;
	  break;
	}
	if (ctx->num_write > prev_wr && !(flags & CLS_METHOD_WR)) {
	  derr << "method " << cname << "." << mname << " tried to update object but is not marked WR" << dendl;
	  result = -EIO;
	  break;
	}
```

检查的办法是数 `ctx->num_read` / `ctx->num_write` 的增量——
胶水函数每做一次读或写就往这两个计数器上加一。
**标志和实际行为不一致，事务会被打掉**，方法返回 `-EIO`。

`cls_hello` 里专门放了两个反例来演示（`src/cls/hello/cls_hello.cc:bad_reader`）：

```cpp
static int bad_reader(cls_method_context_t hctx, bufferlist *in, bufferlist *out)
{
  return cls_cxx_read(hctx, 0, 100, out);
}

static int bad_writer(cls_method_context_t hctx, bufferlist *in, bufferlist *out)
{
  return cls_cxx_write_full(hctx, in);
}
```

`bad_reader` 注册成 `WrTag`（`src/cls/hello/cls_hello_ops.h:bad_reader`）却去读，
`bad_writer` 注册成 `RdTag`（`src/cls/hello/cls_hello_ops.h:bad_writer`）却去写。跑起来就是上面那两条 `-EIO`。

### 12.3.5 `cls_traits.hpp`：把方法名和 flag 变成编译期常量

上面那个 `src/cls/hello/cls_hello_ops.h` 是 v22 里一个很值得注意的新东西。
整个文件 32 行，核心是这些：

```cpp
namespace cls::hello {
struct ClassId {
  static constexpr auto name = "hello";
};
namespace method {
constexpr auto say_hello = ClsMethod<RdTag, ClassId>("say_hello");
constexpr auto record_hello = ClsMethod<WrPromoteTag, ClassId>("record_hello");
constexpr auto replay = ClsMethod<RdTag, ClassId>("replay");
constexpr auto turn_it_to_11 = ClsMethod<RdWrPromoteTag, ClassId>("turn_it_to_11");
}
}
```

（`src/cls/hello/cls_hello_ops.h:say_hello`）

`ClsMethod<Tag, ClassDef>` 的定义在
`src/include/rados/cls_traits.hpp:ClsMethod`：

```cpp
template <typename Tag, typename ClassDef>
struct ClsMethod {
  const char* cls;
  const char* name;

  constexpr ClsMethod(const char* n) : cls(ClassDef::name), name(n) {}
};
```

它把**类名、方法名、flag** 三样东西绑成一个编译期常量。
Tag 的类型（`RdTag` / `WrTag` / `RdWrTag` / `WrPromoteTag` …）
决定了 flag 的取值，`ClassDef::name` 决定类名。

这个设计的直接收益在客户端侧。`src/include/rados/librados.hpp:ObjectOperation`：

```cpp
    template <typename Tag, typename ClassID, typename... Args>
    void exec(const ClsMethod<Tag, ClassID>& method, Args&&... args) {
      static_assert(FlagTraits<Tag>::is_readonly,
          "Attempt to call a non-readonly class method as part of read. ");
      exec_impl(method.cls, method.name, std::forward<Args>(args)...);
    }
```

**把写方法误用到读操作上，编译不过。**
`IoCtx::exec` 的同步版本也有同样的断言（`src/include/rados/librados.hpp:ObjectWriteOperation`）。

老代码里这些信息是三份分离的字符串加一个手写的 flag 整数，
写错了要等到运行时才发现。v22 把它变成了类型系统的一部分。

`src/include/rados/cls_traits.hpp:is_safe_for_ro_v` 还留了一个
`is_safe_for_ro_v`，语义是「这个方法在只读副本上安全吗」。
但 grep 全树，**这个常量目前没有任何调用点**——
它是为「只读副本」这个特性预留的接口，还没接上。

### 12.3.6 PGLS filter

类还可以注册一个 filter，用于 `pgls` 的过滤语法。`cls_hello` 注册了一个
（`src/cls/hello/cls_hello.cc:CLS_INIT`）：

```cpp
class PGLSHelloFilter : public PGLSFilter {
  string val;
public:
  int init(bufferlist::const_iterator& params) override { ... }
  bool filter(const hobject_t& obj, const bufferlist& xattr_data) const override
  {
    return xattr_data.contents_equal(val.c_str(), val.size());
  }
};

PGLSFilter *hello_filter() { return new PGLSHelloFilter(); }
```

注册在 `src/cls/hello/cls_hello.cc:CLS_INIT`：

```cpp
  cls_register_cxx_filter(h_class, "hello", hello_filter);
```

filter 的类型字符串是 `类名.过滤器名`。客户端用
`pgls <pool> <prefix> cls.hello.<参数>` 来指定。
OSD 侧解析在 `src/osd/PrimaryLogPG.cc:PrimaryLogPG`：

```cpp
    const std::string class_name = type.substr(0, dot);
    const std::string filter_name = type.substr(dot + 1);
    ClassHandler::ClassData *cls = NULL;
    int r = ClassHandler::get_instance().open_class(class_name, &cls);
```

这段代码和 `method->exec` 那条路是**分开的**：
filter 是 `pgls` 的一个独立入口，不走 `CEPH_OSD_OP_CALL`。

## 12.4 调用：一次 CALL 从客户端到 class 再回去

### 12.4.1 报文长什么样

客户端侧最终都落到 `Objecter::call()`
（`src/osdc/Objecter.h:ObjectOperation`），它转给 `add_call()`
（`src/osdc/Objecter.h:add_call`）：

```cpp
  void add_call(int op, std::string_view cname, std::string_view method,
		const ceph::buffer::list &indata,
		ceph::buffer::list *outbl, Context *ctx, int *prval) {
    OSDOp& osd_op = add_op(op);
    ...
    osd_op.op.cls.class_len = cname.size();
    osd_op.op.cls.method_len = method.size();
    osd_op.op.cls.indata_len = indata.length();
    osd_op.indata.append(cname.data(), osd_op.op.cls.class_len);
    osd_op.indata.append(method.data(), osd_op.op.cls.method_len);
    osd_op.indata.append(indata);
  }
```

注意这里的**双重表示**：

- `op.cls` 里有 `class_len`、`method_len`、`indata_len` 三个长度字段；
- `indata` 的**开头**又放了一遍类名和方法名，后面才是真正的参数。

`op.cls` 那几个字段在 `src/include/rados.h:ceph_osd_op`：

```cpp
		struct {
			__u8 class_len;
			__u8 method_len;
			__u8 argc;
			__le32 indata_len;
		} __attribute__ ((packed)) cls;
```

四个字节加四个字节，一共 8 个字节。
**类名最长 255 字节、方法名最长 255 字节**——这也是为什么类名不能太长。

报文里的 `indata` 布局是「类名 + 方法名 + 参数」三段拼接，
没有长度分隔，全靠前面的 `class_len` / `method_len` 切。
OSD 侧解析在 `src/osd/PrimaryLogPG.cc:do_osd_ops`：

```cpp
	  bp.copy(op.cls.class_len, cname);
	  bp.copy(op.cls.method_len, mname);
	  bp.copy(op.cls.indata_len, indata);
```

解析失败返回 `-EINVAL`。

### 12.4.2 OSD 侧要过两遍

同一个 op，OSD 要处理两遍。

**第一遍：`OpInfo::set_from_op()`**（`src/osd/osd_op_util.cc:set_from_op` 起，
`case CEPH_OSD_OP_CALL` 也在里面）。
它在 op 刚进来、还没定位到 PG 的时候，先把类打开、把方法标志查出来：

这里有个**老文章会踩空的地方**：老代码里这个函数叫 `init_op_flags()`，
v22 里已经改名成 `OpInfo::set_from_op()`。

`src/osd/PrimaryLogPG.cc:do_osd_ops` 那行注释还写着
`// init_op_flags() already verified this works.`——
**注释里的函数名在 v22 树里根本不存在**
（`grep -rn "init_op_flags" src/` 只命中这行注释）。

```cpp
    case CEPH_OSD_OP_CALL:
      {
	bufferlist::iterator bp = const_cast<bufferlist&>(iter->indata).begin();
	int is_write, is_read;
	string cname, mname;
	bp.copy(iter->op.cls.class_len, cname);
	bp.copy(iter->op.cls.method_len, mname);

	ClassHandler::ClassData *cls;
	int r = ClassHandler::get_instance().open_class(cname, &cls);
	if (r) {
	  if (r == -ENOENT)
	    r = -EOPNOTSUPP;
	  else if (r != -EPERM) // propagate permission errors
	    r = -EIO;
	  return r;
	}
	int flags = cls->get_method_flags(mname);
	...
	is_read = flags & CLS_METHOD_RD;
	is_write = flags & CLS_METHOD_WR;
        bool is_promote = flags & CLS_METHOD_PROMOTE;

	if (is_read) {
	  const bool is_erasure = pool && pool->is_erasure();
	  set_class_read(is_erasure);
	}
	if (is_write)
	  set_class_write();
        if (is_promote)
          set_promote();
        add_class(std::move(cname), std::move(mname), is_read, is_write,
                      cls->allowed);
	break;
      }
```

这一遍干的事：

| 动作 | 为什么必须提前做 |
| --- | --- |
| `open_class` | 类打不开要立刻报错，不能等到 PG 里 |
| `get_method_flags` | 方法不存在要立刻报错（`-EOPNOTSUPP`） |
| `set_class_read` / `set_class_write` | 打上 RMW 标志，replication 层据此决定要不要同步 |
| `set_promote` | 禁止被 tiering 代理 |
| `add_class` | 把类名方法名记进 op 属性，一路传到下游 |

**打 RMW 标志是这里最关键的一步**。
如果一个方法既读又写（`RD | WR`），op 就同时带读和写的标志，
replication 层会按写操作对待它——数据要同步到副本，回 ACK 也要等提交。

**第二遍：`PrimaryLogPG::do_osd_ops()`**（`src/osd/PrimaryLogPG.cc:do_osd_ops` 起，
`case CEPH_OSD_OP_CALL` 也在里面）。
这才是真正调用方法的地方：

```cpp
    case CEPH_OSD_OP_CALL:
      {
	{
	string cname, mname;
	bufferlist indata;
	try {
	  bp.copy(op.cls.class_len, cname);
	  bp.copy(op.cls.method_len, mname);
	  bp.copy(op.cls.indata_len, indata);
	} catch (ceph::buffer::error& e) {
	  dout(10) << "call unable to decode class + method + indata" << dendl;
	  ...
	  result = -EINVAL;
	  tracepoint(osd, do_osd_op_pre_call, soid.oid.name.c_str(), soid.snap.val, "???", "???");
	  break;
	}
	tracepoint(osd, do_osd_op_pre_call, soid.oid.name.c_str(), soid.snap.val, cname.c_str(), mname.c_str());

	ClassHandler::ClassData *cls;
	result = ClassHandler::get_instance().open_class(cname, &cls);
	ceph_assert(result == 0);   // init_op_flags() already verified this works.

	ClassHandler::ClassMethod *method = cls->get_method(mname);
	if (!method) {
	  dout(10) << "call method " << cname << "." << mname << " does not exist" << dendl;
	  result = -EOPNOTSUPP;
	  break;
	}

	int flags = method->get_flags();
	if (flags & CLS_METHOD_WR)
	  ctx->user_modify = true;

	bufferlist outdata;
	dout(10) << "call method " << cname << "." << mname << dendl;
	int prev_rd = ctx->num_read;
	int prev_wr = ctx->num_write;
	result = method->exec((cls_method_context_t)&ctx, indata, outdata);
```

`ceph_assert(result == 0)` 那行注释写得很清楚：
**第一遍已经验证过了，第二遍不可能失败**。
这是有意为之的分工——把「类/方法存不存在」的错误在早期暴露，
在 PG 内部就不再做分支判断。

### 12.4.3 方法的输出怎么回给客户端

`method->exec` 返回后，OSD 把输出挂到 op 上：

```cpp
	dout(10) << "method called response length=" << outdata.length() << dendl;
	op.extent.length = outdata.length();
	osd_op.outdata.claim_append(outdata);
```

（`src/osd/PrimaryLogPG.cc:do_osd_ops`）

然后是那段返回值检查（`src/osd/PrimaryLogPG.cc:do_osd_ops`，前面引过）。

### 12.4.4 写方法的返回码规矩

这一段规矩在 `cls_hello` 的注释里写得最清楚
（`src/cls/hello/cls_hello.cc:record_hello`）：

```cpp
  // For write operations, there are two possible outcomes:
  //
  //  * For a failure, we return a negative error code.  The out
  //    buffer can contain any data that we want, and that data will
  //    be returned to the caller.  No change is made to the object.
  //
  //  * For a success, we must return 0 and *no* data in the out
  //    buffer.  This is becaues the OSD does not log write result
  //    codes or output buffers and we need a replayed/resent
  //    operation (e.g., after a TCP disconnect) to be idempotent.
  //
  //    If a class returns a positive value or puts data in the out
  //    buffer, the OSD code will ignore it and return 0 to the
  //    client.
```

提炼：

| 情况 | 返回值 | out 缓冲 | 结果 |
| --- | --- | --- | --- |
| 成功 | 必须 0 | 必须空 | 正常提交 |
| 失败 | 负数 | 可以有内容 | 事务回滚，内容返回给客户端 |

**成功时不能带输出**，原因是**幂等性**。
一个写 op 在网络断开时可能被重发。如果写方法能返回不同的结果，
OSD 就无法判断重发的那次和上次是不是同一件事，
重放逻辑（`op replay`）就没法做。

「返回正数」这一条更微妙：`cls_hello` 的
`write_return_data`（`src/cls/hello/cls_hello.cc:write_return_data`）
故意返回 42 并往 out 里塞东西，注释说：

```cpp
  // client will only see a >0 value with the RETURNVEC flag is set; otherwise
  // they will see 0.
```

`CEPH_OSD_FLAG_RETURNVEC` 的定义在 `src/include/rados.h:CEPH_OSD_FLAG_FULL_FORCE`：

```c
	CEPH_OSD_FLAG_RETURNVEC = 0x4000000, /* allow overall result >= 0, and return >= 0 and buffer for each op in opvec */
```

也就是说，**只有客户端显式设了这个 flag，正数返回值和输出缓冲才会真的发给客户端**；
否则 OSD 把它们丢掉，只回 0。

### 12.4.5 一个 class 调另一个 class

`cls_call()`（`src/osd/objclass.cc:cls_call`）让 class 在 OSD 内部
对**另一个对象**发起一次 class 调用。它的报文构造和客户端那套一模一样：

```cpp
  op.op.op = CEPH_OSD_OP_CALL;
  op.op.cls.class_len = strlen(cls);
  op.op.cls.method_len = strlen(method);
  ...
  op.indata.append(cls, op.op.cls.class_len);
  op.indata.append(method, op.op.cls.method_len);
```

（`src/osd/objclass.cc:cls_call`）

区别是：这次 op 是**在 OSD 进程内构造**的，
不经过网络，直接进 `PrimaryLogPG::do_osd_ops()`。
所以它仍然是同一个 PG 事务的一部分。

`cls_cxx_chunk_write_and_set()`（`src/osd/objclass.cc:cls_cxx_chunk_write_and_set`）
就是这种用法的实例：它造两个 op——一个 `CEPH_OSD_OP_WRITE`，
一个 `CEPH_OSD_OP_CALL`（调 `cas` 的 `chunk_set`）——一起交给 `do_osd_ops`。

## 12.5 class 能看到的「世界」

### 12.5.1 上下文是什么

`cls_method_context_t` 在 C 头文件里是 `void *`
（`src/include/rados/objclass.h:cls_method_context_t`），但在 OSD 内部，
它其实是 `PrimaryLogPG::OpContext *`。

`src/osd/objclass.cc` 里到处在做这个转换，比如
`cls_cxx_write_full`（`src/osd/objclass.cc:cls_cxx_write_full`）：

```cpp
int cls_cxx_write_full(cls_method_context_t hctx, bufferlist *inbl)
{
  PrimaryLogPG::OpContext **pctx = (PrimaryLogPG::OpContext **)hctx;
  vector<OSDOp> ops(1);
  ops[0].op.op = CEPH_OSD_OP_WRITEFULL;
  ops[0].op.extent.offset = 0;
  ops[0].op.extent.length = inbl->length();
  ops[0].indata = *inbl;
  return (*pctx)->pg->do_osd_ops(*pctx, ops);
}
```

**这是理解整个框架的关键**：
class 的读写不是调 BlueStore，而是**造一个普通的 OSDOp，
丢回同一个 PG 上下文里执行**。

`do_osd_ops()` 在 `src/osd/PrimaryLogPG.cc:do_osd_ops`：

```cpp
int PrimaryLogPG::do_osd_ops(OpContext *ctx, vector<OSDOp>& ops)
{
  ...
  PGTransaction* t = ctx->op_t.get();
  ...
  ctx->current_osd_subop_num = 0;
  for (auto p = ops.begin(); p != ops.end(); ++p, ctx->current_osd_subop_num++, ctx->processed_subop_count++) {
```

注意 `PGTransaction* t = ctx->op_t.get();`——
**所有子 op 共享同一个 `PGTransaction`**。
这就是原子性的来源：class 做的每一次写，
都加进客户端那一个请求的事务里，一起提交或一起回滚。

### 12.5.2 对象生命周期

| API | 位置 | 说明 |
| --- | --- | --- |
| `cls_cxx_create(hctx, exclusive)` | `src/osd/objclass.cc:cls_cxx_create` | 创建对象 |
| `cls_cxx_remove(hctx)` | `src/osd/objclass.cc:cls_cxx_remove` | 删除对象 |
| `cls_cxx_stat(hctx, &size, &mtime)` | `src/osd/objclass.cc:cls_cxx_stat` | 查大小和修改时间 |
| `cls_cxx_stat2(hctx, &size, &mtime)` | `src/osd/objclass.cc:cls_cxx_stat2` | 同上，但时间类型是 `real_time` |

`cls_cxx_stat` 有一个很实用的副作用：
`cls_hello` 用它来判断对象是否存在
（`src/cls/hello/cls_hello.cc:record_hello`）：

```cpp
  // only say hello to non-existent objects
  if (cls_cxx_stat(hctx, NULL, NULL) == 0)
    return -EEXIST;
```

两个参数都传 `NULL`，只关心「在不在」。

### 12.5.3 数据读写

| API | 位置 | 变成的 op |
| --- | --- | --- |
| `cls_cxx_read` | `src/osd/objclass.cc:cls_read` | 读 |
| `cls_cxx_read2` | `src/osd/objclass.cc:cls_cxx_read2` | `CEPH_OSD_OP_SYNC_READ` + op_flags |
| `cls_cxx_write` | — | 写 |
| `cls_cxx_write2` | `src/osd/objclass.cc:cls_cxx_write2` | `CEPH_OSD_OP_WRITE` + op_flags |
| `cls_cxx_write_full` | `src/osd/objclass.cc:cls_cxx_write_full` | `CEPH_OSD_OP_WRITEFULL` |
| `cls_cxx_replace` | `src/osd/objclass.cc:cls_cxx_replace` | `TRUNCATE(0)` + `WRITE` |
| `cls_cxx_truncate` | `src/osd/objclass.cc:cls_cxx_truncate` | `CEPH_OSD_OP_TRUNCATE` |
| `cls_cxx_write_zero` | `src/osd/objclass.cc:cls_cxx_write_zero` | `CEPH_OSD_OP_ZERO` |

`write2` 的实现（`src/osd/objclass.cc:cls_cxx_write2`）：

```cpp
int cls_cxx_write2(cls_method_context_t hctx, int ofs, int len,
                   bufferlist *inbl, uint32_t op_flags)
{
  PrimaryLogPG::OpContext **pctx = (PrimaryLogPG::OpContext **)hctx;
  vector<OSDOp> ops(1);
  int ret;
  ops[0].op.op = CEPH_OSD_OP_WRITE;
  ops[0].op.extent.offset = ofs;
  ops[0].op.extent.length = len;
  ops[0].op.flags = op_flags;
  ops[0].indata = *inbl;
  return (*pctx)->pg->do_osd_ops(*pctx, ops);
}
```

那个 `op_flags` 就是 `CEPH_OSD_FLAG_IGNORE_CACHE`、
`CEPH_OSD_FLAG_IGNORE_OVERLAY` 之类的标准 op 标志。
`cls_rbd` 读对象映射时用了这个
（`src/cls/rbd/cls_rbd.cc:parent_attach`）：

```cpp
  r = cls_cxx_read2(hctx, 0, object_map.get_header_length(), &header_bl,
```

### 12.5.4 xattr

| API | 位置 |
| --- | --- |
| `cls_cxx_getxattr(hctx, name, &bl)` | `src/osd/objclass.cc:cls_cxx_getxattr` |
| `cls_cxx_getxattrs(hctx, &attrset)` | `src/osd/objclass.cc:cls_cxx_getxattrs` |
| `cls_cxx_setxattr(hctx, name, &bl)` | `src/osd/objclass.cc:cls_cxx_setxattr` |

`cls_cas` 用 xattr 存引用计数（`src/cls/cas/cls_cas.cc:chunk_set_refcount`）：

```cpp
static int chunk_set_refcount(
  cls_method_context_t hctx,
  const struct chunk_refs_t& objr)
{
  bufferlist bl;
  encode(objr, bl);
  int ret = cls_cxx_setxattr(hctx, CHUNK_REFCOUNT_ATTR, &bl);
  ...
}
```

### 12.5.5 omap

omap 相关的 API 是 class 数量最多的一组：

| API | 位置 |
| --- | --- |
| `cls_cxx_map_get_val` | `src/osd/objclass.cc:cls_cxx_map_get_val` |
| `cls_cxx_map_get_vals` | `src/osd/objclass.cc:cls_cxx_map_get_vals` |
| `cls_cxx_map_get_vals_by_keys` | `src/osd/objclass.cc:cls_cxx_map_get_vals_by_keys` |
| `cls_cxx_map_get_keys` | `src/osd/objclass.cc:cls_cxx_map_get_keys` |
| `cls_cxx_map_get_all_vals` | `src/osd/objclass.cc:cls_cxx_map_get_all_vals` |
| `cls_cxx_map_set_val` | `src/osd/objclass.cc:cls_cxx_map_set_val` |
| `cls_cxx_map_set_vals` | `src/osd/objclass.cc:cls_cxx_map_set_vals` |
| `cls_cxx_map_remove_key` | `src/osd/objclass.cc:cls_cxx_map_remove_key` |
| `cls_cxx_map_remove_range` | `src/osd/objclass.cc:cls_cxx_map_remove_range` |
| `cls_cxx_map_clear` | `src/osd/objclass.cc:cls_cxx_map_clear` |
| `cls_cxx_map_read_header` | `src/osd/objclass.cc:cls_cxx_map_read_header` |
| `cls_cxx_map_write_header` | `src/osd/objclass.cc:cls_cxx_map_write_header` |

这一组是「一个对象上挂一张键值表」的官方接口。
`cls_rbd` 几乎所有的元数据都存在这里——它有一对模板函数
（`src/cls/rbd/cls_rbd.cc:attach`）：

```cpp
static int read_key(cls_method_context_t hctx, const string &key, T *out)
{
  bufferlist bl;
  int r = cls_cxx_map_get_val(hctx, key, &bl);
  ...
}

template <typename T>
static int write_key(cls_method_context_t hctx, const string &key, const T &t) {
  bufferlist bl;
  encode(t, bl);
  int r = cls_cxx_map_set_val(hctx, key, &bl);
  ...
}
```

`read_key` / `write_key` / `remove_key` 这一组是**写 omap 的标准姿势**：
key 是字符串，value 是编码过的结构体。

### 12.5.6 快照

`cls_cxx_snap_revert(hctx, snapid)`（`src/osd/objclass.cc:cls_cxx_snap_revert`）
让 class 把对象回退到某个快照。

还有两个 `cls_get_*` 拿的是 PG 层面的信息：

| API | 位置 | 拿什么 |
| --- | --- | --- |
| `cls_get_snapset_seq` | `src/osd/objclass.cc:cls_get_snapset_seq` | 当前 snapset 的 seq |
| `cls_get_manifest_ref_count` | `src/osd/objclass.cc:cls_get_manifest_ref_count` | manifest 的引用计数 |
| `cls_get_osd_min_alloc_size` | `src/osd/objclass.cc:cls_get_osd_min_alloc_size` | OSD 的最小分配单元 |
| `cls_get_pool_stripe_width` | `src/osd/objclass.cc:cls_get_pool_stripe_width` | 池的 stripe_width |

### 12.5.7 请求来源

`cls_get_request_origin(hctx, &origin)`（`src/osd/objclass.cc:cls_get_request_origin`）
填进发起这次请求的客户端身份。`cls_hello` 拿它记「谁说了 hello」
（`src/cls/hello/cls_hello.cc:record_hello`）：

```cpp
  entity_inst_t origin;
  cls_get_request_origin(hctx, &origin);
  ostringstream ss;
  ss << origin;
  bufferlist attrbl;
  attrbl.append(ss.str());
  r = cls_cxx_setxattr(hctx, "said_by", &attrbl);
```

### 12.5.8 gather：一次读多个对象

有些操作需要「读多个对象，一起决定」。
`cls_cxx_gather()`（`src/osd/objclass.cc:cls_cxx_gather`）提供的正是这个：

```cpp
int cls_cxx_gather(cls_method_context_t hctx, const std::set<std::string> &src_objs, const std::string& pool,
		   const char *cls, const char *method, bufferlist& inbl)
{
  PrimaryLogPG::OpContext **pctx = (PrimaryLogPG::OpContext**)hctx;
  int subop_num = (*pctx)->current_osd_subop_num;
  OSDOp *osd_op = &(*(*pctx)->ops)[subop_num];
  auto [iter, inserted] = (*pctx)->op_finishers.emplace(std::make_pair(subop_num, std::make_unique<GatherFinisher>(osd_op)));
  ...
  return (*pctx)->pg->start_cls_gather(*pctx, &gather.src_obj_buffs, pool, cls, method, inbl);
}
```

它转给 `PrimaryLogPG::start_cls_gather()`
（`src/osd/PrimaryLogPG.cc:start_cls_gather`），那边会：

1. 为每个源对象发一次读 op（`osd->objecter->read(...)`）；
2. 把这次 gather 登记到 `cls_gather_ops`（`src/osd/PrimaryLogPG.h:cls_gather_ops`）；
3. 等所有读回来之后，通过 `C_gather::finish()` 恢复原来的执行。

对应的数据结构 `CLSGatherOp` 在 `src/osd/PrimaryLogPG.h:PrimaryLogPG`：

```cpp
  struct CLSGatherOp {
    OpContext *ctx = nullptr;
    ObjectContextRef obc;
    OpRequestRef op;
    std::vector<ceph_tid_t> objecter_tids;
    int rval = 0;
    ...
  };
```

**这里有一件值得诚实说明的事**：
`cls_cxx_gather` 和 `cls_cxx_get_gathered_data` 这两个 API 在 v22 树上
**没有任何内置类在用**。`grep -rn "cls_cxx_gather" src/cls/` 是空的。
机制在，接口在，但没有现成的使用者。

### 12.5.9 事务边界

把上面这些串起来，class 的执行模型是：

```mermaid
flowchart TD
    R["客户端的一个请求"] --> C["CEPH_OSD_OP_CALL"]
    C --> M["method->exec"]
    M --> S1["cls_cxx_write"]
    M --> S2["cls_cxx_setxattr"]
    M --> S3["cls_cxx_map_set_val"]
    S1 --> T["同一个 PGTransaction"]
    S2 --> T
    S3 --> T
    T --> R2["一起提交或一起回滚"]
```

三条性质：

1. **原子**：class 做的所有写，和客户端这一个请求的其他 op，
   共享同一个 `PGTransaction`。
2. **同步**：`WR` 方法会让整个 op 被当作写操作处理，
   数据要复制到副本，回 ACK 要等事务提交。
3. **幂等**：写方法成功时必须返回 0 且不带输出，
   这样 op 重放时结果不变。

## 12.6 三个真实 class 读透

### 12.6.1 cls_hello：怎么读一个 class

`cls_hello` 是官方给的模板（`src/cls/hello/cls_hello.cc` 开头就写着
"This is a simple example RADOS class, designed to be usable as a
template for implementing new methods"）。它只有两个文件：

| 文件 | 行数 | 作用 |
| --- | --- | --- |
| `src/cls/hello/cls_hello.cc` | 360 | 方法实现 + 注册 |
| `src/cls/hello/cls_hello_ops.h` | 32 | 方法名和 flag 的类型化声明 |

9 个方法，按 flag 分：

| 方法 | flag | 行为 |
| --- | --- | --- |
| `say_hello` | RD | 纯计算，不碰对象 |
| `record_hello` | WR + PROMOTE | 创建对象并写 xattr |
| `write_return_data` | WR | 写 xattr，返回 42 和一段输出 |
| `writes_dont_return_data` | WR | 同上，**pre-octopus 时代的旧名字** |
| `write_too_much_return_data` | WR | 返回超长的输出 |
| `replay` | RD | 读出对象内容 |
| `turn_it_to_11` | RD + WR + PROMOTE | 读出内容、转大写、写回 |
| `bad_reader` | WR | 反例：声明写，实际读 |
| `bad_writer` | RD | 反例：声明读，实际写 |

（flag 列来自 `src/cls/hello/cls_hello_ops.h:say_hello`，
注册代码在 `src/cls/hello/cls_hello.cc:CLS_INIT`。）

`writes_dont_return_data` 是 `write_return_data` 的**旧名字**，
注册在 `src/cls/hello/cls_hello.cc:CLS_INIT`：

```cpp
  // legacy alias for this method for pre-octopus clients
  cls.register_cxx_method(method::writes_dont_return_data,    write_return_data,          &h_writes_dont_return_data);
```

同一个 C++ 函数注册成两个名字。
这是类方法兼容性最省事的做法：**客户端换名字，服务端两个都留着**。

`turn_it_to_11` 是唯一一个 RMW 方法，值得完整看一遍
（`src/cls/hello/cls_hello.cc:turn_it_to_11`）：

```cpp
static int turn_it_to_11(cls_method_context_t hctx, bufferlist *in, bufferlist *out)
{
  if (in->length() != 0)
    return -EINVAL;

  bufferlist previous;
  int r = cls_cxx_read(hctx, 0, 1100, &previous);
  if (r < 0)
    return r;

  std::string str(previous.c_str(), previous.length());
  std::transform(str.begin(), str.end(), str.begin(), ::toupper);
  previous.clear();
  previous.append(str);

  // replace previous byte data content (write_full == truncate(0) + write)
  r = cls_cxx_write_full(hctx, &previous);
  if (r < 0)
    return r;
  ...
}
```

三点值得注意：

1. **读和写都在同一个事务里**。这次调用要么全成，要么全不成。
   中间没有别人插进来的机会——因为 PG 的写事务是排他的。
2. `cls_cxx_write_full` 的注释说它等于 `truncate(0) + write`，
   实现上确实是 `CEPH_OSD_OP_WRITEFULL`（`src/osd/objclass.cc:cls_cxx_write_full`）。
3. `cls_cxx_read(hctx, 0, 1100, &previous)` 读 1100 字节。
   对象的实际长度可能不到 1100，读到多少是多少——
   `cls_cxx_read` 不会因为读不满而报错。

`cls_hello` 里那句注释把读方法的返回值规矩说清楚了
（`src/cls/hello/cls_hello.cc:CLS_INIT`）：

```cpp
  // note that our return value need not be the length of the returned
  // data; it can be whatever value we want: positive, zero or
  // negative (this is a read).
```

读方法的返回值是给调用方看的**状态码**，不是长度。
长度在 `out` 缓冲里。

### 12.6.2 cls_cas：解决什么问题

`cls_cas` 只有 232 行，但它解决的是分布式存储里最麻烦的一类问题：
**多个对象之间要保持引用关系一致**。

典型场景：RBD 把一个镜像切成 chunk，chunk 存在多个对象里。
当一个快照引用了这些 chunk，chunk 的引用计数就得 +1；
快照删掉，引用计数 -1；计数归零，chunk 对象才能真正删除。

如果两个 OSD 同时改同一个 chunk 的计数，普通读改写会丢更新。
所以计数必须**原子地**改，而 RADOS 的原子性只在**单个对象**范围内有保证。
`cls_cas` 的办法是：**把引用计数放进 chunk 对象自己的 xattr，
用一个 class 方法包住「读计数 + 改计数 + 写回」**。

```cpp
static int chunk_read_refcount(
  cls_method_context_t hctx,
  chunk_refs_t *objr)
{
  bufferlist bl;
  objr->clear();
  int ret = cls_cxx_getxattr(hctx, CHUNK_REFCOUNT_ATTR, &bl);
  ...
}
```

（`src/cls/cas/cls_cas.cc:chunk_read_refcount`）

xattr 名字定义在 `src/cls/cas/cls_cas_internal.h:CHUNK_REFCOUNT_ATTR`：

```cpp
#define CHUNK_REFCOUNT_ATTR "chunk_refs"
```

计数本体是 `chunk_refs_t`，定义在同一个头文件里。
它是个 `boost::variant`（`src/cls/cas/cls_cas_internal.h:chunk_refs_t`），
可以有四种形态：

| 类型 | 值 | 含义 |
| --- | --- | --- |
| `TYPE_BY_OBJECT` | 1 | 按对象名记引用 |
| `TYPE_BY_HASH` | 2 | 按 hash 记引用 |
| `TYPE_BY_PARTIAL` | 3 | 按 partial hash 记引用 |
| `TYPE_BY_POOL` | 4 | 按池记引用 |

四个方法：

| 方法 | flag | 行为 |
| --- | --- | --- |
| `chunk_create_or_get_ref` | RD+WR | chunk 不存在就建，存在就 +1（可选校验内容） |
| `chunk_get_ref` | RD+WR | +1 |
| `chunk_put_ref` | RD+WR | -1，归零就删对象 |
| `references_chunk` | RD | 查 manifest 的引用计数 |

以 `chunk_put_ref` 为例（`src/cls/cas/cls_cas.cc:chunk_put_ref`）：

```cpp
static int chunk_put_ref(cls_method_context_t hctx,
			 bufferlist *in, bufferlist *out)
{
  ...
  chunk_refs_t objr;
  int ret = chunk_read_refcount(hctx, &objr);
  if (ret < 0)
    return ret;

  if (!objr.put(op.source)) {
    CLS_LOG(10, "oid=%s (no ref)\n", op.source.oid.name.c_str());
    return -ENOLINK;
  }

  if (objr.empty()) {
    CLS_LOG(10, "oid=%s (last ref)\n", op.source.oid.name.c_str());
    return cls_cxx_remove(hctx);
  }
  ...
}
```

**归零时删掉对象本身**——这就是为什么计数必须原子：
两个并发的 -1 都会看到计数是 1，然后都减一次，
结果计数变成 -1 或者对象被删了两次。

### 12.6.3 `cls_cas` 有一条特殊路径

`cls_cas` 不只是被客户端调用。PG 自己在做引用计数时，
**直接构造一个 `cas` 调用**（`src/osd/PrimaryLogPG.cc:PromoteManifestCallback`）：

```cpp
  if (type == refcount_t::INCREMENT_REF) {
    cls_cas_chunk_get_ref_op call;
    call.source = src_soid.get_head();
    ::encode(call, in);
    obj_op.call("cas", "chunk_get_ref", in);
  } else if (type == refcount_t::DECREMENT_REF) {
    cls_cas_chunk_put_ref_op call;
    call.source = src_soid.get_head();
    ::encode(call, in);
    obj_op.call("cas", "chunk_put_ref", in);
  } else if (type == refcount_t::CREATE_OR_GET_REF) {
    cls_cas_chunk_get_ref_op call;
    ...
```

注意 `cls_cas_chunk_get_ref_op` 这个结构体来自
`src/cls/cas/cls_cas_ops.h`——**PG 引用了 class 的参数结构体**。
两边共用一份编码定义，所以不会错位。

这条路径的含义是：**`cas` 已经内化成 PG 的一部分**，
它不再只是一个「可选的插件」。

### 12.6.4 cls_rbd：对象的元数据长什么样

`cls_rbd` 是最大也最复杂的类，`src/cls/rbd/cls_rbd.cc` 有 8569 行。
它的方法列表在 `src/cls/rbd/cls_rbd_ops.h:create`，60 多个方法，
覆盖：创建、大小、特性、快照、父子关系、迁移、元数据、时间戳。

**元数据存在哪**是这个类最值得学的地方。答案是 **omap**。

`create` 方法（`src/cls/rbd/cls_rbd.cc:create`）一次性写 9 个 omap key：

```cpp
  map<string, bufferlist> omap_vals;
  omap_vals["size"] = sizebl;
  omap_vals["order"] = orderbl;
  omap_vals["features"] = featuresbl;
  omap_vals["object_prefix"] = object_prefixbl;
  omap_vals["snap_seq"] = snap_seqbl;
  omap_vals["create_timestamp"] = timestampbl;
  omap_vals["access_timestamp"] = timestampbl;
  omap_vals["modify_timestamp"] = timestampbl;
```

写成 `map<string, bufferlist>` 一次 `cls_cxx_map_set_vals()` 提交，
保证这 9 个 key **要么都写进去，要么都不写**——
这正是 class 事务性的直接收益。

v1 格式的老镜像不一样：元数据写在**对象数据开头**，
是一段固定文本（`src/include/rbd_types.h:RBD_HEADER_TEXT`）：

```cpp
#define RBD_HEADER_TEXT		"<<< Rados Block Device Image >>>\n"
```

`cls_rbd` 里读它的地方（`src/cls/rbd/cls_rbd.cc:attach`）：

```cpp
      r = cls_cxx_read(hctx, 0, sizeof(RBD_HEADER_TEXT), &header);
```

**新格式用 omap，老格式用对象头部**，`cls_rbd` 里两种都要认。
这就是「一个类要维护格式兼容」的具体样子。

### 12.6.5 class 清单

v22 树里 `src/cls/` 下有 22 个类：

| 类 | 干什么 |
| --- | --- |
| `hello` | 模板和测试 |
| `cas` | 引用计数（已内化进 PG） |
| `rbd` | RBD 镜像元数据 |
| `cephfs` | CephFS 的目录项 |
| `rgw` | RGW 的对象元数据 |
| `rgw_gc` | RGW 的垃圾回收 |
| `lock` | 分布式锁 |
| `version` | 对象版本号 |
| `refcount` | 另一套引用计数 |
| `journal` | 日志 |
| `log` | 日志 |
| `numops` | 计数 |
| `otp` | 一次性口令 |
| `queue` | 队列 |
| `2pc_queue` | 两阶段提交队列 |
| `fifo` | 先进先出队列 |
| `sem_set` | 信号量集合 |
| `timeindex` | 时间索引 |
| `cmpomap` | 比较型 omap |
| `user` | 用户自定义 |
| `lua` | 用 Lua 写 class |
| `sdk` | 覆盖 class API 全路径的测试类 |

`lua` 和 `sdk` **不在默认白名单里**（见 12.2.2），
要用得先改 `osd_class_load_list`。

## 12.7 参数怎么编码：class 和客户端怎么对齐

### 12.7.1 版本化的结构体编码

class 方法的参数是任意字节串，客户端和 class 两边必须对**同样的字节**
有同样的解释。Ceph 用的是带版本的结构体编码。

编码用 `ENCODE_START`（`src/include/encoding.h:ENCODE_START`）：

```cpp
#define ENCODE_START(v, compat, bl)			     \
  __u8 struct_v = v;                                         \
  __u8 struct_compat = compat;		                     \
  ceph_le32 struct_len;				             \
  auto filler = (bl).append_hole(			     \
    ::ceph::encoding_detail::struct_header_len());	     \
  const auto starting_bl_len = (bl).length();		     \
  using ::ceph::encode;					     \
  do {
```

三个头部字段：**版本号 `v`、兼容号 `compat`、长度 `len`**。
长度是关键——解码方能靠它跳过结构体末尾多出来的字节，
从而实现「加字段不破坏老客户端」。

解码用 `DECODE_START`（`src/include/encoding.h:DECODE_START`）：

```cpp
#define DECODE_START(_v, bl)						\
  StructVChecker<_v> struct_v;						\
  __u8 struct_compat;							\
  __u32 struct_len;							\
  using ::ceph::decode;							\
  unsigned struct_end = ::ceph::encoding_detail::decode_struct_start( \
    _v, struct_v.v, struct_compat, struct_len, bl, __PRETTY_FUNCTION__); \
  do {
```

`StructVChecker<_v>` 是个模板，版本对不上时抛
`ceph::buffer::error`。class 侧捕获它并返回 `-EINVAL`
——这就是 `cls_cas` 里那些 `try { decode(...) } catch` 的作用。

### 12.7.2 `cls_*_ops.h` 的约定

参数结构体统一放在 `src/cls/<类名>/cls_<类名>_ops.h` 里。
`src/cls/cas/cls_cas_ops.h` 是标准的例子：

```cpp
struct cls_cas_chunk_create_or_get_ref_op {
  enum {
    FLAG_VERIFY = 1,  // verify content bit-for-bit if chunk already exists
  };

  hobject_t source;
  uint64_t flags = 0;
  bufferlist data;

  void encode(ceph::buffer::list& bl) const {
    ENCODE_START(1, 1, bl);
    encode(source, bl);
    encode(flags, bl);
    encode(data, bl);
    ENCODE_FINISH(bl);
  }

  void decode(ceph::buffer::list::const_iterator& bl) {
    DECODE_START(1, bl);
    decode(source, bl);
    decode(flags, bl);
    decode(data, bl);
    DECODE_FINISH(bl);
  }
  ...
};
WRITE_CLASS_ENCODER(cls_cas_chunk_create_or_get_ref_op)
```

（`src/cls/cas/cls_cas_ops.h:cls_cas_chunk_create_or_get_ref_op`）

四点约定：

1. **结构体名带 `_op` 后缀**。
2. **`encode` / `decode` 成对**，`ENCODE_START` 的版本号和
   `DECODE_START` 的版本号必须一致。
3. **`ENCODE_FINISH` 收尾**，把长度填回预留的空位。
4. **`WRITE_CLASS_ENCODER` 宏**（`src/include/encoding.h:WRITE_CLASS_ENCODER`）
   在类外给这个结构体生成自由函数 `encode` / `decode`，
   这样它就能被 `bufferlist` 的通用序列化机制处理。

这个头文件**同时被客户端和服务端包含**。
`src/cls/version/cls_version_client.cc` 就是客户端侧的用法：

```cpp
void cls_version_set(librados::ObjectWriteOperation& op, obj_version& objv)
{
  bufferlist in;
  cls_version_set_op call;
  ...
}
```

（`src/cls/version/cls_version_client.cc:cls_version_set`）

同一份结构体定义，两边编进同一个 `.so` 或者各自编一份但保证 ABI 一致。

### 12.7.3 那 `CLS_VER` 还有什么用

回到 12.3.1 的问题：`CLS_VER(1,0)` 展开的 `__cls_ver_maj` / `__cls_ver_min`
在 v22 里**没有任何读取点**。

真正承担「版本对齐」职责的是两样东西：

| 东西 | 管什么 |
| --- | --- |
| `ENCODE_START` / `DECODE_START` | **单个方法参数**的版本 |
| `CLS_VER` | 整个类的版本——**v22 里没人用** |

也就是说，一个类的**方法内部**有版本保护，
但**类与 OSD 之间**没有。这两者不是一回事，
老文章里常把它们混着讲。

## 12.8 新架构：v22 里同时在长的五样东西

Ceph 的主线代码不是一次大重构完成的，而是**新东西和老东西并存**，
新东西一点点把老东西的职责接过去。这一节把 v22 树里最显眼的五样列出来，
每一样都回答三个问题：它是什么、它替换掉什么、它到什么程度了。

### 12.8.1 总表

| 新东西 | 目录 | 替换的是 | v22 状态 |
| --- | --- | --- | --- |
| msgr2 | `src/msg/async/` | 老的 Simple/PipeMessenger | 默认开启，可回退 v1 |
| crimson | `src/crimson/` | 整个经典 OSD | 需 `-DWITH_CRIMSON=ON`，**默认不编** |
| kv | `src/kv/` | BlueStore 和 mon 里的私有 KV 实现 | 已被 BlueStore、mon 采用 |
| blk | `src/blk/` | BlueStore 里的私有块设备层 | 已被 BlueStore、RBD PWL、SeaStore 采用 |
| neorados | `src/neorados/` | librados 的 C++ 接口 | 新 API，已有部分 class 封装 |

### 12.8.2 msgr2：消息层的第二次实现

v22 里 `src/msg/` 下有两套消息实现：`src/msg/`（老）
和 `src/msg/async/`（新）。新的那套叫 **AsyncMessenger**
（`src/msg/async/AsyncMessenger.h:AsyncMessenger`）。

它的核心特征是**全异步**：连接由 `Stack` / `Event` / `PosixStack`
驱动（`src/msg/async/Stack.h`、`Event.h`、`PosixStack.h`），
一帧数据的收发在 `src/msg/async/frames_v2.cc`，
协议状态机在 `src/msg/async/ProtocolV2.cc`。

`Messenger::create()` 现在直接造 `AsyncMessenger`
（`src/msg/Messenger.cc:create`）：

```cpp
    return new AsyncMessenger(cct, name, type, std::move(lname), nonce);
```

开关是 `ms_bind_msgr2`（`src/common/options/global.yaml.in`）：

```yaml
- name: ms_bind_msgr2
  type: bool
  level: advanced
  desc: Bind servers to msgr2 (nautilus+) protocol address(es)
  default: true
```

**默认已经是 true**。但 v1 并没有被删掉，
`ms_bind_msgr1` 还在，而且 `should_use_msgr2()`
（`src/msg/async/AsyncMessenger.cc:should_use_msgr2`）里有一段很讲究的逻辑：

```cpp
bool AsyncMessenger::should_use_msgr2()
{
  // if we are bound to v1 only, and we are connecting to a v2 peer,
  // we cannot use the peer's v2 address. otherwise the connection
  // is assymetrical, because they would have to use v1 to connect
  // to us, and we would use v2, and connection race detection etc
  // would totally break down (among other things).  or, the other
  // end will be confused that we advertise ourselve with a v1
  // address only (that we bound to) but connected with protocol v2.
```

**v1 和 v2 可以共存**，但一个进程要么全 v1 要么全 v2，
不能对不同对端用不同协议。`ms_bind_msgr2` 和 `ms_bind_msgr1`
控制的是「绑定哪些地址」，不是「连的时候用哪个协议」。

### 12.8.3 crimson：用 seastar 重写 OSD

crimson 是用 [seastar](https://seastar.io/) 写的 OSD。
它的目录结构是照着经典 OSD 抄的，
所以 `src/crimson/osd/` 下面有 `osd.cc`、`osd.h`、`ops_executer.cc`
这些同名文件。

**它对对象类的支持是最值得看的地方**，因为它逼着 Ceph 把
objclass 框架拆成了两半：

| 部分 | 经典 OSD | crimson |
| --- | --- | --- |
| 装载与注册 | `src/osd/ClassHandler.h` | **同一份** |
| 执行侧胶水 | `src/osd/objclass.cc`（787 行） | `src/crimson/osd/objclass.cc`（574 行） |
| 分发 | `src/osd/PrimaryLogPG.cc` | `src/crimson/osd/ops_executer.cc` |

`ClassHandler` 被两边共用。crimson OSD 启动时照样调它
（`src/crimson/osd/osd.cc:log_client`）：

```cpp
  if (local_conf()->osd_open_classes_on_start) {
    const int r = ClassHandler::get_instance().open_all_classes();
```

调用 class 的地方在 `src/crimson/osd/ops_executer.cc:do_execute_op`：

```cpp
  case CEPH_OSD_OP_CALL:
    return this->do_op_call(osd_op);
```

`do_op_call` 里有一段注释说明了 seastar 特有的坑
（`src/crimson/osd/ops_executer.cc:do_op_call`）：

```cpp
  // NOTE: opening a class can actually result in dlopen(), and thus
  // blocking the entire reactor. Thankfully to ClassHandler's cache
  // this is supposed to be extremely infrequent.
  ClassHandler::ClassData* cls;
  int r = ClassHandler::get_instance().open_class(cname, &cls);
```

**`dlopen` 会阻塞整个 reactor**。在经典 OSD 里这只是卡一个线程，
在 seastar 里会卡住这个核上的所有协程。
类框架的「缓存已加载的类」这个设计在这里从优化变成了必需。

方法执行被包在 `interruptor::async` 里
（`src/crimson/osd/ops_executer.cc:do_op_call`）：

```cpp
    [this, method, indata=std::move(indata)]() mutable {
      ceph::bufferlist outdata;
      auto cls_context = reinterpret_cast<cls_method_context_t>(this);
      const auto ret = method->exec(cls_context, indata, outdata);
      return std::make_pair(ret, std::move(outdata));
    }
```

**进度说明**：crimson 默认**不编译**
（`CMakeLists.txt`：`option(WITH_CRIMSON "Build Crimson components" OFF)`），
而且要求 GCC 13 以上（`src/CMakeLists.txt`）。

它还自带一整套存储后端：`src/crimson/os/seastore/`（SeaStore）、
`src/crimson/os/alienstore/`、`src/crimson/os/cyanstore/`。

### 12.8.4 kv：把 KV 存储抽成公共层

`src/kv/KeyValueDB.h` 定义了一个抽象 KV 接口
（`class KeyValueDB` 在 `src/kv/KeyValueDB.h:KeyValueDB`），
核心是一组虚函数：

```cpp
  virtual void set(...);
  virtual void rmkey(...);
  virtual void rmkeys_by_prefix(...);
  virtual void rm_range_keys(...);
  virtual void merge(...);
  virtual int init(std::string option_str="") = 0;
  virtual int open(std::ostream &out, const std::string& cfs="") = 0;
  virtual int submit_transaction(Transaction) = 0;
  virtual int get(...);
```

实现有 `src/kv/RocksDBStore.h`（RocksDB）和
`src/kv/rocksdb_cache/`（缓存层）。

**谁在用**：

| 使用者 | 位置 |
| --- | --- |
| BlueStore | `src/os/bluestore/BlueStore.h:db`（`KeyValueDB *db`） |
| BlueStore 的 freelist | `src/os/bluestore/BitmapFreelistManager.h` |
| monitor | `src/mon/MonitorDBStore.h:MonitorDBStore` |
| monitor 备份 | `src/mon/MonitorBackup.h` |

**它的意义**：BlueStore 的元数据（onode、omap、freelist）
本来是 BlueStore 自己的私有实现，monitor 的元数据是另一套。
抽出 `KeyValueDB` 之后，两边可以用同一个 RocksDB 后端，
也让 `src/test/objectstore/` 下的测试能跑在内存 KV 上。

**它的局限**：`KeyValueDB` 只是 KV 接口，
**不是对象存储接口**。对象语义（extent、快照、事务）
还是 BlueStore 自己的。

### 12.8.5 blk：把块设备层抽成公共层

`src/blk/BlockDevice.h` 是块设备的抽象层
（`class BlockDevice` 在 `src/blk/BlockDevice.h:BlockDevice`），
底下有 `src/blk/kernel/`（内核 AIO）和 `src/blk/spdk/`（SPDK）两套实现。

**谁在用**：

| 使用者 | 位置 |
| --- | --- |
| BlueStore 的 BlueFS | `src/os/bluestore/BlueFS.h` |
| SeaStore | `src/crimson/os/seastore/random_block_manager/rbm_device.h` |
| RBD 的 PWL 缓存 | `src/librbd/cache/pwl/ssd/WriteLog.h` |

**它的意义和 `kv` 一样**：把「怎么和块设备打交道」从
BlueStore 里抽出来，让 SeaStore 和 RBD 的写缓存日志也能用。
这直接支撑了 SPDK 用户态驱动这条路。

### 12.8.6 neorados：新的客户端 API

`src/neorados/` 是 v22 里新增的一套 C++ 客户端 API，
公共头文件在 `src/include/neorados/RADOS.hpp`，
实现是 `src/neorados/RADOS.cc` 和 `src/neorados/RADOSImpl.cc`。

它和 librados 最大的区别是**异步**：
基于 Boost.Asio，用 `co_await` 写协程。

```cpp
namespace neorados::cls {
...
}
```

`src/neorados/cls/` 下已经有四个 class 的类型化封装：
`version.h`、`fifo.h`、`log.h`、`sem_set.h`。

看 `src/neorados/cls/version.h:set` 就能明白它比 librados 好在哪：

```cpp
[[nodiscard]] inline auto set(const obj_version& ver)
{
  buffer::list in;
  cls_version_set_op call;
  call.objv = ver;
  encode(call, in);
  return ClsWriteOp{[in = std::move(in)](WriteOp& op) {
    op.exec(::cls::version::method::set, in);
  }};
}
```

**参数类型是 `obj_version&`，不是 `bufferlist&`**。
编码由 `cls_version_set_op` 这个结构体负责，
调用方根本不用碰字节。

底层还是同一套 `cls_traits.hpp`（`src/neorados/cls/version.h:set`）：

```cpp
#include "cls/version/cls_version_ops.h"
#include "cls/version/cls_version_types.h"
```

`op.exec(::cls::version::method::set, in)` 里的 `method::set`
就是一个 `ClsMethod<Tag, ClassId>` 常量。

通用调用模板在 `src/neorados/cls/common.h:exec`，
它把「异步执行 + 解码 + 交给回调」这件事封成一个协程：

```cpp
template<std::default_initializable Rep, typename Req,
         std::invocable<Rep&&> F,
         std::default_initializable Ret = std::invoke_result_t<F&&, Rep&&>,
         boost::asio::completion_token_for<
           detail::return_sig_t<Ret>> CompletionToken,
         typename Tag, typename ClassID>
auto exec(
  RADOS& r,
  Object oid,
  IOContext ioc,
  const ClsMethod<Tag, ClassID>& method,
  const Req& req,
  F&& f,
  CompletionToken&& token)
```

内部用 `asio::experimental::co_composed` 把整个流程写成协程。

**进度说明**：neorados 的 class 封装只覆盖了四个类。
librados 仍然是主力客户端库。

### 12.8.7 这五样东西合起来说明什么

把它们排在一起，能看出 Ceph 的一条主线：

```mermaid
flowchart TD
    M["消息层<br/>msgr2"] --> O["OSD<br/>crimson"]
    O --> S["存储层<br/>kv / blk"]
    S --> C["客户端<br/>neorados"]
    C --> Y["对象类<br/>cls_traits 类型化"]
```

| 层次 | 老实现 | 新实现 | 状态 |
| --- | --- | --- | --- |
| 消息 | `src/msg/` SimpleMessenger | `src/msg/async/` | 新的是默认 |
| OSD | `src/osd/` 经典 OSD | `src/crimson/osd/` | 新的是可选 |
| 元数据 KV | BlueStore 私有 | `src/kv/` | 已经共用 |
| 块设备 | BlueStore 私有 | `src/blk/` | 已经共用 |
| 客户端 | `src/librados/` | `src/neorados/` | 并行发展中 |
| 对象类调用 | 手写字符串 + flag | `cls_traits.hpp` 类型化 | 新的已被两边采用 |

**最有意思的一格在表格末尾**：
`cls_traits.hpp` 这个「类型化的 class 调用」
既被老客户端 `librados.hpp` 用，也被新客户端 `neorados` 用。
**新旧两边共用同一个抽象**，这让迁移变得可行——
先换调用方式（类型化），再换底层实现（neorados）。

而对象类框架本身**没有大改**：`ClassHandler` 被经典 OSD 和 crimson 共用，
`.so` 还是 `.so`，`dlopen` 还是 `dlopen`。
**插件机制活下来了，换的是它跑在哪上面。**

## 12.9 动手

### 12.9.1 看一个集群里装了哪些类

```bash
# 类目录在哪
ceph config get osd osd_class_dir
# 输出类似：/usr/lib/ceph/rados-classes

# 目录里就是这些 .so
ls -l $(ceph config get osd osd_class_dir)
# libcls_cas.so  libcls_hello.so  libcls_rbd.so  libcls_rgw.so  ...

# 白名单
ceph config get osd osd_class_load_list
ceph config get osd osd_class_default_list
```

**注意**：`ls` 出来的 `.so` 数量可能多于白名单里的名字。
文件在磁盘上不等于能被加载（见 12.2.2）。

v22 **没有** `ceph osd class ls` 这个命令。
`ceph osd crush class ls` 是另一回事——那说的是
**设备类**（hdd / ssd），不是对象类。

### 12.9.2 打开 class 的日志

class 的日志走的是 `objclass` 这个日志子系统
（`src/common/subsys.h`）：

```cpp
SUBSYS(objclass, 0, 5)
```

默认级别是 5，基本看不到东西。想看 `cls_hello` 往里写了什么：

```bash
ceph config set osd debug objclass 20
```

**注意**：老文章里写的 `debug_objclass = 20` 在 v22 里
**已经不是配置项了**（`src/vstart.sh` 里还留着这一行，
但那是开发脚本）。现在是 `debug objclass = 20`。

### 12.9.3 调一个内置的类

`rados` 命令行**没有通用的 class 调用命令**，
但它带了一整套 `cls_lock` 的封装：

```bash
rados -p <pool> lock list <oid>       # 列出对象上的锁
rados -p <pool> lock info <oid> <lock_name>
rados -p <pool> lock get <oid> <lock_name> <cookie> <tag>
rados -p <pool> lock break <oid> <lock_name> <cookie> <tag>
```

这四个子命令的实现在 `src/tools/rados/rados.cc:do_lock_cmd` 起的
`do_lock_cmd()` 里，走的是 `rados::cls::lock::`
（`src/cls/lock/cls_lock_client.cc`）。

**这就是一次真实的 `CEPH_OSD_OP_CALL`**：
`rados` 调 `cls_lock` 的方法，OSD 加载 `libcls_lock.so`，
在对象的事务里改锁状态。

### 12.9.4 写一个最小的 client

想调任意一个类，得自己写几行代码。用 v22 的类型化接口：

```cpp
#include <rados/librados.hpp>
#include "cls/version/cls_version_ops.h"
#include "include/rados/cls_traits.hpp"

// ...
librados::ObjectWriteOperation op;
cls_version_inc_op call;
ceph::buffer::list in;
encode(call, in);
op.exec(::cls::version::method::inc, in);   // 编译期就会检查 flag
ioctx.operate(op, &omap, &outdata, &prval);
```

`op.exec(method::inc, in)` 这一行，
`method::inc` 的类型是 `ClsMethod<RdWrTag, ClassId>`，
所以它既能加进读 op 也能加进写 op，
而 `ObjectOperation::exec`（只读）会 `static_assert` 拒绝它。

**把 `inc` 换成 `version::method::read` 试试，
在 `ObjectOperation` 上编译就过不去**——
这就是 `cls_traits.hpp` 带来的编译期保护。

### 12.9.5 GDB 断点表

| 断点 | 想看什么 |
| --- | --- |
| `ClassHandler::open_class` | 类是怎么被打开的、有没有走 `dlopen` |
| `ClassHandler::_load_class` | `.so` 路径怎么拼的、`dlsym` 结果 |
| `ClassHandler::ClassData::register_cxx_method` | 方法是怎么进表的 |
| `ClassHandler::ClassMethod::exec` | 方法真正被调用的那一刻 |
| `PrimaryLogPG::do_osd_ops` | op 分派（`case CEPH_OSD_OP_CALL` 在 6689 行附近） |
| `PrimaryLogPG::do_osd_ops` | class 的写操作怎么进同一个事务 |
| `cls_cxx_write_full` | class 的写怎么变成 `CEPH_OSD_OP_WRITEFULL` |
| `OpInfo::set_from_op`（`osd_op_util.cc:set_from_op`） | RD/WR 标志是怎么定下来的 |

一条有用的命令：

```
(gdb) set logging file /tmp/cls.log
(gdb) b src/osd/PrimaryLogPG.cc:6727
(gdb) c
```

`PrimaryLogPG.cc:do_osd_ops` 是 `method->exec(...)` 那一行，
在这里 `p cname` / `p mname` 能直接看到是哪个类的哪个方法。

### 12.9.6 源码阅读顺序

想从零读懂对象类，建议这个顺序：

1. `src/include/rados/objclass.h` —— 公共 API 声明，192 行
2. `src/include/rados/cls_flags.hpp` + `cls_traits.hpp` —— flag 和类型化，37 + 37 行
3. `src/cls/hello/cls_hello_ops.h` —— 方法表的写法，32 行
4. `src/cls/hello/cls_hello.cc` —— 一个完整的类，360 行
5. `src/osd/ClassHandler.h` —— 装载和注册，127 行
6. `src/osd/ClassHandler.cc` —— 装载实现，重点看 `_load_class`
7. `src/osd/objclass.cc` —— 胶水层，787 行
8. `src/osd/PrimaryLogPG.cc` 的 6689-6745 —— 分派和调用
9. `src/osd/osd_op_util.cc` 的 195-235 —— flag 的确定

**前四步加第五步大概两千行**，读完就能回答本章开头的八个问题。

### 12.9.7 相关测试文件

| 文件 | 测什么 |
| --- | --- |
| `src/test/testclass.cc` | 树里的 class 示例 |
| `src/test/barclass.cc` | 另一个示例 |
| `src/test/fooclass.cc` | 又一个示例 |
| `src/test/cls_hello/` 等 20 个目录 | 每个类一个测试目录 |

`src/test/testclass.cc` 这三个文件是**读 class 怎么写最快的办法**——
比任何文档都直接。

## 12.10 小结

1. **对象类是 OSD 里的插件**，编译成 `libcls_<名字>.so`，
   被 `dlopen` 进来，在对象的读写路径上执行。
2. **装载**走 `ClassHandler::_load_class()`：
   拼路径 → `dlopen` → 读 `class_deps` 依赖 → 调 `__cls_init`。
3. **两张白名单**：`osd_class_load_list` 管能不能加载，
   `osd_class_default_list` 管能不能被客户端调用。
   两张表都默认不含 `lua` 和 `sdk`。
4. **v22 没有类的 ABI 版本协商**。`CLS_VER` 展开的符号没人读；
   真正的版本保护在方法参数的 `ENCODE_START` / `DECODE_START` 里。
5. **调用**分两遍：`OpInfo::set_from_op()` 提前打开类、定下 RD/WR/PROMOTE 标志；
   `PrimaryLogPG::do_osd_ops()` 里 `method->exec()` 真正调用。
   老代码里的 `init_op_flags()` 在 v22 已改名，只在一条注释里还留着。
6. **类名和方法名在报文里占 8 个字节**（`op.cls` 四个字段），
   同时又拼在 `indata` 开头，各存一份。
7. **RD / WR / PROMOTE 三个 flag 管三件事**：
   能不能读、能不能写、能不能被代理到冷层。
   声明和实际行为不符会被 `-EIO` 打掉。
8. **写方法成功时必须返回 0 且不带输出**，
   否则 op 重放的结果就不确定，幂等性没了。
9. **class 的写操作和客户端请求共享同一个 `PGTransaction`**——
   原子性就是这么来的。
10. **class 能看到的 API 有 40 个**，都在 `src/osd/objclass.cc`：
    生命周期、数据、xattr、omap、快照、gather 都在里面。
11. **`cls_cas` 已经被内化进 PG**：`PrimaryLogPG::refcount_manifest()`
    直接构造 `cas` 调用，PG 还引用了 class 的参数结构体。
12. **`cls_rbd` 把 9 个元数据 key 放在 omap 里**，
    一次 `cls_cxx_map_set_vals()` 写入，保证要么全写要么不写。
13. **新架构有五样**：msgr2（默认开）、crimson（默认不编）、
    kv 和 blk（已被多方共用）、neorados（并行发展中）。
14. **对象类框架本身没被推翻**：`ClassHandler` 被经典 OSD 和 crimson 共用。
    变的是它跑在哪上面，以及调用方式怎么类型化。

## 12.11 v22 对照表

| 老文章里通常这么写 | v22（本树）实际是 |
| --- | --- |
| `src/common/ObjectClassLoader.{h,cc}` 负责加载 class | **这个文件不存在**。对应物是 `src/osd/ClassHandler.h` / `ClassHandler.cc` |
| `CLS_VER(maj,min)` 用来协商类的版本 | 宏还在（`src/include/rados/objclass.h:CLS_VER`），但 `__cls_ver_maj/min` **全树无人读取** |
| `CLS_NAME(hello)` 的符号被用来核对类名 | `__cls_name` 也**无人读取**；类名靠 `cls_register(ClassId::name, ...)` 显式传 |
| 客户端调类要拼「类名 + 方法名 + 参数」 | 还是这样，但 `op.cls` 里**另有一份**长度字段（`src/include/rados.h:ceph_osd_op`） |
| 调类用 `Objecter::call(cname, method, in)` | 还在（`src/osdc/Objecter.h:call`），但 librados 公开接口换成了类型化的 `exec(ClsMethod<Tag, ClassID>&, ...)` |
| `debug_objclass = 20` 打开 class 日志 | **这个配置项不存在了**。现在是 `debug objclass = 20`（子系统在 `src/common/subsys.h`） |
| `ceph osd class ls` 能列出对象类 | **v22 没有这个命令**。只能 `ls $(ceph config get osd osd_class_dir)` |
| class 编译产物在 `build/lib/cls_*.so` | 装到 `{libdir}/rados-classes/libcls_<名字>.so`（`src/cls/CMakeLists.txt`），**所有类共用一个 CMakeLists** |
| `osd_class_load_list` 决定类能否被调用 | 分成两张表：`osd_class_load_list` 管加载，`osd_class_default_list` 管客户端能否调用 |
| 类之间可以互相调用（`cls_call`） | 还在（`src/osd/objclass.cc:cls_call`），但 **gather 那套 API（`cls_cxx_gather`）没有内置类在用** |
| class 的 ABI 有版本号，和 OSD 协商 | **没有协商机制**。类的兼容性靠「同一个 Ceph 版本编译」这条约定 |
| `cls_rbd` 的元数据写在对象头部 | 新格式写在 **omap**（`size` / `features` / `object_prefix` 等 9 个 key，`src/cls/rbd/cls_rbd.cc:op_features_get`）；对象头部那段文本是 **v1 老格式** |
| object class 只在经典 OSD 上跑 | crimson 也支持，用**同一份** `ClassHandler`（`src/crimson/osd/osd.cc:clog`），但胶水层是另一份实现（`src/crimson/osd/objclass.cc`） |
| `cls_rgw` 和 `cls_cephfs` 各写一套 | 还在（`src/cls/rgw/cls_rgw.cc` 5522 行，`src/cls/cephfs/cls_cephfs.cc` 218 行） |
| 客户端调类要自己编码参数 bufferlist | v22 可以用 `cls_*_ops.h` 里的结构体 + `neorados` 的类型化封装（`src/neorados/cls/`） |

---

## 12.12 相关阅读与源码入口

想动手改一个 class，或者追一条调用链，按这个顺序打开文件：

| 顺序 | 文件 | 行数 | 看什么 |
| --- | --- | --- | --- |
| 1 | `src/include/rados/objclass.h` | 192 | 公共 API 和三个宏 |
| 2 | `src/include/rados/cls_flags.hpp` | 4 | RD / WR / PROMOTE |
| 3 | `src/include/rados/cls_traits.hpp` | 37 | 类型化的方法表 |
| 4 | `src/cls/hello/cls_hello_ops.h` | 32 | 方法表怎么写 |
| 5 | `src/cls/hello/cls_hello.cc` | 360 | 一个完整的类 |
| 6 | `src/osd/ClassHandler.h` | 127 | 装载和注册的数据结构 |
| 7 | `src/osd/ClassHandler.cc` | 353 | `_load_class()` 的实现 |
| 8 | `src/osd/objclass.cc` | 787 | 40 个胶水函数 |
| 9 | `src/osd/PrimaryLogPG.cc` 6509-6745 | 约 240 | 分派和调用 |
| 10 | `src/osd/osd_op_util.cc` 121-235 | 约 115 | 标志怎么定下来 |

**改一个类要动的文件，通常只有三个**：

1. `src/cls/<类名>/cls_<类名>_ops.h` —— 声明方法名和 flag，
   定义参数结构体；
2. `src/cls/<类名>/cls_<类名>.cc` —— 实现方法，在 `CLS_INIT` 里注册；
3. `src/cls/CMakeLists.txt` —— **所有类共用这一个文件**，
   每个类一段 `add_library(cls_<类名> SHARED ...)`，
   装到 `${CMAKE_INSTALL_LIBDIR}/rados-classes`
   （`src/cls/CMakeLists.txt`）。

**找 class 的测试**：

- `src/test/testclass.cc`
- `src/test/barclass.cc`
- `src/test/fooclass.cc`
- `src/test/cls_hello/`、`src/test/cls_cas/`、`src/test/cls_rbd/` 等

**下一个可以自己试的方向**：
给 `cls_hello` 加一个方法，把它的 flag 从 `RD` 改成 `RD | WR`，
然后用 `bad_reader` 的路子跑一遍，看 `-EIO` 是怎么打出来的。
这条路径能把本章的四个标志、事务边界和错误处理串起来。

---

上一章：[11 CephFS 与 RGW：RADOS 之上加了什么](./11-CephFS与RGW.md)
返回：[Ceph 源码学习之路](../../L1-getting-started/ceph源码学习之路.md)
