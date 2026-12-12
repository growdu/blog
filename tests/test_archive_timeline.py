"""归档时间轴的守卫：日期节点按天收拢，卡片上挂着合集与系列。

**背景**
------
归档页（``/archives/``）是全站唯一按**时间**组织的页面。2026-12-03 之前，
它有两个毛病：

1. **日期圆点每篇文章重复一次。**
   模板对每篇文章都输出一个日期圆点。同一天新增二十来篇时（2026-12-02
   那天一次发了 Ceph L5 四章 + DPDK 十三章 + llm-dev 四章），树上就是一串
   一模一样的「02」圆点 —— **日期节点被复制了 N 遍**，文章淹没在里面。
   现在改成「当天第一篇才出圆点」，跟 year / month 的处理一致。

2. **卡片上没有合集和系列。**
   归档卡片原来只有标题、摘要、日期、作者。同一天里新增二十来篇时它们
   长得一模一样 —— 「这个合集的这篇文章线」在归档上**既看不出来，也点不
   进去**。读者问「归档里怎么没有 Ceph 的文章」，根子在这儿：文章确实在
   树上，但没有一行字告诉读者它是哪个合集的哪一系列。

   现在 ``publish-info`` 那一行多了「合集 › 系列」：合集是链接，指向
   ``/learning/<合集>/``；系列没有独立 URL，只出文字。

**为什么这两条要一起守**
--------------------------------
它们是同一件事的两面：**日期节点是树的主干，合集/系列是树的枝**。
只修主干（圆点收拢）而不补枝（合集/系列），读者仍然认不出文章线；
只补枝而不修主干，卡片会挤在一堆重复圆点里。

**两条守卫**

- 模板层（无条件跑）：``archive.ejs`` 里日期圆点必须在「日期变了才出」的
  分支里；没有合集/系列反查表、或者反查表按系列 id 建键，都算失败 ——
  每个合集都有 L1，只拿系列 id 会把不同合集的 L1 混成同一个。
- 产物层（有构建产物才跑）：归档产物里，**同一天的圆点只能有一个**，
  且每张卡片都要有合集链接。这层要看**整个归档**（第 1 页 + 所有翻页）——
  ``per_page`` 一调，最新的那批文章就被挤到第 2 页去了，只看第 1 页
  会把「文章明明在」误报成「文章不见了」。

放在根级 ``tests/``，随 ``site-guard.yml`` 进 CI（不构建产物也能跑模板层）。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
THEME = REPO / "themes" / "matery"
ARCHIVE_EJS = THEME / "layout" / "archive.ejs"
TECH_CSS = THEME / "source" / "css" / "tech.css"
PUBLIC_ARCHIVE = REPO / "public" / "archives" / "index.html"

# 归档页上「合集 + 系列」标签的标记类名。
TRACK_CLASS = "publish-track"
STAGE_CLASS = "publish-stage"
TRACK_LINK_CLASS = "post-category"
# 这一天没有自己的日期圆点时，block 上挂的类名（用来抵消负边距）。
NO_MARKER_CLASS = "cd-timeline-block--no-marker"


def _read(path: Path) -> str:
    assert path.is_file(), "找不到 {}".format(path)
    return path.read_text(encoding="utf-8")


def _archive_pages():
    """归档的第 1 页 **加上所有翻页**。

    产物层守卫要看**整个**归档，不能只看第 1 页 —— ``per_page`` 一调，
    最新那批文章就被挤到第 2 页去了（2026-12-06 实测：ceph 那 17 篇
    散在第 2、3 页上，第 1 页一篇也没有）。只看第 1 页的守卫会误报
    「归档里没有 Ceph 的文章」，而文章明明在。

    返回按页序排好的产物路径列表。
    """
    pages = []
    if PUBLIC_ARCHIVE.is_file():
        pages.append(PUBLIC_ARCHIVE)
    pagedir = PUBLIC_ARCHIVE.parent / "page"
    if pagedir.is_dir():
        for d in sorted(pagedir.iterdir(),
                        key=lambda p: int(p.name) if p.name.isdigit() else 0):
            f = d / "index.html"
            if f.is_file():
                pages.append(f)
    return pages


def _strip_ejs_comments(text: str) -> str:
    """去掉 ``<%# ... %>`` 注释 —— 注释里的示例不算真的用了这些类名。"""
    return re.sub(r"<%#.*?%>", "", text, flags=re.S)


# --- 模板层 ---------------------------------------------------------------


def test_archive_ejs_exists():
    assert ARCHIVE_EJS.is_file(), "归档模板不见了：{}".format(ARCHIVE_EJS)


def test_ejs_compiles():
    """模板必须能编译。

    **为什么这条最要紧**：EJS 注释（``<%# ... %>``）遇到第一个百分号加尖
    括号就闭合。注释里如果**写出了 EJS 标签的字面样例**（比如在解释某个
    坑时举例），那个样例就会把注释提前闭合，后面的尖括号被当成新标签
    开头 —— 模板编译失败。

    失败的样子很隐蔽：归档页**整个渲染成空**（没有 ``<main>``、没有一张
    卡片），但构建过程不报错，exit code 是 0。2026-12-03 踩过一次：
    注释里解释「注释里不能有 EJS 标签」时，示例本身带了标签字面量，
    把自己坑了。
    """
    try:
        import ejs  # type: ignore
    except ImportError:
        import pytest

        pytest.skip("没装 ejs（Node 侧依赖），跳过模板编译检查")

    import subprocess

    r = subprocess.run(
        ["node", "-e",
         "const ejs=require('ejs');"
         "ejs.compile(require('fs').readFileSync(0,'utf8'),{filename:'a.ejs'});"],
        input=ARCHIVE_EJS.read_text(encoding="utf-8"),
        text=True, capture_output=True,
    )
    assert r.returncode == 0, \
        "归档模板编译失败（归档页会整个渲染成空）：\n{}".format(r.stderr.strip())


def test_no_ejs_tags_inside_ejs_comments():
    """EJS 注释里不许出现 EJS 标签的字面样例。

    见 ``test_ejs_compiles`` 的说明：注释里的标签字面量会把注释提前闭合。
    """
    html = _read(ARCHIVE_EJS)
    for m in re.finditer(r"<%#", html):
        start = m.start()
        end = html.find("%>", start)
        assert end != -1, "EJS 注释没有闭合"
        inner = html[start + 3:end]
        line = html[:start].count("\n") + 1
        assert "<%" not in inner, \
            "第 {} 行的 EJS 注释里有标签字面量 —— 注释会提前闭合".format(line)


def test_day_marker_is_conditional():
    """日期圆点必须包在「日期变了才出」的分支里。

    原来是无条件输出（每篇文章一个），同一天新增二十来篇时树上就是一串
    重复的「02」。这里断言那个 ``cd-timeline-img day`` 的 div 落在条件
    分支内。
    """
    html = _strip_ejs_comments(_read(ARCHIVE_EJS))
    # 圆点 div 的位置
    m = re.search(r'<div class="cd-timeline-img day"', html)
    assert m, "归档模板里找不到日期圆点（cd-timeline-img day）"
    pos = m.start()

    # 往前找最近的分支开启，往后找对应的闭合 —— 圆点必须在 `if (...) {` 之内。
    before = html[:pos]
    after = html[pos:]

    assert "if (_hasDayMarker)" in before.split('<%# year.')[-1] or \
        "_hasDayMarker" in before[-400:], \
        "日期圆点不在「_hasDayMarker」条件分支里 —— 同一天会重复出 N 个圆点"

    # 圆点后面要有一个闭合这个分支的标签。
    tail = after[:600]
    assert "<% } %>" in tail, "日期圆点后面没有闭合分支的 <% } %>"


def test_day_marker_count_matches_distinct_days():
    """圆点数必须等于不同日期数，而不是文章数。

    这是「一天一个圆点」在模板层的等价说法：模板里圆点 div 的出现次数
    只能由 ``_hasDayMarker`` 决定一次。
    """
    html = _strip_ejs_comments(_read(ARCHIVE_EJS))
    # 模板里圆点 div 只应该出现一次（循环体内的唯一一处）
    n = len(re.findall(r'<div class="cd-timeline-img day"', html))
    assert n == 1, \
        "归档模板里日期圆点出现了 {} 处 —— 应该在循环体内只写一次，".format(n) + \
        "由 _hasDayMarker 决定出不出"


def test_has_track_lookup_table():
    """模板必须读 learning.json 建「文章 → 合集/系列」反查表。"""
    html = _strip_ejs_comments(_read(ARCHIVE_EJS))
    assert "site.data.learning" in html, \
        "归档模板没读 site.data.learning —— 卡片上没有合集/系列"
    assert "_lpByUrl" in html, "归档模板里没有 _lpByUrl 反查表"


def test_lookup_keyed_by_url_not_stage_id():
    """反查表必须按文章 permalink 建键。

    **为什么**：每个合集都有 L1、L2 —— 系列 id 不全局唯一。只拿系列 id
    建键会把不同合集的 L1 混成同一个，ceph 的「起步与全景」和
    postgresql 的「起步与全景」会串。
    """
    html = _strip_ejs_comments(_read(ARCHIVE_EJS))
    # 反查表的键：p.url（文章 permalink）
    assert re.search(r"_lpByUrl\[p\.url\]", html), \
        "反查表没有按文章 permalink（p.url）建键 —— 系列 id 不全局唯一，会串合集"
    # 值里必须同时带合集 id 和系列 id
    assert re.search(r"trackId:\s*track\.id", html), "反查表的值里没有 trackId"
    assert re.search(r"stageId:\s*stage\.id", html), "反查表的值里没有 stageId"


def test_card_renders_track_and_stage():
    """卡片上要同时有合集（链接）和系列（文字）。"""
    html = _strip_ejs_comments(_read(ARCHIVE_EJS))
    assert TRACK_CLASS in html, "归档卡片上没有 {}".format(TRACK_CLASS)
    assert STAGE_CLASS in html, "归档卡片上没有 {}".format(STAGE_CLASS)
    assert TRACK_LINK_CLASS in html, "归档卡片上的合集不是链接"
    # 系列要出 id 和标题
    assert "_lp.stageId" in html and "_lp.stageTitle" in html, \
        "系列标签没有同时出 id 和标题"


def test_track_link_is_not_double_prefixed():
    """合集链接不能套 url_for(learning.json 里的 track.url)。

    **为什么这条必须单独守**：`learning.json` 里的合集 URL 是
    ``_rooted_path("/learning/<合集>/")`` 生成的 —— **已经带了挂载点前缀**
    （主站 ``/learning/ceph/``，镜像站 ``/blog/learning/ceph/``）。
    再套一层 ``url_for()`` 就成了 ``/blog/blog/learning/ceph/`` —— **404**。

    而且这个 bug **在主站上看不见**：主站 root 是 ``/``，双前缀拼出来
    还是 ``/learning/ceph/``，照常工作。只有镜像站（root 是 ``/blog/``）
    才炸。所以这条断言盯的是「链接自己拼路径再交给 url_for()」，
    跟其他模板（``learning-path.ejs``）的做法一致。
    """
    html = _strip_ejs_comments(_read(ARCHIVE_EJS))
    assert "url_for(_lp.trackUrl)" not in html, \
        "合集链接套了 url_for(learning.json 的 track.url) —— " \
        "那个值已经带了挂载点前缀，镜像站会拼成 /blog/blog/… 全断"
    assert re.search(r"url_for\('/learning/' \+ _lp\.trackId \+ '/'\)", html), \
        "合集链接应该自己拼路径再交给 url_for()"
    # 反查表里不该再留 trackUrl（留着就容易被下一个人用错）
    assert "trackUrl:" not in html, \
        "反查表里还有 trackUrl —— 它带挂载点前缀，容易被误用"


def test_card_has_track_class_for_colouring():
    """卡片要带合集类名，CSS 才能按合集着色。"""
    html = _strip_ejs_comments(_read(ARCHIVE_EJS))
    assert "archive-card--" in html, \
        "卡片上没有 archive-card--<合集> 类 —— 合集标签没法按合集着色"


def test_no_marker_class_applied():
    """没有自己圆点的 block 要加 --no-marker 类。

    圆点是 ``position: absolute`` 挂在竖线上的，卡片靠 ``margin-top: -40px``
    上移去贴住它。圆点没了，卡片不能照样上移 —— 否则同一天的第二篇起，
    卡片会整体悬空 40px。
    """
    html = _strip_ejs_comments(_read(ARCHIVE_EJS))
    assert NO_MARKER_CLASS in html, \
        "模板没给「无圆点」的 block 加 {} 类 —— 卡片会悬空".format(NO_MARKER_CLASS)


def test_css_has_no_marker_rule():
    """CSS 里要有抵消负边距的规则。"""
    css = _read(TECH_CSS)
    assert NO_MARKER_CLASS in css, \
        "tech.css 里没有 {} 的规则".format(NO_MARKER_CLASS)
    assert re.search(
        r"{}\s+\.cd-timeline-content\s*\{{[^}}]*margin-top:\s*0".format(
            re.escape(NO_MARKER_CLASS)),
        css,
    ), "tech.css 里没有把无圆点卡片的 margin-top 归零 —— 卡片会悬空"


def test_css_has_track_colours():
    """归档卡片要有自己的合集配色（跟首页合集卡片共用 --lane-color）。"""
    css = _read(TECH_CSS)
    for track in ("ceph", "postgresql", "dpdk", "llm-dev"):
        assert ".archive-card--{}".format(track) in css, \
            "tech.css 里没有 .archive-card--{} 的配色".format(track)


# --- 产物层（没有构建产物就跳过）----------------------------------------


def test_built_archive_has_one_marker_per_day():
    """产物里同一天的圆点只能有一个。"""
    if not PUBLIC_ARCHIVE.is_file():
        import pytest

        pytest.skip("没有 public/archives/index.html（本地没构建，跳过产物复核）")

    for page in _archive_pages():
        html = _read(page)

        blocks = html.split('<div class="cd-timeline-block')[1:]
        assert blocks, "归档产物 {} 里没有 cd-timeline-block".format(page.name)

        # 每块的日期：卡片上的 publish-date 是最可靠的来源
        days = []
        for b in blocks:
            m = re.search(r'class="publish-date">.*?(\d{4}-\d{2}-\d{2})', b, re.S)
            if m:
                days.append(m.group(1))

        assert days, "产物 {} 里读不出任何 publish-date".format(page.name)
        # 圆点数 == 不同日期数
        markers = len(re.findall(r'cd-timeline-img day', html))
        assert markers == len(set(days)), \
            "产物 {} 里日期圆点有 {} 个，但只有 {} 个不同日期 —— ".format(
                page.name, markers, len(set(days))) + \
            "同一天出了多个圆点"


def test_built_archive_cards_have_track_links():
    """产物里每张有合集的卡片都要有合集链接。"""
    if not PUBLIC_ARCHIVE.is_file():
        import pytest

        pytest.skip("没有 public/archives/index.html（本地没构建，跳过产物复核）")

    seen_cards = 0
    seen_links = 0
    seen_with_track = 0
    for page in _archive_pages():
        html = _read(page)

        cards = re.findall(
            r'<div class="card-content article-content">(.*?)</div>\s*</div>',
            html, re.S)
        assert cards, "归档产物 {} 里读不出卡片内容".format(page.name)
        seen_cards += len(cards)

        with_track = [c for c in cards if TRACK_CLASS in c]
        seen_with_track += len(with_track)

        for c in with_track:
            assert TRACK_LINK_CLASS in c, \
                "{} 的卡片上没有合集链接（{}）".format(page.name, TRACK_CLASS)
            assert STAGE_CLASS in c, \
                "{} 的卡片上没有系列（{}）".format(page.name, TRACK_CLASS)

        # 合集链接必须指向 <挂载点>/learning/<合集>/。
        #
        # **不能写死 /learning/**：镜像站的 root 是 /blog/，链接是
        # /blog/learning/ceph/。所以只看「结尾有没有 /learning/<合集>/」，
        # 前缀是几段都行 —— 前缀本身对不对，由另一条
        # test_built_archive_has_no_double_prefix 管。
        links = re.findall(
            r'<a href="([^"]+)" class="' + TRACK_LINK_CLASS + r'"', html)
        seen_links += len(links)
        for l in links:
            assert "/learning/" in l, "合集链接指错了：{}".format(l)
            assert l.endswith("/"), "合集链接末尾缺斜杠：{}".format(l)

    assert seen_cards, "归档产物里一张卡片都读不出来"
    assert seen_with_track, "产物里没有一张卡片带 {}".format(TRACK_CLASS)
    assert seen_links, "产物里的合集链接不是指向 /learning/<合集>/"


def test_built_archive_has_no_double_prefix():
    """产物里不许有双前缀（``/blog/blog/…``）的站内链接。

    **为什么这条要单独守**：主站的 root 是 ``/``，双前缀拼出来还是
    ``/learning/ceph/`` —— 照常工作，**主站永远看不出这个 bug**。
    只有镜像站（root 是 ``/blog/``）才炸成 ``/blog/blog/learning/ceph/``，
    404。

    这条断言对两种 root 都成立：产物里凡是 ``href`` 以 ``/`` 开头的
    站内链接，都不该出现同一段前缀连着两次。
    """
    if not PUBLIC_ARCHIVE.is_file():
        import pytest

        pytest.skip("没有 public/archives/index.html（本地没构建，跳过产物复核）")

    for page in _archive_pages():
        html = _read(page)

        # 找出所有以 / 开头的 href
        hrefs = re.findall(r'href="(/[^"]*)"', html)
        bad = []
        for h in hrefs:
            parts = h.split("/")
            # /blog/blog/... —— 第二段和第三段相同且非空
            if len(parts) >= 3 and parts[1] and parts[1] == parts[2]:
                bad.append(h)
        assert not bad, \
            "产物 {} 里有双前缀的站内链接：{}".format(
                page.name, sorted(set(bad))[:10])


def test_built_archive_has_ceph_cards():
    """产物里必须有 Ceph 那几章 —— 这是「归档上看得到 Ceph 文章」的直接断言。

    用户报的现象是「归档页没有最近添加的 ceph 的文章」。实测下来文章一直
    在（挂在 12-02 那组里），但卡片没有合集标识，22 篇同日的文章长得一模
    一样，读者认不出来。这条守卫盯的是「在，而且认得出来」。

    **翻页也要看**：归档按 ``per_page`` 分页，最新的那批文章会被挤到
    第 2 页去（2026-12-06 实测：ceph 那 17 篇散在第 2、3 页，第 1 页
    一篇也没有）。只看第 1 页就会误报「归档里没有 Ceph 的文章」。
    """
    if not PUBLIC_ARCHIVE.is_file():
        import pytest

        pytest.skip("没有 public/archives/index.html（本地没构建，跳过产物复核）")

    pages = _archive_pages()
    hit = []
    for page in pages:
        html = _read(page)
        if "source-tracks/ceph" not in html:
            continue
        # Ceph 的卡片要带合集链接，且链到 <挂载点>/learning/ceph/
        ceph_cards = re.findall(
            r'<div class="card-content article-content">(.*?)</div>\s*</div>',
            html, re.S)
        ceph_with_link = [c for c in ceph_cards if "/learning/ceph/" in c]
        hit.append((page, len(ceph_with_link)))

    assert hit, \
        "归档产物里没有 Ceph 的文章（第 1 页到第 {} 页都翻过了）".format(len(pages))
    with_link = [(p, n) for p, n in hit if n]
    assert with_link, \
        "归档里 Ceph 的卡片没有链到 /learning/ceph/ —— 认不出文章线"
