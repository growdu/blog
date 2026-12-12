# growdu · 博客与内容生产线

> 一个仓库，三条产线：**技术站点**（growdu.cn）、**品牌视频**（AIV）、**多平台分发**（公众号 / 头条号 / 视频号 / B 站）。
> 共同的底座是 `docs/` —— 那里是所有内容的唯一真相。

本文件是**仓库级总览**：讲清楚整体架构与模块划分。
**给 AI 模型看的是 [`agent.md`](agent.md)**——那份是本仓库的操作契约（在哪
改、跑什么命令、守什么规矩、做完怎么证明），这份是人读的总览。
想改文章、改样式，看 [`docs/source-tracks/blogging/L2-content/架构.md`](docs/source-tracks/blogging/L2-content/架构.md)（站点构建链路，更细）。
想改视频、看契约，看 [`aiv/README.md`](aiv/README.md)。
想改发布逻辑，看 [`publish/spec/00-架构设计.md`](publish/spec/00-架构设计.md) 与
[`publish/spec/06-发布计划与调度.md`](publish/spec/06-发布计划与调度.md)、
[`publish/spec/07-视频发布契约.md`](publish/spec/07-视频发布契约.md)。

---

## 一、整体架构

```text
                        ┌───────────────────────────────────────────┐
                        │              docs/  (唯一真相)           │
                        │   技术文章 · 专题页 · 图片 · 分类 _index.md │
                        └───────────────────┬───────────────────────┘
                                            │
                    ┌───────────────────────┴────────────────────────┐
                    │ tools/sync-hexo.py（内容编译层，纯标准库）        │
                    │  · 剥首个 H1、重写图片与相对链接                │
                    │  · 重建 front matter（推导字段 + 透传白名单）    │
                    │  · 路径排除：什么不是文章                        │
                    └───────────┬───────────────────────┬────────────┘
                                │                       │
                     source/_posts/**          aiv/contracts/*.json
                     （内容单元 content_id）    （视觉分镜契约）
                                │                       │
              ┌─────────────────┴────────┐              │ pyv 渲染引擎
              │ hexo generate            │              │ (cairo + ffmpeg)
              │ + themes/matery          │              ▼
              ▼                          │        storyboard_<EP>.json（产物，不入库）
        public/  →  CI 部署              │              │
        growdu.cn / GH Pages             │        build/<EP>/*.mp4（片段，不入库）
                                         │              │
                                         │              ▼
                                         │        out/<EP>.mp4（成片，不入库）
                                         │              │
                                         └──────┬───────┘
                                                │ publish/publishkit（契约层，平台无关）
                                    ┌───────────┴────────────┐
                                    ▼                        ▼
                     publish/capabilities/*.toml    publish/outbox/*.json
                     （平台能力 = 数据）              （发布结果快照 = 幂等键）
                                    │                        │
                     ┌──────────────┼────────────────────────┘
                     ▼              ▼            ▼            ▼
                  weixin/        toutiao/    channels/    bilibili/
                  （公众号）      （头条号）   （视频号）     （B 站）
                  各自一套 adapter：切片 → 清单 → 出包/API → 人工/自动发布
                                          │
                                          ▼
                                    automation/（发布执行器）
                                    用 Playwright 驱动真实 Chromium，
                                    把发布包填进平台后台
```

### 三条产线的分工

| 产线 | 输入 | 产物 | 事实来源 |
| --- | --- | --- | --- |
| 技术站点 | `docs/` | 静态站 `public/` | `docs/` |
| 品牌视频 AIV | `aiv/contracts/*.json` + 口播稿 + 旁白 | 1920×1080 成片 | 契约 + 规范文档 |
| 多平台分发 | `source/_posts/` 内容单元 + 能力声明 | 草稿 / 出包 / 已发链接 | `docs/`（内容）+ `publish/outbox/`（状态） |

---

## 二、模块划分

### 2.1 全局分层

| 层 | 位置 | 职责 | 允许依赖 |
| --- | --- | --- | --- |
| **内容层** | `docs/` | 母稿、图片、分类元数据 | 无（纯内容） |
| **内容编译层** | `tools/` + `scripts/` | `docs/` → Hexo 源、主题补丁、校验 | 只读 `docs/`，只写 `source/` |
| **展示层** | `themes/matery/` | EJS 模板、CSS/JS、静态资源 | Hexo 运行时 |
| **视频生产层** | `aiv/` | 契约 → 时间轴 → 片段 → 成片 | 只读自己的契约与素材 |
| **审核层** | `review/`、`aiv/review/` | 审校规则、一期一条记录、抽帧清单 | 只读 `docs/`、`aiv/` 的契约与产物 |
| **发布契约层** | `publish/publishkit/` | 内容契约 / 能力模型 / manifest / 调度 | **不认识任何平台** |
| **平台适配层** | `weixin/` `toutiao/` `channels/` `bilibili/` | 平台切片、渲染、出包、发布、状态 | 只认 TOML 与 manifest JSON |
| **发布执行层** | `automation/` | 用 Playwright 驱动真实 Chromium，把发布包填进平台后台 | 只认 manifest JSON，**不 import 任何 adapter** |

**依赖方向是单向的**：平台层不 import 契约层，契约层不 import 平台层。
两边唯一的接缝是**同一份 `capabilities/*.toml`** 与**同一份 manifest JSON**。
这条规矩由 `publish/tests/test_capability_compat.py` 之类的一致性测试守住。

### 2.2 站点构建链

| 模块 | 位置 | 干什么 |
| --- | --- | --- |
| 内容编译 | `tools/sync-hexo.py` | `docs/` → `source/_posts/` + `source/images/`，重建 front matter，生成分类/标签/关于等页面与旧 URL 的重定向页 |
| 赛道页 | `tools/build-learning-path.py` | `data/learning-path.json` 的规则表 → `/learning/` 赛道页（13 条当前 + 6 条历史 / 130 阶段） |
| 成长路线 | `tools/build-journey.py` | `data/journey.json` 的分期 → `/journey/` 成长路线页（5 期主线 + 选修） |
| 知识元数据树 | `tools/build-knowledge.py` | `data/knowledge/` 三级树（合集/系列/文档）的引导与校验（`bootstrap` / `validate`），以及两个构建期产物：面包屑快照 + 系列独立页（`runtime` / `pages`） |
| 发布与播客索引 | `tools/build-publish-index.py`、`build-podcast-index.py`、`build-podcast-feed.py` | `publish/outbox` 发布状态 → 文章页「这篇还发到了」；母稿期号字段 → 期号区块与 `/feed.xml`（旁白 mp3 托管、成片不托管） |
| 主题补丁 | `tools/patch-theme.py` | marker-based 幂等注入：SEO meta、相关文章、PV、OG 卡片等 |
| 素材搬运 | `tools/copy-vendor.py` | logo、打赏图 → 主题 `medias/` |
| 内容校验 | `tools/check-markdown.py` / `fix-markdown.py` | front matter、链接、格式校验与修复 |
| 契约闸门 | `tools/check-content-contract.py` | 按内容契约校验所有内容单元，违规退出码 1（CI 用） |
| CDN 本地化 | `tools/localize-cdn.py` | 把主题的 jsDelivr CDN 换成本地资源（国内访问） |
| 评论初始化 | `tools/init-gitalk-issues.js` | 为新文章预创建 Gitalk issue |
| Hexo 扩展 | `scripts/*.js` | filter/helper：mermaid 渲染、HTML 文章处理、智能摘要 |
| 主题 | `themes/matery/` | 站点外观；覆盖配置在根目录 `_config.matery.yml`（**不要改主题自带的 `_config.yml`**） |

配置分工：`_config.yml` 是 Hexo 自身的；`_config.matery.yml` 是对主题的覆盖。
`source/` 与 `public/` 都在 `.gitignore` 里，CI 现生成。

### 2.3 内容结构的两根轴：赛道（按学科）与成长路线（按顺序）

站上给读者的内容导航有**两根轴**，都不是分类树，回答的是两个不同的问题：

| 轴 | 页面 | 规则表 | 生成器 | 回答什么问题 |
| --- | --- | --- | --- | --- |
| **赛道**（按学科） | `/learning/` | `data/learning-path.json` | `tools/build-learning-path.py` | 「PostgreSQL 这门课该从哪读起」 |
| **成长路线**（按顺序） | `/journey/` | `data/journey.json` | `tools/build-journey.py` | 「按一条线从头走到尾，先学什么」 |

- **赛道**：**13 条在持续更新**（首页画出来的就是这十三条）+ **6 条历史赛道**
  收在「历史学习路径」下 —— 合计 19 条赛道 / 130 个阶段。每个阶段写明「读它之前
  该会什么、读完能做什么、下一篇读哪篇」。
- **成长路线**：主线**恰好 5 期**（`p1`…`p5`，顺序就是阅读顺序）+ 一段**选修线**
  （`optional`）。每期写清楚这一期的**目标**（goal）、**学完能干什么**（can_do）
  和**起步文章**（first_read，每期 ≤ 2 篇）。

**当前赛道与历史学习路径**（2026-12-03 起）：

规则表 `data/learning-path.json` 分两层：`tracks` 是当前在更新的十三条，
`history.tracks` 是收进历史的那六条。变化只有两处：

1. **首页只画当前赛道**。历史内容不再摆在首页上——面板底下留一个入口，
   指向 `/learning/history/`，那六条赛道是它的**二级页面**（各自的
   `/learning/<id>/` 地址照旧，老链接不会 404）。
2. **搬家不改规则**。这六条赛道当年搬家时，id、阶段与匹配规则一个字没改，所以
   每篇文章的归属、permalink 与发布幂等键都不变。分类展平后的匹配顺序变了
   （当前在前、历史在后），归属零变化这件事是**逐篇比对验过的**，不是推的。

**PostgreSQL 复线**（2026-12-03）：`postgresql` 从历史搬回当前赛道，排在
`pgvector` 之前 —— 内核在前、扩展在后。历史赛道因此从七条变六条。同一段里
还多了一个可选的 `spine` 字段：**这一段的主线文章**。`spine` 与 `match`
分工不同 —— `match` 决定「落在哪一段」，`spine` 只决定「这一段里哪几篇
排在最前面当主线」。渲染时主线单独成节「主线章节」置顶，
其余列在「其它材料」下面，**不改变任何一篇文章的归属**。

**PostgreSQL 主线链与系列页**（2026-12-11/12）：主线已扩成 **25 章连续链**
（`spine` 每章带 `next` 指针），按**依赖**排不按阶段号排，三处刻意偏离都在
赛道落地页写明理由；落地页有主线章节总表，各阶段页置顶「主线章节」节。
导航的第三级也落地了：`data/knowledge/` 的三级知识元数据树（合集=赛道、
系列=阶段、文档=文章）驱动**系列独立页**（按子阶段分组、主线标记、
「学完能做什么」）与**文章页面包屑**（指到系列页与上一篇/下一篇）。
元数据树用 `tools/build-knowledge.py validate` 校验，「语料全覆盖」是
硬性错误——每篇已归类文章都必须有登记，少一条测试当场红。

赛道页的列数是**按卡片数算出来的**（`tools/build-learning-path.py` 的
`_column_count`），不写死：加一条赛道卡片数就变，列数跟着变，且不会出现
「最后一行只剩一张卡」的排法。

三条规矩：

1. **分期只引用现有阶段，不新增分类**——130 个阶段每个恰好归到一期；阶段标题与
   文章清单全部来自规则表，不复制一份（复制就会多一处会漂移的地方）。
2. **顺序不是我拍脑袋定的**：每一篇文章的**首次提交日期**固化在
   `data/date-overrides.json`，生成器按「期包含的阶段」把这些文章的年份统计出来。
   于是「这条路的顺序」是**可验证的事实**，不是一句自我介绍。
3. **篇数是现算的**：期页上的篇数由生成器算，不写死——文章是会加的。

入口有两处：菜单里的「学习路径」指向 `/learning/`；首页面板的**标题行**同时给出
两个入口（浏览全部系列 / 重走来时路）。

口径写在页面上：**期页只算 `docs/` 里的文章**——站上另外 6 期视频内容单元住在
`source/_posts/video/` 下，不在 `docs/` 里，也没有提交日期。

### 2.4 术语守卫：退役的框架词不许回流

一个框架词退役了，按语义分流换成两个更具体的词：

| 替代词 | 用来说什么 |
| --- | --- |
| **核心机制** | 系统**内部怎么工作**：章节标题、机制枚举、「本质上是 N 个核心机制的实现」 |
| **方法论** | **怎么读**、怎么建立认知、工具怎么工作 |

这不是纯文本活，它牵连**三处**，少改一处就会漂移：

| 位置 | 为什么必须一起改 |
| --- | --- |
| `docs/` 语料 | 站点真正发布的文章 |
| `aiv/人格规范.md` 正本 | AI 写稿流程照着它写新文章——规范不改，新文章就还会冒出旧词 |
| `aiv/pipeline/pyv/persona.py` 的 `METHOD_WORDS` | 检测器靠这张词表判断「这篇有没有方法论表达」；只改语料不改词表，一篇合规文章会被误报成「全篇没有方法论表达」 |

守卫在 `tests/test_terminology.py`，随 `site-guard.yml` 进 CI。它守的不只是
「语料里没有退役词」，还有三条容易漏的：

1. **两个替代词都得在词表里**——只留一个，另一类文章会被误报。
2. **两个替代词都得在语料里真实出现过**——不然词表和语料又对不上。
3. **规范承诺的收尾栏目名，语料里必须真有人用**——规范说收尾叫「核心机制总结」，
   语料里却没有一篇文章这么叫，那规范就在描述一个不存在的东西。

守卫本身也要会报警：把退役词塞进一段文本，检测函数必须报出来——否则它可能
只是一段永远绿的代码。README 也在守卫范围内：退役词连这份总览都不许回流。

### 2.5 AIV 视频生产线

| 模块 | 位置 | 干什么 |
| --- | --- | --- |
| 视觉分镜契约 | `aiv/contracts/<期>.json` | 一期视频的段落划分、画面文案与数字（**每期只写这里**） |
| 发布元数据 | `aiv/publish/<期>.json` | 每期各平台的标题、简介、话题与分区（`pyv publish check` 体检） |
| 渲染引擎 | `aiv/pipeline/pyv/` | `pyv/cli.py` + `scenes/` + 28 个模块：`align`/`render`/`compose`/`timeline`/`subtitle`/`bgm`/`brand`/`persona`/`topics`/`doctor`/`preflight`/`review`/`layout`/`components`/`fingerprint`… |
| 审核 | `aiv/review/` + `pyv/review.py` | 文本层 `VT-*` 与成片层 `VV-*` 的规则、一期一条记录、抽帧清单 |
| 时间轴 | `storyboard_<EP>.json` | 由旁白对齐算出的产物，**不入库** |
| 场景模板 | `aiv/pipeline/pyv/scenes/*.py` | 位置、尺寸、配色、动效等版式常量 |
| 形象 | `aiv/character/scripts/` | 3D 小象生成、加眼镜、铭牌盖章 |
| 品牌 | `aiv/brand/scripts/` | 片头/片尾渲染与配乐 |
| 音色 | `aiv/voice/scripts/` | 旁白合成、读音验收（多音字） |
| 音乐 | `aiv/music/` | 授权台账（入库）+ 曲库文件（不入库） |
| 规范文档 | `aiv/*.md` | 人格规范、形象与音色规范、背景音乐规范、选题库 |
| 发布副本同步 | `aiv/scripts/sync_publish_docs.py` | 把面向读者的文档同步到 `docs/source-tracks/blogging/L4-video-pipeline/aiv/`（博客发的是副本） |

**核心规矩**：文案与数字进契约，版式常量留代码。
契约少参数 → 渲染前抛 `MissingParam`；契约里的文案不许回流成场景代码里的字面量
（`pipeline/tests/test_contract.py` 盯这条）。

流水线按期号切：`make EP=<期号> align|validate|brand|render|compose`。
`align` 是手工步骤（需要旁白音频），其余可全自动。

同一套还有几档变体与审校命令：

| 命令 | 干什么 |
| --- | --- |
| `make EP=<期号> nobrand` | 无品牌导流版（抖音那一档，去品牌片头/片尾；`NOBADGE=1` 再去铭牌） |
| `make EP=<期号> vertical` | 9:16 竖版画布（抖音那一档，本来就不套品牌片） |
| `make EP=<期号> mix-verify` | 成片级混音验收（稳态 duck 深度、电平差、真峰值） |
| `make EP=<期号> review-text` | 审校·文本层（`VT-*`）：审要讲什么 |
| `make EP=<期号> review-video` | 审校·成片层（`VV-*`）：审做出来是什么样 |
| `make EP=<期号> review-frames` | 抽帧 + 清单：每段两帧 + 关键帧，给人和 Agent 逐帧看画面 |

审校的规则与边界见 [`aiv/review/README.md`](aiv/review/README.md)。

### 2.6 发布契约层（`publish/publishkit/`）

平台无关，只回答「发什么、怎么切、按什么规则触发」，不管「怎么发」。

| 模块 | 职责 |
| --- | --- |
| `contract.py` | 内容契约：母稿 front matter 的字段表与格式规则（扁平 `key: value` + 单层列表） |
| `capability.py` | 能力模型：读 `publish/capabilities/<platform>.toml`，严格校验后交给 adapter |
| `manifest.py` | 发布清单：一个内容单元 × 一个平台的纯数据（可重放、无时间戳、无凭据） |
| `schedule.py` | 调度层：候选集、选题规则、ISO 周键、调度状态文件 |
| `cli.py` | 命令行入口：`schedule weekly/status/candidates`、`publish <content_id> --platform <id>` |

配套资产：

| 路径 | 内容 |
| --- | --- |
| `publish/capabilities/*.toml` | 平台限额与自动化档位（**数据不是代码**，平台规则变了改这里） |
| `publish/outbox/*.json` | 发布结果快照（幂等键 + 站点发布索引的数据源） |
| `publish/schedule.json` | 调度状态，按周键幂等 |
| `publish/spec/*.md` | 契约规格，见下表 |
| `publish/deploy/*.template` | crontab、launchd、GitHub Action 模板 |
| `publish/tests/` | 契约、能力、清单、调度、CLI 的测试 |

契约规格一共五份，各自回答一个不同的问题：

| spec | 回答什么 | 状态 |
| --- | --- | --- |
| [`00-架构设计.md`](publish/spec/00-架构设计.md) | 四份基础契约与展示层扩展点 | 设计已确认（2026-11-11），待实施 |
| [`06-发布计划与调度.md`](publish/spec/06-发布计划与调度.md) | 契约五：何时发、发什么、由谁触发 | **已实施**（2026-11-12），落在 `publish/publishkit/schedule.py` |
| [`07-视频发布契约.md`](publish/spec/07-视频发布契约.md) | 契约六：成片出片之后怎么发到视频号 / B 站 / 抖音 | 设计已确认（2026-11-12），待实施 |
| [`08-站点IP骨架.md`](publish/spec/08-站点IP骨架.md) | 契约七：成片发出去之后，**观众落地的那一页**长什么样——期号页 · 母稿绑定 · 落地链接 | **设计待确认**（2026-11-14，含 3 条待拍板决定） |
| [`09-长视频三档.md`](publish/spec/09-长视频三档.md) | 契约八：把「35 秒讲一个结论」扩成**三档成片** | 设计已确认（2026-11-15），待实施 |

两份新 spec 的关键决定：

- **08 站点 IP 骨架**：落地链接是**契约的一部分，不是文案的一部分**——「完整版见
  growdu.cn」一旦写进 B 站 / 视频号 / 抖音的简介，就是一个**对观众的承诺**，承诺
  必须由机器守住。每期有唯一落地页，URL 由 slug 派生、**不可手写**；母稿页上出现
  期号区块（视频 + 字幕 + 各平台链接 + 本期机制图）。成片本体不在站点托管，
  期号页给 iframe + 外链，不自建播放能力。
- **09 长视频三档**：三档不是三套流程，是**同一份讲稿骨架的三次裁剪**。时长按
  母稿内容调整，不是手填的常数；精简版 ≤ 1 分钟、进阶版 5~10 分钟、完整版 10 分钟
  以上；完整版**读母稿的散文部分全读**（压缩比 ~1:1，真正替代「读文章」）；口播稿
  由 LLM 按母稿出初稿 + 人审校，不全部手写。

### 2.7 平台适配层

五个 adapter **同构布局**，彼此独立：

| 平台 | 目录 | 形态 | 自动化档位 |
| --- | --- | --- | --- |
| 微信公众号 | `weixin/wechat/` | 图文 → 草稿箱（`draft/add`） | 自动生成 + 自动进草稿箱，**发表由人点**（账号无发表接口权限） |
| 今日头条 | `toutiao/toutiao/` | 图文 → 头条版排版包 / 半自动出包 | `manual`（能力声明）：出包 + 人工发（账号未认证，API 权限开不了） |
| 微信视频号 | `channels/channels/` | 视频 → 切片 + 人工发布清单 | `manual`：视频号无普通创作者发布接口 |
| 哔哩哔哩 | `bilibili/bilibili/` | 视频 → 投稿包 + 字幕 | `manual`（`ARC_BASE` 权限开通后可转 `api_publish`） |
| 抖音 | `douyin/douyin/` | 视频 → 投稿包（竖版 + 三封面） | `manual`：出包 + 浏览器自动投稿（`automation/`） |

每个 adapter 的典型模块：`assets.py`（素材）、`contract.py`（平台契约）、
`render.py`/`package.py`（渲染/打包）、`state.py`（状态）、`snapshot.py`（快照）、
`notify.py`（通知）、`cli.py`（命令行），外加 `docs/`（设计与实施计划）与 `tests/`。

公众号线最成熟：`weixin/wechat/` 29 个模块，覆盖 Markdown 解析、封面、标题裁剪、
超长文章拆分、SVG/代码高亮、mermaid、合集与分类、品牌图文，已跑到草稿箱。

#### 草稿箱的四个维护能力

草稿箱是给读者看的目录，不是语料的镜像——所以它得有人替它看着。这四件事
（2026-11-20 ~ 11-23 陆续落地）遵守同一条规矩：**默认只出清单，确认真删**。

| 能力 | 入口 | 干什么 |
| --- | --- | --- |
| **主题白名单** | `weixin/topics.json` + `weixin/wechat/topic.py` | 只有白名单里的文章能进草稿箱。规则写在 JSON 里，代码不留副本；**配置不在就停下来报错**——退回「全发」比停下来糟得多 |
| **查重 / 孤儿 / 越界** | `weixin/wechat/cli.py` 的 `dedup` 子命令 | 草稿箱里的**重份**、**孤儿**（链接指向的文章已不在语料里）、**越界**（认得出是哪一篇、但不在白名单里）。`--apply` 才真删；`--before 日期` 连旧草稿一起清 |
| **账本重建** | `weixin/wechat/cli.py` 的 `rebuild-ledger` 子命令 | `out/state.json` 不入库，丢了就会被当成「没发过」重发一整遍（真发生过：一次多出 357 份重复草稿）。这个命令按草稿箱现状重建账本，`--apply` 才写盘 |
| **草稿清理** | `weixin/tools/prune-drafts.py` | 清过短的、重复的、当前拆法已经不存在的分片。`--max-length` / `--min-length` / `--dup-rule` / `--keep-current-tail` |

认领「草稿箱里这份是哪一篇」靠**两个键**：先查「阅读原文」链接（语料里零重复），
文章搬过家导致链接变了再查**标题**。标题同名认不出是哪一篇时**就不认**——认错了
就是拿别人的草稿改。

---

## 三、关键设计原则

1. **母稿唯一**：任何平台产物都能从 `content_id` 重建；真相只在 `docs/`。
2. **可重放 vs 有状态**：切片与渲染是纯函数，随便重跑；只有「发布」有状态，
   幂等键由 `publish/outbox/` 与 `publish/schedule.json` 承载。
3. **不静默成功**：平台的「成功」必须是**被显式确认过**的成功。发重了比发慢了糟糕得多。
4. **能力即数据**：平台限额与自动化档位在 TOML 里，不在 Python 里。
5. **只有一处接缝**：契约层与 adapter 互不 import，认的是同一份 TOML 与同一份 manifest JSON。
6. **入库的是事实，产物不入库**：音视频、时间轴、成片留在本机；入库的是规范、契约、台账、代码。
7. **规范公开，工程内部产物下线**：面向读者的规范在 `docs/` 发一份，工程内部留在仓库里。

---

## 四、数据契约速查

| 契约 | 文件 | 生产者 | 消费者 |
| --- | --- | --- | --- |
| 内容契约（front matter） | `docs/**` 的 front matter | 作者 | sync-hexo → Hexo → 各 adapter |
| 赛道规则 | `data/learning-path.json` | 人写 | build-learning-path.py → `/learning/` |
| 成长路线分期 | `data/journey.json` | 人写 | build-journey.py → `/journey/` |
| 主题白名单 | `weixin/topics.json` | 人写 | `weixin/wechat/topic.py` + `dedup` |
| 平台能力 | `publish/capabilities/<id>.toml` | 手写（对着平台文档复核） | publishkit + adapter |
| 发布清单 manifest | JSON（内存/落盘） | publishkit | adapter |
| 视觉分镜契约 | `aiv/contracts/<EP>.json` | 作者 | pyv 渲染引擎 |
| 发布元数据 | `aiv/publish/<EP>.json` | 手写 | `pyv publish check` + 各平台 adapter |
| 抽帧清单 | `aiv/review/frames/<EP>/frames.md` | 审核工具 | 审核记录（逐帧复核） |
| 发布结果快照 | `publish/outbox/<content>__<platform>.json` | adapter | 幂等判定 + 站点发布索引 |
| 调度状态 | `publish/schedule.json` | 调度层 | 调度层（周键幂等） |

---

## 五、目录速查

| 路径 | 内容 | 是否入库 |
| --- | --- | --- |
| `docs/` | 内容母稿（唯一真相） | ✅ |
| `source/` | Hexo 源（CI 生成） | ❌ 仅 `all/`、`recommended/` |
| `public/` | 构建产物 | ❌ |
| `themes/matery/` | 主题 | ✅ |
| `tools/`、`scripts/` | 构建与校验脚本 | ✅ |
| `data/` | 内容结构的规则表与台账（赛道、成长路线、固化日期、重定向、退役路径） | ✅ |
| `aiv/` | 视频生产线（规范 + 契约 + 代码） | ✅ 产物除外 |
| `aiv/build/`、`aiv/out/` | 片段与成片 | ❌ |
| `review/`、`aiv/review/` | 审校规则、一期一条记录、抽帧清单 | ✅ 帧除外 |
| `review/plans/`、`review/specs/` | 审校计划与设计文档（内容树重排、成长路线都在这儿） | ✅ |
| `publish/` | 契约层、调度、能力声明、outbox | ✅ |
| `weixin/` `toutiao/` `channels/` `bilibili/` `douyin/` | 平台 adapter | ✅ |
| `requirements/` | 依赖清单（按模块分文件） | ✅ |
| `.github/workflows/` | `hexo.yml`（构建部署）、`contracts.yml`（契约闸门）、`aiv-pipeline.yml`（视频生产线）、`site-guard.yml`（站点守卫） | ✅ |

---

## 六、常用命令

```bash
# 站点
npm run sync          # docs → source：内容编译 + 赛道页 + 成长路线页 + 知识树 + 发布索引
npm run build         # hexo generate + 建搜索索引
npm run server        # 本地预览

# AIV 视频（cd aiv/pipeline）
make test             # 全量测试
make topics           # 选题库规则检查
make persona          # 人格规范检查
make EP=<期号> all    # validate → brand → render → compose
make EP=<期号> mix-verify     # 成片级混音验收
make EP=<期号> review-text    # 审校·文本层（VT-*）
make EP=<期号> review-video   # 审校·成片层（VV-*）
make EP=<期号> review-frames  # 抽帧 + 清单（帧不入库，清单入库）

# 发布调度
cd publish && python3 -m publishkit.cli schedule candidates
cd publish && python3 -m publishkit.cli schedule weekly --dry-run
cd publish && python3 -m publishkit.cli schedule status

# 契约闸门
python3 tools/sync-hexo.py                 # 先产出内容单元
python3 tools/check-content-contract.py   # 校验全部内容单元，违规退出码 1

# 内容结构的两根轴（npm run sync 也会跑，这里是单独调）
python3 tools/build-learning-path.py       # /learning/ 赛道页（13 条当前 + 6 条历史 / 130 阶段）
python3 tools/build-journey.py             # /journey/ 成长路线页（5 期主线 + 选修）
python3 tools/build-journey.py --check     # 只检查：篇数自洽、站内链接无死链

# 公众号草稿箱维护（默认都只出清单，确认真删）
cd weixin && python3 -m wechat.cli dedup             # 查重份 / 孤儿 / 越界
cd weixin && python3 -m wechat.cli dedup --apply     # 真删
cd weixin && python3 -m wechat.cli rebuild-ledger   # 账本丢了，按草稿箱现状重建
python3 weixin/tools/prune-drafts.py                 # 清过短 / 重复的草稿
```

---

## 七、开发环境

依赖清单在 [`requirements/`](requirements/README.md)，**按模块装**：

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements/publish.txt    # 契约层与调度层（零运行时依赖）
pip install -r requirements/weixin.txt     # 公众号 adapter
pip install -r requirements/aiv.txt        # AIV 视频生产线
```

pip 装不了的系统依赖：`ffmpeg` / `ffprobe`（出片与切片）、中文字体（封面与字幕）、
cairo 的头文件（`pycairo`）。

### CI 闸门

| 工作流 | 干什么 | 触发 |
| --- | --- | --- |
| `hexo.yml` | 构建与部署：全链构建（`npm run sync` 的手工影子，步骤顺序被 `tests/test_ci_build_chain.py` 钉住——漏一步不报错，只静默缺一块数据）→ rsync 到自建服务器（时间戳 release 目录 + `--link-dest` 硬链接 + 原子切换 `current` symlink），并行出一份 GitHub Pages 构建 | push 到 master |
| `contracts.yml` | 内容契约 + 契约层 / 头条 / 公众号测试 | push 或 PR 到 master |
| `aiv-pipeline.yml` | 在 Ubuntu 上真跑一遍 AIV：装系统依赖与内置字体，跑全部测试（含真的合成出一段成片） | push / PR 到 master 且动了 `aiv/**` |
| `site-guard.yml` | 根级站点契约测试：部署工作流的形状、文档死链与页内锚点、站点根路径前缀、**术语守卫**、知识元数据树、赛道页与成长路线页的契约 | push 或 PR 到 master |

`contracts.yml` 里的四步：产出内容单元 → 内容契约闸门（违规即失败）→
契约层测试 → 两个 adapter 的测试。视频线（aiv）不在里面：它要 cairo 与
ffmpeg 这套系统依赖，失败模式是「渲染不出片」而不是「契约被破」；
它有自己的 `aiv-pipeline.yml`——在 Linux 上装依赖、装内置字体，跑全部测试，
测试里**真的会合成出一段成片**并按规格核对（逐像素基准那条在 Linux 上会
跳过并说明原因，不是红，也不是假装绿）。

`site-guard.yml` 跑的是根级 `tests/`：这些测试以前只在本机跑，CI 里没有任何
地方执行它们，于是「测试全绿」和「CI 绿」是两件事。它是独立工作流、
独立并发组，**不阻塞 `hexo.yml` 的部署**；但红了它自己会红（exit 1），
失败条目同时报成 `::error::` 注解——不登录也能从 API 看到是哪条挂了。

根级 `tests/` 里除了站点的形状契约，还有两条**内容契约**：
一是**术语守卫**（§2.4，退役词不许回流），二是**赛道页与成长路线页的契约**
（§2.3，130 个阶段每个恰好归到一期、主线恰好 5 期、篇数自洽）。

### 给一篇文章声明发布平台

发布候选集的**唯一依据**是母稿 front matter 里的 `platforms`：

```yaml
---
platforms:
  - toutiao
  - wechat
---
```

不写 `platforms` 的文章不进任何平台的候选集——这是内容契约 §4.1 的规定，
不是调度器的默认行为。声明之后：

```bash
cd publish && python3 -m publishkit.cli schedule candidates   # 看候选集
cd publish && python3 -m publishkit.cli schedule weekly --dry-run
```

---

## 八、当前状态

| 模块 | 状态 |
| --- | --- |
| 站点构建 | 成熟，CI 全自动（2~3 分钟）；构建完 rsync 到自建服务器原子切换，GitHub Pages 并行出一份 |
| 内容契约 | 闸门已进 CI（`contracts.yml`）；776 个内容单元 0 违规 |
| 内容结构 | 两根轴都已上线：`/learning/` 13 条当前赛道 + 6 条历史（`/learning/history/`）、130 阶段，`/journey/` 5 期主线 + 选修；顺序从提交记录量出来，不是拍脑袋。第三级也已落地：系列独立页 + 文章页面包屑（知识元数据树 `data/knowledge/`）；postgresql 主线 25 章 |
| 公众号 | 已实现到**草稿箱**；发表接口无权限（`48001`），自动化边界 = 自动进草稿箱；**已进契约层**（能力声明 + outbox 幂等键）；草稿箱维护四件套（主题白名单 / `dedup` / `rebuild-ledger` / `prune`）已就位 |
| 头条号 | 出包可用；账号未认证，API 权限开不了，走「出包 + 人工发」 |
| 视频号 / B 站 | 出包 + 人工发布清单；B 站 `ARC_BASE` 未开通 |
| AIV | 六期已出片（EP01~EP06）；契约化流程稳定；抖音那两档（无品牌 / 竖版）已就位 |
| 审校 | 文档侧（`review/`）与视频侧（`aiv/review/`）两套机制都落地了；另有**术语守卫**（§2.4）守住退役词不回流；**源码引用闸门**把全语料的 `file:line` 引用逐条核过一遍（失效引用清零），体检模式可按赛道复检；视频侧六期文本层跑完，成片层只有本机有成片的 EP06 跑过 |
| 发布调度 | 契约层与 CLI 已落地，周键幂等已接上；候选集由母稿 `platforms` 决定 |

**平台与契约层的关系**（四个平台，两个档位）：

| 平台 | 能力声明 | 幂等键写在哪 | 自动化停在哪 |
| --- | --- | --- | --- |
| 公众号 | `wechat.toml` | `publish/outbox/`（入库） | 草稿箱（人工发表） |
| 头条号 | `toutiao.toml` | `publish/outbox/`（入库） | 出包（人工上传） |
| 视频号 | `channels.toml` | `publish/outbox/`（入库） | 出包 + 人工发布清单 |
| B 站 | `bilibili.toml` | `publish/outbox/`（入库） | 投稿包（`ARC_BASE` 未开通） |

**还没就绪的三处**（详见各 spec 的「待验证项」）：

1. 站点**还看不到视频**：video widget 关着（`_config.matery.yml` 里 `video: enable: false`）、
   菜单无视频入口。outbox 已经汇总进 `publish_index`（含 6 期视频），剩下的两步是
   [契约七](publish/spec/08-站点IP骨架.md) 的事——它还在等 3 条决定拍板。
2. 调度器**从未真正跑过**：`publish/deploy/` 里的 cron / launchd 模板还没安装，
   `publish/schedule.json` 仍是空的。
3. **视频审校还没闭环**：六期的文本层信号已出，成片层只有本机有成片的 EP06 跑过；
   「改稿 → 重出片 → 复审成片层」这一圈还没走完（见 `aiv/review/INDEX.md` 的批次表）。

---

## 九、延伸阅读

| 文档 | 内容 |
| --- | --- |
| [`docs/source-tracks/blogging/L2-content/架构.md`](docs/source-tracks/blogging/L2-content/架构.md) | 站点构建链路的操作手册（改文章、改样式、CI 步骤） |
| [`docs/source-tracks/platform-meta/L3-build-pipeline/content-wiring-manual.md`](docs/source-tracks/platform-meta/L3-build-pipeline/content-wiring-manual.md) | 加文章 / 加阶段 / 开赛道的接线手册：顺序、暗账与踩过的坑 |
| [`docs/source-tracks/platform-meta/L3-build-pipeline/docs-to-public-pipeline.md`](docs/source-tracks/platform-meta/L3-build-pipeline/docs-to-public-pipeline.md) | 从母稿到页面的五道工序：`npm run sync` 每步各干什么 |
| [`docs/source-tracks/platform-meta/L3-build-pipeline/source-citation-gate.md`](docs/source-tracks/platform-meta/L3-build-pipeline/source-citation-gate.md) | 源码引用闸门：`file:line` 引用怎么被逐条核对 |
| [`review/specs/2026-12-11-growdu-learning-platform-information-architecture.md`](review/specs/2026-12-11-growdu-learning-platform-information-architecture.md) | 三级知识模型的设计：合集 / 系列 / 文档与各 Phase 的边界 |
| [`publish/spec/00-架构设计.md`](publish/spec/00-架构设计.md) | 多平台发布架构：内容契约 · 能力模型 · 清单 · 幂等 · 展示扩展点 |
| [`publish/spec/06-发布计划与调度.md`](publish/spec/06-发布计划与调度.md) | 调度层：候选集、选题规则、周键、触发器、失败与重试 |
| [`publish/spec/07-视频发布契约.md`](publish/spec/07-视频发布契约.md) | 视频发布：视频单元、成片预检、切片规则、状态机 |
| [`publish/spec/08-站点IP骨架.md`](publish/spec/08-站点IP骨架.md) | 契约七：期号页 · 母稿绑定 · 落地链接——观众落地的那一页 |
| [`publish/spec/09-长视频三档.md`](publish/spec/09-长视频三档.md) | 契约八：长视频三档（精简 / 进阶 / 完整） |
| [`review/specs/2026-11-27-journey-path-design.md`](review/specs/2026-11-27-journey-path-design.md) | 成长路线的设计：为什么顺序是从提交记录量出来的 |
| [`weixin/docs/05-批量与自动.md`](weixin/docs/05-批量与自动.md) | 公众号的批量、自动进草稿与三层幂等 |
| [`aiv/README.md`](aiv/README.md) | 视频生产线说明与换期流程 |
| [`aiv/review/README.md`](aiv/review/README.md) | 视频审校：文本层 `VT-*` 与成片层 `VV-*`、抽帧方法、一期一条记录 |
| [`review/README.md`](review/README.md) | 博客内容审校：文档侧的同构机制（`tools/review-check.py`） |
| [`aiv/人格规范.md`](aiv/%E4%BA%BA%E6%A0%BC%E8%A7%84%E8%8C%83.md) | 小象是谁、怎么想、怎么讲（9 条可机检规则） |
| `weixin/docs/`、`toutiao/docs/`、`channels/docs/`、`bilibili/docs/` | 各平台 adapter 的设计与实施计划 |
