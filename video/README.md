# video/ — 视频线

把一条成片发上平台所需的全部东西：三个平台的出包管线、上传自动化、共享的元数据/预检/溯源模块、六期的发布元数据、平台能力声明、媒介资产登记表与守门工具。2026-12 从 aiv 线（`master_aiv` 分支）迁入；渲染引擎不在本仓库——成片是在那台机器上合成好的。

## 目录地图

| 目录 | 是什么 |
| --- | --- |
| `channels/` | 视频号出包管线（manual 档：出包 + 人工发布） |
| `bilibili/` | B 站出包管线（manual 档；ARC_BASE 权限开通后可升 api_publish） |
| `douyin/` | 抖音出包管线（manual 档：竖版 9:16 无品牌版；个人主体拿不到开放平台凭据，上传走浏览器自动化） |
| `automation/` | 浏览器上传自动化（playwright 驱动 + 各平台 flow + 选择器表；依赖单列 `automation/requirements.txt`，未装则相关测试自动跳过） |
| `pyv/` | 三个包共享的只读模块：epmeta / preflight / lineage / sources |
| `publish/` | 六期发布元数据——每期在各平台怎么自我介绍的正本 |
| `capabilities/` | 平台能力声明：文本限额、发布档位 |
| `media/` | 媒介资产登记表（`assets.json`）：视频 ↔ 知识体系的关联 |
| `tools/` | `check-media-assets.py`：登记表与知识体系接线的守门 |

## 不入库的东西

本机产物分三棵树（2026-12 重启出片起，见 design/video-产物目录规划.md）：**产出物**（成片变体）按 合集/系列/期 落 `video/artifacts/`；**中间产物**（storyboard/build/抽帧）落 `video/work/`，可整树清空重算；首批六期的扁平旧产物整体封存在 `video/archive/2026-first-batch/`。**发布包收进期目录**：`artifacts/<合集>/<系列>/<期>/packages/<平台>/`（可重算半成品，`--out` 显式覆盖时保持老语义），状态快照在各包的 `outbox/`。入库的只有事实（元数据、登记表、状态约定），不是产物。

## 接线到知识体系

一条视频必须能追溯回知识体系：登记表（`media/assets.json`）的 `source_refs` 指向合集 → 系列 → 文档，落地 URL 由它生成，不手写。三个平台的出包共用 `pyv/sources.py`：清单给出来源行（合集 / 系列第 N/M 章 / 来源文章 / 前后期，措辞对齐公众号文末导航块），B 站与视频号的简介末尾附生成的落地链接——**抖音例外**：平台禁站外引流，简介不附链接，来源只进清单与 meta.json。标题有公众号同款模板（B 站完整形态、视频号/抖音紧凑形态），偏差由检查器告警——历史期次不回改，新期照模板写。守门：

```bash
python3 video/tools/check-media-assets.py                # 有 error 退出码非零
python3 video/tools/check-media-assets.py --suggest-titles  # 每期两平台的模板建议标题
```

根级 `tests/test_media_assets.py` 随 site-guard 进 CI，盯同一条接线。
