# data/ —— 站点与产线的状态数据

这里放三类东西，**不要混**：

| 子目录 | 是什么 | 谁读它 | 能不能手改 |
| --- | --- | --- | --- |
| `data/*.json`（本目录） | **构建期状态**：站点运行时要知道的东西 | `tools/sync-hexo.py`、`tools/build-learning-path.py`、`tools/build-journey.py` 等 | 看情况，见下表 |
| `data/knowledge/` | **三级知识模型**：合集/系列/文章的元数据树 | `tools/build-knowledge.py`（CI 重建 + 校验，hexo.yml 的 runtime/pages 两步） | `platform.json` 能手改；`content/` 是 bootstrap 派生 + 就地策展，重跑 bootstrap 不冲策展 |
| `data/migration/` | **一次性迁移台账**：目录树搬家时留下的对照表 | `tools/migrate-tree.py`、`tools/migrate-review-records.py`、`tools/build-tree-migration.py` | **不要改** —— 改了，历史就对不上了 |

## `data/` 里的构建期状态

| 文件 | 干什么 | 谁写 | 能不能手改 |
| --- | --- | --- | --- |
| `learning-path.json` | 学习路径的分类规则表（合集 + 系列的匹配规则） | 人写 | **能** —— 加文章就往里加一条规则 |
| `journey.json` | 成长路线 `/journey/` 的分期定义 | 人写 | **能** |
| `date-overrides.json` | 每篇文章的发布日期（搬家前固化的，防止 git 日期漂移） | `tools/capture-dates.py --out` | 一般不动 |
| `redirects.json` | 旧 URL → 新 URL 的重定向表 | `tools/migrate-tree.py`（迁移时重写） | 能 —— 带日期的键要手工补 |
| `retired-taxonomy-paths.json` | 历史上用过、现在没有文章归进去的分类名 | 人写 | 能 |
| `habits.json` | 首页「打卡习惯」卡的数据 | `tools/sync-hexo.py`（复制进 source/_data） | **能** |
| `postgresql-substages.json` | postgresql 合集的子阶段定义 | `tools/rewire-postgresql-track.py` | 不要手改（rewire 时生成） |
| `pgvector-opclasses.json` | pgvector 索引算子清单 | `tests/test_pgvector_track.py`（对照文档） | **能** |

> 重定向表里的**带日期的键**（`2022/10/25/…` 那种）是手工补的：合并重复文章时，
> 新文件的日期对不上旧 URL 的日期段，得手写日期才落得准。`tools/migrate-tree.py`
> 重写这张表时会保留这些键，别当成冗余删掉。

## `data/migration/` 里的迁移台账

2026-11-17 与 2026-11-26 两轮目录树搬家留下的对照表。它们**看起来像备份，其实不是** ——
每一份都是活的输入，被工具链读着：

| 文件 | 谁读它 | 读来干什么 |
| --- | --- | --- |
| `migration-moves-2026-11-17.json` | `tools/migrate-review-records.py`、`tests/test_review_records.py` | 第一轮搬家（`cluster/` → `distributed/`）的旧路径 → 新路径 |
| `migration-moves.json` | 同上 | 第二轮搬家（`distributed/foundations/` → `distributed/L1-foundations/`）的旧路径 → 新路径 |
| `tree-migration.json` | `tools/migrate-tree.py`、`tools/capture-dates.py --map` | 2026-11-17 那轮的**搬运表**（落点、移出、丢弃清单） |
| `learning-path.pre-tree.json` | `tools/build-tree-migration.py` | **搬家前**的规则表（旧称赛道/阶段），用来把旧阶段对上新的阶段目录 |
| `postgresql-track-moves.json` | `tools/rewire-postgresql-track.py`、`migrate-postgresql-track.py`、`rewire-postgresql-refs.py`、`rewire-publish-outbox.py`、`sync-podcast-spec-stats.py` | postgresql 合集重排（旧散稿 → L1–L15 主线）的旧路径 → 新路径 |

两轮搬家接成一条链：一篇文章先叫 A，再叫 B，最后叫 C，查 C 的历史时 A 和 B 都得认 ——
所以两张表都要留着，不能只留最后一张。

**为什么要单独放一个子目录**：它们是**一次性的历史**，而 `data/` 其余文件是**每次构建都要读的状态**。
混在一起的后果是：改状态的时候手滑动了台账，审校记录里的「原文路径」就再也对不上了。

## 想跑一次新搬家？

1. `tools/build-tree-migration.py` 按设计文档 §4.1 的落点规则算出新的搬运表
2. `tools/migrate-tree.py --apply` 按表搬
3. `tools/capture-dates.py --check data/date-overrides.json --map data/migration/tree-migration.json` 逐篇断言日期没变
4. 把新的对照表写进 `data/migration/`（新表，**不要覆盖旧表** —— 旧表是查历史用的）
