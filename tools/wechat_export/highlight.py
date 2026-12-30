"""服务端代码高亮（Pygments inline style，公众号可粘贴的形态）。

公众号编辑器不跑 JS，站点上 Prism 那套浏览器高亮到了公众号就是死代码；
高亮必须在导出时算好、以内联 style 落进 HTML。Pygments 的
``HtmlFormatter(nowrap=True, noclasses=True)`` 恰好只产出
``<span style="color:…">``，是公众号接受的唯一形态。

配色用 Pygments 内置 ``github-dark``（深底亮字），与代码块的
``#0d1117`` 底色同源。

换行：微信保存草稿时会把 ``<pre>`` 内的原始 ``\\n`` 全部剥掉（实测
``draft/get`` 回读 ``\\n`` 计数为 0，多行被压成一行、高亮 span 被合并）——
``white-space:pre-wrap`` 救不了，换行符本身已经没了。所以对外出口是
``highlight_code_lines``：**每行包一个 ``<span>``、行尾 ``<br/>``**，把换行
落成显式 HTML 结构微信就剥不掉。

缩进：真机 A/B 实验确认 ``white-space:pre-wrap`` 的 span 里**原始空格渲染
正常**（``&nbsp;`` 实体反而显示不出缩进、U+00A0 字符被微信清洗成问号），
所以空格保持原样不做任何替换；tab 也原样保留。

体积：微信按字符数计 ``content``，高亮是最贵的部分（一个 token 一个 span）。
两个不改变任何可见字符的瘦身：纯空白 span 解包、style 值去可选空格。
"""

from __future__ import annotations

import html as html_lib
import re

try:
    from pygments import highlight as _pygments_highlight
    from pygments.formatters import HtmlFormatter
    from pygments.lexers import get_lexer_by_name
    from pygments.util import ClassNotFound

    _HAS_PYGMENTS = True
except ImportError:  # pragma: no cover - pygments 在 dev 依赖里，缺失时退纯文本
    _HAS_PYGMENTS = False

_PLAIN_LANGUAGES = frozenset(
    {"", "text", "plain", "plaintext", "txt", "output", "console"}
)
_WHITESPACE_SPAN_RE = re.compile(r'<span style="[^"]*">(\s+)</span>')
_STYLE_ATTR_RE = re.compile(r'style="([^"]*)"')

_FORMATTER = (
    HtmlFormatter(nowrap=True, noclasses=True, style="github-dark")
    if _HAS_PYGMENTS
    else None
)

_LINE_P_STYLE = (
    "margin:0;font-family:Consolas,Menlo,monospace;font-size:12.5px;"
    "line-height:1.65;color:#e6edf3;white-space:nowrap;"
)
_INDENT_ENTITY_RE = re.compile(r"^( +)")
_ALIGN_ENTITY_RE = re.compile(r" +")  # 滚动式（nowrap）下所有空格都冻成实体


def _freeze_indent(line: str) -> str:
    """把行首缩进与行内对齐空格转成 ``&nbsp;`` 实体（只动标签外的文本）。"""
    out = []
    pos = 0
    for tag in re.finditer(r"<[^>]+>", line):
        segment = line[pos : tag.start()]
        out.append(_freeze_segment(segment))
        out.append(tag.group(0))
        pos = tag.end()
    out.append(_freeze_segment(line[pos:]))
    return "".join(out)


def _freeze_segment(segment: str) -> str:
    # tab 按 4 列宽转实体（渲染端会折叠/丢弃裸 tab）
    segment = segment.replace("\t", "&nbsp;&nbsp;&nbsp;&nbsp;")
    m = _INDENT_ENTITY_RE.match(segment)
    if m:
        head = "&nbsp;" * len(m.group(1))
        segment = segment[len(m.group(1)) :]
    else:
        head = ""
    return head + _ALIGN_ENTITY_RE.sub(
        lambda match: "&nbsp;" * len(match.group(0)), segment
    )


def _compact_styles(html: str) -> str:
    """style 值里的可选空格去掉（``color: #abc; `` → ``color:#abc;``）。"""

    def _replace(match: re.Match[str]) -> str:
        value = match.group(1).replace(": ", ":").replace("; ", ";")
        return 'style="{}"'.format(value.rstrip(";"))

    return _STYLE_ATTR_RE.sub(_replace, html)


def highlight_code(code: str, lang: str) -> str:
    """一段代码 → 带内联高亮样式的 HTML 片段（放进 ``<pre><code>`` 内）。

    未知语言、空语言、pygments 缺失一律退回转义纯文本：渲染失败不能
    挡住发布，退化了至少还是能读的代码。
    """
    escaped = html_lib.escape(code, quote=False)
    key = (lang or "").strip().lower()
    if not _HAS_PYGMENTS or key in _PLAIN_LANGUAGES:
        return escaped
    try:
        lexer = get_lexer_by_name(key, stripall=False)
    except ClassNotFound:
        return escaped
    html = _pygments_highlight(code, lexer, _FORMATTER)
    html = _WHITESPACE_SPAN_RE.sub(r"\g<1>", html)
    return _compact_styles(html)


def highlight_code_lines(code: str, lang: str) -> str:
    """逐行形态：**每行一个 ``<p>``**（手机端必然分行的唯一结构）。

    实测踩过的坑，逐条记下：

    - 原始 ``\\n``：微信保存时把 ``<pre>`` 内的全部剥掉 → 不用；
    - ``<span>``+``<br/>``：存储层存活，但**手机端渲染**把 ``<pre>`` 内容当
      普通行内文本，``<br/>`` 与 ``white-space:pre-wrap`` 均被忽略 → 拼成一行；
    - ``&nbsp;`` 在 ``<pre>`` 里不可见，但**在 ``<p>`` 里是微信编辑器自己
      生成空白的标准手段**，渲染必然生效。

    所以每行 ``<p>``（margin:0 保证零间距），行首缩进转 ``&nbsp;`` 实体，
    行中多空格（对齐）同样转实体；token 高亮 span（整体高亮后按行切分，
    切点都在标签边界外）原样保留。
    """
    highlighted = highlight_code(code, lang)
    lines = highlighted.split("\n")
    if lines and not lines[-1].strip():
        lines.pop()  # 高亮输出的尾随空行不是代码行
    parts = []
    for line in lines:
        parts.append(f'<p style="{_LINE_P_STYLE}">{_freeze_indent(line)}</p>')
    return "".join(parts)
