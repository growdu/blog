"""新旧路径组织逐篇对照（详设 §10-2 阶段 2 退出条件之一；开发计划 PR-5）。

**对照什么**
----------------
旧侧语义正本 = ``tools/build-learning-path.py`` 的 ``match_rule`` /
``classify``（按 §2.3-4 只作迁移对照）；对**真实 ``source/_posts``**
（golden 快照冻结的同一产物）跑归类。新侧 = ``scan_content(docs)`` +
``organize_records``（v0 规则）。逐篇断言：

1. 旧 collection == 新 ``path_segments[0]``；
2. 旧 series（按 ``stage.dir`` 对齐）== 新 ``path_segments[1]``；
3. 旧 ``fallback_posts``（守卫人群）为空，且新侧没有止步合集层的
   post（ORG-002 人群 = 各合集直属 ``_index.md``，kind=index，不在
   旧 classify 语料里）；
4. 展示日期逐篇相等（视图/URL 对照的前置事实）。

**两个路径空间怎么换算（docstring 即映射规则，正本 = sync-hexo 源码）**
--------------------------------------------------------------------
``docs/`` 相对路径（新规范键，带扩展名）→ ``source/_posts`` 相对路径
（旧 ``read_posts`` 的 ``rel``，不带扩展名），由 sync-hexo 的落盘改名
规则决定：

- ``_index.md`` / ``_index.html`` / ``_index.htm`` 不落盘
  （``process`` L1638 直接 return False——``kind=index``，144 篇，不进
  旧 classify）；
- 页面束 ``<父>/<包>/index.md`` → ``_posts/<父>/<包>.md``
  （``process`` L1684-1687：``name = basename(dirname(filepath))``、
  ``parent = dirname(fdir)``）；
- 其余 ``.md`` 原名落盘（``process`` L1689），``.html``/``.htm`` 文件名
  加 ``-html`` 后缀（``process_html`` L1784-1788，Hexo 7 会用文件名 slug
  覆盖 front matter slug，后缀防 permalink 相撞）；
- ``read_posts`` L178 读回时 ``with_suffix("")`` 去扩展名 → ``rel``。

这个函数在引擎里已有正本：``discover.flat_slug_for``——所以**换算 =
``DocumentRecord.flat_slug``**，本文件实证「每篇旧归类产物都能映射到
唯一新记录」：``{r.flat_slug | kind=post}`` 与旧 ``{p["rel"]}`` 双向
相等且无撞键（旧链自己的 ``corpus_mismatch`` 守卫也在 CI 钉这件事，
这里是引擎侧的独立见证）。反向（posts rel → docs rel）不单射——
``a/b/c`` 可能来自 ``a/b/c.md`` 或页面束 ``a/b/c/index.md``——所以
对照只走 flat_slug 方向，path_exact 类规则的对齐属 PR-6（loader 不对
齐两张表是 PR-2 钉住的事实，见 test_config_parity）。

**子阶段（children）层的对照裁决**
------------------------------------
简报假设「旧 child == path_segments[2]」在真实语料上**不成立**（见
``test_child_grouping_is_not_directory_aligned``：子阶段是 path_exact
的**策展分组**，跨目录收篇；55 篇子阶段文章没有第三层目录、263 篇
有第三层目录的文章不属于任何子阶段）。子阶段层的权威源在知识树登记
（``documents/<合集>-<系列>.json`` 的 ``stage_id``），对照见
``test_child_layer_matches_knowledge_registry``——184 篇双向零差异。
裁决建议已写进 PR-5 报告：改对照假设（子阶段不属路径组织），不改实现。

数字钉住（724/184/144/19/55/263/116/23）随语料漂移：docs/ 变化后与
PR-4 的语料冒烟（test_organization）一起更新。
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

REPO = Path(__file__).resolve().parents[2]

#: 整组测试依赖真实 ``source/_posts``（旧链产物，golden 冻结的同一产物）。
#: CI 的引擎单测步跑在 sync 之前、没有 ``source/``，此时整组跳过；
#: 本机跑过 ``npm run sync`` 才参与（与 test_golden_baseline 同款纪律）。
pytestmark = pytest.mark.skipif(
    not (REPO / "source" / "_posts").is_dir(),
    reason="需要真实 source/_posts（先 npm run sync）；CI 无此产物时跳过",
)

#: 已知且已裁决的标题差异（2026-12-13 全量对照的唯一一条）：
#: sync 的 ``process`` L1646 用 ``^title:\\s*["']?(.+?)["']?\\s*$`` 剥引号，
#: 把标题**末尾属于标题本身的 ``"`` 也吃掉了**（docs fm 是裸标量
#: ``title: reorderbuffer.c ...的"事务重组引擎"``，末引号是内容）。
#: 新链读作者原题不剥内容引号 → 两侧差一个收尾引号。URL 不受影响
#: （permalink 的 :title 取文件名 slug）。裁决建议见 PR-5 报告。
KNOWN_TITLE_DIFFS: dict[str, tuple[str, str]] = {
    "source-tracks/postgresql/L14-replication-logical/postgresql-reorder-buffer-code-analysis": (
        'reorderbuffer.c 源码深度解析:PostgreSQL 逻辑复制的"事务重组引擎',
        'reorderbuffer.c 源码深度解析:PostgreSQL 逻辑复制的"事务重组引擎"',
    ),
}


def _load_module(path: Path, name: str):
    """按路径加载 tools/ 旧脚本（照抄 build-journey.load_module 的做法；
    build-learning-path 自己会 ``sys.path.insert`` tools/ 以 import
    site_root）。"""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def old_side():
    """旧侧：read_posts(source/_posts) + classify —— 真实产物的归类。"""
    lp = _load_module(REPO / "tools" / "build-learning-path.py", "bld_lp_parity")
    rules = json.loads((REPO / "data" / "learning-path.json").read_text(encoding="utf-8"))
    posts = lp.read_posts(REPO / "source" / "_posts")
    tracks, unclassified = lp.classify(posts, rules)
    return lp, posts, tracks, unclassified


@pytest.fixture(scope="module")
def new_side():
    """新侧：scan_content(docs) + organize_records（含 content_topics 回填）。

    ``file_for`` 用 discover 的诊断 file 约定（仓库相对，即 ``docs/<rel>``）
    ——与 CLI 的 ORG 域接线一致，诊断才能被白名单按 file 匹配。
    """
    config, _cfg_diags = load_platform_config("data")
    records, _disc_diags = scan_content(
        REPO / "docs", dict(config.date_overrides.mapping))

    def diag_file(rel: str) -> str:
        abs_path = REPO / "docs" / rel
        try:
            return abs_path.relative_to(REPO).as_posix()
        except ValueError:
            return f"docs/{rel}"

    filled, result = organize_records(records, load_rules(), file_for=diag_file)
    return config, filled, result


@pytest.fixture(scope="module")
def old_assignment(old_side) -> dict[str, dict]:
    """旧归类逐篇视图：posts rel → {track, stage, dir, child, fallback}。"""
    _lp, _posts, tracks, _unclassified = old_side
    assignment: dict[str, dict] = {}
    for track in tracks:
        for stage in track["stages"]:
            fallback_rels = set(stage.get("fallback_posts", []))
            child_of = {
                p["rel"]: child["id"]
                for child in stage.get("children", [])
                for p in child["posts"]
            }
            for post in stage["posts"]:
                rel = post["rel"]
                assert rel not in assignment, f"旧链把 {rel} 归了两次"
                assignment[rel] = {
                    "track": track["id"],
                    "stage": stage["id"],
                    "dir": None,
                    "child": child_of.get(rel),
                    "fallback": rel in fallback_rels,
                    "date": post["date"],
                    "title": post["title"],
                }
    return assignment


@pytest.fixture(scope="module")
def stage_dirs(new_side) -> dict[tuple[str, str], str]:
    """旧规则表的 (合集 id, 系列 id) → 系列 dir（与 path_segments 对齐的键）。"""
    config, _filled, _result = new_side
    lp = config.learning_path
    out: dict[tuple[str, str], str] = {}
    for track in list(lp.tracks) + list(lp.history.tracks):
        for stage in track.stages:
            out[(track.id, stage.id)] = stage.dir
    return out


# ---------------------------------------------------------------------------
# 语料映射：docs/ ↔ source/_posts（映射规则见模块 docstring）
# ---------------------------------------------------------------------------


def test_posts_space_corpus_maps_bijectionally(old_side, new_side):
    """每篇旧归类产物都能映射到唯一新记录（双向集合相等 + 无撞键）。

    换算规则（模块 docstring 有 sync-hexo 行号正本）：新记录的
    ``flat_slug`` 就是旧 ``read_posts`` 的 ``rel``。反向不单射
    （``a/b/c`` 可能来自单文件或页面束），对照只走本方向。
    """
    _lp, posts, _tracks, unclassified = old_side
    _config, records, _result = new_side
    by_flat: dict[str, list] = {}
    for record in records:
        if record.kind == "post":
            by_flat.setdefault(record.flat_slug, []).append(record)
    old_rels = {p["rel"] for p in posts}
    collisions = {rel: recs for rel, recs in by_flat.items() if len(recs) > 1}
    assert collisions == {}
    assert not unclassified
    assert old_rels == set(by_flat)
    assert len(old_rels) == len(posts) == 724
    # kind=index 的 144 篇目录元数据不进旧 classify（_index 不落盘）。
    assert sum(1 for r in records if r.kind == "index") == 144


def test_display_dates_zero_diff(old_assignment, new_side):
    """展示日期逐篇相等（旧 fm date vs 新记录 date；视图/URL 对照的前置）。

    新侧必须带 date-overrides（discover 不自己读 data/）——全量 724 篇
    命中 override，两侧同源。
    """
    _config, records, _result = new_side
    by_flat = {r.flat_slug: r for r in records if r.kind == "post"}
    diffs = [
        (rel, info["date"], by_flat[rel].date)
        for rel, info in old_assignment.items()
        if info["date"] != by_flat[rel].date
    ]
    assert diffs == []
    assert {r.date_source for r in by_flat.values()} == {"override"}


def test_display_titles_zero_diff_except_one_known_case(old_assignment, new_side):
    """展示标题 723/724 零差异；唯一差异 = KNOWN_TITLE_DIFFS（根因与
    裁决建议见其注释；成员集合/顺序/URL 不受影响，视图侧对照见
    test_parity_views）。"""
    _config, records, _result = new_side
    by_flat = {r.flat_slug: r for r in records if r.kind == "post"}
    diffs = {
        rel: (info["title"], by_flat[rel].title)
        for rel, info in old_assignment.items()
        if info["title"] != by_flat[rel].title
    }
    assert diffs == KNOWN_TITLE_DIFFS


# ---------------------------------------------------------------------------
# 逐篇对照：collection / series / fallback
# ---------------------------------------------------------------------------


def test_collection_and_series_segments_zero_diff(old_assignment, new_side, stage_dirs):
    """逐篇：旧 collection == path_segments[0]、旧 series(dir) == [1]。

    724/724 篇零差异——旧 classify 的「track_match 前缀 + stage.match
    前缀/精确」在新模型里就是目录链（views/blog.py docstring 的对应表）。
    全部旧文章都有 ≥2 层段（没有止步合集层的 post）。
    """
    _config, records, result = new_side
    trails = {t.rel_path: t for t in result.trails}
    by_flat = {r.flat_slug: r for r in records if r.kind == "post"}

    collection_diffs: list[tuple[str, str, str]] = []
    series_diffs: list[tuple[str, str, str]] = []
    shallow: list[str] = []
    for rel, info in old_assignment.items():
        segments = trails[by_flat[rel].rel_path].path_segments
        if len(segments) < 2:
            shallow.append(rel)
            continue
        if segments[0] != info["track"]:
            collection_diffs.append((rel, info["track"], segments[0]))
        if segments[1] != stage_dirs[(info["track"], info["stage"])]:
            series_diffs.append((rel, info["stage"], segments[1]))
    assert collection_diffs == []
    assert series_diffs == []
    assert shallow == []


def test_fallback_population_is_empty_on_both_sides(old_assignment, new_side):
    """旧守卫 fallback_posts 为空；新侧没有止步合集层的 post（ORG-002 人群）。"""
    assert [rel for rel, info in old_assignment.items() if info["fallback"]] == []
    _config, records, result = new_side
    posts_by_rel = {r.rel_path: r for r in records if r.kind == "post"}
    org002 = [d for d in result.diagnostics if d.code == "ORG-002"]
    assert len(org002) == 19  # 人群 = 各合集直属 _index.md（kind=index）
    assert all(d.file.removeprefix("docs/") not in posts_by_rel for d in org002)
    assert {r.kind for r in records if f"docs/{r.rel_path}" in {d.file for d in org002}} == {"index"}


def test_content_topics_are_wired_back_by_organize_records(new_side):
    """organize_records 的回填接线：724 篇 post 的 content_topics 非空，
    且等于获胜规则的 topics（= path_segments 末段目录名）。"""
    _config, records, result = new_side
    trails = {t.rel_path: t for t in result.trails}
    posts = [r for r in records if r.kind == "post"]
    assert all(r.content_topics for r in posts)
    assert all(
        r.content_topics == trails[r.rel_path].content_topics
        for r in posts
    )
    assert all(len(r.content_topics) == 1 for r in posts)  # v0：获胜规则单 topic


# ---------------------------------------------------------------------------
# 子阶段层：策展分组 ≠ 目录链（对照假设裁决的实证）
# ---------------------------------------------------------------------------


def _old_child_map(old_side) -> dict[str, str]:
    _lp, _posts, tracks, _unclassified = old_side
    return {
        p["rel"]: child["id"]
        for track in tracks
        for stage in track["stages"]
        for child in stage.get("children", [])
        for p in child["posts"]
    }


def test_child_layer_matches_knowledge_registry(old_side, new_side):
    """子阶段层零差异（双向 184 篇）：旧 children 分组 == 知识树登记
    documents 的 ``stage_id``（子阶段权威源；PR-11 做字段盘点裁决）。"""
    config, records, _result = new_side
    registry: dict[str, str] = {}
    for doc_file in config.knowledge.documents:
        for item in doc_file.items:
            if item.stage_id:
                assert item.source.startswith("docs/")
                registry[item.source[len("docs/"):]] = item.stage_id
    by_flat = {r.flat_slug: r for r in records if r.kind == "post"}
    old_child = _old_child_map(old_side)

    diffs = [
        (rel, child, registry.get(by_flat[rel].rel_path))
        for rel, child in old_child.items()
        if registry.get(by_flat[rel].rel_path) != child
    ]
    assert diffs == []
    assert len(old_child) == len(registry) == 184
    # 反向：登记里带 stage_id 的条目都有旧 children 归属（无多无人少）。
    registry_rels = {rel for rel in registry if rel in {r.rel_path for r in records}}
    assert registry_rels == {by_flat[rel].rel_path for rel in old_child}


def test_child_grouping_is_not_directory_aligned(old_side, new_side):
    """简报假设「旧 child == path_segments[2]」被语料否证的实证（钉住）。

    子阶段是 path_exact 的策展分组，跨目录收篇：
    - 55 篇子阶段文章的 trail 只有 2 层段（直接躺在系列目录下的单文件
      与页面束）；
    - 263 篇有第三层目录的文章不属于任何子阶段（第三层多数是
      ``learning-path/`` 等写作工作目录，不是读者分组）；
    - (子阶段, 第三层目录) 组合 116 种 < 184 篇，23 个子阶段横跨 >1 个
      第三层目录——两个方向都不是单射。
    裁决建议（PR-5 报告）：改对照假设——子阶段不属路径组织，其权威源
    在知识树登记（见上一条测试），不改实现。
    """
    _config, records, result = new_side
    trails = {t.rel_path: t for t in result.trails}
    by_flat = {r.flat_slug: r for r in records if r.kind == "post"}
    old_child = _old_child_map(old_side)

    child_without_third = [
        rel for rel in old_child if len(trails[by_flat[rel].rel_path].path_segments) < 3
    ]
    posts_by_flat = set(by_flat)
    third_without_child = [
        flat for flat, record in by_flat.items()
        if len(trails[record.rel_path].path_segments) >= 3 and flat not in old_child
    ]
    pairs = {
        (old_child[flat], trails[by_flat[flat].rel_path].path_segments[2])
        for flat in old_child
        if len(trails[by_flat[flat].rel_path].path_segments) >= 3
    }
    third_per_child: Counter = Counter(c for c, _t in pairs)
    spanning = {c: n for c, n in third_per_child.items() if n > 1}

    assert len(child_without_third) == 55
    assert len(third_without_child) == 263
    assert len(pairs) == 116 and pairs  # 组合数 < 子阶段文章数 → 不是单射
    assert len(spanning) == 23
    assert set(old_child) <= posts_by_flat
