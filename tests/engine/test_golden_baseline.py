"""golden 基线守卫：``source/`` 构建产物 vs 冻结快照（PR-1 · 详设 §10 阶段 0）。

**为什么要有这条测试**
--------------------
PR-1 冻结的 ``tests/engine/golden/`` 快照（``source/`` 全量清单 + sha256、
三份 ``_data`` JSON 副本）是后续阶段做逐字节对照的唯一底账：阶段 3 的
``python -m blog_builder build`` 产出要和它做文件级 diff，除显式声明的
行为前移外必须零差异（详设 §10-3）。底账本身先要有一个常驻守卫：

- 任何人在 sync 链脚本（``tools/sync-hexo.py`` 等）里动了输出行为——
  哪怕只是顺手改了个 JSON 的缩进或字段顺序——本地跑这条测试当场红，
  逼着把「行为变更」写进 PR 说明并显式刷新快照，而不是无声漂移
  （详设 §11.2：快照更新只允许出现在显式声明行为变更的 PR 中）。
- 快照文件本身被提交，所以漂移在 review 的 diff 里可见。

**为什么 skip 而不是失败**
--------------------
CI 上单测跑在 sync 之前，``source/`` 不存在（gitignored，只有本地
``npm run sync`` 才产出）。没有产物属于环境不满足，不是行为漂移，
``skipif`` 跳过；本地跑过 sync 的机器这条测试永远生效。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GENERATE = REPO / "tests" / "engine" / "golden" / "generate.py"
SOURCE_DIR = REPO / "source"

pytestmark = pytest.mark.skipif(
    not SOURCE_DIR.is_dir(),
    reason="source/ 不存在（CI 单测跑在 sync 之前，无构建产物；本地 npm run sync 后生效）",
)


def test_source_matches_frozen_golden_snapshot():
    """``source/`` 现状必须与已提交 golden 快照逐文件一致。

    走 generate.py 的 ``--check``（只读）：清单比对 + ``_data`` 副本
    逐字节比对；漂移时退出码 1，stdout 列出新增/删除/哈希变化的文件。
    """
    assert GENERATE.is_file(), "golden 生成脚本缺失，PR-1 交付物被动过"
    proc = subprocess.run(
        [sys.executable, str(GENERATE), "--check"],
        capture_output=True,
        text=True,
        cwd=REPO,
    )
    assert proc.returncode == 0, (
        "source/ 与 golden 快照不一致（先确认是否为有意行为变更：是则显式刷新快照，"
        "否则排查 sync 链的不确定性输出）：\n"
        f"{proc.stdout}\n{proc.stderr}"
    )
    assert "OK" in proc.stdout
