"""文章页版式：容器回到居中上限（撤销「文档占 70%」版式）。

**背景**
------

2026-12-03 的 a13c6eb5 把文章页改成「文档占 70%，两侧各留 15%」（按视口算，
容器铺满）。用户看过实际效果后要求**回到最开始的宽度**：文档回到容器
居中上限（``.post-container`` 最多 1250px、宽 90%，居中），不再占 70%。

2026-12-17 目录改抽屉：正文不再给目录让栅格列（旧版正文 ``col l9``
只有容器的 75%），``#main-content`` 拉满、目录变成默认收起的 fixed
抽屉 —— 有没有目录，正文都是 1250px。

2026-12-14 撤销该版式：

- ``post.css`` 的桌面媒体块（≥993px 铺满/70%/15% 那一整套）整块删除，
  materialize 原生列布局接管；
- ``post.ejs`` / ``bb.ejs`` 的容器类回到 ``isTocEnable ? 'post-container'
  : 'container'`` —— ``post-container-toc`` / ``post-container-single``
  两个类随版式一起退役；
- 悬浮控件全部回右边，但右下角**两列**（2026-12-14 用户报「收藏和目录
  收起重合」后定）：``.post-actions``（点赞/收藏/分享）贴角 right:20px、
  纵向约 150px；目录开关与回顶部挪到它左侧同一列 right:88px 上下排
  ——原先两边都贴边 15px，目录钮（bottom:76px）和回顶部（bottom:15px）
  整个落进操作条的纵向跨度里，直接盖在收藏/分享/点赞上；
- 御剑伴读（read-fairy）只跟着退役了**死选择器**：70% 版式时目录占
  右侧整栏、它让到左边，``main.post-container-toc ~ …`` 三条左侧站位
  选择器随类一起退了。但站哪边与版式无关 —— 2026-12-14 用户明确仙女
  **留在左侧**（不许随版式撤回挪回右边，见 ``test_post_fairy.py``）。
  容器居中后两侧留白都是 (视口 − min(90%视口, 1250px)) / 2，仙女只在
  视口 ≥ 1670px（1250 + 2×210）时出场，更窄的桌面屏整层退场。
- ``body.post-page`` 类**保留**：御剑伴读的气泡配色变量挂在它上面。

**这里守的是**
--------------

1. 容器类回到原来的三元式，退役的两个类不许再出现；
2. ``post.css`` 里不再有 ≥993px 的铺满/70% 媒体块；
3. ``.post-container`` 的 1250px 上限还在（「最开始的宽度」本体）；
4. 悬浮控件在右边，``body.post-page`` 类还在（御剑伴读配色依赖）；
5. 御剑伴读的退役选择器与宽度闸门；
6. 文章页只有一个回顶部箭头（f2a7426b 的契约，与版式无关，继续守）。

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
MATERY_CSS = THEME / "source" / "css" / "matery.css"
MY_CSS = THEME / "source" / "css" / "my.css"
TECH_CSS = THEME / "source" / "css" / "tech.css"
POST_ACTIONS_EJS = THEME / "layout" / "_partial" / "post-actions.ejs"
POST_TOC_EJS = THEME / "layout" / "_partial" / "post-detail-toc.ejs"
POST_EJS = THEME / "layout" / "post.ejs"
BB_EJS = THEME / "layout" / "bb.ejs"
LAYOUT_EJS = THEME / "layout" / "layout.ejs"


def _read(path: Path) -> str:
    assert path.is_file(), "找不到 {}".format(path)
    return path.read_text(encoding="utf-8")


def _strip_css_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _rule(css: str, selector: str) -> str:
    """取一条规则的声明块。"""
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css, re.S)
    assert m, "样式表里没有 {}".format(selector)
    return m.group(1)


def test_the_templates_use_the_original_container_ternary():
    """容器类回到原来的三元式 —— 70% 版式的两个新类一起退役。"""
    post = _read(POST_EJS)
    assert "var containerClass = isTocEnable ? 'post-container' : 'container';" in post, (
        "post.ejs 的容器类不是原来的三元式 —— 文章页没回到居中上限"
    )
    bb = _read(BB_EJS)
    assert "var containerClass = isTocEnable ? 'post-container' : 'container';" in bb, (
        "bb.ejs 的容器类不是原来的三元式"
    )
    for css_name, text in (("post.ejs", post), ("bb.ejs", bb)):
        for retired in ("post-container-toc", "post-container-single"):
            assert retired not in text, (
                "{} 里还留着 {} —— 这个类随 70% 版式退役了".format(css_name, retired))


def test_no_full_bleed_desktop_block_is_left_in_post_css():
    """post.css 里不许再出现 ≥993px 的铺满/70% 媒体块。"""
    css = _strip_css_comments(_read(POST_CSS))
    for retired in ("post-container-toc", "post-container-single",
                    "body .post-container > .row > #main-content"):
        assert retired not in css, (
            "post.css 里还有 70% 版式的规则：{} —— 撤销要撤干净".format(retired))
    assert "min-width: 993px" not in css, (
        "post.css 里还有 ≥993px 的桌面媒体块 —— 70% 版式的地盘"
    )


def test_the_container_keeps_its_centered_cap():
    """``.post-container`` 保留「宽 90%、上限 1250px、居中」—— 这就是
    「最开始的宽度」本体，守着别在这次撤销里把上限一并丢了。"""
    css = _strip_css_comments(_read(MATERY_CSS))
    block = _rule(css, ".post-container")
    assert "1250px" in block, (
        ".post-container 的 1250px 上限不见了 —— 文章页宽度没有回到最初"
    )


def test_the_toc_becomes_an_overlay_drawer():
    """正文恒全宽：目录从栅格列改成右侧 fixed 抽屉（2026-12-17）。

    之前目录在流内占 ``col l3``、正文占 ``col l9``（75%）—— 全屏
    1920 上正文只有 937px，点开关收起目录才到 1250px，同一页面两种
    宽度。这次正文列拉满、目录改成固定抽屉：正文任何视口都等于无
    目录页面的宽度（90% / 上限 1250px），抽屉浮在正文右侧，不压缩
    正文。

    这里守的是：
    1. 模板里没有 ``l9``/``col l3`` —— 栅格让列模式退役，正文列
       不再随开关伸缩；
    2. ``#main-content`` 是普通块级元素（正文 = 容器全宽）；
    3. ``#toc-aside`` 是 fixed 抽屉、**默认展开**（2026-12-18 用户
       拍板「进页即见目录」，3bf8a2f2 落地）——初始类带 ``expanded``，
       display 由 CSS 的 none/block 切换，点按钮或点抽屉外可收起；
    4. ``.toc-fixed`` 随旧栅格一起退役，post.css 与模板都不再有它；
    5. 抽屉 z-index 低于操作条（90）与目录钮（998）—— 抽屉盖着
       正文时，悬浮控件必须仍然可见可点。
    """
    tpl = _read(POST_TOC_EJS)
    assert "l9" not in tpl, (
        "post-detail-toc.ejs 还有 l9 —— 正文又在给目录让列了"
    )
    assert "col l3" not in tpl, (
        "post-detail-toc.ejs 还有 col l3 —— 目录占栅格列的旧版式"
    )
    assert '<div id="main-content">' in tpl, (
        "#main-content 不是普通块级元素 —— 正文不再等于容器全宽"
    )
    assert 'id="toc-aside" class="expanded' in tpl, (
        "#toc-aside 初始没展开 —— 2026-12-18 用户拍板默认展开（进页即见目录）"
    )
    assert "toc-fixed" not in tpl, (
        "模板还有 toc-fixed 的滚动吸附逻辑 —— 抽屉本身是 fixed，不需要"
    )

    css = _strip_css_comments(_read(POST_CSS))
    aside = _rule(css, "#toc-aside")
    assert re.search(r"display:\s*none", aside), (
        "#toc-aside 默认没隐藏 —— 抽屉没有收起态"
    )
    assert re.search(r"position:\s*fixed", aside), (
        "#toc-aside 不是 fixed 抽屉 —— 又回栅格列了"
    )
    expanded = _rule(css, "#toc-aside.expanded")
    assert re.search(r"display:\s*block", expanded), (
        "#toc-aside.expanded 不能展开抽屉 —— 按钮开了也没有目录"
    )
    m = re.search(r"z-index\s*:\s*(\d+)", aside)
    assert m, "#toc-aside 没有显式 z-index —— 层级靠不住"
    assert int(m.group(1)) < 90, (
        "抽屉 z-index ≥ 90 会盖住操作条 —— 悬浮控件要永远可见可点"
    )
    assert "toc-fixed" not in css, (
        "post.css 还有 .toc-fixed —— 旧栅格的死规则，退役要撤干净"
    )


def test_the_floating_controls_are_back_on_the_right():
    """悬浮控件全在右边,右下角**两列**:操作条贴角,目录开关与回顶部
    在它左侧同一列。

    2026-12-14 撤销 70% 版式时两边都回到贴边 15px,叠车了:目录钮
    (right:15 bottom:76,高 48px)与回顶部(right:15 bottom:15)的横向
    跨度(15–63px)落在操作条(right:20–72px)里,纵向又都落在操作条
    (bottom:24,高约 150px)的跨度里,z-index 998 还压着它 —— 用户看到
    的就是目录收起钮盖住收藏/分享。新落位:操作条不动,两钮左移到
    right:88(操作条右缘 72 + 16 间距),上下排:回顶部 bottom:24 与
    操作条底对齐,目录钮 bottom:88(回顶部顶 72 + 16 间距)。
    改这两个数就是动右下角的落位契约 —— 先确认和操作条不再叠车。
    """
    post_css = _strip_css_comments(_read(POST_CSS))
    assert "body.post-page .post-actions" not in post_css, (
        "post.css 里还有操作条挪左的规则 —— 右边已经空出来了"
    )
    actions = _rule(_strip_css_comments(_read(MY_CSS)), ".post-actions")
    assert re.search(r"right\s*:\s*20px", actions), (
        "操作条没有回到贴角的位置"
    )
    toc_btn = _rule(_strip_css_comments(_read(POST_CSS)), "#floating-toc-btn")
    assert re.search(r"right\s*:\s*88px", toc_btn), (
        "目录开关不在操作条左侧一列(right:88) —— 贴边 15px 会叠在收藏上"
    )
    assert re.search(r"bottom\s*:\s*88px", toc_btn), (
        "目录开关的纵向落位变了(bottom:88,回顶部上方留 16px 间距)"
    )
    top_scroll = _rule(_strip_css_comments(_read(MATERY_CSS)), ".top-scroll")
    assert re.search(r"right\s*:\s*88px", top_scroll), (
        "回顶部按钮不在操作条左侧一列(right:88) —— 贴边 15px 会叠在点赞上"
    )
    assert re.search(r"bottom\s*:\s*24px", top_scroll), (
        "回顶部按钮的纵向落位变了(bottom:24,与操作条底对齐)"
    )


def test_the_body_still_gets_the_post_page_class():
    """``<body>`` 上保留 ``post-page`` 类 —— 御剑伴读的气泡配色变量挂在它
    上面，撤销 70% 版式不动这个类。"""
    layout = _read(LAYOUT_EJS)
    assert "post-page" in layout, (
        "layout.ejs 没有给文章页加 post-page 类 —— 御剑伴读配色变量会失效"
    )


def test_the_read_fairy_adapts_to_the_restored_width():
    """御剑伴读只撤死选择器、留宽度闸门。

    ``main.post-container-toc`` 这个类已经不存在，还留着它的选择器就是
    死规则；容器回到居中上限后，两侧留白在窄屏上装不下仙女 ——
    1670px 以下的桌面屏悬浮层必须整层退场，别让装饰盖住正文。
    （仙女的**站位**与版式无关，由 test_post_fairy.py 另守：左侧。）
    """
    tech = _strip_css_comments(_read(TECH_CSS))
    assert "post-container-toc" not in tech, (
        "tech.css 里还挂着 main.post-container-toc 选择器 —— 那个类退役了，"
        "这是死规则"
    )
    m = re.search(r"@media \(max-width:\s*(\d+)px\)\s*\{[^}]*\.read-fairy--float",
                  tech)
    assert m, (
        "tech.css 里没有仙女的宽度闸门 —— 窄屏上它会盖住正文或目录"
    )
    assert int(m.group(1)) == 1669, (
        "宽度闸门不是 1669px：1250 + 2×210（仙女最宽 190 + 边距）"
    )
    assert "body.post-page" in tech, (
        "tech.css 里没有 body.post-page 配色变量 —— 气泡会变成默认样式"
    )


def test_there_is_only_one_back_to_top():
    """文章页只有一个回顶部箭头（f2a7426b 的契约，与版式无关，继续守）。

    原来有两个：左边操作条里一个（白底），右下角主题默认那个红橙
    渐变的一个。红色那个按用户要求去掉了 —— 配色也换成站内其它
    按钮的样子，不跟操作条里的白底圆钮打架。
    """
    actions = _read(POST_ACTIONS_EJS)
    assert "fa-arrow-up" not in actions, (
        "操作条里还有一个回顶部箭头 —— 文章页会同时出现两个"
    )

    top_scroll = _rule(_strip_css_comments(_read(MATERY_CSS)), ".top-scroll")
    assert "FF5E3A" not in top_scroll and "FF2A68" not in top_scroll, (
        "回顶部按钮还是那个红橙渐变 —— 红色那个要去掉"
    )
