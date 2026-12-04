"""逐像素基准绑在**具体环境**上。

**为什么不止字体和平台**
--------------------
`tests/test_contract.py` 里那条逐像素守卫，早先只按「字体族名」和「平台名」
判断基准适不适用于当前机器：字体相同、平台相同，就直接比像素。

这个前提是错的。2026-12-04 实测发现：**字体族名相同、平台相同，两台机器
渲染出来的像素仍然可以不同**——`s06_outro`（唯一画栅格素材：落版头像 JPEG）
那一段，在基线抓取时与重抓时算出两个不同的哈希。

逐项排除过的因素：

- 场景代码：逐字节相同（`git diff` 空）；
- 头像素材：sha256 相同；
- 字体文件：装哪一版内置子集都不影响（三个版本算出来同一个哈希）；
- Pillow 11.3 与 13.0、numpy 1.26 与 2.5：栅格素材转 BGRA 的结果逐字节相同。

剩下的只有**系统这一层**：CoreText 的字形栅格化、ImageIO 的 JPEG 解码，
随 macOS 版本而异。这不是 bug，是事实——同一份代码在不同 macOS 上渲出
不同的像素，是正常的。

**所以基准必须记住它是在什么环境上抓的**
--------------------------------------
这里给出「环境指纹」：一组能定位渲染环境的量。抓基线时记进 fixture，
比像素之前先对一遍：环境一致就比，不一致就**跳过并说清楚差在哪**。

跨平台比像素是拿噪声当信号——那条道理本来就对，只是当年只认了平台，
漏了「同一平台的不同版本」这一层。

**为什么不把 Pillow / numpy 的版本钉进指纹**
------------------------------------------
它们**确实**影响栅格素材的解码与缩放——但实测 Pillow 11.3 与 13.0、
numpy 1.26 与 2.5 的结果逐字节相同，所以**当前**不影响。把版本记进去
会让指纹在无关的依赖升级时失效（换个 Pillow 就得重抓），那是误伤。

但**不记**不等于不管：真出现了版本相关的差异，症状是「某些只画栅格素材
的段哈希变了」，那时把 Pillow / numpy 版本加进指纹也不迟。现在不记，
是因为实测它不是原因——而不是因为没想过。
"""
from __future__ import annotations

import platform
import sys


def _macos_version() -> str:
    """macOS 版本（ Darwin 上问内核；别的平台给空串）。"""
    if platform.system() != "Darwin":
        return ""
    try:
        release = platform.mac_ver()[0]
    except Exception:
        return ""
    return release


def _cairo_version() -> str:
    """cairo 库版本——栅格化器本身。"""
    try:
        import cairo
    except Exception:
        return ""
    version = getattr(cairo, "cairo_version_string", None)
    if callable(version):
        try:
            return str(version())
        except Exception:
            return ""
    return ""


def capture_env() -> dict[str, str]:
    """抓基线时的环境指纹。

    **键是稳定的**，值可以变——基线文件里记的是这一份字典，比的时候
    逐键比。
    """
    return {
        "platform": platform.system(),
        "macos": _macos_version(),
        "cairo": _cairo_version(),
    }


def diff(baseline: dict[str, str], current: dict[str, str]) -> list[str]:
    """两份环境指纹差在哪——返回人读得懂的一行行说明。

    **只比两个字典里都有的键**：基线是旧版本抓的，可能没有后来才加的键；
    那种情况不算差异（值缺了说明当时没记，不是「当时是空」）。
    """
    lines = []
    for key, expected in baseline.items():
        if key not in current:
            continue
        actual = current[key]
        if expected != actual:
            lines.append(f"{key}：基准是 {expected or '（空）'}，当前是 {actual or '（空）'}")
    return lines


def describe() -> str:
    """当前环境的一句话描述——报错时要说清楚「当前是什么环境」。"""
    env = capture_env()
    parts = [f"{k}={v}" for k, v in sorted(env.items()) if v]
    return "、".join(parts) if parts else "（环境探测不到）"


def python_tag() -> str:
    """Python 主次版本——只用于报错文案，不进指纹。"""
    return f"{sys.version_info.major}.{sys.version_info.minor}"
