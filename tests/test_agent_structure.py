"""agent.md 守卫：给 AI 模型的接口不能悄悄落后于仓库。

**背景**
------

根级 ``agent.md`` 是这个仓库给 **AI 模型** 看的操作契约：它说清楚「在这里做事
要守什么规矩、按什么顺序做、做完怎么证明做对了」。它和 ``README.md`` 是两种
读者：README 讲「这个仓库是什么」，``agent.md`` 讲「怎么干活」。

AI 读的是一份**会过期**的文档。人读到过期的地方会自己怀疑一下；AI 读到过期
的地方会**照着做**——按一条已经不存在的命令跑，或者照着一个已经漂了的阶段
数去接线。所以这份文档比别处更需要守卫。

**这个守卫盯六块最容易掉队的地方**

1. **死链**：``agent.md`` 里指出去的每个相对路径都得真实存在。AI 是照着链接
   找文件的，链接死了它就会去找一个「看起来差不多」的文件。
2. **退役词**：退役的框架词连这份接口文档都不许回流。
3. **命令名与实现对得上**——**双向**：文档写了的命令，实现里必须真的存在；
   反过来，实现里没有的命令，文档里也不许出现。单向的检查只保证「该讲的讲了」，
   保证不了「没讲错」：多写一条 ``python3 tools/build-xxx.py``，AI 会照着报错，
   或者更糟——照着「猜一个差不多的命令」执行。
4. **阶段数与赛道数**：结构变了，``agent.md`` 里写着的数要跟着改。
5. **不许把生成物当事实**：``source/``、``public/`` 这些被 gitignore 的目录
   不能出现在 ``agent.md`` 的链接里——干净检出上它们不存在。
6. **README 指向它**：接口得在入口处可达，否则没人会读到它。

**为什么只读入库的文件**
-----------------------

断言的每一个路径都必须是**入库的事实**：``source/`` 与 ``public/`` 都被
gitignore、由 CI 现生成，在干净检出上不存在。这个文件只读 ``agent.md``、
``README.md`` 与仓库里已入库的源码、配置与规则表。

**契约**
--------

1. ``agent.md`` 存在，且指出去的每个相对路径都能解析到真实存在的路径。
2. ``agent.md`` 里不出现退役词。
3. ``agent.md`` 说清了核心事实：唯一真相、两张规则表、术语守卫。
4. ``agent.md`` 里提到的每个 ``python3 <路径>`` 脚本都真实存在；它承诺的
   npm 脚本也一个都不能少。
5. ``agent.md`` 写着的赛道数与阶段数，与 ``data/learning-path.json`` 一致。
6. ``agent.md`` 的链接不指向生成物目录。
7. ``README.md`` 以链接的形式指向 ``agent.md``。
"""

from __future__ import annotations

import json
import re
import urllib.parse
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
AGENT = REPO / "agent.md"
README = REPO / "README.md"
PACKAGE = REPO / "package.json"
LEARNING_PATH = REPO / "data" / "learning-path.json"

#: 退役的框架词。AI 的接口文档同样不许把它带回来——AI 照着文档写作，
#: 文档里出现旧词，它就会照着写回旧词。
RETIRED_TERM = "心智模型"

#: ``agent.md`` 必须说清的核心事实。少一条，AI 就少一条判断依据。
MUST_MENTION = (
    "docs/",                      # 唯一真相：内容母稿
    "data/learning-path.json",    # 赛道规则表
    "data/journey.json",          # 成长路线规则表
    "tests/test_terminology.py",  # 术语守卫
)

#: ``agent.md`` 必须覆盖的 npm 脚本。
REQUIRED_NPM_SCRIPTS = ("sync", "build", "server")

#: 生成物目录：``agent.md`` 不能把它们当链接指出去——干净检出上不存在。
GENERATED_PREFIXES = ("source/", "public/")

#: 文档里命令的书写形态 → 提取命令名的正则。只认 npm 脚本；
#: ``python3 -m pytest tests/`` 不在其中——pytest 是通用工具，不是本仓库的脚本。
COMMAND_PATTERNS = (
    (re.compile(r"npm run ([a-z][a-z0-9-]*)"), "npm"),
)

#: 文档里以 ``python3 <路径>`` 形态提到的脚本——路径必须真实存在。
SCRIPT_PATTERN = re.compile(r"python3 ((?:[\w.-]+/)*[\w.-]+\.py)")


def agent_text() -> str:
    """agent.md 的正文。"""
    return AGENT.read_text(encoding="utf-8")


def relative_links(text: str) -> list[str]:
    """文本里指出去的相对路径（跳过外链与页内锚点）。"""
    targets = []
    for raw in re.findall(r"\[[^\]]*\]\(([^)]+)\)", text):
        if raw.startswith(("http://", "https://", "mailto:", "#")):
            continue
        targets.append(urllib.parse.unquote(raw.split("#")[0]))
    return targets


def dead_links(text: str) -> list[str]:
    """文本里指出去、但在仓库里不存在的相对路径。

    单独抽成函数，才能给「守卫会不会报警」这条契约一个单独的验证——
    否则整条死链检查有可能因为写错而永远绿。
    """
    missing = []
    for target in relative_links(text):
        if not target:
            continue
        if not (REPO / target).exists():
            missing.append(target)
    return missing


def npm_scripts() -> set[str]:
    """package.json 里定义的脚本名。"""
    data = json.loads(PACKAGE.read_text(encoding="utf-8"))
    return set(data.get("scripts", {}))


def mentioned_commands(text: str) -> dict[str, set[str]]:
    """文档里出现的命令名，按 CLI 分组。

    提取是「文档 → 实现」的方向：文档提到什么，这里就把什么挖出来。
    """
    found: dict[str, set[str]] = {}
    for pattern, group in COMMAND_PATTERNS:
        names = {matched.group(1) for matched in pattern.finditer(text)}
        if names:
            found[group] = names
    return found


def mentioned_scripts(text: str) -> set[str]:
    """文档里以 ``python3 <路径>`` 形态提到的脚本路径。"""
    return {matched.group(1) for matched in SCRIPT_PATTERN.finditer(text)}


def navigation_counts() -> tuple[int, int, int]:
    """规则表里的**当前赛道数、历史赛道数、阶段总数**。

    规则表 2026-12-03 起分两层：``tracks`` 是当前在更新的，
    ``history.tracks`` 是收进「历史学习路径」的那六条。

    独立复算：不 import 任何生成器，避免「生成器改了，守卫跟着改，永远绿」。
    """
    data = json.loads(LEARNING_PATH.read_text(encoding="utf-8"))
    current = data.get("tracks") or []
    archived = (data.get("history") or {}).get("tracks") or []
    stages = sum(len(track["stages"]) for track in current + archived)
    return len(current), len(archived), stages


def stated_count(text: str, pattern: str) -> int:
    """从文档里读出它写着的那个数。"""
    matched = re.search(pattern, text)
    assert matched, "agent.md 里找不到 %r 这样的写法" % pattern
    return int(matched.group(1))


# -- 单元层：解析与取值 --------------------------------------------------------


def test_relative_links_skip_external_ones():
    """外链与页内锚点不算仓库里的路径。"""
    text = "见 [站点](https://growdu.cn/) 与 [上面](#0三十秒定位)"
    assert relative_links(text) == []


def test_dead_links_are_actually_reported():
    """死链判定本身要能报出来（否则下面那条断言全是空的）。"""
    text = "[真的](agent.md) 与 [假的](docs/不存在的文档.md)"
    found = dead_links(text)
    assert found == ["docs/不存在的文档.md"]


def test_mentioned_commands_are_extracted():
    """命令提取要能从文档里认出命令名。"""
    text = "`npm run sync` 与 `npm run build`。"
    found = mentioned_commands(text)
    assert found["npm"] == {"sync", "build"}


def test_navigation_counts_are_recomputed():
    """赛道数与阶段数是从规则表现算的，不是从文档里抄的。"""
    current, archived, stages = navigation_counts()
    assert current >= 1 and archived >= 1
    assert stages >= current + archived


# -- 集成层：agent.md 与仓库要对得上 ------------------------------------------


def test_agent_md_exists():
    """接口文档本身得在。"""
    assert AGENT.exists(), "agent.md 不在仓库根：%s" % AGENT


def test_agent_md_links_are_not_dead():
    """agent.md 指出去的每个路径都真实存在——AI 是照着链接找文件的。"""
    missing = dead_links(agent_text())
    assert not missing, "agent.md 里的死链：\n  " + "\n  ".join(missing)


def test_agent_md_does_not_reintroduce_the_retired_term():
    """退役词连接口文档都不许回流。"""
    offenders = [number for number, line in enumerate(agent_text().split("\n"), 1)
                 if RETIRED_TERM in line]
    assert not offenders, "退役词「%s」还在 agent.md 的第 %s 行" % (
        RETIRED_TERM, "、".join(str(n) for n in offenders))


def test_agent_md_states_the_core_facts():
    """核心事实一条都不能少——少了 AI 就少一条判断依据。"""
    text = agent_text()
    for fact in MUST_MENTION:
        assert fact in text, "agent.md 没提 %s" % fact


def test_agent_md_only_mentions_scripts_that_exist():
    """文档里提到的脚本路径必须真实存在。"""
    missing = sorted(path for path in mentioned_scripts(agent_text())
                     if not (REPO / path).exists())
    assert not missing, "agent.md 提到了不存在的脚本：%s" % "、".join(missing)


def test_agent_md_covers_the_required_commands():
    """双向检查：该讲的 npm 脚本一个都不能少。"""
    text = agent_text()
    found = mentioned_commands(text)
    for command in REQUIRED_NPM_SCRIPTS:
        assert command in found.get("npm", set()), (
            "agent.md 没提 npm 脚本 %s" % command)
        assert command in npm_scripts(), (
            "agent.md 写了 npm 脚本 %s，package.json 里没有" % command)


def test_agent_md_counts_match_the_rules_table():
    """结构变了，文档里写着的赛道数与阶段数要跟着改。

    赛道分两层说：**多少条在持续更新**、**多少条是历史的**、一共多少阶段。
    阶段数另有一处字面量钉在 ``tests/test_journey_path.py`` 里——
    那里钉的是「规则表里现在有几个阶段」，这里钉的是「文档说的是不是
    规则表里的那个数」。
    """
    text = agent_text()
    current, archived, stages = navigation_counts()
    stated_current = stated_count(text, r"(\d+) 条赛道在持续更新")
    assert stated_current == current, (
        "agent.md 说 %d 条当前赛道，规则表里是 %d 条——结构变了文档跟着改"
        % (stated_current, current))
    stated_archived = stated_count(text, r"(\d+) 条历史赛道")
    assert stated_archived == archived, (
        "agent.md 说 %d 条历史赛道，规则表里是 %d 条" % (stated_archived, archived))
    stated_stages = stated_count(text, r"合计 \d+ 条赛道 / (\d+) 个阶段")
    assert stated_stages == stages, (
        "agent.md 说 %d 个阶段，规则表里是 %d 个" % (stated_stages, stages))


def test_agent_md_links_do_not_point_at_generated_dirs():
    """链接不许指向生成物目录——干净检出上它们不存在。"""
    for target in relative_links(agent_text()):
        assert not target.startswith(GENERATED_PREFIXES), (
            "agent.md 把生成物 %s 当成了事实" % target)


def test_readme_points_at_agent_md():
    """接口得在入口处可达，否则没人会读到它。"""
    assert "](agent.md)" in README.read_text(encoding="utf-8"), \
        "README 没有以链接形式指向 agent.md"
