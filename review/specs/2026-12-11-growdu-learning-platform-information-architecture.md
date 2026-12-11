# growdu.cn 专业技术学习平台整体设计

日期：2026-12-11  
状态：总体设计，供分阶段实施  
目标：以「合集 → 系列 → 文档」三级知识结构，建设一个可信、可持续、容易进入和持续学习的专业技术博客。

---

## 1. 产品定位与目标

### 1.1 定位

growdu.cn 不只是文章归档站，而是由工程实践者维护的**专业技术学习地图**：读者可以从一个技术主题进入，理解领域全貌；按主题中的模块循序渐进地学习；最后通过有上下文的文档掌握原理、实践与扩展，并能看见多个主题共同组成的专业能力图谱。

### 1.2 核心承诺

每个学习主题都应回答四个问题：

1. 这个领域解决什么问题、边界在哪里？
2. 作为学习者，我应该先学什么、再学什么？
3. 每个模块有哪些文章，学完能理解或完成什么？
4. 学完这个主题后，下一步如何走向相邻主题或更高阶能力？

### 1.3 增长目标

“爆款”作为经营目标，不作为设计承诺。产品侧应建立可持续增长机制：搜索入口承接具体问题，体系化合集提高站内探索，系列路径提升连续阅读，可信的实测和源码分析形成专业口碑，更新与反馈机制积累长期回访。

---

## 2. 核心概念与三级内容模型

### 2.1 合集（Collection）

围绕一个大的专业主题建立的**领域入口和知识边界**，如 PostgreSQL、Linux、分布式系统、AI 工程。合集负责把主题说清楚：范围、核心问题、子模块、学习顺序、前置知识、实践环境、适用读者、相邻主题及整体能力目标。

合集不是文章堆，也不是分类标签。它提供全局地图，并负责回答「这门技术是什么、怎么拆、从哪里开始」。

### 2.2 系列（Series）

合集中的一个相对独立的子模块，具有清楚的学习目标和内部顺序。例如 PostgreSQL 合集下可有查询执行、存储引擎、事务与并发、索引、复制等系列；Linux 合集下可有进程与调度、内存管理、文件系统、网络、驱动等系列。

系列负责把模块讲完整，并将关联文档组织为可执行的学习路线。每个系列从基础概念或环境开始，逐步走向使用、运行机制/源码原理、调优或扩展。实际顺序可按模块需要调整，但必须解释为什么这样学。

### 2.3 文档（Document）

单篇文章、教程、实验记录、源码解读或参考资料，是三级结构中最小的学习单元。每篇文档至少应有明确问题、适用范围、前置要求、正文、结论/可验证结果，并链接回所属系列与合集。

文档可以有多个关联标签或跨系列引用，但主归属应唯一，避免重复计数和路径歧义。

### 2.4 知识图谱

多个合集通过「前置能力、共享机制、工程场景、可迁移方法」建立关联，逐步形成专业人员的技能图谱。图谱用于展示主题之间的关系和推荐下一步，不取代合集—系列—文档的主目录树。

---

## 3. 信息架构

```text
首页
├── 合集总览 /collections/
│   ├── PostgreSQL 合集 /collections/postgresql/
│   │   ├── 存储引擎系列 /collections/postgresql/storage/
│   │   │   ├── 文档 A
│   │   │   └── 文档 B
│   │   └── 事务与并发系列 /collections/postgresql/transactions/
│   └── Linux 合集 /collections/linux/
├── 专业技能图谱 /map/（跨合集关系视图）
├── 全部文档 /all/（搜索与筛选，不替代学习路径）
└── 关于 /about/
```

### 3.1 现有地址兼容

当前已有 `/learning/` 总览、`/learning/<id>/` 系列页、`/journey/` 成长路线等地址。实施时不应直接破坏已被搜索引擎收录或外部引用的 URL：

- 首阶段可将现有 `/learning/` 升级为合集总览，保留其 URL。
- 现有 `/learning/postgresql/` 一类页面可先作为合集入口，内部新增系列导航；若未来迁为 `/collections/`，需配置永久重定向和站内链接更新。
- 现有赛道若实质上只是大合集的子模块，应迁为系列，而不是继续同时冒充合集。迁移映射必须在数据表中维护。
- 文章永久链接保持稳定；任何路径迁移需先生成重定向并通过站内链接检查。

---

## 4. 目录与数据组织

### 4.1 内容源目录建议

```text
docs/collections/
├── postgresql/
│   ├── collection.md              # 合集说明：范围、全景、路线、关联主题
│   ├── series/
│   │   ├── storage-engine/
│   │   │   ├── series.md          # 系列目标、前置、阶段、完成标准
│   │   │   └── articles/          # 或由统一文档源按 id 引用
│   │   └── transactions/
│   └── assets/
└── linux/
    ├── collection.md
    └── series/
```

文章可继续采用当前 `docs/source-tracks/` 或 `source/_posts/` 的实际发布流水线；关键是增加稳定的 `collection_id`、`series_id` 和 `document_id` 關聯，避免为追求目录外观而立即搬动大量文章文件。第一阶段采用**元数据建模、原文少搬迁**，生成器汇总页面；未来新内容再逐步按规范归位。

### 4.2 结构化元数据：框架与内容分离

数据分为两个互相引用、职责分明的层次：

1. **平台框架配置**：定义 schema 版本、字段规则、状态/类型枚举、展示规则、路由规则、默认模板和生成策略。它描述平台如何理解及渲染内容，不包含某一个具体合集或文章的内容。
2. **内容元数据**：描述具体合集、系列、阶段和文档的标题、关系、顺序、学习目标及文档路径。增加或调整内容时改这里，不改页面模板、生成器或平台配置。

生成器读取框架配置与内容元数据，校验引用后输出 Hexo 页面和运行时数据。模板只消费生成结果。正式实施时这两层分别维护、版本化；不得在模板、脚本或首页里复制一份合集/系列/文档事实。

### 4.3 目录组织与 JSON 文件划分

```text
data/knowledge/
├── platform.json                  # 平台级 schema、枚举、路由和展示策略
└── content/
    ├── collections.json           # 合集目录与合集间关系
    ├── collections/
    │   ├── postgresql.json        # PostgreSQL 合集及其系列目录
    │   └── linux.json
    ├── series/
    │   ├── postgresql-storage.json # 系列目标、阶段及阶段顺序
    │   └── linux-memory.json
    └── documents/
        ├── postgresql-storage.json # 此系列下的文档登记表
        └── linux-memory.json
```

一个合集/系列/文档元数据文件是该实体的唯一事实源。合集记录其系列 id 列表；系列记录阶段列表；文档登记文件列出文档及所属阶段/阅读顺序。构建时检查双向引用一致性，生成页面时按父子 id 关联，不要求人工在多处重复维护完整对象。

### 4.4 平台框架配置 JSON 示例

`data/knowledge/platform.json` 示例：

```json
{
  "schema_version": "1.0",
  "platform": {
    "title": "growdu 专业技术学习地图",
    "default_language": "zh-CN",
    "default_timezone": "Asia/Shanghai"
  },
  "routes": {
    "collection_index": "/learning/",
    "collection": "/learning/{collection_id}/",
    "series": "/learning/{collection_id}/{series_id}/",
    "document_permalink_source": "front_matter"
  },
  "enums": {
    "content_status": ["draft", "active", "maintained", "archived"],
    "document_role": ["core", "optional", "reference"],
    "document_type": ["guide", "tutorial", "source-reading", "lab", "reference", "case-study"],
    "series_phase_kind": ["foundation", "usage", "mechanism", "engineering", "extension"]
  },
  "presentation": {
    "home_featured_collection_limit": 6,
    "show_archived_in_default_listing": false,
    "show_document_word_count": true,
    "show_estimated_minutes": true,
    "show_breadcrumbs": true,
    "collection_series_order_source": "collection.series_order",
    "series_document_order_source": "document.order"
  },
  "validation": {
    "require_one_primary_series_per_document": true,
    "require_document_permalink": true,
    "require_stage_order": true,
    "allow_cross_collection_references": true,
    "fail_on_unknown_parent_id": true
  }
}
```

路由和展示配置是平台规则；若日后更换 URL 方案或首页精选数量，只改框架配置/路由迁移表，不批量改每篇文章元数据。`document_permalink_source: front_matter` 表示已发布文章的 permalink 仍由文章 front matter 保持稳定。

### 4.5 内容元数据 JSON 示例

**合集目录** `data/knowledge/content/collections.json`：

```json
{
  "items": [
    {"id": "postgresql", "file": "collections/postgresql.json", "order": 10, "featured": true},
    {"id": "linux", "file": "collections/linux.json", "order": 20, "featured": true}
  ]
}
```

**合集文件** `data/knowledge/content/collections/postgresql.json`：

```json
{
  "id": "postgresql",
  "title": "PostgreSQL",
  "subtitle": "从使用者到源码贡献者的数据库学习地图",
  "summary": "理解 PostgreSQL 的架构、存储、事务、查询执行与扩展机制，并能定位真实工程问题。",
  "scope": {"includes": ["架构与进程", "存储与索引", "事务与并发", "查询执行", "复制与扩展"], "excludes": ["SQL 初学者入门" ]},
  "audience": ["数据库内核开发者", "数据库运维与性能工程师", "希望阅读 PostgreSQL 源码的工程师"],
  "prerequisites": ["熟悉 Linux 命令行", "具备基础 C 语言阅读能力", "理解关系数据库基本概念"],
  "outcomes": ["能从源码追踪关键请求链路", "能解释核心子系统的设计与边界", "能构建并调试 PostgreSQL"],
  "status": "active",
  "baseline": {"product": "PostgreSQL", "versions": ["18"], "verified_at": "2026-12-11"},
  "series_order": ["startup", "storage", "transactions", "indexes", "query-execution", "replication", "extensions"],
  "recommended_start_series": "startup",
  "related_collections": [
    {"id": "pgvector", "relation": "extension", "label": "继续学习 PostgreSQL 向量扩展"},
    {"id": "linux", "relation": "prerequisite", "label": "补齐 Linux 内核基础"}
  ],
  "updated_at": "2026-12-11"
}
```

**系列文件** `data/knowledge/content/series/postgresql-storage.json`：

```json
{
  "id": "storage",
  "collection_id": "postgresql",
  "title": "存储引擎",
  "summary": "从页面、缓冲区和堆表开始，理解数据如何落盘、读回和维护。",
  "learning_goal": "能够追踪一次堆表读写，并解释页面布局、缓冲管理与可见性之间的关系。",
  "audience_level": "intermediate",
  "prerequisites": ["startup"],
  "outcomes": ["能解释 page/tuple 布局", "能从 SQL 操作追到缓冲与文件 I/O"],
  "status": "active",
  "order": 20,
  "recommended_entry_document": "pg-page-layout",
  "stage_order": ["foundation", "usage", "mechanism", "engineering", "extension"]
}
```

**文档登记文件** `data/knowledge/content/documents/postgresql-storage.json`：

```json
{
  "series_id": "storage",
  "collection_id": "postgresql",
  "items": [
    {
      "id": "pg-page-layout",
      "title": "PostgreSQL 页面布局：数据如何组织在 8KB 页面中",
      "source": "docs/source-tracks/postgresql/L03-storage/pgsql-page-layout.md",
      "permalink": "/2026/04/12/postgresql-page-layout/",
      "stage_id": "foundation",
      "order": 10,
      "role": "core",
      "type": "source-reading",
      "summary": "从 page header、line pointer 和 tuple 结构理解堆表页面。",
      "prerequisites": [],
      "estimated_minutes": 18,
      "difficulty": 2,
      "product_versions": ["PostgreSQL 18"],
      "status": "published",
      "updated_at": "2026-12-11",
      "related_document_ids": []
    }
  ]
}
```

文档登记项中的 `source` 指向已有文章源文件，`permalink` 必须与实际发布地址一致；迁移初期生成器应能从 front matter 校验 permalink，而不是擅自重写。文档 `id` 稳定且不依赖标题，改标题、摘要或顺序不改变该 id。

### 4.6 新增内容工作流：只编辑内容 JSON

新增一篇文档时的目标操作流程：

1. 在既有内容流水线中新建文章源文件（正文和 front matter）。
2. 在对应的 `data/knowledge/content/documents/<series-id>.json` 追加一条文档记录，填写标题、源文件路径、阶段、顺序、阅读角色、摘要和必要的版本信息。
3. 运行生成/校验命令；构建器从 source 元数据验证文章存在、front matter permalink 相符、父级 id 有效，并自动更新合集/系列页面、面包屑、上下篇、搜索与 sitemap。

编辑者不得为了增加一篇文档而修改页面模板、首页文件或重复维护合集计数。文章源文件仍是文章正文的事实源；JSON 是目录关系、展示摘要和学习顺序的事实源。新建正文和新增目录记录是两种不同职责，不能把正文内容复制进 JSON。

如未来改为「单一 JSON 文件即可新增文章正文」，则应将文档正文改为 Markdown sidecar 并由 JSON 指定 `body_source`；不建议把长篇 Markdown 正文直接塞进 JSON，以免失去编辑体验和内容校验能力。

### 4.7 自动校验契约

构建时至少检查：

- JSON schema_version 受支持，必填字段、类型和枚举值合法；
- 所有 id 全局或按实体类型唯一，且合集/系列/阶段/文档引用都能解析；
- 合集列出的系列存在且 `collection_id` 一致；系列列出的阶段顺序无重复且阶段属于该系列；
- 文档源文件存在、状态与 front matter 一致、permalink 不重复且匹配实际 Hexo 地址；
- 每篇公开文档只有一个主系列归属；关联文档仅作交叉引用，不影响主目录计数；
- 同系列 `order` 不重复；阶段、系列与合集顺序稳定且可重现；
- 公开合集至少有摘要、边界、学习成果、一个有效系列或明确的筹备状态；
- 归档内容不混入默认精选，但仍能通过旧 URL、合集历史区域或搜索访问；
- 模板不硬编码合集、系列、阶段和文档事实。

### 4.8 配置与内容的边界

| 信息 | 所属文件 | 示例 | 新增文档是否需要修改 |
|---|---|---|---|
| Schema 版本、字段约束、状态枚举 | `platform.json` | `document_role` 允许值 | 否 |
| 路由模板、展示策略、首页精选上限 | `platform.json` 或专门路由策略 | 合集 URL 规则 | 否 |
| 合集范围、简介、系列顺序 | `collections/<id>.json` | PostgreSQL 的模块列表 | 否（除非归属/合集信息变更） |
| 系列学习目标、阶段顺序 | `series/<id>.json` | 存储系列阶段 | 通常否 |
| 文档所属系列/阶段、排序、摘要、源路径 | `documents/<series-id>.json` | 新文章条目 | **是，只改对应 JSON** |
| 正文、代码和图表 | 文章源 Markdown 及 assets | 文章正文 | 新建正文文件，不写入平台配置 |
| HTML 结构与样式 | 页面模板和主题 CSS | 合集页面布局 | 否 |

平台规则变更、合集策展和文档内容登记是三类不同维护任务，应分开提交，方便扩展、审查和回滚。

### 4.9 目录命名原则

- id 使用稳定、简短、机器友好的英文 slug；标题可中文。
- 合集、系列、阶段、文档各层 id 不混用，不以显示名称充当稳定主键。
- 已发布文档改标题不强制改 permalink；调整层级不应隐式改变文章地址。
- `archive/` 表示停止维护但保留访问；`draft/` 不进入公开学习路径；`assets/` 按合集或文档归属管理。

---

## 5. 页面设计与展示规则

### 5.1 首页：发现与分流

首页目标是快速回答「这个站有什么、我从哪进入」，不展示完整目录树。

- 首屏呈现站点定位和少量规模指标。
- 主入口为精选合集卡片（建议 4–6 个），可按热门/重点方向策展；每张卡片直达合集主页。
- 卡片包含主题名、一句话说明、适合人群/能力目标、系列数量或维护状态。
- 合集数量超过首屏承载时，展示精选和「浏览全部合集」入口，不将所有系列、阶段和文档堆到首页。
- 学习路径可作为单独入口；不要让首页合集入口与「时间顺序成长路线」混淆。

### 5.2 合集总览页

总览页是所有大主题的目录和选择器。

- 按专业领域/能力方向分组，提供关键词搜索和少量必要筛选（在规模确实需要时启用）。
- 每张合集卡片说清主题边界、典型问题、面向读者、系列数量、维护状态与入口。
- 提供新手起点或推荐路线，支持直接开始第一条系列。
- 维护中、已归档合集明确区分；归档合集仍可搜索和访问。
- 页面底部可展示跨合集能力图谱入口。

### 5.3 合集主页

合集主页负责「把大主题说清楚」，不是再画一张纯目录。

建议页面顺序：

1. **主题头部**：标题、摘要、适用读者、维护状态、最近更新。
2. **主题边界**：它解决什么问题、不覆盖什么，避免读者带着错误预期进入。
3. **学习成果**：学完该合集可理解/完成哪些工作，写成可验证的能力描述。
4. **先修知识与环境**：知识前置、软件/硬件环境、版本基线。
5. **主题全景图**：核心模块及其依赖关系，标注主线、选修和进阶。
6. **推荐路线**：按基础 → 使用 → 机制/原理 → 深入/扩展组织；说明可跳过或并行的部分。
7. **系列目录**：系列卡片简述目标、难度、预计篇幅、入口；点击直达具体系列页。
8. **常见问题与实践入口**：常见误区、实验环境、案例或专题。
9. **相邻合集**：先修、后续或互补主题，形成跨合集学习路径。

合集页面允许提供过滤/折叠系列目录，但默认保证全部子系列可见或可搜索；不要把核心导航藏在难发现的交互后面。

### 5.4 系列主页

系列页负责「带读者学完一个子模块」。

- 面包屑：`首页 > 合集 > 系列`，可返回合集主页。
- 开头明确系列目标、适用人群、前置知识、预计耗时和完成标准。
- 用阶段顺序形成路线：基础概念/环境 → 基本使用 → 运行机制或源码原理 → 调优、故障处理、扩展。内容不适用的阶段可以省略，但应保持难度递进并说明顺序逻辑。
- 阶段卡片写清「为什么学、学完会什么」，列出该阶段文档及推荐阅读顺序。
- 主线与选读/参考文档视觉区分；不要把所有文章平铺为同等重要。
- 提供前后系列、返回合集、继续学习入口。
- 阶段特别长时增加阶段内导航或进度提示，避免超长页面难以定位。

### 5.5 文档页

文档页负责回答具体问题，同时保持上下文。

- 顶部面包屑 `合集 > 系列 > 当前文档`，合集和系列可点击。
- 标题下展示文档类型、难度、预计阅读时间、更新时间、适用版本/环境。
- 开头给出问题、结论摘要、前置条件和阅读收益；长篇可提供目录。
- 正文以问题链条组织，涉及实验时给出可复现条件、命令、结果和限制。
- 底部提供上一篇/下一篇、所属阶段、返回系列、延伸阅读。
- 引用外部资料、版本差异和未验证内容清楚标注，持续建立专业可信度。

### 5.6 专业能力图谱

- 图谱作为跨合集视图，节点可以是合集/能力域，边表示先修、共享基础、实践依赖或延伸方向。
- 初期以可读的静态关系图 + 列表说明为主；每个节点可进入合集主页。
- 图谱不能成为唯一导航，也不能为了视觉复杂牺牲手机端可用性；提供线性列表/键盘可访问的替代视图。
- 关系必须有明确语义和维护者，不以无说明的连线暗示因果。

---

## 6. 学习组织与编辑规范

### 6.1 递进原则

每个系列应从读者已有知识出发，逐步增加抽象层次：

1. **基础**：术语、问题背景、最小概念模型。
2. **使用**：安装、配置、API/命令、最小可运行实践。
3. **机制**：架构、数据流、调用链、源码或协议原理。
4. **工程化**：性能、故障诊断、运维、边界条件。
5. **扩展**：高级机制、设计取舍、二次开发、相关研究或相邻模块。

这是组织参考，不要求每系列机械套五层。每篇文档在系列中要有明确角色，不为凑数量重复解释基础知识。

### 6.2 文档质量模板

推荐文档至少回答：问题与结论、适用范围/版本、前置条件、原理或步骤、验证方法、常见坑/限制、相关下一篇。源码解读需给出代码版本与关键路径；实验文章需区分实测、推导和引用值。

### 6.3 内容状态

- **草稿**：仅内部维护，不进入公开目录。
- **主线**：建议按顺序阅读，构成系列最低完整路径。
- **选读**：补充某一主题，不阻断主线。
- **参考**：手册、对照表或工具资料，按需查询。
- **维护中**：内容有效且持续更新。
- **归档**：保留访问，但明确不再更新或适用版本有限。

---

## 7. 搜索、推荐与发现机制

- 搜索结果优先呈现文档，同时显示所属合集/系列和文档类型，帮助判断上下文。
- 文档页提供相关系列中的前后文；合集页根据先修关系推荐下一步。
- 站内搜索支持合集、系列、标题、摘要与标签；筛选结果应保留可分享 URL 状态。
- 推荐逻辑先使用人工维护的先修/系列关系，避免早期使用不透明的个性化算法。
- 站点地图、RSS、规范链接和结构化数据覆盖合集、系列、文档三个层级。

---

## 8. SEO、可信度与读者留存

### SEO 与搜索入口

- 每个合集、系列有唯一标题、摘要、canonical URL 和清楚的层级链接。
- 文档标题应对应具体问题或任务，合集和系列页提供主题全景与目录价值，避免单纯重复文章标题。
- 每个页面加入面包屑结构化数据、站内链接和相关页面链接；迁移 URL 时使用 301 并更新站点地图。

### 专业可信度

- 重要系列注明维护者、基线版本、最近验证时间和内容状态。
- 将实测过程、源码提交版本、已知边界透明化；对过期内容提示读者。
- 对读者反馈建立轻量路径：问题反馈、纠错说明、更新记录；修订时保留事实和版本上下文。

### 留存

- 系列进度可以先用本地浏览器保存，不要求登录；显示已读/下一篇。
- 读者完成系列后给出相邻系列或合集，不用强制弹窗。
- 定期更新合集入口与系列主线，避免首页推荐内容长期失效。

---

## 9. 无障碍、响应式与性能原则

- 桌面侧栏目录、手机抽屉目录都提供清楚的打开/关闭状态和焦点管理。
- 所有学习入口是语义链接，折叠控件才使用按钮；不使用整块不可访问的点击区域。
- 手机页面采用单列卡片、清楚的层级和足够触控面积；复杂知识图谱提供线性列表替代。
- 图片延迟加载并提供尺寸，页面优先展示标题、摘要、学习收益与第一步。
- 控制客户端脚本依赖；核心目录、面包屑与学习路线应在静态 HTML 中可读、可爬取。
- 尊重减少动态效果偏好，目录和进度等关键功能不依赖动画。

---

## 10. 迁移与实施路线

### Phase 0：术语与盘点

- 将现有「赛道」逐一映射为合集或系列，确定层级，不凭名字推断。
- 清点当前约 13 个更新主题与 6 个历史主题的真实边界；识别有些大主题是否有多个系列。
- 定义 URL 兼容方案、数据主键和内容状态。

### Phase 1：数据模型与校验

- 建立合集、系列、阶段、文档的结构化元数据。
- 为文章补齐主归属和阅读角色，建立构建期完整性检查。
- 不搬迁文章源文件、不改文章 permalink；先从元数据生成导航页面。

### Phase 2：页面模板

- 将 `/learning/` 调整为合集总览。
- 先选一个大主题（建议 PostgreSQL 或 Linux）实现合集主页与系列层级，再复用到其他主题。
- 系列页清楚承载阶段路线和主线文档；文档页增加面包屑与上下篇导航。

### Phase 3：首页与能力图谱

- 首页从全部系列卡片改为精选合集入口和整体说明。
- 建立合集间关系数据和能力图谱，先提供静态可读版。

### Phase 4：搜索、SEO 与读者闭环

- 完善层级搜索、结构化数据、站点地图、URL 重定向。
- 加入轻量阅读进度、内容反馈与更新记录。

### Phase 5：度量与迭代

按每阶段观察：

- 搜索曝光、点击率和落地页入口；
- 合集页到系列页的点击率；
- 系列开始率、下一篇点击率、系列完成率；
- 搜索无结果率、404/重定向、移动端退出位置；
- 反馈纠错周期和过期内容比例。

根据数据调整首页精选、系列顺序、摘要、首篇质量和移动端导航，不以页面浏览量作为唯一成功指标。

---

## 11. 风险与决策原则

- **层级过深**：每篇文档通常只设置一个主系列归属；横向关系用关联链接或图谱表示，不无限嵌套。
- **迁移破坏链接**：先生成映射和重定向测试，再切换公开入口；文章 permalink 默认不变。
- **合集边界模糊**：每个合集明确纳入/排除范围与系列划分依据；无法说明边界时先不拆合集。
- **页面信息过载**：首页只选精选，合集页讲全景，系列页讲路线，文档页讲问题；不要让每页重复展示全部下级内容。
- **目录维护成本**：生成数据优先、单一事实源、自动检查；人工策展只保留确实需要判断的合集关系、精选入口与主线顺序。
- **追求流量导致失真**：标题与摘要服务读者问题，不夸大效果；专业深度、可复现和长期维护构成差异化。

---

## 12. 最终验收愿景

读者可从搜索中的一篇具体文档进入，立即看懂它属于哪个系列和合集；可沿系列由浅入深读完一个子模块；可回到合集理解全局并选择下一个模块；最终通过多个合集的关系发现自己的能力结构和下一步学习方向。

编辑者新增内容时，只需按元数据将文档放入正确的合集、系列、阶段和阅读角色，页面、导航、面包屑、搜索和能力图谱即可从同一套结构中更新。

---

## 实施记录（2026-12-11）：Phase 0 盘点映射 + Phase 1 数据模型与校验

**Phase 0（映射决策，按 §10 不凭名字推断）**：

- **现有 13 条当前赛道 → 全部映射为合集**，其阶段（130 个）→ 系列；
  6 条历史赛道 → **archived 合集**（可访问，不进默认精选）。
  映射是机械的（保结构零损失），「某些赛道其实是别的合集的子模块」
  记为**降格候选**留待编辑决策：`pgvector`（PostgreSQL 的向量扩展模块
  候选）、`ceph / dpdk / spdk`（分布式与存储域的系列候选）、
  `ai-tools / platform-meta`（非学科知识内容，层级候选）。
  降格一旦执行要改 collection/series 层级与路由，本期不动。
- **URL 兼容**：合集页沿用 `/learning/<id>/`（platform.json routes 的
  compat_note 记录了 Phase 2 目标态与迁移要求）；文章 permalink 冻结。
- **数据主键**：合集 id = 现 track id；系列 id = 现阶段 id；文档 id =
  去赛道/阶段目录前缀、斜杠转连字符的 slug（系列内去重）。
- **内容状态**：13 active / 6 archived（draft/maintained 枚举保留）。
- **视频内容单元**（6 个 `video/*` 页，`build-video-pages.py` 生成）：
  **不属于知识文档**——它们是多渠道扩展设计里的媒介资产，文档登记
  跳过并说明，登记权归媒介层（扩展设计阶段 B）。

**Phase 1（落地物）**：

- `data/knowledge/platform.json`：schema 1.0、路由（含 compat_note）、
  枚举、展示规则（`home_collection_display: all-current`——首页展示
  全部合集，不是精选 6 条）、校验开关。
- `data/knowledge/content/`：**19 collections / 130 series / 758 documents**
  （280 个 JSON），由 `tools/build-knowledge.py bootstrap` 从现有归类
  派生（幂等，跑两遍逐字节一致；已提交的树与引导产物一致性有守卫）。
- `tools/build-knowledge.py validate`：结构性校验（schema 段、id 唯一、
  合集↔系列↔文档引用、source 文件存在、permalink 唯一、role 枚举）+
  `--check-coverage` 语料全覆盖（对照 learning-path 规则，仅真实树）；
  编辑缺口（合集缺边界/先修 777 条中的大多数、文档缺 summary）报
  **警告不拦构建**。bootstrap 的已知坑已修：html 文章展平逆运算的
  `-html` 后缀守卫（`ddl同步架构-html.html` 曾双向错位）。
- 守卫 `tests/test_knowledge.py` 11 条：校验器抓错验证（source 缺失/
  引用不可解析/id order 重复/语料多登记，各造坏树逐个红）、真实树绿、
  19+6 分布、html 逆展平回归、bootstrap 幂等与树一致。
- 引导器的一个坑：测试夹具曾把 demo 文件写进**真实 docs/** 污染语料
  （真树校验跟着红）——夹具一律用 tmp 目录，已在测试注释里记录。

**Phase 1 未做（留给 Phase 2）**：合集页/系列页生成、`/learning/` 升级、
777 条编辑待办（合集边界/先修/成果、文档摘要——需要内容策展，建议
分批补）。

---

## 实施记录（2026-12-11 第二次追加）：Phase 2 页面模板（PostgreSQL 试点）

**落地物**：

1. **合集主页升级（`render_track`）**：按 §5.3 增加三个数据驱动的段落——
   「主题边界」（scope includes/excludes）、「先修知识」（prerequisites）、
   「相邻合集」（related_collections，先修/延伸标记 + 指向相邻合集页）；
   头部增加副标题与维护状态行（active 标最近更新日期、archived 标
   「不再更新」）。数据源 = `data/knowledge/content/collections/<id>.json`，
   **缺数据的段落整段不渲染**（不编内容）；没有策展数据的合集降级为
   原阶段路线版。试点 postgresql 的边界/先修/相邻已就地策展
   （scope 11 项 include + 3 项 exclude、先修 3 条、相邻 pgvector/linux-kernel）。
2. **文档页面包屑（§5.5）**：`post-detail.ejs` 顶部「合集 > 系列 > 本文」。
   数据链：`build-knowledge.py runtime` 把 content 树编译成
   `source/_data/knowledge-breadcrumb.json`（键 = rooted permalink，428 页，
   未发布/历史/视频页排除；撞键报错），模板按 ``page.url`` 对齐查表。
   `npm run sync` 链路已挂 runtime 步骤。样式在 `post.css`
   （**用 div 不用 nav**——Materialize 按元素名抢样式，`test_content_nav_
   not_materialize_navbar` 当场拦下，守卫起作用的一次）。
3. **系列目录增强**：阶段一览表的 Lxx 已是锚点链接（前一轮），
   即 §5.3 的「系列目录」——系列 = 阶段的兼容态下，表行就是系列条目。

**有意的边界（仍是兼容态）**：系列页尚未拆分为独立 URL
（`/learning/<cid>/<sid>/`），阶段详情仍以锚点段落住在合集页内
（platform.json compat_note 记录）；系列感知的上下篇导航未做
（现有 prev-next 是时间序）。这两项是 Phase 2 的尾巴，
拆分时机与 §3.1 的 301 方案一起决策。

**验收**：`tests/` 全量 845 绿（新增 6 条：合集页策展段落/归档标记/
runtime 发射器/面包屑模板/CSS）；构建产物核对（postgres 试点页三个
新段落 + 428 页面包屑索引）；契约 0 违规。
