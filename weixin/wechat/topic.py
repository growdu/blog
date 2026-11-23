"""主题白名单：哪些文章可以进草稿箱。

公众号草稿箱是给读者看的目录，不是语料的镜像。语料里有 571 篇文章，
草稿箱里该有的只有其中讲 PostgreSQL 的那一部分——所以「哪一篇能进草稿箱」
是一条**规则**，不是跑完之后的副产品。

规则写在 ``weixin/topics.json`` 里，那是唯一的出处：改规则不用改代码，
代码里也不留一份副本——两份规则迟早会说不到一处，而「规则悄悄换了」是
最难发现的一种变化。

一条规则由四种判据组成，命中**任意**一条就算属于这个主题：

``categories``
    文章分类链里出现过的分类名。分类是作者自己写的，最接近「这篇文章讲什么」。
``keywords``
    slug 或标题里出现的词，不分大小写。用来认领散落在别处、没进分类树的文章
    （openGauss、DCF、repmgr 这些就属于这一类）。
``paths``
    slug 的路径前缀。分类名会改，目录结构不会——分类认不出的时候靠它兜底。
``slugs``
    直接点名。前三条都认不出来的文章用它兜住，比如标题和内容都不带关键词、
    只是碰巧放在 PostgreSQL 目录下的那几篇。

四种判据是并集：命中一条就算命中。这样每种判据都可以只管自己擅长的那部分，
不必为了「一条规则表达清楚」把四种揉成一条又长又脆的关键词串。
"""

from __future__ import annotations

import json
from pathlib import Path

__all__ = ["MATCHERS", "classify", "load_spec", "matches", "select"]

#: 一个主题的规则由哪几种判据组成。
MATCHERS = ("categories", "keywords", "paths", "slugs")


def load_spec(path: Path) -> dict:
    """读主题白名单。

    **文件必须在。** 这里不像合集配置那样「文件不在就退回默认」：合集没有
    就是没有合集，而主题过滤的文件不在意味着「哪些文章可以发」没人说了算。
    那种情况下宁可停下来报错，也不要在读者看得见的草稿箱里放进不该有的文章。

    文件坏了是错，不是回退。规则是人写的，写坏了还照跑，出来的就是另一批
    文章——所以这里抛 :class:`ValueError`，让跑的人看见。
    """
    path = Path(path)
    if not path.is_file():
        raise ValueError(
            "主题白名单不在: {}（要么补上这个文件，要么加 --any-topic "
            "明确说过滤不要了）".format(path))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError("主题配置读取失败: {} ({})".format(path, error)) from error
    if not isinstance(data, dict) or not isinstance(data.get("topics"), dict):
        raise ValueError('主题配置格式错误: 需要 {"topics": {...}} 的 JSON 对象')
    topics = data["topics"]
    for name, rule in topics.items():
        if not isinstance(rule, dict):
            raise ValueError("主题「{}」的规则必须是对象".format(name))
        for key in MATCHERS:
            value = rule.get(key, [])
            if not isinstance(value, list) or not all(
                    isinstance(item, str) for item in value):
                raise ValueError(
                    "主题「{}」的 {} 必须是字符串数组".format(name, key))
    return topics


def matches(post, rule) -> bool:
    """这一篇是不是这个主题的。

    四种判据是并集：命中任意一条就算命中。
    """
    categories = {str(name).strip().lower()
                  for name in getattr(post, "categories", ())}
    wanted = {str(name).strip().lower() for name in rule.get("categories", [])}
    if categories & wanted:
        return True

    slug = str(getattr(post, "slug", ""))
    if any(slug == str(item) for item in rule.get("slugs", [])):
        return True
    if any(slug.startswith(str(item)) for item in rule.get("paths", [])):
        return True

    blob = (slug + " " + str(getattr(post, "title", ""))).lower()
    return any(str(item).lower() in blob for item in rule.get("keywords", []))


def classify(post, rules) -> str | None:
    """这一篇属于哪个主题；不属于任何主题就是 ``None``。"""
    for name, rule in rules.items():
        if matches(post, rule):
            return name
    return None


def select(posts, rules) -> tuple:
    """把文章分成「属于某个主题的」和「不属于任何主题的」。

    返回 ``(kept, filtered)``：``kept`` 是 ``(文章, 主题名)``，``filtered``
    是被过滤掉的文章。被过滤掉的那些**必须被说出来**——「漏掉一篇」和
    「规则没覆盖到」在结果里长得一模一样，只有把清单打出来才分得清。

    空规则意味着「什么都不属于任何主题」，于是**什么都不发**。想全都发是
    另一件事，由命令行上的 ``--any-topic`` 说。
    """
    kept = []
    filtered = []
    for post in posts:
        name = classify(post, rules)
        if name is None:
            filtered.append(post)
        else:
            kept.append((post, name))
    return kept, filtered
