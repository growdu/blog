"""视频号 adapter。

视频号**没有面向普通创作者的公开发布接口**，所以这一档是 `manual`：
自动出包（成片 + 封面 + 文案 + 清单），人工点发布。

本包与 `video/bilibili/` 平级、互不引用，也不 import 站点侧的包。

`pyv` 住在 `video/pyv/` 下面，没有装成 wheel，所以这里把 `video/` 挂上
`sys.path`——adapter 只**读** `pyv.epmeta` 与 `pyv.preflight`，不修改
其他 video 侧模块。
"""
from __future__ import annotations

import sys
from pathlib import Path

# video/channels/channels/__init__.py → parents[3] 是仓库根
REPO_ROOT = Path(__file__).resolve().parents[3]
VIDEO_DIR = REPO_ROOT / "video"

if str(VIDEO_DIR) not in sys.path:
    sys.path.insert(0, str(VIDEO_DIR))
