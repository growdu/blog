"""微信公众号草稿台账守卫与单元测试（设计见 ``design/微信公众号草稿台账设计.md``）。

两部分：

1. **仓库守卫（进 ``site-guard.yml``）**：对 ``data/wechat/drafts/`` 执行整库校验，
   防止搬家忘迁键、``media_id`` 重复、状态字段自相矛盾、非规范序列化噪音、
   或凭据键名混入公开仓库；并自带「故意写坏」的守卫自检。目录尚不存在时通过。
2. **纯函数与隔离提交单测**：覆盖归一化指纹（含 mermaid 重渲不变性）、重定向链
   URL 匹配、§4 判定表每一行、``pending`` 写入/回滚/对账、互斥锁、搬家迁键、
   CLI 子命令以及真实临时 git 仓库下的隔离自动 commit。不碰网络，不调用微信接口。
"""

from __future__ import annotations

import datetime
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
TOOLS_DIR = REPO / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from wechat_upload.ledger import (  # noqa: E402
    LedgerError,
    LedgerLock,
    LedgerLockError,
    LedgerStore,
    RemoteDraft,
    canonical_url_slug,
    check_git_preflight,
    commit_ledger_files,
    compute_content_sha256,
    decide_action,
    dumps_ledger,
    find_matching_remote_drafts,
    format_commit_message,
    is_remote_edited,
    reconcile_account,
    relocate_entries,
    remote_drafts_from_batchget,
    validate_ledger_dir,
)


def _load_cli_module():
    spec = importlib.util.spec_from_file_location(
        "wechat_ledger_cli", TOOLS_DIR / "wechat-ledger.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_fake_repo(
    tmp_path: Path, docs: tuple[str, ...] = ("a/one.md", "b/two.md")
) -> Path:
    repo = tmp_path / "repo"
    (repo / "docs").mkdir(parents=True)
    for rel in docs:
        target = repo / "docs" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"# 标题 {rel}\n\n正文内容。\n", encoding="utf-8")
    (repo / "_config.yml").write_text(
        "url: https://growdu.cn\nroot: /\n", encoding="utf-8"
    )
    return repo


def _init_git_repo(repo: Path) -> None:
    def run(*args: str) -> None:
        res = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"git {args} failed: {res.stderr}"

    # `git init -b <branch>` 需要 git ≥ 2.28；本机系统 git 更老，
    # 用 init + symbolic-ref 等价替代
    run("init")
    run("symbolic-ref", "HEAD", "refs/heads/master")
    run("config", "user.name", "Test Bot")
    run("config", "user.email", "test@example.com")
    run("add", "-A")
    run("commit", "-m", "init")


def _sample_ok_entry(
    media_id: str = "mid-1",
    *,
    title: str = "合集｜文章一",
    content_sha256: str | None = "c" * 64,
    updated_at: str = "2026-12-14T06:00:00Z",
    previous_media_ids: list[str] | None = None,
) -> dict:
    return {
        "status": "ok",
        "media_id": media_id,
        "title": title,
        "source_sha256": "a" * 64,
        "content_sha256": content_sha256,
        "cover_sha256": None,
        "generator_version": "0.1.0",
        "part": 1,
        "parts": 1,
        "created_at": "2026-12-14T06:00:00Z",
        "updated_at": updated_at,
        "previous_media_ids": list(previous_media_ids or []),
    }


def _write_ledger(
    repo: Path,
    account: str,
    collection_id: str | None,
    series_id: str | None,
    items: dict,
    *,
    raw_override: str | None = None,
) -> Path:
    fname = (
        f"{collection_id}-{series_id}.json"
        if (collection_id and series_id)
        else "_standalone.json"
    )
    path = repo / "data" / "wechat" / "drafts" / account / fname
    path.parent.mkdir(parents=True, exist_ok=True)
    if raw_override is not None:
        path.write_text(raw_override, encoding="utf-8")
    else:
        data = {
            "schema_version": 1,
            "account": account,
            "collection_id": collection_id,
            "series_id": series_id,
            "items": items,
        }
        path.write_text(dumps_ledger(data), encoding="utf-8")
    return path


# --- 1. 仓库守卫（CI 契约） -----------------------------------------------------


def test_repo_wechat_ledger_is_valid():
    """真实仓库的 data/wechat/drafts/（若存在）必须通过全部守卫规则。"""
    errors = validate_ledger_dir(str(REPO))
    assert not errors, "微信草稿台账校验失败：\n  " + "\n  ".join(errors)


# --- 2. 守卫自检：故意写坏的台账必须被抓出来 -----------------------------------


def test_validator_accepts_clean_ledger_and_catches_missing_doc(tmp_path):
    repo = _make_fake_repo(tmp_path, ("pg/a.md",))
    _write_ledger(repo, "primary", "pg", "L1", {"pg/a.md": _sample_ok_entry("m1")})
    assert validate_ledger_dir(str(repo)) == []

    # 删掉母稿（模拟搬家忘迁键）：ok 必报，retired 允许
    (repo / "docs" / "pg" / "a.md").unlink()
    errs = validate_ledger_dir(str(repo))
    assert any("不存在" in e for e in errs)

    retired = _sample_ok_entry("m1")
    retired["status"] = "retired"
    retired["retired_at"] = "2026-12-14T08:00:00Z"
    _write_ledger(repo, "primary", "pg", "L1", {"pg/a.md": retired})
    assert validate_ledger_dir(str(repo)) == []


def test_validator_catches_duplicate_media_id_and_previous_overlap(tmp_path):
    repo = _make_fake_repo(tmp_path, ("pg/a.md", "pg/b.md"))
    _write_ledger(repo, "primary", "pg", "L1", {"pg/a.md": _sample_ok_entry("dup-id")})
    _write_ledger(repo, "primary", "pg", "L2", {"pg/b.md": _sample_ok_entry("dup-id")})
    errs = validate_ledger_dir(str(repo))
    assert any("重复" in e and "dup-id" in e for e in errs)

    # 另一篇的 previous_media_ids 撞上当前 media_id
    _write_ledger(
        repo,
        "primary",
        "pg",
        "L2",
        {"pg/b.md": _sample_ok_entry("other-id", previous_media_ids=["dup-id"])},
    )
    errs = validate_ledger_dir(str(repo))
    assert any("dup-id" in e and "previous_media_ids" in e for e in errs)


def test_validator_catches_secret_keys_and_non_canonical_format(tmp_path):
    repo = _make_fake_repo(tmp_path, ("pg/a.md",))
    bad_entry = _sample_ok_entry("m1")
    bad_entry["access_token"] = "should-never-commit"
    _write_ledger(repo, "primary", "pg", "L1", {"pg/a.md": bad_entry})
    errs = validate_ledger_dir(str(repo))
    assert any("凭据类键名" in e for e in errs)

    # 非规范序列化（缺少尾换行 / 键乱序）
    raw = json.dumps(
        {
            "items": {"pg/a.md": _sample_ok_entry("m1")},
            "schema_version": 1,
            "account": "primary",
            "collection_id": "pg",
            "series_id": "L1",
        },
        ensure_ascii=False,
    )
    _write_ledger(repo, "primary", "pg", "L1", {}, raw_override=raw)
    errs = validate_ledger_dir(str(repo))
    assert any("未规范化" in e for e in errs)


def test_validator_catches_status_inconsistencies_and_header_mismatch(tmp_path):
    repo = _make_fake_repo(tmp_path, ("pg/a.md",))

    # pending(add) 不得带 media_id
    bad_pending = _sample_ok_entry("should-be-null")
    bad_pending["status"] = "pending"
    bad_pending["pending"] = {"op": "add", "since": "2026-12-14T06:00:00Z"}
    _write_ledger(repo, "primary", "pg", "L1", {"pg/a.md": bad_pending})
    errs = validate_ledger_dir(str(repo))
    assert any("pending(add)" in e for e in errs)

    # pending(update) 必须保留 media_id
    bad_pending_up = _sample_ok_entry("")
    bad_pending_up["media_id"] = None
    bad_pending_up["status"] = "pending"
    bad_pending_up["pending"] = {"op": "update", "since": "2026-12-14T06:00:00Z"}
    _write_ledger(repo, "primary", "pg", "L1", {"pg/a.md": bad_pending_up})
    errs = validate_ledger_dir(str(repo))
    assert any("pending(update)" in e for e in errs)

    # missing_remote 必须把 media_id 置 null
    bad_missing = _sample_ok_entry("still-here")
    bad_missing["status"] = "missing_remote"
    _write_ledger(repo, "primary", "pg", "L1", {"pg/a.md": bad_missing})
    errs = validate_ledger_dir(str(repo))
    assert any("missing_remote" in e for e in errs)

    # 目录名与 account 不一致
    path = _write_ledger(
        repo, "primary", "pg", "L1", {"pg/a.md": _sample_ok_entry("m1")}
    )
    wrong = json.loads(path.read_text(encoding="utf-8"))
    wrong["account"] = "other"
    path.write_text(dumps_ledger(wrong), encoding="utf-8")
    errs = validate_ledger_dir(str(repo))
    assert any("不一致" in e for e in errs)


# --- 3. 规范化序列化与无变化不写盘 ---------------------------------------------


def test_canonical_serialization_is_deterministic_and_noop_when_unchanged(tmp_path):
    repo = _make_fake_repo(tmp_path, ("b.md", "a.md"))
    store = LedgerStore(str(repo))
    path = store.file_path("primary", "pg", "L1")
    data1 = {
        "items": {"b.md": _sample_ok_entry("m2"), "a.md": _sample_ok_entry("m1")},
        "series_id": "L1",
        "collection_id": "pg",
        "account": "primary",
        "schema_version": 1,
    }
    data2 = {
        "schema_version": 1,
        "account": "primary",
        "collection_id": "pg",
        "series_id": "L1",
        "items": {"a.md": _sample_ok_entry("m1"), "b.md": _sample_ok_entry("m2")},
    }
    assert dumps_ledger(data1) == dumps_ledger(data2)
    assert list(json.loads(dumps_ledger(data1))["items"].keys()) == ["a.md", "b.md"]

    assert store.save_file(path, data1) is True
    store.clear_touched()
    assert store.save_file(path, data2) is False
    assert store.touched_paths == []


# --- 4. 归一化内容指纹（设计 §3） ----------------------------------------------


def test_content_fingerprint_ignores_mermaid_png_rerender_bytes():
    """mermaid 重渲产出不同 PNG 字节和文件名，但图源码未变 → content_sha256 必须相同。"""
    html_run1 = '<p>引言</p><img src="assets/1111aaaa2222bbbb.png"/><img src="assets/deadbeef00001111.jpg"/>'
    assets_run1 = [
        {
            "export": "assets/1111aaaa2222bbbb.png",
            "source": "mermaid:abcdef0123456789",
            "sha256": "1" * 64,
            "kind": "diagram",
        },
        {
            "export": "assets/deadbeef00001111.jpg",
            "source": "pg/arch.jpg",
            "sha256": "9" * 64,
            "kind": "local",
        },
    ]
    # 第二次渲染：同一张 mermaid 图截出了不同像素（新文件名 + 新 sha256），本地图未变
    html_run2 = '<p>引言</p><img src="assets/9999cccc8888dddd.png"/><img src="assets/deadbeef00001111.jpg"/>'
    assets_run2 = [
        {
            "export": "assets/9999cccc8888dddd.png",
            "source": "mermaid:abcdef0123456789",
            "sha256": "2" * 64,
            "kind": "diagram",
        },
        {
            "export": "assets/deadbeef00001111.jpg",
            "source": "pg/arch.jpg",
            "sha256": "9" * 64,
            "kind": "local",
        },
    ]
    fp1 = compute_content_sha256(
        title="PG｜逻辑复制",
        content_html=html_run1,
        assets=assets_run1,
        content_source_url="https://growdu.cn/2026/03/03/pg/logical/",
    )
    fp2 = compute_content_sha256(
        title="PG｜逻辑复制",
        content_html=html_run2,
        assets=assets_run2,
        content_source_url="https://growdu.cn/2026/03/03/pg/logical/",
    )
    assert fp1 == fp2

    # 改了 mermaid 源码（source 指纹变化）→ 必须算变
    assets_diagram_edited = [
        {
            "export": "assets/9999cccc8888dddd.png",
            "source": "mermaid:ffffffffffffffff",
            "sha256": "2" * 64,
            "kind": "diagram",
        },
        {
            "export": "assets/deadbeef00001111.jpg",
            "source": "pg/arch.jpg",
            "sha256": "9" * 64,
            "kind": "local",
        },
    ]
    fp_diagram_edited = compute_content_sha256(
        title="PG｜逻辑复制",
        content_html=html_run2,
        assets=assets_diagram_edited,
        content_source_url="https://growdu.cn/2026/03/03/pg/logical/",
    )
    assert fp_diagram_edited != fp1

    # 改了本地图片内容（sha256 变化）→ 必须算变
    assets_img_edited = [
        {
            "export": "assets/9999cccc8888dddd.png",
            "source": "mermaid:abcdef0123456789",
            "sha256": "2" * 64,
            "kind": "diagram",
        },
        {
            "export": "assets/deadbeef00001111.jpg",
            "source": "pg/arch.jpg",
            "sha256": "8" * 64,
            "kind": "local",
        },
    ]
    fp_img_edited = compute_content_sha256(
        title="PG｜逻辑复制",
        content_html=html_run2,
        assets=assets_img_edited,
        content_source_url="https://growdu.cn/2026/03/03/pg/logical/",
    )
    assert fp_img_edited != fp1

    # 改标题或封面指纹 → 必须算变
    fp_title_changed = compute_content_sha256(
        title="PG｜逻辑复制（修订）",
        content_html=html_run2,
        assets=assets_run2,
        content_source_url="https://growdu.cn/2026/03/03/pg/logical/",
    )
    fp_cover_changed = compute_content_sha256(
        title="PG｜逻辑复制",
        content_html=html_run2,
        assets=assets_run2,
        content_source_url="https://growdu.cn/2026/03/03/pg/logical/",
        cover_sha256="f" * 64,
    )
    assert fp_title_changed != fp1
    assert fp_cover_changed != fp1


# --- 5. URL 规范化与重定向链比对（设计 §4） ------------------------------------


def test_canonical_url_follows_dated_and_chained_redirects():
    redirects = {
        "2022/10/25/cluster/raft/raft协议": "distributed/raft/raft协议",
        "distributed/raft/raft协议": "source-tracks/distributed/L2-consensus/raft协议",
        "loop/a": "loop/b",
        "loop/b": "loop/a",
    }
    old_url = "https://growdu.cn/blog/2022/10/25/cluster/raft/raft%E5%8D%8F%E8%AE%AE/index.html"
    new_permalink = (
        "/2022/10/25/source-tracks/distributed/L2-consensus/raft%E5%8D%8F%E8%AE%AE/"
    )
    assert canonical_url_slug(old_url, redirects=redirects, site_root="/blog/") == (
        canonical_url_slug(new_permalink, redirects=redirects, site_root="/blog/")
    )
    # 环路不会死循环
    assert canonical_url_slug("https://growdu.cn/loop/a/", redirects=redirects) in {
        "loop/a",
        "loop/b",
    }


def test_find_matching_remote_drafts_prefers_url_and_falls_back_for_standalone():
    raw_batchget = {
        "item": [
            {
                "media_id": "m-url",
                "update_time": 1765692000,
                "content": {
                    "news_item": [
                        {
                            "title": "后台被改过的标题",
                            "content_source_url": "https://growdu.cn/2026/03/03/pg/logical/",
                        }
                    ]
                },
            },
            {
                "media_id": "m-standalone",
                "update_time": 1765692100,
                "content": {
                    "news_item": [{"title": "独立单篇", "content_source_url": ""}]
                },
            },
        ]
    }
    drafts = remote_drafts_from_batchget(raw_batchget)
    # 即使标题改了，只要原文 URL 对得上就命中
    found = find_matching_remote_drafts(
        drafts,
        content_source_url="/2026/03/03/pg/logical/",
        title="原标题",
    )
    assert [d.media_id for d in found] == ["m-url"]

    # 独立单篇无 URL 时退回精确标题匹配
    standalone = find_matching_remote_drafts(
        drafts, content_source_url="", title="独立单篇"
    )
    assert [d.media_id for d in standalone] == ["m-standalone"]


# --- 6. 判定表全覆盖（设计 §4 每一行） -----------------------------------------


def test_decision_table_covers_every_row():
    base_ts = int(
        datetime.datetime(
            2026, 12, 14, 6, 0, 0, tzinfo=datetime.timezone.utc
        ).timestamp()
    )
    fp_same = "c" * 64
    fp_new = "d" * 64
    entry_ok = _sample_ok_entry(
        "m1", content_sha256=fp_same, updated_at="2026-12-14T06:00:00Z"
    )
    remote_clean = RemoteDraft(media_id="m1", update_time=base_ts + 30)
    remote_edited = RemoteDraft(media_id="m1", update_time=base_ts + 300)
    remote_orphan = RemoteDraft(media_id="m-orphan", update_time=base_ts)

    assert is_remote_edited(remote_clean.update_time, entry_ok["updated_at"]) is False
    assert is_remote_edited(remote_edited.update_time, entry_ok["updated_at"]) is True

    # 1. 无条目 × 无匹配 → add
    assert decide_action(None, fp_same, {}, ()).action == "add"
    # 2. 无条目 × 有同原文草稿 → blocked_orphan（不新建）
    d = decide_action(None, fp_same, {"m-orphan": remote_orphan}, [remote_orphan])
    assert d.action == "blocked_orphan" and d.media_id == "m-orphan"
    # 3. ok 指纹同 × 未改 → skip
    assert decide_action(entry_ok, fp_same, {"m1": remote_clean}).action == "skip"
    # 4. ok 指纹同 × 后台改过 → warn_remote_edited
    assert (
        decide_action(entry_ok, fp_same, {"m1": remote_edited}).action
        == "warn_remote_edited"
    )
    # 5. ok 指纹不同 × 未改，默认拒绝
    assert (
        decide_action(entry_ok, fp_new, {"m1": remote_clean}).action
        == "blocked_update_requires_flag"
    )
    # 6. ok 指纹不同 × 未改 + --update-existing → update
    assert (
        decide_action(
            entry_ok, fp_new, {"m1": remote_clean}, update_existing=True
        ).action
        == "update"
    )
    # 7. ok 指纹不同 × 后台改过 + 仅 --update-existing → blocked_remote_edited
    assert (
        decide_action(
            entry_ok, fp_new, {"m1": remote_edited}, update_existing=True
        ).action
        == "blocked_remote_edited"
    )
    # 8. ok 指纹不同 × 后台改过 + --update-existing + --overwrite-remote-edits → update
    assert (
        decide_action(
            entry_ok,
            fp_new,
            {"m1": remote_edited},
            update_existing=True,
            overwrite_remote_edits=True,
        ).action
        == "update"
    )
    # 9. ok × 远端已删 → recreate
    assert decide_action(entry_ok, fp_same, {}).action == "recreate"
    # 10. ok × 原 media_id 不在但另有同原文草稿 → blocked_orphan
    assert (
        decide_action(
            entry_ok, fp_same, {"m-orphan": remote_orphan}, [remote_orphan]
        ).action
        == "blocked_orphan"
    )
    # 11. pending → blocked_pending
    entry_pending = dict(
        entry_ok,
        status="pending",
        pending={"op": "update", "since": "2026-12-14T06:00:00Z"},
    )
    assert (
        decide_action(entry_pending, fp_same, {"m1": remote_clean}).action
        == "blocked_pending"
    )
    # 12. missing_remote → recreate
    entry_missing = dict(
        entry_ok, status="missing_remote", media_id=None, previous_media_ids=["m1"]
    )
    assert decide_action(entry_missing, fp_same, {}).action == "recreate"
    # 13. retired → blocked_retired
    entry_retired = dict(entry_ok, status="retired", retired_at="2026-12-14T07:00:00Z")
    assert (
        decide_action(entry_retired, fp_same, {"m1": remote_clean}).action
        == "blocked_retired"
    )


# --- 7. 写入协议、回滚、互斥锁与对账（设计 §5） --------------------------------


def test_write_protocol_pending_complete_rollback_and_lock(tmp_path):
    repo = _make_fake_repo(tmp_path, ("pg/a.md", "pg/b.md"))
    store = LedgerStore(str(repo))
    t0 = datetime.datetime(2026, 12, 14, 6, 0, 0, tzinfo=datetime.timezone.utc)
    t1 = datetime.datetime(2026, 12, 14, 6, 1, 0, tzinfo=datetime.timezone.utc)

    # 新建：pending(add) → complete(ok)
    p = store.mark_pending_add(
        "primary",
        "pg/a.md",
        collection_id="pg",
        series_id="L1",
        title="PG｜A",
        source_sha256="1" * 64,
        content_sha256="2" * 64,
        cover_sha256=None,
        generator_version="0.1.0",
        now=t0,
    )
    assert p["status"] == "pending" and p["media_id"] is None
    assert validate_ledger_dir(str(repo)) == []

    done = store.complete_entry(
        "primary",
        "pg/a.md",
        collection_id="pg",
        series_id="L1",
        media_id="mid-a",
        title="PG｜A",
        source_sha256="1" * 64,
        content_sha256="2" * 64,
        cover_sha256=None,
        generator_version="0.1.0",
        now=t1,
    )
    assert done["status"] == "ok" and done["media_id"] == "mid-a"
    assert "pending" not in done
    assert validate_ledger_dir(str(repo)) == []

    # 明确失败回滚：新篇回滚应删除条目（空文件连带清理）
    store.mark_pending_add(
        "primary",
        "pg/b.md",
        collection_id="pg",
        series_id="L2",
        title="PG｜B",
        source_sha256="3" * 64,
        content_sha256="4" * 64,
        cover_sha256=None,
        generator_version="0.1.0",
        now=t0,
    )
    l2_path = store.file_path("primary", "pg", "L2")
    assert os.path.isfile(l2_path)
    store.rollback_pending(
        "primary", "pg/b.md", collection_id="pg", series_id="L2", previous_entry=None
    )
    assert not os.path.exists(l2_path)

    # 更新回滚应还原旧条目
    store.mark_pending_update(
        "primary", "pg/a.md", collection_id="pg", series_id="L1", now=t1
    )
    assert store.find_entry("primary", "pg/a.md").entry["status"] == "pending"
    store.rollback_pending(
        "primary", "pg/a.md", collection_id="pg", series_id="L1", previous_entry=done
    )
    restored = store.find_entry("primary", "pg/a.md").entry
    assert restored["status"] == "ok" and restored["media_id"] == "mid-a"

    # 本机互斥锁防并发
    lock_path = str(repo / ".wechat-export" / ".upload.lock")
    with LedgerLock(lock_path):
        with pytest.raises(LedgerLockError):
            LedgerLock(lock_path).acquire()
    # 释放后可重入
    with LedgerLock(lock_path):
        pass


def test_reconcile_handles_all_pending_missing_and_orphan_cases(tmp_path):
    docs = (
        "pg/add-hit.md",
        "pg/add-miss.md",
        "pg/add-dup.md",
        "pg/upd-alive.md",
        "pg/ok-gone.md",
        "pg/orphan-doc.md",
    )
    repo = _make_fake_repo(tmp_path, docs)
    store = LedgerStore(str(repo))
    t0 = datetime.datetime(2026, 12, 14, 6, 0, 0, tzinfo=datetime.timezone.utc)

    for rel in ("pg/add-hit.md", "pg/add-miss.md", "pg/add-dup.md"):
        store.mark_pending_add(
            "primary",
            rel,
            collection_id="pg",
            series_id="L1",
            title=rel,
            source_sha256="1" * 64,
            content_sha256="2" * 64,
            cover_sha256=None,
            generator_version="0.1.0",
            now=t0,
        )
    store.complete_entry(
        "primary",
        "pg/upd-alive.md",
        collection_id="pg",
        series_id="L1",
        media_id="m-upd",
        title="upd",
        source_sha256="1" * 64,
        content_sha256="2" * 64,
        cover_sha256=None,
        generator_version="0.1.0",
        now=t0,
    )
    store.mark_pending_update(
        "primary", "pg/upd-alive.md", collection_id="pg", series_id="L1", now=t0
    )
    store.complete_entry(
        "primary",
        "pg/ok-gone.md",
        collection_id="pg",
        series_id="L1",
        media_id="m-gone",
        title="gone",
        source_sha256="1" * 64,
        content_sha256="2" * 64,
        cover_sha256=None,
        generator_version="0.1.0",
        now=t0,
    )

    doc_urls = {
        "pg/add-hit.md": "/2026/12/14/pg/add-hit/",
        "pg/add-miss.md": "/2026/12/14/pg/add-miss/",
        "pg/add-dup.md": "/2026/12/14/pg/add-dup/",
        "pg/upd-alive.md": "/2026/12/14/pg/upd-alive/",
        "pg/ok-gone.md": "/2026/12/14/pg/ok-gone/",
        "pg/orphan-doc.md": "/2026/12/14/pg/orphan-doc/",
    }
    remote = [
        RemoteDraft("m-hit", "hit", "https://growdu.cn/2026/12/14/pg/add-hit/", 100),
        RemoteDraft(
            "m-dup-old", "dup", "https://growdu.cn/2026/12/14/pg/add-dup/", 100
        ),
        RemoteDraft(
            "m-dup-new", "dup", "https://growdu.cn/2026/12/14/pg/add-dup/", 200
        ),
        RemoteDraft("m-upd", "upd", "https://growdu.cn/2026/12/14/pg/upd-alive/", 150),
        RemoteDraft(
            "m-orphan", "orphan", "https://growdu.cn/2026/12/14/pg/orphan-doc/", 300
        ),
    ]

    # dry-run 不写盘
    store.clear_touched()
    dry = reconcile_account(
        store, "primary", remote, doc_urls_by_rel=doc_urls, apply=False
    )
    assert store.touched_paths == []
    assert dry.claimed_pending == [("pg/add-hit.md", "m-hit")]
    assert dry.cleared_pending == ["pg/add-miss.md"]
    assert dry.duplicate_pending == [("pg/add-dup.md", "m-dup-new", ["m-dup-old"])]
    assert dry.reset_pending_update == [("pg/upd-alive.md", "m-upd")]
    assert dry.marked_missing == [("pg/ok-gone.md", "m-gone")]
    assert [(d.media_id, c) for d, c in dry.orphans] == [
        ("m-orphan", "pg/orphan-doc.md")
    ]

    # apply 落盘并通过全部守卫校验
    reconcile_account(store, "primary", remote, doc_urls_by_rel=doc_urls, apply=True)
    assert validate_ledger_dir(str(repo)) == []
    assert store.find_entry("primary", "pg/add-miss.md") is None
    assert store.find_entry("primary", "pg/add-hit.md").entry["media_id"] == "m-hit"
    dup_entry = store.find_entry("primary", "pg/add-dup.md").entry
    assert dup_entry["media_id"] == "m-dup-new"
    assert dup_entry["previous_media_ids"] == ["m-dup-old"]
    upd_entry = store.find_entry("primary", "pg/upd-alive.md").entry
    assert upd_entry["status"] == "ok" and upd_entry["content_sha256"] is None
    gone_entry = store.find_entry("primary", "pg/ok-gone.md").entry
    assert gone_entry["status"] == "missing_remote"
    assert gone_entry["media_id"] is None
    assert gone_entry["previous_media_ids"] == ["m-gone"]


# --- 8. 搬家迁键与 CLI 子命令 --------------------------------------------------


def test_relocate_moves_across_series_files_and_cleans_empty_old_file(tmp_path):
    repo = _make_fake_repo(tmp_path, ("new/path.md",))
    store = LedgerStore(str(repo))
    _write_ledger(
        repo, "primary", "old", "L1", {"old/path.md": _sample_ok_entry("m-move")}
    )

    moved = relocate_entries(
        store,
        {"docs/old/path.md": "new/path.md"},
        series_lookup=lambda _rel: ("newcol", "L2"),
    )
    assert moved == [("primary", "old/path.md", "new/path.md")]
    assert not os.path.exists(store.file_path("primary", "old", "L1"))
    assert os.path.isfile(store.file_path("primary", "newcol", "L2"))
    assert validate_ledger_dir(str(repo)) == []


def test_claim_rejects_duplicate_media_id(tmp_path):
    repo = _make_fake_repo(tmp_path, ("pg/a.md", "pg/b.md"))
    store = LedgerStore(str(repo))
    store.claim_entry(
        "primary",
        "pg/a.md",
        media_id="m-shared",
        collection_id="pg",
        series_id="L1",
        title="A",
    )
    with pytest.raises(LedgerError, match="已被 pg/a.md 占用"):
        store.claim_entry(
            "primary",
            "pg/b.md",
            media_id="m-shared",
            collection_id="pg",
            series_id="L1",
            title="B",
        )


# --- 9. Git 开跑检查、隔离自动 commit 与 CLI 端到端 ----------------------------


def test_commit_ledger_files_isolates_from_unrelated_staged_and_unstaged_changes(
    tmp_path,
):
    """自动 commit 只能提交本次改动的台账文件，绝不能夹带暂存区和工作区的其它改动。"""
    repo = _make_fake_repo(tmp_path, ("pg/中文文章.md", "pg/other.md"))
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _init_git_repo(repo)

    # 制造无关的已暂存改动 + 无关的未暂存改动
    (repo / "docs" / "pg" / "other.md").write_text("# 正在写的新稿\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "docs/pg/other.md"], check=True)
    (repo / "README.md").write_text("working tree edit\n", encoding="utf-8")

    store = LedgerStore(str(repo))
    store.claim_entry(
        "growdu",
        "pg/中文文章.md",
        media_id="mid-cn-1",
        collection_id="pg",
        series_id="L1",
        title="PG｜中文文章",
    )
    msg = format_commit_message("growdu", {"claimed": 1})
    sha = commit_ledger_files(str(repo), store.touched_paths, msg)
    assert sha

    # 1. 新提交里只有台账文件
    committed = subprocess.run(
        ["git", "-C", str(repo), "show", "--pretty=format:", "--name-only", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    committed = [line for line in committed if line.strip()]
    assert committed == ["data/wechat/drafts/growdu/pg-L1.json"]

    # 2. 无关已暂存文件仍然留在暂存区（未被顺手提交）
    staged = subprocess.run(
        ["git", "-C", str(repo), "diff", "--cached", "--name-only"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert staged == ["docs/pg/other.md"]

    # 3. 无关未暂存修改依然完好
    assert (repo / "README.md").read_text(encoding="utf-8") == "working tree edit\n"

    # 4. 拒绝提交台账目录以外的路径
    with pytest.raises(LedgerError, match="台账目录之外"):
        commit_ledger_files(str(repo), [str(repo / "README.md")], "nope")


def test_git_preflight_checks_dirty_ledger_and_behind_upstream(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(
        ["git", "init", "--bare", str(remote)], check=True, capture_output=True
    )

    repo = _make_fake_repo(tmp_path, ("pg/a.md",))
    _init_git_repo(repo)
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", str(remote)], check=True
    )
    subprocess.run(
        ["git", "-C", str(repo), "push", "-u", "origin", "master"],
        check=True,
        capture_output=True,
    )

    # 干净且与上游同步 → 通过
    assert check_git_preflight(str(repo)) == []

    # 制造未提交的台账改动 → 拦截，allow_dirty_ledger 可放行
    store = LedgerStore(str(repo))
    store.claim_entry(
        "growdu",
        "pg/a.md",
        media_id="m1",
        collection_id="pg",
        series_id="L1",
        title="A",
    )
    dirty_errs = check_git_preflight(str(repo))
    assert any("未提交改动" in e for e in dirty_errs)
    assert check_git_preflight(str(repo), allow_dirty_ledger=True) == []
    commit_ledger_files(str(repo), store.touched_paths, "chore(wechat): init")
    subprocess.run(["git", "-C", str(repo), "push"], check=True, capture_output=True)

    # 模拟另一台机器先推了一个提交 → 本地落后上游 → 拦截，skip_sync_check 可放行
    peer = tmp_path / "peer"
    subprocess.run(
        ["git", "clone", str(remote), str(peer)], check=True, capture_output=True
    )
    subprocess.run(["git", "-C", str(peer), "config", "user.name", "Peer"], check=True)
    subprocess.run(
        ["git", "-C", str(peer), "config", "user.email", "peer@example.com"], check=True
    )
    (peer / "README.md").write_text("from peer\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(peer), "add", "README.md"], check=True)
    subprocess.run(
        ["git", "-C", str(peer), "commit", "-m", "peer commit"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(peer), "push"], check=True, capture_output=True)

    behind_errs = check_git_preflight(str(repo), fetch_remote=True)
    assert any("落后上游分支 1 个提交" in e for e in behind_errs)
    assert check_git_preflight(str(repo), skip_sync_check=True) == []


def test_cli_end_to_end_claim_show_list_forget_relocate_and_auto_commit(
    tmp_path, capsys
):
    cli = _load_cli_module()
    repo = _make_fake_repo(tmp_path, ("pg/a.md", "pg/b.md"))
    # 建一个最小知识树文档索引，测系列自动解析
    docs_dir = repo / "data" / "knowledge" / "content" / "documents"
    docs_dir.mkdir(parents=True)
    (docs_dir / "pg-L1.json").write_text(
        json.dumps(
            {
                "collection_id": "pg",
                "series_id": "L1",
                "items": [
                    {
                        "source": "docs/pg/a.md",
                        "title": "文章 A",
                        "permalink": "/2026/12/14/pg/a/",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    _init_git_repo(repo)

    # claim（默认自动 commit）
    rc = cli.main(
        [
            "--repo-root",
            str(repo),
            "claim",
            "--account",
            "growdu",
            "docs/pg/a.md",
            "--media-id",
            "m-cli-1",
        ]
    )
    assert rc == 0
    assert "已自动提交台账" in capsys.readouterr().out

    # check 通过
    assert cli.main(["--repo-root", str(repo), "check"]) == 0
    capsys.readouterr()

    # show 返回 JSON
    assert (
        cli.main(["--repo-root", str(repo), "show", "--account", "growdu", "pg/a.md"])
        == 0
    )
    shown = json.loads(capsys.readouterr().out)
    assert shown["entry"]["media_id"] == "m-cli-1"
    assert shown["collection_id"] == "pg" and shown["series_id"] == "L1"

    # list --json
    assert (
        cli.main(["--repo-root", str(repo), "list", "--account", "growdu", "--json"])
        == 0
    )
    listed = json.loads(capsys.readouterr().out)
    assert len(listed) == 1 and listed[0]["source"] == "pg/a.md"

    # relocate（跨文件搬到 _standalone，同时测试提交文件删除 + 新建）
    move_file = tmp_path / "moves.json"
    move_file.write_text(
        json.dumps({"articles": {"pg/a.md": "pg/b.md"}}), encoding="utf-8"
    )
    assert (
        cli.main(["--repo-root", str(repo), "relocate", "--map", str(move_file)]) == 0
    )
    out = capsys.readouterr().out
    assert "已自动提交台账" in out
    assert not (repo / "data" / "wechat" / "drafts" / "growdu" / "pg-L1.json").exists()
    assert (
        repo / "data" / "wechat" / "drafts" / "growdu" / "_standalone.json"
    ).is_file()

    # forget（带 --no-commit 不新增提交）
    head_before = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert (
        cli.main(
            [
                "--repo-root",
                str(repo),
                "forget",
                "--account",
                "growdu",
                "pg/b.md",
                "--no-commit",
            ]
        )
        == 0
    )
    head_after = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert head_before == head_after
    assert cli.main(["--repo-root", str(repo), "check"]) == 0
    capsys.readouterr()

    # reconcile（演练不改盘，--apply 落盘并自动提交）
    store = LedgerStore(str(repo))
    store.mark_pending_add(
        "growdu",
        "pg/a.md",
        collection_id="pg",
        series_id="L1",
        title="文章 A",
        source_sha256="1" * 64,
        content_sha256="2" * 64,
        cover_sha256=None,
        generator_version="0.1.0",
    )
    snap = tmp_path / "remote.json"
    snap.write_text(
        json.dumps(
            {
                "item": [
                    {
                        "media_id": "m-reconciled",
                        "update_time": 1765692000,
                        "content": {
                            "news_item": [
                                {
                                    "title": "文章 A",
                                    "content_source_url": "https://growdu.cn/2026/12/14/pg/a/",
                                }
                            ]
                        },
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert (
        cli.main(
            [
                "--repo-root",
                str(repo),
                "reconcile",
                "--account",
                "growdu",
                "--remote-json",
                str(snap),
            ]
        )
        == 0
    )
    assert "演练" in capsys.readouterr().out
    assert store.find_entry("growdu", "pg/a.md").entry["status"] == "pending"

    assert (
        cli.main(
            [
                "--repo-root",
                str(repo),
                "reconcile",
                "--account",
                "growdu",
                "--remote-json",
                str(snap),
                "--apply",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "已自动提交台账" in out
    assert store.find_entry("growdu", "pg/a.md").entry["media_id"] == "m-reconciled"
    assert cli.main(["--repo-root", str(repo), "check"]) == 0
