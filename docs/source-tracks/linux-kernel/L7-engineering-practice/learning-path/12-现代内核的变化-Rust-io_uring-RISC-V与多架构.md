---
description: "内核这十几年换掉的东西：Rust 进了内核、io_uring 把系统调用换成提交队列、RISC-V 等新架构不断加入。本文按 v7.4 源码树拆开 rust/ 目录与 module! 宏、io_uring 的三个系统调用与 opcode 表、SBI 与 RISC-V 特权级，和 sched_ext。"
---

# 现代内核的变化：Rust、io_uring、RISC-V 与多架构

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：三条主线的全景（Rust 来了、异步 I/O 来了、架构变多）；Rust for Linux 的目录骨架、`module!` 宏的展开、内核 Rust 与用户态 Rust 的差别、树里已经有哪些真实 Rust 实现；io_uring 的 SQ/CQ 共享内存模型、三个系统调用、opcode 表的组织方式、IO_LINK/固定文件/注册缓冲、SQPOLL、io-wq、URING_CMD，以及「到底减少了什么」；多架构的分层与 `arch/` 清单、RISC-V 的特权级与 SBI、x86/arm64/riscv 对照；C/Rust/异步三套范式共存与 sched_ext；六个可复现实验与 GDB 断点；v7.4 变化对照表。 | 2026-12-06 |

> 目标：把「内核这十几年换掉了什么」落到具体文件与行号这一层。读完你应该能回答：
> Rust 在内核里到底解决了什么问题，它和用户态 Rust 差在哪、`module!` 宏展开成了什么？
> io_uring 相比 `read()`/`write()` 到底省掉了什么（系统调用？拷贝？上下文切换？），
> SQPOLL 和 io-wq 各自的代价是什么？
> `IORING_OP_URING_CMD` 为什么说是 io_uring 最有意思的一步？
> `arch/` 下现在有几个架构，每个架构必须自己实现哪几样东西？
> RISC-V 上的内核为什么必须经过 SBI？它的特权级和 x86 差在哪？
> 同一个内核里 C 的老写法、Rust 的新写法、io_uring 的异步写法是怎么共存的，
> 什么时候该用哪一种？
>
> 本文所有行号基于 `/work/ai/cwork/linux-v7.4-rc3`（Linux `v7.4.0-rc3`，
> `git describe` 为 `v7.4-rc3-149-g666539eecdf4`）。
> 上一章讲观测与调试；这一章讲内核这十几年换掉的东西。

## 12.1 全景：内核这十几年变了什么

先把三条主线摆开。这一章不是三个话题的拼盘 —— 它们回答的是同一个问题：
**内核的基本假设换没换。**

| 主线 | 换掉的东西 | 这棵树里的证据 | 属于「换写法」还是「换模型」 |
| --- | --- | --- | --- |
| **Rust 来了** | 「内核代码一定是 C」这个前提 | `rust/` 下 710 个文件、414 个 `.rs`；全树 568 个 `.rs`；`drivers/gpu/nova-core/`、`drivers/android/binder/` 已经是完整驱动 | **换写法为主**，但顺带换了「抽象怎么写」 |
| **异步 I/O 来了** | 「一个操作 = 一次系统调用 = 一次阻塞等待」 | `io_uring/` 91 个条目、约 2.9 万行；`include/uapi/linux/io_uring.h` 里的 `enum io_uring_op` 已经 65 个 opcode | **换模型**：请求进了队列，完成从队列出来 |
| **架构变多** | 「x86 + ARM」二元结构 | `arch/` 下 21 个架构目录，从 alpha 到 xtensa；RISC-V、loongarch 是近十年新增的 | **换规模**：分层没变，但每层要照顾的架构数翻了几倍 |

三条主线的共同点是：**它们都不是推翻重来，而是「老代码继续跑，新东西用新写法」**。
C 的老范式仍然统治着 95% 的内核代码；`read()` 仍然是绝大多数程序的选择；
x86 仍然是绝大多数服务器的架构。变化发生在**增量**上。

而这一章要回答的核心问题是：**这些增量变化，哪些只是「换个写法」，哪些真的换了「模型」？**

| 变化 | 表面现象 | 深层判断 |
| --- | --- | --- |
| Rust 写驱动 | 语法变了 | **写法变了，模型没变**：还是 `struct file_operations` 那套，只是用 trait 表达 |
| io_uring | 少了几次系统调用 | **模型变了**：控制反转 —— 谁来发起、谁来完成、谁被唤醒，全变了 |
| RISC-V 加入 | 多一个 `arch/` 目录 | **规模变了**：暴露的是「通用层 / 架构层」这条缝有多宽 |
| sched_ext | 多一个调度类 | **模型变了**：调度策略本身变成了可运行时加载的 BPF 程序 |

下面按「Rust → io_uring → 多架构」的顺序展开，最后回到「三套范式怎么共存」。

```mermaid
flowchart LR
    A["内核<br/>v7.4.0-rc3"] --> B["Rust for Linux<br/>rust/ 710 文件"]
    A --> C["io_uring<br/>91 文件 2.9 万行"]
    A --> D["多架构<br/>arch/ 21 个目录"]
    B --> B1["rust/kernel<br/>抽象层 crate"]
    B --> B2["rust/macros<br/>过程宏"]
    B --> B3["rust/helpers<br/>C 侧辅助函数"]
    B --> B4["rust/bindings<br/>bindgen 生成"]
    C --> C1["SQ/CQ 共享内存环"]
    C --> C2["sqpoll.c / io-wq.c"]
    C --> C3["uring_cmd.c"]
    D --> D1["arch/riscv<br/>S-mode + SBI"]
    D --> D2["arch/arm64"]
    D --> D3["arch/x86"]
```

## 12.2 Rust for Linux：内核里为什么要有 Rust

### 12.2.1 动机：不是「Rust 更新鲜」，是 C 的三笔账

内核用 C 写了三十年，不是因为 C 好，而是因为**改不动了**。Rust 进内核要解决的是三笔具体的账：

| 账 | C 里的样子 | Rust 里的样子 | 能挡掉什么 |
| --- | --- | --- | --- |
| **内存安全** | `kmalloc` 拿到裸指针，谁负责释放靠人记 | `Box<T>` / `KVec<T>` 有所有权，类型系统保证释放 | use-after-free、double-free、越界写 |
| **并发安全** | 手写 `spin_lock` + 手写引用计数，忘了加锁就是竞态 | `Send`/`Sync` 是类型的一部分，`&T` 不是 `Sync` 就编译不过 | 数据竞争、漏解锁 |
| **抽象能力** | 只能用 C 的「结构体 + 函数指针」模拟 trait，vtable 得手写 | trait + 泛型 + 关联类型，`#[vtable]` 宏能自动生成 C 侧 vtable | 样板代码、接口演进困难 |

注意第三行：**Rust 带来的最大收益可能不是安全，而是「能不能表达复杂接口」**。
`rust/macros/vtable.rs` 里的 `#[vtable]` 属性宏就是干这个的 —— 它把 Rust trait
翻译成 C 侧的函数指针表，并且给每个方法生成一个 `HAS_*` 关联常量，
让「这个实现有没有覆盖某个可选方法」变成编译期可查的事。

但也要说清楚 Rust **没有**解决的问题：

| 问题 | Rust 能解决吗 |
| --- | --- |
| 逻辑错误（算法写错、锁顺序写错） | 不能。Rust 保证的是「内存怎么用」，不是「逻辑怎么想」 |
| 竞态（两个线程同时改一份逻辑状态） | 部分能。`Send`/`Sync` 挡住的是「类型层面的非法共享」，不是「时序层面的错误」 |
| 性能 | 不能白拿。内核里 Rust 编译产物要过 `-Zallow-features` 白名单（见 12.2.3），优化空间比用户态窄 |
| 一次写对 | 不能。`unsafe` 块的存在就说明编译器有管不到的地方 |

### 12.2.2 `rust/` 目录骨架

`rust/` 这棵树的结构本身就在说明设计意图：

| 子目录 | 是什么 | 关键文件 | 行数量级 |
| --- | --- | --- | --- |
| `rust/kernel/` | **抽象层**：内核 API 的 Rust 包装，编译成 `kernel` crate | `rust/kernel/lib.rs`、`rust/kernel/module.rs`、`rust/kernel/alloc.rs` | 单文件几百到几千行 |
| `rust/macros/` | **过程宏**：`module!` / `vtable` / `export` / `kunit_tests` 等 | `rust/macros/lib.rs`、`rust/macros/module.rs`、`rust/macros/vtable.rs` | 每个宏一个文件 |
| `rust/helpers/` | **C 侧辅助函数**：给 Rust 用的 C 函数薄包装 | `rust/helpers/atomic.c` 等 69 个 `.c` | 每个几十行 |
| `rust/bindings/` | **bindgen 生成的 C 结构体/函数绑定** | `rust/bindings/lib.rs`、`rust/bindings/bindings_helper.h` | 生成的代码进 `.gitignore` |
| `rust/uapi/` | **uapi 头的 Rust 绑定** | `rust/uapi/lib.rs`、`rust/uapi/uapi_helper.h` | 很小 |
| `rust/Makefile` | **构建接入** | —— | 几十行 |

一个容易忽略的事实是：**`rust/kernel/` 不是「Rust 版内核」，而是「内核 API 的 Rust 外观」**。
`rust/kernel/lib.rs` 用 `pub mod` 把内核的各个子系统各开了一个模块：

```rust
// rust/kernel/lib.rs:46-66
pub mod acpi;
pub mod alloc;
#[cfg(CONFIG_AUXILIARY_BUS)]
pub mod auxiliary;
pub mod bitfield;
pub mod bitmap;
pub mod bits;
#[cfg(CONFIG_BLOCK)]
pub mod block;
pub mod bug;
pub mod build_assert;
pub mod clk;
#[cfg(CONFIG_CONFIGFS_FS)]
pub mod configfs;
pub mod cpu;
#[cfg(CONFIG_CPU_FREQ)]
pub mod cpufreq;
pub mod cpumask;
pub mod cred;
pub mod debugfs;
pub mod device;
```

整个文件里有 91 个 `pub mod` / `pub use` 声明（86 个 `pub mod` + 5 个 `pub use`） —— 也就是说 **kernel crate 基本覆盖了内核的每一个子系统**。

但覆盖的是「接口」，不是「实现」：绝大多数模块的函数体只有几行，
内容是「把参数转成 C 的样子，调用 C 侧的函数」（在 Rust 里叫 *bindings*），
或者「把 C 的结构体包成一个 Rust 类型」（在 Rust 里叫 *abstraction*）。

这个区分在官方文档里写得很清楚：

```text
// Documentation/rust/general-information.rst:67-77
Abstractions vs. bindings
-------------------------

Abstractions are Rust code wrapping kernel functionality from the C side.

In order to use functions and types from the C side, bindings are created.
Bindings are the declarations for Rust of those functions and types from
the C side.

For instance, one may write a ``Mutex`` abstraction in Rust which wraps
a ``struct mutex`` from the C side and calls its functions through the bindings.
```

翻译成一句话：**bindings 是「C 函数的可调用声明」，abstractions 是「C 结构的 Rust 封装」**。
前者解决「怎么调」，后者解决「怎么用」。真正减少 C 代码量的，是 abstractions。

### 12.2.3 `module!` 宏：把一个 Rust 模块编进内核

Rust 侧声明一个模块长这样：

```rust
// rust/kernel/module.rs:8-16
pub trait Module: Sized + Sync + Send {
    /// Called at module initialization time.
    ///
    /// Use this method to perform whatever setup or registration your module
    /// should do.
    ///
    /// Equivalent to the `module_init` macro in the C API.
    fn init(module: &'static ThisModule) -> crate::error::Result<Self>;
}
```

对照 C 侧的写法（`include/linux/module.h:module_init`）：

```c
// include/linux/module.h:80-89
#ifndef MODULE
/**
 * module_init() - driver initialization entry point
 * @x: function to be run at kernel boot time or module insertion
 *
 * module_init() will either be called during do_initcalls() (if
 * builtin) or at module insertion time (if a module).  There can only
 * be one per module.
 */
#define module_init(x)	__initcall(x);
```

Rust 侧不用 `module_init`，而是用 `module!` 这个**过程宏**：

```rust
// rust/macros/lib.rs:134-139
#[proc_macro]
pub fn module(input: TokenStream) -> TokenStream {
    module::module(parse_macro_input!(input))
        .unwrap_or_else(|e| e.into_compile_error())
        .into()
}
```

`module!` 展开成了什么？这是理解「Rust 怎么进内核」的关键。展开分四步：

**第一步：把 `name` / `authors` / `license` 等元信息变成 `.modinfo` 段里的静态字符串。**
`ModInfoBuilder::emit_base` 干的活：

```rust
// rust/macros/module.rs:73-78
let item = quote! {
    #cfg
    #[cfg_attr(not(target_os = "macos"), link_section = ".modinfo")]
    #[used(compiler)]
    pub static #counter: [u8; #length] = *#string;
};
```

注意 `#cfg` 的两种取值：内建模块（`MODULE` 未定义）用 `module.field=value` 前缀，
可加载模块直接用 `field=value` —— 和 C 侧 `module_param` 的行为一致。

**第二步：生成 C 侧能调用的 `init_module` / `cleanup_module` 符号（可加载模块）。**

```rust
// rust/macros/module.rs:547-555
#[cfg(MODULE)]
#[no_mangle]
#[link_section = ".init.text"]
pub unsafe extern "C" fn init_module() -> ::kernel::ffi::c_int {
    // SAFETY: This function is inaccessible to the outside due to the double
    // module wrapping it. It is called exactly once by the C side via its
    // unique name.
    unsafe { __init() }
}
```

`#[link_section = ".init.text"]` 把它塞进和 C 侧 `init_module` 一样的段，
`#[no_mangle]` 保证符号名就是 `init_module` —— 于是 `insmod` 走的是**和 C 模块完全一样的那条路**，
不需要内核为 Rust 开一条特殊通道。

**第三步：生成内建模块的 initcall 指针。** 这步用的是一小段手写汇编：

```rust
// rust/macros/module.rs:485-491
let global_asm = format!(
    r#".section "{initcall_section}", "a"
    __{ident}_initcall:
        .long   __{ident}_init - .
        .previous
    "#
);
```

`.initcall6.init` 段 —— 和 C 侧 `__initcall` 宏展开的东西一模一样。
也就是说：**Rust 模块在内核里的启动时序，跟 C 模块是同一套机制**。

**第四步：生成 `ModuleMetadata` impl**，把 `THIS_MODULE` 指针绑到 Rust 类型上。
`rust/kernel/module.rs:ModuleMetadata` 就是这个契约，
`THIS_MODULE` 的类型是 `rust/kernel/module.rs:ThisModule`。

于是整个「Rust 模块 → 内核」的链路是：

| 步骤 | Rust 侧产物 | C 侧对应物 |
| --- | --- | --- |
| 元信息 | `.modinfo` 段里的静态字节串 | `MODULE_INFO()` |
| 加载入口 | `init_module` / `cleanup_module`（`#[no_mangle]`） | `init_module` / `cleanup_module` |
| 内建入口 | `.initcall6.init` 段里的 `.long` 偏移 | `__initcall(fn)` |
| 类型信息 | `impl ModuleMetadata for T` | `THIS_MODULE` / `MODULE_LICENSE` |

**Rust 模块不是「另一种模块」，它就是模块。**

### 12.2.4 内核里的 Rust 与用户态 Rust 有什么不同

这是最容易搞混的一块。用户态写 Rust 和在内核里写 Rust，差别比想象的大：

| 维度 | 用户态 Rust | 内核 Rust | 树里哪里写着 |
| --- | --- | --- | --- |
| 标准库 | `std`（有 `Vec`/`String`/`Box`/线程/文件/网络） | **只能 `core`**，没有 `std` | `rust/kernel/lib.rs:no_std` |
| 分配器 | 全局堆分配器（`malloc`） | **必须用内核的分配器**，且分 slab / vmalloc 等多档 | `rust/kernel/alloc.rs`、`rust/kernel/alloc/kbox.rs` |
| panic | 默认 unwind，可以 `catch_unwind` | **不能 unwind**，直接 `BUG()` | `rust/kernel/lib.rs:panic` |
| 线程 | `std::thread` | 只能创建内核线程，且受 `kthread` 规则约束 | `rust/kernel/task.rs` |
| 可见性 | 随便看 | 受 `EXPORT_SYMBOL` 限制 | `rust/exports.c` |
| 编译器特性 | 随便用 nightly 特性 | 只能用白名单里的四个 | `scripts/Makefile.build:rust_allowed_features` |

先看 `no_std`。`rust/kernel/lib.rs:no_std` 就一句：

```rust
// rust/kernel/lib.rs:14-14
#![no_std]
```

配套的官方说明：

```text
// Documentation/rust/general-information.rst:10-15
``no_std``
----------

The Rust support in the kernel can link only `core <https://doc.rust-lang.org/core/>`_,
but not `std <https://doc.rust-lang.org/std/>`_. Crates for use in the
kernel must opt into this behavior using the ``#![no_std]`` attribute.
```

再看 panic。内核里的 panic 处理只有 7 行，做法非常「内核」—— 打一条日志，然后 `BUG()`：

```rust
// rust/kernel/lib.rs:181-187
#[cfg(not(testlib))]
#[panic_handler]
fn panic(info: &core::panic::PanicInfo<'_>) -> ! {
    pr_emerg!("{}\n", info);
    // SAFETY: FFI call.
    unsafe { bindings::BUG() };
}
```

**没有 unwind，没有 `catch_unwind`，没有栈回溯。** 原因很实在：内核的栈不能展开，
 unwind 的展开信息要么占空间要么在栈上 unwind 不动，所以只能「一崩到底」。
这也意味着**Rust 里 `?` 传播错误是可以的，`panic` 是不行的** ——
内核 Rust 的错误处理必须走 `Result`，不能靠 panic。

分配器是另一个关键差别。用户态的 `Box<T>` 走 `malloc`；内核的 `Box<T>` 走 `kmalloc`，
而且有多个变体：

```text
// rust/kernel/alloc.rs:10-19
pub use self::kbox::Box;
pub use self::kbox::KBox;
pub use self::kbox::KVBox;
pub use self::kbox::VBox;

pub use self::kvec::IntoIter;
pub use self::kvec::KVVec;
pub use self::kvec::KVec;
pub use self::kvec::VVec;
pub use self::kvec::Vec;
```

`KBox` 是普通内核内存（`kmalloc` 语义），`KVBox` 是 `vmalloc` 语义，
`VBox` 是用户虚拟地址语义（`copy_to_user` 那一类），
`Vec` / `KVec` 同理分「内核地址」和「用户地址」两套。
**类型上区分「这块内存归谁」，这是内核特有的问题**，
用户态 Rust 不需要（用户态只有一种地址空间）。

还有一条容易忽略：**内核 Rust 只能用四个 nightly 特性**。

```makefile
// scripts/Makefile.build:342-342
rust_allowed_features := arbitrary_self_types,asm_goto,generic_arg_infer,used_with_arg
```

构建时的完整命令行：

```makefile
// scripts/Makefile.build:347-357
rust_common_cmd = \
	OBJTREE=$(abspath $(objtree)) \
	RUST_MODFILE=$(modfile) $(RUSTC_OR_CLIPPY) $(rust_flags) \
	-Zallow-features=$(rust_allowed_features) \
	-Zcrate-attr=no_std \
	-Zcrate-attr='feature($(rust_allowed_features))' \
	-Zunstable-options --extern pin_init --extern kernel \
	--extern zerocopy --extern zerocopy_derive \
	--crate-type rlib -L $(objtree)/rust/ \
	--sysroot=/dev/null \
	--out-dir $(dir $@) --emit=dep-info=$(depfile)
```

注意 `-Zcrate-attr=no_std` —— **不是每个 crate 自己写 `#![no_std]`，构建系统统一注入**。
这一条比 `rust/kernel/lib.rs:no_std` 更根本：连 `rust/macros/` 这种过程宏 crate 也被强制 `no_std`。

### 12.2.5 `rust/helpers/` 与 `rust/bindings/`：C 与 Rust 的两个交界面

Rust 要调 C 的函数，有两条路：

| 路径 | 是什么 | 谁生成 | 例子 |
| --- | --- | --- | --- |
| **bindings** | C 函数/结构体的**声明**，编译进 Rust | `bindgen` 自动生成 | `struct file`、`struct task_struct`、各种 `xxx_init()` |
| **helpers** | C 侧手写的**薄包装函数**，Rust 通过 `extern "C"` 调用 | 人写，编译进 C | `rust_helper_atomic_read()` |

`rust/bindings/lib.rs` 的核心就是两行 `include!`：

```rust
// rust/bindings/lib.rs:52-56
pub use super::bindings_helper::*;
include!(concat!(
    env!("OBJTREE"),
    "/rust/bindings/bindings_generated.rs"
));
```

`bindings_generated.rs` 是构建时由 `bindgen` 生成的（不进 git），内容是
`include/linux/*.h` 里所有结构体和函数的 Rust 声明。

「`bindings` 是自动的、`abstractions` 是手写的」这个分工，让「加一个新内核 API 给 Rust 用」
变成两件独立的事：先让 bindgen 生成声明（自动），再决定要不要写一个 Rust 封装（手动）。

`rust/helpers/` 则是相反方向：**C 侧准备一个 Rust 能安全调用的入口**。
最典型的是原子操作 —— C 的 `atomic_read()` 是宏、类型是 `int`，Rust 那边没法直接绑：

```c
// rust/helpers/atomic.c:14-18
__rust_helper int
rust_helper_atomic_read(const atomic_t *v)
{
	return atomic_read(v);
}
```

这个文件是**脚本生成**的（文件头写着 `Generated by scripts/atomic/gen-rust-atomic-helpers.sh`），
69 个 `.c` 文件覆盖了原子操作、位图、链表、字符串、同步原语等等。

每个 helper 都带 `__rust_helper` 标记，编译时会被 special-case 处理
（`rust/Makefile:CFLAGS_REMOVE_helpers` 明确关掉了 `-Wmissing-prototypes` 警告）。

### 12.2.6 树里已经有真实 Rust 实现的地方

**这是本章最该更新认知的部分：Rust 在这棵树里已经不是「框架」，而是真在跑代码。**

| 位置 | 是什么 | Rust 文件数 | 备注 |
| --- | --- | --- | --- |
| `drivers/gpu/nova-core/` | NVIDIA GSP 架构显卡的核心驱动 | 86 个 `.rs` | 分 `fb/` `fsp/` `gpu/` `mm/` `gsp/` 等子模块 |
| `drivers/gpu/drm/nova/` | 上层的 DRM 驱动 | 4 个 `.rs` | 对应 `nova-drm` 模块 |
| `drivers/gpu/drm/tyr/` | 另一条 Rust DRM 路线 | 12 个 `.rs` | 带 `fw/parser.rs`、`mmu/address_space.rs` |
| `drivers/android/binder/` | Android Binder 驱动 | 20 个 `.rs` | 有 `range_alloc/`（数组 + 树两种分配器） |
| `drivers/block/rnull/` | 块设备空实现（测试用） | 2 个 `.rs` | 带 `configfs.rs` |
| `drivers/net/phy/` | PHY 驱动 | 2 个 `.rs` | `ax88796b_rust.rs`、`qt2025.rs` |
| `drivers/cpufreq/rcpufreq_dt.rs` | cpufreq 驱动 | 1 个 `.rs` | |
| `drivers/pwm/pwm_th1520.rs` | PWM 驱动 | 1 个 `.rs` | |
| `samples/rust/` | 示例模块 | 19 个 `.rs` | `rust_minimal.rs`、`rust_driver_pci.rs` 等 |
| `mm/kasan/kasan_test_rust.rs` | KASAN 测试 | 1 个 `.rs` | |

Rust 侧也有自己的「驱动宏」，对应 C 侧的 `module_pci_driver()`：

```rust
// rust/kernel/pci.rs:168-172
macro_rules! module_pci_driver {
($($f:tt)*) => {
    $crate::module_driver!(<T>, $crate::pci::Adapter<T>, { $($f)* });
};
}
```

同族的还有 `rust/kernel/platform.rs:module_platform_driver`、
`rust/kernel/auxiliary.rs:module_auxiliary_driver`、
`rust/kernel/i2c.rs:module_i2c_driver`。

### 12.2.7 渐进路线：不是整棵树重写

把上面这些拼起来，Rust 进内核的路线图就清楚了：

| 阶段 | 做什么 | 这棵树的状态 |
| --- | --- | --- |
| 1. 基础设施 | `kernel` crate、过程宏、bindgen、helpers | ✅ 齐了（`rust/` 710 个文件） |
| 2. 抽象层 | 把内核 API 包成 Rust trait / 类型 | ✅ 基本齐了（`rust/kernel/lib.rs` 里 91 个模块声明） |
| 3. 新子系统优先用 Rust | 新写的驱动直接用 Rust | ✅ binder、nova、rnull 都是新写的 |
| 4. 老代码逐步包 Rust 外壳 | C 实现不动，外面加 Rust 壳 | ⏳ 进行中（如 `drivers/gpu/drm/tyr/fw/parser.rs`） |
| 5. 整棵树重写 | —— | ❌ **没人打算这么干，也不该这么干** |

第 5 条要特别强调：**内核不会变成 Rust 内核**。
`include/linux/` 里那几百万行 C 是要维护几十年的。
Rust 的定位是「新东西优先用 Rust，老东西用 Rust 包一层」，
这跟当年 C++ 试图进内核的失败完全不同 —— 区别在于 Rust 有 `no_std`、
有 `unsafe` 显式标注、有 ABI 稳定的 bindings 层。

`init/Kconfig` 里 `config RUST` 的依赖项也说明了这一点：

```text
// init/Kconfig:2060-2072
config RUST
	bool "Rust support"
	depends on HAVE_RUST
	depends on RUST_IS_AVAILABLE
	select EXTENDED_MODVERSIONS if MODVERSIONS
	depends on !MODVERSIONS || GENDWARFKSYMS
	depends on !GCC_PLUGIN_RANDSTRUCT
	depends on !RANDSTRUCT
	depends on !DEBUG_INFO_BTF || (PAHOLE_HAS_LANG_EXCLUDE && !LTO)
	depends on !CFI || HAVE_CFI_ICALL_NORMALIZE_INTEGERS_RUSTC
	select CFI_ICALL_NORMALIZE_INTEGERS if CFI
	depends on !KASAN || CC_IS_CLANG
	depends on !KASAN_SW_TAGS || RUSTC_VERSION >= 109600
```

注意 `depends on !GCC_PLUGIN_RANDSTRUCT`、`depends on !KASAN || CC_IS_CLANG`、
`depends on !DEBUG_INFO_BTF || ...` 这些约束 —— **每一个都对应「某个 C 侧工具链特性和 Rust 不兼容」**。

Rust 在内核里不是「多一种语言」，它是一套和 C 工具链抢地盘的独立工具链，
每个安全加固特性都要单独适配。这是它推广得慢的根本原因。

## 12.3 io_uring：把系统调用换成提交队列

### 12.3.1 传统模式 vs io_uring 模式

传统 `read()` 的路径是这样的：

```text
用户态 read(fd, buf, n)
  → 系统调用（陷入内核）
    → VFS 查路径 / 查 inode
      → 准备 iovec
        → 拷数据到用户缓冲（copy_to_user）
          → 等待数据就绪（可能睡眠）
            → 唤醒
  → 返回
```

一次操作 = 一次陷入 = 一次可能的睡眠 + 一次唤醒 + 一次拷贝。
在「一个操作一个小 I/O」的场景下，系统调用和上下文切换的开销**远大于**数据本身的搬运。

io_uring 的做法是**把控制反转**：

```text
用户态往共享内存的 SQ 环里写一个 SQE（普通内存写，没有系统调用）
  → 一次 io_uring_enter()（提交），或者干脆不调（SQPOLL）
    → 内核异步执行
      → 完成事件写进 CQ 环（共享内存）
        → 用户态读 CQ 环（普通内存读，没有系统调用）
```

关键在于：**SQ 环和 CQ 环是用户态和内核态共享的 mmap 内存**。
用户态读写这两个环是普通的内存访问，不涉及陷入。

| 维度 | 传统 `read()` | io_uring |
| --- | --- | --- |
| 请求怎么送进内核 | 系统调用参数 | 写共享内存的 SQ 环 |
| 请求怎么被消费 | 内核当场处理 | 内核后台异步处理 |
| 完成怎么通知 | 内核唤醒阻塞的进程 | 写共享内存的 CQ 环 |
| 一次「提交 + 等待」要几次陷入 | 1 次（submit）+ 1 次（等中断返回） | 通常 **0 次**（纯内存读写） |
| 多个并发操作 | 多个线程 | 一个线程提交多个 SQE |
| 批量 | 没有 | `IORING_OP_READV` 一次多个 iovec |

```mermaid
flowchart TD
    U["用户态"] -->|"写 SQE 到 SQ 环<br/>（普通内存写）"| SQ["共享内存<br/>SQ ring"]
    SQ -->|"io_uring_enter()<br/>或 SQPOLL 线程取"| K["内核执行"]
    K -->|"写 CQE 到 CQ 环<br/>（普通内存写）"| CQ["共享内存<br/>CQ ring"]
    CQ -->|"用户态读 CQE<br/>（普通内存读）"| U
    K -.->|"数据搬进用户缓冲"| BUF["用户缓冲区"]
```

### 12.3.2 三个关键结构：SQE / SQ 偏移 / CQ 偏移

io_uring 的所有魔法都建立在一件事上：**SQ 环和 CQ 环是 mmap 出来的共享内存，
用户态和内核态各自读各自的那一头**。

**第一个结构：SQE（提交队列条目）。** 一个 SQE 是 64 字节，描述「要做什么」：

```c
// include/uapi/linux/io_uring.h:32-56
struct io_uring_sqe {
	__u8	opcode;		/* type of operation for this sqe */
	__u8	flags;		/* IOSQE_ flags */
	__u16	ioprio;		/* ioprio for the request */
	__s32	fd;		/* file descriptor to do IO on */
	union {
		__u64	off;	/* offset into file */
		__u64	addr2;
		struct {
			__u32	cmd_op;
			__u32	__pad1;
		};
	};
	union {
		__u64	addr;	/* pointer to buffer or iovecs */
		__u64	splice_off_in;
		struct {
			__u32	level;
			__u32	optname;
		};
	};
	__u32	len;		/* buffer size or number of iovecs */
	union {
		__u32		rw_flags;
		__u32		fsync_flags;
```

这个结构体有三个值得注意的设计：

| 设计 | 为什么 |
| --- | --- |
| `opcode` + 两个 union | **定长 64 字节**，用户态可以预先分配好一片 SQE 数组（`IORING_OFF_SQES`），提交时只写索引，不重新分配 |
| `addr` / `off` 用 `__u64` | 直接放**用户虚拟地址**，内核在执行时才去映射它 —— 这让 SQE 本身不需要内核分配内存 |
| `user_data` 在最后 | 用户的「业务 ID」，完成时原样带回 —— 内核不需要认识它 |

**第二个结构：SQ 环的偏移表。** 用户态 `mmap` 之后，内核要告诉用户态
「SQ 环的头指针在偏移 0，尾指针在偏移 4，……数组在偏移 28」：

```c
// include/uapi/linux/io_uring.h:562-572
struct io_sqring_offsets {
	__u32 head;
	__u32 tail;
	__u32 ring_mask;
	__u32 ring_entries;
	__u32 flags;
	__u32 dropped;
	__u32 array;
	__u32 resv1;
	__u64 user_addr;
};
```

**第三个结构：CQ 环的偏移表**，形状类似，多一个 `overflow`：

```c
// include/uapi/linux/io_uring.h:581-591
struct io_cqring_offsets {
	__u32 head;
	__u32 tail;
	__u32 ring_mask;
	__u32 ring_entries;
	__u32 overflow;
	__u32 cqes;
	__u32 flags;
	__u32 resv1;
	__u64 user_addr;
};
```

注意 `head` 和 `tail` 的语义差别：

| 字段 | 谁写 | 含义 |
| --- | --- | --- |
| SQ `head` | 内核写 | 内核消费到哪了 |
| SQ `tail` | 用户写 | 用户提交到哪了 |
| CQ `head` | 用户写 | 用户消费到哪了 |
| CQ `tail` | 内核写 | 内核生产到哪了 |

**两个环的 head/tail 方向是相反的** —— 因为 SQ 是「用户生产、内核消费」，
CQ 是「内核生产、用户消费」。这个设计让双方都可以**无锁**地更新自己那一头。

完成事件的结构更简单，只有三个字段：

```c
// include/uapi/linux/io_uring.h:501-511
struct io_uring_cqe {
	__u64	user_data;	/* sqe->user_data value passed back */
	__s32	res;		/* result code for this event */
	__u32	flags;

	/*
	 * If the ring is initialized with IORING_SETUP_CQE32, then this field
	 * contains 16-bytes of padding, doubling the size of the CQE.
	 */
	__u64 big_cqe[];
};
```

`res` 是结果码（字节数、或 `-EAGAIN` 之类的错误），`user_data` 是回声。

而把这些偏移打包传给用户态的是 `io_uring_params`：

```c
// include/uapi/linux/io_uring.h:615-626
struct io_uring_params {
	__u32 sq_entries;
	__u32 cq_entries;
	__u32 flags;
	__u32 sq_thread_cpu;
	__u32 sq_thread_idle;
	__u32 features;
	__u32 wq_fd;
	__u32 resv[3];
	struct io_sqring_offsets sq_off;
	struct io_cqring_offsets cq_off;
};
```

### 12.3.3 三个系统调用

io_uring 只有三个系统调用，其余一切都是内存操作。

| 系统调用 | 在哪 | 干什么 |
| --- | --- | --- |
| `io_uring_setup(entries, params)` | `io_uring/io_uring.c:io_uring_setup` | 建 ring：分配内核结构、mmap 共享内存、回填 `params` |
| `io_uring_enter(fd, to_submit, min_complete, flags, argp, argsz)` | `io_uring/io_uring.c:io_uring_enter` | 提交请求 / 等完成 / 唤醒 SQPOLL 线程 |
| `io_uring_register(fd, opcode, arg, nr_args)` | `io_uring/register.c:io_uring_register` | 注册固定文件、固定缓冲、事件 fd、BPF 过滤器等 |

`io_uring_setup` 的入口极短：

```c
// io_uring/io_uring.c:3404-3414
SYSCALL_DEFINE2(io_uring_setup, u32, entries,
		struct io_uring_params __user *, params)
{
	int ret;

	ret = io_uring_allowed();
	if (ret)
		return ret;

	return io_uring_setup(entries, params);
}
```

`io_uring_enter` 稍微复杂一点，因为它要区分「普通提交」和「SQPOLL 模式」：

```c
// io_uring/io_uring.c:2852-2861
SYSCALL_DEFINE6(io_uring_enter, unsigned int, fd, u32, to_submit,
		u32, min_complete, u32, flags, const void __user *, argp,
		size_t, argsz)
{
	struct io_ring_ctx *ctx;
	struct file *file;
	long ret;

	if (unlikely(flags & ~IORING_ENTER_FLAGS))
		return -EINVAL;
```

`io_uring_enter` 里有三条分支（`io_uring/io_uring.c:io_uring_enter`）：

| 条件 | 行为 |
| --- | --- |
| `ctx->flags & IORING_SETUP_SQPOLL` | 不真正提交，只负责**唤醒 SQPOLL 线程**，或等 SQ 环不再满（`io_sqpoll_wait_sq()`） |
| `to_submit` 非零且非 SQPOLL | 加锁后调 `io_submit_sqes()`（`io_uring/io_uring.c:io_submit_sqes`）真正提交 |
| `flags & IORING_ENTER_GETEVENTS` | 走 `io_cqring_wait()` 等完成事件 |

环里放 4 个 SQE，enter 就一定提交 4 个吗？[提交环消费](/labs/linux-kernel/#io_uring)对照普通 ring 与 SQPOLL 两条路。

`io_uring_register` 是个大分发器，`__io_uring_register()`（`io_uring/register.c:__io_uring_register`）
里一个 switch 覆盖了 38 个注册 opcode：

```c
// io_uring/register.c:1081-1092
SYSCALL_DEFINE4(io_uring_register, unsigned int, fd, unsigned int, opcode,
		void __user *, arg, unsigned int, nr_args)
{
	struct io_ring_ctx *ctx;
	long ret = -EBADF;
	struct file *file;
	bool use_registered_ring;

	use_registered_ring = !!(opcode & IORING_REGISTER_USE_REGISTERED_RING);
	opcode &= ~IORING_REGISTER_USE_REGISTERED_RING;

	if (opcode >= IORING_REGISTER_LAST)
```

关键的几个 register opcode：

| opcode | 值 | 干什么 |
| --- | --- | --- |
| `IORING_REGISTER_BUFFERS` | 0 | 注册一组用户缓冲，之后可用 `IORING_OP_READ_FIXED` / `WRITE_FIXED` |
| `IORING_REGISTER_FILES` | 2 | 注册一组文件描述符，之后 SQE 里用 `IOSQE_FIXED_FILE` + 下标 |
| `IORING_REGISTER_EVENTFD` | 4 | 把 eventfd 挂到 ring 上，完成时通知 |
| `IORING_REGISTER_PROBE` | 8 | **问内核「你支持哪些 opcode」** |
| `IORING_REGISTER_PBUF_RING` | 22 | 注册 provided buffer ring（`IORING_OP_PROVIDE_BUFFERS` 用） |

`IORING_REGISTER_PROBE` 是写可移植 io_uring 程序的关键 —— 不同内核版本支持的 opcode 不一样，
程序启动时先 probe 一遍，再决定用哪些。

### 12.3.4 opcode 表是怎么组织的

opcode 的定义在 uapi 头里，是个大 enum：

```c
// include/uapi/linux/io_uring.h:256-266
enum io_uring_op {
	IORING_OP_NOP,
	IORING_OP_READV,
	IORING_OP_WRITEV,
	IORING_OP_FSYNC,
	IORING_OP_READ_FIXED,
	IORING_OP_WRITE_FIXED,
	IORING_OP_POLL_ADD,
	IORING_OP_POLL_REMOVE,
	IORING_OP_SYNC_FILE_RANGE,
	IORING_OP_SENDMSG,
```

这个 enum 到 `IORING_OP_LAST` 一共 65 个成员。内核侧真正干活的地方是
`io_uring/opdef.c` 里的**两张表**。

**第一张：`io_issue_defs[]`（热路径表）。** 每个 opcode 一项，描述「怎么准备、怎么执行」：

```c
// io_uring/opdef.c:54-74
const struct io_issue_def io_issue_defs[] = {
	[IORING_OP_NOP] = {
		.audit_skip		= 1,
		.iopoll			= 1,
		.prep			= io_nop_prep,
		.issue			= io_nop,
	},
	[IORING_OP_READV] = {
		.needs_file		= 1,
		.unbound_nonreg_file	= 1,
		.pollin			= 1,
		.buffer_select		= 1,
		.plug			= 1,
		.audit_skip		= 1,
		.ioprio			= 1,
		.iopoll			= 1,
		.vectored		= 1,
		.async_size		= sizeof(struct io_async_rw),
		.prep			= io_prep_readv,
		.issue			= io_read,
	},
```

表项结构体在 `io_uring/opdef.h`：

```c
// io_uring/opdef.h:7-42
struct io_issue_def {
	/* needs req->file assigned */
	unsigned		needs_file : 1;
	/* should block plug */
	unsigned		plug : 1;
	/* supports ioprio */
	unsigned		ioprio : 1;
	/* supports iopoll */
	unsigned		iopoll : 1;
	/* op supports buffer selection */
	unsigned		buffer_select : 1;
	/* hash wq insertion if file is a regular file */
	unsigned		hash_reg_file : 1;
	/* unbound wq insertion if file is a non-regular file */
	unsigned		unbound_nonreg_file : 1;
	/* set if opcode supports polled "wait" */
	unsigned		pollin : 1;
	unsigned		pollout : 1;
	unsigned		poll_exclusive : 1;
	/* skip auditing */
	unsigned		audit_skip : 1;
	/* vectored opcode, set if 1) vectored, and 2) handler needs to know */
	unsigned		vectored : 1;
	/* set to 1 if this opcode uses 128b sqes in a mixed sq */
	unsigned		is_128 : 1;

	/* size of async data needed, if any */
	unsigned short		async_size;

	/* bpf filter pdu size, if any */
	unsigned short		filter_pdu_size;

	int (*issue)(struct io_kiocb *, unsigned int);
	int (*prep)(struct io_kiocb *, const struct io_uring_sqe *);
	void (*filter_populate)(struct io_uring_bpf_ctx *, struct io_kiocb *);
};
```

**第二张：`io_cold_defs[]`（冷路径表）。** 描述「怎么收尾、怎么命名」：

| 字段 | 干什么 |
| --- | --- |
| `name` | opcode 的字符串名，给 `/proc/<pid>/fdinfo` 和 `IORING_REGISTER_PROBE` 用 |
| `sqe_copy` | 需要把 SQE 内容**深拷贝**进请求时的回调（大部分 opcode 不需要） |
| `cleanup` | 请求被取消/失败时的清理回调 |
| `fail` | 请求失败时的回调 |

两张表必须和 `IORING_OP_LAST` 一样长，构建时用 `BUILD_BUG_ON` 钉死：

```c
// io_uring/opdef.c:869-882
void __init io_uring_optable_init(void)
{
	int i;

	BUILD_BUG_ON(ARRAY_SIZE(io_cold_defs) != IORING_OP_LAST);
	BUILD_BUG_ON(ARRAY_SIZE(io_issue_defs) != IORING_OP_LAST);

	for (i = 0; i < ARRAY_SIZE(io_issue_defs); i++) {
		BUG_ON(!io_issue_defs[i].prep);
		if (io_issue_defs[i].prep != io_eopnotsupp_prep)
			BUG_ON(!io_issue_defs[i].issue);
		WARN_ON_ONCE(!io_cold_defs[i].name);
	}
}
```

opcode 家族可以按「操作对象」分成几组：

| 组 | opcode | 实现文件 |
| --- | --- | --- |
| 文件读 | `READV` / `READ` / `READ_FIXED` / `READV_FIXED` / `READ_MULTISHOT` | `io_uring/rw.c` |
| 文件写 | `WRITEV` / `WRITE` / `WRITE_FIXED` / `WRITEV_FIXED` | `io_uring/rw.c` |
| 目录与属性 | `OPENAT` / `OPENAT2` / `CLOSE` / `PIPE` / `STATX` / `FADVISE` / `MADVISE` / `FALLOCATE` / `SYNC_FILE_RANGE` / `FSYNC` | `io_uring/openclose.c`、`io_uring/statx.c`、`io_uring/advise.c`、`io_uring/sync.c` |
| 网络 | `SEND` / `RECV` / `SENDMSG` / `RECVMSG` / `SEND_ZC` / `RECV_ZC` / `SENDMSG_ZC` / `ACCEPT` / `CONNECT` / `SOCKET` / `BIND` / `LISTEN` / `SHUTDOWN` | `io_uring/net.c` |
| 等待与超时 | `TIMEOUT` / `TIMEOUT_REMOVE` / `LINK_TIMEOUT` | `io_uring/timeout.c` |
| 轮询 | `POLL_ADD` / `POLL_REMOVE` / `EPOLL_CTL` / `EPOLL_WAIT` | `io_uring/poll.c`、`io_uring/epoll.c` |
| 控制 | `NOP` / `ASYNC_CANCEL` / `FIXED_FD_INSTALL` / `MSG_RING` / `FTRUNCATE` | `io_uring/nop.c`、`io_uring/cancel.c`、`io_uring/msg_ring.c`、`io_uring/truncate.c` |
| 缓冲 | `PROVIDE_BUFFERS` / `REMOVE_BUFFERS` | `io_uring/kbuf.c` |
| 驱动命令 | `URING_CMD` / `URING_CMD128` | `io_uring/uring_cmd.c` |
| 等待原语 | `FUTEX_WAIT` / `FUTEX_WAKE` / `FUTEX_WAITV` / `WAITID` | `io_uring/futex.c`、`io_uring/waitid.c` |

### 12.3.5 三种「提交模式」：LINK、HARDLINK、固定资源

`IOSQE_*` 标志位（`include/uapi/linux/io_uring.h:IOSQE_FIXED_FILE`）里，
最有用的是这几个：

```c
// include/uapi/linux/io_uring.h:157-170
/* use fixed fileset */
#define IOSQE_FIXED_FILE	(1U << IOSQE_FIXED_FILE_BIT)
/* issue after inflight IO */
#define IOSQE_IO_DRAIN		(1U << IOSQE_IO_DRAIN_BIT)
/* links next sqe */
#define IOSQE_IO_LINK		(1U << IOSQE_IO_LINK_BIT)
/* like LINK, but stronger */
#define IOSQE_IO_HARDLINK	(1U << IOSQE_IO_HARDLINK_BIT)
/* always go async */
#define IOSQE_ASYNC		(1U << IOSQE_ASYNC_BIT)
/* select buffer from sqe->buf_group */
#define IOSQE_BUFFER_SELECT	(1U << IOSQE_BUFFER_SELECT_BIT)
/* don't post CQE if request succeeded */
#define IOSQE_CQE_SKIP_SUCCESS	(1U << IOSQE_CQE_SKIP_SUCCESS_BIT)
```

| 模式 | 语义 | 典型用途 |
| --- | --- | --- |
| `IOSQE_IO_LINK` | 本 SQE 与**下一个** SQE 组成一条链；下一个失败/取消，本个也要取消 | 「先 open 再 read」这种有依赖的两步操作 |
| `IOSQE_IO_HARDLINK` | 同上，但即使前面的失败，**后面的仍然执行** | 「无论如何都要执行的清理动作」 |
| `IOSQE_FIXED_FILE` | `sqe->fd` 不再是普通 fd，而是**注册过的固定文件表里的下标** | 高频操作省掉 fd 查找 |
| `IOSQE_BUFFER_SELECT` | 内核从 provided buffer ring 里挑一个缓冲 | 网络收包，缓冲由内核管 |

**固定文件（fixed file）**：`IORING_REGISTER_FILES` 一次注册一批 fd，
之后 SQE 里写 `sqe->fd = 下标` 并置 `IOSQE_FIXED_FILE`。
省掉的是「每次操作都做一遍 fd → `struct file` 的查找」。
注册代码在 `io_uring/rsrc.c:io_sqe_files_register`。

**注册缓冲（registered buffer）**：`IORING_REGISTER_BUFFERS` 一次把一批用户页
登记进内核，之后用 `IORING_OP_READ_FIXED` / `WRITE_FIXED`。
省掉的是**每次操作都重新做一遍「用户地址 → 内核页」的映射**——
数据本身还是要拷（除非走 `SEND_ZC` 零拷贝），但页表查找和映射建立省了。

内核侧的导入路径：

```c
// io_uring/rsrc.c:1380-1391
int __io_import_reg_buf(struct io_kiocb *req, struct iov_iter *iter,
			u64 buf_addr, size_t len, int ddir,
			unsigned issue_flags, unsigned import_flags)
{
	struct io_rsrc_node *node;

	node = io_find_buf_node(req, issue_flags);
	if (!node)
		return -EFAULT;
	return io_import_fixed(req, ddir, iter, node->buf, buf_addr, len,
				issue_flags, import_flags);
}
```

`io_find_buf_node` 先按 `sqe->buf_index` 找到注册的节点，
再把 `node->buf` 里的预映射页填进 `iov_iter`。
**注意 `node->buf` 已经在注册时就映射好了** —— 这正是省开销的地方。

另一条路线是 provided buffer（`IORING_OP_PROVIDE_BUFFERS`，
`io_uring/kbuf.c:io_provide_buffers_prep`）：
内核维护一个缓冲池，SQE 不用带地址，内核自己挑一个出来。
这是 5.19 之后才有的、更彻底的方案。

### 12.3.6 SQPOLL：内核线程替你轮询队列

`IORING_SETUP_SQPOLL`（`include/uapi/linux/io_uring.h:IORING_SETUP_SQPOLL`）会**创建一个内核线程**，
专门盯着 SQ 环：

```c
// io_uring/sqpoll.c:303-312
static int io_sq_thread(void *data)
{
	struct io_sq_data *sqd = data;
	struct io_ring_ctx *ctx;
	unsigned long timeout = 0;
	char buf[TASK_COMM_LEN] = {};
	DEFINE_WAIT(wait);

	/* offload context creation failed, just exit */
	if (!current->io_uring) {
```

这个线程的名字是 `iou-sqp-<pid>`（`io_uring/sqpoll.c:io_sq_thread`），
它在 `while (1)` 里不停地：看 SQ 尾指针有没有新 SQE → 有就取出来执行 → 写 CQE。

**收益**：提交请求**完全不需要系统调用**。用户态写完 SQE、推进 tail，
SQPOLL 线程下一轮就看到了。延迟从「一次陷入 + 一次调度」降到「几微秒的轮询周期」。

**代价**：必须说清楚，否则就是误导。

| 代价 | 说明 |
| --- | --- |
| **占一个 CPU** | 一个 ring 一个内核线程，空闲时也会 `schedule()` 睡一会儿，但活跃时是实打实占核 |
| **忙轮询烧电** | 低延迟场景（高频交易、数据库）才划算；普通场景是净亏 |
| **`sq_thread_idle` 要调** | `params.sq_thread_idle` 决定它空闲多久后进入睡眠，睡眠就有延迟 |
| **绑核** | `params.sq_thread_cpu` 指定它跑在哪个 CPU 上（`io_uring/sqpoll.c:set_cpus_allowed_ptr`） |
| **和 `IORING_SETUP_SQ_REWIND` 不兼容** | 头文件里明确写了 SQPOLL 用户态不能改 head/tail |

SQPOLL 的替代品是 `include/uapi/linux/io_uring.h:IORING_SETUP_COOP_TASKRUN` 和
`include/uapi/linux/io_uring.h:IORING_SETUP_DEFER_TASKRUN`：
它们不是「省一次系统调用」，而是**让内核在任务本来就要切换时顺手完成请求**，
省掉的是「为了完成请求而强制打断用户态」。

### 12.3.7 io-wq：需要阻塞的操作交给工作线程池

不是所有操作都能异步完成。往一个**必须阻塞**的 fd 上写（比如管道已满、socket 发送缓冲满），
就必须有地方去等。io_uring 的答案是 **io-wq**：一个内核工作线程池。

```c
// io_uring/io-wq.c:744-756
static int io_wq_worker(void *data)
{
	struct io_worker *worker = data;
	struct io_wq_acct *acct = io_wq_get_acct(worker);
	struct io_wq *wq = worker->wq;
	bool exit_mask = false, last_timeout = false;
	char buf[TASK_COMM_LEN] = {};

	set_mask_bits(&worker->flags, 0,
		      BIT(IO_WORKER_F_UP) | BIT(IO_WORKER_F_RUNNING));

	snprintf(buf, sizeof(buf), "iou-wrk-%d", wq->task->pid);
	set_task_comm(current, buf);
```

worker 线程叫 `iou-wrk-<pid>`。主循环在 `io_uring/io-wq.c:io_wq_worker`：
拿活（`io_acct_run_queue`）、干活（`io_worker_handle_work`）、没活就睡。

**什么时候请求会被丢给 io-wq？** 决策点在 `io_uring/io_uring.c` 的 `io_queue_sqe()`
（`io_uring/io_uring.c:io_queue_sqe`）：先尝试直接执行（`io_issue_sqe`），**失败了才 punt 给 io-wq**：

```c
// io_uring/io_uring.c:1787-1802
static inline void io_queue_sqe(struct io_kiocb *req, unsigned int extra_flags)
	__must_hold(&req->ctx->uring_lock)
{
	unsigned int issue_flags = IO_URING_F_NONBLOCK |
				   IO_URING_F_COMPLETE_DEFER | extra_flags;
	int ret;

	ret = io_issue_sqe(req, issue_flags);

	/*
	 * We async punt it if the file wasn't marked NOWAIT, or if the file
	 * doesn't support non-blocking read/write attempts
	 */
	if (unlikely(ret))
		io_queue_async(req, issue_flags, ret);
}
```

SQPOLL 和 io-wq 是**完全不同的两套机制**，容易混：

| 维度 | SQPOLL | io-wq |
| --- | --- | --- |
| 干什么 | **提交**请求（不阻塞用户态） | **执行**阻塞性请求 |
| 谁在跑 | 一个专属内核线程（`iou-sqp-*`） | 一个共享 worker 池（`iou-wrk-*`） |
| 一个 ring 几个 | 一个（`sq_thread_cpu` 决定） | 多个，按需伸缩 |
| 什么时候用 | 用户态要低延迟提交 | 请求本身会阻塞 |
| 典型配置 | `IORING_SETUP_SQPOLL` + `sq_thread_idle` | 默认就有 |

### 12.3.8 `IORING_OP_URING_CMD`：把「驱动自己的命令」直接交给驱动

这是 io_uring 最有意思的一步。传统上，块设备、网卡有特殊控制命令时，
用户态走 `ioctl()`：一次系统调用、一个自定义的 cmd 参数结构体、
驱动自己解析。io_uring 把它标准化了：

```c
// io_uring/uring_cmd.c:226-240
int io_uring_cmd(struct io_kiocb *req, unsigned int issue_flags)
{
	struct io_uring_cmd *ioucmd = io_kiocb_to_cmd(req, struct io_uring_cmd);
	struct io_ring_ctx *ctx = req->ctx;
	struct file *file = req->file;
	int ret;

	if (!file->f_op->uring_cmd)
		return -EOPNOTSUPP;

	ret = security_uring_cmd(ioucmd);
	if (ret)
		return ret;

	if (ctx->flags & IORING_SETUP_SQE128 ||
```

关键在 `file->f_op->uring_cmd` —— **驱动在 `file_operations` 里挂一个回调**，
io_uring 把请求原样递过去。这样一来：

| 传统 ioctl | io_uring 的 URING_CMD |
| --- | --- |
| 一次系统调用 | 一个 SQE，可以和别的请求一起提交 |
| 阻塞在 ioctl 里 | 阻塞就 punt 给 io-wq |
| 驱动自己解析 cmd 号 | 驱动自己解析 cmd 号（**没变**） |
| 不能组合 | 可以和 `IO_LINK` 组合成事务 |

对应到 uapi：`include/uapi/linux/io_uring.h:io_uring_socket_op` 前有
「`IORING_OP_URING_CMD` 在 file 是 socket 时的参数」注释，
`include/uapi/linux/io_uring.h:IORING_URING_CMD_FIXED`（用注册缓冲）等标志。

`IORING_OP_URING_CMD128`（`include/uapi/linux/io_uring.h:IORING_OP_URING_CMD128`）是它的 128 字节 SQE 版本，
配合 `IORING_SETUP_SQE128` 使用，可以带更大的命令负载。

### 12.3.9 「减少了什么」：把账算清楚

这是最容易被讲糊的一段。io_uring **不是**「零系统调用」，
它的收益是**在操作数量远大于数据量时把固定开销摊薄**。

| 开销 | 传统模式 | io_uring | 什么时候省 |
| --- | --- | --- | --- |
| **系统调用次数** | N 个操作 = N 次 | N 个操作 = 1 次提交（甚至 0 次，SQPOLL） | 批量场景省 N−1 次 |
| **数据拷贝次数** | 1 次（`copy_to_user`/`copy_from_user`） | 仍然 1 次（`READ`/`WRITE`）；`SEND_ZC`/`RECV_ZC` 可以 0 次 | 零拷贝场景省 1 次 |
| **上下文切换次数** | 每个阻塞操作 2 次（陷入 + 唤醒） | 提交侧 0–1 次；完成侧靠 task_work 或 IPI 通知 | 阻塞少时省得多 |
| **fd 查找次数** | N 次 | 注册固定文件后 0 次 | 高频小操作 |
| **页表映射建立次数** | N 次 | 注册缓冲后 0 次 | 高频小操作 |

一个具体的对比：假设要发 100 个 4KB 的包。

| 模式 | 系统调用 | 拷贝 | 上下文切换 |
| --- | --- | --- | --- |
| 传统 `sendto` × 100 | 100 | 100 | 最多 200 |
| io_uring（`SEND` × 100，一次 submit） | 1 | 100 | 约 1–2（批量完成时一次通知） |
| io_uring + `SEND_ZC` × 100 | 1 | 0 | 约 1–2 |

**结论**：io_uring 省的是**每次操作的固定成本**（陷入、唤醒、查找、映射），
不是数据搬运本身；数据搬运要靠零拷贝 opcode 才能省。
而且当操作本身就很大（比如一次读 1MB），io_uring 的收益就微乎其微。

## 12.4 多架构：内核怎么在二十几个架构上活下来

### 12.4.1 `arch/` 下的架构清单

先数一遍。这棵树的 `arch/` 下有 **21 个架构目录**：

| 架构 | 大概年代 | 架构 | 大概年代 |
| --- | --- | --- | --- |
| `alpha` | 1995 | `mips` | 1989 |
| `arc` | 2009 | `nios2` | 2011 |
| `arm` | 1994 | `openrisc` | 2001 |
| `arm64` | 2011 | `parisc` | 1995 |
| `csky` | 2017 | `powerpc` | 1994 |
| `hexagon` | 2018 | `riscv` | **2014** |
| `loongarch` | **2021** | `s390` | 1999 |
| `m68k` | 1982 | `sh` | 1994 |
| `microblaze` | 2010 | `sparc` | 1986 |
| `x86` | 1980 | `um` | 2000（用户态 ABI 模拟，不是真架构） |
| `xtensa` | 2013 | | |

> **注意**：这个「21」是**目录数**，不是「架构数」。
> 一个目录里可能包含多个架构变体（比如 `arm` 目录含 armv6/v7/v8），
> `x86` 目录含 32 位和 64 位两套。
> 老文章里常见的「Linux 支持三十几种架构」是历史累计的说法，
> 现在树里真正还维护的是这 21 个目录。

### 12.4.2 分层：同一套内核代码 + 各自的 `arch/` 目录

内核的分层靠两个约定撑起来：

| 约定 | 含义 | 典型文件 |
| --- | --- | --- |
| `arch/<arch>/kernel/` | **架构私有**的实现 | `arch/riscv/kernel/entry.S` |
| `arch/<arch>/include/asm/` | **架构私有**的头（`asm/` 是 `arch/<arch>/include/asm/` 的软链接） | `arch/riscv/include/asm/pgtable.h` |
| `arch/<arch>/include/uapi/asm/` | **架构私有的 uapi 头** | `arch/riscv/include/uapi/asm/unistd.h` |
| `include/linux/`、`include/uapi/linux/` | **通用**的头 | `include/linux/sched.h` |
| `kernel/`、`fs/`、`mm/`… | **通用**的实现 | `kernel/sched/core.c` |

每个架构目录必须自己实现的东西，大致是这六类：

| 类别 | 说明 | x86 | arm64 | riscv |
| --- | --- | --- | --- | --- |
| **启动汇编** | 从复位向量到 C 代码 | `arch/x86/boot/header.S`、`arch/x86/kernel/head_64.S` | `arch/arm64/kernel/head.S` | `arch/riscv/kernel/head.S` |
| **异常/中断入口** | 陷阱向量表与入口 | `arch/x86/kernel/idt.c`（IDT） | `arch/arm64/kernel/entry.S`（`vectors`） | `arch/riscv/kernel/entry.S`（`excp_vect_table`） |
| **页表与地址空间** | PGD/P4D/PUD/PMD/PTE 的定义与操作 | `arch/x86/mm/pgtable.c`、`arch/x86/mm/init_64.c` | `arch/arm64/mm/pgd.c`、`arch/arm64/mm/mmu.c` | `arch/riscv/mm/pgtable.c`、`arch/riscv/mm/init.c` |
| **异常处理** | 缺页、非法指令等的 C 部分 | `arch/x86/mm/fault.c` | `arch/arm64/mm/fault.c` | `arch/riscv/mm/fault.c` |
| **上下文切换** | `__switch_to` 等 | `arch/x86/kernel/process_64.c` | `arch/arm64/kernel/process.c` | `arch/riscv/kernel/entry.S` |
| **CPU 特性** | 特性探测、bug workaround | `arch/x86/kernel/cpu/`（47 个条目） | `arch/arm64/kernel/cpufeature.c` | `arch/riscv/kernel/cpufeature.c` |

**通用层怎么调用架构层？** 靠 `include/linux/` 里的**弱符号 + 强符号覆盖**：
通用代码调用 `arch_xyz()`，弱符号给一个「不支持」的默认实现，
架构目录提供一个强符号覆盖它。`arch/<arch>/Makefile` 把架构目录的 `.o` 链进 vmlinux。

### 12.4.3 RISC-V 的特殊之处

RISC-V 在这堆架构里是个异类 —— 它**不是 ISA，而是特权架构规范**。

#### 特权级

RISC-V 定义了三个特权级：

| 特权级 | 谁跑在这 | 谁能访问什么 |
| --- | --- | --- |
| **M-mode**（Machine） | 固件 / OpenSBI | 全部物理内存、全部 CSR |
| **S-mode**（Supervisor） | **Linux 内核** | 内存、时钟、CSR 的一个子集 |
| **U-mode**（User） | 用户进程 | 受限的地址空间与 CSR |

**M-mode 没有「页表」这回事** —— 它可以直接访问所有物理内存。
所以 Linux 在 RISC-V 上有两种跑法：

| 模式 | Kconfig | 特点 |
| --- | --- | --- |
| S-mode | `CONFIG_RISCV_SBI` | 内核跑在 S-mode，**必须经过 SBI** |
| M-mode | `CONFIG_RISCV_M_MODE` | 内核直接跑在 M-mode，不需要 SBI |

```text
// arch/riscv/Kconfig:287-290
config RISCV_SBI
	bool
	depends on !RISCV_M_MODE
	default y
```

#### SBI 是什么，为什么必须经过它

**SBI = Supervisor Binary Interface**，是一套**规范**，不是某个具体实现。
它定义了 M-mode 固件向 S-mode 内核提供的服务接口。

问题在于：**M-mode 是比 S-mode 更高权限的**。如果让内核自己去碰 M-mode 的东西，
就要么放弃虚拟化隔离，要么让固件和内核平级。SBI 规范的做法是：
**让固件（M-mode）当「门卫」，所有需要高权限的操作都通过 ecall 走固件。**

```text
用户进程 (U-mode)
    ↓ ecall
Linux 内核 (S-mode)
    ↓ ecall (SBI_EXT_*)      ← 这一步是必须的
OpenSBI / 固件 (M-mode)
    ↓
硬件
```

内核侧调 SBI 的代码在 `arch/riscv/kernel/sbi.c`（704 行），
最基础的封装在 `arch/riscv/kernel/sbi_ecall.c`：

```c
// arch/riscv/kernel/sbi_ecall.c:8-17
long __sbi_base_ecall(int fid)
{
	struct sbiret ret;

	ret = sbi_ecall(SBI_EXT_BASE, fid);
	if (!ret.error)
		return ret.value;
	else
		return sbi_err_map_linux_errno(ret.error);
}
```

`sbi_ecall()` 就是那条 `ecall` 指令的封装。 SBI 提供的能力在 `arch/riscv/kernel/sbi.c` 里能数出来：

| SBI 扩展 | 干什么 | 代码位置 |
| --- | --- | --- |
| `SBI_EXT_TIME` | 设置定时器（时钟中断） | `arch/riscv/kernel/sbi.c:SBI_EXT_TIME` |
| `SBI_EXT_IPI` | 核间中断（IPI） | `arch/riscv/kernel/sbi.c:SBI_EXT_IPI` |
| `SBI_EXT_RFENCE` | 远程 fence / TLB 刷新 | `arch/riscv/kernel/sbi.c:SBI_EXT_RFENCE` |
| `SBI_EXT_SRST` | 系统复位 | `arch/riscv/kernel/sbi.c:SBI_EXT_SRST` |
| `SBI_EXT_FWFT` | 固件特性查询 | `arch/riscv/kernel/sbi.c:SBI_EXT_FWFT` |
| `SBI_EXT_0_1_CONSOLE_PUTCHAR` | 早期控制台输出 | `arch/riscv/kernel/sbi.c:SBI_EXT_0_1_CONSOLE_PUTCHAR` |

**为什么 IPI 和远程 fence 必须经过 SBI？**
IPI 是「核 A 让核 B 干活」，在 M-mode 固件里实现最自然（固件知道所有 hart）；
远程 fence 是「让核 B 刷新它的 TLB」，这是**特权操作**（`sfence.vma` 只能在 S-mode 或更高跑，
但 S-mode 只能刷自己的）。所以必须让 M-mode 代劳。

**SMP 启动也是 SBI 管的**：SBI 的 HSM（Hart State Management）扩展负责「哪个 hart 跳进内核、
哪个 hart 在原地等」。这就是为什么 `arch/riscv/kernel/sbi-ipi.c` 单独一个文件。

#### 启动代码：`head.S`

```asm
// arch/riscv/kernel/head.S:23-40
SYM_CODE_START(_start)
	/*
	 * Image header expected by Linux boot-loaders. The image header data
	 * structure is described in asm/image.h.
	 * Do not modify it without modifying the structure and all bootloaders
	 * that expects this header format!!
	 */
#ifdef CONFIG_EFI
	/*
	 * This instruction decodes to "MZ" ASCII required by UEFI.
	 */
	c.li s4,-13
	j _start_kernel
#else
	/* jump to start kernel */
	j _start_kernel
	/* reserved */
	.word 0
```

`_start` 只是引导头（UEFI 头 / OpenSBI 约定的头）加一个跳转。真正的初始化在
`_start_kernel`：

```asm
// arch/riscv/kernel/head.S:212-222
SYM_CODE_START(_start_kernel)
	/* Mask all interrupts */
	csrw CSR_IE, zero
	csrw CSR_IP, zero

#ifdef CONFIG_RISCV_M_MODE
	/* flush the instruction cache */
	fence.i

	/* Reset all registers except ra, a0, a1 */
	call reset_regs
```

后面是 M-mode 专属的 PMP（Physical Memory Protection）设置，以及读取 hart id：

```asm
// arch/riscv/kernel/head.S:239-248
	/*
	 * The hartid in a0 is expected later on, and we have no firmware
	 * to hand it to us.
	 */
	csrr a0, CSR_MHARTID
#else
	/* Enable time CSR */
	li t0, 0x2
	csrw CSR_SCOUNTEREN, t0
#endif /* CONFIG_RISCV_M_MODE */
```

注意 S-mode 分支里那句注释：「**we have no firmware to hand it to us**」——
M-mode 下固件可以把 hart id 放在 `a0` 里传进来，S-mode 下必须自己读 `CSR_MHARTID`。
另外 `csrw CSR_SCOUNTEREN, t0` 是允许用户态读时间计数器（`rdtime`）。

#### 异常入口：`entry.S`

RISC-V 的异常入口在 `arch/riscv/kernel/entry.S`。
核心是 `handle_exception`（`arch/riscv/kernel/entry.S:handle_exception`），它做三件事：
**切栈 → 存上下文 → 分发**。

存上下文这段是理解「RISC-V 怎么保存寄存器」的关键：

```asm
// arch/riscv/kernel/entry.S:187-194
	REG_L s0, TASK_TI_USER_SP(tp)
	csrrc s1, CSR_STATUS, t0
	save_userssp s2, s1
	csrr s2, CSR_EPC
	csrr s3, CSR_TVAL
	csrr s4, CSR_CAUSE
	csrr s5, CSR_SCRATCH
	REG_S s0, PT_SP(sp)
```

| CSR | 存到 | 内容 |
| --- | --- | --- |
| `CSR_STATUS`（`sstatus`） | `s1` | **中断使能位、之前的特权级** —— `csrrc` 顺便清掉了 `SUM`/`FS`/`VS` 位 |
| `CSR_EPC`（`sepc`） | `s2` | **出错的指令地址** —— 返回时 `csrw sepc` 就能跳回去 |
| `CSR_TVAL`（`stval`） | `s3` | 出错时硬件给的附加信息（缺页就是出错地址） |
| `CSR_CAUSE`（`scause`） | `s4` | **异常原因码** |
| `CSR_SCRATCH` | `s5` | 用户态用它存自己的值，内核用它判断「是不是从用户态进来的」 |

分发逻辑：

```asm
// arch/riscv/kernel/entry.S:223-239
	bge s4, zero, 1f

	/* Handle interrupts */
	call do_irq
	j ret_from_exception
1:
	/* Handle other exceptions */
	slli t0, s4, RISCV_LGPTR
	la t1, excp_vect_table
	la t2, excp_vect_table_end
	add t0, t1, t0
	/* Check if exception code lies within bounds */
	bgeu t0, t2, 3f
	REG_L t1, 0(t0)
2:	jalr t1
	j ret_from_exception
3:
```

`scause` 的最高位区分中断和异常：
最高位是 1 → 中断 → `call do_irq`；
最高位是 0 → 异常 → 拿 `scause` 当下标去 `excp_vect_table`（在 `arch/riscv/kernel/entry.S:excp_vect_table`）查处理函数。

**对比 x86 的 IDT**：x86 也是「一张表 + 一个下标」，但表项是 `gate_desc`（门描述符），
里面带门类型、IST 索引、选择子、偏移 —— 信息更多，因为 x86 的异常种类更杂
（`#DF` 双故障、`#MC` 机器检查、`#VC` VMM 通信……）。
RISC-V 的 `excp_vect_table` 简单得多，就是一张函数指针表。

#### 缺页处理：`arch/riscv/mm/fault.c`

RISC-V **没有** `arch/riscv/kernel/vm.c` 这个文件（老文章里常这么写）。
地址空间相关的代码在 `arch/riscv/mm/` 下：

| 文件 | 干什么 |
| --- | --- |
| `arch/riscv/mm/pgtable.c` | PGD/P4D/PUD/PMD/PTE 的定义与操作 |
| `arch/riscv/mm/init.c` | 内存布局、页表初始化 |
| `arch/riscv/mm/fault.c` | 缺页处理 |
| `arch/riscv/mm/context.c` | 进程切换时的页表切换 |
| `arch/riscv/mm/tlbflush.c` | TLB 刷新 |
| `arch/riscv/mm/cacheflush.c` | cache 刷新 |

缺页处理入口：

```c
// arch/riscv/mm/fault.c:278-294
void handle_page_fault(struct pt_regs *regs)
{
	struct task_struct *tsk;
	struct vm_area_struct *vma;
	struct mm_struct *mm;
	unsigned long addr, cause;
	unsigned int flags = FAULT_FLAG_DEFAULT;
	int code = SEGV_MAPERR;
	vm_fault_t fault;

	cause = regs->cause;
	addr = regs->badaddr;

	tsk = current;
	mm = tsk->mm;

	if (kprobe_page_fault(regs, cause))
```

注意 `regs->cause` 和 `regs->badaddr` —— 就是刚才 `entry.S` 里从 `CSR_CAUSE` 和
`CSR_TVAL` 存下来的那两个值。**汇编存、C 用**，这是 RISC-V 异常处理的完整闭环。

页表操作在 `arch/riscv/mm/pgtable.c`：

```c
// arch/riscv/mm/pgtable.c:8-30
int ptep_set_access_flags(struct vm_area_struct *vma,
			  unsigned long address, pte_t *ptep,
			  pte_t entry, int dirty)
{
	if (riscv_has_extension_unlikely(RISCV_ISA_EXT_SVVPTC)) {
		if (!pte_same(ptep_get(ptep), entry)) {
			__set_pte_at(vma->vm_mm, ptep, entry);
			/* Here only not svadu is impacted */
			flush_tlb_page(vma, address);
			return true;
		}

		return false;
	}

	if (!pte_same(ptep_get(ptep), entry))
		__set_pte_at(vma->vm_mm, ptep, entry);
	/*
	 * update_mmu_cache will unconditionally execute, handling both
	 * the case that the PTE changed and the spurious fault case.
	 */
	return true;
}
```

`SVVPTC` 是 RISC-V 的一个扩展（页表遍历缓存），有它的时候改 PTE 可以省一次 TLB 刷新。
这是 RISC-V 架构**还在演进**的直接证据 —— 通用层要为此加 `if`。

### 12.4.4 x86 的对照

x86 是最老也最特殊的一个架构。三个标志性文件：

| 方面 | 文件 | 关键内容 |
| --- | --- | --- |
| **异常向量表** | `arch/x86/kernel/idt.c` | `idt_table[IDT_ENTRIES]`，`IDT_ENTRIES` = 256 |
| **页表** | `arch/x86/mm/pgtable.c`、`arch/x86/mm/init_64.c` | 4 级页表（PGD→PUD→PMD→PTE），`paging_init()` 在 `arch/x86/mm/init_64.c:paging_init` |
| **CPU 特性** | `arch/x86/kernel/cpu/` | 47 个条目，`match.c` 负责 CPUID 匹配，`common.c` 是通用路径 |

x86 的 IDT 长这样：

```c
// arch/x86/kernel/idt.c:175-181
/* Must be page-aligned because the real IDT is used in the cpu entry area */
static gate_desc idt_table[IDT_ENTRIES] __page_aligned_bss;

static struct desc_ptr idt_descr __ro_after_init = {
	.size		= IDT_TABLE_SIZE - 1,
	.address	= (unsigned long) idt_table,
};
```

IDT 在现代 x86 上有两个身份：
**早期是真正的 IDT**（`lidt` 装的是这个），后来因为 Spectre/Meltdown 的缓解措施
（`cpu_entry_area`）需要一份**可写的、不在原地址的**副本，所以要 page-aligned 并复制一份。
这个细节在 `arch/x86/kernel/idt.c` 的注释里写得很直白。

### 12.4.5 x86 vs arm64 vs riscv 对照表

| 维度 | x86_64 | arm64 | riscv |
| --- | --- | --- | --- |
| **异常模型** | IDT（256 项门描述符，含门类型/IST/选择子），`arch/x86/kernel/idt.c:idt_table` | `vectors` 表（`arch/arm64/kernel/entry.S:vectors`），按 EL 分组 | `excp_vect_table`（`arch/riscv/kernel/entry.S:excp_vect_table`），按 `scause` 下标 |
| **中断 vs 异常区分** | `vector` 号区分（0–31 异常，32–255 中断） | `ecr` 的 `ECR_ELx.IsSync` 位 | `scause` 最高位（bit 63） |
| **特权级** | Ring 0/1/2/3（`CR0`/`CR3`/`CR4`） | EL0/EL1/EL2/EL3 | U/S/M（+ 虚拟化扩展 H/G） |
| **页表格式** | 4 级（PAE，PGD/PUD/PMD/PTE），可用 5 级 LA57 | 4 级（48 位 VA）或 3 级（39 位），`arch/arm64/mm/pgd.c` | Sv39/Sv48/Sv57 可选，4/5 级，`arch/riscv/mm/pgtable.c` |
| **页表遍历缓存** | 无（PTE 缓存靠 TLB + 软件维护） | 无（可用 `TLBI` + `dc cvau`） | **有**：`Svptcw`/`Svpbmt` 等扩展，`arch/riscv/mm/pgtable.c` 里专门判断 `SVVPTC` |
| **启动方式** | BIOS/UEFI → `arch/x86/boot/` 的 `startup` 协议 | UEFI → `arch/arm64/boot/` | **SBI/OpenSBI 或 M-mode** → `arch/riscv/kernel/head.S` |
| **跨 hart 通信（IPI）** | APIC / x2APIC（`arch/x86/kernel/apic/`） | GIC / GICv3 | **必须经 SBI**（`SBI_EXT_IPI`），`arch/riscv/kernel/sbi-ipi.c` |
| **时间源** | TSC / HPET / ACPI PM（`arch/x86/kernel/tsc.c`） | Arch Counter（`arch/arm64/kernel/time.c`） | **CLINT**（`drivers/clocksource/timer-clint.c`）、SSTC（`drivers/clocksource/timer-riscv.c`） |
| **固件接口** | UEFI / ACPI / MP 表 | UEFI / ACPI / DT | **SBI**（自研规范） |
| **设备树** | 无（ACPI 为主） | DT / ACPI | **DT 为主** |
| **架构私有头目录** | `arch/x86/include/asm/` | `arch/arm64/include/asm/` | `arch/riscv/include/asm/` |
| **架构 `kernel/` 目录文件数** | 131 | 88 | 82 |

**这张表最值得记住的一行是「异常模型」和「跨 hart 通信」**：
x86 和 arm64 的异常处理是「各自一张表 + 一个下标」，
RISC-V 也是「一张表 + 一个下标」，但**中断的投递必须绕道固件**。
这不是实现偷懒，是特权架构规范决定的。

## 12.5 新老交替：内核里同时跑着三套范式

### 12.5.1 C 的老范式

这是统治内核的范式，特征：

| 特征 | 例子 |
| --- | --- |
| `module_init(fn)` 注册初始化函数 | `include/linux/module.h:module_init` |
| `goto` 错误处理 | `ret = foo(); if (ret) goto err;` |
| 手写引用计数 | `kref_get()` / `kref_put()` |
| 手写 vtable | `struct file_operations` 里的函数指针 |
| 裸指针 + 手动 `kmalloc`/`kfree` | `struct foo *f = kmalloc(...)` |
| 注释解释「为什么这么写」 | —— |

老范式并没有过时，它是**可预测**的：
每个函数做什么、谁负责释放、错误怎么传，编译器管不了，全靠人盯。

### 12.5.2 Rust 的新范式

| 特征 | Rust 里的对应 |
| --- | --- |
| `module_init(fn)` | `module!{ type: T, name: "..." }` + `impl Module for T` |
| `goto` 错误处理 | `Result<T, Error>` + `?` |
| 手写引用计数 | `Arc<T>` / `RefCell<T>`（但内核里常用 `KRef` 风格的手写实现） |
| 手写 vtable | trait + `#[vtable]` 属性宏 |
| 裸指针 + 手动释放 | `Box<T>` / `KVec<T>`，离开作用域自动释放 |
| 「为什么这么写」 | `// SAFETY:` 注释说明 unsafe 块的前提 |

Rust 范式的关键区别是**「安全边界被编译器强制标注了」**：
`unsafe` 块是一个显式的、可被审计的边界。

### 12.5.3 io_uring 的异步范式

| 特征 | 传统 | io_uring |
| --- | --- | --- |
| 谁发起 | 用户态调系统调用 | 用户态写 SQE |
| 谁执行 | 内核当场执行（可能睡眠） | 内核后台执行（提交线程 / io-wq / SQPOLL） |
| 谁等待 | 调用者阻塞 | 调用者轮询 CQ 环或等 eventfd |
| 错误处理 | 返回值 | CQE 的 `res` 字段 |
| 组合多个操作 | 手工同步 | `IO_LINK` / `IO_HARDLINK` |
| 取消 | 关闭 fd / 信号 | `IORING_OP_ASYNC_CANCEL` |

异步范式的关键区别是**「完成不等于返回」**：
操作提交后立刻返回，完成是**另一个时刻**、通过**另一条通道**通知的。

### 12.5.4 三套范式怎么共存

它们共存靠三条边界：

| 边界 | 规则 | 例子 |
| --- | --- | --- |
| **uapi 边界** | 用户态能看见的东西，必须在 `include/uapi/` 里、用稳定 ABI | `include/uapi/linux/io_uring.h` |
| **编译单元边界** | C 和 Rust 是不同的编译单元，靠 `extern "C"` 和符号导出连接 | `rust/exports.c`、`rust/bindings/` |
| **模块边界** | 一个模块可以一半 C 一半 Rust（比如 `drivers/gpu/drm/tyr/`） | Rust 文件 + C 胶水层 |

具体到「一个 C 驱动调用一个 Rust 函数」，走的是 `#[export]` 宏
（`rust/macros/lib.rs:export`）：

```text
// rust/macros/lib.rs:240-244
#[proc_macro_attribute]
pub fn export(attr: TokenStream, input: TokenStream) -> TokenStream {
    parse_macro_input!(attr as syn::parse::Nothing);
    export::export(parse_macro_input!(input)).into()
}
```

这个宏会**关掉名字修饰（name mangling）**并**在编译期校验函数签名与 C 头文件一致**。
C 侧通过一个普通头文件声明它。

反方向（C 调 Rust 模块的初始化）就是 12.2.3 讲的 `init_module` / `cleanup_module` 那套。

### 12.5.5 sched_ext：调度器本身也在被重写

调度器是「老范式」的最后一个堡垒 —— 它是纯 C、一堆函数指针、性能敏感到不能随便重构。
但这棵树里已经有第六个调度类了。

```c
// kernel/sched/ext/ext.c:5899-5914
DEFINE_SCHED_CLASS(ext) = {
	.enqueue_task		= enqueue_task_scx,
	.dequeue_task		= dequeue_task_scx,
	.yield_task		= yield_task_scx,
	.yield_to_task		= yield_to_task_scx,

	.wakeup_preempt		= wakeup_preempt_scx,

	.pick_task		= pick_task_scx,

	.put_prev_task		= put_prev_task_scx,
	.set_next_task		= set_next_task_scx,

	.select_task_rq		= select_task_rq_scx,
	.task_woken		= task_woken_scx,
	.set_cpus_allowed	= set_cpus_allowed_scx,
```

这就是 `ext_sched_class`（声明在 `kernel/sched/sched.h:ext_sched_class`）。
它和 `fair`（EEVDF）、`rt`、`dl`、`stop`、`idle` 并列，
在内核里由 `init_sched_ext_class()`（`kernel/sched/core.c:init_sched_ext_class`）挂进调度类链表。

**sched_ext 的核心思想：调度策略本身是一个 BPF 程序。**
内核提供一套 BPF 可调用的回调（`struct scx_ops`），
用户态加载一个 BPF 程序就能实现一个调度器 —— 不用改内核、不用重编。

几个必须知道的事实：

| 事实 | 细节 |
| --- | --- |
| 依赖很重 | `CONFIG_SCHED_CLASS_EXT` 依赖 `BPF_SYSCALL && BPF_JIT && DEBUG_INFO_BTF` |
| 开关位置 | `kernel/Kconfig.preempt:SCHED_CLASS_EXT` |
| **代码位置变了** | 从 `kernel/sched/ext*.c`（10 个文件）搬到了 `kernel/sched/ext/` 子目录 |
| **编译方式特殊** | 不是独立的 `.o`，而是被 `#include` 进 `kernel/sched/build_policy.c` |
| 策略号 | `SCHED_EXT` = 7（`include/uapi/linux/sched.h:SCHED_EXT`） |

「编译方式特殊」这条值得展开。`kernel/sched/Makefile` 只有 42 行，
只列了 `core.o` / `fair.o` / `build_policy.o` / `build_utility.o` ——
**`kernel/sched/ext/` 里的 5 个 `.c` 一个都没在里面**。
它们是被这样拉进来的：

```c
// kernel/sched/build_policy.c:60-76
#ifdef CONFIG_SCHED_CLASS_EXT
# include <linux/btf_ids.h>
# include <linux/find.h>
# include <linux/genalloc.h>
# include "ext/types.h"
# include "ext/internal.h"
# include "ext/cid.h"
# include "ext/arena.h"
# include "ext/idle.h"
# include "ext/sub.h"
# include "ext/inlines.h"
# include "ext/ext.c"
# include "ext/cid.c"
# include "ext/arena.c"
# include "ext/idle.c"
# include "ext/sub.c"
#endif
```

**注意：`ext.c` 有 12561 行**，把它整个 `#include` 进 `build_policy.c`，
意味着 `build_policy.o` 是一个巨大的编译单元。

这么做的理由是
`build_policy.c` 的注释里写的：「balance build time, while coalescing source files to
amortize header inclusion cost」—— 把共享大量头文件的源文件合并到一个编译单元里，
省掉重复的头解析开销。

**这是内核里少见的「为了编译速度牺牲可维护性」的做法**，
而 sched_ext 规模大到必须这么干。

### 12.5.6 什么时候该用哪种

| 场景 | 用哪种 | 理由 |
| --- | --- | --- |
| 改一个已有子系统的逻辑 | **C** | 周围全是 C，混进 Rust 要处理 bindings 缺失 |
| 写一个全新的驱动 | **Rust**（如果工具链支持） | 安全收益最大，且新代码没有历史包袱 |
| 给 C 驱动加一个「外壳」（比如解析器） | **Rust** | `drivers/gpu/drm/tyr/fw/parser.rs` 就是例子 |
| 需要在 `io_uring` 里表达一个新操作 | **C**（改 `opdef.c`）+ uapi | opcode 表是内核内部约定 |
| 应用要发大量小 I/O | **io_uring** | 系统调用与上下文切换的固定成本被摊薄 |
| 应用要读写大块数据 | **普通 `read()`/`write()`** | 一次 1MB 的读，io_uring 省不下什么 |
| 需要零拷贝 | **io_uring 的 `SEND_ZC`/`RECV_ZC`**，或 `splice`/`vmsplice` | 普通路径必然拷贝 |
| 要自定义调度策略 | **sched_ext**（BPF） | 不用改内核就能换调度器 |
| 要极致尾延迟 | **io_uring + SQPOLL** | 提交路径不陷入，但代价是占一个 CPU |

## 12.6 动手

### 12.6.1 找到树里的 Rust 模块

```bash
# 1. rust/ 目录骨架
ls /work/ai/cwork/linux-v7.4-rc3/rust/

# 2. kernel crate 的模块清单（91 个 pub mod/pub use）
grep -n "^pub mod \|^pub use " /work/ai/cwork/linux-v7.4-rc3/rust/kernel/lib.rs

# 3. 树里所有真正的 Rust 实现（排除 rust/ 自身）
find /work/ai/cwork/linux-v7.4-rc3 -name "*.rs" -not -path "*/rust/*" | sort

# 4. 某个 Rust 驱动用了哪些内核 API
grep -n "^use kernel::\|^use crate::" /work/ai/cwork/linux-v7.4-rc3/drivers/block/rnull/rnull.rs
```

有用的观察点：

| 想看什么 | 去哪 |
| --- | --- |
| Rust 侧能用什么 API | `rust/kernel/lib.rs` 的 `pub mod` 列表 |
| Rust 侧缺什么 API | `rust/kernel/` 下有没有对应模块；没有就是「还没 port」 |
| 一个 C API 怎么暴露给 Rust | `rust/helpers/` 里对应的 `.c` |
| Rust 怎么被编进内核 | `rust/Makefile` + `scripts/Makefile.build` 的 `rust_common_cmd` |
| Rust 的编码规范 | `Documentation/rust/coding-guidelines.rst` |

### 12.6.2 读 io_uring 的 opcode 表

```bash
# 1. uapi 里的 opcode 枚举
sed -n '256,330p' /work/ai/cwork/linux-v7.4-rc3/include/uapi/linux/io_uring.h

# 2. 内核侧的热路径表（prep + issue 回调）
sed -n '54,120p' /work/ai/cwork/linux-v7.4-rc3/io_uring/opdef.c

# 3. 冷路径表（名字 + 清理回调）
grep -n "io_cold_defs\[\]" /work/ai/cwork/linux-v7.4-rc3/io_uring/opdef.c

# 4. 某个 opcode 的完整实现，比如 SEND
grep -n "^int io_send" /work/ai/cwork/linux-v7.4-rc3/io_uring/net.c
```

再往下一层，追「一个 SQE 从提交到完成」的全程：

| 步骤 | 函数 | 文件 |
| --- | --- | --- |
| 1. 取出 SQE | `io_submit_sqes()` | `io_uring/io_uring.c:io_submit_sqes` |
| 2. 解析 SQE | `io_init_req()` + `io_issue_defs[opcode].prep` | 各 opcode 的 `*_prep` |
| 3. 派发 | `io_queue_sqe()` | `io_uring/io_uring.c:io_queue_sqe` |
| 4. 阻塞 punt | `io_queue_async()` → io-wq | `io_uring/io-wq.c` |
| 5. 执行 | `io_issue_defs[opcode].issue` | 如 `io_read`、`io_send` |
| 6. 完成 | `io_req_set_res()` + 写 CQE | `include/linux/io_uring.h:io_req_set_res` |

### 12.6.3 跑一个最小的 io_uring 示例

这是本章最值得动手的部分。完整的 syscall 顺序是：

| 步骤 | 系统调用 | 干什么 |
| --- | --- | --- |
| 1 | `io_uring_setup(8, &params)` | 建 ring，拿回 `params.sq_off` / `params.cq_off` |
| 2 | `mmap` × 3 | 按 `IORING_OFF_SQ_RING` / `IORING_OFF_CQ_RING` / `IORING_OFF_SQES` 映射三段 |
| 3 | 填 SQE | 写 `opcode` / `fd` / `addr` / `len` / `user_data` |
| 4 | `io_uring_enter(fd, 1, 0, IORING_ENTER_GETEVENTS, NULL, 0)` | 提交并等完成 |
| 5 | 读 CQE | 从 CQ 环的 `cqes` 偏移读 `res` 和 `user_data` |
| 6 | `munmap` + `close` | 清理 |

骨架代码（**这是我自己写的示意代码，不是从内核抄的**）：

```c
/* 最小 io_uring 读一个文件 —— 示意代码，非内核源码 */
#include <stdio.h>
#include <string.h>
#include <fcntl.h>
#include <unistd.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <linux/io_uring.h>

static int uring_setup(unsigned entries, struct io_uring_params *p)
{
	return (int)syscall(__NR_io_uring_setup, entries, p);
}

static int uring_enter(int fd, unsigned to_submit, unsigned min_complete,
			unsigned flags)
{
	return (int)syscall(__NR_io_uring_enter, fd, to_submit, min_complete,
			     flags, NULL, 0);
}

int main(void)
{
	struct io_uring_params p;
	struct io_uring_sqe *sqe;
	struct io_uring_cqe *cqe;
	void *sq_ring, *cq_ring, *sqes;
	char buf[64];
	int fd, ring_fd;
	size_t sq_size, cq_size;

	memset(&p, 0, sizeof(p));
	ring_fd = uring_setup(8, &p);
	if (ring_fd < 0) { perror("io_uring_setup"); return 1; }

	/* SQ 环大小 = sq_entries * 4（head+tail）+ sq_off.array 指向的数组 */
	sq_size = p.sq_entries * 4;
	cq_size = p.cq_entries * 4;

	sq_ring = mmap(NULL, p.sq_off.array + p.sq_entries * sizeof(__u32),
		       PROT_READ | PROT_WRITE, MAP_SHARED | MAP_POPULATE,
		       ring_fd, IORING_OFF_SQ_RING);
	cq_ring = mmap(NULL, p.cq_off.cqes + p.cq_entries * sizeof(struct io_uring_cqe),
		       PROT_READ | PROT_WRITE, MAP_SHARED | MAP_POPULATE,
		       ring_fd, IORING_OFF_CQ_RING);
	sqes = mmap(NULL, p.sq_entries * sizeof(struct io_uring_sqe),
		    PROT_READ | PROT_WRITE, MAP_SHARED | MAP_POPULATE,
		    ring_fd, IORING_OFF_SQES);
	if (sq_ring == MAP_FAILED || cq_ring == MAP_FAILED || sqes == MAP_FAILED) {
		perror("mmap"); return 1;
	}

	fd = open("/etc/hostname", O_RDONLY);

	/* 填 SQE */
	sqe = &sqes[0];
	memset(sqe, 0, sizeof(*sqe));
	sqe->opcode  = IORING_OP_READ;
	sqe->fd      = fd;
	sqe->addr    = (unsigned long)buf;
	sqe->len     = sizeof(buf);
	sqe->user_data = 0x1234;

	/* SQ 环：tail 指向第 0 个，array[0] = 0 */
	*(unsigned *)((char *)sq_ring + p.sq_off.tail) = 1;
	*(unsigned *)((char *)sq_ring + p.sq_off.array) = 0;

	/* 提交并等完成 */
	if (uring_enter(ring_fd, 1, 1, IORING_ENTER_GETEVENTS) < 0) {
		perror("io_uring_enter"); return 1;
	}

	/* 读 CQE */
	cqe = (struct io_uring_cqe *)((char *)cq_ring + p.cq_off.cqes);
	if (cqe->res < 0) { fprintf(stderr, "read failed: %d\n", cqe->res); return 1; }
	printf("got %d bytes: %.*s\n", cqe->res, cqe->res, buf);

	munmap(sq_ring, p.sq_off.array + p.sq_entries * sizeof(__u32));
	munmap(cq_ring, p.cq_off.cqes + p.cq_entries * sizeof(struct io_uring_cqe));
	munmap(sqes, p.sq_entries * sizeof(struct io_uring_sqe));
	close(fd);
	close(ring_fd);
	return 0;
}
```

**验证手段**：

```bash
# 内核侧看这个进程持有的 ring
cat /proc/<pid>/fdinfo/<ring_fd>

# 追踪系统调用
strace -e trace=io_uring_setup,io_uring_enter,io_uring_register,mmap ./demo

# 内核里的 opcode 支持情况（写个小程序调 IORING_REGISTER_PROBE）
```

`/proc/<pid>/fdinfo/<ring_fd>` 的实现是 `io_uring/fdinfo.c:__io_uring_show_fdinfo` ——
它会打印 SQ/CQ 的大小、features 位、以及**每个 opcode 的支持情况**。

### 12.6.4 看 RISC-V 的启动汇编

```bash
# 1. 复位入口
sed -n '23,40p' /work/ai/cwork/linux-v7.4-rc3/arch/riscv/kernel/head.S

# 2. 真正的初始化
sed -n '212,250p' /work/ai/cwork/linux-v7.4-rc3/arch/riscv/kernel/head.S

# 3. 异常入口的上下文保存
sed -n '160,210p' /work/ai/cwork/linux-v7.4-rc3/arch/riscv/kernel/entry.S

# 4. SBI 提供了哪些扩展
grep -n "SBI_EXT_" /work/ai/cwork/linux-v7.4-rc3/arch/riscv/kernel/sbi.c | head -30
```

读汇编时的顺序建议：

| 顺序 | 看什么 | 为什么 |
| --- | --- | --- |
| 1 | `head.S` 的 `_start` | 知道**从哪进来** |
| 2 | `head.S` 的 `_start_kernel` | 知道**进了 C 之前做了什么** |
| 3 | `entry.S` 的 `handle_exception` | 知道** traps 怎么进来** |
| 4 | `entry.S` 的 `ret_from_exception` | 知道**怎么回去** |
| 5 | `arch/riscv/mm/fault.c` | 知道**缺页怎么处理** |

### 12.6.5 查某个架构缺了哪个 `arch/*/kernel/` 下的实现

```bash
# 1. 看某个架构的 kernel/ 目录里有什么
ls /work/ai/cwork/linux-v7.4-rc3/arch/riscv/kernel/

# 2. 看架构的 Makefile 里链了哪些文件
cat /work/ai/cwork/linux-v7.4-rc3/arch/riscv/kernel/Makefile

# 3. 看架构的头文件目录（asm/ 软链接指向哪）
ls -l /work/ai/cwork/linux-v7.4-rc3/arch/riscv/include/

# 4. 对比两个架构：哪些文件名是共有的
comm -12 <(ls /work/ai/cwork/linux-v7.4-rc3/arch/riscv/kernel/ | sort) \
         <(ls /work/ai/cwork/linux-v7.4-rc3/arch/arm64/kernel/ | sort)
```

判断「一个架构缺了哪个实现」的实用办法是**找通用层调用了但架构层没提供的符号**：

```bash
# 通用层声明了 arch_xxx，但某架构没有定义它 → 链接期报错
grep -rn "arch_.*_init\b" /work/ai/cwork/linux-v7.4-rc3/arch/riscv/
```

### 12.6.6 GDB 断点：六个以上，看什么变量

| # | 断点（函数名） | 文件 | 断下来看什么 |
| --- | --- | --- | --- |
| 1 | `io_uring_setup` | `io_uring/io_uring.c:io_uring_setup` | `entries`、`params` 的初始值；单步到 `io_uring_setup()` 内部看 `sq_entries` / `cq_entries` 怎么定下来 |
| 2 | `io_uring_enter` | `io_uring/io_uring.c:io_uring_enter` | `to_submit`、`min_complete`、`flags`；`ctx->flags` 判断是不是 SQPOLL |
| 3 | `io_submit_sqes` | `io_uring/io_uring.c:io_submit_sqes` | `ctx->submit_state`；`state->index` 是当前处理到第几个 SQE |
| 4 | `io_queue_sqe` | `io_uring/io_uring.c:io_queue_sqe` | `req->opcode`、`req->file`；`io_issue_sqe()` 返回非 0 就说明要 punt 给 io-wq |
| 5 | `io_issue_defs` 的 `prep` 回调（比如 `io_prep_readv`） | `io_uring/rw.c` | `sqe->addr` / `sqe->len` / `sqe->flags`；`req->file` 有没有解析出来 |
| 6 | `io_uring_cmd` | `io_uring/uring_cmd.c:io_uring_cmd` | `file->f_op->uring_cmd` 是不是 NULL；`ioucmd->cmd_op` 是驱动自己的命令号 |
| 7 | `io_sq_thread` | `io_uring/sqpoll.c:io_sq_thread` | `sqd->sq_cpu`、`sqd->sq_thread_idle`；`current->comm` 应该是 `iou-sqp-<pid>` |
| 8 | `io_wq_worker` | `io_uring/io-wq.c:io_wq_worker` | `worker->flags`、`acct->nr_workers`；`current->comm` 应该是 `iou-wrk-<pid>` |
| 9 | `handle_exception` | `arch/riscv/kernel/entry.S:handle_exception` | 单步到 `csrr s4, CSR_CAUSE`（同上）看 `s4` 的值：最高位区分中断/异常，低位是原因码 |
| 10 | `handle_page_fault` | `arch/riscv/mm/fault.c:handle_page_fault` | `regs->cause`、`regs->badaddr`（就是 `entry.S` 里存的 `CSR_CAUSE` / `CSR_TVAL`） |
| 11 | `__sbi_base_ecall` | `arch/riscv/kernel/sbi_ecall.c:__sbi_base_ecall` | `fid` 是哪个 SBI 扩展；返回的 `ret.error` |
| 12 | `io_import_fixed` | `io_uring/rsrc.c:io_import_fixed` | `node->buf` 里预映射好的页；对比普通路径每次重新映射的开销 |

几个好用的 gdb 命令：

```gdb
# 打印一整个 SQE
(gdb) p *sqe
(gdb) p sqe->opcode
(gdb) p sqe->user_data

# 打印 io_ring_ctx 的关键字段
(gdb) p ctx->flags
(gdb) p ctx->sq_entries
(gdb) p ctx->uring_lock

# 打印请求
(gdb) p *req
(gdb) p req->opcode
(gdb) p req->file

# 看 SQ 环当前状态（需要先 cast）
(gdb) p *(unsigned *)((char *)sq_ring + 0)
(gdb) p *(unsigned *)((char *)sq_ring + 4)
```

**一个提醒**：`io_uring_enter` 在 SQPOLL 模式下**不会**走到 `io_submit_sqes()`，
所以断点 3 断不下来是正常的 —— 这本身就是一个有用的观察。

## 12.7 小结

这一章的核心是六句话：

1. **Rust 进内核是「换写法」，不是「换模型」。** `rust/` 下 414 个 `.rs` 文件，
   `kernel` crate 覆盖了几乎所有子系统的**接口**（`rust/kernel/lib.rs` 里 91 个模块声明），
   但实现仍在 C 侧。真正的新东西是 `module!` 宏展开出的那套
   `.modinfo` / `.init.text` / `.initcall6.init` —— **Rust 模块和 C 模块走同一条加载路径**。

2. **内核 Rust 和用户态 Rust 是两种语言。** `#![no_std]`（`rust/kernel/lib.rs:no_std`）、
   没有 unwind（panic 直接 `BUG()`）、分配器分 `kmalloc`/`vmalloc`/用户地址三档、
   只允许四个 nightly 特性（`scripts/Makefile.build:rust_allowed_features`）。

3. **io_uring 换的是模型：控制反转。** 请求写进共享内存的 SQ 环，
   内核异步执行，完成写进 CQ 环。三个系统调用
   （`io_uring_setup` / `io_uring_enter` / `io_uring_register`）之外全是内存操作。
   它的收益是**摊薄每次操作的固定成本**（陷入、唤醒、fd 查找、页表映射），
   **不是**省掉数据拷贝。

4. **SQPOLL 和 io-wq 是两件事。** SQPOLL 让你**提交**不用系统调用（代价是占一个 CPU），
   io-wq 让你**执行阻塞请求**有地方可去（`iou-wrk-*` 线程池）。
   `io_queue_sqe()`（`io_uring/io_uring.c:io_queue_sqe`）的逻辑是：
   **先自己干，干不动才 punt**。

5. **`IORING_OP_URING_CMD` 是 io_uring 最有意思的一步。**
   驱动在 `file_operations` 里挂 `uring_cmd` 回调，
   用户态的驱动专用命令从此能和别的请求一起提交、一起链接、异步完成。

6. **多架构的分层没变，规模的变。** `arch/` 下 21 个架构目录，
   每个都要自己实现启动汇编、异常入口、页表、缺页处理、上下文切换、CPU 特性。
   RISC-V 的特殊之处是**它是特权架构规范**：S-mode 内核必须经 SBI 才能做 IPI、
   远程 fence、重启这些事（`arch/riscv/kernel/sbi.c`），
   因为 M-mode 固件才是唯一能做这些的角色。

**读老文章的心法**：这一章涉及的三样东西（Rust、io_uring、多架构）
**变化的速度远快于内核其它部分**。老文章里「内核是 C 写的」这句话，
在「内核的**实现**主要是 C」这个意义上仍然成立；
但「Rust 只是给驱动作者准备的实验性框架」已经不成立了
（`drivers/gpu/nova-core/` 是完整的生产驱动）。

## 12.8 v7.4 变化对照表

网上讲内核的文章绝大多数写于 4.x / 5.x / 6.x 早期。
这棵树是 **v7.4.0-rc3**，下面这些老说法**已经不成立**（或者位置全变了）：

| 老文章里的说法 | 这棵树里的实际情况 |
| --- | --- |
| 内核完全用 C 写 | 有 **414 个 `.rs`** 在 `rust/` 下，全树 **568 个**；真实驱动有 `drivers/gpu/nova-core/`（86 个 `.rs`）、`drivers/android/binder/`、`drivers/block/rnull/rnull.rs`、`drivers/net/phy/ax88796b_rust.rs` |
| `rust/` 只是个「驱动框架」，几十个文件 | `rust/` 下 **710 个文件、414 个 `.rs`**；`rust/kernel/lib.rs` 里 **91 个** `pub mod`/`pub use` 声明，基本覆盖内核每个子系统 |
| Rust 内核代码能链接 `std` | **不能**。`rust/kernel/lib.rs:no_std` `#![no_std]`；构建系统还额外注入 `-Zcrate-attr=no_std`（`scripts/Makefile.build:rust_common_cmd`）；文档明说只能链 `core`（`Documentation/rust/general-information.rst`） |
| Rust 里 `panic` 会 unwind，可以 `catch_unwind` | **不会 unwind**。`rust/kernel/lib.rs:panic`（带 `#[panic_handler]`）打一条 `pr_emerg!` 然后直接 `bindings::BUG()` |
| Rust 侧用 `module_init()` 宏 | 用的是 **`module!{}` 过程宏**（`rust/macros/lib.rs:module`），展开成 `.modinfo` 静态串、`init_module`/`cleanup_module`（`#[no_mangle]`）、`.initcall6.init` 段的 `.long` 偏移（`rust/macros/module.rs:global_asm`） |
| Rust 内核代码可以用任意 nightly 特性 | **只有四个**：`arbitrary_self_types,asm_goto,generic_arg_infer,used_with_arg`（`scripts/Makefile.build:rust_allowed_features`） |
| `io_uring/` 只有 `io_uring.c` 几个文件 | **91 个条目、约 2.9 万行**；opcode 热路径表在 `io_uring/opdef.c`，冷路径表同名文件后半段，还有 `sqpoll.c`、`io-wq.c`、`uring_cmd.c`、`zcrx.c`、`kbuf.c`、`msg_ring.c`、`tctx.c`、`fdinfo.c` 等 |
| io_uring 只有 `NOP`/`READV`/`WRITEV`/`FSYNC` 几个 opcode | `enum io_uring_op`（`include/uapi/linux/io_uring.h:io_uring_op`）已经 **65 个**，包括 `IORING_OP_URING_CMD`（`include/uapi/linux/io_uring.h:IORING_OP_URING_CMD`）、`IORING_OP_MSG_RING`、`IORING_OP_FUTEX_WAITV`、`IORING_OP_EPOLL_WAIT`、`IORING_OP_RECV_ZC`、`IORING_OP_READ_MULTISHOT` |
| `IORING_SETUP_SQPOLL` 只是一个标志位 | 是一整族：`IORING_SETUP_COOP_TASKRUN`（`include/uapi/linux/io_uring.h:IORING_SETUP_COOP_TASKRUN`）、`IORING_SETUP_DEFER_TASKRUN`（`include/uapi/linux/io_uring.h:IORING_SETUP_DEFER_TASKRUN`）、`IORING_SETUP_NO_MMAP`（`include/uapi/linux/io_uring.h:IORING_SETUP_NO_MMAP`）、`IORING_SETUP_SQE128`、`IORING_SETUP_CQE32`、`IORING_SETUP_SINGLE_ISSUER`、`IORING_SETUP_R_DISABLED`、`IORING_SETUP_SUBMIT_ALL`、`IORING_SETUP_SQ_REWIND`（`include/uapi/linux/io_uring.h:IORING_SETUP_SQ_REWIND`） |
| io_uring 有很多个系统调用 | **仍然只有三个**：`io_uring_setup`（`io_uring/io_uring.c:io_uring_setup`）、`io_uring_enter`（`io_uring/io_uring.c:io_uring_enter`）、`io_uring_register`（`io_uring/register.c:io_uring_register`）。功能扩展都走 `register` 的 opcode，现在有 **38 个**（`enum io_uring_register_op`，`include/uapi/linux/io_uring.h:io_uring_register_op`） |
| 固定文件用 `sqe->fd` 传负数下标 | 用 **`IOSQE_FIXED_FILE` 标志 + 下标**（`include/uapi/linux/io_uring.h:IOSQE_FIXED_FILE`）；SQE 里还多了一个 `personality` 字段（`include/uapi/linux/io_uring.h:personality`） |
| 内核只有 stop / dl / rt / fair / idle 五个调度类 | **六个**：多了 `ext`（sched_ext）。定义是 `DEFINE_SCHED_CLASS(ext)`（`kernel/sched/ext/ext.c:ext_sched_class`），声明在 `kernel/sched/sched.h:ext_sched_class` |
| sched_ext 的代码在 `kernel/sched/ext.c` | 搬到了 **`kernel/sched/ext/` 子目录**（5 个 `.c` 共 18768 行 + 8 个 `.h`），而且**不是独立的 `.o`** —— 被 `#include` 进 `kernel/sched/build_policy.c` |
| sched_ext 可以随便打开 | `CONFIG_SCHED_CLASS_EXT` 依赖 `BPF_SYSCALL && BPF_JIT && DEBUG_INFO_BTF`（`kernel/Kconfig.preempt:SCHED_CLASS_EXT`） |
| RISC-V 内核直接跑在硬件上 | S-mode 下**必须经过 SBI**：`CONFIG_RISCV_SBI`（`arch/riscv/Kconfig:RISCV_SBI`）、`arch/riscv/kernel/sbi.c`（704 行）、`arch/riscv/kernel/sbi_ecall.c`；M-mode 是另一条路（`CONFIG_RISCV_M_MODE`） |
| RISC-V 的页表代码在 `arch/riscv/kernel/vm.c` | **这个文件不存在**。地址空间在 `arch/riscv/mm/pgtable.c`、`arch/riscv/mm/init.c`；缺页处理是 `arch/riscv/mm/fault.c:handle_page_fault` |
| RISC-V 的异常入口是一张 `vectors` 表 | 是 **`excp_vect_table`**（`arch/riscv/kernel/entry.S:excp_vect_table`），入口 `handle_exception` 在 `arch/riscv/kernel/entry.S:handle_exception`；上下文保存靠 `csrr` 读 `CSR_STATUS`/`CSR_EPC`/`CSR_TVAL`/`CSR_CAUSE`（同上） |
| 内核支持三十几种架构 | `arch/` 下实际是 **21 个目录**（alpha…xtensa，含 `um` 这个用户态 ABI 模拟）；RISC-V 和 loongarch 是近十年新增的 |
| 「读一次 `read()` 就是一次系统调用」 | 依然成立，但 io_uring 提供了另一条路；`io_uring/` 的 opcode 表在 `io_uring/opdef.c:io_issue_defs`（热）与 `io_uring/opdef.c:io_cold_defs`（冷） |
| 学习路线里标的 `io_uring/` 89 个、`rust/` 73 个 | **那两个数没错** —— 那张表的口径是**只数 `.c` / `.h`**（`arch/` 9214、`tools/` 5332 都是这么来的）。按同一口径现在仍是 89 与 73；连 `Makefile`、`Kconfig` 一起数才是 `io_uring/` 91 个条目、`rust/` 710 个文件 |

**读老文章的心法**：这一章涉及的三样东西**迭代速度远快于内核其它部分**。
Rust 的目录结构两年一换、io_uring 的 opcode 表每个版本都在加、
架构目录在增在减。所以读这类文章的正确姿势是：
**把「为什么这么做」当主线，把「文件在哪、行号多少」当成待核对项。**

## 12.9 下一章

主线 12 章到此结束。

但这一章只是掀开了现代内核的一角 —— 它提到了 `module_init`、驱动绑定、
设备模型，但都没展开。接下去可以走这条支线：

**[D1 驱动模块：从 `module_init` 到字符设备](../../L4-driver-modules/learning-path/D1-驱动模块-从module_init到字符设备.md)**

它会从一个 `module_init` 开始，把模块怎么被加载、怎么拿到设备号、
怎么注册字符设备、用户态 `open()` 怎么走到驱动的 `read()`/`write()` 串起来。

这一章里 `rust/macros/module.rs` 展开出的 `init_module` 符号、
`include/linux/module.h:module_init` 宏，
在那篇里都会落到具体代码上。

再往前可以走 **[D2 设备模型：驱动绑定与 probe 是怎么被调用的](../../L4-driver-modules/learning-path/D2-设备模型-驱动绑定与probe是怎么被调用的.md)** ——
`module!` 宏展开出的 `.modinfo` 里那些 `alias=` 字符串，
正是设备模型用来把驱动和设备配对的关键。

想看全貌的话，回 **[学习路线](../../L1-getting-started/linux源码学习之路.md)**。
