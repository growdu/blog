"""redis 合集的守卫：这条线卖的是「每一处源码引用都能当场核对」的承诺。

**背景**
------
2026-12-04 新增「Redis 源码内核」合集（8 个系列、16 篇主线文章），
锚定 `/work/ai/cwork/redis`（unstable 分支，HEAD `ff28c55f`）。

这条线与 PostgreSQL、pgvector、nginx 那几条一样，**承诺的是引用可信**：
文章里指到源码的每一处，读者都能跳过去看看到底是不是那么回事。

2027-01-01 起引用分两种形态（正文行号清理，比 nginx 试点晚一天）：

- **代码块首的锚注释仍标行号**（``// src/server.c:5127-5145``）——
  闸门靠它逐字核对抄得对不对；
- **正文内联只写符号**（``src/server.c:processCommand``）——
  代码已经贴在文章里，函数名就在眼前，行号是多余的。

承诺一旦掺假，整条线就塌了。所以这里钉四件事：

1. **结构不许漂** —— 8 个系列、每段 2 篇、16 篇，一篇不少；
2. **体例不许漂** —— front matter 只有 `description`、有「编写人/编写内容/编写时间」表、
   章节号与文件名一致、文末三段（要点回顾 / 接下来 / 引用）齐全；
3. **密度不许塌** —— 每篇至少 50 处源码引用（**块首锚 + 正文符号引用合计**，
   少于此说明它没落到源码上），且正文里不许再出现行号引用；
4. **引用要真** —— 源码树在本地时，逐条核对文件存在、行号在范围内、
   代码块与源码逐字一致、符号在文件里。

第 4 条在 CI 上读不到源码树（`/work/ai/cwork/redis` 不在仓库里），
所以那部分**读不到源码树就跳过**；前三条永远生效。

**为什么第 4 条不是靠 CI 兜底**
------------------------------
CI 上没有源码树，就只能验「引用长得像不像」；真正的核对在本地跑
`tools/check-source-citations.py`（它比这里的断言更严：还查代码块逐字一致）。
本地那条命令是硬闸门，这道守卫是它的**结构化补位** ——
保证每篇文章都进入了检查范围，且不会被悄悄改薄。

**注入验红**
------------
每条守卫都做过注入验红：删掉一篇 / 改掉一个系列目录名 /
把某篇的引用删到 50 处以下 / 在正文里塞回一个 `path:行号` /
让某个引用指向不存在的文件，守京都红。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS = REPO_ROOT / "docs" / "source-tracks" / "redis"
RULES = REPO_ROOT / "data" / "learning-path.json"

#: redis 源码树在本地磁盘上的位置（CI 上读不到）。
SOURCE_TREE = Path("/work/ai/cwork/redis")

#: 8 个系列：段 id → 目录名。
STAGES = {
    "L1": "L1-getting-started",
    "L2": "L2-memory-and-strings",
    "L3": "L3-data-structures",
    "L4": "L4-command-execution",
    "L5": "L5-networking",
    "L6": "L6-persistence-and-replication",
    "L7": "L7-cluster-and-ha",
    "L8": "L8-extensions-and-observability",
}

#: 每篇至少这么多处源码引用（块首锚 + 正文符号引用合计）。
MIN_CITATIONS = 50

#: redis 合集的源码路径：``src/`` 是 C 源码，``deps/`` / ``modules/`` / ``scripts/`` /
#: ``tests/`` / ``tools/`` / ``utils/`` 是文章也引的脚本与依赖；根级 ``Makefile``
#: 是顶层构建入口（``Makefile:build`` 这种）。整段用非捕获组包起来 —— 后面要接
#: ``:符号`` / ``:行号``，不包的话交替分支会让 ``src/...`` 单独成立、把任何一条
#: 路径都数成引用。
SRC_PATH = (
    r"(?:(?:src|deps|modules|scripts|tests|tools|utils)/[A-Za-z0-9_./-]+"
    r"|Makefile)"
)

#: **块首锚注释**：围栏里以 ``//`` / ``#`` / ``/*`` 开头、且带 ``path:行号`` 的那一行。
BLOCK_ANCHOR = re.compile(r"^\s*(?://|#|/\*).*" + SRC_PATH + r":\d+(?:-\d+)?")

#: **正文符号引用**：``src/xxx.c:processCommand``。
PROSE_SYMBOL = re.compile(
    SRC_PATH + r":[A-Za-z_][A-Za-z0-9_]*(?![A-Za-z0-9_])")

#: **正文行号引用** —— 2027-01-01 清理掉了，守卫盯着它别回潮。
PROSE_LINE = re.compile(SRC_PATH + r":\d+(?:-\d+)?")

FENCE = re.compile(r"^\s*```")


def _count_citations(text: str) -> tuple[int, int, list[str]]:
    """数 ``(块首锚, 正文符号引用, 正文里残留的行号引用)``。

    块首锚只在**围栏里**数（围栏里那行是锚注释，不是正文）；
    正文符号引用与残留行号只在**围栏外**数 —— 两者口径不能混。
    """
    anchors = symbols = 0
    leftovers: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            if BLOCK_ANCHOR.match(line):
                anchors += 1
            continue
        symbols += len(PROSE_SYMBOL.findall(line))
        for m in PROSE_LINE.finditer(line):
            leftovers.append(m.group(0))
    return anchors, symbols, leftovers

#: front matter 里允许出现的字段（只有 description）。
FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---\n", re.S)

#: 版本坐标：这一批文章锚定的那棵树的 HEAD（短哈希）。
VERSION_HEAD = "ff28c55f"


def _articles():
    """合集下全部文章，按路径排序。"""
    return sorted(DOCS.glob("L*/learning-path/*.md"))


def _front_matter(text: str) -> dict:
    """解析 front matter 的顶层键（只关心键名和 description）。"""
    match = FRONT_MATTER.match(text)
    if not match:
        return {}
    keys = []
    description = ""
    for line in match.group(1).splitlines():
        if not line.startswith(" ") and ":" in line:
            key, _, value = line.partition(":")
            keys.append(key.strip())
            if key.strip() == "description":
                description = value.strip().strip('"')
    return {"keys": keys, "description": description}


def _filename_number(article) -> int:
    """文件名章号（``01-xxx.md`` → ``1``）。标题规范化后章号只住这里。"""
    match = re.match(r"(\d+)-", article.name)
    assert match, "{} 的文件名没有章号前缀 —— 排序就乱了".format(article.name)
    return int(match.group(1))


# --------------------------------------------------------------- 1. 结构
def test_the_track_has_eight_stages_and_two_articles_each():
    """8 个系列、每段 2 篇、合计 16 篇 —— 少一篇就是断了。"""
    for stage_id, stage_dir in STAGES.items():
        directory = DOCS / stage_dir / "learning-path"
        assert directory.is_dir(), "系列目录不存在：{}".format(stage_dir)
        articles = sorted(directory.glob("*.md"))
        assert len(articles) == 2, "{} 有 {} 篇，应该是 2 篇".format(
            stage_id, len(articles))

    assert len(_articles()) == 16, "全文应该是 16 篇，实际 {}".format(
        len(_articles()))


def test_every_stage_has_a_page_and_the_track_has_a_page():
    """每个系列目录与合集根目录都要有 `_index.md`（分类链靠它）。"""
    assert (DOCS / "_index.md").is_file()
    for stage_dir in STAGES.values():
        page = DOCS / stage_dir / "_index.md"
        assert page.is_file(), "系列页不存在：{}".format(page)


def test_the_rules_table_knows_the_redis_track():
    """规则表里有 redis 合集，8 个系列，系列目录与本文件一致。"""
    rules = json.loads(RULES.read_text(encoding="utf-8"))
    tracks = {t["id"]: t for t in rules["tracks"]}
    assert "redis" in tracks, "规则表里没有 redis 合集"

    track = tracks["redis"]
    assert track["fallback_stage"] in STAGES, \
        "fallback_stage 必须指向一个存在的系列"
    assert [s["id"] for s in track["stages"]] == sorted(STAGES), \
        "系列 id 必须是 L1..L8 且有序"
    for stage in track["stages"]:
        assert stage["dir"] == STAGES[stage["id"]], \
            "{} 的目录名与文档里的不一致：{}".format(
                stage["id"], stage["dir"])


# --------------------------------------------------------------- 2. 体例
def test_every_article_has_only_a_description_in_its_front_matter():
    """文章的前置只该有 `description` —— 标题从 H1 抽，分类从祖先目录推。"""
    for article in _articles():
        fields = _front_matter(article.read_text(encoding="utf-8"))
        assert fields, "{} 没有 front matter".format(article.name)
        assert fields["keys"] == ["description"], \
            "{} 的 front matter 字段是 {}，只该有 description".format(
                article.name, fields["keys"])
        assert fields["description"], "{} 的 description 是空的".format(
            article.name)
        assert len(fields["description"]) <= 150, \
            "{} 的 description 有 {} 字，超过 150".format(
                article.name, len(fields["description"]))


def test_every_article_has_the_edit_history_table():
    """「编写人 / 编写内容 / 编写时间」表 —— 审校工具靠它认这是一篇成稿。"""
    for article in _articles():
        text = article.read_text(encoding="utf-8")
        assert "| 编写人 | 编写内容 | 编写时间 |" in text, \
            "{} 缺少「编写人 / 编写内容 / 编写时间」表".format(article.name)


def test_every_article_has_a_clean_h1_and_a_numbered_filename():
    """每篇有 H1，文件名带章号 —— 排序靠文件名，读者靠 H1。

    2026-12-13 标题规范化（5f8471e0）把 H1 里的「NN 」序号前缀去掉了
    （标题单源化），章号只剩文件名上的 ``NN-``。原来「H1 章号 = 文件名
    章号」的断言随规范化过期；现在守两半：H1 在且非空、文件名仍带章号。
    """
    for article in _articles():
        text = article.read_text(encoding="utf-8")
        h1 = re.search(r"^#\s+(\S.*)$", text, re.M)
        assert h1, "{} 没有 H1".format(article.name)
        assert h1.group(1).strip(), "{} 的 H1 是空的".format(article.name)
        _filename_number(article)


def test_every_section_number_carries_the_chapter_number():
    """``## N.M`` 里的 N 必须是本章的章号 —— 目录一打开就知道自己在第几章。

    章号以**文件名前缀**为准（规范化后章号只住在那里）。
    """
    for article in _articles():
        number = _filename_number(article)
        text = article.read_text(encoding="utf-8")
        heads = re.findall(r"^##\s+(\d+)\.(\d+)", text, re.M)
        assert heads, "{} 没有章节标题".format(article.name)
        for chapter, _ in heads:
            assert int(chapter) == number, \
                "{} 的章节号是 {}.x，文件名却是 {} 章".format(
                    article.name, chapter, number)


def test_every_article_ends_with_the_three_closing_sections():
    """文末三段：要点回顾（带清单）、接下来、引用 —— 每篇都一样。

    「要点回顾」里的清单多数文章写成 ``### 关键要点`` 小节，
    也有几篇直接把编号清单挂在小节下 —— 这里只要求**清单真的存在**。
    """
    for article in _articles():
        text = article.read_text(encoding="utf-8")
        recap = re.search(
            r"^##\s+\d+\.\d+\s+本章要点回顾\s*$(.*?)(?=^##\s)", text,
            re.M | re.S)
        assert recap, "{} 缺少「本章要点回顾」小节".format(article.name)
        items = re.findall(r"^\s*\d+\.\s+\S", recap.group(1), re.M)
        assert len(items) >= 5, \
            "{} 的要点回顾只有 {} 条，清单太薄".format(article.name, len(items))
        assert re.search(r"^##\s+\d+\.\d+\s+接下来", text, re.M), \
            "{} 缺少「接下来」小节".format(article.name)
        assert re.search(r"^##\s+引用\s*$", text, re.M), \
            "{} 缺少「引用」小节".format(article.name)
        assert "| 事实 | 出处 |" in text, \
            "{} 的引用表头不是「事实 / 出处」".format(article.name)


# --------------------------------------------------------------- 3. 密度
def test_every_article_cites_the_source_at_least_fifty_times():
    """每篇至少 50 处源码引用（块首锚 + 正文符号引用合计）。

    2027-01-01 正文行号清理之后，正文里的引用从 ``path:行号`` 变成了
    ``path:符号`` —— 口径跟着改成「块首锚 + 正文符号引用」，**阈值不降**：
    少于此说明这篇文章没落到源码上。
    """
    for article in _articles():
        text = article.read_text(encoding="utf-8")
        anchors, symbols, _leftovers = _count_citations(text)
        count = anchors + symbols
        assert count >= MIN_CITATIONS, \
            "{} 只有 {} 处源码引用（块首锚 {} + 正文符号 {}），低于 {}".format(
                article.name, count, anchors, symbols, MIN_CITATIONS)


def test_no_article_puts_line_numbers_back_into_its_prose():
    """正文里不许再有 ``path:行号`` —— 代码已经贴出来了，行号是多余的。

    块首锚注释**保留**行号（闸门靠它逐字核对），正文内联只写符号。
    这条守卫盯的是回潮：谁再往散文里写行号，这里就红。
    """
    for article in _articles():
        text = article.read_text(encoding="utf-8")
        _anchors, _symbols, leftovers = _count_citations(text)
        assert not leftovers, \
            "{} 的正文里还有行号引用：{}".format(
                article.name, "、".join(sorted(set(leftovers))[:5]))


def test_every_article_pins_the_version():
    """每篇都要说清版本坐标 —— 行号与符号都只在某一版树上成立。"""
    for article in _articles():
        text = article.read_text(encoding="utf-8")
        assert VERSION_HEAD in text, \
            "{} 没有标版本坐标（HEAD {}）".format(article.name, VERSION_HEAD)
        assert "/work/ai/cwork/redis" in text, \
            "{} 没写源码树路径".format(article.name)


# --------------------------------------------------------------- 4. 引用为真
def test_every_citation_resolves_against_the_real_source_tree():
    """源码树在本地时，逐条核对引用（读不到就跳过）。"""
    if not SOURCE_TREE.is_dir():
        import pytest
        pytest.skip("读不到 redis 源码树：{}".format(SOURCE_TREE))

    result = subprocess.run(
        [sys.executable, "tools/check-source-citations.py",
         "--source", str(SOURCE_TREE), "--docs", "docs/source-tracks/redis"],
        cwd=str(REPO_ROOT), capture_output=True, text=True)
    assert result.returncode == 0, \
        "源码引用核对没过：\n{}{}".format(result.stdout, result.stderr)


def test_the_citation_checker_is_actually_able_to_run():
    """核对器本身要能跑 —— 它坏了会「全绿」，那比不核对更坏。"""
    if not SOURCE_TREE.is_dir():
        import pytest
        pytest.skip("读不到 redis 源码树：{}".format(SOURCE_TREE))
    result = subprocess.run(
        [sys.executable, "tools/check-source-citations.py", "--help"],
        cwd=str(REPO_ROOT), capture_output=True, text=True)
    assert result.returncode == 0
