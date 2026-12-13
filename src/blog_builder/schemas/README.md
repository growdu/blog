# schemas/ —— data/ 配置文件的 JSON Schema v0

这是《[构建系统重构详细设计](../../design/构建系统重构详细设计.md)》§5.1 的 schema 目录：**每类被引擎加载的 data 配置文件一份 JSON Schema（Draft 2020-12）**，全部从现状字段反推（依据《[data JSON 字段与页面应用规则](../../design/data-json字段与页面应用规则.md)》§3–§7）。探针测试在 `tests/engine/test_schemas_v0.py`。

## v0 严格度政策（详设 §5.1，硬要求）

1. **未知字段不报错**：任何 schema 都不使用 `additionalProperties: false`。现状文件里的历史字段多，第一版就报错会让迁移第一天全红。未知字段在 PR-2 的 loader 里降为 `CFG-002` warning。
2. **required 只列双重确认过的字段**：文档标记为必填（多数由 `tools/build-knowledge.py` `cmd_validate` 的 error 级检查、或 `build-learning-path.py`/`build-journey.py` 的直接下标读取背书），**且**现状所有文件实际都具备。拿不准的一律不设 required。
3. **类型以现状真实数据为准**：同一字段在不同文件间形状不一致时建模为联合类型（`oneOf`），并在该条目旁用 `$comment` 记下现状有哪些形状、出现在哪些文件——这些形状清单就是 PR-2 loader 建模时要逐条裁决的问题单。
4. **每个关键字段的 `$comment` 标注语义出处**（data-json 字段文档的哪一节、哪个校验器读它），保证 schema 不变成无出处的第二份契约。
5. **值枚举不封闭**：文档用「等」字描述的值集（role/status/状态词表）一律建模为 string + `$comment` 记现状观测值，不在 v0 钉 enum。格式（日期正则、路径形状）同样只记 `$comment` 不钉 `pattern`——把收紧留给 PR-2。

## 数据文件 → schema 映射表

映射表是机器可读的（`tests/engine/test_schemas_v0.py` 解析本表并做完备性检查）：第一列是 data 路径（可为 glob），第二列是本目录下的 schema 文件名。

| 数据文件 | Schema | 说明 |
| --- | --- | --- |
| `data/learning-path.json` | `learning-path.schema.json` | 归类规则表（合集/系列/子阶段/匹配规则/spine） |
| `data/journey.json` | `journey.schema.json` | 成长路线分期定义 |
| `data/date-overrides.json` | `date-overrides.schema.json` | 母稿相对路径 → 稳定日期映射 |
| `data/redirects.json` | `redirects.schema.json` | 旧 URL 路径 → 新文章相对路径映射 |
| `data/habits.json` | `habits.schema.json` | 首页「七个习惯」模块数据 |
| `data/retired-taxonomy-paths.json` | `retired-taxonomy-paths.schema.json` | 已退役分类路径清单（字符串数组） |
| `data/knowledge/platform.json` | `knowledge-platform.schema.json` | 知识树平台契约（路由/枚举/展示/校验开关） |
| `data/knowledge/content/collections.json` | `knowledge-collection-index.schema.json` | 合集目录索引（content/ 下唯一的聚合型文件，bootstrap 生成） |
| `data/knowledge/content/collections/*.json` | `knowledge-collection.schema.json` | 合集元数据登记（19 个） |
| `data/knowledge/content/series/*.json` | `knowledge-series.schema.json` | 系列元数据登记（124 个） |
| `data/knowledge/content/documents/*.json` | `knowledge-document.schema.json` | 文章登记（124 个，724 个条目） |

## 显式排除项（详设 §5.1：不在引擎加载范围内）

下列文件**没有** schema，也不进引擎加载面——它们由各自的测试/工具直读。映射完备性测试会断言它们不出现在上面的映射表里。

| 数据文件 | 排除原因 |
| --- | --- |
| `data/pgvector-opclasses.json` | 外部事实快照（pgvector 算子矩阵），只被 `tests/test_pgvector_track.py` 逐格对照文章矩阵，不生成页面（data-json §7.1；详设 §5.1） |
| `data/postgresql-substages.json` | PostgreSQL 合集重排的一次性辅助表，生成它的接线工具已完成使命并移除；内容已合入活动规则，单独改它不会自动更新页面（data-json §7.2；详设 §5.1 的 8 类加载清单不含它） |
| `data/migration/**` | 一次性迁移台账（5 个文件），历史路径映射的唯一凭据，被 `tests/test_review_records.py`、`tools/capture-dates.py --map` 直读；不是活动站点配置（data-json §7.3；详设 §5.1） |

## 给 PR-2 loader 的话

- `$comment` 里记录的形状不一致处（`prerequisites`/`related_collections`/`scope.includes` 的字符串与对象并存、`learning-path` 规则的 `source`/`tier` 扩展键、文档 `status` 词表与 `enums.content_status` 的两套体系）就是 §10 阶段 1 要人工过一遍的 warning 清单来源。
- 旧键改名映射（如 `track_match → collection_match`）集中在 `config.py`，schema 不负责改名。
- 加新 data 配置文件时：先把文件加进上面的映射表并配 schema，再写代码；探针测试会拦住漏配。
