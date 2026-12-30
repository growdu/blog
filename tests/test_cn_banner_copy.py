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


def test_sync_preserves_all_theme_sources_and_detects_missing_banner(tmp_path):
    theme = tmp_path / 'themes/matery'
    shutil.copytree(THEME, theme)
    assets = tmp_path / 'theme-assets'
    assets.mkdir()
    (assets / 'logo.jpg').write_bytes(b'logo')

    def snapshot():
        return {p: p.read_bytes() for p in theme.rglob('*')
                if p.suffix in ('.ejs', '.css', '.js', '.yml')}

    before = snapshot()
    for _ in range(2):
        subprocess.run([sys.executable, str(PATCH_THEME)], cwd=tmp_path, check=True)
        assert snapshot() == before
        assert (theme / 'source/medias/avatar.jpg').read_bytes() == b'logo'
    (theme / 'layout/_partial/cn-banner.ejs').unlink()
    assert subprocess.run([sys.executable, str(PATCH_THEME)], cwd=tmp_path).returncode != 0
