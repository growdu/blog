"""首页动漫装饰（星空 + 人物立牌）的契约。

**背景**：2026-12-09 的计划（``review/specs/2026-12-09-home-anime-starry-
integration-plan.md``）要把一张动漫人物插画和一层轻量星星动效融入首页。

**为什么这样放**：桌面宽屏（≥ 1720px）时首页容器两侧各有一条空白，人物
站在页脚右端，人身在空白里、脚踩页脚底边，不碰任何卡片；窄一些的桌面
（993–1719px）面板铺到页脚上沿，没有可站人的侧边，人物缩成「页脚高度的
小立牌」；手机（< 993px）整块隐藏。星星是一层固定、z-index 为负的 CSS
星点 —— 永远在内容底下，不挡文字、点击与滚动。

**这里守的几件事**：

1. 只在首页第一页渲染 —— 翻页页、文章页、赛道页、趋势页都不出现；
2. **左右各站一个**（2026-12-10 起双侧）：左侧是同一张图的水平镜像；
   脚下之间沿页脚底边有一条「心电图」折线，立牌头顶有一颗小心 ——
   心形 + 折线 = 站点还活着，呼应页脚的「本站已运行 N 天」；
3. **御剑飞行的仙女 ×2**（2026-12-10）：fixed 层钉在顶部「天空带」，
   两只相向横穿，手写 SVG 剪影、颜色走主题变量；
4. 纯装饰 —— ``aria-hidden``、图片 ``alt`` 留空、不含链接；
5. 资源在主题静态目录里，而且被压过（webp 优先、png 兜底；两张都别回到
   原图那种 2 MB 的体量）；
6. 手机隐藏人物、折线与仙女层，星星减半；
7. ``prefers-reduced-motion`` 下星星、心形停住，仙女停在天空带两端；
8. 装饰层不吃指针事件，星星与仙女都压在内容底下（负 z-index）。

放在根级 ``tests/``，随 ``site-guard.yml`` 进 CI。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
THEME = REPO / "themes" / "matery"
LAYOUT = THEME / "layout"
PARTIAL = LAYOUT / "_partial"
INDEX_EJS = LAYOUT / "index.ejs"
FOOTER = PARTIAL / "footer.ejs"
ANIME = PARTIAL / "home-anime.ejs"
STARS = PARTIAL / "home-stars.ejs"
FAIRIES = PARTIAL / "home-fairies.ejs"
TECH_CSS = THEME / "source" / "css" / "tech.css"
IMAGES = THEME / "source" / "images"

# 两张图都别回到原图（1024×1536，2.0 MB）那种体量。留一点余量给以后换图。
MAX_ASSET_BYTES = 300 * 1024


def _read(path: Path) -> str:
    assert path.is_file(), "找不到 {}".format(path)
    return path.read_text(encoding="utf-8")


def _strip_ejs_comments(text: str) -> str:
    return re.sub(r"<%#.*?%>", "", text, flags=re.S)


def _strip_css_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _media_blocks(css: str):
    """把 css 里的 ``@media`` 块拆成 (查询条件, 块内容)，只认一层嵌套。"""
    for m in re.finditer(r"@media([^{]*)\{", css):
        query = m.group(1).strip()
        i = m.end()
        depth = 1
        while i < len(css) and depth:
            if css[i] == "{":
                depth += 1
            elif css[i] == "}":
                depth -= 1
            i += 1
        yield query, css[m.end() : i - 1]


def _tech_css() -> str:
    return _strip_css_comments(_read(TECH_CSS))


# --- 1. 只在首页第一页 ------------------------------------------------------


def _guard(text: str, call: str) -> str:
    """取出包住 ``call``（partial 调用）的那段 ``<% if ... %>`` 条件。

    从调用点往前找最近的 ``<% if``，把条件表达式返回。同样内容的注释里
    也提到 partial 名字，所以先剥掉 ``<%# %>`` 注释。
    """
    text = _strip_ejs_comments(text)
    at = text.find(call)
    assert at != -1, "找不到 {}".format(call)
    head = text[:at]
    opens = [m for m in re.finditer(r"<% if \((.*?)\) \{ %>|<% if \((.*?)\) \{", head)]
    assert opens, "{} 没有被 if 包着".format(call)
    m = opens[-1]
    return (m.group(1) or m.group(2) or "").strip()


def test_the_mascot_is_rendered_only_on_the_first_home_page():
    cond = _guard(_read(FOOTER), "partial('_partial/home-anime'")
    assert "is_home()" in cond, "人物没挂在 is_home() 下：{}".format(cond)
    assert "page.current === 1" in cond, "人物没挂在首页第一页下：{}".format(cond)


def test_the_stars_are_rendered_only_on_the_first_home_page():
    cond = _guard(_read(INDEX_EJS), "partial('_partial/home-stars')")
    assert "is_home()" in cond, "星空没挂在 is_home() 下：{}".format(cond)
    assert "page.current === 1" in cond, "星空没挂在首页第一页下：{}".format(cond)


def test_no_other_template_renders_the_decoration():
    """装饰只在首页：其他模板（赛道页、趋势页、文章页）里不许再有调用点。"""
    calls = {
        "home-anime": [],
        "home-stars": [],
        "home-fairies": [],
    }
    for ejs in sorted(LAYOUT.rglob("*.ejs")):
        text = _strip_ejs_comments(_read(ejs))
        for name in calls:
            # home-anime 的调用带 side 参数（partial('...', { side: ... })），
            # 匹配到「partial('...name...'」前缀为止。
            if "partial('_partial/{}'".format(name) in text:
                calls[name].append(ejs.relative_to(REPO).as_posix())

    assert calls["home-anime"] == [
        "themes/matery/layout/_partial/footer.ejs"
    ], calls["home-anime"]
    assert calls["home-stars"] == [
        "themes/matery/layout/index.ejs"
    ], calls["home-stars"]
    assert calls["home-fairies"] == [
        "themes/matery/layout/index.ejs"
    ], calls["home-fairies"]


# --- 1.5 左右对称 + 心电图母题（2026-12-10） -------------------------------


def test_the_mascot_stands_on_both_sides():
    """页脚上左右各一个立牌：一个传 side: 'left'，一个传 side: 'right'。

    单侧站立会让页脚左轻右重 —— 对称才有「一对」的安定感。
    partial 内部用 ``side || 'right'`` 兜底，类名拼成 ``home-anime--<side>``。
    """
    footer = _strip_ejs_comments(_read(FOOTER))
    assert "partial('_partial/home-anime', { side: 'left' })" in footer, (
        "footer 里没有左侧立牌的调用 —— 只有右边一个，页脚左轻右重")
    assert "partial('_partial/home-anime', { side: 'right' })" in footer, (
        "footer 里没有右侧立牌的调用")

    markup = _read(ANIME)
    assert "home-anime--<%= side || 'right' %>" in markup, (
        "立牌类名没有按 side 拼（home-anime--<%= side || 'right' %>）—— "
        "左右两个会叠在同一边")
    assert 'home-anime__heart' in markup, (
        "立牌里没有心形元素 —— 心电图母题缺了一半")


# --- 1.6 御剑飞行的仙女（2026-12-10） --------------------------------------


def test_the_stars_guard_covers_the_fairy_layer_too():
    """仙女层与星空同一套层语义：fixed、负 z-index、不吃点击、overflow 裁边。

    ``.home-fairies`` 在文件里出现两次（手机块的 ``display: none`` +
    本体规则），这里取**含 fixed 的那条**本体规则来断言。
    """
    css = _tech_css()
    decls = [
        m.group(1)
        for m in re.finditer(re.escape(".home-fairies") + r"\s*\{([^}]*)\}", css, re.S)
    ]
    assert decls, "tech.css 里没有 .home-fairies 的规则"
    fixed = [d for d in decls if re.search(r"position:\s*fixed", d)]
    assert fixed, "仙女层不是 fixed —— 会跟着页面滚，飞出天空带"
    decl = fixed[0]
    assert re.search(r"z-index:\s*-1", decl), (
        "仙女层 z-index 不是负的 —— 会飞到统计卡和导航栏前面")
    assert re.search(r"overflow:\s*hidden", decl), (
        "仙女层没有 overflow: hidden —— 飞出视口的帧会造出横向滚动条")
    assert re.search(r"pointer-events:\s*none", decl), (
        "仙女层没有 pointer-events: none —— 它会挡住顶部区域的点击")


def test_two_fairies_fly_in_opposite_directions():
    """两只仙女相向横穿：一只向右、一只向左，速度与高度错开。

    动效**只动 transform**（横移在外层、上下浮动在内层 svg）——
    动 left/top 会每帧触发布局，一屏版面经不起这种抖动。
    """
    css = _tech_css()
    east = _rule(css, ".home-fairy--east")
    west = _rule(css, ".home-fairy--west")
    east_anim = re.search(r"animation:\s*home-fairy-east\s+(\d+)s", east)
    west_anim = re.search(r"animation:\s*home-fairy-west\s+(\d+)s", west)
    assert east_anim and west_anim, "两只仙女都没有横穿的动画"
    assert east_anim.group(1) != west_anim.group(1), (
        "两只速度一样 —— 会保持固定距离并排飞，看着像巡逻")
    assert "top" in east and "top" in west, "两只没有各自的高度"

    assert re.search(r"@keyframes home-fairy-east\s*\{[^}]*translateX", css, re.S), (
        "向右飞的位移关键帧没了")
    assert re.search(r"@keyframes home-fairy-west\s*\{[^}]*translateX", css, re.S), (
        "向左飞的位移关键帧没了")

    bob = re.search(r"\.home-fairy svg\s*\{[^}]*animation:\s*home-fairy-bob", css, re.S)
    assert bob, "内层的上下浮动没了 —— 只平移不浮，像滑轨不像飞"


def test_the_fairies_park_when_motion_is_reduced():
    """减少动态偏好下，两只仙女停在天空带两端，不再横穿。"""
    css = _tech_css()
    relaxed = [
        block for query, block in _media_blocks(css)
        if "prefers-reduced-motion: reduce" in query
    ]
    assert any(
        re.search(r"\.home-fairy--east\s*\{[^}]*animation:\s*none", block, re.S)
        for block in relaxed
    ), "向右飞的仙女在减少动态偏好下没停"
    assert any(
        re.search(r"\.home-fairy--west\s*\{[^}]*animation:\s*none", block, re.S)
        for block in relaxed
    ), "向左飞的仙女在减少动态偏好下没停"
    # 停下之后得停在**画面里**：横移清零、位置落回天空带两端。
    assert any(
        re.search(r"\.home-fairy--east\s*\{[^}]*left:\s*\d+%", block, re.S)
        for block in relaxed
    ), "向东的仙女停在了画外（left 还是负值）—— 读者一只都看不到"
    assert any(
        re.search(r"\.home-fairy--west\s*\{[^}]*right:\s*\d+%", block, re.S)
        for block in relaxed
    ), "向西的仙女停在了画外 —— 没把 left 换成 right 落回画面里"


def test_the_fairy_ink_is_themed():
    """剪影颜色走主题变量：亮/暗各一值，不许写死色号。"""
    css = _tech_css()
    assert re.search(r"--home-fairy-color:\s*rgba\(", css), (
        "没有 --home-fairy-color 变量 —— 剪影颜色写死就切不了暗色")
    for selector in (".home-fairy .ink", ".home-fairy .ink-line"):
        decl = _rule(css, selector)
        assert re.search(r"var\(--home-fairy-color\)", decl), (
            "{} 没有走 --home-fairy-color".format(selector))
    assert re.search(r"body\.DarkMode\.home-page\s*\{[^}]*--home-fairy-color", css, re.S), (
        "暗色模式没有自己的仙女颜色")


def test_phones_hide_the_fairy_layer():
    """手机上整层隐藏（窄屏顶部塞不下飞行表演）。"""
    css = _tech_css()
    phone = [
        block for query, block in _media_blocks(css)
        if "max-width: 992px" in query and "home-fairies" in block
    ]
    assert phone and re.search(
        r"\.home-fairies\s*\{[^}]*display:\s*none", phone[0], re.S), (
        "手机那一档没有把仙女层藏起来")


def test_the_left_mascot_is_a_mirrored_twin():
    """左侧立牌是同一张图的水平镜像：left: 18px + scaleX(-1)，零新资源。"""
    css = _tech_css()
    decl = _rule(css, ".home-anime--left")
    assert re.search(r"transform:\s*scaleX\(-1\)", decl), (
        "左侧立牌没有镜像 —— 左右两个会是一模一样的姿态，不像一对")
    assert re.search(r"left:\s*18px", decl), (
        "左侧立牌没有贴到页脚左端")
    assert re.search(r"right:\s*auto", decl), (
        "左侧立牌没关掉基类的 right: 18px —— 会被同时钉在两边")


def test_the_ecg_baseline_is_decorative_and_colored_by_the_theme():
    """脚下的「心电图」折线：纯装饰、吃主题变量、手机上藏掉。

    - svg 带 aria-hidden（footer.ejs），polyline 只画线不填色；
    - CSS 里 pointer-events: none（不吃点击）、描边色复用星空变量
      （亮/暗模式各有现成的低对比值，不用另配一套）；
    - 窄屏那个块里跟着人物一起 display: none。
    """
    footer = _strip_ejs_comments(_read(FOOTER))
    assert 'class="home-anime__baseline"' in footer, (
        "footer 里没有心电图折线 —— 心电图母题缺了另一半")
    assert 'aria-hidden="true"' in footer, "折线没有 aria-hidden"
    assert "home-anime__baseline" in footer and "<polyline" in footer, (
        "折线块里没有 polyline")

    css = _tech_css()
    decl = _rule(css, ".home-anime__baseline")
    assert re.search(r"pointer-events:\s*none", decl), (
        "折线没有 pointer-events: none —— 它会挡住页脚的点击")
    assert re.search(r"position:\s*absolute", decl), (
        "折线不是绝对定位 —— 会占掉页脚的高度")

    line = _rule(css, ".home-anime__baseline polyline")
    assert re.search(r"stroke:\s*var\(--home-star-color\)", line), (
        "折线描边没有复用星空变量 —— 亮/暗模式要各配一套色了")
    assert re.search(r"fill:\s*none", line), "折线会填成实心色块"

    phone = [
        block for query, block in _media_blocks(css)
        if "max-width: 992px" in query and "home-anime__baseline" in block
    ]
    assert phone and re.search(
        r"\.home-anime__baseline\s*\{[^}]*display:\s*none", phone[0], re.S), (
        "手机那一档没有把折线藏起来")


def test_the_heart_floats_but_stops_for_reduced_motion():
    """立牌头顶的心形：缓慢漂浮，``prefers-reduced-motion`` 下停住。"""
    css = _tech_css()
    decl = _rule(css, ".home-anime__heart")
    assert re.search(r"animation:\s*home-heart-float", decl), (
        "心形没有漂浮动画 —— 它是「心电图」里跳动的那一半")
    assert re.search(r"color:\s*var\(--home-heart-color\)", decl), (
        "心形颜色没有走主题变量 —— 亮/暗模式要各配一套色了")

    relaxed = [
        block for query, block in _media_blocks(css)
        if "prefers-reduced-motion: reduce" in query
    ]
    assert any(
        re.search(r"\.home-anime__heart\s*\{[^}]*animation:\s*none", block, re.S)
        for block in relaxed
    ), "减少动态偏好下心形的动画没停"


def test_the_mascot_is_decorative():
    markup = _read(ANIME)
    assert 'aria-hidden="true"' in markup, "人物容器没有 aria-hidden"
    assert 'alt=""' in markup, "人物图片的 alt 不是空的 —— 它是装饰，不承载信息"
    assert "<a " not in markup and "<a\n" not in markup, "装饰块里不许放链接"


def test_the_stars_are_decorative():
    markup = _read(STARS)
    assert 'aria-hidden="true"' in markup, "星空层没有 aria-hidden"
    assert "href" not in markup, "星空层里不许有链接"


# --- 3. 资源 ----------------------------------------------------------------


def test_the_mascot_assets_exist_and_are_compressed():
    for name in ("home-mascot-anime.webp", "home-mascot-anime.png"):
        path = IMAGES / name
        assert path.is_file(), "缺少 {}".format(path)
        size = path.stat().st_size
        assert size <= MAX_ASSET_BYTES, (
            "{} 有 {} KB —— 原图那种体量（2 MB）不该再进仓库".format(
                name, size // 1024
            )
        )


def test_the_mascot_prefers_webp_with_a_png_fallback():
    markup = _read(ANIME)
    assert 'type="image/webp"' in markup, "没有 webp 的 <source> —— 首屏还要下 png"
    assert "home-mascot-anime.webp" in markup, "webp 资源的路径没接上"
    assert "home-mascot-anime.png" in markup, "没有 png 兜底"
    assert 'width="720"' in markup and 'height="1080"' in markup, (
        "图片没写宽高 —— 浏览器算不出占位，布局会跳"
    )


# --- 4. 手机：人物隐藏、星星减半 -------------------------------------------


def test_phones_hide_the_mascot_and_thin_the_stars():
    css = _tech_css()
    phone = [
        block
        for query, block in _media_blocks(css)
        if "max-width: 992px" in query and "home-anime" in block
    ]
    assert phone, "没有手机那一档 —— 人物在窄屏上会挤进内容"
    assert re.search(r"\.home-anime\s*\{[^}]*display:\s*none", phone[0], re.S), (
        "手机那一档没有把人物藏起来"
    )
    assert re.search(r"\.home-stars i:nth-child\(n \+ 7\)[^{]*\{[^}]*display:\s*none",
                     phone[0], re.S), "手机那一档没有给星星减量"


# --- 5. 减少动态效果 --------------------------------------------------------


def test_reduced_motion_stops_the_stars():
    css = _tech_css()
    relaxed = [
        block
        for query, block in _media_blocks(css)
        if "prefers-reduced-motion: reduce" in query
    ]
    assert relaxed, "没有 prefers-reduced-motion 那一档 —— 星星会一直飘"
    assert any(
        re.search(r"\.home-stars i\s*\{[^}]*animation:\s*none", block, re.S)
        for block in relaxed
    ), "减少动态偏好下星星的动画没停"


# --- 6. 层级与指针 ----------------------------------------------------------


def _rule(css: str, selector: str) -> str:
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css, re.S)
    assert m, "tech.css 里没有 {} 这条规则".format(selector)
    return m.group(1)


def test_the_decoration_never_swallows_clicks():
    css = _tech_css()
    for selector in (".home-stars ", ".home-anime", ".home-anime__baseline"):
        decl = _rule(css, selector.strip())
        assert re.search(r"pointer-events:\s*none", decl), (
            "{} 没有 pointer-events: none —— 它会挡住点击".format(selector.strip())
        )


def test_the_stars_sit_under_everything():
    """星星的 z-index 必须是负的：压在 body 背景之上、所有内容之下。

    正的 z-index 会盖到卡片上（星点飘在文字上面），而卡片/面板是不透明的，
    星点只该落在背景的空白里。
    """
    decl = _rule(_tech_css(), ".home-stars")
    z = re.search(r"z-index:\s*(-?\d+)", decl)
    assert z, "星星层没有 z-index"
    assert int(z.group(1)) < 0, "星星层的 z-index 是 {}，不压在内容底下".format(
        z.group(1)
    )


def test_the_mascot_stands_on_the_footer():
    """人物是页脚的绝对定位子元素 —— 脚踩页脚底边，不跟着正文跑。"""
    footer = _rule(_tech_css(), "footer.page-footer")
    assert re.search(r"position:\s*relative", footer), (
        "页脚没有 position: relative —— 人物会按视口定位，脚下露一截灰底"
    )
    assert re.search(r"\.home-anime\s*\{[^}]*position:\s*absolute", _tech_css(), re.S), (
        "人物不是绝对定位 —— 会占掉页脚的高度"
    )


def test_the_big_mascot_never_reaches_into_the_learning_path():
    """宽屏那一档：人物宽高由两侧空白算出来，容器同时收窄，两者对得上。

    只守「规则存在且互相印证」：≥1720px 时首页容器收到 1440px，人物高度
    按两侧空白（100vw - 1440px）换算，封顶 316px。真要量像素得跑浏览器，
    那是 ``review/specs/`` 里那张验收清单的事。
    """
    css = _tech_css()
    wide = [
        block
        for query, block in _media_blocks(css)
        if "min-width: 1720px" in query and "home-anime" in block
    ]
    assert wide, "没有宽屏那一档 —— 人物只有 84px 的小立牌，白瞎了那张图"
    block = wide[0]

    assert re.search(
        r"body\.home-page \.container\s*\{[^}]*max-width:\s*1440px", block, re.S
    ), "宽屏那一档没有把首页容器收窄 —— 人物会压进卡片"
    assert re.search(
        r"height:\s*min\(316px,\s*calc\(\(100vw - 1440px\)", block
    ), "人物高度没有按两侧空白换算 —— 窄一点的宽屏上会压进卡片"