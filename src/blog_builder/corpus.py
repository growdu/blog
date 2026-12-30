"""文章语料、系列排序与学习路径归类。工具入口负责设置模块路径。"""
from __future__ import annotations

import os
import re
from pathlib import Path

from docsource import front_matter_title
from site_root import permalink as _permalink

REPO_ROOT = Path(__file__).resolve().parents[2]
POSTS_DIR = REPO_ROOT / "source" / "_posts"
DOCS_DIR = REPO_ROOT / "docs"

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


def _front_matter_title(text: str) -> str:
    return front_matter_title(text) or ""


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
