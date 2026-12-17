"""精华系列（vip/）的边界守卫。

**为什么要有这条测试**
--------------------
精华系列是付费内容，母稿住在私有仓（``growduai/vip``），公开仓只该有
守卫与构建工具。设计正本 ``design/精华系列与付费解锁设计.md``。
这里钉的是四类「不许发生」：

1. 公开仓的 git 里出现任何 ``vip/`` 路径（母稿泄露到 GitHub）；
2. ``vip/`` 混进公开语料的任何台账/索引（learning-path、journey、
   知识树、审校台账、date-overrides、search 索引全都不认它）；
3. ``build-vip`` 静默跳过（私有仓没检出时要显式失败）；
4. 构建产物不确定（同输入同字节是封装与排查的地基）。

多数检查直接读入库的事实（.gitignore、package.json），fixture 类的
检查在临时目录里跑真实构建。
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _load_build_vip():
    tool = REPO / "tools" / "build-vip.py"
    spec = importlib.util.spec_from_file_location("build_vip", tool)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git_ls_files():
    out = subprocess.run(["git", "ls-files"], cwd=REPO, capture_output=True,
                         text=True, check=True)
    return out.stdout.splitlines()


def test_public_repo_tracks_no_vip_paths():
    """公开仓的 git 里不许有任何 vip/ 路径——母稿只住私有仓。

    ``.gitignore`` 的 ``/vip/`` 是第一道闸（本机检出在 ./vip，嵌套仓对
    公开仓不可见）；这条测试是第二道：真被 ``git add -f`` 之类绕进去，
    推送前当场红。
    """
    leaked = [p for p in _git_ls_files()
              if p == "vip" or p.startswith("vip/") or p.startswith("vip-sealed/")]
    assert not leaked, (
        "公开仓跟踪了精华母稿：{} —— 母稿只住私有仓 growduai/vip，"
        "从 index 里撤掉（git rm --cached），别把付费内容发上 GitHub".format(leaked))
    gitignore = (REPO / ".gitignore").read_text(encoding="utf-8")
    assert "/vip/" in gitignore, (
        ".gitignore 没有 /vip/ —— 私有仓检出目录没了 git 层的护栏")


def test_vip_never_enters_public_corpus():
    """vip 不混进公开语料：sync 产物与台账工具都不认它。

    公开语料机械（sync-hexo、learning-path、journey、知识树、审校
    台账、date-overrides）全部只扫 ``docs/`` 与文章模式——这是设计
    §8 边界清单的落点。这里能机器验证的两条：

    - 本机跑过 sync 时，``source/_posts`` 里不许出现 vip 路径；
    - 审校台账（review/INDEX.md）的篇数口径里不许出现 vip 文章。
    """
    tracked = _git_ls_files()
    vip_tracked = [p for p in tracked if p.startswith("review/") and "vip" in p]
    assert not vip_tracked, (
        "review/ 台账里出现了 vip 相关文件：{} —— 台账只管公开语料".format(vip_tracked))

    posts = REPO / "source" / "_posts"
    if posts.is_dir():
        leaked = [str(p.relative_to(posts)) for p in posts.rglob("*")
                  if "vip" in p.relative_to(posts).parts]
        assert not leaked, (
            "sync 产物里混进了 vip 内容：{} —— 公开语料构建链扫到了不该"
            "扫的目录".format(leaked))


def test_build_vip_renders_landing_and_locked_page(tmp_path):
    """fixture 母稿 → 落地页列出文章、阅读页有正文且带 noindex。"""
    vip = tmp_path / "vip"
    art_dir = vip / "demo-first-steps" / "hello-vip"
    art_dir.mkdir(parents=True)
    (vip / "_index.md").write_text(
        "---\ntitle: \"精华系列\"\ndescription: \"占位\"\n---\n\n# 精华系列\n\n引言。\n",
        encoding="utf-8")
    (art_dir / "index.md").write_text(
        "---\ntitle: \"试读占位\"\ndescription: \"一篇占位文\"\n---\n\n"
        "# 试读占位\n\n正文段落。\n\n```c\nint main(void){return 0;}\n```\n",
        encoding="utf-8")

    mod = _load_build_vip()
    out = tmp_path / "out"
    rc = mod.main(["--vip-dir", str(vip), "--out", str(out)])
    assert rc == 0, "构建失败"

    landing = (out / "index.html").read_text(encoding="utf-8")
    assert "试读占位" in landing, "落地页没列出文章标题（橱窗缺货）"

    locked = (out / "read" / "demo-first-steps" / "hello-vip" / "index.html")
    text = locked.read_text(encoding="utf-8")
    assert 'content="noindex"' in text, "阅读页没有 noindex——空壳页会进索引"
    assert "试读占位" in text and "正文段落" in text, "阅读页正文没渲染"
    assert "M1 占位" in text, "阅读页没有 M1 明文占位声明——别让读者误会已上锁"


def test_build_vip_is_deterministic(tmp_path):
    """同输入同字节：跑两次 diff 为空——封装与排查的地基。"""
    vip = tmp_path / "vip"
    art_dir = vip / "g" / "s"
    art_dir.mkdir(parents=True)
    (vip / "_index.md").write_text("---\ntitle: \"t\"\n---\n\n正文。\n",
                                   encoding="utf-8")
    (art_dir / "index.md").write_text("---\ntitle: \"a\"\n---\n\n内容。\n",
                                      encoding="utf-8")

    mod = _load_build_vip()
    mod.main(["--vip-dir", str(vip), "--out", str(tmp_path / "out1")])
    mod.main(["--vip-dir", str(vip), "--out", str(tmp_path / "out2")])
    files1 = sorted(p.relative_to(tmp_path / "out1")
                    for p in (tmp_path / "out1").rglob("*") if p.is_file())
    files2 = sorted(p.relative_to(tmp_path / "out2")
                    for p in (tmp_path / "out2").rglob("*") if p.is_file())
    assert files1 == files2, "两次构建的文件清单不一致"
    for rel in files1:
        a = (tmp_path / "out1" / rel).read_bytes()
        b = (tmp_path / "out2" / rel).read_bytes()
        assert a == b, "两次构建字节不一致：{}".format(rel)


def test_build_vip_fails_loudly_without_private_checkout(tmp_path, capsys):
    """私有仓没检出时必须显式失败（返回码 2），不许静默跳过。"""
    mod = _load_build_vip()
    rc = mod.main(["--vip-dir", str(tmp_path / "不存在的vip"),
                   "--out", str(tmp_path / "out")])
    assert rc == 2, "返回码应是 2（用法/环境错），实际 {}".format(rc)
    assert "不静默跳过" in capsys.readouterr().out, (
        "报错文案里没有指引（怎么把私有仓检出回来）——排障的人会骂")
