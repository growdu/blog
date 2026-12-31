#!/usr/bin/env python3
"""审校信号检查器 —— 把 review/README.md 里的机械指标变成可复现的信号。

为什么存在
----------
``review/README.md`` 定义了一套严谨的内容审校规范，但其中最容易漏的一类检查
（AI 味信号、证据密度、章节结构）靠人眼数：同一篇文章今天判「有 AI 味」、
明天判「没有」，谁都说不清依据，也无法回归。

这个脚本把这类**可计算的**指标固定下来，对每篇文章输出一组带编号的信号
（位置、摘录、计数）。它**不下结论**——「是不是空泛评价」「技术深度够不够」
仍然要读上下文的人来判断。工具只负责把「值得看一眼的地方」标出来。

信号不是门禁：命中信号不会让脚本返回非零退出码。一篇老文章的历史问题
不该永久卡住流水线。

用法::

    python3 tools/review-check.py docs/source-tracks/postgresql/L05-access-transam/postgresql-mvcc/index.md
    python3 tools/review-check.py docs/database docs/db --json --out /tmp/s.json

只读：不修改任何被检文件，也不往仓库里写文件。
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCS_ROOT = REPO_ROOT / "docs"

HEADING = "heading"
PARAGRAPH = "paragraph"
CODE = "code"
LIST = "list"
TABLE = "table"
QUOTE = "quote"
HTML = "html"

FENCE_RE = re.compile(r"^\s*(```+|~~~+)(.*)$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
LIST_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+")
TABLE_RE = re.compile(r"^\s*\|.*\|\s*$")
QUOTE_RE = re.compile(r"^\s*>")
# 顶格的块级 HTML 容器（交互组件、折叠块、图框）是一个整体，不是散文段：
# 它内部的标签、属性全算字数会把一个组件报成「超长段落」。只认容器标签，
# ``<font>``/``<span>`` 这类内联包着的字句仍然是段落。缩进的不算（那是代码）。
HTML_BLOCK_RE = re.compile(
    r"^<(?:div|details|summary|figure|figcaption|section|article|aside|center|"
    r"template|video|iframe|audio|picture|svg|form|table|noscript|nav|header|"
    r"footer|main)\b", re.I)
IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
# 链接与图片的区别在 ``!`` 上，而 ``!`` 出现在 ``[`` **之前**——
# 用 ``(?<!\!)`` 挂在 ``]`` 前面是拦不住图片的，只能把 ``!`` 收进捕获组。
LINK_RE = re.compile(r"(!?)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")


@dataclass
class Block:
    kind: str
    text: str
    line: int
    level: int = 0
    # 代码块的语言标记（```mermaid / ```c / ```shell …）。空串表示没有标记。
    # mermaid 的图要单独识别，所以这个信息不能丢在解析系列。
    lang: str = ""


@dataclass
class Signal:
    rule: str
    severity: str
    line: int
    excerpt: str
    detail: str

    def to_dict(self) -> dict:
        return {
            "rule": self.rule,
            "severity": self.severity,
            "line": self.line,
            "excerpt": self.excerpt,
            "detail": self.detail,
        }


@dataclass
class Doc:
    path: Path
    pillar: str
    slug: str
    title: str
    text: str
    lines: list[str]
    blocks: list[Block]
    signals: list[Signal] = field(default_factory=list)
    depth: dict = field(default_factory=dict)
    #: ``docs/`` 的根。判断「下一篇」时用它给向上查找划边界——
    #: 否则临时目录里的文件会一路往上找到文件系统根。
    docs_root: Path = DOCS_ROOT

    @property
    def rel_path(self) -> str:
        return self.path.relative_to(REPO_ROOT).as_posix()

    def paragraphs(self) -> list[Block]:
        return [b for b in self.blocks if b.kind == PARAGRAPH]

    def excerpt(self, line: int, limit: int = 120) -> str:
        """The source line at ``line`` (1-based), truncated."""
        if 1 <= line <= len(self.lines):
            text = self.lines[line - 1].strip()
        else:
            text = ""
        return text[:limit]


# 规则注册表：每个任务往里追加自己的规则函数。
RULES: list = []


# --- AI 味信号 -------------------------------------------------------------
#
# 对应 review/README.md 的「常见 AI 味信号」一节。每条规则只标位置，
# 不下结论——连接词多不等于文风差，得看上下文。

CONNECTORS = ("首先", "其次", "最后", "此外", "值得注意的是",
              "总而言之", "综上所述", "总的来说", "事实上")
CONNECTOR_RATIO = 0.15

VAGUE_WORDS = ("高效", "全面", "显著", "至关重要", "强大", "极大",
               "非常好", "行业领先", "完美")
LONG_PARAGRAPH = 200

GENERIC_ENDINGS = ("希望本文", "本文到此结束", "以上就是", "让我们一起")
GENERIC_ENDING_RE = re.compile(r"随着.{0,20}的发展")

SENTENCE_SPLIT_RE = re.compile(r"[。！？!?；;]")
DUPLICATE_THRESHOLD = 0.85
DUPLICATE_MIN_LEN = 12
DUPLICATE_MIN_CJK = 15
CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _paragraphs_with_index(doc: Doc) -> list[tuple[int, Block]]:
    return [(index, b) for index, b in enumerate(doc.blocks) if b.kind == PARAGRAPH]


def rule_aif_01(doc: Doc) -> list[Signal]:
    """Paragraphs that open with a structural connector.

    Only the paragraph start counts: 「最后」 inside a sentence is not a
    structural connector, and counting it would drown the signal in noise.
    """
    paragraphs = doc.paragraphs()
    if not paragraphs:
        return []
    hits = []
    for block in paragraphs:
        for word in CONNECTORS:
            if block.text.startswith(word):
                hits.append((block.line, word))
                break
    ratio = len(hits) / len(paragraphs)
    if ratio <= CONNECTOR_RATIO:
        return []
    line = hits[0][0]
    detail = f"{len(hits)}/{len(paragraphs)} 段落以连接词开头（{ratio:.0%}）: " + \
             "、".join(f"L{ln} {word}" for ln, word in hits[:8])
    return [Signal("AIF-01", "warn", line, doc.excerpt(line), detail)]


def rule_aif_02(doc: Doc) -> list[Signal]:
    """Empty praise with nothing backing it up."""
    hits = []
    for index, block in _paragraphs_with_index(doc):
        for word in VAGUE_WORDS:
            if word not in block.text:
                continue
            has_number = re.search(r"\d", block.text) is not None
            next_kind = doc.blocks[index + 1].kind if index + 1 < len(doc.blocks) else ""
            supported = has_number or next_kind in (CODE, TABLE)
            if not supported:
                hits.append((block.line, word))
    if not hits:
        return []
    line = hits[0][0]
    detail = f"{len(hits)} 处空泛评价无证据支撑: " + \
             "、".join(f"L{ln} {word}" for ln, word in hits[:8])
    return [Signal("AIF-02", "warn", line, doc.excerpt(line), detail)]


def rule_aif_03(doc: Doc) -> list[Signal]:
    """Paragraphs long enough to hide several claims in one breath."""
    hits = [(b.line, len(b.text)) for b in doc.paragraphs() if len(b.text) > LONG_PARAGRAPH]
    if not hits:
        return []
    line = hits[0][0]
    detail = f"{len(hits)} 段超过 {LONG_PARAGRAPH} 字: " + \
             "、".join(f"L{ln}({size}字)" for ln, size in hits[:8])
    return [Signal("AIF-03", "warn", line, doc.excerpt(line), detail)]


def rule_aif_04(doc: Doc) -> list[Signal]:
    """The closing paragraph that says nothing."""
    paragraphs = doc.paragraphs()
    if not paragraphs:
        return []
    tail = paragraphs[-3:]
    hits = []
    for block in tail:
        for word in GENERIC_ENDINGS:
            if word in block.text:
                hits.append((block.line, word))
                break
        else:
            if GENERIC_ENDING_RE.search(block.text):
                hits.append((block.line, "随着…的发展"))
    if not hits:
        return []
    line = hits[0][0]
    detail = "结尾出现泛化收尾语: " + "、".join(f"L{ln} {word}" for ln, word in hits)
    return [Signal("AIF-04", "warn", line, doc.excerpt(line), detail)]


def rule_aif_05(doc: Doc) -> list[Signal]:
    """Sentences that say the same thing twice.

    Only sentences written in Chinese prose count.  Code-introduction
    lines like 「事务 XID=200 执行：」 and 「事务 XID=300 执行：」 are
    93% identical but are parallel structure, not redundancy -- flagging
    them would bury the real finding under noise.
    """
    sentences = []
    for block in doc.paragraphs():
        for piece in SENTENCE_SPLIT_RE.split(block.text):
            piece = piece.strip()
            if len(piece) < DUPLICATE_MIN_LEN:
                continue
            if len(CJK_RE.findall(piece)) < DUPLICATE_MIN_CJK:
                continue
            sentences.append((block.line, piece))
    buckets: dict[int, list[tuple[int, str]]] = {}
    for line, sentence in sentences:
        buckets.setdefault(len(sentence) // 5, []).append((line, sentence))
    pairs = []
    for group in buckets.values():
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                a, b = group[i][1], group[j][1]
                similarity = difflib.SequenceMatcher(None, a, b).ratio()
                if similarity >= DUPLICATE_THRESHOLD:
                    pairs.append((group[i][0], group[j][0], similarity))
    if not pairs:
        return []
    line = pairs[0][0]
    detail = f"{len(pairs)} 对近似重复句: " + \
             "、".join(f"L{a}~L{b}({sim:.2f})" for a, b, sim in pairs[:5])
    return [Signal("AIF-05", "warn", line, doc.excerpt(line), detail)]


RULES.extend([rule_aif_01, rule_aif_02, rule_aif_03, rule_aif_04, rule_aif_05])


#: 一段里几处加粗算「加粗过密」。
#:
#: 实测（2026-12-07，全树 535 篇工作面）：已审的 18 篇里一篇都没过线，
#: 未审的有 9.4% 过线（已审 p90 = 0.89，未审 p90 = 1.78）。这是少数能把
#: 「审过的」和「没审的」区分开的统计特征——LLM 生成的文本习惯在每段里
#: 挑一个词加粗，人写的技术文章不会。
#:
#: 阈值按仓库惯例取在 p90 略上方（p90 = 1.78，取 1.8）。
BOLD_PER_PARAGRAPH = 1.8

#: 加粗跨行的情况不少见（粗体里套了源码路径就会折行），跨行的粗体要计入
#: ——早先的正则 ``\*\*[^*\n]+\*\*`` 不吃换行，把一整段跨行的粗体漏掉了，
#: 于是密度被系统性低估。``[^*]+`` 允许换行；``*`` 不在字符类里，所以
#: 多个粗体不会被连成一个。
BOLD_RE = re.compile(r"\*\*[^*]+\*\*")


def rule_aif_06(doc: Doc) -> list[Signal]:
    """每段都挑一个词加粗 —— LLM 输出的典型节奏。

    这条只报密度，不报哪一句加粗不对：加粗本身是排版手段，
    「该加粗的地方没加」要人看上下文。
    """
    bold = sum(len(BOLD_RE.findall(b.text)) for b in doc.blocks if b.kind != CODE)
    paras = len(doc.paragraphs())
    if paras == 0:
        return []
    density = bold / paras
    if density < BOLD_PER_PARAGRAPH:
        return []
    return [Signal("AIF-06", "warn", 1, "",
                   f"{bold} 处加粗 / {paras} 段 = {density:.2f} 处每段"
                   f"（阈值 {BOLD_PER_PARAGRAPH}）")]


# --- 骨架复读 / 证据密度 / 赞美无据 ----------------------------------------
#
# 这三条是 2026-12-22 加的。它们盯的都不是「字面」，是**产出方式**：
#
# * ``SKELETON-01``——同一系列里一批文章用同一副骨架（同样的开头件、
#   同样的结尾件）。六篇一天写完、六篇一个模子，读者能一眼看出模板。
# * ``EVID-01``——证据密度掉下来了：技术文挂着源码锚点却没有代码块；
#   或者散文体裁长篇累牍却几乎没有一个可核实的事实。
# * ``PRAISE-01``——赞美替掉了事实。一段话在夸人（读者、机制、工具），
#   同一段里却没有数字、路径、命令、日期。
#
# 前六条 AIF 规则查的是「连接词多不多、加粗密不密」这类字面；
# 这三条查的是「文章是怎么长出来的」。两批问题不一样，得分开量。

#: 骨架件：模板化的开头零件与结尾零件。
#:
#: 「一句话主旨」「读者起点」是 2026-12-08 起铺开的新模板；
#: 「先立一个问题」是 2026-12-22 当天现发明的。章节标题里的
#: 「结尾」「动手」「取舍」也算——它们单独看都是好结构，
#: 但**一整批文章同时用**就成了模子。
SKELETON_MARKERS = (
    ("一句话主旨", re.compile(r"一句话主旨")),
    ("读者起点", re.compile(r"读者起点")),
    ("先立一个问题", re.compile(r"先立一个问题")),
    ("结尾节", re.compile(r"^#{2,3}\s*(?:\d+[.、]?\s*)?结尾")),
    ("动手节", re.compile(r"^#{2,3}\s*\d+[.、]?\s*动手")),
    ("取舍节", re.compile(r"^#{2,3}\s*\d+[.、]?\s*取舍")),
)

#: 同一系列里用同一个骨架件的篇数下限。
SKELETON_MIN_ARTICLES = 3

#: 同一系列里用同一个骨架件的篇数占比下限。
#:
#: 取 40% 是实测标定的：L22 系列六篇同用「一句话主旨」「读者起点」
#: （100%）被报出来；L14 的 5/55、L15 的 4/25、L20 的 3/10 都不报——
#: 少数几篇用同一句式是正常写作，整批用才是模子。
SKELETON_MIN_RATIO = 0.4

#: 判定「技术类」的源码锚点下限（``文件:行号`` 或 ``文件:符号`` 形式）。
EVID_ANCHOR_MIN = 10

#: 散文类分支的三个下限：正文够长、句子够多，才谈得上「密度」。
EVID_MIN_CHARS = 2000
EVID_MIN_SENTENCES = 20

#: 事实密度下限——带数字、日期、路径、命令的句子占全部句子的比例。
#:
#: 12% 是实测标定的：散文体裁的长文里，四句话里有一句能核实，
#: 才谈得上「有据」。2026-12-22 那封 ChatGPT 年度信改写前是 7%
#: （211 句里只有 6 条能核实的事实），改写后 38%。
EVID_MIN_FACT_RATIO = 0.12

#: 源码锚点：``文件:行号`` 与 ``文件:符号`` 两种形态。
#:
#: 2026-12-30 起正文里的行号引用逐步改成符号锚（代码已经贴在文章里，
#: 函数名就在眼前）。只认行号的话，迁移过的文章会被判成「没有锚点」，
#: EVID-01 就成了假绿 —— 下限本身不变（10 处）。
ANCHOR_REF_RE = re.compile(
    r"(?<![\w./-])[\w./-]+\.(?:c|h|pl|pm|sql|py|rb|toml|json|mk|out|spec)"
    r":(?:\d+(?:-\d+)?|[A-Za-z_][A-Za-z0-9_]*)"
)

#: 句子里算「事实」的凭据：数字、路径、文件名。
FACT_RE = re.compile(r"\d")
FACT_PATH_RE = re.compile(
    r"`[^`]*[/\\][^`]*`|`[A-Za-z0-9_.-]+\.(?:py|c|h|pl|pm|sql|toml|json|md|sh|yml)`"
)

#: 中文数字也算事实凭据。
#:
#: 中文写日期与计数用的是汉字（"八月二十二日"、"六篇"、"三百字"），
#: 只认阿拉伯数字的话，中文文章的「事实密度」会被系统性低估——
#: 这条规则就会去骂那些只是没用阿拉伯数字的文章。
CN_NUMBER_RE = re.compile(
    r"[零一二三四五六七八九十百千万亿两]{2,}"
    r"|[二三四五六七八九十百千万亿零两][个篇次天年月日周行处版字层步秒分块条项封]"
    r"|一[年月日万亿元亿百千万次篇章字行天秒分周]"
)

#: 赞美与评语：句子在夸人（读者、机制、工具），而不是在陈述。
#:
#: 「你确实」不在列——它多半是口语里的连接（"你确实走到了这一步"），
#: 不是赞美；把它算进来，误报比信号还多。
PRAISE_WORDS = ("我觉得你", "我认为你", "你似乎", "你身上",
                "值得珍惜", "佩服", "令人惊叹", "非常出色", "了不起",
                "高明", "精彩绝伦", "令人羡慕")


def _prose_sentences(doc: Doc) -> list[str]:
    """正文里的句子（去掉代码块与标题行）。"""
    out = []
    for block in doc.blocks:
        if block.kind != PARAGRAPH:
            continue
        for piece in SENTENCE_SPLIT_RE.split(block.text):
            piece = piece.strip()
            if len(piece) > 10:
                out.append(piece)
    return out


def _has_fact(sentence: str) -> bool:
    return bool(FACT_RE.search(sentence) or FACT_PATH_RE.search(sentence)
                or CN_NUMBER_RE.search(sentence))


def _series_dir(doc: Doc) -> Path:
    """这篇文章所属的系列目录。

    ``<系列>/<slug>/index.md`` 的系列是祖父目录；``<系列>/NN-xxx.md``
    的系列是父目录。
    """
    path = doc.path
    if path.name == "index.md" and path.parent.name != "_index":
        return path.parent.parent.resolve()
    return path.parent.resolve()


def _series_articles(doc: Doc) -> list[Path]:
    """同系列里的文章（目录页不算）。"""
    directory = _series_dir(doc)
    if not directory.is_dir():
        return []
    # 只在母稿树内比。跑到临时目录上的文章没有「同系列」可言，
    # 顺着临时目录往上找会一路找到文件系统根。
    try:
        directory.resolve().relative_to(doc.docs_root.resolve())
    except ValueError:
        return []
    out = []
    for path in sorted(directory.rglob("*.md")):
        if path.name in ("_index.md", "README.md"):
            continue
        out.append(path)
    return out


#: 同系列正文的缓存。规则按篇跑，全树一遍会把同一批文件读很多次。
_SERIES_TEXT_CACHE: dict[str, dict[str, str]] = {}


def _series_texts(doc: Doc, articles: list[Path]) -> dict[str, str]:
    key = str(_series_dir(doc).resolve())
    cached = _SERIES_TEXT_CACHE.get(key)
    if cached is None:
        cached = {}
        for path in articles:
            try:
                cached[str(path)] = path.read_text(encoding="utf-8",
                                                   errors="replace")
            except OSError:
                continue
        _SERIES_TEXT_CACHE[key] = cached
    return cached


def rule_ske_01(doc: Doc) -> list[Signal]:
    """同系列里一批文章用同一副骨架 —— 模子比内容先被读者看见。

    这条只在**同系列**内比较：跨系列用同一个句式是正常写作，
    同系列（尤其同一天写完的一批）同时用就是模子。
    """
    articles = _series_articles(doc)
    if len(articles) < SKELETON_MIN_ARTICLES:
        return []
    try:
        texts = _series_texts(doc, articles)
    except OSError:
        return []
    self_key = str(doc.path.resolve())
    hits = []
    for name, pattern in SKELETON_MARKERS:
        sharers = [key for key, text in texts.items() if pattern.search(text)]
        if len(sharers) < SKELETON_MIN_ARTICLES:
            continue
        ratio = len(sharers) / len(articles)
        if ratio < SKELETON_MIN_RATIO:
            continue
        if self_key not in sharers:
            continue
        hits.append((name, len(sharers), ratio, sharers))
    if not hits:
        return []
    detail = "；".join(
        "「%s」同系列 %d/%d 篇在用（%d%%）" % (name, n, len(articles),
                                                round(ratio * 100))
        for name, n, ratio, _ in hits)
    return [Signal("SKELETON-01", "warn", 1, "",
                   f"骨架复读：{detail}——同一副模子批量产出的痕迹")]


def rule_evd_01(doc: Doc) -> list[Signal]:
    """证据密度掉下来了 —— 篇幅在涨，能核对的东西在退。

    两条分支：

    * 技术类（挂着源码锚点）：一个代码块都没有。锚点在讲「哪一行」，
      代码块才是读者能当场跑的东西。
    * 散文类（长文）：句子里几乎没有可核实的事实。日期、数字、路径、
      命令都没有的段落再多，也只是话多。

    散文分支只看**没有代码块**的文章：有代码块的技术文，证据在代码里，
    不该拿正文的句子去量它——那种文章正文里的句子天然偏少事实
    （"下面这段我们看输出"，能有什么事实）。
    """
    anchors = len(ANCHOR_REF_RE.findall(doc.text))
    code_blocks = sum(1 for b in doc.blocks if b.kind == CODE)
    if anchors >= EVID_ANCHOR_MIN and code_blocks == 0:
        return [Signal("EVID-01", "warn", 1, "",
                       f"有 {anchors} 处源码锚点却没有一个代码块"
                       f"（技术类下限 {EVID_ANCHOR_MIN} 处锚点）")]
    if code_blocks:
        return []
    sentences = _prose_sentences(doc)
    if len(doc.text) < EVID_MIN_CHARS or len(sentences) < EVID_MIN_SENTENCES:
        return []
    facts = sum(1 for sentence in sentences if _has_fact(sentence))
    ratio = facts / len(sentences)
    if ratio >= EVID_MIN_FACT_RATIO:
        return []
    return [Signal("EVID-01", "warn", 1, "",
                   f"{len(sentences)} 句里只有 {facts} 句带可核实的事实"
                   f"（{ratio:.0%}，阈值 {EVID_MIN_FACT_RATIO:.0%}）")]


def rule_pra_01(doc: Doc) -> list[Signal]:
    """赞美替掉了事实 —— 一段话在夸人，同段却没有任何凭据。

    只报**段落**级：段落是读者一次读完的单位。一段里全是评价、
    零个数字、零个路径、零个命令，这段话读者拿不走任何东西。
    """
    hits = []
    for index, block in _paragraphs_with_index(doc):
        text = block.text.strip()
        if len(text) < 15:
            continue
        if not any(word in text for word in PRAISE_WORDS):
            continue
        if _has_fact(text):
            continue
        hits.append((block.line, text))
    if not hits:
        return []
    line = hits[0][0]
    detail = f"{len(hits)} 段在夸却没给凭据: " + \
             "、".join(f"L{ln}" for ln, _ in hits[:8])
    return [Signal("PRAISE-01", "warn", line, doc.excerpt(line), detail)]


RULES.extend([rule_ske_01, rule_evd_01, rule_pra_01])


# --- 技术深度五要素 ---------------------------------------------------------
#
# 对应 review/README.md 的「技术深度检查」一节。要素命中数是可数的事实，
# 是否达标仍然要读全文判断——DEP-00 只是提示，不是判决。

VERSION_RE = re.compile(
    r"(?i)\b(?:postgresql|pg|opengauss|linux|kernel|ubuntu|centos)\s+v?\d+(?:\.\d+)*"
    r"|\bv?\d+\.\d+(?:\.\d+)*\b"
)
BOUNDARY_WORDS = ("环境", "前提", "规模", "边界", "前置条件", "版本")

SOURCE_PATH_RE = re.compile(r"(?:src|backend|include)/[A-Za-z0-9_./-]+\.[ch]\b")
IDENTIFIER_CALL_RE = re.compile(r"\b[a-z][a-z0-9]*_[a-z0-9_]+\s*\(")
MECHANISM_WORDS = ("调用链", "状态机", "执行器", "流程", "实现", "源码")

EVIDENCE_RE = re.compile(
    r"(?i)\b(?:select|insert|update|delete|create|explain|vacuum|psql|docker|gdb|strace|perf|tcpdump)\b"
)
EVIDENCE_SHELL_RE = re.compile(r"(?m)^\s*(\$ |#\s|docker |psql |gdb |strace |perf |tcpdump )")
EVIDENCE_LOG_RE = re.compile(r"(?m)^\s*(LOG|ERROR|WARNING|PANIC|FATAL)[:\s]")

TRADEOFF_WORDS = ("相比", "相比之下", "替代", "取舍", "权衡", "代价", "适用场景",
                  "优点", "缺点", "利弊", "优劣", "对比", "选型", "不建议", "更推荐")
PITFALL_WORDS = ("坑", "注意", "误区", "验证", "校验", "复现", "监控", "陷阱", "别用",
                 "不要用", "风险", "切勿", "务必", "检查", "观察")


def _count_regex(doc: Doc, pattern: re.Pattern) -> int:
    return len(pattern.findall(doc.text))


def _count_words(doc: Doc, words: tuple[str, ...]) -> int:
    return sum(doc.text.count(word) for word in words)


def rule_dep_01(doc: Doc) -> list[Signal]:
    """问题边界：版本、系统规模、前置条件。"""
    doc.depth["DEP-01"] = _count_regex(doc, VERSION_RE) + _count_words(doc, BOUNDARY_WORDS)
    return []


def rule_dep_02(doc: Doc) -> list[Signal]:
    """机制解释：源码定位与调用链。"""
    doc.depth["DEP-02"] = (_count_regex(doc, SOURCE_PATH_RE)
                            + _count_regex(doc, IDENTIFIER_CALL_RE)
                            + _count_words(doc, MECHANISM_WORDS))
    return []


def rule_dep_03(doc: Doc) -> list[Signal]:
    """可复现证据：能照着跑的命令、SQL 或日志。"""
    total = 0
    for block in doc.blocks:
        if block.kind != CODE:
            continue
        if EVIDENCE_RE.search(block.text) or EVIDENCE_SHELL_RE.search(block.text) \
                or EVIDENCE_LOG_RE.search(block.text):
            total += 1
    doc.depth["DEP-03"] = total
    return []


def rule_dep_04(doc: Doc) -> list[Signal]:
    """工程取舍：替代方案、代价、适用场景。"""
    doc.depth["DEP-04"] = _count_words(doc, TRADEOFF_WORDS)
    return []


def rule_dep_05(doc: Doc) -> list[Signal]:
    """踩坑与校验：怎么观察、怎么验证结果。"""
    doc.depth["DEP-05"] = _count_words(doc, PITFALL_WORDS)
    return []


def rule_dep_00(doc: Doc) -> list[Signal]:
    """要素命中少于 2 项：技术深度可能不够。"""
    elements = sum(1 for key in ("DEP-01", "DEP-02", "DEP-03", "DEP-04", "DEP-05")
                   if doc.depth.get(key, 0) > 0)
    doc.depth["DEP-00"] = 0 if elements >= 2 else 1
    if elements >= 2:
        return []
    return [Signal("DEP-00", "warn", 1, "",
                   f"只命中 {elements}/5 个技术深度要素（边界/机制/证据/取舍/校验）")]


RULES.extend([rule_dep_01, rule_dep_02, rule_dep_03, rule_dep_04, rule_dep_05, rule_dep_00])


# --- 结构、产物与元信息 -----------------------------------------------------

POSITIONING_RE = re.compile(
    r"本文.{0,20}(回答|解决|讲|介绍|将|会|带|拆|说|帮你|分析|浅析|梳理)"
    r"|本文是|这篇文章|为什么|难题|先说|目标\*{0,2}\s*[：:]"
)
TAKEAWAY_WORDS = ("清单", "检查表", "决策表", "排查", "下一步", "下一篇", "延伸阅读",
                   "相关阅读", "参考资料", "同系列", "前文", "总结", "小结", "要点",
                   "结语", "结论", "修改指南", "源码入口")

# 图片不是文章链接：``![]()`` 必须排除，否则图片路径会被判成断链。
# ``!`` 在 ``[`` 之前而不是 ``]`` 之前，所以只能把 ``!`` 收进捕获组来区分。
MD_LINK_RE = re.compile(r"(!?)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")


def rule_str_01(doc: Doc) -> list[Signal]:
    """Fewer than three second-level sections."""
    count = sum(1 for b in doc.blocks if b.kind == HEADING and b.level == 2)
    if count >= 3:
        return []
    return [Signal("STR-01", "info", 1, "", f"二级章节只有 {count} 个（< 3）")]


def rule_str_02(doc: Doc) -> list[Signal]:
    """The opening does not say what problem the article solves.

    Quoted blocks and headings count: several articles put their
    positioning in a ``> 目标：…`` quote or in a 「一句话答案」 section
    rather than in a plain paragraph.
    """
    seen = 0
    for block in doc.blocks:
        if block.kind == HEADING and block.level == 1:
            continue  # the title is not positioning
        if block.kind not in (PARAGRAPH, QUOTE, HEADING):
            continue
        seen += 1
        if seen > 5:
            break
        if POSITIONING_RE.search(block.text):
            return []
        if block.text.rstrip().endswith("？"):
            return []
    return [Signal("STR-02", "info", 1, "", "开头 5 段没有说明文章解决什么问题")]


def rule_str_03(doc: Doc) -> list[Signal]:
    """The ending leaves the reader with nothing to carry away.

    The tail is inspected as the *last section* -- everything from the
    final H2 onwards -- not a fixed number of blocks: the takeaway is
    usually a heading plus a list（「参考资料」「同系列前文」「修改指南」
    「排查清单」), and a fixed window would miss it whenever the last
    section has subsections of its own.
    """
    start = 0
    for index, block in enumerate(doc.blocks):
        if block.kind == HEADING and block.level == 2:
            start = index
    for block in doc.blocks[start:]:
        if any(word in block.text for word in TAKEAWAY_WORDS):
            return []
    return [Signal("STR-03", "info", 1, "", "结尾没有可带走的产物（清单/参考资料/下一篇）")]


def _link_target_exists(target: str, post_dir: Path) -> bool:
    """Whether a relative article link points at something that exists.

    The resolution rule mirrors ``tools/sync-hexo.py:rewrite_links``:
    resolve the link as written against the post's own directory, and if
    that misses, fall back to the sibling directory one level up -- the
    publisher does the same, so ``./b/index.html`` inside
    ``docs/database/a/index.md`` means ``docs/database/b/``.

    The target is unquoted first: the repo writes link targets in two
    styles -- ``%E5%91%BD%E5%90%8D`` for a fully percent-encoded path and
    ``%20`` for a space in a file name -- and both name the file on disk
    only after decoding.  ``tools/check-internal-links.py`` decodes for the
    same reason; the two checkers have to agree on what a broken link is.

    Only existence is checked here; producing the permalink would need
    git lookups, and the review only needs to know the target is there.
    """
    target = unquote(target)
    candidate = (post_dir / target).resolve()
    if candidate.is_dir():
        return any((candidate / name).is_file()
                   for name in ("index.md", "index.html", "index.htm", "_index.md"))
    if candidate.is_file():
        return True
    if target.endswith((".html", ".htm")):
        if candidate.with_suffix(".md").is_file():
            return True
        return (candidate.parent / "index.md").is_file()
    return False


def rule_str_04(doc: Doc) -> list[Signal]:
    """Relative links that point at nothing."""
    post_dir = doc.path.parent
    hits = []
    for match in MD_LINK_RE.finditer(doc.text):
        if match.group(1) == "!":
            continue  # 图片
        raw = match.group(2)
        if raw.startswith(("http://", "https://", "//", "#", "mailto:", "data:")):
            continue
        if not raw.startswith(("./", "../")):
            continue
        target = raw.split("#", 1)[0].split("?", 1)[0]
        if not target:
            continue
        # 先按写法解析，再回退兄弟目录——两步都不中才算断链。
        if _link_target_exists(target, post_dir):
            continue
        if _link_target_exists(target.lstrip("./"), post_dir.parent):
            continue
        line = doc.text[: match.start()].count("\n") + 1
        hits.append((line, target))
    if not hits:
        return []
    line = hits[0][0]
    detail = f"{len(hits)} 个相对链接指向不存在的文章: " + \
             "、".join(f"L{ln} {target}" for ln, target in hits[:6])
    return [Signal("STR-04", "warn", line, doc.excerpt(line), detail)]


def rule_str_05(doc: Doc) -> list[Signal]:
    """Wrong capitalisation of the product name."""
    hits = [number for number, line in enumerate(doc.lines, 1) if "Postgresql" in line]
    if not hits:
        return []
    return [Signal("STR-05", "info", hits[0], doc.excerpt(hits[0]),
                   f"{len(hits)} 行把 PostgreSQL 写成了 Postgresql")]


def rule_met_01(doc: Doc) -> list[Signal]:
    """The article is missing its author table."""
    for block in doc.blocks:
        if block.kind == TABLE and "编写人" in block.text:
            return []
    return [Signal("MET-01", "info", 1, "", "缺少「编写人 / 编写内容 / 编写时间」信息表")]


def rule_met_02(doc: Doc) -> list[Signal]:
    """The article is missing its H1 title."""
    if any(b.kind == HEADING and b.level == 1 for b in doc.blocks):
        return []
    return [Signal("MET-02", "info", 1, "", "缺少 H1 标题")]


# --- 图示可读性 --------------------------------------------------------
#
# 「流程图不能太长，布局要合理，不然一眼看不完」——这一条机械上判得了：
# 一张图有多少个框、顺着一路走最多几步、从一个框分出去几条支线。
# 阈值是经验值，不是硬标准：图超限说明**该拆**，不是说图画错了。
#
# 三个指标各自对应一种「看不完」，单看框数不够：
#   框多   → 扫一眼看不到全貌（一张图摆了两面墙）
#   路径长 → 顺着一路走要一直往下，接不上前后（流程图太长）
#   分支多 → 一个点炸开十几条线，视线来回跳（架构图布局乱）
# 13 个框但结构规整的图不算超限，9 个框连成一条长链的图算。

MERMAID_MAX_NODES = 15          # 一张图里的框数上限
MERMAID_MAX_PATH = 8            # 一条流程最多几步
MERMAID_MAX_FANOUT = 6          # 一个框最多分出几条支线
MERMAID_MAX_MINDMAP_LINES = 20  # mindmap 的内容行数上限
FIGURE_REF_MAX_DISTANCE = 10    # 「下图」到图之间允许隔的行数

MERMAID_EDGE_RE = re.compile(r"(?:-\.->|-\.-|==>|--[xo]|-->|---)")
MERMAID_ID_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)")
# 图类型声明。用正则而不是 startswith：``stateDiagram-v2`` 的版本后缀
# 要认出来，``graphical`` 这种节点名又不能被当成图类型。
MERMAID_HEADER_RE = re.compile(
    r"^(?:graph|flowchart|sequencediagram|classdiagram|statediagram|"
    r"state-diagram|mindmap|timeline|erdiagram|gantt|journey|pie|quadrantchart)\b")
# 整行就是这一个词的（``end`` 收尾一个 subgraph）。
MERMAID_SKIP_EXACT = ("end",)
# 行首是这些前缀的（``style A fill:#fff`` 之类）。
MERMAID_SKIP_PREFIX = (
    "subgraph", "style ", "class ", "click ", "linkstyle",
    "classdef", "direction", "note ", "note:", "acctitle:",
    "accdescr:", "%%",
)


def _is_mermaid_header(low: str) -> bool:
    """这一行是不是图类型声明（``graph TB`` / ``stateDiagram-v2`` / ``mindmap``）。"""
    return bool(MERMAID_HEADER_RE.match(low))


def _is_mermaid_noise(low: str) -> bool:
    """这一行是不是图里的修饰语句（不是框，也不是边）。"""
    if low in MERMAID_SKIP_EXACT:
        return True
    return low.startswith(MERMAID_SKIP_PREFIX)


def _mermaid_graph(body: str) -> tuple[set[str], list[tuple[str, str]]]:
    """把 mermaid 源码解析成 (框的集合, 有向边列表)。

    框 id 的取法：mermaid 里节点可以写成 ``A``、``A[文字]``、``A(文字)``、
    ``A((文字))``，只有开头的标识符是 id，后面的是形状与文字。
    边上的说明有三种写法（``A-->|说明|B``、``A-- 说明 -->B``、``A-->B: 说明``），
    先去掉说明，剩下的才切得干净。
    """
    nodes: set[str] = set()
    edges: list[tuple[str, str]] = []
    for raw in body.split("\n"):
        line = raw.strip()
        if not line:
            continue
        low = line.lower()
        if _is_mermaid_header(low) or _is_mermaid_noise(low):
            continue
        if low.startswith(("participant ", "actor ")):
            m = MERMAID_ID_RE.match(line.split(None, 1)[1].strip())
            if m:
                nodes.add(m.group(1))
            continue
        line = re.sub(r"\|[^|]*\|", " ", line)
        line = re.sub(r"--\s+[^->|]*\s*-->", " --> ", line)
        chain: list[str] = []
        for part in MERMAID_EDGE_RE.split(line):
            part = part.strip()
            if not part:
                continue
            m = MERMAID_ID_RE.match(part)
            if not m:
                continue
            nodes.add(m.group(1))
            chain.append(m.group(1))
        edges.extend(zip(chain, chain[1:]))
    return nodes, edges


def _longest_path(nodes: set[str], edges: list[tuple[str, str]]) -> int:
    """顺着一路走最多能经过几个框。

    图里可能有环（重试、回滚），所以先把环切掉再算路径：环上转一圈
    不算变长，这正是「这条路有多长」该有的意思。

    **切环必须确定性**：早先的实现用「在途标记」在 DFS 里遇到环就当场截断，
    而 DFS 从哪个框出发取决于 ``set`` 的迭代顺序 —— 字符串的哈希每进程随机，
    于是同一张图每次跑出来的路径长度可能差 1，FIG-01 命中与否也跟着抖。
    （实测：同一棵树上连跑四次，warn 信号 509 与 510 之间来回跳。）

    现在改成标准做法：先做一次确定性 DFS，把「指向在途节点的边」（回边）
    标出来删掉，剩下的图一定是 DAG，再在 DAG 上算最长路径。
    起点与后继都按 id 排序，于是同一张图永远得到同一个数。
    """
    adjacency: dict[str, list[str]] = {}
    for src, dst in edges:
        adjacency.setdefault(src, set()).add(dst)
    adjacency = {src: sorted(dsts) for src, dsts in adjacency.items()}

    # 1) 确定性 DFS：找出回边（指向在途节点的边）
    color: dict[str, int] = {}          # 0 未访问 / 1 在途 / 2 已完成
    back_edges: set[tuple[str, str]] = set()

    def classify(start: str) -> None:
        stack = [(start, iter(adjacency.get(start, ())))]
        color[start] = 1
        while stack:
            node, it = stack[-1]
            nxt = next(it, None)
            if nxt is None:
                color[node] = 2
                stack.pop()
                continue
            state = color.get(nxt, 0)
            if state == 0:
                color[nxt] = 1
                stack.append((nxt, iter(adjacency.get(nxt, ()))))
            elif state == 1:
                back_edges.add((node, nxt))

    for node in sorted(nodes):
        if color.get(node, 0) == 0:
            classify(node)

    # 2) DAG 上的最长路径（记忆化）
    memo: dict[str, int] = {}

    def walk(node: str) -> int:
        if node in memo:
            return memo[node]
        best = 1
        for nxt in adjacency.get(node, ()):
            if (node, nxt) in back_edges:
                continue
            best = max(best, 1 + walk(nxt))
        memo[node] = best
        return best

    return max((walk(node) for node in sorted(nodes)), default=1)


def _max_fanout(edges: list[tuple[str, str]]) -> int:
    """一个框最多分出去几条支线（同一条目标只算一条）。"""
    out: dict[str, set[str]] = {}
    for src, dst in edges:
        out.setdefault(src, set()).add(dst)
    return max((len(v) for v in out.values()), default=0)


def _mermaid_size(body: str) -> tuple[int, int, int]:
    """(框数, 最长路径的框数, 最大扇出)。"""
    nodes, edges = _mermaid_graph(body)
    return len(nodes), _longest_path(nodes, edges), _max_fanout(edges)


def _mermaid_content_lines(body: str) -> int:
    """图里真正有内容的行数（去掉类型声明和空行）。"""
    count = 0
    for raw in body.split("\n"):
        line = raw.strip()
        if not line:
            continue
        low = line.lower()
        if _is_mermaid_header(low) or _is_mermaid_noise(low):
            continue
        count += 1
    return count


def rule_fig_01(doc: Doc) -> list[Signal]:
    """A flow/architecture diagram is too big to read at a glance.

    Mermaid renders a long chain into one very long strip, and a diagram
    with dozens of nodes turns into a wall. Both are fixable by splitting
    the diagram, so the signal points at the block, not at the drawing.

    一篇一条信号：一张图超限是「这张图要拆」，六张图超限也还是同一件事
    （这篇的图整体太密），拆成六条信号只会把「信号」这一列撑爆——
    那一列是用来排审校队列的。
    """
    hits: list[tuple[int, str]] = []
    for block in doc.blocks:
        if block.kind != CODE or block.lang != "mermaid":
            continue
        if block.text.strip().lower().startswith("mindmap"):
            lines = _mermaid_content_lines(block.text)
            if lines > MERMAID_MAX_MINDMAP_LINES:
                hits.append((block.line, f"L{block.line} mindmap {lines} 行"))
            continue
        nodes, path, fanout = _mermaid_size(block.text)
        reasons: list[str] = []
        if nodes > MERMAID_MAX_NODES:
            reasons.append(f"{nodes} 个框")
        if path > MERMAID_MAX_PATH:
            reasons.append(f"一条流程 {path} 步")
        if fanout > MERMAID_MAX_FANOUT:
            reasons.append(f"一个框分出 {fanout} 条支线")
        if reasons:
            hits.append((block.line, f"L{block.line} " + "、".join(reasons)))
    if not hits:
        return []
    line = hits[0][0]
    detail = (f"{len(hits)} 张图超限（框数>{MERMAID_MAX_NODES}、"
              f"单条流程>{MERMAID_MAX_PATH} 步、单个框分出>{MERMAID_MAX_FANOUT} 条支线、"
              f"mindmap>{MERMAID_MAX_MINDMAP_LINES} 行）："
              + "、".join(text for _, text in hits[:6])
              + "，建议拆成几张、每张只讲一段")
    return [Signal("FIG-01", "warn", line, doc.excerpt(line), detail)]


FIGURE_REF_RE = re.compile(r"(下|上)图")


def block_span(block: Block) -> tuple[int, int]:
    """这个块占的物理行范围（含首尾）。

    代码块的 ``line`` 是围栏所在行，正文在它后面，所以结束行要 +1；
    其它块的 ``text`` 包含自己的第一行，直接按换行数算。
    """
    if block.kind == CODE:
        return block.line, block.line + block.text.count("\n") + 1
    return block.line, block.line + block.text.count("\n")


def _figure_blocks(doc: Doc) -> list[tuple[int, int]]:
    """图块的 (起始行, 结束行)：mermaid 代码块与图片行。"""
    spans: list[tuple[int, int]] = []
    for block in doc.blocks:
        if block.kind == CODE and block.lang == "mermaid":
            spans.append(block_span(block))
    for number, line in enumerate(doc.lines, 1):
        if IMAGE_RE.search(line):
            spans.append((number, number))
    spans.sort()
    return spans


def rule_fig_02(doc: Doc) -> list[Signal]:
    """A "see the diagram below" reference is too far from the diagram.

    The reader is told to look down, then has to scroll past a screen of
    text (or a different diagram) before the picture arrives.
    """
    spans = _figure_blocks(doc)
    if not spans:
        return []
    hits: list[tuple[int, str]] = []
    for number, line in enumerate(doc.lines, 1):
        if block_kind(doc, number) not in (PARAGRAPH, LIST):
            continue
        for m in FIGURE_REF_RE.finditer(line):
            direction = m.group(1)
            if direction == "下":
                later = [s for s in spans if s[0] > number]
                if not later:
                    continue
                target = later[0]
                distance = target[0] - number
            else:
                earlier = [s for s in spans if s[1] < number]
                if not earlier:
                    continue
                target = earlier[-1]
                distance = number - target[1]
            if distance > FIGURE_REF_MAX_DISTANCE:
                hits.append((number, f"L{number}「{m.group(0)}」→图在 L{target[0]}，隔 {distance} 行"))
    if not hits:
        return []
    line = hits[0][0]
    detail = (f"{len(hits)} 处「下图/上图」离图太远"
              f"（超过 {FIGURE_REF_MAX_DISTANCE} 行）："
              + "、".join(text for _, text in hits[:6]))
    return [Signal("FIG-02", "info", line, doc.excerpt(line), detail)]


def block_kind(doc: Doc, line: int) -> str:
    """The kind of the block that **covers** ``line`` (empty string if none).

    Must be a range lookup, not a lookup by the block's first line: a
    paragraph spans several lines, and「下图」usually sits in the middle
    of one. Matching only the first line would miss most references.
    """
    for block in doc.blocks:
        start, end = block_span(block)
        if start <= line <= end:
            return block.kind
    return ""


# --- 系列衔接：把读者送到下一篇 -------------------------------------------
#
# 「下一篇」是哪一篇，不能猜。真相源有三个，分层用：
#
# 1. **合集顶层索引页的章节表**（``docs/source-tracks/<合集>/_index.md``）：
#    nginx 的「主线章节」表、redis / dpdk / pgvector / llm-dev 的「本系列
#    文章」、ceph 的「已写章节」——都是**跨系列**的一条完整主线，链接出现的
#    先后就是读者应该读的先后。
# 2. **系列目录页的章节表**（系列目录下的 ``_index.md``）：系列内逐篇列出
#    文章的场合用它。
# 3. **同目录里的序号前缀**：``01-`` / ``02-`` … 逐篇编号的目录
#    （postgresql 的 ``learning-path/``、linux-kernel 等），文件名里的序号
#    就是顺序。
#
# 三个都判不出来 → 这篇文章没有「下一篇」，不报信号。宁可漏报，不猜。
#
# **目录页不是文章**：``_index.md`` 是目录，不是读的一篇。早期版本把索引页
# 页尾的「← 回到 X 源码内核」也算进序列，于是每个合集的**系列末篇**都把
# 目录页当成了「下一篇」（实测全树 17 篇：nginx 8、redis 8、pgvector 1）。
# 现在只收真正的文章，目录页一律不算。

#: 结尾把读者送走的自然语言说法。
GUIDE_WORDS = ("下一篇", "下一章", "下一节", "接下来看", "接下来讲",
               "后面看", "后面讲", "接着看", "接着讲", "往下看",
               "就顺下来了", "顺下来了", "转下一站")

#: 结尾的观察窗口（行）。够装下「最后一段 + 收尾产物」。
TAIL_LINES = 60

#: 只匹配 markdown 链接（不含图片），只取链接目标。
#: 与上面的 ``MD_LINK_RE`` 分开：那个带两个捕获组（图片标记 + 目标），
#: 用来做「相对链接可达性」；这里要的是「目标是什么」，且不要图片。
SEQ_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)")
NUM_PREFIX_RE = re.compile(r"^(\d+)[-_]")

#: 系列目录页的链接表按文件缓存——同一系列的几十篇文章读的是同一张表。
_INDEX_CACHE: dict = {}

#: 列表项（``- `` / ``* `` / ``1. ``）的表格行与列表项。
_LIST_ITEM_RE = re.compile(r"^([-*+]|\d+\.)\s")


def _stage_index(doc: Doc) -> Path | None:
    """文章所在系列的目录页——向上找第一个带 ``_index.md`` 的目录。"""
    root = doc.docs_root.resolve()
    try:
        doc.path.resolve().relative_to(root)
    except ValueError:
        return None
    for parent in doc.path.resolve().parents:
        candidate = parent / "_index.md"
        if candidate.is_file():
            return candidate
        if parent == root:
            break
    return None


def _track_root(doc: Doc) -> Path | None:
    """文章所在合集的根目录（``docs/source-tracks/<合集>/``）。

    合集的顶层索引页列着**跨系列**的一条完整主线——只有它能回答
    「这一系列的最后一篇，下一篇是哪篇」。
    """
    root = doc.docs_root.resolve()
    try:
        rel = doc.path.resolve().relative_to(root)
    except ValueError:
        return None
    parts = rel.parts
    if len(parts) < 2 or parts[0] != "source-tracks":
        return None
    return (root / parts[0] / parts[1]).resolve()


def _chapter_links(index_path: Path, scope: Path) -> list[Path]:
    """索引页里逐篇列出的**文章**，按链接出现的先后。

    只收「表格行」与「列表项」里的链接：索引页正文里散落的链接
    （比如「下一系列」那段里提一句别的篇目）不是章节表的一部分。
    目录页（``_index.md``）一律不算——它是目录，不是读的一篇。
    """
    cached = _INDEX_CACHE.get((index_path, scope))
    if cached is not None:
        return cached
    out: list[Path] = []
    if index_path.is_file():
        text = index_path.read_text(encoding="utf-8", errors="replace")
        for line in text.split("\n"):
            stripped = line.strip()
            if stripped.startswith(">") or stripped.startswith("<!--"):
                continue
            if not (stripped.startswith("|") or _LIST_ITEM_RE.match(stripped)):
                continue
            for m in SEQ_LINK_RE.finditer(stripped):
                target = (index_path.parent / unquote(m.group(1))).resolve()
                if (target.suffix == ".md" and target.is_file()
                        and target.name != "_index.md"
                        and scope in target.parents and target not in out):
                    out.append(target)
    _INDEX_CACHE[(index_path, scope)] = out
    return out


def _numbered_siblings(path: Path) -> list[Path]:
    """同目录里 ``NN-`` 前缀的文章，按序号排序。"""
    out: list[tuple[int, Path]] = []
    try:
        entries = list(path.parent.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.is_file() or entry.suffix != ".md":
            continue
        m = NUM_PREFIX_RE.match(entry.name)
        if m:
            out.append((int(m.group(1)), entry.resolve()))
    return [p for _, p in sorted(out)]


def natural_successor(doc: Doc) -> Path | None:
    """这篇文章的「下一篇」——判不出来就返回 None（不猜）。

    真相源分三层，从能定整条主线的往下退：

    1. **合集顶层索引页的章节表**——跨系列的一条完整主线。
    2. **系列目录页的章节表**——系列内的顺序。
    3. **同目录里的序号前缀**——``01-`` / ``02-`` 逐篇编号的目录。
    """
    target = doc.path.resolve()

    track = _track_root(doc)
    if track is not None:
        sequence = _chapter_links(track / "_index.md", track)
        if target in sequence:
            i = sequence.index(target)
            if i + 1 < len(sequence):
                return sequence[i + 1]

    index = _stage_index(doc)
    if index is not None:
        sequence = _chapter_links(index, index.parent.resolve())
        if target in sequence:
            i = sequence.index(target)
            if i + 1 < len(sequence):
                return sequence[i + 1]

    sequence = _numbered_siblings(doc.path)
    if target in sequence:
        i = sequence.index(target)
        if i + 1 < len(sequence):
            return sequence[i + 1]
    return None


def _tail_lines(doc: Doc) -> list[tuple[int, str]]:
    """结尾窗口，带行号。"""
    start = max(0, len(doc.lines) - TAIL_LINES)
    return [(i + 1, doc.lines[i]) for i in range(start, len(doc.lines))]


def _tail_guide(doc: Doc) -> tuple[int, str] | None:
    """结尾窗口里把读者送走的说法（行号 + 原句）。"""
    for line_no, line in _tail_lines(doc):
        for word in GUIDE_WORDS:
            if word in line:
                return line_no, line.strip()
    return None


def _tail_links_to(doc: Doc, target: Path) -> bool:
    """结尾窗口里有没有链接指向 ``target``。"""
    base = doc.path.parent
    for _, line in _tail_lines(doc):
        for m in SEQ_LINK_RE.finditer(line):
            link = m.group(1).split("#")[0]
            if not link:
                continue
            if (base / unquote(link)).resolve() == target:
                return True
    return False


def rule_seq_01(doc: Doc) -> list[Signal]:
    """结尾把读者送走了，却没给链接——意图有、落地缺。

    实测（2026-12-07）：全树 535 篇里 20 篇是这个形态，全部集中在最近
    产出的 ``learning-path`` 系列（nginx 11、pgvector 3、ceph 3、redis 2、
    dpdk 1）。它们用自然语言说了「下一篇看 X」，但没给链接——读者得自己
    回去翻目录页。
    """
    successor = natural_successor(doc)
    if successor is None:
        return []
    guide = _tail_guide(doc)
    if guide is None:
        return []
    if _tail_links_to(doc, successor):
        return []
    line_no, text = guide
    return [Signal("SEQ-01", "warn", line_no, doc.excerpt(line_no),
                   f"结尾说了「{text[:40]}」，但没有链到它的下一篇"
                   f"（{successor.name}）——读者得自己回去翻目录")]


def rule_seq_02(doc: Doc) -> list[Signal]:
    """有下一篇，结尾既没说也没链——读者读完不知道该往哪走。

    这是存量债：全树 277 篇有自然后继，其中 243 篇落在这个形态。
    报成 info，不进进度表的「信号」列——它是「还没做」的清单，
    不是「这里有问题」。
    """
    successor = natural_successor(doc)
    if successor is None:
        return []
    if _tail_guide(doc) is not None:
        return []
    if _tail_links_to(doc, successor):
        return []
    return [Signal("SEQ-02", "info", 1, "",
                   f"有下一篇（{successor.name}），但结尾既没引出也没链接")]


RULES.extend([rule_str_01, rule_str_02, rule_str_03, rule_str_04,
              rule_str_05, rule_met_01, rule_met_02,
              rule_fig_01, rule_fig_02,
              rule_aif_06, rule_seq_01, rule_seq_02])


def derive_identity(path: Path, docs_root: Path = DOCS_ROOT) -> tuple[str, str]:
    """Derive ``(pillar, slug)`` from a docs/-relative path.

    ``docs/source-tracks/postgresql/L05-access-transam/postgresql-mvcc/index.md`` -> ``("database", "postgresql-mvcc")``
    ``docs/source-tracks/postgresql/L20-ecosystem/pg-dont-do-this.md``      -> ``("database", "pg-dont-do-this")``
    ``docs/db/postgresql/xxx.md``             -> ``("db", "postgresql/xxx")``

    ``docs_root`` exists so the rule can be exercised on a temporary tree
    instead of the repository's own ``docs/``.
    """
    try:
        rel = path.resolve().relative_to(docs_root.resolve())
    except ValueError:
        return "", path.stem
    parts = list(rel.parts)
    if len(parts) == 1:
        return "", parts[0].rsplit(".", 1)[0]
    pillar = parts[0]
    rest = parts[1:]
    if rest and rest[-1] in ("index.md", "README.md"):
        rest = rest[:-1]
    else:
        rest[-1] = rest[-1].rsplit(".", 1)[0]
    return pillar, "/".join(rest)


def parse_blocks(lines: list[str]) -> list[Block]:
    """Split markdown source lines into typed blocks.

    A leading YAML front matter block (``---`` ... ``---``) is metadata,
    not prose -- 51 of the 282 reviewed articles have one -- so it is
    skipped instead of being parsed as paragraphs.
    """
    blocks: list[Block] = []
    i = 0
    total = len(lines)
    if lines and lines[0].strip() == "---":
        j = 1
        while j < total and lines[j].strip() != "---":
            j += 1
        i = j + 1
    while i < total:
        raw = lines[i]
        line_no = i + 1
        if not raw.strip():
            i += 1
            continue

        fence = FENCE_RE.match(raw)
        if fence:
            marker = fence.group(1)
            body = []
            j = i + 1
            while j < total and not lines[j].strip().startswith(marker[:3]):
                body.append(lines[j])
                j += 1
            blocks.append(Block(CODE, "\n".join(body), line_no,
                                lang=fence.group(2).strip().split()[0].lower()
                                if fence.group(2).strip() else ""))
            i = j + 1
            continue

        heading = HEADING_RE.match(raw)
        if heading:
            blocks.append(Block(HEADING, heading.group(2).strip(), line_no, len(heading.group(1))))
            i += 1
            continue

        if TABLE_RE.match(raw):
            body = []
            j = i
            while j < total and TABLE_RE.match(lines[j]):
                body.append(lines[j])
                j += 1
            blocks.append(Block(TABLE, "\n".join(body), line_no))
            i = j
            continue

        if LIST_RE.match(raw):
            body = []
            j = i
            while j < total and (LIST_RE.match(lines[j]) or
                                 (lines[j].startswith(("  ", "\t")) and lines[j].strip())):
                body.append(lines[j])
                j += 1
            blocks.append(Block(LIST, "\n".join(body), line_no))
            i = j
            continue

        if QUOTE_RE.match(raw):
            body = []
            j = i
            while j < total and QUOTE_RE.match(lines[j]):
                body.append(lines[j])
                j += 1
            blocks.append(Block(QUOTE, "\n".join(body), line_no))
            i = j
            continue

        if HTML_BLOCK_RE.match(raw):
            # 到空行为止：Markdown 本身也把空行当 HTML 块的结束。
            body = []
            j = i
            while j < total and lines[j].strip():
                body.append(lines[j])
                j += 1
            blocks.append(Block(HTML, "\n".join(body), line_no))
            i = j
            continue

        body = []
        j = i
        while j < total and lines[j].strip() \
                and not FENCE_RE.match(lines[j]) \
                and not HEADING_RE.match(lines[j]) \
                and not TABLE_RE.match(lines[j]) \
                and not LIST_RE.match(lines[j]) \
                and not QUOTE_RE.match(lines[j]) \
                and not HTML_BLOCK_RE.match(lines[j]):
            body.append(lines[j])
            j += 1
        blocks.append(Block(PARAGRAPH, "\n".join(body), line_no))
        i = j
    return blocks


def collect_files(paths: list[str]) -> list[Path]:
    """Expand the CLI arguments into a sorted, de-duplicated list of files."""
    found: list[Path] = []
    for raw in paths:
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = REPO_ROOT / candidate
        if candidate.is_file():
            found.append(candidate.resolve())
        elif candidate.is_dir():
            root = candidate.resolve()
            for child in sorted(candidate.rglob("*.md")):
                # 隐藏目录只看**候选根之下**的那几段：仓库自己就住在
                # ``.worktrees/`` 这类隐藏路径下时，按绝对路径的每一段
                # 去判会把整棵树都当成隐藏目录——目录参数于是检出 0 篇。
                rel = child.resolve().relative_to(root)
                if any(part.startswith(".") for part in rel.parts):
                    continue
                found.append(child.resolve())
        else:
            raise FileNotFoundError(raw)
    seen: set[Path] = set()
    unique: list[Path] = []
    for path in found:
        if path in seen:
            continue
        seen.add(path)
        unique.append(path)
    return unique


def load_doc(path: Path, docs_root: Path = DOCS_ROOT) -> Doc:
    raw = path.read_text(encoding="utf-8", errors="replace")
    lines = raw.split("\n")
    blocks = parse_blocks(lines)
    pillar, slug = derive_identity(path, docs_root)
    title = ""
    for block in blocks:
        if block.kind == HEADING:
            title = block.text
            break
    return Doc(path=path, pillar=pillar, slug=slug, title=title,
               text=raw, lines=lines, blocks=blocks, docs_root=docs_root)


def check_doc(doc: Doc) -> Doc:
    doc.signals = []
    doc.depth = {}
    for rule in RULES:
        for signal in rule(doc):
            doc.signals.append(signal)
    return doc


def to_report(doc: Doc) -> dict:
    depth_ok = sum(1 for key, value in doc.depth.items() if key != "DEP-00" and value > 0) >= 2
    return {
        "source": doc.rel_path,
        "pillar": doc.pillar,
        "slug": doc.slug,
        "title": doc.title,
        "stats": {
            "chars": len(doc.text),
            "paragraphs": len(doc.paragraphs()),
            "h2": sum(1 for b in doc.blocks if b.kind == HEADING and b.level == 2),
            "code_blocks": sum(1 for b in doc.blocks if b.kind == CODE),
            "tables": sum(1 for b in doc.blocks if b.kind == TABLE),
            "images": len(IMAGE_RE.findall(doc.text)),
            # mermaid 的图也是图。只数 markdown 图片语法的话，一篇有 22 张
            # 流程图的文章会报「图 0」。
            "mermaid": sum(1 for b in doc.blocks
                           if b.kind == CODE and b.lang == "mermaid"),
            "links": sum(1 for m in LINK_RE.finditer(doc.text) if m.group(1) != "!"),
        },
        "depth": doc.depth,
        "depth_ok": depth_ok,
        "signals": [s.to_dict() for s in doc.signals],
    }


def render_text(docs: list[Doc]) -> str:
    out: list[str] = []
    for doc in docs:
        report = to_report(doc)
        stats = report["stats"]
        out.append(f"{report['source']}  [{report['pillar']}/{report['slug']}]")
        out.append(f"  {report['title']}")
        out.append(
            "  段落 {paragraphs} · 章节 {h2} · 代码块 {code_blocks} · "
            "图 {figures}（mermaid {mermaid} + 图片 {images}） · 链接 {links}".format(
                **stats, figures=stats["mermaid"] + stats["images"])
        )
        depth = report["depth"]
        if depth:
            out.append("  深度 " + " ".join(f"{k}={v}" for k, v in sorted(depth.items())))
        for signal in report["signals"]:
            mark = "⚠" if signal["severity"] == "warn" else "·"
            out.append(f"  {mark} {signal['rule']} L{signal['line']}  {signal['detail']}")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="审校信号检查器")
    parser.add_argument("paths", nargs="+", help="要检查的文件或目录")
    parser.add_argument("--json", action="store_true", help="输出 JSON 而不是人读摘要")
    parser.add_argument("--out", help="输出到文件（默认 stdout）")
    args = parser.parse_args(argv)

    try:
        files = collect_files(args.paths)
    except FileNotFoundError as exc:
        print(f"路径不存在: {exc}", file=sys.stderr)
        return 1

    docs = [check_doc(load_doc(path)) for path in files]
    if args.json:
        text = json.dumps({"docs": [to_report(d) for d in docs]}, ensure_ascii=False, indent=2)
    else:
        text = render_text(docs)

    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
