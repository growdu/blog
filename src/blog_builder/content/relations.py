"""内容语义关系（详设 §5.4；开发计划 PR-4：仅加载 + 校验）。

加载**平台无关**的语义关系图：端点是文档的规范 rel_path（语义正本
= ``content/discover.py`` 的规范键），类型词表四种，可选附说明
（``note``）与来源（``source_ref``）。

## 边界（§5.4 明文）

该图**不**编码博客路线的阅读顺序、文章页上一篇/下一篇，也不从页面
展示顺序反推语义关系——阅读顺序 / 相邻导航 / 同系列前后缀是博客平台
视图字段（views/ 属 PR-5），不得混入本图。知识树登记里的 ``order`` /
``role`` / ``permalink`` / 展示摘要覆盖 / ``spine`` 主线链同属平台
视图；迁移期间可以读旧数据，但 adapter 不得把整份知识树登记视作
平台无关关系图（详设 §5.4）。

## 类型词表与方向约束

类型表（:data:`RELATION_TYPES`）声明每种类型的方向语义；方向约束的
**强制点**在图的构造边界（``RelationGraph`` 拒绝方向冲突的边组）：

- ``prerequisite_of``：source 是 target 的前置（先读 source 再读
  target）。方向不可逆——两向互存是自相矛盾，构造即拒绝。
- ``extends``：source 在 target 的基础上深入。方向不可逆（互为扩展 =
  循环声明，构造即拒绝）。
- ``explains``：source 解释 target（source 是原理/背景说明）。方向
  不可逆（互为解释 = 循环声明，构造即拒绝）。
- ``contrasts_with``：source 与 target 对照。语义近似对称，允许双向
  并存（两条边各记一方视角）。

## 校验分层（与诊断码表的对齐）

- **结构非法在加载/构造边界直接拒绝**（ValueError）：未知类型、
  自环、重复边（同 source+type+target）、方向冲突、JSON 形状不对。
  它们让边在模型里**不可表达**，属 schema 级失败，不是「数据可疑」；
  且诊断码表（详设 §6.4）本阶段只给 REL 域注册了 REL-001，结构失败
  不挤占诊断码。
- **端点存在性**需要语料才有答案，走
  :func:`validate_relations` → **REL-001** error（悬空引用不静默
  修补，详设 §5.6）。

v0 没有任何关系数据：``load_relations(None)`` 或空文件返回空图，
仓库**不造样例关系数据**。数据文件（PR-9+ 或知识树迁移产物）的
JSON 形状::

    {"relations": [
        {"source": "source-tracks/a/b/x.md", "type": "prerequisite_of",
         "target": "source-tracks/a/b/y.md",
         "note": "先读 x 才能看懂 y 的第 3 节",
         "source_ref": "manual"}
    ]}
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from blog_builder.diagnostics import Diagnostic

__all__ = [
    "EMPTY_RELATION_GRAPH",
    "RELATION_TYPES",
    "RELATION_TYPE_CONTRASTS_WITH",
    "RELATION_TYPE_EXPLAINS",
    "RELATION_TYPE_EXTENDS",
    "RELATION_TYPE_PREREQUISITE_OF",
    "REL_DANGLING_ENDPOINT_CODE",
    "Relation",
    "RelationGraph",
    "load_relations",
    "validate_relations",
]

REL_DANGLING_ENDPOINT_CODE = "REL-001"

RELATION_TYPE_PREREQUISITE_OF = "prerequisite_of"
RELATION_TYPE_EXPLAINS = "explains"
RELATION_TYPE_EXTENDS = "extends"
RELATION_TYPE_CONTRASTS_WITH = "contrasts_with"

#: 类型表（§5.4 词表）：type → 方向语义。方向约束在此声明；
#: 「方向不可逆」类型的两向互存在 :class:`RelationGraph` 构造时拒绝。
RELATION_TYPES: dict[str, str] = {
    RELATION_TYPE_PREREQUISITE_OF: (
        "source 是 target 的前置（先读 source 再读 target）；方向不可逆"
    ),
    RELATION_TYPE_EXPLAINS: (
        "source 解释 target（原理/背景说明）；方向不可逆"
    ),
    RELATION_TYPE_EXTENDS: (
        "source 在 target 的基础上深入；方向不可逆"
    ),
    RELATION_TYPE_CONTRASTS_WITH: (
        "source 与 target 对照；语义近似对称，允许双向并存"
    ),
}

#: 方向不可逆的类型：两向互存 = 自相矛盾，构造即拒绝。
REVERSAL_CONFLICT_TYPES = frozenset(
    {
        RELATION_TYPE_PREREQUISITE_OF,
        RELATION_TYPE_EXPLAINS,
        RELATION_TYPE_EXTENDS,
    }
)

#: 悬空端点检查之外的全部结构校验由构造边界承担（见模块 docstring）。
UNSOURCE_RELATIONS_FILE = "<relations>"


@dataclass(frozen=True, slots=True)
class Relation:
    """一条有向语义边。端点 = 规范 rel_path（discover 的规范键语义）。

    ``note`` 是这条关系的说明；``source_ref`` 是关系来源（如
    ``"manual"`` 或将来迁入知识树登记时的登记文件路径）。
    """

    source: str
    relation_type: str
    target: str
    note: str | None = None
    source_ref: str | None = None

    def __post_init__(self) -> None:
        if self.relation_type not in RELATION_TYPES:
            raise ValueError(
                f"未知关系类型: {self.relation_type!r}"
                f"（合法词表: {sorted(RELATION_TYPES)}）"
            )
        for name, endpoint in (("source", self.source), ("target", self.target)):
            if not isinstance(endpoint, str) or not endpoint:
                raise ValueError(f"关系端点 {name} 必须是非空字符串")
        if self.source == self.target:
            raise ValueError(f"关系端点不能自环: {self.source!r}")


@dataclass(frozen=True, slots=True)
class RelationGraph:
    """语义关系图（不可变；v0 恒为空图，见 :data:`EMPTY_RELATION_GRAPH`）。"""

    edges: tuple[Relation, ...] = ()
    source_path: str | None = None

    def __post_init__(self) -> None:
        seen: set[tuple[str, str, str]] = set()
        for edge in self.edges:
            key = (edge.source, edge.relation_type, edge.target)
            if key in seen:
                raise ValueError(
                    f"重复边: {edge.source!r} -{edge.relation_type}-> "
                    f"{edge.target!r}（边身份 = source+type+target，"
                    "note/source_ref 差异不构成新边）"
                )
            seen.add(key)
        # 方向约束：不可逆类型的两向互存 = 自相矛盾（模块 docstring 类型表）。
        for edge in self.edges:
            if edge.relation_type not in REVERSAL_CONFLICT_TYPES:
                continue
            if (edge.target, edge.relation_type, edge.source) in seen:
                raise ValueError(
                    f"方向冲突: {edge.source!r} 与 {edge.target!r} 互相 "
                    f"{edge.relation_type}（该类型方向不可逆）"
                )


#: v0 没有任何关系数据：共享的空图（frozen，可安全共用）。
EMPTY_RELATION_GRAPH = RelationGraph()


def load_relations(path: str | Path | None) -> RelationGraph:
    """加载关系数据文件；``None`` 或空文件返回空图。

    - ``None`` → 空图（v0 现状：仓库不含任何关系数据）；
    - 文件存在但内容为空 / 顶层无 ``relations`` / ``relations: []``
      → 空图（``source_path`` 仍记录，供诊断定位）；
    - 路径给了但文件不存在 → ``FileNotFoundError``（防路径拼错静默
      变成空图）；
    - 结构非法（未知类型、重复边、方向冲突、形状不对）→ ValueError，
      见模块 docstring 的校验分层。

    仓库不造样例关系数据（§5.4：迁移期数据暂空可接受）。
    """
    if path is None:
        return EMPTY_RELATION_GRAPH
    relations_path = Path(path)
    text = relations_path.read_text(encoding="utf-8")
    source_path = _relations_source_path(relations_path)
    if not text.strip():
        return RelationGraph(source_path=source_path)
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(
            f"{source_path}: 关系文件顶层必须是对象，"
            f"得到 {type(data).__name__}"
        )
    edges_raw = data.get("relations", [])
    if not isinstance(edges_raw, list):
        raise ValueError(f"{source_path}: relations 必须是数组")
    edges: list[Relation] = []
    for i, raw in enumerate(edges_raw):
        edges.append(_parse_edge(raw, source_path, i))
    return RelationGraph(edges=tuple(edges), source_path=source_path)


def _parse_edge(
    raw: object, source_path: str, index: int
) -> Relation:
    """解析一条边。缺键 / 字段类型不对在加载边界抛 ValueError。"""
    where = f"relations[{index}]"
    if not isinstance(raw, dict):
        raise ValueError(
            f"{source_path}: {where} 必须是对象，得到 {type(raw).__name__}"
        )
    for key in ("source", "type", "target"):
        if key not in raw:
            raise ValueError(f"{source_path}: {where} 缺少必填键 {key!r}")
    note = raw.get("note")
    source_ref = raw.get("source_ref")
    for key, value in (("note", note), ("source_ref", source_ref)):
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{source_path}: {where}.{key} 必须是字符串")
    try:
        return Relation(
            source=raw["source"],
            relation_type=raw["type"],
            target=raw["target"],
            note=note,
            source_ref=source_ref,
        )
    except ValueError as exc:
        raise ValueError(f"{source_path}: {where}: {exc}") from exc


def _relations_source_path(path: Path) -> str:
    """关系文件的诊断来源：仓库相对 POSIX 路径（与 organization /
    discover 的同一约定），不在 git 仓库里时退回绝对 POSIX 路径。"""
    for parent in (path, *path.parents):
        if (parent / ".git").exists():
            try:
                return path.resolve().relative_to(parent.resolve()).as_posix()
            except ValueError:
                break
    return path.resolve().as_posix()


def validate_relations(
    graph: RelationGraph,
    known_paths: Iterable[str],
) -> list[Diagnostic]:
    """关系图对语料的校验：端点存在性 → **REL-001** error（§5.6：
    悬空关系目标不静默修补）。

    结构校验（类型合法、重复边、方向约束、自环）已在
    :class:`Relation` / :class:`RelationGraph` 构造边界强制（模块
    docstring「校验分层」），到这里进来的图结构必然合法，所以本函数
    只做需要语料的端点检查。``known_paths`` = 语料全部规范 rel_path。
    """
    known = set(known_paths)
    file = graph.source_path or UNSOURCE_RELATIONS_FILE
    diagnostics: list[Diagnostic] = []
    for i, edge in enumerate(graph.edges):
        for field_name, endpoint in (
            ("source", edge.source),
            ("target", edge.target),
        ):
            if endpoint in known:
                continue
            diagnostics.append(
                Diagnostic(
                    code=REL_DANGLING_ENDPOINT_CODE,
                    severity="error",
                    file=file,
                    json_path=f"relations[{i}].{field_name}",
                    message=(
                        f"关系端点悬空：{field_name}={endpoint!r} 不在语料中"
                        f"（边 {edge.source} -{edge.relation_type}-> "
                        f"{edge.target}）"
                    ),
                    fix_hint=(
                        "先让该文档进入语料（登记/落盘），或修正端点路径"
                        "（规范键 = 相对内容根的 POSIX 路径）"
                    ),
                )
            )
    return diagnostics
