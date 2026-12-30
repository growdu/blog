"""主题是 Mermaid 行为和样式的唯一正本。"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LAYOUT = ROOT / 'themes/matery/layout'


def test_mermaid_ui_has_one_owner():
    assert 'mermaid' not in (ROOT / 'tools/patch-theme.py').read_text().lower()
    head = (LAYOUT / '_partial/head.ejs').read_text()
    assert head.count('/* blog-mermaid-ui:start */') == head.count('/* blog-mermaid-ui:end */') == 1
    assert '.mermaid-zoom' in head


def test_click_zoom_moves_instead_of_cloning():
    layout = (LAYOUT / 'layout.ejs').read_text()
    assert layout.count('box.appendChild(svg)') == 1
    assert 'cloneNode(true)' not in layout
    assert 'closeMermaidZoom' in layout and 'Escape' in layout
