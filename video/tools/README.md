# tools/ — 视频线自己的工具

目前只有一个脚本：`check-media-assets.py`，校验媒介资产登记表与知识体系的接线。视频是媒介资产，必须能追溯回知识体系——登记错了、漏了、跟 `video/publish/` 里的元数据对不上，这里就要红。

## 用法

```bash
python3 video/tools/check-media-assets.py        # 人读的输出
python3 video/tools/check-media-assets.py --json # 机器读的输出
```

检查四件事：

1. **登记表本身**——`source_refs` 指向的合集/系列/文档真实存在，层级对得上，文章有 permalink、源文件在。
2. **登记完整性**——每个有发布元数据的期次都在登记表里（漏登记的期次出包时没有来源链接）。
3. **落地链接一致**——`video/publish/<期号>.json` 的 `url` 必须等于按登记表生成的那条。
4. **成片路径约定**——变体路径落在 `video/out/` 下，且与期号对得上。

有 error 级问题时退出码非零；根级 `tests/test_media_assets.py` 在 CI 里跑同一套断言（含「校验器自己也要能失败」的注入用例）。

这里只放**视频线专用**的工具；站点侧的工具在根级 `tools/`。
