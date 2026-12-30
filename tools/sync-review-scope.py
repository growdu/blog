"""按 docs/ 的实况刷新审校台账（review/scope/… 与 review/INDEX.md）。

用法（在仓库根跑）：
    .venv/bin/python tools/sync-review-scope.py [--dry-run]

审校台账里全是**数**：多少篇被排除、每个桶多少篇、每个合集多少篇。
这些数是人手写的，docs/ 一动它们就过期。过期还不报错 —— 台账读起来
照样通顺，只是审校工作量算错了。

本脚本按实况重算并回写：

1. **排除清单**：删掉指向已不存在文件的条目（文章被删了，路径还挂着），
   去掉重复，补上机械判据认出的非内容（新系列的目录页）；
2. **四个桶的篇数**：桶表、各小节标题、清单条目数，三处必须一致；
3. **逐合集分布**：总数、各桶、技术文章、warn、DEP-00；
4. **review/INDEX.md**：「共 N 篇已排除」。

机械判据与 ``tests/test_review_records.py`` 里的那份一致（目录页、
代码仓库说明、转载稿、只有标题的未成稿）。判据变了，两边都要改 ——
测试钉的是「机械判据认出的非内容都在排除清单里」，本脚本钉的是
「排除清单里没有悬空路径」，两边合起来才是完整的。
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parents[1]
DOCS = REPO / "docs"
SCOPE = REPO / "review" / "scope" / "2026-11-14-scope-classification.md"
INDEX = REPO / "review" / "INDEX.md"

BUCKETS = ["桶 1", "桶 2", "桶 3", "桶 4"]
# 合集根目录页在「逐合集分布」表里的行名 —— 与守卫
# tests/test_review_records.py 的 TRACK_HOME 取同一个名字
TRACK_HOME = "内容库首页"
REPRINT_MARKER_RE = re.compile(r"^> 来源:", re.M)
PATH_RE = re.compile(r"^- `(docs/[^`]+)`$", re.M)
#: 台账正文里那句「现在是 N 个合集（M 条在更新 + H 条历史）」——
#: 合集数会变（新增合集），手改迟早漏掉，所以按规则表现算。
TRACK_COUNT_PROSE_RE = re.compile(
    r"现在是[零一二三四五六七八九十百\d]+个合集"
    r"（\d+\s*个在更新\s*\+\s*\d+\s*个历史）")


# --- 机械判据 --------------------------------------------------------------

def mechanically_non_article(path: pathlib.Path) -> bool:
    """机械判据认得出的非内容 —— 与契约测试同一套判据。

    目录页、代码仓库说明、转载稿、只有标题的未成稿。
    """
    if path.name == "_index.md":
        return True
    if path.name.lower() == "readme.md" and path.parent.name.endswith("-work"):
        return True
    text = path.read_text(encoding="utf-8", errors="replace")
    if REPRINT_MARKER_RE.search(text[:1200]):
        return True
    body = [line.strip() for line in text.split("\n")
            if line.strip() and line.strip() != "---"]
    if any(line.startswith("```") or line.startswith("|") for line in body):
        return False
    rest = "".join(line for line in body if not line.startswith("#"))
    return len(rest.replace(" ", "")) <= 10


# --- scope 文档的读写 ------------------------------------------------------

def bucket_sections(text: str) -> dict[str, str]:
    """四个桶小节的正文（各自的路径清单）。"""
    section = text.split("## 排除清单", 1)[1]
    out = {}
    for label in BUCKETS:
        m = re.search(r"^### %s([^\n]*)\n(.*?)(?=^### |^## |\Z)"
                      % label.replace(" ", " "), section, re.M | re.S)
        if m:
            out[label] = m.group(0)
    return out


def paths_in(block: str) -> list[str]:
    return PATH_RE.findall(block)


def count_in_header(header: str, n: int) -> str:
    return re.sub(r"（\d+ 篇）", "（%d 篇）" % n, header)


def edit_bucket_block(block: str, keep: set[str], additions: list[str],
                      site_section: bool) -> tuple[str, int, int]:
    """就地编辑一个桶小节：删掉不该留的路径行，补上该补的。

    不重建小节 —— 桶 1 下面还有「站点目录页」「外链指北页」这些
    ``####`` 子小节，重建会把它们的结构弄平。

    返回 (新小节, 留下多少条, 删掉多少条)。
    """
    lines = block.split("\n")
    out = []
    seen: set[str] = set()
    removed = 0
    for line in lines:
        m = PATH_RE.match(line)
        if m:
            p = m.group(1)
            if p not in keep or p in seen:
                removed += 1
                continue
            seen.add(p)
        out.append(line)
    text = "\n".join(out)

    # 补：加到「站点目录页」子小节末尾（目录页是目录页，不是别的）
    if additions:
        if site_section:
            anchor = None
            for i, line in enumerate(text.split("\n")):
                if line.startswith("#### 站点目录页"):
                    anchor = i
            if anchor is not None:
                lines = text.split("\n")
                end = len(lines)
                for i in range(anchor + 1, len(lines)):
                    if lines[i].startswith("####") or lines[i].startswith("###"):
                        end = i
                        break
                lines[end:end] = ["- `%s`" % p for p in additions]
                text = "\n".join(lines)
        else:
            text = text.rstrip("\n") + "\n" + "\n".join(
                "- `%s`" % p for p in additions) + "\n"
    return text, len(seen) + len(additions), removed


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    text = SCOPE.read_text(encoding="utf-8")
    sections = bucket_sections(text)

    # --- 1. 逐桶清理 + 补齐 ---
    kept: dict[str, list[str]] = {}
    dropped: list[str] = []
    for label in BUCKETS:
        block = sections[label]
        seen = set()
        out = []
        for p in paths_in(block):
            if p in seen:
                continue
            seen.add(p)
            if (REPO / p).exists():
                out.append(p)
            else:
                dropped.append(p)
        kept[label] = out

    # 机械判据认出的非内容，一个都不能漏
    excluded = set(p for label in BUCKETS for p in kept[label])
    missing = [p for p in sorted(DOCS.rglob("*.md"))
               if mechanically_non_article(p)
               and p.relative_to(REPO).as_posix() not in excluded]
    # 新系列目录页归到桶 1 的「站点目录页」小节
    site_pages = [p.relative_to(REPO).as_posix() for p in missing
                  if p.name == "_index.md"]
    other = [p.relative_to(REPO).as_posix() for p in missing
             if p.name != "_index.md"]
    kept["桶 1"] = kept["桶 1"] + site_pages + other

    # --- 2. 回写 scope 文档 ---
    new_text = text
    for label in BUCKETS:
        block = sections[label]
        keep = set(kept[label]) - set(site_pages) - set(other)
        add = site_pages if label == "桶 1" else []
        add = add + (other if label == "桶 1" else [])
        new_block, n, _ = edit_bucket_block(
            block, keep, add, site_section=bool(add))
        # 桶小节标题的篇数
        header = re.match(r"^### [^\n]*", new_block).group(0)
        new_block = new_block.replace(header, count_in_header(header, n), 1)
        # ``####`` 子小节标题的篇数也要跟上
        lines = new_block.split("\n")
        for i, line in enumerate(lines):
            if not line.startswith("####"):
                continue
            end = len(lines)
            for j in range(i + 1, len(lines)):
                if lines[j].startswith("####") or lines[j].startswith("###"):
                    end = j
                    break
            n_sub = len(PATH_RE.findall("\n".join(lines[i:end]), re.M))
            lines[i] = count_in_header(line, n_sub)
        new_block = "\n".join(lines)
        new_text = new_text.replace(block, new_block, 1)

    # 桶表：篇数列。桶 5 是「全集减排除清单」，也算一遍。
    all_md = len(list(DOCS.rglob("*.md")))
    excluded_total = sum(len(kept[label]) for label in BUCKETS)

    def fix_bucket_table(match: re.Match) -> str:
        line = match.group(0)
        label = match.group(1)
        m = re.match(r"^([1-4])\s", label)
        if m:
            n = len(kept["桶 " + m.group(1)])
        elif label.startswith("5 "):
            n = all_md - excluded_total
        else:
            return line
        return re.sub(r"\| (\d+) \|", "| %d |" % n, line, count=1)

    new_text = re.sub(r"^\| ([^|]+) \| ([^|]+) \| (\d+) \| ([^|]+) \|$",
                      fix_bucket_table, new_text, flags=re.M)

    # 「审校工作面 = N 篇」紧跟着桶表，也得跟上
    new_text = re.sub(r"审校工作面\s*=\s*\d+\s*篇",
                      "审校工作面 = %d 篇" % (all_md - excluded_total),
                      new_text)

    if not args.dry_run:
        SCOPE.write_text(new_text, encoding="utf-8")
    print("排除清单：删掉 %d 条悬空、补上 %d 条机械判据的非内容"
          % (len(dropped), len(missing)))
    for p in dropped[:5]:
        print("  删：%s" % p)

    # --- 3. 逐合集分布（实算） ---
    per_track = _per_track(kept)
    if per_track is not None:
        new_text = SCOPE.read_text(encoding="utf-8")
        new_text = _rewrite_track_table(new_text, per_track)
        # 表里的行会自动补，正文那句「现在是 N 个合集」也得跟上 ——
        # 新增合集时最容易漏的就是这一句（表补了，散文还停在老数字）。
        new_text = _rewrite_track_prose(new_text)
        if not args.dry_run:
            SCOPE.write_text(new_text, encoding="utf-8")
        print("逐合集分布：%d 个合集已重算" % len(per_track))

    # --- 4. review/INDEX.md 的三个数 ---
    total = sum(len(kept[label]) for label in BUCKETS)
    tech = all_md - total
    index_text = INDEX.read_text(encoding="utf-8")
    new_index = re.sub(r"共\s*\d+\s*篇已排除", "共 %d 篇已排除" % total,
                        index_text)
    # 「docs/ 全树（N 篇）里面向读者的技术文章（M 篇）」
    new_index = re.sub(r"`docs/` 全树（\d+ 篇）",
                        "`docs/` 全树（%d 篇）" % all_md, new_index)
    new_index = re.sub(r"技术文章\*\*（\d+ 篇）",
                        "技术文章**（%d 篇）" % tech, new_index)
    if new_index != index_text and not args.dry_run:
        INDEX.write_text(new_index, encoding="utf-8")
    print("review/INDEX.md：全树 %d 篇、共 %d 篇已排除、技术文章 %d 篇"
          % (all_md, total, tech))
    return 0


def _per_track(kept: dict[str, list[str]]) -> dict[str, dict] | None:
    """每个合集的分布：总数、各桶、技术文章、warn、DEP-00。"""
    bucket_of = {}
    for label in BUCKETS:
        for p in kept[label]:
            bucket_of[p] = label

    tracks: dict[str, list[str]] = {}
    for p in sorted(DOCS.rglob("*.md")):
        rel = p.relative_to(REPO).as_posix()
        parts = rel.split("/")
        # docs/source-tracks/<合集>/... 或 docs/<合集>/...
        if len(parts) >= 3 and parts[1] == "source-tracks":
            # 合集根目录页不是一个合集 —— 跟守卫
            # （tests/test_review_records.py 的 TRACK_HOME）取同一个名字
            track = TRACK_HOME if parts[2] == "_index.md" else parts[2]
        elif len(parts) >= 2:
            track = parts[1]
        else:
            track = "（其它）"
        tracks.setdefault(track, []).append(rel)

    out = subprocess.run(
        [sys.executable, str(REPO / "tools" / "review-check.py"),
         "docs", "--json"],
        cwd=REPO, capture_output=True, text=True)
    if out.returncode:
        print("review-check 跑不起来，跳过分布表：%s" % out.stderr[:200],
              file=sys.stderr)
        return None
    docs = json.loads(out.stdout)["docs"]

    result = {}
    for track, rels in tracks.items():
        counts = {"桶 1": 0, "桶 2": 0, "桶 3": 0, "桶 4": 0}
        for rel in rels:
            label = bucket_of.get(rel)
            if label:
                counts[label] += 1
        tech = len(rels) - sum(counts.values())
        warns = 0
        dep0 = 0
        for d in docs:
            if d["source"] not in set(rels):
                continue
            warns += sum(1 for s in d.get("signals", [])
                         if s.get("severity") == "warn")
            if d.get("depth", {}).get("DEP-00", 0):
                dep0 += 1
        result[track] = {"total": len(rels), **counts, "tech": tech,
                         "warn": warns, "dep0": dep0}
    return result


def _rewrite_track_table(text: str, per_track: dict[str, dict]) -> str:
    """把「逐合集分布」表的每一行按实况重写。

    新增合集时表里会**多出一条**行 —— 光改已有行不够，
    少一条就会被 `tests/test_review_records.py` 的
    「表里的合集和 docs/ 下的合集对不上」守卫判红。
    新行按合集名的字典序插到对应的位置上（表里的合集行本来就是字典序）。
    """
    lines = text.split("\n")
    out = []
    in_table = False
    # 表里还没有、但 docs/ 下已经有的合集 —— 按字典序排好，等着插进去
    pending = sorted(set(per_track) - _table_track_names(text))
    for line in lines:
        if line.startswith("| 合集 |"):
            in_table = True
            out.append(line)
            continue
        if in_table and line.startswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            name = cells[0].replace("**", "")
            if name == "合计":
                total = {k: sum(v[k] for v in per_track.values())
                         for k in ("total", "桶 1", "桶 2", "桶 3", "桶 4",
                                   "tech", "warn", "dep0")}
                # 合计行之前，把还没插进去的合集行补齐
                for extra in pending:
                    out.append(_track_row(extra, per_track[extra]))
                pending = []
                out.append("| **合计** | **%d** | **%d** | **%d** | **%d** | "
                           "**%d** | **%d** | **%d** | **%d** |"
                           % (total["total"], total["桶 1"], total["桶 2"],
                              total["桶 3"], total["桶 4"], total["tech"],
                              total["warn"], total["dep0"]))
                continue
            if name == "---":
                out.append(line)
                continue
            d = per_track.get(name)
            if d is None:
                out.append(line)
                continue
            # 把字典序排在这个合集之前、还没插进去的新合集行先插上
            # （「内容库首页」是表里固定的第一行，不参与字典序）
            while pending and pending[0] < name and name != TRACK_HOME:
                extra = pending.pop(0)
                out.append(_track_row(extra, per_track[extra]))
            out.append(_track_row(name, d))
            continue
        if in_table and not line.startswith("|"):
            in_table = False
        out.append(line)
    return "\n".join(out)


def _rewrite_track_prose(text: str) -> str:
    """把「现在是 N 个合集（M 条在更新 + H 条历史）」按规则表现算。

    合集数来自 `data/learning-path.json`：`tracks` 是当前合集，
    `history.tracks` 是历史学习路径。台账的表由 `_rewrite_track_table`
    自动补行，正文这句手写就容易漏 —— 补上一句，让两处同源。
    """
    try:
        rules = json.loads(
            (REPO / "data" / "learning-path.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return text
    current = len(rules.get("tracks", []))
    history = len(rules.get("history", {}).get("tracks", []))
    return TRACK_COUNT_PROSE_RE.sub(
        "现在是 %d 个合集（%d 个在更新 + %d 个历史）"
        % (current + history, current, history),
        text)


def _track_row(name: str, d: dict) -> str:
    return "| %s | %d | %d | %d | %d | %d | %d | %d | %d |" % (
        name, d["total"], d["桶 1"], d["桶 2"], d["桶 3"],
        d["桶 4"], d["tech"], d["warn"], d["dep0"])


def _table_track_names(text: str) -> set[str]:
    """表里已经列出的合集名（不含表头、合计行与手写行）。"""
    names = set()
    in_table = False
    for line in text.split("\n"):
        if line.startswith("| 合集 |"):
            in_table = True
            continue
        if in_table and line.startswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            name = cells[0].replace("**", "")
            if name in ("---", "合计"):
                continue
            names.add(name)
            continue
        if in_table and not line.startswith("|"):
            in_table = False
    return names


if __name__ == "__main__":
    sys.exit(main())
