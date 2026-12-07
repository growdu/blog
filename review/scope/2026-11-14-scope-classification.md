# 全树范围分类：哪些不是面向读者的技术文章

- 日期：2026-11-14（2026-11-26 按新目录树更新；2026-11-27 加了成长路线那篇；2026-12-01 大模型开发赛道扩到 7 阶段 14 篇；同日扩到 8 阶段 20 篇；同日 Ceph 赛道补上 L3/L4 两站，四篇成稿；2026-12-02 加了显卡功能验证那篇；同日大模型开发赛道 L1 加了本地部署专题四篇；同日新增 dpdk（DPDK 源码内核）赛道，L1 两章策展文；同日 L2 阶段 2 章策展文；同日补上 L3–L6 六章；同日新增 L7「把 DPDK 跑起来」阶段，3 章策展文；
2026-12-03 大模型开发赛道 L5 加一篇《MCP 的扩展体系》（规范本体与官方扩展的分层），
全树 718 → 719 篇，桶 5 技术文章 489 → 490 篇，warn 与 DEP-00 两列不变；
同日大模型开发赛道 L1 加一篇《工具地图》（工具全景 + 读源码路径），
全树 719 → 720 篇，桶 5 技术文章 490 → 491 篇，warn 与 DEP-00 两列仍不变；
同日重刷「逐赛道分布」表的 warn / DEP-00 两列——这两列自 FIG-01/FIG-02 图示规则加入后就没再全量重算过，
数值停在旧树上，按它排的审校队列已经不准了）
- 2026-12-03 新增 pgvector（pgvector 源码内核）赛道：L1 类型与距离两章、L2 索引骨架与类型适配两章、L3 HNSW 分层图两章、
L4 IVFFlat 倒排两章、L5 SQL 表面与运维两章；全树 727 → 736 篇，桶 1 非内容 128 → 131 篇（多的是五个阶段目录页），桶 5 技术文章 495 → 501 篇，warn 与 DEP-00 两列不变
- 2026-12-03 PostgreSQL 复线（阶段 1）：`postgresql` 赛道从历史搬回当前赛道，
段根目录页 + 8 个段目录页按 pgvector 体例重写（主线章节表 / 延伸阅读 / 其它材料三分区）；
**全树 736 篇不变**，桶 1 非内容 131 篇不变（9 个目录页是重写不是新增），桶 5 技术文章 501 篇不变；
warn 440 → 439 篇（段根目录页那幅 44 行 mermaid mindmap 触发的 FIG-01 消失），
DEP-00 219 篇不变
- 2026-12-04 pgvector 赛道补 L6「为什么 PostgreSQL 不够」阶段，两章（PostgreSQL 索引框架的能力边界 / 自己写一个 AM 的代价）；
全树 736 → 739 篇，桶 1 非内容 131 → 132 篇（多的是阶段目录页），桶 5 技术文章 501 → 503 篇，warn 与 DEP-00 两列不变
- 2026-12-04 pgvector 赛道补 L7「落地与调优」阶段，两章（链路落地 / 召回率与延迟的度量与调参）；
全树 739 → 742 篇，桶 1 非内容 132 → 133 篇（多的是阶段目录页），桶 5 技术文章 503 → 505 篇，warn 与 DEP-00 两列不变
- 2026-12-04 **合并两侧**：PostgreSQL 赛道重排成 20 个阶段（见上）与新增 nginx / Redis
  两条赛道合到一起，全树 736 → 787 篇；五个桶的篇数与「逐赛道分布」表的 warn / DEP-00
  两列都按合并后的实况重算
- 依据：`tools/review-check.py` 对 `docs/` 全树（742 篇）跑出的信号，加逐篇读原文的判断
- 2026-12-04 **PostgreSQL 赛道重排成 20 个阶段的多叉树**（`data/learning-path.json` 的规则表 + 目录整体搬迁）：
  按 PG 真实 `src/backend/` 一级模块划阶段，8 → 20 个；13 个阶段再拆出 33 个子阶段；
  叶子分成**主线 / 专题 / 素材**三种角色（14 / 149 / 27）；
  清理 17 篇（13 空壳 + 2 跑题 + 2 重复），41 篇非上游内容降级素材层不删；
  204 篇文章 + 44 个附件整体搬到新目录，旧 URL 全部补重定向
- 2026-12-04 新增两条源码内核赛道：**redis**（Redis 源码内核，8 阶段 16 篇）与
**nginx**（nginx 源码内核，8 阶段 16 篇）。两条线各带 9 个目录页（1 个赛道根页 + 8 个阶段页），
全树 736 → 786 篇，桶 1 非内容 131 → 149 篇（多的是这 18 个目录页），
桶 5 技术文章 501 → 533 篇（新增的 32 篇源码文章）；
同时**重刷「逐赛道分布」表** —— warn 列原先停在 PostgreSQL 复线之前的数上
（复线那次在正文记了「440 → 439」，表格里的列却没跟着改），
这一版把 warn / DEP-00 两列按 `tools/review-check.py` 全量重算
- 2026-12-04 **赛道次序重排**（`data/learning-path.json` 的 `tracks` 数组）：
  postgresql → pgvector → llm-dev → linux-kernel → ceph → dpdk → redis → nginx → ai-tools → platform-meta。
  **只动次序** —— 每条赛道的 `id` / `track_match` / `stages` / `match` 一个字没改，
  归属与 permalink 全部不变（归属对照守卫 `tests/test_learning_path.py` 逐篇核过）。
  **全树 786 篇不变，五个桶的篇数一个都不变** —— 顺序不改变任何一篇的形态。
  落位原则（新增赛道默认排在 `nginx` 之后；`ai-tools` 与 `platform-meta` 永远压在最后）
  写进了 `agent.md` §4 硬规矩第 13 条
- 2026-12-05 大模型开发赛道 L1 加一篇《nvcc 是什么》（CUDA 编译器驱动的编译流水线拆解），
全树 787 → 788 篇，桶 5 技术文章 529 → 530 篇，llm-dev 的 warn 16 → 17 条，DEP-00 不变；
- 2026-12-05 大模型开发赛道 L2 加一篇《vLLM、PyTorch 与 Ollama：本地推理的三层栈》，
全树 788 → 789 篇，桶 5 技术文章 530 → 531 篇，llm-dev 的 warn 与 DEP-00 均不变（新文章 0 条信号）；
- 2026-12-06 **赛道次序再排**（`data/learning-path.json` 的 `tracks` 数组）：
  `llm-dev`（大模型开发）从第三位提到**第一位**，新次序是
  **llm-dev → postgresql → pgvector → linux-kernel → ceph → dpdk → redis → nginx → ai-tools → platform-meta**。
  理由：读者多半从大模型这条线进站，先给能直接用的那条；其余按「先难后易、内核在前」排在后面。
  **只动次序** —— 每条赛道的 `id` / `track_match` / `stages` / `match` 一个字没改，
  归属与 permalink 全部不变（逐篇比对过，680 篇零差异）。
  **全树 789 篇不变，五个桶的篇数一个都不变** —— 顺序不改变任何一篇的形态；
  「逐赛道分布」表按赛道名排序，不受次序影响。
  落位原则同步改写进 `agent.md` §4 硬规矩第 13 条（新增赛道仍默认插在 `nginx` 之后）；
- 2026-12-06 **`llm-dev` 赛道加 L0「岗位地图与能力自测」阶段**（`data/learning-path.json` 的规则表
  + `docs/source-tracks/llm-dev/L0-job-map/`）：序章一篇，把 2026 年在招的四类 AI 岗位
  （应用开发 / 推理优化与算子 / 训练框架与分布式 / AI Infra 平台）的要求拆成能力矩阵、八道自测题、
  12 周练法与三个作品集模板。**阶段编号用 L0**，不打乱已有 L1–L8 的阶段 id 与 28 篇旧文章的
  permalink —— 新增的只有新阶段的地址。全树 789 → 791 篇，桶 1 非内容 158 → 159 篇（多的是阶段目录页），
  桶 5 技术文章 535 → 536 篇；llm-dev 的 warn 17 → 18 条、DEP-00 6 → 7 篇，
  **新增的两条都出在阶段目录页上**（正文那篇实测 0 条 warn、DEP-00 = 0）；
- 2026-12-06 **`linux-kernel` 赛道补 L6「文件与 I/O」与 L7「内核工程实践」两个阶段**
  （`data/learning-path.json` 的规则表 + `docs/source-tracks/linux-kernel/L6-file-io/`
  与 `docs/source-tracks/linux-kernel/L7-engineering-practice/`）：
  L6 是主线 06–09 章（VFS 一次 open 的完整链路 / 页缓存与回写 / 块层与 I/O 调度 / 网络协议栈），
  L7 是主线 10–12 章（内核里的几十种锁怎么选 / perf、ftrace、bpftrace、crash、eBPF /
  Rust、io_uring、RISC-V 与多架构）—— **12 章主线至此齐了**。
  阶段目录页按体例都进桶 1（站点目录页），七篇正文都进桶 5。
  **两笔合计**：全树 816 → 825 篇（+9 = 七篇正文 + 两个阶段目录页），
  桶 1 非内容 168 → 170 篇（多的是那两个阶段目录页），
  桶 5 技术文章 552 → 559 篇；linux-kernel 的 warn 27 → 39 条、DEP-00 5 → 6 篇；
- 2026-12-07 **检查器加了两条读者友好度规则**（`AIF-06` 加粗密度、`SEQ-01` 有话没链接），
  另有 `SEQ-02`（既没引出也没链接）报成 info、不进本表的 warn 列。
  全树篇数与五个桶的篇数**一个都不变**（789 / 158 / 41 / 38 / 17 / 535），
  但 warn 列按新规则重算：合计 546 → **710 条**。
  逐赛道涨得最多的是 nginx（18 → 40）、redis（16 → 29）、dpdk（7 → 24）、
  llm-dev（17 → 30）——这些赛道的文章是最近产的 `learning-path` 系列，
  它们用自然语言说了「下一篇看 X」却没给链接（`SEQ-01`），加粗密度也偏高。
  **已审的 18 篇在两条新规则下命中 0 篇** —— 新规则只抓没审过的那些。
- 2026-12-07 **同日修正 `AIF-06` 的测量漏洞**：加粗的正则不吃换行，把跨行的粗体
  （粗体里套了源码路径就会折行）整段漏掉了，密度被系统性低估。
  正则改成 ``\*\*[^*]+\*\*`` 之后重新标定阈值：按仓库惯例取在 p90 略上方
  （未审 p90 = 1.78 → 阈值 1.8），**已审的 18 篇仍然一篇都没过线**。
  warn 列随之重算：合计 710 → **664 条**（阈值从 1.5 提到 1.8 是净减少）。
- 2026-12-07 **批次 3 开了新赛道（nginx 源码内核），并做了首次整篇改稿**：
  `nginx/L2-event-model/learning-path/03-epoll与事件循环.md`
  按 `review/README.md` 的「读者友好度」一节改完——补主旨定位、补水平触发
  与边缘触发的通俗解释、拆 9 处长段、加「排查清单」、把「下一篇」链上。
  **篇数与五个桶一个都没变**（改稿不增删文章），warn 列按新信号重算：
  nginx 38 → **35 条**，全树合计 664 → **661 条**。
  这篇的机器信号从改稿前的 3 warn + 1 info 降到 **0**。
- 2026-12-07 **同日修正 `SEQ` 规则的后继判定**：检查器把索引页页尾的
  「← 回到 X 源码内核」（指向目录页 `_index.md`）也收进了章节序列，
  于是**每个赛道的阶段末篇**都把目录页认成了「下一篇」——实测全树
  **17 篇**（nginx 8、redis 8、pgvector 1）；而且它只认同阶段目录页，
  nginx 16 篇里 **8 篇**的「下一篇」在下一阶段，根本判不出来，
  于是「说了要送走却没给链接」这类真问题一个都查不出来。
  改法：真相源分成三层（**赛道顶层索引页的章节表** → 阶段目录页的章节表
  → 同目录序号前缀），只收表格行与列表项里的链接，目录页一律不算。
  **篇数与五个桶一个都没变**（改工具不增删文章），warn 列重算：
  redis 22 → **20 条**（原先阶段末篇把目录页认成了后继，正文说了
  「下一篇讲 X」却链到目录页，被判成真问题；后继认对之后这两条误报消失）、
  ceph 18 → **19 条**（多出来的那一条是跨阶段接力修好之后新查出来的真问题），
  nginx **34 条不变**，全树合计 660 → **659 条**。
  有自然后继的文章 277 → **451 篇**，结尾链到它的 14 → **33 篇**（7.3%）。
- 2026-12-07 **批次 3 第二篇**：
  `nginx/L1-getting-started/learning-path/01-编译与代码地图.md`
  按 `review/README.md` 的「读者友好度」一节改完——修正失效的章号交叉引用、
  补「模块」的定义、补 reload 的解释、加「起步清单」、把「下一篇」链上。
  **篇数与五个桶一个都没变**（改稿不增删文章），warn 列重算：
  nginx 35 → **34 条**，全树合计 661 → **660 条**。
  这篇的机器信号从改稿前的 1 warn + 1 info 降到 **0**。
- 2026-12-07 **批次 3 第三篇**：
  `nginx/L1-getting-started/learning-path/02-master与worker进程模型.md`
  按同一节改完——补主旨定位、补 `fork()` / `sigsuspend()` / `socketpair()` /
  reload 这四处解释、把 `ngx_process` 五个取值改成表格、拆 8 处长段、
  把「信号 → 收割 → 重启」改成三步、加「排查清单」、把「下一篇」链上。
  **篇数与五个桶一个都没变**（改稿不增删文章），warn 列重算：
  nginx 34 → **31 条**，全树合计 660 → **656 条**。
  这篇的机器信号从改稿前的 3 warn + 1 info 降到 **0**。
- 2026-12-07 **批次 3 第四篇**：
  `nginx/L2-event-model/learning-path/04-连接管理.md`
  按同一节改完——补主旨定位、补「槽位」/「posted 事件」/ `epoll_ctl(DEL)` /
  RST 与 FIN 这四处解释、拆 8 处长段、把「复用队列」和拆卸顺序第 5 步接上、
  加「排查清单」、把「下一篇」链上。
  **篇数与五个桶一个都没变**（改稿不增删文章），warn 列重算：
  nginx 31 → **30 条**，全树合计 656 → **655 条**。
  这篇的机器信号从改稿前的 1 warn + 2 info 降到 **0**。
- 2026-12-07 **批次 3 第五篇**：
  `nginx/L3-memory-and-buffers/learning-path/05-内存池与slab分配器.md`
  按同一节改完——拆 13 处长段、系统减一轮加粗、补 `arena` 的解释、
  把 5.2 的标题与正文对齐（「三个岔路」→「两条岔口，三条路径」）、
  加「排查清单」、把「下一篇」链上。
  **篇数与五个桶一个都没变**（改稿不增删文章），warn 列重算：
  nginx 30 → **27 条**，全树合计 655 → **652 条**。
  这篇的机器信号从改稿前的 3 warn + 1 info 降到 **0**。
  这一篇的「主旨明确」**原文就已达标**——开头那句「这一章要回答一件反直觉的
  事：nginx 几乎不把内存还给系统」就是可检验的定位，
  按「不为凑指标而改」的原则没有再补「这篇只做一件事」。
- 2026-12-07 **批次 3 第六篇**：
  `nginx/L3-memory-and-buffers/learning-path/06-buffer与chain.md`
  按同一节改完——补主旨定位、补 chunked / SSI / iovec / filter 链这四处
  解释、修掉一处嵌套加粗、拆 4 处长段、减一轮加粗、加「排查清单」、
  把「下一篇」链上。
  **篇数与五个桶一个都没变**（改稿不增删文章），warn 列重算：
  nginx 27 → **25 条**，全树合计 652 → **650 条**。
  这篇的机器信号从改稿前的 2 warn + 2 info 降到 **0**。
- 2026-12-07 **批次 3 第七篇**：
  `nginx/L4-configuration/learning-path/07-指令解析.md`
  按同一节改完——拆 14 处长段、补 tokenizer / glob / 三个配置数组这三处
  解释、加「排查清单」、把「下一篇」链上。
  **篇数与五个桶一个都没变**（改稿不增删文章），warn 列重算：
  nginx 25 → **23 条**，全树合计 650 → **648 条**。
  这篇的机器信号从改稿前的 1 warn + 1 info 降到 **0**。
  这一篇的「主旨明确」**原文就已达标**——开头那句「配置文件在 nginx 里不是
  一段『读一次就扔掉的文本』，而是一棵运行期随时可以查询、可以合并、
  可以继承的树」自带具体场景（`root /data;` 这一行字的去向），
  比套模板更贴，按「不为凑指标而改」的原则没有再补「这篇只做一件事」。
- 2026-12-07 **批次 3 第八篇**：
  `nginx/L4-configuration/learning-path/08-server与location的查找.md`
  按同一节改完——补「虚拟主机」/「phase」/ 红黑树 / PCRE / 脚本码 /
  `postconfiguration` / `map` 这七处解释、把 8.5 断掉的「第 1 步 / 第 3 步」
  改成阶段命名、拆 5 处长段、加「排查清单」、把「下一篇」链上。
  **篇数与五个桶一个都没变**（改稿不增删文章），warn 列重算：
  nginx 23 → **22 条**，全树合计 648 → **647 条**。
  这篇的机器信号从改稿前的 1 warn + 2 info 降到 **0**。
  8.5 原文的「第 1 步 / 第 3 步」编号是断的（跳过了「把块里的指令编译成
  脚本码」那一步的落点）。本机访问不到 `/work/ai/cwork/nginx`、无法核实
  那一处的行号，所以**没有补新的行号断言**，只把编号改成阶段命名。
- 2026-12-07 **批次 3 第九篇**：
  `nginx/L5-http-protocol/learning-path/09-请求解析.md`
  按同一节改完——补 HTTP/2 连接前言与 `ngx_strcasestrn` 这两处解释、
  拆 3 处长段、加「排查清单」、把「下一篇」链上。
  **篇数与五个桶一个都没变**（改稿不增删文章），warn 列重算：
  nginx 22 → **20 条**，全树合计 647 → **645 条**。
  这篇的机器信号从改稿前的 1 warn + 1 info 降到 **0**。
  这一篇的「主旨明确」**原文就已达标**——开头那句「这一章第一次进入 HTTP
  语义本身：一堆字节怎么变成一个请求对象」点明了它在系列里的位置，
  按「不为凑指标而改」的原则没有再补「这篇只做一件事」。
- 2026-12-07 **批次 3 第十篇**：
  `nginx/L5-http-protocol/learning-path/10-HTTP2与HTTP3.md`
  按同一节改完——补主旨定位、补 `h2c` 与 QUIC 连接 ID 这两处解释、
  拆 8 处长段、加「排查清单」、把「下一篇」链上。
  **篇数与五个桶一个都没变**（改稿不增删文章），warn 列重算：
  nginx 20 → **18 条**，全树合计 645 → **643 条**。
  这篇的机器信号从改稿前的 1 warn + 1 info 降到 **0**。
- 2026-12-07 **批次 3 第十一篇**：
  `nginx/L6-proxy-and-balancing/learning-path/11-upstream与轮询.md`
  按同一节改完——拆 17 处长段（全文只有 28 段、超 200 字的占 17 段）、
  补 `srv_conf` 与「幂等」两处解释、减一轮加粗、加「排查清单」、
  把「下一篇」链上。
  **篇数与五个桶一个都没变**（改稿不增删文章），warn 列重算：
  nginx 18 → **15 条**，全树合计 643 → **640 条**。
  这篇的机器信号从改稿前的 2 warn + 1 info 降到 **0**。
  这一篇的「主旨明确」**原文就已达标**——开头那句「一次转发里，『转发给谁』
  这件事到底由谁决定、在什么时刻决定」问的是读者真正关心的问题，
  按「不为凑指标而改」的原则没有再补「这篇只做一件事」。
- 2026-12-07 **批次 3 第十二篇**：
  `nginx/L6-proxy-and-balancing/learning-path/12-连接池与调度算法.md`
  按同一节改完——拆 22 处长段（全文只有 32 段、超 200 字的占 22 段）、
  补 `local` / `u->keepalive` / `conns` 这三处解释、减一轮加粗、
  加「排查清单」、把「下一篇」链上。
  **篇数与五个桶一个都没变**（改稿不增删文章），warn 列重算：
  nginx 15 → **12 条**，全树合计 640 → **637 条**。
  这篇的机器信号从改稿前的 3 warn + 1 info 降到 **0**。
  这一篇的「主旨明确」**原文就已达标**——开头那段「这一章接着往下走两件事：
  连接复用……和算法选择」明确点出了本篇的两条主线与它跟上一章的接力关系，
  按「不为凑指标而改」的原则没有再补「这篇只做一件事」。
- 2026-12-07 **批次 3 第十三篇**：
  `nginx/L7-static-files-and-cache/learning-path/13-静态文件与sendfile.md`
  按同一节改完——拆 4 处长段、加「排查清单」、把「下一篇」链上。
  **篇数与五个桶一个都没变**（改稿不增删文章），warn 列重算：
  nginx 12 → **10 条**，全树合计 637 → **635 条**。
  这篇的机器信号从改稿前的 2 warn + 1 info 降到 **0**。
  这一篇的「主旨明确」**原文就已达标**——开头那句「「零拷贝」这四个字是 nginx
  文档里最容易被误读的一个词……它消灭的是用户态的往返」划出了本篇主线，
  按「不为凑指标而改」的原则没有再补「这篇只做一件事」。
  这一篇的**加粗密度原本就达标**（72 处 / 67 段 = 1.07，阈值 1.8），
  所以没有做词级减粗——不为凑指标而改。
- 2026-12-07 **批次 3 第十四篇**：
  `nginx/L7-static-files-and-cache/learning-path/14-文件缓存.md`
  按同一节改完——拆 1 处长段、加「排查清单」、把「下一篇」链上。
  **篇数与五个桶一个都没变**（改稿不增删文章），warn 列重算：
  nginx 10 → **8 条**，全树合计 635 → **633 条**。
  这篇的机器信号从改稿前的 2 warn + 1 info 降到 **0**。
  这一篇的「主旨明确」与**加粗密度**原文就已达标
  （94 处 / 62 段 = 1.52，阈值 1.8），都没有动——不为凑指标而改。
- 2026-12-07 **批次 3 第十五篇**：
  `nginx/L8-stream-and-extensions/learning-path/15-stream代理.md`
  按同一节改完——拆 15 处长段（全文只有 35 段、超 200 字的占 15 段）、
  加「排查清单」、把「下一篇」链上。
  **篇数与五个桶一个都没变**（改稿不增删文章），warn 列重算：
  nginx 8 → **5 条**，全树合计 633 → **630 条**。
  这篇的机器信号从改稿前的 3 warn + 1 info 降到 **0**。
  这一篇的「主旨明确」原文就已达标——开头那句「前十四章都在 `src/http/`
  里打转。这一章换一条路：`src/stream/`」点明了本篇的转向，
  按「不为凑指标而改」的原则没有再补「这篇只做一件事」。
  这一篇的**加粗密度是被段落数推上去的**（63 处 / 35 段 = 1.80，刚好压线），
  拆段后自然降到 1.03，**没有再手动减加粗**。
- 2026-12-07 **批次 3 第十六篇（nginx 赛道完）**：
  `nginx/L8-stream-and-extensions/learning-path/16-DNS日志与编译期选项.md`
  按同一节改完——拆 14 处长段（全文只有 37 段、超 200 字的占 14 段）、
  加「排查清单」、加一节「这一系列读到这里」的十六篇分组索引。
  **篇数与五个桶一个都没变**（改稿不增删文章），warn 列重算：
  nginx 5 → **4 条**，全树合计 630 → **629 条**。
  这篇的机器信号从改稿前的 1 warn + 1 info 降到 **0**。
  这一篇的「主旨明确」原文就已达标——开头那句「这一章收尾，把三件横切的事
  放在一起看：名字怎么变成 IP、字怎么变成日志、模块怎么变成二进制」
  点出了本篇的三条线与它们的共性，
  按「不为凑指标而改」的原则没有再补「这篇只做一件事」。
  这一篇是 nginx 赛道的**末篇，没有自然后继**，所以不补「下一篇」，
  改补**系列索引**——读者读完最后一篇最需要的是「整套十六篇都在讲什么」。
- 依据：`tools/review-check.py` 对 `docs/` 全树（825 篇）跑出的信号，加逐篇读原文的判断
- 目的：把审校范围从「四支柱 282 篇」扩到全树之前，先把**不面向读者的技术文章**筛掉，
  免得把站点目录页、内部工作文档、命令速查表也按技术深度五要素去审。

## 五个桶

| 桶 | 含义 | 篇数 | 技术深度五要素 |
| --- | --- | --- | --- |
| 1 非内容 | 根本不面向读者：站点目录页、代码仓库说明、内部工作文档、外链指北、只有标题的未成稿 | 172 | 不审 |
| 2 速查/清单/操作类 | 面向读者，但形态是命令表、步骤、清单，没有成篇解释 | 41 | 不适用 |
| 3 非技术内容 | 面向读者，但写的是生活、备考、内部规范 | 38 | 不适用 |
| 4 转载内容 | 标了来源、署名他人的转载稿 | 17 | 不按原创稿审改 |
| 5 技术文章 | 面向读者的技术解释 | 570 | **审** |

**审校工作面 = 570 篇**（桶 5）。桶 2、3 面向读者但不是技术文章，
可选做表达与结构审，不套五要素；桶 1 不审；桶 4 是转载稿，
怎么处理（保留标注 / 删除 / 重写）是站长的决定。

## 判据

机械层（可复跑）：

- 目录页：文件名为 `_index.md`
- 代码仓库说明：文件名是 `readme.md`，且所在的目录是一个代码工程目录（`*work/`）
- 转载稿：正文顶部有 `> 来源:` 标记
- 只有标题的未成稿：排开标题、代码块、表格之后的正文不超过 10 个字符

人工层（逐篇读过原文，一次判断写死）：

- 内部工作文档：开发交付计划、验证步骤、测试进度表、内部规范、个人数据记录
- 外链指北：正文只有 `# reference` 链接列表
- 速查/清单/操作类：有内容但形态是命令表、步骤、清单，没有机制解释
- 非技术内容：`life/` 赛道、`stock/`、`ai-tools/` 科普系列、`chatgpt/`
- 转载内容：正文顶部有 `> 来源:` 标记，署名他人

复跑方式：

```bash
python3 tools/review-check.py docs --json --out /tmp/all_docs.json
```

## 逐赛道分布

目录重排之后，`docs/` 下只有一条赛道树：内容库 → 赛道 → 阶段。
「支柱」这个说法没了 —— 支柱是当初的四根柱子，现在是 17 条赛道（11 条在更新 + 6 条历史）。

| 赛道 | 总数 | 非内容 | 速查操作 | 非技术 | 转载 | 技术文章 | warn | DEP-00 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 内容库首页 | 1 | 1 | 0 | 0 | 0 | 0 | 1 | 1 |
| ai-tools | 36 | 5 | 0 | 6 | 17 | 8 | 57 | 10 |
| blogging | 25 | 9 | 0 | 7 | 0 | 9 | 17 | 5 |
| ceph | 23 | 6 | 0 | 0 | 0 | 17 | 19 | 4 |
| dataplane | 49 | 7 | 9 | 0 | 0 | 33 | 32 | 20 |
| distributed | 69 | 12 | 1 | 0 | 0 | 56 | 56 | 31 |
| dpdk | 24 | 8 | 0 | 0 | 0 | 16 | 16 | 4 |
| engineering | 115 | 23 | 24 | 0 | 0 | 68 | 93 | 61 |
| gpu-systems | 16 | 7 | 0 | 0 | 0 | 9 | 21 | 7 |
| life | 31 | 6 | 0 | 25 | 0 | 0 | 42 | 5 |
| linux | 71 | 14 | 7 | 0 | 0 | 50 | 46 | 32 |
| linux-kernel | 36 | 10 | 0 | 0 | 0 | 26 | 47 | 8 |
| llm-dev | 39 | 10 | 0 | 0 | 0 | 29 | 26 | 7 |
| nginx | 25 | 9 | 0 | 0 | 0 | 16 | 4 | 3 |
| pgvector | 22 | 8 | 0 | 0 | 0 | 14 | 3 | 0 |
| platform-meta | 20 | 7 | 0 | 0 | 0 | 13 | 6 | 5 |
| postgresql | 211 | 21 | 0 | 0 | 0 | 190 | 178 | 17 |
| redis | 25 | 9 | 0 | 0 | 0 | 16 | 20 | 0 |
| **合计** | **838** | **172** | **41** | **38** | **17** | **570** | **684** | **220** |

## 排除清单

下面四桶逐篇列出。契约测试守着两件事：清单里的路径不许悬空；审校记录的原文不许落在清单里。

### 桶 1 非内容（172 篇）


#### 站点目录页（132 篇）


- `docs/source-tracks/_index.md`
- `docs/source-tracks/ai-tools/L1-concepts/_index.md`
- `docs/source-tracks/ai-tools/L2-toolbox/_index.md`
- `docs/source-tracks/ai-tools/L3-leverage/_index.md`
- `docs/source-tracks/ai-tools/L4-video-platform/_index.md`
- `docs/source-tracks/ai-tools/_index.md`
- `docs/source-tracks/blogging/L1-setup/_index.md`
- `docs/source-tracks/blogging/L2-content/_index.md`
- `docs/source-tracks/blogging/L3-distribution/_index.md`
- `docs/source-tracks/blogging/L4-video-pipeline/_index.md`
- `docs/source-tracks/blogging/_index.md`
- `docs/source-tracks/ceph/L1-getting-started/_index.md`
- `docs/source-tracks/ceph/L2-architecture/_index.md`
- `docs/source-tracks/ceph/L3-object-semantics/_index.md`
- `docs/source-tracks/ceph/L4-applications/_index.md`
- `docs/source-tracks/ceph/L5-blocks-and-management/_index.md`
- `docs/source-tracks/ceph/_index.md`
- `docs/source-tracks/dataplane/L1-environment/_index.md`
- `docs/source-tracks/dataplane/L2-architecture/_index.md`
- `docs/source-tracks/dataplane/L3-plugin-dev/_index.md`
- `docs/source-tracks/dataplane/L4-testing/_index.md`
- `docs/source-tracks/dataplane/_index.md`
- `docs/source-tracks/distributed/L1-foundations/_index.md`
- `docs/source-tracks/distributed/L2-consensus/_index.md`
- `docs/source-tracks/distributed/L3-ha-and-dr/_index.md`
- `docs/source-tracks/distributed/L4-field-notes/_index.md`
- `docs/source-tracks/distributed/_index.md`
- `docs/source-tracks/dpdk/L1-getting-started/_index.md`
- `docs/source-tracks/dpdk/L7-running/_index.md`
- `docs/source-tracks/dpdk/L6-observability/_index.md`
- `docs/source-tracks/dpdk/L5-platform/_index.md`
- `docs/source-tracks/dpdk/L4-modern/_index.md`
- `docs/source-tracks/dpdk/L3-datapath/_index.md`
- `docs/source-tracks/dpdk/L2-runtime/_index.md`
- `docs/source-tracks/dpdk/_index.md`
- `docs/source-tracks/engineering/L1-basics/_index.md`
- `docs/source-tracks/engineering/L2-tooling/_index.md`
- `docs/source-tracks/engineering/L3-container/_index.md`
- `docs/source-tracks/engineering/L4-web/_index.md`
- `docs/source-tracks/engineering/_index.md`
- `docs/source-tracks/life/L1-learning-method/_index.md`
- `docs/source-tracks/life/L2-exam-prep/_index.md`
- `docs/source-tracks/life/L3-economy/_index.md`
- `docs/source-tracks/life/L4-hometown/_index.md`
- `docs/source-tracks/life/_index.md`
- `docs/source-tracks/linux-kernel/L1-getting-started/_index.md`
- `docs/source-tracks/linux-kernel/L2-architecture/_index.md`
- `docs/source-tracks/linux-kernel/L3-process-memory/_index.md`
- `docs/source-tracks/linux-kernel/_index.md`
- `docs/source-tracks/linux/L1-daily-ops/_index.md`
- `docs/source-tracks/linux/L2-memory-and-linking/_index.md`
- `docs/source-tracks/linux/L3-kernel-internals/_index.md`
- `docs/source-tracks/linux/L4-networking/_index.md`
- `docs/source-tracks/linux/L5-filesystem/_index.md`
- `docs/source-tracks/linux/_index.md`
- `docs/source-tracks/llm-dev/L1-dev-environment/_index.md`
- `docs/source-tracks/llm-dev/L2-model-runtime/_index.md`
- `docs/source-tracks/llm-dev/L3-prompt-context/_index.md`
- `docs/source-tracks/llm-dev/L4-rag/_index.md`
- `docs/source-tracks/llm-dev/L5-agent-serving/_index.md`
- `docs/source-tracks/llm-dev/L6-eval-and-cost/_index.md`
- `docs/source-tracks/llm-dev/L7-app-development/_index.md`
- `docs/source-tracks/llm-dev/L8-multimodal/_index.md`
- `docs/source-tracks/llm-dev/_index.md`
- `docs/source-tracks/nginx/L1-getting-started/_index.md`
- `docs/source-tracks/nginx/L2-event-model/_index.md`
- `docs/source-tracks/nginx/L3-memory-and-buffers/_index.md`
- `docs/source-tracks/nginx/L4-configuration/_index.md`
- `docs/source-tracks/nginx/L5-http-protocol/_index.md`
- `docs/source-tracks/nginx/L6-proxy-and-balancing/_index.md`
- `docs/source-tracks/nginx/L7-static-files-and-cache/_index.md`
- `docs/source-tracks/nginx/L8-stream-and-extensions/_index.md`
- `docs/source-tracks/nginx/_index.md`
- `docs/source-tracks/pgvector/L1-types-and-distance/_index.md`
- `docs/source-tracks/pgvector/L2-index-framework/_index.md`
- `docs/source-tracks/pgvector/L3-hnsw/_index.md`
- `docs/source-tracks/pgvector/L4-ivfflat/_index.md`
- `docs/source-tracks/pgvector/L5-sql-surface/_index.md`
- `docs/source-tracks/pgvector/L6-why-postgres-falls-short/_index.md`
- `docs/source-tracks/pgvector/L7-deployment-and-tuning/_index.md`
- `docs/source-tracks/pgvector/_index.md`
- `docs/source-tracks/platform-meta/L1-platform-overview/_index.md`
- `docs/source-tracks/platform-meta/L2-content-model/_index.md`
- `docs/source-tracks/platform-meta/L3-build-pipeline/_index.md`
- `docs/source-tracks/platform-meta/L4-info-architecture/_index.md`
- `docs/source-tracks/platform-meta/L5-multiplatform/_index.md`
- `docs/source-tracks/platform-meta/L6-video-line/_index.md`
- `docs/source-tracks/platform-meta/_index.md`
- `docs/source-tracks/postgresql/L01-main/_index.md`
- `docs/source-tracks/postgresql/L08-catalog/_index.md`
- `docs/source-tracks/postgresql/L07-access-nbtree/_index.md`
- `docs/source-tracks/postgresql/L03-storage/_index.md`
- `docs/source-tracks/postgresql/L02-postmaster/_index.md`
- `docs/source-tracks/postgresql/L13-replication-physical/_index.md`
- `docs/source-tracks/postgresql/L18-foreign/_index.md`
- `docs/source-tracks/postgresql/_index.md`
- `docs/source-tracks/redis/L1-getting-started/_index.md`
- `docs/source-tracks/redis/L2-memory-and-strings/_index.md`
- `docs/source-tracks/redis/L3-data-structures/_index.md`
- `docs/source-tracks/redis/L4-command-execution/_index.md`
- `docs/source-tracks/redis/L5-networking/_index.md`
- `docs/source-tracks/redis/L6-persistence-and-replication/_index.md`
- `docs/source-tracks/redis/L7-cluster-and-ha/_index.md`
- `docs/source-tracks/redis/L8-extensions-and-observability/_index.md`
- `docs/source-tracks/redis/_index.md`

- `docs/source-tracks/postgresql/L04-access-heap/_index.md`
- `docs/source-tracks/postgresql/L05-access-transam/_index.md`
- `docs/source-tracks/postgresql/L06-access-index/_index.md`
- `docs/source-tracks/postgresql/L09-xlog/_index.md`
- `docs/source-tracks/postgresql/L10-executor/_index.md`
- `docs/source-tracks/postgresql/L11-optimizer/_index.md`
- `docs/source-tracks/postgresql/L12-commands/_index.md`
- `docs/source-tracks/postgresql/L14-replication-logical/_index.md`
- `docs/source-tracks/postgresql/L15-replication-apply/_index.md`
- `docs/source-tracks/postgresql/L16-utils/_index.md`
- `docs/source-tracks/postgresql/L17-extensions/_index.md`
- `docs/source-tracks/postgresql/L19-perf/_index.md`
- `docs/source-tracks/postgresql/L20-ecosystem/_index.md`
- `docs/source-tracks/llm-dev/L0-job-map/_index.md`
- `docs/source-tracks/linux-kernel/L4-driver-modules/_index.md`
- `docs/source-tracks/linux-kernel/L5-gpu-driver/_index.md`
- `docs/source-tracks/linux-kernel/L6-file-io/_index.md`
- `docs/source-tracks/linux-kernel/L7-engineering-practice/_index.md`
- `docs/source-tracks/gpu-systems/L1-cpu-to-gpu/_index.md`
- `docs/source-tracks/gpu-systems/L2-cuda-kernel/_index.md`
- `docs/source-tracks/gpu-systems/L3-perf-tuning/_index.md`
- `docs/source-tracks/gpu-systems/L4-training-parallel/_index.md`
- `docs/source-tracks/gpu-systems/L5-inference-serving/_index.md`
- `docs/source-tracks/gpu-systems/L6-cluster-scheduling/_index.md`
- `docs/source-tracks/gpu-systems/_index.md`
- `docs/source-tracks/linux-kernel/L8-interrupts-signals-events/_index.md`
- `docs/source-tracks/linux-kernel/L9-containers/_index.md`
#### 只有标题的未成稿（19 篇）


- `docs/source-tracks/engineering/L1-basics/download.md`
- `docs/source-tracks/distributed/L3-ha-and-dr/Patroni详解.md`
- `docs/source-tracks/distributed/L2-consensus/corosy-qdevice源码阅读.md`
- `docs/source-tracks/distributed/L3-ha-and-dr/业界高可用解决方案.md`
- `docs/source-tracks/distributed/L4-field-notes/repmgr网络割裂问题.md`
- `docs/source-tracks/distributed/L3-ha-and-dr/主流分布式高可用方案.md`
- `docs/source-tracks/distributed/L1-foundations/分布式存储需要解决的问题.md`
- `docs/source-tracks/distributed/L1-foundations/分布式系统设计必知必会.md`
- `docs/source-tracks/dataplane/L3-plugin-dev/vpp插件开发.md`
- `docs/source-tracks/engineering/L1-basics/pytest/pytest进阶.md`
- `docs/source-tracks/engineering/L1-basics/rust设计原则.md`
- `docs/source-tracks/linux/L3-kernel-internals/linux数据预取.md`
- `docs/source-tracks/linux/L1-daily-ops/shell使用.md`
- `docs/source-tracks/linux/L4-networking/C语言网络编程库选择.md`
- `docs/source-tracks/linux/L4-networking/mtu路径发现pmtu详解.md`
- `docs/source-tracks/engineering/L4-web/gui.md`
- `docs/source-tracks/engineering/L4-web/read-pdfbox-source-code.md`
- `docs/source-tracks/linux/L4-networking/tcp socket必知必会.md`
- `docs/source-tracks/linux/L5-filesystem/sshfs-win精讲.md`

#### 代码仓库说明（11 篇）


- `docs/source-tracks/engineering/L2-tooling/JavaScript-work/readme.md`
- `docs/source-tracks/engineering/L2-tooling/assemble-work/readme.md`
- `docs/source-tracks/engineering/L2-tooling/c-sharp-work/readme.md`
- `docs/source-tracks/engineering/L2-tooling/c-work/readme.md`
- `docs/source-tracks/engineering/L2-tooling/c-work/simple-editor/preview.md`
- `docs/source-tracks/engineering/L2-tooling/c-work/ticket/readme.md`
- `docs/source-tracks/engineering/L2-tooling/gui-work/readme.md`
- `docs/source-tracks/engineering/L2-tooling/html-work/readme.md`
- `docs/source-tracks/engineering/L2-tooling/java-work/readme.md`
- `docs/source-tracks/engineering/L2-tooling/shell-work/readme.md`
- `docs/source-tracks/engineering/L2-tooling/shell-work/vim/readme.md`

#### 内部工作文档与记录（8 篇）


- `docs/source-tracks/engineering/L1-basics/normal.md`
- `docs/source-tracks/dataplane/L4-testing/fastup测试优化完成情况.md`
- `docs/source-tracks/blogging/L4-video-pipeline/aiv/人格规范.md`
- `docs/source-tracks/blogging/L4-video-pipeline/aiv/形象与音色规范.md`
- `docs/source-tracks/blogging/L4-video-pipeline/aiv/背景音乐规范.md`
- `docs/source-tracks/life/L3-economy/zhuangxiu.md`
- `docs/source-tracks/engineering/L2-tooling/opc.md`
- `docs/source-tracks/blogging/L4-video-pipeline/video.md`

#### 只有外链的指北页（2 篇）


- `docs/source-tracks/linux/L3-kernel-internals/linux内核指北.md`
- `docs/source-tracks/linux/L3-kernel-internals/uboot指北.md`

### 桶 2 速查/清单/操作类（41 篇）

- `docs/source-tracks/engineering/L1-basics/git.md`
- `docs/source-tracks/engineering/L1-basics/google.md`
- `docs/source-tracks/engineering/L1-basics/other.md`
- `docs/source-tracks/engineering/L1-basics/vim.md`
- `docs/source-tracks/engineering/L3-container/docker compose管理容器.md`
- `docs/source-tracks/engineering/L3-container/docker搭建个人镜像仓库.md`
- `docs/source-tracks/dataplane/L4-testing/fastup模拟UE测试.md`
- `docs/source-tracks/dataplane/L1-environment/pktgen.md`
- `docs/source-tracks/dataplane/L1-environment/pktgen编译使用.md`
- `docs/source-tracks/dataplane/L1-environment/ptpclient.md`
- `docs/source-tracks/dataplane/L3-plugin-dev/vpp使用.md`
- `docs/source-tracks/dataplane/L1-environment/交叉编译.md`
- `docs/source-tracks/dataplane/L1-environment/抓包.md`
- `docs/source-tracks/engineering/L2-tooling/texlive安装.md`
- `docs/source-tracks/engineering/L2-tooling/faq汇总.md`
- `docs/source-tracks/engineering/L4-web/go_web.md`
- `docs/source-tracks/engineering/L1-basics/cmake使用指南.md`
- `docs/source-tracks/engineering/L1-basics/pytest自动化测试.md`
- `docs/source-tracks/engineering/L1-basics/python跨平台下载离线安装包.md`
- `docs/source-tracks/engineering/L1-basics/使用mdbook编译html和pdf.md`
- `docs/source-tracks/engineering/L1-basics/搭建内网rust仓库.md`
- `docs/source-tracks/linux/L2-memory-and-linking/ebpf/oltp.md`
- `docs/source-tracks/linux/L1-daily-ops/git指北.md`
- `docs/source-tracks/linux/L1-daily-ops/git高级指北.md`
- `docs/source-tracks/linux/L1-daily-ops/linux常用高级命令.md`
- `docs/source-tracks/linux/L4-networking/抓包指北.md`
- `docs/source-tracks/linux/L1-daily-ops/本地git仓库.md`
- `docs/source-tracks/linux/L1-daily-ops/解决SSH连接Linux超时自动断开.md`
- `docs/source-tracks/distributed/L2-consensus/openguass升级机制.md`
- `docs/source-tracks/engineering/L4-web/python.md`
- `docs/source-tracks/engineering/L4-web/ssh.md`
- `docs/source-tracks/engineering/L3-container/codeserver_docker.md`
- `docs/source-tracks/engineering/L2-tooling/doxygen使用指南.md`
- `docs/source-tracks/engineering/L2-tooling/shell常用脚本.md`
- `docs/source-tracks/engineering/L2-tooling/你一定要知道的黑客小技巧.md`
- `docs/source-tracks/dataplane/L3-plugin-dev/fastgtpu配置及cli说明文档.md`
- `docs/source-tracks/dataplane/L1-environment/vpp调试指北.md`
- `docs/source-tracks/engineering/L4-web/cargo构建.md`
- `docs/source-tracks/engineering/L4-web/python环境搭建.md`
- `docs/source-tracks/engineering/L4-web/react app教程.md`
- `docs/source-tracks/engineering/L4-web/vue开发环境搭建.md`

### 桶 3 非技术内容（38 篇）

- `docs/source-tracks/ai-tools/L2-toolbox/01-ai常用工具和开发框架.md`
- `docs/source-tracks/ai-tools/L3-leverage/19_AI是你的杠杆普通人也能用的AI实战教程.md`
- `docs/source-tracks/ai-tools/L2-toolbox/claude配置.md`
- `docs/source-tracks/ai-tools/L2-toolbox/claude安装教程/index.md`
- `docs/source-tracks/ai-tools/L1-concepts/chatgpt使用.md`
- `docs/source-tracks/ai-tools/L1-concepts/newbing使用教程/index.md`
- `docs/source-tracks/blogging/L4-video-pipeline/aiv/brand/README.md`
- `docs/source-tracks/blogging/L4-video-pipeline/aiv/brand/scripts/README.md`
- `docs/source-tracks/blogging/L4-video-pipeline/aiv/character/README.md`
- `docs/source-tracks/blogging/L4-video-pipeline/aiv/index.md`
- `docs/source-tracks/blogging/L4-video-pipeline/aiv/music/README.md`
- `docs/source-tracks/blogging/L4-video-pipeline/aiv/voice/README.md`
- `docs/source-tracks/blogging/L3-distribution/blog-to-wechat/index.md`
- `docs/source-tracks/life/L2-exam-prep/电子科技大学-计算机-自考-复习计划/index.md`
- `docs/source-tracks/life/L2-exam-prep/腾冲事业编-公务员备考计划/index.md`
- `docs/source-tracks/life/L1-learning-method/寻康杯备战方案.md`
- `docs/source-tracks/life/L1-learning-method/寻康杯实战操作手册.md`
- `docs/source-tracks/life/L2-exam-prep/biology-methods/index.md`
- `docs/source-tracks/life/L2-exam-prep/chemistry-methods/index.md`
- `docs/source-tracks/life/L2-exam-prep/english-roots/index.md`
- `docs/source-tracks/life/L2-exam-prep/geography-methods/index.md`
- `docs/source-tracks/life/L2-exam-prep/math-methods/index.md`
- `docs/source-tracks/life/L2-exam-prep/math-paper2/index.md`
- `docs/source-tracks/life/L2-exam-prep/physics-methods/index.md`
- `docs/source-tracks/life/L2-exam-prep/politics-methods/index.md`
- `docs/source-tracks/life/L2-exam-prep/yunnan-apply/index.md`
- `docs/source-tracks/life/L2-exam-prep/yunnan-policy/index.md`
- `docs/source-tracks/life/L4-hometown/家中对联.md`
- `docs/source-tracks/life/L1-learning-method/00-intro.md`
- `docs/source-tracks/life/L1-learning-method/01-how_to_learn_program.md`
- `docs/source-tracks/life/L1-learning-method/02-elevate_thinking.md`
- `docs/source-tracks/life/L1-learning-method/左耳朵耗子的话——关于技术的一些思考.md`
- `docs/source-tracks/life/L3-economy/area.md`
- `docs/source-tracks/life/L3-economy/economic-downturn-deep-dive/index.md`
- `docs/source-tracks/life/L3-economy/economic-downturn-strategy/index.md`
- `docs/source-tracks/life/L3-economy/media-account/index.md`
- `docs/source-tracks/life/L3-economy/self-host/index.md`
- `docs/source-tracks/life/L3-economy/A股股票筛选规则.md`

### 桶 4 转载内容（17 篇）

- `docs/source-tracks/ai-tools/L1-concepts/01_开场白目录.md`
- `docs/source-tracks/ai-tools/L1-concepts/02_AI到底聪明在哪从手机人脸识别说起.md`
- `docs/source-tracks/ai-tools/L1-concepts/03_AI怎么读懂文字国王减去男人等于什么.md`
- `docs/source-tracks/ai-tools/L1-concepts/04_AI是怎么突然变厉害的2012所有人以为他们作弊了.md`
- `docs/source-tracks/ai-tools/L1-concepts/05_神经网络到底是什么6000万个旋钮的真相.md`
- `docs/source-tracks/ai-tools/L1-concepts/06_AI是怎么学会的从做错一道题说起.md`
- `docs/source-tracks/ai-tools/L1-concepts/07_ChatGPT为什么能对话一篇引用17万次的论文.md`
- `docs/source-tracks/ai-tools/L1-concepts/08_AI为什么会撒谎一个律师被ChatGPT骗了.md`
- `docs/source-tracks/ai-tools/L1-concepts/09_ChatGPT回答你的三秒钟里发生了什么.md`
- `docs/source-tracks/ai-tools/L1-concepts/10_AI 到底有多聪明一份让 AI 研究者也困惑的成绩单.md`
- `docs/source-tracks/ai-tools/L1-concepts/11_AI 能创造吗从一团噪声到一幅画.md`
- `docs/source-tracks/ai-tools/L1-concepts/12_为什么 AI 能赢世界冠军却开不好车一条藏在所有 AI 背后的分界线.md`
- `docs/source-tracks/ai-tools/L1-concepts/13_这个框架会过时吗AI 的天花板和你的判断力.md`
- `docs/source-tracks/ai-tools/L1-concepts/14_怎么让AI听懂你的话同一个AI为什么他用得比你好10倍.md`
- `docs/source-tracks/ai-tools/L1-concepts/15_怎么跟AI协作不翻车AI说的话你该信几分.md`
- `docs/source-tracks/ai-tools/L1-concepts/16_AI 写代码有多厉害快了 55但错多了 75.md`
- `docs/source-tracks/ai-tools/L1-concepts/17_AI会取代我们吗它不懂孤独是什么意思.md`
