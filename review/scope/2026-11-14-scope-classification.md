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
- 2026-12-08 **补齐 `c89e475b` 留下的接线**：`gpu-systems` 补 3 篇深挖文、`linux-kernel`
  补 L10–L13 四个阶段（10 篇正文 + 4 个阶段目录页）、新增 `vllm` 赛道
  （6 个阶段 12 篇正文 + 7 个目录页）。**全树 860 → 896 篇**，
  桶 1 非内容 179 → 190 篇（多的是 11 个目录页），桶 5 技术文章 585 → 610 篇；
  「逐赛道分布」表按全量重算：warn 692 → 676 条、DEP-00 224 → 232 篇
  （linux-kernel 与 gpu-systems 的 warn 下降，是删掉了两条指向未成稿章节的断链）；
- 2026-12-13 `llm-dev` 合集 L0「岗位地图与能力自测」系列加一篇
《大模型开发：能力地图与升级路径》（`docs/source-tracks/llm-dev/L0-job-map/capability-map/`，
页面 bundle 形态）：把起步文的 JD 清单整理成有结构的能力地图——六个能力域、
每域的验证判据、域与域的依赖关系、每条能力的技术半衰期与四档升级路径。
**全树 866 → 867 篇**，桶 5 技术文章 623 → 624 篇，llm-dev 总数 41 → 42；
warn 与 DEP-00 两列不变（新文章 0 条信号）；
- 2026-12-17 `llm-dev` 合集 L8「多模态与实时交互」系列加一篇
《本地语音合成：Piper 与中文开源方案》（`docs/source-tracks/llm-dev/L8-multimodal/local-tts/`，
页面 bundle 形态）：把语音合成从云端 API 搬回本地——五家项目（Piper、MeloTTS、
CosyVoice、GPT-SoVITS、IndexTTS）按「中文支持 × 硬件门槛 × 许可协议」排的选型地图、
CPU 与 GPU 两条最小部署路径、克隆路线与协议红线；系列目录页清单与 L8 主题组同步登记。
**全树 903 → 904 篇**，桶 5 技术文章 652 → 653 篇，llm-dev 总数 42 → 43；
warn 与 DEP-00 两列不变（新文章 0 条信号）；
- 2026-12-18 `llm-dev` 合集 L8「多模态与实时交互」系列加一篇
《本地语音识别：Whisper 与中文开源方案》（`docs/source-tracks/llm-dev/L8-multimodal/local-asr/`，
页面 bundle 形态）：语音识别（ASR）与合成篇配对成听—想说三件套——Whisper 家族
（openai/whisper、faster-whisper）与 FunASR 生态（Paraformer/SenseVoice/Fun-ASR-Nano）、
sherpa-onnx 端侧按「识别语言 × 部署形态 × 许可协议」排的选型地图，文件转写与流式识别
两条最小部署路径，12GB 机器的显存分账与三服务解耦架构；同日主题默认展开改版
（主题文件，不入本表）；系列目录页清单与 L8 主题组同步登记。
**全树 904 → 905 篇**，桶 5 技术文章 653 → 654 篇，llm-dev 总数 43 → 44；
warn 与 DEP-00 两列不变（新文章 0 条信号）；
- 2026-12-18 **新增 `ebpf`（eBPF 源码内核）合集**（`docs/source-tracks/ebpf/`）：
起步系列 L1「环境与起步」+ 起步文《编译与代码地图》（`L1-getting-started/learning-path/`），
源码蓝本是 DeepFlow 的 `agent/src/ebpf`（libtrace，行号锚定 `v7.2.4-7-gaaa3feb8c`），
按「kernel/user 两层地图 + 七个 BPF 程序 + 加载链 + Rust 接缝」展开；
合集落位 `linux-kernel` 之后（排序例外理由见 `data/learning-path.json` 的 note），
配色进 `tech.css`，源码引用闸门登记 deepflow 树的目录前缀（`TRACK_PREFIXES["ebpf"]`）。
同日 `linux-kernel` L13 加第 30 篇《eBPF 与 XDP：内核可编程数据面》
（`L13-network-datapath/learning-path/`，行号锚定 `linux-v7.4-rc3`），
内核机制锚点，29 篇结尾与 L13 目录页同步改指向 30 篇与新合集。
**全树 905 → 909 篇**，桶 1 非内容 163 → 165 篇（多的是 ebpf 合集的两个目录页），
桶 5 技术文章 654 → 656 篇，ebpf 总数 3，linux-kernel 总数 50 → 51；
warn 与 DEP-00 两列不变（两篇新文章 0 条信号）；
- 2026-12-18 `ebpf` 合集 L1 加第 2 章《Socket 追踪：从系统调用到环形缓冲》
（`docs/source-tracks/ebpf/L1-getting-started/learning-path/`）：
`socket_trace.bpf.c` 主程序逐钩子拆——14 组系统调用钩子清单、enter/ret
两段式的参数接力（active args map）、`get_socket_from_fd` 的 fd→socket
推导（task_struct → files → private_data）、`process_data` 五道门卫检查、
三段 tail call 协议推断与 80 槽缓存（4096 指令上限的绕法）、per-CPU
perf event 出口与 getppid 心跳冲刷；01 章结尾同步补 02 章链接。
**全树 909 → 910 篇**，桶 5 技术文章 656 → 657 篇，ebpf 总数 3 → 4；
warn 与 DEP-00 两列不变（新文章 0 条信号）；
- 2026-12-18 `ebpf` 合集 L1 加第 3 章《语言级追踪：uprobe 与 TLS 明文》
（`docs/source-tracks/ebpf/L1-getting-started/learning-path/`）：
uprobe 与 kprobe 的机制分野、OpenSSL 路线（ELF 符号解析、`SSL_write`
buf 即明文、3.2 结构体改版检测）、Go 路线（`.go.buildinfo` 版本探测、
运行时偏移表、寄存器/栈两代调用约定与 goroutine 归因），两条路线以
`DATA_SOURCE` 打标汇入 02 章同一条推断链；02 章结尾与系列页清单同步登记。
**全树 910 → 911 篇**，桶 5 技术文章 657 → 658 篇，ebpf 总数 4 → 5；
warn 与 DEP-00 两列不变（新文章 0 条信号）；
- 2026-12-18 `ebpf` 合集 L1 加第 4 章《持续采样：火焰图数据从哪来》
（`docs/source-tracks/ebpf/L1-getting-started/learning-path/`）：
`perf_profiler.bpf.c`——perf_event 时间驱动采样（uprobe 底层同为
perf event 的 `perf_event_open` 实证）、栈哈希成 stackid 留在内核而
出口只送 key、故意不设 `BPF_F_REUSE_STACKID` 的 -EEXIST 冲突计数、
A/B 双缓冲的奇偶切换协议、FP 不可靠二进制的 DWARF 尾调用与 PHP/V8
解释器扩展钩子；03 章结尾与系列页清单同步登记。
**全树 911 → 912 篇**，桶 5 技术文章 658 → 659 篇，ebpf 总数 5 → 6；
warn 与 DEP-00 两列不变（新文章 0 条信号）；
- 2026-12-18 `ebpf` 合集 L1 加第 5 章《文件读写追踪：I/O 事件的另一半》
（`docs/source-tracks/ebpf/L1-getting-started/learning-path/`）：
`files_rw.bpf.c`——02 章「非 socket 文件 I/O 走另一条分支」伏笔的兑现：
pread/pwrite 家族 kprobe 与 tracepoint 双形态、`check_file_type` 用
`f_op->read_iter` 判 VFS 与虚拟文件、采集三重门槛与 AI agent 特例、
时间回滚 50 微秒兜底、输出复用 socket 通道；并补上结构真相——七个
`.bpf.c` 经 socket_trace 末尾 include 编译成一个 BPF 对象；
04 章结尾与系列页清单同步登记。
**全树 912 → 913 篇**，桶 5 技术文章 659 → 660 篇，ebpf 总数 6 → 7；
warn 与 DEP-00 两列不变（新文章 0 条信号）；
- 2026-12-18 **`ebpf` 合集加第 2 个系列 `L2-runtime`（用户态运行时）**
（`docs/source-tracks/ebpf/L2-runtime/`，规则表 + 目录页 + journey p5
归期 + 系列数面量三处一起改）：起步文《追踪器生命周期》
（`learning-path/06-追踪器生命周期.md`，合集连续编号第 6 章）拆
`user/tracer.c` 与 `user/ctrl.c`——`setup_bpf_tracer` 持锁查重创建、
装载前 `map_resize_set` 按机器规格重设 map、`tracer_hooks_process`
对 probe/tracepoint/kfunc 三类钩子统一分派、reader 线程与 epoll 模型、
Unix 套接字控制通道、`tracer_uprobes_update` 对后启动进程的补挂；
L1 第 5 章结尾与合集目录页同步改指向新系列。
**全树 913 → 915 篇**，桶 1 非内容 165 → 166 篇（多的是 L2 目录页），
桶 5 技术文章 660 → 661 篇，ebpf 总数 7 → 9；
warn 与 DEP-00 两列不变（新文章 0 条信号）；
- 2026-12-29 **台账按实况重算**（`reflections` 合集新开 `L2-essays` 生活随笔系列，
两篇新文件进来之后排除清单与五桶篇数跟着补）：系列目录页进桶 1（站点目录页），
正文《坚守与坚持》进桶 3（非技术内容）。
**全树 946 → 948 篇**，桶 1 非内容 181 → 182 篇，桶 3 非技术内容 30 → 31 篇，
**桶 5 技术文章 677 篇不变**（多出来的两篇都不是技术文章）；
「逐合集分布」表按 `tools/review-check.py` 重算：postgresql 的 warn 193 → 192 条，
reflections 总数 6 → 8、非内容 2 → 3、非技术 0 → 1、warn 3 → 5 条、DEP-00 2 → 4 篇，
合计 warn 678 → 679 条、DEP-00 212 → 214 篇；
- 依据：`tools/review-check.py` 对 `docs/` 全树（896 篇）跑出的信号，加逐篇读原文的判断
- 目的：把审校范围从「四支柱 282 篇」扩到全树之前，先把**不面向读者的技术文章**筛掉，
  免得把站点目录页、内部工作文档、命令速查表也按技术深度五要素去审。

## 五个桶

| 桶 | 含义 | 篇数 | 技术深度五要素 |
| --- | --- | --- | --- |
| 1 非内容 | 根本不面向读者：站点目录页、代码仓库说明、内部工作文档、外链指北、只有标题的未成稿 | 195 | 不审 |
| 2 速查/清单/操作类 | 面向读者，但形态是命令表、步骤、清单，没有成篇解释 | 41 | 不适用 |
| 3 非技术内容 | 面向读者，但写的是生活、备考、内部规范 | 31 | 不适用 |
| 4 转载内容 | 标了来源、署名他人的转载稿 | 17 | 不按原创稿审改 |
| 5 技术文章 | 面向读者的技术解释 | 720 | **审** |

**审校工作面 = 720 篇**（桶 5）。桶 2、3 面向读者但不是技术文章，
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
- 非技术内容：`life/` 合集、`stock/`、`ai-tools/` 科普系列、`chatgpt/`
- 转载内容：正文顶部有 `> 来源:` 标记，署名他人

复跑方式：

```bash
python3 tools/review-check.py docs --json --out /tmp/all_docs.json
```

## 逐合集分布

目录重排之后，`docs/` 下只有一条合集树：内容库 → 合集 → 系列。
「支柱」这个说法没了 —— 支柱是当初的四根柱子，现在是 19 个合集（13 个在更新 + 6 个历史）。

| 合集 | 总数 | 非内容 | 速查操作 | 非技术 | 转载 | 技术文章 | warn | DEP-00 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 内容库首页 | 1 | 1 | 0 | 0 | 0 | 0 | 1 | 1 |
| ai-stack | 8 | 3 | 0 | 0 | 0 | 5 | 2 | 2 |
| ai-tools | 30 | 4 | 0 | 6 | 17 | 3 | 58 | 9 |
| algorithms | 17 | 7 | 0 | 0 | 0 | 10 | 11 | 11 |
| blogging | 10 | 3 | 0 | 0 | 0 | 7 | 7 | 2 |
| ceph | 23 | 6 | 0 | 0 | 0 | 17 | 19 | 4 |
| dataplane | 47 | 5 | 9 | 0 | 0 | 33 | 30 | 18 |
| distributed | 62 | 5 | 1 | 0 | 0 | 56 | 52 | 24 |
| dpdk | 24 | 8 | 0 | 0 | 0 | 16 | 16 | 4 |
| ebpf | 9 | 3 | 0 | 0 | 0 | 6 | 0 | 0 |
| engineering | 108 | 16 | 24 | 0 | 0 | 68 | 87 | 55 |
| gpu-systems | 22 | 7 | 0 | 0 | 0 | 15 | 13 | 7 |
| life | 29 | 5 | 0 | 24 | 0 | 0 | 40 | 4 |
| linux | 63 | 6 | 7 | 0 | 0 | 50 | 38 | 24 |
| linux-kernel | 51 | 14 | 0 | 0 | 0 | 37 | 16 | 11 |
| llm-dev | 44 | 10 | 0 | 0 | 0 | 34 | 30 | 7 |
| nginx | 25 | 9 | 0 | 0 | 0 | 16 | 18 | 3 |
| pgvector | 22 | 8 | 0 | 0 | 0 | 14 | 3 | 0 |
| platform-meta | 14 | 4 | 0 | 0 | 0 | 10 | 6 | 2 |
| logical-replication | 47 | 14 | 0 | 0 | 0 | 33 | 11 | 10 |
| postgresql | 255 | 24 | 0 | 0 | 0 | 231 | 193 | 16 |
| pytorch | 22 | 7 | 0 | 0 | 0 | 15 | 7 | 3 |
| redis | 25 | 9 | 0 | 0 | 0 | 16 | 20 | 0 |
| reflections | 8 | 3 | 0 | 1 | 0 | 4 | 5 | 4 |
| spdk | 19 | 7 | 0 | 0 | 0 | 12 | 14 | 4 |
| vllm | 19 | 7 | 0 | 0 | 0 | 12 | 18 | 5 |
| **合计** | **1004** | **195** | **41** | **31** | **17** | **720** | **715** | **230** |

## 排除清单

下面四桶逐篇列出。契约测试守着两件事：清单里的路径不许悬空；审校记录的原文不许落在清单里。

### 桶 1 非内容（195 篇）


#### 站点目录页（184 篇）


- `docs/source-tracks/_index.md`
- `docs/source-tracks/logical-replication/L1-start/_index.md`
- `docs/source-tracks/logical-replication/L2-decoding/_index.md`
- `docs/source-tracks/logical-replication/L3-protocol/_index.md`
- `docs/source-tracks/logical-replication/L4-apply/_index.md`
- `docs/source-tracks/logical-replication/L5-performance/_index.md`
- `docs/source-tracks/logical-replication/L6-ddl/_index.md`
- `docs/source-tracks/logical-replication/L7-implementations/_index.md`
- `docs/source-tracks/logical-replication/L8-wire/_index.md`
- `docs/source-tracks/logical-replication/L9-incidents/_index.md`
- `docs/source-tracks/logical-replication/L10-topology/_index.md`
- `docs/source-tracks/logical-replication/L11-migration/_index.md`
- `docs/source-tracks/logical-replication/L12-dev/_index.md`
- `docs/source-tracks/logical-replication/L13-debug/_index.md`
- `docs/source-tracks/logical-replication/_index.md`
- `docs/source-tracks/postgresql/L14-basics/_index.md`
- `docs/source-tracks/ai-tools/L1-concepts/_index.md`
- `docs/source-tracks/ai-tools/L2-toolbox/_index.md`
- `docs/source-tracks/ai-tools/L3-leverage/_index.md`
- `docs/source-tracks/ai-tools/_index.md`
- `docs/source-tracks/blogging/L1-setup/_index.md`
- `docs/source-tracks/blogging/L2-content/_index.md`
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
- `docs/source-tracks/platform-meta/L2-content-model/_index.md`
- `docs/source-tracks/platform-meta/L3-build-pipeline/_index.md`
- `docs/source-tracks/platform-meta/L4-info-architecture/_index.md`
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
- `docs/source-tracks/spdk/L1-getting-started/_index.md`
- `docs/source-tracks/spdk/L2-runtime/_index.md`
- `docs/source-tracks/spdk/L3-nvme/_index.md`
- `docs/source-tracks/spdk/L4-bdev/_index.md`
- `docs/source-tracks/spdk/L5-network/_index.md`
- `docs/source-tracks/spdk/L6-production/_index.md`
- `docs/source-tracks/spdk/_index.md`
- `docs/source-tracks/linux-kernel/L10-memory-reclaim/_index.md`
- `docs/source-tracks/linux-kernel/L11-security/_index.md`
- `docs/source-tracks/linux-kernel/L12-virtualization/_index.md`
- `docs/source-tracks/linux-kernel/L13-network-datapath/_index.md`
- `docs/source-tracks/vllm/_index.md`
- `docs/source-tracks/vllm/L1-getting-started/_index.md`
- `docs/source-tracks/vllm/L2-engine-scheduling/_index.md`
- `docs/source-tracks/vllm/L3-kv-cache/_index.md`
- `docs/source-tracks/vllm/L4-model-execution/_index.md`
- `docs/source-tracks/vllm/L5-distributed/_index.md`
- `docs/source-tracks/vllm/L6-serving-tuning/_index.md`

- `docs/source-tracks/pytorch/L1-overview/_index.md`
- `docs/source-tracks/pytorch/_index.md`
- `docs/source-tracks/pytorch/L2-tensor-dispatch/_index.md`
- `docs/source-tracks/pytorch/L3-autograd-engine/_index.md`
- `docs/source-tracks/pytorch/L4-cuda-backend/_index.md`
- `docs/source-tracks/pytorch/L5-distributed/_index.md`
- `docs/source-tracks/pytorch/L6-compile/_index.md`
- `docs/source-tracks/postgresql/L21-compat/_index.md`
- `docs/source-tracks/ebpf/L1-getting-started/_index.md`
- `docs/source-tracks/ebpf/_index.md`
- `docs/source-tracks/ebpf/L2-runtime/_index.md`
- `docs/source-tracks/ai-stack/L1-map/_index.md`
- `docs/source-tracks/ai-stack/L2-repos/_index.md`
- `docs/source-tracks/ai-stack/_index.md`
- `docs/source-tracks/postgresql/L22-testing/_index.md`
- `docs/source-tracks/reflections/L1-annual-letters/_index.md`
- `docs/source-tracks/reflections/L2-essays/_index.md`
- `docs/source-tracks/reflections/_index.md`
- `docs/source-tracks/algorithms/L1-linear/_index.md`
- `docs/source-tracks/algorithms/L2-search/_index.md`
- `docs/source-tracks/algorithms/L3-graph/_index.md`
- `docs/source-tracks/algorithms/_index.md`
- `docs/source-tracks/algorithms/L4-trees/_index.md`
- `docs/source-tracks/algorithms/L5-strategy/_index.md`
- `docs/source-tracks/algorithms/L6-sorting/_index.md`
#### 只有标题的未成稿（0 篇）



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

#### 内部工作文档与记录（0 篇）



#### 只有外链的指北页（0 篇）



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

### 桶 3 非技术内容（31 篇）

- `docs/source-tracks/ai-tools/L2-toolbox/01-ai常用工具和开发框架.md`
- `docs/source-tracks/ai-tools/L3-leverage/19_AI是你的杠杆普通人也能用的AI实战教程.md`
- `docs/source-tracks/ai-tools/L2-toolbox/claude配置.md`
- `docs/source-tracks/ai-tools/L2-toolbox/claude安装教程/index.md`
- `docs/source-tracks/ai-tools/L1-concepts/chatgpt使用.md`
- `docs/source-tracks/ai-tools/L1-concepts/newbing使用教程/index.md`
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
- `docs/source-tracks/life/L3-economy/self-host/index.md`
- `docs/source-tracks/life/L3-economy/A股股票筛选规则.md`
- `docs/source-tracks/reflections/L2-essays/perseverance.md`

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
