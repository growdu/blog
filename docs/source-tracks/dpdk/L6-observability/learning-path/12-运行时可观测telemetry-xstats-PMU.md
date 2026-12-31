---
description: "怎么在不重启程序的情况下看清 DPDK 的运行状态？本文按 27.03 源码讲清 telemetry 的注册模型与 Unix socket 访问方式、ethdev 注册的那批 /ethdev/* 命令、xstats 与标准 stats 的区别，以及 PMU 计数与 perf 的配合。"
---

# 运行时可观测：telemetry、xstats 与 PMU

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：telemetry 的注册模型与访问方式、ethdev 注册的 14 条 `/ethdev/*` 命令、标准 stats 与 xstats 的区别、PMU 计数与 perf 的配合。 | 2026-12-02 |

> 前面十一章讲的是**机制**。这一章讲**怎么看清机制跑成什么样**。
>
> 这个合集的 goal 里有一句话：
> **「说清楚每个性能瓶颈出在哪一层」**。
> 这句话兑现不了，就只是口号 —— 所以这一章专门讲**观测**。
>
> 读完之后你应该能回答：
> 1. telemetry 是什么？怎么在不重启程序的情况下拿到数据？
> 2. 标准 stats 和 xstats 有什么区别？什么时候该用哪个？
> 3. PMU 计数和网卡计数器，分别能回答什么问题？

本文所有行号基于 `/Users/growduduan/cwork/dpdk`（`27.03.0-rc0`）。

## 12.1 telemetry：一个能问「现在怎么样」的 socket

### 12.1.1 模型

telemetry 的模型极简：**程序注册若干个命令，每个命令是一个回调；
外部通过一个 Unix socket 发命令名，拿 JSON 回包。**

注册只有两个函数：

```c
rte_telemetry_register_cmd(const char *cmd, telemetry_cb fn, const char *help);
```

`lib/telemetry/rte_telemetry.h:rte_telemetry_register_cmd`。

```c
rte_telemetry_register_cmd_arg(const char *cmd, telemetry_arg_cb fn, void *arg, const char *help);
```

`lib/telemetry/rte_telemetry.h:rte_telemetry_register_cmd_arg`。带 `arg` 的版本可以传参数（比如指定端口号）。

**关键点**：`rte_telemetry.h` 里**只有这两个注册接口**。
所有能问的东西，都是某个库注册进去的一个回调。

### 12.1.2 访问方式

socket 在 `lib/telemetry/telemetry.c` 里初始化（`lib/telemetry/telemetry.c:rte_telemetry_init`）。
EAL 启动时会建好这个 socket，一般在运行时目录里：

```bash
# 列出所有可用的命令
echo "list" | socat - UNIX-CONNECT:/var/run/dpdk/telemetry.0

# 问某个命令
echo "/ethdev/list" | socat - UNIX-CONNECT:/var/run/dpdk/telemetry.0
```

> **socket 路径带端口号**（`telemetry.0`）—— 跟 `--file-prefix` 一样，
> 多进程组时用不同前缀区分。

### 12.1.3 ethdev 注册了哪些命令

`lib/ethdev/rte_ethdev_telemetry.c` 注册了一批 `/ethdev/*` 命令（`lib/ethdev/rte_ethdev_telemetry.c:ethdev_init_telemetry`）：

| 命令 | 干什么 |
| --- | --- |
| `/ethdev/list` | 列出所有端口 |
| `/ethdev/stats` | 标准统计 |
| `/ethdev/xstats` | 扩展统计 |
| `/ethdev/dump_priv` | **dump 驱动的私有数据** |
| `/ethdev/link_status` | 链路状态（速率、up/down） |
| `/ethdev/info` | 端口详细信息 |
| `/ethdev/module_eeprom` | 光模块 EEPROM（26.11 新增） |
| `/ethdev/macs` | MAC 地址表 |
| `/ethdev/flow_ctrl` | 流控状态 |
| `/ethdev/rx_queue` / `/ethdev/tx_queue` | **队列级统计** |
| `/ethdev/dcb` | DCB 配置 |
| `/ethdev/rss_info` | RSS 配置 |
| `/ethdev/fec` | FEC 状态 |

> **`/ethdev/dump_priv` 是个狠角色** —— 它能把驱动的私有结构打出来。
> 调 PMD 的时候，这是最后一张底牌。

## 12.2 stats 与 xstats：两套计数

### 12.2.1 标准 stats

```c
int rte_eth_stats_get(uint16_t port_id, struct rte_eth_stats *stats);
int rte_eth_stats_reset(uint16_t port_id);
```

`lib/ethdev/rte_ethdev.h:rte_eth_stats_get`、`lib/ethdev/rte_ethdev.h:rte_eth_stats_reset`。

**固定结构体**，字段在 `struct rte_eth_stats` 里写死：收包数、发包数、
丢包数、错误数……**所有网卡通用**。

```c
struct rte_eth_stats {
	uint64_t ipackets;  /**< Total number of successfully received packets. */
	uint64_t opackets;  /**< Total number of successfully transmitted packets.*/
	uint64_t ibytes;    /**< Total number of successfully received bytes. */
	uint64_t obytes;    /**< Total number of successfully transmitted bytes. */
	/**
	 * Total of Rx packets dropped by the HW,
	 * because there are no available buffer (i.e. Rx queues are full).
	 */
	uint64_t imissed;
	uint64_t ierrors;   /**< Total number of erroneous received packets. */
	uint64_t oerrors;   /**< Total number of failed transmitted packets. */
	uint64_t rx_nombuf; /**< Total number of Rx mbuf allocation failures. */
};
```

`lib/ethdev/rte_ethdev.h`。

> **`imissed` 与 `rx_nombuf` 是两回事，分清它们能省掉一半的排查时间**：
>
> | 计数器 | 谁丢的 | 说明 |
> | --- | --- | --- |
> | `imissed` | **网卡硬件** | RX 队列满了 —— 用户态没及时把包取走 |
> | `rx_nombuf` | **用户态** | 网卡把包交上来了，但**没有 mbuf 可以装** |
>
> `imissed` 涨 → **队列不够 / 处理太慢 / 核数不够**；
> `rx_nombuf` 涨 → **mempool 不够**（04 章那条纪律：每个核单独建池）。

### 12.2.2 xstats

```c
int rte_eth_xstats_get_names(uint16_t port_id, ...);
int rte_eth_xstats_get(uint16_t port_id, struct rte_eth_xstat *xstats, ...);
```

`lib/ethdev/rte_ethdev.h:rte_eth_xstats_get_names`、`lib/ethdev/rte_ethdev.h:rte_eth_xstats_get`。

**先取名字，再取值** —— 因为 xstats 的数量和内容**每款网卡都不一样**：

```c
struct rte_eth_xstat {
	uint64_t id;        /**< The index in xstats name array. */
	uint64_t value;     /**< The statistic counter value. */
};
```

**名字在另一个数组里**（`struct rte_eth_xstat_name`，`rte_ethdev.h:rte_eth_xstat_name`）：
先 `rte_eth_xstats_get_names()` 拿到一串名字，再用 `id` 去
`rte_eth_xstats_get()` 取值 —— 两者靠 **id** 对齐。

驱动侧通过 `eth_xstats_get_t`（`lib/ethdev/ethdev_driver.h:eth_xstats_get_t`）这类回调把
自己的计数器交出来。

### 12.2.3 什么时候用哪个

| | 标准 stats | xstats |
| --- | --- | --- |
| 数量 | 固定，编译期已知 | **每卡不同**，运行期才知道 |
| 拿到值 | 直接读结构体 | 先取名字再取值 |
| 典型用途 | **丢包归因**（`rx_nombuf`） | **定位具体哪个计数器在涨** |

> **`rx_nombuf` 是最该盯的一个标准计数器**：它表示
> 「网卡收到了包，但用户态没有 mbuf 可用」。
> **这个数在涨，就是 mempool 不够** —— 而 mempool 不够通常意味着
> 你没给每个核单独建池（04 章那条纪律）。

### 12.2.4 队列级统计

`/ethdev/rx_queue` 和 `/ethdev/tx_queue` 这两个 telemetry 命令给的是
**队列粒度**的数据。

> **队列级统计是定位问题的关键粒度**：
> 如果总 PPS 上不去，但逐队列看发现**某一个队列占了 90%**，
> 那大概率不是 DPDK 的问题，是**流量分布**的问题（RSS 没配对、或者
> 上游的哈希有偏）。

## 12.3 PMU：CPU 侧的硬件计数器

```c
```

`lib/pmu/rte_pmu.h`。PMU = Performance Monitoring Unit，
是 CPU 自己提供的**硬件性能计数器**。

| 文件 | 内容 |
| --- | --- |
| `lib/pmu/pmu.c` | 通用实现 |
| `lib/pmu/pmu_arm64.c` | arm64 后端 |
| `lib/pmu/rte_pmu_pmc_x86_64.h` | x86 的事件定义 |
| `lib/pmu/rte_pmu_pmc_arm64.h` | arm64 的事件定义 |

`lib/pmu/rte_pmu.h:__rte_pmu_enable_group` 的 `__rte_pmu_enable_group()` 是启用一组计数的入口。

### 12.3.1 PMU 能回答什么

| 问题 | 用什么 |
| --- | --- |
| CPU 是不是 cache miss 太多 | PMU 的 cache 事件 |
| 有多少次 TLB miss | PMU 的 TLB 事件 |
| 是不是在等内存 | PMU 的 stall 事件 |
| 函数热点在哪 | PMU 采样 + perf |

> **和网卡计数器的分工**：
> 网卡的计数器告诉你「**包**发生了什么」（丢了多少、队列满了没有）；
> PMU 告诉你「**CPU**干了什么」（访存多少、有没有 cache miss）。
> **两边对上，才能定位瓶颈。**

### 12.3.2 配合 perf 使用

DPDK 的 PMU 事件会挂到系统的 perf 上，所以可以直接用 perf 工具：

```bash
perf list | grep -i dpdk
perf stat -e <dpdk_event> ./l3fwd
```

`app/proc-info/` 这个工具专门用来 dump 进程的状态
（线程、CPU 亲和、内存布局），排查绑核问题时很有用。

## 12.4 观测工具的三个层次

```mermaid
flowchart TD
    A["包层面<br/>网卡计数器 xstats"] --> D["定位：瓶颈在哪一层"]
    B["队列层面<br/>/ethdev/rx_queue"] --> D
    C["CPU 层面<br/>PMU + perf"] --> D
    E["进程层面<br/>proc-info"] --> D
    F["配置层面<br/>telemetry list"] --> D
```

| 层次 | 工具 | 回答什么 |
| --- | --- | --- |
| 包 | xstats | 包丢了没有、在哪丢的 |
| 队列 | `/ethdev/*_queue` | 队列分布均不均 |
| CPU | PMU / perf | CPU 在忙什么 |
| 进程 | `proc-info` | 线程绑核对不对 |
| 配置 | telemetry | 现在是什么配置 |

## 12.5 本章要点回顾

1. **telemetry 只有两个注册接口**（`lib/telemetry/rte_telemetry.h:rte_telemetry_register_cmd` 与 `lib/telemetry/rte_telemetry.h:rte_telemetry_register_cmd_arg`），
   一切能问的东西都是注册进去的回调
2. **ethdev 注册了 14 条 `/ethdev/*` 命令**（`rte_ethdev_telemetry.c:ethdev_init_telemetry` 起），
   其中 `/ethdev/dump_priv` 能 dump 驱动私有结构
3. **标准 stats 固定、xstats 每卡不同**；`rx_nombuf` 是最该盯的计数器
   —— 它涨就是 mempool 不够
4. **队列级统计是定位流量分布问题的关键粒度**
5. **PMU 看 CPU、网卡计数器看包**，两边对上才能定位瓶颈

## 12.6 接下来

- **13 章**：性能定位 —— 把上一章的观测手段串成一套**排查流程**，
  从现象到根因的分层方法，以及一份可以直接照着走的检查清单。
