# data/ —— 站点与产线的状态数据

这里放四类东西，**不要混**：

| 子目录 | 是什么 | 谁读它 | 能不能手改 |
| --- | --- | --- | --- |
| `data/*.json`（本目录） | **构建期状态**：站点运行时要知道的东西 | `tools/sync-hexo.py`、`tools/build-learning-path.py`、`tools/build-journey.py` 等 | 看情况，见下表 |
| `data/knowledge/` | **三级知识模型**：合集/系列/文章的元数据树 | `tools/build-knowledge.py`（CI 重建 + 校验，hexo.yml 的 runtime/pages 两步） | `platform.json` 能手改；`content/` 是 bootstrap 派生 + 就地策展，重跑 bootstrap 不冲策展 |
| `data/migration/` | **一次性迁移台账**：目录树搬家时留下的对照表 | `tests/test_review_records.py`、`tools/capture-dates.py --map`（生成台账的迁移工具已完成使命并移除） | **不要改** —— 改了，历史就对不上了 |
| `data/wechat/drafts/` | **公众号草稿台账**：按 `<账号别名>/<合集>-<系列>.json` 记录母稿到微信草稿 `media_id` 与内容指纹的映射（首篇上传或认领时自动创建） | `tools/wechat-ledger.py`、`tests/test_wechat_ledger.py`（CI 守卫）；设计见 [`design/微信公众号草稿台账设计.md`](../design/微信公众号草稿台账设计.md) | **不要手改** —— 用 `tools/wechat-ledger.py` 维护（搬家后 `relocate`、删稿后 `forget`） |

## `data/` 里的构建期状态

| 文件 | 干什么 | 谁写 | 能不能手改 |
| --- | --- | --- | --- |
| `learning-path.json` | 学习路径的分类规则表（合集 + 系列的匹配规则） | 人写 | **能** —— 加文章就往里加一条规则 |
| `journey.json` | 成长路线 `/journey/` 的分期定义 | 人写 | **能** |
| `date-overrides.json` | 每篇文章的发布日期（搬家前固化的，防止 git 日期漂移） | `tools/capture-dates.py --out` | 一般不动 |
| `redirects.json` | 旧 URL → 新 URL 的重定向表 | `tools/migrate-tree.py`（迁移时重写） | 能 —— 带日期的键要手工补 |
| `retired-taxonomy-paths.json` | 历史上用过、现在没有文章归进去的分类名 | 人写 | 能 |
| `habits.json` | 首页「打卡习惯」卡的数据 | `tools/sync-hexo.py`（复制进 source/_data） | **能** |
| `updates.json` | 「最近更新」人工补充项（规则见下） | `tools/build-updates.py` 读 Git 历史和这份表，生成 `/updates/` 与首页摘要 | **能** —— 只补说明、补漏或排除误报 |
| `view-counts.json` | 阅读量快照：路径（主站挂载点为空）→ Vercount page_pv，`tools/build-reading-rank.py` 读它直出 /rank/ 页。vercount 按 IP 限流 80 次/分钟，全量查询由定时工作流 `reading-rank.yml` 每天跑一次落盘。快照里是**每个地址各自**的次数；榜单上的系列/合集次数是聚合值（系列 = 目录页 + 该系列全部文章；合集 = 目录页 + 该合集全部系列），聚合在渲染时算，不回写快照 | `tools/build-reading-rank.py refresh` | **不能** —— 手改会被下一轮刷新覆盖；口径见工具文件头 |
| `postgresql-substages.json` | postgresql 合集的子阶段定义 | 2026-12 的重排工具生成（已完成使命并移除） | 不要手改 |
| `pgvector-opclasses.json` | pgvector 索引算子清单 | `tests/test_pgvector_track.py`（对照文档） | **能** |

**最近更新**：`npm run sync` 从 HEAD 往前读 30 天主线历史（完整检出，合并与第一父提交比较）。按北京时间和提交批次排序；同日同页合并，保留最新时刻，新文或实验标识不被修订覆盖。新合集、系列看 `learning-path.json` 新增的 ID；文章看 `docs/`，实验看新增的 `/labs/` 链接或 `data-gpu-lab`。忽略标题、元数据、链接目标和排版后，正文增减约 80 字或等量重写才自动记修订。窗口外的文章沿用原发布日期；更新不改永久链接。`/updates/` 展示最近 50 批，首页选 3 批，同日优先展示新合集。

少量但重要的结论修正、合集改版可手动补入 `updates`，也可以给自动记录补 `note`；误报在 `exclude` 里填 `{"date":"2026-12-29","url":"/learning/algorithms/"}`。日期是更新日，不一定是 URL 中的日期。提交后跑 `npm run sync` 查看生成结果；`python3 tools/build-updates.py --check` 只检查，不写文件。

> 重定向表里的**带日期的键**（`2022/10/25/…` 那种）是手工补的：合并重复文章时，
> 新文件的日期对不上旧 URL 的日期段，得手写日期才落得准。历次迁移工具重写这张表时
> 都保留这些键，别当成冗余删掉。

## `data/migration/` 里的迁移台账

2026-11-17 与 2026-11-26 两轮目录树搬家留下的对照表。它们**看起来像备份，其实不是** ——
每一份都是活的输入，被工具链读着：

| 文件 | 谁读它 | 读来干什么 |
| --- | --- | --- |
| `migration-moves-2026-11-17.json` | `tests/test_review_records.py` | 第一轮搬家（`cluster/` → `distributed/`）的旧路径 → 新路径 |
| `migration-moves.json` | 同上 | 第二轮搬家（`distributed/foundations/` → `distributed/L1-foundations/`）的旧路径 → 新路径 |
| `tree-migration.json` | `tools/capture-dates.py --map` | 2026-11-17 那轮的**搬运表**（落点、移出、丢弃清单） |
| `learning-path.pre-tree.json` | —— | **搬家前**的规则表快照（旧称赛道/阶段），用来把旧阶段对上新的阶段目录 |
| `postgresql-track-moves.json` | —— | postgresql 合集重排（旧散稿 → L1–L15 主线）的旧路径 → 新路径 |

> 生成与消费这些台账的一次性迁移工具（`migrate-tree.py`、`build-tree-migration.py`、
> `migrate-review-records.py`、`rewire-postgresql-track.py`、`migrate-postgresql-track.py`、
> `rewire-postgresql-refs.py`、`pg_migration.py`，以及已随平台线退役的
> `rewire-publish-outbox.py`、`sync-podcast-spec-stats.py`）在各自任务完成后都已从
> `tools/` 移除；台账本身保留，因为它们是查历史与守日期的唯一凭据。

两轮搬家接成一条链：一篇文章先叫 A，再叫 B，最后叫 C，查 C 的历史时 A 和 B 都得认 ——
所以两张表都要留着，不能只留最后一张。

**为什么要单独放一个子目录**：它们是**一次性的历史**，而 `data/` 其余文件是**每次构建都要读的状态**。
混在一起的后果是：改状态的时候手滑动了台账，审校记录里的「原文路径」就再也对不上了。

## 想跑一次新搬家？

历史上的搬家各有专用工具（均已用完即删）。再搬一次时照同样的套路来：

1. 写一次性脚本按落点规则算出新的搬运表
2. 按表搬，旧路径 → 新路径的映射逐条核对
3. `tools/capture-dates.py --check data/date-overrides.json --map <本轮无则用 tree-migration.json>` 逐篇断言日期没变
4. 把新的对照表写进 `data/migration/`（新表，**不要覆盖旧表** —— 旧表是查历史用的）
5. 收尾：对照表登记进本 README，一次性脚本用完即删，别让它们在 `tools/` 里过夜
