"""配置加载器：data/ 平台配置的唯一读取边界（详设 §5.1）。

职责（详设 §5.1 + §10 阶段 1）：

- 按 ``schemas/README.md`` 的映射表加载全部活动配置：6 份顶层文件 +
  knowledge/platform.json + collections.json 索引 + 19 collections +
  124 series + 124 documents。事实快照（pgvector-opclasses.json）、
  postgresql-substages.json 与迁移台账（migration/**）**不在**加载面。
- 每个文件过自己的 JSON Schema（``validator_for``），失败 → ``CFG-001``
  error；**单文件失败不跳过其余文件**，全部文件处理完诊断一次报全。
- ``CFG-002`` 未知字段：jsonschema 不报 unknown（v0 无
  additionalProperties:false），由 ``unknown_fields`` 递归走查——dict 节点
  比对 properties/patternProperties，数组递归 items，oneOf/anyOf 分支取
  并集。
- ``CFG-003`` 废弃字段：旧键改名集中在这里（``track_match →
  collection_match``），页面逻辑只见新名；schema 不负责改名（schemas/
  README.md「给 PR-2 loader 的话」）。
- ``CFG-004`` 长 note：键名为 ``note`` 或以 ``_note`` 结尾的字符串值
  超 200 字符时提示属迁移历史，应移入设计/迁移文档。
- 领域模型：``@dataclass(frozen=True, slots=True)``。字段保真优先于类型
  洁癖：文档没定义形状的字段一律进 ``raw``（每层都保留原始字典），不做
  有损转换——learning-path 规则的 ``source``/``tier`` 扩展键、策展字段
  的字符串/对象联合形状、文档 ``status`` 与 platform 枚举的两套词表，
  都原样承接（现状字段形状的问题单见 schemas/README.md）。

路径解析以仓库根为基准：相对 ``config_dir``（默认 ``data/``）相对仓库
根解析，与 cwd 无关；诊断的 ``file`` 字段是「config-dir 字面值 + 相对
config_dir 路径」，默认配置下即 ``data/learning-path.json`` 这样的仓库
相对路径。
"""

from __future__ import annotations

import fnmatch
import json
import re
from dataclasses import dataclass, field, replace as dataclasses_replace
from pathlib import Path
from typing import Any, Mapping

import jsonschema

from .diagnostics import Diagnostic

# 仓库根：本包位于 <repo>/src/blog_builder/，editable 安装下 __file__
# 指回仓库源码，parents[2] 即仓库根。相对路径一律以它为基准（详设 §6.1）。
REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_DIR = Path(__file__).resolve().parent / "schemas"
README_PATH = SCHEMA_DIR / "README.md"

#: README 里映射表小节的标题——解析以它为锚点（test_schemas_v0.py 同款）。
MAPPING_HEADER = "## 数据文件 → schema 映射表"
DATA_REF_PREFIX = "data/"

# 诊断码（详设 §6.4；默认 severity 以 diagnostics.CODE_TABLE 为准）。
CFG_SCHEMA = "CFG-001"
CFG_UNKNOWN = "CFG-002"
CFG_DEPRECATED = "CFG-003"
CFG_LONG_NOTE = "CFG-004"

#: 长 note 阈值（详设 §5.1：长说明文本属迁移历史，应移入设计/迁移文档）。
LONG_NOTE_LIMIT = 200
_NOTE_KEY_RE = re.compile(r"^(?:note|.+_note)$")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")


# ---------------------------------------------------------------------------
# README 映射表解析（文件 → schema 的唯一登记处）
# ---------------------------------------------------------------------------

def _parse_table_rows(text: str, header: str) -> list[list[str]]:
    """取 README 某个小节里表格行的单元格（跳过表头与分隔行）。"""
    rows: list[list[str]] = []
    in_section = False
    for line in text.splitlines():
        if line.startswith("## "):
            in_section = line.strip().startswith(header)
            continue
        if not in_section or not line.strip().startswith("|"):
            continue
        cells = [c.strip().strip("`") for c in line.strip().strip("|").split("|")]
        if len(cells) < 2 or cells[0] == "数据文件" or set(cells[0]) <= {"-", " ", ":"}:
            continue
        rows.append(cells)
    return rows


def _load_mapping() -> list[tuple[str, str]]:
    """README 映射表 → [(data 路径或 glob, schema 文件名)]。"""
    rows = _parse_table_rows(README_PATH.read_text(encoding="utf-8"), MAPPING_HEADER)
    if not rows:
        raise RuntimeError(
            f"schemas/README.md 映射表解析为空（{MAPPING_HEADER}）——表格格式被改坏了？")
    return [(cells[0], cells[1]) for cells in rows]


# ---------------------------------------------------------------------------
# schema / validator 缓存
# ---------------------------------------------------------------------------

_SCHEMAS: dict[str, Mapping[str, Any]] = {}
_VALIDATORS: dict[str, jsonschema.protocols.Validator] = {}


def _schema(schema_name: str) -> Mapping[str, Any]:
    schema = _SCHEMAS.get(schema_name)
    if schema is None:
        schema = json.loads((SCHEMA_DIR / schema_name).read_text(encoding="utf-8"))
        _SCHEMAS[schema_name] = schema
    return schema


def _validator(schema_name: str) -> jsonschema.protocols.Validator:
    validator = _VALIDATORS.get(schema_name)
    if validator is None:
        raw = _schema(schema_name)
        validator = jsonschema.validators.validator_for(raw)(raw)
        _VALIDATORS[schema_name] = validator
    return validator


# ---------------------------------------------------------------------------
# json_path 工具（diagnostics.Diagnostic 的 json_path 相对文件根）
# ---------------------------------------------------------------------------

def _join_path(path: str, key: str) -> str:
    if _IDENT_RE.match(key):
        return f"{path}.{key}"
    return f"{path}['{key}']"


def _strip_root(path: str) -> str | None:
    """``$.tracks[3]`` → ``tracks[3]``；根节点 ``$`` → None。"""
    if path == "$":
        return None
    if path.startswith("$."):
        return path[2:]
    if path.startswith("$"):
        return path[1:]
    return path


# ---------------------------------------------------------------------------
# 未知字段走查（CFG-002）：jsonschema 不报 unknown，自己递归
# ---------------------------------------------------------------------------

@dataclass
class _Shape:
    """一个 schema 节点收集出的「对象形状」（跨 $ref/allOf/oneOf/anyOf 并集）。"""

    props: dict[str, Any]
    patterns: list[tuple[str, Any]]
    items: list[Any]
    ap_schema: Any | None = None
    ap_false: bool = False
    objectish: bool = False


def _resolve_local_ref(root: Mapping[str, Any], ref: str) -> Any | None:
    """解析 ``#/$defs/xxx`` 形式的本地引用；跨文档引用返回 None（v0 不用）。"""
    doc, _, pointer = ref.partition("#")
    if doc:
        return None
    node: Any = root
    for part in pointer.split("/"):
        if part == "":
            continue
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(node, Mapping) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            return None
    return node


def _collect_shape(schema: Any, root: Mapping[str, Any], acc: _Shape,
                   seen: set[str]) -> None:
    """把 schema（含 $ref / allOf / oneOf / anyOf 分支）的声明并进 acc。

    oneOf/anyOf 取**并集**：联合类型里任何一个分支声明过的键都算已知键
    （如 prerequisites 的 string | {text, href}）。``seen`` 防自引用 schema
    （match_rule 的 any/all 递归引用自身）死循环。
    """
    if schema is True or schema is None:
        return
    if schema is False:
        acc.ap_false = True
        return
    if not isinstance(schema, Mapping):
        return

    ref = schema.get("$ref")
    if isinstance(ref, str):
        if ref in seen:
            return
        target = _resolve_local_ref(root, ref)
        if target is not None:
            _collect_shape(target, root, acc, seen | {ref})
    for sub in schema.get("allOf") or []:
        _collect_shape(sub, root, acc, seen)
    for sub in (schema.get("oneOf") or []) + (schema.get("anyOf") or []):
        _collect_shape(sub, root, acc, seen)

    props = schema.get("properties")
    if isinstance(props, Mapping):
        acc.props.update(props)
        acc.objectish = True
    patterns = schema.get("patternProperties")
    if isinstance(patterns, Mapping):
        acc.patterns.extend(patterns.items())
        acc.objectish = True
    items = schema.get("items")
    if isinstance(items, list):
        acc.items.extend(items)
    elif items is not None:
        acc.items.append(items)
    ap = schema.get("additionalProperties")
    if ap is False:
        acc.ap_false = True
    elif isinstance(ap, Mapping):
        # 声明过的自由键（如纯映射表的 additionalProperties: {type: string}）
        # 不算未知，但值内部继续走查。
        if acc.ap_schema is None:
            acc.ap_schema = ap
        acc.objectish = True
    elif ap is True:
        acc.objectish = True
    if schema.get("type") == "object":
        acc.objectish = True


def _walk_unknown(schema: Any, node: Any, root: Mapping[str, Any],
                  path: str, out: list[tuple[str, str]]) -> None:
    acc = _Shape(props={}, patterns=[], items=[])
    _collect_shape(schema, root, acc, set())
    _walk_unknown_acc(acc, node, root, path, out)


def _walk_unknown_acc(acc: _Shape, node: Any, root: Mapping[str, Any],
                      path: str, out: list[tuple[str, str]]) -> None:
    if isinstance(node, Mapping):
        if not acc.objectish:
            # 节点 schema 声明的是标量/未声明类型：dict 出现在这里本身是
            # CFG-001（类型不匹配），不再泛报「每个键都未知」。
            return
        for key, value in node.items():
            child = _join_path(path, key)
            sub = acc.props.get(key)
            if sub is None:
                for pat, ps in acc.patterns:
                    if re.search(pat, key) is not None:
                        sub = ps
                        break
            if sub is not None:
                _walk_unknown(sub, value, root, child, out)
                continue
            if acc.ap_schema is not None:
                # additionalProperties 声明过的自由键不算未知，值内部继续走查。
                _walk_unknown(acc.ap_schema, value, root, child, out)
                continue
            if acc.ap_false:
                # additionalProperties:false 时 jsonschema 已报 CFG-001，不重复报。
                continue
            out.append((_strip_root(child), key))
    elif isinstance(node, list):
        if not acc.items:
            return
        merged = _Shape(props={}, patterns=[], items=[])
        for sub in acc.items:
            _collect_shape(sub, root, merged, set())
        for i, element in enumerate(node):
            _walk_unknown_acc(merged, element, root, f"{path}[{i}]", out)


def unknown_fields(
    schema: Mapping[str, Any], instance: Any
) -> list[tuple[str, str]]:
    """schema 未登记的键走查：返回 [(相对文件根的 json_path, 键名)]。

    规则（详设 §5.1 v0 严格度政策的配套）：dict 节点比对
    properties/patternProperties；数组递归 items；oneOf/anyOf 分支取并集；
    additionalProperties 为 schema（自由映射表）或 False（CFG-001 已覆盖）
    的键不算未知。未知键的值**不**继续深挖——未知键本身已是问题，其内部
    再报一层会淹没清单；键值为长 note 的情况由 CFG-004 的独立走查覆盖。
    """
    out: list[tuple[str, str]] = []
    _walk_unknown(schema, instance, schema, "$", out)
    return out


# ---------------------------------------------------------------------------
# 长 note 走查（CFG-004）：与 schema 无关，直接走查实例
# ---------------------------------------------------------------------------

def _long_notes(node: Any, path: str,
                out: list[tuple[str, str, int]]) -> None:
    if isinstance(node, Mapping):
        for key, value in node.items():
            child = _join_path(path, key)
            if (isinstance(key, str) and _NOTE_KEY_RE.match(key) is not None
                    and isinstance(value, str) and len(value) > LONG_NOTE_LIMIT):
                out.append((_strip_root(child), key, len(value)))
            _long_notes(value, child, out)
    elif isinstance(node, list):
        for i, element in enumerate(node):
            _long_notes(element, f"{path}[{i}]", out)


# ---------------------------------------------------------------------------
# 领域模型（frozen slots；字段保真，未定义形状进 raw）
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class Rule:
    """归类规则（learning-path 的 track_match/match/children[].match 元素）。

    现状键组合只有 {path_prefix}、{path_exact}、{path_exact+source+tier}
    三种；any/all/catch_all 等文档声明键保留建模。``source``/``tier`` 是
    文档未记载的扩展键（现状 29 条，postgresql/openGauss），原样承接。
    """

    path_prefix: str | None = None
    path_exact: str | None = None
    path_regex: str | None = None
    category: str | None = None
    tag: str | None = None
    title_contains: str | None = None
    any_of: tuple["Rule", ...] = ()
    all_of: tuple["Rule", ...] = ()
    catch_all: bool = False
    source: str | None = None
    tier: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SpineItem:
    """主线条目（learning-path 的 spine[] 元素：path_exact + 可选 next）。

    同名陷阱：knowledge documents 登记里的 ``spine`` 是布尔标记，与此处
    的规则数组同名不同物，两者分开建模。
    """

    path_exact: str | None = None
    next: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Child:
    """子阶段（stage.children[] 元素，data-json §3.3）。"""

    id: str | None = None
    title: str | None = None
    goal: str | None = None
    match: tuple[Rule, ...] = ()
    spine: tuple[SpineItem, ...] = ()
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Stage:
    """系列（learning-path 的 track.stages[] 元素）。"""

    id: str | None = None
    dir: str | None = None
    title: str | None = None
    goal: str | None = None
    match: tuple[Rule, ...] = ()
    spine: tuple[SpineItem, ...] = ()
    children: tuple[Child, ...] = ()
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Track:
    """合集（learning-path 的 tracks[] / history.tracks[] 元素）。

    机器键沿用旧词 track（2026-12-12 术语定稿：散文层叫合集，机器键不改），
    但旧键 ``track_match`` 在加载边界改名为 ``collection_match``（CFG-003）。
    """

    id: str | None = None
    title: str | None = None
    icon: str | None = None
    summary: str | None = None
    audience: str | None = None
    goal: str | None = None
    collection_match: tuple[Rule, ...] = ()
    fallback_stage: str | None = None
    stages: tuple[Stage, ...] = ()
    aliases: tuple[str, ...] = ()
    spine: tuple[SpineItem, ...] = ()
    display_stages: tuple[str, ...] = ()
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class History:
    """历史合集分组（learning-path 的 history 壳）。"""

    id: str | None = None
    title: str | None = None
    icon: str | None = None
    summary: str | None = None
    audience: str | None = None
    goal: str | None = None
    tracks: tuple[Track, ...] = ()
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class LearningPathConfig:
    """data/learning-path.json（归类规则表）。"""

    file: str
    version: int | None = None
    updated: str | None = None
    home_stage_limit: int | None = None
    note: str | None = None
    tracks: tuple[Track, ...] = ()
    history: History | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class FirstReadItem:
    """成长期起步文章推荐（journey 的 first_read[] 元素）。"""

    path: str | None = None
    why: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Period:
    """成长期（journey 的 periods[] 元素；optional 同构）。"""

    id: str | None = None
    title: str | None = None
    goal: str | None = None
    can_do: str | None = None
    stages: tuple[str, ...] = ()
    first_read: tuple[FirstReadItem, ...] | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class JourneyConfig:
    """data/journey.json（成长路线分期定义）。

    ``optional`` 与 period 同构但现状没有 first_read（模型里为 None）。
    """

    file: str
    version: int | None = None
    title: str | None = None
    subtitle: str | None = None
    note: str | None = None
    periods: tuple[Period, ...] = ()
    optional: Period | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class DateOverrides:
    """data/date-overrides.json：母稿相对路径 → 稳定日期的纯映射表。

    键现状 721 条带 ``.md``、3 条带 ``.html``；与 learning-path 规则的
    ``path_exact``（不带扩展名）不对齐——对齐是 plan.py（PR-6）的事，
    loader 只原样加载。
    """

    file: str
    mapping: Mapping[str, str] = field(default_factory=dict)
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Redirects:
    """data/redirects.json：旧 URL 路径 → 新文章相对路径的纯映射表。"""

    file: str
    mapping: Mapping[str, str] = field(default_factory=dict)
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class HabitLink:
    """习惯卡片快捷链接（habits 的 steps[].links[] 元素）。"""

    label: str | None = None
    href: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class HabitStep:
    """单个习惯步骤（habits 的 steps[] 元素）。"""

    index: int | None = None
    verb: str | None = None
    hint: str | None = None
    href: str | None = None
    icon: str | None = None
    capstone: bool | None = None
    links: tuple[HabitLink, ...] = ()
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Habits:
    """data/habits.json（首页「七个习惯」模块数据）。"""

    file: str
    comment: str | None = None
    lead: str | None = None
    title: str | None = None
    steps: tuple[HabitStep, ...] = ()
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RetiredTaxonomyPaths:
    """data/retired-taxonomy-paths.json（已退役分类路径清单，字符串数组）。"""

    file: str
    paths: tuple[str, ...] = ()
    raw: Mapping[str, Any] = field(default_factory=dict)


# --- knowledge/* -------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class PlatformInfo:
    """platform.json 的 platform 段。"""

    title: str | None = None
    default_language: str | None = None
    default_timezone: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Routes:
    """platform.json 的 routes 段（路由模板 + 兼容说明）。"""

    collection_index: str | None = None
    collection: str | None = None
    series: str | None = None
    document_permalink_source: str | None = None
    compat_note: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Enums:
    """platform.json 的 enums 段。

    注意：文档登记的 ``status`` 词表（现状全为 "published"）与这里的
    ``content_status`` 是两套并存，loader 不做转换只原样加载。
    """

    content_status: tuple[str, ...] = ()
    document_role: tuple[str, ...] = ()
    document_type: tuple[str, ...] = ()
    series_phase_kind: tuple[str, ...] = ()
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Presentation:
    """platform.json 的 presentation 段（展示开关）。"""

    home_collection_display: str | None = None
    home_featured_collection_limit: int | None = None
    show_archived_in_default_listing: bool | None = None
    show_document_word_count: bool | None = None
    show_estimated_minutes: bool | None = None
    show_breadcrumbs: bool | None = None
    collection_series_order_source: str | None = None
    series_document_order_source: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ValidationRules:
    """platform.json 的 validation 段（校验开关）。"""

    require_one_primary_series_per_document: bool | None = None
    require_document_permalink: bool | None = None
    require_stage_order: bool | None = None
    allow_cross_collection_references: bool | None = None
    fail_on_unknown_parent_id: bool | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PlatformContract:
    """data/knowledge/platform.json（知识树平台契约）。"""

    file: str
    schema_version: str | None = None
    platform: PlatformInfo | None = None
    routes: Routes | None = None
    enums: Enums | None = None
    presentation: Presentation | None = None
    validation: ValidationRules | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class IndexEntry:
    """collections.json 索引条目（items[] 元素）。"""

    id: str | None = None
    file: str | None = None
    order: int | None = None
    status: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class CollectionIndex:
    """data/knowledge/content/collections.json（合集目录索引）。"""

    file: str
    items: tuple[IndexEntry, ...] = ()
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ScopeInclude:
    """scope.includes 的对象形状（{text, series}）；字符串形状直接存 str。"""

    text: str | None = None
    series: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Scope:
    """合集边界（collection.scope）。现状 includes 全是对象、excludes 全是
    字符串（仅 postgresql.json 非空），联合形状不强转。"""

    includes: tuple["str | ScopeInclude", ...] = ()
    excludes: tuple[str, ...] = ()
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PrerequisiteRef:
    """prerequisites 的对象形状（{text, href}）；字符串形状直接存 str。"""

    text: str | None = None
    href: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RelatedCollection:
    """related_collections 的对象形状（{id, relation, label}）；字符串形状
    直接存 str。"""

    id: str | None = None
    relation: str | None = None
    label: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Collection:
    """data/knowledge/content/collections/<id>.json（合集元数据登记）。

    策展字段联合形状（字符串/对象并存，仅 postgresql.json 非空）原样保留：
    ``scope.includes`` 全为对象、``excludes`` 全为字符串、``prerequisites``
    同数组内混字符串与对象、``related_collections`` 为对象。
    """

    file: str
    id: str | None = None
    title: str | None = None
    subtitle: str | None = None
    summary: str | None = None
    scope: Scope | None = None
    audience: tuple[str, ...] = ()
    prerequisites: tuple["str | PrerequisiteRef", ...] = ()
    outcomes: tuple[str, ...] = ()
    status: str | None = None
    series_order: tuple[str, ...] = ()
    recommended_start_series: str | None = None
    related_collections: tuple["str | RelatedCollection", ...] = ()
    updated_at: str | None = None
    migration_note: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SeriesStage:
    """系列子阶段（series.stages[] 元素，仅 postgresql 系列有）。"""

    id: str | None = None
    order: int | None = None
    title: str | None = None
    goal: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Series:
    """data/knowledge/content/series/<合集>-<系列>.json（系列元数据登记）。"""

    file: str
    id: str | None = None
    collection_id: str | None = None
    title: str | None = None
    summary: str | None = None
    learning_goal: str | None = None
    order: int | None = None
    status: str | None = None
    stages: tuple[SeriesStage, ...] = ()
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class DocumentItem:
    """文章登记条目（documents/<合集>-<系列>.json 的 items[] 元素）。

    ``spine`` 是布尔主线标记——与 learning-path 里的规则数组同名不同物。
    ``status`` 现状全为 "published"，与 platform.json enums.content_status
    两套词表并存，不转换。
    """

    id: str | None = None
    title: str | None = None
    source: str | None = None
    permalink: str | None = None
    order: int | None = None
    role: str | None = None
    status: str | None = None
    summary: str | None = None
    stage_id: str | None = None
    spine: bool | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class DocumentFile:
    """data/knowledge/content/documents/<合集>-<系列>.json（单文件登记）。"""

    file: str
    collection_id: str | None = None
    series_id: str | None = None
    items: tuple[DocumentItem, ...] = ()
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class KnowledgeConfig:
    """knowledge/ 下三类登记 + 平台契约 + 目录索引的聚合。

    collections/series/documents 按登记文件名排序（确定性）；展示顺序的
    权威源各自在 collection_index.items[].order、collection.series_order、
    document.order 字段里。
    """

    platform: PlatformContract | None = None
    collection_index: CollectionIndex | None = None
    collections: tuple[Collection, ...] = ()
    series: tuple[Series, ...] = ()
    documents: tuple[DocumentFile, ...] = ()


@dataclass(frozen=True, slots=True)
class PlatformConfig:
    """全部活动配置的聚合入口（load_platform_config 的返回值）。"""

    config_dir: str
    learning_path: LearningPathConfig | None = None
    journey: JourneyConfig | None = None
    date_overrides: DateOverrides | None = None
    redirects: Redirects | None = None
    habits: Habits | None = None
    retired_taxonomy_paths: RetiredTaxonomyPaths | None = None
    knowledge: KnowledgeConfig | None = None


# ---------------------------------------------------------------------------
# 实例 → 模型 的保真构造（坏形状不炸：缺键进默认值，原文在 raw）
# ---------------------------------------------------------------------------

def _as_dict(v: Any) -> Mapping[str, Any]:
    return v if isinstance(v, Mapping) else {}


def _as_list(v: Any) -> list[Any]:
    return list(v) if isinstance(v, list) else []


def _as_str(v: Any) -> str | None:
    return v if isinstance(v, str) else None


def _as_int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _as_bool(v: Any) -> bool | None:
    return v if isinstance(v, bool) else None


def _as_str_tuple(v: Any) -> tuple[str, ...]:
    return tuple(x for x in _as_list(v) if isinstance(x, str))


def _build_rule(d: Mapping[str, Any]) -> Rule:
    return Rule(
        path_prefix=_as_str(d.get("path_prefix")),
        path_exact=_as_str(d.get("path_exact")),
        path_regex=_as_str(d.get("path_regex")),
        category=_as_str(d.get("category")),
        tag=_as_str(d.get("tag")),
        title_contains=_as_str(d.get("title_contains")),
        any_of=tuple(
            _build_rule(x) for x in _as_list(d.get("any"))
            if isinstance(x, Mapping)),
        all_of=tuple(
            _build_rule(x) for x in _as_list(d.get("all"))
            if isinstance(x, Mapping)),
        catch_all="catch_all" in d,
        source=_as_str(d.get("source")),
        tier=_as_str(d.get("tier")),
        raw=dict(d),
    )


def _build_rules(v: Any) -> tuple[Rule, ...]:
    return tuple(_build_rule(x) for x in _as_list(v) if isinstance(x, Mapping))


def _build_spine(v: Any) -> tuple[SpineItem, ...]:
    items: list[SpineItem] = []
    for x in _as_list(v):
        if isinstance(x, Mapping):
            items.append(SpineItem(
                path_exact=_as_str(x.get("path_exact")),
                next=_as_str(x.get("next")),
                raw=dict(x)))
    return tuple(items)


def _build_stage(d: Mapping[str, Any]) -> Stage:
    return Stage(
        id=_as_str(d.get("id")),
        dir=_as_str(d.get("dir")),
        title=_as_str(d.get("title")),
        goal=_as_str(d.get("goal")),
        match=_build_rules(d.get("match")),
        spine=_build_spine(d.get("spine")),
        children=tuple(
            Child(
                id=_as_str(c.get("id")),
                title=_as_str(c.get("title")),
                goal=_as_str(c.get("goal")),
                match=_build_rules(c.get("match")),
                spine=_build_spine(c.get("spine")),
                raw=dict(c))
            for c in _as_list(d.get("children")) if isinstance(c, Mapping)),
        raw=dict(d),
    )


def _build_track(d: Mapping[str, Any], file_label: str, json_path: str,
                 diags: list[Diagnostic]) -> Track:
    """track 构造 + CFG-003（track_match → collection_match 改名集中于此）。"""
    new_match = d.get("collection_match")
    has_old = "track_match" in d
    if has_old:
        if new_match is not None:
            message = ("track_match 与 collection_match 并存：取 collection_match，"
                       "忽略 track_match")
        else:
            message = "废弃键 track_match（加载时已映射为 collection_match）"
        diags.append(Diagnostic(
            code=CFG_DEPRECATED, severity="warning", file=file_label,
            message=message, json_path=f"{json_path}.track_match",
            fix_hint="改用 collection_match"))
    match_source = new_match if new_match is not None else (
        d.get("track_match") if has_old else None)
    return Track(
        id=_as_str(d.get("id")),
        title=_as_str(d.get("title")),
        icon=_as_str(d.get("icon")),
        summary=_as_str(d.get("summary")),
        audience=_as_str(d.get("audience")),
        goal=_as_str(d.get("goal")),
        collection_match=_build_rules(match_source),
        fallback_stage=_as_str(d.get("fallback_stage")),
        stages=tuple(
            _build_stage(s) for s in _as_list(d.get("stages"))
            if isinstance(s, Mapping)),
        aliases=_as_str_tuple(d.get("aliases")),
        spine=_build_spine(d.get("spine")),
        display_stages=_as_str_tuple(d.get("display_stages")),
        raw=dict(d),
    )


def _build_learning_path(lf: "_LoadedFile", diags: list[Diagnostic]) -> LearningPathConfig:
    d = _as_dict(lf.instance)
    tracks = tuple(
        _build_track(t, lf.label, f"tracks[{i}]", diags)
        for i, t in enumerate(_as_list(d.get("tracks")))
        if isinstance(t, Mapping))
    history_d = _as_dict(d.get("history"))
    history = None
    if history_d:
        history = History(
            id=_as_str(history_d.get("id")),
            title=_as_str(history_d.get("title")),
            icon=_as_str(history_d.get("icon")),
            summary=_as_str(history_d.get("summary")),
            audience=_as_str(history_d.get("audience")),
            goal=_as_str(history_d.get("goal")),
            tracks=tuple(
                _build_track(t, lf.label, f"history.tracks[{i}]", diags)
                for i, t in enumerate(_as_list(history_d.get("tracks")))
                if isinstance(t, Mapping)),
            raw=dict(history_d))
    return LearningPathConfig(
        file=lf.label,
        version=_as_int(d.get("version")),
        updated=_as_str(d.get("updated")),
        home_stage_limit=_as_int(d.get("home_stage_limit")),
        note=_as_str(d.get("note")),
        tracks=tracks,
        history=history,
        raw=dict(d))


def _build_period(d: Mapping[str, Any]) -> Period:
    first_read: tuple[FirstReadItem, ...] | None = None
    if "first_read" in d:
        first_read = tuple(
            FirstReadItem(
                path=_as_str(x.get("path")),
                why=_as_str(x.get("why")),
                raw=dict(x))
            for x in _as_list(d.get("first_read")) if isinstance(x, Mapping))
    return Period(
        id=_as_str(d.get("id")),
        title=_as_str(d.get("title")),
        goal=_as_str(d.get("goal")),
        can_do=_as_str(d.get("can_do")),
        stages=_as_str_tuple(d.get("stages")),
        first_read=first_read,
        raw=dict(d))


def _build_journey(lf: "_LoadedFile") -> JourneyConfig:
    d = _as_dict(lf.instance)
    optional_d = d.get("optional")
    return JourneyConfig(
        file=lf.label,
        version=_as_int(d.get("version")),
        title=_as_str(d.get("title")),
        subtitle=_as_str(d.get("subtitle")),
        note=_as_str(d.get("note")),
        periods=tuple(
            _build_period(p) for p in _as_list(d.get("periods"))
            if isinstance(p, Mapping)),
        optional=_build_period(_as_dict(optional_d)) if isinstance(optional_d, Mapping) else None,
        raw=dict(d))


def _build_string_map(lf: "_LoadedFile") -> Mapping[str, str]:
    d = lf.instance
    if not isinstance(d, Mapping):
        return {}
    return {k: v for k, v in d.items() if isinstance(k, str) and isinstance(v, str)}


def _build_habits(lf: "_LoadedFile") -> Habits:
    d = _as_dict(lf.instance)
    steps: list[HabitStep] = []
    for s in _as_list(d.get("steps")):
        if not isinstance(s, Mapping):
            continue
        links = tuple(
            HabitLink(label=_as_str(l.get("label")), href=_as_str(l.get("href")),
                      raw=dict(l))
            for l in _as_list(s.get("links")) if isinstance(l, Mapping))
        steps.append(HabitStep(
            index=_as_int(s.get("index")),
            verb=_as_str(s.get("verb")),
            hint=_as_str(s.get("hint")),
            href=_as_str(s.get("href")),
            icon=_as_str(s.get("icon")),
            capstone=_as_bool(s.get("capstone")),
            links=links,
            raw=dict(s)))
    return Habits(
        file=lf.label,
        comment=_as_str(d.get("_comment")),
        lead=_as_str(d.get("lead")),
        title=_as_str(d.get("title")),
        steps=tuple(steps),
        raw=dict(d))


def _build_platform(lf: "_LoadedFile") -> PlatformContract:
    d = _as_dict(lf.instance)
    routes_d = _as_dict(d.get("routes"))
    enums_d = _as_dict(d.get("enums"))
    pres_d = _as_dict(d.get("presentation"))
    val_d = _as_dict(d.get("validation"))
    return PlatformContract(
        file=lf.label,
        schema_version=_as_str(d.get("schema_version")),
        platform=PlatformInfo(
            title=_as_str(_as_dict(d.get("platform")).get("title")),
            default_language=_as_str(_as_dict(d.get("platform")).get("default_language")),
            default_timezone=_as_str(_as_dict(d.get("platform")).get("default_timezone")),
            raw=dict(_as_dict(d.get("platform")))) if "platform" in d else None,
        routes=Routes(
            collection_index=_as_str(routes_d.get("collection_index")),
            collection=_as_str(routes_d.get("collection")),
            series=_as_str(routes_d.get("series")),
            document_permalink_source=_as_str(routes_d.get("document_permalink_source")),
            compat_note=_as_str(routes_d.get("compat_note")),
            raw=dict(routes_d)) if "routes" in d else None,
        enums=Enums(
            content_status=_as_str_tuple(enums_d.get("content_status")),
            document_role=_as_str_tuple(enums_d.get("document_role")),
            document_type=_as_str_tuple(enums_d.get("document_type")),
            series_phase_kind=_as_str_tuple(enums_d.get("series_phase_kind")),
            raw=dict(enums_d)) if "enums" in d else None,
        presentation=Presentation(
            home_collection_display=_as_str(pres_d.get("home_collection_display")),
            home_featured_collection_limit=_as_int(pres_d.get("home_featured_collection_limit")),
            show_archived_in_default_listing=_as_bool(pres_d.get("show_archived_in_default_listing")),
            show_document_word_count=_as_bool(pres_d.get("show_document_word_count")),
            show_estimated_minutes=_as_bool(pres_d.get("show_estimated_minutes")),
            show_breadcrumbs=_as_bool(pres_d.get("show_breadcrumbs")),
            collection_series_order_source=_as_str(pres_d.get("collection_series_order_source")),
            series_document_order_source=_as_str(pres_d.get("series_document_order_source")),
            raw=dict(pres_d)) if "presentation" in d else None,
        validation=ValidationRules(
            require_one_primary_series_per_document=_as_bool(val_d.get("require_one_primary_series_per_document")),
            require_document_permalink=_as_bool(val_d.get("require_document_permalink")),
            require_stage_order=_as_bool(val_d.get("require_stage_order")),
            allow_cross_collection_references=_as_bool(val_d.get("allow_cross_collection_references")),
            fail_on_unknown_parent_id=_as_bool(val_d.get("fail_on_unknown_parent_id")),
            raw=dict(val_d)) if "validation" in d else None,
        raw=dict(d))


def _build_collection_index(lf: "_LoadedFile") -> CollectionIndex:
    d = _as_dict(lf.instance)
    items = tuple(
        IndexEntry(
            id=_as_str(e.get("id")),
            file=_as_str(e.get("file")),
            order=_as_int(e.get("order")),
            status=_as_str(e.get("status")),
            raw=dict(e))
        for e in _as_list(d.get("items")) if isinstance(e, Mapping))
    return CollectionIndex(file=lf.label, items=items, raw=dict(d))


def _build_collection(lf: "_LoadedFile") -> Collection:
    d = _as_dict(lf.instance)
    scope_d = _as_dict(d.get("scope"))

    includes: list[str | ScopeInclude] = []
    for x in _as_list(scope_d.get("includes")):
        if isinstance(x, str):
            includes.append(x)
        elif isinstance(x, Mapping):
            includes.append(ScopeInclude(
                text=_as_str(x.get("text")), series=_as_str(x.get("series")),
                raw=dict(x)))

    prerequisites: list[str | PrerequisiteRef] = []
    for x in _as_list(d.get("prerequisites")):
        if isinstance(x, str):
            prerequisites.append(x)
        elif isinstance(x, Mapping):
            prerequisites.append(PrerequisiteRef(
                text=_as_str(x.get("text")), href=_as_str(x.get("href")),
                raw=dict(x)))

    related: list[str | RelatedCollection] = []
    for x in _as_list(d.get("related_collections")):
        if isinstance(x, str):
            related.append(x)
        elif isinstance(x, Mapping):
            related.append(RelatedCollection(
                id=_as_str(x.get("id")), relation=_as_str(x.get("relation")),
                label=_as_str(x.get("label")), raw=dict(x)))

    return Collection(
        file=lf.label,
        id=_as_str(d.get("id")),
        title=_as_str(d.get("title")),
        subtitle=_as_str(d.get("subtitle")),
        summary=_as_str(d.get("summary")),
        scope=Scope(
            includes=tuple(includes),
            excludes=_as_str_tuple(scope_d.get("excludes")),
            raw=dict(scope_d)) if "scope" in d else None,
        audience=_as_str_tuple(d.get("audience")),
        prerequisites=tuple(prerequisites),
        outcomes=_as_str_tuple(d.get("outcomes")),
        status=_as_str(d.get("status")),
        series_order=_as_str_tuple(d.get("series_order")),
        recommended_start_series=_as_str(d.get("recommended_start_series")),
        related_collections=tuple(related),
        updated_at=_as_str(d.get("updated_at")),
        migration_note=_as_str(d.get("migration_note")),
        raw=dict(d))


def _build_series(lf: "_LoadedFile") -> Series:
    d = _as_dict(lf.instance)
    stages = tuple(
        SeriesStage(
            id=_as_str(s.get("id")), order=_as_int(s.get("order")),
            title=_as_str(s.get("title")), goal=_as_str(s.get("goal")),
            raw=dict(s))
        for s in _as_list(d.get("stages")) if isinstance(s, Mapping))
    return Series(
        file=lf.label,
        id=_as_str(d.get("id")),
        collection_id=_as_str(d.get("collection_id")),
        title=_as_str(d.get("title")),
        summary=_as_str(d.get("summary")),
        learning_goal=_as_str(d.get("learning_goal")),
        order=_as_int(d.get("order")),
        status=_as_str(d.get("status")),
        stages=stages,
        raw=dict(d))


def _build_document_file(lf: "_LoadedFile") -> DocumentFile:
    d = _as_dict(lf.instance)
    items = tuple(
        DocumentItem(
            id=_as_str(x.get("id")),
            title=_as_str(x.get("title")),
            source=_as_str(x.get("source")),
            permalink=_as_str(x.get("permalink")),
            order=_as_int(x.get("order")),
            role=_as_str(x.get("role")),
            status=_as_str(x.get("status")),
            summary=_as_str(x.get("summary")),
            stage_id=_as_str(x.get("stage_id")) if "stage_id" in x else None,
            spine=_as_bool(x.get("spine")) if "spine" in x else None,
            raw=dict(x))
        for x in _as_list(d.get("items")) if isinstance(x, Mapping))
    return DocumentFile(
        file=lf.label,
        collection_id=_as_str(d.get("collection_id")),
        series_id=_as_str(d.get("series_id")),
        items=items,
        raw=dict(d))


# ---------------------------------------------------------------------------
# 文件展开与逐文件加载
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class _LoadedFile:
    """单个配置文件的加载产物（instance 不可用时为 None，诊断已收集）。"""

    label: str          # 诊断用路径：config-dir 字面值 + 相对路径
    rel: str            # 相对 config_dir 的 POSIX 路径
    schema_name: str
    instance: Any = None


def _config_dir_root(config_dir: str | Path) -> Path:
    path = Path(config_dir)
    return path if path.is_absolute() else REPO_ROOT / path


def _config_dir_prefix(config_dir: str | Path) -> str:
    text = str(config_dir).rstrip("/")
    return text if text else "."


def _expand_ref(config_dir: Path, data_ref: str) -> list[tuple[str, Path]]:
    """映射表条目 → [(相对 config_dir 的 POSIX 路径, 绝对路径)]，按路径排序。

    映射表条目以 ``data/`` 开头（登记处视角），替换为 config_dir 下的相对
    路径；显式登记但实际不存在的文件也返回（由 _load_file 报缺文件诊断，
    不静默跳过）。
    """
    rel_pattern = data_ref
    if rel_pattern.startswith(DATA_REF_PREFIX):
        rel_pattern = rel_pattern[len(DATA_REF_PREFIX):]
    if any(ch in rel_pattern for ch in "*?["):
        hits = sorted(
            p for p in config_dir.glob(rel_pattern)
            if p.is_file() and p.suffix == ".json")
        return [(p.relative_to(config_dir).as_posix(), p) for p in hits]
    exact = config_dir / rel_pattern
    return [(Path(rel_pattern).as_posix(), exact)]


def _load_file(label: str, rel: str, path: Path,
               schema_name: str) -> tuple[_LoadedFile, list[Diagnostic]]:
    """读一个文件 → schema 校验 + 未知字段/长 note 走查。

    任何失败都收集成诊断后返回（不抛、不跳过其余文件——详设 §5.1）。
    """
    diags: list[Diagnostic] = []
    try:
        text = path.read_text(encoding="utf-8")
        instance = json.loads(text)
    except FileNotFoundError:
        diags.append(Diagnostic(
            code=CFG_SCHEMA, severity="error", file=label,
            message="文件缺失：映射表登记了该文件但 config-dir 下不存在"))
        return _LoadedFile(label, rel, schema_name), diags
    except (OSError, UnicodeDecodeError) as exc:
        diags.append(Diagnostic(
            code=CFG_SCHEMA, severity="error", file=label,
            message=f"文件读取失败: {exc}"))
        return _LoadedFile(label, rel, schema_name), diags
    except json.JSONDecodeError as exc:
        diags.append(Diagnostic(
            code=CFG_SCHEMA, severity="error", file=label,
            message=f"JSON 解析失败: {exc}"))
        return _LoadedFile(label, rel, schema_name), diags

    validator = _validator(schema_name)
    for err in validator.iter_errors(instance):
        diags.append(Diagnostic(
            code=CFG_SCHEMA, severity="error", file=label,
            message=f"schema 校验失败: {err.message}",
            json_path=_strip_root(err.json_path)))

    schema = _schema(schema_name)
    for json_path, key in unknown_fields(schema, instance):
        diags.append(Diagnostic(
            code=CFG_UNKNOWN, severity="warning", file=label,
            message=f"未知字段 \"{key}\"（v0 政策：不阻塞）",
            json_path=json_path,
            fix_hint="在 schemas/ 对应 schema 登记该键，或从数据中删除"))

    notes: list[tuple[str, str, int]] = []
    _long_notes(instance, "$", notes)
    for json_path, key, length in notes:
        diags.append(Diagnostic(
            code=CFG_LONG_NOTE, severity="warning", file=label,
            message=f"note 键 \"{key}\" 长 {length} 字符（阈值 {LONG_NOTE_LIMIT}）",
            json_path=json_path,
            fix_hint="移入设计/迁移文档"))

    return _LoadedFile(label, rel, schema_name, instance), diags


# ---------------------------------------------------------------------------
# 聚合装配
# ---------------------------------------------------------------------------

_INDEX_REL = "knowledge/content/collections.json"
_COL_PREFIX = "knowledge/content/collections/"
_SERIES_PREFIX = "knowledge/content/series/"
_DOC_PREFIX = "knowledge/content/documents/"


def _assemble(by_rel: dict[str, _LoadedFile], config_dir_label: str,
              diags: list[Diagnostic]) -> PlatformConfig:
    """按已加载文件装配聚合模型；单文件不可用只影响自己的模型段。"""
    knowledge = KnowledgeConfig(
        platform=_build_platform(by_rel["knowledge/platform.json"])
        if "knowledge/platform.json" in by_rel else None,
        collection_index=_build_collection_index(by_rel[_INDEX_REL])
        if _INDEX_REL in by_rel else None,
        collections=tuple(
            _build_collection(lf) for rel, lf in sorted(by_rel.items())
            if rel.startswith(_COL_PREFIX)),
        series=tuple(
            _build_series(lf) for rel, lf in sorted(by_rel.items())
            if rel.startswith(_SERIES_PREFIX)),
        documents=tuple(
            _build_document_file(lf) for rel, lf in sorted(by_rel.items())
            if rel.startswith(_DOC_PREFIX)),
    )
    return PlatformConfig(
        config_dir=config_dir_label,
        learning_path=_build_learning_path(by_rel["learning-path.json"], diags)
        if "learning-path.json" in by_rel else None,
        journey=_build_journey(by_rel["journey.json"])
        if "journey.json" in by_rel else None,
        date_overrides=DateOverrides(
            file=by_rel["date-overrides.json"].label,
            mapping=_build_string_map(by_rel["date-overrides.json"]),
            raw=dict(_as_dict(by_rel["date-overrides.json"].instance)))
        if "date-overrides.json" in by_rel else None,
        redirects=Redirects(
            file=by_rel["redirects.json"].label,
            mapping=_build_string_map(by_rel["redirects.json"]),
            raw=dict(_as_dict(by_rel["redirects.json"].instance)))
        if "redirects.json" in by_rel else None,
        habits=_build_habits(by_rel["habits.json"])
        if "habits.json" in by_rel else None,
        retired_taxonomy_paths=RetiredTaxonomyPaths(
            file=by_rel["retired-taxonomy-paths.json"].label,
            paths=_as_str_tuple(by_rel["retired-taxonomy-paths.json"].instance),
            raw={"paths": by_rel["retired-taxonomy-paths.json"].instance}
            if isinstance(by_rel["retired-taxonomy-paths.json"].instance, list)
            else {})
        if "retired-taxonomy-paths.json" in by_rel else None,
        knowledge=knowledge,
    )


def load_platform_config(
    config_dir: str | Path,
) -> tuple[PlatformConfig, list[Diagnostic]]:
    """加载全部活动配置 → (聚合模型, 诊断)。

    - ``config_dir`` 相对仓库根解析（默认 ``data/``），绝对路径原样用。
    - 文件清单来自 ``schemas/README.md`` 映射表（唯一登记处）。
    - 全部文件都处理完才返回：单文件 schema 失败/缺文件不跳过其余文件，
      诊断一次报全（详设 §5.1 硬要求）。
    """
    root = _config_dir_root(config_dir)
    prefix = _config_dir_prefix(config_dir)
    mapping = _load_mapping()

    by_rel: dict[str, _LoadedFile] = {}
    diags: list[Diagnostic] = []
    for data_ref, schema_name in mapping:
        for rel, path in _expand_ref(root, data_ref):
            loaded, file_diags = _load_file(f"{prefix}/{rel}", rel, path, schema_name)
            by_rel[rel] = loaded
            diags.extend(file_diags)

    config = _assemble(by_rel, prefix, diags)
    return config, diags


# ---------------------------------------------------------------------------
# 告警白名单（详设 §10-1：--strict 下已知 warning 白名单机制）
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class AllowlistEntry:
    """一条白名单：某文件的某码允许降级。file 可为 glob；max_count 省略=不限。"""

    code: str
    file: str
    max_count: int | None = None


@dataclass(frozen=True, slots=True)
class Allowlist:
    entries: tuple[AllowlistEntry, ...] = ()


def load_allowlist(path: str | Path) -> Allowlist:
    """读白名单文件 → Allowlist。

    文件形状：JSON 数组，元素为 ``{"code": "CFG-002", "file":
    "data/learning-path.json", "max_count": 3}``（max_count 可省略）；
    也兼容 ``{"entries": [...]}`` 包装。形状不对抛 ValueError（CLI 层按
    用法错误处理，退出码 2）。
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, Mapping):
        data = data.get("entries")
    if not isinstance(data, list):
        raise ValueError("allowlist 文件应为条目数组或 {\"entries\": [...]}")
    entries: list[AllowlistEntry] = []
    for i, item in enumerate(data):
        if not isinstance(item, Mapping):
            raise ValueError(f"allowlist 条目 #{i} 不是对象: {item!r}")
        code = item.get("code")
        file_ref = item.get("file")
        if not isinstance(code, str) or not isinstance(file_ref, str):
            raise ValueError(
                f"allowlist 条目 #{i} 需要 string 的 code 与 file: {item!r}")
        max_count = item.get("max_count")
        if max_count is not None:
            if isinstance(max_count, bool) or not isinstance(max_count, int) or max_count < 0:
                raise ValueError(
                    f"allowlist 条目 #{i} 的 max_count 应为非负整数: {item!r}")
        entries.append(AllowlistEntry(code=code, file=file_ref, max_count=max_count))
    return Allowlist(entries=tuple(entries))


def _file_matches(entry_file: str, diag_file: str) -> bool:
    """file 支持精确路径与 glob（fnmatch 语义，* 不跨目录时照常用）。"""
    if entry_file == diag_file:
        return True
    if any(ch in entry_file for ch in "*?["):
        return fnmatch.fnmatchcase(diag_file, entry_file)
    return False


def apply_allowlist(
    diagnostics: list[Diagnostic], allowlist: Allowlist
) -> list[Diagnostic]:
    """命中白名单的诊断降为 info（不是删除——总数保留可见）。

    - error 级永不降级：白名单是「已知 warning」机制，不许被用来压错误。
    - max_count 是配额上限：同一 entry 命中的诊断按 (file, json_path,
      message) 排序后只降前 N 条，超出的保持原级别——``--strict`` 下即
      失败，防止已知 warning 静默增长（详设 §10-1）。
    - 多条 entry 可命中同一诊断：按 entries 顺序依次消耗各自配额。
    """
    out = list(diagnostics)
    downgraded: set[int] = set()
    for entry in allowlist.entries:
        matched = sorted(
            (i for i, d in enumerate(out)
             if i not in downgraded
             and d.severity != "error"
             and d.code == entry.code
             and _file_matches(entry.file, d.file)),
            key=lambda i: (
                out[i].file, out[i].json_path or "", out[i].message))
        quota = len(matched) if entry.max_count is None else min(
            entry.max_count, len(matched))
        for i in matched[:quota]:
            out[i] = dataclasses_replace(out[i], severity="info")
            downgraded.add(i)
    return out


