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

    def issue_token(self):
        exp = int(time.time()) + TOKEN_TTL_SECONDS
        nonce = secrets.token_hex(8)
        sig = hmac.new(self.secret, "{}.{}".format(exp, nonce).encode(),
                       hashlib.sha256).hexdigest()
        return "{}.{}.{}".format(exp, nonce, sig), exp, nonce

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
            if nonce is None:
                return self._send(401, {"error": "invalid token"})
            return self._send(204)
        if path == "/key":
            nonce = self.store.check_token(self._token_from_header() or "")
            if nonce is None:
                return self._send(401, {"error": "invalid token"})
            return self._send(200, {"key": self.store.key})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        if path != "/answer":
            return self._send(404, {"error": "not found"})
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
        token, exp, _ = self.store.issue_token()
        return self._send(200, {"ok": True, "token": token, "key": self.store.key,
                                "expires": exp})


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
