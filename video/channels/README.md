# channels/ — 视频号出包管线

视频号**没有面向普通创作者的公开发布接口**，所以这一档是 `manual`：自动出包（成片 + 封面 + 文案 + 清单），人工点发布，发完用 `mark` 回填状态。包里带知识来源行——简介末尾的落地链接由登记表生成，不手写。

## 用法

在包的上一级（本目录）调用：

```bash
cd video/channels
python -m channels.cli package <期号>                    # 出包（默认落分层树 packages/channels/）
python -m channels.cli status <期号>                     # 看这一期的状态
python -m channels.cli mark published <期号> --url <链接>  # 发完后回填
```

包的落点：默认按登记表派生分层目录 `video/artifacts/<合集>/<系列>/<期>/packages/channels/`（一期一目录）；`--out <根>` 显式覆盖时保持老语义 `<根>/<期号>/`；未登记的期回退 `out/<期号>/`。

依赖：`pip install -r requirements/video.txt`，另需本机有 ffmpeg。

## 测试

```bash
pytest video/channels/tests    # 60 例；夹具会用 ffmpeg 真造小视频
```

## 规矩

- 元数据只读 `video/publish/<期号>.json`，缺一个字段就报错，不静默补默认值。
- 文案超限不裁剪，让 `pyv.epmeta` 报错去改元数据。
- 简介末尾附系统生成的落地链接（与 B 站共用 `pyv.sources`）；清单给出来源行
  （合集 / 系列第 N/M 章 / 来源文章 / 前后期），措辞对齐公众号文末导航块。
- 标题模板是紧凑形态 `{系列}.{序号} {期标题}`（16 字实测上限放不下合集名）；
  偏差由检查器告警，历史期次不回改——建议标题见
  `python3 video/tools/check-media-assets.py --suggest-titles`。
- 状态快照写 `outbox/`（本机运行状态，不入库）；`package_dir` 记相对路径。
- 本包与 `video/bilibili/` 平级、互不引用；只读 `pyv`，不碰站点侧。

设计细节见 [docs/00-设计.md](docs/00-设计.md)。
