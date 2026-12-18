#!/usr/bin/env python3
"""vip-unlock-service —— 精华系列解锁服务（设计里程碑 M3）。

**职责**（design/精华系列与付费解锁设计.md §9）：
出题/判分/发 token；校验 token；按需下发正文解密密钥。M4 的支付 webhook
也落在这里，当前未实现。

**为什么是 stdlib 裸 HTTP**：跑在自建服务器上（systemd），依赖越少越不
会「换机器装不起来」；流量是每访客几次的小 JSON，ThreadingHTTPServer
绰绰有余。

**端点**（nginx 把 /_unlock/ 反代到这里，见同目录 nginx-vip-unlock.conf）：

  GET  /quiz?n=3     随机抽 N 题，**不含答案**（答案从此不进前端 bundle）
  POST /answer       {"round": [{"id","choice"}...]} → 全对: {"token","key"}
                     否则 403 {"wrong": [...]}；限频防爆破
  GET  /key          Authorization: Bearer <token> → {"key": "<hex>"}；无效 401
  GET  /check        同上，204/401 —— nginx auth_request 的校验端点（纵深防御）
  GET  /healthz      "ok"

**数据目录**（--data-dir，CI 部署时 rsync 过来）：

  quiz.json     题库（含答案）——来自私有仓，随 CI 的 vip-service-data artifact 下发
  content-key   内容密钥（64 hex = 32 字节）——同上
  secret        服务端签名密钥（64 hex）——**首次启动自动生成**，此后不再变；
                换掉它等于吊销全部在发 token
  revoked.json  吊销清单（nonce 数组，可选）——人工编辑后即刻生效

**token 形态**：``<expiry-epoch>.<nonce>.<hmac-sha256(secret, "exp.nonce")的hex>``。
无状态可验（服务重启不失效），带过期（默认 30 天），nonce 进吊销名单即作废。

**边界（诚实的部分）**：限频在内存里（重启清零）；答题爆破上限 ≈ 限频 ×
每轮命中率，M3 用 20 次/分钟 + 10 题库足够；要更紧就在 nginx 层再加
limit_req。
"""

import argparse
import hashlib
import hmac
import json
import secrets
import sys
import threading
import time
import urllib.parse
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DEFAULT_PORT = 8761
DEFAULT_N = 3
TOKEN_TTL_SECONDS = 30 * 24 * 3600
RATE_LIMIT = 20          # /answer 每分钟每 IP
RATE_WINDOW = 60.0


class Store:
    """数据目录的加载器 + 签名/校验 + 限频。全进程内，无外部依赖。"""

    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.quiz = json.loads((data_dir / "quiz.json").read_text(encoding="utf-8"))
        for q in self.quiz["questions"]:
            if not isinstance(q.get("answer"), int):
                raise SystemExit("错误：题库 {} 里 {} 缺 answer 字段".format(
                    data_dir / "quiz.json", q.get("id")))
        # 每轮题数：题库自带的 pick 优先（拍板 3-5），环境变量只是兜底。
        try:
            self.pick = max(1, min(10, int(self.quiz.get("pick", DEFAULT_N))))
        except (TypeError, ValueError):
            self.pick = DEFAULT_N
        self.key = (data_dir / "content-key").read_text(encoding="utf-8").strip()
        if len(bytes.fromhex(self.key)) != 32:
            raise SystemExit("错误：content-key 不是 32 字节的 hex")
        self.secret_path = data_dir / "secret"
        if not self.secret_path.is_file():
            self.secret_path.write_text(secrets.token_bytes(32).hex() + "\n",
                                        encoding="utf-8")
            print("已生成服务端签名密钥 → {}".format(self.secret_path))
        self.secret = bytes.fromhex(self.secret_path.read_text(encoding="utf-8").strip())
        self.revoked_path = data_dir / "revoked.json"
        self.lock = threading.Lock()
        self._attempts = defaultdict(deque)  # ip → deque[timestamp]
        # -- M4：爱发电付费 ------------------------------------------------
        # afdian.json 缺席/未启用时，/answer 仍直接发全权 token（M3 行为），
        # 支付链路整体下线——配置即切换，部署顺序解耦。
        self.afdian = {"enabled": False}
        afdian_path = data_dir / "afdian.json"
        if afdian_path.is_file():
            self.afdian = json.loads(afdian_path.read_text(encoding="utf-8"))
        self.codes_path = data_dir / "codes.json"
        self.codes = {"orders": {}, "codes": {}}
        if self.codes_path.is_file():
            self.codes = json.loads(self.codes_path.read_text(encoding="utf-8"))
        # -- M4'：收款码直付（用户拍板：不要兑换码，批准后当场可看，
        # 凭证只活本次会话；会话失效重新付款再批准）--------------------
        self.pay = {"enabled": False}
        pay_path = data_dir / "pay.json"
        if pay_path.is_file():
            self.pay = json.loads(pay_path.read_text(encoding="utf-8"))
        self.claims_path = data_dir / "claims.json"
        if not self.claims_path.is_file():
            self.claims_path.write_text('{"claims": {}}\n', encoding="utf-8")
        # vvip（工程项目开发）挂同一套支付机制：解锁物不是文档而是 GitHub
        # 私仓 + Organization 邀请。配置在 data/vvip.json（CI 从私有仓同步，
        # 与落地页读的是同一份），缺席/未启用即整体 404。
        self.vvip = {"enabled": False}
        vvip_path = data_dir / "vvip.json"
        if vvip_path.is_file():
            self.vvip = json.loads(vvip_path.read_text(encoding="utf-8"))

    # -- vvip ---------------------------------------------------------------

    def vvip_enabled(self):
        return bool(self.pay.get("enabled")) and bool(self.vvip.get("enabled"))

    # -- M4'：收款码申报 -----------------------------------------------------
    # claims.json 是**实时真相**：站长在服务器上改文件批准，下一次查询立刻
    # 生效——所以每次都从盘上读，绝不缓存在内存（缓存了批准就要重启才生效，
    # 首版踩过这个坑，测试当场抓出来）。

    def _read_claims(self):
        with self.lock:
            return json.loads(self.claims_path.read_text(encoding="utf-8"))

    def _write_claims(self, claims):
        with self.lock:
            self.claims_path.write_text(
                json.dumps(claims, ensure_ascii=False, indent=1) + "\n",
                encoding="utf-8")

    def add_claim(self, ref, channel, tier="vip", github_user=None):
        """登记付款申报（按单号幂等）。tier=vvip 时必须带 GitHub 用户名——
        批准后的交付物是 Organization 邀请，用户名是对账之外的第二要素。"""
        claims = self._read_claims()["claims"]
        claim = claims.get(ref)
        if claim:
            return ("approved" if claim.get("approved") else "pending"), ref
        entry = {"channel": channel, "claimed_at": int(time.time()),
                 "approved": False, "approved_at": None, "tier": tier}
        if github_user:
            entry["github_user"] = github_user
        claims[ref] = entry
        self._write_claims({"claims": claims})
        return "pending", ref

    def check_claim(self, ref):
        """查申报状态。

        vip：approved → 当场签发会话凭证（含密钥）。
        vvip：approved → 不签发凭证——交付物是 GitHub Organization 邀请，
        由站长批准时在 GitHub 侧手动发出；这里只回确认与 org 信息。
        """
        claim = self._read_claims()["claims"].get(ref)
        if claim is None:
            return None
        if not claim.get("approved"):
            return {"status": "pending", "tier": claim.get("tier", "vip")}
        if claim.get("tier") == "vvip":
            return {"status": "approved", "tier": "vvip",
                    "github_user": claim.get("github_user"),
                    "org": self.vvip.get("org", ""),
                    "note": "邀请将发往该 GitHub 用户名，请留意站内信/邮件"}
        token, exp, _ = self.store_issue_for_claim(ref)
        return {"status": "approved", "token": token, "key": self.key,
                "expires": exp, "watermark": self.watermark_encode(ref)}

    def store_issue_for_claim(self, ref):
        """会话凭证：12 小时 TTL（前端存 sessionStorage，关页即失效）。"""
        return self.issue_token(ttl=12 * 3600)

    # -- M4：兑换码 ---------------------------------------------------------

    def issue_code(self, order_id, afdian_user, plan_id):
        """按订单幂等发码（爱发电会重推 webhook）。返回兑换码。"""
        with self.lock:
            order = self.codes["orders"].get(order_id)
            if order:
                return order["code"]
            alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # 去掉易混字符
            code = "VIP-" + "-".join(
                "".join(secrets.choice(alphabet) for _ in range(5))
                for _ in range(2))
            self.codes["orders"][order_id] = {
                "code": code, "afdian_user": afdian_user,
                "plan_id": plan_id, "issued_at": int(time.time())}
            self.codes["codes"][code] = {
                "order": order_id, "afdian_user": afdian_user,
                "plan_id": plan_id, "issued_at": int(time.time()),
                "redeemed": None}
            self.codes_path.write_text(
                json.dumps(self.codes, ensure_ascii=False, indent=1) + "\n",
                encoding="utf-8")
            return code

    def lookup_codes(self, afdian_user):
        """买家凭爱发电用户 ID 查自己名下的码（未兑的）。"""
        with self.lock:
            return [c for c, info in self.codes["codes"].items()
                    if info["afdian_user"] == afdian_user
                    and not info["redeemed"]]

    def redeem(self, code):
        """兑换码 → 消耗并绑定 nonce。返回 (nonce, code) 或 None/「used」。"""
        with self.lock:
            info = self.codes["codes"].get(code)
            if info is None:
                return None
            if info["redeemed"]:
                return "used"
            nonce = secrets.token_hex(8)
            info["redeemed"] = {"nonce": nonce, "at": int(time.time())}
            self.codes_path.write_text(
                json.dumps(self.codes, ensure_ascii=False, indent=1) + "\n",
                encoding="utf-8")
            return nonce, code

    def verify_afdian_sign(self, order, sign):
        """爱发电 webhook 签名校验：md5(user_id + order 的紧凑 JSON)。

        文档口径的两种序列化都试（键序与分隔符的平台差异），都不中即假。
        user_id 在 afdian.json 配置——它是这个校验的根密钥。
        """
        import hashlib
        user_id = str(self.afdian.get("user_id", ""))
        if not user_id or not sign:
            return False
        for candidate in (
                json.dumps(order, ensure_ascii=False, separators=(",", ":")),
                json.dumps(order, separators=(",", ":")),
                json.dumps(order, ensure_ascii=False)):
            if hmac.compare_digest(
                    hashlib.md5((user_id + candidate).encode("utf-8")).hexdigest(),
                    str(sign).lower()):
                return True
        return False

    def watermark_encode(self, code):
        """兑换码 → 零宽字符水印（正文里不可见，泄露可溯源到码）。"""
        bits = "".join(format(b, "08b") for b in code.encode("utf-8"))
        table = {"0": "​", "1": "‌"}  # 零宽空格 / 零宽非连接符
        return "".join(table[b] for b in bits)

    # -- 题库 -------------------------------------------------------------

    def quiz_round(self, n=DEFAULT_N):
        """随机抽 N 题，剥掉 answer/explain——答案从此不进前端。"""
        questions = self.quiz["questions"]
        picks = sample(questions, min(n, len(questions)))
        return [{"id": q["id"], "stem": q["stem"], "options": q["options"]}
                for q in picks]

    def grade(self, round_answers):
        """判一轮答案。返回 (全对?, 错题/违例标记列表)。

        只判**本轮抽中的题**；同时强制「恰好 pick 道且不重复」——否则
        客户端可以只提交一道自己会的题骗过判分拿凭证。
        """
        by_id = {q["id"]: q for q in self.quiz["questions"]}
        if len(round_answers) != self.pick:
            return False, ["round-size"]
        wrong = []
        seen = set()
        for item in round_answers:
            q = by_id.get(item.get("id"))
            if q is None:
                wrong.append(item.get("id"))
                continue
            if q["id"] in seen:
                return False, ["duplicate-id"]
            seen.add(q["id"])
            try:
                if int(item.get("choice")) != int(q["answer"]):
                    wrong.append(q["id"])
            except (TypeError, ValueError):
                wrong.append(q["id"])
        return (not wrong), wrong

    # -- token ------------------------------------------------------------

    def issue_token(self, ttl=TOKEN_TTL_SECONDS, scope="full", nonce=None):
        """签发 token。scope="eligibility" 是支付前的资格凭证：nonce 以
        ``elig`` 开头，/key 与 /check 会拒收它——资格凭证换不来密钥。

        前缀必须是**非十六进制**字符串：随机 nonce 是 hex，若用单字符
        ``e`` 做前缀，1/16 的全权凭证会撞上 e 开头的随机 nonce 被误判
        （上线首周 CI 抓出来的真 bug）。``elig`` 含非 hex 字符 l，永不撞。

        nonce 可外部指定（兑换流程用它把 token 与兑换码绑成同一个 nonce，
        codes.json 的溯源绑定才对得上）。"""
        exp = int(time.time()) + ttl
        if nonce is None:
            nonce = ("elig" if scope == "eligibility" else "") + secrets.token_hex(8)
        sig = hmac.new(self.secret, "{}.{}".format(exp, nonce).encode(),
                       hashlib.sha256).hexdigest()
        return "{}.{}.{}".format(exp, nonce, sig), exp, nonce

    def is_full_nonce(self, nonce):
        """资格凭证（elig 前缀）不能换密钥。None/吊销之外再看前缀。"""
        return bool(nonce) and not nonce.startswith("elig")

    def check_token(self, token):
        """合法且未过期且未吊销 → 返回 nonce；否则 None。"""
        try:
            exp_s, nonce, sig = token.split(".")
            exp = int(exp_s)
        except (ValueError, AttributeError):
            return None
        if exp < time.time():
            return None
        expect = hmac.new(self.secret, "{}.{}".format(exp, nonce).encode(),
                          hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expect):
            return None
        if self.revoked_path.is_file():
            try:
                if nonce in json.loads(
                        self.revoked_path.read_text(encoding="utf-8")):
                    return None
            except (ValueError, OSError):
                pass
        return nonce

    # -- 限频 ---------------------------------------------------------------

    def allow(self, ip):
        now = time.time()
        with self.lock:
            dq = self._attempts[ip]
            while dq and dq[0] < now - RATE_WINDOW:
                dq.popleft()
            if len(dq) >= RATE_LIMIT:
                return False
            dq.append(now)
            return True


def sample(items, n):
    """Fisher-Yates 抽样（random 模块的 shuffle 语义，不引依赖）。"""
    import random
    c = list(items)
    random.shuffle(c)
    return c[:n]


class Handler(BaseHTTPRequestHandler):
    store = None  # main() 注入
    server_version = "vip-unlock/3.0"

    # -- 基础设施 -----------------------------------------------------------

    def log_message(self, fmt, *args):  # journald 会收 stdout；安静些
        pass

    def _send(self, code, payload=None):
        body = b"" if payload is None else json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _token_from_header(self):
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return auth[7:].strip()
        return None

    def _client_ip(self):
        # nginx 反代会带 X-Real-IP；直连时退回 peer 地址。
        return self.headers.get("X-Real-IP") or self.client_address[0]

    # -- 路由 ---------------------------------------------------------------

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/healthz":
            return self._send(200, {"ok": True})
        if path == "/quiz":
            return self._send(200, {"pick": self.store.pick,
                                    "questions": self.store.quiz_round(
                                        self.store.pick)})
        if path == "/check":
            nonce = self.store.check_token(self._token_from_header() or "")
            if nonce is None or not self.store.is_full_nonce(nonce):
                return self._send(401, {"error": "invalid token"})
            return self._send(204)
        if path == "/key":
            nonce = self.store.check_token(self._token_from_header() or "")
            if nonce is None or not self.store.is_full_nonce(nonce):
                return self._send(401, {"error": "invalid token"})
            return self._send(200, {"key": self.store.key})
        if path == "/afdian/lookup":
            if not self.store.afdian.get("enabled"):
                return self._send(404, {"error": "not found"})
            qs = urllib.parse.parse_qs(
                urllib.parse.urlparse(self.path).query)
            afdian_id = (qs.get("afdian_id") or [""])[0].strip()
            if not afdian_id:
                return self._send(400, {"error": "afdian_id required"})
            codes = self.store.lookup_codes(afdian_id)
            return self._send(200, {"codes": codes})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/answer":
            return self._handle_answer()
        if path == "/afdian/webhook":
            return self._handle_afdian_webhook()
        if path == "/afdian/redeem":
            return self._handle_afdian_redeem()
        if path == "/pay/claim":
            return self._handle_pay_claim()
        if path == "/pay/check":
            return self._handle_pay_check()
        return self._send(404, {"error": "not found"})

    def _handle_answer(self):
        if not self.store.allow(self._client_ip()):
            return self._send(429, {"error": "rate limited，慢点来"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            round_answers = payload.get("round") or []
        except (ValueError, UnicodeDecodeError):
            return self._send(400, {"error": "bad json"})
        ok, wrong = self.store.grade(round_answers)
        if not ok:
            return self._send(403, {"ok": False, "wrong": wrong})
        if self.store.afdian.get("enabled") or self.store.pay.get("enabled"):
            # M4：答题只是支付前的资格闸——发 10 分钟资格凭证，换不来密钥。
            token, exp, _ = self.store.issue_token(ttl=600, scope="eligibility")
            return self._send(200, {"ok": True, "payment_required": True,
                                    "eligibility": token, "expires": exp,
                                    "payment_url": self.store.afdian.get("url", "")})
        token, exp, _ = self.store.issue_token()
        return self._send(200, {"ok": True, "token": token, "key": self.store.key,
                                "expires": exp})

    def _handle_afdian_webhook(self):
        """爱发电回调：验签 → 成功订单按计划幂等发码。

        同一订单重推返回同一个码（idempotent）；plan_id 在 afdian.json 配置，
        不匹配的订单收下但不发码（比如普通赞助）。
        """
        if not self.store.afdian.get("enabled"):
            return self._send(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self._send(400, {"error": "bad json"})
        sign = payload.get("sign", "")
        orders = (payload.get("data") or {}).get("orders") or []
        issued = []
        for order in orders:
            if not self.store.verify_afdian_sign(order, sign):
                print("afdian webhook 验签失败: {}".format(
                    order.get("out_trade_no")))
                return self._send(403, {"error": "bad sign"})
            if str(order.get("status")) != "success" \
                    or str(order.get("plan_id")) != str(
                        self.store.afdian.get("plan_id", "")):
                continue  # 非目标方案/未支付成功——收下不发码
            code = self.store.issue_code(
                order.get("out_trade_no"), order.get("user_id"),
                order.get("plan_id"))
            issued.append(code)
        return self._send(200, {"ok": True, "codes": issued})

    def _handle_afdian_redeem(self):
        if not self.store.afdian.get("enabled"):
            return self._send(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self._send(400, {"error": "bad json"})
        code = str(payload.get("code") or "").strip().upper()
        if not code:
            return self._send(400, {"error": "code required"})
        result = self.store.redeem(code)
        if result is None:
            return self._send(404, {"error": "unknown code"})
        if result == "used":
            return self._send(409, {"error": "code already redeemed"})
        nonce, _ = result
        token, exp, _ = self.store.issue_token(nonce=nonce)
        # 溯源绑定：nonce ↔ 兑换码（codes.json 里已记 redeemed.nonce）
        return self._send(200, {"ok": True, "token": token, "key": self.store.key,
                                "expires": exp,
                                "watermark": self.store.watermark_encode(code)})

    def _handle_pay_claim(self):
        """收款码直付：买家提交「渠道+单号」申报（幂等）。

        tier=vvip 走同一申报，但要带 github_user（邀请交付物）；vvip 未启用
        时整层 404。"""
        if not self.store.pay.get("enabled"):
            return self._send(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self._send(400, {"error": "bad json"})
        ref = str(payload.get("ref") or "").strip()
        channel = str(payload.get("channel") or "").strip()
        tier = str(payload.get("tier") or "vip").strip()
        github_user = str(payload.get("github_user") or "").strip()
        if not ref or channel not in ("alipay", "wechat"):
            return self._send(400, {"error": "ref 与 channel(alipay|wechat) 必填"})
        if tier not in ("vip", "vvip"):
            return self._send(400, {"error": "tier 必须是 vip|vvip"})
        if tier == "vvip":
            if not self.store.vvip_enabled():
                return self._send(404, {"error": "not found"})
            if not github_user:
                return self._send(400, {"error": "vvip 需要 github_user"})
        status, _ = self.store.add_claim(ref, channel, tier,
                                         github_user or None)
        return self._send(200, {"ok": True, "ref": ref, "tier": tier,
                                "status": status})

    def _handle_pay_check(self):
        """按单号查申报：vip 已批准当场发凭证；vvip 已批准回邀请确认。"""
        if not self.store.pay.get("enabled"):
            return self._send(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self._send(400, {"error": "bad json"})
        ref = str(payload.get("ref") or "").strip()
        if not ref:
            return self._send(400, {"error": "ref required"})
        result = self.store.check_claim(ref)
        if result is None:
            return self._send(404, {"error": "unknown ref"})
        if result["status"] == "pending":
            return self._send(200, {"ok": True, "status": "pending",
                                    "tier": result.get("tier", "vip")})
        return self._send(200, {"ok": True, **result})


def quiz_n():
    """每轮题数：环境变量 VIP_QUIZ_N 可调，默认 3。"""
    import os
    try:
        return max(1, min(10, int(os.environ.get("VIP_QUIZ_N", DEFAULT_N))))
    except ValueError:
        return DEFAULT_N


def main(argv=None):
    ap = argparse.ArgumentParser(description="精华系列解锁服务（M3）")
    ap.add_argument("--data-dir", required=True, help="quiz/content-key/secret 所在目录")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT,
                    help="监听端口（默认 {}，nginx 反代到它）".format(DEFAULT_PORT))
    ap.add_argument("--host", default="127.0.0.1",
                    help="监听地址（默认只听本机回环，由 nginx 对外）")
    args = ap.parse_args(argv)

    data_dir = Path(args.data_dir)
    for name in ("quiz.json", "content-key"):
        if not (data_dir / name).is_file():
            print("错误：{} 缺 {} —— CI 的 Deploy vip unlock service 步骤"
                  "会 rsync 过来；手动安装见 README.md".format(data_dir, name))
            return 2

    Handler.store = Store(data_dir)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print("vip-unlock listening on {}:{} (data: {})".format(
        args.host, args.port, data_dir))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
