"""config.py 的单元测试：schema 正反例、CFG-002/003/004、白名单、CLI 冒烟。

**为什么要有这组测试**
--------------------
``config.py`` 是平台配置的唯一读取边界（详设 §5.1），它的四条硬契约
在 PR-2 就要钉死：

1. **单文件失败不跳过其余文件**：validate 要一次报出所有可发现的
   错误（详设 §5.1 硬要求），一坏一好的多文件场景必须两边都有产出；
2. **CFG-002/003/004 的触发面**：未知字段（jsonschema 不报，走查兜底）、
   ``track_match → collection_match`` 改名（只发生在加载边界）、长 note
   ——各自只能在自己该触发的地方触发；
3. **白名单机制**：命中降为 info 而非删除（总数保留可见），max_count
   是配额上限，error 永不降级；
4. **CLI 退出码语义**（§6.3）：error→1、--strict 下 warning→1、用法
   错误→2，``GITHUB_ACTIONS=true`` 追加 CI 注解行。

schema 正反例一律在 tmp_path 合成配置目录上触发（真实 data/ 只读不改，
它的现状校验由 test_schemas_v0.py 与 test_config_parity.py 负责）。

放 ``tests/engine/``：引擎单测目录（详设 §3.1/§11.1）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from blog_builder import cli
from blog_builder.config import (
    LONG_NOTE_LIMIT,
    PlatformConfig,
    apply_allowlist,
    load_allowlist,
    load_platform_config,
    unknown_fields,
)
from blog_builder.diagnostics import Diagnostic

REPO = Path(__file__).resolve().parents[2]
ALLOWLIST_V0 = "tests/engine/fixtures/allowlist-v0.json"


# ---------------------------------------------------------------------------
# 合成配置目录：映射表里每个登记位置都放一份满足 schema 的最小文件
# ---------------------------------------------------------------------------

_TRACK = {
    "id": "demo",
    "title": "演示合集",
    "icon": "fas fa-demo",
    "track_match": [{"path_prefix": "source-tracks/demo/"}],
    "fallback_stage": "D1",
    "stages": [{
        "id": "D1",
        "dir": "source-tracks/demo/D1",
        "title": "演示系列",
        "match": [{"path_prefix": "source-tracks/demo/D1/"}],
        "children": [{
            "id": "D1.1",
            "title": "演示子阶段",
            "match": [{"path_exact": "source-tracks/demo/D1/a"}],
            "spine": [{"path_exact": "source-tracks/demo/D1/a"}],
        }],
        "spine": [{"path_exact": "source-tracks/demo/D1/a", "next":
                   "source-tracks/demo/D1/b"}],
    }],
}

_PLATFORM = {
    "schema_version": "1.0",
    "platform": {"title": "测试站", "default_language": "zh-CN",
                 "default_timezone": "Asia/Shanghai"},
    "routes": {"collection_index": "/learning/", "collection": "/learning/{collection_id}/",
               "series": "/learning/{collection_id}/{series_id}/",
               "document_permalink_source": "front_matter", "compat_note": "测试"},
    "enums": {"content_status": ["draft", "active"], "document_role": ["core"],
              "document_type": ["guide"], "series_phase_kind": ["foundation"]},
    "presentation": {"home_collection_display": "all-current",
                     "home_featured_collection_limit": 1,
                     "show_archived_in_default_listing": False,
                     "show_document_word_count": True,
                     "show_estimated_minutes": True, "show_breadcrumbs": True,
                     "collection_series_order_source": "collection.series_order",
                     "series_document_order_source": "document.order"},
    "validation": {"require_one_primary_series_per_document": True,
                   "require_document_permalink": True, "require_stage_order": True,
                   "allow_cross_collection_references": True,
                   "fail_on_unknown_parent_id": True},
}


def _seed_config_dir(root: Path) -> Path:
    """在 tmp_path 下铺一套「全绿」的最小配置目录（真实 data/ 不许改）。"""
    (root / "knowledge" / "content" / "collections").mkdir(parents=True)
    (root / "knowledge" / "content" / "series").mkdir(parents=True)
    (root / "knowledge" / "content" / "documents").mkdir(parents=True)

    files = {
        "learning-path.json": {
            "version": 3, "updated": "2026-12-12", "home_stage_limit": 8,
            "note": "短说明",
            "tracks": [_TRACK],
            "history": {"id": "history", "title": "历史合集",
                        "tracks": [dict(_TRACK, id="old", title="旧合集")]},
        },
        "journey.json": {
            "version": 1, "title": "成长路线", "subtitle": "副标题",
            "periods": [{"id": "p1", "title": "第一期", "goal": "g", "can_do": "c",
                         "stages": ["demo/D1"],
                         "first_read": [{"path": "source-tracks/demo/D1/a.md",
                                         "why": "起步"}]}],
            "optional": {"id": "optional", "title": "选修", "goal": "g",
                         "can_do": "c", "stages": ["demo/D1"]},
        },
        "date-overrides.json": {"source-tracks/demo/D1/a.md": "2025-01-01 00:00:00"},
        "redirects.json": {"2024/01/01/old/": "source-tracks/demo/D1/a"},
        "habits.json": {
            "_comment": "改文案改这里", "lead": "眉题", "title": "七个习惯",
            "steps": [{"index": 1, "verb": "学习", "hint": "提示",
                       "href": "/learning/demo/", "icon": "fas fa-book",
                       "links": [{"label": "入口", "href": "/learning/demo/"}]}],
        },
        "retired-taxonomy-paths.json": ["categories/演示分类"],
        "knowledge/platform.json": _PLATFORM,
        "knowledge/content/collections.json": {
            "items": [{"id": "demo", "file": "collections/demo.json",
                       "order": 0, "status": "active"}]},
        "knowledge/content/collections/demo.json": {
            "id": "demo", "title": "演示合集", "subtitle": "", "summary": "说明",
            "scope": {"includes": [], "excludes": []},
            "audience": ["所有人"], "prerequisites": [], "outcomes": ["学会"],
            "status": "active", "series_order": ["D1"],
            "recommended_start_series": "D1", "related_collections": [],
            "updated_at": "2026-12-11", "migration_note": "引导数据"},
        "knowledge/content/series/demo-D1.json": {
            "id": "D1", "collection_id": "demo", "title": "演示系列",
            "summary": "说明", "learning_goal": "目标", "order": 0,
            "status": "active"},
        "knowledge/content/documents/demo-D1.json": {
            "collection_id": "demo", "series_id": "D1",
            "items": [{"id": "D1-doc-1", "title": "文章一",
                       "source": "source-tracks/demo/D1/a.md",
                       "permalink": "/2025/01/01/a/", "order": 0,
                       "role": "core", "status": "published", "summary": "摘要"}]},
    }
    for rel, payload in files.items():
        path = root / rel
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    return root


def _load(cfg_dir: Path) -> tuple[PlatformConfig, list[Diagnostic]]:
    return load_platform_config(str(cfg_dir))


def _rewrite(cfg_dir: Path, rel: str, mutate) -> None:
    path = cfg_dir / rel
    data = json.loads(path.read_text(encoding="utf-8"))
    mutate(data)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                    encoding="utf-8")


@pytest.fixture()
def cfg_dir(tmp_path: Path) -> Path:
    return _seed_config_dir(tmp_path / "config")


# ---------------------------------------------------------------------------
# CFG-001：schema 校验失败；单文件失败不跳过其余文件
# ---------------------------------------------------------------------------

def test_cfg001_collects_every_file_and_still_loads_good_ones(cfg_dir):
    """两个文件各有一处 schema 违例：两个都要报，且好文件照常进模型。"""
    _rewrite(cfg_dir, "learning-path.json", lambda d: d.update(version="3"))
    _rewrite(cfg_dir, "journey.json", lambda d: d.pop("title"))
    config, diags = _load(cfg_dir)

    schema_errors = [d for d in diags if d.code == "CFG-001"]
    assert {d.file for d in schema_errors} == {
        f"{cfg_dir}/learning-path.json", f"{cfg_dir}/journey.json"}
    lp_err = next(d for d in schema_errors
                  if d.file.endswith("learning-path.json"))
    assert lp_err.json_path == "version"
    assert lp_err.severity == "error"

    # 好文件照常加载（详设 §5.1：不因一个文件失败而跳过其余文件）。
    assert config.habits is not None and len(config.habits.steps) == 1
    assert config.date_overrides.mapping == {
        "source-tracks/demo/D1/a.md": "2025-01-01 00:00:00"}
    assert config.knowledge.documents[0].items[0].id == "D1-doc-1"
    # 坏文件自身也尽力保留：tracks 结构没坏，改名与模型照常。
    assert config.learning_path.tracks[0].id == "demo"
    assert any(d.code == "CFG-003" for d in diags)


def test_cfg001_invalid_json_isolated(cfg_dir):
    """JSON 语法坏掉 → CFG-001，其余文件照常；该文件模型段为空但存在。"""
    (cfg_dir / "redirects.json").write_text("{not json", encoding="utf-8")
    config, diags = _load(cfg_dir)
    err = next(d for d in diags if d.file.endswith("redirects.json"))
    assert err.code == "CFG-001" and "JSON 解析失败" in err.message
    assert err.json_path is None
    assert config.redirects is not None and config.redirects.mapping == {}
    assert config.journey.title == "成长路线"


def test_missing_registered_file_reports_cfg001(cfg_dir):
    """映射表登记的文件缺失也是 CFG-001 error，不静默跳过。

    该文件的模型段退化为空壳（字段全 None、集合为空）——装配契约保持
    「映射表里每个文件都有模型段」，缺数据的后果由 CFG-001 error（退出
    码 1）拦截，不靠下游 None 检查。
    """
    (cfg_dir / "habits.json").unlink()
    config, diags = _load(cfg_dir)
    err = next(d for d in diags if d.file.endswith("habits.json"))
    assert err.code == "CFG-001" and "文件缺失" in err.message
    assert config.habits.steps == () and config.habits.lead is None
    assert config.habits.raw == {}
    # 其余文件不受牵连。
    assert config.learning_path.version == 3


# ---------------------------------------------------------------------------
# CFG-002：未知字段走查
# ---------------------------------------------------------------------------

def test_cfg002_unknown_top_level_field(cfg_dir):
    _rewrite(cfg_dir, "journey.json", lambda d: d.update(legacy_key=1))
    _config, diags = _load(cfg_dir)
    hits = [d for d in diags if d.code == "CFG-002"]
    assert len(hits) == 1
    assert hits[0].file.endswith("journey.json")
    assert hits[0].json_path == "legacy_key"
    assert hits[0].severity == "warning"


def test_cfg002_unknown_nested_rule_key(cfg_dir):
    def mutate(d):
        d["tracks"][0]["stages"][0]["match"][0]["legacy"] = True
    _rewrite(cfg_dir, "learning-path.json", mutate)
    _config, diags = _load(cfg_dir)
    hit = next(d for d in diags if d.code == "CFG-002")
    assert hit.json_path == "tracks[0].stages[0].match[0].legacy"


def test_cfg002_not_fired_for_declared_extension_keys(cfg_dir):
    """source/tier 是 schema 已登记的现状扩展键（29 条）：保留、不告警。"""
    def mutate(d):
        d["tracks"][0]["stages"][0]["match"][0] = {
            "path_exact": "source-tracks/demo/D1/a",
            "source": "分支源码解读", "tier": "material"}
    _rewrite(cfg_dir, "learning-path.json", mutate)
    config, diags = _load(cfg_dir)
    assert [d for d in diags if d.code == "CFG-002"] == []
    rule = config.learning_path.tracks[0].stages[0].match[0]
    assert (rule.path_exact, rule.source, rule.tier) == (
        "source-tracks/demo/D1/a", "分支源码解读", "material")
    assert rule.raw == {"path_exact": "source-tracks/demo/D1/a",
                        "source": "分支源码解读", "tier": "material"}


def test_unknown_fields_oneof_branches_take_union():
    """oneOf 联合类型：任一分支声明的键都算已知（prerequisites 现状形状）。"""
    schema = json.loads(
        (REPO / "src/blog_builder/schemas/knowledge-collection.schema.json")
        .read_text(encoding="utf-8"))
    # 现状 postgresql：同数组混字符串与 {text, href} 对象。
    instance = {"prerequisites": [
        "理解关系数据库基本概念", {"text": "熟悉 Linux 命令行",
                                  "href": "/learning/linux-kernel/"}]}
    assert unknown_fields(schema, instance) == []
    # 对象分支里的未声明键才报。
    bad = {"prerequisites": [{"text": "t", "href": "/x/", "bogus": 1}]}
    assert unknown_fields(schema, bad) == [("prerequisites[0].bogus", "bogus")]


def test_unknown_fields_free_form_map_is_not_reported():
    """纯映射表（additionalProperties: schema）键不算未知——724 个键不能
    被当成 724 条未知字段。"""
    schema = json.loads(
        (REPO / "src/blog_builder/schemas/date-overrides.schema.json")
        .read_text(encoding="utf-8"))
    assert unknown_fields(schema, {"docs/a.md": "2025-01-01 00:00:00"}) == []


def test_unknown_fields_skips_scalar_schema_nodes():
    """键值类型与 schema 不符（string 位置放了 object）时，CFG-001 已报
    类型错，未知走查不再把对象里的每个键泛报一遍。"""
    schema = {"type": "object",
              "properties": {"lead": {"type": "string"}}}
    assert unknown_fields(schema, {"lead": {"inner": 1}}) == []


# ---------------------------------------------------------------------------
# CFG-003：track_match → collection_match 改名（只发生在加载边界）
# ---------------------------------------------------------------------------

def test_cfg003_track_match_renamed_and_warned(cfg_dir):
    config, diags = _load(cfg_dir)
    hits = [d for d in diags if d.code == "CFG-003"]
    assert len(hits) == 2  # tracks[0] + history.tracks[0]
    hit = next(d for d in hits if d.json_path == "tracks[0].track_match")
    assert "collection_match" in hit.fix_hint
    # 页面逻辑只见新名。
    track = config.learning_path.tracks[0]
    assert [r.path_prefix for r in track.collection_match] == ["source-tracks/demo/"]
    assert [r.raw for r in track.collection_match] == [{"path_prefix": "source-tracks/demo/"}]
    # raw 保留原始键，字段不丢。
    assert "track_match" in track.raw
    assert "collection_match" not in track.raw


def test_cfg003_new_key_only_produces_no_warning(cfg_dir):
    def mutate(d):
        for track in d["tracks"] + d["history"]["tracks"]:
            track["collection_match"] = track.pop("track_match")
    _rewrite(cfg_dir, "learning-path.json", mutate)
    config, diags = _load(cfg_dir)
    assert [d for d in diags if d.code == "CFG-003"] == []
    assert [r.path_prefix for r in
            config.learning_path.tracks[0].collection_match] == ["source-tracks/demo/"]


def test_cfg003_both_keys_present_prefers_new(cfg_dir):
    _rewrite(cfg_dir, "learning-path.json",
             lambda d: d["tracks"][0].update(
                 collection_match=[{"path_prefix": "new/"}]))
    config, diags = _load(cfg_dir)
    hit = next(d for d in diags if d.code == "CFG-003"
               and d.json_path == "tracks[0].track_match")
    assert "并存" in hit.message
    assert [r.path_prefix for r in
            config.learning_path.tracks[0].collection_match] == ["new/"]


# ---------------------------------------------------------------------------
# CFG-004：长 note
# ---------------------------------------------------------------------------

def test_cfg004_long_note_warned(cfg_dir):
    _rewrite(cfg_dir, "learning-path.json",
             lambda d: d.update(note="长" * (LONG_NOTE_LIMIT + 1)))
    _config, diags = _load(cfg_dir)
    hits = [d for d in diags if d.code == "CFG-004"]
    assert len(hits) == 1
    assert hits[0].json_path == "note"
    assert hits[0].fix_hint == "移入设计/迁移文档"
    assert str(LONG_NOTE_LIMIT + 1) in hits[0].message


def test_cfg004_note_suffixed_key_and_exact_threshold(cfg_dir):
    """键名以 _note 结尾同规则；恰好 200 字符不报；与 CFG-002 可同键并发。"""
    def mutate(d):
        d["history_note"] = "长" * LONG_NOTE_LIMIT         # 恰好 200 → 不报
        d["revision_note"] = "长" * (LONG_NOTE_LIMIT + 5)  # _note 结尾 → 报
    _rewrite(cfg_dir, "learning-path.json", mutate)
    _config, diags = _load(cfg_dir)
    hits = [d for d in diags if d.code == "CFG-004"]
    assert [h.json_path for h in hits] == ["revision_note"]
    # revision_note 不在 schema properties 里 → 同键并发 CFG-002（不去重）。
    assert any(d.code == "CFG-002" and d.json_path == "revision_note"
               for d in diags)


def test_cfg004_reports_every_occurrence(cfg_dir):
    """多处长 note 逐处报（root + collection 的 migration_note）。"""
    def mutate(d):
        d["note"] = "a" * (LONG_NOTE_LIMIT + 1)
    _rewrite(cfg_dir, "learning-path.json", mutate)
    _rewrite(cfg_dir, "knowledge/content/collections/demo.json",
             lambda d: d.update(migration_note="b" * (LONG_NOTE_LIMIT + 2)))
    _config, diags = _load(cfg_dir)
    hits = [d for d in diags if d.code == "CFG-004"]
    assert {h.json_path for h in hits} == {"note", "migration_note"}
    assert any(h.file.endswith("collections/demo.json") for h in hits)


# ---------------------------------------------------------------------------
# 白名单机制（详设 §10-1）
# ---------------------------------------------------------------------------

def _diag(code: str, file: str, json_path: str | None = None,
          severity: str | None = None) -> Diagnostic:
    return Diagnostic(
        code=code,
        severity=severity or ("error" if code == "CFG-001" else "warning"),
        file=file, message="测试消息", json_path=json_path)


def load_allowlist_data(entries: list[dict]):
    """直接走 load_allowlist 的真实路径（内存条目写进临时文件再读）。"""
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False,
                                     encoding="utf-8") as fh:
        json.dump(entries, fh, ensure_ascii=False)
        tmp = fh.name
    return load_allowlist(tmp)


def test_apply_allowlist_downgrades_but_keeps_count():
    diags = [_diag("CFG-002", "data/a.json", f"k{i}") for i in range(3)]
    allowlist = load_allowlist_data([
        {"code": "CFG-002", "file": "data/a.json", "max_count": 2}])
    out = apply_allowlist(diags, allowlist)
    assert len(out) == 3  # 不删除，总数保留可见
    assert [d.severity for d in out] == ["info", "info", "warning"]
    assert [d.code for d in out] == ["CFG-002"] * 3
    assert [d.json_path for d in out] == ["k0", "k1", "k2"]


def test_apply_allowlist_without_max_count_downgrades_all():
    diags = [_diag("CFG-002", "data/a.json", f"k{i}") for i in range(3)]
    allowlist = load_allowlist_data([{"code": "CFG-002", "file": "data/a.json"}])
    out = apply_allowlist(diags, allowlist)
    assert all(d.severity == "info" for d in out)


def test_apply_allowlist_file_glob():
    diags = [_diag("CFG-002", "data/knowledge/content/documents/demo-D1.json"),
             _diag("CFG-002", "data/learning-path.json")]
    allowlist = load_allowlist_data([
        {"code": "CFG-002", "file": "data/knowledge/content/documents/*.json"}])
    out = apply_allowlist(diags, allowlist)
    assert [d.severity for d in out] == ["info", "warning"]


def test_apply_allowlist_never_downgrades_errors():
    diags = [_diag("CFG-001", "data/a.json")]
    allowlist = load_allowlist_data([{"code": "CFG-001", "file": "data/a.json"}])
    out = apply_allowlist(diags, allowlist)
    assert out[0].severity == "error"


def test_apply_allowlist_other_code_or_file_untouched():
    diags = [_diag("CFG-004", "data/a.json"), _diag("CFG-002", "data/b.json")]
    allowlist = load_allowlist_data([{"code": "CFG-002", "file": "data/a.json"}])
    out = apply_allowlist(diags, allowlist)
    assert [d.severity for d in out] == ["warning", "warning"]


def test_load_allowlist_entries_wrapper(tmp_path):
    path = tmp_path / "allowlist.json"
    path.write_text(json.dumps(
        {"entries": [{"code": "CFG-002", "file": "data/a.json"}]},
        ensure_ascii=False), encoding="utf-8")
    allowlist = load_allowlist(path)
    assert len(allowlist.entries) == 1
    assert allowlist.entries[0].max_count is None


def test_load_allowlist_rejects_bad_shapes(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text('{"code": "CFG-002"}', encoding="utf-8")  # 不是数组
    with pytest.raises(ValueError):
        load_allowlist(bad)
    bad2 = tmp_path / "bad2.json"
    bad2.write_text('[{"code": 1, "file": "x"}]', encoding="utf-8")
    with pytest.raises(ValueError):
        load_allowlist(bad2)
    bad3 = tmp_path / "bad3.json"
    bad3.write_text('[{"code": "CFG-002", "file": "x", "max_count": -1}]',
                    encoding="utf-8")
    with pytest.raises(ValueError):
        load_allowlist(bad3)


# ---------------------------------------------------------------------------
# CLI 冒烟：--only / --strict / --allowlist / CI 注解 / 退出码
# ---------------------------------------------------------------------------

def _main(capsys, *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_cli_validate_real_data_exits_zero_with_warnings(capsys):
    code, out, _err = _main(capsys, "validate", "--config-dir", "data")
    assert code == 0
    assert "[warning] CFG-003" in out and "track_match" in out
    assert "[warning] CFG-004" in out and "data/journey.json::note" in out
    assert "CFG-001" not in out


def test_cli_validate_strict_counts_warnings(capsys):
    code, _out, _err = _main(capsys, "validate", "--strict", "--config-dir", "data")
    assert code == 1


def test_cli_validate_only_filters_codes(capsys):
    code, out, _err = _main(capsys, "validate", "--only", "CFG-004",
                            "--config-dir", "data")
    assert code == 0
    assert "CFG-004" in out and "CFG-003" not in out


def test_cli_validate_strict_with_allowlist_fixture_passes(capsys):
    code, out, _err = _main(
        capsys, "validate", "--strict",
        "--allowlist", ALLOWLIST_V0, "--config-dir", "data")
    assert code == 0
    # 降为 info 而非删除：诊断行仍在，只是级别变 info。
    assert "[info] CFG-003" in out and "[info] CFG-004" in out
    assert "[warning]" not in out


def test_cli_validate_github_actions_annotations(capsys, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    code, out, _err = _main(capsys, "validate", "--only", "CFG-004",
                            "--config-dir", "data")
    assert code == 0
    assert "::warning file=data/journey.json,line=" in out
    assert "::CFG-004:" in out


def test_cli_validate_allowlist_missing_file_exits_two(capsys):
    code, _out, err = _main(capsys, "validate", "--allowlist", "no/such.json",
                            "--config-dir", "data")
    assert code == 2
    assert "--allowlist" in err


def test_cli_validate_synthetic_schema_error_exits_one(tmp_path, capsys):
    cfg_dir = _seed_config_dir(tmp_path / "config")
    _rewrite(cfg_dir, "learning-path.json", lambda d: d.update(version="3"))
    code, out, _err = _main(capsys, "validate", "--config-dir", str(cfg_dir))
    assert code == 1
    assert "CFG-001" in out


def test_cli_other_subcommands_still_stub(capsys):
    code, _out, err = _main(capsys, "build")
    assert code == 2
    assert "尚未实现" in err


def test_cli_no_command_prints_help_exits_two(capsys):
    code, out, _err = _main(capsys)
    assert code == 2
    assert "usage" in out.lower()
