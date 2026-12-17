"""出包时的知识来源接线：合集 / 系列 / 文章与落地链接。

**channels 与 bilibili 共享**——两包互不引用是既定规矩，来源逻辑
只能住在它们共同的只读依赖 `pyv` 里（只 import `pyv.lineage`，
不碰任何 adapter）。

**这里守的是四件事**：

1. 清单里写得出「这条视频属于哪条知识线」——合集、系列（含系列内
   排位「第 N/M 章」）、来源文章、上一期/下一期；
2. 简介末尾附的是**生成出来的**落地链接，不是作者手写的地址；
3. 没登记就说「未登记」，**不猜来源**——缺登记时出包仍然成功，
   但清单里明说没有来源，登记完整性由仓库级检查器守；
4. 标题有公众号同款模板（`template_title`），偏差由检查器告警，
   出包不静默改写作者的标题。

口径来源（只读参照，不 import）：

- 归属行措辞对齐 `tools/export-wechat.py` 的文末导航块
  （「{合集}」合集 · {系列id}《{系列title}》 + 前后篇）；
- 系列排位与系列地址对齐 `tools/build-knowledge.py` runtime
  （published + permalink 占位、`/learning/<cid>/#stage-<sid>`）。

真实登记表与知识树的接线在根级 ``tests/test_media_assets.py`` 里守。
"""

from __future__ import annotations

from dataclasses import dataclass

from pyv import lineage


@dataclass(frozen=True)
class EpisodeSource:
    """一期的来源上下文：解析结果 + 它来自的那张登记表与那棵知识树。

    前后期（`lineage.episode_neighbors`）要在**整张登记表**里找同系列
    的邻居，所以登记表与知识树得跟解析结果一起拿着。
    """

    resolved: lineage.ResolvedAsset | None
    registry: dict[str, lineage.Asset]
    tree: lineage.KnowledgeTree


def load(episode: str, registry_path=None,
         tree: lineage.KnowledgeTree | None = None) -> EpisodeSource:
    """读登记表、解出这一期的来源。读不了/没登记 → resolved 是 None。"""
    registry = lineage.load_registry(registry_path)
    knowledge = tree if tree is not None else lineage.KnowledgeTree()
    asset = registry.get(episode)
    if asset is None:
        return EpisodeSource(None, registry, knowledge)
    return EpisodeSource(lineage.resolve(asset, knowledge), registry, knowledge)


def source_of(episode: str, registry_path=None,
              tree: lineage.KnowledgeTree | None = None):
    """只取解析结果（兼容旧调用形）。没登记返回 None。"""
    return load(episode, registry_path, tree).resolved


def describe(resolved: lineage.ResolvedAsset | None) -> str:
    """一行说清来源：合集 · 系列 · 文章。"""
    if resolved is None:
        return "（未登记）"
    parts: list[str] = []
    if resolved.collections:
        parts.append(" / ".join(c.title for c in resolved.collections))
    if resolved.series:
        parts.append(" / ".join(s.title for s in resolved.series))
    documents = resolved.documents
    if documents:
        parts.append("、".join(d.title for d in documents))
    return " · ".join(part for part in parts if part) or "（未登记）"


def landing_url(resolved: lineage.ResolvedAsset | None) -> str:
    """落地 URL：文章 permalink 加站点根地址。没有来源就空串。"""
    if resolved is None:
        return ""
    return resolved.landing_url()


def _site(path: str) -> str:
    return lineage.SITE_BASE + path


def source_rows(src: EpisodeSource) -> list[tuple[str, str]]:
    """清单里的「知识来源」表行：(项, 值)。措辞对齐公众号文末导航块。"""
    resolved = src.resolved
    if resolved is None:
        return [("知识来源", "（未登记）——这一期还没在 video/media/assets.json 里关联到知识体系")]
    rows: list[tuple[str, str]] = []
    if resolved.collections:
        first = resolved.collections[0]
        rows.append(("所属合集", f"{first.title}（[打开]({_site(lineage.collection_url(first.id))})）"))
    document = resolved.primary_document
    if document is not None:
        # 注意：KnowledgeTree 上 `series` 名字被「全部系列」的 tuple 属性占用，
        # 按 id 查单系列要走 `series_by_ref_id`。
        series = src.tree.series_by_ref_id(
            f"{document.collection_id}-{document.series_id}")
        if series is not None:
            position, total = src.tree.series_position(document)
            value = f"{series.id}《{series.title}》"
            if position:
                value += f" · 第 {position}/{total} 章"
            rows.append(("所属系列", f"{value}（[打开]({_site(lineage.series_anchor_url(document.collection_id, series.id))})）"))
        rows.append(("来源文章", f"{document.title}（[打开]({_site(document.permalink)})）"))
        prev, nxt = lineage.episode_neighbors(src.registry, src.tree,
                                              resolved.asset)
        for label, neighbor in (("上一期", prev), ("下一期", nxt)):
            if neighbor is None:
                continue
            doc = neighbor.primary_document
            if doc is not None:
                rows.append((label, f"{doc.title}（[打开]({_site(doc.permalink)})）"))
    return rows


def source_payload(src: EpisodeSource) -> dict:
    """机器可读的知识来源（`meta.json` 的 `source` 段），两平台同构。

    没登记时 `registered` 是 false——**不猜来源**。登记完整性由
    `video/tools/check-media-assets.py` 守，不靠出包时临时补。
    """
    resolved = src.resolved
    if resolved is None:
        return {"registered": False}
    document = resolved.primary_document
    payload: dict = {
        "registered": True,
        "collections": [
            {"id": c.id, "title": c.title} for c in resolved.collections],
        "series": [
            {"id": s.id, "collection_id": s.collection_id, "title": s.title}
            for s in resolved.series],
        "documents": [
            {"id": d.id, "title": d.title, "permalink": d.permalink}
            for d in resolved.documents],
        "primary_document": document.id if document else "",
        "landing_url": landing_url(resolved),
    }
    if document is not None:
        position, total = src.tree.series_position(document)
        payload["series_position"] = position
        payload["series_total"] = total
        payload["series_anchor_url"] = _site(lineage.series_anchor_url(
            document.collection_id, document.series_id))
        prev, nxt = lineage.episode_neighbors(src.registry, src.tree,
                                              resolved.asset)
        payload["prev_episode"] = _neighbor_payload(prev)
        payload["next_episode"] = _neighbor_payload(nxt)
    return payload


def _neighbor_payload(resolved: lineage.ResolvedAsset | None) -> dict | None:
    if resolved is None:
        return None
    document = resolved.primary_document
    if document is None:
        return None
    return {
        "asset_id": resolved.asset_id,
        "title": document.title,
        "url": _site(document.permalink),
    }


def package_rel_dir(episode: str, platform: str) -> str:
    """发布包在分层树里的目录（仓库相对）：``artifacts/<合集>/<系列>/<期>/packages/<平台>``。

    未登记或登记表读不了返回空串——调用方回退各自的扁平旧位置，
    「不猜来源」的老规矩同样适用于产物路径。
    """
    try:
        src = load(episode)
    except lineage.LineageError:
        return ""
    rel = lineage.collection_series_dir(src.resolved)
    if not rel:
        return ""
    return f"{lineage.ARTIFACTS_ROOT}/{rel}/{episode}/packages/{platform}"


def description_with_link(text: str,
                          resolved: lineage.ResolvedAsset | None) -> str:
    """简介末尾附加**生成出来的**落地链接——作者写的那段原样保留。"""
    url = landing_url(resolved)
    if not url or url in text:
        return text
    return f"{text}\n\n完整版与引用：{url}"


def template_title(src: EpisodeSource, episode_title: str,
                   platform: str) -> str:
    """公众号同款标题模板的平台变体。算不出来返回空串。

    - ``bilibili``：完整形态 ``{合集title}｜{系列id}.{NN} {期标题}``
      （B 站标题上限 79 字，放得下）；
    - ``channels``、``douyin``：紧凑形态 ``{系列id}.{NN} {期标题}``
      （视频号 16 字、抖音 30 字的实测上限放不下合集名）。

    ``NN`` 是母稿在系列里的两位排位序号（与清单里「第 N/M 章」同口径）。
    """
    resolved = src.resolved
    if resolved is None or not episode_title:
        return ""
    document = resolved.primary_document
    if document is None:
        return ""
    series = src.tree.series_by_ref_id(
        f"{document.collection_id}-{document.series_id}")
    if series is None:
        return ""
    position, _total = src.tree.series_position(document)
    if not position:
        return ""
    number = f"{series.id}.{position:02d}"
    if platform in ("channels", "douyin"):
        # 视频号 16 字、抖音 30 字的实测上限都放不下合集名——紧凑形态。
        return f"{number} {episode_title}"
    collection = src.tree.collection(document.collection_id)
    if collection is None:
        return ""
    return f"{collection.title}｜{number} {episode_title}"
