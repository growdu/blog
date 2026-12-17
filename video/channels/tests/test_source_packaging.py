"""出包 × 知识来源的集成测试：清单、简介链接、meta.json 的 source 段。

来源逻辑本体（行形状、模板标题、前后期）在 ``video/pyv/tests/``；
这里守的是 **channels 出包时把它们正确写进包里**。
"""

from __future__ import annotations

import json

import pytest

from pyv import lineage, sources

from channels import package


@pytest.fixture(scope="module")
def tree():
    return lineage.KnowledgeTree()


@pytest.fixture(scope="module")
def with_source_factory(tree):
    """按期号造一个查得到来源的 EpisodeSource。"""
    registry = lineage.load_registry()

    def _make(episode: str | None) -> sources.EpisodeSource:
        if episode is None:
            return sources.EpisodeSource(None, registry, tree)
        return sources.EpisodeSource(
            lineage.resolve(registry[episode], tree), registry, tree)

    return _make


@pytest.fixture
def with_source(monkeypatch, with_source_factory):
    """让出包时查得到来源（row-lock）。"""
    src = with_source_factory("row-lock")
    monkeypatch.setattr(sources, "load", lambda episode: src)
    return src


@pytest.fixture
def without_source(monkeypatch, with_source_factory):
    """没登记的出包环境。"""
    src = with_source_factory(None)
    monkeypatch.setattr(sources, "load", lambda episode: src)
    return src


def test_the_checklist_says_where_the_video_comes_from(meta, video, tmp_path,
                                                       with_source):
    result = package.build_package("ep01", meta, video, tmp_path / "out")
    checklist = result.files["publish.md"].read_text(encoding="utf-8")
    assert "所属合集" in checklist
    assert "所属系列" in checklist
    assert "第 " in checklist and " 章" in checklist
    assert "来源文章" in checklist
    assert "PostgreSQL 源码内核" in checklist


def test_the_description_ends_with_the_generated_landing_link(meta, video,
                                                              tmp_path,
                                                              with_source):
    """落地链接由系统生成并附在简介末尾，作者写的段落原样保留。"""
    result = package.build_package("ep01", meta, video, tmp_path / "out")
    description = result.files["description.txt"].read_text(encoding="utf-8")
    assert description.startswith(meta.channels["description"])
    assert "完整版与引用：" in description
    assert with_source.resolved.landing_url() in description


def test_the_meta_json_carries_the_source(meta, video, tmp_path, with_source):
    result = package.build_package("ep01", meta, video, tmp_path / "out")
    data = json.loads((result.dir / "meta.json").read_text(encoding="utf-8"))
    source = data["source"]
    assert source["registered"] is True
    assert source["collections"][0]["id"] == "postgresql"
    assert source["landing_url"].startswith("https://growdu.cn/")
    assert source["primary_document"]
    assert source["series_position"] >= 1
    assert "#stage-" in source["series_anchor_url"]


def test_an_unregistered_episode_says_so_instead_of_guessing(meta, video,
                                                             tmp_path,
                                                             without_source):
    """没登记就说没登记——不替作者猜一条来源。"""
    result = package.build_package("ep01", meta, video, tmp_path / "out")
    checklist = result.files["publish.md"].read_text(encoding="utf-8")
    assert "（未登记）" in checklist
    description = result.files["description.txt"].read_text(encoding="utf-8")
    assert description == meta.channels["description"]
    data = json.loads((result.dir / "meta.json").read_text(encoding="utf-8"))
    assert data["source"] == {"registered": False}


def test_the_source_is_written_again_on_a_rebuild(meta, video, tmp_path,
                                                  with_source):
    """成片没变也会重写文案与来源——文案变了要立刻看得到。"""
    out = tmp_path / "out"
    package.build_package("ep01", meta, video, out)
    target = out / "ep01" / "description.txt"
    target.write_text("被改坏了", encoding="utf-8")
    package.build_package("ep01", meta, video, out)
    assert with_source.resolved.landing_url() in target.read_text(
        encoding="utf-8")


def test_the_default_video_follows_the_artifacts_tree(monkeypatch):
    """已登记期的默认成片 = 分层树 video/artifacts/<合集>/<系列>/<期>/<variant>.mp4。"""
    from pyv import lineage, sources

    from channels import cli

    registry = lineage.load_registry()
    tree = lineage.KnowledgeTree()
    src = sources.EpisodeSource(
        lineage.resolve(registry["row-lock"], tree), registry, tree)
    monkeypatch.setattr(sources, "load",
                        lambda episode, registry_path=None, tree=None: src)
    path = cli._video_path("row-lock")
    assert path.name == "master-horizontal.mp4"
    assert str(path).endswith("video/artifacts/postgresql/L05/row-lock/master-horizontal.mp4")


def test_registered_package_lands_in_the_artifacts_tree(tmp_path, monkeypatch,
                                                        with_source, meta, video):
    """不传 out_root（CLI 默认）：已登记期的包落分层树 packages/channels，
    状态文件跟着进包目录——一期一目录，一切都在里面。"""
    from channels import package

    monkeypatch.setattr(package, "VIDEO_ROOT", tmp_path)
    result = package.build_package("ep01", meta, video)
    assert str(result.dir).endswith("artifacts/postgresql/L05/ep01/packages/channels")
    assert (result.dir / "publish.md").is_file()
    assert (result.dir / "state.json").is_file()


def test_unregistered_package_stays_flat(tmp_path, monkeypatch, without_source,
                                         meta, video):
    """未登记的期回退扁平 DEFAULT_OUT/<期号>/，状态在根上——不猜来源的老规矩
    同样适用于产物路径。"""
    from channels import package

    flat = tmp_path / "out"
    monkeypatch.setattr(package, "DEFAULT_OUT", flat)
    result = package.build_package("ep01", meta, video)
    assert result.dir == flat / "ep01"
    assert (flat / "state.json").is_file()
