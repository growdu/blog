"""按母稿实况刷新 podcast 规格里的字数与压缩比。

用法（在仓库根跑）：
    .venv/bin/python tools/sync-podcast-spec-stats.py [--dry-run]

规格里那些字数是人手写的，母稿会变。``tests/test_podcast_spec.py``
钉着「规格里的数必须等于重算出来的数」——母稿改了就红。手工改一
遍很容易漏掉某个数（本仓库就漏过：母稿里的路径从
``L7-logical-replication/`` 变成 ``L05-access-transam/``，路径长度
变了，六期母稿的字数全跟着漂，规格还停在旧值）。

本脚本按测试的同一套口径重算并回写：

* 母稿字数 —— 去空白后的字符数；
* 母稿散文 —— 只算正文段落，去掉标题、表格与代码围栏；
* 压缩比 —— 母稿字数 ÷ 口播字数（规格 08）或 散文 ÷ 口播字数（规格 09）。

只改这三类数字。时长、口播字数、图数不是从母稿算出来的，不动。
"""
from __future__ import annotations

import argparse
import pathlib
import re
import sys

REPO = pathlib.Path(__file__).resolve().parents[1]
SPEC_LONG = REPO / "publish" / "spec" / "08-站点IP骨架.md"
SPEC_TIERS = REPO / "publish" / "spec" / "09-长视频三档.md"

# 期 → 主母稿。这里存的是**搬迁前**的路径 —— 文章换了目录，路径就变，
# 但「哪一期的主母稿是哪篇」是稳定的身份。当前位置由
# ``data/migration/postgresql-track-moves.json`` 的 renames 映射出来。
EPISODE_DRAFTS = {
    "pg-parallel-decode": "L7-logical-replication/postgresql-logical-replication-end-to-end-flow/index.md",
    "csn-total-ordering": "L7-logical-replication/opengauss-csn-total-ordering/index.md",
    "wal-interleave": "L7-logical-replication/postgresql-logical-replication-worker-model/index.md",
    "parallel-apply": "L7-logical-replication/postgresql-logical-replication-ddl-trigger-apply-worker/index.md",
    "structured-ddl": "L7-logical-replication/postgresql-logical-replication-ddl-dml-ordering/index.md",
    "row-lock": "L4-transaction-mvcc/postgresql-row-lock-deep-dive/index.md",
}

TRACK_PREFIX = "docs/source-tracks/postgresql/"
# 搬迁映射表 ``data/migration/postgresql-track-moves.json`` 的 renames
# 键是**相对 docs/** 的路径（``source-tracks/postgresql/…``），比
# TRACK_PREFIX 少一个 ``docs/`` 前缀。两种形态在仓库里都出现过，
# 查表时两种都试。
TRACK_REL = "source-tracks/postgresql/"

# 期 → 规格里的标签
LABELS = {
    "pg-parallel-decode": "EP01 并行解码",
    "csn-total-ordering": "EP02 CSN 全序",
    "wal-interleave": "EP03 WAL 顺序",
    "parallel-apply": "EP04 并行 apply",
    "structured-ddl": "EP05 结构化 DDL",
    "row-lock": "EP06 行锁",
}


def current_draft_path(slug: str) -> pathlib.Path:
    """母稿的**当前**路径：旧路径经搬迁映射换算。"""
    rel = EPISODE_DRAFTS[slug]
    path = REPO / TRACK_PREFIX / rel
    if path.exists():
        return path
    resolved = _resolve_from_moves(rel)
    if resolved is not None:
        return resolved
    raise SystemExit("找不到母稿：%s（搬迁映射里也没有）" % rel)


def _resolve_from_moves(rel: str) -> pathlib.Path | None:
    """按搬迁映射换算母稿当前位置；换不出来就返回 None。

    映射表的键和值都是**相对 docs/** 的路径。键的前缀形态历史上换过
    一次（带不带 ``docs/``），这里两种都试；值统一剥掉 ``docs/`` 前缀
    再拼到仓库根下。
    """
    moves = REPO / "data/migration/postgresql-track-moves.json"
    if not moves.is_file():
        return None
    import json
    renames = json.loads(moves.read_text(encoding="utf-8")).get("renames", {})
    for key in (TRACK_REL + rel, TRACK_PREFIX + rel):
        new_rel = renames.get(key)
        if not new_rel:
            continue
        if new_rel.startswith("docs/"):
            new_rel = new_rel[len("docs/"):]
        return REPO / "docs" / new_rel
    return None


def body_of(path: pathlib.Path) -> str:
    """母稿的正文（去掉 front matter）。"""
    text = path.read_text(encoding="utf-8", errors="replace")
    return re.sub(r"^---\n[\s\S]*?\n---\n", "", text)


def dense_chars(text: str) -> int:
    """去空白后的字符数 —— 与测试的口径一致。"""
    return len(re.sub(r"\s+", "", text))


def prose_chars(path: pathlib.Path) -> int:
    """母稿的**散文**字数：去标题、去表格、去代码围栏。"""
    total = 0
    in_fence = False
    for line in body_of(path).splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if stripped.startswith("#") or stripped.startswith("|"):
            continue
        total += dense_chars(stripped)
    return total


def spoken_chars(rows09: list[list[str]]) -> dict[str, int]:
    """口播字数：从规格 09 的「视觉段」表读。

    口播稿定稿后字数就不再变了，规格表是它的记录处。从这里读，
    本脚本就不必另存一份常量 —— 两份常量迟早会漂。
    """
    out = {}
    for cells in rows09:
        label = cells[0].replace("**", "")
        slug = next((s for s, lab in LABELS.items() if lab == label), None)
        if slug is None:
            continue
        out[slug] = int(cells[3].replace(",", ""))
    return out


def table_rows(text: str, caption: str) -> list[list[str]]:
    """按标题找一张 Markdown 表，返回它的数据行（不含表头）。"""
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if caption not in line:
            continue
        rows = []
        for l in lines[i:]:
            if l.startswith("|") and set(l.replace("|", "").strip()) <= set("-: "):
                continue          # 分隔行
            if not l.startswith("|"):
                if rows:
                    break
                continue
            cells = [c.strip() for c in l.strip().strip("|").split("|")]
            rows.append(cells)
        return rows[1:] if rows else []
    return []


def rewrite_row(cells: list[str], updates: dict[int, str]) -> list[str]:
    out = list(cells)
    for idx, value in updates.items():
        if idx < len(out):
            out[idx] = value
    return out


def render_row(cells: list[str]) -> str:
    return "| " + " | ".join(cells) + " |"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    # 规格 09 的表先读出来：口播字数从那里来
    text09 = SPEC_TIERS.read_text(encoding="utf-8")
    rows09 = table_rows(text09, "视觉段")
    spoken = spoken_chars(rows09)

    drafts = {}
    for slug in EPISODE_DRAFTS:
        p = current_draft_path(slug)
        drafts[slug] = {
            "chars": dense_chars(body_of(p)),
            "prose": prose_chars(p),
        }

    # --- 规格 08：母稿字数表（列：期, 母稿字数, 口播字数, 压缩比, ...）---
    p08 = SPEC_LONG
    text08 = p08.read_text(encoding="utf-8")
    rows08 = table_rows(text08, "母稿字数")
    total_chars = sum(d["chars"] for d in drafts.values())
    total_spoken = sum(spoken.values())
    for cells in rows08:
        label = cells[0].replace("**", "")
        if "合计" in cells[0]:
            new = rewrite_row(cells, {
                1: "**%s**" % format(total_chars, ","),
                2: "**%s**" % format(total_spoken, ","),
                3: "**%d:1**" % round(total_chars / total_spoken),
            })
        else:
            slug = next((s for s, lab in LABELS.items() if lab == label), None)
            if slug is None:
                continue
            ratio = drafts[slug]["chars"] / spoken[slug]
            new = rewrite_row(cells, {
                1: format(drafts[slug]["chars"], ","),
                3: "%d:1" % round(ratio),
            })
        if new != cells:
            print("  08: %s" % " → ".join(
                [cells[0], cells[1], new[1]]))
            text08 = text08.replace(render_row(cells), render_row(new))
    if not args.dry_run:
        p08.write_text(text08, encoding="utf-8")

    # --- 规格 09：视觉段表（列：期, 母稿字数, 母稿散文, 口播, 时长, 压缩比, 图数）---
    p09 = SPEC_TIERS
    for cells in rows09:
        label = cells[0].replace("**", "")
        slug = next((s for s, lab in LABELS.items() if lab == label), None)
        if slug is None:
            continue
        ratio = drafts[slug]["prose"] / spoken[slug]
        new = rewrite_row(cells, {
            1: format(drafts[slug]["chars"], ","),
            2: format(drafts[slug]["prose"], ","),
            5: "%.1f:1" % round(ratio, 1),
        })
        if new != cells:
            print("  09: %s" % " → ".join(
                [cells[0], cells[1], new[1], cells[2], new[2]]))
            text09 = text09.replace(render_row(cells), render_row(new))
    if not args.dry_run:
        p09.write_text(text09, encoding="utf-8")

    print("规格已刷新（母稿合计 %d 字）" % total_chars)
    return 0


if __name__ == "__main__":
    sys.exit(main())
