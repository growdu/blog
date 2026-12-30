"""微信公众号草稿上传完整测试套件（本地假微信 HTTP 服务，不碰真网络、不拉 Chrome）。

覆盖：
- 配置初始化（600 权限 + 固定主机名绑定）、非授权机器拦截、日志/异常脱敏；
- 图片转码压缩（≤1MB）、SVG 拒绝、自动生成 900×383 确定性封面卡、单轮去重；
- 真实 ``WeChatClient`` 对本地假微信接口：``stable_token`` 缓存与过期重试、
  multipart ``media`` 字段、分页 ``draft/batchget``、WAF 501 识别、超时不重发、配额熔断；
- 标题顺序模板（``{合集}｜{系列}.{序号} {标题}``）与超 64 字裁剪；
- 端到端一键 ``--sync``：dry-run 零写入 → 首次上传（自动封面 + mermaid + 本地图 +
  隔离自动 commit + 通知）→ 重跑零写调用（含 mermaid 重渲不变性）→ 改稿就地更新 →
  WAF 501 回退新建 → 远端人工编辑保护 → 超时 ``pending`` + ``--resume`` 自愈不重复建稿。
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

REPO = Path(__file__).resolve().parent.parent
TOOLS_DIR = REPO / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from wechat_upload.client import (  # noqa: E402
    WeChatAmbiguousError,
    WeChatAPIError,
    WeChatClient,
    WeChatQuotaError,
    WeChatWAFBlockedError,
)
from wechat_upload.config import (  # noqa: E402
    AccountConfig,
    ConfigError,
    check_fixed_machine,
    load_account_config,
    redact_secrets,
    scaffold_config,
)
from wechat_upload.images import (  # noqa: E402
    COVER_HEIGHT,
    COVER_WIDTH,
    ImagePrepareError,
    ImageUploader,
    generate_cover_card,
    prepare_body_image,
)
from wechat_upload.ledger import LedgerStore, validate_ledger_dir  # noqa: E402
from wechat_upload.payload import parse_title_parts, trim_wechat_title  # noqa: E402
from wechat_upload.upload import UploadOptions, run_upload  # noqa: E402


@pytest.fixture(autouse=True)
def no_real_mermaid_cli(monkeypatch):
    """防止测试意外拉起真实的 mermaid-cli / Chrome。"""
    import wechat_export.diagrams as diagrams_mod

    def _forbidden(*_args, **_kwargs):
        pytest.fail("测试不允许调用真实 mermaid-cli，请注入假 diagram_runner")

    monkeypatch.setattr(diagrams_mod, "default_runner", _forbidden)


def _load_upload_cli():
    spec = importlib.util.spec_from_file_location(
        "upload_wechat_draft_cli", TOOLS_DIR / "upload-wechat-draft.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_png_bytes(size=(40, 40), color=(30, 120, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


class FakeWeChatState:
    """本地假微信服务端状态机，记录每一次调用并支持注入故障。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.token_counter = 0
        self.current_token = ""
        self.force_expire_next = False
        self.drafts: dict[
            str, dict[str, Any]
        ] = {}  # media_id -> {article, update_time}
        self.next_draft_seq = 1
        self.next_img_seq = 1
        self.next_cover_seq = 1
        self.fail_add_errcode: int | None = None
        self.timeout_add_and_still_create = False
        self.waf_block_update = False
        self.notifications: list[dict[str, Any]] = []

    def count_calls(self, path: str) -> int:
        return sum(1 for p, _ in self.calls if p == path)


@pytest.fixture
def fake_wechat():
    state = FakeWeChatState()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt, *_args):
            pass

        def _reply_json(self, obj: dict[str, Any], status: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)
            length = int(self.headers.get("Content-Length") or 0)
            raw_body = self.rfile.read(length) if length else b""

            if path == "/notify":
                data = json.loads(raw_body.decode("utf-8"))
                with state.lock:
                    state.notifications.append(data)
                self._reply_json({"ok": True})
                return

            if path == "/cgi-bin/stable_token":
                body = json.loads(raw_body.decode("utf-8"))
                with state.lock:
                    state.calls.append((path, body))
                    if not body.get("secret"):
                        self._reply_json(
                            {"errcode": 41004, "errmsg": "appsecret missing"}
                        )
                        return
                    state.token_counter += 1
                    state.current_token = f"tok-{state.token_counter}-SECRETVAL"
                    self._reply_json(
                        {"access_token": state.current_token, "expires_in": 7200}
                    )
                return

            # 其余接口都必须带 query 参数 access_token
            token = (query.get("access_token") or [""])[0]
            with state.lock:
                if not token or token != state.current_token:
                    self._reply_json({"errcode": 40001, "errmsg": "invalid credential"})
                    return
                if state.force_expire_next:
                    state.force_expire_next = False
                    self._reply_json(
                        {"errcode": 42001, "errmsg": "access_token expired"}
                    )
                    return

            if path == "/cgi-bin/media/uploadimg":
                assert b'name="media"' in raw_body
                with state.lock:
                    idx = state.next_img_seq
                    state.next_img_seq += 1
                    state.calls.append((path, {"bytes": len(raw_body)}))
                self._reply_json(
                    {"url": f"https://mmbiz.qpic.cn/mmbiz_png/mock-{idx}/0"}
                )
                return

            if path == "/cgi-bin/material/add_material":
                assert b'name="media"' in raw_body
                assert (query.get("type") or [""])[0] == "image"
                with state.lock:
                    idx = state.next_cover_seq
                    state.next_cover_seq += 1
                    state.calls.append((path, {"bytes": len(raw_body)}))
                self._reply_json(
                    {
                        "media_id": f"cover-mid-{idx}",
                        "url": f"https://mmbiz.qpic.cn/cover-{idx}",
                    }
                )
                return

            if path == "/cgi-bin/draft/batchget":
                body = json.loads(raw_body.decode("utf-8"))
                offset = int(body.get("offset") or 0)
                count = int(body.get("count") or 20)
                with state.lock:
                    state.calls.append((path, body))
                    all_items = [
                        {
                            "media_id": mid,
                            "update_time": rec["update_time"],
                            "content": {
                                "news_item": [
                                    {
                                        "title": rec["article"].get("title", ""),
                                        "content_source_url": rec["article"].get(
                                            "content_source_url", ""
                                        ),
                                    }
                                ]
                            },
                        }
                        for mid, rec in sorted(state.drafts.items())
                    ]
                page = all_items[offset : offset + count]
                self._reply_json(
                    {
                        "total_count": len(all_items),
                        "item_count": len(page),
                        "item": page,
                    }
                )
                return

            if path == "/cgi-bin/draft/add":
                body = json.loads(raw_body.decode("utf-8"))
                article = body["articles"][0]
                with state.lock:
                    state.calls.append((path, body))
                    if state.fail_add_errcode is not None:
                        code = state.fail_add_errcode
                        state.fail_add_errcode = None
                        self._reply_json(
                            {"errcode": code, "errmsg": "injected failure"}
                        )
                        return
                    mid = f"draft-mid-{state.next_draft_seq}"
                    state.next_draft_seq += 1
                    state.drafts[mid] = {
                        "article": article,
                        "update_time": int(time.time()),
                    }
                    simulate_timeout = state.timeout_add_and_still_create
                    state.timeout_add_and_still_create = False
                if simulate_timeout:
                    # 模拟草稿已在微信建成，但响应超时（客户端只看到 504 / 超时）
                    self.send_response(504)
                    self.end_headers()
                    return
                self._reply_json({"media_id": mid})
                return

            if path == "/cgi-bin/draft/update":
                body = json.loads(raw_body.decode("utf-8"))
                mid = body["media_id"]
                article = body["articles"]
                with state.lock:
                    state.calls.append((path, body))
                    if state.waf_block_update:
                        state.waf_block_update = False
                        html = b"<html><title>waf.tencent.com</title>501 Blocked</html>"
                        self.send_response(501)
                        self.send_header("Content-Type", "text/html")
                        self.send_header("Content-Length", str(len(html)))
                        self.end_headers()
                        self.wfile.write(html)
                        return
                    if mid not in state.drafts:
                        self._reply_json(
                            {"errcode": 40007, "errmsg": "invalid media_id"}
                        )
                        return
                    state.drafts[mid] = {
                        "article": article,
                        "update_time": int(time.time()),
                    }
                self._reply_json({"errcode": 0, "errmsg": "ok"})
                return

            self._reply_json({"errcode": 404, "errmsg": f"unknown {path}"}, status=404)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        yield base, state
    finally:
        server.shutdown()
        server.server_close()


def _make_git_blog_repo(tmp_path: Path) -> Path:
    """建一个带知识树、本地图片、mermaid 图与 git 仓库的最小真实结构。"""
    repo = tmp_path / "blog"
    (repo / "_config.yml").parent.mkdir(parents=True, exist_ok=True)
    (repo / "_config.yml").write_text(
        "url: https://growdu.cn\nroot: /\n", encoding="utf-8"
    )

    # 知识树：demo 合集 -> L1 系列 -> 2 篇 published + 1 篇 draft
    kbase = repo / "data" / "knowledge" / "content"
    for sub in ("collections", "series", "documents"):
        (kbase / sub).mkdir(parents=True, exist_ok=True)
    (kbase / "collections.json").write_text(
        json.dumps(
            {
                "items": [
                    {
                        "id": "demo",
                        "file": "collections/demo.json",
                        "order": 1,
                        "status": "active",
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (kbase / "collections" / "demo.json").write_text(
        json.dumps(
            {
                "id": "demo",
                "title": "演示合集",
                "status": "active",
                "series_order": ["L1"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (kbase / "series" / "demo-L1.json").write_text(
        json.dumps(
            {
                "id": "L1",
                "collection_id": "demo",
                "title": "起步系列",
                "status": "active",
                "order": 1,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (kbase / "documents" / "demo-L1.json").write_text(
        json.dumps(
            {
                "series_id": "L1",
                "collection_id": "demo",
                "items": [
                    {
                        "id": "demo-L1-01",
                        "title": "01 第一篇",
                        "source": "docs/source-tracks/demo/L1/01-one.md",
                        "permalink": "/2026/12/14/source-tracks/demo/L1/01-one/",
                        "order": 10,
                        "status": "published",
                    },
                    {
                        "id": "demo-L1-02",
                        "title": "02 第二篇",
                        "source": "docs/source-tracks/demo/L1/02-two.md",
                        "permalink": "/2026/12/14/source-tracks/demo/L1/02-two/",
                        "order": 20,
                        "status": "published",
                    },
                    {
                        "id": "demo-L1-03",
                        "title": "03 草稿未发布",
                        "source": "docs/source-tracks/demo/L1/03-draft.md",
                        "permalink": "/2026/12/14/source-tracks/demo/L1/03-draft/",
                        "order": 30,
                        "status": "draft",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    art_dir = repo / "docs" / "source-tracks" / "demo" / "L1"
    art_dir.mkdir(parents=True, exist_ok=True)
    (art_dir / "arch.png").write_bytes(_make_png_bytes((120, 80), (40, 140, 220)))
    (art_dir / "01-one.md").write_text(
        "---\n"
        "description: 第一篇导语说明。\n"
        "---\n\n"
        "# 01 第一篇\n\n"
        "正文里有一张本地图：\n\n"
        "![架构图](arch.png)\n\n"
        "还有一张流程图：\n\n"
        "```mermaid\n"
        "graph LR\n"
        "  A --> B\n"
        "```\n\n"
        "外链 [示例站点](https://example.org/docs)。\n",
        encoding="utf-8",
    )
    (art_dir / "02-two.md").write_text(
        "---\n"
        "description: 第二篇导语。\n"
        "---\n\n"
        "# 02 第二篇\n\n"
        "```sql\n"
        "CREATE TABLE demo (id int);\n"
        "```\n",
        encoding="utf-8",
    )
    (art_dir / "03-draft.md").write_text(
        "# 03 草稿未发布\n\n尚未完成。\n", encoding="utf-8"
    )

    # 建真实 git 仓库（含 .gitignore 排除 .wechat-export/）
    (repo / ".gitignore").write_text(".wechat-export/\n", encoding="utf-8")
    # `git init -b <branch>` 需要 git ≥ 2.28；老版本统用 init + symbolic-ref 等价替代
    for cmd in (
        ("init",),
        ("symbolic-ref", "HEAD", "refs/heads/master"),
        ("config", "user.name", "Tester"),
        ("config", "user.email", "tester@example.com"),
        ("add", "-A"),
        ("commit", "-m", "init"),
    ):
        res = subprocess.run(
            ["git", "-C", str(repo), *cmd], capture_output=True, text=True
        )
        assert res.returncode == 0, res.stderr
    return repo


# --- 1. 配置、固定机器与脱敏 ----------------------------------------------------


def test_scaffold_config_sets_600_mode_and_fixed_host_guard(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    cfg_path = scaffold_config(str(repo), "growdu", allowed_host="my-upload-mac.local")
    assert Path(cfg_path).is_file()
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(cfg_path).st_mode) == 0o600

    cfg = load_account_config(
        str(repo),
        account_alias="growdu",
        require_credentials=False,
        env={"WECHAT_APPID": "wx1234567890", "WECHAT_APPSECRET": "super-secret-xyz"},
    )
    assert cfg.alias == "growdu"
    assert cfg.allowed_hosts == ("my-upload-mac.local",)
    assert "super-secret-xyz" not in repr(cfg)

    # 短主机名和全主机名都放行，其它机器直接拒绝
    check_fixed_machine(cfg.allowed_hosts, current_host="my-upload-mac")
    check_fixed_machine(cfg.allowed_hosts, current_host="my-upload-mac.local")
    with pytest.raises(ConfigError, match="固定机器保护"):
        check_fixed_machine(cfg.allowed_hosts, current_host="random-laptop")

    leaked = (
        "POST https://api.weixin.qq.com/x?access_token=abc123456&k=super-secret-xyz"
    )
    clean = redact_secrets(leaked, cfg.secret_values())
    assert "abc123456" not in clean and "super-secret-xyz" not in clean

    # 纯离线预检（load_secrets=False）：不读凭据内容，值不进内存，但能判断「已配置」
    # 仓库里即使躺着一个未被引用的凭据文件，也绝不会被静默读取
    legacy = repo / "weixin"
    legacy.mkdir()
    (legacy / "secrets.json").write_text(
        json.dumps(
            {"appid": "wxLEGACYLEGACY", "appsecret": "legacy-should-not-be-read"}
        ),
        encoding="utf-8",
    )
    peeked_dir = tmp_path / "peek"
    peeked_dir.mkdir()
    (peeked_dir / "ref.json").write_text("{}", encoding="utf-8")
    offline = load_account_config(
        str(peeked_dir),
        account_alias="growdu",
        config_path=str(peeked_dir / "ref.json"),
        require_credentials=False,
        load_secrets=False,
        env={},
    )
    assert not offline.has_credentials and not offline.secrets_loaded
    assert offline.masked_appid == "(未配置)"

    # 显式引用（--init-config 写入的 secrets_file）才读取，且读取后标记为已载入
    (peeked_dir / "ref.json").write_text(
        json.dumps(
            {
                "accounts": {
                    "growdu": {
                        "secrets_file": str(legacy / "secrets.json"),
                        "allowed_hosts": ["fixed-upload-box"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    explicit = load_account_config(
        str(peeked_dir),
        account_alias="growdu",
        config_path=str(peeked_dir / "ref.json"),
        env={},
    )
    assert explicit.has_credentials and explicit.secrets_loaded
    assert explicit.appid == "wxLEGACYLEGACY"
    explicit_offline = load_account_config(
        str(peeked_dir),
        account_alias="growdu",
        config_path=str(peeked_dir / "ref.json"),
        load_secrets=False,
        env={},
    )
    assert explicit_offline.has_credentials and not explicit_offline.secrets_loaded
    assert explicit_offline.appsecret == ""

    # 引用了不存在的凭据文件 → 明确报错，而不是悄悄去别处找
    (peeked_dir / "ref.json").write_text(
        json.dumps({"accounts": {"growdu": {"secrets_file": "nope/missing.json"}}}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="引用的凭据文件不存在"):
        load_account_config(
            str(peeked_dir),
            account_alias="growdu",
            config_path=str(peeked_dir / "ref.json"),
            env={},
        )


# --- 2. 标题模板与裁剪 ----------------------------------------------------------


def test_title_parsing_and_trimming_preserves_collection_and_order():
    t = "PostgreSQL 源码内核｜L13.19 CREATE_REPLICATION_SLOT 端到端源码分析：从 SQL 到 snapbuild 状态机的完整链路"
    col, order, core = parse_title_parts(t)
    assert col == "PostgreSQL 源码内核"
    assert order == "L13.19"
    assert core.startswith("CREATE_REPLICATION_SLOT")

    trimmed, did_trim = trim_wechat_title(t, max_chars=64)
    assert did_trim is True
    assert len(trimmed) <= 64
    assert trimmed.startswith("PostgreSQL 源码内核｜L13.19 ")
    assert "：" not in trimmed


# --- 3. 图片转码压缩与确定性自动封面卡 -----------------------------------------


def test_image_preparation_and_deterministic_cover_card(tmp_path):
    # WebP 自动转 JPG/PNG
    webp_path = tmp_path / "pic.webp"
    Image.new("RGB", (200, 120), (80, 160, 90)).save(webp_path, format="WEBP")
    prep = prepare_body_image(str(webp_path))
    assert prep.filename.endswith((".jpg", ".png"))
    assert len(prep.data) <= 1024 * 1024

    # 超大图片压缩到目标上限以内
    big_path = tmp_path / "huge.png"
    rng = os.urandom(800 * 600 * 3)
    Image.frombytes("RGB", (800, 600), rng).save(big_path, format="PNG")
    assert big_path.stat().st_size > 1024 * 1024
    prep_big = prepare_body_image(str(big_path))
    assert len(prep_big.data) <= 1024 * 1024

    # SVG 拒绝
    svg_path = tmp_path / "vec.svg"
    svg_path.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg"></svg>', encoding="utf-8"
    )
    with pytest.raises(ImagePrepareError, match="不支持 SVG"):
        prepare_body_image(str(svg_path))

    # 自动封面卡：标准 900×383 JPEG 且确定性一致
    c1 = generate_cover_card(
        "PostgreSQL 源码内核",
        "L14.01",
        "逻辑复制：从 WAL 到行级变更",
        collection_id="postgresql",
    )
    c2 = generate_cover_card(
        "PostgreSQL 源码内核",
        "L14.01",
        "逻辑复制：从 WAL 到行级变更",
        collection_id="postgresql",
    )
    assert c1.sha256 == c2.sha256 and c1.data == c2.data
    with Image.open(io.BytesIO(c1.data)) as im:
        assert im.size == (COVER_WIDTH, COVER_HEIGHT)


# --- 4. WeChatClient 对本地假微信服务 -------------------------------------------


def test_wechat_client_token_retry_pagination_waf_timeout_and_quota(fake_wechat):
    api_base, state = fake_wechat
    cfg = AccountConfig(
        alias="growdu",
        appid="wx1111222233334444",
        appsecret="top-secret-999999",
        api_base=api_base,
    )
    client = WeChatClient(cfg)

    # token 缓存 + 过期自动刷新一次重试
    img_bytes = _make_png_bytes()
    url1 = client.upload_body_image(img_bytes, "a.png")
    assert url1.startswith("https://mmbiz.qpic.cn/")
    assert state.token_counter == 1

    state.force_expire_next = True
    url2 = client.upload_body_image(img_bytes, "b.png")
    assert url2.startswith("https://mmbiz.qpic.cn/")
    assert state.token_counter == 2

    # ImageUploader 单轮去重
    uploader = ImageUploader(client)
    prep = prepare_body_image_from_bytes(img_bytes)
    calls_before = state.count_calls("/cgi-bin/media/uploadimg")
    assert uploader.upload_body(prep) == uploader.upload_body(prep)
    assert state.count_calls("/cgi-bin/media/uploadimg") == calls_before + 1

    # 分页 batchget
    for i in range(5):
        client.add_draft(
            {"title": f"T{i}", "content": "<p>x</p>", "thumb_media_id": "c1"}
        )
    listed = client.list_drafts(page_size=2)
    assert len(listed) == 5

    # WAF 501 识别
    state.waf_block_update = True
    with pytest.raises(WeChatWAFBlockedError):
        client.update_draft(
            listed[0].media_id, {"title": "T0", "content": "CREATE TABLE t(a int);"}
        )

    # draft/add 504 超时不重试（只调用 1 次）
    add_before = state.count_calls("/cgi-bin/draft/add")
    state.timeout_add_and_still_create = True
    with pytest.raises(WeChatAmbiguousError):
        client.add_draft(
            {"title": "Timeout", "content": "<p>x</p>", "thumb_media_id": "c1"}
        )
    assert state.count_calls("/cgi-bin/draft/add") == add_before + 1

    # 业务错不泄露凭据
    state.fail_add_errcode = 45003
    with pytest.raises(WeChatAPIError) as exc_info:
        client.add_draft(
            {"title": "TooLong", "content": "<p>x</p>", "thumb_media_id": "c1"}
        )
    assert "top-secret-999999" not in str(exc_info.value)
    assert "SECRETVAL" not in str(exc_info.value)

    # 配额保护
    tiny_client = WeChatClient(cfg, max_api_calls=1)
    tiny_client.get_stable_token()
    with pytest.raises(WeChatQuotaError):
        tiny_client.list_drafts()


def prepare_body_image_from_bytes(data: bytes):
    from wechat_upload.images import PreparedImage

    return PreparedImage(
        data=data,
        filename="x.png",
        sha256=hashlib.sha256(data).hexdigest(),
        content_type="image/png",
    )


# --- 5. 端到端一键上传：dry-run、上传、自动 commit、重跑跳过、更新、WAF、超时自愈 ---


def test_end_to_end_one_command_sync_lifecycle(tmp_path, fake_wechat):
    api_base, state = fake_wechat
    repo = _make_git_blog_repo(tmp_path)

    # 假 mermaid 渲染器：可通过开关产出不同像素字节，验证重渲不算更新
    mermaid_color = [(20, 40, 60)]

    def fake_diagram_runner(_source: str, out_file: str, offline: bool = False):
        Path(out_file).write_bytes(_make_png_bytes((120, 60), mermaid_color[0]))
        return True, ""

    cfg = AccountConfig(
        alias="growdu",
        appid="wx9999888877776666",
        appsecret="my-very-secret-key",
        author="内核源码笔记",
        allowed_hosts=("fixed-upload-box",),
        notify_channel="webhook",
        notify_key=f"{api_base}/notify",
        api_base=api_base,
    )

    # 0. 非固定机器尝试 --upload → 直接拦截，零微信调用
    denied = run_upload(
        str(repo),
        cfg,
        UploadOptions(
            sync=True,
            upload=True,
            yes=True,
            skip_sync_check=True,
            diagram_runner=fake_diagram_runner,
        ),
        current_host="wrong-machine",
    )
    assert denied.fatal_errors and "固定机器保护" in denied.fatal_errors[0]
    assert len(state.calls) == 0

    # 1. 默认 dry-run（--sync 不带 --upload）：列出 2 篇计划，零写接口调用，零台账改动
    dry = run_upload(
        str(repo),
        cfg,
        UploadOptions(
            sync=True,
            upload=False,
            skip_sync_check=True,
            diagram_runner=fake_diagram_runner,
        ),
        current_host="fixed-upload-box",
    )
    assert not dry.fatal_errors
    assert dry.counts()["planned"] == 2
    assert [o.title for o in dry.outcomes] == [
        "演示合集｜L1.01 第一篇",
        "演示合集｜L1.02 第二篇",
    ]
    assert state.count_calls("/cgi-bin/draft/add") == 0
    assert not (repo / "data" / "wechat").exists()

    # 制造无关的已暂存和未暂存修改，验证自动 commit 绝不夹带
    (repo / "unrelated.txt").write_text("do not commit\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "unrelated.txt"], check=True)
    (repo / "unstaged.txt").write_text("still dirty\n", encoding="utf-8")

    # 2. 一键上传：新建 2 篇草稿 + 自动生成封面 + 自动隔离 commit 台账 + 推送手机通知
    report_file = tmp_path / "run1-report.json"
    r1 = run_upload(
        str(repo),
        cfg,
        UploadOptions(
            sync=True,
            upload=True,
            yes=True,
            skip_sync_check=True,
            report_path=str(report_file),
            diagram_runner=fake_diagram_runner,
        ),
        current_host="fixed-upload-box",
    )
    assert not r1.fatal_errors
    assert r1.counts()["added"] == 2
    assert r1.commit_sha
    assert validate_ledger_dir(str(repo)) == []
    assert len(state.notifications) == 1

    # 检查发给微信的正文：全替换为 mmbiz URL，无 assets/ 残留，无重复 H1，含阅读原文
    first_mid = r1.outcomes[0].media_id
    assert first_mid
    sent_first = state.drafts[first_mid]["article"]
    assert sent_first["title"] == "演示合集｜L1.01 第一篇"
    assert sent_first["author"] == "内核源码笔记"
    assert (
        sent_first["content_source_url"]
        == "https://growdu.cn/2026/12/14/source-tracks/demo/L1/01-one/"
    )
    assert "assets/" not in sent_first["content"]
    assert "https://mmbiz.qpic.cn/" in sent_first["content"]
    assert "<h1>" not in sent_first["content"]
    assert "参考链接" in sent_first["content"]

    # 自动 commit 只包含台账文件，不夹带 unrelated.txt
    committed = subprocess.run(
        ["git", "-C", str(repo), "show", "--pretty=format:", "--name-only", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert [x for x in committed if x.strip()] == [
        "data/wechat/drafts/growdu/demo-L1.json"
    ]

    # 报告文件里绝无凭据和 token
    report_text = report_file.read_text(encoding="utf-8")
    assert "my-very-secret-key" not in report_text
    assert "SECRETVAL" not in report_text

    # 3. 再次一键运行（快车道跳过）：零图片上传、零 draft 写调用
    imgs_before = state.count_calls("/cgi-bin/media/uploadimg")
    adds_before = state.count_calls("/cgi-bin/draft/add")
    r2 = run_upload(
        str(repo),
        cfg,
        UploadOptions(
            sync=True,
            upload=True,
            yes=True,
            skip_sync_check=True,
            diagram_runner=fake_diagram_runner,
        ),
        current_host="fixed-upload-box",
    )
    assert r2.counts()["skipped"] == 2 and r2.counts()["added"] == 0
    assert state.count_calls("/cgi-bin/media/uploadimg") == imgs_before
    assert state.count_calls("/cgi-bin/draft/add") == adds_before

    # 4. 清掉 mermaid 缓存并用不同像素颜色重渲 + --recheck-all：content_sha256 不变 → 仍然跳过！
    cache_root = repo / ".wechat-export" / "cache"
    if cache_root.exists():
        for png in cache_root.rglob("*.png"):
            png.unlink()
    mermaid_color[0] = (200, 100, 10)
    r3 = run_upload(
        str(repo),
        cfg,
        UploadOptions(
            sync=True,
            upload=True,
            yes=True,
            recheck_all=True,
            skip_sync_check=True,
            diagram_runner=fake_diagram_runner,
        ),
        current_host="fixed-upload-box",
    )
    assert r3.counts()["skipped"] == 2
    assert state.count_calls("/cgi-bin/draft/update") == 0

    # 5. 修改第一篇正文 → 一键同步自动就地 draft/update（复用原 media_id）
    art1 = repo / "docs" / "source-tracks" / "demo" / "L1" / "01-one.md"
    art1.write_text(
        art1.read_text(encoding="utf-8") + "\n新增一节实践说明。\n", encoding="utf-8"
    )
    r4 = run_upload(
        str(repo),
        cfg,
        UploadOptions(
            sync=True,
            upload=True,
            yes=True,
            skip_sync_check=True,
            diagram_runner=fake_diagram_runner,
        ),
        current_host="fixed-upload-box",
    )
    assert r4.counts()["updated"] == 1 and r4.counts()["skipped"] == 1
    assert state.drafts[first_mid]["article"]["content"].find("新增一节实践说明") != -1

    # 6. 修改第二篇（含 CREATE TABLE）并注入 WAF 501 → 自动回退 draft/add 并归档旧 media_id
    second_mid = r1.outcomes[1].media_id
    assert second_mid
    art2 = repo / "docs" / "source-tracks" / "demo" / "L1" / "02-two.md"
    art2.write_text(
        art2.read_text(encoding="utf-8") + "\n补充建表索引说明。\n", encoding="utf-8"
    )
    state.waf_block_update = True
    r5 = run_upload(
        str(repo),
        cfg,
        UploadOptions(
            sync=True,
            upload=True,
            yes=True,
            skip_sync_check=True,
            diagram_runner=fake_diagram_runner,
        ),
        current_host="fixed-upload-box",
    )
    assert r5.counts()["recreated"] == 1
    store = LedgerStore(str(repo))
    loc2 = store.find_entry("growdu", "source-tracks/demo/L1/02-two.md")
    assert loc2 is not None
    assert loc2.entry["media_id"] != second_mid
    assert second_mid in loc2.entry["previous_media_ids"]
    assert validate_ledger_dir(str(repo)) == []

    # 7. 远端后台人工修改过 → 即使改了母稿也阻断覆盖，加 --overwrite-remote-edits 才覆盖
    state.drafts[first_mid]["update_time"] = int(time.time()) + 3600
    art1.write_text(
        art1.read_text(encoding="utf-8") + "\n第二次本地修改。\n", encoding="utf-8"
    )
    r6 = run_upload(
        str(repo),
        cfg,
        UploadOptions(
            sync=True,
            upload=True,
            yes=True,
            skip_sync_check=True,
            diagram_runner=fake_diagram_runner,
        ),
        current_host="fixed-upload-box",
    )
    assert r6.counts()["blocked"] == 1 and r6.counts()["updated"] == 0
    r7 = run_upload(
        str(repo),
        cfg,
        UploadOptions(
            sync=True,
            upload=True,
            yes=True,
            overwrite_remote_edits=True,
            skip_sync_check=True,
            diagram_runner=fake_diagram_runner,
        ),
        current_host="fixed-upload-box",
    )
    assert r7.counts()["updated"] == 1


def test_timeout_leaves_pending_and_resume_reconciles_without_duplicate(
    tmp_path, fake_wechat
):
    """draft/add 超时但远端其实已建成 → 落 pending；--resume 自动认领，不建第二条草稿。"""
    api_base, state = fake_wechat
    repo = _make_git_blog_repo(tmp_path)
    cfg = AccountConfig(
        alias="growdu",
        appid="wx1111222233334444",
        appsecret="secret-timeout-test",
        allowed_hosts=("fixed-upload-box",),
        api_base=api_base,
    )

    # 未绑定固定机器时即使带 --upload 也必须拒绝，且零微信调用
    unbound = AccountConfig(
        alias="growdu",
        appid="wx1111222233334444",
        appsecret="secret-timeout-test",
        api_base=api_base,
    )
    denied = run_upload(
        str(repo),
        unbound,
        UploadOptions(
            articles=("docs/source-tracks/demo/L1/02-two.md",),
            upload=True,
            yes=True,
            skip_sync_check=True,
        ),
        current_host="fixed-upload-box",
    )
    assert denied.fatal_errors and "固定机器保护未配置" in denied.fatal_errors[0]
    assert len(state.calls) == 0

    def _runner(_source: str, out_file: str, offline: bool = False):
        Path(out_file).write_bytes(_make_png_bytes((60, 30)))
        return True, ""

    state.timeout_add_and_still_create = True
    r1 = run_upload(
        str(repo),
        cfg,
        UploadOptions(
            articles=("docs/source-tracks/demo/L1/02-two.md",),
            upload=True,
            yes=True,
            skip_sync_check=True,
            diagram_runner=_runner,
        ),
        current_host="fixed-upload-box",
    )
    assert r1.counts()["failed"] == 1 and r1.counts()["pending"] == 1
    assert len(state.drafts) == 1
    store = LedgerStore(str(repo))
    loc = store.find_entry("growdu", "source-tracks/demo/L1/02-two.md")
    assert loc is not None and loc.entry["status"] == "pending"

    # 用 --resume 重跑：自动对账认领已有草稿，绝不再调 draft/add
    adds_before = state.count_calls("/cgi-bin/draft/add")
    r2 = run_upload(
        str(repo),
        cfg,
        UploadOptions(
            articles=("docs/source-tracks/demo/L1/02-two.md",),
            upload=True,
            yes=True,
            resume=True,
            skip_sync_check=True,
            diagram_runner=_runner,
        ),
        current_host="fixed-upload-box",
    )
    assert not r2.fatal_errors
    assert state.count_calls("/cgi-bin/draft/add") == adds_before
    assert len(state.drafts) == 1
    loc_after = store.find_entry("growdu", "source-tracks/demo/L1/02-two.md")
    assert loc_after is not None and loc_after.entry["status"] == "ok"
    assert loc_after.entry["media_id"] == next(iter(state.drafts))
    assert validate_ledger_dir(str(repo)) == []


def test_cli_init_config_and_offline_dry_run(tmp_path, capsys):
    cli = _load_upload_cli()
    repo = _make_git_blog_repo(tmp_path)

    rc = cli.main(["--repo-root", str(repo), "--init-config", "--account", "growdu"])
    assert rc == 0
    assert "已初始化本机配置" in capsys.readouterr().out

    rc = cli.main(
        [
            "--repo-root",
            str(repo),
            "--article",
            "docs/source-tracks/demo/L1/02-two.md",
            "--no-remote",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "预检演练" in out
    assert "演示合集｜L1.02 第二篇" in out


def test_limit_stops_exporting_early_and_reports_deferred(tmp_path):
    """--limit N 凑够 N 篇待写入就立刻停，不再把后面的文章全部重导。"""
    repo = _make_git_blog_repo(tmp_path)
    rendered_count = [0]

    def _runner(_source: str, out_file: str, offline: bool = False):
        rendered_count[0] += 1
        Path(out_file).write_bytes(_make_png_bytes((60, 30)))
        return True, ""

    cfg = AccountConfig(alias="growdu", allowed_hosts=("fixed-upload-box",))
    res = run_upload(
        str(repo),
        cfg,
        UploadOptions(
            sync=True,
            upload=False,
            no_remote=True,
            limit=1,
            diagram_runner=_runner,
        ),
        current_host="fixed-upload-box",
    )
    assert not res.fatal_errors
    assert res.counts()["planned"] == 1
    assert res.deferred == 1
    assert rendered_count[0] == 1


def test_wechat_client_bypasses_proxy_settings(fake_wechat, monkeypatch):
    """微信接口一律直连：系统/环境变量代理指向死端口时仍能连通。

    代理的出口 IP 往往不在公众号 IP 白名单里，走代理就 ``40164``。
    """
    api_base, state = fake_wechat
    # 把代理指向一个没人监听的端口；如果客户端仍读代理设置，连接会被拒绝
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(var, "http://127.0.0.1:9")
    for var in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(var, "")
    monkeypatch.setattr(
        urllib.request,
        "getproxies",
        lambda: {"http": "http://127.0.0.1:9", "https": "http://127.0.0.1:9"},
    )
    cfg = AccountConfig(
        alias="growdu",
        appid="wx1111222233334444",
        appsecret="secret-proxy-test",
        api_base=api_base,
    )
    client = WeChatClient(cfg)
    assert client.upload_body_image(_make_png_bytes(), "a.png").startswith(
        "https://mmbiz.qpic.cn/"
    )
    assert state.token_counter == 1
