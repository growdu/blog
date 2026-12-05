"""首页那条「七个习惯」：内容在数据文件里，模板只负责画。

**为什么要有这一条**

首页正文是三段（2026-12-04 起）：

    统计条   「这站有多少东西」
    习惯条   「这站想让你养成什么」
    学习路径 「从哪儿开始」

中间那段说的是这个站真正想传的东西：学习、编程、看源码、调试、跑起来、
产品化 —— 外加第七件，**让前六件都变成 AI 自动化**。前六件是手艺，
第七件是杠杆，所以第七格在版面上是加宽、带强调色的那一格。

**守什么**

1. 文案在 ``data/habits.json`` 里，**不在模板里** —— 改文案不用碰主题；
2. 模板从 ``site.data.habits`` 读，不硬编码；
3. 七格的顺序固定，第 7 格是 AI 且是收口的那一格；
4. 那一段夹在统计条与学习路径**之间**，且不带 ``data-aos``。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HABITS_JSON = REPO / "data" / "habits.json"
HABITS_EJS = REPO / "themes" / "matery" / "layout" / "_partial" / "habits.ejs"
HOME_CONTENT = REPO / "themes" / "matery" / "layout" / "_partial" / "home-content.ejs"
SYNC_HEXO = REPO / "tools" / "sync-hexo.py"


def _habits() -> dict:
    return json.loads(HABITS_JSON.read_text(encoding="utf-8"))


def _strip_comments(text: str) -> str:
    """去掉 EJS 注释 —— ``<%# ... %>`` 与 ``<%/* ... %>`` 两种。

    注释里提到「习惯」「data-aos」不算真的用了它们。
    """
    text = re.sub(r"<%#.*?%>", "", text, flags=re.S)
    return re.sub(r"<%/\*.*?\*/", "", text, flags=re.S)


def test_the_habits_table_has_seven_steps_in_order() -> None:
    """七格，序号 1..7，最后一格是 AI。"""
    data = _habits()
    steps = data["steps"]

    assert [s["index"] for s in steps] == list(range(1, 8)), (
        "七格的序号必须是 1..7，当前是 {}".format([s["index"] for s in steps])
    )
    assert steps[-1]["verb"] == "AI", "第七格是 AI —— 前六格是手艺，第七格是杠杆"
    assert steps[-1].get("capstone") is True, (
        "第七格要标成 capstone —— 版面上它得是加宽、带强调色的那一格"
    )
    assert sum(1 for s in steps if s.get("capstone")) == 1, "只有第七格是收口的那一格"


def test_every_habit_has_a_verb_a_hint_and_a_destination() -> None:
    """每一格都要有动作、做法、去处 —— 少一样就是一句空话。"""
    for step in _habits()["steps"]:
        for key in ("verb", "hint", "href", "icon"):
            assert step.get(key), "第 {} 格少了 {}".format(step["index"], key)
        assert step["href"].startswith("/"), (
            "第 {} 格的 href 要是站内绝对路径：{}".format(step["index"], step["href"])
        )


def test_the_template_reads_the_data_instead_of_hardcoding_it() -> None:
    """模板从 ``site.data.habits`` 读，文案不在模板里。

    硬编码的话，改一句文案就得动主题模板；而且模板里的七格会跟
    ``data/habits.json`` 各说各话 —— 页面上是七个习惯，数据表里是六个。
    """
    text = _strip_comments(HABITS_EJS.read_text(encoding="utf-8"))

    assert "site.data.habits" in text, "模板没有读 site.data.habits"
    for verb in ("学习", "编程", "看源码", "调试", "跑起来", "产品化"):
        assert verb not in text, "模板里硬编码了「{}」—— 文案该住在 data/habits.json".format(verb)


def test_the_data_file_is_copied_into_the_hexo_data_dir() -> None:
    """``data/habits.json`` 得被复制到 ``source/_data/``，hexo 才挂得上。

    hexo 只把 ``source/_data/`` 里的 json 挂到 ``site.data`` 上。不复制的话，
    模板里 ``site.data.habits`` 永远是 undefined —— 首页那条带子整个不渲染，
    而且不报错（跟学习路径面板一个待遇）。
    """
    sync = SYNC_HEXO.read_text(encoding="utf-8")

    assert "copy_habits_snapshot" in sync, "sync-hexo.py 里没有复制习惯表的函数"
    assert re.search(r"copy_habits_snapshot\(\)", sync.split("def main(")[-1]), (
        "copy_habits_snapshot() 没有在 main() 里被调用 —— 复制不会发生"
    )
    assert "data/habits.json" in sync, "复制函数找的不是 data/habits.json"


def test_the_habit_band_sits_between_the_stats_bar_and_the_learning_path() -> None:
    """顺序是：统计条 → 习惯条 → 学习路径。

    少了中间那条，前后是断的 —— 读者看到一堆赛道，不知道该拿它们干什么。
    """
    text = HOME_CONTENT.read_text(encoding="utf-8")

    stats_at = text.find("stats-banner")
    habits_at = text.find("partial('_partial/habits')")
    learning_at = text.find("partial('_partial/learning-path')")

    assert habits_at != -1, "首页没有渲染习惯条"
    assert stats_at < habits_at < learning_at, (
        "首页从上到下应该是：统计条 → 习惯条 → 学习路径"
    )


def test_the_habit_band_has_no_aos_animation() -> None:
    """这一段不带 ``data-aos``。

    AOS 的 fade-up 会把内容整体往下挪 100px 再淡入 —— 那 100px 让页面在
    动画期间比视口高出一截，滚动条会闪一下、内容会跳一下。首页是
    「正好一屏」的固定版面，不要这种入场动画。
    """
    text = _strip_comments(HABITS_EJS.read_text(encoding="utf-8"))

    assert "data-aos" not in text, "习惯条带上了 data-aos —— 一屏版面不要入场动画"
