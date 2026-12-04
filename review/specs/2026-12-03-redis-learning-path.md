# 设计：新增一条 Redis 源码学习路径

日期：2026-12-03
状态：**已实施**（2026-12-04，16 篇成稿 + 赛道首页 + 规则表 + 成长路线全部落地）
作者：growdu × Claude

---

## 〇、一句话结论

**站上缺一条 Redis 线。** 全站已有 Ceph / DPDK / PostgreSQL / pgvector 四条源码内核赛道，
Redis 是最常被提到「要读源码」却最没有入口的那一个。

这条线的原料是 `/work/ai/cwork/redis` —— 一棵 **23 万行**的 C 树，
带 480 个命令的 JSON 元数据、一套模块系统、一套新的哈希表实现，
还有 8.2 之后才有的 B+ tree zset、向量集模块、IO 多线程。
它值得一条**能读下去的**路径，而不是又一批零散的「Redis 知识点」文章。

**本方案 = 一条主线（8 段 × 起步文/进阶文 = 16 篇）+ 一套与 DPDK / pgvector 完全一致的体例。**

---

## 一、事实基线（2026-12-03 实测）

| 事实 | 数值 | 怎么测的 |
| --- | --- | --- |
| 源码树 | `/work/ai/cwork/redis` | — |
| 分支 | `unstable` | `git branch` |
| HEAD | `ff28c55fcc15a84016b2e5571713406d09b8fc01` | `git log -1` |
| HEAD 提交 | `Add tail fast path to zzlInsert for listpack sorted sets (#16335)`，2026-12-03 | `git log -1` |
| 版本坐标 | `git describe --tags` = `8.12-m02-int-184-gff28c55fc`；`git describe` = `with-deprecated-diskstore-11649-gff28c55fc` | 实跑 |
| 与上游的关系 | `git diff --stat origin/unstable HEAD` **为空**，工作区干净 —— **就是上游 redis/redis 的 unstable 分支**，不是私有 fork | 实跑 |
| `src/` 顶层 `.c` | 131 | `ls src/*.c \| wc -l` |
| `src/` 顶层 `.h` | 88 | `ls src/*.h \| wc -l` |
| `src/` 总行数 | 231,712 | `cat src/*.c src/*.h \| wc -l` |
| `src/` 递归 `.c`/`.h` | 227 个文件 / 233,381 行 | `find src \( -name '*.c' -o -name '*.h' \)` |
| 命令 JSON | 480 个 | `ls src/commands/*.json \| wc -l` |
| `deps/` | 9 个子目录（jemalloc / lua / hiredis / linenoise / xxhash / tre / fpconv / hdr_histogram / croaring） | `ls -d deps/*/` |
| 顶层 `modules/` | `vector-sets`（含 `hnsw.c`）等模块，由 `modules/manifest.mk` + `scripts/build.sh` 编排 | 实跑 |
| 关键文件行数 | `server.c` 8838 · `config.c` 4899 · `server.h` 5198 · `object.c` 2052 · `sds.c` 1599 · `zmalloc.c` 1308 | `wc -l` |
| `src/version.h` | `REDIS_VERSION "255.255.255"` —— unstable 分支的占位符 | `src/version.h:1` |

### 1.1 这棵树与「教科书 Redis」的四处出入

写这条线的人必须先知道：**网上大多数 Redis 源码文章讲的是 6.x / 7.x，这棵树不是。**

| 位置 | 教科书（7.x） | 这棵树（unstable） |
| --- | --- | --- |
| 哈希表 | `dictEntry **ht_table[2]` + `dictScanKey` + `_dictNextKey` | **bucket + child bucket 链**新实现（`src/dict.h:160-180`），全树 grep 不到 `dictScanKey` / `_dictNextKey` |
| 键空间 | `dict` 直接存 key | **`kvstore`**（`src/kvstore.c`）包在 `dict` 外面，多 db 分片 |
| 对象结构 | `struct redisObject` 在 `src/server.h` | 在 **`src/object.h:104`**，且多一个 `iskvobj` 位与 `metabits`（元数据位图，含过期时间） |
| zset | listpack / skiplist+dict 二选一 | 多一档 **B+ tree**（`src/zset_btree.c`，`OBJ_ENCODING_BTREE`） |

另外三处「名字对不上」的坑，写文章时必须显式点名，否则读者按网文去找会找不到：

- `src/vector.c` **不是**「向量集」，是一个通用 append-only 动态数组；真正的向量集是**模块** `modules/vector-sets`；
- `src/fwtree.c` 是 **Fenwick Tree（树状数组）**，不是「模糊树」；
- `src/hash_entry.c` 对应的是网文里的 `hashType*` 那层，**没有** `src/hashtable.c`。

### 1.2 这棵树自带的新东西（网文里根本查不到）

- **模块编排层**：顶层 `Makefile` 是模块编排器，`make` 走 `scripts/build.sh`，模块按 `modules/manifest.mk` 决定编不编；
- **内存预取**（`src/memory_prefetch.c`，2025-06 首次提交）：批量命令提前把 key 拉进 cache；
- **IO 多线程**（`src/iothread.c` + `src/threads_mngr.c`）：读写下沉到线程池；
- **命令 JSON 化**：`src/commands/*.json`（480 个）→ 生成 `src/commands.def`，命令元数据不再手写；
- **keyspace 元数据**（`src/keymeta.c`）：过期时间搬进对象位图（`metabits`），不再单独挂一张表。

**这五样就是这条线存在的理由**：它们在任何一篇 2024 年之前的 Redis 文章里都找不到。

---

## 二、赛道设计

### 2.1 赛道元信息

| 字段 | 值 |
| --- | --- |
| id | `redis` |
| title | Redis 源码内核 |
| icon | `fas fa-database` |
| 位置 | `data/learning-path.json` 的 `tracks` **末尾追加**，不打乱既有条目的次序。落地时 redis 是第 9 条（同日追加的 nginx 赛道排第 10 条） |
| 目录 | `docs/source-tracks/redis/` |

### 2.2 阶段表（8 段 / 16 篇）

每一段都是「一个真实问题」，不是「一个知识分类」。段与段之间是**依赖关系**：
上一段没读完，下一段的函数名都认不出来。

| 段 | 标题 | 起步文 | 进阶文 | 这一段要解决的问题 |
| --- | --- | --- | --- | --- |
| L1 | 环境与起步 | 01 源码树地图与构建 | 02 启动全流程与配置系统 | 这棵树长什么样、怎么跑起来、配置怎么被解析 |
| L2 | 内存与字符串底座 | 03 zmalloc：Redis 怎么记自己的内存 | 04 sds：为什么 Redis 不用 `char*` | 内存从哪来、被谁记着账；字符串怎么做到「长度已知」 |
| L3 | 数据结构与编码 | 05 kvstore 与 dict：键空间怎么组织 | 06 紧凑编码：listpack / quicklist / intset 与编码转换 | 一个 key 在内存里到底长什么样；小对象怎么省内存、什么时候转 |
| L4 | 命令执行与对象 | 07 命令表：480 个 JSON 怎么变成命令 | 08 一次命令的完整生命周期 | 命令怎么被找到、怎么被检查、怎么执行、什么时候被拒 |
| L5 | 网络与事件循环 | 09 RESP 协议与连接层 | 10 事件循环与 IO 多线程 | 一个字节怎么变成一条命令；一台机器怎么同时扛十万连接 |
| L6 | 持久化与复制 | 11 RDB 与 AOF：数据怎么落到盘上 | 12 复制链路：从 PSYNC 到增量 | 数据怎么不丢；备机怎么追上来、断线怎么续 |
| L7 | 集群与高可用 | 13 Redis Cluster：槽位、重定向与故障检测 | 14 Sentinel：主从切换的状态机 | 怎么分片、怎么发现故障、怎么切主 |
| L8 | 扩展与可观测 | 15 脚本与模块：Lua、FUNCTION 与 Module API | 16 可观测与性能定位 | 怎么不改内核加功能；线上出问题时先看哪几个数字 |

**16 篇 = 8 段 ×（起步文 + 进阶文）。** 段内编号 `01`–`16` 连续，与 DPDK 赛道同一套编号法
（`LEADING_NUMBER` 规则要求带前缀编号的文章按编号排，见 `tools/build-learning-path.py:sort_key`）。

### 2.3 为什么是这 8 段

1. **L1 先行**：这棵树 23 万行，读者第一个问题是「怎么在里面不迷路」。DPDK 线验证过这条：
   没有「代码地图」这一章，后面每章都会在同一个地方卡住。
2. **L2 先行于 L3**：Redis 的省内存全靠「自己记账」（`zmalloc`）和「自己管字符串」（`sds`）。
   不懂 sds 就看不懂 listpack；不懂 zmalloc 就看不懂 `used_memory` 那几个数。
3. **L3 是 Redis 最有辨识度的部分**：网文讲 Redis 必讲「小 key 用 listpack、大 key 用 hashtable」，
   但**没人告诉你转换的阈值从哪来、转换在哪个函数里做**。这一段是这条线与网文的分水岭。
4. **L4–L5 是执行主干**：命令怎么来、怎么被查、怎么被拒、怎么回包。
   L5 之前，读者对「Redis 是单线程」只有口号级别的理解；读完 L5 才知道 IO 线程动的是哪一段。
5. **L6–L7 是「会出事」的部分**：丢数据、切主、脑裂。放后面，因为需要前面的执行模型才看得懂。
6. **L8 收尾**：扩展（脚本 / 模块 / 自定义类型）与可观测（INFO / SLOWLOG / LATENCY / HOTKEYS）。
   这是读者把这条线读完之后**真正用得上**的两件事。

### 2.4 与既有赛道的分工

| 赛道 | 讲什么 | 本线讲什么 |
| --- | --- | --- |
| `postgresql` / `pgvector` | 数据库内核 + 扩展 | 不重叠 |
| `dpdk` | 用户态网络数据面 | Redis 的网络层（L5）只讲**协议解析与事件循环**，不碰网卡与 PMD |
| `distributed`（历史） | 分布式系统概念 | Redis Cluster（L7）只讲**Redis 这套实现**，不重讲 Raft / Paxos |

---

## 三、文章体例（与 DPDK / pgvector 逐条对齐）

每篇 16 篇文章的结构固定为：

```markdown
---
description: "…… ≤150 字"
---

# NN 标题

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | …… | 2026-12-04 |

> 引言块：版本坐标 + 本章回答哪几个问题 + **本文不讨论什么**

## N.1 …            （编号从本章的段号接续，全篇连续）
## N.2 …
## N.3 …

## N.k 本章要点回顾
### 关键要点        —— 编号列表，9–18 条（实稿落在这个区间），写「读完之后能确定的结论」

## N.(k+1) 接下来    —— 下一章接什么

## 引用              —— 表格：事实 | 出处（file:line）
```

**硬约束**（照抄 `publish/publishkit/contract.py` 与 `tools/check-content-contract.py`）：

- front matter 只有 `description`，长度 **≤ 150**；
- 标题只出现在 H1（sync 会从 H1 抽标题；front matter 不写 `title`）；
- **正文里每一个 `file:line` 引用必须真实存在** —— 这是本方案的核心质量闸门，
  由 `tools/check-source-citations.py` 机械核对（见 §五）。

**「引用」表是这篇文章的账本**：读者可以拿着它逐条回到源码，**这是这条线与网文的根本区别**。

### 3.1 版本坐标块（每篇都要有）

```
> 本文所有行号基于 `/work/ai/cwork/redis`，分支 `unstable`，
> `git describe --tags` = `8.12-m02-int-184-gff28c55fc`，HEAD = `ff28c55f`，
> 核对时间：2026-12-04。
>
> **版本号为什么是 255.255.255**：`src/version.h:1` 是 unstable 分支的占位符，
> 真实发布号在切稳定分支时人工改写（提交 `09577d6bd` 做过一次回退）。
> 认准 `git describe --tags` 的结果，别认 `INFO` 里的 `redis_version`。
```

---

## 四、落地清单

| # | 动作 | 位置 |
| --- | --- | --- |
| 1 | 16 篇文章母稿 | `docs/source-tracks/redis/L{1..8}-*/learning-path/NN-*.md` |
| 2 | 赛道首页（阶段表 + 16 篇清单） | `docs/source-tracks/redis/_index.md` |
| 3 | 8 个阶段首页（各 2 篇清单） | `docs/source-tracks/redis/L{1..8}-*/_index.md` |
| 4 | 规则表加一条赛道 | `data/learning-path.json`（`tracks` 末尾追加） |
| 5 | 成长路线挂载（可选） | `data/journey.json` |
| 6 | 新文章日期固化 | `data/date-overrides.json`（未提交的新文件没有 git 日期，会落到 `2024-01-01`） |

### 4.1 目录与阶段 id

阶段 id 沿用 DPDK 的写法（`L1` + kebab-case 目录名），**目录名就是匹配规则的地址**：

```
L1-getting-started   L2-memory-and-strings
L3-data-structures    L4-command-execution
L5-networking         L6-persistence-and-replication
L7-cluster-and-ha     L8-extensions-and-observability
```

### 4.2 规则表条目

```json
{
  "id": "redis",
  "title": "Redis 源码内核",
  "icon": "fas fa-database",
  "summary": "……",
  "audience": "……",
  "goal": "……",
  "track_match": [{ "path_prefix": "source-tracks/redis/" }],
  "fallback_stage": "L8",
  "stages": [ { "id": "L1", "dir": "L1-getting-started", "title": "……", "goal": "……",
                "match": [{ "path_prefix": "source-tracks/redis/L1-getting-started/" }] }, … ]
}
```

**每个阶段恰好一条 `path_prefix` 规则** —— 与 `data/learning-path.json` 的 note 里的规矩一致：
往已有阶段里加文章，一行规则都不用改。

---

## 五、验收

| # | 检查 | 命令 | 通过标准 |
| --- | --- | --- | --- |
| 1 | 内容契约 | `python3 tools/check-content-contract.py docs/` | 退出码 0（description ≤150 等） |
| 2 | 引用真实性 | `python3 tools/check-source-citations.py --source /work/ai/cwork/redis --docs docs/source-tracks/redis` | **零失效引用**（每个 `file:line` 的文件存在、行号在范围内、代码块里引用的行内容与源文件一致） |
| 3 | 学习路径归类 | `python3 tools/build-learning-path.py --check` | 无 unclassified、无 fallback |
| 4 | 守卫测试 | `python3 -m pytest tests/test_learning_path.py tests/test_redis_track.py` | 全绿 |
| 5 | 站点构建 | `npm run sync && npm run build` | 无死链 |

### 5.1 引用检查器（新增工具）

**实装名是 `tools/check-source-citations.py`，不是本方案初稿里写的 `tools/check-redis-citations.py`。**
原因：nginx 赛道（2026-12-04）需要同一道闸门，于是把它写成了**通用**工具 ——
`--source` 指源码树、`--docs` 指要查的赛道目录。redis 这条线是它的第一个使用者。

`tools/check-source-citations.py` 做三件事：

1. 扫 `--docs` 目录下的正文，抽出所有 `src/<file>.c:<N>` 形式的行内引用，
   以及代码块首行 `// src/<file>.c:<a>-<b>` 这样的锚注释；
2. 逐条核对：文件存在、**行号在文件行数范围内**、**锚区间与代码块里的非空行逐字一致**；
3. 报告失效引用（文件不存在 / 行号越界 / 代码块与源码对不上）。

代码块没有锚注释的**不查** —— 那是示意代码，不是引用。

**这是本方案与「照着网文写」的根本区别**：网文的行号没人核，本文每一条都过机器。

---

## 六、风险与取舍

| 风险 | 处理 |
| --- | --- |
| 这棵树是 unstable，**接口仍会变** | 版本坐标写进每篇；文中明确「别拿它去对 7.x 的老文章」（DPDK 线的同款提醒） |
| 16 篇的体量很大 | 分 8 段交付，每段独立成篇、独立可发布；先出 L1–L2 两段验证体例，再往下推 |
| 网文里的 Redis 知识与本树对不上 | §1.1 的四处出入**逐篇点名**，读者按网文去找会撞墙的地方都标出来 |
| 引用行号漂移 | 行号锚在 commit 上（`ff28c55f`）；树变了就整体重核，不做局部修补 |

---

## 七、交付节奏

1. **第 1 步**：L1–L2（4 篇）——验证体例与引用检查器；
2. **第 2 步**：L3–L5（6 篇）——执行主干；
3. **第 3 步**：L6–L7（4 篇）——持久化、复制、集群、高可用；
4. **第 4 步**：L8（2 篇）+ 赛道首页 + 规则表 + 验收。

**实际交付（2026-12-04）**：四步一次走完，16 篇成稿、9 张目录页（赛道 1 + 阶段 8）、
`data/learning-path.json` 加一条赛道、`data/journey.json` 挂到 p5、
`data/date-overrides.json` 固化发布日期，另加 `tests/test_redis_track.py`（12 道守卫）。

其中 16 篇正文的最长一篇（15 章）初稿 9 万字，**曾是全站最长** ——
比第二名（PostgreSQL 赛道的 8.1 万字）还长出一截，与同赛道其余 15 篇（2 万 ~ 5 万）
也不在一个量级。

**压缩已单独做掉（2026-12-04）**：15 章从 9.0 万字压到 **4.0 万字**，
代码块 78 → 45（代码 6.1 万 → 1.5 万），散文基本没动（2.2 万 → 2.1 万），
表 6,627 → 4,477。压完落在同赛道 05 / 08 / 14 章的区间里，不再是离群值；
**全站最长改为 PostgreSQL 赛道的 8.1 万字**，15 章只排赛道第二。
`p90` 不受影响（仍是 25,701）。
