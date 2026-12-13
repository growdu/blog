"""Markdown AST → 公众号 HTML 转换（设计 §6）。

解析用 mistune 3 的 AST（不靠正则拆正文），转换按设计 §6.1 的 HTML 子集
输出：语义标签 + 少量内联样式；脚本、iframe、外部 CSS、class 依赖一律
不出现。降级与告警全部走 `Diagnostic`，绝不静默丢内容：

- Mermaid/PlantUML 围栏 → `CONVERT_DIAGRAM_UNSUPPORTED` 错误 + 可见占位
  （公众号不支持源码渲染，也不许把图源码当普通代码发布）。
- 白名单之外的 HTML → `CONVERT_RAW_HTML` 错误 + 可见占位。
- 超过阈值的宽表 → 降级成按行的字段列表，`TABLE_DOWNGRADED` 告警。
- 长代码块 → `CODE_LONG` 告警（不自动改写代码）。
- `$$` 块级公式 → `MATH_BLOCK` 告警（复杂公式需人工出图）。

文件行号来自 `SourceScan` 的源码行扫描（只为诊断定位，不参与解析）。
"""

from __future__ import annotations

import html as html_mod
import os
import re

import mistune
from urllib.parse import unquote

from .assets import (
    LinkRewriter,
    anchor_target_heading,
    resolve_relative,
)
from .model import (
    CountStats,
    Diagnostic,
    LEVEL_ERROR,
    LEVEL_INFO,
    LEVEL_WARNING,
)

#: 编辑器兼容性优先：只放行这几个有明确语义且公众号编辑器保留的标签。
ALLOWED_INLINE_TAGS = frozenset({"br", "sub", "sup", "kbd", "u", "mark", "b", "i", "em", "strong", "code"})
ALLOWED_BLOCK_TAGS = frozenset()

_DIAGRAM_LANGS = ("mermaid", "plantuml", "uml")

# 公众号编辑器对粘贴内容保留的内联样式都极保守：字号、颜色、边框、
# 背景、对齐。这里集中定义，避免散落在渲染分支里。
STYLE = {
    "p": 'margin:0 0 16px 0;line-height:1.75;font-size:15px;',
    "h2": 'margin:32px 0 16px 0;line-height:1.4;font-size:19px;font-weight:bold;',
    "h3": 'margin:24px 0 12px 0;line-height:1.4;font-size:17px;font-weight:bold;',
    "h4": 'margin:20px 0 10px 0;line-height:1.4;font-size:15px;font-weight:bold;',
    "blockquote": ('margin:16px 0;padding:12px 16px;border-left:4px solid #1a73e8;'
                   'background:#f6f8fa;color:#333;line-height:1.75;font-size:14px;'),
    "code_block": ('margin:16px 0;padding:12px;overflow-x:auto;background:#f6f8fa;'
                   'border-radius:4px;font-size:13px;line-height:1.6;'),
    "code_inline": 'font-family:Consolas,Menlo,monospace;background:#f0f1f2;padding:1px 4px;border-radius:3px;font-size:13px;',
    "code_lang": 'margin:16px 0 0 0;color:#57606a;font-size:12px;',
    "table": 'border-collapse:collapse;width:100%;margin:16px 0;font-size:13px;',
    "th": 'border:1px solid #d0d7de;padding:6px 10px;background:#f6f8fa;text-align:left;',
    "td": 'border:1px solid #d0d7de;padding:6px 10px;',
    "hr": 'border:none;border-top:1px solid #d0d7de;margin:24px 0;',
    "img": 'max-width:100%;',
    "img_caption": 'margin:4px 0 16px 0;color:#57606a;font-size:12px;text-align:center;',
    "placeholder": ('margin:16px 0;padding:12px 16px;border:1px dashed #d29922;'
                    'background:#fff8e6;color:#7d5c00;font-size:14px;line-height:1.7;'),
    "lead": ('margin:0 0 20px 0;padding:12px 16px;border-left:4px solid #8a8f98;'
             'background:#f6f8fa;color:#444;line-height:1.8;font-size:14px;'),
    "li": 'margin:4px 0;line-height:1.75;font-size:15px;',
    "task_checked": 'color:#1a7f37; ',
    "task_unchecked": 'color:#57606a; ',
}

# 宽表降级阈值：列数超过 `max_table_cols`，或任一单元格可见长度超过
# `max_cell_chars`，都改成按行的字段列表（方案 §4）。
DEFAULT_MAX_TABLE_COLS = 4
DEFAULT_MAX_CELL_CHARS = 60
# 长代码告警阈值（行）。
DEFAULT_MAX_CODE_LINES = 30


class SourceScan:
    """对母稿正文做行级扫描，给诊断提供 文件:行号。

    只为**定位**，不承担解析：围栏范围、图片/链接出现行、`$$` 公式行、
    围栏外的裸 HTML 标签行。嵌套结构一律交给 mistune。
    `line_offset` 是正文在整份文件里跳过的行数（front matter 等），
    记录的行号统一换算成**编辑者看到的文件行号**。
    """

    def __init__(self, text, line_offset=0):
        self.lines = text.split("\n")
        self.offset = line_offset
        self.fences = []  # (start_line, end_line, lang) 1 起，含端点，源序
        self.image_lines = {}  # (line -> [url,...])
        self.link_lines = {}
        self.math_block_lines = []
        self.html_lines = {}  # line -> [tag,...]
        self._cursor = 0  # next_fenced_range 的消费游标（AST 与扫描同序）
        self._scan()

    def _scan(self):
        fence_open_re = re.compile(r"^\s*(`{3,}|~{3,})\s*(.*)$")
        img_re = re.compile(r"!\[[^\]]*\]\(([^)\s]+)[^)]*\)")
        link_re = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)[^)]*\)")
        html_re = re.compile(r"</?\s*([A-Za-z][A-Za-z0-9]*)[^>]*>")
        in_fence = False
        fence_start = 0
        fence_lang = ""
        fence_char = "`"
        for idx, line in enumerate(self.lines, 1):
            file_line = idx + self.offset
            m = None if in_fence else fence_open_re.match(line)
            if m:
                in_fence = True
                fence_start = file_line
                fence_char = m.group(1)[0]
                words = m.group(2).split()
                fence_lang = words[0].lower() if words else ""
                continue
            if in_fence:
                if re.match(rf"^\s*{re.escape(fence_char)}{{3,}}\s*$", line):
                    self.fences.append((fence_start, file_line, fence_lang))
                    in_fence = False
                continue
            for mm in img_re.finditer(line):
                self.image_lines.setdefault(file_line, []).append(mm.group(1))
            for mm in link_re.finditer(line):
                self.link_lines.setdefault(file_line, []).append(mm.group(1))
            if line.lstrip().startswith("$$"):
                self.math_block_lines.append(file_line)
            for mm in html_re.finditer(line):
                tag = mm.group(1).lower()
                if tag not in ALLOWED_INLINE_TAGS and not line.lstrip().startswith("<!--"):
                    self.html_lines.setdefault(file_line, []).append(tag)

    def next_fenced_range(self, lang):
        """按源序取下一支围栏的行号区间（文件行号；找不到返回 (0, 0, "")）。

        AST 的 fenced block_code 与这里的围栏扫描都按**文档顺序**产出，
        所以逐个消费即可对上，不靠内容匹配——六张图都以 `graph TB`
        开头时按内容配对会全部撞到第一支。
        """
        while self._cursor < len(self.fences):
            start, end, flang = self.fences[self._cursor]
            self._cursor += 1
            if not lang or not flang or flang == lang:
                return (start, end, flang)
        return (0, 0, "")


class Converter:
    """一篇文章的转换器。产出 body_html、CountStats、诊断、资源登记。"""

    def __init__(self, repo_root, source_rel, source_abs, scan, rewriter,
                 asset_store, max_table_cols=DEFAULT_MAX_TABLE_COLS,
                 max_cell_chars=DEFAULT_MAX_CELL_CHARS,
                 max_code_lines=DEFAULT_MAX_CODE_LINES,
                 drop_first_h1=False):
        self.repo_root = repo_root
        self.source_rel = source_rel
        self.source_abs = source_abs
        self.scan = scan
        self.rewriter = rewriter
        self.store = asset_store
        self.max_table_cols = max_table_cols
        self.max_cell_chars = max_cell_chars
        self.max_code_lines = max_code_lines
        # 母稿没有 front matter title 时，正文首个 H1 就是文章标题：
        # 外壳已经渲染过它，正文里跳过，不降级也不告警（方案 §4 标题层级）。
        self.drop_first_h1 = drop_first_h1
        self._dropped = False
        self.diagnostics = []
        self.stats = CountStats()
        self.out = []  # html 片段

    # -- 诊断辅助 ---------------------------------------------------------

    def _diag(self, level, code, line, message, suggestion=""):
        self.diagnostics.append(Diagnostic(
            level, code, self.source_rel, message=message, line=line,
            suggestion=suggestion))

    # -- 入口 -------------------------------------------------------------

    def convert(self, tokens):
        for token in tokens:
            self._block(token)
        # 块级公式：mistune 不解析，文本原样保留；复杂公式公众号没法渲染，
        # 提示人工出图（方案 §4：简单公式转行内文本，复杂公式渲染成图片）。
        for line in self.scan.math_block_lines:
            self._diag(
                LEVEL_WARNING, "MATH_BLOCK", line,
                message="检测到 $$ 块级公式，公众号无法渲染 LaTeX",
                suggestion="简单公式改为行内文本；复杂公式渲染成清晰图片并补文字解释")
        return "\n".join(self.out)

    # -- 块级 -------------------------------------------------------------

    def _block(self, token):
        ttype = token["type"]
        handler = {
            "paragraph": self._block_paragraph,
            "heading": self._block_heading,
            "block_code": self._block_code,
            "block_quote": self._block_quote,
            "list": self._block_list,
            "table": self._block_table,
            "thematic_break": self._block_hr,
            "block_html": self._block_html,
            "def_list": self._block_def_list,
            "block_text": self._block_text,
        }.get(ttype)
        if handler is None:
            if ttype == "blank_line":
                return  # 块间空行：纯排版噪音，跳过。
            # 未知块（footnote 定义等）：可见占位 + 告警，不静默丢。
            line = self._guess_line(token)
            self._diag(LEVEL_WARNING, "CONTENT_UNSUPPORTED_BLOCK", line,
                       message=f"暂不支持的块级语法：{ttype}",
                       suggestion="人工确认该块内容后手工处理")
            self.out.append(self._placeholder(f"【待人工处理】暂不支持的结构：{ttype}"))
            return
        handler(token)

    def _block_paragraph(self, token):
        inner = self._inline(token.get("children") or [])
        if not inner.strip():
            return
        # 段落里只有一张图：渲染为 figure 式段落，不再包 <p> 的文字样式。
        self.out.append(f'<p style="{STYLE["p"]}">{inner}</p>')

    def _block_heading(self, token):
        level = token["attrs"]["level"]
        text = self._plain(token.get("children") or [])
        if level <= 1:
            if self.drop_first_h1 and not self._dropped:
                self._dropped = True
                return
            # 正文 H1 会与文章标题重复：降为 H2 并提醒（方案 §4 标题层级）。
            self._diag(LEVEL_WARNING, "CONTENT_BODY_H1",
                       self._line_of_heading(text),
                       message=f"正文出现 H1「{text}」，已降级为 H2",
                       suggestion="母稿里正文小节用 H2/H3，H1 留给文章标题")
            level = 2
        tag = f"h{min(level, 4)}"
        inner = self._inline(token.get("children") or [])
        self.out.append(f'<{tag} style="{STYLE[tag]}">{inner}</{tag}>')

    def _line_of_heading(self, text):
        for i, line in enumerate(self.scan.lines, self.scan.offset + 1):
            if line.lstrip().startswith("#") and text in line:
                return i
        return 0

    def _block_code(self, token):
        raw = token.get("raw") or ""
        info = (token.get("attrs") or {}).get("info") or ""
        lang = info.split()[0].lower() if info.split() else ""
        fenced = token.get("style") == "fenced"
        start, end, _ = self.scan.next_fenced_range(lang) if fenced else (0, 0, "")
        if lang in _DIAGRAM_LANGS:
            self._diag(
                LEVEL_ERROR, "CONVERT_DIAGRAM_UNSUPPORTED", start,
                message=f"{lang} 图无法在公众号渲染，也不允许把图源码当正文发布"
                        f"（源第 {start or '?'}–{end or '?'} 行）",
                suggestion="人工把图渲染成 PNG 放回母稿目录并以 ![]() 引用，"
                           "或改写为编号文字步骤后重新导出")
            self.out.append(self._placeholder(
                f"【待人工处理】此处有一张 {lang} 图（源第 {start or '?'}–{end or '?'} 行）。"
                f"公众号不支持源码渲染：请贴图或改写为文字步骤，不要保留图源码。"))
            return
        n_lines = raw.count("\n") + (0 if raw.endswith("\n") else 1)
        if n_lines > self.max_code_lines:
            self._diag(LEVEL_WARNING, "CODE_LONG", start,
                       message=f"代码块 {n_lines} 行，超过阈值 {self.max_code_lines} 行",
                       suggestion="手机端阅读体验差；考虑人工拆成完整可复制的小段并标注用途")
        lang_note = f'<p style="{STYLE["code_lang"]}">[{lang}]</p>' if lang else ""
        escaped_code = html_mod.escape(raw.rstrip("\n"))
        if lang_note:
            self.out.append(lang_note)
        self.out.append(
            f'<pre style="{STYLE["code_block"]}"><code>{escaped_code}</code></pre>'
        )
        self.stats.code_lines += n_lines

    def _block_quote(self, token):
        inner_blocks = []
        for child in token.get("children") or []:
            saved = self.out
            self.out = []
            self._block(child)
            inner_blocks.append("\n".join(self.out))
            self.out = saved
        self.out.append(
            f'<blockquote style="{STYLE["blockquote"]}">'
            + "".join(inner_blocks) + "</blockquote>"
        )

    def _block_list(self, token, depth=0):
        attrs = token.get("attrs") or {}
        ordered = bool(attrs.get("ordered"))
        tag = "ol" if ordered else "ul"
        items = []
        for item in token.get("children") or []:
            checked = None
            if item["type"] == "task_list_item":
                checked = bool((item.get("attrs") or {}).get("checked"))
            parts = []
            for child in item.get("children") or []:
                saved = self.out
                self.out = []
                if child["type"] == "list":
                    self._block_list(child, depth + 1)
                else:
                    self._block(child)
                parts.append("\n".join(self.out))
                self.out = saved
            inner = "".join(parts)
            if checked is None:
                items.append(f'<li style="{STYLE["li"]}">{inner}</li>')
            else:
                mark = "✓" if checked else "○"
                items.append(
                    f'<li style="{STYLE["li"]}"><span style="'
                    + (STYLE["task_checked"] if checked else STYLE["task_unchecked"])
                    + f'font-weight:bold;">{mark}</span> {inner}</li>'
                )
        self.out.append(f"<{tag}>" + "".join(items) + f"</{tag}>")

    def _block_text(self, token):
        inner = self._inline(token.get("children") or [])
        if inner.strip():
            self.out.append(f'<p style="{STYLE["p"]}">{inner}</p>')

    def _block_table(self, token):
        head_cells = []
        body_rows = []
        max_cols = 0
        max_cell = 0
        for child in token.get("children") or []:
            if child["type"] == "table_head":
                for cell in child.get("children") or []:
                    head_cells.append(cell)
                max_cols = max(max_cols, len(head_cells))
                for cell in head_cells:
                    max_cell = max(max_cell, len(self._plain(cell.get("children") or [])))
            elif child["type"] == "table_body":
                for row in child.get("children") or []:
                    cells = row.get("children") or []
                    body_rows.append(cells)
                    max_cols = max(max_cols, len(cells))
                    for cell in cells:
                        max_cell = max(max_cell, len(self._plain(cell.get("children") or [])))
        if max_cols > self.max_table_cols or max_cell > self.max_cell_chars:
            line = self._table_line(head_cells)
            self._diag(
                LEVEL_WARNING, "TABLE_DOWNGRADED", line,
                message=f"宽表降级为字段列表（{max_cols} 列，最宽单元格 {max_cell} 字）",
                suggestion="公众号窄屏会挤压表格；已改为按行分组的「表头字段：值」列表")
            self._table_as_list(head_cells, body_rows)
            self.stats.tables += 1
            return
        head_html = "".join(
            f'<th style="{STYLE["th"]}">{self._inline(c.get("children") or [])}</th>'
            for c in head_cells
        )
        rows_html = []
        for cells in body_rows:
            tds = "".join(
                f'<td style="{STYLE["td"]}">{self._inline(c.get("children") or [])}</td>'
                for c in cells
            )
            rows_html.append(f"<tr>{tds}</tr>")
        self.out.append(
            f'<table style="{STYLE["table"]}"><thead><tr>{head_html}</tr></thead>'
            f"<tbody>{''.join(rows_html)}</tbody></table>"
        )
        self.stats.tables += 1

    def _table_line(self, head_cells):
        first = self._plain(head_cells[0].get("children") or []) if head_cells else ""
        for i, line in enumerate(self.scan.lines, self.scan.offset + 1):
            if first and first in line and "|" in line:
                return i
        return 0

    def _table_as_list(self, head_cells, body_rows):
        headers = [self._plain(c.get("children") or []) or "（空）" for c in head_cells]
        groups = []
        for cells in body_rows:
            fields = []
            for j, cell in enumerate(cells):
                key = headers[j] if j < len(headers) else f"字段{j + 1}"
                val = self._inline(cell.get("children") or [])
                fields.append(
                    f'<p style="margin:2px 0;font-size:14px;line-height:1.7;">'
                    f'<strong>{html_mod.escape(key)}</strong>：{val}</p>'
                )
            groups.append(
                '<div style="margin:12px 0;padding:10px 14px;background:#f6f8fa;'
                'border-left:3px solid #d0d7de;">' + "".join(fields) + "</div>"
            )
        self.out.append("".join(groups))

    def _block_hr(self, _token):
        self.out.append(f'<hr style="{STYLE["hr"]}"/>')

    def _block_def_list(self, token):
        items = []
        current_term = None
        for child in token.get("children") or []:
            if child["type"] == "def_list_head":
                current_term = self._plain(child.get("children") or [])
            elif child["type"] == "def_list_item" and current_term is not None:
                saved = self.out
                self.out = []
                for sub in child.get("children") or []:
                    self._block(sub)
                body = "\n".join(self.out)
                self.out = saved
                items.append(
                    f'<p style="{STYLE["p"]}"><strong>{html_mod.escape(current_term)}</strong>'
                    f"：{body}</p>"
                )
                current_term = None
        self.out.append("".join(items))

    def _block_html(self, token):
        raw = (token.get("raw") or "").strip()
        line = self._html_line(raw)
        allowed, tags = _classify_html(raw, ALLOWED_BLOCK_TAGS)
        if allowed:
            self.out.append(raw)
            return
        self._diag(
            LEVEL_ERROR, "CONVERT_RAW_HTML", line,
            message=f"裸 HTML 块（标签：{'、'.join(tags)}）不在白名单内",
            suggestion="母稿改为 Markdown 语法；确需保留的语义请先在方案 §4 里登记")
        self.out.append(self._placeholder(
            "【待人工处理】此处有一段 HTML（源第 "
            + (str(line) if line else "?")
            + " 行），标签不在公众号白名单，需人工转换。"))

    def _html_line(self, raw):
        first = raw.split("\n", 1)[0].strip()[:50]
        for i, line in enumerate(self.scan.lines, self.scan.offset + 1):
            if first and first in line:
                return i
        return 0

    # -- 行内 -------------------------------------------------------------

    def _inline(self, children):
        parts = []
        for token in children or []:
            parts.append(self._inline_token(token))
        return "".join(parts)

    def _inline_token(self, token):
        ttype = token["type"]
        if ttype == "text":
            return html_mod.escape(token.get("raw") or "")
        if ttype == "strong":
            return f"<strong>{self._inline(token.get('children'))}</strong>"
        if ttype == "emphasis":
            return f"<em>{self._inline(token.get('children'))}</em>"
        if ttype == "strikethrough":
            return f"<del>{self._inline(token.get('children'))}</del>"
        if ttype == "codespan":
            raw = html_mod.escape(token.get("raw") or "")
            return f'<code style="{STYLE["code_inline"]}">{raw}</code>'
        if ttype == "linebreak":
            return "<br/>"
        if ttype == "softbreak":
            # Markdown 源码里的软换行是同一段落的折行：公众号里当空格更安全。
            return "\n"
        if ttype == "link":
            return self._inline_link(token)
        if ttype == "image":
            return self._inline_image(token)
        if ttype == "inline_html":
            raw = token.get("raw") or ""
            m = re.match(r"</?\s*([A-Za-z][A-Za-z0-9]*)", raw)
            tag = m.group(1).lower() if m else ""
            if tag in ALLOWED_INLINE_TAGS:
                return raw
            line = self._html_line(raw)
            self._diag(
                LEVEL_ERROR, "CONVERT_RAW_HTML", line,
                message=f"行内 HTML 标签 <{tag}> 不在白名单内",
                suggestion="母稿改为 Markdown 强调/代码语法；确需保留请先登记白名单")
            return f"【待人工处理：HTML <{tag}>】"
        if ttype in ("text", "raw_text"):
            return html_mod.escape(token.get("raw") or "")
        # 未知行内节点：提取纯文本，保证内容不丢。
        return html_mod.escape(self._plain([token]))

    def _inline_link(self, token):
        attrs = token.get("attrs") or {}
        raw_url = attrs.get("url") or ""
        text = self._inline(token.get("children")) or html_mod.escape(raw_url)
        final, is_internal, anchor = self.rewriter.map_url(raw_url)
        if not is_internal:
            # 外链：保留完整 URL，文字即目标说明。
            return self._external_link(final, text, raw_url)
        if final is None:
            self._diag(
                LEVEL_WARNING, "LINK_UNRESOLVED",
                self._link_line(raw_url),
                message=f"站内链接无法映射到已发布 URL：{raw_url}",
                suggestion="目标未发布或不在知识树；确认后再导出，或改为文字说明")
            return text
        if anchor:
            ok = self._anchor_ok(raw_url, anchor)
            if ok is False:
                self._diag(
                    LEVEL_WARNING, "LINK_ANCHOR_MISSING",
                    self._link_line(raw_url),
                    message=f"锚点在目标文章中找不到对应标题：{unquote(anchor)}"
                            f"（{raw_url}）",
                    suggestion="目标标题可能已改名；修正锚点或去掉锚点")
        return f'<a href="{html_mod.escape(final or "#")}" style="color:#1a73e8;">{text}</a>'

    def _external_link(self, final, text, raw_url):
        url = final or raw_url
        self._diag(
            LEVEL_INFO, "LINK_EXTERNAL", self._link_line(raw_url),
            message=f"外链保留：{url}",
            suggestion="确认手机端可打开、来源可识别（方案 §4）")
        return f'<a href="{html_mod.escape(url)}" style="color:#1a73e8;">{text}</a>'

    def _anchor_ok(self, raw_url, anchor):
        """锚点校验只对站内目标做；返回 True/False/None（无法判断）。

        mistune 会把 URL 里的非 ASCII 百分号编码，比对前先解码。
        """
        anchor = unquote(anchor)
        url = raw_url.split("#", 1)[0].split("?", 1)[0]
        if not url:
            target_abs = self.source_abs
        else:
            _docs_rel, abs_path, err = resolve_relative(
                self.repo_root, self.source_rel, url)
            if err is not None:
                return None
            target_abs = abs_path
        return anchor_target_heading(anchor, target_abs)

    def _link_line(self, raw_url):
        for line, urls in self.scan.link_lines.items():
            if raw_url in urls:
                return line
        return 0

    def _image_line(self, raw_url):
        for line, urls in self.scan.image_lines.items():
            if raw_url in urls:
                return line
        return 0

    def _inline_image(self, token):
        attrs = token.get("attrs") or {}
        raw_url = attrs.get("url") or ""
        title = attrs.get("title") or ""
        alt = self._plain(token.get("children") or []) or title
        self.stats.images += 1
        if raw_url.startswith(("http://", "https://", "data:")):
            line = self._image_line(raw_url) or self._link_line(raw_url)
            self._diag(
                LEVEL_WARNING, "ASSET_EXTERNAL", line,
                message=f"外链图片不自动下载，需人工确认版权与可用性：{raw_url}",
                suggestion="公众号只认平台素材库图片；确认后上传并替换 URL（方案 §4）")
            return self._img_tag(raw_url, alt)
        if raw_url.startswith("/"):
            # 站内绝对路径（/medias/...）：属于站点资源，不在 docs/。
            line = self._image_line(raw_url)
            self._diag(
                LEVEL_WARNING, "ASSET_OUTSIDE_DOCS", line,
                message=f"图片是站点级资源，不在 docs/ 内：{raw_url}",
                suggestion="确认资源随站点发布后，人工上传到公众号素材库")
            site_abs = self._site_abs(raw_url)
            if os.path.isfile(site_abs):
                self.store.import_local(raw_url, site_abs, kind="site")
            return self._img_tag(raw_url, alt)
        docs_rel, abs_path, err = resolve_relative(
            self.repo_root, self.source_rel, raw_url)
        if err == "traversal":
            self._diag(
                LEVEL_ERROR, "ASSET_OUTSIDE_REPO", self._image_line(raw_url),
                message=f"图片路径解析后越出仓库：{raw_url}",
                suggestion="修正母稿里的图片引用")
            return self._placeholder(f"【待人工处理】图片路径越界：{html_mod.escape(raw_url)}")
        if err == "missing" or not abs_path or not os.path.isfile(abs_path):
            self._diag(
                LEVEL_ERROR, "ASSET_NOT_FOUND", self._image_line(raw_url),
                message=f"本地图片不存在：{raw_url}",
                suggestion="补图或修正路径；缺失的图会让公众号发布稿出现空位")
            return self._placeholder(f"【待人工处理】图片缺失：{html_mod.escape(raw_url)}")
        export_rel = self.store.import_local(docs_rel, abs_path)
        return self._img_tag(export_rel, alt, title)

    def _site_abs(self, raw_url):
        return os.path.normpath(os.path.join(self.repo_root, raw_url.lstrip("/")))

    def _img_tag(self, src, alt, title=""):
        cap = html_mod.escape(title or alt)
        img = (
            f'<img src="{html_mod.escape(src)}" alt="{html_mod.escape(alt or "")}" '
            f'style="{STYLE["img"]}"/>'
        )
        if cap:
            img += f'<p style="{STYLE["img_caption"]}">{cap}</p>'
        return img

    def _placeholder(self, text):
        return f'<p style="{STYLE["placeholder"]}">{html_mod.escape(text)}</p>'

    # -- 纯文本与行号 ------------------------------------------------------

    def _plain(self, children):
        parts = []
        for token in children or []:
            raw = token.get("raw")
            if raw is not None and token["type"] in ("text", "codespan"):
                parts.append(raw)
            else:
                parts.append(self._plain(token.get("children")))
        return "".join(parts)

    def _guess_line(self, token):
        raw = token.get("raw")
        if raw:
            first = raw.strip().split("\n", 1)[0][:40]
            for i, line in enumerate(self.scan.lines, self.scan.offset + 1):
                if first and first in line:
                    return i
        return 0


def _classify_html(raw, allowed_block_tags):
    """裸 HTML 块是否整体可放行；顺带返回标签清单（供诊断）。"""
    tags = re.findall(r"</?\s*([A-Za-z][A-Za-z0-9]*)", raw)
    tags = [t.lower() for t in tags]
    if not tags:
        return True, []
    if all(t in allowed_block_tags for t in tags):
        return True, tags
    return False, tags


_PARSER = None


def _parser():
    global _PARSER
    if _PARSER is None:
        _PARSER = mistune.create_markdown(
            renderer=None,
            plugins=["strikethrough", "url", "task_lists", "def_list", "table"],
        )
    return _PARSER


def parse(text):
    """Markdown → mistune AST tokens。"""
    return _parser()(text)


__all__ = [
    "Converter",
    "SourceScan",
    "STYLE",
    "parse",
    "ALLOWED_INLINE_TAGS",
    "DEFAULT_MAX_CELL_CHARS",
    "DEFAULT_MAX_CODE_LINES",
    "DEFAULT_MAX_TABLE_COLS",
]
