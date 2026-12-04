"""契约测试：文章正文里不许出现指向 `_index.md` 的链接。

**为什么要有这条**

站点**不生成 `_index.md` 的产物页** —— 那些文件只用来向下推导分类链
（`cascade.categories`），本身没有 URL。可文章正文里要是链到某个
`_index.md`，同步脚本照样会把它改写成一条看起来很像样的地址
（`.../dataplane/_index/`），点进去就是 404。

这类死链有两个特点：**在母稿里查不出来**（`_index.md` 文件确实存在，
相对路径是通的），**只在产物里现形**（URL 那一层没有这个页面）。
所以母稿侧的链接检查永远发现不了它 —— 得有一条专门盯它的断言。

**规矩**

- 文章正文（`docs/**` 下非 `_index.md` 的文件）里不许有任何链接指向
  `_index.md`；
- 要引一个「赛道」或「阶段」，引**真实存在的页面**：
  赛道学习路径页（`/learning/<track>/`）或者某篇具体文章；
- `_index.md` 之间互链（段页 → 赛道页）不算 —— 那些文件不发布，
  它们的链接不会进产物。

2026-12-04：产物侧扫出 5 条这样的死链（dpdk 的 13 章、gpu-verification、
llm-dev 的 local-dev-setup 两处、production-hardening），当场改指真实页面，
并补上这条守卫。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCS = REPO_ROOT / "docs"

#: 行内链接与引用式链接的公共部分：``](目标)`` 或 ``]: 目标``。
LINK_TARGET = re.compile(r"\]\(\s*<?(?P<target>[^)\s>]+)>?")

#: 指向 `_index.md` 的链接（相对或绝对路径都算）。
INDEX_LINK = re.compile(r"(?:^|/)_index\.md$")


def _article_files() -> list[Path]:
    """docs/ 下所有会被发布成文章页的 markdown（不含 `_index.md`）。"""
    return sorted(
        p for p in DOCS.rglob("*.md") if p.name != "_index.md"
    )


def _index_links(doc: Path) -> list[tuple[int, str]]:
    """这篇文章里指向 `_index.md` 的链接：[(行号, 目标)]。"""
    hits: list[tuple[int, str]] = []
    for lineno, line in enumerate(
        doc.read_text(encoding="utf-8").splitlines(), start=1
    ):
        for match in LINK_TARGET.finditer(line):
            target = match.group("target")
            if INDEX_LINK.search(target):
                hits.append((lineno, target))
    return hits


def test_docs_have_articles_to_check() -> None:
    """守卫本身得有东西可查 —— 路径错了就会「零死链」地空过。"""
    articles = _article_files()
    assert len(articles) > 500, f"docs/ 下只找到 {len(articles)} 篇文章，路径可能不对"
    assert any("source-tracks" in p.parts for p in articles)


def test_no_article_links_to_an_index_page() -> None:
    """文章正文里不许链到 `_index.md`（那类页面不发布，链过去就是 404）。"""
    problems: list[str] = []
    for doc in _article_files():
        for lineno, target in _index_links(doc):
            rel = doc.relative_to(REPO_ROOT)
            problems.append(f"{rel}:{lineno} -> {target}")

    assert not problems, (
        "文章正文里有 {} 条指向 `_index.md` 的链接 —— 站点不生成这类页面，"
        "点过去是 404。改成指向 `/learning/<track>/` 或某篇具体文章：\n  {}".format(
            len(problems), "\n  ".join(problems)
        )
    )
