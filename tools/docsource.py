"""`docs/` 母稿的纯函数解析工具 —— sync-hexo 与 wechat_export 共用。

为什么要有这个模块
------------------
`tools/sync-hexo.py` 是整条博客发布链的地基，它里面沉淀了几段被反复
验证过的解析逻辑（front matter 切分、标题提取、工程目录排除）。
`tools/wechat_export/`（公众号导出器）需要**同一套规则**——两边规则
一旦分叉，「博客上是对的、公众号上是错的」这种事就再也查不清了。

所以把这几段**没有副作用**的纯函数抽到这里：sync-hexo 继续用（import），
公众号导出器也用（import），谁都不许复制一份自己改。

边界：本模块只放**纯函数**——读字符串、返回字符串/布尔值，不读文件、
不碰网络、不写任何目录。需要加载 JSON 表的逻辑留在各自工具里。
"""

from __future__ import annotations

import os
import re
from html.parser import HTMLParser
from typing import TypeGuard

# 内部工程目录（sync-hexo §4.3 的路径排除规则）：路径中任意一级目录名命中
# 即排除，大小写不敏感。
#
# **只排除目录，不排除任何文件名**——初版排除 README.md，实测误伤过
# 几个目录下的内容资产。
#
# 这条规则是**防回归守卫**，不是修复手段：真正的解法是「想清楚哪些内容该
# 发布，然后让发布路径与工程路径物理分离」。它防的是「将来有人在 docs/ 下
# 建了 tests/、pipeline/ 这类工程目录，构建期把它们当成文章发布」。
EXCLUDED_DIR_NAMES = frozenset(
    {
        "tests",
        "test",
        "fixtures",
        "plans",
        "pipeline",
        "build",
        "out",
        "_staging",
        "frames",
    }
)


def is_excluded_dir(name):
    """Whether a directory name is an internal engineering directory (§4.3)."""
    return name.lower() in EXCLUDED_DIR_NAMES


def prune_excluded_dirs(dirs):
    """Drop excluded directories from an ``os.walk`` ``dirs`` list, in place.

    剪掉目录（而不是跳过文件）是对的：被排除的目录**整棵**不进产物——
    文章、分类、图都不进。
    """
    dirs[:] = [d for d in dirs if not is_excluded_dir(d)]
    return dirs


def extract_title(content):
    m = re.search(r"^#\s+(.+)$", content, re.MULTILINE)
    return m.group(1).strip() if m else None


def fallback_title(filepath):
    base = os.path.splitext(os.path.basename(filepath))[0]
    if base == "index":
        return os.path.basename(os.path.dirname(filepath))
    return base


def split_fm(content):
    """Return (fm_text, body). fm_text=None if no front matter."""
    m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n", content, re.DOTALL)
    if m:
        return m.group(1), content[m.end() :]
    m = re.match(r"^---\r?\n---\r?\n", content)
    if m:
        return "", content[m.end() :]
    return None, content


def has_fm_title(fm) -> TypeGuard[str]:
    """front matter 里有没有 title 字段。

    **是 TypeGuard**：调用方写 `if has_fm_title(fm):` 之后，类型检查器
    就知道 fm 不是 None——否则紧接着的 re.search 得自己再判一遍 None。
    """
    return fm is not None and bool(re.search(r"^title\s*:", fm, re.MULTILINE))


def front_matter_title(text):
    """Read the ``title`` out of a front matter block.

    **为什么不能按第一个引号切**：生成出来的 front matter 是
    ``title: "AI 能\\"创造\\"吗？"``——里面的引号被 YAML 转义过。
    按 ``[^"']+`` 取值会在**第一个**引号处停下，10 篇文章的标题在 404 页
    的索引里只剩「AI 能\\」，搜这些文章搜不到。

    三种写法都要认：双引号串（带转义）、单引号串（``''`` 是转义的单引号）、
    裸标量（引号只算正文的一部分）。
    """
    m = re.search(r"^title:[ \t]*(.*)$", text, re.M)
    if not m:
        return None
    value = m.group(1).strip()
    if not value:
        return None
    if value[0] == '"':
        # 双引号串：走到**没有被转义**的那个收尾引号为止。
        out = []
        i = 1
        while i < len(value):
            ch = value[i]
            if ch == "\\" and i + 1 < len(value):
                out.append(value[i + 1])
                i += 2
                continue
            if ch == '"':
                break
            out.append(ch)
            i += 1
        return "".join(out).strip()
    if value[0] == "'":
        end = value.find("'", 1)
        while end != -1 and value[end + 1 : end + 2] == "'":
            end = value.find("'", end + 2)
        return (value[1:end] if end != -1 else value[1:]).replace("''", "'").strip()
    # 裸标量：` #` 之后是 YAML 注释，不算标题的一部分。
    return re.split(r"\s+#", value, maxsplit=1)[0].strip()


def html_description(text: str) -> str:
    """Read the first description in an HTML article's head, regardless of attribute order."""
    class DescriptionParser(HTMLParser):
        description = ""
        done = False

        def handle_endtag(self, tag):
            if tag == "head":
                self.done = True

        def handle_starttag(self, tag, attrs):
            if tag == "body":
                self.done = True
            if tag == "meta" and not self.done:
                meta = dict(attrs)
                if (meta.get("name") or "").lower() == "description":
                    self.description = " ".join((meta.get("content") or "").split())
                    self.done = True

    parser = DescriptionParser()
    parser.feed(text)
    parser.close()
    return parser.description
