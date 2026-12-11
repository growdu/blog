"""媒介资产与知识体系的接线。

一条视频、一篇渠道稿在 `data/media/assets.json` 里有稳定 id，
通过 `source_refs` 关联知识体系里的**合集 / 系列 / 文档**。

这里只做两件事：

1. **解析**——把 `source_refs` 解成带标题与 permalink 的实体。
2. **校验**——引用不存在、层级对不上、permalink 缺失，都要报错。

**为什么放在 `pyv` 而不是 `publishkit`。** 平台 adapter 不 import 契约层
（`publish/spec/00-架构设计.md` §11.1），而 adapter 已经依赖 `pyv`
（只 import `epmeta` 与 `preflight`）。这里多一个模块不改变依赖方向：
`channels/` → `pyv.lineage` → 仓库里的两个数据目录。

**事实来源的分工。** 合集 / 系列 / 文档的层级与标题归
`data/knowledge/content/`；媒介资产与来源的对应关系归
`data/media/assets.json`。两者都只读，不互写。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

# aiv/pipeline/pyv/lineage.py → pyv → pipeline → aiv → 仓库根
AIV_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = AIV_ROOT.parent
KNOWLEDGE_ROOT = REPO_ROOT / "data" / "knowledge"
MEDIA_ROOT = REPO_ROOT / "data" / "media"

ERROR = "error"
WARNING = "warning"

#: 站点根地址。落地 URL 由 permalink 加这个前缀生成，不手写。
SITE_BASE = "https://growdu.cn"

#: `source_refs` 的类型取值。
REF_TYPES = ("collection", "series", "document")

#: 媒介类型取值。
ASSET_TYPES = ("video", "wechat-article", "infographic", "audio", "slide")

#: 审校状态取值。
REVIEW_STATUSES = ("draft", "reviewed", "approved", "archived")


class LineageError(ValueError):
    """登记表或知识树读不了。"""


@dataclass(frozen=True)
class Finding:
    """一条检查结果。"""

    rule_id: str
    level: str
    message: str
    target: str = ""

    def __str__(self) -> str:
        where = f"[{self.target}] " if self.target else ""
        return f"{where}{self.rule_id} {self.message}"


@dataclass(frozen=True)
class CollectionRef:
    """一个合集。"""

    id: str
    title: str
    summary: str = ""


@dataclass(frozen=True)
class SeriesRef:
    """一个系列。"""

    id: str
    collection_id: str
    title: str
    order: int = 0


@dataclass(frozen=True)
class DocumentRef:
    """一篇文档（文章）。"""

    id: str
    collection_id: str
    series_id: str
    title: str
    permalink: str
    source: str = ""


@dataclass(frozen=True)
class SourceRef:
    """登记表里的一条引用。"""

    type: str
    id: str


@dataclass(frozen=True)
class MediaOutput:
    """一个成片变体。"""

    variant: str
    path: str
    aspect_ratio: str = ""


@dataclass(frozen=True)
class Asset:
    """一条媒介资产。"""

    asset_id: str
    asset_type: str
    content_version: str = "1"
    review_status: str = "draft"
    source_refs: tuple[SourceRef, ...] = ()
    media_outputs: tuple[MediaOutput, ...] = ()

    def refs_of(self, ref_type: str) -> tuple[SourceRef, ...]:
        return tuple(ref for ref in self.source_refs if ref.type == ref_type)


@dataclass(frozen=True)
class ResolvedAsset:
    """解析后的资产：引用已经落到了具体实体上。"""

    asset: Asset
    collections: tuple[CollectionRef, ...] = ()
    series: tuple[SeriesRef, ...] = ()
    documents: tuple[DocumentRef, ...] = ()

    @property
    def asset_id(self) -> str:
        return self.asset.asset_id

    @property
    def primary_document(self) -> DocumentRef | None:
        """落地页指向的那一篇文档（第一条文档引用）。"""
        return self.documents[0] if self.documents else None

    def landing_url(self, base: str = SITE_BASE) -> str:
        """落地 URL：由 permalink 生成，不手写。"""
        document = self.primary_document
        if document is None:
            return ""
        return base.rstrip("/") + document.permalink


# ---------------------------------------------------------------- 知识树


class KnowledgeTree:
    """知识体系的只读视图：合集、系列、文档都能按 id 查。"""

    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root else KNOWLEDGE_ROOT
        self._collections: dict[str, CollectionRef] = {}
        self._series: dict[str, SeriesRef] = {}
        self._documents: dict[str, DocumentRef] = {}
        self._documents_by_source: dict[str, DocumentRef] = {}
        self._load()

    def _load(self) -> None:
        content = self.root / "content"
        collections_dir = content / "collections"
        if collections_dir.is_dir():
            for path in sorted(collections_dir.glob("*.json")):
                data = _read_json(path)
                cid = data.get("id") or path.stem
                self._collections[cid] = CollectionRef(
                    id=cid,
                    title=data.get("title", cid),
                    summary=data.get("summary", ""),
                )

        series_dir = content / "series"
        if series_dir.is_dir():
            for path in sorted(series_dir.glob("*.json")):
                data = _read_json(path)
                cid = data.get("collection_id", "")
                sid = data.get("id", path.stem)
                self._series[f"{cid}-{sid}"] = SeriesRef(
                    id=sid,
                    collection_id=cid,
                    title=data.get("title", sid),
                    order=data.get("order", 0),
                )

        documents_dir = content / "documents"
        if documents_dir.is_dir():
            for path in sorted(documents_dir.glob("*.json")):
                data = _read_json(path)
                cid = data.get("collection_id", "")
                sid = data.get("series_id", "")
                for item in data.get("items") or []:
                    doc_id = item.get("id")
                    if not doc_id:
                        continue
                    self._documents[doc_id] = DocumentRef(
                        id=doc_id,
                        collection_id=cid,
                        series_id=sid,
                        title=item.get("title", ""),
                        permalink=item.get("permalink", ""),
                        source=item.get("source", ""),
                    )
                    source = item.get("source", "")
                    if source:
                        self._documents_by_source[source] = self._documents[doc_id]

    # ---- 查

    def collection(self, cid: str) -> CollectionRef | None:
        return self._collections.get(cid)

    def series(self, cid: str, sid: str) -> SeriesRef | None:
        return self._series.get(f"{cid}-{sid}")

    def series_by_ref_id(self, ref_id: str) -> SeriesRef | None:
        """按登记表里的复合 id（`<collection>-<series>`）查系列。"""
        return self._series.get(ref_id)

    def document(self, doc_id: str) -> DocumentRef | None:
        return self._documents.get(doc_id)

    def document_by_source(self, source: str) -> DocumentRef | None:
        """按源文件路径反查文档。

        「哪一篇文章是某一期的母稿」是从 front matter 的 ``episode`` 字段
        知道的（契约七），而母稿的路径要在知识树里反查文档 id——
        这条反查就是它。
        """
        return self._documents_by_source.get(source)

    @property
    def collections(self) -> tuple[CollectionRef, ...]:
        return tuple(self._collections.values())

    @property
    def series(self) -> tuple[SeriesRef, ...]:
        return tuple(self._series.values())

    @property
    def documents(self) -> tuple[DocumentRef, ...]:
        return tuple(self._documents.values())


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise LineageError(f"读不了 {path}：{error}") from error
    if not isinstance(data, dict):
        raise LineageError(f"{path} 不是 JSON 对象")
    return data


# ---------------------------------------------------------------- 登记表


def registry_path(root: Path | None = None) -> Path:
    base = Path(root) if root else MEDIA_ROOT
    return base / "assets.json"


def load_registry(path: str | Path | None = None) -> dict[str, Asset]:
    """读媒介资产登记表，返回 `asset_id → Asset`。"""
    target = Path(path) if path else registry_path()
    if not target.is_file():
        raise LineageError(f"媒介资产登记表不存在：{target}")
    data = _read_json(target)
    items = data.get("items")
    if not isinstance(items, list):
        raise LineageError(f"{target} 缺 items 段")
    assets: dict[str, Asset] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        asset_id = str(item.get("asset_id", ""))
        if not asset_id:
            continue
        refs = tuple(
            SourceRef(type=str(ref.get("type", "")), id=str(ref.get("id", "")))
            for ref in (item.get("source_refs") or [])
            if isinstance(ref, dict)
        )
        outputs = tuple(
            MediaOutput(
                variant=str(output.get("variant", "")),
                path=str(output.get("path", "")),
                aspect_ratio=str(output.get("aspect_ratio", "")),
            )
            for output in (item.get("media_outputs") or [])
            if isinstance(output, dict)
        )
        assets[asset_id] = Asset(
            asset_id=asset_id,
            asset_type=str(item.get("asset_type", "")),
            content_version=str(item.get("content_version", "1")),
            review_status=str(item.get("review_status", "draft")),
            source_refs=refs,
            media_outputs=outputs,
        )
    return assets


def resolve(asset: Asset, tree: KnowledgeTree) -> ResolvedAsset:
    """把一条资产的引用解成具体实体。解不出来的引用就跳过——校验器会报。"""
    collections: list[CollectionRef] = []
    series: list[SeriesRef] = []
    documents: list[DocumentRef] = []
    for ref in asset.source_refs:
        if ref.type == "collection":
            found = tree.collection(ref.id)
            if found is not None:
                collections.append(found)
        elif ref.type == "series":
            found = tree.series_by_ref_id(ref.id)
            if found is None:
                # 登记表可能写成裸系列号（L14）——补一次合集前缀的猜测。
                for candidate in tree.series.values():
                    if candidate.id == ref.id:
                        found = candidate
                        break
            if found is not None:
                series.append(found)
        elif ref.type == "document":
            found = tree.document(ref.id)
            if found is not None:
                documents.append(found)
    return ResolvedAsset(
        asset=asset,
        collections=tuple(collections),
        series=tuple(series),
        documents=tuple(documents),
    )


# ---------------------------------------------------------------- 校验


def check_asset(asset: Asset, tree: KnowledgeTree,
                repo_root: Path | None = None) -> list[Finding]:
    """校验一条资产：引用存在、层级对得上、落地页有效。"""
    root = Path(repo_root) if repo_root else REPO_ROOT
    findings: list[Finding] = []
    target = asset.asset_id

    def add(rule_id: str, level: str, message: str) -> None:
        findings.append(Finding(rule_id, level, message, target))

    if not asset.asset_id:
        add("lineage.asset-id", ERROR, "缺 asset_id")
    if asset.asset_type not in ASSET_TYPES:
        add("lineage.asset-type", ERROR,
            f"asset_type「{asset.asset_type}」不在枚举 "
            f"{'、'.join(ASSET_TYPES)} 里")
    if asset.review_status not in REVIEW_STATUSES:
        add("lineage.review-status", ERROR,
            f"review_status「{asset.review_status}」不在枚举 "
            f"{'、'.join(REVIEW_STATUSES)} 里")

    if not asset.source_refs:
        add("lineage.ref-missing", ERROR, "没有 source_refs——媒介资产必须能追溯到知识体系")
        return findings

    resolved = resolve(asset, tree)

    for ref in asset.source_refs:
        if ref.type not in REF_TYPES:
            add("lineage.ref-type", ERROR,
                f"source_refs 的 type「{ref.type}」不在枚举 "
                f"{'、'.join(REF_TYPES)} 里")
            continue
        if ref.type == "collection":
            if tree.collection(ref.id) is None:
                add("lineage.ref-missing", ERROR, f"合集不存在：{ref.id}")
        elif ref.type == "series":
            if tree.series_by_ref_id(ref.id) is None:
                add("lineage.ref-missing", ERROR, f"系列不存在：{ref.id}")
        elif ref.type == "document":
            if tree.document(ref.id) is None:
                add("lineage.ref-missing", ERROR, f"文档不存在：{ref.id}")

    # 至少要有一篇文档：落地页与「读全文」的入口都指着它。
    if not asset.refs_of("document"):
        add("lineage.no-document", ERROR, "没有 document 类型的引用——落地页无处可指")
    if not resolved.documents and asset.refs_of("document"):
        add("lineage.no-document", ERROR, "document 引用一个都没解析出来")

    # 层级：文档必须落在引用的系列/合集里；系列必须落在引用的合集里。
    collection_ids = {ref.id for ref in asset.refs_of("collection")}
    series_ids = {ref.id for ref in asset.refs_of("series")}
    for document in resolved.documents:
        if collection_ids and document.collection_id not in collection_ids:
            add("lineage.hierarchy", ERROR,
                f"文档 {document.id} 属于合集 {document.collection_id}，"
                f"但资产引用的是 {'、'.join(sorted(collection_ids))}")
        if series_ids:
            parent = f"{document.collection_id}-{document.series_id}"
            if parent not in series_ids:
                add("lineage.hierarchy", ERROR,
                    f"文档 {document.id} 属于系列 {parent}，"
                    f"但资产引用的是 {'、'.join(sorted(series_ids))}")
        if not document.permalink:
            add("lineage.permalink", ERROR, f"文档 {document.id} 没有 permalink")
        elif not document.permalink.startswith("/"):
            add("lineage.permalink", ERROR,
                f"文档 {document.id} 的 permalink 不是站内绝对路径："
                f"{document.permalink}")
        if document.source and not (root / document.source).is_file():
            add("lineage.source-missing", ERROR,
                f"文档 {document.id} 的源文件不存在：{document.source}")

    for series in resolved.series:
        if collection_ids and series.collection_id not in collection_ids:
            add("lineage.hierarchy", ERROR,
                f"系列 {series.id} 属于合集 {series.collection_id}，"
                f"但资产引用的是 {'、'.join(sorted(collection_ids))}")

    for output in asset.media_outputs:
        if not output.variant:
            add("lineage.output-path", ERROR, "media_outputs 缺 variant")
        if not output.path:
            add("lineage.output-path", ERROR, "media_outputs 缺 path")
        elif not output.path.startswith("aiv/"):
            add("lineage.output-path", ERROR,
                f"成片路径必须落在 aiv/ 下（成片是本机产物，不入库）：{output.path}")

    return findings


def check_registry(registry: dict[str, Asset], tree: KnowledgeTree,
                   repo_root: Path | None = None) -> list[Finding]:
    """校验整张登记表。"""
    findings: list[Finding] = []
    for asset in registry.values():
        findings.extend(check_asset(asset, tree, repo_root))
    return findings


# ---------------------------------------------------------------- 站点路径


def collection_url(cid: str) -> str:
    """合集页地址（`platform.json` 的 `routes.collection`）。"""
    return f"/learning/{cid}/"


def series_url(cid: str, sid: str) -> str:
    """系列页地址（`platform.json` 的 `routes.series`）。"""
    return f"/learning/{cid}/{sid}/"


def document_url(permalink: str) -> str:
    """文章站内地址。permalink 已是绝对路径，直接返回。"""
    return permalink
