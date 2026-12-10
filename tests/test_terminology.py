"""术语守卫：退役的框架词「心智模型」不许再回到语料里。

**背景**
------
「心智模型」曾经是全站文章收尾的固定框架词——`## 十五、心智模型总结`、
「读完 X，可以归纳为 6 个心智模型」这样的说法在 PostgreSQL 系列里
出现了 **29 处**。它的问题不是错，而是**虚**：读者知道作者有一套
「模型」，但不知道那套模型说的是系统的哪条机制，于是每篇文章的收尾
都停在同一个抽象高度上，整个系列读下来像散落的零件，而不是一条线。

2026-11-23 决定：这个框架词退役，按语义分流换成两个更具体的词——

- **核心机制**：讲**系统内部怎么工作**（章节标题、机制枚举、「本质上是
  N 个核心机制的实现」）；
- **方法论**：讲**怎么读 / 怎么建立认知 / 工具怎么工作**
  （阅读指南里的「建立顶层方法论」、「Jules 的方法论」）。

**这个替换不是纯文本活，它牵连三处**，少改一处就会漂移：

1. **语料**（`docs/`）：文章标题、章节标题、正文引导句。
2. **人格规范正本**（`aiv/人格规范.md`）：它把「心智模型总结 + 可复现 SQL
   附录」写成了**固定栏目**，AI 管线照着它写新文章。规范不改，新文章
   就还会冒出旧词——而且站点与规范各说各话。
3. **人格检测器**（`aiv/pipeline/pyv/persona.py` 的 `METHOD_WORDS`）：
   `_rule_method` 靠这张词表判断「这篇有没有方法论表达」。旧词从词表里
   移除、新词补进去，检测器才对得上新语料；只改语料不改词表，一篇
   合规文章会被误报成「全篇没有方法论表达」。

**契约**
--------
1. `docs/` 下的文章不许再出现「心智模型」。
2. 人格规范正本不许再出现「心智模型」。
3. 人格检测器的 `METHOD_WORDS` 不许再出现「心智模型」，而且**两个替代词
   都必须在里面**——只留一个，另一类文章会被误报。
4. 两个替代词都必须在语料里真实出现（不然词表和语料又对不上）。
5. 规范承诺的收尾栏目名，语料里必须真有文章用它当标题——
   规范写「核心机制总结」，语料里就得有「核心机制总结」这个章节。
6. 守卫本身要会报警：把退役词塞进一段文本，检测函数必须报出来
   （否则它可能只是一段永远绿的代码）。
7. **豁免要被守住**：唯一豁免的是「记录这次退役的那篇文章」，
   豁免是逐文件列举的（不是目录级放宽），而且这份文件必须真的
   引用了退役词 —— 否则豁免该删掉，不该留着。

**第二份契约：禁词「管线」**
------------------------

2026-12-10 决定：「管线」全域禁用。它不是退役框架词——没有替代词表、
没有收尾栏目那套语义分流，就是一颗**禁词**：pipeline 的硬译，纯 AI 味，
人写的中文按语境说「流程」「路径」「链路」，硬件语境说「执行单元」
（《人格规范》§5.4，检测器编号 `persona.no-ai-flavor`）。

1. `docs/` 语料不许出现它，**没有语料级豁免**——退役词豁免的那篇记录文章
   自己也把两处「AI 管线」改写了。
2. 唯一能出现它的地方是「禁令自己」：规范正本与发布副本里写禁令的那一行，
   逐文件豁免（``BAN_STATEMENT_FILES``），且每处出现必须与
   `persona.no-ai-flavor` 编号同物理行——散文里多出一处就红。
3. 检测器的 `AI_FLAVOR_WORDS` 必须真的装着它：规范禁了，机器得认得。
4. 禁词检测函数也要能报警（守卫自己必须会失败）。

这个测试**不需要构建产物**：语料直接从 `docs/` 读，不碰网络。
放在根级 `tests/`，随 `site-guard.yml` 进 CI。
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DOCS = REPO / "docs"
PERSONA_SPEC = REPO / "aiv" / "人格规范.md"
PERSONA_CODE = REPO / "aiv" / "pipeline" / "pyv" / "persona.py"

# 退役的框架词，以及它的两个替代说法。
RETIRED_TERM = "心智模型"
MECHANISM_TERM = "核心机制"
METHOD_TERM = "方法论"

# 人格规范承诺的收尾栏目名。
CLOSING_SECTION = "核心机制总结"

# 唯一一份豁免：**记录这次退役的那篇文章本身**。
#
# 这不是「给守卫开后门」，而是这份契约的一个例外条款：
# 一篇讲「某个框架词为什么退役、按语义分流成哪两个词」的文章，
# 如果不许写出那个词本身，就没法讲清楚退役的是什么。
#
# 豁免是**逐文件列举**的，不是目录级或前缀级的 ——
# 豁免一旦能按目录放宽，守卫就等于没有。
# 所以这里只有一条路径，而且下面有一条断言钉住它：
# 豁免里的文件必须**真的**引用了退役词（否则这份豁免就是多余的，
# 该删掉而不是留着）；同时这个列表不许变长。
RETIREMENT_RECORD = (
    "docs/source-tracks/platform-meta/L4-info-architecture/terminology-guard.md",
)


# -- 第二类:禁词 --------------------------------------------------------------
#
# 「管线」不是退役框架词(它没有替代词表、没有收尾栏目那套语义分流),
# 而是一颗**禁词**:pipeline 的硬译,纯 AI 味——人写的中文技术文章
# 按语境说「流程」「路径」「链路」,硬件语境说「执行单元」。
# 规范出处:《人格规范》§5.4,检测器编号 `persona.no-ai-flavor`。
#
# 它和「心智模型」豁免悖论同构:禁令自己必须写出这个词,
# 所以唯一能出现它的地方,是「写禁令的那一行」。
# 豁免同样逐文件列举,而且文件里的每一处出现都必须带规则编号,
# 否则就是有人绕开禁令、在散文里用了它。
BANNED_TERM = "管线"

# 禁令所在的文件:规范正本 + 与它字节一致的发布副本
# (两份字节一致由 aiv/pipeline/tests/test_publish_copy.py 钉住)。
BAN_STATEMENT_FILES = (
    "aiv/人格规范.md",
    "docs/source-tracks/blogging/L4-video-pipeline/aiv/人格规范.md",
)


def exempt_files() -> list[Path]:
    """可以引用退役词的文件（只有记录退役的那一篇）。"""
    return [REPO / rel for rel in RETIREMENT_RECORD]


def docs_files() -> list[Path]:
    """语料文件：站点真正发布的那批 Markdown。"""
    return sorted(DOCS.rglob("*.md"))


def find_term(text: str, term: str) -> list[int]:
    """文本里出现 ``term`` 的行号（从 1 开始）。"""
    return [number for number, line in enumerate(text.split("\n"), 1)
            if term in line]


def find_retired_term(text: str) -> list[int]:
    """文本里还带着退役词的行号（从 1 开始）。

    单独抽成函数，是为了让「守卫会不会报警」这条契约能被单独验证——
    否则整条守卫有可能因为写错而永远绿。
    """
    return find_term(text, RETIRED_TERM)


def tuple_constant(name: str) -> tuple:
    """从人格检测器源码里读出一个元组常量。

    用 `ast` 读而不是正则扫文本：词表是一个**元组常量**，读出来就能
    断言「在不在里面」，而不会因为注释里提到某个词就误判。
    """
    tree = ast.parse(PERSONA_CODE.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == name:
                return ast.literal_eval(node.value)
    raise AssertionError("persona.py 里找不到 {} 定义".format(name))


def method_words() -> tuple[str, ...]:
    """人格检测器的「方法论」触发词表（见 ``tuple_constant``）。"""
    return tuple_constant("METHOD_WORDS")


# -- 单元层：一段文本、一张词表 ------------------------------------------------


def test_retired_term_is_found_in_a_text():
    """检测函数本身要能认出退役词（否则下面那些断言全是空的）。"""
    assert find_retired_term("这里没有那个词") == []
    assert find_retired_term("第一行正常\n第二行提到{}了".format(RETIRED_TERM)) == [2]


def test_method_words_are_read_from_the_source():
    """词表确实是从源码读出来的常量，而不是测试里自己写死的一份。"""
    words = method_words()
    assert MECHANISM_TERM in words
    assert METHOD_TERM in words


# -- 集成层：语料、规范、检测器三者要对得上 ------------------------------------


def test_docs_have_no_retired_term():
    """站点语料里不许再出现退役词。

    唯一的例外是**记录这次退役的那一篇文章**（见 ``RETIREMENT_RECORD``）——
    它必须能写出那个词，否则讲不清退役的是什么。
    """
    exempt = {p.resolve() for p in exempt_files()}
    offenders = []
    for path in docs_files():
        if path.resolve() in exempt:
            continue
        for number in find_retired_term(path.read_text(encoding="utf-8")):
            offenders.append("{}:{}".format(path.relative_to(REPO), number))
    assert not offenders, "退役词「{}」还在这些位置：\n  {}".format(
        RETIRED_TERM, "\n  ".join(offenders))


def test_the_exemption_is_justified_and_stays_small():
    """豁免本身要被守住：它必须真的用得上，而且不许变长。

    两条：

    * 豁免里的文件必须**真的**引用了退役词 —— 否则这份豁免是多余的，
      该删掉，而不是留着（留着就等于给后人开了一扇可以越走越宽的门）；
    * 豁免清单不许超过一条 —— 「记录退役的那一篇」只该有一篇。
    """
    assert len(RETIREMENT_RECORD) == 1, (
        "退役词豁免只该有一条（记录退役的那篇文章），现在有 {} 条".format(
            len(RETIREMENT_RECORD)))
    for path in exempt_files():
        assert path.exists(), "豁免的文件不存在：{}".format(path)
        found = find_retired_term(path.read_text(encoding="utf-8"))
        assert found, (
            "豁免的这份文件里没有退役词了 —— 豁免应该删掉，"
            "而不是继续留着（{}）".format(path.relative_to(REPO)))


def test_persona_spec_has_no_retired_term():
    """人格规范正本不许再出现退役词——否则 AI 会照着它写回旧词。"""
    spec = PERSONA_SPEC.read_text(encoding="utf-8")
    assert find_retired_term(spec) == [], (
        "人格规范正本还有退役词，行号：{}".format(find_retired_term(spec)))


def test_method_words_have_no_retired_term():
    """检测器的触发词表里不许再留着退役词。"""
    assert RETIRED_TERM not in method_words()


def test_both_replacement_terms_are_used_in_the_corpus():
    """两个替代词都必须在语料里真实出现过。

    独立复算：直接扫 `docs/`，不依赖任何生产代码的推导逻辑。
    """
    blob = "\n".join(path.read_text(encoding="utf-8") for path in docs_files())
    assert MECHANISM_TERM in blob, "「{}」在语料里没出现过".format(MECHANISM_TERM)
    assert METHOD_TERM in blob, "「{}」在语料里没出现过".format(METHOD_TERM)


def test_persona_spec_and_corpus_agree_on_the_closing_section():
    """规范承诺的收尾栏目名，语料里必须真有文章用它当标题。

    这一条防的是「规范改了、语料没跟上」：规范说收尾叫「核心机制总结」，
    语料里却没有一篇文章这么叫，那规范就是在描述一个不存在的东西。
    """
    spec = PERSONA_SPEC.read_text(encoding="utf-8")
    assert CLOSING_SECTION in spec, (
        "人格规范里没有收尾栏目「{}」".format(CLOSING_SECTION))

    headings = []
    for path in docs_files():
        for line in path.read_text(encoding="utf-8").split("\n"):
            if line.startswith("#"):
                headings.append(line)
    assert any(CLOSING_SECTION in heading for heading in headings), (
        "语料里没有任何文章用「{}」当章节标题，规范与语料对不上".format(
            CLOSING_SECTION))


# -- 禁词契约：「管线」全域禁用 ------------------------------------------------


def test_banned_term_is_found_in_a_text():
    """禁词检测函数要能报警——否则下面那些断言全是空的。"""
    assert find_term("这里没有那个词", BANNED_TERM) == []
    assert find_term("第一行正常\n第二行说{}了".format(BANNED_TERM),
                     BANNED_TERM) == [2]


def test_docs_have_no_banned_term():
    """语料里不许出现禁词——它不是被叙述的对象，是机器腔的残留。

    唯一例外是「禁令自己」：人格规范正本与发布副本里写禁令的那一行
    （见 ``BAN_STATEMENT_FILES``，逐文件豁免）。
    """
    exempt = {(REPO / rel).resolve() for rel in BAN_STATEMENT_FILES}
    offenders = []
    for path in docs_files():
        if path.resolve() in exempt:
            continue
        for number in find_term(path.read_text(encoding="utf-8"), BANNED_TERM):
            offenders.append("{}:{}".format(path.relative_to(REPO), number))
    assert not offenders, "禁词「{}」还在这些位置：\n  {}".format(
        BANNED_TERM, "\n  ".join(offenders))


def test_the_ban_statement_is_the_only_place_its_word_may_appear():
    """豁免要被守住：两份规范里，「管线」只许出现在写禁令的那一行。

    每一处出现都必须与 ``persona.no-ai-flavor`` 编号同物理行——
    禁令行之外哪怕多出一处，都是有人绕开禁令、在散文里用了它。
    """
    assert len(BAN_STATEMENT_FILES) == 2, (
        "禁词豁免只该有两份（规范正本 + 字节一致的发布副本），"
        "现在有 {} 条".format(len(BAN_STATEMENT_FILES)))
    for rel in BAN_STATEMENT_FILES:
        path = REPO / rel
        assert path.is_file(), "禁令所在的文件不存在：{}".format(rel)
        text = path.read_text(encoding="utf-8")
        lines = find_term(text, BANNED_TERM)
        assert lines, (
            "{} 里已经没有禁词了——禁令被删了？豁免该跟着删，而不是留着".format(rel))
        for number in lines:
            line = text.split("\n")[number - 1]
            assert "no-ai-flavor" in line, (
                "{}:{} 的「{}」不在禁令行上（行里没有 persona.no-ai-flavor 编号）"
                .format(rel, number, BANNED_TERM))


def test_detector_carries_the_banned_word():
    """检测器的 AI 味词表必须真的装着禁词——规范禁了，机器得认得。"""
    assert BANNED_TERM in tuple_constant("AI_FLAVOR_WORDS")
