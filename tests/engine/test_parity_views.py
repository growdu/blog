"""博客视图成员/顺序/URL 新旧对照（详设 §10-2 阶段 2 退出条件之二）。

**对照什么**
----------------
- 合集视图：新 ``collection_views``（已解析）投影成旧 ``build_data`` 的
  ``learning.json`` 形状，与 ``tests/engine/golden/data/learning.json``
  （旧 ``build_data`` 冻结快照）**逐键对照**——成员集合、顺序、展示
  标题、URL 键全部相等；
- 路线视图：新 ``journey_views``（已解析）与旧 ``build-journey.py``
  （load_module，照抄 build-journey 自己的做法）对同一输入的期成员
  /顺序/``first_read`` 对照；年份分布函数对照。

**URL 键怎么换算**
--------------------
新视图成员的规范键是 docs 相对路径；对照时换算回旧空间的 permalink 键：

1. 路径：``rel_path → flat_slug``（= 旧 ``source/_posts`` 不带扩展名
   相对路径，换算规则正本见 test_parity_classification 的 docstring；
   这里只需 ``flat_slug`` 一个字段）；
2. 日期：``record.date``（两侧逐篇相等的实证在 test_parity_classification）；
3. permalink 键：``tools/site_root.permalink(date, flat_slug)``——**直接
   用旧函数本身**（含挂载点前缀与 ``urllib.parse.quote`` 编码语义），
   不在新侧重写第二份。

**已裁决的唯一标题差异**
--------------------
723/724 展示标题零差异；唯一差异
``source-tracks/postgresql/L14-replication-logical/postgresql-reorder-buffer-code-analysis``
（旧链被 sync 剥引号正则吃掉标题末尾的引号）逐字钉在
``KNOWN_TITLE_DIFFS``（与 test_parity_classification 共享同一事实），
成员集合、顺序、URL 键不受影响。

golden == 旧链现算的幂等守卫在 ``test_golden_matches_live_old_chain``：
它红说明 source/ 产物过期（先 ``npm run sync`` 再动视图）。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from collections import Counter
from pathlib import Path

import pytest

from blog_builder.config import load_platform_config
from blog_builder.content.discover import scan_content
from blog_builder.content.organization import load_rules, organize_records
from blog_builder.views import collection_views, home_panel_columns, journey_views

REPO = Path(__file__).resolve().parents[2]
GOLDEN_LEARNING = REPO / "tests" / "engine" / "golden" / "data" / "learning.json"

#: 整组测试依赖真实 ``source/_posts``（旧链产物 + load_module 旧脚本）。
#: CI 的引擎单测步在 sync 之前无此产物，整组跳过（同 test_golden_baseline）。
pytestmark = pytest.mark.skipif(
    not (REPO / "source" / "_posts").is_dir(),
    reason="需要真实 source/_posts（先 npm run sync）；CI 无此产物时跳过",
)

#: 唯一已裁决标题差异（posts rel（= flat_slug）→ (旧标题, 新标题)；
#: 正本见 test_parity_classification.KNOWN_TITLE_DIFFS 的注释）。
KNOWN_TITLE_DIFFS: dict[str, tuple[str, str]] = {
    "source-tracks/postgresql/L14-replication-logical/postgresql-reorder-buffer-code-analysis": (
        'reorderbuffer.c 源码深度解析:PostgreSQL 逻辑复制的"事务重组引擎',
        'reorderbuffer.c 源码深度解析:PostgreSQL 逻辑复制的"事务重组引擎"',
    ),
}


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def site_root():
    """旧 ``tools/site_root.py``（permalink/rooted_path 的语义正本）。"""
    return _load_module(REPO / "tools" / "site_root.py", "site_root_parity")


@pytest.fixture(scope="module")
def lp_module():
    return _load_module(REPO / "tools" / "build-learning-path.py", "bld_lp_views")


@pytest.fixture(scope="module")
def old_learning(lp_module):
    """旧侧现算：classify + build_data —— golden 的同款产物。"""
    rules = json.loads((REPO / "data" / "learning-path.json").read_text(encoding="utf-8"))
    posts = lp_module.read_posts(REPO / "source" / "_posts")
    tracks, unclassified = lp_module.classify(posts, rules)
    assert not unclassified
    data = lp_module.build_data(tracks, len(posts), rules.get("history") or {},
                                rules.get("home_stage_limit"))
    return {"data": data, "posts": {p["rel"]: p for p in posts}}


@pytest.fixture(scope="module")
def golden():
    return json.loads(GOLDEN_LEARNING.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def new_side():
    config, _cfg_diags = load_platform_config("data")
    records, _disc_diags = scan_content(
        REPO / "docs", dict(config.date_overrides.mapping))
    filled, result = organize_records(records, load_rules())
    collections = collection_views(config, result, filled)
    journeys = journey_views(config, result, filled)
    return config, filled, collections, journeys


@pytest.fixture(scope="module")
def history_ids(new_side) -> set[str]:
    config, _filled, _c, _j = new_side
    return {t.id for t in config.learning_path.history.tracks}


@pytest.fixture(scope="module")
def records_by_rel(new_side) -> dict[str, object]:
    _config, filled, _c, _j = new_side
    return {r.rel_path: r for r in filled if r.kind == "post"}


@pytest.fixture(scope="module")
def records_by_flat(records_by_rel) -> dict[str, object]:
    return {r.flat_slug: r for r in records_by_rel.values()}


def _url_key(record, site_root) -> str:
    """成员引用换算回旧空间：permalink(date, flat_slug)（旧函数本身）。"""
    return site_root.permalink(record.date, record.flat_slug)


def test_golden_matches_live_old_chain(old_learning, golden):
    """golden == 旧链现算（幂等守卫）：红了先 ``npm run sync`` 再看视图。"""
    assert old_learning["data"] == golden


# ---------------------------------------------------------------------------
# 合集视图 vs golden learning.json（逐键）
# ---------------------------------------------------------------------------


def _project_track(view, history: bool, site_root, records_by_rel) -> dict:
    """新合集视图 → 旧 ``_track_data`` 形状（成员引用换算回旧 URL 键）。"""
    data = {
        "id": view.id,
        "title": view.title,
        "icon": view.icon,
        "summary": view.summary,
        "count": sum(len(s.members) for s in view.sections),
        "url": site_root.rooted_path("/learning/%s/" % view.id),
        "stages": [
            {
                "id": s.id,
                "title": s.title,
                "goal": s.goal,
                "count": len(s.members),
                "posts": [
                    {
                        "title": records_by_rel[m.rel_path].title,
                        "url": _url_key(records_by_rel[m.rel_path], site_root),
                    }
                    for m in s.members
                ],
            }
            for s in view.sections
        ],
    }
    if history:
        data["stage_count"] = len(view.sections)
    return data


def _expected_title_diffs(site_root, records_by_flat) -> list[tuple[str, str, str]]:
    """KNOWN_TITLE_DIFFS 的键是 posts rel（= flat_slug）→ 用 flat 映射取记录。"""
    return [
        (site_root.permalink(records_by_flat[rel].date, rel), old_title, new_title)
        for rel, (old_title, new_title) in KNOWN_TITLE_DIFFS.items()
    ]


def _assert_tracks_equal(projected, golden_tracks, site_root, records_by_rel,
                         records_by_flat) -> list[tuple[str, str, str]]:
    """逐键 + 逐篇对照：id/title/icon/summary/count/url、系列的
    id/title/goal/count、成员顺序（URL 键相等）与展示标题
    （唯一已裁决差异 = KNOWN_TITLE_DIFFS）。"""
    assert [(t["id"], t["url"]) for t in projected] == [
        (t["id"], t["url"]) for t in golden_tracks]
    title_diffs: list[tuple[str, str, str]] = []
    for new_track, old_track in zip(projected, golden_tracks):
        for key in ("id", "title", "icon", "summary", "count", "url"):
            assert new_track[key] == old_track[key], (
                f"track {old_track['id']}.{key}: "
                f"{new_track[key]!r} != {old_track[key]!r}")
        assert len(new_track["stages"]) == len(old_track["stages"])
        for new_stage, old_stage in zip(new_track["stages"], old_track["stages"]):
            for key in ("id", "title", "goal", "count"):
                assert new_stage[key] == old_stage[key], (
                    f"{old_track['id']}/{old_stage['id']}.{key}: "
                    f"{new_stage[key]!r} != {old_stage[key]!r}")
            assert len(new_stage["posts"]) == len(old_stage["posts"])
            for new_post, old_post in zip(new_stage["posts"], old_stage["posts"]):
                # URL 键同时是成员集合与顺序的见证（键含日期与全路径）。
                assert new_post["url"] == old_post["url"], (
                    f"成员/顺序/URL 不一致：新 {new_post['url']!r} vs 旧 {old_post['url']!r}")
                if new_post["title"] != old_post["title"]:
                    title_diffs.append((new_post["url"], old_post["title"],
                                        new_post["title"]))
    return title_diffs  # 调用方对照 _expected_title_diffs（差异只在它所在的轨道表里）


def test_collection_views_members_order_titles_urls_zero_diff(
        golden, new_side, history_ids, site_root, records_by_rel, records_by_flat):
    """合集视图逐键零差异：total/columns/home_stage_limit/history 元信息 +
    当前与历史合集的成员集合、顺序、URL、标题。"""
    config, _filled, collections, _journeys = new_side
    current = [v for v in collections if v.id not in history_ids]
    archived = [v for v in collections if v.id in history_ids]

    current_data = [_project_track(v, history=False, site_root=site_root,
                                   records_by_rel=records_by_rel) for v in current]
    archived_data = [_project_track(v, history=True, site_root=site_root,
                                    records_by_rel=records_by_rel) for v in archived]
    meta = config.learning_path.history
    data = {
        "total": len(records_by_rel),
        "columns": home_panel_columns(len(current)),
        "home_stage_limit": config.learning_path.home_stage_limit,
        "tracks": current_data,
        "history": {
            "id": meta.id,
            "title": meta.title,
            "summary": meta.summary,
            "count": sum(t["count"] for t in archived_data),
            "stage_count": sum(len(v.sections) for v in archived),
            "url": site_root.rooted_path("/learning/history/"),
            "tracks": archived_data,
        },
    }

    assert data["total"] == golden["total"] == 724
    assert data["columns"] == golden["columns"] == 4
    assert data["home_stage_limit"] == golden["home_stage_limit"] == 8
    for key in ("id", "title", "summary", "count", "stage_count", "url"):
        assert data["history"][key] == golden["history"][key], f"history.{key}"
    current_diffs = _assert_tracks_equal(data["tracks"], golden["tracks"], site_root,
                                         records_by_rel, records_by_flat)
    history_diffs = _assert_tracks_equal(data["history"]["tracks"],
                                         golden["history"]["tracks"],
                                         site_root, records_by_rel, records_by_flat)
    # 唯一已裁决标题差异出现在当前合集（postgresql 在 tracks，不在 history）。
    assert current_diffs == _expected_title_diffs(site_root, records_by_flat)
    assert history_diffs == []


def test_the_single_known_title_difference(old_learning, new_side, site_root, records_by_flat):
    """唯一标题差异逐字钉住（根因与裁决见
    test_parity_classification.KNOWN_TITLE_DIFFS 注释）。"""
    rel = next(iter(KNOWN_TITLE_DIFFS))
    old_title, new_title = KNOWN_TITLE_DIFFS[rel]
    assert old_learning["posts"][rel]["title"] == old_title
    assert records_by_flat[rel].title == new_title
    # flat_slug == posts rel，URL 键不受标题影响。
    assert site_root.permalink(records_by_flat[rel].date, rel) == _url_key(
        records_by_flat[rel], site_root)


def test_every_post_appears_in_exactly_one_section(new_side, records_by_rel):
    """全量语料的成员化完备性：724 篇 post 恰好出现在一个系列成员表里
    （重复/遗漏在这里爆；旧 total 由此对上）。"""
    _config, _filled, collections, _journeys = new_side
    seen: Counter = Counter()
    for view in collections:
        for section in view.sections:
            for member in section.members:
                seen[member.rel_path] += 1
    assert sum(seen.values()) == len(records_by_rel) == 724
    assert set(seen) == set(records_by_rel)
    assert max(seen.values()) == 1


# ---------------------------------------------------------------------------
# 路线视图 vs build-journey collect()（期成员/顺序/first_read/年份分布）
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def old_journey():
    bj = _load_module(REPO / "tools" / "build-journey.py", "bld_journey_parity")
    return bj.collect()


def test_journey_views_periods_zero_diff(old_journey, new_side, records_by_rel):
    """期成员集合、顺序、年份分布逐期零差异（正本 = 旧 collect）。"""
    _config, _filled, _collections, journeys = new_side
    assert [v.id for v in journeys] == [p["id"] for p in old_journey["periods"]]

    for view, old_period in zip(journeys, old_journey["periods"]):
        assert view.id == old_period["id"]
        assert view.title == old_period["title"]
        assert view.goal == old_period["goal"]
        assert view.can_do == old_period["can_do"]
        # 期成员顺序：新 items 的 flat_slug 序 == 旧 seen_posts 的 rel 序。
        new_rels = [records_by_rel[m.rel_path].flat_slug for m in view.items]
        old_rels = [p["rel"] for p in old_period["posts"]]
        assert new_rels == old_rels, f"期 {view.id} 的成员/顺序不一致"
        # 年份分布函数对照（正本 = collect 的 Counter(p["date"][:4])）。
        assert dict(view.year_distribution) == dict(old_period["years"])
        assert sum(n for _y, n in view.year_distribution) == old_period["count"]


def _resolve_first_read(old_period, post_by_rel):
    """旧 ``resolve_first_read`` 的落点重放（候选清单照抄旧实现）。"""
    out = []
    for item in old_period.get("first_read", []):
        key = item["path"]
        stem = key.rsplit(".", 1)[0]
        candidates = [stem, stem + "-html"]
        if stem.rsplit("/", 1)[-1] == "index":
            candidates.append(stem.rsplit("/", 1)[0])
        post = next((post_by_rel[c] for c in candidates if c in post_by_rel), None)
        assert post is not None, f"first_read {key} 在语料里找不到"
        out.append((post["rel"], item.get("why", "")))
    return out


def test_journey_first_read_zero_diff(old_journey, new_side, records_by_rel):
    """first_read 落点与理由逐条零差异。

    旧键本来就是 docs 相对路径（``resolve_first_read`` 的注释明文），
    新侧按规范键取记录；对照走 flat_slug（旧 posts rel == 新记录
    flat_slug，即 test_parity_classification 实证的换算）。
    """
    _config, _filled, _collections, journeys = new_side
    post_by_rel = {p["rel"]: p for p in old_journey["posts"]}
    for view, old_period in zip(journeys, old_journey["periods"]):
        expected = _resolve_first_read(old_period, post_by_rel)
        actual = [
            (records_by_rel[f.rel_path].flat_slug, f.why)
            for f in view.first_read
        ]
        assert actual == expected, f"期 {view.id} 的 first_read 不一致"
