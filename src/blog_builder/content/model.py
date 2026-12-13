"""平台无关内容模型：DocumentRecord（详设 §4.1）。

一篇文档的平台无关事实记录。**``rel_path`` 是当前规范键**：相对内容根
目录（迁移期是 ``docs/``，开发计划 §1 接线决策）的 POSIX 风格路径，全
引擎引用文档一律用它。字段一律不可变，构建流程单向流动；全部用
``dataclasses.dataclass(frozen=True, slots=True)``（详设 §4）。

``kind`` 判定规则（依据 = sync-hexo 的实际行为，见 discover 的 docstring）：

- ``index``：``_index.md`` / ``_index.html`` / ``_index.htm``——
  sync-hexo 把它们当**目录元数据**消费（``read_section_categories``
  读顶层 ``_index.md`` 的 title、``read_cascade_categories`` 读
  ``cascade.categories``），``process``/``process_html``/``flatten_walk``
  都明确跳过它们，不作为文章发布；
- ``page``：front matter 声明了顶层标量 ``layout:`` 的文档——依据是
  sync-hexo 造出的 Hexo **页面**（about 页、redirect 页）全部带
  ``layout:`` front matter 且是*生成*的、不从 docs/ 扫出来；扫描出的
  其余文档全部进 ``source/_posts`` 当 post。
- ``post``：其余全部 ``.md`` / ``.html`` / ``.htm``——sync-hexo 的
  docs/ 扫描把每篇（含页面束 ``index.md``）都写进 ``source/_posts``
  （``process`` L1684-1689、``process_html`` L1790-1795）；
- ``asset``：非文本资产（图片等）。discover 只收集 ``.md`` / ``.html``
  / ``.htm``，本 PR 不会产出 ``asset`` 记录——它属于模型词表，供
  BuildPlan 的 AssetSpec 与 adapter 使用。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

Kind = Literal["post", "page", "asset", "index"]
DateSource = Literal["override", "git", "fallback"]


@dataclass(frozen=True, slots=True)
class EditHistory:
    """编辑履历表（详设 §4.1 的 ``edit_history`` 字段）。

    **占位结构**：结构化解析（``sync-hexo.find_edit_history_tables``
    的 (header, rows) 表格形状）属 adapter/后续 PR。字段按现状解析
    函数的产出形状占位，解析落地时按"现状结构不变"补齐，不在此提前
    发明语义。PR-3 内 ``DocumentRecord.edit_history`` 恒为 ``None``。
    """

    header: tuple[str, ...] = ()
    rows: tuple[tuple[str, ...], ...] = ()


@dataclass(frozen=True, slots=True)
class DocumentRecord:
    """一篇文档的平台无关事实记录（详设 §4.1 字段表）。"""

    # ---- 身份（无默认值字段在前） ----
    rel_path: str
    kind: Kind
    title: str
    date: str
    date_source: DateSource
    body: str
    flat_slug: str

    # ---- 内容组织（organization.organize_records 回填，未归类时为空） ----
    content_topics: tuple[str, ...] = ()
    content_labels: tuple[str, ...] = ()

    # ---- 固有事实 ----
    description: str | None = None
    fm_raw: dict[str, str] = field(default_factory=dict)
    edit_history: EditHistory | None = None
