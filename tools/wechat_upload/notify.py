"""草稿就绪通知（可选；未配置则静默，失败只告警不拖垮上传）。

支持三种通道：
- ``serverchan``：Server酱 Turbo（SendKey）
- ``wechat_work``：企业微信群机器人（webhook key 或完整 URL）
- ``webhook``：通用 JSON webhook（POST ``{"title", "body"}``）
"""

from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.parse
import urllib.request

from .config import redact_secrets

NOTIFY_TIMEOUT = 15


def send_notification(
    channel: str,
    key: str,
    title: str,
    body: str,
    *,
    timeout: int = NOTIFY_TIMEOUT,
) -> tuple[bool, str]:
    """发送通知 → ``(是否成功, 说明或错误原因)``。不抛异常。"""
    ch = (channel or "").strip().lower()
    secret = (key or "").strip()
    if not ch or not secret:
        return False, "未配置通知通道"

    if ch == "serverchan":
        url = f"https://sctapi.ftqq.com/{urllib.parse.quote(secret, safe='')}.send"
        data = urllib.parse.urlencode({"title": title, "desp": body}).encode("utf-8")
        ctype = "application/x-www-form-urlencoded; charset=utf-8"
    elif ch == "wechat_work":
        if secret.startswith(("http://", "https://")):
            url = secret
        else:
            url = (
                "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?"
                + urllib.parse.urlencode({"key": secret})
            )
        payload = {
            "msgtype": "markdown",
            "markdown": {"content": f"### {title}\n{body}"},
        }
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        ctype = "application/json; charset=utf-8"
    elif ch == "webhook":
        url = secret
        payload = {"title": title, "body": body}
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        ctype = "application/json; charset=utf-8"
    else:
        return False, f"不支持的通知通道：{channel!r}"

    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": ctype}, method="POST"
    )
    ctx = ssl.create_default_context() if url.startswith("https://") else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            status = getattr(resp, "status", 200)
            if 200 <= status < 300:
                return True, f"{ch} 通知已发送"
            return False, f"{ch} 返回 HTTP {status}"
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        return False, redact_secrets(f"{ch} 通知发送失败：{exc}", [secret])
