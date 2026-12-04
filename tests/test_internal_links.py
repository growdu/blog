"""契约测试：站内链接不许断 —— 母稿侧零断链。

**为什么要有这条**

`tools/check-internal-links.py` 是这个仓库的「链接尺子」：迁移目录、改赛道
结构、改文章链接之后，跑一遍就知道有没有死链。但它有两个前提：

1. **尺子本身得准** —— 以前它把**代码块里的 markdown**当链接扫，
   于是每次都报三条假阳性（pandoc 过滤器那篇的 `![]({image_url})`、
   postgresql 两篇里的 `DatumGetPointer(...)` 与 `[...](order_date)`）。
   真断链一旦出现，会被这三条噪音淹在里面。`blank_code()` 修掉了这个。
2. **尺子得有人天天扶** —— 母稿侧的链接是人工写的，会漂。这条断言把
   「母稿侧零断链」钉住：有人写出断链，测试就红。

**产物侧不在这里断言** —— 产物要 `hexo generate` 才有，那是 CI 的活
（`public/` 不入库，见 agent.md §4 第 3 条）。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CHECKER = REPO_ROOT / "tools" / "check-internal-links.py"


def _load_checker():
    """把 tools/check-internal-links.py 当模块加载（文件名带连字符，不能直接 import）。"""
    spec = importlib.util.spec_from_file_location("check_internal_links", CHECKER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_blank_code_keeps_line_count() -> None:
    """抹掉代码块不能改变行数 —— 报错时要指得出是哪一行。"""
    checker = _load_checker()
    body = "第一行\n```c\nint x = 1;\n```\n最后一行"
    blanked = checker.blank_code(body)
    assert blanked.count("\n") == body.count("\n")
    assert "int x = 1;" not in blanked
    assert "第一行" in blanked and "最后一行" in blanked


def test_blank_code_only_touches_code() -> None:
    """代码块里的 markdown 被抹掉，代码块外的真链接必须留着。"""
    checker = _load_checker()
    body = (
        "真链接：[阶段页](../L2/_index.md)\n"
        "\n"
        "```python\n"
        "f'![]({image_url})'\n"
        "```\n"
        "\n"
        "行内代码 `[x](y)` 里的也不算\n"
    )
    blanked = checker.blank_code(body)
    assert "../L2/_index.md" in blanked
    assert "image_url" not in blanked
    assert "[x](y)" not in blanked


def test_docs_have_no_broken_internal_links() -> None:
    """母稿侧零断链 —— 相对链接都要能落到真实文件上。"""
    checker = _load_checker()
    result = checker.check_docs()
    assert result["total"] > 1000, (
        f"母稿侧只扫到 {result['total']} 条站内链接 —— 扫描范围可能出问题了"
    )
    assert not result["broken"], (
        "母稿侧有 {} 条断链：\n  {}".format(
            len(result["broken"]),
            "\n  ".join(
                "{}:{}  ->  {}".format(b["source"], b["line"], b["target"])
                for b in result["broken"]
            ),
        )
    )


def test_public_check_flags_stale_build() -> None:
    """产物比母稿旧时要报出来 —— 否则尺子给的是上一版的结论。

    2026-12-04 吃过这个亏：docs 里的死链早就修好了，本机没跑
    `npm run sync` + `hexo generate`，public/ 里还是旧页面，
    尺子报出 5 条「断链」，全是陈年老账。
    """
    checker = _load_checker()
    result = checker.check_public()
    assert "stale" in result, "check_public() 少了 stale 标志"
    assert isinstance(result["stale"], bool)
    assert checker._newest_mtime(checker.DOCS) >= 0.0
    assert checker._newest_mtime(checker.PUBLIC) >= 0.0
