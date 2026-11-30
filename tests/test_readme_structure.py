"""README 守卫：总览不能悄悄落后于仓库。

**背景**
------
根级 `README.md` 是这个仓库的**总览**：讲清楚整体架构与模块划分。它每隔
一段时间就会落后于代码——新增的模块、新立的设计、跑起来的流水线，事实已经
变了，总览还写着上一版。那不是排版问题：**README 是别人判断「这个仓库现在
是什么」的入口**，入口说错了，后面接手的人就得从头翻代码。

这个守卫盯四块最容易掉队的地方：

1. **死链**：README 里指出去的每个相对路径都得真实存在。
2. **两根轴**：赛道页 `/learning/` 与成长路线页 `/journey/`——它们各有自己的
   规则表、生成器和契约测试，README 至少要指对地方。
3. **术语守卫**：退役词不许回流，README 也在守卫范围内。
4. **草稿箱的四个维护能力与两份新 spec**：它们是 2026-11 的新东西。

**为什么只读入库的文件**
-----------------------
断言的每一个路径都必须是**入库的事实**，不是本地产物：``source/`` 与
``public/`` 都被 gitignore、由 CI 现生成——在干净检出上它们不存在，拿它们
当断言依据，测试就会在「主工作区绿、干净检出红」。所以这个文件只读
``README.md`` 与仓库里已入库的源码、配置与规格。

**契约**
--------
1. README 里所有相对链接都能解析到真实存在的路径。
2. README 写清楚了赛道页与成长路线页（各自的页面、规则表、生成器）。
3. README 写清楚了术语守卫（守卫文件、两个替代词）。
4. README 里不出现退役词。
5. README 写清楚了草稿箱的四个维护能力，而且**命令名与实现对得上**——
   README 写了 ``dedup``，CLI 里就得真的注册了 ``dedup``。
6. README 写清楚了 ``publish/spec/`` 下的五份规格，且每份都存在。
7. README 说公众号有 N 个模块，磁盘上就得真的是 N 个。
"""

from __future__ import annotations

import ast
import json
import re
import urllib.parse
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
README = REPO / "README.md"
CLI = REPO / "weixin" / "wechat" / "cli.py"
TOPICS = REPO / "weixin" / "topics.json"
PRUNE_TOOL = REPO / "weixin" / "tools" / "prune-drafts.py"
SPEC_DIR = REPO / "publish" / "spec"

#: 退役的框架词。README 是仓库总览，不许把它带回来。
RETIRED_TERM = "心智模型"

#: 两个替代说法——README 要说清楚它们各自管什么。
REPLACEMENT_TERMS = ("核心机制", "方法论")

#: README 必须指到的两根轴：页面、规则表、生成器。
AXES = (
    ("/learning/", "data/learning-path.json", "tools/build-learning-path.py"),
    ("/journey/", "data/journey.json", "tools/build-journey.py"),
)

#: 草稿箱的四个维护能力。CLI 子命令与独立脚本分开登记。
DRAFT_BOX_COMMANDS = ("dedup", "rebuild-ledger")
DRAFT_BOX_FILES = ("weixin/topics.json", "weixin/wechat/topic.py",
                   "weixin/tools/prune-drafts.py")

#: publish/spec 下必须被 README 指到的五份规格。
SPECS = ("00-架构设计.md", "06-发布计划与调度.md", "07-视频发布契约.md",
         "08-站点IP骨架.md", "09-长视频三档.md")


def readme() -> str:
    """README 的正文。"""
    return README.read_text(encoding="utf-8")


def relative_links(text: str) -> list[str]:
    """README 里指出去的相对路径（跳过外链与页内锚点）。"""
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


def cli_subcommands() -> set[str]:
    """CLI 里真的注册了的子命令名。

    用 ``ast`` 读而不是正则扫文本：``add_parser`` 的第一个参数是**字符串常量**，
    读出来就能断言「README 写了的命令确实注册了」，不会因为注释或帮助文本里
    提到同一个词就误判。
    """
    tree = ast.parse(CLI.read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr != "add_parser":
            continue
        if node.args and isinstance(node.args[0], ast.Constant) \
                and isinstance(node.args[0].value, str):
            names.add(node.args[0].value)
    return names


def wechat_module_count() -> int:
    """公众号 adapter 的模块数（``weixin/wechat/*.py``）。"""
    return len(list((REPO / "weixin" / "wechat").glob("*.py")))


# -- 单元层：解析与取值 --------------------------------------------------------


def test_relative_links_skip_external_ones():
    """外链与页内锚点不算仓库里的路径。"""
    text = "见 [站点](https://growdu.cn/) 与 [上面](#二整体架构)"
    assert relative_links(text) == []


def test_relative_links_are_unquoted():
    """中文路径可能被 URL 编码过，解码后才是真实路径。"""
    text = "[规范](aiv/%E4%BA%BA%E6%A0%BC%E8%A7%84%E8%8C%83.md)"
    assert relative_links(text) == ["aiv/人格规范.md"]


def test_cli_subcommands_are_read_from_the_source():
    """子命令确实是从源码读出来的注册表。"""
    names = cli_subcommands()
    assert "scan" in names, "连最早的 scan 都没读到，解析方式坏了"
    assert "dedup" in names


def test_dead_links_are_actually_reported():
    """死链判定本身要能报出来（否则下面那条断言全是空的）。"""
    text = "[真的](README.md) 与 [假的](publish/spec/不存在的规格.md)"
    found = dead_links(text)
    assert found == ["publish/spec/不存在的规格.md"]


# -- 集成层：README 与仓库要对得上 --------------------------------------------


def test_readme_links_are_not_dead():
    """README 指出去的每个路径都真实存在。"""
    missing = dead_links(readme())
    assert not missing, "README 里的死链：\n  " + "\n  ".join(missing)


def test_readme_covers_the_two_axes():
    """两根轴各自的页面、规则表、生成器都要在 README 里。"""
    text = readme()
    for page, rules, generator in AXES:
        assert page in text, "README 没提页面 %s" % page
        assert rules in text, "README 没提规则表 %s" % rules
        assert generator in text, "README 没提生成器 %s" % generator


def test_readme_covers_the_terminology_guard():
    """术语守卫与两个替代说法都要写清楚。"""
    text = readme()
    assert "tests/test_terminology.py" in text, "README 没提术语守卫的文件"
    for term in REPLACEMENT_TERMS:
        assert term in text, "README 没提替代说法「%s」" % term


def test_readme_does_not_reintroduce_the_retired_term():
    """退役词连总览都不许回流。"""
    text = readme()
    offenders = [number for number, line in enumerate(text.split("\n"), 1)
                 if RETIRED_TERM in line]
    assert not offenders, "退役词「%s」还在 README 的第 %s 行" % (
        RETIRED_TERM, "、".join(str(n) for n in offenders))


def test_readme_covers_the_draft_box_commands():
    """草稿箱的四个维护能力都要在 README 里。"""
    text = readme()
    for command in DRAFT_BOX_COMMANDS:
        assert command in text, "README 没提命令 %s" % command
    for path in DRAFT_BOX_FILES:
        assert path in text, "README 没提 %s" % path


def test_readme_command_names_match_the_implementation():
    """README 写了的命令，CLI 里必须真的注册了。"""
    names = cli_subcommands()
    missing = [command for command in DRAFT_BOX_COMMANDS if command not in names]
    assert not missing, "README 写了这些命令，CLI 里没有：%s" % missing


def test_readme_mentions_the_topic_whitelist_config():
    """主题白名单的配置是真的（且是唯一出处：JSON，不是代码里的副本）。"""
    assert TOPICS.exists(), "主题白名单的配置不在 %s" % TOPICS
    data = json.loads(TOPICS.read_text(encoding="utf-8"))
    assert data.get("topics"), "主题白名单是空的——配置不在就停下来报错，不是「全发」"


def test_readme_covers_the_five_specs():
    """五份规格都要在 README 里点到，且每份都真实存在。"""
    text = readme()
    for name in SPECS:
        assert name in text, "README 没提规格 %s" % name
        assert (SPEC_DIR / name).exists(), "规格文件不在：%s" % (SPEC_DIR / name)


def test_readme_module_count_matches_the_disk():
    """README 说公众号有 N 个模块，磁盘上就得真的是 N 个。"""
    text = readme()
    matched = re.search(r"weixin/wechat/`\s*(\d+)\s*个模块", text)
    assert matched, "README 里找不到公众号模块数的写法（`weixin/wechat/` N 个模块）"
    claimed = int(matched.group(1))
    actual = wechat_module_count()
    assert claimed == actual, (
        "README 说 %d 个模块，磁盘上是 %d 个——模块增减了，README 跟着改"
        % (claimed, actual))
