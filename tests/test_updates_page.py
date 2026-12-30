"""「最近更新」页（/updates/）与首页更新条的契约。

留存优化方案（``design/网站用户留存优化方案.md`` §5.4 / §6 阶段A，
2026-12-15 落地）：读者回访需要一个「最近有什么新东西」的入口。
主线历史记录更新，sync 固化的日期决定原文链接，台账补充说明、排除误报。
生成器产出 ``/updates/`` 页与 ``source/_data/updates.json``。

**这里守的是五件事**：

1. **台账 schema 与可解析性**：日期是 YYYY-MM-DD、url 是站内根路径、
   指得到的文章真实存在 —— 用 ``docs_corpus()`` 在**没有构建产物**
   的地方校验（CI 的 site-guard 不构建，这一步必须在干净检出上也能跑）；
2. **sync 链接线**：``build-updates.py`` 挂进了 ``npm run sync``，
   CI 工作流两个 build job 也各有一份（缺一边就是 2026-12-11
   「npm 有 CI 没有」的空页事故）；
3. **首页更新条接线**：partial 读 ``site.data.updates``、只在首页第一页
   渲染、挂进 ``home-content.ejs``（习惯条与学习路径之间）、
   不带 data-aos（一屏版式的老规矩）；
4. **一屏预算**：tech.css 给更新条定高（flex: 0 0 auto）、矮视口
   （≤899px）整条隐藏 —— 合集卡片的一屏排布不许被挤散；
5. **入口**：顶部菜单有「最近更新」，``/updates/`` 页走 learning 版式
   且带 ``crumb_home``（面包屑只剩「首页」，不出现「首页 / 首页」）。

放在根级 ``tests/``，随 ``site-guard.yml`` 进 CI。
"""

from __future__ import annotations

import importlib.util
import json
import re
import types
import urllib.parse
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
TOOLS = REPO / "tools"
THEME = REPO / "themes" / "matery"
LEDGER = REPO / "data" / "updates.json"
PKG = REPO / "package.json"
WORKFLOW = REPO / ".github" / "workflows" / "hexo.yml"
MENU = REPO / "_config.matery.yml"
UPDATES_TOOL = TOOLS / "build-updates.py"
LEARNING_PATH_TOOL = TOOLS / "build-learning-path.py"
RULES_FILE = REPO / "data" / "learning-path.json"
RECENT_PARTIAL = THEME / "layout" / "_partial" / "recent-updates.ejs"
HOME_CONTENT = THEME / "layout" / "_partial" / "home-content.ejs"
LEARNING_EJS = THEME / "layout" / "learning.ejs"
TECH_CSS = THEME / "source" / "css" / "tech.css"

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _read(path: Path) -> str:
    assert path.is_file(), "找不到 {}".format(path)
    return path.read_text(encoding="utf-8")


def _load_tool():
    """Import ``tools/build-learning-path.py``（只为 docs_corpus）。"""
    spec = importlib.util.spec_from_file_location(
        "build_learning_path", LEARNING_PATH_TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- 1. 台账 schema 与可解析性 ------------------------------------------------


def _all_tracks(rules: dict) -> list[dict]:
    tracks = list(rules.get("tracks") or [])
    history = rules.get("history") or {}
    tracks.extend(history.get("tracks") or [])
    return tracks


def _ledger_url_resolves(url: str, rels: set[str], rules: dict) -> bool:
    """台账 url 是否指得到站内文章或 /learning/ 页面（无产物校验）。

    文章 permalink = ``/YYYY/MM/DD/<quoted rel>/``：抽出 rel 段、解码、
    与 docs 语料的展平路径对。/learning/ 的合集页与系列页按规则表对。
    """
    m = re.match(r"^/\d{4}/\d{2}/\d{2}/(.+?)/?$", url)
    if m:
        return urllib.parse.unquote(m.group(1)) in rels
    m = re.match(r"^/learning/([^/]+)/([^/]+)/?$", url)
    if m:
        cid, sid = m.groups()
        for t in _all_tracks(rules):
            if t["id"] == cid:
                return any(s["id"] == sid for s in t.get("stages") or [])
        return False
    return url.rstrip("/") in {"/learning"} | {
        "/learning/" + t["id"] for t in _all_tracks(rules)}


def test_the_updates_ledger_is_wellformed_and_resolvable():
    """台账每条都要能过日期/标题/url 三道关，url 指得到的文章真实存在。

    生成器（build-updates.py）在 sync 阶段会做同一套校验（有产物时）；
    这里用 docs 语料在**没有产物**的地方再钉一遍 —— 台账是人工维护的，
    错了不能等 build 才发现。
    """
    raw = json.loads(_read(LEDGER))
    entries = raw.get("updates")
    assert isinstance(entries, list), "data/updates.json 缺 updates 数组"

    tool = _load_tool()
    rules = json.loads(_read(RULES_FILE))
    rels = {p["rel"] for p in tool.source_corpus()}

    exclusions = raw.get('exclude', [])
    assert isinstance(exclusions, list)
    for entry in exclusions:
        assert DATE_RE.fullmatch(entry['date'])
        assert _ledger_url_resolves(entry['url'], rels, rules)

    for i, entry in enumerate(entries):
        where = "data/updates.json 第 {} 条".format(i + 1)
        assert DATE_RE.match(entry.get("date") or ""), (
            where + "的日期不是 YYYY-MM-DD：{}".format(entry.get("date")))
        assert (entry.get("title") or "").strip(), where + "缺 title"
        url = (entry.get("url") or "").strip()
        assert url.startswith("/"), where + "的 url 必须是站内根路径"
        assert _ledger_url_resolves(url, rels, rules), (
            where + "的 url 指不到站内文章或 /learning/ 页面：" + url)
        assert (entry.get("note") or "").strip(), (
            where + "缺 note —— 修订要给读者一句「改了什么」，"
            "没有说明的修订不该占读者的注意力")


# --- 2. sync 链接线 -----------------------------------------------------------


def test_the_updates_step_is_wired_into_sync_and_ci():
    """npm sync 有、CI 也得有 —— 两个 build job 各一份。

    ``test_ci_build_chain.py`` 钉的是「sync 链里每个 tools/*.py 都要在
    工作流里出现」；这里额外钉**次数**：工作流有两个构建 job
    （growdu.cn 与 GitHub Pages 镜像），只加一份就是漏了一个站。
    """
    pkg = _read(PKG)
    m = re.search(r'"sync"\s*:\s*"([^"]+)"', pkg)
    assert m, "package.json 里没有 sync 脚本"
    assert "tools/build-updates.py" in m.group(1), (
        "build-updates.py 没挂进 npm run sync —— 最近更新页面与数据谁来生成？")

    workflow = _read(WORKFLOW)
    assert workflow.count("tools/build-updates.py") == 2, (
        "CI 工作流里 build-updates.py 该出现两次（两个构建 job 各一份），"
        "现在只有 {} 次".format(workflow.count("tools/build-updates.py")))
    # 顺序契约：每个 job 里都在 hexo generate 之前（页面要进产物）。
    for m2 in re.finditer(r"tools/build-updates\.py", workflow):
        gen_after = workflow.find("hexo generate", m2.start())
        assert gen_after != -1, (
            "CI 里 build-updates.py 之后没有 hexo generate —— "
            "它没挂在构建链上？")


# --- 3. 首页更新条接线 ---------------------------------------------------------


def test_the_home_updates_partial_wiring():
    """partial 读 site.data.updates、只在首页第一页渲染、没有就不画。"""
    template = _read(RECENT_PARTIAL)
    # 去掉 EJS 注释（<%/* ... */%> 与 <%# ... %>）再断言 ——
    # 注释里**提到**「data-aos」不算用了它。
    body = re.sub(r"<%/\*.*?\*/%>", "", template, flags=re.S)
    body = re.sub(r"<%#.*?%>", "", body, flags=re.S)
    assert "site.data.updates" in body, (
        "首页更新条没有读 site.data.updates —— 数据源接错了")
    assert "is_home() && page.current === 1" in body, (
        "更新条没有只在首页第一页渲染 —— /page/2/ 上也会长出来")
    assert "_ruItems.length" in body, (
        "没有数据时更新条照画 —— 会出现一个空入口（习惯条/面板都不这样）")
    assert "url_for('/updates/')" in body, (
        "「更多更新」没有指向 /updates/")
    assert "data-aos" not in body, (
        "更新条带了 data-aos —— 一屏版式不要入场位移（ habits.ejs 的老规矩）")


def test_the_home_updates_strip_sits_between_habits_and_panel():
    """挂载点在 home-content.ejs：习惯条之后、学习路径之前。"""
    content = _read(HOME_CONTENT)
    assert "partial('_partial/recent-updates')" in content, (
        "home-content.ejs 没挂最近更新条")
    habits_at = content.find("partial('_partial/habits')")
    updates_at = content.find("partial('_partial/recent-updates')")
    learning_at = content.find("partial('_partial/learning-path')")
    assert -1 not in (habits_at, updates_at, learning_at), "首页缺段"
    assert habits_at < updates_at < learning_at, (
        "首页顺序应该是：习惯条 → 最近更新 → 学习路径")


# --- 4. 一屏预算 ---------------------------------------------------------------


def _media_blocks(css: str):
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
        yield query, css[m.end(): i - 1]


def test_the_home_updates_strip_fits_the_one_screen_budget():
    """宽屏定高（不跟面板分高度）；矮视口（≤899px）整条隐藏。"""
    css = _read(TECH_CSS)
    fill = [b for q, b in _media_blocks(css)
            if re.search(r"body\.home-page\s*\{[^}]*height:\s*100dvh", b, re.S)]
    assert fill, "tech.css 里找不到一屏填充布局块"
    assert re.search(
        r"body\.home-page \.home-updates\s*\{[^}]*flex:\s*0 0 auto",
        fill[0], re.S), (
        "更新条在一屏列里没有定高（flex: 0 0 auto）—— 它会把合集卡片挤变形")

    hidden = [b for q, b in _media_blocks(css)
              if "max-height: 899px" in q
              and re.search(r"body\.home-page \.home-updates\s*\{[^}]*"
                            r"display:\s*none", b, re.S)]
    assert hidden, (
        "矮视口（≤899px）没有隐藏更新条 —— 一屏预算被挤散，"
        "test_home_one_screen 那套排布会跟着塌")


# --- 5. 入口 -------------------------------------------------------------------


def test_the_updates_page_has_a_stable_entry():
    """顶部菜单有「最近更新」；页面走 learning 版式且面包屑只剩「首页」。"""
    menu = _read(MENU)
    assert re.search(r"最近更新:\s*\n\s*url:\s*/updates/", menu), (
        "菜单里没有「最近更新」入口 —— 回访触达需要一条常驻路径")

    tool_src = _read(UPDATES_TOOL)
    assert "layout: learning" in tool_src, (
        "生成器没有给 /updates/ 页写 layout: learning —— 页面会用错版式")
    assert "crumb_home: true" in tool_src, (
        "生成器没有给 /updates/ 页写 crumb_home —— 面包屑会出现「首页 / 首页」")

    learning = _read(LEARNING_EJS)
    assert "crumb_home" in learning, (
        "learning.ejs 不认 crumb_home —— /updates/ 的面包屑没地方挂")


# --- 6. 镜像挂载点（GitHub Pages 那条腿） ---------------------------------------


def _load_updates_tool():
    spec = importlib.util.spec_from_file_location("build_updates", UPDATES_TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_ledger_check_survives_the_mirror_mount_point(monkeypatch, tmp_path):
    """镜像构建（root=/blog/）下，台账校验还得过，链接还不能带两次前缀。

    一个构建发两个地方：growdu.cn 挂 ``/``，GitHub Pages 镜像挂
    ``/blog/``。镜像那个 job 在 sync 之前把 ``_config.yml`` 的 ``root``
    改成 ``/blog/``，于是文章地址全带前缀；而台账 ``data/updates.json``
    按契约写的是**站内根相对**。两边形态不同 → 台账里每一条都被判成
    死链 → 构建非零退出（2026-12-29 镜像那条腿就是这么炸的：台账在
    那之前是空的，第一次有修订记录才暴露）。

    这里把「镜像形态」造出来：站点根前缀是 ``/blog``，文章地址带
    ``/blog/``，台账写根相对。三条都得守住：

    1. 校验不许把台账判成死链（比的时候两边都归一到根相对）；
    2. 存进数据的地址带前缀 —— 与 learning-path 的数据同款，模板直接
       用它，不再 url_for（套两层就成了 ``/blog/blog/...``）；
    3. 模板不许拿数据里的 url 去 url_for。
    """
    tool = _load_updates_tool()
    monkeypatch.setattr(tool, "_site_root", lambda *a, **k: "/blog")

    post = {
        "rel": "source-tracks/demo/one",
        "title": "示例文章",
        "date": "2026-01-02 00:00:00",
        "categories": [],
        "tags": [],
        # 镜像形态：文章地址带挂载点前缀。
        "url": "/blog/2026/01/02/source-tracks/demo/one/",
    }
    fake = types.SimpleNamespace()
    fake.docs_corpus = lambda: []
    fake.all_track_specs = _all_tracks
    monkeypatch.setattr(tool, 'history', lambda *args: [])
    fake.read_posts = lambda posts_dir: [post]
    fake.classify = lambda posts, rules: (
        [{"id": "demo", "title": "示例合集",
          "stages": [{"id": "L1", "posts": posts}]}], [])
    fake._md_escape = lambda s: s
    monkeypatch.setattr(tool, "load_learning_path", lambda: fake)

    ledger = tmp_path / "updates.json"
    ledger.write_text(json.dumps({
        "updates": [{
            "date": "2026-01-03",
            "title": "示例修订",
            # 台账按契约写站内根相对。
            "url": "/2026/01/02/source-tracks/demo/one/",
            "tag": "示例合集",
            "note": "补了一段。",
        }]
    }), encoding="utf-8")
    monkeypatch.setattr(tool, "LEDGER_FILE", ledger)

    data = tool.collect()
    assert data["items"], "收集不到更新条 —— 台账校验把镜像形态判死了"
    for it in data["items"]:
        assert it["url"].startswith("/blog/"), (
            "更新条里存的地址没带镜像挂载点：%s" % it["url"])

    # 首页更新条的数据同款：带前缀，模板直接用。
    home = tool.build_home_data(data["items"])
    for it in home["items"]:
        assert it["url"] == "/blog/2026/01/02/source-tracks/demo/one/", (
            "首页更新条的 url 形态不对：%s" % it["url"])

    # /updates/ 页是 markdown 文本，没有 url_for —— 前缀得写进去。
    page = tool.render_page(data["items"])
    assert "](/blog/2026/01/02/source-tracks/demo/one/)" in page, (
        "/updates/ 页的链接没带镜像挂载点 —— 镜像上点不到")

    # 模板不许拿数据里的 url 去 url_for（会套两层前缀）。
    template = _read(RECENT_PARTIAL)
    for argument in re.findall(r"url_for\(([^)]*)\)", template):
        assert ".url" not in argument, (
            "模板里 url_for(%s) 拿的是数据里的 url —— 那个地址已经带了"
            "挂载点前缀，再 url_for 会套两层（镜像站 404）"
            % argument.strip())
