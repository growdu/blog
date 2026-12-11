"""首页顶上的两个访问量格子：读 GoatCounter 快照、只出现一次、摆在一行里。

**背景**：「总访问量」「总访问人数」原来只在 footer 里 —— 读者要滚到
最底下才看得到「这站有多少人看过」。2026-11-20 它们被搬到了首页最上面
的统计条里，跟「N 篇文章 / 字数 / 站龄」并排。填值的机制换过三代：

1. **不蒜子运行时脚本**（2026-11-20 ~ 2026-12-11）：脚本按固定 id 找元素
   （``busuanzi_value_site_pv`` / ``busuanzi_value_site_uv``）。**不蒜子的
   统计 API 已下线**（脚本文件能下载、计数接口不返回数据），这两格空了
   半年、永远显示占位符 —— 2026-12-11 整体退役。
2. **GoatCounter 构建期快照**（现状）：``data/view-counts.json`` 里新增
   ``site`` 段（``site.pv`` = 全部路径 PV 累加，精确；``site.uv`` = 按日
   访客数累加，跨天同访客会重复计的近似值），由 ``tools/fetch-view-counts.py``
   抓取（手动触发 Refresh view counts 工作流），构建期写死进页面。
   没抓过快照时显示占位符「—」，不编数字。

**这里守的是四件事**：

1. 两个格子确实在统计条里（不在别的段落里），且排在学习路径之前；
2. 两格的数据源是快照（``site.data['view-counts']``），页面上不再有任何
   不蒜子的 id 和死脚本；
3. CSS 那边统计条是**五列** —— 少一列的话五张卡会挤成两行，首页那个
   「正好一屏」的版面就被顶破了。``my.css`` 里的那段是
   ``patch-theme.py`` 注入的，两边得一致。
4. 构建产物里两格确实落在统计条上、且各只有一个数据出口。

放在根级 ``tests/``，随 ``site-guard.yml`` 进 CI。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
THEME = REPO / "themes" / "matery"
LAYOUT = THEME / "layout"
PARTIAL = LAYOUT / "_partial"

HOME_CONTENT = PARTIAL / "home-content.ejs"
FOOTER = PARTIAL / "footer.ejs"
MY_CSS = THEME / "source" / "css" / "my.css"
PATCH_THEME = REPO / "tools" / "patch-theme.py"

#: 快照里的站点总数键（view-counts.json 的 ``site`` 段）。
SITE_PV_EXPR = "_vcSite && _vcSite.pv"
SITE_UV_EXPR = "_vcSite && _vcSite.uv"


def _read(path: Path) -> str:
    assert path.is_file(), "找不到 {}".format(path)
    return path.read_text(encoding="utf-8")


def _strip_comments(text: str) -> str:
    """去掉 ``<%# ... %>`` 注释与 ``/* ... */`` CSS 注释。"""
    text = re.sub(r"<%#.*?%>", "", text, flags=re.S)
    return re.sub(r"/\*.*?\*/", "", text, flags=re.S)


# --- 1. 两个格子在统计条里 --------------------------------------------------


def test_the_counters_sit_in_the_stats_banner():
    """两个访问量格子是统计条的一部分。

    它们得跟「篇文章 / 总字数 / 天持续更新」并排摆在最上面 —— 摆在
    别的段落里（比如塞进学习路径），就又变成「要往下翻才看得到」。
    """
    content = _read(HOME_CONTENT)

    banner_at = content.find('<div class="stats-banner">')
    assert banner_at != -1, "home-content.ejs 里没有 stats-banner"

    banner_end = content.find("</section>", banner_at)
    assert banner_end != -1, "stats-banner 的结构变了？"

    banner = content[banner_at:banner_end]
    assert SITE_PV_EXPR in banner, "总访问量不在统计条里（没读快照的 site.pv）"
    assert SITE_UV_EXPR in banner, "总访问人数不在统计条里（没读快照的 site.uv）"


def test_the_counters_come_before_the_learning_path():
    """两个格子排在学习路径之前 —— 统计条整体在最上面。"""
    content = _read(HOME_CONTENT)

    pv_at = content.find("_fmtN(" + SITE_PV_EXPR + ")")
    uv_at = content.find("_fmtN(" + SITE_UV_EXPR + ")")
    learning_at = content.find("partial('_partial/learning-path')")

    assert pv_at != -1 and uv_at != -1, "统计条里少了访问量格子"
    assert learning_at != -1, "home-content.ejs 里没有渲染学习路径"
    assert pv_at < learning_at and uv_at < learning_at, (
        "访问量格子要排在学习路径之前"
    )


def test_the_counters_read_the_view_counts_snapshot():
    """两格的数据源是 ``site.data['view-counts']`` 的 ``site`` 段。

    快照由 ``tools/fetch-view-counts.py`` 从 GoatCounter 抓取（手动触发
    Refresh view counts 工作流）；没抓过快照时显示「—」，不编数字。
    """
    content = _read(HOME_CONTENT)

    assert "site.data['view-counts']" in content, (
        "统计卡没有读 view-counts 快照 —— 数据源不对")
    assert "site.pv" in content and "site.uv" in content, (
        "统计卡没有读快照的 site.pv / site.uv")
    assert "busuanzi_value" not in content, (
        "统计卡还留着不蒜子的 id —— 那套统计 API 已经下线，id 永远填不上")


def test_the_counters_carry_the_site_wide_labels():
    """两个格子的标签是「总访问量」「总访问人数」。

    标签读的是站点自己的 i18n（``siteTotalVisits`` /
    ``siteTotalVisitors``），不是模板里硬编码的中文 —— 换语言时
    footer 和首页说的是同一句话。
    """
    content = _read(HOME_CONTENT)

    assert "__('siteTotalVisits')" in content, "总访问量的标签没读 i18n"
    assert "__('siteTotalVisitors')" in content, "总访问人数的标签没读 i18n"


# --- 2. 死掉的计数器整个清场 ------------------------------------------------


def test_the_footer_no_longer_renders_the_dead_counters():
    """footer 里不再有不蒜子的计数格子和死脚本。

    不蒜子的统计 API 下线后，footer 里那两格在任何页面都填不上 ——
    与其留两行「总访问量：」的空壳，不如整个移除（2026-12-11）；
    真实计数迁到 GoatCounter（采集脚本保留）+ 构建期快照（展示来源）。
    """
    footer = _strip_comments(_read(FOOTER))

    assert "busuanzi_value" not in footer, (
        "footer 里还有不蒜子的计数 id —— 永远填不上，是死 UI")
    assert "busuanzi.pure.mini.js" not in footer, (
        "footer 还在加载不蒜子的脚本 —— 计数 API 已下线，这是个死请求")
    assert "showSiteCounters" not in footer, (
        "footer 里还留着「首页跳过计数」的旧开关 —— 计数格整个移除后"
        "它没有存在的意义")


def test_the_built_pages_have_no_busuanzi_counters():
    """构建产物里，首页与文章页都不再有 busuanzi 的 id 和脚本。

    对着 ``public/`` 查，不是对着模板查：模板对了、产物没对，
    中间隔着的正是 sync-hexo 和 patch-theme 那两步。
    """
    for built in (REPO / "public" / "index.html",
                  REPO / "public" / "about" / "index.html"):
        if not built.is_file():
            import pytest

            pytest.skip("还没构建（{} 不存在）".format(built))

        html = built.read_text(encoding="utf-8")

        assert "busuanzi_value" not in html, (
            "{} 里还有不蒜子的计数 id —— 死掉的计数器没清干净".format(built))
        assert "busuanzi.pure.mini.js" not in html, (
            "{} 还在加载不蒜子的脚本 —— 计数 API 已下线".format(built))


def test_the_homepage_still_has_two_counter_cards():
    """构建产物里，统计条上那两张计数卡还在（值可以是「—」占位符）。

    移除的是死掉的填数机制，不是卡片本身 —— 卡片读快照，快照抓过之后
    就有真数字。
    """
    built = REPO / "public" / "index.html"
    if not built.is_file():
        import pytest

        pytest.skip("还没构建（public/index.html 不存在）")

    html = built.read_text(encoding="utf-8")

    banner_at = html.find('class="stats-banner"')
    assert banner_at != -1, "构建产物里没有 stats-banner"
    banner_end = html.find("</section>", banner_at)

    banner = html[banner_at:banner_end]
    assert banner.count('class="stat-card') == 5, (
        "统计条里是 {} 格 —— 应该是 5 格".format(banner.count('class="stat-card'))
    )
    assert banner.count('stat-card--counter') == 2, (
        "统计条里的计数卡是 {} 张 —— 应该是 2 张（总访问量 / 总访问人数）".format(
            banner.count("stat-card--counter")
        )
    )


# --- 3. 统计条是五列，而且**永远**是五列 -----------------------------------


def test_the_stats_banner_has_five_columns():
    """统计条是五列 —— 五张卡排一行。

    少一列的话五张卡会挤成两行，首页那个「正好一屏」的版面就被顶破了。
    """
    css = _strip_comments(_read(MY_CSS))

    m = re.search(
        r"\.stats-banner\s*\{[^}]*grid-template-columns:\s*repeat\(\s*(\d+)\s*,",
        css,
    )
    assert m, "my.css 里读不出统计条的列数"
    assert int(m.group(1)) == 5, (
        "统计条是 {} 列 —— 应该是 5 列（文章 / 字数 / 天数 / 访问量 / 访问人数）".format(
            m.group(1)
        )
    )


def test_the_stats_banner_is_never_allowed_to_wrap_into_two_rows():
    """统计条**任何宽度下都是一行**。

    2026-11-20：≤992px 那条媒体查询把列数改成了 3，五个格子于是排成
    「3 + 2」两排 —— 访客看到的是一条断成两截的统计带。窄屏上靠缩小
    字号来放下，而不是让它折行。

    所以：``.stats-banner`` 上所有 ``grid-template-columns`` 都得是 5 列，
    媒体查询里也不许再出现别的列数。
    """
    css = _strip_comments(_read(MY_CSS))

    counts = re.findall(
        r"\.stats-banner\s*\{[^}]*grid-template-columns:\s*repeat\(\s*(\d+)\s*,",
        css,
    )
    assert counts, "my.css 里读不出统计条的列数"
    for count in counts:
        assert int(count) == 5, (
            "统计条在某处被改成了 {} 列 —— 五个格子会排成两排".format(count)
        )

    # 也不许用别的方式改列数（比如 grid-template-columns: 1fr 那种写法）
    other = re.findall(
        r"\.stats-banner\s*\{[^}]*grid-template-columns:(?!\s*repeat\()", css
    )
    assert not other, "my.css 里还有别的 grid-template-columns 写法 —— 统计条会折行"


def test_the_patcher_and_the_stylesheet_agree_on_the_column_count():
    """``my.css`` 里那段是 ``patch-theme.py`` 注入的，两边得一致。

    只改 my.css 的话，CI 重新注入（或者哪天主题目录被重新同步）时，
    列数就被改回去了。
    """
    patcher = _read(PATCH_THEME)

    # 先把注入的那段 CSS 抠出来（hc_css = '...'），再在里面找列数
    start = patcher.index("hc_css = '")
    end = patcher.index("\nif os.path.isfile(my_css_path):", start)
    literal = patcher[start:end]

    counts = re.findall(r"grid-template-columns:\s*repeat\(\s*(\d+)\s*,", literal)
    assert counts, "patch-theme.py 里读不出统计条的列数"
    for count in counts:
        assert int(count) == 5, (
            "patch-theme.py 注入的统计条是 {} 列 —— 应该是 5 列".format(count)
        )


def test_the_homepage_renders_five_stat_cards():
    """构建产物里，统计条是五格。

    五格都在一行上 —— DOM 里的格子数对了，CSS 再排成两排就还是不对；
    CSS 那条由 ``test_the_stats_banner_is_never_allowed_to_wrap_into_two_rows``
    守着。
    """
    built = REPO / "public" / "index.html"
    if not built.is_file():
        import pytest

        pytest.skip("还没构建（public/index.html 不存在）")

    html = built.read_text(encoding="utf-8")

    banner_at = html.find('class="stats-banner"')
    assert banner_at != -1, "构建产物里没有 stats-banner"
    banner_end = html.find("</section>", banner_at)

    banner = html[banner_at:banner_end]
    assert banner.count('class="stat-card') == 5, (
        "统计条里是 {} 格 —— 应该是 5 格".format(banner.count('class="stat-card'))
    )
