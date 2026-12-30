#!/usr/bin/env python3
"""CI site-specific steps. Only the explicit smoke command performs HTTP GETs."""

import argparse
import hashlib
import os
import re
import shutil
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

SITES = {"primary": ("https://growdu.cn", "/"), "mirror": ("https://growdu.github.io/blog", "/blog/")}
PUBLIC = Path("public")
PRIVATE = Path(".private-vip")
FORBIDDEN = {"vip-service", "vip-service-data", "quiz.json", "content-key", "secret",
             "afdian.json", "pay.json", "vvip.json", "service.py", "revoked.json"}


def configure(target):
    site = Path("_config.yml")
    text = site.read_text(encoding="utf-8")
    for key, value in zip(("url", "root"), SITES[target]):
        pattern = rf"^{key}:.*$"
        if len(re.findall(pattern, text, re.M)) != 1:
            raise ValueError(f"expected one {key} in _config.yml")
        text = re.sub(pattern, f"{key}: {value}", text, flags=re.M)
    site.write_text(text, encoding="utf-8")


def check_public(*, vip=False):
    # upload-artifact includes hidden files to preserve Vercount verification.
    # Block links too: the Pages tar step may otherwise follow them outside public/.
    if PUBLIC.is_symlink() or not PUBLIC.is_dir():
        raise ValueError("invalid public directory")
    for path in PUBLIC.rglob("*"):
        name = path.name.lower()
        if path.is_symlink() or name in FORBIDDEN or (not vip and path == PUBLIC / "vip"):
            raise ValueError("private file or link in public output")
        if name.startswith(".") and path not in (PUBLIC / ".well-known", PUBLIC / ".nojekyll"):
            raise ValueError("unexpected hidden file in public output")


def finalize(target, version):
    check_public()
    sw = Path("source/sw.js").read_text(encoding="utf-8")
    if sw.count("__SW_CACHE_NAME__") != 1 or "const CACHE='__SW_CACHE_NAME__'" not in sw:
        raise ValueError("unexpected service worker version placeholder")
    (PUBLIC / "sw.js").write_text(sw.replace("__SW_CACHE_NAME__", "blog-v" + version), encoding="utf-8")
    home = PUBLIC / "index.html"
    html = home.read_text(encoding="utf-8")
    if "</head>" not in html:
        raise ValueError("missing home head")
    stamp = f'<meta name="blog-release" content="{version}">'
    home.write_text(html.replace("</head>", stamp + "</head>", 1), encoding="utf-8")
    if target == "primary":
        verification, = Path("source/.well-known").glob("vercount-verify-*.txt")
        dest = PUBLIC / ".well-known"
        dest.mkdir(exist_ok=True)
        shutil.copyfile(verification, dest / verification.name)
    for name in ("sitemap.xml", "atom.xml"):
        path = PUBLIC / name
        xml = path.read_text(encoding="utf-8")
        xml = re.sub(r"&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)", "&amp;", xml)
        ET.fromstring(xml)
        path.write_text(xml, encoding="utf-8")


def check_key():
    # Compare with an independently pinned fingerprint of the running service key.
    # Never print the private file, its fingerprint, or a decoding exception.
    expected = os.environ.get("VIP_ACTIVE_KEY_SHA256", "")
    try:
        key = bytes.fromhex((PRIVATE / "content-key").read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        raise SystemExit("VIP content key unavailable") from None
    if len(key) != 32 or hashlib.sha256(key).hexdigest() != expected:
        raise SystemExit("Missing or mismatched active VIP key pin; release blocked")


def check_vip():
    check_public(vip=True)
    vip = PUBLIC / "vip"
    for name in ("index.html", "unlock/index.html", "story.js", "story-manifest.json"):
        if not (vip / name).is_file():
            raise ValueError("incomplete VIP output")
    key = (PRIVATE / "content-key").read_bytes().strip().lower()
    for path in vip.rglob("*"):
        if not path.is_file():
            continue
        if path.suffix not in {".html", ".js", ".json"}:
            raise ValueError("unexpected VIP file type")
        payload = path.read_bytes().lower()
        if key in payload or b"clientsecret" in payload or b"-----begin openssh private key" in payload:
            raise ValueError("sensitive marker in VIP output")
    pages = list(vip.glob("read/*/*/index.html"))
    if not pages or len(pages) != len(list(PRIVATE.glob("*/*/index.md"))):
        raise ValueError("VIP page count mismatch")
    for page in pages:
        if not re.search(rb"var CIPHER='[A-Za-z0-9+/=]+', IVB64='[A-Za-z0-9+/=]+'", page.read_bytes()):
            raise ValueError("missing encrypted VIP payload")


def get(url):
    request = urllib.request.Request(url, headers={"Cache-Control": "no-cache", "User-Agent": "blog-release-check"})
    try:
        response = urllib.request.urlopen(request, timeout=12)
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        if response.url != url:
            raise ValueError("unexpected redirect")
        return response.status, response.read(4 * 1024 * 1024)


def probe(target, version):
    site, root = SITES[target]
    # Strict status AND body checks: the home page used to mask missing pages with 200.
    checks = [
        ("sw.js", 200, f"const CACHE='blog-v{version}'"),
        ("", 200, f'href="{root}learning/"'),
        ("learning/", 200, f'href="{root}journey/"'),
        ("labs/", 200, 'id="lab-hub"'),
        ("study/", 200, 'id="study-home"'),
        ("search-index.json", 200, '"documentCount"'),
        ("404.html", 200, "<h1>404"),
        (f"not-found-{version}/", 404, "<h1>404"),
    ]
    if target == "primary":
        checks.append(("vip/", 200, 'id="vip-story-content"'))
    for path, status, marker in checks:
        actual, body = get(f"{site}/{path}?release={version}")
        if actual != status or marker.encode() not in body:
            raise ValueError(f"/{path}: expected HTTP {status} and page marker, got {actual}")
        if not path and f'<meta name="blog-release" content="{version}">'.encode() not in body:
            raise ValueError("stale home version")


def smoke(target, version):
    for attempt in range(6):
        try:
            probe(target, version)
            print(f"{target}: release {version} verified")
            return
        except (OSError, ValueError) as exc:
            if attempt == 5:
                raise
            print(f"waiting for {target} release ({exc})", flush=True)
            time.sleep(15)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("configure", "finalize", "smoke"):
        cmd = commands.add_parser(name)
        cmd.add_argument("target", choices=SITES)
        if name != "configure":
            cmd.add_argument("--version", required=True)
    commands.add_parser("check-key")
    commands.add_parser("check-vip")
    args = parser.parse_args()
    if args.command == "configure":
        configure(args.target)
    elif args.command == "check-key":
        check_key()
    elif args.command == "check-vip":
        check_vip()
    else:
        if not re.fullmatch(r"[0-9a-f]{40}-\d+-\d+", args.version):
            parser.error("expected SHA-run-attempt version")
        (finalize if args.command == "finalize" else smoke)(args.target, args.version)


if __name__ == "__main__":
    main()
