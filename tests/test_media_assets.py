"""媒介资产与知识体系的接线（``video/media/assets.json``）。

**背景**：多渠道扩展设计（``review/specs/2026-12-11-knowledge-to-multichannel-content-platform-design.md``）
阶段 A/B——视频这类媒介资产要有稳定 id，并通过 ``source_refs`` 关联回
合集 → 系列 → 文档三级知识结构；落地 URL 由系统生成，不在简介里手写。

**这里守的是五件事**：

1. **真实接线是绿的**：每条资产引用的合集 / 系列 / 文档都存在，层级对得上，
   文章有 permalink、源文件在；
2. **有发布元数据的期次都登记了**：漏登记的期次出包时没有来源链接；
3. **落地链接不漂**：``video/publish/<期号>.json`` 的 ``url`` 必须等于按
   登记表生成的那一条；
4. **标题模板看得见**：各平台标题偏离公众号同款模板要出 warning
   （历史期次不回改，新期照模板写），且不进 error；
5. **校验器自己也能失败**：造坏引用、造漏登记、造链接漂移，各注入一次，
   确认检查器会红——「校验器自己也要能失败」。

放在根级 ``tests/``，随 ``site-guard.yml`` 进 CI。
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "video" / "tools" / "check-media-assets.py"
REGISTRY = REPO / "video" / "media" / "assets.json"
PUBLISH_DIR = REPO / "video" / "publish"
PIPELINE_DIR = REPO / "video"

if str(PIPELINE_DIR) not in sys.path:
    sys.path.insert(0, str(PIPELINE_DIR))

from pyv import lineage  # noqa: E402


def _load_tool():
    """按路径加载检查器脚本（它是 CLI，不是包）。"""
    import importlib.util

    spec = importlib.util.spec_from_file_location("check_media_assets", TOOL)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def tool():
    return _load_tool()


@pytest.fixture(scope="module")
def registry():
    return lineage.load_registry(REGISTRY)


@pytest.fixture(scope="module")
def tree():
    return lineage.KnowledgeTree()


def _episodes():
    return sorted(path.stem for path in PUBLISH_DIR.glob("*.json"))


# ---------------------------------------------------------------- 真实接线


def test_registry_is_green(tool, registry, tree):
    """真实登记表与发布元数据之间没有断线。"""
    findings = tool.check(registry, tree)
    errors = [f for f in findings if f.level == "error"]
    assert not errors, "接线有错：" + "；".join(str(f) for f in errors)


def test_registry_is_not_empty(registry):
    assert registry, "媒介资产登记表是空的——视频线一条都没登记"


def test_every_published_episode_is_registered(registry):
    """有发布元数据的期次都在登记表里。"""
    missing = [ep for ep in _episodes() if ep not in registry]
    assert not missing, f"这些期次没登记到 video/media/assets.json：{missing}"


def test_landing_link_matches_the_generated_one(registry, tree):
    """`video/publish/<期号>.json` 的 url 就是按登记表生成的那一条。"""
    drift = []
    for episode, asset in registry.items():
        meta_path = PUBLISH_DIR / f"{episode}.json"
        if not meta_path.is_file():
            continue
        declared = json.loads(meta_path.read_text(encoding="utf-8")).get("url", "")
        generated = lineage.resolve(asset, tree).landing_url()
        if declared.rstrip("/") != generated.rstrip("/"):
            drift.append(f"{episode}: {declared} ≠ {generated}")
    assert not drift, "落地链接漂了：" + "；".join(drift)


def test_every_asset_points_at_a_real_document(registry, tree):
    """每条资产至少关联一篇真实存在的文档——落地页要有落点。"""
    for episode, asset in registry.items():
        refs = asset.refs_of("document")
        assert refs, f"{episode} 没有 document 引用"
        for ref in refs:
            assert tree.document(ref.id) is not None, f"{episode} 指向不存在的文档 {ref.id}"


def test_archived_episodes_are_exempt_from_the_layered_path_rule(tool, registry,
                                                                 tree):
    """首批六期封存进 video/archive/：豁免分层派生比对，也不报 error。

    封存的内容不追改——「落在 video/ 下」这道底线由 lineage.check_asset
    守，这里守的是「归档豁免」本身没有把 error 漏出来。
    """
    for asset in registry.values():
        for output in asset.media_outputs:
            assert output.path.startswith("video/archive/"), \
                f"{asset.asset_id} 的成片不在归档位：{output.path}"
    findings = tool.check(registry, tree)
    assert not [f for f in findings if f.rule_id == "lineage.output-path"], \
        "归档期次不该被分层派生比对拦下"
    assert not [f for f in findings if f.level == "error"]


def test_title_template_drift_warns_but_does_not_block(tool, registry, tree):
    """标题偏离模板 → warning（历史期次不回改），绝不混进 error。"""
    findings = tool.check(registry, tree)
    template = [f for f in findings if f.rule_id == "media.title-template"]
    assert template, "六期历史标题都偏离模板，居然一条都没报"
    assert all(f.level == "warning" for f in template), \
        "标题模板偏差只能是 warning，报成 error 会挡出包"
    errors = [f for f in findings if f.level == "error"]
    assert not errors, "真实接线里不该有 error：" + "；".join(str(f) for f in errors)


def test_suggest_titles_lists_both_platforms(tool, registry, tree):
    """--suggest-titles 的数据面：每期两平台各一条建议标题。"""
    by_episode: dict[str, dict[str, str]] = {}
    for episode, platform, title in tool.suggest_titles(registry, tree):
        by_episode.setdefault(episode, {})[platform] = title
    assert set(by_episode) == set(registry)
    for titles in by_episode.values():
        assert set(titles) == {"channels", "bilibili", "douyin"}
        # bilibili 完整形态带合集名；channels 紧凑形态带不下
        assert "｜" in titles["bilibili"]
        assert "｜" not in titles["channels"]


def test_source_refs_hierarchy_is_consistent(registry, tree):
    """文档必须落在资产引用的系列 / 合集里。"""
    for episode, asset in registry.items():
        collections = {ref.id for ref in asset.refs_of("collection")}
        series = {ref.id for ref in asset.refs_of("series")}
        resolved = lineage.resolve(asset, tree)
        for document in resolved.documents:
            assert document.collection_id in collections, \
                f"{episode} 的文档 {document.id} 不在引用的合集里"
            if series:
                parent = f"{document.collection_id}-{document.series_id}"
                assert parent in series, \
                    f"{episode} 的文档 {document.id} 不在引用的系列里"


def test_registry_has_no_broken_characters():
    """中文文案不能有损坏字符（U+FFFD）。"""
    assert "\ufffd" not in REGISTRY.read_text(encoding="utf-8")


# ---------------------------------------------------------------- 校验器会失败


def test_checker_catches_a_missing_reference(tool, registry, tree, tmp_path):
    """引用指向不存在的文档 → 红。"""
    broken = dict(registry)
    asset = registry["row-lock"]
    broken["row-lock"] = lineage.Asset(
        asset_id=asset.asset_id,
        asset_type=asset.asset_type,
        content_version=asset.content_version,
        review_status=asset.review_status,
        source_refs=asset.source_refs + (
            lineage.SourceRef(type="document", id="不存在-的-文档"),),
        media_outputs=asset.media_outputs,
    )
    findings = tool.check(broken, tree)
    assert any(f.rule_id == "lineage.ref-missing" for f in findings)


def test_checker_catches_an_unregistered_episode(tool, registry, tree):
    """有发布元数据却没登记 → 红。"""
    findings = tool.check(registry, tree)
    # 真实树是绿的；把某期从登记表里拿掉再查一次
    trimmed = {k: v for k, v in registry.items() if k != "row-lock"}
    findings = tool.check(trimmed, tree)
    assert any(f.rule_id == "lineage.unregistered" for f in findings)


def test_checker_catches_link_drift(tool, registry, tree, tmp_path):
    """发布元数据里的 url 与生成的对不上 → 红。"""
    publish_dir = tmp_path / "publish"
    publish_dir.mkdir()
    for path in PUBLISH_DIR.glob("*.json"):
        shutil.copy(path, publish_dir / path.name)
    target = publish_dir / "row-lock.json"
    data = json.loads(target.read_text(encoding="utf-8"))
    data["url"] = "https://growdu.cn/2026/01/01/随便一个地址/"
    target.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    original = tool.PUBLISH_DIR
    try:
        tool.PUBLISH_DIR = publish_dir
        findings = tool.check(registry, tree)
    finally:
        tool.PUBLISH_DIR = original
    assert any(f.rule_id == "lineage.link-drift" for f in findings)


def test_checker_catches_a_hierarchy_mismatch(tool, registry, tree):
    """文档不在引用的合集里 → 红。"""
    broken = dict(registry)
    asset = registry["row-lock"]
    broken["row-lock"] = lineage.Asset(
        asset_id=asset.asset_id,
        asset_type=asset.asset_type,
        content_version=asset.content_version,
        review_status=asset.review_status,
        # 文档还是 row-lock 那篇，但合集指向了别的赛道 → 层级对不上
        source_refs=(
            lineage.SourceRef(type="collection", id="gpu-systems"),
            lineage.SourceRef(type="series", id="postgresql-L05"),
            lineage.SourceRef(
                type="document",
                id="L05-access-transam-postgresql-row-lock-deep-dive"),
        ),
        media_outputs=asset.media_outputs,
    )
    findings = tool.check(broken, tree)
    assert any(f.rule_id == "lineage.hierarchy" for f in findings)


def test_checker_catches_a_missing_source_file(tool, registry, tree):
    """文章源文件被删 → 红（permalink 还在，内容没了）。"""
    broken = dict(registry)
    asset = registry["row-lock"]
    broken["row-lock"] = lineage.Asset(
        asset_id=asset.asset_id,
        asset_type=asset.asset_type,
        content_version=asset.content_version,
        review_status=asset.review_status,
        source_refs=asset.source_refs,
        media_outputs=asset.media_outputs,
    )
    # 换一棵指向不存在源文件的树
    class _FakeTree(lineage.KnowledgeTree):
        def document(self, doc_id):
            found = super().document(doc_id)
            if found is None:
                return None
            return lineage.DocumentRef(
                id=found.id, collection_id=found.collection_id,
                series_id=found.series_id, title=found.title,
                permalink=found.permalink, source="docs/不存在的文件.md",
            )

    findings = tool.check(broken, _FakeTree())
    assert any(f.rule_id == "lineage.source-missing" for f in findings)
