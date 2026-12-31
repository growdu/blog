#!/usr/bin/env python3
"""审散文里的源码引用：**行号指没指对**、**符号在文件里有没有定义**。

**它跟 `check-source-citations.py` 差在哪**
--------------------------------------------
闸门（``check-source-citations.py``）管的是「引用还在不在」：

1. 文件在不在源码树里；
2. 行号在不在射程内；
3. 代码块里**逐字抄**的那几行，跟源码对不对得上。

闸门管不了的是**行内引用**（散文里的 ``src/foo.cc:123``）：它只查
「文件在不在、行号在不在射程内」，**不查第 123 行是不是文章说的那个东西**。
一个从旧版本带过来的行号，射程内、文件在，闸门一路放行 —— 读者跳过去
一看，对不上。

2026-12-06 在 ceph 合集量过：1708 个行内引用里，**245 个**指向的源码位置
早就不是文章说的那个了（两份 Ceph 源码树都对不上）。

**这个脚本怎么找**
------------------
拿引用**前面最近的一个像标识符的词**当主语（``Paxos::commit_start()``、
``OSDMap::object_locator_to_pg``、``class MonMap`` …），去源码树里找它的
**定义行**，跟文章写的行号对不上就报出来，顺带给出「真身大概在第几行」。

**2026-12-30 起正文行号改成符号锚**
------------------------------------
正文里的 ``src/foo.c:123`` 逐步改成 ``src/foo.c:dictAdd``（代码已经贴在
文章里，函数名就在眼前，行号是多余的）。行号那一维体检因此失去对象 ——
但这个脚本**保留**，改成两件事：

- 还没迁移的合集，照旧审行号；
- 已迁移的合集，审**正文符号引用**（围栏外的 ``path:符号``）：这个符号在
  文件里有没有**非注释**的出现。存在性本身由闸门核（``check_symbol``），
  但闸门核的是「文件里有没有这个词」—— 注释里的词也算。机械迁移挑中过
  注释里的 ``Copyright``：闸门是绿的，读者点过去什么都没有。这层专抓它。

它**不是闸门**，是体检报告：判定「这个标识符指的是不是那个定义」还得
人来看（同一个词可能有好几处定义），所以默认只打印，不改文章。

**怎么用**
----------
    python3 tools/audit-source-refs.py \
        --source /work/ai/cwork/ceph-v22.0.0 \
        --docs docs/source-tracks/ceph

退出码：``0`` = 没发现可疑的；``1`` = 有可疑的（需要人看）;
``2`` = 用法或环境错。

**注意**：行号与符号都是**对着某个版本**写下来的 —— 先查
``check-source-citations.py`` docstring 里「合集 → 用哪棵树」那张表，
用错版本量出来的偏差大半是假的。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

#: 行内引用能引到的源码树一级目录 —— 与闸门保持一致。
SRC_TREES = ("doc", "src", "contrib", "deps", "modules", "scripts",
              "tests", "tools", "utils", "auto")

#: 每个合集自己的行内引用一级目录 —— 与闸门
#: ``check-source-citations.py`` 的 :data:`TRACK_PREFIXES` 同一张名单
#: （那边的注释是正本，这边按需同步）。行内引用若不被认出来，
#: 这条引用就**静默不进体检**——报告里没有它，也没有「跳过了它」
#: 的痕迹，和闸门文档 7.4 同一类缺口。
TRACK_PREFIXES = {
    "vllm": ("vllm", "csrc", "rust", "examples", "benchmarks"),
    # 2026-12-14：PyTorch 合集（torch/ aten/ c10/ …，见闸门同名片目）。
    "pytorch": ("torch", "aten", "c10", "functorch", "caffe2", "test"),
}


def _ref_pattern(extra):
    """行内引用的正则：全局一级目录 + 按合集追加的那批。"""
    trees = "|".join(list(SRC_TREES) + list(extra))
    return re.compile(
        r"(?P<path>(?:" + trees + r")/[A-Za-z0-9_./-]+)"
        r":(?P<start>\d+)(?:-(?P<end>\d+))?")


def _symbol_pattern(extra):
    """正文符号引用的正则：``src/foo.c:dictAdd``（2026-12-30 起的形态）。"""
    trees = "|".join(list(SRC_TREES) + list(extra))
    return re.compile(
        r"(?P<path>(?:" + trees + r")/[A-Za-z0-9_./-]+)"
        r":(?P<symbol>[A-Za-z_][A-Za-z0-9_]*)"
        r"(?![A-Za-z0-9_])")


#: 全树跑（``--docs docs``）时的默认正则——不带任何合集前缀。
REF = _ref_pattern(())

IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

#: 不像「主语」的常见词 —— 从这些词里推不出「指的是哪个定义」。
COMMON = set("""
cc cpp h hpp py yaml inl inc md txt src lib main branch version
line lines code see also note so do does not no yes but if then else when where
which what who how why this that these those with without from into out up down
new old all any some each other another one two three first second third
file files function method class struct enum type kind case step part page
chapter section int char bool void const static inline unsigned signed
include define return ifdef ifndef endif namespace template public private
protected virtual override final using typedef sizeof true false nullptr
""".split())


def looks_codeish(word: str) -> bool:
    return word.lower() in COMMON or len(word) <= 3


def def_lines(src, comp: str):
    """源码里 ``comp`` 的定义行。

    只认「像定义」的行 —— ``void Foo::bar(``、``int bar(``、
    ``class Bar {``、``int x = ``。光出现过这个词不算。
    """
    out = []
    pat_call = re.compile(r"::%s\s*\(" % re.escape(comp))
    pat_fn = re.compile(r"^\s*[\w:<>,\*&\s]*?\b%s\s*\(" % re.escape(comp))
    pat_type = re.compile(r"^\s*(class|struct|enum)\s+%s\b" % re.escape(comp))
    pat_var = re.compile(r"^\s*\w[\w:<>,\*&\s]*?\b%s\s*=" % re.escape(comp))
    for i, line in enumerate(src):
        if comp not in line:
            continue
        if (pat_call.search(line) or pat_fn.search(line)
                or pat_type.search(line) or pat_var.search(line)):
            out.append(i + 1)
    return out


def _is_comment(line: str, rel: str) -> bool:
    """这一行是不是注释 —— C 系认 ``//`` / ``/*`` / ``*``，脚本与配置认 ``#``。

    C 的 ``#define`` 是**预处理**不是注释，所以 ``#`` 那一支只给非 C 文件用。
    """
    s = line.strip()
    if rel.endswith((".c", ".h", ".cc", ".cpp", ".hpp", ".hxx")):
        return s.startswith("//") or s.startswith("/*") or s.startswith("*")
    return s.startswith("#") or s.startswith("//")


def code_occurrence(src, rel: str, symbol: str) -> bool:
    """``symbol`` 在这个文件里有没有**非注释**的出现（标识符边界）。"""
    pattern = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(symbol)
                         + r"(?![A-Za-z0-9_])")
    return any(pattern.search(line) for line in src
               if not _is_comment(line, rel))


def subject_of(pre: str):
    """引用前面最近的那个像标识符的词。

    先跳过代码围栏（``` 之后的半截）和锚注释（``// ...``）——
    否则会拿上一段代码里的 ``cpp``、``Monitor`` 当主语。
    """
    pre = pre.rsplit("```", 1)[-1]
    pre = re.sub(r"//[^\n]*", " ", pre)
    words = [w for w in IDENT.findall(pre) if not looks_codeish(w)]
    if not words:
        return None
    return words[-1].split("::")[-1]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--source", action="append", required=True,
                    help="源码树根目录，可以给多次")
    ap.add_argument("--docs", default="docs",
                    help="母稿目录（默认 docs）")
    ap.add_argument("--tol", type=int, default=3,
                    help="行号相差多少行以内算对得上（默认 3）")
    args = ap.parse_args()

    roots = [Path(s).resolve() for s in args.source]
    for r in roots:
        if not r.is_dir():
            print("源码树不存在：{}".format(r), file=sys.stderr)
            return 2
    docs = REPO_ROOT / args.docs
    if not docs.is_dir():
        print("母稿目录不存在：{}".format(docs), file=sys.stderr)
        return 2

    # 按 --docs 反推合集 id：docs/source-tracks/<id>/… → 套用该合集的
    # 一级目录名单（与闸门 main() 里的 _track_id 同一个思路）。
    track_roots = (REPO_ROOT / "docs" / "source-tracks").resolve()
    docs_resolved = docs.resolve()
    track = None
    if docs_resolved != track_roots and track_roots in docs_resolved.parents:
        rel = docs_resolved.relative_to(track_roots)
        if rel.parts:
            track = rel.parts[0]
    ref = _ref_pattern(TRACK_PREFIXES.get(track, ()))
    sym_ref = _symbol_pattern(TRACK_PREFIXES.get(track, ()))
    if track and TRACK_PREFIXES.get(track):
        print("合集 {}：行内引用额外认 {}".format(
            track, ", ".join(TRACK_PREFIXES[track])))

    def make_reader():
        """返回 ``lines_of(rel)``：rel 在哪棵树里？先找到的那棵算数。"""
        cache = {}

        def lines_of(rel):
            if rel not in cache:
                found = None
                for root in roots:
                    p = root / rel
                    if p.is_file():
                        found = p.read_text(encoding="utf-8",
                                            errors="replace").splitlines()
                        break
                cache[rel] = found
            return cache[rel]

        return lines_of

    total = 0
    suspect = 0
    sym_total = 0
    sym_suspect = 0
    for doc in sorted(docs.rglob("*.md")):
        text = doc.read_text(encoding="utf-8")
        lines_of = make_reader()

        # ① 还没迁移的行号引用：主语的定义行跟文章写的行号对不上就报。
        for m in ref.finditer(text):
            rel = m.group("path")
            ln = int(m.group("start"))
            src = lines_of(rel)
            if src is None:
                continue
            subj = subject_of(text[max(0, m.start() - 120):m.start()])
            if not subj:
                continue
            dls = def_lines(src, subj)
            if not dls:
                continue
            total += 1
            if any(abs(d - ln) <= args.tol for d in dls):
                continue
            cand = min(dls, key=lambda d: abs(d - ln))
            suspect += 1
            line_no = text[:m.start()].count("\n") + 1
            print("{}:{}  {}:{}  「{}」→ 真身大概在 {}  |{}|".format(
                doc.relative_to(docs), line_no, rel, ln, subj, cand,
                src[cand - 1].strip()[:70]))

        # ② 正文符号引用（围栏外）：这个符号在文件里有没有**非注释**的出现。
        #    存在性由闸门核（``check_symbol``），但闸门核的是「文件里有没有
        #    这个词」—— 注释里的词也算。机械迁移就挑中过注释里的
        #    ``Copyright``：闸门是绿的，读者点过去什么都没有。这层体检
        #    专抓这种。
        in_fence = False
        for i, line in enumerate(text.splitlines(), start=1):
            if line.lstrip().startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            for m in sym_ref.finditer(line):
                rel = m.group("path")
                symbol = m.group("symbol")
                src = lines_of(rel)
                if src is None:
                    continue
                sym_total += 1
                if code_occurrence(src, rel, symbol):
                    continue
                sym_suspect += 1
                first = next((k + 1 for k, s in enumerate(src)
                              if symbol in s), None)
                shown = (src[first - 1].strip()[:70] if first
                         else "（文件里根本没有它）")
                print("{}:{}  {}:{}  只出现在注释里（或根本不在） |{}|".format(
                    doc.relative_to(docs), i, rel, symbol, shown))

    print("共 {} 个能定位到定义的行内引用，{} 个对不上（需要人看）".format(
        total, suspect))
    print("共 {} 个正文符号引用，{} 个只出现在注释里（需要人看）".format(
        sym_total, sym_suspect))
    return 1 if suspect else 0


if __name__ == "__main__":
    raise SystemExit(main())
