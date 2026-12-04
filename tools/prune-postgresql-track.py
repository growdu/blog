"""PostgreSQL 赛道的清理：删 17 篇，补它们旧 URL 的重定向。

用法（在仓库根跑，**在 tools/migrate-postgresql-track.py 之后**）：
    .venv/bin/python tools/prune-postgresql-track.py [--dry-run]

删哪些、为什么删，写在设计文档
``review/specs/2026-12-04-postgresql-track-tree-design.md`` §四——
本脚本只负责照着做，不在这里另记一份。§4.1 空壳（13 篇）、
§4.2 跑题（2 篇）、§4.3 重复（2 篇），共 17 篇。

删掉的东西不能只删了就算：旧 URL 得有个去处，否则老链接点进来是
**软 404**——服务端对未知路径返回首页，HTTP 200、页面完整，探活脚本
看起来一切正常。§4.2 那两篇跑题稿（讲 MySQL 的、讲 TDengine 的）
在本赛道里没有对应物，不给它们安排去处，让它们彻底消失——给一篇
讲 MySQL 的文章挂个 PostgreSQL 的去处，是骗人。

§4.1、§4.3 的 15 篇各自有个「主题上最接近的保留文章」，对照表在
下面 ``REDIRECT_TARGETS`` 里，每条都写了理由。
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import pg_migration  # noqa: E402  被删文章的「去处」对照表（与 rewire 共用）

REPO = pathlib.Path(__file__).resolve().parents[1]
TRACK = REPO / "docs/source-tracks/postgresql"
SPEC = REPO / "review/specs/2026-12-04-postgresql-track-tree-design.md"
MIGRATION = REPO / "data/migration/postgresql-track-moves.json"
P = "source-tracks/postgresql/"

# 旧阶段目录页：8 个，它们对应的是「旧结构」，新结构里没有一比一的对应物
OLD_STAGE_PAGES = [
    "L1-getting-started", "L2-storage-engine", "L3-index-and-query",
    "L4-transaction-mvcc", "L5-wal-and-recovery", "L6-replication-ha",
    "L7-logical-replication", "L8-extensions-perf",
]

REDIRECT_TARGETS = pg_migration.DELETED_REPLACEMENTS


def old_tree() -> list[str]:
    """HEAD 里 postgresql 赛道下的文章（旧结构里的路径，相对赛道根）。"""
    out = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", "HEAD", "--",
         str(TRACK.relative_to(REPO))],
        cwd=REPO, capture_output=True, text=True, check=True).stdout
    prefix = str(TRACK.relative_to(REPO)) + "/"
    return [line[len(prefix):] for line in out.split("\n")
            if line.startswith(prefix) and line.endswith(".md")]


def prune_list() -> list[str]:
    """从设计文档 §四 解析要删的 17 篇（旧结构里的完整路径）。"""
    return pg_migration.prune_targets(
        SPEC.read_text(encoding="utf-8"), old_tree())


def stem(rel: str) -> str:
    """去掉 .md 与目录型文章的 /index —— 规则表、重定向里的路径是展平的。"""
    s = rel[:-3] if rel.endswith(".md") else rel
    if s.endswith("/index"):
        s = s[: -len("/index")]
    return s


def head_dates() -> dict[str, str]:
    """HEAD 版 date-overrides：旧路径的日期（重定向的键要用）。"""
    out = subprocess.run(["git", "show", "HEAD:data/date-overrides.json"],
                         cwd=REPO, capture_output=True, text=True).stdout
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return {}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    mig = json.loads(MIGRATION.read_text(encoding="utf-8"))
    old2new = {}
    for pairs in mig["moves"].values():
        for old_rel, new_rel in pairs:
            old2new[old_rel] = new_rel

    targets = prune_list()
    print("设计文档 §四 要删 %d 篇" % len(targets))

    removed = 0
    for old_rel in targets:
        new_rel = old2new.get(old_rel)
        path = TRACK / new_rel if new_rel else TRACK / old_rel
        if not path.exists():
            print("  找不到，跳过：%s" % path.name)
            continue
        if args.dry_run:
            print("  [试] 删 %s" % path)
            removed += 1
            continue
        r = subprocess.run(["git", "rm", "-q", "-f", "--", str(path)],
                           capture_output=True, text=True)
        if r.returncode:
            print("删不掉 %s：%s" % (path, r.stderr.strip()[:120]),
                  file=sys.stderr)
            return 1
        removed += 1
    print("  删掉 %d 篇" % removed)

    # 旧阶段目录页：旧结构的一级页，新结构里没有对应物
    pages = 0
    for stage in OLD_STAGE_PAGES:
        p = TRACK / stage / "_index.md"
        if not p.exists():
            continue
        if args.dry_run:
            print("  [试] 删旧阶段页 %s" % p)
        else:
            subprocess.run(["git", "rm", "-q", "-f", "--", str(p)],
                           capture_output=True, text=True)
        pages += 1
    print("  删掉 %d 个旧阶段目录页" % pages)

    # 旧目录清空后剩下的空壳目录
    for stage in OLD_STAGE_PAGES:
        p = TRACK / stage
        if not p.exists():
            continue
        if any(f.is_file() for f in p.rglob("*")):
            continue
        if args.dry_run:
            print("  [试] 删空目录 %s" % p)
        else:
            shutil.rmtree(p, ignore_errors=True)
            subprocess.run(["git", "rm", "-q", "-r", "--cached", "--", str(p)],
                           capture_output=True, text=True)

    # 重定向：旧 URL → 主题最接近的保留文章
    dates = head_dates()
    red_path = REPO / "data/redirects.json"
    redirects = json.loads(red_path.read_text(encoding="utf-8"))
    added = 0
    for old_rel, target_rel in sorted(REDIRECT_TARGETS.items()):
        old_key = P + old_rel
        dt = dates.get(old_key)
        if not dt:
            print("  没有日期，跳过重定向：%s" % old_rel)
            continue
        new_target = old2new.get(target_rel, target_rel)
        key = "%s/%s" % (dt.split(" ")[0], P + stem(old_rel))
        value = P + stem(new_target)
        if redirects.get(key) == value:
            continue
        redirects[key] = value
        added += 1
    if not args.dry_run:
        red_path.write_text(json.dumps(redirects, ensure_ascii=False, indent=2),
                            encoding="utf-8")
    print("重定向：新增 %d 条（共 %d）" % (added, len(redirects)))

    # 被删文章的 date-overrides 条目要跟着删——文章已经不在 disk 上了，
    # 留着这条 override 就是给一篇不存在的文章指定日期。
    # 条目可能记着旧路径，也可能已经记着新路径（重定向接线时改过），两边都试。
    do_path = REPO / "data/date-overrides.json"
    dates_now = json.loads(do_path.read_text(encoding="utf-8"))
    dropped = 0
    for old_rel in targets:
        new_rel = old2new.get(old_rel, old_rel)
        for key in (P + old_rel, P + stem(old_rel),
                    P + new_rel, P + stem(new_rel)):
            if key in dates_now:
                dates_now.pop(key)
                dropped += 1
    if not args.dry_run:
        do_path.write_text(json.dumps(dates_now, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    print("date-overrides：删掉 %d 条" % dropped)
    return 0


if __name__ == "__main__":
    sys.exit(main())
