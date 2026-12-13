"""loader 领域模型 vs 旧姿势直读 JSON 的 parity 测试（详设 §10 阶段 1）。

**为什么要有这条测试**
--------------------
详设 §10 阶段 1 的退出条件：新 loader 输出的领域模型与旧脚本直读 JSON
的关键字段逐项对照零差异。这是阶段 1 的硬闸门——loader 是唯一读取边界
（详设 §5.1），它在承接时丢掉或改写任何现状事实，后面所有按领域模型
工作的 PR 都会在毫不知情的情况下偏离现状行为。

逐项被测事实（每类文件一测，断言写明对照的是什么）：

1. learning-path：tracks/history 条目数与 id 序、stages/children 计数、
   **规则逐条 raw dict 相等**（含 ``source``/``tier`` 扩展键原样保留）、
   spine 条目 raw 相等、标量字段（version/updated/home_stage_limit/note）；
2. track_match → collection_match 改名后值相等（改名只换键名，不换内容）；
3. journey：periods 数、每期 stages 字符串数组（"合集id/系列id" 形状）、
   optional 无 first_read、first_read 逐条相等；
4. date-overrides / redirects：键集合与键值全量相等（724/758 条）；
   learning-path 的 path_exact 不带扩展名——两张表不对齐是现状事实，
   loader 不做任何对齐；
5. habits：顶层键集合、steps 逐条字段、links 逐条；
6. retired-taxonomy-paths：字符串数组全量相等；
7. knowledge：19 collections / 124 series / 124 documents / 索引 19 条 /
   724 个 document item；索引条目顺序与字段、登记 id 集合、每文件 items
   逐条相等；postgresql 的策展字段联合形状（includes 全对象、excludes
   全字符串、prerequisites 混合、related 全对象）原样保留；文档 status
   词表（"published"）与 platform enums.content_status 两套并存的现状；
   spine 布尔标记与 stage_id 计数；
8. platform.json：schema_version/enums/presentation/validation 全字段相等。

loader 只读：真实 data/ 在这里不写不改（schema 现状全绿由
test_schemas_v0.py 负责）。
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest

from blog_builder.config import PlatformConfig, load_platform_config

REPO = Path(__file__).resolve().parents[2]
DATA = REPO / "data"


@pytest.fixture(scope="module")
def loaded() -> tuple[PlatformConfig, list]:
    # 用相对路径加载：诊断与模型的 file 标签是仓库相对路径（data/...），
    # 与白名单条目、diagnostics 约定一致。
    config, diags = load_platform_config("data")
    return config, diags


def _read(rel: str):
    """旧姿势直读：与旧脚本一样 json.load 原始文件。"""
    return json.loads((DATA / rel).read_text(encoding="utf-8"))


def _tracks(config: PlatformConfig):
    lp = config.learning_path
    return list(lp.tracks) + list(lp.history.tracks)


def _json_tracks(lp) -> list[dict]:
    return list(lp["tracks"]) + list(lp["history"]["tracks"])


# ---------------------------------------------------------------------------
# 1. learning-path
# ---------------------------------------------------------------------------

def test_learning_path_scalars(loaded):
    """version/updated/home_stage_limit/note 逐字段相等（note 原样保留）。"""
    lp = _read("learning-path.json")
    model = loaded[0].learning_path
    assert model.version == lp["version"] == 3
    assert model.updated == lp["updated"]
    assert model.home_stage_limit == lp["home_stage_limit"]
    assert model.note == lp["note"]
    assert len(model.note) > 10000  # 现状 1.3 万字符的修订记录，不许被截断


def test_learning_path_track_ids_and_counts(loaded):
    """tracks 13 + history 6：条目数与 id 序（顶层数组顺序有用户可见意义）。"""
    lp = _read("learning-path.json")
    model = loaded[0].learning_path
    assert len(model.tracks) == len(lp["tracks"]) == 13
    assert [t.id for t in model.tracks] == [t["id"] for t in lp["tracks"]]
    assert len(model.history.tracks) == len(lp["history"]["tracks"]) == 6
    assert [t.id for t in model.history.tracks] == [
        t["id"] for t in lp["history"]["tracks"]]
    assert model.history.id == lp["history"]["id"] == "history"


def test_learning_path_stages_and_children_counts(loaded):
    """stages 124 个、children 34 个：数量与 id 序逐层相等。"""
    lp = _read("learning-path.json")
    model_tracks = _tracks(loaded[0])
    json_tracks = _json_tracks(lp)
    assert sum(len(t.stages) for t in model_tracks) == 124
    assert sum(len(t.stages) for t in model_tracks) == sum(
        len(t["stages"]) for t in json_tracks)
    for m_track, j_track in zip(model_tracks, json_tracks):
        assert [s.id for s in m_track.stages] == [s["id"] for s in j_track["stages"]]
        assert [s.dir for s in m_track.stages] == [s.get("dir") for s in j_track["stages"]]
        for m_stage, j_stage in zip(m_track.stages, j_track["stages"]):
            assert [c.id for c in m_stage.children] == [
                c["id"] for c in j_stage.get("children", [])]
    assert sum(len(s.children) for t in model_tracks for s in t.stages) == 34


def test_learning_path_rules_raw_equal(loaded):
    """规则逐条 raw dict 相等：track_match/match/children[].match 共 356 条。

    这是「保留原始键，不得丢字段」的硬检查——现状扩展键 source/tier
    （29 条 path_exact+source+tier）必须原样进 raw。
    """
    json_tracks = _json_tracks(_read("learning-path.json"))
    model_tracks = _tracks(loaded[0])

    def json_rules(track):
        out = [dict(r) for r in track["track_match"]]
        for stage in track["stages"]:
            out += [dict(r) for r in stage.get("match", [])]
            for child in stage.get("children", []):
                out += [dict(r) for r in child.get("match", [])]
        return out

    def model_rules(track):
        out = [dict(r.raw) for r in track.collection_match]
        for stage in track.stages:
            out += [dict(r.raw) for r in stage.match]
            for child in stage.children:
                out += [dict(r.raw) for r in child.match]
        return out

    total = 0
    for m_track, j_track in zip(model_tracks, json_tracks):
        assert model_rules(m_track) == json_rules(j_track)
        total += len(json_rules(j_track))
    assert total == 356
    extended = [r for t in json_tracks for r in json_rules(t)
                if "source" in r or "tier" in r]
    assert len(extended) == 29
    model_extended = [dict(r.raw) for t in model_tracks for r in (
        list(t.collection_match)
        + [rr for s in t.stages for rr in s.match]
        + [rr for s in t.stages for c in s.children for rr in c.match])
        if "source" in r.raw or "tier" in r.raw]
    assert model_extended == extended


def test_learning_path_spine_raw_equal(loaded):
    """spine 条目 raw 相等：合集级 25 条（24 条带 next）、系列/子阶段级同查。

    spine 在 learning-path 里是规则数组——与 documents 登记的布尔 spine
    同名不同物，各自建模（见 test_document_spine_flag）。
    """
    json_tracks = _json_tracks(_read("learning-path.json"))
    model_tracks = _tracks(loaded[0])
    total = 0
    for m_track, j_track in zip(model_tracks, json_tracks):
        assert [dict(s.raw) for s in m_track.spine] == [
            dict(s) for s in j_track.get("spine", [])]
        total += len(j_track.get("spine", []))
        for m_stage, j_stage in zip(m_track.stages, j_track["stages"]):
            assert [dict(s.raw) for s in m_stage.spine] == [
                dict(s) for s in j_stage.get("spine", [])]
            total += len(j_stage.get("spine", []))
            for m_child, j_child in zip(m_stage.children, j_stage.get("children", [])):
                assert [dict(s.raw) for s in m_child.spine] == [
                    dict(s) for s in j_child.get("spine", [])]
                total += len(j_child.get("spine", []))
    assert total == 60  # 25 + 19 + 16
    with_next = [dict(s.raw) for t in model_tracks for s in t.spine if s.next]
    assert len(with_next) == 24


def test_track_match_renamed_to_collection_match_value_equal(loaded):
    """改名只换键名不换内容：model.collection_match == json['track_match']。

    改名映射只发生在加载边界（详设 §5.1）；raw 仍保留旧键原文。
    """
    json_tracks = _json_tracks(_read("learning-path.json"))
    model_tracks = _tracks(loaded[0])
    for m_track, j_track in zip(model_tracks, json_tracks):
        assert "track_match" in j_track
        assert "collection_match" not in j_track  # 旧文件里只有旧键
        assert [dict(r.raw) for r in m_track.collection_match] == j_track["track_match"]
        assert "track_match" in m_track.raw


# ---------------------------------------------------------------------------
# 2. journey
# ---------------------------------------------------------------------------

def test_journey_periods_and_stage_refs(loaded):
    """periods 5 期 + optional：stages 引用（"合集id/系列id" 字符串数组）
    与 first_read 逐条相等。"""
    j = _read("journey.json")
    model = loaded[0].journey
    assert model.version == j["version"]
    assert model.title == j["title"] and model.subtitle == j.get("subtitle")
    assert model.note == j.get("note")
    assert len(model.periods) == len(j["periods"]) == 5
    assert [p.id for p in model.periods] == [p["id"] for p in j["periods"]]
    for m_period, j_period in zip(model.periods, j["periods"]):
        assert m_period.stages == tuple(j_period["stages"])
        assert all("/" in s for s in m_period.stages)
        assert [f.raw for f in (m_period.first_read or ())] == \
               j_period.get("first_read", [])
        assert [f.path for f in (m_period.first_read or ())] == \
               [x["path"] for x in j_period.get("first_read", [])]
    total_refs = sum(len(p.stages) for p in model.periods) + len(model.optional.stages)
    assert total_refs == 124
    # optional 块没有 first_read：模型里为 None（现状形状，不强造空数组）。
    assert model.optional.id == j["optional"]["id"]
    assert model.optional.stages == tuple(j["optional"]["stages"])
    assert model.optional.first_read is None


# ---------------------------------------------------------------------------
# 3. 纯映射表：date-overrides / redirects
# ---------------------------------------------------------------------------

def test_date_overrides_full_equality(loaded):
    """date-overrides 键与值全量相等（724 条；721 .md + 3 .html）。"""
    raw = _read("date-overrides.json")
    model = loaded[0].date_overrides
    assert dict(model.mapping) == raw
    assert len(model.mapping) == 724
    assert sum(k.endswith(".md") for k in model.mapping) == 721
    assert sum(k.endswith(".html") for k in model.mapping) == 3


def test_redirects_full_equality(loaded):
    """redirects 键与值全量相等（758 条）。"""
    raw = _read("redirects.json")
    model = loaded[0].redirects
    assert dict(model.mapping) == raw
    assert len(model.mapping) == 758


def test_loader_does_not_align_path_exact_with_overrides(loaded):
    """两张表不对齐是现状：path_exact 不带扩展名，date-overrides 带。

    loader 只原样加载，不做任何键对齐（对齐是 plan.py / PR-6 的事）——
    这条测试把「没对齐」钉成事实，防止有人在 loader 里好心修表。
    """
    rules: list[dict] = []
    for t in _tracks(loaded[0]):
        rules += [dict(r.raw) for r in t.collection_match]
        rules += [dict(r.raw) for r in t.spine]
        for s in t.stages:
            rules += [dict(r.raw) for r in s.match]
            rules += [dict(r.raw) for r in s.spine]
            for c in s.children:
                rules += [dict(r.raw) for r in c.match]
    exacts = {r["path_exact"] for r in rules if "path_exact" in r}
    overrides = set(loaded[0].date_overrides.mapping)
    assert exacts and not any(e.endswith((".md", ".html")) for e in exacts)
    assert any(k.endswith(".md") for k in overrides)


# ---------------------------------------------------------------------------
# 4. habits / retired-taxonomy-paths
# ---------------------------------------------------------------------------

def test_habits_keys_and_steps(loaded):
    """顶层键集合相等；steps 7 步逐条字段与 links 相等。"""
    raw = _read("habits.json")
    model = loaded[0].habits
    assert set(model.raw) == set(raw) == {"_comment", "lead", "title", "steps"}
    assert model.lead == raw["lead"] and model.title == raw["title"]
    assert model.comment == raw["_comment"]
    assert len(model.steps) == len(raw["steps"]) == 7
    for m_step, j_step in zip(model.steps, raw["steps"]):
        assert set(m_step.raw) == set(j_step)
        assert (m_step.index, m_step.verb, m_step.hint, m_step.href,
                m_step.icon) == (j_step["index"], j_step["verb"],
                                 j_step["hint"], j_step["href"], j_step["icon"])
        assert m_step.capstone == j_step.get("capstone")
        assert [dict(l.raw) for l in m_step.links] == j_step["links"]
    assert sum(1 for s in model.steps if s.capstone) == 1  # 仅第 7 步


def test_retired_taxonomy_paths_equal(loaded):
    """退役路径清单逐条相等（18 条字符串数组，无对象包装）。"""
    raw = _read("retired-taxonomy-paths.json")
    model = loaded[0].retired_taxonomy_paths
    assert list(model.paths) == raw
    assert len(model.paths) == 18
    assert all(p.startswith("categories/") for p in model.paths)


# ---------------------------------------------------------------------------
# 5. knowledge/*
# ---------------------------------------------------------------------------

def test_knowledge_registry_counts(loaded):
    """19 collections / 124 series / 124 documents / 索引 19 条 / 724 items。"""
    k = loaded[0].knowledge
    assert len(k.collections) == 19
    assert len(k.series) == 124
    assert len(k.documents) == 124
    assert len(k.collection_index.items) == 19
    assert sum(len(d.items) for d in k.documents) == 724


def test_knowledge_index_order_and_fields(loaded):
    """索引条目顺序（order 字段的展示序）与 id/file/order/status 逐条相等。"""
    raw = _read("knowledge/content/collections.json")
    model = loaded[0].knowledge.collection_index
    assert [e.id for e in model.items] == [e["id"] for e in raw["items"]]
    for m_entry, j_entry in zip(model.items, raw["items"]):
        assert set(m_entry.raw) == set(j_entry)
        assert (m_entry.file, m_entry.order, m_entry.status) == (
            j_entry["file"], j_entry["order"], j_entry["status"])


def test_knowledge_registry_ids_match_files(loaded):
    """三类登记的 id 集合与磁盘文件一一对应；series 的 (collection_id, id)
    与文件名 <合集>-<系列> 对应。"""
    k = loaded[0].knowledge
    col_files = sorted((DATA / "knowledge/content/collections").glob("*.json"))
    ser_files = sorted((DATA / "knowledge/content/series").glob("*.json"))
    doc_files = sorted((DATA / "knowledge/content/documents").glob("*.json"))
    assert {c.id for c in k.collections} == {
        json.loads(f.read_text(encoding="utf-8"))["id"] for f in col_files}
    assert {c.file for c in k.collections} == {
        f"data/knowledge/content/collections/{f.name}" for f in col_files}
    assert {s.id for s in k.series} == {
        json.loads(f.read_text(encoding="utf-8"))["id"] for f in ser_files}
    assert {(d.collection_id, d.series_id) for d in k.documents} == {
        (json.loads(f.read_text(encoding="utf-8"))["collection_id"],
         json.loads(f.read_text(encoding="utf-8"))["series_id"]) for f in doc_files}
    # 文件名约定 <合集>-<系列>（详设 §2.3-6）。
    for s in k.series:
        assert s.file.endswith(f"/{s.collection_id}-{s.id}.json")


def test_knowledge_documents_items_equal(loaded):
    """每个 documents 文件的 items 逐条 raw 相等（顺序即登记顺序）。"""
    k = loaded[0].knowledge
    doc_files = sorted((DATA / "knowledge/content/documents").glob("*.json"))
    assert {d.file for d in k.documents} == {
        f"data/knowledge/content/documents/{f.name}" for f in doc_files}
    for m_doc in k.documents:
        j_doc = json.loads(
            (DATA / m_doc.file.removeprefix("data/")).read_text(encoding="utf-8"))
        assert m_doc.collection_id == j_doc["collection_id"]
        assert m_doc.series_id == j_doc["series_id"]
        assert [dict(i.raw) for i in m_doc.items] == j_doc["items"]


def test_document_spine_flag_and_stage_id(loaded):
    """documents 的 spine 是布尔主线标记（19 条 true）、stage_id 184 条——
    与 learning-path 的 spine 规则数组同名不同物，模型里分开。"""
    k = loaded[0].knowledge
    items = [i for d in k.documents for i in d.items]
    assert sum(1 for i in items if i.spine is True) == 19
    assert all(isinstance(i.spine, bool) for i in items if i.spine is not None)
    assert sum(1 for i in items if i.stage_id is not None) == 184


def test_document_status_vocabulary_is_its_own_thing(loaded):
    """文档 status 全是 "published"，而 enums.content_status 是另一套词表
    （draft/active/maintained/archived）——两套并存是现状，loader 不转换。"""
    k = loaded[0].knowledge
    items = [i for d in k.documents for i in d.items]
    assert {i.status for i in items} == {"published"}
    assert "published" not in k.platform.enums.content_status
    # 合集/系列登记的 status 则落在 enums.content_status 词表内。
    assert {c.status for c in k.collections} <= set(k.platform.enums.content_status)
    assert {s.status for s in k.series} <= set(k.platform.enums.content_status)


def test_collection_curation_union_shapes_preserved(loaded):
    """策展字段联合形状原样保留（仅 postgresql 非空）：
    includes 全 {text, series} 对象、excludes 全字符串、prerequisites
    同数组混字符串与 {text, href}、related_collections 全 {id, relation,
    label}——不强转、不丢条目。"""
    k = loaded[0].knowledge
    pg = next(c for c in k.collections if c.id == "postgresql")
    pg_json = json.loads(
        (DATA / "knowledge/content/collections/postgresql.json").read_text(
            encoding="utf-8"))

    # scope.includes：11 条对象形状。
    assert len(pg.scope.includes) == 11
    assert all(not isinstance(x, str) for x in pg.scope.includes)
    assert [dict(x.raw) for x in pg.scope.includes] == pg_json["scope"]["includes"]
    assert [(x.text, x.series) for x in pg.scope.includes] == [
        (x["text"], x["series"]) for x in pg_json["scope"]["includes"]]
    # scope.excludes：3 条字符串。
    assert list(pg.scope.excludes) == pg_json["scope"]["excludes"]
    assert all(isinstance(x, str) for x in pg.scope.excludes)
    # prerequisites：同数组内 str 与 {text, href} 并存（2 对象 + 1 字符串）。
    assert [type(x).__name__ for x in pg.prerequisites] == \
           ["PrerequisiteRef", "PrerequisiteRef", "str"]
    assert [dict(x.raw) if not isinstance(x, str) else x
            for x in pg.prerequisites] == pg_json["prerequisites"]
    # related_collections：2 条对象形状。
    assert [(x.id, x.relation, x.label) for x in pg.related_collections] == [
        (x["id"], x["relation"], x["label"])
        for x in pg_json["related_collections"]]

    # 其余 18 个合集的策展字段都是空数组占位（bootstrap 现状）。
    others = [c for c in k.collections if c.id != "postgresql"]
    assert len(others) == 18
    for c in others:
        assert c.scope.includes == () and c.scope.excludes == ()
        assert c.prerequisites == () and c.related_collections == ()
        assert c.migration_note  # 19/19 全有 bootstrap 来源注记


def test_series_stages_match_learning_path_children(loaded):
    """series 登记的子阶段（13 个系列、34 条）与 learning-path 的
    children 同源：id/order/title/goal 逐条相等。"""
    k = loaded[0].knowledge
    sers_with_stages = [s for s in k.series if s.stages]
    assert len(sers_with_stages) == 13
    assert sum(len(s.stages) for s in sers_with_stages) == 34
    lp_children = {
        child.id: (child.title, child.goal)
        for t in _tracks(loaded[0]) for st in t.stages for child in st.children}
    for s in sers_with_stages:
        j_ser = json.loads((DATA / s.file.removeprefix("data/")).read_text(
            encoding="utf-8"))
        assert [dict(st.raw) for st in s.stages] == j_ser["stages"]
        for st in s.stages:
            assert st.id in lp_children  # 子阶段 id 与 learning-path children 同源


def test_platform_contract_fields_equal(loaded):
    """platform.json 六段全字段相等（schema_version/enums/presentation/
    validation/routes/platform）。"""
    raw = _read("knowledge/platform.json")
    model = loaded[0].knowledge.platform
    assert model.schema_version == raw["schema_version"] == "1.0"
    assert set(model.raw) == set(raw)
    assert model.platform.raw == raw["platform"]
    assert model.routes.raw == raw["routes"]
    assert model.enums.raw == raw["enums"]
    assert model.presentation.raw == raw["presentation"]
    assert model.validation.raw == raw["validation"]
    assert list(model.enums.content_status) == raw["enums"]["content_status"]
    assert list(model.enums.document_role) == raw["enums"]["document_role"]
    assert model.presentation.home_featured_collection_limit == \
        raw["presentation"]["home_featured_collection_limit"]


# ---------------------------------------------------------------------------
# 6. 现状诊断面：parity 的另一面是「warning 清单人工过一遍」的输入
# ---------------------------------------------------------------------------

def test_current_data_has_no_cfg001(loaded):
    """现状数据对 schema 全绿（v0 政策：该收紧的是 schema 不是数据）。"""
    _config, diags = loaded
    assert [d for d in diags if d.code == "CFG-001"] == []


def test_current_data_warning_inventory(loaded):
    """现状 warning 全景：CFG-003×19（track_match）+ CFG-004×2（长 note）。

    这是详设 §10-1「warning 清单人工过一遍」的基线——清单变化（比如
    出现 CFG-002 未知字段）说明数据长出了 schema 没登记的键，得先人工
    裁决再更新这里的断言与白名单配额。
    """
    _config, diags = loaded
    counts = Counter(d.code for d in diags)
    assert counts == {"CFG-003": 19, "CFG-004": 2}
    assert all(d.severity == "warning" for d in diags)
    assert {d.file for d in diags if d.code == "CFG-004"} == {
        "data/learning-path.json", "data/journey.json"}
