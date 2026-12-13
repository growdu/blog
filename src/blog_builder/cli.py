"""命令面（详设 §6.1）。

PR-0 交付的命令骨架：``--help`` 可用、子命令齐全、退出码语义
（0 成功 / 1 error 级诊断 / 2 用法错误或内部异常）从第一天就按详设 §6.3
执行。PR-2 起实现 ``validate``（CFG 域）；其余子命令仍按开发计划节奏
逐个落地。

公共参数与详设 §6.1 对齐：``--config-dir``（迁移期默认 ``data/``，
PR-10 起切 ``platforms/``）、``--content-dir``、``--staging-dir``、
``--strict``、``--only``。``validate`` 另有 ``--allowlist``（已知 warning
白名单，详设 §10-1）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import __version__
from .config import (
    REPO_ROOT,
    apply_allowlist,
    load_allowlist,
    load_platform_config,
)
from .diagnostics import (
    Diagnostic,
    exit_code,
    filter_diagnostics,
    format_summary,
    sort_diagnostics,
)

EXIT_OK = 0
EXIT_DIAGNOSTIC_ERROR = 1
EXIT_USAGE_OR_INTERNAL = 2

# 迁移期内容根目录是 docs/（开发计划 §1 接线决策）；content/ 的启用
# 属于正文搬迁，不在本重构范围内。
DEFAULT_CONTENT_DIR = "docs"

# 迁移期配置根目录是 data/（详设 §6.1 写的 platforms/ 是 PR-10 落地后
# 的目标态）；迁移期配置在 data/。
DEFAULT_CONFIG_DIR = "data/"


def _not_implemented(name: str) -> int:
    print(
        f"blog_builder: 命令 {name!r} 尚未实现（行为按 design/开发计划.md "
        "的 PR 节奏逐个落地）",
        file=sys.stderr,
    )
    return EXIT_USAGE_OR_INTERNAL


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR,
                        help="平台配置目录（默认 data/，PR-10 起切 platforms/）")
    parser.add_argument("--content-dir", default=DEFAULT_CONTENT_DIR,
                        help="内容根目录（迁移期默认 docs/）")
    parser.add_argument("--staging-dir", default="build/blog/source",
                        help="staging 写出区（默认 build/blog/source）")
    parser.add_argument("--strict", action="store_true",
                        help="warning 也算失败（CI 守卫用）")
    parser.add_argument("--only", default=None,
                        help="只保留指定诊断码（逗号分隔，如 CFG,ORG-010）")


# ---------------------------------------------------------------------------
# 域校验器注册表：validate 的可扩展骨架
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class ValidationContext:
    """一次 validate 运行的输入（相对路径以仓库根为基准解析）。"""

    config_dir: str
    content_dir: str
    repo_root: Path


def _validate_cfg_domain(ctx: ValidationContext) -> list[Diagnostic]:
    """CFG 域：加载配置 + schema 校验 + 未知字段/废弃键/长 note 走查。"""
    _config, diags = load_platform_config(ctx.config_dir)
    return diags


#: 域校验器注册表：(域前缀, 校验函数)。校验函数签名统一为
#: (ValidationContext) -> list[Diagnostic]，后续 PR 往里挂新域
#: （PR-3/4 挂 DISC/ORG，PR-5 挂 VIEW），validate 的主流程不再改。
DOMAIN_VALIDATORS: list[tuple[str, Callable[[ValidationContext], list[Diagnostic]]]] = [
    ("CFG", _validate_cfg_domain),
]


def _run_validate(args: argparse.Namespace) -> int:
    ctx = ValidationContext(
        config_dir=args.config_dir,
        content_dir=args.content_dir,
        repo_root=REPO_ROOT,
    )
    diagnostics: list[Diagnostic] = []
    for _domain, runner in DOMAIN_VALIDATORS:
        diagnostics.extend(runner(ctx))
    diagnostics = filter_diagnostics(diagnostics, args.only)
    if args.allowlist:
        allowlist_path = Path(args.allowlist)
        if not allowlist_path.is_absolute():
            allowlist_path = REPO_ROOT / allowlist_path
        try:
            allowlist = load_allowlist(allowlist_path)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            # 白名单路径/形状问题是用法错误（详设 §6.3：退出码 2）。
            print(f"blog_builder: --allowlist 无法使用: {exc}", file=sys.stderr)
            return EXIT_USAGE_OR_INTERNAL
        diagnostics = apply_allowlist(diagnostics, allowlist)

    print(format_summary(diagnostics))
    # CI 注解行只在 Actions 环境追加（本地终端忽略；详设 §6.4）。
    if os.environ.get("GITHUB_ACTIONS") == "true" and diagnostics:
        print("\n".join(
            d.ci_annotation(repo_root=REPO_ROOT)
            for d in sort_diagnostics(diagnostics)))
    return exit_code(diagnostics, strict=args.strict)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m blog_builder",
        description="博客构建引擎：校验 / 构建 / 计划 / 解释（详设 §6）",
    )
    parser.add_argument("--version", action="version",
                        version=f"blog_builder {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    p_validate = sub.add_parser(
        "validate", help="只读校验，输出全部诊断（不写文件）")
    _add_common_args(p_validate)
    p_validate.add_argument("--allowlist", default=None, metavar="PATH",
                            help="已知 warning 白名单文件（命中条目降为 info，"
                                 "详设 §10-1）")

    p_build = sub.add_parser(
        "build", help="validate 通过 → BuildPlan → staging → 原子替换 source/")
    _add_common_args(p_build)

    p_plan = sub.add_parser(
        "plan", help="输出 BuildPlan（--format json），不落盘")
    _add_common_args(p_plan)
    p_plan.add_argument("--format", choices=("json",), default="json")

    p_explain = sub.add_parser(
        "explain", help="解释一篇文档的规则链、引用视图与日期来源")
    _add_common_args(p_explain)
    p_explain.add_argument("rel_path", help="相对内容根目录的文档路径")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return EXIT_USAGE_OR_INTERNAL
    if args.command == "validate":
        return _run_validate(args)
    # 其余子命令按开发计划节奏逐个实现；骨架阶段一律走占位路径。
    return _not_implemented(args.command)


if __name__ == "__main__":
    sys.exit(main())
