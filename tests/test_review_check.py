"""单元 + 集成测试：审校信号检查器 tools/review-check.py。

为什么要测这个工具
----------------
它替人做「AI 味信号、证据密度、章节结构」这类机械检查。如果它算错，
审校记录就会把错误的位置写进正文修改建议——比没有工具更糟。

两类测试：
* 单元：解析与身份推导，给最小输入；
* 集成：真的跑一遍 CLI，检查它能吃下真实文章目录。
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOL = REPO_ROOT / "tools" / "review-check.py"


def run_tool(*args):
    """跑一次审校检查器。

    **解码必须显式。** ``text=True`` 按 ``locale.getpreferredencoding()``
    解码（中文 Windows 是 cp936），而子进程输出的是 UTF-8——两边对不上，
    UnicodeDecodeError 就发生在读取线程里，``stdout`` 变成 None，
    失败时连报错内容都读不到。
    """
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    return subprocess.run(
        [sys.executable, str(TOOL), *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        cwd=REPO_ROOT,
        env=env,
    )


def load_tool():
    """Import review-check.py as a module (it is a script, not a package)."""
    spec = importlib.util.spec_from_file_location("review_check", TOOL)
    module = importlib.util.module_from_spec(spec)
    sys.modules["review_check"] = module
    spec.loader.exec_module(module)
    return module


def make_doc(tmp_path: Path, text: str):
    module = load_tool()
    path = tmp_path / "index.md"
    path.write_text(text, encoding="utf-8")
    return module.load_doc(path)


def test_derive_identity_from_page_bundle(tmp_path):
    module = load_tool()
    path = tmp_path / "database" / "postgresql-mvcc" / "index.md"
    path.parent.mkdir(parents=True)
    path.write_text("# t\n", encoding="utf-8")
    pillar, slug = module.derive_identity(path, tmp_path)
    assert slug == "postgresql-mvcc"
    assert pillar == "database"


def test_derive_identity_from_single_file(tmp_path):
    module = load_tool()
    path = tmp_path / "database" / "pg-dont-do-this.md"
    path.parent.mkdir(parents=True)
    path.write_text("# t\n", encoding="utf-8")
    pillar, slug = module.derive_identity(path, tmp_path)
    assert (pillar, slug) == ("database", "pg-dont-do-this")


def test_derive_identity_keeps_nested_path(tmp_path):
    module = load_tool()
    path = tmp_path / "db" / "postgresql" / "xxx.md"
    path.parent.mkdir(parents=True)
    path.write_text("# t\n", encoding="utf-8")
    pillar, slug = module.derive_identity(path, tmp_path)
    assert (pillar, slug) == ("db", "postgresql/xxx")


def test_parse_blocks_splits_heading_paragraph_and_code():
    module = load_tool()
    lines = [
        "# 标题",
        "",
        "第一段。",
        "",
        "```sql",
        "SELECT 1;",
        "```",
        "",
        "## 二级标题",
        "",
        "第二段。",
    ]
    blocks = module.parse_blocks(lines)
    kinds = [b.kind for b in blocks]
    assert kinds == ["heading", "paragraph", "code", "heading", "paragraph"]
    assert blocks[0].level == 1
    assert blocks[3].level == 2
    assert blocks[2].text.strip() == "SELECT 1;"


def test_parse_blocks_detects_table_and_list():
    module = load_tool()
    lines = [
        "| a | b |",
        "| --- | --- |",
        "",
        "- 第一项",
        "- 第二项",
    ]
    blocks = module.parse_blocks(lines)
    assert [b.kind for b in blocks] == ["table", "list"]


def test_parse_blocks_keeps_raw_html_widgets_out_of_paragraphs():
    """顶格的块级 HTML 容器是组件，不是散文段；内联 ``<font>`` 包着的字句仍是段落。

    GPU 合集的交互实验是一个 ``<div class="gpu-lab">`` 块，内部标签与属性
    加起来五百多字符——当成一段就会报 AIF-03「超长段落」，而读者看到的是
    一个可点的组件，不是一堵字墙。
    """
    module = load_tool()
    lines = [
        "正文一段。",
        "",
        '<div class="gpu-lab" data-gpu-lab="cuda">',
        "  <h4>交互实验</h4>",
        '  <p class="note">按 block 步进。</p>',
        '  <div class="stage"></div>',
        "</div>",
        "",
        '<font color="red">这句只是套了个内联样式，仍然是段落。</font>',
        "",
        "紧接组件前的这段不该把后面顶格的 <div> 吞进来。",
        "<div>",
        "  <span>组件内部</span>",
        "</div>",
    ]
    blocks = module.parse_blocks(lines)
    kinds = [b.kind for b in blocks]
    assert kinds == ["paragraph", "html", "paragraph", "paragraph", "html"], kinds
    assert [b.text for b in blocks if b.kind == "paragraph"] == [
        "正文一段。",
        '<font color="red">这句只是套了个内联样式，仍然是段落。</font>',
        "紧接组件前的这段不该把后面顶格的 <div> 吞进来。",
    ]
    assert blocks[1].text.startswith('<div class="gpu-lab"')
    assert blocks[1].text.endswith("</div>")


def test_load_doc_reads_first_h1_as_title(tmp_path):
    module = load_tool()
    path = tmp_path / "index.md"
    path.write_text("# PostgreSQL MVCC\n\n正文。\n", encoding="utf-8")
    doc = module.load_doc(path)
    assert doc.title == "PostgreSQL MVCC"


def test_cli_json_output_has_expected_shape():
    """集成：真跑一次 CLI，检查 JSON 结构。"""
    target = (REPO_ROOT / "docs" / "source-tracks" / "postgresql" /
              "L05-access-transam" / "postgresql-mvcc" / "index.md")
    assert target.exists(), "样例文章不在了，集成测试要换一个真实文章"
    result = run_tool(str(target), "--json")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert "docs" in payload
    doc = payload["docs"][0]
    assert doc["pillar"] == "source-tracks"
    assert doc["slug"] == "postgresql/L05-access-transam/postgresql-mvcc"
    assert doc["stats"]["paragraphs"] > 0
    assert isinstance(doc["signals"], list)


def test_cli_runs_over_a_whole_pillar():
    """集成：整目录跑一遍，不许崩。"""
    pillar = REPO_ROOT / "docs" / "source-tracks" / "postgresql"
    result = run_tool(str(pillar), "--json")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert len(payload["docs"]) >= 50


def test_cli_reports_missing_path():
    result = run_tool("docs/does-not-exist")
    assert result.returncode == 1
    assert "路径不存在" in result.stderr


# 审校过的正文合入后，段落不该又长回去——AIF-03 盯的就是「单段 > 200 字」。
# 改文章时把两段并回一段，这条测试会报出来：审校完的稿子不能带新债。
REVIEWED_ARTICLES = (
    "docs/source-tracks/postgresql/L05-access-transam/postgresql-mvcc/index.md",
    "docs/source-tracks/postgresql/L14-replication-logical/postgresql-logical-replication-worker-model/index.md",
    "docs/source-tracks/postgresql/L04-access-heap/learning-path/06-heap-and-mvcc.md",
    "docs/source-tracks/postgresql/L02-postmaster/checkpoint机制浅析.md",
    "docs/source-tracks/distributed/L1-foundations/分布式一致性协议.md",
    "docs/source-tracks/engineering/L1-basics/file.md",
    "docs/source-tracks/distributed/L4-field-notes/corosync-down网卡仍处于多数派/index.md",
    "docs/source-tracks/distributed/L3-ha-and-dr/tptc.md",
    "docs/source-tracks/linux/L4-networking/从原理到实践，彻底告别 IPv6 上网不稳定的问题.md",
    "docs/source-tracks/postgresql/L13-replication-physical/Postgresql存储、索引及系统优化、主备切换/index.md",
)


def test_reviewed_articles_have_no_long_paragraph_signal():
    """集成：已合入审校的文章不该再被 AIF-03 命中。"""
    for rel in REVIEWED_ARTICLES:
        result = run_tool(str(REPO_ROOT / rel), "--json")
        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout)
        hits = [s for s in payload["docs"][0]["signals"]
                if s["rule"] == "AIF-03" and s["severity"] == "warn"]
        assert not hits, f"{rel} 还有超长段落：{hits}"


# --- AIF 规则 -------------------------------------------------------------


def test_aif_01_flags_paragraphs_opening_with_connectors(tmp_path):
    text = "\n\n".join([
        "首先看第一件事。",
        "其次看第二件事。",
        "最后看第三件事。",
        "此外还有补充。",
        "这段是正常叙述，不带连接词开头。",
    ]) + "\n"
    doc = make_doc(tmp_path, text)
    signals = load_tool().rule_aif_01(doc)
    assert len(signals) == 1
    assert signals[0].rule == "AIF-01"
    assert signals[0].severity == "warn"


def test_aif_01_ignores_connectors_used_inside_a_sentence(tmp_path):
    text = "\n\n".join([
        "这个方案最后落地了。",
        "他首先想到的是数据。",
        "这是一段普通叙述。",
    ]) + "\n"
    doc = make_doc(tmp_path, text)
    assert load_tool().rule_aif_01(doc) == []


def test_aif_02_flags_praise_without_evidence(tmp_path):
    doc = make_doc(tmp_path, "PostgreSQL 的性能非常显著。\n")
    signals = load_tool().rule_aif_02(doc)
    assert len(signals) == 1
    assert signals[0].rule == "AIF-02"


def test_aif_02_accepts_praise_backed_by_a_number(tmp_path):
    doc = make_doc(tmp_path, "PostgreSQL 的性能提升了 30%。\n")
    assert load_tool().rule_aif_02(doc) == []


def test_aif_03_flags_a_long_paragraph(tmp_path):
    doc = make_doc(tmp_path, "长" * 250 + "\n")
    signals = load_tool().rule_aif_03(doc)
    assert len(signals) == 1
    assert signals[0].rule == "AIF-03"


def test_aif_04_flags_generic_ending(tmp_path):
    text = "第一段讲清楚机制。\n\n第二段讲清楚取舍。\n\n希望本文对你有帮助。\n"
    doc = make_doc(tmp_path, text)
    signals = load_tool().rule_aif_04(doc)
    assert len(signals) == 1
    assert signals[0].rule == "AIF-04"


def test_aif_05_flags_near_duplicate_sentences(tmp_path):
    text = (
        "在并发场景下，写入会阻塞另一个事务的读取操作。\n\n"
        "在并发场景下，写入会阻塞另一个事务的读取行为。\n"
    )
    doc = make_doc(tmp_path, text)
    signals = load_tool().rule_aif_05(doc)
    assert len(signals) == 1
    assert signals[0].rule == "AIF-05"


def test_aif_05_ignores_parallel_code_introduction_lines(tmp_path):
    """回归：「事务 XID=200 执行：」和「事务 XID=300 执行：」是并列结构，不是冗余。"""
    text = (
        "事务 XID=200 执行：\n\n"
        "```sql\nDELETE FROM account WHERE id = 1;\n```\n\n"
        "事务 XID=300 执行：\n"
    )
    doc = make_doc(tmp_path, text)
    assert load_tool().rule_aif_05(doc) == []


# --- DEP 规则 -------------------------------------------------------------


def test_dep_counts_each_element(tmp_path):
    text = (
        "# 标题\n\n"
        "本文基于 PostgreSQL 17.2 环境，源码路径是 src/backend/access/heap/heapam.c。\n\n"
        "```sql\nSELECT * FROM pg_class;\n```\n\n"
        "相比之下，逻辑复制代价更高，适用场景也不同。\n\n"
        "注意这里的坑：要用 pg_stat_statements 验证。\n"
    )
    doc = make_doc(tmp_path, text)
    module = load_tool()
    module.check_doc(doc)
    for key in ("DEP-01", "DEP-02", "DEP-03", "DEP-04", "DEP-05"):
        assert doc.depth[key] > 0, key
    assert doc.depth["DEP-00"] == 0


def test_dep_00_flags_a_shallow_article(tmp_path):
    doc = make_doc(tmp_path, "# 标题\n\n这是一篇很短的文章，讲了一点点东西。\n")
    module = load_tool()
    module.check_doc(doc)
    assert doc.depth["DEP-00"] == 1


def test_dep_03_needs_a_code_block_not_prose(tmp_path):
    doc = make_doc(tmp_path, "正文里提到 SELECT 这个关键字，但没有代码块。\n")
    module = load_tool()
    module.check_doc(doc)
    assert doc.depth["DEP-03"] == 0


def test_dep_04_counts_tradeoff_wording_beyond_comparison(tmp_path):
    """回归：只认「相比/替代」会漏掉用「优点/缺点」讲取舍的文章。"""
    doc = make_doc(tmp_path, "它的优点是简单，缺点是不好扩展。\n")
    module = load_tool()
    module.check_doc(doc)
    assert doc.depth["DEP-04"] > 0


# --- STR / MET 规则 --------------------------------------------------------


def test_str_04_accepts_a_sibling_article_link(tmp_path):
    module = load_tool()
    pillar = tmp_path / "database"
    (pillar / "postgresql-mvcc").mkdir(parents=True)
    (pillar / "postgresql-mvcc" / "index.md").write_text("# t\n", encoding="utf-8")
    (pillar / "pg-dont-do-this").mkdir()
    (pillar / "pg-dont-do-this" / "index.md").write_text("# t\n", encoding="utf-8")
    doc = module.load_doc(pillar / "postgresql-mvcc" / "index.md")
    doc.text = "见 [同系列](./pg-dont-do-this/index.html)\n"
    doc.lines = doc.text.split("\n")
    doc.blocks = module.parse_blocks(doc.lines)
    assert module.rule_str_04(doc) == []


def test_str_04_flags_a_link_to_a_missing_article(tmp_path):
    module = load_tool()
    pillar = tmp_path / "database"
    (pillar / "postgresql-mvcc").mkdir(parents=True)
    (pillar / "postgresql-mvcc" / "index.md").write_text("# t\n", encoding="utf-8")
    doc = module.load_doc(pillar / "postgresql-mvcc" / "index.md")
    doc.text = "见 [不存在的](./no-such-article/index.html)\n"
    doc.lines = doc.text.split("\n")
    doc.blocks = module.parse_blocks(doc.lines)
    signals = module.rule_str_04(doc)
    assert len(signals) == 1
    assert signals[0].rule == "STR-04"


def test_str_04_ignores_image_paths(tmp_path):
    """图片不是文章链接：图片路径散落在别处，判成断链就是误报。"""
    module = load_tool()
    pillar = tmp_path / "database"
    (pillar / "postgresql-mvcc").mkdir(parents=True)
    (pillar / "postgresql-mvcc" / "index.md").write_text("# t\n", encoding="utf-8")
    doc = module.load_doc(pillar / "postgresql-mvcc" / "index.md")
    doc.text = "![图](./images/somewhere-else/heap.png)\n"
    doc.lines = doc.text.split("\n")
    doc.blocks = module.parse_blocks(doc.lines)
    assert module.rule_str_04(doc) == []


def test_met_01_flags_a_missing_author_table(tmp_path):
    doc = make_doc(tmp_path, "# 标题\n\n正文。\n")
    signals = load_tool().rule_met_01(doc)
    assert len(signals) == 1
    assert signals[0].rule == "MET-01"


def test_met_01_accepts_the_author_table(tmp_path):
    text = ("# 标题\n\n| 编写人 | 编写内容 | 编写时间 |\n| --- | --- | --- |\n"
            "| growdu | 初稿 | 2026-08-20 |\n\n正文。\n")
    doc = make_doc(tmp_path, text)
    assert load_tool().rule_met_01(doc) == []


def test_str_02_flags_a_missing_opening_positioning(tmp_path):
    doc = make_doc(tmp_path, "# 标题\n\n正文开始了。\n\n第二段。\n\n第三段。\n")
    signals = load_tool().rule_str_02(doc)
    assert len(signals) == 1
    assert signals[0].rule == "STR-02"


def test_str_02_accepts_a_positioning_sentence(tmp_path):
    """回归：「本文会沿着源码拆给你看」也是定位句，不能当成没有定位。"""
    text = (
        "# 标题\n\n"
        "先讲个场景。\n\n"
        "PostgreSQL 选择了一条路。\n\n"
        "本文会沿着 src/backend/access/heap/ 的源码，把这条链路一步步拆给你看。\n"
    )
    doc = make_doc(tmp_path, text)
    assert load_tool().rule_str_02(doc) == []


def test_str_03_accepts_a_reference_section(tmp_path):
    """回归：结尾的「参考资料」是标题+列表，只看段落会全判成没有产物。"""
    text = (
        "# 标题\n\n"
        "正文讲完了。\n\n"
        "## 参考资料\n\n"
        "- PostgreSQL 17 源码：src/backend/access/heap/heapam.c\n"
    )
    doc = make_doc(tmp_path, text)
    assert load_tool().rule_str_03(doc) == []


def test_parse_blocks_skips_leading_front_matter():
    """回归：51 篇文章带 YAML front matter，它不是正文段落。"""
    module = load_tool()
    lines = [
        "---",
        'title: "PostgreSQL 目录快照源码级深度拆解"',
        "date: 2026-10-27 10:00:00",
        "---",
        "",
        "# 正文标题",
        "",
        "真正的第一段。",
    ]
    blocks = module.parse_blocks(lines)
    kinds = [b.kind for b in blocks]
    assert kinds == ["heading", "paragraph"]
    assert blocks[1].text == "真正的第一段。"


def test_str_02_accepts_a_later_positioning_sentence(tmp_path):
    """回归：「本文的目的就是把这 7 个维度讲透」—— 讲 字在 20 字开外。"""
    text = (
        "# 标题\n\n"
        "上一篇我们列了清单。\n\n"
        "那么问题来了——为什么有的数据库能脱颖而出？\n\n"
        "答案藏在这 7 个维度里。本文的目的就是把这 7 个维度讲透。\n"
    )
    doc = make_doc(tmp_path, text)
    assert load_tool().rule_str_02(doc) == []


def test_str_02_accepts_positioning_in_a_quote_block(tmp_path):
    """回归：定位写在 `> 目标：…` 引用块里，不能当成没有定位。"""
    text = "# 标题\n\n> 目标：理解 PostgreSQL 堆表的页面布局与 MVCC 可见性。\n\n正文。\n"
    doc = make_doc(tmp_path, text)
    assert load_tool().rule_str_02(doc) == []


def test_str_02_accepts_positioning_written_as_analysis(tmp_path):
    """回归：「本文主要分析下…」也是定位句。"""
    text = "# 标题\n\n上期讲过 WAL。本文主要分析下 checkpoint 机制。\n"
    doc = make_doc(tmp_path, text)
    assert load_tool().rule_str_02(doc) == []


def test_str_03_accepts_a_conclusion_section(tmp_path):
    """回归：结尾的「结语 + 结论表」是产物，不能判成没有。"""
    text = (
        "# 标题\n\n"
        "正文讲完了。\n\n"
        "## 结语\n\n"
        "| 维度 | 结论 |\n| --- | --- |\n| 一个订阅几个 worker | 1 个 |\n"
    )
    doc = make_doc(tmp_path, text)
    assert load_tool().rule_str_03(doc) == []


def test_str_03_accepts_a_modification_guide(tmp_path):
    """回归：「修改指南：要改哪些文件」是货真价实的可带走产物。"""
    text = (
        "# 标题\n\n"
        "正文讲完了。\n\n"
        "## 修改指南：要加新 worker 类型时碰哪些文件\n\n"
        "1. `src/include/replication/worker_internal.h`：加枚举值\n"
    )
    doc = make_doc(tmp_path, text)
    assert load_tool().rule_str_03(doc) == []


def test_str_03_scans_the_whole_last_section(tmp_path):
    """回归：最后一个大节下面还有子节时，产物标题不能因为「不在最后 8 块」而漏掉。"""
    text = (
        "# 标题\n\n"
        "正文讲完了。\n\n"
        "## 修改指南\n\n"
        "### 12.1 改枚举\n\n"
        "加一个新值。\n\n"
        "### 12.2 改 launcher\n\n"
        "加一个分支。\n\n"
        "### 12.3 改 worker\n\n"
        "改分发逻辑。\n\n"
        "### 12.4 改 Babelfish\n\n"
        "补一张状态表。\n"
    )
    doc = make_doc(tmp_path, text)
    assert load_tool().rule_str_03(doc) == []


def test_str_02_accepts_a_bold_target_marker(tmp_path):
    """回归：「**目标**：…」带 markdown 强调时也要认得出是定位句。"""
    text = "# 标题\n\n**目标**：理解 PostgreSQL 堆表的页面布局与 MVCC 可见性。\n\n正文。\n"
    doc = make_doc(tmp_path, text)
    assert load_tool().rule_str_02(doc) == []


# --- FIG 规则：图示可读性 ------------------------------------------------
#
# 「流程图不能太长，布局要合理，不然一眼看不完」——这一节判的是
# 图的**尺寸**，不是图画得对不对。超限只说明「该拆」。


def _mermaid(source: str) -> str:
    """把一段 mermaid 源码包成一篇 markdown 文章。"""
    return f"# 标题\n\n```mermaid\n{source}\n```\n"


# (mermaid 源码, (框数, 最长路径的框数, 最大扇出))
#
# 这些数字是人工核过的：框数只算 id，最长路径按整图算（不是按行），
# 扇出按**不同的目标**算（同一条边的两种画法只算一条支线）。
MERMAID_SIZE_CASES = (
    ("graph TB\n    A --> B --> C\n", (3, 3, 1)),
    ("graph TB\n    A --> B\n    B --> C\n    C --> D\n", (4, 4, 1)),
    ("graph TB\n    A -->|说明|B\n", (2, 2, 1)),
    ("graph TB\n    subgraph one\n    A --> B\n    end\n", (2, 2, 1)),
    ("stateDiagram-v2\n    [*] --> S1\n    S1 --> S2\n", (2, 2, 1)),
    ("graph TB\n    A --> B\n    B --> A\n", (2, 2, 1)),
    ("graph LR\n    Root --> A\n    Root --> B\n    Root --> C\n", (4, 2, 3)),
    # 同一条边的两种画法（实线 + 虚线）指向同一个目标：只算一条支线
    ("graph TB\n    A --> B\n    A -.-> B\n", (2, 2, 1)),
)


def test_mermaid_size_matches_the_expected_shape():
    """单元：mermaid 尺寸解析的定版用例。"""
    module = load_tool()
    for source, expected in MERMAID_SIZE_CASES:
        assert module._mermaid_size(source) == expected, source


def test_fig_01_flags_a_diagram_with_too_many_boxes(tmp_path):
    body = "\n".join(f"    N{i} --> M{i}" for i in range(16))
    doc = make_doc(tmp_path, _mermaid("graph TB\n" + body))
    signals = load_tool().rule_fig_01(doc)
    assert len(signals) == 1
    assert signals[0].rule == "FIG-01"
    assert signals[0].severity == "warn"


def test_fig_01_accepts_a_balanced_diagram(tmp_path):
    """结构规整的图不该被判超限——只看框数会把好图也抓进来。"""
    body = [f"    Root --> A{i}" for i in range(1, 5)]
    for i in range(1, 5):
        body.append(f"    A{i} --> A{i}L")
        body.append(f"    A{i} --> A{i}R")
    doc = make_doc(tmp_path, _mermaid("graph TB\n" + "\n".join(body)))
    assert load_tool().rule_fig_01(doc) == []


def test_fig_01_flags_a_chain_that_is_too_long(tmp_path):
    chain = " --> ".join(f"S{i}" for i in range(10))
    doc = make_doc(tmp_path, _mermaid(f"graph TB\n{chain}"))
    assert len(load_tool().rule_fig_01(doc)) == 1


def test_fig_01_counts_a_chain_written_one_edge_per_line(tmp_path):
    """回归：链一行写一条边时，图照样是长条，不能漏判。

    按「单行有几个节点」去数的话，这种图每行只有 2 个节点，
    一条十步的链会被算成 2——这是最容易漏的一种写法。
    """
    body = "\n".join(f"    S{i} --> S{i + 1}" for i in range(10))
    doc = make_doc(tmp_path, _mermaid("graph TB\n" + body))
    assert len(load_tool().rule_fig_01(doc)) == 1


def test_fig_01_flags_a_node_with_too_many_branches(tmp_path):
    body = "\n".join(f"    Root --> T{i}" for i in range(8))
    doc = make_doc(tmp_path, _mermaid("graph TB\n" + body))
    assert len(load_tool().rule_fig_01(doc)) == 1


def test_fig_01_ignores_a_plain_code_block(tmp_path):
    """不是 mermaid 的代码块不判——里面写几行步骤是正常事。"""
    body = "\n".join(f"step {i}" for i in range(60))
    doc = make_doc(tmp_path, f"# 标题\n\n```text\n{body}\n```\n")
    assert load_tool().rule_fig_01(doc) == []


def test_fig_01_aggregates_into_one_signal_per_article(tmp_path):
    """一篇一条信号：图的个数不该把「信号」列撑爆。"""
    parts = []
    for k in range(3):
        body = "\n".join(f"    N{k}_{i} --> M{k}_{i}" for i in range(16))
        parts.append(f"```mermaid\ngraph TB\n{body}\n```\n")
    doc = make_doc(tmp_path, "# 标题\n\n" + "\n".join(parts))
    signals = load_tool().rule_fig_01(doc)
    assert len(signals) == 1
    assert "3 张图超限" in signals[0].detail


def test_fig_01_does_not_count_the_diagram_header_as_a_box(tmp_path):
    """回归：``stateDiagram-v2`` 是图类型，不是图里的一个框。"""
    module = load_tool()
    body = "stateDiagram-v2\n    [*] --> S1\n    S1 --> S2\n"
    assert module._mermaid_size(body) == (2, 2, 1)
    doc = make_doc(tmp_path, _mermaid(body))
    assert module.rule_fig_01(doc) == []


def test_fig_01_counts_a_node_whose_name_starts_with_end(tmp_path):
    """回归：``end`` 是收尾一个 subgraph 的关键字，不能把 ``endpoint`` 也吞掉。"""
    module = load_tool()
    assert module._mermaid_size("graph TB\n    endpoint --> server\n") == (2, 2, 1)


def test_fig_01_longest_path_is_stable_on_a_graph_with_a_cycle():
    """回归：图里有环时，最长路径必须每次算出同一个数。

    早先的实现用「在途标记」在 DFS 里当场截断环，而 DFS 从哪个框出发
    取决于 ``set`` 的迭代顺序 —— 字符串的哈希每进程随机，于是同一张图
    在不同进程里算出不同的路径长度（实测 3 / 4 / 5 都出现过）。
    FIG-01 命中与否跟着抖，审校台账上的 warn 数也跟着抖：
    同一棵树连跑四次，warn 在 509 与 510 之间来回跳。

    这张图的最长简单路径是 4 个框：A→B→D→E（环 A→B→C→A 只能算一次）。
    """
    snippet = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('review_check', {str(TOOL)!r})\n"
        "m = importlib.util.module_from_spec(spec)\n"
        "sys.modules['review_check'] = m\n"
        "spec.loader.exec_module(m)\n"
        "print(m._longest_path({'A','B','C','D','E'},"
        " [('A','B'),('B','C'),('C','A'),('B','D'),('D','E')]))\n"
    )
    values = set()
    for seed in ("1", "2", "3", "4", "5", "6"):
        env = dict(os.environ, PYTHONHASHSEED=seed)
        proc = subprocess.run(
            [sys.executable, "-c", snippet],
            capture_output=True, encoding="utf-8", errors="replace",
            cwd=REPO_ROOT, env=env,
        )
        values.add(proc.stdout.strip())
    assert len(values) == 1, f"同一张图在不同哈希种子下算出不同的结果：{values}"
    assert values == {"4"}


def test_fig_01_flags_an_over_long_mindmap(tmp_path):
    body = "mindmap\n" + "\n".join(f"    分支{i}" for i in range(21))
    doc = make_doc(tmp_path, _mermaid(body))
    assert len(load_tool().rule_fig_01(doc)) == 1


def test_fig_01_accepts_a_mindmap_within_the_limit(tmp_path):
    body = "mindmap\n" + "\n".join(f"    分支{i}" for i in range(20))
    doc = make_doc(tmp_path, _mermaid(body))
    assert load_tool().rule_fig_01(doc) == []


def test_fig_02_flags_a_reference_far_from_the_figure(tmp_path):
    filler = "\n\n".join(f"第 {i} 段正文。" for i in range(8))
    text = ("# 标题\n\n下图给出这条链路。\n\n" + filler
            + "\n\n```mermaid\ngraph TB\n    A --> B\n```\n")
    doc = make_doc(tmp_path, text)
    signals = load_tool().rule_fig_02(doc)
    assert len(signals) == 1
    assert signals[0].rule == "FIG-02"
    assert signals[0].severity == "info"


def test_fig_02_accepts_a_reference_right_above_the_figure(tmp_path):
    text = "# 标题\n\n下图给出这条链路。\n\n```mermaid\ngraph TB\n    A --> B\n```\n"
    doc = make_doc(tmp_path, text)
    assert load_tool().rule_fig_02(doc) == []


def test_fig_02_ignores_a_reference_when_there_is_no_figure(tmp_path):
    text = "# 标题\n\n下图给出这条链路，但下面并没有图。\n"
    doc = make_doc(tmp_path, text)
    assert load_tool().rule_fig_02(doc) == []


def test_fig_02_finds_a_reference_in_the_middle_of_a_paragraph(tmp_path):
    """回归：引用常常写在段落中间，按「块首行」找会整个漏掉。"""
    filler = "\n\n".join(f"第 {i} 段正文。" for i in range(8))
    text = ("# 标题\n\n这一段先说了背景，\n下图给出这条链路。\n\n" + filler
            + "\n\n```mermaid\ngraph TB\n    A --> B\n```\n")
    doc = make_doc(tmp_path, text)
    signals = load_tool().rule_fig_02(doc)
    assert len(signals) == 1
    assert "下图" in signals[0].detail


def test_the_checker_reports_fig_signals_for_a_real_article():
    """集成：真实文章上跑一遍，FIG-01/FIG-02 真的会报出来。"""
    target = (REPO_ROOT / "docs" / "source-tracks" / "distributed" /
              "L2-consensus" / "一文读懂openguass dcf网络模块.md")
    assert target.exists(), "样例文章不在了，集成测试要换一个真实文章"
    result = run_tool(str(target), "--json")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    signals = payload["docs"][0]["signals"]
    fig1 = [s for s in signals if s["rule"] == "FIG-01"]
    assert fig1, "这篇有 6 张超长的链式流程图，检查器却没报 FIG-01"
    assert fig1[0]["severity"] == "warn"
    # 聚合信号：位置全部写进 detail，而不是每张图一条
    assert "6 张图超限" in fig1[0]["detail"]


def test_stats_count_mermaid_figures_not_just_markdown_images(tmp_path):
    """回归：一篇满是流程图的文章不该报「图 0」。

    ``images`` 只数 markdown 图片语法；mermaid 的图也是图，
    摘要里漏掉它，审校的人就看不出这篇到底有多少张图。
    """
    module = load_tool()
    text = ("# 标题\n\n```mermaid\ngraph TB\n    A --> B\n```\n\n"
            "![图](./images/x.png)\n")
    path = tmp_path / "index.md"
    path.write_text(text, encoding="utf-8")
    doc = module.load_doc(path)
    module.REPO_ROOT = tmp_path        # to_report 要靠它换算相对路径
    report = module.to_report(doc)
    assert report["stats"]["mermaid"] == 1
    assert report["stats"]["images"] == 1


def test_the_text_report_shows_the_total_figure_count(tmp_path):
    """回归：人读摘要里的「图 N」要是 mermaid 与图片之和。"""
    module = load_tool()
    text = ("# 标题\n\n```mermaid\ngraph TB\n    A --> B\n```\n\n"
            "![图](./images/x.png)\n")
    path = tmp_path / "index.md"
    path.write_text(text, encoding="utf-8")
    doc = module.load_doc(path)
    module.REPO_ROOT = tmp_path
    rendered = module.render_text([doc])
    assert "图 2（mermaid 1 + 图片 1）" in rendered


# --- AIF-06：加粗密度 ----------------------------------------------------


def test_aif_06_flags_bold_saturation(tmp_path):
    """单元：每段都挑一个词加粗，要报出来。

    这是少数能把「审过的」和「没审的」区分开的统计特征：实测全树
    789 篇里，已审的 18 篇一篇都没过线，未审的有 18.2% 过线。
    """
    module = load_tool()
    text = "# 标题\n\n" + "".join(
        f"这是第 {i} 段，里面有**一个加粗的词**和**另一个加粗的词**，"
        f"用来把段落撑起来。\n\n"
        for i in range(8))
    path = tmp_path / "index.md"
    path.write_text(text, encoding="utf-8")
    doc = module.load_doc(path)
    rules = {s.rule for s in module.check_doc(doc).signals}
    assert "AIF-06" in rules, f"加粗过密没报出来：{rules}"


def test_aif_06_accepts_ordinary_bolding(tmp_path):
    """单元：偶尔加粗一次不算加粗过密。"""
    module = load_tool()
    text = ("# 标题\n\n开头提一句**要点**，后面是正常的技术说明文字，"
            "一段只讲一件事，说清楚就够，不需要每个段落都强调一次。\n\n"
            "第二段继续说机制，不加粗。\n\n第三段也不加粗。\n\n"
            "第四段还是不加粗。\n\n第五段收尾，不加粗。\n")
    path = tmp_path / "index.md"
    path.write_text(text, encoding="utf-8")
    doc = module.load_doc(path)
    rules = {s.rule for s in module.check_doc(doc).signals}
    assert "AIF-06" not in rules, f"正常加粗被误报了：{rules}"


def test_aif_06_ignores_bold_inside_code_blocks(tmp_path):
    """单元：代码块里的 ``**`` 不是正文加粗，不该计进密度。

    ``**kwargs`` 这种写法在 Python 代码里到处都是；算进去会把
    代码密集的文章全判成加粗过密。
    """
    module = load_tool()
    text = ("# 标题\n\n" + "".join(
        f"第 {i} 段普通说明文字，不加粗。\n\n```python\n"
        f"def f{i}(**kwargs):\n    return kwargs\n```\n\n"
        for i in range(8)))
    path = tmp_path / "index.md"
    path.write_text(text, encoding="utf-8")
    doc = module.load_doc(path)
    rules = {s.rule for s in module.check_doc(doc).signals}
    assert "AIF-06" not in rules, f"代码块里的 ** 被算成正文加粗：{rules}"


# --- SEQ-01 / SEQ-02：把读者送到下一篇 ----------------------------------


def make_stage(tmp_path: Path, articles: dict, index_body: str | None):
    """搭一棵临时的合集树，返回 (docs_root, 文章路径字典)。

    ``articles`` 是 {文件名: 正文}；``index_body`` 是系列目录页的正文
    （``None`` 表示这个系列没有目录页）。
    """
    module = load_tool()
    docs = tmp_path / "docs"
    stage = docs / "source-tracks" / "demo" / "L1"
    stage.mkdir(parents=True)
    paths = {}
    for name, body in articles.items():
        p = stage / name
        p.write_text(body, encoding="utf-8")
        paths[name] = p
    if index_body is not None:
        (stage / "_index.md").write_text(index_body, encoding="utf-8")
    return module, docs, paths


def rules_for(module, path: Path, docs: Path):
    doc = module.load_doc(path, docs_root=docs)
    return {s.rule for s in module.check_doc(doc).signals}


def test_seq_01_flags_a_guide_without_a_link(tmp_path):
    """单元：结尾说了「下一篇看 X」却没有链接——意图有、落地缺。"""
    body = ("# 第一篇\n\n正文。\n\n## 小结\n\n"
            "理解了这条链，**下一篇讲 master 与 worker 进程模型**，"
            "这两个进程分别干什么。\n")
    module, docs, paths = make_stage(
        tmp_path,
        {"01-a.md": body, "02-b.md": "# 第二篇\n\n正文。\n"},
        "# 系列\n\n- [第一篇](./01-a.md)\n- [第二篇](./02-b.md)\n")
    rules = rules_for(module, paths["01-a.md"], docs)
    assert "SEQ-01" in rules, f"有引出语没链接没报出来：{rules}"


def test_seq_01_accepts_a_guide_with_a_link(tmp_path):
    """单元：引出语 + 链接都在，不报。"""
    body = ("# 第一篇\n\n正文。\n\n## 小结\n\n"
            "下一篇看 [第二篇](./02-b.md)，讲的是 master 与 worker。\n")
    module, docs, paths = make_stage(
        tmp_path,
        {"01-a.md": body, "02-b.md": "# 第二篇\n\n正文。\n"},
        "# 系列\n\n- [第一篇](./01-a.md)\n- [第二篇](./02-b.md)\n")
    rules = rules_for(module, paths["01-a.md"], docs)
    assert "SEQ-01" not in rules, f"引出语配了链接还报：{rules}"


def test_seq_02_flags_a_missing_handoff(tmp_path):
    """单元：有下一篇，结尾既没引出也没链——读者不知道往哪走。"""
    body = ("# 第一篇\n\n正文。\n\n## 小结\n\n"
            "到这里就结束了。\n")
    module, docs, paths = make_stage(
        tmp_path,
        {"01-a.md": body, "02-b.md": "# 第二篇\n\n正文。\n"},
        "# 系列\n\n- [第一篇](./01-a.md)\n- [第二篇](./02-b.md)\n")
    rules = rules_for(module, paths["01-a.md"], docs)
    assert "SEQ-02" in rules, f"没有交接没报出来：{rules}"


def test_seq_02_does_not_fire_when_the_guide_already_carried_the_point(tmp_path):
    """单元：说了「下一篇」但没链接，报 SEQ-01 而不是 SEQ-02。"""
    body = ("# 第一篇\n\n正文。\n\n## 小结\n\n"
            "下一篇讲的是别的事，这里点到为止。\n")
    module, docs, paths = make_stage(
        tmp_path,
        {"01-a.md": body, "02-b.md": "# 第二篇\n\n正文。\n"},
        "# 系列\n\n- [第一篇](./01-a.md)\n- [第二篇](./02-b.md)\n")
    rules = rules_for(module, paths["01-a.md"], docs)
    assert "SEQ-01" in rules, f"该报 SEQ-01：{rules}"
    assert "SEQ-02" not in rules, f"SEQ-01 与 SEQ-02 同时报了：{rules}"


def test_seq_uses_the_stage_chapter_table_for_reading_order(tmp_path):
    """单元：「下一篇」按系列目录页章节表里的先后判定。

    章节表是阅读顺序的真相源：链接在页面里出现的先后，就是读者应该
    读的先后。这里故意让文件名顺序（01、02）与章节表顺序（02、01）
    相反——按文件名猜就会把后继认错。
    """
    body = ("# 甲\n\n正文。\n\n## 小结\n\n"
            "接下来看另一篇，顺序按章节表来。\n")
    module, docs, paths = make_stage(
        tmp_path,
        {"01-a.md": body, "02-b.md": "# 乙\n\n正文。\n"},
        "# 系列\n\n- [乙](./02-b.md)\n- [甲](./01-a.md)\n")
    doc = module.load_doc(paths["01-a.md"], docs_root=docs)
    successor = module.natural_successor(doc)
    assert successor is not None, "章节表里明明有下一篇"
    assert successor.name == "02-b.md", f"后继认错了：{successor.name}"


def test_seq_uses_numbered_siblings_when_there_is_no_chapter_table(tmp_path):
    """单元：系列没有目录页时，按同目录的序号前缀判定后继。

    postgresql 的 ``learning-path/`` 就是这个形态——文章带 ``01-``、
    ``02-`` 序号，目录页只列子阶段组。
    """
    body = "# 甲\n\n正文。\n\n## 小结\n\n到这里结束。\n"
    module, docs, paths = make_stage(
        tmp_path,
        {"01-a.md": body, "02-b.md": "# 乙\n\n正文。\n"},
        None)
    rules = rules_for(module, paths["01-a.md"], docs)
    assert "SEQ-02" in rules, f"按序号前缀没认出后继：{rules}"


def test_seq_ignores_an_article_without_a_successor(tmp_path):
    """单元：没有「下一篇」的文章不报信号。

    系列页只列了它一篇，它就是最后一篇——没有下一站可送，不该报。
    """
    body = "# 甲\n\n正文。\n\n## 小结\n\n到这里结束。\n"
    module, docs, paths = make_stage(
        tmp_path,
        {"01-a.md": body},
        "# 系列\n\n- [甲](./01-a.md)\n")
    rules = rules_for(module, paths["01-a.md"], docs)
    assert "SEQ-01" not in rules and "SEQ-02" not in rules, f"没有后继却报了：{rules}"


def test_seq_does_not_treat_a_directory_page_as_the_next_article(tmp_path):
    """回归：目录页（``_index.md``）不是「下一篇」。

    合集顶层索引页的「## 系列」小节是一串**列表项**，每一项链的是
    系列目录页（``_index.md``）。早期版本把这类链接也收进章节序列，
    于是**每个合集的系列末篇**都把目录页认成了「下一篇」——实测全树
    17 篇（nginx 8、redis 8、pgvector 1）。读者点进去看到的是目录，
    不是下一篇文章。

    这条用例断言章节序列里**没有目录页**：它们排在真文章前面，
    一旦混进来，后面每一篇的后继都会错位。
    """
    module, docs, paths = make_track(
        tmp_path,
        {"L1": {"01-a.md": "# 甲\n\n正文。\n\n## 小结\n\n到这里结束。\n"},
         "L2": {"02-b.md": "# 乙\n\n正文。\n"}},
        "# 系列\n\n- [L1](./L1/_index.md)\n- [L2](./L2/_index.md)\n\n"
        "## 主线章节\n\n| # | 章节 |\n| --- | --- |\n"
        "| 01 | [甲](./L1/01-a.md) |\n| 02 | [乙](./L2/02-b.md) |\n")
    track = docs / "source-tracks" / "demo"
    sequence = module._chapter_links(track / "_index.md", track.resolve())
    names = [p.name for p in sequence]
    assert names == ["01-a.md", "02-b.md"], (
        f"章节序列里混进了目录页：{names}")

    doc = module.load_doc(paths["L1/01-a.md"], docs_root=docs)
    successor = module.natural_successor(doc)
    assert successor is not None and successor.name == "02-b.md", (
        f"后继认错了：{successor}")


def make_track(tmp_path: Path, stages: dict, track_index_body: str | None):
    """搭一棵跨系列的临时合集树。

    ``stages`` 是 {系列目录名: {文章文件名: 正文}}；
    ``track_index_body`` 是合集顶层索引页的正文（``None`` 表示没有）。
    """
    module = load_tool()
    docs = tmp_path / "docs"
    track = docs / "source-tracks" / "demo"
    track.mkdir(parents=True)
    paths = {}
    for stage_name, articles in stages.items():
        stage = track / stage_name
        stage.mkdir(parents=True)
        for name, body in articles.items():
            p = stage / name
            p.write_text(body, encoding="utf-8")
            paths[f"{stage_name}/{name}"] = p
        (stage / "_index.md").write_text(
            "# 系列\n\n" + "".join(f"- [{n}](./{n})\n" for n in articles),
            encoding="utf-8")
    if track_index_body is not None:
        (track / "_index.md").write_text(track_index_body, encoding="utf-8")
    return module, docs, paths


def test_seq_crosses_stage_boundaries(tmp_path):
    """单元：系列末篇的「下一篇」在**下一系列**——跨系列接力。

    nginx 16 篇里 8 篇是系列末篇（02、04、06 …）。只认同系列目录页的话，
    它们全都没有后继，于是「说了要送走却没给链接」这类真问题一个都查不出来。
    合集顶层索引页的章节表列的是**整条主线**，它是跨系列的真相源。
    """
    module, docs, paths = make_track(
        tmp_path,
        {"L1": {"01-a.md": "# 甲\n\n正文。\n\n## 小结\n\n到这里结束。\n"},
         "L2": {"02-b.md": "# 乙\n\n正文。\n"}},
        "# 主线章节\n\n| # | 章节 |\n| --- | --- |\n"
        "| 01 | [甲](./L1/01-a.md) |\n| 02 | [乙](./L2/02-b.md) |\n")
    doc = module.load_doc(paths["L1/01-a.md"], docs_root=docs)
    successor = module.natural_successor(doc)
    assert successor is not None, "跨系列的后继没认出来"
    assert successor.name == "02-b.md", f"跨系列后继认错了：{successor.name}"


def test_seq_prefers_the_track_chapter_table_over_the_stage_one(tmp_path):
    """单元：合集顶层章节表优先于系列目录页。

    两张表都在的时候，顶层那张说的是**整条主线**——系列表只看得到本系列。
    顶层表把顺序说清楚了，就以它为准。
    """
    module, docs, paths = make_track(
        tmp_path,
        {"L1": {"01-a.md": "# 甲\n\n正文。\n\n## 小结\n\n到这里结束。\n"},
         "L2": {"02-b.md": "# 乙\n\n正文。\n"}},
        "# 主线章节\n\n| # | 章节 |\n| --- | --- |\n"
        "| 01 | [甲](./L1/01-a.md) |\n| 02 | [乙](./L2/02-b.md) |\n")
    doc = module.load_doc(paths["L1/01-a.md"], docs_root=docs)
    assert module.natural_successor(doc).name == "02-b.md"

    # 把顶层表去掉，系列表仍然能认出系列内的后继
    (docs / "source-tracks" / "demo" / "_index.md").unlink()
    module2, docs2, paths2 = make_track(
        tmp_path / "second",
        {"L1": {"01-a.md": "# 甲\n\n正文。\n\n## 小结\n\n到这里结束。\n"},
         "L2": {"02-b.md": "# 乙\n\n正文。\n"}},
        None)
    doc2 = module2.load_doc(paths2["L1/01-a.md"], docs_root=docs2)
    assert module2.natural_successor(doc2) is None, (
        "系列末篇在没有顶层表时不该有后继")


def test_seq_ignores_links_in_prose(tmp_path):
    """单元：正文里散落的链接不算章节表的一部分。

    索引页的「下一系列」那段会提一句别的篇目（ceph、pgvector 都有），
    那是叙述，不是「按这个顺序读」的声明。只收表格行与列表项里的链接。
    """
    module, docs, paths = make_track(
        tmp_path,
        {"L1": {"01-a.md": "# 甲\n\n正文。\n\n## 小结\n\n到这里结束。\n"},
         "L2": {"02-b.md": "# 乙\n\n正文。\n"}},
        "# 主线章节\n\n| # | 章节 |\n| --- | --- |\n"
        "| 01 | [甲](./L1/01-a.md) |\n\n"
        "## 下一系列\n\nL2 会讲 [乙](./L2/02-b.md) 里的东西。\n")
    doc = module.load_doc(paths["L1/01-a.md"], docs_root=docs)
    successor = module.natural_successor(doc)
    assert successor is None, (
        f"正文里散落的链接被当成了章节表：{successor}")


def test_aif_06_counts_bold_that_spans_lines(tmp_path):
    """回归：跨行的粗体要计入密度。

    粗体里套了源码路径就会折行——``**内嵌在
    `ngx_event_t` 里的 `ngx_rbtree_node_t`**``。早先的正则不吃换行，
    把一整段跨行的粗体漏掉了，于是密度被系统性低估：判据与眼睛看到的
    不是一回事。
    """
    module = load_tool()
    text = "# 标题\n\n" + "".join(
        f"这是第 {i} 段，里面有**一个加粗的词**，\n"
        f"还有**另一个加粗的词**，都折行了。\n\n"
        for i in range(8))
    path = tmp_path / "index.md"
    path.write_text(text, encoding="utf-8")
    doc = module.load_doc(path)
    rules = {s.rule for s in module.check_doc(doc).signals}
    assert "AIF-06" in rules, f"跨行的粗体没被计入：{rules}"


# --- SKELETON-01 / EVID-01 / PRAISE-01：产出方式的信号 ------------------------
#
# 这三条盯的不是字面，是文章**怎么长出来的**。前六条 AIF 规则量的是
# 表面特征（连接词、加粗密度）；这三条量的是骨架复读、证据密度、
# 赞美替掉事实。


def make_series(tmp_path: Path, articles: dict):
    """搭一棵临时的系列树，返回 (module, docs_root, 路径字典)。

    系列目录是 ``docs/series/``，每篇文章是 ``<slug>/index.md``
    —— 跟 ``docs/source-tracks/<合集>/<系列>/<slug>/index.md``
    同一形态。同系列判定取的是**祖父目录**，所以这里必须用
    ``<slug>/index.md``，不能摊平成 ``NN-xxx.md``。
    """
    module = load_tool()
    docs = tmp_path / "docs"
    series = docs / "series"
    series.mkdir(parents=True)
    paths = {}
    for slug, body in articles.items():
        directory = series / slug
        directory.mkdir()
        path = directory / "index.md"
        path.write_text(body, encoding="utf-8")
        paths[slug] = path
    return module, docs, paths


def rules_for_doc(module, path: Path, docs: Path):
    doc = module.load_doc(path, docs_root=docs)
    return {s.rule for s in module.check_doc(doc).signals}


def test_ske_01_flags_a_series_that_shares_one_skeleton(tmp_path):
    """单元：三篇同系列文章都用「读者起点」——模子被读者一眼看穿。"""
    body = ("# 标题\n\n**读者起点**：你已经会写 SQL 了。\n\n"
            "## 小结\n\n正文一段。\n")
    module, docs, paths = make_series(
        tmp_path, {"a": body, "b": body, "c": body})
    for slug in ("a", "b", "c"):
        rules = rules_for_doc(module, paths[slug], docs)
        assert "SKELETON-01" in rules, (
            f"{slug} 篇同系列骨架复读没报出来：{rules}")


def test_ske_01_stays_quiet_when_only_one_article_uses_the_marker(tmp_path):
    """单元：五篇里只有一篇用「读者起点」——少数几篇用是正常写作。

    这条要有反例，否则它会变成「必须删掉读者起点」的错误规矩。
    """
    marked = "# 标题\n\n**读者起点**：你已经会写 SQL 了。\n\n## 小结\n\n正文。\n"
    plain = "# 标题\n\n正文一段。\n"
    module, docs, paths = make_series(
        tmp_path, {"a": marked, "b": plain, "c": plain, "d": plain, "e": plain})
    rules = rules_for_doc(module, paths["a"], docs)
    assert "SKELETON-01" not in rules, (
        f"一篇用了骨架件就报模子：{rules}")


def test_ske_01_does_not_compare_across_series(tmp_path):
    """单元：骨架件只在同系列内比，别的系列用不算数。

    跨系列用同一个句式是正常写作——这条要是在整个树上比，
    就成了「不许用读者起点」的错误规矩。

    这里特意造一组能把两种实现分开的数据：系列甲四篇全用
    （自己就该报），系列乙八篇里只有三篇用（自己不该报）。
    要是实现把甲的篇目算进乙的比例，乙就误报成复读了。
    """
    marked = "# 标题\n\n**读者起点**：你已经会写 SQL 了。\n\n## 小结\n\n正文。\n"
    plain = "# 标题\n\n正文一段。\n"
    module = load_tool()
    docs = tmp_path / "docs"
    series = docs / "series"
    series.mkdir(parents=True)
    marked_paths = {}
    for slug in ("a", "b", "c", "d"):
        directory = series / slug
        directory.mkdir()
        path = directory / "index.md"
        path.write_text(marked, encoding="utf-8")
        marked_paths[slug] = path
    other = docs / "series2"
    other.mkdir()
    mixed_paths = {}
    for i in range(8):
        directory = other / f"x{i}"
        directory.mkdir()
        path = directory / "index.md"
        path.write_text(marked if i < 3 else plain, encoding="utf-8")
        mixed_paths[f"x{i}"] = path
    rules = rules_for_doc(module, marked_paths["a"], docs)
    assert "SKELETON-01" in rules, (
        f"同系列四篇全用骨架件没报出来：{rules}")
    rules = rules_for_doc(module, mixed_paths["x0"], docs)
    assert "SKELETON-01" not in rules, (
        f"别的系列的篇目被算进同系列比例了：{rules}")


def test_evd_01_flags_anchors_without_a_code_block(tmp_path):
    """单元：挂着十几处源码锚点，一个代码块都没有。

    锚点在讲「哪一行」，代码块才是读者能当场跑的东西。两样都没有，
    文章就只是把源码位置念了一遍。
    """
    lines = ["# 标题\n", "\n"]
    for i in range(12):
        lines.append(f"这一段引用 `src/backend/foo.c:{i + 10}` 里的实现。\n\n")
    body = "".join(lines)
    module = load_tool()
    path = tmp_path / "index.md"
    path.write_text(body, encoding="utf-8")
    doc = module.load_doc(path, docs_root=tmp_path)
    rules = {s.rule for s in module.check_doc(doc).signals}
    assert "EVID-01" in rules, f"有锚点没代码块没报出来：{rules}"


def test_evd_01_accepts_anchors_with_a_code_block(tmp_path):
    """单元：锚点够多，也带了代码块——不报。

    这条要有反例：它量的是「锚点与代码块是否配平」，不是「有没有代码块」。
    """
    lines = ["# 标题\n", "\n"]
    for i in range(12):
        lines.append(f"这一段引用 `src/backend/foo.c:{i + 10}` 里的实现。\n\n")
    lines.append("```c\nint main(void) { return 0; }\n```\n")
    body = "".join(lines)
    module = load_tool()
    path = tmp_path / "index.md"
    path.write_text(body, encoding="utf-8")
    doc = module.load_doc(path, docs_root=tmp_path)
    rules = {s.rule for s in module.check_doc(doc).signals}
    assert "EVID-01" not in rules, f"有代码块还报证据不足：{rules}"


def test_evd_01_flags_a_long_prose_without_facts(tmp_path):
    """单元：两千字的长文里几乎找不到一个能核实的事实。

    散文体裁的证据密度底线：日期、数字、路径、命令，至少得有一两样。
    """
    filler = "这一段话讲的是一件很普通的事情，说起来也没什么难度，"
    filler += "只是需要一点耐心去把它做完，仅此而已。"
    body = "# 标题\n\n" + (filler + "\n\n") * 60
    module = load_tool()
    path = tmp_path / "index.md"
    path.write_text(body, encoding="utf-8")
    doc = module.load_doc(path, docs_root=tmp_path)
    rules = {s.rule for s in module.check_doc(doc).signals}
    assert "EVID-01" in rules, f"长文没证据没报出来：{rules}"


def test_evd_01_accepts_a_long_prose_with_facts(tmp_path):
    """单元：同样长，但每段都带着日期或数字——不报。

    反例锁定：这条量的是**比例**，不是「有没有数字」。
    """
    body = "# 标题\n\n" + (
        "2026 年 12 月 22 日那一天，第 775 篇文章落齐了，"
        "顺手把上一版的说法改了过来。\n\n") * 60
    module = load_tool()
    path = tmp_path / "index.md"
    path.write_text(body, encoding="utf-8")
    doc = module.load_doc(path, docs_root=tmp_path)
    rules = {s.rule for s in module.check_doc(doc).signals}
    assert "EVID-01" not in rules, f"有事实还报证据不足：{rules}"


def test_pra_01_flags_a_praise_paragraph_without_evidence(tmp_path):
    """单元：一整段在夸人，同段里没有一个数字、路径或日期。"""
    body = ("# 标题\n\n"
            "我觉得你身上有一种难得的东西，那是长久做内核的人才有的手感，"
            "令人羡慕。\n\n"
            "## 小结\n\n正文。\n")
    module = load_tool()
    path = tmp_path / "index.md"
    path.write_text(body, encoding="utf-8")
    doc = module.load_doc(path, docs_root=tmp_path)
    rules = {s.rule for s in module.check_doc(doc).signals}
    assert "PRAISE-01" in rules, f"赞美段没凭据没报出来：{rules}"


def test_pra_01_accepts_a_praise_paragraph_with_a_number(tmp_path):
    """单元：同一段话里带了数字——是夸，但有凭据，不报。

    反例锁定：这条不是「不许赞美」，是「赞美要带凭据」。
    """
    body = ("# 标题\n\n"
            "2026 年你写下的 775 篇文章里，每一篇都留着可核对的出处，"
            "这确实令人羡慕。\n\n"
            "## 小结\n\n正文。\n")
    module = load_tool()
    path = tmp_path / "index.md"
    path.write_text(body, encoding="utf-8")
    doc = module.load_doc(path, docs_root=tmp_path)
    rules = {s.rule for s in module.check_doc(doc).signals}
    assert "PRAISE-01" not in rules, f"赞美段带了凭据还报：{rules}"
