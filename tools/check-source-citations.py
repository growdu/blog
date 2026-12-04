#!/usr/bin/env python3
"""核对文章里的源码引用是不是真的。

**为什么要有这个工具**
----------------------
「Redis 源码内核」这条线（以及 DPDK、pgvector、nginx 那几条）卖的是一个承诺：
**每一行代码引用都能当场核对**。文章里写 ``src/dict.c:160``，
读者就能跳到那一行，看看到底是不是那么回事。

这个承诺一旦掺假，整条线就塌了 —— 读者核对第一行发现是错的，
后面所有行号就都不必看了。所以「行号对不对」不能靠人的自觉，
得有一道机器闸门。

**它查三件事**
--------------
1. **文件存在吗** —— 引用 ``src/foo.c:12``，``src/foo.c`` 得在源码树里。
2. **行号在范围内吗** —— 源码文件会变，引用一个越界的行号说明文章写于另一个版本。
3. **引用的代码片段对得上吗** —— 代码块里逐字抄的那几行，
   必须和源码对应行一致（忽略缩进差异）。这是最硬的一条：
   它挡住「行号对、但内容不是那么回事」。

**怎么用**
----------
    python3 tools/check-source-citations.py \
        --source /work/ai/cwork/redis \
        --docs docs/source-tracks/redis

默认只查 ``docs/source-tracks/redis``。加 ``--docs`` 可以查别的赛道。

退出码：``0`` = 全部对得上；``1`` = 有失效引用；``2`` = 用法或环境错。

**它读不懂「引用了哪个文件」时怎么办**
--------------------------------------
散文里写 ``src/dict.c:160`` —— 直接查。
代码块里抄了源码 —— 块首必须有 ``// src/xxx.c:起始行-结束行`` 这样的锚注释，
没有锚注释的代码块**不查**（那是示意代码，不是引用）。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

#: 源码树的根下有哪些子目录可以引用。
#: ``auto`` 是 nginx 的构建脚本目录（``auto/modules``、``auto/options`` …），
#: 2026-12-04 为 nginx 赛道加进来 —— 它同样是**源码**，行号同样要能当场核对。
SRC_TREES = r"(?:src|deps|modules|scripts|tests|tools|utils|auto)"

#: 散文里的行内引用：``src/dict.c:160``、``src/dict.c:160-180``、
#: ``src/Makefile:82``，也允许带 ``deps/`` 前缀。
INLINE_REF = re.compile(
    r"(?P<path>" + SRC_TREES + r"/[A-Za-z0-9_./-]+)"
    r":(?P<start>\d+)(?:-(?P<end>\d+))?"
)

#: 代码块里的锚注释：``// src/dict.c:160-180`` 或 ``# src/dict.c:160``
ANCHOR = re.compile(
    r"^\s*(?://|#)\s*(?P<path>" + SRC_TREES + r"/[A-Za-z0-9_./-]+)"
    r":(?P<start>\d+)(?:-(?P<end>\d+))?\s*$"
)

#: 代码围栏
FENCE = re.compile(r"^\s*```")

#: 一行代码归一化：只留非空白的字符，用于比较「抄对了没有」。
#: 缩进、引号里的空格、尾随空白都不算差异。
def _norm(line: str) -> str:
    return re.sub(r"\s+", "", line)


def _read_source(path: Path) -> list[str] | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None


class Checker:
    def __init__(self, source_root: Path, docs_root: Path):
        self.source_root = source_root
        self.docs_root = docs_root
        self._cache: dict[str, list[str] | None] = {}
        self._repo_paths: set[str] = set()
        self.problems: list[tuple[Path, int, str]] = []

    # -- 源码侧 -----------------------------------------------------------
    def source_lines(self, rel: str) -> list[str] | None:
        if rel not in self._cache:
            self._cache[rel] = _read_source(self.source_root / rel)
        return self._cache[rel]

    def is_repo_path(self, rel: str) -> bool:
        """这个路径指的是**本仓库**的文件（不是源码树里的）？

        文章里偶尔会引用本仓库的工具或测试（例如 ``tools/build-learning-path.py``）。
        那些路径在源码树里当然不存在 —— 但它们不是失效的源码引用，不该报。
        """
        if rel in self._repo_paths:
            return True
        if (REPO_ROOT / rel).exists():
            self._repo_paths.add(rel)
            return True
        return False

    def check_range(self, doc: Path, line_no: int, rel: str,
                    start: int, end: int, what: str) -> bool:
        if self.is_repo_path(rel):
            return True
        lines = self.source_lines(rel)
        if lines is None:
            self.problems.append(
                (doc, line_no, "源码文件不存在：{}（{}）".format(rel, what)))
            return False
        if start < 1 or start > len(lines):
            self.problems.append(
                (doc, line_no,
                 "行号越界：{}:{}（文件只有 {} 行）—— {}".format(
                     rel, start, len(lines), what)))
            return False
        if end is not None:
            if end < start:
                self.problems.append(
                    (doc, line_no,
                     "行号区间反了：{}:{}-{} —— {}".format(rel, start, end, what)))
                return False
            if end > len(lines):
                self.problems.append(
                    (doc, line_no,
                     "行号越界：{}:{}-{}（文件只有 {} 行）—— {}".format(
                         rel, start, end, len(lines), what)))
                return False
        return True

    # -- 文档侧 -----------------------------------------------------------
    def check_doc(self, doc: Path) -> None:
        text = doc.read_text(encoding="utf-8")
        lines = text.splitlines()

        in_fence = False
        fence_lines: list[tuple[int, str]] = []  # (行号, 内容)
        fence_start = 0
        anchor: tuple[str, int, int] | None = None

        for idx, raw in enumerate(lines, start=1):
            if FENCE.match(raw):
                if not in_fence:
                    in_fence = True
                    fence_lines = []
                    fence_start = idx
                    anchor = None
                else:
                    # 收尾：校验这个代码块
                    in_fence = False
                    if anchor is not None:
                        self._check_block(doc, fence_start, anchor, fence_lines)
                continue

            if in_fence:
                fence_lines.append((idx, raw))
                if anchor is None:
                    m = ANCHOR.match(raw)
                    if m:
                        end = int(m.group("end")) if m.group("end") else None
                        anchor = (m.group("path"), int(m.group("start")), end)
                continue

            # 散文里的行内引用
            for m in INLINE_REF.finditer(raw):
                rel = m.group("path")
                start = int(m.group("start"))
                end = int(m.group("end")) if m.group("end") else None
                self.check_range(doc, idx, rel, start, end, "行内引用")

    def _check_block(self, doc: Path, block_start: int,
                     anchor: tuple[str, int, int | None],
                     block: list[tuple[int, str]]) -> None:
        """代码块的内容要和锚注释指向的源码逐字一致（忽略缩进）。"""
        rel, start, end = anchor
        lines = self.source_lines(rel)
        if lines is None:
            self.problems.append(
                (doc, block_start, "源码文件不存在：{}（代码块锚注释）".format(rel)))
            return
        stop = end if end is not None else start + len(block) - 1
        if start < 1 or stop > len(lines):
            self.problems.append(
                (doc, block_start,
                 "行号越界：{}:{}-{}（文件只有 {} 行）".format(
                     rel, start, stop, len(lines))))
            return

        # 去掉代码块里的锚注释行本身，以及空行
        code = [(no, txt) for no, txt in block if not ANCHOR.match(txt)]
        code = [(no, txt) for no, txt in code if txt.strip()]
        expected = lines[start - 1:stop]
        # 期望区间里的空行跳过
        expected = [t for t in expected if t.strip()]

        if len(code) != len(expected):
            self.problems.append(
                (doc, block_start,
                 "代码块与源码行数对不上：{}:{} 抄了 {} 行，源码那 {} 行有 {} 行非空".format(
                     rel, start, len(code), start, stop, len(expected))))
            return

        for (no, txt), want in zip(code, expected):
            if _norm(txt) != _norm(want):
                self.problems.append(
                    (doc, no,
                     "代码块与源码不一致：{}:{}\n      文章：{}\n      源码：{}".format(
                         rel, start, txt.strip()[:100], want.strip()[:100])))


def main() -> int:
    parser = argparse.ArgumentParser(
        description="核对文章里的源码引用")
    parser.add_argument("--source", default="/work/ai/cwork/redis",
                        help="源码树根目录")
    parser.add_argument("--docs", default="docs/source-tracks/redis",
                        help="要检查的文章目录（相对仓库根）")
    parser.add_argument("--quiet", action="store_true",
                        help="只报结果，不逐条打印通过的引用")
    args = parser.parse_args()

    source_root = Path(args.source)
    if not source_root.is_dir():
        print("源码树不存在：{}".format(source_root), file=sys.stderr)
        return 2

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

    checker = Checker(source_root, docs_root)
    for doc in docs:
        checker.check_doc(doc)

    if checker.problems:
        print("发现 {} 处失效引用：\n".format(len(checker.problems)))
        for path, line, msg in checker.problems:
            rel = path.relative_to(REPO_ROOT) if REPO_ROOT in path.parents else path
            print("  {}:{}: {}".format(rel, line, msg))
        print()
        print("共检查 {} 篇文章。".format(len(docs)))
        return 1

    print("{} 篇文章的源码引用全部核对通过。".format(len(docs)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
