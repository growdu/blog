"""PostgreSQL 赛道重排后，把所有「引用」重新对准新位置。

用法（在仓库根跑）：
    .venv/bin/python tools/rewire-postgresql-refs.py [--dry-run]

搬迁把文章从 ``L7-logical-replication/`` 这样的旧目录挪到了
``L14-replication-logical/`` 这样的新目录。文章**内容一个字没动**，
所以正文里那些相对链接（``../postgresql-mvcc/index.html``）还指着
旧位置——搬迁后它们要么 404，要么指到另一篇同名的文章上。

本工具按**旧→新映射**把引用逐条重算：

1. **链接**：在**旧位置**解析链接文本（内容没变，位置变了），查到新
   位置后按新位置重算相对路径。链接的书写形式（``.md`` / ``index.html``
   / 目录斜杠）保持不变——文章的类型没变，形式就不用变。
2. **指向被清理文章的链接**：改指到主题最接近的保留文章（对照表在
   ``tools/pg_migration.py`` 里，与清理脚本共用）。

旧→新映射来自 ``data/migration/postgresql-track-moves.json``——那是
迁移脚本算出来的归宿，是唯一的事实来源。附件的位置也由它给出，
本工具只**核对**（搬是迁移脚本干的活）。
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import pg_migration  # noqa: E402  被删文章的「去处」对照表（与 prune 共用）

REPO = pathlib.Path(__file__).resolve().parents[1]
DOCS = REPO / "docs"
TRACK_REL = "docs/source-tracks/postgresql"
MOVES = REPO / "data/migration/postgresql-track-moves.json"


def load_moves() -> tuple[dict[str, str], dict[str, str]]:
    """文章与附件的旧→新映射（docs 相对路径）。"""
    data = json.loads(MOVES.read_text(encoding="utf-8"))
    articles, assets = {}, {}
    for pairs in data["moves"].values():
        for old_rel, new_rel in pairs:
            articles[TRACK_REL + "/" + old_rel] = TRACK_REL + "/" + new_rel
    for old_rel, new_rel in data.get("assets", {}).items():
        assets[TRACK_REL + "/" + old_rel] = TRACK_REL + "/" + new_rel
    return articles, assets


def strip_suffix(rel: str) -> str:
    """把路径归一成「文章身份」：去扩展名、目录型去 /index。

    ``a/b/index.md``、``a/b/index.html``、``a/b/`` 和 ``a/b`` 指同一篇。
    """
    rel = rel.rstrip("/")
    for ext in (".md", ".html", ".htm"):
        if rel.endswith(ext):
            rel = rel[: -len(ext)]
            break
    if rel.endswith("/index"):
        rel = rel[: -len("/index")]
    return rel


def build_index(mapping: dict[str, str]) -> dict[str, str]:
    """按文章身份查的索引：旧身份 → 新路径。"""
    out = {}
    for old, new in mapping.items():
        out.setdefault(strip_suffix(old), new)
    return out


def rewrite_links(text: str, old_file: str, new_file: str,
                  by_rel: dict[str, str]) -> tuple[str, list[tuple[str, str]]]:
    """把正文里的相对链接按旧→新映射重算。

    ``old_file`` 是这篇文件搬迁前的位置（没搬过就是 ``new_file``）。
    链接文本在旧位置解析才有意义——内容没改，位置改了。
    """
    changed: list[tuple[str, str]] = []
    old_dir = os.path.dirname(old_file)
    new_dir = os.path.dirname(new_file)

    def resolve(target: str) -> str | None:
        raw = target.split("#")[0].split("?")[0]
        if not raw:
            return None
        if raw.startswith(("http://", "https://", "mailto:", "//", "data:")):
            return None
        if raw.startswith("/"):
            return None
        return os.path.normpath(os.path.join(old_dir, raw))

    def rebuild(target: str, mapped_abs: str) -> str:
        """按原链接的书写形式，生成指向新位置的新链接。

        ``rel`` 是**目录**的相对路径，文件名另算 —— 把含扩展名的完整
        路径当目录用，会拼出 ``xxx.md.md`` 这种东西。
        """
        is_dir = os.path.basename(mapped_abs).startswith("index.") and \
            mapped_abs.endswith((".md", ".html", ".htm"))
        target_dir = os.path.dirname(mapped_abs)
        rel = os.path.relpath(target_dir, new_dir)
        if rel == ".":
            rel = ""
        if not rel.startswith("."):
            rel = "./" + rel
        if target.endswith("/"):
            return rel + "/"
        if is_dir:
            # 目录型文章：写成 index.html / index.md 两种形式都认
            if target.endswith(".md"):
                return rel + "/index.md"
            if target.endswith(".html"):
                return rel + "/index.html"
            return rel + "/"
        # 文件型文章：文件名不变，扩展名用仓库里的那个（``.md``）。
        # 写成 ``.html`` 的话，sync-hexo 会把 slug 当成 HTML 文章加上
        # ``-html`` 后缀，链接就指到一篇不存在的文章上。
        name = os.path.basename(mapped_abs)
        return rel + name if rel.endswith("/") else rel + "/" + name

    def repl(m: re.Match) -> str:
        label, target, tail = m.group(1), m.group(2), m.group(3)
        resolved = resolve(target)
        if resolved is None:
            return m.group(0)
        hit = by_rel.get(strip_suffix(resolved))
        if hit is None:
            return m.group(0)
        new_target = rebuild(target, hit)
        if new_target == target:
            return m.group(0)
        changed.append((target, new_target))
        return f"{label}({new_target}{tail})"

    out = pg_migration.INLINE_LINK_RE.sub(repl, text)

    def repl_ref(m: re.Match) -> str:
        prefix, target, tail = m.group(1), m.group(2), m.group(3)
        resolved = resolve(target)
        if resolved is None:
            return m.group(0)
        hit = by_rel.get(strip_suffix(resolved))
        if hit is None:
            return m.group(0)
        new_target = rebuild(target, hit)
        if new_target == target:
            return m.group(0)
        changed.append((target, new_target))
        return f"{prefix}{new_target}{tail}"

    out = pg_migration.REF_DEF_RE.sub(repl_ref, out)
    return out, changed


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true",
                    help="只报告要改什么，不动文件")
    args = ap.parse_args()

    articles, assets = load_moves()

    # 附件位置核对：搬是迁移脚本干的活，这里只查有没有搬歪
    misplaced = []
    for old, new in sorted(assets.items()):
        if not (REPO / new).exists():
            misplaced.append((old, new))
    if misplaced:
        print("附件没在映射说的位置上：%d 个" % len(misplaced))
        for old, new in misplaced:
            print("  %s -> %s" % (old, new))

    # 全文映射：文章 + 附件 + 被删文章的「去处」
    full = dict(articles)
    full.update(assets)
    for old_rel, target_rel in pg_migration.DELETED_REPLACEMENTS.items():
        old_abs = TRACK_REL + "/" + old_rel
        target_abs = TRACK_REL + "/" + target_rel
        new_abs = articles.get(target_abs)
        if new_abs:
            full[old_abs] = new_abs
    by_rel = build_index(full)

    # 反向：当前磁盘位置 → 旧位置（解析链接时要用旧位置）
    reverse = {new: old for old, new in full.items()}

    touched = 0
    total_links = 0
    for path in sorted(DOCS.rglob("*.md")):
        rel_new = str(path.relative_to(REPO))
        rel_old = reverse.get(rel_new, rel_new)
        text = path.read_text(encoding="utf-8", errors="replace")
        out, changed = rewrite_links(text, rel_old, rel_new, by_rel)
        if not changed:
            continue
        total_links += len(changed)
        touched += 1
        if args.dry_run:
            print("  [试] %s：改 %d 条" % (rel_new, len(changed)))
        else:
            path.write_text(out, encoding="utf-8")

    print("链接重算：%d 个文件、%d 条链接" % (touched, total_links))
    return 0


if __name__ == "__main__":
    sys.exit(main())
