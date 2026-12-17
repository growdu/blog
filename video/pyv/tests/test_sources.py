"""pyv.sources 单元测试：来源行 / source 段 / 简介链接 / 标题模板。

用**真实**的登记表（``video/media/assets.json``）与知识树
（``data/knowledge/content/``）——单测与真实数据一起漂才是真绿。
出包集成的端到端断言在两个 adapter 的测试里；真实接线守在根级
``tests/test_media_assets.py``。
"""

from __future__ import annotations

from pyv import lineage, sources


def _load(episode: str) -> sources.EpisodeSource:
    return sources.load(episode)


def test_the_series_row_carries_the_position_and_a_live_anchor():
    """所属系列带「第 N/M 章」，链接是合集页锚点（现役地址）。"""
    rows = dict(sources.source_rows(_load("row-lock")))
    value = rows["所属系列"]
    assert "L05《" in value and "》" in value
    assert "第 " in value and " 章" in value
    assert "/learning/postgresql/#stage-L05" in value
    # Phase 2 的系列独立页还没上线，不许出现在生成的链接里。
    assert "/learning/postgresql/L05/" not in value


def test_the_collection_and_document_rows_keep_their_links():
    rows = dict(sources.source_rows(_load("row-lock")))
    assert "所属合集" in rows and "/learning/postgresql/" in rows["所属合集"]
    assert "来源文章" in rows
    assert rows["来源文章"].startswith("行锁")
    assert "growdu.cn/2026/10/15" in rows["来源文章"]


def test_episode_neighbors_show_up_as_prev_next_rows():
    """同系列有多期时，清单里给出上一期/下一期。"""
    rows = dict(sources.source_rows(_load("parallel-apply")))
    assert "上一期" in rows and "下一期" in rows


def test_the_first_episode_of_a_chain_has_no_prev_row():
    """链头没有上一期——缺方向就少一行，不编。"""
    rows = dict(sources.source_rows(_load("wal-interleave")))
    assert "上一期" not in rows
    assert "下一期" in rows


def test_an_unregistered_episode_says_so_instead_of_guessing():
    src = sources.EpisodeSource(None, {}, lineage.KnowledgeTree())
    rows = sources.source_rows(src)
    assert rows == [("知识来源", rows[0][1])]
    assert "（未登记）" in rows[0][1]
    assert sources.source_payload(src) == {"registered": False}
    assert sources.description_with_link("简介", None) == "简介"


def test_the_description_gets_the_generated_link_as_a_new_paragraph():
    src = _load("row-lock")
    text = "作者写的简介。"
    out = sources.description_with_link(text, src.resolved)
    assert out.startswith(text)
    assert "完整版与引用：" in out
    assert src.resolved.landing_url() in out


def test_source_payload_carries_position_and_neighbors():
    payload = sources.source_payload(_load("wal-interleave"))
    assert payload["registered"] is True
    assert payload["landing_url"].startswith("https://growdu.cn/")
    assert payload["series_position"] >= 1
    assert payload["series_total"] >= payload["series_position"]
    assert "/learning/postgresql/#stage-" in payload["series_anchor_url"]
    # wal-interleave 是 L14 系列登记期次里的链头：没有上一期，有下一期。
    assert payload["prev_episode"] is None
    assert payload["next_episode"] is not None
    neighbor = payload["next_episode"]
    assert set(neighbor) == {"asset_id", "title", "url"}


def test_template_title_bilibili_uses_the_wechat_shape():
    """B 站用完整模板：{合集}｜{系列}.{序号} {期标题}。"""
    src = _load("row-lock")
    title = sources.template_title(src, "两个事务改同一行，谁先谁后",
                                   platform="bilibili")
    assert title.startswith("PostgreSQL")
    assert "｜L05." in title
    assert title.endswith(" 两个事务改同一行，谁先谁后")


def test_template_title_channels_is_compact_for_the_16_char_limit():
    """视频号 16 字硬限放不下合集名——紧凑形态只带系列号与序号。"""
    src = _load("row-lock")
    title = sources.template_title(src, "两个事务改同一行，谁先谁后",
                                   platform="channels")
    assert "｜" not in title
    assert "PostgreSQL" not in title
    assert "L05." in title
    assert title.endswith(" 两个事务改同一行，谁先谁后")


def test_template_title_of_an_unregistered_episode_is_empty():
    src = sources.EpisodeSource(None, {}, lineage.KnowledgeTree())
    assert sources.template_title(src, "任意标题", platform="bilibili") == ""
