"""公众号草稿 payload 组装、标题/字段校验与正文图片 URL 替换。

复用 ``tools/export-wechat.py`` 产出的 ``ArticleResult``，不再实现第二套 Markdown
解析器。在调用任何微信图片上传接口之前即可完成全部本地预检与归一化内容指纹计算
（``content_sha256``），未变化的文章零图片上传调用。
"""

from __future__ import annotations

import os
import posixpath
import re
from dataclasses import dataclass, field
from typing import Any

from .images import (
    ImagePrepareError,
    ImageUploader,
    PreparedImage,
    generate_cover_card,
    prepare_body_image,
    prepare_cover_image,
)
from .ledger import compute_content_sha256, file_sha256

# 微信后台编辑器与 API 实测限制（见 design/微信公众号草稿箱自动上传设计.md）
DEFAULT_MAX_TITLE_CHARS = 64  # API 实测 85，后台编辑器 64（草稿需人可直接点发表）
DEFAULT_MAX_AUTHOR_CHARS = 16
DEFAULT_MAX_DIGEST_CHARS = 120
DEFAULT_MAX_CONTENT_BYTES = 1024 * 1024  # draft/add content 硬限 1 MB
DEFAULT_MAX_SOURCE_URL_BYTES = 1024

_IMG_SRC_RE = re.compile(r'(<img\b[^>]*?\bsrc=)(["\'])([^"\']+)\2', re.IGNORECASE)
_SCRIPT_RE = re.compile(r"<\s*script\b", re.IGNORECASE)
_TITLE_SPLIT_RE = re.compile(r"[：:—–(（]")
_ORDER_TAG_RE = re.compile(r"^([^｜]+)｜([A-Za-z0-9_-]+\.\d+)\s+(.*)$")


@dataclass
class PreparedArticle:
    """单篇文章上传前的完整就绪状态（未触碰任何微信接口）。"""

    docs_rel: str
    collection_id: str | None
    collection_title: str
    series_id: str | None
    series_title: str
    order_label: str
    source_title: str
    title: str
    author: str
    digest: str
    content_source_url: str
    body_html: str
    assets: list[dict[str, Any]]
    body_images: dict[str, PreparedImage]  # export_rel -> PreparedImage
    cover: PreparedImage | None
    cover_source: str
    source_sha256: str
    content_sha256: str
    generator_version: str
    need_open_comment: int = 0
    only_fans_can_comment: int = 0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def parse_title_parts(display_title: str) -> tuple[str, str, str]:
    """把 ``合集｜L14.01 标题`` 拆成 ``(合集, 顺序号, 主标题)``。"""
    m = _ORDER_TAG_RE.match((display_title or "").strip())
    if m:
        return m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
    if "｜" in display_title:
        head, tail = display_title.split("｜", 1)
        return head.strip(), "", tail.strip()
    return "", "", display_title.strip()


def trim_wechat_title(title: str, max_chars: int) -> tuple[str, bool]:
    """超长时优先按主副标题分隔符（``：``/``——``/``（``）裁剪，保留合集与发布顺序前缀。"""
    if len(title) <= max_chars:
        return title, False
    col, order, core = parse_title_parts(title)
    prefix = f"{col}｜{order} " if (col and order) else (f"{col}｜" if col else "")
    avail = max_chars - len(prefix)
    if avail <= 4:
        return title[: max_chars - 1] + "…", True

    # 优先截取第一个副标题分隔符之前的主标题
    parts = [p.strip() for p in _TITLE_SPLIT_RE.split(core) if p.strip()]
    if parts and 4 <= len(parts[0]) <= avail:
        return prefix + parts[0], True
    return prefix + core[: avail - 1].rstrip() + "…", True


def _truncate_text(text: str, max_chars: int) -> str:
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(1, max_chars - 1)].rstrip() + "…"


def _resolve_cover_file(repo_root: str, source_abs: str, raw_cover: str) -> str | None:
    raw = (raw_cover or "").strip()
    if not raw or raw.startswith(("http://", "https://", "data:")):
        return None
    if os.path.isabs(raw) and os.path.isfile(raw):
        return raw
    candidates = [
        os.path.join(os.path.dirname(source_abs), raw),
        os.path.join(repo_root, "docs", raw.lstrip("/")),
        os.path.join(repo_root, raw.lstrip("/")),
    ]
    for cand in candidates:
        norm = os.path.normpath(cand)
        if os.path.isfile(norm):
            return norm
    return None


def prepare_article_payload(
    result: Any,
    *,
    article_dir_abs: str,
    repo_root: str,
    site_base: str,
    generator_version: str,
    author: str = "",
    need_open_comment: int = 0,
    only_fans_can_comment: int = 0,
    explicit_cover: str | None = None,
    auto_cover: bool = True,
    allow_standalone: bool = False,
    max_title_chars: int = DEFAULT_MAX_TITLE_CHARS,
    trim_title: bool = False,
    max_author_chars: int = DEFAULT_MAX_AUTHOR_CHARS,
    max_digest_chars: int = DEFAULT_MAX_DIGEST_CHARS,
    max_content_bytes: int = DEFAULT_MAX_CONTENT_BYTES,
) -> PreparedArticle:
    """将导出结果组装为上传前预检对象并计算归一化 ``content_sha256``。"""
    spec = result.spec
    docs_rel = spec.source_rel or os.path.relpath(
        spec.source_abs, os.path.join(repo_root, "docs")
    ).replace("\\", "/")
    cid = spec.collection.id if spec.collection else None
    ctitle = spec.collection.title if spec.collection else ""
    sid = spec.series.id if spec.series else None
    stitle = spec.series.title if spec.series else ""

    errors: list[str] = []
    warnings: list[str] = []

    # 1. 合集归属检查（设计 §4.1）
    if not allow_standalone and (not cid or not ctitle):
        errors.append(
            "文章不在知识树合集内，拒绝无合集归属上传（独立单篇需显式 --allow-standalone）"
        )

    # 2. 承接导出器诊断：error 阻断，warning 透传
    for diag in result.diagnostics:
        loc = f"{diag.file}:{diag.line}" if diag.line else diag.file
        text = f"[{diag.code}] {loc}: {diag.message}"
        if diag.level == "error":
            errors.append(text)
        elif diag.level == "warning":
            warnings.append(text)

    # 3. 标题检查与可选裁剪
    raw_title = (spec.display_title or spec.body_title or "").strip()
    source_title = (spec.body_title or "").strip()
    if not raw_title:
        errors.append("公众号标题为空，阻断上传")
    title = raw_title
    title_trimmed = False
    if len(raw_title) > max_title_chars:
        if trim_title:
            title, title_trimmed = trim_wechat_title(raw_title, max_title_chars)
            warnings.append(
                f"标题超长（{len(raw_title)} > {max_title_chars} 字），已裁剪为：{title}"
            )
        else:
            errors.append(
                f"标题共 {len(raw_title)} 字，超过公众号后台 {max_title_chars} 字上限"
                f"（{raw_title}）；请精简标题或加 --trim-title"
            )

    _, order_label, core_title = parse_title_parts(title)
    if not order_label and sid and spec.seq:
        order_label = f"{sid}.{spec.seq:02d}"

    # 4. 作者与摘要
    clean_author = (author or "").strip()
    if len(clean_author) > max_author_chars:
        errors.append(
            f"作者字段 {clean_author!r} 共 {len(clean_author)} 字，超过 {max_author_chars} 字上限"
        )

    raw_digest = (result.lead or "").strip()
    if title_trimmed:
        raw_digest = f"{raw_title}。{raw_digest}" if raw_digest else raw_title
    digest = _truncate_text(raw_digest, max_digest_chars)

    # 5. 原文链接（用于阅读原文及台账/草稿箱对账主键）
    content_source_url = ""
    if spec.doc is not None and spec.doc.permalink and site_base:
        perm = spec.doc.permalink
        if not perm.startswith("/"):
            perm = "/" + perm
        content_source_url = site_base.rstrip("/") + perm
        if len(content_source_url.encode("utf-8")) > DEFAULT_MAX_SOURCE_URL_BYTES:
            errors.append(
                f"content_source_url 超过 {DEFAULT_MAX_SOURCE_URL_BYTES} 字节"
            )

    # 6. 正文 HTML 与正文图片检查
    body_html = (result.body_html or "").strip()
    if not body_html:
        errors.append("转换后的正文 HTML 为空")
    if _SCRIPT_RE.search(body_html):
        errors.append("正文 HTML 包含禁止的 <script> 标签")

    assets_dicts = [
        a.as_dict() if hasattr(a, "as_dict") else dict(a) for a in result.assets
    ]
    body_images: dict[str, PreparedImage] = {}
    for match in _IMG_SRC_RE.finditer(body_html):
        raw_src = match.group(3).strip()
        if raw_src.startswith(("http://", "https://")):
            errors.append(
                f"正文包含未下载的外链图片 {raw_src}（公众号会过滤非平台地址图片，请勿在 --offline 下上传）"
            )
            continue
        norm_rel = posixpath.normpath(raw_src.replace("\\", "/"))
        if norm_rel in body_images:
            continue
        if not norm_rel.startswith("assets/"):
            errors.append(f"正文图片路径异常：{raw_src!r}（预期位于 assets/）")
            continue
        img_abs = os.path.join(article_dir_abs, *norm_rel.split("/"))
        try:
            body_images[norm_rel] = prepare_body_image(img_abs)
        except ImagePrepareError as exc:
            errors.append(f"正文图片不合格（{raw_src}）：{exc}")

    # 粗略检查正文 UTF-8 字节量（替换微信 URL 后还会再复验一次）
    if len(body_html.encode("utf-8")) >= max_content_bytes:
        errors.append(
            f"正文 HTML 体积 {len(body_html.encode('utf-8'))} 字节，达到或超过微信 1 MB 限制"
        )

    # 7. 封面解析：--cover > front matter cover > 自动生成 900×383 封面卡
    cover: PreparedImage | None = None
    cover_source = ""
    try:
        if explicit_cover:
            cover = prepare_cover_image(explicit_cover)
            cover_source = f"cli:{explicit_cover}"
        else:
            fm_cover = _resolve_cover_file(
                repo_root, spec.source_abs, result.cover_hint
            )
            if fm_cover:
                cover = prepare_cover_image(fm_cover)
                cover_source = f"frontmatter:{result.cover_hint}"
            elif auto_cover:
                cover = generate_cover_card(
                    ctitle or "技术专栏",
                    order_label,
                    core_title or source_title or title,
                    series_title=stitle,
                    collection_id=cid or "",
                )
                cover_source = "auto:card"
            else:
                errors.append("缺少封面图：请通过 --cover 指定或开启自动封面")
    except ImagePrepareError as exc:
        errors.append(f"封面准备失败：{exc}")

    source_sha = file_sha256(spec.source_abs) if os.path.isfile(spec.source_abs) else ""
    content_sha = compute_content_sha256(
        title=title,
        author=clean_author,
        digest=digest,
        content_source_url=content_source_url,
        cover_sha256=cover.sha256 if cover else None,
        content_html=body_html,
        assets=assets_dicts,
    )

    return PreparedArticle(
        docs_rel=docs_rel,
        collection_id=cid,
        collection_title=ctitle,
        series_id=sid,
        series_title=stitle,
        order_label=order_label,
        source_title=source_title,
        title=title,
        author=clean_author,
        digest=digest,
        content_source_url=content_source_url,
        body_html=body_html,
        assets=assets_dicts,
        body_images=body_images,
        cover=cover,
        cover_source=cover_source,
        source_sha256=source_sha,
        content_sha256=content_sha,
        generator_version=generator_version,
        need_open_comment=int(bool(need_open_comment)),
        only_fans_can_comment=int(bool(only_fans_can_comment)),
        errors=errors,
        warnings=warnings,
    )


def materialize_wechat_article(
    prepared: PreparedArticle,
    uploader: ImageUploader,
    *,
    max_content_bytes: int = DEFAULT_MAX_CONTENT_BYTES,
) -> tuple[dict[str, Any], int]:
    """真正上传正文图与封面并组装微信 ``draft/add`` / ``draft/update`` 所需字典。

    返回 ``(article_dict, uploaded_body_image_count)``。落到微信前最后复验一遍：
    正文里不能残留任何本地图片路径、非预期地址或 ``<script>``，且体积小于 1 MB。
    """
    if not prepared.ok:
        raise ValueError(f"文章存在未解决的预检错误，禁止组装上传：{prepared.errors}")
    if prepared.cover is None:
        raise ValueError("缺少封面图，禁止组装上传")

    url_by_rel: dict[str, str] = {}
    for rel, img in sorted(prepared.body_images.items()):
        url_by_rel[rel] = uploader.upload_body(img)

    def _swap(match: re.Match[str]) -> str:
        prefix, quote, raw_src = match.group(1), match.group(2), match.group(3)
        norm = posixpath.normpath(raw_src.strip().replace("\\", "/"))
        wechat_url = url_by_rel.get(norm)
        if not wechat_url:
            raise ValueError(f"正文图片 {raw_src!r} 未映射到微信图片 URL")
        return f"{prefix}{quote}{wechat_url}{quote}"

    final_html = _IMG_SRC_RE.sub(_swap, prepared.body_html)

    # 发给微信前的最终闸门
    if _SCRIPT_RE.search(final_html):
        raise ValueError("最终正文包含禁止的 <script> 标签")
    allowed_urls = set(url_by_rel.values())
    for match in _IMG_SRC_RE.finditer(final_html):
        src = match.group(3).strip()
        if src not in allowed_urls:
            raise ValueError(f"最终正文残留未替换为微信 URL 的图片引用：{src!r}")
    final_bytes = len(final_html.encode("utf-8"))
    if final_bytes >= max_content_bytes:
        raise ValueError(
            f"最终正文 HTML 体积 {final_bytes} 字节，达到或超过微信 {max_content_bytes} 字节限制"
        )

    thumb_media_id = uploader.upload_cover(prepared.cover)
    article = {
        "article_type": "news",
        "title": prepared.title,
        "author": prepared.author,
        "digest": prepared.digest,
        "content": final_html,
        "content_source_url": prepared.content_source_url,
        "thumb_media_id": thumb_media_id,
        "need_open_comment": prepared.need_open_comment,
        "only_fans_can_comment": prepared.only_fans_can_comment,
    }
    return article, len(url_by_rel)
