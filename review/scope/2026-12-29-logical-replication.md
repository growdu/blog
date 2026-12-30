# PG18 逻辑复制合集审校记录

基线为 PostgreSQL 18.7，源码提交 `fc1dbe144d265f61bab632b1ea8aec598f68780a`。本轮覆盖合集目录中的 92 项，重点复核监控 SQL、解码与回放的职责、故障处理建议。

## 检查方法

从 Markdown 的 SQL 围栏提取引用系统视图或复制相关函数的 SELECT 和 WITH 候选语句。按分号分隔，排除 psql 元命令。此方法不覆盖所有嵌入脚本、动态 SQL、扩展和 C 示例。

第一轮提取 161 条。合并重复示例并修订后，在隔离实例准备 orders、receipt 和两张临时采样表，逐条使用 PREPARE 复核 154 条。147 条通过解析和语义分析。其余 7 条分别属于 DDL 设计接口与 TWPA 设计接口，含未实现功能和占位符，正文已注明适用范围。没有执行查询正文。

## 主要核对点

| 主题 | PG18 依据 |
| --- | --- |
| 默认流式模式 | `src/backend/commands/subscriptioncmds.c:154` |
| 表状态 f 与通信状态 c | `src/include/catalog/pg_subscription_rel.h:62` |
| 解码起点与跳过事务 | `src/backend/replication/logical/snapbuild.c:304` 和 `worker.c:317` |
| 消息进度与刷盘反馈 | `src/backend/replication/logical/worker.c:3596`、3737、3939 |
| 订阅端临时文件 | `src/backend/replication/logical/worker.c:1482` |

## 逐篇清单

数字表示本轮提取到的候选语句数。零表示没有匹配的 SQL。尚未逐行验证全部源码片段、压测结论及第三方补丁。

| 系列 | 文章 | 候选 SQL | 本轮处理 |
| --- | --- | ---: | --- |
| L1 | [逻辑复制：为什么需要，怎么工作](../../docs/source-tracks/postgresql/L14-replication-logical/learning-path/13-logical-replication.md) | 3 | 扫描 |
| L1 | [逻辑复制：一次完整实操](../../docs/source-tracks/postgresql/L14-replication-logical/logical_use.md) | 6 | 扫描 |
| L1 | [逻辑复制：原理解惑](../../docs/source-tracks/postgresql/L14-replication-logical/逻辑复制解惑.md) | 0 | 扫描 |
| L1 | [逻辑复制：DML 数据面全链路](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql逻辑复制-DML/index.md) | 2 | 修订 |
| L1 | [逻辑复制：Docker 一键拉起集群](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-docker-setup/index.md) | 2 | 扫描 |
| L1 | [逻辑复制：从 WAL 到 apply 端到端](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-end-to-end/index.md) | 3 | 修订 |
| L1 | [行身份：REPLICA IDENTITY FULL 与等值比较](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-replica-identity-full/index.md) | 0 | 扫描 |
| L1 | [发布规则：订单如何进入报表库](../../docs/source-tracks/logical-replication/L1-start/pg18-publication/index.md) | 2 | 扫描 |
| L1 | [订阅生命周期：从首次复制到新增表](../../docs/source-tracks/logical-replication/L1-start/pg18-subscription/index.md) | 3 | 扫描 |
| L2 | [逻辑解码：从 WAL 到行级变更](../../docs/source-tracks/postgresql/L14-replication-logical/逻辑解码/index.md) | 1 | 扫描 |
| L2 | [逻辑解码：LogLogicalMessage 的定位与实现](../../docs/source-tracks/postgresql/L14-replication-logical/LogLogicalMessage详解.md) | 0 | 扫描 |
| L2 | [ReorderBuffer：事务与变更流的绑定](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-reorderbuffer-transaction/index.md) | 0 | 扫描 |
| L2 | [逻辑解码：新增一个 GUC 参数](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-add-guc/index.md) | 0 | 扫描 |
| L2 | [ReorderBuffer：事务重组引擎](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-reorder-buffer-code-analysis/index.md) | 0 | 扫描 |
| L2 | [SnapBuild：目录快照子系统](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-snapbuild-deep-dive/index.md) | 1 | 扫描 |
| L2 | [SnapBuild：快照状态机逐路径拆解](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-snapbuild-find-snapshot-deep-dive/index.md) | 0 | 扫描 |
| L2 | [逻辑解码：catalog 与可见性判定](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-catalog-visibility/index.md) | 0 | 扫描 |
| L2 | [ReorderBuffer：95 个函数逐个拆](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-reorderbuffer-c-function-reference/index.md) | 0 | 扫描 |
| L3 | [逻辑复制：walsender 主链路分析](../../docs/source-tracks/postgresql/L14-replication-logical/逻辑复制源码分析.md) | 0 | 扫描 |
| L3 | [逻辑复制：一个事务的完整旅程](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-end-to-end-flow/index.md) | 0 | 修订 |
| L3 | [逻辑复制：LSN 推进全景](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-lsn-flow/index.md) | 2 | 扫描 |
| L3 | [pgoutput：变更可见性调用栈](../../docs/source-tracks/postgresql/L14-replication-logical/pgoutput_change到HeapTupleSatisfiesVisibility调用栈分析/index.md) | 0 | 扫描 |
| L3 | [pg_recvlogical：只读消费者](../../docs/source-tracks/postgresql/L14-replication-logical/pg-recvlogical-deep-dive/index.md) | 2 | 扫描 |
| L3 | [逻辑复制：restart_lsn 怎么推进](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-slot-lsn-advance/index.md) | 2 | 扫描 |
| L3 | [复制槽实操：暂停订阅后数据去哪了](../../docs/source-tracks/logical-replication/L3-protocol/pg18-slot/index.md) | 2 | 扫描 |
| L3 | [消息重发：为什么同一条 INSERT 收到两次](../../docs/source-tracks/logical-replication/L3-protocol/pg18-redelivery/index.md) | 1 | 扫描 |
| L4 | [订阅端 apply 与 DDL 同步：远端事务怎么在本地重放](../../docs/source-tracks/postgresql/L15-replication-apply/learning-path/23-subscription-apply-and-ddl-sync.md) | 4 | 修订 |
| L4 | [分区表：逻辑复制的全链路](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-with-partitioned-tables/index.md) | 1 | 修订 |
| L4 | [Apply Worker：一个进程撑全场](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-worker-model/index.md) | 5 | 修订 |
| L4 | [分区表：INSERT 到 leaf 的完整时序](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-partitioned-insert-flow/index.md) | 4 | 修订 |
| L4 | [Apply Worker：1655 行源码解析](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-apply-parallel-worker-code-analysis/index.md) | 0 | 扫描 |
| L4 | [Apply Worker：与客户端执行差在哪](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-apply-vs-client-dml/index.md) | 2 | 修订 |
| L4 | [Apply Worker：进程模型三坐标](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-subscriber-process-model/index.md) | 1 | 扫描 |
| L4 | [逻辑复制：always-secure search path](../../docs/source-tracks/postgresql/L14-replication-logical/always-secure-search-path/index.md) | 0 | 扫描 |
| L4 | [apply 冲突：七类遭遇与三层处置](../../docs/source-tracks/postgresql/L15-replication-apply/postgresql-apply-conflict-handling/index.md) | 0 | 扫描 |
| L4 | [逻辑复制：一条 UPDATE 的全库之旅](../../docs/source-tracks/postgresql/L15-replication-apply/postgresql-logical-replication-one-update-tour/index.md) | 0 | 扫描 |
| L4 | [Replication Origin：两套 WAL 如何记录同一次提交](../../docs/source-tracks/logical-replication/L4-apply/pg18-origin/index.md) | 3 | 扫描 |
| L4 | [两阶段提交：准备之后，报表库能看见什么](../../docs/source-tracks/logical-replication/L4-apply/pg18-two-phase/index.md) | 4 | 扫描 |
| L4 | [回放原子性：第二张表被锁住，第一行可见吗](../../docs/source-tracks/logical-replication/L4-apply/pg18-atomicity/index.md) | 1 | 扫描 |
| L4 | [崩溃恢复：本地提交、刷盘和远端反馈](../../docs/source-tracks/logical-replication/L4-apply/pg18-durability/index.md) | 2 | 扫描 |
| L5 | [逻辑解码：streaming 与 spill 的分界](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-streaming-spill/index.md) | 4 | 修订 |
| L5 | [逻辑解码：spill 文件的增长方程](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-spill-deep-dive/index.md) | 6 | 修订 |
| L5 | [逻辑复制：监控视图与诊断 SQL](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-monitoring/index.md) | 15 | 修订 |
| L5 | [逻辑复制：性能与速率基准](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-throughput-benchmark/index.md) | 3 | 修订 |
| L5 | [并行 Apply：解码与回放的全景](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-parallel-worker/index.md) | 4 | 扫描 |
| L5 | [并行 Apply：运行机制](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-apply-parallel-worker/index.md) | 4 | 扫描 |
| L5 | [并行 Apply：参数调优](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-apply-parallel-tuning/index.md) | 6 | 修订 |
| L5 | [逻辑解码：流式发布的完整链路](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-stream-publisher/index.md) | 2 | 修订 |
| L5 | [并行 Apply：lock_stream 死锁防护](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-apply-parallel-lock-stream/index.md) | 0 | 扫描 |
| L5 | [并行 Apply：Leader 的指挥中枢](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-apply-leader-worker-code-analysis/index.md) | 0 | 扫描 |
| L5 | [PostgreSQL Logical Replication Benchmark Suite](../../docs/source-tracks/postgresql/L15-replication-apply/逻辑复制性能测试.md) | 5 | 修订 |
| L5 | [主备切换：逻辑订阅怎样跟上新主库](../../docs/source-tracks/logical-replication/L5-performance/pg18-failover/index.md) | 2 | 扫描 |
| L5 | [故障转移槽排障：WAL 位置相同为什么还不能切换](../../docs/source-tracks/logical-replication/L5-performance/pg18-slotsync/index.md) | 5 | 扫描 |
| L6 | [DDL 同步：协议里为什么没有 DDL](../../docs/source-tracks/postgresql/L14-replication-logical/DDL.md) | 4 | 扫描 |
| L6 | [逻辑解码：输出插件够不着 DDL](../../docs/source-tracks/postgresql/L14-replication-logical/逻辑解码支持DDL/index.md) | 1 | 扫描 |
| L6 | [DDL 同步：一条最小侵入的实现链路](../../docs/source-tracks/postgresql/L14-replication-logical/pg15逻辑复制支持DDL.md) | 0 | 扫描 |
| L6 | [逻辑复制支持DDL需求分析](../../docs/source-tracks/postgresql/L15-replication-apply/逻辑复制支持DDL需求分析.md) | 1 | 扫描 |
| L6 | [DDL 同步：列清单与列映射的边界](../../docs/source-tracks/postgresql/L14-replication-logical/指定列同步对逻辑复制支持DDL的影响.md) | 3 | 修订 |
| L6 | [逻辑复制DDL支持详细设计方案](../../docs/source-tracks/postgresql/L15-replication-apply/ai_coding/ddl_design_improve.md) | 2 | 修订，含提案接口 |
| L6 | [DDL 的 WAL 开销与兼容性评估](../../docs/source-tracks/postgresql/L15-replication-apply/ai_coding/ddl写入wal日志的影响.md) | 3 | 扫描 |
| L6 | [设计草稿 · DDL 消息的存储与生命周期](../../docs/source-tracks/postgresql/L15-replication-apply/ai_coding/ddl存储生命周期.md) | 0 | 扫描 |
| L6 | [逻辑复制支持DDLAI提示词](../../docs/source-tracks/postgresql/L15-replication-apply/ai_coding/逻辑复制支持DDLAI提示词.md) | 0 | 扫描 |
| L6 | [逻辑复制支持DDL概要设计](../../docs/source-tracks/postgresql/L15-replication-apply/ai_coding/逻辑复制支持DDL概要设计.md) | 0 | 扫描 |
| L6 | [支持ddl评审相关问题](../../docs/source-tracks/postgresql/L15-replication-apply/支持ddl评审相关问题.md) | 2 | 扫描 |
| L6 | [DDL 同步：架构与顺序保证](../../docs/source-tracks/postgresql/L14-replication-logical/ddl同步架构.md) | 1 | 扫描 |
| L6 | [DDL 同步：从系统表到逻辑消息](../../docs/source-tracks/postgresql/L14-replication-logical/逻辑复制支持ddl问题.md) | 2 | 修订 |
| L6 | [PostgreSQL 逻辑复制支持系统表同步详细设计文档](../../docs/source-tracks/postgresql/L15-replication-apply/ai_coding/新增逻辑复制同步系统表.md) | 0 | 扫描 |
| L6 | [逻辑复制支持同步系统表概要设计](../../docs/source-tracks/postgresql/L15-replication-apply/ai_coding/逻辑复制支持同步系统表概要设计.md) | 0 | 扫描 |
| L6 | [DDL 同步：Replay 框架设计](../../docs/source-tracks/postgresql/L14-replication-logical/逻辑解码DDL-Replay框架设计/index.md) | 3 | 修订 |
| L6 | [DDL 同步：架构与顺序保证（美化版）](../../docs/source-tracks/postgresql/L14-replication-logical/ddl同步架构-html.html) | 0 | 扫描 |
| L6 | [DDL 同步：apply worker 怎么跟上 DML](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-ddl-trigger-apply-worker/index.md) | 0 | 扫描 |
| L6 | [DDL 同步：与 DML 的时序难题](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-ddl-dml-ordering/index.md) | 0 | 扫描 |
| L6 | [表同步：DDL 在哪一步执行](../../docs/source-tracks/postgresql/L15-replication-apply/postgresql-tablesync-ddl-timing/index.md) | 0 | 扫描 |
| L7 | [PolarDB：DDL 自动传输原理](../../docs/source-tracks/postgresql/L14-replication-logical/ai逻辑解码.md) | 0 | 扫描 |
| L7 | [pglogical：回调接口与 DDL 通道](../../docs/source-tracks/postgresql/L14-replication-logical/pglogical详解/index.md) | 3 | 扫描 |
| L7 | [PolarDB：逻辑解码怎么接 DDL](../../docs/source-tracks/postgresql/L14-replication-logical/polardb逻辑解码源码解读/index.md) | 0 | 扫描 |
| L7 | [pglogical.so：加载机制拆解](../../docs/source-tracks/postgresql/L14-replication-logical/pglogical.so.md) | 1 | 扫描 |
| L7 | [pglogical：DDL 复制搭建教程](../../docs/source-tracks/postgresql/L14-replication-logical/pglogical支持DDL搭建教程.md) | 2 | 扫描 |
| L7 | [Babelfish DDL 同步已知限制与客户使用建议](../../docs/source-tracks/postgresql/L15-replication-apply/sqlserver/babelfish ddl已知限制.md) | 0 | 扫描 |
| L7 | [sqlserver模式逻辑复制支持ddl](../../docs/source-tracks/postgresql/L15-replication-apply/sqlserver/sqlserver模式逻辑复制支持ddl.md) | 1 | 扫描 |
| L7 | [SQLServer模式逻辑复制DDL支持 - 架构分析](../../docs/source-tracks/postgresql/L15-replication-apply/sqlserver/sqlserver逻辑复制ddl-html.html) | 0 | 扫描 |
| L7 | [内核执行 Babelfish 上下文需要考虑的问题](../../docs/source-tracks/postgresql/L15-replication-apply/sqlserver/内核执行babelfish上下文需要考虑的问题.md) | 0 | 扫描 |
| L7 | [支持逻辑复制同步 DDL 适配 SQL Server 方案](../../docs/source-tracks/postgresql/L15-replication-apply/sqlserver/支持逻辑复制同步ddl适配sqlserver方案.md) | 0 | 扫描 |
| L7 | [逻辑解码ddl replay支持sqlserver模式](../../docs/source-tracks/postgresql/L15-replication-apply/逻辑解码ddl replay支持sqlserver模式.md) | 4 | 修订 |
| L7 | [逻辑复制适配sqlserver模式分区表问题分析](../../docs/source-tracks/postgresql/L15-replication-apply/sqlserver/bbf创建分区表.md) | 0 | 扫描 |
| L7 | [TWPA 依赖冲突检测设计文档](../../docs/source-tracks/postgresql/L15-replication-apply/logical_parallel_apply/逻辑复制并行apply依赖冲突检测设计文档.md) | 0 | 扫描 |
| L7 | [逻辑复制并行 Apply 用户接口文档](../../docs/source-tracks/postgresql/L15-replication-apply/logical_parallel_apply/逻辑复制并行apply接口文档.md) | 6 | 修订，含提案接口 |
| L7 | [TWPA 概要设计文档](../../docs/source-tracks/postgresql/L15-replication-apply/logical_parallel_apply/逻辑复制并行apply概要设计文档.md) | 0 | 扫描 |
| L7 | [openGauss：并行解码三层架构](../../docs/source-tracks/postgresql/L14-replication-logical/opengauss-parallel-decoding-design/index.md) | 0 | 扫描 |
| L7 | [逻辑复制发布端现状](../../docs/source-tracks/postgresql/L15-replication-apply/pa_decode/逻辑复制发布端现状.md) | 0 | 扫描 |
| L7 | [PostgreSQL 18 逻辑复制并行解码概要设计说明书](../../docs/source-tracks/postgresql/L15-replication-apply/pa_decode/概要设计说明书-v2.md) | 0 | 扫描 |
| L7 | [Apply Worker：自治事务五处适配](../../docs/source-tracks/postgresql/L14-replication-logical/postgresql-apply-worker-autonomous-transaction/index.md) | 0 | 扫描 |
