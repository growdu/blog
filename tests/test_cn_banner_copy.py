"""地区横幅的文案：一份真相，不是两份。

**背景**
------

`themes/matery/layout/_partial/cn-banner.ejs` 是横幅的正文，
`tools/patch-theme.py` 里存着**同一份文案的抄本** —— 换主题、重新跑
patcher 时，靠它把横幅文件重新造出来。

「内地」这个词被换成了「中国」（2026-12-03）。换的时候只改了一处，
另一处还是旧词 —— 两处真相迟早漂移：仓库里的横幅说「可能在中国」，
换主题后新生成的横幅又说回「可能在内地」，没人会注意到。

**这里守的是**
-------------

1. 横幅正文用「可能在中国」，不再有「内地」；
2. patcher 里的抄本跟主题里真正生效的那份**一字不差**；
3. 跑一遍 patcher（先把横幅文件删掉，逼它重新生成），生成的横幅
   跟仓库里的一样。
"""

import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
THEME = REPO_ROOT / "themes" / "matery"
PATCH_THEME = REPO_ROOT / "tools" / "patch-theme.py"
BANNER_EJS = THEME / "layout" / "_partial" / "cn-banner.ejs"

CURRENT_WORDING = "检测到你可能在中国"
RETIRED_WORDING = "检测到你可能在内地"


def test_the_banner_says_the_current_wording():
    """横幅正文用新词，旧词不许再出现。"""
    banner = BANNER_EJS.read_text(encoding="utf-8")

    assert CURRENT_WORDING in banner, (
        "横幅正文不是「{}」—— 改文案时漏了这一处".format(CURRENT_WORDING)
    )
    assert RETIRED_WORDING not in banner, (
        "横幅正文里还留着旧词「内地」"
    )
    assert "内地" not in banner, "横幅正文里还有「内地」两个字"


def test_the_patcher_does_not_keep_the_old_copy():
    """patcher 里的抄本也不能有旧词。"""
    text = PATCH_THEME.read_text(encoding="utf-8")

    assert RETIRED_WORDING not in text, "patch-theme.py 里还存着旧文案的抄本"
    assert "内地" not in text, "patch-theme.py 里还有「内地」两个字"


def test_the_patcher_regenerates_the_same_banner(tmp_path):
    """删掉横幅文件再跑 patcher，生成的横幅跟仓库里的一字不差。

    这是「一处真相」的硬检查：两份抄本只要有一处漂移，这里就红。
    """
    theme_copy = tmp_path / "themes" / "matery"
    theme_copy.parent.mkdir(parents=True)
    shutil.copytree(str(THEME), str(theme_copy))

    banner = theme_copy / "layout" / "_partial" / "cn-banner.ejs"
    banner.unlink()

    result = subprocess.run(
        [sys.executable, str(PATCH_THEME)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert result.returncode == 0, "patch-theme.py 跑挂了：\n{}\n{}".format(
        result.stdout, result.stderr
    )

    assert banner.is_file(), "跑完 patcher，横幅文件没被造出来"
    assert banner.read_text(encoding="utf-8") == BANNER_EJS.read_text(
        encoding="utf-8"
    ), "patcher 生成的横幅跟仓库里的不一样 —— 两份抄本漂移了"
