# douyin/ — 抖音出包管线

抖音**有**公开发布接口，但发布能力的主体资质只开放给党政机关/事业单位——个人主体批不下来，所以这一档是 `manual`：自动出包（竖版成片 + 双封面 + 文案 + 清单），浏览器自动化上传（`video/automation`，`douyin-publish` 子命令），人工确认发布。

## 用法

在包的上一级（本目录）调用：

```bash
cd video/douyin
python -m douyin.cli package <期号>                        # 出包（默认落分层树 packages/douyin/）
python -m douyin.cli status <期号>                         # 看这一期的状态
python -m douyin.cli mark drafted <期号>                   # 平台点过「暂存」后回填
python -m douyin.cli mark published <期号> --url <链接>     # 发表后回填
```

包的落点：默认按登记表派生分层目录 `video/artifacts/<合集>/<系列>/<期>/packages/douyin/`（一期一目录）；`--out <根>` 显式覆盖时保持老语义 `<根>/<期号>/`；未登记的期回退 `out/<期号>/`。

依赖：`pip install -r requirements/video.txt`，另需本机有 ffmpeg。

## 规矩

- **唯一竖版线**：成片只认登记表的 `vertical-no-brand` 变体（9:16 无品牌导流版，分层树 `video/artifacts/<合集>/<系列>/<期>/` 下）——横版在抖音信息流吃亏，带品牌字标与 growdu.cn 胶囊的版本会被判「过度营销 + 站外引流」。
- **简介一律不附链接**：平台禁站外引流，`contract.check_no_outbound` 五条正则（网址/域名/微信/QQ/电话）是文案闸。知识来源（合集 / 系列第 N/M 章 / 来源文章 / 前后期）只落在 `publish.md` 清单与 `meta.json` 的 `source` 段——那两处是本地产物，与视频号/B 站共用同一份 `pyv.sources`。
- **草稿档**（`drafted`）：平台点「暂存」后草稿真的暂存了，但**没有草稿箱列表**，直接开草稿编辑页是空编辑器，草稿也可能消失——`mark drafted` 只是把状态如实记下来，不保证找回。
- 超限不截断：标题 30 字 / 描述编辑预算 500 字 / 话题 5×15（`video/capabilities/douyin.toml`），超限报错改元数据。
- 标题模板与视频号同款紧凑形态 `{系列}.{序号} {期标题}`；偏差由检查器告警，历史期次不回改。

设计细节见 [docs/00-设计.md](docs/00-设计.md)；上传自动化见 `video/automation/docs/00-设计.md`。
