"""博客视图编排（详设 §5.5；开发计划 PR-5）。

消费平台无关内容索引（``content/`` 的记录与组织轨迹）与平台配置
（PR-2 的 :class:`~blog_builder.config.PlatformConfig`，即旧
``learning-path.json`` / ``journey.json`` / ``habits.json`` 的领域模型
投影），生成博客的合集、路线、首页视图。它只**选择、分组、排序和提供
展示覆盖**，不修改内容分类或语义关系（§5.5 明文）。

## 迁移期口径（开发计划 PR-5）

视图数据由 config 领域模型**反推**，不重算旧归类：

- 合集/路线视图的成员引用来自 ``track.id + stage.dir``——即内容组织
  轨迹的 ``path_segments`` 限定链（v0 规则的 topic 语义：topic id 取
  目录名，限定链消跨分支重名）。**不读旧 ``match_rule``/``classify``**；
  成员展开 = 「trail.path_segments 以该链开头」的全部文档。
- 展开要传 ``organization``（:class:`~blog_builder.content.organization.
  OrganizationResult`）与 ``records``；两者缺省时返回**未解析视图**
  （成员保持主题引用形态）。
- 视图内顺序移植旧 ``build-learning-path.sort_key``（带编号文件按编号
  在前，其余按日期；正本见 :func:`_view_order_key`）——PR-10 换
  curated 配置后由配置声明顺序接管。

## 与旧数据的成员对应（对照测试钉住）

旧 classify 的「合集 = track_match 前缀」「系列 = stage.match 前缀」
在新模型里由目录链表达：旧 collection == ``path_segments[0]``、
旧 series（按 stage.dir 对齐）== ``path_segments[1]``——全量 724 篇
零差异（``tests/engine/test_parity_classification.py``）。旧「子阶段」
（children，path_exact 策展分组）**不经路径组织表达**，其权威源在知识
树登记（documents 登记的 ``stage_id``），不属本层。

## URL 与 permalink

本模块**不推导文章 permalink**（那是 PR-6 plan.py 的活，详设 §5.7）；
合集页路由来自 ``knowledge/platform.json`` 的 ``routes.collection``
（``/learning/{collection_id}/``，§7-6 URL 契约）。
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Sequence

from blog_builder.config import PlatformConfig
from blog_builder.content.model import DocumentRecord
from blog_builder.content.organization import (
    OrganizationResult,
    OrganizationTrail,
)
from blog_builder.diagnostics import Diagnostic

from .base import (
    BlogCollectionView,
    BlogSectionView,
    HomeCard,
    HomeCardLink,
    HomeView,
    JourneyFirstRead,
    JourneyView,
    ViewMember,
)

__all__ = [
    "DEFAULT_VIEWS_FILE",
    "breadcrumb_view",
    "collection_views",
    "home_panel_columns",
    "home_view",
    "journey_views",
    "validate_views",
]

#: validate_views 缺省的诊断 file 占位（视图尚未有真实配置文件可指时）。
DEFAULT_VIEWS_FILE = "<views>"

VIEW_DANGLING_REF_CODE = "VIEW-001"
VIEW_DUPLICATE_ENTRY_CODE = "VIEW-002"
VIEW_ORDER_CONFLICT_CODE = "VIEW-003"


# ---------------------------------------------------------------------------
# 视图内顺序（移植 build-learning-path.sort_key，正本逐行对照）
# ---------------------------------------------------------------------------

#: 文件名开头的编号（``ai/03_AI怎么读懂文字``、``.../07-btree-index``）。
#: 带编号的说明它自己是一条有序的系列，系列内要按编号排，不能按时间排。
_LEADING_NUMBER = re.compile(r"^(?:.*/)?(\d+)(?:[-_]|$)")


def _view_order_key(record: DocumentRecord):
    """系列内成员的排序键（旧 ``sort_key`` 的移植）。

    **带编号的系列在前，按编号排；其余按时间由早到晚。** 排序面用的是
    ``flat_slug``（= 旧 ``source/_posts`` 空间的不带扩展名相对路径，
    正本 = sync-hexo 的展平规则）而不是 ``rel_path``：页面束在 docs 空间
    叫 ``<包>/index.md``、在 posts 空间叫 ``<包>``，两个空间同日期平手时
    的字符串序不同（``b-2`` vs ``b`` 与 ``b-2.md`` vs ``b.md`` 反序），
    旧链的平手序定义在 posts 空间。
    """
    name = record.flat_slug.rsplit("/", 1)[-1]
    m = _LEADING_NUMBER.match(name)
    if m:
        return (0, int(m.group(1)), record.date, record.flat_slug)
    return (1, 0, record.date, record.flat_slug)


# ---------------------------------------------------------------------------
# 主题引用展开
# ---------------------------------------------------------------------------


def _dedup_members(members: Iterable[ViewMember]) -> tuple[ViewMember, ...]:
    """按成员身份去重，保留首次出现顺序（合集级并集的便捷形态用）。"""
    seen: set[str] = set()
    out: list[ViewMember] = []
    for member in members:
        if member.identity in seen:
            continue
        seen.add(member.identity)
        out.append(member)
    return tuple(out)


def _expand_topic(
    topic: str,
    trails_by_rel: dict[str, OrganizationTrail],
    records_by_rel: dict[str, DocumentRecord],
) -> list[ViewMember]:
    """主题引用 → 具体成员（按视图顺序）。

    展开语义（模块 docstring）：trail 的 ``path_segments`` 以引用链开头，
    且记录 kind 为 ``post``——合集/路线页列的是**可发布的文章**；
    ``_index.md``（kind=index，目录元数据）与独立页面不是系列成员
    （正本 = 旧 ``read_posts`` 只读 ``source/_posts`` 的产物，``_index``
    不落盘）。``order`` = 展开容器内的位置（0 起）。
    """
    chain = tuple(topic.split("/"))
    hits = [
        records_by_rel[rel]
        for rel, trail in trails_by_rel.items()
        if trail.path_segments[: len(chain)] == chain
        and records_by_rel[rel].kind == "post"
    ]
    hits.sort(key=_view_order_key)
    return [ViewMember(rel_path=r.rel_path, order=i) for i, r in enumerate(hits)]


def _resolved_or_none(
    organization: OrganizationResult | None,
    records: Sequence[DocumentRecord] | None,
) -> tuple[dict[str, OrganizationTrail], dict[str, DocumentRecord]] | None:
    """解析形态入参检查：organization 与 records 必须同给同缺。"""
    if (organization is None) != (records is None):
        raise ValueError(
            "解析视图必须同时给 organization 与 records"
            "（成员展开需要轨迹与记录两者）"
        )
    if organization is None or records is None:
        return None
    trails_by_rel = {t.rel_path: t for t in organization.trails}
    records_by_rel = {r.rel_path: r for r in records}
    return trails_by_rel, records_by_rel


def _stage_topic(track_id: str | None, stage_dir: str | None, where: str) -> str:
    """系列的成员主题引用：``<合集 id>/<系列目录>``（限定链）。"""
    if not track_id or not stage_dir:
        raise ValueError(
            f"{where}: 系列缺少 id 或 dir，无法形成成员主题引用"
            "（迁移期成员引用 = track.id + stage.dir 的目录链）"
        )
    return f"{track_id}/{stage_dir}"


# ---------------------------------------------------------------------------
# 合集视图（collection_views）
# ---------------------------------------------------------------------------


def collection_views(
    config: PlatformConfig,
    organization: OrganizationResult | None = None,
    records: Sequence[DocumentRecord] | None = None,
) -> list[BlogCollectionView]:
    """合集视图（详设 §5.5 的 ``collection_views``）。

    数据源 = ``config.learning_path``（tracks + history.tracks，当前在前、
    历史在后——与旧 ``all_track_specs`` 的展平顺序一致；历史合集视图也在
    返回值里，由调用方按 ``config.learning_path.history`` 的 id 集合区分）。

    - 未解析（``organization``/``records`` 缺省）：每个系列的 members 是
      一个主题引用（``ViewMember(topic=...)``），合集 members = 各系列
      引用的按序并集去重；
    - 已解析：成员按 ``_view_order_key`` 排序展开，``order`` = 系列内
      位置（0 起）；合集 members = 全部系列成员的按序并集去重（便捷
      反查形态；展示分组以 sections 为准，容器内重复由
      :func:`validate_views` 报 VIEW-002）。
    """
    resolved = _resolved_or_none(organization, records)
    lp = config.learning_path
    if lp is None:
        return []

    views: list[BlogCollectionView] = []
    history_tracks = list(lp.history.tracks) if lp.history is not None else []
    tracks = list(lp.tracks) + history_tracks
    for i, track in enumerate(tracks):
        sections: list[BlogSectionView] = []
        flat_members: list[ViewMember] = []
        for j, stage in enumerate(track.stages):
            where = f"track {track.id!r} stage {stage.id!r}"
            topic = _stage_topic(track.id, stage.dir, where)
            if resolved is None:
                members: tuple[ViewMember, ...] = (ViewMember(topic=topic),)
            else:
                trails_by_rel, records_by_rel = resolved
                members = tuple(_expand_topic(topic, trails_by_rel, records_by_rel))
            sections.append(BlogSectionView(
                id=stage.id or "",
                title=stage.title or "",
                goal=stage.goal or "",
                order=j,
                members=members,
            ))
            flat_members.extend(members)
        views.append(BlogCollectionView(
            id=track.id or "",
            title=track.title or "",
            icon=track.icon or "",
            summary=track.summary or "",
            audience=track.audience or "",
            goal=track.goal or "",
            order=i,
            sections=tuple(sections),
            members=_dedup_members(flat_members),
        ))
    return views


# ---------------------------------------------------------------------------
# 路线视图（journey_views）
# ---------------------------------------------------------------------------


def journey_views(
    config: PlatformConfig,
    organization: OrganizationResult | None = None,
    records: Sequence[DocumentRecord] | None = None,
) -> list[JourneyView]:
    """成长路线视图（详设 §5.5 的 ``journey_views``）。

    数据源 = ``config.journey``（periods + optional，声明序）。分期引用
    的系列（``"<合集 id>/<系列 id>"``）经 ``learning_path`` 的 stage.dir
    映射成成员主题引用；引用不存在的系列是配置结构性错误 → ValueError
    （正本 = 旧 ``collect`` 的 SystemExit：「分期 %s 引用了不存在的
    系列 %s」）。

    - 未解析：items 每个系列引用一个主题成员；``first_read`` 是
      ``journey.json`` 的 ``path`` 原文投影（它本来就是 docs 相对路径，
      存在性由 :func:`validate_views` 查 VIEW-001）；年份分布不携带。
    - 已解析：items 展开为具体成员，按系列声明序拼接（**不去重**——
      正本 = 旧 ``collect`` 的 ``seen_posts.extend``；重复入口由
      :func:`validate_views` 报 VIEW-002，不许静默吞掉），``order`` =
      期内位置（0 起）；年份分布 = 成员文档日期的年份计数（升序元组；
      正本 = 旧 ``collect`` 的 ``Counter(p["date"][:4] ...)``）。
    """
    resolved = _resolved_or_none(organization, records)
    journey = config.journey
    if journey is None:
        return []

    stage_dir: dict[tuple[str | None, str | None], str | None] = {}
    lp = config.learning_path
    if lp is not None:
        history_tracks = list(lp.history.tracks) if lp.history is not None else []
        for track in list(lp.tracks) + history_tracks:
            for stage in track.stages:
                stage_dir[(track.id, stage.id)] = stage.dir

    periods = list(journey.periods)
    if journey.optional is not None:
        periods.append(journey.optional)

    views: list[JourneyView] = []
    for period in periods:
        topic_members: list[ViewMember] = []
        for ref in period.stages:
            track_id, _, stage_id = ref.partition("/")
            where = f"journey period {period.id!r} stage ref {ref!r}"
            dir_name = stage_dir.get((track_id, stage_id))
            if dir_name is None:
                raise ValueError(
                    f"{where}: 引用了不存在的系列——系列表在 "
                    "learning-path.json（旧 collect 的 SystemExit 语义）"
                )
            topic_members.append(ViewMember(topic=_stage_topic(track_id, dir_name, where)))

        year_distribution: tuple[tuple[str, int], ...] = ()
        if resolved is None:
            items = tuple(topic_members)
        else:
            trails_by_rel, records_by_rel = resolved
            expanded: list[ViewMember] = []
            for member in topic_members:
                expanded.extend(_expand_topic(member.topic or "", trails_by_rel, records_by_rel))
            items = tuple(
                ViewMember(rel_path=m.rel_path, order=i)
                for i, m in enumerate(expanded)
            )
            counter: Counter[str] = Counter()
            for member in items:
                record = records_by_rel.get(member.rel_path or "")
                if record is not None and record.date:
                    counter[record.date[:4]] += 1
            year_distribution = tuple(sorted(counter.items()))

        first_read = tuple(
            JourneyFirstRead(
                rel_path=_first_read_path(item, period.id or ""), why=item.why or ""
            )
            for item in (period.first_read or ())
        )
        views.append(JourneyView(
            id=period.id or "",
            title=period.title or "",
            goal=period.goal or "",
            can_do=period.can_do or "",
            items=items,
            first_read=first_read,
            year_distribution=year_distribution,
        ))
    return views


def _first_read_path(item: object, period_id: str) -> str:
    """first_read 的 path 必须有值：缺 path 是配置结构性错误。"""
    path = getattr(item, "path", None)
    if not path:
        raise ValueError(
            f"journey period {period_id!r} 的 first_read 条目缺少 path"
        )
    return path


# ---------------------------------------------------------------------------
# 首页视图 / 面包屑占位
# ---------------------------------------------------------------------------


def home_view(config: PlatformConfig) -> HomeView:
    """首页视图（详设 §4.3 的 HomeView）。

    迁移期数据源 = ``config.habits``（首页「七个习惯」模块，config 里
    唯一的首页模块数据正本）：每步一张卡，``title``=verb、
    ``summary``=hint、``order``=steps 声明序。首页的合集精选卡是
    :class:`BlogCollectionView` 的投影（id/title/icon/summary 即卡面、
    列数策略见 :func:`home_panel_columns`），不在 HomeView 里重复建模。
    """
    habits = config.habits
    cards: tuple[HomeCard, ...] = ()
    if habits is not None:
        cards = tuple(
            HomeCard(
                title=step.verb,
                summary=step.hint,
                href=step.href,
                icon=step.icon,
                order=step.index,
                links=tuple(
                    HomeCardLink(label=link.label, href=link.href)
                    for link in step.links
                ),
            )
            for step in habits.steps
        )
    return HomeView(cards=cards)


def breadcrumb_view() -> tuple[ViewMember, ...]:
    """文章详情页面包屑（详设 §5.5）——**占位**。

    面包屑由博客视图策略生成、可链接到相关博客页面，不伪装为内容本体
    关系；其落点在 PR-10（博客页面视图配置）与 PR-7（adapter 渲染）。
    当前恒返回空元组（§5.6：不静默造出错误事实，宁可空着）。
    """
    return ()


def home_panel_columns(card_count: int) -> int:
    """首页卡片网格排几列——由**卡片数**算出来，不写死。

    逐行移植旧 ``build-learning-path._column_count``（2026-12-10 定稿）：
    列数落在 **2..4**（少于 2 列卡片太宽，多于 4 列一排放五个太多）；
    行数越少越好；行数一样时空位越少越好。卡片数除以列数**余 1** 的
    场景不罚——最后一张卡（按排序规矩恰好是压底的 platform-meta）
    跨整行（``lane-card--span``），不算孤卡。当前语料 13 个合集 → 4 列
    （golden learning.json 的 ``columns`` 钉住）。
    """
    n = card_count
    if n <= 0:
        return 1
    best = None
    for columns in range(2, 5):
        if columns > n:
            continue
        rows = -(-n // columns)          # 向上取整
        remainder = n % columns
        # 余 1 不再罚：最后一张卡跨整行（见模板 lane-card--span）
        waste = (columns - remainder) % columns  # 最后一行空几格
        score = (rows, waste, -columns)
        if best is None or score < best[0]:
            best = (score, columns)
    return best[1] if best else max(2, min(4, n))


# ---------------------------------------------------------------------------
# 视图校验（详设 §5.6 的 VIEW 域；§6.4 VIEW-001/002/003）
# ---------------------------------------------------------------------------


def _member_diags(
    containers: Sequence[tuple[str, str | None, Sequence[ViewMember], bool]],
    known: set[str],
    file: str,
) -> list[Diagnostic]:
    """一个视图的成员检查。

    ``containers`` 元素 = (容器 where, json_path 提示, 成员, 是否计入
    页面入口查重)。``in_dup_scope=False`` 的容器（如路线的
    ``first_read``——它是**推荐标注**，不是页面入口，同一篇同时是期
    成员与起步推荐是正常形态）只查 VIEW-001/003，不参与 VIEW-002。

    - VIEW-001 error：rel_path 引用不在语料（topic 引用是查询形态，
      语料存在性由展开保证，不在此查——展开发生在视图构造期）；
    - VIEW-002 error：**同一视图内**同一入口注册两次（合集页跨系列
      也算——同一篇会在页面上出现两次；跨视图重复**允许**，§4.3
      「同一文档允许出现在多个视图中」）；
    - VIEW-003 warning：同一容器内两个成员声明了相同的 order 值
      （排序值冲突；迁移期成员 order 是构造期赋的位置，天然唯一，
      本项守卫的是 PR-10 起的配置声明顺序）。
    """
    diagnostics: list[Diagnostic] = []
    seen_where: dict[str, str] = {}
    for where, json_path_hint, members, in_dup_scope in containers:
        order_owner: dict[int, str] = {}
        for member in members:
            identity = member.identity
            if in_dup_scope and identity in seen_where:
                diagnostics.append(Diagnostic(
                    code=VIEW_DUPLICATE_ENTRY_CODE,
                    severity="error",
                    file=file,
                    json_path=json_path_hint if member.topic else None,
                    message=(
                        f"{where}: 同一页面入口重复注册：{identity!r}"
                        f"（首次注册在 {seen_where[identity]}）"
                    ),
                    fix_hint="同一视图内每个入口只注册一次；"
                             "跨视图重复是允许的（§4.3）",
                ))
            elif in_dup_scope:
                seen_where[identity] = where
            if member.rel_path is not None and member.rel_path not in known:
                diagnostics.append(Diagnostic(
                    code=VIEW_DANGLING_REF_CODE,
                    severity="error",
                    file=file,
                    message=f"{where}: 视图引用不存在的文档路径：{member.rel_path!r}",
                    fix_hint="先让该文档进入语料（提交/登记），或修正引用路径"
                             "（规范键 = 相对内容根的 POSIX 路径）",
                ))
            if member.order is not None:
                owner = order_owner.setdefault(member.order, identity)
                if owner != identity:
                    diagnostics.append(Diagnostic(
                        code=VIEW_ORDER_CONFLICT_CODE,
                        severity="warning",
                        file=file,
                        json_path=json_path_hint,
                        message=(
                            f"{where}: 排序值冲突：{owner!r} 与 {identity!r}"
                            f" 都声明 order={member.order}"
                        ),
                        fix_hint="同容器内 order 必须唯一；修正配置声明的顺序值",
                    ))
    return diagnostics


def validate_views(
    views: Iterable[object],
    known_paths: Collection[str],
    *,
    file_for: Callable[[object], str] | None = None,
) -> list[Diagnostic]:
    """视图校验（详设 §5.6 VIEW 域：引用缺失 / 重复入口 / 排序冲突）。

    ``known_paths`` = 语料全部规范 rel_path。检查范围：

    - 合集视图：全部系列的成员（VIEW-002 的查重范围 = 整个合集视图，
      同一篇落进同一合集的两个系列也算重复注册；合集级 ``members``
      是系列的派生并集，不重复检查）；
    - 路线视图：items 容器 + first_read 容器（first_read 的 rel_path
      是文档规范键，查存在性——正本 = 旧 ``resolve_first_read`` 的
      SystemExit「起步文章 %s 在语料里找不到」）；
    - 首页卡片引用的是页面路由（href），不属文档引用，不在本函数查
      （页面路由落点属 LINK 域，详设 §5.6）。

    ``file_for`` 把视图映射成诊断的 ``file`` 字段（正本 = 配置文件路径，
    如 ``data/learning-path.json``）；缺省用 :data:`DEFAULT_VIEWS_FILE`
    占位。``json_path`` 是 best-effort 定位（主题引用/容器 id 在配置
    文件里通常可检索到行号；找不到时 CI 注解取 1）。
    """
    known = set(known_paths)
    diagnostics: list[Diagnostic] = []
    for view in views:
        file = file_for(view) if file_for is not None else DEFAULT_VIEWS_FILE
        if isinstance(view, BlogCollectionView):
            containers = [
                (f"collection {view.id!r} section {s.id!r}",
                 f"{view.id}/{s.id}", s.members, True)
                for s in view.sections
            ]
            diagnostics.extend(_member_diags(containers, known, file))
        elif isinstance(view, JourneyView):
            diagnostics.extend(_member_diags([
                (f"journey {view.id!r} items", view.id, view.items, True),
                (f"journey {view.id!r} first_read", view.id,
                 tuple(ViewMember(rel_path=fr.rel_path) for fr in view.first_read),
                 False),  # 推荐标注不是页面入口：同一篇同时是成员与起步推荐属正常
            ], known, file))
        # HomeView：卡片引用页面路由，不属文档引用（base.py 模块 docstring）——不查。
    return diagnostics
