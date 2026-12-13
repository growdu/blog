"""relations.py 的单元测试（详设 §5.4 / §11.1 的关系加载与校验项）。

覆盖矩阵：
- 空图：None / 空文件 / 空 relations 列表 → 空图（v0 现状，仓库不造样例数据）；
- 悬空端点 → REL-001 error（file + json_path 定位正确）；
- 类型合法性：未知类型在 Relation 构造边界拒绝（ValueError）；
- 重复边：同 source+type+target 在 RelationGraph 构造边界拒绝；
- 方向约束：不可逆类型（prerequisite_of / extends / explains）两向互存
  拒绝，contrasts_with 双向允许；
- 自环拒绝；
- 类型词表钉死（§5.4 四种；上一篇/下一篇 / 阅读顺序不是关系类型——
  那是博客平台视图字段，§5.4 明文）。

校验分层（模块 docstring）：结构非法在构造/加载边界 ValueError；
validate_relations 只做需要语料的端点存在性检查（REL-001）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from blog_builder.content.relations import (
    EMPTY_RELATION_GRAPH,
    RELATION_TYPES,
    REL_DANGLING_ENDPOINT_CODE,
    Relation,
    RelationGraph,
    load_relations,
    validate_relations,
)
from blog_builder.diagnostics import exit_code

SOURCE = "content-model/relations-v0.json"


def _write(tmp_path: Path, payload: str | dict | None) -> Path:
    path = tmp_path / "relations.json"
    if payload is None:
        path.write_text("", encoding="utf-8")
    elif isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return path


def _edge(source="a/x.md", rel_type="prerequisite_of", target="a/y.md", **extra):
    return {"source": source, "type": rel_type, "target": target, **extra}


# ---------------------------------------------------------------------------
# 空图（v0 没有任何关系数据）
# ---------------------------------------------------------------------------


def test_load_none_returns_empty_graph():
    graph = load_relations(None)
    assert graph.edges == ()
    assert graph is EMPTY_RELATION_GRAPH


def test_load_empty_file_returns_empty_graph(tmp_path):
    path = _write(tmp_path, None)
    graph = load_relations(path)
    assert graph.edges == ()
    assert graph.source_path is not None
    assert graph.source_path.endswith("relations.json")


def test_load_empty_relations_list_returns_empty_graph(tmp_path):
    path = _write(tmp_path, {"relations": []})
    assert load_relations(path).edges == ()


def test_load_missing_file_raises(tmp_path):
    # 路径给了但文件不存在 → 炸（防路径拼错静默变空图）。
    with pytest.raises(FileNotFoundError):
        load_relations(tmp_path / "nope.json")


def test_load_malformed_json_raises(tmp_path):
    with pytest.raises(json.JSONDecodeError):
        load_relations(_write(tmp_path, "{not json"))


def test_load_rejects_wrong_shapes(tmp_path):
    with pytest.raises(ValueError):
        load_relations(_write(tmp_path, [1, 2]))  # 顶层不是对象
    with pytest.raises(ValueError):
        load_relations(_write(tmp_path, {"relations": "nope"}))
    with pytest.raises(ValueError):
        load_relations(_write(tmp_path, {"relations": [{}]}))  # 缺必填键
    with pytest.raises(ValueError):
        load_relations(_write(tmp_path, {"relations": [_edge(note=3)]}))


# ---------------------------------------------------------------------------
# 端点存在性 → REL-001
# ---------------------------------------------------------------------------


def test_dangling_endpoint_rel001(tmp_path):
    path = _write(tmp_path, {"relations": [_edge()]})
    graph = load_relations(path)
    diagnostics = validate_relations(graph, known_paths=["a/y.md"])
    assert len(diagnostics) == 1
    diag = diagnostics[0]
    assert diag.code == REL_DANGLING_ENDPOINT_CODE
    assert diag.severity == "error"
    assert diag.file == graph.source_path
    assert diag.json_path == "relations[0].source"
    assert "a/x.md" in diag.message
    # 端点悬空是 error：validate 语义下阻断（§6.3）。
    assert exit_code(diagnostics) == 1


def test_dangling_target_reported_separately(tmp_path):
    path = _write(tmp_path, {"relations": [_edge(source="a/x.md", target="ghost/y.md")]})
    diagnostics = validate_relations(load_relations(path), known_paths=["a/x.md"])
    assert [d.json_path for d in diagnostics] == ["relations[0].target"]


def test_both_endpoints_known_is_clean(tmp_path):
    path = _write(
        tmp_path,
        {"relations": [
            _edge(note="先读 x 再读 y", source_ref="manual"),
            _edge(source="a/y.md", rel_type="contrasts_with", target="a/z.md"),
        ]},
    )
    graph = load_relations(path)
    assert len(graph.edges) == 2
    first = graph.edges[0]
    assert (first.source, first.relation_type, first.target) == (
        "a/x.md", "prerequisite_of", "a/y.md",
    )
    assert first.note == "先读 x 再读 y"
    assert first.source_ref == "manual"
    assert validate_relations(graph, known_paths=["a/x.md", "a/y.md", "a/z.md"]) == []


def test_validate_without_source_path_uses_placeholder():
    edge = Relation(source="a/x.md", relation_type="explains", target="ghost.md")
    graph = RelationGraph(edges=(edge,))
    diagnostics = validate_relations(graph, known_paths=["a/x.md"])
    assert diagnostics[0].file == "<relations>"


# ---------------------------------------------------------------------------
# 结构非法在构造 / 加载边界拒绝（类型 / 重复边 / 方向 / 自环）
# ---------------------------------------------------------------------------


def test_unknown_type_rejected():
    with pytest.raises(ValueError, match="未知关系类型"):
        Relation(source="a/x.md", relation_type="reads_next", target="a/y.md")


def test_unknown_type_rejected_at_load(tmp_path):
    path = _write(tmp_path, {"relations": [_edge(rel_type="next_in_series")]})
    with pytest.raises(ValueError, match="未知关系类型"):
        load_relations(path)


def test_empty_endpoint_rejected():
    with pytest.raises(ValueError, match="非空字符串"):
        Relation(source="", relation_type="explains", target="a/y.md")


def test_self_loop_rejected():
    with pytest.raises(ValueError, match="自环"):
        Relation(source="a/x.md", relation_type="explains", target="a/x.md")


def test_duplicate_edge_rejected():
    edges = (
        Relation(source="a/x.md", relation_type="explains", target="a/y.md"),
        Relation(
            source="a/x.md", relation_type="explains", target="a/y.md",
            note="重复声明", source_ref="manual",
        ),
    )
    with pytest.raises(ValueError, match="重复边"):
        RelationGraph(edges=edges)


def test_duplicate_edge_rejected_at_load(tmp_path):
    path = _write(tmp_path, {"relations": [_edge(), _edge()]})
    with pytest.raises(ValueError, match="重复边"):
        load_relations(path)


@pytest.mark.parametrize(
    "rel_type", ["prerequisite_of", "extends", "explains"]
)
def test_reversal_conflict_rejected(rel_type):
    edges = (
        Relation(source="a/x.md", relation_type=rel_type, target="a/y.md"),
        Relation(source="a/y.md", relation_type=rel_type, target="a/x.md"),
    )
    with pytest.raises(ValueError, match="方向冲突"):
        RelationGraph(edges=edges)


def test_reversal_conflict_rejected_at_load(tmp_path):
    path = _write(
        tmp_path,
        {"relations": [
            _edge(rel_type="extends"),
            _edge(source="a/y.md", rel_type="extends", target="a/x.md"),
        ]},
    )
    with pytest.raises(ValueError, match="方向冲突"):
        load_relations(path)


def test_mutual_contrasts_with_is_allowed():
    """contrasts_with 语义近似对称：双向并存合法（类型表声明）。"""
    edges = (
        Relation(source="a/x.md", relation_type="contrasts_with", target="a/y.md"),
        Relation(source="a/y.md", relation_type="contrasts_with", target="a/x.md"),
    )
    graph = RelationGraph(edges=edges)
    assert len(graph.edges) == 2


def test_edges_of_different_types_between_same_pair_allowed():
    edges = (
        Relation(source="a/x.md", relation_type="prerequisite_of", target="a/y.md"),
        Relation(source="a/x.md", relation_type="explains", target="a/y.md"),
    )
    assert len(RelationGraph(edges=edges).edges) == 2


# ---------------------------------------------------------------------------
# 词表与边界
# ---------------------------------------------------------------------------


def test_type_vocabulary_is_pinned():
    """§5.4 的四种类型；阅读顺序 / 上一篇下一篇不在词表里（平台视图字段）。"""
    assert set(RELATION_TYPES) == {
        "prerequisite_of",
        "explains",
        "extends",
        "contrasts_with",
    }
    for forbidden in ("reads_next", "next_in_series", "prev_next", "reading_order"):
        assert forbidden not in RELATION_TYPES
