"""逐像素基准必须记下它是在**什么环境**上抓的。

**背景**
------
`tests/test_contract.py` 里那条逐像素守卫，早先只按「字体族名」和「平台名」
判断基准适不适用于当前机器。

这个前提是错的。2026-12-04 实测：**字体族名相同、平台相同**，两台机器
渲出来的像素仍然可以不同——`s06_outro`（唯一画栅格素材：落版头像 JPEG）
那一段在基线抓取时与重抓时算出两个不同的哈希。

逐项排除过：场景代码逐字节相同、头像素材 sha256 相同、字体文件装哪一版
都算同一个哈希、Pillow 11.3 与 13.0 / numpy 1.26 与 2.5 的栅格素材转 BGRA
结果逐字节相同。剩下的只有系统那一层（CoreText 字形栅格化、ImageIO 的
JPEG 解码），随 macOS 版本而异。

**这条守卫盯什么**
-----------------
1. 基线里必须记着**环境指纹**——没记的基准，将来在别的机器上会红得莫名其妙；
2. 环境指纹对不上时，比像素的那条测试要**跳过并说清差在哪**，
   而不是比出噪声说「画面变了」；
3. 环境指纹的**键是稳定的**——基线里有的键，当前环境也要能取到，
   取不到说明探测代码改了键名，比对会静默失效。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from pyv import pixel_env

FIXTURES = Path(__file__).parent / "fixtures"
BASELINE = FIXTURES / "scene_baseline.json"


def _capture() -> dict:
    return json.loads(BASELINE.read_text(encoding="utf-8"))["capture"]


def test_the_baseline_records_its_environment():
    """基准必须记下抓取时的环境指纹。

    没有它，基准就只认「字体族名 + 平台名」，而在同字体同平台的不同
    macOS 版本上，栅格素材那一段的像素是不一样的——那时这条守卫会报
    「画面变了」，把人引向错误的结论。
    """
    env = _capture().get("env")
    assert env, (
        "基线里没有环境指纹（capture.env）——"
        "重抓：python3 scripts/capture_scene_baseline.py"
    )
    assert env.get("platform"), "环境指纹里缺 platform"
    assert env.get("cairo"), "环境指纹里缺 cairo 版本"


def test_the_environment_fingerprint_keys_are_stable():
    """键名变了，比对会静默失效——所以键必须与生产代码对得上。"""
    env = _capture().get("env") or {}
    current = pixel_env.capture_env()
    missing = [key for key in env if key not in current]
    assert not missing, (
        "基线里的环境指纹有当前环境取不到的键 %s——"
        "比对时这些键会被当成「没差异」，静默失效" % missing)


def test_the_current_machine_matches_the_baseline_environment():
    """当前机器与基准的环境对得上。

    对不上是**正常**的（换了一台 macOS），但那时比像素的测试会跳过——
    这条守卫提醒你：这条基准在这台机器上没生效，别把它当成「画面没变」。
    """
    env = _capture().get("env") or {}
    differences = pixel_env.diff(env, pixel_env.capture_env())
    if differences:
        pytest.skip(
            "当前环境与基准抓取时的环境不同：\n  " + "\n  ".join(differences)
            + "\n逐像素基准在这台机器上不生效（会跳过），"
            + "跨机的版式由 tests/test_layout_fingerprint.py 守")


def test_diff_reports_only_the_keys_that_differ():
    """`diff` 只报真正不同的键——而且要比得出「差在哪一项」。"""
    baseline = {"platform": "Darwin", "macos": "26.3", "cairo": "1.18.4"}
    current = {"platform": "Darwin", "macos": "26.2", "cairo": "1.18.4"}
    differences = pixel_env.diff(baseline, current)
    assert len(differences) == 1, differences
    assert "macos" in differences[0]
    assert "26.3" in differences[0] and "26.2" in differences[0]


def test_diff_ignores_keys_the_current_environment_cannot_provide():
    """基线里有、当前环境取不到的键，不算差异。

    基线是旧版本抓的，可能没有后来才加的键——那不是「当时是空」，
    比对时不该当成差异，也不该当成一致（这条测试只盯住不误报）。
    """
    baseline = {"platform": "Darwin", "某个未来的键": "x"}
    current = {"platform": "Darwin"}
    assert pixel_env.diff(baseline, current) == []
