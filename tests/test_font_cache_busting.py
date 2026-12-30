"""裁过的字体必须换 URL —— 否则老访客永远看不到新图标。

病根
----
nginx 对静态资源一律 ``expires 30d; Cache-Control: public, immutable``，
而字体的 URL 是稳的：``/libs/awesome/webfonts/fa-solid-900.ttf``。

``tools/subset-icons.py`` 每次构建都会把字体**原地裁小**：多一个图标，
裁出来的字体就多一个字形，**文件名却没变**。老访客浏览器里那份旧的裁剪
字体还躺在 30 天缓存里 —— 于是新加的图标（首页七个习惯里的 ``fa-microscope``）
在他们眼里就是一个**框里一个叉**（.notdef 字形）。

要断的缓存链有**两级**，两级都得断：

1. 字体文件自己的 URL：CSS 里 ``url(../webfonts/fa-solid-900.ttf)`` 得带上
   ``?v=``。不然老访客拿到的还是那份旧字体。
2. 引用那份 CSS 的 HTML：CSS 的 ``?v=`` 是 ``asset-version.js`` 按**主题
   source** 里那份算的，而裁剪改的是 ``public`` 里的副本 —— source 没变，
   HTML 上的 ``?v=`` 就没变，老访客连**新的 CSS** 都拿不到，里面新的字体
   URL 他压根看不见。

只断一级不生效：改了字体不动 CSS，等于没改；改了 CSS 不动 HTML，老访客
连新 CSS 都看不到。

版本号还必须**构建之间稳定**：fontTools 每次保存都会把 ``head.modified``
刷成当前时间，同样的图标集合两次构建出来的字节不同 —— 版本号每次都变，
30 天长缓存等于白做。所以版本号取「原字体字节 + 保留码位集合」的哈希。
"""

from __future__ import annotations

import hashlib
import importlib.util
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TOOL = REPO / "tools" / "subset-icons.py"


def _load_tool():
    """按路径加载 ``tools/subset-icons.py``（``tools/`` 不是包）。"""
    spec = importlib.util.spec_from_file_location("subset_icons_cache", TOOL)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


subset_icons = _load_tool()


def _fake_public(tmp_path: Path) -> tuple[Path, Path, Path]:
    """造一个假的构建产物：CSS + 引用它的 HTML + 字体目录。"""
    public = tmp_path / "public"
    css_dir = public / "libs" / "awesome" / "css"
    css_dir.mkdir(parents=True)
    (public / "libs" / "awesome" / "webfonts").mkdir(parents=True)
    css = css_dir / "all.min.css"
    css.write_text(
        "@font-face{font-family:\"FA\";font-weight:900;"
        "src:url(../webfonts/fa-solid-900.woff2) format(\"woff2\"),"
        "url(../webfonts/fa-solid-900.ttf) format(\"truetype\")}\n"
        "@font-face{font-family:\"FA4\";"
        "src:url(../webfonts/fa-v4compatibility.ttf) format(\"truetype\")}\n",
        encoding="utf-8",
    )
    page = public / "index" / "index.html"
    page.parent.mkdir(parents=True)
    page.write_text(
        '<link rel="stylesheet" href="/libs/awesome/css/all.min.css?v=0ae47fa8">',
        encoding="utf-8",
    )
    return public, css, page


# --- 版本号本身 ------------------------------------------------------------


def test_font_version_is_stable_for_the_same_input() -> None:
    """同样的输入 → 同样的版本号。

    不稳定的话每次构建都换 URL，30 天长缓存白做。
    """
    first = subset_icons._font_version(b"font-bytes", {0xF610, 0xF2C8})
    second = subset_icons._font_version(b"font-bytes", {0xF2C8, 0xF610})
    assert first == second, "码位集合相同就该得到同一个版本号（顺序不该有影响）"


def test_font_version_changes_when_an_icon_is_added() -> None:
    """多了一个图标（码位集合变了）→ 版本号变 → URL 变。

    这正是「老访客看不到新图标」那个问题的解药。
    """
    before = subset_icons._font_version(b"font-bytes", {0xF2C8})
    after = subset_icons._font_version(b"font-bytes", {0xF2C8, 0xF610})
    assert before != after


def test_font_version_changes_when_the_upstream_font_changes() -> None:
    """换了 Font Awesome 版本（原字体字节变了）→ 版本号也变。"""
    before = subset_icons._font_version(b"font-bytes-v1", {0xF2C8})
    after = subset_icons._font_version(b"font-bytes-v2", {0xF2C8})
    assert before != after


# --- 字体 URL 带版本号 -----------------------------------------------------


def test_font_urls_in_the_css_get_a_version(tmp_path: Path) -> None:
    """裁过的字体，CSS 里的 ``url()`` 得带上 ``?v=``。"""
    public, css, _ = _fake_public(tmp_path)
    subset_icons._patch_css(css, ["fa-solid-900"])

    count = subset_icons._version_font_urls(css, {"fa-solid-900": "abcd1234"})
    assert count == 1, count
    assert "url(../webfonts/fa-solid-900.ttf?v=abcd1234)" in css.read_text(
        encoding="utf-8"
    )


def test_untouched_fonts_keep_their_url(tmp_path: Path) -> None:
    """没被裁的字体（v4compatibility 之类）URL 不动。

    它们的内容不会变，给它们加版本号只是白白让 URL 变一次。
    """
    public, css, _ = _fake_public(tmp_path)
    subset_icons._version_font_urls(css, {"fa-solid-900": "abcd1234"})
    assert "url(../webfonts/fa-v4compatibility.ttf)" in css.read_text(encoding="utf-8")


# --- HTML 里的 CSS 引用要换版本号 -----------------------------------------


def test_html_reference_is_reversioned(tmp_path: Path) -> None:
    """HTML 里那个 ``?v=`` 得被换成「实际发出去的那份 CSS」的哈希。"""
    public, css, page = _fake_public(tmp_path)
    subset_icons._patch_css(css, ["fa-solid-900"])
    subset_icons._version_font_urls(css, {"fa-solid-900": "abcd1234"})

    css_hash = hashlib.sha1(css.read_bytes()).hexdigest()[:8]
    count = subset_icons._reversion_html(public, "libs/awesome/css/all.min.css", css_hash)

    assert count == 1, count
    text = page.read_text(encoding="utf-8")
    assert f"/libs/awesome/css/all.min.css?v={css_hash}" in text, text
    assert "v=0ae47fa8" not in text, "旧版本号还在"


def test_html_version_follows_the_built_css_not_the_source(tmp_path: Path) -> None:
    """整条链：字体变了 → CSS 变了 → HTML 的 ``?v=`` 跟着变。

    这一条是这套修复的**核心断言**：老访客能看到新图标，靠的就是
    「HTML 上的版本号是按**打过补丁的** CSS 算的」。

    少了任何一级，这条都会红：

    * 只改字体不改 CSS → HTML 的版本号不变 → 老访客不取新 CSS；
    * 只改 CSS 不改 HTML → HTML 的版本号不变 → 老访客不取新 CSS。
    """
    public, css, page = _fake_public(tmp_path)

    # 第一次构建：字体里有一个图标
    subset_icons._patch_css(css, ["fa-solid-900"])
    version_1 = subset_icons._font_version(b"font-bytes", {0xF2C8})
    subset_icons._version_font_urls(css, {"fa-solid-900": version_1})
    hash_1 = hashlib.sha1(css.read_bytes()).hexdigest()[:8]
    subset_icons._reversion_html(public, "libs/awesome/css/all.min.css", hash_1)
    assert f"?v={hash_1}" in page.read_text(encoding="utf-8")

    # 第二次构建：多了一个图标（就是「首页新增一个习惯」那回事）
    version_2 = subset_icons._font_version(b"font-bytes", {0xF2C8, 0xF610})
    assert version_2 != version_1, "多一个图标，字体版本号必须变"
    subset_icons._version_font_urls(css, {"fa-solid-900": version_2})
    hash_2 = hashlib.sha1(css.read_bytes()).hexdigest()[:8]
    assert hash_2 != hash_1, "CSS 内容变了，它的哈希必须变"
    subset_icons._reversion_html(public, "libs/awesome/css/all.min.css", hash_2)

    text = page.read_text(encoding="utf-8")
    assert f"?v={hash_2}" in text, text
    assert f"?v={hash_1}" not in text, "旧版本号还在，老访客还是拿不到新 CSS"
    # 字体自己的 URL 也带着新版本号
    assert f"fa-solid-900.ttf?v={version_2}" in css.read_text(encoding="utf-8")


# --- 接线：这个修复得真的在工具里跑 -----------------------------------------


def test_main_wires_both_steps() -> None:
    """``main()`` 里两步都得调 —— 少一步，上面那些断言就只是摆设。

    这里查的是源码里的调用点：工具的 ``main()`` 很长，用「源码里有这两处
    调用」来钉住接线，比在测试里重跑整个构建（要 fontTools）便宜得多。
    """
    text = TOOL.read_text(encoding="utf-8")
    main_body = text[text.index("def main("):]
    assert "_version_font_urls(" in main_body, "main() 没给字体 URL 加版本号"
    assert "_reversion_html(" in main_body, "main() 没重算 HTML 里的 CSS 版本号"


def test_running_the_tool_breaks_the_cache_chain(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """真跑一遍工具（把 fontTools 换成替身），看缓存链是不是真的断了。

    上面那些测试测的是零件；这一条测的是**装配**：CSS 里的字体 URL 带了
    版本号，HTML 里指向 CSS 的版本号又换成了打过补丁的那份 CSS 的哈希。

    fontTools 用替身：site-guard 的 CI 只装了 pytest，真 fontTools 那条
    测试在那边是跳过的（裁剪由 build 那个 job 自己装 fontTools 跑）。
    这里要验的是**接线**，不是裁剪算法本身。
    """
    public, css, page = _fake_public(tmp_path)
    webfonts = public / "libs" / "awesome" / "webfonts"
    font = webfonts / "fa-solid-900.ttf"
    font.write_bytes(b"\0" * 4096)

    # 假 CSS 里要有 fa-search 的规则，主流程才认得出这个图标类
    css.write_text(
        '@font-face{font-family:"FA";font-weight:900;'
        "src:url(../webfonts/fa-solid-900.woff2) format(\"woff2\"),"
        'url(../webfonts/fa-solid-900.ttf) format("truetype")}\n'
        ".fa-search:before{content:\"\\f002\"}\n",
        encoding="utf-8",
    )
    page.write_text(
        '<i class="fas fa-search"></i>'
        '<link rel="stylesheet" href="/libs/awesome/css/all.min.css?v=0ae47fa8">',
        encoding="utf-8",
    )

    # fontTools 替身：码位表就是那一个图标，裁剪就是写一个更小的文件
    monkeypatch.setattr(subset_icons, "_fonttools_ready", lambda: True)
    monkeypatch.setattr(
        subset_icons, "_cmap_codepoints", lambda path: {0xF002}
    )
    monkeypatch.setattr(
        subset_icons,
        "_subset_font",
        lambda src, dst, keep: dst.write_bytes(b"subset"),
    )

    rc = None
    argv = sys.argv
    sys.argv = [
        "subset-icons.py",
        "--public",
        str(public),
        "--css",
        str(css),
        "--theme",
        str(tmp_path / "no-theme"),
    ]
    try:
        rc = subset_icons.main()
    finally:
        sys.argv = argv
    capsys.readouterr()
    assert rc == 0, "工具跑失败了"

    css_text = css.read_text(encoding="utf-8")
    page_text = page.read_text(encoding="utf-8")

    # 一级：字体自己的 URL 带了版本号
    assert re.search(r"fa-solid-900\.ttf\?v=[0-9a-f]{8}", css_text), css_text
    # 二级：HTML 里那个版本号换成了**打过补丁的** CSS 的哈希
    css_hash = hashlib.sha1(css.read_bytes()).hexdigest()[:8]
    assert f"/libs/awesome/css/all.min.css?v={css_hash}" in page_text, page_text
    assert "v=0ae47fa8" not in page_text, "旧版本号还在"


def test_the_ci_step_is_the_one_that_subsets() -> None:
    """CI 里跑的就是这个工具（跑别的工具等于没修）。"""
    workflow = (REPO / ".github" / "workflows" / "deploy-site.yml").read_text(
        encoding="utf-8"
    )
    assert "tools/subset-icons.py" in workflow
