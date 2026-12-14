"""公众号图片合规处理、自动封面卡生成与单轮去重上传。

- 正文图片（``media/uploadimg``）：只接受 JPG/PNG 且单张 ≤ 1 MB。WebP/BMP/GIF 或
  超大 PNG/JPG 自动经 Pillow 转码压缩；SVG 显式拒绝（微信接口不支持）。
- 封面图（``material/add_material``）：裁成 900×383（2.35:1）标准头图。
- 自动封面卡：文章未指定封面时，用 Pillow 绘制 900×383 深色技术风封面卡（含合集名、
  发布序号如 ``L14.01`` 与自动换行的中文标题）。同一组输入产出逐字节相同的 JPEG，
  确保 ``cover_sha256`` 与 ``content_sha256`` 在重跑时完全稳定。
"""

from __future__ import annotations

import hashlib
import io
import os
from dataclasses import dataclass
from typing import Any

BODY_IMAGE_HARD_LIMIT = 1024 * 1024  # 1 MB（微信 media/uploadimg 硬限）
BODY_IMAGE_TARGET_BYTES = 960 * 1024  # 留余量避免边界误差
COVER_WIDTH = 900
COVER_HEIGHT = 383

# 跨平台常见中文字体，按清晰度排序。
_CJK_FONT_CANDIDATES = (
    # macOS
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/STHeiti Light.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Supplemental/Songti.ttc",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/Library/Fonts/Arial Unicode.ttf",
    # Linux
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    # Windows
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
)

# 6 套深色底 + 高对比度点缀色，按合集 ID 确定性分配。
_COVER_PALETTES = (
    ((15, 23, 42), (30, 41, 59), (56, 189, 248)),  # 深海蓝 + 天青
    ((17, 24, 39), (31, 41, 55), (52, 211, 153)),  # 暗岩灰 + 翠绿
    ((24, 24, 27), (39, 39, 42), (251, 146, 60)),  # 炭黑 + 琥珀橙
    ((19, 21, 38), (35, 39, 68), (167, 139, 250)),  # 靛青 + 薰衣草紫
    ((15, 31, 35), (25, 51, 57), (45, 212, 191)),  # 深墨青 + 碧青
    ((28, 25, 23), (47, 41, 38), (244, 114, 182)),  # 暖炭 + 玫瑰粉
)


class ImagePrepareError(Exception):
    """图片格式不受支持、损坏或压缩后仍超限。"""


@dataclass(frozen=True)
class PreparedImage:
    """准备就绪、可直接传给微信接口的图片字节与摘要。"""

    data: bytes
    filename: str
    sha256: str
    content_type: str


def _import_pil() -> tuple[Any, Any, Any]:
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError as exc:  # pragma: no cover
        raise ImagePrepareError(
            "需要 Pillow 处理图片或生成自动封面：请安装 pillow（pip install pillow）"
        ) from exc
    return Image, ImageDraw, ImageFont


def _is_svg(data: bytes, path: str) -> bool:
    if path.lower().endswith(".svg"):
        return True
    head = data[:512].lstrip().lower()
    return head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in head)


def _sniff_native_wechat_format(data: bytes) -> tuple[str, str] | None:
    """微信 ``media/uploadimg`` 原生接受 JPG 与 PNG。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    return None


def _flatten_rgb(img: Any) -> Any:
    Image, _, _ = _import_pil()
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[-1])
        return bg
    return img.convert("RGB")


def _encode_jpeg_under_limit(img: Any, max_bytes: int) -> bytes:
    Image, _, _ = _import_pil()
    rgb = _flatten_rgb(img)
    current = rgb
    for _scale_round in range(5):
        for quality in (90, 82, 74, 65, 55):
            buf = io.BytesIO()
            current.save(buf, format="JPEG", quality=quality, optimize=True)
            data = buf.getvalue()
            if len(data) <= max_bytes:
                return data
        w, h = current.size
        if max(w, h) <= 480:
            break
        current = current.resize(
            (max(1, int(w * 0.8)), max(1, int(h * 0.8))),
            Image.Resampling.LANCZOS,
        )
    raise ImagePrepareError(f"图片压缩缩放后仍超过 {max_bytes} 字节上限")


def prepare_body_image(
    path: str,
    *,
    max_bytes: int = BODY_IMAGE_HARD_LIMIT,
    target_bytes: int = BODY_IMAGE_TARGET_BYTES,
) -> PreparedImage:
    """校验并按需转码/压缩正文图片，返回符合微信 ``media/uploadimg`` 要求的字节。"""
    if not os.path.isfile(path):
        raise ImagePrepareError(f"正文图片不存在：{path}")
    with open(path, "rb") as fh:
        raw = fh.read()
    if not raw:
        raise ImagePrepareError(f"正文图片为空文件：{path}")
    if _is_svg(raw, path):
        raise ImagePrepareError(f"微信正文图片不支持 SVG：{path}（请先转为 PNG）")

    native = _sniff_native_wechat_format(raw)
    stem = os.path.splitext(os.path.basename(path))[0] or "image"
    if native is not None and len(raw) <= max_bytes:
        ext, ctype = native
        sha = hashlib.sha256(raw).hexdigest()
        return PreparedImage(
            data=raw, filename=f"{stem}{ext}", sha256=sha, content_type=ctype
        )

    Image, _, _ = _import_pil()
    try:
        with Image.open(io.BytesIO(raw)) as img:
            img.load()
            # 图表或透明图优先尝试优化 PNG，保持文字锐利；仍超限再转白底 JPEG
            if img.format == "PNG" or img.mode in ("RGBA", "LA", "P"):
                buf = io.BytesIO()
                img.save(buf, format="PNG", optimize=True)
                png_bytes = buf.getvalue()
                if len(png_bytes) <= min(max_bytes, target_bytes):
                    sha = hashlib.sha256(png_bytes).hexdigest()
                    return PreparedImage(
                        data=png_bytes,
                        filename=f"{stem}.png",
                        sha256=sha,
                        content_type="image/png",
                    )
            jpeg_bytes = _encode_jpeg_under_limit(img, min(max_bytes, target_bytes))
    except ImagePrepareError:
        raise
    except Exception as exc:
        raise ImagePrepareError(f"无法解码或转换图片 {path}：{exc}") from exc

    sha = hashlib.sha256(jpeg_bytes).hexdigest()
    return PreparedImage(
        data=jpeg_bytes,
        filename=f"{stem}.jpg",
        sha256=sha,
        content_type="image/jpeg",
    )


def prepare_cover_image(
    path: str,
    *,
    width: int = COVER_WIDTH,
    height: int = COVER_HEIGHT,
    max_bytes: int = BODY_IMAGE_TARGET_BYTES,
) -> PreparedImage:
    """把指定封面图居中裁成标准 900×383（2.35:1）JPEG，满足永久素材大小要求。"""
    if not os.path.isfile(path):
        raise ImagePrepareError(f"封面图片不存在：{path}")
    with open(path, "rb") as fh:
        raw = fh.read()
    if _is_svg(raw, path):
        raise ImagePrepareError(f"封面图片不支持 SVG：{path}")

    Image, _, _ = _import_pil()
    try:
        with Image.open(io.BytesIO(raw)) as img:
            img.load()
            rgb = _flatten_rgb(img)
            src_w, src_h = rgb.size
            target_ratio = width / height
            src_ratio = src_w / max(1, src_h)
            if src_ratio > target_ratio:
                new_w = int(round(src_h * target_ratio))
                left = max(0, (src_w - new_w) // 2)
                cropped = rgb.crop((left, 0, left + new_w, src_h))
            else:
                new_h = int(round(src_w / target_ratio))
                top = max(0, (src_h - new_h) // 2)
                cropped = rgb.crop((0, top, src_w, top + new_h))
            resized = cropped.resize((width, height), Image.Resampling.LANCZOS)
            jpeg_bytes = _encode_jpeg_under_limit(resized, max_bytes)
    except ImagePrepareError:
        raise
    except Exception as exc:
        raise ImagePrepareError(f"封面图片处理失败（{path}）：{exc}") from exc

    sha = hashlib.sha256(jpeg_bytes).hexdigest()
    return PreparedImage(
        data=jpeg_bytes,
        filename=f"cover-{sha[:12]}.jpg",
        sha256=sha,
        content_type="image/jpeg",
    )


def find_cjk_font() -> str | None:
    """找一个本机可用的中文字体路径；没有则返回 None（退回 Pillow 默认字体）。"""
    for candidate in _CJK_FONT_CANDIDATES:
        if os.path.isfile(candidate):
            return candidate
    return None


def _load_font(font_path: str | None, size: int) -> Any:
    _, _, ImageFont = _import_pil()
    if font_path:
        try:
            return ImageFont.truetype(font_path, size)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # pragma: no cover - older Pillow
        return ImageFont.load_default()


def _wrap_text(
    draw: Any, text: str, font: Any, max_width: int, max_lines: int
) -> list[str]:
    """按像素宽度逐字折行，兼顾中英文混排；超出行数时末行尾补省略号。"""
    cleaned = " ".join((text or "").split())
    if not cleaned:
        return []
    lines: list[str] = []
    buf = ""
    for ch in cleaned:
        trial = buf + ch
        if draw.textlength(trial, font=font) <= max_width or not buf:
            buf = trial
        else:
            lines.append(buf.rstrip())
            buf = ch.lstrip()
    if buf:
        lines.append(buf.rstrip())

    if len(lines) <= max_lines:
        return lines
    kept = lines[:max_lines]
    tail = kept[-1]
    while tail and draw.textlength(tail + "…", font=font) > max_width:
        tail = tail[:-1]
    kept[-1] = (tail or kept[-1][:1]) + "…"
    return kept


def generate_cover_card(
    collection_title: str,
    order_label: str,
    article_title: str,
    *,
    series_title: str = "",
    collection_id: str = "",
    footer: str = "growdu.cn",
    width: int = COVER_WIDTH,
    height: int = COVER_HEIGHT,
) -> PreparedImage:
    """确定性绘制 900×383 公众号封面卡（含合集标签、发布顺序号与中文主标题）。"""
    Image, ImageDraw, _ = _import_pil()
    seed = (collection_id or collection_title or "default").encode("utf-8")
    palette_idx = int(hashlib.sha256(seed).hexdigest()[:8], 16) % len(_COVER_PALETTES)
    bg_dark, panel_color, accent = _COVER_PALETTES[palette_idx]

    img = Image.new("RGB", (width, height), bg_dark)
    draw = ImageDraw.Draw(img)

    # 背景装饰：微弱斜向几何块 + 左侧色条，避免纯单色死板
    draw.rectangle([0, 0, 14, height], fill=accent)
    draw.polygon(
        [(width - 260, 0), (width, 0), (width, height), (width - 140, height)],
        fill=panel_color,
    )
    draw.line(
        [(48, height - 66), (width - 48, height - 66)], fill=(71, 85, 105), width=1
    )

    font_path = find_cjk_font()
    badge_font = _load_font(font_path, 22)
    order_font = _load_font(font_path, 22)
    footer_font = _load_font(font_path, 19)

    # 顶栏：合集胶囊 + 发布顺序号（如 L14.01）
    x_cursor = 52
    top_y = 42
    if collection_title:
        text_w = int(draw.textlength(collection_title, font=badge_font))
        pill_w = min(width - 260, text_w + 32)
        draw.rounded_rectangle(
            [x_cursor, top_y, x_cursor + pill_w, top_y + 40],
            radius=8,
            fill=accent,
        )
        draw.text(
            (x_cursor + 16, top_y + 7),
            collection_title,
            fill=(15, 23, 42),
            font=badge_font,
        )
        x_cursor += pill_w + 18

    if order_label:
        order_w = int(draw.textlength(order_label, font=order_font))
        draw.rounded_rectangle(
            [x_cursor, top_y, x_cursor + order_w + 28, top_y + 40],
            radius=8,
            outline=accent,
            width=2,
        )
        draw.text((x_cursor + 14, top_y + 7), order_label, fill=accent, font=order_font)

    # 主标题：按字数自动挑字号（46 → 40 → 34），最多三行
    max_text_w = width - 110
    chosen_font = _load_font(font_path, 46)
    lines = _wrap_text(draw, article_title, chosen_font, max_text_w, max_lines=3)
    for size in (46, 40, 34):
        cand_font = _load_font(font_path, size)
        cand_lines = _wrap_text(draw, article_title, cand_font, max_text_w, max_lines=3)
        chosen_font, lines = cand_font, cand_lines
        if len(cand_lines) <= 2 or (size == 34):
            break

    line_height = int(getattr(chosen_font, "size", 36) * 1.42)
    block_h = line_height * max(1, len(lines))
    start_y = max(106, 106 + (196 - block_h) // 2)
    for idx, line in enumerate(lines):
        draw.text(
            (52, start_y + idx * line_height),
            line,
            fill=(248, 250, 252),
            font=chosen_font,
        )

    # 底部：系列名 + 站点签名
    left_footer = series_title.strip()
    if left_footer:
        draw.text(
            (52, height - 50), left_footer[:36], fill=(148, 163, 184), font=footer_font
        )
    if footer:
        fw = int(draw.textlength(footer, font=footer_font))
        draw.text(
            (width - 52 - fw, height - 50),
            footer,
            fill=(148, 163, 184),
            font=footer_font,
        )

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88, optimize=True)
    jpeg_bytes = buf.getvalue()
    sha = hashlib.sha256(jpeg_bytes).hexdigest()
    return PreparedImage(
        data=jpeg_bytes,
        filename=f"cover-{sha[:12]}.jpg",
        sha256=sha,
        content_type="image/jpeg",
    )


class ImageUploader:
    """单次上传运行内的图片去重上传器（按处理后字节的 SHA-256 复用结果）。"""

    def __init__(self, client: Any):
        self.client = client
        self._body_url_by_sha: dict[str, str] = {}
        self._cover_id_by_sha: dict[str, str] = {}

    def upload_body(self, prepared: PreparedImage) -> str:
        cached = self._body_url_by_sha.get(prepared.sha256)
        if cached is not None:
            return cached
        url = self.client.upload_body_image(prepared.data, prepared.filename)
        self._body_url_by_sha[prepared.sha256] = url
        return url

    def upload_cover(self, prepared: PreparedImage) -> str:
        cached = self._cover_id_by_sha.get(prepared.sha256)
        if cached is not None:
            return cached
        media_id = self.client.upload_cover_material(prepared.data, prepared.filename)
        self._cover_id_by_sha[prepared.sha256] = media_id
        return media_id
