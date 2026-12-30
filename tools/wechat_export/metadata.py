"""知识树元数据的加载、校验、选择与排序（设计 §2、§5）。

数据来源 `data/knowledge/content/`：

- `collections.json`            全站合集清单（id/file/order/status）
- `collections/<id>.json`       合集正文元数据（title/series_order/…）
- `series/<collection>-<id>.json`
- `documents/<collection>-<id>.json`

校验原则（设计 §2.1）：缺字段、重复 ID、重复 source、孤儿文档、source
不存在、关系 ID 不匹配、非法排序都是**错误**；若所选集合无法建立唯一
顺序，导出失败，不自行按文件名猜测。元数据只做组织与命名，不覆盖
`docs/` 正文事实。
"""

from __future__ import annotations

import os
import re

from .model import (
    ArticleSpec,
    Collection,
    Diagnostic,
    Document,
    LEVEL_ERROR,
    Series,
)

# 文档条目允许的状态。只有 published 进默认清单（设计 §2.1）。
DOC_STATUS_PUBLISHED = "published"
DOC_STATUSES = frozenset({"published", "draft", "retired", "archived"})
# 合集/系列允许的状态。非 active 整棵子树排除。
NODE_STATUSES = frozenset({"active", "archived"})

_SEQ_TITLE_RE = re.compile(r"^\s*(\d{1,3})[\s._、-]+(.*)$")


class MetadataError(Exception):
    """致命的元数据问题（文件缺失/JSON 损坏）。收集为诊断后统一退出。"""


def _posix(rel):
    return rel.replace(os.sep, "/")


class Knowledge:
    """加载完成的知识树。documents 按 (collection_id, series_id) 索引。"""

    def __init__(self):
        self.collections = {}  # id -> Collection
        self.collection_order = []  # id 按 collections.json order 排序
        self.series = {}  # (collection_id, series_id) -> Series
        self.documents = {}  # (collection_id, series_id) -> [Document]
        self.docs_by_source = {}  # docs/-relative POSIX 路径 -> Document

    def series_ids(self, collection_id):
        col = self.collections.get(collection_id)
        if col is None:
            return []
        return list(col.series_order)


def _load_json(path, diagnostics, what):
    import json

    if not os.path.isfile(path):
        raise MetadataError(f"{what} 不存在：{path}")
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError) as exc:
        raise MetadataError(f"{what} 读取失败：{path}（{exc}）") from exc


def _require(diagnostics, where, data, keys):
    """缺字段记错误并返回 False，调用方跳过该条目。"""
    missing = [k for k in keys if k not in data]
    if missing:
        diagnostics.append(
            Diagnostic(
                LEVEL_ERROR,
                "META_FIELD_MISSING",
                _posix(where),
                message=f"缺少必需字段：{', '.join(missing)}",
                suggestion="补齐元数据字段后重跑",
            )
        )
        return False
    return True


def load_knowledge(repo_root, diagnostics) -> Knowledge:
    """读全棵知识树并做结构校验。致命错误抛 MetadataError。"""
    base = os.path.join(repo_root, "data", "knowledge", "content")
    tree = Knowledge()

    index = _load_json(os.path.join(base, "collections.json"), diagnostics, "collections.json")
    index_items = index.get("items") if isinstance(index, dict) else None
    if not isinstance(index_items, list):
        raise MetadataError("collections.json 缺少 items 数组")

    ordered = []
    seen_ids = set()
    for item in index_items:
        cid = item.get("id")
        if not cid:
            diagnostics.append(
                Diagnostic(LEVEL_ERROR, "META_FIELD_MISSING", "collections.json",
                           message="合集条目缺少 id", suggestion="补 id 后重跑"))
            continue
        if cid in seen_ids:
            diagnostics.append(
                Diagnostic(LEVEL_ERROR, "META_DUPLICATE_ID", "collections.json",
                           message=f"合集 id 重复：{cid}", suggestion="去重后重跑"))
            continue
        seen_ids.add(cid)
        ordered.append(item)

    for item in ordered:
        cid = item["id"]
        rel = item.get("file") or f"collections/{cid}.json"
        data = _load_json(os.path.join(base, *rel.split("/")), diagnostics, f"collections/{cid}")
        if not _require(diagnostics, rel, data, ("id", "title", "status", "series_order")):
            continue
        if data["id"] != cid:
            diagnostics.append(
                Diagnostic(LEVEL_ERROR, "META_ID_MISMATCH", rel,
                           message=f"文件 id {data['id']!r} 与索引 id {cid!r} 不一致",
                           suggestion="以文件内 id 为准修正索引"))
            continue
        status = data["status"]
        if status not in NODE_STATUSES:
            diagnostics.append(
                Diagnostic(LEVEL_ERROR, "META_STATUS_INVALID", rel,
                           message=f"合集 status 非法：{status!r}",
                           suggestion=f"status 取值应为 {'/'.join(sorted(NODE_STATUSES))}"))
            continue
        col = Collection(
            id=cid,
            title=str(data["title"]),
            status=status,
            series_order=list(data["series_order"]),
            summary=str(data.get("summary") or ""),
            subtitle=str(data.get("subtitle") or ""),
            audience=list(data.get("audience") or []),
            prerequisites=list(data.get("prerequisites") or []),
            outcomes=list(data.get("outcomes") or []),
            recommended_start_series=str(data.get("recommended_start_series") or ""),
            order=int(item.get("order") or 0),
        )
        tree.collections[cid] = col
        tree.collection_order.append(cid)

    tree.collection_order.sort(key=lambda cid: tree.collections[cid].order)

    # --- series/*.json ---
    for fname in sorted(os.listdir(os.path.join(base, "series"))):
        if not fname.endswith(".json"):
            continue
        rel = f"series/{fname}"
        data = _load_json(os.path.join(base, "series", fname), diagnostics, rel)
        if not _require(diagnostics, rel, data, ("id", "collection_id", "title", "status", "order")):
            continue
        sid, cid = str(data["id"]), str(data["collection_id"])
        if cid not in tree.collections:
            diagnostics.append(
                Diagnostic(LEVEL_ERROR, "META_ORPHAN_SERIES", rel,
                           message=f"系列挂在未知合集 {cid!r} 下",
                           suggestion="修正 collection_id 或先补合集"))
            continue
        if (cid, sid) in tree.series:
            diagnostics.append(
                Diagnostic(LEVEL_ERROR, "META_DUPLICATE_ID", rel,
                           message=f"系列 id 重复：{cid}/{sid}",
                           suggestion="去重后重跑"))
            continue
        if data["status"] not in NODE_STATUSES:
            diagnostics.append(
                Diagnostic(LEVEL_ERROR, "META_STATUS_INVALID", rel,
                           message=f"系列 status 非法：{data['status']!r}",
                           suggestion=f"status 取值应为 {'/'.join(sorted(NODE_STATUSES))}"))
            continue
        if not isinstance(data["order"], int):
            diagnostics.append(
                Diagnostic(LEVEL_ERROR, "META_ORDER_INVALID", rel,
                           message=f"系列 order 非整数：{data['order']!r}", suggestion="改为整数"))
            continue
        if sid not in tree.collections[cid].series_order:
            diagnostics.append(
                Diagnostic(LEVEL_ERROR, "META_SERIES_NOT_LISTED", rel,
                           message=f"系列 {sid} 不在合集 {cid} 的 series_order 里",
                           suggestion="把 series_order 补全或修正系列 id"))
            continue
        tree.series[(cid, sid)] = Series(
            id=sid,
            collection_id=cid,
            title=str(data["title"]),
            status=data["status"],
            order=data["order"],
            summary=str(data.get("summary") or ""),
            learning_goal=str(data.get("learning_goal") or ""),
        )

    # --- documents/*.json ---
    for fname in sorted(os.listdir(os.path.join(base, "documents"))):
        if not fname.endswith(".json"):
            continue
        rel = f"documents/{fname}"
        data = _load_json(os.path.join(base, "documents", fname), diagnostics, rel)
        if not _require(diagnostics, rel, data, ("collection_id", "series_id", "items")):
            continue
        cid, sid = str(data["collection_id"]), str(data["series_id"])
        if (cid, sid) not in tree.series:
            diagnostics.append(
                Diagnostic(LEVEL_ERROR, "META_ORPHAN_DOCUMENTS", rel,
                           message=f"文章列表挂在未知系列 {cid}/{sid} 下",
                           suggestion="修正 series_id/collection_id"))
            continue
        seen_doc_ids = set()
        docs = []
        for item in data["items"]:
            if not _require(diagnostics, rel, item,
                            ("id", "title", "source", "permalink", "order", "status")):
                continue
            did = str(item["id"])
            if did in seen_doc_ids:
                diagnostics.append(
                    Diagnostic(LEVEL_ERROR, "META_DUPLICATE_ID", rel,
                               message=f"文章 id 重复：{did}", suggestion="去重后重跑"))
                continue
            seen_doc_ids.add(did)
            if item["status"] not in DOC_STATUSES:
                diagnostics.append(
                    Diagnostic(LEVEL_ERROR, "META_STATUS_INVALID", rel,
                               message=f"文章 {did} status 非法：{item['status']!r}",
                               suggestion=f"status 取值应为 {'/'.join(sorted(DOC_STATUSES))}"))
                continue
            if not isinstance(item["order"], int):
                diagnostics.append(
                    Diagnostic(LEVEL_ERROR, "META_ORDER_INVALID", rel,
                               message=f"文章 {did} order 非整数：{item['order']!r}",
                               suggestion="改为整数"))
                continue
            source = _posix(str(item["source"]))
            docs.append(Document(
                id=did,
                collection_id=cid,
                series_id=sid,
                source=source,
                permalink=str(item["permalink"]),
                order=item["order"],
                title=str(item["title"]),
                status=item["status"],
                role=str(item.get("role") or ""),
                summary=str(item.get("summary") or ""),
            ))
        tree.documents[(cid, sid)] = docs

    # --- 跨条目校验：source 存在、越界拒绝、重复 source、系列内 order 唯一 ---
    # `source` 在 data/knowledge 里是仓库相对（带 docs/ 前缀，build-knowledge.py
    # 的生成约定）；校验与查找统一用剥掉前缀的 docs_rel。
    seen_sources = {}
    for (cid, sid), docs in tree.documents.items():
        orders = {}
        for doc in docs:
            if doc.docs_rel in seen_sources:
                other = seen_sources[doc.docs_rel]
                diagnostics.append(
                    Diagnostic(LEVEL_ERROR, "META_DUPLICATE_SOURCE", doc.source,
                               message=f"同一 source 被两条元数据引用：{other.collection_id}/{other.series_id} 与 {cid}/{sid}",
                               suggestion="一个正文文件只能挂在一个系列下"))
            else:
                seen_sources[doc.docs_rel] = doc
            orders.setdefault(doc.order, []).append(doc)
        for order, same in sorted(orders.items()):
            if len(same) > 1:
                diagnostics.append(
                    Diagnostic(LEVEL_ERROR, "META_ORDER_DUPLICATE", same[0].source,
                               message=f"{cid}/{sid} 内 order={order} 重复：{'、'.join(d.id for d in same)}",
                               suggestion="系列内 order 必须唯一（设计 §5：相同 order 视为配置错误）"))

    for docs_rel in sorted(seen_sources):
        doc = seen_sources[docs_rel]
        abs_path = os.path.normpath(os.path.join(repo_root, "docs", docs_rel))
        if docs_rel.startswith("..") or os.path.isabs(docs_rel):
            diagnostics.append(
                Diagnostic(LEVEL_ERROR, "META_PATH_TRAVERSAL", doc.source,
                           message="source 解析后越出 docs/，拒绝", suggestion="改用 docs/ 内相对路径"))
            continue
        if not os.path.isfile(abs_path):
            diagnostics.append(
                Diagnostic(LEVEL_ERROR, "META_SOURCE_MISSING", doc.source,
                           message="source 指向的正文文件不存在",
                           suggestion="修正路径，或把该条目 status 改为 retired"))
    tree.docs_by_source = seen_sources
    return tree


# --- 选择与排序 ---------------------------------------------------------------


def _published(docs, include_unpublished):
    kept = [d for d in docs if d.status == DOC_STATUS_PUBLISHED or include_unpublished]
    return sorted(kept, key=lambda d: d.order)


def article_seq_title(doc, seq):
    """按设计 §5 生成 `两位序号 标题`，避免与元数据自带编号双重编号。

    元数据 title 以数字开头且与 seq 一致 → 原样保留（原编号与排序一致）。
    数字开头但不一致 → 剥掉原编号、用生成的 seq，警告由调用方上报。
    """
    m = _SEQ_TITLE_RE.match(doc.title)
    if m and int(m.group(1)) == seq:
        return doc.title, True
    if m:
        rest = m.group(2).strip()
        if rest:
            return f"{seq:02d} {rest}", False
    return f"{seq:02d} {doc.title}", False


def number_series(docs):
    """系列内文章的发布编号（方案 §6：原编号稳定且与排序一致可保留）。

    元数据标题按 order 排序后若**都带数字前缀且严格递增**，说明作者自己
    有稳定的章节编号（可能跨系列全局连续，如 vLLM 合集 L1=01–02、
    L2=03–04…），原样保留——重新编成系列内 01/02 会抹掉全局进度，
    与文件名、站内 URL 也会错位。

    否则（无编号/缺号/重复/不递增）按 order 生成系列内连续两位序号。

    返回 [(doc, seq, seq_title, kept)]：seq 是系列内 1 起位置（manifest
    用），seq_title 是进入标题的带号标题，kept 表示编号是否原样保留。
    """
    docs = sorted(docs, key=lambda d: d.order)
    numbers = []
    stable = True
    for d in docs:
        m = _SEQ_TITLE_RE.match(d.title)
        if not m:
            stable = False
            break
        n = int(m.group(1))
        if numbers and n <= numbers[-1]:
            stable = False
            break
        numbers.append(n)
    out = []
    for i, d in enumerate(docs, 1):
        if stable:
            out.append((d, i, d.title, True))
        else:
            t, kept = article_seq_title(d, i)
            out.append((d, i, t, kept))
    return out


def format_article_title(collection_title, series_id, seq_title):
    """统一公众号文章标题模板：{合集}｜{系列}.{序号} {文章标题}。

    seq_title 形如 ``"01 编译与代码地图"`` 或保留全局编号的 ``"07 第一篇"``。
    同时去除文章标题里与合集名重复的前缀，避免「合集｜L1.01 合集｜标题」。
    """
    m = _SEQ_TITLE_RE.match(seq_title or "")
    if m:
        num_raw, core = m.group(1), m.group(2).strip()
        num = f"{int(num_raw):02d}" if num_raw.isdigit() else num_raw
    else:
        num, core = "", (seq_title or "").strip()
    if collection_title and core.startswith(collection_title):
        rest = core[len(collection_title):].lstrip("｜|：:· -—")
        if rest:
            core = rest
    order_tag = f"{series_id}.{num}" if (series_id and num) else (series_id or num)
    body = f"{order_tag} {core}".strip() if order_tag else core
    return f"{collection_title}｜{body}" if collection_title else body


def build_article_spec(tree, repo_root, doc, include_unpublished=False):
    """一篇知识树文章 → ArticleSpec（命名规则：合集｜系列.序号 标题）。"""
    collection = tree.collections[doc.collection_id]
    series = tree.series[(doc.collection_id, doc.series_id)]
    siblings = _published(tree.documents[(doc.collection_id, doc.series_id)], include_unpublished)
    seq = 0
    seq_title, kept = doc.title, True
    for d, i, title, kept_flag in number_series(siblings):
        if d is doc:
            seq, seq_title, kept = i, title, kept_flag
            break
    display = format_article_title(collection.title, series.id, seq_title)
    abs_path = os.path.normpath(os.path.join(repo_root, "docs", doc.docs_rel))
    return ArticleSpec(
        doc=doc,
        collection=collection,
        series=series,
        seq=seq,
        source_abs=abs_path,
        body_title=doc.title,
        display_title=display,
        source_title_kept=kept,
    )


def select_articles(tree, repo_root, scope_kind, scope_value, include_unpublished, diagnostics):
    """按选择入口产出 ArticleSpec 列表（合集/系列含导读标记）。

    scope_kind: "article" | "series" | "collection"
    scope_value: docs/-relative 路径 | "<collection>:<series>" | collection id
    返回 (specs, digests)；digests 是要生成的导读 spec。
    """
    specs = []
    digests = []

    if scope_kind == "article":
        spec = _select_single_article(tree, repo_root, scope_value, diagnostics)
        return ([spec] if spec else []), digests

    if scope_kind == "series":
        cid, sid = _parse_series_value(scope_value)
        if cid not in tree.collections:
            diagnostics.append(
                Diagnostic(LEVEL_ERROR, "META_COLLECTION_MISSING", scope_value,
                           message=f"合集不存在：{cid}", suggestion="核对 --series 参数"))
            return [], digests
        if (cid, sid) not in tree.series:
            diagnostics.append(
                Diagnostic(LEVEL_ERROR, "META_SERIES_MISSING", scope_value,
                           message=f"系列不存在：{cid}/{sid}", suggestion="核对 --series 参数"))
            return [], digests
        collection = tree.collections[cid]
        series = tree.series[(cid, sid)]
        if collection.status != "active" or series.status != "active":
            diagnostics.append(
                Diagnostic(LEVEL_ERROR, "META_SUBTREE_INACTIVE", scope_value,
                           message=f"合集或系列非 active（{collection.status}/{series.status}），整棵子树默认不发布",
                           suggestion="确认状态或用 --include-unpublished 显式豁免"))
            return [], digests
        specs = _series_specs(tree, repo_root, cid, sid, include_unpublished)
        digests.append(_series_digest_spec(tree, repo_root, cid, sid))
        return specs, digests

    # collection
    cid = scope_value
    if cid not in tree.collections:
        diagnostics.append(
            Diagnostic(LEVEL_ERROR, "META_COLLECTION_MISSING", scope_value,
                       message=f"合集不存在：{cid}", suggestion="核对 --collection 参数"))
        return [], digests
    collection = tree.collections[cid]
    if collection.status != "active":
        diagnostics.append(
            Diagnostic(LEVEL_ERROR, "META_SUBTREE_INACTIVE", cid,
                       message=f"合集非 active（{collection.status}），整棵子树默认不发布",
                       suggestion="确认状态或与维护者确认后修改元数据"))
        return [], digests
    for sid in collection.series_order:
        series = tree.series.get((cid, sid))
        if series is None:
            diagnostics.append(
                Diagnostic(LEVEL_ERROR, "META_SERIES_MISSING", f"collections/{cid}.json",
                           message=f"series_order 引用了不存在的系列：{sid}",
                           suggestion="补 series JSON 或修正 series_order"))
            continue
        if series.status != "active":
            continue
        specs.extend(_series_specs(tree, repo_root, cid, sid, include_unpublished))
        digests.append(_series_digest_spec(tree, repo_root, cid, sid))
    digests.insert(0, _collection_digest_spec(tree, repo_root, cid))
    return specs, digests


def _select_single_article(tree, repo_root, rel_path, diagnostics):
    rel = _posix(rel_path)
    base = os.path.basename(rel)
    if base.startswith("_index"):
        diagnostics.append(
            Diagnostic(LEVEL_ERROR, "META_NOT_ARTICLE", rel,
                       message="_index.md 是导航/索引页，不作为发布对象（方案 §3.5）",
                       suggestion="选择真正的文章文件"))
        return None
    doc = tree.docs_by_source.get(rel)
    if doc is not None:
        return build_article_spec(tree, repo_root, doc, include_unpublished=True)
    # 不在知识树里：允许按路径导出（导语、标题取母稿），不带层级标签。
    abs_path = os.path.normpath(os.path.join(repo_root, "docs", rel))
    if rel.startswith("..") or os.path.isabs(rel):
        diagnostics.append(
            Diagnostic(LEVEL_ERROR, "META_PATH_TRAVERSAL", rel,
                       message="路径解析后越出 docs/，拒绝", suggestion="传 docs/ 内相对路径"))
        return None
    if not os.path.isfile(abs_path):
        diagnostics.append(
            Diagnostic(LEVEL_ERROR, "META_SOURCE_MISSING", rel,
                       message="文章文件不存在", suggestion="核对路径"))
        return None
    diagnostics.append(
        Diagnostic("info", "META_NOT_IN_TREE", rel,
                   message="文章不在知识树里，按独立文章导出（无【合集·系列】标签）",
                   suggestion="若应属于某个系列，请补元数据"))
    return ArticleSpec(
        doc=None, collection=None, series=None, seq=0,
        source_abs=abs_path, body_title="", display_title="",
        source_title_kept=True,
    )


def _parse_series_value(value):
    if ":" not in value:
        return value, ""
    cid, sid = value.split(":", 1)
    return cid, sid


def _series_specs(tree, repo_root, cid, sid, include_unpublished):
    docs = _published(tree.documents.get((cid, sid), []), include_unpublished)
    specs = []
    collection = tree.collections[cid]
    series = tree.series[(cid, sid)]
    for doc, i, seq_title, kept in number_series(docs):
        specs.append(ArticleSpec(
            doc=doc, collection=collection, series=series, seq=i,
            source_abs=os.path.normpath(os.path.join(repo_root, "docs", doc.docs_rel)),
            body_title=doc.title,
            display_title=format_article_title(collection.title, sid, seq_title),
            source_title_kept=kept,
        ))
    return specs


def series_numbering_diagnostics(specs):
    """元数据标题自带的编号没被沿用时 → 诊断，提醒人工核对。

    标题本来就没有编号的，按系列内顺序补一个序号是常规动作，不算冲突；
    只有「原有编号被改掉了」才需要人看一眼。
    """
    out = []
    for spec in specs:
        if spec.source_title_kept or spec.doc is None:
            continue
        if _SEQ_TITLE_RE.match(spec.doc.title):
            out.append(Diagnostic(
                "warning", "META_TITLE_NUMBER_CONFLICT", spec.doc.source,
                message=f"元数据标题编号不稳定，已按系列内顺序重排：{spec.doc.title!r}（序列号 {spec.seq:02d}）",
                suggestion="编号应随 order 严格递增；如需固定编号请调整元数据标题或 order"))
    return out


def _series_digest_spec(tree, repo_root, cid, sid):
    collection = tree.collections[cid]
    series = tree.series[(cid, sid)]
    return ArticleSpec(
        doc=None, collection=collection, series=series, seq=0,
        source_abs="", body_title=series.title,
        display_title=f"【{collection.title}·{sid}】{series.title}",
        source_title_kept=True, generated=True, digest_kind="series",
    )


def _collection_digest_spec(tree, repo_root, cid):
    collection = tree.collections[cid]
    return ArticleSpec(
        doc=None, collection=collection, series=None, seq=0,
        source_abs="", body_title=f"{collection.title} 合集导读",
        display_title=f"【{collection.title}】合集导读",
        source_title_kept=True, generated=True, digest_kind="collection",
    )
