# agent.md · 给 AI 模型的接口

> **给谁看**：任何要在这个仓库里干活的 AI 模型——能执行命令的 coding agent，和只能读文件的纯 LLM。
>
> **与 [README.md](README.md) 的分工**：README 讲「这个仓库是什么、架构怎么分层」；这份讲「在这里做事要守什么规矩、按什么顺序做、做完怎么证明做对了」。细节不复制 README——要更深的设计意图，读它或 §8 的指针表。
>
> **读法**：能跑命令的 AI 走 §0 → §3 → §4 → §5 → §6；只能读文件的 AI 走 §0 → §1 → §2 → §4 → §5 → §8，§3 按文字理解即可，不必执行。

---

## 0. 三十秒定位

1. **唯一真相是 `docs/`**。站上每篇文章的母稿都在那儿。公众号草稿、头条排版包、视频切片——所有平台产物都能从母稿重建。别在别处改内容。
2. **三条产线，一个底座**：技术站点 growdu.cn · AIV 品牌视频 · 多平台分发（公众号 / 头条号 / 视频号 / B 站 / 抖音）。
3. **入库的是事实，产物不入库**。`source/`、`public/`、`aiv/build/`、`aiv/out/` 是本机生成物：别手改、别提交、**别拿它们当断言依据**（干净检出上它们不存在）。
4. **只有一条接缝**。发布契约层 `publish/publishkit/` 与平台 adapter（`weixin/` 等）互不 import；两边共同认的是 `publish/capabilities/*.toml` 和同一份 manifest JSON。
5. **不静默成功**。平台的「成功」必须是**被显式确认过**的成功。发重了远比发慢了糟。

---

## 1. 仓库地图

| 路径 | 是什么 | 性质 | AI 该怎么对待 |
| --- | --- | --- | --- |
| `docs/` | 全部内容母稿：文章、阶段与赛道的 `_index.md`、图片 | **真相** | 改内容只改这里 |
| `data/` | 内容结构的规则表：赛道、成长路线、固化日期、重定向 | 规则 | 改结构改这里，别手写页面 |
| `tools/`、`scripts/` | 内容编译层与校验脚本（`docs/` → Hexo 源） | 代码 | 只读 `docs/`，只写 `source/` |
| `themes/matery/` | 主题：EJS 模板、CSS、静态资源 | 代码 | 主题配置改 `_config.matery.yml`，见 §4 |
| `aiv/` | 视频生产线：规范、契约、渲染引擎、审校 | 代码 + 规则 | 文案与数字进契约，版式常量留代码 |
| `publish/` | 发布契约层、能力声明、调度、outbox | 规则 + 状态 | 不认识任何平台 |
| `weixin/` `toutiao/` `channels/` `bilibili/` `douyin/` | 平台 adapter | 代码 | 只认 TOML 与 manifest JSON |
| `automation/` | 发布执行器：浏览器自动投稿（Python 包名 `browser`，选择器 + 流程） | 代码 | 「填表」与「发表」分成两步，见 §4 |
| `review/`、`aiv/review/` | 审校规则、逐篇/逐期的记录、抽帧清单 | 规则 + 记录 | 审校结论落在这里 |
| `internal/legacy-index/` | 旧分类树的归档 | 归档 | 不是新内容，别往里加东西 |
| `tests/` | 根级站点契约测试（进 `site-guard.yml`） | 守卫 | 改了结构要跑 |
| `source/`、`public/` | Hexo 源与构建产物 | **产物** | CI 现生成，别碰、别提交 |
| `aiv/build/`、`aiv/out/` | 视频片段与成片 | **产物** | 本机生成，别提交 |

---

## 2. 数据契约：改哪个字段就去哪个文件

| 契约 | 文件 | 生产者 | 消费者 | 什么时候改 |
| --- | --- | --- | --- | --- |
| 内容 front matter | `docs/**` 的 front matter | 作者 | sync-hexo → Hexo → 各 adapter | 写文章时 |
| 赛道规则 | `data/learning-path.json` | 人写 | `tools/build-learning-path.py` → `/learning/` | 增删赛道或阶段 |
| 成长路线分期 | `data/journey.json` | 人写 | `tools/build-journey.py` → `/journey/` | 调整期的顺序或归属 |
| 文章首次提交日期 | `data/date-overrides.json` | 人写 | 生成器算年份与起步文章 | 新增文章 |
| 平台能力 | `publish/capabilities/<id>.toml` | 手写（对着平台文档复核） | publishkit + adapter | 平台规则变了 |
| 发布清单 manifest | JSON（内存 / 落盘） | publishkit | adapter | 由 publishkit 生成，不手写 |
| 视觉分镜契约 | `aiv/contracts/<EP>.json` | 作者 | pyv 渲染引擎 | 一期的画面文案与数字 |
| 发布元数据 | `aiv/publish/<EP>.json` | 手写 | `python3 -m pyv.cli publish check` + adapter | 标题、简介、话题、分区 |
| 主题白名单 | `weixin/topics.json` | 人写 | `weixin/wechat/topic.py` + `dedup` | 公众号发哪些主题 |
| 发布结果快照 | `publish/outbox/<content>__<platform>.json` | adapter | 幂等判定 + 站点发布索引 | 发布后自动产生 |
| 调度状态 | `publish/schedule.json` | 调度层 | 调度层（周键幂等） | 跑调度后自动产生 |

**front matter 的字段与长度上限**（实现见 `publish/publishkit/contract.py`，规格见 `publish/spec/00-架构设计.md` §4）：

| 字段 | 上限 | 说明 |
| --- | --- | --- |
| `title` | 80 | 文章标题 |
| `short_title` | 32 | 短标题 |
| `tldr` | 120 | 摘要框文案 |
| `description` | 150 | 站点 meta description、列表页摘要 |
| `platforms` | — | 列表。**不写就不进任何平台的发布候选集** |
| `kind` | — | `post` 或 `video` |
| `publish_on`、`difficulty`、`cover`、`reprintPolicy` | — | 其余透传字段 |

---

## 3. 命令面

命令的完整参数看各自的 `--help`。这一节给的是「什么时候跑、跑成功长什么样」。

### 3.1 站点

```bash
npm run sync      # docs → source：内容编译 + 赛道页 + 成长路线页 + 知识树 + 视频页 + 发布索引
npm run build     # hexo generate + 建搜索索引：构建站点到 public/
npm run server    # 本地预览
```

`npm run sync` 会依次跑 `tools/sync-hexo.py`、`tools/build-video-pages.py`、`tools/build-learning-path.py`、`tools/build-journey.py`、`tools/build-knowledge.py runtime`、`tools/build-knowledge.py pages`、`tools/build-publish-index.py`。**改了 `docs/` 或 `data/` 就要跑一次**，否则 `source/` 与页面停留在上一版。

### 3.2 内容契约闸门

```bash
python3 tools/sync-hexo.py                  # 先产出内容单元
python3 tools/check-content-contract.py    # 校验全部内容单元
python3 tools/check-content-contract.py docs/   # 直接校验母稿
```

退出码：**0 = 无违规；1 = 有违规（CI 失败）；2 = 用法或环境错**（例如没先跑 sync，目录不存在）。改完文章必跑——内容契约这一层只有这一道闸门。

### 3.2.1 链接闸门

```bash
python3 tools/check-internal-links.py --docs-only   # 只查母稿侧
python3 tools/check-internal-links.py               # 两边都查（产物侧要先 npm run build）
```

母稿侧断一条就退出码 1，`tests/test_internal_links.py` 也会红（它把「母稿侧零断链」钉住了）。
产物侧扫的是 `public/` —— 它可能是**上一版**产物（改了 `docs/` 没重跑）。尺子把产物侧的断链分两堆：**母稿里还在用**的（要修的缺陷）与**母稿里已无出处**的（多半是上一版，先跑 `npm run sync && npm run build` 再看这批）。判据是**内容**不是时间戳 —— 文件被 `touch` 过、内容没变，不算过期。
尺子只认**渲染出来的链接**：代码块与行内代码里的 markdown 不是链接（`blank_code()` 会抹掉它们），别把它们当死链。

### 3.3 内容结构的两根轴

```bash
python3 tools/build-learning-path.py       # 生成 /learning/ 赛道页
python3 tools/build-journey.py             # 生成 /journey/ 成长路线页
python3 tools/build-journey.py --check     # 只检查：篇数自洽、站内链接无死链
```

两根轴回答两个不同的问题：**赛道**（按学科，「PostgreSQL 该从哪读起」）由 `data/learning-path.json` 驱动；**成长路线**（按顺序，「先学什么」）由 `data/journey.json` 驱动。**13 条赛道在持续更新**，另有 **6 条历史赛道**收在「历史学习路径」下（它们是二级页面，文章一篇没删，只是不再更新）—— 合计 19 条赛道 / 130 个阶段，成长路线主线恰好 **5 期**（`p1`…`p5`）+ 一段选修线（`optional`）。规则：

- 分期只引用现有阶段，**不新增分类**：每个阶段恰好归到一期。
- 顺序来自**首次提交日期**（固化在 `data/date-overrides.json`），生成器按「期包含的阶段」把年份统计出来。
- 篇数是现算的，不写死。

### 3.4 视频（AIV）

```bash
cd aiv/pipeline
make doctor        # 环境自检：这台机器能不能跑出片（先跑这个）
make test          # 全量测试
make EP=<期号> validate      # 校验 storyboard 契约（时间码、字幕宽度、禁止词、字体）
make EP=<期号> align         # 按旁白重新对齐生成时间轴（手工步骤，需要旁白音频）
make EP=<期号> brand         # 套品牌片头/片尾
make EP=<期号> render        # 渲染各场景片段
make EP=<期号> compose       # 拼接 + 混音 + 出片
make EP=<期号> all           # validate → brand → render → compose
make EP=<期号> nobrand       # 无品牌导流版（抖音那档）
make EP=<期号> vertical      # 9:16 竖版（抖音那档）
make EP=<期号> mix-verify    # 成片级混音验收
make EP=<期号> review-text   # 审校·文本层（审要讲什么）
make EP=<期号> review-video  # 审校·成片层（审做出来是什么样）
make EP=<期号> review-frames # 抽帧 + 清单（帧不入库，清单入库）
make persona       # 按《人格规范》检查口播稿
make topics        # 按《选题库》规则检查选题
make bgm           # 按《背景音乐规范》检查曲库台账
```

期号按**主题**命名，不按 EP 序号：`make EP=pg-parallel-decode align`。Makefile 里显式登记了「期号 → 口播稿」的映射，换期忘了换稿会当场报错，而不是静悄悄地拿上一期的稿子出片。

### 3.5 发布与分发

```bash
cd publish && python3 -m publishkit.cli schedule candidates   # 看发布候选集
cd publish && python3 -m publishkit.cli schedule weekly --dry-run
cd publish && python3 -m publishkit.cli schedule status
cd publish && python3 -m publishkit.cli publish <content_id> --platform <id>
```

候选集的唯一依据是母稿 front matter 里的 `platforms`。

公众号草稿箱的四个维护能力（**默认都只出清单，确认真删**）：

```bash
cd weixin && python3 -m wechat.cli dedup            # 查重份 / 孤儿 / 越界
cd weixin && python3 -m wechat.cli dedup --apply    # 真删
cd weixin && python3 -m wechat.cli rebuild-ledger  # 账本丢了，按草稿箱现状重建
python3 weixin/tools/prune-drafts.py                # 清过短 / 重复 / 已不存在的分片
```

浏览器投稿（发布执行器）：

```bash
cd automation && \
python3 -m browser.cli doctor          # 这台机器能不能跑浏览器投稿
python3 -m browser.cli probe           # 打开视频号助手，扫码，dump 页面结构
python3 -m browser.cli prepare <EP>    # 上传 + 填表 + 截图，**不发表**
python3 -m browser.cli submit <EP>     # 上传 + 填表 + 截图 + **确认后发表**
python3 -m browser.cli bilibili-draft <EP>   # 传片 + 填表 + **只存草稿**
```

平台自动化到哪一步（能力声明在 `publish/capabilities/*.toml`）：公众号**自动进草稿箱**，发表由人点（账号无发表接口权限）；头条号、视频号、B 站都是**出包 + 人工发布**。

### 3.6 守卫与测试

```bash
python3 -m pytest tests/ -q                 # 根级站点契约测试（进 site-guard.yml）
python3 -m pytest publish/tests -q          # 发布契约层
python3 -m pytest weixin/tests -q           # 公众号 adapter
cd aiv/pipeline && make test                # 视频线全量（含真的合成出一段成片）
python3 tools/review-check.py docs/         # 审校信号：给改稿排优先级
```

**审校信号**（`tools/review-check.py`）是**改稿的判据**，不是发布闸门。
它只出信号、不下结论，也不参与任何发布判定——发布只看内容契约。
用法是拿它的输出给「先改哪几篇」排优先级，改完的稿子写一份审校记录
到 `review/source-tracks/`（规范见 [review/README.md](review/README.md)）。

CI 的四个工作流各管一段：[`hexo.yml`](.github/workflows/hexo.yml) 构建部署 · [`contracts.yml`](.github/workflows/contracts.yml) 内容契约 + 契约层/头条/公众号测试 · [`aiv-pipeline.yml`](.github/workflows/aiv-pipeline.yml) 在 Ubuntu 上真跑视频线 · [`site-guard.yml`](.github/workflows/site-guard.yml) 根级 `tests/`（**不阻塞部署**，挂了只报注解）。

---

## 4. 硬规矩

违反下面任何一条，都是错的——不是「风格偏好」。

1. **母稿唯一**。内容只改 `docs/`；任何平台产物都能从 `content_id` 重建。别在 `source/` 或 adapter 里改文案。
2. **产物不入库**。`source/`、`public/`、`aiv/build/`、`aiv/out/`、抽帧图片都不提交。要交的是规范、契约、台账、代码。
3. **别拿产物当断言依据**。守卫和测试的每个路径都必须是**入库的事实**——`source/` 与 `public/` 被 gitignore，在干净检出上不存在，拿它们当依据就会「主工作区绿、干净检出红」。
4. **契约层与平台层互不 import**。平台层不 import 契约层，契约层不 import 平台层。唯一接缝是同一份 TOML 与同一份 manifest JSON。
5. **能力即数据**。平台限额与自动化档位写在 `publish/capabilities/*.toml`，不写在 Python 里。
6. **不静默成功**。发布结果必须是**被显式确认过**的成功；幂等键落在 `publish/outbox/` 与 `publish/schedule.json`。发重了远比发慢了糟。
7. **主题配置改 `_config.matery.yml`**。不要改 `themes/matery/_config.yml`（那是主题自带的）。
8. **草稿箱默认只出清单**。`dedup`、`prune-drafts.py` 不加 `--apply` 就只报告；确认真删再加。
9. **不装定时任务**。`publish/deploy/` 里的 cron / launchd 模板是**模板**，不要安装、也不要注册任何定时任务；批量与发布由人手动触发。
10. **每个 commit 自包含**。一个 commit 必须在「只含该 commit 内容的干净检出」上独立跑通全部测试，不能引用后续 commit 才引入的文件。提交后到隔离 worktree 里再验一遍。
11. **退役的框架词不许回流**（守卫 `tests/test_terminology.py`，替代词见该文件与 [README.md](README.md) §2.4）。退役词连这份接口文档都不许出现。
12. **历史赛道不进首页，但也不许消失**。`history.tracks` 里的赛道不出现在首页卡片上，但它们的文章照样归类、`/learning/<id>/` 页面照旧存在、归档页的配色照旧有。搬进历史不等于删。
13. **新增赛道默认排在 `nginx` 之后**（即 `nginx` 与 `ai-tools` 之间），**除非另有说明**。当前次序是：**llm-dev（大模型开发）→ gpu-systems（算力与系统 · GPU 编程）→ postgresql → pgvector → linux-kernel（Linux 源码）→ ceph → dpdk → spdk → redis → nginx → vllm（vLLM 源码内核）→ ai-tools（AI 与工具）→ platform-meta（平台元数据）**。规矩有四条：① `llm-dev`（大模型开发）**排最前** —— 读者多半是从大模型这条线进站的，先给能直接用的那条；② `gpu-systems`（GPU 编程）**紧跟 `llm-dev`** —— 它是 `llm-dev` 的**地基**（为什么 vLLM 快、为什么一张 24 GB 卡能塞下 7B 模型），先应用后底层，同一条 AI 主题连着读下来不用跳转；③ 其余赛道按**先难后易、内核在前**排 —— 源码内核类（`postgresql` / `pgvector` / `linux-kernel` / `ceph` / `dpdk` / `spdk` / `redis` / `nginx`）聚在前半段，`pgvector` 紧跟 `postgresql`（内核在前、扩展在后），`spdk` 紧跟 `dpdk`（同一类「用户态接管机器」的源码内核线，挨着读顺畅）；④ `ai-tools` 与 `platform-meta` 是**周边/工具型**赛道（讲怎么用工具、怎么造这个站本身），**永远压在最后**。次序写在 `data/learning-path.json` 的 `tracks` 数组里 —— 那个数组的次序就是首页赛道卡片与 `/learning/` 总览页的渲染次序，动它就是动页面。**已用过的例外**：`spdk`（SPDK 源码内核，2026-12-07）排在 `dpdk` 之后，而不是默认的 `nginx` 之后。
14. **审校是改稿，不是发版流程**。`review/` 服务的是「把现有文章改得更像人写的」：规范、机器信号、逐篇记录与改稿。**它不参与发布判定**——发布只看内容契约。审校记录不是上线的许可证，改好的正文才是。

---

## 5. 任务配方

### 5.1 写一篇新文章

1. **落位**：`docs/source-tracks/<赛道>/<阶段>/<slug>/index.md` 或 `<子目录>/<NN>-<标题>.md`——**照同赛道已有邻居的写法**，两种形态都在用。
2. **front matter**：只写 `description`（≤ 150 字）；标题是正文第一个 H1。
3. **H1 之后**紧跟「编写人 / 编写内容 / 编写时间」三列表——「编写内容」写清这篇讲什么、依据是什么、什么时候核验过。
4. **要进发布候选集**就在 front matter 写 `platforms:` 列表；不写就不进任何平台。
5. **固化日期**：把首次提交日期写进 `data/date-overrides.json`。
6. **自检**（写完自己过一遍，不是审批）——判据见 [review/README.md](review/README.md) 的「读者友好度」一节：
   - 主旨一句话说得清吗？（就是记录模板里的「一句话定位」与「核心判断」）
   - 术语先解释后使用了吗？台阶之间的跨度合不合适？
   - 结尾把读者送到下一篇了吗？
   - 机器信号跑一遍 `python3 tools/review-check.py <文章>`：命中 `AIF-06`（加粗过密）或 `SEQ-01`（说了「下一篇」却没给链接）就改掉。
7. **收尾**：`npm run sync` → `python3 tools/check-content-contract.py` → `python3 -m pytest tests/ -q`。

#### 新文章的骨架

按这个形状写，审校时「主旨明确」「引出下一篇」两条就不用返工：

| 段 | 写什么 | 审校时看什么 |
| --- | --- | --- |
| 钩子 | 一个具体场景，或一个反直觉的结论 | 读者第一眼知道这篇跟他有关 |
| 一句话主旨 | 这篇替读者解决什么难题 | `STR-02` 不命中；主旨贯穿各章 |
| 读者起点 | 本文假设你已经知道什么、还不知道什么 | 「循序渐进」 |
| 展开 | 每节一个具体例子；术语先解释后使用 | 「通俗易懂」 |
| 取舍 | 为什么这么做、别的方案为什么没选 | `DEP-04` |
| 结尾 | 可带走的产物 + **把读者送到下一篇** | `STR-03` / `SEQ-01` |

**「送到下一篇」怎么写**：照**同一阶段目录页（`_index.md`）的章节表**——
那张表里链接出现的先后，就是读者应该读的先后。结尾给链接，或者给一句
「理解了这条链，下一篇看 X 就顺下来了」并附上入口。两样都没有，
读者读完就走了（检查器报 `SEQ-02`）。

### 5.2 新增一个阶段（八处接线）

少改一处就会漂移，八处一起改：

1. `data/learning-path.json` —— 赛道里加阶段（`id`、`dir`、`title`、`goal`、`match`）。**先想清楚加在哪一层**：当前赛道放 `tracks`，历史赛道放 `history.tracks`（`history.tracks` 里的赛道不出现在首页，但文章照样归类、照样有 `/learning/<id>/` 页面）。
2. `docs/source-tracks/<赛道>/<新阶段>/_index.md` —— 新建分类页（`title` / `description` / `cascade.categories` / `tags`）。
3. `data/journey.json` —— 把这个阶段**恰好**归到一期。
4. `data/date-overrides.json` —— 新文章的首次提交日期。
5. **阶段数** —— 本文件 §3.3 与 [README.md](README.md) 里写的阶段总数，以及 `tests/test_journey_path.py` 里的字面量，一起改。
6. `review/scope/` 台账 —— 记一笔这次结构变更的范围。
7. `themes/matery/source/css/tech.css` —— 新赛道加一条 `.lane-card--<赛道 id>` 与一条 `.archive-card--<赛道 id>` 配色（改这里，不是 `public/css/my.css`，后者是拷贝；只在**新增赛道**时需要）。
8. **跑测试** —— `python3 tools/build-journey.py --check` 与 `python3 -m pytest tests/ -q`。

**新增赛道**时多三件事：① **落位**（`data/learning-path.json` 的 `tracks` 数组里插在哪 —— 默认插在 `nginx` 之后、`ai-tools` 之前，见 §4 第 13 条）；② 配色（第 7 步）；③ 首页卡片网格的**列数是按卡片数算出来的**，不用手调 —— 生成器自己挑，挑法写在 `tools/build-learning-path.py` 的 `_column_count`。

### 5.3 出一期视频

1. **写契约**：`aiv/contracts/<期号>.json`（画面文案与数字只写这里，版式常量留代码）。
2. **写发布元数据**：`aiv/publish/<期号>.json`，然后 `python3 -m pyv.cli publish check`。
3. **口播稿**：按 [aiv/人格规范.md](aiv/人格规范.md) 写，`make persona` 体检；读音有争议的走 `aiv/voice/scripts/`。
4. **出片**：`make doctor` → `make EP=<期号> align` → `make EP=<期号> all`。
5. **审校**：`make EP=<期号> review-text` → `review-frames` → `review-video`；结论写进 `aiv/review/`（一期一条记录）。
6. **分发**：抖音那两档另出 `nobrand` / `vertical`。

### 5.4 走一次发布

1. **选内容**：母稿 front matter 写 `platforms`。
2. **看候选集**：`cd publish && python3 -m publishkit.cli schedule candidates`。
3. **发布**：`python3 -m publishkit.cli publish <content_id> --platform <id>`；结果快照落 `publish/outbox/`。
4. **人工那一步**：公众号发表、头条上传、视频号与 B 站投稿由人点（`browser.cli submit` 会在点「发表」前停下等确认；B 站用 `bilibili-draft` 只存草稿）。
5. **别装调度**：`publish/deploy/` 的模板不要安装，调度状态文件保持手动更新。

---

## 6. 验证与交付

**最小验证集**（改了什么就选哪几条）：

```bash
npm run sync                                       # 改了 docs/ 或 data/
python3 tools/check-content-contract.py            # 改了 front matter
python3 -m pytest tests/ -q                        # 改了站点结构或根级逻辑
python3 -m pytest publish/tests -q                 # 改了契约层
cd aiv/pipeline && make test                       # 改了视频线
```

**交付前自查**：

- 我说的每条路径都真实存在？（守卫会查死链，但你自己先查一遍更省事）
- 这个 commit 在**只有它自己**的干净检出上测试全绿？（`git worktree add` 到临时目录验一遍）
- 有没有把产物（`source/`、`public/`、`aiv/build/`、抽帧图）带进提交？
- 有没有碰到退役词？
- 守卫会不会报警——**注入一个已知违规试试**，别信「它看着就会红」。

---

## 7. 这个仓库特有的坑

| 坑 | 表现 | 怎么办 |
| --- | --- | --- |
| 改了 `docs/` 没跑 sync | 页面还是旧的，链接指向不存在的文章 | 跑 `npm run sync` |
| 改了 `public/css/my.css` | 下次构建就被覆盖 | 改 `themes/matery/source/css/my.css`；**赛道配色**在 `themes/matery/source/css/tech.css` |
| 在 `docs/` 下建了 `tests/`、`plans/`、`build/`、`frames/` 之类的目录 | 整棵目录被编译层**静默排除**，文章不会出现在站上 | 这些目录名按**目录名**被排除（不按文件名）；工程内部文档放仓库根或 `review/` |
| 母稿里 `platforms` 写成缩进标量 | 这篇**静默**不进候选集 | `platforms:` 下面必须是 `- 平台名` 列表 |
| 跑 `check-content-contract.py` 报「找不到目录」 | 退出码 2 | 先跑 `python3 tools/sync-hexo.py` |
| 在 `docs/` 里加 `_index.md` 当文章 | 它是分类页，不是文章 | 文章用别的文件名 |
| 改了 `themes/matery/_config.yml` | 下次 `patch-theme.py` 或换主题就没了 | 改 `_config.matery.yml` |
| 公众号账本（`out/state.json`）丢了 | 整批文章被当成「没发过」重发一遍 | `python3 -m wechat.cli rebuild-ledger` 按草稿箱现状重建 |

---

## 8. 去哪读细节

| 想知道 | 读 |
| --- | --- |
| 整体架构、模块分层、数据契约速查 | [README.md](README.md) |
| 站点构建链路的操作手册（改文章、改样式、CI 步骤） | [docs/source-tracks/blogging/L2-content/架构.md](docs/source-tracks/blogging/L2-content/架构.md) |
| 内容契约（front matter 字段与格式规则） | [publish/spec/00-架构设计.md](publish/spec/00-架构设计.md) |
| 调度层：候选集、选题规则、周键 | [publish/spec/06-发布计划与调度.md](publish/spec/06-发布计划与调度.md) |
| 视频发布契约、成片预检、切片规则 | [publish/spec/07-视频发布契约.md](publish/spec/07-视频发布契约.md) |
| 期号页、母稿绑定、落地链接 | [publish/spec/08-站点IP骨架.md](publish/spec/08-站点IP骨架.md) |
| 长视频三档（精简 / 进阶 / 完整） | [publish/spec/09-长视频三档.md](publish/spec/09-长视频三档.md) |
| 视频生产线怎么换期 | [aiv/README.md](aiv/README.md) |
| 小象是谁、怎么想、怎么讲 | [aiv/人格规范.md](aiv/人格规范.md) |
| 视频审校规则与抽帧方法 | [aiv/review/README.md](aiv/review/README.md) |
| 博客内容审校的原则 | [review/README.md](review/README.md) |
| 公众号的批量、自动进草稿与三层幂等 | [weixin/docs/05-批量与自动.md](weixin/docs/05-批量与自动.md) |
| 依赖怎么装（按模块分文件） | [requirements/README.md](requirements/README.md) |
| 内容结构的规则表 | [data/learning-path.json](data/learning-path.json) · [data/journey.json](data/journey.json) |
| 内容库总入口 | [docs/source-tracks/_index.md](docs/source-tracks/_index.md) |
