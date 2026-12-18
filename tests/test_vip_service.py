"""解锁服务（tools/vip-unlock-service/service.py）的端到端守卫。

M3 的锁就是这三件事：**答案不出服务、判分在服务、密钥凭 token 下发**。
这里在进程内起真服务（临时端口 + fixture 数据目录），把每条端点契约
都打一遍；限频与吊销这两条运维契约也钉住。

跑法与仓库其他测试一致（``pytest tests/``），无外部依赖——服务本身
就是 stdlib。
"""

from __future__ import annotations

import importlib.util
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

_QUIZ = {
    "version": 1, "pick": 2,
    "questions": [
        {"id": "q1", "stem": "s1", "options": ["a", "b", "c", "d"],
         "answer": 2, "explain": "e1", "source": "x"},
        {"id": "q2", "stem": "s2", "options": ["a", "b", "c", "d"],
         "answer": 0, "explain": "e2", "source": "y"},
        {"id": "q3", "stem": "s3", "options": ["a", "b", "c", "d"],
         "answer": 3, "explain": "e3", "source": "z"},
    ],
}
_KEY_HEX = "cd" * 32


def _load_service():
    tool = REPO / "tools" / "vip-unlock-service" / "service.py"
    spec = importlib.util.spec_from_file_location("vip_unlock_service", tool)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def service(tmp_path):
    """真起一个服务（临时端口），yield (base_url, data_dir, module)。"""
    mod = _load_service()
    data = tmp_path / "data"
    data.mkdir()
    (data / "quiz.json").write_text(json.dumps(_QUIZ), encoding="utf-8")
    (data / "content-key").write_text(_KEY_HEX + "\n", encoding="utf-8")

    mod.Handler.store = mod.Store(data)
    server = mod.ThreadingHTTPServer(("127.0.0.1", 0), mod.Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield "http://127.0.0.1:{}".format(port), data, mod
    server.shutdown()
    thread.join()


@pytest.fixture()
def service_paid(service):
    """爱发电已启用的同款服务（M4 支付链路）。"""
    base, data, mod = service
    (data / "afdian.json").write_text(json.dumps({
        "enabled": True, "user_id": "uid-test-123",
        "plan_id": "plan66", "url": "https://afdian.net/a/example",
    }), encoding="utf-8")
    mod.Handler.store = mod.Store(data)  # 重新装载（afdian 在 Store 构造时读）
    return base, data, mod


def _afdian_sign(user_id, order):
    import hashlib
    params = json.dumps(order, ensure_ascii=False, separators=(",", ":"))
    return hashlib.md5((user_id + params).encode("utf-8")).hexdigest()


def _get(url, token=None):
    req = urllib.request.Request(url)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read()
            return resp.status, (json.loads(body) if body else None)
    except urllib.error.HTTPError as exc:
        body = exc.read()
        return exc.code, (json.loads(body) if body else None)


def _post(url, payload):
    req = urllib.request.Request(url, method="POST",
                                 data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_healthz(service):
    base, _, _ = service
    status, body = _get(base + "/healthz")
    assert status == 200 and body == {"ok": True}


def test_quiz_has_no_answers(service):
    """答案与解析**绝不**随题下发——M3 的第一根支柱。"""
    base, _, _ = service
    status, body = _get(base + "/quiz")
    assert status == 200
    assert body["pick"] == 2 and len(body["questions"]) == 2
    for q in body["questions"]:
        assert "answer" not in q and "explain" not in q and "source" not in q, q


def test_answer_wrong_then_right(service):
    base, data, _ = service
    answers = {q["id"]: q["answer"]
               for q in json.loads((data / "quiz.json").read_text())["questions"]}
    status, body = _get(base + "/quiz")
    wrong_round = [{"id": q["id"], "choice": (answers[q["id"]] + 1) % 4}
                   for q in body["questions"]]
    status, body = _post(base + "/answer", {"round": wrong_round})
    assert status == 403 and body["ok"] is False and body["wrong"], body

    status, body = _get(base + "/quiz")
    right_round = [{"id": q["id"], "choice": answers[q["id"]]}
                   for q in body["questions"]]
    status, body = _post(base + "/answer", {"round": right_round})
    assert status == 200 and body["ok"] is True, body
    assert body["key"] == _KEY_HEX, "下发的密钥不是内容密钥"
    assert body["token"].count(".") == 2, "token 不是 exp.nonce.sig 三段式"


def test_key_and_check_require_valid_token(service):
    base, _, _ = service
    assert _get(base + "/key")[0] == 401
    assert _get(base + "/key", token="1.abc.deadbeef")[0] == 401
    assert _get(base + "/check")[0] == 401

    status, body = _get(base + "/quiz")
    status, granted = _post(base + "/answer", {"round": [
        {"id": q["id"], "choice": {"q1": 2, "q2": 0, "q3": 3}[q["id"]]}
        for q in body["questions"]]})
    assert status == 200
    token = granted["token"]
    assert _get(base + "/key", token=token) == (200, {"key": _KEY_HEX})
    assert _get(base + "/check", token=token)[0] == 204


def test_revoked_nonce_is_rejected(service):
    """吊销清单即刻生效——运维契约（README 的「吊销某个凭证」）。"""
    base, data, mod = service
    status, body = _get(base + "/quiz")
    _, granted = _post(base + "/answer", {"round": [
        {"id": q["id"], "choice": {"q1": 2, "q2": 0, "q3": 3}[q["id"]]}
        for q in body["questions"]]})
    token = granted["token"]
    nonce = token.split(".")[1]
    (data / "revoked.json").write_text(json.dumps([nonce]), encoding="utf-8")
    assert _get(base + "/key", token=token)[0] == 401, "吊销后仍能换密钥"


def test_rate_limit_trips(service):
    """/answer 每分钟每 IP 20 次——防爆破的闸必须真会关。"""
    base, data, _ = service
    codes = []
    for _ in range(mod_rate_limit() + 5):
        status, _ = _post(base + "/answer", {"round": [{"id": "q1", "choice": 0}]})
        codes.append(status)
    assert 429 in codes, "打满 {} 次都没触发限频".format(len(codes))
    assert codes.count(403) >= 1, "限频之前的请求应正常判分（403）"


def mod_rate_limit():
    return _load_service().RATE_LIMIT


# -- M4：支付链路 -----------------------------------------------------------

_ORDER = {"out_trade_no": "202612181200001", "user_id": "afdwuyou123",
          "plan_id": "plan66", "status": "success", "month": 1,
          "total_amount": "1000.00", "show_amount": "1000.00",
          "remark": "", "redeem_id": "", "discount": "0.00"}

_ALL_ANSWERS = {"q1": 2, "q2": 0, "q3": 3}


def test_webhook_disabled_returns_404(service):
    """爱发电未配置时支付端点整体下线（M3 行为不变）。"""
    base, _, _ = service
    assert _post(base + "/afdian/webhook", {"sign": "x", "data": {"orders": []}})[0] == 404
    assert _get(base + "/afdian/lookup?afdian_id=x")[0] == 404
    assert _post(base + "/afdian/redeem", {"code": "VIP-AAAAA-BBBBB"})[0] == 404


def test_answer_without_payment_still_full_token(service):
    """未启用支付时，答题全对仍直接发全权 token（M3 行为）。"""
    base, _, _ = service
    status, granted = _post(base + "/answer", {"round": [
        {"id": q, "choice": c} for q, c in _ALL_ANSWERS.items()
        if q in ("q1", "q2")]})
    assert status == 200 and granted["token"] and granted["key"]
    assert not granted.get("payment_required")


def _quiz_and_pass(base, expect_payment):
    status, body = _get(base + "/quiz")
    round_ = [{"id": q["id"], "choice": _ALL_ANSWERS[q["id"]]}
              for q in body["questions"]]
    status, granted = _post(base + "/answer", {"round": round_})
    assert status == 200
    assert granted.get("payment_required") is expect_payment
    return granted


def test_answer_with_payment_requires_payment(service_paid):
    """M4 核心分流：答题通过只发资格凭证，换不来密钥。"""
    base, _, mod = service_paid
    granted = _quiz_and_pass(base, expect_payment=True)
    assert granted["payment_url"].startswith("https://afdian.net/")
    nonce = mod.Handler.store.check_token(granted["eligibility"])
    assert nonce and nonce.startswith("elig"), "资格凭证应带 elig 前缀"
    # 回归:随机全权 nonce 首字符是 e 时不得被误判(上线首周的真 bug)
    assert mod.Handler.store.is_full_nonce("e" + "0" * 16), (
        "e 开头的随机 nonce 被误判成资格凭证——1/16 的全权凭证会随机失效")
    assert _get(base + "/key", token=granted["eligibility"])[0] == 401, \
        "资格凭证换到了密钥——资格闸失效!"


def test_webhook_issues_code_idempotently(service_paid):
    base, data, mod = service_paid
    sign = _afdian_sign("uid-test-123", _ORDER)
    payload = {"ec": 200, "sign": sign, "data": {"orders": [_ORDER]}}
    status, body = _post(base + "/afdian/webhook", payload)
    assert status == 200 and len(body["codes"]) == 1, body
    code = body["codes"][0]
    # 幂等：同订单重推拿同一个码
    status, body2 = _post(base + "/afdian/webhook", payload)
    assert body2["codes"] == [code]
    # 落盘
    assert code in json.loads(
        (data / "codes.json").read_text())["codes"]


def test_webhook_rejects_bad_sign_and_other_plans(service_paid):
    base, _, _ = service_paid
    # 假签名
    bad = {"ec": 200, "sign": "0" * 32, "data": {"orders": [_ORDER]}}
    assert _post(base + "/afdian/webhook", bad)[0] == 403
    # 非目标方案：验签通过但不发码
    other = dict(_ORDER, out_trade_no="other1", plan_id="plan77")
    sign = _afdian_sign("uid-test-123", other)
    status, body = _post(base + "/afdian/webhook",
                         {"ec": 200, "sign": sign,
                          "data": {"orders": [other]}})
    assert status == 200 and body["codes"] == []


def test_lookup_and_redeem_full_flow(service_paid):
    """领码 → 兑换 → 全权凭证可换密钥；码一次性；水印可还原码。"""
    base, data, mod = service_paid
    sign = _afdian_sign("uid-test-123", _ORDER)
    _, issued = _post(base + "/afdian/webhook",
                      {"ec": 200, "sign": sign, "data": {"orders": [_ORDER]}})
    code = issued["codes"][0]

    # 买家凭爱发电 ID 领码
    status, body = _get(base + "/afdian/lookup?afdian_id=afdwuyou123")
    assert status == 200 and code in body["codes"]

    # 兑换 → 全权 token + 密钥 + 水印
    status, granted = _post(base + "/afdian/redeem", {"code": code})
    assert status == 200 and granted["ok"]
    assert _get(base + "/key", token=granted["token"]) == (200, {"key": _KEY_HEX}), \
        "兑换的 token 换不到密钥——不是全权凭证"

    # 水印零宽编码可还原出码（溯源的根）
    wm = granted["watermark"]
    bits = "".join({"​": "0", "‌": "1"}[ch] for ch in wm)
    assert bytes(int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)
                 ).decode("utf-8") == code

    # 码一次性：重兑 409；未知码 404
    assert _post(base + "/afdian/redeem", {"code": code})[0] == 409
    assert _post(base + "/afdian/redeem", {"code": "VIP-ZZZZZ-ZZZZZ"})[0] == 404

    # codes.json 里的绑定可溯源：nonce ↔ code
    saved = json.loads((data / "codes.json").read_text())["codes"][code]
    nonce = granted["token"].split(".")[1]
    assert saved["redeemed"]["nonce"] == nonce


def test_wrong_answers_then_payment_flow_still_gated(service_paid):
    """资格闸之外的原样保留：答错仍 403。"""
    base, _, _ = service_paid
    status, body = _get(base + "/quiz")
    bad = [{"id": q["id"], "choice": (_ALL_ANSWERS[q["id"]] + 1) % 4}
           for q in body["questions"]]
    status, body = _post(base + "/answer", {"round": bad})
    assert status == 403 and body["wrong"]


# -- M4'：收款码直付（无兑换码，批准后当场可看，会话内有效） ----------------

@pytest.fixture()
def service_pay(service):
    """收款码直付启用（pay.json enabled）。"""
    base, data, mod = service
    (data / "pay.json").write_text(json.dumps({"enabled": True}), encoding="utf-8")
    mod.Handler.store = mod.Store(data)
    return base, data, mod


def test_pay_disabled_endpoints_404(service):
    base, _, _ = service
    assert _post(base + "/pay/claim", {"channel": "alipay", "ref": "R1"})[0] == 404
    assert _post(base + "/pay/check", {"ref": "R1"})[0] == 404


def test_pay_claim_then_pending_then_approved(service_pay):
    """申报 → 未批准 pending → 人工改文件批准 → 查询当场发会话凭证。"""
    base, data, mod = service_pay
    status, body = _post(base + "/pay/claim",
                         {"channel": "alipay", "ref": "202612189999"})
    assert status == 200 and body["ref"] == "202612189999"
    assert body["status"] == "pending" and body["tier"] == "vip"
    # 重复申报幂等，不覆盖
    status, body2 = _post(base + "/pay/claim",
                          {"channel": "wechat", "ref": "202612189999"})
    assert body2["status"] == "pending"

    # 未批准 → 查询返回 pending
    status, body = _post(base + "/pay/check", {"ref": "202612189999"})
    assert status == 200 and body["status"] == "pending"
    assert "token" not in body, "未批准就发了凭证!"

    # 站长批准 = 服务器上改 claims.json（README 运维模式）
    saved = json.loads((data / "claims.json").read_text())
    saved["claims"]["202612189999"]["approved"] = True
    (data / "claims.json").write_text(json.dumps(saved, ensure_ascii=False))

    status, body = _post(base + "/pay/check", {"ref": "202612189999"})
    assert status == 200 and body["status"] == "approved"
    assert body["key"] == _KEY_HEX and body["token"].count(".") == 2
    assert _get(base + "/key", token=body["token"]) == (200, {"key": _KEY_HEX}), \
        "付款凭证换不到密钥"

    # 水印可还原出单号（溯源）
    bits = "".join({"​": "0", "‌": "1"}[ch] for ch in body["watermark"])
    assert bytes(int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)
                 ).decode("utf-8") == "202612189999"


def test_pay_claim_validation(service_pay):
    base, _, _ = service_pay
    assert _post(base + "/pay/claim", {"channel": "unionpay", "ref": "R"})[0] == 400
    assert _post(base + "/pay/claim", {"channel": "alipay", "ref": ""})[0] == 400
    assert _post(base + "/pay/check", {"ref": "不存在的单号"})[0] == 404


# -- vvip：工程项目开发（GitHub 私仓 + Organization 邀请） -------------------

@pytest.fixture()
def service_vvip(service_pay):
    base, data, mod = service_pay
    (data / "vvip.json").write_text(json.dumps(
        {"enabled": True, "org": "growduai"}), encoding="utf-8")
    mod.Handler.store = mod.Store(data)
    return base, data, mod


def test_vvip_claim_requires_github_user(service_vvip):
    """vvip 申报必须带 GitHub 用户名——批准后的交付物是发给它的邀请。"""
    base, _, _ = service_vvip
    assert _post(base + "/pay/claim", {"channel": "alipay", "ref": "V1",
                                       "tier": "vvip"})[0] == 400
    status, body = _post(base + "/pay/claim",
                         {"channel": "alipay", "ref": "V1", "tier": "vvip",
                          "github_user": "someone"})
    assert status == 200 and body["tier"] == "vvip"


def test_vvip_disabled_when_flag_off(service_pay):
    """pay.json 没开 vvip 时，tier=vvip 整层 404。"""
    base, _, _ = service_pay
    assert _post(base + "/pay/claim", {"channel": "alipay", "ref": "V2",
                                       "tier": "vvip",
                                       "github_user": "someone"})[0] == 404


def test_vvip_check_approved_returns_invite_info_not_token(service_vvip):
    """vvip 批准后不发凭证——交付物是 Organization 邀请，回 org 与用户名。"""
    base, data, _ = service_vvip
    _post(base + "/pay/claim", {"channel": "alipay", "ref": "V3",
                                "tier": "vvip", "github_user": "someone"})
    saved = json.loads((data / "claims.json").read_text())
    saved["claims"]["V3"]["approved"] = True
    (data / "claims.json").write_text(json.dumps(saved, ensure_ascii=False))
    status, body = _post(base + "/pay/check", {"ref": "V3"})
    assert status == 200 and body["status"] == "approved" and body["tier"] == "vvip"
    assert body["org"] == "growduai" and body["github_user"] == "someone"
    assert "token" not in body, "vvip 批准不该发内容密钥——它的解锁物是 GitHub 邀请"
