"""命令行：开箱可用的调用方式。

规格里写着的调用方式是 `cd douyin && python3 -m douyin.cli package <期号>`——
这条命令得能直接跑，不该要求调用者先设 `PYTHONPATH`。
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

DOUYIN_DIR = Path(__file__).resolve().parents[1]


def _run(args: list[str]) -> subprocess.CompletedProcess:
    """在**没有 PYTHONPATH** 的环境里跑 adapter 的命令行。

    带着继承来的 PYTHONPATH 跑，测试就是假的：路径一给，`pyv` 自然能找到，
    adapter 挂没挂 `sys.path` 这件事根本没被验到。

    **编码必须两端对齐。** 子进程的 stdout 是按 `PYTHONIOENCODING` 写的
    （本机是 utf-8），而 `text=True` 的父进程按 `locale.getpreferredencoding`
    解码（中文 Windows 是 cp936/GBK）——两边对不上，`UnicodeDecodeError`
    会在读取线程里炸掉，`proc.stdout` 变成 `None`，测试报成
    「argument of type 'NoneType' is not iterable」，跟被测的东西毫无关系。
    所以这里**显式**把子进程编码定成 utf-8，父进程也按 utf-8 解。
    """
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run([sys.executable, "-m", "douyin.cli", *args],
                          cwd=DOUYIN_DIR, env=env, capture_output=True,
                          encoding="utf-8", errors="replace")


def test_the_cli_runs_without_pythonpath():
    proc = _run(["--help"])
    assert proc.returncode == 0, proc.stderr[-500:]
    assert "package" in proc.stdout


def test_the_cli_reports_a_missing_video_instead_of_crashing(tmp_path):
    """成片不在就报错退出——不能留一个 traceback 给不熟代码的人。"""
    proc = _run(["package", "no-such-episode", "--out", str(tmp_path / "out")])
    assert proc.returncode == 1
    assert "ERROR" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_the_missing_video_hint_points_at_the_vertical_target():
    """找不到成片时的提示必须指向竖版那一档。

    抖音这一档用的是**竖版 9:16**（同时也是无品牌导流版）——横版在
    抖音的信息流里吃亏，带品牌字标与 `growdu.cn` 胶囊的版本会被判
    「过度营销 + 站外引流」。提示里必须写出来，
    否则下一个人会拿错成片去发。
    """
    from douyin import cli

    assert "vertical" in cli.MISSING_VIDEO_HINT
    assert "make EP={episode} vertical" in cli.MISSING_VIDEO_HINT
    assert "__nobrand" not in cli.MISSING_VIDEO_HINT


def test_the_missing_video_hint_reaches_the_terminal(tmp_path, monkeypatch,
                                                     capsys):
    """提示要真的打到 stderr 上——只写在常量里等于没写。

    把这一期打桩成「未登记」：派生退回扁平路径，而扁平根被指到空目录，
    「缺成片」这条分支就不依赖本机状态——这台机器有六期成片、那台没有，
    测出来的结果会两样。

    **也不能顺手往仓库里写快照**：命令在**另一个进程**里跑，
    conftest 那个 monkeypatch 拦不住。上一版这个测试就把
    outbox 里的快照写成了指向 pytest 临时目录的垃圾。
    """
    from pyv import lineage, sources

    from douyin import cli

    src = sources.EpisodeSource(None, {}, lineage.KnowledgeTree())
    monkeypatch.setattr(sources, "load",
                        lambda episode, registry_path=None, tree=None: src)
    monkeypatch.setattr(cli, "VIDEO_ROOT", tmp_path / "video")
    assert cli.main(["package", "structured-ddl"]) == 1
    err = capsys.readouterr().err
    assert "vertical" in err
    assert "make EP=structured-ddl vertical" in err


def test_the_default_video_is_the_vertical_variant():
    """默认成片是登记表里 `vertical-no-brand` 那个变体。

    静默回退到横版或带品牌的那版，等于发错片子——发出去就收不回来了：
    横版在抖音信息流里吃亏，带品牌那版会被判过度营销 + 站外引流。
    分层树里文件名就是变体名，名实一致。
    """
    from douyin import cli

    path = cli._video_path("row-lock")
    assert path.name == "vertical-no-brand.mp4"
    assert "postgresql" in str(path) and "L05" in str(path)
    assert path.name != "row-lock.mp4"
    assert path.name != "row-lock__nobrand.mp4"


def test_the_fallback_video_stays_flat_for_unregistered_episodes(
        tmp_path, monkeypatch):
    """没登记的期退回扁平旧位置——不猜来源的老规矩同样适用于产物路径。"""
    from pyv import lineage, sources

    from douyin import cli

    src = sources.EpisodeSource(None, {}, lineage.KnowledgeTree())
    monkeypatch.setattr(sources, "load",
                        lambda episode, registry_path=None, tree=None: src)
    monkeypatch.setattr(cli, "VIDEO_ROOT", tmp_path / "video")
    path = cli._video_path("ep-unknown")
    assert path == tmp_path / "video" / "out" / "ep-unknown__vertical.mp4"


def test_marking_published_without_a_url_is_refused(tmp_path):
    """published 档必须带公开链接——没有链接就不知道发出去的是哪一条。"""
    proc = _run(["mark", "published", "ep01", "--out", str(tmp_path / "out")])
    assert proc.returncode == 1
    assert "--url" in proc.stderr


def test_marking_published_without_a_package_is_refused(tmp_path, outbox,
                                                        capsys):
    """**没有发布包就不许回填「已发布」。**

    上一版把「发布包不存在」降级成 WARNING，然后照样写状态、照样写快照：
    命令返回 0，快照写着「已发布」并指向一个空的 `package_dir`——
    下一个人照着快照去找发布包，什么都没有，而「已发布」已经记上去了。

    **回填的前提是「发出去的是包里那一版」**。没有包，就没有那一版。
    """
    from douyin import cli

    out = tmp_path / "out"
    assert cli.main(["mark", "published", "row-lock", "--url",
                      "https://www.douyin.com/video/1", "--out", str(out)]) == 1
    err = capsys.readouterr().err
    assert "发布包不存在" in err
    assert not (out / "state.json").exists(), "失败的回填留下了状态文件"
    assert not list(outbox.glob("*.json")), "失败的回填留下了状态快照"


def test_a_failed_mark_leaves_no_state_behind(tmp_path, capsys):
    """**失败不许留下假状态。**

    上一版的顺序是「先存状态，再读元数据」：元数据读不到时命令崩了，
    而状态文件里已经写着「已发布」。顺序反过来就好了——
    会失败的事先做完，都成了才落状态。
    """
    from douyin import cli

    out = tmp_path / "out"
    assert cli.main(["mark", "published", "no-such-episode", "--url",
                      "https://www.douyin.com/video/1", "--out", str(out)]) == 1
    err = capsys.readouterr().err
    assert "ERROR" in err
    assert "Traceback" not in err
    assert not (out / "state.json").exists(), "失败的回填留下了状态文件"


def test_a_video_that_vanished_gives_an_error_not_a_traceback(tmp_path,
                                                               monkeypatch,
                                                               capsys):
    """成片在预检之后没了：报错退出，别甩 traceback。

    `cmd_package` 先看文件在不在，`build_package` 又探一次——两次之间
    文件没了的话，裸的 `FileNotFoundError` 会一路冒到终端上，
    看着像崩溃，不像「这一条没出包」。
    """
    from douyin import cli, package

    def _vanished(*args, **kwargs):
        raise FileNotFoundError("成片不存在：/tmp/gone.mp4")

    video = tmp_path / "v.mp4"
    video.write_bytes(b"not really a video")
    monkeypatch.setattr(package, "build_package", _vanished)
    assert cli.main(["package", "row-lock", "--video", str(video),
                      "--out", str(tmp_path / "out")]) == 1
    err = capsys.readouterr().err
    assert "ERROR" in err
    assert "Traceback" not in err


def test_drafted_is_now_an_option():
    """抖音这一档**有**草稿档了。

    2026-11-15 实测：点「暂存离开」之后，平台首页的「作品发布」卡片上出现
    「继续编辑」，点进去 URL 是 `?enter_from=home_draft`，
    视频、标题、描述、话题全在原处——草稿能力验掉了，这一档才敢设
    （规格 §6.6.7）。

    上一版这条测试是**反过来的**：它断言「drafted 不是选项」，
    理由是「后台草稿能力没核实过，设一个没验证过的档位等于给
    『其实存不下来』发一张通行证」。现在核实过了，所以反过来。
    """
    proc = _run(["mark", "drafted", "ep01"])
    # 不是「参数不合法」——是这一期压根没有元数据/发布包
    assert "invalid choice" not in proc.stderr
    assert proc.returncode == 1
