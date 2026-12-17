import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
for extra in (REPO_ROOT / "video" / "douyin", REPO_ROOT / "video"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from pyv import epmeta  # noqa: E402


def _encode(path: Path, seconds: int = 3, size: str = "1920x1080") -> Path:
    """造一段合法的小视频。

    尺寸、像素格式与 faststart 都按视频平台自己的门槛来
    （`video/capabilities/douyin.toml` 的 `[media]`）：
    出包前要过技术预检，fixture 自己不合规的话，
    测到的就只剩预检，而不是出包。

    `size` 默认横版；抖音那一档实际发的是竖版 9:16，所以这里要能造竖版。
    """
    import subprocess

    proc = subprocess.run([
        "ffmpeg", "-y", "-f", "lavfi", "-i",
        f"testsrc=size={size}:rate=24:duration={seconds}",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        str(path),
    ], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr[-500:]
    return path


@pytest.fixture
def make_video():
    """给一个路径，在那儿造一段合规的小视频。"""
    def _make(path, seconds: int = 3, size: str = "1920x1080") -> Path:
        return _encode(Path(path), seconds, size)
    return _make


@pytest.fixture(autouse=True)
def outbox(tmp_path, monkeypatch):
    """测试期间状态快照写进临时目录。

    默认位置是包自己身边的 `outbox/`（规格 §7.5），那是本机运行状态——
    测试不该往仓库里写东西，出了包也说不清是哪次跑的。
    """
    from douyin import snapshot

    target = tmp_path / "outbox"
    monkeypatch.setattr(snapshot, "OUTBOX_DIR", target)
    return target


@pytest.fixture(autouse=True, scope="session")
def _the_repo_outbox_stays_untouched():
    """测试不许往包自己身边的 `outbox/` 写东西。

    outbox 已是 gitignore 的本机状态目录，但脏文件照样讨厌：出包的人
    会读到假状态。

    **基准是会话起点，不是每个测试的前后。** 前后比对看不见**上一个
    测试**留下的东西——那个文件在本次起点就已经存在了，于是「前后一样」，
    守卫报一切正常。而脏文件恰恰会活过整个 session。

    踩过的坑：命令行测试是**另一个进程**，conftest 里把快照目录改到
    临时区拦不住它——它把 outbox 里的快照写成了指向 pytest 临时目录的
    垃圾：文件在、JSON 合法、看着像真的状态，下一个人读到的是假的。
    """
    repo_outbox = REPO_ROOT / "video" / "douyin" / "outbox"

    def _on_disk():
        if not repo_outbox.is_dir():
            return {}
        return {path.name: path.read_bytes()
                for path in sorted(repo_outbox.glob("*.json"))}

    before = _on_disk()
    yield
    after = _on_disk()

    changed = sorted(
        name for name in set(before) | set(after)
        if before.get(name) != after.get(name)
    )
    assert not changed, f"测试往包的 outbox 写了东西：{changed}"


@pytest.fixture
def meta():
    """一份合法的抖音元数据。

    `cover_at` 落在成片时长之内——取帧点超出成片，ffmpeg 抽不出画面。
    """
    return epmeta.EpisodeMeta(
        episode="ep01",
        title="PostgreSQL 18 并行逻辑解码",
        cover_at=1.0,
        url="https://growdu.cn/2026/11/12/source-tracks/blogging/L4-video-pipeline/aiv/",
        douyin={
            "title": "32 核机器，解码只占 1 核",
            "description": "默认发布端只有一个解码线程，串行处理。",
            "topics": ["PostgreSQL", "逻辑复制", "数据库内核"],
        },
    )


@pytest.fixture
def video(tmp_path, make_video):
    """现场造一段 3 秒的小视频当成片。"""
    return make_video(tmp_path / "ep01.mp4")
