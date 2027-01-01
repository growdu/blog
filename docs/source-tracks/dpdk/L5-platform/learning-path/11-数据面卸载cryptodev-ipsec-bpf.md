---
description: "DPDK 有三条把工作交给硬件的路：cryptodev 做加密、ipsec 做 IPsec 协议栈、bpf 把一段 C 代码 JIT 成机器码。本文按 27.03 源码讲清 ipsec 与 cryptodev 的分工边界、eBPF 的加载与执行机制，以及「硬件卸载不等于不用 CPU」的边界在哪。"
---

# 数据面卸载：cryptodev、ipsec 与 eBPF

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：ipsec 与 cryptodev 的分工边界、eBPF 的加载与 JIT 执行机制、26.11 新增的 `dpdk-validate-bpf` 工具，以及「卸载」这件事的三条路各能省掉什么。 | 2026-12-02 |

> 07 章讲的是「把**转发规则**交给网卡」。
> 这一章讲另外三条路：**加密**、**IPsec 协议栈**、**一段自定义代码**。
>
> 它们和 rte_flow 的区别在于：rte_flow 交出去的是**匹配和动作**，
> 这三条交出去的是**计算**。
>
> 读完之后你应该能回答：
> 1. ipsec 和 cryptodev 是什么关系？谁管协议、谁管算密码？
> 2. eBPF 在 DPDK 里是怎么跑起来的？为什么它比「下发一条规则」灵活得多？
> 3. **「硬件卸载」是不是就不用 CPU 了？**

本文所有行号基于 `/Users/growduduan/cwork/dpdk`（`27.03.0-rc0`）。

## 11.1 三条路，先分清楚

| 路 | 交出去的是什么 | 谁能做 |
| --- | --- | --- |
| **rte_flow** | 匹配 + 动作 | 网卡 |
| **cryptodev** | 一次加密/解密运算 | 加密设备 |
| **ipsec** | 一整套 IPsec 协议处理 | 组合的 |
| **eBPF** | 一段你自己写的 C 代码 | CPU（JIT 后仍跑在 CPU 上） |

> **注意 eBPF 那一行**：它其实**不卸载**，只是把「写一段 C 代码然后编译」
> 这件事做得更顺手、更安全。见 §11.3。

## 11.2 ipsec 与 cryptodev 的分工

这是本章最容易搞混的一处。**先看边界**：

```mermaid
flowchart TD
    A["应用：我要发一个 IPsec 包"] --> B["rte_ipsec_session_prepare()<br/>准备会话"]
    B --> C{"算密码用谁?"}
    C -->|"CPU 算"| D["rte_ipsec_pkt_cpu_prepare()<br/>lib/ipsec/rte_ipsec.h"]
    C -->|"加密设备算"| E["rte_ipsec_pkt_crypto_prepare()<br/>lib/ipsec/rte_ipsec.h"]
    E --> F["rte_cryptodev_enqueue_burst()<br/>lib/cryptodev/rte_cryptodev.h"]
    D --> G["rte_ipsec_pkt_process()<br/>lib/ipsec/rte_ipsec.h"]
    F --> G
```

| 库 | 职责 |
| --- | --- |
| **`lib/ipsec`** | **组包与 SA 管理** —— ESP 头怎么拼、SA 怎么存、怎么选算法 |
| **`lib/cryptodev`** | **只做密码运算** —— 对一段数据做 AES/SHA/ChaCha |

### 11.2.1 ipsec 的四个关键 API

```c
rte_ipsec_session_prepare(struct rte_ipsec_session *ss);
```

`lib/ipsec/rte_ipsec.h:rte_ipsec_session_prepare` —— **准备会话**。这一步会算出
「加密需要哪些 IV、要做哪些哈希」，但**不碰具体数据**。

```c
rte_ipsec_pkt_cpu_prepare(const struct rte_ipsec_session *ss, ...);
```

`lib/ipsec/rte_ipsec.h:rte_ipsec_pkt_cpu_prepare` —— **用 CPU 算**密码。

```c
rte_ipsec_pkt_crypto_prepare(const struct rte_ipsec_session *ss, ...);
```

`lib/ipsec/rte_ipsec.h:rte_ipsec_pkt_crypto_prepare` —— **交给加密设备算**。

```c
rte_ipsec_pkt_process(const struct rte_ipsec_session *ss, struct rte_mbuf *mb[], ...);
```

`lib/ipsec/rte_ipsec.h:rte_ipsec_pkt_process` —— **处理包**：组 ESP 头、填 IV、加密载荷。

> **关键区别在「prepare」和「process」的分工**：
> `prepare` 决定「要做哪些运算」，`process` 执行「组包 + 触发运算」。
> 中间那步「谁来算」是可切换的 —— **同一套 ipsec 代码，
> 换个 cryptodev 就从 CPU 卸载到硬件**。

### 11.2.2 cryptodev 的会话与入队

```c
rte_cryptodev_sym_session_create(uint8_t dev_id, ...);
```

`lib/cryptodev/rte_cryptodev.h:rte_cryptodev_sym_session_create` —— 创建**对称**加密会话。

```c
rte_cryptodev_enqueue_burst(uint8_t dev_id, uint16_t qp_id, ...);
```

`lib/cryptodev/rte_cryptodev.h:rte_cryptodev_enqueue_burst` —— 批量提交运算请求。

> **cryptodev 的设备五花八门**：软件实现、ARM 的 crypto extension、
> Intel 的 AES-NI、QuickAssist 卡、NVIDIA 的 GPU……
> 但接口是一样的，所以换硬件不用改 ipsec 那层代码。

## 11.3 eBPF：在数据面上跑自己写的代码

### 11.3.1 它是什么

eBPF 允许你**写一小段 C，编译成 eBPF 字节码，挂在网卡的收包路径上执行**。

```c
rte_bpf_elf_load(const struct rte_bpf_prm *prm, const char *fname, ...);
```

`lib/bpf/rte_bpf.h:rte_bpf_elf_load` —— 从 **ELF 文件**加载。

```c
rte_bpf_exec(const struct rte_bpf *bpf, void *ctx);
```

`lib/bpf/rte_bpf.h:rte_bpf_exec` —— 执行一个包。

```c
rte_bpf_exec_burst(const struct rte_bpf *bpf, void *ctx[], uint64_t rc[], ...);
```

`lib/bpf/rte_bpf.h:rte_bpf_exec_burst` —— **批量执行**。

```c
rte_bpf_get_jit(const struct rte_bpf *bpf, struct rte_bpf_jit *jit);
```

`lib/bpf/rte_bpf.h:rte_bpf_get_jit` —— 拿到 **JIT 编译后的机器码**。

### 11.3.2 JIT：eBPF 字节码怎么变成能跑的东西

```
你的 .c  →  clang -target bpf  →  .o（eBPF 字节码）  →  rte_bpf_elf_load()
                                                                   ↓
                                                            验证（bpf_validate.c）
                                                                   ↓
                                          JIT 编译（bpf_jit_x86.c / bpf_jit_arm64.c）
                                                                   ↓
                                                          原始机器码，在 CPU 上跑
```

JIT 后端在 `lib/bpf/bpf_jit_x86.c` 和 `lib/bpf/bpf_jit_arm64.c`。
`rte_bpf_get_jit()` 就是让你把这段机器码取出来。

### 11.3.3 eBPF 不卸载 —— 这是关键

**eBPF 最终还是在 CPU 上执行。** 它没有把活交给网卡。

那它省了什么？省的是**灵活性**：

| | rte_flow | eBPF |
| --- | --- | --- |
| 表达力 | 受限于**每款网卡**支持的项 | **C 语言能写的都能写** |
| 部署 | 要下到硬件，有版本/能力约束 | 加载一个 ELF 文件 |
| 性能 | 硬件执行，零 CPU | **JIT 后接近原生**，但仍占 CPU |
| 适用 | 高 PPS 的固定规则 | 复杂的、每包不同的判断 |

> **一句话**：rte_flow 是「把规则交给网卡」，eBPF 是「用一种更方便的方式在网卡
> 的收包回调里跑自己的代码」。
>
> **eBPF 的执行位置**可以是网卡的 RX 回调
> （`lib/bpf/rte_bpf_ethdev.h`），也可以是普通应用代码里手动调
> `rte_bpf_exec()`。前者才是「数据面 eBPF」。

### 11.3.4 一个新工具：`dpdk-validate-bpf`

26.11 加了一个预校验工具（`doc/guides/rel_notes/release_26_11.rst`，
构建在 `app/meson.build`）：

```bash
dpdk-validate-bpf <prog.o>
```

**它的价值**：eBPF 字节码要进内核或进网卡路径，出错的后果很严重。
这个工具**在加载前就告诉你这段代码能不能用**，
不用等到跑起来才发现「验证器拒绝」。

> 库里的验证逻辑在 `lib/bpf/bpf_validate.c`，
> 调试辅助在 `lib/bpf/bpf_validate_debug.c`。

## 11.4 卸载的边界在哪

回到开头那个问题：**「硬件卸载」是不是就不用 CPU 了？**

| 事情 | 能不能卸载 | 说明 |
| --- | --- | --- |
| 按五元组匹配 | ✅ | rte_flow |
| 按五元组分发到不同队列 | ✅ | rte_flow + RSS |
| 简单改头（VLAN/MAC/IP） | ✅ | rte_flow |
| 校验和 | ✅ | 网卡 offload |
| AES 加密 | ✅ | cryptodev |
| 完整的 IPsec 协议栈 | ⚠️ | **只有部分实现能全卸载** |
| 任意复杂逻辑 | ❌ | eBPF（仍在 CPU） |

> **实践里最常见的误判**：以为「用了 rte_flow 就完全不占 CPU」。
> 实际上 rte_flow 规则**匹配上了但要丢给 CPU 处理**的那些包，
> 依然要走完整条软件路径。
> 流量的**分布**决定卸载率 —— 一个网卡的流量如果五元组很散，
> 硬件表的利用率就上不去。

## 11.5 本章要点回顾

1. **`lib/ipsec` 管协议与 SA，`lib/cryptodev` 只管算密码**
   —— 两者通过 `prepare` / `process` 的分工解耦
2. **同一套 ipsec 代码，换 cryptodev 就从 CPU 卸载到硬件**
3. **eBPF 是「更方便的写代码」，不是「卸载」** —— JIT 后仍在 CPU 上跑
4. **JIT 后端有 x86 与 arm64 两套**（`lib/bpf/bpf_jit_*.c`）
5. **26.11 新增 `dpdk-validate-bpf`**，在加载前做验证
6. **卸载率取决于流量分布**，不是「用了 rte_flow 就零 CPU」

## 11.6 接下来

- **12 章**：性能定位 —— telemetry、xstats、perf 与 PMU。
  这一章要回答整个合集的 goal 里那句话：
  **「说清楚每个性能瓶颈出在哪一层」**。
