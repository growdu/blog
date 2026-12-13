"""views/ 的单元测试（详设 §11.1 views 行 + PR-5 交付物）。

覆盖矩阵（详设 §11.1「views」行的必测用例，按 §4.3 视图结构适配）：

- 视图顺序：合集/系列声明序进 ``order``；系列成员按「编号文件按编号在前、
  其余按日期」排序（移植旧 sort_key，平手序用 flat_slug = 旧 posts 空间
  路径——两个空间的字符串序不同，见 blog.py ``_view_order_key`` docstring）；
- 首页卡片：habits 步骤 → 卡片逐字段投影；卡片网格列数上限策略
  （``home_panel_columns``，2..4、行数少优先、余 1 不罚）；
- 多个视图引用同一文档：允许（§4.3 明文），VIEW 域不报；
- ``first_read`` 解析：journey.json 的 path 原文就是 docs 规范键，投影
  原样保留，存在性由 validate_views 查（VIEW-001）；
- 年份分布：成员日期按年计数、升序元组；
- 视图校验：VIEW-001（引用不存在文档路径）/ VIEW-002（同一页面入口
  重复注册——跨视图重复允许）/ VIEW-003（排序值冲突）各触发样例；
- 成员引用二选一约束（rel_path / topic 恰好一个非空）。

夹具全部合成（不读真实 data/，保证单元层失败可定位）；真实语料的
新旧对照在 test_parity_classification.py / test_parity_views.py。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from blog_builder.config import (
    FirstReadItem,
    HabitLink,
    HabitStep,
    Habits,
    History,
    JourneyConfig,
    LearningPathConfig,
    Period,
    PlatformConfig,
    Stage,
    Track,
)
from blog_builder.content.model import DocumentRecord
from blog_builder.content.organization import (
    OrganizationResult,
    OrganizationTrail,
)
from blog_builder.diagnostics import exit_code
from blog_builder.views import (
    BlogCollectionView,
    BlogSectionView,
    HomeView,
    JourneyFirstRead,
    JourneyView,
    ViewMember,
    breadcrumb_view,
    collection_views,
    home_panel_columns,
    home_view,
    journey_views,
    validate_views,
)
from blog_builder.views.blog import (
    DEFAULT_VIEWS_FILE,
    VIEW_DANGLING_REF_CODE,
    VIEW_DUPLICATE_ENTRY_CODE,
    VIEW_ORDER_CONFLICT_CODE,
)


# ---------------------------------------------------------------------------
# 夹具小工具（合成配置与合成语料）
# ---------------------------------------------------------------------------


def _record(rel: str, date: str = "2026-01-01 00:00:00", title: str | None = None,
            flat: str | None = None) -> DocumentRecord:
    return DocumentRecord(
        rel_path=rel,
        kind="post",
        title=title or (flat or rel).rsplit("/", 1)[-1],
        date=date,
        date_source="git",
        body="",
        flat_slug=flat or rel.removesuffix(".md").removesuffix(".html"),
    )


def _trail(rel: str, segments: tuple[str, ...]) -> OrganizationTrail:
    return OrganizationTrail(
        rel_path=rel,
        content_topics=(segments[-1],) if segments else (),
        path_segments=segments,
        matched_rules=(),
        status="matched" if segments else "unmatched",
    )


def _stage(sid: str, sdir: str) -> Stage:
    return Stage(id=sid, dir=sdir, title=f"系列 {sid}", goal=f"{sid} 目标")


def _track(tid: str, stages: tuple[Stage, ...]) -> Track:
    return Track(id=tid, title=f"合集 {tid}", icon="fas fa-x", summary=f"{tid} 摘要",
                 audience="读者", goal=f"{tid} 目标", stages=stages)


def _config(tracks=(), history_tracks=(), periods=(), optional=None,
            habits=None, home_stage_limit=8) -> PlatformConfig:
    lp = LearningPathConfig(
        file="data/learning-path.json",
        home_stage_limit=home_stage_limit,
        tracks=tuple(tracks),
        history=(History(id="history", title="历史学习路径",
                         tracks=tuple(history_tracks))
                 if history_tracks else None),
    )
    journey = (JourneyConfig(file="data/journey.json", periods=tuple(periods),
                             optional=optional)
               if (periods or optional) else None)
    return PlatformConfig(config_dir="data", learning_path=lp,
                          journey=journey, habits=habits)


def _rel_paths(members):
    return [m.rel_path for m in members]


def _period(pid: str, refs=("t1/S1",), first_read=()) -> Period:
    return Period(id=pid, title=f"第 {pid} 期", goal=f"{pid} 目标",
                  can_do=f"{pid} 能做什么", stages=tuple(refs),
                  first_read=tuple(first_read) or None)


def _resolved(trails: list[OrganizationTrail], records: list[DocumentRecord]):
    return (OrganizationResult(trails=tuple(trails), diagnostics=()), records)


# ---------------------------------------------------------------------------
# 成员引用约束（base.ViewMember）
# ---------------------------------------------------------------------------


def test_view_member_requires_exactly_one_reference():
    with pytest.raises(ValueError):
        ViewMember()
    with pytest.raises(ValueError):
        ViewMember(rel_path="a.md", topic="a/b")


def test_view_member_identity_uses_the_reference():
    assert ViewMember(rel_path="a.md").identity == "a.md"
    assert ViewMember(topic="a/b").identity == "a/b"


# ---------------------------------------------------------------------------
# 合集视图：声明序、主题引用、成员展开与排序
# ---------------------------------------------------------------------------


def test_collection_views_unresolved_topic_refs():
    config = _config(tracks=[_track("t1", (_stage("S1", "s1-dir"), _stage("S2", "s2-dir")))],
                     history_tracks=[_track("h1", (_stage("H1", "h1-dir"),))])
    views = collection_views(config)
    assert [v.id for v in views] == ["t1", "h1"]  # 当前在前、历史在后
    t1 = views[0]
    assert (t1.title, t1.icon, t1.summary, t1.audience, t1.goal) == (
        "合集 t1", "fas fa-x", "t1 摘要", "读者", "t1 目标")
    assert [s.id for s in t1.sections] == ["S1", "S2"]
    assert [s.order for s in t1.sections] == [0, 1]
    # 未解析形态：每个系列一个主题引用（限定链 = 合集 id / 系列目录）。
    assert [m.topic for s in t1.sections for m in s.members] == ["t1/s1-dir", "t1/s2-dir"]
    assert all(m.rel_path is None for s in t1.sections for m in s.members)
    # 合集级 members = 系列引用的按序并集去重。
    assert [m.topic for m in t1.members] == ["t1/s1-dir", "t1/s2-dir"]
    assert views[1].sections[0].members[0].topic == "h1/h1-dir"


def test_collection_views_resolved_expansion_and_order():
    config = _config(tracks=[_track("t1", (_stage("S1", "s1"),))])
    records = [
        _record("t1/s1/01-b.md", date="2026-03-01 00:00:00"),
        _record("t1/s1/2-a.md", date="2026-05-01 00:00:00"),
        _record("t1/s1/10-c.md", date="2026-01-01 00:00:00"),
        _record("t1/s1/no-number.md", date="2026-02-01 00:00:00"),
        _record("t1/other/x.md", date="2026-01-01 00:00:00"),  # 别的系列，不收
    ]
    trails = [
        _trail("t1/s1/01-b.md", ("t1", "s1")),
        _trail("t1/s1/2-a.md", ("t1", "s1")),
        _trail("t1/s1/10-c.md", ("t1", "s1")),
        _trail("t1/s1/no-number.md", ("t1", "s1")),
        _trail("t1/other/x.md", ("t1", "other")),
    ]
    (view,) = collection_views(config, *_resolved(trails, records))
    section = view.sections[0]
    # 编号文件按编号在前（01 < 2 < 10，不是字典序），无编号按日期。
    assert [m.rel_path for m in section.members] == [
        "t1/s1/01-b.md", "t1/s1/2-a.md", "t1/s1/10-c.md", "t1/s1/no-number.md",
    ]
    assert [m.order for m in section.members] == [0, 1, 2, 3]
    assert all(m.topic is None and m.rel_path for m in section.members)
    assert _rel_paths(view.members) == _rel_paths(section.members)


def test_view_order_tiebreak_uses_flat_slug_not_rel_path():
    """同日期平手时按旧 posts 空间路径（flat_slug）定序，不按 docs 路径。

    ``x/b`` vs ``x/b-2``：posts 空间 "b" < "b-2"；docs 空间
    ``x/b-2.md`` < ``x/b/index.md``（``-`` < ``/``）——两空间反序，
    旧链定义在 posts 空间。
    """
    config = _config(tracks=[_track("t1", (_stage("S1", "s1"),))])
    records = [
        _record("x/b-2.md", date="2026-01-01 00:00:00"),
        _record("x/b/index.md", date="2026-01-01 00:00:00", flat="x/b"),
    ]
    trails = [_trail("x/b-2.md", ("t1", "s1")), _trail("x/b/index.md", ("t1", "s1"))]
    (view,) = collection_views(config, *_resolved(trails, records))
    assert [m.rel_path for m in view.sections[0].members] == [
        "x/b/index.md", "x/b-2.md"]


def test_resolved_views_require_both_organization_and_records():
    config = _config(tracks=[_track("t1", (_stage("S1", "s1"),))])
    with pytest.raises(ValueError):
        collection_views(config, organization=OrganizationResult(trails=(), diagnostics=()))
    with pytest.raises(ValueError):
        collection_views(config, records=[_record("a.md")])


def test_stage_without_dir_cannot_form_topic_reference():
    config = _config(tracks=[_track("t1", (Stage(id="S1", title="x"),))])
    with pytest.raises(ValueError):
        collection_views(config)


# ---------------------------------------------------------------------------
# 路线视图：系列引用、first_read、年份分布
# ---------------------------------------------------------------------------


def test_journey_views_unresolved_refs_and_first_read_passthrough():
    config = _config(
        tracks=[_track("t1", (_stage("S1", "s1-dir"), _stage("S2", "s2-dir")))],
        periods=[_period("p1", refs=("t1/S2", "t1/S1"),
                         first_read=[FirstReadItem(path="t1/s1-dir/a.md", why="起步")])],
    )
    (view,) = journey_views(config)
    assert (view.id, view.title, view.goal, view.can_do) == (
        "p1", "第 p1 期", "p1 目标", "p1 能做什么")
    assert [m.topic for m in view.items] == ["t1/s2-dir", "t1/s1-dir"]  # 声明序
    assert view.year_distribution == ()  # 未解析不携带统计
    assert [(f.rel_path, f.why) for f in view.first_read] == [("t1/s1-dir/a.md", "起步")]


def test_journey_views_resolved_items_and_year_distribution():
    config = _config(
        tracks=[_track("t1", (_stage("S1", "s1"), _stage("S2", "s2")))],
        periods=[_period("p1", refs=("t1/S2", "t1/S1"))],
    )
    records = [
        _record("t1/s1/a.md", date="2022-03-04 00:00:00"),
        _record("t1/s2/b.md", date="2018-01-01 00:00:00"),
        _record("t1/s2/c.md", date="2022-01-01 00:00:00"),
    ]
    trails = [
        _trail("t1/s1/a.md", ("t1", "s1")),
        _trail("t1/s2/b.md", ("t1", "s2")),
        _trail("t1/s2/c.md", ("t1", "s2")),
    ]
    (view,) = journey_views(config, *_resolved(trails, records))
    # 系列声明序拼接：S2 的成员（按编号/日期序）在前，S1 在后。
    assert [m.rel_path for m in view.items] == ["t1/s2/b.md", "t1/s2/c.md", "t1/s1/a.md"]
    assert [m.order for m in view.items] == [0, 1, 2]
    assert view.year_distribution == (("2018", 1), ("2022", 2))  # 升序


def test_journey_optional_period_is_a_view():
    config = _config(
        tracks=[_track("t1", (_stage("S1", "s1"),))],
        optional=_period("optional", refs=("t1/S1",)),
    )
    (view,) = journey_views(config)
    assert view.id == "optional"


def test_journey_unknown_stage_ref_is_structural_error():
    config = _config(tracks=[_track("t1", (_stage("S1", "s1"),))],
                     periods=[_period("p1", refs=("t1/GHOST",))])
    with pytest.raises(ValueError, match="GHOST"):
        journey_views(config)


def test_journey_first_read_without_path_is_structural_error():
    config = _config(tracks=[_track("t1", (_stage("S1", "s1"),))],
                     periods=[_period("p1", first_read=[FirstReadItem(path=None, why="x")])])
    with pytest.raises(ValueError, match="first_read"):
        journey_views(config)


# ---------------------------------------------------------------------------
# 首页视图与卡片策略
# ---------------------------------------------------------------------------


def _habits() -> Habits:
    return Habits(file="data/habits.json", steps=(
        HabitStep(index=1, verb="学习", hint="每天读一点", href="/learning/",
                  icon="fas fa-book-open",
                  links=(HabitLink(label="全部学习路径", href="/learning/"),)),
        HabitStep(index=2, verb="编程", hint="写出来，跑得通", href="/learning/t1/",
                  icon="fas fa-code"),
    ))


def test_home_view_cards_project_habits_steps():
    view = home_view(_config(habits=_habits()))
    assert isinstance(view, HomeView)
    assert [c.title for c in view.cards] == ["学习", "编程"]
    assert [c.summary for c in view.cards] == ["每天读一点", "写出来，跑得通"]
    assert [c.order for c in view.cards] == [1, 2]
    assert view.cards[0].href == "/learning/"
    assert view.cards[0].icon == "fas fa-book-open"
    assert [(l.label, l.href) for l in view.cards[0].links] == [
        ("全部学习路径", "/learning/")]
    assert view.cards[1].links == ()  # 没有快捷链接的步骤不强造空条目


def test_home_view_without_habits_is_empty():
    assert home_view(_config()).cards == ()


@pytest.mark.parametrize(("n", "expected"), [
    (0, 1), (1, 2), (2, 2), (3, 3), (4, 4), (5, 3), (13, 4), (14, 4),
])
def test_home_panel_columns_policy(n, expected):
    """列数落在 2..4、行数少优先、空位少优先（13 合集 → 4 列 = golden）。"""
    assert home_panel_columns(n) == expected


def test_breadcrumb_view_is_placeholder():
    assert breadcrumb_view() == ()


# ---------------------------------------------------------------------------
# 视图校验（VIEW-001 / VIEW-002 / VIEW-003）
# ---------------------------------------------------------------------------


def _one_collection(members_by_section: dict[str, list[ViewMember]]) -> BlogCollectionView:
    sections = tuple(
        BlogSectionView(id=sid, title=sid, goal="", order=i, members=tuple(ms))
        for i, (sid, ms) in enumerate(members_by_section.items())
    )
    return BlogCollectionView(id="t1", title="t1", icon="", summary="", audience="",
                              goal="", order=0, sections=sections)


def test_validate_views_001_dangling_document_reference():
    view = _one_collection({"S1": [ViewMember(rel_path="ghost.md")]})
    diags = validate_views([view], known_paths=["real.md"])
    hits = [d for d in diags if d.code == VIEW_DANGLING_REF_CODE]
    assert len(hits) == 1
    assert hits[0].severity == "error"
    assert "ghost.md" in hits[0].message
    assert exit_code(diags) == 1  # error 阻断


def test_validate_views_001_covers_journey_first_read():
    view = JourneyView(id="p1", title="p1", goal="", can_do="",
                       first_read=(JourneyFirstRead(rel_path="ghost.md"),))
    diags = validate_views([view], known_paths=["real.md"])
    assert [d.code for d in diags] == [VIEW_DANGLING_REF_CODE]
    assert "first_read" in diags[0].message


def test_validate_views_002_duplicate_entry_within_one_view():
    view = _one_collection({"S1": [ViewMember(rel_path="a.md"), ViewMember(rel_path="a.md")]})
    diags = validate_views([view], known_paths=["a.md"])
    assert [d.code for d in diags] == [VIEW_DUPLICATE_ENTRY_CODE]
    assert diags[0].severity == "error"


def test_validate_views_002_duplicate_topic_reference():
    view = _one_collection({"S1": [ViewMember(topic="t1/s1")],
                            "S2": [ViewMember(topic="t1/s1")]})
    diags = validate_views([view], known_paths=[])
    assert [d.code for d in diags] == [VIEW_DUPLICATE_ENTRY_CODE]
    assert diags[0].json_path == "t1/S2"  # 定位到重复注册发生的容器


def test_same_document_in_multiple_views_is_allowed():
    """§4.3：同一文档允许出现在多个视图中——跨视图重复不报 VIEW-002。"""
    c1 = _one_collection({"S1": [ViewMember(rel_path="a.md")]})
    c2 = _one_collection({"S1": [ViewMember(rel_path="a.md")]})
    j = JourneyView(id="p1", title="", goal="", can_do="",
                    items=(ViewMember(rel_path="a.md", order=0),))
    diags = validate_views([c1, c2, j], known_paths=["a.md"])
    assert diags == []


def test_validate_views_003_order_conflict():
    view = _one_collection({"S1": [ViewMember(rel_path="a.md", order=3),
                                   ViewMember(rel_path="b.md", order=3)]})
    diags = validate_views([view], known_paths=["a.md", "b.md"])
    hits = [d for d in diags if d.code == VIEW_ORDER_CONFLICT_CODE]
    assert len(hits) == 1
    assert hits[0].severity == "warning"  # warning 不阻断
    assert exit_code(diags) == 0


def test_validate_views_home_cards_are_not_document_references():
    view = home_view(_config(habits=_habits()))
    assert validate_views([view], known_paths=[]) == []  # href 是页面路由，不查文档


def test_validate_views_diagnostic_file_uses_file_for():
    view = _one_collection({"S1": [ViewMember(rel_path="ghost.md")]})
    diags = validate_views([view], known_paths=[], file_for=lambda v: "data/learning-path.json")
    assert {d.file for d in diags} == {"data/learning-path.json"}
    bare = validate_views([view], known_paths=[])
    assert {d.file for d in bare} == {DEFAULT_VIEWS_FILE}


# ---------------------------------------------------------------------------
# validate 接线（cli.py 域注册表；PR-5 交付物 4）
# ---------------------------------------------------------------------------


def test_domain_validators_register_four_domains():
    from blog_builder.cli import DOMAIN_VALIDATORS
    assert [domain for domain, _ in DOMAIN_VALIDATORS] == ["CFG", "DISC", "ORG", "VIEW"]


def test_validate_full_domains_exit_zero_on_current_data():
    """现状 data/ + docs/ 全域 validate：0 error，warning 清单 = 白名单配额。"""
    import subprocess
    import sys
    repo = Path(__file__).resolve().parents[2]
    fixture = repo / "tests" / "engine" / "fixtures" / "allowlist-v0.json"
    proc = subprocess.run(
        [sys.executable, "-m", "blog_builder", "validate",
         "--allowlist", str(fixture)],
        capture_output=True, text=True, cwd=repo,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "[error]" not in proc.stdout
    # 白名单命中降为 info：现状 warning 全在配额内（19+2+19+32）。
    assert "[warning]" not in proc.stdout
