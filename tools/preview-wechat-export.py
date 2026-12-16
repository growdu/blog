#!/usr/bin/env python3
"""把 .wechat-export/<run-id>/ 发布包通过局域网 HTTP 提供给手机预览。

导出的 HTML 按「手机宽度渲染，所见即粘贴所得」，但只在导出机上能直接打开。
本脚本把一个或多个发布包合并成一个只读站点（仅符号链接 run-id 包目录，
不含 accounts.json 等凭据），在局域网内提供服务，手机连同一 Wi-Fi 即可打开：

    .venv/bin/python tools/preview-wechat-export.py                 # 服务全部包
    .venv/bin/python tools/preview-wechat-export.py --list          # 只列出可用包
    .venv/bin/python tools/preview-wechat-export.py --run-id 20261216-091220
    .venv/bin/python tools/preview-wechat-export.py --port 8899

可选：`pip install qrcode` 后会在终端直接打印入口二维码，手机扫码打开。
 Ctrl-C 停止服务。注意：服务运行期间，同一局域网内的设备都能访问这些页面。
"""

import argparse
import json
import os
import re
import socket
import sys
import tempfile
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
EXPORT_ROOT = REPO / ".wechat-export"
RUN_ID_RE = re.compile(r"^\d{8}-\d{6}$")
INDEX_NAME = "_preview-index.html"


def find_run_ids(selected):
    if not EXPORT_ROOT.is_dir():
        sys.exit(f"没有找到 {EXPORT_ROOT}——先用 tools/export-wechat.py 导出发布包")
    available = sorted(p.name for p in EXPORT_ROOT.iterdir() if RUN_ID_RE.match(p.name))
    if selected:
        missing = [r for r in selected if r not in available]
        if missing:
            sys.exit(f"这些 run-id 不存在：{', '.join(missing)}\n可用：{', '.join(available)}")
        return selected
    if not available:
        sys.exit(f"{EXPORT_ROOT} 下没有发布包（形如 20261216-091025 的目录）")
    return available


def build_merged_root(run_ids):
    """临时目录里放各包的符号链接和一页索引，凭据等非包内容一律不进入服务范围。"""
    root = Path(tempfile.mkdtemp(prefix="wechat-preview-"))
    entries = []
    for rid in run_ids:
        os.symlink(EXPORT_ROOT / rid, root / rid, target_is_directory=True)
        manifest_path = EXPORT_ROOT / rid / "manifest.json"
        articles = []
        if manifest_path.is_file():
            try:
                articles = json.loads(manifest_path.read_text(encoding="utf-8")).get("articles", [])
            except (OSError, ValueError):
                pass
        for a in articles:
            html = (root / rid / a["path"])
            if html.is_file():
                entries.append((rid, a))
        if not articles:
            for html in sorted((root / rid).rglob("*.html")):
                entries.append((rid, {"path": str(html.relative_to(root / rid)),
                                      "title": html.stem, "draft": False}))

    lines = ["<!doctype html><meta charset=\"utf-8\">",
             "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">",
             "<title>公众号导出预览</title>",
             "<style>body{font-family:-apple-system,sans-serif;margin:1.2rem;line-height:1.6}"
             "h2{margin:.8em 0 .2em;font-size:1rem;color:#666}"
             "a{display:block;padding:.45em 0;text-decoration:none;border-bottom:1px solid #eee}"
             ".draft{color:#b00}</style>",
             "<h1>公众号导出预览</h1><p>页面按手机宽度渲染，所见即粘贴所得。</p>"]
    for rid, a in entries:
        draft = ' <span class="draft">[草稿]</span>' if a.get("draft") else ""
        title = f"{a.get('title', a['path'])}{draft}"
        lines.append(f"<a href=\"{rid}/{a['path']}\">{title}</a>"
                     f"<small style=\"color:#999\">　{rid}</small>")
    (root / INDEX_NAME).write_text("\n".join(lines), encoding="utf-8")
    return root, len(entries)


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def print_qr(url):
    try:
        import qrcode
    except ImportError:
        print("（提示：pip install qrcode 后可在此处打印扫码二维码）")
        return
    qr = qrcode.QRCode(border=1)
    qr.add_data(url)
    qr.print_ascii(invert=True)


def main():
    ap = argparse.ArgumentParser(description="局域网提供公众号导出包的手机预览")
    ap.add_argument("--run-id", nargs="+", help="只服务指定包（默认全部）")
    ap.add_argument("--list", action="store_true", help="列出可用包后退出")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()

    run_ids = find_run_ids(args.run_id)
    if args.list:
        for rid in run_ids:
            m = EXPORT_ROOT / rid / "manifest.json"
            n = "?"
            if m.is_file():
                try:
                    n = str(len(json.loads(m.read_text(encoding="utf-8")).get("articles", [])))
                except (OSError, ValueError):
                    pass
            print(f"{rid}    {n} 篇")
        return

    root, count = build_merged_root(run_ids)
    base = f"http://{lan_ip()}:{args.port}"
    handler = partial(SimpleHTTPRequestHandler, directory=str(root))
    server = ThreadingHTTPServer(("0.0.0.0", args.port), handler)
    print(f"服务 {len(run_ids)} 个包、{count} 篇文章（Ctrl-C 停止）")
    print(f"手机入口：{base}/{INDEX_NAME}")
    print(f"          {base}/")
    print_qr(f"{base}/")
    print("注意：运行期间同一局域网设备均可访问；凭据文件不在服务范围内。")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
