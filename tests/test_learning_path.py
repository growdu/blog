"""学习路径的守卫：全站每一篇文章都必须落在**一条**合集的一个系列里。

**背景**
------
站内 577 篇文章分在 43 个分类里，但分类是**检索**用的，不是**导航**用的：
读者从一篇文章落地之后，站点没有告诉他「下一篇该读什么」。学习路径
（``/learning/`` 和每个合集一页）就是补这个洞的。

分类是脚本做的（``tools/build-learning-path.py`` + ``data/learning-path.json``），
所以它有三种失败方式，每一种都得有人拦：

1. **漏归类** —— 新加一篇文章，忘了写规则，它就悄悄从学习路径里消失了。
   读者看到的路径是「完整」的，实际上少了一块。
2. **重复归类** —— 一篇文章同时落进两个合集或两个系列，读者要读两遍，
   而且「这个系列有多少篇」这个数字开始骗人。
3. **规则本身错了** —— 兜底规则写在了中间系列，把后面系列的文章全吞了；
   系列 id 写重；``fallback_stage`` 指了一个不存在的系列。

**契约**
--------
1. 全站每一篇文章都归到了**恰好一条**合集的一个系列（不许漏，不许重）。
2. 生成的合集页里，每篇文章**恰好出现一次**（不许被渲染丢掉）。
3. 规则文件结构合法：合集 id 唯一、系列 id 递增、``fallback_stage`` 存在。
4. ``catch_all`` 只允许出现在**最后一个**系列 —— 写在中间会把后面系列
   的文章全吞掉（这是真踩过的坑，见工具里 classify() 的注释）。
5. 站内链接必须带挂载点前缀（主站 ``/``、镜像站 ``/blog/``）。
6. 生成器必须在**两个** CI job 里都跑（主站和 GitHub Pages 镜像），
   而且要排在 sync 之后、hexo generate 之前。

这个测试**不需要构建产物**：语料直接从 ``docs/`` 和 ``aiv/`` 推出来，
所以它能进 ``site-guard.yml``（那条工作流不构建产物）。

放在根级 ``tests/``，随 ``site-guard.yml`` 进 CI。
"""

from __future__ import annotations

import copy
import importlib.util
import json
import re
import sys
from pathlib import Path
from urllib.parse import quote

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS = REPO_ROOT / "tools"
RULES_FILE = REPO_ROOT / "data" / "learning-path.json"
TOOL = TOOLS / "build-learning-path.py"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "hexo.yml"
THEME_LAYOUT = REPO_ROOT / "themes" / "matery" / "layout" / "learning.ejs"
HOME_HERO = REPO_ROOT / "themes" / "matery" / "layout" / "_partial" / "home-hero.ejs"
HOME_CONTENT = REPO_ROOT / "themes" / "matery" / "layout" / "_partial" / "home-content.ejs"
HOME_PANEL = (REPO_ROOT / "themes" / "matery" / "layout" / "_partial"
              / "learning-path.ejs")

if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import site_root  # noqa: E402  (path set up above)


@pytest.fixture(scope="module")
def tool():
    """Import ``tools/build-learning-path.py`` as a module.

    ``main()`` is guarded by ``if __name__ == '__main__'``, so importing
    it only defines functions -- it does not write any file.
    """
    spec = importlib.util.spec_from_file_location("build_learning_path", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def rules():
    return json.loads(RULES_FILE.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def corpus(tool):
    """The whole site's article list, derived **without** a build.

    ``docs/`` for the articles, ``aiv/pipeline/Makefile`` for the video
    episodes.  ``url`` is a placeholder that encodes the article's
    identity (``/`` + flattened path) -- the real permalink needs the
    git date, and the coverage questions below don't care about dates.

    The path is percent-encoded exactly like the real permalink does,
    so that a path containing parentheses (``--boot和--single``) can't
    be mistaken for the end of a Markdown link.
    """
    posts = tool.source_corpus()
    for post in posts:
        post["url"] = "/" + quote(post["rel"])
    return posts


@pytest.fixture(scope="module")
def classified(tool, rules, corpus):
    return tool.classify(corpus, rules)


def _all_tracks(rules: dict) -> list[dict]:
    """规则表里的**全部**合集：当前的 + 历史的。

    2026-12-03 起规则表分两层：``tracks`` 是当前在更新的合集，
    ``history.tracks`` 是收进「历史学习路径」的那六条。两个合集在
    结构上完全一样，守卫要一起看 —— 不然历史合集就成了没人管的地带。
    """
    tracks = list(rules.get("tracks") or [])
    history = rules.get("history") or {}
    tracks.extend(history.get("tracks") or [])
    return tracks


def _display_limit(rules: dict, track: dict) -> int | None:
    """规则表给这个合集写的展示上限（没写就是 ``None`` = 全铺）。"""
    specs = {s["id"]: s for s in _all_tracks(rules)}
    return (specs.get(track["id"]) or {}).get("display_stages")


def _track_entry(rules: dict, track: dict) -> str | None:
    """规则表给这个合集写的入口模式（没写就是 ``None`` = 逐篇铺开）。

    与 ``_display_limit`` 同一条规矩：守卫从**规则表**读，不 import
    生成器的实现 —— 生成器把 ``nav`` 渲染丢了，这里照样能抓住。
    """
    specs = {s["id"]: s for s in _all_tracks(rules)}
    return (specs.get(track["id"]) or {}).get("entry")


def _shown_and_rest(rules: dict, track: dict) -> tuple[list[dict], list[dict]]:
    """这个合集在学习路径上**铺开**的系列，和**被收起来**的系列。

    上限从**规则表**里读，**不 import 生成器的实现** —— 守卫要能抓住
    ``_display_stages()`` 本身的错（从被测代码 import 阈值，生成器一
    改守卫跟着改，永远绿）。

    规则表里的 ``display_stages`` 就是「路径只铺到第几段」。
    **只切展示**：文章归属、permalink、归档页的反查表一个都不变 ——
    被收起来的系列去了同合集的「全部文章」页，文章照常发布、照常可达。
    """
    specs = {s["id"]: s for s in _all_tracks(rules)}
    spec = specs.get(track["id"]) or {}
    all_stages = track.get("stages") or []
    assert len(all_stages) == len(spec.get("stages") or []), (
        "合集 {} 的系列数与规则表对不上：{} vs {}".format(
            track["id"], len(all_stages), len(spec.get("stages") or [])))
    limit = spec.get("display_stages")
    shown = all_stages[:limit] if limit else all_stages
    return shown, all_stages[len(shown):]


def _rendered_spine_rels(spec_stage: dict) -> list[str]:
    """这一段在路径页上**真的会渲染出主线章节**的那些文章。

    有子阶段时，段级 ``spine`` 不单独渲染（同一篇会出现两次）—— 渲染的
    是各子阶段的主线。这条只认规则表，不看渲染结果。
    """
    children = spec_stage.get("children") or []
    if children:
        rels = []
        for child in children:
            rels += _rendered_spine_rels(child)
        return rels
    return [r["path_exact"] for r in (spec_stage.get("spine") or [])]


# --------------------------------------------------------------- 1. 覆盖


def test_every_article_is_classified(classified, corpus):
    """No article may fall outside every track.

    A new article with no matching rule used to disappear from the
    learning path silently -- the path still looked complete, it was
    just missing a piece.  The tool exits non-zero on this case; this
    test is the version that runs without a build.
    """
    tracks, unclassified = classified
    assert not unclassified, (
        "有 {} 篇文章没归到任何合集 —— 给它们加规则（data/learning-path.json）：\n"
        "{}".format(
            len(unclassified),
            "\n".join("  " + p["rel"] for p in unclassified[:30]),
        )
    )
    covered = sum(len(s["posts"]) for t in tracks for s in t["stages"])
    assert covered == len(corpus), (
        "覆盖数对不上：分类出 {} 篇，语料 {} 篇".format(covered, len(corpus))
    )


def test_no_article_lands_in_two_places(classified, corpus):
    """Each article belongs to exactly one track and exactly one stage."""
    tracks, _ = classified
    seen = {}
    for track in tracks:
        for stage in track["stages"]:
            for post in stage["posts"]:
                key = post["rel"]
                assert key not in seen, (
                    "{} 同时落进了 {} 和 {}".format(
                        key, seen.get(key), "{}/{}".format(track["id"], stage["id"])
                    )
                )
                seen[key] = "{}/{}".format(track["id"], stage["id"])
    assert len(seen) == len(corpus), (
        "有文章一次都没落进去：语料 {} 篇，归类 {} 篇".format(len(corpus), len(seen))
    )


def test_every_stage_has_articles(classified):
    """An empty stage is a hole in the curriculum -- remove it instead.

    An empty stage still shows up in the overview table with "0 篇",
    which reads like "there's nothing here yet" rather than "this stage
    doesn't exist".
    """
    tracks, _ = classified
    empty = [
        "{}/{}".format(t["id"], s["id"])
        for t in tracks for s in t["stages"]
        if not s["posts"]
    ]
    assert not empty, "这些系列一篇都没有：{}".format(", ".join(empty))


def test_no_article_relies_on_the_fallback_stage(classified):
    """Every article needs a rule of its own.

    The fallback stage (``fallback_stage``) exists so the tool doesn't
    crash on a new article -- it is **not** a place to put articles that
    nobody bothered to classify.  An article that lands there was
    silently dropped into "扩展与杂项", which is exactly the failure
    this whole exercise is meant to remove.

    So: add a rule.  The fallback absorbs nothing.
    """
    tracks, _ = classified
    via_fallback = []
    for track in tracks:
        for stage in track["stages"]:
            for rel in stage.get("fallback_posts", []):
                via_fallback.append("{}/{} ← {}".format(
                    track["id"], stage["id"], rel))
    assert not via_fallback, (
        "这些文章没有专属规则，是靠兜底系列混进来的：\n"
        + "\n".join("  " + line for line in via_fallback)
        + "\n给它们写规则（data/learning-path.json）。"
    )


def test_every_spine_rule_points_at_one_article_of_its_own_stage(tool, rules,
                                                                   classified):
    """``spine``（主线章节）里的每条规则，必须命中**恰好一篇**本段的文章。

    ``spine`` 是「这一段里哪几篇排在最前面当主线」的清单：文章被改名
    或搬走之后，规则会**静默失配** —— 页面照样渲染，只是那一段的主线
    少了文章，读起来像「这段没有主线」。所以这里把它钉死：

    1. 每条规则命中**一篇**（命中 0 篇 = 文章改名了；命中 2 篇 = 规则
       写成了前缀，撞上了同前缀的另一篇）；
    2. 命中的那篇**确实属于这一段**（否则「主线」会指向别的段）；
    3. 主线条数等于规则条数（不多不少）。
    """
    tracks, _ = classified
    specs = {t["id"]: t for t in tool.all_track_specs(rules)}
    problems = []
    for track in tracks:
        spec = specs.get(track["id"])
        if not spec:
            continue
        for spec_stage, stage in zip(spec["stages"], track["stages"]):
            spine_rules = spec_stage.get("spine") or []
            if not spine_rules:
                continue
            hits = []
            for rule in spine_rules:
                matched = [p for p in stage["posts"] if tool.match_rule(rule, p)]
                if len(matched) != 1:
                    problems.append("{}/{} 的主线规则命中了 {} 篇：{} → {}".format(
                        track["id"], stage["id"], len(matched),
                        rule,
                        ", ".join(p["rel"] for p in matched) or "（一篇都没有）"))
                else:
                    hits.append(matched[0])
            if len(stage.get("spine_posts") or []) != len(spine_rules):
                problems.append("{}/{} 的主线是 {} 篇，规则写了 {} 条".format(
                    track["id"], stage["id"],
                    len(stage.get("spine_posts") or []), len(spine_rules)))
    assert not problems, (
        "主线章节（spine）规则有问题：\n"
        + "\n".join("  " + line for line in problems)
        + "\n文章改名了就改规则里的 path_exact（data/learning-path.json）。"
    )


# --------------------------------------------------------------- 2. 渲染


def test_every_collection_first_screen_names_a_recommended_start(tool, rules,
                                                                 classified):
    """合集页首屏要给「推荐起点」（留存优化方案 §5.2「从哪一篇开始」）。

    知识树合集 meta（``data/knowledge/content/collections/<id>.json``）里
    每个合集都有 ``recommended_start_series``（bootstrap 派生、可人工改），
    此前没有任何页面消费它。合集页把它渲染成首屏的
    「**推荐起点**：<系列链接>」，紧跟「适合谁」。这里钉三件事：

    1. 每个合集的知识树 meta 都写了 ``recommended_start_series``；
    2. 渲染页上有推荐起点行，链接指向那个系列的独立页（带镜像前缀）；
    3. 指到的系列真实存在于规则表 —— 与 ``main()`` 的非零退出校验是
       同一件事，这里在渲染层再钉一遍。
    """
    knowledge = REPO_ROOT / "data" / "knowledge" / "content" / "collections"
    tracks = {t["id"]: t for t in classified[0]}
    for track in _all_tracks(rules):
        meta_file = knowledge / "{}.json".format(track["id"])
        assert meta_file.is_file(), "合集 {} 缺知识树 meta".format(track["id"])
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        start = meta.get("recommended_start_series")
        assert start, "合集 {} 没写 recommended_start_series".format(track["id"])
        stage_ids = {s["id"] for s in track.get("stages") or []}
        assert start in stage_ids, (
            "合集 {} 的推荐起点 {} 不在它的系列表里".format(track["id"], start))
        page = tool.render_track(tracks[track["id"]])
        m = re.search(r"^\*\*推荐起点\*\*：\[(.+?)\]\((.+?)\)$", page, re.M)
        assert m, "合集 {} 的页面没有推荐起点行".format(track["id"])
        assert m.group(2) == site_root.rooted_path(
            "/learning/{}/{}/".format(track["id"], start)), (
            "合集 {} 的推荐起点没指到 {} 的系列独立页：{}".format(
                track["id"], start, m.group(2)))


def test_every_article_appears_exactly_once_in_the_rendered_pages(tool, rules,
                                                                 corpus, classified):
    """每一篇文章在**某一页**上恰好出现一次。

    Coverage in the classifier is not enough: a renderer that drops a
    post (or prints it twice) would still pass the classifier's checks
    while the page a reader sees is wrong.

    2026-12-05：合集可以在规则表里写 ``display_stages`` —— 学习路径
    **只铺开前几段**，剩下的系列收进「全部文章」页。于是「每篇恰好一次」
    的口径变成**按页分开**：

    1. **路径页**：只列铺开的系列，一篇不少、一篇不多；被收起来的系列
       的文章在路径页上**一篇都不许出现**（漏出来 = 「路径」名不副实，
       而且首页那张卡片会跟这里对不上）；
    2. **全部文章页**：列这个合集的**每一篇**，每篇恰好一次。

    两页合起来，全站每一篇仍然可达 —— 文章一篇没删。

    2026-12-14：合集还可以写 ``entry: "nav"``（大模型开发展示优化方案
    §4.1）—— 合集入口是**路线导航**，不再逐篇列文章，全量目录由
    「全部文章」页承担。导航合集的口径：路径页列 **0** 篇（一条都不许
    漏出来）、「全部文章」页**必须生成**并列全每一篇 —— 入口不列文章
    的合集，这是学习路径侧唯一的文章清单。
    """
    tracks, _ = classified
    path_listed = []
    all_listed = []
    for track in tracks:
        shown, rest = _shown_and_rest(rules, track)
        entry = _track_entry(rules, track)
        page = tool.render_track(track)
        # 只数**文章条目**（渲染器固定输出 ``- [标题](地址) — 分类``，
        # em-dash 后缀是文章条目的形状）。路径页上的导航链接——
        # 主题边界 / 先修知识的 ``- [文字](/learning/...)`` 没有后缀，
        # 不算文章。
        listed = re.findall(r"^- \[[^\]]*\]\(([^)]*)\) — ", page, re.M)

        assert len(listed) == len(set(listed)), (
            "合集 {} 的路径页里有文章被列了不止一次".format(track["id"]))

        shown_urls = {p["url"] for s in shown for p in s["posts"]}
        rest_urls = {p["url"] for s in rest for p in s["posts"]}
        if entry == "nav":
            assert not listed, (
                "合集 {} 是导航入口（entry=nav），路径页不该列文章，"
                "却列了 {} 篇".format(track["id"], len(listed)))
        else:
            assert set(listed) == shown_urls, (
                "合集 {} 的路径页列的文章和「铺开的系列」对不上：\n"
                "  多列了：{}\n"
                "  少列了：{}".format(
                    track["id"],
                    "\n    ".join(sorted(set(listed) - shown_urls)[:10]) or "（无）",
                    "\n    ".join(sorted(shown_urls - set(listed))[:10]) or "（无）",
                ))
        leaked = rest_urls & set(listed)
        assert not leaked, (
            "合集 {} 的路径页上漏出了被收起来的系列的文章：\n  {}".format(
                track["id"], "\n  ".join(sorted(leaked)[:10])))

        path_listed += listed

        if rest or entry == "nav":
            all_page = tool.render_track_all(track)
            listed_all = re.findall(r"^- \[[^\]]*\]\(([^)]*)\) — ", all_page, re.M)
            assert len(listed_all) == len(set(listed_all)), (
                "合集 {} 的「全部文章」页里有文章被列了不止一次".format(
                    track["id"]))
            track_urls = {p["url"] for s in track["stages"] for p in s["posts"]}
            assert set(listed_all) == track_urls, (
                "合集 {} 的「全部文章」页没把这条例合集的文章列全：\n"
                "  差 {} 篇 / 多 {} 篇".format(
                    track["id"],
                    len(track_urls - set(listed_all)),
                    len(set(listed_all) - track_urls)))
            all_listed += listed_all

    # 全站每一篇仍然可达：要么在路径页上，要么在「全部文章」页上。
    covered = set(path_listed) | set(all_listed)
    assert covered == {p["url"] for p in corpus}, (
        "这些文章在路径页与全部文章页上都没出现（文章不可达）：\n  {}".format(
            "\n  ".join(sorted({p["url"] for p in corpus} - covered)[:20])))


def test_the_path_page_never_exceeds_the_display_limit(tool, rules, classified):
    """路径页上铺开的系列数，不许超过规则表里写的上限。

    ``display_stages`` 是「路径只铺到第几段」的唯一开关。守卫盯三件事：

    1. 上限是**正整数**，且不超过这个合集的系列总数（写大了等于没收）；
    2. 路径页上的**一级系列标题**恰好等于铺开的系列数（不多不少）；
    3. 路径页上**不许出现**被收起系列的标题 —— 系列表、系列一览、
       子阶段一览三处都不许漏。

    第 3 条是「只切展示」这条契约的正面：被收起的系列**只**出现在
    「全部文章」页与总览页的汇总行里。
    """
    tracks, _ = classified
    problems = []
    for track in tracks:
        shown, rest = _shown_and_rest(rules, track)
        limit = _display_limit(rules, track)
        if limit is not None:
            if not isinstance(limit, int) or limit < 1:
                problems.append("合集 {} 的 display_stages 不是一个正整数："
                                "{!r}".format(track["id"], limit))
                continue
            if limit > len(track["stages"]):
                problems.append(
                    "合集 {} 的 display_stages={} 超过了它的系列总数 {}".format(
                        track["id"], limit, len(track["stages"])))
        page = tool.render_track(track)
        headings = re.findall(r"^## (L\d+) · ", page, re.M)
        if _track_entry(rules, track) == "nav":
            # 导航模式没有逐篇系列标题；改钉「系列一览表恰好列出铺开的
            # 系列，一表一行」—— 收起来的系列照样不许漏出来。
            if headings:
                problems.append("合集 {} 是导航入口（entry=nav），路径页上"
                                "不该出现逐篇系列标题：{}".format(
                                    track["id"], "、".join(headings)))
            rows = re.findall(r"^\| \[\*\*([^*\]]+)\*\*\]\(", page, re.M)
            if rows != [s["id"] for s in shown]:
                problems.append(
                    "合集 {} 的系列一览行与铺开的系列对不上：{} vs {}".format(
                        track["id"], rows, [s["id"] for s in shown]))
        elif len(headings) != len(shown):
            problems.append("合集 {} 的路径页上有 {} 个系列标题，铺开的系列是 "
                            "{} 个".format(track["id"], len(headings), len(shown)))
        leaked = [s["id"] for s in rest
                  if re.search(r"^## %s · " % re.escape(s["id"]), page, re.M)]
        if leaked:
            problems.append("合集 {} 的路径页上出现了被收起的系列：{}".format(
                track["id"], "、".join(leaked)))
    assert not problems, "学习路径的展示上限有问题：\n" + "\n".join(
        "  " + p for p in problems)


def test_the_hidden_articles_are_reachable_from_the_all_articles_page(tool, rules,
                                                                     classified):
    """被收起来的系列的文章，必须在「全部文章」页上**一篇不少**。

    这是「只切展示，不动数据」的底线：文章照常发布、照常可达，只是
    不再是「路径」上的一站。没被收起的合集不需要这一页 —— 它的路径页
    本来就是全部。
    """
    tracks, _ = classified
    for track in tracks:
        shown, rest = _shown_and_rest(rules, track)
        if not rest:
            assert _display_limit(rules, track) is None, (
                "合集 {} 收了系列（display_stages={}），但页面生成器没给"
                "它建「全部文章」页".format(track["id"],
                                        _display_limit(rules, track)))
            continue
        page = tool.render_track_all(track)
        listed = re.findall(r"^- \[[^\]]*\]\(([^)]*)\)", page, re.M)
        rest_urls = {p["url"] for s in rest for p in s["posts"]}
        missing = rest_urls - set(listed)
        assert not missing, (
            "合集 {} 的被收起系列里有 {} 篇没上「全部文章」页：\n  {}".format(
                track["id"], len(missing), "\n  ".join(sorted(missing)[:10])))


def test_the_all_articles_page_is_linked_from_the_path_and_the_overview(tool,
                                                                        rules,
                                                                        classified):
    """「全部文章」页不能是**孤岛** —— 路径页与总览页都得指着它。

    收了系列以后，被收起来的那 12 个系列在路径页上只留一行汇总。
    读者要能从那一行点进去看到清单 —— 所以两处链接都得在：

    1. 路径页上出现「全部文章」的链接（不止一次：提示块 + 尾节）；
    2. 总览页的合集地图里，「更多系列」那一行指向同一个地址。
    """
    tracks, _ = classified
    current = [t for t in tracks if not t["historical"]]
    overview = tool.render_overview(current, sum(t["count"] for t in tracks),
                                    [t for t in tracks if t["historical"]],
                                    rules.get("history"))
    problems = []
    for track in tracks:
        shown, rest = _shown_and_rest(rules, track)
        # 导航合集的路径页不列文章，全部文章页是它的全量目录 —— 同样
        # 不许是孤岛。
        if not rest and _track_entry(rules, track) != "nav":
            continue
        url = tool._track_all_url(track)
        page = tool.render_track(track)
        if url not in page:
            problems.append("合集 {} 的路径页上没有指向 {} 的链接".format(
                track["id"], url))
        if url not in overview:
            problems.append("总览页上没有指向 {} 的链接".format(url))
    assert not problems, "「全部文章」页成了孤岛：\n" + "\n".join(
        "  " + p for p in problems)


def test_the_all_articles_page_is_written_where_hexo_wants_it(tool, rules,
                                                              classified):
    """「全部文章」页必须写成 ``all/index.md``，不能是 ``all.md``。

    这是真踩过的坑：Hexo 对 ``source/`` 里的 ``.md`` **直接产同名
    ``.html``** —— ``all.md`` 出来的是 ``public/…/all.html``，地址成了
    ``/learning/postgresql/all.html``；而路径页与总览页链的是
    ``/learning/postgresql/all/``，那个地址 404。套一层目录才
    ``index.html`` → ``/learning/postgresql/all/``。

    合集页本身也是同一个道理（``index.md`` → ``index.html`` →
    ``/learning/postgresql/``）。
    """
    tracks, _ = classified
    for track in tracks:
        shown, rest = _shown_and_rest(rules, track)
        if not rest:
            continue
        path = tool.track_all_source_path(track)
        parts = path.parts
        assert parts[-2:] == ("all", "index.md"), (
            "合集 {} 的「全部文章」页写到了 {} —— 要是 .md 直接放目录里，"
            "Hexo 会产 all.html，地址变成 …/all.html，链过去 404".format(
                track["id"], path))
        # 链接的地址与文件的位置必须对得上。
        assert tool._track_all_url(track).endswith("/all/"), (
            "合集 {} 的「全部文章」页地址不对：{}".format(
                track["id"], tool._track_all_url(track)))


def test_the_overview_page_lists_every_track(tool, rules, classified):
    """The overview must point at every track -- that's the whole point
    of having an overview.

    2026-12-03：总览页只铺开**当前**合集，历史的那六条收进
    ``/learning/history/``。所以这里的「每个合集」指当前那些；
    历史合集的入口在历史页上，由另一条守卫盯着。
    """
    tracks, _ = classified
    current = [t for t in tracks if not t["historical"]]
    archived = [t for t in tracks if t["historical"]]
    overview = tool.render_overview(current, sum(t["count"] for t in tracks),
                                    archived, rules.get("history"))
    for track in current:
        assert "/learning/{}/".format(track["id"]) in overview, (
            "总览页里没有 {} 这个合集".format(track["id"])
        )
    # 历史合集不在总览页上铺开 —— 铺开这一页就变两倍长了。
    for track in archived:
        assert "/learning/{}/".format(track["id"]) not in overview, (
            "总览页里不该铺开历史合集 {}".format(track["id"])
        )
    assert "/learning/history/" in overview, "总览页没有指向历史学习路径的入口"


# --------------------------------------------------------------- 3. 规则文件


def test_the_rules_file_is_well_formed(rules):
    """Track ids and stage ids are unique, stages are ordered, and every
    ``fallback_stage`` points at a stage that exists."""
    assert rules["version"] >= 1
    tracks = _all_tracks(rules)
    assert len(tracks) >= 2, "合集太少，学习路径没意义"

    track_ids = [t["id"] for t in tracks]
    assert len(set(track_ids)) == len(track_ids), "合集 id 有重复：{}".format(track_ids)

    for track in tracks:
        assert track["title"], "合集 {} 没有标题".format(track["id"])
        assert track["summary"], "合集 {} 没有一句话简介".format(track["id"])
        assert track["goal"], "合集 {} 没有「读完能做什么」".format(track["id"])
        assert track["stages"], "合集 {} 一个系列都没有".format(track["id"])

        stage_ids = [s["id"] for s in track["stages"]]
        assert len(set(stage_ids)) == len(stage_ids), (
            "合集 {} 的系列 id 有重复：{}".format(track["id"], stage_ids)
        )
        # 系列编号允许 L1、L2、…、L10，按数字顺序检查。
        def stage_order(sid):
            return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", sid)]

        assert stage_ids == sorted(stage_ids, key=stage_order), (
            "合集 {} 的系列没按顺序排：{}".format(track["id"], stage_ids)
        )

        fallback = track.get("fallback_stage")
        assert fallback in stage_ids, (
            "合集 {} 的 fallback_stage 指向了不存在的系列 {}".format(
                track["id"], fallback))

        # ``display_stages`` 是可选项：写了就是「学习路径只铺开前几段」。
        # 写成 0、负数或非整数会让路径页空掉；写得比系列总数大等于没收。
        limit = track.get("display_stages")
        if limit is not None:
            assert isinstance(limit, int) and not isinstance(limit, bool), (
                "合集 {} 的 display_stages 必须是整数：{!r}".format(
                    track["id"], limit))
            assert 1 <= limit <= len(stage_ids), (
                "合集 {} 的 display_stages={} 超出 1..{} 的范围".format(
                    track["id"], limit, len(stage_ids)))


def test_catch_all_only_in_the_last_stage(rules):
    """A ``catch_all`` rule in a non-final stage swallows the later ones.

    This is not hypothetical: an ``ai-tools`` L3 catch-all ate the
    ``ai/ai_video/`` articles before L4 could claim them, and L4 came
    out empty.  The greedy assignment in ``classify()`` means the first
    stage to match takes the article -- so a catch-all must be last.
    """
    offenders = []
    for track in rules["tracks"]:
        stages = track["stages"]
        for index, stage in enumerate(stages):
            is_last = index == len(stages) - 1
            for rule in stage.get("match", []):
                if rule.get("catch_all") and not is_last:
                    offenders.append(
                        "{}/{}".format(track["id"], stage["id"])
                    )
    assert not offenders, (
        "catch_all 只允许出现在最后一个系列（中间系列会把后面系列的文章全吞掉）："
        "{}".format(", ".join(offenders))
    )


def test_the_rules_only_use_matchers_the_tool_implements(rules):
    """A rule key the matcher doesn't know about is a rule that never
    fires -- it looks like coverage but isn't."""
    known = {"path_prefix", "path_regex", "path_exact", "category", "tag",
             "title_contains", "any", "all", "catch_all",
             # `tier` / `source` 不是匹配器，是**角色标注**：它们跟着
             # 一条命中的规则走，声明「命中它的文章是素材层、来源是什么」。
             "tier", "source"}
    unknown = []

    def walk(rules_, where):
        for rule in rules_ or []:
            for key in rule:
                if key not in known:
                    unknown.append("{}: {}".format(where, key))
            for key in ("any", "all"):
                if key in rule:
                    walk(rule[key], where)

    for track in rules["tracks"]:
        walk(track.get("track_match"), track["id"])
        for stage in track["stages"]:
            walk(stage.get("match"), "{}/{}".format(track["id"], stage["id"]))
    assert not unknown, "规则里有匹配器不认识的键：{}".format(", ".join(unknown))


# --------------------------------------------------------------- 4. 挂载点前缀


def test_internal_links_carry_the_site_root(tool, rules, corpus, classified):
    """Links written into the pages must carry the mount point.

    The same build is published at ``/`` and at ``/blog/``.  A link
    written as ``/learning/`` is dead on the mirror.  Every internal
    link goes through ``site_root.rooted_path()``; this test simulates
    the mirror and checks that nothing slipped through.
    """
    tracks, _ = classified
    # 文章链接是语料带来的（真 permalink 由 site_root.permalink 加前缀），
    # 这里要查的是**页面自己写出来的**那些链接 —— 把文章链接抹掉，
    # 剩下的就只有渲染器发的。
    tracks = copy.deepcopy(tracks)
    for track in tracks:
        for stage in track["stages"]:
            for post in stage["posts"]:
                post["url"] = ""

    config_path = str(REPO_ROOT / "_config.yml")
    cached = site_root._ROOT_CACHE.get(config_path)
    site_root._ROOT_CACHE[config_path] = "/blog"
    try:
        overview = tool.render_overview(tracks, len(corpus))
        body = "\n".join(tool.render_track(t) for t in tracks)
    finally:
        if cached is None:
            site_root._ROOT_CACHE.pop(config_path, None)
        else:
            site_root._ROOT_CACHE[config_path] = cached

    for text in (overview, body):
        links = re.findall(r"\]\((/[^)]*)\)", text)
        assert links, "页面里一条站内链接都没有 —— 渲染器没写链接？"
        for link in links:
            assert link.startswith("/blog/"), (
                "站内链接没带挂载点前缀，镜像站上会 404：{}".format(link)
            )


# --------------------------------------------------------------- 5. 接线


def test_the_theme_has_a_learning_layout():
    """``layout: learning`` needs a layout of that name.

    Hexo falls back to ``post.ejs`` when a page's layout file is
    missing -- and ``post.ejs`` brings a date, categories, word count
    and prev/next, none of which mean anything for an index page.
    """
    assert THEME_LAYOUT.is_file(), "缺 {}".format(THEME_LAYOUT)
    text = THEME_LAYOUT.read_text(encoding="utf-8")
    assert "page.content" in text, "learning 版式没有输出正文"
    # 只看真正输出的标记：EJS 注释（<%# ... %>）里提到 <nav> 不算。
    markup = re.sub(r"<%#.*?%>", "", text, flags=re.S)
    assert "<nav" not in markup, (
        "版式里用了 <nav>：Materialize 按元素名给 nav 上样式，会压成一条红条"
    )


def test_the_homepage_links_to_the_learning_path():
    """首页要有通往学习路径的入口。

    2026-11-18：这条入口原来在首屏那块「从这里开始」按钮上。它退休了 ——
    首页要做成正好一屏，那块按钮的 47px 让给下面的学习路径面板，而它指的
    `/learning/` 就是那个面板本身（八张合集卡 + 「看完整的学习地图」）：
    同一个去处在首屏摆两遍没有意义。入口现在住在面板的标题行里。

    2026-11-19：连首屏那块都没了（那句定位搬进了顶部导航栏），所以
    首页正文里不该再有第二个 ``/learning/`` 入口。
    """
    panel = HOME_PANEL.read_text(encoding="utf-8")
    assert "/learning/" in panel, "首页没有指向 /learning/ 的入口"
    assert "site.data.learning" in panel, (
        "首页入口的合集数/文章数应当取自生成的数据，不写死在模板里"
    )
    assert not HOME_HERO.exists(), (
        "首屏那块已经退休了 —— 定位句搬进了导航栏"
    )
    home_content = HOME_CONTENT.read_text(encoding="utf-8")
    # 只看真正输出的标记：EJS 注释（<%# ... %>）里提到 /learning/ 不算。
    markup = re.sub(r"<%#.*?%>", "", home_content, flags=re.S)
    assert "/learning/" not in markup, (
        "首页正文里又出现了一个 /learning/ 入口 —— 入口在下面的学习路径面板里"
    )


def test_the_homepage_panel_is_driven_by_the_generated_data():
    """首页的学习路径面板不能自己手写一份合集清单。

    改之前的面板是模板里写死的 6 条泳道，每条挑 3 篇代表作 ——
    覆盖不了全站，而且每加一个合集都要改模板。
    现在合集清单来自 ``site.data.learning``：模板里不该再出现
    硬编码的泳道定义（``var lanes``、``pathPrefix``、``cats:``）。
    """
    text = HOME_PANEL.read_text(encoding="utf-8")
    assert "site.data.learning" in text, (
        "首页学习路径面板没有读 site.data.learning —— 合集清单应该来自生成的数据"
    )
    assert "track.id" in text, (
        "首页面板的合集链接应该由 track.id 拼出来，每个合集链到自己那一页"
    )
    for stale in ("var lanes =", "pathPrefix", "cats:"):
        assert stale not in text, (
            "首页面板里还留着旧的硬编码泳道定义（{}）—— 改用 site.data.learning".format(stale)
        )


def test_the_homepage_panel_renders_every_track_with_clickable_stages():
    """首页面板画全部当前合集，卡上系列牌可点直达该系列锚点。

    2026-12-10 三级导航定稿：首页（合集入口 + 全部系列卡）→ 合集
    （``/learning/``）→ 系列页（L1–Lxx）。守卫盯三件事：

    1. 模板的数据源是 ``tracks``（全部当前合集）—— 不精选；
    2. 卡上的系列牌链到**系列独立页**（点某个 L1 跳到那个系列的页面）；
    3. 每张卡有「进入合集」提示与整卡链接（拉伸链接）。
    """
    text = HOME_PANEL.read_text(encoding="utf-8")
    assert "_lpData.tracks" in text, (
        "首页面板没有读 tracks —— 全部当前合集都要展示")
    assert "stage.id + '/'" in text, (
        "系列牌没有链到系列独立页 —— 「点某个 L1 跳到那个系列」不成立")
    assert "进入合集" in text, "卡上没有「进入合集」提示"
    assert "lane-card__link" in text, (
        "卡上没有拉伸链接 —— 整卡「进入合集」失效")


def test_article_titles_carry_no_yaml_escape(classified):
    """标题里不该留着 YAML 的转义反斜杠。

    front matter 是 YAML：``title: "...数据库\\"脱颖而出\\""`` 里的 ``\\"``
    只是一个转义序列，YAML 解析出来的标题是 ``…"脱颖而出"``（没有反斜杠）。
    谁要是把原文照抄进 Markdown 链接文字，末尾就多出一个孤零零的
    ``\\``，marked 解析不出这个链接 —— 整行退化成纯文本，页面上那条文章
    就点不开了（这题里就有一篇：``database-selection-dimensions``）。
    """
    tracks, _ = classified
    bad = []
    for track in tracks:
        for stage in track["stages"]:
            for post in stage["posts"]:
                if "\\" in post["title"]:
                    bad.append("{} —— {}".format(post["rel"], post["title"]))
    assert not bad, (
        "这些标题里还留着 YAML 转义的反斜杠：\n" + "\n".join("  " + b for b in bad)
    )


def test_a_yaml_escaped_title_comes_back_clean(tool):
    """标题按 YAML 解析，而不是照抄原文。

    这条针对的是**构建产物**里的标题：sync 把标题写成 YAML 双引号串，
    引号被转义成 ``\\"``。生成器读 ``source/_posts/`` 时必须用 YAML 的
    规则把它还原回来。

    顺带钉住「解标题只有一份实现」：生成器借的是 sync 的解析器，
    不是自己另写一份 ``.strip('"')``。
    """
    fm = 'title: "当我们在说\\"数据库\\"的时候 —— 从用户的视角拆解"'
    assert tool._front_matter_title(fm) == '当我们在说"数据库"的时候 —— 从用户的视角拆解'

    # 单引号串：'' 是转义的单引号
    assert tool._front_matter_title("title: 'It''s here'") == "It's here"

    # 裸标量：引号只是正文的一部分，# 之后是 YAML 注释
    assert tool._front_matter_title("title: 裸标题 # 注释") == "裸标题"

    # 末尾的转义引号不能把反斜杠留下来 —— 这就是那个「链接点不开」的坑
    assert "\\" not in tool._front_matter_title('title: "结尾有\\"引号\\""')


def test_the_rendered_article_links_are_well_formed(tool, rules, classified):
    """渲染出来的每一条文章链接都要是**一条**能解析的链接。

    链接文字以反斜杠结尾时，marked 会把 ``]`` 也吞进链接文字，
    整行变成纯文本 —— 分类器说「这篇在 L7」，页面上一条链接都没有。
    """
    tracks, _ = classified
    for track in tracks:
        for line in tool.render_track(track).splitlines():
            if not line.startswith("- ["):
                continue
            m = re.match(r"^- \[(.*)\]\(([^)]*)\)", line)
            assert m, "这条链接 marked 解析不了：{}".format(line[:120])
            assert not m.group(1).endswith("\\"), (
                "链接文字以反斜杠结尾，marked 解析不出来：{}".format(line[:120])
            )


def _unescaped_markdown_chars(text: str) -> str:
    """扫出**没被转义**的 Markdown 语法字符（跳过 ``\\x`` 这种转义序列）。"""
    found = []
    i = 0
    while i < len(text):
        if text[i] == "\\" and i + 1 < len(text):
            i += 2
            continue
        if text[i] in "[]()`*":
            found.append(text[i])
        i += 1
    return "".join(found)


def test_a_title_containing_markdown_cannot_form_a_nested_link(tool):
    """标题里自带 Markdown 链接时，链接文字必须整体转义。

    站内有一篇的标题是 ``[kali](https://so.csdn.net/...)搭建docker``。
    原样放进链接文字，Markdown 会把里面的 ``[...]()`` 重新解析一遍，
    渲染出**嵌套的 ``<a>``** —— 那不是合法 HTML，浏览器会把里层的链接
    提出来，外层的文章链接就断了。
    """
    escaped = tool._md_escape("[kali](https://so.csdn.net/so/search?q=kali)搭建docker")
    assert not _unescaped_markdown_chars(escaped), (
        "链接文字里还有没转义的 Markdown 语法字符：{}".format(escaped)
    )


def test_no_rendered_link_text_carries_raw_markdown(tool, rules, classified):
    """渲染出来的每一条链接，链接文字里都不能有裸的 Markdown 语法字符。"""
    tracks, _ = classified
    offenders = []
    for track in tracks:
        for line in tool.render_track(track).splitlines():
            if not line.startswith("- ["):
                continue
            m = re.match(r"^- \[(.*)\]\(([^)]*)\)", line)
            if not m:
                continue
            bad = _unescaped_markdown_chars(m.group(1))
            if bad:
                offenders.append("{} —— {}".format(bad, line[:100]))
    assert not offenders, (
        "这些链接文字里有裸的 Markdown 语法字符：\n"
        + "\n".join("  " + o for o in offenders)
    )


def test_the_generated_data_describes_every_track(tool, rules, classified):
    """``source/_data/learning.json`` 是首页面板的唯一数据来源。

    它必须给每个合集都备齐：id / 标题 / 图标 / 简介 / 文章数 / 链接，
    以及系列清单（每个合集的系列数加起来 = 它的文章数）。
    首页面板照着这份数据画，缺一项首页就少一块。

    2026-12-03：首页只画**当前**合集，历史的那六条装在 ``history`` 里
    （它们的数据也要给出去 —— 首页那个入口上的数字就是从这儿读的）。
    """
    tracks, _ = classified
    data = tool.build_data(tracks, sum(t["count"] for t in tracks),
                           rules.get("history"))
    current = [t for t in tracks if not t["historical"]]
    archived = [t for t in tracks if t["historical"]]

    assert data["total"] == sum(t["count"] for t in tracks)
    assert len(data["tracks"]) == len(current)

    for entry, track in zip(data["tracks"], current):
        assert entry["id"] == track["id"]
        assert entry["title"] == track["title"]
        assert entry["icon"], "合集 {} 没有图标".format(track["id"])
        assert entry["summary"], "合集 {} 没有简介".format(track["id"])
        assert entry["count"] == track["count"]
        assert entry["url"].endswith("/learning/{}/".format(track["id"]))
        assert entry["stages"], "合集 {} 没有系列".format(track["id"])
        assert sum(s["count"] for s in entry["stages"]) == entry["count"], (
            "合集 {} 的系列文章数加起来对不上".format(track["id"])
        )

    # 历史的那一块：条目齐全，篇数加起来 = 历史合集的总篇数
    assert "history" in data, "数据里没有历史学习路径这一块"
    history = data["history"]
    assert len(history["tracks"]) == len(archived)
    assert history["count"] == sum(t["count"] for t in archived)
    assert history["stage_count"] == sum(len(t["stages"]) for t in archived)
    assert history["url"].endswith("/learning/history/")
    for entry, track in zip(history["tracks"], archived):
        assert entry["id"] == track["id"]
        assert entry["title"] == track["title"]
        assert entry["count"] == track["count"]
        assert entry["stage_count"] == len(track["stages"])
        assert entry["url"].endswith("/learning/{}/".format(track["id"]))


def test_the_generated_data_keeps_all_tracks_and_the_stage_limit(tool,
                                                                 rules,
                                                                 classified):
    """``learning.json``：合集一份不少，系列一段不少，上限原样透传。

    * ``tracks`` 必须是**全部当前合集**、每条的 ``stages`` 必须是全部系列
      —— 总览页按 tracks 列目录，归档页按 stages 反查每篇文章的合集与
      颜色，少一段就有一篇文章查不到归属；
    * ``home_stage_limit``（卡上系列牌的全局上限）原样透传，模板和
      「更多 N 个系列」都按它折。

    两条别搞混：数据全，展示的牌少。守卫把这两条分别钉死。
    """
    tracks, _ = classified
    current = [t for t in tracks if not t.get("historical")]
    data = tool.build_data(tracks, sum(t["count"] for t in tracks),
                           rules.get("history"),
                           rules.get("home_stage_limit"))

    assert len(data["tracks"]) == len(current), (
        "learning.json 的 tracks 是 {} 条，当前合集有 {} 条 —— 总览页目录"
        "不全".format(len(data["tracks"]), len(current)))
    entries = {e["id"]: e for e in data["tracks"]}
    for track in current:
        entry = entries[track["id"]]
        assert len(entry["stages"]) == len(track["stages"]), (
            "合集 {} 在数据里只剩 {} 个系列（全部 {} 个）—— 归档页会有一批"
            "文章查不到合集".format(track["id"], len(entry["stages"]),
                                  len(track["stages"])))

    # 卡上系列牌的上限（全局默认）原样透传，模板/守卫都按它折「更多」。
    limit = rules.get("home_stage_limit")
    assert data.get("home_stage_limit") == limit, (
        "home_stage_limit={!r}，规则表说的是 {!r}".format(
            data.get("home_stage_limit"), limit))


# ------------------------------------------- 5.5 历史学习路径（2026-12-03 分组）


def test_the_rules_table_splits_current_and_historical_tracks(rules):
    """规则表分两层：``tracks`` 是当前的，``history.tracks`` 是历史的。

    两层的合集 id 不能重 —— 重了的话同一篇文章可能被两条规则同时命中，
    而「先命中先算」意味着谁排在前面谁赢，另一个合集就悄悄空掉。
    """
    current = rules.get("tracks") or []
    history = rules.get("history") or {}
    archived = history.get("tracks") or []

    assert current, "规则表里一条当前合集都没有"
    assert archived, "规则表里没有历史合集（history.tracks 是空的）"

    current_ids = {t["id"] for t in current}
    archived_ids = {t["id"] for t in archived}
    overlap = current_ids & archived_ids
    assert not overlap, "这些合集同时出现在当前和历史两处：{}".format(
        "、".join(sorted(overlap)))

    assert history.get("title"), "历史学习路径没有标题"
    assert history.get("summary"), "历史学习路径没有一句话简介"


def test_the_history_page_lists_every_historical_track(tool, rules, classified):
    """历史学习路径那一页要把六条历史合集都列出来 —— 它们是二级页面。"""
    tracks, _ = classified
    archived = [t for t in tracks if t["historical"]]
    page = tool.render_history(archived, rules.get("history"))
    for track in archived:
        assert "/learning/{}/".format(track["id"]) in page, (
            "历史学习路径页里没有 {} 这个合集".format(track["id"])
        )
        assert track["title"] in page, (
            "历史学习路径页里没有 {} 的标题".format(track["id"])
        )
    assert "/learning/" in page, "历史页没有回到总览的链接"


def test_the_homepage_data_hides_the_historical_tracks(tool, rules, classified):
    """首页数据里不能混进历史合集。

    首页面板照着 ``tracks`` 画卡片 —— 历史合集混进去，就等于把
    「已经不再更新的内容」继续摆在门面上。
    """
    tracks, _ = classified
    data = tool.build_data(tracks, sum(t["count"] for t in tracks),
                           rules.get("history"))
    archived_ids = {t["id"] for t in tracks if t["historical"]}
    home_ids = {t["id"] for t in data["tracks"]}
    assert not (home_ids & archived_ids), (
        "首页数据里混进了历史合集：{}".format(
            "、".join(sorted(home_ids & archived_ids))))


def test_the_homepage_column_count_follows_the_card_count(tool):
    """首页卡片网格的列数是**算出来的**，不是写死的。

    卡片数会变（加一个合集、加一个系列），列数写死就会漂。这条守卫盯三件事：

    1. 挑列数的算法在 2..16 张卡之间都落在 **2..4**（2026-12-10 收上限：
       一排放五个太密，读者反馈）；
    2. 卡片数除以列数**余 1** 时，最后一张卡（按排序规矩是压底的
       platform-meta）跨整行（模板 ``lane-card--span``）—— 不算孤卡，
       但跨行机制必须真的在模板和样式表里；
    3. 列数写进数据里，由模板交给样式表 —— 样式表那边读的是变量。
    """
    ejs = (REPO_ROOT / "themes" / "matery" / "layout"
           / "_partial" / "learning-path.ejs").read_text(encoding="utf-8")
    css = (REPO_ROOT / "themes" / "matery" / "source" / "css" / "tech.css").read_text(
        encoding="utf-8")
    assert "lane-card--span" in ejs, (
        "模板里没有 lane-card--span —— 余 1 时最后一张卡不跨整行，会出孤卡")
    assert ".lane-card--span" in css, (
        "样式表里没有 .lane-card--span 规则 —— 模板的跨行类名没有落地")

    for count in range(2, 17):
        columns = tool._column_count(count)
        assert 2 <= columns <= 4, (
            "{} 张卡选了 {} 列，超出 2..4 的范围".format(count, columns))
        rows = -(-count // columns)
        # 四行是上限：再多面板就自己滚了（overflow: auto），内容不丢，
        # 只是读者要在面板里滑一下。这个上限到 16 张卡才够用 ——
        # 今天是 13 个合集（第 13 张跨整行）。
        assert rows <= 4, "{} 张卡排了 {} 行，超出预期".format(count, rows)

    # 列数要跟着卡片数变，不能是一个常数
    counts = {tool._column_count(n) for n in range(2, 17)}
    assert len(counts) > 1, "列数不随卡片数变化 —— 写死了"


def test_the_generated_data_covers_every_article_for_the_archive_lookup(tool, rules,
                                                                      classified):
    """归档页的反查表要覆盖**每一篇**文章 —— 当前合集与历史合集都得在。

    归档页靠 ``learning.json`` 反查「文章 → 合集/系列」：查得到，卡片上
    才有合集链接（→ ``/learning/<合集>/``）、系列文字和按合集上色。
    查不到，那篇文章在归档页上就三样都没有 —— 而站上一半的文章属于
    历史合集。

    这条守卫盯的是**覆盖率**：``tracks`` 与 ``history.tracks`` 合起来
    必须覆盖全站每一篇。2026-12-03 分层时，``tracks`` 一下子少了一半，
    而当时的守卫只查「模板读了 learning.json」，查不出覆盖率 ——
    545 篇历史文章会悄悄失去合集标签。
    """
    tracks, _ = classified
    data = tool.build_data(tracks, sum(t["count"] for t in tracks),
                           rules.get("history"))

    covered = set()
    for entry in list(data["tracks"]) + list(data["history"]["tracks"]):
        for stage in entry["stages"]:
            for post in stage["posts"]:
                covered.add(post["url"])

    expected = {p["url"] for t in tracks for s in t["stages"] for p in s["posts"]}
    missing = expected - covered
    assert not missing, (
        "这些文章在归档页的反查表里查不到（没有合集链接也没有配色）：\n"
        + "\n".join("  " + url for url in sorted(missing)[:20]))
    assert len(covered) == len(expected), (
        "反查表覆盖了 %d 篇，全站有 %d 篇" % (len(covered), len(expected)))


def test_the_homepage_panel_does_not_double_the_mount_prefix():
    """模板里的站内链接必须是**原始路径**，前缀交给 url_for 加。

    这不是假想的问题，是真踩过的：镜像站挂在 ``/blog/`` 下，
    生成器算出来的 ``_rooted_path()`` 已经带了前缀
    （``/blog/learning/history/``），模板再把它丢给 ``url_for``，
    就成了 ``/blog/blog/learning/history/`` —— 404。
    仓库里已经因为同一个原因修过一次（归档合集链接套两层前缀）。

    所以这里盯两件事：

    1. 模板里 ``url_for('...')`` 的字面量路径**不带**挂载点前缀；
    2. 模板不拿**数据里已经带前缀**的 url 去 url_for。
    """
    panel = HOME_PANEL.read_text(encoding="utf-8")
    literals = re.findall(r"url_for\(\s*'([^']*)'", panel)
    assert literals, "模板里一个 url_for 都没找到 —— 解析方式坏了"
    for path in literals:
        assert "/blog/" not in path, (
            "模板里的链接 %s 已经带了挂载点前缀，再经 url_for 会套两层" % path)
    # 数据里的 url 是生成器用 _rooted_path() 算的，镜像站上已带前缀。
    # 任何拿它去 url_for 的写法（_lpHistory.url、_lpData.history.url…）
    # 都会套两层 —— 这里按「参数里有 .url 就报错」来拦，不挑写法。
    calls = re.findall(r"url_for\(([^)]*)\)", panel)
    assert calls, "模板里一个 url_for 都没找到 —— 解析方式坏了"
    for argument in calls:
        assert ".url" not in argument, (
            "模板里 url_for(%s) 拿的是数据里的 url —— 那是生成器用 "
            "_rooted_path() 算的，镜像站上已经带前缀，再 url_for 会套两层"
            % argument.strip())


def test_the_history_page_links_use_the_same_prefix_convention():
    """历史页里的合集链接与总览页的历史入口必须指向同一个地址。

    两处都用生成器的 ``_rooted_path()``（Markdown 链接不经 url_for），
    所以前缀只加一次。这条守卫盯的是「前缀不会被套两层」。
    """
    rules = json.loads(RULES_FILE.read_text(encoding="utf-8"))
    history_id = (rules.get("history") or {}).get("id", "history")
    expected = site_root.rooted_path("/learning/%s/" % history_id)
    assert expected.endswith("/learning/%s/" % history_id), (
        "历史页的地址形状不对：%s" % expected)
    assert expected.count("/blog/") <= 1, "前缀套了两层：%s" % expected



    """样式表不许写死列数 —— 它读的是模板给的 ``--lane-columns``。"""
    css = (REPO_ROOT / "themes" / "matery" / "source" / "css" / "tech.css").read_text(
        encoding="utf-8")
    panel = HOME_PANEL.read_text(encoding="utf-8")
    assert "var(--lane-columns" in css, (
        "样式表没有读 --lane-columns —— 列数被写死了，加合集就会排成孤卡")
    assert "--lane-columns" in panel, (
        "模板没有把列数交给样式表")


def test_the_workflow_builds_the_learning_path_in_both_jobs():
    """Both jobs must build it: the primary domain and the Pages mirror.

    It has to run *after* the content sync (it reads ``source/_posts/``)
    and *before* ``hexo generate`` (the pages have to be in the output).
    In the Pages job it must also run after the ``root:`` rewrite, or
    the links in the generated pages would be missing the ``/blog``
    prefix.
    """
    text = WORKFLOW.read_text(encoding="utf-8")
    steps = re.findall(r"- name: (.*?)\n(?:.*\n)*?\s*run: (.*?)\n", text)
    names = [name.strip() for name, _ in steps]
    assert names.count("Build learning path") == 2, (
        "两个 job（主站 + GitHub Pages）都要跑生成器，实际出现了 {} 次".format(
            names.count("Build learning path"))
    )

    for name, run in steps:
        if name.strip() != "Build learning path":
            continue
        assert "build-learning-path.py" in run


def test_the_learning_pages_are_built_after_the_content_sync():
    """Ordering: sync → learning path → hexo generate."""
    text = WORKFLOW.read_text(encoding="utf-8")
    sync_at = text.index("python3 tools/sync-hexo.py")
    learning_at = text.index("python3 tools/build-learning-path.py")
    generate_at = text.index("npx hexo generate")
    assert sync_at < learning_at < generate_at, (
        "生成器必须排在 sync 之后、hexo generate 之前"
    )


# --------------------------------------------------------------- 8. 多叉树


def test_a_child_stage_never_receives_a_duplicate(tool, rules, classified):
    """子阶段的文章不会同时留在父系列里（否则渲染时一篇会出现两次）。

    多叉树（2026-12-04）：系列下面可以有子阶段。父系列的 ``match``
    兜住整段，子阶段的 ``match`` 把它细分下去 —— 但一篇只能落一处。
    """
    tracks, _ = classified
    for track in tracks:
        for stage in track["stages"]:
            children = stage.get("children") or []
            if not children:
                continue
            child_rels = {p["rel"] for c in children for p in c["posts"]}
            parent_only = [p for p in stage["posts"] if p["rel"] not in child_rels]
            for p in parent_only:
                for c in children:
                    assert p not in c["posts"], (
                        "文章 {} 同时出现在父系列 {} 和子阶段 {} 里"
                        .format(p["rel"], stage["id"], c["id"]))


def test_the_track_spine_is_one_unbroken_chain(tool, rules, classified):
    """合集级主线必须是一条**首尾相接**的链。

    主线 14 篇散在十几个系列里，读者顺着读的时候最怕读到一半断了 ——
    「下一篇读什么」没有答案。段内导航解决不了这个：段与段之间还有
    断点。这里钉住的是**全局**：

    * 第一篇没有前驱，末篇没有后继；
    * 每篇**恰好**一个前驱、一个后继（首尾除外）；
    * 没有环；
    * 后继声明指向的必须是链上的文章。
    """
    tracks, _ = classified
    for track in tracks:
        spine = track.get("spine_posts") or []
        if not spine:
            continue
        rels = [p["rel"] for p in spine]
        assert len(set(rels)) == len(rels), (
            "主线里有重复的文章：{}".format(rels))

        declared = track.get("spine_next") or {}
        # 谁是谁的前驱
        successors = {}
        for rel, nxt in declared.items():
            assert rel in rels, (
                "声明了后继的 {} 不在主线上".format(rel))
            assert nxt in rels, (
                "主线 {} 的后继 {} 不在主线上".format(rel, nxt))
            assert nxt not in successors, (
                "{} 有两个前驱：{} 与 {}".format(nxt, successors[nxt], rel))
            successors[nxt] = rel
            assert rels.index(nxt) > rels.index(rel), (
                "主线 {} 的后继 {} 排在它前面 —— 主线不是有序的"
                .format(rel, nxt))

        # 首篇无前驱、末篇无后继：两头都封口，链才是完整的
        first, last = rels[0], rels[-1]
        assert first not in successors, (
            "主线第一篇 {} 竟有前驱 {}".format(first, successors[first]))
        assert last not in declared, (
            "主线末篇 {} 竟有后继 {}".format(last, declared[last]))
        # 中间的每一篇都有前驱也有后继
        for rel in rels[1:-1]:
            assert rel in successors, (
                "主线 {} 没有前驱 —— 链断在这里".format(rel))
            assert rel in declared, (
                "主线 {} 没有后继 —— 链断在这里".format(rel))


def test_the_spine_renders_prev_and_next_links(tool, rules, classified):
    """主线文章必须渲染出「上一篇 / 下一篇」——关系要看得见。

    改造前 14 篇主线一篇都没声明前驱后继，读者读到中间就断了。

    2026-12-05：合集收了系列（``display_stages``）以后，路径页上只有
    **铺开的那几段**的主线会渲染出来 —— 链还是那条 14 篇的链，但链上
    落在收起系列里的文章不在这一页。所以条数按**这一页上真正渲染了的
    主线**算：链尾在收起系列里时，最后一篇可见主线照样有「下一篇」
    （它指向链上的下一篇，那篇文章照常发布、照常可达）。
    """
    tracks, _ = classified
    pg = next(t for t in tracks if t["id"] == "postgresql")
    page = tool.render_track(pg)

    assert "上一篇" in page and "下一篇" in page, (
        "postgresql 主线没渲染出前后章导航")

    # 期望值从**规则表**算，不看渲染结果 —— 守卫要能抓住渲染器的错。
    spec = next(s for s in _all_tracks(rules) if s["id"] == "postgresql")
    chain = spec.get("spine") or []
    nxt = {r["path_exact"]: r["next"] for r in chain if r.get("next")}
    prev = {v: k for k, v in nxt.items()}

    shown, _ = _shown_and_rest(rules, pg)
    shown_ids = {s["id"] for s in shown}
    rendered = []
    for stage_spec in spec["stages"]:
        if stage_spec["id"] in shown_ids:
            rendered += _rendered_spine_rels(stage_spec)
    assert rendered, "规则表里没有可渲染的主线 —— 解析方式坏了"

    expected_next = sum(1 for r in rendered if r in nxt)
    expected_prev = sum(1 for r in rendered if r in prev)
    assert page.count("下一篇") == expected_next, (
        "「下一篇」的条数不对：这一页上渲染的主线有 {} 条后继，页面里有 "
        "{} 条".format(expected_next, page.count("下一篇")))
    assert page.count("上一篇") == expected_prev, (
        "「上一篇」的条数不对：这一页上渲染的主线有 {} 条前驱，页面里有 "
        "{} 条".format(expected_prev, page.count("上一篇")))

    # 链是首尾相接的：链头没有前驱，链尾没有后继。
    head = chain[0]["path_exact"]
    tail = chain[-1]["path_exact"]
    assert head not in prev and tail not in nxt, "主线的头尾不对"


def test_the_spine_chain_is_continuous(tool, rules, classified):
    """主线链必须首尾相接：无断链、无环、每篇至多一个后继。

    规则表里 ``spine`` 是有序的 ``path_exact`` 列表，``next`` 显式
    声明后继。断链意味着读者读到某一篇就不知道下一篇读哪篇 —— 这正是
    改造前 14 篇主线「一篇都没声明前驱后继」的问题。
    """
    tracks, _ = classified
    for track in tracks:
        for stage in track["stages"]:
            for node in [stage] + list(stage.get("children") or []):
                spine = node.get("spine_posts") or []
                if len(spine) < 2:
                    continue
                rels = [p["rel"] for p in spine]
                assert len(set(rels)) == len(rels), (
                    "主线里有重复的文章：{}".format(rels))
                # 后继必须落在同一条主线上，且指向后面的文章
                declared = node.get("spine_next") or {}
                for i, p in enumerate(spine):
                    nxt = declared.get(p["rel"])
                    if nxt is None:
                        continue
                    assert nxt in rels, (
                        "主线 {} 的后继 {} 不在同一条主线上"
                        .format(p["rel"], nxt))
                    assert rels.index(nxt) > i, (
                        "主线 {} 的后继 {} 排在它前面 —— 主线不是有序的"
                        .format(p["rel"], nxt))


def test_every_leaf_has_exactly_one_role(tool, rules, classified):
    """叶子只有三种角色：主线 / 专题 / 素材，每篇恰好一个。

    「关系梳理清楚」的落点就在这儿：一篇文章要么在主线上（有前驱
    与后继），要么是独立深潜的专题，要么是内部设计稿 / 分支解读 /
    选型对比这类素材。角色不定的文章，读者不知道该怎么读它。
    """
    tracks, _ = classified
    roles = ("spine", "topic", "material")
    for track in tracks:
        for stage in track["stages"]:
            for node in [stage] + list(stage.get("children") or []):
                for p in node.get("posts") or []:
                    assert p.get("tier") in roles, (
                        "{} 的角色是 {!r}，不是三种之一".format(
                            p["rel"], p.get("tier")))


def test_the_spine_articles_are_all_marked_as_spine(tool, rules, classified):
    """主线上的文章，角色必须是「主线」。

    主线是靠 ``spine`` 声明的；角色标记漏了的话，「主线章节」那一节
    里会出现没有角色的条目，渲染时会被当成专题排到「延伸阅读」去 ——
    顺序就乱了。
    """
    tracks, _ = classified
    pg = next(t for t in tracks if t["id"] == "postgresql")
    spine_rels = {p["rel"] for p in pg["spine_posts"]}
    assert spine_rels, "postgresql 没有主线文章"

    roles = {}
    for stage in pg["stages"]:
        for node in [stage] + list(stage.get("children") or []):
            for p in node.get("posts") or []:
                roles[p["rel"]] = p.get("tier")

    wrong = [r for r in spine_rels if roles.get(r) != "spine"]
    assert not wrong, (
        "这些主线文章的角色不是「主线」：{}".format(wrong))
    # 反过来：标成主线的，必须真的在主线上
    stray = [r for r, role in roles.items()
             if role == "spine" and r not in spine_rels]
    assert not stray, (
        "这些文章标成了「主线」却不在主线链上：{}".format(stray))


def test_the_stage_table_links_to_the_series_pages(tool, classified):
    """路径页「系列一览」表里的每个 Lxx 都链到**系列独立页**。

    三级导航系列级：系列表是目录，目录条目直达
    ``/learning/<合集>/<系列>/``（由 tools/build-knowledge.py pages 生成）。
    """
    tracks, _ = classified
    for track in tracks:
        page = tool.render_track(track)
        for s in track["stages"]:
            if not s["posts"]:
                continue
            assert "[**{0}**](/learning/{1}/{0}/)".format(
                s["id"], track["id"]) in page, (
                "合集 {} 的系列表里 {} 没有链到系列页".format(track["id"], s["id"]))


def test_the_substage_table_links_into_the_series_page(tool, classified):
    """「子阶段一览」表链到系列页里**那个子阶段**的锚点。

    四级导航闭合：合集页 → 系列页 → 子阶段 → 文档。锚点由
    tools/build-knowledge.py pages 生成（``<a id="stage-<子阶段 id>">``）。
    """
    tracks, _ = classified
    checked = 0
    for track in tracks:
        page = tool.render_track(track)
        for s in track["stages"]:
            for c in s.get("children") or []:
                link = "[**{0}**](/learning/{1}/{2}/#stage-{0})".format(
                    c["id"], track["id"], s["id"])
                assert link in page, (
                    "合集 {} 的子阶段表里 {} 没有链到系列页的子阶段锚点".format(
                        track["id"], c["id"]))
                checked += 1
    assert checked, "规则表里一个子阶段都没有 —— 这条守卫白跑了"


def test_the_collection_page_renders_the_pilot_editorial_sections(tool, classified):
    """合集主页的策展段落（§5.3）：边界/先修/相邻合集，缺数据则降级。

    Phase 2 试点：postgresql 的 collection JSON 填了边界、先修与相邻合集
    （pgvector 延伸 / linux-kernel 先修），页面对应渲染；没有策展数据的
    合集（redis）这些段落整段不渲染 —— 不编内容。
    """
    tracks, _ = classified
    by_id = {t["id"]: t for t in tracks}

    pg_page = tool.render_track(by_id["postgresql"])
    assert "## 主题边界" in pg_page, "试点合集缺主题边界段"
    assert "架构与进程" in pg_page and "SQL 零基础语法入门" in pg_page, (
        "主题边界段没有覆盖 include/exclude")
    assert "## 先修知识" in pg_page and "熟悉 Linux 命令行" in pg_page, (
        "试点合集缺先修知识段")
    assert "## 相邻合集" in pg_page and "pgvector" in pg_page, (
        "试点合集缺相邻合集段")
    assert "已归档" not in pg_page, "active 合集不该出现归档标记"

    redis_page = tool.render_track(by_id["redis"])
    assert "## 主题边界" not in redis_page and "## 先修知识" not in redis_page, (
        "redis 没有策展数据 —— 边界/先修段不该出现（不编内容）")


def test_the_start_here_chain_covers_the_spine_exactly_once(tool, classified):
    """「从这里开始」的主线分组表就是整条主线链：一章不多、一章不少、一次。

    展示优化方案（design/PostgreSQL合集展示优化方案.md §4.2）：25 章
    按学习阶段分组展示，组是导航标签，不改章序。渲染器按 ``spine`` 的
    链序出表 —— 这里钉三件事：分组表逐行等于主线链（顺序含在内）；
    组标题数等于 ``spine_groups`` 数；分组声明（每组 ``ends_with``）
    能把链切干净 —— 切不干净渲染器会**降级**成一张不分组的长表，
    策展写错了这里必须红，不能靠降级蒙混过关。

    条目刻意用**表格**而不是 ``- [标题](地址) — 分类`` 清单：链上的
    每章已经在各自主线小节里列过一次，表格表达的是「索引」语义，
    「每篇恰好一次」守卫的清单口径不被搅浑。
    """
    tracks, _ = classified
    pg = next(t for t in tracks if t["id"] == "postgresql")
    page = tool.render_track(pg)

    assert "## 从这里开始" in page, "缺「从这里开始」段"
    assert "按主题查阅" in page and 'id="series-map"' in page, "缺「按主题查阅」入口"
    assert 'id="start-chain"' in page, "缺主线锚点"

    spine_rels = [p["rel"] for p in pg["spine_posts"]]
    spine_urls = [p["url"] for p in pg["spine_posts"]]
    rows = re.findall(r"^\| \d+ \| \[[^\]]*\]\(([^)]*)\) \|", page, re.M)
    assert rows == spine_urls, (
        "主线分组表与主线链不一致：表 {} 行，链 {} 章".format(
            len(rows), len(spine_urls)))

    groups = pg["spine_groups"]
    assert len(groups) == 6, "主线应分成六组，实为 {}".format(len(groups))
    titles = re.findall(r"^### ([^L\s][^\n]*)$", page, re.M)
    for g in groups:
        assert g["title"] in titles, "缺分组标题：{}".format(g["title"])
    slices = tool._chain_group_slices(groups, spine_rels)
    assert slices is not None, (
        "spine_groups 的 ends_with 切不干净主线链 —— 渲染器降级成了长表，"
        "策展数据要修")

    # 「专题与参考」与「阅读约定」同批落地；条目各就各位。
    assert "## 专题与参考" in page and "## 阅读约定" in page, "缺专题/阅读约定段"
    highlight_urls = []
    for s in pg["stages"]:
        for node in [s] + list(s.get("children") or []):
            for p in node.get("posts") or []:
                highlight_urls.append(p["rel"])
    for h in pg["highlights"]:
        assert h["path_exact"] in highlight_urls, (
            "highlights 指向不存在的文章：{}".format(h["path_exact"]))

    # 没写策展的合集不渲染这三段 —— 不给别的合集编内容。
    redis_page = tool.render_track(next(t for t in tracks if t["id"] == "redis"))
    assert "从这里开始" not in redis_page and "阅读约定" not in redis_page, (
        "redis 没有主线分组策展 —— 这些段不该出现")


def test_the_llm_dev_nav_entry_renders_route_and_task_sections(tool, rules,
                                                               classified):
    """llm-dev 的导航入口（大模型开发展示优化方案 §4.1）。

    合集入口从逐篇目录切成路线导航：选择入口 / 推荐路线 / 按任务跳转
    三段从规则表策展渲染；``stage-<id>`` 锚点照旧输出 —— 文章页面包屑
    在没有系列页时的回退地址是 ``/learning/<cid>/#stage-<id>``，锚点消失
    会让回退落空。这里钉五件事：

    1. 三段都渲染、页内锚点互指（#route / #tasks 真实存在）；
    2. route 的层恰好盖住全部系列、一期一次 —— 准备阶段 + 工程主线 +
       贯穿能力就是把 L0–L8 摆完，多一个少一个都是路线撒谎；
    3. entry_points 与 task_entries 指向的系列真实存在；
    4. 入口不列文章，全量目录（全部文章页）必须在页上可达；
    5. 没写导航策展的合集（redis）三段整段不出现 —— 不编内容。
    """
    tracks, _ = classified
    by_id = {t["id"]: t for t in tracks}
    track = by_id["llm-dev"]
    page = tool.render_track(track)

    assert "## 选择入口" in page, "缺「选择入口」段"
    assert "## 推荐路线" in page and 'id="route"' in page, "缺「推荐路线」段"
    assert "## 按任务跳转" in page and 'id="tasks"' in page, "缺「按任务跳转」段"
    for anchor in ("#route", "#tasks"):
        assert "](%s)" % anchor in page, "入口锚点 %s 没有被选择入口引用" % anchor

    # stage 锚点：面包屑回退地址要落得住。
    for s in track["stages"]:
        assert '<a id="stage-%s"></a>' % s["id"] in page, (
            "缺系列锚点 stage-{}".format(s["id"]))

    # route 恰好盖住全部系列、一期一次（数据从规则表读，不 import 工具）。
    spec = {s["id"]: s for s in _all_tracks(rules)}["llm-dev"]
    route_ids = [r["id"] for layer in spec["route"]["layers"]
                 for r in layer.get("stages") or []]
    assert sorted(route_ids) == sorted(s["id"] for s in track["stages"]), (
        "推荐路线没有恰好盖住全部系列：{}".format(route_ids))
    stage_ids = {s["id"] for s in track["stages"]}
    for ep in spec["entry_points"]:
        if ep.get("series"):
            assert ep["series"] in stage_ids, (
                "选择入口指向不存在的系列：{}".format(ep["series"]))
    for te in spec["task_entries"]:
        assert te["series"] in stage_ids, (
            "按任务跳转指向不存在的系列：{}".format(te["series"]))

    # 导航出口：入口不列文章，全量目录必须可达。
    assert "/learning/llm-dev/all/" in page, "导航入口缺全部文章页链接"

    # 没写导航策展的合集不渲染这些段 —— 不给别的合集编内容。
    redis_page = tool.render_track(next(t for t in tracks if t["id"] == "redis"))
    for section in ("## 选择入口", "## 推荐路线", "## 按任务跳转"):
        assert section not in redis_page, (
            "redis 没有导航策展 —— {} 不该出现".format(section))


def test_archived_collections_carry_an_archive_marker(tool, classified):
    """归档合集的页面要有明确的归档标记（维护状态 §5.3）。"""
    tracks, _ = classified
    archived = [t for t in tracks if t.get("historical")]
    assert archived, "fixture 里没有历史合集"
    page = tool.render_track(archived[0])
    assert "已归档" in page, "归档合集的页面没有归档标记"


def test_same_day_articles_follow_the_series_index_order(tool, tmp_path, monkeypatch):
    """同一天落的文章按系列目录页章节表定序，不按路径字典序。

    ``<slug>/index.md`` 形态的文章没法靠文件名编号。一个系列一次落三篇
    （起步 / 进阶 / 深挖）是常态，按字典序会把深挖文排到起步文前面——
    gpu-systems L3 真发生过：matmul 排在 perf-analysis 之前，线上系列页
    跟着错，作者手改派生 json 又被知识树幂等测试打回。章节表是 agent.md
    写明的阅读序正本，平局交给它。
    """
    monkeypatch.setattr(tool, "DOCS_DIR", tmp_path)
    tool._SERIES_INDEX_POS.clear()
    series = tmp_path / "source-tracks" / "demo" / "L3-tuning"
    series.mkdir(parents=True)
    # 章节表故意反着字母序写：起步文 slug 字母序反而在后。
    # 引用块里链到 zzz-unlisted：它若被当成章节表的一行，就会插到同日组最前面。
    (series / "_index.md").write_text(
        "# 性能调优\n\n"
        "> 顺带一提 [引用块里的链接不是章节表](./zzz-unlisted/index.md)\n\n"
        "## 本系列文章\n\n"
        "- [起步文](./perf-analysis/index.md) —— 起步文\n"
        "- [深挖文](./matmul-tiles/index.md) —— 深挖文\n"
        "- [编号文](./01-numbered.md) —— 附：带编号的\n",
        encoding="utf-8")
    base = "source-tracks/demo/L3-tuning/"
    posts = [
        {"rel": base + "matmul-tiles.md", "date": "2026-12-06"},   # 字母序最前
        {"rel": base + "perf-analysis.md", "date": "2026-12-06"},
        {"rel": base + "zzz-unlisted.md", "date": "2026-12-06"},   # 没登记：排在登记了的之后
        {"rel": base + "aaa-earlier.md", "date": "2026-12-01"},    # 更早的日期仍然最先
        {"rel": base + "01-numbered.md", "date": "2026-12-06"},
    ]
    order = [p["rel"].rsplit("/", 1)[-1][:-3] for p in sorted(posts, key=tool.sort_key)]
    assert order == ["01-numbered", "aaa-earlier", "perf-analysis",
                     "matmul-tiles", "zzz-unlisted"], order
    # 缓存按系列目录键入；清掉再读一次结论不变（幂等）。
    tool._SERIES_INDEX_POS.clear()
    assert [p["rel"].rsplit("/", 1)[-1][:-3] for p in sorted(posts, key=tool.sort_key)] == order
