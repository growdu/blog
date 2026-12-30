# data/ JSON 字段与页面应用规则

本文说明仓库 `data/` 下当前 JSON 的职责、字段组织和页面消费方式。这里的规则区分为三类：构建期生成页面的数据、主题直接读取的数据、仅供校验或迁移工具使用的数据。`data/` 不是单一 schema；字段是否有效取决于对应消费者。

## 1. 数据流总览

```mermaid
flowchart TD
  LP[data/learning-path.json] --> LPB[build-learning-path.py]
  Docs[docs 文章 + front matter] --> Sync[sync-hexo.py]
  Dates[data/date-overrides.json] --> Sync
  Redirects[data/redirects.json] --> Sync
  Sync --> Posts[source/_posts]
  LPB --> Posts
  LPB --> LPData[source/_data/learning.json]
  Journey[data/journey.json] --> JB[build-journey.py]
  Dates --> JB
  Posts --> JB
  JB --> JourneyPages[source/journey/**]
  Knowledge[data/knowledge/**] --> KB[build-knowledge.py]
  Posts --> KB
  KB --> Breadcrumb[source/_data/knowledge-breadcrumb.json]
  KB --> SeriesPages[source/learning/**/**]
  Habits[data/habits.json] --> Sync
  Sync --> HabitsSnapshot[source/_data/habits.json]
  LPData --> Theme[Hexo + Matery 模板]
  Breadcrumb --> Theme
  HabitsSnapshot --> Theme
  JourneyPages --> Hexo[hexo generate]
  SeriesPages --> Hexo
  Theme --> Public[public/** 页面]
```

常见维护入口是 `data/README.md`；构建编排见根目录 `package.json`、`.github/workflows/hexo.yml`。下文说明每种数据如何变成页面。

## 2. JSON 文件分层

| 范围 | 文件 | 主要消费者 | 对页面的影响 |
| --- | --- | --- | --- |
| 学习路径规则 | `data/learning-path.json` | `build-learning-path.py`、`build-journey.py`、`build-knowledge.py` | 首页合集卡、`/learning/`、合集页、文章归类与成长路线引用 |
| 成长路线规则 | `data/journey.json` | `build-journey.py` | `/journey/` 总览、每期页面和选修页 |
| 日期与兼容链接 | `data/date-overrides.json`、`data/redirects.json` | `sync-hexo.py`、`build-journey.py` | 文章日期/permalink、旧地址跳转、路线年份统计 |
| 知识树 | `data/knowledge/platform.json`、`content/**` | `build-knowledge.py`、学习路径生成器、主题文章模板 | 合集/系列策展内容、系列页、文章面包屑和上一篇/下一篇 |
| 首页展示数据 | `data/habits.json` | `sync-hexo.py` → 首页习惯模板 | 首页“七个习惯”模块文案、图标与链接 |
| 专题事实快照 | `data/pgvector-opclasses.json` | `tests/test_pgvector_track.py` | 不直接生成页面；校验文章里的算子矩阵是否符合指定版本事实 |
| 辅助分组 | `data/postgresql-substages.json` | PostgreSQL 路径接线工具 | 子阶段分组被合入学习路径规则后参与合集页展示 |
| 兼容/历史清单 | `data/retired-taxonomy-paths.json` | 同步或兼容校验代码 | 标记历史分类路径，避免旧内容与地址处理规则丢失 |
| 迁移台账 | `data/migration/*.json` | 一次性迁移、日期捕获、审校路径迁移工具 | 通常不直接用于当期页面；保证历史路径映射可追溯 |

`data/README.md` 是当前文件职责与维护方式的索引。迁移台账是历史输入，不应被误当成活动站点配置。

## 3. `learning-path.json`：归类规则与学习路径页面

### 3.1 顶层结构

文件包含 `version`、`updated`、`home_stage_limit`、说明性 `note`、当前 `tracks` 和历史合集 `history.tracks`。顶层数组顺序有用户可见意义：当前合集的顺序控制首页卡片和 `/learning/` 总览顺序；合集内部的 `stages` 顺序控制系列展示顺序。

每个合集对象常用字段：

| 字段 | 含义 | 页面/构建用途 |
| --- | --- | --- |
| `id` | 稳定机器标识 | URL `/learning/{id}/`、分类规则、知识树父引用；改动会影响链接 |
| `title` | 展示名称 | 首页、总览、合集页标题 |
| `icon` | Font Awesome 类名 | 合集卡片装饰图标 |
| `summary` | 一句话说明 | 首页/总览简介和合集页介绍 |
| `audience` | 目标读者 | 合集页“适合谁”说明 |
| `goal` | 完成合集后的能力目标 | 合集介绍文案 |
| `track_match` | 文章归属该合集的规则数组 | 先判断合集归属；按顺序匹配 |
| `fallback_stage` | 最后兜底系列 id | 防止规则漏配时程序无法归类；契约要求新增文章必须有明确匹配，兜底应保持空命中 |
| `stages` | 系列定义数组 | 合集页系列列表、导航锚点、文章所属系列 |
| `display_stages` | 可选展示限制 | 仅控制路径页展示哪些系列，不改变实际归类；当前首页另由 `home_stage_limit` 限制卡片内显示数量 |
| `children` | 可选子阶段定义 | 在系列内部细分主题，并将文章分配到子阶段 |

每个系列通常包括 `id`、`dir`、`title`、`goal`、`match`。`id` 是规则引用键（如 `L1`、`L01`），`dir` 对应 `docs/` 系列目录，`title` 和 `goal` 给页面使用，`match` 决定文章落入此系列。

### 3.2 匹配优先级与规则

归类过程先按 `tracks` 顺序选择第一条命中的合集，再按该合集 `stages` 顺序选择第一条命中的系列。规则数组也按顺序短路。已支持的条件包括：

| 规则键 | 含义 |
| --- | --- |
| `path_prefix` | 母稿相对路径以指定字符串开头 |
| `path_exact` | 母稿相对路径完全相同 |
| `path_regex` | 母稿路径匹配正则表达式 |
| `category` | 文章分类等于指定分类 |
| `tag` | 文章标签命中指定值 |
| `title_contains` | 标题包含指定文本 |
| `any` | 子条件至少一个成立 |
| `all` | 所有子条件均成立 |
| `catch_all` | 无条件命中；只适合作为最后兜底 |

```mermaid
flowchart TD
  A[同步后的文章] --> B{按 tracks 顺序检查 track_match}
  B -->|第一条命中| C[选定合集]
  B -->|无命中| X[未归类错误]
  C --> D{按 stages 顺序检查 match}
  D -->|第一条命中| E[选定系列]
  D -->|无命中| F{fallback_stage 有效?}
  F -->|是| G[兜底系列]
  F -->|否| X
  E --> H{children 存在?}
  G --> H
  H -->|是| I[按子阶段规则归类]
  H -->|否| J[形成合集/系列归类]
  I --> J
  J --> K[learning.json + 页面生成]
```

路径型规则适合当前目录镜像式组织：新增文章放入已有系列目录即可自动匹配；新增系列时需增加系列定义和对应目录规则。规则表是归类事实，生成器不应靠模板猜归属。`fallback_stage` 是健壮性兜底，不是省略文章规则的常规方式。

### 3.3 `children` 子阶段字段

子阶段通常有 `id`、`title`、`goal`、`match`，也可以有用于展示的 `articles` 或其他生成器支持字段。它提供系列下面的二级内容分组，文章仍属于父系列；子阶段不会取代合集/系列主归属。PostgreSQL 的细分数据由 `postgresql-substages.json` 辅助维护，并由相关接线工具写入活动规则。

### 3.4 规则到页面的投影

生成器从规则和编译文章生成 `source/_data/learning.json` 作为主题/归档反查数据，并写入学习路径 Markdown 页面供 Hexo 渲染：

- `/learning/`：当前合集总览，顺序沿用 `tracks` 数组；历史合集入口和归档区单独呈现。
- 首页：显示当前合集卡片；卡片链接到 `/learning/{id}/`，系列徽标可链接到合集页中对应锚点。卡片内展示数量受顶层 `home_stage_limit` 限制，更多系列通过展开入口访问。
- `/learning/{id}/`：展示合集介绍、目标读者、目标、系列列表与文章链接。`display_stages` 如存在，仅控制该合集路径页展开范围；它不会删掉文章、改变分类或从反查数据中移除内容。
- 归档/文章模板：用 `learning.json` 将文章 permalink 反查到合集与系列，形成路径入口及相关标签。

页面布局由生成器生成的数据和主题模板共同决定。修改规则可能同时改变首页顺序、链接、锚点或文章分组，不能把它视作纯文案文件。

## 4. `journey.json` 与日期表：成长路线

### 4.1 成长期定义

`journey.json` 顶层包含 `version`、`title`、`subtitle`、`periods`、`optional`。每期对象包含：

| 字段 | 页面效果 |
| --- | --- |
| `id` | 页面路径，如 `/journey/p1/` |
| `title` | 期名及导航标签 |
| `goal` | 这一期的学习目标 |
| `can_do` | 完成后能做什么 |
| `stages` | 引用 `合集 id/系列 id`，从 `learning-path.json` 取标题、文章和链接 |
| `first_read` | 起步文章推荐；每项以母稿相对路径 `path` 标识文章，并以 `why` 解释推荐理由 |

`optional` 使用相似结构，作为选修路线生成独立页面。期内系列引用学习路径的现有系列，不另造分类。生成器根据文章日期计算每期包含范围和年份分布；校验检查系列引用、文章覆盖和链接有效性。

```mermaid
flowchart LR
  A[journey.periods[].stages] --> B[解析合集/系列引用]
  C[learning-path.json] --> B
  D[date-overrides.json] --> E[为文章确定稳定日期]
  F[编译文章 permalink / 标题] --> G[生成路线文章清单]
  B --> G
  E --> G
  G --> H[/journey/ 总览与年份分布]
  G --> I[/journey/p1..p5/ 期页]
  G --> J[/journey/optional/ 选修页]
```

### 4.2 日期覆盖和重定向

`date-overrides.json` 是“母稿相对路径 → 稳定日期字符串”的映射。它在搬迁路径或 Git 历史变化后维持文章日期稳定，并为成长路线年份统计提供固定输入。路径键必须与母稿路径一致；新增文章通常在首次提交后登记其日期。

`redirects.json` 是“旧 URL 路径（可带旧日期段）→ 新文章相对路径”的映射。同步器根据它生成兼容跳转页面，保留外部书签和旧站内链接。日期型旧键即使看起来与新路径重复，也可能因旧 permalink 日期不同而必要，迁移时应保留。

`retired-taxonomy-paths.json` 保存已退役分类路径的历史名称清单，供兼容逻辑识别历史 taxonomy 地址；它不承担当前文章的学习路径归类。

## 5. `knowledge/`：合集、系列和文章的策展数据

知识树以 `platform.json` 描述 schema、路由、枚举、页面呈现和校验策略；内容元数据位于 `content/collections/`、`content/series/`、`content/documents/`。

```mermaid
flowchart TD
  P[platform.json 路由 / 枚举 / 展示契约] --> V[build-knowledge validate]
  C[collections/<id>.json 合集元数据] --> V
  S[series/<collection>-<series>.json 系列元数据] --> V
  D[documents/<collection>-<series>.json 文章登记] --> V
  LP[learning-path.json 分类结果] --> V
  Docs[docs 母稿] --> V
  V -->|通过| Runtime[runtime: 面包屑快照]
  V -->|通过| Pages[pages: 系列独立页]
  C --> CollectionPage[合集页策展段落 / 顺序]
  S --> Pages
  D --> Pages
  Runtime --> PostTemplate[文章面包屑 / 相邻文章]
```

### 5.1 `platform.json`

常用部分：

- `schema_version`：知识数据契约版本。
- `platform`：站点标题、默认语言与时区等全局信息。
- `routes`：合集目录、合集页、系列页的路径模板，以及文章 permalink 的来源约定。
- `enums`：文章状态、文章角色、文档类型、系列阶段类型等可用值。
- `presentation`：首页展示、归档合集隐藏策略、字数/预计阅读时间/面包屑开关、排序字段来源。
- `validation`：是否要求主归属、permalink、排序字段，是否允许跨合集引用，未知父 id 是否失败。

该文件表达知识模型的目标契约；实际页面路由仍受当前生成器实现和兼容阶段约束。字段写入后应确认脚本已消费，不能只根据 `platform.json` 的声明推断页面一定已经实现。

### 5.2 合集元数据 `content/collections/<id>.json`

关键字段包括 `id`、`title`、`subtitle`、`summary`、`scope.includes/excludes`、`audience`、`prerequisites`、`outcomes`、`status`、`series_order`、`recommended_start_series`、`related_collections`、`updated_at`。

- `series_order` 定义合集内系列排序，消费方以它为权威顺序。
- `recommended_start_series` 决定推荐起读系列。
- `scope`、`audience`、`prerequisites`、`outcomes` 提供合集的边界、适读人群、前置知识与学习结果；合集页可将这些策展文字展示出来。
- `status` 可用于标识 active/archived 等生命周期，影响默认列表与历史展示策略。
- `related_collections` 用于关联其他合集。

当前实现中，学习路径生成器会读取合集元数据并用于合集页面策展内容；它仍以 `learning-path.json` 管归类、基础路径标题和兼容 URL。

### 5.3 系列元数据 `content/series/<合集>-<系列>.json`

常见字段：`id`、`collection_id`、`title`、`summary`、`learning_goal`、`order`、`status`，以及可选 `stages`。`order` 决定系列页和相邻系列导航顺序；`learning_goal` 描述该系列学习目的；`status` 控制可见/归档状态。`stages` 细分系列内部子阶段，通常含 `id`、`title`、`order` 等字段，供系列页面文章分组使用。

### 5.4 文章登记 `content/documents/<合集>-<系列>.json`

顶层通常有 `collection_id`、`series_id`、`items`。每个 item 常用字段：

| 字段 | 含义与页面用途 |
| --- | --- |
| `id` | 知识树内部稳定标识 |
| `title` | 展示标题；构建时可与实际文章信息核对 |
| `source` | 对应 `docs/` 母稿路径，作为内容身份引用 |
| `permalink` | 页面地址；用于系列页链接、面包屑和相邻文章导航 |
| `order` | 系列内排序 |
| `role` | `core`、`optional`、`reference` 等，显示为主线/选读/参考分组 |
| `status` | `published`、`draft` 等，草稿通常不会进入公开文章列表 |
| `summary` | 系列页的文章摘要 |
| `stage_id` | 可选子阶段归属，关联系列 `stages` |

### 5.5 页面应用与校验

`build-knowledge.py validate` 检查合集、系列、文章之间的父子引用、排序唯一性、枚举值、permalink、文档登记与母稿语料覆盖。知识树构建分成两个页面产物步骤：

1. `runtime` 写入 `source/_data/knowledge-breadcrumb.json`，键为 rooted permalink，供文章详情模板查到合集、系列、同系列前后文章及面包屑。
2. `pages` 生成 `source/learning/<合集>/<系列>/` 系列独立页面；页面依据登记的 `order` 排文章、按 `role` 分组并显示摘要和跳转。

合集介绍与部分系列列表仍沿用 `/learning/{合集}/` 地址，以兼容已有 URL；知识模型虽描述 `/learning/{合集}/{系列}/`，实际运行时需以当前生成器输出为准。新增文档必须同步登记，缺登记会使覆盖校验失败；登记摘要缺失按当前实现可能是编辑警告。

## 6. 首页习惯 `habits.json`

`sync-hexo.py` 将文件复制到 `source/_data/habits.json`，Hexo 暴露为 `site.data.habits`，由 `themes/matery/layout/_partial/habits.ejs` 渲染。常用结构：

- 顶层 `lead`、`title`：模块眉题与主标题。
- `steps[]`：每个习惯一个步骤，含 `index`、`verb`、`hint`、`href`、`icon`。
- `capstone`：可选布尔标记，添加终章样式。
- `links[]`：展开后显示的快捷链接，每项含 `label`、`href`。

模板负责画列表、折叠面板和链接；文案、顺序、图标和目标地址由 JSON 控制。链接应使用站点可识别的根路径格式，并指向当前有效页面。

## 7. 辅助事实表

### 7.1 `pgvector-opclasses.json`

包含 `meta` 与 `opclasses[]`。`meta` 记录事实来源、版本、commit、核验日期和刷新方法；每个算子记录含 `type`、`name`、`am`、`operator`。它是特定 pgvector 版本的事实快照，不用于站点展示，而由测试逐格对照文章中的能力矩阵，避免文章描述漂移。

### 7.2 `postgresql-substages.json`

包含 `substages` 映射，键为 PostgreSQL 系列 id，值为子阶段数组；子阶段含 `id`、`title`、`articles`。`articles` 是相对所属系列目录的文章路径。它服务 PostgreSQL 规则重接线与页面分组，需通过专用工具写入活动学习路径结构；单独改辅助表不会自动保证页面已更新。

### 7.3 `migration/`

迁移文件记录旧路径到新路径、目录重排、历史学习路径和迁移时文章去向。它们支持迁移、日期保真、审校记录重定位等工具。它们不是页面策展输入；但由于历史校验仍会读，不能随意删除或重写旧映射。

## 8. 字段变更的影响路径

```mermaid
flowchart LR
  A{要改什么?} -->|文章属于哪个合集/系列| LP[learning-path.json match]
  A -->|成长顺序/目标| J[journey.json]
  A -->|合集边界/适读对象/推荐起点| C[knowledge collections]
  A -->|系列目标/系列内排序| S[knowledge series]
  A -->|文章摘要/顺序/主线角色| D[knowledge documents]
  A -->|文章日期| DT[date-overrides.json]
  A -->|旧链接兼容| R[redirects.json]
  A -->|首页习惯文案/链接| H[habits.json]
  LP --> L[学习路径页与分类反查]
  J --> G[成长路线页]
  C --> CP[合集介绍]
  S --> SP[系列页与系列导航]
  D --> SP
  D --> BC[文章面包屑与上一篇/下一篇]
  DT --> G
  DT --> URL[文章日期 permalink]
  R --> Redirect[旧地址跳转页]
  H --> Home[首页习惯区]
```

## 9. 修改与验证建议

| 修改内容 | 需要同步的来源 | 生成/验证 |
| --- | --- | --- |
| 新文章 | `docs/`、目录 `_index.md`、学习路径规则、知识树文档登记、日期覆盖 | `npm run sync`、知识树 `validate`、站内链接检查及相关契约测试 |
| 新系列 | 学习路径 `stages`、系列目录索引、合集 `series_order`、系列 JSON、文章登记、成长路线分期 | `npm run sync`、`build-journey.py --check`、知识树 `validate` |
| 调整合集/系列页面文案 | 相应学习路径字段或 knowledge 元数据字段 | `npm run sync` 后本地预览 |
| 调整首页习惯 | `habits.json` | `npm run sync` 后本地预览首页 |
| 搬迁文章 | 新旧母稿路径、`redirects.json`、日期覆盖、知识树 source/permalink | 日期保真检查、`npm run sync`、链接与知识树校验 |
| 更新外部技术事实矩阵 | `pgvector-opclasses.json` 与对应文章矩阵 | `python3 -m pytest tests/test_pgvector_track.py -q` |

完整新文章和新系列接线步骤见 [agent.md](../agent.md)；文件清单与手改约定见 [data/README.md](../data/README.md)。
