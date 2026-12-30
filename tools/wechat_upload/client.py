"""微信公众号服务端 HTTPS 客户端（纯标准库，范围止于草稿箱）。

只实现草稿箱与素材上传所需接口，**不提供**发表、群发、排期或删除草稿方法：

- ``POST /cgi-bin/stable_token``（同时发 ``secret`` 与 ``appsecret``，绕开文档字段名差异）
- ``POST /cgi-bin/media/uploadimg?access_token=…``（正文图，multipart 字段 ``media``）
- ``POST /cgi-bin/material/add_material?access_token=…&type=image``（封面永久素材）
- ``POST /cgi-bin/draft/batchget?access_token=…``（分页拉草稿清单，``no_content=1``）
- ``POST /cgi-bin/draft/get?access_token=…``（按 ``media_id`` 查单条草稿）
- ``POST /cgi-bin/draft/add?access_token=…``（新建草稿；超时不重试，防重复建稿）
- ``POST /cgi-bin/draft/update?access_token=…``（就地更新；识别腾讯云 WAF 501 拦截）

所有异常与日志均通过 ``redact_secrets`` 脱敏，access_token 只驻留进程内存。
"""

from __future__ import annotations

import json
import mimetypes
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

from .config import AccountConfig, redact_secrets
from .ledger import RemoteDraft, remote_drafts_from_batchget

DEFAULT_TIMEOUT = 30
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
TOKEN_EXPIRED_CODES = frozenset({40001, 40014, 42001})
INVALID_MEDIA_ID_CODES = frozenset({40007, 48004})


class WeChatError(Exception):
    """微信客户端错误基类（异常消息已脱敏）。"""

    def __init__(
        self,
        message: str,
        *,
        stage: str = "",
        errcode: int | None = None,
        errmsg: str = "",
    ):
        super().__init__(message)
        self.stage = stage
        self.errcode = errcode
        self.errmsg = errmsg


class WeChatAPIError(WeChatError):
    """微信接口明确返回的业务/参数错误：确认远端未写入，可安全回滚 ``pending``。"""


class WeChatWAFBlockedError(WeChatAPIError):
    """``draft/update`` 被腾讯云 WAF 拦截（HTTP 501 非 JSON 页面，常见于正文含 SQL DDL）。"""


class WeChatAmbiguousError(WeChatError):
    """网络超时/断连/5xx：结果未知。``draft/add`` 绝不重试，保留 ``pending`` 交由对账。"""


class WeChatQuotaError(WeChatError):
    """本轮已达到配置的每日接口调用上限，提前停止以保护账号配额。"""


def _encode_multipart(
    field_name: str,
    filename: str,
    data: bytes,
    content_type: str | None = None,
) -> tuple[bytes, str]:
    boundary = f"----wechatupload{uuid.uuid4().hex}"
    ctype = (
        content_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"
    )
    safe_name = filename.replace('"', "_").replace("\r", "").replace("\n", "")
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field_name}"; filename="{safe_name}"\r\n'
        f"Content-Type: {ctype}\r\n\r\n"
    ).encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
    return head + data + tail, f"multipart/form-data; boundary={boundary}"


def _classify_errcode(errcode: int, errmsg: str) -> str:
    hints = {
        40001: "access_token 无效或过期",
        40013: "AppID 无效",
        40014: "access_token 不合法",
        40125: "AppSecret 无效",
        40164: "本机出口 IP 不在公众号 IP 白名单中（按报错里的 IP 加进后台白名单）",
        41001: "缺少 access_token",
        41004: "缺少 secret/appsecret",
        42001: "access_token 已过期",
        45001: "素材文件大小超出限制（正文图需 ≤ 1 MB）",
        45003: "标题长度超出接口限制",
        45004: "摘要长度超出接口限制",
        45009: "接口调用已达每日配额上限",
        48001: "当前账号没有该接口权限",
    }
    hint = hints.get(errcode)
    if hint:
        return f"[{errcode}] {hint}（{errmsg}）"
    return f"[{errcode}] {errmsg}"


class WeChatClient:
    """微信公众号草稿箱 HTTPS 客户端。"""

    def __init__(
        self,
        config: AccountConfig,
        *,
        timeout: int = DEFAULT_TIMEOUT,
        max_api_calls: int | None = None,
    ):
        self.config = config
        self.api_base = config.api_base.rstrip("/")
        self.timeout = timeout
        self.max_api_calls = (
            max_api_calls if max_api_calls is not None else config.max_api_calls
        )
        self._token: str = ""
        self._token_expires_at: float = 0.0
        self.api_calls: int = 0
        self._ssl_context = ssl.create_default_context()
        # 访问微信接口一律直连，绕过系统/环境变量代理（代理出口往往不在公众号 IP 白名单内）
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=self._ssl_context),
        )

    def _secrets(self) -> list[str]:
        vals = self.config.secret_values()
        if self._token:
            vals.append(self._token)
        return vals

    def _redact(self, text: str) -> str:
        return redact_secrets(text, self._secrets())

    def _consume_quota(self, stage: str) -> None:
        if self.api_calls >= self.max_api_calls:
            raise WeChatQuotaError(
                f"已达到本轮接口调用上限 {self.max_api_calls} 次，停止后续请求以保护账号配额",
                stage=stage,
            )
        self.api_calls += 1

    def _send(
        self,
        url: str,
        body: bytes,
        content_type: str,
        *,
        stage: str,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        self._consume_quota(stage)
        headers = {"Content-Type": content_type}
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read(4096).decode("utf-8", errors="replace")
            except OSError:
                pass
            if exc.code == 501 and (
                "waf" in err_body.lower()
                or "<html" in err_body.lower()
                or "<!doctype" in err_body.lower()
            ):
                raise WeChatWAFBlockedError(
                    f"{stage} 被腾讯云 WAF 拦截（HTTP 501，通常因正文含 SQL DDL 语句）",
                    stage=stage,
                    errcode=-2,
                    errmsg="HTTP 501 WAF blocked",
                ) from exc
            if 400 <= exc.code < 500:
                raise WeChatAPIError(
                    self._redact(f"{stage} HTTP {exc.code}: {err_body[:300]}"),
                    stage=stage,
                    errcode=exc.code,
                ) from exc
            raise WeChatAmbiguousError(
                self._redact(f"{stage} 服务端异常 HTTP {exc.code}（结果未知）"),
                stage=stage,
                errcode=exc.code,
            ) from exc
        except (TimeoutError, socket.timeout, urllib.error.URLError, OSError) as exc:
            raise WeChatAmbiguousError(
                self._redact(f"{stage} 网络请求失败或超时（结果未知）：{exc}"),
                stage=stage,
            ) from exc

        if len(raw) > MAX_RESPONSE_BYTES:
            raise WeChatAmbiguousError(
                f"{stage} 响应体积超过上限 {MAX_RESPONSE_BYTES} 字节", stage=stage
            )
        text = raw.decode("utf-8", errors="replace")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            if "<html" in text.lower() and "waf" in text.lower():
                raise WeChatWAFBlockedError(
                    f"{stage} 被 WAF 拦截（返回 HTML 页面而非 JSON）",
                    stage=stage,
                    errcode=-2,
                ) from exc
            raise WeChatAmbiguousError(
                self._redact(f"{stage} 返回非 JSON 响应：{text[:200]}"), stage=stage
            ) from exc
        if not isinstance(data, dict):
            raise WeChatAmbiguousError(f"{stage} 返回 JSON 不是对象", stage=stage)
        errcode = data.get("errcode")
        if errcode not in (None, 0):
            code = int(errcode)
            errmsg = self._redact(str(data.get("errmsg") or ""))
            raise WeChatAPIError(
                f"{stage} 失败：{_classify_errcode(code, errmsg)}",
                stage=stage,
                errcode=code,
                errmsg=errmsg,
            )
        return data

    def get_stable_token(self, *, force_refresh: bool = False) -> str:
        """获取并缓存 stable_token；``force_refresh=True`` 强制刷新。"""
        now = time.monotonic()
        if not force_refresh and self._token and now < self._token_expires_at:
            return self._token
        if not self.config.has_credentials:
            raise WeChatAPIError("缺少公众号 AppID / AppSecret", stage="stable_token")
        url = f"{self.api_base}/cgi-bin/stable_token"
        # 微信服务端实际读取 secret 字段（文档写 appsecret）；两个一起发最稳妥。
        payload = {
            "grant_type": "client_credential",
            "appid": self.config.appid,
            "secret": self.config.appsecret,
            "appsecret": self.config.appsecret,
            "force_refresh": bool(force_refresh),
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        data = self._send(
            url, body, "application/json; charset=utf-8", stage="stable_token"
        )
        token = str(data.get("access_token") or "").strip()
        if not token:
            raise WeChatAPIError(
                "stable_token 响应里没有 access_token", stage="stable_token"
            )
        expires_in = int(data.get("expires_in") or 7200)
        self._token = token
        self._token_expires_at = now + max(60, expires_in - 120)
        return token

    def _call_with_token(
        self,
        path: str,
        *,
        body: bytes,
        content_type: str,
        stage: str,
        params: dict[str, str] | None = None,
        retry_network: bool = False,
    ) -> dict[str, Any]:
        """带 token 调用接口：遇令牌失效刷新一次重试一次；写接口绝不盲目重试网络超时。"""
        token_retried = False
        net_retried = False
        while True:
            token = self.get_stable_token(force_refresh=token_retried)
            query = dict(params or {})
            query["access_token"] = token
            url = f"{self.api_base}{path}?{urllib.parse.urlencode(query)}"
            try:
                return self._send(url, body, content_type, stage=stage)
            except WeChatAPIError as exc:
                if exc.errcode in TOKEN_EXPIRED_CODES and not token_retried:
                    token_retried = True
                    continue
                raise
            except WeChatAmbiguousError:
                if retry_network and not net_retried:
                    net_retried = True
                    continue
                raise

    def upload_body_image(self, data: bytes, filename: str) -> str:
        """上传图文正文图片（JPG/PNG ≤ 1MB），返回微信 mmbiz 图片 URL。"""
        body, ctype = _encode_multipart("media", filename, data)
        resp = self._call_with_token(
            "/cgi-bin/media/uploadimg",
            body=body,
            content_type=ctype,
            stage="media/uploadimg",
            retry_network=True,
        )
        url = str(resp.get("url") or "").strip()
        if not url:
            raise WeChatAPIError(
                "media/uploadimg 返回缺少 url", stage="media/uploadimg"
            )
        return url

    def upload_cover_material(self, data: bytes, filename: str) -> str:
        """上传永久图片素材作为草稿封面，返回 ``media_id``。"""
        body, ctype = _encode_multipart("media", filename, data)
        resp = self._call_with_token(
            "/cgi-bin/material/add_material",
            body=body,
            content_type=ctype,
            params={"type": "image"},
            stage="material/add_material",
            retry_network=True,
        )
        media_id = str(resp.get("media_id") or "").strip()
        if not media_id:
            raise WeChatAPIError(
                "material/add_material 返回缺少 media_id", stage="material/add_material"
            )
        return media_id

    def list_drafts(
        self, *, page_size: int = 20, max_pages: int = 200
    ) -> list[RemoteDraft]:
        """分页拉取草稿箱完整清单（``no_content=1``，仍含标题、原文 URL 与更新时间）。"""
        drafts: list[RemoteDraft] = []
        offset = 0
        for _ in range(max_pages):
            payload = {"offset": offset, "count": page_size, "no_content": 1}
            resp = self._call_with_token(
                "/cgi-bin/draft/batchget",
                body=json.dumps(payload).encode("utf-8"),
                content_type="application/json; charset=utf-8",
                stage="draft/batchget",
                retry_network=True,
            )
            page_items = remote_drafts_from_batchget(resp)
            drafts.extend(page_items)
            total = int(resp.get("total_count") or 0)
            item_count = int(resp.get("item_count") or len(page_items))
            offset += item_count
            if item_count <= 0 or offset >= total:
                break
        return drafts

    def get_draft(self, media_id: str) -> dict[str, Any] | None:
        """查询单条草稿；不存在时返回 None。"""
        try:
            return self._call_with_token(
                "/cgi-bin/draft/get",
                body=json.dumps({"media_id": media_id}).encode("utf-8"),
                content_type="application/json; charset=utf-8",
                stage="draft/get",
                retry_network=True,
            )
        except WeChatAPIError as exc:
            if exc.errcode in INVALID_MEDIA_ID_CODES:
                return None
            raise

    def add_draft(self, article: dict[str, Any]) -> str:
        """新建单图文草稿并返回 ``media_id``。超时绝不自动重试，防止重复建稿。"""
        body = json.dumps({"articles": [article]}, ensure_ascii=False).encode("utf-8")
        resp = self._call_with_token(
            "/cgi-bin/draft/add",
            body=body,
            content_type="application/json; charset=utf-8",
            stage="draft/add",
            retry_network=False,
        )
        media_id = str(resp.get("media_id") or "").strip()
        if not media_id:
            raise WeChatAPIError("draft/add 返回缺少 media_id", stage="draft/add")
        return media_id

    def update_draft(
        self, media_id: str, article: dict[str, Any], *, index: int = 0
    ) -> None:
        """就地更新已有草稿；``articles`` 是单个对象（非数组）。"""
        body = json.dumps(
            {"media_id": media_id, "index": index, "articles": article},
            ensure_ascii=False,
        ).encode("utf-8")
        self._call_with_token(
            "/cgi-bin/draft/update",
            body=body,
            content_type="application/json; charset=utf-8",
            stage="draft/update",
            retry_network=False,
        )
