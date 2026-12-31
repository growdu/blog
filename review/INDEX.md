# 审校进度索引

审校范围：`docs/` 全树（1004 篇）里**面向读者的技术文章**（720 篇）。
非内容（站点目录页、代码仓库说明、内部工作文档、外链指北、只有标题的未成稿）、
速查/清单/操作类、非技术内容与**转载稿**共 284 篇已排除——分类与逐篇清单见
[`scope/2026-11-14-scope-classification.md`](scope/2026-11-14-scope-classification.md)。

> 转载稿（正文顶部有 `> 来源:`，署名他人）不按原创稿审改——改写等于改别人的东西。
> 怎么处理（保留标注 / 删除 / 重写）是站长的决定。

规范见 [`README.md`](README.md)，落地机制见
[`specs/2026-11-13-content-review-design.md`](specs/2026-11-13-content-review-design.md)，
实现计划见 [`plans/2026-11-13-content-review.md`](plans/2026-11-13-content-review.md)。

## 怎么读这张表

| 列 | 含义 |
| --- | --- |
| 记录 | 审校记录；点进去是逐条建议 |
| 合集 | 原文所在的那个合集（`docs/source-tracks/` 下的一级目录） |
| 状态 | 待审 → 审校中 → 建议中 → 已确认 → 已合入 |
| 信号 | 检查器给出的 warn 级信号条数（warn 规则共 10 条，所以是 0~10；全树实测最高 4 条） |
| 待确认 | 「事实待核」里还没销掉的条目数——状态为「已合入」时必须是 0 |
| 不阻塞 | 标了「不适用」的条目数：事实本身还没核实，但本次改动没碰它，不卡合并 |
| 批次 | 试点 / 1 / 2 … |

**信号为 0 不等于文章没问题**——检查器只出机械信号，技术深度、定位、语气这类
判断是人工做的，机械信号干净的文章照样可能需要改。

## 进度

已审 33 篇（首批试点：数据库内核四支柱 5 篇），批次 1 按信号密度新增 5 篇，
批次 2 按信号密度清完 cluster 支柱的 2 信号队列（8 篇，已核空），
批次 3 开新赛道（nginx 源码内核）：`03 epoll 与事件循环`、`01 编译与代码地图`、
`02 master 与 worker 进程模型`、`04 连接管理`、`05 内存池与 slab 分配器`、
`06 buffer 与 chain`、`07 指令解析`、`08 server 与 location 的查找`、
`09 请求解析`、`10 HTTP/2 与 HTTP/3`、`11 upstream 与轮询`、`12 连接池与调度算法`、
`13 静态文件与 sendfile`、`14 文件缓存`、`15 stream 代理`、
`16 DNS、日志与编译期选项` 十六篇**已全部改完**
——按「读者友好度」一节做的**整篇改稿**（机器信号分别 3 warn + 1 info、
1 warn + 1 info、3 warn + 1 info、1 warn + 2 info、3 warn + 1 info、
2 warn + 2 info、1 warn + 1 info、1 warn + 2 info、1 warn + 1 info、
1 warn + 1 info、2 warn + 1 info、3 warn + 1 info、2 warn + 1 info、
2 warn + 1 info、3 warn + 1 info、1 warn + 1 info → 0）。
`SEQ` 规则的后继判定修好之后，nginx 赛道又查出 **9 篇**真问题——
文章确实说了「下一篇讲 X」却没给链接（05、07、09、10、11、12、13、14、15），
批次 3 按篇号顺序继续往后推。
同标题的两对文章已各自合并为一篇：`corosync-down网卡仍处于多数派`（并掉 `-1` 版）
与 `两地三中心`（并掉 `tptc_improve`）——站点上不再保留重复的第二篇。
范围扩到全树后按信号密度排序继续——排序依据见范围分类文档的「逐合集分布」。

图示可读性规则（`FIG-01` 图太长该拆 / `FIG-02`「下图」离图太远）加入后，
全树 684 篇里 90 篇命中 `FIG-01`、5 篇命中 `FIG-02`。已审文章中
`一文读懂openguass dcf网络模块`（6 张超长链式流程图）与 `06-heap-and-mvcc`
（HeapTuple 结构图 + UPDATE 流程图）的信号数因此各 +1。
**已合入的文章不保证信号为 0**——规则是后加的，之前的稿子没按新规则重审。

2026-12-30 正文行号清理之后，nginx 十六篇里有十四篇信号各 +1（`AIF-03`）：
正文引用从 `path:行号` 改成了 `path:符号`，符号比行号长，把原本 190 多字的
段落顶过了 200 字线（实测 201~263 字）。这是字数口径的变化，不是内容变差——
按篇重审时顺手拆段就能销掉（`03 epoll 与事件循环` 清理冗余引用后已回到 0）。
范围分类表的「逐合集分布」已按检查器实跑重算（nginx 4→18；
linux-kernel 12→16 是此前就有的旧账，一并对齐）。

> `FIG-01` 的判定原先会抖：算「一条流程多长」时由 `set` 的迭代顺序决定
> DFS 从哪个框出发，而字符串哈希每进程随机 —— 同一棵树连跑四次，
> warn 在 509 / 510 之间来回跳（`tools/review-check.py` 的 `_longest_path`）。
> 2026-11-17 改成「先做一次确定性 DFS 找回边、切成 DAG 再算最长路径」，
> 现在连跑四次结果逐条相同，全树 warn 稳定在 **521 条**（落在 432 篇上；
> 2026-11-17 记的 503 条 / 415 篇是那时的树，后来加过赛道和文章）。
>
> 2026-11-26 目录重排前后各测一次：搬家前 533 条、搬家后 503 条 ——
> 差的 30 条正好是那 15 个消失的目录页（75 → 60）带的，
> **文章本身的 warn 一条没多没少**。

站内链接另有一把尺子：`tools/check-internal-links.py`（2026-11-17 新增）。
母稿侧查相对链接能不能解析到目标，产物侧查 `public/` 里的站内 href 有没有落到
不存在的页面上。首跑抓出 **11 条产物侧死链**（线上的死链，多在
`db/opengauss-*` 两篇文章里，指向 `db/postgresql/` 下少了一级的路径），
母稿侧 **62 条**相对链接解析不到（多在 `database/_index.md` —— 分类页本身
不发，读者看不见，但迁移时会咬人）。这两组数字是**迁移前**的基线，
搬家后必须回到 0（死链）/ 不增加（母稿侧）。

**PostgreSQL 试点搬完后的实测（2026-11-17）**：产物侧 **11 → 0**
（132457 条站内 href 全通）；母稿侧 **62 → 5**，剩下的 5 条逐条核对过，
都是迁移前就在的误报（`{image_url}` 模板占位符、`life/shehui/_index.md` × 2、
两个代码块里的 `DatumGetPointer(...)` / `order_date`），在 master 上逐字相同。

**Linux 块搬完后的实测（2026-11-17）**：`docs/linux/` 38 篇 + `docs/network/` 9 篇
（47 篇）收进 `docs/source-tracks/linux/`，分成 5 个系列：日常操作与工具 12、
存储与文件系统 1、内核机制与驱动 14、内存与动态链接 9、网络协议与抓包 11。
母稿侧死链 5 → 5（没动，逐条核对过）；**产物侧死链 0**（144689 条站内 href 全通）；
日期漂移 0（`capture-dates.py --check` 逐篇比 572 篇）；
47 篇正文逐字节相同（合并 master 后重比：全树 1721 个文件，
只有 63 个改了路径，内容逐字节相同，另 6 个是新建的目录页）；
学习路径分类 572 篇逐篇比对，0 处变化；
`publish/outbox/` 46 份快照按新路径改名，全部 567 份快照逐个核过，
文件名与 `content_id` **0 处不一致**；
mermaid 渲染失败 **109 张，与搬家前持平**（源码侧能说死：master 的树与合并后的树，
1309 张唯一 mermaid 源码的集合完全相同，0 张新增、0 张消失）。

**分布式块搬完后的实测（2026-11-17）**：`docs/cluster/` 61 篇 + `docs/openguass/` 4 篇
（65 篇 + 26 个资源）收进 `docs/distributed/`，分成 6 个系列：分布式基础 7、
一致性协议 28、高可用与容灾 9、分布式存储 5、选型与对比 4、实战与故障现场 11
（合并了一对**逐字节相同**的 raft 副本，实际落地 64 篇）。
母稿侧死链 5 → 5（没动）；**产物侧死链 0**（152963 条站内 href 全通）；
日期漂移 0（`capture-dates.py --check` 逐篇比 574 篇）；
65 篇正文逐字节相同（62 篇一字不差，3 篇只差跟着新位置重算的相对链接），
26 个资源一字不差；
学习路径分类 581 篇逐篇比对「赛道 + 阶段」，**0 处变化**
（少的那篇是合并掉的重复副本，`distributed` 赛道 65 → 64）；
`publish/outbox/` 60 份快照按新路径改名，全部 566 份快照逐个核过，
文件名与 `content_id` **0 处不一致**；
mermaid 渲染失败 **109 张，与搬家前持平**（产物侧唯一源码 1308 张；源码侧：唯一 mermaid 源码的集合完全相同）。
顺带修掉四处：重复副本合并后两个旧 URL 都在（重定向表的键现在可以带一段日期）、
带空格的文件名在模板里的链接原来改不掉（「只编码空格」那一种写法补上了）、
落地页的白名单改成逐篇列出（`DISTRIBUTED_DB_KERNEL`）、
落地页里那条指向被合并副本的链接也改成了幸存那篇的真实地址（产物侧查出的 1 条死链）。

**部署链路顺带修掉一处断点（2026-11-17）**：连续两个 push 的 Deploy Hexo
都断在 "Upload build artifact" —— 旧分类「PostgreSQL 源码修炼之路:内核深度拆解专题」
的跳转页目录名带冒号，GitHub 的 upload-artifact 拒绝 `:*?"<>|`，
一个带冒号的目录就让整个产物传不上去。那个分类线上从来没出现过，
所以那一页不再生成（`tools/sync-hexo.py` 对文章重定向和分类重定向都加了这道检查），
`tests/test_sync_hexo_redirects.py` 守着。

**全树重排后的实测（2026-11-27）**：`docs/` 从 34 个顶层目录合成
`source-tracks/` 一个，11 条赛道 × 48 个阶段，规则表里 **0 条正则**
（搬家前 10 条赛道 / 42 个阶段 / 90 条 `path_prefix` + 26 条 `path_exact`
+ 29 条正则 → 现在 60 条 `path_prefix` + 6 条 `path_exact`）。
重定向表 320 → **591 条**，590 条旧地址的目标逐条核对命中 0 处偏差；
`capture-dates.py --check` 逐篇比 **591 篇，漂移 0 篇**；
分类链 **591 篇全部 3 级**（内容库 → 赛道 → 阶段）；
学习路径 597 / 597 覆盖，兜底阶段 0 篇；
产物侧 **21594 条站内 href，断链 0 条**；
母稿侧 3 条断链全是搬家前就在的误报（`{image_url}` 模板占位符、
`DatumGetPointer(...)` / `order_date` 这两处代码块文本）；
mermaid 渲染失败 **109 张，与 2026-11-17 的基线持平**
（产物侧 1336 张唯一源码，1227 张渲染成功）。
另有 13 条新守卫测试（`tests/test_learning_path_tree.py`）守着这次的结构。

> **顺带修掉一个会报「假全清」的工具 bug**：`tools/check-mermaid.py`
> 的等待逻辑写的是 `if chrome.eval("typeof window.mermaid"):` ——
> `eval` 回的是**字符串**，`"undefined"` 在 Python 里也是真值，
> 于是「mermaid 压根没加载」被当成了「加载好了」。
> 触发条件是产物里缺 `mermaid.min.js`（漏跑 `tools/copy-vendor.py`），
> 后果是工具拿着一份没有 mermaid 的页面继续跑，最后报
> **「渲染成功 0　渲染失败 0」** —— 和「一张都没测」长得一模一样。
> 现在就绪判断改成问布尔、且必须问到 `render` 这个函数本身，
> 渲染循环也加了「跑不完就不算数」的硬校验（`ok + bad < 总数` 直接报错退出）。
> 回归测试在 `tests/test_mermaid_diagrams.py`：把等待逻辑改回旧写法，
> 测试必须红。

| 记录 | 合集 | 状态 | 信号 | 待确认 | 不阻塞 | 批次 |
| --- | --- | --- | --- | --- | --- | --- |
| [postgresql-mvcc](source-tracks/postgresql/L05-access-transam/postgresql-mvcc.md) | postgresql | 已合入 | 0 | 0 | 1 | 试点 |
| [postgresql-logical-replication-worker-model](source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-worker-model.md) | postgresql | 已合入 | 0 | 0 | 1 | 试点 |
| [06-heap-and-mvcc](source-tracks/postgresql/L04-access-heap/learning-path/06-heap-and-mvcc.md) | postgresql | 已合入 | 1 | 0 | 2 | 试点 |
| [checkpoint机制浅析](source-tracks/postgresql/L02-postmaster/checkpoint机制浅析.md) | postgresql | 已合入 | 0 | 0 | 0 | 试点 |
| [分布式一致性协议](source-tracks/distributed/L1-foundations/分布式一致性协议.md) | distributed | 已合入 | 0 | 0 | 2 | 试点 |
| [file](source-tracks/engineering/L1-basics/file.md) | engineering | 已合入 | 0 | 0 | 3 | 1 |
| [corosync-down网卡仍处于多数派](source-tracks/distributed/L4-field-notes/corosync-down网卡仍处于多数派.md) | distributed | 已合入 | 0 | 0 | 6 | 1 |
| [tptc](source-tracks/distributed/L3-ha-and-dr/tptc.md) | distributed | 已合入 | 0 | 0 | 8 | 1 |
| [从原理到实践，彻底告别 IPv6 上网不稳定的问题](source-tracks/linux/L4-networking/从原理到实践，彻底告别 IPv6 上网不稳定的问题.md) | linux | 已合入 | 0 | 0 | 6 | 1 |
| [Postgresql存储、索引及系统优化、主备切换](source-tracks/postgresql/L13-replication-physical/Postgresql存储、索引及系统优化、主备切换.md) | postgresql | 已合入 | 1 | 0 | 2 | 1 |
| [raft重要概念](source-tracks/distributed/L2-consensus/raft重要概念.md) | distributed | 建议中 | 2 | 4 | 0 | 2 |
| [sanlock实现共享corosync共享存储仲裁](source-tracks/distributed/L4-field-notes/sanlock实现共享corosync共享存储仲裁.md) | distributed | 建议中 | 3 | 6 | 0 | 2 |
| [中移动数据库停库问题分析](source-tracks/distributed/L3-ha-and-dr/中移动数据库停库问题分析.md) | distributed | 建议中 | 2 | 8 | 0 | 2 |
| [ha元信息常见存储方式](source-tracks/distributed/L3-ha-and-dr/ha元信息常见存储方式.md) | distributed | 建议中 | 2 | 5 | 0 | 2 |
| [corosync-qdevice使用](source-tracks/distributed/L4-field-notes/corosync-qdevice使用.md) | distributed | 建议中 | 2 | 5 | 0 | 2 |
| [corosync qnet挂死场景分析解决](source-tracks/distributed/L4-field-notes/corosync qnet挂死场景分析解决.md) | distributed | 建议中 | 2 | 7 | 0 | 2 |
| [从两地三中心到OceanBase的多地多中心 - 墨天轮](source-tracks/distributed/L3-ha-and-dr/从两地三中心到OceanBase的多地多中心 - 墨天轮.md) | distributed | 建议中 | 2 | 8 | 0 | 2 |
| [一文读懂openguass dcf网络模块](source-tracks/distributed/L2-consensus/一文读懂openguass dcf网络模块.md) | distributed | 建议中 | 3 | 7 | 0 | 2 |
| [03-epoll与事件循环](source-tracks/nginx/L2-event-model/learning-path/03-epoll与事件循环.md) | nginx | 已合入 | 0 | 0 | 2 | 3 |
| [01-编译与代码地图](source-tracks/nginx/L1-getting-started/learning-path/01-编译与代码地图.md) | nginx | 已合入 | 0 | 0 | 2 | 3 |
| [02-master与worker进程模型](source-tracks/nginx/L1-getting-started/learning-path/02-master与worker进程模型.md) | nginx | 已合入 | 1 | 0 | 2 | 3 |
| [04-连接管理](source-tracks/nginx/L2-event-model/learning-path/04-连接管理.md) | nginx | 已合入 | 1 | 0 | 2 | 3 |
| [05-内存池与slab分配器](source-tracks/nginx/L3-memory-and-buffers/learning-path/05-内存池与slab分配器.md) | nginx | 已合入 | 1 | 0 | 2 | 3 |
| [06-buffer与chain](source-tracks/nginx/L3-memory-and-buffers/learning-path/06-buffer与chain.md) | nginx | 已合入 | 1 | 0 | 2 | 3 |
| [07-指令解析](source-tracks/nginx/L4-configuration/learning-path/07-指令解析.md) | nginx | 已合入 | 1 | 0 | 2 | 3 |
| [08-server与location的查找](source-tracks/nginx/L4-configuration/learning-path/08-server与location的查找.md) | nginx | 已合入 | 1 | 0 | 2 | 3 |
| [09-请求解析](source-tracks/nginx/L5-http-protocol/learning-path/09-请求解析.md) | nginx | 已合入 | 1 | 0 | 2 | 3 |
| [10-HTTP2与HTTP3](source-tracks/nginx/L5-http-protocol/learning-path/10-HTTP2与HTTP3.md) | nginx | 已合入 | 1 | 0 | 2 | 3 |
| [11-upstream与轮询](source-tracks/nginx/L6-proxy-and-balancing/learning-path/11-upstream与轮询.md) | nginx | 已合入 | 1 | 0 | 2 | 3 |
| [12-连接池与调度算法](source-tracks/nginx/L6-proxy-and-balancing/learning-path/12-连接池与调度算法.md) | nginx | 已合入 | 1 | 0 | 2 | 3 |
| [13-静态文件与sendfile](source-tracks/nginx/L7-static-files-and-cache/learning-path/13-静态文件与sendfile.md) | nginx | 已合入 | 1 | 0 | 2 | 3 |
| [14-文件缓存](source-tracks/nginx/L7-static-files-and-cache/learning-path/14-文件缓存.md) | nginx | 已合入 | 1 | 0 | 2 | 3 |
| [15-stream代理](source-tracks/nginx/L8-stream-and-extensions/learning-path/15-stream代理.md) | nginx | 已合入 | 1 | 0 | 2 | 3 |
| [16-DNS日志与编译期选项](source-tracks/nginx/L8-stream-and-extensions/learning-path/16-DNS日志与编译期选项.md) | nginx | 已合入 | 1 | 0 | 2 | 3 |
| [审校：年度信：2026，一封来自 ChatGPT 的信](source-tracks/reflections/L1-annual-letters/2026-chatgpt.md) | reflections | 已合入 | 0 | 0 | 0 | 6 |
| [审校：年度信：2026，一封来自 GLM 的信](source-tracks/reflections/L1-annual-letters/2026-glm.md) | reflections | 已合入 | 0 | 0 | 2 | 6 |
