---
description: "rte_eventdev 是 DPDK 的第三种编程模型：包不再属于某个队列，而是被投递给订阅它的处理者。本文讲清 device 与 adapter 的分工、事件环怎么把网卡包接进来、rx adapter 内部仍在轮询这个关键事实，以及 lib/dispatcher。"
---

# rte_eventdev 与 dispatcher：事件驱动的数据面

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：eventdev 的 device/adapter 分工、事件环模型、rx adapter 内部仍在轮询这个事实、API 改名，以及 26.x 新增的 `lib/dispatcher` 软路由分发层。 | 2026-12-02 |

> 前两章讲了两条路：
> **rte_flow** 把规则下到硬件，**rte_graph** 把软件逻辑组织成图。
>
> 这一章是第三条路，也是最容易被误解的一条：
> **rte_eventdev** —— 包不再属于「某个队列」，而是**被投递给订阅它的处理者**。
>
> 读完之后你应该能回答：
> 1. eventdev 的 device 和 adapter 怎么分工？
> 2. **「事件驱动」是不是就不用轮询了？**（答案：不是）
> 3. `rte_eventdev_configure` 这个名字去哪了？
> 4. `lib/dispatcher` 是干什么的？

本文所有行号基于 `/Users/growduduan/cwork/dpdk`（`27.03.0-rc0`）。

## 9.1 第三种模型：包不属于队列

传统模型里，**包和队列是绑定的**：

```
网卡 0 的 RX 队列 3  →  核 2 处理  →  网卡 1 的 TX 队列 1
```

这个模型有个硬约束：**谁收的包，只能交给处理它的那个核**。
核之间的负载均衡、业务的动态迁移，都很难做。

eventdev 的模型是**发布/订阅**：

```mermaid
flowchart LR
    A["事件设备<br/>event device"] -->|"投递给订阅者"| B["事件端口<br/>event port"]
    A --> C["事件端口"]
    B --> D["worker 线程<br/>dequeue"]
    C --> E["worker 线程<br/>dequeue"]
```

**包里带的是「我要去哪个端口」的信息，而不是「我从哪个队列来」。**
worker 订阅了哪些端口，就收到哪些端口的包 —— **这才是「动态负载均衡」的来源**。

## 9.2 device 与 adapter 的分工

### 9.2.1 event device：事件环

eventdev 的核心是**事件环**（event ring）。软件实现的版本在
`lib/eventdev/rte_event_ring.c`。它管的是「事件怎么排队」。

### 9.2.2 adapter：把真实数据源接进事件环

**网卡不是 event device**。把网卡接进事件环的，是 **adapter**：

| adapter | 头文件 | 接什么 |
| --- | --- | --- |
| **eth rx** | `lib/eventdev/rte_event_eth_rx_adapter.h` | 网卡收包 → 事件 |
| **eth tx** | `lib/eventdev/rte_event_eth_tx_adapter.h` | 事件 → 网卡发包 |
| timer | `lib/eventdev/rte_event_timer_adapter.h` | 定时器 |
| crypto | `lib/eventdev/rte_event_crypto_adapter.h` | 加密设备 |
| dma | `lib/eventdev/rte_event_dma_adapter.h` | DMA 设备 |
| vector | `lib/eventdev/rte_event_vector_adapter.h` | 向量（SIMD）收包 |

> **注意头文件拆分**：`rte_event_ethdev_adapter.h` 已经拆成了
> `rte_event_eth_rx_adapter.h` 和 `rte_event_eth_tx_adapter.h` 两个 ——
> 一个负责进，一个负责出，方向不同、生命周期也不同。

## 9.3 一个关键事实：adapter 内部仍在轮询

这是本章最重要的一段。看 rx adapter 的收包函数：

```c
rxa_eth_rx(struct event_eth_rx_adapter *rx_adapter, uint16_t port_id,
```

`lib/eventdev/rte_event_eth_rx_adapter.c:rxa_eth_rx`。它做的第一件事是：

```c
n = rte_eth_rx_burst(port_id, queue_id, mbufs, BATCH_SIZE);
```

`lib/eventdev/rte_event_eth_rx_adapter.c:rte_eth_rx_burst`。

**它还在调 `rte_eth_rx_burst()`。**

也就是说：

```mermaid
flowchart LR
    A["网卡"] -->|"轮询"| B["rx adapter<br/>rte_eth_rx_burst"]
    B -->|"攒成一批<br/>rxa_flush_event_buffer"| C["事件环"]
    C -->|"dequeue"| D["worker"]
```

**「事件驱动」改变的是包在软件里的分发方式，不是硬件的取包方式。**
网卡那侧依然是轮询。

> **为什么这样设计**：网卡的硬件描述符机制（06 章讲过）就是「我写好了你来看」，
> 没有中断就没有事件。要做真正的中断式收包，硬件和驱动都要改 ——
> eventdev 没有走这条路，而是**在轮询之上加了一层灵活的分发**。
>
> 这也是为什么 eventdev 适合**多队列不对称**的场景：
> 收包队列多、发包队列少，或者反过来。

## 9.4 API：名字改了

```c
rte_event_dev_count(void);                    /* :566 */
rte_event_dev_configure(uint8_t dev_id, ...); /* :871 */
rte_event_queue_setup(uint8_t dev_id, ...);   /* :1035 */
rte_event_port_setup(uint8_t dev_id, ...);    /* :1266 */
rte_event_port_link(uint8_t dev_id, ...);     /* :2089 */
rte_event_enqueue_burst(uint8_t dev_id, ...); /* :2655 */
rte_event_dequeue_burst(uint8_t dev_id, ...); /* :2836 */
```

`lib/eventdev/rte_eventdev.h`。

**老名字 `rte_eventdev_configure` / `rte_eventdev_enqueue_burst` 已经不存在了**：

```
$ grep -rn "rte_eventdev_configure" lib/ --include="*.h"
lib/eal/include/rte_service_component.h:114
```

只有一处**注释里的举例**还写着旧名字。**代码里必须用 `rte_event_dev_*`。**

> 这一处改名很容易踩坑：老文章里的
> `rte_eventdev_configure(dev_id, &config)` 在 27.03 上编译不过，
> 而报错信息会指向一个不存在的函数，容易让人以为是别的问题。

## 9.5 一个完整的例子：`examples/eventdev_pipeline`

`examples/eventdev_pipeline/pipeline_worker_generic.c` 是最好的入门材料。
它的初始化顺序很清晰：

| 步骤 | API |
| --- | --- |
| 配置 event device | `rte_event_dev_configure()` |
| 建队列（worker 侧） | `rte_event_queue_setup()` |
| 建队列（tx 侧） | `rte_event_queue_setup()` |
| 建端口 | `rte_event_port_setup()` |
| **连端口** | `rte_event_port_link()` |
| 建 rx adapter | `rte_event_eth_rx_adapter_create()` |
| 建 tx adapter | `rte_event_eth_tx_adapter_create()` |

工作线程的循环就两行：

```c
nb_rx = rte_event_dequeue_burst(dev_id, port_id, &ev, 1, 0);   /* :32 */
...
nb_tx = rte_event_enqueue_burst(dev_id, port_id, &ev, ...);      /* :54 */
```

批量版本在 `examples/eventdev_pipeline/pipeline_worker_generic.c:rte_event_dequeue_burst`（dequeue）和 `examples/eventdev_pipeline/pipeline_worker_generic.c:rte_event_enqueue_burst`（enqueue）。

**「连端口」（`rte_event_port_link`）是 eventdev 的关键一步** ——
它把「网卡队列 → 事件端口」连起来，也把「事件端口 → 事件端口」连起来。
链路的方向决定了包往哪走。

## 9.6 `lib/dispatcher`：eventdev 之上的软路由

26.x 新增了一个库（commit `ecca8a0be6` "lib: introduce dispatcher library"）：

```c
typedef bool (*rte_dispatcher_match_t)(const struct rte_event *event,
```

`lib/dispatcher/rte_dispatcher.h:rte_dispatcher_match_t`。

```c
typedef void (*rte_dispatcher_process_t)(uint8_t event_dev_id,
```

`lib/dispatcher/rte_dispatcher.h:rte_dispatcher_process_t`。

| API | 作用 |
| --- | --- |
| `rte_dispatcher_create()` | 建一个 dispatcher |
| `rte_dispatcher_register()` | 注册一条「匹配函数 + 处理函数」 |
| `rte_dispatcher_bind_port_to_lcore()` | 把端口绑到某个核 |
| `rte_dispatcher_service_id_get()` | 拿服务 id |

**它解决的问题**：eventdev 的端口是**静态连**的 ——
端口 A 的包一定去端口 B。但真实业务里，「什么包去哪里」往往是**按内容决定的**
（五元组哈希、订阅关系、优先级）。

dispatcher 就是**eventdev 之上的软路由层**：
按 `match_fun` 判断事件该给谁，再调 `process_fun` 处理。

```c
rte_dispatcher_register(struct rte_dispatcher *dispatcher,
	rte_dispatcher_match_t match_fun, void *match_cb_data,
	rte_dispatcher_process_t process_fun, void *process_cb_data);
```

`lib/dispatcher/rte_dispatcher.h:rte_dispatcher_register`。

## 9.7 三种模型怎么选

| 模型 | 什么时候用 | 代价 |
| --- | --- | --- |
| **传统循环** | 逻辑简单、固定流程、一个核一个流水线 | 负载不均时难调 |
| **rte_flow** | 匹配和动作能表达成硬件规则 | 硬件能力受限；不支持就自己兜底 |
| **rte_graph** | 软件逻辑复杂、要复用、要动态编排 | 引入一层调度开销 |
| **rte_eventdev** | 多队列不对称、要按内容分发 | 模型重，链路是静态的（用 dispatcher 补） |

> **它们不是互斥的**。真实项目里常见的是组合：
> 用 rte_flow 把大部分流量在硬件上处理掉，
> 剩下的「需要复杂判断」的包交给 rte_graph 或 eventdev。

## 9.8 本章要点回顾

1. **device 管事件环，adapter 把真实数据源接进来**
2. **adapter 内部仍在轮询**（`rte_event_eth_rx_adapter.c:rxa_eth_rx` 调 `rte_eth_rx_burst`）
   —— 事件驱动改的是软件里的分发，不是硬件取包
3. **API 改名**：`rte_eventdev_configure` → `rte_event_dev_configure`，
   老名字只在注释里还留着
4. **端口靠 `rte_event_port_link()` 连接**，方向决定流向
5. **`lib/dispatcher` 是 eventdev 之上的软路由层**（commit `ecca8a0be6`），
   补上了「按内容分发」这块

## 9.9 接下来

- **10 章**：DPAA2 上的 DPDK —— 硬件 mempool、DPAA2 的 PMD 收包路径，
  以及 PTP/1588 在这个平台上的落点。
- **11 章**：数据面卸载 —— cryptodev、ipsec、bpf 这三条把工作交给硬件的路。
