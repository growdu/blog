#!/usr/bin/env python3
"""查站内链接断没断。

仓库里原来有两个查链接的工具，都不管用：

- `tools/check-built-links.py` 只看 gaokao 一段（`:60 gaokao_pages()` 只收
  `/life/gaokao` 的页面，`:57 LINK_RE` 只匹配 gaokao 链接），**也不查图片**；
- `tools/check-mermaid.py` 只管图渲染。

全站有 1000 多条站内链接，迁移目录一搬就可能断几百条 —— 没有这把尺子，
迁移就是闭着眼睛走。这个工具补上这块。

查两件事：

1. **母稿侧**：`docs/**/*.md` 里每条相对链接，按 `sync-hexo.py` 的
   `_resolve_link_target()` 同一套规则解析，解析不到就报出来（附「往上一级
   目录再试一次」的兄弟兜底 —— 那是作者写 `./x/` 想指同级 bundle 时的常见笔误，
   编译期会自愈，所以自愈过的**不算断**）。
   **代码块不算链接**：围栏代码块与行内代码里的 markdown 不会被渲染成
   `<a>`，扫它们只会报假阳性（见 `blank_code()`）。
2. **产物侧**：`public/**/*.html` 里所有站内 `href`，看它指向的页面在
   `public/` 里到底存不存在（死链）。断链再分两堆：**母稿里还在用**的
   （要修的缺陷）与**母稿里已无出处**的（产物多半是上一版，见
   `classify_broken()`）。

用法：

```bash
python3 tools/check-internal-links.py                 # 查两边
python3 tools/check-internal-links.py --docs-only
python3 tools/check-internal-links.py --json /tmp/links.json
```

退出码：有断链 → 1；没有 → 0。
"""

import argparse
import json
import os
import re
import sys
from urllib.parse import unquote

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCS = os.path.join(REPO, "docs")
PUBLIC = os.path.join(REPO, "public")

# 普通 markdown 链接（不含图片，图片是 ![]()）
LINK_RE = re.compile(r"(?<!!)\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
# 产物侧的站内 href
HREF_RE = re.compile(r'href="([^"]+)"')
# 素材侧的站内 src
SRC_RE = re.compile(r'src="([^"]+)"')

IMG_EXT = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".bmp", ".ico")

EXTERNAL_SCHEMES = (
    "http://", "https://", "data:", "mailto:", "tel:", "ftp://",
    "javascript:", "about:", "//", "#",
)

#: 围栏代码块的起止标记（``` 或 ~~~）。
FENCE_MARKERS = ("```", "~~~")

#: 母稿链接键的缓存（扫一遍母稿要读 800 多个文件，别重复扫）。
_DOCS_LINK_KEYS = None


def is_external(target: str) -> bool:
    return target.startswith(EXTERNAL_SCHEMES)


def decode(target: str) -> str:
    """URL 解码 —— 站上的链接里中文是 %XX 编码的，磁盘上的文件名不是。"""
    return unquote(target)


def _bundle_index(abs_dir: str):
    """目录型 bundle 里那个「首页」文件。"""
    for ext in ("index.md", "index.html", "index.htm", "_index.md"):
        p = os.path.join(abs_dir, ext)
        if os.path.isfile(p):
            return p
    return None


def resolves(abs_target: str) -> bool:
    """这个绝对路径能不能落到一个真实文件上。

    规则与 `sync-hexo.py:_resolve_link_target()` 对齐 —— 那边能解析出
    permalink，这边就判定「不是断链」。
    """
    basename = os.path.basename(abs_target)
    if basename in ("index.md", "index.html", "index.htm"):
        bundle_dir = os.path.dirname(abs_target)
        if os.path.isdir(bundle_dir):
            return _bundle_index(bundle_dir) is not None
    if os.path.isdir(abs_target):
        return _bundle_index(abs_target) is not None
    if os.path.isfile(abs_target):
        return True
    for ext in (".md", ".html", ".htm"):
        if os.path.isfile(abs_target + ext):
            return True
    return False


def blank_code(body: str) -> str:
    """把代码块与行内代码抹成空白，**行数不变**。

    为什么要有这一步：代码块里的 markdown **不会**被渲染成链接 ——
    `f'![]({image_url})'`（pandoc 过滤器那篇）、`[$Partition.[x](order_date) = 3]`
    （SQL Server 执行计划那篇）、`DatumGetPointer(...)`（syscache 那篇）都是
    代码，不是链接。以前这把尺子把代码当链接扫，于是每次都报三条**假阳性**，
    真断链反倒被淹在里面。

    抹成空白而不是删掉 —— 行号要对得上，报错时指得出是哪一行。
    """
    out = []
    fence = None
    for line in body.split("\n"):
        stripped = line.lstrip()
        if fence is None:
            opened = next((m for m in FENCE_MARKERS if stripped.startswith(m)), None)
            if opened is not None:
                fence = opened
                out.append("")
                continue
            # 行内代码：`xxx` 换成等长空白（同一行内，不影响行号）
            out.append(re.sub(r"`[^`]*`", lambda m: " " * len(m.group(0)), line))
        else:
            out.append("")
            if stripped.startswith(fence):
                fence = None
    return "\n".join(out)


def _candidate_targets(post_dir: str, raw: str):
    """一条相对链接可能落到哪几个绝对路径上（按优先级）。

    与 `rewrite_links()` 的 `repl()` 同序：先按原样解析，再试「往上一级
    目录找同级 bundle」的自愈兜底。
    """
    out = []
    candidate = os.path.normpath(os.path.join(post_dir, raw))
    if not candidate.startswith("..") and not os.path.isabs(candidate):
        out.append(candidate)
    cleaned = raw.lstrip("./")
    if post_dir:
        parent_dir = os.path.dirname(post_dir)
        if parent_dir and not parent_dir.startswith(".."):
            sibling = os.path.normpath(os.path.join(parent_dir, cleaned))
            if not sibling.startswith(".."):
                out.append(sibling)
    return out


def check_docs():
    """母稿侧：相对链接解析不到目标就是断链。"""
    broken = []
    total = 0
    external = 0
    for root, dirs, files in os.walk(DOCS):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in sorted(files):
            if not name.endswith(".md"):
                continue
            path = os.path.join(root, name)
            rel = os.path.relpath(path, DOCS)
            text = open(path, encoding="utf-8", errors="replace").read()
            body = re.sub(r"^---\n[\s\S]*?\n---\n", "", text)
            # 代码块里的 markdown 不是链接 —— 抹掉再扫（行数不变）。
            body = blank_code(body)
            post_dir = os.path.dirname(rel)
            for m in LINK_RE.finditer(body):
                raw = m.group(2)
                if is_external(raw):
                    external += 1
                    continue
                total += 1
                if raw.startswith("/"):
                    # 根绝对路径：编译期只会加挂载点，不校验存在性
                    continue
                target = decode(raw.split("#", 1)[0].split("?", 1)[0])
                if not target:
                    continue
                if not resolves(os.path.join(DOCS, target)):
                    # 试一次编译期的自愈兜底
                    if any(resolves(os.path.join(DOCS, c))
                           for c in _candidate_targets(post_dir, target)):
                        continue
                    broken.append({
                        "source": rel,
                        "target": raw,
                        "line": body[: m.start()].count("\n") + 1,
                    })
    return {"total": total, "external": external, "broken": broken}


def _link_key(raw: str) -> str:
    """一条链接的「末两段」键 —— 用来把产物里的地址和母稿里的写法对上。

    产物里是绝对地址（`/learning/dataplane/_index/`），母稿里是相对路径
    （`../../../dataplane/_index.md`）—— 中间段数对不上，只有末两段是稳的
    （阶段 + 文件名）。`index.md` 在产物里不出现（目录 URL 自带），要去掉。
    """
    target = decode(raw.split("#", 1)[0].split("?", 1)[0]).strip()
    if not target:
        return ""
    target = target.rstrip("/")
    if target.endswith(".md"):
        target = target[:-3]
    segs = [s for s in target.split("/") if s and s not in (".", "..")]
    if not segs:
        return ""
    if segs[-1] == "index":
        segs.pop()
    if not segs:
        return ""
    return "/".join(segs[-2:])


def _docs_link_key(raw: str, post_dir: str) -> str:
    """母稿里一条链接的键 —— 尽量按**解析后的文档路径**算，段数才和产物对得上。

    解析得出来就用解析结果（`source-tracks/llm-dev/L1-.../local-dev-setup/index.md`
    → 键 `L1-.../local-dev-setup`）；解析不出来（目标压根不存在）就退回
    原始写法（`../不存在的页面.md` → 键 `不存在的页面`）。
    """
    target = decode(raw.split("#", 1)[0].split("?", 1)[0]).strip()
    if not target:
        return ""
    if not target.startswith("/"):
        candidate = os.path.normpath(os.path.join(DOCS, post_dir, target))
        if candidate.startswith(DOCS) and os.path.isfile(candidate):
            rel = os.path.relpath(candidate, DOCS).replace(os.sep, "/")
            segs = rel.split("/")
            if segs[-1].endswith(".md"):
                segs[-1] = segs[-1][:-3]
            if segs[-1] == "index":
                segs.pop()
            if segs:
                return "/".join(segs[-2:])
    return _link_key(raw)


def _docs_link_keys():
    """母稿里所有链接目标的键 —— 判断「产物里这条链接是不是当前母稿还在用的」的依据。

    扫的就是母稿**当前**的写法（不是 source/ 里的编译结果），所以母稿改了、
    产物没重跑这件事，尺子看得出来。

    按**末段**建索引：键匹配是段后缀匹配，末段必然相同。
    """
    global _DOCS_LINK_KEYS
    if _DOCS_LINK_KEYS is not None:
        return _DOCS_LINK_KEYS
    index = {}
    for root, dirs, files in os.walk(DOCS):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in sorted(files):
            if not name.endswith(".md"):
                continue
            # `_index.md` 不发布成页面（它只用来往下推分类链），它里面的链接
            # 不会出现在产物里 —— 拿它当依据会把「产物过期」判错。
            if name.startswith("_"):
                continue
            path = os.path.join(root, name)
            text = open(path, encoding="utf-8", errors="replace").read()
            body = blank_code(re.sub(r"^---\n[\s\S]*?\n---\n", "", text))
            post_dir = os.path.dirname(os.path.relpath(path, DOCS))
            for m in LINK_RE.finditer(body):
                raw = m.group(2)
                if is_external(raw):
                    continue
                key = _docs_link_key(raw, post_dir)
                if key:
                    index.setdefault(key.split("/")[-1], set()).add(key)
    _DOCS_LINK_KEYS = index
    return index


def _key_matches(key: str, candidates) -> bool:
    """这个键是不是在候选键里。

    段后缀匹配：母稿里写的是相对路径（段数少），产物里是绝对地址
    （前面多出日期、赛道几段）。末两段通常就对得上，只剩一段时
    （文件名直接挂在目录下的那种）靠后缀匹配兜住。
    """
    if not key:
        return False
    segs = key.split("/")
    for candidate in candidates:
        csegs = candidate.split("/")
        if len(segs) <= len(csegs):
            if csegs[-len(segs):] == segs:
                return True
        elif segs[-len(csegs):] == csegs:
            return True
    return False


def classify_broken(broken, known_index):
    """把产物侧的断链分成两堆。

    - **真断链**：当前母稿里还在用这个目标 —— 母稿写的那个地址在产物里
      落不到页面上。这是要修的缺陷（例如母稿链到 `_index.md`，而 `_index.md`
      根本不发布，产物里就是 404）。
    - **疑似上一版产物**：当前母稿里**找不到出处** —— 母稿早就改掉了，
      产物还是旧的。2026-12-04 吃过这个亏：docs 里的死链已经修好，
      本机没跑 `npm run sync` + `npm run build`，尺子把陈年老账当现行缺陷报了。

    判据是**内容**不是时间戳 —— 文件被 `touch` 过、内容没变，不该算过期。
    """
    genuine, stale = [], []
    for item in broken:
        key = _link_key(item.get("url") or item.get("target", ""))
        candidates = known_index.get(key.split("/")[-1], ()) if key else ()
        if _key_matches(key, candidates):
            genuine.append(item)
        else:
            stale.append(item)
    return genuine, stale


def _public_pages():
    """产物里存在哪些页面（URL 形式，无扩展名、带尾斜杠）。"""
    pages = set()
    if not os.path.isdir(PUBLIC):
        return pages
    for root, dirs, files in os.walk(PUBLIC):
        for name in files:
            if name == "index.html":
                rel = os.path.relpath(os.path.join(root, name), PUBLIC)
                url = "/" + rel[:-len("index.html")].replace(os.sep, "/")
                pages.add(url)
                pages.add(decode(url))
    return pages


def check_public():
    """产物侧：href 指向的页面在 public/ 里存不存在。"""
    pages = _public_pages()
    if not pages:
        return {"total": 0, "broken": [], "stale_links": [], "stale": False}
    broken = []
    total = 0
    for root, dirs, files in os.walk(PUBLIC):
        for name in sorted(files):
            if not name.endswith(".html"):
                continue
            path = os.path.join(root, name)
            rel = os.path.relpath(path, PUBLIC).replace(os.sep, "/")
            text = open(path, encoding="utf-8", errors="replace").read()
            for m in HREF_RE.finditer(text):
                href = m.group(1)
                if is_external(href) or href.startswith("#"):
                    continue
                # 内联 JS 里的字符串拼接不是链接（' + esc(p.url) + '）
                if not re.match(r"^/[\w\-./%~]*$", href) and not re.match(
                        r"^[\w\-./%~]+\.html?$", href):
                    continue
                total += 1
                url = decode(href.split("#")[0].split("?")[0])
                if not url.startswith("/"):
                    base = "/" + os.path.dirname(rel) + "/"
                    url = os.path.normpath(base + url)
                    if not url.startswith("/"):
                        url = "/" + url
                if url.endswith("/index.html"):
                    url = url[: -len("index.html")]
                if url == "/index.html":
                    url = "/"
                if url in pages or (url.rstrip("/") + "/") in pages:
                    continue
                # 静态资源（.css/.js/.png/…）不查
                if os.path.splitext(url)[1].lower() in (
                        ".css", ".js", ".png", ".jpg", ".jpeg", ".gif", ".svg",
                        ".webp", ".ico", ".json", ".xml", ".txt", ".mp3", ".mp4",
                        ".woff", ".woff2", ".ttf"):
                    continue
                broken.append({
                    "source": rel,
                    "target": href,
                    "url": url,
                })
    # 断链分两堆：母稿里还在用的（要修）与母稿里已无出处的（产物多半是上一版）。
    genuine, stale_links = classify_broken(broken, _docs_link_keys())
    return {
        "total": total,
        "broken": genuine,
        "stale_links": stale_links,
        "stale": bool(stale_links),
    }


def main():
    ap = argparse.ArgumentParser(description="查站内链接断没断")
    ap.add_argument("--docs-only", action="store_true", help="只查母稿侧")
    ap.add_argument("--public-only", action="store_true", help="只查产物侧")
    ap.add_argument("--json", help="把结果写成 JSON")
    ap.add_argument("--max", type=int, default=40, help="每侧最多列出多少条")
    args = ap.parse_args()

    result = {}
    if not args.public_only:
        docs = check_docs()
        result["docs"] = docs
        print(f"母稿侧：站内相对链接 {docs['total']} 条（外链 {docs['external']} 条不计），"
              f"断链 {len(docs['broken'])} 条")
        for item in docs["broken"][: args.max]:
            print(f"  {item['source']}:{item['line']}  ->  {item['target']}")
        if len(docs["broken"]) > args.max:
            print(f"  …… 还有 {len(docs['broken']) - args.max} 条")

    if not args.docs_only:
        pub = check_public()
        result["public"] = pub
        stale_links = pub.get("stale_links") or []
        print(f"产物侧：站内 href {pub['total']} 条，"
              f"断链 {len(pub['broken']) + len(stale_links)} 条")
        for item in pub["broken"][: args.max]:
            print(f"  {item['source']}  ->  {item['target']}  ({item['url']})")
        if len(pub["broken"]) > args.max:
            print(f"  …… 还有 {len(pub['broken']) - args.max} 条")
        if stale_links:
            print(f"  ⚠ 其中 {len(stale_links)} 条在当前母稿里**找不到出处** —— "
                  "产物多半是**上一版**。先跑 `npm run sync && npm run build` 再看这批。")
            for item in stale_links[: args.max]:
                print(f"    {item['source']}  ->  {item['target']}  ({item['url']})")
            if len(stale_links) > args.max:
                print(f"    …… 还有 {len(stale_links) - args.max} 条")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=2)
        print(f"结果写到 {args.json}")

    # 疑似上一版的那些也计入退出码 —— 它们在当前产物里确实是断链，
    # CI 里产物总是新构建的，那就不可能属于「上一版」，报出来是对的。
    broken_total = sum(
        len(v.get("broken", [])) + len(v.get("stale_links", []))
        for v in result.values()
    )
    return 1 if broken_total else 0


if __name__ == "__main__":
    sys.exit(main())
