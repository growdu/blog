#!/usr/bin/env python3
"""把全站每一篇文章归到「合集 + 系列」，生成学习路径页面。

**为什么要有这个工具**
------------------
站上有 574 篇文章，分在 43 个分类里，但**没有一条覆盖全站的学习路径**：
目前只有一条 PostgreSQL 源码修炼之路（14 章）和一条高考系列。
首页的 9 个徽章只盖到 9 个分类，`数据库`(154)、`数据库深入`(94)、
`Linux`(38)、`AI`(29) 这些大头都没有入口。读者从一篇文章落地之后，
**没有任何一条通向「下一篇该读什么」的可靠路径**。

**分类规则在哪**
----------------
规则不在这个文件里，在仓库根的 ``data/learning-path.json``——那是人工策展的
部分：8 个合集，每个合集几个系列，每个系列一条条匹配规则。
改那个文件就能改路径，不用改代码。

**怎么分类**
------------
读 ``source/_posts/``（sync 之后的产物，front matter 和最终 permalink 都是对的），
对每篇文章：

1. 按合集顺序试 ``track_match``，第一条命中的就是它的合集；
2. 在合集内按系列顺序试 ``stages[].match``，第一条命中的就是它的系列；
3. 都不中就落到 ``fallback_stage``（通常是最后一个系列）。

**分类不出来的怎么办**
----------------------
一条都匹配不上的文章会进 ``unclassified`` 清单，脚本以非零退出码结束，
``tests/test_learning_path.py`` 也会因此失败——**漏归类必须补规则，不许悄悄
塞进兜底系列**。

落进 ``fallback_stage`` 的文章（也就是「没有专属规则」的那些）同样被记在
``stage["fallback_posts"]`` 里，守卫测试钉住它是空的：**兜底只防崩溃，
不防偷懒**。

**产物**
------
    source/learning/index.md           总览页（合集地图 + 从哪开始）
    source/learning/<track>/index.md   每个合集一页（系列表 + 全部文章）
    source/_data/learning.json         给首页/主题用的结构化数据

用法：

    python3 tools/build-learning-path.py            # 生成
    python3 tools/build-learning-path.py --check    # 只检查，不写文件
    python3 tools/build-learning-path.py --json out.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import OrderedDict
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from site_root import permalink as _permalink  # noqa: E402
from site_root import rooted_path as _rooted_path  # noqa: E402
from site_root import absolute_url as _absolute_url  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
POSTS_DIR = REPO_ROOT / "source" / "_posts"
DOCS_DIR = REPO_ROOT / "docs"
RULES_FILE = REPO_ROOT / "data" / "learning-path.json"
OUT_DIR = REPO_ROOT / "source" / "learning"
DATA_OUT = REPO_ROOT / "source" / "_data" / "learning.json"

FRONT_MATTER = re.compile(r"^---\n(.*?)\n---\n", re.S)

#: ``tools/sync-hexo.py`` 里的同名集合：这些目录整棵不进产物。
#: 两处必须一致 —— 少一个，多出来的文章就成了「没归类」的噪声。
EXCLUDED_DIR_NAMES = frozenset({
    "tests", "test", "fixtures", "plans", "pipeline",
    "build", "out", "_staging", "frames",
})

#: 文件名开头的编号（``ai/03_AI怎么读懂文字``、``.../07-btree-index``）。
#: 带编号的说明它自己是一条有序的系列，系列内要按编号排，不能按时间排。
LEADING_NUMBER = re.compile(r"^(?:.*/)?(\d+)(?:[-_]|$)")
#: 系列目录页里列表项 / 表格行上的链接（章节表）。
_INDEX_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)#\s]+)(?:#[^)]*)?\)")
_INDEX_LIST_ITEM_RE = re.compile(r"^(?:[-*+]|\d+\.)\s+")
#: 章节表里没登记的文章：排在登记了的之后（同日平局内）。
_UNLISTED = 1 << 30
#: 系列目录页章节表缓存：{系列目录（相对 source/_posts）: {slug: 位次}}。
_SERIES_INDEX_POS: dict[str, dict[str, int]] = {}


def _slug_of(target: str) -> str:
    """``a/b/<slug>/index.md`` → ``<slug>``；``a/b/<name>.md`` → ``<name>``。

    sync 把 ``<slug>/index.md`` 拍平成 ``<slug>.md``，带编号的 ``NN-xxx.md``
    原名保留——两种形态的 slug 都能和文章的 ``rel`` 末段对上。
    """
    parts = target.rstrip("/").split("/")
    last = parts[-1]
    if last == "index.md":
        return parts[-2] if len(parts) > 1 else ""
    return last[:-3] if last.endswith(".md") else last


def series_index_positions(series_rel: str) -> dict[str, int]:
    """系列目录页（``docs/<系列>/_index.md``）章节表里每篇的位次。

    agent.md 与 review/README 都写明：**系列目录页章节表里链接出现的先后，
    就是读者应该读的先后**——检查器判「下一篇」也以它为第二层真相源。知识树
    的文章 ``order`` 却按日期派生：同一天批量写的文章（一个系列一次落三篇
    是常态）会退化成按路径字典序，深挖文排到起步文前面；想纠正只能手改派生
    json，而幂等测试又不允许。所以把章节表请进排序键，**只在同日平局时**
    说话（见 ``sort_key``）。

    只收列表项与表格行上的链接——引用块、正文里散落的链接不是章节表，
    与 ``tools/review-check.py`` 的 ``_chapter_links`` 同一口径。
    """
    cached = _SERIES_INDEX_POS.get(series_rel)
    if cached is not None:
        return cached
    positions: dict[str, int] = {}
    index = DOCS_DIR / series_rel / "_index.md"
    if index.is_file():
        for line in index.read_text(encoding="utf-8", errors="replace").split("\n"):
            s = line.strip()
            if not s or s.startswith((">", "<!--")):
                continue
            if not (s.startswith("|") or _INDEX_LIST_ITEM_RE.match(s)):
                continue
            for m in _INDEX_LINK_RE.finditer(s):
                if not m.group(1).endswith(".md"):
                    continue
                slug = _slug_of(m.group(1))
                if slug and slug != "_index":
                    positions.setdefault(slug, len(positions))
    _SERIES_INDEX_POS[series_rel] = positions
    return positions


def _index_tiebreak(post: dict) -> tuple[int, str]:
    """同日平局时的末项：章节表位次在前，登记过的排在没登记的之前；都不是就按路径。"""
    rel = post["rel"]
    positions = series_index_positions(rel.rsplit("/", 1)[0])
    return (positions.get(_slug_of(rel), _UNLISTED), rel)


def sort_key(post: dict):
    """系列内的排序键。

    **带编号的系列在前，按编号排；其余按时间由早到晚。**

    为什么要分开：站内不少系列是 ``ai/01_``、``ai/02_`` 这样带前缀编号的，
    编号就是作者自己定的顺序（同一批文章常常是同一天写的，按时间排会退化成
    按字典序排，``10_`` 会排在 ``2_`` 前面）。而没有编号的文章，早的一般是
    更基础的。

    **同一天写的按系列目录页章节表定序**（2026-12-27 起）：``<slug>/index.md``
    形态的文章没法靠文件名编号，批量落库的同日文章此前只能按路径字典序——
    gpu-systems L3 的深挖文因此排到起步文前面，作者手改派生 json 又被幂等
    测试打回。现在平局交给章节表（``series_index_positions``），不同日期的
    仍按日期，章节表只在同日之间说话。
    """
    name = post["rel"].rsplit("/", 1)[-1]
    m = LEADING_NUMBER.match(name)
    tie = _index_tiebreak(post)
    if m:
        return (0, int(m.group(1)), post["date"], tie)
    return (1, 0, post["date"], tie)


# --- 读文章 -----------------------------------------------------------------


def _load_sync():
    """按路径加载 ``tools/sync-hexo.py``。

    借它的 ``_front_matter_title()``：**解 YAML 标题只有一份实现**。
    sync 把标题写成 ``title: "...数据库\\"脱颖而出\\""``（引号是 YAML 转义过的），
    生成器必须用同一个解析器把它还原成 ``…"脱颖而出"``。
    自己另写一份 ``.strip('"')`` 就会漏掉转义 —— 末尾多出一个孤零零的反斜杠，
    Markdown 链接就解析不出来了（整行退化成纯文本，页面上那条文章点不开）。
    """
    import importlib.util

    path = REPO_ROOT / "tools" / "sync-hexo.py"
    spec = importlib.util.spec_from_file_location("sync_hexo", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_SYNC_MODULE = None


def _front_matter_title(text: str) -> str:
    """取 front matter 里的标题（YAML 转义由 sync 的解析器负责）。"""
    global _SYNC_MODULE
    if _SYNC_MODULE is None:
        _SYNC_MODULE = _load_sync()
    return _SYNC_MODULE._front_matter_title(text) or ""


def _fm_list(fm: str, key: str) -> list[str]:
    """读 front matter 里的列表字段（``- a`` 或 ``a, b`` 两种写法都认）。"""
    block = re.search(r"^%s:\s*\n((?:\s*-\s*.+\n)+)" % re.escape(key), fm, re.M)
    if block:
        return [line.strip().lstrip("-").strip().strip('"\'')
                for line in block.group(1).splitlines() if line.strip()]
    scalar = re.search(r"^%s:\s*(.+)$" % re.escape(key), fm, re.M)
    if not scalar:
        return []
    return [x.strip().strip('"\'') for x in scalar.group(1).split(",") if x.strip()]


def read_posts(posts_dir: Path) -> list[dict]:
    """读 ``source/_posts/`` 下的全部文章。

    **为什么读 source/_posts/ 而不是 docs/**：sync 之后这里已经有了
    正确的 front matter、正确的扁平化路径和正确的日期——也就是正确的
    permalink。要在这儿重算一遍 sync 的那套逻辑（git 日期、路径扁平化）
    只会造出第二份真相。

    **``.html`` 的文章也在内**：站上有 3 篇是 HTML 写的（``source-tracks/postgresql/L14-replication-logical/ddl同步架构-html``、
    ``source-tracks/postgresql/logical-replication/sqlserver/sqlserver逻辑复制ddl-html``、``source-tracks/life/L4-hometown/家中对联-html``）。
    它们同样是文章，同样该出现在学习路径里 —— 只收 ``*.md`` 的话，
    学习路径就漏了它们。
    """
    posts = []
    for path in sorted(posts_dir.rglob("*")):
        if path.suffix.lower() not in (".md", ".html", ".htm"):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        m = FRONT_MATTER.match(text)
        fm = m.group(1) if m else ""
        title = _front_matter_title(fm) if fm else ""
        if not title:
            # HTML 文章的标题在 <title> 里（sync 把 front matter 剥了）。
            hm = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
            if hm:
                title = re.sub(r"<[^>]+>", "", hm.group(1)).strip()
        date = ""
        dm = re.search(r"^date:\s*(.+)$", fm, re.M)
        if dm:
            date = dm.group(1).strip()
        rel = path.relative_to(posts_dir).with_suffix("")
        rel = str(rel).replace(os.sep, "/")
        posts.append({
            "rel": rel,
            "title": title or path.stem,
            "date": date,
            "categories": _fm_list(fm, "categories"),
            "tags": _fm_list(fm, "tags"),
            # permalink 用 sync 的那套：日期 + 扁平化路径，带挂载点前缀。
            "url": _permalink(date, rel),
        })
    return posts


def docs_corpus(docs_dir: Path = DOCS_DIR) -> list[dict]:
    """``docs/`` 里的全部文章，按 sync 的展平规则算出它在 ``source/_posts/`` 里的路径。

    **为什么要有第二个语料来源**：生成器读的是 ``source/_posts/``——那是构建
    产物，CI 的 ``site-guard``（不构建产物）里根本没有。而「有没有文章漏掉
    归类」这个问题必须**在没有构建产物的地方也能问**，否则 CI 拦不住它：
    新加一篇文章、忘了写规则，它就悄悄从学习路径里消失了。

    所以这里按 sync 的展平规则（``index.md`` → ``父目录/包名.md``、
    ``.html`` 加 ``-html`` 后缀、排除工程目录）从 ``docs/`` 直接算出路径。

    **和 sync 的展平规则重复了**：是的，这是有意付的重复——重复的是**路径
    展平**（几行），换来的是「构建产物」和「源码树」两条独立的语料。
    :func:`corpus_mismatch` 在构建时把两者对上，对不上就报错。
    """
    posts = []
    for root, dirs, files in os.walk(docs_dir):
        dirs[:] = [d for d in dirs
                   if not d.startswith(".") and d.lower() not in EXCLUDED_DIR_NAMES]
        for name in sorted(files):
            if name.startswith("."):
                continue
            ext = os.path.splitext(name)[1].lower()
            if ext not in (".md", ".html", ".htm"):
                continue
            if name in ("_index.md", "_index.html", "_index.htm"):
                continue
            rel = os.path.relpath(os.path.join(root, name), docs_dir)
            fdir = os.path.dirname(rel)
            if name == "index.md":
                # sync: docs/<包>/index.md → source/_posts/<父>/<包>.md
                slug = os.path.basename(fdir)
                parent = os.path.dirname(fdir)
                flat = os.path.join(parent, slug) if parent and parent != "." else slug
            elif ext in (".html", ".htm"):
                # sync: 展平时给 HTML 文章的文件名加 -html 后缀
                slug = os.path.splitext(name)[0]
                if not slug.endswith("-html"):
                    slug += "-html"
                flat = os.path.join(fdir, slug) if fdir and fdir != "." else slug
            else:
                # sync 落盘时保留文件名，读的时候去掉扩展名
                stem = os.path.splitext(name)[0]
                flat = os.path.join(fdir, stem) if fdir and fdir != "." else stem
            posts.append({
                "rel": flat.replace(os.sep, "/"),
                "source": rel.replace(os.sep, "/"),
                "title": os.path.splitext(name)[0],
                "date": "",
                "categories": [],
                "tags": [],
                "url": "",
            })
    posts.sort(key=lambda p: p["rel"])
    return posts


def source_corpus(docs_dir: Path = DOCS_DIR) -> list[dict]:
    """不构建产物也能拿到的全站语料（``docs/`` 的文章）。"""
    return docs_corpus(docs_dir)


def corpus_mismatch(posts_dir: Path = POSTS_DIR, docs_dir: Path = DOCS_DIR) -> list[str]:
    """``source/_posts/`` 与源码树的语料差异（双向）。

    空列表 = 两边一致。这是**两套展平规则**唯一的交叉验证点：
    ``source_corpus()`` 复制了 sync 的展平逻辑，复制错了这里就会响。
    """
    built = {p["rel"] for p in read_posts(posts_dir)}
    source = {p["rel"] for p in source_corpus(docs_dir)}
    return (["构建产物里多出来的：" + r for r in sorted(built - source)]
            + ["源码树里没进产物的：" + r for r in sorted(source - built)])



# --- 匹配规则 ----------------------------------------------------------------


def match_rule(rule: dict, post: dict) -> bool:
    """一条规则对一篇文章是否成立。

    规则的形式：

    ==========================  ==========================================
    键                          含义
    ==========================  ==========================================
    ``path_prefix``             路径以此开头
    ``path_regex``              路径匹配这个正则（``re.search``）
    ``path_exact``              路径完全等于
    ``category``                分类名完全等于（任一分类命中即可）
    ``tag``                     标签名完全等于
    ``title_contains``          标题含这个子串
    ``any``                     里面的规则**有一条**成立即可
    ``all``                     里面的规则**全部**成立
    ``catch_all``               无条件成立（兜底用）
    ==========================  ==========================================
    """
    if rule.get("catch_all"):
        return True
    if "path_prefix" in rule:
        if not post["rel"].startswith(rule["path_prefix"]):
            return False
    if "path_regex" in rule:
        if not re.search(rule["path_regex"], post["rel"]):
            return False
    if "path_exact" in rule:
        if post["rel"] != rule["path_exact"]:
            return False
    if "category" in rule:
        if rule["category"] not in post["categories"]:
            return False
    if "tag" in rule:
        if rule["tag"] not in post["tags"]:
            return False
    if "title_contains" in rule:
        if rule["title_contains"] not in post["title"]:
            return False
    if "any" in rule:
        if not any(match_rule(r, post) for r in rule["any"]):
            return False
    if "all" in rule:
        if not all(match_rule(r, post) for r in rule["all"]):
            return False
    return True


def match_any(rules: list[dict], post: dict) -> bool:
    return any(match_rule(r, post) for r in rules or [])


#: 角色的优先级：主线 > 素材 > 专题。
#:
#: 分类是自顶向下跑的（系列 → 子阶段），子阶段的规则会**再判一次**
#: 角色。子阶段没有声明 tier 时不该把父系列判出来的「素材」降回
#: 「专题」—— 那就等于子阶段的规则把素材层的标记擦掉了。
TIER_ORDER = {"topic": 0, "material": 1, "spine": 2}


def merge_tier(old: str | None, new: str) -> str:
    """两个角色声明合并成一个：取更「重」的那个。"""
    if old is None:
        return new
    return old if TIER_ORDER.get(old, 0) >= TIER_ORDER.get(new, 0) else new


def tier_of(rules: list[dict], post: dict) -> str:
    """一篇文章的角色：**主线 / 专题 / 素材**。

    叶子只有三种角色，这是「关系梳理清楚」的落点：

    * **主线** —— 有序的连续阅读，有前驱与后继（由 ``spine`` 声明）；
    * **专题** —— 独立深潜，可以单独读；
    * **素材** —— 零散 / 短文 / 草稿 / 外部来源（内部设计稿、分支解读、
      选型对比），不是给读者走的阅读路径。

    规则里带的 ``tier`` 决定「素材」；主线由 ``spine`` 决定；剩下的
    是专题。优先级：主线 > 素材 > 专题。
    """
    for r in rules or []:
        if r.get("tier") and match_rule(r, post):
            return r["tier"]
    return "topic"


# --- 分类 --------------------------------------------------------------------


def all_track_specs(rules: dict) -> list[dict]:
    """展平：当前合集的规则表 + 历史合集的规则表。

    **分类用的是同一份展平列表** —— 历史合集只是换了个位置，
    不是另一套规则：它的 id、系列与匹配规则一个字没改。

    展平后的**顺序变了**（当前在前、历史在后），而匹配规则是
    「从上往下第一条命中即生效」。所以展平顺序必须验过：守卫
    ``tests/test_learning_path.py`` 里有一条逐篇对照，把「每篇文章落在
    哪个合集的哪个系列」跟展平前的结果逐条比，差一条就红。
    """
    specs = list(rules.get("tracks") or [])
    history = rules.get("history") or {}
    specs.extend(history.get("tracks") or [])
    return specs


def history_ids(rules: dict) -> set[str]:
    """历史合集的 id 集合。"""
    history = rules.get("history") or {}
    return {t["id"] for t in (history.get("tracks") or [])}


def classify_stage(members: list[dict], spec_stage: dict,
                   assigned: set) -> dict:
    """把一篇文章分到一个系列（含子阶段）。

    系列与子阶段是**同一套逻辑的递归**（2026-12-04，多叉树）：一个
    ``spec_stage`` 可以有 ``children``，子阶段的规则先于父系列生效 ——
    先命中的先占位。父系列的 ``match`` 兜住整段，子阶段的 ``match``
    把它细分下去。

    返回的 stage dict 与系列同形：``id`` / ``title`` / ``goal`` /
    ``posts`` / ``spine_posts`` / ``extra_posts`` / ``spine_next`` /
    ``children``。
    """
    hit = [p for p in members
           if p["rel"] not in assigned
           and match_any(spec_stage.get("match"), p)]
    for p in hit:
        assigned.add(p["rel"])
    hit.sort(key=sort_key)

    # 角色：主线 / 专题 / 素材。主线由 spine 决定，素材由规则上的
    # ``tier`` 决定，剩下的就是专题。
    stage_rules = spec_stage.get("match") or []
    for p in hit:
        p["tier"] = merge_tier(p.get("tier"), tier_of(stage_rules, p))

    stage = {
        "id": spec_stage["id"],
        "title": spec_stage["title"],
        "goal": spec_stage.get("goal", ""),
        "related_collection": spec_stage.get("related_collection"),
        "posts": hit,
        # 这篇文章是靠兜底系列进来的（没写专属规则）——见 classify() 的注释。
        "fallback_posts": [],
        "children": [],
    }

    # 子阶段：递归下去。子阶段的文章**同时**留在父系列的 posts 里
    # （父系列是这一段的汇总），但父系列渲染时会把它们从「其它材料」
    # 里去掉，免得同一篇出现两次。
    child_assigned = set()
    for spec_child in spec_stage.get("children") or []:
        child = classify_stage(hit, spec_child, child_assigned)
        stage["children"].append(child)

    # 主线章节：`spine` 里的文章在这一段里排在最前面。
    #
    # `spine` 是**独立于 `match` 的另一个键**：match 决定归属，
    # spine 只决定读法。加 spine 不改变任何一篇文章的归属。
    #
    # 规则用 `path_exact`（精确到文件）而不是 `path_prefix`：前缀会同时
    # 命中同前缀的**另一篇**文章。
    spine_rules = spec_stage.get("spine") or []
    spine_posts = []
    if spine_rules:
        # 规则的顺序就是主线的顺序（先起步文，后进阶文）。
        for rule in spine_rules:
            for p in stage["posts"]:
                if p in spine_posts:
                    continue
                if match_rule(rule, p):
                    spine_posts.append(p)
    for p in spine_posts:
        p["tier"] = "spine"
    stage["spine_posts"] = spine_posts

    # 显式的「后继」声明（2026-12-04）：`{"path_exact": "...", "next": "..."}`。
    # 主线是一条**链**，读者读到某篇要知道下一篇是哪篇 —— 这以前
    # 只能靠文件名前缀隐含，现在由规则表明写。
    spine_next = {}
    for rule in spine_rules:
        nxt = rule.get("next")
        if nxt:
            spine_next[rule["path_exact"]] = nxt
    stage["spine_next"] = spine_next

    # 「其它材料」= 这一段的文章减去主线、减去已经落进子阶段的那些。
    child_rels = {p["rel"] for c in stage["children"] for p in c["posts"]}
    stage["extra_posts"] = [p for p in stage["posts"]
                            if p not in spine_posts and p["rel"] not in child_rels]

    return stage


def classify(posts: list[dict], rules: dict) -> tuple[list[dict], list[dict]]:
    """把每篇文章分到「合集 + 系列」。

    返回 ``(tracks, unclassified)``：``tracks`` 是每个合集的系列列表
    （当前合集与历史合集都在里面，靠 ``historical`` 标记区分），
    ``unclassified`` 是没能归到任何合集的文章。
    """
    tracks = []
    used = set()
    historical = history_ids(rules)

    for spec in all_track_specs(rules):
        # 先定合集：这一个合集管的文章是哪些。**必须先判合集再判系列**——
        # 否则合集里的兜底系列（catch_all）会把后面几个合集的文章也吞掉。
        members = [p for p in posts
                   if p["rel"] not in used
                   and match_any(spec.get("track_match"), p)]
        for p in members:
            used.add(p["rel"])

        stages = []
        # 系列之间**互斥**：一篇文章只落一个系列。系列按顺序贪心分配，
        # 先命中先占位 —— 所以规则要按「具体 → 笼统」写。
        assigned = set()
        for spec_stage in spec["stages"]:
            stages.append(classify_stage(members, spec_stage, assigned))

        # 兜底系列：这个合集里一条系列规则都没命中的文章 → 落这儿。
        #
        # **兜底只是防崩溃，不是防偷懒**：文章落进兜底，意味着它没有专属
        # 规则。``tests/test_learning_path.py`` 因此钉住「兜底吸收 0 篇」
        # —— 加了新文章就得给它写规则，不许靠兜底蒙混过关。
        fallback_id = spec.get("fallback_stage") or stages[-1]["id"]
        for stage in stages:
            if stage["id"] != fallback_id:
                continue
            leftover = [p for p in members if p["rel"] not in assigned]
            leftover.sort(key=sort_key)
            stage["posts"].extend(leftover)
            stage["fallback_posts"] = [p["rel"] for p in leftover]
            for p in leftover:
                assigned.add(p["rel"])

        # 主线章节（可选，2026-12-03）：`spine` 里的文章在这一段里**排在最前面**。
        #
        # `spine` 是**独立于 `match` 的另一个键**，两件事分开：
        #   * `match` 决定「这篇文章落在哪一段」—— 归属，靠它；
        #   * `spine` 只决定「这一段里哪几篇是主线」—— 读法，靠它。
        #
        # 所以加 `spine` **不改变任何一篇文章的归属**，只是把这一段的
        # 先后次序摆到明面上：主线单独成节置顶，其余归到「其它材料」。
        #
        # 规则用 `path_exact`（精确到文件）而不是 `path_prefix`：
        # 前缀会同时命中同前缀的**另一篇**文章 —— 比如
        # `postgresql-logical-replication-end-to-end` 和
        # `postgresql-logical-replication-end-to-end-flow` 是两篇，
        # 用前缀就分不开。
        #
        # 这一段跑在兜底**之后**：兜底吸收进来的文章也得算进「其它材料」，
        # 不能凭空从这一段的清单里消失。
        #
        # （spine 的计算在 ``classify_stage()`` 里 —— 那里才知道子阶段的
        # 归属，主线可能在子阶段里。）

        # 合集级主线：一条**跨系列**的链。
        #
        # 系列级 spine 决定「这一段里哪几篇是主线」（置顶、排序），
        # 合集级 spine 决定「整个合集的主线怎么串起来」。两件事都得有：
        # 主线 14 篇分布在十几个系列里，只做段内导航的话，读到
        # 「崩溃恢复」时根本不知道下一篇是「物理复制」还是本段的某篇
        # 材料 —— 段内导航解决不了跨段的连续性。
        track_spine = []
        track_spine_next = {}
        for rule in spec.get("spine") or []:
            rel = rule.get("path_exact")
            if not rel:
                continue
            for p in members:
                if p["rel"] == rel and p not in track_spine:
                    track_spine.append(p)
                    break
            nxt = rule.get("next")
            if nxt:
                track_spine_next[rel] = nxt

        tracks.append({
            "id": spec["id"],
            # 老合集 id。合集改过名字之后，老地址要还能进（§8.3）。
            "aliases": spec.get("aliases", []),
            "title": spec["title"],
            "icon": spec.get("icon", ""),
            "summary": spec.get("summary", ""),
            "audience": spec.get("audience", ""),
            "goal": spec.get("goal", ""),
            # 学习路径里铺开几个系列（规则表里的 ``display_stages``）。
            # **只切展示**：归属、permalink、``learning.json`` 都不受影响。
            # 2026-12-10：当前没有合集在用（首页已改精选导航，不再列系列）。
            "display_stages": spec.get("display_stages"),
            # 这个合集是不是在「历史学习路径」下面（2026-12-03 起）。
            "historical": spec["id"] in historical,
            "stages": stages,
            # 全局主线链：跨系列的有序文章表 + 显式的后继声明
            "spine_posts": track_spine,
            "spine_next": track_spine_next,
            # 合集入口的展示策展（2026-12-14，展示优化方案第一阶段）：
            # 主线分组、阅读约定与链外重点。三者都是**可选**字段 ——
            # 没写的合集这三项为空，页面渲染与之前逐字节相同。
            # 只切展示：归属、permalink、learning.json 都不受影响。
            "spine_groups": spec.get("spine_groups") or [],
            "reading_notes": spec.get("reading_notes") or [],
            "highlights": spec.get("highlights") or [],
            # 入口导航策展（2026-12-14，大模型开发展示优化方案 §4.1）：
            # ``entry="nav"`` 把合集入口切成**导航页**（不再逐篇列文章，
            # 文章清单集中在全部文章页）；``outcomes`` 把「读完能做什么」
            # 拆成多条可验证能力；``entry_points`` / ``route`` /
            # ``task_entries`` 渲染选择入口、推荐路线与按任务跳转三段。
            # 全部**可选**：没写的合集为 None/空列表，页面逐字节不变。
            "entry": spec.get("entry"),
            "outcomes": spec.get("outcomes") or [],
            "entry_points": spec.get("entry_points") or [],
            "route": spec.get("route"),
            "task_entries": spec.get("task_entries") or [],
            "count": sum(len(s["posts"]) for s in stages),
        })

    unclassified = [p for p in posts if p["rel"] not in used]
    return tracks, unclassified


# --- 渲染 --------------------------------------------------------------------


def _render_section(lines: list[str], node: dict, global_rels: list[str],
                    global_by_rel: dict, global_prev: dict,
                    global_next: dict) -> None:
    """渲染一段的「主线章节」与「其它材料」。

    ``node`` 是系列或子阶段 —— 两者形状相同，所以同一段代码两处用。
    """
    spine = node.get("spine_posts") or []
    extra = node.get("extra_posts")
    if extra is None:                      # 老数据（没有 spine 的段）
        extra = list(node.get("posts") or [])
    if spine:
        lines.append("#### 主线章节")
        lines.append("")
        lines.append("这一段按这个顺序读 —— 其余材料是查阅用的。")
        lines.append("")
        for p in spine:
            cats = " / ".join(p["categories"][:2])
            lines.append("- [%s](%s) — %s" % (
                _md_escape(p["title"]), p["url"], cats))
            nav = _spine_nav(p, global_rels, global_by_rel,
                             global_prev, global_next)
            if nav:
                lines.append("  " + nav)
        lines.append("")

    # 叶子只有三种角色：**主线**（上面）、**专题**（独立深潜，
    # 可以单独读）、**素材**（内部设计稿 / 分支解读 / 选型对比，
    # 不是给读者走的阅读路径）。分开列，读者才知道该怎么读。
    topics = [p for p in extra if p.get("tier", "topic") == "topic"]
    materials = [p for p in extra if p.get("tier") == "material"]
    if topics:
        lines.append("#### 延伸阅读")
        lines.append("")
        for p in topics:
            cats = " / ".join(p["categories"][:2])
            lines.append("- [%s](%s) — %s" % (
                _md_escape(p["title"]), p["url"], cats))
        lines.append("")
    if materials:
        lines.append("#### 其它材料")
        lines.append("")
        lines.append("这一组是**素材**：内部设计稿、分支源码解读与选型对比。"
                     "它们不是阅读路径的一部分，需要时查。")
        lines.append("")
        for p in materials:
            cats = " / ".join(p["categories"][:2])
            lines.append("- [%s](%s) — %s" % (
                _md_escape(p["title"]), p["url"], cats))
        lines.append("")
    lines.append("")


def _spine_nav(post: dict, rels: list[str], by_rel: dict, prev_map: dict,
               next_map: dict) -> str:
    """主线文章的前后章导航条。

    主线是**一条链**，读到这篇就要知道上一篇是谁、下一篇是谁 —— 这
    以前只能靠文件名前缀隐含，现在由规则表明写，渲染出来看得见。

    跨系列也接得上：主线 14 篇散在十几个系列里，段内导航只能覆盖
    其中三段。
    """
    rel = post["rel"]
    nav = []
    prev_rel = prev_map.get(rel)
    if prev_rel and prev_rel in by_rel:
        nav.append("[← 上一篇：%s](%s)" % (
            _md_escape(by_rel[prev_rel]["title"]), by_rel[prev_rel]["url"]))
    nxt_rel = next_map.get(rel)
    if nxt_rel and nxt_rel in by_rel:
        nav.append("[下一篇：%s →](%s)" % (
            _md_escape(by_rel[nxt_rel]["title"]), by_rel[nxt_rel]["url"]))
    return "　".join(nav)


def _md_escape(text: str) -> str:
    """把链接文字里会被 Markdown 当成语法的字符转义掉。

    链接文字本身还是 Markdown：标题里要是有 ``[``、``]``、``(``、``)``，
    不转义就会被重新解析一遍。真实的坑有两个：

    * 标题以 ``\\`` 结尾时，marked 会把紧跟其后的 ``]`` 一起吞进链接文字，
      整个 ``[...](...)`` 不再是链接 —— 渲染出来是一行纯文本。
    * 标题里自带 Markdown 链接（有一篇的标题是
      ``[kali](https://so.csdn.net/...)搭建docker``），不转义就会渲染出
      **嵌套的 ``<a>``** —— 那是非法 HTML，浏览器会把里层的链接提出来，
      外层的文章链接就断了。
    """
    out = text.replace("\\", "\\\\")
    for ch in "[]()`*":
        out = out.replace(ch, "\\" + ch)
    return out


def _column_count(n: int) -> int:
    """首页卡片网格排几列 —— 由**卡片数**算出来，不写死。

    写死列数有个具体的坑：卡片数会变（今天 13 条，明天可能加一条 pgvector
    系列），列数不变就会漂。所以列数跟着卡片数走。

    挑列数的三条规矩：

    1. 列数落在 **2..4**：少于 2 列卡片太宽，多于 4 列一排放五个太多
       （2026-12-10 从 2..5 收到 2..4：13 个合集时 5 列一排五张，
       读者反馈太密）；卡片数除以列数**余 1** 的场合由模板兜底 ——
       最后一张卡（按排序规矩恰好是压底的 platform-meta）跨整行
       （``lane-card--span``），不算孤卡；
    2. **行数越少越好**（面板是一屏，行数少了卡片就高，版面才填得满），
    3. 行数一样时**空位越少越好**。
    """
    if n <= 0:
        return 1
    best = None
    for columns in range(2, 5):
        if columns > n:
            continue
        rows = -(-n // columns)          # 向上取整
        remainder = n % columns
        # 余 1 不再罚：最后一张卡跨整行（见模板 lane-card--span）
        waste = (columns - remainder) % columns  # 最后一行空几格
        score = (rows, waste, -columns)
        if best is None or score < best[0]:
            best = (score, columns)
    return best[1] if best else max(2, min(4, n))


def build_data(tracks: list[dict], total: int, history_meta: dict | None = None,
               home_stage_limit: int | None = None) -> dict:
    """首页面板和总览页用的数据（写进 ``source/_data/learning.json``）。

    单独抽出来是为了能直接测：首页面板是照着这份数据画的，
    数据缺一项（图标、简介、链接），首页就少一块。

    **首页只画当前合集**（2026-12-03 起）：历史合集在 ``history`` 里，
    首页面板画它们等于把「更早的、已经不更新的内容」继续摆在门面上。
    但历史的那份数据也要给出去 —— 首页要留一个入口指向
    ``/learning/history/``，那个入口上的数字（几个合集、多少篇）就是从
    这里读的。

    **首页画全部当前合集**（2026-12-10 定稿：曾试过 4–6 条精选
    （``home_featured`` 策展清单），按用户决定回退——13 条全部照旧展示；
    保留的是三级导航：卡上系列牌可点直达该系列锚点、「更多」卡内展开）。
    完整目录在 ``/learning/``，历史系列在 ``/learning/history/``。

    **卡上的系列牌**（2026-12-10 第三次迭代）：精选卡展示前
    ``home_stage_limit`` 个系列牌（超出折进「更多」，点击展开全部），
    每个系列牌是链接 —— 直达系列页里该系列的锚点（``#stage-<id>``，
    由 ``render_track`` 在每个系列标题前输出）。上限是**全局默认**，
    不再按合集单独配置。
    """
    current = [t for t in tracks if not t.get("historical")]
    archived = [t for t in tracks if t.get("historical")]

    data = {
        "total": total,
        # 首页卡片网格排几列 —— 由当前合集数算出来（_column_count），
        # 列数落在 2..5 且最后一行不留孤卡。
        "columns": _column_count(len(current)),
        # 卡上系列牌的上限（全局默认）：超出折进「更多」，点击展开全部。
        "home_stage_limit": home_stage_limit,
        # tracks = 全部当前合集：首页画它们，总览页与归档反查也用它们。
        "tracks": [_track_data(t) for t in current],
    }
    if archived:
        meta = history_meta or {}
        data["history"] = {
            "id": meta.get("id", "history"),
            "title": meta.get("title", "历史学习路径"),
            "summary": meta.get("summary", ""),
            "count": sum(t["count"] for t in archived),
            "stage_count": sum(len(t["stages"]) for t in archived),
            "url": _rooted_path("/learning/history/"),
            # 历史合集的条目与当前合集**同形**（系列与文章清单都在）。
            # 归档页靠这份数据反查「文章 → 合集/系列」—— 只给摘要的话，
            # 那 545 篇历史文章在归档页上就没有合集链接、也没有配色了。
            "tracks": [dict(_track_data(t), stage_count=len(t["stages"]))
                       for t in archived],
        }
    return data


def _track_data(track: dict) -> dict:
    """一个合集在首页面板里要用的数据。

    ``stages`` 里是**全部**系列 —— 归档页靠它反查每篇文章的合集与系列
    （见 tests/test_learning_path.py 的归档反查守卫），少一段就有文章
    在归档页上没标签、没配色。2026-12-10 起首页改**精选导航**：卡片
    不再画系列清单（系列系列目录留在 ``/learning/<id>/`` 自己那一页），
    ``stages`` 纯粹服务于归档反查。
    """
    return {
        "id": track["id"], "title": track["title"], "icon": track["icon"],
        "summary": track["summary"], "count": track["count"],
        "url": _rooted_path("/learning/%s/" % track["id"]),
        "stages": [{
            "id": s["id"], "title": s["title"], "goal": s["goal"],
            "count": len(s["posts"]),
            "posts": [{"title": p["title"], "url": p["url"]} for p in s["posts"]],
        } for s in track["stages"]],
    }


# 「已经在写数据库内核」那一格指向哪个合集的哪个系列。
# 这里写的是**查表用的 id**，不是地址：合集改名、系列重排之后，
# 这一格跟着规则表走，不会指向一个已经不存在的页面。
DEEP_DIVE_TRACK = "postgresql"
DEEP_DIVE_STAGE = "L7"


def _deep_dive_cell(tracks: list[dict]) -> str:
    track = next((t for t in tracks if t["id"] == DEEP_DIVE_TRACK), None)
    if track is None:
        return "从下面挑一个合集"
    stage = next((s for s in track["stages"] if s["id"] == DEEP_DIVE_STAGE), None)
    url = _rooted_path("/learning/%s/" % track["id"])
    label = stage["title"] if stage else DEEP_DIVE_STAGE
    return "直接进 [%s](%s) 的 **%s**" % (track["title"], url, label)


def render_overview(tracks: list[dict], total: int,
                    archived: list[dict] | None = None,
                    history_meta: dict | None = None) -> str:
    # 站内链接必须带挂载点前缀（主站 /，镜像站 /blog）——
    # 写死的 /learning/ 在镜像站上会 404。参见 tools/site_root.py。
    lines = [
        "---",
        'title: "学习路径"',
        "date: 2026-01-01 00:00:00",
        "type: learning",
        "layout: learning",
        "---",
        "",
        "# 学习路径",
        "",
        "全站 %d 篇文章，按**合集**和**系列**排成了一条可以从头读到尾的路。" % total,
        "每个合集都说明了：读它之前该会什么、读完能做什么、下一篇读哪篇。",
        "",
        "**不是分类，是顺序。** 文章按主题分了类（分类页 2026-11-19 整套退休了，",
        "那一层只留在文章自己的 front matter 里），那是**检索**用的；",
        "这里是**导航**用的 —— 告诉你先读什么。",
        "",
        "## 从哪开始",
        "",
        "| 你是谁 | 从这里进 |",
        "| --- | --- |",
        "| 只想找一篇能马上用的文章 | [归档页](%s)，按时间翻 |" % _rooted_path("/archives/"),
        "| 想系统学一门技术 | 下面挑一个合集，从它的 **L1** 开始 |",
        "| 想按**一条线**从头走到尾 | [成长路线](%s) —— 我自己走过的顺序，5 期主线 + 一段选修 |"
        % _rooted_path("/journey/"),
        "| 已经在写数据库内核 | %s |" % _deep_dive_cell(tracks),
        "| 只想看看这个站长什么样 | [首页](%s) |" % _rooted_path("/"),
        "",
        "## 合集地图",
        "",
    ]
    for t in tracks:
        lines.append("### [%s](%s) · %d 篇" % (
            t["title"], _rooted_path("/learning/%s/" % t["id"]), t["count"]))
        lines.append("")
        lines.append("%s" % t["summary"])
        lines.append("")
        lines.append("| 系列 | 主题 | 文章数 |")
        lines.append("| --- | --- | ---: |")
        all_stages = t.get("stages") or []
        shown = _display_stages(t)
        for s in shown:
            lines.append("| **%s** | %s | %d |" % (s["id"], s["title"], len(s["posts"])))
        rest = all_stages[len(shown):]
        if rest:
            lines.append("| [**%s**](%s) | 更多系列（不在路径上） | %d |" % (
                _stage_range(rest), _track_all_url(t),
                _stage_post_count(rest)))
        elif t.get("entry") == "nav":
            # 导航合集（llm-dev 展示优化方案 §4.1）：入口不列文章，
            # 全量目录在「全部文章」页 —— 总览页上同样给个入口，
            # 不让这一页成为只能从合集页进去的孤岛。
            lines.append("| [**全部**](%s) | 全量目录（入口是路线导航） | %d |" % (
                _track_all_url(t), t["count"]))
        lines.append("")

    # 历史学习路径（2026-12-03 起）：总览页上**不铺开**那七个合集 ——
    # 铺开的话这一页就变成两倍长，而它们已经不在更新序列里了。
    # 给一个入口，进去是一张二级页面清单。
    if archived:
        meta = history_meta or {}
        history_count = sum(t["count"] for t in archived)
        history_stages = sum(len(t["stages"]) for t in archived)
        lines.append("## 历史学习路径")
        lines.append("")
        lines.append("更早写下的 **%d 个合集 / %d 个系列 / %d 篇** 收在下面这一页。"
                     % (len(archived), history_stages, history_count))
        lines.append("文章一篇没删，只是**不再更新**，也不再摆在首页上 —— "
                     "它们现在是二级页面。")
        lines.append("")
        lines.append("[进历史学习路径 →](%s)" % _rooted_path("/learning/history/"))
        lines.append("")

    lines.append("---")
    lines.append("")
    lines.append("这份路径由 `tools/build-learning-path.py` 生成，")
    lines.append("分类规则在仓库根的 `data/learning-path.json`。")
    lines.append("加了新文章却没归类的话，CI 会红。")
    lines.append("")
    return "\n".join(lines)


def render_history(archived: list[dict], history_meta: dict | None = None) -> str:
    """历史学习路径的一级页面：列出那七条二级页面。

    这一页**不铺开**每个合集的系列表 —— 铺开的话就是七份总览页叠在一起。
    这里只给每个合集的「是什么、有多少、在哪」，点进去还是原来那一页。
    """
    meta = history_meta or {}
    lines = [
        "---",
        'title: "%s"' % meta.get("title", "历史学习路径"),
        "date: 2026-01-01 00:00:00",
        "type: learning",
        "layout: learning",
        "---",
        "",
        "# %s" % meta.get("title", "历史学习路径"),
        "",
        "> %s" % meta.get("summary", ""),
        "",
    ]
    if meta.get("audience"):
        lines.append("**适合谁**：%s" % meta["audience"])
        lines.append("")
    if meta.get("goal"):
        lines.append("**读完能做什么**：%s" % meta["goal"])
        lines.append("")
    lines.append("## %d 个合集" % len(archived))
    lines.append("")
    lines.append("| 合集 | 系列 | 文章数 | 是什么 |")
    lines.append("| --- | ---: | ---: | --- |")
    for t in archived:
        lines.append("| [%s](%s) | %d | %d | %s |" % (
            t["title"], _rooted_path("/learning/%s/" % t["id"]),
            len(t["stages"]), t["count"], t["summary"]))
    lines.append("")
    lines.append("[← 回到学习路径总览](%s)" % _rooted_path("/learning/"))
    lines.append("")
    return "\n".join(lines)


def _display_stages(track: dict) -> list[dict]:
    """这个合集在学习路径里铺开哪几个系列。

    **只切展示，不动数据**：文章归属、permalink、``learning.json``
    （归档页靠它反查每篇文章的合集与系列）一个都不变。规则表里给合集
    写 ``display_stages`` 就是「路径只铺到第几段」。

    没有这个键的合集照旧全铺 —— 别的合集本来就没那么长。
    """
    limit = track.get("display_stages")
    stages = track.get("stages") or []
    if not limit:
        return stages
    return stages[:limit]


def _stage_range(stages: list[dict]) -> str:
    """一段连续系列 id 的写法：``L09–L20``（只有一个就是它自己）。"""
    ids = [s["id"] for s in stages]
    if len(ids) == 1:
        return ids[0]
    return "%s–%s" % (ids[0], ids[-1])


def _stage_post_count(stages: list[dict]) -> int:
    """这些系列一共有多少篇。

    父系列的 ``posts`` 里**含着**子阶段的文章（父系列是这一段的汇总），
    所以直接求和不会重复计数。
    """
    return sum(len(s["posts"]) for s in stages)


def _track_all_url(track: dict) -> str:
    """这个合集「全部文章」页的地址。"""
    return _rooted_path("/learning/%s/all/" % track["id"])


def track_all_source_path(track: dict) -> Path:
    """「全部文章」页在 ``source/`` 里的路径。

    **必须是 ``all/index.md``，不能是 ``all.md``** —— 这是踩过的坑：
    Hexo 对 ``source/`` 里的 ``.md`` **直接产同名 ``.html``**
    （``all.md`` → ``all.html``，地址成了 ``/learning/postgresql/all.html``），
    套一层目录才是 ``/learning/postgresql/all/``。合集页本身也一样：
    ``index.md`` → ``index.html`` → ``/learning/postgresql/``。
    """
    return OUT_DIR / track["id"] / "all" / "index.md"


def _collection_meta(cid: str):
    """合集页的策展元数据（``data/knowledge/content/collections/<id>.json``）。

    Phase 1 落地的知识元数据（引用一致性由 tools/build-knowledge.py
    validate 校验）。没有这份数据或解析失败时返回 ``None`` —— 合集页
    降级为只有系列路线的版本，不编内容（编辑待办由 validate 报警告）。
    """
    path = REPO_ROOT / "data" / "knowledge" / "content" / "collections" / "{}.json".format(cid)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None


def _linked_meta_entry(entry, cid: str) -> str:
    """策展条目 → 可跳转的 markdown。

    主题边界 / 先修知识里的每一条支持两种形状：

    - 纯字符串：原样输出（不编链接）；
    - ``{"text": ..., "series": "L01"}``：链到**本合集**的系列页；
    - ``{"text": ..., "href": "/learning/<id>/"}``：链到站内任意地址
      （走 site_root 前缀，部署在子路径下不断链）。

    链接目标必须在站上真实存在 —— generate 后的 check-internal-links
    会兜底；没有合适落点的条目就保持纯文本，不为链而链。
    """
    if isinstance(entry, str):
        return entry
    if not isinstance(entry, dict):
        return str(entry)
    text = entry.get("text") or ""
    if entry.get("series"):
        href = _rooted_path("/learning/%s/%s/" % (cid, entry["series"]))
    elif entry.get("href"):
        href = _rooted_path(entry["href"])
    else:
        return text
    return "[%s](%s)" % (text, href)


def _chain_questions(track_id: str, spine_rels: list[str]) -> dict[str, str]:
    """从合集内部正本（``docs/source-tracks/<合集>/_index.md``）的主线表里
    读每章的「回答什么问题」。

    正本在哪里，答案就在哪里 —— 方案 §7 写明主线顺序以那张表为准；
    这里**只读问题列**，章序与章的清单以 ``spine``（有守卫钉着）为准。
    合集没有这张表（大多数合集如此）时返回空 dict，链条照常渲染，
    只是不带问题列 —— 展示降级，不编内容。
    """
    table = DOCS_DIR / "source-tracks" / track_id / "_index.md"
    if not table.is_file():
        return {}
    try:
        text = table.read_text(encoding="utf-8")
    except OSError:
        return {}
    questions = {}
    prefix = "source-tracks/%s/" % track_id
    for m in re.finditer(
            r"^\| (\d+) \| [^|]* \| \[[^\]]+\]\(\./([^)]+)\) \| ([^|]+) \|",
            text, re.M):
        rel = prefix + m.group(2).strip()
        if rel.endswith(".md"):
            rel = rel[:-3]
        questions[rel] = m.group(3).strip()
    return questions


def _chain_group_slices(groups: list[dict],
                        spine_rels: list[str]) -> list[tuple[dict, int, int]] | None:
    """把主线链按 ``spine_groups`` 声明的末站切成**连续**区间。

    每组只写 ``ends_with``（链上最后一站），范围由链序切出：
    从上一组的末站之后到本组末站。这样组定义就不用把 25 条路径再抄一遍
    —— 链序只有 ``spine`` 一处正本。

    返回 ``[(group, start, end)]``（区间左闭右开，按组序排列）；
    末站不在链上、区间越界或没盖满整条链时返回 ``None`` —— 渲染降级成
    一张不分组的长表，绝不渲染出缺章或多章的分组。
    """
    slices = []
    start = 0
    for group in groups:
        end_rel = group.get("ends_with")
        try:
            stop = spine_rels.index(end_rel, start) + 1
        except ValueError:
            return None
        if stop <= start:
            return None
        slices.append((group, start, stop))
        start = stop
    if start != len(spine_rels):
        return None
    return slices


def render_track(track: dict) -> str:
    """一个合集的学习路径页。

    **只铺开前几个系列**（规则表里的 ``display_stages``）：合集可能比
    别的长得多，全铺开的话路径页会长到没法用 —— 而「路径」是给
    「从头读到尾」用的，不是全部文章的目录。被收起来的系列去了同合集
    的「全部文章」页：文章一篇没删，只是不再是路径上的一站。
    """
    all_stages = track.get("stages") or []
    shown = _display_stages(track)
    rest = all_stages[len(shown):]
    has_children = any(s.get("children") for s in all_stages)
    cid = track["id"]
    meta = _collection_meta(cid)
    # 系列链接（留存优化方案 §5.2 的「推荐起点」也要用）：首屏的
    # 推荐起点指向**系列独立页**，与「选择入口」等后文共用一个形状。
    stage_by_id = {s["id"]: s for s in all_stages}

    def _series_nav_link(sid: str) -> str:
        s = stage_by_id.get(sid)
        if s is None:
            return sid
        return "[{0} · {1}]({2})".format(
            sid, s["title"], _rooted_path("/learning/%s/%s/" % (cid, sid)))

    lines = [
        "---",
        'title: "%s · 学习路径"' % track["title"],
        "date: 2026-01-01 00:00:00",
        "type: learning",
        "layout: learning",
        "---",
        "",
        "# %s" % track["title"],
        "",
    ]
    if meta and meta.get("subtitle"):
        lines += ["> *%s*" % meta["subtitle"], ""]
    lines += [
        "> %s" % track["summary"],
        "",
        "**适合谁**：%s" % track["audience"],
        "",
    ]
    # 推荐起点（留存优化方案 §5.2「从哪一篇开始」）：知识树合集 meta 的
    # ``recommended_start_series`` 是策展好的入门系列，此前没有任何页面
    # 消费它。摆进首屏，紧跟「适合谁」—— 新读者看完适不适合，紧接着
    # 就该看到从哪进。数据合法性（指到的系列真的存在）由 main() 的
    # 校验把守：对不上就非零退出，这里不必再防。
    start_sid = (meta or {}).get("recommended_start_series") or ""
    start_stage = stage_by_id.get(start_sid)
    if start_stage:
        lines += [
            "**推荐起点**：%s" % _series_nav_link(start_sid),
            "",
        ]
    topics = (meta or {}).get("series_topics", {})
    if any(t.get("exercise") for t in topics.values()):
        lines += ["## 选一个问题开始", "",
                  "| 系列 | 要解决的问题 | 互动实验 |", "| --- | --- | --- |"]
        for sid, topic in topics.items():
            if not topic.get("exercise"):
                continue
            links = " · ".join(_linked_meta_entry(lab, cid) for lab in topic.get("labs", []))
            lines.append("| {} | {} | {} |".format(
                _series_nav_link(sid), topic["exercise"]["question"], links))
        lines += ["", "先预测结果，再逐步播放。打开表中对应的系列页，可以展开核对思路。", ""]
    else:
        labs = {lab["href"]: _linked_meta_entry(lab, cid)
                for topic in topics.values() for lab in topic.get("labs", [])}
        if labs:
            lines += ["**交互实验台**", ""] + ["- " + link for link in labs.values()] + [""]
    # 「读完能做什么」（llm-dev 展示优化方案 §4.1 第 3 项）：规则表里
    # 拆成多条可验证能力的合集按条渲染 —— 不用一段超长句承载全部结果。
    # 没拆的合集照旧整段输出，页面与之前逐字节相同。
    outcomes = track.get("outcomes") or []
    if outcomes:
        lines += ["**读完能做什么**：", ""]
        lines += ["- %s" % x for x in outcomes]
        lines.append("")
    else:
        lines += ["**读完能做什么**：%s" % track["goal"], ""]
    if meta:
        updated = meta.get("updated_at") or ""
        status = meta.get("status") or ""
        if status == "archived":
            lines += ["> **这个合集已归档**：内容照常可访问，但不再更新。", ""]
        elif updated:
            lines += ["> 维护状态：持续更新 · 最近更新 %s。" % updated, ""]
    lines += [
        "[← 回到学习路径总览](%s)" % _rooted_path("/learning/"),
        "",
    ]
    if meta:
        includes = (meta.get("scope") or {}).get("includes") or []
        excludes = (meta.get("scope") or {}).get("excludes") or []
        prereq = [_linked_meta_entry(x, cid)
                  for x in (meta.get("prerequisites") or [])]
        # related_collections 里声明为「先修」的合集，也挂进先修知识 ——
        # 这份关系在策展数据里存了很久，页面却一直没渲染它。
        for rel in meta.get("related_collections") or []:
            if rel.get("relation") == "prerequisite" and rel.get("id"):
                label = rel.get("label") or rel["id"]
                prereq.append("[%s](%s)" % (
                    label, _rooted_path("/learning/%s/" % rel["id"])))
        if includes or excludes:
            lines += ["## 主题边界", ""]
            if includes:
                lines += ["它覆盖：", ""]
                lines += ["- %s" % _linked_meta_entry(x, cid) for x in includes]
                lines.append("")
            if excludes:
                lines += ["它不覆盖（别带着错误预期进来）：", ""]
                lines += ["- %s" % _linked_meta_entry(x, cid) for x in excludes]
                lines.append("")
        if prereq:
            lines += ["## 先修知识", ""]
            lines += ["- %s" % x for x in prereq]
            lines.append("")

    # 「选择入口 / 推荐路线 / 按任务跳转」（2026-12-14，大模型开发
    # 展示优化方案 §4.1）：回答「从哪里进、按什么顺序读、带着任务
    # 怎么直达」。三段都从规则表策展数据渲染，**没写数据的合集整段
    # 不出现**（不编内容）；系列链接一律指向系列独立页，与入口导航
    # 模式解耦。
    entry_points = track.get("entry_points") or []
    if entry_points:
        lines += ["## 选择入口", ""]
        for ep in entry_points:
            text = (ep.get("text") or "").strip()
            if not text:
                continue
            if ep.get("series"):
                lines.append("- [%s](%s)" % (
                    text, _rooted_path("/learning/%s/%s/" % (cid, ep["series"]))))
            elif ep.get("anchor"):
                lines.append("- [%s](#%s)" % (text, ep["anchor"]))
            elif ep.get("href"):
                lines.append("- [%s](%s)" % (text, _rooted_path(ep["href"])))
            else:
                lines.append("- %s" % text)
        lines.append("")

    route = track.get("route") or {}
    if route.get("layers"):
        lines += ['<a id="route"></a>', ""]
        lines += ["## 推荐路线", ""]
        note = (route.get("note") or "").strip()
        if note:
            lines += [note, ""]
        lines += ["| 层 | 系列 | 建议时机 |", "| --- | --- | --- |"]
        for layer in route["layers"]:
            ltitle = layer.get("title") or ""
            for rstage in layer.get("stages") or []:
                sid = rstage.get("id") or ""
                hint = (rstage.get("hint") or "").strip()
                lines.append("| %s | %s | %s |" % (
                    ltitle, _series_nav_link(sid), hint or "—"))
        lines.append("")

    task_entries = track.get("task_entries") or []
    if task_entries:
        lines += ['<a id="tasks"></a>', ""]
        lines += ["## 按任务跳转", ""]
        lines += ["带着具体任务来，直接去管那段问题的系列：", ""]
        lines += ["| 读者任务 | 推荐入口 |", "| --- | --- |"]
        for te in task_entries:
            sid = te.get("series") or ""
            lines.append("| %s | %s |" % (
                (te.get("task") or "").strip() or "—",
                _series_nav_link(sid)))
        lines.append("")

    # 「从这里开始」（2026-12-14，展示优化方案第一阶段）：先回答
    # 「从哪里开始」，再给全量目录。两个入口 —— 按主线学习（面向第一
    # 次系统阅读的读者）、按主题查阅（面向问题驱动的读者）—— 各给一个
    # 页内锚点。只对写了 ``spine_groups`` 且确有主线链的合集渲染；
    # 没写的合集，页面与之前逐字节相同。
    spine_posts = track.get("spine_posts") or []
    spine_groups = track.get("spine_groups") or []
    start_here = bool(spine_groups) and len(spine_posts) > 1
    if start_here:
        spine_rels = [p["rel"] for p in spine_posts]
        slices = _chain_group_slices(spine_groups, spine_rels)
        questions = _chain_questions(track["id"], spine_rels)
        lines += ["## 从这里开始", ""]
        lines.append("**第一次来，想系统读内核** —— 走[主线](#start-chain)："
                     "一共 %d 章、首尾相接，每章读完顺着章末链接走下一章就行。"
                     % len(spine_posts))
        lines.append("")
        lines.append("**带着具体问题来** —— 直接去[按主题查阅](#series-map)："
                     "每个系列管一块源码，每篇都独立可查。")
        lines.append("")
        for r in (meta or {}).get("related_collections") or []:
            if r.get("relation") != "extension" or not r.get("id"):
                continue
            rmeta = _collection_meta(r["id"]) or {}
            rtitle = rmeta.get("title") or r["id"]
            lines.append("只想深入一个扩展？相邻的 [%s](%s) 合集讲扩展自己的源码。"
                         % (rtitle, _rooted_path("/learning/%s/" % r["id"])))
            lines.append("")
        lines.append('<a id="start-chain"></a>')
        lines.append("")
        # 链的顺序按阅读依赖排，不按系列编号排 —— 分组只是导航标签。
        if slices:
            lines.append("主线按学习进度分成 %d 组，组内顺序就是阅读顺序；"
                         "章号是文章身份，不是阅读顺序：" % len(slices))
            lines.append("")
            for group, start, stop in slices:
                lines.append("### %s" % group.get("title", ""))
                lines.append("")
                goal = (group.get("goal") or "").strip()
                if goal:
                    lines.append("> 这一组的目标：%s" % goal)
                    lines.append("")
                if questions:
                    lines.append("| # | 章节 | 回答什么问题 |")
                    lines.append("| --- | --- | --- |")
                else:
                    lines.append("| # | 章节 |")
                    lines.append("| --- | --- |")
                for i in range(start, stop):
                    p = spine_posts[i]
                    if questions:
                        lines.append("| %02d | [%s](%s) | %s |" % (
                            i + 1, _md_escape(p["title"]), p["url"],
                            questions.get(p["rel"], "—")))
                    else:
                        lines.append("| %02d | [%s](%s) |" % (
                            i + 1, _md_escape(p["title"]), p["url"]))
                lines.append("")
        else:
            # 分组声明坏了（末站不在链上 / 没盖满整条链）：降级成一张
            # 不分组的长表 —— 链条照常给出，绝不渲染缺章或多章的分组。
            if questions:
                lines.append("| # | 章节 | 回答什么问题 |")
                lines.append("| --- | --- | --- |")
                for i, p in enumerate(spine_posts):
                    lines.append("| %02d | [%s](%s) | %s |" % (
                        i + 1, _md_escape(p["title"]), p["url"],
                        questions.get(p["rel"], "—")))
            else:
                lines.append("| # | 章节 |")
                lines.append("| --- | --- |")
                for i, p in enumerate(spine_posts):
                    lines.append("| %02d | [%s](%s) |" % (
                        i + 1, _md_escape(p["title"]), p["url"]))
            lines.append("")

    # 导航模式（llm-dev 展示优化方案 §4.1）：合集入口只留路线摘要与
    # 系列链接，不再逐篇铺开文章。``stage-<id>`` 锚点**照旧输出**（集中
    # 在系列一览表前）—— 文章页面包屑在没有系列页时的回退地址是
    # /learning/<cid>/#stage-<id>（build-knowledge.py runtime 的
    # ``series_anchor_url``），锚点消失会让回退落空。
    nav_mode = track.get("entry") == "nav"
    if nav_mode:
        for s in shown:
            lines.append('<a id="stage-%s"></a>' % s["id"])
        lines.append("")
    if start_here:
        lines.append('<a id="series-map"></a>')
    lines += [
        "## 系列一览",
        "",
    ]
    if has_children:
        lines.append("一级系列对应源码的一级模块，子阶段对应二级目录 —— "
                     "都列在下面这张表里，子阶段直接排在所属系列那行的下面。")
    else:
        lines.append("这个合集分成 %d 个系列。" % len(all_stages))
    lines.append("")
    lines.append("| 系列 | 主题 | 文章数 | 读完这一系列，你该能做到 |")
    lines.append("| --- | --- | ---: | --- |")
    for s in shown:
        # Lxx 链到**系列独立页**（/learning/<cid>/<sid>/，由
        # build-knowledge.py pages 生成）—— 三级导航系列级。
        lines.append("| [**%s**](%s) | %s | %d | %s |" % (
            s["id"], _rooted_path("/learning/%s/%s/" % (cid, s["id"])),
            s["title"], len(s["posts"]), s["goal"]))
        # 子阶段行直接排在所属系列下面 —— 系列与子系列一张表，
        # 不再单开「子阶段一览」。子阶段链到系列独立页里的那个
        # 子阶段锚点（build-knowledge.py pages 生成的 stage-<id>），
        # 四级导航（合集 → 系列 → 子阶段 → 文档）照旧闭合。
        for c in s.get("children") or []:
            lines.append("| └ [**%s**](%s) | %s | %d | %s |" % (
                c["id"],
                _rooted_path("/learning/%s/%s/#stage-%s" % (cid, s["id"], c["id"])),
                c["title"], len(c["posts"]), c.get("goal") or "—"))
    lines.append("")

    if nav_mode:
        # 导航模式的出口（验收标准「系列文章仍能从所属系列页找到」）：
        # 上表直达各系列页，全量目录另有全部文章页 —— 入口页自身不列
        # 文章，这一行保证目录不至于无处可去。
        lines.append("这个入口是**路线导航**，不再逐篇列文章：每个系列的清单在"
                     "各自的系列页（上表直达），全量目录见"
                     "[这个合集的全部文章](%s)。" % _track_all_url(track))
        lines.append("")

    if rest:
        lines.append("> 学习路径铺到 **%s** 为止。后面 %s 共 %d 个系列、%d 篇是"
                     "**延伸内容**，不在路径上 —— 文章照常发布，清单见"
                     "[这个合集的全部文章](%s)。"
                     % (shown[-1]["id"], _stage_range(rest), len(rest),
                        _stage_post_count(rest), _track_all_url(track)))
        lines.append("")

    # 全局主线链：跨系列的有序文章表。段内渲染时靠它给出「上一篇 /
    # 下一篇」—— 主线 14 篇散在十几个系列里，段内导航接不上。
    global_spine = track.get("spine_posts") or []
    global_rels = [p["rel"] for p in global_spine]
    global_by_rel = {p["rel"]: p for p in global_spine}
    global_next = track.get("spine_next") or {}
    # 前驱 = 「谁声明的 next 指向我」。显式声明的后继唯一，前驱也就唯一。
    global_prev = {}
    for rel, nxt in global_next.items():
        if nxt in global_by_rel:
            global_prev[nxt] = rel

    # 导航模式不铺逐篇段（文章清单归系列页与全部文章页）；其余合集照旧。
    for s in ([] if nav_mode else shown):
        if not s["posts"]:
            continue
        # 系列锚点：面包屑在没有系列页时的回退地址
        # （/learning/<id>/#stage-<id>）落在这里。裸 HTML 在 markdown 里
        # 原样保留。
        lines.append('<a id="stage-%s"></a>' % s["id"])
        lines.append("## %s · %s" % (s["id"], s["title"]))
        lines.append("")
        lines.append("%s" % s["goal"])
        if related_id := s.get("related_collection"):
            target = _rooted_path("/learning/%s/" % related_id)
            lines += ["", "[进入 %s 合集 →](%s)" % (
                _collection_meta(related_id)["title"], target)]
        lines.append("")
        # 段内的两节：**主线章节**与**其它材料**。
        #
        # 只有**定义了 `spine` 的段**才分这两节 —— 别的合集（ceph、llm-dev…）
        # 一行规则都不用改，渲染出来的页面与之前**逐字节相同**。
        #
        # 两节的条目形状也一样（`- [标题](地址) — 分类`）：守卫
        # ``tests/test_learning_path.py`` 是按这个形状数篇数的，
        # 形状一变，「每篇文章恰好出现一次」就数不出来了。
        # 子阶段（多叉树的下一层）。有子阶段时，主线章节与其它材料
        # 按子阶段分区呈现 —— 系列级的主线章节就不再单独渲染一遍，
        # 那会让同一篇文章出现两次。
        children = s.get("children") or []
        if children:
            for c in children:
                lines.append("### %s · %s" % (c["id"], c["title"]))
                lines.append("")
                _render_section(lines, c, global_rels, global_by_rel,
                                global_prev, global_next)
            # 不属于任何子阶段的文章（如果有）
            leftover = s.get("extra_posts") or []
            if leftover:
                lines.append("### 其它材料")
                lines.append("")
                for p in leftover:
                    lines.append("- [%s](%s) — %s" % (
                        _md_escape(p["title"]), p["url"],
                        " / ".join(p["categories"][:2])))
                lines.append("")
            lines.append("")
            continue
        _render_section(lines, s, global_rels, global_by_rel,
                        global_prev, global_next)
        lines.append("")

    if rest:
        lines.append("## 后面还有 %d 个系列" % len(rest))
        lines.append("")
        lines.append("**%s** 这 %d 个系列、%d 篇不在路径上 —— 它们是延伸内容，"
                     "按需查阅：" % (_stage_range(rest), len(rest),
                                    _stage_post_count(rest)))
        lines.append("")
        lines.append("- 文章照常发布、照常可达（[归档页](%s) 按时间翻）；"
                     % _rooted_path("/archives/"))
        lines.append("- 全部文章的清单见[这个合集的全部文章](%s)。"
                     % _track_all_url(track))
        lines.append("")

    # 「专题与参考」（展示优化方案 §4.1 第 5 项）：不在主线链上的重点
    # 材料 —— 补写的端到端深挖、选型参考。条目刻意用**表格**而不是清单：
    # 清单形状（``- [标题](地址) — 分类``）被「每篇恰好一次」守卫计数，
    # 而这些文章已经在各自系列的清单里出现过一次 —— 这里是第二次出现，
    # 语义是**索引**不是清单，用表格表达，不搅浑守卫的口径。
    highlights = track.get("highlights") or []
    if highlights:
        by_rel = {}
        for s in track["stages"]:
            for node in [s] + list(s.get("children") or []):
                for p in node.get("posts") or []:
                    by_rel.setdefault(p["rel"], p)
        rows = []
        for h in highlights:
            p = by_rel.get(h.get("path_exact"))
            if p is not None:
                rows.append((p, (h.get("note") or "").strip()))
        if rows:
            lines += ["## 专题与参考", ""]
            lines.append("不在阅读主线上的重点材料 —— 查资料用，不必顺着读：")
            lines.append("")
            lines.append("| 章节 | 说明 |")
            lines.append("| --- | --- |")
            for p, note in rows:
                lines.append("| [%s](%s) | %s |" % (
                    _md_escape(p["title"]), p["url"], note))
            lines.append("")

    # 相邻合集（§5.3 第 9 项）：先修/延伸/相关，形成跨合集学习路径。
    # 数据缺失时整段不渲染 —— 不编造关系。
    related = (meta or {}).get("related_collections") or []
    if related:
        lines += ["## 相邻合集", ""]
        for r in related:
            rid = r.get("id") or ""
            rmeta = _collection_meta(rid)
            rtitle = (rmeta or {}).get("title") or rid
            label = r.get("label") or (rmeta or {}).get("summary") or ""
            kind = r.get("relation") or ""
            kind_label = {"prerequisite": "先修", "extension": "延伸"}.get(kind, "相关")
            lines.append("- {}：[{}]({}) —— {}".format(
                kind_label, rtitle,
                _rooted_path("/learning/{}/".format(rid)), label))
        lines.append("")

    # 「阅读约定」（展示优化方案 §4.1 第 6 项）：版本坐标、行号口径、
    # 章号口径这类维护性说明收在页尾，不与新手导航抢首屏。
    # 纯文本条目 —— 不带站内链接，镜像站（/blog/ 前缀）也不会链坏。
    reading_notes = track.get("reading_notes") or []
    if reading_notes:
        lines += ["## 阅读约定", ""]
        lines += ["- %s" % n for n in reading_notes]
        lines.append("")

    lines.append("---")
    lines.append("")
    lines.append("[← 回到学习路径总览](%s)" % _rooted_path("/learning/"))
    lines.append("")
    return "\n".join(lines)


def render_track_all(track: dict) -> str:
    """这个合集的全部文章 —— 学习路径只铺前几段时的兜底页。

    **路径是给「从头读到尾」用的**，全站文章清单是另一件事。合集长了
    （二十个系列、两百篇）以后，路径页全铺开会长到没法用 —— 所以路径
    页只铺前几段，剩下的文章在这一页按系列列全。文章一篇没删，只是
    换个地方看。
    """
    stages = track.get("stages") or []
    shown = _display_stages(track)
    nav_mode = track.get("entry") == "nav"
    if nav_mode:
        # 导航模式的合集入口不列文章，这一页就是全量目录本身。
        intro = ("这个合集一共 **%d 个系列 / %d 篇**。合集入口是路线导航，"
                 "文章清单在这一页按系列列全。"
                 % (len(stages), track["count"]))
    else:
        intro = ("这个合集一共 **%d 个系列 / %d 篇**。学习路径只铺到 **%s** "
                 "为止 —— 这里是全部，按系列列全。"
                 % (len(stages), track["count"],
                    shown[-1]["id"] if shown else "—"))
    lines = [
        "---",
        'title: "%s · 全部文章"' % track["title"],
        "date: 2026-01-01 00:00:00",
        "type: learning",
        "layout: learning",
        'crumb_label: "%s"' % track["title"],
        'crumb_path: "/learning/%s/"' % track["id"],
        "---",
        "",
        "# %s · 全部文章" % track["title"],
        "",
        intro,
        "",
        "[← 回到这个合集的学习路径](%s)"
        % _rooted_path("/learning/%s/" % track["id"]),
        "",
        "| 系列 | 主题 | 文章数 |",
        "| --- | --- | ---: |",
    ]
    for s in stages:
        lines.append("| **%s** | %s | %d |" % (
            s["id"], s["title"], len(s["posts"])))
    lines.append("")

    def _list_posts(posts: list[dict]) -> None:
        for p in posts:
            lines.append("- [%s](%s) — %s" % (
                _md_escape(p["title"]), p["url"],
                " / ".join(p["categories"][:2])))
        lines.append("")

    for s in stages:
        lines.append("## %s · %s" % (s["id"], s["title"]))
        lines.append("")
        children = s.get("children") or []
        if children:
            for c in children:
                lines.append("### %s · %s" % (c["id"], c["title"]))
                lines.append("")
                _list_posts(c["posts"])
            leftover = s.get("extra_posts") or []
            if leftover:
                lines.append("### 其它材料")
                lines.append("")
                _list_posts(leftover)
        else:
            _list_posts(s["posts"])

    lines.append("---")
    lines.append("")
    lines.append("[← 回到学习路径总览](%s)" % _rooted_path("/learning/"))
    lines.append("")
    return "\n".join(lines)


def render_alias(alias: str, track: dict) -> str:
    """老合集地址的别名页：老链接还得能进。

    合集改过名字之后，老的 ``/learning/<老 id>/`` 不能变成 404。
    这一页是一张跳转页：

    * ``meta refresh`` —— 浏览器一跳就过去；
    * ``canonical`` —— 告诉搜索引擎「正身在那边」，别把老地址当正本；
    * 正文里再留一个普通链接 —— meta refresh 被策略挡掉时的退路
      （也方便没跳过去的读者自己点）。

    canonical 写的是**绝对地址**，且不带挂载点前缀 —— 绝对地址由
    ``config.url`` 拼出来，而 ``config.url`` 里已经有挂载点了
    （镜像站是 ``https://growdu.github.io/blog``）。参见 tools/site_root.py。
    """
    target_path = "/learning/%s/" % track["id"]
    target_url = _rooted_path(target_path)
    canonical = _absolute_url(target_path)
    lines = [
        "---",
        'title: "%s（合集已改名）"' % track["title"],
        "date: 2026-01-01 00:00:00",
        "type: learning",
        "layout: learning",
        'canonical: "%s"' % canonical,
        "---",
        "",
        '<meta http-equiv="refresh" content="0; url=%s">' % target_url,
        "",
        "# %s" % track["title"],
        "",
        "这个合集改过名字了：老地址 `/learning/%s/` 已经并到 **%s**。"
        % (alias, track["title"]),
        "",
        "[继续阅读 →](%s)" % target_url,
        "",
    ]
    return "\n".join(lines)


# --- 主流程 ------------------------------------------------------------------


def build(posts_dir: Path = POSTS_DIR, rules_file: Path = RULES_FILE) -> dict:
    """跑一遍分类，返回结果字典。"""
    rules = json.loads(rules_file.read_text(encoding="utf-8"))
    posts = read_posts(posts_dir)
    tracks, unclassified = classify(posts, rules)
    return {"posts": posts, "tracks": tracks, "unclassified": unclassified,
            "total": len(posts), "rules": rules}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="生成学习路径页面")
    ap.add_argument("--check", action="store_true",
                    help="只检查（不写文件）：有文章没归类就以非零码退出")
    ap.add_argument("--json", metavar="FILE", help="把结果写成 JSON")
    args = ap.parse_args(argv)

    if not POSTS_DIR.is_dir():
        raise SystemExit(
            "没有 %s —— 先跑 python3 tools/sync-hexo.py（学习路径读的是 sync "
            "之后的产物，front matter 和 permalink 都在那儿）" % POSTS_DIR)

    result = build()
    tracks = result["tracks"]
    total = result["total"]
    rules = result["rules"]

    # 两套语料（docs/ 和构建产物）必须一致——不一致说明展平规则漂了，
    # 那学习路径覆盖的就是另一批文章。
    mismatch = corpus_mismatch()
    if mismatch:
        print("语料对不上：docs/ 和 source/_posts/ 不是同一批文章", file=sys.stderr)
        for line in mismatch[:20]:
            print("  " + line, file=sys.stderr)
        return 1

    print("文章总数：%d" % total)
    for t in tracks:
        stages = " ".join("%s:%d" % (s["id"], len(s["posts"])) for s in t["stages"])
        print("  %-16s %3d 篇   %s" % (t["id"], t["count"], stages))

    # 靠兜底系列进来的文章 = 没有专属规则的文章。守卫测试钉住它是空的，
    # 这里报出来，是为了让人在本地就能看见「哪几篇还没写规则」。
    via_fallback = [
        rel
        for t in tracks for s in t["stages"]
        for rel in s.get("fallback_posts", [])
    ]
    if via_fallback:
        print("\n靠兜底进来的 %d 篇（得给它写规则）：" % len(via_fallback))
        for rel in via_fallback:
            print("  " + rel)

    if result["unclassified"]:
        print("\n有 %d 篇文章没归到任何合集 —— 给它们加规则："
              % len(result["unclassified"]), file=sys.stderr)
        for p in result["unclassified"]:
            print("  %s  (%s)" % (p["rel"], p["title"][:40]), file=sys.stderr)
        return 1

    covered = sum(t["count"] for t in tracks)
    print("\n覆盖：%d / %d" % (covered, total))
    if covered != total:
        print("覆盖不全！", file=sys.stderr)
        return 1

    # 推荐起点的合法性（留存优化方案 §5.2）：知识树合集 meta 里的
    # ``recommended_start_series`` 必须指到本合集真实存在的系列 ——
    # 指错了，合集页要么渲染不出起点、要么渲染出死链。非零退出，
    # 不静默发出一份错的。
    for t in tracks:
        meta = _collection_meta(t["id"]) or {}
        start_sid = meta.get("recommended_start_series") or ""
        if not start_sid:
            continue
        if start_sid not in {s["id"] for s in t.get("stages") or []}:
            print("合集 %s 的 recommended_start_series 指向不存在的系列：%s"
                  % (t["id"], start_sid), file=sys.stderr)
            return 1

    if args.json:
        Path(args.json).write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print("结果已写到 %s" % args.json)

    if args.check:
        print("（--check：没有写文件）")
        return 0

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    current = [t for t in tracks if not t.get("historical")]
    archived = [t for t in tracks if t.get("historical")]
    history_meta = rules.get("history") or {}
    (OUT_DIR / "index.md").write_text(
        render_overview(current, total, archived, history_meta), encoding="utf-8")
    for t in tracks:
        d = OUT_DIR / t["id"]
        d.mkdir(parents=True, exist_ok=True)
        (d / "index.md").write_text(render_track(t), encoding="utf-8")
        # 「全部文章」页给两种合集建：**收了系列**的（路径页铺不全），
        # 以及**导航模式**的合集入口（入口不再列文章，这一页就是全量
        # 目录）。其余合集，路径页本来就是全部。
        if (len(_display_stages(t)) != len(t.get("stages") or [])
                or t.get("entry") == "nav"):
            p = track_all_source_path(t)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(render_track_all(t), encoding="utf-8")
    # 历史学习路径的一级页面（2026-12-03）：那七条历史合集是它的二级页面。
    if archived:
        d = OUT_DIR / history_meta.get("id", "history")
        d.mkdir(parents=True, exist_ok=True)
        (d / "index.md").write_text(
            render_history(archived, history_meta), encoding="utf-8")
    # 别名页：老合集地址照旧能进（§8.3）。
    aliases = []
    for t in tracks:
        for alias in t.get("aliases", []):
            d = OUT_DIR / alias
            d.mkdir(parents=True, exist_ok=True)
            (d / "index.md").write_text(render_alias(alias, t), encoding="utf-8")
            aliases.append(alias)
    DATA_OUT.parent.mkdir(parents=True, exist_ok=True)
    DATA_OUT.write_text(json.dumps(build_data(tracks, total, history_meta,
                                              rules.get("home_stage_limit")),
                                   ensure_ascii=False, indent=2), encoding="utf-8")

    print("生成：%s/index.md + %d 个合集页 + %s"
          % (OUT_DIR, len(tracks), DATA_OUT))
    if archived:
        print("历史学习路径：%d 个合集（%d 篇）在 /learning/%s/ 下"
              % (len(archived), sum(t["count"] for t in archived),
                 history_meta.get("id", "history")))
    if aliases:
        print("别名页：%s" % "、".join(aliases))
    return 0


if __name__ == "__main__":
    sys.exit(main())
