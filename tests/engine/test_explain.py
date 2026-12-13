"""explain 命令的冒烟与格式测试（详设 §6.1/§6.2；开发计划 PR-5）。

**测什么**
----------
- 文本输出形状（§6.2 的字段表，permalink 行按 §6.2 注记**不出**）：
  article/title/date(+source)/content_topics(+matched by)/path segments/
  substage/blog views；
- 日期来源三态：override（带原文路径 data/date-overrides.json）与 git
  （真实语料的 724 篇 post 全部 override，git 样本取 _index.md）；
- ``--format json`` 与文本同构（同字段集合）；
- 未知路径 = 用法错误（退出码 2，详设 §6.3）；
- ``blog views`` 的引用清单与视图成员一致（explain 抽查是 §10-2 的
  人工确认输入，这里钉住机器可验证的部分）。

explain 对真实 data/ + docs/ 运行（每次 ~2s：全量扫描 + 组织 + 视图
展开），用例数控制在这个量级。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

#: 抽查样本（§10-2：explain 抽查 ≥10 篇，含页面束、无类别文档、_index.md；
#: 机器断言挑代表，人工过清单看输出）。
SAMPLE_OVERRIDE_POST = "source-tracks/postgresql/L01-main/learning-path/01-build-and-codebase.md"
SAMPLE_GIT_INDEX = "source-tracks/postgresql/_index.md"
SAMPLE_BUNDLE = "source-tracks/llm-dev/L0-job-map/job-map-and-skill-matrix/index.md"


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "blog_builder", *args],
        capture_output=True, text=True, cwd=REPO,
    )


def _explain(rel: str, *extra: str) -> subprocess.CompletedProcess:
    return _run_cli("explain", rel, *extra)


def _parse_text(text: str) -> tuple[dict[str, str], list[str]]:
    """§6.2 文本形状的宽松解析：返回 (字段行, matched by 行)。"""
    fields: dict[str, str] = {}
    matched_by: list[str] = []
    for line in text.splitlines():
        if line.startswith("  matched by:"):
            matched_by.append(line)
            continue
        key, _, value = line.partition(":")
        if key.strip() and value:
            fields[key.strip()] = value.strip()
    return fields, matched_by


@pytest.fixture(scope="module")
def override_text() -> str:
    proc = _explain(SAMPLE_OVERRIDE_POST)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout


@pytest.fixture(scope="module")
def override_fields(override_text) -> tuple[dict[str, str], list[str]]:
    return _parse_text(override_text)


def test_explain_text_fields_for_override_article(override_fields):
    fields, _matched = override_fields
    assert fields["article"] == SAMPLE_OVERRIDE_POST
    assert fields["title"] == "01 编译调试与代码布局"
    assert fields["date"] == ("2026-08-18 15:39:32 (source: override, "
                              "data/date-overrides.json)")
    assert fields["content_topics"] == "learning-path"
    assert fields["path segments"] == "postgresql / L01-main / learning-path"
    assert fields["substage"] == "L01.1"  # 子阶段来自知识树登记 stage_id
    assert fields["blog views"] == "collection/postgresql, journey[p4]"


def test_explain_matched_by_line_points_at_winning_rule(override_fields):
    """v0：topics 与 path_segments 同源（同一条获胜规则）——两条
    matched by 相同，指向规则文件 + 规则位置 + 谓词原文。"""
    _fields, matched = override_fields
    assert len(matched) == 2 and matched[0] == matched[1]
    assert "organization-rules-v0.json: rules[245]" in matched[0]
    assert '"source-tracks/postgresql/L01-main/learning-path/"' in matched[0]


def test_explain_git_sourced_index_file():
    proc = _explain(SAMPLE_GIT_INDEX)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    fields, matched = _parse_text(proc.stdout)
    assert fields["article"] == SAMPLE_GIT_INDEX
    assert fields["date"].endswith("(source: git)")  # 无 override，走 git 最早提交
    assert fields["path segments"] == "postgresql"  # 合集层规则（ORG-002 人群）
    assert fields["substage"] == "(none)"
    assert fields["blog views"] == "(none)"  # 目录元数据不被任何视图引用
    assert len(matched) == 2  # 合集层规则产出 topic 与段，matched by 照常给


def test_explain_bundle_article_and_json_isomorphic():
    """页面束文章 + ``--format json`` 同构：同一字段集合、blog views 一致。"""
    text = _explain(SAMPLE_BUNDLE)
    payload = json.loads(_explain(SAMPLE_BUNDLE, "--format", "json").stdout)
    fields, _matched = _parse_text(text.stdout)
    assert fields["title"] == payload["title"]
    assert fields["article"] == payload["article"] == SAMPLE_BUNDLE
    assert payload["date_source"] == "override"
    assert payload["date_source_ref"] == "data/date-overrides.json"
    # 文本字段与 JSON 同构（§6.2）。
    assert fields["content_topics"] == ", ".join(payload["content_topics"])
    assert fields["path segments"] == " / ".join(payload["path_segments"])
    assert fields["substage"] == (payload["substage"] or "(none)")
    assert fields["blog views"] == ", ".join(payload["blog_views"])
    # matched by 的三元组在 JSON 里是结构化的。
    matched = payload["content_topics_matched_by"]
    assert matched["json_path"] == "rules[162]"
    assert matched["pattern"] == "source-tracks/llm-dev/L0-job-map/job-map-and-skill-matrix/"
    assert payload["path_segments_matched_by"] == matched
    # blog views 与视图成员一致：页面束在 llm-dev 合集与 optional 期里。
    assert payload["blog_views"] == ["collection/llm-dev", "journey[optional]"]


def test_explain_never_emits_permalink():
    """permalink 行随 PR-6 plan.py 落地（详设 §6.2 注记）：两种格式都不出。"""
    text = _explain(SAMPLE_OVERRIDE_POST).stdout
    assert "permalink" not in text
    payload = json.loads(_explain(SAMPLE_OVERRIDE_POST, "--format", "json").stdout)
    assert "permalink" not in payload


def test_explain_unknown_path_is_usage_error():
    proc = _explain("no-such/article.md")
    assert proc.returncode == 2  # 详设 §6.3：用法错误
    assert "语料里没有" in proc.stderr


def test_explain_unmatched_document(tmp_path):
    """未命中任何规则的文档（§5.3：无命中不阻断）：topics/segments 显式
    (none)、没有 matched by 行；未提交 → 日期走 fallback（DISC-201 人群）。"""
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "loose.md").write_text("# Loose\n\n未登记的散稿。\n", encoding="utf-8")
    proc = _run_cli("explain", "loose.md", "--content-dir", str(docs))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    fields, matched = _parse_text(proc.stdout)
    assert fields["content_topics"] == "(none)"
    assert fields["path segments"] == "(none)"
    assert fields["substage"] == "(none)"
    assert fields["blog views"] == "(none)"
    assert matched == []
    assert fields["date"].endswith("(source: fallback)")


@pytest.mark.parametrize("rel,views_none", [
    ("source-tracks/life/L4-hometown/家中对联-html.html", False),      # html 文章
    ("source-tracks/llm-dev/L1-dev-environment/local-dev-setup/index.md", False),  # 页面束
    ("source-tracks/ai-tools/L1-concepts/01_开场白目录.md", False),     # 带编号系列
    ("source-tracks/life/L4-hometown/家中对联.md", False),              # 中文 slug
    ("source-tracks/blogging/L2-content/_index.md", True),              # 系列层 _index
])
def test_explain_spot_checks_shape(rel, views_none):
    """§10-2 抽查面：单文件/页面束/带编号系列/中文 slug/_index.md——
    字段齐全、blog views 与成员化一致（文章被合集引用；_index 不被）。"""
    proc = _explain(rel)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    fields, _matched = _parse_text(proc.stdout)
    assert set(fields) >= {"article", "title", "date", "content_topics",
                           "path segments", "substage", "blog views"}
    assert fields["article"] == rel
    if views_none:
        assert fields["blog views"] == "(none)"
    else:
        assert fields["blog views"].startswith("collection/")
