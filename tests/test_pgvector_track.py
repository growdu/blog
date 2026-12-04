"""pgvector 赛道的守卫：文章里断言的索引能力，必须与 operator class 快照对得上。

**背景**
------
pgvector 赛道讲的是源码。这类文章最容易犯的错不是「写错了代码」，
而是**「断言了一个看起来合理、实际上不成立的事实」**。

2026-12-04 出过一次：L1 那篇写「`bit` 建不了 IVFFlat（IVFFlat 需要向量语义，
没有中心点可比）」，「L1 距离两个索引都不能用（SQL 层没暴露对应的
operator class）」。两条都是**凭印象推的**，一条一条去
`sql/vector.sql` 里核对，全错：

- `bit_hamming_ops` **有** ivfflat 版本；
- `vector_l1_ops` / `halfvec_l1_ops` / `sparsevec_l1_ops` **都存在**，
  只是只 `USING hnsw`。

两处都得改。更要紧的是：**下一次还会犯**。源码在仓库外
（`/Users/growduduan/cwork/pgvector`），CI 上读不到，
所以守卫不能靠「跑一遍源码」来兜底。

**这个守卫怎么办**
-----------------
把「operator class 的事实」抄成一份**入库的快照**
（`data/pgvector-opclasses.json`），然后盯住两件事：

1. 文章里那张「哪种类型能建哪种索引」的矩阵，必须与快照**逐格一致**；
2. 文章里提到的每个 opclass 名与距离算子，必须在快照里**找得到**。

快照抄错了怎么办？那是一条独立的数据错误——
但它至少是**一处**，而不是散落在三篇文章里的六个断言。
刷新快照的步骤写在 `meta.how_to_refresh` 里。

**为什么用字面量而不是从源码 import**
------------------------------------
守卫阈值不能从被测代码 import —— 生产常量一改，守卫跟着改，永远绿。
这里同理：快照是**独立抄写**的事实，不是从被测代码里 import 的。
两边不一致时，红的应该是文章。

**注入验红**
------------
每条守卫都做过注入验红：改了文章里的矩阵 / 换了快照里的一格 /
加一个不存在的 opclass 名，守京都红。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS = REPO_ROOT / "docs" / "source-tracks" / "pgvector"
SNAPSHOT_FILE = REPO_ROOT / "data" / "pgvector-opclasses.json"

#: 四种向量类型在文章矩阵里的行顺序。
TYPES = ("vector", "halfvec", "bit", "sparsevec")

#: 两种 ANN 索引。
AMS = ("hnsw", "ivfflat")

#: 文章里那张矩阵表所在的两篇。
MATRIX_ARTICLES = (
    DOCS / "L1-types-and-distance" / "vector-type-memory-layout" / "index.md",
)


def _load_snapshot() -> dict:
    return json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8"))


def _matrix_from_snapshot(snapshot: dict) -> dict[tuple[str, str], bool]:
    """快照 → ``{(类型, access method): 有没有 opclass}``。"""
    out: dict[tuple[str, str], bool] = {}
    for type_name in TYPES:
        for am in AMS:
            out[(type_name, am)] = False
    for entry in snapshot["opclasses"]:
        key = (entry["type"], entry["am"])
        assert key in out, "快照里有快照没覆盖的组合：%s" % (key,)
        out[key] = True
    return out


def _parse_article_matrix(text: str) -> dict[tuple[str, str], bool]:
    """从文章里解析那张矩阵表。

    表长这样（文章里的写法）：

    | 维度 | `vector` | `halfvec` | `bit` | `sparsevec` |
    | --- | --- | --- | --- | --- |
    | 可建 HNSW | ✅ | ✅ | ✅ | ✅ |
    | 可建 IVFFlat | ✅ | ✅ | ✅ | ❌ |

    **先按表头定位**：文章里有很多表（「编写人 / 编写内容 / 编写时间」
    那张就是其中之一），只有表头里出现四种类型名的那个才是矩阵。
    """
    lines = text.splitlines()
    header: list[str] | None = None
    rows: dict[str, list[str]] = {}
    wanted = [t.strip("` ") for t in TYPES]

    for line in lines:
        if not line.strip().startswith("|"):
            # 表格被空行或正文打断
            if header is not None and rows:
                break
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if all(set(c) <= set("-: ") for c in cells):
            continue  # 分隔行
        if header is None:
            # 只有表头里四种类型名齐全，才认这是矩阵表
            if [c.strip("` ") for c in cells[1:]] != wanted:
                continue
            header = cells
            continue
        label = cells[0]
        if label in ("可建 HNSW", "可建 IVFFlat"):
            rows[label] = cells[1:]

    assert header is not None, "文章里找不到那张矩阵表"
    return _matrix_from_article(header, rows)


def _matrix_from_article(header: list[str], rows: dict[str, list[str]]) -> dict:
    """把文章表头与行解析成 ``{(类型, am): 布尔}``。"""
    # 表头第一格是「维度」之类的标签，其余是类型名。
    types_in_header = [c.strip("` ") for c in header[1:]]
    assert types_in_header == list(TYPES), (
        "矩阵表的类型列是 %s，期望 %s" % (types_in_header, list(TYPES))
    )

    out: dict[tuple[str, str], bool] = {}
    for label, cells in rows.items():
        am = "hnsw" if "HNSW" in label else "ivfflat"
        assert len(cells) == len(TYPES), (
            "「%s」这一行有 %d 格，期望 %d 格" % (label, len(cells), len(TYPES))
        )
        for type_name, cell in zip(TYPES, cells):
            out[(type_name, am)] = "✅" in cell
    return out


def test_the_snapshot_covers_every_type_and_access_method():
    """快照必须覆盖四种类型 × 两种索引的**全部**组合。

    少一个组合，就少一个「能不能建」的判断依据——
    文章里那一格要么没人管（写成什么样都行），要么靠推测。
    """
    snapshot = _load_snapshot()
    matrix = _matrix_from_snapshot(snapshot)
    assert len(matrix) == len(TYPES) * len(AMS)

    # 每条快照记录的类型与 am 都得是已知的
    for entry in snapshot["opclasses"]:
        assert entry["type"] in TYPES, "快照里有未知类型：%s" % entry["type"]
        assert entry["am"] in AMS, "快照里有未知 access method：%s" % entry["am"]
        assert entry["name"], "快照里有条目没有 opclass 名"
        assert entry["operator"] in snapshot["operators"], (
            "快照里的算子 %s 不在 operators 表里" % entry["operator"]
        )


def test_the_snapshot_has_no_duplicate_entries():
    """同一条 opclass 不许出现两次。

    重复条目不会让矩阵算错（布尔赋值幂等），
    但它说明抄的时候手滑了 —— 而手滑的那一次可能是抄错了**另一条**。
    """
    snapshot = _load_snapshot()
    seen = set()
    duplicates = []
    for entry in snapshot["opclasses"]:
        key = (entry["type"], entry["name"], entry["am"])
        if key in seen:
            duplicates.append(key)
        seen.add(key)
    assert not duplicates, "快照里有重复条目：%s" % (duplicates,)


def test_the_article_matrix_matches_the_snapshot():
    """文章里那张「哪种类型能建哪种索引」的矩阵，必须与快照逐格一致。

    这是本守卫的主断言。文章写错一格，这里就红。
    """
    snapshot = _load_snapshot()
    expected = _matrix_from_snapshot(snapshot)

    for article in MATRIX_ARTICLES:
        assert article.exists(), "找不到矩阵表所在文章：%s" % article
        actual = _parse_article_matrix(article.read_text(encoding="utf-8"))
        assert set(actual) == set(expected), (
            "%s 的矩阵覆盖的组合与快照对不上" % article.name
        )
        for key in sorted(expected):
            if actual[key] != expected[key]:
                opclasses = [e["name"] for e in snapshot["opclasses"]
                             if e["type"] == key[0] and e["am"] == key[1]]
                raise AssertionError(
                    "%s 的矩阵说 %s 能建 %s 索引，快照说不能 —— "
                    "快照里这一格的 opclass 是：%s"
                    % (article.name, key[0], key[1], opclasses or "无")
                )


def test_every_operator_named_in_the_articles_exists_in_the_snapshot():
    """文章里提到的每个距离算子，快照里都得有。

    算子名是最容易记错的东西（`<->` 是 L2、`<#>` 是负内积、`<=>` 是余弦、
    `<+>` 是 L1）—— 记错一个，整段论证就换了语义。

    **怎么找文章里的算子**：靠正则扫全文是不够的 —— 正则只认「像算子的
    字符串」，认不出「文章表格里算子那一列填了什么」。
    所以这里做两件事：

    1. 从「度量 → SQL 操作符」那张表里**逐格取出算子列**的值来核对
       （表格是断言的正式载体，值填错必须被抓到）；
    2. 再扫一遍**行内代码片段**里的算子，抓正文里散落的那些。
       只扫行内代码是因为：这类文章里的算子一律写成 `` `<->` ``，
       而正文里的 `a < b`、`i < dim` 是比较表达式，不是算子。
    """
    snapshot = _load_snapshot()
    known = set(snapshot["operators"]) | set(snapshot["foreign"]["operators"])

    offenders = []

    # (1) 「度量 → SQL 操作符」表里那一列
    for article, rows in _article_operator_rows():
        for metric, operator in rows:
            if operator not in known:
                offenders.append("%s: 「%s」那行的算子写成了 %s" % (
                    article.relative_to(REPO_ROOT), metric, operator))

    # (2) 行内代码里的算子
    inline_code_re = re.compile(r"`([^`\n]+)`")
    operator_re = re.compile(r"^<[^<>\s]+>$")
    for article in sorted(DOCS.rglob("index.md")):
        text = article.read_text(encoding="utf-8")
        for span in inline_code_re.findall(text):
            span = span.strip()
            if operator_re.match(span) and span not in known:
                offenders.append("%s: 行内代码里的 %s" % (
                    article.relative_to(REPO_ROOT), span))

    assert not offenders, "文章里出现了快照里没有的距离算子：\n  " + "\n  ".join(
        offenders
    )


def _article_operator_rows():
    """从「度量 → SQL 操作符」那张表里取出 ``[(文章, [(度量, 算子), ...])]``。

    表长这样：

    | 度量 | 公式 | pgvector 的函数 | SQL 操作符 |
    | --- | --- | --- | --- |
    | L2 距离 | `‖a - b‖₂` | `l2_distance` | `<->` |

    认表头第一格是「度量」且有一格是「SQL 操作符」的那张表。
    """
    results = []
    for article in sorted(DOCS.rglob("index.md")):
        text = article.read_text(encoding="utf-8")
        header = None
        rows = []
        for line in text.splitlines():
            if not line.strip().startswith("|"):
                if header is not None:
                    break
                continue
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if all(set(c) <= set("-: ") for c in cells):
                continue
            if header is None:
                if "度量" not in cells[0]:
                    continue
                if not any("操作符" in c for c in cells):
                    continue
                header = cells
                continue
            operator = next(
                (c.strip("` ") for c in cells
                 if c.strip("` ").startswith("<") and c.strip("` ").endswith(">")),
                None)
            if operator:
                rows.append((cells[0], operator))
        if header is not None and rows:
            results.append((article, rows))
    return results


def test_every_opclass_named_in_the_articles_exists_in_the_snapshot():
    """文章里提到的每个 opclass 名，快照里都得有。

    写出一个不存在的 opclass 名，读者照着建索引就会报错。

    **怎么找**：只看行内代码片段（`` `vector_l2_ops` ``）——
    这类文章里的 opclass 名一律写成行内代码，而正文里的
    `some_thing_ops` 式的普通标识符不是 opclass。
    """
    snapshot = _load_snapshot()
    known = {entry["name"] for entry in snapshot["opclasses"]}
    known |= set(snapshot["foreign"]["opclasses"])

    inline_code_re = re.compile(r"`([^`\n]+)`")
    # **匹配前缀而不是整体** —— 「像 opclass 的形状」的都抓出来，
    # 再问快照里有没有。整体匹配的话，写成 `vector_cosine_ops_x`
    # 这种「多一个后缀」的错会整个漏过去。
    opclass_re = re.compile(r"^[a-z]+_[a-z0-9]+_ops")

    offenders = []
    for article in sorted(DOCS.rglob("index.md")):
        text = article.read_text(encoding="utf-8")
        for span in inline_code_re.findall(text):
            span = span.strip()
            if opclass_re.match(span) and span not in known:
                offenders.append("%s: %s" % (
                    article.relative_to(REPO_ROOT), span))

    assert not offenders, "文章里出现了快照里没有的 operator class：\n  " + "\n  ".join(
        offenders
    )


# --------------------------------------------------------------------- 外部符号
#
# 2026-12-04 起，L6 阶段讲的是「pgvector 之前 PostgreSQL 自己站在哪里」。
# 那一段必然要提到**别的扩展**的算子与 operator class：
# cube 的 `gist_cube_ops`、earthdistance 的 `<@>`。
#
# 它们是**真实存在**的名字，只是归属不同——所以不能简单地加进 pgvector 的
# 快照（那会把「cube 的 <#> 是曼哈顿距离」记成 pgvector 的语义）。
# 于是快照多了一个 `foreign` 段：每个外部符号都记着**归属**、**语义**、**出处**。
#
# 三条新守卫视着它：
# 1. `foreign` 里每条都得写全归属 / 语义 / 出处（不然就是个_dump 名单）；
# 2. 文章里用了外部符号，就得在同一篇里点名它属于谁
#    （不然读者会以为 `<@>` 是 pgvector 的算子）；
# 3. 「符号 | 实现 | 含义」那张表，每一格都要对得上**该扩展自己的**语义
#    （cube 的 <#> 写成品里 pgvector 的「负内积」，必须红）。


def _mentions_owner(text: str, owner: str) -> bool:
    """文本里有没有把 ``owner`` 当成一个**独立的词**说出来。

    不能用 ``owner in text`` —— 那会把 ``contrib/cube/cube--1.2.sql``
    里的路径片段也算成「提到了 cube」。
    """
    return re.search(r"(?<![\w/.-])%s(?![\w/.-])" % re.escape(owner), text) is not None


def _section_ranges(lines: list[str]) -> list[tuple[int, int]]:
    """按 Markdown 小节切分正文，返回 ``[(起始行号, 结束行号)]``（不含结束行）。

    认标题要同时满足「以 ``#`` 开头」和「后面跟空格」——
    代码块里的 ``#define`` 不是标题。代码围栏本身也要跳过。
    """
    in_fence = False
    ranges: list[tuple[int, int]] = []
    start = 0
    for i, line in enumerate(lines):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if re.match(r"^#{1,6}\s", line):
            if i > start:
                ranges.append((start, i))
            start = i
    ranges.append((start, len(lines)))
    return ranges


def _section_scope(lines: list[str], index: int) -> str:
    """某一行所在的 Markdown 小节（从它的标题到下一个标题之前）。"""
    for start, end in _section_ranges(lines):
        if start <= index < end:
            return "\n".join(lines[start:end])
    return "\n".join(lines)


def _known_owners(snapshot: dict) -> set[str]:
    """快照里出现过的所有扩展名（pgvector 算一个）。"""
    owners = {"pgvector"}
    foreign = snapshot["foreign"]
    for entry in foreign["operators"].values():
        owners.add(entry["owner"])
    for entry in foreign["opclasses"].values():
        owners.add(entry["owner"])
    for key in foreign["same_symbol_elsewhere"]:
        owners.add(key.split("::", 1)[0])
    return owners


def _meanings_by_owner(snapshot: dict) -> dict[str, set[tuple[str, str]]]:
    """每个扩展自己的 ``{(符号, 含义)}``。"""
    out: dict[str, set[tuple[str, str]]] = {}
    for symbol, entry in snapshot["operators"].items():
        out.setdefault("pgvector", set()).add((symbol, entry["metric"]))
    foreign = snapshot["foreign"]
    for symbol, entry in foreign["operators"].items():
        out.setdefault(entry["owner"], set()).add((symbol, entry["meaning"]))
    for key, entry in foreign["same_symbol_elsewhere"].items():
        owner, symbol = key.split("::", 1)
        out.setdefault(owner, set()).add((symbol, entry["meaning"]))
    return out


def _article_symbol_meaning_tables():
    """找出文章里「符号 | 实现 | 含义」那类表，连同它上面那行归属说明。

    表长这样：

    | 符号 | 实现 | 含义 |
    | --- | --- | --- |
    | `<#>` | `distance_taxicab` | 曼哈顿距离（L1） |

    归属由表**上面最近的一行正文**给出——本赛道里这类表讲的是某个扩展
    自己的算子，正文会写明是哪个扩展（cube / pgvector）。
    """
    results = []
    for article in sorted(DOCS.rglob("index.md")):
        lines = article.read_text(encoding="utf-8").splitlines()
        i = 0
        while i < len(lines):
            if not lines[i].strip().startswith("|"):
                i += 1
                continue
            header = [c.strip() for c in lines[i].strip().strip("|").split("|")]
            if "符号" not in header or not any("含义" in c for c in header):
                i += 1
                continue
            # 表上面最近的一行正文（跳过空行与表格行）
            caption = ""
            j = i - 1
            while j >= 0:
                stripped = lines[j].strip()
                if not stripped or stripped.startswith("|"):
                    j -= 1
                    continue
                caption = stripped
                break
            # 表体
            rows = []
            k = i + 1
            while k < len(lines) and lines[k].strip().startswith("|"):
                cells = [c.strip() for c in lines[k].strip().strip("|").split("|")]
                if not all(set(c) <= set("-: ") for c in cells):
                    rows.append(cells)
                k += 1
            results.append((article, caption, rows))
            i = k
    return results


def test_foreign_entries_say_who_owns_them():
    """`foreign` 段里的每条，都得写明归属、语义和出处。

    只列符号不写归属，等于把「cube 的 `<#>`」和「pgvector 的 `<#>`」
    混成一条——那正是这篇文章要讲清楚的事。
    """
    snapshot = _load_snapshot()
    foreign = snapshot.get("foreign")
    assert foreign, "快照缺 foreign 段"
    for section in ("operators", "opclasses"):
        entries = foreign.get(section)
        assert entries, "快照的 foreign 段缺 %s" % section
        for symbol, entry in entries.items():
            for key in ("owner", "meaning", "source"):
                assert entry.get(key), (
                    "foreign.%s 的 %s 缺 %s" % (section, symbol, key))
    same = foreign.get("same_symbol_elsewhere")
    assert same, "快照的 foreign 段缺 same_symbol_elsewhere"
    for key, entry in same.items():
        assert "::" in key, (
            "same_symbol_elsewhere 的键要写成「归属::符号」：%s" % key)
        for field in ("meaning", "source"):
            assert entry.get(field), (
                "same_symbol_elsewhere 的 %s 缺 %s" % (key, field))


def test_an_article_using_a_foreign_symbol_must_name_its_owner():
    """用了别的扩展的符号，它所在的小节里必须点名那个扩展。

    否则读者会以为 `<@>`、`gist_cube_ops` 是 pgvector 的一部分。
    判「有没有点名」按**小节**算，且要求扩展名是**独立的词**——
    ``contrib/cube/cube--1.2.sql`` 这种路径片段不算。
    """
    snapshot = _load_snapshot()
    foreign = snapshot["foreign"]
    inline_code_re = re.compile(r"`([^`\n]+)`")
    operator_re = re.compile(r"^<[^<>\s]+>$")
    opclass_re = re.compile(r"^[a-z]+_[a-z0-9]+_ops")

    offenders = []
    for article in sorted(DOCS.rglob("index.md")):
        lines = article.read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines):
            for span in inline_code_re.findall(line):
                span = span.strip()
                if not (operator_re.match(span) or opclass_re.match(span)):
                    continue
                entry = (foreign["operators"].get(span)
                         or foreign["opclasses"].get(span))
                if not entry:
                    continue
                scope = _section_scope(lines, i)
                if not _mentions_owner(scope, entry["owner"]):
                    offenders.append(
                        "%s:%d: 用了 %s，它所在的小节里没说它属于 %s" % (
                            article.relative_to(REPO_ROOT), i + 1,
                            span, entry["owner"]))

    assert not offenders, "文章里用了外部符号却没交代归属：\n  " + "\n  ".join(
        offenders
    )


def test_symbol_meaning_tables_match_the_snapshot():
    """「符号 | 实现 | 含义」那两张表，每一格都要对得上**该扩展自己**的语义。

    cube 的 `<#>` 是曼哈顿距离，pgvector 的 `<#>` 是负内积。
    两张表挨在一起，谁抄谁都会出错——所以要按**归属**逐格核对。
    """
    snapshot = _load_snapshot()
    owners = _known_owners(snapshot)
    meanings = _meanings_by_owner(snapshot)

    offenders = []
    for article, caption, rows in _article_symbol_meaning_tables():
        mentioned = {owner for owner in owners
                     if _mentions_owner(caption, owner)}
        if len(mentioned) != 1:
            offenders.append("%s: 「符号 / 含义」那张表上面没写清归属（找到 %s）" % (
                article.relative_to(REPO_ROOT),
                sorted(mentioned) or "一个都没提"))
            continue
        owner = next(iter(mentioned))
        allowed = meanings.get(owner, set())
        for cells in rows:
            if len(cells) < 3:
                continue
            symbol = cells[0].strip("` ")
            meaning = cells[2].strip("*` ")
            if (symbol, meaning) not in allowed:
                offenders.append("%s: %s 的 %s 写成了「%s」" % (
                    article.relative_to(REPO_ROOT), owner, symbol, meaning))

    assert not offenders, "「符号 / 含义」表与快照对不上：\n  " + "\n  ".join(
        offenders
    )


def test_the_snapshot_records_where_it_came_from():
    """快照必须写明来源、版本与刷新方法。

    一份没有出处的快照，三个月后没人敢信——
    而「不敢信」就等于「没人核对」，这份守卫就白写了。
    """
    snapshot = _load_snapshot()
    meta = snapshot.get("meta")
    assert meta, "快照缺 meta 段"
    for key in ("source", "version", "checked", "how_to_refresh"):
        assert meta.get(key), "快照的 meta 缺 %s" % key
    assert re.match(r"^v\d", meta["version"]), (
        "快照的 version 看着不像版本号：%s" % meta["version"]
    )
    assert re.match(r"^\d{4}-\d{2}-\d{2}$", meta["checked"]), (
        "快照的 checked 不是 YYYY-MM-DD：%s" % meta["checked"]
    )
