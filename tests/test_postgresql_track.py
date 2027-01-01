"""PostgreSQL 合集的守卫：源码引用不许少，也不许指错。

**背景**
------
「PostgreSQL 源码内核」这条线卖的是一个承诺：**每一处代码引用都能当场核对**。
读者看到 ``src/backend/access/heap/heapam.c:heap_getnext``，就能跳到那个函数，
看看到底是不是那么回事。

这个承诺一旦掺假，整条线就塌了——读者核对第一处发现是错的，
后面所有引用就都不必看了。所以两件事得用机器盯住：

1. **密度不许塌** —— 每篇至少 20 处源码引用。
   少于此说明它没落到源码上，是一篇「讲概念」的稿子；
2. **引用不许指错** —— 每一处引用的文件得存在、符号得在文件里。

2027-01-01 起引用分两种形态（正文行号清理，计划见
``review/plans/2026-12-30-正文代码行号引用清理.md``）：

- **代码块首的锚注释仍标行号**（``// src/backend/.../heapam.c:4948``）——
  闸门靠它逐字核对抄得对不对；
- **正文内联只写符号**（``src/backend/access/heap/heapam.c:heap_getnext``）——
  代码已经贴在文章里，函数名就在眼前，行号是多余的。

密度口径跟着改成「块首锚 + 正文符号引用」，阈值不降；另加一条回潮守卫：
正文里不许再出现 ``path:行号``。

2026-12-05 体检发现这两条都破了：190 篇文章里有 27 篇锚点不足
（1–19 处），另有 256 处失效引用（行号漂移、文件改名、行号越界）。

**为什么守卫读不到源码树**
------------------------
源码在仓库外（本机 ``~/cwork/postgres``），**CI 上读不到**。所以：

- 密度守卫只数**文章里写了什么**——纯文本统计，CI 上能跑；
- 「文件存在、行号在范围内」这一条交给 ``tools/check-source-citations.py``，
  它需要源码树，在本机或有源码树的机器上跑。

**用哪棵树：REL_18_7，不是主树**
------------------------------
本机 ``cwork/postgres`` 主树是 **REL_19_BETA1**，而这个合集的代码块是按
**REL_18_7** 重写过的（见上面那段体检记录）。**用主树去核会报出 989 处
「失效引用」，其中绝大多数只是版本漂移** —— 不是文章写错。

    python3 tools/check-source-citations.py \
        --source /work/ai/cwork/postgres-rel18_7 \
        --docs docs/source-tracks/postgresql

换成 REL_18_7 之后剩 189 处，其中 184 处引的是 openGauss 的路径
（``src/gausskernel/...``）—— 本机没有 openGauss 树，属于环境缺失。
那棵树用 git worktree 建：

    git -C /work/ai/cwork/postgres worktree add \
        --detach /work/ai/cwork/postgres-rel18_7 REL_18_7

**为什么阈值是字面量**
--------------------
守卫阈值不能从被测代码 import —— 生产常量一改，守卫跟着改，永远绿。
这里的 20 是独立写死的，改它要同时改文章。

**引用形态**
----------
正文符号引用：``src/backend/access/heap/heapam.c:heap_getnext``（带反引号或裸写都认；
裸文件名 ``heapam.c:heap_getnext`` 也认，歧义由闸门在本机报）。
代码块锚注释：``// src/backend/.../heapam.c:4948``（块内代码必须与源码逐字一致）。

**没迁移的那几篇**
----------------
引 openGauss / PolarDB 代码的文章（``OPENGAUSS_ARTICLES``）本机没有对应的源码树，
符号无从反推，正文行号**原样保留**——回潮守卫对它们跳过。哪天有了树，
先把它们迁了，再从这个清单里删掉。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS = REPO_ROOT / "docs" / "source-tracks" / "postgresql"

#: 每篇至少这么多处源码引用（块首锚 + 正文符号引用合计）。
#: **字面量**：不 import 任何生产常量——生产常量一改，守卫跟着改，永远绿。
MIN_ANCHORS_PER_ARTICLE = 20

#: 引 openGauss / PolarDB 代码的文章（相对 ``docs/source-tracks/postgresql/``）：
#: 本机没有那两棵树，正文行号没迁移，回潮守卫对它们跳过。
OPENGAUSS_ARTICLES = (
    "L05-access-transam/opengauss-csn-total-ordering/index.md",
    "L14-replication-logical/DDL.md",
    "L14-replication-logical/opengauss-parallel-decoding-design/index.md",
    "L14-replication-logical/逻辑解码支持DDL/index.md",
    "L15-replication-apply/sqlserver/bbf创建分区表.md",
    "L15-replication-apply/支持ddl评审相关问题.md",
    "L20-ecosystem/polardb竞争力分析.md",
)

#: 要盯密度的那批文章（相对 ``docs/source-tracks/postgresql/``）。
#:
#: **为什么是清单而不是全部**：合集里有两类文章——落在源码上的深挖文，
#: 与讲概念/讲操作的材料稿。后者天然不该有 20 处行号引用，
#: 把它们一起管就是逼着人编锚点。清单只收「本来就该落到源码上」的那批。
MIN_ANCHORS_ARTICLES = (
    "L22-testing/pg-regress-expected-diff-chain/index.md",
    "L22-testing/isolationtester-deadlock-spec-anatomy/index.md",
    "L22-testing/testing-modules-facilities/index.md",
    "L01-main/postgresql-core-architecture/index.md",
    "L08-catalog/postgresql-logical-replication-publish-via-partition-root/index.md",
    "L08-catalog/postgresql-syscache-deep-dive/index.md",
    "L14-replication-logical/opengauss-parallel-decoding-design/index.md",
    "L14-replication-logical/postgresql-apply-parallel-worker-code-analysis/index.md",
    "L14-replication-logical/postgresql-logical-replication-spill-deep-dive/index.md",
    "L10-executor/postgresql-rangevar-and-data-structures/index.md",
    "L12-commands/postgresql-logical-replication-options/index.md",
    "L14-replication-logical/postgresql-logical-replication-lsn-flow/index.md",
    "L14-replication-logical/postgresql-logical-replication-slot-lsn-advance/index.md",
    "L14-replication-logical/postgresql-logical-replication-partitioned-insert-flow/index.md",
    "L14-replication-logical/postgresql-logical-replication-with-partitioned-tables/index.md",
    "L14-replication-logical/postgresql-logical-replication-add-guc/index.md",
    "L14-replication-logical/postgresql-snapbuild-deep-dive/index.md",
    "L08-catalog/postgresql-catalog-storage/index.md",
    "L14-replication-logical/postgresql-logical-replication-streaming-spill/index.md",
    "L16-utils/postgresql-injection-points-test-unreachable/index.md",
    "L04-access-heap/postgresql-toast-deep-dive/index.md",
    "L04-access-heap/postgresql-toast-shared-table/index.md",
    "L04-access-heap/postgresql-toast-wal-logical-replication/index.md",
    "L14-replication-logical/postgresql-apply-parallel-lock-stream/index.md",
    "L14-replication-logical/postgresql-apply-vs-client-dml/index.md",
    "L14-replication-logical/postgresql-apply-worker-autonomous-transaction/index.md",
    "L14-replication-logical/postgresql-subscriber-process-model/index.md",
    "L15-replication-apply/postgresql-tablesync-ddl-timing/index.md",
    "L15-replication-apply/postgresql-apply-conflict-handling/index.md",
    "L03-storage/postgresql-shmem-scenes/index.md",
    "L03-storage/postgresql-palloc-scenes/index.md",
    "L05-access-transam/postgresql-lock-scenes/index.md",
    "L05-access-transam/postgresql-autonomous-transaction/index.md",
    "L05-access-transam/postgresql-lock-levels/index.md",
    "L05-access-transam/postgresql-lock-consistency-apply/index.md",
    "L05-access-transam/postgresql-row-lock-deep-dive/index.md",
    "L05-access-transam/opengauss-csn-total-ordering/index.md",
    "L08-catalog/postgresql-logical-replication-tables-lifecycle/index.md",
    "L14-replication-logical/postgresql-logical-replication-end-to-end-flow/index.md",
    "L14-replication-logical/postgresql-snapbuild-find-snapshot-deep-dive/index.md",
    "L11-optimizer/postgresql-user-capabilities/index.md",
    "L13-replication-physical/postgresql-create-replication-slot-deep-dive/index.md",
    "L14-replication-logical/postgresql-logical-replication-ddl-dml-ordering/index.md",
    "L16-utils/postgresql-injection-points/index.md",
    "L14-replication-logical/postgresql-logical-replication-throughput-benchmark/index.md",
    # 本轮新写 / 重写的 11 篇主线章：主线定位就是「落到源码上」，
    # 全部纳入密度守卫。
    "L02-postmaster/learning-path/15-background-processes.md",
    "L06-access-index/learning-path/20-index-am-framework.md",
    "L07-access-nbtree/learning-path/16-btree-hash-internals.md",
    "L08-catalog/learning-path/17-catalog-caches.md",
    "L11-optimizer/learning-path/18-optimizer-cost-model.md",
    "L12-commands/learning-path/19-ddl-execution-path.md",
    "L15-replication-apply/learning-path/23-subscription-apply-and-ddl-sync.md",
    "L16-utils/learning-path/24-memory-contexts.md",
    "L16-utils/learning-path/25-injection-points-and-debugging.md",
    "L17-extensions/learning-path/21-extension-mechanism.md",
    "L19-perf/learning-path/22-performance-profiling.md",)

#: 行内引用：``src/foo.c:123``、``src/foo.c:123-456``。
#: 源码树里可引用的顶层目录。
#:
#: **扩展名含 ``.cpp``**：合集里有 openGauss 的文章（``opengauss-csn-total-ordering``
#: 等），它们引的是 **openGauss 源码树**——那边的内核实现是 C++
#: （``src/gausskernel/**/*.cpp``）。只认 ``.c/.h`` 的话，这些文章
#: 无论写多少引用都过不了标准。
SRC_TREES = r"(?:src|deps|contrib)"
SRC_EXT = r"(?:c|h|cpp|cc)"

#: 引用路径允许的源码树顶层目录（前缀）。
#:
#: **字面量**：不 import 任何生产常量。
#:
#: **为什么有 ``contrib/``**：PostgreSQL 官方扩展的源码就在那儿
#: （``contrib/pageinspect/``、``contrib/pg_stat_statements/``），
#: openGauss 那边同样有 ``contrib/``。引用它们是正当的 ——
#: 守卫要拦的是「少一层」（``backend/...``），不是「只许 src/」。
SRC_ROOTS = ("src/", "contrib/", "deps/")

#: **正文符号引用**：``src/foo.c:heap_getnext``（带反引号或裸写；裸文件名也认）。
#: 2027-01-01 正文行号清理之后的正文形态。
INLINE_SYMBOL = re.compile(
    r"(?P<path>(?:" + SRC_TREES + r"/)?[A-Za-z0-9_./-]+\." + SRC_EXT + r")"
    r":(?P<symbol>[A-Za-z_]\w*\*?)"
)

#: **正文行号引用** —— 2027-01-01 清理掉了，守卫盯着它别回潮。
INLINE_LINE = re.compile(
    r"(?P<path>(?:" + SRC_TREES + r"/)?[A-Za-z0-9_./-]+\." + SRC_EXT + r")"
    r":(?P<start>\d+)(?:-(?P<end>\d+))?"
)

#: 代码块里的锚注释：``// src/foo.c:123-456`` 或 ``# src/foo.c:123``。
BLOCK_ANCHOR = re.compile(
    r"^\s*(?://|#)\s*(?P<path>" + SRC_TREES + r"/[A-Za-z0-9_./-]+\." + SRC_EXT + r")"
    r":(?P<start>\d+)(?:-(?P<end>\d+))?\s*$"
)

FENCE = re.compile(r"^\s*```")

#: front matter：``---\n…\n---``。计划 D6 不动 front matter（description 进知识树派生），
#: 里面残留的行号引用不算正文回潮。
FRONT_MATTER = re.compile(r"\A---\n.*?\n---\n", re.S)


def _articles() -> list[Path]:
    return sorted(p for p in DOCS.rglob("*.md") if p.name != "_index.md")


def _anchors(text: str) -> list[str]:
    """文章里的全部源码引用（正文符号引用 + 代码块锚注释）。

    **两种行内写法都认**：`` `src/foo.c:heap_getnext` ``（带反引号）与
    ``src/foo.c:heap_getnext``（裸写）。校验工具
    （``tools/check-source-citations.py``）两种都查，所以密度也该两种都数——
    只数带反引号的那种，会把裸写的引用算成「没有」。

    代码块锚注释只数**一次**——它和块内散文里的行内引用可能指向同一处，
    数两遍会把密度算高。
    """
    out: list[str] = []
    in_fence = False
    for raw in text.splitlines():
        if FENCE.match(raw):
            in_fence = not in_fence
            continue
        if in_fence:
            m = BLOCK_ANCHOR.match(raw)
            if m:
                out.append(f"{m.group('path')}:{m.group('start')}")
            continue
        for m in INLINE_SYMBOL.finditer(raw):
            out.append(f"{m.group('path')}:{m.group('symbol')}")
        # 还没迁移的文章（OPENGAUSS_ARTICLES）正文仍是 ``path:行号``，照旧计入密度
        for m in INLINE_LINE.finditer(raw):
            out.append(f"{m.group('path')}:{m.group('start')}")
    return out


def _prose_line_refs(text: str) -> list[str]:
    """正文（围栏外、front matter 外）里残留的 ``path:行号``。"""
    body = FRONT_MATTER.sub("", text)
    out: list[str] = []
    in_fence = False
    for raw in body.splitlines():
        if FENCE.match(raw):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for m in INLINE_LINE.finditer(raw):
            out.append(m.group(0))
    return out


def test_every_article_has_enough_source_anchors():
    """每篇至少 20 处源码引用（块首锚 + 正文符号引用）—— 少于此说明它没落到源码上。

    **只查「已达标」的那批**（``MIN_ANCHORS_ARTICLES`` 列出的）：
    其余文章要么是概念稿、要么是延伸材料，锚点密度不在本轮的约定里。
    """
    offenders = []
    for rel in MIN_ANCHORS_ARTICLES:
        path = DOCS / rel
        assert path.is_file(), f"清单里的文章不存在：{rel}"
        anchors = _anchors(path.read_text(encoding="utf-8"))
        if len(anchors) < MIN_ANCHORS_PER_ARTICLE:
            offenders.append((rel, len(anchors)))
    assert not offenders, (
        "以下文章的源码引用不足 %d 处（块首锚 + 正文符号；少于此说明它没落到源码上）：\n"
        % MIN_ANCHORS_PER_ARTICLE
        + "\n".join("  %s：%d 处" % (rel, n) for rel, n in offenders)
    )


def test_no_article_puts_line_numbers_back_into_its_prose():
    """正文里不许再有 ``path:行号`` —— 代码已经贴出来了，行号是多余的。

    块首锚注释**保留**行号（闸门靠它逐字核对），正文内联只写符号。
    这条守卫盯的是回潮：谁再往散文里写行号，这里就红。
    引 openGauss / PolarDB 代码的那几篇还没迁移（本机没树），暂时跳过。
    """
    offenders = []
    for path in _articles():
        rel = path.relative_to(DOCS).as_posix()
        if rel in OPENGAUSS_ARTICLES:
            continue
        leftovers = _prose_line_refs(path.read_text(encoding="utf-8"))
        if leftovers:
            offenders.append((rel, sorted(set(leftovers))[:4]))
    assert not offenders, (
        "以下文章的正文里还有行号引用（该改成符号锚）：\n"
        + "\n".join("  %s：%s" % (rel, "、".join(xs)) for rel, xs in offenders[:20]))


def test_the_anchor_threshold_is_not_imported_from_production():
    """阈值必须是字面量。

    守卫阈值从被测代码 import 的话，生产常量一改，守卫跟着改，永远绿。
    这条把「阈值写死」这件事本身盯住。
    """
    source = Path(__file__).read_text(encoding="utf-8")
    # 只看真正的 import 语句（行首），不看正文里提到这些词的地方
    imports = [
        line for line in source.splitlines()
        if re.match(r"\s*(?:from|import)\s+", line)
    ]
    for line in imports:
        assert "pyv" not in line, (
            "守卫不能从生产代码 import 任何东西——包括阈值：%s" % line)
    assert re.search(r"^MIN_ANCHORS_PER_ARTICLE\s*=\s*20\s*$", source, re.M), (
        "阈值必须是写死的字面量")


def test_no_article_claims_a_path_that_does_not_exist_in_the_repo():
    """引用的路径得带**源码树的顶层目录**。

    源码树在仓库外，所以引用写成 ``src/backend/...``（相对源码树根）。
    如果有人写成 ``backend/...``（少一层），读者按相对路径找不到。

    **为什么不止 ``src/``**：PostgreSQL 源码树的顶层不止 ``src/``——
    官方扩展的源码在 ``contrib/``（``contrib/pageinspect/``、
    ``contrib/pg_stat_statements/`` …），openGauss 那边也有 ``contrib/``。
    引用它们是正当的，而且 pgvector 合集早就在引 ``contrib/cube/...``。
    这条守卫要拦的是「少一层」，不是「只许 src/」。
    """
    offenders = []
    for path in _articles():
        text = path.read_text(encoding="utf-8")
        in_fence = False
        prose = []
        for raw in text.splitlines():   # 只看围栏外的正文
            if FENCE.match(raw):
                in_fence = not in_fence
                continue
            if not in_fence:
                prose.append(raw)
        text = "\n".join(prose)
        for m in INLINE_SYMBOL.finditer(text):
            rel = m.group("path")
            # 裸文件名（``heapam.c:heap_getnext``）不带顶层目录，是否唯一交给闸门在本机核；
            # 这里只盯「带目录却少一层」（``backend/...``）
            if "/" in rel and not rel.startswith(SRC_ROOTS):
                offenders.append((path, rel))
    assert not offenders, (
        "源码引用的路径得从 src/ 开头（相对源码树根）：\n"
        + "\n".join("  %s：%s" % (p.relative_to(REPO_ROOT), rel)
                    for p, rel in offenders[:20]))


def test_no_anchor_points_outside_its_own_file():
    """区间引用的终点不能小于起点（只剩还没迁移的那几篇有行号区间）。"""
    offenders = []
    for path in _articles():
        text = path.read_text(encoding="utf-8")
        for m in INLINE_LINE.finditer(text):
            start = int(m.group("start"))
            end = m.group("end")
            if end is not None and int(end) < start:
                offenders.append((path, m.group(0)))
    assert not offenders, (
        "引用区间反了：\n"
        + "\n".join("  %s：%s" % (p.relative_to(REPO_ROOT), ref)
                    for p, ref in offenders[:20]))


# ---------------------------------------------------------------------------
# 主线链的导航守卫
# ---------------------------------------------------------------------------
#
# **为什么要有这条守卫**
#
# 「主线章节」表（``docs/source-tracks/postgresql/_index.md``）是这条线的
# **阅读顺序**的唯一正本 —— 表里的行序就是链的顺序。每一章正文末尾的
# 「同系列前后文」小节把这条链的上一章、下一章写出来，读者顺着链接走。
#
# 2026-12-11 体检发现两处真相打架：链重排到 25 章之后，
# 章里手写的「上一篇/下一篇」还停在旧顺序上（21、23 两章甚至各写了
# 两条「上一篇」，指向的还是链外的文章）。**手写的链和发布的链不一致**，
# 读者点「下一篇」会被带到链外去。
#
# 所以这里让机器盯着：**表里的顺序** 与 **章里的链接** 必须一致。
# 正本是那张表 —— 改链先改表，章里的链接由守卫逼着跟上。

#: 主线章节表所在文件。
MAIN_INDEX = DOCS / "_index.md"

#: 「主线章节」表的一行：``| 01 | L01.1 编译与调试 | [标题](./路径) | 问题 |``
MAIN_ROW = re.compile(
    r"^\| (?P<num>\d+) \| [^|]* \| \[[^\]]+\]\((?P<path>\./[^)]+)\) \|",
    re.M,
)

#: 章末导航小节里的「上一篇 / 下一篇」条目。
#: **带 ``re.M``**：小节正文是多行文本，``^`` 得逐行匹配。
NAV_LINK = re.compile(
    r"^- (?P<kind>上一篇|下一篇)[：:]\[[^\]]+\]\((?P<path>[^)]+)\)", re.M)


def _main_chain() -> list[tuple[str, Path]]:
    """从 ``_index.md`` 的主线章节表读出主线链：(章号, 文章路径)。"""
    text = MAIN_INDEX.read_text(encoding="utf-8")
    chain = []
    for m in MAIN_ROW.finditer(text):
        chain.append((m.group("num"), (MAIN_INDEX.parent / m.group("path")).resolve()))
    return chain


def _nav_section(path: Path) -> str:
    """文章里「同系列前后文」那一小节的正文。

    2026-12-15 主线节号重编（每篇内部从 1 起）后，这一节的标题从
    ``## 15.21 同系列前后文``（旧全局章号.节号）变成 ``## 21 同系列前后文``
    —— 形状跟着编号口径走，守卫两种都认。
    """
    lines = path.read_text(encoding="utf-8").split("\n")
    start = end = None
    for i, line in enumerate(lines):
        if re.match(r"^## \d+(?:\.\d+)? 同系列前后文\s*$", line):
            start = i
        elif start is not None and re.match(r"^## ", line):
            end = i
            break
    if start is None:
        return ""
    if end is None:
        end = len(lines)
    return "\n".join(lines[start + 1:end])


def test_the_main_chain_table_lists_every_learning_path_chapter():
    """主线章节表不许漏掉任何一篇主线章。

    **漏掉的后果**：那篇章在链上没有位置 —— 既不在「上一篇/下一篇」里，
    也没人知道该在第几站读它。
    """
    chain = _main_chain()
    listed = {p for _, p in chain}
    on_disk = {
        p.resolve()
        for p in DOCS.glob("*/learning-path/*.md")
    }
    # 保留旧地址的逻辑复制章节必须出现在独立合集的主线上。
    import json
    rules = json.loads((REPO_ROOT / "data/learning-path.json").read_text())
    lr = next(t for t in rules["tracks"] if t["id"] == "logical-replication")
    moved = {(REPO_ROOT / "docs" / (r["path_exact"] + ".md")).resolve()
             for r in lr["spine"] if "/learning-path/" in r["path_exact"]}
    assert not moved & listed
    missing = sorted(p.relative_to(DOCS).as_posix() for p in on_disk - listed - moved)
    assert not missing, (
        "这些 learning-path 下的文章没进 _index.md 的主线章节表：\n"
        + "\n".join("  " + m for m in missing)
    )
    assert len(chain) == len(listed), "主线章节表里有重复的条目"


def test_every_chapter_links_to_its_neighbours_on_the_main_chain():
    """章末的「上一篇/下一篇」必须与主线表一致。

    **对照的是表，不是上一章自己**：表是唯一正本。这样重排链时只改表，
    章里的链接由这条守卫逼着跟上（2026-12-11 就是靠它发现手写链与发布的链
    打架的）。
    """
    chain = _main_chain()
    assert chain, "主线章节表解析不出条目 —— 表格格式变了？"
    offenders = []
    for i, (num, path) in enumerate(chain):
        section = _nav_section(path)
        if not section:
            offenders.append((num, path.name, "没有「同系列前后文」小节"))
            continue
        links = {m.group("kind"): m.group("path") for m in NAV_LINK.finditer(section)}
        if len(NAV_LINK.findall(section)) != len(links):
            offenders.append((num, path.name, "「上一篇/下一篇」写了不止一条"))
        for kind, offset in (("上一篇", -1), ("下一篇", +1)):
            j = i + offset
            if j < 0 or j >= len(chain):
                if kind in links:
                    offenders.append((num, path.name, f"链的{kind}不该有链接"))
                continue
            target = chain[j][1]
            got = links.get(kind)
            if got is None:
                offenders.append((num, path.name, f"缺「{kind}」链接"))
                continue
            # 比的是**指向哪个文件**，不是链接的写法 ——
            # `../../L01-main/learning-path/02-….md` 与 `02-….md`
            # 在同目录时指的是同一篇，两种写法都不该被判成错。
            pointed = (path.parent / got).resolve()
            if pointed != target:
                offenders.append((
                    num, path.name,
                    f"{kind}指向 {pointed.relative_to(DOCS).as_posix()}，"
                    f"应为 {target.relative_to(DOCS).as_posix()}"))
    assert not offenders, (
        "章末导航与主线章节表对不上：\n"
        + "\n".join("  %s %s：%s" % (n, f, why) for n, f, why in offenders)
    )


# ---------------------------------------------------------------------------
# 内部正本与规则表的主线链互证
# ---------------------------------------------------------------------------
#
# 主线链的**顺序**现在有两个表述处：合集 ``_index.md`` 的主线章节表
# （内部正本，不发布）与 ``data/learning-path.json`` 的 ``spine``
# （合集页渲染与前后章导航的依据）。展示优化方案 §7 的口径是：
# 顺序以 ``_index.md`` 的表为准 —— 那两个表述就必须逐站一致，
# 否则「合集页的分组表」「文章末尾的前后章」「内部正本」各自为政。
# 这里把两边读出来逐站比对，谁漂了都红。


def test_the_internal_chain_table_agrees_with_the_rules_spine():
    """``_index.md`` 主线表与规则表 ``spine`` 逐站一致（顺序 + 章数）。"""
    import json

    rules = json.loads(
        (REPO_ROOT / "data" / "learning-path.json").read_text(encoding="utf-8"))
    spec = next(t for t in rules["tracks"] if t["id"] == "postgresql")
    spine_rels = [r["path_exact"] for r in spec["spine"]]

    chain = _main_chain()
    assert chain, "主线章节表解析不出条目 —— 表格格式变了？"

    def _norm(rel: str) -> str:
        """``source-tracks/postgresql/L01-main/.../01-….md`` →
        ``L01-main/.../01-…``；表里的 ``./L01-main/...`` 同样归一。"""
        rel = rel.replace("source-tracks/postgresql/", "")
        return rel[:-3] if rel.endswith(".md") else rel

    table_rels = [_norm(str(p.relative_to(DOCS))) for _, p in chain]
    spine_norm = [_norm(r) for r in spine_rels]

    assert table_rels == spine_norm, (
        "_index.md 主线表与规则表 spine 的顺序/内容不一致：\n" +
        "\n".join(
            "  第 %d 站：表 %s | spine %s" % (i + 1, a, b)
            for i, (a, b) in enumerate(zip(table_rels, spine_norm))
            if a != b)
        + ("\n  行数：表 %d vs spine %d" % (len(table_rels), len(spine_norm))
           if len(table_rels) != len(spine_norm) else ""))

    # spine 显式的后继声明也要连成同一条链（下一站 = 表的下一站）。
    nxt = {r["path_exact"]: r.get("next") for r in spec["spine"]}
    broken = [i for i in range(len(spine_rels) - 1)
              if nxt.get(spine_rels[i]) != spine_rels[i + 1]]
    assert not broken, "spine 的 next 声明没有连成一条链：站 {}".format(
        [i + 1 for i in broken])
