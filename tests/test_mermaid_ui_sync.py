"""mermaid UI 块的双影同步守卫：主题文件与 patch-theme 注入拷贝必须逐字一致。

**背景**
------
mermaid 的「点击放大」蒙层代码在仓库里有**两份**：

1. ``themes/matery/layout/layout.ejs`` 的 loader/fit/点击处理块，与
   ``themes/matery/layout/_partial/head.ejs`` 的 ``blog-mermaid-ui`` CSS
   —— 本地构建直接用它们；
2. ``tools/patch-theme.py`` 内嵌的 ``inject_js`` 与 ``MERMAID_UI_CSS``
   —— CI 构建前先跑 patch-theme，它把主题里那块**剥掉**、用自己内嵌的
   拷贝重注入（``THEME_MERMAID_BLOCK`` 剥离 + 尾部重注入，见该文件）。

**线上跑的是第 2 份**。哪天只改了主题文件、忘了 patch-theme（或反过来），
本地看效果是对的、上线就悄悄回到旧代码 —— 或者两边行为打架。
2026-12-14 的「点击 mermaid 卡顿」修复（挪不克隆、滚动链收口、Esc 关闭、
fit 幂等）就是手动两边同步的，这条守卫把「同步」这件事钉住，别再靠人记。

**契约**
--------
1. patch-theme 注入的 mermaid 块（JS）与主题 layout.ejs 里的块一致
   （patch-theme 的 Python 字符串里 ``\\\\`` 在注入输出里是 ``\\``，
   对比前把 Python 源里的转义还原；块尾的换行差异 rstrip 掉）；
2. ``MERMAID_UI_CSS`` 与 head.ejs 的 ``blog-mermaid-ui`` 块一致
   （空白归一后比较 —— 一边是 ``+`` 拼接的字符串字面量，一边是 <style> 文本）；
3. 点击处理**不许复制 DOM 子树**：``cloneNode(true)`` 不许回到 mermaid 块里
   —— 一张几百节点的图克隆一份 DOM、内嵌 ``<style>`` 还带出第二份同 id
   样式表，这正是「点击放大」卡顿的来源（2026-12-14 改为挪动 + 占位还原）。

放在根级 ``tests/``，随 ``site-guard.yml`` 进 CI（纯文本对比，不需要浏览器）。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LAYOUT = REPO / "themes" / "matery" / "layout" / "layout.ejs"
HEAD = REPO / "themes" / "matery" / "layout" / "_partial" / "head.ejs"
PATCHER = REPO / "tools" / "patch-theme.py"

#: 主题 layout.ejs 里的 mermaid 条件块（与 patch-theme 的剥离正则同口径）。
THEME_BLOCK = re.compile(r"<% if \(theme\.mermaid\.enable\) \{ %>.*?<% \} %>\n", re.S)

#: 同一块在 Python 字符串字面量里的形态：块尾紧跟 ``"""``，没有换行。
LITERAL_BLOCK = re.compile(r"<% if \(theme\.mermaid\.enable\) \{ %>.*?<% \} %>", re.S)

#: patch-theme 的 ``inject_js`` 赋值体（从赋值行到下一个顶层 def）。
INJECT_JS = re.compile(r"inject_js = \(\n(.*?)\n\)\n\ndef is_standalone_page", re.S)

CSS_START = "/* blog-mermaid-ui:start */"
CSS_END = "/* blog-mermaid-ui:end */"


def _unescape_py(text: str) -> str:
    """patch-theme 的 inject_js 是普通三引号字符串：源码里 ``\\\\`` 写的是
    转义，注入产物里就是单个 ``\\``。对比前先按这个规则还原。"""
    return text.replace("\\\\", "\\")


def _theme_mermaid_js() -> str:
    m = THEME_BLOCK.search(LAYOUT.read_text(encoding="utf-8"))
    assert m, "layout.ejs 里找不到 mermaid 条件块 —— 块被挪走了？"
    return m.group(0).rstrip("\n")


def _patcher_mermaid_js() -> str:
    text = PATCHER.read_text(encoding="utf-8")
    m = INJECT_JS.search(text)
    assert m, "patch-theme.py 里找不到 inject_js 赋值体 —— 结构变了？"
    block = LITERAL_BLOCK.search(_unescape_py(m.group(1)))
    assert block, "patch-theme 的 inject_js 里没有 mermaid 条件块"
    return block.group(0).rstrip("\n")


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def test_patcher_copy_matches_the_theme_copy():
    """patch-theme 注入的 mermaid 块与 layout.ejs 里的块一致。"""
    theme = _theme_mermaid_js()
    patched = _patcher_mermaid_js()
    if patched != theme:
        i = next((k for k in range(min(len(theme), len(patched)))
                  if theme[k] != patched[k]), min(len(theme), len(patched)))
        assert False, (
            "mermaid UI 的两份拷贝漂了（第 %d 字符起）—— 本地构建用 layout.ejs，"
            "CI 用 patch-theme.py 注入的拷贝，不同步会让线上跑回旧代码。\n"
            "  主题份：…%s…\n  注入份：…%s…\n"
            "把改动同步进另一份（注意 patch-theme 的 Python 字符串里 ``\\\\`` 转义）。"
            % (i, theme[max(0, i - 40):i + 60], patched[max(0, i - 40):i + 60]))


def test_mermaid_ui_css_matches_the_head_partial():
    """``MERMAID_UI_CSS`` 与 head.ejs 的 ``blog-mermaid-ui`` 块一致。"""
    head = HEAD.read_text(encoding="utf-8")
    m = re.search(re.escape(CSS_START) + ".*?" + re.escape(CSS_END), head, re.S)
    assert m, "head.ejs 里找不到 blog-mermaid-ui CSS 块"
    head_css = m.group(0)[len(CSS_START):][:-len(CSS_END)]

    patcher = PATCHER.read_text(encoding="utf-8")
    css = re.search(
        r"MERMAID_UI_CSS = \(\n    MERMAID_UI_START\n    \+ \"\"\"\n(.*?)\n\"\"\"\n    \+ MERMAID_UI_END",
        patcher, re.S)
    assert css, "patch-theme.py 里找不到 MERMAID_UI_CSS 定义"

    assert _normalize_ws(css.group(1)) == _normalize_ws(head_css), (
        "mermaid UI CSS 的两份拷贝漂了 —— 同步改 head.ejs 与 "
        "patch-theme.py 的 MERMAID_UI_CSS。")


def test_click_zoom_never_clones_the_diagram():
    """点击放大不许 ``cloneNode(true)`` —— 那是卡顿的来源。

    克隆一张几百节点的 SVG 要整棵复制 DOM，内嵌 ``<style>`` 还会带出
    第二份同 id 样式表；挪动原节点 + 占位块还原是同一交互的便宜写法
    （2026-12-14 起）。两份拷贝里都不许再出现。
    """
    for copy in (_theme_mermaid_js(), _patcher_mermaid_js()):
        assert "cloneNode(true)" not in copy, (
            "mermaid 点击放大回到了 cloneNode —— 整棵复制 DOM 是点击卡顿的来源，"
            "用挪动 + 占位还原（见 closeMermaidZoom / 占位块）")
