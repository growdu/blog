"""阅读榜页（/rank/）与阅读量快照（data/view-counts.json）的契约。

**为什么要有这条测试**
--------------------
阅读榜是三个粒度的热度各排一条（文章 / 合集 / 系列），前 30 名直出、
其余折叠。它的数据**不在构建期联网查**——vercount 按 IP 限流
80 次/分钟，全站九百多个地址查一遍要十几分钟，塞进部署构建里每次
push 都慢一截还可能撞限。所以拆成两半：定时工作流
（``reading-rank.yml``）每天查一次全量、把快照提交进仓库；构建链上的
``build`` 子命令读快照离线直出页面。

两半**各自静默失灵都是绿的**：快照工作流没跑，页面就停在旧数据；
快照口径写错，排名悄悄变成另一本账。这条测试把接线与口径钉住。

**这里守的是六件事**：

1. **构建链接线**：``build`` 挂进了 ``npm run sync``，CI 工作流两个
   build job 也各有一份，且都在 ``hexo generate`` 之前（页面要进产物）——
   缺一边就是 2026-12-11「npm 有 CI 没有」的空页事故的形状；
2. **快照工作流接线**：``refresh`` 由定时工作流跑，快照变了要 commit、
   并手动 dispatch 部署——GITHUB_TOKEN 的 push 不触发别的 workflow
   （GitHub 防递归），workflow_dispatch 是文档里写明的例外，
   这一步断了，快照天天更新、榜单却永远停在上一版；
3. **refresh 在干净检出上能活**：CI 上没有 ``source/_posts/``，
   语料收集不能因此炸——2026-12-19/20 两晚定时刷新秒败就败在
   corpus 交叉验证对着一副空产物；
4. **口径钉死**：计数正本是主站 growdu.cn（镜像站是另一本账，不混记）、
   读接口必须走只读 GET（POST 会把线上计数打多）、每榜直出上限 30；
5. **菜单入口**：顶部菜单有「阅读榜」；
6. **渲染契约**（离线、纯函数）：页面走 learning 版式且带 ``crumb_home``、
   三个榜的标题各就各位且榜序是 文章 → 合集 → 系列、三榜并排成三栏
   且整页宽（2026-12-20）、折叠块只在超过 30 条时出现且序号接续、
   标题过 ``html.escape``、没登记过的路径按 0 算。

放在根级 ``tests/``，随 ``site-guard.yml`` 进 CI。
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
TOOLS = REPO / "tools"
PKG = REPO / "package.json"
WORKFLOW = REPO / ".github" / "workflows" / "deploy-site.yml"
REFRESH_WORKFLOW = REPO / ".github" / "workflows" / "reading-rank.yml"
MENU = REPO / "_config.matery.yml"
SNAPSHOT = REPO / "data" / "view-counts.json"
RANK_TOOL = TOOLS / "build-reading-rank.py"

PRIMARY_BASE_URL = "https://growdu.cn"
TOP_LIMIT = 30


def _read(path: Path) -> str:
    assert path.is_file(), "找不到 {}".format(path)
    return path.read_text(encoding="utf-8")


def _load_tool():
    spec = importlib.util.spec_from_file_location("build_reading_rank",
                                                  RANK_TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- 1. 构建链接线 --------------------------------------------------------------


def test_the_rank_build_is_wired_into_sync_and_ci():
    """两站同用离线快照，生成时必须已有系列页。"""
    sync = json.loads(_read(PKG))["scripts"]["sync"]
    assert sync.index("tools/build-knowledge.py pages") < sync.index("tools/build-reading-rank.py build")
    assert "tools/build-reading-rank.py refresh" not in sync
    assert "run: npm run build:public" in _read(WORKFLOW)


# --- 2. 快照工作流接线 ----------------------------------------------------------


def test_the_refresh_workflow_refreshes_commits_and_triggers_deploy():
    """定时工作流要能自成闭环：刷新 → 有变才提交 → dispatch 部署。"""
    text = _read(REFRESH_WORKFLOW)
    assert "tools/build-reading-rank.py refresh" in text, (
        "定时工作流没有跑 refresh —— 快照没人刷新，榜单停在初始版本")
    assert "schedule:" in text and "workflow_dispatch:" in text, (
        "refresh 工作流要能定时跑、也要能手动跑（查一轮要十几分钟，"
        "调试时全靠手动触发）")
    assert "timeout-minutes:" in text, (
        "refresh job 没有 timeout —— 挂死的 job 会占住并发组"
        "（hexo.yml 2026-11-13 冻站的同一形状）")
    assert "git diff --quiet" in text, (
        "快照没变也要 commit 的话，每次都是一场没意义的部署")
    assert "gh workflow run hexo.yml" in text, (
        "GITHUB_TOKEN 的 push 不触发别的 workflow（防递归），"
        "快照提交后必须手动 dispatch 部署，否则榜单永远停在上一版")
    assert "permissions" in text and "contents: write" in text, (
        "refresh job 没有 contents: write —— commit 推不出去")


# --- 3. refresh 在干净检出上能活 -------------------------------------------------


def test_refresh_collects_corpus_without_build_products(tmp_path, monkeypatch):
    """CI 干净检出没有 ``source/_posts/`` —— refresh 的语料收集不能炸。

    2026-12-19/20 两晚定时刷新 16 秒即败：``collect_from_sources()``
    里的 corpus 交叉验证对着一副空产物，把 700 多篇全判成
    「没进产物」然后报错。干净检出的语料收集必须走通。
    """
    tool = _load_tool()
    monkeypatch.setattr(tool, "POSTS_DIR", tmp_path / "posts")  # 不存在
    paths = tool.collect_from_sources()
    assert paths, "干净检出的语料收集一条路径都没拿到"
    assert all(p.startswith("/") for p in paths), (
        "快照键必须是主站路径（/ 开头、挂载点为空）")


# --- 4. 口径 --------------------------------------------------------------------


def test_the_counting_scope_is_pinned():
    """计数正本、只读接口、直出上限，三个数都在工具里钉死。"""
    src = _read(RANK_TOOL)
    assert 'PRIMARY_BASE_URL = "https://growdu.cn"' in src, (
        "计数正本必须是主站 growdu.cn —— 镜像站（growdu.github.io/blog）"
        "在 vercount 是另一本账，混记两本就说不清口径了")
    assert "events.vercount.one/api/v2/log" in src, (
        "读数端点不对 —— 这是不蒜子兼容脚本实际打的那一个")
    assert "def _fetch_page_pv" in src and "urlopen" in src, (
        "取数实现不见了")
    request_line = re.search(
        r"urllib\.request\.Request\(api, headers=headers\)", src)
    assert request_line, (
        "Request 不带 data 参数（GET）才是只读；POST 会把线上计数打多")
    tool = _load_tool()
    assert tool.TOP_LIMIT == 30, (
        "每榜直出上限是 30 —— 改它要连着 test 的折叠断言一起改")
    assert tool.PRIMARY_BASE_URL == PRIMARY_BASE_URL


# --- 5. 入口 --------------------------------------------------------------------


def test_the_rank_page_has_a_stable_menu_entry():
    menu = _read(MENU)
    assert re.search(r"阅读榜:\s*\n\s*url:\s*/rank/", menu), (
        "菜单里没有「阅读榜」入口 —— 排行榜没有常驻路径就是没人看见")


# --- 6. 渲染契约（纯函数，离线） --------------------------------------------------


def _rows(n, base=100):
    return [{"title": "第%d篇" % i, "path": "/p/%d/" % i, "views": base - i}
            for i in range(n)]


def test_the_page_uses_learning_layout_with_home_crumb():
    tool = _load_tool()
    page = tool.render_page({"合集阅读榜": _rows(1)}, "2026-12-18T13:00:00+00:00")
    assert "layout: learning" in page, (
        "生成的页面没有写 layout: learning —— 页面会用错版式")
    assert "crumb_home: true" in page, (
        "生成的页面没有写 crumb_home —— 面包屑会出现「首页 / 首页」")
    # 快照时间必须出现在页面上。措辞可以改（2026-12-24 起是「更新于 …（北京时间）」），
    # 但格式化后的时刻本身不能丢 —— 读者靠它分辨这是今天的榜还是上个月的。
    stamp = tool._format_snapshot_time("2026-12-18T13:00:00+00:00")
    assert stamp and stamp in page, (
        "页面没有标注快照时间 {} —— 读者分不清这是今天的榜还是上个月的".format(stamp))


def test_the_three_sections_come_out_in_order():
    """机器键要翻译成中文标题，且榜序是 文章 → 合集 → 系列。

    条目的组装顺序是 collections → series → articles（collect_from_products
    的字典序），页面榜序与之解耦——这里特意按组装顺序传字典，钉住「渲染
    时重排」这件事本身。
    """
    tool = _load_tool()
    page = tool.render_page(
        {"collections": _rows(2), "series": _rows(2),
         "articles": _rows(2)},
        "2026-12-18T13:00:00+00:00")
    at = [page.find(h) for h in ("文章阅读榜", "合集阅读榜", "系列阅读榜")]
    assert -1 not in at, "三个榜缺了其中一个（或键没翻译成中文标题）：%s" % at
    assert at == sorted(at), "三个榜的顺序应该是 文章 → 合集 → 系列"
    assert "## collections" not in page, (
        "页面标题露出了机器键 —— 读者看到的是「文章阅读榜」")


def test_the_three_boards_sit_side_by_side_on_a_full_width_page():
    """三榜并排、整页宽（2026-12-20）——这条链有四处，缺一就塌回单栏。

    1. 页面 front matter 申报 ``container_class``；
    2. learning.ejs 有 ``page.container_class`` 这个 escape hatch（没有它
       申报就是空话，容器还是 1080px）；
    3. tech.css 有整页宽容器与 ``.rank-boards`` 网格（含窄屏单栏兜底）；
    4. 页面上三榜各占一个 ``rank-board`` 栏、装进同一个 ``rank-boards``
       网格，且榜序在网格里依然成立。

    顺带钉住 markdown 的坑：榜题必须是真 ``<h2>`` —— raw HTML 块内
    ``##`` 不会被解析，写 ``## 文章阅读榜`` 会原样漏到页面上。
    """
    tool = _load_tool()
    page = tool.render_page(
        {"collections": _rows(2), "series": _rows(2),
         "articles": _rows(2)},
        "2026-12-18T13:00:00+00:00")
    assert "container_class: rank-page__container" in page, (
        "页面没有申报容器类 —— 三栏网格被关在 1080px 容器里")

    theme = _read(REPO / "themes" / "matery" / "layout" / "learning.ejs")
    assert "page.container_class" in theme, (
        "learning 版式没有 container_class 这个 escape hatch —— "
        "页面申报了也没人接")

    css = _read(REPO / "themes" / "matery" / "source" / "css" / "tech.css")
    for needle in (".learning-page__container.rank-page__container",
                   ".rank-boards", "grid-template-columns"):
        assert needle in css, "tech.css 缺三栏版式的关键规则：%s" % needle
    assert re.search(r"@media[^{]*\{[^}]*\.rank-boards", css, re.S), (
        "三栏没有窄屏兜底 —— 手机上三栏会挤成一团")
    views_rule = re.search(r"\.rank-row__views\s*\{[^}]*\}", css)
    assert views_rule and "float" not in views_rule.group(0), (
        "次数右对齐不能走 float —— 标题一行放不下时 float 会叠进"
        "下一行渲染出「8 次8 次」重影（2026-12-20），要靠行内 flex")
    flex_rule = re.search(r"\.rank-row\s*\{[^}]*\}", css)
    assert flex_rule and "flex" in flex_rule.group(0), (
        "次数右对齐的 flex 要打在 .rank-row 格子层 —— 打在 li 上会被"
        " #articleContent ol li 的 id 级 display: list-item 压掉，"
        "压动了还会吃掉 ol 编号")

    assert '<div class="rank-boards">' in page, "三个榜没装进网格"
    assert page.count('<div class="rank-board">') == 3, (
        "网格里的栏数不对 —— 三榜该各占一栏")
    at = [page.find('<h2>%s</h2>' % h)
          for h in ("文章阅读榜", "合集阅读榜", "系列阅读榜")]
    assert -1 not in at, "榜题没渲染成 <h2> —— raw HTML 块内 ## 不会被解析"
    assert at == sorted(at), "网格里的榜序还是该是 文章 → 合集 → 系列"
    assert "## 文章阅读榜" not in page, "榜题露出了 markdown 原文"


def test_the_fold_only_appears_past_the_top_limit():
    tool = _load_tool()
    within = tool.render_section(_rows(TOP_LIMIT))
    assert "<details" not in within, (
        "不超过 30 条也出了折叠块 —— 合集只有二十来个，不该有「展开」")

    over = tool.render_section(_rows(TOP_LIMIT + 5))
    assert "展开其余 5 条" in over, "折叠条数算错"
    assert 'start="31"' in over, (
        "折叠块的序号没有接续（该从 31 起）—— 前后两段会都从 1 数起")


def test_titles_are_html_escaped_and_sorted_by_views():
    tool = _load_tool()
    rows = [
        {"title": "<x> & 正文", "path": "/a/", "views": 3},
        {"title": "正常标题", "path": "/b/", "views": 9},
    ]
    out = tool.render_section(rows)
    assert "&lt;x&gt;" in out, "标题没过 html.escape —— 人写的内容会把页面打花"
    assert "<x>" not in out
    first_link = re.search(
        r'<ol class="rank-list">\n<li><div class="rank-row">'
        r'<div class="rank-row__main"><a href="([^"]+)"', out)
    assert first_link and first_link.group(1) == "/b/", (
        "阅读量高的行该排前面（9 次的在 3 次前面）；行结构也变了 —— "
        "行要是 rank-row 格子层，链接 + 归属包进 rank-row__main")


def test_missing_paths_count_as_zero():
    tool = _load_tool()
    sections = tool.attach_views(
        {"articles": [{"title": "新文章", "path": "/new/", "date": ""}]},
        {"counts": {"/old/": 5}})
    assert sections["articles"][0]["views"] == 0, (
        "快照里没有的路径（新文章）该按 0 算 —— 它们暂时排在榜尾，"
        "第二天刷新就归位")


def test_series_and_collection_counts_are_aggregates():
    """系列 = 目录页 + 该系列全部文章；合集 = 目录页 + 该合集全部系列。

    目录页自己那点次数只说明「有多少人翻到过这一页」，不说明「这一段
    内容有多受欢迎」——所以系列榜与合集榜的次数必须是聚合值。合集
    收的是**系列的聚合值**（系列那一份已含各系列文章），不是把文章
    又加一遍：文章在一条链上只被数一次。
    """
    tool = _load_tool()
    entries = {
        "collections": [
            {"title": "合集", "path": "/learning/c/",
             "series_paths": ["/learning/c/s1/", "/learning/c/s2/"]},
        ],
        "series": [
            {"title": "系列一", "path": "/learning/c/s1/",
             "article_paths": ["/a1/", "/a2/"]},
            {"title": "系列二", "path": "/learning/c/s2/",
             "article_paths": ["/a3/"]},
        ],
        "articles": [
            {"title": "文章一", "path": "/a1/"},
            {"title": "文章二", "path": "/a2/"},
            {"title": "文章三", "path": "/a3/"},
        ],
    }
    sections = tool.attach_views(entries, {"counts": {
        "/learning/c/": 10,      # 合集目录页
        "/learning/c/s1/": 20,   # 系列一目录页
        "/learning/c/s2/": 30,   # 系列二目录页
        "/a1/": 1, "/a2/": 2, "/a3/": 4,
    }})
    assert sections["articles"][0]["views"] == 1, (
        "文章榜是该文章页自己的次数 —— 不叠加")
    assert sections["series"][0]["views"] == 20 + 1 + 2, (
        "系列次数 = 目录页 + 该系列全部文章")
    assert sections["series"][1]["views"] == 30 + 4, (
        "系列次数 = 目录页 + 该系列全部文章")
    assert sections["collections"][0]["views"] == 10 + (20 + 1 + 2) + (30 + 4), (
        "合集次数 = 目录页 + 各系列的聚合值（文章只被数一次）")


def test_the_aggregate_reads_the_addresses_the_snapshot_uses():
    """聚合用的地址 == 快照的键 —— 否则次数会静默变成 0。

    系列榜的次数是「目录页 + 该系列全部文章」的聚合，靠的是**地址**
    （快照的键）。地址一旦漂了——挂载点没剥、展平规则变了、日期换了
    ——文章榜与系列聚合会**同时**变成 0，而两边都是绿的。

    这里走源码树（``docs/``）那条腿：构建产物 ``source/_posts/`` 在 CI
    的干净检出上不存在，只有源码树这条腿能在 CI 上问这个问题。

    钉三件事：
    1. 构建路径用的地址 == ``refresh`` 要查的地址（两半同一套）；
    2. 系列的 article_paths 把每篇文章**恰好**收一次（不重不漏）；
    3. 快照里的每个键榜上都用得上（没有查不到的孤儿键）。
    """
    tool = _load_tool()
    entries = tool.collect_from_docs()

    article_addr = {r["path"] for r in entries["articles"]}
    series_addr = {r["path"] for r in entries["series"]}
    collection_addr = {r["path"] for r in entries["collections"]}

    # 1. 两半同一套地址
    refresh = set(tool.collect_from_sources())
    assert refresh == article_addr | series_addr | collection_addr, (
        "refresh 要查的地址与构建路径用的地址不是同一套 —— 快照会存下"
        "构建路径查不到的次数（文章榜与聚合会同时变成 0）")

    # 2. 归属不重不漏（用真实地址，不是 rel）
    covered = [p for r in entries["series"] for p in r["article_paths"]]
    assert len(covered) == len(set(covered)), (
        "有文章被两个系列各收了一次 —— 聚合次数会虚高")
    assert set(covered) == article_addr, (
        "系列没盖住全部文章：漏了 %s"
        % sorted(article_addr - set(covered))[:5])

    # 3. 快照的键不许有孤儿（键在榜上用不上 = 这次数被丢掉）
    if SNAPSHOT.is_file():
        counts = json.loads(_read(SNAPSHOT)).get("counts") or {}
        orphans = sorted(set(counts) - article_addr - series_addr
                         - collection_addr)
        assert not orphans, (
            "快照里有 %d 个地址榜上用不上（文章被删/改名后还没等下一轮"
            " refresh，或地址形态漂了）：%s" % (len(orphans), orphans[:5]))


def test_every_page_is_counted_exactly_once():
    """每个页面的次数在榜单里恰好被数一次 —— 聚合的账要平。

    系列 = 目录页 + 该系列全部文章；合集 = 目录页 + 各系列的聚合值。
    全部加起来应当正好等于「榜上用得上的每个页面的次数之和」：少了是
    漏（聚合把某页吞了），多了是重（同一页被数了两遍）。文章榜是
    单页次数，不参与这个和。
    """
    tool = _load_tool()
    if not SNAPSHOT.is_file():
        pytest.skip("data/view-counts.json 还没有 —— 先跑一轮 refresh")
    entries = tool.collect_from_docs()
    snapshot = json.loads(_read(SNAPSHOT))
    sections = tool.attach_views(entries, snapshot)
    counts = snapshot.get("counts") or {}
    used = ({r["path"] for r in entries["articles"]}
            | {r["path"] for r in entries["series"]}
            | {r["path"] for r in entries["collections"]})
    expected = sum(counts.get(p, 0) for p in used)
    actual = sum(r["views"] for r in sections["collections"])
    assert actual == expected, (
        "合集榜的次数加起来是 %d，榜上用得上的页面次数之和是 %d —— "
        "有页面被重数或漏数了" % (actual, expected))


def test_the_mirror_build_reads_the_counts_by_the_main_site_address():
    """镜像构建（root=/blog）的地址要剥成主站口径 —— 快照的键不带前缀。

    快照的键永远是主站路径（挂载点为空）；镜像站的 permalink 自带
    ``/blog`` 前缀，拿它去查快照会一个都查不到 —— 文章榜与系列聚合
    会**同时**变成 0，而且两边都是绿的。
    """
    tool = _load_tool()
    assert tool._snapshot_path("/blog/2026/09/07/x/", "/blog") == \
        "/2026/09/07/x/"
    assert tool._snapshot_path("/2026/09/07/x/", "") == "/2026/09/07/x/"
    # 前缀不在开头就不该乱剥
    assert tool._snapshot_path("/2026/09/07/blog/x/", "/blog") == \
        "/2026/09/07/blog/x/"


def test_every_article_belongs_to_exactly_one_series():
    """一篇文章只落一个系列 —— 聚合才不会被重复计数撑大。

    归属来自 ``build-learning-path`` 的 ``classify()``（规则表是唯一
    真相）：系列之间互斥、子阶段的文章留在父系列里、兜底系列吸收
    「没写专属规则」的文章。三样合起来保证**每篇文章只被一个系列
    收进去**，聚合时不会重复计数。

    语料走 ``docs/``（源码树），不依赖 ``source/_posts/``——干净检出
    上 CI 也能跑这条。
    """
    tool = _load_tool()
    lp = tool.load_learning_path()
    rules = json.loads((REPO / "data" / "learning-path.json")
                       .read_text(encoding="utf-8"))
    posts = lp.docs_corpus()
    tracks, unclassified = lp.classify(posts, rules)
    assert not unclassified, (
        "有 %d 篇文章没归到任何合集 —— 聚合会漏它们的次数"
        % len(unclassified))
    seen = {}
    for t in tracks:
        for s in t["stages"]:
            for p in s["posts"]:
                assert p["rel"] not in seen, (
                    "文章 %s 被两个系列各算了一次（%s 与 %s）—— 聚合次数会虚高"
                    % (p["rel"], seen[p["rel"]], s["id"]))
                seen[p["rel"]] = s["id"]
    assert len(seen) == len(posts), (
        "系列没有盖住全部文章：漏了 %s"
        % sorted({p["rel"] for p in posts} - seen.keys())[:5])


def test_the_snapshot_schema_holds():
    """快照存在时必须可解析、口径正确、计数是整数。

    快照由定时工作流提交；干净检出的 CI 也能跑这条 —— 没有快照时
    跳过（那说明仓库还没接上 refresh，别让守卫替数据源背锅）。
    """
    if not SNAPSHOT.is_file():
        pytest.skip("data/view-counts.json 还没有 —— 先跑一轮 refresh")
    snapshot = json.loads(_read(SNAPSHOT))
    assert snapshot.get("base_url") == PRIMARY_BASE_URL, (
        "快照的 base_url 不是主站 —— 口径漂了")
    counts = snapshot.get("counts")
    assert isinstance(counts, dict) and counts, "快照缺 counts 字典"
    bad = [k for k, v in counts.items()
           if not isinstance(v, int) or not k.startswith("/")]
    assert not bad, "counts 的键必须是 / 开头的路径、值必须是整数：%s" % bad[:3]


def test_observed_intervals_skip_new_urls_and_counter_resets():
    tool = _load_tool()
    old = dict(base_url=PRIMARY_BASE_URL, generated_at='2026-12-27T03:00:00+00:00',
               counts={'/a/': 7, '/b/': 100, '/c/': 1},
               intervals=[dict(start='2026-11-01T03:00:00+00:00')])
    new = dict(base_url=PRIMARY_BASE_URL, generated_at='2026-12-30T02:00:00+00:00',
               counts={'/a/': 10, '/b/': 1, '/c/': 1, '/new/': 80})
    assert tool.recent_changes({}, new) == []
    assert tool.recent_changes(old, new) == [dict(start=old['generated_at'], end=new['generated_at'],
                                                  increases={'/a/': 3}, resets=['/b/'])]


def test_observed_windows_use_real_endpoints_and_exclude_resets(monkeypatch):
    tool = _load_tool()
    articles = [dict(path='/a/', title='A'), dict(path='/b/', title='B')]
    end = '2026-12-31T00:00:00+00:00'
    start = '2026-12-24T08:20:00+08:00'
    snapshot = dict(generated_at=end, intervals=[
        dict(start='2026-12-01T00:00:00+00:00', end=start, increases={'/a/':7}, resets=['/b/']),
        dict(start=start, end=end, increases={'/a/':2, '/b/':4, '/learning/':99}, resets=[])])
    week = tool.observed_window(articles, snapshot, 7)
    assert [row['views'] for row in week[1]] == [4, 2]
    assert tool.observed_window(articles, snapshot, 30)[1] == [dict(articles[0], views=9)]
    monkeypatch.setattr(tool, '_rooted_path', lambda path: '/blog' + path)
    assert 'href="/blog/b/"' in '\n'.join(tool.recent_boards(articles, snapshot))
    snapshot['intervals'][0]['end'] = '2026-12-20T00:00:00+00:00'
    assert tool.observed_window(articles, snapshot, 30) is None
    snapshot['intervals'] = []
    assert '暂不排名' in '\n'.join(tool.recent_boards(articles, snapshot))
