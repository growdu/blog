"""公众号导出器（tools/export-wechat.py）的测试。

覆盖设计 §10 的验收面：元数据顺序与状态过滤、ID/source 冲突、丢源、
路径穿越拒绝；front matter/标题/表格/引用/代码/HTML/图表的转换与诊断；
mermaid 渲染与缓存、站外链接收进文末参考链接、外链图片下载；图片相对路径、
百分号与空格文件名、外链图片；链接映射与锚点；
字数统计、限额、贪心分篇；manifest 稳定性、--check 只读、退出码。

fixtures 是临时目录里的一棵迷你仓库（docs/ + data/knowledge + _config.yml），
CLI 以模块方式加载后把 REPO_ROOT 指过去。

测试不碰真网络、不拉起真的 mermaid-cli：`run_cli` 默认带 `--offline`，
真的渲染器被 autouse fixture 拦住；要验证下载的用例自己起本地 HTTP 服务。
"""

import base64
import http.server
import importlib.util
import json
import os
import re
import sys
import threading

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(REPO, "tools", "export-wechat.py")
TOOLS_DIR = os.path.join(REPO, "tools")
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

COLLECTIONS_INDEX = {
    "items": [
        {"id": "demo", "file": "collections/demo.json", "order": 0, "status": "active"}
    ]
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
        docs[0] if docs else ARTICLE_ONE, encoding="utf-8"
    )
    (docs_dir / "02-article.md").write_text(
        docs[1] if docs and len(docs) > 1 else ARTICLE_TWO, encoding="utf-8"
    )
    (docs_dir / "images").mkdir(exist_ok=True)
    (docs_dir / "images" / "pic name.png").write_bytes(
        b"\x89PNG\r\n\x1a\n" + b"fake" * 16
    )

    kb = tmp_path / "data" / "knowledge" / "content"
    for sub in ("collections", "series", "documents"):
        (kb / sub).mkdir(parents=True)
    (kb / "collections.json").write_text(
        json.dumps(COLLECTIONS_INDEX, ensure_ascii=False), encoding="utf-8"
    )
    (kb / "collections" / "demo.json").write_text(
        json.dumps(COLLECTION_DEMO, ensure_ascii=False), encoding="utf-8"
    )
    (kb / "series" / "demo-L1.json").write_text(
        json.dumps(SERIES_DEMO_L1, ensure_ascii=False), encoding="utf-8"
    )
    docs_json = {
        "series_id": "L1",
        "collection_id": "demo",
        "items": documents or [_doc(1, "01 第一篇"), _doc(2, "02 第二篇")],
    }
    (kb / "documents" / "demo-L1.json").write_text(
        json.dumps(docs_json, ensure_ascii=False), encoding="utf-8"
    )
    (tmp_path / "_config.yml").write_text(
        "url: https://example.com\nroot: /\n", encoding="utf-8"
    )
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


@pytest.fixture(autouse=True)
def no_real_mermaid_cli(monkeypatch):
    """测试不拉起真的 mermaid-cli（要 Chrome、要几秒、还看环境）。

    谁没换上假 runner 就走到渲染这条路，这里直接判失败。渲染层会把普通异常
    吞成一条「渲染失败」诊断，所以用 pytest.fail——它抛的不是 Exception 的子类。
    """
    from wechat_export import diagrams

    def must_not_run(*_args, **_kwargs):
        pytest.fail("测试里不该调用真实的 mermaid-cli，请换上假的 runner")

    monkeypatch.setattr(diagrams, "default_runner", must_not_run)


_RUN_SEQ = {"n": 0}


def run_cli(cli, repo, *argv, online=False):
    """在指定迷你仓库上跑一次 CLI，返回 (exit_code, 输出根或 None)。

    未显式给 --output 时每次调用分配一个新目录——真实 CLI 生成 run-id
    目录，从不覆盖旧包，测试保持同一纪律。
    默认带 `--offline`：测试不碰真网络，外链图片原样保留；要验证下载的用例
    传 `online=True` 并自己起一个本地 HTTP 服务。
    """
    cli.REPO_ROOT = str(repo)
    out = [a for a in argv]
    if not online:
        out.append("--offline")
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
    assert "<title>演示合集｜L1.01 第一篇</title>" in html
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
    code, outdir = run_cli(cli, repo, "--series", "demo:L1", "--include-unpublished")
    assert code == 0
    manifest = load_json(outdir, "manifest.json")
    drafts = [a for a in manifest["articles"] if a.get("draft")]
    assert len(drafts) == 1
    assert drafts[0]["path"] == "demo/L1/02-article.html"


def test_inactive_series_excluded_by_default(cli, tmp_path):
    series = dict(SERIES_DEMO_L1, status="archived")
    repo = make_repo(tmp_path)
    (repo / "data/knowledge/content/series/demo-L1.json").write_text(
        json.dumps(series, ensure_ascii=False), encoding="utf-8"
    )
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
    documents = [
        _doc(1, "01 第一篇"),
        _doc(2, "02 第二篇", extra={"source": _doc(1, "01 第一篇")["source"]}),
    ]
    repo = make_repo(tmp_path, documents=documents)
    code, outdir = run_cli(cli, repo, "--series", "demo:L1")
    assert code == 1


def test_missing_source_is_error(cli, tmp_path):
    documents = [_doc(1, "01 第一篇"), _doc(2, "02 第二篇"), _doc(3, "03 幽灵文章")]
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
        "# 导航\n", encoding="utf-8"
    )
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/_index.md"
    )
    assert code == 1


# --- 正文转换 ----------------------------------------------------------------


def test_conversion_blocks_and_front_matter(cli, tmp_path):
    repo = make_repo(tmp_path)
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md"
    )
    assert code == 0
    html = find_html(outdir, "01-article.html")
    assert "---" not in html.replace("&mdash;", "")  # front matter 不进正文
    assert "<h2" in html and "<blockquote" in html
    assert "<strong>注意</strong>" in html
    # 逐行 <p> 形态的代码：print 在行段落里
    assert "print(" in html and '"hi"' in html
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
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md"
    )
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
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md"
    )
    assert code == 0
    report = load_json(outdir, "report.json")
    codes = [d["code"] for d in report["diagnostics"]]
    assert "TABLE_DOWNGRADED" in codes
    html = find_html(outdir, "01-article.html")
    assert "<table" not in html  # 降级后不残留原生表格
    assert "<strong>名字</strong>" in html


def test_edit_history_table_dropped(cli, tmp_path):
    """「编写人/编写内容/编写时间」表是站点核验凭据，公众号读者不关心：整表跳过。"""
    doc = """# 演示表格的文章

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 基于 trunk 源码核验 | 2026-12-04 |

正文第一段。

| 列A | 列B |
| --- | --- |
| 1 | 2 |
"""
    repo = make_repo(tmp_path, docs=[doc, ARTICLE_TWO])
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md", "--offline"
    )
    assert code == 0
    html = find_html(outdir, "01-article.html")
    assert "编写人" not in html and "编写内容" not in html and "编写时间" not in html
    assert "基于 trunk 源码核验" not in html
    assert "<table" in html  # 普通表格照常保留
    assert "<th" in html
    report = load_json(outdir, "report.json")
    # 履历表跳过是常规动作：除 fixture 固有的 META_TITLE_CONFLICT 外无 TABLE 类告警
    assert not any(d["code"].startswith("TABLE_") for d in report["diagnostics"])


def test_code_block_dark_mobile_style(cli, tmp_path):
    """代码块是一张深色卡片：标签栏 + 逐行 <p>（手机端必然分行）+ nbsp 缩进 + Pygments 高亮。

    实测：微信保存剥掉 <pre> 内原始 \n；手机渲染把 <pre> 当行内文本，
    <br/> 与 pre-wrap 均无效拼成一行；&nbsp; 在 <pre> 里不可见但在 <p> 里
    是微信自己生成空白的标准手段。所以逐行 <p> + 缩进实体是唯一全活的形态。
    """
    repo = make_repo(tmp_path)
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md", "--offline"
    )
    assert code == 0
    html = find_html(outdir, "01-article.html")
    assert "background:#0d1117" in html  # 深色卡片底
    assert "overflow-x:auto" in html  # 卡片横向滚动
    # 卡片结构：section > 标签栏 p + 逐行代码 p
    m = re.search(
        r'<section style="[^"]*#0d1117[^"]*"><p style="[^"]*">python</p>'
        r"(.*)</section>",
        html,
        re.S,
    )
    assert m, "代码卡片结构（section > 标签栏 + 逐行 p）不存在"
    body = m.group(1)
    assert body.count("<p ") >= 2  # def/print 两行代码 → 至少两个行 <p>
    assert "<pre" not in body  # 不再依赖 pre
    assert "&nbsp;" in body  # 缩进实体
    assert 'style="color:#FF7B72"' in body  # token 高亮
    assert "[python]" not in html


def test_highlight_per_line_paragraph_with_nbsp_indent():
    """逐行 <p>、行首缩进转 &nbsp;、行中对齐空格转实体；token 高亮原样保留。"""
    sys.path.insert(0, os.path.join(REPO, "tools"))
    from wechat_export.highlight import highlight_code_lines

    code = 'if x:\n\ttabbed()\n    four =  "align"'
    out = highlight_code_lines(code, "python")
    assert out.count("<p ") == 3  # 每行一个段落，尾部空行不算
    assert "&nbsp;&nbsp;&nbsp;&nbsp;" in out  # tab → 4 实体
    assert "&nbsp;&nbsp;&nbsp;&nbsp;<span" in out  # 4 空格缩进 → 4 实体
    assert "&nbsp;&nbsp;" in out  # 对齐/缩进空格全部冻成实体（nowrap 下无折行空位）
    assert "<br/>" not in out and "<pre" not in out  # 不再依赖 br/pre
    assert "white-space:nowrap" in out  # 行段落不折行，长行随卡片横向滚动
    assert 'style="color:#FF7B72"' in out


def test_highlight_unknown_language_falls_back_to_plain_text(cli, tmp_path):
    """pygments 不认识的语言退回转义纯文本，不报错不挡发布。"""
    doc = """# 冷门语言

```wuwu-lang
just some text
```
"""
    repo = make_repo(tmp_path, docs=[doc, ARTICLE_TWO])
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md", "--offline"
    )
    assert code == 0
    html = find_html(outdir, "01-article.html")
    assert "just&nbsp;some&nbsp;text" in html  # 未知语言：纯文本 + 冻结空格
    seg = html[html.find("wuwu-lang") :]
    block = seg[seg.find("</p>") + 4 : seg.find("</section>")]
    # 逐行 <p> 会有（换行结构），但不能出现带颜色的 token 高亮 span
    assert 'style="color:#' not in block


MERMAID_DOC = """# 有图的文章

## 一节

```mermaid
graph TB
  A --> B
```
"""


def test_mermaid_blocked_and_placeholder(cli, tmp_path, monkeypatch):
    """渲不出来的图：报错 + 可见占位并带上原因，图源码绝不进正文。"""
    from wechat_export import diagrams

    monkeypatch.setattr(
        diagrams,
        "default_runner",
        lambda source, out_file, offline=False: (False, "Parse error on line 3"),
    )
    repo = make_repo(tmp_path, docs=[MERMAID_DOC, ARTICLE_TWO])
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md"
    )
    assert code == 1
    report = load_json(outdir, "report.json")
    errors = [
        d for d in report["diagnostics"] if d["code"] == "CONVERT_DIAGRAM_UNSUPPORTED"
    ]
    assert errors and errors[0]["line"] == 5
    assert "Parse error on line 3" in errors[0]["message"]
    html = find_html(outdir, "01-article.html")
    assert "graph TB" not in html  # 图源码绝不进正文
    assert "【待人工处理】此处有一张 mermaid 图没渲染出来" in html
    assert "<img" not in html


def test_mermaid_renders_to_png_and_is_cached(cli, tmp_path, monkeypatch):
    """渲得出来的图变成 assets/ 里的 PNG；同一张图第二次不再渲染。"""
    from wechat_export import diagrams

    rendered = []

    def fake_runner(source, out_file, offline=False):
        rendered.append(source)
        with open(out_file, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n" + b"diagram" * 8)
        return True, ""

    monkeypatch.setattr(diagrams, "default_runner", fake_runner)
    repo = make_repo(tmp_path, docs=[MERMAID_DOC, ARTICLE_TWO])
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md"
    )
    assert code == 0
    pngs = list((outdir / "demo/L1/assets").glob("*.png"))
    assert len(pngs) == 1
    html = find_html(outdir, "01-article.html")
    assert f'src="assets/{pngs[0].name}"' in html
    assert "graph TB" not in html and "待人工处理" not in html
    manifest = load_json(outdir, "manifest.json")
    record = manifest["articles"][0]["assets"][0]
    assert record["kind"] == "diagram"
    # f-string 的表达式部分不能带反斜杠（Python 3.11），先把指纹算出来
    mermaid_src = "graph TB\n  A --> B"
    assert record["source"] == "mermaid:" + diagrams.mermaid_key(mermaid_src)
    # 缓存按源码指纹落在 .wechat-export/cache/：再导一次不再调用渲染器
    assert len(list((repo / ".wechat-export/cache").rglob("*.png"))) == 1
    code, outdir2 = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md"
    )
    assert code == 0
    assert rendered == ["graph TB\n  A --> B"]
    assert f'src="assets/{pngs[0].name}"' in find_html(outdir2, "01-article.html")


def test_check_does_not_render_diagrams(cli, tmp_path):
    """--check 承诺不写任何文件：图表留到正式导出再渲，也不预判它渲不渲得出来。"""
    repo = make_repo(tmp_path, docs=[MERMAID_DOC, ARTICLE_TWO])
    outdir = repo / ".wechat-export" / "run"
    code = cli.main(
        [
            "--article",
            "docs/source-tracks/demo/L1/01-article.md",
            "--output",
            str(outdir),
            "--check",
        ]
    )
    assert code == 0
    assert not (repo / ".wechat-export").exists()


def test_mermaid_error_summary_keeps_the_real_message():
    """诊断里带的是真正有用的几句：报错行 + 出错的文本 + 期望什么，不带 JS 堆栈。"""
    from wechat_export.diagrams import _summarize_error

    stderr = (
        "\n"
        "Error: Evaluation failed: Error: Parse error on line 17:\n"
        '...le"]    CAT -.->|按 (xmin, xmax) 过滤| CD\n'
        "----------------------^\n"
        "Expecting 'SQE', 'DOUBLECIRCLEEND', 'PE'\n"
        "    at Parser2.parseError (/x/mermaid.js:32440:23)\n"
        "    at Diagram.parse (/x/mermaid.js:12432:19)\n"
    )
    assert _summarize_error(stderr, "Generating single mermaid chart") == (
        'Parse error on line 17: ...le"]    CAT -.->|按 (xmin, xmax) 过滤| CD …^ '
        "Expecting 'SQE', 'DOUBLECIRCLEEND', 'PE'"
    )
    # 不带解析细节的报错也去掉外层的包装
    assert (
        _summarize_error(
            "Error: Evaluation failed: TypeError: shapes$1[node2.shape] is not a function\n",
            "",
        )
        == "TypeError: shapes$1[node2.shape] is not a function"
    )
    npm = (
        "npm error code ETARGET\n"
        "npm error notarget No matching version found for @mermaid-js/mermaid-cli@x.\n"
        "npm error notarget In most cases you or one of your dependencies are requesting\n"
        "npm error A complete log of this run can be found in /Users/x/y-debug-0.log\n"
    )
    assert _summarize_error(npm, "") == (
        "notarget No matching version found for @mermaid-js/mermaid-cli@x."
    )
    assert _summarize_error("", "") == "mermaid-cli 没有给出原因"


def test_raw_html_flagged(cli, tmp_path):
    doc = """# 有 HTML 的文章

<div style="color:red">彩色的块</div>

正文。
"""
    repo = make_repo(tmp_path, docs=[doc, ARTICLE_TWO])
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md"
    )
    assert code == 1
    report = load_json(outdir, "report.json")
    assert any(d["code"] == "CONVERT_RAW_HTML" for d in report["diagnostics"])
    html = find_html(outdir, "01-article.html")
    assert '<div style="color:red">' not in html


def test_math_block_warns_but_text_survives(cli, tmp_path):
    repo = make_repo(tmp_path)
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/02-article.md"
    )
    assert code == 0
    report = load_json(outdir, "report.json")
    assert any(d["code"] == "MATH_BLOCK" for d in report["diagnostics"])
    html = find_html(outdir, "02-article.html")
    assert "E = mc^2" in html  # 公式文本保留，等人工决定是否贴图


# --- 图片资源 ----------------------------------------------------------------


def test_local_image_hash_named_and_copied(cli, tmp_path):
    repo = make_repo(tmp_path)
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/02-article.md"
    )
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


def test_external_image_kept_when_offline(cli, tmp_path):
    """不联网时外链图片原样保留并告警——正式导出（联网）才会下载进包。"""
    repo = make_repo(tmp_path)
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/02-article.md"
    )
    assert code == 0
    report = load_json(outdir, "report.json")
    warnings = [
        d
        for d in report["diagnostics"]
        if d["code"] == "ASSET_EXTERNAL" and d["level"] == "warning"
    ]
    assert warnings and "未下载" in warnings[0]["message"]
    html = read(outdir, "demo/L1/02-article.html")
    assert 'src="https://cdn.example.com/remote.png"' in html


PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"remote" * 16


@pytest.fixture
def image_server():
    """本地的图床：/pic.png 给图，/note.txt 给的不是图，其余 404。"""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/pic.png":
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.end_headers()
                self.wfile.write(PNG_BYTES)
            elif self.path == "/note.txt":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"not an image")
            else:
                self.send_error(404)

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield "http://127.0.0.1:{}".format(server.server_address[1])
    server.shutdown()
    server.server_close()


def test_external_image_downloaded_into_package(cli, tmp_path, image_server):
    """外链图片下载进 assets/，正文里换成包内路径；下不到的留可见占位并报错。"""
    inline = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode()
    doc = f"""# 外链图的文章

![能下到的]({image_server}/pic.png)

![行内的]({inline})

![下不到的]({image_server}/missing.png)

![不是图的]({image_server}/note.txt)
"""
    repo = make_repo(tmp_path, docs=[doc, ARTICLE_TWO])
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md", online=True
    )
    assert code == 1  # 下不到的、不是图的两张是 error
    pngs = list((outdir / "demo/L1/assets").glob("*.png"))
    assert len(pngs) == 1  # 两张图内容相同 → 共用同一份文件，清单里仍是两个来源
    assert pngs[0].read_bytes() == PNG_BYTES
    html = find_html(outdir, "01-article.html")
    assert f'src="assets/{pngs[0].name}"' in html
    assert html.count(f'src="assets/{pngs[0].name}"') == 2
    assert f"{image_server}/pic.png" not in html  # 原地址不再留在正文里
    assert (
        f"【待人工处理】外链图片下载失败：{image_server}/missing.png（HTTP 404）"
        in html
    )
    assert (
        f"【待人工处理】外链图片下载失败：{image_server}/note.txt（内容不是可识别的图片）"
        in html
    )
    report = load_json(outdir, "report.json")
    failed = [
        d
        for d in report["diagnostics"]
        if d["code"] == "ASSET_EXTERNAL" and d["level"] == "error"
    ]
    assert len(failed) == 2
    # 清单记着每张图的来源地址，版权与可达性由人工复核
    manifest = load_json(outdir, "manifest.json")
    sources = [a["source"] for a in manifest["articles"][0]["assets"]]
    assert sources == [f"{image_server}/pic.png", inline]
    assert all(a["kind"] == "external" for a in manifest["articles"][0]["assets"])


def test_image_inside_code_fence_not_touched(cli, tmp_path):
    doc = """# 代码里的伪图片

```markdown
![alt](./images/not-a-real-image.png)
```
"""
    repo = make_repo(tmp_path, docs=[doc, ARTICLE_TWO])
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md"
    )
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
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md"
    )
    assert code == 1
    report = load_json(outdir, "report.json")
    assert any(d["code"] == "ASSET_NOT_FOUND" for d in report["diagnostics"])


# --- 链接 --------------------------------------------------------------------


def test_internal_link_mapped_to_site_url(cli, tmp_path):
    repo = make_repo(tmp_path)
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md"
    )
    assert code == 0
    html = find_html(outdir, "01-article.html")
    assert (
        'href="https://example.com/2026/01/02/source-tracks/demo/L1/02-article/"'
        in html
    )
    assert not re.search(r'href="\./', html)  # 不残留相对链接


def test_unmapped_link_warns(cli, tmp_path):
    doc = """# 链接出界的文章

[不存在的朋友](./ghost-article.md) 和 [站点页](/learning/)。
"""
    repo = make_repo(tmp_path, docs=[doc, ARTICLE_TWO])
    code, outdir = run_cli(
        cli,
        repo,
        "--article",
        "docs/source-tracks/demo/L1/01-article.md",
        "--base-url",
        "https://example.com",
    )
    assert code == 0  # 未映射是告警不是错误
    report = load_json(outdir, "report.json")
    assert any(
        d["code"] == "LINK_UNRESOLVED" and "ghost-article" in d["message"]
        for d in report["diagnostics"]
    )
    html = find_html(outdir, "01-article.html")
    assert 'href="https://example.com/learning/"' in html


def test_anchor_kept_and_missing_anchor_warns(cli, tmp_path):
    doc = """# 锚点文章

跳到 [第一节](./02-article.md#第一节)，跳到 [不存在的节](./02-article.md#幽灵)。
"""
    repo = make_repo(tmp_path, docs=[doc, ARTICLE_TWO])
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md"
    )
    assert code == 0
    report = load_json(outdir, "report.json")
    assert any(
        d["code"] == "LINK_ANCHOR_MISSING" and "幽灵" in d["message"]
        for d in report["diagnostics"]
    )
    html = find_html(outdir, "01-article.html")
    assert "02-article/#" in html  # 锚点保留（URL 里百分号编码）


BUNDLE_ALPHA = """# 甲

[md 写法](./beta/index.md)、[html 写法](./beta/index.html)、[目录写法](./beta/)、
[带锚点](./beta/index.md#乙的第二节)、[锚点不存在](./beta/index.html#幽灵)。
"""

BUNDLE_BETA = """# 乙

## 乙的第二节

正文。
"""


def test_bundle_links_resolve_like_the_site_build(cli, tmp_path):
    """页面包里的兄弟链接按站点编译的同一条规则认（sync-hexo 的兄弟兜底）。

    母稿是 <slug>/index.md，发布地址是 <slug>/，作者按那个目录想同系列的
    兄弟，写成 ./<兄弟>/index.md——按文件位置读并不存在。
    """
    documents = [
        _doc(
            1,
            "甲",
            extra={
                "source": "docs/source-tracks/demo/L1/alpha/index.md",
                "permalink": "/2026/01/01/source-tracks/demo/L1/alpha/",
            },
        ),
        _doc(
            2,
            "乙",
            extra={
                "source": "docs/source-tracks/demo/L1/beta/index.md",
                "permalink": "/2026/01/02/source-tracks/demo/L1/beta/",
            },
        ),
    ]

    def bundles(repo):
        for slug, text in (("alpha", BUNDLE_ALPHA), ("beta", BUNDLE_BETA)):
            bundle = repo / "docs/source-tracks/demo/L1" / slug
            bundle.mkdir()
            (bundle / "index.md").write_text(text, encoding="utf-8")

    repo = make_repo(tmp_path, documents=documents, extra=bundles)
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/alpha/index.md"
    )
    assert code == 0
    report = load_json(outdir, "report.json")
    assert not any(d["code"] == "LINK_UNRESOLVED" for d in report["diagnostics"])
    html = find_html(outdir, "01-index.html")
    beta = 'href="https://example.com/2026/01/02/source-tracks/demo/L1/beta/'
    assert html.count(beta) == 5
    # 锚点核对认的是同一个目标：存在的节不报，不存在的才报
    missing = [d for d in report["diagnostics"] if d["code"] == "LINK_ANCHOR_MISSING"]
    assert len(missing) == 1 and "幽灵" in missing[0]["message"]


def test_external_links_move_to_references_at_the_end(cli, tmp_path):
    """站外链接：正文里不留 <a>，只留文字加序号；地址按序号收进文末「参考链接」。"""
    doc = """# 外链的文章

见 [vLLM 文档](https://docs.vllm.ai/en/latest/) 与 [站内](./02-article.md)，
再看 https://github.com/vllm-project/vllm ，重复一次 [同一地址](https://docs.vllm.ai/en/latest/)。
给 [作者写信](mailto:dev@example.com)。
"""
    repo = make_repo(tmp_path, docs=[doc, ARTICLE_TWO])
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md"
    )
    assert code == 0
    html = find_html(outdir, "01-article.html")
    body, separator, refs = html.partition('<section style="margin:32px 0 0;')
    assert separator, "文末没有参考链接区块"
    # 正文里一个站外 <a> 都不剩；站内链接照旧是可点的绝对地址
    assert 'href="https://' not in body.replace('href="https://example.com/', "")
    assert (
        'href="https://example.com/2026/01/02/source-tracks/demo/L1/02-article/"'
        in body
    )
    marker = '<sup style="color:#1a73e8;font-size:12px;">[1]</sup>'
    assert (
        f"vLLM 文档{marker}" in body and f"同一地址{marker}" in body
    )  # 同一地址共用序号
    assert "给 作者写信。" in body and "mailto:" not in html
    # 文字本身就是地址的（裸网址）留在原处，不再收一遍
    assert "https://github.com/vllm-project/vllm" in body
    assert refs.count("<li ") == 1
    assert "[1] vLLM 文档：https://docs.vllm.ai/en/latest/" in refs
    assert "</section>\n</main>" in html  # 导航块是正文的最后一块
    # 「参考链接」与「站内导航块」都是要粘进正文的，都算进字数
    from wechat_export import budget
    from wechat_export.markdown import parse

    refs_chars = len(
        "参考链接"
        + re.sub(r"\s+", "", "[1] vLLM 文档：https://docs.vllm.ai/en/latest/")
    )
    nav_match = re.search(
        r'<section style="margin-top:28px[^"]*">(.*?)</section>', html, re.S
    )
    assert nav_match, "文末应有站内导航块"
    nav_chars = len(re.sub(r"\s+|</?p[^>]*>", "", nav_match.group(1)))
    stats = load_json(outdir, "manifest.json")["articles"][0]["stats"]
    assert stats["visible_chars"] == (
        budget.count(parse(doc)).visible_chars + refs_chars + nav_chars
    )


def test_no_references_section_without_external_links(cli, tmp_path):
    repo = make_repo(tmp_path)
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md"
    )
    assert code == 0
    assert "参考链接" not in find_html(outdir, "01-article.html")


# --- 字数预算与分篇 -----------------------------------------------------------


def test_budget_counts_unicode_and_code(cli):
    from wechat_export import budget

    tokens = [
        {
            "type": "paragraph",
            "children": [
                {"type": "text", "raw": "你好，世界 hi"},
            ],
        }
    ]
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
    args = [
        "--article",
        "docs/source-tracks/demo/L1/01-article.md",
        "--max-chars",
        "30",
    ]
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
    assert (
        budget.html_bytes_status(9 * 1024 * 1024, 10 * 1024 * 1024, 8 * 1024 * 1024)
        == "warning"
    )
    assert (
        budget.html_bytes_status(11 * 1024 * 1024, 10 * 1024 * 1024, 8 * 1024 * 1024)
        == "error"
    )

    repo = make_repo(tmp_path)
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md"
    )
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
    code, outdir = run_cli(
        cli,
        repo,
        "--article",
        "docs/source-tracks/demo/L1/01-article.md",
        "--max-chars",
        "50",
        "--split-suggestions",
    )
    assert code == 0
    report = load_json(outdir, "report.json")
    splits = report["articles"][0]["splits"]
    assert len(splits) >= 1
    for part in splits:
        # 建议只落在章节边界；每部分有拟用后缀
        assert part["proposed_suffix"].startswith("（")


def test_single_oversized_section_needs_manual(cli, tmp_path):
    from wechat_export import budget

    big = {"type": "paragraph", "children": [{"type": "text", "raw": "字" * 300}]}
    tokens = [
        {
            "type": "heading",
            "attrs": {"level": 2},
            "children": [{"type": "text", "raw": "一章"}],
        },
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
        json.dumps(
            {
                "series_id": "L1",
                "collection_id": "demo",
                "items": [_doc(1, "07 一"), _doc(2, "08 二")],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    code, outdir = run_cli(cli, repo, "--series", "demo:L1")
    assert code == 0
    html1 = find_html(outdir, "01-article.html")
    html2 = find_html(outdir, "02-article.html")
    # 保留元数据编号 07/08；标题文本与母稿 H1（"01 第一篇"）冲突 → 以母稿为准
    assert "演示合集｜L1.07 第一篇" in html1
    assert "演示合集｜L1.08 第二篇" in html2
    report = load_json(outdir, "report.json")
    assert not any(
        d["code"] == "META_TITLE_NUMBER_CONFLICT" for d in report["diagnostics"]
    )
    # 导读目录与文章页最终标题一致
    digest = read(outdir, "demo/L1/index.html")
    assert "07 第一篇" in digest and "08 第二篇" in digest


def test_unstable_numbering_regenerated_with_warning(cli, tmp_path):
    """编号重复/不递增 → 按 order 重排成连续序号，并出冲突告警。"""
    repo = make_repo(tmp_path)
    (repo / "data/knowledge/content/documents/demo-L1.json").write_text(
        json.dumps(
            {
                "series_id": "L1",
                "collection_id": "demo",
                "items": [_doc(1, "03 一"), _doc(2, "03 二")],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    code, outdir = run_cli(cli, repo, "--series", "demo:L1")
    assert code == 0
    html1 = find_html(outdir, "01-article.html")
    html2 = find_html(outdir, "02-article.html")
    # 重排后用系列内序号；标题文本以母稿为准
    assert "演示合集｜L1.01 第一篇" in html1
    assert "演示合集｜L1.02 第二篇" in html2
    report = load_json(outdir, "report.json")
    assert any(d["code"] == "META_TITLE_NUMBER_CONFLICT" for d in report["diagnostics"])


def test_unnumbered_series_gets_seq_without_conflict_warning(cli, tmp_path):
    """标题本来就没有编号：补系列内序号是常规动作，不算「编号不稳定」。"""
    documents = [_doc(1, "第一篇"), _doc(2, "第二篇")]
    repo = make_repo(tmp_path, documents=documents)
    code, outdir = run_cli(cli, repo, "--series", "demo:L1")
    assert code == 0
    assert "<title>演示合集｜L1.01 第一篇</title>" in read(
        outdir, "demo/L1/01-article.html"
    )
    report = load_json(outdir, "report.json")
    assert not any(
        d["code"] == "META_TITLE_NUMBER_CONFLICT" for d in report["diagnostics"]
    )


# --- 产物纪律：--check 只读、原子写出、strict、manifest ------------------------


def test_check_writes_nothing(cli, tmp_path):
    repo = make_repo(tmp_path)
    outdir = repo / ".wechat-export" / "run"
    code = cli.main(
        [
            "--article",
            "docs/source-tracks/demo/L1/01-article.md",
            "--output",
            str(outdir),
            "--check",
        ]
    )
    assert code == 0
    assert not outdir.exists()
    assert not any(p.name.startswith(".wechat-export-tmp") for p in repo.iterdir())


def test_output_dir_must_be_empty(cli, tmp_path):
    repo = make_repo(tmp_path)
    outdir = repo / "out"
    outdir.mkdir()
    (outdir / "junk.txt").write_text("x", encoding="utf-8")
    code = cli.main(
        [
            "--article",
            "docs/source-tracks/demo/L1/01-article.md",
            "--output",
            str(outdir),
        ]
    )
    assert code == 1


def test_strict_treats_warnings_as_failure(cli, tmp_path):
    doc = """# 宽表

| 名字 | 说明 | 备注 | 另一列 | 第五列 |
| --- | --- | --- | --- | --- |
| a | b | c | d | e |
"""
    repo = make_repo(tmp_path, docs=[doc, ARTICLE_TWO])
    code, _ = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md", "--strict"
    )
    assert code == 1  # TABLE_DOWNGRADED 告警在 strict 下失败


def test_manifest_deterministic_payload(cli, tmp_path):
    repo = make_repo(tmp_path)
    code, outdir = run_cli(cli, repo, "--series", "demo:L1")
    assert code == 0
    m1 = load_json(outdir, "manifest.json")
    code, outdir2 = run_cli(
        cli,
        repo,
        "--series",
        "demo:L1",
        "--output",
        str(repo / ".wechat-export" / "run2"),
    )
    m2 = load_json(outdir2, "manifest.json")
    # 时间字段只在自己身上；内容摘要稳定可复算
    assert m1["articles"] == m2["articles"]
    assert m1["inputs"] == m2["inputs"]
    assert m1["hierarchy"] == m2["hierarchy"]
    assert m1["generated_at"] != m2["generated_at"]


def test_report_sorted_and_stable(cli, tmp_path):
    repo = make_repo(tmp_path)
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/02-article.md"
    )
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


def test_collection_digest_renders_linked_curation_entries(cli, tmp_path):
    """先修条目可以是带落点的对象（与站点 _linked_meta_entry 同形），不能崩。

    postgresql 合集的先修知识就是这种形状，曾经让 --collection 直接 TypeError。
    """
    collection = dict(
        COLLECTION_DEMO,
        prerequisites=[
            "纯字符串条目",
            {"text": "熟悉 Linux 命令行", "href": "/learning/linux-kernel/"},
            {"text": "先看入门系列", "series": "L1"},
            {"text": "没有落点的对象"},
        ],
    )
    repo = make_repo(tmp_path)
    (repo / "data/knowledge/content/collections/demo.json").write_text(
        json.dumps(collection, ensure_ascii=False), encoding="utf-8"
    )
    code, outdir = run_cli(cli, repo, "--collection", "demo")
    assert code == 0
    html = read(outdir, "demo/index.html")
    assert "先修：纯字符串条目" in html
    assert (
        '<a href="https://example.com/learning/linux-kernel/" '
        'style="color:#1a73e8;">熟悉 Linux 命令行</a>'
    ) in html
    assert (
        '<a href="https://example.com/learning/demo/L1/" '
        'style="color:#1a73e8;">先看入门系列</a>'
    ) in html
    assert "；没有落点的对象" in html


# --- 文末站内导航块（方案 §7.3 固定导航） -------------------------------------


def test_site_nav_block_appended(cli, tmp_path):
    """系列内文章文末有导航块：合集/系列归属 + 上一篇 + 阅读原文引导。"""
    repo = make_repo(tmp_path)
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/02-article.md"
    )
    assert code == 0
    html = find_html(outdir, "02-article.html")
    assert "本文属于「演示合集」合集 · L1《入门》" in html
    assert "上一篇：第一篇" in html
    assert "下一篇：" not in html  # 第二篇是系列末篇，没有下一篇
    assert "完整路线、源码坐标与配套资料见「阅读原文」（growdu.cn）" in html


def test_site_nav_first_article_only_next(cli, tmp_path):
    """系列首篇只有下一篇，没有上一篇。"""
    repo = make_repo(tmp_path)
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/01-article.md"
    )
    assert code == 0
    html = find_html(outdir, "01-article.html")
    assert "下一篇：第二篇" in html
    assert "上一篇：" not in html


def test_no_site_nav_flag_removes_block(cli, tmp_path):
    repo = make_repo(tmp_path)
    code, outdir = run_cli(
        cli,
        repo,
        "--article",
        "docs/source-tracks/demo/L1/01-article.md",
        "--no-site-nav",
    )
    assert code == 0
    html = find_html(outdir, "01-article.html")
    assert "本文属于" not in html
    assert "阅读原文" not in html


def test_draft_article_gets_no_site_nav(cli, tmp_path):
    """当前篇是草稿（不在已发布序列中）时不生成导航块。"""
    repo = make_repo(
        tmp_path,
        documents=[_doc(1, "01 第一篇"), _doc(2, "02 第二篇", status="draft")],
    )
    code, outdir = run_cli(
        cli,
        repo,
        "--article",
        "docs/source-tracks/demo/L1/02-article.md",
        "--include-unpublished",
    )
    assert code == 0
    html = find_html(outdir, "02-article.html")
    assert "本文属于" not in html


def test_standalone_article_gets_no_site_nav(cli, tmp_path):
    """不在知识树上的独立单篇没有系列归属，不生成导航块。"""

    def add_loose(p):
        (p / "docs" / "source-tracks" / "demo" / "L1" / "99-loose.md").write_text(
            '---\ndescription: "游离篇导语"\n---\n\n# 游离篇\n\n正文。\n',
            encoding="utf-8",
        )

    repo = make_repo(tmp_path, extra=add_loose)
    code, outdir = run_cli(
        cli, repo, "--article", "docs/source-tracks/demo/L1/99-loose.md"
    )
    assert code == 0
    hits = list((outdir / "standalone").glob("*.html"))
    assert hits, "游离文章应导出为独立文件"
    assert "本文属于" not in hits[0].read_text(encoding="utf-8")
