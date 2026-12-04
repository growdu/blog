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
3. **尺子得知道产物是不是上一版** —— 改了 `docs/` 没重跑，产物里的断链
   是陈年老账。`classify_broken()` 按**内容**（母稿里还在用这个目标吗）
   把两堆分开，不看时间戳 —— 文件被 `touch` 过、内容没变，不算过期。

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


def test_link_key_normalizes_path() -> None:
    """产物里的绝对地址与母稿里的相对路径要能对上同一个键。"""
    checker = _load_checker()
    # 母稿：../../../dataplane/_index.md
    assert checker._link_key("../../../dataplane/_index.md") == "dataplane/_index"
    # 产物：/learning/dataplane/_index/
    assert checker._link_key("/learning/dataplane/_index/") == "dataplane/_index"
    # 目录 URL 自带 index，母稿里是 index.md —— 键要一样
    assert checker._link_key("L7-app-development/backend-integration/index.md") == (
        "L7-app-development/backend-integration"
    )
    assert checker._link_key("/2026/12/04/source-tracks/llm-dev/L7-app-development/"
                             "backend-integration/") == "L7-app-development/backend-integration"


def test_classify_splits_genuine_and_stale() -> None:
    """产物侧的断链要分成两堆：母稿里还在用的，与母稿里已无出处的。

    前者是**要修的缺陷**（母稿链到 `_index.md`，而它根本不发布，产物里
    就是 404）；后者多半是**上一版产物**留下的陈年老账 —— 母稿早就改掉了，
    只是本机没重跑 `npm run sync` + `npm run build`。
    """
    checker = _load_checker()
    known = {
        "_index": {"dataplane/_index"},
        "99_新文章": {"L1-concepts/99_新文章"},
        "不存在的页面": {"不存在的页面"},
    }
    broken = [
        # 母稿里还链着 dataplane/_index —— 真断链
        {"source": "a.html", "target": "/learning/dataplane/_index/",
         "url": "/learning/dataplane/_index/"},
        # 母稿里没有「gone」这页 —— 疑似上一版产物
        {"source": "b.html", "target": "/learning/old/gone/",
         "url": "/learning/old/gone/"},
        # 母稿里写的是 ../不存在的页面.md，产物里是 …/probe/不存在的页面/
        # —— 段数不同，段后缀匹配要认得出
        {"source": "c.html", "target": "/2026/12/04/source-tracks/probe/不存在的页面/",
         "url": "/2026/12/04/source-tracks/probe/不存在的页面/"},
    ]
    genuine, stale = checker.classify_broken(broken, known)
    assert [i["url"] for i in genuine] == [
        "/learning/dataplane/_index/",
        "/2026/12/04/source-tracks/probe/不存在的页面/",
    ]
    assert [i["url"] for i in stale] == ["/learning/old/gone/"]


def test_check_public_returns_stale_split() -> None:
    """check_public() 要把两堆分开报，还要给出 stale 标志。"""
    checker = _load_checker()
    result = checker.check_public()
    for key in ("total", "broken", "stale_links", "stale"):
        assert key in result, f"check_public() 少了 {key}"
    assert isinstance(result["stale"], bool)
    assert result["stale"] == bool(result["stale_links"])
