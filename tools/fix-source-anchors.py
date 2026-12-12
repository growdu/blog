#!/usr/bin/env python3
"""按源码把文章里的**锚注释**改对 —— 行号漂移的机械修法。

**为什么要有这个工具**
----------------------
闸门（``check-source-citations.py``）能查出「这段抄的和源码对不上」，
但它只**报**，不**改**。而失效引用的大头是**行号漂移**：文章抄的那几行
源码还在，只是位置挪了几行 —— 内容一字不差，锚却指错了地方。

这种漂移有几百处，一处一处手改既慢又容易改错。所以这里做一件事：
把文章抄的那几行**在源码里定位出来**，按定位结果把锚改成对的区间。

    # 只看会改成什么
    python3 tools/fix-source-anchors.py \\
        --source /work/ai/cwork/postgres-rel18_7 \\
        --docs docs/source-tracks/postgresql

    # 真改（改的是 docs/ 母稿）
    python3 tools/fix-source-anchors.py --apply ...

**它只动锚，不动正文**
----------------------
- 只改**锚注释那一行**里的行号（``path:12-20`` → ``path:14-22``）；
- 路径、说明文字、注释头、缩进一律原样；
- **标了「节选」的块不动** —— 那是摘录，本来就不该逐字比；
- **一段话引了好几处的锚不动**（``path:12, 48, 96``）—— 改成一段区间
  会把另外两处的信息抹掉；
- 源码里**定位不到**的块不动 —— 那多半是文章自己重排过的代码，
  得人来看。

退出码：``0`` = 没有可改的（或者都改过了）；``1`` = 有改动（``--apply`` 时
表示真改了）；``2`` = 用法或环境错。

**每条赛道要用哪棵源码树** —— 与闸门同一张表，见
``tools/check-source-citations.py`` 的 docstring。
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_gate():
    path = REPO_ROOT / "tools" / "check-source-citations.py"
    spec = importlib.util.spec_from_file_location("check_source_citations", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gate = _load_gate()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="按源码把文章里的锚注释改对")
    parser.add_argument("--source", action="append", default=None,
                        metavar="DIR", help="源码树根目录；可以给多次")
    parser.add_argument("--docs", default="docs/source-tracks/redis",
                        help="要修的文章目录（相对仓库根）")
    parser.add_argument("--apply", action="store_true",
                        help="真改（默认只报不改）")
    parser.add_argument("--mark-elided", action="store_true",
                        help=("把「文章改过源码」的那类块标成节选：锚改成覆盖"
                              "这段的区间，并明写「（节选）」。这类块不是逐字"
                              "抄录，逐字核对对它们没有意义 —— 但标了之后，"
                              "闸门对它们仍然有话可说：文件在不在、区间在不在"
                              "射程内。"))
    parser.add_argument("--mark-excerpt", action="store_true",
                        help=("把「文章简化过源码」的那类块标成节选：按抄录的"
                              "**头一行**在源码里的位置，锚指向它所在的整个"
                              "函数/结构体，并明写「（节选）」。"))
    parser.add_argument("--widen-elided", action="store_true",
                        help=("把节选锚的区间挪一挪：引到的那几行落在区间"
                              "外头时，把区间往外扩到罩住它们（只改差几行的"
                              "那种，差得远的留给人看）。"))
    parser.add_argument("--extra-prefix", action="append", default=None,
                        metavar="DIR", help="额外认的一级目录名，可给多次")
    parser.add_argument("--kernel-tree", action="store_true",
                        help="按 Linux 内核树的一级目录扩展可识别的引用前缀")
    parser.add_argument("--root-file", action="append", default=None,
                        metavar="NAME", help="额外认的源码树根级文件名")
    args = parser.parse_args()

    extra = list(args.extra_prefix or [])
    roots = list(args.root_file or [])
    if args.kernel_tree:
        extra.extend(gate.KERNEL_TREES)
        roots.extend(gate.KERNEL_ROOT_FILES)

    source_roots = []
    for one in (args.source or ["/work/ai/cwork/redis"]):
        root = Path(one)
        if not root.is_dir():
            print("源码树不存在：{}".format(root), file=sys.stderr)
            return 2
        source_roots.append(root)

    docs_root = Path(args.docs)
    if not docs_root.is_absolute():
        docs_root = REPO_ROOT / docs_root
    if not docs_root.is_dir():
        print("文章目录不存在：{}".format(docs_root), file=sys.stderr)
        return 2

    docs = sorted(p for p in docs_root.rglob("*.md") if p.name != "_index.md")
    if not docs:
        print("文章目录里没有文章：{}".format(docs_root), file=sys.stderr)
        return 2

    track = gate._track_id(docs_root)
    if track:
        extra.extend(p for p in gate.TRACK_PREFIXES.get(track, ()) if p not in extra)
        roots.extend(f for f in gate.TRACK_ROOT_FILES.get(track, ()) if f not in roots)

    checker = gate.Checker(source_roots, docs_root, extra, roots)
    for doc in docs:
        checker.check_doc(doc)

    total = 0
    for doc in docs:
        fixes = checker.anchor_fix_lines(doc)
        if args.mark_elided:
            fixes += checker.elided_fix_lines(doc)
        if args.mark_excerpt:
            fixes += checker.excerpt_fix_lines(doc)
        if args.widen_elided:
            fixes += checker.elided_range_fix_lines(doc)
        if not fixes:
            continue
        # keepends：只换掉锚注释那一行，别的行**一个字节都不动**
        # （行尾是 \r\n 还是 \n 也照原样留着）。
        lines = doc.read_text(encoding="utf-8").splitlines(keepends=True)
        rel = doc.relative_to(REPO_ROOT) if REPO_ROOT in doc.parents else doc
        for line_no, old, new in fixes:
            total += 1
            print("  {}:{}:".format(rel, line_no))
            print("    旧：{}".format(old.strip()))
            print("    新：{}".format(new.strip()))
            if args.apply:
                raw = lines[line_no - 1]
                ending = ""
                for e in ("\r\n", "\n", "\r"):
                    if raw.endswith(e):
                        ending = e
                        break
                lines[line_no - 1] = new + ending
        if args.apply:
            doc.write_text("".join(lines), encoding="utf-8")

    if not total:
        print("没有可改的锚（{} 篇文章）。".format(len(docs)))
        return 0
    print()
    print("{} 处锚{}。".format(total, "已改" if args.apply else "待改"))
    return 1


if __name__ == "__main__":
    sys.exit(main())
