"""首页的两项站点统计使用不蒜子，并与文章数等统计摆在一行里。

**背景**：「总访问量」「总访问人数」原来只在 footer 里 —— 读者要滚到
最底下才看得到「这站有多少人看过」。2026-11-20 它们被搬到了首页最上面
的统计条里，跟「N 篇文章 / 字数 / 站龄」并排。站点访问量由 Vercount
（``cn.vercount.one/js``，协议兼容不蒜子的 ID 约定）运行时填充，使用
``busuanzi_value_site_pv`` / ``busuanzi_value_site_uv`` 固定 ID；文章页
阅读量使用 ``busuanzi_value_page_pv``。

**这里守的是四件事**：

1. 两个格子确实在统计条里（不在别的段落里），且排在学习路径之前；
2. 两格使用不蒜子的站点 PV/UV 固定 ID，文章阅读量使用页面 PV 固定 ID；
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

SITE_PV_EXPR = "busuanzi_value_site_pv"
SITE_UV_EXPR = "busuanzi_value_site_uv"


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
    assert SITE_PV_EXPR in banner, "总访问量缺少 Busuanzi PV ID"
    assert SITE_UV_EXPR in banner, "总访问人数缺少 Busuanzi UV ID"


def test_the_counters_come_before_the_learning_path():
    """两个格子排在学习路径之前 —— 统计条整体在最上面。"""
    content = _read(HOME_CONTENT)

    pv_at = content.find(SITE_PV_EXPR)
    uv_at = content.find(SITE_UV_EXPR)
    learning_at = content.find("partial('_partial/learning-path')")

    assert pv_at != -1 and uv_at != -1, "统计条里少了访问量格子"
    assert learning_at != -1, "home-content.ejs 里没有渲染学习路径"
    assert pv_at < learning_at and uv_at < learning_at, (
        "访问量格子要排在学习路径之前"
    )


def test_the_counters_use_busuanzi_site_ids():
    """首页两格暴露不蒜子要求的站点 PV 和 UV 固定 ID。"""
    content = _read(HOME_CONTENT)
    assert SITE_PV_EXPR in content
    assert SITE_UV_EXPR in content


def test_article_views_use_busuanzi_page_id():
    """阅读量显示位使用页面 PV 固定 ID —— learning 版式行尾是现役位。

    2026-12-12：learning.ejs 面包屑行尾恢复了文章级阅读量（版式做薄时
    它跟着 post-info 一起被砍掉了）。post-detail.ejs 是常规文章版式的
    显示位，当前没有页面走它，模板仍在。
    """
    detail = _read(PARTIAL / "post-detail.ejs")
    assert "busuanzi_value_page_pv" in detail

    learning = _read(LAYOUT / "learning.ejs")
    assert "busuanzi_value_page_pv" in learning
    # 与站点配置同门：开关关掉时显示位跟着消失，不留死元素。
    assert "postInfo.readCount" in learning
    assert "siteCounter.enable" in learning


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


def test_the_footer_loads_vercount_only():
    """页脚只加载 Vercount 这一个计数脚本，恰好一次。

    2026-12-12 起的策略：不蒜子数据端点由 502 恶化到连接超时，双加载器
    只会让每个访客白等 4 秒宽限期——计数源收敛为 Vercount 单源。原站
    域名（``busuanzi.ibruce.info``）必须保持清场：哪天它复活也不装回，
    两本账同时记就等于计数算两份。GoatCounter 的旧采集代码同样清场。
    """
    footer = _strip_comments(_read(FOOTER))
    assert footer.count("cn.vercount.one/js") == 1
    assert "busuanzi.ibruce.info" not in footer
    assert "busuanzi.pure.mini.js" not in footer
    # 加载器必须有防重载哨兵，幂等注入不重复拉脚本。
    assert "vercount-counter-loaded" in footer
    assert "gc.zgo.at" not in footer
    assert "data-goatcounter" not in footer

    # 预热也得跟上：head 里的 preconnect/dns-prefetch 指向脚本真实主机，
    # 且不蒜子的死域名不许再占一条预热连接。
    head = _read(PARTIAL / "head.ejs")
    assert head.count('href="https://cn.vercount.one"') == 2
    assert "busuanzi.ibruce.info" not in head


def test_the_patcher_copy_of_the_loader_agrees_with_the_footer():
    """patch-theme.py 的注入抄本必须与 footer.ejs 的现役块逐字节一致。

    这份抄本只在主题树缺 ``busuanzi-scripts-injected`` 标记时才会真的
    写下去——仓库主题自带标记，平时注入被跳过，**正因为平时不跑，
    两份抄本漂了也没人发现**；等哪天从干净主题树重建，写进去的就是
    一份过期的计数策略。
    """
    patcher = _read(PATCH_THEME)
    m = re.search(r"stats_block = r\"\"\"(.*?)\"\"\"", patcher, re.S)
    assert m, "patch-theme.py 里没有 stats_block"
    stats = m.group(1)
    footer = _read(FOOTER)
    first_line = stats.splitlines()[0]
    assert first_line in footer, "footer 里没有注入块的起始注释"
    start = footer.index(first_line)
    end = footer.index("<% } %>", start) + len("<% } %>")
    assert stats == footer[start:end], (
        "patch-theme.py 的 stats_block 与 footer.ejs 的计数块漂移了 —— "
        "改计数策略时两份抄本要一起改")


def test_the_built_pages_carry_the_counter_script():
    """构建产物里首页和 about 页都带 Vercount 计数脚本，且不蒜子清场。

    对着 ``public/`` 查，不是对着模板查：模板对了、产物没对，
    中间隔着的正是 sync-hexo 和 patch-theme 那两步。
    """
    for built in (REPO / "public" / "index.html",
                  REPO / "public" / "about" / "index.html"):
        if not built.is_file():
            import pytest

            pytest.skip("还没构建（{} 不存在）".format(built))

        html = built.read_text(encoding="utf-8")

        assert "cn.vercount.one/js" in html
        assert "busuanzi.ibruce.info" not in html
        assert "gc.zgo.at" not in html
        assert "data-goatcounter" not in html


def test_built_learning_docs_carry_the_read_count():
    """构建产物里 learning 文档页带阅读量显示位。

    文章级阅读量挂在 learning.ejs 的面包屑行尾，产物里必须真的有：
    模板对了、产物没对，中间隔着 sync-hexo 和 patch-theme 那两步。
    """
    docs = sorted((REPO / "public" / "learning").glob("*/*/index.html"))
    if not docs:
        import pytest

        pytest.skip("public/learning 下还没有文档级页面")

    for built in docs[:5]:
        html = built.read_text(encoding="utf-8")
        assert "busuanzi_value_page_pv" in html, built.name
        assert "cn.vercount.one/js" in html, built.name


def test_the_homepage_still_has_two_counter_cards():
    """构建产物里，统计条上那两张计数卡还在（值可以是「—」占位符）。

    卡片本身仍在统计条里，由计数脚本（Vercount）填入数值。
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
