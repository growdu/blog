"""字数统计与分篇建议（设计 §7）。

计数口径（§7.1）：对**转换后的 AST** 数可见字符——文本节点按 Unicode
code point 计数；排版空白默认不计（`count_whitespace` 可开）；计标点、
数字、代码、表格内容、图注；图片按张数单独统计，不折算字符。文章
标题单独统计（`count_title` 决定是否并入正文预算）。

限额判定：

    target_chars = floor(max_chars * target_ratio)
    warning: count > target_chars
    error:   count > max_chars

没有可信 max_chars 时只给 count 和 `limit_status: "unknown"` —— 不拿
传闻中的固定数字冒充平台事实（方案 §5）。

分篇（§7.2）只出**建议**：候选边界仅限顶层 H2/H3 章节之间，章节是
原子块贪心装入预算；单章超预算标记「需人工细分」，绝不从段落中间切。
"""

from __future__ import annotations

import re

from .model import CountStats, SplitPart

# CJK 统一表意文字 + 扩展A/兼容 + 全角标点 + 常用中文标点
# （报告里「中文字符数」的统计口径）。
_CJK_RE = re.compile("[⺀-⻿　-〿㐀-䶿一-鿿豈-﫿！-｠—‘’“”…]")

_WHITESPACE_RE = re.compile(r"\s+")


def _text_chars(text, count_whitespace):
    if not count_whitespace:
        text = _WHITESPACE_RE.sub("", text)
    return text


def _walk_text(tokens, count_whitespace):
    """yield 所有可见文本片段（图片不计字符；代码块原样计入）。"""
    for token in tokens:
        ttype = token["type"]
        if ttype == "image":
            continue
        if ttype in ("text", "codespan", "block_code", "html_block", "inline_html"):
            yield token.get("raw") or ""
            continue
        for child in token.get("children") or []:
            yield from _walk_text([child], count_whitespace)


def count(tokens, title="", count_whitespace=False, count_title=False):
    """对 AST 统计可见字符、中文字符、代码行数、表格数、图片数。"""
    stats = CountStats(count_whitespace=count_whitespace, count_title=count_title)
    visible = 0
    chinese = 0
    code_lines = 0

    def absorb(text):
        nonlocal visible, chinese
        text = _text_chars(text, count_whitespace)
        visible += len(text)
        chinese += len(_CJK_RE.findall(text))

    for token in tokens:
        _absorb(token, absorb)
        if token["type"] == "table":
            stats.tables += 1
        elif token["type"] == "block_code":
            raw = token.get("raw") or ""
            code_lines += raw.count("\n") + (0 if raw.endswith("\n") else 1)

    stats.images = sum(1 for _ in _iter_images(tokens))
    stats.code_lines = code_lines
    stats.visible_chars = visible
    stats.chinese_chars = chinese

    title_text = _text_chars(title, False)
    stats.title_chars = len(title_text)
    if count_title:
        stats.visible_chars += stats.title_chars
    return stats


def _absorb(token, absorb):
    ttype = token["type"]
    if ttype == "image":
        return
    if ttype in ("text", "codespan", "block_code", "html_block", "inline_html"):
        absorb(token.get("raw") or "")
        return
    for child in token.get("children") or []:
        if isinstance(child, dict):
            _absorb(child, absorb)


def _iter_images(tokens):
    for token in tokens:
        if token["type"] == "image":
            yield token
        for child in token.get("children") or []:
            if isinstance(child, dict):
                yield from _iter_images([child])


def limit_status(count_value, max_chars, target_ratio):
    """unknown | ok | warning | error（§7.1 的判定式）。"""
    if not max_chars:
        return "unknown"
    if count_value > max_chars:
        return "error"
    if count_value > int(max_chars * target_ratio):
        return "warning"
    return "ok"


def html_bytes_status(n_bytes, hard_limit, warn_at):
    """粘贴正文 HTML 字节量的判定：ok | warning | error。

    口径是**技术实测**（约 10MB 粘贴硬限，无官方文档依据），与字数上限
    分列；调用方负责在诊断消息里注明口径来源。
    """
    if hard_limit and n_bytes > hard_limit:
        return "error"
    if warn_at and n_bytes > warn_at:
        return "warning"
    return "ok"


def top_level_sections(tokens):
    """顶层切成 [(level, title, [tokens...])]；首个 H2 之前的块算开头区。

    边界只在顶层 H2/H3 之间（§7.2）；章节是原子块，绝不在代码/表格
    中间断开——AST 已保证块完整，这里只按顶层 heading 分组。
    """
    sections = []
    current = [0, "（导语与开头）", []]
    for token in tokens:
        if token["type"] == "heading" and token["attrs"].get("level") in (2, 3):
            if current[2]:
                sections.append((current[0], current[1], current[2]))
            current = [token["attrs"]["level"], _heading_text(token), []]
        else:
            current[2].append(token)
    if current[2] or not sections:
        sections.append((current[0], current[1], current[2]))
    return sections


def _heading_text(token):
    parts = []
    for child in token.get("children") or []:
        raw = child.get("raw")
        if raw is not None:
            parts.append(raw)
        else:
            for sub in child.get("children") or []:
                if sub.get("raw") is not None:
                    parts.append(sub["raw"])
    return "".join(parts).strip()


def _section_size(section, count_whitespace=False):
    """一个章节的可见字符与图片数。"""
    heading, blocks = section[1], section[2]
    chars = len(_text_chars(heading, False))
    for frag in _walk_text(blocks, count_whitespace):
        chars += len(_text_chars(frag, count_whitespace))
    images = sum(1 for _ in _iter_images(blocks))
    return chars, images


def suggest_splits(tokens, target_chars, count_whitespace=False):
    """贪心把章节装入 target_chars 预算，返回 SplitPart 列表（只建议）。"""
    sections = top_level_sections(tokens)
    parts = []
    cur_sections = []
    cur_chars = 0
    cur_images = 0

    def flush():
        nonlocal cur_sections, cur_chars, cur_images
        if not cur_sections:
            return
        parts.append(
            SplitPart(
                index=len(parts) + 1,
                total=0,
                sections=[(lvl, title) for lvl, title, _ in cur_sections],
                chars=cur_chars,
                images=cur_images,
                proposed_suffix="",
                needs_manual_subdivision=False,
            )
        )
        cur_sections, cur_chars, cur_images = [], 0, 0

    for section in sections:
        chars, images = _section_size(section, count_whitespace)
        if chars > target_chars:
            # 单章超预算：先收尾当前篇，再单独成篇并标记「需人工细分」。
            flush()
            parts.append(
                SplitPart(
                    index=len(parts) + 1,
                    total=0,
                    sections=[(section[0], section[1])],
                    chars=chars,
                    images=images,
                    proposed_suffix="",
                    needs_manual_subdivision=True,
                )
            )
            continue
        if cur_chars + chars > target_chars and cur_sections:
            flush()
        cur_sections.append(section)
        cur_chars += chars
        cur_images += images
    flush()
    total = len(parts)
    for part in parts:
        part.total = total
        part.proposed_suffix = f"（{part.index}/{total}）"
    return parts


def split_token_groups(tokens, target_chars, count_whitespace=False):
    """按 ``suggest_splits`` 的装箱结果把 token 流切成若干组（真正可渲染的分篇）。

    返回 ``[(title_suffix_tokens, [(level, title), ...])]`` 形式的列表：
    每项是 ``(该篇的 tokens, 该篇含的章节标题列表)``。首篇自动带上文开头区；
    需人工细分的超预算章节原样保留为独立一组（调用方决定是否阻断）。
    """
    sections = top_level_sections(tokens)
    groups: list[list[tuple[int, str, list]]] = []
    cur: list[tuple[int, str, list]] = []
    cur_chars = 0

    def flush():
        nonlocal cur, cur_chars
        if cur:
            groups.append(cur)
            cur = []
            cur_chars = 0

    for section in sections:
        chars, _images = _section_size(section, count_whitespace)
        if chars > target_chars:
            flush()
            groups.append([section])
            continue
        if cur_chars + chars > target_chars and cur:
            flush()
        cur.append(section)
        cur_chars += chars
    flush()
    return groups


__all__ = [
    "count",
    "limit_status",
    "html_bytes_status",
    "top_level_sections",
    "suggest_splits",
    "split_token_groups",
    "CountStats",
    "SplitPart",
]
