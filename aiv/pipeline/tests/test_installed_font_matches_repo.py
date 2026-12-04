"""字体装没装，要看**内容**对不对，不只看文件在不在。

**背景**
------
2026-12-04 查逐像素基准为什么红了一片，发现机器上装着的
``AIVSansCJKSC-*.otf`` 与仓库内置的那两份**逐字节不同**——是更早一版
子集。cairo 按族名解析，解析到的就是装在系统里的那份。

而 ``scripts/install_font.py --check`` 当时只查「文件在不在」，
内容不一致时照样打印「OK 内置字体已就位」并返回 0。于是：

- 跨机版式对不上（步进宽度、收字号结果随字体文件而变）；
- 逐像素基准红一片，而报错指向「画面变了」——把人引向错误的结论；
- 没有任何人收到信号。

**这条守卫盯什么**
-----------------
``--check`` 必须在**内容与仓库内置的不一致**时报错并返回非零，
而且要说清差在哪个文件、给出修复命令。

**为什么不用「装好了就绿」**：文件在 ≠ 内容对。装的是另一版子集，
族名一样、cairo 认得、渲染也正常——只有字节对不上，而那正是版式对不上的根因。
"""
from __future__ import annotations

import importlib.util
import shutil
import sys
from pathlib import Path

import pytest

from pyv import character

SCRIPT = character.AIV_ROOT / "pipeline" / "scripts" / "install_font.py"
PIPELINE_ROOT = character.AIV_ROOT / "pipeline"


def _module(target_dir=None):
    """加载 install_font.py；给了 target_dir 就把安装目录换掉。

    **必须替换 target_dir**：install() 会真的往系统字体目录里写文件——
    测试不该动那台机器的字体。
    """
    spec = importlib.util.spec_from_file_location("install_font", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if target_dir is not None:
        module.target_dir = lambda: target_dir
    return module


@pytest.fixture
def fake_font_dir(tmp_path):
    """一个假的字体安装目录：装两份**内容不同**的字体文件。"""
    from pyv import fonts

    for source in fonts.BUNDLED_PATHS:
        target = tmp_path / source.name
        # 装一份**内容不同**的：仓库内置那份改一个字节
        data = bytearray(source.read_bytes())
        data[-1] ^= 0xFF
        target.write_bytes(bytes(data))
    return tmp_path


def test_check_fails_when_the_installed_font_is_a_different_build(
        fake_font_dir, capsys):
    """装的是另一版子集时，--check 必须报错并返回非零。"""
    module = _module(fake_font_dir)
    code = module.check()
    out = capsys.readouterr().out

    assert code != 0, (
        "装的字体与仓库内置的那份内容不同，--check 却返回 0——"
        "跨机版式会对不上，而且没有任何人会收到信号"
    )
    assert "内容与仓库内置的那份不同" in out, out
    for source in module.FONT_SOURCES:
        assert source.name in out, f"没报出是哪个文件不对：{out}"


def test_check_points_at_the_fix(fake_font_dir, capsys):
    """报错要给得出修复命令。"""
    module = _module(fake_font_dir)
    module.check()
    out = capsys.readouterr().out
    assert "python3 install_font.py" in out, out


def test_check_passes_when_the_content_matches(tmp_path, capsys):
    """内容一致时不该误报。"""
    from pyv import fonts

    for source in fonts.BUNDLED_PATHS:
        shutil.copyfile(source, tmp_path / source.name)

    module = _module(tmp_path)
    code = module.check()
    out = capsys.readouterr().out
    assert "内容与仓库内置的那份不同" not in out, out
    # 内容对得上时，是否还「就位」取决于本机 cairo 认不认得——那是另一回事，
    # 这里只断言**没有因内容不符而失败**。
    assert code in (0, 1)


def test_the_install_step_replaces_a_mismatched_file(fake_font_dir, capsys):
    """装的那一步要把内容不对的文件换成仓库内置的那份。"""
    from pyv import fonts

    target = fake_font_dir / fonts.BUNDLED_PATHS[0].name
    assert target.read_bytes() != fonts.BUNDLED_PATHS[0].read_bytes()

    module = _module(fake_font_dir)
    module.install()
    assert target.read_bytes() == fonts.BUNDLED_PATHS[0].read_bytes(), (
        "install() 没有把内容不对的字体换掉")


def test_the_installed_font_is_what_cairo_resolves():
    """装在系统里的那份，sha256 要与仓库内置的一致。

    这条是**本机的事实**：装乱了，跨机版式就对不上。
    """
    from pyv import fonts

    directory = Path.home() / "Library" / "Fonts"
    if not directory.is_dir():
        pytest.skip("这台机器没有 ~/Library/Fonts（不是 macOS？）")

    for source in fonts.BUNDLED_PATHS:
        target = directory / source.name
        if not target.is_file():
            pytest.skip(f"这台机器没装 {source.name}")
        assert target.read_bytes() == source.read_bytes(), (
            f"{target} 与仓库内置的那份内容不同——"
            f"跑 python3 scripts/install_font.py 装成同一份")
