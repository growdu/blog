"""PostgreSQL 赛道重排的接线：规则表、目录页、journey、重定向、日期、审校记录。

用法（在仓库根跑，**在 tools/migrate-postgresql-track.py 之后**）：
    .venv/bin/python tools/rewire-postgresql-track.py

它做的事：
1. 规则表（``data/learning-path.json``）：postgresql 赛道换成 20 个阶段，
   每个阶段一条 ``path_prefix`` 规则 + 一个 ``dir``；
2. 阶段目录页：给 20 个新目录写带 ``cascade`` 的 ``_index.md``；
3. ``data/journey.json``：阶段 id 换成新的（L01…L20）；
4. ``data/redirects.json``：旧 URL → 新 URL（每篇一条）；
5. ``data/date-overrides.json``：路径换成新的；
6. 审校记录：``review/source-tracks/postgresql/`` 下的记录跟着文章搬；
7. 台账数字：``review/scope/`` 与 ``review/INDEX.md`` 里的篇数。
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import pg_migration  # noqa: E402  被删文章的「去处」对照表（与 prune 共用）

DELETED_REPLACEMENTS = pg_migration.DELETED_REPLACEMENTS

REPO = pathlib.Path(__file__).resolve().parents[1]
TRACK = REPO / "docs/source-tracks/postgresql"
MIGRATION = REPO / "data/migration/postgresql-track-moves.json"
SPEC = REPO / "review/specs/2026-12-04-postgresql-track-tree-design.md"

# 每个阶段读完后「能做什么」
GOALS = {
    "L01": "能在本地编译出带调试符号的 PG，并用 GDB 跟一条 SQL 走完它的入口。",
    "L02": "能说清 postmaster 拉起的每个后台进程各干什么、什么时候退出。",
    "L03": "能说清一个页从磁盘到 buffer 再到 backend 的全过程，以及页与文件的关系。",
    "L04": "能说清一行数据在堆表里怎么存、怎么被找到、怎么被改。",
    "L05": "能说清隔离级别到底靠什么实现、行锁加在哪一层、死锁怎么检测。",
    "L06": "能说清索引的通用层（am、scan、insert）怎么把具体的索引实现接进来。",
    "L07": "能说清 B-tree 怎么分裂、怎么并发、可见性怎么参与。",
    "L08": "能查清一个系统表与它的索引，并说清 syscache 与 relcache 怎么缓存它们。",
    "L09": "能说清一次提交落盘了什么、崩了以后靠什么爬起来。",
    "L10": "能说清一条 SQL 从 parse 到 plan 到 execute 的每一步落在哪个节点。",
    "L11": "能说清优化器怎么把查询树变成执行计划、代价是怎么估的。",
    "L12": "能说清一条 DDL 命令在命令层、catalog、磁盘之间怎么走完一圈。",
    "L13": "能说清主备之间怎么流复制、复制槽挡住了什么、故障怎么切换。",
    "L14": "能说清 WAL 怎么被解码成变更流、事务怎么被重组。",
    "L15": "能说清订阅端怎么 apply 一条变更、冲突怎么检测、DDL 怎么同步。",
    "L16": "能说清共享内存、锁、latch 这些通用设施怎么被上层用起来。",
    "L17": "能说清一个扩展怎么挂进 PG 的执行路径、钩子机制怎么工作。",
    "L18": "能说清列存与外部表怎么把查询推到别的引擎去执行。",
    "L19": "会用 flame graph 与 pgbench 定位一个真实的性能瓶颈。",
    "L20": "知道 PostgreSQL 适合什么、不适合什么，以及周边生态有哪些选择。",
}

# 视频内容单元：它们没有目录，归属靠主题，不靠路径。
# 旧规则表里它们挂在 L4/L5/L7 下；拆成 20 个阶段后按主题重新归位。
VIDEO_UNITS = {
    "L05": ["video/row-lock", "video/csn-total-ordering"],
    "L09": ["video/wal-interleave"],
    "L14": ["video/pg-parallel-decode"],
    "L15": ["video/parallel-apply", "video/structured-ddl"],
}

# 素材层：内部设计稿、分支/竞品源码解读、选型对比与历史。
#
# 判据是**路径**上的，不读正文 —— 读正文的话，同一篇换个文件名结论
# 就变了，规则没法复算。三条：
#   1. 落在内部设计稿目录里（ai_coding / logical_parallel_apply /
#      pa_decode / sqlserver）；
#   2. 文件名以分支名开头（opengauss / polardb）；
#   3. 整个阶段都是选型对比（L20 ecosystem，非源码）。
MATERIAL_DIR_RE = re.compile(
    r"/(ai_coding|logical_parallel_apply|pa_decode|sqlserver)/")
MATERIAL_NAME_RE = re.compile(r"/(opengauss|polardb)")
MATERIAL_STAGES = {"L20"}


def material_source(sid: str, rel: str) -> str | None:
    """这一篇是不是素材层；是的话给出它的来源（规则可复算，见设计文档 §1.5）。

    来源要标在页面上 —— 读者得知道这篇是内部设计稿还是某个分支的
    源码解读，来源不同的东西不能混在一起读。
    """
    if sid in MATERIAL_STAGES:
        return "选型对比"
    if MATERIAL_DIR_RE.search("/" + rel):
        return "内部设计稿"
    if MATERIAL_NAME_RE.search("/" + rel):
        return "分支源码解读"
    return None


# 主线 14 篇：**跨阶段**的一条链。顺序按主题依赖而非旧编号 ——
# 旧的 03（查询管线）依赖存储层，所以在 04/05 之后；旧的 10（进阶特性）
# 依赖前面几乎全部，放在索引阶段末尾。
# 依据见设计文档 §2.3。
SPINE_CHAIN = [
    "source-tracks/postgresql/L01-main/learning-path/01-build-and-codebase",
    "source-tracks/postgresql/L01-main/learning-path/02-process-architecture",
    "source-tracks/postgresql/L03-storage/learning-path/04-storage-abstraction",
    "source-tracks/postgresql/L03-storage/learning-path/05-buffer-manager",
    "source-tracks/postgresql/L10-executor/learning-path/03-query-pipeline",
    "source-tracks/postgresql/L06-access-index/learning-path/07-btree-index",
    "source-tracks/postgresql/L04-access-heap/learning-path/06-heap-and-mvcc",
    "source-tracks/postgresql/L05-access-transam/learning-path/08-locks-and-concurrency",
    "source-tracks/postgresql/L09-xlog/learning-path/09-wal-and-recovery",
    "source-tracks/postgresql/L09-xlog/learning-path/11-crash-recovery",
    "source-tracks/postgresql/L13-replication-physical/learning-path/12-physical-replication",
    "source-tracks/postgresql/L14-replication-logical/learning-path/13-logical-replication",
    "source-tracks/postgresql/L06-access-index/learning-path/10-advanced-topics",
    "source-tracks/postgresql/L18-foreign/learning-path/14-column-store",
]


def stage_table() -> dict:
    text = SPEC.read_text(encoding="utf-8")
    table = {}
    for line in text.split("\n"):
        m = re.match(
            r"^\| \*\*(L\d\d)\*\* \| `([^`]+)` \| ([^|]+?) \| `([^`]+)` \| (\d+) \|",
            line)
        if m:
            table[m.group(1)] = {"module": m.group(2), "title": m.group(3).strip()}
    return table


def stem(rel: str) -> str:
    """去掉 .md 与目录型文章的 /index —— 规则表里的路径是展平后的。"""
    s = rel[:-3] if rel.endswith(".md") else rel
    if s.endswith("/index"):
        s = s[: -len("/index")]
    return s


def main() -> int:
    mig = json.loads(MIGRATION.read_text(encoding="utf-8"))
    dirs = mig["dirs"]
    moves = mig["moves"]
    table = stage_table()

    # ---- 1. 规则表 -------------------------------------------------------
    rules_path = REPO / "data/learning-path.json"
    rules = json.loads(rules_path.read_text(encoding="utf-8"))
    pg = next(t for t in rules["tracks"] if t["id"] == "postgresql")

    # 主线链：相邻两篇之间声明后继。首篇没有前驱、末篇没有后继。
    spine_rules = []
    for i, rel in enumerate(SPINE_CHAIN):
        rule = {"path_exact": rel}
        if i + 1 < len(SPINE_CHAIN):
            rule["next"] = SPINE_CHAIN[i + 1]
        spine_rules.append(rule)
    pg["spine"] = spine_rules

    # 阶段级 spine：这一段里哪几篇是主线（置顶、排序）。
    # 它是**赛道级主线链的一段**——链的顺序由赛道级决定，段内只管
    # 「本段的那几篇按什么顺序读」。
    # 路径里的第 3 段是**目录名**（L01-main），阶段 id 是 L01 ——
    # 两者不是一回事，按目录名分组会分到一个不存在的阶段上。
    dir_to_sid = {v: k for k, v in dirs.items()}
    stage_of = {}
    for rel in SPINE_CHAIN:
        stage_of[rel] = dir_to_sid[rel.split("/")[2]]
    by_stage = {}
    for rel in SPINE_CHAIN:
        by_stage.setdefault(stage_of[rel], []).append(rel)

    # 子阶段：一级阶段下的逻辑分组，对应 PG 的二级源码目录。
    # 划分写在 data/postgresql-substages.json（文章路径相对阶段目录），
    # 这里把它翻译成规则表的 children。
    substages = json.loads(
        (REPO / "data/postgresql-substages.json").read_text(encoding="utf-8")
    )["substages"]

    def rel_of(rel: str) -> str:
        """文章路径 → 规则表里的 rel（去扩展名、目录型去 /index）。"""
        s = rel[:-3] if rel.endswith(".md") else rel
        if s.endswith("/index"):
            s = s[: -len("/index")]
        return s

    stage_of_article = {}
    for sid, items in moves.items():
        for old_rel, new_rel in items:
            stage_of_article[new_rel.split("/", 1)[1]] = sid

    # 素材层清单：按可复算的路径规则挑出来
    material_of = {}
    for sid, items in moves.items():
        hits = []
        for old_rel, new_rel in items:
            rel = new_rel.split("/", 1)[1]
            source = material_source(sid, rel)
            if source:
                hits.append((rel, source))
        if hits:
            material_of[sid] = hits

    children_of = {}
    for sid, subs in substages.items():
        children = []
        for sub in subs:
            prefix = "source-tracks/postgresql/%s/" % dirs[sid]
            rels = [prefix + rel_of(a) for a in sub["articles"]]
            # 子阶段的主线：阶段级主线里落在这一子阶段的那些
            sub_spine = [r for r in by_stage.get(sid, []) if r in rels]
            children.append({
                "id": sub["id"],
                "title": sub["title"],
                "match": [{"path_exact": r} for r in rels],
                "spine": [{"path_exact": r} for r in sub_spine],
            })
        children_of[sid] = children

    pg["stages"] = [{
        "id": sid,
        "dir": dirs[sid],
        "title": table[sid]["title"],
        "goal": GOALS[sid],
        "match": ([{"path_prefix": "source-tracks/postgresql/%s/" % dirs[sid]}]
                  + [{"path_exact": v} for v in VIDEO_UNITS.get(sid, [])]
                  + [{"path_exact": "source-tracks/postgresql/%s/%s"
                      % (dirs[sid], rel_of(a)),
                      "tier": "material",
                      "source": source}
                     for a, source in material_of.get(sid, [])]),
        "spine": [{"path_exact": rel} for rel in by_stage.get(sid, [])],
        "children": children_of.get(sid, []),
    } for sid in sorted(table)]
    pg["fallback_stage"] = sorted(table)[-1]
    rules_path.write_text(json.dumps(rules, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    print("规则表：%d 个阶段，主线 %d 篇"
          % (len(pg["stages"]), len(SPINE_CHAIN)))

    # ---- 2. 阶段目录页 ---------------------------------------------------
    for sid in sorted(table):
        d = TRACK / dirs[sid]
        d.mkdir(parents=True, exist_ok=True)
        title = table[sid]["title"]
        goal = GOALS[sid]
        children = children_of.get(sid, [])
        if children:
            # 篇数从文章清单数：子阶段的 match 是逐篇精确匹配
            sub_block = "## 这一段分几块\n\n" + "\n".join(
                "- **%s %s**（%d 篇）" % (c["id"], c["title"],
                                          len(c.get("match") or []))
                for c in children)
            sub_block += "\n\n"
        else:
            sub_block = ""
        (d / "_index.md").write_text(
            "---\n"
            'title: "%s"\n'
            'description: "%s：%s"\n'
            "cascade:\n"
            "  categories:\n"
            "    - %s\n"
            "tags:\n"
            "  - %s\n"
            "---\n\n"
            "# %s\n\n"
            "%s\n\n"
            "> **本阶段的目标**：%s\n\n"
            "这一段对应 PostgreSQL 源码的 `%s` 模块。\n\n"
            "%s"
            % (title, title, goal, title, title, title, goal, goal,
               table[sid]["module"], sub_block),
            encoding="utf-8")
    print("阶段目录页：%d 个" % len(table))

    # ---- 3. 旧目录 → 新目录 的路径映射（相对 TRACK）---------------------
    old2new = {}
    for sid, items in moves.items():
        for old_rel, new_rel in items:
            old2new[old_rel] = new_rel
            old2new[stem(old_rel)] = stem(new_rel)

    # ---- 4. 重定向 -------------------------------------------------------
    red_path = REPO / "data/redirects.json"
    redirects = json.loads(red_path.read_text(encoding="utf-8"))
    dates_path = REPO / "data/date-overrides.json"
    dates = json.loads(dates_path.read_text(encoding="utf-8"))
    P = "source-tracks/postgresql/"

    # 重定向的**键是旧 URL** —— 那是历史事实，不会随搬迁改变。
    # 日期得从搬迁**之前**的 date-overrides 取：那份表的键在第 5 步
    # 会被换成新路径，之后就再也查不到旧路径的日期了。
    head_dates = json.loads(subprocess.run(
        ["git", "show", "HEAD:data/date-overrides.json"],
        cwd=REPO, capture_output=True, text=True).stdout)
    added = 0
    for sid, items in moves.items():
        for old_rel, new_rel in items:
            old_key = P + old_rel
            dt = head_dates.get(old_key) or dates.get(old_key)
            if not dt:
                continue
            key = "%s/%s" % (dt.split(" ")[0], P + stem(old_rel))
            if key in redirects:
                continue
            redirects[key] = P + stem(new_rel)
            added += 1
    red_path.write_text(json.dumps(redirects, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    print("重定向：新增 %d 条（共 %d）" % (added, len(redirects)))

    # ---- 5. date-overrides ----------------------------------------------
    updated = 0
    for sid, items in moves.items():
        for old_rel, new_rel in items:
            old_key = P + old_rel
            if old_key in dates:
                dates[P + new_rel] = dates.pop(old_key)
                updated += 1
    dates_path.write_text(json.dumps(dates, ensure_ascii=False, indent=2),
                          encoding="utf-8")
    print("date-overrides：更新 %d 条" % updated)

    # ---- 6. journey ------------------------------------------------------
    j_path = REPO / "data/journey.json"
    journey = json.loads(j_path.read_text(encoding="utf-8"))
    p4 = ["postgresql/L%02d" % i for i in range(1, 13)]
    p5 = ["postgresql/L%02d" % i for i in range(13, 21)]
    for period in journey["periods"]:
        stages = [s for s in (period.get("stages") or [])
                  if not s.startswith("postgresql/L")]
        if period["id"] == "p4":
            stages = stages + p4
        elif period["id"] == "p5":
            stages = stages + p5
        period["stages"] = stages
    j_path.write_text(json.dumps(journey, ensure_ascii=False, indent=2),
                      encoding="utf-8")
    print("journey：p4=L01–L12，p5=L13–L20")

    # ---- 7. 全仓库路径替换（源文件）-------------------------------------
    replace = {}
    for old_rel, new_rel in old2new.items():
        if old_rel.endswith(".md"):
            replace[P + old_rel] = P + new_rel
        replace[P + old_rel] = P + new_rel
        replace[P + stem(old_rel)] = P + stem(new_rel)
    # HTML 文章（`foo-html.html` 是 `foo.md` 的 HTML 版）也在搬家，
    # 它们不在 moves 里 —— 漏了的话，重定向会指到上一篇里那条目录级
    # 兜底映射给的阶段去，落到一个不对的阶段。
    for old_rel, new_rel in mig.get("assets", {}).items():
        replace[P + old_rel] = P + new_rel
        if old_rel.endswith(".html"):
            # 重定向的值是 URL 形态，不带扩展名
            replace[P + old_rel[:-5]] = P + new_rel[:-5]
    # 旧阶段目录 → 新阶段目录（目录页、审校记录目录）
    old_dirs = {}
    for sid, items in moves.items():
        for old_rel, new_rel in items:
            old_dirs.setdefault(old_rel.split("/")[0], set()).add(
                new_rel.split("/")[0])
    for old_dir, new_dirs in old_dirs.items():
        for new_dir in new_dirs:
            replace["source-tracks/postgresql/%s/" % old_dir] = \
                "source-tracks/postgresql/%s/" % new_dir
            replace["docs/source-tracks/postgresql/%s/" % old_dir] = \
                "docs/source-tracks/postgresql/%s/" % new_dir

    # 被清理掉的 17 篇（设计文档 §四）。路径形态要跟 moves 一致：
    # **相对赛道根**（不带 docs/source-tracks/postgresql/ 前缀）。
    # 混了两种形态，「这篇文章被删了没有」就永远判不出来。
    prefix = "docs/source-tracks/postgresql/"
    head_pg = [p[len(prefix):] for p in subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", "HEAD", "--", prefix.rstrip("/")],
        cwd=REPO, capture_output=True, text=True, check=True).stdout.split("\n")
        if p.startswith(prefix) and p.endswith(".md")
        and not p.endswith("/_index.md")]
    deleted = set(pg_migration.prune_targets(
        SPEC.read_text(encoding="utf-8"), head_pg))

    # ---- 重定向的值跟着搬家，键不动 ----------------------------------
    #
    # 键是旧 URL —— 那是历史事实，改了名就等于把重定向变成「自己跳
    # 自己」，老链接全部 404。值却是「跳到哪」，文章搬了它就得跟着搬，
    # 否则读者点旧链接过来，落在的是一个已经不存在的目录上。
    #
    # 这里要串**两级**：HEAD 里的重定向值是「上一代」的位置
    # （``source-tracks/postgresql/L8-extensions-perf/xxx``），
    # 本次搬迁又把它挪到了第三代（``L17-extensions/xxx``）。
    #
    # 顺序很重要：先处理「文章被删了」的那些，再搬家。反过来的话，
    # 已被清理的文章会先被搬到一个也不存在的位置。

    # 文章级映射优先，目录级只作兜底 —— 目录级兜底会把一个阶段里的
    # 文章全指到同一个新阶段，指向错误但「看起来存在」。
    def retarget(target: str) -> str:
        if target in replace:
            return replace[target]
        if target.endswith(".md"):
            stem_target = target[:-3]
            if stem_target in replace:
                return replace[stem_target] + ".md"
        best = None
        for old in replace:
            if old.endswith("/") and target.startswith(old):
                if best is None or len(old) > len(best):
                    best = old
        if best:
            return replace[best] + target[len(best):]
        return target

    # 被清理掉的 17 篇：老链接不能指着不存在的文章。
    # 有替代的改指替代（§4.1/§4.3 的 15 篇），没有替代的删掉这条
    # 重定向 —— 那两篇是跑题稿（讲 MySQL 的、讲 TDengine 的），在
    # PostgreSQL 赛道上本就不该有链接指向它们，让旧 URL 彻底消失
    # 比挂个假去处诚实。
    new2old = {}
    for sid, items in moves.items():
        for old_rel, new_rel in items:
            if old_rel not in deleted:
                continue
            new2old.setdefault(P + new_rel, old_rel)
            new2old.setdefault(P + stem(new_rel), old_rel)
    for old_rel in deleted:
        new2old.setdefault(P + old_rel, old_rel)
        new2old.setdefault(P + stem(old_rel), old_rel)

    retargeted = 0
    dropped = 0
    for old_url, target in list(redirects.items()):
        old_rel = new2old.get(target)
        if old_rel is None:
            continue
        repl = DELETED_REPLACEMENTS.get(old_rel)
        if repl:
            redirects[old_url] = P + stem(old2new.get(repl, repl))
            retargeted += 1
        else:
            del redirects[old_url]
            dropped += 1

    moved_targets = 0
    for old_url, target in list(redirects.items()):
        new_target = retarget(target)
        if new_target != target:
            redirects[old_url] = new_target
            moved_targets += 1

    red_path.write_text(json.dumps(redirects, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    print("重定向的值跟着搬家：%d 条；改指替代 %d 条；删掉 %d 条"
          % (moved_targets, retargeted, dropped))

    SKIP_DIRS = ("publish/outbox/", "data/migration/", ".worktrees/",
                 "node_modules/", "source/", "public/", ".git/")
    SKIP_FILES = {
        "db.json",
        # 重定向表单独处理（见下面的「重定向的值跟着搬家」）：键是旧 URL，
        # 那是历史事实，不能改名；值却必须跟着文章一起搬到新位置。
        # 所以它**不能**进下面的全文替换 —— 那个替换连键一起改，
        # 改完就成了「自己跳自己」。
        "data/redirects.json",
        # 设计文档与计划记录的是「搬迁前」的事实，不改
        "review/specs/2026-12-04-postgresql-track-tree-design.md",
        "review/plans/2026-12-04-postgresql-track-tree-plan.md",
        "tools/migrate-postgresql-track.py",
        "tools/rewire-postgresql-track.py",
    }
    files = subprocess.check_output(["git", "ls-files"], cwd=REPO) \
        .decode("utf-8").split("\n")
    changed = 0
    for f in files:
        if not f or f in SKIP_FILES:
            continue
        if any(f.startswith(d) for d in SKIP_DIRS):
            continue
        p = REPO / f
        if not p.exists() or p.suffix not in (".md", ".json", ".py", ".ejs",
                                              ".txt", ".yml", ".yaml"):
            continue
        try:
            t = p.read_text(encoding="utf-8")
        except Exception:
            continue
        o = t
        for old in sorted(replace, key=len, reverse=True):
            if old in t:
                t = t.replace(old, replace[old])
        if t != o:
            p.write_text(t, encoding="utf-8")
            changed += 1
    print("路径替换：%d 个文件" % changed)

    # ---- 8. 审校记录目录跟着搬 ------------------------------------------
    rec_root = REPO / "review/source-tracks/postgresql"
    if rec_root.exists():
        for f in sorted(rec_root.rglob("*.md")):
            t = f.read_text(encoding="utf-8")
            m = re.search(r"- 原文：docs/source-tracks/postgresql/(.+)$", t,
                          re.M)
            if not m:
                continue
            art = m.group(1).strip()
            rel = art[:-3] if art.endswith(".md") else art
            if rel.endswith("/index"):
                # 目录型文章：记录文件是「目录名.md」
                rec_rel = rel[: -len("/index")] + ".md"
            else:
                # 文件型文章：记录文件跟文章同名，**带 .md**
                # （漏了它，记录就变成一个没有扩展名的文件，索引对不上）
                rec_rel = art if art.endswith(".md") else art + ".md"
            target = rec_root / rec_rel
            if target == f:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "mv", "--", str(f), str(target)])
    print("审校记录目录已对齐")

    return 0


if __name__ == "__main__":
    sys.exit(main())
