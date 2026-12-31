#!/usr/bin/env python3
"""把**正文里**的源码行号引用改成符号锚 —— ``path.c:123`` → ``path.c:dictAdd``。

**为什么只动正文**
------------------
2026-12-30 定：代码已经贴在文章里了，函数名、变量名就在眼前，
正文里再写「第 3404 行」是多余的。**代码块首的锚注释保留行号**
（``// src/dict.c:160-168``）—— 那是闸门逐字核对的依据，动了就得重写
整套块锚逻辑，不动它，闸门那三件事（文件在 / 行号在射程 / 抄的对不对）
照旧成立。

所以这个脚本**只扫围栏外的正文**：散文、表格、mermaid 节点。
围栏里的东西一个字不碰（块首锚、代码内容里的行号、diff / ``cat -n`` 输出）。

**符号从哪来**
--------------
按可靠性从高到低，取第一个能验真的：

1. **散文里已经写出来的那个名字** —— 句子里本来就写着
   `` `ngx_process_events_and_timers()`（`src/event/ngx_event.c:252-264`）``，
   那就用它。前提是这个名字**真的落在被引的那段源码里**（或它所属的函数体里），
   且在文件里存在 —— 验真过才用。
2. **行号所在的最外层函数** —— 用闸门现成的 ``_brace_blocks`` /
   ``_outermost_block`` 找到罩住这一行的函数体，再往回找签名。
3. **块尾的 typedef 名** —— ``typedef struct { … } ngx_xxx_t;`` 这种匿名结构体，
   名字在收尾那一行。
4. **文件作用域的定义** —— ``#define NGX_HAVE_EPOLL``、``struct foo`` 标签、
   全局声明。

每一步都要过**标识符边界**的存在性校验（不是子串搜索 —— 子串搜索会假绿，
那是闸门 ``check_symbol`` 现在的毛病）。验真不过就降到下一档；
全都不行就报「无法反推」，交人从上下文取。

**它不替人改句子**
------------------
``--apply`` 只写「可机械改」那一类 —— 符号唯一、验真通过、句子里没有
「第 N 行」这类位置短语。表格「位置」列整列删不删、散文「第 N 行」删掉
之后句子怎么通顺、mermaid 节点里的行号怎么处理，**都要人来看**，
脚本只把它们列成清单。

**只剩冒号和行号的引用**（``（`:1184`）``、``| `:4325` |``）
------------------------------------------------------------
2026-12-30 迁移时量出来 **1500 多处**：文件写在前面一句或表格的「文件」
行里，正文只留 ``:1184``。这类引用按三种情况处理：

1. **括号里只有它**（`` `foo()`（`:1184`）``）—— 名字已经写在眼前，
   行号纯属多余，**连括号一起删掉**（可机械改）；
2. **同一行有带路径的引用**（``（`Objecter.cc:2506` / `:2704`）``）——
   拿那个路径反推符号，改成 `` `Objecter.cc:_op_submit` ``（可机械改）；
3. **其余**（文件只在上下文里）—— 列入人工清单，并**给出建议**
   （从最近一处带路径的引用取文件、反推符号），由人拍板。

退出码：``0`` = 没有待改的；``1`` = 有待改的（``--apply`` 时表示真改了）；
``2`` = 用法或环境错。

**每个合集要用哪棵源码树** —— 与闸门同一张表，见
``tools/check-source-citations.py`` 的 docstring。用错版本反推出来的符号
大半是假的。
"""
from __future__ import annotations

import argparse
import ast
import importlib.util
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GATE_PATH = Path(__file__).resolve().parent / "check-source-citations.py"

FENCE = re.compile(r"^\s*```")
FRONT_MATTER = re.compile(r"\A---\n.*?\n---\n", re.S)

#: 反引号里的行号引用 —— 形状最明确，也包含**闸门认不出来**的那些
#: （裸文件名 ``worker.c:1496``、白名单外的一级目录）。
#: 闸门认不出来的引用在它眼里等于不存在，可它们照样是正文里的行号描述，
#: 该清还是得清。
BACKTICKED = re.compile(
    r"`(?P<path>[A-Za-z0-9_./+-]+\.[A-Za-z0-9]+):"
    r"(?P<start>\d+)(?:-(?P<end>\d+))?`")

#: 不带反引号的裸文件名引用（``heapam.c:1496``）。后缀表与闸门
#: ``BARE_FILE`` 对齐 —— 只认源码/配置文件，别把 ``example.com:8080`` 收进来。
BARE_PLAIN = re.compile(
    r"(?<![\w./:-])(?P<path>[A-Za-z_][\w.-]*\."
    r"(?:c|cc|cpp|h|hpp|hxx|py|pyi|rs|go|sql|toml|yaml|yml|json|js|ts|S|def|build|mk|in))"
    r":(?P<start>\d+)(?:-(?P<end>\d+))?(?![\w])")

#: **只剩冒号和行号**的引用：``（`:1184`）``、``| `:4325` |``。文件写在
#: 前面一句或表格的「文件」行里。与闸门的 ``INLINE_BARE_LINE`` 同一形状。
BARE_COLON = re.compile(r"`:(?P<start>\d+)(?:-(?P<end>\d+))?`")
#: 括号里**只有**一个裸行号引用 —— 连括号一起删掉。
PAREN_ONLY = re.compile(r"[（(]\s*`:\d+(?:-\d+)?`\s*[)）]")

#: 散文里的位置短语 —— 机械删掉必留病句，一律交人。
#:
#: 不收 ``L14`` / ``L13`` 这种形状 —— 那是**系列名**（postgresql L14、
#: linux-kernel L13），不是行号；误收只会把本可机械改的引用推进人工清单。
POSITION_PHRASE = re.compile(
    r"第\s*\d+\s*(?:[-~–—]|到|至)?\s*\d*\s*行"
    r"|\b\d+\s*[-~–—]\s*\d+\s*行\b")

#: 反引号里的标识符（可能是散文已经写出来的符号）。
BACKTICK_IDENT = re.compile(
    r"`(?P<name>[A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)*)\s*(?:\(\))?`")
#: 散文里带括号的名字（``ngx_process_events_and_timers()``）。
CALL_IDENT = re.compile(
    r"(?<![\w.])(?P<name>[A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)*)\s*\(\)")

#: 不能当符号的词 —— 控制流、关键字、常见宏。签名行上它们常出现在
#: 函数名之前（``if (x) {``、``return foo();``），误当符号就假绿了。
STOPWORDS = frozenset("""
if else for while do switch case return sizeof typeof defined
and or not in is assert likely unlikely min max abs
static const inline extern struct enum union class typedef
void int long short char float double signed unsigned bool
size_t ssize_t uint8_t uint16_t uint32_t uint64_t int32_t int64_t
NULL true false null self this new delete public private protected
""".split())

DEF_ABOVE = re.compile(r"(?<![\w.])([A-Za-z_][A-Za-z0-9_]*)\s*\(")
#: 数组 / 结构体初始化器：``static ngx_command_t ngx_xxx_commands[] = {``
#: —— 这类块里没有函数签名，往回找签名会挂到前一个函数头上（nginx 的
#: 指令表几乎全是这种形状）。
INIT_DECL = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:\[[^\]]*\])?\s*=\s*\{?\s*$")
#: 函数指针声明里的名字：``ngx_int_t (*ngx_http_log_handler)(…)``
FNPTR = re.compile(r"\(\s*\*+\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)")
TAG = re.compile(r"\b(?:struct|enum|union|class)\s+([A-Za-z_][A-Za-z0-9_]*)")
#: 块**本身**是结构体 / 枚举声明：标签名在行尾（后面最多跟一个 ``{``）。
TAG_DECL = re.compile(
    r"\b(?:struct|enum|union|class)\s+([A-Za-z_][A-Za-z0-9_]*)\s*\{?\s*$")
TYPEDEF_TAIL = re.compile(r"\}\s*([A-Za-z_][A-Za-z0-9_]*)\s*;")
MACRO = re.compile(r"^\s*#\s*define\s+([A-Za-z_][A-Za-z0-9_]*)")
SQL_CREATE = re.compile(
    r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP\s+|TEMPORARY\s+)?"
    r"(?:FUNCTION|PROCEDURE|TABLE|VIEW|INDEX|TYPE|TRIGGER|SEQUENCE|MATERIALIZED\s+VIEW)"
    r"(?:\s+IF\s+NOT\s+EXISTS)?\s+([A-Za-z_][A-Za-z0-9_.]*)", re.I)
#: 文件作用域的声明：``static ngx_int_t ngx_xxx;`` / ``int foo = 1;``
DECL = re.compile(
    r"^[A-Za-z_][\w\s\*]*?\b([A-Za-z_][A-Za-z0-9_]*)\s*(?:\[[^\]]*\])?\s*(?:=|;)")


@dataclass
class Ref:
    """正文里的一处行号引用。"""
    doc: Path
    lineno: int
    col: int
    text: str            # 原文（含反引号）
    path: str
    start: int
    end: int | None
    backticked: bool
    bare: bool = False   # 只剩冒号和行号（``:1184``）—— 路径在上下文里


@dataclass
class Proposal:
    ref: Ref
    bucket: str          # mechanical / manual / unresolved
    symbol: str | None = None
    how: str = ""        # prose / prose-block / enclosing / typedef / macro / tag / decl / sql
    reason: str = ""     # manual / unresolved 的原因
    new_text: str = ""
    #: 要替换掉的原文与它的位置 —— 删括号时比 ``ref.text`` 长（连括号一起）。
    expect: str = ""
    span: tuple[int, int] | None = None


@dataclass
class DocReport:
    doc: Path
    proposals: list[Proposal] = field(default_factory=list)
    tables: list[str] = field(default_factory=list)

    def count(self, bucket: str) -> int:
        return sum(1 for p in self.proposals if p.bucket == bucket)


def load_gate():
    """按路径加载闸门 —— 文件名带连字符，``import`` 不了。"""
    spec = importlib.util.spec_from_file_location("source_citation_gate", GATE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------- 扫正文
def iter_prose(text: str):
    """逐行给**围栏外**的正文：``(行号, 行内容)``。front matter 不算正文。"""
    body = FRONT_MATTER.sub("", text, count=1)
    offset = text[:len(text) - len(body)].count("\n")
    in_fence = False
    for i, line in enumerate(body.splitlines(), start=1 + offset):
        if FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        yield i, line


def find_refs(doc: Path, text: str, gate_inline) -> list[Ref]:
    """一行里所有行号引用 —— 反引号形态、闸门认得的形态、裸文件名形态、
    以及只剩冒号和行号的形态。

    四套正则取并集并按位置去重：反引号形态优先（它最明确），
    闸门形态补上 ``auto/modules:447`` 这种**没有扩展名**的路径。
    """
    out: list[Ref] = []
    for lineno, line in iter_prose(text):
        taken: list[tuple[int, int]] = []

        def claim(m, backticked: bool, bare: bool = False) -> None:
            span = (m.start(), m.end())
            if any(not (span[1] <= a or span[0] >= b) for a, b in taken):
                return
            taken.append(span)
            out.append(Ref(
                doc=doc, lineno=lineno, col=m.start(), text=m.group(0),
                path=m.group("path") if not bare else "",
                start=int(m.group("start")),
                end=int(m.group("end")) if m.group("end") else None,
                backticked=backticked, bare=bare))

        for m in BACKTICKED.finditer(line):
            claim(m, True)
        for m in gate_inline.finditer(line):
            claim(m, False)
        for m in BARE_PLAIN.finditer(line):
            claim(m, False)
        for m in BARE_COLON.finditer(line):
            claim(m, True, bare=True)
    return out


# ---------------------------------------------------------------- 反推符号
class Resolver:
    """把 ``path:行号`` 变成 ``path:符号``。文件内容与括号块都按文件缓存。"""

    def __init__(self, gate, checker):
        self.gate = gate
        self.checker = checker
        self._lines: dict[str, list[str] | None] = {}
        self._joined: dict[str, str] = {}
        self._blocks: dict[str, list[tuple[int, int]]] = {}
        self._py: dict[str, object] = {}

    # -- 源码侧 --
    def lines(self, rel: str) -> list[str] | None:
        if rel in self._lines:
            return self._lines[rel]
        lines = None
        if self.checker.is_repo_path(rel):
            lines = self.gate._read_source(REPO_ROOT / rel)
        else:
            cands = self.checker.source_candidates(rel)
            lines = cands[0][1] if cands else None
        self._lines[rel] = lines
        return lines

    def joined(self, rel: str) -> str:
        if rel not in self._joined:
            lines = self.lines(rel)
            self._joined[rel] = "\n".join(lines) if lines else ""
        return self._joined[rel]

    def blocks(self, rel: str) -> list[tuple[int, int]]:
        if rel not in self._blocks:
            lines = self.lines(rel) or []
            self._blocks[rel] = self.gate._brace_blocks(lines)
        return self._blocks[rel]

    def exists(self, rel: str, symbol: str) -> bool:
        """标识符**边界**上的存在性 —— 不是子串搜索（子串会假绿）。"""
        if not symbol or symbol in STOPWORDS:
            return False
        return re.search(r"(?<![A-Za-z0-9_])" + re.escape(symbol)
                        + r"(?![A-Za-z0-9_])", self.joined(rel)) is not None

    def in_range(self, rel: str, symbol: str, lo: int, hi: int) -> bool:
        lines = self.lines(rel) or []
        lo = max(1, lo)
        hi = min(len(lines), hi)
        pat = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(symbol)
                         + r"(?![A-Za-z0-9_])")
        return any(pat.search(l) for l in lines[lo - 1:hi])

    # -- 各档反推 --
    def prose_symbol(self, rel: str, line: str, ref: Ref,
                     block: tuple[int, int] | None) -> tuple[str, str] | None:
        """散文里已经写出来的名字，且验真落在被引的那段里。"""
        lo, hi = ref.start, ref.end or ref.start
        cands: list[tuple[int, str]] = []
        for rx in (BACKTICK_IDENT, CALL_IDENT):
            for m in rx.finditer(line):
                name = m.group("name")
                for form in (name, name.rsplit("::", 1)[-1]):
                    if form and form not in STOPWORDS:
                        cands.append((abs(m.start() - ref.col), form))
        # 宏降权：``ngx_string`` 这种在文件里到处都有的宏，当锚等于没锚 ——
        # 读者跳过去看到的是几十处无关的用法。先挑不是宏的，实在没有再回头。
        for allow_macro in (False, True):
            for _dist, name in sorted(cands):
                if not self.exists(rel, name) or not self.defined_like(rel, name):
                    continue
                if not allow_macro and self.is_macro(rel, name):
                    continue
                if self.in_range(rel, name, lo - 1, hi + 1):
                    return name, "prose"
                if block and self.in_range(rel, name, block[0], block[1]):
                    return name, "prose-block"
        return None

    def defined_like(self, rel: str, symbol: str) -> bool:
        """这个名字在文件里是**定义形状**吗（函数 / 宏 / 结构体标签 / typedef / 数组）？

        散文候选要过这一关：``cl->buf->tag`` 里的 ``tag`` 确实「出现在被引的那段里」，
        可它是结构体字段，跳过去看到的是几十处 ``->tag``。锚要指的是**东西**，
        不是随处可见的字段名。
        """
        esc = re.escape(symbol)
        text = self.joined(rel)
        patterns = (
            r"(?<![A-Za-z0-9_])" + esc + r"\s*\(",                     # 函数 / 函数指针
            r"^\s*#\s*define\s+" + esc + r"(?![A-Za-z0-9_])",            # 宏
            r"\b(?:struct|enum|union|class)\s+" + esc + r"(?![A-Za-z0-9_])",
            r"\}\s*" + esc + r"\s*;",                                  # typedef 收尾
            r"(?<![A-Za-z0-9_])" + esc + r"\s*\[[^\]]*\]\s*=",          # 数组定义
        )
        return any(re.search(p, text, re.M) for p in patterns)

    def is_macro(self, rel: str, symbol: str) -> bool:
        """这个名字在文件里是 ``#define`` 出来的宏吗？"""
        return re.search(r"^\s*#\s*define\s+" + re.escape(symbol)
                         + r"(?![A-Za-z0-9_])", self.joined(rel), re.M) is not None

    def callable(self, rel: str, symbol: str) -> bool:
        """这个名字在文件里**以 ``NAME(`` 的形状**出现过。

        只验「存在」会把类型名当函数名 —— ``ngx_int_t (*handler)(...)``
        这种声明里，``ngx_int_t`` 后面就跟着 ``(``，存在性校验过得去，
        可它不是函数。加上「后面真跟一对括号」这一条，类型名就被筛掉了。
        """
        return re.search(r"(?<![A-Za-z0-9_])" + re.escape(symbol) + r"\s*\(",
                         self.joined(rel)) is not None

    def enclosing(self, rel: str, start: int, end: int | None):
        """罩住这一行的最外层块 + 它的名字。

        备注只在**跨多个函数**时给 —— 那意味着一个区间罩住了好几段代码，
        拿其中一个函数名当锚会指错，得人来看。「文件作用域」「认不出名字」
        都不算问题：后面几档（宏、结构体标签、typedef 收尾）还能救回来。
        """
        lines = self.lines(rel) or []
        blocks = self.blocks(rel)
        outer = self.gate._outermost_block(blocks, start)
        if outer is None:
            # 引的常常正是**函数签名那一行** —— 大括号在下面几行，
            # 这一行不在任何块里。往后找开括号，但窗口里不许出现
            # 「已经说完的语句」（以 ``;`` 收尾）：那说明这是两段代码之间的
            # 全局声明，往后认会挂到下一个函数头上。
            outer = self._next_block(lines, blocks, start)
            if outer is None:
                return None, None, ""
        multi = bool(end) and not (outer[0] <= end <= outer[1])
        note = "跨多个函数" if multi else ""
        # 开括号**那一行本身**也要看：C 里 ``void foo(void) {`` 与
        # ``static ngx_command_t cmds[] = {`` 的名字就写在同一行上。
        above = range(outer[0], max(0, outer[0] - 13), -1)
        # 0) 初始化器：``… ngx_stream_proxy_commands[] = {`` —— 块本身是数组，
        #    名字在等号左边，不在签名里。
        for i in range(outer[0], max(0, outer[0] - 4), -1):
            text = lines[i - 1].strip() if 0 < i <= len(lines) else ""
            m = INIT_DECL.search(text)
            if m and self.exists(rel, m.group(1)):
                return outer, m.group(1), note
        # 0.5) 块本身是 ``struct foo {`` / ``typedef struct foo {``：用标签名。
        #      要求标签在行尾 —— ``static ngx_int_t foo(struct bar *p) {``
        #      里的 ``struct bar`` 不是这个块的名字。
        for i in range(outer[0], max(0, outer[0] - 4), -1):
            text = lines[i - 1].strip() if 0 < i <= len(lines) else ""
            m = TAG_DECL.search(text)
            if m and m.group(1) not in STOPWORDS and self.exists(rel, m.group(1)):
                return outer, m.group(1), note
        # 1) 函数指针声明：``ngx_int_t (*ngx_http_xxx)(…)`` —— 名字在括号里
        for i in above:
            text = lines[i - 1] if 0 < i <= len(lines) else ""
            for m in FNPTR.finditer(text):
                name = m.group(1)
                if name not in STOPWORDS and self.exists(rel, name):
                    return outer, name, note
        # 2) 往回找函数签名（要求这个文件里真出现过 ``NAME(``）
        for i in above:
            text = lines[i - 1] if 0 < i <= len(lines) else ""
            for m in DEF_ABOVE.finditer(text):
                name = m.group(1)
                if (name not in STOPWORDS and self.exists(rel, name)
                        and self.callable(rel, name)):
                    return outer, name, note
        # 3) 结构体 / 枚举 / 联合 / 类的标签 —— 头文件里的引用多半落在这种块里
        for i in above:
            text = lines[i - 1] if 0 < i <= len(lines) else ""
            m = TAG.search(text)
            if m and m.group(1) not in STOPWORDS and self.exists(rel, m.group(1)):
                return outer, m.group(1), note
        # 4) 匿名结构体：名字在收尾那行（``} ngx_xxx_t;``）
        tail = lines[outer[1] - 1] if 0 < outer[1] <= len(lines) else ""
        m = TYPEDEF_TAIL.search(tail)
        if m and self.exists(rel, m.group(1)):
            return outer, m.group(1), note
        return outer, None, note

    @staticmethod
    def _next_block(lines, blocks, start: int, window: int = 12):
        """``start`` 之后第一个开括号的块 —— 签名行引的就是它。

        窗口里出现以 ``;`` 收尾的行就放弃：那是**已经说完的语句**
        （全局声明、位域、``#define``），往后认会挂到下一个函数头上。
        """
        cands = [b for b in blocks if start <= b[0] <= start + window]
        if not cands:
            return None
        outer = max(cands, key=lambda b: b[1] - b[0])
        for i in range(start, outer[0]):
            text = lines[i - 1].strip() if 0 < i <= len(lines) else ""
            if text.endswith(";") or text.startswith(("#include", "#define")):
                return None
        return outer

    def file_scope(self, rel: str, start: int) -> tuple[str, str] | None:
        """文件作用域的定义：宏、结构体标签、全局声明、SQL 对象。"""
        lines = self.lines(rel) or []
        if not (0 < start <= len(lines)):
            return None
        text = lines[start - 1]
        m = MACRO.match(text)
        if m and self.exists(rel, m.group(1)):
            return m.group(1), "macro"
        m = TAG.search(text)
        if m and self.exists(rel, m.group(1)):
            return m.group(1), "tag"
        m = DECL.match(text.strip())
        if m and self.exists(rel, m.group(1)):
            return m.group(1), "decl"
        if rel.endswith((".sql", ".def")):
            for i in range(start, max(0, start - 200), -1):
                m = SQL_CREATE.search(lines[i - 1])
                if m:
                    name = m.group(1).split(".")[-1]
                    if self.exists(rel, name):
                        return name, "sql"
        return None

    def python_def(self, rel: str, start: int, end: int | None):
        """Python 没有大括号 —— 用 AST 找罩住这一行的 def / class。"""
        if not rel.endswith((".py", ".pyi")):
            return None
        if rel not in self._py:
            src = "\n".join(self.lines(rel) or [])
            try:
                self._py[rel] = ast.parse(src)
            except SyntaxError:
                self._py[rel] = None
        tree = self._py[rel]
        if tree is None:
            return None
        best = None
        hi = end or start
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                     ast.ClassDef)):
                continue
            lo_n = node.lineno
            hi_n = getattr(node, "end_lineno", lo_n) or lo_n
            if lo_n <= start and hi <= hi_n:
                if best is None or lo_n > best.lineno:
                    best = node
        if best is None:
            return None
        name = best.name
        return (name, "enclosing") if self.exists(rel, name) else None

    def derive(self, ref: Ref, line: str) -> tuple[str | None, str, str]:
        """返回 ``(符号, 怎么来的, 备注)``。符号为 None 时备注说明为什么。"""
        rel = ref.path
        lines = self.lines(rel)
        if lines is None:
            return None, "", "源码文件不在树里（或裸文件名多处同名）"
        if ref.start < 1 or ref.start > len(lines):
            return None, "", "行号越界（文件只有 {} 行）—— 多半是版本漂移".format(len(lines))

        block, name, note = self.enclosing(rel, ref.start, ref.end)
        prose = self.prose_symbol(rel, line, ref, block)
        if prose:
            # 散文里那个名字**就落在被引的区间里** —— 区间跨几个函数也不怕，
            # 锚指的是它，不是「这段代码属于哪个函数」。
            return prose[0], prose[1], "" if prose[1] == "prose" else note

        py = self.python_def(rel, ref.start, ref.end)
        if py:
            return py[0], py[1], note
        if name:
            return name, "enclosing", note
        fs = self.file_scope(rel, ref.start)
        if fs:
            return fs[0], fs[1], note
        if block is not None:
            return None, "", note or "函数体找到了但认不出名字"
        return None, "", note or "这一行上认不出可核的符号（文件作用域）"


# ---------------------------------------------------------------- 表格
def table_columns(text: str) -> tuple[list[str], set[tuple[int, str]]]:
    """哪些表格列**整列都是行号引用** —— 那种列该删，不该改。

    判据：一列里至少 3 个单元格是纯引用，且占该列非空单元格 60% 以上。
    返回 ``(说明, 该列里那些纯单元格)`` —— 纯单元格里的引用**不许机械改**：
    改完一列全是同一个函数名（一张表七行写同一个符号），比留着行号更糟。
    """
    rows: dict[int, list[str]] = {}
    for lineno, line in iter_prose(text):
        if line.lstrip().startswith("|"):
            rows[lineno] = [c.strip() for c in line.strip().strip("|").split("|")]
    if not rows:
        return [], set()
    notes: list[str] = []
    pure_cells: set[tuple[int, str]] = set()
    table_spans: list[list[int]] = []
    for n in sorted(rows):
        if table_spans and n == table_spans[-1][-1] + 1:
            table_spans[-1].append(n)
        else:
            table_spans.append([n])
    for span in table_spans:
        width = max(len(rows[n]) for n in span)
        for col in range(width):
            cells = [rows[n][col] for n in span if col < len(rows[n])]
            filled = [c for c in cells if c and not set(c) <= set("-: ")]
            hits = [c for c in filled
                    if BACKTICKED.fullmatch(c) or BARE_COLON.fullmatch(c)]
            if len(hits) >= 3 and len(hits) >= 0.6 * max(1, len(filled)):
                notes.append("第 {} 行起的表格第 {} 列整列是行号引用"
                             "（{}/{} 格）—— 建议删列并同步表头".format(
                                 span[0], col + 1, len(hits), len(filled)))
                for n in span:
                    if col < len(rows[n]) and rows[n][col] in hits:
                        pure_cells.add((n, rows[n][col]))
    return notes, pure_cells


# ---------------------------------------------------------------- 主流程
def classify(line: str, symbol: str | None, note: str) -> str:
    if symbol is None:
        return "unresolved"
    if POSITION_PHRASE.search(line):
        return "manual"          # 删掉位置短语后句子要重写
    if note:
        return "manual"          # 跨多个函数 / 认不出名字
    return "mechanical"


def _bare_proposal(resolver: Resolver, ref: Ref, line: str,
                   pure_cells: set[tuple[int, str]],
                   same_line: list[Ref],
                   path_refs: list[Ref]) -> Proposal:
    """``（`:1184`）`` 这种只剩冒号和行号的引用怎么改。

    三档（见模块 docstring）：括号里只有它 → 连括号删掉；同一行有带路径的
    引用 → 拿那个路径反推符号；其余 → 人工，附一条建议。
    """
    if (ref.lineno, ref.text) in pure_cells:
        return Proposal(ref=ref, bucket="manual",
                        reason="所在表格列整列是行号引用 —— 删列还是改符号要人定")
    if POSITION_PHRASE.search(line):
        return Proposal(ref=ref, bucket="manual",
                        reason="句子里有「第 N 行」这类位置短语 —— 删掉后要重写")

    # 1) 括号里只有它：名字就在眼前，行号是多余的。
    for m in PAREN_ONLY.finditer(line):
        if m.start() <= ref.col < m.end():
            return Proposal(ref=ref, bucket="mechanical", how="delete",
                            new_text="", expect=m.group(0),
                            span=(m.start(), m.end()))

    # 2) 同一行有带路径的引用：拿最近的那个路径反推符号。
    sibling = None
    for cand in same_line:
        if not cand.path:
            continue
        if sibling is None or abs(cand.col - ref.col) < abs(sibling.col - ref.col):
            sibling = cand
    if sibling is not None:
        synth = Ref(doc=ref.doc, lineno=ref.lineno, col=ref.col, text=ref.text,
                    path=sibling.path, start=ref.start, end=ref.end,
                    backticked=True)
        symbol, how, note = resolver.derive(synth, line)
        if symbol and not note:
            return Proposal(ref=ref, bucket="mechanical", symbol=symbol, how=how,
                            new_text="`{}:{}`".format(sibling.path, symbol),
                            reason="路径取自同一行的 {}".format(sibling.text))
        return Proposal(ref=ref, bucket="manual", symbol=symbol, how=how,
                        reason="同一行有 {}，但反推不出符号：{}".format(
                            sibling.text, note or "认不出可核的符号"))

    # 3) 文件只在上下文里：人工，附一条建议（不自动改）。
    hint = ""
    near = None
    for cand in path_refs:
        if cand.lineno > ref.lineno or ref.lineno - cand.lineno > 40:
            continue
        if near is None or cand.lineno > near.lineno:
            near = cand
    if near is not None:
        synth = Ref(doc=ref.doc, lineno=ref.lineno, col=ref.col, text=ref.text,
                    path=near.path, start=ref.start, end=ref.end, backticked=True)
        symbol, _how, _note = resolver.derive(synth, line)
        if symbol:
            hint = "（建议 `{}:{}`，路径取自第 {} 行的 {}）".format(
                near.path, symbol, near.lineno, near.text)
    return Proposal(ref=ref, bucket="manual",
                    reason="文件只写在上下文里 —— 得人取符号或删掉{}".format(hint))


def process_doc(gate, checker, resolver: Resolver, doc: Path) -> DocReport:
    text = doc.read_text(encoding="utf-8")
    refs = find_refs(doc, text, checker.inline_ref)
    report = DocReport(doc=doc)
    notes, pure_cells = table_columns(text)
    report.tables = notes
    lines = {n: l for n, l in iter_prose(text)}
    by_line: dict[int, list[Ref]] = {}
    for ref in refs:
        by_line.setdefault(ref.lineno, []).append(ref)
    path_refs = sorted((r for r in refs if r.path), key=lambda r: (r.lineno, r.col))
    line_symbols: dict[int, set[str]] = {}
    for ref in refs:
        line = lines.get(ref.lineno, "")
        if ref.bare:
            report.proposals.append(_bare_proposal(
                resolver, ref, line, pure_cells, by_line.get(ref.lineno, []),
                path_refs))
            continue
        symbol, how, note = resolver.derive(ref, line)
        bucket = classify(line, symbol, note)
        new_text = ""
        if symbol:
            body = "{}:{}".format(ref.path, symbol)
            new_text = "`{}`".format(body) if ref.backticked else body
        if bucket == "mechanical" and (ref.lineno, ref.text) in pure_cells:
            bucket, note = "manual", "所在表格列整列是行号引用 —— 删列还是改符号要人定"
        elif bucket == "mechanical":
            seen = line_symbols.setdefault(ref.lineno, set())
            if symbol in seen:
                bucket, note = "manual", "同一行两处引用解析成同一个符号 —— 合并还是保留要人定"
            else:
                seen.add(symbol)
        report.proposals.append(Proposal(
            ref=ref, bucket=bucket, symbol=symbol, how=how,
            reason=note, new_text=new_text))
    return report


def apply_report(report: DocReport) -> int:
    """只写「可机械改」那一类；其余一个字不动。"""
    edits = [p for p in report.proposals
             if p.bucket == "mechanical" and (p.new_text or p.span)]
    if not edits:
        return 0
    text = report.doc.read_text(encoding="utf-8")
    out_lines = text.splitlines(keepends=True)
    grouped: dict[int, list[Proposal]] = {}
    for p in edits:
        grouped.setdefault(p.ref.lineno, []).append(p)

    def where(p: Proposal) -> tuple[int, int]:
        return p.span if p.span else (p.ref.col, p.ref.col + len(p.ref.text))

    for lineno, props in grouped.items():
        line = out_lines[lineno - 1]
        for p in sorted(props, key=lambda x: -where(x)[0]):
            start, end = where(p)
            expect = p.expect or p.ref.text
            if line[start:end] != expect:
                continue        # 行内容与扫描时不一致（并发改动）—— 宁可不动
            line = line[:start] + p.new_text + line[end:]
        out_lines[lineno - 1] = line
    report.doc.write_text("".join(out_lines), encoding="utf-8")
    return len(edits)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="把正文里的源码行号引用改成符号锚（默认 dry-run）")
    parser.add_argument("--source", action="append", default=None, metavar="DIR",
                        help="源码树根目录；可以给多次")
    parser.add_argument("--docs", default="docs/source-tracks/nginx",
                        help="要改的文章目录（相对仓库根）")
    parser.add_argument("--apply", action="store_true",
                        help="真写盘（只写「可机械改」那一类）")
    parser.add_argument("--report", metavar="FILE",
                        help="把逐条清单写到这个文件（stdout 只留汇总）")
    parser.add_argument("--kernel-tree", action="store_true",
                        help="按 Linux 内核树扩展可识别的一级目录与根级文件")
    parser.add_argument("--extra-prefix", action="append", default=None,
                        metavar="DIR", help="额外认的一级目录名，可给多次")
    parser.add_argument("--root-file", action="append", default=None,
                        metavar="NAME", help="额外认的根级文件名，可给多次")
    args = parser.parse_args()

    sources = args.source or []
    if not sources:
        print("必须给 --source（不带时闸门默认仓库根，引用会全报「文件不存在」）",
              file=sys.stderr)
        return 2
    source_roots: list[Path] = []
    for one in sources:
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

    gate = load_gate()
    extra = list(args.extra_prefix or [])
    roots = list(args.root_file or [])
    if args.kernel_tree:
        extra.extend(gate.KERNEL_TREES)
        roots.extend(gate.KERNEL_ROOT_FILES)
    track = gate._track_id(docs_root)
    if track:
        extra.extend(p for p in gate.TRACK_PREFIXES.get(track, ()) if p not in extra)
        roots.extend(f for f in gate.TRACK_ROOT_FILES.get(track, ()) if f not in roots)

    checker = gate.Checker(source_roots, docs_root, extra, roots)
    resolver = Resolver(gate, checker)

    docs = sorted(p for p in docs_root.rglob("*.md") if p.name != "_index.md")
    if not docs:
        print("文章目录里没有文章：{}".format(docs_root), file=sys.stderr)
        return 2

    reports = [process_doc(gate, checker, resolver, d) for d in docs]
    detail: list[str] = []
    total = {"mechanical": 0, "manual": 0, "unresolved": 0}
    for rep in reports:
        rel = rep.doc.relative_to(REPO_ROOT)
        for bucket in total:
            total[bucket] += rep.count(bucket)
        for p in rep.proposals:
            if p.bucket == "mechanical":
                arrow = p.new_text if p.new_text else "（连括号一起删掉）"
                detail.append("{}:{}: {} → {}  [{}]{}".format(
                    rel, p.ref.lineno, p.ref.text, arrow, p.how,
                    "（{}）".format(p.reason) if p.reason else ""))
            else:
                detail.append("{}:{}: {}  ← {}（{}）".format(
                    rel, p.ref.lineno, p.ref.text, p.bucket,
                    p.reason or "句子里有位置短语"))
        for note in rep.tables:
            detail.append("{}: {}".format(rel, note))

    if args.apply:
        written = sum(apply_report(r) for r in reports)
        print("已改 {} 处（只写「可机械改」那一类）。".format(written))

    print("{} 篇文章：可机械改 {} / 需人工 {} / 无法反推 {}".format(
        len(docs), total["mechanical"], total["manual"], total["unresolved"]))
    if args.report:
        Path(args.report).write_text("\n".join(detail) + "\n", encoding="utf-8")
        print("逐条清单：{}".format(args.report))
    else:
        print()
        print("\n".join(detail))

    pending = total["mechanical"] + total["manual"] + total["unresolved"]
    return 1 if pending else 0


if __name__ == "__main__":
    sys.exit(main())
