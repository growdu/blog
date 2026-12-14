"""微信公众号上传配置与凭据加载（本机未跟踪文件 + 固定机器校验 + 脱敏）。

凭据永远只读本机未跟踪配置文件（默认 ``.wechat-export/accounts.json``，
也支持引用既有的 ``weixin/secrets.json`` 或环境变量覆盖），绝不写入 git、
报告、日志或异常回显。

固定机器约束：配置文件里可写 ``allowed_hosts``（由 ``--init-config`` 自动
绑定当前主机名）；真正调用微信写接口前核对本机主机名，非授权机器直接拒绝。
"""

from __future__ import annotations

import json
import os
import re
import socket
import stat
from dataclasses import dataclass, field
from typing import Any, Iterable

from .ledger import validate_account_alias

DEFAULT_CONFIG_SUBPATH = os.path.join(".wechat-export", "accounts.json")
LEGACY_SECRETS_SUBPATH = os.path.join("weixin", "secrets.json")
DEFAULT_MAX_API_CALLS = 1800

_TOKEN_QUERY_RE = re.compile(r"([?&]access_token=)[^&\s\"']+", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/-]+=*", re.IGNORECASE)


class ConfigError(Exception):
    """账号配置、凭据缺失或非固定机器运行错误。"""


@dataclass
class AccountConfig:
    """单个公众号的运行时配置；敏感字段在 ``repr()`` 中隐藏。"""

    alias: str
    appid: str = field(default="", repr=False)
    appsecret: str = field(default="", repr=False)
    author: str = ""
    need_open_comment: int = 0
    only_fans_can_comment: int = 0
    allowed_hosts: tuple[str, ...] = ()
    collections: tuple[str, ...] = ()
    exclude_collections: tuple[str, ...] = ()
    notify_channel: str = ""
    notify_key: str = field(default="", repr=False)
    max_api_calls: int = DEFAULT_MAX_API_CALLS
    api_base: str = "https://api.weixin.qq.com"
    #: 配置里能否找到凭据（不等于已读取：``--no-remote`` 预检只判断存在性，不读文件）
    credentials_available: bool = False
    #: 凭据值是否已真正载入内存（只有马上要调微信接口时才为 True）
    secrets_loaded: bool = False
    warnings: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.appid and self.appsecret:
            self.credentials_available = True
            self.secrets_loaded = True

    @property
    def has_credentials(self) -> bool:
        return self.credentials_available

    @property
    def masked_appid(self) -> str:
        if len(self.appid) <= 8:
            return "***" if self.appid else "(未配置)"
        return f"{self.appid[:4]}…{self.appid[-4:]}"

    def secret_values(self) -> list[str]:
        return [s for s in (self.appsecret, self.notify_key) if s]


def redact_secrets(text: str, secrets: Iterable[str] = ()) -> str:
    """把日志/异常文本里的 access_token、Bearer 令牌和凭据值替换成 ``[REDACTED]``。"""
    out = _TOKEN_QUERY_RE.sub(r"\1[REDACTED]", text)
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    for secret in secrets:
        if isinstance(secret, str) and len(secret) >= 6:
            out = out.replace(secret, "[REDACTED]")
    return out


def _normalize_host(name: str) -> str:
    return name.strip().lower().rstrip(".")


def _host_variants(hostname: str) -> set[str]:
    norm = _normalize_host(hostname)
    if not norm:
        return set()
    short = norm.split(".", 1)[0]
    return {norm, short}


def check_fixed_machine(
    allowed_hosts: Iterable[str],
    *,
    current_host: str | None = None,
) -> None:
    """若配置了 ``allowed_hosts``，核对当前主机名是否在白名单内。"""
    allowed = [h for h in (_normalize_host(x) for x in allowed_hosts) if h]
    if not allowed:
        return
    host = current_host if current_host is not None else socket.gethostname()
    variants = _host_variants(host)
    allowed_variants: set[str] = set()
    for item in allowed:
        allowed_variants.update(_host_variants(item))
    if not (variants & allowed_variants):
        raise ConfigError(
            f"固定机器保护：当前主机 {host!r} 不在允许上传的主机列表 {allowed!r} 中，"
            "拒绝连接微信接口"
        )


def _check_file_permissions(path: str, warnings: list[str]) -> None:
    if os.name != "posix" or not os.path.isfile(path):
        return
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        return
    if mode & 0o077:
        warnings.append(
            f"凭据文件 {path} 权限为 {oct(mode)}（同组或其它用户可读），建议执行 chmod 600"
        )


def _read_secrets_file(
    repo_root: str, raw_path: str, warnings: list[str]
) -> tuple[str, str]:
    path = raw_path if os.path.isabs(raw_path) else os.path.join(repo_root, raw_path)
    if not os.path.isfile(path):
        raise ConfigError(f"引用的凭据文件不存在：{path}")
    _check_file_permissions(path, warnings)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"读取凭据文件失败（{path}）：{exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"凭据文件不是 JSON 对象：{path}")
    appid = str(data.get("appid") or "").strip()
    secret = str(data.get("appsecret") or data.get("secret") or "").strip()
    return appid, secret


def _str_tuple(raw: Any) -> tuple[str, ...]:
    if not raw:
        return ()
    if isinstance(raw, str):
        return tuple(part.strip() for part in raw.split(",") if part.strip())
    if isinstance(raw, (list, tuple)):
        return tuple(str(x).strip() for x in raw if str(x).strip())
    return ()


def load_account_config(
    repo_root: str,
    *,
    account_alias: str | None = None,
    config_path: str | None = None,
    require_credentials: bool = True,
    load_secrets: bool = True,
    env: dict[str, str] | None = None,
) -> AccountConfig:
    """加载账号配置。优先级：环境变量 > ``accounts.json`` > 其中显式引用的 ``secrets_file``。

    凭据**只会**从这三处来——本函数不会去碰任何未被显式引用的文件。
    ``load_secrets=False``（纯离线预检）时只判断凭据是否配置齐全，不读取其内容。
    """
    environ = os.environ if env is None else env
    root = os.path.abspath(repo_root)
    cfg_path = (
        os.path.abspath(config_path)
        if config_path
        else os.path.join(root, DEFAULT_CONFIG_SUBPATH)
    )
    warnings: list[str] = []

    raw_cfg: dict[str, Any] = {}
    if os.path.isfile(cfg_path):
        _check_file_permissions(cfg_path, warnings)
        try:
            with open(cfg_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(f"配置文件解析失败（{cfg_path}）：{exc}") from exc
        if not isinstance(loaded, dict):
            raise ConfigError(f"配置文件顶层必须是 JSON 对象：{cfg_path}")
        raw_cfg = loaded
    elif config_path is not None:
        raise ConfigError(f"指定的配置文件不存在：{cfg_path}")

    accounts = (
        raw_cfg.get("accounts") if isinstance(raw_cfg.get("accounts"), dict) else {}
    )
    alias = (
        (account_alias or "").strip()
        or (environ.get("WECHAT_ACCOUNT") or "").strip()
        or str(raw_cfg.get("default_account") or "").strip()
    )
    if not alias and len(accounts) == 1:
        alias = next(iter(accounts))
    if not alias:
        raise ConfigError(
            "未指定账号别名：请传 --account <别名>、设置 WECHAT_ACCOUNT，"
            f"或先运行 --init-config --account <别名> 初始化 {DEFAULT_CONFIG_SUBPATH}"
        )
    validate_account_alias(alias)

    entry = accounts.get(alias) if isinstance(accounts.get(alias), dict) else {}
    if (
        accounts
        and alias not in accounts
        and not (environ.get("WECHAT_APPID") and environ.get("WECHAT_APPSECRET"))
    ):
        known = "、".join(sorted(accounts))
        raise ConfigError(f"配置文件里没有账号别名 {alias!r}（已配置：{known}）")

    appid = str(entry.get("appid") or "").strip()
    appsecret = str(entry.get("appsecret") or entry.get("secret") or "").strip()
    secrets_file = str(entry.get("secrets_file") or "").strip()
    secrets_abs = (
        secrets_file
        if (not secrets_file or os.path.isabs(secrets_file))
        else os.path.join(root, secrets_file)
    )
    file_ready = bool(secrets_file) and os.path.isfile(secrets_abs)
    if secrets_file and not file_ready:
        raise ConfigError(f"账号 {alias!r} 引用的凭据文件不存在：{secrets_abs}")

    env_id = (environ.get("WECHAT_APPID") or "").strip()
    env_secret = (environ.get("WECHAT_APPSECRET") or "").strip()
    available = bool((env_id and env_secret) or (appid and appsecret) or file_ready)
    if require_credentials and not available:
        raise ConfigError(
            f"账号 {alias!r} 缺少 appid 或 appsecret：请配置 {DEFAULT_CONFIG_SUBPATH} "
            "（或其中的 secrets_file 引用）/ 环境变量 WECHAT_APPID / WECHAT_APPSECRET"
        )

    secrets_loaded = False
    if load_secrets and available:
        if not (appid and appsecret) and file_ready:
            file_id, file_secret = _read_secrets_file(root, secrets_file, warnings)
            appid = appid or file_id
            appsecret = appsecret or file_secret
        if env_id:
            appid = env_id
        if env_secret:
            appsecret = env_secret
        secrets_loaded = bool(appid and appsecret)
        if require_credentials and not secrets_loaded:
            raise ConfigError(f"账号 {alias!r} 的凭据未能载入（文件为空或缺字段）")
    elif not load_secrets:
        appid, appsecret = "", ""  # 离线预检：凭据值不进内存

    allowed_hosts = _str_tuple(
        environ.get("WECHAT_ALLOWED_HOSTS")
        or entry.get("allowed_hosts")
        or raw_cfg.get("allowed_hosts")
    )
    notify_raw = entry.get("notify") if isinstance(entry.get("notify"), dict) else {}
    notify_channel = (environ.get("WECHAT_NOTIFY") or "").strip() or str(
        notify_raw.get("channel") or ""
    ).strip()
    notify_key = (environ.get("WECHAT_NOTIFY_KEY") or "").strip() or str(
        notify_raw.get("key") or ""
    ).strip()
    author = (environ.get("WECHAT_AUTHOR") or "").strip() or str(
        entry.get("author") or ""
    ).strip()
    max_calls_raw = entry.get(
        "max_api_calls", raw_cfg.get("max_api_calls", DEFAULT_MAX_API_CALLS)
    )
    try:
        max_api_calls = int(max_calls_raw)
    except (TypeError, ValueError):
        max_api_calls = DEFAULT_MAX_API_CALLS

    return AccountConfig(
        alias=alias,
        appid=appid,
        appsecret=appsecret,
        author=author,
        need_open_comment=int(entry.get("need_open_comment") or 0),
        only_fans_can_comment=int(entry.get("only_fans_can_comment") or 0),
        allowed_hosts=allowed_hosts,
        collections=_str_tuple(entry.get("collections")),
        exclude_collections=_str_tuple(entry.get("exclude_collections")),
        notify_channel=notify_channel,
        notify_key=notify_key,
        max_api_calls=max(1, max_api_calls),
        credentials_available=available,
        secrets_loaded=secrets_loaded,
        api_base=str(
            environ.get("WECHAT_API_BASE")
            or entry.get("api_base")
            or "https://api.weixin.qq.com"
        ).rstrip("/"),
        warnings=warnings,
    )


def scaffold_config(
    repo_root: str,
    account_alias: str,
    *,
    config_path: str | None = None,
    allowed_host: str | None = None,
    force: bool = False,
) -> str:
    """在本机生成未跟踪的 ``.wechat-export/accounts.json``（权限 600）并绑定当前主机名。

    若仓库本机已有 ``weixin/secrets.json``，仅写入引用路径，不复制也不打印其内容。
    """
    validate_account_alias(account_alias)
    root = os.path.abspath(repo_root)
    target = (
        os.path.abspath(config_path)
        if config_path
        else os.path.join(root, DEFAULT_CONFIG_SUBPATH)
    )
    if os.path.exists(target) and not force:
        raise ConfigError(f"配置文件已存在：{target}（如需覆盖请显式加 --force）")

    host = allowed_host or socket.gethostname()
    legacy_exists = os.path.isfile(os.path.join(root, LEGACY_SECRETS_SUBPATH))
    account_block: dict[str, Any] = {
        "author": "",
        "need_open_comment": 0,
        "only_fans_can_comment": 0,
        "collections": [],
        "exclude_collections": [],
        "max_api_calls": DEFAULT_MAX_API_CALLS,
        "notify": {"channel": "", "key": ""},
    }
    if legacy_exists:
        account_block["secrets_file"] = LEGACY_SECRETS_SUBPATH.replace("\\", "/")
    else:
        account_block["appid"] = ""
        account_block["appsecret"] = ""

    payload = {
        "default_account": account_alias,
        "allowed_hosts": [host],
        "accounts": {account_alias: account_block},
    }
    os.makedirs(os.path.dirname(target), exist_ok=True)
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
    finally:
        if os.name == "posix":
            os.chmod(target, 0o600)
    return target
