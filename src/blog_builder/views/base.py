"""博客平台视图模型（详设 §4.3）。

视图模型属于平台适配层，不属于内容域：博客视图可引用一篇或多篇文档；
同一文档允许出现在多个视图中，也允许暂时没有页面视图（§4.3 明文）。
全部用 ``dataclasses.dataclass(frozen=True, slots=True)``，字段一律不可变。

## 成员引用的两种形态（§4.3「以文档规范路径或内容主题引用」）

``ViewMember`` 是唯一的成员结构，引用二选一：

- ``rel_path``：文档规范键（相对内容根 ``docs/`` 的 POSIX 路径，正本 =
  ``content/discover.py`` 的规范键语义）——**具体成员**；
- ``topic``：内容主题引用——**成员查询**，展开语义 = 「trail 的
  path_segments 以 ``/`` 连接后等于该引用的全部文档」（正本 =
  organization 规则的 ``path_segments``；限定链而不是裸 topic id，因为
  v0 的 topic id 取目录名、跨分支重名——``learning-path`` 目录名在语料
  里出现 71 次）。展开由 ``blog.py`` 的视图构造完成。

一个 ``ViewMember`` 的 ``rel_path`` 与 ``topic`` 恰好一个非空（构造时
强制）。展示覆盖值（``display_title`` / ``display_summary``）与顺序
（``order``）、角色（``role``）、分组（``group_id``）只在当前视图有效
（§4.3 明文）——迁移期视图全部不携带展示覆盖值：旧链的文章标题就是
文档记录的固有标题，不是视图覆盖值。

## 迁移期视图与旧数据的对应

- ``BlogCollectionView`` ≈ 旧 ``learning-path.json`` 的 track（合集）；
  ``BlogSectionView`` ≈ track.stages[]（系列）。旧「子阶段」（children）
  在 §4.3 的视图结构里**没有落点**——它的权威源在知识树登记
  （``series/<合集>-<系列>.json`` 的 ``stages[]`` 与 ``documents/`` 的
  ``stage_id``），不属本层；对照见 ``tests/engine/test_parity_classification.py``。
- ``JourneyView`` ≈ 旧 ``journey.json`` 的 period（含 optional）。
- ``HomeView`` ≈ ``habits.json``（首页「七个习惯」模块，config 里唯一的
  首页模块数据正本）；首页的合集精选卡 = ``BlogCollectionView`` 的投影
  （id/title/icon/summary 即卡面），不另造卡片结构。
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "BlogCollectionView",
    "BlogSectionView",
    "HomeCard",
    "HomeCardLink",
    "HomeView",
    "JourneyFirstRead",
    "JourneyView",
    "ViewMember",
]


@dataclass(frozen=True, slots=True)
class ViewMember:
    """一个视图成员（详设 §4.3 字段表 + 「或内容主题」引用形态）。

    ``rel_path`` / ``topic`` 恰好一个非空：``rel_path`` 是文档规范键
    （具体成员）；``topic`` 是内容主题引用（成员查询，展开语义见模块
    docstring）。其余字段是视图内的展示覆盖值，不回写内容域。
    """

    rel_path: str | None = None
    topic: str | None = None
    display_title: str | None = None
    display_summary: str | None = None
    order: int | None = None
    role: str | None = None
    group_id: str | None = None

    def __post_init__(self) -> None:
        if (self.rel_path is None) == (self.topic is None):
            raise ValueError(
                "ViewMember 必须恰好一个引用非空：rel_path 与 topic 二选一"
                f"（得到 rel_path={self.rel_path!r}, topic={self.topic!r}）"
            )

    @property
    def identity(self) -> str:
        """成员身份键（VIEW-002 查重用）：引用是什么就用什么。"""
        return self.rel_path if self.rel_path is not None else self.topic  # type: ignore[return-value]


@dataclass(frozen=True, slots=True)
class BlogSectionView:
    """博客合集页中的页面分组（详设 §4.3：不构成内容域实体）。

    迁移期对应旧 track.stages[]（系列）；members 未解析时携带主题引用，
    解析后携带具体成员。
    """

    id: str
    title: str
    goal: str
    order: int
    members: tuple[ViewMember, ...] = ()


@dataclass(frozen=True, slots=True)
class BlogCollectionView:
    """一个博客合集的视图（详设 §4.3 字段表）。

    全部文案字段来自博客平台配置；members 以文档规范路径或内容主题引用。
    ``members`` 是合集全部成员的扁平视图（sections 成员的按序并集去重），
    供 count/反查使用；展示分组以 ``sections`` 为准。
    """

    id: str
    title: str
    icon: str
    summary: str
    audience: str
    goal: str
    order: int
    sections: tuple[BlogSectionView, ...] = ()
    members: tuple[ViewMember, ...] = ()


@dataclass(frozen=True, slots=True)
class JourneyFirstRead:
    """成长期起步文章推荐（旧 journey.json 的 first_read[] 投影）。

    ``rel_path`` 是 ``data/journey.json`` 的 ``path`` 原文——它用的就是
    docs 相对路径 + 扩展名（与 date-overrides 键同格式，旧
    ``build-journey.resolve_first_read`` 的注释明文），即文档规范键；
    存在性由 :func:`blog.validate_views` 查（VIEW-001）。
    """

    rel_path: str
    why: str = ""


@dataclass(frozen=True, slots=True)
class JourneyView:
    """博客学习路线的一个分期（详设 §4.3 字段表）。

    ``items`` 按路径或内容主题引用成员并有视图内顺序；``items`` 成员
    按“这一期包含的系列”声明顺序拼接（旧 ``collect`` 的 seen_posts 语义）。
    ``year_distribution`` 是 (年份, 篇数) 升序元组——未解析视图不携带
    统计（恒为空元组），解析视图由成员文档日期现算。
    """

    id: str
    title: str
    goal: str
    can_do: str
    items: tuple[ViewMember, ...] = ()
    first_read: tuple[JourneyFirstRead, ...] = ()
    year_distribution: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True, slots=True)
class HomeCardLink:
    """首页卡片快捷链接（habits steps[].links[] 投影）。"""

    label: str | None = None
    href: str | None = None


@dataclass(frozen=True, slots=True)
class HomeCard:
    """首页一张卡（详设 §4.3 的 HomeCard）。

    迁移期全部来自 ``habits.json`` 的 steps[]（模块 docstring 的对应表）：
    ``title``=verb、``summary``=hint、``order``=steps 声明序（1 起）。
    卡片引用的是**页面路由**（href），不是文档规范键——首页卡不改变
    内容成员关系（§4.3 明文），因此 :func:`blog.validate_views` 不对
    href 做文档存在性检查（那属页面路由校验，LINK 域的职责）。
    """

    title: str | None = None
    summary: str | None = None
    href: str | None = None
    icon: str | None = None
    order: int | None = None
    links: tuple[HomeCardLink, ...] = ()


@dataclass(frozen=True, slots=True)
class HomeView:
    """博客首页视图（详设 §4.3：cards——首页模块和精选项）。"""

    cards: tuple[HomeCard, ...] = ()
