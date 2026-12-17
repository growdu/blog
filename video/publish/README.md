# publish/ — 发布元数据（各平台文案的正本）

一期一个 `<期号>.json`。**入库的是事实，不入库的是产物**：元数据要评审、要版本化，所以进版本库；成片、发布包都留本机。

每份文件回答「这一期叫什么、封面取哪一帧、各平台的文案是什么」：

```json
{
  "episode": "row-lock",
  "title": "…",
  "url": "https://growdu.cn/…",     ← 落地页，必须等于按登记表生成的那条
  "cover_at": 17.0,
  "channels": { "title": "…", "description": "…", "topics": ["…"] },
  "bilibili": { "title": "…", "description": "…", "tags": ["…"], "tid": 230, … }
}
```

## 规矩

- **缺一个字段就报错**，绝不静默补默认值——补出来的默认值会让「作者忘了写」变得无声无息。
- `url` 是落地页：由 `media/assets.json` 的登记表生成、这里核对，两边对不上就是有一边过期了（`tools/check-media-assets.py` 会红）。
- 改了这里的文案，出包重新跑一遍；不要手改 `out/` 里的发布包。

登记完整性与链接一致性由 `video/tools/check-media-assets.py` 和根级 `tests/test_media_assets.py` 守。
