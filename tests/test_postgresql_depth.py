"""PostgreSQL 合集的篇幅守卫：每篇至少 5000 字。

**背景**
------
「PostgreSQL 源码内核」这条线卖的是**读得懂内核**。一篇 900 字的稿子
讲不出读得懂 —— 它只能让人知道「有这么个东西」，不能让人跟着走一遍。

2026-12-06 体检发现 190 篇文章里有 **45 篇不足 5000 字**，其中 17 篇
只命中 0–1 个「技术深度五要素」（边界 / 机制 / 证据 / 取舍 / 校验）。
最典型的两篇在 L01「进程启动与代码布局」系列：

- ``L01-main/initdb.md`` —— 917 字，正文散文只有 32 字，整篇是一段
  gdb backtrace 加一句「可以看到，initdb最终会调用postgres来初始化数据库」；
- ``L01-main/pg_ctl.md`` —— 763 字，散文 0 字，整篇只有一段 gdb 输出。

上一轮补的是**锚点密度**（≥20 处 ``path:line``），补的是「引用可核」，
没补「篇幅」—— 一篇文章可以引得很准，同时短得没法读。这条守卫补后一半。

**口径**
------
「字数」= **去空白后的字符数**（全文，含 front matter 与代码块）。
这是仓库自己的「母稿字数」口径 —— 见 ``tools/sync-podcast-spec-stats.py``：
「母稿字数 —— 去空白后的字符数」。去空白是为了让「灌空行」不管用。

**阈值是字面量**
----------------
不从任何生产代码 import —— 生产常量一改，守卫跟着改，永远绿。
这里没有生产常量可 import，5000 就写死在这里；改它要同时改文章。

**这道守卫不做什么**
--------------------
它只管**篇幅**。内容对不对、有没有编造，是另一道关口：

- ``tools/check-source-citations.py``（需要源码树，本机跑）核对每一处
  ``path:line`` 指向的文件与行号；
- ``tests/test_postgresql_track.py`` 守锚点密度与引用不出错；
- ``tools/review-check.py`` 守技术深度五要素与段落长度。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS = REPO_ROOT / "docs" / "source-tracks" / "postgresql"

#: 每篇至少这么多字（去空白后的字符数）。
#: **字面量**：不从生产代码 import —— 生产常量一改，守卫跟着改，永远绿。
MIN_CHARS_PER_ARTICLE = 5000

#: 目录页（``_index.md``）是系列导览，不是文章，不参与篇幅统计。
SKIP_NAMES = ("_index.md",)


def _articles() -> list[Path]:
    """合集里的文章（不含系列目录页）。"""
    return sorted(p for p in DOCS.rglob("*.md") if p.name not in SKIP_NAMES)


def _chars(text: str) -> int:
    """字数：去空白后的字符数。

    **去空白**是有意的 —— 空行与缩进不该算成篇幅，否则「灌空行」就能过关。
    """
    return len(re.sub(r"\s+", "", text))


def test_every_article_has_enough_length():
    """每篇至少 5000 字。

    短的这一批已经被扩写过了（2026-12-06）。这篇守的是**别再退回**
    —— 以后新写的文章、或者有人把长文改短了，都该在这里红。
    """
    offenders = []
    for path in _articles():
        n = _chars(path.read_text(encoding="utf-8"))
        # 独立合集的简短导读只保留基础说明和入口，深度要求仍适用于正文。
        if path == DOCS / "L14-basics/learning-path/logical-replication-basics.md":
            assert 300 <= n < 1500
            assert "](/learning/logical-replication/)" in path.read_text()
            continue
        if n < MIN_CHARS_PER_ARTICLE:
            offenders.append("%s：%d 字，不足 %d 字" % (
                path.relative_to(REPO_ROOT), n, MIN_CHARS_PER_ARTICLE))

    assert not offenders, (
        "postgresql 合集有 %d 篇文章篇幅不足（阈值 %d 字，去空白后计）：\n  %s"
        % (len(offenders), MIN_CHARS_PER_ARTICLE, "\n  ".join(offenders))
    )


def test_the_measure_is_content_not_whitespace():
    """把度量口径钉死：去空白、含 front matter、阈值是字面量。

    三件事各自会怎么翻车：

    1. 不去空白 —— 灌空行就能过；
    2. 把 front matter 算进去当正文 —— front matter 一长，
       正文可以是空的；
    3. 阈值从别处 import —— 生产常量一改，守卫跟着改，永远绿。
    """
    assert isinstance(MIN_CHARS_PER_ARTICLE, int), "阈值必须是整数"
    assert MIN_CHARS_PER_ARTICLE > 0, "阈值必须是正数"

    # 去空白：同一段内容加一堆空行，长度不变。
    assert _chars("a b") == _chars("a\n\n   b\n") == 2

    # front matter 计入全文 —— 它是文章的一部分（description 会进卡片摘要）。
    with_fm = '---\ndescription: "x"\n---\n正文'
    without_fm = "正文"
    assert _chars(with_fm) > _chars(without_fm)

    # 口径真在用：拿一篇真文章试算，别让度量函数变成死代码。
    sample = _articles()
    assert sample, "合集里一篇文章都没有 —— 度量与守卫都不可信"
    text = sample[0].read_text(encoding="utf-8")
    assert _chars(text) == len(re.sub(r"\s+", "", text))
