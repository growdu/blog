"""这一期的知识来源：合集 / 系列 / 文章，以及落地链接。

视频号是内容平台，不是知识平台——它的简介末尾带一条链接，
读者点进去落在站上的那篇文章，也就是**合集 → 系列 → 文章**三级目录里的
一个节点。

**链接是生成的，不是手写的。** 落地 URL 由 `video/media/assets.json` 的
`source_refs` 解析出来（`pyv.lineage`），不在简介里手写未校验的地址。

**没有登记就说不出来，不猜。** 这一期不在登记表里 → 没有来源信息，
清单里那一行写「（未登记）」。登记完整性由 `video/tools/check-media-assets.py`
与 `tests/test_media_assets.py` 守，不靠出包时临时猜。
"""
from __future__ import annotations

from pyv import lineage


def source_of(episode: str,
              registry_path: str | None = None,
              tree: lineage.KnowledgeTree | None = None) -> lineage.ResolvedAsset | None:
    """查这一期的知识来源。没登记就返回 None。"""
    try:
        registry = lineage.load_registry(registry_path)
    except lineage.LineageError:
        return None
    asset = registry.get(episode)
    if asset is None:
        return None
    knowledge = tree if tree is not None else lineage.KnowledgeTree()
    return lineage.resolve(asset, knowledge)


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


def source_rows(resolved: lineage.ResolvedAsset | None) -> list[tuple[str, str]]:
    """清单里的「知识来源」表行：(项, 值)。"""
    if resolved is None:
        return [("知识来源", "（未登记）——这一期还没在 `video/media/assets.json` 里关联到知识体系")]
    rows: list[tuple[str, str]] = []
    if resolved.collections:
        names = "、".join(c.title for c in resolved.collections)
        first = resolved.collections[0]
        rows.append(("所属合集", f"{names}（[打开]({lineage.SITE_BASE}"
                                 f"{lineage.collection_url(first.id)})）"))
    if resolved.series:
        names = "、".join(s.title for s in resolved.series)
        first = resolved.series[0]
        rows.append(("所属系列", f"{names}（[打开]({lineage.SITE_BASE}"
                                 f"{lineage.series_url(first.collection_id, first.id)})）"))
    document = resolved.primary_document
    if document is not None:
        rows.append(("来源文章", f"{document.title}（[打开]({resolved.landing_url()})）"))
    return rows


def description_with_link(description: str,
                          resolved: lineage.ResolvedAsset | None) -> str:
    """简介末尾附上生成出来的落地链接。

    **不静默改写作者文案**：作者写的那段原样保留，链接另起一段追加，
    清单里也写明「简介末尾已附链接」。
    """
    url = landing_url(resolved)
    if not url:
        return description
    text = description.rstrip()
    if url in text:
        return text
    return f"{text}\n\n{url}"
