---
description: "站在架构视角看 PostgreSQL:六个设计不变量(一连接一进程、页为组织单位、永不原地覆盖、先写日志、一切皆表、扩展内建),分层地图,一条 SQL 的旅程,这些设计的代价,以及整个源码系列的阅读地图。按 REL_18_7 锚定。"
tldr: "PG 的架构可以压缩成六个不变量:一连接一进程、页是唯一组织单位、永不原地覆盖、先写日志、一切皆表、扩展是内建能力。每一个不变量都同时解释一群现象并付出一种代价;本文给每个不变量找到源码锚点,并画出全系列 20 个阶段的阅读地图。"
difficulty: 2
---

# PostgreSQL 核心架构:六个不变量,一张地图

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。全系列的首篇架构级总览:六个设计不变量、分层地图、一条 SQL 的旅程、设计代价与系列阅读地图,结合 PostgreSQL 18.7(REL_18_7)源码锚定 | 2026-12-11 |

> 本文是「PostgreSQL 源码内核」的**合龙篇**:系列里每一篇都在拆一个点(一次提交、一把锁、一个 worker),这一篇把它们连成面。读完本文,你应当能回答「为什么 PG 会这样设计」而不只是「PG 是怎么做的」。配对源码:REL_18_7(`/work/ai/cwork/postgres-rel18_7`,commit `f5c41f6681c`)。

## 0. 为什么需要一篇架构文档

这个系列已有的几十篇文章,每一篇都在回答「这个机制怎么实现的」。但机制不是架构——**架构是少数几条被反复遵守的设计不变量,加上它们推导出的全部子系统**。比如「永不原地覆盖」这一条不变量,直接推导出 MVCC 元组、xmin/xmax、快照可见性、VACUUM、HOT 更新、TOAST 的未变列共享、逻辑复制的 'u' 标记……系列里的七篇文章,其实是同一条根上的七个枝。

没有这层视角,读源码是「背地图」;有了它,是「懂等高线」——看到任何一个没读过的模块,能先问「它在维护哪条不变量」,再进去读实现。

**一句话主旨**:PostgreSQL 的全部核心设计可以压缩成**六个不变量**(一连接一进程、页是唯一组织单位、永不原地覆盖、先写日志、一切皆表、扩展是内建能力),每一个不变量都能在源码里找到一两个钉死它的锚点,也都对应一种明确的代价;本系列 20 个阶段的文章,按这六个不变量与一张分层地图就能各归其位。

**读者起点**:写过 SQL、装过 PG 即可——这是系列里最不要求前置的文章。**读完你能拿到**:六个不变量各自的源码锚点、一张分层地图、一条 SQL 穿越全部层的旅程、一张整个系列的阅读地图。

---

## 1. 六个不变量

### 1.1 不变量一:一连接一进程

每条客户端连接对应一个独立的 **OS 进程**(不是线程)。postmaster `accept` 连接后 `fork` 出 backend(出生路径已在订阅端进程模型篇拆过,`src/backend/postmaster/postmaster.c:BackendStartup`),进程类型全家福里 backend 与各类后台进程同列(`src/include/miscadmin.h:BackendType`):

```c
// src/include/miscadmin.h:337-348
typedef enum BackendType
{
	B_INVALID = 0,

	/* Backends and other backend-like processes */
	B_BACKEND,
	B_DEAD_END_BACKEND,
	B_AUTOVAC_LAUNCHER,
	B_AUTOVAC_WORKER,
	B_BG_WORKER,
	B_WAL_SENDER,
	B_SLOTSYNC_WORKER,
```

这个选择决定了三件事:进程间靠共享内存+信号通信(LWLock/latch 体系)、单个 backend 崩溃不影响其他连接、以及**代价**——连接是贵的(fork + 初始化),海量短连接必须靠连接池(如 pgbouncer)收口。它还解释了为什么错误模型是「ERROR 断事务不断会话」:进程活着,才伺候得起下一个事务(`src/backend/tcop/postgres.c:PostgresMain` 的恢复点)。

### 1.2 不变量二:页是唯一的组织与传输单位

数据文件按 **8KB 页**(BLCKSZ)组织,元组不跨页,缓冲、WAL、全页镜像、恢复,一切以页为单位。页大小的哲学连注释都在讲(注意它直接提到了 TOAST——下一个不变量的铺垫,`src/include/pg_config.h.in`):

```c
// src/include/pg_config.h.in:25-31
   it bigger if you need bigger tuples (although TOAST should reduce the need
   to have large tuples, since fields can be spread across multiple tuples).
   BLCKSZ must be a power of 2. The maximum possible value of BLCKSZ is
   currently 2^15 (32768). This is determined by the 15-bit widths of the
   lp_off and lp_len fields in ItemIdData (see include/storage/itemid.h).
   Changing BLCKSZ requires an initdb. */
#undef BLCKSZ
```

「元组不能跨页」与「值可以 1GB」的矛盾,解法是 TOAST(影子表分片,机制见 TOAST 与内核模块篇);「缓冲管理以页为单位」的访问规则,三句讲清(`src/backend/storage/buffer/README`):

```c
// src/backend/storage/buffer/README:3-10
Notes About Shared Buffer Access Rules
======================================

There are two separate access control mechanisms for shared disk buffers:
reference counts (a/k/a pin counts) and buffer content locks.  (Actually,
there's a third level of access control: one must hold the appropriate kind
of lock on a relation before one can legally access any page belonging to
the relation.  Relation-level locks are not discussed here.)
```

pin(计数)+ 内容锁 + 表级锁,三级防护——缓冲层、锁层、表层的边界在这一段注释里画清了。

### 1.3 不变量三:永不原地覆盖(MVCC)

UPDATE 从不修改旧元组,而是写入**新版本**,旧版本靠 xmin/xmax 与快照对旧读者保持可见。这是整个系统最大的单条设计决策,更新路径的入口签名就说明了这一点(`src/backend/access/heap/heapam.c:heap_update`):

```c
// src/backend/access/heap/heapam.c:3325
heap_update(Relation relation, ItemPointer otid, HeapTuple newtup,
```

`otid`(旧元组位置)进、新元组出——旧的那份原地不动。这条不变量推导出的现象群:读不阻塞写(快照读旧版本)、`VACUUM` 必须存在(死元组要人收)、热链(HOT)是减少索引膨胀的优化、TOAST 未变列跨版本共享 chunk(指针 memcmp)、逻辑复制里未变大列发 'u' 标记(新旧指针相同即未变)。事务系统的三层结构,官方 README 开篇就画好了(`src/backend/access/transam/README`):

```c
// src/backend/access/transam/README:3-12
The Transaction System
======================

PostgreSQL's transaction system is a three-layer system.  The bottom layer
implements low-level transactions and subtransactions, on top of which rests
the mainloop's control code, which in turn implements user-visible
transactions and savepoints.

The middle layer of code is called by postgres.c before and after the
processing of each query, or after detecting an error:
```

低层(xact.c 的状态机与子事务栈)→ 中层(postgres.c 的命令包装)→ 用户层(BEGIN/COMMIT/SAVEPOINT),三层的名字与调用关系全部钉死。

### 1.4 不变量四:先写日志(WAL-first)

任何数据页落盘之前,产生它的日志必须先落盘。这条规则在源码里以一句注释的形式钉在 `XLogInsertRecord` 上(`src/backend/access/transam/xlog.c:XLogInsertRecord`):

```c
// src/backend/access/transam/xlog.c:741-745
 * This can be used as LSN for data pages affected by the logged action.
 * (LSN is the XLOG point up to which the XLOG must be flushed to disk
 * before the data page can be written out.  This implements the basic
 * WAL rule "write the log before the data".)
 */
```

「**write the log before the data**」——一条规则,三个子系统坐享其成:崩溃恢复(重放 WAL 即可,数据页何时刷盘都无所谓,检查点只是缩短恢复长度的手段)、物理复制(WAL 流给备库重放)、逻辑复制(同一个 WAL 被输出插件解码成逻辑变更)。**一份日志,养活持久性、容灾、复制三块业务**——这是 PG 架构里杠杆率最高的一条设计。

### 1.5 不变量五:一切皆表(系统目录即数据)

元数据(有哪些表、哪些列、哪些索引、哪些函数)不存私有格式,而存**普通表**里:`pg_class`、`pg_attribute`、`pg_proc`……于是 `SELECT * FROM pg_class` 可以查自己的元数据,权限系统可以用 GRANT 管目录访问,`pg_dump` 可以用 SQL 读全库结构。每张用户表在 `pg_class` 有一行,TOAST 伴生表也只是一行加一个指针(`src/include/catalog/pg_class.h:CATALOG`):

```c
// src/include/catalog/pg_class.h:75-75
	Oid			reltoastrelid BKI_DEFAULT(0) BKI_LOOKUP_OPT(pg_class);
```

代价是**目录访问极热**——每个查询都要摸目录,于是有了两套缓存:relcache(关系描述符)与 syscache(目录行的内存哈希),`src/backend/utils/cache/relcache.c:RelationCacheInitialize` 的头注释列出了这套缓存的全套生命周期函数。目录也是全库共享的,一个 backend 改了结构,其他 backend 要收到失效消息(inval)才能不读旧缓存——catalog 锁竞争是 PG 规模化的经典话题。

### 1.6 不变量六:扩展是内建能力

类型、操作符、索引方法、外部数据源、编程语言、查询处理的每个阶段,都有官方扩展点。一个具象的锚:`ProcessUtility_hook`(`src/include/tcop/utility.h:ProcessUtility_hook`):

```c
// src/include/tcop/utility.h:78
extern PGDLLIMPORT ProcessUtility_hook_type ProcessUtility_hook;
```

一个全局函数指针,谁装了扩展谁接管 DDL 的执行——这就是 pg_stat_statements、citus、各种审计插件的工作方式。加上 CREATE EXTENSION 机制、FDW、自定义类型与 PL 语言,PG 的「数据库+生态」形态由这条不变量定义:内核只提供标准件与插槽,功能长在插槽里。

---

## 2. 分层地图

六个不变量落在源码树上,是一张分层地图。**每层一行,记住目录名与职责**:

| 层 | `src/backend/` 下的家 | 职责 | 关键词 |
| --- | --- | --- | --- |
| 进程层 | `postmaster/`、`tcop/` | 进程管理与主循环:postmaster 生死、`PostgresMain`、流量警察 | fork、信号、错误恢复 |
| 查询流水线 | `parser/`→`analyzer/`→`rewriter/`→`optimizer/`→`executor/` | SQL 文本 → 计划 → 执行 | 五级流水,每级一棵子树 |
| 存储层 | `access/heap`、`access/nbtree`、`access/transam` | 堆表、索引、事务(WAL/clog/subtrans) | 元组、页、LSN |
| 缓冲层 | `storage/buffer/` | shared buffers、pin、淘汰 | 8KB 页 |
| 锁层 | `storage/lmgr/` | 三级锁栈(自旋/LWLock/重量级) | 冲突矩阵、死锁检测 |
| 内存层 | `utils/memutils`、各进程私有 | 共享内存 vs 内存上下文 | work_mem、上下文树 |
| 目录层 | `catalog/`、`utils/cache/` | 元数据表与两级缓存 | relcache、syscache、inval |
| 复制层 | `replication/` | 物理(WAL 流)与逻辑(解码)双栈 | walsender、槽位、apply worker |
| 扩展层 | `fmgr/`、contrib、hooks | 插槽与装载 | hook、FDW、CREATE EXTENSION |

这张地图同时是**系列阅读地图**:L01-L02(进程层)、L03(缓冲与存储)、L04(堆表元组)、L05(MVCC 与事务/锁)、L06-L07(索引)、L08(目录)、L09(WAL)、L10-L12(流水线与 DDL)、L13-L15(复制三栈)、L16(工具)、L17-L18(扩展)、L19(性能)、L20(生态对照)。

---

## 3. 一条 SQL 的旅程:穿越所有层

把地图走一遍。一条最普通的写:

```sql
INSERT INTO account (name, balance) VALUES ('zhao', 100);
```

1. **进程层**:连接所在 backend 的 `PostgresMain` 读到协议包,交给流量警察;
2. **流水线**:`parser` 出语法树 → `analyzer` 解析成可计划的查询树(名字解析靠**目录层**的 syscache)→ `rewriter` 应用规则与视图 → `optimizer` 出计划(算成本、选索引)→ `executor` 执行;
3. **目录层**:解析 `account` 时第一次触碰要打开 relcache,拿不到就去读 `pg_class`/`pg_attribute` 填缓存,并登记失效依赖;
4. **执行器→存储层**:`heap_insert` 构造元组——放得下就进页,放不下触发 **TOAST** 外置;锁层三级同穿(表级 `ROW EXCLUSIVE` 走 fastpath、页内容 LWLock、缓冲头自旋锁);
5. **事务层**:`AssignTransactionId` 把 XID 发布进 procarray(其他 backend 的快照从此看得见「有个事务在跑」);
6. **不变量四**:`heap_insert` 之前,变更已经 `XLogInsert` 写进 WAL 缓冲,commit 时按 LSN 刷盘——「先写日志」在此刻兑现;
7. **收尾**:commit 落 CLOG,元组对外可见;若开了复制,WAL 同时流向 walsender(物理)或被逻辑解码(逻辑)。

一条两字段 INSERT,穿过了九层与六个不变量中的五个——**架构地图的用处就在这里:任何一层的问题,都能定位到它在整条链路上的位置**。

---

## 4. 代价:每个不变量的账单

架构文档如果不写代价,就是宣传文案。六条不变量,六张账单:

| 不变量 | 付出的代价 |
| --- | --- |
| 一连接一进程 | 连接贵;高并发短连接必须连接池;进程数受内存与调度约束 |
| 页为组织单位 | 元组不跨页 → TOAST 体系(读放大、间接寻址);页大小改动 = initdb |
| 永不原地覆盖 | 死元组持续产生 → VACUUM 是**税**,autovacuum 调不好就表膨胀;表更新拖动索引 |
| 先写日志 | 每笔写多一次日志落盘;WAL 全局单一顺序 → 高并发写的串行化点;日志量大 → 归档/复制带宽 |
| 一切皆表 | 目录访问极热 → 两级缓存 + 失效广播;海量对象(分表上万)目录竞争可见 |
| 扩展内建 | hook 版本间可能变;扩展质量参差;升级要连扩展一起迁 |

这张表反过来读也成立:**当你评估一个 PG 的设计方案(分表、连接模型、更新模式、DDL 频率),其实是在评估它把哪张账单刷爆**。热更新大表刷的是 VACUUM 账,海量小表刷的是目录账,微服务直连刷的是连接账——架构评审的问题清单,从这张表里长出来。

---

## 5. 实践清单:用架构视角读源码

1. 进任何模块前,先找它的 `README`——PG 的设计文档大量沉淀在源码树的 README 里(transam/README、buffer/README、heap/README.tuplock、lmgr/README……),**比任何二手资料都权威**;
2. 遇到「为什么这样设计」,先猜它维护的是六个不变量里的哪一条、付出的哪张账单,再去源码验证——猜错也没关系,验证的过程就是读懂的过程;
3. 判断一个行为「是不是 bug」前,先查不变量:看似诡异的行为(VACUUM 不缩表、序列不回滚、TOAST 值不进复制流)几乎都是不变量的直接后果,不是疏忽;
4. 读任何子系统,抓三个锚:入口函数、状态机的枚举、全局单指针/单例(§3 系列文章用的都是这三样);
5. 性能问题先对号入座分层地图:慢在解析/计划/执行/锁/缓冲/目录/复制的哪一层,再看那层的专文。

---

## 6. 核心机制总结

| 问题 | 答案 | 源码落点 |
| --- | --- | --- |
| 进程模型 | 一连接一进程;postmaster 只管生死 | `src/include/miscadmin.h:BackendType`、`src/backend/postmaster/postmaster.c:BackendStartup` |
| 页与元组 | 8KB 页,元组不跨页,大值外置 TOAST | `src/include/pg_config.h.in`、`src/include/catalog/pg_class.h:CATALOG` |
| 更新语义 | 永不原地覆盖,新版本 + xmin/xmax | `src/backend/access/heap/heapam.c:heap_update` |
| 持久性规则 | write the log before the data | `src/backend/access/transam/xlog.c:XLogInsertRecord` |
| 元数据形态 | 一切皆表 + relcache/syscache 两级缓存 | `src/backend/utils/cache/relcache.c:RelationCacheInitialize` |
| 扩展机制 | 全局 hook 指针 + CREATE EXTENSION | `src/include/tcop/utility.h:ProcessUtility_hook` |
| 事务分层 | 低层状态机 → postgres.c 包装 → 用户语句 | `src/backend/access/transam/README` |
| 缓冲访问规则 | pin + 内容锁 + 表级锁三级 | `src/backend/storage/buffer/README` |

---

## 7. 结尾:系列阅读地图

本文是地图,系列各篇是地形。按六个不变量归位(括号内是阶段):

- **进程与身份**(不变量一):L01 进程启动、L02 后台进程家族;跨进订阅端,进程模型与 worker 家族在 L14(订阅端进程模型、Worker 模型)
- **页与存储**(不变量二):L03 缓冲与共享内存、L04 堆表与 TOAST(读一行、TOAST 与内核模块、TOAST 与 WAL/逻辑复制)
- **MVCC**(不变量三):L05 全阶段(事务生命周期、MVCC、行锁两篇)、L04 的 HOT 相关;税单在 L19 性能篇
- **WAL**(不变量四):L09 WAL 记录与恢复;它的两个消费端在 L13(物理复制)与 L14(逻辑解码三栈)
- **锁**(不变量一的伴生):L05.2 锁机制(三级锁、行锁)、L04.2 行为差异
- **目录**(不变量五):L08 系统目录(syscache、catalog 存储)
- **扩展**(不变量六):L17-L18(扩展机制、FDW)
- **流水线**:L10 执行器、L11 优化器、L12 内置命令与 DDL
- **横向对照**:L20(DDL 三库差异、异构同步、选型)

建议的走法:本文 → L01/L02(把进程与启动走实)→ L05(最大的一根支柱:MVCC 与事务)→ 按兴趣选 L09 或 L14(WAL 的两个消费端)→ 其余按需。每个阶段目录页里都列了分块与篇目。

带走三样:六个不变量各自的源码锚点(§1,以后见任何机制先问它维护哪条不变量)、一张分层地图与一条 SQL 的旅程(§2-§3,定位任何问题在哪一层)、六张代价账单(§4,架构评审的问题清单从这里长出来)。

架构不是背出来的,是用不变量解释现象、再用源码验证解释的能力练出来的——这个系列给你的就是这两样:点的深度,和这张面的地图。
