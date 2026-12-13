"""博客平台视图层（详设 §3.1 的 ``views/``；开发计划 PR-5）。

- ``base``：视图模型结构（详设 §4.3，frozen slots）；
- ``blog``：合集/路线/首页视图编排 + 视图校验（详设 §5.5、§5.6 VIEW 域）。

视图数据迁移期由 config 领域模型反推（开发计划 PR-5），PR-10 起切
``platforms/blog/config/``。本层不推导文章 permalink（PR-6 plan.py）。
"""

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
from .blog import (
    breadcrumb_view,
    collection_views,
    home_panel_columns,
    home_view,
    journey_views,
    validate_views,
)

__all__ = [
    "BlogCollectionView",
    "BlogSectionView",
    "HomeCard",
    "HomeCardLink",
    "HomeView",
    "JourneyFirstRead",
    "JourneyView",
    "ViewMember",
    "breadcrumb_view",
    "collection_views",
    "home_panel_columns",
    "home_view",
    "journey_views",
    "validate_views",
]
