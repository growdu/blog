"""文章页「御剑伴读」的契约。

**背景**：``review/specs/2026-12-10-article-reading-fairy-design.md``——
普通文章页阅读时**左侧**留白里出现御剑加速的仙女陪读，读到文末
切换点赞图并显示「你好厉害」气泡；手机不用悬浮，换成正文之后的紧凑祝贺卡。

**这里守的几件事**：

1. 只在普通文章页——`is_post()` 门禁；关于页、归档页、列表页一概没有；
2. 素材四件齐全且被压过（webp 主 + png 兜底，各 ≤ 300 KB），
   文末图**首屏不加载**（data-src 回填，不写死 src）；
3. 纯装饰——舞台 aria-hidden、alt 空、不吃点击、指针事件关闭；
   但「你好厉害」是真文本，在 aria-hidden 之外；
4. 状态机在源码里钉死：文末哨兵挂在正文内（不拿评论区/页脚判断）、
   触发线 0.70 / 回滚线 0.92 的迟滞带、文末图进入阅读态才预载；
5. 手机隐藏悬浮层、显示祝贺卡，且祝贺卡在评论区**之前**；
6. 仙女钉在**左侧**留白（2026-12-14 用户定的站位，与版式无关，
   不许挪回右边）；
7. ``prefers-reduced-motion`` 下停位移停过渡，状态切换照常。

放在根级 ``tests/``，随 ``site-guard.yml`` 进 CI。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
THEME = REPO / "themes" / "matery"
LAYOUT = THEME / "layout"
PARTIAL = LAYOUT / "_partial"
POST_EJS = LAYOUT / "post.ejs"
POST_DETAIL = PARTIAL / "post-detail.ejs"
TECH_CSS = THEME / "source" / "css" / "tech.css"
IMAGES = THEME / "source" / "images"

#: 素材都别回到原图（1024×1536，2.0 / 2.5 MB）那种体量。
MAX_ASSET_BYTES = 300 * 1024


def _read(path: Path) -> str:
    assert path.is_file(), "找不到 {}".format(path)
    return path.read_text(encoding="utf-8")


def _strip_css_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _tech_css() -> str:
    return _strip_css_comments(_read(TECH_CSS))


def _media_blocks(css: str):
    for m in re.finditer(r"@media([^{]*)\{", css):
        query = m.group(1).strip()
        i = m.end()
        depth = 1
        while i < len(css) and depth:
            if css[i] == "{":
                depth += 1
            elif css[i] == "}":
                depth -= 1
            i += 1
        yield query, css[m.end() : i - 1]


# --- 1. 只在普通文章页 ------------------------------------------------------


def test_the_fairy_is_gated_to_regular_posts():
    """悬浮人物与脚本都在 post.ejs 里，且挂在 ``is_post()`` 门禁下。"""
    text = _read(POST_EJS)
    assert "read-fairy--float" in text, "post.ejs 里没有伴读悬浮人物"
    m = re.search(
        r"<% if \(is_post\(\)\) \{ %>[\s\S]*?read-fairy--float", text)
    assert m, "悬浮人物没有挂在 is_post() 门禁下 —— 关于页等 page 布局也会渲染"


def test_the_fairy_is_not_in_other_templates():
    """伴读标记不许出现在 post.ejs / post-detail.ejs 之外的任何模板里。"""
    offenders = []
    for ejs in sorted(LAYOUT.rglob("*.ejs")):
        rel = ejs.relative_to(REPO).as_posix()
        if rel in ("themes/matery/layout/post.ejs",
                   "themes/matery/layout/_partial/post-detail.ejs"):
            continue
        if "read-fairy" in _read(ejs):
            offenders.append(rel)
    assert not offenders, "伴读装饰泄漏到了别的模板：{}".format(offenders)


def test_the_mobile_card_sits_before_the_comments():
    """祝贺卡必须落在正文卡片之后、评论区（gitalk 等）**之前**。"""
    text = _read(POST_DETAIL)
    card_at = text.find('class="read-fairy-card"')
    assert card_at != -1, "post-detail.ejs 里没有祝贺卡"
    comments_at = text.find("partial('_partial/gitalk-card')")
    assert comments_at != -1, "post-detail.ejs 里找不到评论区调用点"
    assert card_at < comments_at, (
        "祝贺卡跑到评论区后面了 —— 设计要求它在正文与互动内容之间")


# --- 2. 素材 ----------------------------------------------------------------


def test_the_assets_exist_and_are_compressed():
    for name in ("xianxia-fairy-flight", "xianxia-fairy-congrats"):
        webp = IMAGES / (name + ".webp")
        png = IMAGES / (name + ".png")
        for path in (webp, png):
            assert path.is_file(), "缺少 {}".format(path.name)
            size = path.stat().st_size
            assert size <= MAX_ASSET_BYTES, (
                "{} 有 {} KB —— 原图那种体量（2.0 / 2.5 MB）不该再进仓库".format(
                    path.name, size // 1024))


def test_flight_image_loads_upfront_and_congrats_defers():
    """陪读图随页加载；文末图只写 data-src，首屏不加载不解码。"""
    text = _read(POST_EJS)
    assert "xianxia-fairy-flight.webp" in text, "陪读图的 webp 没接上"
    done_block = re.search(
        r'read-fairy__img--done"[\s\S]*?</picture>', text)
    assert done_block, "post.ejs 里找不到文末图的 picture"
    block = done_block.group(0)
    assert 'data-src-webp="' in block and 'data-src="' in block, (
        "文末图没有用 data-src —— 首屏会把第二张图也拉下来解码")
    assert re.search(r'<img width="420" height="630" alt=""', block), (
        "文末图的 <img> 不能带 src，且要写宽高（防布局偏移）")


# --- 3. 纯装饰与可访问文本 --------------------------------------------------


def test_the_stage_is_decorative_but_the_text_is_accessible():
    """图片舞台 aria-hidden、alt 空、无链接；「你好厉害」必须是真文本。"""
    post = _read(POST_EJS)
    assert 'aria-hidden="true"' in post, "悬浮人物的图片舞台没有 aria-hidden"
    assert "你好厉害" in post, "悬浮层气泡里没有祝贺文本"
    detail = _read(POST_DETAIL)
    assert "你好厉害" in detail, "手机祝贺卡里没有祝贺文本"
    assert 'aria-hidden="true"' in detail, "祝贺卡的图片舞台没有 aria-hidden"
    # 祝贺文本不许被塞进 aria-hidden 的舞台里
    stage = re.search(
        r'class="read-fairy-card__stage" aria-hidden="true"([\s\S]*?)</div>',
        detail)
    assert stage and "你好厉害" not in stage.group(1), (
        "祝贺文本被塞进了 aria-hidden 的图片舞台 —— 读屏用户听不到")
    assert "<a " not in post[post.find("read-fairy--float"):], (
        "伴读悬浮层里不许放链接")


def test_the_float_layer_never_swallows_clicks():
    css = _tech_css()
    m = re.search(r"\.read-fairy--float\s*\{([^}]*)\}", css)
    assert m, "tech.css 里没有 .read-fairy--float"
    assert re.search(r"pointer-events:\s*none", m.group(1)), (
        "悬浮人物没有 pointer-events: none —— 它会挡住正文与工具按钮的点击")


# --- 4. 状态机 --------------------------------------------------------------


def test_the_script_pins_the_design_numbers():
    """哨兵挂正文内；触发/回滚/离场三条线与设计一致；文末图有预载。"""
    text = _read(POST_EJS)
    assert "content.appendChild(sentinel)" in text, (
        "文末哨兵不是挂进正文的 —— 不许拿评论区或页脚当判断条件")
    assert "0.70" in text and "0.92" in text, (
        "触发线 0.70 / 回滚线 0.92 的迟滞带没有钉在脚本里")
    assert "-40" in text and "< 20" in text, (
        "离场（文末 -40px）与回归（20px）的迟滞没有钉在脚本里")
    assert "preloadDone" in text, "文末图没有预载逻辑 —— 切换会白屏等图"
    assert "try" in text and "catch" in text, (
        "脚本没有 try/catch —— 装饰失败不许影响正文功能")


def test_the_movement_only_touches_transform():
    """进度下移走 CSS 变量 + transform；关键帧里不许出现 left/top/height。"""
    text = _read(POST_EJS)
    assert "--read-fairy-drift" in text, "脚本没有写进度下移变量"
    css = _tech_css()
    decl = re.search(r"\.read-fairy__stage\s*\{([^}]*)\}", css)
    assert decl, "tech.css 里没有 .read-fairy__stage"
    assert re.search(r"translateY\(var\(--read-fairy-drift", decl.group(1)), (
        "下移不是走 translateY(var(--read-fairy-drift))")
    assert "height" not in decl.group(1) and "top:" not in decl.group(1), (
        "下移动了会触发布局的属性")


def test_narrow_desktops_hide_the_float_fairy():
    """窄屏桌面（< 1670px）悬浮仙女整层退场。

    文章页容器回到「居中 + 1250px 上限」后，两侧留白是
    (视口 − min(90% 视口, 1250px)) / 2，不再恒定 15% —— 更窄的屏上
    左边留白装不下仙女，装饰不许盖住正文或目录（手机档的退场在
    test_phones_swap_the_float_for_the_card 里另有一守）。
    """
    css = _tech_css()
    assert "post-container-toc" not in css, (
        "tech.css 还挂着 main.post-container-toc 选择器 —— 那个类退役了")
    gate = [
        block for query, block in _media_blocks(css)
        if "max-width: 1669px" in query and "read-fairy--float" in block
    ]
    assert gate and re.search(
        r"\.read-fairy--float\s*\{[^}]*display:\s*none", gate[0], re.S), (
        "没有 1670px 以下的宽度闸门 —— 窄屏上仙女会盖住正文")


def test_the_float_fairy_stands_on_the_left():
    """悬浮仙女钉在左侧（2026-12-14 用户定的站位）。

    70% 版式撤回（421d4b73）时把左站位规则连带撤掉了 —— 那是撤多了：
    仙女站在哪边与版式无关。钉死三件事：基准 ``left: 18px`` 且不许
    再出现 ``right:`` 定位；离场向左滑；气泡跟着锚右缘、朝右开口。
    """
    css = _tech_css()
    m = re.search(r"\.read-fairy--float\s*\{([^}]*)\}", css)
    assert m, "tech.css 里没有 .read-fairy--float"
    block = m.group(1)
    assert re.search(r"\bleft\s*:\s*18px", block), (
        "悬浮仙女不在左侧（left: 18px）—— 站位丢了")
    assert not re.search(r"\bright\s*:", block), (
        "悬浮仙女又挪回右边了 —— 左侧是 2026-12-14 定的站位")
    gone = re.search(
        r"\.read-fairy--float\.read-fairy--gone\s*\{([^}]*)\}", css)
    assert gone and "translateX(-48px)" in gone.group(1), (
        "离场不是向左滑出 —— 仙女在左，往右滑是冲着正文去的")
    bubble = re.search(r"\.read-fairy__bubble\s*\{([^}]*)\}", css)
    assert bubble, "tech.css 里没有气泡规则"
    bub = bubble.group(1)
    assert re.search(r"\bright\s*:\s*0", bub) and not re.search(r"\bleft\s*:", bub), (
        "气泡没跟着换边 —— 仙女在左，气泡得锚舞台右缘、朝右开口")
    assert "border-radius: 12px 12px 2px 12px" in bub, (
        "气泡尾巴不在右下角 —— 尾巴要指着仙女的头")


# --- 5. 手机档 --------------------------------------------------------------


def test_phones_swap_the_float_for_the_card():
    css = _tech_css()
    phone = [
        block for query, block in _media_blocks(css)
        if "max-width: 992px" in query and "read-fairy--float" in block
    ]
    assert phone and re.search(
        r"\.read-fairy--float\s*\{[^}]*display:\s*none", phone[0], re.S), (
        "手机那一档没有隐藏悬浮人物")
    wide = [
        block for query, block in _media_blocks(css)
        if "min-width: 993px" in query and "read-fairy-card" in block
    ]
    assert wide and re.search(
        r"\.read-fairy-card\s*\{[^}]*display:\s*none", wide[0], re.S), (
        "桌面端没有隐藏祝贺卡 —— 卡和悬浮人物会同时出现")
    card_css = re.search(r"\.read-fairy-card\s*\{([^}]*)\}", css)
    assert card_css and re.search(r"display:\s*flex", card_css.group(1)), (
        "祝贺卡不是 flex 并排布局（320px 视口要放得下图文）")


def test_the_card_image_is_lazy():
    """祝贺卡在正文之后，图片必须 lazy —— 长文不提前拉这张图。"""
    text = _read(POST_DETAIL)
    card_block = re.search(
        r'class="read-fairy-card"[\s\S]*?</div>\s*<p class="read-fairy-card__text">',
        text)
    assert card_block, "post-detail.ejs 里的祝贺卡结构不完整"
    assert 'loading="lazy"' in card_block.group(0), (
        "祝贺卡图片没有 loading=\"lazy\" —— 长文会在首屏就拉这张图")


# --- 6. 减少动态效果 --------------------------------------------------------


def test_reduced_motion_stops_the_movement_but_not_the_states():
    css = _tech_css()
    relaxed = [
        block for query, block in _media_blocks(css)
        if "prefers-reduced-motion: reduce" in query
    ]
    assert relaxed, "没有 prefers-reduced-motion 那一档"
    assert any(
        re.search(r"\.read-fairy__stage\s*\{[^}]*transform:\s*none", block, re.S)
        for block in relaxed
    ), "减少动态偏好下飞行下移没停"
    # 状态切换（换点赞图）不许被停掉：done 态的透明度切换不在此档里被关掉
    for block in relaxed:
        assert not re.search(
            r"\.read-fairy__img[^{]*\{[^}]*opacity", block, re.S), (
            "减少动态那一档把图片切换也关了 —— 到文末还要换成点赞图")
