"""B站 adapter。

两档：现在跑的是 `manual`（出包 + 人工上传），
`ARC_BASE` 权限开通后同一套代码改一档到 `api_publish`（直接投稿）。

本包与 `video/channels/` 平级、互不引用，也不 import 站点侧的包。
只读 `video/publish/<EP>.json`（这一期怎么自我介绍）与
`video/capabilities/bilibili.toml`（平台认什么）。

`pyv` 住在 `video/pyv/` 下面，没有装成 wheel，所以这里把 `video/` 挂上
`sys.path`——adapter 只**读** `pyv.epmeta` 与 `pyv.preflight`，不修改
其他 video 侧模块。
不挂的话，`python3 -m bilibili.cli` 会直接报
`ModuleNotFoundError: No module named 'pyv'`——规格里写着的调用方式根本用不了。
"""
from __future__ import annotations

import sys
from pathlib import Path

# video/bilibili/bilibili/__init__.py → parents[3] 是仓库根
REPO_ROOT = Path(__file__).resolve().parents[3]
VIDEO_DIR = REPO_ROOT / "video"

if str(VIDEO_DIR) not in sys.path:
    sys.path.insert(0, str(VIDEO_DIR))
