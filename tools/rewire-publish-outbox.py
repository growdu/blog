"""把发布快照里的 ``content_id`` 跟着赛道重排一起搬。

用法（在仓库根跑）：
    .venv/bin/python tools/rewire-publish-outbox.py [--dry-run]

**为什么这一步不能省**

``publish/outbox/*.json`` 里的 ``content_id`` 是发布层的**幂等键** ——
``OutboxIndex.is_published(content_id, platform)`` 拿它判「这篇在这个平台上
是不是已经发过了」。文章搬了家而键没跟着搬，那篇就「没发过」：批量发布的
时候它会**再发一遍**。

它同时是站点「发布谱系」的数据源 —— ``tools/build-publish-index.py`` 把它
汇总成 ``source/_data/publish_index.json``，文章页据此显示「发到了哪些平台」。
键对不上，页面上的发布记录就对不上。

**只搬「文章还在」的那些**：清理掉的文章保留旧键 —— 那是「曾经发过这一篇」的
历史记录，而文章已经不在了，不会再被选中发布。

``package_dir`` 是「当时把包写到了哪儿」，属于历史事实，不动。
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

REPO = pathlib.Path(__file__).resolve().parents[1]
DOCS = REPO / "docs"
OUTBOX = REPO / "publish" / "outbox"
MOVES = REPO / "data" / "migration" / "postgresql-track-moves.json"
TRACK_PREFIX = "source-tracks/postgresql/"

sys.path.insert(0, str(REPO / "publish"))
from publishkit.episode import content_id_for_draft  # noqa: E402
from publishkit.schedule import snapshot_name  # noqa: E402


def load_renames() -> dict[str, str]:
    """旧路径（相对 docs/，带扩展名）→ 新路径（同形态）。"""
    if not MOVES.is_file():
        return {}
    data = json.loads(MOVES.read_text(encoding="utf-8"))
    return data.get("renames") or {}


def moved_content_id(content_id: str, renames: dict[str, str]) -> str | None:
    """这个 content_id 搬迁后的新 content_id；搬不动就 None。

    content_id 不带扩展名，而映射表的键带 —— 两种形态都试。
    """
    for candidate in (content_id + ".md", content_id + "/index.md"):
        new_path = renames.get(candidate)
        if new_path:
            # 新 id 由发布层自己算，不在这里复现它的口径
            return content_id_for_draft(DOCS / new_path, DOCS)
    return None


def article_exists(content_id: str) -> bool:
    """这个 content_id 现在还有没有对应的文章。"""
    return ((DOCS / content_id / "index.md").is_file()
            or (DOCS / (content_id + ".md")).is_file())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    renames = load_renames()
    if not renames:
        print("没有搬迁映射表，跳过", file=sys.stderr)
        return 1

    moved = 0
    kept = 0
    for path in sorted(OUTBOX.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        content_id = data.get("content_id")
        if not isinstance(content_id, str) or not content_id.startswith(TRACK_PREFIX):
            continue
        if article_exists(content_id):
            kept += 1
            continue
        new_id = moved_content_id(content_id, renames)
        if new_id is None or not article_exists(new_id):
            # 文章已经被清理掉了 —— 这是「曾经发过」的历史记录，键不动。
            kept += 1
            continue

        platform = data.get("platform") or path.stem.rsplit("__", 1)[-1]
        target = OUTBOX / snapshot_name(new_id, platform)
        data["content_id"] = new_id
        if not args.dry_run:
            target.write_text(
                json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)
                + "\n", encoding="utf-8")
            if target != path:
                path.unlink()
        moved += 1

    print("发布快照：%d 条 content_id 跟着搬走，%d 条不动" % (moved, kept))
    return 0


if __name__ == "__main__":
    sys.exit(main())
