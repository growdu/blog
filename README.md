# growdu · 博客

> 一个仓库，一条产线：`docs/` 里的 markdown → 编译 → Hexo → 静态站。
> 唯一的真相是 `docs/` —— 那里是所有内容的母稿。

本文件是**仓库级总览**：讲清楚整体架构与模块划分。
**给 AI 模型看的是 [`agent.md`](agent.md)**——那份是本仓库的操作契约（在哪
改、跑什么命令、守什么规矩、做完怎么证明），这份是人读的总览。
想改文章、改样式，看 [`docs/source-tracks/blogging/L2-content/架构.md`](docs/source-tracks/blogging/L2-content/架构.md)（站点构建链路，更细）。

---

## 一、整体架构

```text
            ┌───────────────────────────────────────────┐
            │              docs/  (唯一真相)           │
            │   技术文章 · 专题页 · 图片 · 分类 _index.md │
            └───────────────────┬───────────────────────┘
                                │
          ┌─────────────────────┴──────────────────────┐
          │ tools/sync-hexo.py（内容编译层，纯标准库）     │
          │  · 剥首个 H1、重写图片与相对链接              │
          │  · 重建 front matter（推导字段 + 透传白名单）  │
          │  · 路径排除：什么不是文章                     │
          └─────────────────────┬──────────────────────┘
                                │
                     source/_posts/**
                     （内容单元，不入库）
                                │
                        hexo generate
                        + themes/matery
                                │
                                ▼
              public/  →  CI 部署（rsync 主站 + GH Pages 镜像）
```

**入库的是事实，产物不入库**：`source/` 与 `public/` 都在 `.gitignore` 里，
CI 现生成。事实（母稿、规则表、台账、代码）进仓库；能从事实重建的东西不进。

---

## 二、模块划分

### 2.1 全局分层

| 层 | 位置 | 职责 | 允许依赖 |
| --- | --- | --- | --- |
| **内容层** | `docs/` | 母稿、图片、分类元数据 | 无（纯内容） |
| **内容编译层** | `tools/` + `scripts/` | `docs/` → Hexo 源、主题资源同步、校验 | 只读 `docs/`，只写 `source/` |
| **展示层** | `themes/matery/` | EJS 模板、CSS/JS、静态资源 | Hexo 运行时 |
| **审校层** | `review/` | 审校规则、逐篇记录、范围台账 | 只读 `docs/` |

### 2.2 站点构建链

| 模块 | 位置 | 干什么 |
| --- | --- | --- |
| 内容编译 | `tools/sync-hexo.py` | `docs/` → `source/_posts/` + `source/images/`，重建 front matter，生成分类/标签/关于等页面与旧 URL 的重定向页 |
| 合集页 | `tools/build-learning-path.py` | `data/learning-path.json` 的规则表 → `/learning/` 合集页（19 个当前 + 6 个历史） |
| 成长路线 | `tools/build-journey.py` | `data/journey.json` 的分期 → `/journey/` 成长路线页（5 期主线 + 选修） |
| 知识元数据树 | `tools/build-knowledge.py` | `data/knowledge/` 三级树（合集/系列/文档）的引导与校验（`bootstrap` / `validate`），以及两个构建期产物：面包屑快照 + 系列独立页（`runtime` / `pages`） |
| 主题资源 | `tools/patch-theme.py` | 仅同步媒体。模板、样式和脚本直接维护在 `themes/matery/` |
| 实验与学习 | `tools/build-study.py`、`src/blog_builder/` | 按模型与系列登记生成 `/labs/`、`/study/` 和文章推荐 |
| 验收 | `tools/verify-site.py` | 按登记逐页核对正文、实验依赖、挂载点和索引覆盖 |
| 前端依赖 | `tools/copy-vendor.py` | 从 `node_modules/` 复制本地运行库 |
| 内容校验 | `tools/check-markdown.py` / `fix-markdown.py` | front matter、链接、格式校验与修复 |
| 链接闸门 | `tools/check-internal-links.py` | 母稿侧站内断链，断一条退出码 1 |
| 源码引用闸门 | `tools/check-source-citations.py` | 逐条核对文章里的 `file:line` 引用与代码块抄录（内核线合集） |
| 评论初始化 | `tools/init-gitalk-issues.js` | 保留 GitHub Issue 讨论串；页面只提供公开讨论入口 |
| Hexo 扩展 | `scripts/*.js` | filter/helper：mermaid 渲染、HTML 文章处理、智能摘要 |
| 主题 | `themes/matery/` | 站点外观；覆盖配置在根目录 `_config.matery.yml`（**不要改主题自带的 `_config.yml`**） |

配置分工：`_config.yml` 是 Hexo 自身的；`_config.matery.yml` 是对主题的覆盖。

### 2.3 内容结构的两根轴：学习路径（按学科）与成长路线（按顺序）

站上给读者的内容导航有**两根轴**，都不是分类树，回答的是两个不同的问题：

| 轴 | 页面 | 规则表 | 生成器 | 回答什么问题 |
| --- | --- | --- | --- | --- |
| **学习路径**（按学科） | `/learning/` | `data/learning-path.json` | `tools/build-learning-path.py` | 「PostgreSQL 这门课该从哪读起」 |
| **成长路线**（按顺序） | `/journey/` | `data/journey.json` | `tools/build-journey.py` | 「按一条线从头走到尾，先学什么」 |

- **学习路径**：全站内容按「**合集 → 系列 → 文章**」三级组织——**合集**是一门
  学科的入口与边界，**系列**是合集里的一个子模块（`L01` 这类 id），**文章**是
  最小的学习单元。**19 个合集在持续更新**（首页画出来的就是这十九个）+
  **6 个历史合集**收在「历史学习路径」下 —— 合计 25 个合集。
  每个系列写明「读它之前该会什么、读完能做什么、下一篇读哪篇」。
  词汇是 2026-12-12 定稿的：旧称「赛道 / 阶段」一律改说「合集 / 系列」；
  机器键（`tracks` / `stages`）、目录名与 URL 一律不变，带日期的变更记录里
  的旧词按当时事实保留。
- **成长路线**：主线**恰好 5 期**（`p1`…`p5`，顺序就是阅读顺序）+ 一段**选修线**
  （`optional`）。每期写清楚这一期的**目标**（goal）、**学完能干什么**（can_do）
  和**起步文章**（first_read，每期 ≤ 2 篇）。

**当前合集与历史合集**（2026-12-03 起）：

规则表 `data/learning-path.json` 分两层：`tracks` 是当前在更新的合集，
`history.tracks` 是收进历史的那六个。变化只有两处：

1. **首页只画当前合集**。历史内容不再摆在首页上——面板底下留一个入口，
   指向 `/learning/history/`，那六个合集是它的**二级页面**（各自的
   `/learning/<id>/` 地址照旧，老链接不会 404）。
2. **搬家不改规则**。这六个合集当年搬家时，id、系列与匹配规则一个字没改，所以
   每篇文章的归属与 permalink 都不变。分类展平后的匹配顺序变了
   （当前在前、历史在后），归属零变化这件事是**逐篇比对验过的**，不是推的。

**PostgreSQL 复线**（2026-12-03）：`postgresql` 从历史搬回当前合集，排在
`pgvector` 之前 —— 内核在前、扩展在后。历史合集因此从七个变六个。同一段里
还多了一个可选的 `spine` 字段：**这一段的主线文章**。`spine` 与 `match`
分工不同 —— `match` 决定「落在哪一段」，`spine` 只决定「这一段里哪几篇
排在最前面当主线」。渲染时主线单独成节「主线章节」置顶，
其余列在「其它材料」下面，**不改变任何一篇文章的归属**。

**PostgreSQL 主线链与系列页**（2026-12-11/12）：主线按 `data/learning-path.json` 中的 `spine` 串联
（`spine` 每章带 `next` 指针），按**依赖**排不按系列号排，三处刻意偏离都在
合集落地页写明理由；落地页有主线章节总表，各系列页置顶「主线章节」节。
导航的第三级也落地了：`data/knowledge/` 的三级知识元数据树（合集/系列/文档）
驱动**系列独立页**（按子阶段分组、主线标记、「学完能做什么」）与
**文章页面包屑**（指到系列页与上一篇/下一篇）。
元数据树用 `tools/build-knowledge.py validate` 校验，「语料全覆盖」是
硬性错误——每篇已归类文章都必须有登记，少一条测试当场红。

合集页的列数是**按卡片数算出来的**（`tools/build-learning-path.py` 的
`_column_count`），不写死：加一个合集卡片数就变，列数跟着变，且不会出现
「最后一行只剩一张卡」的排法。

三条规矩：

1. **分期只引用现有系列，不新增分类**——每个系列恰好归到一期；系列标题与
   文章清单全部来自规则表，不复制一份（复制就会多一处会漂移的地方）。
2. **顺序不是我拍脑袋定的**：每一篇文章的**首次提交日期**固化在
   `data/date-overrides.json`，生成器按「期包含的系列」把这些文章的年份统计出来。
   于是「这条路的顺序」是**可验证的事实**，不是一句自我介绍。
3. **篇数是现算的**：期页上的篇数由生成器算，不写死——文章是会加的。

入口有两处：菜单里的「学习路径」指向 `/learning/`；首页面板的**标题行**同时给出
两个入口（浏览全部合集 / 重走来时路）。

### 2.4 术语守卫：退役的框架词不许回流

一个框架词退役了，按语义分流换成两个更具体的词：

| 替代词 | 用来说什么 |
| --- | --- |
| **核心机制** | 系统**内部怎么工作**：章节标题、机制枚举、「本质上是 N 个核心机制的实现」 |
| **方法论** | **怎么读**、怎么建立认知、工具怎么工作 |

这不是纯文本活，它牵连**多处**，少改一处就会漂移：

| 位置 | 为什么必须一起改 |
| --- | --- |
| `docs/` 语料 | 站点真正发布的文章 |
| 守卫的豁免清单 | 历史审校记录里的旧词按豁免规则放行，语料与守卫要对得上 |

守卫在 `tests/test_terminology.py`，随 `site-guard.yml` 进 CI。它守的不只是
「语料里没有退役词」，还有几条容易漏的：

1. **两个替代词都得在语料里真实出现过**——不然词表和语料对不上。
2. **规范承诺的收尾栏目名，语料里必须真有人用**——规范说收尾叫「核心机制总结」，
   语料里却没有一篇文章这么叫，那规范就在描述一个不存在的东西。

守卫本身也要会报警：把退役词塞进一段文本，检测函数必须报出来——否则它可能
只是一段永远绿的代码。README 与 agent.md 也在守卫范围内：退役词连总览都不许回流。

### 2.5 审校层

| 模块 | 位置 | 干什么 |
| --- | --- | --- |
| 审校规范 | `review/README.md` | 读者友好度判据、记录模板、批次划分 |
| 机器信号 | `tools/review-check.py` | `AIF-*` / `SEQ-*` / `STR-*` 等 warn 级信号，给改稿排优先级（只出信号，不下结论） |
| 范围台账 | `review/scope/` + `review/INDEX.md` | 哪些篇在审校范围内、各合集分布；`tools/sync-review-scope.py` 按语料实况整表重算 |
| 逐篇记录 | `review/source-tracks/` | 一篇一条：建议、事实待核、状态 |
| 摘要起草 | `tools/draft-descriptions.py` | 从正文起草文章摘要，产出复核表（`--out review/description-drafts.md`，按需再生成） |

**核心规矩**：审校是改稿，不是发版流程。机器信号是**改稿的判据**，
不是发布闸门——发布只看内容本身过了哪些闸门。

---

## 三、关键设计原则

1. **母稿唯一**：站上的每个页面都能从 `docs/` 重建；真相只有一份。
2. **可重放**：构建是纯函数——删掉 `source/` 重跑一遍，结果都一样。
3. **不静默成功**：规则表对不上语料、文章没归类、链接断了，生成器**非零退出**，不许悄悄发出一份错的。
4. **入库的是事实，产物不入库**：`source/`、`public/` 留给 CI；入库的是母稿、规则表、台账、代码。
5. **规范公开，工程内部产物分离**：面向读者的规范在 `docs/` 发一份，工程内部留在 `review/` 与仓库根。

---

## 四、数据契约速查

| 契约 | 文件 | 生产者 | 消费者 |
| --- | --- | --- | --- |
| 内容 front matter | `docs/**` 的 front matter | 作者 | sync-hexo → Hexo |
| 合集/系列规则（学习路径） | `data/learning-path.json` | 人写 | `tools/build-learning-path.py` → `/learning/` |
| 成长路线分期 | `data/journey.json` | 人写 | `tools/build-journey.py` → `/journey/` |
| 首次提交日期 | `data/date-overrides.json` | 人写（`tools/capture-dates.py` 产出） | 生成器算年份与起步文章 |
| 旧地址重定向 | `data/redirects.json`、`data/retired-taxonomy-paths.json` | 人写（搬家时补） | `tools/sync-hexo.py` 写重定向页 |
| 知识树登记 | `data/knowledge/content/{collections,series,documents}/` | 人写（bootstrap 可派生初版） | `tools/build-knowledge.py` → 系列页与面包屑 |

---

## 五、目录速查

| 路径 | 内容 | 是否入库 |
| --- | --- | --- |
| `docs/` | 内容母稿（唯一真相） | ✅ |
| `source/` | Hexo 源（CI 生成） | ❌ 仅 `all/`、`recommended/` 等手写页 |
| `public/` | 构建产物 | ❌ |
| `themes/matery/` | 主题 | ✅ |
| `tools/`、`scripts/` | 构建与校验脚本 | ✅ |
| `data/` | 内容结构的规则表与台账（合集/系列、成长路线、固化日期、重定向、知识树） | ✅ |
| `review/` | 审校规则、逐篇记录、范围台账 | ✅ |
| `requirements/` | 依赖清单 | ✅ |
| `.github/workflows/` | `hexo.yml`（构建部署）、`site-guard.yml`（站点守卫） | ✅ |

**视频线不在本仓**（2026-12-18 起）：出包与上传在 [aiu](https://github.com/growduai/aiu)
仓（上传线），成片渲染在 [aiv](https://github.com/growduai/aiv) 仓（出片线）。
本仓只留**知识体系与母稿树**——视频资产怎么接回知识体系，由 aiu 仓按
`blog.toml` 指过来的地址来守。

---

## 六、常用命令

从完整 Git 检出构建（最近更新使用主线历史）。公开构建应在没有 `public/vip/` 的干净目录执行；若本机之前构建过私有页面，请另开工作区，不要把旧产物混入公开包。

```bash
# 站点
npm ci                # Node 22，按 package-lock.json 安装
npm run build:public  # 包含 sync、主题媒体、依赖、Hexo、搜索和验收
python3 tools/check-mermaid.py --list  # 需 Chrome 或 Chromium；检查 Hexo 输出，不只看母稿
npm run test:labs     # 场景、分支边界、页面交互及本地记录
npm run server        # 本地预览

# 内容结构的两根轴（npm run sync 也会跑，这里是单独调）
python3 tools/build-learning-path.py       # /learning/ 合集页（19 个当前 + 6 个历史）
python3 tools/build-journey.py             # /journey/ 成长路线页（5 期主线 + 选修）
python3 tools/build-journey.py --check     # 只检查：篇数自洽、站内链接无死链

# 知识树
python3 tools/build-knowledge.py validate   # 语料全覆盖、引用可解析
python3 tools/build-knowledge.py bootstrap  # 结构变更后派生初版（保留策展字段）

# 守卫与测试
python3 tools/check-internal-links.py --docs-only   # 母稿侧断链
python3 -m pytest tests/ -q                          # 根级站点契约测试
```

---

## 七、开发环境

依赖清单在 [`requirements/`](requirements/README.md)：

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements/dev.txt
npm ci
```

系统依赖：Node.js 22+（Hexo）、Python 3.11+（构建与测试脚本）。

### CI 闸门

| 工作流 | 干什么 | 触发 |
| --- | --- | --- |
| `hexo.yml` | 先调用站点守卫，成功后分组调度主站与镜像 | master 推送、手动 |
| `site-guard.yml` | 公开构建后用 Chrome 检查成品图表，跑知识树、实验与站点契约测试 | PR、复用调用、手动 |
| `deploy-site.yml` | 配置挂载点，共用 `npm run build:public`；主站 rsync 原子切换，镜像发布到 Pages | 由 `hexo.yml` 调用 |

**上线前**先按[部署手册](.github/DEPLOYMENT.md)完成环境和服务迁移。公开构建不包含私有服务数据，镜像不提供付费内容。部署失败或守卫红灯不能当作上线成功。

根级 `tests/` 里除了站点的形状契约，还有两条**内容契约**：
一是**术语守卫**（§2.4，退役词不许回流），二是**合集页与成长路线页的契约**
（§2.3，每个系列恰好归到一期、主线恰好 5 期、篇数自洽）。

---

## 八、当前状态

| 模块 | 状态 |
| --- | --- |
| 站点构建 | 由站点守卫放行；构建完 rsync 到自建服务器原子切换，GitHub Pages 并行出一份 |
| 内容结构 | 两根轴都已上线：`/learning/` 19 个当前合集 + 6 个历史（`/learning/history/`），`/journey/` 5 期主线 + 选修；顺序从提交记录量出来，不是拍脑袋。第三级也已落地：系列独立页 + 文章页面包屑（知识元数据树 `data/knowledge/`） |
| 审校 | 机器信号 + 范围台账 + 逐篇记录已落地；**术语守卫**（§2.4）守住退役词不回流；**源码引用闸门**把内核线的 `file:line` 引用逐条核过（失效引用清零），体检模式可按合集复检 |
| 计数 | 站点 PV/UV 与文章阅读量由 Vercount（`cn.vercount.one/js`，协议兼容不蒜子的固定 ID）在浏览器端填充，不蒜子已整体退役；阅读榜使用每日更新的 `data/view-counts.json`，站点构建本身不联网抓取 |

> 2026-12-12：仓库里的多平台分发线（公众号 / 头条号 / 视频号 / B 站 / 抖音）、
> AIV 视频生产线与播客线整体退役，本仓库回到纯博客。
> 相关目录、工具与测试已一并移除；站上对应的内容页与功能区块同时下线。

---

## 九、延伸阅读

| 文档 | 内容 |
| --- | --- |
| [`agent.md`](agent.md) | 给 AI 模型的操作契约 |
| [`docs/source-tracks/blogging/L2-content/架构.md`](docs/source-tracks/blogging/L2-content/架构.md) | 站点构建链路的操作手册（改文章、改样式、CI 步骤） |
| [`docs/source-tracks/platform-meta/L3-build-pipeline/content-wiring-manual.md`](docs/source-tracks/platform-meta/L3-build-pipeline/content-wiring-manual.md) | 加文章 / 加系列 / 开合集的接线手册：顺序、暗账与踩过的坑 |
| [`docs/source-tracks/platform-meta/L3-build-pipeline/docs-to-public-pipeline.md`](docs/source-tracks/platform-meta/L3-build-pipeline/docs-to-public-pipeline.md) | 从母稿到页面的工序：`npm run sync` 每步各干什么 |
| [`docs/source-tracks/platform-meta/L3-build-pipeline/source-citation-gate.md`](docs/source-tracks/platform-meta/L3-build-pipeline/source-citation-gate.md) | 源码引用闸门：`file:line` 引用怎么被逐条核对 |
| [`docs/source-tracks/platform-meta/L2-content-model/content-unit-and-contract.md`](docs/source-tracks/platform-meta/L2-content-model/content-unit-and-contract.md) | 内容单元与 front matter 字段表 |
| [`docs/source-tracks/platform-meta/L2-content-model/title-naming-rules.md`](docs/source-tracks/platform-meta/L2-content-model/title-naming-rules.md) | 文章标题命名规则：系列锚点 + 主题、二十字上限、同系列同构 |
| [`review/specs/2026-12-11-growdu-learning-platform-information-architecture.md`](review/specs/2026-12-11-growdu-learning-platform-information-architecture.md) | 三级知识模型的设计：合集 / 系列 / 文档与各 Phase 的边界 |
| [`review/specs/2026-11-27-journey-path-design.md`](review/specs/2026-11-27-journey-path-design.md) | 成长路线的设计：为什么顺序是从提交记录量出来的 |
| [`review/README.md`](review/README.md) | 博客内容审校：规范与机器信号（`tools/review-check.py`） |
| [`requirements/README.md`](requirements/README.md) | 依赖怎么装 |
| [`data/learning-path.json`](data/learning-path.json) · [`data/journey.json`](data/journey.json) | 内容结构的规则表 |
| [`docs/source-tracks/_index.md`](docs/source-tracks/_index.md) | 内容库总入口 |
