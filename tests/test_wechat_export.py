"""公众号导出器（tools/export-wechat.py）的测试。

覆盖设计 §10 的验收面：元数据顺序与状态过滤、ID/source 冲突、丢源、
路径穿越拒绝；front matter/标题/表格/引用/代码/HTML/图表的转换与诊断；
图片相对路径、百分号与空格文件名、同名冲突、外链图片；链接映射与锚点；
字数统计、限额、贪心分篇；manifest 稳定性、--check 只读、退出码。

fixtures 是临时目录里的一棵迷你仓库（docs/ + data/knowledge + _config.yml），
CLI 以模块方式加载后把 REPO_ROOT 指过去。
"""

import importlib.util
import json
import os
import re
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(REPO, "tools", "export-wechat.py")

COLLECTIONS_INDEX = {
    "items": [{"id": "demo", "file": "collections/demo.json", "order": 0,
               "status": "active"}]
}
COLLECTION_DEMO = {
    "id": "demo",
    "title": "演示合集",
    "subtitle": "",
    "summary": "合集摘要",
    "audience": ["工程师"],
    "prerequisites": [],
    "outcomes": ["能跑通导出"],
    "status": "active",
    "series_order": ["L1"],
    "recommended_start_series": "L1",
}
SERIES_DEMO_L1 = {
    "id": "L1",
    "collection_id": "demo",
    "title": "入门",
    "summary": "系列摘要",
    "learning_goal": "学会导出",
    "order": 0,
    "status": "active",
}


def _doc(num, title, status="published", summary="文章摘要", extra=None):
    item = {
        "id": f"L1-doc{num}",
        "title": title,
        "source": f"docs/source-tracks/demo/L1/{num:02d}-article.md",
        "permalink": f"/2026/01/0{num}/source-tracks/demo/L1/{num:02d}-article/",
        "order": (num - 1) * 10,
        "role": "core",
        "status": status,
        "summary": summary,
    }
    if extra:
        item.update(extra)
    return item


ARTICLE_ONE = """---
description: "第一篇的导语"
---

# 01 第一篇

> 开场提示：**注意**这一段是引用。

## 第一节

正文段落，包含 `行内代码` 和 [站内链接](./02-article.md)。

- 列表一
  - 嵌套项
- 列表二

1. 有序一
2. 有序二

```python
def hello():
    print("hi")
```

| 列A | 列B |
| --- | --- |
| 1 | 2 |
"""

ARTICLE_TWO = """---
description: "第二篇的导语"
---

# 02 第二篇

## 第一节

![本地图片](./images/pic%20name.png)

![外链图片](https://cdn.example.com/remote.png)

$$
E = mc^2
$$
"""


def make_repo(tmp_path, docs=None, documents=None, extra=None):
    """搭一棵最小仓库，返回仓库根路径。"""
    docs_dir = tmp_path / "docs" / "source-tracks" / "demo" / "L1"
    docs_dir.mkdir(parents=True)
    (docs_dir / "01-article.md").write_text(
        docs[0] if docs else ARTICLE_ONE, encoding="utf-8")
    (docs_dir / "02-article.md").write_text(
        docs[1] if docs and len(docs) > 1 else ARTICLE_TWO, encoding="utf-8")
    (docs_dir / "images").mkdir(exist_ok=True)
    (docs_dir / "images" / "pic name.png").write_bytes(
        b"\x89PNG\r\n\x1a\n" + b"fake" * 16)

    kb = tmp_path / "data" / "knowledge" / "content"
    for sub in ("collections", "series", "documents"):
        (kb / sub).mkdir(parents=True)
    (kb / "collections.json").write_text(
        json.dumps(COLLECTIONS_INDEX, ensure_ascii=False), encoding="utf-8")
    (kb / "collections" / "demo.json").write_text(
        json.dumps(COLLECTION_DEMO, ensure_ascii=False), encoding="utf-8")
    (kb / "series" / "demo-L1.json").write_text(
        json.dumps(SERIES_DEMO_L1, ensure_ascii=False), encoding="utf-8")
    docs_json = {"series_id": "L1", "collection_id": "demo",
                 "items": documents or [_doc(1, "01 第一篇"), _doc(2, "02 第二篇")]}
    (kb / "documents" / "demo-L1.json").write_text(
        json.dumps(docs_json, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "_config.yml").write_text(
        'url: https://example.com\nroot: /\n', encoding="utf-8")
    if extra:
        extra(tmp_path)
    return tmp_path


def load_cli():
    spec = importlib.util.spec_from_file_location("export_wechat_cli", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def cli():
    return load_cli()


_RUN_SEQ = {"n": 0}


def run_cli(cli, repo, *argv):
    """在指定迷你仓库上跑一次 CLI，返回 (exit_code, 输出根或 None)。

    未显式给 --output 时每次调用分配一个新目录——真实 CLI 生成 run-id
    目录，从不覆盖旧包，测试保持同一纪律。
    """
    cli.REPO_ROOT = str(repo)
    out = [a for a in argv]
    if "--output" not in out:
        _RUN_SEQ["n"] += 1
        outdir = repo / ".wechat-export" / f"run-{_RUN_SEQ['n']}"
        out += ["--output", str(outdir)]
    code = cli.main(list(out))
    idx = out.index("--output")
    return code, repo / out[idx + 1]


def read(outdir, rel):
    return (outdir / rel).read_text(encoding="utf-8")


def find_html(outdir, name):
    """在发布包里找文章 HTML（树内文章在 <collection>/<series>/ 下，
    独立文章在 standalone/ 下——测试不关心具体在哪层）。"""
    hits = list(outdir.rglob(name))
    assert hits, f"{name} 不在发布包里"
    return hits[0].read_text(encoding="utf-8")


def load_json(outdir, name):
    return json.loads(read(outdir, name))


# --- 元数据：顺序、状态过滤、命名 ---------------------------------------------


def test_series_order_and_numbering(cli, tmp_path):
    repo = make_repo(tmp_path)
    code, outdir = run_cli(cli, repo, "--series", "demo:L1")
    assert code == 0
    assert (outdir / "demo/L1/01-article.html").is_file()
    assert (outdir / "demo/L1/02-article.html").is_file()
    assert (outdir / "demo/L1/index.html").is_file()
    html = read(outdir, "demo/L1/01-article.html")
    assert "<title>【演示合集·L1】01 第一篇</title>" in html
    assert "导语：第一篇的导语" in html


def test_unpublished_filtered_and_draft_flag(cli, tmp_path):
    documents = [_doc(1, "01 第一篇"), _doc(2, "02 第二篇", status="draft")]
    repo = make_repo(tmp_path, documents=documents)
    code, outdir = run_cli(cli, repo, "--series", "demo:L1")
    assert code == 0
    manifest = load_json(outdir, "manifest.json")
    paths = [a["path"] for a in manifest["articles"]]
    assert "demo/L1/01-article.html" in paths
    assert not any("02-article" in p for p in paths)
    # 显式包含草稿 → 进入清单并标为 draft
    code, outdir = run_cli(cli, repo, "--series", "demo:L1",
                           "--include-unpublished")
    assert code == 0
    manifest = load_json(outdir, "manifest.json")
    drafts = [a for a in manifest["articles"] if a.get("draft")]
    assert len(drafts) == 1
    assert drafts[0]["path"] == "demo/L1/02-article.html"


def test_inactive_series_excluded_by_default(cli, tmp_path):
    series = dict(SERIES_DEMO_L1, status="archived")
    repo = make_repo(tmp_path)
    (repo / "data/knowledge/content/series/demo-L1.json").write_text(
        json.dumps(series, ensure_ascii=False), encoding="utf-8")
    code, outdir = run_cli(cli, repo, "--series", "demo:L1")
    assert code == 1
    assert not outdir.exists()


def test_duplicate_order_is_error(cli, tmp_path):
    documents = [_doc(1, "01 第一篇"), _doc(2, "02 第二篇", extra={"order": 0})]
    repo = make_repo(tmp_path, documents=documents)
    code, outdir = run_cli(cli, repo, "--series", "demo:L1")
    assert code == 1
    assert not outdir.exists()


def test_duplicate_source_is_error(cli, tmp_path):
    documents = [_doc(1, "01 第一篇"),
                 _doc(2, "02 第二篇", extra={"source": _doc(1, "01 第一篇")["source"]})]
    repo = make_repo(tmp_path, documents=documents)
    code, outdir = run_cli(cli, repo, "--series", "demo:L1")
    assert code == 1


def test_missing_source_is_error(cli, tmp_path):
    documents = [_doc(1, "01 第一篇"), _doc(2, "02 第二篇"),
                 _doc(3, "03 幽灵文章")]
    repo = make_repo(tmp_path, documents=documents)
    code, outdir = run_cli(cli, repo, "--series", "demo:L1")
    assert code == 1
    assert not outdir.exists()


def test_article_path_traversal_rejected(cli, tmp_path):
    repo = make_repo(tmp_path)
    outside = repo / "outside.md"
    outside.write_text("# 外部文件\n", encoding="utf-8")
    code, outdir = run_cli(cli, repo, "--article", "../outside.md")
    assert code == 1


def test_index_page_rejected(cli, tmp_path):
    repo = make_repo(tmp_path)
    (repo / "docs/source-tracks/demo/L1/_index.md").write_text(
        "# 导航\n", encoding="utf-8")
    code, outdir = run_cli(cli, repo, "--article",
                           "docs/source-tracks/demo/L1/_index.md")
    assert code == 1


# --- 正文转换 ----------------------------------------------------------------


def test_conversion_blocks_and_front_matter(cli, tmp_path):
    repo = make_repo(tmp_path)
    code, outdir = run_cli(cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md")
    assert code == 0
    html = find_html(outdir, "01-article.html")
    assert "---" not in html.replace("&mdash;", "")  # front matter 不进正文
    assert "<h2" in html and "<blockquote" in html
    assert "<strong>注意</strong>" in html
    assert "<pre" in html and "print(&quot;hi&quot;)" in html
    assert "<ol>" in html and "<ul>" in html
    # 原生表格保留
    assert "<table" in html
    # 首个 H1 是文章标题：正文不再出现第二个 h1
    assert html.count("<h1>") == 1


def test_body_h1_demoted_when_fm_title_exists(cli, tmp_path):
    doc = """---
title: "front matter 标题"
---

# 正文的 H1

正文。
"""
    repo = make_repo(tmp_path, docs=[doc, ARTICLE_TWO])
    code, outdir = run_cli(cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md")
    assert code == 0
    html = find_html(outdir, "01-article.html")
    # 发布稿标题以母稿 front matter 为准（设计 §2.1），正文 H1 降级为 H2
    assert "front matter 标题</h1>" in html
    assert "正文的 H1</h2>" in html
    report = load_json(outdir, "report.json")
    assert any(d["code"] == "META_TITLE_CONFLICT" for d in report["diagnostics"])


def test_wide_table_downgraded(cli, tmp_path):
    doc = """# 宽表

| 名字 | 说明 | 备注 | 另一列 | 第五列 |
| --- | --- | --- | --- | --- |
| a | b | c | d | e |
"""
    repo = make_repo(tmp_path, docs=[doc, ARTICLE_TWO])
    code, outdir = run_cli(cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md")
    assert code == 0
    report = load_json(outdir, "report.json")
    codes = [d["code"] for d in report["diagnostics"]]
    assert "TABLE_DOWNGRADED" in codes
    html = find_html(outdir, "01-article.html")
    assert "<table" not in html  # 降级后不残留原生表格
    assert "<strong>名字</strong>" in html


def test_mermaid_blocked_and_placeholder(cli, tmp_path):
    doc = """# 有图的文章

## 一节

```mermaid
graph TB
  A --> B
```
"""
    repo = make_repo(tmp_path, docs=[doc, ARTICLE_TWO])
    code, outdir = run_cli(cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md")
    assert code == 1
    report = load_json(outdir, "report.json")
    errors = [d for d in report["diagnostics"] if d["code"] == "CONVERT_DIAGRAM_UNSUPPORTED"]
    assert errors and errors[0]["line"] == 5
    html = find_html(outdir, "01-article.html")
    assert "graph TB" not in html  # 图源码绝不进正文
    assert "【待人工处理】此处有一张 mermaid 图" in html


def test_raw_html_flagged(cli, tmp_path):
    doc = """# 有 HTML 的文章

<div style="color:red">彩色的块</div>

正文。
"""
    repo = make_repo(tmp_path, docs=[doc, ARTICLE_TWO])
    code, outdir = run_cli(cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md")
    assert code == 1
    report = load_json(outdir, "report.json")
    assert any(d["code"] == "CONVERT_RAW_HTML" for d in report["diagnostics"])
    html = find_html(outdir, "01-article.html")
    assert '<div style="color:red">' not in html


def test_math_block_warns_but_text_survives(cli, tmp_path):
    repo = make_repo(tmp_path)
    code, outdir = run_cli(cli, repo, "--article", "docs/source-tracks/demo/L1/02-article.md")
    assert code == 0
    report = load_json(outdir, "report.json")
    assert any(d["code"] == "MATH_BLOCK" for d in report["diagnostics"])
    html = find_html(outdir, "02-article.html")
    assert "E = mc^2" in html  # 公式文本保留，等人工决定是否贴图


# --- 图片资源 ----------------------------------------------------------------


def test_local_image_hash_named_and_copied(cli, tmp_path):
    repo = make_repo(tmp_path)
    code, outdir = run_cli(cli, repo, "--article", "docs/source-tracks/demo/L1/02-article.md")
    assert code == 0
    # 文章在知识树里 → 落在 demo/L1/ 下
    assets = list((outdir / "demo" / "L1" / "assets").glob("*.png"))
    assert len(assets) == 1
    assert re.match(r"^[0-9a-f]{16}\.png$", assets[0].name)
    html = read(outdir, "demo/L1/02-article.html")
    assert f'src="assets/{assets[0].name}"' in html
    manifest = load_json(outdir, "manifest.json")
    art = [a for a in manifest["articles"] if a["path"].endswith("02-article.html")][0]
    rec = art["assets"][0]
    assert rec["source"].endswith("pic name.png")
    assert rec["kind"] == "local"


def test_external_image_warns_not_downloaded(cli, tmp_path):
    repo = make_repo(tmp_path)
    code, outdir = run_cli(cli, repo, "--article", "docs/source-tracks/demo/L1/02-article.md")
    assert code == 0
    report = load_json(outdir, "report.json")
    assert any(d["code"] == "ASSET_EXTERNAL" for d in report["diagnostics"])
    html = read(outdir, "demo/L1/02-article.html")
    assert 'src="https://cdn.example.com/remote.png"' in html


def test_image_inside_code_fence_not_touched(cli, tmp_path):
    doc = """# 代码里的伪图片

```markdown
![alt](./images/not-a-real-image.png)
```
"""
    repo = make_repo(tmp_path, docs=[doc, ARTICLE_TWO])
    code, outdir = run_cli(cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md")
    assert code == 0
    html = find_html(outdir, "01-article.html")
    assert "not-a-real-image" in html  # 原样在代码块里，未解析也未报错
    report = load_json(outdir, "report.json")
    assert not any(d["code"] == "ASSET_NOT_FOUND" for d in report["diagnostics"])


def test_missing_image_errors(cli, tmp_path):
    doc = """# 缺图的文章

![不存在](./images/ghost.png)
"""
    repo = make_repo(tmp_path, docs=[doc, ARTICLE_TWO])
    code, outdir = run_cli(cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md")
    assert code == 1
    report = load_json(outdir, "report.json")
    assert any(d["code"] == "ASSET_NOT_FOUND" for d in report["diagnostics"])


# --- 链接 --------------------------------------------------------------------


def test_internal_link_mapped_to_site_url(cli, tmp_path):
    repo = make_repo(tmp_path)
    code, outdir = run_cli(cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md")
    assert code == 0
    html = find_html(outdir, "01-article.html")
    assert 'href="https://example.com/2026/01/02/source-tracks/demo/L1/02-article/"' in html
    assert not re.search(r'href="\./', html)  # 不残留相对链接


def test_unmapped_link_warns(cli, tmp_path):
    doc = """# 链接出界的文章

[不存在的朋友](./ghost-article.md) 和 [站点页](/learning/)。
"""
    repo = make_repo(tmp_path, docs=[doc, ARTICLE_TWO])
    code, outdir = run_cli(cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md",
                           "--base-url", "https://example.com")
    assert code == 0  # 未映射是告警不是错误
    report = load_json(outdir, "report.json")
    assert any(d["code"] == "LINK_UNRESOLVED" and "ghost-article" in d["message"]
               for d in report["diagnostics"])
    html = find_html(outdir, "01-article.html")
    assert 'href="https://example.com/learning/"' in html


def test_anchor_kept_and_missing_anchor_warns(cli, tmp_path):
    doc = """# 锚点文章

跳到 [第一节](./02-article.md#第一节)，跳到 [不存在的节](./02-article.md#幽灵)。
"""
    repo = make_repo(tmp_path, docs=[doc, ARTICLE_TWO])
    code, outdir = run_cli(cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md")
    assert code == 0
    report = load_json(outdir, "report.json")
    assert any(d["code"] == "LINK_ANCHOR_MISSING" and "幽灵" in d["message"]
               for d in report["diagnostics"])
    html = find_html(outdir, "01-article.html")
    assert "02-article/#" in html  # 锚点保留（URL 里百分号编码）


# --- 字数预算与分篇 -----------------------------------------------------------


def test_budget_counts_unicode_and_code(cli):
    from wechat_export import budget

    tokens = [{"type": "paragraph", "children": [
        {"type": "text", "raw": "你好，世界 hi"},
    ]}]
    stats = budget.count(tokens, title="标题四字")
    assert stats.chinese_chars == 5  # 你好世界，加全角逗号
    assert stats.visible_chars == len("你好，世界hi")  # 空白默认不计
    assert stats.title_chars == 4
    assert budget.limit_status(100, None, 0.85) == "unknown"
    assert budget.limit_status(80, 100, 0.85) == "ok"
    assert budget.limit_status(90, 100, 0.85) == "warning"
    assert budget.limit_status(101, 100, 0.85) == "error"


def test_budget_hard_limit_blocks_check_but_exports(cli, tmp_path):
    repo = make_repo(tmp_path)
    args = ["--article", "docs/source-tracks/demo/L1/01-article.md", "--max-chars", "30"]
    code, _ = run_cli(cli, repo, *args, "--check")
    assert code == 1  # --check 非零（设计 §9）
    code, outdir = run_cli(cli, repo, *args)
    assert outdir.exists()  # 普通导出保留包
    assert code == 0  # 未 strict 不阻断
    html = find_html(outdir, "01-article.html")
    assert "超过上限" in html  # 页面里有标红提示


def test_default_char_limit_is_customer_service_quota(cli, tmp_path):
    """不传 --max-chars 时用官方客服口径 50000 字（2026-12-13），并标注来源。"""
    from wechat_export import budget

    assert budget.html_bytes_status(0, 10 * 1024 * 1024, 8 * 1024 * 1024) == "ok"
    assert budget.html_bytes_status(9 * 1024 * 1024, 10 * 1024 * 1024,
                                    8 * 1024 * 1024) == "warning"
    assert budget.html_bytes_status(11 * 1024 * 1024, 10 * 1024 * 1024,
                                    8 * 1024 * 1024) == "error"

    repo = make_repo(tmp_path)
    code, outdir = run_cli(cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md")
    assert code == 0
    manifest = load_json(outdir, "manifest.json")
    limits = manifest["limits"]
    assert limits["max_chars"] == 50000
    assert limits["max_chars_source"] == "official-customer-service"
    assert limits["max_chars_verified_at"] == "2026-12-13"
    report = load_json(outdir, "report.json")
    assert report["config"]["max_chars"] == 50000
    art = report["articles"][0]
    assert art["limit_status"] == "ok"
    assert art["html_bytes"] > 0  # 粘贴正文字节量入报告


def test_over_customer_service_quota_flags_budget(cli, tmp_path):
    """超过 50000 字（缺省口径）→ BUDGET 告警，--check 非零，普通导出保留包。"""
    doc = "# 长文\n\n## 一节\n\n" + "字" * 50100 + "\n"
    repo = make_repo(tmp_path, docs=[doc, ARTICLE_TWO])
    args = ["--article", "docs/source-tracks/demo/L1/01-article.md"]
    code, _ = run_cli(cli, repo, *args, "--check")
    assert code == 1  # 缺省口径超限同样卡 --check
    code, outdir = run_cli(cli, repo, *args)
    assert code == 0
    report = load_json(outdir, "report.json")
    codes = [d["code"] for d in report["diagnostics"]]
    assert "BUDGET_OVER_LIMIT" in codes
    # 消息里标注口径来源，不冒充官方公示
    over = [d for d in report["diagnostics"] if d["code"] == "BUDGET_OVER_LIMIT"][0]
    assert "official-customer-service" in over["message"]


def test_split_suggestions_respect_section_boundaries(cli, tmp_path):
    repo = make_repo(tmp_path)
    code, outdir = run_cli(cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md",
                           "--max-chars", "50", "--split-suggestions")
    assert code == 0
    report = load_json(outdir, "report.json")
    splits = report["articles"][0]["splits"]
    assert len(splits) >= 1
    for part in splits:
        # 建议只落在章节边界；每部分有拟用后缀
        assert part["proposed_suffix"].startswith("（")


def test_single_oversized_section_needs_manual(cli, tmp_path):
    from wechat_export import budget

    big = {"type": "paragraph",
           "children": [{"type": "text", "raw": "字" * 300}]}
    tokens = [
        {"type": "heading", "attrs": {"level": 2},
         "children": [{"type": "text", "raw": "一章"}]},
        big,
    ]
    parts = budget.suggest_splits(tokens, 100)
    assert len(parts) == 1
    assert parts[0].needs_manual_subdivision


def test_global_chapter_numbering_preserved(cli, tmp_path):
    """跨系列全局连续编号（严格递增）是作者的稳定编号：保留，不重排。

    vLLM 合集就是这种形态：L1=01–02、L2=03–04……按系列内序号重排会把
    L2 的「03」抹成「01」，与文件名、站内 URL 错位。
    """
    documents = [_doc(1, "01 一"), _doc(2, "02 二")]
    repo = make_repo(tmp_path, documents=documents)
    # 把元数据标题改成全局编号（系列内序号是 1/2，标题编号是 7/8）
    (repo / "data/knowledge/content/documents/demo-L1.json").write_text(
        json.dumps({"series_id": "L1", "collection_id": "demo",
                    "items": [_doc(1, "07 一"), _doc(2, "08 二")]},
                   ensure_ascii=False), encoding="utf-8")
    code, outdir = run_cli(cli, repo, "--series", "demo:L1")
    assert code == 0
    html1 = find_html(outdir, "01-article.html")
    html2 = find_html(outdir, "02-article.html")
    # 保留元数据编号 07/08；标题文本与母稿 H1（"01 第一篇"）冲突 → 以母稿为准
    assert "【演示合集·L1】07 第一篇" in html1
    assert "【演示合集·L1】08 第二篇" in html2
    report = load_json(outdir, "report.json")
    assert not any(d["code"] == "META_TITLE_NUMBER_CONFLICT"
                   for d in report["diagnostics"])
    # 导读目录与文章页最终标题一致
    digest = read(outdir, "demo/L1/index.html")
    assert "07 第一篇" in digest and "08 第二篇" in digest


def test_unstable_numbering_regenerated_with_warning(cli, tmp_path):
    """编号重复/不递增 → 按 order 重排成连续序号，并出冲突告警。"""
    repo = make_repo(tmp_path)
    (repo / "data/knowledge/content/documents/demo-L1.json").write_text(
        json.dumps({"series_id": "L1", "collection_id": "demo",
                    "items": [_doc(1, "03 一"), _doc(2, "03 二")]},
                   ensure_ascii=False), encoding="utf-8")
    code, outdir = run_cli(cli, repo, "--series", "demo:L1")
    assert code == 0
    html1 = find_html(outdir, "01-article.html")
    html2 = find_html(outdir, "02-article.html")
    # 重排后用系列内序号；标题文本以母稿为准
    assert "【演示合集·L1】01 第一篇" in html1
    assert "【演示合集·L1】02 第二篇" in html2
    report = load_json(outdir, "report.json")
    assert any(d["code"] == "META_TITLE_NUMBER_CONFLICT"
               for d in report["diagnostics"])


# --- 产物纪律：--check 只读、原子写出、strict、manifest ------------------------


def test_check_writes_nothing(cli, tmp_path):
    repo = make_repo(tmp_path)
    outdir = repo / ".wechat-export" / "run"
    code = cli.main(["--article", "docs/source-tracks/demo/L1/01-article.md",
                     "--output", str(outdir), "--check"])
    assert code == 0
    assert not outdir.exists()
    assert not any(p.name.startswith(".wechat-export-tmp") for p in repo.iterdir())


def test_output_dir_must_be_empty(cli, tmp_path):
    repo = make_repo(tmp_path)
    outdir = repo / "out"
    outdir.mkdir()
    (outdir / "junk.txt").write_text("x", encoding="utf-8")
    code = cli.main(["--article", "docs/source-tracks/demo/L1/01-article.md",
                     "--output", str(outdir)])
    assert code == 1


def test_strict_treats_warnings_as_failure(cli, tmp_path):
    doc = """# 宽表

| 名字 | 说明 | 备注 | 另一列 | 第五列 |
| --- | --- | --- | --- | --- |
| a | b | c | d | e |
"""
    repo = make_repo(tmp_path, docs=[doc, ARTICLE_TWO])
    code, _ = run_cli(cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md",
                      "--strict")
    assert code == 1  # TABLE_DOWNGRADED 告警在 strict 下失败


def test_manifest_deterministic_payload(cli, tmp_path):
    repo = make_repo(tmp_path)
    code, outdir = run_cli(cli, repo, "--series", "demo:L1")
    assert code == 0
    m1 = load_json(outdir, "manifest.json")
    code, outdir2 = run_cli(cli, repo, "--series", "demo:L1",
                            "--output", str(repo / ".wechat-export" / "run2"))
    m2 = load_json(outdir2, "manifest.json")
    # 时间字段只在自己身上；内容摘要稳定可复算
    assert m1["articles"] == m2["articles"]
    assert m1["inputs"] == m2["inputs"]
    assert m1["hierarchy"] == m2["hierarchy"]
    assert m1["generated_at"] != m2["generated_at"]


def test_report_sorted_and_stable(cli, tmp_path):
    repo = make_repo(tmp_path)
    code, outdir = run_cli(cli, repo, "--article", "docs/source-tracks/demo/L1/02-article.md")
    report = load_json(outdir, "report.json")
    levels = [d["level"] for d in report["diagnostics"]]
    rank = {"error": 0, "warning": 1, "info": 2}
    assert [rank[lv] for lv in levels] == sorted(rank[lv] for lv in levels)


def test_full_package_structure(cli, tmp_path):
    repo = make_repo(tmp_path)
    code, outdir = run_cli(cli, repo, "--collection", "demo")
    assert code == 0
    assert (outdir / "manifest.json").is_file()
    assert (outdir / "report.json").is_file()
    assert (outdir / "README.md").is_file()
    assert (outdir / "demo/index.html").is_file()
    assert (outdir / "demo/L1/index.html").is_file()
    readme = read(outdir, "README.md")
    assert "公众号" in readme and "上传" in readme
    manifest = load_json(outdir, "manifest.json")
    assert manifest["schema_version"] == 1
    assert manifest["limits"]["max_chars"] == 50000
    assert manifest["limits"]["max_chars_source"] == "official-customer-service"
    assert manifest["limits"]["html_bytes_source"] == "technical-measurement-unofficial"
