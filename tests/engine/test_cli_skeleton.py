"""blog_builder 命令面骨架的冒烟测试（PR-0）。

**为什么要有这条测试**
--------------------
详设 §6.3 的退出码契约（0 成功 / 1 error 级诊断 / 2 用法错误或内部异常）
从命令骨架第一天起就要成立，而不是等行为落地后再补。CI 的
"Engine unit tests" 步跑的是 ``pytest tests/engine``——这条测试同时
保证该目录永远非空（pytest 对零测试目录返回 5，会把 CI 步骤误判为失败）。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "blog_builder", *args],
        capture_output=True, text=True, cwd=REPO,
    )


def test_help_exits_zero():
    """--help 是用法输出，退出码必须是 0。"""
    proc = _run_cli("--help")
    assert proc.returncode == 0, proc.stderr
    assert "validate" in proc.stdout and "build" in proc.stdout


def test_version_prints_package_version():
    """--version 输出包名与版本号。"""
    proc = _run_cli("--version")
    assert proc.returncode == 0, proc.stderr
    assert "blog_builder" in proc.stdout


def test_unimplemented_subcommand_exits_two():
    """骨架阶段子命令未实现，走退出码 2（详设 §6.3：用法/内部异常）。

    行为落地后（PR-2 起）这条断言会被对应命令的真实退出码语义取代。
    """
    proc = _run_cli("validate")
    assert proc.returncode == 2
    assert "尚未实现" in proc.stderr


def test_unknown_subcommand_exits_two():
    """未知子命令是用法错误，argparse 自身退出码就是 2。"""
    proc = _run_cli("no-such-command")
    assert proc.returncode == 2
