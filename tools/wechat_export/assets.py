"""资源与链接的解析、仓库边界校验与拷贝（设计 §6.2）。

原则：

- 相对引用以**源 Markdown 所在目录**解析；百分号编码先解码；
  规范化后必须仍在 `docs/` 内且指向真实文件。
- 本地图片拷进发布包 `assets/`，以内容哈希命名——同名不同内容互不覆盖。
- 外链图片**下载进包**（公众号会过滤非平台地址的图）；下载失败交给调用方
  留可见占位，不静默丢图。
- 站内文章链接通过元数据 `source → permalink` 映射为 `--base-url` 下的
  绝对 HTTPS URL；映射不到的列为未解析链接。同一篇的几种写法
  （`<slug>/index.html`、目录写法、页面包里的 `./<兄弟>/`）按站点编译的
  同一条规则认（`sync-hexo.py` 的 `rewrite_links`）。
- 代码块里的链接和图片语法永远不被重写——本模块只吃 AST 节点，
  天然不进 code fence。
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import os
import posixpath
import re
import shutil
import urllib.error
import urllib.request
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


def link_source_candidates(docs_path):
    """一个链接路径可能指到的 docs/ 文件，按站点编译的认法依次给出。

    知识树按真实文件登记文章（页面包是 ``<slug>/index.md``），母稿里同一篇
    却常写成 ``<slug>/index.html``、目录写法 ``<slug>/`` 或省掉后缀的 ``<slug>``。
    """
    stem, base = posixpath.split(docs_path)
    if base in ("index.html", "index.htm"):
        return [f"{stem}/index.md", docs_path]
    if "." not in base:
        return [f"{docs_path}/index.md", f"{docs_path}.md"]
    return [docs_path]


def sibling_bundle_path(source_rel, raw_target):
    """页面包文章里的 ``./<slug>/`` 换一种读法：从上一级目录找。

    ``<系列>/<slug>/index.md`` 的发布地址是 ``<系列>/<slug>/``，作者常按这个
    目录想同系列的兄弟，写成 ``./<兄弟>/index.md``；按文件位置读会落到
    ``<slug>/<兄弟>/``，并不存在。站点编译（`sync-hexo.py` 的 `rewrite_links`）
    对这种写法往上一级重试一次，这里保持同一条规则。返回重试用的路径，
    无从重试返回 None。
    """
    parent = posixpath.dirname(posixpath.dirname(source_rel))
    target = unquote(raw_target).lstrip("./")
    if not parent or not target:
        return None
    retry = posixpath.normpath(posixpath.join(parent, target))
    if retry.startswith("..") or posixpath.isabs(retry):
        return None
    return retry


def content_hash(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


#: 下载一张外链图的超时与体量上限。
DOWNLOAD_TIMEOUT = 20
DOWNLOAD_LIMIT = 20 * 1024 * 1024
# 有些图床拒绝不像浏览器的请求。
_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)


def sniff_image_ext(data):
    """按文件头认图片格式 → 扩展名；认不出返回 None（不信任 Content-Type）。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith(b"BM"):
        return ".bmp"
    head = data[:512].lstrip()
    if head.startswith(b"<svg") or b"<svg" in head:
        return ".svg"
    return None


def fetch_image(url, timeout=DOWNLOAD_TIMEOUT):
    """取一张外链图 → (字节, 扩展名, 失败原因)；成功时失败原因为 None。

    支持 http(s) 与行内的 data: 地址。网络错误、超时、体量超限、内容不是图片
    都归到失败原因里，不抛异常。
    """
    if url.startswith("data:"):
        return _decode_data_url(url)
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = response.read(DOWNLOAD_LIMIT + 1)
    except urllib.error.HTTPError as error:
        return None, None, f"HTTP {error.code}"
    except (urllib.error.URLError, http.client.HTTPException, OSError,
            ValueError) as error:
        return None, None, str(getattr(error, "reason", error))[:200]
    if not data:
        return None, None, "空响应"
    if len(data) > DOWNLOAD_LIMIT:
        return None, None, f"超过 {DOWNLOAD_LIMIT // (1024 * 1024)} MB 上限"
    ext = sniff_image_ext(data)
    if ext is None:
        return None, None, "内容不是可识别的图片"
    return data, ext, None


def _decode_data_url(url):
    """行内的 data:image/...;base64,... → (字节, 扩展名, 失败原因)。"""
    # 解析器可能把 ; = + 这类字符百分号编码，base64 字母表里没有 %，解码无害。
    header, sep, payload = (unquote(part) for part in url.partition(","))
    if not sep or ";base64" not in header:
        return None, None, "不支持的 data: 地址"
    try:
        data = base64.b64decode(payload)
    except (ValueError, TypeError) as error:
        return None, None, f"data: 地址解码失败（{error}）"
    ext = sniff_image_ext(data)
    if ext is None:
        return None, None, "data: 地址里不是可识别的图片"
    return data, ext, None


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
            return self._reuse(source_rel, sha, kind)
        ext = os.path.splitext(abs_path)[1].lower() or ".bin"
        name = f"{sha[:16]}{ext}"
        if not self.dry_run:
            os.makedirs(self.dir_abs, exist_ok=True)
            shutil.copy2(abs_path, os.path.join(self.dir_abs, name))
        return self._record(source_rel, sha, f"assets/{name}",
                            os.path.getsize(abs_path), kind)

    def import_file(self, source_label, abs_path, kind):
        """把一份现成的文件放进包里（渲染出来的图表 PNG）；source_label 记进清单。"""
        with open(abs_path, "rb") as fh:
            data = fh.read()
        return self.import_bytes(source_label, data,
                                 os.path.splitext(abs_path)[1].lower(), kind)

    def import_bytes(self, source_label, data, ext, kind):
        """把内存里的一份数据放进包里（下载下来的外链图）。"""
        if source_label in self._by_source:
            return self._by_source[source_label].export_rel
        sha = hashlib.sha256(data).hexdigest()
        if sha in self._by_hash:
            return self._reuse(source_label, sha, kind)
        name = f"{sha[:16]}{ext}"
        if not self.dry_run:
            os.makedirs(self.dir_abs, exist_ok=True)
            with open(os.path.join(self.dir_abs, name), "wb") as fh:
                fh.write(data)
        return self._record(source_label, sha, f"assets/{name}", len(data), kind)

    def import_remote(self, url, timeout=DOWNLOAD_TIMEOUT):
        """下载一张外链图放进包里 → (包内相对路径 或 None, 失败原因 或 None)。

        公众号会过滤不是平台地址的图片，外链图必须先落到包里。失败不抛异常：
        调用方把它变成正文里的可见占位。
        """
        data, ext, error = fetch_image(url, timeout)
        if data is None:
            return None, error
        return self.import_bytes(url, data, ext, "external"), None

    def _reuse(self, source_label, sha, kind):
        """同内容不同源：登记一条新的来源映射，指向同一份导出文件。"""
        record = self._by_hash[sha]
        record_dup = record.__class__(
            source_rel=source_label, export_rel=record.export_rel,
            sha256=sha, bytes=record.bytes, kind=kind)
        self.records.append(record_dup)
        self._by_source[source_label] = record_dup
        return record.export_rel

    def _record(self, source_label, sha, rel_export, size, kind):
        from .model import AssetRecord

        record = AssetRecord(source_rel=source_label, export_rel=rel_export,
                             sha256=sha, bytes=size, kind=kind)
        self.records.append(record)
        self._by_source[source_label] = record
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
        target, reason = self._find_relative_doc(url)
        if target is None:
            self.note_unresolved(raw_url, reason)
            return (None, True, anchor)
        if not self.base_url:
            return (None, True, anchor)
        return (self.base_url + self._rooted(target.permalink) + anchor, True, anchor)

    def relative_doc(self, url):
        """相对路径（不含锚点）所指的知识树文章；解析不到返回 None。

        链接改写与锚点核对都走这一条解析，不会各认一个目标。
        """
        return self._find_relative_doc(url)[0]

    def _find_relative_doc(self, url):
        """→ (目标文章 或 None, 解析不到的原因)；文章不在知识树里时两者皆 None。"""
        if self.current_doc is None:
            return None, None
        docs_rel, _abs, _err = resolve_relative(
            self.repo_root, self.current_doc.docs_rel, url)
        if _err == "traversal":
            return None, "越出 docs/"
        target = self._tree_lookup(docs_rel)
        if target is None:
            sibling = sibling_bundle_path(self.current_doc.docs_rel, url)
            if sibling is not None:
                target = self._tree_lookup(sibling)
        if target is None:
            return None, "目标不在知识树（可能未发布或非文章）"
        return target, None

    def _tree_lookup(self, docs_path):
        """链接路径的每种写法各查一次知识树，命中即返回那篇文章。"""
        for cand in link_source_candidates(docs_path):
            doc = self.tree.docs_by_source.get(cand)
            if doc is not None:
                return doc
        return None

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
