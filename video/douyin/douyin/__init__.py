"""抖音 adapter。

抖音**有**公开发布接口（`upload_video` + `create_video`），但那要开放平台
应用的主体资质——官方「适用范围」写的是党政机关或事业单位，个人主体批不下来
（见 `douyin/docs/00-设计.md`）。所以这一档是 `manual`：自动出包（成片 + 封面
+ 文案 + 清单），浏览器自动化上传（`video/automation`），人工确认发布。

本包与 `video/channels/`、`video/bilibili/` 平级、互不引用，也不 import
站点侧的包。

`pyv` 住在 `video/pyv/` 下面，没有装成 wheel，所以这里把 `video/` 挂上
`sys.path`——adapter 只**读** `pyv.epmeta` 与 `pyv.preflight`，不修改
其他 video 侧模块。
"""
from __future__ import annotations

import sys
from pathlib import Path

# video/douyin/douyin/__init__.py → parents[3] 是仓库根
REPO_ROOT = Path(__file__).resolve().parents[3]
VIDEO_DIR = REPO_ROOT / "video"

if str(VIDEO_DIR) not in sys.path:
    sys.path.insert(0, str(VIDEO_DIR))
