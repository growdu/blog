# 分析：数据面（DPDK · VPP）学习路径的后续方向

> 2026-12-02。输入是 `/Users/growduduan/cwork/dpdk` 这棵树（`VERSION` = `27.03.0-rc0`，
> `git describe` = `v26.11-1-gddb3b0c47d`），输出是这条赛道还缺什么、先补什么。
>
> 结论先行：**这条赛道现在的问题不是「文章少」，而是「DPDK 那一半的知识已经过时」**。
> 44 篇文章里，**DPDK 本体只有 4 篇**，而这 4 篇教的东西在当前 DPDK 里有两个已经被上游删掉、
> 一个被搬了家。继续按现有节奏往里加文章，会把过时知识越铺越厚。

---

## 一、事实基线（2026-12-02 实测）

### 1.1 赛道结构

`data/learning-path.json` 里 `dataplane` 赛道：**4 个阶段 / 44 篇文章**。

| 阶段 | 目录 | 篇数 | 内容实况 |
| --- | --- | ---: | --- |
| L1 | `L1-environment` | 19 | 环境搭建、UIO/VFIO、大页、pktgen、ptpclient、VPP 文档、KNI |
| L2 | `L2-architecture` | 7 | **6 篇 VPP**（buffer/vector/数据结构/流程图/抓包）+ **1 篇 DPDK**（无锁队列） |
| L3 | `L3-plugin-dev` | 10 | **全部 fastgtpu / CDU / NXP2160 / VPP 插件实践** |
| L4 | `L4-testing` | 8 | **全部 fastgtpu 测试报告** |

对照其他赛道：`postgresql` 8 阶段、`llm-dev` 8 阶段、`platform-meta` 6 阶段，
`dataplane` 是 4 阶段 —— 排在中间，不算少。

### 1.2 DPDK 本体的覆盖只有 4 篇

44 篇里真正讲 DPDK 源码/用法的：

| 文章 | 位置 | 覆盖的东西 |
| --- | --- | --- |
| `dpdk相关.md` | L1 | 特点与架构图（贴的是网上流传的架构图） |
| `dpdk常用接口指北.md` | L1 | API 清单，**front-matter 自述「基于 dpdk18.11 版本」** |
| `dpdk无锁队列实现.md` | L2 | 经典 `rte_ring` 的原理 |
| `dpdk之kni使用.md` | L1 | DPDK 侧 KNI |

其余 40 篇是 VPP 或 fastgtpu 项目实践。**赛道标题写着「DPDK · VPP」，DPDK 那一半只有一个
1/11 的身位。**

### 1.3 API 覆盖统计（44 篇全量 grep）

```
rte_kni       12 篇      rte_eal_init   3 篇      rte_ring      3 篇
rte_eth_       3 篇      rte_mempool     2 篇
rte_mbuf       0 篇      rte_flow       0 篇      rte_graph     0 篇
rte_node       0 篇      rte_eventdev   0 篇      rte_pipeline  0 篇
rte_lpm        0 篇      rte_hash       0 篇      rte_telemetry 0 篇
vhost          0 篇      bpf            0 篇      ip_frag       0 篇
rte_lcore      0 篇      rte_socket     0 篇      rte_zcopy     0 篇
```

**`rte_mbuf` 是 0 篇** —— DPDK 最核心的数据结构，整条赛道没有一篇文章讲过它。

### 1.4 策展章（`learning-path/`）这条赛道一章都没有

全站已经用「策展章」把赛道做深的先例：

| 赛道 | 策展章数 | 章法 |
| --- | ---: | --- |
| `ceph` | 14 | `docs/source-tracks/ceph/L2-architecture/learning-path/01-…md`，锚定 v22 树 |
| `postgresql` | 14 | 同上，锚定 PG 树 |
| `linux-kernel` | 5 | 同上 |
| **`dataplane`** | **0** | —— |

策展章是本仓库的既定「做深一条赛道」机制：母稿在 `docs/`，**同时发布**到
`source/_posts/.../learning-path/`，章号是**赛道内全局序号**（ceph 01–14、pg 01–14），
正文里给真实函数名 + 文件行号锚点，并带一张「编写人/编写内容/编写时间」的表。

`review/` 的审校工作覆盖了 `distributed`、`engineering`、`linux/L4`、`postgresql`
四个赛道 —— **`dataplane` 一次都没审过**。

### 1.5 版本漂移

现有 DPDK 文章基于 **18.11**（2022 年），树是 **27.03**（2026 年）。中间隔了
**8 个 LTS 版本**。这不是「有点旧」，是「照着文章写代码跑不起来」。

---

## 二、源码事实校正：现有内容具体过时在哪

以下每条都在 `~/cwork/dpdk` 里核对过，附锚点。

### 2.1 会被上游删掉的东西

| # | 事实 | 锚点 | 影响 |
| --- | --- | --- | --- |
| 1 | **KNI 已从 DPDK 删除**（2023-08-01，commit `f78c100bc8` "remove KNI"）。树里 `find -iname "*kni*"` **零命中**，`libkni` 内核模块也不在 | `git show f78c100bc8` | `dpdk之kni使用.md` 教的 API **不存在了** |
| 2 | 同上提交写明替代路径：**virtio_user / tap / XDP**。弃用早在 22.11 宣布 | 同上 | 「把包交给内核协议栈」这条路要重写 |

> **KNI 这条要特别说明**：17 个文件提到 KNI，其中成篇讲 **DPDK 侧** KNI 的只有
> `dpdk之kni使用.md`（`dpdk相关.md` 另有一小节）；其余
> （`fastup-kni设计实现说明文档`、`vpp使用kni`、`fastup适配ptp方案` 等）是
> **VPP 自己的 KNI 插件**（走 `libkni` 内核模块），**依然有效**。
> 所以问题不是「KNI 内容全错」，而是：
> **DPDK 侧的 KNI 内容已经失效，而「DPDK 侧该换成什么」这一篇没人写。**

### 2.2 被搬了家 / 改过形状的东西

| # | 事实 | 锚点 | 影响 |
| --- | --- | --- | --- |
| 3 | **mempool 驱动化**：`rte_mempool_ring.c` 从 `lib/mempool/` 搬到 `drivers/mempool/ring/`。现在有 7 个 mempool driver：`ring` `stack` `bucket` `cnxk` `dpaa` `dpaa2` `octeontx` | `drivers/mempool/ring/rte_mempool_ring.c` | `dpdk无锁队列实现.md` 的文件路径全错 |
| 4 | **`lib/ring/` 重构**：新增 `rte_soring`（多级 ring）、`rte_ring_hts.h`、`rte_ring_rts.h`、`rte_ring_elem.h`（元素化 API）、peek API，并重做内存序（"establish safe partial order" 系列提交） | `lib/ring/rte_soring.h`、`rte_ring_hts.h`、`rte_ring_rts.h`、`rte_ring_elem.h` | 「无锁队列」这一章的**代码骨架已经换了** |
| 5 | **`struct rte_mbuf` 扁平化**：`rte_mbuf_core` / `rte_mbuf_seg` 两个结构体**不存在了** | `lib/mbuf/rte_mbuf_core.h:475` | 讲 mbuf 布局必须重写 |
| 6 | **`struct rte_eth_dev` 搬家**到 `lib/ethdev/ethdev_driver.h:63`（不在 `rte_ethdev.h`） | `lib/ethdev/ethdev_driver.h:63` | 找结构体的人会扑空 |
| 7 | **EAL 拆目录**：`lib/eal/` → `common/` + 平台子目录；`rte_eal_init` 现在在 `lib/eal/linux/eal.c:566`；**`-f/--file` 运行时配置文件和 `rte_eal_args_parse` 都已移除**，改用 `rte_argparse`；`rte_eal_get_hugepage_size` 从来不存在 | `lib/eal/linux/eal.c:566,589,627,751,786,794` | 接口指北里的 EAL 参数一节要重写 |
| 8 | **eventdev API 改名**：`rte_eventdev_configure` → `rte_event_dev_configure`；`rte_event_enqueue_burst` / `rte_event_dequeue_burst` | `lib/eventdev/rte_eventdev.h:871,2655,2836` | 引用旧名的材料全错 |
| 9 | **legacy pipeline API 已删**（commit `d724b7da98`），`lib/pipeline/` 现在只剩 **SWX**（`rte_swx_*` 软件交换机） | `lib/pipeline/rte_swx_pipeline.h` | 「pipeline 库」这个名字现在指向另一套东西 |
| 10 | **`lib/node/rte_node.h` 不存在**，node 的公共 API 全在 `lib/graph/rte_graph.h` | `lib/graph/rte_graph.h:42-44,495` | 按旧路径找 node 定义会找不到 |
| 11 | **`lib/mldev` 是 Machine Learning 设备**（`rte_ml_*`，Marvell），**不是多租户设备** | `lib/mldev/rte_mldev.h:15,296` | 命名误导 |
| 12 | **`lib/vdpa` 不存在**，vDPA 并入 `lib/vhost/rte_vdpa.h` | `lib/vhost/rte_vdpa.h` | — |
| 13 | **`lib/table` 是 SWX table**（`rte_swx_table.h`），**rte_flow 没有通用软件兜底** —— `rte_flow_table` 只存在于 mlx5 / cnxk 驱动内 | `lib/ethdev/rte_flow.h:5707,5725` | — |

### 2.3 「27.03 新特性」是个陷阱

```
git diff --stat v26.11..HEAD
 VERSION | ABI_VERSION | .github/workflows/build.yml | doc/guides/rel_notes/*
 5 files changed, 143 insertions(+), 4 deletions(-)
```

**27.03-rc0 相对 26.11 零代码变更**，只有版本号 + 一个**未填写的 release notes 模板**
（`doc/guides/rel_notes/release_27_03.rst:24-57` 全是注释占位，唯一实质内容是
"No ABI change that would break compatibility with 26.11"）。

**所以「DPDK 27.03 有什么新特性」这个问题在当前这棵树上没有答案**；
有完整清单的是 **26.11**（`release_26_11.rst`），其中面向数据面的条目包括：
flow item 默认掩码与规格结构体大小查询（`rte_flow.h:4428,4446`）、
ethdev 内部 flow graph 解析器辅助 API（`lib/ethdev/flow_graph.c`）、
**graph profiling**（`RTE_GRAPH_PROFILE`，`lib/graph/graph_debug.c:111-161`）、
**graph 调度改为拓扑序 bitmap 扫描**（`lib/graph/graph.c:472,590`）、
BPF 预校验工具 `dpdk-validate-bpf`、ethdev 1.6T 链路速率、模块 EEPROM 解码。

### 2.4 差点搞错、核实后确认没搞错的

| 事实 | 锚点 |
| --- | --- |
| `lib/ip_frag` **仍在积极维护**（2024 年起 overlapping/duplicate fragments、oversized datagram 等一串安全修复），**不是废弃** | commits `be972ccf05`、`87ca15b699`、`23fd984a5a` |
| 新增 `lib/dispatcher`（commit `ecca8a0be6`）—— eventdev 之上的「软路由分发层」 | `lib/dispatcher/rte_dispatcher.h:56,81,132,294` |
| `rte_flow` 的 group / priority / JUMP 跨组机制仍按原样工作 | `lib/ethdev/rte_flow.h:89-129`、`examples/flow_filtering/jump_flow.c:17-28` |

---

## 三、空白地图：27.03 里完全没被覆盖的东西

按「对做网络设备/网关/音视频传输的人有没有用」排序。

| 子系统 | 规模 | 现状 | 为什么该补 |
| --- | --- | --- | --- |
| `rte_flow` 硬件卸载 | `lib/ethdev/rte_flow.h` 6797 行 | **0 篇** | **现代 DPDK 数据面的核心 API**。18.11 时代它刚起步，现在是所有「把活儿交给网卡」的标准写法 |
| EAL / 内存 | `lib/eal/` 307 文件 | 1 篇接口指北里贴过 `eal_hugepage_info_init` | 巨页→memzone→memseg 这条链是 DPDK 一切的地基，也是排查「性能为什么上不去」的第一现场 |
| `rte_graph` / `rte_node` | `lib/graph/` + `lib/node/`（16 个内置节点） | **0 篇** | 26.11 刚重写了它的调度器（拓扑序 bitmap），是新变化最集中的地方 |
| `rte_eventdev` + `lib/dispatcher` | 26 文件 + 新库 | **0 篇** | 事件驱动的数据面模型；`examples/eventdev_pipeline` 可直接跑 |
| mempool driver 化 / 硬件 mempool | `drivers/mempool/` 7 个 driver | **0 篇** | **用户的 NXP2160 就是 DPAA2 平台**，`drivers/mempool/dpaa2/dpaa2_hw_mempool.c` 与 `drivers/net/dpaa2/` 是一整套硬件语义，和软件 mempool 完全是两个世界 |
| SWX pipeline | `lib/pipeline` + `lib/table` + `lib/port` | **0 篇** | 「不用写 C 也能搭软件交换机」的另一条路 |
| 查表 | `rte_lpm` / `rte_hash` / `rte_efd` / `rte_distributor` | **0 篇** | 转发面最基础的查表与负载均衡 |
| 可观测 | `telemetry` / xstats / perf / PMU | **0 篇** | **赛道 goal 明写着「说清楚每个性能瓶颈出在哪一层」** —— 没有观测手段，这句 goal 兑现不了 |
| 数据面卸载 | `cryptodev` / `ipsec` / `bpf` / `gso` / `gro` | **0 篇** | 加密、校验和卸载是网关的常规需求 |
| 多进程 / vhost / vdpa | `examples/multi_process` 等 | **0 篇** | — |

**规模对照**：`lib/eal` 307 个文件，是整个 DPDK 最大的子系统；`lib/ethdev` 41 个；
`lib/eventdev` 26 个。而整条赛道 44 篇文章里，能沾到 DPDK 源码的只有 4 篇。

---

## 四、候选方向

### 方向 A：源码深挖（沿用 ceph / postgresql 的策展章机制）

在现有 4 个阶段里各开一个 `learning-path/` 策展章目录，每章一条主线，配源码行号锚点，
锚定 27.03 这棵树。

- **覆盖**：§三 里的空白地图，八成能吃掉
- **成本**：中偏高（大量源码阅读 + 写作），但每篇都是「一次投入长期复用」
- **好处**：这是仓库**已经跑通两次**的机制（ceph 14 章、pg 14 章），不需要发明新流程
- **风险**：脱离用户自己的 DPAA2 硬件，纯读者可能用不上

### 方向 B：项目反哺（把 fastgtpu / CDU / PTP 的实践提炼成通用知识）

L3/L4 那 18 篇项目文档是**真实工程**，但绑死在 NXP2160 + CDU + fastgtpu 上，
读者学不到可迁移的东西。在它们旁边加「这个项目做法背后的通用 DPDK 原理」策展章。

- **覆盖**：把已有资产的价值放大，材料现成
- **成本**：中
- **风险**：可迁移性取决于提炼得够不够狠；容易写成「fastgtpu 教程第二弹」

### 方向 C：版本对齐（先止损）

把 4 篇 DPDK 旧文按 27.03 重写或加版本勘误；并且**立一条规矩**：从此每篇文章在
front-matter 或开头钉住自己对应的 DPDK 版本。

- **覆盖**：止住「继续教已删除的 API」
- **成本**：低（4 篇）
- **风险**：只是维护，不开新东西；单独做没意义

### 方向 D：性能方法论专项（把 L4 从「测试报告」升级为「瓶颈定位手册」）

以 telemetry / xstats / perf / PMU / NIC 计数器 / NUMA 绑核为轴，配合 `l3fwd` 与
`pktgen` 做实测。

- **覆盖**：直接兑现赛道 goal 里「说清楚每个性能瓶颈出在哪一层」
- **成本**：中高（要硬件、要反复测）
- **风险**：绑定自己的机器；数据不可复现的话文章会空

---

## 五、推荐：A + C 为主轴，D 作为独立阶段，B 作为副产品

### 5.1 阶段表建议

| 阶段 | 动作 | 关键章（策展章） |
| --- | --- | --- |
| L1 `L1-environment` | 改 | ① **版本坐标**：VPP 用的 DPDK 版本 vs 上游 27.03、qoriq 分支的关系；② **KNI 之后**：包怎么进内核协议栈（virtio_user / tap / XDP / af_packet），把 `dpdk之kni使用.md` 升级成「演进史 + 当代答案」 |
| L2 `L2-architecture` | **重做** | ① **一条包的完整链路**：EAL 启动 → memzone → mempool → ring → mbuf → ethdev → PMD 收包（`rte_eal_init` 到 `rx_pkt_burst` 逐段带行号）；② **26.11/27.x 三处大改**：mempool 驱动化、`lib/ring` 新家族、mbuf 扁平化；③ **mbuf 专题**（`rte_mbuf` 布局、私有数据、indirect、chain）—— 现在是 0 篇 |
| L3 `L3-plugin-dev` | 扩 | 保留 VPP 插件线，**新增 DPDK 线**：`rte_flow` 规则怎么写（pattern/action 两段式、group/priority/JUMP）、`rte_node` 怎么注册一个自己的节点 |
| L4 `L4-testing` | 改 | 从「测试报告」里抽出**方法**：怎么造负载、怎么读 xstats、怎么判断丢包是网卡侧还是内存侧 |
| **L5 `L5-offload-and-modern`** | **新增** | `rte_flow` 硬件卸载全解、`rte_eventdev` + `lib/dispatcher`、SWX pipeline、cryptodev/ipsec/bpf |
| **L6 `L6-dpdk-on-dpaa2`** | **新增** | 硬件 mempool（`drivers/mempool/dpaa2`）、DPAA2 PMD 收包路径、RSS/LPM 卸载到硬件、PTP/1588（`examples/ptpclient`、`dpaa2_ptp.c`） |

### 5.2 为什么是 L5 + L6 而不是把东西塞进 L2

- L2 装不下：EAL→PMD 一条链路 + 三处架构大改 + mbuf 专题，已经是三章的量
- L5 讲的是**编程模型**（怎么组织转发逻辑），和 L2 的**运行时**是两件事；
  它也承接了「rte_flow 0 篇」这个最大的洞
- L6 是**平台专题**：用户的 NXP2160/DPAA2 + CDU + PTP 1588 是现成的真材实料
  （`cdu_nxp2160_ptp1588v2实现方案`、`nxp测试报告`、`ptpclient`、`lx2160使用dpdk`），
  这些素材目前散在 L1/L3/L4，从没被组织成一个「DPAA2 上的 DPDK」主题

### 5.3 三条候选路线的对比

| | A 源码深挖 | B 项目反哺 | C 版本对齐 | D 性能方法论 |
| --- | --- | --- | --- | --- |
| 解决「DPDK 一半太薄」 | ✅ 直接 | ⚠️ 间接 | ❌ | ❌ |
| 解决「知识过时」 | ⚠️ 顺带 | ❌ | ✅ | ❌ |
| 兑现赛道 goal（定位瓶颈） | ⚠️ | ⚠️ | ❌ | ✅ |
| 发挥用户现有素材 | ❌ | ✅ | ⚠️ | ✅ |
| 读者可迁移性 | ✅ | ⚠️ | ✅ | ⚠️ |
| 成本 | 中偏高 | 中 | 低 | 中高 |
| 是否仓库既有机制 | ✅ ceph/pg 都这么做 | ⚠️ 需新定形式 | ✅ | ⚠️ 需新定形式 |

**结论**：C 是 A 的前置（不清版本就先别写新章，否则又写一批错的），A 是主干，
D 是最该独立成阶段的一块（因为它兑现 goal 且只有他能测），B 在 A 的 L3/L6 里自然带出来。

---

## 六、落地清单（按仓库既有约定）

新增策展章一章，需要动这些文件（参照 `09e9c4c9 feat(llm-dev)` 的改动清单）：

| 文件 | 动作 |
| --- | --- |
| `docs/source-tracks/dataplane/<阶段>/learning-path/NN-<中文标题>.md` | **新增母稿**。front-matter 只要 `description`（**≤150 字**）；正文带「编写人/编写内容/编写时间」表 + `> 目标：` 块 + 源码行号锚点 + mermaid |
| `docs/source-tracks/dataplane/<阶段>/_index.md` | 阶段页「## 本系列文章」补清单（现有阶段页是**平铺列表**，没有 llm-dev 那种「起步文/进阶文」标注，可按需引入）；同时更新 front-matter 的 `description` 与正文首段 |
| `docs/source-tracks/dataplane/_index.md` | 赛道页。**注意：dataplane 赛道页目前只有阶段链接，没有 llm-dev 那样的「## 本系列文章」分阶段清单** —— 加章时顺手补上 |
| `data/learning-path.json` | 新增阶段 = **新增目录 + 一条 `path_prefix` 规则**（规则从上往下第一条命中即生效；`fallback_stage` 保持指向存在的阶段）。同时更新 `note` 变更日志 |
| `data/date-overrides.json` | 加章节日期 |
| `README.md` | 阶段数 / 篇数（上次更新时顺手修过 ceph 留下的漂移：56→58、595→624） |
| `review/INDEX.md` | 审校索引同步（`09e9c4c9` 加了 llm-dev 四篇时也动了它） |

**章号约定**：赛道内全局序号（ceph 01–14、pg 01–14、linux-kernel 01–05）。

**不需要动的**：`data/tree-migration.json` 只记录 2026-11-17 那次目录树重构的迁移台账，
**新增文章不进它**（`09e9c4c9` 加了 4 篇也没动它）。`tools/build-tree-migration.py` 同理不能重跑。

**守卫**（`tests/test_learning_path.py` 钉着的契约）：

1. 每篇文章恰好落**一条**赛道的一个阶段（不许漏、不许重）
2. `catch_all` 只允许出现在最后一个阶段
3. 站内链接必须带挂载点前缀（主站 `/`、镜像站 `/blog/`）
4. `tools/build-learning-path.py` 必须在两个 CI job 里都跑，且排在 sync 之后、hexo generate 之前

**注意**：`tools/build-tree-migration.py` 现在**不能重跑**（303 篇未归类，台账只能小范围手改），
新文章进台账要手改 `data/tree-migration.json`。

---

## 七、待决问题

1. **L5 / L6 这两个新阶段要不要开？** 开了赛道从 4 阶段变 6 阶段，全站阶段数 58 → 60，
   要改 `README.md` 和 `data/learning-path.json` 的变更日志。
2. **L1/L2 的旧文是重写还是加勘误？** 重写更彻底但会动到已发布文章的 permalink
   （需 `data/redirects.json` 补重定向）；加勘误便宜但正文里 18.11 的代码还是会误导人。
3. **DPAK2 专题（L6）的读者是谁？** 如果只是自用笔记，它更适合留在 `review/`；
   如果要发布，它需要补足「DPAA2 上手」的前置（DPAA2 是什么、DPA/CNI 怎么工作）。

---

## 附：本次核对用到的锚点速查

```
lib/eal/linux/eal.c:566,589,627,633,687,751,786,794,911
lib/eal/common/eal_common_bus.c:60,161 ; lib/eal/common/malloc_elem.c:428
drivers/mempool/ring/rte_mempool_ring.c:16,47,79,109,145
drivers/mempool/dpaa2/dpaa2_hw_mempool.c:55,576
lib/ring/rte_ring_core.h:116 ; lib/ring/rte_soring.h ; lib/ring/rte_ring_elem.h
lib/mbuf/rte_mbuf_core.h:475 ; lib/mbuf/rte_mbuf.h:290,305,1273,1863
lib/ethdev/ethdev_driver.h:63 ; lib/ethdev/rte_ethdev.h:6183
lib/ethdev/rte_flow.h:89,100,101,153,2085,4146,4574,4601,4672,4428,4446
lib/ethdev/flow_graph.c ; lib/graph/rte_graph.h:42-44,262,495-507,533-538
lib/graph/graph.c:472,590 ; lib/graph/graph_debug.c:111-161
lib/eventdev/rte_eventdev.h:871,2655,2836 ; lib/eventdev/rte_event_eth_rx_adapter.c:1030-1075
lib/dispatcher/rte_dispatcher.h:56,81,132,294
lib/pipeline/rte_swx_pipeline.h:102,635,798,886 ; lib/table/rte_swx_table.h
lib/mldev/rte_mldev.h:15,296 ; lib/vhost/rte_vdpa.h ; lib/telemetry/rte_telemetry.h:344
doc/guides/rel_notes/release_27_03.rst:24-57,103 ; doc/guides/rel_notes/release_26_11.rst:61-89,300-328
commits: f78c100bc8(删 KNI) d724b7da98(删 legacy pipeline) ecca8a0be6(dispatcher) ddb3b0c47d(27.03-rc0)
```
