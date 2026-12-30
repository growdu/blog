"""知识元数据树（``data/knowledge/``）的引导与校验契约。

**背景**：``review/specs/2026-12-11-growdu-learning-platform-information-architecture.md``
Phase 0/1——把「合集→系列」体系映射为「合集→系列→文档」元数据树
（``tools/build-knowledge.py`` 引导生成），并建立构建期完整性检查。
Phase 1 的边界：不搬文章源文件、不改 permalink、不生成页面。

**这里守的是三件事**：

1. **校验器能抓住它声称要抓的错**：引用不可解析、source 不存在、
   id/order 重复、语料漏登记/多登记——造坏树逐个验证会红
   （「校验器自己也要能失败」，与源码引用闸门同一元原则）；
2. **真实知识树是绿的**：21 个合集（15 active + 6 archived）、
   130 个系列、741 篇文档登记，引用全部可解析，语料全覆盖；
3. **bootstrap 幂等**：跑两遍输出逐字节一致——引导脚本必须可重放。

HTML 文章的展平逆运算带 ``-html`` 守卫（``ddl同步架构-html.html`` 这类
文件名曾因无条件追加后缀而双向错位），单独一条回归守着。

放在根级 ``tests/``，随 ``site-guard.yml`` 进 CI。
"""

from __future__ import annotations

import importlib.util
import re
import json
import shutil
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "tools" / "build-knowledge.py"
KB = REPO / "data" / "knowledge"
POSTS_DIR = REPO / "source" / "_posts"


def _read(path: Path) -> str:
    return Path(path).read_text(encoding="utf-8")


def _load_tool():
    spec = importlib.util.spec_from_file_location("build_knowledge", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_validate(kb: Path, docs: Path, check_coverage: bool = False) -> int:
    tool = _load_tool()
    argv = ["--kb", str(kb), "--docs", str(docs)]
    if check_coverage:
        argv.append("--check-coverage")
    return tool.cmd_validate(argv)


# --- 1. 最小树夹具 ----------------------------------------------------------


def _make_ok_tree(kb: Path, docs: Path) -> None:
    """一个能通过校验的最小树：1 合集 / 1 系列 / 1 文档。"""
    (kb / "content" / "collections").mkdir(parents=True, exist_ok=True)
    (kb / "content" / "series").mkdir(parents=True, exist_ok=True)
    (kb / "content" / "documents").mkdir(parents=True, exist_ok=True)
    (docs / "source-tracks" / "demo" / "L01").mkdir(parents=True, exist_ok=True)
    (docs / "source-tracks" / "demo" / "L01" / "hello.md").write_text(
        "# hello\n", encoding="utf-8")

    (kb / "platform.json").write_text(
        json.dumps({
            "schema_version": "1.0",
            "platform": {"title": "demo"},
            "routes": {},
            "enums": {"document_role": ["core", "optional", "reference"]},
            "presentation": {},
            "validation": {},
        }, ensure_ascii=False),
        encoding="utf-8")
    (kb / "content" / "collections.json").write_text(
        json.dumps({"items": [
            {"id": "demo", "file": "collections/demo.json",
             "order": 0, "status": "active"},
        ]}, ensure_ascii=False),
        encoding="utf-8")
    (kb / "content" / "collections" / "demo.json").write_text(
        json.dumps({
            "id": "demo",
            "title": "Demo",
            "summary": "一句话",
            "series_order": ["L01"],
            "status": "active",
            "updated_at": "2026-12-11",
        }, ensure_ascii=False),
        encoding="utf-8")
    (kb / "content" / "series" / "demo-L01.json").write_text(
        json.dumps({
            "id": "L01",
            "collection_id": "demo",
            "title": "入门",
            "summary": "从 hello 开始",
            "learning_goal": "学完这一系列，你能跑通第一个 demo",
            "order": 0,
            "status": "active",
            "stages": [
                {"id": "L01.1", "order": 0, "title": "起步",
                 "goal": "跑通第一个页面"},
            ],
        }, ensure_ascii=False),
        encoding="utf-8")
    (kb / "content" / "documents" / "demo-L01.json").write_text(
        json.dumps({
            "series_id": "L01",
            "collection_id": "demo",
            "items": [
                {"id": "hello", "title": "Hello",
                 "source": "docs/source-tracks/demo/L01/hello.md",
                 "permalink": "/2026/01/01/hello/",
                 "order": 0, "role": "core", "status": "published",
                 "summary": "问候与开始",
                 "stage_id": "L01.1",
                 "spine": True},
            ],
        }, ensure_ascii=False),
        encoding="utf-8")


# --- 2. 校验器能抓住它声称要抓的错 ------------------------------------------


def test_the_validator_passes_a_wellformed_tree(tmp_path):
    kb = tmp_path / "kb"
    docs = tmp_path / "docs"
    _make_ok_tree(kb, docs)
    assert _run_validate(kb, docs) == 0, "最小合规树校验失败 —— 校验器太严"


def test_the_validator_catches_a_missing_source_file(tmp_path):
    kb = tmp_path / "kb"
    docs = tmp_path / "docs"
    _make_ok_tree(kb, docs)
    (docs / "source-tracks" / "demo" / "L01" / "hello.md").unlink()
    assert _run_validate(kb, docs) == 1, "source 不存在竟然通过了"


def test_the_validator_catches_an_unknown_series(tmp_path):
    kb = tmp_path / "kb"
    docs = tmp_path / "docs"
    _make_ok_tree(kb, docs)
    coll = json.loads((kb / "content" / "collections" / "demo.json")
                      .read_text(encoding="utf-8"))
    coll["series_order"] = ["L01", "L99"]
    (kb / "content" / "collections" / "demo.json").write_text(
        json.dumps(coll, ensure_ascii=False), encoding="utf-8")
    assert _run_validate(kb, docs) == 1, "series_order 引用不存在的系列竟然通过"


def test_the_validator_catches_a_collection_id_mismatch(tmp_path):
    kb = tmp_path / "kb"
    docs = tmp_path / "docs"
    _make_ok_tree(kb, docs)
    series = json.loads((kb / "content" / "series" / "demo-L01.json")
                        .read_text(encoding="utf-8"))
    series["collection_id"] = "other"
    (kb / "content" / "series" / "demo-L01.json").write_text(
        json.dumps(series, ensure_ascii=False), encoding="utf-8")
    assert _run_validate(kb, docs) == 1, "collection_id 与所属合集不一致竟然通过"


def test_the_validator_catches_a_duplicate_document_order(tmp_path):
    kb = tmp_path / "kb"
    docs = tmp_path / "docs"
    _make_ok_tree(kb, docs)
    (docs / "source-tracks" / "demo" / "L01" / "second.md").write_text(
        "# second\n", encoding="utf-8")
    reg = json.loads((kb / "content" / "documents" / "demo-L01.json")
                     .read_text(encoding="utf-8"))
    reg["items"].append({
        "id": "second", "title": "Second",
        "source": "docs/source-tracks/demo/L01/second.md",
        "permalink": "/2026/01/02/second/",
        "order": 0, "role": "core", "status": "published",
    })
    (kb / "content" / "documents" / "demo-L01.json").write_text(
        json.dumps(reg, ensure_ascii=False), encoding="utf-8")
    assert _run_validate(kb, docs) == 1, "文档 order 重复竟然通过"


def test_the_validator_catches_corpus_coverage_gaps(tmp_path):
    """登记与语料的双向对照：登记指向语料之外的文件要红。

    语料由 ``docs_corpus + classify`` 按传入的 docs 根生成 —— tmp 树登记
    了 ``demo/L01/hello``，而 tmp 语料里没有这篇文章，覆盖检查应当报
    「登记指向语料之外」。**不能把 docs 指到真实仓库**：夹具写文件会
    污染真实语料（2026-12-11 踩过：写进了 docs/source-tracks/demo/，
    真树校验跟着红）。
    """
    kb = tmp_path / "kb"
    docs = tmp_path / "docs"
    _make_ok_tree(kb, docs)
    reg_path = kb / "content" / "documents" / "demo-L01.json"
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    reg["items"].append({
        "id": "ghost", "title": "Ghost",
        "source": "docs/source-tracks/demo/L01/ghost.md",
        "permalink": "/2026/01/03/ghost/",
        "order": 10, "role": "core", "status": "published",
    })
    reg_path.write_text(json.dumps(reg, ensure_ascii=False), encoding="utf-8")
    assert _run_validate(kb, docs) == 1, "登记指向语料之外的文件竟然通过"


# --- 3. 真实知识树 ----------------------------------------------------------


def test_the_real_knowledge_tree_validates():
    """真实树：引用全部可解析、语料全覆盖（只读 docs/，CI 上能跑）。"""
    assert _run_validate(KB, REPO / "docs", check_coverage=True) == 0, (
        "data/knowledge 校验失败 —— 先跑 bootstrap 或修引用")


def test_the_real_tree_covers_every_current_and_archived_track():
    """19 条当前合集（active）+ 6 条历史合集（archived）都得在。"""
    index = json.loads((KB / "content" / "collections.json")
                       .read_text(encoding="utf-8"))
    items = index["items"]
    assert len(items) == 25, (
        "合集条目 {} 条 —— 应为 25（19 active + 6 archived）".format(len(items)))
    active = [i for i in items if i["status"] == "active"]
    archived = [i for i in items if i["status"] == "archived"]
    assert len(active) == 19 and len(archived) == 6, (
        "active/archived 分布不对：{} / {}".format(len(active), len(archived)))
    for item in items:
        path = KB / "content" / item["file"]
        assert path.is_file(), "合集文件缺失：{}".format(path)


def test_the_series_topic_maps_cover_every_document_once():
    """主题策展（``series_topics``）要盖住系列里每一篇非主线的文章。

    系列页的主题分层（build-knowledge.py pages）照这份策展渲染 ——
    漏了一篇，读者在那页就少一个入口；一篇进两组，就出现两次。
    构建器会在渲染前拦一遍（渲染失败比静默缺一篇好），这里在 CI 上
    用同一套规则再钉一次，不依赖构建链有没有跑。

    主线条目（``spine``）与没有子阶段的条目（如 ``-html`` 美化版）
    不要求入组 —— 它们有各自的呈现位置。
    """
    tool = _load_tool()
    checked = 0
    for cpath in sorted((KB / "content" / "collections").glob("*.json")):
        coll = json.loads(cpath.read_text(encoding="utf-8"))
        if "__error__" in coll:
            continue
        for sid, cfg in (coll.get("series_topics") or {}).items():
            reg = json.loads((KB / "content" / "documents" /
                              "{}-{}.json".format(coll["id"], sid))
                             .read_text(encoding="utf-8"))
            items = [it for it in reg.get("items") or []
                     if it.get("status") != "draft"]
            problems = tool._validate_topic_map(cfg, items,
                                                "{}-{}".format(coll["id"], sid))
            assert not problems, (
                "主题策展与登记条目对不上：\n  " + "\n  ".join(problems))
            checked += 1
    assert checked >= 1, "一个主题策展都没查到 —— series_topics 是不是被冲掉了？"


def test_html_description_from_head(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "tools"))
    from docsource import html_description

    tag = '<META content=" A &amp; B " name="Description">'
    assert html_description(f"<head>{tag}</head>") == "A & B"
    assert html_description(f"<head></head><body>{tag}</body>") == ""


def test_the_html_article_inverse_flattening_regression():
    """``ddl同步架构-html.html`` 这类文件名的展平逆运算回归。

    第二次迭代的 bug：``_flat_from_file`` 无条件追加 ``-html``，让
    「stem 本来就以 -html 结尾」的文件名加倍成 ``-html-html``，三篇
    HTML 文章的双向对照全部错位。守卫带同一组真实文件名。
    """
    tool = _load_tool()
    # .html 文件：stem 已以 -html 结尾 → 不重复追加
    assert tool._flat_from_file(
        "source-tracks/postgresql/L14-replication-logical/"
        "ddl同步架构-html.html") == (
        "source-tracks/postgresql/L14-replication-logical/"
        "ddl同步架构-html")
    # 普通 md/html 照常
    assert tool._flat_from_file("a/b/hello.md") == "a/b/hello"
    assert tool._flat_from_file("a/b/page.html") == "a/b/page-html"
    assert tool._flat_from_file("a/b/index.md") == "a/b"


# --- 4. bootstrap 幂等 ------------------------------------------------------


def test_the_bootstrap_is_idempotent(tmp_path):
    """跑两遍输出逐字节一致 —— 引导脚本必须可重放。

    需要 ``source/_posts/``（permalink 从 sync 产物里取）—— CI 上
    没有构建产物，跳过；本地与部署机都有。
    """
    if not POSTS_DIR.is_dir():
        pytest.skip("还没有 sync 产物（source/_posts 不存在）")

    tool = _load_tool()
    out_a = tmp_path / "a"
    out_b = tmp_path / "b"
    assert tool.cmd_bootstrap(["--out", str(out_a)]) == 0
    assert tool.cmd_bootstrap(["--out", str(out_b)]) == 0

    def snapshot(root: Path) -> dict[str, str]:
        return {
            p.relative_to(root).as_posix(): p.read_text(encoding="utf-8")
            for p in sorted(root.rglob("*.json"))
        }

    assert snapshot(out_a) == snapshot(out_b), (
        "bootstrap 跑两遍结果不一致 —— 引导不是确定性的")


def test_the_bootstrap_tree_matches_the_committed_structure(tmp_path):
    """引导产物的**结构**与入库的知识树一致；编辑字段只查存在。

    分两层守：结构字段（id/标题/简介/状态/系列顺序——由规则表决定）
    必须逐字节一致；编辑字段（subtitle/scope/prerequisites/related_
    collections/migration_note）是**就地策展**的手工内容——引导器
    重跑不能复现它们，也**不许冲掉它们**（那会静默丢掉策展）。
    需要 ``source/_posts/``，CI 上跳过。
    """
    if not POSTS_DIR.is_dir():
        pytest.skip("还没有 sync 产物（source/_posts 不存在）")

    tool = _load_tool()
    out = tmp_path / "boot"
    assert tool.cmd_bootstrap(["--out", str(out)]) == 0

    EDITORIAL = ("subtitle", "scope", "prerequisites", "outcomes",
                 "related_collections", "updated_at", "migration_note")

    def files(root: Path) -> dict[str, str]:
        return {
            p.relative_to(root).as_posix(): p.read_text(encoding="utf-8")
            for p in sorted(root.rglob("*.json"))
        }

    committed = files(KB / "content")
    fresh = files(out)
    assert set(committed) == set(fresh), (
        "文件集不一致：{}".format(sorted(set(committed) ^ set(fresh))[:5]))

    for rel in committed:
        c_doc = json.loads(committed[rel])
        f_doc = json.loads(fresh[rel])
        if rel.startswith("collections/"):
            structural = ("id", "title", "summary", "status", "series_order",
                          "recommended_start_series", "audience", "outcomes")
            for key in structural:
                assert c_doc.get(key) == f_doc.get(key), (
                    "{} 的结构字段 {} 漂移：树 {!r} vs 引导 {!r}".format(
                        rel, key, c_doc.get(key), f_doc.get(key)))
            for key in EDITORIAL:
                assert key in c_doc, (
                    "{} 缺编辑字段 {} —— 策展内容被冲掉了".format(rel, key))
        else:
            # series/documents 目前没有编辑字段，整文件必须一致
            assert committed[rel] == fresh[rel], (
                "{} 的内容漂移了".format(rel))


def test_the_bootstrap_preserves_curated_series_topics(tmp_path):
    """重跑引导不许冲掉 ``series_topics`` 这类就地策展的合集字段。

    合集 JSON 的编辑字段靠 bootstrap 的**就地保留清单**活下来：真实重跑
    时 ``--out`` 指向已有的树，保留清单读上一次的产物再回填。只测
    collections/*.json —— series/documents 的既知漂移（ai-tools-L2 等）
    是另一笔账，不在这里混着看。

    引导要从 sync 产物里取 permalink（没有就直接退出），CI 上没有
    产物 —— 跳过，与上面两条引导测试同一个口径。
    """
    if not POSTS_DIR.is_dir():
        pytest.skip("还没有 sync 产物（source/_posts 不存在）")
    out = tmp_path / "boot"
    shutil.copytree(KB / "content", out)
    assert _load_tool().cmd_bootstrap(["--out", str(out)]) == 0

    committed_colls = {
        p.name: json.loads(p.read_text(encoding="utf-8"))
        for p in sorted((KB / "content" / "collections").glob("*.json"))
    }
    fresh_colls = {
        p.name: json.loads(p.read_text(encoding="utf-8"))
        for p in sorted((out / "collections").glob("*.json"))
    }
    assert set(committed_colls) == set(fresh_colls)
    for name, c_doc in committed_colls.items():
        f_doc = fresh_colls[name]
        for key, value in c_doc.items():
            assert f_doc.get(key) == value, (
                "{} 的字段 {} 重跑引导后变了：{!r} → {!r}".format(
                    name, key, value, f_doc.get(key)))


# --- 5. runtime：面包屑索引与文章页模板（Phase 2） --------------------------


def test_the_runtime_emitter_builds_the_breadcrumb_index(tmp_path):
    """runtime 把已发布文档编译成 permalink → 合集/系列 索引。

    只收 active 合集的 published 文档；键的归一口径 = 前导斜杠 + 去尾斜杠
    （与模板里 '/' + page.url 对齐）。
    """
    tool = _load_tool()
    kb = tmp_path / "kb"
    docs = tmp_path / "docs"
    data_out = tmp_path / "_data"
    _make_ok_tree(kb, docs)

    # 追加一篇 draft：不进索引
    reg_path = kb / "content" / "documents" / "demo-L01.json"
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    reg["items"].append({
        "id": "draft-doc", "title": "Draft",
        "source": "docs/source-tracks/demo/L01/draft.md",
        "permalink": "/2026/01/04/draft/",
        "order": 10, "role": "optional", "status": "draft",
    })
    reg_path.write_text(json.dumps(reg, ensure_ascii=False), encoding="utf-8")

    rc = tool.cmd_runtime(["--kb", str(kb), "--out", str(data_out)])
    assert rc == 0, "runtime 发射器失败"
    index = json.loads((data_out / "knowledge-breadcrumb.json")
                       .read_text(encoding="utf-8"))["pages"]
    assert "/2026/01/01/hello" in index, "已发布文档没进索引"
    entry = index["/2026/01/01/hello"]
    assert entry["collection_title"] == "Demo"
    assert entry["series_id"] == "L01"
    # 系列链接指向系列独立页（第三级），合集页锚点只作回退
    assert entry["series_url"] == "/learning/demo/L01/", "系列链接没指独立页"
    assert entry["series_anchor_url"] == "/learning/demo/#stage-L01", (
        "回退锚点不对")
    assert "/2026/01/04/draft" not in index, "draft 文档不该进索引"


def test_the_runtime_index_carries_the_neighbouring_series(tmp_path):
    """文章页的「上一系列 / 下一系列」按合集的 series_order 给出。"""
    tool = _load_tool()
    kb = tmp_path / "kb"
    docs = tmp_path / "docs"
    data_out = tmp_path / "_data"
    _make_ok_tree(kb, docs)
    # 加第二个系列与它的文档
    (docs / "source-tracks" / "demo" / "L02").mkdir(parents=True, exist_ok=True)
    (docs / "source-tracks" / "demo" / "L02" / "second.md").write_text(
        "# second\n", encoding="utf-8")
    coll_path = kb / "content" / "collections" / "demo.json"
    coll = json.loads(coll_path.read_text(encoding="utf-8"))
    coll["series_order"] = ["L01", "L02"]
    coll_path.write_text(json.dumps(coll, ensure_ascii=False), encoding="utf-8")
    (kb / "content" / "series" / "demo-L02.json").write_text(
        json.dumps({"id": "L02", "collection_id": "demo", "title": "进阶",
                    "summary": "再进一步", "learning_goal": "再进一步",
                    "order": 10, "status": "active"}, ensure_ascii=False),
        encoding="utf-8")
    (kb / "content" / "documents" / "demo-L02.json").write_text(
        json.dumps({"series_id": "L02", "collection_id": "demo", "items": [
            {"id": "second", "title": "Second",
             "source": "docs/source-tracks/demo/L02/second.md",
             "permalink": "/2026/01/02/second/", "order": 0,
             "role": "core", "status": "published"}]},
            ensure_ascii=False), encoding="utf-8")

    assert tool.cmd_runtime(["--kb", str(kb), "--out", str(data_out)]) == 0
    index = json.loads((data_out / "knowledge-breadcrumb.json")
                       .read_text(encoding="utf-8"))["pages"]
    first = index["/2026/01/01/hello"]
    assert first["prev_series"] is None, "第一个系列不该有上一个"
    assert first["next_series"]["url"] == "/learning/demo/L02/", (
        "下一系列没按 series_order 给出")
    second = index["/2026/01/02/second"]
    assert second["prev_series"]["url"] == "/learning/demo/L01/", (
        "上一个系列没按 series_order 给出")
    assert second["next_series"] is None, "最后一个系列不该有下一个"


def test_the_runtime_index_carries_the_reading_progress(tmp_path):
    """文章页的「第 N / M 章」：position/total 按登记顺序给出。

    留存优化方案 §5.1：连续主线文章要有「当前进度」。口径与 prev/next
    一致 —— 只数 status=published 且登记了 permalink 的条目，
    draft（或没写 permalink 的登记）不占位，不然读者会读到虚高的总数。
    """
    tool = _load_tool()
    kb = tmp_path / "kb"
    docs = tmp_path / "docs"
    data_out = tmp_path / "_data"
    _make_ok_tree(kb, docs)
    # 同系列再加一篇 published、一篇 draft：draft 不进排位
    reg_path = kb / "content" / "documents" / "demo-L01.json"
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    reg["items"].append({
        "id": "second", "title": "Second",
        "source": "docs/source-tracks/demo/L01/second.md",
        "permalink": "/2026/01/02/second/",
        "order": 10, "role": "core", "status": "published",
    })
    reg["items"].append({
        "id": "draft-doc", "title": "Draft",
        "source": "docs/source-tracks/demo/L01/draft.md",
        "permalink": "/2026/01/03/draft/",
        "order": 20, "role": "optional", "status": "draft",
    })
    reg_path.write_text(json.dumps(reg, ensure_ascii=False), encoding="utf-8")

    assert tool.cmd_runtime(["--kb", str(kb), "--out", str(data_out)]) == 0
    index = json.loads((data_out / "knowledge-breadcrumb.json")
                       .read_text(encoding="utf-8"))["pages"]
    hello = index["/2026/01/01/hello"]
    assert hello["position"] == 1 and hello["total"] == 2, (
        "第一篇的排位应该是 1/2 —— draft 不该占位")
    second = index["/2026/01/02/second"]
    assert second["position"] == 2 and second["total"] == 2, (
        "第二篇的排位应该是 2/2")
    assert "/2026/01/03/draft" not in index, "draft 不进索引"


def test_the_post_breadcrumb_reads_the_runtime_index():
    """文章页模板：读运行时索引、渲染三级面包屑。"""
    detail = _read(REPO / "themes/matery/layout/_partial/post-detail.ejs")
    assert "knowledge-breadcrumb" in detail, (
        "文章页没有读面包屑索引 —— 三级导航缺文档级")
    assert "post-breadcrumb" in detail, "文章页没有面包屑导航标记"
    css = Path(REPO / "themes/matery/source/css/post.css").read_text(
        encoding="utf-8")
    assert ".post-breadcrumb" in css, "面包屑没有样式"


def test_the_post_breadcrumb_degrades_without_the_snapshot():
    """快照缺失时面包屑**静默降级**，不许抛异常。

    2026-12-11 部署事故：CI 漏了 ``build-knowledge.py runtime``，快照
    缺失时 ``_kbTry`` 对 null 取下标抛异常，hexo 把整个文章页留成空页，
    期号检查（check-episode-block）当场红、部署连挂八次。守卫必须有。
    """
    detail = _read(REPO / "themes/matery/layout/_partial/post-detail.ejs")
    assert "!_kbIndex" in detail, (
        "_kbTry 没守 null 快照 —— 快照缺失会让文章页整页渲染失败")
    assert "run: npm run build:public" in _read(REPO / ".github/workflows/deploy-site.yml")
    sync = json.loads(_read(REPO / "package.json"))["scripts"]["sync"]
    assert sync.index("build-knowledge.py runtime") < sync.index("build-knowledge.py pages")


def test_the_post_page_links_to_the_series_page_and_its_neighbours():
    """文章页的「系列」指系列独立页，并给出前后系列。"""
    detail = _read(REPO / "themes/matery/layout/_partial/post-detail.ejs")
    assert "_kbEntry.series_url" in detail, "文章页的系列链接没指系列独立页"
    assert "post-series-sibling" in detail, "文章页缺前后系列导航"
    css = Path(REPO / "themes/matery/source/css/post.css").read_text(
        encoding="utf-8")
    assert ".post-series-sibling" in css, "前后系列没有样式"


# --- 6. 系列独立页(Phase 2 收尾) --------------------------------------------


def test_the_pages_mode_generates_series_pages(tmp_path):
    """pages 子命令:每个系列一页,含面包屑/文档路线/前后系列/返回入口。"""
    tool = _load_tool()
    kb = tmp_path / "kb"
    docs = tmp_path / "docs"
    out = tmp_path / "learning"
    _make_ok_tree(kb, docs)
    assert tool.cmd_pages(["--kb", str(kb), "--out", str(out)]) == 0

    page = out / "demo" / "L01" / "index.md"
    assert page.is_file(), "系列页没有生成"
    text = page.read_text(encoding="utf-8")
    assert "# L01 · 入门" in text, "系列页缺标题"
    assert "学完这一系列" in text, "系列页缺学习目标"
    assert "### L01.1 · 起步" in text, "子阶段分组没有渲染"
    assert '<a id="stage-L01.1"></a>' in text, "子阶段没有锚点"
    assert "学完能做什么：跑通第一个页面" in text, "子阶段目标没有渲染"
    assert "★ [Hello](/2026/01/01/hello/) — 问候与开始" in text, (
        "主线标记或摘要没有渲染")
    assert "其它材料" not in text or "### 其它材料" in text, (
        "分组渲染异常")
    assert "返回 Demo 合集" in text and "浏览全部合集" in text, (
        "系列页缺返回/总览入口")


def test_series_mirror_mount_includes_links_in_curated_markdown(tmp_path, monkeypatch):
    tool = _load_tool()
    import site_root
    monkeypatch.setattr(site_root, "site_root", lambda *_: "/blog")
    kb, out = tmp_path / "kb", tmp_path / "learning"
    _make_ok_tree(kb, tmp_path / "docs")
    path = kb / "content" / "collections" / "demo.json"
    coll = json.loads(path.read_text(encoding="utf-8"))
    coll["series_topics"] = {"L01": {"boundary": "[另一个合集](/learning/other/) · [本节](#here)"}}
    path.write_text(json.dumps(coll), encoding="utf-8")
    assert tool.cmd_pages(["--kb", str(kb), "--out", str(out)]) == 0
    text = (out / "demo" / "L01" / "index.md").read_text(encoding="utf-8")
    assert "](/blog/learning/other/)" in text and "](#here)" in text
    assert "](/blog/2026/01/01/hello/)" in text and "/blog/blog/" not in text


def test_the_series_page_carries_the_completion_status(tmp_path, monkeypatch):
    """系列页给「共 N 篇 · 最新一篇发布于 X」（留存优化方案 阶段A）。

    日期来自 ``source/_posts`` 的 front matter（sync 把 date-overrides /
    git 日期都算好了）—— 这里用一份临时 posts 目录钉住匹配口径：
    permalink 反查键 = 解码形态、去尾斜杠，与 cmd_runtime 同一规矩。
    没跑 sync（posts 目录不存在）时整行不出现，不许编日期。
    """
    tool = _load_tool()
    kb = tmp_path / "kb"
    docs = tmp_path / "docs"
    out = tmp_path / "learning"
    _make_ok_tree(kb, docs)
    posts = tmp_path / "posts"
    posts.mkdir()
    (posts / "hello.md").write_text(
        "---\ntitle: Hello\ndate: 2026-01-01 10:00:00\n---\n\n# hello\n",
        encoding="utf-8")
    monkeypatch.setattr(tool, "POSTS_DIR", posts)

    assert tool.cmd_pages(["--kb", str(kb), "--out", str(out)]) == 0
    text = (out / "demo" / "L01" / "index.md").read_text(encoding="utf-8")
    assert "> 共 1 篇 · 最新一篇发布于 2026-01-01。" in text, (
        "系列页没有完成状态行，或日期反查没对上 permalink")

    # posts 目录不存在（CI 没跑 sync）→ 整行不出现，不报错
    monkeypatch.setattr(tool, "POSTS_DIR", tmp_path / "nope")
    out2 = tmp_path / "learning2"
    assert tool.cmd_pages(["--kb", str(kb), "--out", str(out2)]) == 0
    text2 = (out2 / "demo" / "L01" / "index.md").read_text(encoding="utf-8")
    assert "最新一篇发布于" not in text2, "没日期数据时不该渲染完成状态行"


def test_the_series_page_marks_roles_and_navigates(tmp_path):
    """role 区分主线/选读;前后系列导航按 series_order。"""
    tool = _load_tool()
    kb = tmp_path / "kb"
    docs = tmp_path / "docs"
    out = tmp_path / "learning"
    _make_ok_tree(kb, docs)
    reg_path = kb / "content" / "documents" / "demo-L01.json"
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    (docs / "source-tracks" / "demo" / "L01" / "second.md").write_text(
        "# second\n", encoding="utf-8")
    reg["items"] = [
        {"id": "hello", "title": "Hello",
         "source": "docs/source-tracks/demo/L01/hello.md",
         "permalink": "/2026/01/01/hello/", "order": 0,
         "role": "core", "status": "published"},
        {"id": "second", "title": "Second",
         "source": "docs/source-tracks/demo/L01/second.md",
         "permalink": "/2026/01/02/second/", "order": 10,
         "role": "optional", "status": "published"},
    ]
    reg_path.write_text(json.dumps(reg, ensure_ascii=False), encoding="utf-8")
    assert tool.cmd_pages(["--kb", str(kb), "--out", str(out)]) == 0
    text = (out / "demo" / "L01" / "index.md").read_text(encoding="utf-8")
    assert "（选读）" in text, "选读文档没有标记"
    assert "主线" in text, "路线段没有主线标识"


def test_a_series_without_substages_renders_a_flat_list(tmp_path):
    """没有子阶段的系列不硬凑分组标题——平铺，不出现「其它材料」。"""
    tool = _load_tool()
    kb = tmp_path / "kb"
    docs = tmp_path / "docs"
    out = tmp_path / "learning"
    _make_ok_tree(kb, docs)
    spath = kb / "content" / "series" / "demo-L01.json"
    series = json.loads(spath.read_text(encoding="utf-8"))
    series.pop("stages")
    spath.write_text(json.dumps(series, ensure_ascii=False), encoding="utf-8")
    assert tool.cmd_pages(["--kb", str(kb), "--out", str(out)]) == 0
    text = (out / "demo" / "L01" / "index.md").read_text(encoding="utf-8")
    assert "其它材料" not in text, "没有子阶段的系列不该出现「其它材料」分组"
    assert "- ★ [Hello](/2026/01/01/hello/)" in text, "文档没有平铺渲染"


def _make_series_level_tree(kb: Path, docs: Path) -> None:
    """没有子阶段、两篇非主线文档的最小树 —— series_groups 的试验台。"""
    _make_ok_tree(kb, docs)
    spath = kb / "content" / "series" / "demo-L01.json"
    series = json.loads(spath.read_text(encoding="utf-8"))
    series.pop("stages")
    spath.write_text(json.dumps(series, ensure_ascii=False), encoding="utf-8")
    (kb / "content" / "documents" / "demo-L01.json").write_text(
        json.dumps({
            "series_id": "L01",
            "collection_id": "demo",
            "items": [
                {"id": "hello", "title": "Hello",
                 "source": "docs/source-tracks/demo/L01/hello.md",
                 "permalink": "/2026/01/01/hello/",
                 "order": 0, "role": "core", "status": "published",
                 "summary": "问候与开始"},
                {"id": "second", "title": "Second",
                 "source": "docs/source-tracks/demo/L01/second.md",
                 "permalink": "/2026/01/02/second/",
                 "order": 10, "role": "core", "status": "published",
                 "summary": "第二步"},
            ],
        }, ensure_ascii=False),
        encoding="utf-8")


def test_a_series_level_topic_map_renders_the_grouped_route(tmp_path):
    """系列级主题策展（``series_groups``）：没有子阶段的系列也能分层。

    llm-dev 接入（2026-12-14 大模型开发展示优化方案第二阶段）：没有
    子阶段的系列用 ``series_groups`` 按推荐阅读顺序出组；顶部统一渲染
    边界/何时读/前置/状态，页尾渲染版本说明。没有子阶段可兜底 ——
    每一篇非主线文档都必须进组（漏一篇由下一条守卫抓）。
    """
    tool = _load_tool()
    kb = tmp_path / "kb"
    docs = tmp_path / "docs"
    out = tmp_path / "learning"
    _make_series_level_tree(kb, docs)
    cpath = kb / "content" / "collections" / "demo.json"
    coll = json.loads(cpath.read_text(encoding="utf-8"))
    coll["series_topics"] = {"L01": {
        "boundary": "只讲 demo 的第一层。",
        "when_to_read": "入门之后马上读。",
        "prerequisites": [{"text": "先读完上一系列", "series": "L01"}],
        "status": "持续补充",
        "versions_note": ["版本提示放这里。"],
        "series_groups": [
            {"title": "起步", "hint": "先读这一篇。",
             "docs": [{"id": "hello", "tag": "起步"}]},
            {"title": "进阶", "hint": "然后读这一篇。",
             "docs": [{"id": "second", "tag": "进阶"}]},
        ],
    }}
    cpath.write_text(json.dumps(coll, ensure_ascii=False), encoding="utf-8")
    assert tool.cmd_pages(["--kb", str(kb), "--out", str(out)]) == 0
    text = (out / "demo" / "L01" / "index.md").read_text(encoding="utf-8")
    assert "**适合何时读**：入门之后马上读。" in text, "何时读没有渲染"
    assert "**内容状态**：持续补充" in text, "内容状态没有渲染"
    assert "**建议先读**：" in text and "](/learning/demo/L01/)" in text, (
        "前置条目没有链到系列页")
    assert "### 起步" in text and "### 进阶" in text, "系列级分组没有渲染"
    assert "- [Hello（起步）](/2026/01/01/hello/) — 问候与开始" in text, (
        "分组内的类型标注或摘要没有渲染")
    assert "## 版本与状态说明" in text, "版本说明没有渲染"
    assert "其它材料" not in text, "系列级分组不该出现「其它材料」"


def test_the_validator_catches_a_series_level_gap(tmp_path):
    """``series_groups`` 漏掉一篇必须失败 —— 没有子阶段可兜底。

    子阶段挂法下，没归到子阶段的条目落「其它材料」；系列级挂法没有
    这层兜底，漏一篇页面就静默少一篇 —— 所以构建直接失败。
    """
    tool = _load_tool()
    kb = tmp_path / "kb"
    docs = tmp_path / "docs"
    out = tmp_path / "learning"
    _make_series_level_tree(kb, docs)
    cpath = kb / "content" / "collections" / "demo.json"
    coll = json.loads(cpath.read_text(encoding="utf-8"))
    coll["series_topics"] = {"L01": {
        "series_groups": [
            {"title": "起步", "docs": [{"id": "hello", "tag": "起步"}]},
        ],
    }}
    cpath.write_text(json.dumps(coll, ensure_ascii=False), encoding="utf-8")
    assert tool.cmd_pages(["--kb", str(kb), "--out", str(out)]) == 1, (
        "series_groups 漏掉一篇竟然通过 —— 页面会静默缺篇")


def test_the_validator_catches_an_unknown_stage_id(tmp_path):
    """文档的 stage_id 必须能在自己系列的子阶段里解析（双向引用一致）。"""
    kb = tmp_path / "kb"
    docs = tmp_path / "docs"
    _make_ok_tree(kb, docs)
    reg_path = kb / "content" / "documents" / "demo-L01.json"
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    reg["items"][0]["stage_id"] = "L01.9"
    reg_path.write_text(json.dumps(reg, ensure_ascii=False), encoding="utf-8")
    assert _run_validate(kb, docs) == 1, "stage_id 指向不存在的子阶段竟然通过"


def test_the_validator_catches_a_duplicate_substage_order(tmp_path):
    """同一系列里子阶段 order 不能重复（渲染次序要有唯一依据）。"""
    kb = tmp_path / "kb"
    docs = tmp_path / "docs"
    _make_ok_tree(kb, docs)
    spath = kb / "content" / "series" / "demo-L01.json"
    series = json.loads(spath.read_text(encoding="utf-8"))
    series["stages"].append({"id": "L01.2", "order": 0, "title": "再来一段",
                              "goal": ""})
    spath.write_text(json.dumps(series, ensure_ascii=False), encoding="utf-8")
    assert _run_validate(kb, docs) == 1, "子阶段 order 重复竟然通过"


def test_the_article_page_has_series_prev_next():
    """文章页有系列感知的上下篇(按登记顺序,非时间序)。"""
    detail = _read(REPO / "themes/matery/layout/_partial/post-detail.ejs")
    assert "post-series-nav" in detail, "文章页缺系列上下篇导航"
    assert "_kbEntry.prev" in detail and "_kbEntry.next" in detail, (
        "上下篇没有读索引的 prev/next")
    css = Path(REPO / "themes/matery/source/css/post.css").read_text(
        encoding="utf-8")
    assert ".post-series-nav" in css, "系列上下篇没有样式"


def test_the_article_page_shows_progress_and_tames_time_prev_next():
    """文章页：系列导航里给「第 N / M 章」；有系列出口时不渲染时间序上下篇。

    留存优化方案 §5.1：连续主线文章的出口是 上一章/下一章/当前进度/
    返回系列，且「不以随机推荐作为主要出口」。时间序 prev-next（全站按
    时间，与系列无关）只在**没有**系列出口的页面（历史合集、视频页）
    兜底渲染。
    """
    detail = _read(REPO / "themes/matery/layout/_partial/post-detail.ejs")
    assert "_kbEntry.position" in detail and "_kbEntry.total" in detail, (
        "系列导航没有渲染阅读进度（position/total）")
    assert "post-series-nav__pos" in detail, "进度行没有挂 post-series-nav__pos 类"
    assert re.search(
        r"<% if \(!\(_kbEntry && \(_kbEntry\.prev \|\| _kbEntry\.next\)\)\)\ { %>"
        r"\s*<%- partial\('_partial/prev-next'\) %>",
        detail), (
        "时间序上下篇没有挂在「无系列出口」的条件后面 —— 它不该和系列"
        "导航同时出现（一页两组上一篇/下一篇）")
    css = Path(REPO / "themes/matery/source/css/post.css").read_text(
        encoding="utf-8")
    assert ".post-series-nav__pos" in css, "进度行没有样式"
