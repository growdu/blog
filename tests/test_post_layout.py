"""文章页版式：文档占 70%，两侧各留 15%。

**背景**
------

文章页的容器有上限（``post-container`` 最多 1250px），1920 的屏上两侧
各空出 300 多像素，文档本身只占不到一半宽 —— 用户的话：「当前的文章页面
两边的留白太多了」。

**改成什么样**
------------

按视口算，不再按容器算：文档固定占 70%，左边 15%、右边 15%。
目录住在右边那 15% 里，所以**目录在不在、两边出现什么，文档的宽度和
位置都不变** —— 这是这次改动唯一的要求。

**这里守的是五件事**
------------------

1. 文档列宽 70%、左边距 15%；
2. 目录列占右边那 15%；
3. 那一行必须是 **flex 容器** —— materialize 的 ``.row`` 是
   ``float: left`` 布局，光写宽度百分比，两列还是并排浮着，位置全乱；
4. 没有目录的文章（``toc: false``）同样占 70% —— 目录在不在，文档一样宽；
5. 悬浮按钮（评论/收藏、目录开关、回顶部）离开右边那 15% ——
   不然它们会压在目录条目上。

**为什么只读入库的文件**
-----------------------

断言的都是**入库的事实**：``themes/matery/`` 下的样式与模板。
``public/`` 是构建产物，被 gitignore、在干净检出上不存在。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
THEME = REPO / "themes" / "matery"
POST_CSS = THEME / "source" / "css" / "post.css"
POST_EJS = THEME / "layout" / "post.ejs"
BB_EJS = THEME / "layout" / "bb.ejs"
LAYOUT_EJS = THEME / "layout" / "layout.ejs"


def _read(path: Path) -> str:
    assert path.is_file(), "找不到 {}".format(path)
    return path.read_text(encoding="utf-8")


def _strip_css_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _media_block(css: str, query: str) -> str:
    """取一条 ``@media`` 里的全部内容（按大括号配平，不靠正则猜）。"""
    start = css.index(query)
    i = css.index("{", start)
    depth = 0
    for j in range(i, len(css)):
        if css[j] == "{":
            depth += 1
        elif css[j] == "}":
            depth -= 1
            if depth == 0:
                return css[i + 1:j]
    raise AssertionError("{} 里的 media 查询没有闭合".format(query))


def _desktop_css() -> str:
    """文章页版式只在桌面端生效 —— 取 ≥993px 那一段。"""
    css = _strip_css_comments(_read(POST_CSS))
    return _media_block(css, "@media only screen and (min-width: 993px)")


def _rule(css: str, selector: str) -> str:
    """取一条规则的声明块。"""
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css, re.S)
    assert m, "post.css 里没有 {}".format(selector)
    return m.group(1)


def _decl(css: str, selector: str, prop: str) -> str:
    m = re.search(re.escape(prop) + r"\s*:\s*([^;]+)", _rule(css, selector))
    assert m, "{} 里没有 {}".format(selector, prop)
    return m.group(1).strip()


def test_the_document_takes_seventy_percent_and_starts_at_fifteen():
    """文档占 70%，从 15% 开始 —— 也就是右边也留 15%。

    百分比是相对于**视口**算的，所以容器必须铺满（``post-container-toc``
    宽 100%）：容器有上限的话，70% 就落到了那个上限上，不是页面的 70%。
    """
    css = _desktop_css()

    assert _decl(css, "body .post-container-toc", "width") == "100%", (
        "文章容器没有铺满 —— 百分比会落在容器上，不是页面上"
    )

    main = _rule(css, "body .post-container > .row > #main-content")
    assert re.search(r"(?:flex\s*:\s*0 0 70%|width\s*:\s*70%)", main), (
        "文档列不是 70% 宽 —— 两侧留白还是不对"
    )
    assert re.search(r"margin-left\s*:\s*15%", main), (
        "文档列左边距不是 15% —— 文档没有居中"
    )
    assert re.search(r"padding-left\s*:\s*0", main), (
        "文档列还留着 materialize 的 0.75rem 内边距 —— 文档会窄 22px"
    )


def test_the_toc_takes_the_right_fifteen_percent():
    """目录占右边那 15% —— 目录在不在，文档都不动。"""
    css = _desktop_css()

    aside = _rule(css, "body .post-container > .row > #toc-aside")
    assert re.search(r"(?:flex\s*:\s*0 0 15%|width\s*:\s*15%)", aside), (
        "目录列不是 15% 宽 —— 右边那 15% 空出来了"
    )
    assert re.search(r"margin-left\s*:\s*0", aside), (
        "目录列左边有边距 —— 目录会往文档那边挤"
    )

    # 长目录要能自己滚：固定之后下半截否则永远看不到。
    assert "max-height" in _rule(css, "body .post-container #toc-content"), (
        "长目录没有高度上限 —— 固定之后下半截看不到"
    )


def test_the_row_is_a_flex_container():
    """那一行必须是 flex 容器。

    materialize 的 ``.row`` 是 ``float: left`` 布局：列是浮着的，
    写百分比宽度也只是各自浮在那儿，位置不会按 15%/70%/15% 排。
    """
    css = _desktop_css()

    row = _rule(css, "body .post-container > .row")
    assert re.search(r"display\s*:\s*flex", row), (
        "文章那一行不是 flex 容器 —— materialize 的 .row 是 float 布局，"
        "两列不会按百分比排"
    )
    assert re.search(r"margin-left\s*:\s*0", row), (
        "行的负边距没归零 —— 整行会溢出视口，百分比跟着偏"
    )


def test_the_article_without_toc_is_the_same_width():
    """没有目录的文章，文档一样占 70%。

    这是这次改动的核心要求：目录在不在，文档的宽度和位置都不变。
    没有目录时走的是另一个容器类（``post-container-single``），
    它也必须是 70%。
    """
    css = _desktop_css()

    single = _rule(css, "body .post-container-single")
    assert re.search(r"width\s*:\s*70%", single), (
        "没有目录的文章不是 70% 宽 —— 目录一关，文档就变了宽度"
    )
    assert re.search(r"max-width\s*:\s*none", single), (
        "没有目录的文章还留着 1125px 上限 —— 宽屏上又变成窄窄一条"
    )


def test_the_floating_buttons_leave_the_toc_gutter():
    """悬浮按钮离开右边那 15%。

    右边那 15% 归目录了。评论/收藏、目录开关、回顶部这三个按钮原本钉在
    右边，会正好压在目录条目上 —— 挪到左边那 15% 的空白里。
    """
    css = _desktop_css()

    for selector in ("body.post-page .post-actions",
                     "body.post-page #floating-toc-btn",
                     "body.post-page .top-scroll"):
        block = _rule(css, selector)
        assert re.search(r"right\s*:\s*auto", block), (
            "{} 还钉在右边 —— 会压在目录条目上".format(selector)
        )
        assert re.search(r"left\s*:\s*\d", block), (
            "{} 没有挪到左边".format(selector)
        )

    layout = _read(LAYOUT_EJS)
    assert "post-page" in layout, (
        "layout.ejs 没有给文章页加 post-page 类 —— 上面三条规则不会生效"
    )


def test_the_templates_use_the_new_container_classes():
    """模板要用新的容器类 —— CSS 改了、模板没改，等于没改。"""
    post = _read(POST_EJS)
    assert "post-container-toc" in post, (
        "post.ejs 没有用 post-container-toc —— 有目录的文章不会铺满"
    )
    assert "post-container-single" in post, (
        "post.ejs 没有用 post-container-single —— 没目录的文章不会占 70%"
    )

    bb = _read(BB_EJS)
    assert "post-container-single" in bb, (
        "bb.ejs 没有用 post-container-single —— 说说页会摊到整个屏幕"
    )
