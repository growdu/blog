"""发布快照的「幂等键」必须跟着文章搬家。

**背景**
------
``publish/outbox/*.json`` 里的 ``content_id`` 是发布层的**幂等键**：
``OutboxIndex.is_published(content_id, platform)`` 拿它判「这篇在这个平台上
是不是已经发过了」。文章搬了家而键没跟着搬，那篇就「没发过」——批量发布的
时候它会**再发一遍**。

它同时是站点「发布谱系」的数据源：``tools/build-publish-index.py`` 把它汇总成
``source/_data/publish_index.json``，文章页据此显示「发到了哪些平台」。键对不
上，页面上的发布记录就对不上。

2026-12-04 PostgreSQL 赛道重排（8 个阶段 → 20 个）时漏了这一步：195 条快照的
content_id 还指着 ``L4-transaction-mvcc/…`` 那样的旧路径。**没有任何测试会红**
——发布层不跑根级测试，根级测试也不看 outbox。

**这条守卫盯什么**
-----------------
1. **键不许过期**：一个 content_id 要么就是文章现在的路径，要么是「迁移时存在、
   之后被清理」的文章的路径 —— 后者是「曾经发过」的历史记录，文章已经不在了，
   不会被再选中发布。
2. **文件名要跟键一致**：快照文件名由 ``snapshot_name(content_id, platform)``
   生成（``publishkit/schedule.py``）。键改了名没改，下次发布会写出第二个文件，
   于是「一篇两个快照」。

**为什么只查 postgresql**
-----------------------
只有这条赛道搬过家。别的赛道的文章路径没变，键自然对得上。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCS_ROOT = REPO_ROOT / "docs"
OUTBOX_ROOT = REPO_ROOT / "publish" / "outbox"
MOVES_FILE = REPO_ROOT / "data" / "migration" / "postgresql-track-moves.json"
TRACK_PREFIX = "source-tracks/postgresql/"

sys.path.insert(0, str(REPO_ROOT / "publish"))
from publishkit.episode import content_id_for_draft  # noqa: E402
from publishkit.schedule import snapshot_name  # noqa: E402


def _renames() -> dict[str, str]:
    """旧路径（相对 docs/，带扩展名）→ 新路径（同形态）。"""
    data = json.loads(MOVES_FILE.read_text(encoding="utf-8"))
    return data.get("renames") or {}


def _article_exists(content_id: str) -> bool:
    """这个 content_id 现在还有没有对应的文章。"""
    return ((DOCS_ROOT / content_id / "index.md").is_file()
            or (DOCS_ROOT / (content_id + ".md")).is_file())


def _moved_content_id(content_id: str, renames: dict[str, str]) -> str | None:
    """这个 content_id 搬迁后的新 content_id；搬不动就 None。"""
    for candidate in (content_id + ".md", content_id + "/index.md"):
        new_path = renames.get(candidate)
        if new_path:
            return content_id_for_draft(DOCS_ROOT / new_path, DOCS_ROOT)
    return None


def _snapshots() -> list[tuple[Path, dict]]:
    out = []
    for path in sorted(OUTBOX_ROOT.glob("*.json")):
        out.append((path, json.loads(path.read_text(encoding="utf-8"))))
    return out


def test_outbox_keys_are_not_left_behind_by_the_track_move():
    """幂等键不许指着搬家前的旧路径 —— 那会让「发过了」变成「没发过」。"""
    renames = _renames()
    stale = []
    for path, data in _snapshots():
        content_id = data.get("content_id")
        if not isinstance(content_id, str) or not content_id.startswith(TRACK_PREFIX):
            continue
        if _article_exists(content_id):
            continue                       # 键就是现在的路径
        new_id = _moved_content_id(content_id, renames)
        if new_id is not None and _article_exists(new_id):
            stale.append((path.name, content_id, new_id))
    assert not stale, (
        "发布快照的 content_id 没跟着搬家 —— 这几篇会被当成「没发过」再发一遍：\n"
        + "\n".join("  %s\n    现在是 %s" % (name, new)
                    for name, _, new in stale[:10]))


def test_snapshot_filenames_match_their_content_id():
    """快照文件名必须由 content_id 生成 —— 否则同一篇会有两个快照文件。"""
    offenders = []
    for path, data in _snapshots():
        content_id = data.get("content_id")
        platform = data.get("platform")
        if not isinstance(content_id, str) or not isinstance(platform, str):
            continue
        expected = snapshot_name(content_id, platform)
        if path.name != expected:
            offenders.append((path.name, expected))
    assert not offenders, (
        "快照文件名与 content_id 对不上（发布时会产生重复快照）：\n"
        + "\n".join("  现在叫 %s\n  应该是 %s" % (name, expected)
                    for name, expected in offenders[:10]))


def test_the_migration_tool_reaches_the_same_keys():
    """迁移工具算出来的新键，必须和守卫算出来的一致。

    两处独立算法（工具里的 ``moved_content_id()`` 与这里）必须同口径 ——
    工具搬了、守卫不认，就等于没搬。
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "rewire_publish_outbox", REPO_ROOT / "tools" / "rewire-publish-outbox.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    renames = _renames()
    for path, data in _snapshots():
        content_id = data.get("content_id")
        if not isinstance(content_id, str) or not content_id.startswith(TRACK_PREFIX):
            continue
        if _article_exists(content_id):
            continue
        new_id = _moved_content_id(content_id, renames)
        if new_id is None or not _article_exists(new_id):
            continue                       # 文章已被清理，历史记录，键不动
        assert module.moved_content_id(content_id, renames) == new_id, (
            f"{path.name}：工具与守卫算出的新键不一致")


def test_the_migration_tool_is_idempotent():
    """迁移工具重跑不再改任何东西。"""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "rewire_publish_outbox", REPO_ROOT / "tools" / "rewire-publish-outbox.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    renames = _renames()
    moved = 0
    for path, data in _snapshots():
        content_id = data.get("content_id")
        if not isinstance(content_id, str) or not content_id.startswith(TRACK_PREFIX):
            continue
        if _article_exists(content_id):
            continue
        new_id = module.moved_content_id(content_id, renames)
        if new_id is not None and _article_exists(new_id):
            moved += 1
    assert moved == 0, (
        "还有 %d 条快照的键是过期的 —— 迁移工具没跑或跑了一半" % moved)
