"""organization.py 的单元测试（详设 §11.1 organization 行，适配 PR-4 的
三谓词语情后全覆盖）。

覆盖矩阵：
- 三种谓词（path_prefix / path_exact / path_regex）各一正一反；
- 深层路径优先、显式规则覆盖默认、同深度顺序短路（ORG-012 动态）；
- 无规则文档仍有效（ORG-001 info，不阻断）；
- trail 的 JSON 路径（roots[i] / rules[i] + rules_file）正确性；
- dead rule（ORG-011）、catch_all 非末位（ORG-010）、静态重叠
  （ORG-012）、正则语法错 / 无效路径（ORG-013）、未知 topic（ORG-014）；
- ORG-002 / ORG-003 迁移对照钩子（migration_fallback 声明语义）；
- 真实语料冒烟：docs/ + v0 规则跑全量——724 篇 post 全部 matched、
  144 index 不强制、ORG-001 计数与 unmatched 一致；不做篇数以外的
  业务断言；
- 推导脚本幂等：重跑输出与已提交的 v0 文件逐字节一致。

真实语料数字（868 / 724 / 144）按 PR-4 简报钉住：**docs/ 目录变化后
必须重跑 tools/derive-organization-rules-v0.py 并同步更新这里的数字**——
这正是规则文件与语料保持一致的守卫（PR-9 换 curated 规则后本组冒烟
随 v0 一起退役）。
"""

from __future__ import annotations

import subprocess
import sys
from collections import Counter
from dataclasses import fields
from pathlib import Path

import pytest

from blog_builder.content.discover import scan_content
from blog_builder.content.organization import (
    DEFAULT_RULES_PATH,
    ORG_CATCH_ALL_NOT_LAST_CODE,
    ORG_DEAD_RULE_CODE,
    ORG_INVALID_RULE_CODE,
    ORG_MIGRATION_FALLBACK_CODE,
    ORG_MIGRATION_NO_FALLBACK_CODE,
    ORG_OVERLAP_CODE,
    ORG_UNKNOWN_TOPIC_CODE,
    ORG_UNMATCHED_CODE,
    OrganizationTrail,
    load_rules,
    organize,
    parse_rules,
    resolve_document,
    validate_rules,
)
from blog_builder.diagnostics import exit_code

REPO = Path(__file__).resolve().parents[2]
DOCS = REPO / "docs"
V0_RULES = REPO / "src" / "blog_builder" / "content" / "organization-rules-v0.json"
DERIVE_SCRIPT = REPO / "tools" / "derive-organization-rules-v0.py"

#: 测试里给规则文件假定的来源路径（RuleMatch.rules_file / 诊断 file）。
SOURCE = "content-model/organization-rules-v0.json"


# ---------------------------------------------------------------------------
# 夹具小工具
# ---------------------------------------------------------------------------


def _parse(rules=(), roots=(), topics=None, source=SOURCE):
    data = {"roots": list(roots), "rules": list(rules)}
    if topics is not None:
        data["topics"] = list(topics)
    return parse_rules(data, source_path=source)


def _codes(diagnostics) -> set[str]:
    return {d.code for d in diagnostics}


def _of(diagnostics, code) -> list:
    return [d for d in diagnostics if d.code == code]


@pytest.fixture(scope="session")
def real_corpus():
    """真实语料（docs/ 全量扫描；session 级——日期查 git，全量跑一次）。"""
    records, _ = scan_content(DOCS)
    return records


@pytest.fixture(scope="session")
def v0_rules():
    return load_rules()


# ---------------------------------------------------------------------------
# 三种谓词，各一正一反（§11.1 适配后）
# ---------------------------------------------------------------------------


def test_path_prefix_match_and_miss():
    rules = _parse(rules=[{"path_prefix": "source-tracks/llm-dev/", "topics": ["llm-dev"]}])
    hit = resolve_document("source-tracks/llm-dev/L1-dev-environment/x.md", rules)
    assert hit.status == "matched"
    assert hit.content_topics == ("llm-dev",)
    miss = resolve_document("source-tracks/postgresql/y.md", rules)
    assert miss.status == "unmatched"
    assert miss.content_topics == ()
    assert miss.matched_rules == ()


def test_path_exact_match_and_miss():
    rules = _parse(rules=[{"path_exact": "docs-root-note.md", "topics": ["note"]}])
    hit = resolve_document("docs-root-note.md", rules)
    assert hit.status == "matched"
    assert hit.content_topics == ("note",)
    # 前缀相似但路径不同 → 不命中（exact 是全等，不是前缀）。
    miss = resolve_document("docs-root-note.md.bak", rules)
    assert miss.status == "unmatched"


def test_path_regex_match_and_miss():
    rules = _parse(
        rules=[{"path_regex": r"L1-dev-environment/[^/]+\.md$", "topics": ["regex-hit"]}]
    )
    hit = resolve_document("source-tracks/llm-dev/L1-dev-environment/x.md", rules)
    assert hit.status == "matched"
    assert hit.content_topics == ("regex-hit",)
    miss = resolve_document("source-tracks/llm-dev/L2-model-runtime/x.md", rules)
    assert miss.status == "unmatched"


def test_regex_is_shadowed_by_any_path_shaped_rule():
    """正则没有路径形状（深度 0），路径形状规则（深度 ≥1）都压过它。"""
    rules = _parse(
        rules=[
            {"path_regex": "postgres", "topics": ["from-regex"]},
            {"path_prefix": "source-tracks/postgresql/", "topics": ["from-prefix"]},
        ]
    )
    trail = resolve_document("source-tracks/postgresql/L01-main/x.md", rules)
    assert trail.content_topics == ("from-prefix",)
    depths = {m.json_path: m.winning for m in trail.matched_rules}
    assert depths == {"rules[0]": False, "rules[1]": True}


# ---------------------------------------------------------------------------
# 优先级语义：深层优先 / 显式覆盖默认 / 同深度顺序短路
# ---------------------------------------------------------------------------


def test_deeper_path_wins():
    rules = _parse(
        rules=[
            {"path_prefix": "a/", "topics": ["coarse"], "path_segments": ["a"]},
            {"path_prefix": "a/b/", "topics": ["fine"], "path_segments": ["a", "b"]},
        ]
    )
    trail = resolve_document("a/b/c.md", rules)
    assert trail.status == "matched"
    # 命中一条最深规则即得该主题（层级链在 path_segments）。
    assert trail.content_topics == ("fine",)
    assert trail.path_segments == ("a", "b")
    # 全部命中都记录，按 (depth, order) 升序，winning 标在最深规则上。
    assert [(m.json_path, m.depth, m.winning) for m in trail.matched_rules] == [
        ("rules[0]", 1, False),
        ("rules[1]", 2, True),
    ]


def test_explicit_rule_overrides_directory_default():
    """显式的 path_exact 文件规则压过目录默认前缀（深度更高）。"""
    rules = _parse(
        rules=[
            {"path_prefix": "a/b/", "topics": ["dir-default"]},
            {"path_exact": "a/b/special.md", "topics": ["special"]},
        ]
    )
    trail = resolve_document("a/b/special.md", rules)
    assert trail.content_topics == ("special",)
    assert trail.path_segments == ("a", "b")  # exact 的段剥掉文件段
    other = resolve_document("a/b/ordinary.md", rules)
    assert other.content_topics == ("dir-default",)


def test_same_depth_first_by_declaration_order_wins():
    """同深度重叠：声明顺序第一条定归属（顺序短路语义），并报 ORG-012。"""
    rules = _parse(
        rules=[
            {"path_prefix": "a/b", "topics": ["first"]},
            {"path_prefix": "a/bc/", "topics": ["second"]},
        ]
    )
    # "a/bc/x.md" 同时以字符串前缀命中两条同深度规则。
    trail = resolve_document("a/bc/x.md", rules)
    assert trail.content_topics == ("first",)
    assert [m.json_path for m in trail.matched_rules] == ["rules[0]", "rules[1]"]
    assert [m.winning for m in trail.matched_rules] == [True, False]

    result = organize(["a/bc/x.md"], rules)
    overlaps = _of(result.diagnostics, ORG_OVERLAP_CODE)
    assert len(overlaps) == 1
    assert overlaps[0].severity == "info"
    assert overlaps[0].json_path == "rules[0]"
    assert "rules[1]" in overlaps[0].message


def test_parent_child_nesting_is_not_overlap():
    """父子嵌套（不同深度）是正常目录层级，不报 ORG-012。"""
    rules = _parse(
        rules=[
            {"path_prefix": "a/", "topics": ["a"]},
            {"path_prefix": "a/b/", "topics": ["b"]},
        ]
    )
    assert _of(validate_rules(rules, ["a/b/x.md", "a/y.md"]), ORG_OVERLAP_CODE) == []
    trail = resolve_document("a/b/x.md", rules)
    assert trail.content_topics == ("b",)


def test_explicit_segments_win_over_derived():
    """规则可显式声明 path_segments；缺省时按「层级 root 下的目录链」推导。"""
    explicit = _parse(
        roots=[{"path_prefix": "a/", "hierarchy": "collection-series-document"}],
        rules=[{"path_prefix": "a/b/c/", "topics": ["c"], "path_segments": ["X", "Y"]}],
    )
    trail = resolve_document("a/b/c/x.md", explicit)
    assert trail.path_segments == ("X", "Y")
    derived = _parse(
        roots=[{"path_prefix": "a/", "hierarchy": "collection-series-document"}],
        rules=[{"path_prefix": "a/b/c/", "topics": ["c"]}],
    )
    trail = resolve_document("a/b/c/x.md", derived)
    assert trail.path_segments == ("b", "c")


# ---------------------------------------------------------------------------
# 无规则文档仍有效 + ORG-001
# ---------------------------------------------------------------------------


def test_unmatched_document_stays_valid():
    rules = _parse(rules=[{"path_prefix": "covered/", "topics": ["c"]}])
    trail = resolve_document("elsewhere/x.md", rules)
    assert trail.status == "unmatched"
    assert trail.content_topics == ()
    assert trail.path_segments == ()
    assert trail.matched_rules == ()

    result = organize(["elsewhere/x.md", "covered/y.md"], rules)
    unmatched_diags = _of(result.diagnostics, ORG_UNMATCHED_CODE)
    assert len(unmatched_diags) == 1
    assert unmatched_diags[0].severity == "info"
    assert unmatched_diags[0].file == "elsewhere/x.md"
    # info 不阻断（§6.3：warning 不影响退出码，info 更不会）。
    assert exit_code(list(result.diagnostics)) == 0


def test_organize_file_for_and_stable_order():
    rules = _parse(rules=[])
    result = organize(["b/x.md", "a/x.md", "a/x.md"], rules, file_for=lambda p: f"docs/{p}")
    # rel_path 稳定排序 + 重复路径只解析一次。
    assert [t.rel_path for t in result.trails] == ["a/x.md", "b/x.md"]
    files = [d.file for d in result.diagnostics]
    assert files == ["docs/a/x.md", "docs/b/x.md"]


# ---------------------------------------------------------------------------
# trail 边界（§4.2）与 JSON 路径
# ---------------------------------------------------------------------------


def test_trail_json_paths_and_rules_file():
    rules = _parse(
        roots=[{"path_prefix": "a/", "hierarchy": "collection-series-document"}],
        rules=[
            {"path_prefix": "a/b/", "topics": ["b"]},
            {"path_prefix": "z/", "topics": ["z"]},
            {"path_prefix": "a/b/c/", "topics": ["c"]},
        ],
    )
    trail = resolve_document("a/b/c/x.md", rules)
    assert trail.status == "matched"
    assert [(m.rules_file, m.json_path) for m in trail.matched_rules] == [
        (SOURCE, "roots[0]"),
        (SOURCE, "rules[0]"),
        (SOURCE, "rules[2]"),
    ]
    assert trail.matched_rules[-1].winning is True
    assert all(m.rules_file == SOURCE for m in trail.matched_rules)


def test_trail_has_no_platform_view_fields():
    """§4.2 边界：trail 不含 collection_id / series_id / home_order / URL。"""
    names = {f.name for f in fields(OrganizationTrail)}
    assert names == {
        "rel_path",
        "content_topics",
        "path_segments",
        "matched_rules",
        "status",
    }


def test_unsourced_rules_show_placeholder():
    rules = parse_rules({"rules": [{"path_prefix": "a/", "topics": ["x"]}]})
    trail = resolve_document("a/x.md", rules)
    assert trail.matched_rules[0].rules_file == "<rules>"


# ---------------------------------------------------------------------------
# catch_all：末位约束 + 解析语义
# ---------------------------------------------------------------------------


def test_catch_all_must_be_last():
    bad = _parse(
        rules=[{"catch_all": True, "topics": ["fallback"]}, {"path_prefix": "a/", "topics": ["a"]}]
    )
    offenders = _of(validate_rules(bad), ORG_CATCH_ALL_NOT_LAST_CODE)
    assert [d.json_path for d in offenders] == ["rules[0]"]
    assert all(d.severity == "error" for d in offenders)

    good = _parse(
        rules=[{"path_prefix": "a/", "topics": ["a"]}, {"catch_all": True, "topics": ["fallback"]}]
    )
    assert _of(validate_rules(good), ORG_CATCH_ALL_NOT_LAST_CODE) == []


def test_catch_all_only_wins_when_nothing_else_matches():
    rules = _parse(
        rules=[
            {"path_prefix": "a/", "topics": ["a"]},
            {"catch_all": True, "topics": ["fallback"]},
        ]
    )
    covered = resolve_document("a/x.md", rules)
    assert covered.content_topics == ("a",)
    loose = resolve_document("uncovered/x.md", rules)
    assert loose.status == "matched"
    assert loose.content_topics == ("fallback",)


# ---------------------------------------------------------------------------
# 静态检查：ORG-011 / 013 / 014
# ---------------------------------------------------------------------------


def test_dead_rule_detected():
    rules = _parse(
        rules=[
            {"path_prefix": "covered/", "topics": ["c"]},
            {"path_prefix": "ghost/", "topics": ["g"]},
        ]
    )
    corpus = ["covered/x.md", "covered/y.md"]
    dead = _of(validate_rules(rules, corpus), ORG_DEAD_RULE_CODE)
    assert [d.json_path for d in dead] == ["rules[1]"]
    assert all(d.severity == "warning" for d in dead)
    # 不传语料 → 跳过需要语料的检查。
    assert _of(validate_rules(rules), ORG_DEAD_RULE_CODE) == []


def test_dead_rule_for_regex():
    rules = _parse(rules=[{"path_regex": r"ghost-\d+", "topics": ["g"]}])
    dead = _of(validate_rules(rules, ["real/x.md"]), ORG_DEAD_RULE_CODE)
    assert [d.json_path for d in dead] == ["rules[0]"]


def test_regex_syntax_error_org013():
    rules = _parse(rules=[{"path_regex": "a([unclosed", "topics": ["x"]}])
    invalid = _of(validate_rules(rules), ORG_INVALID_RULE_CODE)
    assert len(invalid) == 1
    assert invalid[0].severity == "error"
    assert "语法错误" in invalid[0].message
    # 解析不炸（validate 才是报警点），坏正则永不命中。
    assert resolve_document("a/x.md", rules).status == "unmatched"


@pytest.mark.parametrize(
    "pattern",
    ["/abs/", "a//b/", "a/../b/", "a\\b/", "a/ ", "./a/"],
)
def test_malformed_prefix_org013(pattern):
    rules = _parse(rules=[{"path_prefix": pattern, "topics": ["x"]}])
    invalid = _of(validate_rules(rules), ORG_INVALID_RULE_CODE)
    assert len(invalid) == 1
    assert invalid[0].severity == "error"


def test_exact_not_in_corpus_org013():
    rules = _parse(rules=[{"path_exact": "a/ghost.md", "topics": ["x"]}])
    invalid = _of(validate_rules(rules, ["a/real.md"]), ORG_INVALID_RULE_CODE)
    assert len(invalid) == 1
    assert invalid[0].severity == "error"
    assert "不在语料" in invalid[0].message
    # 命中语料的 exact 不报。
    assert _of(validate_rules(rules, ["a/ghost.md"]), ORG_INVALID_RULE_CODE) == []


def test_exact_pointing_at_directory_org013():
    rules = _parse(rules=[{"path_exact": "a/dir/", "topics": ["x"]}])
    corpus = ["a/dir/x.md"]
    invalid = _of(validate_rules(rules, corpus), ORG_INVALID_RULE_CODE)
    assert len(invalid) == 1
    assert "具体文档路径" in invalid[0].message


def test_valid_but_unmatched_prefix_is_dead_rule_not_invalid():
    """形式合法但语料不命中 = ORG-011 warning，不是 ORG-013 error。"""
    rules = _parse(rules=[{"path_prefix": "ghost/", "topics": ["g"]}])
    diags = validate_rules(rules, ["real/x.md"])
    assert _codes(diags) == {ORG_DEAD_RULE_CODE}


def test_unknown_topic_org014():
    declared = _parse(
        rules=[{"path_prefix": "a/", "topics": ["known", "ghost-topic"]}],
        topics=["known"],
    )
    unknown = _of(validate_rules(declared), ORG_UNKNOWN_TOPIC_CODE)
    assert len(unknown) == 1
    assert unknown[0].severity == "warning"
    assert unknown[0].json_path == "rules[0]"
    assert "ghost-topic" in unknown[0].message

    # 全部已声明 → 干净；未声明主题表 → 跳过检查。
    clean = _parse(rules=[{"path_prefix": "a/", "topics": ["known"]}], topics=["known"])
    assert validate_rules(clean) == []
    no_table = _parse(rules=[{"path_prefix": "a/", "topics": ["anything"]}])
    assert _of(validate_rules(no_table), ORG_UNKNOWN_TOPIC_CODE) == []


# ---------------------------------------------------------------------------
# 解析边界：结构性垃圾直接 ValueError（模块 docstring「结构非法 vs 数据可疑」）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        [],  # 顶层不是对象
        {"rules": [{}]},  # 零谓词
        {"rules": [{"path_prefix": "a/", "path_exact": "a/x.md"}]},  # 双谓词
        {"rules": [{"path_prefix": 1}]},  # 谓词参数不是字符串
        {"rules": [{"path_prefix": ""}]},  # 空模式
        {"rules": [{"catch_all": True, "path_prefix": "a/"}]},  # catch_all 混谓词
        {"rules": [{"catch_all": "yes"}]},  # catch_all 非布尔
        {"rules": [{"path_prefix": "a/", "topics": "x"}]},  # topics 非数组
        {"rules": [{"hierarchy": "a-b"}]},  # hierarchy 出现在 rules 数组
        {"roots": [{"path_prefix": "a/", "migration_fallback": True}]},  # root 上的死配置
        {"rules": "not-a-list"},
        {"topics": ["x", 2]},
        {"derived_from": {"k": 1}},
    ],
)
def test_parse_rejects_structural_garbage(data):
    with pytest.raises(ValueError):
        parse_rules(data, source_path=SOURCE)


def test_parse_is_lenient_about_semantic_quality():
    """语义质量问题（坏正则、死路径）不在解析期拒绝——那是 validate 的诊断。"""
    rules = _parse(
        rules=[
            {"path_regex": "a([unclosed", "topics": ["x"]},
            {"path_prefix": "ghost/", "topics": ["g"]},
        ]
    )
    assert len(rules.rules) == 2


# ---------------------------------------------------------------------------
# ORG-002 / ORG-003：迁移对照钩子（migration_fallback 声明语义）
# ---------------------------------------------------------------------------


def _migration_rules(with_fallback: bool):
    collection = {"path_prefix": "a/b/", "topics": ["coll"]}
    if with_fallback:
        collection["migration_fallback"] = True
        collection["note"] = "合集层兜底对照"
    return _parse(
        roots=[{"path_prefix": "a/", "hierarchy": "collection-series-document"}],
        rules=[
            collection,
            {"path_prefix": "a/b/c/", "topics": ["series"]},
        ],
    )


def test_org002_fires_for_declared_collection_fallback():
    result = organize(["a/b/x.md"], _migration_rules(with_fallback=True))
    hits = _of(result.diagnostics, ORG_MIGRATION_FALLBACK_CODE)
    assert len(hits) == 1
    assert hits[0].severity == "warning"
    assert hits[0].json_path == "rules[0]"
    # 声明只驱动对照诊断，不改归属：主题仍来自最深命中规则。
    trail = result.trail_for("a/b/x.md")
    assert trail is not None
    assert trail.content_topics == ("coll",)


def test_org003_fires_without_declaration():
    result = organize(["a/b/x.md"], _migration_rules(with_fallback=False))
    hits = _of(result.diagnostics, ORG_MIGRATION_NO_FALLBACK_CODE)
    assert len(hits) == 1
    assert hits[0].severity == "error"
    # ORG-003 是 error：validate 语义下会阻断 build（§6.3）。
    assert exit_code(list(result.diagnostics)) == 1
    # 同一份规则声明了 migration_fallback 后降为 ORG-002。
    declared = organize(["a/b/x.md"], _migration_rules(with_fallback=True))
    assert _codes(declared.diagnostics) == {ORG_MIGRATION_FALLBACK_CODE}


@pytest.mark.parametrize(
    "rel_path",
    ["a/b/c/y.md", "a/x.md", "outside/x.md"],
)
def test_migration_hooks_do_not_fire_for_deeper_or_root_wins(rel_path):
    """更深规则获胜 / root 自身获胜 / 领地外文档都不触发迁移钩子。"""
    for with_fallback in (False, True):
        result = organize([rel_path], _migration_rules(with_fallback))
        assert _of(result.diagnostics, ORG_MIGRATION_FALLBACK_CODE) == []
        assert _of(result.diagnostics, ORG_MIGRATION_NO_FALLBACK_CODE) == []


def test_migration_hooks_need_hierarchy_root():
    """root 未声明层级语义 → 合集层无从谈起，不触发迁移钩子。"""
    rules = _parse(
        roots=[{"path_prefix": "a/"}],
        rules=[{"path_prefix": "a/b/", "topics": ["coll"]}],
    )
    result = organize(["a/b/x.md"], rules)
    assert result.diagnostics == ()


def test_migration_hooks_are_kind_blind():
    """organize 只看路径不看 kind：任何止步合集层的文档都会被标记
    （真实语料上该人群是各合集的 _index.md，见模块 docstring）。"""
    result = organize(["a/b/anything.md"], _migration_rules(with_fallback=True))
    assert len(_of(result.diagnostics, ORG_MIGRATION_FALLBACK_CODE)) == 1


# ---------------------------------------------------------------------------
# v0 规则文件
# ---------------------------------------------------------------------------


def test_load_rules_v0_file():
    rules = load_rules()
    assert len(rules.roots) == 1
    root = rules.roots[0]
    assert root.predicate == "path_prefix"
    assert root.pattern == "source-tracks/"
    assert root.hierarchy == "collection-series-document"
    assert root.topics == ()  # root 声明领地，不产 topic
    assert len(rules.rules) == 440
    assert rules.topics is not None and len(rules.topics) == 361
    assert rules.source_path is not None
    assert rules.source_path.endswith("organization-rules-v0.json")
    assert "docs_tree_digest" in rules.derived_from


def test_v0_rules_are_clean_against_real_corpus(real_corpus, v0_rules):
    corpus = [r.rel_path for r in real_corpus]
    diagnostics = validate_rules(v0_rules, corpus)
    problems = [d for d in diagnostics if d.severity in ("error", "warning")]
    assert problems == []
    assert _of(diagnostics, ORG_OVERLAP_CODE) == []


def test_default_rules_path_points_at_committed_file():
    assert DEFAULT_RULES_PATH == V0_RULES
    assert V0_RULES.is_file()


# ---------------------------------------------------------------------------
# 真实语料冒烟（PR-4 简报：全量 868 记录；篇数随语料漂移需与推导同步更新）
# ---------------------------------------------------------------------------


def test_real_corpus_counts(real_corpus):
    kinds = Counter(r.kind for r in real_corpus)
    assert len(real_corpus) == 868
    assert kinds == Counter({"post": 724, "index": 144})


def test_real_corpus_all_posts_matched(real_corpus, v0_rules):
    result = organize((r.rel_path for r in real_corpus), v0_rules)
    trails = {t.rel_path: t for t in result.trails}
    assert len(trails) == len(real_corpus)

    posts = [r for r in real_corpus if r.kind == "post"]
    assert len(posts) == 724
    unmatched_posts = [r.rel_path for r in posts if trails[r.rel_path].status != "matched"]
    assert unmatched_posts == []

    # 144 篇 index 不强制：这里对 index 的 match 状态不做任何断言。

    unmatched = [t.rel_path for t in result.trails if t.status == "unmatched"]
    org001 = _of(result.diagnostics, ORG_UNMATCHED_CODE)
    # ORG-001 计数与 unmatched 一致（每篇未命中恰一条 info）。
    assert len(org001) == len(unmatched)
    assert {d.file for d in org001} == set(unmatched)

    codes = Counter(d.code for d in result.diagnostics)
    assert codes.get(ORG_MIGRATION_NO_FALLBACK_CODE, 0) == 0
    assert codes.get(ORG_OVERLAP_CODE, 0) == 0
    # 迁移对照钩子在真实语料上活着（各合集直属 _index.md 的人群）。
    assert codes.get(ORG_MIGRATION_FALLBACK_CODE, 0) > 0


# ---------------------------------------------------------------------------
# 推导脚本幂等（同输入 → 逐字节同输出，与已提交文件一致）
# ---------------------------------------------------------------------------


def _run_derive(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(DERIVE_SCRIPT), *args],
        check=False, capture_output=True, text=True,
    )


def test_derive_script_regenerates_committed_file_byte_for_byte(tmp_path):
    out = tmp_path / "organization-rules-v0.json"
    proc = _run_derive("--output", str(out))
    assert proc.returncode == 0, proc.stderr
    assert out.read_bytes() == V0_RULES.read_bytes()


def test_derive_script_check_mode_passes():
    proc = _run_derive("--check")
    assert proc.returncode == 0, proc.stderr


def test_derive_script_check_mode_detects_drift(tmp_path):
    """输出被人手改后 --check 必须报非零退出码（守卫生效）。"""
    out = tmp_path / "drifted.json"
    assert _run_derive("--output", str(out)).returncode == 0
    out.write_text(out.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    proc = _run_derive("--check", "--output", str(out))
    assert proc.returncode == 1
