# bilibili/ — B 站出包管线

两档：现在跑的是 `manual`（出包 + 人工上传），`ARC_BASE` 权限开通后同一套代码改一档到 `api_publish`（直接投稿）。字幕事件从 storyboard 生成 `.srt` 随包交付；`tid`、版权档位写在发布元数据里，不硬编码。

## 用法

在包的上一级（本目录）调用：

```bash
cd video/bilibili
python -m bilibili.cli package <期号>                    # 出包（默认落分层树 packages/bilibili/）
python -m bilibili.cli status <期号>                     # 看这一期的状态
python -m bilibili.cli mark published <期号> --url <链接>  # 传完后回填
```

包的落点：默认按登记表派生分层目录 `video/artifacts/<合集>/<系列>/<期>/packages/bilibili/`（一期一目录）；`--out <根>` 显式覆盖时保持老语义 `<根>/<期号>/`；未登记的期回退 `out/<期号>/`。

依赖：`pip install -r requirements/video.txt`，另需本机有 ffmpeg。

## 测试

```bash
pytest video/bilibili/tests    # 65 例；夹具会用 ffmpeg 真造小视频
```

## 规矩

- 标签是英文逗号分隔的一串（不是 `#` 井号）——平台收到的就是这个形状。
- 发布档位由 `video/capabilities/bilibili.toml` 的 `automation` 说了算，不写死。
- 快照与视频号那边**字段完全一致**，只有 `platform` 不同——契约测试盯着两边不漂。
- 简介末尾附系统生成的落地链接（与视频号共用 `pyv.sources`），清单给出来源行；
  249 字预算要给链接留位置，超限改元数据、出包不截断。
- 标题模板是完整形态 `{合集}｜{系列}.{序号} {期标题}`；偏差由检查器告警，
  历史期次不回改——建议标题见
  `python3 video/tools/check-media-assets.py --suggest-titles`。

设计细节见 [docs/00-设计.md](docs/00-设计.md)。
