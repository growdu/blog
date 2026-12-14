"""微信公众号草稿上传主流程编排器。

串联全部模块：
1. 固定机器校验（``allowed_hosts``）+ Git 开跑前检查 + 本机互斥锁；
2. 目标选择（``--article`` / ``--series`` / ``--collection`` / ``--sync`` 全局增量）；
3. 复用导出器（``tools/export-wechat.py``）转换正文与资源；
4. 拉一次草稿箱清单（``draft/batchget``），若 ``--resume`` 先对账收拾 ``pending``；
5. 逐篇计算 ``content_sha256`` 与 §4 判定表；默认只输出演练计划，``--upload`` 才写远端；
6. 写入协议：先落 ``pending`` → 调 ``add_draft`` / ``update_draft``（遇 WAF 501 自动改建新草稿并归档旧 ID）→ 落 ``ok``；明确业务错回滚 ``pending``，超时保留 ``pending`` 交由对账；
7. 写出脱敏 JSON 运行报告 → 隔离自动 ``git commit --only`` 本轮台账 → 可选手机通知。
"""

from __future__ import annotations

import datetime
import importlib.util
import json
import os
import sys
import tempfile
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from .client import (
    WeChatAmbiguousError,
    WeChatAPIError,
    WeChatClient,
    WeChatQuotaError,
    WeChatWAFBlockedError,
)
from .config import AccountConfig, check_fixed_machine, redact_secrets
from .images import ImageUploader
from .ledger import (
    DEFAULT_LOCK_SUBPATH,
    Decision,
    LedgerLock,
    LedgerStore,
    RemoteDraft,
    check_git_preflight,
    commit_ledger_files,
    decide_action,
    file_sha256,
    find_matching_remote_drafts,
    format_commit_message,
    is_remote_edited,
    load_redirects,
    normalize_docs_rel,
    reconcile_account,
    utc_now_iso,
)
from .notify import send_notification
from .payload import (
    DEFAULT_MAX_TITLE_CHARS,
    PreparedArticle,
    materialize_wechat_article,
    prepare_article_payload,
)

ACTIONABLE = frozenset({"add", "update", "recreate"})
_PACKAGE_TOOLS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@dataclass
class UploadOptions:
    """一次上传或演练运行的开关集合。"""

    articles: tuple[str, ...] = ()
    series: tuple[str, ...] = ()
    collections: tuple[str, ...] = ()
    sync: bool = False  # 一键增量同步（全库 published，含新建与更新）
    include_unpublished: bool = False
    allow_standalone: bool = False
    upload: bool = False  # False = dry-run（默认不写远端）
    yes: bool = False  # 跳过交互确认
    update_existing: bool = False
    overwrite_remote_edits: bool = False
    resume: bool = False  # 允许台账脏并先自动对账
    skip_sync_check: bool = False
    no_fetch: bool = False  # 跳过 git fetch（只用本地追踪引用判是否落后）
    no_commit: bool = False
    no_remote: bool = False  # 离线预检，不连微信拉草稿箱清单
    offline_export: bool = False  # 透传给导出器 --offline
    recheck_all: bool = False  # --sync 下强制全量重导，不走 source_sha256 快速跳过
    cover: str | None = None
    auto_cover: bool = True
    trim_title: bool = False
    max_title_chars: int = DEFAULT_MAX_TITLE_CHARS
    limit: int | None = None  # 本轮最多执行多少篇写操作（控每日配额）
    ledger_dir: str | None = None
    report_path: str | None = None
    base_url: str | None = None
    diagram_runner: Any = None  # 测试注入假 mermaid 渲染器


@dataclass
class ItemOutcome:
    """单篇文章在本轮运行中的处理记录（写入报告，不含凭据）。"""

    docs_rel: str
    collection_id: str | None
    collection_title: str
    series_id: str | None
    title: str
    action: str  # add/update/recreate/skip/blocked_*/error/fast_skip/...
    status: str  # planned | uploaded | skipped | blocked | failed | quota_stopped
    reason: str
    media_id: str | None = None
    previous_media_id: str | None = None
    body_images: int = 0
    cover_source: str = ""
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.docs_rel,
            "collection_id": self.collection_id,
            "collection_title": self.collection_title,
            "series_id": self.series_id,
            "title": self.title,
            "action": self.action,
            "status": self.status,
            "reason": self.reason,
            "media_id": self.media_id,
            "previous_media_id": self.previous_media_id,
            "body_images": self.body_images,
            "cover_source": self.cover_source,
            "warnings": list(self.warnings),
            "errors": list(self.errors),
        }


@dataclass
class RunResult:
    """整轮运行的汇总结果。"""

    run_id: str
    account: str
    upload_mode: bool
    started_at: str
    finished_at: str = ""
    outcomes: list[ItemOutcome] = field(default_factory=list)
    commit_sha: str | None = None
    commit_message: str | None = None
    report_path: str | None = None
    notify_status: str = ""
    api_calls: int = 0
    #: ``--limit`` 限制了本轮写入篇数时，排在后面、本轮没检查的文章数
    deferred: int = 0
    fatal_errors: list[str] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        c = {
            "added": 0,
            "updated": 0,
            "recreated": 0,
            "skipped": 0,
            "blocked": 0,
            "failed": 0,
            "pending": 0,
            "planned": 0,
        }
        for o in self.outcomes:
            if o.status == "uploaded":
                if o.action == "add":
                    c["added"] += 1
                elif o.action == "update":
                    c["updated"] += 1
                elif o.action == "recreate":
                    c["recreated"] += 1
            elif o.status == "planned":
                c["planned"] += 1
            elif o.status == "skipped":
                c["skipped"] += 1
            elif o.status == "blocked":
                c["blocked"] += 1
            elif o.status == "failed":
                c["failed"] += 1
                if o.action == "pending_ambiguous":
                    c["pending"] += 1
        return c

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "account": self.account,
            "mode": "upload" if self.upload_mode else "dry-run",
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "api_calls": self.api_calls,
            "counts": self.counts(),
            "deferred": self.deferred,
            "commit_sha": self.commit_sha,
            "commit_message": self.commit_message,
            "notify_status": self.notify_status,
            "fatal_errors": list(self.fatal_errors),
            "items": [o.as_dict() for o in self.outcomes],
        }


def _load_exporter_module() -> Any:
    """动态加载同目录下 ``tools/export-wechat.py`` 以复用其 ``convert_spec``。"""
    if _PACKAGE_TOOLS_DIR not in sys.path:
        sys.path.insert(0, _PACKAGE_TOOLS_DIR)
    mod_name = "_wechat_export_cli_mod"
    cached = sys.modules.get(mod_name)
    if cached is not None and hasattr(cached, "convert_spec"):
        return cached
    path = os.path.join(_PACKAGE_TOOLS_DIR, "export-wechat.py")
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载导出器：{path}")
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(mod_name, None)
        raise
    sys.modules[mod_name] = mod
    return mod


def select_target_specs(
    repo_root: str,
    tree: Any,
    opts: UploadOptions,
    config: AccountConfig,
    diagnostics: list[Any],
) -> list[Any]:
    """按发布顺序选出本次待处理文章的 ``ArticleSpec`` 列表（去重保序）。"""
    if _PACKAGE_TOOLS_DIR not in sys.path:
        sys.path.insert(0, _PACKAGE_TOOLS_DIR)
    from wechat_export import metadata as metadata_mod

    specs: list[Any] = []
    seen_abs: set[str] = set()

    def _add(spec: Any) -> None:
        if spec is None or spec.generated:
            return
        if spec.source_abs in seen_abs:
            return
        seen_abs.add(spec.source_abs)
        specs.append(spec)

    if opts.articles:
        for raw in opts.articles:
            rel = normalize_docs_rel(raw)
            found, _ = metadata_mod.select_articles(
                tree, repo_root, "article", rel, opts.include_unpublished, diagnostics
            )
            for sp in found:
                _add(sp)

    if opts.series:
        for ser in opts.series:
            found, _ = metadata_mod.select_articles(
                tree, repo_root, "series", ser, opts.include_unpublished, diagnostics
            )
            for sp in found:
                _add(sp)

    if opts.collections:
        for cid in opts.collections:
            found, _ = metadata_mod.select_articles(
                tree,
                repo_root,
                "collection",
                cid,
                opts.include_unpublished,
                diagnostics,
            )
            for sp in found:
                _add(sp)

    if opts.sync or (not opts.articles and not opts.series and not opts.collections):
        # 按合集顺序 → 系列顺序 → 文章顺序收集全部 active 合集的已发布文章
        allow_cols = set(config.collections)
        deny_cols = set(config.exclude_collections)
        for cid in tree.collection_order:
            col = tree.collections[cid]
            if col.status != "active":
                continue
            if allow_cols and cid not in allow_cols:
                continue
            if cid in deny_cols:
                continue
            found, _ = metadata_mod.select_articles(
                tree,
                repo_root,
                "collection",
                cid,
                opts.include_unpublished,
                diagnostics,
            )
            for sp in found:
                _add(sp)

    return specs


def _resolve_site_base(
    repo_root: str, override_base_url: str | None
) -> tuple[str, str, str]:
    """返回 ``(base_url, site_root, site_base)``。"""
    if _PACKAGE_TOOLS_DIR not in sys.path:
        sys.path.insert(0, _PACKAGE_TOOLS_DIR)
    import site_root as site_root_mod

    cfg_yml = os.path.join(repo_root, "_config.yml")
    base_url = (override_base_url or site_root_mod.site_url(cfg_yml) or "").rstrip("/")
    root_prefix = site_root_mod.site_root(cfg_yml)
    if not base_url:
        return "", root_prefix, ""
    site_base = base_url + (root_prefix.rstrip("/") if root_prefix != "/" else "")
    return base_url, root_prefix, site_base


def _can_fast_skip(
    spec: Any,
    entry: dict[str, Any] | None,
    remote_by_id: dict[str, RemoteDraft],
    *,
    generator_version: str,
    opts: UploadOptions,
) -> tuple[bool, str]:
    """``--sync`` 增量快车道：母稿未动、标题未变、版本一致且远端未被改过时免重导。"""
    if not opts.sync or opts.recheck_all or opts.cover:
        return False, ""
    if entry is None or entry.get("status") != "ok":
        return False, ""
    mid = entry.get("media_id")
    if not isinstance(mid, str) or mid not in remote_by_id:
        return False, ""
    if entry.get("generator_version") != generator_version:
        return False, ""
    if not entry.get("content_sha256"):
        return False, ""
    if entry.get("title") != spec.display_title:
        return False, ""
    if not os.path.isfile(spec.source_abs):
        return False, ""
    if file_sha256(spec.source_abs) != entry.get("source_sha256"):
        return False, ""
    remote = remote_by_id[mid]
    if is_remote_edited(remote.update_time, entry.get("updated_at")):
        return False, ""
    return True, "母稿指纹、标题与导出版本均未变化且远端同步，快速跳过"


def _write_report(repo_root: str, result: RunResult, report_path: str | None) -> str:
    target = (
        os.path.abspath(report_path)
        if report_path
        else os.path.join(
            repo_root, ".wechat-export", "reports", f"{result.run_id}.json"
        )
    )
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w", encoding="utf-8") as fh:
        json.dump(result.as_dict(), fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    return target


def run_upload(
    repo_root: str,
    config: AccountConfig,
    opts: UploadOptions,
    *,
    client: Any = None,
    confirm_fn: Callable[[list[tuple[PreparedArticle, Decision]], AccountConfig], bool]
    | None = None,
    current_host: str | None = None,
) -> RunResult:
    """执行完整上传或 dry-run 预检流程。"""
    root = os.path.abspath(repo_root)
    started_dt = datetime.datetime.now(datetime.timezone.utc)
    run_id = started_dt.strftime("%Y%m%d-%H%M%S")
    result = RunResult(
        run_id=run_id,
        account=config.alias,
        upload_mode=opts.upload,
        started_at=utc_now_iso(started_dt),
    )

    if _PACKAGE_TOOLS_DIR not in sys.path:
        sys.path.insert(0, _PACKAGE_TOOLS_DIR)
    from wechat_export import GENERATOR_VERSION
    from wechat_export import diagrams as diagrams_mod
    from wechat_export import metadata as metadata_mod

    # 1. 固定机器保护（真正写远端前强制核对主机名；未绑定机器则拒绝运行）
    if opts.upload and not config.allowed_hosts:
        result.fatal_errors.append(
            "固定机器保护未配置：本机配置里没有 allowed_hosts，拒绝上传。"
            "请先在固定的上传机上运行 --init-config --account <账号别名> 绑定主机"
        )
        result.finished_at = utc_now_iso()
        return result
    if opts.upload:
        try:
            check_fixed_machine(config.allowed_hosts, current_host=current_host)
        except Exception as exc:
            result.fatal_errors.append(str(exc))
            result.finished_at = utc_now_iso()
            return result

    store = LedgerStore(root, opts.ledger_dir)

    # 2. Git 开跑前检查（写远端时强制执行）
    if opts.upload:
        git_errs = check_git_preflight(
            root,
            store.ledger_dir,
            allow_dirty_ledger=opts.resume,
            skip_sync_check=opts.skip_sync_check,
            fetch_remote=not opts.no_fetch,
        )
        if git_errs:
            result.fatal_errors.extend(git_errs)
            result.finished_at = utc_now_iso()
            return result

    # 3. 加载知识树与选择目标文章
    meta_diags: list[Any] = []
    try:
        tree = metadata_mod.load_knowledge(root, meta_diags)
    except metadata_mod.MetadataError as exc:
        result.fatal_errors.append(f"知识树加载失败：{exc}")
        result.finished_at = utc_now_iso()
        return result

    specs = select_target_specs(root, tree, opts, config, meta_diags)
    fatal_meta = [d for d in meta_diags if d.level == "error"]
    if fatal_meta:
        for d in fatal_meta:
            result.fatal_errors.append(f"[{d.code}] {d.file}: {d.message}")
        result.finished_at = utc_now_iso()
        return result
    if not specs:
        result.finished_at = utc_now_iso()
        return result

    base_url, root_prefix, site_base = _resolve_site_base(root, opts.base_url)
    redirects = load_redirects(root)
    effective_update = opts.update_existing or opts.sync

    # 4. 建立微信客户端并拉取一次草稿箱快照（离线预检时跳过）
    wx_client = client
    remote_drafts: list[RemoteDraft] = []
    use_remote = (not opts.no_remote) and (
        wx_client is not None or config.has_credentials
    )
    if opts.upload and not use_remote:
        result.fatal_errors.append(
            "启用了 --upload，但缺少公众号凭据或开启了 --no-remote"
        )
        result.finished_at = utc_now_iso()
        return result
    if use_remote and wx_client is None and not config.secrets_loaded:
        result.fatal_errors.append(
            "本次运行需要连接微信接口，但凭据未载入（纯离线预检请加 --no-remote）"
        )
        result.finished_at = utc_now_iso()
        return result

    if use_remote:
        if wx_client is None:
            wx_client = WeChatClient(config)
        try:
            remote_drafts = wx_client.list_drafts()
        except Exception as exc:
            result.fatal_errors.append(
                redact_secrets(f"拉取草稿箱清单失败：{exc}", config.secret_values())
            )
            result.finished_at = utc_now_iso()
            return result

    remote_by_id = {d.media_id: d for d in remote_drafts}

    lock_path = os.path.join(root, DEFAULT_LOCK_SUBPATH)
    lock_ctx: Any = LedgerLock(lock_path) if opts.upload else _NullContext()

    reconcile_counts: dict[str, int] = {}
    with lock_ctx:
        # 5. 若传了 --resume，先拿远端快照收拾上轮遗留的 pending
        if opts.resume and use_remote:
            doc_urls = {
                doc.docs_rel: doc.permalink
                for docs in tree.documents.values()
                for doc in docs
                if doc.permalink
            }
            doc_titles = {
                doc.docs_rel: doc.title
                for docs in tree.documents.values()
                for doc in docs
            }
            rec_report = reconcile_account(
                store,
                config.alias,
                remote_drafts,
                doc_urls_by_rel=doc_urls,
                doc_titles_by_rel=doc_titles,
                redirects=redirects,
                site_root=root_prefix,
                apply=opts.upload,
            )
            reconcile_counts = {
                "claimed": len(rec_report.claimed_pending)
                + len(rec_report.duplicate_pending),
                "cleared_pending": len(rec_report.cleared_pending)
                + len(rec_report.reset_pending_update),
                "missing": len(rec_report.marked_missing),
            }

        # 6. 逐篇导出、算指纹、查判定表（导出产物放临时目录，跑完即清）
        exporter = _load_exporter_module()
        actionable_queue: list[
            tuple[PreparedArticle, Decision, dict[str, Any] | None]
        ] = []

        with tempfile.TemporaryDirectory(prefix="wechat-upload-") as workdir:
            diagram_cache = diagrams_mod.cache_dir(root)
            for idx, spec in enumerate(specs):
                # --limit 是「本轮最多写 N 篇」：凑够就停，不再把后面的文章
                # 全部重导一遍（首次全量分批时，每轮只花这 N 篇的时间）。
                # 已上传的下一轮走快车道跳过，自然轮到后面的文章。
                if opts.limit is not None and len(actionable_queue) >= opts.limit:
                    result.deferred = len(specs) - idx
                    break
                docs_rel = spec.source_rel or normalize_docs_rel(
                    os.path.relpath(spec.source_abs, os.path.join(root, "docs"))
                )
                loc = store.find_entry(config.alias, docs_rel)
                existing_entry = dict(loc.entry) if loc else None

                fast_ok, fast_reason = _can_fast_skip(
                    spec,
                    existing_entry,
                    remote_by_id,
                    generator_version=GENERATOR_VERSION,
                    opts=opts,
                )
                if fast_ok:
                    result.outcomes.append(
                        ItemOutcome(
                            docs_rel=docs_rel,
                            collection_id=spec.collection.id
                            if spec.collection
                            else None,
                            collection_title=spec.collection.title
                            if spec.collection
                            else "",
                            series_id=spec.series.id if spec.series else None,
                            title=spec.display_title,
                            action="skip",
                            status="skipped",
                            reason=fast_reason,
                            media_id=existing_entry.get("media_id")
                            if existing_entry
                            else None,
                        )
                    )
                    continue

                art_dir = os.path.join(workdir, f"art-{idx:04d}")
                os.makedirs(art_dir, exist_ok=True)
                export_run = exporter.Run(None)
                export_opts = {
                    "article_dir_abs": os.path.join(art_dir, "assets"),
                    "dry_run": False,
                    "max_chars": exporter.DEFAULT_MAX_CHARS,
                    "max_chars_source": exporter.MAX_CHARS_SOURCE_DEFAULT,
                    "target_ratio": exporter.DEFAULT_TARGET_RATIO,
                    "split_suggestions": True,  # 超长文（limit_status=error）自动产出分篇 parts
                    "max_table_cols": exporter.DEFAULT_MAX_TABLE_COLS,
                    "max_cell_chars": exporter.DEFAULT_MAX_CELL_CHARS,
                    "max_code_lines": exporter.DEFAULT_MAX_CODE_LINES,
                    "diagram_cache": diagram_cache,
                    "offline": opts.offline_export,
                    "fetch_images": not opts.offline_export,
                    "diagram_runner": opts.diagram_runner,
                }
                art_result = exporter.convert_spec(
                    export_run, spec, tree, base_url, export_opts, repo_root=root
                )
                prepared = prepare_article_payload(
                    art_result,
                    article_dir_abs=art_dir,
                    repo_root=root,
                    site_base=site_base,
                    generator_version=GENERATOR_VERSION,
                    author=config.author,
                    need_open_comment=config.need_open_comment,
                    only_fans_can_comment=config.only_fans_can_comment,
                    explicit_cover=opts.cover,
                    auto_cover=opts.auto_cover,
                    allow_standalone=opts.allow_standalone,
                    max_title_chars=opts.max_title_chars,
                    trim_title=opts.trim_title,
                )

                # 超长文分篇：整篇超上限且建议 >=2 篇时，逐分篇生成 payload，
                # 每个分篇是一条独立草稿（标题带（1/2）后缀）。首篇 payload
                # 的指纹代表整篇内容（含全部分篇正文），判定一次、写多条。
                prepared_parts: list[PreparedArticle] = []
                if prepared.ok and art_result.parts:
                    for part in art_result.parts:
                        part_result = _PartResultView(art_result, part)
                        part_prepared = prepare_article_payload(
                            part_result,
                            article_dir_abs=art_dir,
                            repo_root=root,
                            site_base=site_base,
                            generator_version=GENERATOR_VERSION,
                            author=config.author,
                            need_open_comment=config.need_open_comment,
                            only_fans_can_comment=config.only_fans_can_comment,
                            explicit_cover=opts.cover,
                            auto_cover=opts.auto_cover,
                            allow_standalone=opts.allow_standalone,
                            max_title_chars=opts.max_title_chars,
                            trim_title=opts.trim_title,
                        )
                        prepared_parts.append(part_prepared)

                if not prepared.ok:
                    result.outcomes.append(
                        ItemOutcome(
                            docs_rel=prepared.docs_rel,
                            collection_id=prepared.collection_id,
                            collection_title=prepared.collection_title,
                            series_id=prepared.series_id,
                            title=prepared.title,
                            action="error",
                            status="failed",
                            reason="预检未通过，已阻断该篇上传",
                            cover_source=prepared.cover_source,
                            warnings=prepared.warnings,
                            errors=prepared.errors,
                        )
                    )
                    continue

                remote_matches = (
                    find_matching_remote_drafts(
                        remote_drafts,
                        content_source_url=prepared.content_source_url,
                        title=prepared.title,
                        redirects=redirects,
                        site_root=root_prefix,
                    )
                    if use_remote
                    else []
                )
                # 离线预检时无法校验远端存在性：把台账里已有的 media_id 视作远端仍存在
                effective_remote_by_id = remote_by_id
                if not use_remote and existing_entry and existing_entry.get("media_id"):
                    mid = existing_entry["media_id"]
                    effective_remote_by_id = {mid: RemoteDraft(media_id=mid)}

                # 分篇结构升级：旧台账条目没有 part_drafts（上次按整篇单条上传）
                # 而这次产出了分篇 → 内容相同也要走一次更新，把远端对齐到分篇结构
                # （首篇就地 update、缺的分篇 add），幂等可重跑。
                structure_upgrade = bool(prepared_parts) and not (
                    (existing_entry or {}).get("part_drafts")
                )
                if structure_upgrade:
                    effective_update = True

                decision = decide_action(
                    existing_entry,
                    prepared.content_sha256,
                    effective_remote_by_id,
                    remote_matches,
                    update_existing=effective_update,
                    overwrite_remote_edits=opts.overwrite_remote_edits,
                )

                if decision.action == "skip" and not structure_upgrade:
                    result.outcomes.append(
                        ItemOutcome(
                            docs_rel=prepared.docs_rel,
                            collection_id=prepared.collection_id,
                            collection_title=prepared.collection_title,
                            series_id=prepared.series_id,
                            title=prepared.title,
                            action="skip",
                            status="skipped",
                            reason=decision.reason,
                            media_id=decision.media_id,
                            cover_source=prepared.cover_source,
                            warnings=prepared.warnings,
                        )
                    )
                elif decision.action == "skip" and structure_upgrade:
                    decision = Decision(
                        action="update",
                        reason="台账从单篇升级为分篇结构：首篇就地更新、缺的分篇新建",
                        media_id=decision.media_id,
                    )
                    actionable_queue.append(
                        (prepared, decision, existing_entry, prepared_parts)
                    )
                elif decision.action not in ACTIONABLE:
                    result.outcomes.append(
                        ItemOutcome(
                            docs_rel=prepared.docs_rel,
                            collection_id=prepared.collection_id,
                            collection_title=prepared.collection_title,
                            series_id=prepared.series_id,
                            title=prepared.title,
                            action=decision.action,
                            status="blocked",
                            reason=decision.reason,
                            media_id=decision.media_id,
                            cover_source=prepared.cover_source,
                            warnings=prepared.warnings,
                        )
                    )
                else:
                    actionable_queue.append(
                        (prepared, decision, existing_entry, prepared_parts)
                    )

            # 尊重 --limit 截断本轮写操作篇数
            if opts.limit is not None and opts.limit >= 0:
                overflow = actionable_queue[opts.limit :]
                actionable_queue = actionable_queue[: opts.limit]
                for prepared, decision, _, _parts in overflow:
                    result.outcomes.append(
                        ItemOutcome(
                            docs_rel=prepared.docs_rel,
                            collection_id=prepared.collection_id,
                            collection_title=prepared.collection_title,
                            series_id=prepared.series_id,
                            title=prepared.title,
                            action=decision.action,
                            status="skipped",
                            reason=f"已达 --limit {opts.limit} 篇上限，留待下轮",
                            media_id=decision.media_id,
                            cover_source=prepared.cover_source,
                        )
                    )

            # 7. dry-run：记录计划后直接收尾，绝不写远端和台账
            if not opts.upload:
                for prepared, decision, _, prepared_parts in actionable_queue:
                    result.outcomes.append(
                        ItemOutcome(
                            docs_rel=prepared.docs_rel,
                            collection_id=prepared.collection_id,
                            collection_title=prepared.collection_title,
                            series_id=prepared.series_id,
                            title=prepared.title,
                            action=decision.action,
                            status="planned",
                            reason=decision.reason,
                            media_id=decision.media_id,
                            body_images=len(prepared.body_images),
                            cover_source=prepared.cover_source,
                            warnings=prepared.warnings,
                        )
                    )
            else:
                # 交互确认（未给 --yes 且有可写条目时）
                proceed = True
                if actionable_queue and not opts.yes and confirm_fn is not None:
                    proceed = bool(
                        confirm_fn([(p, d) for p, d, _, _ in actionable_queue], config)
                    )
                if not proceed:
                    for prepared, decision, _, _parts in actionable_queue:
                        result.outcomes.append(
                            ItemOutcome(
                                docs_rel=prepared.docs_rel,
                                collection_id=prepared.collection_id,
                                collection_title=prepared.collection_title,
                                series_id=prepared.series_id,
                                title=prepared.title,
                                action=decision.action,
                                status="skipped",
                                reason="操作者取消本次上传",
                                media_id=decision.media_id,
                            )
                        )
                else:
                    uploader = ImageUploader(wx_client)
                    quota_hit = False
                    for (
                        prepared,
                        decision,
                        existing_entry,
                        prepared_parts,
                    ) in actionable_queue:
                        if quota_hit:
                            result.outcomes.append(
                                ItemOutcome(
                                    docs_rel=prepared.docs_rel,
                                    collection_id=prepared.collection_id,
                                    collection_title=prepared.collection_title,
                                    series_id=prepared.series_id,
                                    title=prepared.title,
                                    action=decision.action,
                                    status="quota_stopped",
                                    reason="本轮接口调用已达配额上限，暂停后续篇目",
                                )
                            )
                            continue
                        outcome, hit_quota = _upload_single(
                            store=store,
                            client=wx_client,
                            uploader=uploader,
                            account=config.alias,
                            prepared=prepared,
                            decision=decision,
                            existing_entry=existing_entry,
                            secrets=config.secret_values(),
                            parts=prepared_parts,
                        )
                        result.outcomes.append(outcome)
                        if hit_quota:
                            quota_hit = True

        # 8. 隔离自动 commit 本轮改动到的台账文件（不碰其它改动、不 push）
        if opts.upload and not opts.no_commit and store.touched_paths:
            counts = result.counts()
            for key, val in reconcile_counts.items():
                counts[key] = counts.get(key, 0) + val
            msg = format_commit_message(config.alias, counts)
            try:
                sha = commit_ledger_files(
                    root, store.touched_paths, msg, ledger_dir=store.ledger_dir
                )
                result.commit_sha = sha
                result.commit_message = msg
            except Exception as exc:
                result.fatal_errors.append(f"台账已落盘，但自动 commit 失败：{exc}")

    if wx_client is not None:
        result.api_calls = getattr(wx_client, "api_calls", 0)
    result.finished_at = utc_now_iso()

    # 9. 写脱敏运行报告
    if opts.report_path or opts.upload:
        result.report_path = _write_report(root, result, opts.report_path)

    # 10. 若有实际新建/更新/重建且配置了通知通道，推送手机通知
    counts = result.counts()
    written_total = counts["added"] + counts["updated"] + counts["recreated"]
    if (
        opts.upload
        and written_total > 0
        and config.notify_channel
        and config.notify_key
    ):
        ntitle = f"公众号草稿就绪（{config.alias}）：新建 {counts['added']}、更新 {counts['updated']}"
        lines = [
            f"- {o.title}（{o.action}，media_id={o.media_id}）"
            for o in result.outcomes
            if o.status == "uploaded"
        ]
        ok_n, msg_n = send_notification(
            config.notify_channel, config.notify_key, ntitle, "\n".join(lines[:20])
        )
        result.notify_status = msg_n if ok_n else f"告警：{msg_n}"

    return result


def _upload_parts(
    *,
    store: LedgerStore,
    client: Any,
    uploader: ImageUploader,
    account: str,
    prepared: PreparedArticle,
    decision: Decision,
    existing_entry: dict[str, Any] | None,
    secrets: list[str],
    parts: list[PreparedArticle],
) -> tuple[ItemOutcome, bool]:
    """超长文分篇上传：判定按整篇，写 N 条草稿，台账单条 + parts 明细。"""
    cid, sid = prepared.collection_id, prepared.series_id
    old_mid = existing_entry.get("media_id") if existing_entry else None
    prev_extra = [old_mid] if (isinstance(old_mid, str) and old_mid) else []

    # 逐分篇传素材并组装 article dict（封面/正文图分篇间按哈希自动去重复用）
    try:
        article_dicts = []
        for part_prepared in parts:
            part_dict, _imgs = materialize_wechat_article(part_prepared, uploader)
            article_dicts.append(part_dict)
    except WeChatQuotaError as exc:
        return (
            ItemOutcome(
                docs_rel=prepared.docs_rel,
                collection_id=cid,
                collection_title=prepared.collection_title,
                series_id=sid,
                title=prepared.title,
                action=decision.action,
                status="quota_stopped",
                reason=str(exc),
            ),
            True,
        )
    except Exception as exc:
        return (
            ItemOutcome(
                docs_rel=prepared.docs_rel,
                collection_id=cid,
                collection_title=prepared.collection_title,
                series_id=sid,
                title=prepared.title,
                action=decision.action,
                status="failed",
                reason=redact_secrets(f"分篇素材上传失败：{exc}", secrets),
                errors=[redact_secrets(str(exc), secrets)],
            ),
            False,
        )

    # 写入协议：整篇一条 pending 落盘
    if decision.action in ("add", "recreate"):
        store.mark_pending_add(
            account,
            prepared.docs_rel,
            collection_id=cid,
            series_id=sid,
            title=prepared.title,
            source_sha256=prepared.source_sha256,
            content_sha256=prepared.content_sha256,
            cover_sha256=prepared.cover.sha256 if prepared.cover else None,
            generator_version=prepared.generator_version,
            previous_media_ids=prev_extra,
        )
        new_ids: list[str] = []
        try:
            for part_dict in article_dicts:
                new_ids.append(client.add_draft(part_dict))
        except WeChatQuotaError as exc:
            store.rollback_pending(
                account,
                prepared.docs_rel,
                collection_id=cid,
                series_id=sid,
                previous_entry=existing_entry,
            )
            return (
                ItemOutcome(
                    docs_rel=prepared.docs_rel,
                    collection_id=cid,
                    collection_title=prepared.collection_title,
                    series_id=sid,
                    title=prepared.title,
                    action=decision.action,
                    status="quota_stopped",
                    reason=str(exc),
                ),
                True,
            )
        except WeChatAPIError as exc:
            # 部分分篇已建成、后继被拒：已建的 media_id 记进 previous_media_ids
            # 并保留一条 pending(update) 不可行——直接落 previous + 标 failed，
            # 下轮 --resume 对账认领已建的部分。
            prev = (
                list((existing_entry or {}).get("previous_media_ids") or []) + new_ids
            )
            entry = dict(existing_entry or {})
            entry["previous_media_ids"] = prev
            store.rollback_pending(
                account,
                prepared.docs_rel,
                collection_id=cid,
                series_id=sid,
                previous_entry=entry or None,
            )
            return (
                ItemOutcome(
                    docs_rel=prepared.docs_rel,
                    collection_id=cid,
                    collection_title=prepared.collection_title,
                    series_id=sid,
                    title=prepared.title,
                    action=decision.action,
                    status="failed",
                    reason=redact_secrets(
                        f"分篇 {len(new_ids)}/{len(article_dicts)} 建成后被拒：{exc}；"
                        "已建 media_id 收入 previous_media_ids，下轮 --resume 认领",
                        secrets,
                    ),
                    errors=[redact_secrets(str(exc), secrets)],
                ),
                False,
            )
        except WeChatAmbiguousError as exc:
            return (
                ItemOutcome(
                    docs_rel=prepared.docs_rel,
                    collection_id=cid,
                    collection_title=prepared.collection_title,
                    series_id=sid,
                    title=prepared.title,
                    action="pending_ambiguous",
                    status="failed",
                    reason=redact_secrets(
                        f"分篇 draft/add 结果未知（已留 pending 供下次 --resume 对账）：{exc}",
                        secrets,
                    ),
                    errors=[redact_secrets(str(exc), secrets)],
                ),
                False,
            )

        store.complete_parts_entry(
            account,
            prepared.docs_rel,
            collection_id=cid,
            series_id=sid,
            media_ids=new_ids,
            titles=[p.title for p in parts],
            source_sha256=prepared.source_sha256,
            content_sha256s=[p.content_sha256 for p in parts],
            cover_sha256=prepared.cover.sha256 if prepared.cover else None,
            generator_version=prepared.generator_version,
            previous_media_ids=prev_extra,
        )
        return (
            ItemOutcome(
                docs_rel=prepared.docs_rel,
                collection_id=cid,
                collection_title=prepared.collection_title,
                series_id=sid,
                title=f"{prepared.title}（{len(new_ids)} 篇分篇）",
                action=decision.action,
                status="uploaded",
                reason=f"超长文已拆成 {len(new_ids)} 条草稿",
                media_id=new_ids[0],
                previous_media_id=old_mid if isinstance(old_mid, str) else None,
                body_images=len(
                    {img.sha256 for p in parts for img in p.body_images.values()}
                ),
                cover_source=prepared.cover_source,
                warnings=prepared.warnings,
            ),
            False,
        )

    # action == "update"：逐分篇 update 旧草稿；不足/超出的对齐 previous_media_ids
    # 优先复用台账 part_drafts 里登记的分篇 id（上轮分篇化后 exact 对齐）；
    # 兼容旧数据：首篇 media_id + previous_media_ids。
    target_ids: list[str] = []
    part_drafts = list((existing_entry or {}).get("part_drafts") or [])
    if part_drafts:
        target_ids = [pd["media_id"] for pd in part_drafts]
    else:
        prev_ids = list((existing_entry or {}).get("previous_media_ids") or [])
        if old_mid:
            target_ids = [old_mid] + prev_ids
        else:
            target_ids = list(prev_ids)
    store.mark_pending_update(
        account, prepared.docs_rel, collection_id=cid, series_id=sid
    )
    try:
        for i, part_dict in enumerate(article_dicts):
            mid_i = target_ids[i] if i < len(target_ids) else None
            if mid_i:
                client.update_draft(mid_i, part_dict)
            else:
                target_ids.append(client.add_draft(part_dict))
    except WeChatWAFBlockedError as waf_exc:
        store.rollback_pending(
            account,
            prepared.docs_rel,
            collection_id=cid,
            series_id=sid,
            previous_entry=existing_entry,
        )
        return (
            ItemOutcome(
                docs_rel=prepared.docs_rel,
                collection_id=cid,
                collection_title=prepared.collection_title,
                series_id=sid,
                title=prepared.title,
                action="update",
                status="failed",
                reason=redact_secrets(
                    f"分篇 draft/update 遇 WAF：{waf_exc}；请改用 --sync 重建分篇",
                    secrets,
                ),
                errors=[redact_secrets(str(waf_exc), secrets)],
            ),
            False,
        )
    except WeChatQuotaError as exc:
        store.rollback_pending(
            account,
            prepared.docs_rel,
            collection_id=cid,
            series_id=sid,
            previous_entry=existing_entry,
        )
        return (
            ItemOutcome(
                docs_rel=prepared.docs_rel,
                collection_id=cid,
                collection_title=prepared.collection_title,
                series_id=sid,
                title=prepared.title,
                action="update",
                status="quota_stopped",
                reason=str(exc),
            ),
            True,
        )
    except WeChatAPIError as exc:
        store.rollback_pending(
            account,
            prepared.docs_rel,
            collection_id=cid,
            series_id=sid,
            previous_entry=existing_entry,
        )
        return (
            ItemOutcome(
                docs_rel=prepared.docs_rel,
                collection_id=cid,
                collection_title=prepared.collection_title,
                series_id=sid,
                title=prepared.title,
                action="update",
                status="failed",
                reason=redact_secrets(str(exc), secrets),
                errors=[redact_secrets(str(exc), secrets)],
            ),
            False,
        )
    except WeChatAmbiguousError as exc:
        return (
            ItemOutcome(
                docs_rel=prepared.docs_rel,
                collection_id=cid,
                collection_title=prepared.collection_title,
                series_id=sid,
                title=prepared.title,
                action="pending_ambiguous",
                status="failed",
                reason=redact_secrets(
                    f"分篇 draft/update 结果未知（已留 pending 供下次 --resume 对账）：{exc}",
                    secrets,
                ),
                errors=[redact_secrets(str(exc), secrets)],
            ),
            False,
        )

    # 排除正在使用的 id 后，其余全部进 previous
    used = set(target_ids[: len(article_dicts)])
    leftover = [mid for mid in target_ids if mid not in used]
    store.complete_parts_entry(
        account,
        prepared.docs_rel,
        collection_id=cid,
        series_id=sid,
        media_ids=target_ids[: len(article_dicts)],
        titles=[p.title for p in parts],
        source_sha256=prepared.source_sha256,
        content_sha256s=[p.content_sha256 for p in parts],
        cover_sha256=prepared.cover.sha256 if prepared.cover else None,
        generator_version=prepared.generator_version,
        previous_media_ids=prev_extra + leftover,
    )
    return (
        ItemOutcome(
            docs_rel=prepared.docs_rel,
            collection_id=cid,
            collection_title=prepared.collection_title,
            series_id=sid,
            title=f"{prepared.title}（{len(article_dicts)} 篇分篇）",
            action="update",
            status="uploaded",
            reason=f"超长文 {len(article_dicts)} 条分篇草稿已就地更新",
            media_id=target_ids[0] if target_ids else None,
            body_images=len(
                {img.sha256 for p in parts for img in p.body_images.values()}
            ),
            cover_source=prepared.cover_source,
            warnings=prepared.warnings,
        ),
        False,
    )


def _upload_single(
    *,
    store: LedgerStore,
    client: Any,
    uploader: ImageUploader,
    account: str,
    prepared: PreparedArticle,
    decision: Decision,
    existing_entry: dict[str, Any] | None,
    secrets: list[str],
    parts: list[PreparedArticle] | None = None,
) -> tuple[ItemOutcome, bool]:
    """执行单篇（或一篇的多分篇）的「传图 → 写 pending → 调接口 → 写 ok/回滚」。

    ``parts`` 非空时是超长文分篇：判定/指纹以整篇为准（``prepared``），
    远端写 N 条草稿（标题带（i/N）后缀），台账单条记录、``parts`` 字段登记
    每个分篇的 media_id 与指纹。
    """
    if parts:
        return _upload_parts(
            store=store,
            client=client,
            uploader=uploader,
            account=account,
            prepared=prepared,
            decision=decision,
            existing_entry=existing_entry,
            secrets=secrets,
            parts=parts,
        )
    action = decision.action
    cid, sid = prepared.collection_id, prepared.series_id

    # 先上传正文图与封面；这一步如果失败还没写草稿、无需动台账
    try:
        article_dict, img_count = materialize_wechat_article(prepared, uploader)
    except WeChatQuotaError as exc:
        return (
            ItemOutcome(
                docs_rel=prepared.docs_rel,
                collection_id=cid,
                collection_title=prepared.collection_title,
                series_id=sid,
                title=prepared.title,
                action=action,
                status="quota_stopped",
                reason=str(exc),
            ),
            True,
        )
    except Exception as exc:
        return (
            ItemOutcome(
                docs_rel=prepared.docs_rel,
                collection_id=cid,
                collection_title=prepared.collection_title,
                series_id=sid,
                title=prepared.title,
                action=action,
                status="failed",
                reason=redact_secrets(f"素材上传失败：{exc}", secrets),
                errors=[redact_secrets(str(exc), secrets)],
            ),
            False,
        )

    # 写入协议：先落 pending，再调 draft 接口
    if action in ("add", "recreate"):
        old_mid = existing_entry.get("media_id") if existing_entry else None
        prev_extra = [old_mid] if (isinstance(old_mid, str) and old_mid) else []
        store.mark_pending_add(
            account,
            prepared.docs_rel,
            collection_id=cid,
            series_id=sid,
            title=prepared.title,
            source_sha256=prepared.source_sha256,
            content_sha256=prepared.content_sha256,
            cover_sha256=prepared.cover.sha256 if prepared.cover else None,
            generator_version=prepared.generator_version,
            previous_media_ids=prev_extra,
        )
        try:
            new_mid = client.add_draft(article_dict)
        except WeChatQuotaError as exc:
            store.rollback_pending(
                account,
                prepared.docs_rel,
                collection_id=cid,
                series_id=sid,
                previous_entry=existing_entry,
            )
            return (
                ItemOutcome(
                    docs_rel=prepared.docs_rel,
                    collection_id=cid,
                    collection_title=prepared.collection_title,
                    series_id=sid,
                    title=prepared.title,
                    action=action,
                    status="quota_stopped",
                    reason=str(exc),
                ),
                True,
            )
        except WeChatAPIError as exc:
            # 微信明确拒绝建稿：安全回滚 pending
            store.rollback_pending(
                account,
                prepared.docs_rel,
                collection_id=cid,
                series_id=sid,
                previous_entry=existing_entry,
            )
            return (
                ItemOutcome(
                    docs_rel=prepared.docs_rel,
                    collection_id=cid,
                    collection_title=prepared.collection_title,
                    series_id=sid,
                    title=prepared.title,
                    action=action,
                    status="failed",
                    reason=redact_secrets(str(exc), secrets),
                    errors=[redact_secrets(str(exc), secrets)],
                ),
                False,
            )
        except WeChatAmbiguousError as exc:
            # 超时/断连结果未知：保留 pending 落盘，绝不重试，留给下次对账
            return (
                ItemOutcome(
                    docs_rel=prepared.docs_rel,
                    collection_id=cid,
                    collection_title=prepared.collection_title,
                    series_id=sid,
                    title=prepared.title,
                    action="pending_ambiguous",
                    status="failed",
                    reason=redact_secrets(
                        f"draft/add 结果未知（已留 pending 供下次 --resume 对账）：{exc}",
                        secrets,
                    ),
                    errors=[redact_secrets(str(exc), secrets)],
                ),
                False,
            )

        store.complete_entry(
            account,
            prepared.docs_rel,
            collection_id=cid,
            series_id=sid,
            media_id=new_mid,
            title=prepared.title,
            source_sha256=prepared.source_sha256,
            content_sha256=prepared.content_sha256,
            cover_sha256=prepared.cover.sha256 if prepared.cover else None,
            generator_version=prepared.generator_version,
        )
        return (
            ItemOutcome(
                docs_rel=prepared.docs_rel,
                collection_id=cid,
                collection_title=prepared.collection_title,
                series_id=sid,
                title=prepared.title,
                action=action,
                status="uploaded",
                reason="草稿已创建" if action == "add" else "远端缺失已重建草稿",
                media_id=new_mid,
                previous_media_id=old_mid if isinstance(old_mid, str) else None,
                body_images=img_count,
                cover_source=prepared.cover_source,
                warnings=prepared.warnings,
            ),
            False,
        )

    # action == "update"
    target_mid = str(decision.media_id or "")
    store.mark_pending_update(
        account, prepared.docs_rel, collection_id=cid, series_id=sid
    )
    try:
        client.update_draft(target_mid, article_dict)
    except WeChatWAFBlockedError as waf_exc:
        # 腾讯云 WAF 拦截 draft/update（常见于 PostgreSQL 建表 DDL），
        # 同一份内容走 draft/add 可放行：改为新建并将旧 media_id 归档进 previous_media_ids。
        store.mark_pending_add(
            account,
            prepared.docs_rel,
            collection_id=cid,
            series_id=sid,
            title=prepared.title,
            source_sha256=prepared.source_sha256,
            content_sha256=prepared.content_sha256,
            cover_sha256=prepared.cover.sha256 if prepared.cover else None,
            generator_version=prepared.generator_version,
            previous_media_ids=[target_mid],
        )
        try:
            new_mid = client.add_draft(article_dict)
        except WeChatAPIError as add_exc:
            store.rollback_pending(
                account,
                prepared.docs_rel,
                collection_id=cid,
                series_id=sid,
                previous_entry=existing_entry,
            )
            return (
                ItemOutcome(
                    docs_rel=prepared.docs_rel,
                    collection_id=cid,
                    collection_title=prepared.collection_title,
                    series_id=sid,
                    title=prepared.title,
                    action="update",
                    status="failed",
                    reason=redact_secrets(
                        f"draft/update 遇 WAF 后改走 draft/add 仍失败：{add_exc}",
                        secrets,
                    ),
                    errors=[redact_secrets(str(add_exc), secrets)],
                ),
                False,
            )
        except WeChatAmbiguousError as add_exc:
            return (
                ItemOutcome(
                    docs_rel=prepared.docs_rel,
                    collection_id=cid,
                    collection_title=prepared.collection_title,
                    series_id=sid,
                    title=prepared.title,
                    action="pending_ambiguous",
                    status="failed",
                    reason=redact_secrets(
                        f"WAF 回退 draft/add 结果未知（已留 pending 供下次对账）：{add_exc}",
                        secrets,
                    ),
                    errors=[redact_secrets(str(add_exc), secrets)],
                ),
                False,
            )
        store.complete_entry(
            account,
            prepared.docs_rel,
            collection_id=cid,
            series_id=sid,
            media_id=new_mid,
            title=prepared.title,
            source_sha256=prepared.source_sha256,
            content_sha256=prepared.content_sha256,
            cover_sha256=prepared.cover.sha256 if prepared.cover else None,
            generator_version=prepared.generator_version,
        )
        warns = list(prepared.warnings) + [
            f"{waf_exc}；已改为新建草稿 {new_mid}，旧草稿 {target_mid} 已收入 previous_media_ids 待人工清理"
        ]
        return (
            ItemOutcome(
                docs_rel=prepared.docs_rel,
                collection_id=cid,
                collection_title=prepared.collection_title,
                series_id=sid,
                title=prepared.title,
                action="recreate",
                status="uploaded",
                reason="draft/update 被 WAF 拦截，已改走 draft/add 重建",
                media_id=new_mid,
                previous_media_id=target_mid,
                body_images=img_count,
                cover_source=prepared.cover_source,
                warnings=warns,
            ),
            False,
        )
    except WeChatQuotaError as exc:
        store.rollback_pending(
            account,
            prepared.docs_rel,
            collection_id=cid,
            series_id=sid,
            previous_entry=existing_entry,
        )
        return (
            ItemOutcome(
                docs_rel=prepared.docs_rel,
                collection_id=cid,
                collection_title=prepared.collection_title,
                series_id=sid,
                title=prepared.title,
                action="update",
                status="quota_stopped",
                reason=str(exc),
            ),
            True,
        )
    except WeChatAPIError as exc:
        store.rollback_pending(
            account,
            prepared.docs_rel,
            collection_id=cid,
            series_id=sid,
            previous_entry=existing_entry,
        )
        return (
            ItemOutcome(
                docs_rel=prepared.docs_rel,
                collection_id=cid,
                collection_title=prepared.collection_title,
                series_id=sid,
                title=prepared.title,
                action="update",
                status="failed",
                reason=redact_secrets(str(exc), secrets),
                errors=[redact_secrets(str(exc), secrets)],
            ),
            False,
        )
    except WeChatAmbiguousError as exc:
        return (
            ItemOutcome(
                docs_rel=prepared.docs_rel,
                collection_id=cid,
                collection_title=prepared.collection_title,
                series_id=sid,
                title=prepared.title,
                action="pending_ambiguous",
                status="failed",
                reason=redact_secrets(
                    f"draft/update 结果未知（已留 pending 供下次 --resume 对账）：{exc}",
                    secrets,
                ),
                errors=[redact_secrets(str(exc), secrets)],
            ),
            False,
        )

    store.complete_entry(
        account,
        prepared.docs_rel,
        collection_id=cid,
        series_id=sid,
        media_id=target_mid,
        title=prepared.title,
        source_sha256=prepared.source_sha256,
        content_sha256=prepared.content_sha256,
        cover_sha256=prepared.cover.sha256 if prepared.cover else None,
        generator_version=prepared.generator_version,
    )
    return (
        ItemOutcome(
            docs_rel=prepared.docs_rel,
            collection_id=cid,
            collection_title=prepared.collection_title,
            series_id=sid,
            title=prepared.title,
            action="update",
            status="uploaded",
            reason="既有草稿已就地更新",
            media_id=target_mid,
            body_images=img_count,
            cover_source=prepared.cover_source,
            warnings=prepared.warnings,
        ),
        False,
    )


class _PartSpecView:
    """分篇的 spec 视图：display_title 追加（i/N）后缀，其余沿用整篇 spec。"""

    def __init__(self, spec: Any, title: str):
        self._spec = spec
        self.display_title = title

    def __getattr__(self, name: str) -> Any:
        return getattr(self._spec, name)


class _PartResultView:
    """分篇的 result 视图：spec 用分篇标题视图，body_html 用该篇正文。"""

    def __init__(self, result: Any, part: dict[str, Any]):
        self._result = result
        self.spec = _PartSpecView(result.spec, part["title"])
        self.body_html = part["body_html"]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._result, name)


class _NullContext:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *_exc: Any) -> None:
        return None
