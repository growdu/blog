"""资源与链接的解析、仓库边界校验与拷贝（设计 §6.2）。

原则：

- 相对引用以**源 Markdown 所在目录**解析；百分号编码先解码；
  规范化后必须仍在 `docs/` 内且指向真实文件。
- 本地图片拷进发布包 `assets/`，以内容哈希命名——同名不同内容互不覆盖。
- 外链图片**不自动下载**，只登记并提醒人工确认版权与可用性。
- 站内文章链接通过元数据 `source → permalink` 映射为 `--base-url` 下的
  绝对 HTTPS URL；映射不到的列为未解析链接。
- 代码块里的链接和图片语法永远不被重写——本模块只吃 AST 节点，
  天然不进 code fence。
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import re
from urllib.parse import unquote

# 锚点比对用的归一化：站点把标题变成 id 时会转小写、标点变连字符并加
# 章节号前缀；这里剥掉连字符/下划线/空白后比对「文字部分」，能抓住
# 「标题改名导致锚失效」这类主要错误，不复制站点编号算法。
_ANCHOR_STRIP_RE = re.compile(r"[\s\-_—–·:：,，。.()（）「」《》\"'`*]+")

IMG_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".bmp", ".ico"})


def normalize_anchor(text):
    return _ANCHOR_STRIP_RE.sub("", text).lower()


def resolve_relative(repo_root, source_rel, raw_target):
    """把母稿里的相对目标解析为 (docs_rel 或 None, 绝对路径 或 None, 错误码)。

    错误码：None=成功；"traversal"=越出 docs/；"missing"=文件不存在。
    source_rel 是源文件的 docs/-relative POSIX 路径。
    """
    decoded = unquote(raw_target)
    base_dir = posixpath.dirname(source_rel)
    joined = posixpath.normpath(posixpath.join(base_dir, decoded))
    if joined.startswith("..") or posixpath.isabs(joined):
        return None, None, "traversal"
    abs_path = os.path.normpath(os.path.join(repo_root, "docs", *joined.split("/")))
    if os.path.isfile(abs_path):
        return joined, abs_path, None
    return joined, abs_path, "missing"


def content_hash(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


class AssetStore:
    """发布包的 assets/ 目录。按内容哈希命名，同内容去重、异内容并存。

    dry_run=True 用于 --check：统计与登记照常，但不写任何文件。
    """

    def __init__(self, article_dir_abs, dry_run=False):
        self.dir_abs = article_dir_abs
        self.dry_run = dry_run
        self.records = []  # AssetRecord
        self._by_source = {}
        self._by_hash = {}

    def import_local(self, source_rel, abs_path, kind="local"):
        """把仓库内文件拷进包里；返回包内相对路径（POSIX）。"""
        if source_rel in self._by_source:
            return self._by_source[source_rel].export_rel
        sha = content_hash(abs_path)
        if sha in self._by_hash:
            record = self._by_hash[sha]
            # 同内容不同源：登记源路径映射，指向同一份导出文件。
            record_dup = record.__class__(
                source_rel=source_rel, export_rel=record.export_rel,
                sha256=sha, bytes=record.bytes, kind=kind)
            self.records.append(record_dup)
            self._by_source[source_rel] = record_dup
            return record.export_rel
        ext = os.path.splitext(abs_path)[1].lower() or ".bin"
        name = f"{sha[:16]}{ext}"
        rel_export = f"assets/{name}"
        size = os.path.getsize(abs_path)
        if not self.dry_run:
            import shutil

            os.makedirs(self.dir_abs, exist_ok=True)
            shutil.copy2(abs_path, os.path.join(self.dir_abs, name))
        from .model import AssetRecord

        record = AssetRecord(source_rel=source_rel, export_rel=rel_export,
                             sha256=sha, bytes=size, kind=kind)
        self.records.append(record)
        self._by_source[source_rel] = record
        self._by_hash[sha] = record
        return rel_export

    def as_dicts(self):
        return [r.as_dict() for r in self.records]


class LinkRewriter:
    """站内链接 → 绝对 HTTPS URL 的映射器。

    base_url 形如 ``https://growdu.cn``（无尾斜杠）。permalink 来自知识树，
    站点根挂载点（`root:`，GitHub Pages 镜像是 /blog）由 site_root 处理。
    """

    def __init__(self, repo_root, base_url, tree, current_doc):
        self.repo_root = repo_root
        self.base_url = base_url.rstrip("/")
        self.tree = tree
        self.current_doc = current_doc
        # root-absolute 的站点路径要带挂载点（复用 site_root 的读取逻辑）。
        import sys

        tools_dir = os.path.join(repo_root, "tools")
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        import site_root as site_root_mod

        self._root = site_root_mod.site_root(
            os.path.join(repo_root, "_config.yml"))
        self._unresolved = []  # [(raw_url, reason)]

    @property
    def unresolved(self):
        return list(self._unresolved)

    def note_unresolved(self, raw, reason):
        self._unresolved.append((raw, reason))

    def map_url(self, raw_url):
        """返回 (final_url 或 None, is_internal, anchor)。None=不改写。

        不抛异常；映射失败由调用方按 url 记 LINK_UNRESOLVED。
        """
        url = raw_url.strip()
        anchor = ""
        for i, ch in enumerate(url):
            if ch in "#?":
                anchor = url[i:]
                url = url[:i]
                break
        if not url or url.startswith(("http://", "https://", "mailto:", "tel:", "data:")):
            return (raw_url, False, "")
        if url.startswith("//"):
            return (raw_url, False, "")
        if url.startswith("#"):
            # 纯锚点：指向本文。公众号不支持页内锚点，改指向已发布 URL。
            if self.current_doc is not None and self.base_url:
                return (self.base_url + self._rooted(self.current_doc.permalink) + anchor,
                        True, anchor)
            return (None, True, anchor)
        if url.startswith("/"):
            if not self.base_url:
                return (None, True, anchor)
            return (self.base_url + self._rooted(url) + anchor, True, anchor)
        # 相对链接：解析到 docs/ 内文件后查元数据 permalink。
        if self.current_doc is None:
            return (None, True, anchor)
        docs_rel, _abs, err = resolve_relative(
            self.repo_root, self.current_doc.docs_rel, url)
        if err == "traversal":
            self.note_unresolved(raw_url, "越出 docs/")
            return (None, True, anchor)
        target = self.tree.docs_by_source.get(docs_rel) if docs_rel else None
        if target is None and docs_rel:
            # index.md / .html 后缀归一：链接常写 <slug>/index.html。
            stem = docs_rel
            for suffix in ("index.md", "index.html", "index.htm"):
                if stem.endswith(suffix):
                    cand = stem[: -len(suffix)]
                    target = self.tree.docs_by_source.get(cand)
                    if target is not None:
                        docs_rel = cand
                    break
        if target is None:
            self.note_unresolved(raw_url, "目标不在知识树（可能未发布或非文章）")
            return (None, True, anchor)
        if err == "missing" and target is not None:
            # 元数据里有，文件却没了——元数据校验阶段已报 META_SOURCE_MISSING。
            pass
        if not self.base_url:
            return (None, True, anchor)
        return (self.base_url + self._rooted(target.permalink) + anchor, True, anchor)

    def _rooted(self, path):
        if not path.startswith("/"):
            path = "/" + path
        if not self._root:
            return path
        return self._root + path


def anchor_target_heading(anchor, target_source_abs):
    """校验锚点能否对上目标文件的某个标题。返回 True/False/None（无锚）。"""
    if not anchor or not anchor.startswith("#") or not target_source_abs \
            or not os.path.isfile(target_source_abs):
        return None
    want = normalize_anchor(anchor[1:])
    if not want:
        return None
    import io

    with io.open(target_source_abs, encoding="utf-8") as fh:
        text = fh.read()
    want_core = want
    # 站点 id 带章节号前缀（如 1-2-标题），剥掉开头的编号段再比对。
    want_core = re.sub(r"^\d+-", "", want)
    for m in re.finditer(r"^#{1,6}\s+(.+)$", text, re.MULTILINE):
        head = m.group(1).strip()
        norm = normalize_anchor(head)
        if norm == want or norm == want_core or norm.endswith(want_core) \
                or want.endswith(norm):
            return True
    return False
