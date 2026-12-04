"""PostgreSQL 赛道重排：把 207 篇按 20 个阶段搬迁到新目录。

用法（在仓库根跑）：
    .venv/bin/python tools/migrate-postgresql-track.py

做三件事：
1. 按设计文档的归属清单（review/specs/2026-12-04-postgresql-track-tree-design.md
   §2.1.1）算出每篇文章属于哪个新阶段；
2. 用 ``git mv`` 把文章**与它的附件**（同目录的图片等）一起搬到新目录；
3. 顺带产出搬迁映射（``data/migration/postgresql-track-moves.json``），
   供重定向、date-overrides、审校记录等后续接线用。

判据：文章主题 > 源码引用分布 > 原目录位置（见设计文档 §1.4）。
"""
from __future__ import annotations

import collections
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import pg_migration  # noqa: E402  附件定位规则（与 rewire 共用同一份）

REPO = pathlib.Path(__file__).resolve().parents[1]
TRACK = REPO / "docs/source-tracks/postgresql"
SPEC = REPO / "review/specs/2026-12-04-postgresql-track-tree-design.md"
RULES = REPO / "data/learning-path.json"

# 附件：跟着文章一起搬
ATTACH_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".pptx", ".pdf"}


def parse_spec() -> tuple[dict, dict]:
    """从设计文档解析：阶段表 + 每篇文章的归属。"""
    text = SPEC.read_text(encoding="utf-8")
    table = {}
    for line in text.split("\n"):
        m = re.match(
            r"^\| \*\*(L\d\d)\*\* \| `([^`]+)` \| ([^|]+?) \| `([^`]+)` \| (\d+) \|",
            line)
        if m:
            table[m.group(1)] = {
                "module": m.group(2),
                "title": m.group(3).strip(),
                "src": m.group(4),
                "count": int(m.group(5)),
            }
    section = text.split("### 2.1.1")[1].split("### 2.2")[0]
    assign = {}
    current = None
    for line in section.split("\n"):
        m = re.match(r"^### (L\d\d) ", line)
        if m:
            current = m.group(1)
            continue
        m = re.match(r"^- `(.+)`$", line.strip())
        if m and current:
            assign[m.group(1)] = current
    return table, assign


def stage_dirs(table: dict) -> dict:
    """阶段 id → 新目录名（L01-main 这种）。"""
    out = {}
    for sid, meta in table.items():
        module = meta["module"].replace("/", "-").replace(" ", "-")
        out[sid] = "%s-%s" % (sid, module)
    return out


def main() -> int:
    table, assign = parse_spec()
    dirs = stage_dirs(table)

    # 磁盘上每篇文章的相对路径（相对 TRACK）
    articles = {}
    for p in sorted(TRACK.rglob("*.md")):
        if p.name == "_index.md":
            continue
        rel = str(p.relative_to(TRACK))
        key = rel.split("/", 1)[1] if "/" in rel else rel
        articles[key] = rel

    missing = [k for k in assign if k not in articles]
    if missing:
        print("归属清单里有文章在磁盘上找不到：", file=sys.stderr)
        for m in missing:
            print("  " + m, file=sys.stderr)
        return 1

    # 阶段 → [(旧相对路径, 新相对路径)]
    moves = collections.defaultdict(list)
    for key, sid in assign.items():
        old_rel = articles[key]
        parts = old_rel.split("/")
        sub = "/".join(parts[1:]) if len(parts) > 1 else parts[0]
        moves[sid].append((old_rel, "%s/%s" % (dirs[sid], sub)))

    # 附件：跟着「引用它的文章」走。图片不叫 image-1.png，它叫
    # 「被某一篇文章引用的那张图」——搬家时得跟着那篇文章走。
    # 规则见 tools/pg_migration.py（与 rewire 脚本共用）。
    #
    # 关键：附件的目标位置必须在**搬迁之前**算出来。搬完再算，
    # 磁盘上已经是新结构，读不到旧正文里的引用了。
    old_assets = []
    for p in sorted(TRACK.rglob("*")):
        if p.is_file() and p.suffix.lower() != ".md":
            old_assets.append(str(p.relative_to(TRACK)))
    article_map = {}
    for sid, items in moves.items():
        for old_rel, new_rel in items:
            article_map[old_rel] = new_rel

    def read_body(old_rel: str) -> str:
        p = TRACK / old_rel
        if not p.is_file():
            return ""
        return p.read_text(encoding="utf-8", errors="replace")

    asset_map = pg_migration.locate_assets(old_assets, article_map, read_body)

    by_old_dir = collections.defaultdict(list)
    for sid, items in moves.items():
        for old_rel, new_rel in items:
            by_old_dir[old_rel.split("/")[0]].append((old_rel, new_rel))

    moved = 0
    for sid in sorted(moves):
        new_dir = TRACK / dirs[sid]
        new_dir.mkdir(parents=True, exist_ok=True)
        for old_rel, new_rel in moves[sid]:
            src = TRACK / old_rel
            dst = TRACK / new_rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            r = subprocess.run(["git", "mv", "--", str(src), str(dst)],
                               capture_output=True, text=True)
            if r.returncode:
                print("搬不了 %s：%s" % (old_rel, r.stderr.strip()[:80]),
                      file=sys.stderr)
                return 1
            moved += 1

    # 附件：按算好的目标搬
    attach_moved = 0
    for old_rel, new_rel in sorted(asset_map.items()):
        src = TRACK / old_rel
        dst = TRACK / new_rel
        if not src.exists():
            continue
        if src.resolve() == dst.resolve():
            attach_moved += 1
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            continue
        r = subprocess.run(["git", "mv", "--", str(src), str(dst)],
                           capture_output=True, text=True)
        if r.returncode == 0:
            attach_moved += 1

    # 清掉空掉的旧目录
    for old_dir in sorted(by_old_dir):
        p = TRACK / old_dir
        if p.exists() and not any(f.is_file() for f in p.rglob("*")):
            shutil.rmtree(p, ignore_errors=True)

    # 「旧路径 → 新路径」的完整映射，**docs 相对**。
    # 审校记录要靠它追溯历史：记录里写的「合入提交」改的是旧路径，
    # 目录搬了家之后，提交里的路径不会跟着变 —— 只认新路径，就会把
    # 「文章搬了家」误判成「合入记录是假的」。
    # **相对 docs/**（不带 docs/ 前缀）—— 与前两轮迁移表
    # （migration-moves*.json）同一形态，追溯链才接得上。
    prefix = "source-tracks/postgresql/"
    renames = {}
    for sid in sorted(moves):
        for old_rel, new_rel in moves[sid]:
            renames[prefix + old_rel] = prefix + new_rel
    for old_rel, new_rel in asset_map.items():
        renames[prefix + old_rel] = prefix + new_rel

    out = REPO / "data/migration/postgresql-track-moves.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({
        "dirs": dirs,
        "moves": {sid: moves[sid] for sid in sorted(moves)},
        "assets": {k: asset_map[k] for k in sorted(asset_map)},
        "renames": {k: renames[k] for k in sorted(renames)},
        "articles": {k: articles[k] for k in sorted(articles)},
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    print("搬迁文章 %d 篇、附件 %d 个" % (moved, attach_moved))
    for sid in sorted(moves):
        print("  %s → %s/  (%d 篇)"
              % (sid, dirs[sid], len(moves[sid])))
    print("映射写到 %s" % out.relative_to(REPO))
    return 0


if __name__ == "__main__":
    sys.exit(main())
