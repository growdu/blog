"""discover.py 的单元测试（详设 §11.1 discover 行）。

覆盖矩阵：
- front matter 各变体：无 FM、FM 无 title、CRLF、非标量值；
- 日期三级优先级（详设 §2.3-1）：override 命中短路 / git 最早提交 /
  兜底 2024-01-01 触发 DISC-201；
- 页面束（index.md）历史路径候选：临时 git 仓库里真实提交，构造
  「历史路径 → 改名」后验证候选命中；
- slug 展平对照 build-knowledge 现状行为（flatten_walk / doc_slug 双对照）；
- DISC-001 占位记录不丢文档；DISC-002 文件名回退；
- 排除规则正反例。

git 相关用例用 subprocess 真实跑 git（git 不可用时整组跳过）；
真实语料只做形状级断言（不做篇数断言——篇数随内容漂移）。
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

from blog_builder.content.discover import (
    FALLBACK_DATE,
    doc_slug,
    fallback_title,
    scan_content,
    split_fm,
)
from blog_builder.content.model import DocumentRecord

REPO = Path(__file__).resolve().parents[2]
DOCS = REPO / "docs"

GIT_MISSING = shutil.which("git") is None
requires_git = pytest.mark.skipif(
    GIT_MISSING, reason="git 不可用，无法构造真实提交历史")

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


# ---------------------------------------------------------------------------
# 夹具小工具
# ---------------------------------------------------------------------------


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _git(repo: Path, *args: str, date: str | None = None) -> None:
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "test")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "test")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    if date:
        env["GIT_AUTHOR_DATE"] = date
        env["GIT_COMMITTER_DATE"] = date
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, text=True, env=env,
    )


def _make_root(tmp_path: Path) -> Path:
    """内容根夹具：``tmp_path/docs``，并在 tmp_path 上 git init。

    **为什么每个夹具都要 init 仓库**：诊断的 ``file`` 字段取仓库相对
    路径；不 init 时，若测试机的 tmp 目录恰好落在某个 git 仓库里
    （实测 /tmp 就可能是），仓库根会解析到别处，``docs/<rel>`` 的期望
    形态就不成立。init 之后仓库根恒为 tmp_path，两种命名路径合流；
    空仓库无历史，日期断言也不受宿主仓库污染。
    """
    root = tmp_path / "docs"
    root.mkdir(parents=True, exist_ok=True)
    if not GIT_MISSING:
        _git(tmp_path, "init", "-q")
    return root


def _by_rel(records: list[DocumentRecord], rel: str) -> DocumentRecord:
    hits = [r for r in records if r.rel_path == rel]
    assert len(hits) == 1, f"期望恰好一篇 {rel!r}，实际 {[r.rel_path for r in records]}"
    return hits[0]


def _diag_files(diags, code: str) -> set[str]:
    return {d.file for d in diags if d.code == code}


def _diag_file_for(rel: str) -> str:
    """诊断 file 字段的期望值：仓库相对（或内容根相对）的 ``docs/<rel>``。

    夹具的内容根都叫 ``docs``（与生产一致），git 仓库根 = tmp_path，
    因此两种命名路径（仓库相对 / 内容根相对）产出同一个字符串。
    """
    return f"docs/{rel}"


def _load_build_knowledge():
    """按现状行为做对照的 build-knowledge.py（tools/ 只读 import）。"""
    tools = str(REPO / "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    spec = importlib.util.spec_from_file_location(
        "_bk_reference_impl", REPO / "tools" / "build-knowledge.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["_bk_reference_impl"] = module
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# front matter 变体（详设 §11.1 discover 行）
# ---------------------------------------------------------------------------


def test_no_front_matter_body_kept_and_title_from_heading(tmp_path):
    """无 FM：fm_raw 空、正文原样、标题取正文首个 heading。"""
    root = _make_root(tmp_path)
    text = "第一段就是正文，没有 front matter。\n\n# 无 FM 标题\n\n后文\n"
    _write(root / "a.md", text)
    records, diags = scan_content(root)
    rec = _by_rel(records, "a.md")
    assert rec.kind == "post"
    assert rec.title == "无 FM 标题"
    assert rec.body == text
    assert rec.fm_raw == {}
    assert rec.description is None
    assert not _diag_files(diags, "DISC-001")
    assert not _diag_files(diags, "DISC-002")


def test_fm_without_title_falls_to_heading_not_filename(tmp_path):
    """FM 无 title：标题走正文 heading，不算文件名回退（无 DISC-002）。"""
    root = _make_root(tmp_path)
    _write(root / "a.md", "---\ndescription: 只有描述\n---\n\n# 正文标题\n")
    records, diags = scan_content(root)
    rec = _by_rel(records, "a.md")
    assert rec.title == "正文标题"
    assert rec.description == "只有描述"
    assert rec.fm_raw == {"description": "只有描述"}
    assert not _diag_files(diags, "DISC-002")


def test_fm_crlf_line_endings(tmp_path):
    """CRLF 文件：fm 解析与值清洗不漂移。

    磁盘上的 ``\\r\\n`` 在读取时就被 universal-newline 翻译成 ``\\n``
    （``Path.read_text`` 与 sync-hexo 的 ``open(filepath, encoding=...)``
    同为 ``newline=None``，语义一致）；split_fm 的 ``\\r?\\n`` 变体是为
    内存中的 CRLF 字符串准备的（见 test_split_fm_matches_sync_behavior）。
    """
    root = _make_root(tmp_path)
    text = (
        "---\r\n"
        'title: "CRLF 文章"\r\n'
        "short_title: abc\r\n"
        "description:\r\n"
        "  缩进标量值\r\n"
        "---\r\n"
        "\r\n"
        "# 正文\r\n"
        "第二行\r\n"
    )
    _write(root / "a.md", text)
    assert b"\r\n" in (root / "a.md").read_bytes()   # 磁盘上确实是 CRLF
    records, diags = scan_content(root)
    rec = _by_rel(records, "a.md")
    assert rec.title == "CRLF 文章"
    assert rec.description == "缩进标量值"
    # fm 标量逐字透传（引号保留、无 \r 残留）
    assert rec.fm_raw["title"] == '"CRLF 文章"'
    assert rec.fm_raw["short_title"] == "abc"
    # 正文 = fm 块之后的部分（读取时 CRLF 已翻译成 LF，与 sync-hexo 一致）
    assert rec.body == "\n# 正文\n第二行\n"
    assert not _diag_files(diags, "DISC-001")


def test_fm_non_scalar_values_are_not_invented(tmp_path):
    """非标量值：列表形态不进 fm_raw（标量透传契约）；内联列表按标量
    原样透传；标题取到的是裸标量原文，不发明结构。"""
    root = _make_root(tmp_path)
    _write(root / "a.md", (
        "---\n"
        "tags:\n"
        "  - 标签甲\n"
        "  - \"标签乙\"\n"
        "categories: [数学, 教材]\n"
        "title: [这不是, 标量]\n"
        "---\n"
        "\n"
        "正文\n"
    ))
    records, _ = scan_content(root)
    rec = _by_rel(records, "a.md")
    # 块列表不是标量——fm_raw 里没有它（内容列表属 PR-4 的模型字段）
    assert "tags" not in rec.fm_raw
    # 内联列表与裸非标量都按标量原文透传（passthrough_block 的取值链）
    assert rec.fm_raw["categories"] == "[数学, 教材]"
    assert rec.title == "[这不是, 标量]"


def test_fm_title_quote_variants_match_sync_semantics(tmp_path):
    """标题三种取值形态：双引号转义、单引号 '' 转义、裸标量注释。"""
    root = _make_root(tmp_path)
    _write(root / "a.md", '---\ntitle: "AI 能\\"创造\\"吗？"\n---\n正文\n')
    _write(root / "b.md", "---\ntitle: 'it''s 甲'\n---\n正文\n")
    _write(root / "c.md", "---\ntitle: 裸标题 # 注释不算\n---\n正文\n")
    records, _ = scan_content(root)
    assert _by_rel(records, "a.md").title == 'AI 能"创造"吗？'
    assert _by_rel(records, "b.md").title == "it's 甲"
    assert _by_rel(records, "c.md").title == "裸标题"


def test_split_fm_matches_sync_behavior_for_edge_shapes():
    """split_fm 的边界形态逐条对照 sync-hexo 原实现（无 YAML 依赖）。"""
    import importlib.util as _ilu
    spec = _ilu.spec_from_file_location(
        "_sh_reference_impl", REPO / "tools" / "sync-hexo.py")
    sh = _ilu.module_from_spec(spec)
    sys.modules["_sh_reference_impl"] = sh
    spec.loader.exec_module(sh)
    cases = [
        "---\ntitle: x\n---\nbody",
        "---\r\ntitle: x\r\n---\r\nbody",
        "---\n---\nbody",          # 空 fm
        "no fm\n---\nrule\n",      # 开头不是 ---
        "---abc\nbody\n",          # --- 不是独立一行
        "---\ntitle: 未闭合\nbody",  # 闭不上块
    ]
    for content in cases:
        assert split_fm(content) == sh.split_fm(content), repr(content)


# ---------------------------------------------------------------------------
# 日期三级优先级（详设 §2.3-1）
# ---------------------------------------------------------------------------


@requires_git
def test_date_override_short_circuits_git(tmp_path):
    """覆盖表命中即短路：文件真实提交于 2023，覆盖值 2020 生效。"""
    root = _make_root(tmp_path)
    _write(root / "a.md", "# 甲\n")
    _write(root / "b.md", "# 乙\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "c1", date="2023-05-01 10:20:30 +0800")
    records, diags = scan_content(
        root, {"a.md": "2020-01-02 03:04:05"})
    overridden = _by_rel(records, "a.md")
    assert overridden.date == "2020-01-02 03:04:05"
    assert overridden.date_source == "override"
    # 同仓库无覆盖的另一篇照走 git
    from_git = _by_rel(records, "b.md")
    assert from_git.date == "2023-05-01 10:20:30"
    assert from_git.date_source == "git"
    assert not _diag_files(diags, "DISC-201")


@requires_git
def test_date_from_git_is_earliest_across_all_branches(tmp_path):
    """git 命中：--all 全分支最早提交 + 去偏移墙钟字符串。"""
    root = _make_root(tmp_path)
    _write(root / "a.md", "# 甲\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "晚的", date="2024-05-01 10:00:00 +0800")
    # 另一分支上更早的提交（作者日期可早于主线）——证明 --all 生效；
    # 不切回也没关系：日期推导用的是全分支历史
    _git(tmp_path, "checkout", "-q", "-b", "older")
    _write(root / "a.md", "# 甲（修订）\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "早的", date="2023-01-01 08:00:00 +0800")
    records, diags = scan_content(root)
    rec = _by_rel(records, "a.md")
    assert rec.date == "2023-01-01 08:00:00"
    assert rec.date_source == "git"
    assert not _diag_files(diags, "DISC-201")


@requires_git
def test_date_fallback_2024_disc201_for_uncommitted_doc(tmp_path):
    """兜底：已提交仓库里的未提交新文档 → 2024-01-01 + DISC-201。"""
    root = _make_root(tmp_path)
    _write(root / "old.md", "# 旧的\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "c1", date="2023-05-01 10:20:30 +0800")
    # 新文档不提交——「未提交即构建」会被钉住的那个已知陷阱
    _write(root / "new.md", "# 新的\n")
    records, diags = scan_content(root)
    rec = _by_rel(records, "new.md")
    assert rec.date == FALLBACK_DATE
    assert rec.date_source == "fallback"
    assert _diag_file_for("new.md") in _diag_files(diags, "DISC-201")
    committed = _by_rel(records, "old.md")
    assert committed.date == "2023-05-01 10:20:30"
    assert committed.date_source == "git"


def test_date_fallback_without_git_repo(tmp_path, monkeypatch):
    """内容根不在 git 仓库里：全部落到兜底并报 DISC-201（不炸扫描）。

    真实「目录不在任何仓库里」在测试机上造不出来（/tmp 本身就可能是
    仓库），这里直接钉住 ``_repo_root_of`` 的 None 分支——scan_content
    对 None 的处理（跳过 git、走兜底）才是被测语义。
    """
    root = _make_root(tmp_path)
    _write(root / "a.md", "---\ntitle: 甲\n---\n正文\n")
    monkeypatch.setattr(
        "blog_builder.content.discover._repo_root_of", lambda root_dir: None)
    records, diags = scan_content(root)
    rec = _by_rel(records, "a.md")
    assert rec.date == FALLBACK_DATE
    assert rec.date_source == "fallback"
    assert _diag_file_for("a.md") in _diag_files(diags, "DISC-201")


@requires_git
def test_date_override_stands_alone_without_git(tmp_path):
    """覆盖表在无 git 历史时也生效（命中即短路，不查 git）。"""
    root = _make_root(tmp_path)  # 有仓库但无提交
    _write(root / "a.md", "---\ntitle: 甲\n---\n正文\n")
    records, diags = scan_content(root, {"a.md": "2025-08-09 12:00:00"})
    rec = _by_rel(records, "a.md")
    assert rec.date == "2025-08-09 12:00:00"
    assert rec.date_source == "override"
    assert not _diag_files(diags, "DISC-201")


# ---------------------------------------------------------------------------
# 页面束（index.md）历史路径候选（照抄 git_date 的候选清单）
# ---------------------------------------------------------------------------


@requires_git
def test_page_bundle_uses_parent_single_file_history(tmp_path):
    """单文件 → 页面束改名：index.md 候选命中 docs/<parent>.md 的最早提交。"""
    root = _make_root(tmp_path)
    _write(root / "bundle.md", "# 页面束\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "单文件时期", date="2023-03-01 08:00:00 +0800")
    # 改名成页面束（dir/index.md），提交日期更晚
    (root / "bundle").mkdir()
    os.rename(root / "bundle.md", root / "bundle" / "index.md")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "转页面束", date="2024-06-01 09:00:00 +0800")
    records, diags = scan_content(root)
    rec = _by_rel(records, "bundle/index.md")
    assert rec.date == "2023-03-01 08:00:00"   # 改名前的历史路径命中
    assert rec.date_source == "git"
    assert not _diag_files(diags, "DISC-201")
    # 展平 slug 用的是页面束目录名（flatten_walk 语义）
    assert rec.flat_slug == "bundle"


@requires_git
def test_page_bundle_hits_repo_root_period_candidate(tmp_path):
    """候选的第二种形态：仓库根时期的 <parent>.md（无 docs/ 前缀）。"""
    root = _make_root(tmp_path)
    _write(tmp_path / "bundle.md", "# 根目录时期\n")   # 仓库根（docs/ 之外）
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "根目录时期", date="2022-01-01 06:30:00 +0800")
    (root / "bundle").mkdir(parents=True)
    os.rename(tmp_path / "bundle.md", root / "bundle" / "index.md")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "迁入 docs", date="2024-01-02 09:00:00 +0800")
    records, _ = scan_content(root)
    rec = _by_rel(records, "bundle/index.md")
    assert rec.date == "2022-01-01 06:30:00"


# ---------------------------------------------------------------------------
# slug 展平（对照 build-knowledge 现状行为）
# ---------------------------------------------------------------------------


def _build_flatten_fixture(root: Path) -> None:
    """典型 docs/ 目录树：页面束、根级束、html、中文文件名、_index。

    不放 ``foo.html`` + ``foo-html.html`` 展平冲突对——那一条的对照
    语义见 test_flat_slug_collision_keeps_both_records。
    """
    _write(root / "a" / "b" / "index.md", "束\n")
    _write(root / "a" / "index.md", "束\n")
    _write(root / "c" / "foo.html", "<html></html>\n")
    _write(root / "d" / "中文文章.md", "# 中文\n")
    _write(root / "e" / "index.html", "<html></html>\n")
    _write(root / "foo.md", "根级\n")
    _write(root / "foo.htm", "根级\n")
    _write(root / "_index.md", "---\ntitle: 索引\n---\n")
    _write(root / "a" / "_index.md", "---\ntitle: 子索引\n---\n")


def test_flat_slug_matches_build_knowledge_flatten_walk(tmp_path):
    """flat_slug 与 build-knowledge.flatten_walk 双向对照逐条相等。"""
    root = _make_root(tmp_path)
    _build_flatten_fixture(root)
    records, _ = scan_content(root)
    bk = _load_build_knowledge()
    reference = {rel: flat for flat, rel in bk.flatten_walk(root).items()}
    mine = {r.rel_path: r.flat_slug for r in records if r.kind != "index"}
    assert mine == reference
    # _index.* 不进语料：kind=index 且 flat_slug 恒空
    for rel in ("_index.md", "a/_index.md"):
        rec = _by_rel(records, rel)
        assert rec.kind == "index"
        assert rec.flat_slug == ""
    # 关键条目的直断言（中文 slug 前置准备；flatten_walk 的四条规则）
    assert _by_rel(records, "a/b/index.md").flat_slug == "a/b"
    assert _by_rel(records, "a/index.md").flat_slug == "a"
    assert _by_rel(records, "c/foo.html").flat_slug == "c/foo-html"
    assert _by_rel(records, "d/中文文章.md").flat_slug == "d/中文文章"
    assert _by_rel(records, "e/index.html").flat_slug == "e/index-html"
    # .htm 走 html 同一条规则：展平时补 -html 后缀
    assert _by_rel(records, "foo.htm").flat_slug == "foo-html"
    assert _by_rel(records, "foo.md").flat_slug == "foo"


def test_flat_slug_collision_keeps_both_records(tmp_path):
    """``foo.html`` 与 ``foo-html.html`` 展平到同一个 slug。

    原实现（flatten_walk 返回 dict）在冲突时**后者静默覆盖**，只剩一篇；
    DocumentRecord 逐文档产出，两篇记录都在（冲突检出属 plan/validate
    域的 permalink 冲突检查，不在 discover）。"""
    root = _make_root(tmp_path)
    _write(root / "c" / "foo.html", "<html></html>\n")
    _write(root / "c" / "foo-html.html", "<html></html>\n")
    records, _ = scan_content(root)
    assert _by_rel(records, "c/foo.html").flat_slug == "c/foo-html"
    assert _by_rel(records, "c/foo-html.html").flat_slug == "c/foo-html"
    bk = _load_build_knowledge()
    reference = bk.flatten_walk(root)
    assert reference == {"c/foo-html": "c/foo.html"}  # 原实现确实静默覆盖


def test_doc_slug_matches_build_knowledge_verbatim():
    """doc_slug（知识树文章 id）与 build-knowledge 原实现逐条相等。"""
    bk = _load_build_knowledge()
    cases = [
        ("source-tracks/postgresql/L03-storage/learning-path/04-x", "L03"),
        ("source-tracks/postgresql/L03-storage", "L03-storage"),
        ("source-tracks/postgresql/pgsql_page", "L03-storage"),
        ("db/foo/bar", "db"),
        ("foo/bar", "db"),
        ("source-tracks/only-one", "only-one"),
        ("", "x"),
    ]
    for rel_flat, stage_dir in cases:
        assert doc_slug(rel_flat, stage_dir) == bk.doc_slug(rel_flat, stage_dir), (
            rel_flat, stage_dir)


# ---------------------------------------------------------------------------
# DISC-001：解析失败不丢文档
# ---------------------------------------------------------------------------


def test_unterminated_fm_yields_error_and_placeholder_record(tmp_path):
    """``---`` 开头闭不上块：DISC-001 error + 占位记录（不静默跳过）。"""
    root = _make_root(tmp_path)
    text = "---\ntitle: 丢了\nlayout: false\n\n# 正文标题\n"
    _write(root / "broken.md", text)
    records, diags = scan_content(root)
    # 文档还在：占位记录 = sync-hexo 的实际产出（全文当正文，fm 全空）
    rec = _by_rel(records, "broken.md")
    assert rec.body == text
    assert rec.fm_raw == {}
    assert rec.description is None
    assert rec.title == "正文标题"          # 回退链仍工作（fm 里的 title 读不到）
    errors = [d for d in diags
              if d.code == "DISC-001" and d.file == _diag_file_for("broken.md")]
    assert len(errors) == 1
    assert errors[0].severity == "error"


def test_plain_body_starting_with_rule_is_not_disc001(tmp_path):
    """开头不是独立 ``---`` 行的正文不算解析失败（split_fm 语义）。"""
    root = _make_root(tmp_path)
    _write(root / "a.md", "正文第一行\n\n---\n\n分隔线\n")
    records, diags = scan_content(root)
    rec = _by_rel(records, "a.md")
    assert rec.kind == "post"
    assert not _diag_files(diags, "DISC-001")


def test_unreadable_file_is_placeholder_not_dropped(tmp_path):
    """读不出来（UTF-8 解码失败）：DISC-001 + 占位记录，不静默跳过。"""
    root = _make_root(tmp_path)
    bad = root / "bad.md"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_bytes(b"\xff\xfe\x00not-utf8")
    records, diags = scan_content(root)
    rec = _by_rel(records, "bad.md")       # 文档不丢
    assert rec.body == ""
    assert rec.fm_raw == {}
    errors = [d for d in diags
              if d.code == "DISC-001" and d.file == _diag_file_for("bad.md")]
    assert len(errors) == 1
    assert errors[0].severity == "error"


# ---------------------------------------------------------------------------
# DISC-002：文件名回退
# ---------------------------------------------------------------------------


def test_title_fallback_to_filename_emits_disc002(tmp_path):
    """无 fm title、无 heading：回退文件名 stem + DISC-002。"""
    root = _make_root(tmp_path)
    _write(root / "无标题文章.md", "只有正文，没有标题\n")
    records, diags = scan_content(root)
    rec = _by_rel(records, "无标题文章.md")
    assert rec.title == "无标题文章"
    assert rec.title == fallback_title("无标题文章.md")
    warnings = [d for d in diags
                if d.code == "DISC-002" and d.file == _diag_file_for("无标题文章.md")]
    assert len(warnings) == 1
    assert warnings[0].severity == "warning"


def test_index_bundle_fallback_title_uses_dir_name(tmp_path):
    """fallback_title 的页面束特例：index.md 回退到父目录名。"""
    root = _make_root(tmp_path)
    _write(root / "my-bundle" / "index.md", "只有正文\n")
    records, diags = scan_content(root)
    rec = _by_rel(records, "my-bundle/index.md")
    assert rec.title == "my-bundle"
    assert _diag_file_for("my-bundle/index.md") in _diag_files(diags, "DISC-002")


def test_html_title_from_title_tag_and_fallback(tmp_path):
    """html 标题链：``<title>``（剥内层标签）> 文件名回退 + DISC-002。"""
    root = _make_root(tmp_path)
    _write(root / "with-title.html", "<html><TITLE>甲<b>乙</b></TITLE></html>\n")
    _write(root / "no-title.html", "<html><body>没有 title 标签</body></html>\n")
    records, diags = scan_content(root)
    assert _by_rel(records, "with-title.html").title == "甲乙"
    # 标题回退不加 -html 后缀（那是输出文件名的规则，不是标题的）
    assert _by_rel(records, "no-title.html").title == "no-title"
    assert _diag_file_for("no-title.html") in _diag_files(diags, "DISC-002")
    assert _diag_file_for("with-title.html") not in _diag_files(diags, "DISC-002")


# ---------------------------------------------------------------------------
# kind 判定
# ---------------------------------------------------------------------------


def test_kind_index_for_underscore_index_files(tmp_path):
    root = _make_root(tmp_path)
    _write(root / "_index.md", "---\ntitle: 顶层\n---\n")
    _write(root / "sec" / "_index.html", "<html><title>分节</title></html>\n")
    records, _ = scan_content(root)
    assert _by_rel(records, "_index.md").kind == "index"
    assert _by_rel(records, "sec/_index.html").kind == "index"


def test_kind_page_for_layout_declared_md(tmp_path):
    """fm 声明顶层 ``layout:`` → page（sync-hexo 页面产物的共同形态）。"""
    root = _make_root(tmp_path)
    _write(root / "page.md", "---\ntitle: 独立页\nlayout: false\n---\n正文\n")
    records, _ = scan_content(root)
    assert _by_rel(records, "page.md").kind == "page"
    # 正文里出现 layout: 字样（不是 fm）不影响判定
    _write(root / "plain.md", "---\ntitle: 普通\n---\n文内 layout: 'elk' 字样\n")
    records2, _ = scan_content(root)
    assert _by_rel(records2, "plain.md").kind == "post"


def test_kind_post_for_md_and_html(tmp_path):
    """html 不解析 fm（process_html 从不解析），恒为 post。"""
    root = _make_root(tmp_path)
    _write(root / "post.md", "---\ntitle: 文章\n---\n正文\n")
    _write(root / "post.html", "<html><title>html 文章</title></html>\n")
    records, _ = scan_content(root)
    assert _by_rel(records, "post.md").kind == "post"
    assert _by_rel(records, "post.html").kind == "post"


def test_document_record_is_frozen():
    """详设 §4：字段一律不可变（frozen + slots）。"""
    from dataclasses import FrozenInstanceError
    rec = DocumentRecord(
        rel_path="a.md", kind="post", title="t", date="2024-01-01 00:00:00",
        date_source="fallback", body="b", flat_slug="a")
    with pytest.raises(FrozenInstanceError):
        rec.title = "改不动"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# 排除规则（正反例各一条）
# ---------------------------------------------------------------------------


def test_excluded_engineering_dirs_pruned_case_insensitive(tmp_path):
    """工程目录整棵不进（大小写不敏感）；同树正常文章照常收集。"""
    root = _make_root(tmp_path)
    _write(root / "tests" / "x.md", "# 测试夹具\n")
    _write(root / "sec" / "Frames" / "y.md", "# 抽帧产物\n")
    _write(root / "sec" / "real.md", "# 真文章\n")
    records, _ = scan_content(root)
    rels = {r.rel_path for r in records}
    assert "tests/x.md" not in rels
    assert "sec/Frames/y.md" not in rels
    assert "sec/real.md" in rels


def test_hidden_dirs_and_dot_files_skipped(tmp_path):
    """点前缀目录整棵不进、点前缀文件跳过（sync-hexo 的守卫）。"""
    root = _make_root(tmp_path)
    _write(root / ".pytest_cache" / "README.md", "# 缓存\n")
    _write(root / ".hidden.md", "# 藏起来的\n")
    _write(root / "visible.md", "# 可见\n")
    records, _ = scan_content(root)
    rels = {r.rel_path for r in records}
    assert rels == {"visible.md"}


def test_non_document_extensions_not_collected(tmp_path):
    """扩展名白名单：图片不是文档；.htm 是文档。"""
    root = _make_root(tmp_path)
    _write(root / "img.png", "PNG")
    _write(root / "doc.htm", "<html></html>\n")
    records, _ = scan_content(root)
    assert {r.rel_path for r in records} == {"doc.htm"}


def test_empty_content_root_yields_nothing(tmp_path):
    """空内容根：零记录零诊断，不炸。"""
    root = _make_root(tmp_path)
    records, diags = scan_content(root)
    assert records == []
    assert diags == []


# ---------------------------------------------------------------------------
# 真实语料冒烟（形状级断言，不做篇数断言）
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not DOCS.is_dir(), reason="真实语料 docs/ 不存在")
@requires_git
def test_real_docs_corpus_shape():
    """全量语料形状：标题要么真实、要么有显式回退警告；日期四字段齐全；
    记录按 rel_path 稳定排序；fallback 日期 ⇔ DISC-201。"""
    records, diags = scan_content(DOCS)
    assert records
    rels = [r.rel_path for r in records]
    assert rels == sorted(rels)                       # §4.4 稳定排序
    assert len(set(rels)) == len(rels)                # rel_path 唯一

    disc201 = _diag_files(diags, "DISC-201")
    disc002 = _diag_files(diags, "DISC-002")
    for r in records:
        assert r.kind in ("post", "page", "asset", "index")
        assert DATE_RE.match(r.date), r.date
        assert r.date_source in ("override", "git", "fallback")
        diag_file = f"docs/{r.rel_path}"
        # 日期一致性：落到兜底 ⇔ 有 DISC-201
        assert (r.date_source == "fallback") == (diag_file in disc201)
        # 标题一致性：显式回退警告 ⇒ 标题确实等于文件名回退；反向不成立
        # （fm title 可能恰好与文件名同名，语料里就有），不做双向断言。
        # 形状不变量：每篇有标题，或其文件名回退被显式警告。
        if diag_file in disc002:
            assert r.title == fallback_title(r.rel_path)
        assert r.title != "" or diag_file in disc002
        # flat_slug 形状：index 恒空；其余不再带文档扩展名
        # （stem 里的其他点号——如 pglogical.so.md 的 .so——是名字的一部分）
        if r.kind == "index":
            assert r.flat_slug == ""
        else:
            assert r.flat_slug and not r.flat_slug.endswith(
                (".md", ".html", ".htm"))
        # fm_raw 全是字符串（标量透传契约）
        assert all(isinstance(v, str) for v in r.fm_raw.values())


@pytest.mark.skipif(not DOCS.is_dir(), reason="真实语料 docs/ 不存在")
@requires_git
def test_real_corpus_date_overrides_shape():
    """传入真实 date-overrides 表：命中键的记录 date_source=override，
    日期四字段契约不破（discover 不读 data/，表由调用方传入）。"""
    table_path = REPO / "data" / "date-overrides.json"
    if not table_path.is_file():
        pytest.skip("data/date-overrides.json 不存在")
    overrides = json.loads(table_path.read_text(encoding="utf-8"))
    records, _ = scan_content(DOCS, overrides)
    hit = [r for r in records if r.rel_path in overrides]
    assert hit                                        # 真实表至少命中一篇
    for r in hit:
        assert r.date_source == "override"
        assert r.date == overrides[r.rel_path]
        assert DATE_RE.match(r.date)
    for r in records:
        if r.rel_path not in overrides:
            assert r.date_source != "override"


@pytest.mark.skipif(not DOCS.is_dir(), reason="真实语料 docs/ 不存在")
def test_real_corpus_flat_slug_matches_flatten_walk():
    """真实语料的 flat_slug 与 build-knowledge.flatten_walk 全量对照。"""
    records, _ = scan_content(DOCS)
    bk = _load_build_knowledge()
    reference = {rel: flat for flat, rel in bk.flatten_walk(DOCS).items()}
    mine = {r.rel_path: r.flat_slug for r in records if r.kind != "index"}
    assert mine == reference


def test_serialization_shape_is_json_safe():
    """DocumentRecord 可按 dataclass 字段整体序列化（BuildPlan 落盘前置）。"""
    rec = DocumentRecord(
        rel_path="a/b.md", kind="post", title="标题", date="2024-01-01 00:00:00",
        date_source="git", body="正文", flat_slug="a/b",
        fm_raw={"tldr": '"原文"'})
    payload = json.dumps(asdict(rec), ensure_ascii=False, sort_keys=True)
    assert '"rel_path": "a/b.md"' in payload
    assert '"fm_raw"' in payload
