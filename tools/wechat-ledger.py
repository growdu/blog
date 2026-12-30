#!/usr/bin/env python3
"""微信公众号草稿台账管理工具（设计见 ``design/微信公众号草稿台账设计.md``）。

只做本地台账查询、校验、对账、认领、搬家迁键与归档，不调用微信接口、
不删除远端草稿。写台账操作完成后默认用 ``git commit --only`` 自动提交本轮
改动到的台账文件（不夹带其它改动、不自动 push；``--no-commit`` 可关闭）。

常用命令：

    python3 tools/wechat-ledger.py check
    python3 tools/wechat-ledger.py list [--account <别名>] [--status pending]
    python3 tools/wechat-ledger.py show --account <别名> <母稿路径>
    python3 tools/wechat-ledger.py claim --account <别名> <母稿路径> --media-id <id>
    python3 tools/wechat-ledger.py relocate --map data/migration/migration-moves.json
    python3 tools/wechat-ledger.py forget --account <别名> <母稿路径>
    python3 tools/wechat-ledger.py reconcile --account <别名> --remote-json snapshot.json [--apply]
"""

from __future__ import annotations

import argparse
import json
import os
import sys

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(TOOLS_DIR)
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

import docsource  # noqa: E402
import site_root as site_root_mod  # noqa: E402
from wechat_upload import ledger as ledger_mod  # noqa: E402


def _load_knowledge_index(repo_root: str) -> dict[str, dict[str, str]]:
    """纯标准库读取知识树 documents/*.json → {docs_rel: {collection_id, series_id, title, permalink}}。"""
    docs_dir = os.path.join(repo_root, "data", "knowledge", "content", "documents")
    if not os.path.isdir(docs_dir):
        return {}
    index: dict[str, dict[str, str]] = {}
    for fname in sorted(os.listdir(docs_dir)):
        if not fname.endswith(".json"):
            continue
        path = os.path.join(docs_dir, fname)
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        cid = str(data.get("collection_id") or "")
        sid = str(data.get("series_id") or "")
        for item in data.get("items") or []:
            raw_source = str(item.get("source") or "")
            if not raw_source:
                continue
            try:
                rel = ledger_mod.normalize_docs_rel(raw_source)
            except ledger_mod.LedgerError:
                continue
            index[rel] = {
                "collection_id": cid,
                "series_id": sid,
                "title": str(item.get("title") or ""),
                "permalink": str(item.get("permalink") or ""),
            }
    return index


def _doc_title_fallback(repo_root: str, docs_rel: str) -> str:
    abs_path = os.path.join(repo_root, "docs", docs_rel)
    if not os.path.isfile(abs_path):
        return ""
    with open(abs_path, "r", encoding="utf-8") as fh:
        text = fh.read()
    fm, body = docsource.split_fm(text)
    return docsource.extract_title(fm, body, fallback=os.path.basename(docs_rel))


def _maybe_commit(
    repo_root: str,
    store: ledger_mod.LedgerStore,
    account: str,
    counts: dict[str, int],
    *,
    no_commit: bool,
) -> str | None:
    if no_commit or not store.touched_paths:
        return None
    msg = ledger_mod.format_commit_message(account, counts)
    sha = ledger_mod.commit_ledger_files(
        repo_root, store.touched_paths, msg, ledger_dir=store.ledger_dir
    )
    if sha is not None:
        print(f"已自动提交台账：{sha}  {msg}")
    return sha


def _cmd_check(args: argparse.Namespace) -> int:
    errors = ledger_mod.validate_ledger_dir(args.repo_root, args.ledger_dir)
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        print(f"台账校验失败：{len(errors)} 项问题", file=sys.stderr)
        return 1
    print("台账校验通过。")
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    store = ledger_mod.LedgerStore(args.repo_root, args.ledger_dir)
    loc = store.find_entry(args.account, args.article)
    if loc is None:
        print(f"未找到记录：账号 {args.account} 下没有 {args.article}", file=sys.stderr)
        return 1
    payload = {
        "account": loc.account,
        "file": os.path.relpath(loc.file_path, store.repo_root).replace("\\", "/"),
        "collection_id": loc.collection_id,
        "series_id": loc.series_id,
        "source": loc.docs_rel,
        "entry": loc.entry,
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    store = ledger_mod.LedgerStore(args.repo_root, args.ledger_dir)
    locs = store.iter_entries(args.account)
    if args.status:
        locs = [loc for loc in locs if loc.entry.get("status") == args.status]
    if args.json:
        rows = [
            {
                "account": loc.account,
                "collection_id": loc.collection_id,
                "series_id": loc.series_id,
                "source": loc.docs_rel,
                "status": loc.entry.get("status"),
                "media_id": loc.entry.get("media_id"),
                "title": loc.entry.get("title"),
                "updated_at": loc.entry.get("updated_at"),
            }
            for loc in locs
        ]
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    if not locs:
        print("（无匹配台账条目）")
        return 0
    for loc in locs:
        status = loc.entry.get("status") or ""
        mid = loc.entry.get("media_id") or "-"
        print(f"[{loc.account}] {status:<14} {mid:<24} {loc.docs_rel}")
    return 0


def _cmd_claim(args: argparse.Namespace) -> int:
    store = ledger_mod.LedgerStore(args.repo_root, args.ledger_dir)
    norm = ledger_mod.normalize_docs_rel(args.article)
    knowledge = _load_knowledge_index(args.repo_root)
    meta = knowledge.get(norm)
    cid = meta["collection_id"] if meta and meta["collection_id"] else None
    sid = meta["series_id"] if meta and meta["series_id"] else None
    title = (
        args.title
        or (meta["title"] if meta and meta["title"] else "")
        or _doc_title_fallback(args.repo_root, norm)
    )
    lock_path = os.path.join(args.repo_root, ledger_mod.DEFAULT_LOCK_SUBPATH)
    with ledger_mod.LedgerLock(lock_path):
        entry = store.claim_entry(
            args.account,
            norm,
            media_id=args.media_id,
            collection_id=cid,
            series_id=sid,
            title=title,
        )
        _maybe_commit(
            args.repo_root,
            store,
            args.account,
            {"claimed": 1},
            no_commit=args.no_commit,
        )
    print(
        f"已认领：{norm} → {entry['media_id']}（content_sha256=null，下次上传时同步内容）"
    )
    return 0


def _cmd_relocate(args: argparse.Namespace) -> int:
    store = ledger_mod.LedgerStore(args.repo_root, args.ledger_dir)
    move_map = ledger_mod.load_move_map(args.map)
    knowledge = _load_knowledge_index(args.repo_root)

    def _lookup(new_rel: str) -> tuple[str | None, str | None]:
        meta = knowledge.get(new_rel)
        if meta and meta["collection_id"] and meta["series_id"]:
            return meta["collection_id"], meta["series_id"]
        return None, None

    lock_path = os.path.join(args.repo_root, ledger_mod.DEFAULT_LOCK_SUBPATH)
    with ledger_mod.LedgerLock(lock_path):
        moved = ledger_mod.relocate_entries(
            store, move_map, series_lookup=_lookup, account=args.account
        )
        if moved:
            acc_label = args.account or (
                moved[0][0] if len({m[0] for m in moved}) == 1 else ""
            )
            _maybe_commit(
                args.repo_root,
                store,
                acc_label,
                {"relocated": len(moved)},
                no_commit=args.no_commit,
            )
    if not moved:
        print("没有需要迁键的台账条目。")
        return 0
    for acc, old_rel, new_rel in moved:
        print(f"[{acc}] {old_rel} → {new_rel}")
    print(f"共迁移 {len(moved)} 条台账记录。")
    return 0


def _cmd_forget(args: argparse.Namespace) -> int:
    store = ledger_mod.LedgerStore(args.repo_root, args.ledger_dir)
    norm = ledger_mod.normalize_docs_rel(args.article)
    lock_path = os.path.join(args.repo_root, ledger_mod.DEFAULT_LOCK_SUBPATH)
    with ledger_mod.LedgerLock(lock_path):
        entry = store.forget_entry(args.account, norm)
        _maybe_commit(
            args.repo_root,
            store,
            args.account,
            {"retired": 1},
            no_commit=args.no_commit,
        )
    print(f"已归档：{norm}（status=retired, retired_at={entry['retired_at']}）")
    return 0


def _cmd_reconcile(args: argparse.Namespace) -> int:
    store = ledger_mod.LedgerStore(args.repo_root, args.ledger_dir)
    with open(args.remote_json, "r", encoding="utf-8") as fh:
        raw_remote = json.load(fh)
    remote_drafts = ledger_mod.remote_drafts_from_batchget(raw_remote)
    knowledge = _load_knowledge_index(args.repo_root)
    doc_urls = {
        rel: meta["permalink"] for rel, meta in knowledge.items() if meta["permalink"]
    }
    doc_titles = {
        rel: meta["title"] for rel, meta in knowledge.items() if meta["title"]
    }
    root_prefix = site_root_mod.site_root(os.path.join(args.repo_root, "_config.yml"))

    lock_path = os.path.join(args.repo_root, ledger_mod.DEFAULT_LOCK_SUBPATH)
    if args.apply:
        with ledger_mod.LedgerLock(lock_path):
            report = ledger_mod.reconcile_account(
                store,
                args.account,
                remote_drafts,
                doc_urls_by_rel=doc_urls,
                doc_titles_by_rel=doc_titles,
                site_root=root_prefix,
                apply=True,
            )
            if report.has_changes:
                counts = {
                    "claimed": len(report.claimed_pending)
                    + len(report.duplicate_pending),
                    "cleared_pending": len(report.cleared_pending)
                    + len(report.reset_pending_update),
                    "missing": len(report.marked_missing),
                }
                _maybe_commit(
                    args.repo_root,
                    store,
                    args.account,
                    counts,
                    no_commit=args.no_commit,
                )
    else:
        report = ledger_mod.reconcile_account(
            store,
            args.account,
            remote_drafts,
            doc_urls_by_rel=doc_urls,
            doc_titles_by_rel=doc_titles,
            site_root=root_prefix,
            apply=False,
        )

    mode = "已应用" if args.apply else "演练（未写盘，加 --apply 生效）"
    print(f"对账结果（{mode}）：")
    for rel, mid in report.claimed_pending:
        print(f"  认领 pending(add): {rel} → {mid}")
    for rel in report.cleared_pending:
        print(f"  清理未发生的 pending(add): {rel}")
    for rel, picked, extras in report.duplicate_pending:
        print(
            f"  发现并发重复 pending(add): {rel} → 留 {picked}，多余 {extras} 收入 previous_media_ids"
        )
    for rel, mid in report.reset_pending_update:
        print(f"  重置未决 pending(update): {rel}（{mid}，content_sha256 置空待重传）")
    for rel, mid in report.marked_missing:
        print(f"  远端已删: {rel}（原 {mid} 收入 previous_media_ids）")
    for draft, candidate in report.orphans:
        hint = f"（疑似对应 {candidate}）" if candidate else ""
        print(f"  远端孤儿草稿: {draft.media_id} 「{draft.title}」{hint}")
    if not report.has_changes and not report.orphans:
        print("  台账与草稿箱快照一致。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wechat-ledger.py",
        description="微信公众号草稿台账管理（data/wechat/drafts/）",
    )
    parser.add_argument("--repo-root", default=REPO_ROOT, help=argparse.SUPPRESS)
    parser.add_argument(
        "--ledger-dir",
        default=None,
        help="台账目录（默认 data/wechat/drafts）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="校验整个台账目录（与 CI 守卫同口径）")
    p_check.set_defaults(func=_cmd_check)

    p_show = sub.add_parser("show", help="查看单篇文章的台账条目")
    p_show.add_argument("--account", required=True, help="账号别名")
    p_show.add_argument("article", help="母稿路径（相对 docs/ 或含 docs/ 前缀）")
    p_show.set_defaults(func=_cmd_show)

    p_list = sub.add_parser("list", help="列出台账条目")
    p_list.add_argument("--account", default=None, help="只看指定账号别名")
    p_list.add_argument(
        "--status",
        choices=ledger_mod.VALID_STATUSES,
        default=None,
        help="按状态过滤",
    )
    p_list.add_argument("--json", action="store_true", help="输出 JSON")
    p_list.set_defaults(func=_cmd_list)

    p_claim = sub.add_parser("claim", help="人工认领草稿箱里已有的一条草稿")
    p_claim.add_argument("--account", required=True, help="账号别名")
    p_claim.add_argument("article", help="母稿路径")
    p_claim.add_argument("--media-id", required=True, help="远端草稿 media_id")
    p_claim.add_argument("--title", default=None, help="覆盖记录的草稿标题")
    p_claim.add_argument("--no-commit", action="store_true", help="不自动 commit")
    p_claim.set_defaults(func=_cmd_claim)

    p_reloc = sub.add_parser("relocate", help="按搬家对照表迁移台账键与所属系列文件")
    p_reloc.add_argument("--map", required=True, help="搬家对照表 JSON 路径")
    p_reloc.add_argument("--account", default=None, help="只迁移指定账号（默认全部）")
    p_reloc.add_argument("--no-commit", action="store_true", help="不自动 commit")
    p_reloc.set_defaults(func=_cmd_relocate)

    p_forget = sub.add_parser("forget", help="母稿删除后将台账条目归档为 retired")
    p_forget.add_argument("--account", required=True, help="账号别名")
    p_forget.add_argument("article", help="母稿路径")
    p_forget.add_argument("--no-commit", action="store_true", help="不自动 commit")
    p_forget.set_defaults(func=_cmd_forget)

    p_rec = sub.add_parser("reconcile", help="按远端草稿快照对账（默认只报告）")
    p_rec.add_argument("--account", required=True, help="账号别名")
    p_rec.add_argument(
        "--remote-json", required=True, help="远端 draft/batchget 快照 JSON"
    )
    p_rec.add_argument("--apply", action="store_true", help="把对账结果写回台账")
    p_rec.add_argument("--no-commit", action="store_true", help="不自动 commit")
    p_rec.set_defaults(func=_cmd_reconcile)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ledger_mod.LedgerError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
