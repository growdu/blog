"""首页要一屏放下：统计条 + 学习路径。

**为什么**：2026-11-18 之前，首页是「首屏 + 统计条 + 最新一期 + 学习路径
+ 18 张文章卡片」—— 要滚两屏半才到底。那几块（文章区、最新一期、代表作）
删掉之后，首页只剩三段，正好做得成一屏。

**2026-11-19 再删两块**：首屏的搜索框和分类徽章（+ 打字机）也没了；
统计条挪到了最上面。

**2026-11-19（第三次）**：那句定位（.home-hero）也搬进了顶部导航栏 ——
紧跟在站名「growdu」后面。于是首页正文只剩两段：统计条 + 学习路径。

**怎么做的**：``layout.ejs`` 给首页的 ``<body>`` 加一个 ``home-page`` 类，
``tech.css`` 挂在它上面：

* ``body.home-page`` 变成一个高度等于视口的 flex 列；
* 统计条内容固定（压扁）；
* 学习路径吃掉剩下的空间，卡片网格跟着长高铺满。

**这里守的是六件事**：

1. ``home-page`` 只加在**首页第一页**上 —— 别的页面带了这个类，
   文章页会被压成一屏（每篇文章只剩一屏高）；
2. 这套布局是**自适应**的：手机（< 993px）整段不生效，回到正常文档流；
   桌面宽度一律是「一屏」版面 —— 页面不滚，统计条就不会滑到固定导航栏
   底下跟导航栏里的定位句撞在一起；
   空间真的不够时滚的是学习路径面板自己，不是整页；
3. 学习路径的卡片按视口高度换排版：视口 900px 以上，卡片里竖着列出
   **全部阶段**（卡片被拉高到 280px，只放一个角标的话中间空一大块，看着
   像漏了内容）；视口不够高就把 4 列换成 2 列 × 4 行，卡片变宽变矮，
   这时只列**第一个阶段**，后面折成「+N 个阶段」；
4. 统计条和学习路径都还在首页上（这是用户点名要留的两块）；
5. 首屏那块「从这里开始」已经退休 —— 它指的是 ``/learning/``，
   而首页下方就是学习路径面板本身，同一个去处摆两遍没有意义；
   面板的入口挪进了标题行（「看完整的学习地图」），不再单独占一行；
6. 统计条在 flex 列里排在**最上面**（``flex: 0 0 auto``），学习路径在
   最后 —— 顺序就是读者从上往下看到的顺序。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
THEME = REPO / "themes" / "matery"
LAYOUT_EJS = THEME / "layout" / "layout.ejs"
HOME_CONTENT = THEME / "layout" / "_partial" / "home-content.ejs"
LEARNING_PATH = THEME / "layout" / "_partial" / "learning-path.ejs"
TECH_CSS = THEME / "source" / "css" / "tech.css"
MY_CSS = THEME / "source" / "css" / "my.css"


def _read(path: Path) -> str:
    assert path.is_file(), "找不到 {}".format(path)
    return path.read_text(encoding="utf-8")


def _strip_css_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)




def _rule(css: str, selector: str) -> str:
    """取某条规则的声明体（选择器后紧跟 ``{``，不会撞上更长选择器）。"""
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css, re.S)
    assert m, "tech.css 里没有 {} 这条规则".format(selector)
    return m.group(1)


def _home_page_block(css: str) -> str:
    """把 tech.css 里铺「一屏首页」的那段规则抠出来。

    抠的是**定义一屏填充布局的那个媒体查询块**（``body.home-page`` 定高
    ``100dvh`` 的那条）—— 「这段规则只在宽屏生效」这件事本身就是要守的，
    抠选择器会把它漏掉。

    2026-12-10 换锚点：5a1c4ad8 给统计条加导航避让时，在大布局块**前面**
    又插了一条小的 ``body.home-page`` 规则（72px 那条），「第一个含
    ``body.home-page`` 的块」从此不再是布局块 —— 九条守卫全体只读到那条
    两行的小块。锚点改成填充布局的签名（定高 ``100dvh``），谁在前面都
    不会再认错。
    """
    css = _strip_css_comments(css)
    for _query, block in _media_blocks(css):
        if re.search(r"body\.home-page\s*\{[^}]*height:\s*100dvh", block, re.S):
            return block
    return ""


def _media_blocks(css: str):
    """把 css 里的 ``@media`` 块拆成 (查询条件, 块内容)。

    括号深度计数，嵌套的 ``@media`` 也会被当成独立条目再 yield 一次
    （查询条件是它自己的）。2026-12-10：tech.css 里的嵌套媒体查询已清空
    （那个「≥993px 且 ≤600px」的死块搬出去了），这里保留深度计数以防
    再有人嵌套。
    """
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


# --- 1. home-page 只加在首页 ------------------------------------------------


def test_the_homepage_body_carries_the_home_page_class():
    """首页的 ``<body>`` 要带 ``home-page``。"""
    layout = _read(LAYOUT_EJS)

    assert "home-page" in layout, (
        "layout.ejs 里没有 home-page —— tech.css 那套「占满一屏」挂不上去"
    )


def test_the_home_page_class_is_only_for_the_first_home_page():
    """``home-page`` 只在首页第一页。

    条件里必须同时有 ``is_home()`` 和 ``page.current === 1``：少了后一个，
    /page/2/ 这些翻页也会被压成一屏；少了前一个，所有页面都跟着变。
    """
    layout = _read(LAYOUT_EJS)

    m = re.search(r"<body class=\"<%-([^%]*?)%>\">", layout, re.S)
    assert m, "layout.ejs 里找不到 <body class=...> 的写法"
    expr = m.group(1)

    assert "is_home()" in expr, "body class 的条件里没有 is_home()"
    assert "page.current === 1" in expr, (
        "body class 的条件里没有 page.current === 1 —— 翻页也会被压成一屏"
    )
    assert "home-page" in expr, "body class 的条件里没有 home-page"


# --- 2. 那套布局还在，而且只对宽屏生效 ---------------------------------------


def test_the_homepage_fills_the_viewport_with_the_learning_path():
    """学习路径要吃掉统计条以外的空间。

    三条缺一不可：``body`` 定高（flex 的收缩要有一个确定的高度）、
    学习路径 ``flex: 1``、网格的行高跟着长高。
    """
    block = _home_page_block(_read(TECH_CSS))

    assert block, "tech.css 里找不到 body.home-page 那段规则"
    assert re.search(r"body\.home-page\s*\{[^}]*height:\s*100dvh", block, re.S), (
        "body.home-page 没有定高 —— 学习路径吃不掉剩下的空间"
    )
    assert re.search(r"\.learning-path\s*\{[^}]*flex:\s*1", block, re.S), (
        "学习路径面板没有 flex: 1 —— 它不会占满剩下的空间"
    )
    assert "grid-auto-rows" in block, (
        "卡片网格没有 grid-auto-rows —— 卡片不会跟着长高铺满"
    )
    assert re.search(r"grid-auto-rows:\s*minmax\(min-content,\s*1fr\)", block), (
        "卡片行高不是 minmax(min-content, 1fr) —— 面板下方会空出一大块，"
        "首页看着像少了一半内容"
    )


def test_the_fill_layout_is_scoped_to_wide_viewports():
    """手机不套这套布局。

    993px 以下（手机）强行塞进一屏，字会被压得没法看；那时候页面就该
    正常滚动 —— 导航栏也收成汉堡菜单，定位句根本不显示。

    **下限是 993px 不是 1100px**：1100px 以下整段不生效的话，1024px
    那种「半屏窗口」的宽度上首页要滚将近一屏，而导航栏是固定的 ——
    页面一滚，统计条就滑到导航栏底下，跟导航栏里那句定位压在一起。

    **2026-12-10 换判据**：原来「凡含 ``body.home-page`` 的块都必须挂
    min-width」——5a1c4ad8 之后这判据自己就错了：统计条在窄屏上有自己
    的小间距规则（≤600px 档），它们不是填充布局，不该被这条守卫拦。
    判据改成锚**填充布局的签名**（``body.home-page`` 定高 ``100dvh``）：
    带签名的块必须挂 min-width ≥ 993；只有 max-width 的窄屏块里不许混进
    签名。
    """
    css = _strip_css_comments(_read(TECH_CSS))

    def _is_fill(block: str) -> bool:
        return bool(re.search(
            r"body\.home-page\s*\{[^}]*height:\s*100dvh", block, re.S))

    fill = [(q, b) for q, b in _media_blocks(css) if _is_fill(b)]
    assert fill, "找不到一屏填充布局所在的媒体块 —— 签名（100dvh）没了？"

    for query, _block in fill:
        m = re.search(r"min-width:\s*(\d+)px", query)
        assert m, "填充布局块没有 min-width 限制：{}".format(query)
        width = int(m.group(1))
        assert width >= 993, "宽屏门槛太低了：{}px".format(width)

    for query, block in _media_blocks(css):
        if "max-width" in query and "min-width" not in query:
            assert not _is_fill(block), (
                "窄屏块里混进了一屏填充布局：{}".format(query))


def test_the_learning_path_scrolls_itself_instead_of_the_page():
    """空间不够时滚的是面板自己，不是整页。

    整页滚动会把统计条一起推走 —— 读者想回头看一眼那四个数字，
    得一路滚回顶部。
    """
    block = _home_page_block(_read(TECH_CSS))

    assert re.search(r"\.lane-grid--tracks\s*\{[^}]*overflow:\s*auto", block, re.S), (
        "卡片网格没有 overflow: auto —— 空间不够时整页会跟着滚"
    )


def test_the_layout_adapts_to_short_and_tall_screens():
    """屏幕高矮不一样，首页得给两种不一样的排版。

    矮屏（老笔记本、开着开发者工具的浏览器）：把卡片里那行简介收起来
    （整句在赛道页上有）。
    统计条和学习路径本身不动，那是首页要看的东西。

    高屏（1920×1080 这类）：卡片被拉高，简介那行放开成两行——地方多，
    一句话说不完的话没必要截断。
    """
    css = _strip_css_comments(_read(TECH_CSS))
    queries = [q for q, block in _media_blocks(css) if "body.home-page" in block]

    assert any("max-height" in q for q in queries), (
        "没有针对矮屏的排版 —— 视口矮一点首页就要滚"
    )
    assert any("min-height" in q for q in queries), (
        "没有针对高屏的排版 —— 屏幕大一点卡片里的话就被白白截断"
    )


# --- 3. 首页精选卡：阶段牌可点直达 + 更多展开（2026-12-10 三级导航） -------


def test_the_track_cards_show_clickable_stages_and_a_series_link():
    """首页精选卡 = 三级导航的首页级：整卡进系列，阶段牌直达该阶段锚点。

    2026-12-10 第三次迭代：卡从 ``<a>`` 换成 ``<div>`` + **拉伸链接**
    （``lane-card__link`` 铺满整卡）—— 阶段牌是真链接（``<a>`` 套
    ``<a>`` 浏览器不认，拉伸链接就是为了让牌能嵌进来）。守卫盯四件事：

    1. 拉伸链接存在且指向系列页 —— 整卡可点这个动作没丢；
    2. 阶段牌是带锚点的真链接（``#stage-<%= stage.id %>``）——
       「点某个 L1 跳到那个阶段」靠它；
    3. 「更多 N 个阶段」开关存在 —— 超出上限的阶段在卡内展开；
    4. 数据源仍是 ``featured``（策展清单），不是全部赛道。
    """
    template = _read(LEARNING_PATH)

    assert 'class="lane-card__link"' in template, (
        "卡上没有拉伸链接 —— 整卡「进入系列」会失效")
    assert re.search(
        r'href="<%- url_for\(\'/learning/\' \+ track\.id \+ \'/\'\) %>#stage-<%= stage\.id %>"',
        template), (
        "阶段牌没有带锚点的链接 —— 「点某个 L1 跳到那个阶段」不成立")
    assert "lane-card__stage--more" in template, (
        "卡上没有「更多 N 个阶段」开关 —— 超出上限的阶段看不到")
    assert "_lpData.featured" in template, (
        "首页面板没有读 featured —— 会把全部赛道铺回首页，合集区随系列数"
        "无限增长")
    assert "进入系列" in template, "卡上没有「进入系列」提示 —— 去向不明"


def test_the_stage_chips_have_their_layering_and_expand_state():
    """层级与展开态：拉伸链接在 z1、阶段牌/开关在 z2；extras 默认藏、
    展开态放出来；开关的箭头随展开翻转。"""
    css = _strip_css_comments(_read(TECH_CSS))

    link = _rule(css, ".lane-card__link")
    assert re.search(r"position:\s*absolute", link) and re.search(
        r"z-index:\s*1", link), (
        "拉伸链接没有铺满整卡（absolute + z-index 1）—— 整卡可点失效")

    stages = _rule(css, ".lane-card__stages")
    assert re.search(r"z-index:\s*2", stages), (
        "阶段牌列表没有压过拉伸链接（z-index 2）—— 点击会被整卡链接抢走")

    assert re.search(
        r"\.lane-card__stage--extra\s*\{[^}]*display:\s*none", css), (
        "折叠的阶段牌默认没藏 —— 上限限制形同虚设")
    assert re.search(
        r"\.lane-card--expanded\s+\.lane-card__stage--extra\s*\{[^}]*"
        r"display:\s*inline-flex", css, re.S), (
        "展开态没有把折叠的阶段牌放出来 —— 「更多」点了没反应")
    assert re.search(
        r"\.lane-card--expanded\s+\.lane-card__stage--more i\s*\{[^}]*rotate", css, re.S), (
        "展开后开关箭头没翻转 —— 开合状态看不出区别")


def test_tall_screens_give_the_cards_a_shorter_desc_budget():
    """高屏（视口 900px 以上）：卡片被拉高，简介放开成两行。

    2026-12-10 改版后卡上没有阶段清单了，卡片内容就是标题、简介和
    「进入系列」—— 高屏上把简介放开成两行（≥993×800 那一档已经是 2 行，
    这里确认它没有被更高一档收回去），让被拉高的卡片不至于中间空一块。
    """
    css = _strip_css_comments(_read(TECH_CSS))
    tall = [
        block
        for query, block in _media_blocks(css)
        if "body.home-page" in block and "min-height: 900px" in query
    ]
    if not tall:
        return  # 没有更高一档的特殊排版时，≥993×800 那档的 2 行直接生效
    for block in tall:
        assert not re.search(
            r"\.lane-card__desc\s*\{[^}]*-webkit-line-clamp:\s*1", block), (
            "高屏那一档把简介收回一行 —— 卡片被拉高后中间会空一大块")


def test_narrow_windows_lay_the_cards_out_in_two_columns():
    """窗口不够宽的时候，八张卡也排 2 列 × 4 行。

    1024px 那种「半屏窗口」：4 列的话每张卡只有 230px 宽，中文标题会
    折成三四行，卡片高得离谱，一屏装不下 —— 页面就得滚，统计条就会滑
    到固定导航栏底下去。

    窗口窄（< 1200px）跟视口矮（< 900px）是同一件事：卡片要变宽变矮。
    """
    css = _strip_css_comments(_read(TECH_CSS))
    narrow = [
        block
        for query, block in _media_blocks(css)
        if "body.home-page" in block and "max-width: 1199px" in query
    ]
    assert narrow, "没有针对窄窗口（< 1200px）的排版"

    assert re.search(
        r"grid-template-columns:\s*repeat\(2,\s*1fr\)", narrow[0]
    ), "窄窗口那一档没有把卡片改成 2 列 —— 卡片会折成三四行高"


def test_short_screens_lay_the_cards_out_in_two_columns():
    """视口不够高的时候，八张卡排 2 列 × 4 行。

    4 列 × 2 行的话每张卡只有 150px 高 —— 标题、简介、角标挤在一起，
    看清都看不清。2 列 × 4 行：卡片变宽变矮，八张卡正好占满面板。
    """
    css = _strip_css_comments(_read(TECH_CSS))
    short = [
        block
        for query, block in _media_blocks(css)
        if "body.home-page" in block and "max-height: 899px" in query
    ]
    assert short, "没有针对中屏（视口 800~899px）的排版"

    assert re.search(
        r"grid-template-columns:\s*repeat\(2,\s*1fr\)", short[0]
    ), "中屏那一档没有把卡片改成 2 列 —— 每张卡只有 150px 高，字挤成一团"


# --- 4. 要留的两块还在 ------------------------------------------------------


def test_the_stats_banner_and_the_learning_path_stay_on_the_homepage():
    """统计条和学习路径是首页要留的两块。"""
    content = _read(HOME_CONTENT)

    assert "stats-banner" in content, "首页的统计条没了"
    assert "partial('_partial/learning-path')" in content, "首页的学习路径没了"


def test_the_stats_banner_is_the_first_thing_in_the_flex_column():
    """统计条排在最上面。

    2026-11-19：统计条从「定位句下面」挪到了「最上面」。flex 列里的顺序
    就是读者从上往下看到的顺序 —— 统计条得是那一列的第一项。
    """
    content = _read(HOME_CONTENT)

    stats_at = content.find("home-stats")
    learning_at = content.find("partial('_partial/learning-path')")

    assert stats_at != -1, "home-content.ejs 里没有 home-stats"
    assert learning_at != -1, "home-content.ejs 里没有渲染学习路径"
    assert stats_at < learning_at, (
        "首页从上到下应该是：统计条 → 学习路径"
    )

    block = _home_page_block(_read(TECH_CSS))
    assert re.search(r"\.home-stats\s*\{[^}]*flex:\s*0 0 auto", block, re.S), (
        ".home-stats 没有固定高度 —— 它是 flex 列的第一项，不能被压扁"
    )


# --- 5. 首屏那块「从这里开始」退休了 ----------------------------------------


def test_the_start_cta_is_gone_from_the_hero():
    """首页不再有「从这里开始」按钮。

    它指的是 ``/learning/``，而首页下方就是学习路径面板本身——同一个去处
    在首屏摆一遍、下面再摆一遍没有意义，而且那 47px 是从学习路径那里
    借来的（首页要做成正好一屏）。
    """
    content = _read(HOME_CONTENT)

    assert "home-hero__start" not in content, (
        "首屏那块「从这里开始」又回来了 —— 入口在下面的学习路径面板里"
    )
    for css_path in (TECH_CSS, MY_CSS):
        css = _strip_css_comments(_read(css_path))
        assert "home-hero__start" not in css, (
            "{} 里还留着 .home-hero__start 的样式 —— 用它的那块已经删了".format(
                css_path.name
            )
        )


def test_the_learning_map_link_sits_in_the_title_row():
    """「看完整的学习地图」住在标题行里，不再单独占一行。

    它原来单独占一行（32px）。首页要做成正好一屏，那一行省下来给卡片；
    位置挪到标题行右边——一样好找。
    """
    template = _read(LEARNING_PATH)

    title_row = re.search(
        r"<div class=\"section-title\">(.*?)</div>", template, re.S
    )
    assert title_row, "learning-path.ejs 里找不到标题行"
    row = title_row.group(1)

    assert "learning-path__all-link" in row, (
        "「看完整的学习地图」不在标题行里 —— 它单独占一行，首页要多滚一屏"
    )
    assert "/learning/" in row, "标题行里的链接没有指向 /learning/"

    # 单独占一行的那层外壳已经删掉了：链接外面只有标题行这一个容器。
    assert 'class="learning-path__all"' not in template, (
        "「看完整的学习地图」又套回单独一行了"
    )
    css = _strip_css_comments(_read(TECH_CSS))
    assert ".learning-path__all " not in css and ".learning-path__all{" not in css, (
        "my.css/tech.css 里还留着 .learning-path__all 那层外壳的样式"
    )


# --- 7. 首页放宽、字放大、顶部压短（2026-11-23） -----------------------------


def _decl(block: str, selector: str, prop: str) -> str:
    """从一段 CSS 里取某个选择器的某个属性的值。

    选择器后面必须紧跟 ``{`` —— 所以查 ``.lane-card`` 不会撞上
    ``.lane-card__title``。
    """
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", block, re.S)
    assert m, "tech.css 这段里没有 {}".format(selector)
    d = re.search(re.escape(prop) + r"\s*:\s*([^;]+)", m.group(1))
    assert d, "{} 里没有 {}".format(selector, prop)
    return d.group(1).strip()


def _px(value: str) -> float:
    m = re.search(r"([\d.]+)px", value)
    assert m, "不是一个 px 值：{}".format(value)
    return float(m.group(1))


def test_the_homepage_is_wider_than_the_rest_of_the_site():
    """首页的内容区要比全站宽。

    全站的 ``.container`` 上限是 1125px（``matery.css``）：首页在 1440 屏
    上左右各空 158px、1920 屏上各空 398px —— 边上的空白比中间的内容还
    抢眼（用户原话：「两边空白太多」）。首页单独放宽到 1560px，
    1440 屏上边距收到 43px。

    放宽的规则必须落在 ``body.home-page`` 上 —— 只放宽首页，别把文章页
    也拉宽（文章页的正文宽度是另一回事）。
    """
    block = _home_page_block(_read(TECH_CSS))

    width = _px(_decl(block, "body.home-page .container", "max-width"))
    assert width >= 1400, (
        "首页的内容区还是全站那个窄版（{}px）—— 两边的空白比内容还抢眼".format(width)
    )
    assert width <= 1600, "首页放宽到 {}px 了，太宽了行".format(width)


def test_the_learning_path_grid_lines_up_with_the_stats_banner():
    """卡片网格要和统计条贴着同一条边。

    学习路径面板里面还套着一个 ``.container``（卡片网格就在它里面）。
    面板自己已经在 94% 的外层容器里了，里面那层再乘一次 94%，
    卡片会比统计条往里缩 40px —— 一页里两排东西左边对不齐。
    里面这层回到 100%，卡片网格自己的 16px 内边距就是面板的留白。
    """
    block = _home_page_block(_read(TECH_CSS))

    value = _decl(block, "body.home-page .learning-path > .container", "width")
    assert value == "100%", (
        "面板里面那层容器不是 100% —— 卡片网格会比统计条往里缩一块"
    )


def test_the_homepage_type_is_big_enough_to_read():
    """卡片和统计条上的字不能是小字。

    用户原话：「中间的内容太小了」，后来又追了一句「学习路径的文字可以再
    大一些」。首页的卡片标题 18px、简介 15px、「进入系列」13px（2026-12-10
    起替代退役的阶段角标 13.5px 档），统计数字 22px，段落标题 24px。

    这里守的是**下限**：再往小压，首页就回到「看不清」的状态了。
    """
    block = _home_page_block(_read(TECH_CSS))

    floors = [
        ("body.home-page .lane-card__title", 18),
        ("body.home-page .lane-card__desc", 15),
        ("body.home-page .lane-card__more", 13),
        ("body.home-page .stat-num", 22),
        ("body.home-page .learning-path .section-title h2", 24),
    ]
    for selector, floor in floors:
        size = _px(_decl(block, selector, "font-size"))
        assert size >= floor, (
            "{} 只有 {}px —— 太小了（至少 {}px）".format(selector, size, floor)
        )


def test_the_top_of_the_homepage_is_compressed():
    """统计条上下的留白：宽屏给固定导航让位，矮屏继续收紧。

    用户原话：「顶部也太长」—— 原契约是统一 ≤8px。2026-12-10 重钉
    （5a1c4ad8 之后）：桌面端导航**固定悬浮**，统计条从导航后方起排的
    话数字行整个被盖住 —— 宽屏的顶部留白改成导航避让的 72px，这是
    有意的取舍，不再往 8px 压；矮屏（视口 <800px）一屏预算更紧，
    4px 的收紧照旧；统计条**下面**的留白 ≤8px 也照旧。

    两条留白按「文件里最后一条同查询规则生效」的级联口径钉 —— 谁在
    同查询块里再加一条 padding-top，守卫盯的是**实际生效**的那条。
    """
    css = _strip_css_comments(_read(TECH_CSS))

    def _effective_padding_top(query: str) -> float:
        """同查询块里最后一条 ``.home-stats`` padding-top（级联生效值）。"""
        values = []
        for q, block in _media_blocks(css):
            if q == query:
                m = re.search(
                    r"body\.home-page \.home-stats\s*\{[^}]*?"
                    r"padding-top:\s*([\d.]+)px", block, re.S)
                if m:
                    values.append(float(m.group(1)))
        assert values, "查询 {} 里没有 .home-stats 的 padding-top".format(query)
        return values[-1]

    wide = _effective_padding_top("(min-width: 993px)")
    assert 56 <= wide <= 96, (
        "宽屏顶部留白 {}px —— 要给固定导航让位（约 72px），别回到贴着顶".format(wide)
    )

    short = _effective_padding_top("(min-width: 993px) and (max-height: 800px)")
    assert short <= 8, (
        "矮屏顶部留白 {}px —— 一屏预算在矮屏上更紧，别放宽".format(short)
    )

    block = _home_page_block(css)
    margin = _decl(block, "body.home-page .stats-banner", "margin")
    bottom = _px(margin.split()[-1])
    assert bottom <= 8, "统计条下面的留白还是 {}px —— 顶部太长".format(bottom)
