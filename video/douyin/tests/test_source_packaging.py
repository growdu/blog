"""出包 × 知识来源的集成测试：清单、meta.json 的 source 段、包落点。

抖音简介**不附**落地链接（平台禁站外引流），来源只进清单与 meta.json
这两个本地产物——这里守的就是这条分界。来源逻辑本体在
``video/pyv/tests/``；channels/bilibili 侧同款集成断言在各自 tests 里。
"""

from __future__ import annotations

import json

import pytest

from pyv import lineage, sources

from douyin import package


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
    monkeypatch.setattr(sources, "load", lambda ep, registry_path=None, tree=None: src)
    return src


@pytest.fixture
def without_source(monkeypatch, with_source_factory):
    """没登记的出包环境。"""
    src = with_source_factory(None)
    monkeypatch.setattr(sources, "load", lambda ep, registry_path=None, tree=None: src)
    return src


def test_the_checklist_says_where_the_video_comes_from(meta, video, tmp_path,
                                                       with_source):
    result = package.build_package("ep01", meta, video, tmp_path / "out")
    checklist = result.files["publish.md"].read_text(encoding="utf-8")
    assert "所属合集" in checklist
    assert "所属系列" in checklist
    assert "来源文章" in checklist


def test_the_description_stays_link_free_even_when_registered(meta, video,
                                                              tmp_path,
                                                              with_source):
    """抖音禁站外引流：简介原文原样，**不**像另两个平台那样附落地链接。"""
    result = package.build_package("ep01", meta, video, tmp_path / "out")
    description = result.files["description.txt"].read_text(encoding="utf-8")
    assert description == meta.douyin["description"]
    assert "growdu.cn" not in description


def test_the_meta_json_carries_the_source(meta, video, tmp_path, with_source):
    result = package.build_package("ep01", meta, video, tmp_path / "out")
    data = json.loads((result.dir / "meta.json").read_text(encoding="utf-8"))
    source = data["source"]
    assert source["registered"] is True
    assert source["collections"][0]["id"] == "postgresql"
    assert source["landing_url"].startswith("https://growdu.cn/")
    assert source["primary_document"]


def test_an_unregistered_episode_says_so_instead_of_guessing(meta, video,
                                                             tmp_path,
                                                             without_source):
    result = package.build_package("ep01", meta, video, tmp_path / "out")
    checklist = result.files["publish.md"].read_text(encoding="utf-8")
    assert "（未登记）" in checklist
    data = json.loads((result.dir / "meta.json").read_text(encoding="utf-8"))
    assert data["source"] == {"registered": False}


def test_registered_package_lands_in_the_artifacts_tree(tmp_path, monkeypatch,
                                                        with_source, meta, video):
    """不传 out_root（CLI 默认）：已登记期的包落分层树 packages/douyin。"""
    from douyin import package

    monkeypatch.setattr(package, "VIDEO_ROOT", tmp_path)
    result = package.build_package("ep01", meta, video)
    assert str(result.dir).endswith("artifacts/postgresql/L05/ep01/packages/douyin")
    assert (result.dir / "publish.md").is_file()
    assert (result.dir / "state.json").is_file()


def test_unregistered_package_stays_flat(tmp_path, monkeypatch, without_source,
                                         meta, video):
    """未登记的期回退扁平 DEFAULT_OUT/<期号>/，状态在根上。"""
    from douyin import package

    flat = tmp_path / "out"
    monkeypatch.setattr(package, "DEFAULT_OUT", flat)
    result = package.build_package("ep01", meta, video)
    assert result.dir == flat / "ep01"
    assert (flat / "state.json").is_file()
