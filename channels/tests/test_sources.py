"""出包时的知识来源接线：合集 / 系列 / 文章与落地链接。

**这里守的是三件事**：

1. 清单里写得出「这条视频属于哪条知识线」——合集、系列、来源文章；
2. 简介末尾附的是**生成出来的**落地链接，不是作者手写的地址；
3. 没登记就说「未登记」，**不猜来源**——缺登记时出包仍然成功，
   但清单里明说没有来源，登记完整性由仓库级检查器守。

真实登记表与知识树的接线在根级 ``tests/test_media_assets.py`` 里守。
"""

from __future__ import annotations

import json

import pytest

from channels import package, sources
from pyv import lineage


@pytest.fixture(scope="module")
def tree():
    return lineage.KnowledgeTree()


@pytest.fixture(scope="module")
def resolved(tree):
    """真实登记表里 row-lock 那一期的来源。"""
    registry = lineage.load_registry()
    return lineage.resolve(registry["row-lock"], tree)


@pytest.fixture
def with_source(monkeypatch, resolved):
    """让出包时查得到来源。"""
    monkeypatch.setattr(sources, "source_of", lambda episode: resolved)
    return resolved


def test_the_checklist_says_where_the_video_comes_from(meta, video, tmp_path,
                                                       with_source):
    result = package.build_package("ep01", meta, video, tmp_path / "out")
    checklist = result.files["publish.md"].read_text(encoding="utf-8")
    assert "所属合集" in checklist
    assert "所属系列" in checklist
    assert "来源文章" in checklist
    assert "PostgreSQL 源码内核" in checklist


def test_the_description_ends_with_the_generated_landing_link(meta, video,
                                                              tmp_path, with_source):
    """落地链接由系统生成并附在简介末尾。"""
    result = package.build_package("ep01", meta, video, tmp_path / "out")
    description = result.files["description.txt"].read_text(encoding="utf-8")
    assert description.startswith(meta.channels["description"])
    assert with_source.landing_url() in description


def test_the_meta_json_carries_the_source(meta, video, tmp_path, with_source):
    result = package.build_package("ep01", meta, video, tmp_path / "out")
    data = json.loads((result.dir / "meta.json").read_text(encoding="utf-8"))
    source = data["source"]
    assert source["registered"] is True
    assert source["collections"][0]["id"] == "postgresql"
    assert source["landing_url"].startswith("https://growdu.cn/")
    assert source["primary_document"]


def test_an_unregistered_episode_says_so_instead_of_guessing(meta, video, tmp_path,
                                                              monkeypatch):
    """没登记就说没登记——不替作者猜一条来源。"""
    monkeypatch.setattr(sources, "source_of", lambda episode: None)
    result = package.build_package("ep01", meta, video, tmp_path / "out")
    checklist = result.files["publish.md"].read_text(encoding="utf-8")
    assert "（未登记）" in checklist
    description = result.files["description.txt"].read_text(encoding="utf-8")
    assert description == meta.channels["description"]
    data = json.loads((result.dir / "meta.json").read_text(encoding="utf-8"))
    assert data["source"] == {"registered": False}


def test_the_source_is_written_again_on_a_rebuild(meta, video, tmp_path,
                                                   with_source, monkeypatch):
    """成片没变也会重写文案与来源——文案变了要立刻看得到。"""
    out = tmp_path / "out"
    package.build_package("ep01", meta, video, out)
    target = out / "ep01" / "description.txt"
    target.write_text("被改坏了", encoding="utf-8")
    package.build_package("ep01", meta, video, out)
    assert with_source.landing_url() in target.read_text(encoding="utf-8")
