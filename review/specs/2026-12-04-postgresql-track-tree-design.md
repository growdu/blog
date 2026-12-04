# 设计：把 PostgreSQL 赛道重排成一棵多叉树

日期：2026-12-04
状态：待批准
作者：growdu × MCode
取代：`review/specs/2026-12-03-postgresql-learning-path-extraction.md` 的「阶段划分」部分

---

## 〇、一句话结论

**现在这条赛道有两套互相打架的坐标系，所以「关系」无从表达。**

阶段是按**主题**分的（L1 起步 / L2 存储 / L7 逻辑复制…），而真正的阅读顺序是
按**一条连续主线**编的（`01 编译` → `14 列存`）。两套坐标系交叉且顺序错位
（03 在 L3、10 在 L8、12/13 横跨 L6/L7），于是：

- 读者看到的是「按主题堆料」，不是「一条能走下去的线」；
- 阶段体量严重失衡（L7 有 **77 篇**，L4 只有 **9 篇**）—— 阶段是按「有多少
  现成素材」分的，不是按「学习线该走多远」分的；
- 主线 14 篇本身是一本连贯教材，但**没有一篇声明前驱/后继**，全赛道 207 篇
  里只有 17 篇提到前后关系；
- 8 个阶段的目录页各自手写「主线 / 延伸阅读 / 其它材料 / 下一阶段」，互不
  感知 —— 关系断裂的根源就在这里。

**方案 = 把赛道重排成「20 个一级阶段（按 PG 真实的 `src/backend/` 一级模块
划）→ 1~3 个子阶段（对应二级源码目录）→ 文章」的多叉树，叶子只有三种角色
（主线 / 专题 / 素材），主线顺序由规则表显式声明并在页面上渲染成「上一篇 /
下一篇」，目录页改为生成。**

阶段划分的依据不是「怎么分好看」，而是**PostgreSQL 源码本身的模块结构**：
把 207 篇文章里出现的 `src/backend/<模块>/` 引用全部抽出来统计，得到 24 个
被文章覆盖的一级模块，合并掉 4 个过薄的，剩 20 个。这样划出来的阶段，
顺序天然就是「由浅入深」—— 先认识进程怎么起来，再看数据怎么落盘、怎么被
读到、怎么并发、怎么复制出去。

这不是推翻 12-03 那份 spec —— 它的**阶段 1（复线 + spine 机制 + 段目录页体例）**
已经落地并被上游采纳，本设计是在它之上继续：**把 8 个阶段拆成 20 个、补出子阶段
层、把「主线两篇」的隐含约定变成显式声明、把目录页从手写改成生成。**

---

## 一、事实基线（2026-12-04 实测）

### 1.1 规模与分布

| 事实 | 数值 | 怎么测的 |
| --- | --- | --- |
| 文章数 | **207 篇**（另 9 个 `_index.md` 入库） | `find docs/source-tracks/postgresql -name '*.md' ! -name '_index.md'` |
| 总字节 | **5 570 031 B ≈ 5.32 MB** | 同上 `cat \| wc -c` |
| 一级阶段 | 8 个 | `ls docs/source-tracks/postgresql/` |
| 最厚阶段 | **L7 逻辑复制 77 篇（37%）** | 逐阶段计数 |
| 最薄阶段 | **L4 事务 9 篇** | 同上 |
| 单篇体量跨度 | **99 B ~ 144 207 B**（三个数量级） | `wc -c` 排序 |
| 体量分档 | 空壳(<500B) **13** / 短文(0.5–3KB) **32** / 中(3–20KB) **81** / 长(>20KB) **81** | 脚本统计（去掉 front matter 与代码块） |

### 1.2 两套坐标的错位（主线 14 篇 vs 阶段归属）

主线 14 篇带 `01`~`14` 编号，是一本连续教材。它们的物理位置：

| 编号 | 标题 | 所在阶段 |
| --- | --- | --- |
| 01 | 编译调试与代码布局 | L1 |
| 02 | 进程架构与生命周期 | L1 |
| 03 | 查询管线全景 | **L3** |
| 04 | 存储抽象层 SMGR | **L2** |
| 05 | 缓冲区管理 | **L2** |
| 06 | 堆表与 MVCC | **L4** |
| 07 | B-Tree 索引 | **L3** |
| 08 | 事务、锁与并发 | **L4** |
| 09 | WAL 与恢复 | L5 |
| 10 | 进阶特性 | **L8** |
| 11 | 崩溃恢复深入 | L5 |
| 12 | 物理复制深入 | L6 |
| 13 | 逻辑复制深入 | L7 |
| 14 | 列存与 cstore_fdw | **L8** |

编号顺序与阶段顺序**系统性错位**：03 在 L3 但 04/05 在 L2；10 在 L8 但
11/12 在 L5/L6。读者按阶段读会得到「L2 读完 L3 再倒回 L2」的错觉。

### 1.3 关系表达：几乎为零

| 事实 | 数值 | 怎么测的 |
| --- | --- | --- |
| 主线 14 篇里声明了「上一篇/下一篇」的 | **0 篇** | grep「上一篇/下一篇/前一节/下一节」 |
| 全赛道提到前后关系的文章 | **17 篇 / 207**（8%） | 同上 |
| 主线篇内部交叉引用 | 778 处 `N.M` 形式 + 5 处「第 N 章」 | grep（12-03 spec 记录） |

### 1.4 重复与空壳（本次实测，非估计）

| 类别 | 数量 | 方法与结果 |
| --- | --- | --- |
| 完全同文 | **0 组** | 去掉 front matter + 归一空白后 MD5 比对 |
| 归一后前 400 字相同 | **0 组** | 同上 |
| TF-IDF 余弦 ≥ 0.50 | **3 组** | 去代码块后取词，剔除 df<2，`cos ≥ 0.50` |
| 空壳（<500 B） | **13 篇** | 见 §四 |

3 组高相似：

| 相似度 | 文章对 | 处置 |
| --- | --- | --- |
| 0.605 | `pa_decode/概要设计说明书-v2.md` ↔ `pa_decode/概要设计说明书.md` | 留 v2，删 v1 |
| 0.570 | `L6/详解完整恢复及基于时间点的恢复.md` ↔ `L5/PostgreSQL 时间线解析.md` | 留前者（更完整），删后者 |
| 0.547 | `L8/cstore-fdw-deep-dive` ↔ `L8/citus-columnar-deep-dive` | 两者主题不同，**不删**，降级为素材层 |

### 1.5 非上游内容（按用户决定：**不删，降级为素材层**）

搬迁前按「逐篇读过原文」数出 41 篇。搬迁之后改用**可复算的路径规则**
判定 —— 规则写在 `tools/rewire-postgresql-track.py` 的
`material_source()` 里，判据不读正文：读正文的话，同一篇换个文件名
结论就变了，规则没法复算。

| 判据 | 角色 |
| --- | --- |
| 落在内部设计稿目录里（`ai_coding/` `logical_parallel_apply/` `pa_decode/` `sqlserver/`） | 内部设计稿 |
| 文件名以分支名开头（`opengauss` `polardb`） | 分支源码解读 |
| 整个阶段都是选型对比（`L20 ecosystem`，非源码） | 选型对比 |

清理 17 篇之后，这条规则在磁盘上命中 **27 篇**：

| 类别 | 清理后篇数 | 说明 |
| --- | ---: | --- |
| 内部设计稿 | 17 | `ai_coding/` 7、`sqlserver/` 5、`logical_parallel_apply/` 3、`pa_decode/` 2 |
| 分支源码解读 | 3 | openGauss 并行解码、openGauss CSN 全序、PolarDB 逻辑解码 |
| 选型对比 | 7 | `L20 ecosystem` 整段 |

余下 **149 篇**以 PG 上游源码解读为主，角色是「专题」。

### 1.6 改造面（哪些地方会被牵动）

| 事实 | 影响 |
| --- | --- |
| 生成器 `classify()` 是**两级扁平**：`stages` 是平铺 list，阶段互斥贪心分配，**无 children 概念** | 多叉树必须改生成器 |
| 规则表只有 `match` / `spine` 两个键 | 需新增 `children` / `tier` / `prev`+`next` |
| `data/journey.json` 硬引用 `postgresql/L1`…`L8` | 阶段 id 变更必须同步 |
| 阶段 `_index.md` 是**入库手写**（9 个） | 改为生成，需新建目录页生成机制 |
| `spine` 规则用 `path_exact` 精确到文件 | 跨阶段拆分主线时不能靠前缀匹配 |
| `data/redirects.json` + `write_redirects()` 已存在 | 旧 URL 兼容有现成路 |

---

## 二、目标形态

### 2.1 一级阶段：8 → 20，按 PG 真实源码模块划

> **这一节在 2026-12-04 下午修订过**：初稿写的是 12 个阶段，按「我挑的模块」
> 划分。用户指出「PostgreSQL 那么复杂的东西怎么可能只有 8 个阶段」—— 对，
> 12 个也还是我拍脑袋的粒度。**改按 PostgreSQL 真实的 `src/backend/` 一级
> 模块来划**，粒度由源码结构决定，不由素材多少决定。

依据：把 207 篇文章里出现的 `src/backend/<模块>/<子目录>/` 引用全部抽出来
统计，得到 **24 个被文章覆盖的一级模块**；其中有实质文章量的有 20 个，
合并掉 4 个过薄的（`utils/cache` 的内容归入 `catalog`、`parser+nodes` 归入
`executor`、`commands` 归入 `extensions`、`libpq` 归入 `main`），得 **20 个
阶段**。

| 阶段 | PG 模块 | 主题 | 源码坐标 | 篇数 |
| --- | --- | --- | --- | --- |
| **L01** | `main` | 进程启动与代码布局 | `src/backend/main/` | 16 |
| **L02** | `postmaster` | 后台进程家族 | `src/backend/postmaster/` | 5 |
| **L03** | `storage` | 存储引擎与共享内存 | `src/backend/storage/` | 12 |
| **L04** | `access/heap` | 堆表与元组 | `src/backend/access/heap/` | 6 |
| **L05** | `access/transam` | MVCC 与事务 | `src/backend/access/transam/` | 7 |
| **L06** | `access/index` | 索引通用层 | `src/backend/access/index/` | 3 |
| **L07** | `access/nbtree` | B-tree 与 Hash 索引 | `src/backend/access/nbtree/ hash/` | 4 |
| **L08** | `catalog` | 系统目录 | `src/backend/catalog/` | 9 |
| **L09** | `xlog` | WAL 记录与恢复 | `src/backend/access/xlog*/` | 9 |
| **L10** | `executor` | 执行器 | `src/backend/executor/` | 4 |
| **L11** | `optimizer` | 优化器 | `src/backend/optimizer/` | 2 |
| **L12** | `commands` | 内置命令与 DDL | `src/backend/commands/` | 1 |
| **L13** | `replication/physical` | 流复制与高可用 | `src/backend/replication/ walsender/ walreceiver/` | 21 |
| **L14** | `replication/logical` | 逻辑复制解码 | `replication/logical/ pgoutput/ reorderbuffer/ snapbuild/` | 49 |
| **L15** | `replication/apply` | 订阅端 apply 与 DDL 同步 | `replication/logical/ worker_internal/` | 24 |
| **L16** | `utils` | 通用工具与缓存 | `src/backend/utils/` | 7 |
| **L17** | `extensions` | 扩展与插件机制 | `src/backend/commands/extension.c` | 10 |
| **L18** | `foreign` | 列存与外部表 | `src/backend/foreign/ cstore_fdw/ citus/` | 4 |
| **L19** | `perf` | 性能剖析与基准 | `tools/ pgbench/` | 4 |
| **L20** | `ecosystem` | 竞品对比与选型（非源码） | `—` | 7 |

阶段按**源码依赖顺序**排列（main → postmaster → storage → access → catalog →
xlog → executor → optimizer → replication → utils → 扩展），这条顺序本身就是
「由浅入深」：先认识进程怎么起来，再看数据怎么落盘、怎么被读到、怎么并发。

---

### 2.1.1 每篇文章的归属（逐篇实测，204 篇）

清单里只列 `.md` 文章。另有 **2 篇 HTML 文章**（`ddl同步架构-html.html`、
`sqlserver逻辑复制ddl-html.html`）是同名 `.md` 的另一种格式，不算独立
文章 —— 它们跟着同伴走：前者随 `ddl同步架构.md` 落在 L14，后者随
`sqlserver/` 目录下的适配方案落在 L15。

搬迁后赛道实存 **190 篇**（204 − 17 清理 + 3 篇原就未列入清单的跑题与
空壳）。

**190 是「docs/ 里的 `.md`」这个口径。** 站上这条赛道实际显示 198 片叶子，
差的 8 片是另外两种东西：上面那 2 篇 HTML 文章，以及 **6 个视频内容单元**
（`source/_posts/video/`，由 `tools/build-video-pages.py` 生成，不在 `docs/`
里）——postgresql 赛道的 `track_match` 含 `video/`，所以它们也归这条赛道。
角色分布同理：专题在 `.md` 口径下是 149 篇，站点口径下是 157 篇（+2 HTML
+6 视频单元）。

### L01 `main` —— 进程启动与代码布局（16 篇）

源码坐标：`src/backend/main/`

- `Postgres中postmaster代码解析(--boot和--single).md`
- `code-server调试postgresql.md`
- `initdb.md`
- `learning-path/01-build-and-codebase.md`
- `learning-path/02-process-architecture.md`
- `meson-pg/index.md`
- `part1.md`
- `pg_complie_and_run.md`
- `pg_ctl.md`
- `pgsql_main_structure.md`
- `postgresql-libpq-mechanism/index.md`
- `postgresql-module-architecture/index.md`
- `postgresql启动流程.md`
- `postgresql基操.md`
- `postgresql源码编译.md`
- `使用meson编译pg.md`

### L02 `postmaster` —— 后台进程家族（5 篇）

源码坐标：`src/backend/postmaster/`

- `postgresql-background-worker/index.md`
- `BgWriter.md`
- `Checkpoint.md`
- `WalWriter.md`
- `checkpoint机制浅析.md`

### L03 `storage` —— 存储引擎与共享内存（12 篇）

源码坐标：`src/backend/storage/`

- `PosgreSQL FSM文件解析 – 蛋挞.md`
- `file/pgsql_page.md`
- `learning-path/04-storage-abstraction.md`
- `learning-path/05-buffer-manager.md`
- `linux-shared-memory/index.md`
- `mm/pgsql内存管理.md`
- `pgsql_storage.md`
- `pg共享内存.md`
- `postgresql-memory-management/index.md`
- `postgresql-shared-memory/index.md`
- `干货  PostgreSQL数据表文件底层结构布局分析 - 知乎.md`
- `postgresql-latch-mechanism/index.md`

### L04 `access/heap` —— 堆表与元组（6 篇）

源码坐标：`src/backend/access/heap/`

- `postgresql-toast-deep-dive/index.md`
- `PostgreSQL的insert语句执行过程分析 - 墨天轮.md`
- `Postgresql触发器详解.md`
- `insert_data.md`
- `postgresql-read-a-row-deep-dive/index.md`
- `learning-path/06-heap-and-mvcc.md`

### L05 `access/transam` —— MVCC 与事务（7 篇）

源码坐标：`src/backend/access/transam/`

- `learning-path/08-locks-and-concurrency.md`
- `postgresql-mvcc/index.md`
- `postgresql-row-lock-deep-dive/index.md`
- `postgresql-row-lock/index.md`
- `postgresql-running-xacts-snapshot/index.md`
- `postgresql-transaction-lifecycle/index.md`
- `opengauss-csn-total-ordering/index.md`

### L06 `access/index` —— 索引通用层（3 篇）

源码坐标：`src/backend/access/index/`

- `postgresql-core-features/index.md`
- `learning-path/07-btree-index.md`
- `learning-path/10-advanced-topics.md`

### L07 `access/nbtree` —— B-tree 与 Hash 索引（4 篇）

源码坐标：`src/backend/access/nbtree/ hash/`

- `pg常用函数.md`
- `postgresql-partition-handling/index.md`
- `postgresql-vs-sqlserver-partitioning/index.md`
- `stats.md`

### L08 `catalog` —— 系统目录（9 篇）

源码坐标：`src/backend/catalog/`

- `postgresql-schema-search-path/index.md`
- `命名空间.md`
- `多数据库模式命名空间问题.md`
- `postgresql-catalog-snapshot-deep-dive/index.md`
- `postgresql-catalog-storage/index.md`
- `postgresql-read-catalog-table/index.md`
- `postgresql-syscache-deep-dive/index.md`
- `postgresql-logical-replication-publish-via-partition-root/index.md`
- `postgresql-logical-replication-tables-lifecycle/index.md`

### L09 `xlog` —— WAL 记录与恢复（9 篇）

源码坐标：`src/backend/access/xlog*/`

- `PostgreSQL 时间线解析.md`
- `full_page_writes/index.md`
- `learning-path/09-wal-and-recovery.md`
- `learning-path/11-crash-recovery.md`
- `pg_checksum.md`
- `postgresql-wal-record-types/index.md`
- `wal机制浅析.md`
- `xlog.md`
- `数据库崩溃恢复.md`

### L10 `executor` —— 执行器（4 篇）

源码坐标：`src/backend/executor/`

- `learning-path/03-query-pipeline.md`
- `postgresql-rangevar-and-data-structures/index.md`
- `postgresql-stream-execution-logic/index.md`
- `postgresql-parallel-worker/index.md`

### L11 `optimizer` —— 优化器（2 篇）

源码坐标：`src/backend/optimizer/`

- `postgresql-senior-kernel-developer/index.md`
- `postgresql-user-capabilities/index.md`

### L12 `commands` —— 内置命令与 DDL（1 篇）

源码坐标：`src/backend/commands/`

- `postgresql-logical-replication-options/index.md`

### L13 `replication/physical` —— 流复制与高可用（21 篇）

源码坐标：`src/backend/replication/ walsender/ walreceiver/`

- `PostgreSQL 同步流复制原理和代码浅析-阿里云开发者社区.md`
- `PostgreSQL复制槽实操.md`
- `PostgreSQL数据库复制——后台一等公民进程WalReceiver&startup交互_postgressql walreceive线程_肥叔菌的博客-CSDN博客.md`
- `PostgreSQL的后台进程walsender分析 - 关系型数据库 - 亿速云.md`
- `Postgresql存储、索引及系统优化、主备切换/index.md`
- `docker搭建Postgresql主备集群.md`
- `learning-path/12-physical-replication.md`
- `pg_replication.md`
- `pg_replication_keepalive.md`
- `pg_slot.md`
- `pg_walreceiver.md`
- `pg_walsender.md`
- `pgsql_repmgr/index.md`
- `postgresql startup处理 - postgresql内核分析 - SegmentFault 思否.md`
- `postgresql-create-replication-slot-deep-dive/index.md`
- `postgresql——流复制和wal日志（八）.md`
- `postgresql流复制同异步分析.md`
- `repmgr_cluster.md`
- `repmgr实现原理.md`
- `详解完整恢复及基于时间点的恢复.md`
- `postgresql-flame-graph/index.md`

### L14 `replication/logical` —— 逻辑复制解码（49 篇）

源码坐标：`replication/logical/ pgoutput/ reorderbuffer/ snapbuild/`

- `DDL.md`
- `LogLogicalMessage详解.md`
- `ai逻辑解码.md`
- `ddl同步架构.md`
- `learning-path/13-logical-replication.md`
- `logical_use.md`
- `opengauss-parallel-decoding-design/index.md`
- `pg-recvlogical-deep-dive/index.md`
- `pg15逻辑复制支持DDL.md`
- `pglogical.so.md`
- `pglogical支持DDL搭建教程.md`
- `pglogical详解/index.md`
- `pgoutput_change到HeapTupleSatisfiesVisibility调用栈分析/index.md`
- `polardb逻辑解码源码解读/index.md`
- `postgresql-apply-leader-worker-code-analysis/index.md`
- `postgresql-apply-parallel-lock-stream/index.md`
- `postgresql-apply-parallel-worker-code-analysis/index.md`
- `postgresql-apply-parallel-worker/index.md`
- `postgresql-logical-replication-add-guc/index.md`
- `postgresql-logical-replication-apply-parallel-tuning/index.md`
- `postgresql-logical-replication-catalog-visibility/index.md`
- `postgresql-logical-replication-ddl-dml-ordering/index.md`
- `postgresql-logical-replication-ddl-trigger-apply-worker/index.md`
- `postgresql-logical-replication-docker-setup/index.md`
- `postgresql-logical-replication-end-to-end-flow/index.md`
- `postgresql-logical-replication-end-to-end/index.md`
- `postgresql-logical-replication-lsn-flow/index.md`
- `postgresql-logical-replication-monitoring/index.md`
- `postgresql-logical-replication-parallel-worker/index.md`
- `postgresql-logical-replication-partitioned-insert-flow/index.md`
- `postgresql-logical-replication-reorderbuffer-transaction/index.md`
- `postgresql-logical-replication-spill-deep-dive/index.md`
- `postgresql-logical-replication-stream-publisher/index.md`
- `postgresql-logical-replication-streaming-spill/index.md`
- `postgresql-logical-replication-throughput-benchmark/index.md`
- `postgresql-logical-replication-with-partitioned-tables/index.md`
- `postgresql-logical-replication-worker-model/index.md`
- `postgresql-reorder-buffer-code-analysis/index.md`
- `postgresql-reorderbuffer-c-function-reference/index.md`
- `postgresql-snapbuild-deep-dive/index.md`
- `postgresql-snapbuild-find-snapshot-deep-dive/index.md`
- `postgresql逻辑复制-DML/index.md`
- `指定列同步对逻辑复制支持DDL的影响.md`
- `逻辑复制支持ddl问题.md`
- `逻辑复制源码分析.md`
- `逻辑复制解惑.md`
- `逻辑解码/index.md`
- `逻辑解码DDL-Replay框架设计/index.md`
- `逻辑解码支持DDL/index.md`

### L15 `replication/apply` —— 订阅端 apply 与 DDL 同步（24 篇）

源码坐标：`replication/logical/ worker_internal/`

- `ai_coding/ddl_design_improve.md`
- `ai_coding/ddl写入wal日志的影响.md`
- `ai_coding/ddl存储生命周期.md`
- `ai_coding/新增逻辑复制同步系统表.md`
- `ai_coding/逻辑复制支持DDLAI提示词.md`
- `ai_coding/逻辑复制支持DDL概要设计.md`
- `ai_coding/逻辑复制支持ddl ai配置流程.md`
- `ai_coding/逻辑复制支持同步系统表概要设计.md`
- `logical_parallel_apply/逻辑复制并行apply依赖冲突检测设计文档.md`
- `logical_parallel_apply/逻辑复制并行apply接口文档.md`
- `logical_parallel_apply/逻辑复制并行apply概要设计文档.md`
- `pa_decode/概要设计说明书-v2.md`
- `pa_decode/概要设计说明书.md`
- `pa_decode/逻辑复制发布端现状.md`
- `sqlserver/babelfish ddl已知限制.md`
- `sqlserver/bbf创建分区表.md`
- `sqlserver/sqlserver模式逻辑复制支持ddl.md`
- `sqlserver/内核执行babelfish上下文需要考虑的问题.md`
- `sqlserver/支持逻辑复制同步ddl适配sqlserver方案.md`
- `sqlserver/逻辑复制同步ddl适配bbf面临的挑战.md`
- `支持ddl评审相关问题.md`
- `逻辑复制性能测试.md`
- `逻辑复制支持DDL需求分析.md`
- `逻辑解码ddl replay支持sqlserver模式.md`

### L16 `utils` —— 通用工具与缓存（7 篇）

源码坐标：`src/backend/utils/`

- `mm/pg_page.md`
- `pg源码对象管理.md`
- `pg-challahscript-tips/index.md`
- `pg_io_调优.md`
- `postgresql-injection-points-test-framework/index.md`
- `postgresql-injection-points-test-unreachable/index.md`
- `postgresql-injection-points/index.md`

### L17 `extensions` —— 扩展与插件机制（10 篇）

源码坐标：`src/backend/commands/extension.c`

- `pg-duckdb-deep-dive/index.md`
- `pg-stat-statements-deep-dive/index.md`
- `pgaudit-deep-dive/index.md`
- `pgbackrest-deep-dive/index.md`
- `pgcrypto-deep-dive/index.md`
- `pgsql扩展.md`
- `pgvector-deep-dive/index.md`
- `postgis-deep-dive/index.md`
- `timescaledb-columnstore-deep-dive/index.md`
- `timescaledb-deep-dive/index.md`

### L18 `foreign` —— 列存与外部表（4 篇）

源码坐标：`src/backend/foreign/ cstore_fdw/ citus/`

- `citus-columnar-deep-dive/index.md`
- `citus-deep-dive/index.md`
- `cstore-fdw-deep-dive/index.md`
- `learning-path/14-column-store.md`

### L19 `perf` —— 性能剖析与基准（4 篇）

源码坐标：`tools/ pgbench/`

- `benchmarksql使用教程.md`
- `flame-graph-analysis/index.md`
- `pgbench-internals/index.md`
- `sql_test.md`

### L20 `ecosystem` —— 竞品对比与选型（非源码）（7 篇）

源码坐标：`—`

- `database-selection-dimensions/index.md`
- `database-specialization-taxonomy/index.md`
- `postgresql-for-everything/index.md`
- `postgresql-history/index.md`
- `pg-dont-do-this/index.md`
- `polardb竞争力分析.md`
- `postgresql-community-gems/index.md`

### 2.2 二级：子阶段

每个一级阶段下建 **1~3 个子阶段**，对应 PG 的**二级源码目录**，形成多叉树
（最深两层）。子阶段按「该阶段下文章的实际主题」划分，只建有文章的：

```
L03 storage（12 篇）
├── 缓冲池与页        → buffer manager / storage/buffer/ / bufpage
├── 共享内存与 IPC    → ipc / shmem / dsm / lwlock
└── 存储抽象与文件    → smgr / file/ / FSM / 关系文件布局

L05 access/transam（7 篇）
├── MVCC 与可见性      → postgresql-mvcc / running-xacts-snapshot
├── 锁机制            → row-lock / row-lock-deep-dive
└── 事务生命周期      → transaction-lifecycle / opengauss-csn-total-ordering
```

体量小的阶段（L06 索引通用层 3 篇、L07 4 篇、L10 4 篇、L11 优化器 2 篇、
L12 内置命令 1 篇、L18 4 篇、L19 4 篇）不建子阶段 —— 一层就够，强行分叉
只会让导航变啰嗦。

实际落地：**13 个阶段建了子阶段，共 33 个**（阶段 ≥5 篇才建，每个阶段
2~3 个）。划分写在 `data/postgresql-substages.json` 里，文章路径相对所属
阶段目录；`tools/rewire-postgresql-track.py` 把它翻译成规则表的
`children`。子阶段是**逻辑分组** —— 文章仍在阶段目录里，没有另建目录。

守卫钉住三条：子阶段之间不重复收同一篇；子阶段收的文章确实属于它父
阶段；子阶段的 id 不撞、都要有标题。

### 2.3 叶子只有三种角色 —— 这就是「关系梳理清楚」的落点

| 角色 | 含义 | 规则表表达 | 页面呈现 |
| --- | --- | --- | --- |
| **主线** | 有序的连续阅读，有前驱/后继 | `spine` + `prev`/`next` | 置顶；渲染「上一篇 / 下一篇」 |
| **专题** | 独立深潜，可单独读 | `match` | 「延伸阅读」区 |
| **素材** | 零散 / 短文 / 草稿 / 外部来源 | `match` + `tier: material` | 「其它材料」区，标注来源与状态 |

主线 14 篇**全部保留**，是这套树的骨架。它们按新顺序分布到 20 个阶段里：

| 主线 | 主题 | 新阶段 |
| --- | --- | --- |
| 01 | 编译调试与代码布局 | L01 main |
| 02 | 进程架构与生命周期 | L01 main |
| 04 | 存储抽象层 SMGR | L03 storage |
| 05 | 缓冲区管理 | L03 storage |
| 03 | 查询管线全景 | L10 executor |
| 07 | B-Tree 索引 | L06 access/index |
| 06 | 堆表与 MVCC | L04 access/heap |
| 08 | 事务、锁与并发 | L05 access/transam |
| 09 | WAL 与恢复 | L09 xlog |
| 11 | 崩溃恢复深入 | L09 xlog |
| 12 | 物理复制深入 | L13 replication/physical |
| 13 | 逻辑复制深入 | L14 replication/logical |
| 10 | 进阶特性 | L06 access/index |
| 14 | 列存与 cstore_fdw | L18 foreign |

主线顺序**按主题依赖**而非旧编号：旧的 03（查询管线）依赖存储层，所以在
04/05 之后；旧的 10（进阶特性）依赖前面几乎全部，放在索引阶段末尾。

主线顺序**不再靠文件名前缀隐含**，改为规则表显式声明：

```json
"spine": [
  {"path_exact": "source-tracks/postgresql/L1-getting-started/learning-path/01-build-and-codebase",
   "next": "source-tracks/postgresql/L1-getting-started/learning-path/02-process-architecture"},
  {"path_exact": "source-tracks/postgresql/L1-getting-started/learning-path/02-process-architecture",
   "next": "source-tracks/postgresql/L5-query-pipeline/learning-path/03-query-pipeline"}
]
```

生成器据此渲染「上一篇 / 下一篇」导航条，并加一道守卫：**主线链必须首尾
相接、无断链、无环、每篇恰好一个前驱与一个后继（首篇无前驱、末篇无后继）**。

这正是当前 14 篇完全缺失的东西：链条是显式的、可校验的、可渲染的。

### 2.5 目录页从手写改为生成

现状：8 个 `_index.md` 各自手写四段结构，改一个阶段要人工改 8 处，
彼此不感知 → 关系必然断裂。

改为**生成器产出**（每个一级阶段与子阶段一个目录页），内容自动含：

1. 本段目标（来自规则表 `goal`）
2. 主线章节表（带「上一篇/下一篇」）
3. 子阶段入口（多叉树的下一层）
4. 延伸阅读（专题层）
5. 其它材料（素材层，标注来源）
6. 上一阶段 / 下一阶段（同级导航）

手工策展只保留在规则表里 —— **一处可改**。

---

## 三、数据模型改动

### 3.1 规则表新增键

```json
{
  "id": "postgresql",
  "title": "PostgreSQL 源码内核",
  "track_match": [{"path_prefix": "source-tracks/postgresql/"}],
  "stages": [
    {
      "id": "L7",
      "title": "事务、MVCC 与并发",
      "goal": "隔离级别到底靠什么实现，行锁在哪一层加上去的",
      "match": [{"path_prefix": "source-tracks/postgresql/L7-transaction-mvcc/"}],
      "spine": [ ... ],
      "children": [
        {
          "id": "L7.1",
          "title": "MVCC 与可见性",
          "match": [{"path_exact": "..."}],
          "spine": [...]
        }
      ]
    }
  ]
}
```

新增键：`children`（子阶段数组）、`tier`（文章角色：spine/topic/material）、
`prev` / `next`（主线显式链接）。

### 3.2 生成器改动

| 改动点 | 现状 | 改成 |
| --- | --- | --- |
| `classify()` | 阶段平铺 list，互斥贪心 | 递归：阶段 → 子阶段 → 文章 |
| `all_track_specs()` | 返回 track spec | 保持，children 由 spec 递归读 |
| `_track_data()` | 输出 stages 扁平数组 | 输出树形结构（保留 `stages` 扁平索引供 journey 用，另加 `tree`） |
| `render_track()` | 渲染阶段列表 | 渲染多叉树，递归出子阶段区块 |
| 新增 | — | `render_stage_page()`：生成阶段/子阶段目录页 |
| 新增 | — | 主线链完整性校验（首尾相接、无环、无断链） |

### 3.3 journey 与其它接线

| 文件 | 动作 |
| --- | --- |
| `data/journey.json` | `postgresql/L1..L8` → 新的 20 个阶段 id（`p4` 走进内核、`p5` 深水区重新分配） |
| `data/date-overrides.json` | 搬家的文章换路径 |
| `data/redirects.json` | 每篇旧路径 → 新路径的重定向 |
| `data/learning-path.json` | 阶段规则全面重写 |
| `tools/build-learning-path.py` | 见 §3.2 |
| `docs/source-tracks/postgresql/**/_index.md` | 手写目录页 → 生成物（从入库改为生成） |
| `tests/test_learning_path.py` | 新增：多叉树一致性、主线链完整性、层级归属唯一 |
| `tests/test_agent_structure.py` | 阶段数面量随层数变化 |
| `tests/test_journey_path.py` | 阶段数面量随层数变化 |
| `README.md` / `agent.md` | 赛道数、阶段数、篇数 |
| `review/scope/…` | 范围台账记一笔 |

---

## 四、清理清单（只删确定的）

按用户决定：**只删确定无价值的，其余降级为素材层。**

### 4.1 空壳（<500 B，13 篇）

指向别处、内容在别处的跳转条目，删掉无损失：

```
L1-getting-started/pg_complie_and_run.md          (468 B)
L1-getting-started/postgresql启动流程.md          (218 B)
L1-getting-started/postgresql源码编译.md          (376 B)
L1-getting-started/使用meson编译pg.md             (271 B)
L2-storage-engine/mm/pg_page.md                   (14 B)
L2-storage-engine/pg源码对象管理.md                (206 B)
L5-wal-and-recovery/Checkpoint.md                 (15 B)
L6-replication-ha/pg_logic_decode.md              (21 B)
L6-replication-ha/pg_slot.md                      (11 B)
L6-replication-ha/repmgr实现原理.md                (192 B)
L7-logical-replication/ai_coding/逻辑复制支持ddl ai配置流程.md  (7 B)
L7-logical-replication/sqlserver/逻辑复制同步ddl适配bbf面临的挑战.md  (322 B)
L8-extensions-perf/pgsql扩展.md                   (490 B)
```

> 注：`L1/使用meson编译pg.md` 等被主线 01 明确引用（「旧文档记的是 PG 16 之前的
> 写法」）—— 删除时需同步改主线 01 的那句引用。

### 4.2 跑题（2 篇，内容根本不是 PostgreSQL）

| 删除 | 理由 |
| --- | --- |
| `L8-extensions-perf/macos安装mysql.md` | 讲的是**装 MySQL**，与本赛道无关 |
| `L8-extensions-perf/taos基本使用.md` | 讲的是 **TDengine**（taosd），与本赛道无关 |

### 4.3 重复（3 组中的 2 处）

| 删除 | 保留 | 依据 |
| --- | --- | --- |
| `pa_decode/概要设计说明书.md` | `pa_decode/概要设计说明书-v2.md` | 余弦 0.605，v2 是新版 |
| `L5/PostgreSQL 时间线解析.md` | `L6/详解完整恢复及基于时间点的恢复.md` | 余弦 0.570，后者更完整 |

`cstore-fdw` ↔ `citus-columnar`（0.547）主题不同，**不删**，降级素材层。

### 4.4 不删的

41 篇非上游内容（内部设计 / 分支解读 / 选型对比）**全部保留**，降级为
素材层并在页面上标注来源（openGauss / PolarDB / 内部设计稿 / 转载）。

### 4.5 清理总量

**删 17 篇**（13 空壳 + 2 跑题 + 2 重复），**降级 41 篇为素材层**，其余
149 篇按主线 / 专题重新归位。删除后赛道剩 **190 篇**。

---

## 五、实施分两批

### 批次一：地基 + 试点（先做）

1. **改生成器**：新增 `children` / `tier` / `prev`+`next` 支持；递归分类；
   主线链完整性校验；阶段目录页生成。
2. **改规则表**：先把 **L01–L07** 七个阶段按新结构写入（20 阶段中的 7 个，
   覆盖存储到索引的完整主线），验证形态。
3. **清理**：删 §4.1 + §4.2 的 15 篇；同步改主线 01 的引用。
4. **接线**：`data/redirects.json` 补旧路径重定向；`journey.json` 同步；
   README / agent.md / 阶段数面量更新。
5. **守卫**：新增多叉树一致性、主线链完整性、层级归属唯一三道测试。

**验收**：L01–L07 的阶段页正确渲染多叉树；主线链无断链；旧 URL 可访问；
全量测试绿。

### 批次二：铺开剩余 8 个阶段

L08–L21 逐个迁移，重复批次一的规则改写 + 接线 + 验证；每阶段一个提交。
其中 L14（逻辑复制解码，49 篇）单独一个提交 —— 它需要拆成多个子阶段。

### 每阶段的提交纪律

- 每个阶段一个 commit，commit 消息写清「迁了什么、为什么」
- 每个 commit 配套单元测试 + 集成测试，且测试通过
- **commit 自包含**：在只含该 commit 的干净检出上独立跑通全部测试
- 提交前全量扫 U+FFFD（本次新增/修改的所有文件）
- 不 `amend` / `reset --soft` 已推提交

---

## 六、代价与风险

| 风险 | 缓解 |
| --- | --- |
| **旧 URL 失效** | `data/redirects.json` 全量补旧路径；`write_redirects()` 已有机制 |
| **journey 守卫红** | 「每个阶段恰好归到一期」的断言在阶段 id 变更时必红 —— 同步改 journey 与面量 |
| **主线顺序变更引发争议** | 顺序按主题依赖重排（旧编号不再代表顺序），需在文档里说明「编号是历史标识，顺序看 `spine`」 |
| **阶段目录页从入库改为生成** | 生成物不入库 —— 需确认 CI 与本地构建链一致（`source/`、`public/` 本就 gitignore） |
| **规则表膨胀** | 207 篇逐条写 `path_exact` 很啰嗦 —— 用 `path_prefix` 兜住子目录，只对同前缀重名的用 `path_exact` |
| **删除不可逆** | 删前逐篇确认；先在 PR 里列出清单 |

---

## 七、不做的事

- 不改文章正文（除主线 01 的失效引用外）
- 不重写主线 14 篇的内容与体例（那是另一轮内容升级的事）
- 不动 `docs/` 以外的赛道（dpdk / pgvector / llm-dev 等）
- 不删那 41 篇非上游内容（只降级）
- 不引入新的前端框架或主题机制（沿用 matery 现有卡片/分区样式）

---

## 八、验收清单（数字，不是感觉）

| 项 | 目标 |
| --- | --- |
| 一级阶段数 | **20**（按 PG 真实一级模块；由 24 个有覆盖的模块合并 4 个过薄的而来） |
| 子阶段数 | **33**（13 个阶段建了子阶段；体量 ≥5 篇的阶段才建） |
| 叶子层级 | 2 层（阶段 → 子阶段 → 文章） |
| 阶段体量 | 1~50 篇（L14 逻辑复制解码最厚；L12 内置命令最薄，1 篇） |
| 清理后总篇数 | **190**（207 − 17） |
| 其中主线 / 专题 / 素材 | **14 / 149 / 27** |
| 站上这条赛道的叶子数 | **198**（190 篇 `.md` + 2 篇 HTML + 6 个视频单元；口径见 §2.1.1） |
| 主线链完整性 | 14 篇首尾相接，无断链无环（守卫钉死） |
| 主线声明前后关系 | 14/14 篇（现为 0/14） |
| 删除篇数 | 17（13 空壳 + 2 跑题 + 2 重复） |
| 旧 URL 可访问 | 190/190（重定向全覆盖） |
| 目录页 | 全部生成，手写目录页清零 |
| 素材层标注 | 27 篇素材在页面上标注来源（内部设计稿 / 分支源码解读 / 选型对比） |
| 全量测试 | 绿 |

## 相关文档

- `review/specs/2026-12-03-postgresql-learning-path-extraction.md` —— 本设计的
  前身。它的阶段 1（复线 + spine + 段目录页体例）已落地；本设计取代它的
  「阶段划分」与「资料区」两节。
- `data/learning-path.json` —— 规则表
- `tools/build-learning-path.py` —— 生成器
- `docs/source-tracks/postgresql/` —— 赛道内容
