# media/ — 媒介资产登记表

`assets.json`：一条视频/一篇渠道稿一个稳定 `asset_id`，通过 `source_refs` 关联知识体系的**合集 → 系列 → 文档**三级结构。落地 URL 由第一条 `document` 引用（期号母稿）的 permalink 生成，不手写。

```json
{
  "asset_id": "row-lock",
  "source_refs": [
    {"type": "collection", "id": "postgresql"},
    {"type": "series", "id": "postgresql-L05"},
    {"type": "document", "id": "L05-…-postgresql-row-lock-deep-dive"}   ← 第一条是母稿＝落地页
  ],
  "media_outputs": [{"variant": "master-horizontal", "path": "video/artifacts/postgresql/L05/row-lock/master-horizontal.mp4", …}],
  "review_status": "approved"
}
```

## 规矩

- `document` 引用里**第一条是期号母稿**——母稿靠 front matter 的 `episode:` 字段反查（`video/tools/check-media-assets.py` 核对这条顺序）。
- `media_outputs` 的路径约定（2026-12 分层后）：`video/artifacts/<合集>/<系列>/<期>/<variant>.mp4`——合集/系列由母稿派生（`pyv.lineage.artifact_file`），文件名就是 variant 名。首批六期已封存 `video/archive/2026-first-batch/`（守门豁免分层比对）。成片是本机产物，路径只记约定，不入库。
- 标题、口播稿、文案不在这里重复登记——它们的事实来源是 `video/publish/` 与母稿，本表只记身份、来源关联、变体与审校状态。

守门：`python3 video/tools/check-media-assets.py`；根级 `tests/test_media_assets.py` 随 CI 盯同一条接线。
