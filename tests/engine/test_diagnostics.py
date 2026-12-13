"""diagnostics.py 的单元测试：码表契约、排序、过滤、退出码、CI 注解。

**为什么要有这条测试**
--------------------
诊断是整个引擎的用户接口（详设 §4.5）：code 稳定可检索、汇总顺序确定、
退出码语义（§6.3）被 CI 依赖。这些契约漂移的后果是「CI 红了但没人看得懂
为什么」，所以在 PR-2 就钉死。
"""

from __future__ import annotations

import pytest

from blog_builder import diagnostics as diag
from blog_builder.diagnostics import Diagnostic


def _d(code: str, severity: str, file: str, **kw) -> Diagnostic:
    return Diagnostic(code=code, severity=severity, file=file,
                      message="测试消息", **kw)


# ---------- 构造契约 ----------

def test_code_must_match_domain_dash_number():
    with pytest.raises(ValueError):
        _d("cfg-001", "error", "x.json")
    with pytest.raises(ValueError):
        _d("CFG-1", "error", "x.json")
    with pytest.raises(ValueError):
        _d("UNKNOWN-999", "error", "x.json")  # 形式合法即允许，域检查在别处


def test_severity_must_be_known_level():
    with pytest.raises(ValueError):
        _d("CFG-001", "fatal", "x.json")


def test_render_includes_loc_and_fix_hint():
    d = _d("CFG-002", "warning", "data/journey.json",
           json_path="phases[2].note", fix_hint="移入迁移文档")
    text = d.render()
    assert "data/journey.json::phases[2].note" in text
    assert "fix: 移入迁移文档" in text


# ---------- 排序（§4.5：severity 降序、file 升序） ----------

def test_sort_severity_desc_then_file_asc():
    out = diag.sort_diagnostics([
        _d("CFG-002", "warning", "b.json"),
        _d("CFG-001", "error", "z.json"),
        _d("CFG-003", "warning", "a.json"),
    ])
    assert [d.code for d in out] == ["CFG-001", "CFG-003", "CFG-002"]


# ---------- --only 过滤 ----------

def test_filter_by_domain_prefix_and_full_code():
    ds = [_d("CFG-001", "error", "a"), _d("ORG-010", "error", "b"),
          _d("ORG-011", "warning", "c")]
    assert [d.code for d in diag.filter_diagnostics(ds, "CFG")] == ["CFG-001"]
    assert [d.code for d in diag.filter_diagnostics(ds, "ORG-010")] == ["ORG-010"]
    assert diag.filter_diagnostics(ds, None) == ds


def test_prefix_match_respects_boundary():
    """域前缀选择器不许吞别的域；未知域选择器匹配空集而非报错。

    域合法性本身在构造期已拒（见 test_code_must_match_domain_dash_number），
    这里钉的是 ``--only`` 的匹配语义：``CFG`` 只吃 ``CFG-*``。
    """
    ds = [_d("CFG-001", "error", "a"), _d("CFG-003", "warning", "b"),
          _d("ORG-010", "error", "c")]
    assert [d.code for d in diag.filter_diagnostics(ds, "CFG")] == ["CFG-001", "CFG-003"]
    assert diag.filter_diagnostics(ds, "CFGX") == []  # 未知域 → 空集


# ---------- 退出码（§6.3） ----------

def test_exit_code_error_is_one_warning_is_zero():
    assert diag.exit_code([_d("CFG-001", "error", "a")]) == 1
    assert diag.exit_code([_d("CFG-002", "warning", "a")]) == 0
    assert diag.exit_code([]) == 0


def test_exit_code_strict_counts_warning():
    assert diag.exit_code([_d("CFG-002", "warning", "a")], strict=True) == 1
    assert diag.exit_code([_d("ORG-012", "info", "a")], strict=True) == 0


# ---------- CI 注解 ----------

def test_ci_annotation_format(tmp_path):
    f = tmp_path / "x.json"
    f.write_text('{"a": 1, "match": [1]}\n', encoding="utf-8")
    d = _d("CFG-001", "error", "x.json", json_path="a.match[0]")
    ann = d.ci_annotation(repo_root=tmp_path)
    # 详设 §6.4 形状：::error file=...,line=N::CODE: message
    assert ann.startswith("::error file=x.json,line=")
    assert "::CFG-001: 测试消息" in ann
    # needle 取最后一个具名键 "match"，应命中第 1 行
    assert "line=1" in ann


def test_resolve_line_falls_back_to_one(tmp_path):
    f = tmp_path / "x.json"
    f.write_text('{"a": 1}\n', encoding="utf-8")
    assert diag.resolve_line(f, "no_such_key") == 1
    assert diag.resolve_line(f, None) == 1
    assert diag.resolve_line(tmp_path / "missing.json", "k") == 1
