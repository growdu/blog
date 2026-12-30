"""mermaid 图 → 静态 PNG（设计 §6.1）。

公众号不跑 JS：站点上那些 ``<div class="mermaid">`` 到了公众号就是一个空块，
图会悄无声息地消失。所以每张图在导出时渲染成 PNG，放进发布包的 ``assets/``。
渲染器固定用 mermaid-cli 的 10.9 线——与站点前端用的 mermaid 10.9.8 同一条
版本线，画出来的图和站点上是同一副样子。

渲不出来的图不能消失：调用方拿到 ``(None, 原因)``，在正文里留可见占位并报错。
语料里有一部分图本来就渲不出来（见 ``tests/test_mermaid_diagrams.py``），
所以失败是一条常规路径，不是边角情况。

依赖：Node.js（``npx``）和本机的 Chrome/Edge。mermaid-cli 不进 ``package.json``
——它带着 puppeteer，不该拖慢站点构建和 CI；需要时由 ``npx`` 取用，第一次
要联网，之后走 npx 缓存。
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor

# mermaid-cli 把真正的报错包在「Error: Evaluation failed: Error:」里。
_WRAPPER_RE = re.compile(r"^Error: (?:Evaluation failed: )?(?:Error: )?")
# 指出错在第几列的那一排横线：拼进一行诊断后对不齐了，只留箭头。
_CARET_RE = re.compile(r"-{3,}")

# 钉在 10.9 线上，与站点前端的 mermaid 10.9.8 对齐。
MERMAID_CLI_VERSION = "10.9.1"
DEFAULT_WIDTH = 1080
DEFAULT_BACKGROUND = "white"
# 2 倍渲染：手机屏是 2x/3x 的，公众号会把图缩到正文宽度，多出来的像素
# 正好保住清晰度。
DEFAULT_SCALE = 2
RENDER_TIMEOUT = 180
#: 一篇文章里的图并发渲染几张。每张图都要拉起一个 Chrome，4 个够快，再多占内存。
RENDER_WORKERS = 4

#: 按优先级找本机的浏览器。macOS 的 app bundle 与 Linux 的常见路径；
#: Windows 的见 `find_chrome()`（要看环境变量里的安装目录）。
_CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
)


def find_chrome():
    """本机的 Chrome/Edge；没有就返回 None（mermaid-cli 退回 puppeteer 自带的浏览器）。"""
    candidates = list(_CHROME_CANDIDATES)
    if os.name == "nt":
        # Windows：安装目录名随 64/32 位不同，三个根都试。Edge 与 Chrome 同一套
        # 命令行，装了 Edge 没装 Chrome 的机器也能渲。
        for root in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(root)
            if base:
                candidates.append(
                    os.path.join(base, "Google", "Chrome", "Application", "chrome.exe")
                )
                candidates.append(
                    os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe")
                )
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


def mermaid_key(source):
    """一张图的内容指纹（sha256 前 16 位）：同一张图不管出现在哪篇文章的哪个位置，
    都落到同一份 PNG。"""
    return hashlib.sha256(source.encode("utf-8")).hexdigest()[:16]


def cache_dir(repo_root):
    """图表缓存的目录。按渲染器版本分目录：换了版本，旧图自动作废。"""
    return os.path.join(
        repo_root, ".wechat-export", "cache", f"mermaid-{MERMAID_CLI_VERSION}"
    )


def _summarize_error(stderr, stdout):
    """从 mermaid-cli 的输出里挑出真正有用的那几句。

    解析错误长这样::

        Error: Evaluation failed: Error: Parse error on line 17:
        ...le"]    CAT -.->|按 (xmin, xmax) 过滤| CD
        ----------------------^
        Expecting 'SQE', 'DOUBLECIRCLEEND', ...

    第一行只说哪一行错了，要说清错在哪得连着后面两行（出错的那段文本、期望
    什么）；再往后是一大段 JS 堆栈，没有用。npx 自己的报错（比如 `--offline`
    下缓存里没有 mermaid-cli）每行都以 ``npm error`` 开头，第一行只是错误码，
    往下找带原因的那一行。
    """
    lines = [line.strip() for stream in (stderr, stdout) for line in stream.split("\n")]
    for i, line in enumerate(lines):
        if line.startswith("Error") or "Parse error" in line:
            detail = [_WRAPPER_RE.sub("", line)]
            for follow in lines[i + 1 :]:
                if not follow or follow.startswith("at ") or len(detail) == 4:
                    break
                detail.append(_CARET_RE.sub("…", follow))
            return " ".join(detail)[:400]
    for line in lines:
        if line.startswith("npm error") and not line.startswith("npm error code"):
            return line[len("npm error") :].strip()[:400] or line[:400]
    for line in lines:
        if line:
            return line[:400]
    return "mermaid-cli 没有给出原因"


def default_runner(source, out_file, offline=False):
    """用 mermaid-cli 渲染一张图 → (是否成功, 失败原因)。

    本机有 Chrome/Edge 就用它，puppeteer 不必再下载一份 Chromium。
    ``offline`` 时给 npx 加 ``--offline``：只用缓存里已有的 mermaid-cli，不联网。
    """
    out_file = os.path.abspath(out_file)
    env = dict(os.environ)
    chrome = find_chrome()
    if chrome:
        env["PUPPETEER_EXECUTABLE_PATH"] = chrome
        env["PUPPETEER_SKIP_DOWNLOAD"] = "1"
    # Windows 上 npx 是 .cmd，"npx" 这个名字只靠 PATHEXT 才找得到，按真实路径取。
    npx = shutil.which("npx") or "npx"
    with tempfile.TemporaryDirectory(prefix="wechat-mermaid-") as workdir:
        source_file = os.path.join(workdir, "diagram.mmd")
        with open(source_file, "w", encoding="utf-8") as fh:
            fh.write(source)
        command = [npx]
        if offline:
            command.append("--offline")
        command += [
            "-y",
            f"@mermaid-js/mermaid-cli@{MERMAID_CLI_VERSION}",
            "-i",
            source_file,
            "-o",
            out_file,
            "-w",
            str(DEFAULT_WIDTH),
            "-b",
            DEFAULT_BACKGROUND,
            "-s",
            str(DEFAULT_SCALE),
        ]
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                env=env,
                timeout=RENDER_TIMEOUT,
                encoding="utf-8",
                errors="replace",
            )
        except FileNotFoundError:
            return False, "找不到 npx：装上 Node.js 才能渲染 mermaid 图"
        except subprocess.TimeoutExpired:
            return False, f"mermaid-cli 超过 {RENDER_TIMEOUT} 秒没渲完"

    if result.returncode != 0 or not os.path.isfile(out_file):
        reason = _summarize_error(result.stderr or "", result.stdout or "")
        if offline:
            reason += (
                "；--offline 下 npx 只用本机缓存，去掉 --offline 可联网取用 mermaid-cli"
            )
        return False, reason
    return True, ""


def render_mermaid(source, cache_dir, *, offline=False, runner=None):
    """渲染一张图 → (PNG 路径 或 None, 失败原因 或 None)。

    结果按源码指纹缓存在 ``cache_dir`` 里，重跑不重渲没变的图。
    """
    run = runner or default_runner
    png = os.path.join(cache_dir, mermaid_key(source) + ".png")
    if os.path.isfile(png) and os.path.getsize(png) > 0:
        return png, None
    try:
        ok, error = run(source, png, offline=offline)
    except Exception as exc:  # 渲染器自己炸了也只算这一张图渲不出来，不拖垮整篇导出
        ok, error = False, f"{type(exc).__name__}: {exc}"[:400]
    if ok and os.path.isfile(png) and os.path.getsize(png) > 0:
        return png, None
    try:  # 半截的 PNG 不能留在缓存里冒充成功
        os.remove(png)
    except OSError:
        pass
    return None, error or "mermaid-cli 没有产出图片"


def render_many(
    sources, cache_dir, *, offline=False, runner=None, workers=RENDER_WORKERS
):
    """把一批图并发渲染 → {源码: (PNG 路径 或 None, 失败原因 或 None)}。"""
    unique = list(dict.fromkeys(sources))
    if not unique:
        return {}
    os.makedirs(cache_dir, exist_ok=True)
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(unique)))) as pool:
        results = list(
            pool.map(
                lambda source: render_mermaid(
                    source, cache_dir, offline=offline, runner=runner
                ),
                unique,
            )
        )
    return dict(zip(unique, results))


__all__ = [
    "MERMAID_CLI_VERSION",
    "cache_dir",
    "default_runner",
    "find_chrome",
    "mermaid_key",
    "render_many",
    "render_mermaid",
]
