#!/usr/bin/env python3
"""微信公众号草稿箱一键上传命令（只在固定机器执行，范围止于草稿箱）。

设计见 ``design/微信公众号草稿箱自动上传设计.md`` 与 ``design/微信公众号草稿台账设计.md``。
**默认 dry-run**（只预检并输出动作清单，不写远端）；真正写入草稿箱必须显式给 ``--upload``。
不提供任何发表、群发、排期或删除草稿参数。

常用命令：

    # 1. 首次在固定上传机初始化本机配置（自动绑定当前主机名，权限 600，不进 git）
    python3 tools/upload-wechat-draft.py --init-config --account <账号别名>

    # 2. 一键预览：找出全部未上传或已改动的已发布文章（不写远端）
    python3 tools/upload-wechat-draft.py --sync

    # 3. 一键上传：自动导出、渲图、生封面、建/更草稿、隔离 commit 台账并通知手机
    python3 tools/upload-wechat-draft.py --sync --upload --yes

    # 4. 指定单篇 / 系列 / 合集
    python3 tools/upload-wechat-draft.py --article docs/.../index.md --upload
    python3 tools/upload-wechat-draft.py --series postgresql:L14 --upload --update-existing
    python3 tools/upload-wechat-draft.py --collection vllm --upload --limit 10 --yes
"""

from __future__ import annotations

import argparse
import os
import sys

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(TOOLS_DIR)
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

from wechat_upload.config import (  # noqa: E402
    ConfigError,
    load_account_config,
    scaffold_config,
)
from wechat_upload.ledger import LedgerError  # noqa: E402
from wechat_upload.payload import DEFAULT_MAX_TITLE_CHARS  # noqa: E402
from wechat_upload.upload import UploadOptions, run_upload  # noqa: E402


def _interactive_confirm(queue, config) -> bool:
    """真正写入草稿箱前的交互确认；非交互终端拒绝静默写入（需显式 --yes）。"""
    print(
        f"\n即将写入公众号草稿箱：账号别名={config.alias}（AppID={config.masked_appid}），"
        f"共 {len(queue)} 篇："
    )
    for prepared, decision in queue[:30]:
        print(f"  - [{decision.action}] {prepared.title}  ({prepared.docs_rel})")
    if len(queue) > 30:
        print(f"  … 其余 {len(queue) - 30} 篇略")
    if not sys.stdin.isatty():
        print("错误：非交互环境必须显式传入 --yes 才会写入草稿箱。", file=sys.stderr)
        return False
    try:
        answer = input("确认写入草稿箱？输入 yes 继续：").strip().lower()
    except EOFError:
        return False
    return answer in ("y", "yes")


def _print_summary(result, config) -> None:
    mode = (
        "上传完成"
        if result.upload_mode
        else "预检演练（未写远端，加 --upload 才真正上传）"
    )
    print(f"=== 微信公众号草稿同步 — {mode} ===")
    print(
        f"账号：{config.alias}（AppID={config.masked_appid}）  接口调用：{result.api_calls} 次"
    )
    if config.warnings:
        for warn in config.warnings:
            print(f"  [配置告警] {warn}")
    if result.fatal_errors:
        for err in result.fatal_errors:
            print(f"  [致命错误] {err}", file=sys.stderr)
        return

    counts = result.counts()
    deferred_note = (
        f"（另有 {result.deferred} 篇因 --limit 留待下轮）" if result.deferred else ""
    )
    if result.upload_mode:
        print(
            f"汇总：新建 {counts['added']}、更新 {counts['updated']}、重建 {counts['recreated']}、"
            f"跳过 {counts['skipped']}、阻断 {counts['blocked']}、失败 {counts['failed']}{deferred_note}"
        )
    else:
        print(
            f"计划：待写入 {counts['planned']}、跳过 {counts['skipped']}、"
            f"阻断 {counts['blocked']}、预检失败 {counts['failed']}{deferred_note}"
        )

    for item in result.outcomes:
        if item.status == "skipped":
            continue
        tag = f"{item.status}/{item.action}"
        extra = f" media_id={item.media_id}" if item.media_id else ""
        print(f"  [{tag}] {item.title}{extra}")
        print(f"      源文件：{item.docs_rel} — {item.reason}")
        for err in item.errors:
            print(f"      错误：{err}")
        for warn in item.warnings[:3]:
            print(f"      告警：{warn}")

    if result.commit_sha:
        print(f"台账已自动提交：{result.commit_sha}  {result.commit_message}")
    if result.report_path:
        print(f"运行报告：{result.report_path}")
    if result.notify_status:
        print(f"通知：{result.notify_status}")
    if counts["pending"] > 0:
        print(
            f"提示：有 {counts['pending']} 篇因超时停在 pending，下次运行加 --resume 自动对账。",
            file=sys.stderr,
        )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="upload-wechat-draft.py",
        description="微信公众号草稿箱一键上传工具（默认 dry-run，--upload 才写入草稿箱）",
    )
    p.add_argument("--repo-root", default=REPO_ROOT, help=argparse.SUPPRESS)
    p.add_argument(
        "--init-config",
        action="store_true",
        help="在本机生成未跟踪的 .wechat-export/accounts.json（自动绑定当前主机名）",
    )
    p.add_argument(
        "--force", action="store_true", help="配合 --init-config 覆盖已有配置文件"
    )

    p.add_argument(
        "--account",
        "--account-alias",
        dest="account",
        default=None,
        help="公众号账号别名（用于选凭据及 data/wechat/drafts/<别名>/ 目录）",
    )
    p.add_argument(
        "--config",
        default=None,
        help="配置文件路径（默认 .wechat-export/accounts.json）",
    )

    # 目标选择
    p.add_argument(
        "--sync",
        action="store_true",
        help="一键增量同步：扫描全部 active 合集的已发布文章（新建未传 + 更新改过的草稿）",
    )
    p.add_argument(
        "--article",
        action="append",
        default=[],
        help="指定单篇母稿路径（可重复传入）",
    )
    p.add_argument(
        "--series",
        action="append",
        default=[],
        help="指定系列，格式 <collection>:<series>（可重复传入）",
    )
    p.add_argument(
        "--collection",
        action="append",
        default=[],
        help="指定合集 ID（可重复传入）",
    )
    p.add_argument(
        "--include-unpublished",
        action="store_true",
        help="包含知识树里非 published 状态的草稿文章",
    )
    p.add_argument(
        "--allow-standalone",
        action="store_true",
        help="允许上传不在知识树合集里的独立单篇",
    )

    # 写入与安全开关
    p.add_argument(
        "--upload",
        action="store_true",
        help="真正写入微信草稿箱（不传则仅 dry-run 预检）",
    )
    p.add_argument("--yes", action="store_true", help="跳过交互确认直接执行写入")
    p.add_argument(
        "--update-existing",
        action="store_true",
        help="内容指纹变化时允许调用 draft/update 更新既有草稿（--sync 模式默认开启）",
    )
    p.add_argument(
        "--overwrite-remote-edits",
        action="store_true",
        help="远端草稿在后台被人工修改过时仍允许覆盖",
    )
    p.add_argument(
        "--resume",
        action="store_true",
        help="台账有未提交改动或 pending 时先按草稿箱对账再继续",
    )
    p.add_argument(
        "--skip-sync-check",
        action="store_true",
        help="跳过「本地是否落后上游分支」检查",
    )
    p.add_argument(
        "--no-fetch",
        action="store_true",
        help="开跑前不执行 git fetch，只对比本机已知上游引用",
    )
    p.add_argument(
        "--no-commit",
        action="store_true",
        help="写台账后不自动执行 git commit --only",
    )
    p.add_argument(
        "--no-remote",
        action="store_true",
        help="纯离线预检：不连微信拉取草稿箱清单（不可与 --upload 同用）",
    )
    p.add_argument(
        "--offline-export",
        action="store_true",
        help="导出阶段不联网（不下载外链图、仅用本机缓存的 mermaid-cli）",
    )
    p.add_argument(
        "--recheck-all",
        action="store_true",
        help="--sync 下关闭母稿指纹快车道，强制全量重导比对 content_sha256",
    )

    # 封面、标题与配额
    p.add_argument("--cover", default=None, help="显式指定封面图路径")
    p.add_argument(
        "--no-auto-cover",
        action="store_true",
        help="禁止自动生成 900×383 封面卡（缺封面则阻断）",
    )
    p.add_argument(
        "--trim-title",
        action="store_true",
        help="标题超 64 字时按主副标题自动裁剪，并把完整原标题写入摘要",
    )
    p.add_argument(
        "--max-title-chars",
        type=int,
        default=DEFAULT_MAX_TITLE_CHARS,
        help=f"公众号标题字符上限（默认 {DEFAULT_MAX_TITLE_CHARS}）",
    )
    p.add_argument(
        "--limit",
        type=int,
        default=None,
        help="本轮最多写入多少篇草稿（用于分批控制微信每日配额）",
    )
    p.add_argument(
        "--max-api-calls",
        type=int,
        default=None,
        help="本轮接口调用次数硬上限（默认 1800）",
    )
    p.add_argument(
        "--ledger-dir", default=None, help="台账目录（默认 data/wechat/drafts）"
    )
    p.add_argument("--report", default=None, help="运行报告 JSON 输出路径")
    p.add_argument("--base-url", default=None, help="覆盖 _config.yml 里的站点根 URL")
    return p


def main(argv: list[str] | None = None, *, client=None, diagram_runner=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.init_config:
        if not args.account:
            print(
                "错误：--init-config 需要同时指定 --account <账号别名>", file=sys.stderr
            )
            return 2
        try:
            path = scaffold_config(
                args.repo_root,
                args.account,
                config_path=args.config,
                force=args.force,
            )
        except (ConfigError, LedgerError) as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 1
        print(f"已初始化本机配置（权限 600，不进 git）：{path}")
        print(
            "已自动绑定当前主机名到 allowed_hosts；如尚未配置凭据，请编辑该文件填入 appid/appsecret。"
        )
        return 0

    if not (args.sync or args.article or args.series or args.collection):
        print(
            "错误：请指定 --sync（一键增量同步），或 --article / --series / --collection",
            file=sys.stderr,
        )
        return 2

    try:
        config = load_account_config(
            args.repo_root,
            account_alias=args.account,
            config_path=args.config,
            require_credentials=bool(args.upload and client is None),
            # --no-remote 纯离线预检：只判断凭据是否配置，不读取凭据文件内容
            load_secrets=not args.no_remote,
        )
    except (ConfigError, LedgerError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    if args.max_api_calls is not None:
        config.max_api_calls = max(1, args.max_api_calls)

    opts = UploadOptions(
        articles=tuple(args.article),
        series=tuple(args.series),
        collections=tuple(args.collection),
        sync=bool(args.sync),
        include_unpublished=bool(args.include_unpublished),
        allow_standalone=bool(args.allow_standalone),
        upload=bool(args.upload),
        yes=bool(args.yes),
        update_existing=bool(args.update_existing),
        overwrite_remote_edits=bool(args.overwrite_remote_edits),
        resume=bool(args.resume),
        skip_sync_check=bool(args.skip_sync_check),
        no_fetch=bool(args.no_fetch),
        no_commit=bool(args.no_commit),
        no_remote=bool(args.no_remote),
        offline_export=bool(args.offline_export),
        recheck_all=bool(args.recheck_all),
        cover=args.cover,
        auto_cover=not args.no_auto_cover,
        trim_title=bool(args.trim_title),
        max_title_chars=args.max_title_chars,
        limit=args.limit,
        ledger_dir=args.ledger_dir,
        report_path=args.report,
        base_url=args.base_url,
        diagram_runner=diagram_runner,
    )

    result = run_upload(
        args.repo_root,
        config,
        opts,
        client=client,
        confirm_fn=_interactive_confirm,
    )
    _print_summary(result, config)

    counts = result.counts()
    if result.fatal_errors or counts["failed"] > 0:
        return 1
    if any(o.status == "quota_stopped" for o in result.outcomes):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
