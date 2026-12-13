"""内容路径组织：规则模型、解析器与静态检查（详设 §5.3、§4.2；开发计划 PR-4）。

本模块只解析**平台无关的内容组织规则**，不生成博客合集/系列归属——
那是博客平台视图的事（views/ 属 PR-5）。当前仓库路径本身唯一定位文档，
规范键 = 相对内容根（迁移期 ``docs/``）的 POSIX 路径，语义正本在
``content/discover.py``。目录树表达默认内容层级，显式规则用于例外覆盖；
无规则命中的文档**仍然有效**（``status="unmatched"`` 不阻止文档存在，
只报 ``ORG-001`` info——新内容模型不要求每篇必归类）。

## 规则模型

一条规则 = 一个谓词（三选一，或 ``catch_all`` 兜底）+ 产出：

- ``path_prefix``：rel_path 以该字符串开头（字符串前缀语义，正本 =
  旧 ``build-learning-path.match_rule`` 的 ``startswith``）；
- ``path_exact``：rel_path 完全等于该字符串；
- ``path_regex``：``re.search`` 命中 rel_path（正本同上）；
- ``catch_all``：无条件命中（兜底；静态检查要求它声明在末位，ORG-010）。

每条规则产出零或多个 content topic id（``topics``）与层级段
（``path_segments``）。旧规则表的 ``category`` / ``tag`` /
``title_contains`` / ``any`` / ``all`` 组合谓词**不迁入**：§5.3 的谓词
表只有路径三种；标题/分类/标签是展示层事实，不是路径组织。

## 优先级语义（§5.3 明文）

1. **更深路径优先**。规则深度 = 谓词模式里的路径段数：
   ``source-tracks/llm-dev/`` = 2；``path_exact`` 把文件名也算一段，
   所以精确文件规则天然深于覆盖它的目录前缀规则；``path_regex`` 没有
   路径形状，深度记 0，排在一切路径形状规则之后（要用正则覆盖某目录
   前缀，请写更深的显式规则）；``catch_all`` 记 -1。
2. **同深度按显式声明顺序优先**。全局声明顺序 = roots 数组在前、rules
   数组在后，各按数组下标。同深度多条规则都命中时，**只由声明顺序
   第一条定归属**（码表对 ORG-012 的注记即「顺序短路语义下允许」）；
   全部命中都记入 ``matched_rules``（``winning`` 标记谁定的归属）并报
   ``ORG-012`` info。**不使用数组「首合集命中」推断展示归属**——那是
   旧 classify 的合集分配行为，属博客视图对照（PR-5），不属本模块。
3. **命中一条最深规则即得该主题**：trail 的 ``content_topics`` /
   ``path_segments`` 来自获胜规则（一条规则可产出多个 topic）；topic
   id 取目录名（v0 机械推导约定，层级链在 ``path_segments``）。

## 旧 classify / fallback_stage 的语义映射（ORG-002 / ORG-003）

旧 ``build-learning-path.classify``（迁移对照正本，详设 §2.3-4/§2.3-5）：

1. 按声明顺序试各合集的 ``track_match``，第一条命中的合集收编该文档；
2. 合集内按系列顺序试 ``stages[].match``（互斥贪心，先命中先占位）；
3. 都不中 → 落进该合集声明的 ``fallback_stage``（旧规则表 19 个合集
   **全部**显式声明了 fallback_stage）；守卫测试钉住 ``fallback_posts``
   必须为空——**兜底只防崩溃，不防偷懒**。

新模型没有合集/系列/兜底概念（归属是博客视图的事）。这两码作为
**迁移对照期钩子**保留，触发条件由层级声明 + ``migration_fallback``
显式声明承载：

- root 规则（``hierarchy`` 非空）声明其领地的层级语义；层级名的
  **第一层**（v0 = ``collection``）对应旧 ``track_match`` 层。合集层
  规则 = 层级 root 下一层的 ``path_prefix`` 规则（层级是目录层；
  ``path_exact`` 在该深度指向的是文件，不是层级）。
- 一篇文档的获胜规则正好是它领地的合集层规则（即解析止步于合集层，
  没命中任何更深的规则）→ 对应旧 classify「命中了 track 但没命中
  任何系列」的人群：
  - 该规则声明了 ``migration_fallback: true`` → **ORG-002** warning
    （旧 fallback_stage 吸收人群的对照标记）；
  - 没声明 → **ORG-003** error（旧模型「子阶段无命中且无兜底」——
    旧代码会把这种文档静默塞进最后一个系列，守卫测试会红）。
- 获胜规则更深（文档有自己的系列/子阶段层规则）、获胜规则是
  path_exact/regex、或文档不在任何层级 root 领地内 → 不触发迁移诊断。

``migration_fallback`` 声明语义（写规则文件时照这个意思写）：
**「最终命中本规则所在合集层、且未命中任何更深规则的文档，对应旧版
fallback_stage 吸收人群」**。声明只驱动对照诊断，**不做任何归属
重指派**——旧算法「把兜底文档塞进 fallback 系列」的行为明令禁止
迁入（§5.3：最深规则即得主题）。

v0 规则文件由 ``tools/derive-organization-rules-v0.py`` 从 docs/ 目录
事实机械推导：合集层规则全部声明 ``migration_fallback``（镜像旧规则表
19 个合集全部显式声明 fallback_stage 的事实）。当前语料上该人群 = 各
合集目录直属的 ``_index.md``（目录元数据，旧链从不把它们当文章分类）
——ORG-002 在迁移期属 ``--strict`` 白名单 warning，不是待修缺陷；
PR-5 对照时按 kind 过滤。

## 结构非法 vs 数据可疑

解析（``parse_rules`` / ``load_rules``）对**结构性垃圾**直接 ValueError
（零/多谓词、字段类型不对、roots/rules 形状不对）——让规则在模型里
无法表达的文件在加载边界就该炸。**语义质量**问题（正则语法错、无效
路径、dead rule、重叠、未知 topic、catch_all 位置）走 ``validate_rules``
的诊断，逐条报出、不中断（§5.6：一次报出所有可发现的错误）。

## Trail 边界（§4.2）

``OrganizationTrail`` 不含 collection_id / series_id / home_order /
URL——那些是博客平台视图字段。trail 结果落到
``DocumentRecord.content_topics`` 的接线入口是 :func:`organize_records`
（PR-5）：层级链（``path_segments``）只随 trail/结果对象走，不进记录。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Literal

from blog_builder.content.model import DocumentRecord
from blog_builder.diagnostics import Diagnostic

__all__ = [
    "DEFAULT_RULES_PATH",
    "ORG_CATCH_ALL_NOT_LAST_CODE",
    "ORG_DEAD_RULE_CODE",
    "ORG_INVALID_RULE_CODE",
    "ORG_MIGRATION_FALLBACK_CODE",
    "ORG_MIGRATION_NO_FALLBACK_CODE",
    "ORG_OVERLAP_CODE",
    "ORG_UNKNOWN_TOPIC_CODE",
    "ORG_UNMATCHED_CODE",
    "OrganizationResult",
    "OrganizationRule",
    "OrganizationRules",
    "OrganizationTrail",
    "PREDICATE_KEYS",
    "RuleMatch",
    "load_rules",
    "organize",
    "organize_records",
    "parse_rules",
    "resolve_document",
    "rule_matches",
    "validate_rules",
]

#: 路径谓词键（§5.3 三种；``catch_all`` 是独立的无条件谓词）。
PREDICATE_KEYS: tuple[str, ...] = ("path_prefix", "path_exact", "path_regex")

TrailStatus = Literal["matched", "unmatched"]

#: ``path_regex`` / ``catch_all`` 没有路径段可言的深度（见模块 docstring
#: 的优先级语义：正则排在没有路径形状的一档，catch_all 再往后）。
REGEX_DEPTH = 0
CATCH_ALL_DEPTH = -1

ORG_UNMATCHED_CODE = "ORG-001"
ORG_MIGRATION_FALLBACK_CODE = "ORG-002"
ORG_MIGRATION_NO_FALLBACK_CODE = "ORG-003"
ORG_CATCH_ALL_NOT_LAST_CODE = "ORG-010"
ORG_DEAD_RULE_CODE = "ORG-011"
ORG_OVERLAP_CODE = "ORG-012"
ORG_INVALID_RULE_CODE = "ORG-013"
ORG_UNKNOWN_TOPIC_CODE = "ORG-014"

#: v0 规则文件（与本模块同目录；PR-9 被 content-model/organization.yaml
#: 取代后随推导脚本一起删除）。
DEFAULT_RULES_PATH = Path(__file__).with_name("organization-rules-v0.json")

#: parse_rules 未带 source_path 时，RuleMatch/诊断里显示的来源占位。
UNSOURCE_RULES_FILE = "<rules>"


# ---------------------------------------------------------------------------
# 规则模型
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class OrganizationRule:
    """一条路径组织规则（详设 §5.3 的规则模型）。

    ``predicate`` ∈ path_prefix / path_exact / path_regex / catch_all；
    ``pattern`` 是谓词参数（catch_all 为空串）。``json_path`` / ``order``
    由解析器按规则在文件里的位置填（``rules[3]`` / 全局声明序），
    ``depth`` 按 docstring 的优先级语义推导——三者都是解析产物，
    手工构造规则时可用 :func:`parse_rules` 或自行补齐。
    """

    predicate: str
    pattern: str
    topics: tuple[str, ...] = ()
    path_segments: tuple[str, ...] = ()
    #: 仅 root 规则（roots 数组）可声明：领地层级语义，``-`` 连接的
    #: 层级名（v0 = ``collection-series-document``）。第一层是合集层，
    #: 是 ORG-002/003 迁移钩子的锚点。
    hierarchy: str | None = None
    #: 迁移对照声明，语义见模块 docstring（ORG-002/003）。
    migration_fallback: bool = False
    note: str | None = None
    json_path: str = ""
    order: int = 0
    depth: int = 0


@dataclass(frozen=True, slots=True)
class OrganizationRules:
    """一份规则文件解析后的领域模型（详设 §5.3）。"""

    roots: tuple[OrganizationRule, ...] = ()
    rules: tuple[OrganizationRule, ...] = ()
    #: 已声明的主题表（ORG-014 的比对基准）；None = 文件未声明主题表，
    #: 此时跳过未知 topic 检查。
    topics: tuple[str, ...] | None = None
    derived_from: dict[str, str] = field(default_factory=dict)
    version: int | None = None
    source_path: str | None = None

    @property
    def all_rules(self) -> tuple[OrganizationRule, ...]:
        """全局声明序列：roots 在前、rules 在后（同深度平手用它定序）。"""
        return self.roots + self.rules

    @property
    def rules_file(self) -> str:
        """诊断与 RuleMatch 显示的规则文件来源。"""
        return self.source_path or UNSOURCE_RULES_FILE

    @property
    def declared_topics(self) -> frozenset[str] | None:
        return frozenset(self.topics) if self.topics is not None else None


def _pattern_parts(pattern: str) -> tuple[str, ...]:
    """谓词模式的路径段（空段过滤）。

    ``source-tracks/llm-dev/`` → ``("source-tracks", "llm-dev")``；
    尾部斜杠只表示「目录前缀」，不产生空段。
    """
    return tuple(p for p in pattern.split("/") if p)


def _rule_depth(predicate: str, pattern: str) -> int:
    """规则深度（docstring「优先级语义」第 1 条）。"""
    if predicate == "catch_all":
        return CATCH_ALL_DEPTH
    if predicate == "path_regex":
        return REGEX_DEPTH
    return len(_pattern_parts(pattern))


@lru_cache(maxsize=None)
def _compile_regex(pattern: str) -> re.Pattern[str] | None:
    """正则编译缓存。语法错误返回 None（validate_rules 负责报警 ORG-013，
    解析期不炸——加载边界一次报出所有可发现的错误由 validate 承担）。"""
    try:
        return re.compile(pattern)
    except re.error:
        return None


def rule_matches(rule: OrganizationRule, rel_path: str) -> bool:
    """一条规则对一个规范 rel_path 是否命中（正本 = 旧 match_rule 的
    路径三谓词语义；正则语法错误的规则永远不命中，由 ORG-013 报警）。"""
    if rule.predicate == "catch_all":
        return True
    if rule.predicate == "path_prefix":
        return rel_path.startswith(rule.pattern)
    if rule.predicate == "path_exact":
        return rel_path == rule.pattern
    if rule.predicate == "path_regex":
        compiled = _compile_regex(rule.pattern)
        return compiled is not None and compiled.search(rel_path) is not None
    return False


# ---------------------------------------------------------------------------
# 解析（结构性垃圾在加载边界直接 ValueError，见模块 docstring）
# ---------------------------------------------------------------------------


def _parse_rule(
    raw: object,
    *,
    array: str,
    index: int,
    order: int,
    is_root: bool,
    roots: tuple[OrganizationRule, ...],
) -> OrganizationRule:
    """解析单条规则。结构性错误抛 ValueError（含 ``<array>[<index>]`` 定位）。"""
    where = f"{array}[{index}]"
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: 规则必须是对象，得到 {type(raw).__name__}")

    path_keys = [k for k in PREDICATE_KEYS if k in raw]
    has_catch_all = "catch_all" in raw
    if raw.get("catch_all") not in (None, False, True):
        raise ValueError(f"{where}: catch_all 必须是布尔值")
    if len(path_keys) + (1 if has_catch_all else 0) != 1:
        raise ValueError(
            f"{where}: 一条规则必须有且只有一个谓词"
            f"（{', '.join(PREDICATE_KEYS)} 或 catch_all），"
            f"得到 {path_keys + (['catch_all'] if has_catch_all else [])}"
        )
    if has_catch_all:
        if path_keys:
            raise ValueError(f"{where}: catch_all 与路径谓词不能同时声明")
        predicate, pattern = "catch_all", ""
    else:
        predicate = path_keys[0]
        pattern = raw[predicate]
        if not isinstance(pattern, str) or not pattern:
            raise ValueError(f"{where}: {predicate} 必须是非空字符串")

    if not is_root and "hierarchy" in raw:
        raise ValueError(f"{where}: hierarchy 只能声明在 roots 数组的 root 规则上")
    if is_root and "migration_fallback" in raw:
        raise ValueError(
            f"{where}: migration_fallback 只能声明在主题规则上（root 规则"
            f"自身获胜不构成「止步于合集层」，声明必然是死配置）"
        )
    hierarchy = raw.get("hierarchy")
    if hierarchy is not None and not isinstance(hierarchy, str):
        raise ValueError(f"{where}: hierarchy 必须是字符串")
    migration_fallback = raw.get("migration_fallback", False)
    if not isinstance(migration_fallback, bool):
        raise ValueError(f"{where}: migration_fallback 必须是布尔值")
    note = raw.get("note")
    if note is not None and not isinstance(note, str):
        raise ValueError(f"{where}: note 必须是字符串")

    topics_raw = raw.get("topics", [])
    if not isinstance(topics_raw, list) or not all(
        isinstance(t, str) for t in topics_raw
    ):
        raise ValueError(f"{where}: topics 必须是字符串数组")
    topics = tuple(topics_raw)

    depth = _rule_depth(predicate, pattern)
    segments_raw = raw.get("path_segments")
    if segments_raw is not None:
        if not isinstance(segments_raw, list) or not all(
            isinstance(s, str) for s in segments_raw
        ):
            raise ValueError(f"{where}: path_segments 必须是字符串数组")
        segments = tuple(segments_raw)
    else:
        segments = _derive_segments(predicate, pattern, is_root, roots, depth)

    return OrganizationRule(
        predicate=predicate,
        pattern=pattern,
        topics=topics,
        path_segments=segments,
        hierarchy=hierarchy,
        migration_fallback=migration_fallback,
        note=note,
        json_path=where,
        order=order,
        depth=depth,
    )


def _derive_segments(
    predicate: str,
    pattern: str,
    is_root: bool,
    roots: tuple[OrganizationRule, ...],
    depth: int,
) -> tuple[str, ...]:
    """未显式声明 path_segments 时按「层级 root 下的目录链」推导。

    root 规则自身不产出层级段（§6.2 示例：root 声明领地，更深规则提供
    层级段）；regex / catch_all 没有路径形状，段为空；path_exact 的
    最后一段是文件名不是目录层，剥掉。找管领 root 时取**最深**的、
    模式是本规则模式字符串前缀且更浅的 root；没有则给全链。
    """
    if is_root or predicate in ("path_regex", "catch_all"):
        return ()
    parts = _pattern_parts(pattern)
    if predicate == "path_exact":
        parts = parts[:-1]
    governing = None
    for root in sorted(roots, key=lambda r: r.depth, reverse=True):
        if root.depth < depth and pattern.startswith(root.pattern):
            governing = root
            break
    if governing is None:
        return parts
    return parts[len(_pattern_parts(governing.pattern)):]


def parse_rules(
    data: object, source_path: str | None = None
) -> OrganizationRules:
    """把规则文件 JSON 解析成 :class:`OrganizationRules`。

    ``source_path`` 记录来源（诊断与 RuleMatch 的 ``rules_file`` 用）。
    结构性垃圾（非对象、roots/rules 形状不对、零/多谓词、字段类型
    不对）抛 ValueError——见模块 docstring「结构非法 vs 数据可疑」。
    """
    if not isinstance(data, dict):
        raise ValueError(f"规则文件顶层必须是对象，得到 {type(data).__name__}")

    version = data.get("version")
    if version is not None and not isinstance(version, int):
        raise ValueError("version 必须是整数")
    derived_from_raw = data.get("derived_from", {})
    if not isinstance(derived_from_raw, dict) or not all(
        isinstance(k, str) and isinstance(v, str)
        for k, v in derived_from_raw.items()
    ):
        raise ValueError("derived_from 必须是字符串到字符串的映射")
    topics_raw = data.get("topics")
    if topics_raw is not None:
        if not isinstance(topics_raw, list) or not all(
            isinstance(t, str) for t in topics_raw
        ):
            raise ValueError("topics 必须是字符串数组（已声明的主题表）")

    roots_raw = data.get("roots", [])
    rules_raw = data.get("rules", [])
    if not isinstance(roots_raw, list) or not isinstance(rules_raw, list):
        raise ValueError("roots 与 rules 必须是数组")

    roots: list[OrganizationRule] = []
    for i, raw in enumerate(roots_raw):
        roots.append(
            _parse_rule(
                raw, array="roots", index=i, order=i, is_root=True, roots=()
            )
        )
    rules: list[OrganizationRule] = []
    base = len(roots)
    for j, raw in enumerate(rules_raw):
        rules.append(
            _parse_rule(
                raw,
                array="rules",
                index=j,
                order=base + j,
                is_root=False,
                roots=tuple(roots),
            )
        )

    return OrganizationRules(
        roots=tuple(roots),
        rules=tuple(rules),
        topics=tuple(topics_raw) if topics_raw is not None else None,
        derived_from=dict(derived_from_raw),
        version=version,
        source_path=source_path,
    )


def _rules_source_path(path: Path) -> str:
    """规则文件的诊断来源：仓库相对 POSIX 路径（Diagnostic 的约定），
    不在 git 仓库里时退回绝对 POSIX 路径。与 discover 的
    ``_diagnostic_file`` 同一约定。"""
    for parent in (path, *path.parents):
        if (parent / ".git").exists():
            try:
                return path.resolve().relative_to(parent.resolve()).as_posix()
            except ValueError:
                break
    return path.resolve().as_posix()


def load_rules(
    path: str | Path | None = None,
) -> OrganizationRules:
    """加载规则文件（默认 = v0 文件）。JSON 语法错误向上抛
    （json.JSONDecodeError）；结构错误由 :func:`parse_rules` 抛 ValueError。"""
    rules_path = Path(path) if path is not None else DEFAULT_RULES_PATH
    data = json.loads(rules_path.read_text(encoding="utf-8"))
    return parse_rules(data, source_path=_rules_source_path(rules_path))


# ---------------------------------------------------------------------------
# 解析器（详设 §5.3 的解析语义与优先级）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RuleMatch:
    """一条命中记录：规则本体 + 它在规则文件里的位置（§4.2）。"""

    rule: OrganizationRule
    rules_file: str
    json_path: str
    depth: int
    order: int
    #: 是否由这条规则定归属（同深度按声明顺序第一条；见 docstring）。
    winning: bool


@dataclass(frozen=True, slots=True)
class OrganizationTrail:
    """一篇文档的路径组织轨迹（详设 §4.2）。

    **不含** collection_id / series_id / home_order / URL——平台视图
    字段不进内容域。
    """

    rel_path: str
    content_topics: tuple[str, ...]
    path_segments: tuple[str, ...]
    matched_rules: tuple[RuleMatch, ...]
    status: TrailStatus


def _dedup(items: tuple[str, ...]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return tuple(out)


def resolve_document(
    rel_path: str, rules: OrganizationRules
) -> OrganizationTrail:
    """解析一篇文档的路径组织（详设 §5.3 的解析语义）。

    逐条试全部规则，命中者按 ``(depth, order)`` 升序记入
    ``matched_rules``；最深者获胜，同深度按声明顺序取第一条定归属。
    无命中 → ``status="unmatched"``，主题与层级段为空——文档仍有效。
    """
    matched = [r for r in rules.all_rules if rule_matches(r, rel_path)]
    if not matched:
        return OrganizationTrail(
            rel_path=rel_path,
            content_topics=(),
            path_segments=(),
            matched_rules=(),
            status="unmatched",
        )
    winning_depth = max(r.depth for r in matched)
    # 顺序短路：同深度按声明顺序第一条定归属（ORG-012 注记的语义）。
    winner = min(
        (r for r in matched if r.depth == winning_depth),
        key=lambda r: r.order,
    )
    matched_rules = tuple(
        RuleMatch(
            rule=r,
            rules_file=rules.rules_file,
            json_path=r.json_path,
            depth=r.depth,
            order=r.order,
            winning=(r is winner),
        )
        for r in sorted(matched, key=lambda r: (r.depth, r.order))
    )
    return OrganizationTrail(
        rel_path=rel_path,
        content_topics=_dedup(winner.topics),
        path_segments=_dedup(winner.path_segments),
        matched_rules=matched_rules,
        status="matched",
    )


# ---------------------------------------------------------------------------
# 语料级组织（逐篇 trail + 文档级诊断：ORG-001 / ORG-012 / ORG-002 / ORG-003）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class OrganizationResult:
    """全量语料的组织结果。trails 按 rel_path 稳定排序（§4.4）。"""

    trails: tuple[OrganizationTrail, ...]
    diagnostics: tuple[Diagnostic, ...]

    def trail_for(self, rel_path: str) -> OrganizationTrail | None:
        for trail in self.trails:
            if trail.rel_path == rel_path:
                return trail
        return None


def _governing_root(matched: list[OrganizationRule]) -> OrganizationRule | None:
    """命中规则里最深的一个层级 root（声明了 hierarchy 的）。"""
    roots = [r for r in matched if r.hierarchy]
    if not roots:
        return None
    return max(roots, key=lambda r: r.depth)


def organize(
    rel_paths: Iterable[str],
    rules: OrganizationRules,
    *,
    file_for: Callable[[str], str] | None = None,
) -> OrganizationResult:
    """全量语料组织：逐篇 :func:`resolve_document` + 文档级诊断。

    ``file_for`` 把 rel_path 映射成诊断的 ``file`` 字段（仓库相对路径；
    正本 = discover 的 ``_diagnostic_file`` 约定）。缺省用 rel_path 本身。

    诊断（文档级；规则级在 :func:`validate_rules`）：

    - ``ORG-001`` info：未命中任何规则（允许；不阻断）；
    - ``ORG-012`` info：同深度多条规则同时命中（动态重叠；静态重叠
      检查也在 validate_rules）；
    - ``ORG-002`` / ``ORG-003``：迁移对照钩子，语义见模块 docstring。
    """
    trails: list[OrganizationTrail] = []
    diagnostics: list[Diagnostic] = []
    for rel_path in sorted(set(rel_paths)):
        trail = resolve_document(rel_path, rules)
        trails.append(trail)
        file = file_for(rel_path) if file_for is not None else rel_path

        if trail.status == "unmatched":
            diagnostics.append(
                Diagnostic(
                    code=ORG_UNMATCHED_CODE,
                    severity="info",
                    file=file,
                    message="未命中任何路径组织规则（允许；文档仍有效）",
                    fix_hint="如需归类，补一条覆盖该路径的规则（§5.3：无命中不阻断）",
                )
            )
            continue

        matched = trail.matched_rules
        top_depth = matched[-1].depth
        tied = [m for m in matched if m.depth == top_depth]
        if len(tied) > 1:
            names = ", ".join(m.json_path for m in tied)
            diagnostics.append(
                Diagnostic(
                    code=ORG_OVERLAP_CODE,
                    severity="info",
                    file=rules.rules_file,
                    json_path=tied[0].json_path,
                    message=(
                        f"同深度规则重叠：{names} 都命中 {rel_path}，"
                        f"由声明顺序靠前的 {tied[0].json_path} 定归属"
                    ),
                    fix_hint="收紧其中一条的谓词，消除同深度重叠（顺序短路语义下允许）",
                )
            )

        root = _governing_root([m.rule for m in matched])
        winner = next(m.rule for m in matched if m.winning)
        if (
            root is not None
            and winner.depth == root.depth + 1
            and winner.predicate == "path_prefix"
        ):
            if winner.migration_fallback:
                diagnostics.append(
                    Diagnostic(
                        code=ORG_MIGRATION_FALLBACK_CODE,
                        severity="warning",
                        file=file,
                        json_path=winner.json_path,
                        message=(
                            f"解析止步于合集层规则 {winner.pattern!r}"
                            "（旧 classify 下对应 fallback_stage 吸收人群；"
                            "迁移对照标记，归属不变）"
                        ),
                        fix_hint="迁移对照期白名单 warning；PR-9 换 curated 规则后随 ORG-002 一起退役",
                    )
                )
            else:
                diagnostics.append(
                    Diagnostic(
                        code=ORG_MIGRATION_NO_FALLBACK_CODE,
                        severity="error",
                        file=file,
                        json_path=winner.json_path,
                        message=(
                            f"解析止步于合集层规则 {winner.pattern!r} 且未声明"
                            " migration_fallback（旧模型：子阶段无命中且无兜底）"
                        ),
                        fix_hint=(
                            "为该合集层规则声明 migration_fallback，或补上"
                            "覆盖该文档的更深规则（不许静默塞进兜底）"
                        ),
                    )
                )

    return OrganizationResult(
        trails=tuple(trails), diagnostics=tuple(diagnostics)
    )


def organize_records(
    records: Sequence[DocumentRecord],
    rules: OrganizationRules,
    *,
    file_for: Callable[[str], str] | None = None,
) -> tuple[list[DocumentRecord], OrganizationResult]:
    """把组织轨迹接线回文档记录（PR-5 交付物：``content_topics`` 回填）。

    ``DocumentRecord.content_topics`` 在 PR-3/4 交付时恒为空（model.py
    注记「PR-4 落地，本 PR 恒空」）；本函数是那层接线的唯一入口：

    1. 逐篇 :func:`resolve_document`（:func:`organize` 的全量入口，
       含 ORG-001/002/003/012 文档级诊断）；
    2. 用 ``dataclasses.replace`` 产出**新记录**（frozen 模型，原记录
       不动），把获胜规则的 ``content_topics`` 填回 ``content_topics``。

    层级链（``path_segments``）与规则命中明细**不进记录**（§4.2：
    trail 才携带层级链；记录的平台无关事实只到 topic）——需要层级链
    的消费方（views/plan）用返回的 :class:`OrganizationResult`。

    返回 ``(填好的记录列表, 组织结果)``；记录顺序与输入一致。
    """
    result = organize((r.rel_path for r in records), rules, file_for=file_for)
    trails = {t.rel_path: t for t in result.trails}
    filled = [
        replace(r, content_topics=trails[r.rel_path].content_topics)
        for r in records
    ]
    return filled, result


# ---------------------------------------------------------------------------
# 静态检查（规则级诊断：ORG-010 / 011 / 012 / 013 / 014）
# ---------------------------------------------------------------------------


def _prefix_parts_strict(pattern: str) -> tuple[str, ...] | None:
    """路径前缀的严格分段；形式非法返回 None（ORG-013）。

    非法 = 首尾空白、反斜杠、绝对路径（开头 ``/``）、内层空段
    （``a//b``）、``.`` / ``..`` 段。尾部一个空段（目录前缀的
    ``/`` 结尾）合法。
    """
    if pattern != pattern.strip() or "\\" in pattern or pattern.startswith("/"):
        return None
    parts = pattern.split("/")
    if parts and parts[-1] == "":
        parts = parts[:-1]
    if not parts or any(p in ("", ".", "..") for p in parts):
        return None
    return tuple(parts)


def _static_overlap(a: OrganizationRule, b: OrganizationRule) -> bool:
    """同深度两条规则能否命中同一路径（静态可判定部分）。

    prefix×prefix：一是另一个的字符串前缀（或相等）；exact×exact：
    相等；exact×prefix：exact 的唯一落点以 prefix 开头。regex×regex
    的交集静态不可判定，不在此报——动态共命中由 organize 的 ORG-012
    兜住。catch_all 深度唯一，不参与。
    """
    if a.predicate == "path_prefix" and b.predicate == "path_prefix":
        return (
            a.pattern == b.pattern
            or a.pattern.startswith(b.pattern)
            or b.pattern.startswith(a.pattern)
        )
    if a.predicate == "path_exact" and b.predicate == "path_exact":
        return a.pattern == b.pattern
    exact, prefix = (
        (a, b) if a.predicate == "path_exact" else (b, a)
    )
    if exact.predicate == "path_exact" and prefix.predicate == "path_prefix":
        return exact.pattern.startswith(prefix.pattern)
    return False


def _corpus_hits(rule: OrganizationRule, corpus: set[str]) -> int | None:
    """规则对语料的命中数；正则语法错误无法求值时返回 None
    （ORG-013 已经报过，不再叠加 dead rule 噪声）。"""
    if rule.predicate == "path_regex":
        compiled = _compile_regex(rule.pattern)
        if compiled is None:
            return None
        return sum(1 for p in corpus if compiled.search(p))
    return sum(1 for p in corpus if rule_matches(rule, p))


def validate_rules(
    rules: OrganizationRules,
    corpus_paths: Iterable[str] | None = None,
) -> list[Diagnostic]:
    """规则文件的静态检查（详设 §5.3 / §6.4 的 ORG-010~014）。

    ``corpus_paths`` 是当前语料的规范 rel_path 列表（含 index 等全部
    文档记录）；不给则跳过需要语料的检查（ORG-011 dead rule 与
    ORG-013 的 path_exact 存在性）。诊断的 ``file`` = 规则文件来源，
    ``json_path`` = 规则在文件里的位置。
    """
    file = rules.rules_file
    all_rules = rules.all_rules
    diagnostics: list[Diagnostic] = []
    corpus = set(corpus_paths) if corpus_paths is not None else None

    def add(
        code: str, severity: str, rule: OrganizationRule, message: str,
        fix_hint: str,
    ) -> None:
        diagnostics.append(
            Diagnostic(
                code=code,
                severity=severity,
                file=file,
                json_path=rule.json_path,
                message=message,
                fix_hint=fix_hint,
            )
        )

    # ORG-010：catch_all 必须声明在全局末位（roots + rules 的最后一条）。
    last_order = len(all_rules) - 1
    for rule in all_rules:
        if rule.predicate == "catch_all" and rule.order != last_order:
            add(
                ORG_CATCH_ALL_NOT_LAST_CODE,
                "error",
                rule,
                "catch_all 规则必须声明在末位（否则会按深度/顺序语义"
                "抢在更深规则之前或产生歧义）",
                "把 catch_all 挪到 rules 数组最后一条",
            )

    for rule in all_rules:
        # ORG-013：无效规则——正则语法错误 / 路径形式非法 / exact 不在语料。
        if rule.predicate == "path_regex":
            try:
                re.compile(rule.pattern)
            except re.error as exc:
                add(
                    ORG_INVALID_RULE_CODE,
                    "error",
                    rule,
                    f"path_regex 语法错误：{rule.pattern!r}（{exc}）",
                    "修正正则，或改用 path_prefix / path_exact",
                )
        elif rule.predicate == "path_prefix":
            if _prefix_parts_strict(rule.pattern) is None:
                add(
                    ORG_INVALID_RULE_CODE,
                    "error",
                    rule,
                    f"path_prefix 形式非法：{rule.pattern!r}"
                    "（绝对路径、反斜杠、内层空段、. / .. 段或首尾空白）",
                    "改成相对内容根的规范化 POSIX 目录前缀",
                )
        elif rule.predicate == "path_exact":
            malformed = (
                _prefix_parts_strict(rule.pattern) is None
                or rule.pattern.endswith("/")
            )
            if malformed:
                add(
                    ORG_INVALID_RULE_CODE,
                    "error",
                    rule,
                    f"path_exact 形式非法：{rule.pattern!r}"
                    "（必须是相对内容根的具体文档路径）",
                    "指向语料中的具体文件；目录层用 path_prefix",
                )
            elif corpus is not None and rule.pattern not in corpus:
                add(
                    ORG_INVALID_RULE_CODE,
                    "error",
                    rule,
                    f"path_exact 指向的路径不在语料/目录事实里："
                    f"{rule.pattern!r}",
                    "path_exact 必须指向语料中的具体文档（规范键语义见 discover）",
                )

        # ORG-011：dead rule——对当前语料匹配数为 0。
        if corpus is not None:
            hits = _corpus_hits(rule, corpus)
            if hits == 0:
                add(
                    ORG_DEAD_RULE_CODE,
                    "warning",
                    rule,
                    f"dead rule：{rule.pattern!r} 对当前语料匹配 0 篇",
                    "删除该规则，或确认语料里确有它该覆盖的路径",
                )

    # ORG-012：同深度兄弟规则静态重叠（regex 对不参与，见 _static_overlap）。
    for i, a in enumerate(all_rules):
        for b in all_rules[i + 1:]:
            if a.depth != b.depth or a.depth <= REGEX_DEPTH:
                continue
            if _static_overlap(a, b):
                add(
                    ORG_OVERLAP_CODE,
                    "info",
                    b,
                    f"兄弟规则重叠：{a.json_path}（{a.pattern!r}）与 "
                    f"{b.json_path}（{b.pattern!r}）同深度且可命中同一路径，"
                    f"声明顺序靠前的 {a.json_path} 在重叠区优先",
                    "收紧其中一条的谓词；父子嵌套（不同深度）不属重叠",
                )

    # ORG-014：未知 topic 引用（文件声明了主题表才检查）。
    declared = rules.declared_topics
    if declared is not None:
        for rule in all_rules:
            unknown = [t for t in rule.topics if t not in declared]
            if unknown:
                add(
                    ORG_UNKNOWN_TOPIC_CODE,
                    "warning",
                    rule,
                    f"未知 topic 引用：{unknown!r} 不在已声明主题表里",
                    "把 topic 加进 topics 表，或修正规则里的 topic id",
                )

    return diagnostics
