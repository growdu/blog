"""pyv.lineage 产物路径派生：artifacts / work 两棵树的分层规则。

真实登记表 + 真实知识树——派生与数据一起漂才是真绿。
"""

from __future__ import annotations

from pyv import lineage, sources


def _resolved(episode: str) -> lineage.ResolvedAsset:
    registry = lineage.load_registry()
    return lineage.resolve(registry[episode], lineage.KnowledgeTree())


def test_artifact_dir_follows_collection_series_episode():
    """分层树 = 合集 / 系列（母稿所在）/ 期（asset_id）。"""
    assert lineage.artifact_dir(_resolved("row-lock")) == \
        "video/artifacts/postgresql/L05/row-lock"


def test_artifact_file_names_the_variant():
    """文件名就是登记表里的 variant 名——登记什么名，盘上就叫什么名。"""
    resolved = _resolved("row-lock")
    assert lineage.artifact_file(resolved, "vertical-no-brand") == \
        "video/artifacts/postgresql/L05/row-lock/vertical-no-brand.mp4"
    assert lineage.artifact_file(resolved, "master-horizontal") == \
        "video/artifacts/postgresql/L05/row-lock/master-horizontal.mp4"


def test_work_dir_mirrors_the_artifacts_tree():
    assert lineage.work_dir(_resolved("wal-interleave")) == \
        "video/work/postgresql/L14/wal-interleave"


def test_an_unregistered_asset_yields_empty_paths():
    assert lineage.artifact_dir(None) == ""
    assert lineage.work_dir(None) == ""
    assert lineage.artifact_file(None, "master-horizontal") == ""


def test_an_asset_without_a_document_yields_empty_paths():
    """连母稿都没有的引用解不出合集/系列——宁可空，不猜。"""
    asset = lineage.Asset(
        asset_id="orphan",
        asset_type="video",
        source_refs=(),
    )
    resolved = lineage.resolve(asset, lineage.KnowledgeTree())
    assert lineage.artifact_dir(resolved) == ""
    assert lineage.artifact_file(resolved, "master-horizontal") == ""
