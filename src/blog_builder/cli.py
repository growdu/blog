"""命令面（详设 §6.1）。

PR-0 交付的命令骨架：``--help`` 可用、子命令齐全、退出码语义
（0 成功 / 1 error 级诊断 / 2 用法错误或内部异常）从第一天就按详设 §6.3
执行。PR-2 起实现 ``validate``（CFG 域）；PR-5 实现 ``explain`` 并把
DISC/ORG/VIEW 三个域挂进校验注册表；其余子命令按开发计划节奏逐个落地。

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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import __version__
from .config import (
    REPO_ROOT,
    PlatformConfig,
    apply_allowlist,
    load_allowlist,
    load_platform_config,
)
from .content.discover import scan_content
from .content.organization import (
    OrganizationResult,
    load_rules,
    organize_records,
    validate_rules,
)
from .diagnostics import (
    Diagnostic,
    exit_code,
    filter_diagnostics,
    format_summary,
    sort_diagnostics,
)
from .views import (
    BlogCollectionView,
    collection_views,
    journey_views,
    validate_views,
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
    """一次 validate 运行的输入（相对路径以仓库根为基准解析）。

    ``shared`` 是**一次运行内**的共享缓存（配置/语料扫描/组织结果只算
    一次，多域复用）——不是全局状态：每次 ``_run_validate`` 新建一个
    context，测试直调域校验器时各自持独立 context，互不污染。
    """

    config_dir: str
    content_dir: str
    repo_root: Path
    shared: dict = field(default_factory=dict)


def _shared(ctx: ValidationContext, key: str, factory: Callable[[], object]) -> object:
    """运行内惰性共享：同 key 只算一次（DISC/ORG/VIEW 共用语料扫描）。"""
    if key not in ctx.shared:
        ctx.shared[key] = factory()
    return ctx.shared[key]


def _content_root(ctx: ValidationContext) -> Path:
    path = Path(ctx.content_dir)
    return path if path.is_absolute() else ctx.repo_root / path


def _diag_file_for(root: Path, repo_root: Path, rel_path: str) -> str:
    """诊断的 ``file`` 字段：仓库相对 POSIX 路径，不在仓库里时退回
    ``<内容根目录名>/<rel>``——discover 的 ``_diagnostic_file`` 同一约定
    （DISC/ORG 诊断的 file 形态必须一致，白名单才能按 file 匹配）。"""
    abs_path = root / rel_path
    try:
        return abs_path.relative_to(repo_root).as_posix()
    except ValueError:
        return f"{root.name}/{rel_path}"


def _shared_platform_config(
    ctx: ValidationContext,
) -> tuple[PlatformConfig, list[Diagnostic]]:
    def build():
        return load_platform_config(ctx.config_dir)
    return _shared(ctx, "platform_config", build)  # type: ignore[return-value]


def _shared_records(
    ctx: ValidationContext,
) -> tuple[list, list[Diagnostic]]:
    """语料扫描（带 date-overrides——discover 自己不读 data/，详设 §5.2）。"""
    def build():
        config, _ = _shared_platform_config(ctx)
        overrides = dict(config.date_overrides.mapping) if config.date_overrides else {}
        return scan_content(_content_root(ctx), overrides)
    return _shared(ctx, "content_records", build)  # type: ignore[return-value]


def _shared_rules(ctx: ValidationContext):
    return _shared(ctx, "organization_rules", load_rules)


def _shared_organization(
    ctx: ValidationContext,
) -> tuple[list, OrganizationResult]:
    """组织接线（organize_records）：填好 content_topics 的记录 + 轨迹。"""
    def build():
        rules = _shared_rules(ctx)
        records, _ = _shared_records(ctx)
        root = _content_root(ctx)
        return organize_records(
            records, rules,
            file_for=lambda rel: _diag_file_for(root, ctx.repo_root, rel),
        )
    return _shared(ctx, "organization", build)  # type: ignore[return-value]


def _validate_cfg_domain(ctx: ValidationContext) -> list[Diagnostic]:
    """CFG 域：加载配置 + schema 校验 + 未知字段/废弃键/长 note 走查。"""
    _config, diags = _shared_platform_config(ctx)
    return list(diags)


def _validate_disc_domain(ctx: ValidationContext) -> list[Diagnostic]:
    """DISC 域：文档发现的固有事实走查（fm 解析失败/标题回退/日期兜底）。"""
    _records, diags = _shared_records(ctx)
    return list(diags)


def _validate_org_domain(ctx: ValidationContext) -> list[Diagnostic]:
    """ORG 域：路径组织（文档级 organize 诊断 + 规则级静态检查）。"""
    _filled, result = _shared_organization(ctx)
    records, _scan_diags = _shared_records(ctx)
    diagnostics = list(result.diagnostics)
    diagnostics.extend(validate_rules(_shared_rules(ctx), [r.rel_path for r in records]))
    return diagnostics


def _view_diag_file_for(config: PlatformConfig) -> Callable[[object], str]:
    """视图诊断的 file：正本 = 声明该视图的配置文件路径。"""
    lp_file = config.learning_path.file if config.learning_path else "<views>"
    journey_file = config.journey.file if config.journey else "<views>"

    def file_for(view: object) -> str:
        if isinstance(view, BlogCollectionView):
            return lp_file
        return journey_file
    return file_for


def _validate_view_domain(ctx: ValidationContext) -> list[Diagnostic]:
    """VIEW 域：视图校验（引用缺失 / 重复入口 / 排序冲突）。

    用**已解析**视图校验：成员引用展开为文档规范键后逐一对语料查
    存在性（主题引用的展开本身就在语料上进行，不存在悬空查询）。
    首页卡片只引用页面路由（LINK 域职责），不参与本域。
    """
    config, _ = _shared_platform_config(ctx)
    filled, result = _shared_organization(ctx)
    records, _scan_diags = _shared_records(ctx)
    collections = collection_views(config, result, filled)
    journeys = journey_views(config, result, filled)
    return validate_views(
        [*collections, *journeys],
        [r.rel_path for r in records],
        file_for=_view_diag_file_for(config),
    )


#: 域校验器注册表：(域前缀, 校验函数)。校验函数签名统一为
#: (ValidationContext) -> list[Diagnostic]，后续 PR 往里挂新域
#: （PR-4 挂 REL，PR-6 挂 PLAN），validate 的主流程不再改。
DOMAIN_VALIDATORS: list[tuple[str, Callable[[ValidationContext], list[Diagnostic]]]] = [
    ("CFG", _validate_cfg_domain),
    ("DISC", _validate_disc_domain),
    ("ORG", _validate_org_domain),
    ("VIEW", _validate_view_domain),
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


# ---------------------------------------------------------------------------
# explain（详设 §6.1/§6.2）
# ---------------------------------------------------------------------------


def _registry_substage(config: PlatformConfig, rel_path: str) -> str | None:
    """文档的子阶段（旧 children 层）——权威源 = 知识树 documents 登记。

    登记条目的 ``source`` 是 ``docs/<rel>``（母稿路径，带 ``docs/`` 前缀）；
    迁移期用它反查（PR-11 会做知识树与博客视图的字段盘点裁决）。
    """
    knowledge = config.knowledge
    if knowledge is None:
        return None
    wanted = f"docs/{rel_path}"
    for doc_file in knowledge.documents:
        for item in doc_file.items:
            if item.source == wanted and item.stage_id:
                return item.stage_id
    return None


def _explain_payload(
    config: PlatformConfig,
    record,
    trail,
    collections: list[BlogCollectionView],
    journeys: list,
) -> dict:
    """explain 的结构化载荷（文本与 ``--format json`` 同构，详设 §6.2）。

    **permalink 不在 PR-5 输出**（permalink 推导与中文 slug 编码属
    PR-6 plan.py，详设 §6.2 注记）。
    """
    winning = next((m for m in trail.matched_rules if m.winning), None)
    matched_by = None
    if winning is not None:
        matched_by = {
            "rules_file": winning.rules_file,
            "json_path": winning.json_path,
            "pattern": winning.rule.pattern,
        }
    topics = list(trail.content_topics)
    segments = list(trail.path_segments)

    blog_views: list[str] = []
    for view in collections:
        if any(m.rel_path == record.rel_path for m in view.members):
            blog_views.append(f"collection/{view.id}")
    for view in journeys:
        if any(m.rel_path == record.rel_path for m in view.items):
            blog_views.append(f"journey[{view.id}]")

    overrides_file = config.date_overrides.file if config.date_overrides else None
    return {
        "article": record.rel_path,
        "kind": record.kind,
        "title": record.title,
        "date": record.date,
        "date_source": record.date_source,
        "date_source_ref": (
            overrides_file if record.date_source == "override" else None
        ),
        "content_topics": topics,
        "content_topics_matched_by": matched_by if topics else None,
        "path_segments": segments,
        "path_segments_matched_by": matched_by if segments else None,
        "substage": _registry_substage(config, record.rel_path),
        "blog_views": blog_views,
    }


def _format_explain_text(payload: dict) -> str:
    """§6.2 的文本格式（各字段值统一从第 17 列起；matched by 缩进两格）。"""
    source = f"(source: {payload['date_source']}"
    if payload["date_source_ref"]:
        source += f", {payload['date_source_ref']}"
    source += ")"

    lines = [
        f"article:        {payload['article']}",
        f"title:          {payload['title']}",
        f"date:           {payload['date']} {source}",
        f"content_topics: {', '.join(payload['content_topics']) or '(none)'}",
    ]
    for key, label in (
        ("content_topics_matched_by", None),
        (None, f"path segments:  {' / '.join(payload['path_segments']) or '(none)'}"),
        ("path_segments_matched_by", None),
        (None, f"substage:       {payload['substage'] or '(none)'}"),
        (None, f"blog views:     {', '.join(payload['blog_views']) or '(none)'}"),
    ):
        if key is not None:
            matched = payload[key]
            if matched:
                lines.append(
                    f"  matched by:   {matched['rules_file']}: "
                    f"{matched['json_path']} = \"{matched['pattern']}\""
                )
        else:
            lines.append(label)
    return "\n".join(lines)


def _run_explain(args: argparse.Namespace) -> int:
    config, _config_diags = load_platform_config(args.config_dir)
    root = Path(args.content_dir)
    if not root.is_absolute():
        root = REPO_ROOT / root
    overrides = dict(config.date_overrides.mapping) if config.date_overrides else {}
    records, _disc_diags = scan_content(root, overrides)
    record = next((r for r in records if r.rel_path == args.rel_path), None)
    if record is None:
        print(
            f"blog_builder: explain: 语料里没有 {args.rel_path!r}"
            f"（内容根 {args.content_dir}）",
            file=sys.stderr,
        )
        return EXIT_USAGE_OR_INTERNAL

    rules = load_rules()
    filled, result = organize_records(
        records, rules,
        file_for=lambda rel: _diag_file_for(root, REPO_ROOT, rel),
    )
    trail = next(t for t in result.trails if t.rel_path == record.rel_path)
    collections = collection_views(config, result, filled)
    journeys = journey_views(config, result, filled)

    payload = _explain_payload(config, record, trail, collections, journeys)
    if args.format == "json":
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(_format_explain_text(payload))
    return EXIT_OK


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
    p_explain.add_argument("--format", choices=("text", "json"), default="text",
                           help="输出格式（默认文本；json 与文本同构）")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return EXIT_USAGE_OR_INTERNAL
    if args.command == "validate":
        return _run_validate(args)
    if args.command == "explain":
        return _run_explain(args)
    # 其余子命令按开发计划节奏逐个实现；骨架阶段一律走占位路径。
    return _not_implemented(args.command)


if __name__ == "__main__":
    sys.exit(main())
