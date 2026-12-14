"""微信公众号草稿台账（设计见 ``design/微信公众号草稿台账设计.md``）。

只依赖 Python 标准库，不调用任何微信网络接口。负责六件事：

1. **规范读写**：按 ``data/wechat/drafts/<账号别名>/<合集>-<系列>.json`` 存放，
   固定字段顺序、条目排序与换行，临时文件原子替换，无变化不写盘。
2. **归一化指纹**：算 ``content_sha256`` 前把 ``src="assets/..."`` 还原为来源标识——
   本地图/外链图带字节哈希（换图算变），mermaid 渲染图只带图源码指纹（重渲不算变）。
3. **判定表**：给定台账条目与远端草稿快照，决定新建、更新、重建、跳过还是阻断。
4. **写入协议与对账**：写 ``pending`` → 落盘 → 调接口 → 写 ``ok``（明确失败可回滚，
   超时交给 ``reconcile_account`` 收拾）；本机持锁防并发互踩。
5. **维护操作**：``claim``（人工认领）、``relocate``（随搬家迁键）、``forget``（归档）。
6. **Git 协作与守卫**：开跑前检查、只针对本轮台账文件的隔离 ``git commit --only``，
   以及被 ``ledger check`` 和 ``tests/test_wechat_ledger.py`` 共用的整库校验。
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import posixpath
import re
import subprocess
import tempfile
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

LEDGER_SCHEMA_VERSION = 1
DEFAULT_LEDGER_SUBDIR = os.path.join("data", "wechat", "drafts")
DEFAULT_LOCK_SUBPATH = os.path.join(".wechat-export", ".upload.lock")
STANDALONE_FILENAME = "_standalone.json"
REMOTE_EDIT_GRACE_SECONDS = 120

VALID_STATUSES = ("ok", "pending", "missing_remote", "retired")
VALID_PENDING_OPS = ("add", "update")

FILE_KEY_ORDER = ("schema_version", "account", "collection_id", "series_id", "items")
ENTRY_KEY_ORDER = (
    "status",
    "media_id",
    "title",
    "source_sha256",
    "content_sha256",
    "cover_sha256",
    "generator_version",
    "part",
    "parts",
    "created_at",
    "updated_at",
    "pending",
    "previous_media_ids",
    "retired_at",
)
PENDING_KEY_ORDER = ("op", "since")

# 公开仓库硬约束：台账里绝不能出现凭据类键名（大小写不敏感）。
FORBIDDEN_SECRET_KEYS = frozenset(
    {
        "appsecret",
        "app_secret",
        "access_token",
        "token",
        "secret",
        "appid",
        "app_id",
    }
)

_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_UTC_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_DATE_PREFIX_RE = re.compile(r"^(\d{4}/\d{2}/\d{2})/(.+)$")
_IMG_SRC_RE = re.compile(r'(<img\b[^>]*?\bsrc=)(["\'])([^"\']+)\2', re.IGNORECASE)


class LedgerError(Exception):
    """台账读写、校验或状态流转错误。"""


class LedgerLockError(LedgerError):
    """本机台账互斥锁已被另一个进程持有。"""


# --- 基础工具 ------------------------------------------------------------------


def utc_now_iso(now: datetime.datetime | None = None) -> str:
    """UTC 秒级 ISO-8601 字符串，形如 ``2026-12-14T06:00:00Z``。"""
    dt = now or datetime.datetime.now(datetime.timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    else:
        dt = dt.astimezone(datetime.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_iso(value: str | None) -> int | None:
    """把 ``YYYY-MM-DDTHH:MM:SSZ`` 解析为 Unix 秒级时间戳；格式不对返回 None。"""
    if not isinstance(value, str) or not _UTC_ISO_RE.match(value):
        return None
    try:
        dt = datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc
        )
    except ValueError:
        return None
    return int(dt.timestamp())


def normalize_docs_rel(path: str) -> str:
    """把母稿路径规范为相对 ``docs/`` 的 POSIX 路径（无 ``docs/`` 前缀）。"""
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if cleaned.startswith("docs/"):
        cleaned = cleaned[len("docs/") :]
    cleaned = posixpath.normpath(cleaned)
    if (
        cleaned in ("", ".")
        or cleaned.startswith("../")
        or cleaned == ".."
        or cleaned.startswith("/")
    ):
        raise LedgerError(f"非法母稿路径：{path!r}")
    return cleaned


def validate_account_alias(account: str) -> str:
    """校验账号别名：允许字母、数字与 ``._-``，拒绝路径穿越与空值。"""
    if not isinstance(account, str) or not _ACCOUNT_RE.match(account):
        raise LedgerError(
            f"非法账号别名 {account!r}：只能由字母、数字开头，且仅含字母、数字、._-"
        )
    return account


def ledger_filename(collection_id: str | None, series_id: str | None) -> str:
    """合集 + 系列对应的台账文件名；不在知识树上的单篇用 ``_standalone.json``。"""
    if collection_id and series_id:
        return f"{collection_id}-{series_id}.json"
    return STANDALONE_FILENAME


def file_sha256(path: str) -> str:
    """计算单个文件的 SHA-256 十六进制摘要。"""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


# --- 规范化序列化与原子写入 ----------------------------------------------------


def _dedup_ids(ids: Iterable[str], exclude: str | None = None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in ids:
        if not isinstance(raw, str) or not raw:
            continue
        if raw == exclude or raw in seen:
            continue
        seen.add(raw)
        out.append(raw)
    return out


def canonical_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """按固定字段顺序整理单条台账记录（不修改入参）。"""
    status = entry.get("status")
    media_id = entry.get("media_id")
    ordered: dict[str, Any] = {}
    for key in ENTRY_KEY_ORDER:
        if key == "pending":
            if status == "pending" or entry.get("pending") is not None:
                raw_pending = entry.get("pending")
                if isinstance(raw_pending, dict):
                    ordered["pending"] = {
                        pk: raw_pending.get(pk)
                        for pk in PENDING_KEY_ORDER
                        if pk in raw_pending
                    }
                    for extra in sorted(raw_pending):
                        if extra not in PENDING_KEY_ORDER:
                            ordered["pending"][extra] = raw_pending[extra]
                else:
                    ordered["pending"] = raw_pending
            continue
        if key == "retired_at":
            if status == "retired" or entry.get("retired_at") is not None:
                ordered["retired_at"] = entry.get("retired_at")
            continue
        if key == "previous_media_ids":
            raw_prev = entry.get("previous_media_ids")
            ordered["previous_media_ids"] = (
                _dedup_ids(raw_prev, exclude=media_id)
                if isinstance(raw_prev, list)
                else raw_prev
            )
            continue
        if key == "part":
            ordered["part"] = entry.get("part", 1)
            continue
        if key == "parts":
            ordered["parts"] = entry.get("parts", 1)
            continue
        ordered[key] = entry.get(key)
    for extra in sorted(entry):
        if extra not in ENTRY_KEY_ORDER:
            ordered[extra] = entry[extra]
    return ordered


def canonical_file_data(data: dict[str, Any]) -> dict[str, Any]:
    """按固定字段顺序与路径排序整理整份台账文件对象。"""
    raw_items = data.get("items")
    if isinstance(raw_items, dict):
        items: Any = {
            key: canonical_entry(raw_items[key])
            if isinstance(raw_items[key], dict)
            else raw_items[key]
            for key in sorted(raw_items)
        }
    else:
        items = raw_items

    ordered: dict[str, Any] = {}
    for key in FILE_KEY_ORDER:
        if key == "items":
            ordered["items"] = items
        else:
            ordered[key] = data.get(key)
    for extra in sorted(data):
        if extra not in FILE_KEY_ORDER:
            ordered[extra] = data[extra]
    return ordered


def dumps_ledger(data: dict[str, Any]) -> str:
    """台账文件的字节确定性序列化（设计 §2.4）。"""
    return json.dumps(canonical_file_data(data), indent=2, ensure_ascii=False) + "\n"


def atomic_write_text(path: str, text: str) -> bool:
    """无变化不写盘；有变化时先写同目录临时文件再原子替换。返回是否实际改写。"""
    encoded = text.encode("utf-8")
    if os.path.isfile(path):
        with open(path, "rb") as fh:
            if fh.read() == encoded:
                return False
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".ledger-", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return True


# --- 归一化内容指纹（设计 §3） --------------------------------------------------


def _asset_fields(record: Any) -> tuple[str, str, str, str]:
    """兼容 AssetRecord 对象和 manifest 里的 dict。"""
    if isinstance(record, dict):
        return (
            str(record.get("export") or ""),
            str(record.get("source") or ""),
            str(record.get("sha256") or ""),
            str(record.get("kind") or ""),
        )
    return (
        str(getattr(record, "export_rel", "") or ""),
        str(getattr(record, "source_rel", "") or ""),
        str(getattr(record, "sha256", "") or ""),
        str(getattr(record, "kind", "") or ""),
    )


def _asset_identity_token(source: str, sha256: str, kind: str) -> str:
    """资源归一标识：图表只看源码指纹（重渲不变），其它资源带字节哈希（换图算变）。"""
    if kind == "diagram":
        return f"asset:{source}"
    return f"asset:{source}#{sha256}"


def normalize_content_html(content_html: str, assets: Iterable[Any] = ()) -> str:
    """把正文 HTML 里的 ``src="assets/..."`` 替换成确定性来源标识。"""
    tokens_by_export: dict[str, list[str]] = {}
    for rec in assets:
        export_rel, source, sha, kind = _asset_fields(rec)
        if not export_rel:
            continue
        key = posixpath.normpath(export_rel.replace("\\", "/"))
        tokens_by_export.setdefault(key, []).append(
            _asset_identity_token(source, sha, kind)
        )
    if not tokens_by_export:
        return content_html

    resolved = {k: sorted(set(v))[0] for k, v in tokens_by_export.items()}

    def _replace(match: re.Match[str]) -> str:
        prefix, quote, raw_src = match.group(1), match.group(2), match.group(3)
        norm = posixpath.normpath(raw_src.strip().replace("\\", "/"))
        replacement = resolved.get(norm)
        if replacement is None:
            return match.group(0)
        return f"{prefix}{quote}{replacement}{quote}"

    return _IMG_SRC_RE.sub(_replace, content_html)


def compute_content_sha256(
    *,
    title: str,
    content_html: str,
    assets: Iterable[Any] = (),
    author: str = "",
    digest: str = "",
    content_source_url: str = "",
    cover_sha256: str | None = None,
) -> str:
    """计算归一化上传 payload 的 SHA-256 指纹（设计 §3）。"""
    payload = {
        "title": title,
        "author": author,
        "digest": digest,
        "content_source_url": content_source_url,
        "cover_sha256": cover_sha256,
        "content": normalize_content_html(content_html, assets),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# --- 远端草稿与规范原文地址比对（设计 §4） --------------------------------------


@dataclass
class RemoteDraft:
    """从微信 ``draft/batchget`` 归并出的单条草稿摘要。"""

    media_id: str
    title: str = ""
    content_source_url: str = ""
    update_time: int | None = None


def remote_drafts_from_batchget(
    payload: dict[str, Any] | list[dict[str, Any]],
) -> list[RemoteDraft]:
    """解析微信 ``draft/batchget`` 返回体或精简快照列表。"""
    drafts: list[RemoteDraft] = []
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        items = payload.get("item") or payload.get("items") or []
    else:
        raise LedgerError("远端草稿快照格式不对：需要对象或数组")

    for row in items:
        if not isinstance(row, dict):
            continue
        media_id = str(row.get("media_id") or "").strip()
        if not media_id:
            continue
        raw_time = row.get("update_time")
        update_time = int(raw_time) if isinstance(raw_time, (int, float)) else None
        content = row.get("content")
        if isinstance(content, dict) and isinstance(content.get("news_item"), list):
            news_items = content["news_item"]
            first = (
                news_items[0] if news_items and isinstance(news_items[0], dict) else {}
            )
            title = str(first.get("title") or "")
            source_url = str(first.get("content_source_url") or "")
        else:
            title = str(row.get("title") or "")
            source_url = str(row.get("content_source_url") or "")
        drafts.append(
            RemoteDraft(
                media_id=media_id,
                title=title,
                content_source_url=source_url,
                update_time=update_time,
            )
        )
    return drafts


def load_redirects(repo_root: str) -> dict[str, str]:
    """读取 ``data/redirects.json``；文件不存在时返回空映射。"""
    path = os.path.join(repo_root, "data", "redirects.json")
    if not os.path.isfile(path):
        return {}
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        return {}
    return {str(k).strip("/"): str(v).strip("/") for k, v in data.items()}


def canonical_url_slug(
    url: str,
    redirects: dict[str, str] | None = None,
    site_root: str = "/",
) -> str:
    """把原文 URL 归一化为无日期前缀的规范 slug，并沿 ``redirects.json`` 追到现行地址。"""
    if not isinstance(url, str) or not url.strip():
        return ""
    parsed = urllib.parse.urlsplit(url.strip())
    path = urllib.parse.unquote(parsed.path).strip("/")
    if not path:
        return ""
    if path.endswith("/index.html"):
        path = path[: -len("/index.html")]
    elif path == "index.html":
        return ""

    root_prefix = (site_root or "/").strip("/")
    if root_prefix:
        if path == root_prefix:
            return ""
        if path.startswith(root_prefix + "/"):
            path = path[len(root_prefix) + 1 :]

    redir = redirects or {}
    current = path
    visited: set[str] = set()
    for _ in range(16):
        if current in visited:
            break
        visited.add(current)
        if current in redir:
            current = redir[current].strip("/")
            continue
        matched = _DATE_PREFIX_RE.match(current)
        if matched:
            undated = matched.group(2)
            if undated in redir:
                current = redir[undated].strip("/")
                continue
            return undated
        return current
    matched = _DATE_PREFIX_RE.match(current)
    return matched.group(2) if matched else current


def find_matching_remote_drafts(
    remote_drafts: Sequence[RemoteDraft],
    *,
    content_source_url: str = "",
    title: str = "",
    redirects: dict[str, str] | None = None,
    site_root: str = "/",
) -> list[RemoteDraft]:
    """在远端草稿列表里找出指向同一篇文章的草稿。

    优先按规范化后的 ``content_source_url`` 精确比对；只有单篇没有站点地址时才
    退回对「同样没有地址且标题完全一致」的草稿做弱匹配。
    """
    target_slug = canonical_url_slug(
        content_source_url, redirects=redirects, site_root=site_root
    )
    if target_slug:
        return [
            draft
            for draft in remote_drafts
            if canonical_url_slug(
                draft.content_source_url, redirects=redirects, site_root=site_root
            )
            == target_slug
        ]
    if title:
        return [
            draft
            for draft in remote_drafts
            if not draft.content_source_url.strip() and draft.title == title
        ]
    return []


# --- 判定表（设计 §4） ---------------------------------------------------------


def is_remote_edited(
    remote_update_time: int | None,
    ledger_updated_at: str | None,
    grace_seconds: int = REMOTE_EDIT_GRACE_SECONDS,
) -> bool:
    """草稿箱的 ``update_time`` 比台账 ``updated_at`` 晚超过宽限秒数，视为后台人工改过。"""
    if remote_update_time is None:
        return False
    ledger_ts = parse_utc_iso(ledger_updated_at)
    if ledger_ts is None:
        return False
    return int(remote_update_time) > ledger_ts + grace_seconds


@dataclass
class Decision:
    """单篇文章按 §4 判定表得出的动作与原因。"""

    action: str
    reason: str
    media_id: str | None = None
    remote_drafts: list[RemoteDraft] = field(default_factory=list)


def decide_action(
    entry: dict[str, Any] | None,
    content_sha256: str,
    remote_by_id: dict[str, RemoteDraft],
    remote_matches: Sequence[RemoteDraft] = (),
    *,
    update_existing: bool = False,
    overwrite_remote_edits: bool = False,
    grace_seconds: int = REMOTE_EDIT_GRACE_SECONDS,
) -> Decision:
    """纯函数判定表：台账条目 × 草稿箱现状 → 动作（覆盖设计 §4 全部行）。"""
    matches = list(remote_matches)

    if entry is None:
        if matches:
            return Decision(
                action="blocked_orphan",
                reason="台账无记录，但草稿箱里已有指向同一原文的草稿；先认领进台账，不重复新建",
                media_id=matches[0].media_id,
                remote_drafts=matches,
            )
        return Decision(action="add", reason="新文章，台账与草稿箱均无记录")

    status = entry.get("status")
    mid = entry.get("media_id")

    if status == "pending":
        return Decision(
            action="blocked_pending",
            reason="上一轮操作处于 pending 未决状态，先执行 reconcile 对账",
            media_id=mid,
            remote_drafts=matches,
        )

    if status == "retired":
        return Decision(
            action="blocked_retired",
            reason="台账已归档（retired），若母稿重新启用需人工确认后再建",
            media_id=mid,
        )

    if status == "missing_remote":
        if matches:
            return Decision(
                action="blocked_orphan",
                reason="台账记为远端已删，但草稿箱里找到指向同一原文的草稿；先认领，不新建",
                media_id=matches[0].media_id,
                remote_drafts=matches,
            )
        return Decision(action="recreate", reason="上次对账时远端已删，按新文章重建")

    if status != "ok":
        raise LedgerError(f"未知台账状态：{status!r}")

    remote = remote_by_id.get(mid) if isinstance(mid, str) else None
    if remote is None:
        if matches:
            return Decision(
                action="blocked_orphan",
                reason=f"原 media_id({mid}) 已不在草稿箱，但找到同原文的其它草稿；先认领再继续",
                media_id=matches[0].media_id,
                remote_drafts=matches,
            )
        return Decision(
            action="recreate",
            reason=f"远端草稿 {mid} 已不在草稿箱，将新建并把旧 media_id 收入 previous_media_ids",
            media_id=mid,
        )

    remote_edited = is_remote_edited(
        remote.update_time, entry.get("updated_at"), grace_seconds=grace_seconds
    )
    same_content = entry.get("content_sha256") == content_sha256

    if same_content:
        if remote_edited:
            return Decision(
                action="warn_remote_edited",
                reason="本地内容未变，但草稿箱里的版本在后台被人工修改过；跳过并告警",
                media_id=mid,
            )
        return Decision(
            action="skip", reason="内容指纹未变且远端同步，跳过", media_id=mid
        )

    if not update_existing:
        return Decision(
            action="blocked_update_requires_flag",
            reason="内容已变化，默认拒绝覆盖既有草稿；加 --update-existing 才更新",
            media_id=mid,
        )
    if remote_edited and not overwrite_remote_edits:
        return Decision(
            action="blocked_remote_edited",
            reason="内容已变化且草稿箱里的版本在后台被人工改过；再加 --overwrite-remote-edits 才覆盖",
            media_id=mid,
        )
    return Decision(
        action="update",
        reason="内容已变化，将就地更新既有草稿",
        media_id=mid,
    )


# --- 本机互斥锁（设计 §5.3） ----------------------------------------------------


class LedgerLock:
    """本机非阻塞文件锁，防止同一台机器同时跑两个写台账进程互相踩账本。"""

    def __init__(self, lock_path: str):
        self.lock_path = lock_path
        self._fh: Any = None

    def acquire(self) -> None:
        parent = os.path.dirname(os.path.abspath(self.lock_path))
        os.makedirs(parent, exist_ok=True)
        fh = open(self.lock_path, "a+", encoding="utf-8")
        if fcntl is not None:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                fh.close()
                raise LedgerLockError(
                    f"台账锁 {self.lock_path} 正被另一个上传/台账进程持有"
                ) from exc
        fh.seek(0)
        fh.truncate()
        fh.write(f"pid={os.getpid()} since={utc_now_iso()}\n")
        fh.flush()
        self._fh = fh

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        finally:
            self._fh.close()
            self._fh = None

    def __enter__(self) -> LedgerLock:
        self.acquire()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.release()


# --- 台账存储与写入协议（设计 §2 / §5） ----------------------------------------


@dataclass
class EntryLocation:
    """某篇母稿在台账里的定位结果。"""

    account: str
    docs_rel: str
    file_path: str
    collection_id: str | None
    series_id: str | None
    entry: dict[str, Any]


class LedgerStore:
    """面向 ``data/wechat/drafts/`` 的读写与写入协议封装。"""

    def __init__(self, repo_root: str, ledger_dir: str | None = None):
        self.repo_root = os.path.abspath(repo_root)
        self.ledger_dir = (
            os.path.abspath(ledger_dir)
            if ledger_dir
            else os.path.join(self.repo_root, DEFAULT_LEDGER_SUBDIR)
        )
        self._touched_paths: list[str] = []

    @property
    def touched_paths(self) -> list[str]:
        """本实例生命周期内实际改动（写/删）过的台账文件路径（去重保序）。"""
        return list(dict.fromkeys(self._touched_paths))

    def clear_touched(self) -> None:
        self._touched_paths.clear()

    def account_dir(self, account: str) -> str:
        validate_account_alias(account)
        return os.path.join(self.ledger_dir, account)

    def file_path(
        self, account: str, collection_id: str | None, series_id: str | None
    ) -> str:
        return os.path.join(
            self.account_dir(account), ledger_filename(collection_id, series_id)
        )

    def list_accounts(self) -> list[str]:
        if not os.path.isdir(self.ledger_dir):
            return []
        return sorted(
            name
            for name in os.listdir(self.ledger_dir)
            if os.path.isdir(os.path.join(self.ledger_dir, name))
            and not name.startswith(".")
        )

    def load_file(self, path: str) -> dict[str, Any]:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise LedgerError(f"台账文件不是 JSON 对象：{path}")
        return data

    def save_file(self, path: str, data: dict[str, Any]) -> bool:
        items = data.get("items") or {}
        if not items:
            if os.path.isfile(path):
                os.unlink(path)
                self._touched_paths.append(path)
                return True
            return False
        changed = atomic_write_text(path, dumps_ledger(data))
        if changed:
            self._touched_paths.append(path)
        return changed

    def _load_or_init(
        self, account: str, collection_id: str | None, series_id: str | None
    ) -> tuple[str, dict[str, Any]]:
        path = self.file_path(account, collection_id, series_id)
        if os.path.isfile(path):
            return path, self.load_file(path)
        return path, {
            "schema_version": LEDGER_SCHEMA_VERSION,
            "account": account,
            "collection_id": collection_id if (collection_id and series_id) else None,
            "series_id": series_id if (collection_id and series_id) else None,
            "items": {},
        }

    def iter_account_files(self, account: str) -> list[str]:
        acc_dir = self.account_dir(account)
        if not os.path.isdir(acc_dir):
            return []
        return sorted(
            os.path.join(acc_dir, name)
            for name in os.listdir(acc_dir)
            if name.endswith(".json") and os.path.isfile(os.path.join(acc_dir, name))
        )

    def iter_entries(self, account: str | None = None) -> list[EntryLocation]:
        accounts = (
            [validate_account_alias(account)] if account else self.list_accounts()
        )
        found: list[EntryLocation] = []
        for acc in accounts:
            for path in self.iter_account_files(acc):
                data = self.load_file(path)
                cid = data.get("collection_id")
                sid = data.get("series_id")
                items = data.get("items") or {}
                for docs_rel in sorted(items):
                    found.append(
                        EntryLocation(
                            account=acc,
                            docs_rel=docs_rel,
                            file_path=path,
                            collection_id=cid,
                            series_id=sid,
                            entry=items[docs_rel],
                        )
                    )
        return found

    def find_entry(self, account: str, docs_rel: str) -> EntryLocation | None:
        norm = normalize_docs_rel(docs_rel)
        for loc in self.iter_entries(account):
            if loc.docs_rel == norm:
                return loc
        return None

    def all_media_ids(self, account: str) -> dict[str, str]:
        """该账号下每个已登记的 media_id（含历史 previous_media_ids）→ 所属母稿路径。"""
        owners: dict[str, str] = {}
        for loc in self.iter_entries(account):
            mid = loc.entry.get("media_id")
            if isinstance(mid, str) and mid:
                owners[mid] = loc.docs_rel
            for old in loc.entry.get("previous_media_ids") or ():
                if isinstance(old, str) and old:
                    owners[old] = loc.docs_rel
        return owners

    # --- 写入协议（设计 §5.1） ---

    def mark_pending_add(
        self,
        account: str,
        docs_rel: str,
        *,
        collection_id: str | None,
        series_id: str | None,
        title: str,
        source_sha256: str,
        content_sha256: str,
        cover_sha256: str | None,
        generator_version: str,
        previous_media_ids: Iterable[str] = (),
        now: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        """调用 ``draft/add`` 前落盘 ``status=pending, op=add``。"""
        norm = normalize_docs_rel(docs_rel)
        ts = utc_now_iso(now)
        path, data = self._load_or_init(account, collection_id, series_id)
        existing = data["items"].get(norm)
        prev_ids = list(previous_media_ids)
        if isinstance(existing, dict):
            prev_ids = list(existing.get("previous_media_ids") or []) + prev_ids
            if existing.get("media_id"):
                prev_ids.append(existing["media_id"])
        entry = canonical_entry(
            {
                "status": "pending",
                "media_id": None,
                "title": title,
                "source_sha256": source_sha256,
                "content_sha256": content_sha256,
                "cover_sha256": cover_sha256,
                "generator_version": generator_version,
                "part": 1,
                "parts": 1,
                "created_at": ts,
                "updated_at": ts,
                "pending": {"op": "add", "since": ts},
                "previous_media_ids": _dedup_ids(prev_ids),
            }
        )
        data["items"][norm] = entry
        self.save_file(path, data)
        return entry

    def mark_pending_update(
        self,
        account: str,
        docs_rel: str,
        *,
        collection_id: str | None,
        series_id: str | None,
        now: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        """调用 ``draft/update`` 前落盘 ``status=pending, op=update``（保留原 media_id）。"""
        norm = normalize_docs_rel(docs_rel)
        path, data = self._load_or_init(account, collection_id, series_id)
        existing = data["items"].get(norm)
        if not isinstance(existing, dict) or not existing.get("media_id"):
            raise LedgerError(
                f"无法标记 pending(update)：台账里没有 {norm} 的有效 media_id"
            )
        ts = utc_now_iso(now)
        updated = dict(existing)
        updated["status"] = "pending"
        updated["pending"] = {"op": "update", "since": ts}
        updated.pop("retired_at", None)
        entry = canonical_entry(updated)
        data["items"][norm] = entry
        self.save_file(path, data)
        return entry

    def complete_entry(
        self,
        account: str,
        docs_rel: str,
        *,
        collection_id: str | None,
        series_id: str | None,
        media_id: str,
        title: str,
        source_sha256: str,
        content_sha256: str,
        cover_sha256: str | None,
        generator_version: str,
        now: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        """远端写成功后落盘 ``status=ok``，补齐 ``media_id`` 并清掉 ``pending``。"""
        if not isinstance(media_id, str) or not media_id.strip():
            raise LedgerError("media_id 不能为空")
        norm = normalize_docs_rel(docs_rel)
        ts = utc_now_iso(now)
        path, data = self._load_or_init(account, collection_id, series_id)
        existing = (
            data["items"].get(norm) if isinstance(data.get("items"), dict) else None
        )
        prev_ids = (
            list(existing.get("previous_media_ids") or [])
            if isinstance(existing, dict)
            else []
        )
        created_at = ts
        if (
            isinstance(existing, dict)
            and existing.get("media_id") == media_id
            and existing.get("created_at")
        ):
            created_at = existing["created_at"]
        entry = canonical_entry(
            {
                "status": "ok",
                "media_id": media_id,
                "title": title,
                "source_sha256": source_sha256,
                "content_sha256": content_sha256,
                "cover_sha256": cover_sha256,
                "generator_version": generator_version,
                "part": 1,
                "parts": 1,
                "created_at": created_at,
                "updated_at": ts,
                "previous_media_ids": _dedup_ids(prev_ids, exclude=media_id),
            }
        )
        data["items"][norm] = entry
        self.save_file(path, data)
        return entry

    def complete_parts_entry(
        self,
        account: str,
        docs_rel: str,
        *,
        collection_id: str | None,
        series_id: str | None,
        media_ids: list[str],
        titles: list[str],
        source_sha256: str,
        content_sha256s: list[str],
        cover_sha256: str | None,
        generator_version: str,
        previous_media_ids: Iterable[str] = (),
        now: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        """超长文分篇写成功后落盘：单条记录，``part_drafts`` 数组登记每分篇明细。

        ``media_id``/``title``/``content_sha256`` 取首分篇（判定主键不变），
        ``part``/``parts`` 记录分篇计数，``part_drafts`` 是每分篇的
        ``{media_id, title, content_sha256}``。
        """
        if not media_ids or any(
            not isinstance(m, str) or not m.strip() for m in media_ids
        ):
            raise LedgerError("分篇 media_ids 不能为空")
        if len(media_ids) != len(titles) or len(media_ids) != len(content_sha256s):
            raise LedgerError("分篇 media_ids/titles/content_sha256s 数量不一致")
        norm = normalize_docs_rel(docs_rel)
        ts = utc_now_iso(now)
        path, data = self._load_or_init(account, collection_id, series_id)
        existing = (
            data["items"].get(norm) if isinstance(data.get("items"), dict) else None
        )
        prev_ids = (
            list(existing.get("previous_media_ids") or [])
            if isinstance(existing, dict)
            else []
        ) + list(previous_media_ids)
        created_at = ts
        if (
            isinstance(existing, dict)
            and existing.get("media_id") == media_ids[0]
            and existing.get("created_at")
        ):
            created_at = existing["created_at"]
        entry = canonical_entry(
            {
                "status": "ok",
                "media_id": media_ids[0],
                "title": titles[0] if titles else "",
                "source_sha256": source_sha256,
                "content_sha256": content_sha256s[0],
                "cover_sha256": cover_sha256,
                "generator_version": generator_version,
                "part": 1,
                "parts": len(media_ids),
                "created_at": created_at,
                "updated_at": ts,
                "previous_media_ids": _dedup_ids(prev_ids, exclude=media_ids[0]),
                "part_drafts": [
                    {
                        "media_id": mid,
                        "title": title,
                        "content_sha256": sha,
                    }
                    for mid, title, sha in zip(media_ids, titles, content_sha256s)
                ],
            }
        )
        data["items"][norm] = entry
        self.save_file(path, data)
        return entry

    def rollback_pending(
        self,
        account: str,
        docs_rel: str,
        *,
        collection_id: str | None,
        series_id: str | None,
        previous_entry: dict[str, Any] | None = None,
    ) -> None:
        """接口**明确拒绝**（确认远端未写入）时回滚该条 ``pending``。

        超时或网络中断绝不能调这里：结果未知必须保留 ``pending`` 交给对账。
        """
        norm = normalize_docs_rel(docs_rel)
        path, data = self._load_or_init(account, collection_id, series_id)
        if previous_entry is None:
            data["items"].pop(norm, None)
        else:
            data["items"][norm] = canonical_entry(previous_entry)
        self.save_file(path, data)

    # --- 维护操作：claim / forget ---

    def claim_entry(
        self,
        account: str,
        docs_rel: str,
        *,
        media_id: str,
        collection_id: str | None,
        series_id: str | None,
        title: str,
        source_sha256: str | None = None,
        generator_version: str = "0.1.0",
        now: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        """人工认领一条草稿箱里已有的草稿（``content_sha256`` 置 null，下次按更新同步）。"""
        if not media_id.strip():
            raise LedgerError("media_id 不能为空")
        norm = normalize_docs_rel(docs_rel)
        owners = self.all_media_ids(account)
        owner = owners.get(media_id)
        if owner is not None and owner != norm:
            raise LedgerError(
                f"media_id {media_id!r} 已被 {owner} 占用，不能再认领给 {norm}"
            )

        # 若母稿曾记在别的文件里（如从 _standalone 归入系列），先把旧位置挪走
        old_loc = self.find_entry(account, norm)
        prev_ids: list[str] = []
        if old_loc is not None:
            prev_ids = list(old_loc.entry.get("previous_media_ids") or [])
            old_mid = old_loc.entry.get("media_id")
            if old_mid and old_mid != media_id:
                prev_ids.append(old_mid)
            target_path = self.file_path(account, collection_id, series_id)
            if old_loc.file_path != target_path:
                old_data = self.load_file(old_loc.file_path)
                old_data["items"].pop(norm, None)
                self.save_file(old_loc.file_path, old_data)

        if source_sha256 is None:
            abs_doc = os.path.join(self.repo_root, "docs", norm)
            if not os.path.isfile(abs_doc):
                raise LedgerError(f"母稿文件不存在：docs/{norm}")
            source_sha256 = file_sha256(abs_doc)

        ts = utc_now_iso(now)
        path, data = self._load_or_init(account, collection_id, series_id)
        entry = canonical_entry(
            {
                "status": "ok",
                "media_id": media_id,
                "title": title,
                "source_sha256": source_sha256,
                "content_sha256": None,
                "cover_sha256": None,
                "generator_version": generator_version,
                "part": 1,
                "parts": 1,
                "created_at": ts,
                "updated_at": ts,
                "previous_media_ids": _dedup_ids(prev_ids, exclude=media_id),
            }
        )
        data["items"][norm] = entry
        self.save_file(path, data)
        return entry

    def forget_entry(
        self,
        account: str,
        docs_rel: str,
        *,
        now: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        """母稿删除后将台账条目归档为 ``retired``，保留历史。"""
        norm = normalize_docs_rel(docs_rel)
        loc = self.find_entry(account, norm)
        if loc is None:
            raise LedgerError(f"账号 {account} 的台账里找不到 {norm}")
        data = self.load_file(loc.file_path)
        updated = dict(loc.entry)
        updated["status"] = "retired"
        updated["retired_at"] = utc_now_iso(now)
        updated.pop("pending", None)
        entry = canonical_entry(updated)
        data["items"][norm] = entry
        self.save_file(loc.file_path, data)
        return entry


# --- 对账（设计 §5.2） ---------------------------------------------------------


@dataclass
class ReconcileReport:
    """一次对账的发现与处理摘要。"""

    claimed_pending: list[tuple[str, str]] = field(default_factory=list)
    cleared_pending: list[str] = field(default_factory=list)
    duplicate_pending: list[tuple[str, str, list[str]]] = field(default_factory=list)
    reset_pending_update: list[tuple[str, str]] = field(default_factory=list)
    marked_missing: list[tuple[str, str]] = field(default_factory=list)
    orphans: list[tuple[RemoteDraft, str | None]] = field(default_factory=list)

    @property
    def has_changes(self) -> bool:
        return bool(
            self.claimed_pending
            or self.cleared_pending
            or self.duplicate_pending
            or self.reset_pending_update
            or self.marked_missing
        )


def reconcile_account(
    store: LedgerStore,
    account: str,
    remote_drafts: Sequence[RemoteDraft],
    *,
    doc_urls_by_rel: dict[str, str] | None = None,
    doc_titles_by_rel: dict[str, str] | None = None,
    redirects: dict[str, str] | None = None,
    site_root: str = "/",
    apply: bool = False,
    now: datetime.datetime | None = None,
) -> ReconcileReport:
    """按远端草稿箱快照对账：收拾 ``pending``、标记远端已删、报告孤儿。

    默认只出报告（``apply=False``）；``apply=True`` 才改写台账文件。绝不删除远端草稿。
    """
    validate_account_alias(account)
    report = ReconcileReport()
    remote_by_id = {d.media_id: d for d in remote_drafts}
    urls = doc_urls_by_rel or {}
    titles = doc_titles_by_rel or {}
    redir = redirects if redirects is not None else load_redirects(store.repo_root)
    ts = utc_now_iso(now)

    # 预先建 slug → docs_rel 索引，方便给孤儿指出可能对应的母稿
    rel_by_slug: dict[str, str] = {}
    for rel, url in urls.items():
        slug = canonical_url_slug(url, redirects=redir, site_root=site_root)
        if slug:
            rel_by_slug[slug] = rel

    known_ids: set[str] = set()
    # 先收集所有非 pending(add) 条目已占用的 media_id，避免单篇弱匹配误认领别的文章的草稿
    owned_by_other: dict[str, str] = {}
    for loc in store.iter_entries(account):
        mid = loc.entry.get("media_id")
        if isinstance(mid, str) and mid:
            owned_by_other[mid] = loc.docs_rel
        for old in loc.entry.get("previous_media_ids") or ():
            if isinstance(old, str) and old:
                owned_by_other[old] = loc.docs_rel

    for path in store.iter_account_files(account):
        data = store.load_file(path)
        items = dict(data.get("items") or {})
        file_dirty = False

        for docs_rel in sorted(items):
            entry = dict(items[docs_rel])
            status = entry.get("status")
            mid = entry.get("media_id")

            if status == "pending":
                pending = entry.get("pending") or {}
                op = pending.get("op")
                if op == "add":
                    raw_matches = find_matching_remote_drafts(
                        remote_drafts,
                        content_source_url=urls.get(docs_rel, ""),
                        title=titles.get(docs_rel) or str(entry.get("title") or ""),
                        redirects=redir,
                        site_root=site_root,
                    )
                    matches = [
                        d
                        for d in raw_matches
                        if owned_by_other.get(d.media_id) in (None, docs_rel)
                    ]
                    if not matches:
                        report.cleared_pending.append(docs_rel)
                        items.pop(docs_rel, None)
                        file_dirty = True
                        continue
                    if len(matches) == 1:
                        picked = matches[0]
                        entry["status"] = "ok"
                        entry["media_id"] = picked.media_id
                        entry.pop("pending", None)
                        entry["created_at"] = entry.get("created_at") or ts
                        entry["updated_at"] = ts
                        items[docs_rel] = canonical_entry(entry)
                        report.claimed_pending.append((docs_rel, picked.media_id))
                        file_dirty = True
                    else:
                        ordered = sorted(
                            matches,
                            key=lambda d: (d.update_time or 0, d.media_id),
                        )
                        picked = ordered[-1]
                        extras = [d.media_id for d in ordered[:-1]]
                        prev = list(entry.get("previous_media_ids") or []) + extras
                        entry["status"] = "ok"
                        entry["media_id"] = picked.media_id
                        entry.pop("pending", None)
                        entry["created_at"] = entry.get("created_at") or ts
                        entry["updated_at"] = ts
                        entry["previous_media_ids"] = _dedup_ids(
                            prev, exclude=picked.media_id
                        )
                        items[docs_rel] = canonical_entry(entry)
                        report.duplicate_pending.append(
                            (docs_rel, picked.media_id, extras)
                        )
                        file_dirty = True
                elif op == "update":
                    if isinstance(mid, str) and mid in remote_by_id:
                        entry["status"] = "ok"
                        entry.pop("pending", None)
                        # 不知道那次更新是否落地：清空 content_sha256，让下次安全重传
                        entry["content_sha256"] = None
                        items[docs_rel] = canonical_entry(entry)
                        report.reset_pending_update.append((docs_rel, mid))
                        file_dirty = True
                    else:
                        prev = list(entry.get("previous_media_ids") or [])
                        if isinstance(mid, str) and mid:
                            prev.append(mid)
                        entry["status"] = "missing_remote"
                        entry["media_id"] = None
                        entry.pop("pending", None)
                        entry["previous_media_ids"] = _dedup_ids(prev)
                        items[docs_rel] = canonical_entry(entry)
                        report.marked_missing.append((docs_rel, str(mid or "")))
                        file_dirty = True

            elif status == "ok":
                if not isinstance(mid, str) or mid not in remote_by_id:
                    prev = list(entry.get("previous_media_ids") or [])
                    if isinstance(mid, str) and mid:
                        prev.append(mid)
                    entry["status"] = "missing_remote"
                    entry["media_id"] = None
                    entry["previous_media_ids"] = _dedup_ids(prev)
                    items[docs_rel] = canonical_entry(entry)
                    report.marked_missing.append((docs_rel, str(mid or "")))
                    file_dirty = True

            final_entry = items.get(docs_rel)
            if isinstance(final_entry, dict):
                fmid = final_entry.get("media_id")
                if isinstance(fmid, str) and fmid:
                    known_ids.add(fmid)
                for old in final_entry.get("previous_media_ids") or ():
                    if isinstance(old, str) and old:
                        known_ids.add(old)

        if file_dirty and apply:
            data["items"] = items
            store.save_file(path, data)

    for draft in remote_drafts:
        if draft.media_id in known_ids:
            continue
        slug = canonical_url_slug(
            draft.content_source_url, redirects=redir, site_root=site_root
        )
        candidate = rel_by_slug.get(slug) if slug else None
        report.orphans.append((draft, candidate))

    return report


# --- 搬家迁键（设计 §6.4） -----------------------------------------------------


def load_move_map(map_path: str) -> dict[str, str]:
    """读取搬家对照表，兼容 ``{"articles": {old: new}}`` 与扁平 ``{old: new}``。"""
    with open(map_path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict):
        raise LedgerError(f"对照表不是 JSON 对象：{map_path}")
    mapping = raw.get("articles") if isinstance(raw.get("articles"), dict) else raw
    result: dict[str, str] = {}
    for old_path, new_path in mapping.items():
        if not isinstance(old_path, str) or not isinstance(new_path, str):
            continue
        result[normalize_docs_rel(old_path)] = normalize_docs_rel(new_path)
    return result


def relocate_entries(
    store: LedgerStore,
    move_map: dict[str, str],
    *,
    series_lookup: Callable[[str], tuple[str | None, str | None]] | None = None,
    account: str | None = None,
) -> list[tuple[str, str, str]]:
    """按搬家对照表把台账条目迁到新键与新系列文件下。返回 ``[(account, old, new)]``。"""
    normalized_map = {
        normalize_docs_rel(k): normalize_docs_rel(v) for k, v in move_map.items()
    }
    accounts = [validate_account_alias(account)] if account else store.list_accounts()
    moved: list[tuple[str, str, str]] = []

    for acc in accounts:
        # 先把账号下所有文件读进内存，避免搬到同一路径或跨文件时互相覆盖
        files_data: dict[str, dict[str, Any]] = {}
        existing_keys: dict[str, str] = {}
        for path in store.iter_account_files(acc):
            data = store.load_file(path)
            files_data[path] = data
            for key in data.get("items") or {}:
                existing_keys[key] = path

        pending_moves: list[tuple[str, str, str, dict[str, Any]]] = []
        for old_rel, src_path in sorted(existing_keys.items()):
            new_rel = normalized_map.get(old_rel)
            if not new_rel or new_rel == old_rel:
                continue
            if new_rel in existing_keys and new_rel not in normalized_map:
                raise LedgerError(
                    f"账号 {acc} 搬家冲突：目标键 {new_rel} 已存在于台账中"
                )
            entry = files_data[src_path]["items"].pop(old_rel)
            pending_moves.append((old_rel, new_rel, src_path, entry))

        for old_rel, new_rel, src_path, entry in pending_moves:
            if series_lookup is not None:
                cid, sid = series_lookup(new_rel)
            else:
                src_data = files_data[src_path]
                cid, sid = src_data.get("collection_id"), src_data.get("series_id")
            dst_path = store.file_path(acc, cid, sid)
            if dst_path not in files_data:
                files_data[dst_path] = {
                    "schema_version": LEDGER_SCHEMA_VERSION,
                    "account": acc,
                    "collection_id": cid if (cid and sid) else None,
                    "series_id": sid if (cid and sid) else None,
                    "items": {},
                }
            if new_rel in files_data[dst_path]["items"]:
                raise LedgerError(
                    f"账号 {acc} 搬家冲突：多个旧条目映射到同一个新路径 {new_rel}"
                )
            files_data[dst_path]["items"][new_rel] = canonical_entry(entry)
            moved.append((acc, old_rel, new_rel))

        for path, data in sorted(files_data.items()):
            store.save_file(path, data)

    return moved


# --- 整库守卫校验（设计 §9） ---------------------------------------------------


def _scan_secret_keys(obj: Any, prefix: str, errors: list[str]) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            low = str(key).lower()
            if low in FORBIDDEN_SECRET_KEYS or "secret" in low or "access_token" in low:
                errors.append(f"{prefix}: 禁止出现凭据类键名 {key!r}")
            _scan_secret_keys(value, f"{prefix}.{key}", errors)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _scan_secret_keys(item, f"{prefix}[{idx}]", errors)


def validate_ledger_dir(repo_root: str, ledger_dir: str | None = None) -> list[str]:
    """校验整个台账目录，返回所有违规信息（空列表即通过）。

    被 ``tools/wechat-ledger.py check`` 和 ``tests/test_wechat_ledger.py`` 共用。
    台账目录尚不存在时视为通过。
    """
    root = os.path.abspath(repo_root)
    base = (
        os.path.abspath(ledger_dir)
        if ledger_dir
        else os.path.join(root, DEFAULT_LEDGER_SUBDIR)
    )
    if not os.path.exists(base):
        return []
    if not os.path.isdir(base):
        return [f"{base}: 不是目录"]

    errors: list[str] = []

    for acc_name in sorted(os.listdir(base)):
        if acc_name.startswith("."):
            continue
        acc_path = os.path.join(base, acc_name)
        if not os.path.isdir(acc_path):
            errors.append(f"{acc_name}: 顶层只允许账号别名子目录，不允许直接放文件")
            continue
        if not _ACCOUNT_RE.match(acc_name):
            errors.append(f"{acc_name}: 非法账号别名目录名")
            continue

        seen_docs: dict[str, str] = {}
        seen_media_ids: dict[str, str] = {}
        seen_prev_ids: dict[str, str] = {}
        account_entries: list[tuple[str, str, dict[str, Any]]] = []

        for fname in sorted(os.listdir(acc_path)):
            if fname.startswith("."):
                continue
            fpath = os.path.join(acc_path, fname)
            rel_label = f"{acc_name}/{fname}"
            if not os.path.isfile(fpath) or not fname.endswith(".json"):
                errors.append(f"{rel_label}: 账号目录下只允许 .json 台账文件")
                continue

            try:
                with open(fpath, "r", encoding="utf-8") as fh:
                    raw_text = fh.read()
                data = json.loads(raw_text)
            except (OSError, json.JSONDecodeError) as exc:
                errors.append(f"{rel_label}: JSON 解析失败（{exc}）")
                continue

            if not isinstance(data, dict):
                errors.append(f"{rel_label}: 顶层必须是 JSON 对象")
                continue

            _scan_secret_keys(data, rel_label, errors)

            if data.get("schema_version") != LEDGER_SCHEMA_VERSION:
                errors.append(
                    f"{rel_label}: schema_version 必须是 {LEDGER_SCHEMA_VERSION}"
                )
            if data.get("account") != acc_name:
                errors.append(
                    f"{rel_label}: account({data.get('account')!r}) 与目录名 {acc_name!r} 不一致"
                )

            cid = data.get("collection_id")
            sid = data.get("series_id")
            expected_name = ledger_filename(cid, sid)
            if fname != expected_name:
                errors.append(
                    f"{rel_label}: 文件名与 collection_id/series_id 不一致，应为 {expected_name}"
                )
            if (cid is None) != (sid is None):
                errors.append(
                    f"{rel_label}: collection_id 与 series_id 必须同为字符串或同为 null"
                )

            items = data.get("items")
            if not isinstance(items, dict):
                errors.append(f"{rel_label}: items 必须是对象")
                continue
            if not items:
                errors.append(f"{rel_label}: 不允许保留空台账文件")

            for docs_rel, entry in items.items():
                eprefix = f"{rel_label}[{docs_rel}]"
                try:
                    norm = normalize_docs_rel(docs_rel)
                except LedgerError as exc:
                    errors.append(f"{eprefix}: {exc}")
                    norm = docs_rel
                else:
                    if norm != docs_rel:
                        errors.append(
                            f"{eprefix}: 键未规范化，应写为 {norm!r}（不含 docs/ 前缀）"
                        )

                if docs_rel in seen_docs:
                    errors.append(
                        f"{eprefix}: 同一母稿同时出现在 {seen_docs[docs_rel]} 与 {rel_label}"
                    )
                else:
                    seen_docs[docs_rel] = rel_label

                if not isinstance(entry, dict):
                    errors.append(f"{eprefix}: 条目必须是对象")
                    continue

                account_entries.append((eprefix, docs_rel, entry))
                status = entry.get("status")
                if status not in VALID_STATUSES:
                    errors.append(f"{eprefix}: 非法 status {status!r}")
                else:
                    if status != "retired":
                        abs_doc = os.path.join(root, "docs", norm)
                        if not os.path.isfile(abs_doc):
                            errors.append(
                                f"{eprefix}: 母稿 docs/{norm} 不存在（搬家后需跑 relocate，删稿后需跑 forget）"
                            )

                mid = entry.get("media_id")
                pending = entry.get("pending")
                retired_at = entry.get("retired_at")

                if status == "ok":
                    if not isinstance(mid, str) or not mid:
                        errors.append(
                            f"{eprefix}: status=ok 时 media_id 必须是非空字符串"
                        )
                    if parse_utc_iso(entry.get("updated_at")) is None:
                        errors.append(
                            f"{eprefix}: status=ok 时 updated_at 必须是 UTC ISO 时间"
                        )
                    if "pending" in entry:
                        errors.append(f"{eprefix}: status=ok 时不能带 pending 字段")
                    if "retired_at" in entry:
                        errors.append(f"{eprefix}: status=ok 时不能带 retired_at 字段")
                elif status == "pending":
                    if not isinstance(pending, dict):
                        errors.append(
                            f"{eprefix}: status=pending 时必须带 pending 对象"
                        )
                    else:
                        op = pending.get("op")
                        if op not in VALID_PENDING_OPS:
                            errors.append(f"{eprefix}: pending.op 非法 {op!r}")
                        if parse_utc_iso(pending.get("since")) is None:
                            errors.append(
                                f"{eprefix}: pending.since 必须是 UTC ISO 时间"
                            )
                        if op == "update" and (not isinstance(mid, str) or not mid):
                            errors.append(
                                f"{eprefix}: pending(update) 必须保留既有 media_id"
                            )
                        if op == "add" and mid is not None:
                            errors.append(
                                f"{eprefix}: pending(add) 的 media_id 必须为 null"
                            )
                    if "retired_at" in entry:
                        errors.append(
                            f"{eprefix}: status=pending 时不能带 retired_at 字段"
                        )
                elif status == "missing_remote":
                    if mid is not None:
                        errors.append(
                            f"{eprefix}: status=missing_remote 时 media_id 必须为 null（旧 ID 放 previous_media_ids）"
                        )
                    if "pending" in entry:
                        errors.append(
                            f"{eprefix}: status=missing_remote 时不能带 pending 字段"
                        )
                    if "retired_at" in entry:
                        errors.append(
                            f"{eprefix}: status=missing_remote 时不能带 retired_at 字段"
                        )
                elif status == "retired":
                    if parse_utc_iso(retired_at) is None:
                        errors.append(
                            f"{eprefix}: status=retired 时必须带 UTC ISO 的 retired_at"
                        )
                    if "pending" in entry:
                        errors.append(
                            f"{eprefix}: status=retired 时不能带 pending 字段"
                        )

                part = entry.get("part")
                parts = entry.get("parts")
                if (
                    isinstance(part, bool)
                    or isinstance(parts, bool)
                    or not isinstance(part, int)
                    or not isinstance(parts, int)
                    or part < 1
                    or parts < part
                ):
                    errors.append(f"{eprefix}: part/parts 非法（{part!r}/{parts!r}）")

                for ts_field in ("created_at", "updated_at"):
                    ts_val = entry.get(ts_field)
                    if ts_val is not None and parse_utc_iso(ts_val) is None:
                        errors.append(f"{eprefix}: {ts_field} 不是合法 UTC ISO 时间")

                prev_ids = entry.get("previous_media_ids")
                if not isinstance(prev_ids, list) or any(
                    not isinstance(x, str) or not x for x in prev_ids
                ):
                    errors.append(f"{eprefix}: previous_media_ids 必须是非空字符串数组")
                else:
                    if len(prev_ids) != len(set(prev_ids)):
                        errors.append(f"{eprefix}: previous_media_ids 包含重复项")
                    if isinstance(mid, str) and mid in prev_ids:
                        errors.append(
                            f"{eprefix}: 当前 media_id {mid!r} 不能同时出现在 previous_media_ids 里"
                        )

            # 字节级规范格式检查（含键顺序、items 按路径排序、缩进与尾换行）
            try:
                canonical_text = dumps_ledger(data)
            except Exception as exc:  # pragma: no cover - defensive
                errors.append(f"{rel_label}: 规范化序列化失败（{exc}）")
            else:
                if raw_text != canonical_text:
                    errors.append(
                        f"{rel_label}: 序列化未规范化（字段顺序、条目排序或缩进与标准格式不一致）"
                    )

        # 账号内跨文件 media_id 唯一性校验
        for eprefix, _docs_rel, entry in account_entries:
            mid = entry.get("media_id")
            if isinstance(mid, str) and mid:
                if mid in seen_media_ids:
                    errors.append(
                        f"{eprefix}: media_id {mid!r} 与 {seen_media_ids[mid]} 重复"
                    )
                else:
                    seen_media_ids[mid] = eprefix

        for eprefix, _docs_rel, entry in account_entries:
            prev_ids = entry.get("previous_media_ids")
            if not isinstance(prev_ids, list):
                continue
            for old in prev_ids:
                if not isinstance(old, str) or not old:
                    continue
                if old in seen_media_ids:
                    errors.append(
                        f"{eprefix}: previous_media_ids 中的 {old!r} 已被 {seen_media_ids[old]} 作为当前 media_id 使用"
                    )
                if old in seen_prev_ids:
                    errors.append(
                        f"{eprefix}: previous_media_ids 中的 {old!r} 与 {seen_prev_ids[old]} 重复"
                    )
                else:
                    seen_prev_ids[old] = eprefix

    return errors


# --- Git 开跑前检查与隔离自动提交（设计 §6） -----------------------------------


def _run_git(
    repo_root: str, args: Sequence[str], *, timeout: int = 30
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", repo_root, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _repo_rel(repo_root: str, path: str) -> str:
    rel = os.path.relpath(os.path.abspath(path), os.path.abspath(repo_root))
    rel = rel.replace("\\", "/")
    if rel.startswith("../") or rel == "..":
        raise LedgerError(f"路径不在仓库内：{path}")
    return rel


def check_git_preflight(
    repo_root: str,
    ledger_dir: str | None = None,
    *,
    allow_dirty_ledger: bool = False,
    skip_sync_check: bool = False,
    fetch_remote: bool = False,
) -> list[str]:
    """上传开跑前的两项 git 检查：台账无未提交改动、本地不落后于上游分支。"""
    errors: list[str] = []
    root = os.path.abspath(repo_root)
    base = (
        os.path.abspath(ledger_dir)
        if ledger_dir
        else os.path.join(root, DEFAULT_LEDGER_SUBDIR)
    )
    ledger_rel = _repo_rel(root, base)

    if not allow_dirty_ledger:
        res = _run_git(root, ["status", "--porcelain", "--", ledger_rel])
        if res.returncode != 0:
            errors.append(f"git status 失败：{res.stderr.strip()}")
        elif res.stdout.strip():
            errors.append(
                f"台账目录 {ledger_rel} 有未提交改动，请先提交或使用 --resume 对账后继续"
            )

    if not skip_sync_check:
        upstream = _run_git(
            root, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"]
        )
        if upstream.returncode != 0 or not upstream.stdout.strip():
            errors.append(
                "当前分支没有配置上游追踪分支，无法确认是否落后于远端（可用 --skip-sync-check 显式跳过）"
            )
            return errors
        if fetch_remote:
            fetched = _run_git(root, ["fetch", "--quiet"])
            if fetched.returncode != 0:
                errors.append(
                    f"拉取远端分支状态失败（{fetched.stderr.strip()}），拒绝开跑（可用 --skip-sync-check 跳过）"
                )
                return errors
        behind = _run_git(root, ["rev-list", "--count", "HEAD..@{u}"])
        if behind.returncode != 0:
            errors.append(f"检查上游落后数失败：{behind.stderr.strip()}")
        else:
            count = int((behind.stdout or "0").strip() or "0")
            if count > 0:
                errors.append(
                    f"本地落后上游分支 {count} 个提交，请先 git pull 再上传（防止多机重复建稿）"
                )

    return errors


def format_commit_message(account: str, counts: dict[str, int]) -> str:
    """生成规范提交信息，如 ``chore(wechat): 草稿台账(growdu) —— 新建 3 篇、更新 1 篇``。"""
    labels = (
        ("added", "新建"),
        ("updated", "更新"),
        ("recreated", "重建"),
        ("claimed", "认领"),
        ("relocated", "搬家"),
        ("retired", "归档"),
        ("missing", "标记远端已删"),
        ("cleared_pending", "清理未决"),
        ("pending", "未决"),
    )
    parts = [
        f"{label} {counts[key]} 篇" for key, label in labels if counts.get(key, 0) > 0
    ]
    detail = "、".join(parts) if parts else "同步台账"
    scope = f"({account})" if account else ""
    return f"chore(wechat): 草稿台账{scope} —— {detail}"


def commit_ledger_files(
    repo_root: str,
    paths: Sequence[str],
    message: str,
    *,
    ledger_dir: str | None = None,
) -> str | None:
    """隔离提交本次改动的台账文件，绝不夹带工作区或暂存区里其它未相关改动。

    返回新提交的短 SHA；若这批路径没有实际变更则返回 None。绝不执行 ``git push``。
    """
    root = os.path.abspath(repo_root)
    base = (
        os.path.abspath(ledger_dir)
        if ledger_dir
        else os.path.join(root, DEFAULT_LEDGER_SUBDIR)
    )
    base_prefix = _repo_rel(root, base).rstrip("/") + "/"

    rel_paths: list[str] = []
    for path in paths:
        rel = _repo_rel(root, path)
        if not (rel.startswith(base_prefix) or rel == base_prefix.rstrip("/")):
            raise LedgerError(
                f"拒绝自动提交台账目录之外的文件：{rel}（只允许 {base_prefix}）"
            )
        if rel not in rel_paths:
            rel_paths.append(rel)
    if not rel_paths:
        return None

    status = _run_git(root, ["status", "--porcelain", "--", *rel_paths])
    if status.returncode != 0:
        raise LedgerError(f"git status 失败：{status.stderr.strip()}")
    if not status.stdout.strip():
        return None

    # 仅对新建且尚未被 git 追踪的台账文件做 --intent-to-add，
    # 这样后续 `git commit --only -- <rel_paths>` 能带上新文件，
    # 同时完全不碰用户暂存区里其它文件的暂存状态。
    untracked_exact: list[str] = []
    for rel in rel_paths:
        if not os.path.isfile(os.path.join(root, rel)):
            continue
        ls_res = _run_git(root, ["ls-files", "--error-unmatch", "--", rel])
        if ls_res.returncode != 0:
            untracked_exact.append(rel)
    if untracked_exact:
        add_res = _run_git(root, ["add", "--intent-to-add", "--", *untracked_exact])
        if add_res.returncode != 0:
            raise LedgerError(f"git add --intent-to-add 失败：{add_res.stderr.strip()}")

    commit_res = _run_git(root, ["commit", "--only", "-m", message, "--", *rel_paths])
    if commit_res.returncode != 0:
        raise LedgerError(
            f"自动提交台账失败：{commit_res.stderr.strip() or commit_res.stdout.strip()}"
        )

    sha_res = _run_git(root, ["rev-parse", "--short", "HEAD"])
    return sha_res.stdout.strip() if sha_res.returncode == 0 else ""
