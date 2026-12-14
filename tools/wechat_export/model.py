"""数据对象与诊断（设计 §2.1、§5、§9）。

诊断是本工具的统一错误语言：元数据、内容、资源、字数、写出各层都
用同一个结构上报，CLI 末尾统一排序、打印、决定退出码。诊断格式：

    级别 代码 文件:行:列 消息（建议动作）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

# 级别从严到宽。warning 在 --strict 下升级为失败。
LEVEL_ERROR = "error"
LEVEL_WARNING = "warning"
LEVEL_INFO = "info"
_LEVEL_RANK = {LEVEL_ERROR: 0, LEVEL_WARNING: 1, LEVEL_INFO: 2}


@dataclass
class Diagnostic:
    """一条机器可读的诊断。行/列从 1 起，未知填 0。"""

    level: str
    code: str
    file: str
    message: str
    line: int = 0
    col: int = 0
    suggestion: str = ""

    def as_dict(self):
        return {
            "level": self.level,
            "code": self.code,
            "file": self.file,
            "line": self.line,
            "col": self.col,
            "message": self.message,
            "suggestion": self.suggestion,
        }

    @property
    def sort_key(self):
        # 报告要稳定排序：级别从严到宽，同级别按文件、行、代码、消息。
        return (
            _LEVEL_RANK.get(self.level, 9),
            self.file,
            self.line,
            self.col,
            self.code,
            self.message,
        )

    def format(self):
        loc = f"{self.file}" + (f":{self.line}:{self.col}" if self.line else "")
        suggestion = f"（{self.suggestion}）" if self.suggestion else ""
        return f"{self.level.upper()} {self.code} {loc} {self.message}{suggestion}"


# --- 知识树对象（字段即 data/knowledge/content/ 各 JSON 的权威字段） ---------


@dataclass
class Collection:
    id: str
    title: str
    status: str
    series_order: list
    summary: str = ""
    subtitle: str = ""
    audience: list = field(default_factory=list)
    prerequisites: list = field(default_factory=list)
    outcomes: list = field(default_factory=list)
    recommended_start_series: str = ""
    order: int = 0  # collections.json 里的全站顺序


@dataclass
class Series:
    id: str
    collection_id: str
    title: str
    status: str
    order: int
    summary: str = ""
    learning_goal: str = ""


@dataclass
class Document:
    """documents/<collection>-<series>.json 里的一条。

    `source` 沿用 data/knowledge 的仓库相对写法（带 `docs/` 前缀，
    与 build-knowledge.py 的生成约定一致）；`docs_rel` 是剥掉前缀的
    docs/-relative 路径，文件解析用它。
    """

    id: str
    collection_id: str
    series_id: str
    source: str  # POSIX 风格、仓库相对（含 docs/ 前缀）
    permalink: str
    order: int
    title: str  # 元数据 title
    status: str
    role: str = ""
    summary: str = ""

    @property
    def docs_rel(self):
        rel = self.source
        return rel[len("docs/") :] if rel.startswith("docs/") else rel


@dataclass
class ArticleSpec:
    """一篇待导出文章的发布身份（选择、排序、命名之后确定）。"""

    doc: Document | None  # 不在知识树里的独立文章为 None
    collection: Collection | None
    series: Series | None
    seq: int  # 系列内 1 起连续序号；独立文章为 0
    source_abs: str  # docs/ 下绝对路径
    body_title: str  # 母稿标题（front matter title 或首个 H1）
    display_title: str  # 拟发布标题（含【】层级标签）
    source_title_kept: bool  # 元数据标题的原章节号是否原样保留
    generated: bool = False  # 合集/系列导读页
    digest_kind: str = ""  # "" | "collection" | "series"

    @property
    def source_rel(self):
        """docs/-relative 的源文件路径（剥掉 knowledge JSON 的 docs/ 前缀）。"""
        return None if self.doc is None else self.doc.docs_rel


@dataclass
class CountStats:
    """字数统计（budget.count() 的产物，口径见 budget 模块头注释）。"""

    visible_chars: int = 0
    chinese_chars: int = 0
    code_lines: int = 0
    tables: int = 0
    images: int = 0
    title_chars: int = 0
    count_whitespace: bool = False
    count_title: bool = False

    def as_dict(self):
        return {
            "visible_chars": self.visible_chars,
            "chinese_chars": self.chinese_chars,
            "code_lines": self.code_lines,
            "tables": self.tables,
            "images": self.images,
            "title_chars": self.title_chars,
            "count_whitespace": self.count_whitespace,
            "count_title": self.count_title,
        }


@dataclass
class SplitPart:
    """一条分篇建议（只建议，不产出改写后的正文，设计 §7.2）。"""

    index: int
    total: int
    sections: list  # [(level, title)]
    chars: int
    images: int
    proposed_suffix: str  # "（1/3）" 等
    needs_manual_subdivision: bool = False

    def as_dict(self):
        return {
            "part": f"{self.index}/{self.total}",
            "sections": [f"h{lv} {t}" for lv, t in self.sections],
            "chars": self.chars,
            "images": self.images,
            "proposed_suffix": self.proposed_suffix,
            "needs_manual_subdivision": self.needs_manual_subdivision,
        }


@dataclass
class AssetRecord:
    """manifest 里的一条资源映射。"""

    source_rel: str  # docs/-relative 原路径
    export_rel: str  # 包内相对文章 HTML 的路径
    sha256: str
    bytes: int
    kind: str  # "local" | "external" | "site"

    def as_dict(self):
        return {
            "source": self.source_rel,
            "export": self.export_rel,
            "sha256": self.sha256,
            "bytes": self.bytes,
            "kind": self.kind,
        }


@dataclass
class ArticleResult:
    """一篇文章（或导读页）的转换产物。"""

    spec: ArticleSpec
    html: str  # 完整 HTML 文档（含外壳）
    lead: str
    stats: CountStats
    diagnostics: list = field(default_factory=list)
    assets: list = field(default_factory=list)
    limit_status: str = "unknown"  # unknown | ok | warning | error
    target_chars: Optional[int] = None
    splits: list = field(default_factory=list)
    html_bytes: int = 0  # 粘贴正文（不含外壳）的 UTF-8 字节数
    body_html: str = ""  # 不含外壳、不含重复 H1 的正文 HTML（供上传 payload 直接使用）
    cover_hint: str = ""  # front matter 显式指定的 cover 路径（若有）
    # 超长文分篇（仅 limit_status=error 且建议 >=2 篇时非空）：
    # [{index,total,title,body_html,chars,sections}]，每项是一条独立草稿的正文
    parts: list = field(default_factory=list)

    @property
    def has_error(self):
        return any(d.level == LEVEL_ERROR for d in self.diagnostics)

    @property
    def has_warning(self):
        return any(d.level == LEVEL_WARNING for d in self.diagnostics)
