"""契约七（站点 IP 骨架）的规格漂移守卫。

规格里的每一个实测数字都是**手写的事实源**——它不该跟着生产代码变，
所以这里从仓库现状**重新算一遍**，再跟规格里的字面值逐条对。

判据是反向的：**仓库变了、规格没改 → 测试红。**

两份事实源各管各的：

- 规格（`publish/spec/08-站点IP骨架.md`）写「现状是什么、目标是多少」；
- 本文件写「怎么从仓库现状把这些数字重新算出来」。

阈值**不从被测代码 import**（`aiv/pipeline/pyv/` 里没有这些常量，
也不该有）——那样守卫就变成自证，永远是绿的。

放在根级 `tests/`，随 `site-guard.yml` 进 CI。
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SPEC = REPO / "publish" / "spec" / "08-站点IP骨架.md"
# 长视频三档的规格（契约八）。它与 SPEC 各自独立，但共享下面两条纪律：
# 契约编号不冲突、引用的仓库路径必须真实存在。
SPEC_LONG_VIDEO = REPO / "publish" / "spec" / "09-长视频三档.md"

# --- 期 → 主母稿的映射 ---------------------------------------------------
#
# 这张表是**手写的事实源**：哪一期的底稿是哪一篇，是选题时定下的事实，
# 不是代码算出来的。出处见 `aiv/选题库.md` 各 EP 段的「选题依据」。
#
# 主母稿 = 该期篇幅最大、承载本期机制的那一篇。
EPISODE_DRAFTS = {
    "pg-parallel-decode": "docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-end-to-end-flow/index.md",
    "csn-total-ordering": "docs/source-tracks/postgresql/L05-access-transam/opengauss-csn-total-ordering/index.md",
    "wal-interleave": "docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-worker-model/index.md",
    "parallel-apply": "docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-ddl-trigger-apply-worker/index.md",
    "structured-ddl": "docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-ddl-dml-ordering/index.md",
    "row-lock": "docs/source-tracks/postgresql/L05-access-transam/postgresql-row-lock-deep-dive/index.md",
}

# 期号标签的固定顺序。规格 §2.1 的表里期号与 slug 同行，
# 测试从那里读映射，这里只固定「哪一行是第几期」。
EP_LABEL_ORDER = ["EP01", "EP02", "EP03", "EP04", "EP05", "EP06"]

# 六期的实测成片时长（秒），来自 `aiv/storyboard_<EP>__nobrand.json`。
# 这里写成字面值而不是从 JSON 读——JSON 是**产物**，规格要对齐的是
# 「已确认的实测值」，产物随时可能被重跑覆盖。
EPISODE_DURATION_S = {
    "pg-parallel-decode": 32.436,
    "csn-total-ordering": 35.316,
    "wal-interleave": 34.596,
    "parallel-apply": 35.424,
    "structured-ddl": 34.128,
    "row-lock": 35.172,
}

# 口播稿的**非空白正文字数**。实测值，与各 `aiv/字幕-*.md` 的元数据一致。
EPISODE_SPOKEN_CHARS = {
    "pg-parallel-decode": 241,
    "csn-total-ordering": 254,
    "wal-interleave": 241,
    "parallel-apply": 244,
    "structured-ddl": 252,
    "row-lock": 256,
}

# 规格里写死的阈值（EV 表）。这些是**独立取值**，
# 一致性由 `test_evidence_threshold_table_matches_the_independent_values` 单独钉住。
EV_SOURCE_PATH_MIN = 6
EV_FUNCTION_REF_MIN = 1
EV_DIAGRAM_MIN = 1
EV_SPEECH_RATE = 7.19

# EV-06 的 p90 是**实测值**：`docs/` 全树字数（去 front matter、去空白）
# 的 90 分位。语料一变就得跟着刷新——口径一个字不改，改的只是被测的语料。
# 刷新历史：23,771 → 24,035（2026-11-26 语料 656 → 661 篇）
#          → 24,509（2026-11-26 目录按学习路径重排，语料 661 → 647 篇）
#          → 24,499（2026-12-01 大模型开发赛道 4 篇成稿，语料 649 → 658 篇）
#          → 24,035（同日赛道扩到 5 阶段 10 篇，语料 658 → 665 篇，
#                    新增的 6 篇都排在 p90 之下，把分布往下拉了）
#          → 23,798（同日赛道扩到 7 阶段 14 篇：新增「开发环境与本地推理」
#                    「应用开发与交付」两个阶段共 4 篇，语料 665 → 671 篇，
#                    新增的 4 篇也都排在 p90 之下）
#          → 23,798（同日赛道扩到 8 阶段 20 篇：新增「多模态与实时交互」阶段
#                    2 篇，L4/L5/L6/L7 各加 1 篇深挖文，语料 671 → 678 篇，
#                    新增的 7 篇也都排在 p90 之下，分布未变）
#          → 24,509（同日 Ceph 赛道补上 L3/L4 两站、四篇长文成稿，语料 678 → 684 篇，
#                    这四篇都排在 p90 之上，把分布顶起来）
#          → 24,509（2026-12-02 加一篇《显卡功能验证》，语料 684 → 685 篇，
#                    新增这 1 篇排在 p90 之下，p90 值未变）
#          → 24,509（同日「大模型开发」赛道 L1 加本地部署专题四篇，语料 685 → 689 篇，
#                    新增这 4 篇都排在 p90 之下，p90 值未变）
#          → 24,035（2026-12-02 新增「DPDK 源码内核」赛道 L1/L2 两阶段共四篇长文，
#                    语料 689 → 701 篇：这四篇都在 2.4 万字以上、排在 p90 之上，
#                    把分位点往下顶了四位；三个目录页太短，抵不上这个位移）
#          → 23,798（同日赛道补上 L3/L4/L5 三阶段五篇，语料 701 → 711 篇：
#                    新增的五篇都在 p90 之下，但**篇数变了分位点也跟着移**
#                    —— p90 下标从 637 挪到 639，落在排序数组里低一格的位置，
#                    实测值因此从 24,035 变成 23,798）
#          → 23,798（2026-12-02 新增「DPDK 源码内核」赛道 L6/L7 与 Ceph 赛道补章，
#                    语料 711 → 718 篇：新增篇目都排在 p90 之下，分位点也没挪出
#                    同一格，实测值未变）
#          → 23,798（2026-12-03 加一篇《MCP 的扩展体系》（llm-dev L5），
#                    语料 718 → 719 篇：新增这 1 篇排在 p90 之下，p90 值未变）
#          → 23,798（同日加一篇《工具地图》（llm-dev L1），语料 719 → 720 篇：
#                    新增这 1 篇排在 p90 之下，p90 值未变）
#          → 23,203（2026-12-03 新增「pgvector 源码内核」赛道五阶段十篇长文，
#                    语料 720 → 733 篇：新增篇目都排在 p90 之下，但**篇数变了
#                    分位点也跟着移**，实测值落到 23,203；
#                    同日补 L5 两篇、2026-12-04 再补 L6 两篇，语料 736 → 739 篇，
#                    p90 仍是 23,203（新增篇目都排在 p90 之下）；
#          → 22,889（2026-12-04 该赛道补上 L7 阶段两篇成稿后语料 742 篇：
#                    新增两篇排在 p90 之下，但**分位点又挪了一格**，
#                    落在排序数组里更低的位置，于是 p90 往下走）；
#          → 22,609（同日新增「nginx 源码内核」赛道八阶段十六篇长文，
#                    语料 736 → 761 篇：新增的十六篇有八篇排在 p90 之下、八篇在其上，
#                    分位点从 685 挪到 684，p90 反而往下挪了一格）；
#          → 25,701（同日新增「Redis 源码内核」赛道八阶段十六篇长文，
#                    语料 761 → 786 篇：这十六篇大半排在 p90 之上，把分布整个顶起来，
#                    分位点从 684 挪到 707）；
#          → 26,326（2026-12-05 PostgreSQL 赛道 27 篇补锚点并按 REL_18_7 重写失真代码块，语料重算
#          p90 随之刷新；此前 2026-12-04 合并两侧语料：PostgreSQL 赛道重排成 20 个阶段
#                    （删 17 篇旧文、补 20 个阶段目录页），并入 nginx / Redis 两条
#                    新赛道，语料 737 → 787 篇：分位点从 663 挪到 708，
#                    实测值落到 25,332）；
#          → 26,734（2026-12-05 「大模型开发」赛道 L2 补一篇《vLLM、PyTorch 与 Ollama：本地推理的三层栈》，
#                    语料 788 → 789 篇：该篇字数排在 p90 之上，篇数变了分位点也跟着移，
#                    实测值落到 26,734）；
#          → 26,326（2026-12-06 「大模型开发」赛道加 L0「岗位地图与能力自测」阶段与一篇长文，
#                    语料 789 → 791 篇：新增一篇长文 + 一个阶段目录页，分位点从 710 挪到 711，
#                    新增两篇都排在原分位点之下，于是 p90 回到 26,326）；
#          → 27,788（2026-12-06 「Linux 源码内核」赛道加 L4「驱动模块与设备模型」与
#                    L5「GPU 驱动专题」两个阶段、七篇长文，语料 791 → 800 篇：
#                    分位点从 711 挪到 720，七篇长文全部排在原分位点之上，
#                    把分布顶起来，实测值落到 27,788）
#          → 27,359（2026-12-06 「算力与系统 · GPU 编程」赛道补 L3/L5/L6 三篇深挖文，
#                    语料 800 → 816 篇，三篇长文与三个阶段目录页全部排在
#                    原分位点之上，把分布顶起来，分位点从 720 挪到 734）
#          → 27,788（2026-12-06 「Linux 源码内核」赛道加 L6「文件与 I/O」阶段，
#                    语料 816 → 821 篇：四篇长文 + 一个阶段目录页，分位点从 734 挪到 738，
#                    四篇长文全部排在原分位点之上，把分布顶起来 —— **这一笔当时漏刷了**，
#                    2026-12-06 补上）
#          → 29,685（2026-12-06 「Linux 源码内核」赛道加 L7「内核工程实践」阶段，
#                    语料 821 → 825 篇：三篇长文 + 一个阶段目录页，分位点从 738 挪到 742，
#                    七篇长文全部排在原分位点之上，把分布顶起来）
#          → 29,797（2026-12-07 「算力与系统 · GPU 编程」赛道补三篇，
#                    语料 838 → 841 篇：三篇长文全部排在原分位点之下，
#                    分位点从 754 挪到 756）
#          → 29,767（2026-12-07 新增「SPDK 源码内核」赛道：6 个阶段、12 篇长文
#                    + 7 个阶段目录页，语料 841 → 860 篇：新增的十九篇全部排在
#                    p90 之下（最长 23,567 字），但篇数变了分位点也跟着移，
#                    分位点从 756 挪到 774，指到的那篇换成
#                    `economic-downturn-deep-dive`）
#          → 29,859（2026-12-08 补齐 c89e475b 的接线：gpu-systems 3 篇、
#                    linux-kernel L10–L13 10 篇、新增 vllm 赛道 12 篇，
#                    另加 11 个阶段目录页，语料 860 → 896 篇：新增文章大多排在
#                    原分位点之下，篇数变了分位点也跟着移，分位点从 774 挪到 806，
#                    指到的那篇换成 `postgresql-logical-replication-tables-lifecycle`）
EV_DRAFT_P90 = 29859

# --- 长视频三档的阈值（契约八 §3.1）--------------------------------------
#
# 同样是**独立取值**：规格里写死，测试重算一遍，两边必须一致。
#
# 口播字数阈值 = 时长阈值 × 语速。语速沿用 EV_SPEECH_RATE——
# 两个规格引用**同一个**语速常数，才不会出现「这里 7.19、那里 7.2」。
TIER_SHORT_MAX_S = 60
TIER_MID_MIN_S = 300
TIER_MID_MAX_S = 600
TIER_FULL_MIN_S = 600

TIER_SHORT_MAX_CHARS = 431      # 60 × 7.19
TIER_MID_MIN_CHARS = 2_157      # 300 × 7.19
TIER_MID_MAX_CHARS = 4_314      # 600 × 7.19
TIER_FULL_MIN_CHARS = 4_314     # 600 × 7.19

# 压缩比上界（母稿散文 ÷ 口播字数）
TIER_SHORT_MAX_RATIO = 100
TIER_MID_MAX_RATIO = 12
TIER_FULL_MAX_RATIO = 1.5

# 规格里引用、但**尚未创建**的路径（本期要新增的）。
# 实施对应 commit 时从这里移除——移除的那一刻就是该模块真的落地了。
PLANNED_PATHS = {
    "publish/publishkit/evidence.py",
    "publish/publishkit/linkcheck.py",
    "publish/tests/test_evidence.py",
    "publish/tests/test_episode_page.py",
    "source/feed.xml",
    "aiv/pipeline/scripts/episode-baseline.py",
    # 契约八（长视频三档）计划新增的路径：
    # 讲稿骨架与三档裁剪、母稿解析、四个通用渲染器。
    "aiv/pipeline/pyv/skeleton.py",
    "aiv/pipeline/pyv/motherdoc.py",
    "aiv/pipeline/pyv/derive.py",
    "aiv/pipeline/pyv/scenes/gen_mermaid.py",
    "aiv/pipeline/pyv/scenes/gen_code.py",
    "aiv/pipeline/pyv/scenes/gen_table.py",
    "aiv/pipeline/pyv/scenes/gen_card.py",
}

# 仓库的顶层目录。只有**顶层目录开头**的 token 才可能被当成仓库路径——
# 否则 `publishkit/episode.py`（模块记法）、`/feed.xml`（站点 URL）、
# `:year/:month/:day/:title/`（permalink 模板）都会被误判。
REPO_TOP_DIRS = {
    "aiv", "automation", "bilibili", "channels", "docs", "douyin",
    "public", "publish", "review", "scripts", "source", "tests",
    "themes", "tools", "toutiao", "weixin",
}

# **生成目录**：`.gitignore` 里的 `/source/`（只放行 `source/all/` 与
# `source/recommended/`）与 `public/`。它们的内容由 `sync-hexo.py` 与
# `hexo generate` 编译出来，**干净检出里不存在**。
#
# 这条守卫若把它们当普通路径要求存在，**在干净检出上必然红**——
# 那不是规格错了，是守卫把构建产物当成了仓库事实。
GENERATED_PREFIXES = ("source/", "public/")

SRC_PATH_RE = re.compile(
    r"(?:docs|src|include|backend)/[A-Za-z0-9_\-/]*\.(?:c|h|cc|cpp|hpp|py|go|rs|java|sql)"
)
FUNC_REF_RE = re.compile(r"`[A-Za-z_][A-Za-z0-9_]*\s*\([^`]*\)`")


# --- 小工具 ---------------------------------------------------------------


def _spec_text() -> str:
    return SPEC.read_text(encoding="utf-8")


def _body_of(path: Path) -> str:
    """读 Markdown 正文，剥掉 front matter。"""
    text = path.read_text(encoding="utf-8", errors="replace")
    return re.sub(r"^---\n[\s\S]*?\n---\n", "", text)


def _dense_chars(text: str) -> int:
    """去掉所有空白后的字符数——规格里「字数」一律指这个。"""
    return len(re.sub(r"\s+", "", text))


def _is_separator(line: str) -> bool:
    if not line.startswith("|"):
        return False
    cells = [c.strip() for c in line.strip().strip("|").split("|")]
    return bool(cells) and all(c and set(c) <= set("-: ") for c in cells)


def _markdown_table(text: str, header_keyword: str) -> list[list[str]]:
    """按表头关键词定位一张 markdown 表，返回逐行单元格的文本。

    只认**真正的表头**（下一行是 `|---|` 分隔行）——否则正文里随便一行
    含有那个关键词也会被当成表头，定位就飘了。
    """
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not line.startswith("|") or header_keyword not in line:
            continue
        if index + 1 >= len(lines) or not _is_separator(lines[index + 1]):
            continue  # 不是表头
        rows: list[list[str]] = []
        for row in lines[index:]:
            if not row.startswith("|"):
                break
            if _is_separator(row):
                continue
            rows.append([c.strip() for c in row.strip().strip("|").split("|")])
        return rows
    raise AssertionError(f"规格里找不到表头含 {header_keyword!r} 的表")


def _row_with(rows: list[list[str]], column: int, needle: str) -> list[str]:
    for row in rows:
        if len(row) > column and needle in row[column]:
            return row
    raise AssertionError(f"表里找不到第 {column} 列含 {needle!r} 的行")


def _number(cell: str) -> float:
    """从单元格里取第一个数字（容忍 `` `32.436` `` 与 `` 337:1 `` 这类写法）。"""
    match = re.search(r"-?\d+(?:\.\d+)?", cell.replace(",", ""))
    assert match, f"单元格里没有数字：{cell!r}"
    return float(match.group(0))


def _slug_of(cell: str) -> str:
    """从单元格里取出反引号包着的 slug。"""
    match = re.search(r"`([^`]+)`", cell)
    assert match, f"单元格里没有反引号 slug：{cell!r}"
    return match.group(1)


def _episode_map() -> dict[str, str]:
    """从规格 §2.1 的表读出「期号 → slug」。

    这张表是规格里唯一同时写着两者的表，读它就不会有第二份真源。
    """
    rows = _markdown_table(_spec_text(), "manifest 里的")
    mapping: dict[str, str] = {}
    for row in rows[1:]:
        mapping[row[0].split()[0]] = _slug_of(row[0])
    return mapping


# --- 契约编号 -------------------------------------------------------------


def test_spec_declares_contract_seven():
    """契约编号不与既有规格冲突。"""
    text = _spec_text()
    assert text.lstrip().startswith("# 契约七："), "规格标题必须是「契约七」"

    # 既有规格各自占用的编号
    assert "契约一：" in (REPO / "publish/spec/00-架构设计.md").read_text(encoding="utf-8")
    assert "契约五：" in (REPO / "publish/spec/06-发布计划与调度.md").read_text(encoding="utf-8")
    assert "契约六：" in (REPO / "publish/spec/07-视频发布契约.md").read_text(encoding="utf-8")

    # 契约七只能出现在这一份规格里
    for path in sorted((REPO / "publish/spec").glob("*.md")):
        if path == SPEC:
            continue
        assert "契约七" not in path.read_text(encoding="utf-8"), (
            f"{path.name} 里也出现了「契约七」，编号冲突"
        )


def test_spec_declares_contract_eight():
    """契约八（长视频三档）的编号不与既有规格冲突。

    与契约七那条守卫互为镜像：两份规格各自占用一个编号，
    且**互不串号**——任何一份规格里都不许出现另一份的编号。
    """
    text = SPEC_LONG_VIDEO.read_text(encoding="utf-8")
    assert text.lstrip().startswith("# 契约八："), "规格标题必须是「契约八」"

    # 契约八只能出现在这一份规格里
    for path in sorted((REPO / "publish/spec").glob("*.md")):
        if path == SPEC_LONG_VIDEO:
            continue
        assert "契约八" not in path.read_text(encoding="utf-8"), (
            f"{path.name} 里也出现了「契约八」，编号冲突"
        )


# --- 长视频三档的阈值与数据 -----------------------------------------------


def _tier_rows() -> list[list[str]]:
    """契约八 §3.1 的三档阈值表。

    定位关键字用「压缩比上限」而不是「档位」——§1.1 的目标表表头也含「档位」，
    用它会定位到那张表，列全是错的。
    """
    return _markdown_table(SPEC_LONG_VIDEO.read_text(encoding="utf-8"), "压缩比上限")


def _prose_chars(path: Path) -> int:
    """母稿的**散文**字数（去空白的字符数）。

    只算被读出来的部分：标题行、代码块内、表格行都不算——
    它们在成片里是**画面**，不是口播。这与契约八 §2.1 的口径一致。
    """
    total = 0
    in_fence = False
    for line in _body_of(path).splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if stripped.startswith("#") or stripped.startswith("|"):
            continue
        total += _dense_chars(stripped)
    return total


def test_tier_threshold_table_matches_the_independent_values():
    """三档的字数阈值必须等于「时长阈值 × 语速」，压缩比上界与独立取值一致。"""
    rows = _tier_rows()
    short = _row_with(rows, 0, "精简版")
    mid = _row_with(rows, 0, "进阶版")
    full = _row_with(rows, 0, "完整版")

    # 时长
    assert f"{TIER_SHORT_MAX_S}" in short[1]
    assert f"{TIER_MID_MIN_S}" in mid[1] and f"{TIER_MID_MAX_S}" in mid[1]
    assert f"{TIER_FULL_MIN_S}" in full[1]

    # 口播字数
    assert f"{TIER_SHORT_MAX_CHARS:,}" in short[2]
    assert f"{TIER_MID_MIN_CHARS:,}" in mid[2]
    assert f"{TIER_MID_MAX_CHARS:,}" in mid[2]
    assert f"{TIER_FULL_MIN_CHARS:,}" in full[2]

    # 压缩比上界
    assert f"{TIER_SHORT_MAX_RATIO}:1" in short[4]
    assert f"{TIER_MID_MAX_RATIO}:1" in mid[4]
    assert f"{TIER_FULL_MAX_RATIO}:1" in full[4]

    # 字数阈值 = 时长 × 语速（这条是推导，不是抄数）
    assert TIER_SHORT_MAX_CHARS == round(TIER_SHORT_MAX_S * EV_SPEECH_RATE)
    assert TIER_MID_MIN_CHARS == round(TIER_MID_MIN_S * EV_SPEECH_RATE)
    assert TIER_MID_MAX_CHARS == round(TIER_MID_MAX_S * EV_SPEECH_RATE)
    assert TIER_FULL_MIN_CHARS == round(TIER_FULL_MIN_S * EV_SPEECH_RATE)


def test_mother_draft_stats_in_the_spec_match_the_recomputed_values():
    """契约八 §2.1 的母稿字数、母稿散文、压缩比必须等于实际重算出来的值。

    规格里的数是人手写的，母稿会变。这条守卫保证：
    母稿改了而规格没改，**它会红**——而不是让一份过期的表继续骗人。
    """
    rows = _markdown_table(SPEC_LONG_VIDEO.read_text(encoding="utf-8"), "视觉段")
    for label, slug in _episode_map().items():
        row = _row_with(rows, 0, label)
        path = REPO / EPISODE_DRAFTS[slug]
        draft_chars = _dense_chars(_body_of(path))
        prose_chars = _prose_chars(path)

        assert _number(row[1]) == draft_chars, (
            f"{label} 的母稿字数对不上：规格 {_number(row[1])}，实测 {draft_chars}"
        )
        assert _number(row[2]) == prose_chars, (
            f"{label} 的母稿散文对不上：规格 {_number(row[2])}，实测 {prose_chars}"
        )
        expected_ratio = round(prose_chars / EPISODE_SPOKEN_CHARS[slug], 1)
        assert _number(row[5]) == pytest.approx(expected_ratio, abs=0.05), (
            f"{label} 的压缩比对不上：规格 {_number(row[5])}，实测 {expected_ratio}"
        )


def test_the_existing_six_episodes_meet_the_short_tier():
    """现有六期就是精简版：字数、时长、压缩比都必须落在精简版区间里。

    这条守住「精简版不需要豁免」这个结论——它不是一句断言，
    是从六期的真实数据算出来的。
    """
    for label, slug in _episode_map().items():
        spoken = EPISODE_SPOKEN_CHARS[slug]
        duration = EPISODE_DURATION_S[slug]
        ratio = _prose_chars(REPO / EPISODE_DRAFTS[slug]) / spoken
        assert spoken <= TIER_SHORT_MAX_CHARS, (
            f"{label} 口播 {spoken} 字，超过精简版上限 {TIER_SHORT_MAX_CHARS}"
        )
        assert duration <= TIER_SHORT_MAX_S, (
            f"{label} 时长 {duration} s，超过精简版上限 {TIER_SHORT_MAX_S}"
        )
        assert ratio <= TIER_SHORT_MAX_RATIO, (
            f"{label} 压缩比 {ratio:.1f}:1，超过精简版上限 {TIER_SHORT_MAX_RATIO}:1"
        )


# --- 路径引用 -------------------------------------------------------------

def _missing_paths(spec_path: Path) -> list[str]:
    """规格里引用了、但仓库里不存在、也没登记为「计划新增」的路径。"""
    text = spec_path.read_text(encoding="utf-8")
    candidates: set[str] = set()

    def _accept(token: str) -> None:
        token = token.strip()
        if not token or "://" in token or " " in token:
            return
        if any(ch in token for ch in "<>*{}…"):
            return  # 占位符或通配
        if token.startswith("/") or token.startswith(":"):
            return  # 站点 URL / permalink 模板
        head = token.split("/", 1)[0]
        if head not in REPO_TOP_DIRS:
            return  # 模块记法（publishkit/episode.py）之类
        if not re.search(r"\.[A-Za-z0-9]+$", token) and not token.endswith("/"):
            return
        candidates.add(token)

    for token in re.findall(r"`([^`\n]+)`", text):
        _accept(token)

    # markdown 链接的目标（相对规格所在目录）
    for target in re.findall(r"\]\(([^)]+)\)", text):
        if "://" in target or target.startswith("#"):
            continue
        resolved = (spec_path.parent / target).resolve()
        try:
            candidates.add(str(resolved.relative_to(REPO)))
        except ValueError:
            continue  # 指向仓库外

    return sorted(
        p for p in candidates
        if p not in PLANNED_PATHS
        and not p.startswith(GENERATED_PREFIXES)
        and not (REPO / p).exists()
    )


@pytest.mark.parametrize("spec_path", [SPEC, SPEC_LONG_VIDEO], ids=["站点IP骨架", "长视频三档"])
def test_referenced_repo_paths_exist(spec_path: Path):
    """规格引用的每个仓库路径都真实存在。

    文档里的**计划新增**路径在 `PLANNED_PATHS` 里显式列出——
    实施对应 commit 时移除，那一刻就是模块真的落地了。
    """
    missing = _missing_paths(spec_path)
    assert not missing, f"{spec_path.name} 引用了不存在的路径：{missing}"


def test_generated_prefixes_are_really_gitignored():
    """`source/` 与 `public/` 确实是生成目录——干净检出里没有它们。

    这条断言把「生成目录」这个前提钉住：哪天有人把 `/source/` 从
    `.gitignore` 里放出来，守卫会提醒重新审视 GENERATED_PREFIXES。
    """
    gitignore = (REPO / ".gitignore").read_text(encoding="utf-8")
    assert "/source/" in gitignore, "/source/ 应当仍在 .gitignore 里"
    assert "public/" in gitignore, "public/ 应当仍在 .gitignore 里"


def _git_tracked_paths() -> set[str]:
    """仓库里**真正跟踪**的文件。

    判断「一个路径是不是仓库里的事实」，看的是 git 跟踪，不是磁盘上有没有：
    `source/` 与 `public/` 整个是 gitignore 的生成目录，本地跑过一次构建
    就有文件——用存在性判断会得到一个与实现无关的假红。
    """
    result = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "-z"],
        capture_output=True,
        text=True,
        check=True,
    )
    return {path for path in result.stdout.split("\0") if path}


def test_planned_paths_are_actually_missing():
    """计划新增的路径现在还不该是**仓库里的事实**。

    哪天它们被提交了，这条测试会红——那是提醒把路径从 `PLANNED_PATHS`
    移走（移除即承认它已经落地），不是失败。

    判据是 **git 跟踪**，不是磁盘上有没有：`source/` 整个是 gitignore 的
    生成目录，本地构建过一次就有文件，用存在性判断会得到假红。
    """
    tracked = _git_tracked_paths()
    already = sorted(p for p in PLANNED_PATHS if p.rstrip("/") in tracked)
    assert not already, (
        f"这些路径已经入库了，请从 PLANNED_PATHS 移除：{already}"
    )


# --- 期号表与仓库现状 -----------------------------------------------------


def test_episode_table_covers_exactly_the_six_contracts():
    """规格 §2.1 的期号表与 `aiv/contracts/` 的集合完全相等。

    不多不少：少一期 = 规格漏了；多一期 = 规格写错了 slug。
    """
    contract_slugs = {
        json.loads(p.read_text(encoding="utf-8"))["episode"]
        for p in sorted((REPO / "aiv/contracts").glob("*.json"))
    }
    assert contract_slugs == set(EPISODE_DRAFTS), "契约集合与期→母稿映射不一致"

    mapping = _episode_map()
    assert set(mapping) == set(EP_LABEL_ORDER), (
        f"规格期号表的期号标签不对：{sorted(mapping)}"
    )
    assert set(mapping.values()) == contract_slugs, (
        f"规格期号表与契约集合不一致："
        f"规格 {sorted(mapping.values())}，契约 {sorted(contract_slugs)}"
    )


def test_manifest_urls_quoted_in_the_spec_match_reality():
    """规格 §2.1 表里抄的 `url` 必须与 `aiv/publish/<EP>.json` 一致。

    这张表记录的是**现状**（链接是死的），所以它必须跟着 manifest 变；
    改动 manifest 而不改规格，就是规格漂移了。
    """
    rows = _markdown_table(_spec_text(), "manifest 里的")
    for row in rows[1:]:
        slug = _slug_of(row[0])
        manifest = json.loads(
            (REPO / "aiv/publish" / f"{slug}.json").read_text(encoding="utf-8")
        )
        assert manifest["url"] in row[1], (
            f"{slug} 的 manifest url 与规格表不一致："
            f"manifest={manifest['url']!r}，规格表={row[1]!r}"
        )


# --- §2.3 深度损耗表 ------------------------------------------------------


def test_depth_baseline_table_matches_reality():
    """规格 §2.3 的母稿字数 / 压缩比 / 图数必须能重算出来。"""
    mapping = _episode_map()
    rows = _markdown_table(_spec_text(), "母稿字数")
    # 表头 + 六期 + 合计行
    assert len(rows) - 1 == len(EPISODE_DRAFTS) + 1, "基线表的行数与六期不符"

    for row in rows[1:]:
        if "合计" in row[0]:
            continue  # 合计行由 test_total_compression_ratio_matches_reality 管
        label = row[0].split()[0]
        slug = mapping[label]
        draft = REPO / EPISODE_DRAFTS[slug]
        assert draft.exists(), f"{slug} 的母稿不存在：{draft}"

        body = _body_of(draft)
        actual_chars = _dense_chars(body)
        assert _number(row[1]) == actual_chars, (
            f"{slug} 母稿字数漂移：规格 {_number(row[1])}，实际 {actual_chars}"
        )

        actual_ratio = actual_chars / EPISODE_SPOKEN_CHARS[slug]
        assert _number(row[3]) == pytest.approx(actual_ratio, abs=1), (
            f"{slug} 压缩比漂移：规格 {_number(row[3])}，实际 {actual_ratio:.0f}"
        )

        actual_diagrams = len(re.findall(r"```mermaid", body))
        assert _number(row[4]) == actual_diagrams, (
            f"{slug} 机制图数漂移：规格 {_number(row[4])}，实际 {actual_diagrams}"
        )


def test_total_compression_ratio_matches_reality():
    """规格 §2.3 合计行的 179:1 必须能重算出来。"""
    rows = _markdown_table(_spec_text(), "母稿字数")
    total_row = _row_with(rows, 0, "合计")

    total_chars = sum(
        _dense_chars(_body_of(REPO / path)) for path in EPISODE_DRAFTS.values()
    )
    total_spoken = sum(EPISODE_SPOKEN_CHARS.values())

    assert _number(total_row[1]) == total_chars, (
        f"母稿合计漂移：规格 {_number(total_row[1])}，实际 {total_chars}"
    )
    assert _number(total_row[2]) == total_spoken, (
        f"口播合计漂移：规格 {_number(total_row[2])}，实际 {total_spoken}"
    )
    assert _number(total_row[3]) == pytest.approx(total_chars / total_spoken, abs=1)


# --- 刷新脚本与规格的一致性 ------------------------------------------------


def _sync_stats_module():
    """加载 ``tools/sync-podcast-spec-stats.py``。

    文件名带连字符，只能按路径导入，不能 ``import sync-podcast-spec-stats``。
    """
    path = REPO / "tools" / "sync-podcast-spec-stats.py"
    spec = importlib.util.spec_from_file_location("sync_podcast_spec_stats", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_sync_stats_script_resolves_the_same_mother_drafts():
    """刷新脚本找的母稿，必须和这里写死的那张表指向同一篇。

    同一件事写了两遍：脚本那份存**搬迁前**的路径，靠迁移表换算成当前位置；
    这里这份存当前位置的字面值。两侧只要有一侧没跟上——比如迁移表的
    前缀形态变了、或者文章又搬了一次——脚本就会去量另一篇文章的字数，
    把规格里的数刷成错的，而且不报错。

    这条守卫盯的是「两处独立表述必须一致」，不是「脚本必须等于某张表」：
    脚本那份的旧路径是它自己的事，这里只需要它算出来的落点是对的。
    """
    module = _sync_stats_module()
    assert set(module.EPISODE_DRAFTS) == set(EPISODE_DRAFTS), (
        "两处母稿映射的期号集合不一致：脚本 %s，规格 %s"
        % (sorted(module.EPISODE_DRAFTS), sorted(EPISODE_DRAFTS))
    )
    for slug, expected in EPISODE_DRAFTS.items():
        actual = module.current_draft_path(slug)
        assert actual == REPO / expected, (
            f"{slug} 的母稿对不上：脚本解析到 {actual}，规格写的是 {expected}")
        assert actual.exists(), f"{slug} 的母稿不存在：{actual}"


def test_sync_stats_script_reports_which_draft_it_could_not_find():
    """找不到母稿时，脚本必须报出是哪一篇，而不是甩一个栈。

    换不出来有两种可能：文章被删了，或者搬迁映射没记这一条。
    报错里只有一句「找不到」的话，排查的人得自己倒推是哪一期。
    """
    module = _sync_stats_module()
    module.EPISODE_DRAFTS = dict(module.EPISODE_DRAFTS)
    module.EPISODE_DRAFTS["not-a-real-episode"] = "L99-nowhere/nope/index.md"
    with pytest.raises(SystemExit) as excinfo:
        module.current_draft_path("not-a-real-episode")
    assert "nope/index.md" in str(excinfo.value)


# --- EV 阈值 --------------------------------------------------------------


def test_evidence_thresholds_are_met_by_the_existing_drafts():
    """EV-01 / EV-02 / EV-04 是**存量达标线**：六期母稿必须全部满足。

    取值来自六期现状的最小值，所以上线时不会把已有资产判红。
    """
    for slug, draft_path in EPISODE_DRAFTS.items():
        body = _body_of(REPO / draft_path)
        sources = len(set(SRC_PATH_RE.findall(body)))
        functions = len(set(FUNC_REF_RE.findall(body)))
        diagrams = len(re.findall(r"```mermaid", body))

        assert sources >= EV_SOURCE_PATH_MIN, (
            f"{slug} 源码路径只有 {sources} 个，低于存量达标线 {EV_SOURCE_PATH_MIN}"
        )
        assert functions >= EV_FUNCTION_REF_MIN, (
            f"{slug} 函数引用只有 {functions} 处，低于存量达标线 {EV_FUNCTION_REF_MIN}"
        )
        assert diagrams >= EV_DIAGRAM_MIN, (
            f"{slug} 机制图只有 {diagrams} 张，低于存量达标线 {EV_DIAGRAM_MIN}"
        )


def test_evidence_threshold_table_matches_the_independent_values():
    """规格 EV 表里写的阈值必须与本文件的独立取值一致。"""
    rows = _markdown_table(_spec_text(), "指标")
    assert _number(_row_with(rows, 0, "EV-01")[2]) == EV_SOURCE_PATH_MIN
    assert _number(_row_with(rows, 0, "EV-02")[2]) == EV_FUNCTION_REF_MIN
    assert _number(_row_with(rows, 0, "EV-04")[2]) == EV_DIAGRAM_MIN


def test_speech_rate_constant_matches_the_six_episodes():
    """EV-05 的语速常数必须等于六期实测均值。

    语速是「口播字数 ÷ 实测时长」的均值，规格里写 7.19 字/秒。
    """
    rates = [
        EPISODE_SPOKEN_CHARS[slug] / EPISODE_DURATION_S[slug]
        for slug in EPISODE_DRAFTS
    ]
    mean_rate = sum(rates) / len(rates)
    assert mean_rate == pytest.approx(EV_SPEECH_RATE, abs=0.01), (
        f"语速漂移：规格 {EV_SPEECH_RATE}，实测 {mean_rate:.4f}"
    )

    rows = _markdown_table(_spec_text(), "指标")
    row = _row_with(rows, 0, "EV-05")
    assert "7.19" in row[3], f"EV-05 的依据栏必须写出语速 7.19，实为：{row[3]!r}"


# --- 六期母稿的期号数据 ----------------------------------------------------

# 六期属于**同一个系列**，期号是全局编号 EP01~EP06。
#
# 为什么不是按季编号：`aiv/选题库.md` 把 EP01~EP05 归第一季「机制族」、
# EP06 起第二季「内核机制」，但**期号头显示的是 EP0X**——它必须与
# 观众在 B站 / 视频号看到的口径一致，而那里用的是全局编号。
# 按季编号会让 EP06 在站上显示成「EP01」，与已发出的内容对不上。
#
# 系列名取规格 §7.1 系列页的口径：「数据库内核机制」。
EPISODE_SERIES = "数据库内核机制"

# 六期母稿 front matter 里写的字幕稿路径。手写字面值。
EPISODE_SUBTITLE = {
    "pg-parallel-decode": "aiv/字幕-并行解码.md",
    "csn-total-ordering": "aiv/字幕-CSN全序.md",
    "wal-interleave": "aiv/字幕-WAL顺序.md",
    "parallel-apply": "aiv/字幕-并行apply.md",
    "structured-ddl": "aiv/字幕-结构化DDL.md",
    "row-lock": "aiv/字幕-行锁.md",
}

# 钩子字数的区间（契约七 §4.3）。上界 65 = 实测最长 61 字 + 4 字余量。
EPISODE_HOOK_MIN = 20
EPISODE_HOOK_MAX = 65


def _episode_fields(path: Path) -> dict:
    """读母稿 front matter 里的期号字段。

    **独立解析**，不 import 契约层：这个文件是规格漂移守卫，它得自己
    从仓库现状把事实读出来。借契约层的解析器会让它变成自证。
    """
    text = path.read_text(encoding="utf-8")
    match = re.match(r"^---\n(.*?)\n---\n", text, re.DOTALL)
    if not match:
        return {}
    fields: dict = {}
    key = None
    for raw in match.group(1).split("\n"):
        if not raw.strip():
            continue
        if raw[:1] in (" ", "\t"):
            stripped = raw.strip()
            if key and stripped.startswith("- "):
                fields.setdefault(key, []).append(stripped[2:].strip().strip('"'))
            continue
        head, sep, tail = raw.partition(":")
        if not sep:
            continue
        key = head.strip()
        value = tail.strip()
        fields[key] = value.strip('"') if value else []
    return fields


def test_the_six_episode_drafts_declare_their_episode_fields():
    """六篇母稿都要写齐 9 个期号字段，且值与事实一致。"""
    for index, slug in enumerate(EPISODE_DRAFTS, start=1):
        fields = _episode_fields(REPO / EPISODE_DRAFTS[slug])

        assert fields.get("episode") == slug, f"{slug} 的 episode 字段写错了"
        assert fields.get("episode_no") == str(index), (
            f"{slug} 的 episode_no 应为 {index}，实为 {fields.get('episode_no')!r}"
        )
        assert fields.get("series") == EPISODE_SERIES
        assert fields.get("episode_subtitle") == EPISODE_SUBTITLE[slug]
        assert float(fields.get("episode_duration_s", "0")) == (
            EPISODE_DURATION_S[slug]
        ), f"{slug} 的时长与实测值不符"
        assert fields.get("episode_license"), f"{slug} 缺出处与许可证"


def test_the_six_episode_numbers_match_the_spec_label_order():
    """期号头显示的 EP0X 必须与规格 §2.1 的期号标签一致。"""
    for index, (slug, label) in enumerate(
        zip(EPISODE_DRAFTS, EP_LABEL_ORDER), start=1
    ):
        fields = _episode_fields(REPO / EPISODE_DRAFTS[slug])
        assert fields.get("episode_no") == str(index)
        assert label == "EP{:02d}".format(index)


def test_the_six_episodes_share_one_series_with_consecutive_numbers():
    """一个系列，期号 1~6 连续——跳号会被观众当成「那期不见了」。"""
    numbers = []
    for slug in EPISODE_DRAFTS:
        fields = _episode_fields(REPO / EPISODE_DRAFTS[slug])
        assert fields.get("series") == EPISODE_SERIES
        numbers.append(int(fields.get("episode_no", "0")))
    assert sorted(numbers) == [1, 2, 3, 4, 5, 6]


def test_the_six_episode_hooks_appear_in_their_subtitle_drafts():
    """钩子必须**出现在该期口播稿里**——防止钩子与片子对不上。"""
    for slug in EPISODE_DRAFTS:
        fields = _episode_fields(REPO / EPISODE_DRAFTS[slug])
        hook = fields.get("episode_hook", "")
        subtitle = (REPO / fields.get("episode_subtitle", "")).read_text(
            encoding="utf-8"
        )
        assert hook and hook in subtitle, (
            f"{slug} 的钩子没出现在 {fields.get('episode_subtitle')} 里"
        )


def test_the_six_episode_hooks_fit_the_word_count_range():
    """钩子字数落在契约七 §4.3 的区间里。"""
    for slug in EPISODE_DRAFTS:
        fields = _episode_fields(REPO / EPISODE_DRAFTS[slug])
        hook = fields.get("episode_hook", "")
        assert EPISODE_HOOK_MIN <= len(hook) <= EPISODE_HOOK_MAX, (
            f"{slug} 的钩子 {len(hook)} 字，超出 {EPISODE_HOOK_MIN}~{EPISODE_HOOK_MAX}"
        )


def test_the_six_episode_source_lists_cover_every_path_in_the_draft():
    """母稿正文里出现的每条源码路径都要在 ``episode_sources`` 里。

    清单是从正文里挑出来的，**漏一条**就等于期号页少给读者一条线索。
    """
    for slug in EPISODE_DRAFTS:
        fields = _episode_fields(REPO / EPISODE_DRAFTS[slug])
        listed = set(fields.get("episode_sources", []))
        in_body = set(SRC_PATH_RE.findall(_body_of(REPO / EPISODE_DRAFTS[slug])))
        missing = in_body - listed
        assert not missing, f"{slug} 的源码清单漏了 {sorted(missing)}"


def test_the_six_episode_source_lists_meet_the_ev01_floor():
    """EV-01 是**存量达标线**：六期母稿的源码清单全部满足。"""
    for slug in EPISODE_DRAFTS:
        fields = _episode_fields(REPO / EPISODE_DRAFTS[slug])
        assert len(fields.get("episode_sources", [])) >= EV_SOURCE_PATH_MIN, (
            f"{slug} 的源码路径只有 {len(fields.get('episode_sources', []))} 条，"
            f"低于存量达标线 {EV_SOURCE_PATH_MIN}"
        )


def test_the_six_episode_repro_lists_are_not_empty():
    """每期至少给出一条**可复制**的命令。

    EV-03 对现有六期是豁免的（它们是 35 秒档），但「一条都没有」意味着
    期号页的「源码与复现」区块是空的——那不是深度，是空话。
    """
    for slug in EPISODE_DRAFTS:
        fields = _episode_fields(REPO / EPISODE_DRAFTS[slug])
        commands = fields.get("episode_repro", [])
        assert len(commands) >= 1, f"{slug} 没有可复制的命令"
        for command in commands:
            assert command.strip(), f"{slug} 有空的命令条目"
            assert not command.startswith("--"), (
                f"{slug} 的命令条目不该以注释开头：{command!r}"
            )


def _tracked_docs_md() -> list[Path]:
    """`docs/` 下**已入库**的 Markdown 文件。

    为什么不用 `rglob("*.md")`：本仓库是几个会话共用的工作区，
    别人的新稿会先以未跟踪文件的形式躺在 `docs/` 里 —— 那不是**已发布**的语料。
    EV-06 的 p90 是规格里的一个手写事实源，它描述的是**站点真正发出去的**分布；
    拿工作区里别人还没提交的稿子去量，测出来的数就既不属于任何一个 commit，
    也没法在干净检出上复现（`agent.md` §4 硬规矩第 10 条：每个 commit 自包含）。

    所以这里按 `git ls-files` 取**索引里已登记**的路径 ——
    索引里有什么，语料里就有什么，与工作区里还飘着谁的草稿无关。
    """
    out = subprocess.run(
        ["git", "ls-files", "-z", "--", "docs/"],
        cwd=REPO, capture_output=True, check=True,
    )
    names = [n for n in out.stdout.decode("utf-8").split("\0") if n.endswith(".md")]
    return [REPO / n for n in names]


def test_draft_p90_constant_matches_the_docs_distribution():
    """EV-06 的 p90 必须等于 `docs/` 已入库语料字数的实际 p90。"""
    lengths = sorted(
        _dense_chars(_body_of(path))
        for path in _tracked_docs_md()
    )
    assert len(lengths) > 100, "docs/ 语料异常少，分布不可信"
    p90 = lengths[int(len(lengths) * 0.9)]
    assert p90 == EV_DRAFT_P90, (
        f"p90 漂移：规格 {EV_DRAFT_P90}，实测 {p90}（共 {len(lengths)} 篇）"
    )

    rows = _markdown_table(_spec_text(), "指标")
    row = _row_with(rows, 0, "EV-06")
    assert f"{EV_DRAFT_P90:,}" in row[3], (
        f"EV-06 的依据栏必须写出 {EV_DRAFT_P90:,}，实为：{row[3]!r}")


# --- 平台矩阵 -------------------------------------------------------------


def test_platform_capabilities_referenced_in_the_matrix_exist():
    """§9 平台形态矩阵里点名的平台，都必须有能力声明。"""
    rows = _markdown_table(_spec_text(), "时长")
    platform_names = {"B站", "视频号", "抖音", "头条号", "公众号", "YouTube"}
    mentioned = set()
    for row in rows[1:]:
        for column in (0, 3):  # 形态列 + 落点列
            if len(row) > column:
                for name in platform_names:
                    if name in row[column]:
                        mentioned.add(name)

    assert {"B站", "视频号", "抖音", "头条号"} <= mentioned, (
        f"矩阵里应当点到四个已接平台，实际点到：{sorted(mentioned)}"
    )

    for capability in ("bilibili", "channels", "douyin", "toutiao"):
        assert (REPO / "publish/capabilities" / f"{capability}.toml").exists(), (
            f"能力声明缺失：{capability}.toml"
        )


def test_spec_marks_youtube_as_not_yet_supported():
    """YouTube 没有能力声明，规格里必须把它标成未接入，不能当成已有渠道。"""
    assert not (REPO / "publish/capabilities/youtube.toml").exists(), (
        "若已接入 YouTube，请先更新本守卫与规格的矩阵"
    )
    text = _spec_text()
    assert "YouTube 接入" in text, "非目标里应当列出「YouTube 接入」"
