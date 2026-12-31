# agent.md · 给 AI 模型的接口

> **给谁看**：任何要在这个仓库里干活的 AI 模型——能执行命令的 coding agent，和只能读文件的纯 LLM。
>
> **与 [README.md](README.md) 的分工**：README 讲「这个仓库是什么、架构怎么分层」；这份讲「在这里做事要守什么规矩、按什么顺序做、做完怎么证明做对了」。细节不复制 README——要更深的设计意图，读它或 §8 的指针表。
>
> **读法**：能跑命令的 AI 走 §0 → §3 → §4 → §5 → §6；只能读文件的 AI 走 §0 → §1 → §2 → §4 → §5 → §8，§3 按文字理解即可，不必执行。

---

## 0. 三十秒定位

1. **唯一真相是 `docs/`**。站上每篇文章的母稿都在那儿。所有页面都是母稿的派生物。别在别处改内容。
2. **一条产线**：`docs/` 里的 markdown → 编译脚本生成 Hexo 源 → Hexo 渲染 → CI 部署到 growdu.cn。
3. **入库的是事实，产物不入库**。`source/`、`public/` 是本机生成物：别手改、别提交、**别拿它们当断言依据**（干净检出上它们不存在）。
4. **不静默成功**。生成器对「规则表对不上语料」「文章没归类」这类问题**非零退出**，不许悄悄发出一份错的。

---

## 1. 仓库地图

| 路径 | 是什么 | 性质 | AI 该怎么对待 |
| --- | --- | --- | --- |
| `docs/` | 全部内容母稿：文章、系列与合集的 `_index.md`、图片 | **真相** | 改内容只改这里 |
| `data/` | 内容结构的规则表与台账：合集、成长路线、固化日期、重定向、知识树、公众号草稿台账（`data/wechat/drafts/`） | 规则 + 台账 | 改结构改这里，别手写页面；台账由 `tools/upload-wechat-draft.py` / `tools/wechat-ledger.py` 维护 |
| `tools/`、`scripts/` | 内容编译层与校验脚本（`docs/` → Hexo 源） | 代码 | 只读 `docs/`，只写 `source/` |
| `themes/matery/` | 主题：EJS 模板、CSS、静态资源 | 代码 | 主题配置改 `_config.matery.yml`，见 §4 |
| `review/` | 审校规则、逐篇记录、范围台账 | 规则 + 记录 | 审校结论落在这里 |
| `tests/` | 根级站点契约测试（进 `site-guard.yml`） | 守卫 | 改了结构要跑 |
| `source/`、`public/` | Hexo 源与构建产物 | **产物** | CI 现生成，别碰、别提交 |

---

## 2. 数据契约：改哪个字段就去哪个文件

| 契约 | 文件 | 生产者 | 消费者 | 什么时候改 |
| --- | --- | --- | --- | --- |
| 内容 front matter | `docs/**` 的 front matter | 作者 | sync-hexo → Hexo | 写文章时 |
| 合集规则 | `data/learning-path.json` | 人写 | `tools/build-learning-path.py` → `/learning/` | 增删合集或系列 |
| 成长路线分期 | `data/journey.json` | 人写 | `tools/build-journey.py` → `/journey/` | 调整期的顺序或归属 |
| 文章首次提交日期 | `data/date-overrides.json` | 人写 | 生成器算年份与起步文章 | 新增文章 |
| 最近更新补充表 | `data/updates.json` | Git 主线自动识别新合集、系列、文章、实验和实质修订 | `tools/build-updates.py` → `/updates/` 与首页更新条 | 仅补说明、补漏或排除误报（见 `data/README.md`） |
| 阅读量快照 | `data/view-counts.json` | `tools/build-reading-rank.py refresh`（`.github/workflows/reading-rank.yml` 每天刷，commit 后手动 dispatch 部署） | `tools/build-reading-rank.py build` → `/rank/`；构建期**不联网**（vercount 限流 80 次/分钟，全量查询要十几分钟）。快照是每个地址各自的次数；榜单上的**系列/合集次数是聚合值**（系列 = 目录页 + 该系列全部文章；合集 = 目录页 + 该合集全部系列），聚合在渲染时算 | 不手改 |
| 知识树登记 | `data/knowledge/content/documents/<合集>-<系列>.json`、`content/series/<合集>-<系列>.json` | 人写（bootstrap 可派生初版） | `tools/build-knowledge.py` → 系列页与面包屑 | 新增文章或系列 |
| 公众号草稿台账 | `data/wechat/drafts/<账号别名>/<合集>-<系列>.json` | `tools/upload-wechat-draft.py` / `tools/wechat-ledger.py`（隔离自动 commit） | 上传器防重/更新、`tests/test_wechat_ledger.py` | 搬家（`relocate`）或删稿（`forget`）时同步 |

**front matter 的字段与长度上限**（实现见 `tools/sync-hexo.py` 的透传白名单）：

| 字段 | 上限 | 说明 |
| --- | --- | --- |
| `title` | 20 | 文章标题 |
| `short_title` | 32 | 短标题 |
| `tldr` | 120 | 摘要框文案 |
| `description` | 150 | 站点 meta description、列表页摘要 |
| `difficulty`、`cover`、`reprintPolicy`、`kind` | — | 其余透传字段 |

`title` 的**写法**（系列锚点 + 主题、二十字计法、同系列同构）单独成篇：
[文章标题命名规则](docs/source-tracks/platform-meta/L2-content-model/title-naming-rules.md)。

`date` / `categories` / `tags` / `author` 是**推导字段**（机器算，作者写了也会被覆盖；`date` 例外，作者显式写的优先）。

---

## 3. 命令面

命令的完整参数看各自的 `--help`。这一节给的是「什么时候跑、跑成功长什么样」。

### 3.1 站点

```bash
npm run sync      # docs → source：内容编译 + 合集页 + 成长路线页 + 知识树
npm run build:public  # 自动先 sync，再生成、索引和验收（Node 22，先 npm ci）
npm run server    # 本地预览
```

`npm run sync` 会依次跑 `tools/sync-hexo.py`、`tools/build-learning-path.py`、`tools/build-journey.py --check`、`tools/build-journey.py`、`tools/build-knowledge.py runtime`、`tools/build-knowledge.py pages`、`tools/build-updates.py`、`tools/build-reading-rank.py build`、`tools/build-study.py`。**改了 `docs/` 或 `data/` 就要跑一次**，否则 `source/` 与页面停留在上一版。

### 3.2 链接闸门

```bash
python3 tools/check-internal-links.py --docs-only   # 只查母稿侧
python3 tools/check-internal-links.py               # 两边都查（产物侧要先 npm run build）
```

母稿侧断一条就退出码 1，`tests/test_internal_links.py` 也会红（它把「母稿侧零断链」钉住了）。
产物侧扫的是 `public/` —— 它可能是**上一版**产物（改了 `docs/` 没重跑）。尺子把产物侧的断链分两堆：**母稿里还在用**的（要修的缺陷）与**母稿里已无出处**的（多半是上一版，先跑 `npm run build:public` 再看这批）。判据是**内容**不是时间戳 —— 文件被 `touch` 过、内容没变，不算过期。
尺子只认**渲染出来的链接**：代码块与行内代码里的 markdown 不是链接（`blank_code()` 会抹掉它们），别把它们当死链。

### 3.3 内容结构的两根轴

```bash
python3 tools/build-learning-path.py       # 生成 /learning/ 合集页
python3 tools/build-journey.py             # 生成 /journey/ 成长路线页
python3 tools/build-journey.py --check     # 只检查：篇数自洽、站内链接无死链
```

两根轴回答两个不同的问题：**学习路径**（按学科，「PostgreSQL 该从哪读起」，全站内容按「**合集 → 系列 → 文章**」三级组织——2026-12-12 术语定稿：合集＝旧称赛道、系列＝旧称阶段，机器键与 URL 不变）由 `data/learning-path.json` 驱动；**成长路线**（按顺序，「先学什么」）由 `data/journey.json` 驱动。**19 个合集在持续更新**，另有 **6 个历史合集**收在「历史学习路径」下（它们是二级页面，文章一篇没删，只是不再更新）—— 合计 25 个合集 / 156 个系列，成长路线主线恰好 **5 期**（`p1`…`p5`）+ 一段选修线（`optional`）。规则：

- 分期只引用现有系列，**不新增分类**：每个系列恰好归到一期。
- 顺序来自**首次提交日期**（固化在 `data/date-overrides.json`），生成器按「期包含的系列」把年份统计出来。
- 篇数是现算的，不写死。

### 3.4 知识树

```bash
python3 tools/build-knowledge.py runtime     # 面包屑快照（文章页第三级导航）
python3 tools/build-knowledge.py pages       # /learning/<合集>/<系列>/ 系列独立页
python3 tools/build-knowledge.py validate    # 语料全覆盖、引用可解析
python3 tools/build-knowledge.py bootstrap   # 从归类派生初版（保留人工策展字段）
```

语料全覆盖是硬性错误：每篇已归类文章都必须有登记。bootstrap 只在结构变更后跑——它保留 `scope` / `prerequisites` / `related_collections` 等策展字段。

### 3.5 守卫与测试

```bash
python3 -m pytest tests/ -q                 # 根级站点契约测试（进 site-guard.yml）
python3 tools/review-check.py docs/         # 审校信号：给改稿排优先级
```

**审校信号**（`tools/review-check.py`）是**改稿的判据**，不是发布闸门。
它只出信号、不下结论。
用法是拿它的输出给「先改哪几篇」排优先级，改完的稿子写一份审校记录
到 `review/source-tracks/`（规范见 [review/README.md](review/README.md)）。

[`hexo.yml`](.github/workflows/hexo.yml) 先调用 [`site-guard.yml`](.github/workflows/site-guard.yml)；守卫通过后才会分站调用 [`deploy-site.yml`](.github/workflows/deploy-site.yml)。发布前核对[部署手册](.github/DEPLOYMENT.md)。模板直接改 `themes/matery/`，`tools/patch-theme.py` 不再注入模板。

---

## 4. 硬规矩

违反下面任何一条，都是错的——不是「风格偏好」。

1. **母稿唯一**。内容只改 `docs/`；站上的每个页面都能从母稿重建。别在 `source/` 里改文案。
2. **产物不入库**。`source/`、`public/` 都不提交。要交的是文章、规则表、台账、代码。
3. **别拿产物当断言依据**。守卫和测试的每个路径都必须是**入库的事实**——`source/` 与 `public/` 被 gitignore，在干净检出上不存在，拿它们当依据就会「主工作区绿、干净检出红」。
4. **主题配置改 `_config.matery.yml`**。不要改 `themes/matery/_config.yml`（那是主题自带的）。
5. **每个 commit 自包含**。一个 commit 必须在「只含该 commit 内容的干净检出」上独立跑通全部测试，不能引用后续 commit 才引入的文件。提交后到隔离 worktree 里再验一遍。
6. **退役的框架词不许回流**（守卫 `tests/test_terminology.py`，替代词见该文件与 [README.md](README.md) §2.4）。退役词连这份接口文档都不许出现。
7. **历史合集不进首页，但也不许消失**。`history.tracks` 里的合集不出现在首页卡片上，但它们的文章照样归类、`/learning/<id>/` 页面照旧存在、归档页的配色照旧有。搬进历史不等于删。
8. **新增合集默认排在 `nginx` 之后**（即 `nginx` 与 `ai-tools` 之间），**除非另有说明**。当前次序是：**llm-dev（大模型开发）→ gpu-systems（算力与系统 · GPU 编程）→ postgresql → pgvector → linux-kernel（Linux 源码）→ ceph → dpdk → spdk → redis → nginx → algorithms（数据结构与算法）→ logical-replication（PostgreSQL 逻辑复制）→ pytorch（PyTorch 源码内核）→ vllm（vLLM 源码内核）→ ai-tools（AI 与工具）→ platform-meta（平台元数据）→ reflections（人生感悟）**。规矩有五条：① `llm-dev`（大模型开发）**排最前** —— 读者多半是从大模型这条线进站的，先给能直接用的那条；② `gpu-systems`（GPU 编程）**紧跟 `llm-dev`** —— 它是 `llm-dev` 的**地基**（为什么 vLLM 快、为什么一张 24 GB 卡能塞下 7B 模型），先应用后底层，同一条 AI 主题连着读下来不用跳转；③ 其余合集按**先难后易、内核在前**排 —— 源码内核类（`postgresql` / `pgvector` / `linux-kernel` / `ceph` / `dpdk` / `spdk` / `redis` / `nginx`）聚在前半段，`pgvector` 紧跟 `postgresql`（内核在前、扩展在后），`spdk` 紧跟 `dpdk`（同一类「用户态接管机器」的源码内核线，挨着读顺畅）；④ `ai-tools` 与 `platform-meta` 是**周边/工具型**合集（讲怎么用工具、怎么造这个站本身），**永远压在最后**；⑤ `reflections`（人生感悟）是**非技术线**，排**全场最末**（`platform-meta` 之后）—— 个人线不打断技术合集的阅读流，放在所有技术内容之后，感兴趣的人自然会翻到（2026-12-22 起，次序第一条例外）。次序写在 `data/learning-path.json` 的 `tracks` 数组里 —— 那个数组的次序就是首页合集卡片与 `/learning/` 总览页的渲染次序，动它就是动页面。**已用过的例外**：`spdk`（SPDK 源码内核，2026-12-07）排在 `dpdk` 之后，而不是默认的 `nginx` 之后；`reflections`（人生感悟，2026-12-22）排全场最末。
9. **审校是改稿，不是发版流程**。`review/` 服务的是「把现有文章改得更像人写的」：规范、机器信号、逐篇记录与改稿。审校记录不是上线的许可证，改好的正文才是。
10. **一天写多篇时，第二篇起必须换一副形状**。批量产出的稿子长得一模一样，读者一眼就看出来了——形状复读比内容水更明显。**换形状**指这几处至少换一处：开头怎么起（场景 / 反直觉结论 / 从一个具体问题切入）、章节切法、证据的呈现方式（代码块 / 表格 / 时间线 / 逐条对照）、收尾怎么落（产物 / 对照表 / 一句判断 / 下一站）。**同一系列里超过一半的文章用同一个骨架件（"一句话主旨""读者起点"这类开头件、"结尾""动手""取舍"这类章节名）**，检查器报 `SKELETON-01`。**证据也要换**：技术文挂源码锚点却没有一个代码块，报 `EVID-01`；散文长文里几乎找不到一句能核实的事实（日期、数字、路径、命令），同样报 `EVID-01`。**赞美不能替代事实**：一段在夸人却同段没有任何凭据，报 `PRAISE-01`。
11. **源码深稿有量化底线，锚点不等于证据**（2026-12-23 立。起因是 L22 测试系列：六篇一天连产，落库版每篇 74–146 行、0 张图、0–4 个代码块——锚点全齐、禁词干净、既有检查全绿，但读者要的流程图、源码原文、完整走场一样都不在。教训：引用闸门只验「锚点存在」，不验「读者看得见证据」，而图、代码块、体量三样当时没有任何守卫）。挂源码锚点 ≥10 处的文章按**深稿**对待，必须同时满足三条：① **主证据贴源码块**——正文内联**只写 `文件:符号`，不写行号**（2026-12-30 定：代码已经贴在文章里，函数名、变量名就在眼前，行号是多余的；闸门核「文件在不在、符号在不在文件里」），每段至多一两处；关键路径的函数、spec、剧本要摘原文成代码块，**块首注释标 `文件:行号`**（逐字核对靠它）；② **流程与机制类 ≥3 张 mermaid**（链路图 / 时序图 / 状态图，画结构不画修辞）；③ **体量对照同系列最近的深稿**——新稿行数不到其一半时，在编写记录里写明这篇为什么就该短。节奏上 **深稿一天至多一篇**；同一天确要多篇落库时，每篇仍须单独过这三条，不许以「批量」为由共用一轮检查。写完自查三样：图数、代码块数、与同系列最近深稿的体量比——这三样暂无检查器，靠人工过一遍。
12. **文章只留最终内容，不写编写过程与开发过程**（2026-12-31 立。起因是 ceph 总入口文里的「**进度**：16 章全部写完（01…16）」——读者要的是这条线讲了什么，不是作者写到了第几章）。正文里不许出现三类东西：① **编写进度**（「N 章全部写完」「01、02 已写完」「尚未写」「待写」「待补充完善」、表格里的「待补」列、「N 篇必写」）；② **对未写内容的预告**（「下一章就把这些理清楚」）；③ **本仓库自己的内部件**（`data/learning-path.json`、`tests/test_*.py`、「CI 会拦」这类读者看不见的东西 —— 讲别的项目时提它自己的测试文件不算）。**唯一例外是 H1 之后那张「编写人 / 编写内容 / 编写时间」表**（§5.1 第 3 条），它是入库的编写记录，照写不误。守卫 `tests/test_no_process_content.py` 按形状扫这三类，跳过围栏代码块（`platform-meta` 与 `blogging` 讲的就是本仓库自己，目录级豁免；讲别的项目、提它自己测试文件的文章逐文件豁免）；技术义的「进度」（复制进度、checkpoint 进度）、「未完成」（未完成的 fence / 事务）、源码里的 `TODO` 注释都不是过程内容，守卫按形状匹配，不碰它们。

---

## 5. 任务配方

### 5.1 写一篇新文章

1. **落位**：`docs/source-tracks/<合集>/<系列>/<slug>/index.md` 或 `<子目录>/<NN>-<标题>.md`——**照同合集已有邻居的写法**，两种形态都在用。
2. **front matter**：只写 `description`（≤ 150 字）；标题是正文第一个 H1，照[标题命名规则](docs/source-tracks/platform-meta/L2-content-model/title-naming-rules.md)起——系列锚点 + 主题，≤ 20 字，同系列同构。
3. **H1 之后**紧跟「编写人 / 编写内容 / 编写时间」三列表——「编写内容」写清这篇讲什么、依据是什么、什么时候核验过。
4. **登记**：系列目录页 `_index.md` 的文章清单 + `data/knowledge/content/documents/<合集>-<系列>.json`（见 [接线手册](docs/source-tracks/platform-meta/L3-build-pipeline/content-wiring-manual.md)）。
5. **固化日期**：把首次提交日期写进 `data/date-overrides.json`——**必须在提交之后**（新路径没有提交历史，会被钉在 2024-01-01）。
6. **自检**（写完自己过一遍，不是审批）——判据见 [review/README.md](review/README.md) 的「读者友好度」一节：
   - 主旨一句话说得清吗？（就是记录模板里的「一句话定位」与「核心判断」）
   - 术语先解释后使用了吗？台阶之间的跨度合不合适？
   - 结尾把读者送到下一篇了吗？
   - 机器信号跑一遍 `python3 tools/review-check.py <文章>`：命中 `AIF-06`（加粗过密）或 `SEQ-01`（说了「下一篇」却没给链接）就改掉。
   - **这一批里的第二篇起，额外看三样**：`SKELETON-01`（形状复读）、`EVID-01`（证据密度）、`PRAISE-01`（赞美无据）。三条都是 **warn**，是「这里值得看一眼」的提示，不是判决——但同一天写的稿子里出现它们，多半说明形状没换。
   - **门禁**：`AIF-03`（超长段落）、`AIF-06`（加粗过饱和）、`SKELETON-01`、`EVID-01`、`PRAISE-01` 这五条，自 **2026-12-21** 起对**新文章**是硬门禁——`tests/test_new_article_gate.py` 会按 git 添加记录认「新文章」，这五条必须为零，老文章豁免。所以这批稿子提交前，先跑一遍 `python3 -m pytest tests/test_new_article_gate.py -q`，别等 CI 喊。
   - **技术深稿多过三样**（§4 第 11 条）：主证据是否贴成源码块（内联锚点每段 ≤2）、流程/机制类是否 ≥3 张 mermaid、体量对照同系列最近深稿——这三样检查器不报，写完自己数一遍。锚点核查跑 `python3 tools/check-source-citations.py --source <该合集的源码树> --docs <文章所在目录>`，失效引用清零才算完；另跑 `python3 tools/check-source-citations.py --docs <文章所在目录> --audit-inline-lines`，正文里残留的行号引用（含只剩冒号和行号的 `:1184`）也要清零。
7. **收尾**：`npm run sync` → `python3 tools/build-knowledge.py validate` → `python3 -m pytest tests/ -q`。**豁免**：只是给已有合集的已有系列加文档时，这一步整套免跑，写完直接提交（见 §6「验证豁免」）。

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

**「送到下一篇」怎么写**：照**同一系列目录页（`_index.md`）的章节表**——
那张表里链接出现的先后，就是读者应该读的先后。结尾给链接，或者给一句
「理解了这条链，下一篇看 X 就顺下来了」并附上入口。两样都没有，
读者读完就走了（检查器报 `SEQ-02`）。

### 5.2 新增一个系列（八处接线）

少改一处就会漂移，八处一起改：

1. `data/learning-path.json` —— 合集里加系列（`id`、`dir`、`title`、`goal`、`match`）。**先想清楚加在哪一层**：当前合集放 `tracks`，历史合集放 `history.tracks`（`history.tracks` 里的合集不出现在首页，但文章照样归类、照样有 `/learning/<id>/` 页面）。
2. `docs/source-tracks/<合集>/<新系列>/_index.md` —— 新建分类页（`title` / `description` / `cascade.categories` / `tags`）。
3. `data/knowledge/content/` 知识树 —— **新开一个系列**：建 `content/series/<合集>-<系列>.json`，并把系列 id 登进 `content/collections/<合集>.json` 的 `series_order`（结构变更跑一遍 `bootstrap` 也能派生，策展字段保留）；**系列内加子阶段**：进该系列文件的 `stages` 数组。文档登记的 `stage_id` 引用它们，漏了系列页与面包屑就断引用。**合集写了 `series_topics`**（以各合集 JSON 为准）：新系列要补一份 `series_topics.<系列>`（`series_groups` 或 `topic_groups`），往已有系列加文章要往对应主题组 `docs` 里加 `{id, tag}` —— 漏了 `build-knowledge.py pages` 直接报错。
4. `data/journey.json` —— 把这个系列**恰好**归到一期。
5. `data/date-overrides.json` —— 新文章的首次提交日期。
6. **系列数** —— 本文件 §3.3 与 [README.md](README.md) 里写的系列总数，以及 `tests/test_journey_path.py` 里的字面量，一起改。
7. `review/scope/` 台账 —— 记一笔这次结构变更的范围。
8. **跑测试** —— `python3 tools/build-journey.py --check`、`python3 tools/build-knowledge.py validate` 与 `python3 -m pytest tests/ -q`。

**新增合集**时多三件事：① **落位**（`data/learning-path.json` 的 `tracks` 数组里插在哪 —— 默认插在 `nginx` 之后、`ai-tools` 之前，见 §4 第 8 条）；② 配色（`themes/matery/source/css/tech.css` 加一条 `.lane-card--<合集 id>` 与一条 `.archive-card--<合集 id>`；改这里，不是 `public/css/my.css`，后者是拷贝）；③ 首页卡片网格的**列数是按卡片数算出来的**，不用手调 —— 生成器自己挑，挑法写在 `tools/build-learning-path.py` 的 `_column_count`。

---

## 6. 验证与交付

**最小验证集**（改了什么就选哪几条）：

```bash
npm run sync                                       # 改了 docs/ 或 data/
python3 tools/check-internal-links.py --docs-only  # 改了链接或搬了文章
python3 tools/build-journey.py --check             # 改了规则表或日期表
python3 -m pytest tests/ -q                        # 改了站点结构或根级逻辑
```

**验证豁免**：这次提交如果**只是给已有合集的已有系列加文档**——没开新合集或新系列（§5.2 的八处接线没触发）、没碰主题与代码——上面的本地验证整套免跑，写完直接提交。两条边界：① §5.1 第 4–5 步的登记与日期固化**照做**，那属于「写完」，不属于验证；② CI 会先构建再对照知识树，登记漏了会阻塞部署——豁免省的是验证，不是登记。

**交付前自查**：

- 我说的每条路径都真实存在？（守卫会查死链，但你自己先查一遍更省事）
- 这个 commit 在**只有它自己**的干净检出上测试全绿？（`git worktree add` 到临时目录验一遍）
- 有没有把产物（`source/`、`public/`）带进提交？
- 有没有碰到退役词？
- 守卫会不会报警——**注入一个已知违规试试**，别信「它看着就会红」。

---

## 7. 这个仓库特有的坑

| 坑 | 表现 | 怎么办 |
| --- | --- | --- |
| 改了 `docs/` 没跑 sync | 页面还是旧的，链接指向不存在的文章 | 跑 `npm run sync` |
| 改了 `public/css/my.css` | 下次构建就被覆盖 | 改 `themes/matery/source/css/my.css`；**合集配色**在 `themes/matery/source/css/tech.css` |
| 在 `docs/` 下建了 `tests/`、`plans/`、`build/`、`frames/` 之类的目录 | 整棵目录被编译层**静默排除**，文章不会出现在站上 | 这些目录名按**目录名**被排除（不按文件名）；工程内部文档放仓库根或 `review/` |
| 提交之前跑 `capture-dates.py --out` | 新文章没有提交历史，日期被钉在 2024-01-01 | 先 commit，再固化日期，amend 回去 |
| 在 `docs/` 里加 `_index.md` 当文章 | 它是分类页，不是文章 | 文章用别的文件名 |
| 改了 `themes/matery/_config.yml` | 换主题时会被上游默认值覆盖 | 改 `_config.matery.yml` |

---

## 8. 去哪读细节

| 想知道 | 读 |
| --- | --- |
| 整体架构、模块分层、数据契约速查 | [README.md](README.md) |
| 站点构建链路的操作手册（改文章、改样式、CI 步骤） | [docs/source-tracks/blogging/L2-content/架构.md](docs/source-tracks/blogging/L2-content/架构.md) |
| 加文章/加系列/开合集的分步手册 | [docs/source-tracks/platform-meta/L3-build-pipeline/content-wiring-manual.md](docs/source-tracks/platform-meta/L3-build-pipeline/content-wiring-manual.md) |
| front matter 字段与格式规则 | [docs/source-tracks/platform-meta/L2-content-model/content-unit-and-contract.md](docs/source-tracks/platform-meta/L2-content-model/content-unit-and-contract.md) |
| `file:line` 引用怎么被机器核对 | [docs/source-tracks/platform-meta/L3-build-pipeline/source-citation-gate.md](docs/source-tracks/platform-meta/L3-build-pipeline/source-citation-gate.md) |
| 博客内容审校的原则 | [review/README.md](review/README.md) |
| 依赖怎么装 | [requirements/README.md](requirements/README.md) |
| 内容结构的规则表 | [data/learning-path.json](data/learning-path.json) · [data/journey.json](data/journey.json) |
| 内容库总入口 | [docs/source-tracks/_index.md](docs/source-tracks/_index.md) |
