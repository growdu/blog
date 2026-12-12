"""源码引用闸门（``tools/check-source-citations.py``）本身的单元测试。

**为什么要测工具自己**
----------------------
闸门的失败模式是**静默**的：锚注释认不出来时，它不报错、只是把那一块
代码跳过 —— 闸门照样报「全部核对通过」。2026-12-11 就这样漏掉了
postgresql 赛道两百多处 ``/* src/…:123 */`` 块注释锚。

所以这里盯的不是「文章写得对不对」，是**闸门认不认得出**：
认得出的形状、认不出的形状，各钉一条。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_gate():
    """工具文件名带连字符，import 不了 —— 按路径加载。"""
    path = REPO_ROOT / "tools" / "check-source-citations.py"
    spec = importlib.util.spec_from_file_location("check_source_citations", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gate = _load_gate()


# --------------------------------------------------------------------- 形状
def test_block_comment_anchor_is_recognized():
    """``/* src/foo.c:12 */`` 这种锚注释**必须**被认出来。

    此前只认 ``//`` / ``#``，postgresql 赛道两百多处块注释锚因此
    一块都没被核过 —— 而闸门报的是「全部核对通过」。
    """
    _inline, anchor, elided, _symbol, _like = gate.build_patterns()
    assert anchor.match("/* src/foo.c:12 */")
    assert anchor.match("/* src/foo.c:12-20 */")
    assert anchor.match("// src/foo.c:12")
    assert anchor.match("# src/foo.c:12-20")
    # 节选那种形状不该被当成普通锚（它是另一条分支）
    assert not anchor.match("/* src/foo.c:12（节选） */")
    assert elided.match("/* src/foo.c:12（节选） */")


def test_elided_marker_has_three_spellings():
    """「节选」有三种写法，三种都得认。

    只认全角括号那一种时，半角括号的两处既没被当成节选、
    也没被当成普通锚 —— 整块没被核过。
    """
    _inline, _anchor, elided, _symbol, _like = gate.build_patterns()
    assert elided.match("// src/foo.c:12（节选，省略了中间几行）")
    assert elided.match("// src/foo.c:12(节选,省略了中间几行)")
    assert elided.match("/* src/foo.c:12 - 节选 */")


def test_plain_anchor_is_not_an_elided_one():
    """普通锚不该被标成节选 —— 否则逐字核对就被跳过了。"""
    _inline, anchor, elided, _symbol, _like = gate.build_patterns()
    assert anchor.match("// src/foo.c:12")
    assert not elided.match("// src/foo.c:12")


def test_loose_match_strips_line_comments():
    """文章给源码行加的 ``// 中文讲解`` 不能挡住定位。

    opengauss-csn 那篇的讲义注释全是行尾 ``//`` 形式，只放宽 ``/* */``
    时这些行在源码里永远找不到 —— 修锚和节选射程核对都无从谈起。
    """
    assert gate._loose_match("setCommitCsn(getLocalNextCSN());  // 本地分配",
                             "    setCommitCsn(getLocalNextCSN());")
    assert gate._loose_match("int a;  // english too",
                             "int a; // source's own comment")
    # 字符串里的 ``//`` 不是注释 —— 不能把 URL 剪短了去凑合
    assert not gate._loose_match('x = "http://a"; // 注释', 'x = "a";')
    assert gate._loose_match('x = "http://a"; // 注释', 'x = "http://a";')
    assert gate._loose_match('x = "http://a"; // 注释',
                             'x = "http://a";  /* source note */')


def test_list_anchor_is_elided_without_a_marker(tmp_path):
    """``path:12, 48`` 一串行号本身就是「摘录」—— 只核射程，不逐字比。

    ANCHOR_LINES 的 docstring 一直这么承诺，但此前只有「节选」分支
    兑现了它：带一串行号的普通锚照样去逐字比，必然比不上。
    """
    tree = _make_tree(tmp_path, "src/foo.c", "int a;\nint b;\nint c;\nint d;\n")
    doc = (
        "```c\n"
        "// src/foo.c:1, 3\n"
        "int a;   /* 作者改写过 */\n"
        "int c;\n"
        "```\n"
    )
    checker = _check(tmp_path, doc)
    assert not checker.problems

    # 越界的行号照样要报
    doc_bad = doc.replace("1, 3", "1, 99")
    checker = _check(tmp_path, doc_bad)
    assert checker.problems
    assert "越界" in checker.problems[0][2]


def test_audit_reports_bare_filename_anchors(tmp_path):
    """**认不出来**的裸文件名锚也要被端出来（带「补全前缀」的提示）。

    行号完好的裸文件名锚如今直接按 basename 解析、真刀真枪地核（见
    :func:`test_unique_bare_filename_anchor_is_resolved_and_checked`）；
    体检模式兜的是那些连解析都过不去的形状（比如连行号都没写）。
    """
    tree = _make_tree(tmp_path, "src/foo.c", "int a;\n")
    doc = (
        "```c\n"
        "/* foo.c: */\n"
        "int a;\n"
        "```\n"
    )
    checker = _check(tmp_path, doc)
    assert checker.audit_findings, "认不出来的裸文件名锚没被端出来"
    assert "裸文件名" in checker.audit_findings[0][2]


def test_unique_bare_filename_anchor_is_resolved_and_checked(tmp_path):
    """树里唯一的裸文件名锚要**真的被核**——内容抄错了要报。

    光认出来不够：libpq / pgbench / snapbuild 那几篇的锚全是裸文件名，
    认出来却不核对，等于没认。
    """
    _make_tree(tmp_path, "src/backend/foo/heapam.c",
               "int a;\nint b;\nint c;\n")
    doc = (
        "```c\n"
        "/* heapam.c:1-3 */\n"
        "int a;\n"
        "int zz;\n"
        "int c;\n"
        "```\n"
    )
    checker = _check(tmp_path, doc)
    assert checker.problems, "裸文件名锚的块抄错了却没报"
    assert "不一致" in checker.problems[0][2]

    # 抄对了就不报
    doc_ok = doc.replace("int zz;", "int b;")
    checker = _check(tmp_path, doc_ok)
    assert not checker.problems


def test_bare_filename_symbol_anchor_checks_the_symbol(tmp_path):
    """裸文件名的**符号锚**（``lock.c:LockAcquire``）核「文件里有没有它」。"""
    _make_tree(tmp_path, "src/backend/storage/lmgr/lock.c",
               "void LockAcquire(void);\n")
    doc = (
        "```c\n"
        "// lock.c:LockAcquire\n"
        "void LockAcquire(void);\n"
        "```\n"
    )
    checker = _check(tmp_path, doc)
    assert not checker.problems

    doc_bad = doc.replace("lock.c:LockAcquire", "lock.c:LockAcquires")
    checker = _check(tmp_path, doc_bad)
    assert checker.problems
    assert "没有这个符号" in checker.problems[0][2]


def test_ambiguous_bare_filename_is_reported_not_guessed(tmp_path):
    """树里多处同名的裸文件名**不许猜** —— 要报出来让人补前缀。

    猜错一个文件，行号核的就是另一段代码 —— 比不核更糟。
    """
    _make_tree(tmp_path, "src/a/lock.c", "int a;\n")
    _make_tree(tmp_path, "src/b/lock.c", "int b;\n")
    doc = (
        "```c\n"
        "/* lock.c:1 */\n"
        "int b;\n"
        "```\n"
    )
    checker = _check(tmp_path, doc)
    assert checker.problems, "同名多处的裸文件名没被报出来"
    msg = checker.problems[0][2]
    assert "不唯一" in msg, msg
    assert "src/a/lock.c" in msg and "src/b/lock.c" in msg


# ------------------------------------------------------------------ 端到端
def _make_tree(tmp_path: Path, rel: str, body: str) -> Path:
    """造一棵**假源码树**：``tmp_path/tree/`` 下按 ``rel`` 落文件。"""
    tree = tmp_path / "tree"
    target = tree / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    return tree


def _check(tmp_path: Path, doc_body: str):
    tree = tmp_path / "tree"
    tree.mkdir(exist_ok=True)
    docs = tmp_path / "docs"
    docs.mkdir(exist_ok=True)
    doc = docs / "a.md"
    doc.write_text(doc_body, encoding="utf-8")
    checker = gate.Checker([tree], docs)
    checker.check_doc(doc)
    return checker


def test_block_comment_anchored_block_is_content_checked(tmp_path):
    """块注释锚的代码块**要真的被逐字核对**。

    抄错了就得报出来 —— 认出来却不核对，等于没认。
    """
    tree = _make_tree(tmp_path, "src/foo.c", "int a;\nint b;\nint c;\n")
    doc = (
        "```c\n"
        "/* src/foo.c:1-3 */\n"
        "int a;\n"
        "int zz;\n"
        "int c;\n"
        "```\n"
    )
    checker = _check(tmp_path, doc)
    assert checker.problems, "抄错了却没报 —— 这块代码还是没人核"
    assert "不一致" in checker.problems[0][2]


def test_block_comment_anchored_block_passes_when_quoted_right(tmp_path):
    """抄对了就不该报 —— 别把闸门调成永远红。"""
    tree = _make_tree(tmp_path, "src/foo.c", "int a;\nint b;\nint c;\n")
    doc = (
        "```c\n"
        "/* src/foo.c:1-3 */\n"
        "int a;\n"
        "int b;\n"
        "int c;\n"
        "```\n"
    )
    checker = _check(tmp_path, doc)
    assert not checker.problems


def test_elided_block_is_only_range_checked(tmp_path):
    """标了「节选」的块只核行号在不在射程内，不逐字比。"""
    tree = _make_tree(tmp_path, "src/foo.c", "int a;\nint b;\nint c;\n")
    doc = (
        "```c\n"
        "// src/foo.c:1-3（节选，省略了中间几行）\n"
        "int a;  /* 这里作者自己加了中文 */\n"
        "```\n"
    )
    checker = _check(tmp_path, doc)
    assert not checker.problems

    # 行号越界照样要报
    doc_bad = doc.replace("1-3", "1-99")
    checker = _check(tmp_path, doc_bad)
    assert checker.problems
    assert "越界" in checker.problems[0][2]


def test_audit_reports_anchors_the_gate_cannot_parse(tmp_path):
    """像锚、但认不出来的锚要能被端出来。

    认不出来 = 不报错 = 那一块没人核。这种锚平时是隐形的，
    所以给它一个专门的体检模式。
    """
    tree = _make_tree(tmp_path, "src/foo.c", "int a;\n")
    doc = (
        "```c\n"
        "// src/foo.c:\n"
        "int a;\n"
        "```\n"
    )
    checker = _check(tmp_path, doc)
    assert checker.audit_findings, "认不出来的锚没被端出来"
    assert "认不出来" in checker.audit_findings[0][2]


def test_symbol_anchor_checks_the_symbol_exists(tmp_path):
    """符号锚（``path:CreateTableSpace``）核「文件里有没有这个东西」。

    这种锚以前根本认不出来 —— 于是「这个函数在不在这个文件里」
    从来没人核过。
    """
    tree = _make_tree(tmp_path, "src/foo.c", "void CreateTableSpace(void);\n")
    doc = (
        "```c\n"
        "// src/foo.c:CreateTableSpace\n"
        "void CreateTableSpace(void);\n"
        "```\n"
    )
    checker = _check(tmp_path, doc)
    assert not checker.problems

    doc_bad = doc.replace("CreateTableSpace", "CreateTableSpaces")
    checker = _check(tmp_path, doc_bad)
    assert checker.problems
    assert "没有这个符号" in checker.problems[0][2]


def test_audit_is_quiet_when_every_anchor_parses(tmp_path):
    """锚都认得出来时，体检模式不该报东西。"""
    tree = _make_tree(tmp_path, "src/foo.c", "int a;\n")
    doc = (
        "```c\n"
        "// src/foo.c:1\n"
        "int a;\n"
        "```\n"
    )
    checker = _check(tmp_path, doc)
    assert not checker.audit_findings


# ------------------------------------------------------------------ 消息
def test_line_count_message_says_how_many_lines_the_source_has(tmp_path):
    """「行数对不上」那条消息要说的是**行数**，不是行号。

    原来那行消息的第二个 ``{}`` 传的是 stop（行号），
    读的人只会被绕进去 —— 「源码那 338 行有 348 行非空」不是人话。
    """
    tree = _make_tree(tmp_path, "src/foo.c", "int a;\n\nint b;\nint c;\n")
    # 抄了 3 行，源码 1..3 里只有 2 行非空（中间有个空行）
    doc = (
        "```c\n"
        "// src/foo.c:1\n"
        "int a;\n"
        "int b;\n"
        "int c;\n"
        "```\n"
    )
    checker = _check(tmp_path, doc)
    assert checker.problems
    msg = checker.problems[0][2]
    assert "只有 2 行非空" in msg, msg


def test_mismatch_points_at_the_real_place(tmp_path):
    """抄错了要告诉人「真身大概在哪」—— 行号漂移是机械活。"""
    tree = _make_tree(tmp_path, "src/foo.c",
                      "// 头\nint a;\nint b;\nint c;\nint d;\n")
    doc = (
        "```c\n"
        "// src/foo.c:1\n"
        "int a;\n"
        "int b;\n"
        "int c;\n"
        "```\n"
    )
    checker = _check(tmp_path, doc)
    assert checker.problems
    msg = checker.problems[0][2]
    assert "真身大概在 src/foo.c:2-4" in msg, msg


@pytest.mark.parametrize("path", ["tools/check-source-citations.py"])
def test_tool_is_under_the_repo_tools_dir(path):
    """闸门住在 tools/ 下 —— 别的目录不许出现第二份。"""
    assert (REPO_ROOT / path).is_file()
