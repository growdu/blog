"""能力地图里的「路径 + 篇数」必须与仓库现状对得上。

**背景**
------
`aiv/人格规范.md` 的「3.1 能力地图」是一张对外的表：每一行说「这个能力域由
哪些目录撑起来、有多少篇」。表里的路径和篇数是**手写的**，目录一搬、篇数一
变，它们就过期。

2026-12-04 PostgreSQL 赛道重排（8 个阶段 → 20 个）时，搬迁脚本把**目录级**
引用机械替换成了某个任意的新目录 —— 「逻辑复制与解码」那行被写成了
``L08-catalog/``（系统目录），「扩展与第三方深潜」被写成了 ``L18-foreign/``。
目录**存在**，所以「路径可达」的检查抓不住；而且同一份输入在正本与发布副本
上落到了不同的目录，两边就此分叉（``aiv/pipeline/tests/test_publish_copy.py``
当场报了出来）。

**这条守卫盯什么**
-----------------
表里每一处「``docs/source-tracks/…/`` N 篇」的声明，N 必须等于那个目录当前
真实的文章数（``.md``，不含 ``_index.md``）。目录改名会立刻暴露 —— 目录不存在
直接红；目录还在但内容换了，篇数对不上也红。

**口径**
----
只数 ``.md``、去掉 ``_index.md``（目录页不是文章）。这与赛道设计文档里的
「赛道文章数」是同一个口径（``postgresql/`` 190 篇）。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCS_ROOT = REPO_ROOT / "docs"
CANONICAL = REPO_ROOT / "aiv" / "人格规范.md"
PUBLISHED = (DOCS_ROOT / "source-tracks" / "blogging" / "L4-video-pipeline"
             / "aiv" / "人格规范.md")

SECTION = "### 3.1 能力地图"
# 「`docs/source-tracks/…/` N 篇」——目录级引用后面紧跟的篇数
CLAIM_RE = re.compile(r"`(docs/source-tracks/[^`]+/)`\s*(\d+)\s*篇")


def article_count(rel_dir: str) -> int | None:
    """目录里的文章数；目录不存在就 None。

    声明里的路径是**仓库相对**的（``docs/source-tracks/…``），所以拼在仓库根下。
    """
    path = REPO_ROOT / rel_dir
    if not path.is_dir():
        return None
    return sum(1 for f in path.rglob("*.md") if f.name != "_index.md")


def claims(text: str) -> list[tuple[str, int]]:
    """能力地图小节里的所有「路径 + 篇数」声明。"""
    if SECTION not in text:
        return []
    section = text.split(SECTION, 1)[1].split("\n### ", 1)[0]
    return [(m.group(1), int(m.group(2))) for m in CLAIM_RE.finditer(section)]


def test_the_capability_map_exists_and_has_claims():
    """表本身要在，声明也要有——空表说明改版式时把内容弄丢了。"""
    text = CANONICAL.read_text(encoding="utf-8")
    assert SECTION in text, f"{CANONICAL.name} 里找不到「{SECTION}」小节"
    assert claims(text), "能力地图里一处「路径 + 篇数」的声明都没有 —— 解析口径坏了？"


def test_every_claimed_count_matches_the_directory():
    """表里写的篇数，必须等于那个目录当前真实的文章数。"""
    offenders = []
    for path, claimed in claims(CANONICAL.read_text(encoding="utf-8")):
        actual = article_count(path)
        if actual != claimed:
            offenders.append((path, claimed, actual))
    assert not offenders, (
        "能力地图里的篇数与目录实况对不上：\n"
        + "\n".join("  %s：写 %d，实 %s（目录不存在时实为 None）"
                    % (path, claimed, actual)
                    for path, claimed, actual in offenders))


def test_the_published_copy_carries_the_same_claims():
    """发布出去的副本得跟正本一样——副本落后了，读者看到的就是旧表。"""
    assert PUBLISHED.is_file(), f"缺少发布副本 {PUBLISHED}"
    assert claims(PUBLISHED.read_text(encoding="utf-8")) == claims(
        CANONICAL.read_text(encoding="utf-8")), (
        "发布副本与正本的能力地图声明不一致 —— 跑 python3 aiv/scripts/sync_publish_docs.py")
