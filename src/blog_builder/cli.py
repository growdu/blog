"""命令面骨架（详设 §6.1）。

PR-0 只交付可运行的命令骨架：``--help`` 可用、子命令齐全、
退出码语义（0 成功 / 1 error 级诊断 / 2 用法错误或内部异常）从第一天
就按详设 §6.3 执行。真正的行为由 PR-2（validate/CFG 域）起逐命令落地。

公共参数与详设 §6.1 对齐：``--config-dir``、``--content-dir``、
``--staging-dir``、``--strict``、``--only``。
"""

from __future__ import annotations

import argparse
import sys

from . import __version__

EXIT_OK = 0
EXIT_DIAGNOSTIC_ERROR = 1
EXIT_USAGE_OR_INTERNAL = 2

# 迁移期内容根目录是 docs/（开发计划 §1 接线决策）；content/ 的启用
# 属于正文搬迁，不在本重构范围内。
DEFAULT_CONTENT_DIR = "docs"


def _not_implemented(name: str) -> int:
    print(
        f"blog_builder: 命令 {name!r} 尚未实现（当前为 PR-0 骨架，"
        "行为按 design/开发计划.md 的 PR 节奏逐个落地）",
        file=sys.stderr,
    )
    return EXIT_USAGE_OR_INTERNAL


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config-dir", default="platforms/",
                        help="平台配置目录（默认 platforms/）")
    parser.add_argument("--content-dir", default=DEFAULT_CONTENT_DIR,
                        help="内容根目录（迁移期默认 docs/）")
    parser.add_argument("--staging-dir", default="build/blog/source",
                        help="staging 写出区（默认 build/blog/source）")
    parser.add_argument("--strict", action="store_true",
                        help="warning 也算失败（CI 守卫用）")
    parser.add_argument("--only", default=None,
                        help="只保留指定诊断码（逗号分隔，如 CFG,ORG-010）")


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
    # 各子命令的行为按开发计划节奏逐个实现；骨架阶段一律走占位路径。
    return _not_implemented(args.command)


if __name__ == "__main__":
    sys.exit(main())
