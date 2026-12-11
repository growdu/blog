"""段 C：按事务号归并的槽位模板。

上面三行是三个事务各自的槽。每读一条 WAL 记录，就按它带的事务号
落进对应那一行——记录被别的行隔开也不影响，因为槽是按号分的。

版式在代码里，**这一期的槽、事务编号与文案在契约里**（`Scene.params`）。

**竖版（1080×1920）**：横版是一条槽里横向排开「槽头 + 记录芯片」，
竖版把每个槽改成一张整宽的卡片——槽头（事务编号 + 事务号）在卡片上面，
落进来的记录芯片排在卡片下面一行，从左往右按落槽顺序长出来
（见 `pyv/scene_layout.py` 的三条规矩）。
"""
from __future__ import annotations

from pyv import easing
from pyv import layout
from pyv import scene_layout
from pyv.draw import rounded_rect, stroke_rect, text, text_box_width
from pyv.palette import COLORS
from pyv.params import Params

REQUIRED = ("title", "buffer_label", "txn_ids", "txn_xids", "xid_prefix",
            "records", "slot_label", "caption")

# 每个事务一个颜色：槽、落进去的记录、事务号标签用同一个颜色。
MARKER_COLORS = ("#F6AD55", "#4FD1C5", "#8FAADC")

# 第 i 条记录在场景进度上的落槽时刻
#
# **收得快一点**：原来第六条记录要到 t=0.80 才亮齐，而这一段
# 「事务号是唯一的归并依据」这句收束句没有出场的时间，只能从 t=0
# 就写死着——观众先读到结论，再等证据。
# 现在第六条记录 t=0.53 亮齐，收束句随后浮出，亮透之后还剩三秒多。
RECORD_DELAY = 0.06
RECORD_STEP = 0.06
RECORD_SPEED = 6.0

# 槽内一块记录芯片的宽度与间距
#: 芯片的**最小**宽度。实际宽度还要按最长的那个操作名反算
#: （见 `chip_width`）——操作名是数据，写死的宽度遇上更长的字就溢出。
CHIP_W_RATIO = 0.062
CHIP_GAP_RATIO = 0.008
#: 芯片里的字与芯片边缘的留白。
CHIP_PADDING = 12.0
#: 芯片里的字有多大。
CHIP_TEXT_SIZE = 28


def chip_width(ctx, ops, w: int) -> float:
    """一块记录芯片该有多宽。

    **按最长的操作名反算，字放不下就把芯片加宽**：操作名是数据，
    长短不一（提交那两个字比插入宽）——字号一样时缩字会让这一行参差；
    加宽芯片则是一排一样宽，节奏不变。最小宽度仍是 `CHIP_W_RATIO`。
    """
    need = text_box_width(ctx, ops, CHIP_TEXT_SIZE, bold=True,
                          padding=CHIP_PADDING)
    return max(w * CHIP_W_RATIO, need)


def slot_index(txn_ids: list[str], txn_id: str) -> int:
    """某个事务落在第几个槽。找不到时返回 -1。"""
    try:
        return txn_ids.index(txn_id)
    except ValueError:
        return -1


def _record_appear(t: float, index: int) -> float:
    """第 index 条记录的不透明度。"""
    return easing.ease_out_cubic(
        max(0.0, min(1.0,
                     (t - RECORD_DELAY - RECORD_STEP * index) * RECORD_SPEED)))


def closing_ready(count: int) -> float:
    """收束句最早能出场的时刻：最后一条记录落槽之后。"""
    return RECORD_DELAY + RECORD_STEP * max(0, count - 1) + 1.0 / RECORD_SPEED


def render(ctx, t: float, w: int, h: int, params=None) -> None:
    p = Params(params, "s03")
    if h > w:
        _render_vertical(ctx, t, w, h, p)
        return

    txn_ids = [str(x) for x in p["txn_ids"]]
    xids = [str(x) for x in p["txn_xids"]]
    # 每条记录是 [位置, 事务, 操作]
    records = [(str(row[0]), str(row[1]), str(row[2])) for row in p["records"]]

    text(ctx, p["title"], w * 0.06, h * 0.145, 58, COLORS["primary"], bold=True)

    # ---- 槽位区 ----
    left = w * 0.06
    right = w * 0.94
    # 行区的高度是**按底部留白倒推的**：第三行的底边必须离段尾那句
    # 结论（h*0.86，44 px 字顶约 h*0.824）留出空当——之前行高设到
    # h*0.145，第三行底边落在 h*0.845，结论句的上半截压在面板上，
    # 面板的描边横穿字头。
    row_top = h * 0.275
    row_h = h * 0.13
    row_gap = h * 0.05
    chip_w = chip_width(ctx, [op for _, _, op in records], w)
    chip_gap = w * CHIP_GAP_RATIO
    label_w = w * 0.15

    text(ctx, p["buffer_label"], left, h * 0.235, 36, COLORS["accent"], bold=True)
    text(ctx, p["slot_label"], left + w * 0.16, h * 0.235, 32, COLORS["secondary"])

    for index, txn_id in enumerate(txn_ids):
        color = MARKER_COLORS[index % len(MARKER_COLORS)]
        y = row_top + index * (row_h + row_gap)
        rounded_rect(ctx, left, y, right - left, row_h, 14, "#F2F5F9")
        stroke_rect(ctx, left, y, right - left, row_h, 14, "#DCE1E8", 3, 0.9)

        # 槽头：事务编号 + 事务号
        rounded_rect(ctx, left + w * 0.015, y + row_h * 0.26, w * 0.055,
                     row_h * 0.48, 9, color)
        text(ctx, txn_id, left + w * 0.0425, y + row_h * 0.60, 34, "#FFFFFF",
             anchor="center", bold=True)
        text(ctx, f"{p['xid_prefix']} {xids[index]}", left + w * 0.082,
             y + row_h * 0.60, 32, COLORS["primary"], bold=True)

    # ---- 记录按事务号落进各自的槽 ----
    for index, (position, txn_id, op) in enumerate(records):
        appear = _record_appear(t, index)
        slot = slot_index(txn_ids, txn_id)
        if slot < 0:
            continue
        color = MARKER_COLORS[slot % len(MARKER_COLORS)]
        y = row_top + slot * (row_h + row_gap)

        # 同一个事务的第几条记录
        order = sum(
            1 for prev in records[:index]
            if prev[1] == txn_id
        )
        x = left + label_w + order * (chip_w + chip_gap)
        chip_y = y + row_h * 0.26
        chip_h = row_h * 0.48
        rounded_rect(ctx, x, chip_y, chip_w, chip_h, 9, color, alpha=appear)
        text(ctx, op, x + chip_w / 2, chip_y + chip_h * 0.70, CHIP_TEXT_SIZE,
             "#FFFFFF", anchor="center", bold=True, alpha=appear)

    # 收束句等最后一条记录落槽再落下来
    closing = layout.closing_alpha(t, closing_ready(len(records)))
    text(ctx, p["caption"], w * 0.06, h * 0.86, 44, COLORS["primary"],
         alpha=closing)


def _render_vertical(ctx, t: float, w: int, h: int, p: Params) -> None:
    """竖版：一个事务一张整宽卡片，槽头在上、落进来的记录在下。

    横版是一个槽占一条横带，槽头与记录芯片并排；竖版把槽改成卡片，
    槽头（事务编号 + 事务号）排在卡片上面一行，落进来的记录芯片
    排在下面一行——记录按落槽顺序从左往右长出来。
    """
    txn_ids = [str(x) for x in p["txn_ids"]]
    xids = [str(x) for x in p["txn_xids"]]
    records = [(str(row[0]), str(row[1]), str(row[2])) for row in p["records"]]

    left = scene_layout.content_left(w)
    full_w = scene_layout.content_width(w)

    scene_layout.title(ctx, p["title"], w, h)

    scene_layout.line(ctx, p["buffer_label"], left, 250, 600, 42,
                      COLORS["accent"], bold=True)
    scene_layout.line(ctx, p["slot_label"], left + full_w, 250, 400, 34,
                      COLORS["secondary"], anchor="right")

    # ---- 一个事务一个槽 ----
    card_h = 250
    card_gap = 45
    card_y0 = 300
    for index, txn_id in enumerate(txn_ids):
        color = MARKER_COLORS[index % len(MARKER_COLORS)]
        card_y = card_y0 + index * (card_h + card_gap)
        rounded_rect(ctx, left, card_y, full_w, card_h, 14, "#F2F5F9")
        stroke_rect(ctx, left, card_y, full_w, card_h, 14, "#DCE1E8", 3, 0.9)

        # 槽头：事务编号 + 事务号
        rounded_rect(ctx, left + 24, card_y + 26, 120, 58, 9, color)
        scene_layout.line(ctx, txn_id, left + 84, card_y + 66, 100, 34,
                          "#FFFFFF", bold=True, anchor="center")
        scene_layout.line(ctx, f"{p['xid_prefix']} {xids[index]}", left + 168,
                          card_y + 66, 400, 34, COLORS["primary"], bold=True)

    # ---- 记录按事务号落进各自的槽 ----
    chip_w, chip_h, chip_gap = 250, 86, 26
    for index, (position, txn_id, op) in enumerate(records):
        appear = _record_appear(t, index)
        slot = slot_index(txn_ids, txn_id)
        if slot < 0:
            continue
        color = MARKER_COLORS[slot % len(MARKER_COLORS)]
        card_y = card_y0 + slot * (card_h + card_gap)

        # 同一个事务的第几条记录
        order = sum(
            1 for prev in records[:index]
            if prev[1] == txn_id
        )
        x = left + 24 + order * (chip_w + chip_gap)
        chip_y = card_y + 120
        rounded_rect(ctx, x, chip_y, chip_w, chip_h, 9, color, alpha=appear)
        scene_layout.line(ctx, op, x + chip_w / 2, chip_y + chip_h * 0.68,
                          chip_w - 30, 34, "#FFFFFF", bold=True,
                          alpha=appear, anchor="center")

